# -*- coding: utf-8 -*-
"""助手面板的**常驻侧栏**（10-26 骨架回接，2026-11-01 ops5.5 评审唯一一刀）。

为什么是独立模块：`panel.py` 扛着 8116 行的骨架预算
（`tests/test_architecture.py::test_c_line_structural_line_budgets`），而"侧栏有哪些
块、每块多宽多高"是一件**新的**职责，不该长在骨架里，也不该靠压行去凑数。

本模块只管**这块表面与它的几何**：品牌、新对话、搜索、会话列表、底部两个入口。
会话数据（读盘 / 过滤 / 改名 / 删除 / 活动标记 / 正文检索）仍然归 `panel.py`——那里
是"会话"这条业务的家，侧栏只是它的一个视图。所以这里的控件由面板**接线**，不自己读盘。

一条自绘零件都不复制：品牌是 `chrome.PetAvatar`（桌宠软件图标圆裁切），搜索/设置/任务
三枚图标是 `chrome.tinted_icon`（共享矢量线稿），会话行的选中底与行内按钮是
`chrome.RailItemDelegate` + `chrome.rail_row_actions`（画与点共用同一份几何）。

宽度策略只有两档，且是**纯函数**（`sidebar_width`）：208；860–1099 的窄端收 200。
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .chrome import (
    GROUP_PATH_ROLE,
    GROUP_ROLE,
    HOVER_ROW_PROPERTY,
    PetAvatar,
    RailItemDelegate,
    tinted_icon,
)

#: 底部入口的「当前页」动态属性（QSS 里是 `[active="true"]`）。写入布尔值，
#: Qt 的属性选择器按 `toString()` 与 `true`/`false` 两态比较。
ACTIVE_PAGE_PROPERTY = "active"

#: 宽端与窄端的侧栏宽度。
SIDEBAR_WIDTH = 208
SIDEBAR_WIDTH_NARROW = 200
#: 窄端的**上界**（含）：860–1099 取 200，1100 起回到 208。窗口设计下限是 860，
#: 再窄也只有这一档——不引入第三个值。
SIDEBAR_NARROW_MAX = 1099

#: 新对话那一行的高度（比会话行 34 高 2px：它是**动作**，不是一条会话）。
NEW_SESSION_HEIGHT = 36

#: 底部两个入口的高度与图标边长（与 `.rail-row` 的 34 分成两级：入口是路由，不是数据）。
ENTRY_HEIGHT = 32
ENTRY_ICON = 15


def sidebar_width(panel_width: int) -> int:
    """面板宽度 → 侧栏宽度（208，窄端 200）。宽度取不到时按宽端给。"""
    try:
        width = int(panel_width)
    except (TypeError, ValueError):
        return SIDEBAR_WIDTH
    return SIDEBAR_WIDTH_NARROW if width <= SIDEBAR_NARROW_MAX else SIDEBAR_WIDTH


def _norm_workspace(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return text.lower()


def _workspace_short_label(path: str) -> str:
    text = str(path or "").strip()
    if not text:
        return "其他对话"
    try:
        name = Path(text).name
        if name.lower() == "desktop":
            return "桌面"
        return name or text
    except Exception:  # noqa: BLE001
        return text


def _session_time_group(updated_at: str, today) -> str:
    try:
        stamp = datetime.fromisoformat(str(updated_at or ""))
    except ValueError:
        return "更早"
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    try:
        local = stamp.astimezone()
    except (ValueError, OSError):
        return "更早"
    return "今天" if local.date() == today else "更早"


def group_sessions_for_rail(metas, *, current_workspace: str = "", today=None) -> list[tuple[str, list]]:
    """侧栏会话分组：有工作区信息时按工作区分区，否则退回「今天 / 更早」。"""
    items = list(metas or ())
    if not items:
        return []
    has_workspace = any(str(getattr(meta, "workspace", "") or "").strip() for meta in items)
    if not has_workspace:
        day = datetime.now().astimezone().date() if today is None else today
        buckets: dict[str, list] = {"今天": [], "更早": []}
        for meta in items:
            buckets[_session_time_group(getattr(meta, "updated_at", ""), day)].append(meta)
        return [(name, members) for name, members in buckets.items() if members]

    current_norm = _norm_workspace(current_workspace)
    by_norm: dict[str, list] = {}
    display_path: dict[str, str] = {}
    for meta in items:
        raw_ws = str(getattr(meta, "workspace", "") or "").strip()
        norm = _norm_workspace(raw_ws)
        by_norm.setdefault(norm, []).append(meta)
        if norm and norm not in display_path:
            display_path[norm] = raw_ws

    # 排序：当前工作区优先，其次其他非空工作区按最近活动顺序，最后未绑定工作区的「其他对话」
    ordered_norms: list[str] = []
    if current_norm and current_norm in by_norm:
        ordered_norms.append(current_norm)
    for norm in by_norm:
        if norm and norm != current_norm:
            ordered_norms.append(norm)
    if "" in by_norm:
        ordered_norms.append("")

    # 短名冲突消歧：不同路径同名时拼上父目录名
    raw_labels = {norm: _workspace_short_label(display_path.get(norm, "")) for norm in ordered_norms if norm}
    counts: dict[str, int] = {}
    for label in raw_labels.values():
        counts[label] = counts.get(label, 0) + 1

    groups: list[tuple[str, list]] = []
    for norm in ordered_norms:
        if not norm:
            groups.append(("其他对话", by_norm[""]))
            continue
        label = raw_labels[norm]
        if counts.get(label, 0) > 1:
            parent = Path(display_path[norm]).parent.name
            if parent:
                label = f"{parent}/{label}"
        groups.append((label, by_norm[norm]))
    return groups


def _entry_button(parent: QWidget, text: str, icon_name: str, object_name: str) -> QPushButton:
    """底部入口（设置 / 任务记录）：矢量图标 + 文字，整行可点。"""
    button = QPushButton(text, parent)
    button.setObjectName(object_name)
    button.setFixedHeight(ENTRY_HEIGHT)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setIcon(tinted_icon(button, icon_name, theme.INK_MUTED, ENTRY_ICON))
    button.setIconSize(QSize(ENTRY_ICON, ENTRY_ICON))
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setFlat(True)
    button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    button.setAccessibleName(text)
    return button


class AssistantSidebar(QFrame):
    """常驻侧栏：品牌 / 新对话 / 搜索 / 会话列表 / 底部设置与任务记录。

    会话列表的**数据**由面板灌（`refresh_sessions`），这里只提供控件与几何；委托
    `RailItemDelegate` 负责选中底、相对时间和行内按钮，悬停命中的判定仍在面板
    （`rail_row_actions` 是两边共用的同一处几何）。

    三个动作信号（新对话 / 设置 / 任务记录）从按钮发出，面板接线到它自己的导航入口——
    侧栏不认识"页"，也就不会自己造出第二条导航路径。

    第四条信号是**组头被点**（`workspace_group_activated`）：组头是面板按工作区插进列表
    的那一行，侧栏只认识自己画出来的那串字，所以它只把这一下转成信号；"切到哪个工作区"
    归面板（它才持有 `current_workspace` 与会话归属）。
    """

    new_session_requested = Signal()
    settings_requested = Signal()
    task_log_requested = Signal()
    #: 组头被点：参数是屏上那个组名（路径与会话归属都在面板，侧栏不复制一份）。
    workspace_group_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None, *,
                 pet_window=None, config=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-rail")
        self.setFixedWidth(SIDEBAR_WIDTH)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        #: 正文检索的结果区（面板建好后插进来；没插之前这里是 None）
        self.fulltext_results = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 0, 10, 10)
        layout.setSpacing(8)
        self._layout = layout

        layout.addWidget(self._build_brand(pet_window=pet_window, config=config))

        self.new_session_button = QPushButton("新对话", self)
        self.new_session_button.setObjectName("assistant-new-session")
        # 加号是共享矢量线稿（`add`），不是文字字符：字形的形状和基线由字体决定，
        # 与面板里其它图标不是同一支笔（2026-10-31 ops5.5 UI 评审同一条纪律）。
        self.new_session_button.setIcon(
            tinted_icon(self.new_session_button, "add", theme.PRIMARY_DEEP, 14))
        self.new_session_button.setIconSize(QSize(14, 14))
        self.new_session_button.setFixedHeight(NEW_SESSION_HEIGHT)
        self.new_session_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_session_button.setAutoDefault(False)
        self.new_session_button.setDefault(False)
        self.new_session_button.setAccessibleName("新对话")
        self.new_session_button.clicked.connect(
            lambda *_a: self.new_session_requested.emit())
        layout.addWidget(self.new_session_button)

        self.session_search = QLineEdit(self)
        self.session_search.setObjectName("assistant-session-search")
        self.session_search.setPlaceholderText("搜索会话")
        self.session_search.setClearButtonEnabled(True)
        self.session_search.setMaxLength(64)
        self.session_search.addAction(
            tinted_icon(self.session_search, "search", theme.INK_MUTED, 14),
            QLineEdit.ActionPosition.LeadingPosition)
        self.session_search.setAccessibleName("搜索会话")
        layout.addWidget(self.session_search)

        self.sessions_heading = QLabel("会话", self)
        self.sessions_heading.setObjectName("assistant-rail-heading")
        layout.addWidget(self.sessions_heading)

        # 搜索非空时的「找到 N 条」：没有搜索时整行收掉，不占位（分组标题由列表自己画）。
        self.recent_label = QLabel("", self)
        self.recent_label.setObjectName("assistant-rail-label")
        self.recent_label.setFont(theme.sans_font(theme.AUX_PX))
        self.recent_label.hide()
        layout.addWidget(self.recent_label)

        self.session_list = QListWidget(self)
        self.session_list.setObjectName("assistant-session-list")
        self.session_list.setFrameShape(QFrame.Shape.NoFrame)
        self.session_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.session_list.setWordWrap(False)
        # 选中/悬停的高亮条由委托自绘（QSS 的 ::item 画不出圆角 + 行内按钮）
        self.session_list.setItemDelegate(RailItemDelegate(self.session_list))
        self.session_list.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.session_list.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.session_list.setMouseTracking(True)
        self.session_list.setProperty(HOVER_ROW_PROPERTY, -1)
        # 组头那一行不是会话，点它的意图是"切到这个工作区"：侧栏只把这一下转成信号
        # （Panel 的鼠标过滤器在组头行上返回 False，事件照常落到列表，这条连接才有效）。
        self.session_list.itemClicked.connect(self._on_session_item_clicked)
        layout.addWidget(self.session_list, 1)
        # 没有会话时给一句安静的提示（不是一片空）；它是列表视口的子控件
        self.rail_empty = QLabel("还没有会话", self.session_list.viewport())
        self.rail_empty.setObjectName("assistant-rail-empty")
        self.rail_empty.move(12, 6)
        self.rail_empty.hide()

        self._tail = QWidget(self)
        tail_layout = QVBoxLayout(self._tail)
        tail_layout.setContentsMargins(0, 8, 0, 0)
        tail_layout.setSpacing(2)
        self.settings_button = _entry_button(
            self._tail, "设置", "settings", "assistant-rail-settings")
        self.settings_button.clicked.connect(
            lambda *_a: self.settings_requested.emit())
        self.task_log_button = _entry_button(
            self._tail, "任务记录", "todo", "assistant-rail-tasklog")
        self.task_log_button.clicked.connect(
            lambda *_a: self.task_log_requested.emit())
        # 2026-11-11 D3.3（评审第三节 7）：旧数据迁移是一次性维护动作，不再常驻侧栏——
        # 它与「设置」「任务记录」平级占一行，是天天看得见的噪音。入口搬进设置页的
        # 高级一层（`settings.AssistantSettingsDrawer.migration_requested`），页本身不动。
        tail_layout.addWidget(self.settings_button)
        tail_layout.addWidget(self.task_log_button)
        layout.addWidget(self._tail)

    # ---- 品牌 ------------------------------------------------------------
    def _build_brand(self, *, pet_window=None, config=None) -> QWidget:
        """品牌行：桌宠软件图标 36 + wordmark。高度与主区细头同为 56 → 两列顶边对齐。"""
        brand = QWidget(self)
        brand.setObjectName("assistant-rail-brand")
        brand.setFixedHeight(theme.HEADER_HEIGHT)
        row = QHBoxLayout(brand)
        row.setContentsMargins(2, 0, 2, 0)
        row.setSpacing(10)
        self.brand_mark = PetAvatar(
            theme.AVATAR_BRAND, brand, pet_window=pet_window, config=config)
        self.wordmark = QLabel("肥鱼助手", brand)
        self.wordmark.setObjectName("assistant-wordmark")
        row.addWidget(self.brand_mark, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.wordmark, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        return brand

    # ---- 由面板接线 ------------------------------------------------------
    def attach_search_results(self, widget: QWidget) -> None:
        """把**正文检索结果区**插到会话列表下面（面板建它，本模块只给位置）。

        插进布局而不是包一层容器：`SessionSearchResults` 自己开合（空查询时 `hide()`），
        而 QBoxLayout 不给隐藏项分配空间，于是"没有查询 = 列表吃满整列"与"有查询 = 列表
        收到内容高度、结果区吃剩下的"这两种状态共用同一份布局，不需要第二套显隐逻辑。
        """
        index = self._layout.indexOf(self.session_list)
        self._layout.insertWidget(index + 1, widget, 1)
        self.fulltext_results = widget

    def apply_width(self, panel_width: int) -> int:
        """按面板宽度把侧栏收到 208 / 200（幂等：值没变就不动几何）。"""
        width = sidebar_width(panel_width)
        if self.width() != width:
            self.setFixedWidth(width)
        return width

    def set_settings_unsaved(self, dirty: bool, *, label: str, tip: str,
                            dirty_label: str, dirty_tip: str) -> None:
        """设置入口上的**未保存**标记（入口搬进侧栏，标记跟着搬，不许多一个入口）。"""
        text = dirty_label if dirty else label
        if self.settings_button.text() != text:
            self.settings_button.setText(text)
        self.settings_button.setToolTip(dirty_tip if dirty else tip)
        self.settings_button.setAccessibleName(text)

    def sync_new_session(self, *, busy: bool, reason: str, tip: str) -> None:
        """「新对话」忙时禁用并**说明原因**（与从前同一条规矩）。"""
        self.new_session_button.setEnabled(not busy)
        self.new_session_button.setToolTip(reason or tip)
        self.new_session_button.setAccessibleDescription(reason or tip)

    def query_focused(self) -> bool:
        return self.session_search.hasFocus()

    def _on_session_item_clicked(self, item) -> None:
        """会话行 → 什么都不做；组头行 → 报出那个**工作区路径**（切工作区归面板）。

        组头行在面板里是 `NoItemFlags`（不可选中、不挂行内按钮），但 Qt 仍会为它发
        `itemClicked`，所以这条转义是活的。信号参数是路径而不是组名：组名会被消歧改写、
        空工作区会被并成「其他对话」，只有成员身上那一格是真的（`chrome.GROUP_PATH_ROLE`）。
        """
        if item is None or not item.data(GROUP_ROLE):
            return
        # 只报**路径**：组名是给人看的（可能被消歧成「父目录/名」、空工作区会并成
        # 「其他对话」），拿它去切工作区会切到一个不存在的目录。没有路径就不发信号——
        # 面板那边会用「这个目录不存在」把用户挡一下，那不是这里该制造的情况。
        path = str(item.data(GROUP_PATH_ROLE) or "").strip()
        if path:
            self.workspace_group_activated.emit(path)

    def entry_for_page(self, page: str):
        """页 → 底部入口（对话页没有入口，返回 None；测试/探针的只读接缝）。"""
        return {
            "settings": self.settings_button,
            "task_log": self.task_log_button,
        }.get(str(page or ""))

    def sync_active_page(self, page: str) -> None:
        """按**当前页**点亮底部入口（设置 / 任务记录各一条，对话页两条都灭）。

        幂等：值没变就一个字节都不动（`_show_page` / `back_to_conversation` 每次切页都
        调它）。改完要 `unpolish/polish`——Qt 的属性选择器只在 polish 时求值，光
        `setProperty` 屏上不会变。
        """
        target = self.entry_for_page(page)
        for button in (self.settings_button, self.task_log_button):
            active = button is not None and button is target
            if bool(button.property(ACTIVE_PAGE_PROPERTY)) == bool(active):
                continue
            button.setProperty(ACTIVE_PAGE_PROPERTY, bool(active))
            style = button.style()
            if style is not None:
                style.unpolish(button)
                style.polish(button)
            button.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        # 侧栏空白处按住 = 拖窗：它和细头一样是外壳的"背景带"。
        if event.button() == Qt.MouseButton.LeftButton:
            starter = getattr(self.window(), "_start_window_move", None)
            if callable(starter) and starter():
                event.accept()
                return
        super().mousePressEvent(event)
