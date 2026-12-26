# -*- coding: utf-8 -*-
"""设置页的行 / 组 / 页三件套（设置页重构 B1，零行为变化）。

一行 = 标题 + 一句说明 + 右侧控件或动作（规格 §1.0 第 3 条）。这一层存在的唯一目的是
四页共用同一份几何与同一套 objectName：B2 起「对话偏好 / 高级 / 模型 / 记忆」都改用它
组装，所以先把它做出来——本批只新建原语，一页都还没接，页面上没有任何变化。

几何全部从 `theme` 取（规格 §6.1），本模块不写死数字：

- 行最小高 `SETTINGS_ROW_MIN_H = 48`。**不是从 Kimi 的 52 抄错的数**：本窗 940×680 比
  它小，13px 行高 18 + 4 + 12px 行高 17 ≈ 39，加上下各 8 的内距就是 48 —— 这是
  "说明只占一行"时的实际最小可行值；说明换行时行自己长高，绝不裁字。
- 常规行内距上下 `SETTINGS_ROW_PAD_Y`；组内距 `GROUP_PAD_X` / `GROUP_PAD_Y`；
  组间距 `SETTINGS_GROUP_GAP`；页边距 `SETTINGS_PAGE_PAD`。
- 内容列最大宽沿用 `settings_visual.CONTENT_WIDTH`（720），页面自己居中在这一列里。

组内相邻行之间一条 1px 发丝线（`theme.LINE`，左右各内缩 `ROW_SEPARATOR_INSET`），
组与组之间**一条线都没有**，只靠 `SETTINGS_GROUP_GAP` 的留白分开（规格 §1.0 第 2 条）。

**不 import `settings.py`**：`settings.py` 反过来要用本模块，import 它就是一个循环依赖。
`settings.py` 取这里的几何令牌走的是 `from .settings_rows import ...`，所以
`ROW_SEPARATOR_INSET` **唯一一份就在这里**——"两处同名常量各存一份"的旧形态已经不在了。

样式：B1 时期组面、发丝线、三档文字色先落在 `SettingsPage` 的**页面局部样式表**上（同一
做法见 `settings.py` 给卡片打的那张局部表），理由是那一批不改任何 qss。B7 把上面那几条
规则（组面 / 发丝线 / 组标题 / 行标题 / 说明 / 页脚 / 折叠箭头）全部搬进了
`settings_visual.qss`，本模块因此**一条样式规则都不留**：字号与颜色只有那一份出处。

为什么要搬：那些规则原本是"绕过宿主泛化规则"的局部补丁，而宿主
（`settings_visual.qss`）里那条 `QWidget#assistant-settings-host QLabel { font-size: 14px }`
在文件内部就压得过裸写 `QLabel#settings-group-title`——组标题因此真的画成 13px、与行
标题同级，四页的层级一起塌掉（B4 只在模型页补了一条局部规则，另外三页一直是 13px）。
搬进 qss 后每条都带宿主前缀 + objectName（2 个 ID），才是逐条压得住的写法。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from shiboken6 import isValid as _widget_valid
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .settings_visual import CONTENT_WIDTH, column, settings_chevron

#: 组内行与行之间的发丝线左右各内缩 16。**唯一一份定义就在这里**（`settings.py`
#: 用 `from .settings_rows import ROW_SEPARATOR_INSET` 取；本模块不能反向 import 它）。
ROW_SEPARATOR_INSET = theme.SPACE_16
#: 常规组面内距
GROUP_PAD_X = 20
GROUP_PAD_Y = theme.SPACE_12
#: 折叠区与上方那一行之间（展开时才看得见）
DETAIL_GAP = theme.SPACE_8
#: 组标题 → 本组首行
GROUP_TITLE_GAP = theme.SPACE_8
#: 行标题 → 它那一句说明
ROW_TITLE_GAP = theme.SPACE_4
#: 文案列与控件列之间
ROW_COLUMN_GAP = theme.SPACE_16
#: 折叠箭头的按钮边长（20 而不是 24：它躺在标题行里，尺寸直接决定那一行的高度）
DISCLOSURE_SIZE = 20
#: 页脚条顶那条发丝线与页脚内容之间（B7b：页脚钉在滚动区外面）
FOOTER_RULE_GAP = 16
#: 判定"整宽控件行"的尺寸策略：这类控件自己占一行（多行文本框、整宽输入），行高因此自动
_STACKED_POLICIES = (
    QSizePolicy.Policy.Expanding,
    QSizePolicy.Policy.MinimumExpanding,
)

#: 设置页正文的滚动策略（B7c，四页共用这一份）。
#:
#: **竖向常驻槽位**，不是 `ScrollBarAsNeeded`：页头与组面要逐像素对齐，而两者的横轴都
#: 只由"当前页视口宽"决定。按需出现的滚动条会让可滚的页窄 8px、装得下的页宽 8px——
#: 换页时页头左右缘会跳 8px，而且无论页头跟哪一档走，都有两页差 8px。常驻槽位只占位、
#: 不改变内容与滚动能力（内容装得下时它只是一条空槽位），四页视口宽因此恒等。
SETTINGS_SCROLL_VERTICAL = Qt.ScrollBarPolicy.ScrollBarAlwaysOn
#: 横向永不出现：内容列自己封顶 `CONTENT_WIDTH` 并居中（`axis_side`），横滚条在这里
#: 只是"某一页比别的页窄 8px"的第二个来源。
SETTINGS_SCROLL_HORIZONTAL = Qt.ScrollBarPolicy.ScrollBarAlwaysOff
#: 页内滚动区那条常驻槽位的宽（`assistant_styles.qss` 的 `QScrollBar:vertical { width: 8px }`，
#: 页内宿主只给它换底色、不动宽度）。轴算术要用它：页住在块里、比块窄这一条，
#: 页头轴长就是"块 − 槽位"。写成常量是为了让轴只由宿主宽决定
#: （读页宽会在尺寸变化的半路读到中间值，见 `axis_pair_margins`）；
#: `tests/test_assistant_settings_visual_spec.py` 里有一条实测用例钉住它。
SETTINGS_SCROLL_SLOT = 8


def settings_scroll(parent: QWidget | None = None, *, name: str = "") -> QScrollArea:
    """一页正文的滚动容器（模型 / 对话偏好 / 记忆 / 高级四页共用这一个）。

    为什么要有这一处：B7c 之前"有的页自己套一层 `QScrollArea`、有的页直接挂在宿主正文
    里"，于是同一份内容轴在四页上得到两个宽度（712 / 720），页头只能对上其中一半。
    现在四页的正文都住在同一种容器里、都读同一对策略常量，视口宽因此只有一个值。

    行高与分组的几何仍归 `SettingsPage`；本函数只管容器本身（无边框、可缩、那两条策略）。
    """
    scroll = QScrollArea(parent)
    if name:
        scroll.setObjectName(name)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setVerticalScrollBarPolicy(SETTINGS_SCROLL_VERTICAL)
    scroll.setHorizontalScrollBarPolicy(SETTINGS_SCROLL_HORIZONTAL)
    bar = scroll.verticalScrollBar()
    _sync_scroll_slot(bar)
    bar.rangeChanged.connect(
        lambda _minimum, _maximum, bar=bar: _sync_scroll_slot(bar))
    return scroll


def _sync_scroll_slot(bar) -> None:
    """槽位空着（内容装得下）时把滚动条画成透明的：占位照旧，chrome 不出现。

    常驻策略的代价本来是"每页右边总有一条通高的滑块"，而那正是"这一页没东西可滚"的
    假信号。这里把"有没有可滚的内容"写成滚动条上的一个属性，视觉交给
    `settings_visual.qss` 里那两条规则（规则在 qss，判据在这里一行）。
    """
    empty = bar.maximum() <= 0
    if bar.property("scrollSlotEmpty") == empty:
        return
    bar.setProperty("scrollSlotEmpty", empty)
    bar.style().unpolish(bar)
    bar.style().polish(bar)

def _detail_holder(detail: QWidget, parent: QWidget) -> QWidget:
    """折叠区的容器：自带 `DETAIL_GAP` 的上间距，收起时整块（含间距）一起消失。

    不直接把 `detail` 塞进组/行的布局再 `addSpacing(DETAIL_GAP)`：那样间距是无条件
    的固定项，收起态也会在组底留下一段死白。
    """
    holder = QWidget(parent)
    holder.setObjectName("settings-detail")
    layout = column(holder, spacing=0, margins=(0, DETAIL_GAP, 0, 0))
    layout.addWidget(detail)
    holder.setVisible(False)
    return holder


def sync_height(widget: QWidget) -> None:
    """``widget`` 的内容显隐之后，让它自己和父布局**在这一次调用内**重算高度。

    这一处是"控件显隐后父布局缓存旧高度、留下一截死白"的**唯一**实现：行、组、页内的
    块都走它（`SettingsRow.sync_height` / `SettingsGroup.sync_height` 只是一枚同名的行/
    组入口，别在页里各写一遍）。

    为什么需要它：行与组的纵向策略都是 `Fixed`，父布局把上一次算出的 `sizeHint` 当成这
    一格的高缓存着。隐藏一个子控件只会让**自己**的布局重排，父布局那一格缓存不失效 ⇒
    提示消失后仍留着那一截空白。实测（`QT_QPA_PLATFORM=offscreen`，各 1 处）：

    - 引擎行 67 而不是 48；「旧引擎写入目录」行 75 → 97 → 仍是 97；
    - 模型页「协议」整行藏掉后「连接」组停在 287（基准 238，`[287, 287, 238]`）；
    - 标记「已删除 N 条」那一组收起折叠区后停在 136（基准 60，`[136, 136, 60]`）；
    - 记忆页「本轮记忆」整行藏掉后「记忆」组停在 208（基准 152，`[208, 208, 208, 152]`）。

    括号里那个三/四项的列表就是"要几轮 `processEvents` 才自己收回去"：2~3 轮，也就是
    用户先看到一帧（或几帧）带死白的旧高。快的那些（1 轮内）不算这一型，量过的不在此列。

    为什么不是一句 `layout().invalidate()`：`setVisible()` 自己会在这一轮**已经排进队列**
    一份 `LayoutRequest`，而 Qt 的布局激活按控件合并——这时再 `invalidate()` 只是把脏标记
    挂到那一份已在队里的请求上，它按显隐**之前**的缓存算完就把脏标记清掉，新的高因此传不
    到父布局（实测：处理器里 invalidate 后仍是 97，连 `updateGeometry()` 与"逐层往上
    invalidate"一起做也一样；那一次显隐自己的请求把这一轮占掉了）。

    所以这里做的是**两次结算**：先把队列里那份请求当场放掉（这一步用的还是旧缓存，目的
    只是清队），再逐层失效（此时队列空了，`invalidate()` 排的是一份**新**请求），再把新
    请求放掉。等本函数返回时几何已经是收回后的高，不欠事件循环一次 —— 这也是它为什么
    **不允许**退化成 `QTimer.singleShot(0, ...)`：那样页面会先画一帧带死白的旧高。

    作用域只有 ``widget`` 子树 + 祖先链：它自己的显隐不可能影响别的分支，而带 receiver 的
    `sendPostedEvents` 就是"只放这个控件的布局请求"，不会把别处的事件提前吃掉。
    """
    batch = _batch_local()
    if batch.depth > 0:
        if _widget_valid(widget) and widget not in batch.widgets:
            batch.widgets.append(widget)
        return
    _sync_height_now(widget)


def _sync_height_now(widget: QWidget) -> None:
    widgets = _height_chain(widget)
    _drain_layout_requests(widgets)
    for node in widgets:
        layout = node.layout()
        if layout is not None:
            layout.invalidate()
    for node in widgets:
        node.updateGeometry()
    _drain_layout_requests(widgets)


_HEIGHT_BATCH_TLS = threading.local()


class _BatchState:
    __slots__ = ("depth", "widgets")

    def __init__(self):
        self.depth = 0
        self.widgets: list = []


def _batch_local() -> _BatchState:
    """线程局部批状态（兼容模块级 `_HEIGHT_BATCH_DEPTH`/`_HEIGHT_BATCH_WIDGETS` 只读查看）。"""
    st = getattr(_HEIGHT_BATCH_TLS, "state", None)
    if st is None:
        st = _BatchState()
        _HEIGHT_BATCH_TLS.state = st
    return st


def __getattr__(name: str):
    if name == "_HEIGHT_BATCH_DEPTH":
        return _batch_local().depth
    if name == "_HEIGHT_BATCH_WIDGETS":
        return _batch_local().widgets
    raise AttributeError(name)


def _common_ancestor(widgets: list):
    """求脏控件的最小公共祖先；没有公共祖先返回 None（绝不退化成 common[0]）。"""
    common = []
    for w in widgets:
        try:
            if _widget_valid(w):
                common.append(w)
        except RuntimeError:
            continue
    if not common:
        return None
    node = common[0]
    while node is not None:
        try:
            if all(other is node or node.isAncestorOf(other) for other in common):
                return node
            node = node.parentWidget()
        except RuntimeError:
            return None
    return None


def _batch_target(w):
    """批内控件当前仍是可见窗口树成员（或自身就是顶层窗口）才纳入结算。"""
    try:
        if not _widget_valid(w):
            return None
        if w.parentWidget() is None and not w.isWindow():
            return None
        win = w.window()
        return win if _widget_valid(win) else None
    except RuntimeError:
        return None


def _flush_height_batch(dirty: list) -> None:
    """按顶层窗口分组分别求最小公共祖先并分别结算；找不到公共祖先时退到该组顶层窗口本身。"""
    groups: list = []
    for w in dirty:
        win = _batch_target(w)
        if win is None:
            continue
        found = next((entry for entry in groups if entry[0] is win), None)
        if found is None:
            groups.append([win, [w]])
        else:
            found[1].append(w)
    for win, members in groups:
        target = _common_ancestor(members)
        if target is None or not _widget_valid(target):
            target = win if _widget_valid(win) else None
        if target is not None and _widget_valid(target):
            _sync_height_now(target)


@contextmanager
def height_batch():
    """同步合并一段连续表单重绑里的多次 `sync_height`：批内推迟，退出时按顶层窗口分组结算。

    **批内几何推迟语义**：进入 `height_batch()` 后调用的 `sync_height` 只登记脏控件，不在批内
    中途收高——因此批内中途读取子控件高度/sizeHint 得到的可能仍是旧缓存，不能依赖它已结算；
    只有最外层批退出时（包括抛异常走 `finally` 的路径）才统一按**顶层窗口**分组求最小公共祖先
    分别同步结算一次，退出返回后满足 `sync_height`「返回即收高」的契约。

    Qt 控件只能在所属 GUI 线程操作；本原语用线程局部深度与队列，不同线程的批状态互不串扰，
    但调用方仍须只在控件所属线程调用 `sync_height` / `height_batch`。
    """
    st = _batch_local()
    outer = st.depth == 0
    if outer:
        st.widgets = []
    st.depth += 1
    try:
        yield
    finally:
        st.depth -= 1
        if outer:
            dirty = st.widgets
            st.widgets = []
            _flush_height_batch(dirty)


def _height_chain(widget: QWidget) -> list[QWidget]:
    """``widget`` 子树 + 祖先链：它的高一变，只可能牵动这几个布局。"""
    chain = [widget, *widget.findChildren(QWidget)]
    node = widget.parentWidget()
    while node is not None:
        chain.append(node)
        node = node.parentWidget()
    return chain


def _drain_layout_requests(widgets) -> None:
    """把 ``widgets`` 上已经排队的布局请求当场放掉（下一次事件循环也会放，这里提前）。"""
    for widget in widgets:
        QCoreApplication.sendPostedEvents(widget, int(QEvent.Type.LayoutRequest))


class _Disclosure(QPushButton):
    """组标题右端 / 行尾那枚折叠箭头（默认收起 = 朝下）。

    箭头复用 `settings_visual.settings_chevron()`——设置页行尾本来就是这一支笔
    （`chrome.Chevron` 的折角，12px、无杆），换一种画法就是同屏两支笔。
    """

    def __init__(self, owner_title: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self.setObjectName("settings-disclosure")
        self.setCheckable(True)
        self.setChecked(False)
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFixedSize(DISCLOSURE_SIZE, DISCLOSURE_SIZE)
        self.setAccessibleName(f"{owner_title}：展开或收起")
        self.chevron = settings_chevron(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignCenter)
        self.toggled.connect(self._sync_angle)

    def _sync_angle(self, checked: bool) -> None:
        # 90 = 朝下（收起态）、270 = 朝上（展开态），与设置页那枚 `settingMore` 一致
        self.chevron.set_angle(270 if checked else 90)


class SettingsRow(QWidget):
    """一行：标题 + 一句说明 + 右侧控件/动作（+ 可选折叠区）。

    ``control`` 与 ``action`` 都是调用方给的现成控件（下拉 / 开关 / 按钮），本类不造
    控件也不接信号——它只负责几何、读屏描述与"说明必须换行不裁字"这三件事。

    ``detail`` 是可选折叠区：给了它就多一枚行尾箭头，默认收起。
    """

    def __init__(
        self,
        title: str,
        description: str,
        control: QWidget | None = None,
        action: QWidget | None = None,
        detail: QWidget | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("settings-row")
        self.setMinimumHeight(theme.SETTINGS_ROW_MIN_H)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self.title_text = str(title)
        self.description_text = str(description)
        self.control = control
        self.action = action
        self.detail = detail
        self._detail_holder: QWidget | None = None
        self.disclosure: _Disclosure | None = None

        # 读屏：整行是"标题 + 说明"。控件自己没有可见 label，不设这条它念出来只剩
        # "组合框"，用户听不出这一行管什么。
        self.setAccessibleName(self.title_text)
        self.setAccessibleDescription(self.description_text)

        pad_y = theme.SETTINGS_ROW_PAD_Y
        self.root = column(self, spacing=0, margins=(0, pad_y, 0, pad_y))

        self.line = QWidget(self)
        self.line_layout = QHBoxLayout(self.line)
        self.line_layout.setContentsMargins(0, 0, 0, 0)
        self.line_layout.setSpacing(ROW_COLUMN_GAP)

        self.copy = QWidget(self.line)
        self.copy.setObjectName("settings-row-copy")
        copy_layout = column(self.copy, spacing=ROW_TITLE_GAP)
        self.title_label = QLabel(self.title_text, self.copy)
        self.title_label.setObjectName("settings-row-title")
        # 统一字阶：行标题 14/500，说明 13/400
        self.title_label.setFont(theme.sans_font(theme.LIST_TITLE_PX, theme.TITLE_WEIGHT))
        self.desc_label = QLabel(self.description_text, self.copy)
        self.desc_label.setObjectName("settings-row-desc")
        # 说明必须换行：行高最小 48 是"单行说明"的可行值，长文案由它自己长高
        self.desc_label.setWordWrap(True)
        self.desc_label.setFont(theme.sans_font(theme.AUX_PX, theme.BODY_WEIGHT))
        copy_layout.addWidget(self.title_label)
        copy_layout.addWidget(self.desc_label)
        self.desc_label.setVisible(bool(self.description_text))
        self.line_layout.addWidget(self.copy, 1)

        stacked = isinstance(control, QWidget) and control.sizePolicy().horizontalPolicy() in _STACKED_POLICIES
        if isinstance(control, QWidget) and not stacked:
            self.line_layout.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        if isinstance(action, QWidget):
            self.line_layout.addWidget(action, 0, Qt.AlignmentFlag.AlignVCenter)
        if detail is not None:
            self.disclosure = _Disclosure(self.title_text, self.line)
            self.line_layout.addWidget(self.disclosure, 0, Qt.AlignmentFlag.AlignVCenter)
        self.root.addWidget(self.line)

        if stacked:
            # 整宽控件行（多行文本框、整宽输入）：控件自己占一行，行高随它自动长
            self.root.addWidget(control)

        for widget in (control, action):
            if isinstance(widget, QWidget):
                if not widget.accessibleName():
                    widget.setAccessibleName(self.title_text)
                if not widget.accessibleDescription():
                    widget.setAccessibleDescription(self.description_text)

        if detail is not None:
            self._detail_holder = _detail_holder(detail, self)
            self.root.addWidget(self._detail_holder)
            self.disclosure.toggled.connect(self._sync_detail)

    def _sync_detail(self, checked: bool) -> None:
        if self._detail_holder is not None:
            self._detail_holder.setVisible(bool(checked))

    def detail_open(self) -> bool:
        return bool(self.disclosure is not None and self.disclosure.isChecked())

    def set_detail_open(self, open_: bool) -> None:
        """换折叠态（发 `toggled`，与用户点击同一条路径）。"""
        if self.disclosure is not None:
            self.disclosure.setChecked(bool(open_))

    def sync_height(self) -> None:
        """行内内容（行内提示那一句）显隐之后，让本行和父布局**在这一次调用内**重算高度。

        行入口；实现与实测理由都在模块函数 `sync_height()`（组、页内的块用它同一份）。
        """
        sync_height(self)


def _separator(parent: QWidget) -> QWidget:
    """组内相邻行之间的发丝线：1px `theme.LINE`，左右各内缩 `ROW_SEPARATOR_INSET`。"""
    holder = QWidget(parent)
    holder.setObjectName("settings-row-separator-holder")
    holder.setFixedHeight(1)
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
    layout.setSpacing(0)
    line = QFrame(holder)
    line.setObjectName("settings-row-separator")
    line.setFixedHeight(1)
    line.setFrameShape(QFrame.Shape.NoFrame)
    layout.addWidget(line)
    return holder


class SettingsGroup(QFrame):
    """一块白面 + 组标题 + 若干行 + 组内发丝线（组与组之间不画线）。

    ``detail`` 是组级折叠区：给了它就在组标题右端多一枚箭头，默认收起（规格里
    「能力声明」「诊断与数据」两组就是这么收的）。
    """

    def __init__(
        self,
        title: str,
        rows,
        detail: QWidget | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("settings-group")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self.title_text = str(title)
        self.rows = list(rows)
        self.separators: list[QWidget] = []
        self.detail = detail
        self._detail_holder: QWidget | None = None
        self.disclosure: _Disclosure | None = None
        self.header: QWidget | None = None
        self.title_label: QLabel | None = None

        self.column = column(self, spacing=0,
                             margins=(GROUP_PAD_X, GROUP_PAD_Y, GROUP_PAD_X, GROUP_PAD_Y))

        if self.title_text or detail is not None:
            self.header = QWidget(self)
            # 标题行是单行语义（标题 QLabel 不折行、heightForWidth 只算一行），纵向
            # Fixed 让它不吞父布局缓存/过渡期多给的那截高度——否则多出的空白会被
            # 塞进标题 QLabel，把它拉到两行高（记忆页异步收 pending 时实测 14 → 40）。
            self.header.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            header_layout = QHBoxLayout(self.header)
            header_layout.setContentsMargins(0, 0, 0, 0)
            header_layout.setSpacing(ROW_COLUMN_GAP)
            if self.title_text:
                self.title_label = QLabel(self.title_text, self.header)
                self.title_label.setObjectName("settings-group-title")
                self.title_label.setWordWrap(False)
                self.title_label.setSizePolicy(
                    QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
                # 组标题 14：字号取 `GROUP_TITLE_PX`；带宿主样式表时由
                # `settings_visual.qss` 统一为 500，裸构造回退保留既有 600。
                self.title_label.setFont(theme.sans_font(theme.GROUP_TITLE_PX, QFont.Weight.DemiBold))
                header_layout.addWidget(self.title_label)
            header_layout.addStretch(1)
            if detail is not None:
                self.disclosure = _Disclosure(self.title_text, self.header)
                header_layout.addWidget(self.disclosure)
            self.column.addWidget(self.header)
            self.column.addSpacing(GROUP_TITLE_GAP)

        for index, row in enumerate(self.rows):
            if index:
                # N 行 → 组内恰好 N-1 条线；行是整族加进来的，组与组之间一条都没有
                separator = _separator(self)
                self.separators.append(separator)
                self.column.addWidget(separator)
            self.column.addWidget(row)

        if detail is not None:
            self._detail_holder = _detail_holder(detail, self)
            self.column.addWidget(self._detail_holder)
            self.disclosure.toggled.connect(self._sync_detail)

    def compact_first_row(self, compact: bool) -> None:
        """整宽首行与组标题同义时，短视口把说明并到标题旁，保留控件的自然高度。"""
        row = self.rows[0]
        if compact == row.line.isHidden():
            return
        if compact:
            self.header.layout().insertWidget(1, row.desc_label)
        else:
            row.copy.layout().addWidget(row.desc_label)
        row.desc_label.setVisible(bool(row.description_text))
        row.line.setVisible(not compact)
        pad = theme.SPACE_4 if compact else GROUP_PAD_Y
        self.column.setContentsMargins(GROUP_PAD_X, pad, GROUP_PAD_X, pad)
        row_pad = 0 if compact else theme.SETTINGS_ROW_PAD_Y
        row.root.setContentsMargins(0, row_pad, 0, row_pad)
        row.setMinimumHeight(0 if compact else theme.SETTINGS_ROW_MIN_H)
        row.sync_height()
        self.sync_height()

    def _sync_detail(self, checked: bool) -> None:
        if self._detail_holder is None:
            return
        self._detail_holder.setVisible(bool(checked))
        # 折叠区显隐改变**本组**的高：组是 Fixed 策略，父布局缓存了上一次的 sizeHint，
        # 光靠 `setVisible` 收不回去（见模块函数 `sync_height` 的实测）。
        self.sync_height()

    def sync_height(self) -> None:
        """折叠区 / 组内行显隐之后，让本组和父布局**在这一次调用内**重算高度。

        组与行是同一个缺陷，只是被缓存的那一格换成组自己：折叠区收起来之后组停在展开态
        的高上（实测 136 而不是 60，要再跑 2 轮 `processEvents` 才收），那一截死白画在
        组底、组标题下面。实现与理由见模块函数 `sync_height()`。
        """
        sync_height(self)

    def detail_open(self) -> bool:
        return bool(self.disclosure is not None and self.disclosure.isChecked())

    def set_detail_open(self, open_: bool) -> None:
        if self.disclosure is not None:
            self.disclosure.setChecked(bool(open_))


def axis_side(width: int) -> int:
    """内容轴两侧的留白：内容列封顶 `CONTENT_WIDTH`，宽出来的那一截平均分给两边。

    页（`SettingsPage`）、钉在底部的页脚条（`PinnedFooterBar`）与页头（`ContentAxis`）
    共用这一份算术：三处各写一遍，就会在某个窗口宽度上错开几像素——940 下页在这里算
    24、页脚条那里算 31，同一枚「保存」就与上面的控件对不齐。
    """
    pad = theme.SETTINGS_PAGE_PAD
    spare = width - 2 * pad - CONTENT_WIDTH
    return pad + max(0, spare) // 2


def axis_margins(width: int, *, top: int = 0, bottom: int = 0) -> tuple[int, int, int, int]:
    """内容轴上的一块该用的四边距：左右都取 `axis_side(width)`，上下由调用方给。"""
    side = axis_side(width)
    return side, top, side, bottom


def axis_pair_margins(host_width: int, nav_width: int, *,
                      content: int = CONTENT_WIDTH) -> tuple[int, int]:
    """**导航与内容列作为一整块**在宿主里居中：返回 ``(导航左移, 内容列右留白)``。

    为什么不是两段各自居中（2026-11-22，设计 §2）：改前导航贴死宿主左缘、内容列在
    "导航右侧"那一段里单独居中，1440 窗口下中间因此空出 298px——读起来是两块互不相干的
    版面（左侧几个分类、右侧一叠卡片），而不是一页。现在导航先挪到 ``(宿主 − 导航 − 内容)
    // 2``，内容列紧跟着它，右边留同样一段，中间那 24px 是页面自己的页边距。

    输入只有**宿主的宽与定宽导航**（都是尺寸变化任何时刻都成立的值）：这里不读页宽、
    也不读视口——1440→940 那一拍读到的是被挤扁的中间值，按它算出的偏移会被写死
    （`axis_block_margins` 那次事故）。窄档放不下 720 时内容列撑满（返回值 0/0），
    与居中之前逐像素一致。
    """
    host = max(0, int(host_width))
    nav = max(0, int(nav_width))
    block = min(max(0, host - nav), int(content))
    spare = max(0, host - nav - block)
    lead = spare // 2
    return lead, max(0, spare - lead)


class ContentAxis(QWidget):
    """横向内容轴的一块：自己封顶 `CONTENT_WIDTH`，左右留白只由 `axis_side()` 算。

    页头（`settings_host.SettingsHost` 那一行标题/返回/关闭）用它，正文那一列用
    `SettingsPage`：两边是**同一份**算术。B7a 把宿主的内距改成 0（"那一圈留白只有页面
    一个出处"）之后，页头仍写着 `SETTINGS_PAGE_PAD`、本身又是整个右列的宽，于是页头右缘
    比组面右缘正好多出一个页边距（1440 窗口实测 920 vs 872）。

    B7c 再修一次（原文按**内容列外框**的宽算，720）：正文住在页内滚动区里，视口比外框
    窄一条滚动条（720 → 712），组面的右缘因此内缩 8px，而页头还在按 720 算——四页里
    有两页左右差 8。现在轴长由调用方按**当前可见页的视口宽**喂进来（`set_axis_width`），
    与 `SettingsPage` 收到的是同一个数，两边逐像素相等。

    2026-11-22（设计 §2）：居中对象换成**导航 + 内容列这一整块**（`axis_pair_margins`），
    偏移落在导航前面，内容列在右列里的位置恒为 0——所以页头不需要任何占位，它与页面
    左缘逐像素相同。三个数（导航偏移 / 页内距 / 页头轴长）仍然是"一个出处"，不是三份
    算术。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._axis_width = CONTENT_WIDTH
        self.setFixedWidth(CONTENT_WIDTH)

    def axis_width(self) -> int:
        """当前轴长（`SettingsHost` 与用例都读它；没有页可选时是 `CONTENT_WIDTH`）。"""
        return self._axis_width

    def set_axis_width(self, width: int) -> None:
        """把轴长设成当前可见页的视口宽（≤ `CONTENT_WIDTH`）。

        宽度是**定死**的（`setFixedWidth`），不是"封顶"：这一列比 `CONTENT_WIDTH` 宽的
        时候多出来的那截没有意义，页头必须与页面等宽才不会右缘错开。
        """
        width = max(1, min(int(width), CONTENT_WIDTH))
        if width == self._axis_width:
            return
        self._axis_width = width
        self.setFixedWidth(width)
        self.apply_axis()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.apply_axis()

    def apply_axis(self) -> None:
        """把两侧留白写进自己的布局（第一次上屏前也要先写一次，见调用方）。"""
        layout = self.layout()
        if layout is None:
            return
        layout.setContentsMargins(*axis_margins(self.width()))


