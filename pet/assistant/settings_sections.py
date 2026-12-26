from __future__ import annotations

import copy
import logging
import re
from typing import Any, Iterable, Mapping

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import model_caps
from ..token_scale import compact_tokens
from .mcp_settings import (
    DEFAULT_TIMEOUT_MS,
    TIMEOUT_RANGE_MS,
    seconds_text,
    timeout_ms_from_text,
    timeout_notice,
    timeout_problem,
)
from .settings_copy import (
    ADVANCED_MCP_TIMEOUT_DESC,
    ADVANCED_MCP_TIMEOUT_RESET,
    ADVANCED_MCP_TIMEOUT_TITLE,
    EXEC_SEARCH_SOURCE_CONFIGURED,
    EXEC_SEARCH_SOURCE_DESC,
    EXEC_SEARCH_SOURCE_ITEMS,
    EXEC_SEARCH_SOURCE_TITLE,
    EXEC_WEB_DESC,
    EXEC_WEB_TITLE,
    MODEL_FACTS_INVALID,
    MODEL_WINDOW_AUTO,
    MODEL_WINDOW_CUSTOM,
    MODEL_WINDOW_HINT,
    MODEL_WINDOW_TITLE,
)
from .settings_rows import SettingsRow
from .settings_visual import (
    SHORT_WIDTH, SettingsCombo, SettingsLineEdit, SettingsSpinBox,
    SettingsToggle, column, field, settings_chevron, short_control,
)

log = logging.getLogger(__name__)

def mcp_settings_of(mcp):
    """取 MCP 那份存储：既是 `McpPage`（`.settings`）也是它的 Qt 外壳 `McpWidget`（`.page`）。

    高级页只需要存储与它的 `upsert`，不需要整张 MCP 表格，所以它传 `McpPage`；「能力与
    工具」页传的是 `McpWidget`。两种都认，判据仍只有 `McpSettings` 一处。
    """
    page = getattr(mcp, "page", mcp)
    return page.settings


def disclosure(title, content, parent=None):
    button = QPushButton(title, parent)
    button.setProperty("settingsDisclosure", True)
    button.setCheckable(True)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    row = QHBoxLayout(button)
    row.setContentsMargins(0, 0, 8, 0)
    row.addStretch(1)
    arrow = settings_chevron(button)
    row.addWidget(arrow)
    button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sync(opened):
        content.setVisible(opened)
        arrow.set_angle(270 if opened else 90)
        button.setAccessibleDescription("已展开" if opened else "已收起")
        # 收起之后要顺手结算高度：这一块住在行/组的列里，那些容器都是 `Fixed` 纵向策略、
        # 父布局缓存了展开态的高，光靠 `setVisible` 收不回去（实测「记一条 › 类型与范围」
        # 172 → 104 要 3 轮 `processEvents` 才收）。见 `settings_rows.sync_height`。
        from .settings_rows import sync_height

        sync_height(content)

    sync(False)
    button.toggled.connect(sync)
    return button


#: 一条数值事实被用户**清空**了的那一笔草稿。``None`` 不能当这个哨兵：``None`` 与"没
#: 改过"在读侧是同一个意思，而这里要说的是"把文档里那个数删掉"。
_CLEARED = object()
#: `clear_commits` 对账用的两个内部哨兵：改前那格没有事实 / 这笔草稿还没进过保存快照。
_ABSENT = object()
_MISSING = object()


#: 上下文窗口的手动覆盖**预设**（用户最新要求）：只是便捷选择，不替代自动链。
WINDOW_PRESETS = ((256_000, "256k"), (500_000, "500k"),
                  (700_000, "700k"), (1_000_000, "1M"))
#: 窗口必须**大于**最大输出（Rust 保存校验 `ceiling >= window` 直接拒绝）。
WINDOW_MAX_OUTPUT_ERROR = (
    "「上下文窗口」必须大于该模型的最大输出 {output}（当前 {value}）；请换一个更大的值。")
#: 被最大输出挡住的预设说明（可读、用紧凑 token 写法）。
WINDOW_PRESET_NOTE = (
    "当前模型最大输出为 {output}：上下文窗口必须大于它，{labels} 预设不可用。")
#: `thinking=False` 时思考档位相关控件的说明。
EFFORT_DISABLED_NOTE = "已声明不支持思考：思考档位不可用。"
#: 本版 Rust 明确不发送思考档位的协议（线协议与配置短名，与 `model_switcher` 同一组）。
EFFORT_PROTOCOL_UNSUPPORTED = (
    "anthropic", "anthropic_messages", "gemini", "gemini_generate_content")
#: 不发送档位的协议在编辑器里的简短说明；未知非空协议保守不可选、不冒充已知。
EFFORT_PROTOCOL_UNSUPPORTED_NOTE = "当前协议暂不发送思考档位"
EFFORT_PROTOCOL_UNKNOWN_NOTE = "当前协议未确认支持思考档位，暂不可选"


