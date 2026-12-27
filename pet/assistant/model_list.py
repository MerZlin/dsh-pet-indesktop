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
- 每行都有 `编辑能力` 按钮（当前编辑目标那行呈选中态）：只把编辑目标交给宿主，**不**改默认；
  非在用行另给 `设为默认` + `删除`；在用行不给默认/删除按钮，次行写清"为什么不能删"
  （判据与 `_sync_delete_row` 同一条：在用就是不能删，不是禁用按钮）。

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

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from . import chrome, model_caps, theme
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
from .readonly_fact import ElidedFact, WrappingFact
from .settings_visual import SHORT_WIDTH, SettingsLineEdit, column

#: 契约能力 → （支持的说法，不支持的说法）。键表只有 `model_caps.CONTRACT_KEYS` 那一份。
CAPABILITY_WORDS = (
    (model_caps.IMAGE_KEY, MODEL_MODELS_CAP_IMAGE),
    (model_caps.TOOL_KEY, MODEL_MODELS_CAP_TOOL),
    (model_caps.THINKING_KEY, MODEL_MODELS_CAP_THINKING),
)

#: 首屏概览里默认模型的标题与缺省态（徽标仍用 `settings_copy.MODEL_MODELS_IN_USE`）。
ACTIVE_TITLE = "默认模型"
NO_DEFAULT_MODEL = "还没选默认模型"
#: 键盘提示（读屏 / 悬停可读；列表本身仍是常显动作，不靠隐藏菜单）。
MODEL_EDIT_CAPABILITY = "高级配置"
ROW_KEYS_HINT = "方向键切换模型，回车设为默认，Tab 或右方向键到「高级配置」改能力，Delete 删除"
ROW_ACTIVE_HINT = "当前默认模型；方向键切换模型，Tab 或右方向键到「高级配置」改能力"
ADD_KEYS_HINT = "回车添加；Esc 取消"
ACTIVE_HINT = "顶栏模型按钮显示的默认模型"

#: 行内距（与 `SettingsRow` 的上下内距同一档，行与行之间才读得出是同一种行）
ROW_PAD_Y = theme.SETTINGS_ROW_PAD_Y
#: 行标题与次行之间
ROW_LINE_GAP = 4
#: 行节点（列表行 / 空态 / 确认条）之间
BLOCK_GAP = 8
#: 徽标 / 动作按钮的左右内距（22px 药丸靠它把两个字撑开）
PILL_PAD_X = 8
#: 动作按钮的横向内距
ACTION_PAD_X = 8
#: 模型行圆角底色内部左右内距（文字与按钮缩进一致，选中洗色有呼吸）
ROW_PAD_X = 8

#: 本控件的局部样式表（B7 复核：**留在原处**，理由写在这里，别再当成"没收口的欠账"）。
#:
#: 这三档灰与「在用」徽标是给**动态生成的行**写的：每一行的控件都带着自己的序号
#: （`model-row-id-3`），只能按属性匹配。收进 `settings_visual.qss` 就得给每条加宿主前缀
#: 再写一遍（`QWidget#assistant-settings-host QLabel[modelRole="meta"]` 共 8 条），而屏上
#: 结果逐字相同——实测这几条挂在行自己身上，最终落到控件上的就是它（`model-row-meta`
#: 量到 `INK_3`），宿主那条泛化的 `QLabel` 规则没有盖掉它们。搬一遍等于把同一份颜色写
#: 第二处，只会多一个会漂的出处。
#: 选择器用**属性**而不是 objectName：按名字匹配等于给每一行再写一条规则。
#:
#: 令牌按控件父链上的 config 现取（F6）；徽标文字超过 4.5 才换可读后备令牌
#: （暗色 PRIMARY_DEEP on PRIMARY_SOFT 只有 3.31）。
def _tokens_for(widget) -> dict[str, str]:
    return chrome.theme_tokens(chrome.widget_config(widget))


def _colour(tokens: dict[str, str], name: str) -> str:
    return chrome.token_hex(name, tokens)


def _badge_ink(tokens: dict[str, str]) -> str:
    background = chrome.token_colour("PRIMARY_SOFT", tokens)
    return chrome.readable_hex(
        "PRIMARY_DEEP", background, tokens=tokens, minimum=4.5,
        fallbacks=("INK", "INK_2", "INK_3"))


