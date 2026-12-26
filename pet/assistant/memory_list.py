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
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from . import chrome, theme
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
#: 折行高度余量：动作按钮的字号在 polish 后才定稿，按旧宽度算会少几像素。
ROW_WIDTH_SLACK = 8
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
#:
#: 令牌按控件父链上的 config 现取（F6）：暗色覆盖层、热切换与配置根隔离都走同一条
#: 解析路径，不再固化导入时的亮色常量。
def _tokens_for(widget) -> dict[str, str]:
    return chrome.theme_tokens(chrome.widget_config(widget))


def _colour(tokens: dict[str, str], name: str) -> str:
    return chrome.token_hex(name, tokens)


def _list_qss(tokens: dict[str, str]) -> str:
    return (
        "QLabel[memoryRole=\"text\"] {"
        f" color: {_colour(tokens, 'INK')};"
        # 正文优先：宿主页的泛化 QLabel 规则会盖掉 setFont，14/12 的字阶必须在局部表里钉住。
        f" font-size: {MAIN_PX}px;"
        f" font-weight: {int(theme.TITLE_WEIGHT)};"
        " }"
        "QLabel[memoryRole=\"meta\"] {"
        f" color: {_colour(tokens, 'INK_3')};"
        f" font-size: {theme.AUX_PX}px;"
        " }"
        "QLabel[memoryRole=\"readonly\"] {"
        # 只读说明是**要读的一句话**：用 `INK_3`（≥4.5:1 且能随用户主题走）。`INK_4` 只是
        # 弱装饰、又不进 QSS 占位符白名单，暗色主题下它对背景只有 ~3.5:1。
        f" color: {_colour(tokens, 'INK_3')};"
        " }"
        # 恢复是正向动作（主色）；移入回收站是**可逆的破坏性动作**：静息用次级灰，
        # 悬停才抬头到危险色——静息就红会让一整列行看起来都在报警。
        "QPushButton[memoryAction=\"true\"] {"
        " background: transparent;"
        " border: 1px solid transparent;"
        " border-radius: 6px;"
        f" color: {_colour(tokens, 'PRIMARY')};"
        f" padding: 0 {ACTION_PAD_X}px;"
        " }"
        "QPushButton[memoryAction=\"true\"]:focus {"
        f" background: {_colour(tokens, 'SURFACE_HOVER')};"
        f" border-color: {_colour(tokens, 'PRIMARY')};"
        " }"
        "QPushButton[memoryAction=\"true\"][memoryForget=\"true\"] {"
        f" color: {_colour(tokens, 'INK_MUTED')};"
        " }"
        "QPushButton[memoryAction=\"true\"][memoryForget=\"true\"]:focus {"
        f" border-color: {_colour(tokens, 'INK_MUTED')};"
        " }"
        "QPushButton[memoryAction=\"true\"][memoryForget=\"true\"]:hover {"
        f" color: {_colour(tokens, 'FAIL_TEXT')};"
        " }"
    )


def _selected_qss(tokens: dict[str, str]) -> str:
    #: 选中行的浅底（挂在行自己的局部表上：列表的 holder 自带透明表，会压住外层选择器）。
    return (
        "QWidget[memorySelected=\"true\"] {"
        f" background: {_colour(tokens, 'SURFACE_SELECTED')};"
        " border-radius: 8px;"
        " }"
    )


def _root_qss(name: str, tokens: dict[str, str]) -> str:
    return _list_qss(tokens) + (
        f"QScrollArea#{name} {{ background: transparent; border: none; }}"
        f"QScrollArea#{name} > QWidget {{ background: transparent; }}"
        f"QScrollArea#{name} > QWidget > QWidget {{ background: transparent; }}"
    )


def _separator_qss(tokens: dict[str, str]) -> str:
    return _list_qss(tokens) + (
        "QWidget#memory-row-separator {"
        f" background: {_colour(tokens, 'LINE')}; border: none; }}"
    )


