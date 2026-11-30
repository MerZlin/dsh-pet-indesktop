# -*- coding: utf-8 -*-
"""「模型」组里的模型列表控件（设置页重构 B4）。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §3.1（列表怎么列、
怎么标「在用」、怎么切、怎么删）、§3.2（请求中 / 成功三态）、§6.2（空态一句灰字）。

## 为什么要有这个控件

单一下拉只能看见一个模型，于是"多个模型并存"在产品面上等于不存在——尽管文档里
`connections[i].models[]` 一直是列表。这个控件就是那份列表的**唯一**呈现：

- 每个模型一行：主行模型 ID，次行 `上下文 {n} · {能力项}`（`n` 走屏上那把紧凑尺；`unknown`
  的那一项**整段不出现**——这一页不按模型名猜能力）；
- `assistantModelRef.connectionId + modelId` 命中的那一行戴一枚 `在用` 徽标，且**全局
  唯一**（同一份文档只有一个默认模型，所以判定只认这一对键，不认"名字相同的另一条连接"）；
- 行右侧动作：非在用行给 `设为默认` + `删除`；在用行**一个按钮都不给**，次行写清
  "为什么不能删"（判据与 `_sync_delete_row` 同一条：在用就是不能删，不是禁用按钮）。

## 确认条为什么在这里

删除是不可逆动作（能力声明与上限一并消失，没有回收站）。确认条因此挂在**被删的那
几行下面**、是本控件里的一块页内控件——不是新窗口、不是 `QMessageBox`（项目硬守卫
`tests/test_assistant_no_modal_surfaces.py` 扫全树）。对象名保留 B3 之前那一套
（`ai-settings-delete-model-confirm-row` 等），既有判据不用改名。

## 这个控件不写盘

`default_requested` / `delete_confirmed` / `add_requested` / `fetch_requested` 只把
"用户点了哪一行"交出去；草稿与落盘都在 `ai_settings.AiSettingsWindow` 那一侧（它才是
`config.patch` 的唯一调用者）。本控件不知道 revision、不知道钥匙串，也不知道保存按钮
在哪里——列表只负责把它被喂的那份事实画对。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from . import model_caps, theme
from ..token_scale import compact_tokens
from .settings_rows import sync_height
from .settings_copy import (
    MODEL_DELETE_CANCEL_ACTION,
    MODEL_DELETE_CONFIRM,
    MODEL_DELETE_CONFIRM_ACTION,
    MODEL_MODELS_ADD,
    MODEL_MODELS_ADD_PLACEHOLDER,
    MODEL_MODELS_CANNOT_DELETE,
    MODEL_MODELS_CAP_IMAGE,
    MODEL_MODELS_CAP_THINKING,
    MODEL_MODELS_CAP_TOOL,
    MODEL_MODELS_CONTEXT,
    MODEL_MODELS_DEFAULT,
    MODEL_MODELS_DELETE,
    MODEL_MODELS_EMPTY,
    MODEL_MODELS_FETCH,
    MODEL_MODELS_FETCHING,
    MODEL_MODELS_IN_USE,
    MODEL_MODELS_META_SEP,
)
from .settings_rows import ROW_SEPARATOR_INSET
from .settings_visual import column

#: 契约能力 → （支持的说法，不支持的说法）。键表只有 `model_caps.CONTRACT_KEYS` 那一份。
CAPABILITY_WORDS = (
    (model_caps.IMAGE_KEY, MODEL_MODELS_CAP_IMAGE),
    (model_caps.TOOL_KEY, MODEL_MODELS_CAP_TOOL),
    (model_caps.THINKING_KEY, MODEL_MODELS_CAP_THINKING),
)

#: 行内距（与 `SettingsRow` 的上下内距同一档，行与行之间才读得出是同一种行）
ROW_PAD_Y = theme.SETTINGS_ROW_PAD_Y
#: 行标题与次行之间
ROW_LINE_GAP = 4
#: 行节点（列表行 / 空态 / 确认条）之间
BLOCK_GAP = 8
#: 徽标 / 动作按钮的左右内距（22px 药丸靠它把两个字撑开）
PILL_PAD_X = 8
#: 动作按钮的横向内距
ACTION_PAD_X = 4

#: 本控件的局部样式表（B7 复核：**留在原处**，理由写在这里，别再当成"没收口的欠账"）。
#:
#: 这三档灰与「在用」徽标是给**动态生成的行**写的：每一行的控件都带着自己的序号
#: （`model-row-id-3`），只能按属性匹配。收进 `settings_visual.qss` 就得给每条加宿主前缀
#: 再写一遍（`QWidget#assistant-settings-host QLabel[modelRole="meta"]` 共 8 条），而屏上
#: 结果逐字相同——实测这几条挂在行自己身上，最终落到控件上的就是它（`model-row-meta`
#: 量到 `INK_3`），宿主那条泛化的 `QLabel` 规则没有盖掉它们。搬一遍等于把同一份颜色写
#: 第二处，只会多一个会漂的出处。
#: 选择器用**属性**而不是 objectName：按名字匹配等于给每一行再写一条规则。
_LIST_QSS = (
    "QLabel[modelRole=\"id\"] {"
    f" color: {theme.INK};"
    " }"
    "QLabel[modelRole=\"meta\"] {"
    f" color: {theme.INK_3};"
    " }"
    "QLabel[modelRole=\"badge\"] {"
    f" background: {theme.PRIMARY_SOFT};"
    f" color: {theme.PRIMARY_DEEP};"
    f" border-radius: {theme.TAG_HEIGHT // 2}px;"
    " }"
    "QLabel#model-list-empty {"
    f" color: {theme.INK_3};"
    " }"
    "QPushButton[modelAction=\"true\"] {"
    " background: transparent;"
    " border: none;"
    f" color: {theme.PRIMARY};"
    f" padding: 0 {ACTION_PAD_X}px;"
    " }"
    "QPushButton[modelAction=\"true\"]:disabled {"
    f" color: {theme.INK_4};"
    " }"
)


def context_text(facts: Mapping[str, Any] | None) -> str:
    """上下文窗口 → 屏幕上的**紧凑写法**（`64000` → `"64k"`、`1000000` → `"1M"`）；读不到就空串。

    2026-11-23 复审 P1：这里以前自己按"千为单位"手算（`1000000` → `"1000"`，屏上就是
    `上下文 1000k`），和用量行不是同一把尺。现在直接走 `compact_tokens`——同一把尺、
    同一处定义；读不到一律当没有（猜一个"128k"填上去，比这一行少半句更坏）。
    """
    entry = (facts or {}).get(model_caps.CONTEXT_WINDOW_KEY) if isinstance(facts, Mapping) else None
    if isinstance(entry, Mapping):
        entry = entry.get("value")
    if isinstance(entry, bool) or not isinstance(entry, int):
        return ""
    if entry <= 0:
        return ""
    return compact_tokens(entry)


def meta_parts(facts: Mapping[str, Any] | None) -> list[str]:
    """次行的各段（上下文 + 每一项**已声明**的能力）。未声明的能力不出现。"""
    parts: list[str] = []
    context = context_text(facts)
    if context:
        parts.append(MODEL_MODELS_CONTEXT.format(n=context))
    for key, words in CAPABILITY_WORDS:
        state = model_caps.state_of(facts, key)
        if state is None:
            continue
        parts.append(words[0] if state else words[1])
    return parts


def meta_text(facts: Mapping[str, Any] | None, *, in_use: bool) -> str:
    """一行的次行：`上下文 {n} · {能力项}`（`n` 已是紧凑写法）；在用行末尾补一句"为什么不能删"。"""
    parts = meta_parts(facts)
    if in_use:
        parts.append(MODEL_MODELS_CANNOT_DELETE)
    return MODEL_MODELS_META_SEP.join(parts)


class _GrowWithWidth(QObject):
    """让行跟着**自己的宽度**长高：次行折行时不许裁字。

    与 `execution_page._GrowWithText` 是同一个手法（那里写清了成因：`SettingsRow` 与
    本控件的行都是 `Preferred × Fixed`，换行 QLabel 的 `sizeHint()` 按它自己偏好的宽度
    算，列一窄文字就被下一行裁掉）。两份各自十几行，比跨模块 import 一个私有类干净。
    """

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Resize:
            needed = watched.heightForWidth(watched.width())
            needed = max(theme.SETTINGS_ROW_MIN_H, needed)
            if watched.minimumHeight() != needed:
                watched.setMinimumHeight(needed)
        return False


def _separator(parent: QWidget) -> QWidget:
    """列表行之间的发丝线：1px `theme.LINE`，左右内缩与组内行同一个数。"""
    holder = QWidget(parent)
    holder.setObjectName("model-row-separator-holder")
    holder.setFixedHeight(1)
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
    layout.setSpacing(0)
    line = QWidget(holder)
    line.setObjectName("model-row-separator")
    line.setFixedHeight(1)
    line.setStyleSheet(_LIST_QSS + "QWidget#model-row-separator {"
                       f" background: {theme.LINE}; border: none; }}")
    layout.addWidget(line)
    return holder


def _action_button(text: str, parent: QWidget, *, name: str) -> QPushButton:
    """行内动作按钮：透明底、无边（平台默认按钮在这张白面上像一块贴纸）。"""
    button = QPushButton(text, parent)
    button.setObjectName(name)
    button.setProperty("modelAction", True)
    button.setFlat(True)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setStyleSheet(_LIST_QSS)
    return button


class ModelRow(QWidget):
    """一个模型一行：ID / 次行 / （在用徽标）/ `设为默认` / `删除`。"""

    def __init__(self, index: int, model_id: str, facts: Mapping[str, Any] | None, *,
                 in_use: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = index
        self.model_id = str(model_id)
        self.setObjectName(f"model-row-{index}")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(self.model_id)

        line = QHBoxLayout(self)
        line.setContentsMargins(0, ROW_PAD_Y, 0, ROW_PAD_Y)
        line.setSpacing(theme.SETTINGS_GROUP_GAP // 2)

        copy = QWidget(self)
        copy_layout = column(copy, spacing=ROW_LINE_GAP)
        self.id_label = QLabel(self.model_id, copy)
        self.id_label.setObjectName(f"model-row-id-{index}")
        self.id_label.setProperty("modelRole", "id")
        self.id_label.setFont(theme.sans_font(theme.RAIL_TITLE_PX, QFont.Weight.Medium))
        self.id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.meta_label = QLabel(meta_text(facts, in_use=in_use), copy)
        self.meta_label.setObjectName(f"model-row-meta-{index}")
        self.meta_label.setProperty("modelRole", "meta")
        self.meta_label.setWordWrap(True)
        self.meta_label.setFont(theme.sans_font(theme.AUX_PX))
        self.meta_label.setVisible(bool(self.meta_label.text()))
        copy_layout.addWidget(self.id_label)
        copy_layout.addWidget(self.meta_label)
        line.addWidget(copy, 1)

        self.badge: QLabel | None = None
        if in_use:
            self.badge = QLabel(MODEL_MODELS_IN_USE, self)
            self.badge.setObjectName(f"model-row-badge-{index}")
            self.badge.setProperty("modelRole", "badge")
            self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.badge.setFixedHeight(theme.TAG_HEIGHT)
            self.badge.setMinimumWidth(PILL_PAD_X * 2 + self.badge.fontMetrics().horizontalAdvance(
                MODEL_MODELS_IN_USE))
            self.badge.setStyleSheet(_LIST_QSS)
            line.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # 在用行**不给**按钮（规格 §3.1 / §2.1 第 11 条）：能点的动作与"不能做这件事"
        # 不在同一行出现，靠隐藏而不是靠禁用——禁用按钮看着像"以后也许能点"。
        self.default_button: QPushButton | None = None
        self.delete_button: QPushButton | None = None
        if not in_use:
            self.default_button = _action_button(
                MODEL_MODELS_DEFAULT, self, name=f"model-row-default-{index}")
            self.default_button.setAccessibleName(f"{MODEL_MODELS_DEFAULT}：{self.model_id}")
            self.delete_button = _action_button(
                MODEL_MODELS_DELETE, self, name=f"model-row-delete-{index}")
            self.delete_button.setAccessibleName(f"{MODEL_MODELS_DELETE}：{self.model_id}")
            # 删除是唯一的危险动作：红字（与 B3 之前那一枚 `删除此模型` 同一档色），
            # 其余动作沿用主色。qss 由 B7 统一收口，这里只给这一枚按钮上色。
            self.delete_button.setStyleSheet(
                _LIST_QSS + f"QPushButton#model-row-delete-{index} {{ color: {theme.FAIL_TEXT}; }}")
            line.addWidget(self.default_button, 0, Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(self.delete_button, 0, Qt.AlignmentFlag.AlignVCenter)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout_hint = self.layout().sizeHint()
        id_height = self.id_label.sizeHint().height()
        meta_height = self.meta_label.sizeHint().height() if self.meta_label.text() else 0
        height = max(layout_hint.height(), id_height + meta_height + ROW_LINE_GAP + 2 * ROW_PAD_Y,
                     theme.SETTINGS_ROW_MIN_H)
        return QSize(layout_hint.width(), height)


class ModelList(QWidget):
    """模型列表（见模块文档）。信号只交出"用户点了谁"，不写盘。"""

    default_requested = Signal(str)
    delete_confirmed = Signal(str)
    delete_cancelled = Signal()
    add_requested = Signal(str)
    fetch_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ai-settings-model-list")
        # `Expanding` 横向策略是给 `SettingsRow` 看的：它据此把整个列表放在文案**下面**
        # 占一整行（单下拉那种"文案在左、控件在右"的排法放不下一个有次行的列表）。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setStyleSheet(_LIST_QSS)
        self._models: list[dict[str, Any]] = []
        self._in_use = ""
        self._pending: str | None = None
        self.rows: list[ModelRow] = []
        self._grow = _GrowWithWidth(self)

        root = column(self, spacing=BLOCK_GAP)

        self._rows_holder = QWidget(self)
        self._rows_layout = column(self._rows_holder, spacing=0)
        root.addWidget(self._rows_holder)

        self.empty_label = QLabel(MODEL_MODELS_EMPTY, self)
        self.empty_label.setObjectName("model-list-empty")
        self.empty_label.setWordWrap(True)
        self.empty_label.setFont(theme.sans_font(theme.AUX_PX))
        self.empty_label.hide()
        root.addWidget(self.empty_label)

        root.addWidget(self._build_confirm())

        self.add_edit = QLineEdit(self)
        self.add_edit.setObjectName("ai-settings-add-model-input")
        self.add_edit.setPlaceholderText(MODEL_MODELS_ADD_PLACEHOLDER)
        self.add_edit.setAccessibleName(MODEL_MODELS_ADD_PLACEHOLDER)
        self.add_edit.returnPressed.connect(self._on_add_submitted)
        self.add_edit.hide()
        root.addWidget(self.add_edit)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(theme.SETTINGS_GROUP_GAP // 2)
        self.fetch_button = _action_button(MODEL_MODELS_FETCH, self, name="ai-settings-fetch-models")
        self.fetch_button.setToolTip(MODEL_MODELS_FETCH)
        self.fetch_button.clicked.connect(self.fetch_requested)
        self.add_button = _action_button(MODEL_MODELS_ADD, self, name="ai-settings-add-model")
        self.add_button.clicked.connect(self.reveal_add)
        buttons.addWidget(self.fetch_button)
        buttons.addWidget(self.add_button)
        buttons.addStretch(1)
        root.addLayout(buttons)

        self.set_models([], in_use="")

    # ------------------------------------------------------------------ 构建
    def _build_confirm(self) -> QWidget:
        """行级删除的页内确认条（对象名沿用 B3 之前那一套）。"""
        strip = QWidget(self)
        strip.setObjectName("ai-settings-delete-model-confirm-row")
        strip.hide()
        layout = column(strip, spacing=BLOCK_GAP)
        self.confirm_text = QLabel("", strip)
        self.confirm_text.setObjectName("ai-settings-delete-model-confirm-text")
        self.confirm_text.setWordWrap(True)
        layout.addWidget(self.confirm_text)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SETTINGS_GROUP_GAP // 2)
        self.confirm_button = QPushButton(MODEL_DELETE_CONFIRM_ACTION, strip)
        self.confirm_button.setObjectName("ai-settings-delete-model-confirm")
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.clicked.connect(self._on_confirm_clicked)
        self.cancel_button = QPushButton(MODEL_DELETE_CANCEL_ACTION, strip)
        self.cancel_button.setObjectName("ai-settings-delete-model-cancel")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.cancel_delete)
        row.addWidget(self.confirm_button)
        row.addWidget(self.cancel_button)
        row.addStretch(1)
        layout.addLayout(row)
        for widget in (strip, self.confirm_button, self.cancel_button):
            widget.installEventFilter(self)
        self.confirm = strip
        return strip

    # ------------------------------------------------------------------ 读
    def models(self) -> list[str]:
        """当前画在屏上的模型 ID（顺序 = 用户看到的顺序）。"""
        return [row.model_id for row in self.rows]

    @property
    def in_use(self) -> str:
        return self._in_use

    @property
    def pending(self) -> str | None:
        """正在等确认的那个模型 ID（没有就是 `None`）。"""
        return self._pending

    # ------------------------------------------------------------------ 画
    def set_models(self, models: Iterable[Mapping[str, Any]], *, in_use: str = "") -> None:
        """按文档里那份 `models[]` 重画；`in_use` 是 `assistantModelRef` 命中的模型 ID。

        `in_use` 只认"这一条连接里的那个默认模型"——跨连接同名不算（判定与
        `_sync_delete_row` 同一个：connectionId + modelId 一起比）。
        """
        self._models = [dict(row) for row in (models or [])]
        self._in_use = str(in_use or "")
        while self._rows_layout.count():
            item = self._rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.rows = []
        self.separators: list[QWidget] = []
        for index, entry in enumerate(self._models):
            model_id = str(entry.get("id") or "")
            row = ModelRow(index, model_id, entry.get("facts"), in_use=model_id == self._in_use,
                           parent=self._rows_holder)
            row.installEventFilter(self._grow)
            if row.default_button is not None:
                row.default_button.clicked.connect(
                    lambda _checked=False, name=model_id: self.default_requested.emit(name))
            if row.delete_button is not None:
                row.delete_button.clicked.connect(
                    lambda _checked=False, name=model_id: self.ask_delete(name))
            if self.rows:
                # 列表行之间一条 1px 发丝线（与组内行同一种笔、同样左右内缩）：
                # 两行紧挨着、又没有线的列表，读起来像同一段的折行。
                separator = _separator(self._rows_holder)
                self._rows_layout.addWidget(separator)
                self.separators.append(separator)
            self._rows_layout.addWidget(row)
            self.rows.append(row)
        self._rows_holder.setVisible(bool(self.rows))
        self.empty_label.setVisible(not self.rows)
        if self._pending is not None and self._pending not in self.models():
            self.clear_delete()

    def set_busy(self, busy: bool) -> None:
        """请求中：按钮变 `获取中…` 并禁用（规格 §3.2）。"""
        self.fetch_button.setText(MODEL_MODELS_FETCHING if busy else MODEL_MODELS_FETCH)
        self.fetch_button.setEnabled(not busy)
        self.add_button.setEnabled(not busy)

    # ------------------------------------------------------------------ 添加
    def reveal_add(self) -> None:
        """`添加模型` 展开一行输入（手填兜底，发现失败也照样能用）。"""
        self.add_edit.show()
        self.add_edit.setFocus()

    def _on_add_submitted(self) -> None:
        text = self.add_edit.text().strip()
        if not text:
            return
        self.add_edit.clear()
        self.add_edit.hide()
        self.add_requested.emit(text)

    # ------------------------------------------------------------------ 删除
    def ask_delete(self, model_id: str) -> None:
        """摆出确认条：点名目标 + 说清不可自动恢复 + 还要点一次『保存』。"""
        name = str(model_id or "").strip()
        if not name or name == self._in_use:
            return
        self._pending = name
        self.confirm_text.setText(MODEL_DELETE_CONFIRM.format(model=name))
        self.confirm.show()
        self.cancel_button.setFocus()

    def cancel_delete(self) -> None:
        if self._pending is None and not self.confirm.isVisible():
            return
        self.clear_delete()
        self.delete_cancelled.emit()

    def clear_delete(self) -> None:
        """静默收起确认条（页面重读时用：不发信号，本次没有人取消）。"""
        self._pending = None
        flipped = not self.confirm.isHidden()
        self.confirm.hide()
        if flipped:
            # 确认条收起来会改变本列表的高：本列表挂在一条 `Fixed` 的整宽控件行里，
            # 父布局缓存了带确认条的高（实测 272 → 222 要 4 轮 `processEvents` 才收，
            # 那一截死白画在「模型」组底）。见 `settings_rows.sync_height`。
            sync_height(self)

    def _on_confirm_clicked(self) -> None:
        name = self._pending
        self.clear_delete()
        if name:
            self.delete_confirmed.emit(name)

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        """`Esc` 取消这次删除（与页面里其他页内输入同一条口径：Esc 只撤这一次）。"""
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            if self._pending is not None:
                self.cancel_delete()
                return True
        return False
