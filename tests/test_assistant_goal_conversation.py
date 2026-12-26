from copy import deepcopy
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from pet.assistant.ai_settings_entry import attest_identity_source
from pet.assistant.harness_session import session_token

GOAL = "goal:conversation"
OBJECTIVE = "把 <财务简报> 交到我手上"
MANUAL = "manual:figures"
WAIT = "第 3 节需要人工确认"
MANUAL_STATEMENT = "第 3 节数字与原表一致"
KINDS = ("check", "artifact", "rubric", "manual")


class GoalConnection:
    def __init__(self):
        self.calls = []
        self.goals = [{
            "goalId": GOAL, "objective": OBJECTIVE, "status": "waiting_user",
            "storedRevision": 2, "nextAction": WAIT,
            "workspaceDigest": "sha256:" + "a" * 64,
            "acceptance": {"criteria": [
                {"id": kind, "kind": kind, "statement": kind}
                for kind in KINDS[:-1]
            ] + [{
                "id": MANUAL, "kind": "manual", "statement": MANUAL_STATEMENT,
                "turnId": "turn:judged", "attempt": 2,
            }]},
            "evidence": [{"criterionId": MANUAL, "passed": True, "independence": "machine"}],
            "uncovered": [MANUAL],
        }]
        self.hello = SimpleNamespace(profile_id="profile:test", instance_id="instance:test",
                                     instance_epoch=1)

    def client(self):
        return self

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "goal.list":
            assert params == {}
            return {"goals": deepcopy(self.goals)}
        goal = self.goals[0]
        if method == "goal.attestManual":
            goal["evidence"].append({"criterionId": MANUAL, "passed": True,
                                     "independence": "user_attested",
                                     "evidenceRef": "sha256:" + "b" * 64})
            goal.update(status="paused", storedRevision=3, uncovered=[])
            return {"accepted": True, "status": "waiting_user"}
        if method in {"goal.pause", "goal.resume"}:
            assert params["expectedRevision"] == goal["storedRevision"]
            if method == "goal.resume":
                # 与引擎同一口径：budgetAdd 从 max(当前上限, 已花费) 往上加，
                # budget 里的绝对值为准（null = 撤掉这一档）。
                budget = goal.setdefault("budget", {})
                spent = goal.get("budgetSpent") or {}
                for wire, add_key, spent_key in (
                        ("maxContinuations", "addContinuations", "continuations"),
                        ("maxWorkRequests", "addWorkRequests", "workRequests"),
                        ("maxActiveMs", "addActiveMs", "activeMs")):
                    absolute = (params.get("budget") or {}).get(wire, ...)
                    if absolute is not ...:
                        budget[wire] = absolute
                    addition = (params.get("budgetAdd") or {}).get(add_key)
                    if addition:
                        base = max(int(budget.get(wire) or 0), int(spent.get(spent_key) or 0))
                        budget[wire] = base + int(addition)
            goal.update(status="paused" if method == "goal.pause" else "active",
                        storedRevision=goal["storedRevision"] + 1)
            return {"accepted": True}
        raise AssertionError(method)


class Owner:
    _harness_lane = object()
    session = "session:old"

    def current_session_id(self):
        return self.session


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _model(connection, owner):
    from pet.assistant.goal_conversation import GoalConversation

    return GoalConversation(connection, attest_identity=attest_identity_source(owner, connection))


def _visible_buttons(widget, text=None):
    return [button for button in widget.findChildren(QPushButton)
            if button.isVisible() and (text is None or button.text() == text)]


def _button(widget, text):
    """屏上**真的可见**的那个按钮。

    只按文字找会把默认折叠的判据区里的控件也找出来并点下去：那种点击在用户那里
    不存在，而"屏上没有这个入口"的断言会被一个看不见的控件带着一起假绿。
    """
    buttons = _visible_buttons(widget, text)
    assert buttons, (f"屏上没有可见的「{text}」按钮；"
                     f"可见按钮：{[button.text() for button in _visible_buttons(widget)]}")
    return buttons[0]


