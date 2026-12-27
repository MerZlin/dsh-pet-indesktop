# -*- coding: utf-8 -*-
"""v3 UI 面的最小用例：任务面板与创建确认卡（§3.4 / §2.7.3）。

UI 细节的完整评审归 `.agents/skills/qt-ui-review`；这里钉住五处**会犯大错**的行为：

1. 面板行数/文案来自 `snapshot()`（同一份真值，不缓存）；
2. 确认卡默认焦点在"取消"一侧，`Enter`/`Space` 永不构成允许；
3. 卡的正文是纯文本且包含计划/分级/无人策略（防伪造的可见面）；
4. 没有确认面时 `QtScheduleConfirm.confirm()` 返回 `no_surface`（fail-closed）；
5. 面板能**新增**，且新增走既有 `create_task`（45 完整性审计 R1：文案许了"增"，面板
   原来只有管理）。

4 与 5 之间那条界线是刻意的：面板不是第二条创建路径，它只是把"时刻 + 一句话"送进
`SchedulerService.create_task`（同一套校验、凭据闸、确认卡、落盘、审计、重排）。
"""

from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPlainTextEdit

from pet.assistant.settings_copy import EXEC_SCHEDULER_DESC
from pet.catalog import DEFAULT_CHARACTER
from pet.scheduler import create_confirm, engine, model, timeline
from pet.scheduler import new_task
from pet.scheduler import panel as panel_module
from pet.scheduler.new_task import NewTaskDialog
from pet.scheduler.panel import SchedulerPanel
from tests.scheduler_harness import FakeConfirmer, Harness, MutableClock, notify_action
from datetime import datetime, timedelta, timezone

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


def _new_task_hint(panel) -> QLabel:
    """「先打开总开关」那句话的标签（唯一的措辞点，见 `panel.NEW_TASK_DISABLED_HINT`）。"""
    hint = panel.findChild(QLabel, "schedulerNewTaskHint")
    assert hint is not None, "面板上找不到关闭态的原因提示"
    return hint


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
    harness = Harness(tmp_path, enabled=False)
    config = _ConfigDouble(tmp_path, service=harness)
    panel = SchedulerPanel(harness.service, config=config)
    hint = _new_task_hint(panel)
    assert panel.table.rowCount() == 0
    assert panel.new_button.isEnabled() is False
    assert not hint.isHidden(), "关闭态要写明为什么「新建」按不动"
    assert "先打开总开关" in hint.text()
    assert panel.enable_box.isChecked() is False
    panel.enable_box.setChecked(True)
    assert config.get("scheduler_enabled") is True
    assert panel.new_button.isEnabled() is True
    assert hint.isHidden(), "打开总开关后那句原因不该还挂着"
    # 空态不许把用户指到面板外面去（审计 R1 的原话就是"空态还说要到面板外创建"）。
    assert "新建" in panel.status.text(), "空态没说要按哪一下"
    assert "面板外" not in panel.status.text()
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
    """总开关落盘的替身：`save()` 的返回值 / 抛异常可注入。

    `service` 传进来时，`scheduler_enabled` 的每次写入都会同步到服务的开关 provider
    （`Harness.set_enabled`）——生产里 `runtime.build_service` 的 provider 读的就是**这一份**
    配置，替身不照着做就会造出"配置说关、服务说开"的假现场，面板与创建面各说各话。
    """

    def __init__(self, config_dir, *, save_result=True, raise_on_save=False,
                 enabled=False, service=None) -> None:
        self.dir = config_dir
        self.instance_id = ""
        self.path = str(config_dir / "config.json")
        self._data = {"scheduler_enabled": bool(enabled)}
        self.save_result = save_result
        self.raise_on_save = raise_on_save
        self.service = service
        self.saves = 0

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value
        if key == "scheduler_enabled" and self.service is not None:
            self.service.set_enabled(bool(value))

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
    harness = Harness(tmp_path, enabled=False)
    config = _ConfigDouble(tmp_path, save_result=False, service=harness)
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
    harness = Harness(tmp_path, enabled=False)
    config = _ConfigDouble(tmp_path, raise_on_save=True, service=harness)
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
    harness = Harness(tmp_path, enabled=False)
    config = _ConfigDouble(tmp_path, save_result=False, service=harness)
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
    harness = Harness(tmp_path, enabled=False)
    config = _ConfigDouble(tmp_path, service=harness)
    warnings = _capture_warnings(monkeypatch)
    panel = SchedulerPanel(harness.service, config=config)

    panel.enable_box.setChecked(True)

    assert panel.enable_box.isChecked() is True
    assert config.get("scheduler_enabled") is True
    assert config.saves == 1
    assert harness.service.started is True
    assert warnings == []
    panel.close()