#: 缺省亮色表（外部测试与默认外观对照用；控件运行时按 config 现算）。
_LIST_QSS = _list_qss(theme.TOKENS)
_SELECTED_QSS = _selected_qss(theme.TOKENS)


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
            row = self._row
            if watched in (row.text_label, row.meta_label) and watched.width() > 0:
                needed = watched.heightForWidth(watched.width())
                if needed > 0 and watched.minimumHeight() != needed:
                    watched.setMinimumHeight(needed)
            needed = max(row.needed_height(), row.layout().minimumSize().height())
            if row.minimumHeight() != needed:
                row.setMinimumHeight(needed)
        return False


def _separator(parent: QWidget, tokens: dict[str, str] | None = None) -> QWidget:
    """行与行之间的发丝线：1px 当前 `LINE` 令牌，左右内缩与组内行同一个数。"""
    tokens = tokens if tokens is not None else _tokens_for(parent)
    holder = QWidget(parent)
    holder.setObjectName("memory-row-separator-holder")
    holder.setFixedHeight(1)
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
    layout.setSpacing(0)
    line = QWidget(holder)
    line.setObjectName("memory-row-separator")
    line.setFixedHeight(1)
    line.setStyleSheet(_separator_qss(tokens))
    layout.addWidget(line)
    return holder


