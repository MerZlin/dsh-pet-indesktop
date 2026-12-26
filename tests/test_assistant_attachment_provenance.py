# -*- coding: utf-8 -*-
"""D4.5-A11：附件 **provenance**（源文件 + staged 副本各自的 digest/mime/size/稳定引用）。

要钉住的事实（每条都能独立变红）：

1. 账本里每条引用同时记着**源文件**与**staged 副本**两份事实：源 digest / 源 size /
   staged 工作区相对路径 / staged digest / staged size / staged 当时的**工作区根**——
   副本这份以前只活在内存 `StagedFile` 里，回合结束就丢，于是"模型到底收到了哪一份"
   在事后完全不可查。
2. MIME **有来源标签**：图片按**魔数**判（`image/png`…，扩展名不算），其余按后缀推
   （`mime_source="suffix"`），推不出来就是空 = **未知**，绝不编一个。
3. `file_id` 是**稳定引用**：同一份字节 + 同一个名字，在两轮、两个不同源路径下算出
   同一个 id；内容变了 id 就变。读者因此不必依赖会漂移的绝对路径。
4. **旧记录**（没有这些键的 v1 账本）读出来每个新字段都是"未知"，不是补算一个现值
   把它洗白（与 `legacy` 的既有纪律同一条）。
5. headless 的 `trace` 能读到**同一份** provenance（同一个纯函数，不是各拼一份）。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.assistant import attachment_ref as ref_mod  # noqa: E402
from pet.assistant import attachment_store as store_mod  # noqa: E402
from pet.assistant import harness_attachments as stage_mod  # noqa: E402
from tests.test_assistant_harness_attachments import (  # noqa: E402
    _panel,
    _release,
    _send,
    _staged_files,
)

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2d2b400000000049454e44ae426082"
)
JPEG = bytes.fromhex("ffd8ffe000104a4649460001") + b"\x00" * 8


def workspace_ledger_config(tmp_path: Path):
    from pet.config import Config

    return Config(base=tmp_path / "config-root")


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _store_files(tmp_path: Path, workspace: Path) -> list:
    """直接走 staging + 账本（不经过面板），返回这一轮的 `StagedFile`。"""
    turn_dir = workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-a11"
    turn_dir.mkdir(parents=True, exist_ok=True)
    return turn_dir


# ---------------------------------------------------------------- 1. 两份事实
def test_the_ledger_records_the_staged_copy_beside_the_source(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = tmp_path / "notes.txt"
        source.write_text("源文件的内容", encoding="utf-8")
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)

        # 账本按**这一轮记账的身份**读（Harness 回合是 `session:<token>`），不是另算的
        # 产品会话 id——那个分裂正是这条用例原来红的原因（写在这里、读在另一本）。
        ledger = panel._attachment_ledger()
        records = ledger.turns()
        assert records, "这一轮必须落一条记录"
        refs = records[-1].refs
        assert len(refs) == 1, refs
        ref = refs[0]

        staged = _staged_files(workspace)
        assert len(staged) == 1, staged
        copy = staged[0]

        assert ref.digest == _sha(source), "源文件 digest"
        assert ref.size == source.stat().st_size, "源文件 size"
        assert ref.staged_path == copy.relative_to(workspace).as_posix(), (
            f"staged 副本的工作区相对路径：{ref.staged_path}")
        assert ref.staged_digest == _sha(copy), "staged 副本 digest（不是源文件的）"
        assert ref.staged_size == copy.stat().st_size, "staged 副本 size"
        assert Path(ref.staged_root).resolve() == workspace.resolve(), (
            f"staged 当时的工作区根：{ref.staged_root}")
        assert ref.file_id.startswith("attachment:"), ref.file_id
    finally:
        _release(panel)


def test_the_source_and_the_copy_carry_different_digests_when_the_copy_differs(tmp_path):
    """复制后再改源文件：账本里两份 digest 必须各自成立，不许一份冒充另一份。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-a11").mkdir(parents=True)
    source = tmp_path / "table.csv"
    source.write_text("a,1\nb,2\n", encoding="utf-8")

    result = stage_mod.stage(workspace, "turn-a11", [source])
    assert result.ok, result.problems
    copy = result.files[0]
    source.write_text("a,9\n", encoding="utf-8")           # 发送之后源文件被改
    ledger = store_mod.AttachmentLedger(workspace_ledger_config(tmp_path), "sess-provenance")
    refs, _notes = ledger._build_refs("turn-a11", [source], staged=result)
    ref = refs[0]
    assert ref.staged_digest == _sha(copy.path), "副本 digest 是副本的"
    assert ref.digest == _sha(source), "源 digest 是**现在**那份（既有语义不变）"
    assert ref.staged_digest != ref.digest, "两份事实不能混成一份"


