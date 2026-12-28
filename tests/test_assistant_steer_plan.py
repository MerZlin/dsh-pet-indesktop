# -*- coding: utf-8 -*-
"""转向（steering）之后，**已排定的计划**必须被显式作废或改写，而且用户看得见。

缺陷形态（真实能力矩阵 2026-12-10 · `steer_cancel` R3，六条 journey 里唯一一条
"两套产物并存"的红）：用户在一轮进行中转向「只写清单的前 3 个条目、后缀改 .md，其他
要求照旧」，转向文本确实进了后续请求（`steer-carried-into-a-later-request` 是绿的），
可产物里同时留着旧计划的 6 个 `.txt` 与新的 3 个 `.md`——`steer-artifacts` 因此红。

根因不是"转向丢了"，是**产品没有"作废旧步骤"这件事**：
`HarnessLane.offer_steering` 只把这句话追加成一条 `intentKind=steering` 的提交，
`plan.update` 那份计划一个字节都不动；系统提示里也没有一句"转向 = 改写计划"。

这一批钉住三条（每条都能独立变红）：

1. 转向之后计划被改写（旧步骤消失、新步骤进计划）→ 用户看见一条**回执**，点名作废了
   哪几步、新增了哪几步；
2. 转向之后计划原样没动 → 用户看见一条**常显问题行**，而且不许说成"已改写"；
3. **普通插话/排队不是转向** → 不制定任何"必须改写计划"的义务，屏上什么都不多。

另有两格是 2026-12-11 独立审查指出的假阳性/假对照，单独钉住：

4. **旧步骤原样保留、只在末尾追加新步骤** 不算"已按转向改写"（旧步骤一步都没作废）；
5. **同一轮里的第二次转向不覆盖第一次的基准**：对照永远是"本轮第一次转向前的计划"，
   否则第一次转向改出来的计划会被当成基线，回执凭空消失。

计划本身仍然只有一份事实（本分支日志里最后一次 `plan.update` 的输出，X12）：这里
判的是"转向前后同一份快照变没变"，不新建第二套计划状态。
"""
from __future__ import annotations

import json
import os
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import problem_notice  # noqa: E402

from tests.test_assistant_harness_attachments import _release, _send, _terminal_view  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 转向之前那一份计划（六个 `.txt`，与矩阵里模型真正写下的一致）。
SIX_TXT = (
    "01 青杉港 → steer-out/01.txt",
    "02 白鹭桥 → steer-out/02.txt",
    "03 石榴坡 → steer-out/03.txt",
    "04 银杏路 → steer-out/04.txt",
    "05 山茶湾 → steer-out/05.txt",
    "06 荷花巷 → steer-out/06.txt",
)
#: 转向之后模型照做时应当写下的那一份（前三条、`.md`）。
THREE_MD = (
    "01 青杉港 → steer-out/01.md",
    "02 白鹭桥 → steer-out/02.md",
    "03 石榴坡 → steer-out/03.md",
)
STEER = "改成只写清单的前 3 个条目，文件后缀改为 .md，其他要求照旧。"


# ---------------------------------------------------------------- 小工具
class _Snapshot:
    """`PlanSnapshot` 的最小面：`harness_steer_plan.step_texts` 只读 `ok` 与 `items`。

    `as_todo_items` 是底栏清单的读口（`HarnessLane.plan_items`）：不提供它，面板每刷一次
    清单就记一条"计划读不出来"的 warning——那会把用例自己的噪声读成产品故障。
    """

    ok = True
    error = ""
    turn_id = ""

    def __init__(self, texts):
        self.items = tuple(
            type("_Item", (), {"text": text, "status": "pending"})() for text in texts)

    def as_todo_items(self):
        return [(item.text, item.status) for item in self.items]


def _stub_plan(lane, plan: list) -> None:
    """把"本分支最后一份 `plan.update`"换成可变的 `plan`：转向前后各读一次。"""
    lane._plan_snapshot_checked = lambda: (_Snapshot(list(plan)), "")


def _steer(panel, lane, text: str = STEER) -> bool:
    """忙时**显式插话**（`Ctrl+Enter` 那条路）：面板输入区 → `offer_steering`。

    `_FakeTurn` 没有插话面（它只记"提交了什么"）：补一格记录器，真 `HarnessTurn.steer`
    走的是同一条路（`intentKind=steering` 的提交，不另起回合）。
    """
    if lane.turn is not None and not hasattr(lane.turn, "steer"):
        lane.turn.steer = lambda _text: None
    panel.set_input_text(text)
    accepted = lane.offer_steering()
    app.processEvents()
    return accepted


