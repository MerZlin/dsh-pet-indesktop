# -*- coding: utf-8 -*-
"""K4C / F2a：XLSX / XLSM / PPTX 的读取与定点编辑（标准库 OOXML）。

本批的五条硬要求：

1. **能读**：列出 sheet / 幻灯片，按 sheet + 有界单元格范围读值与公式，读幻灯片正文
   与备注。共享字符串与内联字符串都要能读。
2. **能改且只改目标**：改一个单元格（文本/数字/公式）、改一页幻灯片里唯一命中的文字，
   其它单元格、公式、样式、共享字符串、图片、关系与**所有未触及的部件**逐字节不变。
3. **宏不被破坏**：.xlsm 只有确认 `vbaProject.bin` 与 content-type / 关系原样保留时
   才可以保存，否则明确拒绝。
4. **不安全的包明确拒绝**：加密（OLE）、数字签名、受保护包、损坏 ZIP 一律拒绝，
   而且**一个字节都不动原件**。
5. **走既有写链**：编辑是 `ToolSpec`（`fs_office_edit`），落盘走工作区围栏 + 原子写 +
   备份 + `fs_undo`；定时任务那条装配面里不出现。

夹具是测试里手搭的**真实包**（zipfile + 真实 OOXML 部件），不依赖 Office、不装依赖。
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import ooxml_edit as ox
from pet.chat.agent_tools import ToolRegistry

CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SSML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PML = "http://schemas.openxmlformats.org/presentationml/2006/main"
DML = "http://schemas.openxmlformats.org/drawingml/2006/main"

SHEET_ONE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<worksheet xmlns="{SSML}"><dimension ref="A1:C3"/><sheetData>'
    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
    '<row r="2"><c r="A2"><v>1</v></c><c r="B2" s="1"><v>2.5</v></c>'
    '<c r="C2"><f>SUM(A2:B2)</f><v>3.5</v></c></row>'
    '<row r="3"><c r="A3" t="b"><v>1</v></c></row>'
    '</sheetData></worksheet>'
)
SHEET_TWO = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<worksheet xmlns="{SSML}"><sheetData>'
    '<row r="1"><c r="A1" t="inlineStr"><is><t>内联字符串</t></is></c></row>'
    '</sheetData></worksheet>'
)


# ---------------------------------------------------------------- 夹具

def _zip_bytes(parts: dict, order=None) -> bytes:
    """按给定顺序写成 zip；每个条目都是真实部件字节。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in (order or list(parts)):
            archive.writestr(name, parts[name])
    return buffer.getvalue()


