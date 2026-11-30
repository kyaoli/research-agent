"""Mixed authenticated HTTP workload and independent checks for the multi-user benchmark."""

import json
import math
import os
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
from prometheus_client.parser import text_string_to_metric_families


def quantiles_ms(seconds):
    ordered = sorted(seconds)
    return {f"p{p}": round(1000 * ordered[math.ceil(p * len(ordered) / 100) - 1], 2)
            for p in (50, 95, 99)}


def scrape(client, origin):
    response = client.get(origin + "/metrics").raise_for_status()
    return {(s.name, tuple(sorted(s.labels.items()))): s.value
            for family in text_string_to_metric_families(response.text)
            for s in family.samples if not s.name.endswith("_created")}


def value(snapshot, name, **labels):
    return snapshot.get((name, tuple(sorted(labels.items()))), 0)


def worker_child_cpu(h):
    # Linux accounts a terminated/reaped child's CPU to its parent in cutime/cstime.
    ticks = 0
    for _, proc in h.workers:
        fields = Path(f"/proc/{proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
        ticks += int(fields[13]) + int(fields[14])
    return ticks / os.sysconf("SC_CLK_TCK")


@contextmanager
def sample_usage(h, client):
    peaks = Counter()
    finished = threading.Event()

    def watch():
        while not finished.is_set():
            for role, url in (("api", h.api), ("worker", h.workers[0][0])):
                metrics = scrape(client, url)
                readings = {"pool": value(metrics, "research_pg_pool_connections", state="in_use"),
                            "pool_waiters": value(metrics, "research_pg_pool_connections", state="waiting"),
                            "sse": value(metrics, "research_sse_connections"),
                            "queue": value(metrics, "research_tasks", lane="fast", status="queued"),
                            "running": value(metrics, "research_tasks", lane="fast", status="running")}
                for field, reading in readings.items():
                    key = f"{role}_{field}"
                    peaks[key] = max(peaks[key], reading)
            peaks["samples"] += 1
            finished.wait(.4)

    with ThreadPoolExecutor(max_workers=1) as pool:
        sampling = pool.submit(watch)
        try:
            yield peaks
        finally:
            finished.set()
            sampling.result()


def histogram_check(tasks, histogram_deltas):
    """Compare every cumulative Prometheus bucket to timestamps consumed over HTTP."""
    histograms = {}
    for field, name in (("duration", "research_task_duration_seconds_bucket"),
                        ("queue", "research_task_queue_wait_seconds_bucket")):
        buckets = sorted((upper, n) for (metric, upper), n in histogram_deltas.items() if metric == name)
        assert buckets and all(n == sum(t[field] <= bound for t in tasks) for bound, n in buckets)
        envelopes = {}
        for p in (50, 95, 99):
            idx = next(i for i, (_, n) in enumerate(buckets) if n >= math.ceil(len(tasks)*p/100))
            upper, count = buckets[idx]
            lower, prev = buckets[idx-1] if idx else (0, 0)
            estimate = lower + (upper-lower) * (len(tasks)*p/100-prev)/(count-prev) if math.isfinite(upper) else lower
            envelopes[str(p)] = {"bucket_s": [lower, upper if math.isfinite(upper) else "+Inf"],
                                 "prom_estimate_ms": round(estimate*1000, 2)}
        histograms[field] = {"exact_client_event_ms": quantiles_ms(t[field] for t in tasks),
                             "buckets_checked": len(buckets), "quantiles": envelopes}

    return histograms


def check_logs(directory, tasks, secrets, expected_misses):
    """Require one submission, claim and publication chain per accepted task."""
    by_task = defaultdict(set)
    by_request = defaultdict(set)
    worker_ids = defaultdict(set)
    expected = {t["task_id"]: t["request_id"] for t in tasks}
    for path in directory.glob("*.log"):
        raw = path.read_text(errors="replace")
        assert not any(secret and secret in raw for secret in secrets), "Credential or body marker found in service log"
        for line in raw.splitlines():
            if not line.startswith("{"):
                continue
            entry = json.loads(line)
            tid = entry.get("task_id")
            role = path.name.partition("-")[0]
            name, rid = entry.get("event"), entry.get("request_id")
            if role == "api" and ((name == "rate.decision" and entry.get("group") == "question") or
                                  (name == "http.completed" and entry.get("route") == "/api/questions")):
                by_request[rid].add(name)
            if tid in expected and rid == expected[tid]:
                by_task[tid].add((role, name))
                if role == "worker" and name in {"task.claimed", "cache.lookup", "task.terminal"}:
                    worker_ids[tid].add(entry.get("worker_id"))
    required = {("api", "task.dispatched"), ("worker", "task.claimed"),
                ("worker", "cache.lookup"), ("worker", "task.terminal")}
    for tid, rid in expected.items():
        assert required <= by_task[tid], "Incomplete dispatch to terminal correlation"
        assert by_request[rid] == {"http.completed", "rate.decision"}, "Missing submission request or admission"
        assert len(worker_ids[tid]) == 1 and None not in worker_ids[tid], "Inconsistent worker identity"
    cold_traces = sum(("worker", "retrieval.completed") in by_task[tid] for tid in expected)
    assert cold_traces == expected_misses
    return {"traced_tasks": len(expected), "cold_traces": cold_traces, "secret_canaries": len(secrets),
            "logs_scanned": len(list(directory.glob("*.log")))}


def run_mixed(h):
    client_latencies = defaultdict(list)
    tasks = []
    http_statuses = Counter()
    secrets = set()
    lock = threading.Lock()
    canary = "private-load-question-" + uuid4().hex
    query = "battery life " + canary

    def checked(response, op, start):
        with lock:
            client_latencies[op].append(time.perf_counter() - start)
            http_statuses[response.status_code] += 1
        response.raise_for_status()
        return response

    def finish(user, response, req_id, begin):
        assert response.headers["x-request-id"] == req_id
        tid = response.json()["task_id"]
        path = "/api/tasks/" + tid
        start = time.perf_counter()
        response = checked(user.http.get(path + "/events", timeout=180), "sse", start)
        events = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")]
        assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
        assert events[-1]["type"] == "completed"
        start = time.perf_counter()
        task = checked(user.http.get(path), "result", start).json()
        wall = time.perf_counter() - begin
        assert task["status"] == "succeeded" and task["result"]["citations"] and not task["result"]["degraded"]
        created = datetime.fromisoformat(task["created_at"])
        queue = next(event for event in events if event["data"].get("stage") == "retrieving")
        timings = task["result"]["timings"]
        record = {"retrieval": timings["retrieval_ms"] / 1000, "generation": timings["generation_ms"] / 1000,
                  "task_id": tid, "request_id": req_id, "wall": wall,
                  "queue": (datetime.fromisoformat(queue["created_at"]) - created).total_seconds(),
                  "duration": (datetime.fromisoformat(events[-1]["created_at"]) - created).total_seconds()}
        with lock:
            tasks.append(record)

    def ask(user, *, flood=False):
        req_id = uuid4().hex
        begin = time.perf_counter()
        response = h.ask(user, question=query, headers={"X-Request-ID": req_id, "Idempotency-Key": uuid4().hex})
        if flood and response.status_code == 429:
            assert int(response.headers["retry-after"]) >= 1
            return 429
        checked(response, "submit", begin)
        finish(user, response, req_id, begin)
        return 202

    def visit(user):
        start = time.perf_counter()
        checked(user.http.post("/api/auth/login", json={"username": user.username, "password": user.password}),
                "login", start)
        with lock:
            secrets.add(user.http.cookies["research_session"])
        for _ in range(2):
            ask(user)

    levels = []
    counts = Counter()
    histogram_deltas = Counter()
    with httpx.Client(trust_env=False, timeout=20) as scraper:
        worker_url = h.workers[0][0]

        def snapshots():
            return scrape(scraper, h.api), scrape(scraper, worker_url)

        def tally(before, after):
            api0, worker0 = before
            api1, worker1 = after
            def diff(first, last, name, **labels):
                return value(last, name, **labels) - value(first, name, **labels)
            for code in (202, 429):
                counts[f"http_{code}"] += diff(api0, api1, "research_http_requests_total",
                                               route="/api/questions", method="POST", status=str(code))
            for outcome in ("allowed", "rejected"):
                counts["rate_" + outcome] += diff(api0, api1, "research_rate_limit_total",
                                                  group="question", outcome=outcome, backend="redis")
            for kind in ("input_tokens", "output_tokens", "total_tokens"):
                counts[kind] += diff(worker0, worker1, "research_model_tokens_total", kind=kind)
            for outcome in ("hit", "miss"):
                counts[outcome] += diff(worker0, worker1, "research_cache_events_total", cache="retrieval", event=outcome)
            for (name, labels), reading in worker1.items():
                if name in {"research_task_duration_seconds_bucket", "research_task_queue_wait_seconds_bucket"}:
                    tags = dict(labels)
                    if tags["lane"] == "fast" and tags.get("status", "succeeded") == "succeeded":
                        histogram_deltas[(name, float(tags["le"]))] += reading - worker0.get((name, labels), 0)
            counts["completions"] += diff(worker0, worker1, "research_task_duration_seconds_count",
                                          lane="fast", mode="rag", status="succeeded")

        # Warm the worker's ONNX sessions and runner import caches outside every measured cohort.
        warm = h.tenant("mixed-warm")
        ask(warm)
        tasks.clear()
        for n in (10, 20, 30):
            users = [h.tenant(f"mixed-{n}-{i}") for i in range(n)]
            secrets.update(u.password for u in users)
            secrets.update(u.http.cookies["research_session"] for u in users)
            client_latencies.clear()
            http_statuses.clear()
            before = snapshots()
            start_child = worker_child_cpu(h)
            offset = len(tasks)
            with sample_usage(h, scraper) as peaks:
                start = time.perf_counter()
                with ThreadPoolExecutor(max_workers=n) as pool:
                    list(pool.map(visit, users))
                elapsed = time.perf_counter() - start
            child_cpu = worker_child_cpu(h) - start_child
            after = snapshots()
            tally(before, after)
            rows = tasks[offset:]
            requests = sum(map(len, client_latencies.values()))
            assert requests == 7*n and len(rows) == 2*n
            cpu = [value(y, "process_cpu_seconds_total") - value(x, "process_cpu_seconds_total")
                   for x, y in zip(before, after)]
            hybrid = (value(after[1], "research_hybrid_search_seconds_sum") -
                      value(before[1], "research_hybrid_search_seconds_sum"))
            levels.append({"users": n, "requests": requests, "http_statuses": dict(http_statuses),
                           "unexpected_errors": sum(n for code, n in http_statuses.items() if code >= 400), "seconds": round(elapsed, 3),
                           "qps": round(requests/elapsed, 3), "tasks_per_second": round(len(rows)/elapsed, 3),
                           "http_ms": quantiles_ms([v for values in client_latencies.values() for v in values]),
                           "per_route_ms": {k: quantiles_ms(v) for k, v in client_latencies.items()},
                           "client_task_ms": quantiles_ms(r["wall"] for r in rows),
                           "queue_ms": quantiles_ms(r["queue"] for r in rows),
                           "worker_retrieval_ms": quantiles_ms(r["retrieval"] for r in rows),
                           "worker_generation_ms": quantiles_ms(r["generation"] for r in rows),
                           "api_cpu_s": round(cpu[0], 2), "worker_cpu_s": round(cpu[1], 2),
                           "reaped_child_cpu_s": round(child_cpu, 2), "hybrid_origin_s": round(hybrid, 3),
                           "sampled_peaks": dict(peaks)})

        # Separate identities and a fresh 60 s window for an exact admission oracle.
        noisy, quiet = h.tenant("mixed-flood"), h.tenant("mixed-quiet")
        before = snapshots()
        with ThreadPoolExecutor(max_workers=13) as pool:
            futures = [pool.submit(ask, noisy, flood=True) for _ in range(12)]
            quiet_future = pool.submit(ask, quiet, flood=True)
            flood_codes = Counter(job.result() for job in futures)
            quiet_code = quiet_future.result()
        after = snapshots()
        tally(before, after)
        assert flood_codes == {202: 4, 429: 8} and quiet_code == 202

    assert counts["http_202"] == counts["rate_allowed"] == counts["completions"] == len(tasks)
    # The local model peer supplies fixed per-call usage; all measured fixed answers
    # must actually invoke the model and return at least one valid citation.
    for kind, each in (("input_tokens", 120), ("output_tokens", 20), ("total_tokens", 140)):
        assert counts[kind] == each * len(tasks), f"Provider/worker usage disagreement: {kind}"
    assert counts["http_429"] == counts["rate_rejected"] == flood_codes[429]
    # Cold then hot per ordinary identity. Flood may wait on singleflight, but each
    # identity has one distinct key and the measured corpus never changes generation.
    expected_misses = sum(level["users"] for level in levels) + 2
    assert counts["miss"] == expected_misses and counts["hit"] == len(tasks) - expected_misses, counts
    histograms = histogram_check(tasks, histogram_deltas)
    secrets.update(h.secrets)
    secrets.add(canary)
    logs = check_logs(h.directory, tasks, secrets, expected_misses)
    return {"C": {"levels": levels, "flood": {"accepted": flood_codes[202], "rejected": flood_codes[429],
                                               "quiet": quiet_code}},
            "D": {"metrics": dict(counts), "client_tasks": len(tasks), "client_cold_keys": expected_misses,
                  "histograms": histograms, **logs}}
