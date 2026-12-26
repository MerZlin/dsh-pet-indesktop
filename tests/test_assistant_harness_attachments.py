# -*- coding: utf-8 -*-
"""R3：Harness 回合的**附件进工作区**、账本、清场与重试（面板真接线，模型替身）。

这一批要钉住的四件事（每条都能独立变红）：

1. **附件真的进工作区**：用户选的附件按回合复制到 `<工作区>/.dsh-attachments/<turn>/`，
   复制出来的字节 SHA256 与源文件一致，名字冲突各自去重，路径逃不出工作区根；
   正文里**明确列出**这些工作区相对路径（模型能按路径打开，而不是只拿到一段摘录）。
2. **复制失败可见、这一句不发**：目录不可写/建不出来/超预算时，一个回合都不提交，
   用户看的到原因，输入与附件原样留着。
3. **账本与清场与旧引擎同一口径**：Harness 分支也要落附件账本、成功后收走这一轮的
   附件；重试按账本把**原来那份**重新挂上（同一份字节），原文件变了/没了就拒绝重试，
   绝不静默换输入。
4. **验证档三态**（口径见 W30-N07 裁决 §4，2026-11-17）：缺省/空白/显式 `off` → **不声明**
   VerifySpec（那一轮由 Harness 收成「已答复、未独立核验」，界面照那个口径说）；显式
   命令 → 那份 command spec；显式声明的产物档 → `{"mode": "artifacts"}`（不带 `cwd`，
   Rust 明确拒绝与其组合）。产物档的结论行必须写「产物已核对（未做功能检查）」，
   不许写"测试通过"。

为什么模型用替身（`_FakeAssistant`）而不是真 `pet-harness`：这一批断言的是**产品侧发出去
什么**（提交的正文、验证 spec、账本、清场、重试的输入身份）。真二进制的产物档要新版本
才认，装一台旧二进制时"提交成功"反而证明不了这条路径；而"真的跑完了"由
`tests/test_assistant_harness_panel.py` / `..._wiring.py` 那些显式命令的用例守着。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import attachment_store as ledger_mod  # noqa: E402
from pet.assistant import harness_attachments as stage_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_agent_docx import _PARAGRAPH_ONE, build_docx  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

TEXT = "把这份报告改成两页"


# ---------------------------------------------------------------- 替身
class _FakeClient:
    """`HarnessClient` 的最小面：`watch_questions(client)` 只订阅这条连接。

    提问链路在 `harness_lane.watch_questions` 里只用两样东西：`subscribe(route)` 换回一个
    退订函数（读线程回调排队用），以及 `_question_client` 读的那个 `failure` 字段
    （None = 这条连接还能发 `question.respond`）。再多的面这里一概不给：给多了就是替身
    替产品做决定。
    """

    instance_id = 'instance:test-attachments'
    instance_epoch = 1

    def __init__(self):
        self.failure = None
        self.routes: list = []
        self.sessions = set()
        self.invalidations = []

    def background_list(self, identity):
        from pet.harness_client.client import BackgroundList

        return BackgroundList.from_wire({
            'kind': 'backgroundList', 'ownerSessionId': identity.session_id,
            'processes': [], 'runningCount': 0, 'quiescent': True,
        })

    def list_all_sessions(self, **kwargs):
        return [SimpleNamespace(session_id=session_id, updated_at='', event_count=1,
                                terminal_state='completed') for session_id in sorted(self.sessions)]

    def call(self, method, params):
        if method == 'history.memorySources':
            return {'kind': 'historyMemorySources', 'sources': []}
        assert method == 'history.invalidate', method
        identity, mode = params['identity'], params['mode']
        assert identity['instanceId'] == self.instance_id
        assert identity['instanceEpoch'] == self.instance_epoch
        assert identity['profileId'] == 'profile:local'
        assert identity['backendId'] == 'backend:local-harness'
        assert identity['branchId'] == session_mod.BRANCH_DEFAULT
        assert mode in ('clear', 'delete')
        assert identity['sessionId'] in self.sessions
        self.invalidations.append((identity['sessionId'], mode))
        if mode == 'delete':
            self.sessions.remove(identity['sessionId'])
        return {'kind': 'historyInvalidated', 'invalidated': True}

    def subscribe(self, callback):
        self.routes.append(callback)

        def unsubscribe():
            if callback in self.routes:
                self.routes.remove(callback)

        return unsubscribe


class _FakeTurn:
    """`HarnessTurn` 的最小面：这一批只关心"提交了什么"，不关心投影。"""

    def __init__(self, text, kwargs, client):
        self.text = str(text)
        self.kwargs = dict(kwargs)
        self.context = kwargs.get("context")
        self.identity = SimpleNamespace(profile_id="profile:local", backend_id="backend:local-harness",
                                        session_id=session_mod.session_token(kwargs["session_id"]),
                                        branch_id=session_mod.BRANCH_DEFAULT)
        self.harness_turn_id = f'turn:{kwargs["turn_id"]}'
        #: 真 `HarnessTurn` 的这一轮就挂着它自己那条连接；提交被受理后 lane 会去订阅
        #: （`watch_questions`），所以替身必须有这个字段。
        self.client = client
        self.submitted = False
        self.started = False
        self.cancelled = False

    def submit(self):
        self.client.sessions.add(self.identity.session_id)
        self.submitted = True

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def close(self):
        pass

    def pending_approvals(self):
        return ()

    def approve(self, *_args, **_kwargs):
        return None


class _FakeAssistant:
    """`HarnessAssistant` 的替身：记下每一次提交，不连任何进程。"""

    def __init__(self, workspace):
        self.workspace = str(workspace)
        self.turns: list = []
        self._client = _FakeClient()

    def client(self):
        return self._client

    def identity(self, session_id):
        from pet.harness_client import SessionIdentity

        return SessionIdentity('profile:local', 'backend:local-harness',
                               session_mod.session_token(session_id), session_mod.BRANCH_DEFAULT)

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def submit_turn(self, text, **kwargs):
        turn = _FakeTurn(text, kwargs, self._client)
        self.turns.append(turn)
        return turn

    def close(self):
        pass

    def detach_all(self):
        return 0


class _DoneView:
    """一份"这一轮做成了"的最小投影（`on_terminal` 只读这些字段）。

    `session_id` / `branch_id` 是**投影契约的一部分**（`Projection.session_id` /
    `branch_id`，见 `harness_projection.snapshot()`）：真实帧一定带这两格，迟到帧守卫
    （`_view_belongs_elsewhere`）拿它与 lane 的规范 session token 逐维比。替身不给这两格
    就是"会话身份核不准"，守卫会**正确地**把它当别人家的帧丢掉——用例再把它读成
    "终态没落上"就是测试自己在骗自己。所以造替身请走 `_terminal_view`。
    """

    terminal_state = "completed"
    outcome = "completed"
    outcome_code = "completed_verified"
    answer_text = "改好了"
    summary = "2 步已生效"
    reason_codes = ()
    tools = ()
    can_retry = False
    can_continue = False
    is_terminal = True
    quiescence = {}
    pending_approvals = ()
    note = ""

    def __init__(self, session_id="", branch_id="", turn_id=""):
        self.session_id = str(session_id or "")
        self.branch_id = str(branch_id or "")
        self.turn_id = turn_id

    def job_view(self):
        return {"status": "done", "summary": self.summary, "error": ""}

    def recovery_offer(self):
        """做成了的一轮**不给**恢复卡（H0-F05；与 `Projection.recovery_offer` 同义）。"""
        from pet.assistant.harness_projection import RecoveryOffer

        return RecoveryOffer()


def _terminal_view(lane, **fields):
    """一份终态视图，**身份取自 lane**：会话是同一规范 token，分支是这一窗在用的那个。

    这两格不能由用例自己编：真实帧的 `session_id` 就是这条连接 attach 用的那个
    （`session_token(产品会话 id)`），lane 的 `harness_session_id()` 是同一份事实的另一端。
    分支同理——登记表里没有撤回记录就是 `BRANCH_DEFAULT`，不是空串（空串的含义是
    "核不准"，不是"默认分支"）。
    """
    return _DoneView(session_id=lane.harness_session_id(),
                     branch_id=lane._current_recall_branch() or session_mod.BRANCH_DEFAULT,
                     turn_id=getattr(lane.turn, "harness_turn_id", ""), **fields)


def _panel(tmp_path: Path, **extra):
    """一个**引擎开着、但模型是替身**的面板（不连 pet-harness，也无任何凭据）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    config.set("chat_agent_write_root", str(workspace))
    for key, value in extra.items():
        config.set(key, value)
    panel = asst_panel.AssistantPanel(config, service=_FakeService())
    fake = _FakeAssistant(workspace)
    lane = lane_mod.HarnessLane(panel)
    lane._assistant = fake
    panel._harness_lane = lane
    return panel, lane, fake, workspace


