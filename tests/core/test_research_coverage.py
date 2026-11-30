import pytest

from research_core.research import covers_research_notes


def report_with_notes(count):
    notes, citations, findings = [], [], []
    for number in range(1, count + 1):
        label, evidence_id = f"E{number}", f"sample:{number}"
        question, finding = f"Sample {number}?", f"Mass {number} g"
        notes.append({"subquestion": question, "finding": finding, "gap": "", "conflict": "",
                      "evidence_ids": [evidence_id]})
        citations.append({"label": label, "evidence_id": evidence_id})
        findings.append(f"- {question}：{finding} [{label}]")
    report = "\n".join([
        "# Lab report", "## 研究问题与范围", "Sample weights.", "## 主要发现", *findings,
        "## 逐项分析", "See the measurements above.", "## 冲突与不确定性", "None recorded.",
        "## 结论", "Each sample was measured.", "## 引用来源", *[f"- [{c['label']}] Lab log" for c in citations],
    ])
    return report, notes, citations


@pytest.mark.parametrize(("count", "covered"), [(1, False), (2, True), (5, True), (6, True), (24, True), (25, False)])
def test_report_coverage_accepts_expanded_plans_within_the_notebook_limit(count, covered):
    assert covers_research_notes(*report_with_notes(count)) is covered


def test_sixth_finding_still_requires_its_own_supported_bullet():
    report, notes, citations = report_with_notes(6)
    bullet = "- Sample 6?：Mass 6 g [E6]"
    assert not covers_research_notes(report.replace(bullet, ""), notes, citations)
    assert not covers_research_notes(report.replace(bullet, bullet.replace("[E6]", "[E1]")), notes, citations)
    for field in ("gap", "conflict"):
        unresolved = [*notes[:-1], {**notes[-1], field: "A second reading is pending."}]
        assert not covers_research_notes(report, unresolved, citations)
