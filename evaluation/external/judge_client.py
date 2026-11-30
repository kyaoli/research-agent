"""Replayable OpenAI-compatible requests for the external rubric judge."""

import fcntl
import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from dotenv import dotenv_values

from .judge_rubric import make_prompt, validate_grade


DEFAULT_MODELS = {"cpa": "gpt-6.2-sol", "deepseek": "deepseek-flash"}
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
CACHE_VERSION = 1


@dataclass(frozen=True)
class Settings:
    provider: str
    endpoint: str
    model: str
    api_key: str = field(repr=False)

    @classmethod
    def load(cls, root: Path, provider: str, model: str | None = None, *, offline=False):
        values = {**dotenv_values(root / ".env"), **os.environ}
        prefix = provider.upper()
        url = values.get(f"JUDGE_{prefix}_BASE_URL") or values.get(f"{prefix}_BASE_URL")
        if provider == "deepseek":
            url = url or "https://api.deepseek.com"
        key = values.get(f"JUDGE_{prefix}_API_KEY") or values.get(f"{prefix}_API_KEY")
        if not url or (not key and not offline):
            raise ValueError(f"Configure the {prefix} URL and API key in the root .env")
        base = httpx.URL(url.rstrip("/"))
        if base.scheme not in {"http", "https"} or not base.host or base.userinfo or base.query or base.fragment:
            raise ValueError(f"Invalid {prefix} base URL")
        path = base.path.rstrip("/")
        if not path.endswith("/v1"):
            path += "/v1"
        endpoint = str(base.copy_with(path=path + "/chat/completions"))
        selected = model or values.get(f"JUDGE_{prefix}_MODEL") or DEFAULT_MODELS[provider]
        return cls(provider, endpoint, selected, key or "")

    def payload(self, material):
        body = {
            "model": self.model,
            "messages": make_prompt(material),
            "response_format": {"type": "json_object"},
        }
        if self.provider == "deepseek":
            body.update(thinking={"type": "disabled"}, temperature=0, max_tokens=8192)
        return body


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def fingerprint(settings, payload, record_key):
    request = [CACHE_VERSION, settings.provider, settings.endpoint, record_key, payload]
    encoded = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def parse_response(raw, material):
    try:
        choices = raw["choices"]
        if len(choices) != 1 or choices[0]["finish_reason"] != "stop":
            raise ValueError("incomplete completion")
        content = choices[0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("completion content must be a JSON string")
    except (KeyError, TypeError, IndexError) as exc:
        raise ValueError("missing completion fields") from exc
    return validate_grade(content, material)


def _detail(exc):
    # Validation errors can include report content. Keep these in the local cache only.
    return str(exc)[:1600]


def _attempt(client, settings, payload, material):
    started_at = datetime.now(UTC).isoformat(timespec="milliseconds")
    started = time.monotonic()
    attempt = {"started_at": started_at, "raw_response": None, "usage": None}
    grade = None
    delay = None
    try:
        response = client.post(
            settings.endpoint, json=payload, headers={"Authorization": f"Bearer {settings.api_key}"}
        )
        attempt["http_status"] = response.status_code
        attempt["raw_response"] = response.text
        if response.is_success:
            try:
                raw = response.json()
                if isinstance(raw, dict):
                    if isinstance(raw.get("usage"), dict):
                        attempt["usage"] = raw["usage"]
                    if isinstance(raw.get("model"), str):
                        attempt["model"] = raw["model"]
                grade = parse_response(raw, material)
                attempt["status"] = "ok"
            except ValueError as exc:
                attempt.update(status="invalid_response", error=_detail(exc))
        else:
            attempt["status"] = f"http_{response.status_code}"
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6:
                delay = min(60, int(retry_after))
    except httpx.TransportError as exc:
        attempt.update(status="transport_error", error=type(exc).__name__)
    attempt["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return attempt, grade, delay


def _retryable(attempt):
    return (attempt["status"] in {"invalid_response", "transport_error"}
            or attempt.get("http_status") in RETRYABLE_HTTP)


def _outcome(key, attempts, grade, *, cached, error=None):
    return {
        "request_sha256": key,
        "attempts": [{k: v for k, v in attempt.items() if k not in {"raw_response", "error"}}
                     for attempt in attempts],
        "judge": grade,
        "cached": cached,
        "error": error,
    }


def score(material, settings, cache, client=None, *, record_key=None, offline=False, retry_failed=False,
          max_attempts=3, sleep=time.sleep):
    """Write each attempt before proceeding and serialize identical requests across processes."""
    payload = settings.payload(material)
    key = fingerprint(settings, payload, record_key)
    path = cache / f"{key}.json"
    if offline and not path.is_file():
        return _outcome(key, [], None, cached=False, error="cache_miss")
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        attempts = []
        if path.exists():
            entry = json.loads(path.read_text())
            if entry["request_sha256"] != key:
                raise ValueError("Cache fingerprint does not match its filename")
            attempts = entry["attempts"]
            for attempt in attempts:
                if attempt["status"] == "ok":
                    grade = parse_response(json.loads(attempt["raw_response"]), material)
                    return _outcome(key, attempts, grade, cached=True)
        if offline:
            return _outcome(key, attempts, None, cached=bool(attempts), error="no_valid_cached_grade")
        if attempts and not retry_failed and (len(attempts) >= max_attempts or not _retryable(attempts[-1])):
            return _outcome(key, attempts, None, cached=True, error=attempts[-1]["status"])

        if client is None:
            raise ValueError("A client is required for live scoring")
        limit = len(attempts) + max_attempts if retry_failed else max_attempts
        while len(attempts) < limit:
            attempt, grade, delay = _attempt(client, settings, payload, material)
            attempts.append(attempt)
            atomic_json(path, {"request_sha256": key, "attempts": attempts})
            if grade is not None:
                return _outcome(key, attempts, grade, cached=False)
            if not _retryable(attempt) or len(attempts) >= limit:
                break
            sleep(delay if delay is not None else min(8, 2 ** (len(attempts) - 1)))
        return _outcome(key, attempts, None, cached=False, error=attempts[-1]["status"])
