"""Run isolated multi-user load experiments on Tailnet. See docs/load-test-report.md."""

import argparse
import asyncio
import json
import platform
import signal
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from research_core import DeepSeekWebProvider, WebResearch, WebScope, web_provider
from scripts.load_test_cluster import QA, RESEARCH, WEB_URL, cluster
from research_core.pipeline_metrics import CACHE_EVENTS
from scripts.verify_stage2_cluster import until


def percentiles(seconds):
    return {f"p{q}_ms": round(float(np.percentile(seconds, q)) * 1000, 2) for q in (50, 95, 99)}


def completed(user, task_id):
    path = "/api/tasks/" + task_id
    response = user.http.get(path + "/events").raise_for_status()
    events = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")]
    received = time.perf_counter()
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    result = user.http.get(path).raise_for_status().json()
    if result["status"] != "succeeded" or events[-1]["type"] != "completed":
        raise RuntimeError(f"Fixture task ended with {result['status']}, {result.get('error')}")
    assert not result["result"]["degraded"] and result["result"]["citations"]
    return events, received, datetime.fromisoformat(result["created_at"])


def lane_comparison(h):
    results = {}
    for topology in ("mixed", "isolated"):
        if topology == "mixed":
            h.launch_worker(2, 0, mixed=True)
        else:
            h.launch_worker(1, 0)
            h.launch_worker(0, 1)
        # Identical weights/graph warm-up: run both modes on their actual worker processes.
        warm = h.tenant("warm-" + topology)
        for mode, question in (("rag", QA), ("research", RESEARCH)):
            task_id = h.ask(warm, question, mode).raise_for_status().json()["task_id"]
            completed(warm, task_id)
        slow = [h.tenant(f"{topology}-slow-{i}") for i in range(4)]
        fast = [h.tenant(f"{topology}-fast-{i}") for i in range(8)]
        model_calls = h.peer.calls["/chat/completions"]
        slow_ids = [h.ask(user, RESEARCH, "research").raise_for_status().json()["task_id"] for user in slow]
        slots = 2 if topology == "mixed" else 1
        until(lambda: h.db.execute("SELECT count(*) FROM tasks WHERE lane='slow' AND status='running'").fetchone()[0] == slots)
        barrier = threading.Barrier(len(fast))

        def rag(user):
            barrier.wait()
            started = time.perf_counter()
            tid = h.ask(user).raise_for_status().json()["task_id"]
            events, received, created = completed(user, tid)
            claim = next(e for e in events if e["data"].get("stage") == "retrieving")
            return (datetime.fromisoformat(claim["created_at"]) - created).total_seconds(), received - started

        with ThreadPoolExecutor(max_workers=len(fast)) as pool:
            rows = list(pool.map(rag, fast))
        for user, tid in zip(slow, slow_ids, strict=True):
            completed(user, tid)
        results[topology] = {"slow": len(slow), "fast": len(fast), "total_slots": 2,
                             "model_calls": h.peer.calls["/chat/completions"] - model_calls,
                             "queue": percentiles([row[0] for row in rows]),
                             "e2e": percentiles([row[1] for row in rows])}
        h.stop_workers()
        print(f"A {topology} {json.dumps(results[topology])}", file=sys.stderr, flush=True)
    return results


