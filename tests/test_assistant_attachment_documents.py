# -*- coding: utf-8 -*-
"""B3：附件接受面扩到表格 / 幻灯片 / PDF，文本口径统一到可预测解码。

这批要钉住的六件事（每条都能独立变红）：

1. **四种新格式真能读**：`.xlsx` 出行列文字、`.pptx` 出每页文字、文字版 `.pdf` 出正文；
   解析**复用** `fs_structured` / `ooxml_edit` / `pdf_document` 里已有的实现，
   本文件只断言结果，不关心实现细节。
2. **扫描件与加密件明确拒绝**：扫描 PDF 说「没有可提取的文字（可能是扫描件）」，
   绝不用空字符串冒充成功；加密 PDF 说「需要密码」，不许说成「损坏」。
3. **编码口径统一**：GB18030 与 UTF-16 BOM 的文本要正确读出来；认不出的编码明确
   报错，**不许**用 U+FFFD 顶上（替换字符会让模型照着乱码说话）。
4. **有界**：解析在发送时发生、有字符/页数上限；超限时降级为"带文件名 + 明确说明
   被截断"，不许静默砍掉。
5. **添加阶段零解析**：一次拖 10 个大文件，添加耗时里不含任何文档解析（用例用
   一个"炸弹解析器"证明：添加阶段它一次都不许被调用）。
6. **选择器与接受面同源**：可选项由 `attachment_is_supported` 的表派生，抄一份字面量
   清单就会红。

夹具全是真文件（zipfile 手搭的真实 OOXML 包、`create_pdf` 真跑出来的 PDF、
真的 GB18030/UTF-16 字节），不 mock 解析器。
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat import attachments as at  # noqa: E402
from pet.chat import fs_structured as fsx  # noqa: E402
from pet.chat import pdf_document as pdf  # noqa: E402
from pet.chat.attachment_tray import AttachmentTray  # noqa: E402
from pet.chat.attachments import (  # noqa: E402
    AttachmentContentError,
    attachment_is_supported,
    dialog_filter,
    read_text_attachment,
    validate_attachment_additions,
)
from tests.test_agent_ooxml import make_pptx, make_xlsx  # noqa: E402

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

app = QApplication.instance() or QApplication([])


def _app():
    return QApplication.instance() or app


def _tray(paths) -> AttachmentTray:
    tray = AttachmentTray()
    tray.attachment_paths = list(paths)
    return tray


def _prompt(paths, *, strict: bool = True) -> str:
    tray = _tray(paths)
    try:
        return tray.attachment_prompt(strict=strict)
    finally:
        tray.deleteLater()


# ---------------------------------------------------------------- 夹具

def _pdf(tmp_path, name="doc.pdf", pages=None) -> "os.PathLike":
    body = "\f".join(pages if pages is not None else ["First page body", "Second page body"])
    path = tmp_path / name
    path.write_bytes(pdf.create_pdf(body))
    return path


def _wide_xlsx(path, rows: int = 200) -> "os.PathLike":
    """一个 rows 行的真表格（4 列，前两列是共享字符串）。"""
    cells = []
    for index in range(1, rows + 1):
        cells.append(
            f'<row r="{index}">'
            f'<c r="A{index}" t="s"><v>0</v></c>'
            f'<c r="B{index}"><v>{index}</v></c>'
            f'<c r="C{index}" t="inlineStr"><is><t>行{index}</t></is></c>'
            f'<c r="D{index}"><f>B{index}*2</f><v>{index * 2}</v></c>'
            "</row>")
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<worksheet xmlns="{NS}"><sheetData>' + "".join(cells) + "</sheetData></worksheet>")
    return make_xlsx(path, sheet_one=sheet)


# ---------------------------------------------------------------- 1. xlsx

def test_xlsx_attachment_carries_cell_text_into_the_prompt(tmp_path):
    path = make_xlsx(tmp_path / "报表.xlsx")
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    prompt = _prompt([path])
    # 表名、共享字符串、内联字符串、数字与公式都在
    assert "数据" in prompt
    assert "名称" in prompt and "金额" in prompt
    assert "内联字符串" in prompt
    assert "SUM(A2:B2)" in prompt
    assert "附件：报表.xlsx" in prompt


def test_xlsm_is_accepted_like_xlsx(tmp_path):
    path = make_xlsx(tmp_path / "宏表.xlsm", macro=True)
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    assert "名称" in _prompt([path])


# ---------------------------------------------------------------- 2. pptx

def test_pptx_attachment_carries_every_slide_text(tmp_path):
    path = make_pptx(tmp_path / "讲稿.pptx")
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    prompt = _prompt([path])
    # 顺序按 presentation.xml 的 sldIdLst（不是文件名）：slide2 在前
    assert "第二页正文" in prompt and "封面标题" in prompt
    assert prompt.index("第二页正文") < prompt.index("封面标题")
    assert "第 1 页" in prompt and "第 2 页" in prompt


def test_pptm_is_accepted_like_pptx(tmp_path):
    path = make_pptx(tmp_path / "宏稿.pptm")
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    assert "封面标题" in _prompt([path])


# ---------------------------------------------------------------- 3. 文字版 PDF

def test_text_pdf_attachment_carries_the_body(tmp_path):
    path = _pdf(tmp_path)
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    prompt = _prompt([path])
    assert "First page body" in prompt
    assert "Second page body" in prompt
    assert "第 1 页" in prompt


# ---------------------------------------------------------------- 4. 扫描件

def test_scanned_pdf_is_refused_as_a_scan_not_as_an_empty_success(tmp_path):
    path = _pdf(tmp_path, name="扫描件.pdf", pages=["", ""])
    # 认（大小/后缀都对），但发的时候必须明确说为什么读不出
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    with pytest.raises(AttachmentContentError) as caught:
        _prompt([path])
    reason = str(caught.value)
    assert "没有可提取的文字" in reason
    assert "扫描件" in reason
    # 不许说成"空文件"、也不许返回空串当成功
    assert "空文件" not in reason
    assert reason.strip() != ""


def test_scanned_pdf_in_the_non_strict_path_is_not_silently_empty(tmp_path):
    path = _pdf(tmp_path, name="扫描件2.pdf", pages=["", ""])
    prompt = _prompt([path], strict=False)
    assert "扫描件" in prompt, "非严格路径也必须把原因写进正文，不能空着"
    assert prompt.strip() != "附件：扫描件2.pdf（application/pdf）"


# ---------------------------------------------------------------- 5. 加密件

def test_encrypted_pdf_asks_for_the_password_instead_of_calling_it_corrupt(tmp_path):
    plain = _pdf(tmp_path, name="plain.pdf").read_bytes()
    encrypted = plain.replace(
        b"trailer\n<< /Size",
        b"trailer\n<< /Encrypt << /Filter /Standard /V 1 /R 2 /O <00> /U <00> /P -1 >> /Size")
    assert encrypted != plain
    path = tmp_path / "加密.pdf"
    path.write_bytes(encrypted)
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()], warnings
    with pytest.raises(AttachmentContentError) as caught:
        _prompt([path])
    reason = str(caught.value)
    assert "密码" in reason
    assert "损坏" not in reason


def test_encrypted_office_document_is_refused_with_its_own_reason(tmp_path):
    path = tmp_path / "加密.xlsx"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    accepted, _warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()]
    with pytest.raises(AttachmentContentError) as caught:
        _prompt([path])
    assert "加密" in str(caught.value)


# ---------------------------------------------------------------- 6/7/8. 编码

def test_gb18030_text_attachment_is_decoded_not_mangled(tmp_path):
    text = "GB18030 编码的中文正文：第一行\n第二行"
    path = tmp_path / "国标.txt"
    path.write_bytes(text.encode("gb18030"))
    decoded, truncated = read_text_attachment(path)
    assert decoded == text
    assert truncated is False
    prompt = _prompt([path])
    assert "第一行" in prompt and "第二行" in prompt
    assert "\ufffd" not in prompt


def test_utf16_bom_text_attachment_is_decoded(tmp_path):
    text = "带 BOM 的 UTF-16 正文"
    path = tmp_path / "utf16.txt"
    path.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))
    decoded, truncated = read_text_attachment(path)
    assert decoded == text
    assert truncated is False
    assert text in _prompt([path])


def test_undecodable_text_attachment_fails_without_replacement_characters(tmp_path):
    path = tmp_path / "乱码.txt"
    path.write_bytes(b"head \xff\xff\xff tail")
    with pytest.raises(AttachmentContentError) as caught:
        read_text_attachment(path)
    reason = str(caught.value)
    assert "编码" in reason
    assert "\ufffd" not in reason
    # 严格发送路径：直接拒绝，不把替换字符送进请求
    with pytest.raises(AttachmentContentError):
        _prompt([path])


def test_binary_disguised_as_text_is_refused_with_a_binary_reason(tmp_path):
    path = tmp_path / "假文本.txt"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    with pytest.raises(AttachmentContentError) as caught:
        read_text_attachment(path)
    assert "不是文本文件" in str(caught.value)


# ---------------------------------------------------------------- 9. 有界

def test_oversized_xlsx_is_truncated_with_an_explicit_note(tmp_path):
    path = _wide_xlsx(tmp_path / "大表.xlsx", rows=3000)
    budget = 800
    text, truncated = at.extract_document_text(path, budget)
    assert truncated is True
    assert len(text) <= budget + 200  # 正文受预算约束（多出来的是截断说明的余地）
    prompt = _prompt([path])
    assert "截断" in prompt or "上限" in prompt
    assert "大表.xlsx" in prompt, "超限时也要留下文件名，不许整份消失"


def test_oversized_text_attachment_is_truncated_with_an_explicit_note(tmp_path):
    path = tmp_path / "长文.txt"
    path.write_text("甲" * (at.MAX_TEXT_TOTAL_CHARS + 5000), encoding="utf-8")
    text, truncated = read_text_attachment(path, 1000)
    assert len(text) == 1000 and truncated is True
    prompt = _prompt([path], strict=False)
    assert "截断" in prompt
    assert "长文.txt" in prompt


def test_document_that_is_too_large_is_refused_with_a_size_reason(tmp_path):
    path = tmp_path / "巨大.pdf"
    path.write_bytes(b"%PDF-1.7\n" + b"\x00" * (at.MAX_DOCUMENT_BYTES + 10))
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == []
    assert len(warnings) == 1 and "超过" in warnings[0]


def test_pdf_page_cap_is_reported_instead_of_silently_cut(tmp_path):
    pages = [f"page {index} body" for index in range(1, 41)]
    path = _pdf(tmp_path, name="40页.pdf", pages=pages)
    view = fsx.document_text(path, max_chars=200_000)
    assert view.total_units == 40
    assert view.units <= fsx.DOC_ATTACH_MAX_PDF_PAGES
    assert view.truncated is True
    prompt = _prompt([path])
    assert "40" in prompt  # 真实页数要报出来
    assert "页" in prompt and ("只带了" in prompt or "截断" in prompt)


def test_a_sheet_over_the_parse_cost_gate_is_named_instead_of_expanded(tmp_path, monkeypatch):
    """一张几十万行的表不该为了 400 个单元格整份解析：超闸就只报名字与原因。"""
    path = _wide_xlsx(tmp_path / "巨表.xlsx", rows=800)
    monkeypatch.setattr(fsx, "DOC_ATTACH_SHEET_MAX_BYTES", 512)  # 把闸门调到必然触发
    view = fsx.document_text(path, max_chars=200_000)
    assert view.truncated is True
    assert "超过单次解析上限" in view.text
    assert "数据" in view.text, "超闸的表也要留下表名"
    prompt = _prompt([path])
    assert "超过单次解析上限" in prompt
    assert "巨表.xlsx" in prompt


# ---------------------------------------------------------------- 10. 添加阶段零解析
def test_adding_ten_large_files_does_no_parsing_at_add_time(tmp_path, monkeypatch):
    """添加只做后缀/大小判定；解析全部推迟到发送。

    证据有两条：①一个"炸弹解析器"在添加阶段一次都没被调用（硬证明）；
    ②实测添加耗时远小于发送时的解析耗时（数字贴在本批报告里）。
    """
    files = []
    for index in range(4):
        files.append(_wide_xlsx(tmp_path / f"表{index}.xlsx", rows=3000))
    for index in range(3):
        files.append(_pdf(tmp_path, name=f"报告{index}.pdf",
                          pages=[f"page {n}" for n in range(1, 31)]))
    for index in range(3):
        big = tmp_path / f"文本{index}.txt"
        big.write_text("内容" * 15_000, encoding="utf-8")  # 3 万字，×3 仍在 20 万预算内
        files.append(big)
    assert len(files) == 10
    assert sum(path.stat().st_size for path in files) > 500_000

    calls = []
    original = at.extract_document_text

    def bomb(*args, **kwargs):
        calls.append(1)
        raise AssertionError("添加附件阶段不许解析文档内容")

    monkeypatch.setattr(at, "extract_document_text", bomb)
    # ①纯校验（添加入口的真值）耗时：这一步**一次解析都不许发生**
    started = time.perf_counter()
    accepted, warnings = validate_attachment_additions([], [str(path) for path in files])
    validate_seconds = time.perf_counter() - started
    assert len(accepted) == 10, warnings
    assert calls == [], "添加阶段的校验调用了文档解析"

    # ②走真实控件入口（含芯片渲染）同样不许解析；这一段耗时里多了 UI 构造成本，
    #    所以只断言"没有解析"，不做耗时比较。
    tray = _tray([])
    try:
        started = time.perf_counter()
        via_tray = tray.add_attachments([str(path) for path in files])
        add_seconds = time.perf_counter() - started
        assert len(via_tray) == 10
        assert calls == [], "添加附件时调用了文档解析"
    finally:
        tray.deleteLater()

    monkeypatch.setattr(at, "extract_document_text", original)
    tray = _tray(accepted)
    try:
        started = time.perf_counter()
        prompt = tray.attachment_prompt(strict=True)
        parse_seconds = time.perf_counter() - started
    finally:
        tray.deleteLater()
    assert "工作表「数据」" in prompt and "第 1 页" in prompt and "内容" in prompt
    # 硬证明是上面那两处 `calls == []`：添加阶段一次文档解析都没发生（炸弹没被触发）。
    # 这里只做**宽松**耗时对照，不比绝对大小——实测出现过 0.221 vs 0.179 的翻转
    # （冷缓存/机器负载），拿毫秒级抖动当门禁会变成一台机器一个结论。
    budget = max(parse_seconds, 0.02) * 3
    assert validate_seconds < budget, (validate_seconds, parse_seconds)
    assert add_seconds < budget * 2, (add_seconds, parse_seconds)


# ---------------------------------------------------------------- 11. 选择器同源

def _offered_suffixes(filter_text: str) -> set:
    return {match.lower() for match in re.findall(r"\*(\.[A-Za-z0-9]+)", filter_text)}


def test_the_picker_filter_is_derived_from_the_accept_surface():
    """可选项必须等于接受面里"我们声明过的那些后缀"，抄字面量清单会红。

    2026-10-31 文件处理批把压缩包加进接受面：`universe` 跟着加上
    `at.ARCHIVE_EXTENSIONS`，断言本身（offered == 由接受面算出的集合）一个字没改——
    它本来就是"派生"这件事的守卫。
    """
    filter_text = dialog_filter()
    offered = _offered_suffixes(filter_text)
    universe = (at.IMAGE_EXTENSIONS | at.TEXT_EXTENSIONS | at.DOCX_EXTENSIONS
                | at.DOCUMENT_EXTENSIONS | at.ARCHIVE_EXTENSIONS)
    expected = {suffix for suffix in universe
                if attachment_is_supported(Path("probe" + suffix))}
    assert offered == expected
    # 每个可选项都真的能被接受（不许宣称支持却只发文件名）
    for suffix in offered:
        assert attachment_is_supported(Path("probe" + suffix)), suffix
    # 四种新格式必须在可选项里
    assert {".xlsx", ".xlsm", ".pptx", ".pptm", ".pdf"} <= offered
    # 压缩包同理：选择器里看得到，才谈得上"能发"
    assert {".zip", ".tar", ".gz"} <= offered
    from pet.chat.attachment_archive import COMPOUND_ARCHIVE_SUFFIXES

    assert ".tar.gz" in COMPOUND_ARCHIVE_SUFFIXES
    assert attachment_is_supported(Path("probe.tar.gz")), "复合后缀要单独认"


def test_the_assistant_file_picker_uses_the_shared_filter(tmp_path, monkeypatch):
    from pet.assistant import panel as panel_mod

    captured = {}

    def fake_picker(*args, **kwargs):
        captured["filter"] = args[3] if len(args) > 3 else kwargs.get("filter", "")
        return [], ""

    monkeypatch.setattr(panel_mod.QFileDialog, "getOpenFileNames", fake_picker)
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _service, _config = _panel(tmp_path)
    try:
        panel.attach_button.click()
        _pump_deferred()
    finally:
        panel.deleteLater()
        _pump_deferred()
    assert captured["filter"] == dialog_filter(), "选择器不许再有第二份字面量清单"
    assert "所有文件 (*)" in captured["filter"]


# ---------------------------------------------------------------- 接受面的其它反例

@pytest.mark.parametrize("filename", ["legacy.doc", "archive.7z", "setup.exe"])
def test_still_unsupported_formats_are_refused_with_a_real_reason(tmp_path, filename):
    """仍然不支持的三种（2026-10-31 改写）。

    原文参数里有 `archive.zip`——压缩包那一档已经进了支持面（见
    `tests/test_attachment_file_handling.py::TestArchive`），这里换成同样读不了、
    但**必须给出理由**的 `.7z`：断言（拒收 + 一句"暂不支持"）没有放松。
    """
    path = tmp_path / filename
    path.write_bytes(b"whatever")
    accepted, warnings = validate_attachment_additions([], [str(path)])
    assert accepted == []
    assert len(warnings) == 1 and "暂不支持" in warnings[0]


def test_a_broken_xlsx_is_refused_at_send_time_with_a_corrupt_reason(tmp_path):
    path = tmp_path / "坏表.xlsx"
    path.write_bytes(b"PK\x03\x04" + b"\x00" * 64)
    accepted, _warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()]
    with pytest.raises(AttachmentContentError) as caught:
        _prompt([path])
    assert "损坏" in str(caught.value) or "读不" in str(caught.value)


def test_a_spreadsheet_without_any_cell_is_not_reported_as_an_empty_success(tmp_path):
    empty_sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<worksheet xmlns="{NS}"><sheetData/></worksheet>')
    path = make_xlsx(tmp_path / "空白.xlsx", sheet_one=empty_sheet,
                     extra={"xl/worksheets/sheet2.xml": empty_sheet})
    accepted, _warnings = validate_attachment_additions([], [str(path)])
    assert accepted == [path.resolve()]
    with pytest.raises(AttachmentContentError) as caught:
        _prompt([path])
    reason = str(caught.value)
    assert "没有可读取的正文" in reason
    assert reason.strip() != ""