def _release(panel) -> None:
    lane_mod.close_lane(panel)
    panel.deleteLater()
    _pump_deferred()


def _send(panel, lane, *, text: str = TEXT):
    """发送这一句（附件已经挂在托盘上），返回这一轮的提交。"""
    panel.set_input_text(text)
    panel.send_message()
    return lane


def _staged_files(workspace: Path) -> list[Path]:
    root = workspace / stage_mod.ATTACHMENTS_DIR_NAME
    if not root.is_dir():
        return []
    return sorted(path for path in root.glob("*/*") if path.is_file())


def _problems(panel) -> str:
    """屏上**持续可见**的那些问题事实（自动消失的提示不算）。"""
    return "\n".join(message for message, _detail in panel._problems.values())


def test_next_turn_uses_the_new_panel_session_on_the_same_lane(tmp_path, monkeypatch):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        first = panel._current_session_id()
        _send(panel, lane, text="第一轮")
        assert fake.turns[-1].kwargs["session_id"] == first
        lane.on_terminal(_terminal_view(lane))

        panel.new_session()
        second = panel._current_session_id()
        assert second and second != first
        assert panel._harness_lane is lane
        _send(panel, lane, text="第二轮")

        assert [turn.kwargs["session_id"] for turn in fake.turns] == [first, second]
    finally:
        _release(panel)


