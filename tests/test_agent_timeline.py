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

#: 本文件「今天」与 `load_day` 内部的 `now` 必须来自**同一个**时刻。
#: `load_day` 拿自己那个 `now` 做"最多回看 7 天 / 不许看未来"的截断
#: （`pet/chat/agent_timeline.py:559-565`），而时刻原先是在用例侧与产品侧各取一次；
#: 一旦 T1→T2 跨过午夜，`result.day` 变成 `today-5` 且 `future` 不再是未来，
#: 两条断言同时翻红（实测：污染下 `date(2026,10,25) != date(2026,10,30)-6d`）。
#: 修法按 `AGENTS.md` 的纪律：**只取一次时刻**，之后每一处 `load_day` 都显式传
#: `now=FROZEN_NOW`——产品侧的 `datetime.now()` 因此一次都不会被读到，跨午夜无从下手。
FROZEN_NOW = datetime.now().astimezone()
TODAY = FROZEN_NOW.date()


def _iso(day, hour, minute, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=TZ).isoformat(timespec="seconds")


def _audit_row(*, ts, tool="fs_list", turn="", session="", args=None, ok=True, code="", duration_ms=10.0,
               character=CHAR):
    return {
        "ts": ts,
        "character": character,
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
    day = TODAY
    text = "帮我看看下载里的报告，再念一下屏幕上的字"
    _write_session(tmp_path, _session_with_turn(day, "turn-1", text))
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0, 0), tool="fs_list", turn="turn-1", session="s1", duration_ms=11.0),
        _audit_row(ts=_iso(day, 10, 0, 1), tool="fs_read", turn="turn-1", session="s1", duration_ms=22.0),
        _audit_row(ts=_iso(day, 10, 0, 2), tool="screen_ocr", turn="turn-1", session="s1", duration_ms=33.0),
    ])

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert len(result.tasks) == 1
    task = result.tasks[0]
    assert task.kind == "turn"
    assert task.title == text[:40]
    assert [tool.name for tool in task.tools] == ["fs_list", "fs_read", "screen_ocr"]
    assert task.total_ms == 66.0
    assert len(task.tools) == 3
    assert result.skipped_lines == 0


def test_timeline_legacy_lines_without_turn_are_minute_grouped_and_labelled(tmp_path):
    day = TODAY
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 9, 0, 0), tool="fs_read"),
        _audit_row(ts=_iso(day, 9, 0, 30), tool="fs_read"),
        _audit_row(ts=_iso(day, 9, 0, 40), tool="screen_ocr"),
        _audit_row(ts=_iso(day, 9, 2, 0), tool="fs_read"),
    ])

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert len(result.tasks) == 3
    assert [task.started for task in result.tasks] == sorted(
        [task.started for task in result.tasks], reverse=True,
    )
    assert all(task.label == "较早记录，无回合归属" for task in result.tasks)
    grouped = next(task for task in result.tasks if task.tools and task.tools[0].name == "fs_read × 2")
    assert grouped.total_ms == 20.0
    assert all(task.kind == "legacy" for task in result.tasks)


def test_timeline_only_reads_bounded_tail(tmp_path):
    day = TODAY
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

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert result.truncated is True
    assert result.audit_lines <= 2000
    assert result.audit_bytes <= 512 * 1024
    assert all("ancient_tool" not in tool.name for task in result.tasks for tool in task.tools)


def test_timeline_skips_corrupt_lines_without_failing(tmp_path):
    day = TODAY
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

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert result.skipped_lines == 2
    tools = [tool.name for task in result.tasks for tool in task.tools]
    assert "fs_list" in tools and "fs_read" in tools


def test_timeline_never_contains_screen_content(tmp_path):
    day = TODAY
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

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    rendered = repr(result)
    assert "SCREEN_SECRET" not in rendered
    assert "screen-secret.png" not in rendered
    assert "screen_region" in rendered  # 只允许区域/尺寸这类元信息


