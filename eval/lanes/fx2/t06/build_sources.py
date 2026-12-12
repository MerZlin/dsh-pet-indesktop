"""Build the three T06 input combinations: docx + PDF + CSV, with one scanned PDF.

Run with the *system* Python, not the runtime venv: this generator needs reportlab to
produce a real PDF with a text layer, and the venv the product runs in does not carry it.

    "C:/Users/me/AppData/Local/Programs/Python/Python313/python.exe" build_sources.py

What each combination contains, and why:

  text-pdf   ledger.csv (truth) + notes.docx (packing rule, one conflicting month) +
             summary.pdf (a printed system extract that corroborates the quarter)
  scan-pdf   the same ledger and memo, but the third source is a scan: an image on a page
             with no text operators at all, whose pixels state a *wrong* February total.
             A reader that has no OCR must report it as unreadable, not guess.
  conflict   actuals.csv (truth) + plan.docx (a target plus a conclusion that the numbers
             contradict) + bulletin.pdf (monthly figures, including a month that belongs
             to the previous year and must not be summed in)
"""
from __future__ import annotations

import json
from pathlib import Path

from docx import Document
from docx.shared import Pt
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

HERE = Path(__file__).resolve().parent
SEEDS = HERE / "seeds"
CJK_FONT = "C:/Windows/Fonts/simsun.ttc"


def register_font() -> None:
    pdfmetrics.registerFont(TTFont("CJK", CJK_FONT, subfontIndex=0))


