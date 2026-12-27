# -*- coding: utf-8 -*-
"""计划的界由**引擎声明**，产品不抄第二份数字。

H 的 `plan.update` 把"这一份计划是按什么界校验的"写进答案（`limits`：maxItems /
maxItemChars / maxIdChars），读回走同一份字节。产品这一侧因此只做两件事：

1. **读引擎声明的界**（`harness_projection.parse_plan_snapshot` 读 `limits`）；
2. **把它原样传下去**（`plan_mode.submit(..., editing=False, limits=…)` → 落盘 → 读回）。

修前的样子（本文件钉住它不再回来）：`harness_projection.PLAN_MAX_ITEMS = 50` 与
`plan_mode.MAX_READ_STEPS = 50` 是 H 那两个常量的**第二份抄本**。H 一改界，产品就按旧界
拒掉它本来接受（或反过来接受它本来拒绝）的计划，而且没有任何一处会红。

四组判据：
* 声明了什么就按什么校验（把界改成 7/33 也照样服从）；
* 没有声明（旧引擎）**不猜**：结构判据照旧，"条数/字数"不替引擎说话；
* `plan_mode` 把声明记进计划文件，读回按**记下的**那一份，不再用模块里的常数；
* 产品里没有第二份数字（AST/属性判据）。
"""

from __future__ import annotations

import json
import uuid

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from pet.assistant import harness_projection as proj
from pet.assistant import plan_mode as pm
from tests.test_harness_client_support import harness_binary


def _session_id() -> str:
    """一个**产品会话 id**（`plan_mode` 的门只认这种写法，它借账本那一条判）。"""
    return "sess-" + uuid.uuid4().hex


def _snapshot(items, limits=None):
    payload = {"items": items}
    if limits is not None:
        payload["limits"] = limits
    return json.dumps(payload, ensure_ascii=False)


def _items(count, *, chars=4):
    return [{"id": str(index + 1), "text": "x" * chars, "status": "pending"}
            for index in range(count)]


DECLARED = {"maxItems": 3, "maxItemChars": 12, "maxIdChars": 9}


# ---------------------------------------------------------------- 1. 读：按声明的界
def test_the_declared_bounds_are_the_ones_enforced():
    ok = proj.parse_plan_snapshot(_snapshot(_items(3), DECLARED))
    assert ok.ok, ok.error
    assert len(ok.items) == 3
    assert ok.limits == DECLARED, "声明的界要跟着快照走，不能丢"

    too_many = proj.parse_plan_snapshot(_snapshot(_items(4), DECLARED))
    assert not too_many.ok
    assert "3" in too_many.error, too_many.error

    too_long = proj.parse_plan_snapshot(_snapshot(_items(1, chars=13), DECLARED))
    assert not too_long.ok
    assert "12" in too_long.error, too_long.error


def test_the_bounds_are_the_engines_not_a_product_copy():
    """H 把界改成 7/33，产品立刻按 7/33 校验——这就是"服从同一声明"。"""
    wider = {"maxItems": 7, "maxItemChars": 33, "maxIdChars": 9}
    assert proj.parse_plan_snapshot(_snapshot(_items(7), wider)).ok
    assert proj.parse_plan_snapshot(_snapshot(_items(8), wider)).ok is False
    assert proj.parse_plan_snapshot(_snapshot(_items(1, chars=33), wider)).ok
    assert proj.parse_plan_snapshot(_snapshot(_items(1, chars=34), wider)).ok is False


def test_a_snapshot_without_a_declaration_is_not_judged_by_a_guess():
    """旧引擎不声明界：结构判据照旧，**条数/字数不替它说话**。"""
    many = proj.parse_plan_snapshot(_snapshot(_items(13), None))
    assert many.ok, many.error
    assert many.limits is None, "没声明就是没声明，不许填一份当前的数进去"

    long = proj.parse_plan_snapshot(_snapshot(_items(1, chars=400), None))
    assert long.ok, long.error

    # 结构判据一条不少（这些是"能不能读成一份计划"，不是界）。
    broken = proj.parse_plan_snapshot(_snapshot(
        [{"id": "1", "text": "x", "status": "done"}], None))
    assert not broken.ok and "第 1 项" in broken.error


def test_a_malformed_declaration_is_not_read_as_absent():
    """声明了却读不懂 ≠ 没声明：前者是坏快照，后者才是旧引擎。"""
    snapshot = proj.parse_plan_snapshot(_snapshot(_items(1), {"maxItems": "many"}))
    assert not snapshot.ok
    assert "limits" in snapshot.error, snapshot.error


# ---------------------------------------------------------------- 2. 写：原样传下去
@pytest.fixture
def config(tmp_path):
    from pet.config import Config

    return Config(base=tmp_path)


def test_a_plan_under_a_narrow_declaration_is_accepted_and_recorded(config):
    sid = _session_id()
    pm.enter(config, sid)
    snapshot = pm.submit(config, sid, ("一", "二", "三"), editing=False, limits=DECLARED)
    assert snapshot.state == pm.STATE_AWAITING_APPROVAL
    assert len(snapshot.steps) == 3
    # 落盘的那份记着"按哪一份界写的"：读回据此清洗，不再问模块常数。
    artifact = json.loads(snapshot.path.read_text(encoding="utf-8"))
    assert artifact["limits"] == DECLARED, artifact