def test_timeline_shows_basename_with_full_path_in_detail(tmp_path):
    """隐私断言打在**真实渲染**上：卡片只露 basename，完整路径只在展开详情里。

    旧断言读的是 ``TimelineTask.summary_text``——产品代码里没有任何消费者（死属性），
    断言再多绿也保护不了用户看到的东西（v1-beta 三路盲审中 9）。
    """
    from PySide6.QtWidgets import QApplication, QLabel, QToolButton, QWidget

    from pet.chat.agent_timeline_dialog import AgentTimelineDialog

    qapp = QApplication.instance() or QApplication([])
    day = TODAY
    full_path = r"C:\Users\me\Documents\secret\report.txt"
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0), tool="fs_read", args={"path": full_path}),
    ])

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    tool = result.tasks[0].tools[0]
    assert tool.path_basename == "report.txt"
    assert tool.path_full == full_path
    assert full_path in tool.detail

    dialog = AgentTimelineDialog(tmp_path, "", CHAR)
    try:
        card = dialog._task_card(result.tasks[0])
        face = [label.text() for label in card.findChildren(QLabel)]
        assert any("1 次工具调用" in text for text in face)
        # 卡片正面（时间/标题/元信息）不许出现完整路径的任何一段。
        assert not any("Users" in text or "secret" in text or "report.txt" in text
                       for text in face), face

        toggle = card.findChild(QToolButton, "timelineTaskToggle")
        assert toggle is not None
        toggle.setChecked(True)
        qapp.processEvents()
        detail = card.findChild(QWidget, "timelineTaskDetail")
        assert detail is not None
        detail_texts = [label.text() for label in detail.findChildren(QLabel)]
        assert any("fs_read" in text for text in detail_texts), detail_texts
        # 完整路径（basename 也在其中）只在展开后的详情里。
        assert any(full_path in text for text in detail_texts), detail_texts
    finally:
        dialog.close()
        dialog.deleteLater()


def test_timeline_aggregates_proactive_memory_without_window_title(tmp_path):
    day = TODAY
    (Path(tmp_path) / "proactive_screen_memory.json").write_text(
        json.dumps({"entries": [{
            "ts": datetime(day.year, day.month, day.day, 9, 30, tzinfo=TZ).timestamp(),
            "process": "Code.exe",
            "activity": "写代码",
            "title": "秘密窗口标题",
        }]}, ensure_ascii=False),
        encoding="utf-8",
    )

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert len(result.tasks) == 1
    task = result.tasks[0]
    assert task.kind == "proactive"
    assert "Code.exe" in task.title
    assert "写代码" in task.title
    assert "窗口标题未记录" in task.note
    assert "秘密窗口标题" not in repr(result)


def test_timeline_day_boundary_uses_local_timezone(tmp_path):
    today = TODAY
    yesterday = today - timedelta(days=1)
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(yesterday, 23, 59, 59), tool="fs_list"),
        _audit_row(ts=_iso(today, 0, 0, 1), tool="fs_read"),
    ])

    today_result = load_day(tmp_path, "", CHAR, today, now=FROZEN_NOW)
    yesterday_result = load_day(tmp_path, "", CHAR, yesterday, now=FROZEN_NOW)
    assert [tool.name for task in today_result.tasks for tool in task.tools] == ["fs_read"]
    assert [tool.name for task in yesterday_result.tasks for tool in task.tools] == ["fs_list"]


def test_timeline_shows_file_digest_from_session_with_basename_only(tmp_path):
    day = TODAY
    session = ChatSession.create(CHAR, "test", "sys")
    session.session_id = "digest-1"
    session.messages = [
        ChatMessage("user", "[文件识别] 文件：report.txt（共 1 个）",
                    created_at=_iso(day, 11, 0), message_id="u1"),
        ChatMessage("assistant", "这是模型转述的摘要：" + "很长的摘要" * 100,
                    created_at=_iso(day, 11, 1), message_id="a1"),
    ]
    _write_session(tmp_path, session)

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    digest_tasks = [task for task in result.tasks if task.kind == "file_digest"]
    assert len(digest_tasks) == 1
    task = digest_tasks[0]
    assert "report.txt" in task.title
    assert "Users" not in task.title
    assert len(task.digest) <= 121  # 120 字符 + 省略号
    assert "模型转述" in task.note
    assert task.session_id == "digest-1"


