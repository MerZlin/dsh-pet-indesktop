# -*- coding: utf-8 -*-
"""命令文件通道不得被旧状态桥 tailer 摄入（D4.5-B2 / Astra C1 反例）。

作者 v2 的 ``channel.js`` 会把模型下发的桌宠命令写成明文
``<桥目录>/dsh-petcmd-<pid>.jsonl``。我们的老状态桥只读脱敏 jsonl，tailer 的
glob 是 ``dsh*.jsonl``——那个文件恰好匹配，于是：

- 明文命令正文（用户可读的原句）进了状态消费路径；
- ``pet/command`` 不在直通名单 ⇒ 触发「未知桥接事件 → 请更新/重装 bridge」
  的用户可见气泡（周期性误报）；
- 陈旧清理只认 ``^dsh-(\\d+)\\.jsonl$``，它永远清不掉，文件数随 pid 无界增长。

本批把该通道整条删除（无任何消费者），并在消费侧加一道结构性防线：桥目录里
**名为 ``dsh-petcmd-*`` 的文件根本不算桥事件源**。这一道不依赖生产端行为，
装了旧副本/别的工具写了同名文件时同样不吞正文。
"""
from __future__ import annotations

import json

from PySide6.QtWidgets import QApplication

from pet.agent_link import DshMonitor

MARKER = "SECRET-COMMAND-BODY-7f3a"


def _monitor(tmp_path) -> DshMonitor:
    QApplication.instance() or QApplication([])
    mon = DshMonitor("dsh", tmp_path / "dsh-pet-standalone")
    mon.events_dir.mkdir(parents=True, exist_ok=True)
    return mon


def _petcmd_record(text: str = MARKER) -> dict:
    return {
        "ts": 1.0,
        "agent": "dsh",
        "event": "pet/command",
        "cmd": "say",
        "text": text,
        "inst": "boot-1",
    }


def test_petcmd_file_is_never_ingested(tmp_path):
    """``dsh-petcmd-<pid>.jsonl`` 既不出「未知桥接事件」，也不进状态消费路径。"""
    mon = _monitor(tmp_path)
    (mon.events_dir / "dsh-4242.jsonl").write_text("", encoding="utf-8")
    mon._online = True
    mon._poll()  # 首轮只建 tailer，不重放历史

    ingested: list[dict] = []
    unknown: list[tuple] = []
    mon.unknown_bridge_event.connect(lambda k, d: unknown.append((k, d)))
    original = mon._on_parsed_record

    def spy(data, cursor=None):
        ingested.append(data)
        return original(data, cursor)

    mon._on_parsed_record = spy
    try:
        petcmd = mon.events_dir / "dsh-petcmd-4242.jsonl"
        # 新文件的既有内容由 backfill 保护跳过，所以按真实节奏写两拍：
        # 第一拍发现文件，第二拍读到**追加**的那一行（命令通道正是这么写的）。
        petcmd.write_text(json.dumps(_petcmd_record()) + "\n", encoding="utf-8")
        mon._poll()
        with open(petcmd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_petcmd_record(MARKER + "-2")) + "\n")
        mon._poll()
    finally:
        mon._on_parsed_record = original
        mon.stop()

    assert [row.get("event") for row in ingested] == [], (
        "命令文件的记录不得进入状态消费路径: %r" % (ingested,)
    )
    assert MARKER not in json.dumps(ingested, ensure_ascii=False)
    assert unknown == [], "命令文件不得触发「未知桥接事件」提醒: %r" % (unknown,)


def test_petcmd_file_does_not_hide_real_events(tmp_path):
    """同一目录里的真桥文件照常被读——排除是**按名字**的，不是整目录停读。"""
    mon = _monitor(tmp_path)
    real = mon.events_dir / "dsh-4242.jsonl"
    real.write_text("", encoding="utf-8")
    mon._online = True
    mon._poll()

    ingested: list[dict] = []
    original = mon._on_parsed_record

    def spy(data, cursor=None):
        ingested.append(data)
        return original(data, cursor)

    mon._on_parsed_record = spy
    try:
        petcmd = mon.events_dir / "dsh-petcmd-4242.jsonl"
        petcmd.write_text(json.dumps(_petcmd_record()) + "\n", encoding="utf-8")
        mon._poll()  # 发现文件（backfill 跳过既有内容）
        with open(petcmd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_petcmd_record(MARKER + "-2")) + "\n")
        with open(real, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "execution/failed", "ts": 2}) + "\n")
        mon._poll()
    finally:
        mon._on_parsed_record = original
        mon.stop()

    assert [row.get("event") for row in ingested] == ["execution/failed"], (
        "真桥事件必须照常摄入（只有 dsh-petcmd-* 被排除）: %r" % (ingested,)
    )
