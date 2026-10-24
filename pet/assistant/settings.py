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

#: 授权档位键与它的两档取值（与 `pet/config.py::EXEC_TRUST_MODES` /
#: `pet/chat/exec_trust.py::TRUST_MODES` 同值；`tests/test_exec_trust.py` 三处对账）。
TRUST_ROW_KEY = "chat_agent_exec_trust_mode"


def trust_confirm_dialog(parent=None) -> QDialog:
    """开启「免确认执行」前的二次确认框（默认按钮与焦点都是「暂时不用」，Esc 同）。

    这是把「每条都问」改成「不问」的那一下，所以默认方向必须是**不放开**：默认按钮、
    初始焦点、Esc 三者都落在「暂时不用」上；「开启免确认执行」要点得到，但不是默认
    （键盘误触 Enter 不会打开它）。正文逐条写清真实边界——能跑的仍然只有内置配方、
    不是沙箱、免打扰期间也会执行、每次都有记录、随时可关回逐条确认。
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
        "① 能跑的仍然只有内置的那几条配方，没有自由命令，也不能拼别的命令。\n"
        "② 仍然只在你设定的目录里、用你当前的用户权限运行；不是沙箱，也不会提权。\n"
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
    """

    ROUNDS = (3, 5, 8, 12)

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
        self._value = rounds
        for candidate, button in self._buttons.items():
            button.setChecked(candidate == rounds)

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


