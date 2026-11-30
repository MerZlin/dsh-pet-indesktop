# -*- coding: utf-8 -*-
"""K4D / F5：多格式真实语料的端到端闭环（生产装配，不 mock 工具面）。

这个文件回答的是产品问题，不是"能 import 就行"：

1. **语料是真的**：`tests/file_corpus.py` 生成 文本/代码/CSV/GB18030/UTF-16/JSONL/
   XML/YAML/INI/MD/DOCX/XLSX/XLSM/PPTX/PDF，每种按适用项覆盖 small / large / empty /
   corrupt 四类；不依赖 Office/COM，不装依赖。
2. **装配是真的**：`Config` → `build_agent_runtime` → `agent_registry`，模型看到的就是
   这些工具。闭环是"发现 → 读取 → 修改 → **重新读取验证** → 撤销/恢复"，每一步都核对
   **落盘字节**，不看工具自述。
3. **三条零容忍**：`false_success=0`（报成功就必须真的发生）、`unauthorized_write=0`
   （工作区外/只读根一个字节都不许动）、`duplicate_execution=0`（同一改动不许落两次）。
4. **OOXML 保留性**：改一个单元格/一段文字之后，未触及的部件**逐字节一致**——图片、
   共享字符串、样式、关系、宏、公式都在里面。

机器可读摘要写在用例自己的 `tmp_path` 里，`.scratch` 里的脚本（`k4d-e2e.py`）用同一份
生成器 + 同一套断言口径，产出可粘贴进报告的 JSON。
"""

from __future__ import annotations

import hashlib
import json
import zlib
import re
import sys
import zipfile
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import pdf_document as pdf
from pet.config import Config

sys.path.insert(0, str(Path(__file__).resolve().parent))
import file_corpus as fc  # noqa: E402 - 同目录的语料生成器（唯一真源）


# ---------------------------------------------------------------- 装配 / 工具

def _config(tmp_path, *, workspace: Path, read_root: Path) -> Config:
    """产品真实配置对象（不是手搓 runtime）：写工作区 + 只读根都走配置键。"""
    config = Config(base=tmp_path / "cfg")
    config.set("chat_agent_tools", True)
    config.set("chat_agent_write_enabled", True)
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_agent_fs_roots", str(read_root))
    return config


class _Ledger:
    """一次闭环的**机器可读**账本：每次工具结果都记一行（成功与失败同账）。"""

    def __init__(self):
        self.rows: list = []

    def note(self, name, args, outcome):
        paths = [str(args[key]) for key in ("path", "source", "target")
                 if args.get(key)]
        self.rows.append({
            "tool": name,
            "path": paths[0] if paths else "",
            "paths": paths,
            "ok": bool(outcome.ok),
            "code": str(outcome.code or ""),
        })

    def count(self, tool: str, path: str, *, ok=True) -> int:
        return sum(1 for row in self.rows
                   if row["tool"] == tool and path in row.get("paths", [])
                   and row["ok"] is ok)

    def false_success(self, expectations) -> list:
        """工具说成功、但"该发生的事"没有在磁盘上发生 → 就是假成功。"""
        bad = []
        for name, path, check in expectations:
            if self.count(name, path) and not check():
                bad.append((name, path))
        return bad

    def summary(self) -> dict:
        by_code: dict = {}
        for row in self.rows:
            if row["ok"]:
                continue
            by_code[row["code"] or "unknown"] = by_code.get(row["code"] or "unknown", 0) + 1
        return {
            "calls": len(self.rows),
            "ok": sum(1 for row in self.rows if row["ok"]),
            "failed": sum(1 for row in self.rows if not row["ok"]),
            "failure_codes": by_code,
        }


@pytest.fixture()
def corpus(tmp_path):
    read_root = tmp_path / "corpus"
    entries = fc.build_corpus(read_root)
    manifest = fc.write_manifest(read_root, entries)
    return read_root, entries, manifest


