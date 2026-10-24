# -*- coding: utf-8 -*-
"""助手设置抽屉（S5-2）：六项工具权限 + 人设 + 两个入口，全在助手自己的面上。

**为什么这些行在助手这里、不在 AI 设置里**（4.5 产品裁决）：AI 对话不再是 Agent
工具消费者，它那六个 `chat_agent_*` 开关留着只会让用户改一处、两处都不生效。
搬过来之后键名不变（历史命名债：键名带 `chat_` 前缀，4.5 内不改名，插件化阶段
再统一迁移），读取点仍在 `pet/chat/agent_tools.build_agent_runtime`。

**行的写法照 `docs/SETTINGS-CHANGE-GATES.md`**：每行写清"它是什么、默认值、作用域
（全局，不随角色变）"，人设行明确 **留空 = 内置简版大肥鱼助手**。

保存语义：抽屉里的改动先落在控件上，点「保存」才写 `Config` 并落盘——与设置页
"保存才生效"同一条纪律，不做即时写入。保存失败时那条「未保存」提示会一直留在抽屉里
（收起再打开也在，因为内存 `Config` 已被 `set()` 改过、磁盘还是旧值），直到保存成功
或用户点「撤销改动」（后者放弃内存草稿并回读磁盘快照）。
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..settings_widgets import SettingRow, ToggleSwitch
from . import turn as turn_mod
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
        self.rows: dict[str, QWidget] = {}
        self._hints: dict[str, str] = {}
        #: 还没成功落盘的改动说明（空串 = 没有未保存状态）。`refresh()` 不许清它：
        #: 面板每次重开抽屉都会 refresh，而 `Config.set()` 已经改过**内存**，磁盘
        #: 仍是旧值——回读只是让控件对齐那份草稿，不构成"已经存好了"。
        self._unsaved_reason = ""
        self._build()
        self.refresh()

    # ------------------------------------------------------------ 构建
    def _add(self, layout: QVBoxLayout, key: str, title: str, hint: str,
             control: QWidget, *, stacked: bool = False) -> None:
        self.rows[key] = control
        self._hints[key] = hint
        row = SettingRow(key, title, hint, control, self, stacked=stacked)
        row.setObjectName(f"settingRow_{key}")
        layout.addWidget(row)

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel("助手设置", self)
        title.setObjectName("assistant-drawer-title")
        root.addWidget(title)

        self.summary_label = QLabel("", self)
        self.summary_label.setObjectName("settingHint")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self._tools = ToggleSwitch(self)
        self._tools.setObjectName("assistantChatAgentTools")
        self._add(
            root, "chat_agent_tools", "允许助手在这里干活",
            "开启后，助手可以自己决定调用工具：读白名单目录里的文本文件、写工作区、"
            "执行内置配方、建定时任务。关掉就只剩「能聊天 + 能联网」。"
            "这是全局开关，不随角色变化。默认开启。",
            self._tools,
        )

        self._rounds = QSpinBox(self)
        self._rounds.setObjectName("assistantChatAgentRounds")
        self._rounds.setRange(1, 8)
        self._add(
            root, "chat_agent_tool_rounds", "工具调用轮数上限",
            "一次提问最多连续调用几轮工具：1 = 最省，5 = 默认（查资料 + 读文件 + 写文件"
            "组合时轮数多才够用）。全局键，默认 5。",
            self._rounds,
        )

        self._fs_roots = QLineEdit(self)
        self._fs_roots.setObjectName("assistantChatAgentFsRoots")
        self._fs_roots.setPlaceholderText("追加目录，分号分隔；留空 = 只用默认三个")
        self._add(
            root, "chat_agent_fs_roots", "可读目录（白名单）",
            "助手能读的文件只限这些目录：桌面、文档、下载三个恒在；这里可追加，"
            "分号分隔，写错的目录会被忽略。白名单外的路径一律拒绝。全局键，默认空。",
            self._fs_roots,
        )

        self._write_enabled = ToggleSwitch(self)
        self._write_enabled.setObjectName("assistantChatAgentWrite")
        self._add(
            root, "chat_agent_write_enabled", "允许写文件（仅工作区）",
            "开启后，助手可以在工作区里新建或改写文本文件，并支持备份与撤销；"
            "也能「整理文件」——把工作区里或上面可读目录里的一个文件挪进工作区"
            "（归档、改名、整目录建好再放），源文件会被真正移走，"
            "原样副本留在工作区的备份区里，可以对目标路径撤销搬回；"
            "不覆盖已有文件、不搬整个目录、不批量。"
            "写入与移动的目标都仅限肥鱼工作区目录，工作区外的路径一律拒绝。"
            "动手前不用问你，但会在回复里说明动了哪个文件。全局键，默认关闭。",
            self._write_enabled,
        )

        self._write_root = QLineEdit(self)
        self._write_root.setObjectName("assistantChatAgentWriteRoot")
        self._add(
            root, "chat_agent_write_root", "写入工作区目录",
            "唯一允许写入的目录。默认桌面/肥鱼工作区（不存在时首次写入会创建）；"
            "改到系统目录会被拒绝并回落到默认。只读白名单不隐含写权限。全局键。",
            self._write_root,
        )

        self._exec_enabled = ToggleSwitch(self)
        self._exec_enabled.setObjectName("assistantChatAgentExec")
        self._add(
            root, "chat_agent_exec", "允许执行命令（受控执行）",
            "开启后助手能跑内置配方：查看 git 状态/改动/最近提交、运行工作区里的 python "
            "脚本、跑 pytest、查询 python/node/uv 版本。注意：执行用的是当前用户权限，"
            "不是沙箱——被运行的代码可以读写任意文件、访问网络、启动其他程序。"
            "每次执行都会弹一次确认框（默认焦点在「拒绝」，Enter/空格不会误批准），"
            "确认只覆盖这一次执行。预算：每回合执行 120 秒（不含每次确认最多 60 秒的"
            "等待）；最坏情况下三次确认等待 + 执行 + 清理可达约 5 分钟。"
            "git 配方还会读取仓库配置，可能执行配置里关联的外部程序。"
            "依赖上面的工具总开关；全局键，默认关闭。",
            self._exec_enabled,
        )

        status_row = QHBoxLayout()
        self._exec_status_btn = QPushButton("可用配方与执行状态…", self)
        self._exec_status_btn.setObjectName("assistantExecStatusBtn")
        self._exec_status_btn.setProperty("variant", "ghost")
        self._exec_status_btn.clicked.connect(self.exec_status_requested.emit)
        status_row.addWidget(self._exec_status_btn)
        status_row.addStretch(1)
        holder = QWidget(self)
        holder.setLayout(status_row)
        self._add(
            root, "chat_agent_exec_status", "可用配方与执行状态",
            "只读查看 8 条内置配方（分级、参数、超时上限）与当前是否被禁用及原因。"
            "禁用只能重启应用后在这里重新打开开关恢复。", holder,
        )

        log_row = QHBoxLayout()
        self._task_log_btn = QPushButton("打开任务记录", self)
        self._task_log_btn.setObjectName("assistantTaskLogBtn")
        self._task_log_btn.setProperty("variant", "ghost")
        self._task_log_btn.clicked.connect(self.task_log_requested.emit)
        log_row.addWidget(self._task_log_btn)
        log_row.addStretch(1)
        log_holder = QWidget(self)
        log_holder.setLayout(log_row)
        self._add(
            root, "chat_agent_timeline", "任务记录",
            "按天查看助手自己调用了哪些工具、结果如何。只在本机只读展示，"
            "不发给模型；最多回看 7 天。", log_holder,
        )

        self.persona_edit = QPlainTextEdit(self)
        self.persona_edit.setObjectName("assistantPersona")
        self.persona_edit.setFixedHeight(96)
        self.persona_edit.setPlaceholderText("留空 = 使用内置简版大肥鱼助手")
        self._add(
            root, "assistant_persona", "助手人设（自定义）",
            f"留空 = 内置简版大肥鱼助手（推荐先用默认跑一段再改）。"
            f"填写后用你写的这段当助手人设：会整段进每轮对话的系统提示，"
            f"最长 {PERSONA_MAX_CHARS} 字，超出截断。"
            "它不影响 AI 对话的角色人设，也不会从 AI 对话那边继承任何设定。",
            self.persona_edit, stacked=True,
        )

        actions = QHBoxLayout()
        self.save_btn = QPushButton("保存", self)
        self.save_btn.setObjectName("assistantSettingsSave")
        self.save_btn.clicked.connect(self.save)
        self.revert_btn = QPushButton("撤销改动", self)
        self.revert_btn.setObjectName("assistantSettingsRevert")
        self.revert_btn.setProperty("variant", "ghost")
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
        root.addWidget(self.save_status)

        reset_hint = QLabel(
            "这些权限是全局设置（不随角色变化）：AI 对话不再使用它们，"
            "只作用于肥鱼助手。", self)
        reset_hint.setObjectName("settingHint")
        reset_hint.setWordWrap(True)
        root.addWidget(reset_hint)

        # 记忆：**只读说明**（4.5.0 助手记忆提炼）。刻意不加控件、不加配置键——
        # 开关语义与 AI 对话完全相同（`chat_memory_enabled` / `chat_memory_auto_extract`），
        # 再放一个同名开关只会制造"两处开关各说一套"的老问题。
        self.memory_note = QLabel(
            "记忆：助手会沿用对话的记忆开关（桌面设置 → AI 与对话 → 记忆），"
            "在后台静默整理自己的记忆，只记关于你的事实；它不读也不写角色记忆。"
            "关掉「允许工具」不影响这条。", self)
        self.memory_note.setObjectName("assistantMemoryNote")
        self.memory_note.setWordWrap(True)
        root.addWidget(self.memory_note)
        root.addStretch(1)

    # ------------------------------------------------------------ 读写
    def hint_for(self, key: str) -> str:
        return self._hints.get(str(key), "")

    def summary_text(self) -> str:
        return turn_mod.status_summary(self.config)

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
        self._write_enabled.setChecked(bool(cfg.get("chat_agent_write_enabled", False)))
        self._write_root.setText(str(cfg.get("chat_agent_write_root", "") or ""))
        self._exec_enabled.setChecked(bool(cfg.get("chat_agent_exec", False)))
        self.persona_edit.setPlainText(
            str(cfg.get("assistant_persona", "") or "")[:PERSONA_MAX_CHARS])
        self.summary_label.setText(self.summary_text())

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


__all__ = ["AssistantSettingsDrawer", "PERMISSION_KEYS"]
