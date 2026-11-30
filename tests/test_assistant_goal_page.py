# -*- coding: utf-8 -*-
"""第六页「后台目标」：手势、完成口径与"读不到≠没有"。

这一页最要紧的一条不在长相上：**普通任务不许自己变成长程**。所以这里的用例大半是在钉
"什么情况下*不*发 `goal.create`"，以及发出去的那一次带的是手势而不是一个页面能默认出来的
`true`。
"""

from __future__ import annotations

import json
import sys
import types

import pytest

from pet.assistant import goal_criteria, goal_page


class FakeConnection:
    """只会 `call(method, params)` 的连接（与其它页的替身同形状）。"""

    def __init__(self, replies=None, *, error=None):
        self.calls: list[tuple[str, dict]] = []
        self._replies = replies or {}
        self._error = error

    def call(self, method, params=None):
        self.calls.append((method, dict(params or {})))
        if self._error is not None:
            raise RuntimeError(self._error)
        for (name, matcher), reply in self._replies.items():
            if name != method:
                continue
            if matcher(params or {}):
                return reply
        return {}

    def methods(self) -> list[str]:
        return [name for name, _ in self.calls]


def empty_list(params=None):
    return {"kind": "goal.list", "goals": [], "continuousWork": False}


class ListingAfterCreate(FakeConnection):
    """引擎落库之后列表里才有目标：创建之前 `goal.list` 是空的。"""

    def __init__(self):
        super().__init__()
        self.goals: list[dict] = []

    def call(self, method, params=None):
        if method == "goal.create":
            self.calls.append((method, dict(params or {})))
            self.goals = [card(objective=params["objective"], revision=1)]
            return {"accepted": True, "goalId": "goal:one"}
        if method == "goal.list":
            self.calls.append((method, dict(params or {})))
            return {"kind": "goal.list", "goals": list(self.goals)}
        return super().call(method, params)


def _run_confirm(widget, qt_app):
    """点「确认条件并开始」，等 goal-start worker 线程把回执送回来。"""
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    widget._result.finished.connect(loop.quit)
    guard = QTimer()
    guard.setSingleShot(True)
    guard.setInterval(5000)
    guard.timeout.connect(loop.quit)
    guard.start()
    widget.confirm_button.click()
    loop.exec()
    guard.stop()
    qt_app.processEvents()


def card(**overrides):
    payload = {
        "goalId": "goal:one",
        "revision": 2,
        "objective": "把报告写完",
        "status": "active",
        "decision": "continue",
        "nextAction": "continue",
        "uncovered": ["check:acceptance"],
        "completionProposals": 0,
        "budgetSpent": {"continuations": 1, "workRequests": 3, "activeMs": 12_000},
        "budget": {"maxContinuations": 20, "maxWorkRequests": 100, "maxActiveMs": 1_800_000},
        "evidence": [],
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# 手势：只有点下去才建
# ---------------------------------------------------------------------------


def test_opening_the_page_never_creates_a_goal():
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection).load()
    assert "goal.create" not in connection.methods()
    assert page.cards() == []
    assert "还没有后台目标" in page.describe()


def test_without_a_goal_nothing_is_sent_and_without_a_check_the_page_says_unverified(qt_app):
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection).load()
    assert page.create("", "python -m pytest -q") is False
    assert connection.methods() == ["goal.list"], "目标为空时本地就该挡住，不许发 RPC"
    assert "先写一句目标" in page.last_reason()

    widget = goal_page.GoalWidget(page)
    widget.objective.setText("把报告写完")
    widget.continue_button.click()
    assert "goal.create" not in connection.methods(), "确认条件之前不许建"
    assert widget.confirm_button.isEnabled()
    assert (
        "没有独立判据，这一轮会是「已答复，未独立核验」" in widget.confirmation.text()
    ), "命令是可选的，但不留判据就必须把这一轮的核验口径说清楚"
    widget.widget.deleteLater()


def test_the_create_call_carries_the_gesture_not_a_boolean():
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.create", lambda _p: True): {"accepted": True, "goalId": "goal:one"},
        }
    )
    page = goal_page.GoalPage(connection).load()
    assert page.create("把报告写完", "python -m pytest tests/test_x.py -q") is True
    method, params = next(
        item for item in connection.calls if item[0] == "goal.create"
    )
    assert method == "goal.create"
    assert params["confirmedBy"] == goal_page.AUTHORISING_GESTURE
    assert "confirmed" not in params, "一个 true 是页面能默认出来的东西，手势不是"
    criterion = params["acceptance"]["criteria"][0]
    assert criterion["kind"] == "check"
    assert criterion["required"] is True
    assert criterion["evidence"]["command"] == [
        "python",
        "-m",
        "pytest",
        "tests/test_x.py",
        "-q",
    ]
    assert criterion["evidence"]["expectedExit"] == 0
    assert criterion["independence"] == "machine"


def test_a_refused_create_says_why_and_adds_no_card():
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.create", lambda _p: True): {
                "accepted": False,
                "reason": "explicit_user_action_required",
            },
        }
    )
    page = goal_page.GoalPage(connection).load()
    assert page.create("把报告写完", "python -m pytest -q") is False
    assert page.cards() == []
    assert "只认用户点的那一下" in page.last_reason()


def test_a_failed_call_is_a_sentence_not_a_traceback():
    connection = FakeConnection(error="-32601 method_not_found: this backend does not serve goals")
    page = goal_page.GoalPage(connection).load()
    assert "读不到" in page.problem()
    assert "method_not_found" in page.problem()
    assert page.cards() == [], "读不到不是没有"


# ---------------------------------------------------------------------------
# 完成口径：只按证据
# ---------------------------------------------------------------------------


def test_a_model_done_without_evidence_is_shown_as_a_proposal():
    subject = goal_page.GoalCard.of(
        card(completionProposals=2, uncovered=["check:acceptance"], status="paused")
    )
    text = subject.completion_text()
    assert "只是提议" in text or "不算完成" in text
    assert "check:acceptance" in text


def test_completed_counts_the_passing_evidence():
    subject = goal_page.GoalCard.of(
        card(
            status="completed",
            decision="complete",
            uncovered=[],
            evidence=[
                {"criterionId": "check:acceptance", "passed": True, "evidenceRef": "sha256:a"},
            ],
        )
    )
    assert subject.completion_text().startswith("已完成")
    assert "1 条判据" in subject.completion_text()
    assert "未通过" not in subject.evidence_text()


def test_progress_reports_the_editable_budget():
    subject = goal_page.GoalCard.of(card())
    text = subject.progress_text()
    assert "续作 1/20" in text
    assert "请求 3/100" in text
    assert "12s/1800s" in text


# ---------------------------------------------------------------------------
# 暂停 / 继续
# ---------------------------------------------------------------------------


def test_pause_and_resume_send_the_revision_they_read():
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.pause", lambda _p: True): {"accepted": True},
            ("goal.resume", lambda _p: True): {"accepted": True},
            ("goal.submitWindow", lambda _p: True): {"accepted": True, "delivery": "accepted"},
        }
    )
    page = goal_page.GoalPage(connection).load()
    assert page.pause("goal:one", 2) is True
    assert page.resume("goal:one", 3) is True
    sent = [params for name, params in connection.calls if name.startswith("goal.pause")]
    assert sent[0]["goalId"] == "goal:one"
    assert sent[0]["expectedRevision"] == 2
    assert sent[0]["mutationId"]


# ---------------------------------------------------------------------------
# 控件壳
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def qt_app():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def test_the_button_needs_only_an_objective_because_the_command_is_optional(qt_app):
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    widget = goal_page.GoalWidget(goal_page.GoalPage(connection))
    assert not widget.continue_button.isEnabled(), "目标为空时按钮能按 = 一次白等"
    widget.objective.setText("把报告写完")
    assert widget.continue_button.isEnabled(), "命令可选，只有目标就该能进确认这一步"
    widget.objective.clear()
    assert not widget.continue_button.isEnabled(), "目标清空之后按钮要重新变灰"
    widget.widget.deleteLater()


def test_the_first_click_only_confirms_and_the_confirm_creates_then_starts(qt_app):
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.create", lambda _p: True): {"accepted": True, "goalId": "goal:one"},
            ("goal.submitWindow", lambda _p: True): {"accepted": True, "delivery": "accepted"},
        }
    )
    page = goal_page.GoalPage(connection).load()
    widget = goal_page.GoalWidget(page)
    widget.objective.setText("把报告写完")
    widget.command.setText("python -m pytest -q")
    assert "goal.create" not in connection.methods()
    widget.continue_button.click()
    qt_app.processEvents()
    assert "goal.create" not in connection.methods(), "第一次点下去只展示确认，不许建"
    assert widget.confirm_button.isEnabled()
    assert "退出 0" in widget.confirmation.text()

    _run_confirm(widget, qt_app)
    methods = connection.methods()
    assert "goal.create" in methods
    assert "goal.submitWindow" in methods
    assert methods.index("goal.create") < methods.index("goal.submitWindow"), (
        "创建即启动：建完必须紧接着投递"
    )
    assert widget.objective.text() == "", "建完之后输入框该清掉"
    widget.widget.deleteLater()


