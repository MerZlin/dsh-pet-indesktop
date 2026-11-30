# -*- coding: utf-8 -*-
"""K4D-FIX：魔数判定不许误伤合法文本，BOM 不许改变结论。

两条相反的错都要挡住：

* **不该读的别读**：伪装成 `.txt` 的真二进制（PDF/GIF/ELF/ZIP…）必须 `fs_binary`
  （否则模型会去"改这段文字"，把一份二进制改成废字节）；
* **该读的别拦**：`%PDF-` 开头的变更说明、`GIF89a` 开头的科普段落、`wOFF` 开头的
  字体说明都是**正常文本**——只凭可打印前缀就拒绝是误伤。

判据因此分两档：硬签名（魔数本身含控制/高位字节）直接判二进制；软签名（全可打印）
还要过**有界结构**校验（只看前 4 KiB）或"内容本身就像二进制"。

最后一条：**同一段内容加不加 UTF-8 BOM 必须得到同一个结论**。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import fs_structured as fsx
from pet.chat import pdf_document as pdf

BOM = b"\xef\xbb\xbf"


def _registry(workspace: Path) -> at.ToolRegistry:
    runtime = at.AgentRuntime(fs_roots=(workspace,), write_root=workspace)
    return at.agent_registry(runtime)


def _gif_bytes() -> bytes:
    """一份**结构成立**的最小 GIF：签名 + 宽高（二进制）+ 尾标记。"""
    return (b"GIF89a" + struct.pack("<HH", 4, 3) + b"\xf0\x00\x00"
            + b"\x21\xf9\x04\x00\x00\x00\x00\x00" + b"\x2c" + b"\x00" * 9
            + b"\x02\x02\x44\x01\x00" + b"\x3b")


LEGIT_TEXTS = {
    "pdf-changelog.txt": "%PDF-1.4 版本变更说明\n\n本版修复了导出时的字体问题。\n第二行。\n",
    "gif-note.txt": "GIF89a 是最常见的动图格式，本文件是说明文档。\n第二行。\n",
    "woff-note.txt": "wOFF 是 Web 开放字体格式，本文件是字体说明。\n第二行。\n",
    "zip-note.txt": "PK 是 Phil Katz 的缩写，不是压缩包。\n",
    "sqlite-note.log": "SQLite format 3 是数据库文件头，本行是文档。\n",
}


@pytest.mark.parametrize("name", sorted(LEGIT_TEXTS))
def test_a_text_file_that_merely_starts_like_a_binary_is_still_text(tmp_path, name):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    payload = LEGIT_TEXTS[name].encode("utf-8")
    target = workspace / name
    target.write_bytes(payload)
    outcome = _registry(workspace).run("fs_read", {"path": str(target)})
    assert outcome.ok is True, f"{name} 被误判成二进制：{outcome.code} {outcome.text[:160]}"
    assert outcome.code == ""
    assert target.read_bytes() == payload, "拒绝读取之外的任何情况都不许动文件"


@pytest.mark.parametrize("name", sorted(LEGIT_TEXTS))
def test_a_bom_does_not_change_the_verdict_for_the_same_text(tmp_path, name):
    """同一段文本：不带 BOM / 带 UTF-8 BOM，结论必须一样（这里都是"能读"）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    payload = LEGIT_TEXTS[name].encode("utf-8")
    plain = workspace / f"plain-{name}"
    bommed = workspace / f"bom-{name}"
    plain.write_bytes(payload)
    bommed.write_bytes(BOM + payload)
    registry = _registry(workspace)
    first = registry.run("fs_read", {"path": str(plain)})
    second = registry.run("fs_read", {"path": str(bommed)})
    assert (first.ok, first.code) == (second.ok, second.code) == (True, "")
    assert LEGIT_TEXTS[name].splitlines()[0] in second.text


def test_a_real_pdf_wearing_a_text_suffix_is_refused(tmp_path):
    """真 PDF（结构成立）：换成 `.txt` 也必须判二进制。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "actually-a-pdf.txt"
    target.write_bytes(pdf.create_pdf("page one\npage two", title="k4d"))
    outcome = _registry(workspace).run("fs_read", {"path": str(target)})
    assert outcome.ok is False
    assert outcome.code == "fs_binary", outcome.code
    assert "PDF" in outcome.text


def test_a_real_pdf_with_a_bom_is_refused_too(tmp_path):
    """BOM 不许把"真二进制"洗成文本：同样的字节加个 BOM 还是二进制。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    payload = pdf.create_pdf("page one", title="k4d")
    plain = workspace / "p.txt"
    bommed = workspace / "p-bom.txt"
    plain.write_bytes(payload)
    bommed.write_bytes(BOM + payload)
    registry = _registry(workspace)
    first = registry.run("fs_read", {"path": str(plain)})
    second = registry.run("fs_read", {"path": str(bommed)})
    assert (first.ok, first.code) == (second.ok, second.code) == (False, "fs_binary")


def test_a_real_gif_wearing_a_text_suffix_is_refused(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "actually-a-gif.txt"
    target.write_bytes(_gif_bytes())
    outcome = _registry(workspace).run("fs_read", {"path": str(target)})
    assert outcome.ok is False and outcome.code == "fs_binary", outcome.code
    assert "GIF" in outcome.text


def test_hard_signatures_are_still_refused_without_any_extra_bytes(tmp_path):
    """硬签名（魔数本身含控制/高位字节）没有"结构"可验，直接拒绝。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    samples = {
        "elf.txt": b"\x7fELF\x02\x01\x01",
        "zip.txt": b"PK\x03\x04",
        "gzip.txt": b"\x1f\x8b\x08",
        "rar.txt": b"Rar!\x1a\x07\x00",
    }
    registry = _registry(workspace)
    for name, payload in samples.items():
        target = workspace / name
        target.write_bytes(payload)
        outcome = registry.run("fs_read", {"path": str(target)})
        assert outcome.ok is False and outcome.code == "fs_binary", f"{name}: {outcome.code}"


def test_the_sniffing_helper_agrees_with_the_tool(tmp_path):
    """直说判据：软签名成立才判二进制，文本照旧为空串。"""
    assert fsx.binary_signature(b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n") == "PDF 文档"
    assert fsx.binary_signature(LEGIT_TEXTS["pdf-changelog.txt"].encode("utf-8")) == ""
    assert fsx.binary_signature(_gif_bytes()) == "GIF 图片"
    assert fsx.binary_signature(LEGIT_TEXTS["gif-note.txt"].encode("utf-8")) == ""
    assert fsx.binary_signature(b"\x7fELF") == "ELF 可执行文件"
    # BOM 由 `decode_bytes` 剥掉之后再按同一判据判：结论与不带 BOM 时一致
    with pytest.raises(fsx.StructuredError) as excinfo:
        fsx.decode_bytes(BOM + b"%PDF-1.7\n1 0 obj\n")
    assert excinfo.value.code == "fs_binary"
    text, meta = fsx.decode_bytes(BOM + LEGIT_TEXTS["pdf-changelog.txt"].encode("utf-8"))
    assert text.startswith("%PDF-1.4") and meta.encoding == "utf-8-sig"
