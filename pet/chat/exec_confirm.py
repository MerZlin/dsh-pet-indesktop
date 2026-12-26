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
- **主阅读面是**一条**完整命令**（2026-10-31 UI 复审 P1）：`argv` 按当前平台的引号规则
  拼成一条可读命令行（Windows 用 `subprocess.list2cmdline`，其他平台 `shlex.join`），
  再长也只换行、**绝不省略**；参数边界折进默认收起的「逐项查看 ›」，需要核对的人才打开
  ——每个参数单独一行（`[i] value`）、只读、可滚动，内容再长也只是滚动条变长，不挤压
  按钮（按钮在滚动区之外的固定页脚）。
- **卡上没有内部档位名**：风险档只由标题旁的标签说（「高风险 / 中风险」），`risk_lines`
  由 `pet.agent_exec.confirm.risk_lines_for` 生成且不含 `L2`/`L3` 这类标识。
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

import itertools
import logging
import secrets
import shlex
import subprocess
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Callable, Iterable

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
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from .. import platform_facts, qt_delivery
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
    tier_word,
)
# 防伪造的可见面零件住在 `pet/confirm_ui.py`（不依赖 pet.chat）：定时任务确认卡与
# 本模块共用同一份实现。这里 import 回来只为**保兼容**（旧名仍是本模块的 API）。
from ..confirm_ui import BIDI_CONTROLS, _GuardedButton, sanitize_display, widget_parent

__all__ = [
    "BIDI_CONTROLS",
    "ExecConfirmDialog",
    "QtConfirmBroker",
    "command_line_for",
    "sanitize_display",
    "title_for",
    "widget_parent",
]

log = logging.getLogger(__name__)

#: 确认框的**外观**样式（复审 P0-6）。色值与助手面板的蓝白工作台同一套，但这里是
#: 自包含的一份：`pet.chat` 不许反向依赖 `pet.assistant`（依赖方向见 AGENTS.md），
#: 所以只能"抄色值 + 注明来源"，不许 import。
#: 行为/默认值/超时/返回值一概不在这份样式能碰的范围内——它只设置控件外观。
_EXEC_CONFIRM_QSS = """
/* 圆角/描边与助手面板同一套：卡片 12、对话框 14、描边只用 #DFE3EA 一族。
 * 色值与 `pet/assistant/theme.py` 同源，但 `pet.chat` 不反向 import 助手模块。 */
QDialog#execConfirmDialog { background: #F5F6FA; }
QFrame#execConfirmCard {
    background: #FFFFFF;
    border: 1px solid #DFE3EA;
    border-radius: 12px;
}
QLabel#execConfirmTitle { color: #2E3458; font-size: 15px; font-weight: 600; }
/* 签是**文字**：图形色只够画图形，字用深一档的语义文字色。
 * 半径 11 = 22px 签的半高（与助手面板的免确认徽标同一把尺），不是字段档的 8——
 * 8 会把它读成一个小输入框，而它回答的是"这是哪一档风险"。 */
QLabel#execConfirmRiskChip {
    color: #8A5D1E; background: #FCF2DF; border: 1px solid #F0DFBE;
    border-radius: 11px; padding: 1px 9px; font-size: 12px; font-weight: 500;
}
QLabel#execConfirmRiskChip[severity="high"] {
    color: #A93C35; background: #FCEDEB; border: 1px solid #EFC7C3;
}
QLabel#execConfirmSource { color: #667085; font-size: 12.5px; }
QLabel#execConfirmRisk { color: #2E3458; font-size: 13px; }
QLabel#execConfirmMeta { color: #667085; font-size: 12.5px; }
QLabel#execConfirmCountdown { color: #9A6A28; font-size: 12px; }
/* 主阅读面：**一条**完整命令（2026-10-31 P1）。浅底 + 细描边让它读成"这条要跑的东西"，
 * 12.5px 与助手面板的代码块同档；长命令靠换行保持完整，不做省略号。 */
QLabel#execConfirmCommand {
    background: #F4F6F9;
    border: 1px solid #DFE3EA;
    border-radius: 8px;
    padding: 10px 12px;
    color: #2E3458;
    font-size: 12.5px;
}
/* 「逐项查看 ›」：与助手面板的「技术详情 ›」同一族（自动宽度、无底色、次要色）。
 * 焦点用**下划线**而不只是变色——只有颜色变化的焦点在浅底上几乎看不出来。 */
QPushButton#execConfirmArgvToggle {
    background: transparent; border: none; padding: 2px 0;
    color: #667085; font-size: 12.5px; text-align: left;
}
QPushButton#execConfirmArgvToggle:hover { color: #3A4C83; }
QPushButton#execConfirmArgvToggle:focus {
    color: #3A4C83; border-bottom: 1px solid #495F99;
}
QPlainTextEdit#execConfirmArgv {
    background: #F4F6F9;
    border: 1px solid #DFE3EA;
    border-radius: 8px;
    padding: 10px 12px;
    color: #2E3458;
    font-size: 12.5px;
}
QFrame#execConfirmFooter { background: transparent; border: none; }
/* 次要动作走 BORDER_STRONG（#C9D0DC）：BORDER 是卡片/字段的外轮廓，白底白面的按钮压
 * 在上面要深一档才看得出"这是可点的"，与助手面板的次要按钮同档。 */
QPushButton#execConfirmDeny {
    background: #FFFFFF; border: 1px solid #C9D0DC; border-radius: 8px;
    padding: 7px 16px; font-size: 13px; color: #2E3458;
}
QPushButton#execConfirmDeny:hover { border-color: #495F99; color: #3A4C83; }
QPushButton#execConfirmDeny:focus { border: 2px solid #495F99; }
QPushButton#execConfirmAllow {
    background: #495F99; border: none; border-radius: 8px;
    padding: 8px 18px; font-size: 13px; font-weight: 500; color: #FFFFFF;
}
QPushButton#execConfirmAllow:hover { background: #3A4C83; }
"""

