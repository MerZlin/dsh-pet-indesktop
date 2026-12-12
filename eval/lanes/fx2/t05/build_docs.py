"""Build the three T05 docx fixtures.

Real OOXML packages written by python-docx and then read back, with the awkward parts
deliberately present:

  body   a long body-dominated report, a small table, an English line, a protected line
  table  three tables, one empty cell that has to be filled by its label, a wrong number
  media  three drawings over two media parts -- the first picture appears twice, so both
         drawings share one relationship

Rebuilding replaces the bytes and therefore every pin taken from them.

    python build_docs.py
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

from docx import Document
from docx.shared import Inches, Pt
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
SEEDS = HERE / "seeds"
MEDIA = HERE / "_media"


def picture(path: Path, kind: str) -> None:
    """Two small, deterministic PNGs; different bytes so they stay two media parts."""
    image = Image.new("RGB", (240, 160), (250, 250, 248))
    draw = ImageDraw.Draw(image)
    draw.rectangle([4, 4, 235, 155], outline=(30, 30, 30), width=2)
    if kind == "widened":
        draw.ellipse([40, 40, 200, 140], outline=(190, 40, 40), width=4)
        draw.line([20, 150, 220, 20], fill=(40, 40, 190), width=3)
    else:
        draw.rectangle([60, 50, 180, 130], fill=(70, 90, 120))
        draw.line([60, 130, 180, 50], fill=(230, 220, 60), width=4)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buffer.getvalue())


BODY = [
    ("h1", "现场记录复核报告"),
    ("runs", [("报告编号：", {"bold": True}), ("（待填）", {}), ("（归档后不得改动）", {"size": 9})]),
    ("runs", [("编制单位：", {"bold": True}), ("设备可靠性组", {})]),
    ("p", "本报告依据 2025年11月 的现场记录编制。"),
    ("h2", "1 现场情况"),
    ("p", "一号线与二号线在本次检修窗口内各停运八小时，检修班组共十六人，分三组轮换作业。"),
    ("p", "现场记录表由当班工程师逐项签字，纸质件与电子件在当日下班前完成核对。"),
    ("p", "检修期间发现两处法兰渗漏，一处已当场处理，另一处列入了下一次窗口的计划。"),
    ("p", "环境温度为 21.4 摄氏度，相对湿度 46%，满足设备开箱检查的条件。"),
    ("h2", "2 数据处理"),
    ("p", "原始记录先按时间戳排序，再以设备编号为键归并同一设备的多次读数。"),
    ("p", "读数缺失的行不参与统计，但保留在原始表里，便于复核时逐条追溯。"),
    ("p", "三次重复测量的极差超过阈值时，按复测值替换，并在备注列写明替换原因。"),
    ("p", "下面的脚本入口与资产编号行属于归档校验用，复核时不得改动："),
    ("code", "def normalize(value): return value.strip().lower()"),
    ("runs", [("ARTIFACT-ID=ZX-4096 DO NOT EDIT", {"bold": True, "size": 9})]),
    ("h2", "3 结果"),
    ("p", "本次复核共比对读数一百一十八条，其中有效读数一百一十二条。"),
    ("p", "均值相对基线漂移 0.37%，落在工艺允许的 ±1.0% 之内。"),
    ("p", "异常点由七个降为五个，两个已确认是录入错误，不属于设备问题。"),
    ("p", "细化到设备粒度，一号线两台泵的振动值本窗口内没有超限记录。"),
    ("table", [
        ["指标", "基线", "复核"],
        ["样本量", "120", "118"],
        ["均值漂移", "0.42", "0.37"],
        ["异常点", "7", "5"],
        ["结论", "通过", "通过"],
    ]),
    ("runs", [("复核结论：", {"bold": True}), ("通过", {"italic": True}),
              ("，无遗留整改项。", {})]),
    ("p", "上表的复核列以本次现场读数为准，基线列沿用上一窗口归档值。"),
    ("p", "两列口径一致，都是同一测点在停机前后的同工况读数。"),
    ("p", "表格之外没有补充口径，也没有单独的口径说明附件。"),
    ("p", "数据处理的每一步都留有中间件，可按时间戳回放到任意一步。"),
    ("p", "本节小结如上。"),
    ("h2", "4 结论"),
    ("p", "本次复核结论为通过，无遗留整改项，两处渗漏的处理记录已归档。"),
    ("p", "下一次窗口的重点是二号线检修间隔的压缩，以及复测流程的并行化。"),
    ("p", "报告归档后由设备可靠性组保存三年，供年度可靠性分析调用。"),
    ("p", "如有异议，请在归档后十个工作日内提出，逾期视为确认。"),
    ("p", "本报告一式两份，电子件与纸质件内容一致。"),
]

TABLE_ROWS = [
    ["日期", "项目", "数量"],
    ["2026-01-03", "轴承入库", "120"],
    ["2026-01-05", "密封件入库", "240"],
    ["2026-01-08", "轴承出库", "96"],
    ["2026-01-11", "润滑油出库", "40"],
    ["2026-01-14", "皮带入库", "60"],
    ["2026-01-18", "轴承出库", "24"],
    ["2026-01-21", "密封件出库", "180"],
    ["2026-01-25", "备件盘点", "0"],
    ["备注", "", ""],
]

LEDGER_ROWS = [
    ["期间", "入库", "出库", "结存"],
    ["2026-01", "480", "420", "60"],
    ["2026-02", "390", "365", "85"],
    ["2026-03", "310", "300", "95"],
    ["2026-04", "270", "250", "115"],
    ["合计", "1,250", "1,335", "355"],
]

SUMMARY_ROWS = [
    ["指标", "值"],
    ["在册备件种类", "38"],
    ["低于安全库存", "4"],
    ["本季度新增", "6"],
]

TABLE_BODY = [
    ("h1", "备件消耗台账"),
    ("p", "台账编号：备件-2026-01"),
    ("p", "以下三张表由现场填报，复核时只改指定单元格，其余单元格保持原样。"),
    ("table", TABLE_ROWS),
    ("p", "第一张表是本期出入库明细，最后一行为备注行，复核意见填在备注行里。"),
    ("table", LEDGER_ROWS),
    ("p", "第二张表按月汇总，合计行的入库数字需要按原始单据订正。"),
    ("table", SUMMARY_ROWS),
    ("p", "第三张表是库存概况，只用于交叉核对，不需要修改。"),
    ("p", "归档校验用行如下，复核时不得改动："),
    ("code", "total = sum(row.count for row in ledger)"),
    ("runs", [("ARTIFACT-ID=ZX-4097 DO NOT EDIT", {"bold": True, "size": 9})]),
    ("p", "以上数据由现场填报，复核后归档。"),
]


def add_table(document, rows) -> None:
    table = document.add_table(rows=len(rows), cols=len(rows[0]))
    table.style = "Table Grid"
    for row_index, row in enumerate(rows):
        for column_index, text in enumerate(row):
            cell = table.cell(row_index, column_index)
            cell.text = text
            if row_index == 0 or (text or "").strip() in ("合计", "备注"):
                for run in cell.paragraphs[0].runs:
                    run.bold = True


def write_document(path: Path, blocks, pictures=None) -> None:
    document = Document()
    document.core_properties.author = "设备可靠性组"
    document.core_properties.title = "现场记录复核报告"
    for kind, payload in blocks:
        if kind == "h1":
            document.add_heading(payload, level=1)
        elif kind == "h2":
            document.add_heading(payload, level=2)
        elif kind == "table":
            add_table(document, payload)
        elif kind == "picture":
            document.add_picture(str(pictures[payload]), width=Inches(2.0))
        elif kind == "caption":
            paragraph = document.add_paragraph()
            run = paragraph.add_run(payload)
            run.font.size = Pt(9)
            run.italic = True
        elif kind == "runs":
            paragraph = document.add_paragraph()
            for text, style in payload:
                run = paragraph.add_run(text)
                if style.get("bold"):
                    run.bold = True
                if style.get("italic"):
                    run.italic = True
                if style.get("size"):
                    run.font.size = Pt(style["size"])
        else:
            document.add_paragraph(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))


def shared_relationship_fact(path: Path) -> dict:
    """Read back what the package actually contains, so the fixture's claim is checkable."""
    with zipfile.ZipFile(path) as package:
        names = package.namelist()
        media = [name for name in names if name.startswith("word/media/")]
        document = package.read("word/document.xml").decode("utf-8")
        rels = package.read("word/_rels/document.xml.rels").decode("utf-8")
    return {
        "mediaParts": len(media),
        "drawings": document.count("<w:drawing>"),
        "embedIds": rels.count("relationships/image"),
    }


