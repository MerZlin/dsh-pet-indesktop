# -*- coding: utf-8 -*-
"""v3 UI 面的最小用例：任务面板与创建确认卡（§3.4 / §2.7.3）。

UI 细节的完整评审归 `.agents/skills/qt-ui-review`；这里钉住四处**会犯大错**的行为：

1. 面板行数/文案来自 `snapshot()`（同一份真值，不缓存）；
2. 确认卡默认焦点在"取消"一侧，`Enter`/`Space` 永不构成允许；
3. 卡的正文是纯文本且包含计划/分级/无人策略（防伪造的可见面）；
4. 没有确认面时 `QtScheduleConfirm.confirm()` 返回 `no_surface`（fail-closed）。
"""

from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from pet.scheduler import create_confirm, engine, model, timeline
from pet.scheduler import panel as panel_module
from pet.scheduler.panel import SchedulerPanel
from tests.scheduler_harness import Harness, MutableClock, notify_action
from datetime import datetime, timezone

BASE = datetime(2026, 10, 23, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _harness_cleanup():
    """每个用例收尾都停表 + join worker：不留跨用例的定时器/线程（实机踩过 access violation）。"""
    yield
    from tests.scheduler_harness import stop_all

    stop_all()


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_panel_lists_tasks_and_actions_work(qt_app, tmp_path):
    harness = Harness(tmp_path)
    task = harness.add_task(
        title="每天站会", kind="every", schedule={"period_s": 300}, action=notify_action()
    )
    panel = SchedulerPanel(harness.service)
    assert panel.table.rowCount() == 1
    assert "每天站会" in panel.table.item(0, 0).text()
    assert "每 5 分钟一次" in panel.table.item(0, 1).text()
    assert panel.table.item(0, 2).text() != "不再触发"

    panel.table.selectRow(0)
    assert panel.selected_task_id() == task["task_id"]
    panel._on_toggle_pause()  # noqa: SLF001 - 面板按钮的处理器
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_PAUSED
    assert "暂停" in panel.table.item(0, 4).text()

    panel._on_history()  # noqa: SLF001
    assert isinstance(panel.history_view, QPlainTextEdit)

    panel._on_pause_all()  # noqa: SLF001
    panel._on_cancel()  # noqa: SLF001
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_CANCELLED
    assert panel.table.rowCount() == 0, "取消后的任务不再出现在列表里"
    panel.close()


def test_panel_shows_empty_state_and_honesty_text(qt_app, tmp_path):
    harness = Harness(tmp_path)
    panel = SchedulerPanel(harness.service)
    assert panel.table.rowCount() == 0
    assert "还没有定时任务" in panel.status.text()
    assert "应用不在运行时不会触发" in panel.findChild(type(panel.status), "schedulerHonesty").text()
    panel.close()


def test_confirm_dialog_defaults_to_cancel_and_ignores_enter(qt_app, tmp_path):
    card = {
        "title": "开会",
        "human_schedule": "一次性：周五 12:10",
        "next": ["周五 2026-10-23 12:10"],
        "timezone": "Asia/Shanghai",
        "action": "提醒：该开会了",
        "params": {},
        "condition": "无条件",
        "tier": "纯提醒，没有人时也会记账，等你回来汇报",
        "absent_policy": "你不在时：暂存到回来再汇报",
        "egress": False,
        "timeout_s": 40,
    }
    dialog = create_confirm.ScheduleConfirmDialog(card)
    decided: list[str] = []
    dialog.bind(decided.append)
    dialog.show()
    body = dialog.body.toPlainText()
    for expected in ("开会", "一次性", "12:10", "纯提醒", "暂存"):
        assert expected in body
    assert dialog.body.isReadOnly()

    QTest.keyClick(dialog, Qt.Key.Key_Return)
    QTest.keyClick(dialog, Qt.Key.Key_Space)
    assert decided == [], "Enter/Space 永不构成允许"

    dialog.deny_button.click()
    assert decided == [create_confirm.DECISION_DENY]
    dialog.close()


def test_confirm_returns_no_surface_without_a_dialog_backend(qt_app, tmp_path, monkeypatch):
    confirmer = create_confirm.QtScheduleConfirm()
    monkeypatch.setattr(confirmer, "_ensure_bridge", lambda: None)
    assert confirmer.confirm({"title": "x"}) == create_confirm.DECISION_NO_SURFACE


def test_confirm_round_trip_from_a_worker_thread(qt_app, tmp_path, monkeypatch):
    """`confirm()` 在 worker 线程等（工具 handler 就在那儿），GUI 线程建窗并回答案。

    **归属**：卡按**构造登记**认领（下面那个 `_Tracked` 子类），不看
    `QApplication.topLevelWidgets()` 的类型过滤——关掉的卡在 `deleteLater` 派发之前
    仍留在顶层窗口里（同文件 `test_confirm_surface_parent.py:68` 的注释），只按类型找
    就会抓到上一个用例遗留的那一张，点它的 `deny_button` 只结算那张旧卡，本用例的
    卡没人回答 → 超时 → `no_surface`（实测：污染下 1 failed，红在 :151 而不是这里）。
    """
    created: list = []
    real_dialog = create_confirm.ScheduleConfirmDialog

    class _Tracked(real_dialog):
        """构造即登记——这就是"这一张"的唯一标识。"""

        def __init__(self, card, *, parent=None):
            super().__init__(card, parent=parent)
            created.append(self)

    monkeypatch.setattr(create_confirm, "ScheduleConfirmDialog", _Tracked)
    confirmer = create_confirm.QtScheduleConfirm()
    card = {
        "title": "开会",
        "human_schedule": "一次性：周五 12:10",
        "next": [],
        "action": "提醒",
        "tier": "纯提醒",
        "absent_policy": "暂存",
        "timeout_s": 40,
    }
    result: dict = {}

    def _worker():
        result["decision"] = confirmer.confirm(card)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not created:
        QTest.qWait(20)
    assert created, "确认卡没建出来"
    assert len(created) == 1, f"前置条件：本次只该建一张卡，实际 {len(created)} 张"
    this_card = created[0]
    assert this_card.isVisible(), "前置条件：本次这张卡得真在屏幕上"
    this_card.deny_button.click()
    thread.join(5.0)
    assert result.get("decision") == create_confirm.DECISION_DENY


# ---------------------------------------------------------------- 总开关（P1：保存失败）
#
# 缺陷现场：`save()` 失败（返回 False / 抛异常）时面板照样 `on_enabled_changed(checked)`
# ——界面显示已开启、内核被启动，盘上还是关的。重启后一条任务也不跑，而用户记得
# 自己开过。这条路径没有"下次再存"的机会（面板关掉草稿就没了）。

class _ConfigDouble:
    """总开关落盘的替身：`save()` 的返回值 / 抛异常可注入。"""

    def __init__(self, config_dir, *, save_result=True, raise_on_save=False) -> None:
        self.dir = config_dir
        self.instance_id = ""
        self.path = str(config_dir / "config.json")
        self._data = {"scheduler_enabled": False}
        self.save_result = save_result
        self.raise_on_save = raise_on_save
        self.saves = 0

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value

    def save(self):
        self.saves += 1
        if self.raise_on_save:
            raise OSError("disk full")
        return self.save_result


def _capture_warnings(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(
        panel_module, "QMessageBox",
        type("_Box", (), {"warning": staticmethod(lambda *args, **kwargs: seen.append(args))}),
    )
    return seen


def test_a_failed_save_reverts_the_toggle_and_never_starts_the_kernel(qt_app, tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    config = _ConfigDouble(tmp_path, save_result=False)
    warnings = _capture_warnings(monkeypatch)
    panel = SchedulerPanel(harness.service, config=config)

    panel.enable_box.setChecked(True)  # 用户点开

    assert panel.enable_box.isChecked() is False, "保存失败必须回退界面"
    assert config.get("scheduler_enabled") is False, "内存值也要回退（否则下次保存会偷偷带上）"
    assert harness.service.started is False, "内核不许进到「界面开、盘上关」的状态"
    assert warnings, "必须给可见提示"
    assert "保存失败" in warnings[0][1]
    assert config.path in warnings[0][2]
    panel.close()


def test_a_save_that_raises_is_treated_the_same_way(qt_app, tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    config = _ConfigDouble(tmp_path, raise_on_save=True)
    warnings = _capture_warnings(monkeypatch)
    panel = SchedulerPanel(harness.service, config=config)

    panel.enable_box.setChecked(True)

    assert panel.enable_box.isChecked() is False
    assert config.get("scheduler_enabled") is False
    assert harness.service.started is False
    assert warnings
    panel.close()


def test_the_save_failure_warning_is_plain_text(qt_app, tmp_path, monkeypatch):
    """`QMessageBox` 不渲染 Markdown：正文里出现 `**磁盘上**` 用户就看到一串星号。"""
    harness = Harness(tmp_path)
    config = _ConfigDouble(tmp_path, save_result=False)
    warnings = _capture_warnings(monkeypatch)
    panel = SchedulerPanel(harness.service, config=config)

    panel.enable_box.setChecked(True)

    assert warnings, "保存失败必须给可见提示"
    body = warnings[0][2]
    assert "磁盘上" in body
    assert "**" not in body, f"模态框正文里有 Markdown 星号（会被原样显示）：{body!r}"
    panel.close()


def test_a_successful_save_keeps_the_toggle_and_starts_the_kernel(qt_app, tmp_path, monkeypatch):
    """方向验证：保存成功时界面/内存/内核三者一致，且不问用户任何问题。"""
    harness = Harness(tmp_path)
    config = _ConfigDouble(tmp_path)
    warnings = _capture_warnings(monkeypatch)
    panel = SchedulerPanel(harness.service, config=config)

    panel.enable_box.setChecked(True)

    assert panel.enable_box.isChecked() is True
    assert config.get("scheduler_enabled") is True
    assert config.saves == 1
    assert harness.service.started is True
    assert warnings == []
    panel.close()
