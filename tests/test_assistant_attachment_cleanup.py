# -*- coding: utf-8 -*-
"""D4.5-A11：**staged 副本的生命周期**——会话/回合删除触发的清理与删除后的回落。

recon 的缺口：`<workspace>/.dsh-attachments/<turn>/` 只有"按回合数留最近 8 个"这一条
节流，**会话删除、清空对话都没有清理路径**（连账本文件本身都留着），于是删掉的会话
仍占着工作区里的字节，且新一轮同名会话可能捡到别人的残留。

这一批要钉住：

1. **删会话 → 该会话的 staged 副本、账本、快照一起走**；**别的会话一份都不动**。
2. **删回合**（`discard_turns`，会话删除与"清空对话"共用的原语）只动点名的回合。
3. **不跟符号链接删除**：链接指向的外面那份字节必须仍在，并且**如实报一条问题**。
4. **幂等**：第二次删除 0 个、0 问题（不是报错，也不是又删一遍）。
5. **删除结果可读**：`DiscardResult` 有删了几个目录、释放多少字节、账本/快照是否删掉、
   逐条问题；面板删会话后状态行说得出"释放了多少字节"。
6. 边界：0 字节附件、超长文件名、超单轮预算（那一轮根本不发、也不落账）都各有一条。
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
    _terminal_view,
)
from tests.test_assistant_panel import _seed_sessions  # noqa: E402
from tests.test_assistant_rewind_dirs import _make_dir_link, _remove_dir_link  # noqa: E402


def _seeded_current_session(panel, title: str = "带附件的一条") -> str:
    """造一条**真的落盘**的会话并选中它。

    Harness 分支不写老会话库（那是既有设计），所以"删会话/清空对话"这两个入口必须先有
    一份真的会话文件与消息；否则测的就不是产品路径，而是"仓库里没有这条会话"。
    """
    from pet.assistant.harness_session import session_token

    ids = _seed_sessions(panel.config, [(title, "第一条消息")])
    panel._harness_lane.assistant().client().sessions.add(session_token(ids[0]))
    panel.refresh_sessions()
    panel.select_session(ids[0])
    return ids[0]


def _turn_dir(workspace: Path, turn_id: str) -> Path:
    return workspace / stage_mod.ATTACHMENTS_DIR_NAME / turn_id


def _seed_session_turn(tmp_path: Path, workspace: Path, session_id: str, turn_id: str,
                       *, name: str = "a.txt", content: str = "内容") -> store_mod.AttachmentLedger:
    """直接走 staging + 账本，模拟"这个会话的这一轮发过一个附件"。"""
    source = tmp_path / f"{session_id}-{name}"
    source.write_text(content, encoding="utf-8")
    _turn_dir(workspace, turn_id).mkdir(parents=True, exist_ok=True)
    result = stage_mod.stage(workspace, turn_id, [source])
    assert result.ok, result.problems
    ledger = store_mod.AttachmentLedger(workspace_ledger_config(tmp_path), session_id)
    recorded = ledger.record(turn_id=turn_id, text="带附件的一轮", display_text="带附件的一轮",
                             paths=[source], staged=result)
    assert recorded.accepted, recorded.reason
    return ledger


def workspace_ledger_config(tmp_path: Path):
    from pet.config import Config

    return Config(base=tmp_path / "config-root")


# ---------------------------------------------------------------- 1. 回合
def test_discarding_one_turn_leaves_the_other_turns_alone(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace_ledger_config(tmp_path)
    ledger = _seed_session_turn(tmp_path, workspace, "sess-a", "turn-one")
    # 同一会话的第二轮
    source = tmp_path / "second.txt"
    source.write_text("第二份", encoding="utf-8")
    _turn_dir(workspace, "turn-two").mkdir(parents=True, exist_ok=True)
    staged = stage_mod.stage(workspace, "turn-two", [source])
    assert staged.ok, staged.problems
    ledger.record(turn_id="turn-two", text="第二轮", display_text="第二轮",
                  paths=[source], staged=staged)

    result = store_mod.discard_turns(config, "sess-a", ["turn-one"])

    assert result.ok, result.problems
    assert [Path(path).name for path in result.removed_dirs] == ["turn-one"], result.removed_dirs
    assert not _turn_dir(workspace, "turn-one").exists(), "点名的那一轮必须真的没了"
    assert _turn_dir(workspace, "turn-two").is_dir(), "别的一轮一份都不许动"
    assert result.freed_bytes > 0
    remaining = [record.turn_id
                 for record in store_mod.AttachmentLedger(config, "sess-a").turns()]
    assert remaining == ["turn-two"], f"账本里那一轮也要走：{remaining}"


# ---------------------------------------------------------------- 2. 会话
def test_deleting_a_session_removes_its_staged_copies_ledger_and_snapshots(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace_ledger_config(tmp_path)
    ledger = _seed_session_turn(tmp_path, workspace, "sess-a", "turn-a")
    snapshots = ledger.files_root
    assert snapshots is not None
    snapshots.mkdir(parents=True, exist_ok=True)
    (snapshots / "turn-a").mkdir()
    (snapshots / "turn-a" / "clip.png").write_bytes(b"x" * 32)

    # 另一个会话：同样有一轮 staged，必须完好无损
    other = _seed_session_turn(tmp_path, workspace, "sess-b", "turn-b", name="b.txt")

    result = store_mod.discard_session(config, "sess-a")

    assert result.ok, result.problems
    assert not _turn_dir(workspace, "turn-a").exists()
    assert not ledger.path.exists(), "账本文件也要走"
    assert not snapshots.exists(), "剪贴板快照目录也要走"
    assert _turn_dir(workspace, "turn-b").is_dir(), "别的会话的副本不许动"
    assert other.path.exists(), "别的会话的账本不许动"
    assert result.ledger_removed and result.snapshots_removed
    assert result.freed_bytes >= 32

    # 幂等：第二次什么都不删、也不报错
    again = store_mod.discard_session(config, "sess-a")
    assert again.ok and again.removed_dirs == () and again.ledger_removed is False


# ---------------------------------------------------------------- 3. 符号链接
def test_a_linked_turn_directory_is_not_followed_and_is_reported(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace_ledger_config(tmp_path)
    ledger = _seed_session_turn(tmp_path, workspace, "sess-link", "turn-link")

    outside = tmp_path / "outside-precious"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("这份字节不在工作区里，删会话不许碰到它", encoding="utf-8")
    link = _turn_dir(workspace, "turn-link")
    # 把这一轮的目录换成一条通往工作区之外的链接
    for child in sorted(link.glob("*")):
        child.unlink()
    link.rmdir()
    _make_dir_link(link, outside)

    try:
        result = store_mod.discard_session(config, "sess-link")
        assert result.ok is False, "链接必须留下一条问题（不许静默跳过）"
        assert any("链接" in problem for problem in result.problems), result.problems
        assert keep.read_text(encoding="utf-8").startswith("这份字节")
    finally:
        if link.exists() or link.is_symlink():
            _remove_dir_link(link)


# ---------------------------------------------------------------- 4. 面板路径
def test_deleting_a_session_from_the_panel_frees_the_staged_copies(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        session_id = _seeded_current_session(panel)
        source = tmp_path / "报告.txt"
        source.write_text("面板这一轮带的附件", encoding="utf-8")
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)
        session_id = panel._current_session_id()
        staged = _staged_files(workspace)
        assert staged, "这一轮必须真的复制进工作区"
        before = sum(path.stat().st_size for path in staged)
        # 回合必须先收口（在跑的会话不许删，这是既有规则）
        lane.on_terminal(_terminal_view(lane))

        from pet.assistant.harness_session import session_token

        assert panel.delete_session(session_id) is False
        assert panel.session_delete_confirm.is_open()
        panel.session_delete_confirm.confirm_button.click()
        assert fake.client().invalidations == [(session_token(session_id), 'delete')]

        assert _staged_files(workspace) == [], "会话删了，它的 staged 副本也必须走"
        ledger = store_mod.AttachmentLedger(panel.config, session_token(session_id))
        assert not ledger.path.exists(), "账本文件也要走"
        report = panel.attachment_discard_report()
        assert report is not None and report.freed_bytes >= before, report
        assert "释放" in panel.state_text() or "字节" in panel.state_text(), panel.state_text()
    finally:
        _release(panel)


def test_clearing_the_conversation_frees_the_staged_copies(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        _seeded_current_session(panel, "要被清空的一条")
        source = tmp_path / "素材.txt"
        source.write_text("清空对话之前的那一份", encoding="utf-8")
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)
        session_id = panel._current_session_id()
        assert _staged_files(workspace)
        # 清空对话同样只在空闲时允许
        lane.on_terminal(_terminal_view(lane))

        from pet.assistant.harness_session import session_token

        sentence = panel.clear_current_conversation()
        assert fake.client().invalidations == [(session_token(session_id), 'clear')]
        assert sentence.startswith("已清空这段对话"), sentence
        assert "释放" in sentence, f"清空结果要说清释放了多少字节：{sentence}"

        assert _staged_files(workspace) == [], "清空对话之后副本也不该留着"
        ledger = store_mod.AttachmentLedger(panel.config, session_token(session_id))
        assert ledger.turns() == (), "账本里那些轮次已经没有对应的消息了"
    finally:
        _release(panel)


# ---------------------------------------------------------------- 5. 边界
def test_a_zero_byte_attachment_keeps_its_provenance_and_is_discarded(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace_ledger_config(tmp_path)
    empty = tmp_path / "空文件.txt"
    empty.write_bytes(b"")
    _turn_dir(workspace, "turn-empty").mkdir(parents=True)
    staged = stage_mod.stage(workspace, "turn-empty", [empty])
    assert staged.ok, staged.problems
    ledger = store_mod.AttachmentLedger(config, "sess-empty")
    assert ledger.record(turn_id="turn-empty", text="空文件", display_text="空文件",
                         paths=[empty], staged=staged).accepted

    ref = store_mod.AttachmentLedger(config, "sess-empty").turns()[0].refs[0]
    assert ref.size == 0 and ref.staged_size == 0
    assert ref.digest == hashlib.sha256(b"").hexdigest()
    assert ref.staged_digest == ref.digest

    assert store_mod.discard_session(config, "sess-empty").ok
    assert not _turn_dir(workspace, "turn-empty").exists()


def test_a_long_file_name_keeps_a_provenance_that_points_at_the_real_copy(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace_ledger_config(tmp_path)
    long_name = "很长的名字" * 13 + ".txt"          # 65 字符（约 200 UTF-8 字节，低于 POSIX 255 字节 NAME_MAX）
    source = tmp_path / long_name
    source.write_text("长名字的一份", encoding="utf-8")
    _turn_dir(workspace, "turn-long").mkdir(parents=True)
    staged = stage_mod.stage(workspace, "turn-long", [source])
    assert staged.ok, staged.problems
    ledger = store_mod.AttachmentLedger(config, "sess-long")
    assert ledger.record(turn_id="turn-long", text="长名字", display_text="长名字",
                         paths=[source], staged=staged).accepted

    ref = store_mod.AttachmentLedger(config, "sess-long").turns()[0].refs[0]
    copy = workspace / ref.staged_path
    assert copy.is_file(), f"provenance 指的那份副本必须真的在：{ref.staged_path}"
    assert len(copy.name) <= stage_mod._NAME_MAX_CHARS
    assert store_mod.discard_session(config, "sess-long").ok
    assert not _turn_dir(workspace, "turn-long").exists()


def test_a_turn_whose_staging_exceeded_the_budget_writes_no_ledger_and_no_residue(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    big = tmp_path / "big.bin"
    big.write_bytes(b"\x00" * (stage_mod.MAX_STAGE_BYTES + 1))
    result = stage_mod.stage(workspace, "turn-big", [big])
    assert not result.ok
    assert any("预算" in problem for problem in result.problems), result.problems
    assert not _turn_dir(workspace, "turn-big").exists(), "超预算那一轮不许留残骸"


def test_a_traversing_turn_id_cannot_reach_outside_the_attachment_root(tmp_path):
    """`../..` 这样的回合名解析不到任何东西：不许删到附件根之外的文件。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace_ledger_config(tmp_path)
    _seed_session_turn(tmp_path, workspace, "sess-up", "turn-normal")
    precious = tmp_path / "precious.txt"
    precious.write_text("附件根之外的东西", encoding="utf-8")

    result = store_mod.discard_turns(config, "sess-up",
                                     ["../../precious.txt", "..", ".", "turn-normal"])

    assert precious.read_text(encoding="utf-8") == "附件根之外的东西"
    assert [Path(path).name for path in result.removed_dirs] == ["turn-normal"], result.removed_dirs
    assert _turn_dir(workspace, "turn-normal").exists() is False
