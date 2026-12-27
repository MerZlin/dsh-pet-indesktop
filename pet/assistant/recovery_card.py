# -*- coding: utf-8 -*-
"""崩溃恢复卡：读盘扫描、呈现卡片与继续 / 重试 / 放弃 / 取回补充。

从 `panel.py` 拆出的完整职责（K6B1）：会话加载时按磁盘流水决定要不要弹恢复卡，
以及卡上四个动作的编排。面板只留同名薄钩子，公开行为不变。
"""
from __future__ import annotations

import logging
import uuid

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from . import heavy_imports
from . import theme
from .cards import ROLE_USER, STATE_FAILED
from .problem_notice import PROBLEM_RECOVERY

log = logging.getLogger(__name__)

journal_mod = heavy_imports.lazy_module("pet.assistant.turn_journal")
terminal_report = heavy_imports.lazy_module("pet.assistant.terminal_report")
turn_mod = heavy_imports.lazy_module("pet.assistant.turn")


class _RecoveryCard(QFrame):
    """「上次这一轮没做完」：真实计数 + 继续 / 重试 / 放弃三个显式动作。

    为什么是一张卡而不是一条状态行：这一轮的信息（完成几个、几个结果未知、是否曾
    停止）是**用户做决定要看的证据**，而三个动作是**新的用户授权**（继续/重试会发
    模型请求，放弃只标终态）。塞进状态行会把"证据"和"提示"混成一句，也放不下三个入口。

    文案纪律：只说事实（`turn_journal.recovery_card_text` 给的计数与原因码），不劝、
    不猜、不承诺"能恢复成功"。写不进去的那一轮（`degraded`）不给「继续」——记录
    不完整时不宣称可恢复。
    """

    def __init__(self, parent, *, title: str, detail: str, can_continue: bool,
                 on_continue, on_retry, on_abandon, can_retry: bool = True,
                 on_retrieve=None, has_supplements: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-recovery")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("assistant-recovery-title")
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.DemiBold))
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.title_label)

        self.detail_label = QLabel(detail, self)
        self.detail_label.setObjectName("assistant-recovery-detail")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.detail_label)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.continue_button = self._action(
            "继续这一轮", on_continue, "assistant-recovery-continue",
            "带着上一轮的折叠事实开一个新回合：先核对真实产物，不重放旧动作")
        self.retry_button = self._action(
            "重试", on_retry, "assistant-recovery-retry",
            "用原来那句话重新开一个回合（上一轮保持未完成的历史）")
        self.abandon_button = self._action(
            "放弃", on_abandon, "assistant-recovery-abandon",
            "只在这里标成放弃：不发请求、不动任何文件")
        self.retrieve_button = None
        if on_retrieve is not None and has_supplements:
            self.retrieve_button = self._action(
                "取回补充", on_retrieve, "assistant-recovery-retrieve",
                "把保存下来的补充原话与附件放回输入区（不会自动发送）")
        self.continue_button.setEnabled(bool(can_continue))
        if not can_continue:
            self.continue_button.setToolTip(
                "这一轮的事件记录不完整或不可读，无法据此准确继续；可以重试或放弃。")
        self.retry_button.setEnabled(bool(can_retry))
        if not can_retry:
            self.retry_button.setToolTip(
                "这条会话里已经找不到那一轮的原始用户输入；不能拿另一句话冒充重试，"
                "只能放弃或重开会话。")
        row.addWidget(self.continue_button)
        row.addWidget(self.retry_button)
        if self.retrieve_button is not None:
            row.addWidget(self.retrieve_button)
        row.addWidget(self.abandon_button)
        row.addStretch(1)
        layout.addLayout(row)

    def _action(self, text: str, handler, name: str, tip: str) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setToolTip(tip)
        button.setAccessibleName(text)
        button.setAccessibleDescription(tip)
        button.clicked.connect(lambda _checked=False, fn=handler: fn())
        return button

    def text(self) -> str:
        """卡上两行字的合并视图（测试与证据脚本按它读事实，不读控件内部）。"""
        return f"{self.title_label.text()}\n{self.detail_label.text()}"


def drop_card(panel) -> None:
    """把恢复卡摘掉（幂等）。"""
    card = panel.recovery_card
    panel.recovery_card = None
    panel._recovery_view = None
    panel._recovery_context = {}
    if card is not None:
        panel.conversation_layout.removeWidget(card)
        card.setParent(None)
        card.deleteLater()
        panel._sync_empty_state()