def test_a_created_goal_is_drawn_once_the_worker_finishes(qt_app):
    from PySide6.QtWidgets import QLabel

    connection = ListingAfterCreate()
    page = goal_page.GoalPage(connection).load()
    widget = goal_page.GoalWidget(page)
    heads = lambda: [  # noqa: E731 - 一行取卡头，比三个循环体短
        label.text()
        for label in widget.widget.findChildren(QLabel, "ai-settings-goal-card-objective")
    ]
    assert heads() == []

    widget.objective.setText("把报告写完")
    widget.continue_button.click()
    _run_confirm(widget, qt_app)
    assert "goal.create" in connection.methods()
    assert heads() == ["把报告写完"], "创建成功后要重新读列表，把新目标卡画出来"
    widget.widget.deleteLater()



# ---------------------------------------------------------------------------
# 定时自动推进：默认关，开了才有一条 `class: goal` 定时项
# ---------------------------------------------------------------------------

#: 生产目标 id 的形状：Rust `goals::rpc` 的 `create` 生成 `goal:<16 hex>`
#: （`crates/pet-harness/src/goals/rpc.rs:325`），**带一个冒号**。
PRODUCTION_GOAL_ID = "goal:9f3a1b2c3d4e5f60"


def _listing(goal_id: str = PRODUCTION_GOAL_ID):
    return {"kind": "goal.list", "goals": [card(goalId=goal_id)]}


def _scheduler(tmp_path, *, decision="allow", enabled=True):
    """真的调度器：这里钉的是"落进 tasks 的那条长什么样"，不是替身说了什么。"""
    from pet.scheduler import engine as scheduler_engine
    from pet.scheduler import store as scheduler_store
    from pet.scheduler.service import SchedulerService

    service = SchedulerService(
        config_dir=tmp_path,
        store_override=scheduler_store.SchedulerStore(tmp_path, "instance-goal"),
        presence_provider=lambda: scheduler_engine.Presence(surface=True),
        enabled_provider=lambda: enabled,
        # 确认卡在服务里是一个可注入的决定：这里给"用户在卡上点了创建"。
        confirmed_by=lambda _card: decision,
        spawn=lambda _name, target: target(),
    )
    service.start()
    return service


class FakeScheduler:
    """控件壳用例用的替身：只回答 `tasks()`、收 draft、撤任务（判定留给真调度器）。"""

    def __init__(self):
        self.rows: list[dict] = []
        self.drafts: list[dict] = []
        self.cancelled: list[str] = []

    def is_enabled(self):
        return True

    def tasks(self):
        return [dict(row) for row in self.rows]

    def create_task(self, draft, *, turn=""):
        self.drafts.append(dict(draft))
        row = dict(draft)
        row["task_id"] = f"task-{len(self.drafts)}"
        row["state"] = "enabled"
        self.rows.append(row)
        return dict(row), ""

    def cancel_task(self, task_id):
        self.cancelled.append(str(task_id))
        for row in self.rows:
            if row.get("task_id") == task_id:
                row["state"] = "cancelled"
        return True


def _schedule(service):
    from pet.assistant import goal_schedule

    return goal_schedule.GoalSchedule(service_provider=lambda: service)


def _page(connection, service):
    return goal_page.GoalPage(connection, schedule=_schedule(service))


def _live(service, goal_id: str = PRODUCTION_GOAL_ID):
    return [
        row
        for row in service.tasks()
        if row.get("state") != "cancelled"
        and (row.get("action") or {}).get("goal_id") == goal_id
    ]


def test_the_switch_starts_off_and_reading_the_page_creates_nothing(qt_app, tmp_path):
    service = _scheduler(tmp_path)
    connection = FakeConnection({("goal.list", lambda _p: True): _listing()})
    page = _page(connection, service).load()
    state = page.schedule_state(PRODUCTION_GOAL_ID)
    assert state.enabled is False, "默认必须是关：没人点过就不该有定时项"
    assert service.tasks() == [], "打开这一页、读一次列表，都不许写定时任务"
    assert connection.methods() == ["goal.list"], "开关默认关 = 连定时器都不该被碰"
    assert "错过的时间窗不补跑" in state.caption()


def test_turning_it_on_writes_one_goal_task_and_keeps_the_no_replay_rule(qt_app, tmp_path):
    from pet.assistant.namespace import ASSISTANT_NAMESPACE

    service = _scheduler(tmp_path)
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is True
    rows = service.tasks()
    assert len(rows) == 1, "开关开一次只该有一条定时项"
    task = rows[0]
    assert task["action"] == {"class": "goal", "goal_id": PRODUCTION_GOAL_ID}
    assert task["kind"] == "every"
    assert task["schedule"]["period_s"] == 30 * 60
    assert task["catchup"] == "none", "错过的时间窗不补跑是调度器的默认，页面不另写一套"
    assert task["character"] == ASSISTANT_NAMESPACE, "助手建的定时项归属助手自己"
    state = page.schedule_state(PRODUCTION_GOAL_ID)
    assert (state.enabled, state.interval_min) == (True, 30)
    assert "错过的时间窗不补跑" in state.caption()
    # 再点一次不该变成两条并发推进。
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is True
    assert len(_live(service)) == 1


def test_changing_the_interval_replaces_the_entry_instead_of_stacking_a_second(qt_app, tmp_path):
    service = _scheduler(tmp_path)
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is True
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 45) is True
    live = _live(service)
    assert len(live) == 1, "改间隔是换一条，不是叠一条"
    assert live[0]["schedule"]["period_s"] == 45 * 60
    assert page.schedule_state(PRODUCTION_GOAL_ID).interval_min == 45


def test_turning_it_off_withdraws_that_task(qt_app, tmp_path):
    service = _scheduler(tmp_path)
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is True
    task_id = _live(service)[0]["task_id"]
    assert page.disable_schedule(PRODUCTION_GOAL_ID) is True
    assert _live(service) == [], "关掉要能把那条定时项撤掉"
    assert service.task_by_id(task_id)["state"] == "cancelled"
    assert page.schedule_state(PRODUCTION_GOAL_ID).enabled is False
    assert page.disable_schedule(PRODUCTION_GOAL_ID) is True, "本来就没有 = 已经是关，不算失败"


@pytest.mark.parametrize("bad", [0, 1, 4, 10_081, "abc", ""])
def test_an_interval_outside_the_scheduler_bounds_is_refused_without_a_call(qt_app, tmp_path, bad):
    service = _scheduler(tmp_path)
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    assert page.enable_schedule(PRODUCTION_GOAL_ID, bad) is False
    assert service.tasks() == [], "间隔不合法时零落盘、零弹卡"
    assert "5" in page.last_reason() and "分钟" in page.last_reason()


def test_a_denied_confirmation_card_leaves_the_switch_off_and_says_so(qt_app, tmp_path):
    service = _scheduler(tmp_path, decision="deny")
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is False
    assert service.tasks() == [], "在确认卡上取消 = 什么都不留"
    assert "取消" in page.last_reason()


def test_a_disabled_scheduler_is_reported_instead_of_creating_a_dormant_task(qt_app, tmp_path):
    service = _scheduler(tmp_path, enabled=False)
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    state = page.schedule_state(PRODUCTION_GOAL_ID)
    assert state.enabled is False
    assert state.reason, "总开关关着要说出来，不能装作已经能自动推进"
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is False
    assert service.tasks() == []


def test_no_scheduler_in_this_process_says_so_instead_of_pretending(tmp_path):
    from pet.assistant import goal_schedule

    page = goal_page.GoalPage(
        FakeConnection({("goal.list", lambda _p: True): _listing()}),
        schedule=goal_schedule.GoalSchedule(service_provider=lambda: None),
    ).load()
    state = page.schedule_state(PRODUCTION_GOAL_ID)
    assert state.enabled is False
    assert "定时任务" in state.reason
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is False
    assert "定时任务" in page.last_reason()


def test_a_role_task_pointing_at_the_same_goal_is_left_alone(qt_app, tmp_path):
    service = _scheduler(tmp_path)
    other, code = service.create_task(
        {
            "title": "角色的定时推进",
            "kind": "every",
            "schedule": {"period_s": 600},
            "action": {"class": "goal", "goal_id": PRODUCTION_GOAL_ID},
            "character": "shenshen",
        }
    )
    assert code == "" and other is not None
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    assert page.schedule_state(PRODUCTION_GOAL_ID).enabled is False, (
        "别的角色指向同一个目标的任务，不是助手这个开关"
    )
    assert page.disable_schedule(PRODUCTION_GOAL_ID) is True
    assert service.task_by_id(other["task_id"])["state"] == "enabled", (
        "关掉助手的开关不许动别的角色的定时项"
    )