def _list_qss(tokens: dict[str, str]) -> str:
    root = "QWidget#ai-settings-model-list "
    ink = _colour(tokens, "INK")
    ink2 = _colour(tokens, "INK_2")
    ink3 = _colour(tokens, "INK_3")
    return (
        f"{root}QLabel#model-row-id-active {{ color: {ink}; font-size: {theme.LIST_TITLE_PX}px; font-weight: 500; }}"
        f"{root}QLabel[modelRole=\"id\"] {{"
        f" color: {ink}; font-size: {theme.LIST_TITLE_PX}px; font-weight: 500;"
        " }"
        f"{root}QLabel[modelRole=\"meta\"] {{"
        f" color: {ink3}; font-size: {theme.AUX_PX}px; font-weight: 400;"
        " }"
        f"{root}QLabel[modelRole=\"badge\"] {{"
        f" background: {_colour(tokens, 'PRIMARY_SOFT')};"
        f" color: {_badge_ink(tokens)}; font-size: {theme.AUX_PX}px;"
        f" border-radius: {theme.TAG_HEIGHT // 2}px;"
        " }"
        f"{root}QLabel#model-list-empty {{"
        f" color: {ink3}; font-size: {theme.AUX_PX}px;"
        " }"
        f"{root}QPushButton[modelAction=\"true\"] {{"
        " background: transparent;"
        " border: 1px solid transparent;"
        f" border-radius: {theme.RADIUS_FIELD}px;"
        f" color: {ink2}; font-size: {theme.LIST_TITLE_PX}px; font-weight: 400;"
        f" padding: 0 {ACTION_PAD_X - 3}px; min-height: 28px;"
        " }"
        f"{root}QPushButton[modelAction=\"true\"]:hover {{"
        f" background: {_colour(tokens, 'SURFACE_HOVER')}; color: {ink};"
        " }"
        f"{root}QPushButton[modelEmphasis=\"true\"] {{"
        f" background: {_colour(tokens, 'FIELD')};"
        f" border: 1px solid {_colour(tokens, 'LINE_STRONG')};"
        f" border-radius: {theme.RADIUS_FIELD}px; color: {ink}; font-weight: 500;"
        f" padding: 0 {ACTION_PAD_X + 4}px;"
        " }"
        f"{root}QPushButton[modelEmphasis=\"true\"]:hover {{"
        f" background: {_colour(tokens, 'SURFACE_HOVER')};"
        f" border-color: {_colour(tokens, 'LINE_STRONG')};"
        " }"
        f"{root}QPushButton[modelEmphasis=\"true\"]:pressed {{"
        f" background: {_colour(tokens, 'PRESSED')};"
        " }"
        f"{root}QPushButton[modelEmphasis=\"true\"]:disabled {{"
        f" background: {_colour(tokens, 'SURFACE_HOVER')}; color: {ink3};"
        " }"
        f"{root}QPushButton[modelAction=\"true\"]:checked {{"
        f" background: {_colour(tokens, 'PRIMARY_SOFT')};"
        f" color: {ink}; font-weight: 500;"
        " border: 1px solid transparent;"
        f" border-radius: {theme.RADIUS_FIELD}px;"
        " }"
        f"{root}QPushButton[modelAction=\"true\"]:checked:hover {{"
        f" background: {_colour(tokens, 'SURFACE_SELECTED')};"
        " }"
        f"{root}QPushButton[modelAction=\"true\"]:focus {{"
        f" border: 1px solid {_colour(tokens, 'WATER')};"
        " }"
        f"{root}QPushButton[modelAction=\"true\"]:disabled {{"
        f" color: {ink3}; background: transparent;"
        " }"
        f"{root}QWidget[modelRow=\"true\"] {{"
        " background: transparent;"
        " border: 1px solid transparent;"
        f" border-radius: {theme.RADIUS_FIELD}px;"
        " }"
        f"{root}QWidget[modelRow=\"true\"]:hover {{"
        f" background: {_colour(tokens, 'SURFACE_HOVER')};"
        " }"
        f"{root}QWidget[modelRow=\"true\"][editTarget=\"true\"] {{"
        f" background: {_colour(tokens, 'SURFACE_HOVER')};"
        f" border-color: {_colour(tokens, 'SURFACE_RULE')};"
        " }"
        f"{root}QWidget[modelRow=\"true\"][rowFocus=\"true\"] {{"
        f" border-color: {_colour(tokens, 'WATER')};"
        " }"
        "QLabel#model-list-active {"
        f" color: {_colour(tokens, 'INK_3')};"
        " }"
        "QLabel#model-row-id-active {"
        f" color: {_colour(tokens, 'INK')};"
        " }"
        "QWidget#ai-settings-delete-model-confirm-row {"
        f" background: {_colour(tokens, 'DANGER_SOFT')};"
        f" border: 1px solid {_colour(tokens, 'FAIL_EDGE')};"
        f" border-radius: {theme.RADIUS_FIELD}px;"
        " }"
    )


def _delete_qss(tokens: dict[str, str], index: int) -> str:
    return _list_qss(tokens) + (
        f"QWidget#ai-settings-model-list QPushButton#model-row-delete-{index} {{"
        f" color: {_colour(tokens, 'FAIL_TEXT')}; }}"
    )


#: 缺省亮色表（外部对照用；控件运行时按 config 现算）。
_LIST_QSS = _list_qss(theme.TOKENS)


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
    """行内次行只写上下文与**已声明的正向能力**；不支持/未声明细节和不可删原因移到 tooltip 与读屏说明。

    `in_use` 参数保留兼容调用签名，不再把「在用模型不能删除」塞进主阅读次行。
    """
    parts = []
    context = context_text(facts)
    if context:
        parts.append(MODEL_MODELS_CONTEXT.format(n=context))
    for key, words in CAPABILITY_WORDS:
        if model_caps.state_of(facts, key):
            parts.append(words[0])
    return MODEL_MODELS_META_SEP.join(parts)


def detail_facts_text(facts: Mapping[str, Any] | None, *, in_use: bool) -> str:
    """完整已声明能力明细（含不支持项，未声明仍不猜）与在用不可删原因，供 tooltip / 读屏用。"""
    parts = meta_parts(facts)
    if in_use:
        parts.append(MODEL_MODELS_CANNOT_DELETE)
    return MODEL_MODELS_META_SEP.join(parts)


_ROW_SYNC_ACTIVE = False


