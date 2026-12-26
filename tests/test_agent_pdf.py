# -*- coding: utf-8 -*-
"""K4C / F2b：PDF 的真实读取与有界生成（QtPdf + 标准库写入）。

本批的四条硬要求：

1. **读得真**：页数、逐页文字、page range/分页、输出硬上限都来自真实 PDF；夹具是
   **真跑出来的 PDF**（`create_pdf` 生成 → QtPdf 读回，闭环互相验证），不是 mock，
   也不是把 HTML 改个后缀。
2. **空页/扫描件如实**：没有文字层就说没有文字层，绝不把"没读到字"写成"读到空内容"。
3. **只交付可证明安全的能力**：任意"原地改 PDF"不提供——不栅格化、不重打印、不
   重新生成冒充原文编辑；`fs_edit` / `fs_office_edit` 撞上 .pdf 明确拒绝，一个字节
   都不动。
4. **生成限在工作区**：`fs_pdf_create` 走工作区围栏 + 原子写；目标已存在就拒绝。

PDF 生成的文本受标准 14 号字体（Helvetica / WinAnsi）限制：只能写 Latin-1 可表示的
字符，中文会以 `pdf_create_encoding` 明确拒绝（不生成一份"打开是方块"的假 PDF）。
QtPdf 缺失或版本差异会优雅降级（`pdf_qt_unavailable`），不新增任何依赖。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import fs_structured as fsx
from pet.chat import pdf_document as pdf
from pet.chat.agent_tools import ToolRegistry

DEFAULT_PAGES = [
    ["First page heading", "Line two of page one"],
    ["Page two body", "Second line"],
    ["Page three"],
]


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    return root


def _render_pages(pages) -> str:
    """夹具正文：一页可以是「行列表」或直接一段字符串，页与页之间用换页符 ``\\f``。"""
    parts = []
    for page in pages:
        parts.append(page if isinstance(page, str) else "\n".join(page))
    return "\f".join(parts)


def _fixture(tmp_path, name="doc.pdf", pages=None, **kwargs) -> Path:
    text = _render_pages(DEFAULT_PAGES if pages is None else pages)
    path = tmp_path / name
    path.write_bytes(pdf.create_pdf(text, **kwargs))
    return path


# ---------------------------------------------------------------- 生成

def test_create_pdf_produces_a_real_multi_page_pdf(tmp_path):
    path = _fixture(tmp_path, title="K4C fixture")
    assert path.read_bytes().startswith(b"%PDF-")
    view = pdf.read_pdf(path)
    assert view.total_pages == 3
    assert [page.index for page in view.pages] == [1, 2, 3]


def test_created_pdf_round_trips_ascii_text_exactly(tmp_path):
    path = tmp_path / "ascii.pdf"
    path.write_bytes(pdf.create_pdf("Alpha line\nBeta line"))
    view = pdf.read_pdf(path)
    assert view.total_pages == 1
    assert view.pages[0].text.strip() == "Alpha line\nBeta line"


def test_create_pdf_refuses_text_outside_latin1(tmp_path):
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.create_pdf("中文不在 WinAnsi 里")
    assert excinfo.value.code == "pdf_create_encoding"
    assert "不在 WinAnsi" not in str(excinfo.value), "拒绝文案不许回显正文"


def test_create_pdf_escapes_pdf_syntax_characters(tmp_path):
    path = tmp_path / "esc.pdf"
    path.write_bytes(pdf.create_pdf(r"parens ( ) and backslash \ and % percent"))
    view = pdf.read_pdf(path)
    assert "parens ( ) and backslash \\ and % percent" in view.pages[0].text


def test_create_pdf_is_bounded(tmp_path):
    too_many = "\f".join(f"p{index}" for index in range(pdf.PDF_CREATE_MAX_PAGES + 1))
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.create_pdf(too_many)
    assert excinfo.value.code == "pdf_too_large"

    too_long = "x" * (pdf.PDF_CREATE_MAX_CHARS + 1)
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.create_pdf(too_long)
    assert excinfo.value.code == "pdf_too_large"


# ---------------------------------------------------------------- 读取

def test_read_reports_page_count_and_per_page_text(tmp_path):
    view = pdf.read_pdf(_fixture(tmp_path))
    assert view.total_pages == 3
    assert view.pages[0].has_text is True
    assert "Page two body" in view.pages[1].text
    assert view.has_any_text is True
    assert view.truncated is False
    assert view.more_pages is False


def test_read_honours_the_page_range(tmp_path):
    view = pdf.read_pdf(_fixture(tmp_path), page_start=2, page_end=2)
    assert [page.index for page in view.pages] == [2]
    assert "Page two body" in view.pages[0].text
    assert "First page heading" not in view.pages[0].text


def test_read_default_range_is_bounded_and_says_there_is_more(tmp_path):
    pages = [f"page {index}" for index in range(1, pdf.PDF_READ_DEFAULT_PAGES + 4)]
    view = pdf.read_pdf(_fixture(tmp_path, pages=pages))
    assert len(view.pages) == pdf.PDF_READ_DEFAULT_PAGES
    assert view.total_pages == len(pages)
    assert view.more_pages is True, "默认只读前几页，就要明说后面还有"


@pytest.mark.parametrize("kwargs", [
    {"page_start": 0},
    {"page_start": 3, "page_end": 2},
    {"page_start": 99},
    {"page_end": 99},
])
def test_bad_page_range_is_refused(tmp_path, kwargs):
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.read_pdf(_fixture(tmp_path), **kwargs)
    assert excinfo.value.code == "pdf_bad_page_range"


def test_page_range_beyond_the_per_call_cap_is_refused(tmp_path):
    pages = [f"page {index}" for index in range(1, pdf.PDF_READ_MAX_PAGES + 5)]
    path = _fixture(tmp_path, pages=pages)
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.read_pdf(path, page_start=1, page_end=pdf.PDF_READ_MAX_PAGES + 2)
    assert excinfo.value.code == "pdf_page_range_too_large"


def test_output_char_cap_truncates_and_flags(tmp_path):
    long_line = "y" * 400
    path = _fixture(tmp_path, pages=["\n".join([long_line] * 10) for _ in range(3)])
    view = pdf.read_pdf(path, max_chars=300)
    assert view.truncated is True
    assert view.encoded_chars <= 300
    assert any("截断" in page.text for page in view.pages)


def test_empty_page_is_reported_as_no_text_layer(tmp_path):
    view = pdf.read_pdf(_fixture(tmp_path, pages=["only the first page has text", ""]))
    assert view.pages[0].has_text is True
    assert view.pages[1].has_text is False
    assert view.pages[1].chars == 0
    assert "没有文字" in view.pages[1].text


def test_document_without_any_text_is_not_reported_as_a_successful_read(tmp_path):
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.read_pdf(_fixture(tmp_path, pages=["", "", ""]))
    assert excinfo.value.code == "pdf_no_text"
    assert "文字层" in str(excinfo.value)


def test_corrupt_pdf_is_refused(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.7\nnot really a pdf at all\n")
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.read_pdf(path)
    assert excinfo.value.code == "pdf_unreadable"


def test_encrypted_pdf_is_refused(tmp_path):
    plain = _fixture(tmp_path, name="plain.pdf").read_bytes()
    encrypted = plain.replace(
        b"trailer\n<< /Size",
        b"trailer\n<< /Encrypt << /Filter /Standard /V 1 /R 2 /O <00> /U <00> /P -1 >> /Size")
    assert encrypted != plain
    path = tmp_path / "enc.pdf"
    path.write_bytes(encrypted)
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.read_pdf(path)
    assert excinfo.value.code == "pdf_encrypted"


def test_missing_qtpdf_degrades_gracefully(tmp_path, monkeypatch):
    path = _fixture(tmp_path)
    monkeypatch.setattr(pdf, "qtpdf_available", lambda: False)
    with pytest.raises(pdf.PdfError) as excinfo:
        pdf.read_pdf(path)
    assert excinfo.value.code == "pdf_qt_unavailable"
    assert "PySide6" in str(excinfo.value)


# ---------------------------------------------------------------- 工具面：读

def test_fs_document_reads_a_pdf_through_the_registry(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    _fixture(root, name="report.pdf")
    outcome = ToolRegistry(fsx.document_tools((root,))).run("fs_document", {"path": "report.pdf"})
    assert outcome.ok, outcome.text
    assert "3 页" in outcome.text
    assert "Page two body" in outcome.text
    assert "page_start" in outcome.text


def test_fs_document_reports_a_scanned_pdf_honestly(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    _fixture(root, name="scan.pdf", pages=["", ""])
    outcome = ToolRegistry(fsx.document_tools((root,))).run("fs_document", {"path": "scan.pdf"})
    assert outcome.ok is False
    assert outcome.code == "pdf_no_text"


# ---------------------------------------------------------------- 工具面：生成

def test_fs_pdf_create_writes_inside_the_workspace(workspace):
    registry = ToolRegistry(pdf.document_tools(workspace))
    outcome = registry.run("fs_pdf_create", {
        "path": "report.pdf", "text": "Line one\nLine two"})
    assert outcome.ok, outcome.text
    target = workspace / "report.pdf"
    assert target.is_file()
    assert target.read_bytes().startswith(b"%PDF-")
    assert not list(workspace.glob("*.tmp")), "原子提交不许留临时文件"
    assert pdf.read_pdf(target).pages[0].text.strip() == "Line one\nLine two"


def test_fs_pdf_create_refuses_an_existing_target(workspace):
    target = workspace / "existing.pdf"
    target.write_bytes(b"USER-OWNED-BYTES")
    outcome = ToolRegistry(pdf.document_tools(workspace)).run(
        "fs_pdf_create", {"path": "existing.pdf", "text": "x"})
    assert outcome.ok is False
    assert outcome.code == "fs_target_exists"
    assert target.read_bytes() == b"USER-OWNED-BYTES", "生成不覆盖已有文件"


def test_fs_pdf_create_refuses_a_path_outside_the_workspace(workspace, tmp_path):
    outside = tmp_path / "outside.pdf"
    outcome = ToolRegistry(pdf.document_tools(workspace)).run(
        "fs_pdf_create", {"path": str(outside), "text": "x"})
    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert not outside.exists()


def test_fs_pdf_create_refuses_non_latin_text_honestly(workspace):
    outcome = ToolRegistry(pdf.document_tools(workspace)).run(
        "fs_pdf_create", {"path": "cn.pdf", "text": "中文正文"})
    assert outcome.ok is False
    assert outcome.code == "pdf_create_encoding"
    assert not (workspace / "cn.pdf").exists()


# ---------------------------------------------------------------- 编辑明确不支持

def test_fs_edit_refuses_pdf_and_leaves_it_byte_identical(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = _fixture(root, name="original.pdf")
    original = target.read_bytes()
    with pytest.raises(at.ToolError) as excinfo:
        aw.fs_edit({"path": "original.pdf", "old_text": "Page", "new_text": "Page"}, root)
    assert getattr(excinfo.value, "code", "") == "pdf_edit_unsupported"
    assert target.read_bytes() == original
    assert not (root / ".feiyu-backup").exists(), "拒绝发生在任何备份/改写之前"


def test_fs_office_edit_refuses_pdf(workspace):
    from pet.chat import ooxml_edit as ox

    target = _fixture(workspace, name="original.pdf")
    original = target.read_bytes()
    outcome = ToolRegistry(ox.office_tools(workspace)).run(
        "fs_office_edit", {"path": "original.pdf", "slide": 1, "old_text": "a", "new_text": "b"})
    assert outcome.ok is False
    assert outcome.code == "pdf_edit_unsupported"
    assert target.read_bytes() == original


# ---------------------------------------------------------------- 返工轮（K4C-FIX）反例

def _flat(text: str) -> str:
    """把空白全部去掉，用来判"正文一个字都没丢"（折行会引入换行/吃掉断行处的空格）。"""
    return "".join(str(text).split())


def test_create_pdf_wraps_a_long_line_and_keeps_every_character(tmp_path):
    """超长行要自动折行：不能画到页面外面还说成功。"""
    line = "The quick brown fox jumps over the lazy dog. " * 9  # ≈ 396 字符
    source = "\n".join([line.strip()] * 5)
    path = tmp_path / "long-line.pdf"
    path.write_bytes(pdf.create_pdf(source))
    view = pdf.read_pdf(path)
    read_back = "\n".join(page.text for page in view.pages)
    assert _flat(read_back) == _flat(source), "折行不许丢字，也不许重复"
    wrapped_lines = [item for item in read_back.splitlines() if item.strip()]
    assert len(wrapped_lines) > 5, f"400 字符的行必须被折成多行，实际 {len(wrapped_lines)} 行"


def test_create_pdf_breaks_an_unbreakable_long_word(tmp_path):
    token = "x" * 1500
    path = tmp_path / "token.pdf"
    path.write_bytes(pdf.create_pdf(token))
    view = pdf.read_pdf(path)
    read_back = "\n".join(page.text for page in view.pages)
    assert _flat(read_back) == token
    assert len([item for item in read_back.splitlines() if item.strip()]) > 1


def test_create_pdf_paginates_many_lines_across_pages(tmp_path):
    lines = [f"{index:03d} " + "a" * 60 for index in range(200)]
    source = "\n".join(lines)
    path = tmp_path / "many-lines.pdf"
    path.write_bytes(pdf.create_pdf(source))
    default_view = pdf.read_pdf(path)
    assert default_view.total_pages > 1, "200 行必须跨页，不能全部画出页面底部还报成功"
    view = pdf.read_pdf(
        path, page_start=1, page_end=min(default_view.total_pages, pdf.PDF_READ_MAX_PAGES))
    assert "000 " in view.pages[0].text
    tail = pdf.read_pdf(path, page_start=view.total_pages, page_end=view.total_pages)
    assert "199 " in tail.pages[0].text, "最后一行必须在最后一页上"


def test_created_multi_page_pdf_keeps_all_text(tmp_path):
    lines = [f"line {index:03d} " + "b" * 40 for index in range(120)]
    source = "\n".join(lines)
    path = tmp_path / "all-text.pdf"
    path.write_bytes(pdf.create_pdf(source))
    total_pages = pdf.read_pdf(path).total_pages
    collected = []
    start = 1
    while start <= total_pages:
        view = pdf.read_pdf(path, page_start=start,
                            page_end=min(total_pages, start + pdf.PDF_READ_MAX_PAGES - 1))
        collected.append("\n".join(page.text for page in view.pages))
        start += len(view.pages)
    assert _flat("\n".join(collected)) == _flat(source)


# ---------------------------------------------------------------- 返工轮：创建可撤销

def _workspace_registry(workspace):
    """真实工具面：`fs_pdf_create` + 既有写工具（`fs_undo` 在这里）。"""
    from pet.chat import agent_write as aw

    return ToolRegistry(list(pdf.document_tools(workspace)) + list(aw.write_tools(workspace)))


def test_fs_pdf_create_can_be_undone(workspace):
    registry = _workspace_registry(workspace)
    created = registry.run("fs_pdf_create", {"path": "报告.pdf", "text": "Line one"})
    assert created.ok, created.text
    target = workspace / "报告.pdf"
    assert target.is_file()

    undo = registry.run("fs_undo", {"path": "报告.pdf"})
    assert undo.ok, undo.text
    assert "已撤销" in undo.text and "生成" in undo.text
    assert not target.exists(), "撤销生成之后文件应当不在了"

    again = registry.run("fs_undo", {"path": "报告.pdf"})
    assert again.ok is False
    assert again.code == "fs_created_already_undone"


def test_fs_undo_refuses_to_delete_a_created_file_that_changed(workspace):
    registry = _workspace_registry(workspace)
    assert registry.run("fs_pdf_create", {"path": "报告.pdf", "text": "Line one"}).ok
    target = workspace / "报告.pdf"
    # 用户后来改过这份文件：撤销"生成"就等于删掉用户的改动
    target.write_bytes(b"USER-EDITED-AFTER-CREATE-AND-LONGER")
    undo = registry.run("fs_undo", {"path": "报告.pdf"})
    assert undo.ok is False
    assert undo.code == "fs_created_file_changed"
    assert target.read_bytes() == b"USER-EDITED-AFTER-CREATE-AND-LONGER"


def test_fs_undo_reports_a_created_file_that_vanished(workspace):
    registry = _workspace_registry(workspace)
    assert registry.run("fs_pdf_create", {"path": "报告.pdf", "text": "Line one"}).ok
    (workspace / "报告.pdf").unlink()
    undo = registry.run("fs_undo", {"path": "报告.pdf"})
    assert undo.ok is False
    assert undo.code == "fs_created_missing"


def test_work_record_records_pdf_creation_and_undo_paths(workspace):
    """K1：PDF 生成与撤销都要记成工作区相对路径（子目录不许被文件名覆盖）。"""
    from types import SimpleNamespace

    from pet.assistant import work_record

    (workspace / "导出").mkdir()
    config = SimpleNamespace(dir=str(workspace / "cfg"), instance_id="")
    recorder = work_record.WorkRecorder(
        config, session_id="s9", turn_id="t9", write_root=workspace, fs_roots=())
    registry = at.ToolRegistry(_workspace_registry(workspace).tools,
                               result_observer=recorder.note_tool_call)
    assert registry.run("fs_pdf_create", {"path": "导出/report.pdf", "text": "Line"}).ok
    assert registry.run("fs_undo", {"path": "导出/report.pdf"}).ok
    recorder.finish()

    turns = work_record.load_records(
        config, "s9", workspace_hash=work_record.workspace_id(workspace))
    entries = [entry for turn in turns for entry in turn["entries"]]
    created = [entry for entry in entries if entry["tool"] == "fs_pdf_create"]
    undone = [entry for entry in entries if entry["tool"] == "fs_undo"]
    assert created and created[0]["path"] == "导出/report.pdf", created
    assert undone and undone[0]["path"] == "导出/report.pdf", undone