class MemoryRowWidget(QWidget):
    """一条记忆一行：正文 / 次行 / 右侧动作（或 `只读` 两个字）。"""

    action_requested = Signal(str)
    revise_requested = Signal(str, str)
    selected = Signal(str)

    def __init__(self, row: MemoryRow, page, *, parent: QWidget | None = None,
                 tokens: dict[str, str] | None = None) -> None:
        super().__init__(parent)
        self.row = row
        self.page = page
        self.entry_id = row.id
        self._selected = False
        self._tokens = tokens if tokens is not None else _tokens_for(self)
        self._list_qss = _list_qss(self._tokens)
        self._selected_qss = _selected_qss(self._tokens)
        self.setObjectName(f"memory-row-{row.id}")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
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
            self.action_button.setStyleSheet(self._list_qss)
            self.action_button.setAccessibleName(f"{ACTION_LABELS[operation]}：{row.text}")
            self.action_button.clicked.connect(
                lambda _checked=False: self.action_requested.emit(self.entry_id))
            self.action_button.installEventFilter(self)
            line.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            # 没有动作不等于什么都不说：两个字 + 悬停里那一句原因（判据层的原话）
            self.readonly_label = QLabel(MEMORY_ROW_READONLY, self)
            self.readonly_label.setObjectName(f"memory-row-readonly-{row.id}")
            self.readonly_label.setProperty("memoryRole", "readonly")
            self.readonly_label.setStyleSheet(self._list_qss)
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
                       "双击本行后直接按回车可原样确认提交；"
                       "页面底部的说明里写着为什么没写成")
        if self._reason:
            tip.append(self._reason)
        self.setToolTip("\n".join(part for part in tip if part))
        self._grow = _GrowWithWidth(self)
        self.installEventFilter(self._grow)
        self.text_label.installEventFilter(self._grow)
        self.meta_label.installEventFilter(self._grow)

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt API
        """这一行在 `width` 宽的时候要多高：两行文字按这个宽度折行 + 内距（不小于 48）。

        行高只由**宽度**决定，所以这是一个纯函数（右边动作按钮占多少是它自己的
        `sizeHint`，与本行现在排到多宽无关）。列表算自己的总高就靠它：按最终宽度一次问出来，
        不必等行自己先排过一遍——"等到行排完再量"正是首帧只画一行的成因。
        """
        action = self.action_button if self.action_button is not None else self.readonly_label
        reserved = 0 if action is None else action.sizeHint().width()
        spacing = self.layout().spacing() if reserved else 0
        inside = width - reserved - spacing - ROW_WIDTH_SLACK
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
        self.selected.emit(self.entry_id)
        return True

    def commit_edit(self) -> None:
        """提交这一次就地改：内容变了，或本行有未接受草稿时原样确认，都走 `revise`。"""
        editor = self.editor
        if editor is None:
            return
        typed = editor.text()
        self.end_edit()
        if typed.strip() and (typed != self._shown_text
                              or self.page.has_draft(self.row)):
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
        if (watched in (self, self.text_label, self.action_button)
                and event.type() == QEvent.Type.MouseButtonPress):
            self.selected.emit(self.entry_id)
        if watched is self.action_button and event.type() == QEvent.Type.FocusIn:
            self.selected.emit(self.entry_id)
        if watched is self.text_label and event.type() == QEvent.Type.MouseButtonDblClick:
            if self.begin_edit():
                return True
            return False
        if watched is self.editor and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.cancel_edit()
                return True
        if watched is self.editor and event.type() == QEvent.Type.FocusIn:
            self.selected.emit(self.entry_id)
        return False

    def refresh_theme(self, tokens: dict[str, str] | None = None) -> None:
        """按当前生效令牌重套本行的局部样式（正文/次行继承列表根表）。"""
        self._tokens = tokens if tokens is not None else _tokens_for(self)
        self._list_qss = _list_qss(self._tokens)
        self._selected_qss = _selected_qss(self._tokens)
        if self.action_button is not None:
            self.action_button.setStyleSheet(self._list_qss)
        if self.readonly_label is not None:
            self.readonly_label.setStyleSheet(self._list_qss)
        self.setStyleSheet(self._selected_qss if self._selected else "")
        self.update()

    def set_selected(self, selected: bool) -> None:
        """画出选中态（选中跟着 entry id 走，列表重建后由外层按 id 还原）。"""
        selected = bool(selected)
        if self._selected == selected and self.property("memorySelected") == selected:
            return
        self._selected = selected
        self.setProperty("memorySelected", selected)
        self.setStyleSheet(self._selected_qss if selected else "")
        self.style().unpolish(self)
        self.style().polish(self)

    def is_selected(self) -> bool:
        return self._selected

    def focus_snapshot(self, focused) -> dict | None:
        """焦点若在本行里，返回按 entry id 还原所需的角色与编辑态。"""
        if focused is None:
            return None
        if self.editor is not None and focused is self.editor:
            return {
                "role": "editor",
                "editor": {
                    "text": self.editor.text(),
                    "cursor": self.editor.cursorPosition(),
                    "selection_start": self.editor.selectionStart(),
                    "selection_length": self.editor.selectionLength(),
                },
            }
        if self.action_button is not None and focused is self.action_button:
            return {"role": "action"}
        if focused is self or self.isAncestorOf(focused):
            return {"role": "row"}
        return None

    def focus_target(self, role: str = "action") -> QWidget | None:
        if role == "editor" and self.editor is not None:
            return self.editor
        if self.action_button is not None:
            return self.action_button
        return None

    def restore_editor(self, state: dict) -> bool:
        """列表重建后把同一行的就地编辑态接回去（正文、光标与选区都不丢）。"""
        if not self.begin_edit():
            return False
        editor = self.editor
        if editor is None:
            return False
        editor.setText(str(state.get("text") or ""))
        selection_length = int(state.get("selection_length") or 0)
        if selection_length > 0:
            editor.setSelection(int(state.get("selection_start") or 0), selection_length)
        else:
            editor.setCursorPosition(int(state.get("cursor") or 0))
        editor.setFocus()
        return True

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
    selection_changed = Signal(str)

    def __init__(self, page, *, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.page = page
        self.selected_entry_id = ""
        self._render_key = None
        self._name = name
        self._tokens = _tokens_for(self)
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
        # 列表坐在组面上，viewport 与内容控件都必须是透明的：不钉住它们会按
        # `QPalette.Window` 画一块灰，看起来又变回"表格那一块"。选择器写法与
        # `assistant_styles.qss` 里那几个滚动区同一条（`> QWidget` 是 viewport）。
        self.setStyleSheet(_root_qss(name, self._tokens))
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
        rows = sum(max(row.heightForWidth(width), row.minimumHeight())
                   for row in self.rows)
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

    def refresh_theme(self, tokens: dict[str, str] | None = None) -> None:
        """按当前 config 根的生效令牌重套列表与所有行的局部 QSS。"""
        tokens = tokens if tokens is not None else _tokens_for(self)
        self._tokens = tokens
        self.setStyleSheet(_root_qss(self._name, tokens))
        for row in self.rows:
            row.refresh_theme(tokens)
        separator_qss = _separator_qss(tokens)
        for holder in self.separators:
            line = holder.findChild(QWidget, "memory-row-separator")
            if line is not None:
                line.setStyleSheet(separator_qss)
        self.update()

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
    def _row_key(self, row: MemoryRow):
        """一行会显示出来的全部事实；不变就不重建行控件，焦点与选区才能原地不动。"""
        return (
            row.id, row.text, self.page.draft_text(row), self.page.has_draft(row),
            row.scope, row.scope_id, row.kind, row.origin, row.status, row.review,
            row.revision, row.observed_at, row.pinned, row.conflict_group_id,
            row.retain_until, row.source_path, row.source_digest, row.review_reason,
            repr(row.source_refs), self.page.action_for(row),
            self.page.editable_reason(row), self.page.readonly_reason(row),
            self.page.turn_note(row),
        )

    def _apply_selection(self) -> None:
        for row in self.rows:
            row.set_selected(row.entry_id == self.selected_entry_id)

    def _on_row_selected(self, entry_id: str) -> None:
        if entry_id == self.selected_entry_id:
            self._apply_selection()
            return
        self.selected_entry_id = entry_id
        self._apply_selection()
        self.selection_changed.emit(entry_id)

    def set_selected_entry(self, entry_id: str) -> None:
        """按 entry id 恢复选中（不向页面回发信号，避免两个列表来回清）。"""
        self.selected_entry_id = str(entry_id or "")
        self._apply_selection()

    def focus_snapshot(self) -> dict | None:
        """当前焦点若落在本列表某一行里，交出可跨重建还原的凭据。"""
        focused = QApplication.focusWidget()
        if focused is None or not (focused is self or self.isAncestorOf(focused)):
            return None
        for row in self.rows:
            snapshot = row.focus_snapshot(focused)
            if snapshot is not None:
                snapshot["entry_id"] = row.entry_id
                return snapshot
        return None

    def focus_target(self, entry_id: str, role: str = "action") -> QWidget | None:
        row = self.row_for(entry_id)
        if row is None:
            return None
        target = row.focus_target(role)
        if target is not None and target.isVisible() and target.isEnabled():
            return target
        return None

    def set_rows(self, rows: Iterable[MemoryRow]) -> None:
        """按判据层给的那一批重画（这一层不筛、不截断）。"""
        rows = list(rows)
        key = tuple(self._row_key(entry) for entry in rows)
        if key == self._render_key:
            self._apply_selection()
            self.setVisible(bool(self.rows))
            return
        self._render_key = key
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.rows = []
        self.separators = []
        tokens = _tokens_for(self)
        if tokens != self._tokens:
            self._tokens = tokens
            self.setStyleSheet(_root_qss(self._name, tokens))
        for entry in rows:
            row = MemoryRowWidget(entry, self.page, parent=self.widget(), tokens=tokens)
            row.action_requested.connect(self.action_requested)
            row.revise_requested.connect(self.revise_requested)
            row.selected.connect(self._on_row_selected)
            if self.rows:
                # 行与行之间一条 1px 发丝线（与组内行同一种笔）：两行紧挨着又没有线，
                # 读起来像同一条记忆折了行。
                separator = _separator(self.widget(), tokens)
                self._layout.addWidget(separator)
                separator.show()
                self.separators.append(separator)
            self._layout.addWidget(row)
            row.show()
            self.rows.append(row)
        # 余量全部留在**底部**（`addStretch`）。不留的话 `QBoxLayout` 会把多出来的高度
        # 均摊成行与行之间的空隙——两行 53 的行会被拉开到相距 100 多像素，读起来像两条
        # 不相干的记录（真渲染里量到的就是这个：row0 y=25 / 行距 51）。
        self._layout.addStretch(1)
        self._apply_selection()
        self._sync_height()
        # 一行都没有时整块不占位（组里只留搜索与说明；空态那句由页面自己的 `empty_label` 说）
        self.setVisible(bool(self.rows))
