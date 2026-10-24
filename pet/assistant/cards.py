# -*- coding: utf-8 -*-
"""助手的消息容器与卡片（S4）：**自建**的一格，不复用聊天窗的气泡。

为什么自建而不是复制 `pet/chat/widgets.py` 的 `MessageBubble`：那个气泡绑着会话
多选、头像主题色、背景图、历史分页与字符级宽度刷新，助手要的是"任务型"的一格
（结论 + 步骤 + 思考折叠 + 执行卡片）。**能复用的叶子照样复用**：

- Markdown 渲染：`pet/chat/markdown_view.markdown_to_html`（三面统一那一个）；
- 思考折叠：`pet/chat/activity_view.ThinkingPanel`（自带 `safe_reasoning` 凭据闸与
  中性标题「思考中… / 思考过程」）；
- 执行卡片：`pet/chat/exec_card.ExecTaskCard`（由 `activity_view.ExecCardPresenter`
  挂进来，本类只提供 `add_exec_card` 这个落点）；
- 确认卡：**不在这里**——授权面只有 `pet/chat/exec_confirm` 一个（同步在
  `exec_runtime` 里接好），助手不许自建授权框。

三条显示纪律：
1. **失败照实显示**：错误码/原因原样上屏，不用可爱词遮盖；
2. **状态行可见**：工具进度不折叠（折叠的是思考）；
3. **不预演**：没发生的结果不显示成已完成。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout

from ..chat.activity_view import ThinkingPanel
from ..chat.markdown_view import markdown_to_html

#: 状态行最多留几条（越早的工具进度越没用，留最近的）。
MAX_STEP_LINES = 8

#: 消息**角色**常量（聊天协议的 role，与存储命名空间 `ASSISTANT_NAMESPACE` 是两回事：
#: 前者是 `ChatMessage.role` 的取值，后者是 `sessions/<character_id>/` 的目录名）。
#: 助手包内需要这两个字面量的地方只在这里定义，其它模块引用常量
#: （AST 守卫见 `tests/test_assistant_guards.py`）。
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"

#: 消息格的状态（决定边框/颜色，**不**决定文案）。
STATE_STREAMING = "streaming"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"


class AssistantBubble(QFrame):
    """助手面板里的一格消息（用户或助手）。

    结构（自下而上）：正文标签 → 执行卡片宿主 → 状态行 → 思考折叠面板。
    思考面板在构造时把两个控件按次序挂进本格的布局（它刻意不是容器控件，
    见 `activity_view.ThinkingPanel` 的 docstring）。
    """

    def __init__(self, role: str, text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.role = str(role)
        self._state = STATE_DONE
        self._raw = ""
        self.setObjectName("assistant-bubble")
        self.setProperty("role", self.role)
        self.setProperty("state", self._state)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(12, 9, 12, 9)
        self._layout.setSpacing(6)

        self.thinking = ThinkingPanel(self, self._layout, self)

        self.body = QLabel(self)
        self.body.setObjectName("assistant-bubble-body")
        self.body.setWordWrap(True)
        self.body.setTextFormat(Qt.TextFormat.RichText)
        self.body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self._layout.addWidget(self.body)

        self.exec_host = QFrame(self)
        self.exec_host.setObjectName("assistant-exec-host")
        self._exec_layout = QVBoxLayout(self.exec_host)
        self._exec_layout.setContentsMargins(0, 0, 0, 0)
        self._exec_layout.setSpacing(6)
        self.exec_host.hide()
        self._layout.addWidget(self.exec_host)

        self.steps = QLabel(self)
        self.steps.setObjectName("assistant-steps")
        self.steps.setWordWrap(True)
        self.steps.setTextFormat(Qt.TextFormat.PlainText)
        self.steps.hide()
        self._layout.addWidget(self.steps)
        self._step_lines: list[str] = []

        self.set_content(text)

    # ---- 正文 ------------------------------------------------------------
    def text(self) -> str:
        return self._raw

    def set_content(self, text: str) -> None:
        self._raw = str(text or "")
        self.body.setText(self._render(self._raw))

    def append_text(self, text: str) -> None:
        self._raw += str(text or "")
        self.body.setText(self._render(self._raw))

    def _render(self, text: str) -> str:
        if not text:
            return ""
        if self.role == ROLE_USER:
            # 用户输入按纯文本显示：不让用户贴的 HTML/Markdown 被解释成结构
            return f"<div>{self._plain(text)}</div>"
        return markdown_to_html(text)

    @staticmethod
    def _plain(text: str) -> str:
        from html import escape

        return escape(text).replace("\n", "<br>")

    # ---- 状态行 ----------------------------------------------------------
    def add_step(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        self._step_lines.append(text)
        del self._step_lines[:-MAX_STEP_LINES]
        self.steps.setText("\n".join(f"· {item}" for item in self._step_lines))
        self.steps.show()

    def steps_text(self) -> str:
        return self.steps.text()

    # ---- 执行卡片 --------------------------------------------------------
    def add_exec_card(self, widget) -> None:
        """`ExecCardPresenter` 的回调落点（它有归属过滤与 100ms 节流）。"""
        self._exec_layout.addWidget(widget)
        self.exec_host.show()

    # ---- 终态 ------------------------------------------------------------
    def set_state(self, state: str) -> None:
        self._state = str(state)
        self.setProperty("state", self._state)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)

    def state(self) -> str:
        return self._state

    def finish(self, text: str = "") -> None:
        if text:
            self.set_content(text)
        self.thinking.finish()
        self.set_state(STATE_DONE)

    def fail(self, reason: str) -> None:
        """失败/被拒：**原样**把原因写在正文下面，不美化、不省略。"""
        self.thinking.finish()
        self.set_state(STATE_FAILED)
        line = str(reason or "未提供原因").strip()
        self.add_step(f"失败：{line}")

    def stopped(self) -> None:
        self.thinking.finish()
        self.set_state(STATE_STOPPED)
        self.add_step("已按用户要求停下（未完成）")
