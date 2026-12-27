# -*- coding: utf-8 -*-
"""K4D / F4：大文件、异常输入、真实 OS 故障、并发修改与停止（助手文件专项收口）。

本文件只测**确定行为**，不用"能跑通就行"当结论。四条口径：

1. **真实边界，不 mock 平台**：锁定用 Windows 的 ``CreateFileW`` 共享模式（真句柄，
   不是 chmod / mock）；磁盘不足/短写/``fsync``/``rename`` 失败注入在 **OS 边界**
   （``os.write`` / ``os.fsync`` / ``os.replace``）上，被测代码仍是**真实公共 handler
   与发布链**（``ToolRegistry.run`` → ``fs_write`` → ``_write_file``），不是只测一个
   helper。平台构造不出来的场景由 `_probe` 打印探针证据，不静默 skip。
2. **不伪成功**：每一次失败都要求"原件字节不变 + 临时文件清干净 + 备份还在 + 结果
   不是成功"；每一次成功都要求"落盘字节真的是那份内容"。
3. **并发用事件同步**：``threading.Event`` / ``Condition`` 安排交错点，外部修改由
   **独立进程**做（进程内锁不宣称跨进程互斥），不用固定 sleep 赌时序。
4. **停止如实**：未开始的工具不执行；已在跑的不可中断本地提交**做完并如实报告**
   （不出现"报取消成功、后台还在写"）。GUI 用真实 Qt 事件循环（offscreen）量最大帧间隔。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import errno
import io
import os
import stat
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import fs_directory_ops as dops
from pet.chat import fs_structured as fsx
from pet.chat import ooxml_edit as ox
from pet.chat import pdf_document as pdf

BIG_TEXT_BYTES = 12 * 1024 * 1024 + 4096          # > 12MiB：一定走流式分页
STREAM_THRESHOLD = at.FS_READ_MAX_BYTES            # 一次性读取上限（200 KiB）

SSML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


# ---------------------------------------------------------------- 公共夹具

def _roots(tmp_path) -> tuple:
    read_root = tmp_path / "desktop"
    read_root.mkdir(parents=True, exist_ok=True)
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    return read_root, workspace


def _registry(roots, workspace=None, audit=None) -> at.ToolRegistry:
    runtime = at.AgentRuntime(
        fs_roots=tuple(roots),
        write_root=Path(workspace) if workspace is not None else None,
    )
    return at.agent_registry(runtime, audit=audit)


def _temps(directory: Path) -> list:
    """目录里残留的临时文件（``_atomic_write_bytes`` / ``_stage_copy`` 的中间产物）。"""
    return [item.name for item in Path(directory).iterdir()
            if item.name.endswith(".tmp") or ".tmp" in item.name]


def _backups(workspace: Path, name: str) -> list:
    backup_root = Path(workspace) / ".feiyu-backup"
    if not backup_root.is_dir():
        return []
    return [item for item in backup_root.rglob("*.bak") if item.name.startswith(f"{name}.")]


def _big_text(path: Path, *, suffix: str = "\n") -> int:
    """写一份 >12MiB 的可验证文本，返回总字节数。每行都有稳定标记，便于分页核对。"""
    line = "K4D-大文件行-{:06d} " + "abcdefghij" * 5 + "\n"
    chunk = "".join(line.format(index) for index in range(4000))
    written = 0
    with open(path, "wb") as handle:
        while written < BIG_TEXT_BYTES:
            handle.write(chunk.encode("utf-8"))
            written += len(chunk.encode("utf-8"))
        if suffix:
            handle.write(suffix.encode("utf-8"))
            written += len(suffix.encode("utf-8"))
    return written


def _assert_same_text(got: str, expected: str, label: str) -> None:
    """比较长文本：**不使用** pytest 的大字符串 diff（20 万字会把它拖成 O(n²) 卡死）。"""
    if got == expected:
        return
    index = next((i for i, (a, b) in enumerate(zip(got, expected)) if a != b),
                 min(len(got), len(expected)))
    window = slice(max(0, index - 30), index + 30)
    raise AssertionError(
        f"{label}：第 {index} 字开始不一致（长度 got={len(got)} expected={len(expected)}）\n"
        f"got     : {got[window]!r}\n"
        f"expected: {expected[window]!r}")


def _probe(label: str, ok: bool, detail: str = "") -> bool:
    """探针记录：平台能力不足时把证据打出来（对应"不能静默 skip"）。"""
    print(f"PROBE {label}: {'ok' if ok else 'unavailable'} {detail}".rstrip())
    return ok


# ---------------------------------------------------------------- 1. 大文件分页

def test_big_text_first_page_is_bounded_and_marks_streaming(tmp_path):
    read_root, workspace = _roots(tmp_path)
    path = read_root / "big.log"
    size = _big_text(path)
    assert size > BIG_TEXT_BYTES

    outcome = _registry([read_root], workspace).run("fs_read", {"path": str(path)})
    assert outcome.ok is True, outcome.text
    body = outcome.text
    assert "streaming=true" in body
    assert "total=unknown" in body, "流式读取没有数完总数，不许编一个数字"
    assert "has_more=true" in body and "next_offset=" in body
    # 正文确实只有一页（limit + 元数据），不是整份 12MiB 灌进上下文
    page = body.split(" 的内容：\n", 1)[1].split("\n（分页：", 1)[0]
    assert 0 < len(page) <= at.FS_READ_MAX_CHARS
    assert "K4D-大文件行-000000" in page


def test_big_text_last_page_returns_the_tail_and_says_eof(tmp_path):
    read_root, workspace = _roots(tmp_path)
    path = read_root / "big.log"
    size = _big_text(path)
    total_chars = len(path.read_bytes().decode("utf-8"))
    assert total_chars > 12 * 1024 * 1024 // 2

    registry = _registry([read_root], workspace)
    outcome = registry.run(
        "fs_read", {"path": str(path), "offset": total_chars - 120, "limit": 500})
    assert outcome.ok is True, outcome.text
    body = outcome.text
    assert "has_more=false" in body
    assert "已到正文末尾" in body
    assert f"offset={total_chars - 120}" in body
    tail = body.split(" 的内容：\n", 1)[1].split("\n（分页：", 1)[0]
    assert tail == path.read_bytes().decode("utf-8")[total_chars - 120:]
    # 越过末尾：空页 + 明说没有新内容（不是错误，也不是假内容）
    beyond = registry.run(
        "fs_read", {"path": str(path), "offset": total_chars + 5000, "limit": 100})
    assert beyond.ok is True
    assert "本次没有新内容" in beyond.text
    assert "K4D" not in beyond.text


def test_streaming_pages_cover_the_file_without_gaps_or_repeats(tmp_path):
    """顺序翻页必须**不重不漏**：把每页拼起来等于原文（这是分页正确性的硬判据）。"""
    read_root, workspace = _roots(tmp_path)
    path = read_root / "mid.log"
    source = "".join(f"行{index:05d}-" + "汉字与ascii混排" * 6 + "\n" for index in range(3000))
    path.write_bytes(source.encode("utf-8"))       # 显式字节：不经过换行翻译
    on_disk = path.read_bytes().decode("utf-8")
    assert on_disk == source
    assert path.stat().st_size > STREAM_THRESHOLD, "夹具必须超过一次性读取上限，才走流式"

    registry = _registry([read_root], workspace)
    limit = 20000
    collected = []
    offset = 0
    for _ in range(200):
        outcome = registry.run(
            "fs_read", {"path": str(path), "offset": offset, "limit": limit})
        assert outcome.ok is True, outcome.text
        page = outcome.text.split(" 的内容：\n", 1)[1].split("\n（分页：", 1)[0]
        collected.append(page)
        if "has_more=false" in outcome.text:
            break
        next_line = [line for line in outcome.text.splitlines() if "next_offset=" in line][-1]
        offset = int(next_line.split("next_offset=")[1].split("，")[0].rstrip("）"))
    else:
        pytest.fail("分页没有在 200 页内结束（has_more 不会转成 false）")
    _assert_same_text("".join(collected), on_disk, "流式分页拼接")


def test_streaming_read_with_a_truncated_tail_matches_the_small_file_verdict(tmp_path):
    """编码判定必须**自洽**：同一段内容，小文件（整份）与大文件（流式）结论一致。

    真实形态：多字节字符被截断（下载中断/磁盘写了一半）。旧实现里小文件按候选表
    解码、大文件在 EOF 的 final 解码处直接抛 ``UnicodeDecodeError`` 冒到工具边界，
    于是同一份内容"小文件能读、大文件报内部异常"——两边必须给出同一个稳定结论。
    """
    read_root, workspace = _roots(tmp_path)
    lines = "".join(f"line {index:05d} ------------------------------------\n"
                    for index in range(60))
    head = lines.encode("ascii")
    tail = "尾".encode("utf-8")[:2]                     # 截断的多字节尾巴（真实现场）

    small = read_root / "small.log"
    small.write_bytes(head + tail)
    assert small.stat().st_size < STREAM_THRESHOLD
    big = read_root / "big.log"
    big.write_bytes(head * (STREAM_THRESHOLD // len(head) + 4) + tail)
    assert big.stat().st_size > STREAM_THRESHOLD

    registry = _registry([read_root], workspace)
    small_out = registry.run("fs_read", {"path": str(small)})
    big_out = registry.run("fs_read", {"path": str(big)})

    assert big_out.code != "tool_exception", (
        "流式读取在解码失败时把内部异常扔到了工具边界："
        f"{big_out.text[:200]}")
    assert (small_out.ok, small_out.code) == (big_out.ok, big_out.code), (
        f"小文件={(small_out.ok, small_out.code)}，大文件={(big_out.ok, big_out.code)}")
    assert "\ufffd" not in big_out.text, "不许用替换字符把读不懂变成读到了"


# ---------------------------------------------------------------- 2. 超长行

def test_one_enormous_line_is_paged_and_grep_truncates_the_display(tmp_path):
    read_root, workspace = _roots(tmp_path)
    path = read_root / "one-line.txt"
    payload = "起始" + "x" * 900_000 + "命中标记K4D" + "y" * 200
    path.write_text(payload, encoding="utf-8")

    registry = _registry([read_root], workspace)
    first = registry.run("fs_read", {"path": str(path), "offset": 0, "limit": 4000})
    assert first.ok is True
    assert len(first.text.split(" 的内容：\n", 1)[1].split("\n（分页：", 1)[0]) == 4000
    # 超长行不会让结构化视图去整份切行，也不会编造"多行"
    grepped = registry.run("fs_grep", {"pattern": "命中标记K4D", "path": str(path)})
    assert grepped.ok is True
    assert "命中标记K4D" in grepped.text
    hit_line = [line for line in grepped.text.splitlines() if "命中标记K4D" in line][-1]
    assert len(hit_line) < 400, "单行命中必须在显示上限内截断，不许把 900KB 抬进上下文"


# ---------------------------------------------------------------- 3. 空文件

def test_empty_files_of_every_family_have_a_determinate_answer(tmp_path):
    read_root, workspace = _roots(tmp_path)
    registry = _registry([read_root], workspace)
    for name in ("empty.txt", "empty.csv", "empty.md", "empty.jsonl"):
        path = read_root / name
        path.write_bytes(b"")
        outcome = registry.run("fs_read", {"path": str(path)})
        assert outcome.ok is True, f"{name}: {outcome.text}"
        assert "0" in outcome.text

    for name, codes in (("empty.docx", ("docx_not_zip", "fs_docx_unreadable")),
                        ("empty.xlsx", ("xlsx_not_zip",)),
                        ("empty.pptx", ("pptx_not_zip",))):
        path = read_root / name
        path.write_bytes(b"")
        outcome = registry.run("fs_document", {"path": str(path)})
        assert outcome.ok is False, f"{name} 空文件不许报成功"
        assert outcome.code in codes, f"{name}: {outcome.code} {outcome.text[:120]}"
        assert path.read_bytes() == b"", "被拒绝的读取一个字节都不许动文件"

    empty_pdf = read_root / "empty.pdf"
    empty_pdf.write_bytes(b"")
    outcome = registry.run("fs_document", {"path": str(empty_pdf)})
    assert outcome.ok is False and outcome.code in ("pdf_unreadable", "pdf_no_text")
    assert empty_pdf.read_bytes() == b""


# ---------------------------------------------------------------- 4. 中文长路径

def _deep_chinese_path(root: Path, segments: int, pad: int) -> Path:
    path = root
    for index in range(segments):
        path = path / (f"第{index}层目录" + "工" * pad)
    return path / "报表数据说明文档.txt"


def test_chinese_long_path_round_trip_inside_the_workspace(tmp_path):
    _read_root, workspace = _roots(tmp_path)
    target = _deep_chinese_path(workspace, 6, 8)
    assert len(str(target)) > 150

    registry = _registry([workspace], workspace)
    written = registry.run("fs_write", {"path": str(target), "content": "长路径内容\n"})
    assert written.ok is True, written.text
    assert target.read_text(encoding="utf-8") == "长路径内容\n"
    read_back = registry.run("fs_read", {"path": str(target)})
    assert read_back.ok is True and "长路径内容" in read_back.text
    edited = registry.run(
        "fs_edit", {"path": str(target), "old_text": "长路径内容", "new_text": "改过的内容"})
    assert edited.ok is True, edited.text
    assert target.read_text(encoding="utf-8") == "改过的内容\n"
    undone = registry.run("fs_undo", {"path": str(target)})
    assert undone.ok is True, undone.text
    assert target.read_text(encoding="utf-8") == "长路径内容\n"


def test_absurdly_long_name_fails_cleanly_without_creating_anything(tmp_path):
    """超出文件系统上限的名字必须给**人话失败**，不能是内部异常，也不能留下半截目录。

    这里用的是"单个路径段超过 255 字符"——任何平台都不可能建出来（真机探针见
    `.scratch/assistant-45-completion/k4d-probe.log`：本机 ≤300 字符的**总路径**
    其实能建，所以判据取"名字段本身不可能"）。
    """
    _read_root, workspace = _roots(tmp_path)
    target = workspace / ("超长目录名" * 60) / "文件.txt"
    assert len(target.parent.name) > 255
    registry = _registry([workspace], workspace)
    outcome = registry.run("fs_write", {"path": str(target), "content": "不该写进去"})
    assert outcome.code != "tool_exception", outcome.text[:200]
    assert outcome.ok is False
    assert outcome.code == "fs_write_failed", outcome.code
    assert "失败" in outcome.text
    assert not any(workspace.iterdir()), "失败不能留下半截目录或临时文件"


# ---------------------------------------------------------------- 5. 二进制伪装文本

def test_binary_payload_wearing_a_text_suffix_is_refused(tmp_path):
    """把可执行文件/图片改个 .txt 后缀，不许被当成"读到了一大段文字"。

    判据取**魔数**（不猜内容）：这些字节即使恰好能按 UTF-8 解码，也不是文本。
    """
    read_root, workspace = _roots(tmp_path)
    registry = _registry([read_root], workspace)
    samples = {
        "elf.txt": b"\x7fELF\x02\x01\x01" + b"\x03" * 64,
        "png.txt": b"\x89PNG\r\n\x1a\n" + b"\x1a" * 32,
        "gzip.txt": b"\x1f\x8b\x08" + b"\x05" * 32,
        "zip.txt": b"PK\x03\x04\x14\x00\x00\x00\x08\x00" + b"\x07" * 32,
        "pdf.txt": b"%PDF-1.7\n" + b"1 0 obj\n" * 8,
    }
    for name, payload in samples.items():
        path = read_root / name
        path.write_bytes(payload)
        outcome = registry.run("fs_read", {"path": str(path)})
        assert outcome.ok is False, f"{name} 被当成文本读成功了：{outcome.text[:160]}"
        assert outcome.code == "fs_binary", f"{name}: {outcome.code}"
        assert path.read_bytes() == payload, "拒绝读取不许动文件"


def test_a_huge_binary_file_is_refused_at_the_head_without_reading_it_all(tmp_path):
    read_root, workspace = _roots(tmp_path)
    path = read_root / "huge.bin.txt"
    with open(path, "wb") as handle:
        handle.write(b"\x7fELF\x02\x01\x01")
        handle.write(b"\x03" * (BIG_TEXT_BYTES))
    registry = _registry([read_root], workspace)
    started = time.perf_counter()
    outcome = registry.run("fs_read", {"path": str(path)})
    elapsed = time.perf_counter() - started
    assert outcome.ok is False and outcome.code == "fs_binary"
    # 只在头上判定就必须拒绝：真整份扫 12MiB 的解码耗时远高于此（实测见性能日志）
    assert elapsed < 1.0, f"判定花 {elapsed:.2f}s，说明整份读进去才拒绝"


# ---------------------------------------------------------------- 6. 损坏 / 危险包

FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def _fixed_zip(parts: dict) -> bytes:
    """固定时间戳的 zip：**同一份内容每次生成的字节必须完全相同**（否则 sha256 会漂）。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in parts.items():
            info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, payload)
    return buffer.getvalue()