def _problems(panel) -> dict:
    return dict(getattr(panel, "_problems", {}) or {})


def _notice(panel) -> tuple[str, str]:
    pair = _problems(panel).get(problem_notice.PROBLEM_PLAN_STEER)
    return (("", "") if pair is None else (pair[0], pair[1]))


def _real_snapshot(*texts):
    """真解析器产出的 `PlanSnapshot`（走 `plan.update` 那段字节的同一条路，不手搓对象）。"""
    import json

    from pet.assistant import harness_projection as projection_mod

    payload = {"items": [{"id": f"step-{index}", "text": text, "status": "pending"}
                         for index, text in enumerate(texts, start=1)]}
    return projection_mod.parse_plan_snapshot(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        event_id="event:steer", sequence=11)


def _plan_view(lane, snapshot):
    """一份终态视图，`plan_reader` 是生产那一格（`Projection.plan_reader` 的同名契约）。

    只有"读 `plan.update` 输出字节"这一格换成了现成的快照——快照本身仍由真解析器
    （`harness_projection.parse_plan_snapshot`）产出，判据、lane、问题行都是生产代码。
    """
    view = _terminal_view(lane)
    view.plan_reader = lambda _read: snapshot
    return view


def test_the_shared_instruction_says_a_steer_rewrites_the_plan_and_voids_old_steps():
    """提示词那一半：转向 = 改写计划 + 旧步骤作废 + 说明替换。

    产品侧只能"发现没改写并说出来"（上一条），让模型真的去改写的那句话必须在这段
    共用指令里——它是两条引擎共用的唯一措辞源，不另抄一份到计划模式的说明里。
    """
    from pet.assistant import prompt as prompt_mod

    communication = prompt_mod.COMMUNICATION_CONTEXT
    assert "转向就改写计划" in communication, communication
    assert "作废或改写" in communication, communication
    assert "替换了哪几步" in communication, communication
    # 矩阵 R3 的另一半：旧计划已经产出的东西（那 6 个 `.txt`）也要一并撤掉。
    assert "已经产出的旧产物一并撤掉" in communication, communication
    system = prompt_mod.build_assistant_messages(user_text="改成只写清单前 3 个条目")[0]["content"]
    assert "转向就改写计划" in system, "这句必须真的进 system，不是死常量"


# ---------------------------------------------------------------- 判据本身（纯函数）
def test_the_plan_rewrite_verdict_speaks_only_about_step_texts():
    """判据只看"步骤文本序列变没变"：状态翻转不算改写（把旧步骤标完成，它们还在计划里）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    assert steer_plan_mod.step_texts(_Snapshot(SIX_TXT)) == SIX_TXT
    assert steer_plan_mod.step_texts(None) == ()

    rewritten = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), THREE_MD, wrote_plan=True)
    assert rewritten is not None and rewritten.kind == steer_plan_mod.REWRITTEN
    # 判据是**文本**：`.txt` 那六步在 `.md` 计划里一条都不在了，所以两侧都点名。
    assert rewritten.removed == SIX_TXT
    assert rewritten.added == THREE_MD
    assert "6 步 → 3 步" in rewritten.text, rewritten.text
    assert "不再在计划里" in rewritten.detail and "新进计划" in rewritten.detail
    # 可见那一行也点名（最多两步）+「等 N 步」，用户不悬停就看得见。

    unchanged = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), SIX_TXT, wrote_plan=True)
    assert unchanged is not None and unchanged.kind == steer_plan_mod.MISSING
    assert "已按转向改写" not in unchanged.text


def test_a_longer_plan_is_not_a_rewrite_unless_old_steps_actually_left():
    """计划**变长**不算改写：旧步骤一条不少地留着、新步骤追加在后面 → MISSING。

    这一格就是审查指出的假阳性本身（纯判据层，不经过 lane）：「两份序列不相等」曾等于
    「改写过」，于是"旧六步 + 新三步"被读成「已按转向改写」。真判据是"旧步骤里至少有
    一条真的不在新计划里了"——追加不改旧步骤，所以它必须落到没改写那一侧。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    appended = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), SIX_TXT + THREE_MD, wrote_plan=True)
    assert appended is not None, "有证据就得说话（不是沉默）"
    assert appended.kind == steer_plan_mod.MISSING, (
        "旧步骤原样保留、只追加新步骤，被读成了改写：" + appended.text)
    assert "已按转向改写" not in appended.text
    assert appended.removed == (), appended.removed
    assert appended.added == THREE_MD, appended.added
    assert "追加" in appended.text, appended.text