# ---------------------------------------------------------------- 新建（45 审计 R1）
#
# 现场：设置页那行只读事实（`settings_copy.EXEC_SCHEDULER_DESC`）写「开关、增删与暂停都在
# 『定时任务』面板里」，而面板只有启停 / 暂停 / 取消 / 历史——"增"许给了一个不存在的那一下，
# 空态还把用户指到面板外去。这一节把两半钉在一起：文案提到的四件事在面板上都得能按，且按
# 下去建出来的东西必须落在**既有**调度器里（同一份 `scheduler-tasks*.json`、同一个 timer、
# 同一张确认卡），不是第二条创建路径。


def _pump_until(predicate, timeout_s: float = 5.0) -> bool:
    """泵事件直到条件成立（worker 线程的结果靠 queued signal 回到 GUI 线程）。"""
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        QTest.qWait(20)
        if predicate():
            return True
    return bool(predicate())


def test_a_new_task_draft_is_a_task_the_scheduler_accepts():
    """「时刻 + 一句话」拼出来的 draft 必须一次就过 `model.build_task`。"""
    moment = BASE + timedelta(minutes=10)
    draft = new_task.new_task_draft("  收衣服  ", moment)
    assert draft["kind"] == timeline.KIND_AT
    assert draft["schedule"]["at_utc"] == "2026-10-23T12:10:00Z"
    assert draft["action"] == {"class": "notify", "text": "收衣服"}, "首尾空白要清掉"
    assert draft.get("character") == DEFAULT_CHARACTER, "归属不能空（build_task 按 schema_invalid 拒）"

    task, code = model.build_task(draft, now=BASE)
    assert code == "", f"面板拼的 draft 没通过调度器的校验：{code}"
    assert task["action"]["class"] == "notify"
    assert task["state"] == model.STATE_ENABLED


def test_the_settings_copy_claim_is_backed_by_the_panel(qt_app, tmp_path, monkeypatch):
    """文案说「开关、增删与暂停都在面板里」——四样在面板上都得真能按。"""
    assert "开关、增删与暂停" in EXEC_SCHEDULER_DESC, "文案改过就重核这一段"
    harness = Harness(tmp_path)
    panel = SchedulerPanel(harness.service)
    assert panel.enable_box is not None and panel.pause_button is not None
    assert panel.cancel_button is not None, "「删」= 取消任务"
    assert panel.new_button.isEnabled(), "「增」在面板上按不了"

    draft = new_task.new_task_draft("喝水", harness.clock() + timedelta(seconds=600))
    monkeypatch.setattr(
        NewTaskDialog, "exec", lambda self: QDialog.DialogCode.Accepted
    )
    monkeypatch.setattr(NewTaskDialog, "draft", lambda self: draft)
    panel.new_button.click()
    assert _pump_until(lambda: panel.table.rowCount() == 1), "面板的「新建」没有建出任务"
    panel.close()


def test_the_panel_creates_through_the_existing_scheduler(qt_app, tmp_path):
    """建出来的任务必须同时落进既有存储、既有运行态，且过了既有的创建闸。"""
    harness = Harness(tmp_path)
    panel = SchedulerPanel(harness.service)
    moment = harness.clock() + timedelta(seconds=600)

    panel._submit_new_task(new_task.new_task_draft("喝水", moment))  # noqa: SLF001

    assert _pump_until(lambda: panel.table.rowCount() == 1), "面板没有建成任务"
    assert harness.confirmer.cards, "创建必须过确认卡：不许有绕过 create_task 的第二条路"
    task = harness.service.tasks()[0]
    assert task["title"] == "喝水"
    assert task["state"] == model.STATE_ENABLED, "建完就该是启用中（暂停才要另点）"
    # 既有存储：同一份 scheduler-tasks*.json（重读一次，不信内存）
    reloaded = harness.store.load_tasks()
    assert reloaded.status == "ok"
    assert [item["task_id"] for item in reloaded.value] == [task["task_id"]]
    assert panel.table.item(0, 0).text() == "喝水"
    # 既有运行态：timer 真的排上了（worker 线程里的 rearm 排不上表，得 GUI 线程补）
    assert harness.service.timer.isActive(), "任务建成了但表没排上（到点不会响）"
    assert "已创建" in panel.status.text()
    assert panel.new_button.isEnabled(), "建完要能再建一条"
    panel.close()


def test_a_refusal_says_why_and_adds_no_row(qt_app, tmp_path):
    """用户在确认卡上取消 → 一句实话 + 一条都不落盘。"""
    harness = Harness(tmp_path, confirmer=FakeConfirmer("deny"))
    panel = SchedulerPanel(harness.service)

    panel._submit_new_task(  # noqa: SLF001
        new_task.new_task_draft("喝水", harness.clock() + timedelta(seconds=600))
    )

    assert _pump_until(lambda: "取消" in panel.status.text()), panel.status.text()
    assert panel.table.rowCount() == 0
    assert harness.service.tasks() == [], "被拒的创建不许留下半条任务"
    assert harness.store.load_tasks().status == "missing", "零落盘：连空文件都不该建"
    panel.close()