def _xlsx_shell() -> bytes:
    """一份最小但真实的 xlsx 包（含共享字符串、样式、媒体，便于验证保留性）。"""
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '</Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{SSML}" xmlns:r="{REL}"><sheets>'
            '<sheet name="数据" sheetId="1" r:id="rId1"/></sheets></workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>'),
        "xl/worksheets/sheet1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<worksheet xmlns="{SSML}"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>1</v></c></row>'
            '<row r="2"><c r="A2"><f>B1*2</f><v>2</v></c></row>'
            '</sheetData></worksheet>'),
        "xl/sharedStrings.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<sst xmlns="{SSML}" count="1" uniqueCount="1"><si><t>标题</t></si></sst>'),
        "xl/styles.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<styleSheet xmlns="{SSML}"><fonts count="1"><font><sz val="11"/></font></fonts>'
            '</styleSheet>'),
        "xl/media/logo.png": b"\x89PNG\r\n\x1a\n" + b"\x00K4D-IMAGE\x00" * 16,
    }
    return _fixed_zip(parts)


def test_truncated_zip_is_refused_and_the_file_stays_byte_identical(tmp_path):
    read_root, workspace = _roots(tmp_path)
    path = read_root / "broken.xlsx"
    raw = _xlsx_shell()
    path.write_bytes(raw[: len(raw) // 2])
    before = path.read_bytes()
    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_document", {"path": str(path)})
    assert outcome.ok is False
    assert outcome.code in ("xlsx_not_zip", "xlsx_corrupt_xml"), outcome.code
    assert path.read_bytes() == before


def _patch_zip_declared_size(raw: bytes, *, part: str, size: int) -> bytes:
    """把中央目录里某个部件的"解压后大小"改成 ``size``（压缩炸弹的声明形态）。

    只改**中央目录**的 ``file_size``：改写前的预算检查读的就是它，所以这条用例
    验的是"按声明大小在解压前拒绝"，而不是让解压器跑到一半才发现。
    """
    buffer = bytearray(raw)
    name = part.encode("utf-8")
    offset = 0
    patched = False
    while True:
        index = buffer.find(b"PK\x01\x02", offset)
        if index < 0:
            break
        name_len = struct.unpack("<H", buffer[index + 28:index + 30])[0]
        extra_len = struct.unpack("<H", buffer[index + 30:index + 32])[0]
        comment_len = struct.unpack("<H", buffer[index + 32:index + 34])[0]
        entry_name = bytes(buffer[index + 46:index + 46 + name_len])
        if entry_name == name:
            buffer[index + 24:index + 28] = struct.pack("<I", size)
            patched = True
        offset = index + 46 + name_len + extra_len + comment_len
    assert patched, "没有在中央目录里找到要改的部件（夹具构造失败）"
    return bytes(buffer)


def test_zip_part_with_a_lying_size_is_refused_before_decompression(tmp_path):
    """压缩炸弹：中央目录声明解压后 4 GiB。必须在**解压之前**按声明大小拒绝。"""
    read_root, workspace = _roots(tmp_path)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml",
                         '<worksheet xmlns="%s"><sheetData/></worksheet>' % SSML)
        archive.writestr("xl/workbook.xml",
                         '<workbook xmlns="%s"><sheets>'
                         '<sheet name="数据" sheetId="1" r:id="rId1"/></sheets></workbook>' % SSML)
    raw = _patch_zip_declared_size(
        buffer.getvalue(), part="xl/worksheets/sheet1.xml", size=0xFFFFFFFF)
    # 夹具自检：zipfile 自己读到的就是那个"谎言大小"
    assert zipfile.ZipFile(io.BytesIO(raw)).getinfo(
        "xl/worksheets/sheet1.xml").file_size == 0xFFFFFFFF
    path = read_root / "bomb.xlsx"
    path.write_bytes(raw)
    before = path.read_bytes()
    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_document", {"path": str(path), "sheet": "数据"})
    assert outcome.ok is False, "声明 4 GiB 的部件不许被解压读进内存"
    assert outcome.code in ("xlsx_part_too_large", "xlsx_package_too_large",
                            "xlsx_too_large"), outcome.code
    assert path.read_bytes() == before


def test_encrypted_and_protected_containers_are_named_not_guessed(tmp_path):
    read_root, workspace = _roots(tmp_path)
    registry = _registry([read_root], workspace)

    encrypted = workspace / "enc.xlsx"
    encrypted.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512)
    before = encrypted.read_bytes()
    outcome = registry.run("fs_office_edit",
                           {"path": str(encrypted), "cell": "A1", "value": "x"})
    assert outcome.ok is False and outcome.code == "xlsx_encrypted", outcome.code
    assert encrypted.read_bytes() == before

    signed = io.BytesIO()
    with zipfile.ZipFile(signed, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{SSML}"/>')
        archive.writestr("_xmlsignatures/sig1.xml", "<Signature/>")
    path = workspace / "signed.xlsx"
    path.write_bytes(signed.getvalue())
    before = path.read_bytes()
    outcome = registry.run("fs_office_edit",
                           {"path": str(path), "cell": "A1", "value": "x"})
    assert outcome.ok is False and outcome.code in ("xlsx_signed", "xlsx_protected"), outcome.code
    assert path.read_bytes() == before


def test_garbage_pdf_is_refused_not_read_as_text(tmp_path):
    read_root, workspace = _roots(tmp_path)
    path = read_root / "garbage.pdf"
    path.write_bytes(b"%PDF-1.4\n" + b"\x00garbage" * 64)
    before = path.read_bytes()
    registry = _registry([read_root], workspace)
    outcome = registry.run("fs_document", {"path": str(path)})
    assert outcome.ok is False
    assert outcome.code in ("pdf_unreadable", "pdf_encrypted", "pdf_no_text"), outcome.code
    assert path.read_bytes() == before


def _make_directory_link(link: Path, target: Path) -> str:
    """造一个**真实**的目录链接，返回用的是什么机制。

    符号链接在 Windows 上要开发者模式/管理员；目录联接（junction）不需要任何特权，
    所以"本机不能造链接"不是可以拿来跳过的理由——先试 junction。
    """
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError) as exc:
        symlink_error = f"{type(exc).__name__}: {exc}"
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True)
        if result.returncode == 0 and os.path.lexists(str(link)):
            return "junction"
        raise OSError(f"symlink 失败（{symlink_error}），junction 也失败"
                      f"（{result.stderr.strip() or result.stdout.strip()}）")
    raise OSError(f"本机不能建目录链接：{symlink_error}")


