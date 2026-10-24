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
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QObject, QThread, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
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

__all__ = [
    "BIDI_CONTROLS",
    "ExecConfirmDialog",
    "QtConfirmBroker",
    "sanitize_display",
    "title_for",
    "widget_parent",
]

#: 双向控制符（含九种显式嵌入/覆盖与三个孤立标记）：显示前一律剥掉。
BIDI_CONTROLS = frozenset(
    [chr(code) for code in range(0x202A, 0x202F)]
    + [chr(code) for code in range(0x2066, 0x206A)]
    + ["\u200e", "\u200f"]
)

#: 展示期最多等多久「窗口真的建出来」（GUI 线程忙时别把 60s 预算算进去）。
_SHOW_TIMEOUT_S = 5.0
#: 对话框内容区的最大高度：再长的 argv 只让滚动条变长，按钮永远在页脚（§1.7 末条）。
_CONTENT_MAX_HEIGHT = 320


def sanitize_display(text: object) -> str:
    """把任意文本变成可安全显示的纯文本：去控制字符、去双向控制符、统一换行。"""
    body = "" if text is None else str(text)
    out: list[str] = []
    for char in body:
        if char in BIDI_CONTROLS:
            continue
        code = ord(char)
        if code == 0x09:
            out.append("    ")
        elif char in ("\r", "\n"):
            out.append("\n")
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(char)
    return "".join(out)


def title_for(tier: int) -> str:
    """标题由程序生成（L3 的红色警示体现在标题与首行风险文案上）。"""
    return "确认执行（高风险：L3）" if int(tier) >= 3 else "确认执行（L2：效果可枚举）"


def widget_parent(parent: object) -> QWidget | None:
    """把候选父窗归一成 `QWidget`（两个确认框的 `_present` 共用这一处判定）。

    `QDialog(parent=...)` 只接受 `QWidget`。overlay 拓扑下 `app.win` 是 `OverlayShell`
    （QObject，不是 QWidget）：原样当 parent 会在对话框**构造期**抛 `TypeError`，而建窗发生
    在 queued 槽里——异常被 Qt 吞掉，调用线程只能等到 `_SHOW_TIMEOUT_S` 后按 `no_surface`
    收场（用户感受到的是"让它建个定时任务"永远失败）。非 QWidget 一律按"无父窗"处理：
    对话框照常独立弹出，只是不跟随某个窗口。
    """
    return parent if isinstance(parent, QWidget) else None


class _GuardedButton(QPushButton):
    """只接受**真实鼠标按下-释放**的按钮。

    Qt 的 `QAbstractButton.click()` 会合成 `pressed → released → clicked`，所以「有没有
    `pressed` 信号」区分不出程序化激活；能区分的是「有没有真的收到过鼠标按下事件」。
    这个子类只在 `mousePressEvent` 里置位，`clicked` 发出之后立刻清掉——`click()` /
    `animateClick()` / `QMetaObject.invokeMethod(..., "click")` 都不经过这条路径。

    诚实边界：同进程代码投递**真实鼠标事件**（`QTest.mouseClick`）仍然能通过——那等价于
    已经能执行任意代码（§0.4），本层拦的是「用按钮 API 假装用户点了」。
    """

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(text, parent)
        self._real_press = False

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() == Qt.MouseButton.LeftButton:
            self._real_press = True
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        try:
            super().mouseReleaseEvent(event)  # 内部同步发 clicked：此刻标记仍然有效
        finally:
            self._real_press = False

    @property
    def had_real_press(self) -> bool:
        return self._real_press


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

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 12)
        layout.setSpacing(10)

        # ---- 程序生成的部分（模型永远够不到这些文案） ----------------------
        headline = QLabel(
            f"它想执行一条配方：{sanitize_display(presentation.recipe_id)}",
            self,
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
                self,
            )
            source.setTextFormat(Qt.TextFormat.PlainText)
            source.setWordWrap(True)
            source.setObjectName("execConfirmSource")
            layout.addWidget(source)

        risk_text = "\n".join(sanitize_display(line) for line in presentation.risk_lines)
        risk = QLabel(risk_text, self)
        risk.setTextFormat(Qt.TextFormat.PlainText)
        risk.setWordWrap(True)
        risk.setObjectName("execConfirmRisk")
        if int(presentation.effective_tier) >= 3:
            risk.setProperty("severity", "high")
        layout.addWidget(risk)

        if presentation.tier_lines:
            tier_label = QLabel(
                "\n".join(sanitize_display(line) for line in presentation.tier_lines), self
            )
            tier_label.setTextFormat(Qt.TextFormat.PlainText)
            tier_label.setWordWrap(True)
            tier_label.setObjectName("execConfirmTier")
            layout.addWidget(tier_label)

        # ---- 数据区（只读、纯文本、逐项一行、可滚动） ----------------------
        data_title = QLabel("将执行的命令（每行一个参数，参数边界原样保留）：", self)
        data_title.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(data_title)
        self.argv_view = QPlainTextEdit(self)
        self.argv_view.setObjectName("execConfirmArgv")
        self.argv_view.setReadOnly(True)
        self.argv_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.argv_view.setPlainText(
            "\n".join(
                f"[{index + 1}] {sanitize_display(token)}"
                for index, token in enumerate(presentation.argv_display)
            )
        )
        self.argv_view.setMaximumHeight(_CONTENT_MAX_HEIGHT)
        layout.addWidget(self.argv_view)

        cwd_label = QLabel(
            "工作目录：" + ("替身空目录" if presentation.cwd_role == "sandbox_cwd" else "工作区根目录")
            + f"\n执行预算上限：本次最多 {int(presentation.timeout_s)} 秒；每回合执行预算 120 秒，"
            "每次确认最多等 60 秒（最坏约 5 分钟）。",
            self,
        )
        cwd_label.setTextFormat(Qt.TextFormat.PlainText)
        cwd_label.setWordWrap(True)
        cwd_label.setObjectName("execConfirmMeta")
        layout.addWidget(cwd_label)

        self.countdown = QLabel("", self)
        self.countdown.setTextFormat(Qt.TextFormat.PlainText)
        self.countdown.setObjectName("execConfirmCountdown")
        layout.addWidget(self.countdown)

        # ---- 页脚：按钮在滚动区之外，内容再长也挤不走它 ---------------------
        footer = QFrame(self)
        footer.setObjectName("execConfirmFooter")
        buttons = QHBoxLayout(footer)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(10)
        buttons.addStretch(1)
        self.deny_button = QPushButton("拒绝（默认）", footer)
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
