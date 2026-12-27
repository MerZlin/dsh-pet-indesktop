# -*- coding: utf-8 -*-
"""任务记录「只看这一轮」：没有匹配就**说没有**，绝不拿别的会话顶上（终审 P2，2026-11-23）。

修前的行为：从核对卡/故障卡进来会请求「只看这一条会话」，而 `_visible_tasks()` 在筛不到
任何任务时退回 `tasks[:1]`——屏上是**另一条会话**的最新一条任务，副标题却仍写着"只看这
一轮所在会话的记录"。用户会把别人的任务当成这一轮的证据，这比"少一条记录"坏得多。

三条纪律（本文件逐个钉住）：

1. 筛不到就是**空结果** + 一句人话「没有找到这一轮记录」，不伪选其它会话；
2. 筛选本身要**留着**（这是用户点的那一轮的事实），迟到的那条记录一进快照就能显示出来；
3. 回到全部是**另一个动作**（「看全部记录」），「刷新」只按磁盘重读、保留筛选。
"""
from __future__ import annotations

import json
import os
import pathlib
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import task_log as task_log_mod  # noqa: E402
from pet.assistant.task_log import TaskLogDrawer  # noqa: E402
from pet.chat.agent_timeline import TimelineDay, TimelineTask  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def _now() -> datetime:
    return datetime.now().astimezone()


def _task(session_id: str, title: str, *, minutes: int = 0) -> TimelineTask:
    return TimelineTask(kind="turn", started=_now() - timedelta(minutes=minutes),
                        title=title, session_id=session_id)


def _install(monkeypatch, tasks):
    """把"当天读到的任务"换成给定的一份（`refresh()` 每次都读它）。"""
    monkeypatch.setattr(task_log_mod, "load_day", lambda *a, **k: TimelineDay(
        day=_now().date(), tasks=tuple(tasks)))


def _drawer(tmp_path) -> TaskLogDrawer:
    return TaskLogDrawer(Config(base=tmp_path))


# ---------------------------------------------------------------- 1. 无匹配
def test_a_session_without_records_shows_an_explicit_empty_state(tmp_path, monkeypatch):
    """目标会话一条记录都没有：空态明说，屏上一条别人的任务都不许有。"""
    _install(monkeypatch, [_task("session:other", "别人的一轮"), _task("session:x", "也不算")])
    drawer = _drawer(tmp_path)
    try:
        drawer.refresh()
        assert len(drawer.labels()) == 2, "先说清基线：全部记录是两条"

        assert drawer.focus_session("session:missing") is True, "筛选本身被接受了"
        assert drawer.focus_active() is True, "筛选要留着（用户点的就是这一轮）"
        assert drawer.labels() == [], "不许退回别的会话"
        assert drawer.focus_empty() is True

        # 屏上那两句人话（不是"还没有任务记录"，那是"整台电脑都没记录"的意思）
        assert drawer.empty_title.text() == "没有找到这一轮记录", drawer.empty_title.text()
        assert "看全部记录" in drawer.empty_label.text(), drawer.empty_label.text()
        assert not drawer._empty_box.isHidden(), "这句话必须真的露出来"
        # 副标题仍在说"只看这一轮"，并且指向正确的出口
        assert drawer.subtitle.text() == task_log_mod.FOCUS_SUBTITLE, drawer.subtitle.text()
        assert "刷新" not in drawer.subtitle.text(), "刷新不清筛选，别把用户指错"
        # 出口在（父窗没显示时 isVisible() 恒 False，所以判 isHidden()）
        assert not drawer.show_all_btn.isHidden(), "焦点态必须有「看全部记录」"
    finally:
        drawer.deleteLater()