def cache_comparison(h):
    library = h.library
    redis_cache = library.cache
    owner_id = h.tenant("cache-reader").id
    origins = Counter()
    counter_lock = threading.Lock()

    def counted(func, key):
        def call(*args, **kwargs):
            with counter_lock:
                origins[key] += 1
            return func(*args, **kwargs)
        return call

    def search():
        rows = library.search(h.corpus, QA, owner_id=owner_id)
        assert not rows.degraded and len(rows.results) == 8

    def fetch():
        page = asyncio.run(web.fetch(uuid4().hex, scope=WebScope(), owner_id=owner_id, url=WEB_URL,
                                     explicit_urls=[WEB_URL]))
        assert page.evidence

    def single(operation, barrier=None):
        if barrier:
            barrier.wait()
        started = time.perf_counter()
        operation()
        return time.perf_counter() - started

    data = {}
    with ExitStack() as stack:
        stack.enter_context(patch.object(web_provider, "PROVIDER_URL", h.env["CPA_BASE_URL"]))
        web = WebResearch(library.data_dir, DeepSeekWebProvider(h.peer.key), cache=redis_cache)
        for obj, name, label in ((library._embedder, "embed_query", "embedding"), (library._reranker, "score", "rerank")):
            stack.enter_context(patch.object(obj, name, counted(getattr(obj, name), label)))
        # Warm model sessions, tokenize/Jieba paths, SQLite and the local HTTP fixture.
        for kind, operation in (("retrieval", search), ("web", fetch)):
            data[kind] = {}
            operation()
            for phase, parallel, cache in (("no_cache", 1, False), ("hot", 1, True),
                                           ("burst_no_cache", 12, False), ("burst_cold_singleflight", 12, True)):
                keys = list(h.redis.scan_iter(match=f"{redis_cache.prefix}:*"))
                if keys:
                    h.redis.delete(*keys)
                library.cache = web.cache = redis_cache if cache else None
                if phase == "hot":
                    operation()
                def counts():
                    return {s.labels["event"]: int(s.value) for family in CACHE_EVENTS.collect()
                            for s in family.samples if s.name.endswith("_total") and s.labels["cache"] == kind}

                cache_before = counts()
                before = origins.copy()
                calls = h.peer.calls["/v1/tools/fetch"]
                with ThreadPoolExecutor(max_workers=parallel) as pool:
                    barrier = threading.Barrier(parallel) if parallel > 1 else None
                    started = time.perf_counter()
                    samples = list(pool.map(lambda _: single(operation, barrier), range(12)))
                    wall = time.perf_counter() - started
                actual = {"embedding": origins["embedding"] - before["embedding"],
                          "rerank": origins["rerank"] - before["rerank"],
                          "web": h.peer.calls["/v1/tools/fetch"] - calls}
                expected = 0 if phase == "hot" else 1 if cache else 12
                assert actual["web" if kind == "web" else "embedding"] == expected
                if kind == "retrieval":
                    assert actual["rerank"] == expected
                cache_delta = {event: n - cache_before.get(event, 0) for event, n in counts().items()}
                if cache:
                    assert cache_delta.get("hit", 0) == 12 - expected and cache_delta.get("miss", 0) == expected
                data[kind][phase] = {**percentiles(samples), "qps": round(12 / wall, 2), "n": 12,
                                     "origins": actual, "cache_events": cache_delta}
            library.cache = web.cache = redis_cache

        # Keep the same reader, query, model and KB. Reindex just one document:
        # the generation change must issue a new retrieval and return new evidence.
        first = library.search(h.corpus, QA, owner_id=owner_id)
        replaced = first.results[0].document_id
        old_ids = {e.evidence_id for e in first.results if e.document_id == replaced}
        baseline = origins.copy()
        search()
        assert origins == baseline
        library.ingest(replaced, reindex=True)
        latest = library.search(h.corpus, QA, owner_id=owner_id)
        new_ids = {e.evidence_id for e in latest.results if e.document_id == replaced}
        assert not latest.degraded and new_ids and new_ids.isdisjoint(old_ids)
        search()
        delta = origins - baseline
        assert delta == {"embedding": 1, "rerank": 1}
        data["generation_change"] = {"old_evidence": len(old_ids), "new_evidence": len(new_ids),
                                     "overlap": len(old_ids & new_ids), "origins_after_reindex": dict(delta)}
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write credential-free result JSON at this path")
    parser.add_argument("--experiments", choices=["all", "ab", "cd"], default="all")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with cluster() as h:
        result = {"environment": {**h.versions, "python": platform.python_version(), "fastembed": version("fastembed"),
                                  "onnxruntime": version("onnxruntime"), "kernel": platform.release()}}
        if args.experiments in ("ab", "all"):
            result["A"] = lane_comparison(h)
            result["B"] = cache_comparison(h)
            print("B", json.dumps(result["B"]), file=sys.stderr, flush=True)
        if args.experiments in ("cd", "all"):
            from scripts.load_test_mixed import run_mixed

            h.launch_worker(4, 0)
            result.update(run_mixed(h))
        output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(output + "\n")
    print(output)


if __name__ == "__main__":
    main()
