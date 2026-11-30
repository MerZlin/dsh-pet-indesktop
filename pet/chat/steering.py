# -*- coding: utf-8 -*-
"""K6A 忙时插话（steering）：一轮对话里**补充输入**的纯机制。

这个模块只做一件事：回合还在跑的时候，把用户又打的字（可带附件）送到"下一次
模型请求之前"的安全边界，并把"送没送到"说清楚。它不 import Qt、不 import 助手层、
不新增线程/轮询/网络请求——入队、拒绝、取消全是本地内存操作。

状态迁移都在同一把锁里原子完成，其中"发出"是**两阶段**的（K6A-FIX，P1-1）：

    offer          → 接受（给 message_id）或拒绝（给原因码 + 人话）
    claim          → 把待发的补充**占用**给一次即将发出的请求；**不是**已发出
    commit         → 与 cancel 的原子仲裁：没取消才算 `sent`（这次请求确实带上了它），
                     取消先到则退回 pending，调用方据此不发请求
    nack           → 显式退回（决定不发了）
    take_followup  → 把剩下的（含悬空 claim）合并成**一个**后续回合，然后关掉队列
    cancel         → 停止优先：之后 claim/followup 一律空，**未提交**的交回调用方保留

为什么必须两阶段：`drain` 一取走就记"已注入"，而请求可能在取消之后才发出去
（甚至根本发不出去）——那是"冒充模型已经看到"。现在只有 `commit` 成功的那些算
`sent`，对外文案也只能说"已随本轮请求发出"，不说"模型已经看到"。

绑定身份：队列属于**一个**回合（`turn_id` = 那条用户消息的 id）与**一个**会话。
拿错了队列、旧回合、别的会话来 offer/claim 只会被拒绝，不会串台。

两个必须分开的形态（合同 §状态与不变量 9）：

* ``planner_message``：**纯文本**。规划请求不带多模态段，图片只报张数；
* ``answer_message``：与主消息同一条形状（文本段 + 既有 ``image_url`` 段）。

一条补充一旦 commit 成功（= 已经随某次请求发出），就必须同时进入 planner 与最终回答的
**工作副本**（各一次），所以调用方用 :func:`append_to_messages` 而不是自己往列表里塞。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass

#: 上限（合同 §状态与不变量 2）：条数 / 单条模型内容 / 本轮合计。
MAX_ITEMS = 8
MAX_ITEM_CHARS = 12000
MAX_TOTAL_CHARS = 24000

#: 拒绝原因码（稳定字符串：界面、测试、报告都按它检索）。
CODE_EMPTY = "steering_empty"
CODE_ITEM_TOO_LONG = "steering_item_too_long"
CODE_FULL = "steering_full"
CODE_TOTAL_TOO_LONG = "steering_total_too_long"
CODE_CLOSED = "steering_closed"
CODE_STALE = "steering_stale_turn"
CODE_DUPLICATE = "steering_duplicate"

#: provider → 界面的结构化事件 kind。事件正文只放 message id，**绝不放补充原文**
#: （队列/状态行/审计不新增原文日志）。
STEERING_EVENT_KIND = "steering"


@dataclass(frozen=True)
class Supplement:
    """一条补充。`message_id` 是它作为**用户消息**的身份，由队列生成、界面负责落盘。"""

    message_id: str
    display_text: str
    request_text: str
    images: tuple = ()

    def planner_message(self) -> dict:
        """规划请求用的文本形态：图片只报张数，绝不把 `image_url` 发给非视觉请求。"""
        text = self.request_text
        if self.images:
            text = f"{text}\n\n[附件图片 {len(self.images)} 张]"
        return {"role": "user", "content": text}

    def answer_message(self) -> dict:
        """最终回答用的形态：与主消息一致的多模态段（没有图时就是纯文本）。"""
        if not self.images:
            return {"role": "user", "content": self.request_text}
        return {"role": "user", "content": [
            {"type": "text", "text": self.request_text},
            *[dict(image) for image in self.images],
        ]}


@dataclass(frozen=True)
class OfferResult:
    """一次入队的结果。被拒时 `code` 是稳定原因码、`reason` 是直接能上屏的人话。"""

    accepted: bool
    message_id: str = ""
    code: str = ""
    reason: str = ""
    pending: int = 0


def append_to_messages(messages, items, *, planner: bool = False) -> list:
    """把补充挂到**工作副本**上：返回新列表，调用方的 `messages` 一个字节都不动。"""
    out = list(messages)
    for item in items:
        out.append(item.planner_message() if planner else item.answer_message())
    return out


class SteeringQueue:
    """一个回合的补充队列（线程安全；provider 在生成线程 drain，界面在 GUI 线程 offer）。"""

    def __init__(self, turn_id, *, session_id="", max_items=MAX_ITEMS,
                 max_item_chars=MAX_ITEM_CHARS, max_total_chars=MAX_TOTAL_CHARS):
        self._lock = threading.Lock()
        self._turn_id = str(turn_id or "")
        self._session_id = str(session_id or "")
        self._max_items = max(1, int(max_items))
        self._max_item_chars = max(1, int(max_item_chars))
        self._max_total_chars = max(1, int(max_total_chars))
        self._pending: list[Supplement] = []
        #: claim_id → 已占用、还没提交的那批（既不算待发，也**不算已发出**）
        self._claims: dict[str, list[Supplement]] = {}
        #: 已经随某次请求发出的（`sent`）；对外只说"发出"，不说"模型已经看到"
        self._sent: list[Supplement] = []
        self._followup: tuple = ()
        self._retained: tuple = ()
        self._known_ids: set[str] = set()
        self._total_chars = 0
        self._cancelled = False
        self._followed_up = False

    # ------------------------------------------------------------ 身份与读数
    @property
    def turn_id(self) -> str:
        return self._turn_id

    @property
    def session_id(self) -> str:
        return self._session_id

    def matches(self, *, turn_id=None, session_id=None) -> bool:
        """这条队列是不是**那个**回合/会话的（省略的参数不参与比较）。"""
        if turn_id is not None and str(turn_id) != self._turn_id:
            return False
        if session_id is not None and str(session_id) != self._session_id:
            return False
        return True

    @property
    def closed(self) -> bool:
        """停止或已经交给后续回合：不再接受新补充。"""
        with self._lock:
            return bool(self._cancelled or self._followed_up)

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return bool(self._cancelled)

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    @property
    def pending_ids(self) -> tuple:
        with self._lock:
            return tuple(item.message_id for item in self._pending)

    @property
    def total_chars(self) -> int:
        with self._lock:
            return self._total_chars

    def injected(self) -> tuple:
        """这一回合**已经随请求发出**的补充（按提交顺序；取消之后照样读得到）。

        注意它不等于"模型已经看到"：请求可能失败、响应未知。文案与状态只按"已发出"说。
        """
        with self._lock:
            return tuple(self._sent)

    def state_of(self, message_id) -> str:
        """一条补充此刻的状态：`pending / claimed / sent / retained / followup / unknown`。

        终态结算（面板保留哪些、哪些算已生效）一律问这里，不靠"我收到过哪些事件"猜：
        事件可能因为消费端被关闭而永远送不到。
        """
        target = str(message_id or "")
        with self._lock:
            if any(item.message_id == target for item in self._sent):
                return "sent"
            if any(item.message_id == target for item in self._pending):
                return "pending"
            for claimed in self._claims.values():
                if any(item.message_id == target for item in claimed):
                    return "claimed"
            if any(item.message_id == target for item in self._retained):
                return "retained"
            if any(item.message_id == target for item in self._followup):
                return "followup"
            return "unknown"

    # ------------------------------------------------------------ 四个迁移
    def offer(self, *, display_text, request_text, images=(), message_id="",
              turn_id=None, session_id=None) -> OfferResult:
        """入队一条补充。

        `display_text` 是上屏/落盘那句（人能看懂的话 + 附件名），`request_text` 是喂给
        模型的那段（带文本附件内容）。校验顺序 = 用户能立刻看懂的那几件事：空 → 回合
        身份 → 已关闭 → 重复 → 条数 → 单条字数 → 合计字数。
        """
        display = str(display_text or "")
        request = str(request_text or "")
        if not request.strip() and not display.strip():
            return OfferResult(False, code=CODE_EMPTY, reason="补充是空的，没有加入",
                               pending=self.pending_count)
        if not self.matches(turn_id=turn_id, session_id=session_id):
            return OfferResult(False, code=CODE_STALE,
                               reason="这句补充不属于当前回合，没有加入",
                               pending=self.pending_count)
        body = request or display
        with self._lock:
            if self._cancelled or self._followed_up:
                return OfferResult(False, code=CODE_CLOSED,
                                   reason="这一轮已经结束了，补充没有加入",
                                   pending=len(self._pending))
            if message_id and (message_id in self._known_ids
                               or any(item.message_id == message_id
                                      for item in self._pending)):
                return OfferResult(False, code=CODE_DUPLICATE,
                                   reason="这句补充已经在队列里了，没有重复加入",
                                   pending=len(self._pending))
            if len(self._pending) >= self._max_items:
                return OfferResult(
                    False, code=CODE_FULL,
                    reason=f"这一轮最多插 {self._max_items} 条补充，先等等它答完",
                    pending=len(self._pending))
            if len(body) > self._max_item_chars:
                return OfferResult(
                    False, code=CODE_ITEM_TOO_LONG,
                    reason=(f"单条补充最多 {self._max_item_chars} 字"
                            f"（这条 {len(body)} 字），没有加入"),
                    pending=len(self._pending))
            if self._total_chars + len(body) > self._max_total_chars:
                return OfferResult(
                    False, code=CODE_TOTAL_TOO_LONG,
                    reason=(f"这一轮补充合计最多 {self._max_total_chars} 字"
                            f"（已用 {self._total_chars} 字），没有加入"),
                    pending=len(self._pending))
            item = Supplement(
                message_id=str(message_id or uuid.uuid4().hex),
                display_text=display or request,
                request_text=body,
                images=tuple(images or ()),
            )
            self._pending.append(item)
            self._known_ids.add(item.message_id)
            self._total_chars += len(body)
            return OfferResult(True, message_id=item.message_id,
                               pending=len(self._pending))

    def claim(self, *, turn_id=None, session_id=None) -> tuple:
        """把待发的补充**占用**给一次即将发出的请求：→ ``(claim_id, items)``。

        占用**不是**已发出：`injected()` / `state_of()` 在提交成功之前都不会把它们算成
        `sent`。只在**完整 step 边界**调用：绝不插在 assistant `tool_calls` 与其 tool
        result 之间。取消/已交后续之后一律空——停止优先。
        """
        if not self.matches(turn_id=turn_id, session_id=session_id):
            return "", ()
        with self._lock:
            if self._cancelled or self._followed_up or not self._pending:
                return "", ()
            items = tuple(self._pending)
            self._pending.clear()
            claim_id = uuid.uuid4().hex
            self._claims[claim_id] = list(items)
            return claim_id, items

    def commit(self, claim_id, *, cancelled=False) -> bool:
        """提交仲裁：这批补充是否随这次请求发出。→ True=已发出（`sent`）。

        `cancelled` 让调用方把"生成线程看到的取消"一起带进同一把锁里裁决：

        * 取消（面板的 `cancel()` 或 `cancel_event`）先到 → 退回待发、返回 False，
          调用方据此**不发**这次请求；
        * 取消没到 → 记 `sent`，返回 True。此后到达的停止不再撤回这次请求
          （撤回会与"已发出"的记账矛盾）。
        """
        target = str(claim_id or "")
        if not target:
            return False
        with self._lock:
            items = self._claims.get(target)
            if items is None:
                return False
            del self._claims[target]
            if cancelled or self._cancelled or self._followed_up:
                self._pending[:0] = items
                return False
            self._sent.extend(items)
            return True

    def nack(self, claim_id) -> tuple:
        """显式退回一批已占用但决定不发的补充（回到待发，等终态结算）。"""
        with self._lock:
            items = self._claims.pop(str(claim_id or ""), None)
            if items is None:
                return ()
            self._pending[:0] = items
            return tuple(items)

    def take_followup(self, *, turn_id=None, session_id=None) -> tuple:
        """把剩下的补充（含还没提交的悬空占用）合并成**一个**后续回合，然后关掉队列。"""
        if not self.matches(turn_id=turn_id, session_id=session_id):
            return ()
        with self._lock:
            if self._cancelled or self._followed_up:
                return ()
            items = list(self._pending)
            self._pending.clear()
            for claimed in self._claims.values():
                items.extend(claimed)
            self._claims.clear()
            self._followed_up = True
            self._followup = tuple(items)
            return self._followup

    def cancel(self) -> tuple:
        """停止优先：交回**还没发出**的补充（界面据此保留，不静默丢）。幂等。

        只收编"待发 + 占用但未提交"的那些；**已经提交（`sent`）的一条都不碰**——
        否则同一条会同时算"已发出"和"没生效"。
        """
        with self._lock:
            self._cancelled = True
            kept = list(self._pending)
            self._pending.clear()
            for claimed in self._claims.values():
                kept.extend(claimed)
            self._claims.clear()
            self._retained = tuple(kept)
            return self._retained

    @property
    def retained(self) -> tuple:
        """取消时交回过的那些补充（停止/失败路径的"已保留但没生效"）。"""
        with self._lock:
            return tuple(self._retained)

    @property
    def followup_batch(self) -> tuple:
        """已交给后续回合的那一批（供诊断；正常路径由 `take_followup` 返回）。"""
        with self._lock:
            return tuple(self._followup)