#: 展示期最多等多久「窗口真的建出来」（GUI 线程忙时别把 60s 预算算进去）。
_SHOW_TIMEOUT_S = 5.0
#: 对话框内容区的最大高度：再长的 argv 只让滚动条变长，按钮永远在页脚（§1.7 末条）。
_CONTENT_MAX_HEIGHT = 320
#: 逐项明细最多显示几行（复审 P0-6：高度自适应，最多 6 行；再多就块内滚动）
_ARGV_MAX_ROWS = 6
#: 命令块正文在**最窄允许宽度**下的可用宽度：520（卡片下限）− 12×2（外层留白）−
#: 18×2（卡片内边距）− 24（QSS 左右内边距）− 2（1px 边×2）− 4（DPI 取整余量）。
_COMMAND_TEXT_WIDTH = 430
#: 命令块的上下盒模型：QSS 的 `padding: 10px 12px`（上下各 10）+ 1px 边各 1。改 QSS 同步。
_COMMAND_BOX_PAD_V = 22
#: bridge 在 GUI 侧登记表里的记号（协调器只认它，不认 QObject）。
_BRIDGE_TOKENS = itertools.count(1)


def command_line_for(argv: Iterable[object]) -> str:
    """把 argv 拼成**一条**可读的命令行（只用于显示，不参与执行，也不进授权摘要）。

    Windows 走 `subprocess.list2cmdline`：那是 MS C 运行库的引号规则，与真正被执行的那条
    串同一套；其他平台走 `shlex.join`（POSIX 的引号规则）。每个参数先按纯文本消毒再拼，
    显示面上不该出现控制字符。

    P1（2026-10-31 UI 复审）：主阅读面从前是逐项 `[1] … [2] …` 的编号列表——一条 5 个参数
    的命令被拆成 5 行、再被 6 行上限切掉一半，小白读到的是一串编号而不是"要跑什么"。
    """
    tokens = [sanitize_display(token) for token in argv]
    if platform_facts.is_windows():
        return subprocess.list2cmdline(tokens)
    return shlex.join(tokens)


def title_for(tier: int) -> str:
    """标题由程序生成（**不含内部档位名**：`L2`/`L3` 是档位标识，不是给人读的）。"""
    return "确认执行（高风险）" if int(tier) >= 3 else "确认执行"


