"""Convert local PDF and DOCX snapshots into application-owned evidence."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from .contracts import BoundingBox, Evidence, Locator

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter
    from docling_core.transforms.chunker.doc_chunk import DocChunk


DOCUMENT_FORMATS = {"pdf", "docx", "txt", "md", "markdown"}
_SENTENCE_MARK = re.compile(
    r"""\b(?:[a-z](?:\.[a-z])*|dr|mr|mrs|ms|prof|figs?|tabs?|eqs?|secs?|refs?|no|vs|cf|et\s+al)\.
        |(?P<end>[。！？]+[”’」』）》】"']*|(?<![.!?])[.!?]+[”’"')\]}»]*(?=\s|$))""",
    re.IGNORECASE | re.VERBOSE,
)


@dataclass(frozen=True)
class ParsedDocument:
    evidence: list[Evidence]
    structure: dict


def parse_document(
    path: Path,
    *,
    document_id: str,
    source_id: str | None = None,
    title: str | None = None,
    rapidocr_model_dir: Path | None = None,
) -> list[Evidence]:
    """Parse a snapshot and retain Docling item-level locations.

    DOCX paragraph numbers include headings in parsed reading order. PDF boxes
    describe source items, including when long chunks are split into excerpts.
    """
    return parse_snapshot(
        path, document_id=document_id, source_id=source_id, title=title,
        rapidocr_model_dir=rapidocr_model_dir, chunk_size=2000,
    ).evidence


def parse_snapshot(
    path: Path,
    *,
    document_id: str,
    source_id: str | None = None,
    title: str | None = None,
    rapidocr_model_dir: Path | None = None,
    chunk_size: int = 360,
) -> ParsedDocument:
    path = Path(path)
    format_name = path.suffix.lower().removeprefix(".")
    if format_name not in DOCUMENT_FORMATS:
        raise ValueError("expected a local PDF, DOCX, TXT or Markdown file")

    content = path.read_bytes()
    source_id = document_id if source_id is None else source_id
    title = path.stem if title is None else title
    snapshot_id = f"sha256:{sha256(content).hexdigest()}"
    if format_name in {"txt", "md", "markdown"}:
        normalized_lines = content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        chunks = list(_text_chunks(normalized_lines, markdown=format_name != "txt"))
        structure = {
            "format": format_name,
            "paragraphs": [{"text": text, "location": locators[0].model_dump(exclude_none=True)}
                           for text, _, locators in chunks],
        }
    else:
        chunks, structure = _docling_chunks(path.name, content, format_name, rapidocr_model_dir)

    evidence = []
    for raw_text, context, locators in chunks:
        heading = context[: min(500, chunk_size // 3)].strip()
        for text in _split_text(raw_text, chunk_size, prefer_sentences=True):
            # Keep the source passage intact before spending the remaining budget on repeated headings.
            prefix = heading[:max(0, chunk_size - len(text) - 1)].rstrip()
            identity = "\0".join((document_id, source_id, snapshot_id, str(len(evidence))))
            evidence.append(
                Evidence(
                    evidence_id=f"ev:{sha256(identity.encode()).hexdigest()}",
                    document_id=document_id,
                    source_id=source_id,
                    snapshot_id=snapshot_id,
                    title=title[:256],
                    text=text,
                    retrieval_text=prefix + "\n" + text if prefix else text,
                    locators=locators,
                )
            )
    return ParsedDocument(evidence=evidence, structure=structure)


def _docling_chunks(filename, content, format_name, rapidocr_model_dir):
    from docling.datamodel.base_models import ConversionStatus, DocumentStream
    from docling_core.transforms.chunker import HierarchicalChunker
    from docling_core.types.doc import TableItem, TextItem

    conversion = _converter(rapidocr_model_dir).convert(
        DocumentStream(name=filename, stream=BytesIO(content))
    )
    if conversion.status != ConversionStatus.SUCCESS:
        raise ValueError("document conversion did not finish successfully")
    doc = conversion.document
    paragraphs = {}
    if format_name == "docx":
        items = (item for item, _ in doc.iterate_items() if isinstance(item, (TextItem, TableItem)))
        paragraphs = {item.self_ref: number for number, item in enumerate(items, start=1)}

    chunker = HierarchicalChunker()
    chunks = []
    for chunk in chunker.chunk(doc):
        if not chunk.text.strip():
            continue
        locators = _chunk_locators(chunk, paragraphs)
        context = chunker.contextualize(chunk)
        chunks.append((chunk.text, context[: -len(chunk.text)].strip(), locators))
    return chunks, {"format": format_name, "document": doc.export_to_dict()}


def _text_chunks(content: str, *, markdown: bool) -> Iterator[tuple[str, str, list[Locator]]]:
    headings: dict[int, str] = {}
    blocks = re.split(r"\n[ \t]*\n", content)
    paragraph = 0
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        paragraph += 1
        if markdown:
            heading = re.fullmatch(r"(#{1,6})[ \t]+(.+)", block.split("\n", 1)[0])
            if heading:
                level = len(heading[1])
                headings = {key: value for key, value in headings.items() if key < level}
                headings[level] = heading[2].strip()
                remainder = block.split("\n", 1)[1:]
                block = remainder[0].strip() if remainder else block
        section = " / ".join(headings.values())[:256] or None
        yield block, "\n".join(headings.values()), [Locator(section=section, paragraph=paragraph)]


@lru_cache(maxsize=2)
def _converter(rapidocr_model_dir: Path | None) -> "DocumentConverter":
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    model_paths = {}
    if rapidocr_model_dir is not None:
        model_paths = {
            "det_model_path": str(rapidocr_model_dir / "PP-OCRv6_det_small.onnx"),
            "cls_model_path": str(rapidocr_model_dir / "ch_ppocr_mobile_v2.0_cls_mobile.onnx"),
            "rec_model_path": str(rapidocr_model_dir / "PP-OCRv6_rec_small.onnx"),
        }
        keys_path = rapidocr_model_dir / "ppocrv6_dict.txt"
        if keys_path.is_file():
            model_paths["rec_keys_path"] = str(keys_path)

    pdf_options = PdfPipelineOptions(
        accelerator_options=AcceleratorOptions(device="cpu", num_threads=2),
        ocr_options=RapidOcrOptions(lang=["ch"], backend="onnxruntime", **model_paths),
        enable_remote_services=False,
    )
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF, InputFormat.DOCX],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options)},
    )