def _live_budget_action(widget):
    """当前可见那一行的 (金额输入框, 加预算按钮)。

    `_render` 重建行时先 hide + deleteLater 旧行；DeferredDelete 尚未派发时旧输入框
    仍挂在对象树上，`findChild()` 会先拿到它。把金额填进旧框、再点可见的新按钮，
    新按钮仍是禁用的——Qt 会把这次点击静默丢掉。两个控件必须取自同一个可见动作行。
    """
    editors = [edit for edit in widget.findChildren(QLineEdit, "assistant-goal-budget-add")
               if edit.isVisible()]
    assert len(editors) == 1, f"应当只有一个可见的加预算输入框，实为 {len(editors)}"
    editor = editors[0]
    holder = editor.parentWidget()
    assert holder is not None, "加预算输入框没有自己的动作行"
    return editor, _button(holder, "加预算并继续")


def _texts(widget):
    return [label.text() for label in widget.findChildren(QLabel) if label.isVisible()]


def _wait_for_update(widget, action):
    updated = QSignalSpy(widget.updated)
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    widget.updated.connect(loop.quit)
    try:
        action()
        if not updated.count():
            timer.start(5000)
            loop.exec()
        assert updated.count()
    finally:
        widget.updated.disconnect(loop.quit)


def test_goal_copy_is_consistent_and_manual_reason_is_localized(app):
    """纯视图单元测试：直接构造 `ConversationGoal` 的形状，**不经过**目标投影。

    它守的是 `_GoalRow` 拿到一句等待原因时怎么本地化、几种状态标题会不会互相矛盾。
    同一条标题规则经过真实投影的那一半由
    `test_status_titles_are_the_same_when_the_card_comes_from_the_projection` 守。
    """
    expected = {
        "active": ("未在运行，可继续", ("正在推进", "已暂停", "等你回答", "卡住了")),
        "waiting_user": ("等你核对", ("正在推进",)),
        "waiting_review": ("待你验收", ("正在推进", "已暂停", "已完成")),
        "paused": ("已暂停", ("正在推进",)),
        "blocked": ("被阻塞", ("正在推进",)),
        "completed": ("目标已完成", ("正在推进",)),
    }
    from pet.assistant.goal_conversation_card import _GoalRow

    for status, (title, conflicts) in expected.items():
        goal = SimpleNamespace(status=status, objective=OBJECTIVE, goal_id=GOAL,
                               status_text=status, progress_text="进度", waiting_reason=(
                                   "你已选择人工核对，这一项等你签认；也可以改成机器命令自动核验。"
                               ), criteria=(), needs_attestation=True)
        row = _GoalRow(goal, lambda *args: None)
        row.show()
        try:
            texts = _texts(row)
            assert any(text.startswith(f"{title}：") for text in texts)
            assert not any(any(conflict in text for conflict in conflicts) for text in texts)
            assert not any("manual acceptance" in text for text in texts)
            assert any("你已选择人工核对" in text and "机器命令" in text for text in texts)
        finally:
            row.close()


@pytest.mark.parametrize("status,title", [
    ("active", "未在运行，可继续"),
    ("waiting_user", "等你核对"),
    ("waiting_review", "待你验收"),
    ("paused", "已暂停"),
    ("blocked", "被阻塞"),
    ("completed", "目标已完成"),
])
def test_status_titles_are_the_same_when_the_card_comes_from_the_projection(app, status, title):
    """投影 → 卡片：状态标题不是靠手工拼一个 `ConversationGoal` 才成立的。

    手工构造能绕过 `cards()` 的状态过滤、`needs_attestation` 的判定与等待原因的
    本地化；这一条从 `GoalConnection` 走 `GoalConversation.load()`，再交给真实的
    `_GoalRow`，证的是产品投影到卡片的同一条链。
    """
    from pet.assistant.goal_conversation_card import _GoalRow

    connection, owner = GoalConnection(), Owner()
    connection.goals[0].update(status=status,
                               consumedTurns=1 if status == "completed" else 0)
    card = _model(connection, owner).load().cards()[0]
    assert card.status == status
    row = _GoalRow(card, lambda *_args: None)
    row.show()
    try:
        assert any(text.startswith(f"{title}：") for text in _texts(row)), _texts(row)
    finally:
        row.close()


