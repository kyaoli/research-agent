import json
import os
from pathlib import Path

import pytest


def test_research_work_allows_pending_and_partial_without_citations(validators):
    validate = validators["Stage2BResearchWork"].validate
    work = {
        "goal": "What is supported by the selected sources?",
        "scope": {"document_ids": [], "allow_web": False, "web_domains": [],
                  "web_date_from": None, "web_date_to": None},
        "version": 0, "notes": [], "evidence": [], "report": None,
    }
    validate(work)
    validate({**work, "report": {"completion": "partial", "reason": "Interrupted",
                                 "markdown": "# Partial report", "citations": []}})
    assert not validators["Stage2BResearchWork"].is_valid({**work, "version": -1})


def test_replay_saved_research_attempts(validators):
    path = os.environ.get("STAGE2B_REPLAY")
    if not path:
        pytest.skip("Set STAGE2B_REPLAY to the saved answers.json")
    run = json.loads(Path(path).read_text())
    failures = []
    counts = {"requests": 0, "work": 0, "events": 0}

    def check(schema, value, context):
        for error in validators[schema].iter_errors(value):
            failures.append(f"{context} {error.json_path}: {error.message}")

    for key, case in run["cases"].items():
        if case["mode"] != "research":
            continue
        for number, attempt in enumerate(case["attempts"], 1):
            context = f"{key} attempt {number} ({attempt.get('status', 'pending')})"
            if attempt.get("conversation_id"):
                counts["requests"] += 1
                check("Stage2BQuestionInput", {**case["payload"], "conversation_id": attempt["conversation_id"]},
                      context + " request")
            if attempt.get("research_work") is not None:
                counts["work"] += 1
                check("Stage2BResearchWork", attempt["research_work"], context + " research work")
            for event in attempt.get("trace", []):
                counts["events"] += 1
                check("Stage2BRunEvent", event, f"{context} event {event.get('seq')}")
    assert not failures, "\n".join(failures)
    assert all(counts.values()), f"No replay data for at least one protocol: {counts}"
    print(f"Validated saved research samples: {counts}")
