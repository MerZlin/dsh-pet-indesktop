# -*- coding: utf-8 -*-
"""受控执行 v2：确认框的 Qt 适配器（SPEC §1.7 / §2.3.2 T5–T9b / §4.3-6）。

`pet/agent_exec/confirm.py` 只定义接口与测试 fake；**真窗口在这里**。四条契约
（写在接口上、由本适配器保证）：

1. **`on_shown()` 在协调器线程上执行**。`ask()` 是协调器线程调进来的同步方法：它发一个
   queued signal 让 GUI 线程建窗，然后**在本线程**等到「已展示」再调 `on_shown()`
   ——T5 的那次审计 fsync 因此永远不会落在 GUI 线程上（§2.5.7）。
2. **超时从实际展示起算**（T8）。`ConfirmDeadline.start()` 由本适配器在收到「已展示」
   的那一刻调用，而不是在 `ask()` 之前。
3. **`close()` 必须能打断正在等待的 `ask()`**，早到的 `close()` 也要生效（T9b 的
   新输入、取消入口都可能早于窗口创建）。
4. **回执绑定展示的那份快照**：`ConfirmDecision.request_digest` 由 `ask()` 收到的摘要
   原样带回，协调器会再校验一次（错摘要= 拒绝）。

防伪造（§1.7）逐条落在 `ExecConfirmDialog` 上：

- 标题 / 风险说明 / 按钮**全部由程序生成**；模型的 `argv` 只进数据区（只读文本框），
  不参与任何文案拼接。
- **来源行只由可信端给出**：定时任务那一侧把「任务标题 + 原定时刻」放进
  `Submission.source_note`，用户当场的请求没有这一行。它进的是程序生成的区块，
  同级消毒、不参与授权摘要（v3 §2.11-B1）。
- **纯文本**：所有文本 `setTextFormat(Qt.PlainText)`；控制字符（C0/C1）、双向控制符
  （U+202A–202E / U+2066–2069 / U+200E/200F）与富文本标记一律消毒后显示，链接不渲染。
- **argv 逐项一行、完整可滚动**：每个参数单独一行（`[i] value`），不做省略——差异必须
  看得见；内容再长也只是滚动条变长，不挤压按钮（按钮在滚动区之外的固定页脚）。
- **默认焦点在「拒绝」**，`Enter`/`Space` **不绑定允许**（对话框吞掉这两个键；两个按钮
  都 `setAutoDefault(False)`、不设 default）。
- **确认框永不记忆授权**：每个请求新建对话框、新 nonce、新 60s 窗口；没有任何
  「以后都允许 / 本次会话允许」的状态，关掉即丢。
- **不接受非真实点击**：`clicked` 只有在「同一个按钮先收到过真实 `pressed`」且
  「对话框是当前应用级模态窗口」且「nonce 与本次展示一致」时才被采纳；
  `button.click()` 这类程序化激活没有 `pressed`，因此不产生授权。
  诚实边界：同进程内**投递真实事件**的代码等价于已经能执行任意代码（§0.4），
  这不是本层能拦的；本层拦的是「用按钮 API 假装用户点了」。

无 `QApplication` / 无可用窗口 / 父窗已销毁 → 直接 `no_surface`（T6：不扣预算、不写账本）。

**授权档位（2026-10-25）**：`pet/chat/exec_trust.TrustConfirmBroker` 会包住本适配器，
`always` 档下整张卡片**根本不会被构造**（不建窗、不展示、没有 60s 窗口）。被跳过的是
「这张卡 + 一次真实点击」，本模块上面那些防伪造闸（nonce、真实按下、纯文本消毒、
只读数据区）一条都没被放宽——它们只在卡片真的出现时才有意义。
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QObject, QThread, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..agent_exec.confirm import (
    DECISION_ALLOW,
    DECISION_CANCELLED,
    DECISION_DENY,
    DECISION_EXPIRED,
    DECISION_NO_SURFACE,
    DECISION_SUPERSEDED,
    ConfirmBroker,
    ConfirmDecision,
    ConfirmDeadline,
    ConfirmPresentation,
)
# 防伪造的可见面零件住在 `pet/confirm_ui.py`（不依赖 pet.chat）：定时任务确认卡与
# 本模块共用同一份实现。这里 import 回来只为**保兼容**（旧名仍是本模块的 API）。
from ..confirm_ui import BIDI_CONTROLS, _GuardedButton, sanitize_display, widget_parent

__all__ = [
    "BIDI_CONTROLS",
    "ExecConfirmDialog",
    "QtConfirmBroker",
    "sanitize_display",
    "title_for",
    "widget_parent",
]

#: 确认框的**外观**样式（复审 P0-6）。色值与助手面板的蓝白工作台同一套，但这里是
#: 自包含的一份：`pet.chat` 不许反向依赖 `pet.assistant`（依赖方向见 AGENTS.md），
#: 所以只能"抄色值 + 注明来源"，不许 import。
#: 行为/默认值/超时/返回值一概不在这份样式能碰的范围内——它只设置控件外观。
_EXEC_CONFIRM_QSS = """
/* 圆角/描边与助手面板同一套：卡片 12、对话框 14、描边只用 #DDE4F0 一族 */
QDialog#execConfirmDialog { background: #F4F8FF; }
QFrame#execConfirmCard {
    background: #FFFFFF;
    border: 1px solid #DDE4F0;
    border-radius: 14px;
}
QLabel#execConfirmTitle { color: #202A44; font-size: 15px; font-weight: 600; }
QLabel#execConfirmRiskChip {
    color: #9A6A28; background: #FCF2DF; border: 1px solid #F0DFBE;
    border-radius: 8px; padding: 1px 8px; font-size: 12px;
}
QLabel#execConfirmRiskChip[severity="high"] {
    color: #D2554E; background: #FDECEA; border: 1px solid #F2C7C3;
}
QLabel#execConfirmHeadline { color: #64708A; font-size: 12.5px; }
QLabel#execConfirmSource { color: #64708A; font-size: 12.5px; }
QLabel#execConfirmRisk { color: #202A44; font-size: 13px; }
QLabel#execConfirmTier { color: #64708A; font-size: 12px; }
QLabel#execConfirmMeta { color: #64708A; font-size: 12.5px; }
QLabel#execConfirmCountdown { color: #9A6A28; font-size: 12px; }
QLabel#execConfirmDataTitle { color: #64708A; font-size: 12.5px; }
QPlainTextEdit#execConfirmArgv {
    background: #EEF2F8;
    border: 1px solid #DDE4F0;
    border-radius: 8px;
    padding: 10px 12px;
    color: #202A44;
    font-size: 12.5px;
}
QFrame#execConfirmFooter { background: transparent; border: none; }
QPushButton#execConfirmDeny {
    background: #FFFFFF; border: 1px solid #DDE4F0; border-radius: 10px;
    padding: 7px 16px; font-size: 13px; color: #202A44;
}
QPushButton#execConfirmDeny:hover { border-color: #4F7BFF; color: #335FD6; }
QPushButton#execConfirmDeny:focus { border: 2px solid #4F7BFF; }
QPushButton#execConfirmAllow {
    background: #4F7BFF; border: none; border-radius: 10px;
    padding: 8px 18px; font-size: 13px; font-weight: 500; color: #FFFFFF;
}
QPushButton#execConfirmAllow:hover { background: #335FD6; }
"""

#: 展示期最多等多久「窗口真的建出来」（GUI 线程忙时别把 60s 预算算进去）。
_SHOW_TIMEOUT_S = 5.0
#: 对话框内容区的最大高度：再长的 argv 只让滚动条变长，按钮永远在页脚（§1.7 末条）。
_CONTENT_MAX_HEIGHT = 320
#: 命令块最多显示几行（复审 P0-6：高度自适应，最多 6 行）
_ARGV_MAX_ROWS = 6


def title_for(tier: int) -> str:
    """标题由程序生成（L3 的红色警示体现在标题与首行风险文案上）。"""
    return "确认执行（高风险：L3）" if int(tier) >= 3 else "确认执行（L2：效果可枚举）"


@dataclass
class _Pending:
    """一次展示的簿记（协调器线程与 GUI 线程之间唯一共享的可变结构）。"""

    request_id: str
    digest: str
    window: ConfirmDeadline
    shown: threading.Event
    decided: threading.Event
    decision: str = ""
    closed_reason: str = "cancelled"
    nonce: str = ""
    dialog: QWidget | None = None


@dataclass
class _CloseRequest:
    request_id: str


class _Bridge(QObject):
    """GUI 线程上的入口：把「建窗 / 关窗」变成 queued signal 投递到自己这一侧。"""

    show_requested = Signal(object)
    close_requested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.broker: "QtConfirmBroker | None" = None
        self.show_requested.connect(self._on_show, Qt.ConnectionType.QueuedConnection)
        self.close_requested.connect(self._on_close, Qt.ConnectionType.QueuedConnection)

    # 两个槽都只在 GUI 线程执行。
    def _on_show(self, pending: _Pending) -> None:
        if self.broker is not None:
            self.broker._present(pending)

    def _on_close(self, request: _CloseRequest) -> None:
        if self.broker is not None:
            self.broker._close_dialog(request.request_id)


class ExecConfirmDialog(QDialog):
    """一次执行的确认框。**每次请求新建一个**，没有任何跨请求状态。"""

    def __init__(self, presentation: ConfirmPresentation, *, digest_hint: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("execConfirmDialog")
        self.setWindowTitle(title_for(presentation.effective_tier))
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._nonce = secrets.token_hex(16)
        self._digest_hint = str(digest_hint)
        self._request_id = presentation.request_id
        self._allow_pressed = False
        self._decision_sent = False
        self._on_decided: Callable[[str, str, str], None] | None = None
        self._allow_button: QPushButton
        self._deadline_mono: float | None = None

        self.setStyleSheet(_EXEC_CONFIRM_QSS)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(0)
        card = QFrame(self)
        card.setObjectName("execConfirmCard")
        # 与抽屉同一套中性扩散阴影：卡片浮在 12px 的浅蓝留白上，不是一堵白墙
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(24.0)
        shadow.setOffset(0.0, 0.0)
        shadow.setColor(QColor(20, 40, 90, 31))
        card.setGraphicsEffect(shadow)
        outer.addWidget(card)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        # ---- 程序生成的部分（模型永远够不到这些文案） ----------------------
        # 标题行：一句人话问题 + 风险等级小标签（都按 effective_tier 程序生成）
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        title = QLabel("要执行这条命令吗？", card)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setObjectName("execConfirmTitle")
        title_row.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        tier_value = int(presentation.effective_tier)
        chip_text = "高风险" if tier_value >= 3 else ("中风险" if tier_value >= 2 else "低风险")
        chip = QLabel(chip_text, card)
        chip.setTextFormat(Qt.TextFormat.PlainText)
        chip.setObjectName("execConfirmRiskChip")
        if tier_value >= 3:
            chip.setProperty("severity", "high")
        title_row.addWidget(chip, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        layout.addLayout(title_row)

        headline = QLabel(
            f"配方：{sanitize_display(presentation.recipe_id)}",
            card,
        )
        headline.setTextFormat(Qt.TextFormat.PlainText)
        headline.setWordWrap(True)
        headline.setObjectName("execConfirmHeadline")
        layout.addWidget(headline)

        # 来源行（v3 §2.11-B1）：谁发起的这次请求。只由可信端给出（定时任务），
        # 用户当场的请求没有这一行；文本与其他区块同级消毒，不渲染任何富文本。
        if presentation.source_lines:
            source = QLabel(
                "来源：" + "\n".join(sanitize_display(line) for line in presentation.source_lines),
                card,
            )
            source.setTextFormat(Qt.TextFormat.PlainText)
            source.setWordWrap(True)
            source.setObjectName("execConfirmSource")
            layout.addWidget(source)

        risk_text = "\n".join(sanitize_display(line) for line in presentation.risk_lines)
        risk = QLabel(risk_text, card)
        risk.setTextFormat(Qt.TextFormat.PlainText)
        risk.setWordWrap(True)
        risk.setObjectName("execConfirmRisk")
        if int(presentation.effective_tier) >= 3:
            risk.setProperty("severity", "high")
        layout.addWidget(risk)

        if presentation.tier_lines:
            tier_label = QLabel(
                "\n".join(sanitize_display(line) for line in presentation.tier_lines), card
            )
            tier_label.setTextFormat(Qt.TextFormat.PlainText)
            tier_label.setWordWrap(True)
            tier_label.setObjectName("execConfirmTier")
            layout.addWidget(tier_label)

        # ---- 数据区（只读、纯文本、逐项一行、可滚动） ----------------------
        data_title = QLabel("将执行的命令（每行一个参数，参数边界原样保留）：", card)
        data_title.setTextFormat(Qt.TextFormat.PlainText)
        data_title.setObjectName("execConfirmDataTitle")
        layout.addWidget(data_title)
        self.argv_view = QPlainTextEdit(card)
        self.argv_view.setObjectName("execConfirmArgv")
        self.argv_view.setReadOnly(True)
        self.argv_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.argv_view.setPlainText(
            "\n".join(
                f"[{index + 1}] {sanitize_display(token)}"
                for index, token in enumerate(presentation.argv_display)
            )
        )
        # 高度自适应：最多 6 行（再多就块内滚动），不再固定 320 留出大片空白
        document = self.argv_view.document()
        document.setDocumentMargin(0)
        # 行高按**实际排版出来的块高**量（fontMetrics.lineSpacing 与真机渲染差 1px，
        # 差这一像素就会把第 7 行露出一条边）
        block = document.documentLayout().blockBoundingRect(document.firstBlock())
        line_height = max(12, int(round(block.height())) + 1)
        rows = max(1, min(_ARGV_MAX_ROWS, len(presentation.argv_display) or 1))
        # 内容 = rows 行 + 上下内边距各 10（与 QSS 的 padding 一致）+ 2px 边
        self.argv_view.setFixedHeight(min(_CONTENT_MAX_HEIGHT, rows * line_height + 22))
        self.argv_view.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.argv_view)

        cwd_label = QLabel(
            "工作目录：" + ("替身空目录" if presentation.cwd_role == "sandbox_cwd" else "工作区根目录")
            + f"\n执行预算上限：本次最多 {int(presentation.timeout_s)} 秒；每回合执行预算 120 秒，"
            "每次确认最多等 60 秒（最坏约 5 分钟）。",
            card,
        )
        cwd_label.setTextFormat(Qt.TextFormat.PlainText)
        cwd_label.setWordWrap(True)
        cwd_label.setObjectName("execConfirmMeta")
        layout.addWidget(cwd_label)

        self.countdown = QLabel("", card)
        self.countdown.setTextFormat(Qt.TextFormat.PlainText)
        self.countdown.setObjectName("execConfirmCountdown")
        layout.addWidget(self.countdown)

        # ---- 页脚：按钮在滚动区之外，内容再长也挤不走它 ---------------------
        footer = QFrame(card)
        footer.setObjectName("execConfirmFooter")
        buttons = QHBoxLayout(footer)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(10)
        buttons.addStretch(1)
        self.deny_button = QPushButton("拒绝", footer)
        self.deny_button.setObjectName("execConfirmDeny")
        self.deny_button.setAutoDefault(False)
        self.deny_button.setDefault(False)
        self.deny_button.clicked.connect(self._on_deny_clicked)
        buttons.addWidget(self.deny_button)
        self.allow_button = _GuardedButton("允许本次执行", footer)
        self.allow_button.setObjectName("execConfirmAllow")
        self.allow_button.setAutoDefault(False)
        self.allow_button.setDefault(False)
        # 允许按钮不拿焦点：键盘（Tab/Space）因此够不到它，§1.7「Enter/Space 不绑定允许」。
        self.allow_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.allow_button.pressed.connect(self._on_allow_pressed)
        self.allow_button.clicked.connect(self._on_allow_clicked)
        buttons.addWidget(self.allow_button)
        layout.addWidget(footer)

        self.setMinimumWidth(520)
        self.setMaximumWidth(760)

    @property
    def nonce(self) -> str:
        """本次展示的 nonce（bridge 用它判定回执属于哪一次展示）。"""
        return self._nonce

    # ---- 外部接线 --------------------------------------------------------

    def bind(self, on_decided: Callable[[str, str, str], None]) -> None:
        """把决定送回去的回调（bridge 的 GUI 线程侧）。参数：`(request_id, decision, nonce)`。"""
        self._on_decided = on_decided

    def start_countdown(self, window: ConfirmDeadline, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._deadline_mono = window.deadline_mono
        timer = QTimer(self)
        timer.setInterval(1000)
        timer.timeout.connect(lambda: self._tick(timer, clock))
        self._countdown_timer = timer
        timer.start()
        self._tick(timer, clock)

    def _tick(self, timer: QTimer, clock: Callable[[], float]) -> None:
        if self._deadline_mono is None:
            return
        remaining = int(round(self._deadline_mono - clock()))
        if remaining <= 0:
            self.countdown.setText("已超时，本次不会执行。")
            timer.stop()
            return
        self.countdown.setText(f"还剩 {remaining} 秒未操作将自动拒绝")

    # ---- 防伪造的三道闸 --------------------------------------------------

    def _real_activation(self) -> bool:
        """真实点击判定：对话框是当前应用级模态窗口。"""
        return self.isVisible() and QApplication.activeModalWidget() is self

    def _on_allow_pressed(self) -> None:
        self._allow_pressed = self.allow_button.had_real_press

    def _on_allow_clicked(self) -> None:
        if not self._allow_pressed or not self.allow_button.had_real_press:
            # 没有真实鼠标按下过的 `clicked`：只可能是程序化激活（`button.click()` 等）。
            return
        if not self._real_activation():
            return
        self._emit(DECISION_ALLOW)

    def _on_deny_clicked(self) -> None:
        if not self._real_activation():
            return
        self._emit(DECISION_DENY)

    def _emit(self, decision: str) -> None:
        if self._decision_sent:
            return
        self._decision_sent = True
        if self._on_decided is not None:
            self._on_decided(self._request_id, str(decision), self._nonce)
        self.accept()

    # ---- 键鼠 ------------------------------------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt 接口
        key = event.key()
        # Enter / Return / Space **永不**构成允许；连同默认按钮语义一起吞掉。
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            # Esc = 取消（不是拒绝按钮，但绝不等于允许）。
            self._emit(DECISION_CANCELLED)
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        super().showEvent(event)
        # 默认焦点在「拒绝」：键盘误触的默认方向必须是「不执行」（§1.7）。
        self.deny_button.setFocus(Qt.FocusReason.OtherFocusReason)


class QtConfirmBroker(ConfirmBroker):
    """把协调器的 `ask()` 接到真窗口上（GUI 线程建窗、协调器线程等决定）。"""

    def __init__(
        self,
        *,
        parent_provider: Callable[[], QWidget | None] | None = None,
        surface_provider: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._parent_provider = parent_provider
        self._surface_provider = surface_provider
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._closed: dict[str, str] = {}
        self._bridge: _Bridge | None = None
        self.presented: list[ConfirmPresentation] = []
        # **必须在这里（GUI 线程）建 bridge**：`ask()` 是从协调器线程调进来的，在那儿
        # 懒建 QObject 会让它的线程亲和性落在协调器线程上，queued signal 于是永远等不到
        # 事件循环（窗口建不出来，60s 一次都弹不了）。
        self._ensure_bridge()

    # ---- 观测 ------------------------------------------------------------

    def dialog_for(self, request_id: str):
        """当前展示中的对话框（测试与诊断用；产品代码不依赖它）。"""
        return getattr(self, "_dialogs", {}).get(request_id)

    # ---- 生命周期 --------------------------------------------------------

    def _ensure_bridge(self) -> _Bridge | None:
        """bridge 只在 **GUI 线程**上建：它的 queued 槽要由 GUI 事件循环来跑。

        在别的线程里建 `QObject`，它的线程亲和性就落在那个线程上，`show_requested` 的
        queued 槽永远等不到事件循环（窗口建不出来、`ask()` 只能等 `_SHOW_TIMEOUT_S` 后
        按 `no_surface` 拒绝——那是「没有可用界面」，比「悄悄吞掉确认请求」诚实）。
        """
        app = QApplication.instance()
        if app is None:
            return None
        if self._bridge is None:
            if app.thread() is not QThread.currentThread():
                return None
            self._bridge = _Bridge()
            self._bridge.broker = self
        return self._bridge

    def surface_available(self) -> bool:
        if QApplication.instance() is None:
            return False
        if self._surface_provider is not None:
            try:
                return bool(self._surface_provider())
            except Exception:  # noqa: BLE001 - 判定失败按「不可展示」
                return False
        return True

    # ---- ConfirmBroker ---------------------------------------------------

    def ask(
        self,
        presentation: ConfirmPresentation,
        *,
        request_digest: str,
        window: ConfirmDeadline,
        on_shown: Callable[[], None],
    ) -> ConfirmDecision:
        request_id = presentation.request_id
        bridge = self._ensure_bridge()
        if bridge is None or not self.surface_available():
            with self._lock:
                self.presented.append(presentation)
            return ConfirmDecision(request_id, DECISION_NO_SURFACE)

        with self._lock:
            closed_reason = self._closed.pop(request_id, None)
        if closed_reason is not None:
            # 关闭早于展示：直接按关闭原因返回（T9b / 取消入口），绝不弹窗。
            return ConfirmDecision(request_id, _decision_for_close(closed_reason))

        pending = _Pending(
            request_id=request_id,
            digest=str(request_digest),
            window=window,
            shown=threading.Event(),
            decided=threading.Event(),
        )
        with self._lock:
            self._pending[request_id] = pending
            self.presented.append(presentation)
        bridge.show_requested.emit(pending)

        if not pending.shown.wait(_SHOW_TIMEOUT_S):
            # 窗口没建出来（GUI 线程忙/父窗没了）：按「不可展示」拒绝，不扣预算。
            self._forget(request_id)
            self._request_close(request_id)
            return ConfirmDecision(request_id, DECISION_NO_SURFACE)

        # 展示那一刻：T8 的 60s 从这里起算；T5 的 on_shown() 在**本线程**（协调器线程）跑。
        window.start()
        on_shown()
        if not pending.decided.wait(window.remaining()):
            # 到期：关窗、丢弃之后的迟到点击（T8）。
            self._forget(request_id)
            self._request_close(request_id)
            return ConfirmDecision(request_id, DECISION_EXPIRED)

        with self._lock:
            decision = pending.decision or DECISION_CANCELLED
            self._pending.pop(request_id, None)
            if decision == DECISION_ALLOW:
                return ConfirmDecision(request_id, decision, pending.digest)
            return ConfirmDecision(request_id, decision)

    def close(self, request_id: str, reason: str) -> None:
        with self._lock:
            pending = self._pending.pop(request_id, None)
            if pending is None:
                # 还没展示（或已经结束）：记住关闭原因，下一次 `ask()` 立刻返回。
                self._closed[request_id] = str(reason)
                return
            pending.decision = _decision_for_close(reason)
            pending.decided.set()
        self._request_close(request_id)

    # ---- GUI 线程侧（由 _Bridge 的 queued 槽调用） ------------------------

    def _present(self, pending: _Pending) -> None:
        try:
            parent = self._parent_provider() if self._parent_provider is not None else None
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("执行确认框的父窗取用失败（按无父窗展示）")
            parent = None
        parent = widget_parent(parent)
        presentation = next(
            (item for item in reversed(self.presented) if item.request_id == pending.request_id), None
        )
        if presentation is None:
            pending.shown.set()
            pending.decision = DECISION_NO_SURFACE
            pending.decided.set()
            return
        try:
            dialog = ExecConfirmDialog(presentation, digest_hint=pending.digest, parent=parent)
        except Exception:  # noqa: BLE001 - 建窗在 queued 槽里：抛出去会被 Qt 吞掉，只留得下这条日志
            logging.getLogger(__name__).exception("执行确认框建不出来（本次按不可展示处理）")
            return
        pending.dialog = dialog
        pending.nonce = dialog.nonce
        dialog.bind(lambda request_id, decision, nonce: self._on_dialog_decision(request_id, decision, nonce))
        dialog.finished.connect(lambda _code, rid=pending.request_id, n=dialog.nonce: self._on_dialog_closed(rid, n))
        self._dialogs = getattr(self, "_dialogs", {})
        self._dialogs[pending.request_id] = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.start_countdown(pending.window, clock=self._clock)
        pending.shown.set()

    def _on_dialog_decision(self, request_id: str, decision: str, nonce: str) -> None:
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.nonce != nonce:
                # 过期 nonce / 已结束的请求：迟到点击一律丢弃（T8 / T9b）。
                return
            if decision == DECISION_ALLOW and not pending.shown.is_set():
                return
            pending.decision = str(decision)
            pending.decided.set()

    def _on_dialog_closed(self, request_id: str, nonce: str) -> None:
        """对话框被关掉（含父窗销毁、程序 close）：没有明确决定的一律按取消处理。"""
        dialogs = getattr(self, "_dialogs", {})
        dialogs.pop(request_id, None)
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.nonce != nonce:
                return
            if not pending.decided.is_set():
                pending.decision = DECISION_CANCELLED
                pending.decided.set()

    def _close_dialog(self, request_id: str) -> None:
        dialogs = getattr(self, "_dialogs", {})
        dialog = dialogs.pop(request_id, None)
        if dialog is not None:
            dialog.close()

    # ---- 内部 ------------------------------------------------------------

    def _forget(self, request_id: str) -> None:
        with self._lock:
            self._pending.pop(request_id, None)

    def _request_close(self, request_id: str) -> None:
        bridge = self._bridge
        if bridge is not None:
            bridge.close_requested.emit(_CloseRequest(request_id))


def _decision_for_close(reason: str) -> str:
    if reason in (DECISION_SUPERSEDED, DECISION_CANCELLED, DECISION_EXPIRED, DECISION_NO_SURFACE):
        return reason
    if reason == DECISION_DENY:
        return DECISION_DENY
    return DECISION_CANCELLED