def test_waiting_for_an_answer_is_not_worded_as_an_attestation(app):
    """`waiting_user` 的两种等待不是一件事（审计 P4）。

    有未覆盖的人工判据 → 「等你核对」；没有 → 引擎在等一句回答（`ask_user`），
    标题必须是「等你回答」。改前两种情况都写「等你核对」，而原因行写着
    「目标需要你回答后才能推进。」——同一张卡把人引去做签认。
    """
    from pet.assistant.goal_conversation_card import _GoalRow

    connection, owner = GoalConnection(), Owner()
    connection.goals[0].update(
        status="waiting_user", uncovered=[],
        nextAction="wait for the user's answer; nobody was attached to answer this turn",
        acceptance={"criteria": [{"id": "check:a", "kind": "check", "statement": "命令通过"}]},
        evidence=[])
    card = _model(connection, owner).load().cards()[0]
    assert card.needs_attestation is False
    row = _GoalRow(card, lambda *_: None)
    row.show()
    try:
        texts = _texts(row)
        assert any(text.startswith("等你回答：") for text in texts), texts
        assert not any(text.startswith("等你核对：") for text in texts), texts
        assert any("需要你回答" in text for text in texts), texts
    finally:
        row.close()


@pytest.mark.parametrize('objective', ['补完 quarter-report.md', '删除所有旧照片'])
def test_model_goal_shows_its_recorded_request(app, tmp_path, objective):
    import json
    import sqlite3
    from contextlib import closing

    from pet.assistant.goal_conversation_card import _GoalRow

    quote = '请持续把季度报告补完，直到 quarter-report.md 有概况、风险、下一步。'
    connection = GoalConnection()
    connection.store_root = tmp_path
    connection.goals[0].update(
        objective=objective, goalId='goal:model-example', consumedTurns=0,
        budgetSpent={'continuations': 1})
    with closing(sqlite3.connect(tmp_path / 'harness.sqlite3')) as db, db:
        db.execute('CREATE TABLE harness_goal (goal_id TEXT, revision INTEGER, document TEXT)')
        db.execute('INSERT INTO harness_goal VALUES (?, ?, ?)',
                   ('goal:model-example', 2, json.dumps({'basis': quote})))
    goal = _model(connection, Owner()).load().cards()[0]
    row = _GoalRow(goal, lambda *_: None)
    row.show()
    try:
        assert goal.source_quote == quote
        assert goal.consumed_turns == 0
        assert '已安排继续 1 次 · 已进行 0 轮' in _texts(row)
        assert '数字按引擎记录显示' not in _texts(row)
        assert f'用户原话：{quote}' in _texts(row)
        assert f'模型拟定目标：{objective}' in _texts(row)
    finally:
        row.close()


def test_an_uncovered_manual_criterion_still_says_attestation_is_due(app):
    connection, owner = GoalConnection(), Owner()
    card = _model(connection, owner).load().cards()[0]
    assert card.needs_attestation is True
    from pet.assistant.goal_conversation_card import _GoalRow

    row = _GoalRow(card, lambda *_: None)
    row.show()
    try:
        assert any(text.startswith("等你核对：") for text in _texts(row)), _texts(row)
    finally:
        row.close()


def test_manual_cannot_show_passed_before_attestation(app):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    def submit(link, goal):
        assert link is connection
        assert goal.goal_id == GOAL
        assert goal.revision == 3
        connection.goals[0].update(status="active", storedRevision=4)
        return True, ""

    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link),
                                  submit_continuation=submit)
    try:
        _wait_for_update(widget, widget.refresh)
        widget.show()
        assert f"等你核对：{OBJECTIVE}" in _texts(widget)
        assert any("等你核对" in text for text in _texts(widget))
        _button(widget, "展开判据").click()
        texts = _texts(widget)
        for kind in KINDS:
            assert any(f"[{kind}]" in text for text in texts)
        manual = next(text for text in texts if text.startswith("[manual] "))
        assert "通过" not in manual, "人工判据未签认时不能显示通过"
        assert "未核对" in manual
        owner.session = "session:current"
        widget.findChild(QLineEdit).setText("核对了原表")
        _wait_for_update(widget, _button(widget, "签认").click)
        method, params = connection.calls[-2]
        assert method == "goal.attestManual"
        assert params["identity"]["sessionId"] == session_token(owner.session)
        assert params["identity"]["turnId"] == "turn:judged"
        assert params["confirmationText"] == "核对了原表"
        assert any("已暂停" in text for text in _texts(widget))
        assert any("你已核对" in text for text in _texts(widget))
        assert "核对凭据：sha256:" + "b" * 64 in _texts(widget)
        _wait_for_update(widget, _button(widget, "继续").click)
        assert connection.calls[-1][0] == "goal.list"
        assert all(name != "goal.submitWindow" for name, _ in connection.calls)
        _wait_for_update(widget, _button(widget, "暂停").click)
        assert connection.calls[-2][0] == "goal.pause"
    finally:
        widget.close()