@dataclass
class _Pending:
    """一次展示的簿记（协调器线程与 GUI 线程之间唯一共享的可变结构）。

    **纯 Python**：一个 QWidget/QDialog 都不许挂。`ask()` 在协调器线程上等这个对象，
    这个对象就活在那根线程的帧里；卡另存在 `QtConfirmBroker._dialogs`（GUI 线程侧按
    `request_id` 找回）。卡一旦进了这里，用户关掉它之后 `finished -> deleteLater` 删的
    是 C++ 对象、Python 壳仍挂在协调器帧上：`ask()` 返回时最后一次释放就落在协调器线程，
    QDialog 于是在非 GUI 线程里析构（`pet/qt_delivery.py` 记的那族 `0xC0000005` /
    `0xC0000374`）。
    """

    request_id: str
    digest: str
    window: ConfirmDeadline
    shown: threading.Event
    decided: threading.Event
    decision: str = ""
    closed_reason: str = "cancelled"
    nonce: str = ""


@dataclass
class _CloseRequest:
    request_id: str


class _Bridge(QObject):
    """GUI 线程上的入口：把「建窗 / 关窗」变成 queued signal 投递到自己这一侧。

    **C++ 生命由 GUI 侧的父宿主决定，协调器帧不参与**：本对象挂在
    `QApplication` 下（GUI 线程对象），而协调器手里只有 `borrowed_channel` 的记号句柄
    （它只持有纯 Python 的 `SurfaceRegistry` 与 token，见 `pet/qt_delivery.py`）。
    broker 走弱引用：它没了就把本对象交回 GUI 线程 `deleteLater()`——`deleteLater`
    可以在任意线程调用（Qt 把 DeferredDelete 排到对象自己那根线程），所以"最后一枚
    Python 引用在协调器线程放手"不再等于"`~QObject` 落在协调器线程"。
    """

    show_requested = Signal(object)
    close_requested = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: 只按弱引用持有 broker：强持有会让"broker 先死"永远不成立，销毁点也跟着丢。
        self.broker: "weakref.ReferenceType[QtConfirmBroker] | None" = None
        self.show_requested.connect(self._on_show, Qt.ConnectionType.QueuedConnection)
        self.close_requested.connect(self._on_close, Qt.ConnectionType.QueuedConnection)

    def _owner(self) -> "QtConfirmBroker | None":
        return self.broker() if self.broker is not None else None

    # 两个槽都只在 GUI 线程执行。
    def _on_show(self, pending: _Pending) -> None:
        broker = self._owner()
        if broker is not None:
            broker._present(pending)

    def _on_close(self, request: _CloseRequest) -> None:
        broker = self._owner()
        if broker is not None:
            broker._close_dialog(request.request_id)