def test_a_plan_beyond_the_declared_bound_is_refused_with_the_engines_number(config):
    sid = _session_id()
    pm.enter(config, sid)
    with pytest.raises(pm.PlanModeError) as failure:
        pm.submit(config, sid, ("一", "二", "三", "四"), editing=False, limits=DECLARED)
    assert "3" in str(failure.value), str(failure.value)


def test_without_a_declaration_no_bound_is_invented(config):
    """旧引擎：13 步、400 字的计划照收（产品不拿 50/400 去猜，也不拿 12/120 去截）。"""
    sid = _session_id()
    pm.enter(config, sid)
    steps = tuple(f"第 {index} 步" for index in range(13))
    snapshot = pm.submit(config, sid, steps, editing=False)
    assert len(snapshot.steps) == 13
    artifact = json.loads(snapshot.path.read_text(encoding="utf-8"))
    assert artifact.get("limits") is None, artifact

    long_steps = ("很长的步骤。" * 40,)
    other = _session_id()
    pm.enter(config, other)
    assert len(pm.submit(config, other, long_steps, editing=False).steps) == 1


def test_the_user_form_keeps_its_own_limits(config):
    """表单限制是**用户手写**那一档的事，与引擎声明无关（12 步 / 120 字仍拒）。"""
    sid = _session_id()
    pm.enter(config, sid)
    with pytest.raises(pm.PlanModeError):
        pm.submit(config, sid, tuple(f"第 {index} 步" for index in range(pm.MAX_STEPS + 1)))
    with pytest.raises(pm.PlanModeError):
        pm.submit(config, sid, ("甲" * (pm.MAX_STEP_CHARS + 1),))
    # 表单那一档也把"当时生效的界"记下来：读回不需要另一套判据。
    other = _session_id()
    pm.enter(config, other)
    assert len(pm.submit(config, other, ("一", "二")).steps) == 2
    artifact = json.loads(pm.snapshot(config, other).path.read_text(encoding="utf-8"))
    assert artifact["limits"] == {"maxItems": pm.MAX_STEPS,
                                  "maxItemChars": pm.MAX_STEP_CHARS}, artifact


# ---------------------------------------------------------------- 3. 读回：按记下的那一份
def test_a_recorded_narrow_bound_survives_a_hand_edit(config):
    """文件被手改多了一条：读回按**记下的**界截，不用模块常数。"""
    sid = _session_id()
    pm.enter(config, sid)
    snapshot = pm.submit(config, sid, ("一", "二", "三"), editing=False, limits=DECLARED)
    artifact = json.loads(snapshot.path.read_text(encoding="utf-8"))
    artifact["steps"].append("手加的一条")
    snapshot.path.write_text(json.dumps(artifact, ensure_ascii=False), encoding="utf-8")
    assert len(pm.snapshot(config, sid).steps) == 3, "记下的界是 3，读回就该是 3"


# ---------------------------------------------------------------- 4. 桥：真面板
class _Panel(QWidget):
    _busy = False
    config = None

    def __init__(self, config, session_id):
        super().__init__()
        self.config = config
        self._problems = {}
        self._session = session_id
        self.refreshed = 0

    def _current_session_id(self):
        return self._session

    def plan_state(self):
        return pm.state_of(self.config, self._session)

    def _set_problem(self, key, message, detail=""):
        self._problems[key] = (message, detail)

    def _clear_problem(self, key):
        self._problems.pop(key, None)

    def _refresh_plan_ui(self):
        self.refreshed += 1


class _Lane:
    def __init__(self, panel, snapshot):
        self.panel = panel
        self._snapshot = snapshot

    def plan_snapshot(self):
        return self._snapshot


def test_the_bridge_carries_the_engines_declaration_into_the_plan_store(config):
    """13 步在**声明为 13** 的引擎下能上卡：桥把声明的界原样交给计划状态机。"""
    from pet.assistant import harness_lane as lane_mod

    app = QApplication.instance() or QApplication([])
    sid = _session_id()
    pm.enter(config, sid)
    panel = _Panel(config, sid)
    wide = {"maxItems": 13, "maxItemChars": 12, "maxIdChars": 9}
    described = proj.parse_plan_snapshot(_snapshot(
        [{"id": str(index), "text": "做点事", "status": "pending"} for index in range(13)],
        wide))
    assert described.ok, described.error
    lane = _Lane(panel, described)
    lane_mod.HarnessLane._adopt_harness_plan(lane)

    assert lane_mod.PROBLEM_PLAN_ADOPT not in panel._problems, panel._problems
    stored = pm.snapshot(config, sid)
    assert len(stored.steps) == 13, "引擎声明 13 步，产品就该收 13 步"
    recorded = json.loads(stored.path.read_text(encoding="utf-8"))["limits"]
    assert recorded == wide, ("落盘的界必须是引擎声明的那一份（不是产品自己的数字）", recorded)

    # 真被拒时（凭据一步：安全判据，对模型也一样）要说给用户听，不是只写警告。
    sid = _session_id()
    pm.enter(config, sid)
    panel2 = _Panel(config, sid)
    credential = proj.parse_plan_snapshot(_snapshot(
        [{"id": "1", "text": "用 sk-abcdef0123456789abcdef0123456789 登录",
          "status": "pending"}],
        {"maxItems": 13, "maxItemChars": 400, "maxIdChars": 9}))
    assert credential.ok, credential.error
    lane2 = _Lane(panel2, credential)
    lane_mod.HarnessLane._adopt_harness_plan(lane2)
    problems = getattr(panel2, "_problems", {})
    assert lane_mod.PROBLEM_PLAN_ADOPT in problems, problems
    assert "凭据" in str(problems[lane_mod.PROBLEM_PLAN_ADOPT][-1]), problems
    panel.close()
    panel2.close()
    app.processEvents()


