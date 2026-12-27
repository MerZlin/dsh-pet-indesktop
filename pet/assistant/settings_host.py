# -*- coding: utf-8 -*-
"""设置页的**页内宿主**：顶部横向分类 + 居中的当前分类正文。

模型、对话与工作区、能力与工具、记忆用页签正文，顶栏负责切换；本机与诊断复用旧抽屉。

## 「工具管理」是「高级」的二级页（设置页重构 B6）

它原来是一个并列分类：`panel.py` 那一行 `open_category("skills")` 把 `_current` 写成
`skills`，而 `_sync_nav` 只认 4 个按钮 ⇒ **顶部一个都不高亮**、页头却写着「工具管理」——
用户没法回答"我现在在哪"。规格 §1.6 因此把技能 / MCP 两页定成「高级」的二级页：

* 顶部始终高亮「高级」（`_current` 只写 `drawer`，`subpage()` 才报 `skills`）；
* 页内多一行面包屑 `高级 · 工具管理`，开头一枚「返回高级」；
* `panel.py` 那一行一个字都不用改——入口合法，翻成二级页由本模块内部做。

## 页头与页标题不归本模块（2026-11-26）

页头（标题 + 忙时那一行 + 停止 + 「返回对话」）只有一份实现，在
`panel._build_aux_page` 里，设置 / 任务记录 / 旧数据迁移三张辅助页共用。本模块此前把
「返回对话」与忙时那一行搬进自己那一行、再把面板页头 `hide()`，于是同一颗按钮在设置页与
任务记录页差了 71px 横向 / 9px 纵向、字号 13 对 12、页头分隔线一个有、一个没有，页内还
多出一行与顶部选中项重复的分类名（「模型」出现两次）。现在本模块只管**顶部导航 + 正文**：
上面那一行从"页头"降级成"二级页面包屑 + 保存回执"，一级页上面包屑整条收起。

## 当前项怎么标

Qt 没有 `aria-current`，所以三样一起给（规格 §1.2）：`setChecked(True)`（`[active="true"]`
的样式钩子）、`setProperty("active", True)`（QSS 属性选择器）、
`setAccessibleName("记忆（当前）")`（读屏与测试都读得到）。三样都由
`SettingsHost._sync_nav` 一处写，别处不许单独改其中一样。

## 保存语义

本模块不写配置：只布置各页现有保存入口，并在收到成功信号后显示轻量反馈。

## 键盘范围（S 批次）

顶部导航的 ←→/Home/End 只在栏内换项并同步选中，↑↓ 原地不动，Enter/Space 激活；Tab/Shift+Tab
只循环当前可见且可用的交互控件（含「返回对话」/二级返回），跳过隐藏页、禁用控件与滚动容器；
Enter 激活按钮、Esc 在二级页返回按钮/导航上先退一级，页内表单自己的 Esc 优先。规则由
`KeyboardScope` 统一承接，迁移页复用同一套键盘范围工具。

## 只有一层滚动

正文住在四块页内容器里（`settings_rows.settings_scroll`），不在外面那一层。面板给每张辅助
页都造了一只 `QScrollArea#assistant-page-scroll`，设置页只把它当**框**用：`_pin_body` 把
正文高写成视口高，它因此恒不可滚（`maximum() == 0`）。理由与实测数字见 `_pin_body`。
"""

from __future__ import annotations

import logging
import weakref
from dataclasses import dataclass

import shiboken6

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .settings_rows import (
    SETTINGS_SCROLL_SLOT,
    ContentAxis,
    axis_pair_margins,
    settings_scroll,
)
from .settings_visual import CONTENT_WIDTH, SaveNotice, column, stylesheet
from . import settings_copy, theme

log = logging.getLogger(__name__)

#: 分类键（`select()` 与 `current_category()` 的取值，也是信号参数）。
CATEGORY_MODELS = "models"
CATEGORY_EXEC = "exec"
CATEGORY_MEMORY = "memory"
#: 鱼群（F1 Task 3）：一页配置偏好，住在同一扇设置页里。执行链在 F2/F3，这一页只存配置。
CATEGORY_FISH = "fish"
CATEGORY_SKILLS = "skills"
CATEGORY_MCP = "mcp"
#: 本机与诊断复用本地配置页。
CATEGORY_DRAWER = "drawer"

DEFAULT_CATEGORY = CATEGORY_MODELS


@dataclass(frozen=True)
class SettingsCategory:
    """一个分类：键与显示名。"""

    key: str
    title: str


#: 顺序 = `ai_settings.PAGE_TITLES` + 三页 extra + 本页那一类。分类名逐字等于窗口里的
#: 页名（`_tab_index` 按它找页），改名会当场抛，不会静默落到第一页。
CATEGORIES: tuple[SettingsCategory, ...] = (
    SettingsCategory(CATEGORY_MODELS, "模型"),
    SettingsCategory(CATEGORY_EXEC, "对话偏好"),
    SettingsCategory(CATEGORY_MEMORY, "记忆"),
    SettingsCategory(CATEGORY_FISH, "鱼群"),
    SettingsCategory(CATEGORY_DRAWER, "高级"),
)

#: 非一级页：由高级页内的入口进入，不在主导航再占一个“工具管理”。
CATEGORY_TITLES = {item.key: item.title for item in CATEGORIES}
CATEGORY_TITLES[CATEGORY_SKILLS] = "工具管理"

