"""Sliding-window admission shared by the workbench and MCP processes."""

from collections import OrderedDict, deque
from collections.abc import Mapping
from hashlib import sha256
from math import ceil
from threading import Lock
from time import monotonic
from uuid import uuid4

from redis.exceptions import RedisError
from starlette.responses import JSONResponse

from apps.observability import RATE
from research_core.observability import event
from research_core.shared_cache import redis_client


# One round trip. Redis time avoids skew across API and MCP hosts. Distinct
# members preserve simultaneous requests even when they have the same score.
_WINDOW_SCRIPT = """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local window = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
    local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return math.ceil((tonumber(first[2]) + window - now) / 1000)
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return 0
"""
WINDOW_SECONDS = 60
_DEFAULT_LIMITS = {"auth": 15, "write": 60, "question": 20, "mcp": 120}


class RateExceeded(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after


def rate_response(_request, error: RateExceeded):
    return JSONResponse(
        {"error": {"code": "RATE_LIMITED", "message": "请求过于频繁，请稍后重试。"}},
        status_code=429, headers={"Retry-After": str(error.retry_after)},
    )


class RateLimiter:
    def __init__(self, config: Mapping[str, str], namespace: str):
        self.namespace = namespace
        self.limits = {
            name: int(config.get(f"RESEARCH_RATE_{name.upper()}") or default)
            for name, default in _DEFAULT_LIMITS.items()
        }
        if any(limit < 1 for limit in self.limits.values()):
            raise ValueError("Rate limits must be positive.")
        url = config.get("RESEARCH_REDIS_URL")
        self.redis = redis_client(url) if url else None
        self._retry_at = 0.0
        self._lock = Lock()
        self._recent: OrderedDict[str, deque[float]] = OrderedDict()

    def close(self):
        if self.redis is not None:
            self.redis.close()

    @staticmethod
    def _decision(group, retry_after, backend):
        outcome = "rejected" if retry_after else "allowed"
        RATE.labels(group, outcome, backend).inc()
        event("rate.decision", group=group, outcome=outcome, backend=backend)
        if retry_after:
            raise RateExceeded(int(retry_after))

    def check(self, group: str, identity: str) -> None:
        limit = self.limits[group]
        digest = sha256(identity.encode()).hexdigest()
        key = f"ra:v2:rate:{self.namespace}:{group}:{digest}"
        if self.redis is not None and monotonic() >= self._retry_at:
            try:
                retry_after = self.redis.eval(
                    _WINDOW_SCRIPT, 1, key, WINDOW_SECONDS * 1000, limit, uuid4().hex,
                )
            except RedisError:
                self._retry_at = monotonic() + 1
            else:
                return self._decision(group, retry_after, "redis")

        # Bounded per-process fallback. No globally shared decisions are
        # possible during a partition; in-flight task quotas still live in PG.
        with self._lock:
            now = monotonic()
            history = self._recent.setdefault(key, deque())
            self._recent.move_to_end(key)
            if len(self._recent) > 4096:
                self._recent.popitem(last=False)
            while history and history[0] <= now - WINDOW_SECONDS:
                history.popleft()
            retry_after = 0
            if len(history) >= limit:
                retry_after = max(1, ceil(history[0] + WINDOW_SECONDS - now))
            else:
                history.append(now)
        self._decision(group, retry_after, "local")
