"""Verify a synthesis draft against the originals delivered to this run."""

import re
import unicodedata
from dataclasses import dataclass

from research_core.report_review import number_tokens, paragraph_spans, review_report
from research_core.research import REPORT_SECTIONS, covers_research_notes, matching_report_references, valid_report_structure


HEADINGS = tuple(f"## {heading}" for heading in REPORT_SECTIONS)
REFUSAL = "INSUFFICIENT_EVIDENCE"
RESEARCH_PROMPT = (
    "Define the objective, then save 2–5 distinct subquestions with update_research_notes before gathering "
    "evidence. On resume, continue the saved subquestions. As evidence arrives, update findings and their "
    "assigned evidence IDs. Keep unresolved conflicts and gaps explicit, clear resolved ones with an empty string. "
    "Read the opening of the original question for constraints. Check what each number measures and for whom. "
    "For a requested local/web comparison check both authorized sides and disclose a missing side. "
    "Only cite original excerpts, never candidates or notebook entries. If none supports an answer, return only "
    "INSUFFICIENT_EVIDENCE. Otherwise begin with 'COMPLETION: complete' or 'COMPLETION: partial', then one # title "
    "and the following exact headings in order, each with body text:\n" + "\n".join(HEADINGS[:-1]) +
    "\nIn 主要发现 give one single-line bullet per resolved note: '- <exact saved subquestion>：<exact saved finding> "
    "[E1]'. Use only that note's assigned evidence. Cite claims as separate [E#] labels. For complete status all "
    "notes must be supported and presented, with no unresolved conflicts or gaps. Write in the user's language. "
    "Finish when the evidence supports a useful report. The system appends 引用来源."
)
MARKER = re.compile(r"^COMPLETION: (complete|partial)\r?\n")
LABEL = re.compile(r"\[(E[1-9][0-9]?)\]")
CITATION_LIKE = re.compile(r"\\?[\[［【][ \t]*(?:[eｅ][ \t]*[0-9０-９]|ev:|web:)[^\]\n］】]*[\]］】]?", re.I)
LABEL_GROUP = re.compile(r"\[E[1-9][0-9]?(?:,[ \t]*E[1-9][0-9]?)*\]")
UNSAFE_REPORT = re.compile(r"<｜｜DSML｜｜|</?(?:tool_calls?|function_calls?)\b", re.I)
INVALID_LINE = re.compile(r"^\s*(?:={2,}|-{2,})\s*$|^\s*(?:`{3,}|~{3,})", re.M)
MISPLACED_SOURCE = re.compile(r"^\s*(?:[-*+]|[0-9]+[.)])\s+\[E[0-9]+\]\s+\S", re.M)


@dataclass(frozen=True)
class ReportCheck:
    answer: str
    completion: str
    issues: tuple[str, ...] = ()
    diagnostics: tuple[dict, ...] = ()


def _reject(issue: str, kind: str = "structure") -> ReportCheck:
    return ReportCheck(REFUSAL, "partial", (issue,), ({"kind": kind},))


def _safe_title(title: str) -> str:
    cleaned = " ".join("".join(" " if unicodedata.category(c) in {"Cc", "Cf"} else c for c in title).split())
    return "".join(c if c == " " or unicodedata.category(c)[0] in "LNM" else f"&#{ord(c)};" for c in cleaned)


def _render(body: str, evidence: dict) -> str:
    sources = []
    for label in dict.fromkeys(LABEL.findall(body)):
        title = _safe_title(evidence[label].get("title") or "")
        sources.append(f"- [{label}] {title or '来源标题未提供'}")
    return body + "\n\n## 引用来源\n\n" + "\n".join(sources)


def _numeric_partial(body: str, evidence: dict, rejected: set[tuple[str, str]]) -> str:
    """Remove entire affected paragraphs, rebuild references, and verify the remaining draft."""
    lines = body.splitlines()
    for section, start, end in reversed(list(paragraph_spans(lines))):
        if (section, "\n".join(lines[start:end]).strip()) in rejected:
            lines[start:end] = ["该段数值缺少可核对的原文，已省略。", ""]
    markdown = _render("\n".join(lines).rstrip(), evidence)
    if not valid_report_structure(markdown) or not matching_report_references(markdown):
        return REFUSAL
    rows = review_report({"markdown": markdown, "citations": list(evidence.values())})
    if (not any(row["labels"] and row["section"] in ("主要发现", "逐项分析", "结论") for row in rows)
            or any(row["missing_numbers"] or not row["labels"] and number_tokens(row["text"]) for row in rows)):
        return REFUSAL
    return markdown


