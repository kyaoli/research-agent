"""Process-local measurements of committed task transitions and work at the origin."""

from datetime import datetime

from prometheus_client import Counter, Histogram

from .observability import event


# Slow research may run for several minutes. Keep millisecond resolution for cache
# and CPU paths while leaving finite upper bounds on research queue/terminal tails.
BUCKETS = (.001, .003, .01, .025, .05, .1, .25, .5, 1, 2, 3, 5, 8, 12, 20, 30, 45, 60,
           90, 120, 180, 300, 600, 1200)
QUEUE_WAIT = Histogram("research_task_queue_wait_seconds", "Enqueue to committed claim.", ["lane"], buckets=BUCKETS)
DURATION = Histogram("research_task_duration_seconds", "Enqueue to terminal event, including queue time.",
                     ["lane", "mode", "status"], buckets=BUCKETS)
LEASE_RECOVERIES = Counter("research_lease_recoveries", "Expired running leases reconciled.", ["lane"])
HYBRID_SEARCH = Histogram("research_hybrid_search_seconds", "Uncached hybrid searches, including reranking.",
                          buckets=BUCKETS)
RERANK = Histogram("research_rerank_seconds", "Cross-encoder scoring attempts.", buckets=BUCKETS)
QDRANT_DEGRADATIONS = Counter("research_qdrant_degradations", "Vector store searches falling back to lexical.")
WEB_FETCH = Histogram("research_web_fetch_seconds", "External provider fetches, excluding cache hits.",
                      ["status"], buckets=BUCKETS)
CACHE_EVENTS = Counter("research_cache_events", "Validated cache hits, origin misses, contended lookups and failures.",
                       ["cache", "event"])
CIRCUIT_BREAKS = Counter("research_graph_circuit_breaks", "Committed LangGraph circuit breaker events.")
TOKENS = Counter("research_model_tokens", "Provider-reported token usage. Kinds may overlap.", ["kind"])


def cache_event(cache: str, outcome: str) -> None:
    CACHE_EVENTS.labels(cache, outcome).inc()
    event("cache.lookup", cache=cache, outcome=outcome)


def task_transition(name: str, *, request_id: str, task_id: str, lane: str, mode: str,
                    status: str, worker_id: str | None, created_at: str, occurred_at: str) -> None:
    if lane not in {"fast", "slow", "ingest"}:
        lane = "other"
    if status not in {"queued", "running", "succeeded", "failed", "cancelled", "interrupted"}:
        status = "other"
    if mode not in ("rag", "agent", "research", "ingest"):
        mode = "other"
    if name in {"task.claimed", "task.terminal"}:
        try:
            elapsed = (datetime.fromisoformat(occurred_at) - datetime.fromisoformat(created_at)).total_seconds()
        except (TypeError, ValueError):
            # Legacy imports preserve timestamp strings verbatim. Keep the
            # lifecycle log even when a duration cannot be reconstructed.
            elapsed = None
        if elapsed is not None and elapsed >= 0:
            histogram = QUEUE_WAIT.labels(lane) if name == "task.claimed" else DURATION.labels(lane, mode, status)
            histogram.observe(elapsed)
    elif name == "task.lease_recovered":
        LEASE_RECOVERIES.labels(lane).inc()
    event(name, request_id=request_id, task_id=task_id, lane=lane, mode=mode, status=status, worker_id=worker_id)


def model_event(name: str, data: dict) -> None:
    if name == "graph.decision" and data.get("node") == "circuit_breaker":
        CIRCUIT_BREAKS.inc()
    usage = data.get("usage")
    if name == "model.completed" and isinstance(usage, dict):
        for kind in ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens"):
            amount = usage.get(kind)
            if type(amount) is int and 0 <= amount <= 2**53 - 1:
                TOKENS.labels(kind).inc(amount)