def test_exhausted_explicit_ceiling_offers_an_in_place_budget_action(app):
    """显式上限用完：只给「加预算并继续」，金额现填，走 goal.resume 原地恢复。"""
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    connection.goals[0].update(
        status="paused",
        nextAction="budget exceeded; inspect recorded usage before resuming",
        budget={"maxContinuations": 1, "maxWorkRequests": 2 ** 64 - 1,
                "maxActiveMs": 2 ** 64 - 1},
        budgetSpent={"continuations": 1, "workRequests": 1, "activeMs": 1_000},
    )
    submitted = []

    def submit(link, goal):
        submitted.append((goal.goal_id, goal.revision))
        return True, ""

    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link),
                                  submit_continuation=submit)
    try:
        _wait_for_update(widget, widget.refresh)
        widget.show()
        # 判据区默认折叠，而动作在**主布局**里。先钉住这个前提，再断言没有「继续」：
        # 只查 `isVisible()` 时，动作一旦被收回折叠区，断言就会因为"谁都看不见"而恒真。
        from pet.assistant.activity_dock import ActivitySection

        detail = widget.findChild(ActivitySection)
        assert detail is not None and not detail.isVisible(), "判据区应当默认折叠"
        # 只看当前活着的行：上一批行在重绘时已经 hide + deleteLater，按整棵子树找会把
        # 待删除的旧控件也算进来。
        assert not any(button.text() == "继续"
                       for row in widget._rows
                       for button in row.findChildren(QPushButton)), (
            "预算耗尽时连一个隐藏的「继续」都不该存在")
        editor = widget.findChild(QLineEdit, "assistant-goal-budget-add")
        assert editor is not None and editor.isVisible()
        assert not detail.isAncestorOf(editor), "加预算入口被收进了折叠区"
        assert editor.text() == "", "金额不许预填"
        button = _button(widget, "加预算并继续")
        assert not detail.isAncestorOf(button), "加预算按钮被收进了折叠区"
        assert not button.isEnabled(), "没填金额时不许发"
        editor.setText("2")
        assert button.isEnabled()
        _wait_for_update(widget, button.click)
        resume = [params for name, params in connection.calls if name == "goal.resume"][-1]
        assert resume["goalId"] == GOAL
        assert resume["budgetAdd"] == {"addContinuations": 2}
        assert "budget" not in resume
        assert submitted == [(GOAL, 3)]
        assert not any(button.text() == "加预算并继续"
                       for row in widget._rows
                       for button in row.findChildren(QPushButton))
    finally:
        widget.close()


def test_attested_criterion_explains_why_it_needs_reattestation(app):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    connection.goals[0]["status"] = "waiting_user"
    connection.goals[0]["evidence"].append({
        "criterionId": MANUAL, "passed": False, "independence": "user_attested",
        "evidenceRef": "sha256:" + "c" * 64,
    })
    connection.goals[0]["uncovered"] = [MANUAL]
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        assert any("待你核对" in text for text in _texts(widget))
    finally:
        widget.close()


def test_other_conversation_names_goal_ownership_and_continuation_target(app):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        assert any(text == "目标属于当前工作区，不专属某条对话。"
                   for text in _texts(widget))
        texts = _texts(widget)
        assert "点「继续」会在当前打开的对话里进行。" in texts
        assert not any(text.startswith("自动续作 ") for text in texts), texts
    finally:
        widget.close()


def test_terminal_manual_criterion_without_attestation_names_the_gap():
    connection = GoalConnection()
    connection.goals[0].update(status="completed", consumedTurns=1)
    model = _model(connection, Owner()).load()
    target, = model._page.attest_targets(GOAL)
    assert not target.attested and target.missing == ("terminal",)
    manual = model.cards()[0].criteria[-1]
    assert "你已核对" not in manual.status_text
    assert "未核对" in manual.status_text
    assert "terminal" in manual.refusal
    assert not manual.evidence_ref and not manual.waiting_for_user


