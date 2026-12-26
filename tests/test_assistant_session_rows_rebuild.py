# -*- coding: utf-8 -*-
"""会话列表重建（`_rebuild_session_rows`）的清空方式守卫 + 行为回归。

背景（证据见 `.scratch/45-release/fragments/fix-session-clear-crash.md`）：
`QListWidget.clear()` 在 Qt 6.11 里是 `QListModel::clear()` =
`beginResetModel()` + 逐个 `delete` item + `endResetModel()`；item 都是 Python
侧创建的包装对象时，这条「模型复位括号里由 C++ 批量删除包装 item」的路径在本仓
测试套件里留下过 4 次同一线的原生崩溃实录（`panel.py` `_rebuild_session_rows`
的 `session_list.clear()`，三条互不相同的入口，退出码 139）。带插桩抓到的现场
证明：崩溃不是重入（深度恒 1）、不是死包装（list/delegate/model/selectionModel
/item 全部有效）、主线程——崩点在 Qt/shiboken 原生层内部。

产品侧把整表清空改成逐行 `takeItem`：每行取出即把所有权交回 Python，C++ item 由
包装析构在 Python 侧同步回收（前向路径，实测 6 万次 takeItem 循环无泄漏），不再
有任何「reset 括号里删包装 item」的操作。

本文件钉三件事：

1. **形态守卫**（旧代码上红）：`_rebuild_session_rows` 不再对 `session_list`
   调 `clear()`，清空走 `takeItem`。这是对「崩溃操作已移除」的机器可判证据，
   不是对概率的赌。
2. **所有权判据**（旧代码上红）：重建之后，旧行的包装在旧代码上是**死**的
   （C++ 在 reset 括号里删了它们），在新代码上是**活**的（takeItem 把所有权
   交回 Python，持有包装 = 持有对象）。这条确定性地区分两条删除路径。
3. **行为回归**（新旧都绿）：行集、选中、分组头、在跑标记、空表重建逐项等价。
"""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shiboken6  # noqa: E402

from pet.assistant import chrome as chrome_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _seed_sessions,
)

app = QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 形态守卫


def _rebuild_method_source() -> str:
    return textwrap.dedent(
        inspect.getsource(asst_panel.AssistantPanel._rebuild_session_rows))


def test_rebuild_does_not_call_qlistwidget_clear():
    """崩了 4 次的那次调用（`session_list.clear()`）必须不在重建路径上。"""
    tree = ast.parse(_rebuild_method_source())
    clear_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "clear"
    ]
    assert clear_calls == [], (
        "_rebuild_session_rows 仍在调 .clear()：那是 QListModel::clear() 的"
        "「beginResetModel + C++ 侧批量 delete 包装 item」路径，"
        "本仓已留有 4 次同一线原生崩溃实录（退出码 139），不许回来")


def test_rebuild_detaches_rows_through_take_item():
    """清空必须走逐行 takeItem（所有权交回 Python 的前向回收路径）。"""
    tree = ast.parse(_rebuild_method_source())
    take_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "takeItem"
    ]
    assert take_calls, "_rebuild_session_rows 必须经 takeItem 逐行摘行清空列表"


# ------------------------------------------------------------------ 所有权判据


def test_rows_taken_out_by_rebuild_stay_owned_by_their_wrappers(tmp_path):
    """旧行包装在重建后的生死 = 谁在删 C++ item 的直接证据。

    旧路径（clear()）：C++ 在模型复位括号里删除 item → 任何旧包装失效。
    新路径（takeItem）：所有权随取随行交回 Python → 只要还有包装被持有，
    C++ 对象就必须活着（前向所有权，绝不悬垂）。
    """
    panel, service, cfg = _panel(tmp_path)
    try:
        _seed_sessions(cfg, [("", "第一轮的事"), ("", "第二轮的事")])
        panel.show()
        panel.refresh_sessions()
        _pump_deferred()
        old_wrappers = [
            panel.session_list.item(r) for r in range(panel.session_list.count())
            if panel.session_list.item(r).data(Qt.ItemDataRole.UserRole)]
        assert len(old_wrappers) == 2

        panel.refresh_sessions()
        _pump_deferred()

        alive = [shiboken6.isValid(w) for w in old_wrappers]
        assert all(alive), (
            f"重建把旧行的 C++ item 删了（{alive}）：takeItem 摘下后所有权在 Python，"
            "持有包装就不许出现悬垂——失效意味着删除仍发生在 C++ 侧")
        # 行文本仍然读得到（对象是真的活着，不是半死）
        assert {w.text() for w in old_wrappers} == {"第一轮的事", "第二轮的事"}
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 行为回归


