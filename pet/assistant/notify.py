# -*- coding: utf-8 -*-
"""助手后台交付通知：**判定、文案与已有出口接线**（助手 4.5 收尾批 B4）。

窗口隐藏/最小化时把活干完，用户在别处，看不到结果；这时给一条轻通知，点一下
回到那一轮。判定与文案保持纯函数，整个模块不导入 Qt：

1. :func:`should_notify` —— 「这一轮该不该弹」的**全部**理由都收敛在这一个布尔
   函数里：写盘确认 / 窗口在不在前台 / 用户关没关系统通知 / 免打扰。
2. :func:`build_notice` —— 弹什么：标题 + 正文 + 点击要用的最小字段
   （`instance_id` / `session_id` / `turn_id` / `outcome`，四个都从既有事实取）。

三条不许越界的纪律：

* **写盘没确认就绝不通知**（`delivered=False` → `False`）。"成功"这个词只能由
  已经落盘的事实说；这一轮写盘没确认时，面板照旧标「保存失败 · 窗口已保留」，
  绝不在这里补一句"做完了"。
* **前台不打扰**：窗口可见且没最小化，用户当场就看见结果了，多一条右下角气泡
  只是噪音。
* **静默失败是更安全的方向**：用户关掉的开关就是关掉的，免打扰期间也不弹；
  拿不到某项事实时一律按"不通知"处理（宁可漏一条，也不要在用户明确说过
  "别打扰我"的时候打扰他）。

面板在写盘确认之后调用 :meth:`DeliveryNoticeMixin._notify_delivery`。Mixin 负责
按回合占位、读窗口与配置事实，再走注入的 `AppShell.system_notify` 出口；点击走
`entry.reveal_session`（打开该实例面板 + 切回那一轮所在的会话）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..chat import terminal_reason as reason
from . import terminal_report
from . import turn_journal as journal

log = logging.getLogger(__name__)

#: 通知卡片的标题（与面板标题同一个名字，不新造品牌词）。
TITLE = "肥鱼助手"

#: 「已通知过」记录的默认上限（一轮一条，64 轮足够挡住任何重复回调）。
NOTICE_MEMORY = 64

#: 正文尾巴：每条都在告诉用户"点一下能回到哪"（通知的价值全在这一步）。
_TAIL = "，点一下回到那一轮结果"
#: 失败时的尾巴说的是"看现场"——那才是用户点进去要做的事。
_FAILED_TAIL = "，点一下回到那一轮看现场"

_FAILED_BODY = "这一轮没做成" + _FAILED_TAIL
_STOPPED_BODY = "这一轮按你的要求停下了" + _TAIL
_DONE_BODY = "这一轮做完了" + _TAIL
_ENDED_BODY = "这一轮结束了" + _TAIL

#: 桌宠那句短话（同一份事实的短说法）：它只许**重复**正文已经说过的事，绝不自己
#: 加一句新的结论。**为什么不再带「点我看」**：气泡下面会有一颗按钮（`pet_voice.
#: CLICK_LABEL` = 「点我看」），句子里再说一遍就是同一句话摆两道——桌宠说话短一点，
#: 动作交给那颗按钮。
#:
#: 另外四条都**与这一轮干的是哪一类活无关**（第二轮复审 P1-6）：原来那句「整理好了」
#: 只对"整理文件"这一类活成立，用户查完天气、陪聊结束之后桌宠头上也冒同一句，一个陪伴
#: 产品的口吻当场出戏。桌面上那个人只说"这一轮怎么了"，不报任务名；也**不**用
#: 「完成 / 成功」这种系统口吻，**不**靠语气词或颜文字充可爱（那样只会显得廉价）。
SHORT_DONE = "弄好了"
SHORT_FAILED = "这轮没成"
SHORT_STOPPED = "按你说的停下了"
SHORT_ENDED = "这轮结束了"

#: 正常回复结束的状态行措辞（从措辞表取，不复制字面量）。
_NORMAL_STATE = terminal_report.state_text_for(journal.REASON_NORMAL_END)


def should_notify(*, delivered: bool, hidden: bool, minimized: bool,
                  enabled: bool, quiet: bool) -> bool:
    """这一轮该不该弹后台交付通知（五条理由，顺序即拒绝优先级）。

    :param delivered: 写盘与交付确认**都已经成功**（未确认一律不通知）。
    :param hidden: 面板被隐藏（`isHidden()`）。
    :param minimized: 面板被最小化（最小化时 `isVisible()` 仍为真，必须单独看）。
    :param enabled: 用户开着「系统通知」（`system_notifications_enabled`）。
    :param quiet: 免打扰 / 专注助手命中（`window_alerts.quiet_suppressed` 同一份口径）。
    """
    if not delivered:
        return False   # 写盘没确认：不许通知成功
    if not (hidden or minimized):
        return False   # 前台可见：不打扰
    if not enabled:
        return False   # 用户关了系统通知
    if quiet:
        return False   # 免打扰 / 专注助手
    return True


@dataclass(frozen=True)
class Notice:
    """一条通知的**全部**内容：要显示的（title/body）与点击要用的（四个 id）。"""

    instance_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    outcome: str = ""
    code: str = ""
    title: str = ""
    body: str = ""


def _body(outcome: str, code: str) -> str:
    """正文：四值说"这一轮怎么了"，原因码说"以什么方式结束的"（措辞与状态行同源）。

    原因码比四值更具体，所以它优先：截断/轮数上限/部分做成这些都不许被一句
    「做完了」盖过去（正常回复结束那一句才配说「做完了」）。
    """
    value = str(outcome or "")
    code = str(code or "")
    # 「没人判过」与「判过没通过」是相反的两句话（D4.5-A8）。四值仍是 failed，但正文
    # 必须说"无法判定"，否则用户在自己的回答从没被检查过时读到「没做成」——那是替一个
    # 不存在的判据下结论。
    if code in (reason.REASON_VERIFICATION_INCONCLUSIVE, reason.REASON_STATE_UNKNOWN):
        # 两个都是"这一轮没有可用的结论"：一个说缺判据，一个说连码都认不出。它们都
        # 不许被终态兜底成「没做成」（D4.5-A8 开口-1）。
        return f"{terminal_report.state_text_for(code)}{_TAIL}"
    # 用户自己按的停止由四值说清（"这一轮按你的要求停下了" 是真的），不因为多一个
    # 认不出的码就改口径。
    if value == journal.OUTCOME_STOPPED:
        return _STOPPED_BODY
    # 完成与否**只由四值 + "有没有更具体的码"决定**（D4.5-A8 开口-1）。以前这里靠
    # "`state_text_for(code)` 是否等于正常结束那一句"来判断：那个缺省值一旦从"完成"
    # 改成"状态未知"，完成通知就会被说成没做成；反过来它也的确会把一个认不出的码
    # 当成完成。两个方向都要堵住。
    if not code or code == journal.REASON_NORMAL_END:
        return _DONE_BODY if value == journal.OUTCOME_COMPLETED else _ENDED_BODY
    if not terminal_report.is_known_code(code):
        # 认不出的码：说"状态未知"，原始码点进去能查。既不说做成，也不冒充失败。
        return f"{terminal_report.state_text_for(code)}{_TAIL}"
    if value == journal.OUTCOME_FAILED:
        return _FAILED_BODY
    state = terminal_report.state_text_for(code)
    if state and state != _NORMAL_STATE:
        return f"{state}{_TAIL}"
    if value == journal.OUTCOME_COMPLETED:
        return _DONE_BODY
    return _ENDED_BODY


def build_notice(*, instance_id="", session_id="", turn_id="", outcome="",
                 code="") -> Notice:
    """→ 一条 :class:`Notice`（纯函数：同样的输入永远同样的通知）。"""
    return Notice(
        instance_id=str(instance_id or ""),
        session_id=str(session_id or ""),
        turn_id=str(turn_id or ""),
        outcome=str(outcome or ""),
        code=str(code or ""),
        title=TITLE,
        body=_body(outcome, code),
    )


def short_phrase(body: str) -> str:
    """通知正文 → 桌宠头顶那句短话（**同一份事实**的短说法）。

    气泡只有一行字，装不下通知那整句尾巴，但"这一轮怎么了"一个字都不许改口径：
    正文说「没做成」就不许说那句"做完了"的短话，正文没说「做完了」也不许替它说。
    所以这里只认 `_body` 自己写出来的那几个词——措辞的真源仍在这一模块里（含每一句
    与场景无关这一条），不另起一套判断。
    """
    text = str(body or "")
    if "没做成" in text:
        return SHORT_FAILED
    if "停下了" in text:
        return SHORT_STOPPED
    if "做完了" in text:
        return SHORT_DONE
    return SHORT_ENDED


class OncePerTurn:
    """「这一轮已经发过通知」的有界记录：**先占位再发**，重复回调不补第二条。

    与 `_release_notified` 同一套写法（先置位、再动作），只是这里要按回合记账，
    而且必须有界——否则一条常驻进程的进程级记录会随回合数无界增长。
    """

    def __init__(self, limit: int = NOTICE_MEMORY) -> None:
        self._limit = max(1, int(limit))
        self._seen: dict[str, None] = {}

    def claim(self, turn_id: str) -> bool:
        """占位：第一次见到这一轮返回 True（可以发），之后一律 False。"""
        key = str(turn_id or "")
        if not key:
            return False   # 认不出是哪一轮：发出去也点不回来，不发
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > self._limit:
            self._seen.pop(next(iter(self._seen)))
        return True

    def __len__(self) -> int:
        return len(self._seen)


class DeliveryNoticeMixin:
    """Consume a confirmed delivery and notify through the panel’s injected callbacks."""

    def _bind_delivery_notice(self, notifier, reveal_session) -> None:
        # B4：后台交付通知的两个注入口，都由 `entry.open_panel` 给（缺了就退化成
        # "不发、不报错"）。`notifier` 是既有的 `AppShell.system_notify`，
        # `reveal_session(session_id)` 是 `entry.reveal_session` 绑到这个实例上的
        # 偏函数——面板自己不认识 `PetInstance`，也不新造第二套通知实现。
        self._system_notifier = notifier if callable(notifier) else None
        self._reveal_session = reveal_session if callable(reveal_session) else None
        #: 已经为哪些回合发过通知（先占位再发；有界，见 `notify.OncePerTurn`）。
        self._delivery_notices = OncePerTurn()

    def _notify_delivery(self, turn_id: str, state: dict) -> None:
        """后台交付通知：**写盘已确认之后**才走到这里（见 `_poll_delivery_barrier`）。

        幂等靠自己的占位记录（`notify.OncePerTurn`，先占位再发），不靠屏障字典
        ——屏障在成功分支已经被 pop，重复回调照理进不来，但"照理"不算证据。

        **占位在判定之前**：写盘确认的那一刻就是这一轮唯一一次通知机会，迟到的
        同一条回调不再是一次机会（否则用户可能在几分钟后、恰好隐藏窗口时被一条
        早就过期的通知打扰）。发不发由 `notify.should_notify` 一处决定。

        发射失败只记日志：`_delivery_barriers` 已 pop、终态裁决已结算，交付成功
        这个事实不许被一条旁路通知改写。
        """
        if state.get("journal") is None:
            return   # 没有流水就没有可回跳的那一轮（载荷里的 turn_id 会是空的）
        try:
            if not self._delivery_notices.claim(turn_id):
                return
            self._emit_delivery_notice(turn_id, state)
        except Exception:  # noqa: BLE001 - 通知是旁路，坏了不许影响交付结果
            log.exception("后台交付通知发射失败（已忽略，交付结果不受影响）")

    def _emit_delivery_notice(self, turn_id: str, state: dict) -> None:
        """判定 + 载荷 + 交给既有出口（三件事都在这一屏里，读起来是一条链）。"""
        if not should_notify(
                delivered=True,
                hidden=self.isHidden(),
                minimized=self.isMinimized(),
                enabled=self._notifications_enabled(),
                quiet=self._quiet_now()):
            return
        notifier = self._system_notifier
        if not callable(notifier):
            return   # 没拿到出口（独立进程/替身）：不发，也不假装发了
        verdict = state.get("verdict")
        notice = build_notice(
            instance_id=str(getattr(self.config, "instance_id", "") or ""),
            session_id=str(state.get("session_id") or ""),
            turn_id=str(turn_id or ""),
            outcome=str(getattr(verdict, "outcome", "") or state.get("outcome") or ""),
            code=str(getattr(verdict, "code", "") or state.get("code") or ""),
        )
        notifier(notice.title, notice.body,
                 on_click=self._notice_click(notice.session_id))

    def _notifications_enabled(self) -> bool:
        """「系统通知」开关（与聊天窗同一个键）；读不到按关闭处理（不打扰）。"""
        try:
            return bool(self.config.get("system_notifications_enabled", True))
        except Exception:  # noqa: BLE001 - 开关不可知就不发
            log.exception("读取系统通知开关失败（按关闭处理）")
            return False

    def _quiet_now(self) -> bool:
        """免打扰是否命中（`window_alerts.quiet_suppressed` 同一份口径）。"""
        # 启动第二刀：`pet.window_alerts` 连带 `pet.quiet_mode` / `pet.window_placement`
        # 一整串，实测 60 ms——但它只在**要发一条后台交付通知**时才需要读。函数级 import。
        from ..window_alerts import quiet_suppressed

        try:
            return bool(quiet_suppressed(self.config))
        except Exception:  # noqa: BLE001 - 静音状态不可知就按免打扰处理
            log.exception("读取免打扰状态失败（按免打扰处理）")
            return True

    def _notice_click(self, session_id: str):
        """点通知的回调：只捕获**注入的那份**回跳，不捕获面板本身。

        面板可能在发完通知之后被延迟释放（隐藏 → 终态 → 释放），所以回调绝不能
        握住 `self`：它拿的是 `entry.reveal_session` 绑在实例上的偏函数，那一边
        会重新走 `open_panel(instance)`，必要时新建一个面板。
        """
        target = self._reveal_session
        if not callable(target):
            return None

        def _click(session_id=session_id, target=target) -> None:
            try:
                target(session_id)
            except Exception:  # noqa: BLE001 - 点通知不许把界面炸掉
                log.exception("点通知回到会话失败（已忽略）")

        return _click


__all__ = [
    "DeliveryNoticeMixin", "NOTICE_MEMORY", "Notice", "OncePerTurn", "TITLE",
    "SHORT_DONE", "SHORT_ENDED", "SHORT_FAILED", "SHORT_STOPPED",
    "build_notice", "short_phrase", "should_notify",
]