def test_a_partial_rewrite_names_exactly_the_steps_it_replaced():
    """只换掉其中几步时，点名的是**真被换掉的那几步**（不是整份计划）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    before = ("01 青杉港 → steer-out/01.txt", "02 白鹭桥 → steer-out/02.txt",
              "03 石榴坡 → steer-out/03.txt")
    after = (before[0], "02 白鹭桥 → steer-out/02.md", before[2])
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(before), after, wrote_plan=True)
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN
    assert verdict.removed == (before[1],), verdict.removed
    assert verdict.added == ("02 白鹭桥 → steer-out/02.md",), verdict.added
    assert before[0] not in verdict.detail, verdict.detail
    assert before[1] in verdict.detail, verdict.detail


def test_the_verdict_reads_the_real_projection_snapshot_not_a_test_double():
    """真实 `PlanSnapshot`（投影解析器的产物）走同一条路：替身骗不了这一格。

    计划快照的生产形态由 `harness_projection.parse_plan_snapshot` 给出（Rust
    `plan.update` 的输出字节）。这里用**真解析器**造两份快照，确认判据与措辞在真实对象上
    同样成立——否则用例只能证明"我自己的替身和我自己的判据对得上"。
    """
    import json

    from pet.assistant import harness_projection as projection_mod
    from pet.assistant import harness_steer_plan as steer_plan_mod

    def snapshot(*texts):
        payload = {"items": [{"id": f"step-{index}", "text": text, "status": "pending"}
                             for index, text in enumerate(texts, start=1)]}
        return projection_mod.parse_plan_snapshot(
            json.dumps(payload).encode("utf-8"), event_id="event:7", sequence=7)

    before = steer_plan_mod.step_texts(snapshot(*SIX_TXT))
    after = steer_plan_mod.step_texts(snapshot(*THREE_MD))
    assert before == SIX_TXT and after == THREE_MD
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(before), after, wrote_plan=True)
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN
    # 读不成的快照（投影给 `error`）= 没有可比对的证据，不当成"没有计划"。
    broken = projection_mod.parse_plan_snapshot(b"not json")
    assert steer_plan_mod.step_texts(broken) == ()
    assert steer_plan_mod.judge(
        steer_plan_mod.SteerMark(None), steer_plan_mod.step_texts(broken),
        wrote_plan=False) is None


def test_an_empty_plan_is_not_described_as_unchanged_old_steps():
    """一次计划都没写过：措辞不能是"旧步骤仍然有效"（那是另一档事实）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(()), (), wrote_plan=False)
    assert verdict is not None and verdict.kind == steer_plan_mod.MISSING
    assert "没有写过计划" in verdict.text, verdict.text
    assert "旧步骤仍然有效" not in verdict.text, verdict.text


@pytest.mark.parametrize("before, after", [
    (None, SIX_TXT),                       # 转向那一刻读不成
    (SIX_TXT, None),                       # 结束那一刻读不成
])
def test_no_evidence_is_never_an_accusation(before, after):
    """读不出来 = 没有可比对的证据：既不指控，也不给回执。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    verdict = steer_plan_mod.judge(
        None if before is None else steer_plan_mod.SteerMark(before),
        None if after is None else after,
        wrote_plan=False)
    assert verdict is None


def test_the_receipt_names_a_bounded_number_of_steps():
    """步骤多到一屏放不下时，点名有界 + 「等 N 步」，不把整份计划塞进一行提示。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    many = tuple(f"第 {index} 步" for index in range(1, 13))
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(many), (), wrote_plan=True)
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN
    assert len(verdict.removed) == len(many)
    assert len(verdict.detail.splitlines()) == 1, "回执的明细只占一行"
    assert f"等 {len(many) - steer_plan_mod.MAX_NAMED} 步" in verdict.detail


# ---------------------------------------------------------------- ⑤ 送达回执（Astra §4）
def _steer_returning(lane, receipt, *, text=STEER):
    """把替身的 `steer` 换成"引擎回执"：真 `HarnessTurn.steer` 返回的就是 `SubmitResult`。"""
    lane.turn.steer = lambda _text: types.SimpleNamespace(receipt=receipt)
    return _steer(lane.panel, lane, text)


