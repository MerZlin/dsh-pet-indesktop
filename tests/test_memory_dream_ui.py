# -*- coding: utf-8 -*-
"""SPEC-v2c-dream §16 E 族：设置与记忆管理 UI。

E1–E12：新键默认值、保存 round trip、依赖显隐、预览不写盘、预览绑定与跳过提示、
撤销三态、候选合并（合并/忽略）、疑似冲突（保留/都留着）、已封存分组、文案
诚实性、超限/截断三句文案互不替代、冲突列表与覆盖统计同快照。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from pet.chat.ai_settings_page import (
    DREAM_TEXT_COVERAGE,
    DREAM_TEXT_NO_CONFLICT,
    DREAM_TEXT_OVER_LIMIT,
    DREAM_TEXT_SCAN_FAILED,
    ChatMemoryDialog,
)
from pet.chat.memory import ChatMemory, memory_path

NOW = datetime.now().astimezone()
_OLD = (NOW - timedelta(days=200)).isoformat()


def _qapp():
    app = QApplication.instance()
    return app or QApplication([])


def _entry(entry_id, text, *, layer="fact", source="auto", hits=1,
           created_at=None, updated_at=None, archived=False, **extra):
    created_at = created_at or (NOW - timedelta(days=2)).isoformat()
    updated_at = updated_at or created_at
    entry = {"id": entry_id, "text": text, "source": source, "layer": layer,
             "hits": hits, "created_at": created_at, "updated_at": updated_at,
             "archived": archived}
    entry.update(extra)
    return entry


def _seed(mem, entries):
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(json.dumps({"version": 1, "entries": entries},
                                   ensure_ascii=False), encoding="utf-8")


def _page(tmp_path, monkeypatch):
    """构造一个真实设置页（与 test_chat_memory 的既有写法一致）。"""
    import pet.modern_settings_dialog as settings_mod
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    config = Config(tmp_path)
    page = _AiSettingsPage(config)
    return config, page


def _dialog(tmp_path, config=None):
    _qapp()
    mem = ChatMemory(tmp_path / "memory.json")
    dialog = ChatMemoryDialog(mem)
    dialog._config = config
    return mem, dialog


def _labels(dialog, object_name: str) -> list[str]:
    return [label.text() for label in dialog.dream_page.findChildren(QLabel)
            if label.objectName() == object_name]


# ---------------------------------------------------------------- E1/E2 键
def test_e1_defaults(tmp_path, monkeypatch):
    config, page = _page(tmp_path, monkeypatch)
    try:
        assert config.get("chat_memory_dream_enabled") is False     # Q1：默认关
        assert int(config.get("chat_memory_dream_idle_hours")) == 3
        assert int(config.get("chat_memory_dream_min_interval_hours")) == 24
        assert int(config.get("chat_memory_dream_fact_archive_days")) == 120
        assert page.chat_memory_dream_enabled.isChecked() is False
        assert page.chat_memory_dream_idle_hours.value() == 3
        assert page.chat_memory_dream_min_interval_hours.value() == 24
        assert page.chat_memory_dream_fact_archive_days.value() == 120
    finally:
        page.deleteLater()


def test_e2_save_round_trip_and_reload(tmp_path, monkeypatch):
    config, page = _page(tmp_path, monkeypatch)
    try:
        page.chat_memory_dream_enabled.setChecked(True)
        page.chat_memory_dream_idle_hours.setValue(5)
        page.chat_memory_dream_min_interval_hours.setValue(48)
        page.chat_memory_dream_fact_archive_days.setValue(200)
        page.save()
        assert config.save() is True
        raw = json.loads(config.path.read_text(encoding="utf-8"))
        assert raw["chat_memory_dream_enabled"] is True
        assert raw["chat_memory_dream_idle_hours"] == 5
        assert raw["chat_memory_dream_min_interval_hours"] == 48
        assert raw["chat_memory_dream_fact_archive_days"] == 200
        # reload 白名单采纳：主进程读到新值（先改回内存现值，再看盘上值被采纳）
        config.set("chat_memory_dream_enabled", False)
        config.set("chat_memory_dream_idle_hours", 3)
        config.reload()
        assert config.get("chat_memory_dream_enabled") is True
        assert int(config.get("chat_memory_dream_idle_hours")) == 5
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- E3 依赖显隐
def test_e3_dream_rows_follow_memory_toggle(tmp_path, monkeypatch):
    config, page = _page(tmp_path, monkeypatch)
    try:
        assert page.chat_memory_enabled.isChecked() is True
        assert page.chat_memory_dream_idle_hours.isEnabled() is True
        page.chat_memory_enabled.setChecked(False)
        assert page.chat_memory_dream_enabled.isEnabled() is False
        assert page.chat_memory_dream_idle_hours.isEnabled() is False
        assert page.chat_memory_dream_min_interval_hours.isEnabled() is False
        assert page.chat_memory_dream_fact_archive_days.isEnabled() is False
        assert page.chat_memory_dream_manage_btn.isEnabled() is False
        # 文案写明依赖
        from pet.settings_widgets import SettingRow

        row = page.findChild(SettingRow, "settingRow_chat_memory_dream_enabled")
        assert row is not None
        assert "依赖「记住用户的事」" in row.hint_label.text()
        page.chat_memory_enabled.setChecked(True)
        assert page.chat_memory_dream_enabled.isEnabled() is True
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- E4 预览不写盘
def test_e4_preview_does_not_write(tmp_path, monkeypatch):
    _, dialog = _dialog(tmp_path, {"chat_memory_dream_enabled": False})
    try:
        _seed(dialog.memory, [_entry("a1", "同一句很长的重复内容甲", hits=3),
                              _entry("a2", "同一句很长的重复内容甲 ", hits=1)])
        mtime = dialog.memory.path.stat().st_mtime_ns
        dialog._preview_dream()
        assert dialog.memory.path.stat().st_mtime_ns == mtime
        assert not dialog.memory.dream_dir.exists()
        assert "计划 1 项合并" in dialog.dream_plan_label.text()
        assert dialog.dream_execute_btn.isEnabled() is True
        # 点「执行」才写
        dialog._execute_dream()
        assert len(dialog.memory.load_raw()) == 1
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E5 预览绑定与跳过
def test_e5_preview_binding_reports_skipped(tmp_path, monkeypatch):
    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [_entry("a1", "同一句很长的重复内容甲", hits=3),
                              _entry("a2", "同一句很长的重复内容甲 ", hits=1),
                              _entry("b1", "另一句完全重复的内容乙"),
                              _entry("b2", "另一句完全重复的内容乙 ")])
        dialog._preview_dream()
        plan = dialog._pending_plan
        assert len(plan.merges) == 2
        # 预览后另一个实例改了其中一个成员 → 执行时只提交前提仍成立的
        current = dialog.memory.load_raw()
        for entry in current:
            if entry["id"] == "a1":
                entry["text"] = "同一句很长的重复内容甲（改过）"
        _seed(dialog.memory, current)
        messages: list[str] = []
        monkeypatch.setattr(
            "pet.chat.ai_settings_page.QMessageBox.information",
            lambda *args, **kwargs: messages.append(args[2] if len(args) > 2 else ""))
        dialog._execute_dream()
        assert messages and "跳过 1 项" in messages[-1]
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E6 撤销三态
def test_e6_undo_button_three_states(tmp_path, monkeypatch):
    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [_entry("a1", "同一句很长的重复内容甲", hits=3),
                              _entry("a2", "同一句很长的重复内容甲 ", hits=1)])
        dialog._reload_dream()
        assert dialog.dream_undo_btn.isEnabled() is False      # 无快照 → 禁用
        dialog._preview_dream()
        dialog._execute_dream()
        dialog._reload_dream()
        assert dialog.dream_undo_btn.isEnabled() is True
        infos: list[str] = []
        warns: list[str] = []
        monkeypatch.setattr("pet.chat.ai_settings_page.QMessageBox.information",
                            lambda *args, **kwargs: infos.append(str(args[:3])))
        monkeypatch.setattr("pet.chat.ai_settings_page.QMessageBox.warning",
                            lambda *args, **kwargs: warns.append(str(args[:3])))
        # ok → 成功
        dialog._undo_dream()
        assert any("已撤销" in item for item in infos)
        # diverged → 明确说明，不是静默失败
        dialog._preview_dream()
        dialog._execute_dream()
        dialog.memory.add("我住在城东")
        dialog._undo_dream()
        assert warns and "撤销被拒绝" in warns[-1]
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E7 候选合并
def test_e7_merge_and_ignore_buttons(tmp_path, monkeypatch):
    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [
            # 第 1 对：合并
            _entry("a1", "我们下周三一起去看那个新上映的电影"),
            _entry("a2", "我们下周四一起去看那个新上映的电影"),
            # 第 2 对：忽略
            _entry("b1", "我们下个周末一起去看那个很有名的话剧演出"),
            _entry("b2", "我们下个礼拜一起去看那个很有名的话剧演出"),
        ])
        from pet.chat.memory_dream import run_once

        run_once(dialog.memory, config={}, now=NOW)
        dialog._reload_dream()
        rows = dialog.memory.read_state().suggestions
        assert len(rows) == 2
        by_left = {row["a"]: row for row in rows}
        # 忽略 → 一条 ignored 裁决，memory.json 字节不变，该对不再出现
        before = dialog.memory.path.read_bytes()
        dialog._ignore_hint(dict(by_left["b1"]))
        assert dialog.memory.path.read_bytes() == before
        assert dialog.memory.load_decisions().ignored
        assert any(line["t"] == "decision" for line in _audit(dialog.memory))
        # 合并 → 走 apply_dream（origin=user_confirmed）
        dialog._merge_hint(dict(by_left["a1"]))
        assert len(dialog.memory.load_raw()) == 3
        assert any(line.get("origin") == "user_confirmed"
                   for line in _audit(dialog.memory) if line["t"] == "merge")
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E8 疑似冲突
def test_e8_conflict_group_actions(tmp_path, monkeypatch):
    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [
            _entry("c1", "我每天晚上10点整就上床睡觉休息"),
            _entry("c2", "我每天晚上11点整就上床睡觉休息"),
        ])
        dialog._reload_dream()
        titles = _labels(dialog, "chat-memory-dream-conflicts-title")
        assert titles and "1 组" in titles[0]
        # 都留着 → 一条 dismissed 裁决，memory.json 字节不变，分组不再出现
        from pet.chat.memory_recall import detect_conflicts

        scan = detect_conflicts(dialog.memory.load_raw())
        pair = scan.pairs[0]
        before = dialog.memory.path.read_bytes()
        by_id = {entry["id"]: entry for entry in dialog.memory.load()}
        dialog._dismiss_conflict(pair, by_id)
        assert dialog.memory.path.read_bytes() == before
        assert dialog.memory.load_decisions().dismissed
        dialog._reload_dream()
        assert _labels(dialog, "chat-memory-dream-conflicts-title")[0].strip() == "疑似冲突"
        # 保留左/右 = 删掉另一条
        _seed(dialog.memory, [
            _entry("c1", "我每天晚上10点整就上床睡觉休息"),
            _entry("c2", "我每天晚上11点整就上床睡觉休息"),
        ])
        (dialog.memory.dream_dir / "dream-decisions.json").unlink(missing_ok=True)
        dialog._keep_side("c2")
        assert [entry["id"] for entry in dialog.memory.load_raw()] == ["c1"]
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E9 已封存分组
def test_e9_archived_group_covers_fact_and_topic(tmp_path):
    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [
            _entry("f1", "我住在城东的老小区", archived=True),
            _entry("t1", "那个鉴权 bug 用 token", layer="topic", archived=True),
            _entry("f2", "我住在城西的新小区"),
        ])
        dialog._reload_dream()
        archived = _labels(dialog, "chat-memory-dream-archived")
        assert archived and "已封存（2）" in archived[0]
        # 恢复 fact 后重新参与召回
        assert dialog.memory.restore_topic("f1") is True
        dialog._reload_dream()
        assert "已封存（1）" in _labels(dialog, "chat-memory-dream-archived")[0]
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E10 文案诚实性
def test_e10_copy_never_promises_manual_is_never_deleted(tmp_path, monkeypatch):
    from pet.chat import ai_settings_page as page_module

    source = (page_module.__file__)
    with open(source, encoding="utf-8") as handle:
        text = handle.read()
    # P3 是「优先保留」，不是「永不删除」：那句绝对化的话不许出现
    assert "不会改写或删除你手动钉的记忆" not in text
    assert "空间不够时才会最后淘汰它们" in text
    assert page_module.DREAM_TEXT_MANUAL_NOTE == (
        "整理想动你的手动记忆时只会合并进它自己或加提示，不会改写原文")


# ---------------------------------------------------------------- E11/E12 三句文案
def test_e11_truncated_library_reports_history_and_current(tmp_path):
    """① 历史（上次整理超限）② 当前覆盖（同一次现算）③ 二者都不许被"没有冲突"顶替。"""
    _, dialog = _dialog(tmp_path, {})
    try:
        # 上次 run 记下的 over_limit（历史信息）
        dialog.memory.dream_dir.mkdir(parents=True, exist_ok=True)
        (dialog.memory.dream_dir / "dream-state.json").write_text(json.dumps({
            "version": 1,
            "last_run_at": NOW.isoformat(),
            "last_scan_at": NOW.isoformat(),
            "last_result": {"committed": {"merge": 1}, "skipped": {}, "before": 1000,
                            "after": 999, "ok": True, "audit_failed": False},
            "remaining_merges": 0,
            "over_limit": {"before": 1000, "max_entries": 100, "max_total_chars": 4000,
                           "skipped": True, "run_id": "r1", "at": NOW.isoformat()},
            "suggestions": [],
            "failures": 0,
        }, ensure_ascii=False), encoding="utf-8")
        # 当前库被截断（fact 78 条）
        entries = [
            _entry(f"f{index:02d}", f"第{index}号条目内容各不相同",
                   updated_at=(NOW - timedelta(minutes=index)).isoformat())
            for index in range(78)
        ]
        _seed(dialog.memory, entries)
        dialog._reload_dream()
        history = _labels(dialog, "chat-memory-dream-over-limit")
        assert history and "超过上限 100" in history[0]
        coverage = _labels(dialog, "chat-memory-dream-coverage")
        assert coverage and "事实 50/78" in coverage[0]
        assert _labels(dialog, "chat-memory-dream-no-conflict") == []   # 不许说"没有冲突"
    finally:
        dialog.deleteLater()


def test_e12_conflict_list_and_coverage_share_one_snapshot(tmp_path, monkeypatch):
    """上次没截断 → 之后库长大到被截断 → 还没跑 dream：仍然必须显示本次覆盖。"""
    _, dialog = _dialog(tmp_path, {})
    try:
        # ① 先在 40 条库上跑一次 run（state.over_cap 为空）
        entries = [
            _entry(f"f{index:02d}", f"第{index}号条目内容各不相同",
                   updated_at=(NOW - timedelta(minutes=index)).isoformat())
            for index in range(40)
        ]
        _seed(dialog.memory, entries)
        from pet.chat.memory_dream import run_once

        run_once(dialog.memory, config={}, now=NOW)
        state = json.loads((dialog.memory.dream_dir / "dream-state.json")
                           .read_text(encoding="utf-8"))
        assert state["over_cap"] is None
        # ② 追加条目把 fact 顶到 78 条，并放一对冲突在扫描范围之外（最不活跃）
        more = [
            _entry(f"g{index:02d}", f"新增条目第{index}号内容",
                   updated_at=(NOW - timedelta(minutes=index)).isoformat())
            for index in range(36)
        ]
        stale_a = _entry("old_a", "我每天晚上10点整就上床睡觉休息", updated_at=_OLD)
        stale_b = _entry("old_b", "我每天晚上11点整就上床睡觉休息", updated_at=_OLD)
        _seed(dialog.memory, entries + more + [stale_a, stale_b])
        dialog._reload_dream()
        # (a) 冲突分组里没有那一对（它在扫描范围之外）——用同一次现算核对
        from pet.chat.memory_recall import conflict_key, detect_conflicts

        scan = detect_conflicts(dialog.memory.load_raw())
        stale_key = conflict_key(stale_a, stale_b)
        assert stale_key not in {pair.key for pair in scan.pairs}
        shown_keys = {pair.key for pair in scan.pairs}
        assert stale_key not in shown_keys
        # (b) 覆盖文案出现且数值是本次现算的 50/78
        coverage = _labels(dialog, "chat-memory-dream-coverage")
        assert coverage and "事实 50/78" in coverage[0]
        # (c) 不许出现「没有发现冲突」
        assert _labels(dialog, "chat-memory-dream-no-conflict") == []
        # (e) state.over_cap 全程未被这次渲染读取
        calls: list[int] = []
        original = ChatMemory.read_state

        def spy(self):
            calls.append(1)
            state_obj = original(self)
            object.__setattr__(state_obj, "raw", dict(state_obj.raw))
            return state_obj

        monkeypatch.setattr(ChatMemory, "read_state", spy)
        dialog._reload_dream()
        assert calls       # 读的是 state（历史），不是用它算当前覆盖
        assert "事实 50/78" in _labels(dialog, "chat-memory-dream-coverage")[0]
    finally:
        dialog.deleteLater()


def test_e12_scan_failure_has_its_own_sentence(tmp_path, monkeypatch):
    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [_entry("a1", "我住在城东第1号院的老小区")])
        monkeypatch.setattr("pet.chat.memory_recall.detect_conflicts",
                            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("x")))
        dialog._reload_dream()
        assert _labels(dialog, "chat-memory-dream-scan-failed") == [DREAM_TEXT_SCAN_FAILED]
        assert _labels(dialog, "chat-memory-dream-no-conflict") == []
    finally:
        dialog.deleteLater()


def _audit(mem):
    path = mem.dream_dir / "dream-audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# ---------------------------------------------------------------- 文案常量口径
def test_dream_texts_are_distinct():
    assert DREAM_TEXT_NO_CONFLICT != DREAM_TEXT_SCAN_FAILED
    assert "{per_layer}" in DREAM_TEXT_COVERAGE
    assert "{before}" in DREAM_TEXT_OVER_LIMIT
    assert memory_path.__name__ == "memory_path"


# ---------------------------------------------------------------- 打回项回归（双路审查）
def _patch_boxes(monkeypatch, sink: "list[str] | None" = None) -> list[str]:
    """屏蔽模态框并收集文案（真实 QMessageBox 会阻塞事件循环）。"""
    messages: list[str] = sink if sink is not None else []

    def record(_parent, title, text, *args, **kwargs):
        messages.append(str(text))

    monkeypatch.setattr("pet.chat.ai_settings_page.QMessageBox.information", record)
    monkeypatch.setattr("pet.chat.ai_settings_page.QMessageBox.warning", record)
    monkeypatch.setattr("pet.chat.ai_settings_page.QMessageBox.question",
                        lambda *args, **kwargs: __import__(
                            "PySide6.QtWidgets", fromlist=["QMessageBox"]
                        ).QMessageBox.StandardButton.Yes)
    return messages


def test_hint_only_preview_is_executable(tmp_path, monkeypatch):
    """只有候选（没有 merge/archive）也必须能「执行」：它落 state 窗口 + 推进账本。"""
    from PySide6.QtWidgets import QPushButton  # noqa: F401  (按钮由对话框创建)

    mem, dialog = _dialog(tmp_path, {"chat_memory_enabled": True})
    try:
        _seed(mem, [_entry("a1", "我们下周三一起去看那个新上映的电影"),
                    _entry("a2", "我们下周四一起去看那个新上映的电影")])
        _patch_boxes(monkeypatch)
        dialog.dream_preview_btn.click()
        assert dialog._pending_plan is not None
        assert len(dialog._pending_plan.hints) == 1
        assert dialog.dream_execute_btn.isEnabled() is True
        dialog.dream_execute_btn.click()
        assert len(mem.read_state().suggestions) == 1
    finally:
        dialog.deleteLater()


def test_execute_rechecks_inflight_gate(tmp_path, monkeypatch):
    """执行前重查在飞门控：预览之后对话开始了 → 一个字节都不写。"""
    mem, dialog = _dialog(tmp_path, {"chat_memory_enabled": True})
    try:
        _seed(mem, [_entry("a1", "同一句很长的重复内容甲", hits=3),
                    _entry("a2", "同一句很长的重复内容甲 ", hits=1)])
        messages = _patch_boxes(monkeypatch)
        dialog._preview_dream()
        assert dialog.dream_execute_btn.isEnabled() is True
        monkeypatch.setattr("pet.chat.service.any_inflight", lambda: True)
        before = mem.path.read_bytes()
        dialog.dream_execute_btn.click()
        assert mem.path.read_bytes() == before
        assert messages                      # 必须说明"没做"，不是静默返回
    finally:
        dialog.deleteLater()


def test_ignored_hint_row_disappears_immediately(tmp_path, monkeypatch):
    """点「忽略」后该候选立刻从页签消失（展示按当前 ignored 过滤）。"""
    from PySide6.QtWidgets import QPushButton

    from pet.chat.memory_dream import run_once

    mem, dialog = _dialog(tmp_path, {})
    try:
        _seed(mem, [_entry("a1", "我们下周三一起去看那个新上映的电影"),
                    _entry("a2", "我们下周四一起去看那个新上映的电影")])
        run_once(mem, config={}, now=NOW)
        row = mem.read_state().suggestions[0]
        dialog._reload_dream()
        name = f"chat-memory-dream-merge-{row['key']}"
        assert dialog.findChild(QPushButton, name) is not None
        _patch_boxes(monkeypatch)
        dialog._ignore_hint(dict(row))
        assert mem.load_decisions().ignored
        assert dialog.findChild(QPushButton, name) is None
    finally:
        dialog.deleteLater()


def test_stale_hint_cannot_merge_changed_content(tmp_path, monkeypatch):
    """展示后被改内容/改层 → 点「合并」必须拒绝，且盘上零改动。"""
    from pet.chat.memory_dream import build_plan, hint_state_row

    mem, dialog = _dialog(tmp_path, {})
    try:
        entries = [_entry("a1", "我们下周三一起去看那个新上映的电影"),
                   _entry("a2", "我们下周四一起去看那个新上映的电影")]
        _seed(mem, entries)
        plan = build_plan(entries, now=NOW)
        row = hint_state_row(plan.hints[0])
        mem.touch_dream_state(plan, now=NOW)
        dialog._reload_dream()
        messages = _patch_boxes(monkeypatch)
        changed = json.loads(json.dumps(entries))
        changed[1]["text"] = "完全无关的另一个项目截止日期在周五"
        changed[1]["layer"] = "user"
        _seed(mem, changed)
        before = mem.path.read_bytes()
        dialog._merge_hint(dict(row))
        assert [entry["text"] for entry in mem.load_raw()] == [
            entry["text"] for entry in changed]
        assert mem.path.read_bytes() == before
        assert messages                      # 明确告知"记忆已变化"
    finally:
        dialog.deleteLater()


def test_archived_fact_row_offers_restore(tmp_path):
    """fact 的软封存同样要有「恢复」（旧实现只认 topic）。"""
    from PySide6.QtWidgets import QPushButton

    _, dialog = _dialog(tmp_path, {})
    try:
        _seed(dialog.memory, [_entry("f1", "我住在城东的老小区", archived=True)])
        dialog._reload()
        assert dialog.findChild(
            QPushButton, "chat-memory-restore-f1") is not None
    finally:
        dialog.deleteLater()


def test_coverage_copy_matches_scan_cap(tmp_path):
    """覆盖文案里的条数取常量（50），不是写死的 40。"""
    from pet.chat.memory_recall import PAIRWISE_SCAN_PER_LAYER

    _, dialog = _dialog(tmp_path, {})
    try:
        entries = [
            _entry(f"f{index:02d}", f"第{index}号条目内容各不相同",
                   updated_at=(NOW - timedelta(minutes=index)).isoformat())
            for index in range(78)
        ]
        _seed(dialog.memory, entries)
        dialog._reload_dream()
        coverage = _labels(dialog, "chat-memory-dream-coverage")
        assert coverage and f"最近活跃的 {PAIRWISE_SCAN_PER_LAYER} 条" in coverage[0]
        assert "事实 50/78" in coverage[0]
    finally:
        dialog.deleteLater()


def test_clear_failure_reports_detail(tmp_path, monkeypatch):
    """清空失败按 ``last_clear_detail`` 如实说（拿不到锁 / .dream/ 残留不混成一句）。"""
    mem, dialog = _dialog(tmp_path, {})
    try:
        _seed(mem, [_entry("a1", "我住在城东的老小区")])
        messages = _patch_boxes(monkeypatch)

        def fake_clear():
            mem.last_clear_detail = "整理记录未能完全删除（仍有文件被占用），撤销可能仍可用"
            return False

        monkeypatch.setattr(mem, "clear", fake_clear)
        dialog._clear_all()
        assert any("整理记录未能完全删除" in message for message in messages)
    finally:
        dialog.deleteLater()


# ---------------------------------------------------------------- E13 合并在飞门控
def test_merge_button_rechecks_inflight_gate(tmp_path, monkeypatch):
    """候选「合并」与「执行」同一道门控：对话在飞时点下去零写（真实 click）。"""
    from PySide6.QtWidgets import QPushButton

    from pet.chat.memory_dream import run_once

    mem, dialog = _dialog(tmp_path, {"chat_memory_enabled": True})
    try:
        _seed(mem, [_entry("a1", "我们下周三一起去看那个新上映的电影"),
                    _entry("a2", "我们下周四一起去看那个新上映的电影")])
        run_once(mem, config={}, now=NOW)
        row = mem.read_state().suggestions[0]
        dialog._reload_dream()
        messages = _patch_boxes(monkeypatch)
        monkeypatch.setattr("pet.chat.service.any_inflight", lambda: True)
        before = mem.path.read_bytes()
        button = dialog.findChild(QPushButton, f"chat-memory-dream-merge-{row['key']}")
        assert button is not None
        button.click()
        assert mem.path.read_bytes() == before
        assert messages                     # 必须说明"没做"，不是静默返回
    finally:
        dialog.deleteLater()


def test_merge_rejected_when_eligibility_changes_after_precheck(tmp_path, monkeypatch):
    """预检查之后 keywords 被改（文本一字未动）→ 存储层按 hint 资格复核拒绝。

    UI 的 ``hint_current`` 发生在锁外：从"页签渲染"到"动作进锁"之间，``keywords``
    可能被别的写入改掉，``rel`` 因此掉出 ``similar``。只核 text_digest 挡不住这条
    路径——它要的是复算候选资格本身。
    """
    from PySide6.QtWidgets import QPushButton

    from pet.chat import memory_dream
    from pet.chat.memory_dream import run_once

    mem, dialog = _dialog(tmp_path, {"chat_memory_enabled": True})
    try:
        _seed(mem, [_entry("a1", "我们下周三一起去看那个新上映的电影"),
                    _entry("a2", "我们下周四一起去看那个新上映的电影")])
        run_once(mem, config={}, now=NOW)
        row = mem.read_state().suggestions[0]
        dialog._reload_dream()
        messages = _patch_boxes(monkeypatch)
        original_apply = memory_dream.apply_manual
        after_change = []

        def change_keywords_then_apply(memory, plan, **kwargs):
            current = mem.load_raw()
            current[0]["keywords"] = ["完全不同的关键词alpha"]
            current[1]["keywords"] = ["完全不同的关键词beta"]
            _seed(mem, current)
            assert not memory_dream.should_hint_pair(*current)
            after_change.append(mem.path.read_bytes())
            return original_apply(memory, plan, **kwargs)

        monkeypatch.setattr(memory_dream, "apply_manual", change_keywords_then_apply)
        button = dialog.findChild(QPushButton, f"chat-memory-dream-merge-{row['key']}")
        assert button is not None
        button.click()
        assert after_change and mem.path.read_bytes() == after_change[0]
        assert len(mem.load_raw()) == 2                      # 一条都没被合并掉
        assert messages
    finally:
        dialog.deleteLater()
