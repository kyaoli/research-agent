"""Replay the published b08 draft in the production graph; use one real model call to repair it."""

import argparse
import asyncio
import json
from pathlib import Path
import re
import sys
from time import monotonic, time

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.task_store import notebook_observation
from apps.langgraph_runner.graph import run
from apps.langgraph_runner.transport import ModelConfig, Transport
from research_core.report_review import review_report
from research_core.research import valid_report_structure, matching_report_references


class HistoricalDraft(Transport):
    """Replay only the initial generation. Repair uses the actual streaming model client."""

    def __init__(self, *args, draft):
        super().__init__(*args)
        self.draft = draft
        self.generations = 0

    async def complete(self, payload, on_text):
        self.generations += 1
        if self.generations == 1:
            return {"role": "assistant", "content": self.draft}, "stop", None, 200
        if self.generations > 2:
            raise AssertionError("repair exceeded one live model request")
        return await super().complete(payload, on_text)


async def evaluate():
    data = json.loads((ROOT / "evaluation/runtime/b08-repair.json").read_bytes())
    checkpoint = data["checkpoint"]
    evidence = checkpoint["evidence"]
    book = checkpoint["notebook"]
    labels = {e["evidence_id"]: e["label"] for e in evidence}
    book = notebook_observation(book["version"], book["notes"], labels)["notebook"]
    started = monotonic()
    request = {
        "mode": "research", "question": data["question"], "allow_web": True,
        "deadline_ms": int((time() + 150) * 1000), "bridge_token": "fixture-b08-model-permit-only",
        "bridge_url": "http://fixture.invalid/internal/tasks/" + "0" * 32 + "/tools/",
        "model_permit_url": "http://fixture.invalid/internal/tasks/" + "0" * 32 + "/model-permit",
        "checkpoint": {"notebook": book, "evidence": evidence},
        "scope": {"explicit_documents": True, "document_count": 1, "web_domains": ["api-docs.deepseek.com"],
                  "web_date_from": None, "web_date_to": None, "today_utc": "2026-11-24"},
    }
    permits = 0

    def bridge(req):
        nonlocal permits
        assert req.method == "POST" and str(req.url) == request["model_permit_url"]
        permits += 1
        return httpx.Response(200, json={"ok": True})

    def missing(text):
        return [n for row in review_report({"markdown": text, "citations": evidence}) for n in row["missing_numbers"]]

    config = ModelConfig.from_env("agent")
    events = []
    async with httpx.AsyncClient(timeout=150, trust_env=False) as model_client, httpx.AsyncClient(
        transport=httpx.MockTransport(bridge), trust_env=False,
    ) as permit_client:
        transport = HistoricalDraft(config, model_client, permit_client, request, draft=data["draft"])
        await run("agent", request, transport, events.append)
    terminal = events[-1]
    final = terminal["data"].get("answer", "")
    before, after = missing(data["draft"]), missing(final)
    valid = valid_report_structure(final) and matching_report_references(final)
    supported_limit = any(re.search(r"(?<!\d)128(?!\d)", row["text"]) and row["labels"] and not row["missing_numbers"]
                          for row in review_report({"markdown": final, "citations": evidence}))
    decisions = [e["data"] for e in events if e["type"] == "graph.decision"]
    review_path = [(d["node"], d["reason"]) for d in decisions if d["node"] in {"verify_report", "repair_report"}]
    expected_path = [("verify_report", "issues_found"), ("repair_report", "targeted_revision"), ("verify_report", "passed")]
    return {
        "provenance": data["provenance"], "provider": config.provider, "model": config.model,
        "wall_seconds": round(monotonic() - started, 3), "fixture_permits": permits,
        "replayed_model_responses": 1, "live_model_requests": transport.generations - 1,
        "decisions": decisions,
        "live_model_completed": [e["data"] for e in events if e["type"] == "model.completed"][1:],
        "terminal": terminal["type"], "error_code": terminal["data"].get("code"),
        "missing_numbers_before": before, "missing_numbers_after": after,
        "structure_and_references_valid": valid, "retains_supported_limit": bool(supported_limit),
        "result": final, "completion": terminal["data"].get("completion"),
        "passed": (terminal["type"] == "run.completed" and "1128" in before and not after
                   and review_path == expected_path and transport.generations == 2 and permits == 2 and valid and supported_limit
                   and not re.search(r"(?<!\d)1128(?!\d)", final)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="send the historical draft and its cited excerpts to the configured LLM")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if not args.execute:
        parser.error("Supply --execute for one metered repair attempt.")
    if args.output.exists():
        parser.error("Choose a new output path to preserve prior attempts.")
    load_dotenv(ROOT / ".env", override=False)
    result = asyncio.run(evaluate())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    print(json.dumps({k: result[k] for k in ("model", "terminal", "live_model_requests", "passed")}, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
