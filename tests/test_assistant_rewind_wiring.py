# -*- coding: utf-8 -*-
"""回合回退的**接线**：写侧捕获 + 回合收口 + `/undo` + 回合卡上的入口。

上一批（TURN-REWIND）交付的是内核：`pet/assistant/turn_rewind.py` 的快照/收口/恢复
全部要**调用方**自己调，所以工具写文件时**一条快照都不会留**。这一族盯的是"接上以后
用户到底能不能把这一轮撤回去"，而不是"某个字段有没有被赋值"：

1. **每一类落盘都被捕获**：新增（`fs_write` 建新文件）、覆盖（`fs_write`/`fs_edit`
   改旧文件）、删除（`fs_move` 把源搬走）在同一回合里各来一次，`/undo` 之后三者都
   回到改前状态；
2. **捕获在落盘之前、收口在落盘之后**：用探针 sink 读"capture 那一刻盘上是什么"，
   顺序错了（先写后拍）就是"改后"被当成"改前"，恢复等于什么都没撤；
3. **一轮收口之后不许有未收口条目**：否则恢复会以"不敢猜"拒绝，用户看到的是
   「撤不回来」而不是「撤回来了」；
4. **绝不覆盖用户的新内容**：回合之后用户手改过那份文件 → 明确拒绝，内容照旧；
5. **快照被淘汰就说"不可恢复"**，不许崩；
6. **未收口的回合拒绝并说明原因**（崩溃窗口的既定策略，不放宽）；
7. **`/undo` 只碰这一轮改过的文件**：别的回合写的文件一个字节都不动；
8. **既有 `fs_undo`（单文件撤销）行为不变**，而且没有快照边界时**一条快照都不留**
   （调度器直接调 `write_tools` 的那条装配面）；
9. **快照本身坏掉不许挡住写文件**：旁路失败 fail-open，写盘照常。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402
import stat  # noqa: E402

import pytest  # noqa: E402

from pet.assistant import commands as commands_mod  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from pet.chat.agent_tools import AgentRuntime, agent_registry  # noqa: E402
from pet.config import Config  # noqa: E402

SESSION = "s-wire"
TURN = "t-wire"


# ---------------------------------------------------------------- 小工具
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cfg(tmp_path: Path) -> Config:
    return Config(base=tmp_path / "cfg")


def _workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "ws"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _sink(cfg, turn_id=TURN, session_id=SESSION):
    return rewind_mod.TurnRewind(cfg, session_id, turn_id)


def _registry(cfg, workspace, *, turn_id=TURN, session_id=SESSION):
    """照 `turn.prepare_turn` 的形状装一个运行环境（sink 挂在 runtime 上）。"""
    sink = _sink(cfg, turn_id, session_id)
    runtime = AgentRuntime(
        write_root=Path(workspace), fs_roots=(),
        turn_uid=str(turn_id), session_id=str(session_id), rewind=sink,
    )
    return agent_registry(runtime), sink


def _run(registry, name, args):
    outcome = registry.run(name, args)
    assert outcome is not None, "run 必须返回 ToolOutcome"
    assert outcome.text or outcome.code, outcome
    return outcome


def _snapshot_dirs(cfg) -> list:
    """配置目录下所有叫 ``rewind`` 的目录（有没有接线，用它一句话说清）。"""
    root = Path(str(getattr(cfg, "dir", "") or ""))
    if not root.exists():
        return []
    return [path for path in root.rglob("rewind") if path.is_dir()]


# ---------------------------------------------------------------- 1. 一轮三类改动
def test_a_turn_that_creates_overwrites_and_deletes_is_fully_undone(tmp_path):
    """红线：一轮里新增 / 覆盖 / 删除各一处 → 撤回之后三者都回到改前。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    _write(workspace / "配置.txt", "改前的配置\n")
    _write(workspace / "旧稿.txt", "会被搬走的旧稿\n")
    registry, sink = _registry(cfg, workspace)

    assert _run(registry, "fs_write", {
        "path": "报告.md", "content": "# 本轮新写的报告\n"}).ok
    assert _run(registry, "fs_write", {
        "path": "配置.txt", "content": "改后的配置\n"}).ok
    moved = _run(registry, "fs_move", {
        "source": "旧稿.txt", "target": "归档/旧稿.txt"})
    assert moved.ok, moved.text

    # 回合收口：把"改成了什么样"定稿（这里就是 panel 在终态做的那一步）
    sink.settle(close=True)
    kinds = {Path(change.path).name: change.kind for change in sink.changes()}
    assert kinds["报告.md"] == rewind_mod.KIND_CREATE
    assert kinds["配置.txt"] == rewind_mod.KIND_OVERWRITE
    assert kinds["旧稿.txt"] == rewind_mod.KIND_DELETE
    assert all(change.restorable for change in sink.changes()), (
        "收口之后每一条都必须可恢复：%r" % (sink.changes(),))

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok, report.reason
    assert report.restored + report.already == len(sink.changes())
    assert not (workspace / "报告.md").exists(), "这一轮新增的文件要撤掉"
    assert _read(workspace / "配置.txt") == "改前的配置\n", "覆盖要回到改前"
    assert _read(workspace / "旧稿.txt") == "会被搬走的旧稿\n", "删掉的文件要回来"
    assert not (workspace / "归档" / "旧稿.txt").exists(), "移动出来的新位置也要撤掉"


