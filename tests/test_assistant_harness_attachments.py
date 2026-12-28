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


def test_the_artifacts_conclusion_says_what_was_not_checked():
    text = lane_mod.conclusion_text("2 步已生效", artifacts=True)
    assert "产物已核对（未做功能检查）" in text
    assert "2 步已生效" in text
    for forbidden in ("测试通过", "测试未通过", "全部通过"):
        assert forbidden not in text
    # 命令档是另一句话（别人的失败原因不许被我改写）
    assert lane_mod.conclusion_text("2 步已生效", artifacts=False) == "2 步已生效"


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
