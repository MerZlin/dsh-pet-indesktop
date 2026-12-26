# -*- coding: utf-8 -*-
"""助手线的收口（S6）：任务记录、记忆写入、关闭时的在途收口。

三块：
1. **任务记录抽屉**：只展示 `character="assistant"` 的条目（两侧都验），空态安静；
2. **记忆写入**：「记住：…」指令与「钉为记忆」都写**助手自己的** memory.json，
   绝不把角色记忆导进来；
3. **关闭收口**：在飞回合被放弃时向执行协调器发布回合失效（迟到的执行请求按
   `turn_superseded` 硬拒），并且**已落盘的消息不丢**。
"""

from __future__ import annotations

import json
import os
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (  # noqa: E402
    QCoreApplication,
    QEvent,
    QObject,
    QPoint,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

app = QApplication.instance() or QApplication([])

from pet.assistant import notes as asst_notes  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant.status_glyph import StatusGlyph  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
import sys


def _pump() -> None:
    for _ in range(3):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _Worker(QObject):
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.running = False

    def isRunning(self):  # noqa: N802
        return self.running

    def wait(self, _ms=0):
        return True


class _Service(QObject):
    started = Signal(str)
    delta = Signal(str, str)
    finished = Signal(str, str)
    error = Signal(str, str)
    stopped = Signal(str)
    activity = Signal(str, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.provider = object()          # 与 ChatService 同面：压缩要用它发请求
        self.sent = []
        self.worker = _Worker()
        self._workers = [self.worker]

    def send(self, messages, config, request_id=None):
        self.sent.append((list(messages), config, request_id))
        return request_id

    def stop(self):
        pass

    def detach(self):
        pass

    def has_running_workers(self):
        return self.worker.isRunning()

    def shutdown(self):
        return True


def _cfg(tmp_path):
    return Config(base=tmp_path)


# ------------------------------------------------------------------ 任务记录
def _write_audit(config_dir: Path, rows: list[dict]) -> Path:
    path = Path(config_dir) / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")
    return path


def _row(kind: str, turn: str, session: str, ts: str) -> dict:
    return {"ts": ts, "character": kind, "tool": "fs_list", "args": {},
            "ok": True, "code": "", "result_chars": 1, "duration_ms": 5.0,
            "turn": turn, "session": session}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def test_task_log_lists_only_assistant_tasks(tmp_path):
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [ChatMessage("user", "整理下载里的截图", message_id="t-assistant")]
    store.save(session)
    store.flush()

    role_store = asst_session.store(cfg)
    role_session = role_store.create("shenshen", "p", "角色人设")
    role_session.messages = [ChatMessage("user", "角色的任务", message_id="t-role")]
    role_store.save(role_session)
    role_store.flush()

    _write_audit(Path(cfg.dir), [
        _row("assistant", "t-assistant", session.session_id, _now_iso()),
        _row("shenshen", "t-role", role_session.session_id, _now_iso()),
    ])

    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        labels = drawer.labels()
        assert len(labels) == 1
        assert "整理下载里的截图" in labels[0]
        assert all("角色的任务" not in text for text in labels)
    finally:
        drawer.deleteLater()


def test_task_log_empty_state_is_quiet(tmp_path):
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        assert drawer.task_count() == 0
        assert drawer.empty_hint_visible()
        # 空态是安静的两行：一句"没有记录" + 一句去哪看（复审 P2 补的引导）。
        # UI 打磨二轮把它拆成两层（标题 / 说明），文案一个字没少、也没多：
        # 原来读的是同一枚 label 的两行，现在读的是两枚 label 各一行。
        assert drawer.empty_title.text().startswith("还没有任务记录"), (
            drawer.empty_title.text())
        assert "这里会留下记录" in drawer.empty_label.text(), (
            drawer.empty_label.text())
        assert drawer.day_headers() == []
        assert drawer.error_label.isHidden(), "空态不该显示错误提示"
    finally:
        drawer.deleteLater()


def test_task_log_groups_its_rows_by_day(tmp_path):
    """任务行按日期分组：组头是「今天 / 昨天」，失败行带非颜色的 ✗ 标记。

    `load_day` 平时只回一天，分组是**呈现契约**（它不该假设"永远只有今天"）；
    这里直接给它两天的任务，钉住组头与不合并的行为。
    """
    from datetime import datetime, timedelta

    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer
    from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool

    cfg = _cfg(tmp_path)
    now = datetime.now().astimezone()
    tasks = (
        TimelineTask(
            kind="turn", started=now, title="今天整理下载",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=3.0),)),
        TimelineTask(
            kind="turn", started=now - timedelta(days=1), title="昨天跑测试",
            tools=(TimelineTool(name="exec", ok=False, duration_ms=9.0,
                                code="exec_denied_by_user"),)),
    )
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(day=now.date(), tasks=tasks)
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh(now=now)
        assert drawer.day_headers() == ["今天", "昨天"]
        labels = drawer.labels()
        assert len(labels) == 2
        assert "今天整理下载" in labels[0]
        assert "昨天跑测试" in labels[1]
        # 拒绝不是故障：**图画成停下（短横）**，不是失败（叉）。
        # 2026-11-21 设置批把文字记号 `✓/✗/⊘` 换成自绘 StatusGlyph：文字里不再有记号，
        # 所以判据也升级成"读图形形态 + 读文字结论"两件事，比原来只读一个字符更强。
        assert "你拒绝了" in labels[1], labels[1]
        assert "⊘" not in labels[1] and "✗" not in labels[1], (
            f"状态记号应当由 StatusGlyph 画，不该再回到文字里：{labels[1]!r}")
        denied_row = drawer.row_widgets()[1]
        _ = denied_row.time_label          # 行内容按需建：先摸一下，再找里面的图形
        glyph = denied_row.findChild(StatusGlyph)
        assert glyph is not None, "任务行没有状态图形"
        assert glyph.state() == "stopped", (
            f"「你拒绝了」要画成停下，不是失败：{glyph.state()}")
        assert not drawer.empty_hint_visible()
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


def test_task_log_does_not_inherit_anonymous_rows(tmp_path):
    """助手时间线用**严格归属**：没有 character 的老行属于角色历史，不属于助手。

    `load_day` 的默认口径是"匿名行属于所有人"（升级不许丢历史，对角色是对的）。
    助手照抄这一口径就会把角色早期那些匿名行全部继承下来，任务记录里出现别人的
    工具记录。所以助手这一侧必须走严格策略。
    """
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    anonymous = _row("assistant", "", "", _now_iso())
    anonymous.pop("character")
    _write_audit(Path(cfg.dir), [anonymous])

    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        assert drawer.task_count() == 0, drawer.labels()
        assert drawer.empty_hint_visible()
    finally:
        drawer.deleteLater()


def test_task_log_shows_the_failure_reason_verbatim(tmp_path):
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [ChatMessage("user", "跑一下测试", message_id="t-fail")]
    store.save(session)
    store.flush()
    row = _row("assistant", "t-fail", session.session_id, _now_iso())
    row.update(ok=False, code="exec_denied_by_user")
    _write_audit(Path(cfg.dir), [row])

    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "跑一下测试" in text
        assert "已拒绝" in text or "拒绝" in text
    finally:
        drawer.deleteLater()