def test_capture_happens_before_the_write_and_settle_after_it(tmp_path):
    """顺序判据：capture 那一刻盘上还是**改前**，settle 那一刻才是改后。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    target = _write(workspace / "a.txt", "v1\n")

    calls: list = []

    class _Spy:
        def __init__(self):
            self.enabled = True

        def capture(self, paths):
            calls.append(("capture", Path(str(target)).read_text(encoding="utf-8")))

        def settle(self, paths=None, close=False):
            calls.append(("settle", Path(str(target)).read_text(encoding="utf-8")))

    runtime = AgentRuntime(
        write_root=Path(workspace), fs_roots=(), turn_uid=TURN,
        session_id=SESSION, rewind=_Spy())
    registry = agent_registry(runtime)
    assert _run(registry, "fs_write", {
        "path": "a.txt", "content": "v2\n"}).ok

    assert calls == [("capture", "v1\n"), ("settle", "v2\n")], (
        "落盘之前要拍改前、落盘之后才收口：%r" % (calls,))


def test_every_file_primitive_of_one_tool_call_is_captured(tmp_path):
    """`fs_move` 一次动两个位置（源删掉、目标新建），两条都要有账。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    _write(workspace / "src.txt", "搬我之前\n")
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_move", {
        "source": "src.txt", "target": "dst.txt"}).ok
    sink.settle(close=True)
    names = {Path(change.path).name for change in sink.changes()}
    assert names == {"src.txt", "dst.txt"}, names


def test_a_failed_write_leaves_no_unsettled_entry(tmp_path):
    """写失败也是"这一轮的事实"：条目收口（可恢复 / 已是改前），不留未收口的一轮。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    # 只读目标：写一定失败，而且失败发生在**落盘那一段里**（快照已经拍过）。
    target = _write(workspace / "ro.txt", "改前的样子\n")
    os.chmod(target, stat.S_IREAD)
    try:
        registry, sink = _registry(cfg, workspace)
        outcome = _run(registry, "fs_write", {
            "path": "ro.txt", "content": "写不进去\n"})
        assert not outcome.ok
        changes = sink.changes()
        assert changes, "拍过快照就要有账（否则连「改过什么」都答不出）"
        assert all(change.restorable for change in changes), changes
        sink.settle(close=True)
        report = rewind_mod.restore_turn(cfg, SESSION, TURN)
        assert report.ok, report.reason
        assert report.already == len(changes), report
        assert _read(target) == "改前的样子\n"
    finally:
        os.chmod(target, stat.S_IWRITE)


# ---------------------------------------------------------------- 2. 外部改动拒绝
def test_restore_refuses_when_the_user_edited_the_file_after_the_turn(tmp_path):
    """红线：这一轮之后用户又手改过那份文件 → 拒绝，而且**不覆盖**他的新内容。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    target = _write(workspace / "note.md", "改前\n")
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_write", {"path": "note.md", "content": "改后\n"}).ok
    sink.settle(close=True)

    _write(target, "用户后来又手改了一行\n")     # 回合之后的外部改动
    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok is False
    assert report.refused >= 1
    blocked = [item for item in report.results
               if item.status == rewind_mod.STATUS_REFUSED]
    assert blocked and blocked[0].code == rewind_mod.CODE_TARGET_CHANGED
    assert blocked[0].reason == rewind_mod.REASONS[rewind_mod.CODE_TARGET_CHANGED]
    assert _read(target) == "用户后来又手改了一行\n", "绝不覆盖用户的新内容"