def _receipt_rows(panel) -> list:
    """会话流里的**留痕行**（`StepBar(action_receipt=True)`）——不是消息、不是工具调用。"""
    from pet.assistant.cards import StepBar

    rows = []
    for index in range(panel.conversation_layout.count()):
        item = panel.conversation_layout.itemAt(index)
        widget = item.widget() if item is not None else None
        if isinstance(widget, StepBar) and getattr(widget, "_action_receipt", False):
            rows.append(widget)
    return rows


# ---------------------------------------------------------------- ⑦ 排队（deferred）的终态对账
def _settled_view(lane, *codes, engine_codes=()):
    """终态视图 + 引擎在原因码里报的送达结论（Astra §4 的终态核对）。"""
    view = _terminal_view(lane)
    view.reason_codes = tuple(codes)
    view.harness_reason_codes = tuple({"code": code} for code in engine_codes)
    return view


def test_the_settlement_rule_reads_only_engine_codes():
    """对账只看引擎原因码：`settle_queued` 对非排队的一律不改判（不重复判一次）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    queued = steer_plan_mod.Delivery(steer_plan_mod.DELIVERY_DEFERRED)
    settled = steer_plan_mod.settle_queued(queued, codes=("steering_drained",))
    assert settled.status == steer_plan_mod.DELIVERY_DRAINED
    assert steer_plan_mod.settle_queued(
        queued, codes=("steering_undelivered",)).void is True
    confirmed = steer_plan_mod.settle_queued(queued)
    assert confirmed.void is True and confirmed.reason == steer_plan_mod.UNCONFIRMED_REASON
    delivered = steer_plan_mod.Delivery(steer_plan_mod.DELIVERY_DRAINED)
    assert steer_plan_mod.settle_queued(delivered) is delivered


# ---------------------------------------------------------------- ⑧ 真实回执链（不替 `turn.steer` 打桩）
class _WireTransport:
    """`HarnessClient` 的替身 transport：写完就当场回一帧（不连任何进程）。"""

    kind = "fake"
    started = True

    def __init__(self) -> None:
        self.written: list = []
        self.respond = None

    def start(self) -> None:
        return None

    def read_available(self, size):
        return b""

    def close(self) -> None:
        return None

    def write(self, data) -> None:
        self.written.append(bytes(data))
        if self.respond is not None:
            frame = json.loads(bytes(data).decode("utf-8").strip().splitlines()[-1])
            self.respond(frame)

    def sent(self) -> dict:
        assert self.written, "一个字节都没写出去"
        return json.loads(self.written[-1].decode("utf-8").strip().splitlines()[-1])


_WIRE_PROFILE = "profile:local"
_HELLO = {
    "kind": "hello",
    "protocolVersion": "ipc/1",
    "minProtocolVersion": "ipc/1",
    "maxProtocolVersion": "ipc/1",
    "instanceId": "instance:steer",
    "instanceEpoch": 1,
    "profileId": _WIRE_PROFILE,
    "featuresAccepted": [],
    "featuresRejected": [],
    "limits": {},
}


def _wire_client(answer):
    """一个**真** `HarnessClient`（只有 transport 是替身）：回帧内容由 `answer` 决定。"""
    from pet.harness_client import client as client_mod

    transport = _WireTransport()

    def reply(frame: dict) -> None:
        payload = _HELLO if frame.get("method") == "hello" else answer
        if callable(payload):
            payload = payload(frame)
        pending = client._pending.get(str(frame["id"]))
        if pending is None:
            return
        if isinstance(payload, dict) and "error" in payload:
            from pet.harness_client.errors import rpc_error_from_payload

            pending.error = rpc_error_from_payload(dict(payload["error"]))
        else:
            pending.result = payload
        pending.event.set()

    transport.respond = reply
    client = client_mod.HarnessClient(
        transport, profile_id=_WIRE_PROFILE, heartbeat_interval=None)
    client.hello = client._handshake(expect_instance=None)
    transport.written.clear()
    return client, transport


# ---------------------------------------------------------------- ⑥ 计划版本（planRevision）
def test_an_old_plan_store_without_a_revision_reads_back_identically():
    """老 store / 老引擎：没有 `planRevision` 这一格 → 判据落回文本那条旧路径，一字不差。

    兼容迁移那一格（Astra §4）：老 plan 读成 revision 0；老回执里根本没有这一格时，
    `plan_revision()` 返回 ``None``——不拿"0"冒充"引擎说这是第 0 版"。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    assert steer_plan_mod.plan_revision({}) is None
    assert steer_plan_mod.plan_revision({"planRevision": None}) is None
    assert steer_plan_mod.plan_revision({"planRevision": "v3"}) is None
    # 报了计划、没报版本号：读成 0（老 plan 的那一格）。
    old = steer_plan_mod.plan_revision({"planRevision": {"planId": "plan:1"}})
    assert old is not None and old.revision == 0 and old.reported is True

    before, after = SIX_TXT, THREE_MD
    legacy = steer_plan_mod.judge(steer_plan_mod.SteerMark(before), after, wrote_plan=True)
    assert legacy is not None and legacy.kind == steer_plan_mod.REWRITTEN
    assert "6 步 → 3 步" in legacy.text
    assert "计划 rev" not in legacy.detail, "没报版本时明细里不许编一个版本号"