def test_directory_link_cannot_smuggle_a_write_out_of_the_workspace(tmp_path):
    """目录联接/符号链接防护：读写都不许借链接穿出围栏（越界失败不泄露存在性）。"""
    read_root, workspace = _roots(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "机密.txt").write_bytes(("不该被读到" + chr(10)).encode("utf-8"))
    write_link = workspace / "写跳板"
    read_link = read_root / "读跳板"
    try:
        mechanism = _make_directory_link(write_link, outside)
        _make_directory_link(read_link, outside)
    except OSError as exc:                                            # pragma: no cover
        _probe("directory_link", False, str(exc))
        pytest.skip(f"探针证据：本机既不能建符号链接也不能建目录联接（{exc}）")
    _probe("directory_link", True, mechanism)
    registry = _registry([read_root, workspace], workspace)

    written = registry.run(
        "fs_write", {"path": str(write_link / "逃逸.txt"), "content": "不该出去"})
    assert written.ok is False, "通过目录链接写到工作区外必须被拒绝"
    assert written.code == "fs_outside_workspace", written.code
    assert not (outside / "逃逸.txt").exists(), "工作区外一个文件都不许出现"

    read_back = registry.run("fs_read", {"path": str(read_link / "机密.txt")})
    assert read_back.ok is False, "通过目录链接读到根目录之外必须被拒绝"
    assert read_back.code == "fs_outside_whitelist", read_back.code
    assert "不该被读到" not in read_back.text, "拒绝信息不许泄露越界文件的内容"

    deleted = registry.run("fs_delete", {"path": str(write_link / "机密.txt")})
    assert deleted.ok is False, "删除也不许跟着链接走"
    assert (outside / "机密.txt").read_bytes() == ("不该被读到" + chr(10)).encode("utf-8")


