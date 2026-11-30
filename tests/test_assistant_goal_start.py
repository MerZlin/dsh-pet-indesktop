from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QPushButton, QTabWidget, QWidget

from pet.assistant import ai_settings_entry, goal_page


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


class Connection:
    def __init__(self, failure=""):
        self.calls = []
        self.failure = failure
        self.state = "active"
        self.revision = 7

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "goal.list":
            return {"goals": [{"goalId": "goal:one", "objective": "写报告", "revision": self.revision,
                               "status": self.state}]}
        if method == "goal.submitWindow":
            return {"accepted": not bool(self.failure), "reason": self.failure, "delivery": "accepted"}
        if method == "goal.pause":
            self.state, self.revision = "paused", 8
        if method == "goal.resume":
            self.state, self.revision = "active", 9
        return {"accepted": True, "goalId": "goal:one"}


def test_create_really_submits_a_window():
    connection = Connection()
    page = goal_page.GoalPage(connection)
    assert page.create("写报告", "python -V")
    assert [name for name, _ in connection.calls] == ["goal.create", "goal.submitWindow", "goal.list"]
    assert "已开始" in page.last_reason()
    assert connection.calls[1][1]["goalId"] == "goal:one"


def test_submit_failure_is_visible_with_reason(qt_app):
    connection = Connection("provider unavailable")
    page = goal_page.GoalPage(connection)
    page.create("写报告", "python -V")
    widget = goal_page.GoalWidget(page)
    assert "启动失败" in widget.status.text()
    assert "provider unavailable" in widget.status.text()
    widget.widget.deleteLater()


def test_card_pause_resume_uses_loaded_revision(qt_app):
    connection = Connection()
    widget = goal_page.GoalWidget(goal_page.GoalPage(connection))
    button = widget.widget.findChild(QPushButton, "assistantGoalPauseBtn")
    assert button is not None
    button.click()
    assert next(p for n, p in connection.calls if n == "goal.pause")["expectedRevision"] == 7
    button = widget.widget.findChild(QPushButton, "assistantGoalResumeBtn")
    assert button is not None
    button.click()
    assert next(p for n, p in connection.calls if n == "goal.resume")["expectedRevision"] == 8
    assert "goal.submitWindow" in [n for n, _ in connection.calls]
    assert "已开始" in widget.status.text(), "继续的投递回执要显示在界面上"
    widget.widget.deleteLater()


def test_resume_re_submits_after_the_engine_accepts_it():
    connection = Connection()
    page = goal_page.GoalPage(connection)
    assert page.pause("goal:one", 7) is True
    before = len(connection.calls)
    assert page.resume("goal:one", 8) is True
    assert [name for name, _ in connection.calls[before:]] == [
        "goal.resume", "goal.submitWindow", "goal.list",
    ], "继续之后必须重新投递，否则只是改了个状态"
    assert connection.calls[before + 1][1]["goalId"] == "goal:one"
    assert "已开始" in page.last_reason()


def test_resume_delivery_failure_is_reported_not_hidden():
    connection = Connection("provider unavailable")
    page = goal_page.GoalPage(connection)
    assert page.resume("goal:one", 7) is False
    assert "启动失败" in page.last_reason()
    assert "provider unavailable" in page.last_reason()


def test_no_command_creates_unverified_goal_and_command_keeps_check():
    connection = Connection()
    page = goal_page.GoalPage(connection)
    assert page.create("写报告", "")
    acceptance = connection.calls[0][1]["acceptance"]
    assert acceptance["criteria"][0]["kind"] == "manual"
    assert acceptance["criteria"][0]["independence"] == "user_attested"
    assert page.create("修复程序", "python -V")
    params = [p for n, p in connection.calls if n == "goal.create"][-1]
    assert params["acceptance"]["criteria"][0]["kind"] == "check"


def test_reopen_reloads_goal_page(qt_app):
    calls = []
    window = SimpleNamespace(goal_widget=SimpleNamespace(reload=lambda: calls.append("reload")),
                             show=lambda: None, raise_=lambda: None, activateWindow=lambda: None)
    owner = SimpleNamespace(_ai_settings_window=window)
    assert ai_settings_entry.open_window(owner) is window
    assert calls == ["reload"]


def test_plain_conditions_are_presented_before_confirmation(qt_app):
    connection = Connection()
    widget = goal_page.GoalWidget(goal_page.GoalPage(connection))
    widget.objective.setText("写报告")
    widget.conditions.setText("有结论；列出证据来源")
    widget.continue_button.click()
    assert "goal.create" not in [n for n, _ in connection.calls]
    assert "列出证据来源" in widget.confirmation.text()
    assert widget.confirm_button.isEnabled()
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    widget._result.finished.connect(loop.quit)
    QTimer.singleShot(5000, loop.quit)
    widget.confirm_button.click()
    loop.exec()
    qt_app.processEvents()
    assert "goal.submitWindow" in [n for n, _ in connection.calls]
    assert "已开始" in widget.status.text()
    widget.widget.deleteLater()


def test_showing_goal_tab_reloads(qt_app):
    connection = Connection()
    widget = goal_page.GoalWidget(goal_page.GoalPage(connection))
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "其他")
    tabs.addTab(widget.widget, "后台目标")
    tabs.show()
    qt_app.processEvents()
    before = len(connection.calls)
    tabs.setCurrentIndex(1)
    qt_app.processEvents()
    assert len(connection.calls) > before
    tabs.close()
    tabs.deleteLater()


def test_mutations_use_stored_revision_when_criteria_revision_differs():
    card = goal_page.GoalCard.of({"goalId": "goal:one", "revision": 1, "storedRevision": 19})
    assert card.revision == 19


def test_unknown_receipt_never_claims_started():
    class Unknown(Connection):
        def call(self, method, params):
            if method == "goal.submitWindow":
                return {"accepted": True}
            return super().call(method, params)
    page = goal_page.GoalPage(Unknown())
    assert page.create("写报告", "python -V")
    assert "启动失败" in page.last_reason()
    assert "投递回执" in page.last_reason()
