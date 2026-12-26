# -*- coding: utf-8 -*-
"""输入区的**队列条**与它的面板接线（W9-UX §3.13 / §4）。

规格（`docs/plans/UX-TARGET-KIMICODE-WORKBUDDY-2026-11-15.md`）要求的东西只有三件：

1. 回合进行中提交的消息**入队**，并在输入框上方立刻看得见（一条一行，单条可撤）；
2. 本轮收口之后按顺序**一条一个回合**自动派发；
3. 用户按了停止之后**不自动发**，但队列不许丢（一键「发出」）。

为什么这一整块单独成模块：`panel.py` 有行数预算守卫（`ASSISTANT_PANEL_PY_LINE_BUDGET`），
而这里既有控件又有状态机与派发顺序。面板只通过 `TurnQueueMixin` 拿到同一份实现
（与 `ProblemNoticeMixin` 同一条做法），骨架里只留几行钩子。

三条"不许假装"（全部有测试盯着）：

* 入队成功就**立刻**出现在队列条上；被拒（满/太长）时输入区**原样保留**；
* 队列里的消息在任何路径（停止 / 失败 / 断链 / 关窗）都不许被静默丢弃；
* 没派发之前不许显示"已发送"——队列条只说"排队中，本轮结束后自动发出"。

R0（2026-11-22）把这枚 ✕ 从"撤掉"改成**撤回并编辑**：正文、光标、附件一起回到
输入区（附件按入队那一刻的指纹逐个核对，核对不上就保留文字并逐项说清），剪贴板
临时文件在归还路径上**不回收**。判据与理由在 `recall_queued` 的 docstring 里。

R1（词表统一）：屏上一律说**取消**——单条「取消这一条，放回输入框」、批量「全部取消」、
撤不动的回执一律以「没有取消：」开头。`recall_*` / `RECALL_*` 仍是同一件事的**内部
名**（面板、测试与报告都按它检索），不跟着改：对外只有一套说法，对内不另造同义词。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QToolButton, QVBoxLayout,
)

from . import attachment_ref as attachment_ref_mod
from . import cards as cards_mod
from . import draft_store as draft_store_mod
from . import turn_queue as queue_mod
from . import theme
from .status_glyph import cross_icon

log = logging.getLogger(__name__)

#: chip 上那条正文最多显示几个字（超了截断，完整值进 tooltip）。
CHIP_CHARS = 40

#: 每条行尾那枚 ✕ 的热区（图标仍是 12）：24 是本仓动作行的下限，热区小于它就只能瞄着点。
REMOVE_HIT_SIZE = 24

#: 撤回结论（稳定字符串：界面、测试、报告都按它检索）。
RECALL_RESTORED = "restored"
#: 这一条已经在派发（附件还在读）：先取消取材，等收口之后才归还引用。
RECALL_CANCELLING = "cancelling"
#: 不在队列里（已经派出去了 / 已经撤过一次 / 重复点击）。
RECALL_NOT_QUEUED = "not_queued"
#: 这一条是**别的会话**排的：不许把它的正文/附件带进当前会话（它还留在队列里）。
RECALL_OTHER_SESSION = "other_session"

#: 撤回时给"在途取材"的取消原因（面板把它写进状态行的那一句里）。
PREPARE_RECALLED = "这一条被你取消了"


class QueueFlushResult(int):
    """`flush_queue_to_input` 的结果：仍是搬回当前输入区的条数，但带未落盘事实。

    `unwritten` 包括当前编辑区和其他会话中未能写入草稿的项。它们仍在队列里，
    调用方必须保留窗口。
    """

    def __new__(cls, moved: int, unwritten=()):
        value = int.__new__(cls, int(moved))
        value.unwritten = tuple(unwritten)
        return value

    @property
    def ok(self) -> bool:
        return not self.unwritten

    @property
    def complete(self) -> bool:
        return not self.unwritten


@dataclass(frozen=True)
class RecallResult:
    """一次排队撤回的结论：状态 + 还回去的正文 + 挂回去的附件 + 逐项缺失。

    `ok` 只表示**这一条真的回到了输入区**；`RECALL_CANCELLING` 不是失败，它说的是
    "还在等取材收口"——那一刻原文与附件都还没有归还，调用方不许当成撤回完成。
    """

    status: str
    message_id: str = ""
    text: str = ""
    refs: tuple = ()
    missing: tuple = ()
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == RECALL_RESTORED


class QueueStrip(QFrame):
    """输入框上方那条「排队 N 条」：摘要 + 逐条 chip + 三个动作。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-queue-strip")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 2)
        layout.setSpacing(2)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        self.summary = QLabel("", self)
        self.summary.setObjectName("assistant-queue-summary")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setFont(theme.sans_font(theme.AUX_PX))
        head.addWidget(self.summary, 1)
        self.send_now_button = QPushButton("发出", self)
        self.send_now_button.setObjectName("assistant-queue-sendnow")
        self.send_now_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_now_button.setAutoDefault(False)
        self.send_now_button.setDefault(False)
        self.send_now_button.setAccessibleName("现在发出队列里的第一条")
        head.addWidget(self.send_now_button, 0)
        self.clear_button = QPushButton("全部取消", self)
        self.clear_button.setObjectName("assistant-queue-clear")
        self.clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_button.setAutoDefault(False)
        self.clear_button.setDefault(False)
        self.clear_button.setAccessibleName("取消队列里的全部消息")
        head.addWidget(self.clear_button, 0)
        layout.addLayout(head)

        self._rows_host = QFrame(self)
        self._rows_host.setObjectName("assistant-queue-items")
        self._rows = QVBoxLayout(self._rows_host)
        self._rows.setContentsMargins(0, 0, 0, 0)
        self._rows.setSpacing(1)
        layout.addWidget(self._rows_host)
        self.hide()

    # ---- 读数 -----------------------------------------------------------
    def summary_text(self) -> str:
        return self.summary.text()

    def row_texts(self) -> list[str]:
        """屏上每一条 chip 的可见文字（测试与自审读它，不读内部状态）。"""
        return [label.text() for label in self._rows_host.findChildren(QLabel)
                if label.objectName() == "assistant-queue-item-text"]

    # ---- 渲染 -----------------------------------------------------------
    def render(self, view: dict) -> None:
        """按队列快照重画（`view` 来自 `TurnQueueMixin._queue_view()`）。

        空队列整条收起（一个像素都不占），与问题行的落地口径一致。
        """
        chips = tuple(view.get("chips") or ())
        if not chips:
            self._clear_rows()
            self.summary.setText("")
            self.hide()
            return
        self.summary.setText(str(view.get("summary") or ""))
        self.summary.setToolTip(str(view.get("detail") or ""))
        self.send_now_button.setVisible(bool(view.get("can_send_now")))
        self.send_now_button.setEnabled(bool(view.get("can_send_now")))
        self.clear_button.setEnabled(True)
        self._render_rows(chips)
        self.show()

    def _render_rows(self, chips) -> None:
        self._clear_rows()
        for index, chip in enumerate(chips, start=1):
            row = QFrame(self._rows_host)
            row.setObjectName("assistant-queue-item")
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(6)
            text = str(chip.get("first_line") or "").strip()
            if len(text) > CHIP_CHARS:
                text = text[:CHIP_CHARS - 1] + "…"
            suffix = ""
            if chip.get("attachment_count"):
                suffix = f" · {chip['attachment_count']} 个附件"
            label = QLabel(f"{index}. {text}{suffix}", row)
            label.setObjectName("assistant-queue-item-text")
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setToolTip(str(chip.get("full_text") or ""))
            line.addWidget(label, 1)
            remove = QToolButton(row)
            remove.setObjectName("assistant-queue-item-remove")
            # 自绘叉（图标）：`✕` 字符在部分字体里是豆腐块，而这一枚只有 12px。
            remove.setIcon(cross_icon(theme.INK_3, 12))
            remove.setIconSize(QSize(12, 12))
            # 热区 24×24（本仓动作行的下限），图标仍是 12：改前没有尺寸，量出来只有
            # 23×15，紧贴内容列右缘（ops5.5 复核 ③）。行高跟着这一枚走，不裁图标。
            remove.setFixedSize(REMOVE_HIT_SIZE, REMOVE_HIT_SIZE)
            remove.setCursor(Qt.CursorShape.PointingHandCursor)
            remove.setAutoRaise(True)
            # 与批量那一枚同一套词（R1）：这条动作的结果只有一件——取消排队、正文回输入框。
            remove.setToolTip("取消这一条，放回输入框，改完再发（不影响正在跑的这一轮）")
            remove.setAccessibleName(f"取消排队的第 {index} 条，放回输入框")
            remove.setProperty("message-id", str(chip.get("message_id") or ""))
            line.addWidget(remove, 0)
            self._rows.addWidget(row)

    def remove_at(self, index: int) -> bool:
        """按**屏上那一枚** ✕ 撤回第 `index` 条（测试与键盘路径共用同一处几何）。

        不新开一条"按序号删数据"的旁路：按钮的点击是唯一动作，界面与状态机不会各删一份。
        """
        buttons = [button for button in
                   self._rows_host.findChildren(QToolButton, "assistant-queue-item-remove")]
        try:
            target = buttons[int(index)]
        except (IndexError, TypeError, ValueError):
            return False
        target.click()
        return True

    def _clear_rows(self) -> None:
        while self._rows.count():
            item = self._rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()