# ---------------------------------------------------------------- 3. 淘汰 / 未收口
def test_an_evicted_snapshot_says_unrecoverable_instead_of_crashing(tmp_path):
    """红线：快照被淘汰 → 明确「不可恢复」，不是抛异常也不是静默成功。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    _write(workspace / "old.txt", "最早的改前\n")
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_write", {"path": "old.txt", "content": "最早改后\n"}).ok
    sink.settle(close=True)

    # 后面再来 12 个回合：最旧的那一轮整轮淘汰（MAX_TURNS = 12）
    for index in range(int(rewind_mod.MAX_TURNS) + 1):
        other = _write(workspace / f"pad-{index}.txt", "x\n")
        later = _sink(cfg, f"t-pad-{index:02d}")
        later.capture([other])
        later.settle(close=True)

    assert rewind_mod.list_changes(cfg, SESSION, TURN) == () or all(
        change.kind == rewind_mod.KIND_TURN_EVICTED
        for change in rewind_mod.list_changes(cfg, SESSION, TURN))

    report = rewind_mod.restore_turn(cfg, SESSION, TURN)
    assert report.ok is False
    assert report.code == rewind_mod.CODE_EVICTED
    assert report.reason == rewind_mod.REASONS[rewind_mod.CODE_EVICTED]
    assert _read(workspace / "old.txt") == "最早改后\n", "淘汰之后什么都没变"


def test_an_unsettled_turn_is_refused_with_its_own_reason(tmp_path):
    """红线：未收口（崩在写与收口之间）→ 拒绝并说明原因，绝不猜。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    target = _write(workspace / "half.txt", "改前\n")
    sink = _sink(cfg, "t-crash")
    sink.capture([target])
    # 进程在这里被杀：没有 settle，盘上也不是我们写出来的那一份
    _write(target, "崩之后的样子\n")

    report = rewind_mod.restore_turn(cfg, SESSION, "t-crash")
    assert report.ok is False
    assert report.code == rewind_mod.CODE_UNVERIFIED
    assert report.reason == rewind_mod.REASONS[rewind_mod.CODE_UNVERIFIED]
    assert "没收口" in report.reason, report.reason
    assert _read(target) == "崩之后的样子\n"


# ---------------------------------------------------------------- 4. 只碰本轮
def test_restore_of_one_turn_never_touches_another_turns_files(tmp_path):
    """红线：`/undo` 只撤这一轮；另一个回合改的文件一个字节都不动。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    _write(workspace / "a.txt", "A 改前\n")
    _write(workspace / "b.txt", "B 改前\n")

    first, _sink_a = _registry(cfg, workspace, turn_id="t-a")
    assert _run(first, "fs_write", {"path": "a.txt", "content": "A 改后\n"}).ok
    _sink_a.settle(close=True)

    second, _sink_b = _registry(cfg, workspace, turn_id="t-b")
    assert _run(second, "fs_write", {"path": "b.txt", "content": "B 改后\n"}).ok
    _sink_b.settle(close=True)

    report = rewind_mod.restore_turn(cfg, SESSION, "t-a")
    assert report.ok, report.reason
    assert _read(workspace / "a.txt") == "A 改前\n"
    assert _read(workspace / "b.txt") == "B 改后\n", "别的回合的改动不许跟着回退"


# ---------------------------------------------------------------- 5. 既有行为不变
def test_without_a_rewind_sink_no_snapshot_is_written(tmp_path):
    """调度器那条装配面（直接调 `write_tools`）一条快照都不许留。"""
    from pet.chat.agent_write import fs_undo, fs_write

    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    fs_write({"path": "s.txt", "content": "v1\n"}, workspace)
    fs_write({"path": "s.txt", "content": "v2\n"}, workspace)
    assert _snapshot_dirs(cfg) == []
    fs_undo({"path": "s.txt"}, workspace)
    assert _read(workspace / "s.txt") == "v1\n", "单文件撤销的语义不许变"
    assert _snapshot_dirs(cfg) == []


def test_the_existing_single_file_undo_still_works_inside_a_turn(tmp_path):
    """`fs_undo` 在回合里照旧按自己的账本干活（两条账互不覆盖）。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    registry, sink = _registry(cfg, workspace)
    assert _run(registry, "fs_write", {"path": "u.txt", "content": "v1\n"}).ok
    assert _run(registry, "fs_write", {"path": "u.txt", "content": "v2\n"}).ok
    assert _run(registry, "fs_undo", {"path": "u.txt"}).ok
    assert _read(workspace / "u.txt") == "v1\n", "单文件撤销立刻生效"
    sink.settle(close=True)
    # 回合级账本记的是"这一轮开始时是什么"（那时文件还不存在）
    kinds = [change.kind for change in sink.changes()]
    assert rewind_mod.KIND_CREATE in kinds