def _run_schedule(widget, qt_app, action):
    """跑一次开关动作，等 goal-schedule worker 把回执送回来。"""
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    widget._result.schedule_finished.connect(loop.quit)
    guard = QTimer()
    guard.setSingleShot(True)
    guard.setInterval(5000)
    guard.timeout.connect(loop.quit)
    guard.start()
    action()
    loop.exec()
    guard.stop()
    qt_app.processEvents()


def test_the_card_draws_the_switch_off_and_states_the_no_replay_rule(qt_app):
    from PySide6.QtWidgets import QCheckBox, QLabel

    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), FakeScheduler())
    widget = goal_page.GoalWidget(page)
    toggles = widget.widget.findChildren(QCheckBox, "assistantGoalScheduleToggle")
    assert len(toggles) == 1
    assert toggles[0].isChecked() is False, "卡片上的开关默认必须是关"
    captions = [
        label.text()
        for label in widget.widget.findChildren(QLabel, "assistantGoalScheduleCaption")
    ]
    assert captions and "错过的时间窗不补跑" in captions[0], (
        "卡片上必须写明错过的时间窗不补跑"
    )
    widget.widget.deleteLater()


def test_clicking_the_switch_creates_and_withdraws_through_the_page(qt_app):
    from PySide6.QtWidgets import QCheckBox

    service = FakeScheduler()
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service)
    widget = goal_page.GoalWidget(page)
    toggle = widget.widget.findChildren(QCheckBox, "assistantGoalScheduleToggle")[0]

    _run_schedule(widget, qt_app, toggle.click)
    assert len(service.drafts) == 1, "拨开关要真的走调度器的创建面"
    assert service.drafts[0]["action"] == {"class": "goal", "goal_id": PRODUCTION_GOAL_ID}
    assert page.schedule_state(PRODUCTION_GOAL_ID).enabled is True

    toggle = widget.widget.findChildren(QCheckBox, "assistantGoalScheduleToggle")[0]
    assert toggle.isChecked() is True, "建成之后卡片要画回开着的状态"
    _run_schedule(widget, qt_app, toggle.click)
    assert service.cancelled, "关掉要撤那条定时项"
    assert page.schedule_state(PRODUCTION_GOAL_ID).enabled is False
    widget.widget.deleteLater()

def test_turning_it_on_arms_the_timer_on_the_thread_that_owns_it(tmp_path, qt_app):
    """「开了」必须等于「表会响」。

    开关动作跑在 worker 线程（建任务可能要等确认卡 40 秒，不许卡住界面），而调度器的
    QTimer 属于 GUI 线程：Qt 拒绝在别的线程给它上表（实测：`rearm()` 只改
    `armed_delay_ms`，`isActive()` 仍是 False）。于是 worker 里建完的那一条**不会触发**，
    直到别的原因再重排一次——这就是一个看起来开着、实际不响的死开关。收尾必须回到 GUI
    线程再 `rearm()` 一次。
    """
    import threading

    service = _scheduler(tmp_path)
    page = _page(FakeConnection({("goal.list", lambda _p: True): _listing()}), service).load()
    seen = {}

    def work():
        seen["ok"] = page.enable_schedule(PRODUCTION_GOAL_ID, 30)
        seen["armed_in_worker"] = service.timer.isActive()

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert seen["ok"] is True
    assert seen["armed_in_worker"] is False, (
        "worker 线程里 Qt 不给 GUI 的 QTimer 上表；若这条变了，请重新核对本用例的前提"
    )
    assert service.armed_delay_ms() > 0, "重排算过的延迟要在记录里看得见"

    assert page.rearm_schedule() is True
    assert service.timer.isActive() is True, "回到 GUI 线程之后表必须真的排上，否则开关是死的"


def test_a_finished_goal_keeps_its_switch_visible_so_it_can_be_turned_off(qt_app, tmp_path):
    """开关画在"活的"卡片上，但**开着的那一个永远要能关**。

    反过来的形态是个陷阱：目标刚跑完（`completed`），卡片上不再画开关，于是那条还在触发的
    定时项在界面上没有出口——用户只能去另一个面板里找它，或者等它自己连失败 5 次被自动暂停。
    """
    from PySide6.QtWidgets import QCheckBox

    service = _scheduler(tmp_path)
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): {
                "kind": "goal.list",
                "goals": [
                    card(goalId=PRODUCTION_GOAL_ID, status="completed", decision="complete")
                ],
            }
        }
    )
    page = _page(connection, service).load()
    assert page.enable_schedule(PRODUCTION_GOAL_ID, 30) is True
    widget = goal_page.GoalWidget(page)
    toggles = widget.widget.findChildren(QCheckBox, "assistantGoalScheduleToggle")
    assert len(toggles) == 1, "已经开着定时项的卡片必须留一个开关，哪怕目标已完成"
    assert toggles[0].isChecked() is True
    widget.widget.deleteLater()


# ---------------------------------------------------------------------------
# 人工核对（`goal.attestManual`）：说清是「我承担确认」，不是「已验证」
# ---------------------------------------------------------------------------

#: 手动判据的形状与 `goal_page.GoalPage.create` 造出来的一致（`manual:<名字>-<序号>`）。
MANUAL_ID = "manual:acceptance-1"

#: `pet_kernel::canonical::is_digest` 认的形状：`sha256:` + 64 个小写十六进制。
GOOD_DIGEST = "sha256:" + "a" * 64

#: 五维身份（`Identity::validate`）+ 回合：服务端 `validate_attestation_identity`
#: 明确拒绝没有 `turnId` 的人工核对。
FULL_IDENTITY = {
    "profileId": "profile:local",
    "instanceId": "instance:one",
    "instanceEpoch": 3,
    "backendId": "backend:dsh",
    "sessionId": "session:goal",
    "branchId": "branch:main",
    "turnId": "turn:attest",
}

#: 宿主注入的那一份身份：五维 + epoch，**没有** `turnId`。回合由判据行给
#: （`goals/rpc.rs::uncovered_facts` 把 `last_turn_id` 折进那一行）——这正是「我已核对」
#: 原来按不下去的那一格：卡片上明明写着回合，页面却只认注入的那一份。
FIVE_DIM_IDENTITY = {name: value for name, value in FULL_IDENTITY.items() if name != "turnId"}

#: 判据行自带的回合：第 2 次尝试是**这一次回合**判的。`FULL_IDENTITY` 里那个 `turn:attest`
#: 是另一次回合，拿它顶替就是把人的核对记到一次没判过这条判据的回合上。
JUDGED_TURN = "turn:judged-2"


def manual_criterion(**overrides):
    payload = {
        "id": MANUAL_ID,
        "statement": "报告第 3 节的数字与源表一致",
        "required": True,
        "kind": "manual",
        "evidence": {},
        "independence": "user_attested",
    }
    payload.update(overrides)
    return payload


def manual_card(*, criteria=None, **overrides):
    rows = list(criteria or [manual_criterion()])
    payload = card(
        acceptance={"mode": "all", "criteria": rows},
        uncovered=[row["id"] for row in rows],
    )
    payload.update(overrides)
    return payload


def attest_listing(*, attempt=2, digest=GOOD_DIGEST, turn=JUDGED_TURN, evidence=None,
                   **overrides):
    """一张带人工判据的目标卡；`attempt=None` / `digest=None` / `turn=None` = 引擎没给那一个。"""
    criterion = manual_criterion()
    if attempt is not None:
        criterion["attempt"] = attempt
    if turn is not None:
        criterion["turnId"] = turn
    payload = manual_card(criteria=[criterion], evidence=list(evidence or []), **overrides)
    if digest is not None:
        payload["workspaceDigest"] = digest
    return {"kind": "goal.list", "goals": [payload]}


def attest_page(listing, *, reply=None, identity=FULL_IDENTITY):
    replies = {("goal.list", lambda _p: True): listing}
    if reply is not None:
        replies[("goal.attestManual", lambda _p: True)] = reply
    connection = FakeConnection(replies)
    page = goal_page.GoalPage(connection, attest_identity=identity).load()
    return page, connection


def attest_sent(connection):
    return [params for name, params in connection.calls if name == "goal.attestManual"]


def test_a_manual_criterion_is_shown_with_its_parameters_or_with_what_is_missing():
    page, _ = attest_page(attest_listing(attempt=None, digest=None))
    targets = page.attest_targets("goal:one")
    assert [target.criterion_id for target in targets] == [MANUAL_ID]
    target = targets[0]
    assert target.can_attest is False
    assert "attempt" in target.missing and "workspaceDigest" in target.missing
    text = target.missing_text()
    assert "现在还不能核对" in text, "缺参数时必须直说现在不能核对"
    assert "attempt" in text and "workspaceDigest" in text, "缺哪两个参数要一个个点名"


def test_a_card_without_the_digest_sends_nothing_and_names_the_missing_parameter():
    page, connection = attest_page(attest_listing(digest=None))
    assert page.attest("goal:one", MANUAL_ID, "报告第 3 节我逐行核过") is False
    assert attest_sent(connection) == [], "参数不全时一个字节都不许发出去"
    reason = page.last_reason()
    assert "现在还不能核对" in reason
    assert "workspaceDigest" in reason