@pytest.mark.parametrize("quiescent", [True, False])
def test_accepted_turn_is_cancelled_before_close_if_consumer_fails(
        tmp_path, monkeypatch, quiescent):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, fake, _workspace = _panel(tmp_path)
    calls = []

    def fail_start(turn):
        assert turn.submitted
        calls.append("start")
        raise RuntimeError("consumer unavailable")

    def cancel(turn, **_kwargs):
        assert turn.submitted
        calls.append("cancel")
        return SimpleNamespace(cancel_requested=True, quiescent=quiescent)

    monkeypatch.setattr(_FakeTurn, "start", fail_start)
    monkeypatch.setattr(_FakeTurn, "cancel", cancel)
    monkeypatch.setattr(_FakeTurn, "close", lambda _turn: calls.append("close"))
    try:
        accepted = lane.send_text(TEXT)

        assert len(fake.turns) == 1
        assert calls == ["start", "cancel", "close"]
        assert accepted, "已经受理，队列不应按未派发重新入队"
        if quiescent:
            assert "这一轮已取消，可以再发" in panel.state_label.toolTip()
        else:
            assert panel.state_label.property("state") == lane_mod.STATE_UNCONFIRMED
            assert "取消结果未确认" in panel.state_text()
    finally:
        _release(panel)


