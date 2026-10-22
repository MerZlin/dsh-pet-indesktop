# -*- coding: utf-8 -*-
"""Personal Agent v1-beta：审计时间线纯聚合（V1B-3）。

设计口径（spec §3.3）：
- 按**本地日**分组，默认今天，最多回看 7 天；
- 同一 ``turn`` 折叠成一条任务，标题取该回合用户消息前 40 字；
- 老数据没有 ``turn``：按 60 秒窗口 + 同 tool 聚合，并标注「较早记录，无回合归属」；
- 审计只读尾部 ≤512 KB / ≤2000 行；坏行跳过并计数；
- 屏幕内容永不进时间线；文件路径默认只显示 basename，完整路径只在详情里；
- 模块零 Qt、零网络。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from pet.chat.agent_timeline import load_day, read_audit_tail
from pet.chat.models import ChatMessage, ChatSession

TZ = datetime.now().astimezone().tzinfo
CHAR = "shenshen"


def _iso(day, hour, minute, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=TZ).isoformat(timespec="seconds")


def _audit_row(*, ts, tool="fs_list", turn="", session="", args=None, ok=True, code="", duration_ms=10.0):
    return {
        "ts": ts,
        "character": CHAR,
        "tool": tool,
        "args": args if args is not None else {},
        "ok": ok,
        "code": code,
        "result_chars": 12,
        "duration_ms": duration_ms,
        "turn": turn,
        "session": session,
    }


def _write_audit(config_dir: Path, rows: list[dict], name: str = "chat-agent-audit.jsonl") -> Path:
    path = Path(config_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _write_session(config_dir: Path, session: ChatSession) -> Path:
    folder = Path(config_dir) / "sessions" / session.character_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session.session_id}.json"
    path.write_text(json.dumps(session.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _session_with_turn(day, turn_id, text, *, session_id="s1", reply="回答"):
    session = ChatSession.create(CHAR, "test", "sys")
    session.session_id = session_id
    session.messages = [
        ChatMessage("user", text, created_at=_iso(day, 9, 0), message_id=turn_id),
        ChatMessage("assistant", reply, created_at=_iso(day, 9, 1), message_id="a1"),
    ]
    return session


def test_timeline_groups_same_turn_into_one_task(tmp_path):
    day = datetime.now().date()
    text = "帮我看看下载里的报告，再念一下屏幕上的字"
    _write_session(tmp_path, _session_with_turn(day, "turn-1", text))
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0, 0), tool="fs_list", turn="turn-1", session="s1", duration_ms=11.0),
        _audit_row(ts=_iso(day, 10, 0, 1), tool="fs_read", turn="turn-1", session="s1", duration_ms=22.0),
        _audit_row(ts=_iso(day, 10, 0, 2), tool="screen_ocr", turn="turn-1", session="s1", duration_ms=33.0),
    ])

    result = load_day(tmp_path, "", CHAR, day)
    assert len(result.tasks) == 1
    task = result.tasks[0]
    assert task.kind == "turn"
    assert task.title == text[:40]
    assert [tool.name for tool in task.tools] == ["fs_list", "fs_read", "screen_ocr"]
    assert task.total_ms == 66.0
    assert "3" in task.summary_text
    assert result.skipped_lines == 0


def test_timeline_legacy_lines_without_turn_are_minute_grouped_and_labelled(tmp_path):
    day = datetime.now().date()
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 9, 0, 0), tool="fs_read"),
        _audit_row(ts=_iso(day, 9, 0, 30), tool="fs_read"),
        _audit_row(ts=_iso(day, 9, 0, 40), tool="screen_ocr"),
        _audit_row(ts=_iso(day, 9, 2, 0), tool="fs_read"),
    ])

    result = load_day(tmp_path, "", CHAR, day)
    assert len(result.tasks) == 3
    assert [task.started for task in result.tasks] == sorted(
        [task.started for task in result.tasks], reverse=True,
    )
    assert all(task.label == "较早记录，无回合归属" for task in result.tasks)
    grouped = next(task for task in result.tasks if task.tools and task.tools[0].name == "fs_read × 2")
    assert grouped.total_ms == 20.0
    assert all(task.kind == "legacy" for task in result.tasks)


def test_timeline_only_reads_bounded_tail(tmp_path):
    day = datetime.now().date()
    rows = [_audit_row(ts=_iso(day, 0, 0, 1), tool="ancient_tool", args={"path": "x" * 300})]
    rows.extend(
        _audit_row(ts=_iso(day, 1, 0, 0), tool="fs_list", args={"path": "y" * 300})
        for _ in range(2600)
    )
    path = _write_audit(tmp_path, rows)
    assert path.stat().st_size > 512 * 1024

    tail = read_audit_tail(path)
    assert tail.truncated is True
    assert tail.lines_seen <= 2000
    assert all(record["tool"] != "ancient_tool" for record in tail.records)

    result = load_day(tmp_path, "", CHAR, day)
    assert result.truncated is True
    assert result.audit_lines <= 2000
    assert result.audit_bytes <= 512 * 1024
    assert all("ancient_tool" not in tool.name for task in result.tasks for tool in task.tools)


def test_timeline_skips_corrupt_lines_without_failing(tmp_path):
    day = datetime.now().date()
    path = Path(tmp_path) / "chat-agent-audit.jsonl"
    path.write_text(
        "\n".join([
            json.dumps(_audit_row(ts=_iso(day, 8, 0), tool="fs_list")),
            "{ this is not json",
            json.dumps({"ts": _iso(day, 8, 1), "tool": ["not", "a", "tool"]}),
            json.dumps(_audit_row(ts=_iso(day, 8, 2), tool="fs_read")),
        ]) + "\n",
        encoding="utf-8",
    )

    result = load_day(tmp_path, "", CHAR, day)
    assert result.skipped_lines == 2
    tools = [tool.name for task in result.tasks for tool in task.tools]
    assert "fs_list" in tools and "fs_read" in tools


def test_timeline_never_contains_screen_content(tmp_path):
    day = datetime.now().date()
    (Path(tmp_path) / "screen-secret.png").write_bytes(b"SCREEN_SECRET")
    # 会话里有任意正文（含敏感词）但没有文件识别 marker：时间线不得把它当标题/摘要。
    session = ChatSession.create(CHAR, "test", "sys")
    session.session_id = "ordinary"
    session.messages = [ChatMessage("user", "SCREEN_SECRET", created_at=_iso(day, 9, 0), message_id="m1")]
    _write_session(tmp_path, session)
    _write_audit(tmp_path, [
        _audit_row(
            ts=_iso(day, 9, 0), tool="screen_ocr",
            args={"screen_region": [0, 0, 100, 100], "screen_width": 1920, "screen_height": 1080},
        ),
    ])
    (Path(tmp_path) / "proactive_screen_memory.json").write_text(
        json.dumps({"entries": [{
            "ts": datetime(day.year, day.month, day.day, 9, 30, tzinfo=TZ).timestamp(),
            "process": "Code.exe",
            "activity": "写代码",
        }]}, ensure_ascii=False),
        encoding="utf-8",
    )

    result = load_day(tmp_path, "", CHAR, day)
    rendered = repr(result)
    assert "SCREEN_SECRET" not in rendered
    assert "screen-secret.png" not in rendered
    assert "screen_region" in rendered  # 只允许区域/尺寸这类元信息


def test_timeline_shows_basename_with_full_path_in_detail(tmp_path):
    day = datetime.now().date()
    full_path = r"C:\Users\me\Documents\secret\report.txt"
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0), tool="fs_read", args={"path": full_path}),
    ])

    result = load_day(tmp_path, "", CHAR, day)
    tool = result.tasks[0].tools[0]
    assert tool.path_basename == "report.txt"
    assert tool.path_full == full_path
    assert "Users" not in result.tasks[0].summary_text
    assert "report.txt" in result.tasks[0].summary_text
    assert full_path in tool.detail


def test_timeline_aggregates_proactive_memory_without_window_title(tmp_path):
    day = datetime.now().date()
    (Path(tmp_path) / "proactive_screen_memory.json").write_text(
        json.dumps({"entries": [{
            "ts": datetime(day.year, day.month, day.day, 9, 30, tzinfo=TZ).timestamp(),
            "process": "Code.exe",
            "activity": "写代码",
            "title": "秘密窗口标题",
        }]}, ensure_ascii=False),
        encoding="utf-8",
    )

    result = load_day(tmp_path, "", CHAR, day)
    assert len(result.tasks) == 1
    task = result.tasks[0]
    assert task.kind == "proactive"
    assert "Code.exe" in task.title
    assert "写代码" in task.title
    assert "窗口标题未记录" in task.note
    assert "秘密窗口标题" not in repr(result)


def test_timeline_day_boundary_uses_local_timezone(tmp_path):
    today = datetime.now().date()
    yesterday = today - timedelta(days=1)
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(yesterday, 23, 59, 59), tool="fs_list"),
        _audit_row(ts=_iso(today, 0, 0, 1), tool="fs_read"),
    ])

    today_result = load_day(tmp_path, "", CHAR, today)
    yesterday_result = load_day(tmp_path, "", CHAR, yesterday)
    assert [tool.name for task in today_result.tasks for tool in task.tools] == ["fs_read"]
    assert [tool.name for task in yesterday_result.tasks for tool in task.tools] == ["fs_list"]


def test_timeline_shows_file_digest_from_session_with_basename_only(tmp_path):
    day = datetime.now().date()
    session = ChatSession.create(CHAR, "test", "sys")
    session.session_id = "digest-1"
    session.messages = [
        ChatMessage("user", "[文件识别] 文件：report.txt（共 1 个）",
                    created_at=_iso(day, 11, 0), message_id="u1"),
        ChatMessage("assistant", "这是模型转述的摘要：" + "很长的摘要" * 100,
                    created_at=_iso(day, 11, 1), message_id="a1"),
    ]
    _write_session(tmp_path, session)

    result = load_day(tmp_path, "", CHAR, day)
    digest_tasks = [task for task in result.tasks if task.kind == "file_digest"]
    assert len(digest_tasks) == 1
    task = digest_tasks[0]
    assert "report.txt" in task.title
    assert "Users" not in task.title
    assert len(task.digest) <= 121  # 120 字符 + 省略号
    assert "模型转述" in task.note
    assert task.session_id == "digest-1"


def test_timeline_day_navigation_is_capped_at_seven_days(tmp_path):
    today = datetime.now().date()
    result = load_day(tmp_path, "", CHAR, today - timedelta(days=30), now=datetime.now())
    assert result.day == today - timedelta(days=6)
    future = load_day(tmp_path, "", CHAR, today + timedelta(days=1), now=datetime.now())
    assert future.day == today


def test_timeline_module_is_qt_free_and_offline():
    source = Path(__file__).resolve().parent.parent / "pet" / "chat" / "agent_timeline.py"
    text = source.read_text(encoding="utf-8")
    for forbidden in ("PySide6", "PyQt", "urllib", "socket", "requests.", "http.client"):
        assert forbidden not in text
    assert "proactive_memory" not in text
