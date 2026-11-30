# -*- coding: utf-8 -*-
"""聊天时间线上的 activity 展示：思考/联网过程面板与工具执行卡片。

从 `pet/chat/widgets.py` 拆出的唯一归属地（4.5.0 C 线）。两类 activity 都在这里：

- `ThinkingPanel`：气泡顶部的折叠面板（思考过程 + 工具/联网进度行）。它只认
  「已收到的文本行」，不知道这些行从哪来——`ChatService.activity` 的分发留在窗口；
- `ExecCardPresenter`：把执行卡片快照接到本节对话的时间线上（归属过滤、100ms
  节流、卡片登记）。节流与有界队列的**纯逻辑**在 `pet/chat/exec_card.py` 的
  `ExecCardDeck` 里，本类只做 Qt 侧的落点与刷新。

两个类都不决定文案与排队语义，只决定"显示成什么控件、在哪一格"。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import QLabel, QToolButton

from . import agent_progress
from .credential_shapes import credential_kind

#: 执行卡片的渲染节流（受控执行 v2 §2.7.3：每 100ms 最多一次，多次更新合并成一条）。
EXEC_CARD_INTERVAL_MS = 100

#: 流式文本（思考 / 正文）的上屏节拍：一拍 80ms，这期间到达的多条增量合并成一次重排。
#: 两个落点共用这一个数字：思考面板的 `_refresh_timer`（下面）与助手消息格的正文
#: （`pet.assistant.cards.AssistantBubble.append_text`）。为什么必须合并：一次重排要把
#: **整篇**重新解析一遍，而增量是逐 token 来的——逐帧重排长答案就是 O(n²)。
STREAM_TEXT_INTERVAL_MS = 80

#: 思考正文命中高置信凭据形态时的**固定**替换文案：原文既不上屏也不落盘。
THOUGHT_CREDENTIAL_REDACTED = "思考内容含疑似凭据，已隐去"

#: 思考面板的中性标题（4.5.0 撤回人设塑形后只有这两条，不随扮演/干活切换）。
#: 标题只报状态与字数，绝不反推或改写思考内容，也不把工具/联网进度冒充思考。
#: 表情前缀是**可关的**（`ThinkingPanel(icons=False)`，助手面板用）：标题文案本身
#: 与图标分开定义，关掉图标后正好是「思考中… / 思考过程」。
THINKING_TITLE_TEXT = "思考中…"
THINKING_DONE_TITLE_TEXT = "思考过程"
THINKING_ICON = "💭"
THINKING_TITLE = f"{THINKING_ICON} {THINKING_TITLE_TEXT}"
THINKING_DONE_TITLE = f"{THINKING_ICON} {THINKING_DONE_TITLE_TEXT}"


def safe_reasoning(text) -> str:
    """思考正文的出口过滤（fail-closed）：整段命中凭据形态 → 固定提示，否则逐字返回。

    检查的是**累计全文**——调用方每次拿整段 reasoning 来问，所以跨流式 chunk 拼出来的
    密钥同样会被拦下（只看单个增量会漏）。`record`（落盘）与 `refresh`（上屏）共用这
    一个纯函数，两条出口不可能不一致。这是思考出口**唯一**的硬闸：路径/场景这类内容
    仍靠提示词（软约束），不要把它当成通用脱敏。
    """
    return THOUGHT_CREDENTIAL_REDACTED if credential_kind(text) else str(text or "")


class ThinkingPanel(QObject):
    """思考过程 / 联网检索过程：默认隐藏，收到对应事件才出现；可点击折叠。

    面板由两个控件组成（折叠按钮 + 正文标签），构造时按**原次序**挂进宿主给的
    布局——它刻意不是容器控件：拆分前这两个控件就是气泡 surface 的直接子控件，
    多包一层 `QWidget` 会改变控件树（findChildren/QSS 祖先链）并给每个气泡加一次
    布局与 polish 的成本。归属搬走的是**行为**（攒行、算摘要、展开/收起），落位
    仍由宿主气泡决定。

    面板自身只负责三件事：攒行、算摘要文案、按点击展开/收起。
    """

    def __init__(self, surface, layout, parent=None, *, icons: bool = True,
                 show_char_count: bool = True, live_preview_lines: int = 0):
        """``icons=False``：标题不带表情前缀（助手面板要中性标题，聊天窗保持原样）。
        ``show_char_count=False``：标题不带「（N 字）」——助手面板用（A4）。

        ``live_preview_lines=N``：**流式期间**正文只显示最后 N 行（尾部窗口），0 = 全文
        （聊天窗默认）。

        默认 ``True`` ⇒ 聊天窗逐字节不变；这三个是**唯一**按宿主分叉的呈现开关，
        折叠行为、凭据闸、落盘记录都不受影响。关掉字数时，标题里也没有任何按长度分支
        的文案：被凭据闸替换后的正文长度同样不留痕（那本身就是一条侧信道）。

        为什么要有 ``live_preview_lines``：上游 Kimi Code 的思考块在流式时只露**最后
        两行**（`src/tui/components/messages/thinking.ts:151-156`，
        `THINKING_PREVIEW_LINES = 2`），定格后才按头部两行折叠。工作面板上把整段思考
        实时铺开会把正文挤成一条越来越长的灰墙——助手面板因此开 2 行窗口，聊天窗保持
        全文。
        """
        super().__init__(parent)
        self._icons = bool(icons)
        self._show_char_count = bool(show_char_count)
        self._live_preview_lines = max(0, int(live_preview_lines))
        self._reasoning_text = ""
        self._activity_lines: list[str] = []
        self._thinking_done = False
        self.toggle = QToolButton(surface)
        self.toggle.setObjectName("thinking-toggle")
        self.toggle.setCheckable(True)
        self.toggle.setChecked(True)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.toggle.setStyleSheet(
            "QToolButton#thinking-toggle { border: none; background: transparent; padding: 2px 0;"
            " color: rgba(128,128,128,0.95); font-size: 12px; text-align: left; }"
            "QToolButton#thinking-toggle:hover { color: rgba(90,140,220,1); }"
        )
        self.toggle.toggled.connect(self._on_toggled)
        self.toggle.hide()
        layout.addWidget(self.toggle)
        self.body = QLabel(surface)
        self.body.setObjectName("thinking-body")
        self.body.setWordWrap(True)
        self.body.setTextFormat(Qt.TextFormat.PlainText)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.body.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.body.setStyleSheet(
            "QLabel#thinking-body { color: rgba(128,128,128,0.95); font-size: 12px;"
            " border-left: 2px solid rgba(128,128,128,0.35); padding: 2px 0 2px 10px; margin: 2px 0 8px 0; }"
        )
        self.body.hide()
        layout.addWidget(self.body)
        # 思维链增量很密：合并到一拍（`STREAM_TEXT_INTERVAL_MS`）刷一次，避免长文本每个
        # token 都把整篇重排一遍
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(STREAM_TEXT_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self.refresh)

    # ---- 攒行 ------------------------------------------------------------

    @property
    def has_content(self) -> bool:
        return bool(self._reasoning_text or self._activity_lines)

    @property
    def record(self) -> tuple[str, list[str]]:
        """(思考过程, 联网进度行)，随回复一起落盘，重新打开会话时回显。

        思考正文走 :func:`safe_reasoning`：命中凭据形态时落盘的是固定提示，原文不进
        会话文件（`_reasoning_text` 仍留原文，只为让同一道闸在上屏侧也生效）。
        """
        return self._display_reasoning(), list(self._activity_lines)

    def _display_reasoning(self) -> str:
        """上屏/落盘共用的那一份思考正文（唯一出口，见 :func:`safe_reasoning`）。"""
        return safe_reasoning(self._reasoning_text)

    def append_reasoning(self, text: str) -> None:
        self._reasoning_text += str(text)
        self._show_panel()

    def add_activity(self, text: str) -> None:
        self._activity_lines.append(str(text))
        self._show_panel()

    def restore(self, reasoning: str, activity: list[str] | None = None) -> None:
        """从会话记录恢复思考 / 联网面板（收起状态）。"""
        self._reasoning_text = str(reasoning or "")
        self._activity_lines = [str(x) for x in (activity or [])]
        if not self.has_content:
            return
        self._thinking_done = True
        self.toggle.setChecked(False)
        self.toggle.show()
        self.refresh()

    def finish(self) -> None:
        """正文开始输出或本轮结束：面板收起为一行摘要，点击可展开。"""
        if self._thinking_done or not self.has_content:
            return
        self._thinking_done = True
        self.toggle.setChecked(False)
        self.refresh()

    # ---- 展示 ------------------------------------------------------------

    def _show_panel(self) -> None:
        if self.toggle.isHidden():
            self.toggle.show()
            self.body.setVisible(self.toggle.isChecked())
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _label(self, icon: str, text: str) -> str:
        """标题 = 图标 + 文案；``icons=False`` 时只给文案（不含任何表情前缀）。"""
        return f"{icon} {text}" if self._icons else text

    def _summary(self, visible: str | None = None) -> str:
        """标题行。``visible`` 是**上屏那一份**思考正文（`refresh` 已经算过一次，传进来
        避免同一次刷新扫两遍全文）；省略时自己算。"""
        if visible is None:
            visible = self._display_reasoning()
        buckets = [agent_progress.line_bucket(line) for line in self._activity_lines]
        searched = "search" in buckets
        used_tools = "tool" in buckets
        # agent 模式（挂着 fs/memory 工具）本轮没调工具时，activity 行不以任何
        # 前缀命中——不能回落成「联网」文案（k3 审查建议 2）
        agent_hint = any("工具" in line for line in self._activity_lines)
        if not self._thinking_done:
            if self._reasoning_text:
                label = self._label(THINKING_ICON, THINKING_TITLE_TEXT)
            elif used_tools:
                label = self._label("🛠", "工具调用中…")
            elif agent_hint:
                label = self._label("🛠", "工具判断中…")
            else:
                label = self._label("🌐", "联网检索中…")
        elif self._reasoning_text and searched:
            label = f"{self._label(THINKING_ICON, THINKING_DONE_TITLE_TEXT)}（已联网搜索）"
        elif self._reasoning_text:
            label = self._label(THINKING_ICON, THINKING_DONE_TITLE_TEXT)
        elif searched:
            label = self._label("🔍", "已联网搜索")
        elif used_tools:
            label = self._label("🛠", "已调用工具")
        elif agent_hint:
            label = self._label("🛠", "工具判断过程")
        else:
            label = self._label("🌐", "联网检索过程")
        arrow = "▾" if self.toggle.isChecked() else "▸"
        if not self._show_char_count:
            return f"{arrow} {label}"
        # 字数取自**上屏的那一份**：被凭据闸替换后标题不许再报原文长度（那本身就是
        # 一条侧信道：能反推密钥有几个字符）。宿主关掉字数时上面已提前返回，
        # 标题里不再有任何与长度相关的分支。
        return f"{arrow} {label}（{len(visible)} 字）" if visible else f"{arrow} {label}"

    def _live_window(self, reasoning: str) -> str:
        """流式期间只留最后 ``live_preview_lines`` 行；定格后 / 未开关时逐字返回。

        尾部窗口是上游的选择（流式看尾巴＝看最新），与「定格后看头部两行」不冲突：
        定格那一态在本类里是**收起成一行标题**，正文要么不可见，要么用户亲手展开——
        展开就该看全文，不能再截。
        """
        limit = self._live_preview_lines
        if limit <= 0 or self._thinking_done:
            return reasoning
        lines = reasoning.splitlines()
        if len(lines) <= limit:
            return reasoning
        return "\n".join(lines[-limit:])

    def refresh(self) -> None:
        parts = []
        if self._activity_lines:
            parts.append("\n".join(self._activity_lines))
        reasoning = self._display_reasoning()
        if reasoning:
            parts.append(self._live_window(reasoning.strip()))
        self.body.setText("\n\n".join(parts))
        self.toggle.setText(self._summary(reasoning))

    def _on_toggled(self, checked: bool) -> None:
        if not self.has_content:
            return
        self.body.setVisible(checked)
        self.refresh()


class ExecCardPresenter(QObject):
    """执行卡片在本窗时间线上的落点：归属过滤 + 节流渲染 + 卡片登记。

    归属规则（spec §4.3-7）：只认本节对话的会话 id，别的窗口的卡片不串窗；
    快照按 100ms 节流合并（`ExecCardDeck` 决定"这次该渲染哪一条"），本次窗只负责
    把它挂到在途气泡里。没有在途气泡时这一格没有落点——结果仍会进工具结果。
    """

    def __init__(self, *, session_id_provider, bubble_provider, on_rendered=None, parent=None):
        super().__init__(parent)
        self._session_id_provider = session_id_provider
        self._bubble_provider = bubble_provider
        self._on_rendered = on_rendered
        self._deck = None
        self._cards: dict = {}
        self._timer = QTimer(self)
        self._timer.setInterval(int(EXEC_CARD_INTERVAL_MS))
        self._timer.timeout.connect(self.drain)

    def attach(self) -> None:
        """接到进程级执行快照总线（卡片只是展示层，接线失败不影响对话）。"""
        try:
            from .exec_card import card_bus

            card_bus().signal.connect(self.snapshot, Qt.ConnectionType.QueuedConnection)
        except Exception:  # noqa: BLE001 - 卡片只是展示层，失败不影响对话
            logging.getLogger(__name__).exception("执行卡片总线接线失败")

    def snapshot(self, snapshot) -> None:
        """收到一条执行快照：登记到本节对话的卡片，按 100ms 节流渲染。"""
        from .exec_card import ExecCardDeck

        owner = str(getattr(snapshot, "session_id", "") or "")
        current = str(self._session_id_provider() or "")
        if owner and owner != current:
            return  # 别的窗口的会话：卡片不串窗
        if self._deck is None:
            self._deck = ExecCardDeck()
        ready = self._deck.apply(snapshot)
        if ready is not None:
            self._render(*ready)
        if not self._timer.isActive():
            self._timer.start()

    def drain(self) -> None:
        if self._deck is None:
            self._timer.stop()
            return
        ready = self._deck.drain()
        if ready is None:
            self._timer.stop()
            return
        self._render(*ready)

    def _render(self, key: str, snapshot) -> None:
        from .exec_card import ExecTaskCard

        card = self._cards.get(key)
        if card is None:
            bubble = self._bubble_provider()
            if bubble is None:
                return  # 没有在途气泡：这一格没有落点（结果仍会进工具结果）
            card = ExecTaskCard()
            self._cards[key] = card
            bubble.add_exec_card(card.widget)
        card.apply(snapshot)
        if self._on_rendered is not None:
            self._on_rendered()
