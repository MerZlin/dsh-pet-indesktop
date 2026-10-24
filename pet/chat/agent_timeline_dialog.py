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
import os
import queue
import threading
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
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

from .agent_timeline import LOOKBACK_DAYS, MAX_TASKS, TimelineTask, load_day

_WEEKDAYS = "一二三四五六日"

#: 「打开会话」预览的读取预算：只读文件尾部这么多字节。整份 read_text 没有上限，
#: 一个几 MB 的会话会把读取和 JSON 解析全压在本就只读的 GUI 线程上（盲审低 14）。
_SESSION_PREVIEW_BYTES = 512 * 1024


def _duration_text(value: float) -> str:
    return "<0.1 ms" if float(value or 0.0) < 0.1 else f"{float(value):.1f} ms"


def _scan_messages(text: str) -> list:
    """从（可能从中间开始的）会话 JSON 文本里逐条捞出消息对象。

    会话文件由 ``ChatSession.to_dict`` + ``indent=2`` 落盘：消息对象固定在 4 空格缩进。
    尾部读法拿不到完整文档，于是按这个边界逐块 ``raw_decode``——半条消息（截断点）
    与坏块直接跳过，坏一条不影响其余。
    """
    decoder = json.JSONDecoder()
    found = []
    for chunk in text.split("\n    {"):
        try:
            obj, _end = decoder.raw_decode("{" + chunk)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("role"), str):
            found.append(obj)
    return found


def _read_session_json(path: Path, max_bytes: int) -> tuple:
    """有界读一份会话文件，返回 ``(data, 是否只读了尾部)``。

    超过 ``max_bytes`` 时只读尾部：整体 ``json.loads`` 必然失败（文档从中间开始），
    因此改走 :func:`_scan_messages` 逐条捞消息。读不出来返回 ``(None, False)``。

    尺寸取**已打开句柄**上的 ``fstat``，不用先 ``stat`` 再 ``open``：两者之间的
    窗口里文件可以长大，随后的无参 ``read()`` 会把整份几 MB 文档读进内存，把有界
    读变成无界读（v1-beta 复核 F4）。每条分支的读取长度都封顶 ``max_bytes``。

    截断口径（v1-beta 复核 R2 P4，统一成一条）::

        truncated = 读满了预算 或 读到的字节数 != 读后 fstat 的尺寸

    - 读满了预算：预算被吃干净，无法证明已经读到 EOF——文件可能恰好多出那几十字节，
      也可能 fstat 拿到的尺寸是陈旧的。旧实现 ``len(raw) >= max_bytes and size <
      max_bytes`` 在**等号**上漏报这一格（``size`` 正好等于预算时后半句恒假）。
      代价是"恰好等于预算"的静态文件也会带一句「只读取末尾 N KB」的提示——宁可多
      显示一句，也不留静默少报的口子。
    - 读到的字节数 != 读后尺寸：读少了是 ``seek`` 跳过文件头/读取期间又长大，读多了
      是尺寸快照陈旧（文件在读取期间被换掉）。两种都说明手上这份 JSON 不能保证完整。
    """
    try:
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > max_bytes:
                handle.seek(size - max_bytes)
            raw = handle.read(max_bytes)
            end_size = os.fstat(handle.fileno()).st_size
    except OSError:
        return None, False
    truncated = len(raw) >= max_bytes or len(raw) != end_size
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {"messages": _scan_messages(raw.decode("utf-8", "replace"))}, truncated
    return (data if isinstance(data, dict) else None), truncated