# ------------------------------------------------------------------ 记忆写入
def test_remember_command_writes_the_assistant_memory(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.set_input_text("记住：我的报告都放桌面/周报")
        panel.send_message()
        app.processEvents()

        entries = asst_session.memory(cfg).load()
        assert any("桌面/周报" in e["text"] for e in entries)
        # 不发给模型（「记住：」是本地指令，与 AI 对话同一口径）
        assert service.sent == []
        # 回执要看得见
        assert "记住" in panel.state_text() or "记住" in panel._bubbles[-1].text()
        # 角色记忆一条都不许被导入
        from pet.chat.memory import ChatMemory, memory_path

        assert ChatMemory(memory_path(cfg.dir, cfg.instance_id, "shenshen")).load() == []
    finally:
        panel.deleteLater()
        _pump()


def test_pin_writes_the_reply_text_into_the_assistant_memory(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.set_input_text("帮我记住结论")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.finished.emit(rid, "结论：周五下午三点交报告")
        app.processEvents()

        assert panel.pin_last_reply() is True
        entries = asst_session.memory(cfg).load()
        assert any("周五下午三点" in e["text"] for e in entries)
    finally:
        panel.deleteLater()
        _pump()


def test_remember_rejects_credentials_without_writing(tmp_path):
    memory = asst_session.memory(_cfg(tmp_path))
    result = asst_notes.remember(memory, "我的 key 是 sk-abcdefghijklmnopqrstuvwxyz012345")
    assert result.kind == asst_notes.REMEMBER_REJECTED
    assert memory.load() == []
    assert "凭据" in result.reply or "没存" in result.reply


def test_remember_returns_structured_created_existing_and_rejected_results(tmp_path):
    memory = asst_session.memory(_cfg(tmp_path))
    created = asst_notes.remember(memory, "我的报告都放桌面/周报")
    assert created.kind == asst_notes.REMEMBER_CREATED
    assert created.created and not created.existing
    assert created.state_text == "已记下"

    existing = asst_notes.remember(memory, "我的报告都放桌面/周报")
    assert existing.kind == asst_notes.REMEMBER_EXISTING
    assert existing.existing and not existing.created
    assert existing.state_text == "本来就记得"

    rejected = asst_notes.remember(memory, "我的 key 是 sk-abcdefghijklmnopqrstuvwxyz012345")
    assert rejected.kind == asst_notes.REMEMBER_REJECTED
    assert rejected.state_text == "没记下"
    assert len(memory.load()) == 1


# ------------------------------------------------------------------ 关闭收口
class _Coordinator:
    """只实现**原子**入口：关窗时撤销本窗口自己的回合，不许去切换别人的当前回合。"""

    def __init__(self):
        self.cancelled: list[tuple[str, str]] = []
        self.superseded: list[str] = []

    def cancel_turn(self, turn_uid, origin="user", *, reason="cancelled"):
        self.cancelled.append((str(turn_uid), str(origin)))
        return ()

    def request_turn_supersede(self, turn_uid, **_kwargs):
        self.superseded.append(str(turn_uid))
        return ()


class _Runtime:
    def __init__(self, coordinator, turn_uid="t-close"):
        self.exec_coordinator = coordinator
        self.turn_uid = turn_uid


def test_busy_close_preserves_execution_but_explicit_stop_supersedes_it(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    coordinator = _Coordinator()
    try:
        panel.set_input_text("跑个长任务")
        panel.send_message()
        rid = service.sent[-1][2]
        service.started.emit(rid)
        service.worker.running = True
        panel._active_runtime = _Runtime(coordinator)

        panel.close()
        _pump()

        assert panel.isHidden(), "K6B2：busy 关窗只隐藏，执行继续"
        assert coordinator.cancelled == [], "busy 关窗不得撤销本窗口仍在跑的执行"
        assert coordinator.superseded == [], "busy 关窗也不得切换其他来源的当前回合"

        panel.show()
        panel.stop_message()
        _pump()
        assert coordinator.cancelled == [("t-close", "user")], (
            f"显式停止必须撤销**本窗口这一回合**的执行（迟到的提交要能被硬拒）：{coordinator.cancelled}")
        assert coordinator.superseded == [], (
            f"停止不许切换 user 来源的当前回合（那会把别的窗口的回合一起作废）："
            f"{coordinator.superseded}")
    finally:
        if service.worker.running:
            service.worker.running = False
            service.worker.finished.emit()
        _pump()


def test_close_keeps_the_already_persisted_user_message(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    session_id = panel.session.session_id
    try:
        panel.set_input_text("这条必须留下来")
        panel.send_message()
        panel.close()
        _pump()

        store = asst_session.store(cfg)
        store.flush()
        session = store.load(session_id, asst_session.character_id())
        assert session is not None, "关窗前已落盘的会话不许丢"
        assert [m.content for m in session.messages] == ["这条必须留下来"]
    finally:
        if service.worker.running:
            service.worker.running = False
            service.worker.finished.emit()
        _pump()


# ------------------------------------------------------------------ 摘要/压缩
def test_compaction_is_scheduled_without_roleplay(tmp_path, monkeypatch):
    """助手摘要按 chat 同一条纪律调度：`roleplay_active=False`、不传场景锚点。"""
    from pet.assistant import panel as panel_mod
    from pet.assistant.panel import AssistantPanel
    from pet.chat import compaction as compaction_mod

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    calls: list[dict] = []

    def _fake_schedule(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(compaction_mod, "schedule_compaction", _fake_schedule)
    try:
        panel.set_input_text("继续干活")
        panel.send_message()
        app.processEvents()
        assert calls, "发送后应安排一次滚动摘要"
        kwargs = calls[-1]
        assert kwargs["roleplay_active"] is False
        assert kwargs["character_id"] == asst_session.character_id()
        assert kwargs["scene_anchor"] == "" if "scene_anchor" in kwargs else True
        assert kwargs["provider_config"] is service.sent[-1][1]
    finally:
        panel.deleteLater()
        _pump()


def test_compaction_failure_does_not_break_the_turn(tmp_path, monkeypatch):
    from pet.assistant.panel import AssistantPanel
    from pet.chat import compaction as compaction_mod

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    monkeypatch.setattr(compaction_mod, "schedule_compaction",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    try:
        panel.set_input_text("还会发出去吗")
        panel.send_message()
        app.processEvents()
        assert service.sent, "摘要调度失败不许拦住请求"
    finally:
        panel.deleteLater()
        _pump()


def test_compaction_result_refreshes_the_in_memory_snapshot(tmp_path):
    from pet.assistant.panel import AssistantPanel

    cfg = _cfg(tmp_path)
    service = _Service()
    panel = AssistantPanel(cfg, service=service)
    try:
        panel.set_input_text("第一轮")
        panel.send_message()
        rid = service.sent[-1][2]
        service.finished.emit(rid, "好")
        app.processEvents()

        summary = {"text": "摘要：聊过第一轮", "covered": []}
        panel.session.summary = {}          # 盘上那份是后台写的，内存先模拟为旧
        store = asst_session.store(cfg)
        disk_session = store.load(panel.session.session_id, asst_session.character_id())
        disk_session.summary = summary
        store.save(disk_session)
        store.flush()

        panel._on_compaction_applied(panel.session.session_id, summary, "")
        assert panel.session.summary.get("text") == "摘要：聊过第一轮"
    finally:
        panel.deleteLater()
        _pump()


def test_task_log_speaks_plain_language_and_newest_first(tmp_path):
    """任务记录说人话：工具名/结果码映射成用户动作，统一时间倒序（最新在上）。"""
    from datetime import datetime

    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer
    from pet.chat.agent_timeline import TimelineDay, TimelineTask, TimelineTool

    cfg = _cfg(tmp_path)
    now = datetime.now().astimezone()
    early = now.replace(hour=9, minute=5, second=0, microsecond=0)
    late = now.replace(hour=15, minute=40, second=0, microsecond=0)
    tasks = (
        TimelineTask(kind="turn", started=early, title="整理下载",
                     tools=(TimelineTool(name="fs_list", ok=True, duration_ms=3.0),
                            TimelineTool(name="fs_write", ok=True, duration_ms=4.0))),
        TimelineTask(kind="turn", started=late, title="跑一次命令",
                     tools=(TimelineTool(name="exec_shell", ok=False, duration_ms=9.0,
                                         code="exec_denied_by_user"),)),
    )
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(day=now.date(), tasks=tasks)
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh(now=now)
        rows = drawer.row_widgets()
        assert len(rows) == 2
        # 时间倒序：15:40 的那条在上面
        assert "跑一次命令" in rows[0].row_text()
        assert "整理下载" in rows[1].row_text()
        # 工具名与结果码都说人话
        assert "执行命令" in rows[0].row_text()
        assert "你拒绝了" in rows[0].row_text()
        assert "exec_shell" not in rows[0].row_text()
        assert "exec_denied_by_user" not in rows[0].row_text()
        assert "列目录" in rows[1].row_text() and "写文件" in rows[1].row_text()
        # 行不可点（没有跳转能力就不做可点暗示）
        assert rows[0].property("clickable") in (None, False)
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


# --------------------------------------------------------- B6 任务记录视觉
def _timeline_day(tasks, now):
    from pet.chat.agent_timeline import TimelineDay

    return TimelineDay(day=now.date(), tasks=tasks)


def _drawer_with(tmp_path, tasks, now):
    """按给定的 TimelineTask 列表造一个已刷新的任务记录抽屉。"""
    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer

    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: _timeline_day(tasks, now)
    drawer = TaskLogDrawer(_cfg(tmp_path))
    drawer.refresh(now=now)
    task_log_mod.load_day = original
    return drawer


@pytest.mark.skipif(sys.platform != "win32", reason="像素或字体度量断言按 Windows 字体基线校准")
def test_b6_rows_are_forty_eight_tall_with_a_mono_time_on_the_right(tmp_path):
    """§3 任务记录：行高跟设置行同一档（`theme.SETTINGS_ROW_MIN_H`）、时间 12 等宽**右对齐**、标题 13/600。

    行高不写死数字：设置行 token 调整（44→48→56）时这一档一起走，不出现两处口径。
    """
    from datetime import datetime

    from pet.assistant import theme
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (
        TimelineTask(kind="turn", started=now.replace(hour=9, minute=12, second=0),
                     title="整理下载文件夹里的截图",
                     tools=(TimelineTool(name="fs_list", ok=True, duration_ms=12.0),)),
    ), now)
    try:
        row = drawer.row_widgets()[0]
        # 抽屉平时活在面板里（样式表挂在外层窗口上）：单独量字号时把同一份样式挂上
        from pet.assistant import theme as asst_theme

        drawer.setStyleSheet(asst_theme.stylesheet(None))
        drawer.resize(380, 420)
        drawer.show()
        app.processEvents()
        from pet.assistant import task_log as task_log_mod

        assert row.minimumHeight() == task_log_mod.TASK_ROW_HEIGHT == theme.SETTINGS_ROW_MIN_H, row.minimumHeight()
        assert theme.SETTINGS_ROW_MIN_H <= row.height() <= 70, row.height()

        clock = row.findChild(QLabel, "assistantTaskLogTime")
        assert clock is not None and clock.text() == "09:12"
        assert clock.font().family() == theme.mono_family(), clock.font().family()
        assert clock.alignment() & Qt.AlignmentFlag.AlignRight, "时间列右对齐"
        assert clock.font().pixelSize() == theme.AUX_PX

        title = row.findChild(QLabel, "assistantTaskLogTitle")
        title.ensurePolished()
        assert title.font().pixelSize() == theme.LIST_TITLE_PX, title.font().pixelSize()
        # 2026-11-21 设置批：标题字重从 600 收到 500（与设置行同一档）
        assert title.font().weight() == title.font().Weight.Medium, (
            title.font().weight())
    finally:
        drawer.deleteLater()


def test_b6_the_denied_marker_is_not_red_and_rows_have_no_tile(tmp_path):
    """你拒绝的那条用 `⊘ 你拒绝了`（不红）；行底不再是一块浅色瓦片。"""
    from datetime import datetime

    from pet.assistant import theme
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (
        TimelineTask(kind="turn", started=now.replace(hour=10, minute=3, second=0),
                     title="跑一次 pytest",
                     tools=(TimelineTool(name="exec_shell", ok=False, duration_ms=9.0,
                                         code="exec_denied_by_user"),)),
    ), now)
    try:
        row = drawer.row_widgets()[0]
        # A5-tail2：行内容改成"进视口/拿到焦点才建"，`findChild` 只能找到已经建出来的
        # 子控件；`row.detail_label` 会在读它的时候把内容建出来（同一个控件、同一套
        # objectName），所以断言的内容一字未动。
        detail = row.detail_label
        assert detail is not None
        assert detail.objectName() == "assistantTaskLogDetail"
        # 记号是**画的**（StatusGlyph），文字里只有结论：读图形形态 + 读文字，两件事都钉住。
        assert "你拒绝了" in detail.text() or "已拒绝" in detail.text(), detail.text()
        assert "⊘" not in detail.text() and "✗" not in detail.text(), (
            f"记号不该回到文字里：{detail.text()!r}")
        glyph = row.findChild(StatusGlyph)
        assert glyph is not None, "任务行没有状态图形"
        assert glyph.state() == "stopped", (
            f"拒绝要画成停下（短横），不是失败（叉）：{glyph.state()}")
        # 颜色来自样式表令牌：拒绝行是 WARN_TEXT，不是 FAIL_TEXT
        sheet = row.styleSheet()
        assert sheet == "" or theme.FAIL_TEXT not in sheet
        assert row.property("denied") is True
    finally:
        drawer.deleteLater()


def test_b6_the_date_header_sticks_to_the_top_while_scrolling(tmp_path):
    """组头吸附：往下滚过组头之后，当前那一组的标题要停在她上方（不是跟着滚走）。"""
    from datetime import datetime, timedelta

    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    tasks = []
    for day in (0, 0, 0, 1, 1, 1):
        tasks.append(TimelineTask(
            kind="turn",
            started=(now - timedelta(days=day)).replace(hour=10, minute=3, second=0),
            title=f"任务 {day}-{len(tasks)}",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=5.0),)))
    drawer = _drawer_with(tmp_path, tuple(tasks), now)
    try:
        drawer.resize(380, 320)
        drawer.show()
        app.processEvents()
        assert drawer.day_headers() == ["今天", "昨天"]
        bar = drawer.scroll.verticalScrollBar()
        bar.setValue(bar.maximum() // 2)
        app.processEvents()
        sticky = drawer.sticky_header()
        assert sticky is not None, "要有那条停住的组头"
        assert not sticky.isHidden()
        assert sticky.text() in drawer.day_headers()
        assert drawer.scroll.viewport().mapTo(drawer, sticky.mapTo(drawer, sticky.rect().topLeft())) is not None
        top = sticky.mapTo(drawer.scroll.viewport(), sticky.rect().topLeft()).y()
        assert top <= 2, f"组头要贴住视口顶：{top}"
    finally:
        drawer.deleteLater()


def test_b6_empty_state_is_vertically_centred(tmp_path):
    """空态垂直居中（不是贴在列表最上面一行）。"""
    from datetime import datetime

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (), now)
    try:
        drawer.resize(380, 480)
        drawer.show()
        app.processEvents()
        assert drawer.empty_hint_visible()
        centre_gap = abs(
            drawer.empty_label.mapTo(drawer, drawer.empty_label.rect().center()).y()
            - drawer.height() // 2)
        assert centre_gap <= drawer.height() // 6, centre_gap
    finally:
        drawer.deleteLater()


def test_b6_hover_reveals_a_menu_with_copy_summary(tmp_path):
    """悬停出 `⋯`；它只有「复制摘要」（没有跳转后端，不做 ↗ 假跳转）。"""
    from datetime import datetime

    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    drawer = _drawer_with(tmp_path, (
        TimelineTask(kind="turn", started=now.replace(hour=9, minute=12, second=0),
                     title="整理下载文件夹里的截图",
                     tools=(TimelineTool(name="fs_list", ok=True, duration_ms=12.0),)),
    ), now)
    try:
        row = drawer.row_widgets()[0]
        assert row.menu_button is not None
        assert row.menu_button.isHidden(), "默认不收悬停不显示"
        row.set_hovered(True)
        app.processEvents()
        assert not row.menu_button.isHidden()
        menu = row.build_menu()
        try:
            labels = [action.text() for action in menu.actions() if not action.isSeparator()]
            assert labels == ["复制摘要"], labels
            menu.actions()[0].trigger()
        finally:
            menu.deleteLater()
        clipboard = QGuiApplication.clipboard()
        assert "整理下载文件夹里的截图" in clipboard.text()
        row.set_hovered(False)
        app.processEvents()
        assert row.menu_button.isHidden()
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- A5 任务记录
# A5（2026-10-29）：`_TaskRow` 的 `⋯` 不许只在鼠标悬停时出现——焦点进入行也要露出，
# 并且能键盘打开菜单；副标题的 objectName 从历史名字 `assistant-drawer-summary`
# （抽屉早撤了）改成真实语义 `assistant-page-summary`。


def _a5_drawer(tmp_path, tasks, *, now=None, truncated=False, load_error=None):
    """建一个真实的 `TaskLogDrawer` 并读一次：读侧是产品代码，只换 `load_day` 的返回。"""
    from pet.assistant import task_log as task_log_mod
    from pet.assistant.task_log import TaskLogDrawer
    from pet.chat.agent_timeline import TimelineDay

    now = now or datetime.now().astimezone()
    original = task_log_mod.load_day
    if load_error is not None:
        def _boom(*_args, **_kwargs):
            raise load_error
        task_log_mod.load_day = _boom
    else:
        task_log_mod.load_day = lambda *_a, **_k: TimelineDay(
            day=now.date(), tasks=tuple(tasks), tasks_truncated=truncated)
    drawer = TaskLogDrawer(_cfg(tmp_path))
    try:
        drawer.refresh(now=now)
    finally:
        task_log_mod.load_day = original
    return drawer


def _a5_task(*, title="整理下载文件夹", hour=9):
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    return TimelineTask(
        kind="turn",
        started=now.replace(hour=hour, minute=12, second=0, microsecond=0),
        title=title,
        tools=(TimelineTool(name="fs_list", ok=True, duration_ms=12.0,
                            duration_provided=True),),
        total_ms=12.0,
        total_provided=True,
    )


def test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover(tmp_path):
    """只在 `enterEvent` 显露 = 键盘用户永远看不见这枚按钮（A5 落法第 5 条）。"""
    drawer = _a5_drawer(tmp_path, [_a5_task()])
    try:
        drawer.resize(420, 320)
        drawer.show()
        _pump()
        row = drawer.row_widgets()[0]
        # 前置条件必须**显式建立**，不能靠「窗口刚弹出来总是干净的」。全量运行时
        # `QApplication` 里可能残留上一个测试的光标位置或活动窗口，这一行一建出来就
        # 可能已经处于悬停/焦点态——那时 `⋯` 本来就**应该**露出（A5 落法第 5 条），
        # 断言会红但产品没错。所以先把两条前置条件摆平再测焦点通道。
        drawer.refresh_btn.setFocus(Qt.FocusReason.TabFocusReason)
        row.set_hovered(False)
        _pump()
        assert not row.is_hovered(), "前置条件：这一行不在悬停态"
        assert not row.hasFocus(), "前置条件：焦点不在这一行"
        assert row.menu_button.isHidden(), "默认（不悬停、不聚焦）不显示"
        assert row.focusPolicy() & Qt.FocusPolicy.TabFocus, "行本身要 Tab 得到"

        row.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert not row.menu_button.isHidden(), "焦点进入行必须露出 `⋯`"
    finally:
        drawer.close()
        drawer.deleteLater()


def test_a5_the_focused_row_keeps_its_menu_button_when_the_mouse_leaves(tmp_path):
    """当前行保持可见：鼠标走开（焦点还在这一行）不许把按钮收回去。"""
    drawer = _a5_drawer(tmp_path, [_a5_task()])
    try:
        drawer.resize(420, 320)
        drawer.show()
        _pump()
        row = drawer.row_widgets()[0]
        row.setFocus(Qt.FocusReason.TabFocusReason)
        row.set_hovered(True)
        _pump()
        row.set_hovered(False)
        _pump()
        assert not row.menu_button.isHidden(), "焦点还在这一行，按钮不该消失"
    finally:
        drawer.close()
        drawer.deleteLater()


def test_a5_tab_walks_from_a_row_into_its_own_menu_button(tmp_path):
    """真实 Tab 链：行 → 该行的 `⋯` → 下一行 …（不靠 `setFocus` 走捷径）。

    同时钉住"离开这一行就收回去"：焦点从 `⋯` 走到下一行时，行本身收不到 FocusOut，
    所以按钮自己的焦点进出必须也触发重算——否则一页 60 行会留下一串常显的 `⋯`。
    """
    from PySide6.QtTest import QTest

    drawer = _a5_drawer(tmp_path, [_a5_task(hour=9), _a5_task(title="跑一遍测试", hour=10)])
    try:
        drawer.resize(460, 360)
        drawer.show()
        _pump()
        seen: list[tuple[str, str]] = []
        for _ in range(8):
            current = QApplication.focusWidget() or drawer
            QTest.keyClick(current, Qt.Key.Key_Tab)
            _pump()
            widget = QApplication.focusWidget()
            assert widget is not None
            seen.append((type(widget).__name__, widget.objectName()))

        assert ("_TaskRow", "assistantTaskLogRow") in seen, seen
        index = seen.index(("_TaskRow", "assistantTaskLogRow"))
        assert seen[index + 1] == ("QPushButton", "assistantTaskLogMenu"), (
            f"行后面紧跟着的必须是它自己的 `⋯`：{seen}")

        visible = [row for row in drawer.row_widgets() if not row.menu_button.isHidden()]
        assert len(visible) <= 1, f"离开行的 `⋯` 没有收回去：{len(visible)} 个还亮着"
    finally:
        drawer.close()
        drawer.deleteLater()


def test_a5_the_row_menu_opens_from_the_keyboard(tmp_path):
    """Space / Enter 走按钮自己的 `clicked` → `_show_menu`（菜单真的被打开过一次）。

    顺带钉住"菜单开着的时候按钮不许自己收回去"：`QMenu.exec()` 会把焦点拿走，若按钮
    跟着焦点一起藏起来，菜单关掉之后焦点就回不到它（`_menu_open` 就是为此存在的）。
    """
    from PySide6.QtTest import QTest

    drawer = _a5_drawer(tmp_path, [_a5_task()])
    try:
        drawer.resize(420, 320)
        drawer.show()
        _pump()
        row = drawer.row_widgets()[0]
        row.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert not row.menu_button.isHidden()
        assert row.menu_button.focusPolicy() & Qt.FocusPolicy.TabFocus

        opened: list = []
        visible_while_open: list = []

        class _StubMenu:
            def exec(self, *_args):        # `_show_menu` 里唯一会阻塞的那一步
                opened.append(1)
                visible_while_open.append(not row.menu_button.isHidden())

            def deleteLater(self):
                pass

        row.build_menu = lambda *_a, **_k: _StubMenu()
        row.menu_button.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        QTest.keyClick(row.menu_button, Qt.Key.Key_Space)
        _pump()
        assert opened == [1], "键盘没能打开这一行的菜单"
        assert visible_while_open == [True], "菜单开着时按钮把自己藏起来了"
        assert not row.menu_button.isHidden(), "菜单关掉之后按钮要还在（焦点回得来）"
    finally:
        drawer.close()
        drawer.deleteLater()


def test_a5_a_read_failure_is_never_dressed_up_as_an_empty_state(tmp_path):
    """读取失败 ≠ 没有记录：说清错误，不装空、不装忙。

    技术原文（`OSError: …`）**不上屏**，进悬停——`human_error` 那条纪律
    （`tests/test_assistant_human_error.py`）钉死了"类名/Errno 不进可见句"，
    所以这里判两件事：可见句点名"读取失败"、原文在 `toolTip()` 里查得到。
    """
    drawer = _a5_drawer(tmp_path, (), load_error=OSError("审计文件读不了"))
    try:
        assert not drawer.error_label.isHidden()
        assert "没能读取任务记录" in drawer.error_label.text()
        assert "重新读取任务记录" in drawer.error_label.text()
        assert "OSError" in drawer.error_label.toolTip(), drawer.error_label.toolTip()
        assert "OSError" not in drawer.error_label.text(), (
            f"技术原文不许端上屏：{drawer.error_label.text()!r}")
        assert drawer.empty_hint_visible() is False, "读不到不等于「今天还没有任务」"
        assert drawer.task_count() == 0
    finally:
        drawer.deleteLater()


def test_a5_a_truncated_day_says_the_list_is_only_the_recent_ones(tmp_path):
    """截断要写出来：60 条上限命中时说"只显示最近的"，不假装这是全部。"""
    drawer = _a5_drawer(tmp_path, [_a5_task()], truncated=True)
    try:
        assert "只显示最近的" in drawer.subtitle.text(), drawer.subtitle.text()
        assert len(drawer.row_widgets()) == 1
    finally:
        drawer.deleteLater()


def test_a5_the_subtitle_is_named_for_the_page_not_the_retired_drawer(tmp_path):
    """`assistant-drawer-summary` 是历史名字（抽屉早撤了）：改成语义名，QSS 同步。"""
    from pathlib import Path

    drawer = _a5_drawer(tmp_path, [_a5_task()])
    try:
        assert drawer.subtitle.objectName() == "assistant-page-summary"
        assert drawer.findChild(QLabel, "assistant-drawer-summary") is None
        sheet = (Path(__file__).resolve().parents[1] / "pet" / "assistant"
                 / "assistant_styles.qss").read_text(encoding="utf-8")
        assert "QLabel#assistant-page-summary" in sheet
        assert "assistant-drawer-summary" not in sheet, "旧选择器不许留成孤儿"
    finally:
        drawer.deleteLater()


# ------------------------------------------------- A5-tail：渲染成本（2026-10-30）
# A5 收口后实测（a5-perf.json，三档一致）：任务记录页首开 67.9–68.2 ms、热开
# 61.6–63.0 ms、单次渲染 61.7–63.0 ms（p95 到 74.8）。归因实测（a5tail-probe*）：
# 30 行 × 6 个控件**每次渲染都拆了重造** = 构造 25.0 + 析构 9.5 + 可见挂载 41.8 ms
# （其中 QSS 规则匹配 ≈23 ms、wordWrap 文本排版 ≈8 ms、`⋯` 按钮 ≈3.5 ms）。
# 改成行复用后单次渲染落到个位数毫秒；下面这组用例锁住"便宜"与"复用没把可达性/
# 悬停态弄脏"两件事。

A5TAIL_RENDER_BUDGET_MS = 30.0
A5TAIL_TASK_COUNT = 30


def _a5tail_tasks(count=A5TAIL_TASK_COUNT):
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()
    return tuple(
        TimelineTask(
            kind="turn",
            started=now - timedelta(minutes=5 * index),
            title=f"整理第 {index} 个文件夹里的截图",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=8.0 + index,
                                duration_provided=True),
                   TimelineTool(name="fs_write", ok=True, duration_ms=3.0,
                                duration_provided=True)),
            total_ms=11.0 + index,
            total_provided=True,
        )
        for index in range(count)
    )


def _a5tail_patch_load_day(tasks, now):
    """把读侧换成固定数据（产品代码的读取层不动，只换 `load_day` 的返回）。"""
    from pet.assistant import task_log as task_log_mod
    from pet.chat.agent_timeline import TimelineDay

    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *_a, **_k: TimelineDay(
        day=now.date(), tasks=tuple(tasks))

    def _restore():
        task_log_mod.load_day = original

    return _restore


def _a5tail_drawer_in_visible_host(tmp_path, tasks):
    """把任务记录页放进一块**可见、且挂了助手 QSS**的宿主里。

    面板就是这样渲染的（`AssistantPanel.setStyleSheet(load_stylesheet(...))` 挂到整棵
    子树），所以这里必须同样带 QSS：QSS 规则匹配是那 62 ms 里约 23 ms 的来源，
    清掉它量到的就不是用户看到的那个页面。
    """
    from PySide6.QtWidgets import QWidget

    from pet.assistant import theme
    from pet.assistant.task_log import TaskLogDrawer

    cfg = _cfg(tmp_path)
    host = QWidget()
    host.setStyleSheet(theme.stylesheet(cfg))
    host.resize(940, 680)
    drawer = TaskLogDrawer(cfg, host)
    drawer.setGeometry(0, 0, 940, 680)
    host.show()
    _pump()
    now = datetime.now().astimezone()
    restore = _a5tail_patch_load_day(tasks, now)
    try:
        drawer.refresh(now=now)
        _pump()
    finally:
        restore()
    return host, drawer, now


def test_a5tail_a_single_render_stays_under_the_30ms_p95_budget(tmp_path):
    """单次渲染 p95 ≤ 30 ms（可见页 + 真实 QSS + 30 条任务，n=20）。

    预热 3 次之后再量：真实用户第二次进页起就是"池子已经热了"的那个状态。
    """
    tasks = _a5tail_tasks()
    host, drawer, now = _a5tail_drawer_in_visible_host(tmp_path, tasks)
    restore = _a5tail_patch_load_day(tasks, now)
    try:
        for _ in range(3):
            drawer.refresh(now=now)
            _pump()
        samples = []
        for _ in range(20):
            start = time.perf_counter()
            drawer.refresh(now=now)
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            samples.append(time.perf_counter() - start)
        ordered = sorted(samples)
        p95 = ordered[int(round(0.95 * (len(ordered) - 1)))]
        median = statistics.median(samples)
        assert p95 * 1000.0 <= A5TAIL_RENDER_BUDGET_MS, (
            f"单次渲染 p95 {p95 * 1000.0:.1f} ms > {A5TAIL_RENDER_BUDGET_MS} ms 预算"
            f"（{len(tasks)} 条任务；中位数 {median * 1000.0:.1f} ms、"
            f"最大 {max(samples) * 1000.0:.1f} ms）")
    finally:
        restore()
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail_a_rerender_reuses_the_row_widgets_instead_of_rebuilding(tmp_path):
    """第二次渲染复用的是同一批行控件（不新建、不析构）——这就是省下来的那 50 ms。"""
    tasks = _a5tail_tasks(6)
    host, drawer, now = _a5tail_drawer_in_visible_host(tmp_path, tasks)
    restore = _a5tail_patch_load_day(tasks, now)
    try:
        first = drawer.row_widgets()
        assert len(first) == len(tasks)
        drawer.refresh(now=now)
        _pump()
        second = drawer.row_widgets()
        assert [id(row) for row in second] == [id(row) for row in first], (
            "同样的数据再渲染一次，行控件必须被复用（每行 6 个控件重造一次就是 "
            "60 多毫秒的来源）")
    finally:
        restore()
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail_a_reused_row_shows_the_new_task_instead_of_the_old_one(tmp_path):
    """复用不等于"旧文案留着"：换一批任务，同一批行控件显示的是新任务。"""
    old = _a5tail_tasks(3)
    host, drawer, now = _a5tail_drawer_in_visible_host(tmp_path, old)
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    new = tuple(
        TimelineTask(kind="turn", started=task.started + timedelta(minutes=1),
                     title=f"换掉的任务 {index}",
                     tools=(TimelineTool(name="fs_read", ok=True, duration_ms=5.0,
                                        duration_provided=True),),
                     total_ms=5.0, total_provided=True)
        for index, task in enumerate(old))
    restore = _a5tail_patch_load_day(new, now)
    try:
        before = drawer.row_widgets()
        drawer.refresh(now=now)
        _pump()
        after = drawer.row_widgets()
        assert [id(row) for row in after] == [id(row) for row in before]
        for row in after:
            assert "换掉的任务" in row.row_text(), row.row_text()
            assert "整理第" not in row.row_text(), "旧任务的文案还留在复用行上"
    finally:
        restore()
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail_a_shorter_list_hides_the_rows_it_no_longer_needs(tmp_path):
    """条数变少时多出来的行是**收起来**（不是留着当幽灵行，也不能还占 Tab 站位）。"""
    tasks = _a5tail_tasks(4)
    host, drawer, now = _a5tail_drawer_in_visible_host(tmp_path, tasks)
    restore = _a5tail_patch_load_day(tasks[:1], now)
    try:
        assert len(drawer.row_widgets()) == 4
        drawer.refresh(now=now)
        _pump()
        rows = drawer.row_widgets()
        assert len(rows) == 1, f"多出来的行没有收起来：{[r.row_text() for r in rows]}"
    finally:
        restore()
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail_a_refresh_does_not_leave_a_stale_menu_button_on_a_reused_row(tmp_path):
    """悬停态不属于池里的控件：换了一批任务之后，旧任务的 `⋯` 不许还亮着。"""
    tasks = _a5tail_tasks(3)
    host, drawer, now = _a5tail_drawer_in_visible_host(tmp_path, tasks)
    try:
        drawer.refresh_btn.setFocus()
        _pump()
        row = drawer.row_widgets()[0]
        row.set_hovered(True)
        _pump()
        assert not row.menu_button.isHidden(), "悬停本该露出 `⋯`"

        from pet.chat.agent_timeline import TimelineTask, TimelineTool

        swapped = tuple(
            TimelineTask(kind="turn", started=task.started, title=f"新的任务 {index}",
                         tools=(TimelineTool(name="fs_list", ok=True, duration_ms=4.0,
                                            duration_provided=True),),
                         total_ms=4.0, total_provided=True)
            for index, task in enumerate(tasks))
        restore = _a5tail_patch_load_day(swapped, now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        stale = [r for r in drawer.row_widgets() if not r.menu_button.isHidden()]
        assert not stale, f"复用行上残留了 {len(stale)} 枚 `⋯`"
    finally:
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail_every_visible_row_is_still_a_tab_stop_in_list_order(tmp_path):
    """键盘可达性不许为了变快而缩水：每一行仍是 Tab 站位，顺序与列表一致，
    并且每行后面紧跟它自己的 `⋯`（A5 落法第 5 条）。"""
    from PySide6.QtTest import QTest

    from pet.assistant.task_log import _TaskRow

    tasks = _a5tail_tasks(6)
    drawer = _a5_drawer(tmp_path, tasks)
    try:
        drawer.resize(460, 520)
        drawer.show()
        _pump()
        rows = drawer.row_widgets()
        assert len(rows) == len(tasks)
        for row in rows:
            assert row.focusPolicy() & Qt.FocusPolicy.TabFocus, "行本身要 Tab 得到"

        seen = []
        for _ in range(2 * len(rows) + 4):
            current = QApplication.focusWidget() or drawer
            QTest.keyClick(current, Qt.Key.Key_Tab)
            _pump()
            seen.append(QApplication.focusWidget())
        reached = [widget for widget in seen
                   if isinstance(widget, _TaskRow)]
        assert [id(widget) for widget in reached[:len(rows)]] == [
            id(row) for row in rows], "Tab 到达行的顺序与列表顺序不一致"
        for index, widget in enumerate(reached[:len(rows) - 1]):
            assert seen[seen.index(widget) + 1] is widget.menu_button, (
                "行后面紧跟的必须是它自己的 `⋯`")
    finally:
        drawer.close()
        drawer.deleteLater()


def test_a5tail_the_day_grouping_survives_shrink_and_regrow_without_leftovers(tmp_path):
    """复用池换形状（三组 → 一组 → 空 → 三组）之后不许留下幽灵组头/幽灵行。

    池化的风险就在这一路：控件的**类型序列**变了，要么重排、要么把多余的收起来。
    """
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    now = datetime.now().astimezone()

    def group(days, per_day, prefix):
        out = []
        for day in days:
            for index in range(per_day):
                out.append(TimelineTask(
                    kind="turn",
                    started=(now - timedelta(days=day)).replace(
                        hour=9 + index, minute=0, second=0, microsecond=0),
                    title=f"{prefix} {day}-{index}",
                    tools=(TimelineTool(name="fs_list", ok=True, duration_ms=5.0),),
                    total_ms=5.0, total_provided=True))
        return tuple(out)

    three_days = group((0, 1, 2), 2, "任务")
    host, drawer, _now = _a5tail_drawer_in_visible_host(tmp_path, three_days)
    try:
        restore = _a5tail_patch_load_day(three_days, now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        rows_first = drawer.row_widgets()
        headers_first = drawer.day_headers()
        assert len(rows_first) == 6
        assert headers_first[:2] == ["今天", "昨天"], headers_first
        assert len(headers_first) == 3

        restore = _a5tail_patch_load_day(group((0,), 2, "任务"), now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        assert drawer.day_headers() == ["今天"], drawer.day_headers()
        assert len(drawer.row_widgets()) == 2

        restore = _a5tail_patch_load_day((), now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        assert drawer.row_widgets() == []
        assert drawer.day_headers() == []
        assert drawer.empty_hint_visible()

        restore = _a5tail_patch_load_day(three_days, now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        assert drawer.day_headers() == headers_first, drawer.day_headers()
        rows_again = drawer.row_widgets()
        assert len(rows_again) == 6
        assert [id(row) for row in rows_again] == [id(row) for row in rows_first], (
            "换回原来的形状时应当复用同一批行控件")
        for text, row in zip(["任务 0-1", "任务 0-0"], rows_again):
            assert text in row.row_text(), row.row_text()
    finally:
        host.close()
        host.deleteLater()
        _pump()


# ------------------------------------- A5-tail2：首开成本与刷新后的焦点（2026-10-31）
# A5 尾巴把**单次渲染**从 ~62 ms 打到 1.4 ms，但**首开**只从 78.2 掉到 71.7 ms：
# 行池的首次创建是固定成本，复用只对第二次起生效。实测归因（
# `.scratch/assistant-45-completion/a5tail2-breakdown.py`，940x680，n=15）：
# 首开 77.3 = 页实例懒建 1.3 + `refresh()` 46.3 + `_show_page()` 30.1；
# 而 30 个**完整行**建进带 QSS 的宿主要 30.6 ms，同样 30 个**空壳**只要 2.8 ms。
# 所以这一批改的是"首帧只建看得见的那几行"——壳仍然一行一个（60 行 = 60 个 Tab
# 站位这条不许缩水），内容等它进视口/拿到焦点再建。
#
# 下面四条锁住：①首开预算；②视口里的行在首帧就有内容（不是一条条空白）；
# ③分组形状变化（`_reorder()` 重排）之后焦点还在同一条任务上；④那条任务真的没了
# 时焦点落在一个明确的位置，而不是凭空消失。
#
# **首开结果（2026-10-31，`a5-perf.py` 同口径，n=20）**：改前 81.6 / 76.8 / 78.6 ms
# → 改后 26.6 / 33.6 / 40.2 ms（860x580 / 940x680 / 1200x800）。**目标 30 ms 只在
# 小窗达成**：一屏看得见的行数是 7 / 9 / 11，每行内容 ≈2.3 ms 是剩下的主成本
# （归因见 `docs/PR-REPORT-ASSISTANT-UI-A5-TAIL2-2026-10-31.md`）。所以用例里的
# 45 ms 是**回归绊线**（"别退回 77 ms 那一档"），不是把目标改写成 45——目标值仍写在
# `A5TAIL2_FIRST_OPEN_TARGET_MS` 里，实测差距由报告如实记录。
#
# 为什么不把绊线卡在 30：本用例的宿主比 `a5-perf.py` 慢约一成（同一进程里连开 30 块
# 面板 + 每块一个临时目录），实测 860x580 已经在 30.4 ms 上下摆动；把 30 写成断言等于
# 造一个必 flake 的用例（AGENTS.md「写时序测试 = CI 优先纪律」要求宽预算）。
#
# **2026-10-31 拆腿**：同一条 45 ms 墙钟断言其实混着两件事——「构造」（懒建页 + 行壳 +
# `refresh()`）和「真显示」（这一页第一次上屏，含字形整形/光栅化）。后者是平台相关的：
# 本机实测（`.scratch/test-isolation-2/probe_perf_legs.py`，同一宿主同口径 n=15）：
#
# | 腿 | offscreen 860x580 / 940x680 | windows 860x580 / 940x680 |
# |---|---|---|
# | 构造（面板不 show） | 10.0–10.7 / 10.6–11.0 ms | 10.8–11.6 / 12.0–12.5 ms |
# | 整段（面板 show） | 27.9–29.7 / 31.2–34.7 ms | 50.2–52.1 / 50.2–58.3 ms |
# | 真显示那一段（差） | +17 … +21 ms | +38 … +46 ms |
#
# ⇒ `QT_QPA_PLATFORM=windows`、DPR 1.0 下中位数 50–58 ms，一条 45 ms 的绊线必红——
# 它的红绿由"这台机器有没有真显示"决定，而不是由产品变慢决定（污染实测：多一份排队
# 事件就能把 offscreen 整段读数从 30 顶到 51.4）。所以拆成两条腿，各自按自己的口径定
# 绊线：构造腿跨平台可比（10–12 ms），真显示腿按平台取（见下表）。

A5TAIL2_FIRST_OPEN_TARGET_MS = 30.0
#: 构造腿绊线：干净环境实测中位 10.0–12.5 ms（两平台一致，n=15 × 5 轮）⇒ 3.6–4.5× 余量。
#: 为什么不是 30：`open_task_log()` **自己**会把抽屉上屏，所以这一腿也不是完全无 paint
#: ——外来的"排队一份 paint"污染实测能把它顶到 30.3–37.7 ms；45 在这之上留 1.2×。
#: 细粒度的回归由 `tests/test_perf_guards.py::TASKLOG_RENDER_P95_BUDGET_MS = 12.0`
#: （单次 `refresh()` 的 p95）咬住，所以这一腿只当"整段构造别翻倍"的粗绊线。
A5TAIL2_BUILD_CEILING_MS = 45.0
#: 真显示腿绊线（按 `QGuiApplication.platformName()` 取值，**按平台实测定**）：
#: windows 实测 50.2–58.3 ms ⇒ 110 ms 是 1.9–2.2×；
#: offscreen 实测 27.9–34.7 ms ⇒ 70 ms 是 2.0–2.5×（污染 +22 ms 下 52–57 ms 仍绿）。
#: 两档都按"基线 × 2"取，正好覆盖审计里那份额外噪声（实测 +22 ms）。
A5TAIL2_DISPLAY_CEILING_MS = {
    "windows": 110.0,
    "offscreen": 70.0,
}
A5TAIL2_DISPLAY_CEILING_FALLBACK_MS = 70.0
A5TAIL2_FIRST_OPEN_SAMPLES = 15
A5TAIL2_SMALL_SIZE = (860, 580)
A5TAIL2_SIZE = (940, 680)


def _a5tail2_first_open_samples(base, tasks, size=A5TAIL2_SIZE, *, show_panel=True):
    """空白面板上**第一次** `open_task_log()` 的耗时（与 `a5-perf.py` 同口径：
    `open_task_log()` + 一次事件泵）。每个样本都是一块全新的面板。

    `show_panel=False` 是**构造腿**：面板不 show ⇒ 没有 paint 事件，量到的只有懒建页 /
    行壳 / `refresh()`；这一步两平台几乎相同（见上面那张表），所以它的绊线可以跨平台通用。
    """
    from pet.assistant import task_log as task_log_mod
    from pet.chat.agent_timeline import TimelineDay

    from tests.test_assistant_panel import _panel

    now = datetime.now().astimezone()
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *_a, **_k: TimelineDay(
        day=now.date(), tasks=tuple(tasks))
    samples = []
    try:
        for index in range(A5TAIL2_FIRST_OPEN_SAMPLES):
            folder = Path(base) / f"first-open-{index}"
            folder.mkdir(parents=True, exist_ok=True)
            panel, _service, _cfg_ = _panel(folder)
            try:
                panel.resize(*size)
                if show_panel:
                    panel.show()
                    _pump()
                start = time.perf_counter()
                panel.open_task_log()
                app.processEvents()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                samples.append(time.perf_counter() - start)
            finally:
                panel.close()
                panel.deleteLater()
                _pump()
    finally:
        task_log_mod.load_day = original
    return samples


def _a5tail2_stats(samples):
    """中位数 / p95 / 最大 / 样本数。判据用中位数（A5 报的 78.2 → 71.7 也是中位数）。"""
    ordered = sorted(samples)
    return (
        statistics.median(samples) * 1000.0,
        ordered[int(round(0.95 * (len(ordered) - 1)))] * 1000.0,
        max(samples) * 1000.0,
        len(samples),
    )


def test_a5tail2_the_first_open_build_stays_under_the_build_budget(tmp_path):
    """构造腿（跨平台可比）：面板**不 show**，量懒建页 + 行壳 + `refresh()`。

    为什么这条必须单独留：真显示腿量到的读数里有一部分是"这台机器画字有多快"，环境
    一变就晃（windows 比 offscreen 多 38–46 ms）；构造这一侧的读数是跨平台一致的
    （两平台都是 10–12 ms），所以它可以用**一条**绊线，且不会因为"这台机器有没有真
    显示"而变色。
    """
    tasks = _a5tail_tasks()
    for size in (A5TAIL2_SMALL_SIZE, A5TAIL2_SIZE):
        median, p95, worst, count = _a5tail2_stats(
            _a5tail2_first_open_samples(
                tmp_path / f"build-{size[0]}x{size[1]}", tasks, size, show_panel=False))
        assert median <= A5TAIL2_BUILD_CEILING_MS, (
            f"任务记录页首开-构造腿（{size[0]}x{size[1]}）中位数 {median:.1f} ms > 绊线 "
            f"{A5TAIL2_BUILD_CEILING_MS} ms（目标 {A5TAIL2_FIRST_OPEN_TARGET_MS} ms，差 "
            f"{median - A5TAIL2_FIRST_OPEN_TARGET_MS:+.1f} ms；"
            f"p95 {p95:.1f}、最大 {worst:.1f}、n={count}、{len(tasks)} 条任务；"
            f"平台 {QGuiApplication.platformName()}）")


def test_a5tail2_the_first_open_display_stays_under_the_platform_budget(tmp_path):
    """真显示腿（真机口径）：面板 show 之后首开，含这一页第一次上屏。

    绊线按平台取（`A5TAIL2_DISPLAY_CEILING_MS`，依据本机实测写在上面的表里），因为
    这一段就是平台相关的：同一份代码 offscreen 27.9–34.7 ms、windows DPR 1.0 50.2–58.3 ms。
    两档都是"实测基线 × 2 + 噪声"，所以它咬的是"退回 77 ms 那一档"这种量级的回归，
    不会被一份外来排队事件顶红。
    """
    platform_name = QGuiApplication.platformName() or ""
    ceiling = A5TAIL2_DISPLAY_CEILING_MS.get(
        platform_name, A5TAIL2_DISPLAY_CEILING_FALLBACK_MS)
    dpr = getattr(app.primaryScreen(), "devicePixelRatio", lambda: float("nan"))()
    tasks = _a5tail_tasks()
    for size in (A5TAIL2_SMALL_SIZE, A5TAIL2_SIZE):
        median, p95, worst, count = _a5tail2_stats(
            _a5tail2_first_open_samples(
                tmp_path / f"display-{size[0]}x{size[1]}", tasks, size))
        assert median <= ceiling, (
            f"任务记录页首开-真显示腿（{size[0]}x{size[1]}）中位数 {median:.1f} ms > 绊线 "
            f"{ceiling} ms（平台 {platform_name}、DPR {dpr}；"
            f"目标 {A5TAIL2_FIRST_OPEN_TARGET_MS} ms，差 "
            f"{median - A5TAIL2_FIRST_OPEN_TARGET_MS:+.1f} ms；"
            f"p95 {p95:.1f}、最大 {worst:.1f}、n={count}、{len(tasks)} 条任务）")


def _a5tail2_dark_pixels(image) -> int:
    """抓图里的暗像素个数（判"到底画出字没有"，阈值取 200：字是深色的）。"""
    count = 0
    for y in range(0, image.height(), 2):
        for x in range(0, image.width(), 2):
            colour = image.pixelColor(x, y)
            if colour.red() < 200 and colour.green() < 200 and colour.blue() < 200:
                count += 1
    return count


def test_a5tail2_the_rows_in_the_viewport_are_built_before_the_first_paint(tmp_path):
    """省首开成本不许省成"一片空白"：第一帧里视口内每一行都已经有内容。

    同时钉住另一半：**壳一行都不许少**——一页 60 行就是 60 个 Tab 站位（A5 落法
    第 5 条），延迟建的是内容，不是行本身。
    """
    from pet.assistant.task_log import _TaskRow

    tasks = _a5tail_tasks()
    samples_dir = tmp_path / "visible"
    samples_dir.mkdir(parents=True, exist_ok=True)
    from tests.test_assistant_panel import _panel

    now = datetime.now().astimezone()
    restore = _a5tail_patch_load_day(tasks, now)
    panel, _service, _cfg_ = _panel(samples_dir)
    try:
        panel.resize(*A5TAIL2_SIZE)
        panel.show()
        _pump()
        panel.open_task_log()
        _pump()
        drawer = panel.task_log_drawer
        rows = drawer.row_widgets()
        assert len(rows) == len(tasks), f"行壳少了：{len(rows)} / {len(tasks)}"
        viewport = drawer.scroll.viewport()
        assert viewport.height() > 0
        in_view = []
        for row in rows:
            top = row.mapTo(viewport, QPoint(0, 0)).y()
            if 0 <= top < viewport.height():
                in_view.append(row)
        assert in_view, "视口里一行都没有？"
        for row in in_view:
            assert isinstance(row, _TaskRow)
            assert row.is_materialized(), (
                f"视口里的行还是空壳（首帧会画出一条空白行）：{row.row_text()[:20]}")
            assert row.time_label.text(), "建出来了但时间列是空的"
            assert row.title_label.text(), "建出来了但标题是空的"
            # 建出来 ≠ 显示出来：新子控件挂在已经可见的父级上不会自己显示，只建不 show
            # 一样是空白行（这条曾经踩过）
            assert row.time_label.isVisible(), "时间列建出来了却没显示"
            assert row.title_label.isVisible(), "标题建出来了却没显示"
            assert row.detail_label.isVisible(), "细节建出来了却没显示"
            # 显示 ≠ 画得出来：这一行自己一旦被关掉更新（`setUpdatesEnabled(False)`
            # 没恢复，实测踩过一次），控件文字、几何、`isVisible()` 全都正常，屏幕上一个
            # 像素都没有。所以这里连"能不能重绘"和"真的画出了文字"一起拦。
            assert row.updatesEnabled(), (
                f"这一行被关掉了更新（建完没恢复），屏幕会是空白行：{row.row_text()[:20]}")
            assert row.title_label.updatesEnabled(), "标题继承了「关闭更新」的状态"
        painted = _a5tail2_dark_pixels(in_view[0].title_label.grab().toImage())
        assert painted > 0, f"标题标签抓图里一个暗像素都没有（没画出字）：{painted}"
        # 列表文案不依赖子控件（剪贴板/断言都读它）
        assert all(row.row_text() for row in rows), "有行的文案是空的"
    finally:
        restore()
        panel.close()
        panel.deleteLater()
        _pump()


def _a5tail2_days(now, days, per_day, prefix):
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    out = []
    for day in days:
        for index in range(per_day):
            out.append(TimelineTask(
                kind="turn",
                started=(now - timedelta(days=day)).replace(
                    hour=9 + index, minute=0, second=0, microsecond=0),
                title=f"{prefix} {day}-{index}",
                tools=(TimelineTool(name="fs_list", ok=True, duration_ms=5.0),),
                total_ms=5.0, total_provided=True))
    return tuple(out)


def _a5tail2_find(rows, needle):
    for row in rows:
        if needle in row.row_text():
            return row
    return None


def test_a5tail2_a_shape_change_keeps_the_focus_on_the_same_task(tmp_path):
    """刷新把分组形状改了（槽位重排）之后，焦点还落在**同一条任务**上。

    `_reorder()` 原来把槽位全部 `hide()` 再 `show()`：被藏起来的那一行当场失去焦点，
    焦点随机跳到下一个控件上（用户按着 Tab 找一条任务，一刷新就"人没了"）。
    """
    now = datetime.now().astimezone()
    three_days = _a5tail2_days(now, (0, 1, 2), 2, "任务")
    host, drawer, _now = _a5tail_drawer_in_visible_host(tmp_path, three_days)
    try:
        restore = _a5tail_patch_load_day(three_days, now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        target = _a5tail2_find(drawer.row_widgets(), "任务 2-0")
        assert target is not None, [row.row_text() for row in drawer.row_widgets()]
        target.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert QApplication.focusWidget() is target, "前置条件：焦点得先落在那一行"

        # 今天多一条（最上面多出一行）→ 分组形状变了 → 每条任务都换了一枚壳
        grown = three_days + _a5tail2_days(now.replace(hour=11, minute=30), (0,), 1, "新任务")
        restore = _a5tail_patch_load_day(grown, now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()

        focused = QApplication.focusWidget()
        assert focused is not None, "刷新之后焦点凭空消失了"
        assert "任务 2-0" in getattr(focused, "row_text", lambda: "")() , (
            f"刷新之后焦点跑到了 {type(focused).__name__}("
            f"{getattr(focused, 'text', lambda: '')()})")
        assert focused is not target, "形状变了，焦点本该跟着同一条任务换到新的那枚壳上"
    finally:
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail2_focus_falls_back_to_a_named_place_when_the_task_is_gone(tmp_path):
    """那条任务真的没了：焦点落到第一行；一行都不剩就落到「刷新」按钮。

    不许"掉到谁也不认识的地方"（`None`、页头、别的页的控件）。
    """
    now = datetime.now().astimezone()
    three_days = _a5tail2_days(now, (0, 1), 2, "任务")
    host, drawer, _now = _a5tail_drawer_in_visible_host(tmp_path, three_days)
    try:
        target = _a5tail2_find(drawer.row_widgets(), "任务 1-0")
        assert target is not None
        target.setFocus(Qt.FocusReason.TabFocusReason)
        _pump()
        assert QApplication.focusWidget() is target

        # 只剩今天的两条：被聚焦的那条（昨天）没了
        only_today = _a5tail2_days(now, (0,), 2, "任务")
        restore = _a5tail_patch_load_day(only_today, now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        focused = QApplication.focusWidget()
        rows = drawer.row_widgets()
        assert rows, "前置条件：今天的两条还在"
        assert focused is rows[0], (
            f"焦点该落到第一行，实际是 {type(focused).__name__}")

        # 再刷成空列表：焦点落到「刷新」（这一页上唯一能"再做一次"的东西）
        restore = _a5tail_patch_load_day((), now)
        try:
            drawer.refresh(now=now)
            _pump()
        finally:
            restore()
        assert drawer.row_widgets() == []
        assert QApplication.focusWidget() is drawer.refresh_btn, (
            f"空列表时焦点该落到「刷新」，实际是 {type(QApplication.focusWidget()).__name__}")
    finally:
        host.close()
        host.deleteLater()
        _pump()


def test_a5tail2_choosing_copy_from_the_menu_copies_the_summary(tmp_path):
    """走**真实**的那一步：点 `⋯` → 真 `QMenu` 弹出来 → 选「复制摘要」→ 剪贴板里是这一行。

    A5 那条用例把 `build_menu()` 换成了桩，只验"菜单被打开过"；菜单里那一条动作
    （A5 报告「未做」第 3 条）从来没有被真的点过。这里用 `activePopupWidget()` 在
    `exec()` 的事件循环里点它，不换实现。
    """
    now = datetime.now().astimezone()
    one = (_a5_task(title="整理下载文件夹里的截图"),)
    host, drawer, _now = _a5tail_drawer_in_visible_host(tmp_path, one)
    seen: dict = {}
    try:
        row = drawer.row_widgets()[0]
        row.set_hovered(True)
        _pump()
        assert not row.menu_button.isHidden()

        def _choose_copy() -> None:
            menu = QApplication.activePopupWidget()
            seen["type"] = type(menu).__name__ if menu is not None else None
            seen["labels"] = [action.text() for action in menu.actions()] if menu else []
            if menu is not None:
                menu.actions()[0].trigger()
                menu.close()

        QTimer.singleShot(0, _choose_copy)
        row.menu_button.click()          # 真实入口：clicked → _show_menu → exec
        _pump()
        assert seen.get("type") == "QMenu", f"菜单没弹出来：{seen}"
        assert seen.get("labels") == ["复制摘要"], seen
        clipboard = QGuiApplication.clipboard()
        assert clipboard is not None
        assert clipboard.text() == row.row_text(), (
            f"剪贴板里不是这一行的摘要：{clipboard.text()!r}")
        assert "整理下载文件夹里的截图" in clipboard.text()
        assert not row.menu_button.isHidden(), "菜单关掉之后按钮要还在（焦点回得来）"
    finally:
        host.close()
        host.deleteLater()
        _pump()

# --------------------------------------------------- UI 打磨二轮（2026-10-31）
# 用户原话：「现在这个肥鱼助手的 ui，我总觉得差亿点意思，但又不知道怎么说」。
# 这一段的四条用例钉的是**任务记录页**里"结构对了但不好看"的四个具体毛病，
# 每一条都先有改前实测数字（`.scratch/assistant-45-completion/ui-polish2-probe.py`），
# 断言全部从模块令牌派生，不写死像素。
UI2_ROW_REF = "UI 打磨二轮"
UI2_SETTLE = 10


def _ui2_shown_drawer(tmp_path, tasks, now):
    """真显示出来的任务记录抽屉（焦点态/节距都要真布局，不能只看 minimumHeight）。"""
    from pet.assistant.task_log import TaskLogDrawer

    drawer = _drawer_with(tmp_path, tasks, now)
    drawer.setStyleSheet(__import__("pet.assistant.theme", fromlist=["theme"])
                         .stylesheet(None))
    drawer.resize(760, 520)
    drawer.show()
    _ui2_settle()
    return drawer


def _ui2_settle(rounds: int = UI2_SETTLE) -> None:
    for _ in range(rounds):
        app.processEvents()


def _ui2_day_tasks(now, count: int = 6):
    from pet.chat.agent_timeline import TimelineTask, TimelineTool

    return tuple(
        TimelineTask(
            kind="turn",
            started=now - timedelta(minutes=7 * index),
            title=f"整理第 {index} 个文件夹里的截图并归档",
            tools=(TimelineTool(name="fs_list", ok=True, duration_ms=8.0 + index,
                                duration_provided=True),),
            total_ms=11.0 + index, total_provided=True, total_complete=True)
        for index in range(count))


def test_ui2_the_duration_column_does_not_move_when_a_row_is_hovered_or_focused(tmp_path):
    """一列数字要能上下比较：`⋯` 出现**不许**把耗时列推走。

    改前实测（三档一致，`ui-polish2-probe.py`）：耗时列右缘 704 → 悬停 672 → 焦点 672，
    跳动 **32px**（= `⋯` 的 22 + 行内间距 10）。鼠标扫过列表，右列数字整排抖一下，
    "一列数字上下对得齐、扫一眼比较哪一轮慢"（K7 的原话）当场失效。
    """
    from pet.assistant import task_log as mod

    now = datetime.now().astimezone()
    drawer = _ui2_shown_drawer(tmp_path, _ui2_day_tasks(now), now)
    try:
        rows = drawer.row_widgets()
        assert len(rows) >= 2
        row = rows[0]
        neighbour = rows[1]

        def _right_edge(target) -> int:
            label = target.duration_label
            return label.mapTo(target, QPoint(0, 0)).x() + label.width()

        def _title_width(target) -> int:
            return target.title_label.width()

        # 常态：和它下面的邻居必须同一条右缘
        assert _right_edge(row) == _right_edge(neighbour), (
            "同一页的两行，耗时列右缘本该一样",
            _right_edge(row), _right_edge(neighbour))
        base_right, base_title = _right_edge(row), _title_width(row)

        row.set_hovered(True)
        _ui2_settle(6)
        assert not row.menu_button.isHidden(), "悬停时 `⋯` 该露出来"
        hovered_right, hovered_title = _right_edge(row), _title_width(row)

        row.set_hovered(False)
        row.setFocus(Qt.FocusReason.TabFocusReason)
        _ui2_settle(6)
        assert not row.menu_button.isHidden(), "焦点进到行里时 `⋯` 该露出来"
        focused_right, focused_title = _right_edge(row), _title_width(row)

        assert hovered_right == base_right, (
            f"悬停时耗时列被 `⋯` 推走了 {hovered_right - base_right} px"
            f"（{mod.TASK_ROW_HEIGHT} 行高、槽位 {mod.MENU_SLOT}）")
        assert focused_right == base_right, (
            f"焦点时耗时列被 `⋯` 推走了 {focused_right - base_right} px")
        # 正文列也不许因为 `⋯` 出现而改宽（改宽 = 长标题重新折行 = 行高跳）
        assert hovered_title == base_title, "悬停时正文列宽度变了，长标题会重新折行"
        assert focused_title == base_title, "焦点时正文列宽度变了"
    finally:
        drawer.close()
        drawer.deleteLater()
        _pump()


def test_ui2_the_day_header_shares_the_row_text_axis(tmp_path):
    """日期组头要落在**行内文字**那条轴上，不许比它左伸出去一截。

    改前实测：组头 x=20（= 行框左缘），行内时间列 x=32（= 行框 + 12 内边距）——
    组头比所有文字都左伸 12px，读起来像一行贴错位置的孤字。
    """
    from pet.assistant import task_log as mod

    now = datetime.now().astimezone()
    drawer = _ui2_shown_drawer(tmp_path, _ui2_day_tasks(now), now)
    try:
        header = drawer._header_widgets[0]
        row = drawer.row_widgets()[0]
        axis = row.time_label.mapTo(drawer, QPoint(0, 0)).x()
        header_axis = header.mapTo(drawer, QPoint(0, 0)).x() + header.indent()
        # 2026-11-21：行首多了一列**状态图形**（StatusGlyph），行内文字的轴因此右移一整列。
        # 组头跟着**行首那一列**对齐（它是这一组的起点），文字列在它右边
        # `图形宽 + 行内间距` 处——两条都钉住，下次再动列宽这条会立刻红。
        glyph = row.findChild(StatusGlyph)
        assert glyph is not None, "任务行没有状态图形"
        glyph_axis = glyph.mapTo(drawer, QPoint(0, 0)).x()
        assert header_axis == glyph_axis, (
            f"组头文字在 x={header_axis}，行首图形在 x={glyph_axis}"
            f"（差 {glyph_axis - header_axis}px）")
        assert axis == glyph_axis + glyph.width() + mod.ROW_INNER_GAP, (
            f"行内文字 x={axis} 不等于 图形 x={glyph_axis} + 宽 {glyph.width()}"
            f" + 间距 {mod.ROW_INNER_GAP}")
        # 吸附浮层用的是同一个字，也必须落在同一条轴上
        assert drawer._sticky.indent() == mod.DAY_HEADER_INDENT, (
            "吸附组头的缩进要和真身一致，否则钉住的一瞬间文字会横跳")
    finally:
        drawer.close()
        drawer.deleteLater()
        _pump()


def test_ui2_the_row_pitch_is_one_row_plus_one_grid_gap(tmp_path):
    """行高与节距的自洽关系：节距 = 行高 + `LIST_GAP`，三档窗口都一样，且不压字。

    **为什么这条不钉"行高 = 48"这种栅格数**：行高 = 内容 + 2 × 内边距，而内容 =
    标题行高 + 2 + 说明行高 = 16 + 2 + 15 = 33（Windows 真机字族），是奇数；奇数
    + 2 × 整数永远是奇数，不存在让它变成 4 的倍数的整数内边距。所以行高由 QSS 的
    `min-height: 44px` 下限与字体度量共同决定，**不属于可调间距**；归这一页管的
    间距令牌（`LIST_GAP` / `DAY_GAP` / `ROW_INNER_GAP` / `TASK_ROW_PAD_X`）才在
    4 栅格上，见 `tests/test_assistant_visual_tokens.py::test_ui2_the_two_auxiliary_pages_share_one_rhythm`。
    """
    from pet.assistant import task_log as mod

    assert mod.LIST_GAP % 4 == 0, mod.LIST_GAP
    assert mod.DAY_GAP % 4 == 0, mod.DAY_GAP
    assert mod.DAY_GAP > mod.LIST_GAP, "跨天的间隔必须比行与行之间大，否则分不出组"

    # 2026-10-31 01:xx 全量实测：用例在午夜前后跑时，`now − 7×i 分钟` 会跨到昨天，
    # 两条相邻行之间因此多出一个日期组头 + DAY_GAP（实际 [52, 96]）。这不是布局回归。
    # 固定到当天正午：六条任务都落在同一天，节距判据才是在测布局而不是测开跑时刻。
    now = datetime.now().astimezone().replace(
        hour=12, minute=0, second=0, microsecond=0)
    drawer = _ui2_shown_drawer(tmp_path, _ui2_day_tasks(now), now)
    try:
        rows = drawer.row_widgets()
        assert len(rows) >= 3
        heights = {row.height() for row in rows}
        assert len(heights) == 1, f"同一页的行高必须一致，实际 {sorted(heights)}"
        height = heights.pop()
        assert height >= mod.TASK_ROW_HEIGHT, (
            f"行高 {height} 低于 QSS 下限 {mod.TASK_ROW_HEIGHT}")
        for row in rows:
            assert row.minimumHeight() == mod.TASK_ROW_HEIGHT, row.minimumHeight()
        tops = [row.mapTo(drawer, QPoint(0, 0)).y() for row in rows]
        pitches = {tops[i + 1] - tops[i] for i in range(len(tops) - 1)}
        assert pitches == {height + mod.LIST_GAP}, (
            f"节距应当是 行高 {height} + 行间距 {mod.LIST_GAP}，实际 {sorted(pitches)}")
        # 行高与内边距必须**装得下两行字**：标签不许被压到比它自己要的还矮
        # （行高下限是 QSS 定的，内部余量很小，内边距写大 1px 就会挤字）
        for row in rows:
            for label in (row.title_label, row.detail_label):
                needed = label.heightForWidth(label.width()) if label.hasHeightForWidth() \
                    else label.sizeHint().height()
                assert label.height() >= needed, (
                    label.objectName(), label.height(), needed)
    finally:
        drawer.close()
        drawer.deleteLater()
        _pump()


def test_ui2_the_empty_state_has_a_title_above_a_quieter_hint(tmp_path):
    """空态是「一句标题 + 一句说明」两层，不是两行一模一样的灰字。

    改前实测：只有一枚 13px/400 的 QLabel，两行字同字号同颜色——页面上 90% 的用户
    第一眼看到的就是这一屏，它现在连"这是空态"的标题都没有。
    """
    from pet.assistant import theme
    from pet.assistant.task_log import TaskLogDrawer

    drawer = TaskLogDrawer(_cfg(tmp_path))
    try:
        drawer.setStyleSheet(theme.stylesheet(None))
        drawer.refresh()
        title = drawer.empty_title
        hint = drawer.empty_label
        title.ensurePolished()
        hint.ensurePolished()
        assert title is not hint
        assert title.text().startswith("还没有任务记录"), title.text()
        assert "这里会留下记录" in hint.text(), hint.text()
        assert title.font().pixelSize() >= theme.HEADER_TITLE_PX, (
            f"空态标题只有 {title.font().pixelSize()}px，不比说明大字就不是标题")
        assert title.font().weight() == title.font().Weight.DemiBold
        assert hint.font().weight() == hint.font().Weight.Normal
        assert title.font().pixelSize() > hint.font().pixelSize(), "两层字必须不同大小"
        assert not title.isHidden() and not hint.isHidden()
        assert drawer.empty_hint_visible()
        # 空态标题必须落在内容轴上（居中不抵消轴向）
        assert title.alignment() & Qt.AlignmentFlag.AlignHCenter
    finally:
        drawer.deleteLater()
        _pump()
