"""Generates the .docx and image fixtures used by the doc.read / doc.replace tests.

Run with the isolated interpreter:

    D:/dsh-pet-4.5/evidence/45/r0-runtime/venv/Scripts/python.exe \
        crates/pet-tools/tests/fixtures/make_docx.py

    # only the image fixtures, leaving the committed .docx files untouched
    D:/dsh-pet-4.5/evidence/45/r0-runtime/venv/Scripts/python.exe -c \
        "import sys; sys.path.insert(0, 'crates/pet-tools/tests/fixtures'); \
         import make_docx; make_docx.build_images()"

The fixtures are committed; this script only documents how they were produced and
lets a fresh machine regenerate byte-identical-in-shape files. No network access is
involved.

The point of `report.docx` is the cross-run split: Word splits a sentence into
several `<w:r>` elements whenever formatting, proofing language or an edit forces
it, so the text a human reads as one phrase is stored in several `<w:t>` nodes. A
replacement implementation that only looks inside one `<w:t>` cannot see
"待补完的实验数据" at all.

`report.docx` also carries one picture of its own (`word/media/image1.png`, drawing
`docPr` id 1, relationship `rId9`), which is what makes it the fixture for "inserting
a second image must not reuse an id the document already uses".

The image fixtures are real files in both formats, at known pixel sizes, so a test
can assert the DrawingML extent the tool derives from them:

| file        | format | pixels     |
|-------------|--------|------------|
| `chart.png` | PNG    | 40 x 24    |
| `wide.png`  | PNG    | 1200 x 300 |
| `tall.png`  | PNG    | 200 x 1600 |
| `photo.jpg` | JPEG   | 32 x 16    |
"""

import os
import struct
import zlib

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt

HERE = os.path.dirname(os.path.abspath(__file__))


def _tiny_png(path):
    """A 1x1 opaque PNG, built with zlib so no image library is needed."""
    def chunk(kind, payload):
        body = kind + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(
            ">I", zlib.crc32(body) & 0xFFFFFFFF
        )

    raw = b"\x00\xff\x00\x00"  # filter byte + one RGB pixel
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as handle:
        handle.write(png)


def build_report(path, image):
    doc = Document()

    title = doc.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = title.add_run("实验报告")
    run.bold = True
    run.font.size = Pt(18)

    # Cross-run phrase: three runs, one bold, no formatting change that would
    # merge them in the file.
    body = doc.add_paragraph()
    body.add_run("本次实验围绕材料性能展开，")
    bold = body.add_run("关键结论")
    bold.bold = True
    body.add_run("如下：样品在恒温条件下表现稳定。")

    doc.add_paragraph("摘要：本报告记录三组样品的测试过程与结果。")

    table = doc.add_table(rows=3, cols=3)
    table.style = "Table Grid"
    for row, values in enumerate(
        [("样品", "温度/℃", "结论"), ("A", "120", "合格"), ("B", "150", "复核")]
    ):
        for column, value in enumerate(values):
            table.cell(row, column).text = value

    # The phrase doc.replace targets, deliberately split across two runs.
    target = doc.add_paragraph()
    target.add_run("待补完的")
    target.add_run("实验数据")
    target.add_run("见下表。")

    caption = doc.add_paragraph()
    caption.add_run("图示：")
    caption.add_run().add_picture(image, width=Pt(24))

    doc.save(path)


def build_duplicate(path):
    doc = Document()
    doc.add_paragraph("重复出现的文本")
    doc.add_paragraph("重复出现的文本")
    doc.save(path)


def build_template(path):
    """The blank-template shape the end-to-end run could not fill.

    Every open position in it is one the string-replacement-only tool had no way to
    address: an empty table cell, a heading with nothing written under it, and a
    phrase that occurs twice. The centred paragraph is the anchor for the
    "insert a paragraph and keep the formatting" case: its ``w:pPr`` carries
    ``<w:jc w:val="center"/>``, which an inserted paragraph either keeps or loses.
    """
    doc = Document()
    heading = doc.add_paragraph()
    heading.add_run("实验报告模板")
    heading.style = doc.styles["Heading 1"]

    anchor = doc.add_paragraph("居中说明：")
    anchor.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc.add_paragraph("重复标记")
    doc.add_paragraph("重复标记")

    table = doc.add_table(rows=2, cols=4)
    table.style = "Table Grid"
    for row, values in enumerate(
        [("学生姓名：", "", "学号：", ""), ("实验地点：", "", "实验时间：", "")]
    ):
        for column, value in enumerate(values):
            if value:
                table.cell(row, column).text = value

    doc.add_paragraph("结尾段落")

    extra = doc.add_table(rows=1, cols=2)
    extra.style = "Table Grid"
    extra.cell(0, 0).text = "补充："

    doc.add_paragraph("报告完毕")
    doc.save(path)


def build_images():
    """The image fixtures, in the pixel sizes the tests assert.

    `insertImage` derives the DrawingML extent from the image header when the caller
    does not give a size, so the fixtures have known dimensions: a 40x24 image inside
    the text column, a 1200x300 one wider than the column, and a real JPEG so the
    byte-sniffing path is exercised for both formats.
    """
    from PIL import Image, ImageDraw

    chart = Image.new("RGB", (40, 24), (32, 96, 160))
    ImageDraw.Draw(chart).rectangle([6, 4, 33, 19], fill=(220, 180, 40))
    chart.save(os.path.join(HERE, "chart.png"), format="PNG", optimize=False)

    wide = Image.new("RGB", (1200, 300), (240, 240, 240))
    draw = ImageDraw.Draw(wide)
    for x in range(0, 1200, 40):
        for y in range(0, 300, 40):
            if (x // 40 + y // 40) % 2 == 0:
                draw.rectangle([x, y, x + 39, y + 39], fill=(60, 60, 90))
    wide.save(os.path.join(HERE, "wide.png"), format="PNG", optimize=False)

    tall = Image.new("RGB", (200, 1600), (250, 250, 250))
    draw = ImageDraw.Draw(tall)
    draw.rectangle([20, 20, 179, 1579], outline=(40, 120, 40), width=6)
    tall.save(os.path.join(HERE, "tall.png"), format="PNG", optimize=False)

    photo = Image.new("RGB", (32, 16), (200, 60, 60))
    photo.save(os.path.join(HERE, "photo.jpg"), format="JPEG", quality=90)


def main():
    image = os.path.join(HERE, "pixel.png")
    _tiny_png(image)
    build_report(os.path.join(HERE, "report.docx"), image)
    build_duplicate(os.path.join(HERE, "duplicate.docx"))
    build_template(os.path.join(HERE, "template.docx"))
    os.remove(image)
    build_images()


if __name__ == "__main__":
    main()