def test_timeline_day_navigation_is_capped_at_seven_days(tmp_path):
    today = TODAY
    result = load_day(tmp_path, "", CHAR, today - timedelta(days=30), now=FROZEN_NOW)
    assert result.day == today - timedelta(days=6)
    future = load_day(tmp_path, "", CHAR, today + timedelta(days=1), now=FROZEN_NOW)
    assert future.day == today


def test_digest_stays_on_its_day_after_session_is_modified_later(tmp_path):
    """昨天产生的摘要，今天继续聊（文件 mtime 变成今天）后仍属于昨天。

    旧实现按 mtime 落进目标日才读文件，于是在「今天」的列表里看不到它，在「昨天」
    的列表里也看不到它——摘要跨日消失（v1-beta 三路盲审中 4）。
    """
    import os

    today = TODAY
    yesterday = today - timedelta(days=1)
    session = ChatSession.create(CHAR, "test", "sys")
    session.session_id = "cross-day"
    session.messages = [
        ChatMessage("user", "[文件识别] 文件：yesterday.txt（共 1 个）",
                    created_at=_iso(yesterday, 18, 0), message_id="u1"),
        ChatMessage("assistant", "昨天的摘要", created_at=_iso(yesterday, 18, 1), message_id="a1"),
        ChatMessage("user", "今天接着聊", created_at=_iso(today, 9, 0), message_id="u2"),
        ChatMessage("assistant", "今天接着答", created_at=_iso(today, 9, 1), message_id="a2"),
    ]
    path = _write_session(tmp_path, session)
    # 文件 mtime = 今天（今天又聊了几句），但摘要那条消息属于昨天。
    later = datetime(today.year, today.month, today.day, 9, 5, tzinfo=TZ).timestamp()
    os.utime(path, (later, later))

    yesterday_tasks = [task for task in load_day(tmp_path, "", CHAR, yesterday, now=FROZEN_NOW).tasks
                       if task.kind == "file_digest"]
    assert len(yesterday_tasks) == 1
    assert "yesterday.txt" in yesterday_tasks[0].title
    today_tasks = [task for task in load_day(tmp_path, "", CHAR, today, now=FROZEN_NOW).tasks
                   if task.kind == "file_digest"]
    assert today_tasks == []


def test_audit_tail_read_stays_bounded_when_file_grows_after_stat(tmp_path, monkeypatch):
    """stat 之后并发追加：读取长度仍是 stat 时算出的硬上限（中 5）。

    旧实现 ``handle.read()`` 不带参数，会一路读到新 EOF——上限只在 stat 那一刻成立。
    """
    day = TODAY
    path = _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0), tool="fs_list", args={"path": "x" * 300})
        for _ in range(20)
    ])
    assert path.stat().st_size > 1024
    real_open = Path.open
    appended = []

    def growing_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self == path and not appended:
            appended.append(True)
            with real_open(self, "ab") as appender:
                appender.write(b'{"ts": "2026-10-22T10:00:00+08:00", "tool": "late", "pad": "'
                               + b"z" * 4096 + b'"}\n')
        return handle

    monkeypatch.setattr(Path, "open", growing_open)
    tail = read_audit_tail(path, max_bytes=1024)
    assert appended, "本次用例没有真的模拟出并发追加"
    assert tail.bytes_read <= 1024
    assert all(record["tool"] != "late" for record in tail.records)