def test_an_observation_attempt_is_never_borrowed_as_the_attestation_attempt():
    """上一轮证据里的 `attempt` 是**观测**发生在第几次，不是这次核对归属的尝试序号。"""
    page, connection = attest_page(
        attest_listing(
            attempt=None,
            evidence=[
                {
                    "criterionId": MANUAL_ID,
                    "passed": False,
                    "evidenceRef": "sha256:" + "b" * 64,
                    "goalRevision": 2,
                    "attempt": 7,
                    "independence": "user_attested",
                }
            ],
        )
    )
    target = page.attest_targets("goal:one")[0]
    assert target.missing == ("attempt",), "缺的是这条判据自己的 attempt，不许拿第 7 次顶替"
    assert page.attest("goal:one", MANUAL_ID, "核过") is False
    assert attest_sent(connection) == []


def test_attest_sends_the_declared_parameters_and_the_revision_it_read():
    note = "报告第 3 节的数字与源表一致，我逐行核过"
    page, connection = attest_page(
        attest_listing(),
        reply={
            "kind": "goal.attestManual",
            "accepted": True,
            "status": "waiting_user",
            "revision": 3,
            "evidence": [{"independence": "user_attested"}],
        },
    )
    assert page.attest("goal:one", MANUAL_ID, note) is True
    sent = attest_sent(connection)
    assert len(sent) == 1
    params = sent[0]
    assert set(params) == {
        "identity",
        "goalId",
        "expectedRevision",
        "criterionId",
        "workspaceDigest",
        "attempt",
        "confirmationText",
        "mutationId",
    }, "线上的参数表是闭集，不许夹带页面自己的字段"
    assert params["identity"] == {**FULL_IDENTITY, "turnId": JUDGED_TURN}, (
        "回合取判据行给的那一个：注入那份身份里的 turnId 不是判这条判据的回合，"
        "拿它顶替就是把核对记到别人头上"
    )
    assert params["goalId"] == "goal:one"
    assert params["expectedRevision"] == 2, "核对针对的是卡片上读到的那个 revision"
    assert params["criterionId"] == MANUAL_ID
    assert params["attempt"] == 2
    assert params["workspaceDigest"] == GOOD_DIGEST
    assert params["confirmationText"] == note
    assert params["mutationId"].startswith("goal-attest:")


def test_the_note_must_be_written_and_is_bounded_in_utf8_bytes():
    for note in ("", "   ", "\n\t "):
        page, connection = attest_page(attest_listing())
        assert page.attest("goal:one", MANUAL_ID, note) is False
        assert attest_sent(connection) == [], "没有说明的确认等于没有核对"
        assert "说明" in page.last_reason() or "核对" in page.last_reason()

    page, connection = attest_page(attest_listing())
    too_long = "核" * 5334  # 16002 字节：按字数算只有 5334，按字节算已经越界
    assert page.attest("goal:one", MANUAL_ID, too_long) is False
    assert attest_sent(connection) == []
    assert "16000" in page.last_reason()

    page, connection = attest_page(
        attest_listing(), reply={"accepted": True, "status": "waiting_user"}
    )
    at_limit = "核" * 5333  # 15999 字节：上界内
    assert page.attest("goal:one", MANUAL_ID, at_limit) is True
    assert attest_sent(connection)[0]["confirmationText"] == at_limit


def test_nothing_this_page_says_claims_verified_or_complete():
    from pet.assistant import goal_attest

    texts = [
        goal_attest.MEANING_CAPTION,
        goal_attest.ATTEST_BUTTON_TEXT,
        goal_attest.NOTE_PLACEHOLDER,
        goal_attest.recorded_text({"accepted": True, "status": "waiting_user"}),
        goal_attest.refusal_text("revision_conflict"),
        goal_attest.refusal_text("goal revision conflict or terminal goal"),
        goal_attest.refusal_text("manual attestation identity does not match this host"),
        goal_attest.refusal_text("unknown manual criterion"),
        goal_attest.confirmation_error("核" * 5334),
        goal_attest.confirmation_error(""),
    ]
    for attempt, digest in ((None, None), (2, GOOD_DIGEST)):
        listing = attest_listing(attempt=attempt, digest=digest)
        page, _connection = attest_page(listing)
        target = page.attest_targets("goal:one")[0]
        texts.extend([target.params_text(), target.missing_text()])
    for text in texts:
        for claim in goal_attest.FORBIDDEN_CLAIMS:
            assert claim not in text, f"人工核对不许说「{claim}」：{text!r}"
    assert "user_attested" in goal_attest.recorded_text({"accepted": True})


def test_a_recorded_attestation_is_reported_as_the_users_own_word():
    page, connection = attest_page(
        attest_listing(),
        reply={
            "kind": "goal.attestManual",
            "accepted": True,
            "status": "waiting_user",
            "revision": 3,
            "evidence": [{"independence": "user_attested"}],
        },
    )
    assert page.attest("goal:one", MANUAL_ID, "核过：数字一致") is True
    reason = page.last_reason()
    assert "user_attested" in reason, "服务端记的是 user_attested，界面必须写清"
    assert "不算机器验证" in reason or "不是机器验证" in reason
    assert "已验证" not in reason and "已完成" not in reason
    assert connection.methods().count("goal.list") == 2, "记下之后要重读一次列表"


def test_a_revision_conflict_asks_for_the_latest_state_and_never_retries():
    page, connection = attest_page(
        attest_listing(), reply={"accepted": False, "reason": "revision_conflict"}
    )
    assert page.attest("goal:one", MANUAL_ID, "核过") is False
    assert connection.methods().count("goal.attestManual") == 1, "冲突不许静默重试"
    reason = page.last_reason()
    assert "已经变过" in reason and "最新状态" in reason
    assert connection.methods().count("goal.list") == 2, "要把最新状态读回来给用户看"


def test_a_value_that_is_not_a_digest_counts_as_missing():
    for bad in ("sha256:ZZZ", "sha256:" + "a" * 63, "abc", 12):
        page, connection = attest_page(attest_listing(digest=bad))
        target = page.attest_targets("goal:one")[0]
        assert "workspaceDigest" in target.missing, bad
        assert page.attest("goal:one", MANUAL_ID, "核过") is False
        assert attest_sent(connection) == []


def test_a_goal_the_engine_already_closed_cannot_be_attested():
    page, connection = attest_page(
        attest_listing(status="completed", decision="complete")
    )
    target = page.attest_targets("goal:one")[0]
    assert "terminal" in target.missing
    assert "已经结束" in target.missing_text()
    assert page.attest("goal:one", MANUAL_ID, "核过") is False
    assert attest_sent(connection) == []


def test_an_identity_without_a_turn_is_reported_instead_of_being_sent():
    """回合只有一条来源：判据行。行上没有它，身份也没法替它补一个。

    这条用例原先钉的是"注入的身份缺 `turnId` 就挡住"。接线补完之后回合改由判据行给，
    所以它现在钉的是同一件事的另一面：**哪一边都没有回合**时仍然如实说缺，而且不许发。
    """
    from pet.assistant import goal_attest

    page, connection = attest_page(attest_listing(turn=None), identity=FIVE_DIM_IDENTITY)
    target = page.attest_targets("goal:one")[0]
    assert "turnId" in target.missing
    assert "回合" in target.missing_text(), "缺回合要说清为什么，而不是报一个服务器的英文错"
    assert page.attest("goal:one", MANUAL_ID, "核过") is False
    assert attest_sent(connection) == []
    assert "身份" in goal_attest.refusal_text(
        "manual attestation identity does not match this host"
    ), "服务器那句英文错要有中文出处"


def test_the_card_draws_the_attest_entry_and_says_what_it_means(qt_app):
    from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

    page, _connection = attest_page(attest_listing())
    widget = goal_page.GoalWidget(page)
    buttons = widget.widget.findChildren(QPushButton, goal_page.ATTEST_BUTTON_OBJECT_NAME)
    assert len(buttons) == 1
    assert buttons[0].text() == "我已核对"
    assert buttons[0].isEnabled() is False, "还没写说明就不许按"
    labels = widget.widget.findChildren(QLabel, goal_page.ATTEST_MEANING_OBJECT_NAME)
    assert labels, "卡片上必须写明「我已核对」记的是什么"
    meaning = labels[0].text()
    assert "user_attested" in meaning
    assert "不算机器验证" in meaning or "不是机器验证" in meaning
    assert "已验证" not in meaning and "已完成" not in meaning
    params_text = widget.widget.findChildren(QLabel, goal_page.ATTEST_PARAMS_OBJECT_NAME)[0].text()
    assert MANUAL_ID in params_text
    assert GOOD_DIGEST in params_text, "把 workspaceDigest 摊给用户看"
    assert "2" in params_text
    notes = widget.widget.findChildren(QLineEdit, goal_page.ATTEST_NOTE_OBJECT_NAME)
    assert len(notes) == 1
    widget.widget.deleteLater()