#: 横向分类不占正文侧列；保留这个几何入口给内容轴计算。
NAV_WIDTH = 0
NAV_ITEM_HEIGHT = 36
#: 正文底部留白（页脚条自己还有一条 `SETTINGS_PAGE_PAD`，这一项是滚动区外框的下内距）。
BODY_BOTTOM_PAD = 20

#: 分类 → 窗口里的页名。记忆 / 技能 / MCP 那几页的名字由 `agent_pages` /
#: `ai_settings_entry` 给，这里照抄会漂，所以 `_tab_index` 用**窗口自己的**
#: `tabs.tabText()` 反查。
TAB_TITLE = {
    CATEGORY_MODELS: "模型与连接",
    CATEGORY_EXEC: "对话偏好",
    CATEGORY_SKILLS: "能力与工具",
    CATEGORY_MEMORY: "记忆",
    #: 与 `fish_settings.PAGE_TITLE` 逐字相同（页签文字由这一页自己加上去）。
    CATEGORY_FISH: "鱼群",
}

_NAV_OBJECT = "assistant-settings-nav"
_NAV_ITEM_OBJECT = "assistant-settings-nav-item"

#: 切回这一页时要在**页面对象**上重读一次的那几个（其余页面读一次就够：它们的值有
#: 明确的保存动作，重读等于把用户没存的东西吞掉）。属性名是 `ai_settings_entry` 挂的。
_RELOAD_ATTR = {CATEGORY_MEMORY: "memory_widget", CATEGORY_FISH: "fish_widget"}

#: 分类 → 窗口上那一个 `SettingsPage` 的属性名（页头轴长按它的视口宽算；记忆页的形状
#: 不同——它是 `memory_widget.page_view`，由 `_axis_page` 单独取）。
_AXIS_ATTR = {
    CATEGORY_MODELS: "model_page",
    CATEGORY_EXEC: "execution_page",
    CATEGORY_FISH: "fish_page",
}


def category_titles() -> list[str]:
    """顶部分类的显示名（按屏上顺序）。"""
    return [category.title for category in CATEGORIES]


def _is_tab_target(widget, *, scope: QWidget | None = None) -> bool:
    """是否是 Tab 应停下来的可见交互控件（滚动容器不算）。"""
    if not isinstance(widget, QWidget):
        return False
    if isinstance(widget, QScrollArea):
        return False
    policy = widget.focusPolicy()
    if policy == Qt.FocusPolicy.NoFocus or not (policy & Qt.FocusPolicy.TabFocus):
        return False
    if not widget.isEnabled():
        return False
    if scope is not None:
        return bool(widget.isVisibleTo(scope))
    return bool(widget.isVisible())


def _collect_focusables(root: QWidget, *, scope: QWidget) -> list[QWidget]:
    """按 Qt 原生焦点链收集当前页可见可聚焦控件（尊重 setTabOrder 与表单动作序）。"""
    if not isinstance(root, QWidget):
        return []
    allowed = {id(widget) for widget in root.findChildren(QWidget)}
    out: list[QWidget] = []
    added: set[int] = set()

    def add(widget: QWidget) -> None:
        if id(widget) in added or not _is_tab_target(widget, scope=scope):
            return
        added.add(id(widget))
        out.append(widget)

    add(root)
    guard: set[int] = {id(root)}
    node = root.nextInFocusChain()
    while isinstance(node, QWidget) and node is not root and id(node) not in guard:
        guard.add(id(node))
        if id(node) in allowed:
            add(node)
        node = node.nextInFocusChain()
    # 画面外的兜底（正常焦点链已覆盖同一窗口的所有控件）。
    extras = [widget for widget in root.findChildren(QWidget)
              if id(widget) not in added and _is_tab_target(widget, scope=scope)]
    if extras:
        origin = scope
        extras.sort(key=lambda w: (w.mapTo(origin, QPoint(0, 0)).y(),
                                   w.mapTo(origin, QPoint(0, 0)).x()))
        out.extend(extras)
    return out


def _scroll_into_view(widget: QWidget) -> None:
    """把聚焦控件完整滚入每个祖先滚动区视口（Qt 自带只保证贴到边缘）。"""
    node = widget.parentWidget()
    while node is not None:
        if isinstance(node, QScrollArea):
            viewport = node.viewport()
            if widget.isVisibleTo(node) and viewport is not None:
                box = widget.rect().translated(widget.mapTo(viewport, QPoint(0, 0)))
                bounds = viewport.rect()
                margin = 8
                vbar = node.verticalScrollBar()
                if box.height() >= bounds.height() - 2 * margin:
                    delta = box.top() - (bounds.top() + margin)
                elif box.top() < bounds.top() + margin:
                    delta = box.top() - (bounds.top() + margin)
                elif box.bottom() > bounds.bottom() - margin:
                    delta = box.bottom() - (bounds.bottom() - margin)
                else:
                    delta = 0
                if delta:
                    vbar.setValue(vbar.value() + delta)
                hbar = node.horizontalScrollBar()
                if box.width() >= bounds.width() - 2 * margin:
                    hdelta = box.left() - (bounds.left() + margin)
                elif box.left() < bounds.left() + margin:
                    hdelta = box.left() - (bounds.left() + margin)
                elif box.right() > bounds.right() - margin:
                    hdelta = box.right() - (bounds.right() - margin)
                else:
                    hdelta = 0
                if hdelta:
                    hbar.setValue(hbar.value() + hdelta)
        node = node.parentWidget()