def test_digest_survives_title_lookup_budget(tmp_path):
    """60 个回合的标题反查不许把文件摘要的读取预算吃光（中 8）。

    旧实现两份用途共用 50 个文件预算：标题先把预算用尽，摘要整天为 0 且无提示。
    """
    day = TODAY
    for index in range(60):
        session = _session_with_turn(day, f"turn-{index}", f"第 {index} 个回合")
        session.session_id = f"s{index}"
        _write_session(tmp_path, session)
    digest_session = ChatSession.create(CHAR, "test", "sys")
    digest_session.session_id = "digest-budget"
    digest_session.messages = [
        ChatMessage("user", "[文件识别] 文件：keep.txt（共 1 个）",
                    created_at=_iso(day, 12, 0), message_id="u1"),
        ChatMessage("assistant", "摘要内容", created_at=_iso(day, 12, 1), message_id="a1"),
    ]
    _write_session(tmp_path, digest_session)
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 13, 0), tool="fs_list",
                   turn=f"turn-{index}", session=f"s{index}")
        for index in range(60)
    ])

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    digests = [task for task in result.tasks if task.kind == "file_digest"]
    assert len(digests) == 1, [task.kind for task in result.tasks]
    assert "keep.txt" in digests[0].title


def test_budget_exhausted_title_is_not_reported_as_missing_record(tmp_path, monkeypatch):
    """预算用尽要说「这次没读到」，不许谎报「会话记录已不可用」（中 8 的文案半边）。"""
    from pet.chat import agent_timeline as timeline

    day = TODAY
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0), tool="fs_list", turn="turn-1", session="gone"),
    ])
    missing = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    turn = next(task for task in missing.tasks if task.kind == "turn")
    assert turn.note == timeline.NOTE_SESSION_MISSING
    assert turn.title == timeline.TITLE_SESSION_MISSING

    # 预算为 0：一次文件都读不到，此时必须说「本次没读到」而不是「记录已不可用」。
    monkeypatch.setattr(timeline, "MAX_SESSION_FILES", 0)
    limited = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    turn = next(task for task in limited.tasks if task.kind == "turn")
    assert turn.note == timeline.NOTE_SESSION_BUDGET
    assert turn.title == timeline.TITLE_SESSION_BUDGET


def test_timeline_module_is_qt_free_and_offline():
    source = Path(__file__).resolve().parent.parent / "pet" / "chat" / "agent_timeline.py"
    text = source.read_text(encoding="utf-8")
    for forbidden in ("PySide6", "PyQt", "urllib", "socket", "requests.", "http.client"):
        assert forbidden not in text
    assert "proactive_memory" not in text


def test_file_digest_marker_prefix_has_single_source():
    """``[文件识别]`` 只在一处定义：写侧（file_interpret）与读侧（时间线）共用（低 13）。"""
    from pet.chat.agent_timeline import FILE_DIGEST_MARKER_PREFIX as timeline_prefix
    from pet.file_digest import FILE_DIGEST_MARKER_PREFIX
    from pet.file_interpret import FILE_DIGEST_MARKER_PREFIX as interpret_prefix

    assert FILE_DIGEST_MARKER_PREFIX == interpret_prefix == timeline_prefix == "[文件识别]"

    pet_dir = Path(__file__).resolve().parents[1] / "pet"
    literal = '"' + "[文件识别]" + '"'
    offenders = sorted(
        str(path.relative_to(pet_dir)).replace("\\", "/")
        for path in pet_dir.rglob("*.py")
        if literal in path.read_text(encoding="utf-8")
    )
    assert offenders == ["file_digest.py"], offenders


# ------------------------------------------------------------------ 按角色过滤（S1 阻断项）
# 设计稿 docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md §4.5：助手接入后，同一份
# chat-agent-audit.jsonl 里同时有 assistant 与角色的行；读侧必须按 character 过滤，
# 否则本角色的时间线会把别人的行显示成「无标题任务」。

def test_load_day_filters_rows_by_character(tmp_path):
    day = TODAY
    _write_session(tmp_path, _session_with_turn(day, "turn-1", "角色的任务"))
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0, 0), tool="fs_list", turn="turn-1", session="s1"),
        _audit_row(ts=_iso(day, 10, 0, 1), tool="fs_write", turn="turn-9",
                   session="s9", character="assistant"),
    ])

    own = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert [tool.name for task in own.tasks for tool in task.tools] == ["fs_list"]
    assert own.tasks[0].title == "角色的任务"

    assistant = load_day(tmp_path, "", "assistant", day, now=FROZEN_NOW)
    assert [tool.name for task in assistant.tasks for tool in task.tools] == ["fs_write"]
    # 助手那边没有会话文件反查标题 → 如实说「不可用」，不是把角色的标题拿过来
    assert assistant.tasks[0].title == "无标题任务（会话记录不可用）"


