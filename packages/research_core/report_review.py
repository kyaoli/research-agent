"""Compare the numbers in each report paragraph with its own cited excerpts."""

import re
from collections.abc import Iterator

from .research import REPORT_SECTIONS


REVIEW_SECTIONS = frozenset(REPORT_SECTIONS[1:-1])
LABEL = re.compile(r"\[(E[1-9][0-9]*)\]")
LIST_ITEM = re.compile(r"^\s*(?:[-*+]\s+|(?:\*\*|__)?[0-9０-９]+(?:[.)）．]\s+|、))")
WIDTH = str.maketrans("０１２３４５６７８９＋－．，−", "0123456789+-.,-")
URL = re.compile(r"(?:https?://|www\.)[^\s<>()\[\]{}，。；！？、`]+", re.IGNORECASE)
ENUMERATION = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?[0-9]+(?:[.)）]\s+|、)", re.MULTILINE)
# Numbers inside a product ID, URL or version are not standalone measurements.
IDENTIFIER = re.compile(
    r"(?:版本|version|release|ver\.?|RFC|ISO)\s*[vV]?[0-9]+(?:[._-][0-9]+)*"
    r"|(?<![0-9.])[0-9]+(?:\.[0-9]+){2,}"
    r"|[a-z_][a-z0-9_]*(?:[-./][a-z0-9_]+)*", re.IGNORECASE | re.ASCII,
)
RANGE_DASH = re.compile(r"(?<=[0-9])[ \t]*-(?=[ \t]*[+-]?[0-9])")
NUMBER = re.compile(r"[+-]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)")


def number_tokens(text: str) -> dict[str, str]:
    """Map normalized tokens to their first spelling in the original text."""
    # Mask in place so that display strings can retain signs, width and separators.
    def mask(match: re.Match) -> str:
        return " " * len(match[0])

    masked = URL.sub(mask, text).translate(WIDTH)
    for pattern in (ENUMERATION, IDENTIFIER, RANGE_DASH):
        masked = pattern.sub(mask, masked)
    found = {}
    for token in NUMBER.finditer(masked):
        found.setdefault(token[0].replace(",", ""), text[token.start():token.end()])
    return found


def paragraph_spans(lines: list[str]) -> Iterator[tuple[str, int, int]]:
    """Yield reviewed sections and their half-open line ranges in the source Markdown."""
    section = ""
    start = None
    for index, line in enumerate([*lines, ""]):
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line.strip())
        if not line.strip() or heading or LIST_ITEM.match(line):
            if start is not None:
                yield section, start, index
                start = None
        if heading:
            level, title = heading.groups()
            if len(level) <= 2:
                section = title if level == "##" and title in REVIEW_SECTIONS else ""
        elif section and line.strip() and start is None:
            start = index


def review_report(report: dict) -> list[dict]:
    """Use the saved version's own excerpts. An unreferenced paragraph has no number comparison."""
    citations = report.get("citations") or []
    if not citations and report.get("completion") == "partial" and report.get("reason"):
        return []
    source_numbers = {item["label"]: number_tokens(item.get("text") or "") for item in citations}
    rows = []
    lines = (report.get("markdown") or "").splitlines()
    for section, start, end in paragraph_spans(lines):
        paragraph = "\n".join(lines[start:end]).strip()
        labels = list(dict.fromkeys(label for label in LABEL.findall(paragraph) if label in source_numbers))
        missing = []
        if labels:
            supported_tokens = set().union(*(source_numbers[label] for label in labels))
            missing = [original for token, original in number_tokens(paragraph).items() if token not in supported_tokens]
        rows.append({"section": section, "text": paragraph, "labels": labels, "missing_numbers": missing})
    return rows