def verify_report(draft: str, evidence: dict[str, dict], notebook: dict | None) -> ReportCheck:
    """Return a publishable result and bounded feedback. Unverified drafts never leave the graph."""
    draft = draft.strip()
    if draft == REFUSAL:
        return ReportCheck(REFUSAL, "partial")
    marker = MARKER.match(draft)
    lines = (draft[marker.end():].strip() if marker else draft).splitlines()
    headings = [(line.rstrip(), i) for i, line in enumerate(lines[1:], 1) if line.lstrip().startswith("#")]
    names = tuple(h for h, _ in headings)
    if (not lines or not re.match(r"^# \S", lines[0]) or names not in (HEADINGS, HEADINGS[:-1])
            or UNSAFE_REPORT.search(draft) or INVALID_LINE.search(draft)):
        return _reject("Restore one Markdown title and these exact nonempty sections in order: " + ", ".join(HEADINGS[:-1]))
    refs_at = headings[-1][1] if names == HEADINGS else len(lines)
    body = "\n".join(lines[:refs_at]).rstrip()
    if MISPLACED_SOURCE.search(body):
        return _reject("Place citations after claims. Remove source-list entries from the body.")

    def normalize(match: re.Match) -> str:
        token = match[0]
        if (not LABEL_GROUP.fullmatch(token) or match.string[:match.start()].endswith("[")
                or match.string.startswith(("]", "(", ")"), match.end())):
            raise ValueError(f"Fix malformed citation {token[:40]!r}. Use separate [E#] labels.")
        labels = [label.strip() for label in token[1:-1].split(",")]
        for label in labels:
            if label not in evidence:
                raise ValueError(f"{label} was not delivered. Cite an authorized excerpt that supports the claim or remove it.")
        return "".join(f"[{label}]" for label in labels)

    try:
        body = CITATION_LIKE.sub(normalize, body)
        cited = list(dict.fromkeys(LABEL.findall(body)))
        for line in lines[refs_at + 1:]:
            if not line.strip():
                continue
            source_labels = set(LABEL.findall(CITATION_LIKE.sub(normalize, line)))
            if (not re.fullmatch(r"\s*[-*+] \[E[1-9][0-9]?\](?:\s+\S.*)?", line)
                    or len(source_labels) != 1 or not source_labels.issubset(cited)):
                return _reject("Omit the malformed or uncited source-list entry. The system appends the list.", "citation")
    except ValueError as error:
        return _reject(str(error), "citation")
    if not cited and not evidence:
        return ReportCheck(REFUSAL, "partial")
    if not 1 <= len(cited) <= 32:
        return _reject("Support claims with 1–32 distinct delivered evidence labels.", "citation")
    citations = [dict(evidence[label], label=label) for label in cited]
    markdown = _render(body, evidence)
    if not valid_report_structure(markdown) or not matching_report_references(markdown):
        return _reject("Provide body text under every required heading and match references to the body.")

    issues, diagnostics, rejected = [], [], set()
    for row in review_report({"markdown": markdown, "citations": citations}):
        labels = row["labels"]
        numbers = row["missing_numbers"] if labels else list(number_tokens(row["text"]).values())
        if not numbers:
            continue
        rejected.add((row["section"], row["text"]))
        if len(issues) < 6:
            problem = f"absent from {', '.join(labels)}" if labels else "has no citation"
            issues.append(f"{row['section']}: {', '.join(numbers[:5])[:100]} {problem}. "
                          f"Paragraph begins: {row['text'][:120]}. Correct from the original or remove the claim.")
            diagnostics.append({"kind": "number", "section": row["section"], "labels": labels})
    if issues:
        return ReportCheck(_numeric_partial(body, {c["label"]: c for c in citations}, rejected),
                           "partial", tuple(issues), tuple(diagnostics))

    notes = (notebook or {}).get("notes", [])
    if marker and marker[1] == "complete" and len(notes) >= 2:
        normalized = [{**note, **{key: note.get(key) or "" for key in ("finding", "gap", "conflict")}} for note in notes]
        if covers_research_notes(markdown, normalized, citations):
            return ReportCheck(markdown, "complete")
        if all(note["finding"] and note["evidence_ids"] and not (note["gap"] or note["conflict"]) for note in normalized):
            return ReportCheck(markdown, "partial", ("In 主要发现 reproduce each saved subquestion and finding verbatim "
                                                   "on its own bullet with that note's assigned labels.",),
                               ({"kind": "coverage", "section": "主要发现"},))
    return ReportCheck(markdown, "partial")
