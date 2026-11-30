"""Validation and rendering for bounded research work."""

from __future__ import annotations

import re


RESEARCH_MODELS = 16
RESEARCH_TOOLS = 24
RESEARCH_SECONDS = 600
RESEARCH_FETCH_URLS = 12
RESEARCH_MAX_NOTES = 24
REPORT_SECTIONS = ("研究问题与范围", "主要发现", "逐项分析", "冲突与不确定性", "结论", "引用来源")


def valid_report_structure(markdown: str) -> bool:
    lines = markdown.splitlines()
    if not lines or not re.match(r"^#\s+\S", lines[0]) or sum(bool(re.match(r"^#\s+\S", line)) for line in lines) != 1:
        return False
    sections = [(line.strip(), index) for index, line in enumerate(lines) if re.match(r"^##\s+", line)]
    if tuple(name for name, _ in sections) != tuple(f"## {section}" for section in REPORT_SECTIONS):
        return False
    offsets = [index for _, index in sections] + [len(lines)]
    return all(
        any(line.strip() for line in lines[start + 1:end]) for start, end in zip(offsets, offsets[1:])
    )


def matching_report_references(markdown: str) -> bool:
    parts = re.split(r"^## 引用来源[ \t]*$", markdown, maxsplit=1, flags=re.MULTILINE)
    if len(parts) != 2:
        return False
    body, references = parts
    claim_labels = set(re.findall(r"\[(E[0-9]+)\]", body))
    return bool(claim_labels) and claim_labels == set(re.findall(r"\[(E[0-9]+)\]", references))


def covers_research_notes(markdown: str, notes: list[dict], citations: list[dict]) -> bool:
    """Check that the report presents each resolved note with its assigned evidence."""
    if not 2 <= len(notes) <= RESEARCH_MAX_NOTES:
        return False
    lines = re.split(r"\r?\n", markdown)
    headings = [(index, line.rstrip()) for index, line in enumerate(lines) if index and re.match(r"^\s*#", line)]
    if [heading for _, heading in headings] != [f"## {section}" for section in REPORT_SECTIONS]:
        return False
    findings = lines[headings[1][0] + 1:headings[2][0]]
    labels = {item["label"]: item["evidence_id"] for item in citations}
    if len({note["subquestion"].strip() for note in notes}) != len(notes):
        return False
    used_lines = set()
    for note in notes:
        question, finding = note["subquestion"].strip(), note["finding"].strip()
        if not question or not finding or note["gap"].strip() or note["conflict"].strip():
            return False
        prefix = f"- {question}：{finding} "
        matches = []
        for line in findings:
            if not line.startswith(prefix):
                continue
            suffix = line[len(prefix):].rstrip()
            if re.fullmatch(r"(?:\[E[1-9][0-9]?\][ \t]*)+", suffix) and all(
                labels.get(label) in note["evidence_ids"] for label in re.findall(r"\[(E[1-9][0-9]?)\]", suffix)
            ):
                matches.append(line)
        if len(matches) != 1 or matches[0] in used_lines:
            return False
        used_lines.add(matches[0])
    return True


def partial_report(reason: str, *, goal: str = "", scope: dict | None = None) -> dict:
    scope = scope or {}
    scope_text = f"资料范围：{len(scope.get('document_ids', ()))} 份可查文档，联网{'已获授权' if scope.get('allow_web') else '未获授权'}。"
    if not scope.get('document_ids') and not scope.get('allow_web'):
        next_step = "当前没有可查文档且未开启联网。可添加相关文档或在新任务中授权联网。"
    else:
        next_step = "可检查已取得的原始资料，或补充来源后发起新的研究任务。"
    plain_goal = re.sub(r"([\\`*_{}\[\]()<>#+.!|~-])", r"\\\1", " ".join(goal.split()))
    contents = (
        f"研究目标：{plain_goal}\n\n{scope_text}" if plain_goal else scope_text,
        "目前没有可发布的综合发现。",
        "已保存的研究笔记与资料可在任务中查看。",
        reason,
        next_step,
        "本报告没有引用。已交付资料见任务记录。",
    )
    return {
        "completion": "partial", "reason": reason, "citations": [],
        "markdown": "# 部分研究成果\n\n" + "\n\n".join(
            f"## {section}\n\n{content}" for section, content in zip(REPORT_SECTIONS, contents)
        ),
    }
