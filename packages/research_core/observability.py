"""Correlation context and the allowlisted JSON records shared by API, workers and MCP."""

import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

_TRACE = ContextVar("research_trace", default={})
_UUID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})", re.I)
_WORKER = re.compile(r"[0-9]{1,10}:(?:fast|slow|answer|ingest):[a-f0-9]{32}")
_FIELDS = {
    "lane": {"fast", "slow", "ingest"},
    "mode": {"rag", "agent", "research", "ingest", "other"},
    "status": {"queued", "running", "succeeded", "failed", "cancelled", "interrupted",
               "ok", "degraded", "error", "timeout"},
    "cache": {"retrieval", "web"},
    "outcome": {"hit", "miss", "wait", "degraded", "allowed", "rejected"},
    "group": {"auth", "write", "question", "mcp"},
    "backend": {"redis", "local"},
}
_EVENTS = {"task.dispatched", "task.claimed", "task.terminal", "task.lease_recovered",
           "cache.lookup", "retrieval.completed", "web.fetch", "rate.decision"}

_log = logging.getLogger("research.audit")
_log.propagate = False
_log.setLevel(logging.INFO)
if not _log.handlers:
    _log.addHandler(logging.StreamHandler())


def safe_request_id(value: str | None) -> str:
    return value if value and _UUID.fullmatch(value) else uuid4().hex


def request_id() -> str | None:
    return _TRACE.get().get("request_id")


def _fields(values):
    safe = {}
    for key, value in values.items():
        if not isinstance(value, str):
            continue
        if key in {"task_id", "request_id"} and _UUID.fullmatch(value):
            safe[key] = value
        elif key == "worker_id" and (_WORKER.fullmatch(value) or _UUID.fullmatch(value)):
            safe[key] = value
        elif value in _FIELDS.get(key, ()):
            safe[key] = value
    return safe


@contextmanager
def context(**values):
    # Explicit None clears an inherited field. This also isolates legacy tasks
    # lacking a request identifier from whichever request triggered recovery.
    inherited = {k: v for k, v in _TRACE.get().items() if k not in values}
    token = _TRACE.set({**inherited, **_fields(values)})
    try:
        yield
    finally:
        _TRACE.reset(token)


def _write(name, fields):
    record = {"timestamp": datetime.now(UTC).isoformat(), "event": name, **_TRACE.get(), **fields}
    _log.info(json.dumps(record, separators=(",", ":")))


def event(name: str, **values):
    if name in _EVENTS:
        _write(name, _fields(values))


def http_completed(method, route_template, status, seconds):
    # Only the ASGI middleware supplies these: normalized method, registered
    # route template (or unmatched), numeric wire status and monotonic latency.
    _write("http.completed", {"method": method, "route": route_template,
                              "status": status, "duration_ms": round(seconds * 1000, 2)})


@contextmanager
def service_logging():
    """Keep arbitrary SDK diagnostics, exception text, URLs and session IDs out of service logs."""
    previous = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        if record.name == _log.name:
            return record
        # A psycopg/HTTP/MCP error may include a DSN, signed URL or full
        # message. Log its category and severity while keeping text private.
        component = record.name.partition(".")[0]
        if component not in {"apps", "asyncio", "fastapi", "httpcore", "httpx", "langgraph", "mcp", "psycopg",
                             "psycopg_pool", "qdrant_client", "redis", "research_core", "starlette", "uvicorn"}:
            component = "library"
        record.msg = json.dumps({"timestamp": datetime.now(UTC).isoformat(), "event": "service.diagnostic",
                                 "level": record.levelname, "component": component, "line": record.lineno,
                                 **_TRACE.get()}, separators=(",", ":"))
        record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
        return record

    logging.setLogRecordFactory(factory)
    try:
        yield
    finally:
        logging.setLogRecordFactory(previous)
