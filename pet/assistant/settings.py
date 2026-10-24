# -*- coding: utf-8 -*-
"""助手设置抽屉（第三版：四张白卡，不是一堵字墙）。

用户对上一版的评价是"设置页太丑太违和"——第二版用的是"细线分区 + 行贴左基线"的编辑式
排版，和蓝白工作台不搭。这一版回到**卡片**：背景冰蓝、四张白卡（圆角 16），每张一个
12px 主蓝小标题 + 行；行标题 13/600、说明 12px 灰、控件右对齐或整宽；保存/撤销**粘在
抽屉底部**，不随内容滚走。

顺序（按"先开总闸、再管位置、人设、记忆"）：
    能力（允许助手干活 / 允许写文件 / 允许执行命令 / 工具轮数 / 配方与状态）
    → 位置（写入目录 / 额外可读目录）
    → 人设（助手人设 / 任务记录）
    → 记忆（只读说明）

**真实副作用一句不省**：写文件的源侧删除与目标范围、执行每次都要确认、默认值都写在
说明里（`docs/SETTINGS-CHANGE-GATES.md` 的准入要求，`tests/test_agent_write.py` 钉住）。
保存语义不变：改动先落在控件上，点「保存」才写 `Config` 并落盘；保存失败的原因留在抽屉
里可见。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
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

#: 抽屉里承认的六项权限键（+ 两个只读入口）。键名是 chat_ 前缀：历史命名债。
PERMISSION_KEYS = (
    "chat_agent_tools",
    "chat_agent_tool_rounds",
    "chat_agent_fs_roots",
    "chat_agent_write_enabled",
    "chat_agent_write_root",
    "chat_agent_exec",
)

#: 四张卡的标题（视觉与内容的同一份分组真值）。
GROUP_TITLES = ("能力", "位置", "人设", "记忆")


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
             control: QWidget, *, stacked: bool = False) -> SettingRow:
        """造一行（登记控件与说明），由调用方放进某一张卡。"""
        self.rows[key] = control
        self._hints[key] = hint
        row = SettingRow(key, title, hint, control, self, stacked=stacked)
        row.setObjectName(f"settingRow_{key}")
        # 卡片自己带 16px 内边距，行不再重复缩进（SettingRow 默认 16 是给无卡片版面用的）
        layout = row.layout()
        if layout is not None:
            layout.setContentsMargins(0, 9, 0, 9)
        return row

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
                "开关一开，它就能读写工作区、跑命令、建定时任务；关掉只剩聊天与联网。默认开启。",
                self._tools),
            self._row(
                "chat_agent_write_enabled", "允许写文件",
                # 真实副作用一句不省：源侧删除 + 目标范围是 SETTINGS-CHANGE-GATES 的
                # 准入要求（tests/test_agent_write.py 钉住），压缩文案不许把它压掉。
                "新建/改写工作区里的文本文件（有备份、能撤销）；移动会把源文件真正移走，"
                "目标只能是工作区。默认开启。",
                self._write_enabled),
            self._row(
                "chat_agent_exec", "允许执行命令",
                "用你当前的用户权限跑内置配方，不是沙箱；每次执行都会弹一次确认框，"
                "确认只覆盖那一次。默认开启。",
                self._exec_enabled),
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
        self._task_log_btn = QPushButton("打开", self)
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
        actions_layout.setSpacing(8)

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
        return self._hints.get(str(key), "")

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