def _recovery_store(panel, session_id: str):
    try:
        return journal_mod.SupplementStore(panel.config, session_id)
    except Exception:  # noqa: BLE001 - 补充存储是旁路
        log.exception("补充存储打开失败")
        return None


def refresh_card(panel) -> None:
    """会话加载/切换时按磁盘流水决定要不要弹恢复卡（只读，零请求零执行）。

    A6 补两条落点：
    * 忙时扫不了 → 记下"欠一次"，本轮收口后由 `maybe_refresh()` 补扫，
      否则"这一轮没做完"的入口要一直等到换会话/重开才出现；
    * 扫不动（恢复记录读不出来 / 目录读不了）→ 在持久问题行上说一句"这一次判断
      不了"。旧版只 `log.exception` 就返回，窗口看起来完全正常。
    """
    drop_card(panel)
    if panel._busy:
        panel._recovery_deferred = True
        return
    panel._recovery_deferred = False
    session_id = panel._current_session_id()
    if not session_id:
        return
    try:
        scan = journal_mod.load_recovery(
            panel.config, session_id,
            workspace_id=turn_mod.workspace_id_now(panel.config))
    except Exception as exc:  # noqa: BLE001 - 恢复是旁路：读不到不拦面板，但**不许沉默**
        log.exception("读取待恢复回合失败（本次不弹恢复卡）")
        panel._set_problem(
            PROBLEM_RECOVERY, terminal_report.RECOVERY_CHECK_FAILED_STATE,
            detail=terminal_report.RECOVERY_CHECK_FAILED_DETAIL
                   + f"\n（{type(exc).__name__}）")
        return
    # 这一次真的读到了（有没有待恢复回合都不影响）：上一条"判断不了"不再成立。
    panel._clear_problem(PROBLEM_RECOVERY)
    if not scan.views:
        return
    view = scan.views[-1]
    title, detail, can_continue = journal_mod.recovery_card_text(view)
    store = _recovery_store(panel, session_id)
    saved = ()
    if store is not None:
        try:
            saved = store.items(view.turn_id)
        except Exception:  # noqa: BLE001
            log.exception("读取待取补充失败")
            saved = ()
    if saved:
        detail += f" · {len(saved)} 条补充原话已保存（可点「取回补充」放回输入区）"
    retry_text = _original_user_text(panel, view)
    if not retry_text:
        detail += " · 找不到这一轮的原始输入，重试不可用"
        can_retry = False
    else:
        can_retry = True
    if scan.truncated or scan.unresolved_total > len(scan.views):
        detail += f" · 另有至少 {max(scan.truncated, scan.unresolved_total - len(scan.views))} 条未完成记录未显示"
    card = _RecoveryCard(
        panel.conversation_body, title=title, detail=detail,
        can_continue=can_continue, can_retry=can_retry,
        on_continue=panel.continue_recovery,
        on_retry=panel.retry_recovery,
        on_abandon=panel.abandon_recovery,
        on_retrieve=panel.retrieve_recovery_supplements,
        has_supplements=bool(saved))
    panel.conversation_layout.insertWidget(
        panel.conversation_layout.count() - 1, card)
    panel.recovery_card = card
    panel._recovery_view = view
    panel._recovery_context = {
        "view": view, "store": store, "saved": tuple(saved),
        "retry_text": retry_text,
    }
    panel._sync_empty_state()
    panel._scroll_to_bottom()


def maybe_refresh(panel) -> None:
    """忙时欠下的那一次恢复扫描，等真的能扫了再补上（不打断在跑的回合）。

    三个条件缺一不可：面板不忙、写盘屏障已经清空（否则会把"还没交付确认"的当前
    回合当成"没做完的回合"弹一张卡）、以及确实欠过一次。
    """
    if not panel._recovery_deferred:
        return
    if panel._busy or panel._delivery_barriers:
        return
    refresh_card(panel)