def test_the_note_unlocks_the_button_and_the_click_sends_it(qt_app):
    from PySide6.QtWidgets import QLineEdit, QPushButton

    page, connection = attest_page(
        attest_listing(), reply={"accepted": True, "status": "waiting_user"}
    )
    widget = goal_page.GoalWidget(page)
    note_text = "我把报告第 3 节和源表逐行核过"
    note = widget.widget.findChildren(QLineEdit, goal_page.ATTEST_NOTE_OBJECT_NAME)[0]
    note.setText(note_text)
    button = widget.widget.findChildren(QPushButton, goal_page.ATTEST_BUTTON_OBJECT_NAME)[0]
    assert button.isEnabled() is True, "写了说明就该能按"
    button.click()
    qt_app.processEvents()
    sent = attest_sent(connection)
    assert len(sent) == 1
    assert sent[0]["confirmationText"] == note_text
    widget.widget.deleteLater()


def test_a_card_missing_the_parameters_shows_the_missing_list_and_stays_disabled(qt_app):
    from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

    page, _connection = attest_page(attest_listing(attempt=None, digest=None))
    widget = goal_page.GoalWidget(page)
    params_text = widget.widget.findChildren(QLabel, goal_page.ATTEST_PARAMS_OBJECT_NAME)[0].text()
    assert "现在还不能核对" in params_text
    assert "attempt" in params_text and "workspaceDigest" in params_text
    assert widget.widget.findChildren(QPushButton, goal_page.ATTEST_BUTTON_OBJECT_NAME)[0].isEnabled() is False
    note = widget.widget.findChildren(QLineEdit, goal_page.ATTEST_NOTE_OBJECT_NAME)[0]
    assert note.isEnabled() is False, "核对不了的判据上不许让用户对着空表单写字"
    widget.widget.deleteLater()


def test_the_attest_row_names_the_criterion_that_is_still_missing_machine_evidence(qt_app):
    """卡片要说得清"缺的是哪一条"，而不是只说"还没做完"。

    `manual` 判据在引擎里**永远**算在 `uncovered` 里（`acceptance.rs:210` 的
    `criterion.kind != Manual` 把人工判据排除在"已覆盖"之外），所以这一行会一直在——
    这正是"核对不等于验证"的另一种说法。
    """
    from PySide6.QtWidgets import QLabel

    page, _connection = attest_page(attest_listing())
    widget = goal_page.GoalWidget(page)
    title = widget.widget.findChildren(QLabel, goal_page.ATTEST_TARGET_OBJECT_NAME)[0].text()
    assert MANUAL_ID in title
    assert "机器证据" in title
    widget.widget.deleteLater()


def test_an_already_attested_criterion_says_who_recorded_it(qt_app):
    page, _connection = attest_page(
        attest_listing(
            evidence=[
                {
                    "criterionId": MANUAL_ID,
                    "passed": True,
                    "evidenceRef": "sha256:" + "c" * 64,
                    "goalRevision": 2,
                    "attempt": 2,
                    "independence": "user_attested",
                }
            ]
        )
    )
    target = page.attest_targets("goal:one")[0]
    assert target.attested is True
    assert "user_attested" in target.attested_text()
    assert "已验证" not in target.attested_text()


# ---------------------------------------------------------------------------
# 接线补完：判据行给齐四个事实 + 宿主给齐五维身份 ⇒ 必须真的按得下去
# ---------------------------------------------------------------------------


def test_a_card_carrying_all_four_facts_sends_the_attestation_the_row_names():
    """四个事实都在判据行上、五维身份由宿主给 ⇒ 「我已核对」必须真的发出去。

    这是本条接线的验收核心：`goals/rpc.rs::uncovered_facts` 已经把
    `criterionId` / `attempt` / `turnId` / `workspaceDigest` 折进判据行，页面只要把行上的
    回合并进身份就够了。并进去之前，卡片上明明写着这套事实，界面却只会说"现在还不能核对"。
    """
    page, connection = attest_page(
        attest_listing(turn=JUDGED_TURN),
        identity=FIVE_DIM_IDENTITY,
        reply={"accepted": True, "status": "waiting_user"},
    )
    target = page.attest_targets("goal:one")[0]
    assert target.can_attest is True, f"四个事实齐了就必须能按，现在是缺 {target.missing}"

    assert page.attest("goal:one", MANUAL_ID, "报告第 3 节我逐行核过") is True
    sent = attest_sent(connection)
    assert len(sent) == 1, "参数齐了就必须真的发一次 goal.attestManual"
    params = sent[0]
    assert params["criterionId"] == MANUAL_ID
    assert params["attempt"] == 2
    assert params["workspaceDigest"] == GOOD_DIGEST
    assert params["expectedRevision"] == 2
    assert params["identity"]["turnId"] == JUDGED_TURN, "回合取判据行给的那一个"
    assert {
        name: value for name, value in params["identity"].items() if name != "turnId"
    } == FIVE_DIM_IDENTITY, "身份其余各维原样搬过去，页面不自己补也不自己删"


def test_the_turn_on_the_criterion_row_wins_over_the_identitys_own_turn():
    """注入的身份里也带着一个 `turnId` 时，**判据行那个**才算数。

    那个 `turn:attest` 是别的一次回合：拿它顶替，人的核对就被记到一次没判过这条判据的
    回合上了。所以这里断言线路上走的是行上的回合，不是注入那份身份自带的。
    """
    assert FULL_IDENTITY["turnId"] != JUDGED_TURN, "两个回合必须是不同的值，否则这条没意义"
    page, connection = attest_page(
        attest_listing(turn=JUDGED_TURN),
        identity=FULL_IDENTITY,
        reply={"accepted": True, "status": "waiting_user"},
    )
    assert page.attest("goal:one", MANUAL_ID, "核过：数字一致") is True
    sent = attest_sent(connection)
    assert len(sent) == 1
    assert sent[0]["identity"]["turnId"] == JUDGED_TURN


def test_a_missing_identity_dimension_is_named_and_nothing_is_sent():
    """身份缺哪一维就点哪一维的名字——只说"缺 identity"等于让用户自己去猜。"""
    for gap in ("profileId", "instanceId", "backendId", "sessionId", "branchId",
                "instanceEpoch"):
        identity = dict(FIVE_DIM_IDENTITY)
        identity.pop(gap)
        page, connection = attest_page(
            attest_listing(turn=JUDGED_TURN), identity=identity
        )
        target = page.attest_targets("goal:one")[0]
        assert "identity" in target.missing, gap
        text = target.missing_text()
        assert "现在还不能核对" in text, gap
        assert f"缺 identity 里的 {gap}" in text, f"{gap} 缺了就要点名它：{text!r}"
        assert page.attest("goal:one", MANUAL_ID, "核过") is False
        assert attest_sent(connection) == [], f"{gap} 缺了就不许发"


def test_a_malformed_identity_dimension_is_named_too():
    """"缺"是"这一维拿不出合格的值"：空白串与错形状的点名方式与缺席一致。"""
    for bad in ("", "   ", 3, None, "profile local"):
        identity = dict(FIVE_DIM_IDENTITY)
        identity["branchId"] = bad
        page, connection = attest_page(
            attest_listing(turn=JUDGED_TURN), identity=identity
        )
        target = page.attest_targets("goal:one")[0]
        assert "缺 identity 里的 branchId" in target.missing_text(), bad
        assert page.attest("goal:one", MANUAL_ID, "核过") is False
        assert attest_sent(connection) == []


def test_the_attest_row_says_which_attempt_of_which_turn_you_are_attesting():
    """界面必须说清"你核对的是哪一次尝试"，否则用户以为核对的是现在这个状态。"""
    page, _connection = attest_page(
        attest_listing(turn=JUDGED_TURN), identity=FIVE_DIM_IDENTITY
    )
    text = page.attest_targets("goal:one")[0].params_text()
    assert "attempt 2" in text
    assert f"turnId {JUDGED_TURN}" in text, "回合要摊出来，不能只写一个 attempt"
    assert "第 2 次尝试" in text and "回合" in text
    assert "不是现在这个状态" in text, "不许让用户以为核对的是此刻的状态"


def test_the_card_draws_which_attempt_the_button_will_cover(qt_app):
    from PySide6.QtWidgets import QLabel

    page, _connection = attest_page(
        attest_listing(turn=JUDGED_TURN), identity=FIVE_DIM_IDENTITY
    )
    widget = goal_page.GoalWidget(page)
    params_text = widget.widget.findChildren(QLabel, goal_page.ATTEST_PARAMS_OBJECT_NAME)[0].text()
    assert "第 2 次尝试" in params_text
    assert JUDGED_TURN in params_text
    assert "不是现在这个状态" in params_text
    widget.widget.deleteLater()


