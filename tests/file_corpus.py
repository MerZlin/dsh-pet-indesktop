# -*- coding: utf-8 -*-
"""K4D / F5：多格式真实语料的**唯一生成器**（测试与 `.scratch` 脚本共用）。

为什么单独一个模块：语料既要在测试里可重复生成（``tmp_path``），又要在
``.scratch/assistant-45-completion/k4d-corpus/`` 里留一份可人工检查的真实文件。
两份各自手写就会漂移——"测试里的 xlsx"和"验收用的 xlsx"必须是同一段代码产出的。

三条纪律：

1. **不依赖 Office/COM，不依赖第三方库**：DOCX/XLSX/XLSM/PPTX 都是 ``zipfile`` +
   真实 OOXML 部件手搭；PDF 用产品自己的 ``create_pdf`` 生成（读回也用同一套 QtPdf）。
2. **四类齐全**：``small`` / ``large`` / ``empty`` / ``corrupt``，每种格式按适用项给，
   不适用的类别不硬凑（例如 ``ini`` 没有"损坏"的确定语义就不给）。
3. **可复现**：生成结果只依赖本模块的常量（不含时间戳/随机数），manifest 里的
   sha256 因此可以直接对比两次生成。
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

SSML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PML = "http://schemas.openxmlformats.org/presentationml/2006/main"
DML = "http://schemas.openxmlformats.org/drawingml/2006/main"
WML = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

LARGE_TEXT_BYTES = 12 * 1024 * 1024 + 8192

#: 固定的 zip 时间戳：**同一份内容每次生成的字节必须完全相同**，否则 manifest 的
#: sha256 会随生成时刻漂移（DOS 时间戳是 2 秒粒度，跨秒生成就不一样了）。
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def _png_bytes() -> bytes:
    """用标准库现场生成一份**合法**的 4×3 PNG（真 IHDR/IDAT/IEND + CRC）。

    手搓的"PNG 签名 + 垃圾字节"不是能打开的图片，拿它当"媒体部件逐字节保留"的素材
    等于自欺：要证明的是二进制媒体部件原样保留，那素材本身必须是一份真图。
    """
    import struct
    import zlib

    width, height = 4, 3

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)   # 8bit truecolor
    raw = b"".join(b"\x00" + bytes([index * 40 % 256, 90, 160]) * width
                   for index in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


PNG_BYTES = _png_bytes()
ELF_BYTES = b"\x7fELF\x02\x01\x01" + b"\x03" * 96


# ---------------------------------------------------------------- 文本族

def _text_files() -> dict:
    return {
        "text/small.txt": "第一行：中文\nsecond line: ascii\n第三行\n".encode("utf-8"),
        "text/crlf.txt": b"windows line one\r\nwindows line two\r\n",
        "text/bom.txt": b"\xef\xbb\xbf" + "带 BOM 的正文\n".encode("utf-8"),
        "text/long-line.txt": ("起点" + "x" * 400_000 + "末尾标记\n").encode("utf-8"),
        "text/empty.txt": b"",
        "text/empty.md": b"",
        "code/demo.py": (
            "# -*- coding: utf-8 -*-\n"
            "def add(a, b):\n"
            "    return a + b\n\n"
            "if __name__ == '__main__':\n"
            "    print(add(1, 2))\n"
        ).encode("utf-8"),
        "md/notes.md": (
            "# 标题\n\n"
            "- 一条\n- 两条\n\n"
            "正文段落。\n"
        ).encode("utf-8"),
        "yaml/config.yaml": "name: k4d\nitems:\n  - a\n  - b\n".encode("utf-8"),
        "ini/app.ini": "[main]\nkey = 值\nport = 8080\n".encode("utf-8"),
        "jsonl/ok.jsonl": (
            '{"id": 1, "name": "甲"}\n{"id": 2, "name": "乙"}\n'.encode("utf-8")
        ),
        "xml/ok.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<catalog><item id="1">甲</item><item id="2">乙</item></catalog>\n'
        ).encode("utf-8"),
        "xml/xxe.xml": (
            '<?xml version="1.0"?>\n'
            '<!DOCTYPE root [<!ENTITY xxe SYSTEM "file:///c:/windows/win.ini">]>\n'
            '<root>&xxe;</root>\n'
        ).encode("utf-8"),
        "csv/small.csv": "名称,数量,单价\n苹果,3,1.5\n香蕉,5,0.8\n".encode("utf-8"),
        "csv/empty.csv": b"",
        "gb18030/legacy.csv": "编号,名称\r\n1,老系统导出\r\n2,中文列\r\n".encode("gb18030"),
        "utf16/bom.txt": b"\xff\xfe" + "UTF-16 正文（带 BOM）\n".encode("utf-16-le"),
    }


def _large_files() -> dict:
    line = "K4D-大文件行-{:06d} " + "abcdefghij" * 5 + "\n"
    chunk = "".join(line.format(index) for index in range(4000)).encode("utf-8")
    big = bytearray()
    while len(big) < LARGE_TEXT_BYTES:
        big.extend(chunk)
    csv_rows = bytearray(b"id,name,value\n")
    index = 0
    while len(csv_rows) < 2_200_000:                 # > 结构化解析上限 2M 字
        csv_rows.extend(f"{index},行{index},{index * 1.5}\n".encode("utf-8"))
        index += 1
    return {
        "text/large.log": bytes(big),
        "csv/large.csv": bytes(csv_rows),
    }


def _bad_encoding() -> dict:
    # 既不是 UTF-8 也不是 GB18030/BOM 的字节序列（0xff 0xfe 之后是乱序高位）
    return {
        "utf16/no_bom.txt": b"\x00\x01\x02\x03" + "无 BOM 的 16 位内容".encode("utf-16-le"),
        "text/bad-encoding.txt": b"\x80\x81\x82\xff\xfe\xfd" * 40,
        "csv/broken.csv": b"\xff\xfe\x00\x00broken,row\n" * 10,
        "jsonl/broken.jsonl": b'{"id": 1}\n{"id": 2,,}\n',
    }


# ---------------------------------------------------------------- DOCX

def _docx_bytes(*, paragraphs, image: bool = True, table: bool = False) -> bytes:
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'
        for text in paragraphs
    )
    if table:
        body += (
            '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>单元格甲</w:t></w:r></w:p></w:tc>'
            '<w:tc><w:p><w:r><w:t>单元格乙</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        )
    if image:
        body += (
            '<w:p><w:r><w:drawing><wp:inline xmlns:wp='
            '"http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
            '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:blipFill><a:blip r:embed="rId9" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>'
            '</pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline>'
            '</w:drawing></w:r></w:p>'
        )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{WML}"><w:body>{body}<w:sectPr/></w:body></w:document>'
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
            '</Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>'),
        "word/_rels/document.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/logo.png"/>'
            '</Relationships>'),
        "word/document.xml": document,
        "word/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{WML}"><w:style w:type="paragraph" w:styleId="Normal">'
            '<w:name w:val="Normal"/></w:style></w:styles>'),
        "word/header1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:hdr xmlns:w="{WML}"><w:p><w:r><w:t>页眉文字</w:t></w:r></w:p></w:hdr>'),
        "word/media/logo.png": PNG_BYTES,
    }
    return _zip(parts)


def _docx_files() -> dict:
    small = _docx_bytes(paragraphs=["第一段：季度报告", "第二段：需要修改的句子", "第三段"], table=True)
    large = _docx_bytes(paragraphs=[f"第 {index} 段：" + "报表正文" * 40 for index in range(1200)])
    return {
        "docx/small.docx": small,
        "docx/large.docx": large,
        "docx/empty.docx": b"",
        "docx/corrupt.docx": small[: len(small) // 2],
    }


# ---------------------------------------------------------------- XLSX / XLSM

def _xlsx_parts(*, sheet_rows: str = "", macro: bool = False,
                protection: str = "") -> dict:
    workbook_type = (
        "application/vnd.ms-excel.sheet.macroEnabled.main+xml" if macro
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml")
    macro_override = (
        '<Override PartName="/xl/vbaProject.bin" '
        'ContentType="application/vnd.ms-office.vbaProject"/>' if macro else '')
    return {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{workbook_type}"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            + macro_override + '</Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{SSML}" xmlns:r="{REL}"><sheets>'
            '<sheet name="数据" sheetId="1" r:id="rId1"/>'
            '</sheets>' + protection + '</workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'),
        "xl/worksheets/sheet1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<worksheet xmlns="{SSML}"><sheetData>{sheet_rows}</sheetData></worksheet>'),
        "xl/sharedStrings.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<sst xmlns="{SSML}" count="2" uniqueCount="2">'
            '<si><t>标题</t></si><si><t>说明</t></si></sst>'),
        # 样式表要**自洽**：单元格写了 s="1"，cellXfs 就必须真有第 2 项（下标从 0 起）。
        # 只写 fonts/fills 不给 cellXfs 的包在 Excel 里会被判为需要修复。
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<styleSheet xmlns="{SSML}">'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
            '<alignment horizontal="right"/></xf>'
            '</cellXfs>'
            '</styleSheet>'),
        "xl/media/logo.png": PNG_BYTES,
        # 宏部件是**不透明字节**：真的 vbaProject.bin 是 OLE 复合文档，标准库造不出
        # 可运行的宏。这里证明的只是"改写时这个部件逐字节保留"，不是"宏能运行"。
        **({"xl/vbaProject.bin": b"K4D-OPAQUE-VBA-PART"} if macro else {}),
    }


def _zip(parts: dict) -> bytes:
    """固定时间戳的 zip：同一份内容每次生成的字节相同（manifest 可复现的前提）。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in parts.items():
            info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, payload)
    return buffer.getvalue()