def retrieve_supplements(panel) -> int:
    """把保存的补充原话/附件放回输入区；**不发送**，也不自动重放。"""
    from pathlib import Path

    context = dict(panel._recovery_context or {})
    saved = list(context.get("saved") or ())
    if not saved:
        return 0
    parts = []
    attachments = []
    for item in saved:
        text = str(item.get("display_text") or item.get("request_text") or "").strip()
        if text:
            parts.append(text)
        for ref in item.get("attachments") or ():
            path = str(ref.get("path") or "")
            if path and Path(path).is_file():
                attachments.append(path)
    current = panel.input_text().strip()
    body = "\n\n".join(parts)
    panel.set_input_text(f"{current}\n\n{body}".strip() if current else body)
    if attachments:
        try:
            # 恢复用户挂过的附件（不是"用户又选了一遍"）：这一刻不走能力判定。
            panel.attachments.add_attachments(attachments, user_initiated=False)
        except Exception:  # noqa: BLE001 - 附件回填失败也要把正文还回去
            log.exception("取回补充附件失败")
            panel._flash_attachment_notice("补充正文已放回；部分附件已不在，未放回")
    panel._set_state(
        f"已取回 {len(saved)} 条补充（还没有发送）", kind="",
        tooltip="这些是上一轮已经保存下来的补充原话；是否发送由你决定。")
    return len(saved)


def _journal_for(panel, view):
    try:
        return journal_mod.TurnJournal(
            panel.config, session_id=view.session_id, turn_id=view.turn_id,
            workspace_id=getattr(view, "workspace_id", "") or "")
    except Exception:  # noqa: BLE001
        log.exception("恢复动作的流水打开失败")
        return None


def _begin_recovery(panel, view, action: str, *, new_turn_id: str = ""):
    """prepared 阶段：返回 recovery_id；失败返回空串（卡保留）。"""
    journal = _journal_for(panel, view)
    if journal is None:
        return ""
    # 崩溃留下的同一动作 prepared 要复用它的 recovery_id（不能另造一个把
    # 另一个已加载 writer 的 prepared 覆盖掉）；new_turn_id 会随本次派发更新。
    recovery_id = uuid.uuid4().hex
    if (getattr(view, "recovery_prepared", "") == action
            and getattr(view, "recovery_id", "")):
        recovery_id = str(view.recovery_id)
    try:
        ok = journal.begin_recovery(
            action, recovery_id, new_turn_id=new_turn_id)
    except Exception:  # noqa: BLE001 - 恢复旁路
        log.exception("恢复动作 prepared 写入失败")
        return ""
    return recovery_id if ok else ""


def settle_old_supplements(panel, view, disposition: str) -> int:
    store = _recovery_store(panel, view.session_id)
    if store is None:
        return 0
    try:
        return store.settle_turn(view.turn_id, disposition=disposition)
    except Exception:  # noqa: BLE001 - 旁路
        log.exception("旧回合补充结算失败")
        return 0


def continue_recovery(panel) -> bool:
    """「继续」：开**一个**新回合，把折叠事实与未知调用清单交进去。

    顺序：装配 → prepared → 持久 dispatch intent → 启动新回合 → 提交旧卡。
    任何一步失败都保留旧卡，不把"没发生"写成已处理；旧回合保持未完成的历史。
    """
    if panel._busy or panel._recovery_view is None:
        return False
    view = panel._recovery_view
    if not getattr(view, "can_continue", True):
        panel._set_state(
            "这一轮的记录不完整，不能继续", kind=STATE_FAILED,
            tooltip="恢复记录损坏/超限或事实不完整；只能重试或放弃。")
        return False
    block = journal_mod.recovery_text(view)
    text = "继续上次没做完的那一轮"
    # 写授权：恢复/重试/后续这三条同样是**真的派发一个回合**，也要能问（不然用户
    # 在 `confirm` 档下会遇到"重发会问、重试不问就拒"这种自相矛盾）。
    write_bridge = panel._make_write_bridge()
    try:
        plan = turn_mod.prepare_turn(
            panel.config, user_text=text, session=panel.session,
            display_text="（继续上一轮：先核对真实产物，不重放旧动作）",
            # P0-1：提炼只认用户看得见的那句（恢复段是本地渲染的工具事实，不进记忆）。
            memory_extract_text=text,
            recovery_text=block,
            write_confirmer=write_bridge,
        )
    except Exception as exc:  # noqa: BLE001 - 装配失败要如实显示
        log.exception("继续回合装配失败")
        panel._set_state("失败", kind=STATE_FAILED, tooltip=f"继续失败：{exc}")
        return False
    panel._write_bridge = write_bridge
    recovery_id = _begin_recovery(
        panel, view, journal_mod.ACTION_CONTINUE,
        new_turn_id=str(plan.user_message.message_id or ""))
    if not recovery_id:
        panel._set_state(
            "继续没能记下", kind=STATE_FAILED,
            tooltip="还没消费上一张恢复卡；可以再试一次。")
        return False

    def _busy():
        panel._set_state("正在处理… · 继续上一轮", kind="busy")
        panel._set_busy(True)

    try:
        panel._dispatch_turn(
            plan, before_send=_busy,
            recovery=(_journal_for(panel, view), recovery_id, view))
    except Exception:  # noqa: BLE001 - 派发炸了：卡还回去，如实说没启动
        log.exception("继续回合派发失败")
        panel._set_busy(False)
        panel._refresh_recovery_card()
        panel._set_state("失败", kind=STATE_FAILED, tooltip="继续没能启动，卡已放回")
        return False
    return True


