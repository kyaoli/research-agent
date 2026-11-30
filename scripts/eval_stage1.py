"""Evaluate the stage-1 HTTP workflow on the fixed synthetic development corpus.

Run against a dedicated evaluation application/data directory. Calls the real
configured model; progress is saved after each answer to avoid redundant calls.
This collects material for human claim review, not a universal truth grader.
"""

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from math import ceil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.workbench_eval import evaluation_client


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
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
        time.sleep(0.3)
    raise RuntimeError(f"Task {task_id} exceeded the evaluation deadline")


def audit_answer(client, row):
    """Audit saved outputs without asking the model to regenerate anything."""
    citations = row["result"].get("citations") or []
    valid = []
    for citation in citations:
        response = client.get(f"/api/evidence/{citation['evidence_id']}")
        valid.append(response.status_code == 200
            and response.json().get("document_id") == citation["document_id"]
            and citation["text"] in response.json().get("text", ""))
    row["citation_count"] = len(citations)
    row["resolved_citation_count"] = sum(valid)
    row["citation_resolution_valid"] = all(valid) if citations else None
    response = client.get(f"/api/tasks/{row['task_id']}/events")
    response.raise_for_status()
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    row["model_request_count"] = sum(event["type"] == "model.started" for event in events)
    started = next((event["created_at"] for event in events
        if event["type"] == "progress" and event["data"].get("stage") == "retrieving"), None)
    first_text = next((event["created_at"] for event in events if event["type"] == "text.delta"), None)
    row["first_text_ms_from_events"] = round((datetime.fromisoformat(first_text)
        - datetime.fromisoformat(started)).total_seconds() * 1000) if started and first_text else None


def distribution(values):
    values = sorted(value for value in values if value is not None)
    return {"count": len(values), **{name: values[ceil(len(values) * fraction) - 1] if values else None
        for name, fraction in (("p50", .5), ("p95", .95))}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--gold", type=Path, default=ROOT / "tests/fixtures/stage1/gold.json")
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/stage1/answers.json")
    parser.add_argument("--only", nargs="*", help="Evaluate selected IDs without repeating saved answers")
    args = parser.parse_args()
    gold = json.loads(args.gold.read_text())
    dataset_hash = sha256(args.gold.read_bytes()).hexdigest()
    if args.output.exists():
        report = json.loads(args.output.read_text())
        if report["base_url"] != args.base_url:
            raise RuntimeError("Use a different output file for a different evaluation server")
        if report.get("dataset_sha256", dataset_hash) != dataset_hash:
            raise RuntimeError("The gold dataset changed; use a separate output file")
    else:
        report = {
            "schema_version": "1", "base_url": args.base_url,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "dataset": str(args.gold.relative_to(ROOT)),
            "knowledge_bases": {}, "documents": {}, "conversations": {},
            "answers": [], "limitations": ["Synthetic development set, not a held-out benchmark",
                "Citations and refusal are checked structurally; claim correctness requires human review"],
        }
    report["dataset_sha256"] = dataset_hash
    with evaluation_client(args.base_url) as client:
        for name in dict.fromkeys(row["knowledge_base"] for row in gold["documents"]):
            if name not in report["knowledge_bases"]:
                kb = request(client, "POST", "/api/knowledge-bases", json={"name": f"评测资料 · {name}"})
                report["knowledge_bases"][name] = kb["id"]
                save(args.output, report)
        for doc in gold["documents"]:
            if doc["key"] in report["documents"]:
                continue
            filename = doc["filename"]
            path = args.gold.parent / "documents" / filename
            if not path.is_file():
                path = args.gold.parent / filename
            with path.open("rb") as stream:
                upload = request(client, "POST", "/api/documents",
                    data={"knowledge_base_id": report["knowledge_bases"][doc["knowledge_base"]]},
                    files={"file": (filename, stream)})
            if upload.get("task_id"):
                task = wait_task(client, upload["task_id"])
                if task["status"] != "succeeded":
                    raise RuntimeError(f"Ingestion failed for {filename}: {task.get('error')}")
            report["documents"][doc["key"]] = upload["document"]["id"]
            save(args.output, report)
            print(f"Indexed {filename}", flush=True)

        done = {answer["id"] for answer in report["answers"]}
        for question in gold["questions"]:
            if question["id"] in done or (args.only is not None and question["id"] not in args.only):
                continue
            name = question["knowledge_base"]
            if name not in report["conversations"]:
                conversation = request(client, "POST", "/api/conversations",
                    json={"knowledge_base_id": report["knowledge_bases"][name]})
                report["conversations"][name] = conversation["id"]
                save(args.output, report)
            began = time.monotonic()
            created = request(client, "POST", "/api/questions", json={
                "conversation_id": report["conversations"][name], "question": question["query"],
                "document_ids": [report["documents"][key] for key in question.get("document_keys", [])],
            }, headers={"Idempotency-Key": f"stage1-eval-{question['id']}"})
            task = wait_task(client, created["task_id"])
            result = task.get("result") or {}
            row = {
                **question, "task_id": task["id"], "task_status": task["status"],
                "elapsed_seconds": round(time.monotonic() - began, 3),
                "result": result, "error": task.get("error"),
                "human_review": "pending" if question.get("expected") else "refusal_check",
            }
            report["answers"].append(row)
            save(args.output, report)
            print(json.dumps({"id": row["id"], "status": task["status"],
                "refused": result.get("refused"), "citations": len(result.get("citations") or []),
                "elapsed_seconds": row["elapsed_seconds"]}, ensure_ascii=False), flush=True)
        answers = report["answers"]
        for row in answers:
            audit_answer(client, row)
        missing = [row for row in answers if not row.get("expected")]
        report["summary"] = {
            "questions": len(answers), "status_counts": dict(Counter(row["task_status"] for row in answers)),
            "unanswerable_count": len(missing),
            "correct_refusals": sum(row["task_status"] == "succeeded" and row["result"].get("refused") is True for row in missing),
            "citation_count": sum(row["citation_count"] for row in answers),
            "resolved_citation_count": sum(row["resolved_citation_count"] for row in answers),
            "model_request_count": sum(row["model_request_count"] for row in answers),
            "max_requests_per_question": max((row["model_request_count"] for row in answers), default=0),
            "retrieval_ms": distribution(row["result"].get("timings", {}).get("retrieval_ms") for row in answers),
            "first_text_ms": distribution(row["first_text_ms_from_events"] for row in answers),
            "generation_ms": distribution(row["result"].get("timings", {}).get("generation_ms")
                for row in answers if row["model_request_count"]),
            "total_ms": distribution(row["result"].get("timings", {}).get("total_ms") for row in answers),
            "claim_support_review": "pending human inspection",
        }
        save(args.output, report)
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
