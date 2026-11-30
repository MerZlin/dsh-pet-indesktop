# -*- coding: utf-8 -*-
"""输入区那枚**模式位**（常显的 28px chip + 本地弹层）。

依据 `docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §3.1/§3.2，本模块只做三件事：

1. 把「运行模式」做成输入区**行内**一枚常显 chip：`图标感的名字 + ▾`，点开是本地弹层，
   `Alt+M` 也能开。不是设置页深处的枚举——五家上游里三家把选择器放在输入框旁边，一家
   把当前档永远印在状态行；没有一家把它藏进设置页（该文档 §2.6 的四条共识）。
2. 模式位 = **两个既有旋钮的组合**（照 dsh 的 preset bundle）：执行档 × 审批档。旋钮各自
   仍是独立事实、各有各的消费者；chip 只是"给用户的那一张脸"。组合对不上任何一档就显示
   「自定义」，**只显示、不可选**——不替用户四舍五入成最近的档。
3. 宽档只确认一次，正文是后果清单，不是"确定吗"——而这一次确认**也在这块本地弹层里**
   （2026-11-18，用户口径「不要额外弹出什么弹窗处理东西」）：三行收起，原地换成后果清单 +
   「确认改成…」/「取消」，不新开窗、不阻塞事件循环；`Esc` 关掉的只是这块弹层，页还在。

为什么单独成模块：`panel.py` 有行数预算守卫（`ASSISTANT_PANEL_PY_LINE_BUDGET`），而这里
既有控件又有状态推导与持久化。面板只通过 `ModeChipMixin` 拿到同一份实现（与
`TurnQueueMixin` / `ProblemNoticeMixin` 同一条做法），骨架里只留四行钩子。

**没有新设置项，但写的是两处既有事实**（W14-CONFIG-WIRE）：模式位的两半现在写进
`harness.execution` 文档（`execTierByWorkspace[workspaceRoot]` + `execTier` + `approvalMode`，
唯一写者是 Rust 的配置服务），同时照写产品**已有的**两个键
（`assistant_harness_exec_tier` / `assistant_harness_approval`）——后者是 `pet-harness serve`
的**启动**事实，一个进程跨回合活着，文档只对下一次构造策略生效。两处由同一个函数写
（`harness_config.mirror_launch_keys`），所以不存在"文档说一套、子进程跑另一套"。

拿不到提交回执时，只允许收窄已提交的启动档，并记录未能按工作区记住的原因
（`mode_write_note()`）。若服务明确返回提交冲突，则不改启动事实。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from . import theme
from . import harness_session as session_mod

log = logging.getLogger(__name__)

#: chip 的高度（照 dsh 的 `PermissionSelect`：28px，与发送键/停止键同排）。
CHIP_HEIGHT = 28
#: chip 的最大宽度（同上；超了省略，完整值在 tooltip 里）。
CHIP_MAX_WIDTH = 220

#: 组合对不上任何一档时的显示态。**不可选**，也不持久化。
MODE_CUSTOM = "custom"
#: 「自定义」在 chip 上的字。
MODE_CUSTOM_LABEL = "自定义"

#: 三个模式位 = （执行档，审批档）。审批档就是产品已有的 `assistant_harness_approval`。
#:
#: 为什么「工作区协作」的审批是 `ask` 而不是 `allow`：出厂组合今天就是 `workspace + ask`，
#: 把它悄悄改成 `allow` 等于替用户把"每条命令都问你"这个既有行为撤了，而用户口径是
#: **不许改默认、不许让既有能力退化**。只有用户主动点进宽档，「不再逐条问」才作为那一档的
#: 定义一起给他——这也是五家的共同做法（宽档 = 减少/取消确认的那一档）。
MODE_COMBINATIONS = (
    (session_mod.EXEC_TIER_READ_ONLY, "ask"),
    (session_mod.EXEC_TIER_WORKSPACE, "ask"),
    (session_mod.EXEC_TIER_HOST_AUTO, "allow"),
)

#: 模式位 → 用户读到的一句话（chip、弹层、页内确认那一步、设置页只读行共用**这一份**）。
MODE_COPY = {
    session_mod.EXEC_TIER_READ_ONLY: (
        "能看，不能改、不能跑命令：任何写入与任何进程都不会启动。"
    ),
    session_mod.EXEC_TIER_WORKSPACE: (
        "能改当前工作区，能跑 Python / Node / 测试；每条命令先问你一次。"
        "仍是你这台机器上的普通进程，不是 OS 沙箱：工作区外的路径、敏感目录、"
        "凭据目录、私网地址照样被拒。"
    ),
    session_mod.EXEC_TIER_HOST_AUTO: (
        "能读写这台机器上工作区外的路径，能跑 Python / Node / 测试，不再逐条问你。"
        "仍是你这台机器上的普通进程，不是 OS 沙箱；凭据目录、敏感目录、日志目录、"
        "私网地址都是硬边界，直接拒绝（不会再问你一次）。"
    ),
}

#: 弹层里每行的**短**后果（一行，超了截断；完整正文在 tooltip 与 `MODE_COPY`）。
#: 2026-11-24 用户口径（原话）：「像图片 2 这种详细说明的网页太多了，没有必要还显得
#: 杂乱」。行内只留**能做什么**；「不是沙箱」「硬边界」这类审计措辞留在 tooltip 的
#: `MODE_COPY` 里给要查的人，不再占用户每天看到的那三行。
MODE_ROW_COPY = {
    session_mod.EXEC_TIER_READ_ONLY: "能看，不能改、不能跑命令",
    session_mod.EXEC_TIER_WORKSPACE: "能改当前工作区，每条命令问你一次",
    session_mod.EXEC_TIER_HOST_AUTO: "能读写工作区外，不再逐条问",
}

#: 点回**当前这一档**时说的那句话。点一下不是一次修改（一个字节都不写盘），但也**不许
#: 一声不响**：静默的控件在用户眼里就是坏的（H0-W60 审查的实测结论——点回同一档既没写盘
#: 也没有任何提示，用户以为这一枚控件失灵了）。`{label}` 是这一档的名字。
ALREADY_MODE_TEXT = "已经是这一档（{label}），没有改动任何设置。"


def already_mode_text(mode) -> str:
    """「已经是这一档」那句话（唯一出处，测试按它断言）。"""
    return ALREADY_MODE_TEXT.format(label=mode_label(mode))


def mode_of(config) -> str:
    """这份配置对应的**模式位**：一个组合，或 ``MODE_CUSTOM``。

    只读两处真值：`harness_session.exec_tier` 与 `harness_session.approval_mode`。两边都
    已经有"认不出来的取值不给授权"的口径，所以这里不再判一次脏值——那会是第二张拼写表。
    """
    if session_mod.engine_mode(config) == session_mod.ENGINE_OFF:
        from ..chat.exec_trust import trust_active
        from .turn import capability_facts

        if not capability_facts(config).tools:
            return session_mod.EXEC_TIER_READ_ONLY
        return (session_mod.EXEC_TIER_HOST_AUTO if trust_active(config)
                else session_mod.EXEC_TIER_WORKSPACE)
    # Harness 引擎：优先从已提交配置读取两个键，避免未保存草稿影响显示
    getter = getattr(config, "persisted_get", None)
    if getter is not None:
        raw_tier = getter("assistant_harness_exec_tier", session_mod.EXEC_TIER_DEFAULT)
        raw_approval = getter("assistant_harness_approval", session_mod.APPROVAL_DEFAULT)
    else:
        raw_tier = config.get("assistant_harness_exec_tier", session_mod.EXEC_TIER_DEFAULT)
        raw_approval = config.get("assistant_harness_approval", session_mod.APPROVAL_DEFAULT)
    # 规范化取值
    tier = str(raw_tier if raw_tier is not None else "").strip().lower()
    approval = str(raw_approval if raw_approval is not None else "").strip()
    tier = tier if tier in session_mod.EXEC_TIERS else session_mod.EXEC_TIER_READ_ONLY
    approval = approval if approval in ("ask", "allow", "deny") else session_mod.APPROVAL_DEFAULT
    pair = (tier, approval)
    for t, a in MODE_COMBINATIONS:
        if pair == (t, a):
            return t
    return MODE_CUSTOM


#: 三档的名字**只有一张表**（2026-11-23 统一词表）：顶栏 chip、弹层、设置页、诊断行、
#: 能力清单都读 `harness_session.EXEC_TIER_LABELS`。"逐条确认"此前同时是这里的执行档名和
#: 写文件授权的一档（另一件事），用户没法从字面分出这两者在管什么——现在执行档一律用
#: 「只读 / 工作区协作 / 完全开放」，写文件授权另起一套不撞名的词。
MODE_LABELS = dict(session_mod.EXEC_TIER_LABELS)


def mode_label(mode) -> str:
    """chip / 弹层 / 设置只读行共用的**唯一**词表。"""
    if mode == MODE_CUSTOM:
        return MODE_CUSTOM_LABEL
    return MODE_LABELS.get(mode, MODE_CUSTOM_LABEL)


def mode_copy(mode) -> str:
    """一档的完整后果。``MODE_CUSTOM`` 说明"现在这一组合不属于任何一档"。"""
    if mode == MODE_CUSTOM:
        return ("当前执行档与审批档的组合不属于任何一档，所以这里不替它编一个名字。"
                "点开可以把两件事一起调回一个整档。")
    return MODE_COPY.get(mode, "")


def mode_is_wide(mode) -> bool:
    """这一档是不是"不再逐条问"的那一档（chip 用 warning 色，照 kimi-code 的 footer）。"""
    return mode == session_mod.EXEC_TIER_HOST_AUTO


def mode_needs_confirm(mode) -> bool:
    """这一档要不要先把真实后果摆出来。只读不需要吓人；另外两档会真的开始跑程序。"""
    return mode != session_mod.EXEC_TIER_READ_ONLY


def mode_confirm_text(mode) -> str:
    """「把运行模式改成 X」那一步的正文：**后果清单**，不是"确定吗"。唯一出处。"""
    label = mode_label(mode)
    return (f"把运行模式改成「{label}」？\n\n"
            f"改完之后，助手在这一档下会做什么：\n{mode_copy(mode)}\n\n"
            "随时可以改回「只读」，改回后就不再启动新进程（已经在跑的那个不会被撤回）。")


def confirm_mode_change(host, mode) -> bool:
    """选一档之前把**真实后果**摆到页内；返回值是"现在就可以写了吗"。

    2026-11-18（用户口径原话「不要额外弹出什么弹窗处理东西，一切都应该在「肥鱼助手」这个
    页面里显示、完成」）：这里以前是 `QMessageBox.question`——一个模态、阻塞、还要用户去
    别处处理掉的窗口。现在是**同一块本地弹层原地换第二步**：三行档位收起，换成后果清单 +
    「确认改成…」/「取消」，不新开任何窗口、不阻塞事件循环。

    因为"等用户点一下"不可能在一次同步调用里完成，返回值只有两种：

    * ``True`` —— 这一档不需要确认（只读），现在就该写；
    * ``False`` —— 确认已经摆在这一页里了（或者压根没有可摆的位置）：**这一轮一个字节都
      不写**；用户点「确认」时走 `choose_mode(mode, confirmed=True)`。

    没有可摆的位置时**fail-closed**（说清原因、不改档），与写文件授权那条
    `no_surface` 同一口径：宁可少改一次，不可在没人看见后果时改宽。
    """
    if not mode_needs_confirm(mode):
        return True
    menu = host.mode_menu() if callable(getattr(host, "mode_menu", None)) else None
    if menu is None:
        note = getattr(host, "_note_mode", None)
        if callable(note):
            note(f"要改成「{mode_label(mode)}」得先把后果摆出来，而这一屏没有可摆的位置："
                 "这次没有改动任何设置")
        return False
    menu.ask_confirm(mode)
    return False


class ModeChip(QPushButton):
    """输入区行内那枚常显的 chip：图案 + 当前档名 + ▾。

    用 `QPushButton` 而不是自绘控件，是为了白拿三件事：键盘可达（Tab/Space）、
    `accessibleName` 被读屏读出来、`clicked` 与真实鼠标/键盘都同一条路径。里面的文字是
    一个 `WA_TransparentForMouseEvents` 的 `QLabel`，所以点字面等于点按钮。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-mode-chip")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFixedHeight(CHIP_HEIGHT)
        self.setMaximumWidth(CHIP_MAX_WIDTH)
        self.setMinimumWidth(76)
        self.label = QLabel("", self)
        self.label.setObjectName("assistant-mode-chip-label")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setFont(theme.sans_font(theme.AUX_PX))
        self.label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        # 字要真的落在 chip 中间：一个**没有布局管理器**的子 QLabel 只会待在 (0,0)，
        # 于是它贴着左上角、跟 28px 的高度对不齐（H0-W60 §2.3 实测 label_geom=(0,0,w,15)）。
        # 上样式表之后这一条尤其刺眼：chip 有了 1px 描边，字却贴着左上角画。
        # 内边距一律交给 QSS（`QPushButton#assistant-mode-chip` 的 padding），
        # 布局自己不留边，否则同一段空白会算两遍。
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.label, 0, Qt.AlignmentFlag.AlignVCenter)
        self._value = MODE_CUSTOM
        self.set_mode(MODE_CUSTOM)

    def set_mode(self, mode: str) -> None:
        """把 chip 对到真实模式位（**不发任何信号**：程序回显不是用户选择）。"""
        self._value = str(mode or MODE_CUSTOM)
        label = mode_label(self._value)
        self.label.setText(f"{label} ▾")
        self.setAccessibleName(f"运行模式：{label}（点击更改）")
        self.setToolTip(f"{label} —— {mode_copy(self._value)}")
        self.setAccessibleDescription(mode_copy(self._value))
        # 宽档更醒目：不是再加一枚警句 chip（用户明确不要），而是这一枚自己换色。
        self.setProperty("wide", mode_is_wide(self._value))
        self.setProperty("custom", self._value == MODE_CUSTOM)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def mode(self) -> str:
        return self._value

    def text(self) -> str:  # noqa: A003 - QPushButton 的同名读数，测试按它找字
        return self.label.text()