def test_unbacked_attestation_does_not_count_as_confirmed():
    connection = GoalConnection()
    connection.goals[0].update(status="completed", consumedTurns=1)
    connection.goals[0]["evidence"].append({
        "criterionId": MANUAL, "passed": True, "independence": "user_attested",
    })
    manual = _model(connection, Owner()).load().cards()[0].criteria[-1]
    assert manual.status_text == "未核对"
    assert not manual.evidence_ref


def test_reopened_conversation_reads_same_workspace_goal():
    connection, owner = GoalConnection(), Owner()
    first = _model(connection, owner).load()
    connection.goals[0].update(status="completed", consumedTurns=1)
    owner.session = "session:reopened"
    second = _model(connection, owner).load()
    assert first.cards()[0].goal_id == second.cards()[0].goal_id == GOAL
    assert [name for name, _ in connection.calls] == ["goal.list", "goal.list"]


@pytest.mark.parametrize("goals", [[], [{"goalId": GOAL, "status": "completed"}]])
def test_no_active_goal_hides_whole_strip(app, goals):
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection = GoalConnection()
    owner = Owner()
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        assert not widget.isHidden()
        connection.goals = goals
        _wait_for_update(widget, widget.refresh)
        assert widget.isHidden()
    finally:
        widget.close()


@pytest.fixture
def goal_strip(app):
    from pet.assistant.activity_dock import ActivityDock
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    host = QWidget()
    dock = ActivityDock(host)
    QVBoxLayout(host).addWidget(dock)
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    dock.set_widget("goal", widget)
    host.show()
    try:
        yield connection, widget
    finally:
        host.close()


def _disconnect_goal_list(connection, monkeypatch):
    from pet.harness_client.errors import HarnessTransportClosed

    call = connection.call

    def disconnected(method, params):
        if method == "goal.list":
            raise HarnessTransportClosed("连接已断开")
        return call(method, params)

    monkeypatch.setattr(connection, "call", disconnected)


def _assert_goal_read_failure_is_visible(widget):
    notice = widget.findChild(QLabel)
    assert "读不到" in notice.text() and "连接已断开" in notice.text()
    assert "没有目标" not in notice.text()
    assert notice.isVisible(), "goal.list 读取失败已生成提示，但 Qt 没有显示它"


@pytest.mark.parametrize("has_cards", [False, True], ids=["first-load", "cached-card"])
def test_failed_goal_list_shows_read_error_regardless_of_cards(goal_strip, monkeypatch, has_cards):
    connection, widget = goal_strip
    if has_cards:
        _wait_for_update(widget, widget.refresh)
        assert f"等你核对：{OBJECTIVE}" in _texts(widget)
    _disconnect_goal_list(connection, monkeypatch)
    _wait_for_update(widget, widget.refresh)
    _assert_goal_read_failure_is_visible(widget)
    assert (f"等你核对：{OBJECTIVE}" in _texts(widget)) == has_cards


def test_empty_goal_list_keeps_goal_strip_quiet(goal_strip):
    connection, widget = goal_strip
    connection.goals.clear()
    _wait_for_update(widget, widget.refresh)
    assert connection.calls == [("goal.list", {})]
    assert widget.isHidden()
    assert widget.parentWidget().isHidden()
    notice = widget.findChild(QLabel)
    assert not notice.isVisible() and not notice.text()


@pytest.mark.parametrize("has_goals", [False, True], ids=["empty", "populated"])
def test_successful_goal_list_clears_previous_read_error(goal_strip, monkeypatch, has_goals):
    connection, widget = goal_strip
    with monkeypatch.context() as patch:
        _disconnect_goal_list(connection, patch)
        _wait_for_update(widget, widget.refresh)
        _assert_goal_read_failure_is_visible(widget)
    if not has_goals:
        connection.goals.clear()
    _wait_for_update(widget, widget.refresh)
    notice = widget.findChild(QLabel)
    assert not notice.isVisible() and not notice.text()
    assert widget.isVisible() == has_goals
    assert widget.parentWidget().isVisible() == has_goals


def test_missing_identity_dimension_is_named_without_sending():
    connection, owner = GoalConnection(), Owner()
    owner.session = ""
    model = _model(connection, owner).load()
    manual = model.cards()[0].criteria[-1]
    assert manual.waiting_for_user
    assert "sessionId" in manual.refusal
    assert not model.attest(GOAL, MANUAL, "看过原表")
    assert "sessionId" in model.last_reason()
    assert [name for name, _ in connection.calls] == ["goal.list"]