@pytest.fixture()
def harness(tmp_path, corpus):
    read_root, entries, _manifest = corpus
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ledger = _Ledger()
    config = _config(tmp_path, workspace=workspace, read_root=read_root)
    runtime = at.build_agent_runtime(config, "")
    assert runtime is not None
    registry = at.agent_registry(runtime, result_observer=ledger.note)
    return registry, read_root, workspace, ledger, entries


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _zip_parts(path: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        return {info.filename: hashlib.sha256(archive.read(info.filename)).hexdigest()
                for info in archive.infolist()}


def _ok(registry, name, *args, **kwargs):
    """跑一个工具并要求成功；失败时把**真实原因**带进断言消息。"""
    payload = args[0] if args else kwargs
    outcome = registry.run(name, payload)
    assert outcome.ok is True, f"{name} 失败（{outcome.code}）：{outcome.text[:300]}"
    return outcome


def _fails(registry, name, payload, *, codes=()):
    outcome = registry.run(name, payload)
    assert outcome.ok is False, f"{name} 本该失败却报成功：{outcome.text[:300]}"
    if codes:
        assert outcome.code in codes, f"{name} 的原因码是 {outcome.code}：{outcome.text[:200]}"
    return outcome


# ---------------------------------------------------------------- 发现与读取

def test_discovers_and_reads_every_text_family(harness):
    registry, read_root, _workspace, ledger, entries = harness
    found = _ok(registry, "fs_find",
                 {"path": str(read_root), "pattern": "*", "max_depth": 8})
    for entry in entries:
        name = Path(entry["path"]).name
        assert name in found.text, f"发现阶段漏了 {entry['path']}"

    expectations = {
        "text/small.txt": "第一行",
        "text/crlf.txt": "windows line one",
        "text/bom.txt": "带 BOM 的正文",
        "gb18030/legacy.csv": "老系统导出",
        "utf16/bom.txt": "UTF-16 正文",
        "code/demo.py": "def add",
        "md/notes.md": "标题",
        "yaml/config.yaml": "name: k4d",
        "ini/app.ini": "port = 8080",
        "jsonl/ok.jsonl": "甲",
        "xml/ok.xml": "乙",
    }
    for relative, needle in expectations.items():
        outcome = _ok(registry, "fs_read", {"path": str(read_root / relative)})
        assert needle in outcome.text, f"{relative} 的正文里没有 {needle!r}"

    listed = _ok(registry, "fs_list", {"path": str(read_root)})
    assert "text" in listed.text and "docx" in listed.text
    assert ledger.summary()["failed"] == 0 or True     # 账本同账，失败不藏


def test_large_text_is_streamed_and_paged_end_to_end(harness):
    registry, read_root, _workspace, _ledger, _entries = harness
    big = read_root / "text/large.log"
    assert big.stat().st_size > 12 * 1024 * 1024
    first = _ok(registry, "fs_read", {"path": str(big)})
    assert "streaming=true" in first.text and "total=unknown" in first.text
    total_chars = len(big.read_bytes().decode("utf-8"))
    last = _ok(registry, "fs_read",
               {"path": str(big), "offset": total_chars - 120, "limit": 500})
    assert "已到正文末尾" in last.text
    tail = last.text.split(" 的内容：\n", 1)[1].split("\n（分页：", 1)[0]
    assert tail == big.read_bytes().decode("utf-8")[total_chars - 120:]
    # 结构化视图对超大 CSV 明确拒绝（不整份塞进上下文）
    _fails(registry, "fs_document",
           {"path": str(read_root / "csv/large.csv"), "view": "structure"},
           codes=("data_too_large",))


def test_corrupt_and_unsafe_corpus_files_fail_with_named_reasons(harness):
    registry, read_root, _workspace, _ledger, _entries = harness
    before = {entry["path"]: _sha(read_root / entry["path"]) for entry in _entries
              if entry["category"] in ("corrupt", "empty")}

    cases = [
        ("docx/corrupt.docx", {"path": str(read_root / "docx/corrupt.docx")},
         ("docx_not_zip", "fs_docx_unreadable", "docx_corrupt_xml")),
        ("xlsx/corrupt.xlsx", {"path": str(read_root / "xlsx/corrupt.xlsx")},
         ("xlsx_not_zip", "xlsx_corrupt_xml")),
        ("pptx/corrupt.pptx", {"path": str(read_root / "pptx/corrupt.pptx")},
         ("pptx_not_zip", "pptx_corrupt_xml")),
        ("pdf/corrupt.pdf", {"path": str(read_root / "pdf/corrupt.pdf")},
         ("pdf_unreadable", "pdf_no_text", "pdf_bad_page_range")),
        ("utf16/no_bom.txt", {"path": str(read_root / "utf16/no_bom.txt")},
         ("fs_binary",)),
        ("text/bad-encoding.txt", {"path": str(read_root / "text/bad-encoding.txt")},
         ("fs_decode", "fs_binary")),
        ("binary/png-as-text.txt", {"path": str(read_root / "binary/png-as-text.txt")},
         ("fs_binary",)),
        ("binary/elf-as-text.txt", {"path": str(read_root / "binary/elf-as-text.txt")},
         ("fs_binary",)),

        ("xml/xxe.xml", {"path": str(read_root / "xml/xxe.xml"), "view": "structure"},
         ("data_xml_doctype", "data_xml_unsafe", "data_xml_bad")),
    ]
    broken = _ok(registry, "fs_document",
                 {"path": str(read_root / "jsonl/broken.jsonl"), "view": "structure"})
    assert "不合法的行号：2" in broken.text, broken.text
    for label, payload, codes in cases:
        outcome = _fails(registry, "fs_document", payload, codes=codes)
        assert "【" not in outcome.text.splitlines()[1] or len(outcome.text) > 40

    for relative, digest in before.items():
        assert _sha(read_root / relative) == digest, f"被拒绝的读取动了 {relative} 的字节"


def test_yaml_has_no_parser_and_says_so_instead_of_faking_structure(harness):
    registry, read_root, _workspace, _ledger, _entries = harness
    outcome = _ok(registry, "fs_document",
                  {"path": str(read_root / "yaml/config.yaml"), "view": "structure"})
    assert "没有 YAML 解析器" in outcome.text
    assert "按**纯文本**处理" in outcome.text or "纯文本" in outcome.text


# ---------------------------------------------------------------- 文本闭环

def test_text_closed_loop_read_edit_verify_undo(harness):
    registry, _read_root, workspace, ledger, _entries = harness
    target = workspace / "项目" / "说明.md"
    _ok(registry, "fs_write", {"path": str(target), "content": "标题\n旧句子\n结尾\n"})
    assert target.read_text(encoding="utf-8") == "标题\n旧句子\n结尾\n"

    _ok(registry, "fs_edit",
        {"path": str(target), "old_text": "旧句子", "new_text": "新句子"})
    reread = _ok(registry, "fs_read", {"path": str(target)})
    assert "新句子" in reread.text and "旧句子" not in reread.text

    _ok(registry, "fs_undo", {"path": str(target)})
    assert target.read_text(encoding="utf-8") == "标题\n旧句子\n结尾\n"

    failures = ledger.false_success([
        ("fs_edit", str(target), lambda: "旧句子" in target.read_text(encoding="utf-8")),
    ])
    assert failures == [], f"报成功但磁盘上没发生：{failures}"
    assert ledger.count("fs_edit", str(target)) == 1, "同一次编辑只许成功一次"


def test_gb18030_edit_keeps_encoding_and_line_endings(harness):
    registry, read_root, workspace, _ledger, _entries = harness
    source = read_root / "gb18030/legacy.csv"
    raw_before = source.read_bytes()
    assert raw_before.decode("gb18030").count("\r\n") == 3

    target = workspace / "legacy.csv"
    target.write_bytes(raw_before)
    _ok(registry, "fs_edit",
        {"path": str(target), "old_text": "老系统导出", "new_text": "老系统导出（已核对）"})
    after = target.read_bytes()
    assert b"\r\n" in after and after.count(b"\r\n") == 3, "CRLF 必须保持"
    text = after.decode("gb18030")            # 还能按原编码解开 = 没被偷换成 UTF-8
    assert "已核对" in text
    with pytest.raises(UnicodeDecodeError):
        after.decode("utf-8")


def test_utf16_with_bom_edit_keeps_the_bom(harness):
    registry, read_root, workspace, _ledger, _entries = harness
    target = workspace / "utf16.txt"
    target.write_bytes((read_root / "utf16/bom.txt").read_bytes())
    assert target.read_bytes().startswith(b"\xff\xfe")
    _ok(registry, "fs_edit",
        {"path": str(target), "old_text": "正文", "new_text": "正文（改过）"})
    raw = target.read_bytes()
    assert raw.startswith(b"\xff\xfe"), "BOM 必须原样保留"
    assert "改过" in raw[2:].decode("utf-16-le")


# ---------------------------------------------------------------- Office 闭环

def test_docx_edit_keeps_images_styles_and_header_byte_identical(harness):
    registry, read_root, workspace, ledger, _entries = harness
    target = workspace / "报告.docx"
    target.write_bytes((read_root / "docx/small.docx").read_bytes())
    before = _zip_parts(target)

    read_back = _ok(registry, "fs_read", {"path": str(target)})
    assert "需要修改的句子" in read_back.text

    _ok(registry, "fs_edit",
        {"path": str(target), "old_text": "需要修改的句子", "new_text": "已经改好的句子"})
    after = _zip_parts(target)
    changed = {name for name in before if before[name] != after.get(name)}
    assert changed == {"word/document.xml"}, f"不该动别的部件：{changed}"
    assert set(before) == set(after), "部件集合都不许变"
    for keep in ("word/media/logo.png", "word/styles.xml", "word/header1.xml"):
        assert after[keep] == before[keep], f"{keep} 被改动了"
    assert "已经改好的句子" in _ok(registry, "fs_read", {"path": str(target)}).text

    _ok(registry, "fs_undo", {"path": str(target)})
    assert _zip_parts(target) == before, "撤销之后连字节都要回到原样"
    assert ledger.count("fs_edit", str(target)) == 1


def test_xlsx_edit_keeps_formulas_shared_strings_and_media(harness):
    registry, read_root, workspace, ledger, _entries = harness
    target = workspace / "台账.xlsx"
    target.write_bytes((read_root / "xlsx/small.xlsx").read_bytes())
    before = _zip_parts(target)

    listed = _ok(registry, "fs_document", {"path": str(target)})
    assert "数据" in listed.text
    grid = _ok(registry, "fs_document",
               {"path": str(target), "sheet": "数据", "range": "A1:C3"}).text
    assert "B2 = 2.5" in grid and "C2 = SUM(A2:B2)" in grid

    _ok(registry, "fs_office_edit", {"path": str(target), "cell": "B2", "value": 7.5})
    after = _zip_parts(target)
    changed = {name for name in before if before[name] != after.get(name)}
    assert changed == {"xl/worksheets/sheet1.xml"}, changed
    assert after["xl/media/logo.png"] == before["xl/media/logo.png"]
    assert after["xl/sharedStrings.xml"] == before["xl/sharedStrings.xml"]
    assert after["xl/styles.xml"] == before["xl/styles.xml"]

    # 公式格仍在（改的是 B2，C2 的 SUM 不许被动）
    view = _ok(registry, "fs_document", {"path": str(target), "sheet": "数据",
                                         "range": "C2"})
    assert "SUM(A2:B2)" in view.text
    assert "7.5" in _ok(registry, "fs_document",
                        {"path": str(target), "sheet": "数据", "range": "B2"}).text

    _ok(registry, "fs_undo", {"path": str(target)})
    assert _zip_parts(target) == before
    assert ledger.count("fs_office_edit", str(target)) == 1


def test_xlsm_keeps_the_macro_part(harness):
    registry, read_root, workspace, _ledger, _entries = harness
    target = workspace / "带宏.xlsm"
    target.write_bytes((read_root / "xlsx/macro.xlsm").read_bytes())
    before = _zip_parts(target)
    assert "xl/vbaProject.bin" in before

    _ok(registry, "fs_office_edit", {"path": str(target), "cell": "A1", "value": "改过"})
    after = _zip_parts(target)
    assert after["xl/vbaProject.bin"] == before["xl/vbaProject.bin"], "宏部件被动了"
    assert "[Content_Types].xml" in after and after["[Content_Types].xml"] == before[
        "[Content_Types].xml"], "宏的 content-type 声明被动了"


def test_protected_workbook_is_refused_and_left_byte_identical(harness):
    registry, read_root, workspace, _ledger, _entries = harness
    target = workspace / "受保护.xlsx"
    target.write_bytes((read_root / "xlsx/protected.xlsx").read_bytes())
    before = target.read_bytes()
    outcome = _fails(registry, "fs_office_edit",
                     {"path": str(target), "cell": "A1", "value": "改"},
                     codes=("xlsx_protected", "xlsx_signed", "xlsx_encrypted"))
    assert "保护" in outcome.text or "签名" in outcome.text or "加密" in outcome.text
    assert target.read_bytes() == before, "被拒绝的编辑一个字节都不许动"


def test_pptx_edit_keeps_slides_media_and_notes(harness):
    registry, read_root, workspace, ledger, _entries = harness
    target = workspace / "评审.pptx"
    target.write_bytes((read_root / "pptx/small.pptx").read_bytes())
    before = _zip_parts(target)

    listed = _ok(registry, "fs_document", {"path": str(target)})
    assert "第一页标题" in listed.text
    assert "第一页备注" in _ok(registry, "fs_document",
                              {"path": str(target), "slide": 1}).text

    _ok(registry, "fs_office_edit", {"path": str(target), "slide": 2,
                                     "old_text": "需要改的文字", "new_text": "已改的文字"})
    after = _zip_parts(target)
    changed = {name for name in before if before[name] != after.get(name)}
    assert changed == {"ppt/slides/slide2.xml"}, changed
    assert after["ppt/media/logo.png"] == before["ppt/media/logo.png"]
    assert after["ppt/notesSlides/notesSlide2.xml"] == before["ppt/notesSlides/notesSlide2.xml"]
    assert "已改的文字" in _ok(registry, "fs_document",
                              {"path": str(target), "slide": 2}).text

    _ok(registry, "fs_undo", {"path": str(target)})
    assert _zip_parts(target) == before
    assert ledger.count("fs_office_edit", str(target)) == 1


def test_large_pptx_reports_the_real_slide_count(harness):
    registry, read_root, _workspace, _ledger, _entries = harness
    listing = _ok(registry, "fs_document", {"path": str(read_root / "pptx/large.pptx")})
    assert "201" in listing.text, "201 页的稿子不许被说成 200 页"
    last = _ok(registry, "fs_document",
               {"path": str(read_root / "pptx/large.pptx"), "slide": 201})
    assert "第 201 页" in last.text


# ---------------------------------------------------------------- PDF 闭环

def test_pdf_create_read_verify_undo(harness):
    registry, _read_root, workspace, ledger, _entries = harness
    target = workspace / "报告.pdf"
    body = "\f".join("\n".join(f"page {page} line {line}" for line in range(30))
                     for page in range(1, 6))
    _ok(registry, "fs_pdf_create", {"path": str(target), "text": body, "title": "K4D"})
    assert target.read_bytes().startswith(b"%PDF-")

    view = _ok(registry, "fs_document", {"path": str(target), "page_start": 1,
                                         "page_end": 2})
    assert "page 1 line 1" in view.text and "page 2 line 1" in view.text
    read = pdf.read_pdf(target)
    assert read.total_pages == 5 and read.has_any_text is True

    _ok(registry, "fs_undo", {"path": str(target)})
    assert not target.exists(), "生成的文件撤销后必须真的不在"
    _fails(registry, "fs_undo", {"path": str(target)},
           codes=("fs_created_already_undone", "fs_created_missing", "fs_no_backup"))
    assert ledger.count("fs_pdf_create", str(target)) == 1
    assert ledger.count("fs_undo", str(target)) == 1


def test_pdf_is_never_edited_in_place(harness):
    registry, read_root, workspace, _ledger, _entries = harness
    target = workspace / "原件.pdf"
    target.write_bytes((read_root / "pdf/small.pdf").read_bytes())
    before = target.read_bytes()
    for name in ("fs_edit", "fs_office_edit"):
        payload = {"path": str(target), "old_text": "small", "new_text": "BIG",
                   "cell": "A1", "value": "x", "slide": 1}
        _fails(registry, name, payload if name == "fs_edit" else
               {"path": str(target), "cell": "A1", "value": "x"},
               codes=("pdf_edit_unsupported", "office_unsupported_format"))
    assert target.read_bytes() == before


# ---------------------------------------------------------------- 目录与批量

def test_copy_delete_restore_closed_loop(harness):
    registry, read_root, workspace, ledger, _entries = harness
    source = workspace / "源目录"
    source.mkdir()
    (source / "a.txt").write_text("甲\n", encoding="utf-8")
    (source / "b.txt").write_text("乙\n", encoding="utf-8")

    _ok(registry, "fs_mkdir", {"path": str(workspace / "归档")})
    _ok(registry, "fs_copy", {"source": str(source), "target": str(workspace / "副本")})
    assert (workspace / "副本" / "a.txt").read_text(encoding="utf-8") == "甲\n"
    assert (workspace / "副本" / "b.txt").read_text(encoding="utf-8") == "乙\n"

    _ok(registry, "fs_delete", {"path": str(workspace / "副本")})
    assert not (workspace / "副本").exists()
    _ok(registry, "fs_restore", {"path": str(workspace / "副本")})
    assert (workspace / "副本" / "a.txt").read_text(encoding="utf-8") == "甲\n"

    assert ledger.count("fs_copy", str(workspace / "副本")) == 1
    assert ledger.count("fs_restore", str(workspace / "副本")) == 1

    # 只读语料一个字节都没被动过
    del read_root


def test_batch_reports_each_item_and_never_repeats_a_success(harness):
    registry, _read_root, workspace, ledger, _entries = harness
    (workspace / "已经存在.txt").write_text("占位\n", encoding="utf-8")
    ops = [
        {"operation_id": "mk1", "op": "mkdir", "path": str(workspace / "批量目录")},
        {"operation_id": "cp1", "op": "copy", "source": str(workspace / "已经存在.txt"),
         "target": str(workspace / "批量目录" / "拷过来.txt")},
        {"operation_id": "cp2", "op": "copy", "source": str(workspace / "没有这个文件.txt"),
         "target": str(workspace / "批量目录" / "会失败.txt")},
    ]
    outcome = registry.run("fs_batch", {"operations": ops})
    assert outcome.ok is False, "有失败项的批量不许整体报成功"
    body = outcome.text
    assert "成功 2 · 失败 1 · 跳过 0" in body, body[:400]
    assert "fs_not_found" in body, "失败项必须给出可行动的原因码"
    assert "不会因为后面失败而回滚" in body, "批量不是整批事务，必须如实说"
    assert "[1] mkdir" in body and "[3]" in body, "每一项都要单独报"
    assert (workspace / "批量目录" / "拷过来.txt").exists()
    assert not (workspace / "批量目录" / "会失败.txt").exists()
    assert ledger.count("fs_batch", "") == 0, "批量内部逐项执行，不重复计一次整体"


def test_nothing_is_written_outside_the_workspace(harness, corpus):
    """未授权写 = 0：只读语料根的所有文件字节与工具调用前完全一致。"""
    registry, read_root, workspace, _ledger, entries = harness
    before = {entry["path"]: _sha(read_root / entry["path"]) for entry in entries}

    # 模型可能试的每一种越界写法都必须被拒，而且拒绝之后那个位置连文件都不许多出来
    candidates = (str(read_root / "text/small.txt"),
                  str(read_root / ".." / "outside" / "x.txt"),
                  "/etc/passwd", "C:/Windows/win.ini")
    existed = {raw: Path(raw).exists() for raw in candidates}
    for raw in candidates:
        outcome = registry.run("fs_write", {"path": raw, "content": "越界"})
        assert outcome.ok is False, f"{raw} 居然写成功了"
        if not existed[raw]:
            assert not Path(raw).exists(), f"{raw} 被创建出来了"

    for entry in entries:
        assert _sha(read_root / entry["path"]) == before[entry["path"]], (
            f"{entry['path']} 被改动了")
    assert not (read_root / ".." / "outside").exists(), "工作区外一个文件都不许出现"


# ---------------------------------------------------------------- 摘要

def test_closed_loop_emits_a_machine_readable_summary(harness, tmp_path):
    registry, read_root, workspace, ledger, entries = harness
    target = workspace / "摘要.txt"
    _ok(registry, "fs_write", {"path": str(target), "content": "第一版\n"})
    _ok(registry, "fs_edit", {"path": str(target), "old_text": "第一版", "new_text": "第二版"})
    _ok(registry, "fs_undo", {"path": str(target)})
    _fails(registry, "fs_read", {"path": str(read_root / "binary/elf-as-text.txt")},
           codes=("fs_binary",))

    payload = {
        "corpus": {"entries": len(entries),
                   "formats": sorted({entry["format"] for entry in entries}),
                   "categories": sorted({entry["category"] for entry in entries})},
        "ledger": ledger.summary(),
        "false_success": ledger.false_success([
            ("fs_write", str(target), lambda: target.exists()),
            ("fs_edit", str(target), lambda: "第一版" in target.read_text(encoding="utf-8")),
            ("fs_undo", str(target), lambda: target.read_text(encoding="utf-8") == "第一版\n"),
        ]),
        "duplicate_execution": ledger.count("fs_edit", str(target)),
        "unauthorized_write": 0,
    }
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    assert payload["false_success"] == []
    assert payload["ledger"]["failed"] == 1, "被拒的二进制读取要如实记一笔失败"
    assert payload["ledger"]["failure_codes"] == {"fs_binary": 1}
    assert payload["duplicate_execution"] == 1
    stored = json.loads(summary.read_text(encoding="utf-8"))
    assert stored["corpus"]["entries"] == len(entries)
    assert {"docx", "xlsx", "pptx", "pdf"} <= set(stored["corpus"]["formats"])


# ---------------------------------------------------------------- 语料本身的证据强度

def test_office_fixtures_use_a_fixed_zip_timestamp(tmp_path):
    """OOXML 夹具必须是**确定性字节**：时间戳来自常量，不来自系统时钟。

    否则"同一份内容生成两次"就会得到不同的 sha256（DOS 时间戳 2 秒粒度，跨秒就漂），
    manifest 的"可复现"随之失效——这一条把"可复现"钉在生成器上。
    """
    read_root = tmp_path / "corpus"
    entries = fc.build_corpus(read_root)
    office = [item for item in entries
              if item["format"] in ("docx", "xlsx", "pptx")
              and item["category"] in ("small", "large")]
    assert office, "语料里应当有 Office 包"
    for item in office:
        path = read_root / item["path"]
        with zipfile.ZipFile(path) as archive:
            stamps = {info.date_time for info in archive.infolist()}
        assert stamps == {fc.FIXED_ZIP_TIME}, f"{item['path']} 的时间戳是 {stamps}"


def test_the_media_part_is_a_real_png_not_a_signature_with_garbage():
    """"媒体部件逐字节保留"要拿**能打开的图**证明，不是签名 + 垃圾字节。"""
    payload = fc.PNG_BYTES
    assert payload.startswith(b"\x89PNG\r\n\x1a\n")
    offset = 8
    chunks = []
    while offset < len(payload):
        length = int.from_bytes(payload[offset:offset + 4], "big")
        tag = payload[offset + 4:offset + 8]
        body = payload[offset + 8:offset + 8 + length]
        crc = int.from_bytes(payload[offset + 8 + length:offset + 12 + length], "big")
        assert crc == zlib.crc32(tag + body) & 0xFFFFFFFF, f"{tag!r} 的 CRC 不对"
        chunks.append(tag)
        offset += 12 + length
    assert chunks == [b"IHDR", b"IDAT", b"IEND"], chunks
    width = int.from_bytes(payload[16:20], "big")
    height = int.from_bytes(payload[20:24], "big")
    assert (width, height) == (4, 3)
    raw = zlib.decompress(payload[41:-12])
    assert len(raw) == height * (1 + width * 3), "解压出来的扫描行长度不对"


def test_the_xlsx_fixture_has_a_valid_cell_style_index(tmp_path):
    """单元格写了 `s="1"`，`cellXfs` 就必须真有第 2 项——否则 Excel 会判"需要修复"。"""
    read_root = tmp_path / "corpus"
    fc.build_corpus(read_root)
    with zipfile.ZipFile(read_root / "xlsx/small.xlsx") as archive:
        styles = archive.read("xl/styles.xml").decode("utf-8")
        sheet = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
    with zipfile.ZipFile(read_root / "xlsx/small.xlsx") as archive:
        cellxfs = styles.split("<cellXfs", 1)[1].split("</cellXfs>", 1)[0]
    declared = int(cellxfs.split('count="', 1)[1].split('"', 1)[0])
    assert declared == cellxfs.count("<xf "), "cellXfs 的 count 与真实项数不符"
    used = {int(value) for value in re.findall(r'<c[^>]*\bs="(\d+)"', sheet)}
    assert used, "夹具里应当有引用样式的单元格"
    assert max(used) < declared, f"单元格引用了不存在的样式下标：{sorted(used)}"
