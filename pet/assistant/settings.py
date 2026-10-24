# -*- coding: utf-8 -*-
"""助手设置抽屉（S5-2 + 视觉第二版）：执行与文件 / 助手身份 / 记忆。

**为什么这些行在助手这里、不在 AI 设置里**（4.5 产品裁决）：AI 对话不再是 Agent
工具消费者，它那六个 `chat_agent_*` 开关留着只会让用户改一处、两处都不生效。
搬过来之后键名不变（历史命名债：键名带 `chat_` 前缀，4.5 内不改名，插件化阶段
再统一迁移），读取点仍在 `pet/chat/agent_tools.build_agent_runtime`。

**行怎么写**（4.5.0 UX 返工，用户："抽屉别再是一堵字墙"）：

- 按 `docs/SETTINGS-CHANGE-GATES.md` 的准入要求，每行仍要说清"它是什么、默认值"，
  但只留**一句话到两句话**；「全局设置 / 不随角色变化」这类重复大字墙整段删掉；
- **视觉第二版改的是分区方式**：不再是三张一样的白卡，改成三组**细线分区**
  （执行与文件 / 助手身份 / 记忆）——行贴着同一条左基线，组与组之间只有一条发丝线。
  分组是内容的分组，不是三个同款盒子；
- 真实副作用一个字都不省：写入会备份、能撤销；移动会把源文件真正移走；执行用的是
  当前用户权限、**每次都要过一次确认框**。默认值也都写明白（写/执行为开，工作区
  默认桌面）。

保存语义：抽屉里的改动先落在控件上，点「保存」才写 `Config` 并落盘——与设置页
"保存才生效"同一条纪律，不做即时写入。保存失败时那条「未保存」提示会一直留在抽屉里
（收起再打开也在，因为内存 `Config` 已被 `set()` 改过、磁盘还是旧值），直到保存成功
或用户点「撤销改动」（后者放弃内存草稿并回读磁盘快照）。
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
    BrowserSpinBox,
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

#: 分组标题（复审 P1 的阅读顺序：总开关 → 文件 → 命令 → 助手身份 → 记忆）。
GROUP_TITLES = ("总开关", "文件", "命令", "助手身份", "记忆")


class _AccentToggle(ToggleSwitch):
    """开关用本面板的强调色（共享 `ToggleSwitch` 的选中色是设置页那支系统蓝）。

    只覆盖 paintEvent 的配色：几何（38×22）、点击行为、`isChecked()`、可访问性
    与共享控件逐位一致，设置页里的开关一个像素都不动。
    """

    def __init__(self, parent=None, *, color: str | None = None) -> None:
        super().__init__(parent)
        self._on = QColor(color or theme.DEFAULT_ACCENT)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        checked = self.isChecked()
        track = self._on if checked else QColor(theme.HAIRLINE)
        if checked and not self.isEnabled():
            track = QColor(theme.INK_FAINT)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(QRectF(0, 1, 38, 20), 10, 10)
        knob_x = 19.0 if checked else 2.0
        painter.setBrush(QColor("#FFFFFF"))
        painter.setPen(QPen(QColor(theme.HAIRLINE), 0.5))
        painter.drawEllipse(QRectF(knob_x, 2, 18, 18))
        painter.end()


class _Group(QWidget):
    """一组设置：小标题 + 一条发丝线 + 若干行（**不是**一张卡片）。"""

    def __init__(self, title: str, rows: list[QWidget], parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-group")
        self._title = str(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-group-title")
        self.title_label.setFont(
            theme.letter_spaced_font(9, 1.6, QFont.Weight.Medium))
        layout.addWidget(self.title_label)
        layout.addSpacing(9)
        rule = QFrame(self)
        rule.setObjectName("assistant-group-rule")
        rule.setFixedHeight(1)
        layout.addWidget(rule)
        layout.addSpacing(2)
        self.rows = list(rows)
        for row in self.rows:
            layout.addWidget(row)
        layout.addSpacing(22)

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
        #: 三组（执行与文件 / 助手身份 / 记忆）——分组是视觉契约的一部分
        self.sections: list[_Group] = []
        #: 还没成功落盘的改动说明（空串 = 没有未保存状态）。`refresh()` 不许清它：
        #: 面板每次重开抽屉都会 refresh，而 `Config.set()` 已经改过**内存**，磁盘
        #: 仍是旧值——回读只是让控件对齐那份草稿，不构成"已经存好了"。
        self._unsaved_reason = ""
        self._build()
        self.refresh()

    # ------------------------------------------------------------ 构建
    def _row(self, key: str, title: str, hint: str,
             control: QWidget, *, stacked: bool = False) -> SettingRow:
        """造一行（登记控件与说明），由调用方放进某一组。"""
        self.rows[key] = control
        self._hints[key] = hint
        row = SettingRow(key, title, hint, control, self, stacked=stacked)
        row.setObjectName(f"settingRow_{key}")
        # 行贴着同一条左基线：SettingRow 默认带 16px 内缩（那是给卡片内边距用的），
        # 这一版没有卡片面，留着会平白多出一层缩进。
        layout = row.layout()
        if layout is not None:
            layout.setContentsMargins(0, 9, 0, 9)
        return row

    def _group(self, title: str, rows: list[QWidget]) -> _Group:
        group = _Group(title, rows, self)
        self.sections.append(group)
        return group

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 16, 20)
        root.setSpacing(0)

        # ---- 组一：执行与文件 ---------------------------------------------
        self._tools = _AccentToggle(self, color=self._accent)
        self._tools.setObjectName("assistantChatAgentTools")

        # 既有的 BrowserSpinBox：共享字段几何、聚焦样式与自绘箭头（不自造字段）
        self._rounds = BrowserSpinBox(self)
        self._rounds.setObjectName("assistantChatAgentRounds")
        self._rounds.setRange(1, 8)

        self._exec_enabled = _AccentToggle(self, color=self._accent)
        self._exec_enabled.setObjectName("assistantChatAgentExec")

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        self._exec_status_btn = QPushButton("查看配方与状态", self)
        self._exec_status_btn.setObjectName("assistantExecStatusBtn")
        self._exec_status_btn.setProperty("variant", "ghost")
        self._exec_status_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._exec_status_btn.setAutoDefault(False)
        self._exec_status_btn.clicked.connect(self.exec_status_requested.emit)
        status_row.addWidget(self._exec_status_btn)
        status_row.addStretch(1)
        status_holder = QWidget(self)
        status_holder.setLayout(status_row)

        self._write_enabled = _AccentToggle(self, color=self._accent)
        self._write_enabled.setObjectName("assistantChatAgentWrite")

        self._write_root = QLineEdit(self)
        self._write_root.setObjectName("assistantChatAgentWriteRoot")
        self._write_root.setPlaceholderText("默认：桌面")

        self._fs_roots = QLineEdit(self)
        self._fs_roots.setObjectName("assistantChatAgentFsRoots")
        self._fs_roots.setPlaceholderText("追加目录，分号分隔；留空即可")

        # 顺序按"先开总闸、再管文件、最后管命令"来排（复审 P1）：用户改设置时先回答
        # "它能干什么"，再回答"能在哪儿干、怎么干"。
        root.addWidget(self._group(GROUP_TITLES[0], [
            self._row(
                "chat_agent_tools", "允许助手干活",
                "开关一开，它就能读写工作区、跑命令、建定时任务；关掉只剩聊天与联网。默认开启。",
                self._tools),
        ]))

        root.addWidget(self._group(GROUP_TITLES[1], [
            self._row(
                "chat_agent_write_root", "写入目录",
                "默认就是桌面，可以换成别的文件夹；系统目录会被拒绝并回落到桌面。",
                self._write_root, stacked=True),
            self._row(
                "chat_agent_fs_roots", "额外可读目录",
                "桌面、文档、下载三个目录恒可读；这里可以再追加，分号分隔。默认空。",
                self._fs_roots, stacked=True),
            self._row(
                "chat_agent_write_enabled", "允许写文件",
                # 真实副作用一句不省：源侧删除 + 目标范围是 SETTINGS-CHANGE-GATES 的
                # 准入要求（tests/test_agent_write.py 钉住），压缩文案不许把它压掉。
                "新建/改写工作区里的文本文件（有备份、能撤销）；移动会把源文件真正移走，"
                "目标只能是工作区。默认开启。",
                self._write_enabled),
        ]))

        root.addWidget(self._group(GROUP_TITLES[2], [
            self._row(
                "chat_agent_exec", "允许执行命令",
                "用你当前的用户权限跑内置配方，不是沙箱；每次执行都会弹一次确认框，"
                "确认只覆盖那一次。默认开启。",
                self._exec_enabled),
            self._row(
                "chat_agent_exec_status", "配方与执行状态",
                "只读查看 8 条内置配方、当前是否被禁用。",
                status_holder),
            self._row(
                "chat_agent_tool_rounds", "工具轮数上限",
                "一次提问最多连续用几轮工具。默认 5。",
                self._rounds),
        ]))

        # ---- 组二：助手身份 -------------------------------------------------
        self.persona_edit = QPlainTextEdit(self)
        self.persona_edit.setObjectName("assistantPersona")
        self.persona_edit.setFixedHeight(96)
        self.persona_edit.setPlaceholderText("留空 = 使用内置简版大肥鱼助手")
        self.persona_edit.setFrameShape(QFrame.Shape.NoFrame)

        log_row = QHBoxLayout()
        log_row.setContentsMargins(0, 0, 0, 0)
        self._task_log_btn = QPushButton("打开任务记录", self)
        self._task_log_btn.setObjectName("assistantTaskLogBtn")
        self._task_log_btn.setProperty("variant", "ghost")
        self._task_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._task_log_btn.setAutoDefault(False)
        self._task_log_btn.clicked.connect(self.task_log_requested.emit)
        log_row.addWidget(self._task_log_btn)
        log_row.addStretch(1)
        log_holder = QWidget(self)
        log_holder.setLayout(log_row)

        root.addWidget(self._group(GROUP_TITLES[3], [
            self._row(
                "assistant_persona", "助手人设",
                f"留空 = 内置简版大肥鱼助手。填了就用这段话当人设（最长 {PERSONA_MAX_CHARS} 字），"
                "只影响助手，不影响对话角色。",
                self.persona_edit, stacked=True),
            self._row(
                "chat_agent_timeline", "任务记录",
                "按天查看助手调用过哪些工具、结果如何。只读、只在本机，最多回看 7 天。",
                log_holder),
        ]))

        # ---- 组三：记忆 -----------------------------------------------------
        # 记忆：**只读说明**（4.5.0 助手记忆提炼）。刻意不加控件、不加配置键——
        # 开关语义与 AI 对话完全相同（`chat_memory_enabled` / `chat_memory_auto_extract`），
        # 再放一个同名开关只会制造"两处开关各说一套"的老问题。
        self.memory_note = QLabel(
            "记忆沿用对话的记忆开关（桌面设置 → AI 与对话 → 记忆），后台只记关于你的事实，"
            "不读也不写角色记忆。", self)
        self.memory_note.setObjectName("assistantMemoryNote")
        self.memory_note.setWordWrap(True)
        memory_holder = QWidget(self)
        memory_layout = QVBoxLayout(memory_holder)
        memory_layout.setContentsMargins(0, 0, 0, 0)
        memory_layout.addWidget(self.memory_note)

        root.addWidget(self._group(GROUP_TITLES[4], [
            self._row(
                "assistant_memory", "记忆",
                "后台整理的记忆只在助手自己的目录里。",
                memory_holder),
        ]))

        self.risk_note = QLabel(
            "写文件会真正改动磁盘（有备份、能撤销）；执行用你当前的用户权限，每条命令都要过一次确认。",
            self)
        self.risk_note.setObjectName("assistant-risk-note")
        self.risk_note.setWordWrap(True)
        root.addSpacing(2)
        root.addWidget(self.risk_note)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 2, 0, 0)
        actions.setSpacing(8)
        self.save_btn = QPushButton("保存", self)
        self.save_btn.setObjectName("assistantSettingsSave")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self.save)
        self.revert_btn = QPushButton("撤销改动", self)
        self.revert_btn.setObjectName("assistantSettingsRevert")
        self.revert_btn.setProperty("variant", "ghost")
        self.revert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.revert_btn.clicked.connect(self.revert)
        actions.addWidget(self.save_btn)
        actions.addWidget(self.revert_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        # 保存失败的可见出口（默认隐藏）：`Config.save()` 返回 False 或抛异常时
        # 逐字写出原因，别让"改了但没存上"只留在日志里。
        self.save_status = QLabel("", self)
        self.save_status.setObjectName("assistantSettingsSaveStatus")
        self.save_status.setWordWrap(True)
        self.save_status.hide()
        root.addSpacing(8)
        root.addWidget(self.save_status)
        root.addStretch(1)

    # ------------------------------------------------------------ 读写
    def hint_for(self, key: str) -> str:
        return self._hints.get(str(key), "")

    def section_titles(self) -> list[str]:
        """三组标题（行为测试与视觉自审读分组）。"""
        return [group.title() for group in self.sections]

    def refresh(self) -> None:
        cfg = self.config
        # 未保存的提示**不因回读而消失**（终审第二次）：重开抽屉/切页都会走到这里，
        # 而这时内存 cfg 里仍是那份没写进磁盘的草稿——清掉提示等于告诉用户"存好了"。
        # 只有保存成功（`save`）与用户点「撤销改动」（`revert`）才清。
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
        """写回配置并落盘（返回是否成功）。控件值先归一，再交给 Config 归一。

        **失败不报成功**（终审 A）：`Config.save()` 返回 False 或抛异常时既 refresh
        也不发 `settings_saved`——面板拿那个信号刷新顶部摘要，发了就等于告诉用户
        "已经存好了"。失败原因写在抽屉里的 `save_status` 上（UI 可见），而不是只进
        日志：用户看不见的失败与静默丢改动是一回事。
        """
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
        """「撤销改动」：放弃内存草稿、回读磁盘/配置快照，并清掉未保存提示。

        只回读控件不够：`set()` 改的是 `Config` 的**内存**，下一次无关的保存会把它
        当成"本地差异"一并写盘。所以走既有的 `discard_unsaved_drafts()`——退回最后
        一次成功保存/读取的那份基线，并按磁盘核对一次（它自己保证不写盘）。
        """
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