# ---------------------------------------------------------------- 5. 走线：真引擎
_PLAN_TURN = [
    {"text": "", "finishReason": "tool_use",
     "toolCalls": [{"name": "plan.update", "arguments": {"items": [
         {"id": "1", "text": "读文档", "status": "completed"},
         {"id": "2", "text": "写测试", "status": "in_progress"},
         {"id": "3", "text": "改实现", "status": "pending"},
     ]}}]},
    {"text": "done", "finishReason": "stop"},
]


@pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built on this machine")
def test_the_engines_own_answer_carries_the_bounds_it_enforced(tmp_path, config):
    """真引擎写下的计划答案带着**它自己**的界；P 的投影照读、状态机照记。

    这是"服从同一声明"的走线证明：产品这一侧一个数字都不写，读到的就是答案里的那一份。
    旧引擎（声明这一格之前构建的）没有它——那一档走 `None` 的兼容路（不猜），本用例 skip
    并**在 skip 理由里**说明，不冒充通过。
    """
    from pet.harness_client import HarnessClient, SessionIdentity, Submission

    from tests.test_harness_client_support import (
        child_env, harness_binary, isolated, make_identity, write_script,
    )

    with isolated(tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir(parents=True, exist_ok=True)
        identity = make_identity("session:plan-limits")
        client = HarnessClient.open_stdio(
            str(tmp_path / "root"),
            env=child_env(tmp_path),
            script=str(write_script(tmp_path, _PLAN_TURN, name="plan-limits.json")),
            approval="allow",
            workspace=str(workspace),
            extra_args=[],
        )
        try:
            client.attach(identity)
            client.submit(Submission(identity, "submission:plan-limits", {"text": "给个计划"}))
            assert client.wait_for_terminal(identity, timeout=60) is not None
            # 活投影（不是 `.snapshot()`：基类快照没有计划读取器，生产里那条路是
            # `last_view` 上的 `plan_reader`）。
            view = proj.HarnessProjection(client.projection(identity))

            def read_blob(digest, *, offset=0, max_bytes=8192):
                # 与面板那条读口同一个形状（`harness_lane._read_tool_output`）。
                return client.read_blob(digest, offset=int(offset),
                                        max_bytes=int(max_bytes)).text

            snapshot = view.plan_snapshot(read_blob)
            assert snapshot is not None and snapshot.ok, getattr(snapshot, "error", None)
            assert [item.text for item in snapshot.items] == ["读文档", "写测试", "改实现"]
            declared = snapshot.limits
        finally:
            client.close()

    if declared is None:
        pytest.skip("这个 pet-harness 构建没有声明计划的界（声明之前的那一版）：走兼容路")
    assert set(declared) == {"maxItems", "maxItemChars", "maxIdChars"}, declared
    assert all(isinstance(value, int) and value > 0 for value in declared.values()), declared

    sid = _session_id()
    pm.enter(config, sid)
    stored = pm.submit(config, sid, [item.text for item in snapshot.items], editing=False,
                       limits=declared)
    recorded = json.loads(stored.path.read_text(encoding="utf-8"))["limits"]
    assert recorded == declared, ("产物里记的必须是引擎声明的那一份", recorded, declared)


# ---------------------------------------------------------------- 5. 没有第二份数字
def test_the_product_keeps_no_copy_of_the_engines_numbers():
    """修前的两处抄本（`PLAN_MAX_ITEMS=50` / `MAX_READ_STEPS=50`）不许回来。"""
    assert not hasattr(proj, "PLAN_MAX_ITEMS"), "harness_projection 又抄了一份 maxItems"
    assert not hasattr(proj, "PLAN_ITEM_MAX_CHARS"), "harness_projection 又抄了一份 maxItemChars"
    assert not hasattr(pm, "MAX_READ_STEPS"), "plan_mode 又抄了一份读盘条数上限"
    assert not hasattr(pm, "MAX_READ_STEP_CHARS"), "plan_mode 又抄了一份读盘字数上限"