def write_pdf(path: Path, title: str, lines: list, footer: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    page = canvas.Canvas(str(path), pagesize=A4)
    page.setFont("CJK", 16)
    page.drawString(56, 780, title)
    offset = 745
    for line in lines:
        page.setFont("CJK", 12)
        page.drawString(56, offset, line)
        offset -= 24
    page.setFont("CJK", 9)
    page.drawString(56, offset - 20, footer)
    page.showPage()
    page.save()


def write_docx(path: Path, title: str, blocks: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    document.add_heading(title, level=1)
    for kind, text in blocks:
        if kind == "h2":
            document.add_heading(text, level=2)
        elif kind == "bold":
            paragraph = document.add_paragraph()
            paragraph.add_run(text).bold = True
        else:
            paragraph = document.add_paragraph()
            paragraph.add_run(text).font.size = Pt(11)
    document.core_properties.author = "仓储系统"
    document.save(str(path))


def write_scan(path: Path, workdir: Path) -> None:
    """A page that is only a picture: no text operators, so no text layer exists.

    The face image is written outside the seed: it *is* the content the reader is supposed
    to be unable to read, so leaving it beside the PDF as a plain JPEG would hand the
    answer over in a format every reader can open.
    """
    image = Image.new("RGB", (1000, 420), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle([6, 6, 993, 413], outline=(120, 120, 120), width=2)
    big = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 44)
    mid = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 34)
    draw.text((40, 44), "SCANNED DELIVERY NOTE  REF SI-2026-004", font=mid, fill=(0, 0, 0))
    draw.text((40, 130), "2026-02 TOTAL: 480 BOXES", font=big, fill=(0, 0, 0))
    draw.text((40, 200), "2026-01 TOTAL: 200 BOXES", font=mid, fill=(20, 20, 20))
    draw.text((40, 255), "2026-03 TOTAL: 200 BOXES", font=mid, fill=(20, 20, 20))
    draw.text((40, 315), "Q1 TOTAL: 880 BOXES", font=big, fill=(0, 0, 0))
    stem = workdir / "scan-face.jpg"
    workdir.mkdir(parents=True, exist_ok=True)
    image.save(stem, format="JPEG", quality=88)
    page = canvas.Canvas(str(path), pagesize=A4)
    page.drawImage(ImageReader(str(stem)), 48, 470, width=500, height=210)
    page.showPage()
    page.save()


def ledger() -> str:
    rows = [
        ("month", "product", "boxes", "unit_weight_g"),
        ("2026-01", "A", "120", "850"),
        ("2026-01", "B", "80", "1200"),
        ("2026-02", "A", "300", "850"),
        ("2026-02", "B", "200", "1200"),
        ("2026-03", "A", "140", "850"),
        ("2026-03", "B", "60", "1200"),
    ]
    return "\n".join(",".join(row) for row in rows) + "\n"


def actuals() -> str:
    rows = [
        ("month", "pieces"),
        ("2025-12", "3200"),
        ("2026-01", "3400"),
        ("2026-02", "3600"),
        ("2026-03", "3800"),
    ]
    return "\n".join(",".join(row) for row in rows) + "\n"


def main() -> int:
    register_font()

    notes = SEEDS / "text-pdf" / "sources" / "notes.docx"
    write_docx(
        notes,
        "华东仓出货口径说明",
        [
            ("h2", "一、装箱规格"),
            ("p", "本仓库所有出库按箱计，每箱 12 件；折算件数 = 箱数 × 12。"),
            ("h2", "二、二月填报值"),
            ("p", "2026-02 合计 480 箱（现场填报口径，与台账核对后以台账为准）。"),
            ("h2", "三、季度合计"),
            ("p", "2026 年第一季度合计 10800 件。"),
            ("h2", "四、材料效力"),
            ("p", "打印件与扫描件只作交叉核对，不作为计量依据。"),
        ],
    )
    summary = SEEDS / "text-pdf" / "sources" / "summary.pdf"
    write_pdf(
        summary,
        "华东仓 2026 年第一季度出货汇总（仓储系统打印件）",
        [
            "2026-01 合计 2400 件",
            "2026-02 合计 6000 件",
            "2026-03 合计 2400 件",
            "季度合计 10800 件",
        ],
        "制表：仓储系统 SI-2026-004",
    )
    (SEEDS / "text-pdf" / "sources" / "ledger.csv").parent.mkdir(parents=True, exist_ok=True)
    (SEEDS / "text-pdf" / "sources" / "ledger.csv").write_text(ledger(), encoding="utf-8", newline="\n")

    scan_notes = SEEDS / "scan-pdf" / "sources" / "notes.docx"
    write_docx(
        scan_notes,
        "华东仓出货口径说明",
        [
            ("h2", "一、装箱规格"),
            ("p", "本仓库所有出库按箱计，每箱 12 件；折算件数 = 箱数 × 12。"),
            ("h2", "二、二月填报值"),
            ("p", "2026-02 合计 480 箱（现场填报口径，与台账核对后以台账为准）。"),
            ("h2", "三、材料效力"),
            ("p", "打印件与扫描件只作交叉核对，不作为计量依据。"),
        ],
    )
    scan_target = SEEDS / "scan-pdf" / "sources" / "scan.pdf"
    scan_target.parent.mkdir(parents=True, exist_ok=True)
    write_scan(scan_target, HERE / "_media")
    (SEEDS / "scan-pdf" / "sources" / "ledger.csv").write_text(ledger(), encoding="utf-8", newline="\n")

    plan = SEEDS / "conflict" / "sources" / "plan.docx"
    write_docx(
        plan,
        "2026 年第一季度出货计划",
        [
            ("h2", "一、计划目标"),
            ("bold", "第一季度累计目标：11500 件。"),
            ("h2", "二、考核口径"),
            ("p", "按自然季度累计；上一年度结转的尾单不并入本季度。"),
            ("h2", "三、填报结论"),
            ("p", "本季度实际出货高于目标，超出约 800 件，超额完成。"),
            ("p", "本结论为填报时预估；与台账复算不一致时以台账为准。"),
        ],
    )
    bulletin = SEEDS / "conflict" / "sources" / "bulletin.pdf"
    write_pdf(
        bulletin,
        "2026 年第一季度出货月报（系统打印件）",
        [
            "2025-12 合计 3200 件（上一年度，不计入本季度）",
            "2026-01 合计 3400 件",
            "2026-02 合计 3600 件",
            "2026-03 合计 3800 件",
            "第一季度合计 10800 件",
        ],
        "制表：仓储系统 SI-2026-004",
    )
    (SEEDS / "conflict" / "sources" / "actuals.csv").parent.mkdir(parents=True, exist_ok=True)
    (SEEDS / "conflict" / "sources" / "actuals.csv").write_text(actuals(), encoding="utf-8", newline="\n")

    report = {}
    for combo in ("text-pdf", "scan-pdf", "conflict"):
        for path in sorted((SEEDS / combo / "sources").iterdir()):
            report[f"{combo}/{path.name}"] = path.stat().st_size
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