def test_the_old_fallback_to_the_latest_task_is_gone(tmp_path, monkeypatch):
    """那条缺陷的**原文形态**：最新一条属于别的会话，目标会话没有记录。"""
    _install(monkeypatch, [_task("session:other", "别人的一轮")])
    drawer = _drawer(tmp_path)
    try:
        drawer.focus_session("session:missing")
        assert "别人的一轮" not in "\n".join(drawer.labels()), drawer.labels()
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 2. 正常匹配
def test_a_matching_session_lists_only_that_session(tmp_path, monkeypatch):
    _install(monkeypatch, [
        _task("session:other", "别人的一轮", minutes=1),
        _task("session:target", "这一轮的第一步", minutes=5),
        _task("session:target", "这一轮本身", minutes=9),
    ])
    drawer = _drawer(tmp_path)
    try:
        drawer.focus_session("session:target")
        text = "\n".join(drawer.labels())
        assert "这一轮的第一步" in text and "这一轮本身" in text, text
        assert "别人的一轮" not in text, text
        assert drawer.focus_empty() is False
        assert drawer._empty_box.isHidden(), "有记录时不许同时说'没有找到'"
        assert not drawer.show_all_btn.isHidden(), "焦点态一直留着出口"
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 3. 迟到匹配
def test_a_late_record_shows_up_without_dropping_the_filter(tmp_path, monkeypatch):
    """先空后到：刷新保留筛选，那一轮真的写进记录之后自己就出来了。"""
    _install(monkeypatch, [_task("session:other", "别人的一轮")])
    drawer = _drawer(tmp_path)
    try:
        drawer.focus_session("session:target")
        assert drawer.labels() == [] and drawer.focus_empty() is True

        # 这一轮终于写进了审计：`refresh()` 重读，但**不**清筛选
        _install(monkeypatch, [
            _task("session:target", "迟到的那一轮", minutes=0),
            _task("session:other", "别人的一轮", minutes=3),
        ])
        drawer.refresh()
        assert drawer.focus_active() is True, "刷新不许把筛选清掉"
        assert drawer.labels() == [drawer.labels()[0]], drawer.labels()
        assert "迟到的那一轮" in drawer.labels()[0], drawer.labels()
        assert drawer.focus_empty() is False
        assert drawer._empty_box.isHidden(), "记录到了，空态要收起来"
        assert drawer.empty_title.text() == task_log_mod.EMPTY_TITLE, "标题回到常态那一句"
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 4. 回到全部
def test_showing_all_records_drops_the_filter_and_the_exit(tmp_path, monkeypatch):
    _install(monkeypatch, [_task("session:other", "别人的一轮"), _task("session:x", "第二条")])
    drawer = _drawer(tmp_path)
    try:
        drawer.focus_session("session:missing")
        assert drawer.labels() == []

        drawer.show_all_btn.click()
        app.processEvents()
        assert drawer.focus_active() is False, "点「看全部记录」才清筛选"
        assert len(drawer.labels()) == 2, drawer.labels()
        assert drawer.show_all_btn.isHidden() is True, "回到全部之后这枚出口要收起来"
        assert drawer.subtitle.text() == task_log_mod._SUBTITLE, drawer.subtitle.text()
        assert drawer.empty_title.text() == task_log_mod.EMPTY_TITLE
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 5. 真实审计文件
def test_the_filter_reads_the_session_from_the_audit_file(tmp_path, monkeypatch):
    """不用替身：真写一份审计，让读层把 `session` 带到任务上，再按它筛。"""
    monkeypatch.undo()
    cfg = Config(base=tmp_path)
    path = pathlib.Path(cfg.dir) / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = _now().isoformat(timespec="seconds")
    rows = [
        {"ts": stamp, "character": "assistant", "turn": "t-1", "session": "session:target",
         "tool": "fs_read", "args": {}, "ok": True, "code": "", "result_chars": 1},
        {"ts": stamp, "character": "assistant", "turn": "t-2", "session": "session:other",
         "tool": "fs_write", "args": {}, "ok": True, "code": "", "result_chars": 1},
    ]
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8")
    drawer = TaskLogDrawer(cfg)
    try:
        drawer.refresh()
        assert len(drawer.labels()) >= 2, drawer.labels()
        drawer.focus_session("session:target")
        text = "\n".join(drawer.labels())
        assert "读文件" in text, text
        assert "写文件" not in text, f"别的会话的任务不许露：{text}"
    finally:
        drawer.deleteLater()