def _xlsx_files() -> dict:
    small_rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2"><v>10</v></c><c r="B2" s="1"><v>2.5</v></c>'
        '<c r="C2"><f>SUM(A2:B2)</f><v>12.5</v></c></row>'
        '<row r="3"><c r="A3" t="b"><v>1</v></c></row>'
    )
    large_rows = "".join(
        f'<row r="{index}"><c r="A{index}"><v>{index}</v></c>'
        f'<c r="B{index}"><f>A{index}*2</f><v>{index * 2}</v></c></row>'
        for index in range(1, 801)
    )
    small = _zip(_xlsx_parts(sheet_rows=small_rows))
    return {
        "xlsx/small.xlsx": small,
        "xlsx/large.xlsx": _zip(_xlsx_parts(sheet_rows=large_rows)),
        "xlsx/empty.xlsx": b"",
        "xlsx/corrupt.xlsx": small[: len(small) // 2],
        "xlsx/macro.xlsm": _zip(_xlsx_parts(sheet_rows=small_rows, macro=True)),
        "xlsx/protected.xlsx": _zip(_xlsx_parts(
            sheet_rows=small_rows, protection="<workbookProtection/>")),
    }


# ---------------------------------------------------------------- PPTX

def _pptx_parts(slides) -> dict:
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            + "".join(
                f'<Override PartName="/ppt/slides/slide{index}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
                for index in range(1, len(slides) + 1))
            + "".join(
                f'<Override PartName="/ppt/notesSlides/notesSlide{index}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"/>'
                for index in range(1, len(slides) + 1))
            + '</Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            '</Relationships>'),
        "ppt/presentation.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<p:presentation xmlns:p="{PML}" xmlns:r="{REL}"><p:sldIdLst>'
            + "".join(
                f'<p:sldId id="{255 + index}" r:id="rId{index + 1}"/>'
                for index in range(1, len(slides) + 1))
            + '</p:sldIdLst></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            + "".join(
                f'<Relationship Id="rId{index + 1}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                f'Target="slides/slide{index}.xml"/>'
                for index in range(1, len(slides) + 1))
            + '</Relationships>'),
        "ppt/media/logo.png": PNG_BYTES,
    }
    for index, (title, notes) in enumerate(slides, start=1):
        parts[f"ppt/slides/slide{index}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<p:sld xmlns:p="{PML}" xmlns:a="{DML}"><p:cSld><p:spTree>'
            '<p:sp><p:txBody><a:p>'
            f'<a:r><a:rPr lang="zh-CN"/><a:t>{title}</a:t></a:r>'
            '</a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
        # 真实包用「slide → notesSlide」的关系指向备注；没有这条关系，读者找不到备注
        parts[f"ppt/slides/_rels/slide{index}.xml.rels"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            f'<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" '
            f'Target="../notesSlides/notesSlide{index}.xml"/>'
            '</Relationships>')
        parts[f"ppt/notesSlides/notesSlide{index}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<p:notes xmlns:p="{PML}" xmlns:a="{DML}"><p:cSld><p:spTree>'
            '<p:sp><p:txBody><a:p>'
            f'<a:r><a:t>{notes}</a:t></a:r>'
            '</a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>')
    return parts


def _pptx_files() -> dict:
    small = _zip(_pptx_parts([
        ("第一页标题", "第一页备注"),
        ("第二页：需要改的文字", "第二页备注"),
    ]))
    large = _zip(_pptx_parts([
        (f"第 {index} 页标题", f"第 {index} 页备注") for index in range(1, 202)
    ]))
    return {
        "pptx/small.pptx": small,
        "pptx/large.pptx": large,
        "pptx/empty.pptx": b"",
        "pptx/corrupt.pptx": small[: len(small) // 2],
    }


# ---------------------------------------------------------------- PDF

def _pdf_files() -> dict:
    from pet.chat import pdf_document as pdf

    small = pdf.create_pdf("K4D corpus small pdf\nsecond line", title="k4d")
    pages = ["\f".join([f"page {index} body line one" for index in range(1, 4)])]
    large = pdf.create_pdf("\f".join(
        "\n".join(f"page {index} line {line}" for line in range(1, 40))
        for index in range(1, 21)))
    assert pages
    return {
        "pdf/small.pdf": small,
        "pdf/large.pdf": large,
        "pdf/empty.pdf": b"",
        "pdf/corrupt.pdf": small[: len(small) // 2],
    }


# ---------------------------------------------------------------- 汇总

def _deep_relative() -> str:
    segments = [f"第{index}层目录" + "工" * 6 for index in range(6)]
    return "/".join([*segments, "报表数据说明文档.txt"])


def build_corpus(root) -> list:
    """在 ``root`` 下生成全部语料，返回 manifest 条目列表（不含时间戳，可复现）。"""
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    groups = {
        "small": _text_files(),
        "large": _large_files(),
        "corrupt": _bad_encoding(),
    }
    blobs: dict = {}
    for files in groups.values():
        blobs.update(files)
    for builder in (_docx_files(), _xlsx_files(), _pptx_files(), _pdf_files()):
        blobs.update(builder)
    blobs["binary/png-as-text.txt"] = PNG_BYTES
    blobs["binary/elf-as-text.txt"] = ELF_BYTES

    entries = []
    for relative, payload in blobs.items():
        path = base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        entries.append(_entry(path, base, relative, payload))
    deep = base / _deep_relative()
    deep.parent.mkdir(parents=True, exist_ok=True)
    deep.write_text("长路径语料\n", encoding="utf-8")
    entries.append(_entry(deep, base, _deep_relative(), "长路径语料\n".encode("utf-8")))
    return sorted(entries, key=lambda item: item["path"])


def _entry(path: Path, base: Path, relative: str, payload: bytes) -> dict:
    name = Path(relative).name
    suffix = Path(relative).suffix.lower()
    if suffix in {".docx"}:
        fmt = "docx"
    elif suffix in {".xlsx", ".xlsm"}:
        fmt = "xlsx"
    elif suffix in {".pptx"}:
        fmt = "pptx"
    elif suffix == ".pdf":
        fmt = "pdf"
    elif suffix in {".txt", ".md", ".log", ".csv", ".jsonl", ".xml", ".yaml", ".ini"}:
        fmt = "text"
    elif suffix == ".py":
        fmt = "code"
    else:
        fmt = "other"
    if len(payload) == 0:
        category = "empty"
    elif len(payload) > 2 * 1024 * 1024 or "/large" in relative or "large." in name:
        category = "large"
    elif "corrupt" in name or "broken" in name or "no_bom" in name or "bad-encoding" in name \
            or "xxe" in name or "as-text" in name or "protected" in name:
        category = "corrupt"
    else:
        category = "small"
    return {
        "path": relative.replace("\\", "/"),
        "format": fmt,
        "category": category,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def write_manifest(root, entries) -> Path:
    """把 manifest 写成语料目录旁边的 JSON（脚本与报告都引用它）。"""
    target = Path(root).parent / "k4d-corpus-manifest.json"
    payload = {"entries": list(entries)}
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