def test_a_time_in_the_past_is_refused_with_the_actionable_lead_time(qt_app, tmp_path):
    """时刻太近 → 拒绝码翻成一句能照做的话（不是"没能创建（time_in_past）"）。"""
    harness = Harness(tmp_path)
    panel = SchedulerPanel(harness.service)

    panel._submit_new_task(new_task.new_task_draft("喝水", harness.clock()))  # noqa: SLF001

    assert _pump_until(lambda: "秒" in panel.status.text()), panel.status.text()
    assert f"{model.MIN_LEAD_S} 秒" in panel.status.text()
    assert harness.service.tasks() == []
    panel.close()


def test_new_task_is_disabled_when_the_task_file_is_unreadable(qt_app, tmp_path, monkeypatch):
    """只读降级态不许新建：`save_tasks` 写的是内存里的空表，一条新建会盖掉旧定义。"""
    harness = Harness(tmp_path)
    harness.store.tasks_path.write_text("{ 这不是 JSON", encoding="utf-8")
    harness.service.reload()
    assert harness.service.degraded is True, "前置条件：这份定义文件应当判成不可读"

    panel = SchedulerPanel(harness.service)
    assert panel.new_button.isEnabled() is False
    assert "只读降级" in panel.status.text()
    assert _new_task_hint(panel).isHidden(), "降级态的原因在底部状态里，不能拿开关的话顶替"

    class _MustNotOpen:
        """降级态连输入框都不该打开（打开就等于许诺能建）。"""

        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("只读降级态打开了新建输入框")

    monkeypatch.setattr(panel_module, "NewTaskDialog", _MustNotOpen)
    panel._on_new_task()  # noqa: SLF001 - 绕过按钮直接调，也不能建
    assert harness.service.tasks() == []
    panel.close()


# ---------------------------------------------------------------- 总开关关着（C-S3）
#
# 缺陷现场：总开关默认关，「新建」照旧可点；用户填完时刻和内容、点「创建」，才在
# `SchedulerService.create_task` 的第一道闸拿到 `denied_scheduler_disabled`。两件事要
# 同时成立才算修好：①关着时那一下**按不出来**（按钮禁用，且提示就在按钮旁边说明原因）；
# ②开关拨回来，既有新建流程原样恢复；往返切换不留"按钮亮着但创建会拒"的陈旧状态。


class _GatedConfirmer:
    """确认卡替身：`confirm()` 一直等到用例放行（复现"创建在飞时用户去拨总开关"）。"""

    def __init__(self, decision: str = "deny") -> None:
        self.decision = decision
        self.cards: list[dict] = []
        self.gate = threading.Event()

    def confirm(self, card: dict) -> str:
        self.cards.append(dict(card))
        self.gate.wait(5.0)
        return self.decision


def _refuse_to_open(monkeypatch) -> None:
    """关闭态下打开输入框就是缺陷本身：替身直接把"打开"变成一次失败。"""

    class _MustNotOpen:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("总开关关着却打开了新建输入框")

    monkeypatch.setattr(panel_module, "NewTaskDialog", _MustNotOpen)


def test_new_task_cannot_be_triggered_while_the_switch_is_off(qt_app, tmp_path, monkeypatch):
    """关着总开关：「新建」按不出来，一次创建都不许发生；已有任务照常看/启停。"""
    harness = Harness(tmp_path, enabled=False)
    task = harness.add_task(
        title="每天站会", kind="every", schedule={"period_s": 300}, action=notify_action()
    )
    config = _ConfigDouble(tmp_path, service=harness)
    panel = SchedulerPanel(harness.service, config=config)
    hint = _new_task_hint(panel)

    assert panel.new_button.isEnabled() is False, "关闭态「新建」还能按"
    assert not hint.isHidden() and "先打开总开关" in hint.text()
    _refuse_to_open(monkeypatch)
    panel.new_button.click()
    panel._on_new_task()  # noqa: SLF001 - 绕过按钮直接调也不许打开（fail-closed）
    assert harness.confirmer.cards == [], "关着总开关还走到了确认卡"
    assert harness.service.tasks() == [task], "关着总开关居然建出了任务"

    # 既有任务的查看 / 启停不受影响，且原因提示不会被别的状态话盖掉。
    assert panel.table.rowCount() == 1
    panel.table.selectRow(0)
    panel.pause_button.click()
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_PAUSED
    assert not hint.isHidden() and "先打开总开关" in hint.text()
    panel.pause_button.click()
    assert harness.service.task_by_id(task["task_id"])["state"] == model.STATE_ENABLED
    panel.close()


