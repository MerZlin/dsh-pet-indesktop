# -*- coding: utf-8 -*-
"""回合队列（W9-UX §3.13）：回合进行中提交的消息**排队**，不丢、不打断。

为什么要有它（用户原话：「我倾向的使用体验是 kimicode+workbuddy 的这种」，本批的
硬要求之一）：K6A 的「忙时插话」把用户又打的字**插进正在跑的这一轮**——那是一种
打断：这句话会改变模型正在做的事。而日常最常见的动作是"再补一件事，等它做完再说"。
Kimi Code 的既有交互是**队列**：回合进行中按回车，消息进队列，本轮收口后按顺序
一条一个回合派发。

2026-11-26：忙时按回车到底走"排队"还是"立即插话"，一度是用户可选的界面偏好。
2026-11-30 A5 撤掉了那个选择（用户原话「这个输入消息按回车就是排队，ctrl+回车才是
插队，不需要你再来什么选项了」）：回车**就是**排队，插话只能由 `Ctrl+Enter` 显式
送来。本模块不碰这个分叉：它只管队列机制，按键由面板分
（`panel.send_message` / `queue_strip._send_from_shortcut`）。

本模块只做纯机制（不 import Qt、不开线程、不读写盘）：

    offer   → 接受（给 message_id）或拒绝（原因码 + 人话）；满队列**不丢旧的**
    take    → 取走队首（一条 = 一个回合）
    remove  → 用户单条撤回（要归还的东西由调用方按 `refs`/`cursor_pos` 还）
    clear   → 全部撤销（只动队列）
    hold    → 用户按了停止：队列保留但**不许自动派发**（停止优先于队列）
    resume  → 用户自己点「发出」：解除 hold（不是自动派发）

三条纪律：

1. **一条就是一个回合**。不合并——合并会把两件不同的请求拼成一句话，用户再也说不清
   哪件事做成了；
2. **顺序即提交顺序**，且只有 `take` 能改变顺序之外的东西；
3. **停止优先**：`hold()` 之后 `take()` 仍然可用（用户手动发），但 `next_auto()`
   一律返回 `None` —— "自动发"与"用户按了停止"不能同时成立。
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field

from . import attachment_ref

#: 队列上限（与 `pet/chat/steering.MAX_ITEMS` 同值：同一种"这一轮还能装几件事"的尺度）。
MAX_ITEMS = 8
#: 单条正文字数上限（超过就拒收并保留输入区——不许悄悄截断用户的话）。
MAX_ITEM_CHARS = 12000

#: 拒绝原因码（稳定字符串：界面、测试、报告都按它检索）。
CODE_EMPTY = "queue_empty"
CODE_FULL = "queue_full"
CODE_TOO_LONG = "queue_item_too_long"
CODE_STALE = "queue_stale_session"


@dataclass(frozen=True)
class ComposerOwner:
    """旧引擎用本地会话，Harness 用线上会话和分支。"""

    session_id: str
    branch_id: str = ""

    @property
    def draft_key(self) -> str:
        if not self.branch_id:
            return self.session_id
        # DraftStore 的键直接进入文件名，不能含线上 id 的冒号。
        return hashlib.sha256(f"{self.session_id}\0{self.branch_id}".encode()).hexdigest()

    def matches(self, identity) -> bool:
        return (self.session_id, self.branch_id) == (identity.session_id, identity.branch_id)


@dataclass(frozen=True)
class QueuedMessage:
    """队列里的一条。`message_id` 是它作为**用户消息**的身份（派发时要用同一个）。

    撤回并编辑（R0）靠 `text` + `raw_text` + `cursor_pos` + `refs` 把这一条**原样**还回
    输入区：

    - `text` / `cursor_pos`：正文与那一刻的光标（`setPlainText` 会把光标打回行首，
      所以位置必须单独记）；`text` 是 `strip()` 之后用来发送/上屏的那一句，`raw_text`
      是用户当时打的**原样**（召回逐字恢复用，游标按它计）；
    - `refs`：入队那一刻的**有界引用**（`attachment_ref.AttachmentRef`：名字 + 内容
      指纹 + 路径）。**路径列表不是证据**——只记路径的话，"撤回"就等于把一份可能已经
      变了的文件静默挂回去。`attachments`（路径）仍留给派发用，两者不互相冒充。
    """

    message_id: str
    text: str
    attachments: tuple = ()
    session_id: str = ""
    #: 这条是怎么进来的：`typed`（用户手打/回车）目前只有这一种，留字段是为了将来
    #: "任务中心重排"之类不会把语义混在一起。
    origin: str = "typed"
    #: 入队那一刻输入区的光标位置（撤回时连它一起还回去）。
    cursor_pos: int = 0
    #: 入队那一刻算出的附件引用（身份 + 指纹），撤回时按它逐个核对后重挂。
    refs: tuple = ()
    #: **未裁剪**的原文（用户当时打的那一份，含首尾空格/换行）。`text` 是 `strip()`
    #: 之后用来发送与上屏的那一句（既有规范不变）；召回走这一份逐字恢复，游标
    #: `cursor_pos` 也是按它计数的。空串 = 没有记录，退回 `text`。
    raw_text: str = ""
    branch_id: str = ""

    @property
    def owner(self) -> ComposerOwner:
        return ComposerOwner(self.session_id, self.branch_id)

    @property
    def display_text(self) -> str:
        """上屏那一句（正文 + 附件名，与 `_send_text` 的 display 口径一致）。"""
        name = ""
        if self.attachments:
            name = attachment_ref.display_block(path.name for path in self.attachments)
        return f"{self.text}{name}"

    def as_chip(self) -> dict:
        """队列条一条的显示形状（首行 + 附件计数，完整正文进 tooltip）。"""
        first = str(self.text or "").strip().splitlines()[0] if str(self.text or "").strip() else ""
        return {
            "message_id": self.message_id,
            "first_line": first,
            "full_text": str(self.text or ""),
            "attachment_count": len(self.attachments),
            "display_text": self.display_text,
        }


@dataclass(frozen=True)
class OfferResult:
    """入队结果：接受给 `message_id`，拒绝给人话与稳定原因码。"""

    accepted: bool
    message_id: str = ""
    code: str = ""
    reason: str = ""


@dataclass
class TurnQueue:
    """一个会话窗自己的队列（不跨窗共享：两个面板的两条队列互不可见）。"""

    max_items: int = MAX_ITEMS
    _items: list = field(default_factory=list)
    #: 用户按过停止：队列保留，但**不许**自动派发（停止优先于队列）。
    _held: bool = False

    # ---- 读数 -----------------------------------------------------------
    def count(self) -> int:
        return len(self._items)

    def items(self) -> tuple:
        return tuple(self._items)

    def texts(self) -> tuple:
        return tuple(item.text for item in self._items)

    def chips(self) -> tuple:
        return tuple(item.as_chip() for item in self._items)

    def is_full(self) -> bool:
        return len(self._items) >= max(1, int(self.max_items))

    def held(self) -> bool:
        return bool(self._held)

    def get(self, message_id) -> QueuedMessage | None:
        key = str(message_id or "")
        for item in self._items:
            if item.message_id == key:
                return item
        return None

    # ---- 改动 -----------------------------------------------------------
    def offer(self, text: str, *, attachments=(), message_id: str = "",
              session_id: str = "", branch_id: str = "", cursor_pos: int = 0, refs=(),
              raw_text: str = "") -> OfferResult:
        """入队。顺序：空 → 太长 → 满（满时**不**丢已排队的任何一条）。

        `text` 会被 `strip()`（发送与上屏的既有规范）；`raw_text` 是用户当时打的那一份，
        **逐字**留着给召回用。两者说的必须是同一句话：`raw_text.strip()` 与 `text`
        不一致（调用方传了另一句）时一律以 `text` 为准，不拿一句无关的原文去冒充。

        只有附件、没有正文的条目与空闲发送同一条口径：有附件就接受，`text` 保持空，
        由派发侧沿用既有的附件 fallback；无正文也无附件仍然拒绝。
        """
        body = str(text or "").strip()
        with_attachments = tuple(attachments or ())
        if not body and not with_attachments:
            return OfferResult(False, code=CODE_EMPTY, reason="没有可排队的内容")
        if len(body) > MAX_ITEM_CHARS:
            return OfferResult(
                False, code=CODE_TOO_LONG,
                reason=f"这一句太长（{len(body)} 字，上限 {MAX_ITEM_CHARS}），没有排队")
        if self.is_full():
            return OfferResult(
                False, code=CODE_FULL,
                reason=f"队列满了（{self.count()}/{self.max_items}）：先发出去或撤掉一条")
        raw = str(raw_text or "")
        if raw.strip() != body:
            raw = body  # 没有对应原文（或原文不是这一句）：逐字恢复就只能是这一句
        item = QueuedMessage(
            message_id=str(message_id or "") or f"queued-{uuid.uuid4().hex[:12]}",
            text=body,
            attachments=with_attachments,
            session_id=str(session_id or ""),
            branch_id=str(branch_id or ""),
            # 光标按**原文**计（召回时还回原文，位置才对得上）。
            cursor_pos=max(0, min(int(cursor_pos or 0), len(raw))),
            refs=tuple(refs or ()),
            raw_text=raw,
        )
        self._items.append(item)
        return OfferResult(True, message_id=item.message_id)

    def take(self) -> QueuedMessage | None:
        """取走队首（一条 = 一个回合）。"""
        if not self._items:
            return None
        return self._items.pop(0)

    def next_auto(self) -> QueuedMessage | None:
        """自动派发能取的那一条：**按了停止就一条都不取**。"""
        if self._held:
            return None
        return self.take()

    def restore(self, item) -> None:
        """派发失败时把这一条**放回队首**（顺序就是用户提交的顺序）。

        为什么放回队首而不是队尾：这一条本来就是"最早提交的那一条"，排到别人后面
        等于悄悄改了用户的顺序；用户会以为后面那件事先做了。
        """
        if item is None:
            return
        self._items.insert(0, item)

    def remove(self, message_id) -> bool:
        key = str(message_id or "")
        for index, item in enumerate(self._items):
            if item.message_id == key:
                del self._items[index]
                return True
        return False

    def remove_at(self, index: int) -> bool:
        try:
            del self._items[int(index)]
        except (IndexError, TypeError, ValueError):
            return False
        return True

    def clear(self) -> int:
        count = len(self._items)
        self._items.clear()
        return count

    def hold(self) -> None:
        """用户按了停止：保留队列，但关掉"自动派发"这条路径。"""
        self._held = True

    def resume(self) -> None:
        """用户自己点「发出」：解除 hold（解除之后那一条由调用方立刻取走）。"""
        self._held = False