class ModeChipMenu(QFrame):
    """点开 chip 之后的本地弹层：三行三档，每行 = 档名 + 一句话后果。

    `Qt.WindowType.Popup`：点窗口任何别处就关，`Esc` 也关（不需要自己装事件过滤器）。
    这不是新交互范式——它与 `slash_palette` 同族（输入区上方的本地弹层）。

    2026-11-18：选宽档/工作区那一档时，**第二步也在这块弹层里**——三行收起，换成后果清单
    ＋「确认改成…」/「取消」（`ask_confirm`）。它不再是 `QMessageBox` 那种模态窗：不阻塞
    事件循环、不开第二扇窗，`Esc` 关掉的只是这块弹层（页还在、档没改）。
    """

    #: 用户在页内第二步点了「确认改成…」（唯一入口是 `choose_mode(mode, confirmed=True)`）。
    confirm_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        from .inline_surface import InlineConfirmStrip

        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("assistant-mode-menu")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(2)
        self._buttons: dict[str, QPushButton] = {}
        for mode in session_mod.EXEC_TIERS:
            button = QPushButton(self)
            button.setObjectName("assistant-mode-menu-item")
            button.setProperty("mode", mode)
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setFlat(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setText(f"{mode_label(mode)} — {MODE_ROW_COPY[mode]}")
            button.setAccessibleName(f"运行模式：{mode_label(mode)}")
            button.setToolTip(mode_copy(mode))
            layout.addWidget(button)
            self._buttons[mode] = button
        self.hint = QLabel("", self)
        self.hint.setObjectName("assistant-mode-menu-hint")
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        self.hint.setFont(theme.sans_font(theme.AUX_PX))
        layout.addWidget(self.hint)
        self.confirm_strip = InlineConfirmStrip(self, confirm_text="确认改成")
        self.confirm_strip.confirmed.connect(self._on_confirmed)
        self.confirm_strip.cancelled.connect(self._on_confirm_cancelled)
        layout.addWidget(self.confirm_strip)
        self._confirming = ""
        self._mode = MODE_CUSTOM
        self.set_mode(MODE_CUSTOM)

    # -- 第一步：三行三档 ---------------------------------------------------
    def set_mode(self, mode: str) -> None:
        """打勾对到真实模式位；「自定义」时三行都不勾，并说明为什么。"""
        current = str(mode or MODE_CUSTOM)
        self._mode = current
        for candidate, button in self._buttons.items():
            button.setChecked(candidate == current)
        if current == MODE_CUSTOM:
            self.hint.setText(
                "现在是「自定义」：执行档与审批档各被单独改过，不属于任何一档。"
                "选下面任意一档会把两件事一起设定。")
        else:
            self.hint.setText(
                f"现在是「{mode_label(current)}」。这一档跟着下一条消息生效；"
                "改回更严格的档立刻生效。")
        self.hint.setVisible(True)
        self.adjustSize()

    def mode(self) -> str:
        for candidate, button in self._buttons.items():
            if button.isChecked():
                return candidate
        return MODE_CUSTOM

    def buttons(self) -> dict[str, QPushButton]:
        return dict(self._buttons)

    # -- 第二步：页内确认 ---------------------------------------------------
    def ask_confirm(self, mode) -> None:
        """把这块弹层原地换成第二步：后果清单 + 确认/取消（不新开窗、不阻塞）。"""
        self._confirming = str(mode)
        self.confirm_strip.ask(
            mode_confirm_text(mode), f"确认改成「{mode_label(mode)}」",
            width=self._confirm_width())
        for button in self._buttons.values():
            button.setVisible(False)
        self.hint.setVisible(False)
        self.adjustSize()

    def confirming(self) -> str:
        """此刻正在确认哪一档（空串 = 还在第一步）。"""
        return self._confirming

    def dismiss_confirm(self) -> None:
        """退回第一步（不动任何设置）。"""
        self._confirming = ""
        self.confirm_strip.dismiss()
        for button in self._buttons.values():
            button.setVisible(True)
        self.set_mode(self._mode)
        self.adjustSize()

    def _on_confirmed(self) -> None:
        mode = self._confirming
        self.dismiss_confirm()
        self.hide()
        if mode:
            self.confirm_requested.emit(mode)

    def _on_confirm_cancelled(self) -> None:
        self.dismiss_confirm()
        self.hide()

    def _confirm_width(self) -> int:
        """第二步正文的折行宽度：跟着**这一页可用宽度**走，不把弹层撑出窗口。"""
        host = self.parentWidget()
        available = int(host.width()) if host is not None else 0
        if available <= 0:
            return 360
        return max(240, min(420, available - 64))

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 的钩子名
        """`Esc` 只关这块弹层（= 取消这次页内输入），不动页面、不动配置。"""
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.dismiss_confirm()
            self.hide()
            return
        super().keyPressEvent(event)


class ModeChipMixin:
    """把 chip + 弹层 + 持久化接到面板上（面板骨架只留四行钩子）。

    宿主需要提供：`self.config`（`pet.config.Config`）、`self.refresh_status()`
    （改档之后顶栏/清单跟着重算）。除此之外它只依赖 `harness_session` 的两个读键函数，
    所以测试可以拿一个只有 `config` 的壳来驱动它。

    写盘走 `harness_config`（唯一写者）：文档记"用户选的是哪一档、哪个工作区"，
    产品那两个键记"这一条连接真的带上的启动事实"。宿主可以用 `_config_link()` 覆盖
    "怎么拿到那条连接"（默认沿面板的 `_harness_lane`）。
    """

    # ---------------------------------------------------------------- 建
    def _build_mode_chip(self, parent) -> QWidget:
        """建 chip 并装上 `Alt+M`；返回给输入区的布局。"""
        self.mode_chip_button = ModeChip(parent)
        self.mode_menu_widget = ModeChipMenu(self)
        self.mode_chip_button.clicked.connect(self.toggle_mode_menu)
        for mode, button in self.mode_menu_widget.buttons().items():
            button.clicked.connect(
                lambda _checked=False, value=mode: self.choose_mode(value))
        # 第二步（页内确认）的「确认改成…」：**同一条写入路径**，只是已经确认过了。
        self.mode_menu_widget.confirm_requested.connect(
            lambda value: self.choose_mode(str(value), confirmed=True))
        self.mode_chip_shortcut = QShortcut(QKeySequence("Alt+M"), self)
        # `WindowShortcut`：焦点在面板里任何地方都生效（输入框里打字时也算），
        # 所以它不会和 Enter / Ctrl+Enter / `/stop` 抢键（那三行一条都没改）。
        self.mode_chip_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self.mode_chip_shortcut.activated.connect(self.open_mode_menu)
        self.refresh_mode_chip()
        return self.mode_chip_button

    # ---------------------------------------------------------------- 读
    def mode_chip(self):
        """chip 本件（测试与探针读它；没有就是 None）。"""
        return getattr(self, "mode_chip_button", None)

    def mode_menu(self):
        return getattr(self, "mode_menu_widget", None)

    def current_mode(self) -> str:
        """此刻生效的模式位（**从配置读**，不读控件状态：控件只是回显）。"""
        return mode_of(self.config)

    def mode_write_note(self) -> str:
        """上一次改档时"按工作区记住"那一半的说明（空串 = 没出问题）。"""
        return getattr(self, "_mode_write_note", "")

    def mode_notice(self) -> str:
        """上一条"改档这个动作"给用户的提示（空串 = 没有）。

        今天只有一种：点回**当前这一档**。读数面单列出来，是因为"提示有没有送到屏上"
        不能靠某个宿主控件存在与否来回答（没有提示行钩子的壳也得能查）。
        """
        return getattr(self, "_mode_notice", "")

    def _note_mode(self, text: str) -> None:
        """把这句话送到屏上：优先用宿主的状态行（产品里"一次动作的回执"就住在那），
        没有就退到既有那条提示行；两个钩子都没有就只记在 `mode_notice()` 上——
        不许为了"说一句话"给面板骨架加东西。

        `mode_notice()` 是读数面：诊断与测试读它，所以"提示有没有说出口"不依赖某个
        宿主控件存在与否。
        """
        self._mode_notice = str(text or "")
        if not self._mode_notice:
            return
        for hook in ("_set_state", "_flash_attachment_notice"):
            sink = getattr(self, hook, None)
            if not callable(sink):
                continue
            try:
                sink(self._mode_notice)
            except Exception:  # noqa: BLE001 - 提示送不出去不该把一次点击变异常
                log.warning("模式位的提示没送到 %s", hook, exc_info=True)
            return

    def refresh_mode_chip(self) -> None:
        """让顶栏权限钮与弹层对到磁盘配置；输入区不再承担第二份入口。"""
        mode = self.current_mode()
        chip = self.mode_chip()
        if chip is not None:
            chip.set_mode(mode)
        menu = self.mode_menu()
        if menu is not None:
            menu.set_mode(mode)
        badge = getattr(self, "exec_trust_badge", None)
        if badge is not None:
            from .chrome import tinted_icon

            # 第四份拼写表在这里（2026-11-23 合并）：徽标此前自己又写了一遍三档的名字，
            # 于是同一个"完全开放"在 chip 上叫「免确认执行」、在设置页叫「完全开放」。
            labels = dict(MODE_LABELS)
            labels[MODE_CUSTOM] = "自定义权限"
            label = labels.get(mode, MODE_CUSTOM_LABEL)
            badge.setText(label)
            badge.setAccessibleName(f"当前权限：{label}（点击更改）")
            badge.setAccessibleDescription(mode_copy(mode))
            badge.setToolTip(f"{label} · 点击更改权限")
            badge.setProperty("wide", mode_is_wide(mode))
            # 更宽的权限档用琥珀（WARN），不是故障红：它说的是"你要更少确认"，
            # 不是"哪里出错了"。
            badge.setIcon(tinted_icon(
                badge, "shield", theme.WARN_TEXT if mode_is_wide(mode) else theme.INK_MUTED,
                theme.BADGE_ICON))
            badge.setVisible(True)
            badge.style().unpolish(badge)
            badge.style().polish(badge)

    # ---------------------------------------------------------------- 写
    def open_mode_menu(self) -> None:
        """从顶栏权限钮弹出选择器；Alt+M 与点击同一条路径。"""
        menu = self.mode_menu()
        badge = getattr(self, "exec_trust_badge", None)
        chip = badge if badge is not None else self.mode_chip()
        if chip is None or menu is None:
            return
        self.refresh_mode_chip()
        menu.dismiss_confirm()
        menu.adjustSize()
        if badge is not None:
            anchor = badge.mapToGlobal(badge.rect().bottomLeft())
            menu.move(anchor.x(), anchor.y() + 4)
        else:
            anchor = chip.mapToGlobal(chip.rect().topLeft())
            menu.move(anchor.x(), anchor.y() - menu.sizeHint().height() - 4)
        menu.show()
        menu.setFocus()

    def toggle_mode_menu(self) -> None:
        menu = self.mode_menu()
        if menu is not None and menu.isVisible():
            menu.hide()
            return
        self.open_mode_menu()

    def _config_link(self):
        """这一面板到配置服务的那条连接（拿不到返回 ``None``）。

        默认沿面板已经建出来的那条 Harness 接线走——**不新起一份连接**：一条连接一个
        serve，多起一个只会撞 store 的 lease。`_harness_lane` 是面板既有的字段
        （`pet/assistant/harness_lane.py`），所以这一条接法不需要动骨架文件。

        这里刻意用**属性访问**而不是 `getattr(lane, "assistant", None)`：`"assistant"`
        这个字面量在本仓只许活在 `entry.py` / `namespace.py` / `panel.py` 三处
        （`tests/test_assistant_guards.py` 的守卫），而我这一处要的是**方法名**，不是
        能力域 id。绕过守卫去放宽它是不许的，所以换写法。
        """
        from .harness_config import HarnessConfigLink

        lane = getattr(self, "_harness_lane", None)
        if lane is None:
            # 设置/切模型可以先于第一条消息发生；沿同一个懒建入口恢复连接，
            # 不另起配置服务，也不要求用户先发一句话“唤醒”设置页。
            from .harness_lane import lane_for

            lane = lane_for(self)
        if lane is None:
            return None
        try:
            make_assistant = lane.assistant
        except AttributeError:
            return None

        def connect():
            assistant = make_assistant()
            if assistant is None:
                raise RuntimeError("执行引擎无法连接")
            # 已经开着的那条先用：改一次档位不值得为它起一个 serve（那要一秒上下，
            # 而且是 GUI 线程）。没有活连接时才让接线按既有路径开一条；二进制缺失等错误
            # 由 `choose_mode` 按无回执处理。
            existing = getattr(assistant, "_client", None)
            if existing is not None and getattr(existing, "failure", None) is None:
                return existing
            return assistant.client()

        return HarnessConfigLink(connect)

    def choose_mode(self, mode: str, *, confirmed: bool = False) -> bool:
        """用户点了某一档：先把后果摆到页内，确认之后再写**文档与启动事实**。

        「自定义」不可选（它不是一个档，是一个显示态）。选中的组合与当前一致时什么都不写
        ——"点了一下"不是一次修改，不给文件记一笔；但**必须说一句「已经是这一档」**：
        一声不响的控件读起来就是坏的（用户会以为要点第二下或者控件失灵）。

        `confirmed=True` 只有一条来路：页内第二步那颗「确认改成…」（`confirm_requested`）。
        两步走完之后写的是**同一条路径**，所以"确认过的"与"不需要确认的"不会分叉成两份写盘。
        """
        from . import harness_config

        menu = self.mode_menu()
        if mode not in session_mod.EXEC_TIERS:
            return False
        pair = None
        for tier, approval in MODE_COMBINATIONS:
            if tier == mode:
                pair = (tier, approval)
        if pair is None:
            return False
        tier, approval = pair
        if self.current_mode() == tier:
            if menu is not None:
                menu.hide()
            self.refresh_mode_chip()
            # 不写盘（同一个组合不是一次修改），但把"为什么什么都没发生"说出来。
            self._note_mode(already_mode_text(tier))
            return False
        if not confirmed and not confirm_mode_change(self, tier):
            # 后果已经摆在这一页里了（或者没有可摆的位置）：这一轮一个字节都不写。
            # **不** hide 弹层——用户此刻正看着第二步。
            return False
        if menu is not None:
            menu.hide()

        if session_mod.engine_mode(self.config) == session_mod.ENGINE_OFF:
            from .settings_sections import save_local_values

            values = {
                "chat_agent_tools": tier != session_mod.EXEC_TIER_READ_ONLY,
                "chat_agent_exec": tier != session_mod.EXEC_TIER_READ_ONLY,
                "chat_agent_exec_trust_mode": (
                    "always" if tier == session_mod.EXEC_TIER_HOST_AUTO else "confirm"),
            }
            if tier == session_mod.EXEC_TIER_HOST_AUTO:
                # 「完全开放」是**一个**承诺：界面说读写不逐项问，写盘就不能还弹确认。
                # 两个键走同一次原子保存（同一个 `save_local_values` 调用），所以不存在
                # "执行放开了、写入还在问"的中间态。别的档位一个字节都不写。
                values["chat_agent_write_trust_mode"] = "always"
            error = save_local_values(self.config, values)
            if error:
                self._note_mode(error)
                return False
            self._mode_write_note = ""
            self._note_mode("")
            self.refresh_mode_chip()
            refresh = getattr(self, "refresh_status", None)
            if callable(refresh):
                refresh()
            return True

        # ① 文档：用户说过的设置（唯一权威）。连不上就如实降级。
        try:
            link = self._config_link()
        except Exception:  # noqa: BLE001 - 拿不到接线就是没有这一半
            link = None
        try:
            if link is None:
                raise harness_config.ConfigLinkDown("执行引擎未连接")
            result = link.set_mode(tier, approval)
        except harness_config.ConfigLinkDown as error:
            log.info("模式位未收到配置服务提交回执：%s", error)
            tiers = session_mod.EXEC_TIERS
            current = session_mod.exec_tier(self.config)
            if tiers.index(tier) >= tiers.index(current):
                note = "未收到提交回执，未改动本机启动档，也无法确认是否已按工作区记住。"
                self._mode_write_note = note
                self._note_mode(note)
                self.refresh_mode_chip()
                return False
            if not harness_config.mirror_launch_keys(self.config, tier, approval):
                note = "未能保存本机启动档，也无法确认是否已按工作区记住。"
                self._mode_write_note = note
                self._note_mode(note)
                self.refresh_mode_chip()
                return False
            note = "只改了这台机器的默认档，无法确认是否已按工作区记住。"
        else:
            if not result.committed:
                note = "另一个窗口刚改过设置，这次未改动运行模式或启动授权。"
                log.warning(
                    "模式位保存撞上冲突（currentRevision=%s），差异 %s",
                    result.current_revision,
                    [row.get("path") for row in result.differences],
                )
                self._mode_write_note = note
                self._note_mode(note)
                return False
            note = result.activation_copy
            # 子进程真的会读的那两个键（同一条连接上换档时会重算 argv）。
            harness_config.mirror_launch_keys(self.config, tier, approval)
        self._mode_write_note = note
        # 真的改了一档：上一条「已经是这一档」不再成立，撤掉它。
        self._note_mode("")
        self.refresh_mode_chip()
        refresh = getattr(self, "refresh_status", None)
        if callable(refresh):
            refresh()
        return True