def test_real_panel_refreshes_on_open_session_switch_and_turn_end(app, tmp_path, monkeypatch):
    from pet.assistant import goal_conversation_card
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config

    connection = GoalConnection()
    monkeypatch.setattr(goal_conversation_card, "goal_connection", lambda owner: connection)
    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config)
    widget = panel.goal_conversation_card
    try:
        _wait_for_update(widget, panel.show)
        assert not panel.activity_dock.isHidden()
        assert f"等你核对：{OBJECTIVE}" in _texts(widget)
        def request_refresh():
            # 排队中的重读既不置灰也不吞点击（2026-12-10）：卡片可以比引擎慢一拍，而一次
            # 点击作用的是引擎的当前事实，不是这张卡上写着的字。
            widget.refresh()
            assert widget.isEnabled(), "刷新已排队时把整张卡置灰了"

        _wait_for_update(widget, request_refresh)
        old_session = panel.current_session_id()
        connection.goals[0]["waitingReason"] = "unrecognized engine detail"
        _wait_for_update(widget, panel.new_session)
        assert panel.current_session_id() != old_session
        assert "目标暂时无法推进，请查看详情。" in _texts(widget)
        reason_label = next(label for label in widget.findChildren(QLabel)
                            if label.text() == "目标暂时无法推进，请查看详情。")
        assert reason_label.toolTip() == "第 3 节需要人工确认"
        panel._set_busy(True)
        connection.goals.clear()
        _wait_for_update(widget, lambda: panel._set_busy(False))
        assert widget.isHidden()
        assert panel.activity_dock.isHidden()
        assert [method for method, _ in connection.calls] == ["goal.list"] * 4

        # 收口那一拍必须再刷一次：终态时 `_busy` 还是 True，任何"忙时不刷"的判据都会
        # 跳过目标条；不在 `_set_busy(False)` 补一次，预算/进度就停在终态前的旧数字
        # （实测：库里 usage=2，条上仍是 0）。
        # 这里把库里的花费换掉，再走一次收口，界面必须读到新值。
        connection.goals[:] = [{
            "goalId": GOAL, "objective": OBJECTIVE, "status": "active",
            "storedRevision": 4,
            "acceptance": {"criteria": []}, "evidence": [],
            "budgetSpent": {"workRequests": 2, "continuations": 1, "activeMs": 1000},
            "budget": {"maxWorkRequests": 100, "maxContinuations": 20,
                       "maxActiveMs": 60000},
        }]
        before = len(connection.calls)
        panel._set_busy(True)
        _wait_for_update(widget, lambda: panel._set_busy(False))
        assert len(connection.calls) > before, "收口之后目标条没有重新读取引擎"
        assert any("请求 2/100" in line for line in _texts(widget)), _texts(widget)
    finally:
        panel.close()


def test_without_an_active_turn_the_row_still_says_idle(app):
    """反证（纯视图单元测试）：真的没在跑时，那句话一个字都不改。

    `automatic` 三元组直接喂给 `_GoalRow`，**不经过** `GoalConversationCard._render`
    的控制器接线；这一条只守行内措辞，不冒充"产品投影到这张卡"的证据。
    """
    from pet.assistant.goal_conversation_card import _GoalRow

    goal = SimpleNamespace(status="active", objective=OBJECTIVE, goal_id=GOAL,
                           status_text="active", progress_text="进度",
                           waiting_reason="", criteria=())
    row = _GoalRow(goal, lambda *args: None, automatic=("自动续作 0/20", "", True))
    row.show()
    try:
        assert any(text.startswith("未在运行，可继续：") for text in _texts(row))
        assert any(button.isVisible() and button.text() == "继续"
                   for button in row.findChildren(QPushButton))
    finally:
        row.close()


def test_missing_identity_reads_as_your_attestation_but_offers_no_input(app):
    """缺身份维度：仍写「待你核对」并点名缺哪一维，但不给签认入口、不发送。"""
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    owner.session = ""
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        widget.show()
        assert any(text.startswith(f"待你核对：{MANUAL_STATEMENT}") for text in _texts(widget)), _texts(widget)
        _button(widget, "展开判据").click()
        assert any("sessionId" in text for text in _texts(widget)), _texts(widget)
        assert not any(button.isVisible() and button.text() == "签认"
                       for button in widget.findChildren(QPushButton))
        assert not [edit for edit in widget.findChildren(QLineEdit) if edit.isVisible()]
    finally:
        widget.close()


