"""Generation-scoped result caches with bounded, fenced Redis singleflight."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from .pipeline_metrics import cache_event


def redis_client(url: str) -> Redis:
    return Redis.from_url(
        url, socket_connect_timeout=0.15, socket_timeout=0.15,
        retry=Retry(NoBackoff(), 0), decode_responses=False,
    )


def fingerprint(*values) -> str:
    encoded = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


# Observe the result and elect its loader atomically. An expired loader cannot
# publish over the new owner, even if its underlying inference finally returns.
_CLAIM = """
local value = redis.call('GET', KEYS[1])
if value then return {1, value} end
if redis.call('SET', KEYS[2], ARGV[1], 'NX', 'PX', ARGV[2]) then return {2} end
return {0}
"""
_FINISH = """
if redis.call('GET', KEYS[2]) == ARGV[1] then
    if ARGV[2] ~= '' then redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3]) end
    redis.call('DEL', KEYS[2])
end
"""


@dataclass
class CacheSlot:
    value: bytes | None = None
    publish: str | None = None
    owns_lock: bool = False
    waited: bool = False


class SharedCache:
    lock_seconds = 30
    poll_seconds = 0.05

    def __init__(self, url: str, namespace: str):
        self.client = redis_client(url)
        self.prefix = f"ra:v2:cache:{namespace}"
        self._retry_after = 0.0

    def _claim(self, key: str, token: str, slot: CacheSlot, cache: str) -> bool:
        if time.monotonic() < self._retry_after:
            cache_event(cache, "degraded")
            return True
        try:
            reply = self.client.eval(_CLAIM, 2, key, key + ":lock", token, self.lock_seconds * 1000)
        except RedisError:
            cache_event(cache, "degraded")
            self._retry_after = time.monotonic() + 1
            return True
        if reply[0] == 0 and not slot.waited:
            slot.waited = True
            cache_event(cache, "wait")
        if reply[0] == 1:
            slot.value = reply[1]
        slot.owns_lock = reply[0] == 2
        return reply[0] != 0

    def _finish(self, key: str, token: str, slot: CacheSlot, ttl: int, cache: str) -> None:
        if slot.owns_lock:
            try:
                self.client.eval(_FINISH, 2, key, key + ":lock", token, slot.publish or "", ttl)
            except RedisError:
                cache_event(cache, "degraded")
                self._retry_after = time.monotonic() + 1

    @contextmanager
    def slot(self, key: str, *, ttl: int) -> Iterator[CacheSlot]:
        token, slot = uuid4().hex, CacheSlot()
        deadline = time.monotonic() + self.lock_seconds
        while not self._claim(key, token, slot, "retrieval"):
            if time.monotonic() >= deadline:
                cache_event("retrieval", "degraded")
                break
            time.sleep(self.poll_seconds)
        try:
            yield slot
        finally:
            self._finish(key, token, slot, ttl, "retrieval")

    @asynccontextmanager
    async def async_slot(self, key: str, *, ttl: int, deadline: float | None) -> AsyncIterator[CacheSlot]:
        token, slot = uuid4().hex, CacheSlot()
        cutoff = time.monotonic() + self.lock_seconds
        if deadline is not None:
            cutoff = min(deadline, cutoff)
        while not await asyncio.to_thread(self._claim, key, token, slot, "web"):
            if time.monotonic() >= cutoff:
                cache_event("web", "degraded")
                break
            await asyncio.sleep(self.poll_seconds)
        try:
            yield slot
        finally:
            if slot.owns_lock:
                await asyncio.to_thread(self._finish, key, token, slot, ttl, "web")