class _GrowWithWidth(QObject):
    """让行跟着**自己的宽度**长高：次行折行时不许裁字。

    与 `execution_page._GrowWithText` 是同一个手法（那里写清了成因：`SettingsRow` 与
    本控件的行都是 `Preferred × Fixed`，换行 QLabel 的 `sizeHint()` 按它自己偏好的宽度
    算，列一窄文字就被下一行裁掉）。两份各自十几行，比跨模块 import 一个私有类干净。
    """

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Resize and isinstance(watched, ModelRow):
            watched._sync_row_height()
        return False


def _separator(parent: QWidget, tokens: dict[str, str] | None = None) -> QWidget:
    """列表行之间的发丝线：1px 当前 `LINE` 令牌，左右内缩与组内行同一个数。"""
    tokens = tokens if tokens is not None else _tokens_for(parent)
    holder = QWidget(parent)
    holder.setObjectName("model-row-separator-holder")
    holder.setFixedHeight(1)
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
    layout.setSpacing(0)
    line = QWidget(holder)
    line.setObjectName("model-row-separator")
    line.setFixedHeight(1)
    line.setStyleSheet(_list_qss(tokens) + "QWidget#model-row-separator {"
                       f" background: {_colour(tokens, 'LINE')}; border: none; }}")
    layout.addWidget(line)
    return holder


def _action_button(text: str, parent: QWidget, *, name: str,
                   tokens: dict[str, str] | None = None) -> QPushButton:
    """行内动作按钮：透明底、无边（平台默认按钮在这张白面上像一块贴纸）。"""
    tokens = tokens if tokens is not None else _tokens_for(parent)
    button = QPushButton(text, parent)
    button.setObjectName(name)
    button.setProperty("modelAction", True)
    button.setMinimumHeight(28)
    button.setFlat(True)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    # 不在按钮自身塞整份 _list_qss：由父列表 #ai-settings-model-list 的统一 QSS 覆盖，
    # 否则按钮自身建时亮色样式会在主题热更后盖过 refresh_theme 刷新的父列表样式。
    return button


