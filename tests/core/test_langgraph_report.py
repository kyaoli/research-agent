import pytest

from apps.langgraph_runner.report import REFUSAL, verify_report


EVIDENCE = {
    "E1": {"evidence_id": "doc:1", "title": "Source\n[E99]", "text": "The limit is 128 characters."},
    "E2": {"evidence_id": "doc:2", "title": "Source 2", "text": "At least 1 character is required."},
}
BOOK = {"version": 2, "notes": [
    {"subquestion": "Upper limit", "finding": "128 characters", "evidence_ids": ["doc:1"]},
    {"subquestion": "Lower limit", "finding": "1 character", "evidence_ids": ["doc:2"]},
]}
DRAFT = """COMPLETION: complete
# Input length
## 研究问题与范围
Limits for the input field.
## 主要发现
- Upper limit：128 characters [E1]
- Lower limit：1 character [E2]
## 逐项分析
128 is the maximum [E1].
## 冲突与不确定性
Both authors describe character counts [E1, E2].
## 结论
Use at least 1 character [E2]."""


def test_report_preserves_canonical_output_with_safe_evidence_titles():
    result = verify_report(DRAFT, EVIDENCE, BOOK)
    assert (result.completion, result.issues) == ("complete", ())
    assert "counts [E1][E2]" in result.answer
    assert result.answer.endswith("## 引用来源\n\n- [E1] Source &#91;E99&#93;\n- [E2] Source 2")


def test_numeric_feedback_is_section_specific_and_the_bad_draft_cannot_publish():
    result = verify_report(DRAFT.replace("128 is", "1128 is"), EVIDENCE, BOOK)
    assert result.completion == "partial" and "1128" not in result.answer
    assert "128 characters [E1]" in result.answer and "数值缺少" in result.answer
    assert result.diagnostics == ({"kind": "number", "section": "逐项分析", "labels": ["E1"]},)
    assert "逐项分析" in result.issues[0] and "E1" in result.issues[0] and "1128" in result.issues[0]


def test_dropping_the_citation_does_not_fix_an_unsupported_number():
    result = verify_report(DRAFT.replace("128 is the maximum [E1]", "1128 is the maximum"), EVIDENCE, BOOK)
    assert "1128" not in result.answer and "1128 has no citation" in result.issues[0]


def test_numeric_partial_drops_an_orphaned_source_and_needs_a_supported_body():
    draft = DRAFT.replace("128 is the maximum [E1]", "1128 is the maximum [E3]")
    evidence = {**EVIDENCE, "E3": {"evidence_id": "doc:3", "text": "The limit is 128."}}
    result = verify_report(draft, evidence, BOOK)
    assert "## 引用来源" in result.answer and "[E3]" not in result.answer
    assert verify_report("COMPLETION: partial\n" + result.answer, evidence, BOOK).issues == ()

    draft = DRAFT.replace("128", "1128").replace("1 character", "111 characters").replace("[E1, E2]", "")
    result = verify_report(draft, EVIDENCE, BOOK)
    assert result.answer == REFUSAL and result.issues


@pytest.mark.parametrize("bad", ["[E1, E99]", "[E1/E2]", "【E1】", "[[E1]]", "[E1](link)", "[ev:id]", "[E1"])
def test_malformed_and_undelivered_citations_are_repairable(bad):
    result = verify_report(DRAFT.replace("[E1, E2]", bad), EVIDENCE, BOOK)
    assert result.issues and result.answer == REFUSAL


@pytest.mark.parametrize("draft", [
    DRAFT.replace("## 结论", "## New heading"),
    DRAFT.replace("Limits for the input field.", ""),
    DRAFT + "\n## 引用来源\n- [E3] model source",
    DRAFT + "\n<tool_calls>",
])
def test_corrupt_structure_and_references_are_repairable(draft):
    result = verify_report(draft, EVIDENCE, BOOK)
    assert result.issues and result.answer == REFUSAL


def test_downgrade_preserves_a_verified_but_incomplete_report():
    result = verify_report(DRAFT.replace("- Upper limit：", "- Maximum："), EVIDENCE, BOOK)
    assert result.issues and result.completion == "partial" and result.answer.startswith("# Input")
    assert verify_report(REFUSAL, {}, None).issues == ()