class _Card(QFrame):
    """一张设置卡：12px 主蓝组标题 + 若干行（行之间由 SettingRow 自己的留白分开）。"""

    def __init__(self, title: str, rows: list[QWidget], parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-settings-card")
        self._title = str(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 8)
        layout.setSpacing(0)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-card-title")
        self.title_label.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        layout.addWidget(self.title_label)
        layout.addSpacing(6)
        self.rows = list(rows)
        for row in self.rows:
            layout.addWidget(row)
        layout.addSpacing(6)

    def title(self) -> str:
        return self._title


class AssistantSettingsDrawer(QFrame):
    """助手设置（右侧抽屉的一页；非模态、可反复打开）。"""

    #: 保存成功（面板据此刷新顶部摘要）
    settings_saved = Signal()
    #: 请求打开「可用配方与执行状态」/「任务记录」（面板负责弹窗/切页）
    exec_status_requested = Signal()
    task_log_requested = Signal()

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
        #: 还没成功落盘的改动说明（空串 = 没有未保存状态）。`refresh()` 不许清它。
        self._unsaved_reason = ""
        self._build()
        self.refresh()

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
        """在标题行右侧挂一枚「了解更多」，展开后显示原来的整段说明。"""
        toggle = QPushButton("了解更多", row)
        toggle.setObjectName("settingMore")
        toggle.setFlat(True)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setAutoDefault(False)
        toggle.setAccessibleName(f"展开「{row.label.text()}」的详细说明")
        label = QLabel(detail, row)
        label.setObjectName("settingDetail")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.hide()

        def _toggle() -> None:
            shown = label.isHidden()
            label.setVisible(shown)
            toggle.setText("收起" if shown else "了解更多")
            row.updateGeometry()

        toggle.clicked.connect(_toggle)

        title_line = self._layout_holding(row, row.label)
        if title_line is not None:
            title_line.insertWidget(title_line.indexOf(row.label) + 1, toggle)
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
                "开启后不再问你，直接跑内置配方。默认关。",
                self._exec_trust,
                detail="能跑的仍然只有那几条内置配方；仍然只在你设的目录里、用你当前的"
                       "用户权限跑，不是沙箱；免打扰期间也会执行；每次执行都有记录可查；"
                       "关了就是每条都问你。"),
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
                "默认就是桌面，可以换成别的文件夹；系统目录会被拒绝并回落到桌面。",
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

    def refresh(self) -> None:
        cfg = self.config
        # 未保存的提示**不因回读而消失**：重开抽屉/切页都会走到这里，而这时内存 cfg 里
        # 仍是那份没写进磁盘的草稿——清掉提示等于告诉用户"存好了"。
        if self._unsaved_reason:
            self.save_status.setText(self._unsaved_reason)
            self.save_status.show()
        else:
            self.save_status.setText("")
            self.save_status.hide()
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
        # 档位与磁盘一致（`setChecked` 不发 `clicked`，所以这里不会弹二次确认）
        self._exec_trust.setChecked(self._trust_mode() == "always")
        self.persona_edit.setPlainText(
            str(cfg.get("assistant_persona", "") or "")[:PERSONA_MAX_CHARS])

    def save(self) -> bool:
        """写回配置并落盘（返回是否成功）。**失败不报成功**。"""
        cfg = self.config
        values = {
            "chat_agent_tools": self._tools.isChecked(),
            "chat_agent_tool_rounds": int(self._rounds.value()),
            "chat_agent_fs_roots": self._fs_roots.text().strip(),
            "chat_agent_write_enabled": self._write_enabled.isChecked(),
            "chat_agent_write_root": self._write_root.text().strip(),
            "chat_agent_exec": self._exec_enabled.isChecked(),
            "assistant_persona": self.persona_edit.toPlainText().strip()[:PERSONA_MAX_CHARS],
        }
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
        self.save_status.hide()
        self.refresh()
        self.settings_saved.emit()
        return True

    # ------------------------------------------------------------ 授权档位（即时写盘）
    def _trust_mode(self) -> str:
        """当前档位（盘/内存的同一份真值；读不出来按 `confirm`）。"""
        from ..chat.exec_trust import trust_mode_for

        return trust_mode_for(self.config)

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
        """当场 `set` + `save`（这一行不等抽屉底部的「保存」）。

        为什么必须即时：档位是「抽屉显示 / 磁盘 / 面板徽标」三处都要一致的东西，
        跟着批量保存走就会出现"抽屉显示开、磁盘是关、徽标不亮"的自相矛盾界面。
        写不进去就回退开关**并回退内存值**（否则下次启动仍是逐条确认，而界面说了开），
        未保存的原因复用 `_report_unsaved`。
        """
        from ..chat.exec_trust import TRUST_ALWAYS

        previous = self._trust_mode()
        try:
            self.config.set(TRUST_ROW_KEY, TRUST_ALWAYS if always else "confirm")
            ok = bool(self.config.save())
        except Exception as exc:  # noqa: BLE001 - 保存失败要如实上报，不吞
            logging.getLogger(__name__).exception("免确认执行档位保存失败")
            self._rollback_exec_trust(previous)
            self._report_unsaved(
                f"未保存：写配置时出错（{type(exc).__name__}），开关已回退到逐条确认。")
            return
        if not ok:
            self._rollback_exec_trust(previous)
            self._report_unsaved(
                "未保存：配置没能写到磁盘（磁盘空间或权限），开关已回退到逐条确认。")
            return
        self._unsaved_reason = ""
        self.save_status.hide()
        self._exec_trust.setChecked(bool(always))
        self.settings_saved.emit()

    def _rollback_exec_trust(self, previous: str) -> None:
        """开关与内存值一起回退（内存里留着 always 会让下次启动的界面说反）。"""
        from ..chat.exec_trust import TRUST_ALWAYS

        try:
            self.config.set(TRUST_ROW_KEY, previous)
        except Exception:  # noqa: BLE001 - 回退失败也要让开关显示真实方向
            logging.getLogger(__name__).exception("回退免确认执行档位失败（按逐条确认显示）")
        self._exec_trust.setChecked(previous == TRUST_ALWAYS)

    def revert(self) -> None:
        """「撤销改动」：放弃内存草稿、回读磁盘/配置快照，并清掉未保存提示。"""
        self._unsaved_reason = ""
        discard = getattr(self.config, "discard_unsaved_drafts", None)
        if callable(discard):
            discard()
        self.refresh()

    def _report_unsaved(self, reason: str) -> None:
        """把"没保存成功"写进 UI；同时清掉控件上的"已同步"错觉（不回读配置）。"""
        self._unsaved_reason = str(reason)
        self.save_status.setText(self._unsaved_reason)
        self.save_status.show()

    # ------------------------------------------------------------ 摘要
    def persona_preview(self) -> str:
        """当前生效人设（空 → 内置简版）：抽屉里展示用。"""
        return resolve_persona(self.persona_edit.toPlainText())


__all__ = ["AssistantSettingsDrawer", "GROUP_TITLES", "PERMISSION_KEYS"]