class AgentTimelineDialog(QDialog):
    """按本地日查看工具调用 / 主动识屏 / 文件识别摘要（只读）。"""

    def __init__(self, config_dir, instance_id: str = "", character_id: str = "",
                 *, now: datetime | None = None, parent=None,
                 strict_ownership: bool = False):
        super().__init__(parent)
        self.config_dir = Path(config_dir)
        self.instance_id = str(instance_id or "")
        self.character_id = str(character_id or "")
        #: 严格归属（助手用）：没有 `character` 的匿名老行属于**角色**的历史，不算
        #: 自己的。默认宽松 = 角色侧的升级兼容（见 `agent_timeline.load_day`）。
        self.strict_ownership = bool(strict_ownership)
        self._fixed_now = now
        self._today = (now or datetime.now()).astimezone().date()
        self._day = self._today
        self._result = None
        self.task_count = 0
        self._load_seq = 0
        self._load_queue: queue.Queue = queue.Queue()
        self._load_timer = QTimer(self)
        self._load_timer.setInterval(20)
        self._load_timer.timeout.connect(self._poll_load)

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

        self.instance_note = QLabel(
            "只显示当前进程实例的记录；本机其它实例的记录未包含。"
            "主动识屏记忆只保留最近 20 次。",
            self,
        )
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

    @property
    def is_loading(self) -> bool:
        return bool(self._load_timer.isActive())

    def _reload(self) -> None:
        """在后台线程读一次；GUI 只显示占位行，打开/切日都不阻塞。

        实测 `load_day` 在 2000 行审计 + 50 会话样本上 p50 约 57 ms（本机），
        超过 spec 的 50 ms 同步前提，因此按 spec §3.3 改为后台线程 + 占位行。
        不轮询数据：后台线程只投递一次结果，GUI 用 20 ms 定时器取一次队列；
        取到后立即停表，打开后不会持续轮询。
        """
        self._load_seq += 1
        sequence = self._load_seq
        self._load_timer.stop()
        self._load_queue = queue.Queue()
        self._show_loading()
        self._update_header()
        worker = threading.Thread(
            target=self._load_worker,
            args=(sequence, self._load_queue),
            name="agent-timeline-load",
            daemon=True,
        )
        worker.start()
        self._load_timer.start()

    def _load_worker(self, sequence: int, target: queue.Queue) -> None:
        try:
            result = load_day(
                self.config_dir, self.instance_id, self.character_id, self._day,
                now=self._fixed_now,
                strict_ownership=self.strict_ownership,
            )
        except Exception as exc:  # noqa: BLE001 - 读取边界：失败必须回到可读占位
            target.put((sequence, None, type(exc).__name__))
        else:
            target.put((sequence, result, ""))

    def _poll_load(self) -> None:
        try:
            sequence, result, error = self._load_queue.get_nowait()
        except queue.Empty:
            return
        if sequence != self._load_seq:
            return
        self._load_timer.stop()
        if error:
            self._show_error(error)
        else:
            self._render(result)

    def _show_loading(self) -> None:
        self._result = None
        self.task_count = 0
        self._clear_host()
        loading = QLabel("正在读取…", self.host)
        loading.setObjectName("timelineLoadingState")
        loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading.setStyleSheet("color: rgba(128,128,128,0.95); padding: 24px;")
        self.host_layout.addWidget(loading)
        self.host_layout.addStretch(1)
        self.stats_label.setText("正在读取…")

    def _show_error(self, error: str) -> None:
        self._result = None
        self.task_count = 0
        self._clear_host()
        failed = QLabel(f"时间线读取失败（{error}），点「刷新」再试一次。", self.host)
        failed.setObjectName("timelineErrorState")
        failed.setWordWrap(True)
        failed.setAlignment(Qt.AlignmentFlag.AlignCenter)
        failed.setStyleSheet("color: #c9362b; padding: 24px;")
        self.host_layout.addWidget(failed)
        self.host_layout.addStretch(1)
        self.stats_label.setText("读取失败")

    def _render(self, result) -> None:
        self._result = result
        self._day = result.day
        self._clear_host()
        tasks = list(result.tasks)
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
        size = int(self._result.audit_bytes)
        size_text = f"{size / 1024:.1f} KB" if size < 1024 * 1024 else f"{size / 1024 / 1024:.1f} MB"
        parts = [
            f"{self.task_count} 条记录",
            f"审计 {self._result.audit_lines} 行 / {size_text}",
        ]
        if self._result.skipped_lines:
            parts.append(f"跳过坏行 {self._result.skipped_lines} 行")
        # 两种"不全"是两回事：审计尾部预算（常态）与当日任务条数上限。
        if self._result.audit_truncated:
            parts.append(f"审计文件较大，只统计最近 {self._result.audit_lines} 条记录")
        if self._result.tasks_truncated:
            parts.append(f"当日任务超过 {MAX_TASKS} 条，只显示最近的 {MAX_TASKS} 条")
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
            meta.append(f"合计 {_duration_text(task.total_ms)}")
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
            populated = [False]

            def _populate() -> None:
                # 工具行延迟到第一次展开才建：一个回合可能有几十次调用，
                # 打开时全量建 QLabel 会把 GUI 卡住（实测 200 行/任务 ≈370 ms）。
                if populated[0]:
                    return
                populated[0] = True
                for tool in task.tools:
                    state = "成功" if tool.ok else "失败"
                    line = f"{tool.name} · {state} · {_duration_text(tool.duration_ms)}"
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

            def _toggle(checked, box=detail, button=toggle, populate=_populate):
                if checked:
                    populate()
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
            data, truncated = _read_session_json(path, _SESSION_PREVIEW_BYTES)
            if isinstance(data, dict):
                lines = []
                for message in (data.get("messages") or [])[-100:]:
                    if not isinstance(message, dict):
                        continue
                    role = "你" if message.get("role") == "user" else "助手"
                    content = str(message.get("content") or "")[:2000]
                    lines.append(f"[{role}] {content}")
                text = "\n\n".join(lines)[-20000:] or "（会话是空的）"
                if truncated:
                    text = (f"（会话较大，只读取末尾 {_SESSION_PREVIEW_BYTES // 1024} KB）\n\n"
                            + text)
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