class KeyboardScope(QObject):
    """设置/迁移页共用的键盘范围：Tab 循环、Enter 激活、Esc 分层、IME 让路。

    为什么装在 ``QApplication`` 上：Qt 的 Tab 焦点链会经过 ScrollArea 与隐藏页，
    还会绕去窗口顶栏；要让 Tab 只在当前页的可见交互之间循环，必须在事件抵达
    目标控件之前接管。过滤器随宿主销毁（QObject 父子关系）自动摘除。
    """

    def __init__(self, owner: QWidget, *, contains, order, escape=None) -> None:
        super().__init__(owner)
        self._owner = owner
        self._contains = contains
        self._order = order
        self._escape = escape
        self._ime: weakref.WeakSet = weakref.WeakSet()
        self._app = QApplication.instance()
        if self._app is not None:
            self._app.installEventFilter(self)
        owner.destroyed.connect(self._detach)

    def _detach(self, *_args) -> None:
        app, self._app = self._app, None
        self._owner = None
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:  # noqa: BLE001 - 应用退出期对象可能已先走
                pass

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        owner = self._owner
        if (self._app is None or owner is None
                or not shiboken6.isValid(owner) or not owner.isVisible()):
            if owner is not None and not shiboken6.isValid(owner):
                self._detach()
            return False
        etype = event.type()
        if etype == QEvent.Type.InputMethod:
            if isinstance(watched, QWidget):
                if str(event.preeditString() or ""):
                    self._ime.add(watched)
                else:
                    self._ime.discard(watched)
            return False
        if etype == QEvent.Type.FocusOut:
            if isinstance(watched, QWidget) and watched in self._ime:
                self._ime.discard(watched)
            return False
        if etype != QEvent.Type.KeyPress:
            return False
        if not isinstance(watched, QWidget) or not self._contains(watched):
            return False
        if QApplication.activePopupWidget() is not None:
            return False
        if watched in self._ime:
            return False
        key = event.key()
        mods = event.modifiers()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if mods & ~Qt.KeyboardModifier.KeypadModifier:
                return False
            if isinstance(watched, QAbstractButton) and watched.isEnabled():
                watched.click()
                return True
            return False
        if key == Qt.Key.Key_Escape and mods == Qt.KeyboardModifier.NoModifier:
            if self._escape is not None and self._escape(watched):
                return True
            return False
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            if mods & ~(Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.KeypadModifier):
                return False
            backward = key == Qt.Key.Key_Backtab or bool(
                mods & Qt.KeyboardModifier.ShiftModifier)
            targets = self._order()
            if not targets:
                return False
            try:
                index = targets.index(watched)
            except ValueError:
                index = -1
            if index < 0:
                target = targets[-1] if backward else targets[0]
            else:
                target = targets[(index + (-1 if backward else 1)) % len(targets)]
            target.setFocus(Qt.FocusReason.BacktabFocusReason if backward
                            else Qt.FocusReason.TabFocusReason)
            _scroll_into_view(target)
            # 新展开的表单会在同一拍里长高，布局落定后再补一次入视口。
            QTimer.singleShot(0, target, lambda widget=target: _scroll_into_view(widget))
            return True
        return False


class _NavItem(QPushButton):
    """分类行：可选中、属性/可访问名双给当前态，方向键只在这一栏内移动。"""

    def __init__(self, category: SettingsCategory, parent: QWidget, host=None):
        super().__init__(category.title, parent)
        self.category_key = category.key
        self._host = host
        self.setObjectName(_NAV_ITEM_OBJECT)
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(NAV_ITEM_HEIGHT)
        self.setToolTip(f"{category.title}（设置页顶部分类）")
        self.setAccessibleName(category.title)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        """方向键限定在顶部栏：←→/Home/End 换项，↑↓ 原地不动。"""
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
            if self._host is not None:
                self._host._move_nav(self.category_key, key)
            event.accept()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if self._host is not None:
                self._host.select(self.category_key)
            event.accept()
            return
        super().keyPressEvent(event)