def test_a_row_without_a_turn_is_still_refused_even_though_the_identity_has_one():
    """反过来也要守住：行上没有回合时，注入那份身份自带的回合也**不许**顶上去。

    `attempt` 与 `turnId` 是引擎在同一次判定里写下的两个事实（`uncovered_facts` 用同一行
    证据算出来）。行上只剩 `attempt` 说明那次尝试的回合不可知，此时拿身份的回合补位，
    记下的就是一次说不清是谁判的核对。
    """
    page, connection = attest_page(
        attest_listing(turn=None), identity=FULL_IDENTITY
    )
    target = page.attest_targets("goal:one")[0]
    assert "turnId" in target.missing
    assert page.attest("goal:one", MANUAL_ID, "核过") is False
    assert attest_sent(connection) == []


def test_the_button_on_a_wired_card_sends_the_row_turn_when_clicked(qt_app):
    """界面这一侧的同一条验收：说明框能写、按钮能按、按下去只发一次。"""
    from PySide6.QtWidgets import QLineEdit, QPushButton

    page, connection = attest_page(
        attest_listing(turn=JUDGED_TURN),
        identity=FIVE_DIM_IDENTITY,
        reply={"accepted": True, "status": "waiting_user"},
    )
    widget = goal_page.GoalWidget(page)
    note = widget.widget.findChildren(QLineEdit, goal_page.ATTEST_NOTE_OBJECT_NAME)[0]
    assert note.isEnabled() is True, "四个事实齐了，说明框必须能写"
    button = widget.widget.findChildren(QPushButton, goal_page.ATTEST_BUTTON_OBJECT_NAME)[0]
    assert button.isEnabled() is False, "还没写说明就不许按"
    note.setText("报告第 3 节和源表逐行核过")
    assert button.isEnabled() is True
    button.click()
    qt_app.processEvents()
    sent = attest_sent(connection)
    assert len(sent) == 1, "按下去必须真的发一次"
    assert sent[0]["identity"]["turnId"] == JUDGED_TURN
    assert sent[0]["attempt"] == 2
    widget.widget.deleteLater()


# ---------------------------------------------------------------------------
# 三类判据：命令 / 产物 / 评分规则（W61）
#
# 这一批补的是「这算不算做完」能被用户表达的那三种。字段**逐字**照 Rust 侧
# （`goals/acceptance.rs` 的 `validate`、`goals/service.rs` 的 `evaluate_artifact` /
# `evaluate_rubric`）来，页面不发明第五种写法：
#
#   artifact → evidence {path, expect{exists|sha256|sizeMin}}
#   rubric   → evidence {rubricRef, judgeRef, rubricSha}
#
# `rubric` 的 judge 是**宿主注册**的进程（`<store>/goal-judges.json`，形状见
# `goals/process_judge.rs`）。没注册就必须当场说不可用 + 下一步，不许建完之后由引擎
# 记一条 `judge_unavailable` 了事。
# ---------------------------------------------------------------------------

#: 宿主注册表里的一条真形状（`process_judge.rs` 的 `ProcessRubricJudge`：`command` 首项
#: 必须是**绝对路径**，`timeoutMs` ≤ 120000，`maxOutputBytes` ≤ 1048576）。
JUDGE_REF = "judge:independent"


def _judge_spec():
    executable = "C:/Windows/System32/cmd.exe" if sys.platform == "win32" else "/bin/sh"
    return {"command": [executable, "/c" if sys.platform == "win32" else "-c", "exit 0"],
            "timeoutMs": 5000, "maxOutputBytes": 4096}


def _store_with_judges(tmp_path, *refs):
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    (store / goal_criteria.JUDGE_REGISTRY_NAME).write_text(
        json.dumps({ref: _judge_spec() for ref in refs}), encoding="utf-8"
    )
    return store


def _create_params(connection):
    return next(params for name, params in connection.calls if name == "goal.create")


def test_an_artifact_criterion_carries_the_path_and_the_expectations_rust_reads():
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.create", lambda _p: True): {"accepted": True, "goalId": "goal:one"},
        }
    )
    page = goal_page.GoalPage(connection).load()
    artifact = goal_criteria.artifact_evidence(
        "out/report.md", exists=True, sha256=GOOD_DIGEST, size_min=2048
    )
    assert page.create("把报告写完", artifact=artifact) is True
    criterion = _create_params(connection)["acceptance"]["criteria"][0]
    assert criterion["kind"] == "artifact"
    assert criterion["independence"] == "machine"
    assert criterion["required"] is True
    assert criterion["statement"], "判据要有一句人话，否则卡片上只剩一个 id"
    assert criterion["evidence"] == {
        "path": "out/report.md",
        "expect": {"exists": True, "sha256": GOOD_DIGEST, "sizeMin": 2048},
    }, "三个期望键就是 service.rs 认的那三个，多一个都会被拒"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"path": ""},
        {"path": "out/report.md", "exists": False},
        {"path": "out/report.md", "sha256": "deadbeef"},
        {"path": "out/report.md", "size_min": -1},
    ],
)
def test_an_artifact_expectation_the_engine_would_refuse_is_refused_here(kwargs):
    with pytest.raises(goal_criteria.CriteriaError):
        goal_criteria.artifact_evidence(**kwargs)


def test_an_artifact_expectation_that_asks_for_nothing_is_refused():
    """`expect` 空对象在 Rust 侧就是 `invalid artifact expectations`——别让它出门。"""
    with pytest.raises(goal_criteria.CriteriaError):
        goal_criteria.artifact_evidence("out/report.md", exists=False)


def test_a_registered_judge_lets_a_rubric_criterion_be_expressed(tmp_path):
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.create", lambda _p: True): {"accepted": True, "goalId": "goal:one"},
        }
    )
    page = goal_page.GoalPage(connection, judge_registry=store).load()
    rubric = goal_criteria.rubric_evidence(JUDGE_REF, GOOD_DIGEST)
    assert page.create("把报告写完", rubric=rubric) is True
    criterion = _create_params(connection)["acceptance"]["criteria"][0]
    assert criterion["kind"] == "rubric"
    assert criterion["independence"] == "machine"
    assert criterion["evidence"] == {
        "rubricRef": GOOD_DIGEST,
        "judgeRef": JUDGE_REF,
        # store 是内容寻址：ref 的摘要是 sha256 的字节摘要，两个值必然同一个。
        "rubricSha": GOOD_DIGEST,
    }


def test_an_unregistered_judge_is_refused_before_anything_is_sent(tmp_path):
    """没注册 = 不可用，而且**一个字都不发**：建完再让引擎记 judge_unavailable 是静默失败。"""
    store = _store_with_judges(tmp_path)  # 注册表存在，但一条都没注册
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection, judge_registry=store).load()
    rubric = goal_criteria.rubric_evidence(JUDGE_REF, GOOD_DIGEST)
    assert page.create("把报告写完", rubric=rubric) is False
    assert "goal.create" not in connection.methods(), "判不了就不许建，否则用户以为它算得出来"
    reason = page.last_reason()
    assert "不可用" in reason
    assert JUDGE_REF in reason, "哪一条 judge 没注册要具名"
    assert goal_criteria.JUDGE_REGISTRY_NAME in reason, "下一步要写出文件在哪"
    assert "command" in reason, "下一步要写出那一条的形状"


def test_a_registry_that_cannot_be_read_is_not_an_empty_registry(tmp_path):
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection, judge_registry=tmp_path / "nope").load()
    status = page.judge_availability(JUDGE_REF)
    assert status.registered is False
    reason = page.create(
        "把报告写完", rubric=goal_criteria.rubric_evidence(JUDGE_REF, GOOD_DIGEST)
    )
    assert reason is False
    assert "goal.create" not in connection.methods()
    assert "不可用" in page.last_reason() and "读不到" in page.last_reason()


def test_a_registered_but_unrunnable_judge_is_not_counted_as_registered(tmp_path):
    """登记了但跑不起来（相对路径/超界额度）与没登记是两件事，都不能算「能用」。"""
    store = tmp_path / "store"
    store.mkdir()
    broken = dict(_judge_spec(), command=["judge.exe"])
    (store / goal_criteria.JUDGE_REGISTRY_NAME).write_text(
        json.dumps({JUDGE_REF: broken}), encoding="utf-8"
    )
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection, judge_registry=store).load()
    status = page.judge_availability(JUDGE_REF)
    assert status.registered is False
    assert "绝对路径" in status.detail, "跑不起来的原因要说具体（process_judge.rs 的那条判据）"


def test_a_rubric_reference_that_is_not_a_digest_is_refused_here():
    """`rubricSha` 对不上就是 `rubricSha does not match rubricRef bytes` —— 永远判不过。"""
    with pytest.raises(goal_criteria.CriteriaError):
        goal_criteria.rubric_evidence(JUDGE_REF, "rubric:one")


def _criteria_listing(*criteria, evidence=(), judge_evidence=None):
    rows = list(criteria)
    payload = card(
        acceptance={"mode": "all", "criteria": rows},
        uncovered=[row["id"] for row in rows],
        evidence=list(evidence),
    )
    return {"kind": "goal.list", "goals": [payload]}


