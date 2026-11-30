"""Generate the synthetic Stage 0 battery experiment fixtures."""

from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pymupdf
from docx import Document


FIXTURES = Path(__file__).resolve().parent / "documents"


def add_page(pdf: pymupdf.Document, heading: str, paragraphs: list[str]) -> pymupdf.Page:
    page = pdf.new_page(width=595, height=842)
    page.insert_text((72, 95), heading, fontname="china-s", fontsize=26)
    for index, paragraph in enumerate(paragraphs):
        page.insert_text((72, 175 + index * 42), paragraph, fontname="china-s", fontsize=18)
    return page


def make_text_pdf(directory: Path) -> None:
    with pymupdf.open() as pdf:
        add_page(pdf, "电池试验记录", ["实验室对两台设备使用同一试验流程。"])
        add_page(pdf, "设备 A 测量记录", ["设备 A 的电池续航为 12 小时。"])
        pdf.save(directory / "battery-text.pdf", no_new_id=True)


def make_scan_pdf(directory: Path) -> None:
    with pymupdf.open() as source, pymupdf.open() as scanned:
        source_page = add_page(source, "设备 B 测量记录", ["设备 B 的电池续航为 8 小时。"])
        image = source_page.get_pixmap(dpi=160)
        page = scanned.new_page(width=595, height=842)
        page.insert_image(page.rect, pixmap=image)
        scanned.save(directory / "battery-scan.pdf", deflate=True, no_new_id=True)


def make_docx(directory: Path) -> None:
    doc = Document()
    doc.add_heading("电池试验环境", level=0)
    doc.add_heading("温度条件", level=1)
    doc.add_paragraph("本次电池试验的环境温度为 23 摄氏度。")
    doc.add_heading("试验方法", level=1)
    doc.add_paragraph("每台设备在完全充电后开始计时。")
    buffer = BytesIO()
    doc.save(buffer)
    # Normalize ZIP timestamps so identical fixtures keep their snapshot IDs.
    with ZipFile(buffer) as source, ZipFile(directory / "battery-environment.docx", "w") as output:
        for name in source.namelist():
            output.writestr(ZipInfo(name), source.read(name), compress_type=ZIP_DEFLATED)


if __name__ == "__main__":
    FIXTURES.mkdir(parents=True, exist_ok=True)
    make_text_pdf(FIXTURES)
    make_scan_pdf(FIXTURES)
    make_docx(FIXTURES)