def _chunk_locators(chunk: "DocChunk", paragraphs: dict[str, int]) -> list[Locator]:
    section = " / ".join(chunk.meta.headings or [])[:256].strip() or None
    locators = []
    for item in chunk.meta.doc_items:
        for prov in item.prov:
            bbox = prov.bbox
            locators.append(
                Locator(
                    page_number=prov.page_no,
                    bbox=BoundingBox(l=bbox.l, t=bbox.t, r=bbox.r, b=bbox.b),
                    coord_origin=bbox.coord_origin.value,
                    section=section,
                )
            )
        if not item.prov and item.self_ref in paragraphs:
            locators.append(Locator(section=section, paragraph=paragraphs[item.self_ref]))
    if len(locators) > 16:
        pages = sorted({item.page_number for item in locators if item.page_number is not None})
        if pages and len(pages) <= 16:
            return [Locator(section=section, page_number=page) for page in pages]
        if not pages and len({item.paragraph for item in locators if item.paragraph}) > 16:
            first = min(item.paragraph for item in locators if item.paragraph is not None)
            return [Locator(section=section, paragraph=first)]
        raise ValueError("evidence chunk exceeds the number of pages supported by one citation")
    return locators


def _sentence_ends(text: str) -> Iterator[int]:
    """Consume abbreviations as a whole and retain closing quotation marks with their sentence."""
    for match in _SENTENCE_MARK.finditer(text):
        if match.lastgroup == "end":
            yield match.end()


def _split_text(text: str, limit: int, *, prefer_sentences: bool = False) -> Iterator[str]:
    if limit < 1:
        raise ValueError("chunk text budget must be positive")
    text = text.strip()
    boundaries = _sentence_ends(text) if prefer_sentences and len(text) > limit else iter(())
    boundary = next(boundaries, None)
    start = 0
    while len(text) - start > limit:
        maximum = start + limit
        end = start
        while boundary is not None and boundary <= maximum:
            end = boundary
            boundary = next(boundaries, None)
        if end <= start:
            delimiter = max(text.rfind("\n", start, maximum), text.rfind(" ", start, maximum))
            end = delimiter if delimiter - start > limit // 2 else maximum
        yield text[start:end].rstrip()
        start = end
        while start < len(text) and text[start].isspace():
            start += 1
    if start < len(text):
        yield text[start:]
