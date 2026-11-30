# -*- coding: utf-8 -*-
"""记忆列表控件（设置页重构 B5，规格 §4.1 / §4.3）。

## 为什么是一行一个 widget，而不是一张表

这一页原来用两张 `QTableWidget`（主表 + 回收站表）：四列、隐藏表头、`ResizeToContents`，
外加三行只为了把格子里那枚按钮的画法压平的 qss 补丁。四列里真正有信息的是两列——正文
与"作用域 · 来源 · 时间"；剩下的两列（作用域、观察时间）本来就是次行的组成部分。表格把
这两列摊成竖线切开的格子，于是"一条记忆"在屏上读起来像四个不相干的字段。

规格 §4.1 因此定成列表行：**主行**是正文（14px，双击就地改），**次行**是
`作用域 · 来源 · 时间`（+ 可选状态词，12px `INK_3`），**右侧**一枚动作（`删除` / `恢复`；
只读的行只有两个字 `只读` + 悬停说明）。容器是 `QScrollArea` + 每行一个 widget，**不**自绘
delegate：delegate 要自己接管换行、编辑态、焦点与读屏，而这次要解决的只是"一行读成一句话"。

## 判据一个字都不在这里

能不能就地改走 `MemoryPage.editable_reason`，该给哪个动作走 `MemoryPage.action_for`、
为什么只读走 `MemoryPage.readonly_reason`、还没写成的那一版正文走
`MemoryPage.draft_text`。本模块只把被喂的那份事实画对，并把"用户点了哪一行"交出去
（`action_requested` / `revise_requested`）——发帧与回读都在页面那一侧。

## 行数上限

一次开页最多画 `memory_page.DEFAULT_LIMIT`（100）条，更早的靠「加载更多」按服务端游标
继续追加（`MemoryPage.load_more`）。本模块不自己截断：它画的就是判据层给的那一批。
"""

from __future__ import annotations

from typing import Iterable

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from . import theme
from . import memory_page as memory_page_mod
from .memory_page import ACTION_LABELS, MemoryRow
from .settings_copy import (
    MEMORY_ROW_META_SEP,
    MEMORY_ROW_READONLY,
    MEMORY_TRASH_STATUS,
)
from .settings_rows import ROW_SEPARATOR_INSET
from .settings_visual import column

#: 主行字号（§4.1 图里的 14/500）：正文读的是这条记忆本身，比次行大一档
MAIN_PX = theme.BODY_PX
#: 主行与次行之间
ROW_LINE_GAP = 4
#: 行内距（与 `SettingsRow` / 模型列表同一档，行与行才读得出是同一种行）
ROW_PAD_Y = theme.SETTINGS_ROW_PAD_Y
#: 动作按钮的横向内距
ACTION_PAD_X = 4

#: 本控件的局部样式表（B7 复核：**留在原处**，理由与 `model_list._LIST_QSS` 同一条）。
#:
#: 这些颜色挂在**动态生成的行**上（每一行带着自己的 entry id，`memory-row-text-mem:1`），
#: 只能按属性匹配；另外这里还给一个**按名字生成**的滚动区（`memory-list` / `trash`）
#: 钉透明底——那份选择器里有列表名，天然属于建名的那一侧。搬进 `settings_visual.qss`
#: 等于把同一份颜色写第二处，屏上结果不会变。
_LIST_QSS = (
    "QLabel[memoryRole=\"text\"] {"
    f" color: {theme.INK};"
    " }"
    "QLabel[memoryRole=\"meta\"] {"
    f" color: {theme.INK_3};"
    " }"
    "QLabel[memoryRole=\"readonly\"] {"
    f" color: {theme.INK_4};"
    " }"
    # 恢复是正向动作（主色）；移入回收站是**可逆的破坏性动作**：静息用次级灰，
    # 悬停才抬头到危险色——静息就红会让一整列行看起来都在报警。
    "QPushButton[memoryAction=\"true\"] {"
    " background: transparent;"
    " border: none;"
    f" color: {theme.PRIMARY};"
    f" padding: 0 {ACTION_PAD_X}px;"
    " }"
    "QPushButton[memoryAction=\"true\"][memoryForget=\"true\"] {"
    f" color: {theme.INK_MUTED};"
    " }"
    "QPushButton[memoryAction=\"true\"][memoryForget=\"true\"]:hover {"
    f" color: {theme.FAIL_TEXT};"
    " }"
)