def test_plan_revision_diff_decides_the_rewrite_instead_of_the_text_comparison():
    """证据是事件：`planRevision.removed_ids/replaced_ids` 压过文本比较。

    两格都钉住：
    * 文本**看起来一样**、引擎说 `removedIds` 里有第 2 步 → 仍然是被作废/替换（回执点名）；
    * 文本**看起来不一样**（6 步 → 3 步）、引擎说 `changed: false` → 没有改写，
      绝不许因为"两份文本不相等"就报改写。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    steps = ("01 青杉港 → out/01.txt", "02 白鹭桥 → out/02.txt",
             "03 石榴坡 → out/03.txt")
    ids = ("1", "2", "3")
    revision = steer_plan_mod.PlanRevision(
        plan_id="plan:7", revision=2, base_revision=1, changed=True,
        removed_ids=("2",), replaced_ids=("2",))
    same_texts = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(steps, ids), steps, wrote_plan=True, revision=revision)
    assert same_texts is not None and same_texts.kind == steer_plan_mod.REWRITTEN
    assert same_texts.removed == (steps[1],), same_texts.removed
    assert "out/02.txt" in same_texts.detail, same_texts.detail
    assert "计划 rev 2（基于 rev 1）" in same_texts.detail, same_texts.detail

    unchanged = steer_plan_mod.PlanRevision(plan_id="plan:7", revision=3,
                                            base_revision=2, changed=False)
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), THREE_MD, wrote_plan=True, revision=unchanged)
    assert verdict is not None and verdict.kind == steer_plan_mod.MISSING, (
        "引擎说没变，文本却不等——不许据此报改写")
    assert "已按转向改写" not in verdict.text, verdict.text
    assert "引擎判定这份计划没有变" in verdict.detail, verdict.detail

    # 只报了 `changed: false`（没有 plan id / 版本号）也照样算证据：不用等一整套字段。
    only_flag = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), THREE_MD, wrote_plan=True,
        revision=steer_plan_mod.plan_revision({"planRevision": {"changed": False}}))
    assert only_flag is not None and only_flag.kind == steer_plan_mod.MISSING


def test_a_revision_that_predates_the_steer_does_not_veto_the_text_evidence():
    """转向那一刻就已经知道的版本，不能拿它的 `changed: false` 去否决文本证据。

    引擎在回执上可以同时报"当前计划是 rev 2"，而 rev 2 是转向**之前**产生的那一版；
    用它去说"计划没有变"会把这一轮真的改写读成没改写。界线是 `SteerMark.revision`：
    只有**比它新**的那一版才算这一轮变化的证据；正证据（被拿掉的 id）与新旧无关。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    stale = steer_plan_mod.PlanRevision(plan_id="plan:1", revision=2,
                                        base_revision=1, changed=False)
    assert steer_plan_mod.revision_since(stale, 2).changed is None, (
        "不比转向时新的一版不许当这一轮的证据")
    assert steer_plan_mod.revision_since(stale, 1).changed is False, (
        "转向之后才产生的那一版才算数")
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT, revision=2), THREE_MD, wrote_plan=True,
        revision=steer_plan_mod.revision_since(stale, 2))
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN

    stale_ids = steer_plan_mod.PlanRevision(
        plan_id="plan:1", revision=2, changed=False, removed_ids=("3",))
    mark = steer_plan_mod.SteerMark(("a 步", "b 步", "c 步"), ("1", "2", "3"),
                                    revision=2)
    named = steer_plan_mod.judge(
        mark, mark.steps, wrote_plan=True,
        revision=steer_plan_mod.revision_since(stale_ids, 2))
    assert named is not None and named.kind == steer_plan_mod.REWRITTEN
    assert named.removed == ("c 步",), named.removed