def retry_recovery(panel) -> bool:
    """「重试」：严格取**绑定 ID** 的原始用户输入开新回合。

    找不到原文就禁用重试（不退回 last_user_text，不拿另一句话冒充）；
    旧回合只有在新回合真的派发之后才变成 abandoned。返回是否真的发出去了。
    """
    if panel._busy or panel._recovery_view is None:
        return False
    view = panel._recovery_view
    text = _original_user_text(panel, view)
    if not text:
        panel._set_state(
            "找不到上一轮的原话", kind=STATE_FAILED,
            tooltip="这条会话里已经没有绑定 ID 的那条用户消息；不能拿另一句话冒充重试，"
                    "只能放弃或重开会话。")
        panel._refresh_recovery_card()
        return False
    write_bridge = panel._make_write_bridge()
    try:
        plan = turn_mod.prepare_turn(
            panel.config, user_text=text, session=panel.session, memory_extract_text=text,
            write_confirmer=write_bridge)
    except Exception as exc:  # noqa: BLE001
        log.exception("重试回合装配失败")
        panel._set_state("失败", kind=STATE_FAILED, tooltip=f"重试失败：{exc}")
        return False
    panel._write_bridge = write_bridge
    recovery_id = _begin_recovery(
        panel, view, journal_mod.ACTION_RETRY,
        new_turn_id=str(plan.user_message.message_id or ""))
    if not recovery_id:
        panel._set_state(
            "重试没能记下", kind=STATE_FAILED,
            tooltip="还没消费上一张恢复卡；可以再试一次。")
        return False

    def _busy():
        panel._set_busy(True)

    try:
        panel._dispatch_turn(
            plan, before_send=_busy,
            recovery=(_journal_for(panel, view), recovery_id, view))
    except Exception:  # noqa: BLE001
        log.exception("重试回合派发失败")
        panel._set_busy(False)
        panel._refresh_recovery_card()
        panel._set_state("失败", kind=STATE_FAILED, tooltip="重试没有派发，卡已放回")
        return False
    return True


def abandon_recovery(panel) -> bool:
    """「放弃」：只标终态——不发请求、不动工作区、不改会话正文。"""
    if panel._busy or panel._recovery_view is None:
        return False
    view = panel._recovery_view
    recovery_id = _begin_recovery(panel, view, journal_mod.ACTION_ABANDON)
    if not recovery_id:
        panel._set_state(
            "放弃没能记下", kind=STATE_FAILED,
            tooltip="恢复记录写不进去，卡片保留；可以再试一次。")
        return False
    journal = _journal_for(panel, view)
    try:
        committed = journal is not None and journal.commit_recovery(recovery_id)
    except Exception:  # noqa: BLE001
        log.exception("放弃动作 committed 写入失败")
        committed = False
    if not committed:
        panel._set_state(
            "放弃没能记下", kind=STATE_FAILED,
            tooltip="恢复记录写不进去，卡片保留；可以再试一次。")
        return False
    drop_card(panel)
    settle_old_supplements(panel, view, "recovery_abandon")
    panel._set_state(
        "已放弃上一轮", kind="",
        tooltip="只在本机把那一轮标成放弃：没有发请求，也没有动任何文件。")
    return True


def _original_user_text(panel, view) -> str:
    """被中断那一轮的用户原话：**严格按绑定 ID** 查，找不到就返回空串。"""
    target = str(getattr(view, "turn_id", "") or "")
    if not target:
        return ""
    from . import session as session_view

    for message in reversed(session_view.visible_messages(panel.config, panel.session)):
        if message.role == ROLE_USER and str(message.message_id or "") == target:
            return str(message.content or "").strip()
    return ""


__all__ = [
    "abandon_recovery",
    "continue_recovery",
    "drop_card",
    "maybe_refresh",
    "refresh_card",
    "retrieve_supplements",
    "retry_recovery",
    "settle_old_supplements",
]
