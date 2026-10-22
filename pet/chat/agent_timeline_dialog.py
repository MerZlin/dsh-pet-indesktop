# -*- coding: utf-8 -*-
"""Personal Agent v1-beta：「今天干了什么」只读对话框（V1B-3.3）。

设置页「AI 与对话 / 工具（Agent）」组的一行入口，形态照「记忆管理」先例：
一行 ghost 按钮 + 一个只读对话框，不新建域、不新建窗口类入口。

线程口径：打开时同步读一次（纯聚合层只做有界本地读），打开后不轮询；用户手动
点「刷新」才重读。所有数据由 :mod:`pet.chat.agent_timeline` 提供，本文件只负责
Qt 呈现，不做网络、不做模型调用、不写任何文件。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .agent_timeline import LOOKBACK_DAYS, TimelineTask, load_day

_WEEKDAYS = "一二三四五六日"


class AgentTimelineDialog(QDialog):
    """按本地日查看工具调用 / 主动识屏 / 文件识别摘要（只读）。"""

    def __init__(self, config_dir, instance_id: str = "", character_id: str = "",
                 *, now: datetime | None = None, parent=None):
        super().__init__(parent)
        self.config_dir = Path(config_dir)
        self.instance_id = str(instance_id or "")
        self.character_id = str(character_id or "")
        self._fixed_now = now
        self._today = (now or datetime.now()).astimezone().date()
        self._day = self._today
        self._result = None
        self.task_count = 0

        self.setObjectName("chat-agent-timeline-dialog")
        self.setWindowTitle("今天干了什么")
        self.setMinimumSize(560, 420)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        self.prev_btn = QPushButton("前一天", self)
        self.prev_btn.setObjectName("timelinePrevBtn")
        self.prev_btn.setProperty("variant", "ghost")
        self.prev_btn.clicked.connect(lambda: self._shift(-1))
        self.next_btn = QPushButton("后一天", self)
        self.next_btn.setObjectName("timelineNextBtn")
        self.next_btn.setProperty("variant", "ghost")
        self.next_btn.clicked.connect(lambda: self._shift(1))
        self.date_label = QLabel(self)
        self.date_label.setObjectName("timelineDateLabel")
        self.refresh_btn = QPushButton("刷新", self)
        self.refresh_btn.setObjectName("timelineRefreshBtn")
        self.refresh_btn.setProperty("variant", "ghost")
        self.refresh_btn.clicked.connect(self._reload)
        header.addWidget(self.prev_btn)
        header.addWidget(self.date_label, 1)
        header.addWidget(self.next_btn)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        self.instance_note = QLabel("只显示当前进程实例的记录；本机其它实例的记录未包含。", self)
        self.instance_note.setObjectName("timelineInstanceNote")
        self.instance_note.setWordWrap(True)
        self.instance_note.setStyleSheet("color: rgba(128,128,128,0.95); font-size: 11px;")
        root.addWidget(self.instance_note)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("timelineScroll")
        self.scroll.setWidgetResizable(True)
        self.host = QWidget(self.scroll)
        self.host_layout = QVBoxLayout(self.host)
        self.host_layout.setContentsMargins(0, 0, 0, 0)
        self.host_layout.setSpacing(8)
        self.scroll.setWidget(self.host)
        root.addWidget(self.scroll, 1)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        self.stats_label = QLabel(self)
        self.stats_label.setObjectName("timelineStats")
        self.stats_label.setStyleSheet("color: rgba(128,128,128,0.95); font-size: 11px;")
        footer.addWidget(self.stats_label, 1)
        close_btn = QPushButton("关闭", self)
        close_btn.setObjectName("timelineCloseBtn")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self._reload()

    # ------------------------------------------------------------ 日期 / 读取
    def _shift(self, days: int) -> None:
        earliest = self._today - timedelta(days=LOOKBACK_DAYS - 1)
        target = min(max(self._day + timedelta(days=days), earliest), self._today)
        if target == self._day:
            return
        self._day = target
        self._reload()

    def _reload(self) -> None:
        self._result = load_day(
            self.config_dir, self.instance_id, self.character_id, self._day,
            now=self._fixed_now,
        )
        self._day = self._result.day
        self._clear_host()
        tasks = list(self._result.tasks)
        self.task_count = len(tasks)
        if not tasks:
            empty = QLabel("今天还没有记录。\n用工具或看屏幕之后，这里会出现一条任务。", self.host)
            empty.setObjectName("timelineEmptyState")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet("color: rgba(128,128,128,0.95); padding: 24px;")
            self.host_layout.addWidget(empty)
        else:
            for task in tasks:
                self.host_layout.addWidget(self._task_card(task))
        self.host_layout.addStretch(1)
        self._update_header()
        self._update_stats()

    def _clear_host(self) -> None:
        while self.host_layout.count():
            item = self.host_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _update_header(self) -> None:
        today = self._today
        day = self._day
        prefix = "今天" if day == today else ""
        weekday = _WEEKDAYS[day.weekday()]
        self.date_label.setText(f"{prefix} {day:%Y-%m-%d} 星期{weekday}".strip())
        self.prev_btn.setEnabled(day > today - timedelta(days=LOOKBACK_DAYS - 1))
        self.next_btn.setEnabled(day < today)

    def _update_stats(self) -> None:
        if self._result is None:
            self.stats_label.setText("")
            return
        parts = [
            f"{self.task_count} 条记录",
            f"审计 {self._result.audit_lines} 行 / {self._result.audit_bytes // 1024} KB",
        ]
        if self._result.skipped_lines:
            parts.append(f"跳过坏行 {self._result.skipped_lines} 行")
        if self._result.truncated:
            parts.append("还有更多，缩小日期范围")
        self.stats_label.setText(" · ".join(parts))

    # ------------------------------------------------------------ 任务卡片
    def _task_card(self, task: TimelineTask) -> QWidget:
        card = QWidget(self.host)
        card.setObjectName("timelineTaskCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        time_label = QLabel(task.started.strftime("%H:%M"), card)
        time_label.setStyleSheet("color: rgba(128,128,128,0.95); font-size: 11px;")
        title = QLabel(task.title, card)
        title.setObjectName("timelineTaskTitle")
        title.setWordWrap(True)
        title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        head.addWidget(time_label)
        head.addWidget(title, 1)
        layout.addLayout(head)

        meta = [task.label] if task.label else []
        if task.tools:
            meta.append(f"{len(task.tools)} 次工具调用")
            meta.append(f"合计 {task.total_ms:.0f} ms")
        if meta:
            meta_label = QLabel(" · ".join(meta), card)
            meta_label.setStyleSheet("color: rgba(128,128,128,0.95); font-size: 11px;")
            meta_label.setWordWrap(True)
            layout.addWidget(meta_label)

        if task.kind == "file_digest":
            digest = QLabel(f"模型转述：{task.digest}" if task.digest else "模型转述：（无摘要）", card)
            digest.setWordWrap(True)
            digest.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(digest)
            open_btn = QPushButton("打开会话", card)
            open_btn.setObjectName("timelineOpenSessionBtn")
            open_btn.setProperty("variant", "ghost")
            open_btn.clicked.connect(lambda _checked=False, item=task: self._open_session(item))
            layout.addWidget(open_btn, 0, Qt.AlignmentFlag.AlignLeft)

        if task.note:
            note = QLabel(task.note, card)
            note.setStyleSheet("color: rgba(128,128,128,0.95); font-size: 11px;")
            note.setWordWrap(True)
            layout.addWidget(note)

        if task.tools:
            toggle = QToolButton(card)
            toggle.setText("展开详情")
            toggle.setCheckable(True)
            toggle.setObjectName("timelineTaskToggle")
            detail = QWidget(card)
            detail.setObjectName("timelineTaskDetail")
            detail_layout = QVBoxLayout(detail)
            detail_layout.setContentsMargins(8, 2, 0, 2)
            detail_layout.setSpacing(2)
            for tool in task.tools:
                state = "成功" if tool.ok else "失败"
                line = f"{tool.name} · {state} · {tool.duration_ms:.0f} ms"
                if tool.code:
                    line += f" · {tool.code}"
                tool_label = QLabel(line, detail)
                tool_label.setWordWrap(True)
                detail_layout.addWidget(tool_label)
                if tool.detail:
                    # 完整路径只在这个折叠详情里出现；卡片摘要只写 basename。
                    path_label = QLabel(tool.detail, detail)
                    path_label.setWordWrap(True)
                    path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                    path_label.setStyleSheet("color: rgba(128,128,128,0.95); font-size: 11px;")
                    detail_layout.addWidget(path_label)
            detail.setVisible(False)

            def _toggle(checked, box=detail, button=toggle):
                box.setVisible(bool(checked))
                button.setText("收起详情" if checked else "展开详情")

            toggle.toggled.connect(_toggle)
            layout.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)
            layout.addWidget(detail)
        return card

    # ------------------------------------------------------------ 会话预览
    def _session_path(self, session_id: str, character_id: str) -> Path | None:
        identity = self.instance_id.strip()
        suffix = f"-{identity}" if identity and identity != "slot-0" else ""
        folder = self.config_dir / f"sessions{suffix}"
        if character_id:
            return folder / character_id / f"{session_id}.json"
        for candidate in folder.glob(f"*/{session_id}.json"):
            return candidate
        return None

    def _open_session(self, task: TimelineTask) -> None:
        path = self._session_path(task.session_id, task.character_id)
        text = "会话已不存在。"
        if path is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                lines = []
                for message in (data.get("messages") or [])[-100:]:
                    if not isinstance(message, dict):
                        continue
                    role = "你" if message.get("role") == "user" else "助手"
                    content = str(message.get("content") or "")[:2000]
                    lines.append(f"[{role}] {content}")
                text = "\n\n".join(lines)[-20000:] or "（会话是空的）"
        preview = _SessionPreviewDialog(text, self)
        preview.show()


class _SessionPreviewDialog(QDialog):
    """只读会话预览：点「打开会话」时显示该文件识别会话的全文。"""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setObjectName("chat-agent-timeline-session-preview")
        self.setWindowTitle("会话记录")
        self.setMinimumSize(520, 380)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        view = QPlainTextEdit(self)
        view.setReadOnly(True)
        view.setPlainText(text)
        root.addWidget(view, 1)
        close_btn = QPushButton("关闭", self)
        close_btn.clicked.connect(self.accept)
        root.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignRight)