# ---------------------------------------------------------------- 2. MIME 与来源
def test_an_image_mime_comes_from_the_magic_bytes_and_never_from_the_name(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-a11").mkdir(parents=True)

    png = tmp_path / "photo.png"
    png.write_bytes(PNG)
    lying = tmp_path / "actually-a-jpeg.png"      # 名字说是 PNG，字节是 JPEG
    lying.write_bytes(JPEG)
    result = stage_mod.stage(workspace, "turn-a11", [png, lying])
    assert result.ok, result.problems
    by_name = {staged.name: staged for staged in result.files}

    ledger = store_mod.AttachmentLedger(workspace_ledger_config(tmp_path), "sess-provenance")
    built, _notes = ledger._build_refs("turn-a11", [png, lying], staged=result)
    refs = {ref.name: ref for ref in built}
    assert refs["photo.png"].mime == "image/png"
    assert refs["photo.png"].mime_source == "magic"
    assert refs["actually-a-jpeg.png"].mime == "image/jpeg", (
        "mime 由字节决定：一个扩展名是 .png 的 JPEG 就是 JPEG")
    assert refs["actually-a-jpeg.png"].mime_source == "magic"
    assert by_name["photo.png"].size == len(PNG)


def test_a_non_image_mime_is_labelled_as_suffix_derived_and_never_invented(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-a11").mkdir(parents=True)
    text = tmp_path / "readme.txt"
    text.write_text("hello", encoding="utf-8")
    unknown = tmp_path / "blob.zzz"
    unknown.write_bytes(b"\x00\x01\x02")
    result = stage_mod.stage(workspace, "turn-a11", [text, unknown])
    assert result.ok, result.problems

    ledger = store_mod.AttachmentLedger(workspace_ledger_config(tmp_path), "sess-provenance")
    built, _notes = ledger._build_refs("turn-a11", [text, unknown], staged=result)
    refs = {ref.name: ref for ref in built}
    assert refs["readme.txt"].mime == "text/plain"
    assert refs["readme.txt"].mime_source == "suffix", "后缀推出来的必须标明来源"
    assert refs["blob.zzz"].mime == "", "推不出来就是未知，不许编一个"
    assert refs["blob.zzz"].mime_source == ""


# ---------------------------------------------------------------- 3. 稳定引用
def test_the_file_id_is_stable_across_turns_and_paths_but_changes_with_content(tmp_path):
    first = ref_mod.stable_file_id("报告.docx", "sha256:" + "a" * 64)
    second = ref_mod.stable_file_id("报告.docx", "sha256:" + "a" * 64)
    assert first == second and first.startswith("attachment:")
    assert ref_mod.stable_file_id("报告.docx", "sha256:" + "b" * 64) != first
    assert ref_mod.stable_file_id("另一个.docx", "sha256:" + "a" * 64) != first
    # 纯函数、与路径无关：同一个名字+同一份字节，换台机器/换个目录仍然是同一 id。
    assert ref_mod.stable_file_id("", "") == ref_mod.stable_file_id("", "")


# ---------------------------------------------------------------- 4. 旧记录
def test_a_legacy_ledger_record_reads_every_new_field_as_unknown(tmp_path):
    panel, _service, cfg = _panel(tmp_path) if False else (None, None, None)
    # 直接造一份"老版本写的"账本：只有 name/kind/digest/path/size/legacy。
    from pet.config import Config

    config = Config(base=tmp_path / "config-root")
    ledger = store_mod.AttachmentLedger(config, "legacy-session")
    path = ledger.path
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 1,
        "turns": [{
            "turn_id": "turn:old",
            "session_id": "legacy-session",
            "text": "旧的一轮",
            "display_text": "旧的一轮",
            "created_at": "2026-01-01T00:00:00+00:00",
            "refs": [{"name": "old.txt", "kind": "text",
                      "digest": "d" * 64, "path": "D:/old/old.txt", "size": 12}],
        }],
    }, ensure_ascii=False), encoding="utf-8")

    records = store_mod.AttachmentLedger(config, "legacy-session").turns()
    assert len(records) == 1
    ref = records[0].refs[0]
    # 旧记录：新的四个 provenance 键一律"未知"，不补算、不猜。
    assert ref.staged_path == ""
    assert ref.staged_digest == ""
    assert ref.staged_size == 0
    assert ref.staged_root == ""
    assert ref.mime == ""
    assert ref.mime_source == ""
    assert ref.file_id == ""
    # 既有语义一位不变：有 digest 的旧记录仍然 verifiable，且能按源路径重试。
    assert ref.verifiable is True
    assert ref.retry_path() == "D:/old/old.txt"


