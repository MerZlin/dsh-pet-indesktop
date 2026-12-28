# -*- coding: utf-8 -*-
"""D3（4.5 无遗漏台账）：预算耗尽之后，**这一轮**可以再要一次预算。

用户口径（`4.5-NO-OMISSION-LEDGER-2026-11-18.md` D3）三条：① 终态是
`budget_exhausted` 的回合上给一个**页内**动作（不是弹窗）——「再给这一轮 N 次请求/
N 分钟，继续」；② 点了才追加，追加后能继续跑，不点就保持终态；③ 追加要写进 durable
记录并在状态行如实显示「本轮已追加 1 次：+N 请求」。

本文件钉产品这一半（Rust 那一半在 `crates/pet-harness/tests/h0_w66_budget_top_up.rs`）：

* **什么时候给这个入口**：只有终态是预算耗尽、而且这一条链还没追加过的时候。做完的一轮
  不给、停下的一轮不给、同一轮追加过第二次不给；
* **一句话写得清**：按钮上写的就是要追加的数目（不是「继续」这种没计量单位的词），
  追加过之后状态行写「本轮已追加 1 次：+8 请求」；
* **点下去真的发出去**：提交的载荷里带 `budgetTopUp{stoppedTurnId, requestedBy,
  requests, wallClockMs}`，`stoppedTurnId` 是 Harness 那边的回合 id（不是产品侧那个
  nonce），否则 Harness 会按"这条分支没有这个回合"拒掉；
* **被拒也要说清**：Harness 拒绝的理由（已经追加过、这一轮不是预算停的、请求方不是人…）
  要上状态行，而且**不许**记成本轮已追加。
"""

from __future__ import annotations

import json
import os
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import budget_top_up as top_up_mod  # noqa: E402
from pet.assistant import state_row as state_row_mod  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService  # noqa: E402

app = QApplication.instance() or QApplication([])

BUDGET_STATE = "budget_exhausted"

#: 真引擎那条用例自己说的请求上限（产品默认是 200，见 `harness_session.ASSISTANT_MAX_REQUESTS`）。
#: 比引擎的重复指纹阈值（`max_repeats: 3`）大，才轮得到**请求预算**先到。
SPENT_REQUESTS = 6


# ---------------------------------------------------------------- 假投影 / 假接线


def _view(*, terminal=BUDGET_STATE, codes=("budget_user_limit",),
          turn_id="turn:sub-7", summary="这一轮的预算用完了", can_continue=True,
          can_retry=False, pending_items=(), tools=()):
    """一份只读的投影替身（`harness_lane` 只按属性读它）。"""
    harness_codes = tuple({"code": code, "detail": ""} for code in codes)
    return types.SimpleNamespace(
        terminal_state=terminal,
        is_terminal=bool(terminal),
        turn_id=turn_id,
        reason_codes=tuple(codes),
        harness_reason_codes=harness_codes,
        summary=summary,
        summary_detail="",
        summary_kind="failed",
        can_continue=can_continue,
        can_retry=can_retry,
        pending_items=tuple(pending_items),
        tools=tuple(tools),
        reconcile_pending=(),
        unknown_facts=(),
        tools_total=len(tuple(tools)),
        recovery_offer=lambda: types.SimpleNamespace(
            show=bool(terminal), title="这一轮的预算用完了", detail=summary,
            can_continue=can_continue, can_retry=can_retry),
    )


class _FakeTurn:
    def __init__(self, client):
        self.client = client
        self.identity = types.SimpleNamespace(
            session_id="session:x", branch_id="branch:x", turn_id=None)
        self.context = types.SimpleNamespace(text="")
        self.started = False
        self.closed = False

    def submit(self) -> None:
        pass

    def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True


class _FakeAssistant:
    """只做一件事：把 `submit_turn` 收到的关键字原样记下来。"""

    def __init__(self, workspace, failure=""):
        self.workspace = workspace
        self.model_limits = {}
        self.calls = []
        self.failure = failure

    def available(self) -> bool:
        return True

    def unavailable_reason(self) -> str:
        return ""

    def submit_refusal(self) -> str:
        return ""

    def client(self):
        return object()

    def identity(self, session_id):
        return types.SimpleNamespace(session_id=session_id, branch_id="branch:x", turn_id=None)

    def submit_turn(self, text, **kwargs):
        if self.failure:
            raise RuntimeError(self.failure)
        self.calls.append({"text": text, **kwargs})
        return _FakeTurn(self.client())