def _content_types(macro: bool = False, signed: bool = False, presentation: bool = False) -> str:
    signed_override = (
        '<Override PartName="/_xmlsignatures/sig1.xml" '
        'ContentType="application/vnd.openxmlformats-package.digital-signature-xmlsignature+xml"/>'
        if signed else '')
    head = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Types xmlns="{CT}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject"/>'
        '<Default Extension="png" ContentType="image/png"/>'
    )
    if presentation:
        return head + (
            '<Override PartName="/ppt/presentation.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slides/slide1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            '<Override PartName="/ppt/slides/slide2.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            + signed_override + '</Types>')
    workbook_type = ("application/vnd.ms-excel.sheet.macroEnabled.main+xml" if macro
                     else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml")
    macro_override = (
        '<Override PartName="/xl/vbaProject.bin" '
        'ContentType="application/vnd.ms-office.vbaProject"/>' if macro else '')
    return head + (
        f'<Override PartName="/xl/workbook.xml" ContentType="{workbook_type}"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + macro_override + signed_override + '</Types>')


def _xlsx_parts(*, protection: str = '', macro: bool = False, signed: bool = False,
                sheet_one: str | None = None, extra: dict | None = None) -> dict:
    parts = {
        "[Content_Types].xml": _content_types(macro=macro, signed=signed),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<workbook xmlns="{SSML}" xmlns:r="{REL}">'
            '<sheets>'
            '<sheet name="数据" sheetId="1" r:id="rId1"/>'
            '<sheet name="备注" sheetId="2" state="hidden" r:id="rId2"/>'
            '</sheets>'
            + protection +
            '</workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
            '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'
        ),
        "xl/worksheets/sheet1.xml": SHEET_ONE if sheet_one is None else sheet_one,
        "xl/worksheets/sheet2.xml": SHEET_TWO,
        "xl/worksheets/_rels/sheet1.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>'
            '</Relationships>'
        ),
        "xl/sharedStrings.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<sst xmlns="{SSML}" count="3" uniqueCount="2">'
            '<si><t>名称</t></si><si><t>金额</t></si></sst>'
        ),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<styleSheet xmlns="{SSML}"><cellXfs count="2">'
            '<xf numFmtId="0"/><xf numFmtId="4" applyNumberFormat="1"/></cellXfs></styleSheet>'
        ),
        "xl/drawings/drawing1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"/>'
        ),
        "xl/media/image1.png": b"\x89PNG\r\n\x1a\nFAKE-IMAGE-BYTES",
        "docProps/app.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"/>'
        ),
    }
    if macro:
        parts["xl/vbaProject.bin"] = b"FAKE-VBA-PROJECT-BINARY-0123456789"
    if signed:
        parts["_xmlsignatures/sig1.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?><Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/>')
        parts["_xmlsignatures/_rels/origin.sigs.rels"] = (
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="' + REL + '"/>')
    parts.update(extra or {})
    return parts


def make_xlsx(path: Path, **kwargs) -> Path:
    path.write_bytes(_zip_bytes(_xlsx_parts(**kwargs)))
    return path


def _slide(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<p:sld xmlns:p="{PML}" xmlns:a="{DML}">'
        f'<p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>'
    )


def _shape(text: str, shape_id: int = 2) -> str:
    return (
        '<p:sp><p:nvSpPr><p:cNvPr id="' + str(shape_id) + '" name="T"/></p:nvSpPr><p:txBody>'
        f'<a:p><a:r><a:rPr lang="zh-CN"/><a:t>{text}</a:t></a:r></a:p>'
        '</p:txBody></p:sp>'
    )


def _pptx_parts(*, signed: bool = False, extra: dict | None = None) -> dict:
    parts = {
        "[Content_Types].xml": _content_types(presentation=True, signed=signed),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            '</Relationships>'
        ),
        "ppt/presentation.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<p:presentation xmlns:p="{PML}" xmlns:r="{REL}"><p:sldIdLst>'
            '<p:sldId id="256" r:id="rId10"/><p:sldId id="257" r:id="rId11"/>'
            '</p:sldIdLst></p:presentation>'
        ),
        "ppt/_rels/presentation.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId10" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
            '<Relationship Id="rId11" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
            '</Relationships>'
        ),
        "ppt/slides/slide1.xml": _slide(_shape("封面标题")),
        "ppt/slides/slide2.xml": _slide(_shape("第二页正文")),
        "ppt/slides/_rels/slide1.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>'
            '</Relationships>'
        ),
        "ppt/notesSlides/notesSlide1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<p:notes xmlns:p="{PML}" xmlns:a="{DML}"><p:cSld><p:spTree>'
            + _shape("讲者备注第一条")
            + '</p:spTree></p:cSld></p:notes>'
        ),
        "ppt/slideMasters/slideMaster1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<p:sldMaster xmlns:p="{PML}" xmlns:a="{DML}"><p:cSld><p:spTree/>'
            '</p:cSld></p:sldMaster>'
        ),
        "ppt/media/image1.png": b"\x89PNG\r\n\x1a\nSLIDE-IMAGE",
        "docProps/core.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"/>'
        ),
    }
    if signed:
        parts["_xmlsignatures/sig1.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?><Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/>')
    parts.update(extra or {})
    return parts


def make_pptx(path: Path, **kwargs) -> Path:
    path.write_bytes(_zip_bytes(_pptx_parts(**kwargs)))
    return path


def parts_of(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    return root


def _office_registry(workspace) -> ToolRegistry:
    return ToolRegistry(ox.office_tools(workspace))


# ---------------------------------------------------------------- XLSX 读取

def test_list_sheets_keeps_workbook_order_and_hidden_flag():
    data = _zip_bytes(_xlsx_parts())
    sheets = ox.list_sheets(data)
    assert [item["name"] for item in sheets] == ["数据", "备注"]
    assert sheets[0]["part"] == "xl/worksheets/sheet1.xml"
    assert sheets[1]["hidden"] is True
    assert sheets[0]["hidden"] is False


def test_read_sheet_resolves_shared_strings_numbers_and_formulas():
    data = _zip_bytes(_xlsx_parts())
    view = ox.read_sheet(data)
    assert view.name == "数据"
    cells = {(cell.ref): cell for cell in view.cells}
    assert cells["A1"].kind == "text" and cells["A1"].text == "名称"
    assert cells["B1"].text == "金额"
    assert cells["A2"].kind == "number" and cells["A2"].text == "1"
    assert cells["B2"].kind == "number" and cells["B2"].text == "2.5"
    assert cells["C2"].kind == "formula" and cells["C2"].text == "SUM(A2:B2)"
    assert cells["A3"].kind == "bool"
    assert view.formula_count == 1


def test_read_sheet_reads_inline_strings():
    data = _zip_bytes(_xlsx_parts())
    view = ox.read_sheet(data, sheet="备注")
    assert [(cell.ref, cell.kind, cell.text) for cell in view.cells] == [
        ("A1", "text", "内联字符串")]


def test_read_sheet_range_is_bounded():
    data = _zip_bytes(_xlsx_parts())
    view = ox.read_sheet(data, cell_range="A1:B2")
    assert [cell.ref for cell in view.cells] == ["A1", "B1", "A2", "B2"]


def test_read_sheet_unknown_name_is_refused():
    data = _zip_bytes(_xlsx_parts())
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.read_sheet(data, sheet="不存在")
    assert excinfo.value.code == "xlsx_bad_sheet"


@pytest.mark.parametrize("cell_range", ["A1:", "1A:2B", "A1:B", ""])
def test_bad_range_is_refused(cell_range):
    data = _zip_bytes(_xlsx_parts())
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.read_sheet(data, cell_range=cell_range)
    assert excinfo.value.code == "xlsx_bad_range"


# ---------------------------------------------------------------- XLSX 编辑

def _only_part_changed(before: bytes, after: bytes, changed: str) -> None:
    old = parts_of(before)
    new = parts_of(after)
    assert list(old) == list(new), "条目名与顺序都要原样保留"
    for name in old:
        if name == changed:
            continue
        assert old[name] == new[name], f"未触及的部件被改动了：{name}"


def test_edit_cell_text_leaves_every_other_part_byte_identical():
    before = _zip_bytes(_xlsx_parts())
    result = ox.edit_cell(before, sheet="数据", cell="B3", value="新增文本")
    _only_part_changed(before, result.data, "xl/worksheets/sheet1.xml")
    assert result.part == "xl/worksheets/sheet1.xml"
    reread = ox.read_sheet(result.data)
    cells = {cell.ref: cell for cell in reread.cells}
    assert cells["B3"].kind == "text"
    assert cells["B3"].text == "新增文本"
    assert cells["C2"].text == "SUM(A2:B2)", "别的公式不受影响"
    assert cells["B2"].text == "2.5"


def test_edit_existing_cell_keeps_its_style_attribute():
    before = _zip_bytes(_xlsx_parts())
    result = ox.edit_cell(before, sheet="数据", cell="B2", value="7.25")
    part = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert 'r="B2" s="1"' in part
    cells = {cell.ref: cell for cell in ox.read_sheet(result.data).cells}
    assert cells["B2"].kind == "number" and cells["B2"].text == "7.25"


def test_edit_cell_number_is_written_without_text_type():
    before = _zip_bytes(_xlsx_parts())
    result = ox.edit_cell(before, sheet="数据", cell="A2", value=42)
    part = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert 'r="A2"><v>42</v></c>' in part
    cells = {cell.ref: cell for cell in ox.read_sheet(result.data).cells}
    assert cells["A2"].text == "42" and cells["A2"].kind == "number"


def test_edit_cell_formula_replaces_cached_value():
    before = _zip_bytes(_xlsx_parts())
    result = ox.edit_cell(before, sheet="数据", cell="C2", value="=AVERAGE(A2:B2)")
    part = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert "<f>AVERAGE(A2:B2)</f>" in part
    assert "<f>AVERAGE(A2:B2)</f><v>" not in part, "旧缓存值必须去掉，否则显示的是旧数"
    cells = {cell.ref: cell for cell in ox.read_sheet(result.data).cells}
    assert cells["C2"].kind == "formula"
    assert cells["C2"].text == "AVERAGE(A2:B2)"


def test_edit_cell_creates_a_new_row_at_the_end():
    before = _zip_bytes(_xlsx_parts())
    result = ox.edit_cell(before, sheet="数据", cell="A9", value="末行")
    cells = {cell.ref: cell for cell in ox.read_sheet(result.data).cells}
    assert cells["A9"].text == "末行"
    assert cells["A1"].text == "名称"
    part = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert part.index('<row r="3"') < part.index('<row r="9"'), "行要按 r 递增写"


def test_edit_cell_inserts_between_existing_cells_in_column_order():
    before = _zip_bytes(_xlsx_parts())
    result = ox.edit_cell(before, sheet="数据", cell="B3", value="插在A3后")
    part = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert part.index('r="A3"') < part.index('r="B3"')


def test_edit_cell_escapes_xml_and_preserves_spaces():
    before = _zip_bytes(_xlsx_parts())
    text = " 含 & <标签> 与 \"引号\" "
    result = ox.edit_cell(before, sheet="数据", cell="D4", value=text)
    cells = {cell.ref: cell for cell in ox.read_sheet(result.data).cells}
    assert cells["D4"].text == text
    part = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert "&amp;" in part and "&lt;" in part
    assert 'xml:space="preserve"' in part


def test_edit_cell_bad_reference_is_refused():
    before = _zip_bytes(_xlsx_parts())
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(before, sheet="数据", cell="2B", value="x")
    assert excinfo.value.code == "xlsx_bad_cell"


def test_edit_cell_unknown_sheet_is_refused():
    before = _zip_bytes(_xlsx_parts())
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(before, sheet="没有这个", cell="A1", value="x")
    assert excinfo.value.code == "xlsx_bad_sheet"


# ---------------------------------------------------------------- 宏 / 加密 / 签名 / 保护

def test_xlsm_edit_keeps_the_vba_project_and_content_types(tmp_path):
    path = make_xlsx(tmp_path / "宏.xlsm", macro=True)
    data = path.read_bytes()
    assert "xl/vbaProject.bin" in parts_of(data)
    result = ox.edit_cell(data, sheet="数据", cell="A1", value="改过的名称")
    after = parts_of(result.data)
    assert after["xl/vbaProject.bin"] == parts_of(data)["xl/vbaProject.bin"]
    assert after["[Content_Types].xml"] == parts_of(data)["[Content_Types].xml"]
    assert "macroEnabled" in after["[Content_Types].xml"].decode("utf-8")
    assert [cell.ref for cell in ox.read_sheet(result.data).cells][:2] == ["A1", "B1"]


def test_xlsm_without_a_vba_part_in_content_types_is_refused():
    """宏包但 content-type 没说宏：包本身不一致，改了等于把宏弄丢，明确拒绝。"""
    parts = _xlsx_parts(macro=True)
    parts["[Content_Types].xml"] = _content_types(macro=False)
    data = _zip_bytes(parts)
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(data, sheet="数据", cell="A1", value="x")
    assert excinfo.value.code == "xlsx_macro_inconsistent"


def test_encrypted_office_document_is_refused():
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.list_sheets(ole)
    assert excinfo.value.code == "xlsx_encrypted"


def test_signed_package_is_refused_for_editing():
    data = _zip_bytes(_xlsx_parts(signed=True))
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(data, sheet="数据", cell="A1", value="x")
    assert excinfo.value.code == "xlsx_signed"


def test_digitally_signed_package_can_still_be_read():
    data = _zip_bytes(_xlsx_parts(signed=True))
    assert [item["name"] for item in ox.list_sheets(data)] == ["数据", "备注"]


def test_protected_workbook_is_refused():
    parts = _xlsx_parts(protection='<workbookProtection lockStructure="1"/>')
    data = _zip_bytes(parts)
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(data, sheet="数据", cell="A1", value="x")
    assert excinfo.value.code == "xlsx_protected"


def test_corrupt_zip_is_refused():
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.read_sheet(b"PK\x03\x04 definitely not a zip")
    assert excinfo.value.code == "xlsx_not_zip"


# ---------------------------------------------------------------- 工具面：写链

def test_fs_office_edit_writes_through_the_workspace_chain_and_can_be_undone(workspace):
    from pet.chat import agent_write as aw

    target = make_xlsx(workspace / "报表.xlsx")
    original = target.read_bytes()
    registry = _office_registry(workspace)
    outcome = registry.run("fs_office_edit", {
        "path": "报表.xlsx", "sheet": "数据", "cell": "B2", "value": "9.5"})
    assert outcome.ok, outcome.text
    assert "B2" in outcome.text
    changed = target.read_bytes()
    assert changed != original
    cells = {cell.ref: cell for cell in ox.read_sheet(changed).cells}
    assert cells["B2"].text == "9.5"

    undo = aw.fs_undo({"path": "报表.xlsx"}, workspace)
    assert undo.ok, undo.text
    assert target.read_bytes() == original, "撤销要回到编辑前的字节"


def test_fs_office_edit_refuses_a_path_outside_the_workspace(workspace, tmp_path):
    outside = make_xlsx(tmp_path / "外部.xlsx")
    original = outside.read_bytes()
    registry = _office_registry(workspace)
    outcome = registry.run("fs_office_edit", {
        "path": str(outside), "sheet": "数据", "cell": "A1", "value": "x"})
    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert outside.read_bytes() == original, "被拒绝的写入不许动原件"


def test_fs_office_edit_leaves_the_file_untouched_when_refused(workspace):
    target = workspace / "损坏.xlsx"
    target.write_bytes(b"not a zip at all")
    original = target.read_bytes()
    registry = _office_registry(workspace)
    outcome = registry.run("fs_office_edit", {
        "path": "损坏.xlsx", "sheet": "数据", "cell": "A1", "value": "x"})
    assert outcome.ok is False
    assert outcome.code == "xlsx_not_zip"
    assert target.read_bytes() == original
    backup_root = workspace / ".feiyu-backup"
    backups = list(backup_root.glob("**/*.bak")) if backup_root.exists() else []
    assert backups == [], "被拒绝的编辑不许留下备份（那说明它已经进过写链）"


# ---------------------------------------------------------------- PPTX

def test_list_slides_follows_presentation_order():
    data = _zip_bytes(_pptx_parts())
    slides = ox.list_slides(data)
    assert [item["part"] for item in slides] == [
        "ppt/slides/slide2.xml", "ppt/slides/slide1.xml"]
    assert slides[1]["notes_part"] == "ppt/notesSlides/notesSlide1.xml"
    assert slides[0]["notes_part"] is None


def test_read_slide_returns_body_text_and_notes():
    data = _zip_bytes(_pptx_parts())
    first = ox.read_slide(data, 1)
    assert first.text.strip() == "第二页正文"
    second = ox.read_slide(data, 2)
    assert second.text.strip() == "封面标题"
    assert second.notes.strip() == "讲者备注第一条"


def test_read_slide_can_skip_notes():
    data = _zip_bytes(_pptx_parts())
    view = ox.read_slide(data, 2, include_notes=False)
    assert view.notes == ""


def test_read_slide_out_of_range_is_refused():
    data = _zip_bytes(_pptx_parts())
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.read_slide(data, 9)
    assert excinfo.value.code == "pptx_bad_slide"


def test_edit_slide_text_changes_only_that_slide():
    before = _zip_bytes(_pptx_parts())
    result = ox.edit_slide_text(before, slide=1, old_text="第二页正文", new_text="第二页改过")
    _only_part_changed(before, result.data, "ppt/slides/slide2.xml")
    assert ox.read_slide(result.data, 1).text.strip() == "第二页改过"
    assert ox.read_slide(result.data, 2).text.strip() == "封面标题"


def test_edit_slide_keeps_the_notes_and_media():
    before = _zip_bytes(_pptx_parts())
    result = ox.edit_slide_text(before, slide=2, old_text="封面标题", new_text="新封面标题")
    after = parts_of(result.data)
    assert after["ppt/media/image1.png"] == parts_of(before)["ppt/media/image1.png"]
    assert after["ppt/notesSlides/notesSlide1.xml"] == \
        parts_of(before)["ppt/notesSlides/notesSlide1.xml"]
    assert ox.read_slide(result.data, 2).notes.strip() == "讲者备注第一条"


def test_edit_slide_ambiguous_match_is_refused():
    body = _shape("重复文字", 2) + _shape("重复文字", 3)
    parts = _pptx_parts()
    parts["ppt/slides/slide2.xml"] = _slide(body)
    data = _zip_bytes(parts)
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_slide_text(data, slide=1, old_text="重复文字", new_text="新的")
    assert excinfo.value.code == "pptx_ambiguous_edit"


def test_edit_slide_missing_text_is_refused():
    data = _zip_bytes(_pptx_parts())
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_slide_text(data, slide=1, old_text="不存在的文字", new_text="新的")
    assert excinfo.value.code == "pptx_no_match"


def test_signed_pptx_is_refused_for_editing_but_readable():
    data = _zip_bytes(_pptx_parts(signed=True))
    assert len(ox.list_slides(data)) == 2
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_slide_text(data, slide=1, old_text="第二页正文", new_text="x")
    assert excinfo.value.code == "pptx_signed"


def test_fs_office_edit_edits_a_slide_through_the_tool(workspace):
    target = make_pptx(workspace / "讲稿.pptx")
    registry = _office_registry(workspace)
    outcome = registry.run("fs_office_edit", {
        "path": "讲稿.pptx", "slide": 2, "old_text": "封面标题", "new_text": "开场白"})
    assert outcome.ok, outcome.text
    assert ox.read_slide(target.read_bytes(), 2).text.strip() == "开场白"


# ---------------------------------------------------------------- 接线：读工具 / 播报 / 审计 / K1

def _minimal_docx(path: Path, paragraphs) -> Path:
    """一份最小可改的 .docx（复用既有 docx_edit 的字节级路径，不新建夹具框架）。"""
    from xml.sax.saxutils import escape

    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{escape(item)}</w:t></w:r></w:p>'
        for item in paragraphs
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{body}<w:sectPr/></w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml",
                         '<?xml version="1.0" encoding="UTF-8"?>'
                         f'<Types xmlns="{CT}">'
                         '<Override PartName="/word/document.xml" ContentType="application/'
                         'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                         "</Types>")
        archive.writestr("word/document.xml", document)
    return path


def test_fs_document_lists_and_reads_spreadsheet_sheets(workspace):
    from pet.chat import fs_structured as fsx

    make_xlsx(workspace / "报表.xlsx")
    registry = ToolRegistry(fsx.document_tools((workspace,)))
    listing = registry.run("fs_document", {"path": "报表.xlsx"})
    assert listing.ok, listing.text
    assert "2 个工作表" in listing.text
    assert "数据" in listing.text and "备注" in listing.text and "隐藏" in listing.text

    cells = registry.run("fs_document", {"path": "报表.xlsx", "sheet": "数据", "range": "A1:C2"})
    assert cells.ok, cells.text
    assert "A1 = 名称" in cells.text
    assert "C2 = SUM(A2:B2)（公式）" in cells.text


def test_fs_document_lists_and_reads_slides(workspace):
    from pet.chat import fs_structured as fsx

    make_pptx(workspace / "讲稿.pptx")
    registry = ToolRegistry(fsx.document_tools((workspace,)))
    listing = registry.run("fs_document", {"path": "讲稿.pptx"})
    assert listing.ok, listing.text
    assert "2 页" in listing.text
    assert "第二页正文" in listing.text

    slide = registry.run("fs_document", {"path": "讲稿.pptx", "slide": 2})
    assert slide.ok, slide.text
    assert "封面标题" in slide.text
    assert "讲者备注第一条" in slide.text


def test_fs_edit_points_spreadsheets_at_the_office_tool(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = make_xlsx(root / "报表.xlsx")
    original = target.read_bytes()
    with pytest.raises(at.ToolError) as excinfo:
        aw.fs_edit({"path": "报表.xlsx", "old_text": "名称", "new_text": "名字"}, root)
    assert getattr(excinfo.value, "code", "") == "office_use_office_edit"
    assert target.read_bytes() == original


def test_fs_office_edit_handles_word_through_docx_edit(workspace):
    target = _minimal_docx(workspace / "说明.docx", ["第一段", "第二段"])
    registry = _office_registry(workspace)
    outcome = registry.run("fs_office_edit", {
        "path": "说明.docx", "old_text": "第二段", "new_text": "改过的第二段"})
    assert outcome.ok, outcome.text
    from pet.chat.attachments import extract_docx_text

    text, _truncated = extract_docx_text(target, 10_000)
    assert "改过的第二段" in text and "第一段" in text


def test_audit_records_locators_not_cell_content(workspace):
    args = {"path": "报表.xlsx", "sheet": "数据", "cell": "B2",
            "value": "一段不该进审计的内容"}
    summary = at.audit_args_for("fs_office_edit", args)
    assert summary["cell"] == "B2" and summary["sheet"] == "数据"
    assert summary["value_chars"] == len("一段不该进审计的内容")
    assert "一段不该进审计的内容" not in json.dumps(summary, ensure_ascii=False)

    created = at.audit_args_for("fs_pdf_create", {"path": "r.pdf", "text": "机密正文"})
    assert created["text_chars"] == 4
    assert "机密正文" not in json.dumps(created, ensure_ascii=False)


def test_progress_and_work_record_cover_the_office_tools(workspace):
    from pet.assistant import work_record
    from pet.chat import agent_progress

    assert agent_progress.spec_for("fs_office_edit").kind == agent_progress.KIND_EDIT
    assert agent_progress.target_of("fs_office_edit", {"path": "目录/报表.xlsx"}) == "报表.xlsx"
    assert "fs_office_edit" in agent_progress.SOBER_TOOLS, "改文档要先说事实，不耍梗"
    assert "fs_pdf_create" in agent_progress.SOBER_TOOLS
    assert agent_progress.reason_text("xlsx_signed") == "Excel 文档带数字签名"
    assert agent_progress.reason_text("pdf_edit_unsupported") == "PDF 不支持原地编辑"

    assert {"fs_office_edit", "fs_pdf_create", "fs_document"} <= work_record.RECORDED_TOOLS
    outcome = at.ToolOutcome(
        f"已修改表格单元格：{workspace / '报表.xlsx'}（工作表「数据」· B2）\n"
        "改前：2.5\n改后：9.5\n只改了这一个部件：xl/worksheets/sheet1.xml", True)
    entry = work_record._entry_for(
        "fs_office_edit", {"path": str(workspace / "报表.xlsx"), "cell": "B2"},
        outcome, write_root=workspace, fs_roots=())
    assert entry["tool"] == "fs_office_edit"
    assert entry["path"] == "报表.xlsx", "记录里是工作区相对路径，不是绝对路径"
    assert "改后：9.5" in entry["result"]
    assert str(workspace) not in entry["result"], "绝对路径不进工作记录"


# ---------------------------------------------------------------- 返工轮（K4C-FIX）反例

PREFIXED_SHEET = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<x:worksheet xmlns:x="{SSML}"><x:dimension ref="A1:B2"/><x:sheetData>'
    '<x:row r="1"><x:c r="A1" t="inlineStr"><x:is><x:t>名称</x:t></x:is></x:c>'
    '<x:c r="B1"><x:v>1</x:v></x:c></x:row>'
    '<x:row r="2"><x:c r="A2"><x:v>2</x:v></x:c></x:row>'
    '</x:sheetData></x:worksheet>'
)
SHARED_FORMULA_SHEET = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<worksheet xmlns="{SSML}"><sheetData>'
    # C2 是共享公式的主格，C3/C4 是成员（只有 si，没有公式文本）
    '<row r="2"><c r="A2"><v>2</v></c><c r="C2"><f t="shared" ref="C2:C4" si="0">A2*2</f></c></row>'
    '<row r="3"><c r="A3"><v>3</v></c><c r="C3"><f t="shared" si="0"/><v>6</v></c></row>'
    '<row r="4"><c r="A4"><v>4</v></c><c r="C4"><f t="shared" si="0"/><v>8</v></c></row>'
    # D2:D4 是数组公式范围：D3/D4 自己没有 <f>，但语义属于这一组
    '<row r="2"><c r="D2"><f t="array" ref="D2:D4">A2:A4</f><v>2</v></c></row>'
    '<row r="3"><c r="D3"><v>3</v></c></row>'
    '<row r="4"><c r="D4"><v>4</v></c></row>'
    # 独立公式：可以改
    '<row r="6"><c r="E6"><f>A2+A3</f><v>5</v></c></row>'
    '</sheetData></worksheet>'
)


def test_prefixed_spreadsheetml_sheet_can_be_edited_and_read_back():
    """带 ``x:`` 前缀（默认命名空间为空）的工作表：写入的格子必须落在 SpreadsheetML 命名空间里。

    只拼 `<c>` 的实现会把新格子写进"无命名空间"，读取方（命名空间感知的解析器）看不到它
    ——文件看着改成功了，实际那一格在 Excel 里也不存在。
    """
    before = _zip_bytes(_xlsx_parts(sheet_one=PREFIXED_SHEET))
    assert ox.read_sheet(before, sheet="数据").cells, "前置条件：前缀工作表要能读"

    replaced = ox.edit_cell(before, sheet="数据", cell="B1", value="9")
    cells = {cell.ref: cell for cell in ox.read_sheet(replaced.data, sheet="数据").cells}
    assert cells["B1"].kind == "number" and cells["B1"].text == "9"

    created = ox.edit_cell(before, sheet="数据", cell="B3", value="新格子")
    cells = {cell.ref: cell for cell in ox.read_sheet(created.data, sheet="数据").cells}
    assert cells["B3"].kind == "text" and cells["B3"].text == "新格子"
    assert cells["A1"].text == "名称", "原有格子不受影响"

    part = parts_of(created.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert "<c r=" not in part, "前缀工作表里不许出现无命名空间的 <c>"
    assert "<x:c r=\"B3\"" in part
    assert "xmlns:x=\"" + SSML + "\"" in part, "原命名空间声明要原样保留"


def test_edit_cell_verifies_the_written_value_and_kind(monkeypatch):
    """提交前必须核对**值**与**类型**，不能只判断"元素还在"。

    这里把"拼元素"这一步改坏（写进去的值多一个字），编辑必须失败并且不返回新包。
    """
    before = _zip_bytes(_xlsx_parts())
    original_element = ox._cell_element

    def broken(ref, attrs, kind, value, prefix=""):
        return original_element(ref, attrs, kind, "BROKEN-" + str(value), prefix)

    monkeypatch.setattr(ox, "_cell_element", broken)
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(before, sheet="数据", cell="B2", value="9.5")
    assert excinfo.value.code == "xlsx_edit_verify_failed"
    monkeypatch.setattr(ox, "_cell_element", original_element)


@pytest.mark.parametrize("cell, expected_code", [
    ("C2", "xlsx_shared_formula_unsupported"),   # 共享公式主格
    ("C3", "xlsx_shared_formula_unsupported"),   # 共享公式成员
    ("D2", "xlsx_shared_formula_unsupported"),   # 数组公式主格
    ("D3", "xlsx_shared_formula_unsupported"),   # 数组公式范围内的普通格
])
def test_shared_and_array_formula_cells_are_refused(cell, expected_code):
    """改共享/数组公式组里的任何一格都会破坏其它格的语义：写前明确拒绝，原件不动。"""
    data = _zip_bytes(_xlsx_parts(sheet_one=SHARED_FORMULA_SHEET))
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(data, sheet="数据", cell=cell, value="1")
    assert excinfo.value.code == expected_code
    assert "共享" in str(excinfo.value) or "数组" in str(excinfo.value)


def test_independent_formula_next_to_a_shared_group_is_still_editable():
    """只有落在共享/数组范围内的格子被拒；同一张表里的独立公式照旧能改。"""
    before = _zip_bytes(_xlsx_parts(sheet_one=SHARED_FORMULA_SHEET))
    result = ox.edit_cell(before, sheet="数据", cell="E6", value="=A2+A4")
    part_before = parts_of(before)["xl/worksheets/sheet1.xml"].decode("utf-8")
    part_after = parts_of(result.data)["xl/worksheets/sheet1.xml"].decode("utf-8")
    assert "<f t=\"shared\" ref=\"C2:C4\" si=\"0\">A2*2</f>" in part_after, "共享公式主格一字不动"
    assert "<f t=\"shared\" si=\"0\"/>" in part_after, "共享公式成员一字不动"
    assert "<f t=\"array\" ref=\"D2:D4\">A2:A4</f>" in part_after, "数组公式一字不动"
    assert part_after != part_before
    cells = {cell.ref: cell for cell in ox.read_sheet(result.data, sheet="数据").cells}
    assert cells["E6"].kind == "formula" and cells["E6"].text == "A2+A4"


def test_edit_is_refused_when_a_part_exceeds_the_per_part_budget():
    """按需不读的大媒体部件也不能在"重打包"这一步被整份读进内存：编辑前统一检查。"""
    big = b"\x00PNG" + b"x" * (13 * 1024 * 1024)
    data = _zip_bytes(_xlsx_parts(extra={"xl/media/big-video.bin": big}))
    assert ox.list_sheets(data), "读清单不需要解压那个大部件，应当照常可用"
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_cell(data, sheet="数据", cell="B2", value="9.5")
    assert excinfo.value.code == "xlsx_part_too_large"
    assert "big-video.bin" in str(excinfo.value)
    assert "12MB" in str(excinfo.value)


def _many_slides_pptx(count: int) -> bytes:
    parts = _pptx_parts()
    order = "".join(f'<p:sldId id="{256 + index}" r:id="rId{index}"/>'
                    for index in range(1, count + 1))
    rels = "".join(
        f'<Relationship Id="rId{index}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
        f'Target="slides/slide{index}.xml"/>'
        for index in range(1, count + 1))
    parts["ppt/presentation.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<p:presentation xmlns:p="{PML}" xmlns:r="{REL}"><p:sldIdLst>{order}'
        '</p:sldIdLst></p:presentation>')
    parts["ppt/_rels/presentation.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{REL}">{rels}</Relationships>')
    for index in range(1, count + 1):
        parts[f"ppt/slides/slide{index}.xml"] = _slide(_shape(f"第 {index} 页正文"))
    overrides = "".join(
        '<Override PartName="/ppt/slides/slide%d.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.presentationml.slide+xml"/>' % index
        for index in range(1, count + 1))
    parts["[Content_Types].xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Types xmlns="{CT}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/ppt/presentation.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
        + overrides + '</Types>')
    return _zip_bytes(parts)


def test_over_200_slides_reports_the_real_total_and_stays_bounded(workspace):
    """201 页的演示文稿：清单要有界，但**总数必须是真的**，后续页要能按页码读到。"""
    from pet.chat import fs_structured as fsx

    (workspace / "长讲稿.pptx").write_bytes(_many_slides_pptx(201))
    registry = ToolRegistry(fsx.document_tools((workspace,)))
    listing = registry.run("fs_document", {"path": "长讲稿.pptx"})
    assert listing.ok, listing.text
    assert "共 201 页" in listing.text, "标题不许把截断后的条数写成总页数"
    assert "前 200 页" in listing.text or "列出前 200 页" in listing.text

    last = registry.run("fs_document", {"path": "长讲稿.pptx", "slide": 201})
    assert last.ok, last.text
    assert "第 201 页" in last.text and "第 201 页正文" in last.text

    beyond = registry.run("fs_document", {"path": "长讲稿.pptx", "slide": 202})
    assert beyond.ok is False and beyond.code == "pptx_bad_slide"


def test_work_record_keeps_the_subdirectory_path_of_an_office_edit(workspace):
    """K1 记录：子目录里的文件必须记成 `项目/报表.xlsx`，不能被文件名覆盖成根目录同名。"""
    from types import SimpleNamespace

    from pet.assistant import work_record

    (workspace / "项目").mkdir()
    make_xlsx(workspace / "项目" / "报表.xlsx")
    config = SimpleNamespace(dir=str(workspace / "cfg"), instance_id="")
    recorder = work_record.WorkRecorder(
        config, session_id="s1", turn_id="t1", write_root=workspace, fs_roots=())
    registry = at.ToolRegistry(
        ox.office_tools(workspace), result_observer=recorder.note_tool_call)
    outcome = registry.run("fs_office_edit", {
        "path": "项目/报表.xlsx", "sheet": "数据", "cell": "B2", "value": "9.5"})
    assert outcome.ok, outcome.text
    recorder.finish()

    turns = work_record.load_records(
        config, "s1", workspace_hash=work_record.workspace_id(workspace))
    entries = [entry for turn in turns for entry in turn["entries"]]
    assert entries, "真实 observer 必须记到一条 Office 编辑记录"
    assert entries[-1]["tool"] == "fs_office_edit"
    assert entries[-1]["path"] == "项目/报表.xlsx", entries[-1]["path"]


# ---------------------------------------------------------------- 返工轮：PPTX 跨 run / 硬换行

def _slide_with_runs(runs) -> str:
    """``runs`` 里每一项要么是文本，要么是 ``None``（表示一个硬换行 ``a:br``）。"""
    body = ""
    for item in runs:
        if item is None:
            body += "<a:br/>"
            continue
        body += f'<a:r><a:rPr lang="zh-CN"/><a:t>{item}</a:t></a:r>'
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<p:sld xmlns:p="{PML}" xmlns:a="{DML}"><p:cSld><p:spTree>'
        '<p:sp><p:nvSpPr><p:cNvPr id="2" name="T"/></p:nvSpPr><p:txBody>'
        f'<a:p>{body}</a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')


def _pptx_with_slide_two(slide_xml: str) -> bytes:
    parts = _pptx_parts()
    parts["ppt/slides/slide2.xml"] = slide_xml
    return _zip_bytes(parts)


def test_edit_slide_text_merges_across_runs_without_duplicating_text():
    """跨 run 的替换要按声明的策略真正做完：其它 run 的文字必须清掉，不能重复。"""
    data = _pptx_with_slide_two(_slide_with_runs(["第二", "页正文"]))
    assert ox.read_slide(data, 1).text.strip() == "第二页正文"
    result = ox.edit_slide_text(data, slide=1, old_text="第二页正文", new_text="改过的正文")
    text = ox.read_slide(result.data, 1).text.strip()
    assert text == "改过的正文", text
    assert text.count("页正文") == 0, "被合并掉的 run 不许继续留在段落里"
    assert result.note and "合并" in result.note
    part = parts_of(result.data)["ppt/slides/slide2.xml"].decode("utf-8")
    assert "改过的正文" in part
    assert "<a:t>页正文</a:t>" not in part


def test_edit_slide_text_keeps_text_after_a_hard_break():
    """硬换行之后的普通文字定位必须和段落文字坐标一致（换行本身要保留）。"""
    data = _pptx_with_slide_two(_slide_with_runs(["第一行", None, "第二行"]))
    assert ox.read_slide(data, 1).text.strip().splitlines() == ["第一行", "第二行"]
    result = ox.edit_slide_text(data, slide=1, old_text="第二行", new_text="改过的第二行")
    lines = ox.read_slide(result.data, 1).text.strip().splitlines()
    assert lines == ["第一行", "改过的第二行"], lines
    part = parts_of(result.data)["ppt/slides/slide2.xml"].decode("utf-8")
    assert "<a:br/>" in part, "硬换行不许丢"


def test_edit_slide_text_handles_text_before_a_hard_break_too():
    data = _pptx_with_slide_two(_slide_with_runs(["第一行", None, "第二行"]))
    result = ox.edit_slide_text(data, slide=1, old_text="第一行", new_text="改过的第一行")
    lines = ox.read_slide(result.data, 1).text.strip().splitlines()
    assert lines == ["改过的第一行", "第二行"], lines


def test_edit_slide_text_refuses_a_match_that_spans_a_hard_break():
    """跨硬换行的命中改不了：明确拒绝（不是校验失败），并且原件一个字节都不变。"""
    data = _pptx_with_slide_two(_slide_with_runs(["第一行", None, "第二行"]))
    with pytest.raises(ox.OoxmlError) as excinfo:
        ox.edit_slide_text(data, slide=1, old_text="行\n第二", new_text="拼起来")
    assert excinfo.value.code == "pptx_complex_range"
    assert "换行" in str(excinfo.value)


def test_fs_office_edit_leaves_the_file_unchanged_when_the_slide_edit_is_refused(workspace):
    target = workspace / "讲稿.pptx"
    target.write_bytes(_pptx_with_slide_two(_slide_with_runs(["第一行", None, "第二行"])))
    original = target.read_bytes()
    outcome = ToolRegistry(ox.office_tools(workspace)).run("fs_office_edit", {
        "path": "讲稿.pptx", "slide": 1, "old_text": "行\n第二", "new_text": "拼起来"})
    assert outcome.ok is False and outcome.code == "pptx_complex_range"
    assert target.read_bytes() == original
    backup_root = workspace / ".feiyu-backup"
    assert not (list(backup_root.rglob("*.bak")) if backup_root.exists() else [])
