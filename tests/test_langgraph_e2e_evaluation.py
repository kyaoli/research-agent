import json
import re

import pytest

from evaluation.external.judge_rubric import validate_grade
from scripts.eval_langgraph_e2e import (
    ROOT,
    TRACKS,
    aggregate,
    check_captures,
    frozen_baselines,
    holdout_identity,
    load_cases,
    validate_review,
)


SUMMARY = ROOT / "docs/assets/langgraph-e2e-summary.json"


def test_release_recomputes_totals_and_uses_frozen_pi_baselines():
    summary = json.loads(SUMMARY.read_bytes())
    baselines, stage_digest, baseline_hashes = frozen_baselines()
    expected = {identifier: (track, points) for identifier, track, _, points, _ in load_cases(SUMMARY.parent)}
    assert (summary["runner"], summary["model"], summary["judge_model"]) == (
        "langgraph", "deepseek-flash", "gpt-6.2-sol")
    assert re.fullmatch(r"[0-9a-f]{40}", summary["service_revision"])
    assert summary["baseline_sha256"] == baseline_hashes
    assert summary["stage2b_dataset_sha256"] == stage_digest
    assert summary["holdout_dataset_sha256"] == {track: holdout_identity(track)[2] for track in TRACKS}
    assert [case["id"] for case in summary["cases"]] == list(expected)

    task_ids, conversations = set(), set()
    for case in summary["cases"]:
        identifier = case["id"]
        track, points = expected[identifier]
        assert case["track"] == track
        assert case["pi"] == baselines[identifier]
        attempts = case["attempts"]
        assert len(attempts) in (1, 2)
        if len(attempts) == 2:
            assert attempts[0]["status"] in {"failed", "cancelled", "interrupted"}
            assert attempts[0]["report_sha256"] is None
        for index, attempt in enumerate(attempts):
            assert attempt["task_id"] not in task_ids
            assert attempt["conversation_id"] not in conversations
            task_ids.add(attempt["task_id"])
            conversations.add(attempt["conversation_id"])
            review = attempt["original_review"] if index else case["original_review"]
            validate_review(review, points, attempt)
            assert 0 <= attempt["token_reporting_requests"] <= attempt["model_requests"] <= 16
            assert 0 <= attempt["tool_calls"] <= 24
            assert sum(attempt["tool_counts"].values()) == attempt["tool_calls"]
            assert attempt["verified_references"] + len(attempt["citation_failures"]) == attempt["references"]
            assert all(attempt["verified_references"] <= passes <= attempt["references"]
                       for passes in attempt["citation_passes"].values())
            assert sum(event["reason"] == "targeted_revision" for event in attempt["guardrails"]["repair_report"]) <= 1
            if attempt["report_sha256"]:
                assert re.fullmatch(r"[0-9a-f]{64}", attempt["report_sha256"])
                assert len(attempt["labels"]) == attempt["references"]
                assert attempt["judge_error"] is None
                assert any(row["status"] == "ok" for row in attempt["judge_attempts"])
                # The release retains rubric verdicts and labels without copying the full reports.
                material = {"question": identifier, "markdown": "Published report.", "gold": points,
                            "excerpts": [{"label": label, "text": "Published excerpt."} for label in attempt["labels"]]}
                validate_grade(json.dumps(attempt["judge"]), material)
            else:
                assert attempt["numbers"] is None and "judge" not in attempt

    assert summary["totals"] == aggregate(summary["cases"])
    assert summary["totals"]["stage2b"]["langgraph_points"]["total"] == 25
    assert summary["totals"]["holdout"]["langgraph"]["n"] == 7


def test_capture_validation_keeps_terminal_failures_and_rejects_reused_sessions():
    failed = {"task_id": "one", "conversation_id": "fresh", "status": "failed", "trace": []}
    check_captures([failed], "suite")
    with pytest.raises(ValueError, match="Repeated"):
        check_captures([failed, {**failed, "task_id": "two"}], "suite")
    with pytest.raises(ValueError, match="Incomplete"):
        check_captures([{**failed, "status": "running"}], "suite")
