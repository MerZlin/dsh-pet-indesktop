# -*- coding: utf-8 -*-
"""追加预算（D3）：预算耗尽之后，**这一轮**还能再要一次。

台账原文（`4.5-NO-OMISSION-LEDGER-2026-11-18.md` D3）：*"预算耗尽后一次追加预算动作；
现状：`budget_exhausted` 之后用户只能重开一轮、重付上下文"*。用户口径四条：页内动作
（不许弹窗）、点了才追加、写进 durable 记录、**不许**做成永不耗尽。

这个模块是那一件事在**产品侧**的全部规则与文案，零 Qt、零磁盘：

* 什么时候给入口（:func:`offer`）——终态是 `budget_exhausted`、本链还没追加过；
  token 耗尽时，还需引擎确认 token 上限是推导出的，并非调用方显式设定。最终是否受理由
  Harness 的 `decide_budget_top_up` 决定；
* 要追加多少（`TOP_UP_REQUESTS` / `TOP_UP_WALL_CLOCK_MS`）与那句话怎么说
  （:func:`Offer.action_text` / :func:`granted_line`）；
* 被拒之后怎么说（:func:`refusal_text`）——Harness 的拒绝码是闭集，每个码一句人话，
  认不出的码只说"没追加成 + 原因原文"，不冒充任何结论。

三条纪律：

1. **一句"继续"不算说明**。按钮上写清要追加多少（"再给这一轮 8 次请求 / 10 分钟，
   继续"），因为用户点的是一次资源追加，不是一个没有计量单位的动作。
2. **追加只对一轮生效，而且只有一次**（`TOP_UP_LIMIT`）。这一条是"不许永不耗尽"的
   产品侧说法：追加花掉的下一轮跑完再耗尽，入口不再出现；想再要就新开一轮——那是
   另一次计费，不是同一轮续命。
3. **不记成"已追加"的那一半**：`Granted` 只在真的被 Harness 受理之后由接线层记下
   （`harness_lane.grant_budget_top_up`），被拒一次也不许在状态行上留下"已追加"。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping

from ..harness_client.errors import HarnessClientError

TOKEN_GATE_EXPLICIT = "token_gate_is_the_callers"
TOKEN_GATE_UNCONFIRMED = "token_gate_unconfirmed"
TOKEN_GATE_EXPLICIT_TEXT = "这次用完了既定上限，追加不适用，需要你调整上限或新开一轮。"
TOKEN_GATE_UNCONFIRMED_TEXT = "未能确认 token 上限能否追加，可以新开一轮。"

#: 一次追加给多少请求。默认与 Harness 侧常量同值（`BUDGET_TOP_UP_REQUESTS`）：产品
#: 只能**请求**这个数，能不能给由 Harness 判；它给 0 或超出上限就是拒绝，不是悄悄改数。
TOP_UP_REQUESTS = 8

#: 一次追加给多少墙钟（10 分钟，Harness 侧 `BUDGET_TOP_UP_WALL_CLOCK_MS`）。
TOP_UP_WALL_CLOCK_MS = 10 * 60 * 1000

#: 一轮可以追加几次。1 —— 这条常数就是"追加"与"永不耗尽"之间的那条线。
TOP_UP_LIMIT = 1

#: 只有「可追加的显式资源预算」耗尽可能给 top-up 入口。
#: 无进展/重复指纹/连续失败等形状停止是循环本身的问题，多给请求不会解决；
#: 显式 token/费用预算的追加由 Harness 另行判定，产品不先摆一个会被拒的入口。
EXTENDABLE_BUDGET_CODES = frozenset({"budget_user_limit", "budget_wall_clock"})

#: 预算耗尽那个终态值（`harness_projection.TERMINAL_BUDGET` 的同一个词）。
BUDGET_TERMINAL = "budget_exhausted"

#: 提交载荷里那个字段（Harness 侧 `BUDGET_TOP_UP_FIELD`）。
PAYLOAD_FIELD = "budgetTopUp"

#: 只有人能抬高上限（Harness 侧 `BUDGET_TOP_UP_REQUESTED_BY`）。
REQUESTED_BY = "user"

#: 卡与控件名（QSS 与测试都认这一套）。
CARD_OBJECT = "assistant-budget-topup"
CARD_TITLE_OBJECT = "assistant-budget-topup-title"
CARD_TEXT_OBJECT = "assistant-budget-topup-text"
CARD_ACTION_OBJECT = "assistant-budget-topup-action"
CARD_KEEP_OBJECT = "assistant-budget-topup-keep"


def minutes(wall_clock_ms: int) -> int:
    """毫秒 → 分钟（向下取整；写文案用，不参与任何判定）。"""
    try:
        return max(1, int(wall_clock_ms) // 60_000)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class Offer:
    """这一刻该不该给入口，以及给出来的那句话。"""

    stopped_turn_id: str
    requests: int
    wall_clock_ms: int
    title: str
    detail: str
    action_text: str
    keep_text: str


@dataclass(frozen=True)
class Granted:
    """已经受理的一次追加（产品侧记下的那一份；权威在 Harness 的 durable 记录里）。"""

    stopped_turn_id: str
    root_turn_id: str
    requests: int
    wall_clock_ms: int
    #: 追加花在哪一轮上。受理那一刻还没有这个 id（Harness 生成），由第一条视图补上。
    granted_turn_id: str = ""


def raw_codes(view) -> tuple[str, ...]:
    """投影里**原始**原因码（Harness 自己的码，如 `budget_user_limit`）。

    `Projection.reason_codes` 是产品码（做过映射），所以"这一轮是预算停的"这件事只能
    从 `harness_reason_codes` 原文里读；读成产品码会把"预算用完了"认成"没做成"。
    """
    codes: list[str] = []
    for entry in tuple(getattr(view, "harness_reason_codes", ()) or ()):
        if isinstance(entry, dict):
            code = str(entry.get("code") or "")
        else:
            code = str(entry or "")
        if code and code not in codes:
            codes.append(code)
    if not codes:
        for entry in tuple(getattr(view, "reason_codes", ()) or ()):
            code = str(entry or "")
            if code and code not in codes:
                codes.append(code)
    return tuple(codes)


def budget_codes(view) -> tuple[str, ...]:
    return tuple(code for code in raw_codes(view) if code.startswith("budget_"))


def token_gate_stopped(view) -> bool:
    if getattr(view, "terminal_state", "") != BUDGET_TERMINAL:
        return False
    codes = budget_codes(view)
    return bool(codes and codes[0] == "budget_tokens")


def token_top_up_block(client) -> str:
    """Read the same live process budget used by decide_budget_top_up."""
    try:
        facts = client.call("runtime.describe", {})
    except HarnessClientError:
        return TOKEN_GATE_UNCONFIRMED
    limits = facts.get("limits") if isinstance(facts, Mapping) else None
    if not isinstance(limits, Mapping) or "maxTurnTokens" not in limits:
        return TOKEN_GATE_UNCONFIRMED
    ceiling = limits["maxTurnTokens"]
    if ceiling is None:
        return ""
    return TOKEN_GATE_EXPLICIT if type(ceiling) is int and ceiling > 0 else TOKEN_GATE_UNCONFIRMED


def blocked_text(code: str) -> str:
    if code == TOKEN_GATE_EXPLICIT:
        return TOKEN_GATE_EXPLICIT_TEXT
    if code == TOKEN_GATE_UNCONFIRMED:
        return TOKEN_GATE_UNCONFIRMED_TEXT
    return ""


def _granted_covers(granted: Granted | None, turn_id: str) -> bool:
    """这一条链是否已经追加过（`turn_id` 是这一轮的原始回合或追加花掉的那一轮）。"""
    if granted is None or not turn_id:
        return False
    return turn_id in {
        granted.stopped_turn_id,
        granted.root_turn_id,
        granted.granted_turn_id,
    }


def offer(view, granted: Granted | None, *,
          requests: int = TOP_UP_REQUESTS,
          wall_clock_ms: int = TOP_UP_WALL_CLOCK_MS) -> Offer | None:
    """→ 这一刻该给的那张页内入口（``None`` = 不给）。"""
    if view is None or not bool(getattr(view, "is_terminal", False)):
        return None
    if str(getattr(view, "terminal_state", "") or "") != BUDGET_TERMINAL:
        return None
    if not any(code in EXTENDABLE_BUDGET_CODES for code in budget_codes(view)):
        return None
    if token_gate_stopped(view) and getattr(view, "token_top_up_block", None) != "":
        return None
    stopped_turn_id = str(getattr(view, "turn_id", "") or "")
    if not stopped_turn_id:
        # 不知道追加给哪一轮就不能追加：Harness 那边按回合判，猜一个只会被拒。
        return None
    if _granted_covers(granted, stopped_turn_id):
        return None
    amount = int(requests)
    span = int(wall_clock_ms)
    if amount <= 0 or span <= 0:
        return None
    codes = budget_codes(view)
    reasons = {
        "budget_user_limit": "达到本轮追加的请求上限",
        "budget_wall_clock": "达到单轮时长上限",
    }
    reason = next((reasons[code] for code in codes if code in reasons), "本轮可追加的额度已用完")
    summary = " ".join(str(getattr(view, "summary", "") or "").split())
    parts = [reason]
    return Offer(
        stopped_turn_id=stopped_turn_id,
        requests=amount,
        wall_clock_ms=span,
        title=f"本轮额度 · {summary or '预算已用完'}",
        detail="\n".join(parts),
        action_text=f"再给这一轮 {amount} 次请求 / {minutes(span)} 分钟，继续",
        keep_text="不加预算，新开一轮",
    )


def ask_payload(offer_: Offer) -> dict:
    """提交用的载荷片段（Harness 按 `stoppedTurnId` 找那一轮的终态记录）。"""
    return {
        "requests": int(offer_.requests),
        "wallClockMs": int(offer_.wall_clock_ms),
        "stoppedTurnId": str(offer_.stopped_turn_id),
        "requestedBy": REQUESTED_BY,
    }


def record(granted: Granted | None, stopped_turn_id: str, requests: int,
           wall_clock_ms: int) -> Granted:
    """受理之后记下这一次追加（链的根永远是**第一次**被追加的那一轮）。"""
    root = granted.root_turn_id if granted is not None else str(stopped_turn_id)
    return Granted(
        stopped_turn_id=str(stopped_turn_id),
        root_turn_id=str(root),
        requests=int(requests),
        wall_clock_ms=int(wall_clock_ms),
    )


def attach_turn(granted: Granted | None, turn_id: str) -> Granted | None:
    """把"追加花在哪一轮上"补进记录（第一条视图到达时调用一次）。"""
    if granted is None or not turn_id or granted.granted_turn_id:
        return granted
    if turn_id in (granted.stopped_turn_id, granted.root_turn_id):
        return granted
    return replace(granted, granted_turn_id=str(turn_id))


def granted_line(granted: Granted | None) -> str:
    """状态行那一句（台账要求逐字可见的那一句）。没有追加过就是空串。"""
    if granted is None:
        return ""
    return f"本轮已追加 1 次：+{int(granted.requests)} 请求"


def _refusal_sentences() -> dict:
    return {
        "already_granted": "这一轮已经追加过一次了。再要更多请新开一轮（那会重新计费上下文）。",
        "not_budget_stopped": "这一轮不是预算停的，没有可以追加的额度。",
        "not_requested_by_user": "追加预算只能由人来点，程序不能自己抬高上限。",
        "requests_too_large": "要的请求数超过了一次追加的上限。",
        "wall_clock_too_large": "要的时长超过了一次追加的上限。",
        TOKEN_GATE_EXPLICIT: TOKEN_GATE_EXPLICIT_TEXT,
        "unknown_stopped_turn": "执行引擎找不到这一轮（可能已经被清理或换了分支）。",
        "empty_ask": "这次追加没有写清要加多少。",
        "ledger_unwritable": "追加记录写不进磁盘，所以这次没有追加（记不住的追加不算数）。",
    }


def refusal_text(code: str, detail: str = "") -> str:
    """Harness 的拒绝码 → 一句人话；认不出的码只说事实，不冒充结论。"""
    known = _refusal_sentences()
    key = str(code or "").strip()
    sentence = known.get(key)
    if sentence is None:
        sentence = f"执行引擎没有受理这次追加（{key or '没有给出原因'}）。"
    extra = " ".join(str(detail or "").split())
    return f"{sentence} {extra}".strip()


def refusal_code_from_error(error) -> str:
    """从一次提交失败里认出 Harness 的拒绝码（认不出就是空串）。

    Harness 的拒绝是 JSON-RPC 错误（`-32602 invalid_params` + `data.reason`），产品侧的
    客户端把它包成 `HarnessRpcError`，`data` 原样带出来。这里先读 `data.reason`，再退回
    错误文本里出现过的已知码；两条都认不出就返回空串——认不出时编一个理由比不说更糟。
    """
    known = _refusal_sentences()
    data = getattr(error, "data", None)
    code = ""
    if isinstance(data, dict):
        code = str(data.get("reason") or "")
    if code in known:
        return code
    text = str(error or "")
    for candidate in known:
        if candidate in text:
            return candidate
    # 空串不是码，但 `data.reason` 里可能有本模块还不认识的码（Harness 加了新理由）：
    # 原样带出去，让 `refusal_text` 说"执行引擎没有受理这次追加（<码>）"。
    return code