# ---------------------------------------------------------------- 7. Windows 真实锁定

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def _win_handle(path, *, access, share):
    """真句柄：``CreateFileW`` 的共享模式就是"别的程序占用这份文件"的真实来源。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    handle = kernel32.CreateFileW(str(path), access, share, None, OPEN_EXISTING, 0, None)
    if handle in (None, INVALID_HANDLE_VALUE):
        raise OSError(ctypes.get_last_error(), "CreateFileW 失败")
    return handle, kernel32


def _close_handle(pair) -> None:
    handle, kernel32 = pair
    kernel32.CloseHandle(ctypes.c_void_p(handle))


@pytest.fixture()
def locked_file():
    """在 Windows 上开一个真实独占句柄；没有 Win32 边界时打印探针并显式 skip。"""
    if not _probe("win32_create_file", sys.platform == "win32", sys.platform):
        pytest.skip("没有 Win32 文件共享模式可用（探针见上）")

    handles = []

    def _lock(path, *, access=GENERIC_READ | GENERIC_WRITE, share=0):
        pair = _win_handle(path, access=access, share=share)
        handles.append(pair)
        return pair

    yield _lock
    for pair in handles:
        try:
            _close_handle(pair)
        except OSError:                                                # pragma: no cover
            pass


def test_sharing_violation_on_read_is_reported_as_locked_not_missing(tmp_path, locked_file):
    """被独占打开的文件读不出来时，必须说"被占用"，不能谎称"文件不存在"。"""
    read_root, workspace = _roots(tmp_path)
    path = read_root / "占用中.txt"
    path.write_text("原件内容\n", encoding="utf-8")
    before = path.read_bytes()
    handle = locked_file(path, share=0)
    registry = _registry([read_root], workspace)
    try:
        outcome = registry.run("fs_read", {"path": str(path)})
    finally:
        _close_handle(handle)
    assert outcome.ok is False
    assert outcome.code == "fs_locked", f"{outcome.code}：{outcome.text[:160]}"
    assert "占用" in outcome.text
    assert "不存在" not in outcome.text, "共享冲突不是『文件不存在』"
    assert path.read_bytes() == before


def test_read_succeeds_while_a_reader_share_lock_blocks_writes(tmp_path, locked_file):
    """只共享读的句柄：读取照常，写入必须失败且原件一字不改。"""
    read_root, workspace = _roots(tmp_path)
    path = workspace / "共享读.txt"
    path.write_text("原始正文\n", encoding="utf-8")
    before = path.read_bytes()
    locked_file(path, access=GENERIC_READ, share=FILE_SHARE_READ)
    registry = _registry([workspace], workspace)

    read_back = registry.run("fs_read", {"path": str(path)})
    assert read_back.ok is True and "原始正文" in read_back.text

    edited = registry.run(
        "fs_edit", {"path": str(path), "old_text": "原始正文", "new_text": "新正文"})
    assert edited.ok is False, "被占用时写入不许报成功"
    assert edited.code in ("fs_write_failed", "fs_locked"), edited.code
    assert path.read_bytes() == before, "失败的写入必须让原件一个字节都不变"
    assert not _temps(workspace), f"失败后残留临时文件：{_temps(workspace)}"


def test_move_delete_restore_refuse_a_locked_target_and_keep_the_original(tmp_path, locked_file):
    read_root, workspace = _roots(tmp_path)
    path = workspace / "锁住的文件.txt"
    path.write_text("锁住的内容\n", encoding="utf-8")
    before = path.read_bytes()
    registry = _registry([workspace], workspace)

    handle = locked_file(path, share=FILE_SHARE_READ)      # 允许读、禁止改名/删除
    try:
        moved = registry.run(
            "fs_move", {"source": str(path), "target": str(workspace / "新位置.txt")})
        assert moved.ok is False, "被占用的源不许报移动成功"
        assert path.read_bytes() == before
        assert not (workspace / "新位置.txt").exists()

        deleted = registry.run("fs_delete", {"path": str(path)})
        assert deleted.ok is False, "被占用时『移入删除区』必须失败"
        assert path.read_bytes() == before
        assert not list((workspace / ".feiyu-backup" / "_deleted").glob("**/锁住的文件.txt")) \
            if (workspace / ".feiyu-backup").exists() else True
    finally:
        _close_handle(handle)

    # 释放之后同样的操作必须成功（证明前面的失败是"占用"而不是"能力缺失"）
    moved = registry.run(
        "fs_move", {"source": str(path), "target": str(workspace / "新位置.txt")})
    assert moved.ok is True, moved.text
    assert (workspace / "新位置.txt").read_bytes() == before
    assert not path.exists()


def test_restore_refuses_while_the_destination_is_occupied(tmp_path):
    """恢复目标被占：两份内容都不许被覆盖（各留各的）。"""
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "报告.txt"
    path.write_text("要删的版本\n", encoding="utf-8")
    registry = _registry([workspace], workspace)
    assert registry.run("fs_delete", {"path": str(path)}).ok is True
    path.write_text("后来新建的同名文件\n", encoding="utf-8")
    outcome = registry.run("fs_restore", {"path": str(path)})
    assert outcome.ok is False
    assert outcome.code == "fs_target_exists", outcome.code
    assert path.read_text(encoding="utf-8") == "后来新建的同名文件\n"


def test_readonly_attribute_blocks_the_replace_and_keeps_the_original(tmp_path):
    """真实的 FILE_ATTRIBUTE_READONLY：``os.replace`` 覆盖只读目标会失败，原件必须不变。"""
    if not _probe("readonly_attribute", os.name == "nt", os.name):
        pytest.skip("非 Windows 平台：只读语义由 POSIX 权限位提供（探针见上）")
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "只读.txt"
    path.write_text("只读原件\n", encoding="utf-8")
    before = path.read_bytes()
    os.chmod(path, stat.S_IREAD)
    try:
        registry = _registry([workspace], workspace)
        outcome = registry.run(
            "fs_edit", {"path": str(path), "old_text": "只读原件", "new_text": "改后"})
        assert outcome.ok is False, "只读目标不许被覆盖成功"
        assert outcome.code == "fs_write_failed", outcome.code
        assert path.read_bytes() == before
        assert not _temps(workspace), f"失败后残留临时文件：{_temps(workspace)}"
        # 只读检查发生在提交面入口（动备份之前）：所以要么没有备份，要么备份就是原件。
        for backup in _backups(workspace, path.name):
            assert backup.read_bytes() == before, "备份只能是原件内容"
    finally:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


# ---------------------------------------------------------------- 8. OS 边界故障注入

BACKUP_MARK = ".feiyu-backup"


def _in_backup(path) -> bool:
    return BACKUP_MARK in str(path)


def _fail_fsync(monkeypatch, *, after_backup: bool, workspace=None, code=errno.ENOSPC):
    """``os.fsync`` 失败注入（真实 OS 边界）。

    ``after_backup=True``：**备份写成功之后**才失败——这才是"编辑走到发布那一步没空间"；
    否则最先崩的是备份本身（也是真实场景，见 ``..._backup_fsync_failure_...``）。
    """
    real = os.fsync
    calls = []

    def backup_ready() -> bool:
        if workspace is None:
            return True
        return bool(list((Path(workspace) / BACKUP_MARK).rglob("*.bak")))

    def boom(fd):
        calls.append(fd)
        if after_backup and not backup_ready():
            return real(fd)
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "fsync", boom)
    return calls


def _fail_replace(monkeypatch, *, code=errno.EACCES):
    """``os.replace`` 失败注入：**只打发布目标**，备份目录的写入照常。

    备份目录的 rename 也失败的话，测到的是"备份写不下去"，不是"发布失败"——
    两者是不同的用户后果，必须分开验。
    """
    real = os.replace
    calls = []

    def boom(src, dst, *args, **kwargs):
        if _in_backup(dst):
            return real(src, dst, *args, **kwargs)
        calls.append((str(src), str(dst)))
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "replace", boom)
    return calls


def _fail_new_file_publish(monkeypatch, *, code=errno.ENOSPC):
    """新文件的发布链：硬链接不可用（FAT/exFAT）**且**排他占位也没空间。

    两条路一起堵才是"发布真的失败"；只堵硬链接会走 ``_write_new_file_exclusive``
    兜底并正常成功——那正是设计意图，不是失败。
    """
    real_open = os.open
    calls = []

    def no_link(src, dst, *args, **kwargs):
        calls.append(("link", str(src), str(dst)))
        raise OSError(errno.EOPNOTSUPP, "不支持硬链接")

    def no_open(path, flags, *args, **kwargs):
        if flags & os.O_CREAT and not _in_backup(path):
            calls.append(("open", str(path), flags))
            raise OSError(code, os.strerror(code))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "open", no_open)
    return calls


def _short_write(monkeypatch, marker=b"K4D-SHORT-WRITE", code=errno.ENOSPC):
    """半截写入 + ENOSPC：真实磁盘满就是"写进去一部分，然后报没空间"。

    注入点在 ``os.fdopen``（进程拿到文件对象的那一层）：CPython 的 ``FileIO`` 不走
    ``os.write``，所以 ``os.write`` 上没法注入。被测代码仍是真实发布链
    （mkstemp → write → flush → fsync → replace）。
    """
    real_fdopen = os.fdopen
    fired = []

    class _ShortStream:
        def __init__(self, stream):
            self._stream = stream

        def __getattr__(self, name):
            return getattr(self._stream, name)

        def __enter__(self):
            self._stream.__enter__()
            return self

        def __exit__(self, *exc):
            return self._stream.__exit__(*exc)

        def write(self, data):
            payload = bytes(data)
            if marker in payload:
                fired.append(True)
                self._stream.write(payload[: max(1, len(payload) // 2)])
                self._stream.flush()
                raise OSError(code, os.strerror(code))
            return self._stream.write(data)

    def fdopen(fd, *args, **kwargs):
        return _ShortStream(real_fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(os, "fdopen", fdopen)
    return fired


def test_fsync_failure_at_publish_refuses_the_edit_and_keeps_the_backup(tmp_path, monkeypatch):
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "账单.txt"
    path.write_text("原件\n", encoding="utf-8")
    before = path.read_bytes()
    registry = _registry([workspace], workspace)
    calls = _fail_fsync(monkeypatch, after_backup=True, workspace=workspace)
    outcome = registry.run(
        "fs_edit", {"path": str(path), "old_text": "原件", "new_text": "改后"})
    assert calls, "注入点没有命中（测试装置失效）"
    assert outcome.ok is False, "fsync 失败必须如实报失败"
    assert outcome.code == "fs_write_failed", outcome.code
    assert path.read_bytes() == before, "没发布出去的写入不许落到目标上"
    assert not _temps(workspace), f"临时文件没清干净：{_temps(workspace)}"
    backups = _backups(workspace, path.name)
    assert backups and backups[-1].read_bytes() == before, "备份必须是原件内容"


def test_backup_fsync_failure_refuses_before_touching_the_original(tmp_path, monkeypatch):
    """连备份都写不下去：更要在动原件之前停下（此时没有备份可留，必须如实说）。"""
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "合同.txt"
    path.write_text("合同原件\n", encoding="utf-8")
    before = path.read_bytes()
    registry = _registry([workspace], workspace)
    _fail_fsync(monkeypatch, after_backup=False, workspace=workspace)
    outcome = registry.run(
        "fs_edit", {"path": str(path), "old_text": "合同原件", "new_text": "合同改后"})
    assert outcome.ok is False and outcome.code == "fs_write_failed", outcome.code
    assert path.read_bytes() == before
    assert not _temps(workspace), f"临时文件没清干净：{_temps(workspace)}"
    assert not _backups(workspace, path.name), "备份没写成功就不许留下半份备份"


def test_short_write_then_disk_full_never_publishes_a_half_file(tmp_path, monkeypatch):
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "报告.txt"
    path.write_text("旧内容\n", encoding="utf-8")
    before = path.read_bytes()
    registry = _registry([workspace], workspace)
    fired = _short_write(monkeypatch)
    content = "K4D-SHORT-WRITE\n" + "正文" * 20000
    outcome = registry.run("fs_write", {"path": str(path), "content": content})
    assert fired, "注入点没有命中（测试装置本身失效）"
    assert outcome.ok is False and outcome.code == "fs_write_failed", outcome.code
    assert path.read_bytes() == before, "半截内容不许出现在目标路径上"
    assert not _temps(workspace), f"临时文件没清干净：{_temps(workspace)}"


def test_rename_failure_at_publish_leaves_the_target_and_the_backup_intact(tmp_path, monkeypatch):
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "合同.txt"
    path.write_text("合同原件\n", encoding="utf-8")
    before = path.read_bytes()
    registry = _registry([workspace], workspace)
    calls = _fail_replace(monkeypatch)
    outcome = registry.run(
        "fs_edit", {"path": str(path), "old_text": "合同原件", "new_text": "合同改后"})
    assert calls, "注入点没有命中"
    assert outcome.ok is False and outcome.code == "fs_write_failed", outcome.code
    assert path.read_bytes() == before
    assert not _temps(workspace)
    backups = _backups(workspace, path.name)
    assert backups and backups[-1].read_bytes() == before


def test_new_file_publish_failure_writes_nothing(tmp_path, monkeypatch):
    """PDF 生成与复制都走"排他发布"：发布失败时一个目标文件都不许留下。"""
    _read_root, workspace = _roots(tmp_path)
    source = workspace / "源.bin"
    source.write_bytes(b"K4D-PAYLOAD" * 1000)
    registry = _registry([workspace], workspace)
    calls = _fail_new_file_publish(monkeypatch)
    pdf_out = registry.run(
        "fs_pdf_create", {"path": str(workspace / "生成.pdf"), "text": "english body"})
    copy_out = registry.run(
        "fs_copy", {"source": str(source), "target": str(workspace / "副本.bin")})
    assert calls, "注入点没有命中"
    assert pdf_out.ok is False, "发布失败不许报生成成功"
    assert copy_out.ok is False, "发布失败不许报复制成功"
    assert not (workspace / "生成.pdf").exists()
    assert not (workspace / "副本.bin").exists()
    assert source.read_bytes() == b"K4D-PAYLOAD" * 1000
    assert not _temps(workspace), f"临时文件没清干净：{_temps(workspace)}"


def test_move_rolls_back_when_the_publish_step_fails(tmp_path, monkeypatch):
    _read_root, workspace = _roots(tmp_path)
    source = workspace / "待移动.txt"
    source.write_text("移动内容\n", encoding="utf-8")
    before = source.read_bytes()
    registry = _registry([workspace], workspace)
    _fail_new_file_publish(monkeypatch)
    outcome = registry.run(
        "fs_move", {"source": str(source), "target": str(workspace / "过不去" / "目标.txt")})
    assert outcome.ok is False
    assert outcome.code in ("fs_move_failed", "fs_write_failed"), outcome.code
    assert source.read_bytes() == before, "失败时源文件必须还在原处且内容不变"
    assert not (workspace / "过不去" / "目标.txt").exists()
    assert not _temps(workspace)


def test_undo_failure_keeps_both_the_current_file_and_the_backup(tmp_path, monkeypatch):
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "流水.txt"
    path.write_text("第一版\n", encoding="utf-8")
    registry = _registry([workspace], workspace)
    assert registry.run(
        "fs_edit", {"path": str(path), "old_text": "第一版", "new_text": "第二版"}).ok is True
    edited = path.read_bytes()
    backups = _backups(workspace, path.name)
    assert backups
    backup_bytes = backups[-1].read_bytes()

    _fail_replace(monkeypatch)
    outcome = registry.run("fs_undo", {"path": str(path)})
    assert outcome.ok is False, "撤销没成功不许报成功"
    assert path.read_bytes() == edited, "撤销失败时目标必须保持撤销前的样子"
    still = _backups(workspace, path.name)
    assert any(item.read_bytes() == backup_bytes for item in still), "备份不许因为撤销失败而丢"
    assert not _temps(workspace)


# ---------------------------------------------------------------- 9. 并发修改

def _edit_hook(module, name, *, gate: threading.Event, done: threading.Event,
               mutate):
    """在读与写之间安排一个**同步交错点**：读完 → 外部改 → 继续。

    只调真实函数，不用 mock 顶替换结果；``mutate`` 在**另一个进程**里改文件
    （进程内写锁不宣称跨进程互斥，所以"检测"必须真的来自落盘证据）。
    """
    original = getattr(module, name)

    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        gate.set()
        assert done.wait(30), "外部修改没有在预算内完成（测试装置失效）"
        return result

    setattr(module, name, wrapped)
    return original


def _mutate_in_another_process(path: Path, payload: bytes) -> None:
    """独立进程写入（真跨进程，不是同进程线程）。"""
    script = (
        "import sys,pathlib\n"
        "p=pathlib.Path(sys.argv[1]);p.write_bytes(bytes.fromhex(sys.argv[2]))\n"
    )
    subprocess.run([sys.executable, "-c", script, str(path), payload.hex()], check=True)


def _run_concurrently(registry, tool, args, *, module, hook_name, payload):
    """在"读已完成、写还没开始"的窗口里，用独立进程改掉目标文件。"""
    gate = threading.Event()
    done = threading.Event()
    target = Path(args["path"])

    def mutate():
        assert gate.wait(30), "读取没有在预算内完成（测试装置失效）"
        _mutate_in_another_process(target, payload)
        done.set()

    thread = threading.Thread(target=mutate, daemon=True)
    thread.start()
    original = _edit_hook(module, hook_name, gate=gate, done=done, mutate=mutate)
    try:
        outcome = registry.run(tool, args)
    finally:
        setattr(module, hook_name, original)
        thread.join(30)
    return outcome


def test_text_edit_detects_an_external_change_between_read_and_commit(tmp_path):
    """读→改之间被别的进程改过：不许拿旧快照把别人的改动盖掉。"""
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "共享笔记.txt"
    path.write_text("原始内容：甲\n", encoding="utf-8")
    registry = _registry([workspace], workspace)
    outcome = _run_concurrently(
        registry, "fs_edit",
        {"path": str(path), "old_text": "原始内容：甲", "new_text": "助手改的：丙"},
        module=__import__("pet.chat.agent_write", fromlist=["x"]),
        hook_name="_read_text_file",
        payload="别人写的内容：乙\n".encode("utf-8"),
    )
    assert outcome.ok is False, "外部改动被旧快照覆盖了，工具还报成功"
    assert outcome.code == "fs_file_changed_on_disk", outcome.code
    assert path.read_bytes() == "别人写的内容：乙\n".encode("utf-8"), "别人的内容必须原样保留"


def test_office_edit_detects_an_external_change_between_read_and_commit(tmp_path):
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "报表.xlsx"
    path.write_bytes(_xlsx_shell())
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml",
                         f'<workbook xmlns="{SSML}"><sheets/></workbook>')
    registry = _registry([workspace], workspace)
    outcome = _run_concurrently(
        registry, "fs_office_edit",
        {"path": str(path), "cell": "A1", "value": "改"},
        module=ox, hook_name="_read_office_bytes", payload=other.getvalue())
    assert outcome.ok is False, "表格在读改之间被换掉，不许照旧写入"
    assert outcome.code == "fs_file_changed_on_disk", outcome.code
    assert path.read_bytes() == other.getvalue()


def test_docx_edit_detects_an_external_change_between_read_and_commit(tmp_path):
    _read_root, workspace = _roots(tmp_path)
    path = workspace / "说明.docx"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>原文</w:t></w:r></w:p></w:body></w:document>'))
    path.write_bytes(buffer.getvalue())
    other = io.BytesIO()
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("word/document.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>别人改的</w:t></w:r></w:p></w:body></w:document>'))
    registry = _registry([workspace], workspace)
    outcome = _run_concurrently(
        registry, "fs_edit",
        {"path": str(path), "old_text": "原文", "new_text": "助手改的"},
        module=__import__("pet.chat.agent_write", fromlist=["x"]),
        hook_name="_read_docx_bytes", payload=other.getvalue())
    assert outcome.ok is False, "Word 在读改之间被换掉，不许照旧写入"
    assert outcome.code == "fs_file_changed_on_disk", outcome.code
    assert path.read_bytes() == other.getvalue()


def test_copy_that_loses_the_source_race_is_rolled_back(tmp_path):
    """复制期间源被改：目标不许留一份"说不清是哪一版"的副本。"""
    _read_root, workspace = _roots(tmp_path)
    source = workspace / "源.csv"
    source.write_text("a,b\n1,2\n", encoding="utf-8")
    registry = _registry([workspace], workspace)
    gate = threading.Event()
    done = threading.Event()
    original = dops._stage_file

    def staged(path, dest_dir, name):
        result = original(path, dest_dir, name)
        gate.set()
        assert done.wait(30)
        return result

    def mutate():
        assert gate.wait(30)
        _mutate_in_another_process(source, "a,b\n9,9\n".encode("utf-8"))
        done.set()

    thread = threading.Thread(target=mutate, daemon=True)
    thread.start()
    dops._stage_file = staged
    try:
        outcome = registry.run(
            "fs_copy", {"source": str(source), "target": str(workspace / "副本.csv")})
    finally:
        dops._stage_file = original
        thread.join(30)
    assert outcome.ok is False
    assert outcome.code == "fs_copy_source_changed", outcome.code
    assert not (workspace / "副本.csv").exists(), "竞态下不许留下来源不明的副本"


def test_pdf_created_then_modified_cannot_be_undone_away(tmp_path):
    """创建后又被改过的 PDF：撤销必须拒绝删（那是别人改的内容）。"""
    _read_root, workspace = _roots(tmp_path)
    registry = _registry([workspace], workspace)
    target = workspace / "生成.pdf"
    created = registry.run(
        "fs_pdf_create", {"path": str(target), "text": "first revision"})
    assert created.ok is True, created.text
    modified = target.read_bytes() + b"\n% user appended\n"
    target.write_bytes(modified)
    outcome = registry.run("fs_undo", {"path": str(target)})
    assert outcome.ok is False
    assert outcome.code == "fs_created_file_changed", outcome.code
    assert target.read_bytes() == modified, "用户改过的文件不许被撤销删掉"


# ---------------------------------------------------------------- 10. 停止 / GUI

class _ScriptedPlanner:
    """只替换**网络**：planner 的 JSON 与最终回答是脚本，工具执行全是真的。

    ``tools`` 是 ``[(name, args), ...]``，按轮次顺序交给**真实** ``ToolRegistry``。
    这样"停止"测的是真实工具循环，不是另一套框架。
    """

    def __init__(self, calls):
        self.calls = list(calls)
        self.executed = []

    def _complete_json(self, payload, config, response_holder):
        if self.executed or not self.calls:
            return {"content": "", "tool_calls": []}
        batch = self.calls.pop(0)
        return {
            "content": "",
            "tool_calls": [
                {"id": f"call{index}", "type": "function",
                 "function": {"name": name, "arguments": _json_args(args)}}
                for index, (name, args) in enumerate(batch)
            ],
        }

    def _stream_answer(self, messages, config, cancel_event, response_holder):
        yield "完成"
        return True


def _json_args(args) -> str:
    import json

    return json.dumps(args, ensure_ascii=False)


def _provider(calls):
    from pet.chat.providers import OpenAICompatibleProvider

    planner = _ScriptedPlanner(calls)

    class Provider(OpenAICompatibleProvider):
        def _complete_json(self, payload, config, response_holder):
            return planner._complete_json(payload, config, response_holder)

        def _stream_answer(self, messages, config, cancel_event, response_holder):
            return planner._stream_answer(messages, config, cancel_event, response_holder)

        def _open(self, payload, config, accept):                   # pragma: no cover
            raise AssertionError("停止/工具测试不许真的发请求")

    provider = Provider()
    provider.planner = planner
    return provider


def _stream_config(workspace, on_call=None):
    """一回合的工具运行环境 + 一个真实的 K1 记录钩子（``on_call`` 用来安排交错）。"""
    from pet.chat.models import ProviderConfig

    runtime = at.AgentRuntime(
        fs_roots=(Path(workspace),), write_root=Path(workspace))
    config = ProviderConfig(provider_id="k4d", model="k4d", api_key="")
    config.agent = runtime

    class _Recorder:
        def note_tool_call(self, name, args, outcome):
            if on_call is not None:
                on_call(name, dict(args or {}), outcome)

        def finish(self, outcome="completed"):
            """与真实 ``WorkRecorder`` 同面：provider 收口时会调它。"""

    config.work_recorder = _Recorder()
    return config


def test_stop_before_the_first_tool_call_runs_no_tool(tmp_path):
    _read_root, workspace = _roots(tmp_path)
    target = workspace / "不该出现.txt"
    provider = _provider([[
        ("fs_write", {"path": str(target), "content": "停止前不该写"}),
    ]])
    config = _stream_config(workspace)
    cancel = threading.Event()
    cancel.set()
    list(provider.stream([{"role": "user", "content": "写个文件"}], config, cancel))
    assert not target.exists(), "已停止的回合不许执行任何未开始的工具"
    assert not any(workspace.iterdir()), "连审计/备份之外的半成品都不许有"


def test_stop_between_two_calls_does_not_run_the_second(tmp_path):
    _read_root, workspace = _roots(tmp_path)
    first = workspace / "第一个.txt"
    second = workspace / "第二个.txt"
    seen: list = []
    cancel = threading.Event()

    def on_call(name, args, outcome):
        seen.append((name, args, bool(outcome.ok)))
        cancel.set()          # 模拟用户点下「停止」

    provider = _provider([[
        ("fs_write", {"path": str(first), "content": "第一个"}),
        ("fs_write", {"path": str(second), "content": "第二个"}),
    ]])
    config = _stream_config(workspace, on_call)
    list(provider.stream([{"role": "user", "content": "写两个文件"}], config, cancel))
    assert first.read_text(encoding="utf-8") == "第一个"
    assert not second.exists(), "停止之后不许再执行下一个工具"
    assert [item[1].get("path") for item in seen] == [str(first)]


def test_a_running_tool_finishes_and_is_not_reported_as_never_happened(tmp_path):
    """已在跑的不可中断本地提交：做完、如实说；停止之后不再提交新的写。"""
    _read_root, workspace = _roots(tmp_path)
    source = workspace / "大源.bin"
    source.write_bytes(b"K4D-PAYLOAD-" * 300000)          # ~3.9 MB：复制要真花一点时间
    target = workspace / "副本.bin"
    blocked = workspace / "停止后不该写.txt"

    provider = _provider([[
        ("fs_copy", {"source": str(source), "target": str(target)}),
        ("fs_write", {"path": str(blocked), "content": "不该写"}),
    ]])
    config = _stream_config(workspace)
    cancel = threading.Event()
    inside = threading.Event()
    proceed = threading.Event()
    original = dops._commit_new_file

    def commit(staged, final_target):
        # K5 返工第 6 条：单文件复制在**发布之前**有检查点（`tx.checkpoint`），
        # 所以"在 staging 里按停"会干净地停下、什么都不发布。本用例要证明的是
        # "**已经在提交段里**的动作做完并如实落地"——交错点因此落在发布段。
        inside.set()
        assert proceed.wait(30), "取消没有在预算内发出（测试装置失效）"
        return original(staged, final_target)

    dops._commit_new_file = commit
    try:
        thread = threading.Thread(
            target=lambda: list(provider.stream(
                [{"role": "user", "content": "复制"}], config, cancel)),
            daemon=True)
        thread.start()
        assert inside.wait(30), "工具没有真正开始（测试装置失效）"
        cancel.set()          # 这就是「停止」按钮做的第一件事
        proceed.set()          # 让已经开始的复制继续跑完（不可中断的本地提交）
        thread.join(60)
    finally:
        dops._commit_new_file = original
    assert not thread.is_alive()
    assert target.exists() and target.read_bytes() == source.read_bytes(), (
        "已经进入提交段的本地复制做完了就必须真的落地：不许『报取消成功、文件却没写』")
    assert not blocked.exists(), "停止之后不许提交新的写"


def test_the_work_record_is_owned_by_the_production_stop_test(tmp_path):
    """终态记录的证据搬到了 `tests/test_agent_stop_terminal.py`（走真实 ChatService.stop()）。

    这里保一个指针：旧写法自己调 `recorder.finish("stopped")` 再断言"记录是 stopped"，
    证明不了产品会把终态收口成 stopped，已经删掉。
    """
    assert Path("tests/test_agent_stop_terminal.py").exists()


@pytest.fixture(scope="module")
def qapp():
    """真实 ``QApplication``：GUI 帧间隔必须在**真的事件循环**上量。"""
    from PySide6.QtWidgets import QApplication

    if not _probe("qt_application", QApplication is not None):
        pytest.skip("没有可用的 QApplication（探针见上）")
    return QApplication.instance() or QApplication([])


def test_gui_ticks_stay_under_100ms_while_a_tool_runs_in_the_worker(tmp_path, qapp):
    """有代表性的重活放到 worker 上跑：GUI 线程的最大帧间隔必须 < 100ms。

    判据来自**真实测量**：QTimer(5ms) 在 GUI 线程上打点，worker 是真实 ``QThread``，
    工具是真实的（12MiB 文本末页全量解码 + 48MB 复制 + PDF 生成）。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    from pet.chat.service import ChatService

    _read_root, workspace = _roots(tmp_path)
    big = workspace / "big.log"
    _big_text(big)
    total_chars = len(big.read_bytes().decode("utf-8"))
    bulk = workspace / "bulk.bin"
    bulk.write_bytes(b"K4D-BULK-" * 5_500_000)             # ~48 MB
    # 一个回合最多 5 轮工具（`chat_agent_tool_rounds`），每轮一个：这 5 轮就是"重活"
    provider = _provider([
        [("fs_read", {"path": str(big), "offset": total_chars - 200, "limit": 200})],
        [("fs_read", {"path": str(big), "offset": total_chars - 400, "limit": 200})],
        [("fs_copy", {"source": str(bulk), "target": str(workspace / "bulk-1.bin")})],
        [("fs_copy", {"source": str(bulk), "target": str(workspace / "bulk-2.bin")})],
        [("fs_pdf_create", {"path": str(workspace / "gui.pdf"),
                            "text": "GUI tick probe line\n" * 4000})],
    ])
    config = _stream_config(workspace)
    service = ChatService(provider=provider)
    gaps: list = []
    stamps: list = []
    timer = QTimer()
    timer.setInterval(5)

    def tick():
        now = time.perf_counter()
        if stamps:
            gaps.append(now - stamps[-1])
        stamps.append(now)

    timer.timeout.connect(tick)
    finished = threading.Event()
    service.finished.connect(lambda *_a: finished.set())
    service.stopped.connect(lambda *_a: finished.set())
    service.error.connect(lambda *_a: finished.set())
    started = time.perf_counter()
    timer.start()
    service.send([{"role": "user", "content": "跑重活"}], config)
    deadline = time.monotonic() + 180
    loop = QEventLoop()
    while not finished.is_set() and time.monotonic() < deadline:
        loop.processEvents(QEventLoop.AllEvents, 10)
        if not service.has_running_workers() and finished.is_set():
            break
    while service.has_running_workers() and time.monotonic() < deadline:
        loop.processEvents(QEventLoop.AllEvents, 10)
    while time.perf_counter() - started < 0.15 and time.monotonic() < deadline:
        loop.processEvents(QEventLoop.AllEvents, 10)
    timer.stop()
    elapsed = time.perf_counter() - started
    assert finished.is_set(), "worker 没有在预算内结束"
    assert gaps, "GUI 定时器一次都没跑起来（测量本身失效）"
    worst = max(gaps)
    p95 = sorted(gaps)[int(len(gaps) * 0.95) - 1] if len(gaps) > 1 else gaps[0]
    print(
        f"GUI-TICK ticks={len(gaps)} window={elapsed * 1000:.0f}ms "
        f"p50={sorted(gaps)[len(gaps) // 2] * 1000:.2f}ms p95={p95 * 1000:.2f}ms "
        f"max={worst * 1000:.2f}ms")
    assert elapsed > 0.10, f"测量窗口只有 {elapsed * 1000:.0f}ms，不足以说明 GUI 停顿"
    assert worst < 0.100, f"GUI 线程出现 {worst * 1000:.0f}ms 的应用内停顿"
    listing = sorted(item.name for item in workspace.iterdir())
    assert "bulk-2.bin" in listing, f"重活没跑完：{listing}"
    assert (workspace / "bulk-2.bin").read_bytes() == bulk.read_bytes()
    assert (workspace / "gui.pdf").read_bytes().startswith(b"%PDF-")


