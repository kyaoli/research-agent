"""ASGI request measurements and on-demand snapshots of the workbench store."""

from time import monotonic

import psycopg
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

from research_core.observability import context, http_completed, safe_request_id

_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"}
_LABELS = ("route", "method", "status")
_REQUESTS = Counter("research_http_requests", "Completed HTTP requests.", _LABELS)
_LATENCY = Histogram(
    "research_http_request_seconds", "Full HTTP request duration, including streaming.", _LABELS,
    buckets=(.001, .0025, .005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 25, 60, 120, 300, 600),
)
RATE = Counter("research_rate_limit", "Admission decisions, including local fallback.",
               ("group", "outcome", "backend"))
SSE_CONNECTIONS = Gauge("research_sse_connections", "Currently open workbench SSE streams.")
SSE_READS = Counter("research_sse_reads", "Durable cursor reads by trigger.", ("reason",))


class ObserveRequests:
    """Wrap the framework's outer error handler so that its 500 also carries the request ID."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        candidates = headers.getlist("x-request-id")
        value = candidates[0] if len(candidates) == 1 else None
        # An accidental copy of a UUID-shaped credential must not be echoed.
        secret_headers = {"cookie", "authorization", "proxy-authorization", "x-api-key", "mcp-session-id"}
        if value and any(value in v for k, v in headers.items() if k in secret_headers):
            value = None
        identifier = safe_request_id(value)
        start = monotonic()
        status = 500
        route = "unmatched"
        method = scope["method"] if scope["method"] in _METHODS else "OTHER"

        async def observed_send(message):
            nonlocal route, status
            if message["type"] == "http.response.start":
                status = message["status"]
                route = getattr(scope.get("route"), "path", "unmatched")
                # FastAPI exposes the StaticFiles endpoint without setting scope.route.
                if isinstance(scope.get("endpoint"), StaticFiles):
                    route = "/assets/{path:path}"
                MutableHeaders(scope=message)["X-Request-ID"] = identifier
            await send(message)

        with context(request_id=identifier):
            try:
                await self.app(scope, receive, observed_send)
            finally:
                seconds = monotonic() - start
                _REQUESTS.labels(route, method, str(status)).inc()
                _LATENCY.labels(route, method, str(status)).observe(seconds)
                http_completed(method, route, status, seconds)


class ObservedApplication:
    def build_middleware_stack(self):
        return ObserveRequests(super().build_middleware_stack())


def metrics_response(store=None):
    body = generate_latest()
    if store is not None:
        # Local to this scrape: abandoned samples cannot survive a failed
        # query and concurrent requests cannot interleave their gauge updates.
        registry = CollectorRegistry()
        if store.pool is not None:
            stats = store.pool.get_stats()
            pool = Gauge("research_pg_pool_connections", "Local psycopg pool snapshot (waiting counts clients).",
                         ("state",), registry=registry)
            size, available = stats["pool_size"], stats["pool_available"]
            for key, value in (("in_use", size - available), ("available", available), ("size", size),
                               ("max", stats["pool_max"]), ("waiting", stats["requests_waiting"])):
                pool.labels(key).set(value)
        try:
            counts = store.queue_counts()
        except psycopg.OperationalError:
            # Keep local counters and pool pressure visible during database outages.
            counts = None
        readable = Gauge("research_queue_scrape_success", "1 if queue depth could be sampled.", registry=registry)
        readable.set(counts is not None)
        if counts is not None:
            depth = Gauge("research_tasks", "Current durable tasks by lane and status (shared across replicas).",
                          ("lane", "status"), registry=registry)
            for lane in ("fast", "slow", "ingest"):
                for status in ("queued", "running"):
                    depth.labels(lane, status).set(counts.get((lane, status), 0))
        body += generate_latest(registry)
    return Response(body, headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"})