class ModelRow(QWidget):
    """一个模型一行：ID / 次行 / （在用徽标）/ `编辑能力` / `设为默认` / `删除`。"""

    def __init__(self, index: int, model_id: str, facts: Mapping[str, Any] | None, *,
                 in_use: bool, edit_target: bool = False, parent: QWidget | None = None,
                 tokens: dict[str, str] | None = None) -> None:
        super().__init__(parent)
        self.index = index
        self.model_id = str(model_id)
        self._tokens = tokens if tokens is not None else _tokens_for(self)
        self._list_qss = _list_qss(self._tokens)
        self.setObjectName(f"model-row-{index}")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setProperty("modelRow", True)
        self.setProperty("inUse", bool(in_use))
        self.setProperty("editTarget", bool(edit_target))
        self.setProperty("rowFocus", False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAccessibleName(self.model_id)
        detail_line = detail_facts_text(facts, in_use=in_use)
        self._detail_tip_text = detail_line
        if detail_line:
            self.setToolTip(detail_line)
        self.setAccessibleDescription(
            f"{detail_line}。"
            f"{ROW_ACTIVE_HINT if in_use else ROW_KEYS_HINT}")

        line = QHBoxLayout(self)
        line.setContentsMargins(ROW_PAD_X, ROW_PAD_Y, ROW_PAD_X, ROW_PAD_Y)
        line.setSpacing(theme.SPACE_8)
        self._updating_height = False

        copy = QWidget(self)
        copy.setMinimumWidth(0)
        copy_layout = column(copy, spacing=ROW_LINE_GAP)
        self.id_label = ElidedFact(self.model_id, copy)
        self.id_label.setObjectName(f"model-row-id-{index}")
        self.id_label.setProperty("modelRole", "id")
        self.id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.meta_text = meta_text(facts, in_use=in_use)
        self.meta_label = WrappingFact(self.meta_text, copy)
        self.meta_label.setObjectName(f"model-row-meta-{index}")
        self.meta_label.setProperty("modelRole", "meta")
        self.meta_label.setWordWrap(True)
        self.meta_label.installEventFilter(self)
        self.meta_label.setVisible(bool(self.meta_label.text()))
        if detail_line:
            self.meta_label.setToolTip(detail_line)
            self.id_label.setToolTip(detail_line)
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
            self.badge.setStyleSheet(self._list_qss)
            self.badge.setToolTip(MODEL_MODELS_CANNOT_DELETE)
            line.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # 「编辑能力」每行都有且与「设为默认」解耦：选中态只表示编辑器当前对准谁。
        self.edit_button: QPushButton | None = _action_button(
            MODEL_EDIT_CAPABILITY, self, name=f"model-row-edit-{index}",
            tokens=self._tokens)
        self.edit_button.setCheckable(True)
        self.edit_button.setChecked(bool(edit_target))
        self.edit_button.setProperty("modelEdit", True)
        self.edit_button.setToolTip("高级配置：编辑这个模型的上下文、最大输出、思考档位与多模态能力，不改变默认模型")
        self.edit_button.setAccessibleName(f"{MODEL_EDIT_CAPABILITY}：{self.model_id}")
        self.set_edit_target(bool(edit_target))
        line.addWidget(self.edit_button, 0, Qt.AlignmentFlag.AlignVCenter)

        # 在用行**不给**默认/删除按钮（规格 §3.1 / §2.1 第 11 条）：能点的动作与"不能做这件事"
        # 不在同一行出现，靠隐藏而不是靠禁用——禁用按钮看着像"以后也许能点"。
        self.default_button: QPushButton | None = None
        self.delete_button: QPushButton | None = None
        if not in_use:
            self.default_button = _action_button(
                MODEL_MODELS_DEFAULT, self, name=f"model-row-default-{index}",
                tokens=self._tokens)
            self.default_button.setAccessibleName(f"{MODEL_MODELS_DEFAULT}：{self.model_id}")
            self.default_button.setAccessibleDescription("设为顶栏使用的默认模型，下一轮提问生效")
            self.delete_button = _action_button(
                MODEL_MODELS_DELETE, self, name=f"model-row-delete-{index}",
                tokens=self._tokens)
            self.delete_button.setAccessibleName(f"{MODEL_MODELS_DELETE}：{self.model_id}")
            self.delete_button.setAccessibleDescription("删除前会在列表内确认一次")
            # 删除是唯一的危险动作：红字（与 B3 之前那一枚 `删除此模型` 同一档色），
            # 其余动作沿用主色。qss 由 B7 统一收口，这里只给这一枚按钮上色。
            self.delete_button.setStyleSheet(_delete_qss(self._tokens, index))
            line.addWidget(self.default_button, 0, Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(self.delete_button, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_edit_target(self, selected: bool) -> None:
        """只更新编辑目标选中态（不触发默认模型变更，也不动本行其它按钮）。"""
        selected = bool(selected)
        self.setProperty("editTarget", selected)
        self.edit_button.setChecked(selected)
        self.edit_button.setAccessibleDescription(
            "当前正在编辑这个模型的能力与上下文，不改变默认模型"
            if selected else "点一下打开这个模型的高级配置（能力与上下文），不改变默认模型")
        for widget in (self, self.edit_button):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

    def refresh_theme(self, tokens: dict[str, str] | None = None) -> None:
        """按当前生效令牌重套本行的局部样式。"""
        self._tokens = tokens if tokens is not None else _tokens_for(self)
        self._list_qss = _list_qss(self._tokens)
        if self.badge is not None:
            self.badge.setStyleSheet(self._list_qss)
        if self.edit_button is not None:
            self.edit_button.setStyleSheet(self._list_qss)
        if self.default_button is not None:
            self.default_button.setStyleSheet(self._list_qss)
        if self.delete_button is not None:
            self.delete_button.setStyleSheet(_delete_qss(self._tokens, self.index))
        self.update()

    def _right_widgets(self) -> list:
        return [w for w in (getattr(self, "badge", None), getattr(self, "edit_button", None),
                            getattr(self, "default_button", None), getattr(self, "delete_button", None))
                if w is not None and not w.isHidden()]

    def _needed_meta_height(self) -> int:
        if not self.meta_label.text():
            return 0
        right_widgets = self._right_widgets()
        right_w = sum(max(w.sizeHint().width(), w.minimumWidth()) for w in right_widgets)
        line_lay = self.layout()
        spacing = line_lay.spacing() if line_lay is not None else theme.SPACE_8
        # 次行与右侧控件同处一条 QHBoxLayout：折行宽只由当前行宽与间距算，纯函数一次收敛，
        # 绝不读上一轮 meta_label.width()（跨行 sync_height 时旧宽与新宽交替会造成乒乓循环）。
        outer = line_lay.contentsMargins() if line_lay is not None else None
        left_m = outer.left() if outer is not None else ROW_PAD_X
        right_m = outer.right() if outer is not None else ROW_PAD_X
        gaps = spacing * max(0, 1 + len(right_widgets) - 1)
        avail = self.width() - right_w - left_m - right_m - gaps
        meta_w = max(48, int(avail))
        return max(self.meta_label.heightForWidth(meta_w), self.meta_label.fontMetrics().lineSpacing())

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if watched is getattr(self, "meta_label", None) and event.type() in (
                QEvent.Type.Resize, QEvent.Type.FontChange):
            self._sync_row_height()
        return super().eventFilter(watched, event)

    def _row_metrics(self) -> tuple[int, int]:
        """→ (meta_h, row_h)：与官方渲染守卫 `max(sizeHint, heightForWidth)` 同一口径（meta minH 恒为 0）。"""
        meta_h = self._needed_meta_height()
        right_widgets = self._right_widgets()
        btn_h = max((max(w.sizeHint().height(), 28) for w in right_widgets), default=28)
        id_h = self.id_label.sizeHint().height()
        content_h = id_h + (meta_h + ROW_LINE_GAP if meta_h else 0)
        row_h = max(theme.SETTINGS_ROW_MIN_H, content_h + 2 * ROW_PAD_Y, btn_h + 2 * ROW_PAD_Y)
        return meta_h, row_h

    def _sync_row_height(self, *, defer: bool = True) -> None:
        if getattr(self, "_updating_height", False):
            return
        self._updating_height = True
        try:
            if self.meta_label.minimumHeight() != 0:
                self.meta_label.setMinimumHeight(0)
            _meta_h, row_h = self._row_metrics()
            if self.minimumHeight() == row_h and getattr(self, "_applied_row_h", None) == row_h:
                return
            self._applied_row_h = row_h
            self.setMinimumHeight(row_h)
            self.updateGeometry()
            if defer:
                node = self.parentWidget()
                while node is not None and not isinstance(node, ModelList):
                    node = node.parentWidget()
                if isinstance(node, ModelList):
                    node.schedule_height_sync()
        finally:
            self._updating_height = False

    def _settle_after_layout(self) -> None:
        self._sync_row_height(defer=False)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        _meta_h, row_h = self._row_metrics()
        return QSize(self.layout().sizeHint().width(), row_h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        # 行高是 `_row_metrics` 的纯函数：最小高与 sizeHint 同源，父布局 min 与 hint 不分叉。
        _meta_h, row_h = self._row_metrics()
        return QSize(0, row_h)


class ModelList(QWidget):
    """模型列表（见模块文档）。信号只交出"用户点了谁"，不写盘。"""

    default_requested = Signal(str)
    edit_requested = Signal(str)
    delete_confirmed = Signal(str)
    delete_cancelled = Signal()
    add_requested = Signal(str)
    fetch_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ai-settings-model-list")
        # `Expanding` 横向策略是给 `SettingsRow` 看的：它据此把整个列表放在文案**下面**
        # 占一整行（单下拉那种"文案在左、控件在右"的排法放不下一个有次行的列表）。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._tokens = _tokens_for(self)
        self.setStyleSheet(_list_qss(self._tokens))
        self._models: list[dict[str, Any]] = []
        self._in_use = ""
        self._edit_model = ""
        self._pending: str | None = None
        self.rows: list[ModelRow] = []
        self._grow = _GrowWithWidth(self)
        self._focused_index = -1
        self._delete_return_model: str | None = None
        self._focus_after_rebuild: int | None = None
        self._height_sync_queued = False
        self._in_height_sync = False

        root = column(self, spacing=BLOCK_GAP)
        root.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)

        self._rows_holder = QWidget(self)
        self._rows_layout = column(self._rows_holder, spacing=0)
        self._rows_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        root.addWidget(self._rows_holder)

        self.empty_label = QLabel(MODEL_MODELS_EMPTY, self)
        self.empty_label.setObjectName("model-list-empty")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()
        root.addWidget(self.empty_label)

        root.addWidget(self._build_confirm())

        self.toolbar = QWidget(self)
        self.toolbar.setObjectName("model-list-actions")
        self.add_edit = SettingsLineEdit(self.toolbar)
        self.add_edit.setFixedWidth(SHORT_WIDTH)
        self.add_edit.setObjectName("ai-settings-add-model-input")
        self.add_edit.setPlaceholderText(MODEL_MODELS_ADD_PLACEHOLDER)
        self.add_edit.setAccessibleName(MODEL_MODELS_ADD_PLACEHOLDER)
        self.add_edit.returnPressed.connect(self._on_add_submitted)
        self.add_edit.setToolTip(ADD_KEYS_HINT)
        self.add_edit.setAccessibleDescription(
            f"{MODEL_MODELS_ADD_PLACEHOLDER}；{ADD_KEYS_HINT}")
        self.add_edit.hide()
        self.add_edit.installEventFilter(self)
        toolbar = column(self.toolbar, spacing=BLOCK_GAP)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(theme.SETTINGS_GROUP_GAP // 2)
        self.fetch_button = _action_button(
            MODEL_MODELS_FETCH, self, name="ai-settings-fetch-models", tokens=self._tokens)
        self.fetch_button.setProperty("modelEmphasis", True)
        self.fetch_button.setToolTip(f"{MODEL_MODELS_FETCH}：只读当前这一家的模型列表，不会发提问")
        self.fetch_button.setAccessibleDescription("读取这一家的模型列表，不发提问；失败后可直接重试")
        self.fetch_button.clicked.connect(self.fetch_requested)
        self.add_button = _action_button(
            MODEL_MODELS_ADD, self, name="ai-settings-add-model", tokens=self._tokens)
        self.add_button.setToolTip(f"{MODEL_MODELS_ADD}：手填模型 ID，{ADD_KEYS_HINT}")
        self.add_button.clicked.connect(self.reveal_add)
        self.active_label = ElidedFact(parent=self.toolbar)
        self.active_label.setObjectName("model-row-id-active")
        self.active_title = QLabel(self.toolbar)
        self.active_title.setObjectName("model-list-active")
        self.active_title.setToolTip(ACTIVE_HINT)
        self.key_button = _action_button(
            "密钥设置", self.toolbar, name="model-list-key", tokens=self._tokens)
        self.key_button.setToolTip("前往连接与密钥")
        buttons.addWidget(self.active_title)
        buttons.addWidget(self.active_label, 1)
        buttons.addWidget(self.fetch_button)
        buttons.addWidget(self.add_button)
        buttons.addStretch(1)
        buttons.addWidget(self.key_button)
        toolbar.addLayout(buttons)
        toolbar.addWidget(self.add_edit, 0, Qt.AlignmentFlag.AlignLeft)
        root.addWidget(self.toolbar)

        self.set_models([], in_use="")

    # ------------------------------------------------------------------ 构建
    def _build_confirm(self) -> QWidget:
        """行级删除的页内确认条（对象名沿用 B3 之前那一套）。"""
        strip = QWidget(self)
        strip.setObjectName("ai-settings-delete-model-confirm-row")
        strip.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        strip.hide()
        layout = column(strip, spacing=BLOCK_GAP, margins=(12, 10, 12, 10))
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
    def _content_height(self) -> int:
        lay = self.layout()
        if lay is None:
            return 0
        margins = lay.contentsMargins()
        visible_items = [lay.itemAt(i) for i in range(lay.count())
                         if lay.itemAt(i).widget() is None or lay.itemAt(i).widget().isVisible()]
        heights = [max(it.sizeHint().height(), it.minimumSize().height()) for it in visible_items]
        gaps = lay.spacing() * max(0, len(heights) - 1)
        return int(margins.top() + margins.bottom() + gaps + sum(heights))

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        base = super().sizeHint()
        return QSize(base.width(), self._content_height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(0, self._content_height())

    def models(self) -> list[str]:
        """当前画在屏上的模型 ID（顺序 = 用户看到的顺序）。"""
        return [row.model_id for row in self.rows]

    @property
    def in_use(self) -> str:
        return self._in_use

    @property
    def edit_model(self) -> str:
        """当前画成「编辑中」选中态的模型 ID（不是默认模型，两个概念分开存）。"""
        return self._edit_model

    @property
    def pending(self) -> str | None:
        """正在等确认的那个模型 ID（没有就是 `None`）。"""
        return self._pending

    # ------------------------------------------------------------------ 画
    def set_models(self, models: Iterable[Mapping[str, Any]], *, in_use: str = "",
                   edit_model: str | None = None) -> None:
        """按文档里那份 `models[]` 重画；`in_use` 是默认，`edit_model` 是能力编辑目标。

        `in_use` 只认"这一条连接里的那个默认模型"——跨连接同名不算（判定与
        `_sync_delete_row` 同一个：connectionId + modelId 一起比）。`edit_model` 不传时
        沿用列表自己记的编辑目标，失效后回落到 `in_use` 或第一行。

        重画前记下焦点所在的模型行与按钮位置，发现/切换/改默认回来时把焦点放回同一行，
        键盘操作不会因为一次重读丢焦点。
        """
        focus_widget = self.focusWidget()
        focused_row = self._row_for_widget(focus_widget) if focus_widget is not None else None
        focused_model = focused_row.model_id if focused_row is not None else ""
        focused_part = self._part_of(focused_row, focus_widget) if focused_row is not None else "row"
        self._models = [dict(row) for row in (models or [])]
        self._in_use = str(in_use or "")
        ids = [str(row.get("id") or "") for row in self._models]
        requested_edit = str(edit_model) if edit_model is not None else self._edit_model
        if requested_edit not in ids:
            requested_edit = (self._in_use if self._in_use in ids
                              else (ids[0] if ids else ""))
        self._edit_model = requested_edit
        self._sync_summary()
        while self._rows_layout.count():
            item = self._rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.rows = []
        self.separators: list[QWidget] = []
        tokens = _tokens_for(self)
        if tokens != self._tokens:
            self._tokens = tokens
            self.setStyleSheet(_list_qss(tokens))
            self._apply_toolbar_style(tokens)
        for index, entry in enumerate(self._models):
            model_id = str(entry.get("id") or "")
            row = ModelRow(index, model_id, entry.get("facts"), in_use=model_id == self._in_use,
                           edit_target=model_id == self._edit_model,
                           parent=self._rows_holder, tokens=tokens)
            row.installEventFilter(self._grow)
            row.installEventFilter(self)
            if row.edit_button is not None:
                row.edit_button.clicked.connect(
                    lambda _checked=False, name=model_id: self.edit_requested.emit(name))
                row.edit_button.installEventFilter(self)
            if row.default_button is not None:
                row.default_button.clicked.connect(
                    lambda _checked=False, name=model_id: self.default_requested.emit(name))
                row.default_button.installEventFilter(self)
            if row.delete_button is not None:
                row.delete_button.clicked.connect(
                    lambda _checked=False, name=model_id: self.ask_delete(name))
                row.delete_button.installEventFilter(self)
            if self.rows:
                # 列表行之间一条 1px 发丝线（与组内行同一种笔、同样左右内缩）：
                # 两行紧挨着、又没有线的列表，读起来像同一段的折行。
                separator = _separator(self._rows_holder, tokens)
                self._rows_layout.addWidget(separator)
                self.separators.append(separator)
            self._rows_layout.addWidget(row)
            self.rows.append(row)
        self._rows_holder.setVisible(bool(self.rows))
        self.empty_label.setVisible(not self.rows)
        if self._pending is not None and self._pending not in self.models():
            self.clear_delete()
        if self._apply_pending_focus():
            pass
        elif focused_model and self.rows:
            restored = next((row for row in self.rows if row.model_id == focused_model), None)
            if restored is not None:
                self._focus_widget(
                    self._part_widget(restored, focused_part), Qt.FocusReason.OtherFocusReason)
        self._settle_heights_now()
        QTimer.singleShot(0, self, self._sync_focus_state)

    def schedule_height_sync(self) -> None:
        if self._height_sync_queued or self._in_height_sync:
            return
        self._height_sync_queued = True
        QTimer.singleShot(0, self, self._run_scheduled_height_sync)

    def _run_scheduled_height_sync(self) -> None:
        self._height_sync_queued = False
        self._settle_heights_now()

    def _settle_heights_now(self) -> None:
        if self._in_height_sync:
            return
        self._in_height_sync = True
        try:
            for row in self.rows:
                row._sync_row_height(defer=False)
            self.setMinimumHeight(self._content_height())
            sync_height(self)
        finally:
            self._in_height_sync = False

    def set_edit_model(self, model_id: str) -> bool:
        """原地更新编辑目标选中态（不重建行，因此不丢按钮焦点、不写盘）。"""
        name = str(model_id or "").strip()
        if name and name not in self.models():
            return False
        self._edit_model = name
        for row in self.rows:
            row.set_edit_target(row.model_id == name)
        return True

    def _sync_summary(self) -> None:
        has_models = bool(self._models)
        self.active_title.setText(MODEL_MODELS_IN_USE if self._in_use else ACTIVE_TITLE)
        self.active_title.setAccessibleName(ACTIVE_TITLE)
        self.active_title.setVisible(has_models and self.active_title.parentWidget() is self.toolbar)
        self.active_label.setText(self._in_use or NO_DEFAULT_MODEL)
        self.active_label.setAccessibleName(
            f"{ACTIVE_TITLE}：{self._in_use}" if self._in_use else NO_DEFAULT_MODEL)
        self.active_label.setToolTip(
            f"{ACTIVE_HINT}：{self._in_use}" if self._in_use else NO_DEFAULT_MODEL)
        self.active_label.setVisible(has_models)

    def _apply_toolbar_style(self, tokens: dict[str, str] | None = None) -> None:
        tokens = tokens if tokens is not None else self._tokens
        self.toolbar.setStyleSheet(_list_qss(tokens))

    def refresh_theme(self, tokens: dict[str, str] | None = None) -> None:
        """按当前 config 根的生效令牌重套列表与所有行的局部 QSS。"""
        tokens = tokens if tokens is not None else _tokens_for(self)
        self._tokens = tokens
        self.setStyleSheet(_list_qss(tokens))
        self._apply_toolbar_style(tokens)
        for row in self.rows:
            row.refresh_theme(tokens)
        separator_qss = _list_qss(tokens) + "QWidget#model-row-separator {"
        separator_qss += f" background: {_colour(tokens, 'LINE')}; border: none; }}"
        for holder in self.separators:
            line = holder.findChild(QWidget, "model-row-separator")
            if line is not None:
                line.setStyleSheet(separator_qss)
        self.update()

    def place_actions(self, _overview) -> None:
        """发现与添加固定在模型组顶部；服务商组不再复述这条主路径。"""
        self.key_button.setVisible(bool(self.rows))
        self.active_label.setVisible(bool(self.rows))
        self.active_title.setVisible(bool(self.rows) and self.active_title.parentWidget() is self.toolbar)
        self._apply_toolbar_style()
        self.layout().insertWidget(0, self.toolbar)
        self.toolbar.show()
        sync_height(self)

    def clear_add(self) -> None:
        self.add_edit.clear()
        self.add_edit.hide()
        if self.toolbar.layout() is not None:
            self.toolbar.layout().activate()
        sync_height(self.toolbar)

    def set_busy(self, busy: bool) -> None:
        """请求中：按钮变 `获取中…` 并禁用（规格 §3.2）。"""
        self.fetch_button.setText(MODEL_MODELS_FETCHING if busy else MODEL_MODELS_FETCH)
        self.fetch_button.setEnabled(not busy)
        self.add_button.setEnabled(not busy)

    # ------------------------------------------------------------------ 添加
    def reveal_add(self) -> None:
        """`添加模型` 展开一行输入（手填兜底，发现失败也照样能用）。"""
        self.add_edit.show()
        if self.toolbar.layout() is not None:
            self.toolbar.layout().activate()
        sync_height(self.toolbar)
        self._focus_widget(self.add_edit, Qt.FocusReason.OtherFocusReason)

    def _on_add_submitted(self) -> None:
        text = self.add_edit.text().strip()
        if not text:
            self.add_edit.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.clear_add()
        self.add_requested.emit(text)
        self._focus_widget(self.add_button, Qt.FocusReason.OtherFocusReason)

    # ------------------------------------------------------------------ 删除
    def ask_delete(self, model_id: str) -> None:
        """点名删除目标，确认后由页面立即提交；焦点落在安全侧「取消」。"""
        name = str(model_id or "").strip()
        if not name or name == self._in_use:
            return
        self._pending = name
        self._delete_return_model = name
        self.confirm_text.setText(MODEL_DELETE_CONFIRM.format(model=name))
        self.confirm.show()
        if self.confirm.layout() is not None:
            self.confirm.layout().activate()
        sync_height(self)
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)
        self._ensure_visible(self.confirm)

    def cancel_delete(self) -> None:
        origin = self._delete_return_model
        self._delete_return_model = None
        if self._pending is None and not self.confirm.isVisible():
            return
        self.clear_delete()
        self.delete_cancelled.emit()
        self._restore_delete_focus(origin)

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
        index = next((i for i, row in enumerate(self.rows) if row.model_id == name), -1)
        self._delete_return_model = None
        self.clear_delete()
        if name:
            self._focus_after_rebuild = index
            self.delete_confirmed.emit(name)
            if self._focus_after_rebuild is not None:
                self._apply_pending_focus()

    # ------------------------------------------------------------------ 键盘与焦点
    def _row_for_widget(self, widget) -> ModelRow | None:
        node = widget
        while node is not None and not isinstance(node, ModelRow):
            node = node.parentWidget() if hasattr(node, "parentWidget") else None
        return node if isinstance(node, ModelRow) else None

    @staticmethod
    def _part_of(row: ModelRow | None, widget) -> str:
        if row is None or widget is None:
            return "row"
        if widget is row.edit_button:
            return "edit"
        if widget is row.default_button:
            return "default"
        if widget is row.delete_button:
            return "delete"
        return "row"

    @staticmethod
    def _part_widget(row: ModelRow, part: str):
        if part == "edit" and row.edit_button is not None:
            return row.edit_button
        if part == "default" and row.default_button is not None:
            return row.default_button
        if part == "delete" and row.delete_button is not None:
            return row.delete_button
        return row

    def _focus_widget(self, widget, reason: Qt.FocusReason | None = None) -> None:
        reason = reason or Qt.FocusReason.OtherFocusReason
        widget.setFocus(reason)
        self._ensure_visible(widget)
        QTimer.singleShot(0, self, self._sync_focus_state)

    def _ensure_visible(self, widget) -> None:
        node = widget.parentWidget() if hasattr(widget, "parentWidget") else None
        while node is not None:
            if isinstance(node, QScrollArea):
                node.ensureWidgetVisible(widget, 8, 24)
                return
            node = node.parentWidget()

    def focus_row(self, model_id: str, part: str = "row") -> bool:
        """把焦点放到指定模型行（或它的动作按钮）；供测试与键盘跳转共用。"""
        row = next((item for item in self.rows if item.model_id == model_id), None)
        if row is None:
            return False
        self._focus_widget(self._part_widget(row, part))
        return True

    def _restore_delete_focus(self, model_id: str | None) -> None:
        if not model_id:
            return
        row = next((item for item in self.rows if item.model_id == model_id), None)
        if row is not None:
            self._focus_widget(row.delete_button or row)

    def _apply_pending_focus(self) -> bool:
        index = self._focus_after_rebuild
        if index is None:
            return False
        self._focus_after_rebuild = None
        if self.rows:
            target = self.rows[min(max(index, 0), len(self.rows) - 1)]
        else:
            target = self.add_button
        self._focus_widget(target)
        return True

    def _sync_focus_state(self) -> None:
        focused = self._row_for_widget(self.focusWidget())
        self._focused_index = self.rows.index(focused) if focused in self.rows else -1
        for row in self.rows:
            wanted = row is focused
            if bool(row.property("rowFocus")) == wanted:
                continue
            row.setProperty("rowFocus", wanted)
            row.style().unpolish(row)
            row.style().polish(row)
            row.update()

    def _move_row_focus(self, row: ModelRow, key: int, *, from_button=None) -> bool:
        if not self.rows:
            return False
        index = self.rows.index(row) if row in self.rows else 0
        if key == Qt.Key.Key_Up:
            index = max(0, index - 1)
        elif key == Qt.Key.Key_Down:
            index = min(len(self.rows) - 1, index + 1)
        elif key == Qt.Key.Key_Home:
            index = 0
        elif key == Qt.Key.Key_End:
            index = len(self.rows) - 1
        target_row = self.rows[index]
        part = self._part_of(row, from_button) if from_button is not None else "row"
        target = self._part_widget(target_row, part)
        self._focus_widget(target)
        return True

    def _move_button_focus(self, row: ModelRow, watched, key: int) -> bool:
        buttons = [button for button in
                   (row.edit_button, row.default_button, row.delete_button)
                   if button is not None]
        if watched not in buttons:
            return False
        index = buttons.index(watched)
        if key == Qt.Key.Key_Right:
            if index + 1 < len(buttons):
                self._focus_widget(buttons[index + 1])
                return True
            return False
        if key == Qt.Key.Key_Left:
            if index > 0:
                self._focus_widget(buttons[index - 1])
                return True
            self._focus_widget(row)
            return True
        return False

    def _activate_row(self, row: ModelRow) -> bool:
        if row.default_button is not None and row.default_button.isEnabled():
            row.default_button.click()
        return True

    def _handle_row_key(self, row: ModelRow, key: int) -> bool:
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
            return self._move_row_focus(row, key)
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            return self._activate_row(row)
        if key == Qt.Key.Key_Delete:
            if row.delete_button is not None:
                self.ask_delete(row.model_id)
                return True
            return False
        if key == Qt.Key.Key_Right:
            target = row.edit_button or row.default_button or row.delete_button
            if target is not None:
                self._focus_widget(target)
                return True
        return False

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        """列表的键盘约定：方向键选行、回车设默认、Delete 删除、Esc 撤销并回焦点。"""
        etype = event.type()
        if etype in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            QTimer.singleShot(0, self, self._sync_focus_state)
            return False
        if etype != QEvent.Type.KeyPress:
            return False
        key = event.key()
        if watched is self.add_edit:
            if key == Qt.Key.Key_Escape:
                self.clear_add()
                self._focus_widget(self.add_button)
                return True
            return False
        in_confirm = watched is self.confirm or (
            isinstance(watched, QWidget) and self.confirm.isAncestorOf(watched))
        if self._pending is not None and in_confirm:
            if key == Qt.Key.Key_Escape:
                self.cancel_delete()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and isinstance(watched, QPushButton):
                if watched.isEnabled():
                    watched.click()
                return True
        row = self._row_for_widget(watched)
        if row is None:
            return False
        if isinstance(watched, QPushButton):
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
                return self._move_row_focus(row, key, from_button=watched)
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                return self._move_button_focus(row, watched, key)
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if watched.isEnabled():
                    watched.click()
                return True
            if key == Qt.Key.Key_Escape and self._pending is not None:
                self.cancel_delete()
                return True
            return False
        return self._handle_row_key(row, key)
