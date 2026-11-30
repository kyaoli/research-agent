import json
from pathlib import Path

import pytest


@pytest.fixture
def rubric(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evaluation.external import judge_rubric

    return judge_rubric


@pytest.fixture
def material():
    return {
        "question": "What population was measured?",
        "gold": [{"id": "p1", "criterion": "A mixed population"}],
        "markdown": "The measurement is on a mixed population [E1].",
        "excerpts": [{"label": "E1", "text": "We evaluated a mixed population."}],
    }


@pytest.fixture
def verdict():
    return {
        "answer": "full",
        "evidence": True,
        "answer_reason": "Identifies the mixed population.",
        "evidence_reason": "E1 names the evaluation population.",
        "points": [{
            "id": "p1",
            "coverage": "covered",
            "coverage_reason": "Identifies the correct population.",
            "faithfulness": "supported",
            "faithfulness_reason": "E1 names the mixed population.",
            "labels": ["E1"],
        }],
        "flags": [],
    }


def test_prompt_only_sends_blinded_fields(rubric, material):
    material["variant"] = "candidate"
    material["history"] = {"answer": "partial", "evidence": False}
    material["gold"][0]["prior_grade"] = "incorrect"
    material["excerpts"][0]["run_id"] = "unpublished-run-id"
    messages = rubric.make_prompt(material)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert json.loads(messages[1]["content"]) == {
        "question": material["question"],
        "gold_mode": "required",
        "gold": [{"id": "p1", "criterion": "A mixed population"}],
        "markdown": material["markdown"],
        "excerpts": [{"label": "E1", "text": "We evaluated a mixed population."}],
    }


def test_gold_modes_and_duplicate_material_rejected(rubric, material):
    material["gold_mode"] = "alternatives"
    assert json.loads(rubric.make_prompt(material)[1]["content"])["gold_mode"] == "alternatives"
    material["gold"].append(material["gold"][0])
    with pytest.raises(ValueError, match="unique IDs"):
        rubric.make_prompt(material)


def test_coverage_and_evidence_are_independent(rubric, material, verdict):
    assert rubric.validate_grade(json.dumps(verdict), material) == verdict

    verdict["answer"] = "partial"
    verdict["points"][0]["coverage"] = "partial"
    assert rubric.validate_grade(json.dumps(verdict), material)["evidence"] is True

    verdict["answer"] = "full"
    verdict["evidence"] = False
    verdict["points"][0].update(coverage="covered", faithfulness="unsupported", labels=[])
    assert rubric.validate_grade(json.dumps(verdict), material)["answer"] == "full"


@pytest.mark.parametrize("changes", [
    {"evidence": "true"},
    {"evidence": 1},
    {"answer": "correct"},
    {"answer_reason": "  "},
    {"score": 1},
    {"points": []},
    {"flags": [{"kind": "invention", "reason": "No", "labels": []}]},
])
def test_grade_schema_rejects_wrong_types_and_fields(rubric, material, verdict, changes):
    with pytest.raises(ValueError):
        rubric.validate_grade(json.dumps(verdict | changes), material)


@pytest.mark.parametrize(("changes", "error"), [
    ({"id": "unexpected"}, "criterion"),
    ({"labels": ["E2"]}, "excerpt labels"),
    ({"labels": ["E1", "E1"]}, "excerpt labels"),
    ({"labels": []}, "requires a supplied excerpt label"),
    ({"labels": [], "faithfulness": "unsupported"}, "requires at least one"),
])
def test_grade_checks_ids_and_excerpt_references(rubric, material, verdict, changes, error):
    verdict["points"][0].update(changes)
    with pytest.raises(ValueError, match=error):
        rubric.validate_grade(json.dumps(verdict), material)


def test_grade_rejects_duplicate_json_and_duplicate_coverage(rubric, material, verdict):
    with pytest.raises(ValueError, match="duplicate keys"):
        rubric.validate_grade(json.dumps(verdict).replace('"evidence":', '"answer": "incorrect", "evidence":'), material)
    verdict["points"].append(verdict["points"][0])
    with pytest.raises(ValueError, match="exactly one"):
        rubric.validate_grade(json.dumps(verdict), material)


def test_template_cannot_receive_credit(rubric, material, verdict):
    verdict["flags"] = [{"kind": "missing_evidence_template", "reason": "Only a retry message.", "labels": []}]
    with pytest.raises(ValueError, match="template cannot receive credit"):
        rubric.validate_grade(json.dumps(verdict), material)

    material.update(markdown="Please retry with sources.", excerpts=[])
    verdict.update(answer="incorrect", evidence=False)
    verdict["points"][0].update(coverage="missing", faithfulness="not_applicable", labels=[])
    assert rubric.validate_grade(json.dumps(verdict), material) == verdict