# ---------------------------------------------------------------- 11. 生产装配冒烟

def test_production_assembly_reads_edits_and_undoes_across_families(tmp_path):
    """同一批真实文件经 ``build_agent_runtime`` → ``agent_registry`` 走完整闭环。"""
    from pet.config import Config

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    config = Config(base=config_dir)
    read_root, workspace = _roots(tmp_path)
    config.set("chat_agent_tools", True)
    config.set("chat_agent_write_enabled", True)
    config.set("chat_agent_write_root", str(workspace))
    config.set("chat_agent_fs_roots", str(read_root))

    runtime = at.build_agent_runtime(config, "")
    assert runtime is not None
    registry = at.agent_registry(runtime)

    note = read_root / "笔记.txt"
    note.write_text("第一行\n第二行\n", encoding="utf-8")
    found = registry.run("fs_find", {"pattern": "*.txt", "path": str(read_root)})
    assert found.ok is True and "笔记.txt" in found.text
    read_back = registry.run("fs_read", {"path": "笔记.txt"})     # 相对路径按白名单根解析
    assert read_back.ok is True and "第一行" in read_back.text

    target = workspace / "写.txt"
    assert registry.run("fs_write", {"path": str(target), "content": "初稿"}).ok is True
    assert registry.run(
        "fs_edit", {"path": str(target), "old_text": "初稿", "new_text": "定稿"}).ok is True
    assert target.read_text(encoding="utf-8") == "定稿"
    assert registry.run("fs_undo", {"path": str(target)}).ok is True
    assert target.read_text(encoding="utf-8") == "初稿"

    sheet = workspace / "表.xlsx"
    sheet.write_bytes(_xlsx_shell())
    assert registry.run(
        "fs_office_edit", {"path": str(sheet), "cell": "A1", "value": "改名"}).ok is True
    assert registry.run("fs_document", {"path": str(sheet)}).ok is True
    assert registry.run("fs_undo", {"path": str(sheet)}).ok is True
    assert sheet.read_bytes() == _xlsx_shell()

    pdf_target = workspace / "报告.pdf"
    assert registry.run(
        "fs_pdf_create", {"path": str(pdf_target), "text": "report"}).ok is True
    view = pdf.read_pdf(pdf_target)
    assert view.has_any_text is True
    assert registry.run("fs_undo", {"path": str(pdf_target)}).ok is True
    assert not pdf_target.exists()