def status_word(row: MemoryRow) -> str:
    """次行末尾那个**可选**状态词（空串 = 这一行没有值得单独说的状态）。

    规格 §4.1：`有效` 这种"什么也没发生"的状态不上屏（每行都写一遍等于没说）；有话说
    的三种才写——回收站（`保留到 {date}，期间可恢复`）、被取代/冲突、已固定。
    """
    if row.in_recycle and row.retain_until:
        # 文案出自 `settings_copy`（`MemoryRow.status_text` 用同一份，两处不许各写一遍）
        return MEMORY_TRASH_STATUS.format(date=row.retained_date)
    if row.status == "active" and not row.pinned and not row.conflict_group_id:
        return ""
    return row.status_text()


def meta_text(row: MemoryRow) -> str:
    """一行的次行：`作用域 · 来源 · 时间`（+ 状态词）。

    时间那一段走 `MemoryRow.observed_text()`：它已经带上了"待复核：原因"，所以待复核的
    行不必再在状态词里说第二遍（同一个事实写两遍，用户会以为是两件事）。
    """
    parts = [row.scope_text(), row.origin_text(), row.observed_text()]
    word = status_word(row)
    if word:
        parts.append(word)
    return MEMORY_ROW_META_SEP.join(part for part in parts if part)


class _GrowWithWidth(QObject):
    """让一行跟着**自己的宽度**长高：两行文字折行时不许裁字。

    与 `model_list._GrowWithWidth` 是同一个手法（那里写清了成因：行是 `Preferred × Fixed`，
    换行 QLabel 的 `sizeHint()` 按它自己偏好的宽度算，列一窄文字就被裁掉）。区别只有一处：
    这里要量的是**两行**，所以高度由行自己算（`_needed_height`），过滤器只负责在宽度变了
    之后把它写进 `minimumHeight`。
    """

    def __init__(self, row: "MemoryRowWidget") -> None:
        super().__init__()
        self._row = row

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Resize:
            needed = self._row.needed_height()
            if watched.minimumHeight() != needed:
                watched.setMinimumHeight(needed)
        return False


def _separator(parent: QWidget) -> QWidget:
    """行与行之间的发丝线：1px `theme.LINE`，左右内缩与组内行同一个数。"""
    holder = QWidget(parent)
    holder.setObjectName("memory-row-separator-holder")
    holder.setFixedHeight(1)
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
    layout.setSpacing(0)
    line = QWidget(holder)
    line.setObjectName("memory-row-separator")
    line.setFixedHeight(1)
    line.setStyleSheet(_LIST_QSS + "QWidget#memory-row-separator {"
                       f" background: {theme.LINE}; border: none; }}")
    layout.addWidget(line)
    return holder