def _config(tmp_path):
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", "stdio")
    config.set("assistant_harness_verify", "off")
    config.set("chat_agent_write_root", str(tmp_path / "workspace"))
    return config


def _lane(panel, tmp_path, *, failure=""):
    from pet.assistant import harness_lane as lane_mod

    lane = lane_mod.lane_for(panel)
    assert lane is not None
    lane._assistant = _FakeAssistant(str(tmp_path / "workspace"), failure=failure)
    return lane


# ---------------------------------------------------------------- ① 判定


def test_a_spent_budget_offers_exactly_one_top_up_with_the_numbers_on_the_button():
    """终态是预算耗尽 → 给入口，而且按钮上写的是要追加多少。"""
    offer = top_up_mod.offer(_view(), None)
    assert offer is not None
    assert offer.stopped_turn_id == "turn:sub-7"
    assert offer.requests == top_up_mod.TOP_UP_REQUESTS
    assert offer.wall_clock_ms == top_up_mod.TOP_UP_WALL_CLOCK_MS
    text = offer.action_text
    assert f"{offer.requests} 次请求" in text, text
    assert "10 分钟" in text, text
    assert "继续" in text
    # 一句"继续"没有计量单位，用户不知道点下去花的是什么。
    assert text != "继续"


@pytest.mark.parametrize("terminal", ["completed", "delivered_unverified", "failed", "cancelled", ""])
def test_a_round_that_did_not_spend_its_budget_gets_no_top_up(terminal):
    """做完 / 已交付未核验 / 没做成 / 停下 / 没有终态：都不是"预算用完了"这一档。"""
    assert top_up_mod.offer(_view(terminal=terminal), None) is None


@pytest.mark.parametrize("code", [
    "budget_no_effective_progress",
    "budget_repeat_fingerprint",
    "budget_consecutive_failures",
    "budget_tool_resources",
    "budget_tokens",
])
def test_shape_and_unaddable_budget_stops_do_not_offer_a_request_top_up(code):
    """形状停止（无进展/重复/连续失败）不是多给请求能解决的，不给 top-up 入口。"""
    assert top_up_mod.offer(_view(codes=(code,)), None) is None


def test_the_one_top_up_is_per_round_so_the_chain_has_no_second_entry():
    """同一轮追加过之后不再给入口——追加不是"每次点都给"，那是永不耗尽。"""
    view = _view()
    granted = top_up_mod.record(
        None, view.turn_id, top_up_mod.TOP_UP_REQUESTS, top_up_mod.TOP_UP_WALL_CLOCK_MS)
    assert top_up_mod.offer(view, granted) is None
    # 追加花在下一轮上：那一轮跑完之后**同样**不再给入口（同一条链）。
    landed = top_up_mod.attach_turn(granted, "turn:sub-8")
    assert landed.granted_turn_id == "turn:sub-8"
    assert top_up_mod.offer(_view(turn_id="turn:sub-8"), landed) is None
    # 换一个新回合（用户重新提的一句）就有它自己的那一次。
    assert top_up_mod.offer(_view(turn_id="turn:other-9"), landed) is not None


def test_the_ask_names_the_harness_turn_and_says_who_is_asking():
    """载荷三个必填：追加多少、追加给哪个回合、谁在追加。"""
    offer = top_up_mod.offer(_view(), None)
    payload = top_up_mod.ask_payload(offer)
    assert payload == {
        "requests": offer.requests,
        "wallClockMs": offer.wall_clock_ms,
        "stoppedTurnId": "turn:sub-7",
        "requestedBy": "user",
    }


def test_the_granted_line_says_how_much_was_added():
    """状态行那一句就是台账要求的那一句。"""
    granted = top_up_mod.record(None, "turn:sub-7", 8, 600_000)
    assert top_up_mod.granted_line(granted) == "本轮已追加 1 次：+8 请求"
    # 没追加过就不许冒出一个"追加 0 次"。
    assert top_up_mod.granted_line(None) == ""
    assert state_row_mod.with_top_up("完成", None) == "完成"
    assert state_row_mod.with_top_up("完成", granted) == (
        "完成 · 本轮已追加 1 次：+8 请求")