def _delete_bridge(bridge: _Bridge) -> None:
    """broker 没了：把 bridge 交回它自己的线程销毁（`deleteLater` 线程安全）。

    bridge 的 C++ 父宿主是 `QApplication`，所以就算这一步在哪根线程上被调到，
    `~QObject` 仍只在 GUI 线程发生。应用已经收尾时 C++ 可能早被父对象带走——那种情况下
    没有第二次删除可做，静默跳过不是吞错。
    """
    try:
        bridge.deleteLater()
    except RuntimeError:
        return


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
        # A7：关窗/结账那一下就停表。1s 倒计时此前只在自己数到 0 时停，所以一次"立刻
        # 拒绝"之后，那个已经隐藏的窗口还会每秒改一次倒计时文案，直到 60s 预算走完。
        self.finished.connect(self._stop_countdown)
        # A7：**对话框自己负责释放自己**，不靠调用方记得删。产品里 `QtConfirmBroker`
        # 不带 `parent_provider`，每张卡都是一个无父顶层窗；而 `start_countdown` 把
        # `timeout -> lambda: self._tick(...)` 连到了自己的子 timer 上，形成一条
        # "对话框 → timer(子) → 连接 → 对话框"的环——这条环由 C++ 侧持有，Python 的 gc
        # 拆不掉，所以丢掉 Python 引用也不会回收。实测（`a7-probe2.py`，windows 平台）：
        # 对照组裸 `QDialog` 关掉后 0 残留，本模块连开 6 次留 6 个窗、6 个引用全活着。
        # `deleteLater()` 让 Qt 连同子 timer 一起销毁，环随之断开（同一探针：残留 timer
        # 7 → 0）。放在 `finished` 上而不是放在 broker 里，是为了让"谁建的"都收得干净。
        self.finished.connect(self.deleteLater)

        self.setStyleSheet(_EXEC_CONFIRM_QSS)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(0)
        card = QFrame(self)
        card.setObjectName("execConfirmCard")
        # A7：卡片本体上没有 `QGraphicsDropShadowEffect`。A1 已经因为同一个理由把它从抽屉
        # 整树上删掉——挂在会重绘的子树祖先上，任何子控件重绘都要把整棵子树重渲染进离屏
        # 缓冲再模糊。成对消融实测（`.scratch/assistant-45-completion/a7-paired-ab.py`，
        # 同进程同机，windows 平台）：命令块 `repaint()` 一次中位 3.738 → 0.370 ms
        # （10.1×，p90 6.224 → 1.437），整窗 grab 3.932 → 1.272 ms（3.1×）。
        # 视觉上它让白卡浮在一层淡蓝留白上，去掉之后靠 1px 细线 + 12px 留白同样分得清
        # "这是一张卡"，所以收掉的是效果，不是层级。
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
        chip_text = tier_word(tier_value)
        chip = QLabel(chip_text, card)
        chip.setTextFormat(Qt.TextFormat.PlainText)
        chip.setObjectName("execConfirmRiskChip")
        if tier_value >= 3:
            chip.setProperty("severity", "high")
        title_row.addWidget(chip, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        layout.addLayout(title_row)

        # 复审 P1-2：不再单列「配方：xxx」——`pytest_repo` 这类内部标识对用户没有意义，
        # 下面的命令块已经把"要跑什么"说清楚了（recipe_id 仍随请求摘要进授权链，不显示）。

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

        # ---- 主阅读面：**一条**完整命令（P1，2026-10-31 UI 复审）---------------
        # 旧的主阅读面是逐项 `[1] … [2] …` 的编号列表：一条 6 个参数的命令被拆成 6 行、
        # 再被行数上限切掉一半，小白读到的是一串编号而不是"要跑什么"。现在这里只有**一条**
        # 命令（Windows 按 MS C 运行库的引号规则拼），再长也只换行、绝不省略号；参数边界
        # 折进下面那个「逐项查看 ›」，要核对引号的人才打开。
        self.command_view = QLabel(command_line_for(presentation.argv_display), card)
        self.command_view.setObjectName("execConfirmCommand")
        self.command_view.setTextFormat(Qt.TextFormat.PlainText)
        self.command_view.setWordWrap(True)
        self.command_view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.command_view)
        # 命令块的高度在这里**按最窄允许宽度自己量好并固定**：QVBoxLayout 的 totalSizeHint
        # 不按换行结算，顶层只拿到单行高度，长命令会被压回一两行裁掉。不用
        # `QLabel.heightForWidth`：本机上它对同一串忽多忽少（39 字符的单行命令在 460px 宽
        # 下被报成 82px，同一标签在 1000px 宽下反而报 12px），用它定高一定错。
        # 取最窄宽度（520 的下限 − 外层 12×2 − 卡片 18×2 − QSS 左右内边距 12×2 − 边 1×2）
        # 是为了「任何允许的宽度下都不裁」；代价至多是宽卡里多一行留白（卡片实测 533 宽，
        # 与下限只差 13px，够不到一次换行边界）。
        self.command_view.ensurePolished()  # 先套上 QSS 的内边距/字号再量，否则量的是默认字体
        command_metrics = self.command_view.fontMetrics()
        command_box = command_metrics.boundingRect(
            0, 0, _COMMAND_TEXT_WIDTH, 10_000,
            Qt.TextFlag.TextWordWrap, self.command_view.text(),
        )
        self.command_view.setFixedHeight(
            max(command_metrics.lineSpacing(), command_box.height()) + _COMMAND_BOX_PAD_V)
        self.command_view.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        # ---- 逐项明细（数据区：只读、纯文本、逐项一行、可滚动、默认收起）------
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
        # 两处必须先算清，否则最后一行只露一半（评审截图里被切掉的就是这一条）：
        # ① **先套上 QSS 再量行高**——未 polish 时文档用默认字体（块高 15），真机渲染用
        #    QSS 的 12.5px（17）；② **横向滚动条那一条也算进高度**（NoWrap 下长参数要能
        #    左右看；它按需显示，但内容宽度事前算不出来，所以统一预留）。旧注释里的
        #    "差 1px"其实就是这两笔。
        self.argv_view.ensurePolished()
        document = self.argv_view.document()
        document.setDocumentMargin(0)
        block = document.documentLayout().blockBoundingRect(document.firstBlock())
        line_height = max(12, int(round(block.height())) + 1)
        rows = max(1, min(_ARGV_MAX_ROWS, len(presentation.argv_display) or 1))
        h_scroll = self.argv_view.horizontalScrollBar().sizeHint().height()
        # 内容 = rows 行 + 上下内边距各 10（与 QSS 的 padding 一致）+ 2px 边 + 横条
        self.argv_view.setFixedHeight(
            min(_CONTENT_MAX_HEIGHT, rows * line_height + 22 + h_scroll))
        self.argv_view.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # 与助手面板的「技术详情 ›」同一族：自动宽度、无底色、次要色、可键盘聚焦。
        self.argv_toggle = QPushButton("逐项查看 ›", card)
        self.argv_toggle.setObjectName("execConfirmArgvToggle")
        self.argv_toggle.setFlat(True)
        self.argv_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.argv_toggle.setAutoDefault(False)
        self.argv_toggle.setDefault(False)
        self.argv_toggle.setAccessibleName("展开逐项参数")
        self.argv_toggle.clicked.connect(self._toggle_argv_detail)
        # 一个参数时没有"项"可看：入口不出现（不做空按钮，也不摆一格无用留白）
        self.argv_toggle.setVisible(len(presentation.argv_display) > 1)
        layout.addWidget(self.argv_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.argv_view)
        self.argv_view.setVisible(False)

        # 风险说明：档位已由标题旁的标签说清，这里只说**这次执行会发生什么**
        # （P1：`risk_lines` 里不再复述档位名，也不再单独列一行「风险档：…」）。
        risk_text = "\n".join(sanitize_display(line) for line in presentation.risk_lines)
        risk = QLabel(risk_text, card)
        risk.setTextFormat(Qt.TextFormat.PlainText)
        risk.setWordWrap(True)
        risk.setObjectName("execConfirmRisk")
        if int(presentation.effective_tier) >= 3:
            risk.setProperty("severity", "high")
        layout.addWidget(risk)

        # 底部 meta（§3）：**三段事实合成一行**——在哪跑 / 这次最多多久 / 等你多久。
        # 旧版是两行（工作目录一行、预算一行），第二行还带「最坏约 5 分钟」这种推算式。
        # 现在只留能直接读的事实，用间隔点连成一句；12.5px 下实测 468px，520 的最小宽
        # （内容区 482）正好放得下，不再折行。
        cwd_label = QLabel(
            "工作目录："
            + ("替身空目录" if presentation.cwd_role == "sandbox_cwd" else "工作区根目录")
            + f" · 本次最多 {int(presentation.timeout_s)} 秒 · 每次确认最多等 60 秒",
            card,
        )
        cwd_label.setTextFormat(Qt.TextFormat.PlainText)
        cwd_label.setWordWrap(True)
        cwd_label.setObjectName("execConfirmMeta")
        layout.addWidget(cwd_label)

        self.countdown = QLabel("", card)
        self.countdown.setTextFormat(Qt.TextFormat.PlainText)
        self.countdown.setObjectName("execConfirmCountdown")
        # P2-b（2026-10-31 第三轮复审）：**没话要说的时候不占位**。空 QLabel 照样有一个
        # 字高的 sizeHint，加上上下两个 10px 间距，页脚上方就多出一行纯空气（探针实测
        # 12px 字号下 14 + 10×2 = 34px；复审判读约 60px，是按最后一个字到按钮量的）。
        # 第一次 `_tick` 给出文案时它才出现——产品里倒计时从展示那一刻就开始，所以用户
        # 看到的仍是同一行，只是"还没开始数"的那一瞬不再撑开布局。
        self.countdown.setVisible(False)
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
        # §1.7「Enter/Space 不绑定允许」说的是**默认方向**：回车在这里落到「拒绝」，
        # 不是"键盘够不到允许"。2026-11-23 起允许键是 `StrongFocus`：Tab 能走到它，
        # 在它上面按 Enter/空格算一次真实授权（`_GuardedButton` 仍拒绝程序化 `click()`）。
        self.allow_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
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

    def _stop_countdown(self) -> None:
        """`finished` 上的停表点（accept / Esc / close 都走这里）。"""
        timer = getattr(self, "_countdown_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()

    def _tick(self, timer: QTimer, clock: Callable[[], float]) -> None:
        if self._deadline_mono is None:
            return
        remaining = int(round(self._deadline_mono - clock()))
        if remaining <= 0:
            text = "已超时，本次不会执行。"
        else:
            text = f"还剩 {remaining} 秒未操作将自动拒绝"
        self.countdown.setText(text)
        # P2-b：有话说才出现（构造时是收起的，见 `__init__` 里那条注释）。
        if self.countdown.isHidden():
            self.countdown.setVisible(True)
        if remaining <= 0:
            timer.stop()

    # ---- 逐项明细的展开/收起 ---------------------------------------------

    def _toggle_argv_detail(self) -> None:
        """「逐项查看 ›」：只改这一块的可见性，不碰任何判定/决定逻辑。

        折叠是**默认**态：主阅读面只有那一条命令。展开后逐项一行，供核对引号与参数边界；
        它连的还是同一份只读快照，展开/收起不产生任何授权含义。
        """
        expanded = not self.argv_view.isVisible()
        self.argv_view.setVisible(expanded)
        self.argv_toggle.setText("收起逐项 ‹" if expanded else "逐项查看 ›")
        self.argv_toggle.setAccessibleName("收起逐项参数" if expanded else "展开逐项参数")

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
        # 走到这里的回车/空格 = 焦点**不在**任何一颗按钮上（Qt 先把按键交给焦点控件）；
        # 这一档一律吞掉，连默认按钮语义一起，绝不构成允许。
        #
        # 焦点在「允许」上时按键根本不到这里：它由 `_GuardedButton` 在按钮端按**同一条**
        # 真实授权判据处理（`had_real_press` + `_real_activation`），回车与空格都算一次
        # 真实按键（2026-11-23 复审 #6：空格是松开才发 clicked，标记要活到 release）。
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
        #: bridge 的 GUI 侧强引用与投递 token（协调器只拿 token，不拿 QObject）。
        self._bridges = qt_delivery.SurfaceRegistry("exec-confirm-bridge")
        #: broker 没了就把 bridge 交回 GUI 线程销毁（父宿主已经在 GUI 侧兜底）。
        self._bridge_finalizer = None
        self._post_show = None
        self._post_close = None
        #: 这一次展示出来的卡（GUI 线程侧唯一的持有者）。键是 `request_id`：一次请求只
        #: 可能有一张卡，迟到/重复的展示请求不会认错人。
        self._dialogs = qt_delivery.SurfaceRegistry("exec-confirm")
        self.presented: list[ConfirmPresentation] = []
        # **必须在这里（GUI 线程）建 bridge**：`ask()` 是从协调器线程调进来的，在那儿
        # 懒建 QObject 会让它的线程亲和性落在协调器线程上，queued signal 于是永远等不到
        # 事件循环（窗口建不出来，60s 一次都弹不了）。
        self._ensure_bridge()

    # ---- 观测 ------------------------------------------------------------

    def dialog_for(self, request_id: str):
        """当前展示中的对话框（测试与诊断用；产品代码不依赖它）。"""
        return self._dialogs.get(request_id)

    # ---- 生命周期 --------------------------------------------------------

    def _ensure_bridge(self) -> _Bridge | None:
        """bridge 只在 **GUI 线程**上建：它的 queued 槽要由 GUI 事件循环来跑。

        在别的线程里建 `QObject`，它的线程亲和性就落在那个线程上，`show_requested` 的
        queued 槽永远等不到事件循环（窗口建不出来、`ask()` 只能等 `_SHOW_TIMEOUT_S` 后
        按 `no_surface` 拒绝——那是「没有可用界面」，比「悄悄吞掉确认请求」诚实）。

        **父宿主与投递口（2026-12-13，审计 P1-3）**：bridge 挂在 `QApplication` 下，
        broker 只被弱引用；协调器拿到的是 `borrowed_channel` 的记号句柄。于是
        「`ask()` 的帧里握着 broker 与投递口」不再等于「bridge 的 C++ 生命由那根线程
        决定」——broker 一没（无论在哪根线程），`weakref.finalize` 就把 bridge 交回
        GUI 线程 `deleteLater()`；最坏情况也只是陪父宿主到应用收尾，仍在 GUI 线程。
        """
        app = QApplication.instance()
        if app is None:
            return None
        if self._bridge is None:
            if app.thread() is not QThread.currentThread():
                return None
            bridge = _Bridge(app)
            bridge.broker = weakref.ref(self)
            token = next(_BRIDGE_TOKENS)
            self._bridges.track(token, bridge)
            self._bridge_finalizer = weakref.finalize(self, _delete_bridge, bridge)
            self._bridge = bridge
            # 投递口在这里（GUI 线程）建好：协调器拿到的闭包只认 token + 纯 Python 登记表。
            self._post_show = qt_delivery.borrowed_channel(
                self._bridges, token, "show_requested")
            self._post_close = qt_delivery.borrowed_channel(
                self._bridges, token, "close_requested")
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
        # 投递不出去 = 确认面（bridge）已经销毁：这一次没有界面可按，不是异常。
        if self._post_show is None or not self._post_show(pending):
            self._forget(request_id)
            log.info("执行确认卡没有投递口（确认面已销毁）：本次按不可展示收场")
            return ConfirmDecision(request_id, DECISION_NO_SURFACE)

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
        dialog.bind(lambda request_id, decision, nonce: self._on_dialog_decision(request_id, decision, nonce))
        dialog.finished.connect(lambda _code, rid=pending.request_id, n=dialog.nonce: self._on_dialog_closed(rid, n))
        # nonce 先落地再登记：登记之后随时可能有队列里的关门请求，它要能对上这一张卡。
        pending.nonce = dialog.nonce
        # 卡只在 GUI 线程手里（`_dialogs`）；协调器帧里一个引用都不留，只有 nonce（纯数据）。
        self._dialogs.track(pending.request_id, dialog)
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
        """对话框被关掉（含父窗销毁、程序 close）：没有明确决定的一律按取消处理。

        登记不在这一拍摘：`finished` 之后还有一次 `deleteLater`，摘早了就可能在 C++
        还活着的时候把最后一份 Python 引用交回给调用方；`_dialogs` 用 `destroyed` 自己
        摘（见 `pet/qt_delivery.SurfaceRegistry`）。
        """
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.nonce != nonce:
                return
            if not pending.decided.is_set():
                pending.decision = DECISION_CANCELLED
                pending.decided.set()

    def _close_dialog(self, request_id: str) -> None:
        """按 request_id 找回这一次的卡并关掉。找不回来 → 丢弃并留一句，不静默。"""
        dialog = self._dialogs.take(request_id)
        if dialog is None:
            log.info("执行确认卡已经不在了，关闭请求丢弃（request=%s）", request_id)
            return
        if not isValid(dialog):
            log.info("执行确认卡已经销毁，关闭请求丢弃（request=%s）", request_id)
            return
        dialog.close()

    # ---- 内部 ------------------------------------------------------------

    def _forget(self, request_id: str) -> None:
        with self._lock:
            self._pending.pop(request_id, None)

    def _request_close(self, request_id: str) -> None:
        post_close = self._post_close
        if post_close is not None:
            post_close(_CloseRequest(request_id))


def _decision_for_close(reason: str) -> str:
    if reason in (DECISION_SUPERSEDED, DECISION_CANCELLED, DECISION_EXPIRED, DECISION_NO_SURFACE):
        return reason
    if reason == DECISION_DENY:
        return DECISION_DENY
    return DECISION_CANCELLED