class SettingsPage(QWidget):
    """一页：页边距 + 居中内容列 + 组间距（+ 可选的行内附注）。

    ``groups`` 是 `SettingsGroup` 序列（规格「一页 ≤3 组」）。``footer`` 是页面最下面那一块
    **行内附注**（「高级」页的写盘失败说明——它本来就在滚动内容里，用户滚到那里才看得见）。
    带动作的页脚（未保存标记 + 状态行 + 唯一那枚「保存」）**不住这里**：它由
    `PinnedFooterBar` 钉在滚动区外面（B7b）。
    """

    def __init__(self, groups, footer: QWidget | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settings-page")
        # 整页的字号兜底：这一层自己只用 12 / 13 / 14 三档（第四档 20 是设置宿主的页
        # 标题，不归本页）。设在页面这一层，子控件没显式设字号时继承这一档 ——
        # "整页不出现第五种字号"因此是机制，不是巧合。
        self.setFont(theme.sans_font(theme.AUX_PX, theme.BODY_WEIGHT))

        self.groups = tuple(groups)
        self.footer = footer

        pad = theme.SETTINGS_PAGE_PAD
        top = theme.SETTINGS_PAGE_TOP_PAD
        self.outer = column(self, spacing=0, margins=(pad, top, pad, top))

        # 内容列封顶 720：宽出来的部分全部加进左右留白（见 `_apply_axis`）。
        # 不用"两侧 stretch + 列"的写法——实测那样列只拿到自己的 sizeHint（520），
        # 因为多余的空间会先按 stretch 全部分给两枚 stretch 项。
        self.column_widget = QWidget(self)
        self.column_widget.setObjectName("settings-page-column")
        self.column_widget.setMaximumWidth(CONTENT_WIDTH)
        self.column = column(self.column_widget, spacing=theme.SETTINGS_GROUP_GAP)
        for group in self.groups:
            self.column.addWidget(group)
        if isinstance(footer, QWidget):
            if not footer.objectName():
                footer.setObjectName("settings-page-footer")
            self.column.addWidget(footer)
        self.column.addStretch(1)
        self.outer.addWidget(self.column_widget)
        #: 页自己 Resize 之后要通知谁（页头与 `PinnedFooterBar` 各自注册一个；可以是空表）。
        #: B7c 从"一个槽位 `on_resize`"改成列表：页头也要跟住页宽，而页脚早就在用了。
        self._resize_listeners: list = []
        self._apply_axis()

    def add_resize_listener(self, listener) -> None:
        """注册一个"页宽变了"的回调（页头 / 页脚条各一个）。

        用回调而不用 `installEventFilter`：过滤器会把页面的每一个事件（滚、画、hover…）
        都送进一次 Python，而这里只需要"宽度变了"这一个信号。
        """
        if listener not in self._resize_listeners:
            self._resize_listeners.append(listener)

    def remove_resize_listener(self, listener) -> None:
        """摘掉一个回调（重复摘不抛）。"""
        if listener in self._resize_listeners:
            self._resize_listeners.remove(listener)

    def resizeEvent(self, event):  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._apply_axis()
        for listener in list(self._resize_listeners):
            listener()

    def _apply_axis(self) -> None:
        """页内左右留白 = `axis_side(页宽)`（页比 720 窄时它就是 `SETTINGS_PAGE_PAD`）。

        **整块居中不在这里**："导航 + 内容列落在宿主的哪一段"由
        `axis_pair_margins()` 在宿主那一层决定（`SettingsHost._apply_content_axis`），
        页面只管自己那两圈页边距。两个函数同一个模块、同一套算术：页面不必、也不许
        再猜一次自己该往右挪多少。
        """
        top = theme.SETTINGS_PAGE_TOP_PAD
        self.outer.setContentsMargins(*axis_margins(self.width(), top=top, bottom=top))


class PinnedFooterBar(QWidget):
    """钉在设置正文底部的页脚条：内容**不随**滚动区滚动（B7b）。

    为什么需要它：`SettingsPage` 原来把页脚当页面里的最后一块，七个模型时模型页总高
    874、正文可视 755，那枚「保存」就落在滚动区之外——用户得滚到底才看得见（原话
    「现在还没法保存」）。页脚搬到这里之后，滚动区里只剩组面，页脚条在它下面一动不动。

    几何与页面同一份算术（`axis_side`）：左缘与页面左缘对齐；页面在滚动区里、页脚条
    不在，所以右边要多让出滚动条占掉的那几像素。与滚动内容之间是一条 `theme.LINE`
    发丝线（`QFrame#settings-pinned-rule`，样式在 `settings_visual.qss` 里），与页面
    其它分隔同一档。

    B7d 之后内容块在可用区域里居中，页脚条住在块里面，**跟着一起挪**：它这一层不用
    知道偏移是多少，所以"页脚 == 组面左右缘"仍然只有页宽这一个输入
    （`tests/test_assistant_settings_visual_spec.py` 那条页脚用例按三档宽度判等）。
    """

    def __init__(self, footer: QWidget, *, page: SettingsPage,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settings-pinned-footer")
        self._page = page
        self.rule = QFrame(self)
        self.rule.setObjectName("settings-pinned-rule")
        self.rule.setFixedHeight(1)
        self.rule.setFrameShape(QFrame.Shape.NoFrame)
        self.footer = footer
        layout = column(self, spacing=FOOTER_RULE_GAP,
                        margins=(0, 0, 0, theme.SETTINGS_PAGE_PAD))
        layout.addWidget(self.rule)
        layout.addWidget(footer)
        # 页宽会独立于本控件变一次：滚动条因为内容变高而出现/消失时，页窄了 8px、本控件
        # 没动，`resizeEvent` 不响。所以跟住页自己的 resize —— 用页面上这份回调列表
        # （页头也注册了一个），**不用 `installEventFilter(self)`**：过滤器会把页面的每一
        # 个事件（滚、画、hover…）都送进一次 Python，而这条件只需要"页宽变了"一个信号。
        page.add_resize_listener(self._apply_axis)
        self._apply_axis()

    def resizeEvent(self, event):  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._apply_axis()

    def _apply_axis(self) -> None:
        layout = self.layout()
        if layout is None:
            return
        page_width = self._page.width()
        side = axis_side(page_width)
        # 滚动条占掉的那条只让右边让出来：两边因此与页面外缘逐像素对齐。
        spare = max(0, self.width() - page_width)
        layout.setContentsMargins(side, 0, side + spare, theme.SETTINGS_PAGE_PAD)
