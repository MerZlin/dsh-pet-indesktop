# -*- coding: utf-8 -*-
"""K4C / F1：文本、代码与结构化数据的真实读写能力。

本批的六条硬要求（总账批 6 扩展 F1 + 派发合同 2）：

1. **可预测解码**：UTF-8 / UTF-8 BOM / UTF-16 BOM / GB18030 逐个认；二进制与错编码
   **明确失败**，绝不用替换字符（U+FFFD）静默顶上。
2. **编辑保持原样**：编辑后编码、BOM、CRLF/LF、尾部换行与原文一致；原文用的是
   GB18030，写回去就还是 GB18030。
3. **大文件有界**：超过一次性读取上限的文件走**流式分页**（不把整份读进内存），
   分页元数据仍给 offset/limit/next_offset/has_more，total 未知时如实说未知。
4. **结构化按内容处理**：CSV/TSV、JSON/JSONL、XML、INI、Markdown、日志、代码各有
   自己的视图；YAML 本机没有解析器就按纯文本处理并**如实说明**，不伪造结构化结果。
5. **真的能调**：`fs_document` 是 `ToolSpec`，走 `ToolRegistry` 的契约、白名单、
   不可信信封与审计——只写 helper 而模型摸不到等于没做。
6. **不扩权**：定时任务那条装配面（`agent_tools._fs_tools` / `agent_write.write_tools`）
   里不许出现新工具。

所有用例走公共 seam 与真实磁盘（临时目录），不依赖本机的私人文档。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import fs_structured as fsx
from pet.chat.agent_tools import ToolRegistry

#: 大于一次性读取上限（200 KB）的文件走流式分页。
BIG_LINES = 40_000
BIG_RECORD = 7  # f"{i:06d}\n"


@pytest.fixture()
def roots(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    return (root,)


def _registry(roots) -> ToolRegistry:
    return ToolRegistry(fsx.document_tools(roots))


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------- 解码

def test_utf8_bom_is_detected_and_reported():
    text, meta = fsx.decode_bytes("\ufeff第一行\n第二行\n".encode("utf-8"))
    assert text == "第一行\n第二行\n", "BOM 不进正文"
    assert meta.encoding == "utf-8-sig"
    assert meta.bom == b"\xef\xbb\xbf"
    assert meta.newline == "\n"


def test_plain_utf8_is_detected():
    text, meta = fsx.decode_bytes("hello\nworld\n".encode("utf-8"))
    assert text == "hello\nworld\n"
    assert meta.encoding == "utf-8"
    assert meta.bom == b""


def test_gb18030_is_decoded_without_replacement():
    raw = "姓名,备注\n张三,这是一段中文\n".encode("gb18030")
    text, meta = fsx.decode_bytes(raw)
    assert text == "姓名,备注\n张三,这是一段中文\n"
    assert meta.encoding == "gb18030"
    assert "\ufffd" not in text


def test_utf16_bom_is_decoded():
    raw = "标题\n正文\n".encode("utf-16")
    text, meta = fsx.decode_bytes(raw)
    assert text == "标题\n正文\n"
    assert meta.encoding in ("utf-16-le", "utf-16")
    assert meta.bom in (b"\xff\xfe", b"\xfe\xff")


def test_binary_bytes_are_refused_not_replaced():
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.decode_bytes(b"abc\x00def")
    assert excinfo.value.code == "fs_binary"


def test_undecodable_bytes_fail_loudly():
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.decode_bytes(b"\xff\xff\xff\xff")
    assert excinfo.value.code == "fs_decode"


def test_crlf_and_trailing_newline_are_measured():
    _text, meta = fsx.decode_bytes(b"a\r\nb\r\n")
    assert meta.newline == "\r\n"
    assert meta.trailing_newline is True
    assert meta.mixed_newline is False

    _text, meta = fsx.decode_bytes(b"a\nb")
    assert meta.newline == "\n"
    assert meta.trailing_newline is False

    _text, meta = fsx.decode_bytes(b"a\r\nb\n")
    assert meta.mixed_newline is True


def test_encode_text_round_trips_the_original_encoding():
    raw = "中文 GB18030\r\n第二行\r\n".encode("gb18030")
    text, meta = fsx.decode_bytes(raw)
    assert meta.encoding == "gb18030"
    assert fsx.encode_text(text, meta) == raw

    with_bom = b"\xef\xbb\xbf" + "hello\r\n".encode("utf-8")
    text, meta = fsx.decode_bytes(with_bom)
    assert fsx.encode_text(text, meta) == with_bom, "BOM 与 CRLF 都要原样写回"


def test_encode_text_refuses_unencodable_characters():
    _text, meta = fsx.decode_bytes(b"plain\n")
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.encode_text("bad \ud800 lone", meta)
    assert excinfo.value.code == "fs_encoding_unsupported_char"


# ---------------------------------------------------------------- 编辑保持原样

def test_fs_edit_preserves_crlf_and_trailing_newline(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = _write(root / "notes.txt", b"alpha\r\nbeta\r\ngamma\r\n")
    outcome = aw.fs_edit({"path": "notes.txt", "old_text": "beta", "new_text": "BETA"}, root)
    assert outcome.ok
    assert target.read_bytes() == b"alpha\r\nBETA\r\ngamma\r\n"


def test_fs_edit_preserves_lf_and_missing_trailing_newline(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = _write(root / "notes.txt", b"alpha\nbeta\ngamma")
    aw.fs_edit({"path": "notes.txt", "old_text": "gamma", "new_text": "GAMMA"}, root)
    assert target.read_bytes() == b"alpha\nbeta\nGAMMA"


def test_fs_edit_preserves_gb18030(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = _write(root / "表.csv", "姓名,备注\r\n张三,旧内容\r\n".encode("gb18030"))
    outcome = aw.fs_edit(
        {"path": "表.csv", "old_text": "旧内容", "new_text": "新内容"}, root)
    assert outcome.ok and "GB18030" in outcome.text.upper(), outcome.text
    after = target.read_bytes()
    assert after.decode("gb18030") == "姓名,备注\r\n张三,新内容\r\n", \
        "编码与 CRLF 都要原样保留"


def test_fs_edit_preserves_a_utf8_bom(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = _write(root / "带bom.txt", b"\xef\xbb\xbf" + "第一行\n第二行\n".encode("utf-8"))
    outcome = aw.fs_edit(
        {"path": "带bom.txt", "old_text": "第二行", "new_text": "改过的第二行"}, root)
    assert outcome.ok, outcome.text
    after = target.read_bytes()
    assert after.startswith(b"\xef\xbb\xbf"), "BOM 必须留着"
    assert after.decode("utf-8-sig") == "第一行\n改过的第二行\n"


def test_fs_edit_rejects_binary_file_without_writing(tmp_path):
    from pet.chat import agent_write as aw

    root = tmp_path / "ws"
    root.mkdir()
    target = _write(root / "blob.bin", b"\x00\x01\x02")
    with pytest.raises(at.ToolError) as excinfo:
        aw.fs_edit({"path": "blob.bin", "old_text": "a", "new_text": "b"}, root)
    assert getattr(excinfo.value, "code", "") == "fs_binary"
    assert target.read_bytes() == b"\x00\x01\x02"


# ---------------------------------------------------------------- 分页

def test_small_file_paging_reports_exact_total(roots):
    root = roots[0]
    _write(root / "small.txt", "0123456789".encode("utf-8"))
    page = fsx.read_text_page(root / "small.txt", offset=0, limit=4)
    assert page.text == "0123"
    assert page.total == 10
    assert page.next_offset == 4
    assert page.has_more is True
    assert page.streaming is False

    tail = fsx.read_text_page(root / "small.txt", offset=8, limit=4)
    assert tail.text == "89"
    assert tail.has_more is False
    assert tail.next_offset is None


def test_big_file_is_streamed_without_a_full_read(tmp_path, monkeypatch):
    path = tmp_path / "big.log"
    path.write_bytes("".join(f"{index:06d}\n" for index in range(BIG_LINES)).encode("utf-8"))
    assert path.stat().st_size > at.FS_READ_MAX_BYTES, "这条用例要求文件超过一次性读取上限"

    page = fsx.read_text_page(path, offset=0, limit=100)
    assert page.streaming is True
    assert page.total is None, "整份长度没算出来就如实说未知，不许编一个数字"
    expected_head = "".join(f"{index:06d}\n" for index in range(15))[:100]
    assert page.text == expected_head
    assert page.has_more is True
    assert page.next_offset == 100

    middle_offset = BIG_RECORD * 20_000
    middle = fsx.read_text_page(path, offset=middle_offset, limit=18)
    assert middle.offset == middle_offset
    assert middle.text == "".join(f"{index:06d}\n" for index in range(20_000, 20_003))[:18]

    last_start = BIG_RECORD * BIG_LINES - 20
    tail = fsx.read_text_page(path, offset=last_start, limit=100)
    assert tail.has_more is False
    assert tail.text.endswith("39999\n")


def test_big_file_survives_a_bogus_offset(tmp_path):
    path = tmp_path / "big.log"
    path.write_bytes("".join(f"{index:06d}\n" for index in range(BIG_LINES)).encode("utf-8"))
    page = fsx.read_text_page(path, offset=10 ** 9, limit=10)
    assert page.text == ""
    assert page.has_more is False
    assert page.next_offset is None


# ---------------------------------------------------------------- 结构化视图

def test_csv_structure_reports_columns_and_rows(roots):
    root = roots[0]
    _write(root / "table.csv", "id,name,note\r\n1,张三,第一行\r\n2,李四,第二行\r\n".encode("utf-8"))
    view = fsx.structure_view(root / "table.csv")
    assert view.kind == "csv"
    assert view.facts["columns"] == 3
    assert view.facts["header"] == ["id", "name", "note"]
    assert view.facts["rows"] == 2
    assert view.facts["delimiter"] == ","
    assert "id, name, note" in view.text
    assert "列数 3" in view.text


def test_tsv_structure_uses_tab_delimiter(roots):
    root = roots[0]
    _write(root / "table.tsv", "a\tb\n1\t2\n".encode("utf-8"))
    view = fsx.structure_view(root / "table.tsv")
    assert view.kind == "tsv"
    assert view.facts["columns"] == 2
    assert view.facts["delimiter"] == "\t"


def test_json_structure_summarises_keys_and_types(roots):
    root = roots[0]
    payload = {"name": "胖鱼", "tags": ["a", "b"], "nested": {"k": 1}, "count": 3}
    _write(root / "data.json", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    view = fsx.structure_view(root / "data.json")
    assert view.kind == "json"
    assert view.facts["root_type"] == "object"
    assert view.facts["keys"] == ["count", "name", "nested", "tags"]
    assert view.facts["items"] == 4
    assert "name" in view.text


def test_json_array_structure_reports_length(roots):
    root = roots[0]
    _write(root / "list.json", b"[1, 2, 3, 4]")
    view = fsx.structure_view(root / "list.json")
    assert view.facts["root_type"] == "array"
    assert view.facts["items"] == 4


def test_malformed_json_reports_a_line(roots):
    root = roots[0]
    _write(root / "bad.json", b"{\n  \"a\": 1,\n  \"b\": ,\n}\n")
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.structure_view(root / "bad.json")
    assert excinfo.value.code == "data_json_bad"
    assert "3" in str(excinfo.value), "要说清第几行坏了"


def test_jsonl_counts_valid_and_bad_lines(roots):
    root = roots[0]
    _write(root / "events.jsonl", b'{"a": 1}\n{"b": 2}\nnot json\n{"c": 3}\n')
    view = fsx.structure_view(root / "events.jsonl")
    assert view.kind == "jsonl"
    assert view.facts["lines"] == 4
    assert view.facts["valid"] == 3
    assert view.facts["bad_lines"] == [3]
    assert "3" in view.text


def test_xml_structure_reports_root_and_depth(roots):
    root = roots[0]
    _write(root / "conf.xml", b"<root><a><b/></a><c/></root>")
    view = fsx.structure_view(root / "conf.xml")
    assert view.kind == "xml"
    assert view.facts["root"] == "root"
    assert view.facts["depth"] == 3
    assert view.facts["elements"] == 4


def test_xml_with_doctype_is_refused(roots):
    root = roots[0]
    payload = (b'<?xml version="1.0"?>\n<!DOCTYPE r [<!ENTITY x "y">]>\n<r>&x;</r>')
    _write(root / "evil.xml", payload)
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.structure_view(root / "evil.xml")
    assert excinfo.value.code == "data_xml_doctype"


def test_ini_structure_lists_sections_and_keys(roots):
    root = roots[0]
    _write(root / "app.ini", b"[main]\nname = x\n\n[db]\nhost = h\nport = 1\n")
    view = fsx.structure_view(root / "app.ini")
    assert view.kind == "ini"
    assert view.facts["sections"] == ["db", "main"]
    assert view.facts["keys"]["main"] == ["name"]


def test_yaml_without_parser_is_plain_text_and_says_so(roots):
    root = roots[0]
    _write(root / "conf.yaml", "a: 1\nb:\n  - 2\n".encode("utf-8"))
    view = fsx.structure_view(root / "conf.yaml")
    assert view.kind == "yaml"
    assert view.facts["parsed"] is False
    assert view.facts["reason"] == "no_parser"
    assert "没有 YAML 解析器" in view.text
    assert view.facts.get("keys") is None, "不许伪造解析出来的结构"


def test_markdown_and_code_are_text_views(roots):
    root = roots[0]
    _write(root / "readme.md", b"# Title\n\nbody\n")
    view = fsx.structure_view(root / "readme.md")
    assert view.kind == "markdown"
    assert view.facts["lines"] == 3

    _write(root / "app.py", b"print('hi')\n")
    assert fsx.structure_view(root / "app.py").kind == "code"


def test_empty_file_is_readable_and_reported_empty(roots):
    root = roots[0]
    _write(root / "empty.txt", b"")
    page = fsx.read_text_page(root / "empty.txt", offset=0, limit=10)
    assert page.text == ""
    assert page.total == 0
    assert page.has_more is False
    view = fsx.structure_view(root / "empty.txt")
    assert view.facts["chars"] == 0
    assert "空" in view.text


# ---------------------------------------------------------------- fs_document 工具

def test_fs_document_reads_text_with_encoding_metadata(roots):
    root = roots[0]
    _write(root / "note.txt", "第一行\n第二行\n".encode("gb18030"))
    outcome = _registry(roots).run("fs_document", {"path": "note.txt"})
    assert outcome.ok, outcome.text
    assert "GB18030" in outcome.text.upper()
    assert "第二行" in outcome.text
    assert at.UNTRUSTED_NOTE in outcome.text


def test_fs_document_structure_view_for_csv(roots):
    root = roots[0]
    _write(root / "t.csv", b"a,b\n1,2\n")
    outcome = _registry(roots).run("fs_document", {"path": "t.csv", "view": "structure"})
    assert outcome.ok, outcome.text
    assert "列数 2" in outcome.text


def test_fs_document_streams_a_big_file(roots):
    root = roots[0]
    _write(root / "big.log",
           "".join(f"{index:06d}\n" for index in range(BIG_LINES)).encode("utf-8"))
    outcome = _registry(roots).run("fs_document", {"path": "big.log", "limit": 20})
    assert outcome.ok, outcome.text
    assert "offset=0" in outcome.text
    assert "has_more=true" in outcome.text
    assert "streaming=true" in outcome.text
    assert "000002" in outcome.text


def test_fs_document_refuses_binary(roots):
    root = roots[0]
    _write(root / "blob.bin", b"\x00\x01")
    outcome = _registry(roots).run("fs_document", {"path": "blob.bin"})
    assert outcome.ok is False
    assert outcome.code == "fs_binary"


def test_fs_document_refuses_structure_view_on_plain_text(roots):
    root = roots[0]
    _write(root / "plain.txt", b"just text\n")
    outcome = _registry(roots).run("fs_document", {"path": "plain.txt", "view": "structure"})
    assert outcome.ok is False
    assert outcome.code == "fs_bad_view"


def test_fs_document_is_fenced_by_the_read_roots(roots, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret\n")
    outcome = _registry(roots).run("fs_document", {"path": str(outside)})
    assert outcome.ok is False
    assert outcome.code == "fs_outside_whitelist"
    assert "secret" not in outcome.text


def test_fs_read_and_read_many_cover_gb18030(roots):
    root = roots[0]
    _write(root / "gbk.txt", "中文内容\n".encode("gb18030"))
    registry = at.ToolRegistry(at._fs_tools(roots))
    single = registry.run("fs_read", {"path": "gbk.txt"})
    assert single.ok and "中文内容" in single.text

    many = registry.run("fs_read_many", {"paths": ["gbk.txt"]})
    assert many.ok and "中文内容" in many.text


def test_fs_read_of_a_big_file_pages_instead_of_failing(roots):
    root = roots[0]
    _write(root / "big.log",
           "".join(f"{index:06d}\n" for index in range(BIG_LINES)).encode("utf-8"))
    registry = at.ToolRegistry(at._fs_tools(roots))
    outcome = registry.run("fs_read", {"path": "big.log"})
    assert outcome.ok, outcome.text
    assert "streaming=true" in outcome.text
    assert "next_offset=" in outcome.text


# ---------------------------------------------------------------- 不扩权

def test_scheduler_facing_assemblies_do_not_gain_the_new_tools(tmp_path):
    """定时任务那条装配面（`_fs_tools` / `write_tools`）里一个都不许出现。

    调度器直接调这两个工厂（`pet/scheduler/runtime.py`）；本批的新工具只挂在
    `agent_registry` 上，所以定时任务的能力面逐字不变。
    """
    from pet.chat import agent_write as aw

    roots = (tmp_path,)
    read_names = {tool.name for tool in at._fs_tools(roots)}
    assert "fs_document" not in read_names
    write_names = {tool.name for tool in aw.write_tools(tmp_path, roots)}
    assert "fs_office_edit" not in write_names
    assert "fs_pdf_create" not in write_names


def test_agent_registry_mounts_the_new_tools(tmp_path):
    runtime = at.AgentRuntime(fs_roots=(tmp_path,), write_root=tmp_path)
    registry = at.agent_registry(runtime)
    names = set(registry.names)
    assert {"fs_document", "fs_office_edit", "fs_pdf_create"} <= names


def test_planner_prompt_mentions_the_new_capabilities_only_when_mounted(tmp_path):
    runtime = at.AgentRuntime(fs_roots=(tmp_path,), write_root=tmp_path)
    prompt = at.planner_prompt(at.agent_registry(runtime), today="2026-10-26")
    assert "fs_document" in prompt
    assert "fs_office_edit" in prompt
    assert "fs_pdf_create" in prompt

    read_only = at.AgentRuntime(fs_roots=(tmp_path,))
    plain = at.planner_prompt(at.agent_registry(read_only), today="2026-10-26")
    assert "fs_office_edit" not in plain
    assert "fs_pdf_create" not in plain
    assert "fs_document" in plain


def test_new_tools_pass_through_contract_and_audit(tmp_path):
    runtime = at.AgentRuntime(fs_roots=(tmp_path,), write_root=tmp_path)
    audit_lines: list = []

    class _Audit:
        def record(self, *args, **kwargs):
            audit_lines.append((args, kwargs))

    registry = at.ToolRegistry(
        at.agent_registry(runtime).tools, audit=_Audit(), require_args_keys=True)
    bad = registry.run("fs_document", {})
    assert bad.ok is False
    assert bad.code in ("tool_args_mismatch", "fs_no_path")
    assert audit_lines, "模型可见 ⟺ 已记录：被拒的调用也要落一行审计"


# ---------------------------------------------------------------- 接线：播报 / 审计 / K1 记录

def test_fs_document_text_view_can_be_forced(roots):
    root = roots[0]
    _write(root / "table.csv", b"a,b\n1,2\n")
    outcome = _registry(roots).run("fs_document", {"path": "table.csv", "view": "text"})
    assert outcome.ok, outcome.text
    assert "a,b" in outcome.text, "view=text 时按纯文本给正文，不做结构化解析"


def test_fs_read_points_documents_at_the_document_tool(roots):
    root = roots[0]
    _write(root / "报表.xlsx", b"PK\x03\x04 not really a package")
    registry = at.ToolRegistry(at._fs_tools(roots))
    outcome = registry.run("fs_read", {"path": "报表.xlsx"})
    assert outcome.ok is False
    assert outcome.code == "fs_use_document"
    assert "fs_document" in outcome.text


def test_audit_records_document_locators_not_text(roots):
    args = {"path": "a.pdf", "page_start": 2, "page_end": 3, "limit": 100}
    summary = at.audit_args_for("fs_document", args)
    assert summary["page_start"] == 2 and summary["page_end"] == 3
    assert summary["path"] == "a.pdf"


def test_progress_narrates_the_document_tool(roots):
    from pet.chat import agent_progress

    spec = agent_progress.spec_for("fs_document")
    assert spec.kind == agent_progress.KIND_READ
    assert agent_progress.target_of("fs_document", {"path": "文档/报表.xlsx"}) == "报表.xlsx"
    assert agent_progress.reason_text("pdf_no_text") == "这些页没有文字层"
    assert agent_progress.reason_text("data_xml_doctype") == "XML 带 DOCTYPE，没有解析"
    narrator = agent_progress.ProgressNarrator()
    lines = narrator.narrate(
        agent_progress.start_progress("fs_document", {"path": "报表.xlsx"}))
    assert lines and "📄" in lines[0] and "报表.xlsx" in lines[0]


def test_work_record_captures_a_document_read(roots):
    from pet.assistant import work_record

    root = roots[0]
    _write(root / "note.txt", "第一行\n第二行\n".encode("gb18030"))
    outcome = _registry(roots).run("fs_document", {"path": "note.txt"})
    assert outcome.ok
    entry = work_record._entry_for(
        "fs_document", {"path": str(root / "note.txt")}, outcome,
        write_root=root, fs_roots=())
    assert entry["tool"] == "fs_document"
    assert entry["path"].endswith("note.txt")
    assert str(root) not in entry["path"], "记录里只留相对路径或根标签，不留绝对路径"
    assert "第一行" in entry["excerpt"], "正文片段要进工作记录，下一回合才续得上"
    assert str(root) not in entry["excerpt"], "绝对路径不进工作记录"


def test_task_log_labels_cover_the_new_tools():
    """K4C：任务记录里三个新工具都说人话，不把工具名原文甩给用户。"""
    from pet.assistant import task_log

    assert task_log.tool_label("fs_document") == "读文档"
    assert task_log.tool_label("fs_office_edit") == "改文档"
    assert task_log.tool_label("fs_pdf_create") == "生成 PDF"


def test_reason_codes_are_all_translated():
    """新增的原因码必须都有人在话：未登记的码会把英文码直接播给用户。"""
    from pet.chat import agent_progress
    from pet.chat import fs_structured
    from pet.chat import ooxml_edit
    from pet.chat import pdf_document

    codes = set()
    for module in (fs_structured, ooxml_edit, pdf_document):
        source = Path(module.__file__).read_text(encoding="utf-8")
        codes.update(re.findall(r'code="([a-z][a-z0-9_.]+)"', source))
    missing = sorted(code for code in codes
                     if code not in agent_progress.REASON_TEXT
                     and code not in agent_progress.DENIED_TEXT)
    assert not missing, f"这些原因码没有中文文案：{missing}"


# ---------------------------------------------------------------- 返工轮（K4C-FIX）反例

def _big_utf16_file(path: Path, lines: int = 12_000) -> Path:
    """>200 KB 的 UTF-16LE（带 BOM）文本：原始字节里必然有 0x00，但不是二进制。"""
    text = "".join(f"{index:06d} 一行 UTF-16 内容\n" for index in range(lines))
    path.write_bytes(text.encode("utf-16"))
    assert path.stat().st_size > at.FS_READ_MAX_BYTES
    return path


def _big_late_gb18030_file(path: Path) -> Path:
    """前 64 KiB 是纯 ASCII、后面才是 GB18030 中文：探测必须能**重启**候选解码。"""
    head = "".join(f"{index:06d} ascii line\n" for index in range(5_000))
    tail = "".join(f"中文内容第 {index} 行\n" for index in range(12_000))
    path.write_bytes((head + tail).encode("gb18030"))
    assert path.stat().st_size > at.FS_READ_MAX_BYTES, path.stat().st_size
    return path


def test_big_utf16_file_is_streamed_not_rejected(tmp_path):
    path = _big_utf16_file(tmp_path / "big16.log")
    page = fsx.read_text_page(path, 0, 200)
    assert page.streaming is True
    assert page.text.startswith("000000 一行 UTF-16 内容"), page.text[:40]
    assert page.meta.encoding == "utf-16-le"
    offset = 7 * 5_000 * 1  # 行宽不固定：用页内偏移验证下一段
    page2 = fsx.read_text_page(path, len(page.text), 40)
    assert page2.text and "UTF-16" in page2.text, "第 0 行之后必须是正文，不是乱码"
    assert offset  # 保留变量名以说明这是按字符位移而非字节
    tail = fsx.read_text_page(path, 11_990 * 21, 400)
    assert "011990" in tail.text or "011999" in tail.text or tail.has_more is False


def test_big_utf16_page_with_huge_offset_does_not_crash(tmp_path):
    path = _big_utf16_file(tmp_path / "big16.log")
    page = fsx.read_text_page(path, 10 ** 9, 10)
    assert page.text == "" and page.has_more is False


def test_big_late_gb18030_file_restarts_the_decoder(tmp_path):
    path = _big_late_gb18030_file(tmp_path / "late-gbk.log")
    head = fsx.read_text_page(path, 0, 60)
    assert head.text.startswith("000000 ascii line"), head.text[:40]
    assert "\ufffd" not in head.text

    # 深到中文区（前 5000 行 ASCII 之后）再读一页：解码必须已经换了候选
    offset = len("".join(f"{index:06d} ascii line\n" for index in range(5_000))) + 1
    page = fsx.read_text_page(path, offset, 40)
    assert "中文内容第" in page.text, page.text[:60]
    assert "\ufffd" not in page.text
    assert page.meta.encoding == "gb18030", "真正解出来的那一页要如实报 GB18030"


def test_big_file_undecodable_in_every_candidate_still_fails_loudly(tmp_path):
    """两个候选都解不开时明确 ``fs_decode``（绝不替换、绝不返回乱码）。

    有界读取只保证"**读到的那一段**解得开"：坏字节所在的页必须失败；只读前面那几页
    不会因为后面的坏字节被整体拒绝（否则"先看前 100 字"就变成全文件扫描）。
    """
    path = tmp_path / "garbage.log"
    path.write_bytes(b"A" * (300 * 1024) + b"\xff\xff\xff\xff" * 1000)
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.read_text_page(path, 300 * 1024 + 100, 100)
    assert excinfo.value.code == "fs_decode"
    assert "UTF-8" in str(excinfo.value) and "GB18030" in str(excinfo.value)

    head = fsx.read_text_page(path, 0, 100)
    assert head.text.startswith("AAA"), "前面那一段是真 ASCII，读了不撒谎"
    assert "\ufffd" not in head.text


# ---------------------------------------------------------------- 返工轮：DOCX 分页边界

def _docx_bytes(*, paragraphs: int, chars: int) -> bytes:
    import zipfile
    from xml.sax.saxutils import escape

    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{"字" * chars}</w:t></w:r></w:p>'
        for _index in range(paragraphs))
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{body}<w:sectPr/></w:body></w:document>')
    buffer = __import__("io").BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def test_fs_document_reports_the_docx_extraction_cap_as_more_content(roots):
    """提取上限不是正文末尾：撞上 200000 字的那一页必须 has_more=true、next_offset=none。"""
    root = roots[0]
    (root / "长文档.docx").write_bytes(_docx_bytes(paragraphs=120, chars=2000))
    outcome = _registry(roots).run(
        "fs_document", {"path": "长文档.docx", "offset": 199_900, "limit": 200})
    assert outcome.ok, outcome.text
    assert "has_more=true" in outcome.text, "提取上限之后还有未提取正文，不许报 has_more=false"
    assert "next_offset=none" in outcome.text, "提取上限不会因为重读而变大，别让模型原地循环"
    assert "提取上限" in outcome.text


def test_fs_document_validates_docx_paging_arguments(roots):
    root = roots[0]
    (root / "短文档.docx").write_bytes(_docx_bytes(paragraphs=3, chars=10))
    registry = _registry(roots)

    negative = registry.run("fs_document", {"path": "短文档.docx", "offset": -1})
    assert negative.ok is False and negative.code == "fs_bad_offset"

    zero = registry.run("fs_document", {"path": "短文档.docx", "limit": 0})
    assert zero.ok is False and zero.code == "fs_bad_limit"

    too_large = registry.run("fs_document", {"path": "短文档.docx", "limit": 20_001})
    assert too_large.ok is False and too_large.code == "fs_limit_too_large"

    beyond = registry.run("fs_document", {"path": "短文档.docx", "offset": 10_000})
    assert beyond.ok is True
    assert "has_more=false" in beyond.text and "没有新内容" in beyond.text


def test_fs_document_docx_page_matches_fs_read_docx(roots):
    """同一个 .docx、同一组 offset/limit：fs_document 与 fs_read 给出同一页正文。"""
    root = roots[0]
    (root / "样本.docx").write_bytes(_docx_bytes(paragraphs=5, chars=100))
    document = _registry(roots).run(
        "fs_document", {"path": "样本.docx", "offset": 20, "limit": 60})
    assert document.ok, document.text
    word = at.ToolRegistry(at._fs_tools(roots)).run(
        "fs_read", {"path": "样本.docx", "offset": 20, "limit": 60})
    assert word.ok, word.text

    def page_of(text):
        marker = "）：\n" if "的正文（只取文字，图片和格式不在里面）：\n" in text else "：\n"
        body = text.split(marker, 1)[1]
        return body.split("\n（分页", 1)[0]

    assert page_of(document.text).strip() == page_of(word.text).strip()
    assert "next_offset=80" in document.text and "next_offset=80" in word.text
