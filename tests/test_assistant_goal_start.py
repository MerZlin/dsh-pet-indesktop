from pet.assistant import goal_page


class Connection:
    def __init__(self):
        self.calls = []
        self.state = "active"
        self.revision = 7

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "goal.list":
            return {"goals": [{"goalId": "goal:one", "objective": "写报告", "revision": self.revision,
                               "status": self.state}]}
        if method == "goal.pause":
            self.state, self.revision = "paused", 8
        if method == "goal.resume":
            self.state, self.revision = "active", 9
        return {"accepted": True, "goalId": "goal:one"}


def test_create_does_not_deliver_a_scheduler_window():
    connection = Connection()
    page = goal_page.GoalPage(connection)
    assert page.create("写报告", "python -V")
    assert [name for name, _ in connection.calls] == ["goal.create", "goal.list"]
    assert "已创建" in page.last_reason()


def test_resume_mutation_does_not_deliver_a_scheduler_window():
    connection = Connection()
    page = goal_page.GoalPage(connection)
    assert page.pause("goal:one", 7) is True
    before = len(connection.calls)
    assert page.resume("goal:one", 8) is True
    assert [name for name, _ in connection.calls[before:]] == [
        "goal.resume", "goal.list",
    ]
    assert connection.calls[before][1]["goalId"] == "goal:one"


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


def test_mutations_use_stored_revision_when_criteria_revision_differs():
    card = goal_page.GoalCard.of({"goalId": "goal:one", "revision": 1, "storedRevision": 19})
    assert card.revision == 19