def test_a_broken_snapshot_never_blocks_the_write(tmp_path):
    """快照是旁路：它坏了，写文件照样写（fail-open），坏消息只在日志里。"""
    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)

    class _Broken:
        enabled = True

        def capture(self, paths):
            raise RuntimeError("snapshot boom")

        def settle(self, paths=None, close=False):
            raise RuntimeError("settle boom")

    runtime = AgentRuntime(
        write_root=Path(workspace), fs_roots=(), turn_uid=TURN,
        session_id=SESSION, rewind=_Broken())
    registry = agent_registry(runtime)
    outcome = _run(registry, "fs_write", {"path": "ok.txt", "content": "正文\n"})
    assert outcome.ok, outcome.text
    assert _read(workspace / "ok.txt") == "正文\n"


# ---------------------------------------------------------------- 6. 装配点
def test_prepare_turn_hands_the_sink_to_the_runtime(tmp_path):
    """`prepare_turn` 必须把绑定好的 sink 交给运行环境（否则写工具拿不到它）。"""
    from pet.assistant import turn as turn_mod

    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    plan = turn_mod.prepare_turn(cfg, user_text="改个文件")
    sink = getattr(plan.runtime, "rewind", None)
    assert sink is not None, "助手回合必须挂上回合级快照"
    assert sink.enabled
    assert sink.turn_id == str(plan.user_message.message_id)
    assert sink.session_id == str(plan.session.session_id)


def test_a_non_assistant_session_gets_no_sink(tmp_path):
    """非助手命名空间的会话（角色/普通 AI）一个快照对象都不许挂。"""
    from pet.assistant import turn as turn_mod
    from pet.chat.models import ChatSession

    cfg = _cfg(tmp_path)
    workspace = _workspace(tmp_path)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    assistant = turn_mod.prepare_turn(cfg, user_text="改个文件")
    assert getattr(assistant.runtime, "rewind", None) is not None, (
        "对照组：助手回合是挂上的")
    stranger = ChatSession(
        session_id="s-stranger", character_id="some-role",
        provider_id="p", system_prompt="")
    plan = turn_mod.prepare_turn(cfg, user_text="角色扮演", session=stranger)
    assert plan.runtime is not None
    assert getattr(plan.runtime, "rewind", None) is None


# ---------------------------------------------------------------- 7. `/undo` 声明
def test_the_registry_declares_undo_and_it_takes_no_argument():
    registry = commands_mod.CommandRegistry()
    spec = registry.get("undo")
    assert spec is not None, "/undo 必须在声明表里"
    assert spec.takes_argument is False
    assert spec.danger == commands_mod.DANGER_DESTRUCTIVE
    assert spec.confirm.strip(), "会动文件的命令必须带确认问句"
    assert "/undo" in commands_mod.render_help(registry)
    assert "/undo" in commands_mod.render_help(registry, name="undo")