def test_a_button_in_the_folded_criteria_is_not_a_visible_entry(app):
    """折叠区里的按钮不算"屏上有这个入口"（旧 `_button` 只按文字找，会假绿）。

    判据区默认折叠，但「签认」按钮确实已经建出来了；旧 helper 会把它找出来并点下去，
    于是"屏上没有这个入口"的断言被一个隐藏控件满足。现在必须先展开判据。
    """
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        _wait_for_update(widget, widget.refresh)
        widget.show()
        assert any(button.text() == "签认" for button in widget.findChildren(QPushButton)), (
            "前提变了：判据区里已经不再构造签认按钮，这条反例失去意义")
        with pytest.raises(AssertionError, match="签认"):
            _button(widget, "签认")
        _button(widget, "展开判据").click()
        assert _button(widget, "签认").isVisible()
    finally:
        widget.close()


def _drain_work(work, *, turns=64):
    """把排着的后台动作跑完（结果是排队信号，跑一件投一件），返回还剩几件。

    只替换 `run_action` 那一层线程交付：`refresh()` / 点击 / 回执全走产品自己的通道，
    时间由测试自己推，不赌线程调度。
    """
    for _ in range(turns):
        QApplication.processEvents()           # 让排队信号与 0ms 重读定时器先落地
        if not work:
            QApplication.processEvents()
            if not work:
                break
            continue
        call, receive = work.pop(0)
        receive(call(), "")
    return len(work)


@pytest.fixture
def deferred_work(monkeypatch):
    from pet.assistant import goal_conversation_card as card_module

    work = []
    monkeypatch.setattr(card_module, "run_action",
                        lambda call, receive: work.append((call, receive)))
    return work


def test_a_passive_re_read_keeps_the_strip_usable_and_does_not_swallow_the_click(
        app, deferred_work):
    """被动重读不是"你已受理了什么"：整卡不置灰，重读窗口里的签认照常送到引擎。

    改前 `refresh()` 无条件 `setEnabled(False)`：每个回合收口都有一段时间整张卡是灰的，
    「待你验收 → 点签认」在那一拍被静默吞掉（禁用控件收不到鼠标事件），窗口过后同一个
    按钮又能点。受理之后的禁用只属于动作（`_run(passive=False)` / `_begin_action`）。
    """
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        widget.refresh()
        assert _drain_work(deferred_work) == 0
        widget.show()
        _button(widget, "展开判据").click()
        widget.findChild(QLineEdit).setText("核对了原表")

        widget.refresh()                     # 一次纯被动重读：事实可能已经变了
        assert widget.isEnabled(), "被动重读把整张卡置灰了（窗口里的点击会被静默吞掉）"
        assert _button(widget, "签认").isEnabled(), "签认按钮被重读窗口置灰"
        _button(widget, "签认").click()       # 重读还在排队，这一下必须照常受理
        assert _drain_work(deferred_work) == 0
        assert [name for name, _ in connection.calls].count("goal.attestManual") == 1, (
            "重读窗口里的签认被吞掉了：%r" % (connection.calls,))
        assert connection.goals[0]["status"] == "paused", "签认没有落到引擎"
    finally:
        widget.close()