class MemoryRowWidget(QWidget):
    """一条记忆一行：正文 / 次行 / 右侧动作（或 `只读` 两个字）。"""

    action_requested = Signal(str)
    revise_requested = Signal(str, str)

    def __init__(self, row: MemoryRow, page, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.row = row
        self.page = page
        self.entry_id = row.id
        self.setObjectName(f"memory-row-{row.id}")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(row.text)

        line = QHBoxLayout(self)
        line.setContentsMargins(0, ROW_PAD_Y, 0, ROW_PAD_Y)
        line.setSpacing(theme.SETTINGS_GROUP_GAP // 2)

        self.copy = QWidget(self)
        copy_layout = column(self.copy, spacing=ROW_LINE_GAP)
        # 行比两行字高的时候，多出来的高度留在**底下**（不留成行内的大空隙）：
        # 两枚换行 label 的纵向策略默认是 Preferred，不钉住就会被拉开成"两段不相干的字"。
        copy_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        #: 用户改过但服务端还没接受的那一版优先（输入不丢）；库里的真话在悬停说明里。
        self._shown_text = page.draft_text(row)
        self.text_label = QLabel(self._shown_text, self.copy)
        self.text_label.setObjectName(f"memory-row-text-{row.id}")
        self.text_label.setProperty("memoryRole", "text")
        self.text_label.setWordWrap(True)
        self.text_label.setFont(theme.sans_font(MAIN_PX, QFont.Weight.Medium))
        self.text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.meta_label = QLabel(meta_text(row), self.copy)
        self.meta_label.setObjectName(f"memory-row-meta-{row.id}")
        self.meta_label.setProperty("memoryRole", "meta")
        self.meta_label.setWordWrap(True)
        self.meta_label.setFont(theme.sans_font(theme.AUX_PX))
        copy_layout.addWidget(self.text_label)
        copy_layout.addWidget(self.meta_label)
        line.addWidget(self.copy, 1)

        #: 就地编辑的输入框（双击主行才建出来；只读行永远不建）
        self.editor: QLineEdit | None = None
        self._reason = page.editable_reason(row)
        self.text_label.installEventFilter(self)
        self.installEventFilter(self)

        self.action_button: QPushButton | None = None
        self.readonly_label: QLabel | None = None
        operation = page.action_for(row)
        if operation:
            self.action_button = QPushButton(ACTION_LABELS[operation], self)
            self.action_button.setObjectName(f"memory-row-action-{row.id}")
            self.action_button.setProperty("memoryAction", True)
            # 「移入回收站」标出来：静息次级灰、悬停才危险（恢复仍走主色）
            self.action_button.setProperty(
                "memoryForget", operation == memory_page_mod.OP_FORGET)
            self.action_button.setFlat(True)
            self.action_button.setAutoDefault(False)
            self.action_button.setDefault(False)
            self.action_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.action_button.setStyleSheet(_LIST_QSS)
            self.action_button.setAccessibleName(f"{ACTION_LABELS[operation]}：{row.text}")
            self.action_button.clicked.connect(
                lambda _checked=False: self.action_requested.emit(self.entry_id))
            line.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            # 没有动作不等于什么都不说：两个字 + 悬停里那一句原因（判据层的原话）
            self.readonly_label = QLabel(MEMORY_ROW_READONLY, self)
            self.readonly_label.setObjectName(f"memory-row-readonly-{row.id}")
            self.readonly_label.setProperty("memoryRole", "readonly")
            self.readonly_label.setStyleSheet(_LIST_QSS)
            reason = page.readonly_reason(row) or self._reason
            self.readonly_label.setToolTip(reason)
            self.readonly_label.setAccessibleName(f"{MEMORY_ROW_READONLY}：{reason}")
            line.addWidget(self.readonly_label, 0, Qt.AlignmentFlag.AlignVCenter)

        tip = [row.source_text()]
        turn = page.turn_note(row)
        if turn:
            tip.append(turn)
        if page.has_draft(row):
            tip.append("这一版你改过、但服务端还没有接受（没有丢）；"
                       "页面底部的说明里写着为什么没写成")
        if self._reason:
            tip.append(self._reason)
        self.setToolTip("\n".join(part for part in tip if part))
        self._grow = _GrowWithWidth(self)
        self.installEventFilter(self._grow)

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt API
        """这一行在 `width` 宽的时候要多高：两行文字按这个宽度折行 + 内距（不小于 48）。

        行高只由**宽度**决定，所以这是一个纯函数（右边动作按钮占多少是它自己的
        `sizeHint`，与本行现在排到多宽无关）。列表算自己的总高就靠它：按最终宽度一次问出来，
        不必等行自己先排过一遍——"等到行排完再量"正是首帧只画一行的成因。
        """
        action = self.action_button if self.action_button is not None else self.readonly_label
        reserved = 0 if action is None else action.sizeHint().width()
        spacing = self.layout().spacing() if reserved else 0
        inside = width - reserved - spacing
        if inside <= 0:
            return theme.SETTINGS_ROW_MIN_H
        shown = [label for label in (self.text_label, self.meta_label)
                 if not label.isHidden()]
        needed = sum(label.heightForWidth(inside) for label in shown)
        needed += ROW_LINE_GAP * max(0, len(shown) - 1) + 2 * ROW_PAD_Y
        return max(theme.SETTINGS_ROW_MIN_H, needed)

    def needed_height(self) -> int:
        """这一行要多少高：两行文字按**当前宽度**折行之后的高度 + 内距（不小于 48）。"""
        if self.width() <= 0:
            return theme.SETTINGS_ROW_MIN_H
        return self.heightForWidth(self.width())

    # ------------------------------------------------------------------ 就地编辑
    def editable(self) -> bool:
        """这一行能不能就地改（判据层说不能就不能，**没有入口**而不是变灰）。"""
        return not self._reason

    def begin_edit(self) -> bool:
        """双击主行：行内变成输入框（返回是否真的进了编辑态）。"""
        if not self.editable() or self.editor is not None:
            return False
        self.editor = QLineEdit(self._shown_text, self.copy)
        self.editor.setObjectName(f"memory-row-editor-{self.entry_id}")
        self.editor.setClearButtonEnabled(True)
        self.editor.returnPressed.connect(self.commit_edit)
        self.editor.editingFinished.connect(self.commit_edit)
        self.editor.installEventFilter(self)
        self.copy.layout().insertWidget(0, self.editor)
        self.text_label.hide()
        # 行已经在屏上时，新加的输入框不会自己跟着父亲一起露出来（Qt 只在父**尚未**显示
        # 时才向下传播可见性），所以这里必须显式 show 一次。
        self.editor.show()
        self.editor.setFocus()
        self.editor.selectAll()
        return True

    def commit_edit(self) -> None:
        """提交这一次就地改：内容真的变了才交给判据层（走 `revise`）。"""
        editor = self.editor
        if editor is None:
            return
        typed = editor.text()
        self.end_edit()
        if typed != self._shown_text and typed.strip():
            self.revise_requested.emit(self.entry_id, typed)

    def cancel_edit(self) -> None:
        """`Esc`：只撤这一次编辑，正文与库里那一份都不动。"""
        if self.editor is not None:
            self.end_edit()

    def end_edit(self) -> None:
        editor = self.editor
        self.editor = None
        if editor is not None:
            editor.removeEventFilter(self)
            editor.setParent(None)
            editor.deleteLater()
        self.text_label.show()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if watched is self.text_label and event.type() == QEvent.Type.MouseButtonDblClick:
            if self.begin_edit():
                return True
            return False
        if watched is self.editor and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.cancel_edit()
                return True
        return False

    def mouseDoubleClickEvent(self, event):  # noqa: N802 - Qt API
        if self.begin_edit():
            return
        super().mouseDoubleClickEvent(event)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        hint = self.layout().sizeHint()
        return QSize(hint.width(), self.needed_height())


class MemoryList(QScrollArea):
    """一组记忆行（见模块文档）。信号只交出"用户点了/改了哪一行"，不写盘。"""

    action_requested = Signal(str)
    revise_requested = Signal(str, str)

    def __init__(self, page, *, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.page = page
        self.setObjectName(name)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        # 页面本身已经在一个滚动区里（设置宿主的正文），所以横向一律关掉：这一页的
        # 宽度由内容列决定，第二条横轴只会把 720 的列挤窄。
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # 列表**只占自己那么多高**（纵向 `Fixed` = 正好 `sizeHint()`，见 `content_height`）：
        # 这一页本来就活在一个滚动区内，让列表跟着视口长高只会在组面底部留一大片空白
        # （真渲染里量到 209 高、内容 107）。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        # 列表坐在组面（白）上，viewport 与内容控件都必须是透明的：不钉住它们会按
        # `QPalette.Window` 画一块灰，看起来又变回"表格那一块"。选择器写法与
        # `assistant_styles.qss` 里那几个滚动区同一条（`> QWidget` 是 viewport）。
        self.setStyleSheet(_LIST_QSS + (
            f"QScrollArea#{name} {{ background: transparent; border: none; }}"
            f"QScrollArea#{name} > QWidget {{ background: transparent; }}"
            f"QScrollArea#{name} > QWidget > QWidget {{ background: transparent; }}"
        ))
        holder = QWidget()
        holder.setObjectName(f"{name}-rows")
        holder.setStyleSheet("background: transparent;")
        self._layout = column(holder, spacing=0)
        self.setWidget(holder)
        self.rows: list[MemoryRowWidget] = []
        self.separators: list[QWidget] = []

    # ------------------------------------------------------------------ 读
    def content_height(self) -> int:
        """行们自己需要的高度（不含视口余量）。

        按**宽度**算，不问行"现在多高"：行高是该行在给定宽度下折行的结果（
        `MemoryRowWidget.heightForWidth`），所以这是纯函数，布局还没跑过也算得出终值。
        从前它读 `layout.sizeHint()`，而那个数在行还没按最终宽度排完时是旧数——这正是
        首帧只画一行、还多一条滚动条的成因。
        """
        frames = 2 * self.frameWidth()
        width = self.width() - frames
        if not self.rows or width <= 0:
            return frames
        rows = sum(row.heightForWidth(width) for row in self.rows)
        gaps = sum(separator.minimumHeight() for separator in self.separators)
        return rows + gaps + frames

    def _sync_height(self) -> None:
        """宽度变了就请父布局**重读一次**这一块要占多高（高度不在这里焊）。

        这里以前直接把 `maximumHeight` 写成量到的内容高，而且写的时机在行还没按最终宽度
        排完之前：真渲染里首帧量到 `列表 58 高 / 滚动条 maximum 39`（一屏只画得出一行），
        要到下一轮布局（`grab()` 之后）才收敛到 `97 / 0`。现在高度只由 `sizeHint()` 决定
        （= 按宽度算的内容高，成员是纵向 `Fixed`），本函数只负责让父布局重算一次。
        """
        self.updateGeometry()

    def resizeEvent(self, event):  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._sync_height()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        holder = self.widget()
        hint = holder.sizeHint() if holder is not None else super().sizeHint()
        return QSize(hint.width(), self.content_height() or hint.height())

    def texts(self) -> list[str]:
        """当前画在屏上的主行正文（顺序 = 用户看到的顺序）。"""
        return [row.text_label.text() for row in self.rows]

    def count(self) -> int:
        return len(self.rows)

    def row_widget(self, index: int) -> MemoryRowWidget | None:
        if 0 <= index < len(self.rows):
            return self.rows[index]
        return None

    def row_for(self, entry_id: str) -> MemoryRowWidget | None:
        return next((row for row in self.rows if row.entry_id == entry_id), None)

    def action_button(self, index: int) -> QPushButton | None:
        row = self.row_widget(index)
        return row.action_button if row is not None else None

    # ------------------------------------------------------------------ 画
    def set_rows(self, rows: Iterable[MemoryRow]) -> None:
        """按判据层给的那一批重画（这一层不筛、不截断）。"""
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.rows = []
        self.separators = []
        for entry in rows:
            row = MemoryRowWidget(entry, self.page, parent=self.widget())
            row.action_requested.connect(self.action_requested)
            row.revise_requested.connect(self.revise_requested)
            if self.rows:
                # 行与行之间一条 1px 发丝线（与组内行同一种笔）：两行紧挨着又没有线，
                # 读起来像同一条记忆折了行。
                separator = _separator(self.widget())
                self._layout.addWidget(separator)
                self.separators.append(separator)
            self._layout.addWidget(row)
            self.rows.append(row)
        # 余量全部留在**底部**（`addStretch`）。不留的话 `QBoxLayout` 会把多出来的高度
        # 均摊成行与行之间的空隙——两行 53 的行会被拉开到相距 100 多像素，读起来像两条
        # 不相干的记录（真渲染里量到的就是这个：row0 y=25 / 行距 51）。
        self._layout.addStretch(1)
        self._sync_height()
        # 一行都没有时整块不占位（组里只留搜索与说明；空态那句由页面自己的 `empty_label` 说）
        self.setVisible(bool(self.rows))
