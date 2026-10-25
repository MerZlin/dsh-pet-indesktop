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

排版（视觉第二版）：编辑式的清单——**按日期分组**（组头是一枚小字日期），每条是
「小字时间 + 标题 + 工具 · 结果」的三段行，行与行之间一条发丝线，没有卡片盒子。
结果用"✓ / ×"加文字（不是只靠颜色）。空态就是一行安静的「今天还没有任务」。
"""

from __future__ import annotations

from datetime import date, datetime

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFont, QGuiApplication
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
from . import theme
from .chrome import tinted_icon
from .namespace import ASSISTANT_NAMESPACE

#: 列表说明（复审 P2：去掉"只读 / 只在本机"的术语腔，说人话）
_SUBTITLE = "这里只记录助手做过的事，都在你这台电脑上。"

#: 用户主动拒绝类的结果码（这些不算故障，行文案/配色按"已拒绝"处理）
_DENIED_CODES = frozenset({"exec_denied_by_user", "denied"})

#: 一次最多列多少条（超过就说清"只显示最近的"）。
MAX_ROWS = 60

#: 跨天时组头的写法相对"今天"这两个字。
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

#: 行高（§3）与时间列宽（右对齐的一列数字）
TASK_ROW_HEIGHT = 44
TIME_COLUMN_WIDTH = 44


def _time_font() -> QFont:
    """时间列用**等宽**数字（12 号）：一列时间上下对得齐，不随数字宽度跳动。"""
    font = QFont(theme.mono_family())
    font.setPixelSize(theme.AUX_PX)
    return font


def _local_now() -> datetime:
    return datetime.now().astimezone()


#: 工具名 → 用户看得懂的动作（复审 P0-7：任务记录说人话）。
TOOL_LABELS = {
    "fs_list": "列目录",
    "fs_read": "读文件",
    "fs_write": "写文件",
    "fs_edit": "改文件",
    "fs_undo": "撤销改动",
    "fs_move": "移动文件",
    "exec_shell": "执行命令",
    "exec": "执行命令",
    "web_search": "联网搜索",
    "web_fetch": "读网页",
    "memory_remember": "记一条记忆",
    "memory_forget": "忘掉一条记忆",
    "schedule_list": "看定时任务",
    "schedule_create": "建定时任务",
    "schedule_cancel": "取消定时任务",
    "schedule_pause": "暂停定时任务",
    "schedule_resume": "恢复定时任务",
    "screen_ocr": "识别屏幕",
    "screen_look": "看屏幕",
}

#: 结果码 → 用户看得懂的一句话。未知码原样保留（不猜、不改写事实）。
CODE_LABELS = {
    # 用户主动拒绝不是故障：文案与颜色都按"已按你的意思停住"处理
    "exec_denied_by_user": "已拒绝",
    "exec_denied_policy": "被策略拦下",
    "exec_timeout": "超时",
    "exec_nonzero": "命令返回了错误",
    "exec_cancelled": "已取消",
    "fs_not_found": "文件不存在",
    "fs_exists": "目标已存在",
    "fs_outside_workspace": "越出工作区被拒",
    "permission_denied": "没有权限",
    "denied": "被拦下",
    "timeout": "超时",
}


def tool_label(name: str) -> str:
    """工具名 → 用户动作；认不出的原样显示（不隐藏"它到底调了什么"）。"""
    key = str(name or "").strip()
    return TOOL_LABELS.get(key, key or "未知工具")


def code_label(code: str) -> str:
    """结果码 → 人话；未知码原样显示。"""
    key = str(code or "").strip()
    if not key:
        return "没成功"
    return CODE_LABELS.get(key, key)


#: 结果的三种记号（**记号 + 文字**，不只靠颜色；§3 任务记录）。
MARK_OK = "✓"
MARK_FAILED = "✗"
MARK_DENIED = "⊘"


def _outcome(task) -> tuple[str, str]:
    """(记号, 文字)：完成 / 失败 / **你拒绝了**（用户主动拒绝不是故障，记号也不同）。"""
    failed = [tool for tool in task.tools if not tool.ok]
    if not failed:
        return MARK_OK, "完成"
    denied = [tool for tool in failed if str(tool.code or "") in _DENIED_CODES]
    if len(denied) == len(failed):
        return MARK_DENIED, "你拒绝了"
    reasons = "、".join(code_label(tool.code) for tool in failed[:3])
    return MARK_FAILED, reasons


def _task_line(task) -> str:
    """一条任务的一行文案：时间 · 标题 · 动作 · 结果（码已翻成人话）。"""
    when = task.started.astimezone().strftime("%H:%M")
    tools = "、".join(tool_label(tool.name) for tool in task.tools) or "没调用工具"
    mark, outcome = _outcome(task)
    title = str(task.title or "").strip() or "（无标题任务）"
    return f"{when}  {title}  {tools}  {mark} {outcome}"


def _day_label(day: date, today: date) -> str:
    """组头文案：今天 / 昨天 / 具体日期（带星期）。"""
    if day == today:
        return "今天"
    offset = (today - day).days
    if offset == 1:
        return "昨天"
    return f"{day.isoformat()} {_WEEKDAYS[day.weekday()]}"


class _TaskRow(QFrame):
    """一条任务一行：**时间（右对齐、等宽）+ 标题 + 工具 · 结果**，发丝线分隔。

    刻意不是一整行灰文，也不是一张卡片：行高 44，时间在左列但**右对齐**
    （一列时间上下才对得齐），标题 13/600，第二行是工具与结果。
    结果用**记号 + 文字**（✓ 完成 / ✗ 失败 / ⊘ 你拒绝了）：拒绝不是故障，
    记号不同、颜色也不同（`WARN_TEXT` 而不是 `FAIL_TEXT`）。

    悬停时行右端露出一枚 `⋯`：它只有「复制摘要」——没有跳转后端，就不做 `↗`。
    """

    def __init__(self, task, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistantTaskLogRow")
        self._text = _task_line(task)
        self._hovered = False
        failed = [tool for tool in task.tools if not tool.ok]
        denied = [tool for tool in task.tools if not tool.ok
                  and str(tool.code or "") in _DENIED_CODES]
        self.setProperty("ok", not failed)
        # 全部失败都是"用户自己拒绝"时，不用红字（那不是故障）
        self.setProperty("denied", bool(failed) and len(denied) == len(failed))
        self.setMinimumHeight(TASK_ROW_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(10)

        when = QLabel(task.started.astimezone().strftime("%H:%M"), self)
        when.setObjectName("assistantTaskLogTime")
        when.setFixedWidth(TIME_COLUMN_WIDTH)
        when.setFont(_time_font())
        when.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        layout.addWidget(when, 0)

        copy = QVBoxLayout()
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(2)
        title = QLabel(str(task.title or "").strip() or "（无标题任务）", self)
        title.setObjectName("assistantTaskLogTitle")
        title.setWordWrap(True)
        copy.addWidget(title)

        tools = "、".join(tool_label(tool.name) for tool in task.tools) or "没调用工具"
        mark, outcome = _outcome(task)
        detail_label = QLabel(f"{tools} · {mark} {outcome}", self)
        detail_label.setObjectName("assistantTaskLogDetail")
        detail_label.setProperty("ok", not failed)
        detail_label.setProperty("denied", self.property("denied"))
        detail_label.setWordWrap(True)
        detail_label.setTextFormat(Qt.TextFormat.PlainText)
        detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        copy.addWidget(detail_label)
        layout.addLayout(copy, 1)

        # 悬停才出现的 `⋯`：只放"复制摘要"，不承诺任何跳转（没有后端）
        self.menu_button = QPushButton("⋯", self)
        self.menu_button.setObjectName("assistantTaskLogMenu")
        self.menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.menu_button.setAutoDefault(False)
        self.menu_button.setFlat(True)
        self.menu_button.setFixedSize(theme.TAG_HEIGHT, theme.TAG_HEIGHT)
        self.menu_button.setAccessibleName("这一条任务的更多操作")
        self.menu_button.clicked.connect(self._show_menu)
        self.menu_button.hide()
        layout.addWidget(self.menu_button, 0, Qt.AlignmentFlag.AlignTop)

    # ---- 悬停 / 菜单 -----------------------------------------------------
    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().enterEvent(event)
        self.set_hovered(True)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().leaveEvent(event)
        self.set_hovered(False)

    def set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if hovered == self._hovered:
            return
        self._hovered = hovered
        self.menu_button.setVisible(hovered)

    def is_hovered(self) -> bool:
        return self._hovered

    def build_menu(self, parent=None):
        """`⋯` 的菜单：只有「复制摘要」（剪贴板；**不**造跳转）。"""
        from PySide6.QtWidgets import QMenu

        menu = QMenu(parent or self)
        menu.setObjectName("assistantTaskLogMenuPopup")
        action = menu.addAction(tinted_icon(menu, "copy", theme.INK, 14), "复制摘要")
        action.triggered.connect(lambda _checked=False: self.copy_summary())
        return menu

    def copy_summary(self) -> bool:
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(self._text)
        return True

    def _show_menu(self) -> None:
        menu = self.build_menu(self.window())
        menu.exec(self.menu_button.mapToGlobal(QPoint(0, self.menu_button.height())))
        menu.deleteLater()

    def row_text(self) -> str:
        return self._text


class TaskLogDrawer(QFrame):
    """助手任务记录（抽屉的一页；只读）。"""

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.setObjectName("assistant-task-log")
        self._tasks: tuple = ()
        #: 列表里真实的日期组头（吸附浮层要读它们的位置）
        self._header_widgets: list[QLabel] = []
        self._build()

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 16, 20)
        root.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.subtitle = QLabel(_SUBTITLE, self)
        self.subtitle.setObjectName("assistant-drawer-summary")
        self.subtitle.setWordWrap(True)
        self.refresh_btn = QPushButton("刷新", self)
        self.refresh_btn.setObjectName("assistantTaskLogRefresh")
        self.refresh_btn.setProperty("variant", "pill")
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setAutoDefault(False)
        self.refresh_btn.clicked.connect(self.refresh)
        head.addWidget(self.subtitle, 1)
        head.addWidget(self.refresh_btn, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(head)
        root.addSpacing(14)

        # 空态是列表最上面一行安静的小字（不是压在抽屉底部的"页脚"）
        self.empty_label = QLabel(
            "还没有任务记录\n让助手整理文件或跑命令后，这里会留下记录。", self)
        self.empty_label.setObjectName("assistantTaskLogEmpty")
        self.empty_label.setProperty("hint", True)
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.empty_label, 1)
        root.addSpacing(6)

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
        # 组头吸附：真正的那行组头滚到视口上方之后，用这枚浮层把当前组名**钉在顶部**。
        # 它就是同一个字（12/600 INK_MUTED + 抽屉底色），所以"钉住"看不出是另一个控件。
        self._sticky = QLabel("", self.scroll.viewport())
        self._sticky.setObjectName("assistantTaskLogSticky")
        self._sticky.setFont(theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
        self._sticky.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._sticky.hide()
        self.scroll.verticalScrollBar().valueChanged.connect(
            lambda _value: self._sync_sticky_header())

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
            self.subtitle.setText(_SUBTITLE)
        self._render_rows(now=now or _local_now())
        self._sync_sticky_header()

    def _clear_rows(self) -> None:
        self._header_widgets = []
        while self._body_layout.count() > 1:
            item = self._body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _render_rows(self, *, now: datetime | None = None) -> None:
        # 统一时间倒序：最新的一条在最上面（跨天也不会出现"今天的在上面、昨天的插在
        # 中间"这种按批次顺序的排列），日期组头跟着分组走。
        tasks = sorted(self._tasks, key=lambda task: task.started, reverse=True)[:MAX_ROWS]
        self.empty_label.setVisible(not tasks)
        # 空态垂直居中：没有任务时把列表让出来，让这行字占满剩余空间居中显示
        self.scroll.setVisible(bool(tasks))
        today = (now or _local_now()).date()
        current_day = None
        for task in tasks:
            day = task.started.astimezone().date()
            if day != current_day:
                if current_day is not None:
                    gap = QWidget(self)
                    gap.setObjectName("assistantTaskLogGap")
                    gap.setFixedHeight(10)
                    self._body_layout.insertWidget(self._body_layout.count() - 1, gap)
                current_day = day
                header = QLabel(_day_label(day, today), self)
                header.setObjectName("assistantTaskLogDate")
                header.setFont(
                    theme.sans_font(theme.AUX_PX, QFont.Weight.DemiBold))
                self._body_layout.insertWidget(self._body_layout.count() - 1, header)
                self._header_widgets.append(header)
            card = _TaskRow(task, self)
            self._body_layout.insertWidget(self._body_layout.count() - 1, card)

    # ------------------------------------------------------------ 组头吸附
    def sticky_header(self):
        """钉在视口顶的那枚组头（没有钉住时是 None）。"""
        if self._sticky is None or self._sticky.isHidden() or not self._sticky.text():
            return None
        return self._sticky

    def _sync_sticky_header(self) -> None:
        """把"当前这一组"的组名钉在视口顶：滚过组头之后它不该跟着滚走。

        判定只看几何：视口坐标里，最后一个 y <= 0 的组头就是"当前组"；它的真身一旦
        滚出视口（还没到下边界），就由浮层接手显示。滚动条一动就重算，代价是一次
        遍历组头（几十个控件封顶）。
        """
        if self._sticky is None:
            return
        headers = [widget for widget in self._header_widgets if widget.isVisible()]
        if not headers:
            self._sticky.hide()
            return
        viewport = self.scroll.viewport()
        current = None
        bottom = 0
        for header in headers:
            top = header.mapTo(viewport, QPoint(0, 0)).y()
            if top <= 1:
                current = (header, top)
        if current is None:
            # 第一个组头还在下方：不需要吸附
            self._sticky.hide()
            return
        header, top = current
        bottom = top + header.height()
        self._sticky.setText(header.text())
        self._sticky.setGeometry(0, 0, viewport.width(), header.height())
        # 真身还在视口里（哪怕只露一点）时不重复画一遍
        self._sticky.setVisible(bottom <= 1)
        self._sticky.raise_()

    # ------------------------------------------------------------ 查询（测试/面板用）
    def task_count(self) -> int:
        return len(self._tasks)

    def labels(self) -> list[str]:
        """当前展示的行文案（不含日期组头/空态/错误提示）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogRow":
                out.append(widget.row_text())
        return out

    def row_widgets(self) -> list:
        """当前展示的行控件（倒序用例读它们）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogRow":
                out.append(widget)
        return out

    def day_headers(self) -> list[str]:
        """当前展示的日期组头（视觉自审与分组用例读它）。"""
        out = []
        for index in range(self._body_layout.count() - 1):
            widget = self._body_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "assistantTaskLogDate":
                out.append(widget.text())
        return out

    def empty_hint_visible(self) -> bool:
        return not self.empty_label.isHidden()