def test_load_day_keeps_legacy_rows_without_character(tmp_path):
    """老审计行没有 character 字段（写这两者之前的版本）：不许因为过滤而丢。"""
    day = TODAY
    row = _audit_row(ts=_iso(day, 9, 0, 0), tool="fs_read")
    row.pop("character")
    _write_audit(tmp_path, [row])

    result = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert [tool.name for task in result.tasks for tool in task.tools] == ["fs_read"]


# 严格归属（4.5.0 终审 A）：上面的「老行属于所有人」对**角色**是正确方向（升级不许
# 丢历史），对**助手**是错的：助手的时间线会把角色早期那些没有 character 的匿名行
# 全部继承下来，用户看到的是别人的工具记录。所以严格策略是显式开关，默认不变。
def test_load_day_strict_ownership_drops_anonymous_rows(tmp_path):
    day = TODAY
    anonymous = _audit_row(ts=_iso(day, 9, 0, 0), tool="fs_read")
    anonymous.pop("character")
    _write_audit(tmp_path, [
        anonymous,
        _audit_row(ts=_iso(day, 9, 1, 0), tool="fs_list", turn="t-a", session="s-a",
                   character="assistant"),
    ])

    strict = load_day(tmp_path, "", "assistant", day, strict_ownership=True, now=FROZEN_NOW)
    assert [tool.name for task in strict.tasks for tool in task.tools] == ["fs_list"]

    # 同一份数据，角色侧的默认口径不变：匿名老行照留（助手那行照旧不属于角色）。
    legacy_default = load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW)
    assert [tool.name for task in legacy_default.tasks for tool in task.tools] == ["fs_read"]


def test_load_day_strict_ownership_still_keeps_rows_that_own_themselves(tmp_path):
    """严格 ≠ 空：真正属于本命名空间的行照旧逐条读出（含没有 turn 的老式行）。"""
    day = TODAY
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 9, 0, 0), tool="fs_list", character="assistant"),
        _audit_row(ts=_iso(day, 10, 0, 1), tool="fs_write", turn="t9", session="s9",
                   character=CHAR),
    ])

    strict = load_day(tmp_path, "", "assistant", day, strict_ownership=True, now=FROZEN_NOW)
    assert [tool.name for task in strict.tasks for tool in task.tools] == ["fs_list"]


def test_load_day_without_character_id_keeps_every_character(tmp_path):
    """不传 character_id = 旧行为（全量），供不知道归属的调用方沿用。"""
    day = TODAY
    _write_audit(tmp_path, [
        _audit_row(ts=_iso(day, 10, 0, 0), tool="fs_list", turn="t1", session="s1"),
        _audit_row(ts=_iso(day, 10, 0, 1), tool="fs_write", turn="t2",
                   session="s2", character="assistant"),
    ])

    result = load_day(tmp_path, "", "", day, now=FROZEN_NOW)
    assert sorted(tool.name for task in result.tasks for tool in task.tools) == [
        "fs_list", "fs_write"]


def test_load_day_reads_an_alternate_audit_filename(tmp_path):
    """`audit_filename` 参数默认是旧文件名；显式传别的文件名时只读那一份。"""
    from pet.chat.agent_timeline import EMPTY_AUDIT

    day = TODAY
    _write_audit(tmp_path, [_audit_row(ts=_iso(day, 10, 0, 0), tool="fs_list")])
    assert EMPTY_AUDIT == "chat-agent-audit.jsonl"

    assert [t.name for task in load_day(tmp_path, "", CHAR, day, now=FROZEN_NOW).tasks for t in task.tools] == [
        "fs_list"]
    assert load_day(
        tmp_path, "", CHAR, day, audit_filename="assistant-agent-audit.jsonl",
        now=FROZEN_NOW).tasks == ()
