# -*- coding: utf-8 -*-
"""助手任务记录（S6-6）：只读展示 `character="assistant"` 的条目。

数据源是既有审计文件 + 助手会话目录，走 `agent_timeline.load_day(character_id=...)`——
S1 已经把"按 character 过滤行"做进那个读取层，所以这里**没有第二套过滤逻辑**；
逐行归属口径用 `strict_ownership=True`（终审 A）：没有 `character` 的老行属于角色
历史，助手不许继承（默认口径"匿名行属于所有人"会让这里显示别人的工具记录）。

三条纪律（设计稿 §7.5）：

1. **只读**：不写任何文件，不发网络；打开时读一次，之后手动刷新；
2. **只认自己**：角色的任务一行都不许出现（两侧都验），空态安静（不报错、不装忙）；
3. **如实**：失败/被拒行照原样显示原因码，不美化、不合并成"部分成功"。
"""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..chat.agent_timeline import load_day
from .namespace import ASSISTANT_NAMESPACE

#: 一次最多列多少条（超过就说清"只显示最近的"）。
MAX_ROWS = 60


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _task_line(task) -> str:
    """一条任务的一行文案：时间 · 标题 · 工具 · 结果（失败带原因码）。"""
    when = task.started.astimezone().strftime("%H:%M")
    tools = "、".join(tool.name for tool in task.tools) or "无工具"
    failed = [tool for tool in task.tools if not tool.ok]
    if failed:
        reasons = "、".join(
            f"{tool.name}:{tool.code or '失败'}" for tool in failed[:3])
        outcome = f"⚠ {reasons}"
    else:
        outcome = "✓ 完成"
    title = str(task.title or "").strip() or "（无标题任务）"
    return f"{when}  {title}  [{tools}]  {outcome}"


class _TaskCard(QFrame):
    """一条任务一张轻卡片：上行「时间 + 标题」，下行「工具 + 结果」。

    刻意不是一整行灰文：时间/标题/工具/结果各有各的字号与颜色，失败那行用语义色，
    原因码照原文写在里面（不美化、不截断成"部分成功"）。
    """

    def __init__(self, task, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistantTaskLogRow")
        self._text = _task_line(task)
        failed = [tool for tool in task.tools if not tool.ok]
        self.setProperty("ok", not failed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(3)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        when = QLabel(task.started.astimezone().strftime("%H:%M"), self)
        when.setObjectName("assistantTaskLogTime")
        title = QLabel(str(task.title or "").strip() or "（无标题任务）", self)
        title.setObjectName("assistantTaskLogTitle")
        title.setWordWrap(True)
        head.addWidget(when, 0)
        head.addWidget(title, 1)
        layout.addLayout(head)

        tools = "、".join(tool.name for tool in task.tools) or "无工具"
        if failed:
            reasons = "、".join(
                f"{tool.name}:{tool.code or '失败'}" for tool in failed[:3])
            detail = f"{tools} · ⚠ {reasons}"
        else:
            detail = f"{tools} · ✓ 完成"
        detail_label = QLabel(detail, self)
        detail_label.setObjectName("assistantTaskLogDetail")
        detail_label.setProperty("ok", not failed)
        detail_label.setWordWrap(True)
        detail_label.setTextFormat(Qt.TextFormat.PlainText)
        detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(detail_label)

    def row_text(self) -> str:
        return self._text


class TaskLogDrawer(QFrame):
    """助手任务记录（抽屉的一页；只读）。"""

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.setObjectName("assistant-task-log")
        self._tasks: tuple = ()
        self._build()

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 14, 16)
        root.setSpacing(10)

        header = QVBoxLayout()
        header.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        title = QLabel("任务记录", self)
        title.setObjectName("assistant-drawer-title")
        self.refresh_btn = QPushButton("刷新", self)
        self.refresh_btn.setObjectName("assistantTaskLogRefresh")
        self.refresh_btn.setProperty("variant", "pill")
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setAutoDefault(False)
        self.refresh_btn.clicked.connect(self.refresh)
        title_row.addWidget(title)
        title_row.addStretch(1)
        title_row.addWidget(self.refresh_btn)
        header.addLayout(title_row)
        self.subtitle = QLabel("只显示助手自己干过的事；只读、只在本机。", self)
        self.subtitle.setObjectName("assistant-drawer-summary")
        self.subtitle.setWordWrap(True)
        header.addWidget(self.subtitle)
        root.addLayout(header)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("assistantTaskLogScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget(self.scroll)
        body.setObjectName("assistantTaskLogBody")
        self._body_layout = QVBoxLayout(body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(8)
        self._body_layout.addStretch(1)
        self.scroll.setWidget(body)
        root.addWidget(self.scroll, 1)

        self.empty_label = QLabel("还没有记录。让它干点活就会出现在这里。", self)
        self.empty_label.setObjectName("assistantTaskLogEmpty")
        self.empty_label.setProperty("hint", True)
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.empty_label)

        self.error_label = QLabel("", self)
        self.error_label.setObjectName("assistantTaskLogError")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        root.addWidget(self.error_label)

    # ------------------------------------------------------------ 读取
    def refresh(self, *, now: datetime | None = None) -> None:
        """读一次当天（+ 最近）的助手任务；任何异常都如实显示，不静默。"""
        self._clear_rows()
        try:
            day = load_day(
                self.config.dir,
                getattr(self.config, "instance_id", "") or "",
                ASSISTANT_NAMESPACE,
                now=now or _local_now(),
                # 严格归属：没有 `character` 的老审计行属于**角色**的历史，不属于助手。
                # 默认口径（匿名行属于所有人）会让这里显示别人的工具记录。
                strict_ownership=True,
            )
        except Exception as exc:  # noqa: BLE001 - 读不到要说出来，不装空
            self._tasks = ()
            self.error_label.setText(f"任务记录读取失败：{type(exc).__name__}: {exc}")
            self.error_label.show()
            self.empty_label.hide()
            return
        self.error_label.hide()
        self._tasks = tuple(day.tasks)
        # 当日任务之外，`tasks_truncated` 也要如实说
        if day.tasks_truncated:
            self.subtitle.setText("当日任务过多，只显示最近的若干条（审计文件有上限）。")
        else:
            self.subtitle.setText("只显示助手自己干过的事；只读、只在本机。")
        self._render_rows()

    def _clear_rows(self) -> None:
        while self._body_layout.count() > 1:
            item = self._body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _render_rows(self) -> None:
        tasks = list(self._tasks)[:MAX_ROWS]
        self.empty_label.setVisible(not tasks)
        for task in tasks:
            card = _TaskCard(task, self)
            self._body_layout.insertWidget(self._body_layout.count() - 1, card)

    # ------------------------------------------------------------ 查询（测试/面板用）
    def task_count(self) -> int:
        return len(self._tasks)

    def labels(self) -> list[str]:
        """当前展示的行文案（不含空态/错误提示）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogRow":
                out.append(widget.row_text())
        return out

    def empty_hint_visible(self) -> bool:
        return not self.empty_label.isHidden()
