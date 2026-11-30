"""Make transient PDF previews at saved Docling locators."""

from dataclasses import dataclass
from threading import Lock
from urllib.parse import quote

import pymupdf


# PyMuPDF does not support concurrent calls from multiple threads.
PDF_LOCK = Lock()


@dataclass(frozen=True)
class Preview:
    status: str
    page: int | None = None
    pdf: bytes | None = None


def _annotation_rect(page, locator):
    box = locator.bbox
    origin = locator.coord_origin
    if box is None or origin not in {"TOPLEFT", "BOTTOMLEFT"}:
        return None
    # Docling measures in unscaled PDF user units, on the rotated CropBox.
    width, height = page.cropbox.width, page.cropbox.height
    if page.rotation % 180:
        width, height = height, width
    if width <= 0 or height <= 0:
        return None
    top, bottom = box.t, box.b
    if origin == "BOTTOMLEFT":
        top, bottom = height - top, height - bottom
    rect = pymupdf.Rect(box.l, top, box.r, bottom)
    if rect.is_empty or rect.is_infinite:
        return None
    # Accept parser roundoff at the edges, but reject coordinates outside the page.
    bounds = pymupdf.Rect(-0.5, -0.5, width + 0.5, height + 0.5)
    if not bounds.contains(rect):
        return None
    clipped = rect & pymupdf.Rect(0, 0, width, height)
    if clipped.is_empty:
        return None
    # PyMuPDF annotation APIs use the unrotated CropBox after /UserUnit scaling.
    scale = page.rect.width / width
    return clipped * page.derotation_matrix * pymupdf.Matrix(scale, scale)


def inspect_pdf(path, locators, *, render=False) -> Preview:
    if not any(locator.page_number for locator in locators):
        return Preview("document")
    with PDF_LOCK:
        try:
            with pymupdf.open(path) as source:
                if not source.is_pdf or source.needs_pass:
                    return Preview("document")
                first_page = None
                first_highlight = None
                for locator in locators:
                    number = locator.page_number
                    if number is None or not 1 <= number <= len(source):
                        continue
                    first_page = first_page or number
                    page = source[number - 1]
                    rect = _annotation_rect(page, locator)
                    if rect is None:
                        continue
                    if render:
                        page.add_highlight_annot(rect)
                    first_highlight = first_highlight or number
                if first_highlight is not None:
                    pdf = source.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP) if render else None
                    return Preview("highlight", first_highlight, pdf)
                return Preview("page", first_page) if first_page else Preview("document")
        except (OSError, RuntimeError, ValueError):
            return Preview("document")


def preview_metadata(item, document, path) -> dict:
    direct = f"/api/documents/{document.id}/file"
    if document.format != "pdf":
        return {"preview_status": None, "preview_url": direct}
    preview = inspect_pdf(path, item.locators)
    target = f"/api/evidence/{quote(item.evidence_id, safe='')}/highlight" if preview.status == "highlight" else direct
    fragment = f"#page={preview.page}" if preview.page else ""
    return {"preview_status": preview.status, "preview_url": target + fragment}
