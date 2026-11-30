"""Compare agent and research with a frozen dataset on a dedicated evaluation API."""

import argparse
import fcntl
import json
import re
import time
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from eval_stage2a import ROOT, request, save, wait_task

MODES = ("agent", "research")
LIMITS = {
    "agent": {"model_requests": 6, "tool_calls": 12, "deadline_seconds": 180},
    "research": {"model_requests": 16, "tool_calls": 24, "deadline_seconds": 600, "unique_fetch_urls": 12},
}
FAILED = {"failed", "cancelled", "interrupted"}
USAGE_KEYS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens")
WEB_TOOLS = {"search_web", "fetch_web_source"}


def now():
    return datetime.now(UTC).isoformat()


def read_dataset(path):
    raw = path.read_bytes()
    gold = json.loads(raw)
    assets = {}
    for files in gold["knowledge_bases"].values():
        for name in files:
            if Path(name).name != name or not name.endswith(".md") or name in assets:
                raise ValueError(f"Invalid or repeated corpus filename: {name!r}")
            assets[name] = (path.parent / name).read_bytes()
    if [case["id"] for case in gold["questions"]] != [f"b{number:02}" for number in range(1, 11)]:
        raise ValueError("Expected all ten frozen questions in order")
    for case in gold["questions"]:
        if not set(case["document_keys"]) <= set(gold["knowledge_bases"][case["knowledge_base"]]):
            raise ValueError(f"Out-of-scope corpus file in {case['id']}")
        if not 2 <= len(case["points"]) <= 4 or len({point["id"] for point in case["points"]}) != len(case["points"]):
            raise ValueError(f"Invalid review points in {case['id']}")
    hashes = {name: sha256(content).hexdigest() for name, content in assets.items()}
    digest = sha256(raw + json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return gold, assets, hashes, digest


def setup(client, gold, assets, run, flush):
    for group, files in gold["knowledge_bases"].items():
        name = f"Stage 2B evaluation {run['run_id']} {group}"
        if group not in run["knowledge_bases"]:
            matches = [item for item in request(client, "GET", "/api/knowledge-bases")["items"] if item["name"] == name]
            if len(matches) > 1:
                raise RuntimeError(f"Ambiguous evaluation knowledge base: {name}")
            library = matches[0] if matches else request(client, "POST", "/api/knowledge-bases", json={"name": name})
            run["knowledge_bases"][group] = library["id"]
            flush()
        library_id = run["knowledge_bases"][group]
        for filename in files:
            if filename not in run["documents"]:
                upload = request(client, "POST", "/api/documents", data={"knowledge_base_id": library_id},
                                 files={"file": (filename, assets[filename], "text/markdown")})
                run["documents"][filename] = {"id": upload["document"]["id"], "ingest_id": upload.get("task_id"),
                                              "status": upload["document"]["status"]}
                flush()
            document = run["documents"][filename]
            if document["status"] != "ready" and document["ingest_id"]:
                task = wait_task(client, document["ingest_id"])
                document.update(status="ready" if task["status"] == "succeeded" else task["status"], error=task.get("error"))
                flush()
            if document["status"] != "ready":
                raise RuntimeError(f"Fixture ingest did not succeed: {filename}: {document}")
        listed = request(client, "GET", "/api/documents", params={"knowledge_base_id": library_id})["items"]
        if {item["id"] for item in listed} != {run["documents"][filename]["id"] for filename in files}:
            raise RuntimeError(f"Evaluation knowledge base has unexpected documents: {name}")


def trace_metrics(trace):
    pending, delivered = set(), set()
    starts, completions, model_completions = [], {}, []
    models = 0
    for event in trace:
        data = event["data"]
        if event["type"] == "tool.started":
            starts.append(event)
        elif event["type"] == "tool.completed":
            completions[data["call_id"]] = event
            if data["status"] in {"ok", "partial"}:
                pending.update(data.get("evidence_ids", []))
        elif event["type"] == "model.started":
            models += 1
            delivered.update(pending)
            pending.clear()
        elif event["type"] == "model.completed":
            model_completions.append(data.get("usage"))
    usage = {}
    for key in USAGE_KEYS:
        available = [item[key] for item in model_completions if item and item.get(key) is not None]
        usage[key] = {"observed_total": sum(available) if available else None, "requests_with_data": len(available)}
    return starts, completions, delivered, {"model_requests": models, "model_completions": len(model_completions),
                                           "tool_calls": len(starts), "tool_counts": dict(Counter(
                                               event["data"]["name"] for event in starts)), "trace_usage": usage}


def inspect_citation(client, citation, delivered, scope):
    evidence_id = citation["evidence_id"]
    kind = citation.get("source_kind")
    response = client.get(f"/api/evidence/{quote(evidence_id, safe=':')}")
    detail = response.json() if response.is_success else {}
    document = kind == "document"
    domain = urlsplit(citation.get("url") or "").hostname
    allowed = citation.get("document_id") in scope["document_ids"] if document else (
        kind == "web" and scope["allow_web"] and domain is not None and
        (not scope["web_domains"] or any(domain == host or domain.endswith("." + host) for host in scope["web_domains"]))
    )
    fields = ["evidence_id", "source_kind", "source_id", "snapshot_id", "locators"]
    fields += ["document_id", "file_url"] if document else ["url", "fetched_at"]
    matches = bool(detail) and all(citation.get(key) and citation[key] == detail.get(key) for key in fields)
    excerpt = citation.get("text") or ""
    return {"label": citation["label"], "evidence_id": evidence_id, "endpoint_status": response.status_code,
            "in_scope": allowed, "delivered_to_model": evidence_id in delivered,
            "locator_matches": matches, "excerpt_occurs_in_snapshot": bool(excerpt) and excerpt in detail.get("text", ""),
            "snapshot": detail or None}


def inspect(client, case, mode, task, scope, documents):
    endpoint = f"/api/tasks/{task['id']}"
    trace = request(client, "GET", f"{endpoint}/trace")["items"]
    starts, completions, delivered, metrics = trace_metrics(trace)
    result = task.get("result") or {}
    notebook = request(client, "GET", f"{endpoint}/research") if mode == "research" else None
    citation_checks = [inspect_citation(client, citation, delivered, scope) for citation in result.get("citations", [])]
    terminal = next((event for event in reversed(trace) if event["type"] in {"completed", *FAILED}), None)
    elapsed = ((datetime.fromisoformat(terminal["created_at"]) - datetime.fromisoformat(task["created_at"])).total_seconds()
               if terminal and terminal.get("created_at") and task.get("created_at") else None)
    ids_by_document = {info["id"]: name for name, info in documents.items()}
    observed = {"web_tools_used": [event["data"]["name"] for event in starts if event["data"]["name"] in WEB_TOOLS]}
    if case["id"] == "b04":
        index_events = []
        for event in completions.values():
            data = event["data"]
            for evidence_id in data.get("evidence_ids", []):
                response = client.get(f"/api/evidence/{quote(evidence_id, safe=':')}")
                if response.is_success and ids_by_document.get(response.json().get("document_id")) == "link-index.md":
                    index_events.append(event["seq"])
                    break
        observed["index_evidence_tool_sequences"] = index_events
        observed["identifier_followup_sequences"] = [event["seq"] for event in starts
            if index_events and event["seq"] > min(index_events) and
            event["data"]["name"] in {"search_documents", "read_source"} and
            re.search(r"\bQX[-‐‑–]491\b", (event["data"].get("arguments") or {}).get("query", ""), re.I)]
    if case.get("explicit_url"):
        observed["explicit_fetch"] = [{"start": event, "completion": completions.get(event["data"]["call_id"])}
            for event in starts if event["data"]["name"] == "fetch_web_source" and
            (event["data"].get("arguments") or {}).get("url") == case["explicit_url"]]
    return {"trace": trace, "research_work": notebook, "result": task.get("result"), "error": task.get("error"),
            "status": task["status"], "budget_limits": LIMITS[mode], "metrics": {**metrics,
                "elapsed_seconds_including_queue": elapsed, "timings": result.get("timings"), "usage": result.get("usage")},
            "citation_checks": citation_checks, "observations": observed,
            "review": {point["id"]: {"coverage": None, "support": None} for point in case["points"]}}


def summarize(run):
    summary = {}
    for mode in MODES:
        rows = [entry for entry in run["cases"].values() if entry["mode"] == mode]
        attempts = [attempt for entry in rows for attempt in entry["attempts"]]
        latest = [entry["attempts"][-1] for entry in rows if entry["attempts"]]
        summary[mode] = {"attempts_retained": len(attempts), "latest": dict(Counter(
            attempt.get("status", "unknown") for attempt in latest)), "review_pending": True}
    return summary


def validate_revision(client, gold, assets, run, revision):
    needs_submission = False
    for case in gold["questions"]:
        key = f"{case['id']}:research"
        entry = run["cases"].get(key)
        baseline = (entry or {}).get("attempts", [])
        if not baseline or not baseline[0].get("task_id") or baseline[0].get("status") not in FAILED | {"succeeded"}:
            raise RuntimeError(f"Revision requires a terminal first attempt for {key}")
        expected = {"question": case["question"], "mode": "research", "allow_web": case["allow_web"],
                    "web_domains": case.get("web_domains", []),
                    "document_ids": [run["documents"][name]["id"] for name in case["document_keys"]]}
        if entry["payload"] != expected:
            raise RuntimeError(f"Saved request differs from the frozen dataset for {key}")
        matching = [item for item in baseline if item.get("research_revision") == revision]
        if len(matching) > 1:
            raise RuntimeError(f"Duplicate saved revision {revision} for {key}")
        needs_submission |= not matching or not matching[0].get("task_id")
    if not needs_submission:
        return
    for group, files in gold["knowledge_bases"].items():
        library_id = run["knowledge_bases"][group]
        listed = request(client, "GET", "/api/documents", params={"knowledge_base_id": library_id})["items"]
        documents = {run["documents"][name]["id"]: name for name in files}
        if {item["id"] for item in listed} != documents.keys() or any(item["status"] != "ready" for item in listed):
            raise RuntimeError(f"Frozen corpus membership or readiness changed for {group}")
        for document_id, name in documents.items():
            response = client.get(f"/api/documents/{quote(document_id, safe='')}/file")
            response.raise_for_status()
            if response.content != assets[name]:
                raise RuntimeError(f"Frozen corpus content changed for {name}")


def run_evaluation(client, args, gold, assets, run, flush):
    revision = args.research_revision
    if revision:
        validate_revision(client, gold, assets, run, revision)
    elif args.execute:
        setup(client, gold, assets, run, flush)
    for case in gold["questions"]:
        if args.only and case["id"] not in args.only:
            continue
        for mode in args.mode or MODES:
            key = f"{case['id']}:{mode}"
            entry = run["cases"].get(key)
            if entry is None:
                if not args.execute:
                    continue
                scope = {"document_ids": [run["documents"][name]["id"] for name in case["document_keys"]],
                         "allow_web": case["allow_web"], "web_domains": case.get("web_domains", [])}
                entry = {"mode": mode, "question_id": case["id"], "attempts": [],
                         "payload": {"question": case["question"], "mode": mode, **scope}}
                run["cases"][key] = entry
                flush()
            attempts = entry["attempts"]
            if not attempts and not args.execute:
                continue
            if revision:
                attempt = next((item for item in attempts if item.get("research_revision") == revision), None)
                if attempt is None:
                    attempt = {"idempotency_key": f"stage2b-{run['run_id']}-{case['id']}-research-rev-{revision}",
                               "created_at": now(), "research_revision": revision}
                    attempts.append(attempt)
                    flush()
            elif not attempts or (args.execute and args.retry_failed and not attempts[-1].get("research_revision")
                                  and attempts[-1].get("status") in FAILED):
                attempt = {"idempotency_key": f"stage2b-{run['run_id']}-{case['id']}-{mode}-{len(attempts) + 1}",
                           "created_at": now()}
                attempts.append(attempt)
                flush()
            else:
                attempt = attempts[-1]
            try:
                if not attempt.get("task_id"):
                    if attempt.get("research_revision") and not revision:
                        continue
                    if not args.execute:
                        continue
                    if "conversation_id" not in attempt:
                        conversation = request(client, "POST", "/api/conversations", json={
                            "knowledge_base_id": run["knowledge_bases"][case["knowledge_base"]]})
                        attempt["conversation_id"] = conversation["id"]
                        flush()
                    created = request(client, "POST", "/api/questions", json={**entry["payload"],
                        "conversation_id": attempt["conversation_id"]}, headers={"Idempotency-Key": attempt["idempotency_key"]})
                    attempt["task_id"] = created["task_id"]
                    flush()
                task_id = attempt["task_id"]
                task = wait_task(client, task_id, timeout=args.timeout) if args.execute else request(
                    client, "GET", f"/api/tasks/{task_id}")
                if attempt.get("status") != task["status"] or "trace" not in attempt:
                    attempt.update(status=task["status"], result=task.get("result"), error=task.get("error"))
                    flush()
                    if task["status"] not in {"queued", "running"}:
                        attempt.update(inspect(client, case, mode, task, entry["payload"], run["documents"]))
                print(f"{key} {task_id} {task['status']}", flush=True)
            except (httpx.HTTPError, RuntimeError, KeyError, ValueError) as error:
                attempt.setdefault("observer_errors", []).append({"at": now(), "type": type(error).__name__,
                                                                   "message": str(error)})
                print(f"{key}: {error}", flush=True)
            flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Dedicated evaluation API URL")
    parser.add_argument("--gold", type=Path, default=ROOT / "tests/fixtures/stage2b/gold.json")
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/stage2b/answers.json")
    parser.add_argument("--only", nargs="+", choices=[f"b{number:02}" for number in range(1, 11)])
    parser.add_argument("--mode", action="append", choices=MODES, help="Filter modes; default is both")
    parser.add_argument("--timeout", type=float, default=700, help="Maximum wait per task in seconds")
    parser.add_argument("--check-gold", action="store_true", help="Validate and hash fixtures offline")
    parser.add_argument("--execute", action="store_true", help="Allow new cases on this isolated API; incurs model/provider usage")
    repeat = parser.add_mutually_exclusive_group()
    repeat.add_argument("--retry-failed", action="store_true",
                        help="Add a fresh attempt for a previously saved failure (requires --execute)")
    repeat.add_argument("--research-revision", metavar="ID", help="Append one fresh research attempt per case for this revision")
    args = parser.parse_args()
    if args.retry_failed and not args.execute:
        parser.error("--retry-failed requires --execute")
    if args.research_revision is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", args.research_revision):
            parser.error("--research-revision requires a safe identifier of 1–48 characters")
        if not args.execute or args.mode != ["research"] or args.only or args.check_gold:
            parser.error("--research-revision requires --execute --mode research and all ten cases")
    gold, assets, hashes, digest = read_dataset(args.gold)
    if args.check_gold:
        print(json.dumps({"dataset_sha256": digest, "documents": hashes, "cases": len(gold["questions"])}, indent=2))
        return
    if not args.base_url:
        parser.error("--base-url is required except with --check-gold")
    url = urlsplit(args.base_url)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
        parser.error("--base-url must be an HTTP(S) API origin without credentials, query or fragment")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.with_suffix(args.output.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = {"schema_version": 1, "base_url": args.base_url.rstrip("/"), "dataset_sha256": digest}
        if args.output.exists():
            run = json.loads(args.output.read_text())
            if any(run.get(key) != value for key, value in identity.items()):
                parser.error("output has a different API, dataset, or schema; use a new output path")
        elif args.research_revision:
            parser.error("--research-revision requires an existing output with the complete first round")
        elif args.execute:
            run = {**identity, "run_id": uuid4().hex, "started_at": now(), "document_sha256": hashes,
                   "gold": gold, "knowledge_bases": {}, "documents": {}, "cases": {}}
            save(args.output, run)
        else:
            parser.error("output does not exist; --execute explicitly authorizes new evaluation tasks")

        def flush():
            run["summary"] = summarize(run)
            save(args.output, run)

        with httpx.Client(base_url=run["base_url"], timeout=30, trust_env=False) as client:
            run_evaluation(client, args, gold, assets, run, flush)
        print(json.dumps(summarize(run), indent=2))


if __name__ == "__main__":
    main()