# ---------------------------------------------------------------- 1. 进工作区
def test_the_turn_copies_the_attachment_into_the_workspace_with_identical_bytes(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = build_docx(tmp_path / "季度报告.docx", [_PARAGRAPH_ONE])
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        assert panel.attachments.add_attachments([source]) == [source]

        _send(panel, lane)

        assert fake.turns, "这一句必须提交进 Harness（替身）"
        staged = _staged_files(workspace)
        assert len(staged) == 1, f"这一轮的附件没有复制进工作区：{staged}"
        copy = staged[0]
        assert copy.name == source.name
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == digest
        assert copy.read_bytes() == source.read_bytes(), "复制出来的字节必须与源文件逐字节相同"
        # 目录形状：<工作区>/.dsh-attachments/<turn>/<name>
        assert copy.parent.parent == workspace / stage_mod.ATTACHMENTS_DIR_NAME

        text = fake.turns[-1].kwargs["context"].text
        relative = copy.relative_to(workspace).as_posix()
        assert relative in text, f"正文必须列出工作区相对路径 {relative}：{text}"
        assert stage_mod.ATTACHMENTS_DIR_NAME in text
        # 正文里那句话说的是"原始文件在工作区里"，不是"只有一段摘录"
        assert "工作区" in text
    finally:
        _release(panel)


def test_two_attachments_with_the_same_name_get_distinct_workspace_paths(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        first_dir = tmp_path / "甲"
        second_dir = tmp_path / "乙"
        first_dir.mkdir()
        second_dir.mkdir()
        first = build_docx(first_dir / "报告.docx", [_PARAGRAPH_ONE])
        second = build_docx(second_dir / "报告.docx", ["另一个版本的正文"])
        assert len(panel.attachments.add_attachments([first, second])) == 2

        _send(panel, lane)

        staged = _staged_files(workspace)
        assert len(staged) == 2, staged
        assert len({path.name for path in staged}) == 2, "同名附件不许互相覆盖"
        text = fake.turns[-1].kwargs["context"].text
        for path in staged:
            assert path.relative_to(workspace).as_posix() in text
        assert {path.read_bytes() for path in staged} == {first.read_bytes(), second.read_bytes()}
    finally:
        _release(panel)


def test_a_turn_id_cannot_escape_the_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "数据.txt"
    source.write_text("原样复制", encoding="utf-8")

    result = stage_mod.stage(workspace, "../../逃逸", [source])

    assert result.ok, result.problems
    staged = _staged_files(workspace)
    assert len(staged) == 1
    assert workspace in staged[0].parents
    assert staged[0].read_text(encoding="utf-8") == "原样复制"
    assert ".." not in staged[0].relative_to(workspace).as_posix()
    # 逃逸尝试没有在任何别处落文件
    assert not (tmp_path / "逃逸").exists()


# ---------------------------------------------------------------- 2. 失败可见、不发
def test_a_copy_failure_is_visible_and_no_turn_is_submitted(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        # 让"建附件目录"这一步必然失败：同名位置已经是一个文件。
        (workspace / stage_mod.ATTACHMENTS_DIR_NAME).write_text("占位", encoding="utf-8")
        source = build_docx(tmp_path / "季度报告.docx", [_PARAGRAPH_ONE])
        assert panel.attachments.add_attachments([source]) == [source]

        _send(panel, lane)

        assert fake.turns == [], "附件没能进工作区，这一句就不许提交"
        assert stage_mod.ATTACHMENTS_DIR_NAME in _problems(panel), _problems(panel)
        assert "工作区" in _problems(panel)
        # 输入与附件原样留着（用户可以重附/去掉附件再发）
        assert panel.input_text().strip() == TEXT
        assert [Path(path) for path in panel.attachment_paths] == [source]
    finally:
        _release(panel)


def test_a_concurrent_change_during_the_copy_is_reported_not_silently_kept(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "会变.txt"
    source.write_text("第一版", encoding="utf-8")

    real_copy = stage_mod._copy_verified

    # H0-B08 之后 `stage()` 把剩余预算/取消/deadline 传进复制循环，替身跟着收下这些
    # 关键字（这里验的是"复制期间源变了"这条判据，不是预算）。
    def _changing_copy(src, target, **kwargs):
        made = real_copy(src, target, **kwargs)
        # 复制"完成"之后源文件又变了：这一次复制出来的字节已经不是"原来那份"了。
        Path(src).write_text("第二版（更长）", encoding="utf-8")
        return made

    import unittest.mock as mock

    with mock.patch.object(stage_mod, "_copy_verified", _changing_copy):
        result = stage_mod.stage(workspace, "turn-change", [source])

    assert result.ok is False, "复制期间源文件变了，就不能说这一轮引用的是它"
    assert any("改动" in problem for problem in result.problems), result.problems
    assert _staged_files(workspace) == [], "失败的那一轮不许留下半份副本"


# ---------------------------------------------------------------- 3. 账本 / 清场 / 重试
def test_the_harness_branch_records_the_ledger_and_clears_the_tray(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = build_docx(tmp_path / "季度报告.docx", [_PARAGRAPH_ONE])
        assert panel.attachments.add_attachments([source]) == [source]

        _send(panel, lane)

        turn = fake.turns[-1]
        display_text = turn.kwargs["context"].structured["displayText"]
        assert display_text.startswith(TEXT) and source.name in display_text
        assert panel.attachment_paths == [], "发出去的那一份要在成功后收走"

        ledger = ledger_mod.AttachmentLedger(panel.config, turn.identity.session_id)
        record = ledger.latest_for(display_text)
        assert record is not None, "Harness 分支也要记附件账本（否则重试只能重发文字）"
        assert record.names() == (source.name,)
        assert record.text == TEXT
        assert record.turn_id == turn.kwargs["turn_id"]
    finally:
        _release(panel)


def test_retry_re_stages_the_same_original_attachment_from_the_ledger(tmp_path):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = build_docx(tmp_path / "季度报告.docx", [_PARAGRAPH_ONE])
        original = source.read_bytes()
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)
        first_turn = fake.turns[-1]
        first_dir = _staged_files(workspace)[0].parent

        lane.on_terminal(_terminal_view(lane))
        assert panel.retry_last_turn() is True, _problems(panel)
        assert panel.attachment_paths == []

        assert len(fake.turns) == 2, "重试必须真的再提交一轮"
        second_turn = fake.turns[-1]
        assert second_turn.kwargs["context"].structured["userText"] == TEXT
        staged = _staged_files(workspace)
        assert len(staged) == 2, staged
        retried = [path for path in staged if path.parent != first_dir]
        assert len(retried) == 1, "重试要在新的回合目录里重新放一份"
        assert retried[0].read_bytes() == original, "重试拿到的必须是原来那份字节"
        assert source.name in second_turn.kwargs["context"].text
        # 账本里仍然是那一条原文件引用（没有换成别的输入）
        assert first_turn.kwargs["context"].structured["userText"] == \
            second_turn.kwargs["context"].structured["userText"]
    finally:
        _release(panel)


def test_retrying_a_pasted_image_keeps_the_snapshot_identity_and_clears_the_tray(tmp_path):
    """重试一张粘贴的图：还是同一份快照（transient），不是被当成普通文件重记一遍。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        image = QImage(8, 6, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        QApplication.clipboard().setImage(image)
        panel.input.paste()
        _pump_deferred()
        assert panel.attachment_paths, "粘贴要先落进托盘"
        _send(panel, lane, text="这张图里是什么")
        display = fake.turns[-1].kwargs["context"].structured["displayText"]
        ledger = ledger_mod.AttachmentLedger(
            panel.config, lane.attachment_ledger_session())
        original = ledger.latest_for(display)
        assert original is not None and original.refs[0].transient is True
        assert original.refs[0].path == ""
        lane.on_terminal(_terminal_view(lane))

        assert panel.retry_last_turn() is True, _problems(panel)
        assert panel.attachment_paths == [], "重试后不该把附件留在输入区"
        assert len(fake.turns) == 2, "重试必须真的再提交一轮"
        retried = ledger.turns()[-1]
        assert retried.turn_id != original.turn_id
        assert retried.refs[0].transient is True, "快照身份不许在重试时退化成普通文件"
        assert retried.refs[0].path == ""
        assert retried.refs[0].digest == original.refs[0].digest
        assert Path(retried.refs[0].stored_path).is_file()
        assert retried.refs[0].stored_path != original.refs[0].stored_path, (
            "重试要落一份新回合自己的快照，不能两家共用一份"
        )
        assert Path(original.refs[0].stored_path).is_file(), "上一轮的快照不能被搬走"
        assert list(Path(ledger.path).parent.glob("*.json")) == [Path(ledger.path)]
    finally:
        QApplication.clipboard().clear()
        _release(panel)


@pytest.mark.parametrize("damage", ["changed", "deleted"])
def test_retry_refuses_instead_of_silently_swapping_the_attachment(tmp_path, damage):
    panel, lane, fake, workspace = _panel(tmp_path)
    try:
        source = build_docx(tmp_path / "季度报告.docx", [_PARAGRAPH_ONE])
        assert panel.attachments.add_attachments([source]) == [source]
        _send(panel, lane)
        assert len(fake.turns) == 1

        if damage == "changed":
            source.write_bytes(build_docx(tmp_path / "别的.docx", ["换了内容"]).read_bytes())
        else:
            source.unlink()

        lane.turn = None
        panel._set_busy(False)
        assert lane.retry_turn() is False, "原附件已经不是那一份时不许重试"
        assert len(fake.turns) == 1, "被拒绝的重试一个回合都不许提交"
        message = _problems(panel)
        assert "重试" in message and source.name in message, message
    finally:
        _release(panel)


# ---------------------------------------------------------------- 4. 验证档
def test_the_default_verification_declares_no_spec(tmp_path):
    """缺省 → **不声明** VerifySpec（W30-N07 裁决 §4：判据是用户给的，产品不替人猜）。

    这条以前断言"缺省自动补产物档"，而那条默认按裁决删除了：猜出来的 artifacts 与用户
    显式声明的 artifacts 在提交里长得一模一样，之后再也分不出是谁要求的；而 Harness
    一旦收到显式 artifacts 就必须把它当约束，猜错会放过本该失败的回合。
    """
    panel, lane, fake, _workspace = _panel(tmp_path)
    try:
        _send(panel, lane)
        assert fake.turns[-1].kwargs["verification"] is None, (
            "缺省不该替用户声明判据：那一轮由 Harness 收成「已答复、未独立核验」")
        assert lane._verify_mode == ""
    finally:
        _release(panel)


def test_an_explicit_command_is_submitted_as_a_command_spec(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    command = json.dumps(["cmd", "/c", "exit", "0"])
    panel, lane, fake, _workspace = _panel(
        tmp_path, assistant_harness_verify=command)
    try:
        _send(panel, lane)
        spec = fake.turns[-1].kwargs["verification"]
        assert spec is not None and "mode" not in spec, spec
        assert spec["command"] == ["cmd", "/c", "exit", "0"]
        assert Path(spec["cwd"]) == workspace
        assert lane._verify_mode == "command"
    finally:
        _release(panel)


def test_only_an_explicit_off_submits_no_spec(tmp_path):
    panel, lane, fake, _workspace = _panel(tmp_path, assistant_harness_verify="off")
    try:
        _send(panel, lane)
        assert fake.turns[-1].kwargs["verification"] is None, (
            "显式 off 同样不声明判据：这一轮不会被判完成（诚实失败）")
        assert lane._verify_mode == ""
    finally:
        _release(panel)


def test_the_artifacts_conclusion_says_what_was_not_checked():
    text = lane_mod.conclusion_text("2 步已生效", artifacts=True)
    assert "产物已核对（未做功能检查）" in text
    assert "2 步已生效" in text
    for forbidden in ("测试通过", "测试未通过", "全部通过"):
        assert forbidden not in text
    # 命令档是另一句话（别人的失败原因不许被我改写）
    assert lane_mod.conclusion_text("2 步已生效", artifacts=False) == "2 步已生效"


def test_the_terminal_state_of_an_artifacts_turn_states_its_scope(tmp_path):
    """配置里写 `artifacts` ⇒ 提交是产物档 ⇒ 终态那句话说清"没做功能检查"。"""
    panel, lane, fake, _workspace = _panel(
        tmp_path, assistant_harness_verify=session_mod.VERIFY_MODE_ARTIFACTS)
    try:
        _send(panel, lane)
        spec = fake.turns[-1].kwargs["verification"]
        assert spec == {"mode": "artifacts"}, spec
        # Rust 的产物档**拒绝**提交里带 cwd（判据在它那边，这里只核形状）
        assert "cwd" not in spec
        assert lane._verify_mode == "artifacts"
        lane.on_terminal(_terminal_view(lane))
        state = panel.state_text()
        assert "产物已核对（未做功能检查）" in state, state
        assert "测试通过" not in state
        job = panel.job_registry().jobs(panel.current_session_id())
        assert job and job[0].status == "done"
        assert "产物已核对（未做功能检查）" in job[0].summary, job[0].summary
    finally:
        _release(panel)


def test_a_command_turn_conclusion_does_not_claim_the_artifacts_scope(tmp_path):
    panel, lane, fake, _workspace = _panel(
        tmp_path, assistant_harness_verify=json.dumps(["cmd", "/c", "exit", "0"]))
    try:
        _send(panel, lane)
        lane.on_terminal(_terminal_view(lane))
        state = panel.state_text()
        assert "产物已核对" not in state, state
    finally:
        _release(panel)


# ---------------------------------------------------------------- 5. 目录卫生
def test_staged_turn_directories_are_bounded(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "数据.txt"
    source.write_text("x", encoding="utf-8")
    for index in range(stage_mod.MAX_STAGED_TURNS + 3):
        result = stage_mod.stage(workspace, f"turn-{index:02d}", [source])
        assert result.ok, result.problems

    root = workspace / stage_mod.ATTACHMENTS_DIR_NAME
    kept = sorted(path.name for path in root.iterdir() if path.is_dir())
    assert len(kept) == stage_mod.MAX_STAGED_TURNS, kept
    assert "turn-10" in kept, "最新那一轮必须留着"
    assert "turn-00" not in kept, "最旧的那一轮被收回"


def test_the_same_turn_id_reuses_its_directory_without_overwriting(tmp_path):
    """同一个回合 id 再放一次不会互相覆盖（同名不同内容 ⇒ 各自一个名字）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first = tmp_path / "a.txt"
    first.write_text("甲", encoding="utf-8")
    second = tmp_path / "b.txt"
    second.write_text("乙", encoding="utf-8")

    first_result = stage_mod.stage(workspace, "turn-same", [first])
    second_result = stage_mod.stage(workspace, "turn-same", [second])
    assert first_result.ok and second_result.ok

    names = {staged.name for staged in _staged_files(workspace)}
    assert len(names) == 2, names
    assert {path.read_text(encoding="utf-8") for path in _staged_files(workspace)} == {"甲", "乙"}