def artifact_row(**overrides):
    evidence = {"path": "out/report.md", "expect": {"exists": True, "sizeMin": 2048}}
    evidence.update(overrides.pop("evidence", {}))
    payload = {
        "id": "artifact:acceptance",
        "statement": "产物 out/report.md 满足声明的那几条期望",
        "required": True,
        "kind": "artifact",
        "evidence": evidence,
        "independence": "machine",
    }
    payload.update(overrides)
    return payload


def rubric_row(**overrides):
    payload = {
        "id": "rubric:acceptance",
        "statement": "评分规则 judge:independent 判过那份 rubric",
        "required": True,
        "kind": "rubric",
        "evidence": {"rubricRef": GOOD_DIGEST, "judgeRef": JUDGE_REF, "rubricSha": GOOD_DIGEST},
        "independence": "machine",
    }
    payload.update(overrides)
    return payload


def test_the_artifact_section_creates_the_criterion_the_engine_checks(qt_app, tmp_path):
    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): empty_list(),
            ("goal.create", lambda _p: True): {"accepted": True, "goalId": "goal:one"},
        }
    )
    page = goal_page.GoalPage(connection, judge_registry=_store_with_judges(tmp_path))
    widget = goal_page.GoalWidget(page)
    widget.objective.setText("把报告写完")
    widget.artifact_toggle.setChecked(True)
    widget.artifact_path.setText("out/report.md")
    widget.artifact_size.setText("2048")
    widget.continue_button.click()
    assert "按产物校验" in widget.confirmation.text(), "确认这一步要把这一档说的是什么摊开"
    _run_confirm(widget, qt_app)
    criterion = _create_params(connection)["acceptance"]["criteria"][0]
    assert criterion["kind"] == "artifact"
    assert criterion["evidence"]["path"] == "out/report.md"
    assert criterion["evidence"]["expect"] == {"exists": True, "sizeMin": 2048}
    widget.widget.deleteLater()


def test_a_rubric_without_a_registered_judge_says_unavailable_and_cannot_be_confirmed(
    qt_app, tmp_path
):
    from PySide6.QtWidgets import QLabel

    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection, judge_registry=_store_with_judges(tmp_path))
    widget = goal_page.GoalWidget(page)
    widget.objective.setText("把报告写完")
    widget.rubric_toggle.setChecked(True)
    widget.rubric_text.setPlainText("报告要有结论")
    qt_app.processEvents()
    state = widget.widget.findChildren(QLabel, goal_page.RUBRIC_STATE_OBJECT_NAME)[0]
    assert "不可用" in state.text(), f"没注册就必须当场说不可用：{state.text()!r}"
    assert goal_criteria.JUDGE_REGISTRY_NAME in state.text()
    widget.continue_button.click()
    assert widget.confirm_button.isEnabled() is False, "判不了的一条判据不许被确认"
    assert "不可用" in widget.confirmation.text()
    assert "goal.create" not in connection.methods()
    widget.widget.deleteLater()


def test_a_registered_judge_makes_the_rubric_row_say_where_it_came_from(qt_app, tmp_path):
    from PySide6.QtWidgets import QLabel

    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection, judge_registry=_store_with_judges(tmp_path, JUDGE_REF))
    widget = goal_page.GoalWidget(page)
    widget.rubric_toggle.setChecked(True)
    qt_app.processEvents()
    state = widget.widget.findChildren(QLabel, goal_page.RUBRIC_STATE_OBJECT_NAME)[0]
    assert JUDGE_REF in state.text()
    assert "不可用" not in state.text()
    assert goal_criteria.JUDGE_REGISTRY_NAME in state.text(), "要说清这份登记是从哪读到的"
    widget.widget.deleteLater()


def test_the_card_draws_the_artifact_row_and_reuses_the_w58_scope_sentence(qt_app, tmp_path):
    from PySide6.QtWidgets import QLabel

    from pet.assistant import harness_lane

    connection = FakeConnection(
        {
            ("goal.list", lambda _p: True): _criteria_listing(
                artifact_row(),
                evidence=[{"criterionId": "artifact:acceptance", "passed": True,
                           "evidenceRef": GOOD_DIGEST, "goalRevision": 2, "attempt": 1,
                           "independence": "machine"}],
            )
        }
    )
    page = goal_page.GoalPage(connection, judge_registry=_store_with_judges(tmp_path)).load()
    widget = goal_page.GoalWidget(page)
    rows = widget.widget.findChildren(QLabel, goal_page.CARD_ARTIFACT_OBJECT_NAME)
    assert len(rows) == 1, "产物判据要有一行，否则用户看不出这一条到底查什么"
    text = rows[0].text()
    assert "按产物校验" in text and "out/report.md" in text
    assert harness_lane.ARTIFACT_SCOPE_TEXT in text, (
        "产物档的措辞只许有一份：这一行要用 W58 那一句，不许另写一句近义话"
    )
    widget.widget.deleteLater()


def test_the_card_names_the_unregistered_judge_on_the_rubric_row(qt_app, tmp_path):
    from PySide6.QtWidgets import QLabel

    connection = FakeConnection(
        {("goal.list", lambda _p: True): _criteria_listing(rubric_row())}
    )
    page = goal_page.GoalPage(connection, judge_registry=_store_with_judges(tmp_path)).load()
    widget = goal_page.GoalWidget(page)
    rows = widget.widget.findChildren(QLabel, goal_page.CARD_RUBRIC_OBJECT_NAME)
    assert len(rows) == 1
    text = rows[0].text()
    assert "按评分规则" in text and JUDGE_REF in text
    assert "不可用" in text, "已经建好的那条判据判不了，卡片上也必须说出来"
    assert goal_criteria.JUDGE_REGISTRY_NAME in text
    widget.widget.deleteLater()


def test_the_card_says_which_judge_a_rubric_was_pinned_to(qt_app, tmp_path):
    from PySide6.QtWidgets import QLabel

    connection = FakeConnection(
        {("goal.list", lambda _p: True): _criteria_listing(rubric_row())}
    )
    page = goal_page.GoalPage(
        connection, judge_registry=_store_with_judges(tmp_path, JUDGE_REF)
    ).load()
    widget = goal_page.GoalWidget(page)
    text = widget.widget.findChildren(QLabel, goal_page.CARD_RUBRIC_OBJECT_NAME)[0].text()
    assert JUDGE_REF in text and GOOD_DIGEST in text
    assert "不可用" not in text
    widget.widget.deleteLater()


def test_nothing_the_new_criteria_copy_claims_verified_or_complete(tmp_path):
    from pet.assistant import goal_attest

    store = _store_with_judges(tmp_path)
    missing = goal_criteria.host_judges(store)
    texts = [
        goal_criteria.ARTIFACT_MEANING,
        goal_criteria.artifact_statement(goal_criteria.artifact_evidence("out/report.md")),
        goal_criteria.rubric_statement(goal_criteria.rubric_evidence(JUDGE_REF, GOOD_DIGEST)),
        missing.status(JUDGE_REF).caption(),
        goal_criteria.host_judges(None).status(JUDGE_REF).caption(),
        goal_criteria.artifact_scope_text(),
    ]
    for text in texts:
        for claim in goal_attest.FORBIDDEN_CLAIMS:
            assert claim not in text, f"判据文案不许说「{claim}」：{text!r}"


def test_the_widget_finds_the_hosts_judge_registry_through_the_window(qt_app, tmp_path):
    """宿主注册表在 `<config.dir>/harness/store/` 下（`harness_session.harness_root`）。

    那扇窗只把 config 挂在 `_config` 上、面板余量 0，页面拿不到参数——所以沿控件树问，
    与 `ai_settings_entry.host_of` 认 `_config_link` / `_harness_lane` 同一套办法。这条
    用例钉的是"生产路径上真能读到"，不是"注入的时候能读到"。
    """
    from PySide6.QtWidgets import QLabel, QWidget

    store = tmp_path / "harness" / "store"
    store.mkdir(parents=True)
    (store / goal_criteria.JUDGE_REGISTRY_NAME).write_text(
        json.dumps({JUDGE_REF: _judge_spec()}), encoding="utf-8"
    )

    class Host(QWidget):
        def __init__(self):
            super().__init__()
            # 与真 config 同形：读得到 `.dir`，`assistant_harness_root` 没配（走默认位置）。
            self._config = types.SimpleNamespace(dir=str(tmp_path))

    host = Host()
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    widget = goal_page.GoalWidget(goal_page.GoalPage(connection), host)
    widget.rubric_toggle.setChecked(True)
    qt_app.processEvents()
    state = widget.widget.findChildren(QLabel, goal_page.RUBRIC_STATE_OBJECT_NAME)[0]
    assert JUDGE_REF in state.text(), f"沿控件树没读到宿主注册表：{state.text()!r}"
    assert "不可用" not in state.text()
    widget.widget.deleteLater()
    host.deleteLater()