# ---------------------------------------------------------------- 5. headless
def test_headless_reads_the_same_provenance_from_the_ledger(tmp_path):
    from pet.agent_headless import trace_attachments
    from pet.config import Config

    config = Config(base=tmp_path / "config-root")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "notes.txt"
    source.write_text("给 headless 看的", encoding="utf-8")
    (workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-h").mkdir(parents=True)
    result = stage_mod.stage(workspace, "turn-h", [source])
    assert result.ok, result.problems

    ledger = store_mod.AttachmentLedger(config, "headless-session")
    recorded = ledger.record(turn_id="turn-h", text="看图", display_text="看图",
                             paths=[source], staged=result)
    assert recorded.accepted, recorded.reason

    rows = trace_attachments(config, "headless-session")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["name"] == "notes.txt"
    assert row["turnId"] == "turn-h"
    assert row["stagedDigest"] == result.files[0].digest
    assert row["stagedPath"] == result.files[0].relative
    assert row["sourceDigest"] == ref_mod.digest_of(source)
    assert row["mime"] == "text/plain"
    # 没有记录的会话：空列表（是"没有"，不是"读不到"）。
    assert trace_attachments(config, "never-used") == []

# ---------------------------------------------------------------- 6. 重试幂等
def test_recording_the_same_turn_twice_keeps_one_record_with_the_same_provenance(tmp_path):
    """同一轮重记一次（重试/重开面板）→ 仍然只有一条，且副本事实不变。"""
    from pet.config import Config

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = Config(base=tmp_path / "config-root")
    source = tmp_path / "report.txt"
    source.write_text("同一份输入", encoding="utf-8")
    (workspace / stage_mod.ATTACHMENTS_DIR_NAME / "turn-same").mkdir(parents=True)
    staged = stage_mod.stage(workspace, "turn-same", [source])
    assert staged.ok, staged.problems

    ledger = store_mod.AttachmentLedger(config, "sess-same")
    for _ in range(2):
        assert ledger.record(turn_id="turn-same", text="同一句", display_text="同一句",
                             paths=[source], staged=staged).accepted

    records = store_mod.AttachmentLedger(config, "sess-same").turns()
    assert len(records) == 1, f"同一轮只能有一条记录：{records}"
    ref = records[0].refs[0]
    assert ref.staged_digest == staged.files[0].digest
    assert ref.staged_path == staged.files[0].relative
    # 重试判据不受新字段影响：源文件还在、指纹一致 → 仍可原样重发。
    resolution = ref_mod.resolve(ref)
    assert resolution.status == ref_mod.OK_ORIGINAL, resolution