def _rows(panel) -> list[tuple[str, str]]:
    """(标题, session_id) 按行序；组头行的 id 为空串。"""
    out = []
    for row in range(panel.session_list.count()):
        item = panel.session_list.item(row)
        out.append((item.text(), str(item.data(Qt.ItemDataRole.UserRole) or "")))
    return out


def test_rebuild_leaves_no_stale_rows_and_preserves_selection(tmp_path):
    """反复 rebuild：行集与磁盘一致、当前行仍是当前会话、没有残留行。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [
            ("", "第一轮的事"),
            ("", "第二轮的事"),
            ("自定义标题", "第三轮的事"),
        ])
        panel.show()
        panel.refresh_sessions()
        _pump_deferred()
        session_rows = [
            panel.session_list.item(r) for r in range(panel.session_list.count())
            if panel.session_list.item(r).data(Qt.ItemDataRole.UserRole)]
        assert len(session_rows) == 3

        panel.select_session(ids[1])
        _pump_deferred()
        for _ in range(5):
            panel.refresh_sessions()
        _pump_deferred()

        rows = _rows(panel)
        listed_ids = [sid for _title, sid in rows if sid]
        assert sorted(listed_ids) == sorted(ids), (
            f"重建后的行必须与会话一一对应：{listed_ids} vs {ids}")
        current_id = str(
            panel.session_list.currentItem().data(Qt.ItemDataRole.UserRole) or "")
        assert current_id == ids[1], "重建不许弄丢当前选中行"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_repeated_select_session_round_trip_keeps_list_consistent(tmp_path):
    """崩溃链的形态：两条会话来回 select_session，每次重建后行集仍然一致。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        ids = _seed_sessions(cfg, [("", "归档一"), ("", "归档二")])
        panel.show()
        panel.refresh_sessions()
        _pump_deferred()
        for _ in range(6):
            panel.select_session(ids[0])
            panel.select_session(ids[1])
        _pump_deferred()
        listed_ids = sorted(sid for _title, sid in _rows(panel) if sid)
        assert listed_ids == sorted(ids)
        current_id = str(
            panel.session_list.currentItem().data(Qt.ItemDataRole.UserRole) or "")
        assert current_id == ids[1]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_group_headers_and_busy_flag_survive_the_new_clear_path(tmp_path):
    """分组头 + 在跑标记：清空路径换了之后这两类行的画料一个都不许丢。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        recent_id, old_id = _seed_sessions(cfg, [("", "今天的事"), ("", "上个月的事")])
        # 把第二条的时间直接改在磁盘上（`store.save` 会把 updated_at 重置成现在），
        # 让它落到「更早」组，列表才有组头行。
        import json

        path = asst_session.session_path(cfg, old_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["updated_at"] = "2020-01-01T00:00:00+00:00"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        panel.show()
        panel.refresh_sessions()
        _pump_deferred()
        groups = [
            str(panel.session_list.item(r).data(chrome_mod.GROUP_ROLE) or "")
            for r in range(panel.session_list.count())
        ]
        assert "今天" in groups and "更早" in groups, f"两个组都要有组头行：{groups}"

        # 在跑标记认的是「当前会话」：先切到 seeded 会话，再假装它在跑
        panel.select_session(recent_id)
        _pump_deferred()
        panel._busy = True
        panel.refresh_sessions()
        _pump_deferred()
        busy_rows = [
            r for r in range(panel.session_list.count())
            if panel.session_list.item(r).data(chrome_mod.BUSY_ROLE)
        ]
        group_rows = [
            r for r in range(panel.session_list.count())
            if panel.session_list.item(r).data(chrome_mod.GROUP_ROLE)
        ]
        assert busy_rows, "在跑的那一行要带 BUSY_ROLE"
        for row in group_rows:
            assert row not in busy_rows, "组头行不许带在跑标记"

        panel._busy = False
        panel.refresh_sessions()
        _pump_deferred()
        assert not any(
            panel.session_list.item(r).data(chrome_mod.BUSY_ROLE)
            for r in range(panel.session_list.count()))
        listed_ids = [sid for _t, sid in _rows(panel) if sid]
        assert recent_id in listed_ids and old_id in listed_ids
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_empty_list_rebuild_is_a_no_op(tmp_path):
    """空列表重建：takeItem 循环零次，列表仍然为空、不报错。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.show()
        panel.refresh_sessions()
        panel.refresh_sessions()
        _pump_deferred()
        assert panel.session_list.count() == 0
    finally:
        panel.deleteLater()
        _pump_deferred()