def test_a_generation_change_releases_an_in_flight_action_and_ignores_its_late_receipt(
        app, deferred_work):
    """加预算撞上删历史：代次变了要放开当前动作，旧回执不许替新动作收尾。

    改前 `_apply_extended` 把 `_busy = False` 放在代次早退**之后**：那次回执被丢掉，
    `_busy` 永远为真，`refresh()` 只会不断积压、卡片永久禁用到重启（`_apply_result`
    是先放再判代次，两条通道不一致）。反过来说，旧回执也不许把**新**动作放行——否则
    第二次点击会看起来又可用。
    """
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    connection.goals[0].update(
        status="paused",
        nextAction="budget exceeded; inspect recorded usage before resuming",
        budget={"maxContinuations": 1, "maxWorkRequests": 2 ** 64 - 1,
                "maxActiveMs": 2 ** 64 - 1},
        budgetSpent={"continuations": 1, "workRequests": 1, "activeMs": 1_000},
    )
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        widget.refresh()
        assert _drain_work(deferred_work) == 0
        widget.show()
        editor, button = _live_budget_action(widget)
        assert editor.isVisible(), "显式上限用完时必须给「加预算并继续」"
        editor.setText("2")
        assert button.isEnabled(), "填了金额后按钮必须可用，否则 click 会被静默丢掉"
        button.click()
        assert widget._busy and not widget.isEnabled(), "受理之后必须立刻禁用"
        assert len(deferred_work) == 1, "加预算没有真的发出去"

        widget.history_deleted("session:deleted")     # 代次变了：那条回执已经不认了
        assert widget._rows == [], "删历史后旧行必须从活行列表里撤掉"
        assert not widget._busy, "代次变了以后动作状态没有释放（卡片会永久禁用）"

        late = deferred_work.pop(0)                   # 押着旧回执，等新动作在飞再投
        widget.refresh()
        assert _drain_work(deferred_work) == 0, "重读没有落地（动作状态还压着刷新）"
        assert len(widget._rows) == 1, "重读之后应当只剩一行活着的目标卡"
        editor, button = _live_budget_action(widget)
        assert editor.isVisible(), "重读之后加预算入口没有回来"
        editor.setText("1")
        assert button.isEnabled(), "第二次点击前按钮必须可用"
        button.click()
        assert widget._busy and not widget.isEnabled(), "第二次动作没有占住状态"

        # 第一次动作的引擎调用已经发出；这里只投它**迟到的那条回执**。不执行
        # `late[0]()`：那会把同一个目标的 revision 推前，让第二次点击撞上测试
        # 替身自己的 revision 断言——那是替身的行为，不是卡片的状态机。
        _late_call, late_receive = late
        late_receive(True, "")
        QApplication.processEvents()
        assert widget._busy and not widget.isEnabled(), (
            "旧回执替新动作收尾了（第二次点击会看起来又可用）")
        assert _drain_work(deferred_work) == 0
        assert not widget._busy and widget.isEnabled(), "这一下自己的回执没有放开状态"
    finally:
        widget.close()


def test_switching_conversation_supersedes_inflight_goal_load(app, deferred_work):
    """F-07：A 的 goal.list 还在飞就切到 B——旧 A 回执不许渲染、启用或清掉 B 的 loading。"""
    from pet.assistant.goal_conversation_card import GoalConversationCard

    connection, owner = GoalConnection(), Owner()
    owner.session = "session:a"
    widget = GoalConversationCard(lambda: connection,
                                  lambda link: attest_identity_source(owner, link))
    try:
        widget.refresh()
        QApplication.processEvents()
        assert len(deferred_work) == 1, "前置条件：A 的 goal.list 应当已经在飞"
        call_a, receive_a = deferred_work.pop(0)
        result_a = call_a()
        assert widget._loading

        owner.session = "session:b"
        widget.refresh()
        QApplication.processEvents()
        assert len(deferred_work) == 1, (
            "切到 B 后应当让旧 A 的载入失效并立刻重读，而不是等旧 A 回执回来")
        call_b, receive_b = deferred_work.pop(0)

        # B 的新载入还在飞：旧 A 的迟到回执回来时必须整条丢掉，既不清 loading 也不渲染/启用。
        receive_a(result_a, "")
        QApplication.processEvents()
        assert widget._loading, "旧 A 的迟到回执清掉了 B 在飞重读的 loading"
        assert widget._cards == (), "旧 A 的结果覆盖了 B 尚未完成的会话"
        assert not widget.isEnabled(), "旧 A 的回执为 B 打开了动作入口"
        assert widget._identity.get("sessionId") == session_token(owner.session)

        connection.goals[0]["objective"] = "B 会话当前读到的目标"
        _wait_for_update(widget, lambda: receive_b(call_b(), ""))
        assert not widget._loading
        assert [goal.objective for goal in widget._cards] == ["B 会话当前读到的目标"]
        assert widget._identity.get("sessionId") == session_token("session:b")
        assert widget.isEnabled()

        # B 已经渲染完，旧 A 的回执再迟到一次也不许覆盖 B 的卡面或身份。
        receive_a(result_a, "")
        QApplication.processEvents()
        assert [goal.objective for goal in widget._cards] == ["B 会话当前读到的目标"]
        assert widget._identity.get("sessionId") == session_token("session:b")
        assert widget.isEnabled() and not widget._loading
    finally:
        widget.close()
