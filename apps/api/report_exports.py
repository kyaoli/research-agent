"""Render the immutable report and its saved source locators."""

import re
from html import escape
from io import BytesIO

import pymupdf
from docx import Document
from docx.oxml.ns import qn

from .pdf_preview import PDF_LOCK


def report_lines(report: dict):
    for line in report["markdown"].splitlines():
        heading = re.fullmatch(r"(#{1,6})[ \t]+(.+)", line)
        if heading:
            yield len(heading[1]), heading[2]
        else:
            yield 0, line
    if report.get("citations"):
        yield 2, "来源定位"
    for citation in report.get("citations", []):
        yield 3, f'[{citation["label"]}] {citation.get("title") or citation["filename"]}'
        if citation.get("url"):
            yield 0, citation["url"]
        elif citation.get("filename") and citation["filename"] != citation.get("title"):
            yield 0, citation["filename"]
        if citation.get("fetched_at"):
            yield 0, f'抓取时间 {citation["fetched_at"]}'
        for locator in citation.get("locators", []):
            parts = []
            if locator.get("page_number"):
                parts.append(f'第 {locator["page_number"]} 页')
            if locator.get("paragraph"):
                parts.append(f'第 {locator["paragraph"]} 段')
            if locator.get("section"):
                parts.append(locator["section"])
            if locator.get("bbox") and locator.get("coord_origin"):
                box = locator["bbox"]
                coords = ", ".join(str(box[key]) for key in ("l", "t", "r", "b"))
                parts.append(f'坐标 ({coords}) {locator["coord_origin"]}')
            if parts:
                yield 0, " · ".join(parts)
        yield 0, f'证据 {citation["evidence_id"]} · 快照 {citation["snapshot_id"]}'


def render_docx(report: dict) -> bytes:
    document = Document()
    for name in ("Normal", *(f"Heading {level}" for level in range(1, 7))):
        style = document.styles[name]
        style.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "Microsoft YaHei")
    for level, line in report_lines(report):
        # OOXML allows tabs and line feeds but rejects other C0 characters.
        line = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", line)
        if level:
            document.add_heading(line, level=level)
        else:
            document.add_paragraph(line)
    destination = BytesIO()
    document.save(destination)
    return destination.getvalue()


def render_pdf(report: dict) -> bytes:
    body = []
    urls = {
        item["url"] for item in report.get("citations", ())
        if (item.get("url") or "").startswith(("http://", "https://"))
    }
    for level, line in report_lines(report):
        tag = f"h{level}" if level else "p"
        # Give long unbroken identifiers and URLs real wrap opportunities.
        wrapped = re.sub(r"[\x21-\x7e]{60,}", lambda match: "\u200b".join(
            match[0][start:start + 45] for start in range(0, len(match[0]), 45)
        ), line)
        safe = escape(wrapped)
        if line in urls:
            safe = f'<a href="{escape(line)}">{safe}</a>'
        body.append(f"<{tag}>{safe or '&#160;'}</{tag}>")
    with PDF_LOCK:
        return _write_pdf("".join(body))


def _write_pdf(body: str) -> bytes:
    page = pymupdf.paper_rect("a4")
    content = pymupdf.Rect(48, 48, page.width - 48, page.height - 48)
    story = pymupdf.Story(
        html='<html lang="zh-Hans"><body>' + body + "</body></html>",
        user_css="body { font-family: sans-serif; font-size: 11pt; } p { margin: 0 0 4pt; } "
        "h1 { font-size: 21pt; } h2 { font-size: 15pt; } h3 { font-size: 12pt; }",
    )
    with story.write_with_links(lambda *_: (page, content, None)) as document:
        return document.tobytes()