class SettingsHost(QWidget):
    """顶部横向分类 + 居中正文的页内设置宿主（见模块文档）。"""

    #: 用户换了分类（参数是分类键）。
    category_changed = Signal(str)

    def __init__(self, config, *, drawer, body: QWidget, parent: QWidget | None = None,
                 link=None, probe=None, rail: QWidget | None = None) -> None:
        """将既有设置抽屉和面板正文滚动区放入同一个设置宿主。

        ``rail`` 是面板的 96px 品牌栏（`panel.AssistantSidebar`），所有页面保持可见；
        进入设置时只收起覆盖在主区上的按需会话库。
        """
        super().__init__(parent)
        self.setObjectName("assistant-settings-host")
        self._config = config
        #: `chrome.widget_config` 沿父链找 `.config`：设置子页（记忆/模型列表等）
        #: 据此用同一配置根取当前生效令牌，而不是全局默认根。
        self.config = config
        self.setStyleSheet(stylesheet(self._config))
        self._link = link
        self._probe = probe
        #: 下一页的「高级」正文（`AssistantSettingsDrawer`，一个 `SettingsPage`）：
        #: 页头轴长要按它的视口宽算（`_axis_page`）。
        self._drawer = drawer
        self._body = body
        self._rail = rail
        self._ai_window = None
        self._current = ""
        #: 二级页（空 = 停在一级页）。今天只有 `skills` 一个：它是「高级」的二级页。
        self._subpage = ""
        self._buttons: dict[str, _NavItem] = {}

        content = body.widget()
        layout = content.layout()
        # 横向一律 0：每一页自己就是 `SettingsPage`，它的 24 页边距才是那一圈留白
        # （`SETTINGS_PAGE_PAD`）。宿主再加一圈就是 48——940 窗口下白丢 48px，正文列
        # 因此永远到不了 `CONTENT_WIDTH`。上面那一行（面包屑 + 回执）走的是同一份横向
        # 算术（`settings_rows.ContentAxis`：封顶 720 + `axis_side()`），量的是**当前页的
        # 视口宽**（`_sync_header_axis`），不是这一列的外框宽——正文住在页内滚动区里，
        # 视口比外框窄一条滚动条，按外框算右缘就会多出那 8px。
        layout.setContentsMargins(0, 0, 0, BODY_BOTTOM_PAD)
        body.viewport().setObjectName("assistant-settings-viewport")
        body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 外层滚动框只当框用：键盘焦点归可见控件，Tab 不在这里停靠。
        body.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        body.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)

        row = QVBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self._nav_lead = QWidget(self)
        self._nav_lead.setObjectName("assistant-settings-nav-lead")
        self._nav_lead.setFixedWidth(0)
        row.addWidget(self._build_nav(self))
        column_widget = QWidget(self)
        row.addWidget(column_widget, 1)
        main = column(column_widget, spacing=0)

        header = ContentAxis(column_widget)
        self.header = header
        header_layout = column(header, spacing=0)
        header_column = QWidget(header)
        header_column.setObjectName("assistant-settings-header")
        heading = QHBoxLayout(header_column)
        self._heading = heading
        heading.setSpacing(8)
        #: 二级页的「返回高级」：只有站在二级页上才出现（一级页这一行左侧没有第二枚按钮）
        self._back = QPushButton(settings_copy.ADVANCED_BACK, header_column)
        self._back.setObjectName("assistant-settings-subpage-back")
        self._back.setAutoDefault(False)
        self._back.setCursor(Qt.CursorShape.PointingHandCursor)
        self._back.clicked.connect(self._return_to_advanced)
        self._back.hide()
        heading.addWidget(self._back, 0, Qt.AlignmentFlag.AlignVCenter)
        # 二级页的面包屑（`高级 · 工具管理`）。**不是页标题**：本页的标题是面板页头
        # 那颗「助手设置」，分类在哪由顶部高亮回答。一级页上它整条收起——这正是原来
        # 「模型」在一页里出现两次（顶部选中项 + 页内标题）的那一处。
        # objectName 仍是 `assistant-settings-title`：16/500 那条字阶规则写在
        # `settings_visual.qss` 里，本批不动样式表，改名会让它失配。
        self._subpage_crumb = QLabel(header_column)
        self._subpage_crumb.setObjectName("assistant-settings-title")
        self._subpage_crumb.hide()
        heading.addWidget(self._subpage_crumb, 1, Qt.AlignmentFlag.AlignVCenter)
        self.save_notice = SaveNotice(header_column)
        self.save_notice.presence_changed.connect(self._sync_heading)
        self.category_changed.connect(self._sync_heading)
        heading.addWidget(self.save_notice, 0, Qt.AlignmentFlag.AlignVCenter)
        header_layout.addWidget(header_column)
        # 布局刚建好时还没人 resize 过它：先按同样一条算术写一次边距（`resizeEvent` 之后
        # 每次宽度变化都会再写）。
        header.apply_axis()
        # 页头住在滚动区外，但复用正文块的居中偏移，保证二级页面包屑也与组面同轴。
        header_row = QHBoxLayout()
        self._header_row = header_row
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(0)
        header_row.addWidget(header)
        header_row.addStretch(1)
        main.addLayout(header_row)
        main.addWidget(body, 1)

        content_column = QWidget(content)
        content_column.setMaximumWidth(CONTENT_WIDTH)
        self._content_column = content_column
        # 可用区域这一层：内容块在它里面居中（左右偏移 = `axis_block_margins` 的头一项）。
        # 单独一层是为了守住"宿主不叠第二圈留白"这条既有契约——正文外框的内距仍是 0，
        # 居中的位移只住在这里，页宽本身一像素都没变。
        block_holder = QWidget(content)
        block_holder.setObjectName("assistant-settings-block")
        self._block_layout = column(block_holder, spacing=0)
        self._block_layout.addWidget(content_column)
        layout.addWidget(block_holder)
        self._content = column(content_column, spacing=16)

        self._drawer_page = QWidget(content_column)
        self._drawer_page.setObjectName("assistant-settings-page-drawer")
        # 高级页的 _apply_axis 只留左右边距，顶部由宿主补齐，与其他 SettingsPage 一致。
        drawer_layout = column(self._drawer_page, spacing=0, margins=(0, theme.SETTINGS_PAGE_PAD, 0, 0))
        drawer_layout.addWidget(drawer)
        drawer.use_inline_layout()
        drawer.settings_saved.connect(self.save_notice.show_saved)
        drawer_layout.addStretch(1)
        # 「高级」页与另外三页住同一种滚动容器（B7c）。它以前直接挂在宿主正文里、靠外层
        # 那一条滚动条滚，于是它的页宽是 720 而模型页是 712——页头只能对上其中一半。
        self._drawer_scroll = settings_scroll(content_column, name="ai-settings-page-drawer")
        self._drawer_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._drawer_scroll.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._drawer_scroll.setWidget(self._drawer_page)
        self._content.addWidget(self._drawer_scroll, 1)
        #: 页头横向轴跟随的页（四页各注册一个"页宽变了"回调）。
        self._axis_pages: list = []
        self._watch_page(drawer)
        self.select(DEFAULT_CATEGORY)
        self._pin_body()
        # 兜底：任何一条路径让外层重新长出可滚范围（今天唯一入口是"正文 hfw 比视口高"，
        # 比如页头哪天变了高），当场钉回去一次。这样"外层恒不可滚"不依赖上面三处调用点
        # 把路径都数全；范围正常时它每次都看一眼 `maximum` 就返回。
        self._body.verticalScrollBar().rangeChanged.connect(self._on_body_range_changed)
        # 面包屑或回执显隐会改变正文视口高度，宿主本身却不一定收到 resizeEvent。
        self._body.viewport().installEventFilter(self)
        # 键盘范围：Tab 只循环当前可见交互、Enter 激活按钮、Esc 在二级页先退一级、IME 让路。
        self._keyboard_scope = KeyboardScope(
            self, contains=self._key_contains, order=self._key_order,
            escape=self._key_escape)
        #: 设置宿主自己也盯同一配置根的覆盖层：即使单独挂载（不经过面板热重载回调），
        #: 原子替换 theme.json 后仍会重套外层与子页局部 QSS。
        self._theme_watcher = None
        if self._config is not None:
            self._theme_watcher = theme.watch_user_theme(
                self._config, self.refresh_theme, owner=self)

    # ------------------------------------------------------------------ 主题热加载
    def refresh_theme(self) -> None:
        """按当前 config 根重套宿主样式，并刷新已挂载子页/控件的局部 QSS 与自绘。"""
        self.setStyleSheet(stylesheet(self._config))
        theme.refresh_theme_widgets(self)
        self.update()

    # ------------------------------------------------------------------ 外层不再滚
    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        """只认外层视口的尺寸变化（其余事件原样放行，不进 Python 第二次）。"""
        if obj is self._body.viewport() and event.type() == QEvent.Type.Resize:
            self._pin_body()
        return super().eventFilter(obj, event)

    def _pin_body(self) -> None:
        """把正文的高钉在外层视口的**同一个数**上：外层那只 `assistant-page-scroll` 是面板
        给每张辅助页都造的滚动框，设置页只把它当框用——滚动只发生在下面四页各自的页内容器
        里（`settings_rows.settings_scroll`）。

        为什么非钉不可：`QScrollArea` 在正文布局带 height-for-width 时会拿 **hfw 高**给正文
        定高，而不是视口高。模型页那一列的 hfw 实测 550/564、视口 535/495 ⇒ 外层留下 15/69px
        的滚动范围（首屏那枚「保存」被推出可视区）；切页那一两拍里两个子页同时在册，hfw 868
        ⇒ 373px。写成 `maximumHeight = 视口高` 之后，那一次 `boundedTo(max)` 会把 hfw 收回
        来，范围恒为 0。

        量点为什么是**视口**：宿主的 `resizeEvent` 到达时视口已经是新高度了（实测 940→1440
        那一拍视口 755、宿主 818 同时到），所以这一处不需要再排队一次事件循环。
        """
        content = self._body.widget()
        height = self._body.viewport().height()
        if content is None or height <= 0 or content.maximumHeight() == height:
            return
        content.setMaximumHeight(height)

    def _on_body_range_changed(self, _minimum: int, maximum: int) -> None:
        """外层一旦出现可滚范围就把它收回去（见 `_pin_body` 的兜底说明）。"""
        if maximum > 0:
            self._pin_body()

    # ------------------------------------------------------------------ 整页宽
    def _dismiss_session_library(self) -> None:
        """进入设置时收起主区浮层；96px 品牌栏本身始终保留。"""
        rail = self._rail
        if rail is not None and rail.session_library.isVisible():
            rail.session_library.dismiss()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._dismiss_session_library()
        # 进页把正文高重新钉回视口高（离页期间窗口可能被缩放过）。外层滚动位置这一步
        # 不用另外归零：外层没有正文、范围恒 0，Qt 自己会把值夹回 0（用例另有一条
        # `value == 0` 钉住"从对话页带着偏移进来"那种情形）。
        self._pin_body()

    def _sync_heading(self) -> None:
        # 空行也保留横轴，才能随窗口缩放。正文自带页边距，行间不再叠加间距。
        occupied = self._subpage or self.save_notice.text()
        self._heading.setContentsMargins(0, theme.SETTINGS_PAGE_PAD if occupied else 0, 0, 0)

    # ------------------------------------------------------------------ 页头横向轴
    def _axis_page(self):
        """当前可见页里、页头要与之对齐的那一块（`None` = 这一屏量不到）。

        四页各给一个 `SettingsPage`（模型 / 对话偏好 / 记忆 / 高级）；二级页给页签里
        **滚动区视口**那一块——它们不在四页的对齐契约里，但轴长仍得有个真实来源，而且必须是
        视口宽（外框比视口多一条常驻槽位，按外框量页头就会多 8px）。
        """
        if self._subpage:
            return self._inner_page(self.ai_window().tabs.currentWidget())
        if self._current == CATEGORY_DRAWER:
            return self._drawer
        window = self.ai_window()
        if self._current == CATEGORY_MEMORY:
            return getattr(getattr(window, "memory_widget", None), "page_view", None)
        return getattr(window, _AXIS_ATTR.get(self._current, ""), None)

    @staticmethod
    def _inner_page(page: QWidget) -> QWidget:
        """页签里那一块如果自己是一层滚动区，就取它视口里那一页（页宽 == 视口宽）。"""
        inner = page.widget() if isinstance(page, QAbstractScrollArea) else None
        return inner if inner is not None else page

    def _available_width(self) -> int:
        """正文可用宽：横向分类不占侧列，只扣除兼容几何入口 `_nav_width()`。"""
        return max(0, self.width() - self._nav_width())

    def _axis_width(self) -> int:
        """页头轴长 = 当前页的**视口宽**，由可用宽推出来（与偏移同一份输入）。

        页宽不是一个独立变量：内容块封顶 `CONTENT_WIDTH`（`_content_column`），页住在块里
        的 `settings_scroll` 中、比块窄一条常驻槽位（`settings_rows.SETTINGS_SCROLL_SLOT`），
        所以它就是 ``min(可用宽, CONTENT_WIDTH) − 槽位``。

        为什么不量：量到的是"这一帧的中间值"。1440→940 那一拍里页宽**根本没变**（两档的
        块都是 720、页都是 712），页因此不会再发一次 resize，量出来的中间值（实测 212）
        就被 `setFixedWidth` 钉死了——页头缩成 212 宽，再也不会自己回来。
        `tests/test_assistant_settings_visual_spec.py` 里那条对齐用例仍按真实页宽判等，
        推导偏了它会先红。
        """
        return max(1, min(self._available_width(), CONTENT_WIDTH) - SETTINGS_SCROLL_SLOT)

    def _sync_header_axis(self) -> None:
        """把当前页的视口宽写进页头的轴，并把内容块摆到可用区域的中线上。

        换页 / 页宽变化 / 窗口缩放都走这一处：页头与正文读的是同一个页宽，所以"两边逐
        像素对齐"与"整块居中"是同一次计算的两个结果，不会各自漂。
        """
        self.header.set_axis_width(self._axis_width())
        self._apply_content_axis()

    def _apply_content_axis(self) -> None:
        """顶部横向分类下方，720px 正文块在宿主里居中。

        输入只有**宿主宽**（尺寸变化的任何时刻都成立）：不读正文视口、不读页宽——量到的
        是这一帧的中间值，按它写下去的偏移会被钉死（`axis_block_margins` 那次事故）。
        算术在 `settings_rows.axis_pair_margins()` 一处：`PinnedFooterBar` 与四个页面都在
        内容块**里面**，跟着块一起走；页头在滚动区外面，复用同一对左右偏移。
        """
        lead, right = axis_pair_margins(self.width(), self._nav_width())
        if self._nav_lead.width() != lead:
            self._nav_lead.setFixedWidth(lead)
        current = self._block_layout.contentsMargins()
        header = self._header_row.contentsMargins()
        if (header.left(), header.right()) != (lead, right):
            self._header_row.setContentsMargins(lead, 0, right, 0)
        if (current.left(), current.right()) == (lead, right):
            return
        self._block_layout.setContentsMargins(lead, 0, right, 0)

    def _watch_page(self, page) -> None:
        """让页头跟住这一页的 `resizeEvent`（每页一次；不是 `SettingsPage` 就跳过）。

        页头挂在滚动区**外面**，滚动条的有无只改变页那一层的宽、不给页头发事件，
        所以页头必须由页面自己唤醒——与 `PinnedFooterBar` 用的是同一份回调列表。
        """
        add = getattr(page, "add_resize_listener", None)
        if not callable(add) or page in self._axis_pages:
            return
        self._axis_pages.append(page)
        add(self._sync_header_axis)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._sync_header_axis()
        self._pin_body()

    # ------------------------------------------------------------------ 键盘范围
    def _panel_back_button(self):
        """面板页头那枚「返回对话」（宿主单独挂载时没有，返回 None）。"""
        node = self.parentWidget()
        while node is not None:
            getter = getattr(node, "page_back_button", None)
            if callable(getter):
                try:
                    return getter()
                except Exception:  # noqa: BLE001 - 取不到按钮不拦键盘
                    log.info("取不到面板返回按钮（忽略）", exc_info=True)
                    return None
            node = node.parentWidget()
        return None

    def _key_contains(self, watched: QWidget) -> bool:
        if watched is self or self.isAncestorOf(watched):
            return True
        back = self._panel_back_button()
        return bool(back is not None and watched is back and back.isVisible())

    def _active_page_root(self):
        if self._subpage:
            window = self.ai_window()
            return window.tabs.currentWidget()
        if self._current == CATEGORY_DRAWER:
            return self._drawer_page
        window = self.ai_window()
        return window.tabs.currentWidget()

    def _key_order(self) -> list[QWidget]:
        """当前页可见交互的 Tab 顺序：返回按钮 → 二级返回 → 顶部分类 → 当前页控件。"""
        targets: list[QWidget] = []
        seen: set[int] = set()

        def add(widget, *, scope):
            if widget is None or id(widget) in seen:
                return
            if not _is_tab_target(widget, scope=scope):
                return
            seen.add(id(widget))
            targets.append(widget)

        add(self._panel_back_button(), scope=None)
        for button in self._buttons.values():
            add(button, scope=self)
        add(self._back, scope=self)
        root = self._active_page_root()
        if root is not None:
            for widget in _collect_focusables(root, scope=self):
                add(widget, scope=self)
        return targets

    def _key_escape(self, watched: QWidget) -> bool:
        """二级页先退一级；页内表单/控件自己的 Esc（如取消编辑）优先消费。"""
        if not self._subpage:
            return False
        if watched is self._back or watched in self._buttons.values():
            self._return_to_advanced()
            return True
        return False

    def _move_nav(self, key: str, key_code) -> None:
        keys = [item.key for item in CATEGORIES]
        if key not in keys:
            return
        index = keys.index(key)
        if key_code == Qt.Key.Key_Left:
            index = max(0, index - 1)
        elif key_code == Qt.Key.Key_Right:
            index = min(len(keys) - 1, index + 1)
        elif key_code == Qt.Key.Key_Home:
            index = 0
        elif key_code == Qt.Key.Key_End:
            index = len(keys) - 1
        target_key = keys[index]
        button = self._buttons.get(target_key)
        if button is None:
            return
        button.setFocus(Qt.FocusReason.OtherFocusReason)
        if target_key != self._current or self._subpage:
            self.select(target_key)

    # ------------------------------------------------------------------ 导航
    def _nav_width(self) -> int:
        """横向分类不占正文侧列，内容轴只需要扣除这块保留宽度。"""
        return NAV_WIDTH

    def _build_nav(self, parent: QWidget) -> QWidget:
        nav = QWidget(parent)
        nav.setObjectName(_NAV_OBJECT)
        nav.setFixedHeight(48)
        row = QHBoxLayout(nav)
        row.setContentsMargins(24, 8, 24, 0)
        row.setSpacing(4)
        for category in CATEGORIES:
            item = _NavItem(category, nav, self)
            item.clicked.connect(lambda _checked=False, key=category.key: self.select(key))
            self._buttons[category.key] = item
            row.addWidget(item)
        row.addStretch(1)
        self.nav = nav
        return nav

    def _sync_nav(self) -> None:
        """把"当前是哪一类"三样一起写进控件（`checked` / `active` / 可访问名）。"""
        for key, button in self._buttons.items():
            title = next(item.title for item in CATEGORIES if item.key == key)
            active = key == self._current
            button.setChecked(active)
            button.setProperty("active", active)
            button.setAccessibleName(f"{title}（当前）" if active else title)
            # 属性变了要重新走一遍样式表，否则 `[active="true"]` 那条规则不会落到屏上。
            button.style().unpolish(button)
            button.style().polish(button)

    # ------------------------------------------------------------------ 切换
    def category_titles(self) -> list[str]:
        """顶部分类的显示名（按屏上顺序；测试与自审读它）。"""
        return [item.title for item in CATEGORIES]

    def current_category(self) -> str:
        """当前分类的键（站在二级页上时是**它的一级页**——`skills` 永远是 `drawer`）。"""
        return self._current

    def subpage(self) -> str:
        """当前二级页的键（`""` = 停在一级页）。今天只有 `skills` 一个。"""
        return self._subpage

    def select(self, key: str) -> None:
        """切到某一类（`key` 必须是 `CATEGORIES` 里的键；未知键直接抛，不静默停着）。

        `skills` 是「高级」的**二级页**（规格 §1.6）：顶部仍然高亮「高级」，页内多一行
        `高级 · 工具管理` 的面包屑与一枚「返回高级」。`panel.py` 那一行
        `open_category("skills")` 因此一个字都不用改——它是合法入口，翻成二级页由这里做。

        一级页**不写标题**：页标题归面板页头（`panel._build_aux_page`），分类身份由顶部
        选中项回答。两处都写就是同一句话在一页里说两遍。
        """
        known = set(CATEGORY_TITLES)
        if key not in known:
            raise KeyError(f"没有这个设置分类：{key!r}（有：{sorted(known)}）")
        if key == CATEGORY_SKILLS:
            self._show_tools_subpage()
            return
        page = self._page_for(key)
        self._drawer_scroll.setVisible(page is self._drawer_scroll)
        if self._ai_window is not None:
            self._ai_window.setVisible(page is self._ai_window)
        self._current = key
        self._subpage = ""
        self._back.hide()
        self._subpage_crumb.clear()
        self._subpage_crumb.hide()
        self._sync_nav()
        self._sync_header_axis()
        self.category_changed.emit(key)

    def _show_tools_subpage(self) -> None:
        """进「高级 › 工具管理」这一层（顶部高亮「高级」，`_current` 不写成 `skills`）。"""
        page = self._page_for(CATEGORY_SKILLS)
        self._drawer_scroll.setVisible(page is self._drawer_scroll)
        if self._ai_window is not None:
            self._ai_window.setVisible(page is self._ai_window)
        self._current = CATEGORY_DRAWER
        self._subpage = CATEGORY_SKILLS
        self._sync_nav()
        self._subpage_crumb.setText(settings_copy.ADVANCED_SUBPAGE_TOOLS)
        self._subpage_crumb.show()
        self._back.show()
        self._back.setFocus()
        self._sync_header_axis()
        self.category_changed.emit(CATEGORY_SKILLS)

    def _return_to_advanced(self) -> None:
        self.select(CATEGORY_DRAWER)
        trigger = self._drawer.findChild(QPushButton, "assistantAiSettingsBtn")
        if trigger is not None:
            trigger.setFocus()

    def _page_for(self, key: str) -> QWidget:
        """这一类的正文控件（其余分类由装配好的窗口承载，切换的是它的页签）。"""
        if key == CATEGORY_DRAWER:
            return self._drawer_scroll
        window = self.ai_window()
        window.tabs.setCurrentIndex(self._tab_index(window, key))
        if key == CATEGORY_EXEC:
            window.web_search.refresh_web_search()
        # 切回来要重读一次：面板一直开着，记忆与会话可能在这期间变了（W16-ENTRY 那条
        # 「再点一次入口必须真的重查一次」的同一条规则）。读不到由页面自己写在状态行。
        #
        # 有草稿的页走 `refresh_if_clean()`：**事实可以刷新，草稿不能动**。这条规则本来
        # 住在面板级（`panel.open_settings`：用户没保存的草稿归控件所有，重开这一页不许
        # 替他撤销），鱼群页此前是唯一例外——切一趟分类回来，改动与「有未保存的改动」那行
        # 字一起消失。丢弃只发生在用户自己按「撤销改动」时（`fish_settings.discard_draft`）。
        widget = getattr(window, _RELOAD_ATTR.get(key, ""), None)
        refresh = getattr(widget, "refresh_if_clean", None)
        if not callable(refresh):
            refresh = getattr(widget, "reload", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:  # noqa: BLE001 - 失败的原因由页面写在状态行，不在这里吞成功
                log.info("设置页 %s 重读失败（页面会自己说明原因）", key, exc_info=True)
        return window

    @staticmethod
    def _tab_index(window, key: str) -> int:
        """按**窗口自己的页名**找页签；改名了当场抛，不许静默落到第一页。"""
        title = TAB_TITLE[key]
        for index in range(window.tabs.count()):
            if window.tabs.tabText(index) == title:
                return index
        raise KeyError(
            f"页签里没有「{title}」（现在有："
            f"{[window.tabs.tabText(i) for i in range(window.tabs.count())]}）")

    # ------------------------------------------------------------------ 五页
    def ai_window(self):
        """装配好的页签（没有就装配一次；**不显示成一个窗口**，它住在本宿主里）。"""
        if self._ai_window is not None:
            return self._ai_window
        from . import ai_settings_entry

        window = ai_settings_entry.assemble(
            self, config=self._config, link=self._link, probe=self._probe, include_goal=False)
        # 它本来是 `QDialog`：进页面之前先把"我是窗"这件事摘掉，再交给布局。
        window.setWindowFlags(Qt.WindowType.Widget)
        window.tabs.tabBar().hide()
        window.setProperty("settingsEmbedded", True)
        window.setStyleSheet("")
        # 页签里的滚动区也不占 Tab 位：Tab 只在当前可见页的交互控件之间走。
        for area in window.findChildren(QScrollArea):
            area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            viewport = area.viewport() if hasattr(area, "viewport") else None
            if viewport is not None:
                viewport.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._content.addWidget(window, 1)
        window.saved.connect(self.save_notice.show_saved)
        window.web_search.save_succeeded.connect(self.save_notice.show_saved)
        execution = getattr(window, "execution_page", None)
        if execution is not None:
            execution.goal_autocontinue_resumed.connect(self._goal_autocontinue_resumed)
        window.hide()
        self._ai_window = window
        # 三页在窗口里各是一个 `SettingsPage`（记忆页的是 `memory_widget.page_view`）：
        # 页头要跟住它们各自的视口宽，所以这里逐页注册回调（每页一次，重复调用无副作用）。
        self._watch_page(getattr(window, "model_page", None))
        self._watch_page(getattr(window, "execution_page", None))
        self._watch_page(getattr(getattr(window, "memory_widget", None), "page_view", None))
        self._attach_fish_page(window)
        # 子页在挂进宿主之前就已构造：此时父链才连到 `.config`，补一次刷新让局部
        # QSS（记忆/模型列表）一开始就拿这个配置根的令牌。
        self.refresh_theme()
        return window

    def _attach_fish_page(self, window) -> None:
        """把「鱼群」这一页挂进**同一扇**设置页（F1 Task 3）。

        为什么在这里而不是 `ai_settings_entry.extra_pages`：那一份是"工具面与记忆页"的
        装配处，而鱼群页要跟**这一扇**页签的客户端共用一份 `AiSettingsClient`（同一个
        CAS、同一条 mutationId 纪律），所以由持有窗口的宿主挂一行。窗口那边一行都不用改。
        """
        from . import fish_settings

        client = getattr(window, "_client", None)
        fish = fish_settings.build_deferred_widget(
            client, on_saved=window.reload, parent=window)
        window.tabs.addTab(fish.tab, fish_settings.PAGE_TITLE)
        window.fish_widget = fish
        window.fish_page = fish.page_view
        # 模型页存完之后，鱼群页**刷新事实**（同一份 `harness.connections` 文档）——
        # 但用户还没保存的草稿不许被这一下吞掉（`refresh_if_clean`，2026-11-23）。
        window.saved.connect(fish.refresh_if_clean)
        self._watch_page(fish.page_view)

    # ------------------------------------------------------------------ 面板钩子
    def _goal_autocontinue_resumed(self) -> None:
        """自动续作开关 off→on：请求控制器按引擎当前事实重读等着的目标。

        这里只转交事件，不发起回合：开关仍关着时控制器自己挡回；逐条 `goal.read` 之后
        才决定，受 `_pending` 并发闸与目标的真实暂停/取消约束，也不会重复排队。
        """
        from .ai_settings_entry import host_of

        controller = getattr(host_of(self), "goal_autocontinue", None)
        if controller is not None:
            controller.reconsider()

    def open_category(self, key: str = CATEGORY_MODELS) -> None:
        """从别处（高级页那一行「管理…」、空态那一条建议）跳到某一类。

        `open_category("skills")` 仍然合法：它进的是「高级 › 工具管理」这个二级页
        （顶部高亮「高级」），不是第五个并列分类。
        """
        self.select(key)
