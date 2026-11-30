"""Run the frozen Stage 2A development tasks through an isolated real API.

Calls the configured model and DeepSeek web APIs. Saves task IDs before waiting,
so rerunning the same output file inspects prior attempts instead of paying for
another answer. Structural checks complement, but do not replace, claim review.
"""

import argparse
import json
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.workbench_eval import evaluation_client


def save(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def wait_task(client, task_id, timeout=240):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = request(client, "GET", f"/api/tasks/{task_id}")
        if task["status"] not in {"queued", "running"}:
            return task
        time.sleep(.3)
    raise RuntimeError(f"Evaluation task {task_id} did not reach a terminal state")


def inspect_answer(client, question, task):
    trace = request(client, "GET", f"/api/tasks/{task['id']}/trace")["items"]
    started = [event for event in trace if event["type"] == "tool.started"]
    names = [event["data"].get("name") for event in started]
    result = task.get("result") or {}
    checks = []
    for citation in result.get("citations", []):
        response = client.get(f"/api/evidence/{citation['evidence_id']}")
        valid = response.status_code == 200
        detail = response.json() if valid else {}
        valid = valid and citation["text"] in detail.get("text", "")
        kind = citation.get("source_kind", "document")
        if kind == "web":
            valid = valid and bool(detail.get("snapshot_id")) and bool(detail.get("fetched_at"))
            valid = valid and detail.get("url") == citation.get("url")
        else:
            valid = valid and detail.get("document_id") == citation.get("document_id")
        checks.append({"evidence_id": citation["evidence_id"], "source_kind": kind,
                       "label": citation["label"], "resolves_to_matching_snapshot": bool(valid)})
    return {
        "trace": trace,
        "model_requests": sum(event["type"] == "model.started" for event in trace),
        "tool_calls": len(started), "tool_names": names,
        "required_tools_observed": set(question.get("required_tools", ())) <= set(names),
        "forbidden_tools_absent": not set(question.get("forbidden_tools", ())) & set(names),
        "citation_checks": checks,
        "expected_source_kinds_observed": set(question.get("expected_source_kinds", ()))
            <= {item["source_kind"] for item in checks},
        "claim_review": "pending leader review; no independent human review",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--gold", type=Path, default=ROOT / "tests/fixtures/stage2a/gold.json")
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/stage2a/answers.json")
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--retry-failed", action="store_true", help="Explicitly create a new attempt for saved failed tasks")
    args = parser.parse_args()
    gold = json.loads(args.gold.read_text())
    dataset_hash = sha256(args.gold.read_bytes()).hexdigest()
    if args.output.exists():
        report = json.loads(args.output.read_text())
        if report["base_url"] != args.base_url or report["dataset_sha256"] != dataset_hash:
            raise RuntimeError("Do not reuse an output file with a different API or dataset")
    else:
        report = {
            "schema_version": "1", "started_at": datetime.now(UTC).isoformat(),
            "base_url": args.base_url, "dataset_sha256": dataset_hash,
            "dataset": str(args.gold), "knowledge_bases": {}, "documents": {},
            "cases": [], "limitations": ["Small development corpus with live public web sources",
                "Model/provider failures remain in the attempt history",
                "Citation structure does not automatically prove factual support"],
        }
    with evaluation_client(args.base_url) as client:
        for name in gold["knowledge_bases"]:
            if name not in report["knowledge_bases"]:
                kb = request(client, "POST", "/api/knowledge-bases", json={"name": f"阶段2A评测 · {name}"})
                report["knowledge_bases"][name] = kb["id"]
                save(args.output, report)
        for item in gold["documents"]:
            if item["key"] in report["documents"]:
                continue
            path = ROOT / item["path"]
            with path.open("rb") as stream:
                uploaded = request(client, "POST", "/api/documents",
                    data={"knowledge_base_id": report["knowledge_bases"][item["knowledge_base"]]},
                    files={"file": (path.name, stream)})
            if uploaded.get("task_id"):
                task = wait_task(client, uploaded["task_id"])
                if task["status"] != "succeeded":
                    raise RuntimeError(f"Evaluation ingest failed: {path.name}, {task.get('error')}")
            report["documents"][item["key"]] = uploaded["document"]["id"]
            save(args.output, report)
            print(f"Indexed {path.name}", flush=True)

        for question in gold["questions"]:
            if args.only is not None and question["id"] not in args.only:
                continue
            case = next((row for row in report["cases"] if row["id"] == question["id"]), None)
            if case is None:
                conversation = request(client, "POST", "/api/conversations",
                    json={"knowledge_base_id": report["knowledge_bases"][question["knowledge_base"]]})
                case = {**question, "conversation_id": conversation["id"], "attempts": []}
                report["cases"].append(case)
                save(args.output, report)
            if case["attempts"] and args.retry_failed:
                previous = case["attempts"][-1]
                if previous.get("status") in {"failed", "cancelled", "interrupted"}:
                    created = request(client, "POST", f"/api/tasks/{previous['task_id']}/retry")
                    case["attempts"].append({"task_id": created["id"], "started_at": datetime.now(UTC).isoformat()})
                    save(args.output, report)
            if not case["attempts"]:
                payload = {"conversation_id": case["conversation_id"], "question": question["question"],
                    "document_ids": [report["documents"][key] for key in question["document_keys"]],
                    "mode": question["mode"], "allow_web": question["allow_web"],
                    "web_domains": question.get("web_domains", []),
                    "web_date_from": question.get("web_date_from"), "web_date_to": question.get("web_date_to")}
                created = request(client, "POST", "/api/questions", json=payload,
                    headers={"Idempotency-Key": f"stage2a-{question['id']}"})
                case["attempts"].append({"task_id": created["task_id"], "started_at": datetime.now(UTC).isoformat()})
                save(args.output, report)
            attempt = case["attempts"][-1]
            if "status" not in attempt:
                started = time.monotonic()
                task = wait_task(client, attempt["task_id"])
                attempt.update({"status": task["status"], "result": task.get("result"),
                    "error": task.get("error"), "observed_wait_seconds": round(time.monotonic() - started, 3)})
                save(args.output, report)
            else:
                task = request(client, "GET", f"/api/tasks/{attempt['task_id']}")
            attempt.update(inspect_answer(client, question, task))
            save(args.output, report)
            print(json.dumps({"id": case["id"], "status": attempt["status"],
                "model_requests": attempt["model_requests"], "tools": attempt["tool_names"],
                "citations": len(attempt["citation_checks"]), "error": attempt["error"]}, ensure_ascii=False), flush=True)

        attempts = [attempt for row in report["cases"] for attempt in row["attempts"] if "status" in attempt]
        latest = [row["attempts"][-1] for row in report["cases"] if row["attempts"] and "status" in row["attempts"][-1]]
        report["summary"] = {
            "cases": len(latest), "attempts_retained": len(attempts),
            "latest_status_counts": dict(Counter(attempt["status"] for attempt in latest)),
            "model_requests_all_attempts": sum(attempt.get("model_requests", 0) for attempt in attempts),
            "tool_calls_all_attempts": sum(attempt.get("tool_calls", 0) for attempt in attempts),
            "citations_checked": sum(len(attempt.get("citation_checks", [])) for attempt in latest),
            "citations_resolved": sum(item["resolves_to_matching_snapshot"] for attempt in latest
                for item in attempt.get("citation_checks", [])),
            "claim_review": "see per-case leader assessment; no independent human review",
        }
        save(args.output, report)
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
