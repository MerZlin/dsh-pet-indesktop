# -*- coding: utf-8 -*-
"""助手设置抽屉（第三版：四张白卡，不是一堵字墙）。

用户对上一版的评价是"设置页太丑太违和"——第二版用的是"细线分区 + 行贴左基线"的编辑式
排版，和蓝白工作台不搭。这一版回到**卡片**：背景冰蓝、四张白卡（圆角 16），每张一个
12px 主蓝小标题 + 行；行标题 13/600、说明 12px 灰、控件右对齐或整宽；保存/撤销**粘在
抽屉底部**，不随内容滚走。

顺序（按"先开总闸、再管位置、人设、记忆"）：
    能力（允许助手干活 / 允许写文件 / 允许执行命令 / 免确认执行 / 工具轮数 / 配方与状态）
    → 位置（写入目录 / 额外可读目录）
    → 人设（助手人设 / 任务记录）
    → 记忆（只读说明）

**真实副作用一句不省**：写文件的源侧删除与目标范围、执行每次都要确认、默认值都写在
说明里（`docs/SETTINGS-CHANGE-GATES.md` 的准入要求，`tests/test_agent_write.py` 钉住）。
保存语义不变：改动先落在控件上，点「保存」才写 `Config` 并落盘；保存失败的原因留在抽屉
里可见。

**一个例外（2026-10-25）**：「免确认执行（完全授权）」那一行是**即时写盘**——它不是
普通偏好，而是"接下来那些执行不再问你"。跟着批量保存走会出现"抽屉显示开、磁盘是关、
徽标不亮"的自相矛盾界面；开启方向还多一次二次确认（默认按钮与焦点都是「暂时不用」）。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..settings_widgets import (
    SettingRow,
    ToggleSwitch,
)
from . import theme
from .persona import PERSONA_MAX_CHARS, resolve_persona

#: 抽屉里承认的七项权限键（+ 两个只读入口）。键名是 chat_ 前缀：历史命名债。
PERMISSION_KEYS = (
    "chat_agent_tools",
    "chat_agent_tool_rounds",
    "chat_agent_fs_roots",
    "chat_agent_write_enabled",
    "chat_agent_write_root",
    "chat_agent_exec",
    # 授权档位（`confirm` / `always`）。它与上面那行**不是**同一件事：上面管"能不能
    # 执行"，这一行管"执行前问不问"。**即时写盘**（见 `_apply_exec_trust`）。
    "chat_agent_exec_trust_mode",
)

#: 四张卡的标题（视觉与内容的同一份分组真值）。
GROUP_TITLES = ("能力", "位置", "人设", "记忆")

#: 「了解更多」的图标（收起/展开两向）与提示词。图标是几何字符，不是 emoji。
DETAIL_GLYPH_CLOSED = "⌄"
DETAIL_GLYPH_OPEN = "⌃"
DETAIL_HINT_OPEN = "了解更多"
DETAIL_HINT_CLOSED = "收起"

#: 授权档位键与它的两档取值（与 `pet/config.py::EXEC_TRUST_MODES` /
#: `pet/chat/exec_trust.py::TRUST_MODES` 同值；`tests/test_exec_trust.py` 三处对账）。
TRUST_ROW_KEY = "chat_agent_exec_trust_mode"

#: **草稿集合**：只有点「保存」才写进配置的那批键（授权档位不在里面——它即时写盘，
#: 没有"还没保存"这种状态）。Dirty 判定、暂存、回填都只认这一批。
FORM_KEYS = (
    "chat_agent_tools",
    "chat_agent_tool_rounds",
    "chat_agent_fs_roots",
    "chat_agent_write_enabled",
    "chat_agent_write_root",
    "chat_agent_exec",
    "assistant_persona",
)

#: 有草稿没保存时的状态行文案（复审 P1-3）：以前抽屉一收起，`refresh()` 就按配置把
#: 控件重填回去——用户的改动当场消失，而且**一句话都不说**。
PENDING_COPY = "有未保存的改动：点「保存」生效，或点「撤销改动」放弃。"
#: 上一次关窗留下来的草稿（面板销毁时控件跟着走，草稿交给下一次打开的抽屉接住）。
RESTORED_COPY = ("有未保存的改动：上次关闭助手时留下的草稿（本次运行内保留，磁盘上没有）。"
                 "点「保存」生效，或点「撤销改动」放弃。")

#: 还没保存的**改动**（进程级，按配置身份分桶）。面板关闭时抽屉随窗口一起销毁，控件里的
#: 草稿留不住，所以关闭前把它交到这里；同一个进程里下一次打开的抽屉接住并继续显示
#: 「未保存」。**不带它进磁盘**：这份东西的生命周期就是"本次运行"，绝不悄悄落盘。
#:
#: 载荷是**字段级**的（复审 P1-3 第二轮）：只装用户真正改动过的字段 + 算这份差异用的
#: 原编辑基线。整份控件值不行——重开抽屉时"当前配置"可能已经被别的入口改过，拿旧表单
#: 整份覆盖等于替用户撤销别人的修改（关掉「允许执行命令」之后被人设草稿一起带回来）。
_UNSETTLED_DRAFTS: dict[str, dict] = {}

#: 草稿载荷的两个键：`values` = 改动过的字段，`baseline` = 算差异用的原基线。
DRAFT_VALUES = "values"
DRAFT_BASELINE = "baseline"


def draft_key(config) -> str:
    """草稿分桶的身份（配置目录 + 实例）：不同桌宠／不同配置面互不串草稿。"""
    directory = str(getattr(config, "dir", "") or "")
    instance = str(getattr(config, "instance_id", "") or "")
    return f"{directory}|{instance}"


def stash_draft(config, values, *, baseline=None) -> None:
    """把"还没保存的改动"交给进程级暂存（关窗时调，见 `AssistantSettingsDrawer.stash_pending`）。

    `values` 是改动过的字段，`baseline` 是算这次差异用的原编辑基线（回填时据此复核
    "这一项当时确实被改过"，值等于基线的字段不算改动）。
    """
    key = draft_key(config)
    if key:
        _UNSETTLED_DRAFTS[key] = {
            DRAFT_VALUES: dict(values),
            DRAFT_BASELINE: dict(baseline or {}),
        }


def take_draft(config) -> dict | None:
    """取走暂存的草稿（一次性：接住的抽屉负责显示它，不留第二份真值）。"""
    return _UNSETTLED_DRAFTS.pop(draft_key(config), None)


def has_stashed_draft(config) -> bool:
    """暂存里还有没有这个配置面的草稿（抽屉还没建时，侧轨据此先报"有未保存的改动"）。"""
    return draft_key(config) in _UNSETTLED_DRAFTS


def clear_draft(config) -> None:
    """作废暂存的草稿（保存成功 / 撤销改动之后调用：别让下一次打开的抽屉复活它）。"""
    _UNSETTLED_DRAFTS.pop(draft_key(config), None)


def _capture_write_intent(config, key):
    """快照某键的待写意图（配置层 `_explicit_keys` + 路由层 pending），回滚时原样还原。"""
    capture = getattr(config, "capture_write_intent", None)
    return capture(key) if callable(capture) else None


def _restore_without_intent(config, key, value, intent) -> None:
    """把一键退回操作前的值且**不产生写意图**；没有待写登记概念的配置面回落 `set()`。

    回落的那一类（每宠快照视图/测试替身）根本没有 `_explicit_keys`，也就不存在"回滚被
    登记成一次提交"这条缺陷——它们的 `set` 就是它们唯一的那份真值。
    """
    restore = getattr(config, "restore_without_intent", None)
    if callable(restore):
        restore(key, value, intent)
        return
    config.set(key, value)


def trust_confirm_dialog(parent=None) -> QDialog:
    """开启「免确认执行」前的二次确认框（默认按钮与焦点都是「暂时不用」，Esc 同）。

    这是把「每条都问」改成「不问」的那一下，所以默认方向必须是**不放开**：默认按钮、
    初始焦点、Esc 三者都落在「暂时不用」上；「开启免确认执行」要点得到，但不是默认
    （键盘误触 Enter 不会打开它）。正文逐条写清真实边界——**入口受限 ≠ 代码受限**：
    `py_run_file` 跑的是普通 Python，能做的事与手敲一条 python 命令一样；不是沙箱、
    不提权、免打扰期间也会执行、每次都有记录、随时可关回逐条确认。
    """
    dialog = QDialog(parent)
    dialog.setObjectName("assistantTrustConfirm")
    dialog.setWindowTitle("开启免确认执行？")
    dialog.setModal(True)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 18, 20, 14)
    layout.setSpacing(12)

    body = QLabel(
        "开启之后，助手跑内置配方不再弹出确认框，直接执行。\n\n"
        "① 能提交的仍然只有内置的那几条配方；入口文件与参数被限制在工作区里。\n"
        "② 但被运行的代码仍可能读写工作区外的文件、访问网络、启动其他程序——用的是你"
        "当前的用户权限，不是沙箱，也不会提权。\n"
        "③ 免打扰或全屏期间也会执行。\n"
        "④ 每次执行都会留下一条记录，可以在「配方与执行状态」里查看。\n"
        "⑤ 随时可以关掉，关掉之后立刻恢复逐条确认。",
        dialog,
    )
    body.setObjectName("assistantTrustConfirmBody")
    body.setTextFormat(Qt.TextFormat.PlainText)
    body.setWordWrap(True)
    layout.addWidget(body)

    buttons = QHBoxLayout()
    buttons.setContentsMargins(0, 0, 0, 0)
    buttons.setSpacing(8)
    buttons.addStretch(1)
    dialog.default_button = QPushButton("暂时不用", dialog)
    dialog.default_button.setObjectName("assistantTrustConfirmKeep")
    dialog.default_button.setAutoDefault(True)
    dialog.default_button.setDefault(True)
    dialog.default_button.clicked.connect(dialog.reject)
    buttons.addWidget(dialog.default_button)
    dialog.enable_button = QPushButton("开启免确认执行", dialog)
    dialog.enable_button.setObjectName("assistantTrustConfirmEnable")
    dialog.enable_button.setAutoDefault(False)
    dialog.enable_button.setDefault(False)
    dialog.enable_button.clicked.connect(dialog.accept)
    buttons.addWidget(dialog.enable_button)
    layout.addLayout(buttons)

    dialog.adjustSize()
    # 打开即把焦点放在「暂时不用」：键盘一路回车也只是维持逐条确认。
    dialog.default_button.setFocus(Qt.FocusReason.OtherFocusReason)
    return dialog


class _AccentToggle(ToggleSwitch):
    """开关用面板主蓝（共享 `ToggleSwitch` 的选中色是设置页那支系统蓝）。

    只覆盖 paintEvent 的配色：几何（38×22）、点击行为、`isChecked()`、可访问性与
    共享控件逐位一致，设置页里的开关一个像素都不动。
    """

    def __init__(self, parent=None, *, color: str | None = None) -> None:
        super().__init__(parent)
        self._on = QColor(color or theme.PRIMARY)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        checked = self.isChecked()
        track = self._on if checked else QColor(theme.LINE)
        if checked and not self.isEnabled():
            track = QColor(theme.INK_MUTED)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(QRectF(0, 1, 38, 20), 10, 10)
        knob_x = 19.0 if checked else 2.0
        painter.setBrush(QColor(theme.SURFACE))
        painter.setPen(QPen(QColor(theme.CARD_BORDER), 0.5))
        painter.drawEllipse(QRectF(knob_x, 2, 18, 18))
        painter.end()


class RoundsPicker(QFrame):
    """工具轮数：3 / 5 / 8 / 12 分段选择（复审 P1，替掉原生微调框）。

    **落盘仍是原来的数字键**：`value()` 返回的是轮数本身（不是索引），`setValue()`
    接受任意值——不在预设里的存量值会临时显示成一段"自定义 N"，读回来仍是那个数字。
    ``valueChanged`` 只报"值变了"，抽屉据此重算"还有没有未保存的改动"。
    """

    ROUNDS = (3, 5, 8, 12)

    #: 轮数变化（含 `setValue`；抽屉在重填期间用 `_syncing` 忽略自己触发的那一次）
    valueChanged = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-rounds")
        self._buttons: dict[int, QPushButton] = {}
        self._value = 5
        self._minimum = 1
        self._maximum = 8
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        for index, rounds in enumerate(self.ROUNDS):
            self._add_button(rounds, index)
        self._layout.addStretch(1)
        self.setValue(5)

    # ---- 兼容 BrowserSpinBox 的最小接口（调用方不用改） -----------------
    def setRange(self, minimum: int, maximum: int) -> None:  # noqa: N802 - 兼容接口
        self._minimum = int(minimum)
        self._maximum = int(maximum)

    def value(self) -> int:
        return int(self._value)

    def setValue(self, value: int) -> None:  # noqa: N802 - 兼容接口
        try:
            rounds = int(value)
        except (TypeError, ValueError):
            rounds = 5
        rounds = max(self._minimum, min(self._maximum, rounds))
        if rounds not in self._buttons:
            self._add_button(rounds, len(self._buttons))
        changed = rounds != self._value
        self._value = rounds
        for candidate, button in self._buttons.items():
            button.setChecked(candidate == rounds)
        if changed:
            self.valueChanged.emit(rounds)

    def buttons(self) -> dict[int, QPushButton]:
        """分段按钮（自审/测试读）。"""
        return dict(self._buttons)

    # ---- 内部 ----------------------------------------------------------
    def _add_button(self, rounds: int, index: int) -> None:
        button = QPushButton(str(rounds), self)
        button.setObjectName("assistant-rounds-seg")
        button.setProperty("seg", True)
        button.setCheckable(True)
        button.setAutoExclusive(True)
        button.setAutoDefault(False)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAccessibleName(f"工具轮数 {rounds}")
        button.clicked.connect(lambda _checked=False, value=rounds: self.setValue(value))
        self._buttons[rounds] = button
        self._layout.insertWidget(index, button)


#: 组内行之间的发丝线（§3 设置抽屉）：1px `BORDER_SOFT`，左右各内缩 14。
ROW_SEPARATOR_INSET = 14


class _Card(QFrame):
    """一张设置卡：`INK` 13/600 组标题 + 若干行（行之间一条发丝线）。

    卡片**无阴影**（层级只靠描边与底色，§1.5）；组标题不再是主蓝小字——主蓝留给
    "可以按"的东西，组名只是分组。
    """

    def __init__(self, title: str, rows: list[QWidget], parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-settings-card")
        self._title = str(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 8)
        layout.setSpacing(0)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-card-title")
        self.title_label.setFont(theme.sans_font(theme.BODY_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.title_label)
        layout.addSpacing(6)
        self.rows = list(rows)
        self.separators: list[QWidget] = []
        for index, row in enumerate(self.rows):
            if index:
                separator = self._separator()
                self.separators.append(separator)
                layout.addWidget(separator)
            layout.addWidget(row)
        layout.addSpacing(6)

    def _separator(self) -> QWidget:
        """组内分隔线：1px、左右内缩 14（卡片自己有 16 内边距，所以线从 30 起）。"""
        holder = QWidget(self)
        holder.setObjectName("assistant-setting-sep-row")
        holder.setFixedHeight(1)
        holder_layout = QHBoxLayout(holder)
        holder_layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
        holder_layout.setSpacing(0)
        line = QFrame(holder)
        line.setObjectName("assistant-setting-sep")
        line.setFixedHeight(1)
        line.setFrameShape(QFrame.Shape.NoFrame)
        holder_layout.addWidget(line)
        return holder

    def title(self) -> str:
        return self._title


class AssistantSettingsDrawer(QFrame):
    """助手设置（右侧抽屉的一页；非模态、可反复打开）。"""

    #: 保存成功（面板据此刷新顶部摘要）
    settings_saved = Signal()
    #: 请求打开「可用配方与执行状态」/「任务记录」（面板负责弹窗/切页）
    exec_status_requested = Signal()
    task_log_requested = Signal()
    #: "还有没有未保存的改动"变了（面板据此在侧轨「设置」按钮上挂标记）
    unsaved_changed = Signal(bool)

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.setObjectName("assistant-settings")
        self._accent = theme.accent_for(config)
        self.rows: dict[str, QWidget] = {}
        self._hints: dict[str, str] = {}
        self._short_hints: dict[str, str] = {}
        self._details: dict[str, str] = {}
        self._detail_toggles: dict[str, tuple[QWidget, QWidget]] = {}
        #: 四张卡片（能力 / 位置 / 人设 / 记忆）——分组是视觉契约的一部分
        self.sections: list[_Card] = []
        #: 粘在抽屉底部的操作条（保存 / 撤销 / 未保存提示），由面板放进抽屉页脚
        self.actions_bar: QWidget | None = None
        #: 表单保存失败的说明（空串 = 没失败过）。只在**保存**这条路上改它。
        self._unsaved_reason = ""
        #: 授权档位那一行自己的写盘失败说明（复审 P1-3：不许清掉上面那条）。
        self._trust_reason = ""
        #: "已保存的那一份"（= 点「保存」会写进去的值）：Dirty 就是控件值跟它不一样
        self._baseline: dict[str, object] = {}
        #: 重填控件期间为真：`setChecked` / `setText` 不算用户改动
        self._syncing = False
        self._build()
        self.refresh()
        self._restore_stashed_draft()

    # ------------------------------------------------------------ 构建
    def _row(self, key: str, title: str, hint: str,
             control: QWidget, *, stacked: bool = False,
             detail: str = "") -> SettingRow:
        """造一行（登记控件与说明），由调用方放进某一张卡。

        `hint` 是**收起态**那一行人话（主人："每项说明压到一行人话"）；`detail` 是原来
        那整段说明，收进「了解更多」展开里。`hint_for()` 返回的是**两段合起来**的全文
        ——"收进展开区"不等于丢：断言与搜索读到的仍是同一份用户可见文案。
        """
        self.rows[key] = control
        detail = str(detail or "").strip()
        self._short_hints[key] = hint
        self._details[key] = detail
        self._hints[key] = f"{hint} {detail}".strip() if detail else hint
        row = SettingRow(key, title, hint, control, self, stacked=stacked)
        row.setObjectName(f"settingRow_{key}")
        # §3：设置行最小高 52（两行小字 + 控件都放得下，行与行之间不再靠空白分界）
        row.setMinimumHeight(52)
        # 卡片自己带 16px 内边距，行不再重复缩进（SettingRow 默认 16 是给无卡片版面用的）
        layout = row.layout()
        if layout is not None:
            layout.setContentsMargins(0, 9, 0, 9)
        if detail:
            self._attach_detail(row, detail)
        return row

    # ---- 「了解更多」展开 ------------------------------------------------
    @staticmethod
    def _layout_holding(host: QWidget, target: QWidget):
        """找到直接装着 `target` 的那一层布局（SettingRow 的内部布局没有公开）。

        必须**递归**：非 stacked 行的标题在 `copy` 里的 `title_line` 里，隔了两层；
        只扫一层会返回 None，控件于是不进布局、叠在别的东西上面（实测文字互相压印）。
        """
        def scan(layout):
            if layout is None:
                return None
            for index in range(layout.count()):
                item = layout.itemAt(index)
                if item is None:
                    continue
                if item.widget() is target:
                    return layout
                found = scan(item.layout())
                if found is not None:
                    return found
            return None

        return scan(host.layout())

    def _attach_detail(self, row: SettingRow, detail: str) -> None:
        """在标题行**右端**挂一枚 `⌄` 图标按钮，展开后显示原来的整段说明。

        为什么不是行内蓝字链接：一行里只要出现一段蓝字，它就和"可以按的按钮"抢同一种
        视觉权重，读起来像正文的一部分。图标按钮只占一枚图标的位置，动作与说明分开。
        `objectName="settingMore"` 保留（既有定位点），可访问名与提示词说的是同一件事。
        """
        toggle = QPushButton(DETAIL_GLYPH_CLOSED, row)
        toggle.setObjectName("settingMore")
        toggle.setFlat(True)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setAutoDefault(False)
        toggle.setFixedSize(24, 24)
        toggle.setToolTip(DETAIL_HINT_OPEN)
        toggle.setAccessibleName(f"展开「{row.label.text()}」的详细说明")
        label = QLabel(detail, row)
        label.setObjectName("settingDetail")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.hide()

        def _toggle() -> None:
            shown = label.isHidden()
            label.setVisible(shown)
            toggle.setText(DETAIL_GLYPH_CLOSED if not shown else DETAIL_GLYPH_OPEN)
            toggle.setToolTip(DETAIL_HINT_OPEN if not shown else DETAIL_HINT_CLOSED)
            toggle.setAccessibleName(
                f"展开「{row.label.text()}」的详细说明" if not shown
                else f"收起「{row.label.text()}」的详细说明")
            row.updateGeometry()

        toggle.clicked.connect(_toggle)

        title_line = self._layout_holding(row, row.label)
        if title_line is not None:
            # 排在标题行的**最右端**（标题与它之间是 stretch）
            title_line.addWidget(toggle)
        copy_layout = self._layout_holding(row, row.hint_label) or row.layout()
        if copy_layout is not None:
            copy_layout.insertWidget(copy_layout.indexOf(row.hint_label) + 1, label)
        self._detail_toggles[row.objectName()] = (toggle, label)

    def _card(self, title: str, rows: list[QWidget]) -> _Card:
        card = _Card(title, rows, self)
        self.sections.append(card)
        return card

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(12)

        # ---- 卡一：能力 ---------------------------------------------------
        self._tools = _AccentToggle(self, color=self._accent)
        self._tools.setObjectName("assistantChatAgentTools")

        self._write_enabled = _AccentToggle(self, color=self._accent)
        self._write_enabled.setObjectName("assistantChatAgentWrite")

        self._exec_enabled = _AccentToggle(self, color=self._accent)
        self._exec_enabled.setObjectName("assistantChatAgentExec")

        # 授权档位（上一行的"问不问"，不是"能不能"）：只挂 clicked —— 用户真点击才
        # 弹二次确认，`refresh()` 里的 `setChecked()` 不许触发（否则每次开抽屉都弹）。
        self._exec_trust = _AccentToggle(self, color=self._accent)
        self._exec_trust.setObjectName("assistantChatAgentExecTrust")
        self._exec_trust.clicked.connect(self._on_exec_trust_clicked)

        # 工具轮数：3/5/8/12 分段选择（落盘仍是数字键，见 RoundsPicker）
        self._rounds = RoundsPicker(self)
        self._rounds.setObjectName("assistantChatAgentRounds")
        self._rounds.setRange(1, 8)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        self._exec_status_btn = QPushButton("查看", self)
        self._exec_status_btn.setObjectName("assistantExecStatusBtn")
        self._exec_status_btn.setProperty("variant", "small")
        self._exec_status_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._exec_status_btn.setAutoDefault(False)
        self._exec_status_btn.clicked.connect(self.exec_status_requested.emit)
        status_row.addWidget(self._exec_status_btn)
        status_row.addStretch(1)
        status_holder = QWidget(self)
        status_holder.setLayout(status_row)

        root.addWidget(self._card(GROUP_TITLES[0], [
            self._row(
                "chat_agent_tools", "允许助手干活",
                "开着它才能读写工作区、跑命令。默认开启。",
                self._tools,
                detail="关掉之后只剩聊天与联网：不碰文件、不跑命令、也不建定时任务。"),
            self._row(
                "chat_agent_write_enabled", "允许写文件",
                # 收起态一行人话；真实副作用（源侧删除、目标范围、撤销）收进展开区，
                # 一句不省（SETTINGS-CHANGE-GATES 的准入要求，见 tests/test_agent_write.py）。
                "在工作区里新建或改写文本文件。默认开启。",
                self._write_enabled,
                detail="改写有备份、能撤销；把可读目录里的文件挪进来时，源文件会被真正"
                       "移走，目标只能是工作区，不覆盖已有文件。"),
            self._row(
                "chat_agent_exec", "允许执行命令",
                "每次执行命令前都会先问你。",
                self._exec_enabled,
                detail="用你当前的用户权限跑内置配方，不是沙箱；每次执行都会弹一次确认框"
                       "（完全授权模式（下一行）下不再弹框），确认只覆盖那一次；"
                       "每回合执行预算 120 秒。默认开启。"),
            self._row(
                TRUST_ROW_KEY, "免确认执行（完全授权）",
                # 收起态也要看得懂"开了会怎样"：这一行承担风险披露，不是普通偏好。
                # 「入口被限制在配方里」不等于「代码被关在工作区里」——后者是**假承诺**：
                # `py_run_file` 跑的是普通 Python（`recipes.PY_RUN_FILE` 的 side_effects
                # 写的就是"无上限：当前用户权限的任意代码"）。这里只承诺能承诺的那一半。
                "开启后不再问你，直接跑内置配方里的代码（当前用户权限）。默认关。",
                self._exec_trust,
                detail="入口文件与参数被限制在工作区；被运行的代码仍可能读写工作区外的"
                       "文件、联网、启动其他程序；不是沙箱，也不提权；免打扰期间也会执行；"
                       "每次执行都有记录可查；关了就是每条都问你。"),
            self._row(
                "chat_agent_tool_rounds", "工具轮数上限",
                "一次提问最多连续用几轮工具。默认 5。",
                self._rounds),
            self._row(
                "chat_agent_exec_status", "配方与执行状态",
                "只读查看 8 条内置配方、当前是否被禁用。",
                status_holder),
        ]))

        # ---- 卡二：位置 ---------------------------------------------------
        self._write_root = QLineEdit(self)
        self._write_root.setObjectName("assistantChatAgentWriteRoot")
        self._write_root.setPlaceholderText("默认：桌面")

        self._fs_roots = QLineEdit(self)
        self._fs_roots.setObjectName("assistantChatAgentFsRoots")
        self._fs_roots.setPlaceholderText("追加目录，分号分隔；留空即可")

        root.addWidget(self._card(GROUP_TITLES[1], [
            self._row(
                "chat_agent_write_root", "写入目录",
                # 生效时机要如实说（复审 P0-3 / 二轮 P0-A）：受控执行的工作区在**应用启动时
                # 固定**——单槽/预算/账本/latch/取消意图都是协调器实例内状态，换掉等于把它们
                # 一起清空，还会让旧引用指向一个没人管的协调器。所以这里写"下次启动后生效"，
                # 不假装已经生效。
                "默认就是桌面，可以换成别的文件夹；系统目录会被拒绝并回落到桌面。"
                "执行用的工作区在应用启动时定下来，改目录要重启应用才生效；"
                "写入工具按新目录在下一次提问生效。",
                self._write_root, stacked=True),
            self._row(
                "chat_agent_fs_roots", "额外可读目录",
                "桌面、文档、下载三个目录恒可读；这里可以再追加，分号分隔。默认空。",
                self._fs_roots, stacked=True),
        ]))

        # ---- 卡三：人设 ---------------------------------------------------
        self.persona_edit = QPlainTextEdit(self)
        self.persona_edit.setObjectName("assistantPersona")
        self.persona_edit.setFixedHeight(92)
        self.persona_edit.setPlaceholderText("留空 = 使用内置简版大肥鱼助手")
        self.persona_edit.setFrameShape(QFrame.Shape.NoFrame)

        log_row = QHBoxLayout()
        log_row.setContentsMargins(0, 0, 0, 0)
        # 复审："打开"在这一行有歧义（打开什么？），按钮自己把话说全
        self._task_log_btn = QPushButton("打开任务记录", self)
        self._task_log_btn.setObjectName("assistantTaskLogBtn")
        self._task_log_btn.setProperty("variant", "small")
        self._task_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._task_log_btn.setAutoDefault(False)
        self._task_log_btn.clicked.connect(self.task_log_requested.emit)
        log_row.addWidget(self._task_log_btn)
        log_row.addStretch(1)
        log_holder = QWidget(self)
        log_holder.setLayout(log_row)

        root.addWidget(self._card(GROUP_TITLES[2], [
            self._row(
                "assistant_persona", "助手人设",
                f"留空 = 内置简版大肥鱼助手。填了就用这段话当人设（最长 {PERSONA_MAX_CHARS} 字），"
                "只影响助手。",
                self.persona_edit, stacked=True),
            self._row(
                "chat_agent_timeline", "任务记录",
                "按天查看助手调用过哪些工具、结果如何。只读、只在本机，最多回看 7 天。",
                log_holder),
        ]))

        # ---- 卡四：记忆 ---------------------------------------------------
        # 记忆：**只读说明**（刻意不加控件、不加配置键——开关语义与 AI 对话完全相同，
        # 再放一个同名开关只会制造"两处开关各说一套"的老问题）。
        self.memory_note = QLabel(
            "记忆沿用对话的记忆开关（桌面设置 → AI 与对话 → 记忆），后台只记关于你的事实，"
            "不读也不写角色记忆。", self)
        self.memory_note.setObjectName("assistantMemoryNote")
        self.memory_note.setWordWrap(True)
        memory_holder = QWidget(self)
        memory_layout = QVBoxLayout(memory_holder)
        memory_layout.setContentsMargins(0, 0, 0, 0)
        memory_layout.addWidget(self.memory_note)

        root.addWidget(self._card(GROUP_TITLES[3], [
            self._row(
                "assistant_memory", "记忆",
                "后台整理的记忆只在助手自己的目录里。",
                memory_holder),
        ]))
        root.addStretch(1)

        # ---- 粘在抽屉底部的操作条 -----------------------------------------
        actions = QWidget(self)
        actions.setObjectName("assistant-settings-actions")
        actions_layout = QVBoxLayout(actions)
        actions_layout.setContentsMargins(16, 10, 16, 12)
        # 复审 P1-5：红字与保存栏原来只隔 8px，贴着按钮像按钮的注释；拉到 10px
        actions_layout.setSpacing(10)

        self.save_status = QLabel("", actions)
        self.save_status.setObjectName("assistantSettingsSaveStatus")
        self.save_status.setWordWrap(True)
        self.save_status.hide()
        actions_layout.addWidget(self.save_status)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        self.save_btn = QPushButton("保存", actions)
        self.save_btn.setObjectName("assistantSettingsSave")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self.save)
        self.revert_btn = QPushButton("撤销改动", actions)
        self.revert_btn.setObjectName("assistantSettingsRevert")
        self.revert_btn.setProperty("variant", "ghost")
        self.revert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.revert_btn.clicked.connect(self.revert)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.revert_btn)
        buttons.addStretch(1)
        actions_layout.addLayout(buttons)
        self.actions_bar = actions

        # 用户真的改了控件就立刻重算"还有没有未保存的改动"（`_syncing` 期间不算：
        # 那是抽屉自己在按配置重填）。授权档位那一行**不接**：它即时写盘，没有草稿态。
        for toggle in (self._tools, self._write_enabled, self._exec_enabled):
            toggle.toggled.connect(self._on_form_edited)
        self._rounds.valueChanged.connect(self._on_form_edited)
        self._write_root.textChanged.connect(self._on_form_edited)
        self._fs_roots.textChanged.connect(self._on_form_edited)
        self.persona_edit.textChanged.connect(self._on_form_edited)

    # ------------------------------------------------------------ 读写
    def hint_for(self, key: str) -> str:
        """用户能看到的**全部**说明：收起态那一行 + 「了解更多」里的细节。"""
        return self._hints.get(str(key), "")

    def short_hint_for(self, key: str) -> str:
        """收起态那一行（视觉上的行高与密度按它算）。"""
        return self._short_hints.get(str(key), "")

    def detail_for(self, key: str) -> str:
        """「了解更多」展开里的细节（空串 = 这一行没有展开区）。"""
        return self._details.get(str(key), "")

    def detail_toggle_for(self, key: str):
        """(「了解更多」按钮, 细节标签)：自审/测试用；没有展开区时是 None。"""
        return self._detail_toggles.get(f"settingRow_{key}")

    def section_titles(self) -> list[str]:
        """四张卡的标题（行为测试与视觉自审读分组）。"""
        return [card.title() for card in self.sections]

    # ---- 草稿（复审 P1-3） ------------------------------------------------
    def _form_values(self) -> dict[str, object]:
        """控件此刻的值，按 `save()` 的同一套归一化——Dirty 与"会写进去的东西"逐字段对齐。"""
        return {
            "chat_agent_tools": self._tools.isChecked(),
            "chat_agent_tool_rounds": int(self._rounds.value()),
            "chat_agent_fs_roots": self._fs_roots.text().strip(),
            "chat_agent_write_enabled": self._write_enabled.isChecked(),
            "chat_agent_write_root": self._write_root.text().strip(),
            "chat_agent_exec": self._exec_enabled.isChecked(),
            "assistant_persona": self.persona_edit.toPlainText().strip()[:PERSONA_MAX_CHARS],
        }

    def _apply_form_values(self, values) -> None:
        """把一批值填回控件（不碰基线、不碰配置）：暂存草稿回填走这里。"""
        self._syncing = True
        try:
            if "chat_agent_tools" in values:
                self._tools.setChecked(bool(values["chat_agent_tools"]))
            if "chat_agent_tool_rounds" in values:
                try:
                    rounds = int(values["chat_agent_tool_rounds"])
                except (TypeError, ValueError):
                    rounds = 5
                self._rounds.setValue(max(1, min(8, rounds)))
            if "chat_agent_fs_roots" in values:
                self._fs_roots.setText(str(values["chat_agent_fs_roots"] or ""))
            if "chat_agent_write_enabled" in values:
                self._write_enabled.setChecked(bool(values["chat_agent_write_enabled"]))
            if "chat_agent_write_root" in values:
                self._write_root.setText(str(values["chat_agent_write_root"] or ""))
            if "chat_agent_exec" in values:
                self._exec_enabled.setChecked(bool(values["chat_agent_exec"]))
            if "assistant_persona" in values:
                self.persona_edit.setPlainText(
                    str(values["assistant_persona"] or "")[:PERSONA_MAX_CHARS])
        finally:
            self._syncing = False

    def _changed_values(self) -> dict[str, object]:
        """**偏离基线**的那几个字段（值等于基线的字段 = 用户没改过）。

        字段级口径（复审 P1-3 第二轮）：Dirty、暂存、保存三处共用这一份，谁都不再拿
        "整份表单"当单位——整份表单会把别的入口刚写进磁盘的值按旧表单顶回去。
        """
        baseline = self._baseline
        return {key: value for key, value in self._form_values().items()
                if key not in baseline or baseline[key] != value}

    def is_dirty(self) -> bool:
        """控件里有没有还没保存的改动（有字段偏离基线才叫脏；改回原样就不算）。"""
        return bool(self._changed_values())

    def pending_draft(self) -> dict | None:
        """还没保存的草稿（没有改动时 None）：改动过的字段 + 算差异用的原编辑基线。"""
        changes = self._changed_values()
        if not changes:
            return None
        return {DRAFT_VALUES: changes, DRAFT_BASELINE: dict(self._baseline)}

    def sync_pending(self) -> None:
        """按控件当前值重算状态行并广播（收起抽屉 / 切页 / 打开抽屉都调它）。"""
        self._render_status()

    def activate(self) -> None:
        """抽屉被打开时调用：**不重填表单**。

        复审 P1-3 的根因就在这一条：以前打开抽屉无条件 `refresh()`——它按配置重填控件，
        用户"改人设 → 收起 → 再打开"的改动当场消失，而且一句话都不说。没有草稿时回读
        是安全的（外部改过配置就跟着更新），有草稿时只对齐没有草稿态的那一行。
        """
        if self.is_dirty():
            self.refresh_trust_toggle()
            self._render_status()
            return
        self.refresh()

    def stash_pending(self) -> None:
        """关窗前把"还没保存的改动"交出去（面板销毁时控件跟着走，草稿不能跟着死）。"""
        draft = self.pending_draft()
        if draft:
            stash_draft(self.config, draft[DRAFT_VALUES], baseline=draft[DRAFT_BASELINE])

    def _restore_stashed_draft(self) -> None:
        """接住上一次关窗留下的草稿（本次运行内）：只回填**用户改过的那几项**。

        其余字段保持 `refresh()` 刚读到的当前配置——这是字段级合并的全部意义：草稿里
        没有的字段不是"旧表单的旧值"，而是"用户没碰过，跟着别人改"。
        """
        draft = take_draft(self.config)
        if not isinstance(draft, dict):
            return
        stashed = draft.get(DRAFT_VALUES)
        if not isinstance(stashed, dict) or not stashed:
            return
        original = draft.get(DRAFT_BASELINE)
        original = original if isinstance(original, dict) else {}
        changes = {key: value for key, value in stashed.items()
                   if key in FORM_KEYS and original.get(key) != value}
        if not changes:
            return
        self._apply_form_values(changes)
        if self.is_dirty():
            self._unsaved_reason = RESTORED_COPY
        self._render_status()

    def _render_status(self) -> None:
        """状态行 = 表单失败原因（优先）或"有未保存的改动" + 授权行自己的失败原因。

        两段各管各的（复审 P1-3）：授权行写盘成功不许把别的行的未保存状态一起抹掉。
        """
        parts: list[str] = []
        if self._unsaved_reason:
            parts.append(self._unsaved_reason)
        elif self.is_dirty():
            parts.append(PENDING_COPY)
        if self._trust_reason:
            parts.append(self._trust_reason)
        text = "\n".join(parts)
        self.save_status.setText(text)
        self.save_status.setVisible(bool(text))
        self.unsaved_changed.emit(self.is_dirty())

    def _on_form_edited(self, *_args) -> None:
        """用户真的改了控件（重填期间不算）：立刻重算并广播。"""
        if self._syncing:
            return
        self._render_status()

    def refresh_trust_toggle(self) -> None:
        """授权档位那一行的开关（它**没有草稿态**：永远跟着**已提交值**走）。

        `setChecked` 不发 `clicked`，所以这里不会弹二次确认。
        """
        self._exec_trust.setChecked(self._trust_mode() == "always")

    def refresh(self) -> None:
        """按配置重填控件并重设基线。**只有** 构造 / 保存成功 / 撤销改动 / 无草稿时打开
        抽屉 走这里——有草稿时重填等于替用户撤销改动（见 `activate()`）。
        """
        cfg = self.config
        self._syncing = True
        try:
            self._tools.setChecked(bool(cfg.get("chat_agent_tools", True)))
            try:
                rounds = int(cfg.get("chat_agent_tool_rounds", 5) or 5)
            except (TypeError, ValueError):
                rounds = 5
            self._rounds.setValue(max(1, min(8, rounds)))
            self._fs_roots.setText(str(cfg.get("chat_agent_fs_roots", "") or ""))
            self._write_enabled.setChecked(bool(cfg.get("chat_agent_write_enabled", True)))
            self._write_root.setText(str(cfg.get("chat_agent_write_root", "") or ""))
            self._exec_enabled.setChecked(bool(cfg.get("chat_agent_exec", True)))
            self.persona_edit.setPlainText(
                str(cfg.get("assistant_persona", "") or "")[:PERSONA_MAX_CHARS])
        finally:
            self._syncing = False
        self.refresh_trust_toggle()
        self._baseline = self._form_values()
        self._render_status()

    def save(self) -> bool:
        """写回配置并落盘（返回是否成功）。**失败不报成功**。

        只提交**偏离基线**的字段（复审 P1-3 第二轮）：没改动的行不 `set`，因此也不进
        `Config.save()` 的本地差异，磁盘上那份就按别的入口写下的新值保留下来。整份提交
        会顺手把用户没碰过的行按旧表单顶回去（人设草稿把别人关掉的执行开关又打开）。
        """
        cfg = self.config
        values = self._changed_values()
        try:
            for key, value in values.items():
                cfg.set(key, value)
            ok = bool(cfg.save())
        except Exception as exc:  # noqa: BLE001 - 保存失败要如实上报，不吞
            logging.getLogger(__name__).exception("助手设置保存失败")
            self._report_unsaved(
                f"未保存：写配置时出错（{type(exc).__name__}），改动重启后会丢失。")
            return False
        if not ok:
            self._report_unsaved(
                "未保存：配置没能写到磁盘（磁盘空间或权限），改动重启后会丢失。")
            return False
        self._unsaved_reason = ""
        # 这一批已经整份落盘（连同授权行那一行的内存值），旧的那条授权失败说明没有对象了
        self._trust_reason = ""
        # 已落盘 = 没有草稿了：关窗暂存也要一起作废（否则下一次打开的抽屉会复活它）
        clear_draft(cfg)
        self.refresh()
        self.settings_saved.emit()
        return True

    # ------------------------------------------------------------ 授权档位（即时写盘）
    def _trust_mode(self) -> str:
        """当前档位：读**已经提交**的那一份（`persisted_get`，与 broker/徽标同一份真值）。

        复审 P1（astra）：回显以前读 `config.get`（内存）。主配置还有未保存草稿时
        `reload()` 跳过整份重读，内存里留着外部入口已经撤掉的 `always`，于是开关显示
        "开"而运行态（broker 与徽标）已经是 `confirm`——方向安全，但界面在撒谎。
        没有 `persisted_get` 的配置对象由 `trust_mode_persisted` 自己回落。
        """
        from ..chat.exec_trust import trust_mode_persisted

        return trust_mode_persisted(self.config)

    def _ask_trust_confirm(self) -> bool:
        """开启方向的二次确认（取消/Esc/关窗 → False，config 一个字不写）。"""
        dialog = trust_confirm_dialog(self)
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def _on_exec_trust_clicked(self, checked: bool) -> None:
        """用户**真点击**才进来（`setChecked()` 不触发 `clicked`）。"""
        want = bool(checked)
        if want and not self._ask_trust_confirm():
            self._exec_trust.setChecked(False)  # 取消：开关回关，磁盘不动
            return
        self._apply_exec_trust(want)

    def _apply_exec_trust(self, always: bool) -> None:
        """当场 `set` + `save`（这一行不等抽屉底部的「保存」），**先落盘、后生效**。

        为什么必须即时：档位是「抽屉显示 / 磁盘 / 面板徽标」三处都要一致的东西，
        跟着批量保存走就会出现"抽屉显示开、磁盘是关、徽标不亮"的自相矛盾界面。

        为什么"生效"在落盘之后（复审 P0-1）：`set()` 改的是**共享内存**，写盘要等目录锁、
        还可能失败；而授权档位是运行态输入（确认面每次 `ask()` 现读）。若运行态跟着内存
        走，那么「set 完成 → 还在等锁」这一段窗口里 worker 已经能免确认执行了，失败时再
        "回滚"只是把窗口关掉而已——那不是事务。所以运行态读的是**已经落盘的那一份**
        （`pet.chat.exec_trust.trust_active` → `Config.persisted_get`）：这里 `set` 之后、
        `save()` 还没回来的整段时间里，执行仍按旧档位；写失败时**全程**仍是逐条确认。

        写不进去就回退开关**并回退内存值**（否则下次启动仍是逐条确认，而界面说了开），
        提示语按**退回后的真实档位**生成（关闭失败时真实状态仍是免确认执行）。

        **回显读已提交值，不读入参（复审三审 P1-1）**：`save()` 返回 True 只说明"这次
        提交没报错"，不说明"用户点的那一档真的成了盘上那一档"。以前这里按入参
        `setChecked(bool(always))`，于是出现界面显示开、磁盘与 broker 都是关的自相矛盾。
        现在和 `refresh_trust_toggle()` 同一条口径：显示的就是 `persisted_get` 那一份。
        """
        from ..chat.exec_trust import TRUST_ALWAYS, TRUST_CONFIRM

        previous = self._trust_mode()
        # 回滚要退回**操作前**的样子，所以操作前的待写意图必须先快照下来：哪些写意图是
        # 这次操作新加的（撤掉），哪些本来就在（原样留着）。
        intent = _capture_write_intent(self.config, TRUST_ROW_KEY)
        target = TRUST_ALWAYS if always else TRUST_CONFIRM
        try:
            self.config.set(TRUST_ROW_KEY, target)
            ok = bool(self.config.save())
        except Exception as exc:  # noqa: BLE001 - 保存失败要如实上报，不吞
            logging.getLogger(__name__).exception("免确认执行档位保存失败")
            restored = self._rollback_exec_trust(previous, intent)
            self._report_trust_failure(self._trust_failure_copy(
                restored, f"未保存：写配置时出错（{type(exc).__name__}）"))
            return
        if not ok:
            restored = self._rollback_exec_trust(previous, intent)
            self._report_trust_failure(self._trust_failure_copy(
                restored, "未保存：配置没能写到磁盘（磁盘空间或权限）"))
            return
        # 只收**自己**那条反馈（复审 P1-3）：别的行还没保存的草稿与提示照旧留着——
        # 以前这里清整个 `_unsaved_reason`，用户会以为"都存好了"。
        self._trust_reason = ""
        self.refresh_trust_toggle()
        self._render_status()
        self.settings_saved.emit()

    def _report_trust_failure(self, reason: str) -> None:
        """授权行自己的失败说明（与表单那条互不覆盖）。"""
        self._trust_reason = str(reason)
        self._render_status()

    @staticmethod
    def _trust_failure_copy(restored: str, reason: str) -> str:
        """按**恢复后的真实档位**说人话：不许固定说"已回退到逐条确认"（复审 P1-1）。

        从 `always` 关回失败时，磁盘上仍是那个授权——用户下一次执行真的不会再被问。
        这时候说"已回退到逐条确认"是把风险说小。
        """
        from ..chat.exec_trust import TRUST_ALWAYS

        if restored == TRUST_ALWAYS:
            return f"{reason}；关闭未成功，现在仍在免确认执行（下次执行不会弹确认框）。"
        return f"{reason}；开关已回退到逐条确认。"

    def _rollback_exec_trust(self, previous: str, intent=None) -> str:
        """开关与内存值一起回退，返回**真实生效**的档位。

        真值口径是运行态（`trust_active`：已经落盘的那一份），不是"我以为回退到了什么"：
        回退本身也可能失败，那时磁盘上仍是原来的授权，界面必须显示"仍在免确认执行"。

        **回滚不是一次提交**（astra 四审阻断项）：这里走"只改内存、不登记写意图"的入口，
        并且把 `_explicit_keys` / 路由层 pending 按操作前的快照还原。以前它用 `set()`，
        失败回滚于是留下一条"要点名写授权键"的意图，下一次**无关**保存（哪怕只存人设）
        就会把磁盘强覆盖回旧档位，而且没有确认框。

        **回填的是操作前的内存原值**（astra 五审）：快照里带着内存原本那一份，配置层据此
        还原；`previous` 只作为"没有快照可依"时的兜底值。拿已提交档位回填会在内存里留下
        相对编辑基线的普通差异，下一次无关保存照样把它写出去——同一个洞的另一条路。
        """
        from ..chat.exec_trust import TRUST_ALWAYS, TRUST_CONFIRM, trust_active

        try:
            _restore_without_intent(self.config, TRUST_ROW_KEY, previous, intent)
        except Exception:  # noqa: BLE001 - 回退失败也要让开关显示真实方向
            logging.getLogger(__name__).exception("回退免确认执行档位失败（按真实档位显示）")
        restored = TRUST_ALWAYS if trust_active(self.config) else TRUST_CONFIRM
        self._exec_trust.setChecked(restored == TRUST_ALWAYS)
        return restored

    def revert(self) -> None:
        """「撤销改动」：放弃内存草稿、回读磁盘/配置快照，并清掉未保存提示。

        这是**用户显式放弃**，所以两条反馈都清：表单那条，以及授权行那条（那一行的开关
        已经退回它自己的真实档位，旧失败原因留着只会跟当前显示打架）。关窗暂存也一起
        作废——撤销之后不该再被下一次打开的抽屉复活。
        """
        self._unsaved_reason = ""
        self._trust_reason = ""
        clear_draft(self.config)
        discard = getattr(self.config, "discard_unsaved_drafts", None)
        if callable(discard):
            discard()
        self.refresh()

    def _report_unsaved(self, reason: str) -> None:
        """把"没保存成功"写进 UI；同时清掉控件上的"已同步"错觉（不回读配置）。"""
        self._unsaved_reason = str(reason)
        self._render_status()

    # ------------------------------------------------------------ 摘要
    def persona_preview(self) -> str:
        """当前生效人设（空 → 内置简版）：抽屉里展示用。"""
        return resolve_persona(self.persona_edit.toPlainText())


__all__ = [
    "AssistantSettingsDrawer",
    "FORM_KEYS",
    "GROUP_TITLES",
    "PENDING_COPY",
    "PERMISSION_KEYS",
    "RESTORED_COPY",
    "clear_draft",
    "draft_key",
    "has_stashed_draft",
    "stash_draft",
    "take_draft",
]