@pytest.mark.parametrize("code", [
    "already_granted", "not_budget_stopped", "not_requested_by_user",
    "requests_too_large", "wall_clock_too_large", "token_gate_is_the_callers",
    "unknown_stopped_turn", "empty_ask", "ledger_unwritable", "something_new",
])
def test_every_refusal_code_has_its_own_sentence(code):
    """Harness 的拒绝码逐个有话说，而且互不相同（同一个理由一句）。"""
    texts = {other: top_up_mod.refusal_text(other) for other in (
        "already_granted", "not_budget_stopped", "not_requested_by_user",
        "requests_too_large", "wall_clock_too_large", "token_gate_is_the_callers",
        "unknown_stopped_turn", "empty_ask", "ledger_unwritable")}
    assert len(set(texts.values())) == len(texts), texts
    assert top_up_mod.refusal_text(code)
    # 认不出的码不许冒充任何结论，只说"没追加成 + 原因原文"。
    assert top_up_mod.refusal_text("something_new") != texts["already_granted"]


# ---------------------------------------------------------------- ② 面板接线


# ---------------------------------------------------------------- ③ 真机：真 Harness

from tests.test_harness_client_support import harness_binary  # noqa: E402

HARNESS_BINARY = harness_binary()


def _stale_harness_reason() -> str:
    """这台机器上的 Harness 可执行文件是否比"追加预算"那段源码旧；旧 → 跳过理由。

    为什么这算"这台机器跑不了"而不是"测试通过"：旧 Harness 会**静默忽略**
    `budgetTopUp`（那个字段在载荷里是未知键），于是面板的追加动作什么也没追加。这不是
    产品缺陷，是 `面板与 Harness 必须同版` 这条发布约束（`AGENTS.md`）在开发树上的形态：
    可执行文件还没跟着重编。判据是文件时间（`<target>/<profile>/pet-harness.exe` 比
    `crates/*/src/lib.rs` 旧 ⇒ 它不可能含这次改动），只在开发树里成立；打包后没有源码
    可比就照跑。
    """
    binary = HARNESS_BINARY
    if binary is None:
        return ""
    crate = Path(binary).resolve().parent.parent.parent
    sources = [crate / "crates" / "pet-loop" / "src" / "lib.rs",
               crate / "crates" / "pet-harness" / "src" / "lib.rs"]
    present = [path for path in sources if path.is_file()]
    if not present:
        return ""
    newest = max(path.stat().st_mtime for path in present)
    if Path(binary).stat().st_mtime >= newest:
        return ""
    return (
        f"这台机器上的 pet-harness 比本次改动旧（{binary}），旧 Harness 会静默忽略 "
        "`budgetTopUp`；先重编（`cargo build --release -p pet-harness`）再跑这一条"
    )


def _pump(condition, budget: float = 240.0) -> bool:
    import time

    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def _spent_round_script(note, *, requests: int = 32):
    """把一轮的**请求预算**花干净：`requests` 次只读工具轮 + 收尾。

    `serve` 与 `run` 走同一个 `build_config`，所以 `--max-requests` 在 `serve` 上也生效
    （产品侧现在是 200：`harness_session.ASSISTANT_MAX_REQUESTS`）；谁一轮能花多少由
    调用方在那条起进程的参数里说明，脚本只负责把回合数摆够。第 `requests + 1` 个脚本
    回合是循环在预算触发之后**唯一允许**的那次无工具收尾请求——它把话交回来，终态才是
    `budget_exhausted`（而不是"什么都没说就停了"）。

    同一个调用重复到第 4 次会先撞上引擎的 `budget_repeat_fingerprint`
    （`crates/pet-loop/src/progress.rs` 的 `max_repeats: 3`），所以"要把请求预算花满"的
    用例每轮都要换参数（见 :func:`_varied_round_script`）。
    """
    path = str(note).replace("\\", "/")
    turns = []
    for _ in range(requests):
        turns.append({"toolCalls": [{"name": "fs.read", "arguments": {"path": path}}],
                      "finishReason": "tool_use"})
    turns.append({"text": "预算用完了，先把做到的说到这里。", "finishReason": "stop"})
    # 追加之后那一轮：一句话就把事情说完（这一条只验接线，请求上限的证明在 Rust 侧）。
    turns.append({"text": "追加之后做完了。", "finishReason": "stop"})
    return turns


def _varied_round_script(workspace, *, requests: int):
    """每轮读**不同**文件的 `requests` 次工具轮：参数不同，不撞重复指纹。"""
    turns = []
    for index in range(requests):
        note = workspace / f"note-{index:02d}.txt"
        note.write_text(f"panel truth {index}", encoding="utf-8")
        turns.append({"toolCalls": [{"name": "fs.read",
                                     "arguments": {"path": str(note).replace("\\", "/")}}],
                      "finishReason": "tool_use"})
    turns.append({"text": "预算用完了，先把做到的说到这里。", "finishReason": "stop"})
    turns.append({"text": "追加之后做完了。", "finishReason": "stop"})
    return turns