# ---------------------------------------------------------------------------
# W69-F1：评分规则从零写 —— 文本进来，ref 回去
#
# W61 那一档要的是 `rubricRef`：store 里**已经存在**的 blob 的摘要。而产品侧没有写 blob
# 的口子（`ipc/1` 只有 `blob.read`），用户手上不可能有一个摘要 ⇒ 「配一条评分规则」走不完。
# 现在这一档收的是**人写的文本**（`{judgeRef, rubricText}`），由 `goal.create` 落成内容
# 寻址的 blob 并回填 `rubricRef`/`rubricSha`
# （`crates/pet-harness/src/goals/rubric_text.rs`，一次往返，不给产品一个通用写入口）。
#
# 三条口径：
#   * 文本的**字节**就是地址：同一份文本两次是同一个 ref（幂等），所以 `rubricSha` 不由
#     用户填，也不由页面推 —— 它是服务端落盘时那一次落地的地址。
#   * 写一个内容寻址的 blob 要**说得清是谁在写**：服务端要求 `identity`，这一页从注入点
#     取（与「我已核对」同一份，见 `goal_attest.connection_identity`）。缺哪一维就当场说
#     缺哪一维，一个字节都不发。
#   * 上限与可打印字符的判据**只有一份**，在 Rust 侧；页面不复制一份阈值，引擎拒的那句话
#     原样带回给人看。
# ---------------------------------------------------------------------------

#: 落盘之后服务端回填的地址（`put_blob` 的 digest）。
RESOLVED_REF = "sha256:" + "b" * 64


def _rubric_receipt():
    """建好之后那张卡：评分规则判据已经钉住了服务端存下的那份。"""
    return {
        "accepted": True,
        "goalId": "goal:one",
        "acceptance": {"mode": "all", "criteria": [{
            "id": "rubric:acceptance",
            "statement": "独立评分规则判过",
            "required": True,
            "kind": "rubric",
            "evidence": {"judgeRef": JUDGE_REF, "rubricRef": RESOLVED_REF,
                         "rubricSha": RESOLVED_REF},
            "independence": "machine",
        }]},
    }


def _rubric_page(connection, store, *, identity=FIVE_DIM_IDENTITY):
    return goal_page.GoalPage(
        connection, judge_registry=store, attest_identity=identity
    ).load()


def test_a_rubric_written_as_text_travels_as_text_and_names_who_is_writing_it(tmp_path):
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({
        ("goal.list", lambda _p: True): empty_list(),
        ("goal.create", lambda _p: True): _rubric_receipt(),
        ("goal.submitWindow", lambda _p: True): {"accepted": True, "delivery": "accepted"},
    })
    page = _rubric_page(connection, store)
    rule = "1. 报告里有结论\n2. 结论引用了实测数字"
    assert page.create("把报告写完", rubric=goal_criteria.rubric_text_evidence(JUDGE_REF, rule))
    params = _create_params(connection)
    criterion = params["acceptance"]["criteria"][0]
    assert criterion["kind"] == "rubric"
    assert criterion["evidence"] == {"judgeRef": JUDGE_REF, "rubricText": rule}, (
        "文本原样出门（不 trim、不规范化）：地址是这段字节的摘要，改一个换行就是另一份规则"
    )
    assert "rubricSha" not in criterion["evidence"], (
        "摘要由服务端落盘时给出，页面不提前替它算一个可能对不上的"
    )
    assert params["identity"] == FIVE_DIM_IDENTITY, (
        "写内容寻址的 blob 要说清是谁在写：五维身份原样带上（没有 turnId —— 建目标不在回合里）"
    )


def test_the_reference_the_engine_landed_comes_back_to_the_person(tmp_path):
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({
        ("goal.list", lambda _p: True): empty_list(),
        ("goal.create", lambda _p: True): _rubric_receipt(),
        ("goal.submitWindow", lambda _p: True): {"accepted": True, "delivery": "accepted"},
    })
    page = _rubric_page(connection, store)
    assert page.create(
        "把报告写完", rubric=goal_criteria.rubric_text_evidence(JUDGE_REF, "报告要有结论")
    )
    assert RESOLVED_REF in page.last_reason(), (
        "「拿到 ref」这一步要在界面上看得见，否则用户不知道这份规则钉住的是哪一份："
        f"{page.last_reason()!r}"
    )


def test_a_rubric_text_without_an_identity_is_refused_before_anything_is_sent(tmp_path):
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = _rubric_page(connection, store, identity=None)
    assert page.create(
        "把报告写完", rubric=goal_criteria.rubric_text_evidence(JUDGE_REF, "报告要有结论")
    ) is False
    assert "goal.create" not in connection.methods(), "没身份就一个字节都不发"
    reason = page.last_reason()
    assert "identity" in reason and "profileId" in reason, f"缺哪一维要点名：{reason!r}"


def test_an_engine_refusal_of_the_rubric_text_reaches_the_person_verbatim(tmp_path):
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({
        ("goal.list", lambda _p: True): empty_list(),
        ("goal.create", lambda _p: True): {
            "kind": "goal.create", "accepted": False,
            "reason": "rubric_text_too_large",
            "detail": "the rubric text is 20000 bytes, over the 16384-byte ceiling "
                      "(the judge receives it as one command-line argument)",
        },
    })
    page = _rubric_page(connection, store)
    assert page.create(
        "把报告写完", rubric=goal_criteria.rubric_text_evidence(JUDGE_REF, "长规则")
    ) is False
    reason = page.last_reason()
    assert "太长" in reason, f"拒绝要说人话：{reason!r}"
    assert "16384" in reason, (
        "上限的数字只有 Rust 侧那一份（`rubric_text.rs`），页面不许自己写一个；"
        f"引擎原话要原样带回：{reason!r}"
    )


def test_a_rubric_text_that_is_only_whitespace_never_leaves_the_page():
    with pytest.raises(goal_criteria.CriteriaError):
        goal_criteria.rubric_text_evidence(JUDGE_REF, "  \n\t ")


def test_a_rubric_that_pins_an_existing_reference_carries_no_identity(tmp_path):
    """旧形状（ref + sha）不加身份：W61 的客户端不受影响。"""
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({
        ("goal.list", lambda _p: True): empty_list(),
        ("goal.create", lambda _p: True): _rubric_receipt(),
        ("goal.submitWindow", lambda _p: True): {"accepted": True, "delivery": "accepted"},
    })
    page = _rubric_page(connection, store, identity=None)
    assert page.create("把报告写完", rubric=goal_criteria.rubric_evidence(JUDGE_REF, GOOD_DIGEST))
    params = _create_params(connection)
    assert "identity" not in params, "只有写文本才需要身份；钉已有 ref 的路径逐字节不变"
    assert params["acceptance"]["criteria"][0]["evidence"]["rubricRef"] == GOOD_DIGEST


def test_the_rubric_section_creates_a_criterion_from_the_rule_the_person_typed(qt_app, tmp_path):
    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({
        ("goal.list", lambda _p: True): empty_list(),
        ("goal.create", lambda _p: True): _rubric_receipt(),
        ("goal.submitWindow", lambda _p: True): {"accepted": True, "delivery": "accepted"},
    })
    page = goal_page.GoalPage(
        connection, judge_registry=store, attest_identity=FIVE_DIM_IDENTITY
    )
    widget = goal_page.GoalWidget(page)
    widget.objective.setText("把报告写完")
    widget.rubric_toggle.setChecked(True)
    widget.rubric_text.setPlainText("报告要有结论，并给出复现命令")
    qt_app.processEvents()
    widget.continue_button.click()
    assert "按评分规则" in widget.confirmation.text()
    assert widget.confirm_button.isEnabled() is True
    _run_confirm(widget, qt_app)
    criterion = _create_params(connection)["acceptance"]["criteria"][0]
    assert criterion["evidence"] == {
        "judgeRef": JUDGE_REF, "rubricText": "报告要有结论，并给出复现命令"
    }
    widget.widget.deleteLater()


def test_the_rubric_section_says_which_identity_is_missing_and_cannot_be_confirmed(
    qt_app, tmp_path
):
    from PySide6.QtWidgets import QLabel

    store = _store_with_judges(tmp_path, JUDGE_REF)
    connection = FakeConnection({("goal.list", lambda _p: True): empty_list()})
    page = goal_page.GoalPage(connection, judge_registry=store, attest_identity=None)
    widget = goal_page.GoalWidget(page)
    widget.objective.setText("把报告写完")
    widget.rubric_toggle.setChecked(True)
    widget.rubric_text.setPlainText("报告要有结论")
    qt_app.processEvents()
    widget.continue_button.click()
    assert widget.confirm_button.isEnabled() is False, "写不了的规则不许被确认"
    text = widget.confirmation.text()
    assert "identity" in text and "profileId" in text, f"缺哪一维要点名：{text!r}"
    state = widget.widget.findChildren(QLabel, goal_page.RUBRIC_STATE_OBJECT_NAME)[0]
    assert "不可用" not in state.text(), (
        "judge 是注册过的：这一句说的是缺身份，不是把 judge 说成不可用（两件事不许混）"
    )
    assert "goal.create" not in connection.methods()
    widget.widget.deleteLater()