class ModelFactsEditor(QWidget):
    """按模型编辑能力事实：三态能力、上下文窗口覆盖、最大输出回显、思考档位声明与当前档位。

    * **最大输出**：只读回显当前生效值与来源（接口 / 目录 / 未声明）；上限由引擎按窗口
      与剩余上下文自动分配，这里不摆人工输入框。

    * **三态能力**（`imageInput` / `toolCalling` / `thinking`）：未声明 / 支持 / 不支持。
      未声明（自动）表示**跟随自动来源**（接口回报 / 内置目录）：选中它移除用户覆盖，
      **不落** `state=unknown, source=user` 挡住后续自动补全；只有支持/不支持才写
      `source=user` 用户锁定。回显回退 `_known` 生效事实，与列表同源。旧显式
      `unknown/user` 如实显示为未声明。视频键不在这里编辑，仍是只读回显。
    * **上下文窗口**：始终可手动覆盖（预设 256k/500k/700k/1M、自定义正整数、清除覆盖）。
      数值合法性只走 `model_caps.declared_limit`，并且必须大于当前最大输出（与 Rust 保存
      校验一致）；不合法预设禁用并解释、自定义非法输入当场说中文且不写坏草稿。清除用户
      覆盖时若有自动基线（`_known` 或改前记住的 provider/catalog 值）就恢复基线，没有
      基线才删除事实。
    * **思考档位**：声明行覆盖 `EFFORT_LEVELS` 除 none 外的全部档位（两行排布）；当前
      档位选择行只在有声明（facts/目录 `reasoningEfforts`）时出现，选项为自动 / none /
      已声明的档位。所选值写既有 `chat_reasoning_effort`（``自动`` 写 ``""``，空串不发送
      `--reasoning-effort`），声明写 `facts.reasoningEfforts`（``source=user``）；
      `thinking=False` 时两处控件禁用并说明、保存与请求语义一致。宿主用
      :meth:`set_protocol` 传入正在编辑连接的真实线协议：Rust 不发送 effort 的协议
      （Anthropic / Gemini）与未知非空协议隐藏这两处控件并说明，`set_effort_declaration`
      / `choose_effort` 同样拒绝写盘；空串保持旧调用兼容，OpenAI chat/responses 及短名不变。
    * 草稿 ``edits`` 坐标为 ``(连接, 模型)``；事实修改经 `apply(models)` 构造保存快照，
      宿主在保存成功后调用 :meth:`clear_commits` 结清已提交草稿，避免旧草稿重放。离散
      选择发出 `edited` + `commit_requested`，窗口文本输入只在 `edited` 之后由宿主的
      `editingFinished` 提交，避免一次按键一次 PATCH。

    ``self_disclosure=True`` 时自带「更多」折叠壳；``False`` 时内容直接在 ``self.content``。
    ``config`` 提供 `.get/.set/.save`（及可选 `capture_write_intent/restore_without_intent`），
    用于即时写 `chat_reasoning_effort`；不给时保留在内存里并发 `effort_changed(level)`。
    """

    edited = Signal()
    commit_requested = Signal()
    effort_changed = Signal(str)

    _EFFORT_DECL_LEVELS = tuple(
        level for level in model_caps.EFFORT_LEVELS if level != "none")

    def __init__(self, parent=None, *, self_disclosure: bool = True, config=None):
        super().__init__(parent)
        self.edits: dict[tuple[str, str], dict[str, Any]] = {}
        self._applied_clears: dict[tuple[str, str, str], Any] = {}
        self._facts: dict[str, Any] = {}
        self._known: dict[str, Any] = {}
        self._window_baselines: dict[tuple[str, str], dict[str, Any]] = {}
        self._model = ""
        self._connection = ""
        self._protocol = ""
        self._config = config
        self._local_effort = ""
        layout = column(self, spacing=8)
        self.more = None
        if self_disclosure:
            self.content = QWidget(self)
            more = disclosure("更多", self.content, self)
            more.setProperty("compactDisclosure", True)
            more.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            more.setObjectName("ai-settings-model-more")
            layout.addWidget(more)
            self.more = more
            form = column(self.content, spacing=8)
        else:
            self.content = self
            form = layout
        self.hint = QLabel(MODEL_WINDOW_HINT, self)
        self.hint.setObjectName("assistant-settings-help")
        self.hint.setWordWrap(True)
        form.addWidget(self.hint)
        self.auto_label = QLabel("", self)
        self.auto_label.setObjectName("ai-settings-window-auto")
        self.auto_label.setWordWrap(True)
        form.addWidget(self.auto_label)
        self.window_note = QLabel("", self)
        self.window_note.setObjectName("ai-settings-window-preset-note")
        self.window_note.setWordWrap(True)
        self.window_note.hide()

        self._numbers = {}
        self._labels = {}
        self._fields = {}
        self._tristate_rows = {}
        self.tristate_combos = {}
        self.window_combo = SettingsCombo(self)
        self.window_combo.setObjectName("ai-settings-window-preset")
        self.window_combo.setAccessibleName(MODEL_WINDOW_TITLE)
        for value, label in WINDOW_PRESETS:
            self.window_combo.addItem(label, value)
        self.window_combo.addItem(MODEL_WINDOW_CUSTOM, "custom")
        self.window_combo.currentIndexChanged.connect(self._on_window_preset)
        self.window_clear_button = QPushButton("清除覆盖", self)
        self.window_clear_button.setObjectName("ai-settings-window-clear")
        self.window_clear_button.setAccessibleName("清除窗口用户覆盖")
        self.window_clear_button.setToolTip("清除手动窗口覆盖，恢复按接口或内置目录")
        self.window_clear_button.setAutoDefault(False)
        self.window_clear_button.clicked.connect(self._on_window_clear_clicked)

        for spec in model_caps.FIELDS:
            if spec.kind == "tristate" and spec.key in model_caps.CONTRACT_KEYS:
                combo = SettingsCombo(self)
                combo.setObjectName(f"ai-settings-fact-{spec.key}")
                combo.setAccessibleName(spec.label)
                for state_value, label in model_caps.TRISTATE_CHOICES:
                    combo.addItem(label, state_value)
                combo.activated.connect(
                    lambda index, key=spec.key: self._on_tristate_activated(key, index))
                self.tristate_combos[spec.key] = combo
                self._tristate_rows[spec.key] = field(form, spec.label, combo)
                self._fields[spec.key] = self._tristate_rows[spec.key]
                continue
            if spec.kind != "number" or not spec.key:
                continue
            edit = SettingsLineEdit(self)
            short_control(edit)
            edit.setObjectName(f"ai-settings-fact-{spec.key}")
            edit.setPlaceholderText("例如 131072")
            edit.setAccessibleName(spec.label)
            edit.textChanged.connect(lambda _text, field_key=spec.key: self._on_number(field_key))
            control = QWidget(self)
            window_layout = QVBoxLayout(control)
            window_layout.setContentsMargins(0, 0, 0, 0)
            window_layout.setSpacing(6)
            preset_line = QHBoxLayout()
            preset_line.setContentsMargins(0, 0, 0, 0)
            preset_line.addWidget(self.window_combo, 1)
            preset_line.addWidget(self.window_clear_button, 0)
            window_layout.addLayout(preset_line)
            window_layout.addWidget(edit)
            edit.hide()
            self.window_combo_row = control
            self._fields[spec.key] = field(form, MODEL_WINDOW_TITLE, control)
            self._numbers[spec.key] = edit
            self._labels[spec.key] = spec.label
            form.addWidget(self.window_note)

        self.window_row = self._fields.get(model_caps.CONTEXT_WINDOW_KEY)
        self.window_edit = self._numbers.get(model_caps.CONTEXT_WINDOW_KEY)
        max_control = QWidget(self)
        max_line = QHBoxLayout(max_control)
        max_line.setContentsMargins(0, 0, 0, 0)
        max_line.setSpacing(8)
        self.max_output_value_label = QLabel("", max_control)
        self.max_output_value_label.setObjectName("ai-settings-max-output-value")
        self.max_output_value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.max_output_value_label.setWordWrap(True)
        max_line.addWidget(self.max_output_value_label, 1)
        self.max_output_row = field(form, "最大输出", max_control)
        self._fields[model_caps.MAX_OUTPUT_TOKENS_KEY] = self.max_output_row
        self.max_output_hint = QLabel("", self.max_output_row)
        self.max_output_hint.setObjectName("ai-settings-max-output-note")
        self.max_output_hint.setWordWrap(True)
        self.max_output_row.layout().addWidget(self.max_output_hint)

        decl_widget = QWidget(self)
        decl_layout = QGridLayout(decl_widget)
        decl_layout.setContentsMargins(0, 0, 0, 0)
        decl_layout.setHorizontalSpacing(12)
        decl_layout.setVerticalSpacing(6)
        self.effort_decl_checks = {}
        for position, level in enumerate(self._EFFORT_DECL_LEVELS):
            # 六个档位分两行（每行三个）；checkable 按钮提供完整文字与明确点击区域。
            box = QPushButton(model_caps.effort_label(level), decl_widget)
            box.setCheckable(True)
            box.setAutoDefault(False)
            box.setCursor(Qt.CursorShape.PointingHandCursor)
            box.setProperty("effortDecl", True)
            box.setMinimumHeight(28)
            box.setMinimumWidth(0)
            box.setObjectName(f"ai-settings-effort-decl-{level}")
            box.setAccessibleName(f"声明支持思考档位 {level}")
            box.setToolTip(f"声明模型支持 {level} 思考档位；全部取消即清除用户声明")
            box.clicked.connect(
                lambda _checked=False, item=level: self._on_effort_decl_clicked(item))
            self.effort_decl_checks[level] = box
            row, column_index = divmod(position, 3)
            decl_layout.addWidget(box, row, column_index)
        for column_index in range(3):
            decl_layout.setColumnStretch(column_index, 1)
        self.effort_decl_row = field(form, "声明思考档位", decl_widget)
        self.effort_note = QLabel("", self)
        self.effort_note.setObjectName("ai-settings-effort-note")
        self.effort_note.setWordWrap(True)
        self.effort_note.hide()
        form.addWidget(self.effort_note)

        self.effort_combo = SettingsCombo(self)
        self.effort_combo.setObjectName("ai-settings-reasoning-effort")
        self.effort_combo.setAccessibleName("当前思考档位")
        self.effort_combo.activated.connect(self._on_effort_activated)
        self.effort_row = field(form, "当前思考档位", self.effort_combo)

        self.error_label = QLabel("", self)
        self.error_label.setObjectName("ai-settings-facts-error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        form.addWidget(self.error_label)

    def set_config(self, config) -> None:
        """补上或替换扁平配置对象（`chat_reasoning_effort` 的读写落点）。"""
        self._config = config
        self._sync_effort_controls()

    def set_protocol(self, protocol) -> None:
        """宿主传入正在编辑连接的真实线协议；空串保持旧调用兼容（放行）。"""
        self._protocol = str(protocol or "").strip().lower()
        self._sync_effort_controls()

    def effort_protocol_state(self) -> str:
        """→ ``supported`` / ``unsupported`` / ``unknown``（Rust 是否真发送 effort）。

        空串 = 调用方没给协议（旧调用兼容）按 ``supported``；其余复用
        `harness_session.reasoning_effort_protocol_supported`：OpenAI 两种线协议与短名
        支持，Anthropic/Gemini 明确不发送，其余非空协议保守按未知（不可选）。
        """
        from .harness_session import reasoning_effort_protocol_supported

        text = self._protocol
        if not text:
            return "supported"
        if reasoning_effort_protocol_supported(text):
            return "supported"
        if text in EFFORT_PROTOCOL_UNSUPPORTED:
            return "unsupported"
        return "unknown"

    def reset(self, rows, model, *, connection="", edits=None, known=None):
        """换一条连接的行；``edits`` 给了就沿用未保存草稿，``known`` 是目录已知事实。"""
        self._facts = {row.get("id"): row.get("facts") or {} for row in rows or ()
                       if isinstance(row, Mapping)}
        self._known = dict(known or {})
        self._connection = str(connection or "")
        if edits is None:
            self.edits.clear()
            self._applied_clears.clear()
        else:
            self.edits = dict(edits)
        self.select(model)

    @property
    def _key(self):
        return (self._connection, self._model)

    def _effective_facts(self) -> dict[str, Any]:
        """已合并未保存草稿与 `_known` 自动事实的生效事实表（UI 回显的唯一读口）。"""
        if not self._model:
            return {}
        facts = self._facts.get(self._model)
        facts = dict(facts) if isinstance(facts, Mapping) else {}
        draft = self.edits.get(self._key, {})
        if isinstance(draft, Mapping):
            for name, entry in draft.items():
                if entry is _CLEARED:
                    facts.pop(name, None)
                elif isinstance(entry, Mapping):
                    facts[name] = copy.deepcopy(dict(entry))
        known = self._known.get(self._model)
        merged, _ = model_caps.merge_facts(
            facts, catalog=known if isinstance(known, Mapping) else None)
        return merged

    def _effective_state(self, key: str) -> bool | None:
        if not self._model:
            return None
        return model_caps.state_of(self._effective_facts(), key)

    def _auto_tristate_entry(self, key: str):
        """这一格在自动来源（接口 / 目录）里的既有事实（没有就 ``None``）。"""
        for block in (self._facts.get(self._model), self._known.get(self._model)):
            if not isinstance(block, Mapping) or key not in block:
                continue
            source = model_caps.source_of(block, key)
            state = model_caps.state_of(block, key)
            if state is None or source not in (model_caps.SOURCE_PROVIDER,
                                               model_caps.SOURCE_CATALOG):
                continue
            entry = block.get(key)
            if isinstance(entry, Mapping):
                return copy.deepcopy(dict(entry))
            return {"state": model_caps.state_name(state), "source": source}
        return None

    def offers_window_override(self) -> bool:
        """窗口手动覆盖始终提供（只要选中了一条模型）。"""
        return bool(self._model)

    def window_fact(self) -> tuple[int | None, str]:
        """→ (文档/目录里当前生效的窗口, 来源)；草稿另看 `self.edits`。"""
        key = model_caps.CONTEXT_WINDOW_KEY
        facts = self._facts.get(self._model)
        value = model_caps.limit_value(facts, key)
        if value is not None:
            return value, model_caps.source_of(facts, key)
        known = self._known.get(self._model)
        value = model_caps.limit_value(known, key)
        if value is not None:
            return value, model_caps.source_of(known, key)
        return None, ""

    def auto_window(self) -> int | None:
        return self.window_fact()[0]

    def tristate_value(self, key: str) -> bool | None:
        """三态回显：草稿 > 文档事实 > `_known` 自动事实（与列表同源，不只读原始 facts）。"""
        if not self._model:
            return None
        return self._effective_state(key)

    def set_tristate(self, key: str, value: bool | None) -> bool:
        """选一档三态；``None`` = 未声明/跟随自动来源（移除用户覆盖，不写 unknown/user）。"""
        if not self._model or key not in self.tristate_combos:
            return False
        if value is not None and not isinstance(value, bool):
            return False
        draft = self.edits.setdefault(self._key, {})
        if value is None:
            previous = draft.pop(key, None)
            facts = self._facts.get(self._model)
            has_fact = isinstance(facts, Mapping) and key in facts
            source = (model_caps.source_of(facts, key) if has_fact
                      else model_caps.SOURCE_ABSENT)
            state = model_caps.state_of(facts, key) if has_fact else None
            auto_declared = (
                source in (model_caps.SOURCE_PROVIDER, model_caps.SOURCE_CATALOG)
                and state is not None)
            # 缺失 / 旧的 absent 未声明不是用户覆盖、也不挡自动来源：原样跟随自动；
            # 用户锁定、provider 的旧 unknown 或损坏的旧值才移除，让 provider/目录可补回。
            needs_remove = (
                isinstance(previous, Mapping)
                or previous is _CLEARED
                or (has_fact and source == model_caps.SOURCE_USER)
                or (has_fact and not auto_declared and source != model_caps.SOURCE_ABSENT))
            if needs_remove:
                baseline = self._auto_tristate_entry(key)
                draft[key] = baseline if baseline is not None else _CLEARED
            if not draft:
                self.edits.pop(self._key, None)
        else:
            draft[key] = model_caps.user_state_entry(value)
        combo = self.tristate_combos[key]
        blocked = combo.blockSignals(True)
        try:
            combo.setCurrentIndex(combo.findData(self.tristate_value(key)))
        finally:
            combo.blockSignals(blocked)
        self._sync_effort_controls()
        self._show_error("")
        self.edited.emit()
        return True

    def _on_tristate_activated(self, key: str, index: int) -> None:
        combo = self.tristate_combos.get(key)
        if combo is None or not (0 <= index < combo.count()):
            return
        value = combo.itemData(index)
        if self.set_tristate(key, value if (value is None or isinstance(value, bool)) else None):
            self.commit_requested.emit()

    def select(self, model, *, connection=None):
        if connection is not None:
            self._connection = str(connection or "")
        self._model = str(model or "").strip()
        enabled = bool(self._model)
        window_row = getattr(self, "window_row", None)
        if window_row is not None:
            window_row.setVisible(enabled)
        self.hint.setVisible(enabled and not self.property("compactHints"))
        for row in self._tristate_rows.values():
            row.setVisible(enabled)
        for key, combo in self.tristate_combos.items():
            blocked = combo.blockSignals(True)
            try:
                combo.setCurrentIndex(combo.findData(self.tristate_value(key)))
            finally:
                combo.blockSignals(blocked)
            combo.setEnabled(enabled)

        self.max_output_row.setVisible(enabled)
        self._sync_window_auto_label()
        self._sync_window_widgets()
        self._sync_max_output_display()
        self._sync_effort_controls()
        self._show_error("")

    def _sync_window_auto_label(self) -> None:
        value, source = self._window_display_fact()
        if value is not None and source != model_caps.SOURCE_USER:
            label = model_caps.SOURCE_LABELS.get(source, source or "") or "自动识别"
            self.auto_label.setText(
                MODEL_WINDOW_AUTO.format(n=compact_tokens(value), source=label))
            self.auto_label.show()
        else:
            self.auto_label.hide()
            self.auto_label.setText("")

    # ---- 上下文窗口 --------------------------------------------------------
    def _window_display_fact(self) -> tuple[int | None, str]:
        key = model_caps.CONTEXT_WINDOW_KEY
        if not self._model:
            return None, ""
        draft = self.edits.get(self._key, {}).get(key)
        if isinstance(draft, Mapping):
            value = model_caps.limit_value({key: draft}, key)
            if value is not None:
                return value, model_caps.source_of({key: draft}, key)
        if draft is _CLEARED:
            known = self._known.get(self._model)
            value = model_caps.limit_value(known, key)
            if value is not None:
                return value, model_caps.source_of(known, key)
            return None, ""
        return self.window_fact()

    def _window_display_value(self) -> int | None:
        return self._window_display_fact()[0]

    def _max_output_tokens(self) -> int | None:
        if not self._model:
            return None
        key = model_caps.MAX_OUTPUT_TOKENS_KEY
        for block in (self._facts.get(self._model), self._known.get(self._model)):
            value = model_caps.limit_value(block, key)
            if value is not None:
                return value
        return None

    def _max_output_fact(self) -> tuple[int | None, str]:
        if not self._model:
            return None, ""
        key = model_caps.MAX_OUTPUT_TOKENS_KEY
        for block in (self._facts.get(self._model), self._known.get(self._model)):
            if not isinstance(block, Mapping):
                continue
            value = model_caps.limit_value(block, key)
            if value is not None:
                return value, model_caps.source_of(block, key)
        return None, ""

    def _sync_max_output_display(self) -> None:
        if not hasattr(self, "max_output_value_label"):
            return
        value, source = self._max_output_fact()
        self.max_output_row.setVisible(bool(self._model))
        if not self._model:
            self.max_output_value_label.setText("")
            self.max_output_hint.setText("")
            self.max_output_hint.hide()
            return
        if value is not None:
            source_text = model_caps.SOURCE_LABELS.get(source, source or "") or "自动识别"
            self.max_output_value_label.setText(f"{value}（{source_text}）")
            self.max_output_hint.setText("上限由窗口与剩余上下文自动决定；来源：" + source_text)
        else:
            self.max_output_value_label.setText("未声明")
            self.max_output_hint.setText("接口与目录都未报最大输出；引擎按上下文窗口自动分配。")
        self.max_output_hint.setVisible(True)

    def _window_above_output(self, limit: int) -> bool:
        output = self._max_output_tokens()
        if output is None or limit > output:
            return True
        self._show_error(WINDOW_MAX_OUTPUT_ERROR.format(
            output=compact_tokens(output), value=compact_tokens(limit)))
        return False

    def _window_baseline(self):
        """清除用户覆盖时可恢复的自动基线：改前记住的 provider/catalog 值或 `_known`。"""
        if not self._model:
            return None
        key = model_caps.CONTEXT_WINDOW_KEY
        saved = self._window_baselines.get(self._key)
        if isinstance(saved, Mapping) and model_caps.limit_value({key: saved}, key) is not None:
            return copy.deepcopy(dict(saved))
        known = self._known.get(self._model)
        if isinstance(known, Mapping):
            value = model_caps.limit_value(known, key)
            source = model_caps.source_of(known, key)
            if value is not None and source in (model_caps.SOURCE_PROVIDER,
                                                model_caps.SOURCE_CATALOG):
                entry = known.get(key)
                if isinstance(entry, Mapping):
                    return copy.deepcopy(dict(entry))
                return {"value": value, "source": source}
        return None

    def _remember_window_baseline(self) -> None:
        """用户覆盖前把当前的自动窗口（provider/catalog）记下来，清除时可恢复。"""
        if not self._model:
            return
        key = model_caps.CONTEXT_WINDOW_KEY
        value, source = self._window_display_fact()
        if value is None or source not in (model_caps.SOURCE_PROVIDER,
                                           model_caps.SOURCE_CATALOG):
            return
        draft = self.edits.get(self._key, {}).get(key)
        facts = self._facts.get(self._model)
        known = self._known.get(self._model)
        entry = draft if isinstance(draft, Mapping) else None
        if entry is None and isinstance(facts, Mapping) and model_caps.limit_value(facts, key) is not None:
            entry = facts.get(key)
        if entry is None and isinstance(known, Mapping):
            entry = known.get(key)
        if isinstance(entry, Mapping):
            self._window_baselines[self._key] = copy.deepcopy(dict(entry))
        else:
            self._window_baselines[self._key] = {"value": value, "source": source}

    def _clear_window_draft(self) -> None:
        key = model_caps.CONTEXT_WINDOW_KEY
        baseline = self._window_baseline()
        draft = self.edits.setdefault(self._key, {})
        draft[key] = baseline if baseline is not None else _CLEARED

    def _sync_window_presets(self) -> None:
        output = self._max_output_tokens()
        combo = self.window_combo
        model = combo.model()
        disabled_labels = []
        for index in range(combo.count()):
            data = combo.itemData(index)
            if not isinstance(data, int) or isinstance(data, bool):
                continue
            invalid = output is not None and data <= output
            label = combo.itemText(index)
            item = model.item(index) if model is not None and hasattr(model, "item") else None
            if item is not None:
                item.setEnabled(not invalid)
            tooltip = ""
            if invalid:
                disabled_labels.append(label)
                tooltip = (f"{compact_tokens(data)} 不大于当前模型最大输出 "
                           f"{compact_tokens(output)}：上下文窗口必须大于最大输出。")
            combo.setItemData(index, tooltip, Qt.ItemDataRole.ToolTipRole)
        if disabled_labels and output is not None:
            self.window_note.setText(WINDOW_PRESET_NOTE.format(
                output=compact_tokens(output), labels="、".join(disabled_labels)))
            self.window_note.show()
        else:
            self.window_note.setText("")
            self.window_note.hide()

    def _sync_window_widgets(self) -> None:
        value = self._window_display_value()
        edit = self.window_edit
        if edit is None:
            return
        self._sync_window_presets()
        blocked = edit.blockSignals(True)
        try:
            edit.setText(str(value) if value is not None else "")
        finally:
            edit.blockSignals(blocked)
        enabled = bool(self._model)
        index = self.window_combo.findData(value) if value else -1
        target = index if index >= 0 else self.window_combo.count() - 1
        combo_blocked = self.window_combo.blockSignals(True)
        try:
            self.window_combo.setCurrentIndex(target)
        finally:
            self.window_combo.blockSignals(combo_blocked)
        edit.setVisible(target == self.window_combo.count() - 1)
        edit.setEnabled(enabled)
        self.window_combo.setEnabled(enabled)
        self.window_clear_button.setEnabled(enabled)
        self._sync_window_auto_label()

    def choose_window_preset(self, value: int) -> bool:
        key = model_caps.CONTEXT_WINDOW_KEY
        if not self._model:
            return False
        limit = model_caps.declared_limit(value)
        if limit is None:
            return False
        if not self._window_above_output(limit):
            return False
        self._remember_window_baseline()
        self.edits.setdefault(self._key, {})[key] = {
            "value": limit, "source": model_caps.SOURCE_USER,
        }
        self._show_error("")
        self._sync_window_widgets()
        self.edited.emit()
        return True

    def _on_window_preset(self, _index: int = 0) -> None:
        chosen = self.window_combo.currentData()
        if chosen == "custom":
            self.window_edit.show()
            if self._model:
                self.window_edit.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        if isinstance(chosen, int):
            if self.choose_window_preset(chosen):
                self.commit_requested.emit()

    def window_is_custom(self) -> bool:
        return bool(self.window_edit.text().strip()) and             self.window_combo.currentData() == "custom"

    def _sync_window_combo(self) -> None:
        self._sync_window_widgets()

    def clear_window_override(self) -> bool:
        """清除用户窗口覆盖：有自动基线就恢复它，没有基线才把事实删掉。"""
        if not self._model:
            return False
        self._clear_window_draft()
        self._sync_window_widgets()
        self._show_error("")
        self.edited.emit()
        return True

    def _on_window_clear_clicked(self, _checked=False) -> None:
        if self.clear_window_override():
            self.commit_requested.emit()

    def _on_number(self, key):
        if not self._model:
            return
        raw = self._numbers[key].text().strip()
        if not raw:
            if key == model_caps.CONTEXT_WINDOW_KEY:
                self._clear_window_draft()
                if self._window_baseline() is not None:
                    self._sync_window_widgets()
            else:
                self.edits.setdefault(self._key, {})[key] = _CLEARED
            self._show_error("")
            self.edited.emit()
            return
        limit = model_caps.declared_limit(raw)
        if limit is None:
            self.edits.setdefault(self._key, {}).pop(key, None)
            self._show_error(MODEL_FACTS_INVALID.format(label=self._labels[key]))
            return
        if key == model_caps.CONTEXT_WINDOW_KEY:
            if not self._window_above_output(limit):
                self.edits.setdefault(self._key, {}).pop(key, None)
                return
            self._remember_window_baseline()
        self.edits.setdefault(self._key, {})[key] = {
            "value": limit, "source": model_caps.SOURCE_USER,
        }
        self._show_error("")
        self.edited.emit()

    # ---- 思考档位 ----------------------------------------------------------
    def current_effort(self) -> str:
        from .harness_session import REASONING_EFFORT_CONFIG_KEY

        if self._config is not None and hasattr(self._config, "get"):
            try:
                return str(self._config.get(REASONING_EFFORT_CONFIG_KEY, "") or "").strip().lower()
            except Exception:  # noqa: BLE001 - 读不到按自动处理
                return ""
        return self._local_effort

    def _effective_declared_efforts(self) -> tuple[str, ...]:
        if not self._model:
            return ()
        facts = self._effective_facts()
        return tuple(model_caps.effective_efforts(facts, self._model) or ())

    def _sync_effort_controls(self) -> None:
        enabled = bool(self._model)
        declared = self._effective_declared_efforts() if enabled else ()
        protocol_state = self.effort_protocol_state()
        protocol_supported = protocol_state == "supported"
        thinking_disabled = enabled and self._effective_state(model_caps.THINKING_KEY) is False
        for level, box in self.effort_decl_checks.items():
            box.blockSignals(True)
            try:
                box.setChecked(level in declared)
            finally:
                box.blockSignals(False)
            box.setEnabled(enabled and protocol_supported and not thinking_disabled)
        self.effort_decl_row.setVisible(enabled and protocol_supported)

        efforts = declared
        combo = self.effort_combo
        default_level = (model_caps.default_effort_of(self._effective_facts())
                         if enabled and efforts else None)
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            if efforts:
                combo.addItem("自动", "")
                if default_level:
                    combo.addItem(
                        f"模型默认（{model_caps.effort_label(default_level)}）",
                        model_caps.EFFORT_MODEL_DEFAULT)
                levels = ["none"] + [lv for lv in efforts if lv != "none"]
                for level in levels:
                    combo.addItem(model_caps.effort_label(level), level)
            current = self.current_effort()
            index = combo.findData(current) if current else 0
            combo.setCurrentIndex(index if index >= 0 and efforts else 0)
        finally:
            combo.blockSignals(blocked)
        combo.setEnabled(
            enabled and bool(efforts) and protocol_supported and not thinking_disabled)
        self.effort_row.setVisible(enabled and bool(efforts) and protocol_supported)
        if enabled and not protocol_supported:
            note = (EFFORT_PROTOCOL_UNSUPPORTED_NOTE
                    if protocol_state == "unsupported" else EFFORT_PROTOCOL_UNKNOWN_NOTE)
        elif thinking_disabled:
            note = EFFORT_DISABLED_NOTE
        else:
            note = ""
        self.effort_note.setText(note)
        self.effort_note.setVisible(bool(note))

    def set_effort_declaration(self, levels: Iterable[str] | None) -> bool:
        """声明模型支持的思考档位（``source=user``）；空列表/``None`` = 清除声明。"""
        if not self._model or self.effort_protocol_state() != "supported":
            return False
        if self._effective_state(model_caps.THINKING_KEY) is False:
            return False
        entry = model_caps.user_efforts_entry(levels)
        self.edits.setdefault(self._key, {})[model_caps.EFFORTS_KEY] = (
            entry if entry is not None else _CLEARED)
        if entry is None:
            self.choose_effort("")
        self._sync_effort_controls()
        self._show_error("")
        self.edited.emit()
        return True

    def _on_effort_decl_clicked(self, _level: str) -> None:
        levels = [level for level in self._EFFORT_DECL_LEVELS
                  if self.effort_decl_checks[level].isChecked()]
        if self.set_effort_declaration(levels):
            self.commit_requested.emit()

    def choose_effort(self, level) -> bool:
        """把当前思考档位写进 `chat_reasoning_effort`（``None`` / ``"auto"`` / ``""`` → 自动空串；
        ``default`` 只在模型声明了端点默认档时可用）。"""
        from .harness_session import REASONING_EFFORT_CONFIG_KEY

        if self.effort_protocol_state() != "supported":
            return False
        if self._model and self._effective_state(model_caps.THINKING_KEY) is False:
            return False
        if level is None:
            value = ""
        elif isinstance(level, str):
            text = level.strip().lower()
            value = "" if text in ("", "auto") else text
        else:
            return False
        if value and value not in model_caps.EFFORT_LEVELS:
            if (value != model_caps.EFFORT_MODEL_DEFAULT
                    or model_caps.default_effort_of(self._effective_facts()) is None):
                return False
        if self._config is not None:
            error = save_local_values(self._config, {REASONING_EFFORT_CONFIG_KEY: value})
            if error:
                self._show_error(error)
                return False
        self._local_effort = value
        combo = self.effort_combo
        index = combo.findData(value)
        if index >= 0:
            blocked = combo.blockSignals(True)
            try:
                combo.setCurrentIndex(index)
            finally:
                combo.blockSignals(blocked)
        self._show_error("")
        self.effort_changed.emit(value)
        return True

    def _on_effort_activated(self, index: int) -> None:
        if 0 <= index < self.effort_combo.count():
            self.choose_effort(self.effort_combo.itemData(index))

    def _show_error(self, text):
        self.error_label.setText(text)
        self.error_label.setVisible(bool(text))

    def apply(self, models, *, connection=None):
        """把草稿合进**这条连接**的模型行，构造**保存快照**；未动过的行逐字返回。

        本方法只读草稿、不改草稿：保存是异步的，不能假设调用后已经写盘成功。
        宿主在保存成功回执之后调用 :meth:`clear_commits` 结清已提交的草稿。
        """
        scope = self._connection if connection is None else str(connection or "")
        result = []
        for row in models:
            if not isinstance(row, Mapping):
                result.append(row)
                continue
            model_id = str(row.get("id") or "").strip()
            edits = self.edits.get((scope, model_id))
            if not edits:
                result.append(row)
                continue
            facts = dict(row.get("facts") or {})
            for key, entry in edits.items():
                if entry is _CLEARED:
                    self._applied_clears[(scope, model_id, key)] = (
                        copy.deepcopy(facts[key]) if key in facts else _ABSENT)
                    facts.pop(key, None)
                else:
                    self._applied_clears.pop((scope, model_id, key), None)
                    facts[key] = copy.deepcopy(entry)
            result.append(dict(row, facts=facts))
        return result

    def clear_commits(self, models=None, *, connection=None) -> tuple[tuple[str, str], ...]:
        """宿主在**保存成功之后**调用：把已经写进已提交文档的草稿结清。

        ``models`` 可以是保存提交后的模型行列表，或整份连接文档（文档按里面每条连接
        分别对账；传 ``connection`` 可只结算那一条）。给了它时只清已经反映在提交事实里
        的那几笔（保存期间新产生的草稿留着，没进过保存快照的 ``_CLEARED`` 不误清）。
        ``connection`` 省略时：文档按文档内各连接处理，模型行列表用编辑器当前连接。
        ``models=None`` 清掉该连接全部草稿。返回被完整清掉的 ``(连接, 模型)`` 键。
        只动草稿账本与本地事实缓存，不写盘、不发信号。
        """
        scope = None if connection is None else str(connection or "")
        if isinstance(models, Mapping):
            document = models
            groups: dict[str, dict[str, dict[str, Any]]] = {}
            for row in document.get("connections") or []:
                if not isinstance(row, Mapping):
                    continue
                conn_id = str(row.get("connectionId") or "")
                if scope is not None and conn_id != scope:
                    continue
                facts_by_model = {}
                for model in row.get("models") or []:
                    if not isinstance(model, Mapping):
                        continue
                    model_id = str(model.get("id") or "").strip()
                    facts = model.get("facts")
                    facts_by_model[model_id] = (
                        dict(facts) if isinstance(facts, Mapping) else {})
                groups[conn_id] = facts_by_model
            if scope is not None and scope not in groups:
                groups[scope] = {}
        else:
            scope = self._connection if scope is None else scope
            committed = None
            if models is not None:
                committed = {}
                for row in models:
                    if not isinstance(row, Mapping):
                        continue
                    model_id = str(row.get("id") or "").strip()
                    facts = row.get("facts")
                    committed[model_id] = dict(facts) if isinstance(facts, Mapping) else {}
            groups = {scope: committed}
        cleared: list[tuple[str, str]] = []
        for group_scope, committed in groups.items():
            for key in [item for item in list(self.edits) if item[0] == group_scope]:
                edits = dict(self.edits.get(key) or {})
                if not edits:
                    self.edits.pop(key, None)
                    continue
                if committed is None:
                    self.edits.pop(key, None)
                    for fact_key in edits:
                        self._applied_clears.pop((group_scope, key[1], fact_key), None)
                    cleared.append(key)
                    continue
                facts = committed.get(key[1])
                if facts is None:
                    continue
                for fact_key, entry in list(edits.items()):
                    marker = (group_scope, key[1], fact_key)
                    if entry is _CLEARED:
                        previous = self._applied_clears.get(marker, _MISSING)
                        if fact_key not in facts:
                            if previous is not _MISSING or group_scope == self._connection:
                                edits.pop(fact_key, None)
                                self._applied_clears.pop(marker, None)
                            continue
                        if previous is _MISSING:
                            continue  # 这笔 clear 还没进过任何保存快照：草稿留着
                        if previous is not _ABSENT and facts.get(fact_key) == previous:
                            continue  # 提交快照里还是改前的值：没应用，留着
                        if model_caps.source_of(facts, fact_key) != model_caps.SOURCE_USER:
                            edits.pop(fact_key, None)
                            self._applied_clears.pop(marker, None)
                    elif facts.get(fact_key) == entry:
                        edits.pop(fact_key, None)
                        self._applied_clears.pop(marker, None)
                if edits:
                    self.edits[key] = edits
                else:
                    self.edits.pop(key, None)
                    cleared.append(key)
            if committed is not None and group_scope == self._connection:
                for model_id, facts in committed.items():
                    self._facts[model_id] = copy.deepcopy(facts)
                window_key = model_caps.CONTEXT_WINDOW_KEY
                for model_id, facts in committed.items():
                    value = model_caps.limit_value(facts, window_key)
                    source = model_caps.source_of(facts, window_key)
                    entry = facts.get(window_key)
                    if value is None or source not in (model_caps.SOURCE_PROVIDER,
                                                       model_caps.SOURCE_CATALOG):
                        continue
                    if isinstance(entry, Mapping):
                        self._window_baselines[(group_scope, model_id)] = copy.deepcopy(
                            dict(entry))
        return tuple(cleared)


def save_local_values(config, values):
    previous = [(key, config.get(key), config.capture_write_intent(key)) for key in values]
    try:
        for key, value in values.items():
            config.set(key, value)
        if config.save() is not False:
            return ""
        error = "没有写入设置，请重试"
    except OSError as exc:
        error = f"没有写入设置：{exc}"
    for key, value, intent in previous:
        config.restore_without_intent(key, value, intent)
    return error


#: 「动手范围」后台保存期间的可见提示与失败回执。
ACTION_SCOPE_PENDING = "正在保存运行模式…"
ACTION_SCOPE_FAILED = "没能保存运行模式，请重试"


class ActionScope(QWidget):
    saved = Signal()
    save_succeeded = Signal()

    def __init__(self, config, client, parent=None):
        super().__init__(parent)
        self.config = config
        self.client = client
        self._save_call = None
        self._save_context = None
        self._saving = False
        layout = column(self, spacing=8)
        self.combo = SettingsCombo(self)
        self.combo.setObjectName("ai-settings-action-scope")
        self.combo.setAccessibleName("动手范围")
        # 三档与执行档同一张表（2026-11-23）：这一格此前只有两档，缺「只读」——用户想
        # 收回到"只看不改"必须离开这一页去顶栏，而这里正是"动手范围"该说清的地方。
        from .harness_session import EXEC_TIER_LABELS, EXEC_TIERS

        for tier in EXEC_TIERS:
            self.combo.addItem(EXEC_TIER_LABELS[tier], tier)
        for index, tier in enumerate(EXEC_TIERS):
            self.combo.setItemData(index, self._tier_hint(tier),
                                   Qt.ItemDataRole.ToolTipRole)
        self.combo.activated.connect(self._save)
        self.combo.setEnabled(config is not None)
        layout.addWidget(self.combo)
        self.note = QLabel(self)
        self.note.setObjectName("assistant-settings-help")
        self.note.setWordWrap(True)
        self.note.hide()
        layout.addWidget(self.note)
        self.refresh()

    def refresh(self):
        """按**启动事实**的那一档对位（认不出来的组合落在"它现在最接近的那一档"）。"""
        from .harness_session import EXEC_TIERS, exec_tier

        try:
            current = exec_tier(self.config)
        except Exception:  # noqa: BLE001 - 读不出来就照旧显示出厂默认那一档
            current = EXEC_TIERS[0]
        index = EXEC_TIERS.index(current) if current in EXEC_TIERS else 0
        self.combo.setCurrentIndex(index)

    @staticmethod
    def _tier_hint(tier: str) -> str:
        """每一档的悬停说明（用户话；与 `mode_chip.MODE_COPY` 同一个语义，不抄整段）。"""
        from .harness_session import (EXEC_TIER_HOST_AUTO, EXEC_TIER_READ_ONLY,
                                      EXEC_TIER_WORKSPACE)

        return {
            EXEC_TIER_READ_ONLY: "只能读：不写文件，也不启动任何进程",
            EXEC_TIER_WORKSPACE: "能改当前工作区、能跑命令；每条命令先问你一次",
            EXEC_TIER_HOST_AUTO: "能读写工作目录外的内容，不再逐条询问；敏感目录与私网地址直接拒绝",
        }.get(tier, "")

    def is_saving(self) -> bool:
        """这一格的后台模式保存是否还在飞。"""
        return bool(self._saving)

    def pending_text(self) -> str:
        """进行中的那句提示（空串 = 没有 pending）。"""
        return ACTION_SCOPE_PENDING if self._saving else ""

    def wait_for_save(self, timeout: float = 5.0) -> bool:
        """推进事件循环直到模式保存落定（测试与收尾用）。"""
        import time

        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if not self._saving:
                if app is not None:
                    app.processEvents()
                if not self._saving:
                    return True
            time.sleep(0.005)
        if app is not None:
            app.processEvents()
        return not self._saving

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """``wait_for_save`` 的同义入口（与其它设置页同一套等待口径）。"""
        return self.wait_for_save(timeout)

    def _save_call_for(self):
        if self._save_call is None:
            from .offthread import OffThreadCall

            self._save_call = OffThreadCall(self)
            self._save_call.settled.connect(self._on_save_settled)
        return self._save_call

    def _show_pending(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(True)

    def _save(self, index):
        from .harness_config import HarnessConfigLink
        from .harness_session import ENGINE_OFF, engine_mode
        from .mode_chip import MODE_COMBINATIONS

        if self.config is None or index < 0:
            return
        tier = self.combo.itemData(index)
        approval = dict(MODE_COMBINATIONS)[tier]
        if engine_mode(self.config) != ENGINE_OFF:
            client = self.client
            link = None
            if client is not None:
                try:
                    link = HarnessConfigLink(lambda client=client: client.connection)
                except Exception:  # noqa: BLE001 - 拿不到连接就按降级处理
                    link = None
            self._saving = True
            self._save_context = {"tier": tier, "approval": approval, "note": ""}
            self._show_pending(ACTION_SCOPE_PENDING)

            def work(link=link, tier=tier, approval=approval):
                from .harness_config import ConfigLinkDown

                if link is None:
                    return ("link_down", "执行引擎未连接")
                try:
                    return ("ok", link.set_mode(tier, approval))
                except ConfigLinkDown as exc:
                    return ("link_down", str(exc))
                except Exception as exc:  # noqa: BLE001 - 失败要回执，不许静默
                    return ("error", f"{type(exc).__name__}: {exc}")

            self._save_call_for().start(work)
            return
        self._write_scope_local(tier, approval, "")

    def _on_save_settled(self, result, error, _token) -> None:
        context = self._save_context
        if context is None:
            return
        self._save_context = None
        self._saving = False
        tier = str(context.get("tier") or "")
        approval = str(context.get("approval") or "")
        if error or not isinstance(result, tuple) or len(result) != 2:
            log.warning("「动手范围」后台保存失败：%s", error or result)
            self._finish(ACTION_SCOPE_FAILED)
            return
        kind, payload = result
        note = ""
        if kind == "ok":
            if not getattr(payload, "committed", False):
                self._finish("其他窗口刚改过设置，请重试")
                return
            self.saved.emit()
        elif kind == "link_down":
            note = "只保存了本机默认值，没能按工作目录记住"
        else:
            log.warning("「动手范围」后台保存失败：%s", payload)
            self._finish(ACTION_SCOPE_FAILED)
            return
        self._write_scope_local(tier, approval, note)

    def _write_scope_local(self, tier: str, approval: str, note: str) -> None:
        error = save_local_values(self.config, {
            "assistant_harness_exec_tier": tier,
            "assistant_harness_approval": approval,
        })
        self._finish(error or note or "已保存")

    def _finish(self, text):
        self._saving = False
        self._save_context = None
        self.refresh()
        confirmed = text == "已保存"
        self.note.setText("" if confirmed else text)
        self.note.setVisible(not confirmed)
        if confirmed:
            self.save_succeeded.emit()


#: 常规面的 4 个搜索来源：(写进 `chat.web_search.engine` 的值, 上屏文案)。
#: 文案来自 `settings_copy.EXEC_SEARCH_SOURCE_ITEMS`（顺序一一对应），本模块不自己写中文。
#: `auto` **不是**运行时引擎名：它只活在设置页这一层，含义是"不钉住具体引擎"——运行时
#: 取这一份配置时走 `ChatSettings.from_dict` → `_choice(..., WEB_SEARCH_ENGINES, 'baidu')`，
#: 于是 `auto` 归一成既有默认 `baidu`（免 Key 抓取式，失败自动换另一个）。真正被删掉的
#: 只有"常规面摆不出来的三项"（要另配 Key 的 Bocha / Tavily、按次计费的 DeepSeek 搜索），
#: 取值能力一项没动：`ENGINE_LABELS` 六项照旧是运行时真源。
SEARCH_SOURCE_CHOICES = tuple(zip(("auto", "baidu", "duckduckgo", "bing"),
                                  EXEC_SEARCH_SOURCE_ITEMS))

#: 配置里没有引擎值时的回落（= `pet/chat/models.WebSearchSettings.engine` 的出厂默认）。
DEFAULT_ENGINE = "baidu"

#: 引擎名后面那对括号（`（需 API Key）` / `（使用现有服务商密钥）`）。合成项要把括号连同
#: 里面的代价说明一起去掉——那几句正是规格要求从常规面拿掉的东西（§1.3 的例子是
#: `已配置：博查 Bocha`，不是 `已配置：博查 Bocha（需 API Key）`）。
_ENGINE_QUALIFIER = re.compile(r"（[^）]*）")


def configured_engine_label(engine: str) -> str:
    """被移出常规面的引擎的合成项文案：`已配置：` + 引擎名（见 `_ENGINE_QUALIFIER`）。"""
    return f"{EXEC_SEARCH_SOURCE_CONFIGURED}{engine_display_name(engine)}"


def engine_display_name(engine: str) -> str:
    """引擎名本身（去掉括号里的代价说明）；不认识的取值就写它自己。"""
    from ..chat.web_search import ENGINE_LABELS

    return _ENGINE_QUALIFIER.sub("", str(ENGINE_LABELS.get(engine, engine))).strip()


def search_source_items(current) -> tuple[tuple[str, str], ...]:
    """常规 4 项 + （配置里是残留值时）一项合成项。`current` 是配置里那一份引擎值。

    这是「哪些引擎摆在常规面上」的**唯一**判据：`WebSearchSettings` 与
    `pet/chat/ai_settings_page.py`（桌宠设置里那张旧页）都读它，谁都不许自己再写一份
    引擎名单——两份名单一定会漂。
    """
    value = str(current or DEFAULT_ENGINE).strip().lower() or DEFAULT_ENGINE
    items = list(SEARCH_SOURCE_CHOICES)
    if value not in {choice for choice, _label in SEARCH_SOURCE_CHOICES}:
        items.append((value, configured_engine_label(value)))
    return tuple(items)


def search_source_label(current) -> str:
    """配置里那个引擎**上屏怎么说**（诊断行用它，不自己拼第二个名字表）。

    常规四项给它们的文案（`自动` 那一项现在写的是「自动（默认用百度）」，因为它运行时
    确实归一成 `baidu`）；残留值给引擎名本身（`博查 Bocha`），并靠前缀说明它不在常规面上。
    """
    value = str(current or DEFAULT_ENGINE).strip().lower() or DEFAULT_ENGINE
    for choice, label in SEARCH_SOURCE_CHOICES:
        if choice == value:
            return label
    return engine_display_name(value)


def fill_search_sources(combo, current) -> None:
    """按 `search_source_items` 填下拉并选中当前值，回填期间屏蔽信号。

    只碰 `clear/addItem/findData/setCurrentIndex` 四个方法：`SettingsCombo`（QComboBox）与
    桌宠设置页的 `ModernSelect` 都有它们，所以两个面共用这一份填表逻辑。
    """
    value = str(current or DEFAULT_ENGINE).strip().lower() or DEFAULT_ENGINE
    previous = combo.blockSignals(True)
    try:
        combo.clear()
        for choice, label in search_source_items(value):
            combo.addItem(label, choice)
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)
    finally:
        combo.blockSignals(previous)


class WebSearchSettings(QObject):
    """「联网」两行的控件与本页的写盘（B2 起行化，行由调用方装进 `SettingsGroup`）。

    三条口径：

    1. **常规面只有 4 项**（规格 §2.2 第 16 条）：自动（跟随服务商）/ 百度 / DuckDuckGo /
       Bing。`博查 Bocha` / `Tavily` / `DeepSeek 搜索` 三项从下拉移除——前两项要另配 Key
       而这一页没有 Key 输入口，第三项是按次计费的收费搜索。见 `SEARCH_SOURCE_CHOICES`：
       能力没消失，写的一直是同一个键。
    2. **残留值用合成项回显**，照 `pet/settings_domains/island_icon.py::IslandIconSelect`
       的既有先例：配置里还是被移除的三项之一时，项表末尾补一项 `已配置：<引擎名>`，它的
       data 就是原值，并选中它；用户不动它就原样写回，**绝不被覆写成 `auto`**。残留值从
       配置里消失（用户选了常规项）之后，这一项当场摘掉，下拉回到 4 项。
    3. 写盘走既有的 `search_enable.save_web_search`（同一个 `chat.web_search` 段、同一条
       失败回滚），没有第二个写者。失败/成功由 `save_failed` / `save_succeeded` 报给页面，
       说明文字落在页脚那一行，不挂在控件下面（行结构里没有第二行空位）。

    本类不再是 QWidget：一页的几何归 `SettingsPage/SettingsGroup`，控件归这里，写盘也归
    这里——把三件事塞进一个 QWidget 就是"这一页自己又长了一套布局"。
    """

    save_succeeded = Signal()
    save_failed = Signal(str)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self._rows: tuple | None = None
        # `_web_search_*` 这两个名字是既有用例按着读的（`test_in_page_save_feedback_only_
        # after_success`），改名没有收益，不动。
        self._web_search_enabled = SettingsToggle()
        self._web_search_enabled.setObjectName("assistantWebSearchEnabled")
        self._web_search_enabled.clicked.connect(
            lambda checked: self._apply_web_search(enabled=checked))
        self._web_search_engine = SettingsCombo()
        self._web_search_engine.setObjectName("assistantWebSearchEngine")
        # `SettingsCombo` 出厂是 `Ignored` 横向策略（`settings_visual.short_control`：别让
        # 最长候选决定列宽）。放进"复制列 stretch=1 + 控件 stretch=0"的行布局里，`Ignored`
        # 会被压到 **0 宽**（实测 616 + 16 + 0，下拉整个消失）；换成 `Fixed` 之后布局按
        # `sizeHint` 给宽（最长项 + 箭头，仍受 280 上限约束），复制列拿剩下的部分。
        self._web_search_engine.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        # 合成项（残留引擎）可能在**首次显示之后**才进项表，而 `QComboBox` 出厂是
        # `AdjustToContentsOnFirstShow`：宽度会冻在第一次显示那一刻算出来的 150px，
        # 后来那条更长的「已配置：…」就被裁掉末字（实测 advance 180 vs 宽 150）。
        self._web_search_engine.setSizeAdjustPolicy(
            SettingsCombo.SizeAdjustPolicy.AdjustToContents)
        for value, label in SEARCH_SOURCE_CHOICES:
            self._web_search_engine.addItem(label, value)
        self._web_search_engine.currentIndexChanged.connect(
            lambda _index: self._apply_web_search(engine=self._web_search_engine.currentData()))
        if config is None:
            self._web_search_enabled.setEnabled(False)
            self._web_search_engine.setEnabled(False)
        self.refresh_web_search()

    def rows(self) -> tuple:
        """「联网」组的两行（标题/说明逐字来自 `settings_copy`）。

        只造一次：行与控件是同一份对象（重复调用返回同一组，重建会留下两套控件挂在
        同一份配置上）。
        """
        if self._rows is None:
            self._rows = (
                SettingsRow(EXEC_WEB_TITLE, EXEC_WEB_DESC, control=self._web_search_enabled),
                SettingsRow(EXEC_SEARCH_SOURCE_TITLE, EXEC_SEARCH_SOURCE_DESC,
                            control=self._web_search_engine),
            )
        return self._rows

    def refresh_web_search(self):
        from .search_enable import web_search_config

        current = web_search_config(self.config) if self.config is not None else {}
        enabled = bool(current.get("enabled", False))
        self._web_search_enabled.setChecked(enabled)
        # 项表由 `search_source_items` 一处决定（常规 4 项 + 残留值的合成项），
        # 回填与"哪几项摆在常规面上"因此不会漂成两份。
        fill_search_sources(self._web_search_engine, current.get("engine"))
        # 关着联网搜索时来源不可选（既有口径）。这一行**不随之隐藏**：组的形状不跟着开关
        # 变，控件禁用已经把"现在不生效"说清楚了，行来回收放只会让组忽高忽低。
        self._web_search_engine.setEnabled(enabled)

    def _apply_web_search(self, **changes):
        from .search_enable import save_web_search

        if self.config is None:
            return False
        error = save_web_search(self.config, **changes)
        self.refresh_web_search()
        if error:
            self.save_failed.emit(error)
            return False
        self.save_succeeded.emit()
        return True


class ToolTimingSettings(QWidget):
    """Hosts the external tool timeout row and its per-server settings."""

    save_succeeded = Signal()
    #: 写盘失败或输入被拒（一句人话）。页面同时把这一句写进页脚；本类也挂在**这一行**上
    #: （`self.note`），越界这种"就近要看到"的话不能跑到页脚那么远的地方。
    save_failed = Signal(str)

    def __init__(self, mcp, parent=None):
        self.mcp = mcp
        super().__init__(parent)
        self._rows: tuple | None = None
        #: 用户这一次键入的原文被拒时的那一句（非空 = 这一次**不写盘**）
        self._typed_problem = ""
        #: 这一次用户真的动了这一格（键入 / 步进 / 值被改）：没动就什么都不做。
        #: 盘上的旧值越不越界与它无关——那是"为什么这句话在屏上"，不是"要不要写"。
        self._edited = False
        #: 正在从盘上回填：这时的 `setValue` 不是用户的编辑
        self._loading = False
        self._build_controls(self)
        self.setVisible(False)      # 行才是上屏的东西，这个壳只当控件宿主
        self.refresh()

    def _build_controls(self, owner) -> None:
        """控件本体。"""
        self.server = SettingsCombo(owner)
        self.server.setAccessibleName("外部工具")
        self.server.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        # 行里这两块并排：下拉的**最小**宽由最长服务器名决定，数字框的最小宽由
        # "10.000 秒" 那一串决定，两个 sizeHint 加起来会把整页的最小宽顶到 442（940 窗里
        # 正文只有 430，右侧被裁）。这里只压**最小宽**：`Ignored` 策略让布局按下面的
        # `setMinimumWidth` 要位，名字长到放不下时下拉自己省略（`QComboBox` 本来就这么做）。
        self.server.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.server.setMinimumWidth(120)
        self.server.currentIndexChanged.connect(self._refresh_timeout)
        self.timeout = SettingsSpinBox(owner)
        self.timeout.setObjectName("assistant-mcp-timeout")
        self.timeout.setAccessibleName("外部工具超时")
        self.timeout.setDecimals(3)
        # 值本身仍是秒、精度仍是毫秒（`_save_timeout` 写的是 `round(value * 1000)`，3 位
        # 小数就是毫秒位），只是**显示**去掉尾零：10 秒显示成「10 秒」而不是「10.000 秒」，
        # 12.5 这种旧值照样如实显示成「12.5 秒」。改 `decimals` 会把非整数值四舍五入、
        # 写盘跟着变，所以这一项不动。
        self.timeout.trim_whole_decimals = True
        # 越界的那一串要留得住，才谈得上"当场说为什么不要它"（见 `SettingsSpinBox`）。
        self.timeout.keeps_typed_text = True
        # 输入区间与引擎接受的区间是同一对数，且只有 `TIMEOUT_RANGE_MS` 一处定义：越界值会
        # 让引擎把这一台**整台**判为不可用（工具表里一个工具都没有）。
        low, high = TIMEOUT_RANGE_MS
        self.timeout.setRange(low / 1000, high / 1000)
        self.timeout.setSuffix(" 秒")
        # 上下步进按钮由 qss 收掉（`settings_visual.qss` 的 `::up-button`/`::down-button`：
        # 它们画的是平台原生三角，还把「10.000 秒」压掉一截——实测文本 96px、行内只剩
        # 78px）。随之把策略从 `Ignored` + 最小宽 110 换成 `Preferred`：数字框按自己的
        # `sizeHint` 拿宽度（那一步已经把样式内距、3 位小数与单位算进去），不再靠一个
        # 手写的最小宽赌刚好放得下。`Preferred` 的可压缩量仍是 `minimumSizeHint`，
        # 页面的最小宽不会被它顶穿。
        self.timeout.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.timeout.setMaximumWidth(SHORT_WIDTH)
        self.timeout.editingFinished.connect(self._save_timeout)
        # 键入的那一刻就记原文：数字框在失焦/回车时会把越界文本静默换回旧值，等
        # `editingFinished` 再读 `cleanText()` 就只剩一个合法值，"打错了"这件事随之消失。
        self.timeout.lineEdit().textEdited.connect(self._remember_typed_timeout)
        # 值被改了（步进键 / 滚轮 / 别处写入）也算"这一次的编辑"：正常键入、步进、失焦
        # 因此走同一条提交语义（编辑过就校验并写盘，没编辑就什么都不做）。
        self.timeout.valueChanged.connect(self._note_value_changed)
        # 步进会把文本按新值重写一遍：键入时留下的那串原文不再代表这一格。
        self.timeout.stepped.connect(self._forget_typed_text)
        self.note = QLabel(owner)
        self.note.setWordWrap(True)
        self.note.setObjectName("assistant-settings-help")
        self.note.hide()
        #: 旧盘越界值的那一步退路：**只有用户点它**才会改数据（读盘时一个字都不动）。
        self.reset_button = QPushButton(ADVANCED_MCP_TIMEOUT_RESET, owner)
        self.reset_button.setObjectName("assistantMcpTimeoutReset")
        # 与设置页其余行内动作同一枚小按钮（`QPushButton[variant="small"]`），不新造样式。
        self.reset_button.setProperty("variant", "small")
        self.reset_button.setAutoDefault(False)
        self.reset_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_button.setAccessibleName(ADVANCED_MCP_TIMEOUT_RESET)
        self.reset_button.clicked.connect(self._reset_timeout)
        self.reset_button.hide()

    def rows(self) -> tuple:
        """外部工具超时行（`高级 › 执行引擎`）。

        「外部工具超时」那一行的右侧是"哪一台服务器 + 多少秒"一小块：MCP 的超时是**每台
        服务器**的（`limits.timeoutMs`），只给一个数字框就得替用户猜是哪一台。
        """
        if self._rows is None:
            holder = QWidget(self)
            holder.setObjectName("assistant-mcp-timeout-holder")
            line = QHBoxLayout(holder)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(8)
            line.addWidget(self.server)
            line.addWidget(self.timeout)
            # 整宽控件行（`SettingsRow` 见到 Expanding 就把控件放到标题下面一行）：
            # 两块并排已经 300px 宽，侧放会把内容列的最小宽顶穿 940 窗的正文宽度。
            holder.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            line.addStretch(1)
            row = SettingsRow(ADVANCED_MCP_TIMEOUT_TITLE, ADVANCED_MCP_TIMEOUT_DESC,
                             control=holder)
            # 提示与「回到默认」挂在**这一行**的说明位下面：越界那句话必须挨着那个值。
            # 改前 `self.note` 谁都没放进布局（`setVisible` 在一个不可见的壳上），写盘失败
            # 只有页脚那一行能看见，而行内这一份其实从来没上过屏。
            row.copy.layout().addWidget(self.note)
            row.copy.layout().addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignLeft)
            self._rows = (row,)
        return self._rows

    def refresh(self):
        active = self.server.currentData()
        self.server.clear()
        records = mcp_settings_of(self.mcp).servers()
        for record in records:
            self.server.addItem(record.get("label") or record["serverId"], record["serverId"])
        if self.server.findData(active) >= 0:
            self.server.setCurrentIndex(self.server.findData(active))
        # 一台外部工具都没有时不摆一个空白下拉：它什么也选不了，只会在行里占一块看不懂
        # 的空位。这时数字框保持禁用（`_refresh_timeout`），行说明已经讲清这一项管什么。
        self.server.setVisible(bool(records))
        self._refresh_timeout()

    def _refresh_timeout(self):
        """回填 + 旧盘提示：读盘只说话，**一个字都不改用户数据**。"""
        if not hasattr(self, "timeout"):
            return
        record = mcp_settings_of(self.mcp).server(self.server.currentData())
        self.timeout.setEnabled(record is not None)
        self._refill_timeout(record)
        notice = timeout_notice(record or {})
        self._say(notice)
        self.reset_button.setVisible(bool(notice))

    def _refill_timeout(self, record):
        """把盘上的那一份摆进格子（只读）。越界/形状不对的值**照实显示**，不夹到边界上冒充。"""
        self._loading = True
        try:
            # 回填不是用户的编辑：这一次要提交的值、拒绝理由都从头算。
            self._edited = False
            self._typed_problem = ""
            limits = (record or {}).get("limits") or {}
            ms = limits.get("timeoutMs", DEFAULT_TIMEOUT_MS)
            if not timeout_problem(ms):
                self.timeout.setValue(ms / 1000)
                return
            if isinstance(ms, bool) or not isinstance(ms, (int, float)):
                # 非数字（null / 字符串）：格子摆默认值，盘上那一串由行内提示点名。
                self.timeout.setValue(DEFAULT_TIMEOUT_MS / 1000)
                return
            # `setValue` 会把越界值夹到边界、把浮点按小数位改写：先把 `value()` 锚进区间
            # （步进键从那里起步），再把文本换成盘上那一串真值——只调 `setValue` 的话，
            # 屏上会出现一个盘上没有的数（300000 → 「120 秒」、100.75 → 「0.101 秒」）。
            self.timeout.setValue(ms / 1000)
            self.timeout.lineEdit().setText(f"{seconds_text(ms)}{self.timeout.suffix()}")
        finally:
            self._loading = False

    def _remember_typed_timeout(self, _text: str) -> None:
        """键入的那一刻把原文判一次并留住结论。

        只记不说：`0.5` 得先经过 `0` 与 `0.`，中途每一笔都弹一句"超时需在…"只会让行高乱跳。
        说话的时刻是提交（回车/失焦）——那时控件已经把越界文本换回旧值（打 `300` 停在三
        十个上，回车后文本是 `30`），所以"用户到底打了什么"的结论必须在这里就算出来。
        这里只留**理由**：值本身在提交时统一从控件读（`_pending_timeout`）。
        """
        self._edited = True
        _ms, self._typed_problem = timeout_ms_from_text(self.timeout.cleanText())

    def _note_value_changed(self, _value: float) -> None:
        """控件里的值变了（步进键 / 滚轮 / 别处写入）也是"这一次的编辑"。

        不拿它当值的来源：回车时控件会把越界的原文换回旧值，那一下同样发 `valueChanged`，
        用它当来源就会把用户刚打的越界值悄悄换成一个合法值写下去。
        """
        if not self._loading:
            self._edited = True

    def _forget_typed_text(self) -> None:
        """步进之后文本已按新值重写：键入时留下的拒绝理由不再代表这一格。"""
        self._typed_problem = ""

    def _pending_timeout(self) -> tuple[int | None, str]:
        """这一次要提交的那一份值（**唯一一份**）：控件里的值 + 它的判据。

        键入的原文不另算一个值：文本合法时它必然等于控件里的值（控件已经解释过它），不合法
        时控件不给值、只留下理由。所以一条值流就够，`_typed_problem` 只是那条理由。
        """
        if self._typed_problem:
            return None, self._typed_problem
        ms = round(self.timeout.value() * 1000)
        return int(ms), timeout_problem(ms)

    def _save_timeout(self):
        """提交这一格：这一次真的编辑过就按编辑值校验并写盘，没编辑就什么都不做。

        改前这里有两条值流：先看盘上的值是否越界就早退，再另算数字框的值。于是"旧 300 秒
        → 键入 12 秒"这一步永远写不进去，而行内那句提示还写着"改成区间内的值"——提示与
        行为互相矛盾。现在只剩一条：编辑过的值 → `timeout_problem` → 写盘或当场说理由。
        """
        settings = mcp_settings_of(self.mcp)
        record = settings.server(self.server.currentData())
        if record is None or not self._edited:
            return
        ms, problem = self._pending_timeout()
        if problem:
            # 用户这一次的那一份被拒：格子退回盘上的值，话要留着——他需要知道为什么没写。
            self._refresh_timeout()
            self._say(problem)
            self.save_failed.emit(problem)
            return
        stored = (record.get("limits") or {}).get("timeoutMs", DEFAULT_TIMEOUT_MS)
        # 只认"盘上本来就是这同一个整数毫秒"为没变：`120000.0` 与 `120000` 数值相等但类型
        # 不同，引擎读前者会整台拒掉，用户按提示键入 120 秒就该把形状改成整数写进去。
        if type(stored) is int and stored == ms:
            self._edited = False
            return
        self._write_timeout(record, ms)

    def _reset_timeout(self):
        """「回到默认」：把这一台写回默认值。

        这是一条**捷径**，不是唯一的出路：在这一行键入区间内的值同样会写进去（`_save_timeout`）；
        读盘本身一个字都不改。
        """
        record = mcp_settings_of(self.mcp).server(self.server.currentData())
        if record is None:
            return
        self._write_timeout(record, DEFAULT_TIMEOUT_MS)

    def _write_timeout(self, record: dict, ms: int) -> None:
        """这一行唯一的写盘口：写成功给回执，失败当场说出来（不假装写上了）。"""
        settings = mcp_settings_of(self.mcp)
        limits = dict(record.get("limits") or {})
        limits["timeoutMs"] = ms
        try:
            error = settings.upsert(dict(record, limits=limits))
        except OSError as exc:
            error = str(exc)
        if error:
            self._say(error)
            self.save_failed.emit(error)
            return
        self.save_succeeded.emit()
        self._refresh_timeout()

    def _say(self, text: str) -> None:
        message = str(text or "")
        self.note.setText(message)
        self.note.setVisible(bool(message))