def test_the_panel_follows_the_create_face_not_its_own_copy_of_the_switch(qt_app, tmp_path, monkeypatch):
    """面板与创建面必须同一份开关：服务说关，按钮就不许亮（哪怕面板手上没有配置）。

    "填完才被 `denied_scheduler_disabled` 拒"就是两份判据各说各话的形状：面板按自己读
    到的开关放过，`create_task` 按服务的开关拒绝。这里让面板手上没有配置（只剩服务这
    一份判据），关着时按不出来、开着时又能按。
    """
    harness = Harness(tmp_path, enabled=False)
    panel = SchedulerPanel(harness.service)
    hint = _new_task_hint(panel)
    assert panel.new_button.isEnabled() is False, "服务说关，按钮却按自己的默认值亮了"
    assert not hint.isHidden() and "先打开总开关" in hint.text()
    _refuse_to_open(monkeypatch)
    panel.new_button.click()
    assert harness.confirmer.cards == []

    harness.set_enabled(True)
    panel.refresh()
    assert panel.new_button.isEnabled() is True
    assert hint.isHidden()
    panel.close()


def test_switch_round_trip_keeps_new_task_state_honest(qt_app, tmp_path, monkeypatch):
    """关 → 开 → 关：每一格的状态都说真话，既有新建流程在"开"时原样可用。"""
    harness = Harness(tmp_path, enabled=False)
    config = _ConfigDouble(tmp_path, service=harness)
    panel = SchedulerPanel(harness.service, config=config)
    hint = _new_task_hint(panel)
    assert panel.new_button.isEnabled() is False and not hint.isHidden()

    panel.enable_box.setChecked(True)
    assert config.get("scheduler_enabled") is True
    assert harness.service.started is True
    assert panel.new_button.isEnabled() is True and hint.isHidden(), "打开后仍按不了新建"

    draft = new_task.new_task_draft("喝水", harness.clock() + timedelta(seconds=600))
    monkeypatch.setattr(NewTaskDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(NewTaskDialog, "draft", lambda self: draft)
    panel.new_button.click()
    assert _pump_until(lambda: panel.table.rowCount() == 1), "开着的面板建不出任务"
    assert "已创建" in panel.status.text()

    panel.enable_box.setChecked(False)
    assert config.get("scheduler_enabled") is False
    assert harness.service.started is False
    assert panel.new_button.isEnabled() is False
    assert not hint.isHidden() and "先打开总开关" in hint.text()
    assert panel.table.rowCount() == 1, "关掉总开关不许把已有任务从表里弄丢"
    assert "已创建" not in panel.status.text(), "关掉之后上一次的成功提示还挂着（陈旧状态）"
    panel.close()


def test_switching_mid_create_does_not_leave_a_stale_button(qt_app, tmp_path, monkeypatch):
    """创建在飞时来回拨开关：按钮不因"开关又开了"而重新点亮，结果回来后状态才落地。"""
    confirmer = _GatedConfirmer()
    harness = Harness(tmp_path, confirmer=confirmer)
    config = _ConfigDouble(tmp_path, enabled=True, service=harness)
    panel = SchedulerPanel(harness.service, config=config)
    hint = _new_task_hint(panel)

    draft = new_task.new_task_draft("喝水", harness.clock() + timedelta(seconds=600))
    monkeypatch.setattr(NewTaskDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(NewTaskDialog, "draft", lambda self: draft)
    panel.new_button.click()
    assert _pump_until(lambda: bool(confirmer.cards)), "确认卡没弹出来"
    assert _pump_until(
        lambda: not panel.new_button.isEnabled() and "正在创建" in panel.status.text()
    ), "在飞期间按钮该禁用并说明正在创建"

    panel.enable_box.setChecked(False)  # 关：原因与禁用同时出现
    assert panel.new_button.isEnabled() is False and not hint.isHidden()

    panel.enable_box.setChecked(True)  # 又开：在飞没结束，按钮仍不许亮
    assert panel.new_button.isEnabled() is False, "在飞的创建还没结束，按钮被重新点亮了"
    assert hint.isHidden()

    try:
        confirmer.gate.set()
        assert _pump_until(lambda: "取消" in panel.status.text()), panel.status.text()
    finally:
        confirmer.gate.set()

    assert panel.new_button.isEnabled() is True, "结果回来之后（开关是开的）应该能再建"
    assert hint.isHidden()
    assert harness.service.tasks() == [], "这次创建被取消，不该落盘"

    panel.enable_box.setChecked(False)
    assert panel.new_button.isEnabled() is False and not hint.isHidden()
    _refuse_to_open(monkeypatch)
    panel.new_button.click()
    assert len(confirmer.cards) == 1, "关闭之后又弹出了一张新的确认卡"
    panel.close()