class TurnQueueMixin:
    """面板侧接线：队列条 + 入队 + 顺序派发 + 停止优先 + 撤回并编辑。

    宿主（`AssistantPanel`）需要：`_set_busy` / `_send_text` / `input_text` /
    `set_input_text` / `_composer_state` / `_set_composer_cursor` / `_stash_draft` /
    `_detach_composer` / `_flash_attachment_notice` / `_show_attachment_problem` /
    `_current_session_id` / `_cancel_attachment_prepare` / `attachments`（附件托盘）。
    本 mixin 不定义 `__init__`。
    """

    # ---- 构建 -----------------------------------------------------------
    def _build_queue_strip(self, parent, layout) -> None:
        """建出队列条并接好三个动作（面板只留一行钩子）。"""
        self._turn_queue = queue_mod.TurnQueue()
        #: 每条排队消息带来的附件路径（派发时按同一个身份取；派发/撤销后回收临时文件）。
        self._queue_paths: dict[str, tuple] = {}
        #: 正在派发的那几条（已经离开队列、附件取材可能还在飞）：id → 那一条。撤回靠它
        #: 区分"从队列里摘一条"与"先取消取材、等收口再归还"（设计 §9.2），也靠它核归属。
        #: 用**字典**而不是单个 id：派发等的嵌套事件循环里用户还能点「发出」，两层派发
        #: 会同时在飞。
        self._queue_dispatching: dict[str, object] = {}
        #: 在途取材期间收到的撤回请求：等这次派发收口之后才结算。
        self._queue_recall_pending: set[str] = set()
        #: 最近一次关窗兜底有没有外来队列没能落盘（阻止释放的唯一事实）。
        self._queue_flush_blocked = False
        self.queue_strip = QueueStrip(parent)
        self.queue_strip.clear_button.clicked.connect(
            lambda _checked=False: self.clear_queued())
        self.queue_strip.send_now_button.clicked.connect(
            lambda _checked=False: self.release_queued())
        # chip 上的 ✕ 用信号而不是逐个 connect：行是每次重画新造的。
        self._sync_queue_strip()
        layout.addWidget(self.queue_strip)

    def install_steer_send_shortcut(self, host) -> None:
        """`Ctrl+Enter` = **立即插话**（忙时插进正在跑的这一轮；闲时就是普通发送）。

        2026-11-30 A5：这里原先是"与 Enter 相反的那一档"，因为忙时行为曾是用户可调的
        界面偏好。用户裁定「这个输入消息按回车就是排队，ctrl+回车才是插队，不需要你再来
        什么选项了」——于是两个键各管一件事，不再翻面，名字也从 `install_flip_…` 改成
        现在的样子（名字说着"翻面"而它不再翻，就是又一个会撒谎的标识符）。

        **两个 Enter 各要一条快捷键**：主键盘那个回车是 `Qt.Key_Return`，小键盘那个是
        `Qt.Key_Enter`——Qt 里它们是两个键码，只注册 `Ctrl+Return` 的话，用户在小键盘上
        按的 `Ctrl+Enter` 不是"没反应"，而是落进输入区那个事件过滤器、被当成**普通发送**
        发出去（`panel.eventFilter` 只认 Shift）：想插话的那一下反而排了队。所以两条
        一起注册，共享同一个槽。

        快捷键本身住在这里而不是面板骨架：它与队列是**同一对互斥动作**的两条入口，
        分开两处接线迟早会漂。面板只留一行调用。

        **宿主是编辑框，不是整个面板**（2026-12-15 终审 F1）：`Ctrl+Enter` 只该在用户
        正对着对话输入区时生效。挂在面板上配 `WidgetWithChildrenShortcut` 会随面板的
        任何一页触发——在任务记录或设置页聚焦返回按钮/单行框/多行框时按一下，就会把
        对话里那份**看不见的**草稿派发出去（命令、待答问题、忙时插话共用同一入口，一起
        被误发）。把快捷键挂在 `self.input` 上，作用域自然收窄到输入区：`host` 只用于
        取"哪个控件是编辑区"，真正的发送目标永远是面板（`self`）。
        """
        editor = getattr(self, "input", None) or host
        self._steer_send_shortcut = self._make_steer_shortcut("Ctrl+Return", editor)
        self._steer_send_shortcut_keypad = self._make_steer_shortcut("Ctrl+Enter", editor)

    def _make_steer_shortcut(self, sequence: str, editor):
        """一条 `Ctrl+Enter` 快捷键（两个键码共用这一份接线，宿主 = 编辑框）。"""
        from PySide6.QtGui import QKeySequence, QShortcut

        shortcut = QShortcut(QKeySequence(sequence), editor)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self._send_from_shortcut)
        return shortcut

    def _send_from_shortcut(self, host=None) -> None:
        """`Ctrl+Enter` 那一下：忙时插话，闲时就是普通发送。

        消息归类（命令 / 待答问题 / 联网确认）**不在这一层**：两条路都进
        `send_message(...)`，这里只声明"这一次是显式插话"。曾经这一档直接调
        `queue_message("")`，于是那三条前置分流被整段跳过——忙时输入 `/stop` 会被当成
        一句话排进队列（这一轮停不下来），对提问的回答会被排到回合之后，需要联网确认
        的那句连确认都不问。

        `host` 只为兼容直接调用方（测试按 `_send_from_shortcut(panel)` 触达）；真正的
        动作始终落在面板 `self` 上，快捷键接线不需要传参。
        """
        (host or self).send_message(steer=True)

    # ---- 读数 -----------------------------------------------------------
    def queue_count(self) -> int:
        return self._turn_queue.count()

    def queue_limit(self) -> int:
        return int(self._turn_queue.max_items)

    def queued_items(self) -> tuple:
        """排队中的正文（顺序 = 提交顺序；驱动测试与自审读它）。"""
        return self._turn_queue.texts()

    def queue_held(self) -> bool:
        return self._turn_queue.held()

    def _composer_owner(self) -> queue_mod.ComposerOwner:
        lane = getattr(self, "_harness_lane", None)
        resolve = getattr(lane, "composer_owner", None)
        return resolve() if resolve else queue_mod.ComposerOwner(self._current_session_id())

    def _queue_view(self) -> dict:
        """队列条该显示的那一份快照（文案的唯一出处）。"""
        count = self._turn_queue.count()
        if not count:
            return {"chips": (), "summary": "", "detail": "", "can_send_now": False}
        current = self._composer_owner()
        can_send_now = self._can_release_head(current)
        if self._queue_is_foreign(current):
            summary = f"排队 {count} 条 · 有消息属于上一个会话或分支"
            detail = ("队列中有其他会话或分支的消息，不会自动发出。"
                      + ("按「发出」发送第一条。" if can_send_now else "请切回原会话和分支再发出。"))
        elif self._turn_queue.held():
            summary = f"排队 {count} 条 · 已停止，等你自己按「发出」"
            detail = "上一轮是你停下的：队列保留，但不会自动发出。按「发出」发第一条。"
        else:
            # 队列解释只出现一次：输入区占位符已经写明「排队：这一轮结束后自动发出」
            # （P2-02）。队列条只报条数与当前状态，避免同一句解释在屏上出现两遍。
            summary = f"排队 {count} 条"
            # 插话永远是 Ctrl+Enter（2026-11-30 A5：忙时行为不再是可调档位）
            detail = ("回合进行中提交的消息按顺序排队，一条一个回合；"
                      "想插进正在跑的这一轮，用 Ctrl+Enter。")
        return {
            "chips": self._turn_queue.chips(),
            "summary": summary,
            "detail": detail,
            "can_send_now": can_send_now,
        }

    def _sync_queue_strip(self) -> None:
        strip = getattr(self, "queue_strip", None)
        if strip is None:
            return
        strip.render(self._queue_view())
        # 每一条 chip 的 ✕ 都接到"撤自己"这条路上（重画会换掉旧控件，所以每次重接）
        for button in strip.findChildren(QToolButton, "assistant-queue-item-remove"):
            if getattr(button, "_wired", False):
                continue
            button._wired = True
            button.clicked.connect(
                lambda _checked=False, target=button: self.recall_queued(
                    target.property("message-id") or ""))
        # 输入区那条提示里带着"排队 N 条"：队列一变就重写一次，否则它会停在第一次的
        # 数字上（实测：队列 2 条时提示还写「排队 1 条」）。
        cards_mod.sync_composer_hint(self, self._busy)

    # ---- 入队 -----------------------------------------------------------
    def queue_message(self, text: str = "") -> bool:
        """把输入区这一句排进队列（忙时按发送就是这里）。返回是否真的排上了。

        顺序是硬要求：**先**取值快照、**再**入队，入队成功之后才清输入区与附件托盘
        （`_detach_composer` 保留剪贴板临时文件——它们还要在派发那一次被读）。
        被拒时输入区与附件原样留着，原因贴在提示条上。
        """
        body = str(text or "").strip() or self.input_text().strip()
        paths = self.attachments.send_snapshot()
        # 召回要逐字恢复，所以这里必须留下**未裁剪**的原文与它的光标：入参那一句与
        # 输入区是同一句话（`strip()` 之后相等）时，原文与光标都属于这一条；否则
        # （调用方传了另一句）逐字恢复就只能是那一句本身。真正发出去的那一句仍是
        # `body`——`text` 的 strip 规范一位没变。
        raw = self.input_text()
        same_sentence = bool(body) and body == raw.strip()
        owner = self._composer_owner()
        result = self._turn_queue.offer(
            body, attachments=paths, session_id=owner.session_id, branch_id=owner.branch_id,
            # 撤回并编辑（R0）：**入队这一刻**就把光标与附件引用（连同内容指纹）
            # 记下来。事后按路径重算等于拿"现在的文件"冒充"当时那份"，而路径列表
            # 本身不是证据。
            cursor_pos=(self._composer_state()[1] if same_sentence
                        else draft_store_mod.utf16_length(body)),
            raw_text=raw if same_sentence else body,
            refs=[attachment_ref_mod.make_ref(path) for path in paths])
        if not result.accepted:
            self._flash_attachment_notice(result.reason)
            return False
        self._queue_paths[result.message_id] = paths
        # 入队 ≠ 已发送：附件暂时离开托盘，但**不回收**（派发那一次还要读它们）。
        self._detach_composer()
        self._stash_draft()
        self._sync_queue_strip()
        # **回执只有一处**（2026-11-21 静态视觉批）：队列条自己写着"排队 N 条 · 这一轮
        # 结束后自动发出"，输入区提示也带着"Ctrl+Enter 插话"。状态行再写一遍就是同一句
        # 话在三条线上重复——而且它一长就被挤成两三行，反而比不说更乱。
        return True

    def recall_queued(self, message_id) -> RecallResult:
        """**撤回并编辑**：把排队中的这一条还回输入区（只动队列与输入区）。

        设计 §3A / §5 / §6 / §9.2：

        - **先核归属**（复审 Important 1）：别的会话排的那一条不许被带进当前会话——
          草稿是按会话归属的（§6）。归属不符时**队列项原样留着**、正文与附件一个都
          不动，并明确说"切回那个会话再取消"；
        - 不在队列里就不假装撤回（已经派发出去 / 重复点击 → `RECALL_NOT_QUEUED`）；
        - 这一条**正在派发**（附件还在异步取材）时先 `_cancel_attachment_prepare`，
          等这次派发收口之后才归还引用（`RECALL_CANCELLING`）：一边写暂存一边归还，
          用户会拿到一份正在被读的输入；
        - 正文**逐字**（`raw_text`，含首尾空白）+ 原光标一起还回去；附件按 `refs`
          逐个核对后重挂，核对不上的**保留文字**并逐项说清；
        - 归还路径**不回收**剪贴板临时文件（`_queue_discard_paths` 只属于"明确丢弃"
          与"已经派发"两条路）；
        - 零模型请求、零 `user_intent`：这里从头到尾没有一条发送路径。
        """
        key = str(message_id or "")
        if not key:
            return self._recall_refused(
                RECALL_NOT_QUEUED, "", "没有取消：没有指定要取消哪一条")
        dispatching = getattr(self, "_queue_dispatching", {}) or {}
        if key in dispatching:
            if not self._queue_owner_is_current(dispatching[key]):
                return self._refuse_other_session(key)
            self._queue_recall_pending.add(key)
            self._cancel_attachment_prepare(PREPARE_RECALLED)
            return self._recall_refused(
                RECALL_CANCELLING, key,
                "正在取消：这一条刚开始准备发出，已经让它停下；收口后原文与附件会回到输入区")
        item = self._turn_queue.get(key)
        if item is None:
            return self._recall_refused(
                RECALL_NOT_QUEUED, key,
                "没有取消：这一条已经不在队列里了（可能已经发出去了）")
        # 归属在**摘下队列之前**判：判不过就一定要留下这一条（用户的字不许丢）。
        if not self._queue_owner_is_current(item):
            return self._refuse_other_session(key)
        if not self._turn_queue.remove(key):
            return self._recall_refused(
                RECALL_NOT_QUEUED, key,
                "没有取消：这一条已经不在队列里了（可能已经发出去了）")
        # 只摘账、**不回收文件**：这份输入又回到用户手里了，剪贴板临时文件还得在。
        self._queue_paths.pop(key, None)
        self._sync_queue_strip()
        return self._restore_recalled(item)

    def _queue_owner_is_current(self, item, current=None) -> bool:
        current = current or self._composer_owner()
        return item.owner == current or (
            not item.branch_id and not current.branch_id and not (item.session_id and current.session_id))

    def _can_release_head(self, current=None) -> bool:
        items = self._turn_queue.items()
        if not items:
            return False
        current = current or self._composer_owner()
        # 旧引擎仍允许用户明确把队首发到另一条本地会话。
        return (not items[0].branch_id and not current.branch_id) or items[0].owner == current

    def _recall_refused(self, status: str, key: str, reason: str) -> RecallResult:
        """撤不动的那几种结论**也要有一句回执**（词表统一成「没有取消：…」）。

        改前只有"别的会话"那一条会出声：没指定 / 已经发出去 / 重复点击点完什么都不会
        发生，用户只能再点一次。回执与返回值走同一个入参，不各写一份说法。
        """
        self._flash_attachment_notice(reason)
        return RecallResult(status, message_id=key, reason=reason)

    def _refuse_other_session(self, key: str) -> RecallResult:
        """归属不符的撤回：什么都不动，说清为什么 + 下一步（不丢原文、不挂附件）。"""
        return self._recall_refused(
            RECALL_OTHER_SESSION, key,
            "没有取消：这一条是你在另一个会话里排的，不能取回到当前会话"
            "（它还留在队列里，一个字都没丢）：切回那个会话再取消")

    def _restore_recalled(self, item) -> RecallResult:
        """把一条排队消息的正文/光标/附件放回输入区（附件逐个核对，缺的逐项说清）。

        正文取 `raw_text`（**未裁剪**原文）：召回是"把这些字还给你"，不是"再发一次"，
        所以首尾空格与换行一个字符都不许动，光标也要按这一份计数。
        """
        text = str(getattr(item, "raw_text", "") or getattr(item, "text", "") or "")
        current = self.input_text()
        if current.strip():
            # 输入区里已经有用户新打的东西：两句都留着（与 `flush_queue_to_input`
            # 同一条拼法），光标落在撤回的这句话后面。
            body = f"{current}\n\n{text}"
            cursor = draft_store_mod.utf16_length(body)
        else:
            body = text
            cursor = draft_store_mod.utf16_clamp_cursor(
                getattr(item, "cursor_pos", 0), text)
        self.set_input_text(body)
        if body:
            self._set_composer_cursor(cursor)

        attached, missing = self._restore_queued_attachments(item)
        if missing:
            self._report_unrestored_attachments(missing)
        else:
            self._flash_attachment_notice(
                "已取消排队中的这一条：原文与附件放回输入区（还没有发送）")
        self._stash_draft()
        self._sync_queue_strip()
        return RecallResult(
            RECALL_RESTORED, message_id=str(getattr(item, "message_id", "") or ""),
            text=body, refs=tuple(attached), missing=tuple(missing))

    @staticmethod
    def _verified_queue_paths(item) -> tuple[list, list]:
        refs = tuple(getattr(item, "refs", ()) or ())
        if refs:
            kept, missing = attachment_ref_mod.verify_all(refs)
        else:
            # 没有指纹的旧条目：一条都不许"大约是对的"挂回去（路径列表不是证据）。
            kept = []
            missing = [
                f"{Path(str(path)).name}：这一条没有留下内容指纹，没法确认还是原来那份"
                for path in (getattr(item, "attachments", ()) or ())]
        return kept, missing

    def _restore_queued_attachments(self, item) -> tuple[list, list]:
        kept, missing = self._verified_queue_paths(item)
        attached: list = []
        if kept:
            try:
                attached = list(self.attachments.add_attachments(
                    kept, user_initiated=False))
            except Exception:  # noqa: BLE001 - 挂回失败也要把正文还回去
                log.exception("撤回附件挂回托盘失败")
                attached = []
            for path in kept:
                if Path(path) not in self.attachment_paths:
                    missing.append(f"{Path(path).name}：挂不回来（见状态行的原因）")
        return attached, missing

    def _report_unrestored_attachments(self, missing) -> None:
        self._show_attachment_problem(
            "这些附件没法一起放回去（正文已经放回输入区）：\n"
            + "\n".join(f"· {reason}" for reason in missing)
            + "\n需要的话重新附上它们再改。")

    def clear_queued(self) -> int:
        """「全部取消」（返回取消几条）。**这是"明确丢弃"**：剪贴板临时文件照既有规矩回收。"""
        keys = [item.message_id for item in self._turn_queue.items()]
        count = self._turn_queue.clear()
        for key in keys:
            self._queue_discard_paths(key)
        self._sync_queue_strip()
        if not count:
            # 队列被派发抢空（条子还停在屏上）时点下去也要有一句回执，不许静默。
            self._flash_attachment_notice("没有取消：队列里已经没有排队的消息")
        return count

    def hold_queue(self) -> None:
        """用户按了停止：队列保留，自动派发关掉（停止优先于队列）。"""
        if self._turn_queue.count():
            self._turn_queue.hold()
            self._sync_queue_strip()

    def release_queued(self) -> bool:
        """「发出」：解除 hold 并派发队首那一条（用户显式动作）。"""
        if not self._can_release_head():
            self._sync_queue_strip()
            return False
        self._turn_queue.resume()
        self._sync_queue_strip()
        return self._dispatch_next_queued(auto=False)

    # ---- 派发 -----------------------------------------------------------
    def _dispatch_next_queued(self, *, auto: bool = True) -> bool:
        """取队首派发成一个**新回合**。返回是否真的派发出去了。

        `auto=True`（本轮收口后的自动派发）时受 `hold` 约束；`auto=False` 是用户
        点「发出」，Harness 队首仍须属于当前会话和分支。明确拒绝（非 ACK 不确定）
        放回队首后同时 hold：失败回调里 `_set_busy(False)` 已排定下一次自动派发，
        不 hold 就会在下一拍再次取走同一条；hold 把重试留给用户显式按「发出」。
        """
        if getattr(self, "_busy", False):
            return False
        if auto:
            lane = getattr(self, "_harness_lane", None)
            defer = getattr(lane, "defer_queue_dispatch", None)
            if callable(defer) and defer():
                return False
        if getattr(self, "_send_when_ready", False):
            return False
        if (auto and self._queue_is_foreign()) or (not auto and not self._can_release_head()):
            # 队列里的话属于**另一个会话**：保留、不自动发（串台会把 A 会话的话发进 B）。
            self._turn_queue.hold()
            self._sync_queue_strip()
            return False
        item = (self._turn_queue.next_auto() if auto
                else self._turn_queue.take())
        if item is None:
            return False
        self._sync_queue_strip()
        text = item.text
        dispatched = False
        # 这一条已经离开队列、正在派发（附件取材可能还在飞）：`recall_queued` 靠它知道
        # "摘不动队列表了，该走取消取材那条路"，也靠它核归属（设计 §9.2）。
        self._queue_dispatching[item.message_id] = item
        try:
            dispatched = bool(self._send_text(
                text, clear_input=False, original_user_text=item.raw_text or None,
                attachment_paths=self._queue_paths.get(item.message_id),
                queue_owner=item.owner if item.branch_id else None))
        except Exception:  # noqa: BLE001 - 派发失败要如实说，且这一条不许丢
            dispatched = False
        finally:
            self._queue_dispatching.pop(item.message_id, None)
        if not dispatched:
            if getattr(self, "_harness_submit_uncertain", False):
                self._turn_queue.restore(item)
                self.hold_queue()
                self._sync_queue_strip()
                return False
            if self._settle_pending_recall(item):
                # 用户在取材期间要求撤回：取材已经停下（`_prepare_job` 已清），这一刻
                # 才把原文与附件还回去——"一边写暂存一边归还"的窗口已经关闭。
                return False
            # 没派出去：**放回队首**（顺序就是用户提交的顺序，不许排到别人后面），
            # 并切到 hold：失败回调可能已排定下一次自动派发，不 hold 就会反复取同一条。
            self._turn_queue.restore(item)
            self.hold_queue()
            self._flash_attachment_notice(
                "队列里这一条没发出去（原样留在队列里，按「发出」再试）")
            return False
        if self._take_pending_recall(item.message_id):
            # 撤回请求赶在取材读完之后：这一轮真的派出去了，不许假装撤回过。
            self._flash_attachment_notice(
                "这一条已经发出去了（附件读完就派出去了），取消不了")
        self._queue_discard_paths(item.message_id)
        self._sync_queue_strip()
        return True

    def _take_pending_recall(self, message_id) -> bool:
        """取走这一条的"待结算撤回"标记；返回它原本是否挂着。"""
        key = str(message_id or "")
        pending = getattr(self, "_queue_recall_pending", None)
        if pending is None or key not in pending:
            return False
        pending.discard(key)
        return True

    def _settle_pending_recall(self, item) -> bool:
        """派发没成、而这一条正挂着撤回请求：就地结算成"已撤回"。"""
        if not self._take_pending_recall(item.message_id) or not self._queue_owner_is_current(item):
            return False
        # 与 `recall_queued` 同一条口径：只摘账、不回收——这份输入又要回到用户手里了。
        self._queue_paths.pop(str(item.message_id or ""), None)
        self._restore_recalled(item)
        return True

    def _hold_unmerged_attachments(self, paths) -> bool:
        owner = self._composer_owner()
        result = self._turn_queue.offer(
            '', attachments=paths, session_id=owner.session_id, branch_id=owner.branch_id,
            refs=[attachment_ref_mod.make_ref(path) for path in paths])
        if not result.accepted:
            return False
        self._queue_paths[result.message_id] = tuple(paths)
        self.hold_queue()
        self._show_attachment_problem('草稿附件放不下，新增附件已留在暂停的队列中。')
        return True

    def flush_queue_to_input(self) -> QueueFlushResult:
        """关窗/换会话时的**兜底**：把队列正文和核对过的附件放回输入区并落草稿。

        为什么不是"关窗就把队列丢掉"：用户的这几句话是**他打的字**，丢了就再也找不回来。
        输入区一次只放得下一句，所以多条按原顺序用空行连起来（每条之间留一个空行，
        用户一眼看得出是几句），并立刻 `_stash_draft()` 落盘——下次打开这条会话原样还在。
        返回搬回当前输入区的条数。其他会话的消息分组写回各自的草稿。

        **这也是一条"归还"路径**（设计 §5）：剪贴板临时文件不回收——刚写下的草稿正
        引用着它们，关窗重开要靠同一份文件核对"还是原来那份"。回收只属于"已经派发"
        与"用户明确丢弃"两条路。
        """
        if not self.queue_count():
            self._queue_flush_blocked = False
            return QueueFlushResult(0)
        # 与 _stash_draft 使用同一个落盘键。外窗更新分支登记不会切换已装载的输入。
        store = self._draft_store()
        editor_key = store.session_id if store is not None else None
        items, foreign = [], {}
        for item in self._turn_queue.items():
            key = item.owner.draft_key
            if key == editor_key:
                items.append(item)
            else:
                foreign.setdefault(key, []).append(item)
        moved = 0
        if items and self._stash_editor_queue(items):
            moved = len(items)
        elif not items and foreign:
            # 外来组失败也要保全当前编辑，先存它以免成功提示冲掉外来组的错误。
            self._stash_draft()
        for group in foreign.values():
            self._stash_foreign_queue(group[0].owner, group)
        result = QueueFlushResult(moved, self._turn_queue.items())
        self._queue_flush_blocked = not result.ok
        self._sync_queue_strip()
        return result

    def _stash_editor_queue(self, items) -> bool:
        """先写合并快照。失败时编辑区、队列和临时文件的归属均原样保留。"""
        from ..chat.attachments import validate_attachment_additions

        current, cursor, paths = self._composer_state()
        parts = [current] if current else []
        candidates, missing = [], []
        for item in items:
            if item.raw_text or item.text:
                parts.append(item.raw_text or item.text)
            kept, reasons = self._verified_queue_paths(item)
            candidates.extend(Path(path) for path in kept)
            missing.extend(reasons)
        added = []
        if candidates:
            added, warnings = validate_attachment_additions(self.attachment_paths, candidates)
            if set(candidates).difference(self.attachment_paths, added):
                missing.extend(warnings or ['附件没有全部挂回'])
        if missing:
            self._show_draft_problem('排队附件无法合入草稿，消息仍在队列中：' + '；'.join(missing))
            return False
        text = '\n\n'.join(parts)
        staged = (text, cursor, paths + tuple(map(str, added)))
        if not self._stash_draft(staged=staged):
            return False
        self._remove_saved_queue(items)
        if text != current:
            self.set_input_text(text)
            self._set_composer_cursor(cursor)
        if added:
            self.attachments.attachment_paths.extend(added)
            self.attachments.refresh()
            self.attachments.changed.emit()
        return True

    def _stash_foreign_queue(self, owner, items) -> bool:
        """关窗时直接合入原会话草稿。保留入队指纹，恢复时再验，不经当前托盘。

        返回是否真的落盘并移出队列；草稿损坏/写失败时保留队列项并返回 False。
        """
        store = draft_store_mod.DraftStore(
            self.config, owner.draft_key,
            owner_session_id=owner.session_id, branch_id=owner.branch_id)
        read = store.read()
        if not read.ok and read.state != draft_store_mod.READ_MISSING:
            self._show_draft_problem(f"其他会话的排队消息无法保存：{read.reason}")
            return False
        draft = read.draft or draft_store_mod.Draft()
        parts = [draft.text] if draft.text else []
        parts.extend(item.raw_text or item.text for item in items)
        text = "\n\n".join(parts)
        refs = draft.refs + tuple(ref for item in items for ref in item.refs)
        result = store.write(
            text, cursor_pos=draft_store_mod.utf16_length(text), refs=refs)
        if not result.ok:
            self._show_draft_problem(f"其他会话的排队消息无法保存：{result.reason}")
            return False
        if result.notes:
            self._show_draft_problem("；".join(result.notes))
        self._remove_saved_queue(items)
        return True

    def _remove_saved_queue(self, items) -> None:
        for item in items:
            self._turn_queue.remove(item.message_id)
            self._queue_paths.pop(item.message_id, None)

    def _queue_is_foreign(self, current=None) -> bool:
        """队列里有没有**别条会话**的消息（有就不许自动派发）。"""
        current = current or self._composer_owner()
        return any(not self._queue_owner_is_current(item, current) for item in self._turn_queue.items())

    def _queue_discard_paths(self, message_id) -> None:
        """派发或明确丢弃后回收剪贴板临时文件；单条撤回只摘账并归还附件。"""
        from ..chat.attachment_tray import discard_clipboard_cache

        for path in self._queue_paths.pop(str(message_id or ""), ()) or ():
            try:
                discard_clipboard_cache(path)
            except Exception:  # noqa: BLE001 - 回收失败只是留个临时文件，不许中断派发
                pass

    def _queue_after_turn(self) -> None:
        """一轮收口之后的钩子：把队列里的下一条推出去（推一帧，避免与收口抢状态）。"""
        if not self._turn_queue.count():
            return
        if self._turn_queue.held():
            self._sync_queue_strip()
            return
        from PySide6.QtCore import QTimer

        QTimer.singleShot(0, self, self._dispatch_next_queued)