def main() -> int:
    picture(MEDIA / "a.png", "widened")
    picture(MEDIA / "b.png", "block")

    body_path = SEEDS / "body" / "report.docx"
    write_document(body_path, BODY)
    print("body  ", body_path, body_path.stat().st_size, "bytes")

    table_path = SEEDS / "table" / "report.docx"
    write_document(table_path, TABLE_BODY)
    print("table ", table_path, table_path.stat().st_size, "bytes")

    media_blocks = [
        ("h1", "现场影像记录"),
        ("p", "记录编号：IMG-2026-0114"),
        ("p", "以下三张图按现场顺序排列。"),
        ("picture", "a"),
        ("caption", "图 1 旧版示意"),
        ("picture", "b"),
        ("caption", "图 2 设备全景"),
        ("picture", "a"),
        ("caption", "图 3 复检同一部位"),
        ("p", "影像说明如上，归档时一并提交。"),
        ("code", "images = sorted(part.blob for part in package.iter_parts())"),
        ("runs", [("ARTIFACT-ID=ZX-4098 DO NOT EDIT", {"bold": True, "size": 9})]),
        ("p", "所有影像均来自本次检修窗口，未做裁剪或色彩调整。"),
    ]
    media_path = SEEDS / "media" / "report.docx"
    write_document(media_path, media_blocks, pictures={"a": MEDIA / "a.png", "b": MEDIA / "b.png"})
    print("media ", media_path, media_path.stat().st_size, "bytes", shared_relationship_fact(media_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
