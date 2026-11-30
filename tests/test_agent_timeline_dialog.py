# -*- coding: utf-8 -*-
"""Personal Agent v1-beta：审计时间线对话框（V1B-3.3 / V1B-3.5）。

- 空状态如实说明「今天还没有记录」；
- 打开时同步读一次，宽松上界内完成（PR 报告另外记录实测 ≤50ms 的数字）；
- 设置行落在「AI 与对话 / 工具（Agent）」组里，不掉「待分类」。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime

from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from pet.chat.agent_timeline_dialog import AgentTimelineDialog
from pet.config import Config

TZ = datetime.now().astimezone().tzinfo


def _qapp():
    return QApplication.instance() or QApplication([])


def _pump_until(predicate, budget=5.0):
    qapp = _qapp()
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _write_audit(config_dir, count=2000):
    path = config_dir / "chat-agent-audit.jsonl"
    rows = []
    for index in range(count):
        rows.append(json.dumps({
            "ts": datetime.now().astimezone().replace(microsecond=0).isoformat(timespec="seconds"),
            "character": "shenshen",
            "tool": "fs_list",
            "args": {"path": rf"C:\Users\me\Documents\f{index}.txt"},
            "ok": True,
            "code": "",
            "result_chars": 10,
            "duration_ms": 1.5,
            "turn": f"turn-{index // 200}",
            "session": f"session-{index // 200}",
        }, ensure_ascii=False))
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_dialog_renders_empty_state(tmp_path):
    _qapp()
    dialog = AgentTimelineDialog(tmp_path, "", "shenshen")
    try:
        assert _pump_until(
            lambda: dialog.findChild(QLabel, "timelineEmptyState") is not None)
        empty = dialog.findChild(QLabel, "timelineEmptyState")
        assert empty is not None
        assert "还没有记录" in empty.text()
        assert "最近 20 次" in dialog.instance_note.text()
        assert dialog.findChild(QPushButton, "timelineRefreshBtn") is not None
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialog_open_is_under_time_budget(tmp_path):
    _qapp()
    _write_audit(tmp_path)
    start = time.perf_counter()
    dialog = AgentTimelineDialog(tmp_path, "", "shenshen")
    elapsed = time.perf_counter() - start
    try:
        # 打开只建占位行，绝不在 GUI 线程等磁盘；宽松上界 500 ms。
        assert elapsed < 0.5, f"时间线打开阻塞 {elapsed * 1000:.1f} ms（宽松上界 500 ms）"
        assert dialog.findChild(QLabel, "timelineLoadingState") is not None
        assert _pump_until(lambda: dialog.task_count >= 1)
        assert dialog.task_count >= 1
    finally:
        dialog.close()
        dialog.deleteLater()


def test_settings_row_lives_in_the_assistant_drawer(tmp_path, monkeypatch):
    """4.5.0 助手分离：任务记录入口搬到助手侧（AI 设置页不再有这一行）。

    原用例钉的是"行被某个域认领、不掉进待分类"；搬走之后同一件事变成
    "助手侧有入口、AI 设置页没有"——两侧都验，防止搬家搬到一半。
    A5 改写（2026-10-29）：助手设置页里的那条行只是**重复导航**（页内入口只有一个），
    撤掉之后入口落在助手面板顶栏「更多 › 任务记录」上。所以这里钉三件事：
    ① 助手设置页不再有第二行入口；② `task_log_requested` 信号仍在（面板接线不破）；
    ③ AI 设置页仍然没有这一行、也没掉进「待分类」。
    """
    import pet.modern_settings_dialog as settings_mod
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.modern_settings_dialog import ModernSettingsDialog

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)

    drawer = AssistantSettingsDrawer(Config(base=tmp_path))
    try:
        assert drawer.findChild(object, "settingRow_chat_agent_timeline") is None, (
            "助手设置页不再有第二个「任务记录」入口（A5 撤重复导航）")
        assert drawer.findChild(QPushButton, "assistantTaskLogBtn") is None
        # 信号与页面实例是"可撤的只有那一行"的边界：信号必须还在
        emitted: list[int] = []
        drawer.task_log_requested.connect(lambda: emitted.append(1))
        drawer.task_log_requested.emit()
        assert emitted == [1], "task_log_requested 信号必须保留（面板还接着它）"
    finally:
        drawer.deleteLater()

    dialog = ModernSettingsDialog(Config(base=tmp_path), include_ai=True)
    try:
        assert dialog.findChild(object, "settingRow_chat_agent_timeline") is None
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        assert "待分类（开发期）" not in labels
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialog_strict_ownership_hides_anonymous_rows(tmp_path):
    """严格归属（助手备用窗口用）：没有 character 的匿名老行不算自己的。

    默认口径（匿名行属于所有人）是角色侧的升级兼容，助手继承它就会显示角色的
    历史工具记录；对话框必须能把这个开关传下去，且默认不变。
    """
    _qapp()
    day_rows = []
    for index, owner in enumerate(("", "assistant")):
        row = {
            "ts": datetime.now().astimezone().replace(microsecond=0).isoformat(timespec="seconds"),
            "tool": "fs_list",
            "args": {},
            "ok": True,
            "code": "",
            "result_chars": 1,
            "duration_ms": 1.0,
            "turn": f"turn-{index}",
            "session": f"session-{index}",
        }
        if owner:
            row["character"] = owner
        day_rows.append(json.dumps(row, ensure_ascii=False))
    (tmp_path / "chat-agent-audit.jsonl").write_text(
        "\n".join(day_rows) + "\n", encoding="utf-8")

    strict = AgentTimelineDialog(tmp_path, "", "assistant", strict_ownership=True)
    try:
        assert strict.strict_ownership is True
        assert _pump_until(lambda: strict.task_count >= 1)
        assert strict.task_count == 1, "匿名老行属于角色的历史，严格归属不许继承"
    finally:
        strict.close()
        strict.deleteLater()

    loose = AgentTimelineDialog(tmp_path, "", "assistant")
    try:
        assert loose.strict_ownership is False, "默认口径不变（角色侧兼容）"
        assert _pump_until(lambda: loose.task_count >= 2)
        assert loose.task_count == 2
    finally:
        loose.close()
        loose.deleteLater()


def test_stats_copy_separates_audit_tail_from_task_cap(tmp_path):
    """两种「不全」各有各的文案：审计只统计最近 N 条 ≠ 当日任务超过上限（低 12）。"""
    from pet.chat import agent_timeline as timeline

    _qapp()
    _write_audit(tmp_path, count=2600)
    dialog = AgentTimelineDialog(tmp_path, "", "shenshen")
    try:
        assert _pump_until(lambda: dialog.task_count >= 1)
        stats = dialog.stats_label.text()
        assert "只统计最近" in stats
        assert "缩小日期范围" not in stats
        assert "当日任务超过" not in stats
    finally:
        dialog.close()
        dialog.deleteLater()

    cap_dir = tmp_path / "capped"
    cap_dir.mkdir()
    rows = [
        json.dumps({
            "ts": datetime.now().astimezone().replace(hour=9, minute=minute, second=0,
                                                      microsecond=0).isoformat(timespec="seconds"),
            "tool": "fs_list", "args": {}, "ok": True, "turn": "", "session": "",
            "duration_ms": 1.0,
        }, ensure_ascii=False)
        for minute in (0, 10, 20)
    ]
    (cap_dir / "chat-agent-audit.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

    original = timeline.MAX_TASKS
    timeline.MAX_TASKS = 2
    try:
        capped = AgentTimelineDialog(cap_dir, "", "shenshen")
        try:
            assert _pump_until(lambda: capped.task_count >= 1)
            stats = capped.stats_label.text()
            assert "当日任务超过" in stats
            assert "只统计最近" not in stats
        finally:
            capped.close()
            capped.deleteLater()
    finally:
        timeline.MAX_TASKS = original


def test_open_session_reads_bounded_tail_of_large_session(tmp_path):
    """「打开会话」有读取预算：几 MB 的会话只读尾部，不是整份拖进 GUI 线程（低 14）。"""
    from PySide6.QtWidgets import QDialog, QPlainTextEdit

    from pet.chat.agent_timeline import TimelineTask
    from pet.chat.models import ChatMessage, ChatSession

    _qapp()
    session = ChatSession.create("shenshen", "test", "sys")
    session.session_id = "big"
    session.messages = [
        ChatMessage("user", f"第 {index} 条消息：" + "内容" * 200, message_id=f"m{index}")
        for index in range(400)
    ]
    folder = tmp_path / "sessions" / "shenshen"
    folder.mkdir(parents=True)
    path = folder / "big.json"
    path.write_text(json.dumps(session.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    assert path.stat().st_size > 512 * 1024

    dialog = AgentTimelineDialog(tmp_path, "", "shenshen")
    try:
        task = TimelineTask(kind="file_digest", started=datetime.now().astimezone(),
                            title="[文件识别] 文件：big.txt（共 1 个）",
                            session_id="big", character_id="shenshen")
        dialog._open_session(task)
        preview = dialog.findChild(QDialog, "chat-agent-timeline-session-preview")
        assert preview is not None
        view = preview.findChild(QPlainTextEdit)
        text = view.toPlainText()
        assert "只读取末尾 512 KB" in text
        assert "第 399 条消息" in text          # 末尾的消息读到了
        assert len(text) <= 20100               # 末 100 条 + 20000 字符裁剪仍在
    finally:
        dialog.close()
        dialog.deleteLater()


def test_session_preview_read_stays_bounded_when_file_grows_after_stat(tmp_path, monkeypatch):
    """复核 F4：以**已打开句柄**的 fstat 定尺寸，stat 时小、open 后变大的文件也不得无界读。

    旧实现先 ``stat`` 再 ``open``：谎报的旧尺寸（stat 时 4 KB）让它走无参
    ``read()``，实际把几 MB 整份文档读进 GUI 线程。这里让 fstat 先说小、文件
    实际很大，断言真正读出的字节数不超过预算且截断标志正确。
    """
    from pathlib import Path
    from types import SimpleNamespace

    from pet.chat import agent_timeline_dialog as atd

    budget = 64 * 1024
    path = tmp_path / "grown.json"
    body = json.dumps(
        {"messages": [{"role": "user", "content": "长内容" * 40, "message_id": f"m{i}"}
                      for i in range(4000)]},
        ensure_ascii=False, indent=2,
    )
    path.write_text(body, encoding="utf-8")
    assert path.stat().st_size > budget * 4

    counter = {"bytes": 0, "fake_size": None}
    real_open = Path.open
    real_fstat = os.fstat

    class _Counting:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            data = self._handle.read(size)
            counter["bytes"] += len(data)
            return data

        def seek(self, *args):
            return self._handle.seek(*args)

        def fileno(self):
            return self._handle.fileno()

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self._handle.__exit__(*exc_info)

    def _open(self, *args, **kwargs):
        return _Counting(real_open(self, *args, **kwargs))

    def _fstat(fd):
        if counter["fake_size"] is not None:
            return SimpleNamespace(st_size=counter["fake_size"])
        return real_fstat(fd)

    monkeypatch.setattr(Path, "open", _open)
    monkeypatch.setattr(atd.os, "fstat", _fstat)
    counter["fake_size"] = 4096  # 谎报：fstat 说只有 4 KB

    data, truncated = atd._read_session_json(path, budget)

    assert counter["bytes"] <= budget, f"实际读了 {counter['bytes']} 字节，超出预算 {budget}"
    assert truncated is True
    assert data is not None and data["messages"], "尾部逐条捞消息仍然要能捞到内容"


def _exact_budget_session_file(tmp_path):
    """造一份**恰好** ``len(payload)`` 字节的合法会话 JSON，预算取它的尺寸。"""
    payload = json.dumps(
        {"messages": [{"role": "user", "content": "短内容", "message_id": "m0"}]},
        ensure_ascii=False, indent=2,
    ).encode("utf-8")
    path = tmp_path / "exact.json"
    path.write_bytes(payload)
    return path, len(payload)


def test_session_preview_exact_budget_file_reports_truncated(tmp_path):
    """复核 R2 P4 等号边界：读满预算（``len(raw) == max_bytes``）一律按已截断上报。

    静态文件恰好等于预算时内容其实一条没丢，这里仍然报截断：读满预算就无法证明
    已经读到 EOF（旧实现 ``size < max_bytes`` 在等号上恒假，把"文件恰等多出几十
    字节"这一格静默漏掉了）。口径的选择是「宁可多显示一句提示，不许静默少报」，
    断言 True 就是在钉住这个选择；正文照常解析出来，不因为多报而丢内容。
    """
    from pet.chat import agent_timeline_dialog as atd

    path, budget = _exact_budget_session_file(tmp_path)
    data, truncated = atd._read_session_json(path, budget)

    assert path.stat().st_size == budget
    assert truncated is True
    assert data is not None and data["messages"][0]["message_id"] == "m0"


def test_session_preview_below_budget_file_is_not_flagged(tmp_path):
    """同一口径的另一侧：预算没用满且 ``len(raw) == 尺寸``，不许误报截断。"""
    from pet.chat import agent_timeline_dialog as atd

    path, size = _exact_budget_session_file(tmp_path)
    data, truncated = atd._read_session_json(path, size + 64)

    assert truncated is False
    assert data is not None and data["messages"][0]["message_id"] == "m0"


def test_session_preview_marks_truncated_when_file_grows_at_exact_budget(tmp_path, monkeypatch):
    """复核 R2 P4：恰等预算 + fstat 之后文件继续增长 → 必须记截断。

    旧的 ``len(raw) >= max_bytes and size < max_bytes`` 在等号上漏报：``size`` 正好
    等于预算时后半句恒假，读满预算被切掉的那一截没人上报。现在读后再 fstat 一次，
    尺寸变了就说明手上这份不是完整的。
    """
    from pet.chat import agent_timeline_dialog as atd

    path, budget = _exact_budget_session_file(tmp_path)
    real_fstat = os.fstat
    state = {"grown": False}

    def growing_fstat(fd):
        info = real_fstat(fd)
        if not state["grown"]:
            state["grown"] = True
            with path.open("ab") as extra:  # fstat 之后文件长大：增长部分读不到
                extra.write(b" " * 64)
        return info

    monkeypatch.setattr(atd.os, "fstat", growing_fstat)

    data, truncated = atd._read_session_json(path, budget)

    assert path.stat().st_size == budget + 64
    assert truncated is True
    assert data is not None, "被切掉的是尾部空白，正文仍然要能解析"
