# -*- coding: utf-8 -*-
"""K7 步骤耗时：任务记录里耗时按**秒**说人话，缺失时如实写「未提供」。

复用审计行里已有的 `duration_ms`（`chat-agent-audit.jsonl` 一直在写），不新增字段、
不新开文件。三条纪律：

1. **一秒以上才占字**：`1.2 秒`；一秒以内**不写时长**（`38ms` 是开发者读数，用户
   读不出差别，ops5.5 UI 评审 P1）——行文案、复制摘要、行内控件三处同一口径；
2. **没有就说未提供**：老行/畸形行不许被夹成 `0 秒`（那是"确实没花时间"的意思）；
3. **真的 0 也是真读数**：`duration_ms: 0` 的 `duration_provided` 仍是 `True`（读层
   口径不变），只是它落在"一秒以内"，主面上不占字。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import task_log as task_log_mod  # noqa: E402
from pet.assistant.task_log import TaskLogDrawer, format_duration  # noqa: E402
from pet.chat.agent_timeline import (  # noqa: E402
    TimelineDay,
    TimelineTask,
    TimelineTool,
    read_audit_tail,
)
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write_audit(root: Path, rows) -> None:
    path = root / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _row(*, tool: str = "fs_read", duration=3.0, ok: bool = True, code: str = "",
         turn: str = "t-duration", session: str = "sess-duration") -> dict:
    row = {"ts": _now_iso(), "character": "assistant", "turn": turn, "session": session,
           "tool": tool, "args": {}, "ok": ok, "code": code, "result_chars": 1}
    if duration is not None:
        row["duration_ms"] = duration
    return row


def _drawer(cfg) -> TaskLogDrawer:
    return TaskLogDrawer(cfg)


# ---------------------------------------------------------------- 1. 读层如实
def test_read_layer_marks_missing_duration_as_not_provided(tmp_path):
    _write_audit(tmp_path, [_row(duration=None), _row(tool="fs_write", duration=2.5)])
    tail = read_audit_tail(tmp_path / "chat-agent-audit.jsonl")
    assert len(tail.records) == 2
    assert tail.records[0]["duration_provided"] is False, "缺字段 = 未提供"
    assert tail.records[0]["duration_ms"] == 0.0, "数值位保持旧口径（别的读侧仍按 0 累加）"
    assert tail.records[1]["duration_provided"] is True


@pytest.mark.parametrize("bad", ["12.5", None, {"a": 1}, [], True])
def test_malformed_duration_is_not_provided(tmp_path, bad):
    row = _row()
    row["duration_ms"] = bad
    _write_audit(tmp_path, [row])
    tail = read_audit_tail(tmp_path / "chat-agent-audit.jsonl")
    assert tail.records[0]["duration_provided"] is False, bad


def test_a_real_zero_duration_is_still_a_reading(tmp_path):
    _write_audit(tmp_path, [_row(duration=0)])
    tail = read_audit_tail(tmp_path / "chat-agent-audit.jsonl")
    assert tail.records[0]["duration_provided"] is True
    assert format_duration(0.0, provided=True) == "", "一秒以内不占字"
    assert format_duration(0.0, provided=False) == "未提供"


def test_format_duration_speaks_in_seconds_only():
    """P1（ops5.5 UI 评审）：毫秒数不上屏——<1s 不写时长，≥1s 写「1.2 秒」。"""
    assert format_duration(3.0, provided=True) == ""
    assert format_duration(999.0, provided=True) == ""
    assert format_duration(1000.0, provided=True) == "1.0 秒"
    assert format_duration(12345.0, provided=True) == "12.3 秒"
    assert format_duration(None, provided=False) == "未提供"
    assert "ms" not in format_duration(999.0, provided=True)


# ---------------------------------------------------------------- 2. 行文案 / 复制
def _task(*tools, started=None, title="整理下载"):
    return TimelineTask(
        kind="turn",
        started=started or datetime.now().astimezone(),
        title=title,
        tools=tuple(tools),
        total_ms=sum(tool.duration_ms for tool in tools),
        total_provided=any(tool.duration_provided for tool in tools),
    )


def test_row_text_shows_each_step_duration(tmp_path):
    cfg = Config(base=tmp_path)
    tasks = (_task(
        TimelineTool(name="fs_read", ok=True, duration_ms=3.0, duration_provided=True),
        TimelineTool(name="fs_write", ok=True, duration_ms=1250.0, duration_provided=True)),
    )
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(
        day=datetime.now().astimezone().date(), tasks=tasks)
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "写文件 1.2 秒" in text, text
        assert "读文件" in text, text
        assert "读文件 3" not in text, f"一秒以内的步骤不写数字：{text}"
        assert "耗时 1.3 秒" in text, text
        assert "ms" not in text, text
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


def test_a_step_without_duration_says_not_provided_and_never_zero(tmp_path):
    cfg = Config(base=tmp_path)
    tasks = (TimelineTask(
        kind="turn", started=datetime.now().astimezone(), title="老记录",
        tools=(TimelineTool(name="fs_read", ok=True, duration_ms=0.0,
                            duration_provided=False),),
        total_ms=0.0, total_provided=False),)
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(
        day=datetime.now().astimezone().date(), tasks=tasks)
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "未提供" in text, text
        assert "0ms" not in text, f"没有耗时却写成了 0ms：{text}"
        assert "0.0s" not in text and "0.0 秒" not in text, text
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


def test_copy_summary_carries_the_step_durations(tmp_path):
    cfg = Config(base=tmp_path)
    tasks = (_task(
        TimelineTool(name="fs_list", ok=True, duration_ms=8.0, duration_provided=True),
        TimelineTool(name="exec", ok=False, code="exec_timeout", duration_ms=2000.0,
                     duration_provided=True)),)
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(
        day=datetime.now().astimezone().date(), tasks=tasks)
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        row = drawer.row_widgets()[0]
        assert row.copy_summary() is True
        clipboard = QApplication.clipboard().text()
        assert "列目录" in clipboard, clipboard
        assert "执行命令 2.0 秒" in clipboard, clipboard
        assert "耗时 2.0 秒" in clipboard, clipboard
        assert "ms" not in clipboard, clipboard
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


def test_the_row_widget_has_a_duration_column(tmp_path):
    cfg = Config(base=tmp_path)
    tasks = (_task(
        TimelineTool(name="fs_read", ok=True, duration_ms=1500.0, duration_provided=True)),)
    original = task_log_mod.load_day
    task_log_mod.load_day = lambda *a, **k: TimelineDay(
        day=datetime.now().astimezone().date(), tasks=tasks)
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        row = drawer.row_widgets()[0]
        assert row.duration_text() == "1.5 秒", row.duration_text()
        # 缺失时控件里也要写「未提供」，不是 0
        missing = TimelineTask(
            kind="turn", started=datetime.now().astimezone(), title="老记录",
            tools=(TimelineTool(name="fs_read", ok=True, duration_ms=0.0,
                                duration_provided=False),),
            total_ms=0.0, total_provided=False)
        task_log_mod.load_day = lambda *a, **k: TimelineDay(
            day=datetime.now().astimezone().date(), tasks=(missing,))
        drawer.refresh()
        assert drawer.row_widgets()[0].duration_text() == "未提供"
    finally:
        task_log_mod.load_day = original
        drawer.deleteLater()


# ---------------------------------------------------------------- 3. 真实审计行
def test_a_real_audit_round_trip_shows_the_step_durations(tmp_path):
    """真实写一行审计（含 duration_ms）→ 任务记录里就该看到那一步的耗时。

    两条都是跑得很快的文件操作（42ms / 7ms）：一秒以内不占字，所以主面上只留动作名，
    合计也不写——这不是"没读数"，悬停里说的是「不到 1 秒」。
    """
    cfg = Config(base=tmp_path)
    _write_audit(Path(cfg.dir), [
        _row(tool="fs_read", duration=42.0),
        _row(tool="fs_write", duration=7.0),
    ])
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "读文件" in text and "写文件" in text, text
        assert "耗时" not in text, text
        assert "ms" not in text, text
        assert drawer.row_widgets()[0].duration_text() == ""
        assert "不到 1 秒" in drawer.row_widgets()[0].duration_label.toolTip()
    finally:
        drawer.deleteLater()


def test_an_old_audit_row_without_duration_reads_as_not_provided(tmp_path):
    cfg = Config(base=tmp_path)
    _write_audit(Path(cfg.dir), [_row(duration=None)])
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "未提供" in text, text
        assert "0ms" not in text, text
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 4. K7 返工（P2-7）
#
# 畸形耗时（NaN / Infinity / 字符串数字 / bool / 缺字段）**不许进入合计**：它们既不是
# 0 毫秒，也不能被当成 0 悄悄摊进总数。合计要么完整、要么明确写成下界（`≥`）、
# 要么说「未提供」。


def _mixed_audit_rows(root) -> Path:
    path = Path(root) / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": _now_iso(), "character": "assistant", "turn": "t-mixed",
         "session": "s-mixed", "tool": "fs_read", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": 10.0},
        {"ts": _now_iso(), "character": "assistant", "turn": "t-mixed",
         "session": "s-mixed", "tool": "fs_write", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": "12.5"},      # 字符串数字
        {"ts": _now_iso(), "character": "assistant", "turn": "t-mixed",
         "session": "s-mixed", "tool": "fs_list", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": True},        # bool
        {"ts": _now_iso(), "character": "assistant", "turn": "t-mixed",
         "session": "s-mixed", "tool": "fs_grep", "args": {}, "ok": True,
         "code": "", "result_chars": 1},                             # 缺字段
    ]
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def test_nan_and_infinity_never_join_the_total(tmp_path):
    """P2-7：NaN/Infinity 不参与合计，也不许变成 0ms。"""
    cfg = Config(base=tmp_path)
    path = Path(cfg.dir) / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": _now_iso(), "character": "assistant", "turn": "t-nan",
         "session": "s-nan", "tool": "fs_read", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": 5.0},
        {"ts": _now_iso(), "character": "assistant", "turn": "t-nan",
         "session": "s-nan", "tool": "fs_write", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": float("nan")},
        {"ts": _now_iso(), "character": "assistant", "turn": "t-nan",
         "session": "s-nan", "tool": "fs_list", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": float("inf")},
    ]
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    tail = read_audit_tail(path)
    provided = [record["duration_provided"] for record in tail.records]
    assert provided == [True, False, False], provided

    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "读文件" in text, text
        assert "写文件 未提供" in text, text
        assert "列目录 未提供" in text, text
        # 合计只剩那一条有效读数（5ms < 1s，不占字），但"只是下界"这件事必须在悬停里
        assert "耗时" not in text, text
        assert "nan" not in text.lower(), text
        assert "ms" not in text, text
        tooltip = drawer.row_widgets()[0].duration_label.toolTip()
        assert "下界" in tooltip, tooltip
    finally:
        drawer.deleteLater()


def test_mixed_malformed_durations_are_marked_as_an_incomplete_total(tmp_path):
    cfg = Config(base=tmp_path)
    _mixed_audit_rows(cfg.dir)
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        row = drawer.row_widgets()[0]
        text = row.row_text()
        assert "读文件" in text, text
        assert "写文件 未提供" in text, text
        assert "列目录 未提供" in text, text
        # 合计只含那一条有效读数（10ms < 1s → 不占字），且明确是下界
        assert "耗时" not in text, text
        assert row.duration_text() == "", row.duration_text()
        tooltip = row.duration_label.toolTip()
        assert "下界" in tooltip, tooltip
        assert "ms" not in text, text
    finally:
        drawer.deleteLater()


def test_all_durations_malformed_says_not_provided(tmp_path):
    cfg = Config(base=tmp_path)
    path = Path(cfg.dir) / "chat-agent-audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": _now_iso(), "character": "assistant", "turn": "t-bad",
         "session": "s-bad", "tool": "fs_read", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": "abc"},
        {"ts": _now_iso(), "character": "assistant", "turn": "t-bad",
         "session": "s-bad", "tool": "fs_write", "args": {}, "ok": True,
         "code": "", "result_chars": 1, "duration_ms": float("nan")},
    ]
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    cfg = Config(base=tmp_path)
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "耗时 未提供" in text, text
        assert drawer.row_widgets()[0].duration_text() == "未提供"
        assert "0ms" not in text and "nan" not in text.lower(), text
    finally:
        drawer.deleteLater()


def test_a_complete_total_is_not_marked_as_a_lower_bound(tmp_path):
    """全部步骤都有有效耗时 → 合计就是完整的，不许标 `≥`（一秒以内则整段不写）。"""
    cfg = Config(base=tmp_path)
    _write_audit(Path(cfg.dir), [_row(tool="fs_read", duration=42.0),
                                 _row(tool="fs_write", duration=8.0)])
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "耗时" not in text, text
        assert "≥" not in text, text
        assert drawer.row_widgets()[0].duration_text() == ""
    finally:
        drawer.deleteLater()


def test_a_slow_step_shows_seconds_and_never_the_ms_suffix(tmp_path):
    """P1（ops5.5 UI 评审）：≥1s 写「1.2 秒」，主面上一处 `ms` 都不许留。"""
    cfg = Config(base=tmp_path)
    _write_audit(Path(cfg.dir), [_row(tool="exec_shell", duration=1250.0)])
    drawer = _drawer(cfg)
    try:
        drawer.refresh()
        text = drawer.labels()[0]
        assert "执行命令 1.2 秒" in text, text
        assert "耗时 1.2 秒" in text, text
        assert "ms" not in text and "1250" not in text, text
        assert drawer.row_widgets()[0].duration_text() == "1.2 秒"
    finally:
        drawer.deleteLater()
