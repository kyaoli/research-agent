"""Generate the fixed synthetic stage-1 evaluation documents."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from io import BytesIO

import pymupdf
from docx import Document


OUT = Path(__file__).resolve().parent / "documents"


def pdf(name, pages, *, chinese=True, scanned=False):
    font = "china-s" if chinese else "helv"
    with pymupdf.open() as source, pymupdf.open() as raster:
        for heading, paragraphs in pages:
            page = source.new_page(width=595, height=842)
            page.insert_text((70, 100), heading, fontname=font, fontsize=24)
            for line, paragraph in enumerate(paragraphs):
                page.insert_text((70, 175 + line * 53), paragraph, fontname=font, fontsize=18)
            if scanned:
                output_page = raster.new_page(width=595, height=842)
                output_page.insert_image(output_page.rect, pixmap=page.get_pixmap(dpi=160))
        (raster if scanned else source).save(OUT / name, deflate=True, no_new_id=True)


def docx(name, title, sections, *, table=None):
    document = Document()
    document.add_heading(title, level=0)
    for heading, body in sections:
        document.add_heading(heading, level=1)
        document.add_paragraph(body)
    if table:
        document.add_heading("传感器校准表", level=1)
        grid = document.add_table(rows=0, cols=len(table[0]))
        grid.style = "Table Grid"
        for row in table:
            for cell, value in zip(grid.add_row().cells, row, strict=True):
                cell.text = value
    buffer = BytesIO()
    document.save(buffer)
    with ZipFile(buffer) as source, ZipFile(OUT / name, "w") as target:
        for key in source.namelist():
            target.writestr(ZipInfo(key), source.read(key), compress_type=ZIP_DEFLATED)


def text(name, body):
    (OUT / name).write_text(body + "\n", encoding="utf-8")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    pdf("battery-a.pdf", [
        ("电池耐久试验说明", ["电池耐久试验采用室内恒流放电。"]),
        ("甲型设备实测", ["甲型设备的电池续航为 12 小时。", "甲型设备的充电时间为 110 分钟。"]),
    ])
    pdf("battery-b-scan.pdf", [
        ("乙型设备检测记录", ["乙型设备的电池续航为 8 小时。", "乙型设备的充电时间为 75 分钟。"]),
    ], scanned=True)
    pdf("solar-array.pdf", [
        ("Solar array acceptance", ["The solar array outputs 420 watts at peak.", "The panel tilt is set to 32 degrees."]),
    ], chinese=False)
    docx("chamber.docx", "环境舱试验日志", [
        ("环境温度", "环境舱温度设为 23 摄氏度。"),
        ("湿度条件", "环境舱的相对湿度为 45%。"),
    ])
    docx("calibration-table.docx", "传感器校准说明", [
        ("校准基准", "校准使用参考压力计。"),
    ], table=[
        ["传感器", "许用误差", "校准周期"],
        ["P2 压力传感器", "2.5 帕", "90 天"],
        ["T4 温度传感器", "0.3 摄氏度", "180 天"],
    ])
    docx("pump-archive.docx", "Pump maintenance archive", [
        ("Seal replacement", "Replace the coolant pump seal every 480 operating hours."),
        ("Spare stock", "The archive lists 14 spare coolant pump seals."),
    ])
    text("spectrometer.md", """# 光谱仪验收

## 检测参数

光谱仪的激发波长为 532 纳米。

光谱仪的积分时间设为 260 毫秒。""")
    text("wind-rig.txt", """Wind tunnel rig verification

The target wind speed is 14 meters per second.

The propeller diameter is 68 centimeters.""")
    text("thermal-station.md", """# Thermal station commissioning

## Shutdown settings

The heat sink alarm threshold is 71 degrees Celsius.

The thermal station fan stops 38 seconds after shutdown.""")
    text("radio.txt", """无线电中继验收

中继电台的工作频率为 433 兆赫。

中继电台的数据包重发上限为 4 次。""")
    text("battery-archive.txt", """往年电池试验归档

归档甲型设备的电池续航为 30 小时。

归档乙型设备的电池续航为 27 小时。

紫型电池的循环寿命为 560 次。""")
    text("hatch-archive.md", """# Hatch vibration archive

The vibration test of hatch Z lasted 96 minutes.

The hatch controller firmware was version 4.7.2.""")
