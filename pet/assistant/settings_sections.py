from __future__ import annotations

import re

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import model_caps
from ..token_scale import compact_tokens
from .settings_copy import (
    ADVANCED_MCP_TIMEOUT_DESC,
    ADVANCED_MCP_TIMEOUT_TITLE,
    ADVANCED_TURN_TIMEOUT_DESC,
    ADVANCED_TURN_TIMEOUT_ITEMS,
    ADVANCED_TURN_TIMEOUT_TITLE,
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
    SHORT_WIDTH, SettingsCombo, SettingsLineEdit, SettingsSpinBox, SettingsToggle, column,
    field, settings_chevron, short_control,
)

#: 「单回合最长」下拉的取值（分钟）——与 `settings_copy.ADVANCED_TURN_TIMEOUT_ITEMS` 一一对应
#: （规格 §1.5 组 1：10 / 30 / 60 分钟）。键里存的仍是秒。
TURN_TIMEOUT_MINUTES = (10, 30, 60)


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


#: 上下文窗口的手动覆盖**预设**（用户最新要求）：只是便捷选择，不替代自动链。
WINDOW_PRESETS = ((256_000, "256k"), (500_000, "500k"),
                  (700_000, "700k"), (1_000_000, "1M"))


class ModelFactsEditor(QWidget):
    """一条模型**自动事实**的那一行：上下文窗口覆盖（只在自动链失败时出现）。

    2026-11-23（AUTO-MODEL Task B）起的形状与理由：

    * **最大输出整条删除**：它完全自动（元数据上限与本次剩余取小，Task A 负责派生），
      用户不需要理解、更不需要填一个数；
    * **三个三态能力下拉删除**：能力由接口回报（`source=provider`）或内置目录
      （`source=catalog`）自动落到 `facts` 里，"这个模型能不能看图"不再是用户的作业；
    * **只剩「上下文窗口」**，而且只在**自动链失败**（端点没报、目录里也没有这条模型）
      时出现：那时让用户补一次，存成 `source=user`（见 `model_catalog` 那五级顺序）。
      `offers_window_override()` 是这条判据的唯一出口，页面与测试都问它。

    ``self_disclosure=True``（默认）时本控件自带一枚「更多」折叠壳，那一行在
    ``self.content`` 里、默认收起——这是独立使用本控件时的原行为。

    ``self_disclosure=False`` 时**不造那枚「更多」**：设置页重构 B7 裁定用这一档——
    「模型」页的折叠层只有一个（组标题右端那枚箭头）。

    数值框是**文本输入**，不设任何人工上限：合法与否只有一条判据
    `model_caps.declared_limit`（即 `pet.chat.models._declared_limit`）。填坏了当场说一句
    并且**不进草稿**；清空 = 未声明（键整个不出现），不是 0。

    草稿 ``edits`` 的坐标是 **(连接, 模型)**，不是模型 id：两条连接里都可能有 ``gpt-x``，
    只按模型名记账会让在 A 上填的窗口出现在 B 的同名模型框里、并在 B 保存时写成 B 的模型
    事实——一句用户没在 B 上说过的话。
    """

    edited = Signal()

    def __init__(self, parent=None, *, self_disclosure: bool = True):
        super().__init__(parent)
        self.edits = {}
        self._facts = {}
        self._known = {}
        self._model = ""
        self._connection = ""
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
            # 没有第二层折叠：内容就是本控件那一列（`content` 仍指向它，两档对外同名）
            self.content = self
            form = layout
        self.hint = QLabel(MODEL_WINDOW_HINT, self)
        self.hint.setObjectName("assistant-settings-help")
        self.hint.setWordWrap(True)
        form.addWidget(self.hint)
        #: 自动链已经知道窗口时说的那句话（只读；没有输入框可用）。
        self.auto_label = QLabel("", self)
        self.auto_label.setObjectName("ai-settings-window-auto")
        self.auto_label.setWordWrap(True)
        form.addWidget(self.auto_label)
        self._numbers = {}
        self._labels = {}
        self._fields = {}
        #: 上下文窗口那一格（用户最新要求）：先给四档**预设**，自定义只在需要时出现。
        self.window_combo = SettingsCombo(self)
        self.window_combo.setObjectName("ai-settings-window-preset")
        self.window_combo.setAccessibleName(MODEL_WINDOW_TITLE)
        for value, label in WINDOW_PRESETS:
            # 2026-11-23 用户二次纠正：预设只显示紧凑值（`256k` / `1M`），不摆 `256,000`。
            self.window_combo.addItem(label, value)
        self.window_combo.addItem(MODEL_WINDOW_CUSTOM, "custom")
        self.window_combo.currentIndexChanged.connect(self._on_window_preset)
        for spec in model_caps.FIELDS:
            if spec.kind != "number" or not spec.key:
                continue
            edit = SettingsLineEdit(self)
            short_control(edit)
            edit.setObjectName(f"ai-settings-fact-{spec.key}")
            edit.setPlaceholderText("例如 131072")
            # 这一格没有 <label for>：可访问名只能自己给（读屏与自检都按它认这一格）。
            edit.setAccessibleName(spec.label)
            edit.textChanged.connect(lambda _text, field_key=spec.key: self._on_number(field_key))
            if spec.key == model_caps.CONTEXT_WINDOW_KEY:
                control = QWidget(self)
                row_layout = QVBoxLayout(control)
                row_layout.setContentsMargins(0, 0, 0, 0)
                row_layout.setSpacing(6)
                row_layout.addWidget(self.window_combo)
                row_layout.addWidget(edit)
                edit.hide()          # 自定义只在用户选了「自定义」时出现
                self.window_combo_row = control
                self._fields[spec.key] = field(form, MODEL_WINDOW_TITLE, control)
            else:
                self._fields[spec.key] = field(form, spec.label, edit)
            self._numbers[spec.key] = edit
            self._labels[spec.key] = spec.label
        #: 那一行本身（页面据此判"要不要出现"；`isHidden()` 是显式隐藏，不看祖先）
        self.window_row = self._fields.get(model_caps.CONTEXT_WINDOW_KEY)
        #: 自定义值那个输入框（只在组合框选「自定义」时出现；公开名字给页面与用例读）。
        self.window_edit = self._numbers.get(model_caps.CONTEXT_WINDOW_KEY)
        self.error_label = QLabel("", self)
        self.error_label.setObjectName("ai-settings-facts-error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        form.addWidget(self.error_label)

    def reset(self, rows, model, *, connection="", edits=None, known=None):
        """换一条连接的行。

        ``edits`` 给了就**沿用**这份草稿（而不是清空）：调用方（`AiSettingsWindow` 的
        `_sync_model_list`）用它把还没保存的那几笔带过这次重画。默认仍清空——独立的用法
        与既有测试按老规矩来。

        ``known`` 是**自动链已经知道的事实**（``{模型 id: facts}``，来自随包目录；端点回报
        的在文档里）。它只决定"窗口那一行要不要出现"：自动链知道就不问用户。
        """
        self._facts = {row.get("id"): row.get("facts") or {} for row in rows}
        self._known = dict(known or {})
        self._connection = str(connection or "")
        if edits is None:
            self.edits.clear()
        else:
            self.edits = dict(edits)
        self.select(model)

    @property
    def _key(self):
        """当前这一笔草稿的坐标 (连接, 模型)。"""
        return (self._connection, self._model)

    def offers_window_override(self) -> bool:
        """**要不要让用户补一次窗口**（自动链彻底失败时才为真）。

        判据只有一条：文档里没有窗口 **且** 自动链（端点回报 / 随包目录）也没给出窗口。
        这里不看模型名字——名字猜窗口正是上游被点名的那件事。
        """
        if not self._model:
            return False
        key = model_caps.CONTEXT_WINDOW_KEY
        if model_caps.limit_value(self._facts.get(self._model), key) is not None:
            return False
        auto = model_caps.limit_value(self._known.get(self._model), key)
        return auto is None

    def window_fact(self) -> tuple[int | None, str]:
        """→ (真正在用的那个窗口, 它的来源)。文档里的（端点回报/用户）优先，其次目录。

        来源必须跟着**值**走：目录给的值配上"未声明"那三个字，等于把自动识别说成没识别
        ——这正是渲染器上一版拍出来才发现的那处错话。
        """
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
        """自动链给出的窗口（端点回报优先，其次目录）；都没有就 ``None``。"""
        return self.window_fact()[0]

    def select(self, model, *, connection=None):
        if connection is not None:
            self._connection = str(connection or "")
        self._model = str(model or "").strip()
        facts = self._facts.get(self._model, {})
        edits = self.edits.get(self._key, {})
        enabled = bool(self._model)
        wants_override = self.offers_window_override()
        window_row = getattr(self, "window_row", None)
        if window_row is not None:
            window_row.setVisible(wants_override and enabled)
            self.hint.setVisible(wants_override and enabled)
        self._sync_window_combo()
        auto, source = self.window_fact()
        if wants_override or auto is None:
            self.auto_label.hide()
            self.auto_label.setText("")
        else:
            label = model_caps.SOURCE_LABELS.get(source, source or "") or "自动识别"
            # 复审 P1：自动识别那一行也是"屏上的 token 数字"，走同一把紧凑尺（`1M`，不是 `1000000`）。
            self.auto_label.setText(
                MODEL_WINDOW_AUTO.format(n=compact_tokens(auto), source=label))
            self.auto_label.show()
        for key, edit in self._numbers.items():
            draft = edits.get(key)
            if draft is _CLEARED:
                text = ""
            elif isinstance(draft, dict):
                text = str(model_caps.declared_limit(draft.get("value")) or "")
            else:
                text = str(model_caps.limit_value(facts, key) or "")
            previous = edit.blockSignals(True)
            edit.setText(text)
            edit.setEnabled(enabled)
            edit.blockSignals(previous)
        self._show_error("")

    # ---- 上下文窗口的预设（用户最新要求） --------------------------------
    def choose_window_preset(self, value: int) -> None:
        """选一档预设：写进**同一个** context window 键（来源=用户声明）。"""
        key = model_caps.CONTEXT_WINDOW_KEY
        if not self._model:
            return
        self.edits.setdefault(self._key, {})[key] = {
            "value": int(value), "source": model_caps.SOURCE_USER,
        }
        self._show_error("")
        index = self.window_combo.findData(int(value))
        if index >= 0 and index != self.window_combo.currentIndex():
            blocked = self.window_combo.blockSignals(True)
            try:
                self.window_combo.setCurrentIndex(index)
            finally:
                self.window_combo.blockSignals(blocked)
        self.window_edit.hide()
        self.edited.emit()

    def _on_window_preset(self, _index: int = 0) -> None:
        """组合框换了：预设直接写；「自定义」只把输入框摆出来（值由它自己校验）。"""
        chosen = self.window_combo.currentData()
        if chosen == "custom":
            self.window_edit.show()
            self.window_edit.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.window_edit.hide()
        if isinstance(chosen, int):
            self.choose_window_preset(chosen)

    def window_is_custom(self) -> bool:
        """现在这一格是不是**自定义**值（不在四档预设里）。"""
        return bool(self.window_edit.text().strip()) and             self.window_combo.currentData() == "custom"

    def _sync_window_combo(self) -> None:
        """按文档里的真实值把组合框对到预设或「自定义」（回显，不发用户选择）。"""
        value = model_caps.limit_value(self._facts.get(self._model),
                                       model_caps.CONTEXT_WINDOW_KEY)
        index = self.window_combo.findData(value) if value else -1
        blocked = self.window_combo.blockSignals(True)
        try:
            self.window_combo.setCurrentIndex(
                index if index >= 0 else self.window_combo.count() - 1)
        finally:
            self.window_combo.blockSignals(blocked)
        if index >= 0:
            self.window_edit.hide()
        else:
            self.window_edit.show()

    def _on_number(self, key):
        """数值框每一次敲键：合法就记进草稿，清空记成"删掉这一格"，填坏只报错。"""
        if not self._model:
            return
        raw = self._numbers[key].text().strip()
        if not raw:
            self.edits.setdefault(self._key, {})[key] = _CLEARED
            self._show_error("")
            self.edited.emit()
            return
        limit = model_caps.declared_limit(raw)
        if limit is None:
            # 填坏了：**不进草稿**（保存时这一格仍是文档里那个数），但错必须看得见
            self.edits.setdefault(self._key, {}).pop(key, None)
            self._show_error(MODEL_FACTS_INVALID.format(label=self._labels[key]))
            return
        self.edits.setdefault(self._key, {})[key] = {
            "value": limit, "source": model_caps.SOURCE_USER,
        }
        self._show_error("")
        self.edited.emit()

    def _show_error(self, text):
        self.error_label.setText(text)
        self.error_label.setVisible(bool(text))

    def apply(self, models, *, connection=None):
        """把草稿合进**这条连接**的模型行：别的连接的草稿一个字都不碰。

        ``connection`` 默认取当前坐标（`select` 那次），调用方可以显式给：
        `AiSettingsWindow._capture_current_connection` 就显式传它自己正在捕获的那条连接，
        这样"捕获谁"和"应用谁的草稿"是同一件事，不靠调用顺序的巧合。
        """
        scope = self._connection if connection is None else str(connection or "")
        result = []
        for row in models:
            edits = self.edits.get((scope, str(row.get("id") or "").strip()))
            if not edits:
                # 没动过的行**逐字返回**：一次保存不该把「供应商回报」的来源改写成用户声明
                result.append(row)
                continue
            facts = dict(row.get("facts") or {})
            for key, entry in edits.items():
                if entry is _CLEARED:
                    facts.pop(key, None)
                else:
                    facts[key] = dict(entry)
            result.append(dict(row, facts=facts))
        return result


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


class ActionScope(QWidget):
    saved = Signal()
    save_succeeded = Signal()

    def __init__(self, config, client, parent=None):
        super().__init__(parent)
        self.config = config
        self.client = client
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

    def _save(self, index):
        from .harness_config import ConfigLinkDown, HarnessConfigLink
        from .harness_session import ENGINE_OFF, engine_mode
        from .mode_chip import MODE_COMBINATIONS

        if self.config is None or index < 0:
            return
        tier = self.combo.itemData(index)
        approval = dict(MODE_COMBINATIONS)[tier]
        note = ""
        if engine_mode(self.config) != ENGINE_OFF:
            link = HarnessConfigLink(lambda: self.client.connection)
            try:
                result = link.set_mode(tier, approval)
                if not result.committed:
                    self._finish("其他窗口刚改过设置，请重试")
                    return
                self.saved.emit()
            except ConfigLinkDown:
                note = "只保存了本机默认值，没能按工作目录记住"
        error = save_local_values(self.config, {
            "assistant_harness_exec_tier": tier,
            "assistant_harness_approval": approval,
        })
        self._finish(error or note or "已保存")

    def _finish(self, text):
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
    """单回合上限 + 外部工具（MCP）超时（控件宿主）。

    **它不再有自己的外壳**：B6 之后 `CapabilitiesWidget` 里那张卡已经摘掉，产品里唯一的
    构造点就是「高级 › 执行引擎」的两行（`settings.py::AssistantSettingsDrawer`，
    ``rows()``）。所以本类只当控件宿主——控件、写盘、回显都在这里，上屏的容器是
    `SettingsRow`。原来自带的「能力与工具」卡 + 「更多」折叠在 B7 一并删除（那是死分支：
    产品零构造点，只有测试还在拿它当地址）。

    这样同一份设置不会长出第二套写入者：一个控件、一个写盘入口。
    """

    save_succeeded = Signal()
    #: 写盘失败（一句人话）。行里没有"卡片内提示"的位置，失败由页面写在页脚；
    #: 本类仍把同一句写进 `self.note`（挂在这一行的说明位上）。
    save_failed = Signal(str)

    def __init__(self, config, mcp, parent=None):
        self.config = config
        self.mcp = mcp
        super().__init__(parent)
        self._rows: tuple | None = None
        self._build_controls(self)
        self.setVisible(False)      # 行才是上屏的东西，这个壳只当控件宿主
        self.refresh()

    def _build_controls(self, owner) -> None:
        """控件本体。"""
        self.turn = SettingsCombo(owner)
        self.turn.setObjectName("assistantHarnessTimeout")
        self.turn.setAccessibleName("单回合最长")
        for minutes, label in zip(TURN_TIMEOUT_MINUTES, ADVANCED_TURN_TIMEOUT_ITEMS, strict=True):
            self.turn.addItem(label, minutes * 60)
        self.turn.activated.connect(self._save_turn)
        # 放进行布局：`SettingsCombo` 出厂是 `Ignored` 横向策略，在"复制列 stretch=1 +
        # 控件 stretch=0"的行里会被压成 0 宽（B2 实测 616 + 16 + 0）。
        self.turn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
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
        self.timeout.setRange(0.001, 86400)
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
        self.note = QLabel(owner)
        self.note.setWordWrap(True)
        self.note.setObjectName("assistant-settings-help")
        self.note.hide()
        self.turn.setEnabled(self.config is not None)

    def rows(self) -> tuple:
        """行化外壳的两行（`高级 › 执行引擎` 的第 4、5 行）。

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
            self._rows = (
                SettingsRow(ADVANCED_TURN_TIMEOUT_TITLE, ADVANCED_TURN_TIMEOUT_DESC,
                            control=self.turn),
                SettingsRow(ADVANCED_MCP_TIMEOUT_TITLE, ADVANCED_MCP_TIMEOUT_DESC,
                            control=holder),
            )
        return self._rows

    def refresh(self):
        from .harness_session import TERMINAL_TIMEOUT_DEFAULT

        seconds = self.config.get("assistant_harness_timeout") if self.config is not None else None
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = TERMINAL_TIMEOUT_DEFAULT
        if self.turn.count() > 3:
            self.turn.removeItem(3)
        index = self.turn.findData(seconds)
        if index < 0:
            self.turn.addItem(f"当前：{seconds / 60:g} 分钟", seconds)
            index = 3
        self.turn.setCurrentIndex(index)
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
        from .mcp_settings import DEFAULT_TIMEOUT_MS

        if not hasattr(self, "timeout"):
            return
        record = mcp_settings_of(self.mcp).server(self.server.currentData())
        self.timeout.setEnabled(record is not None)
        ms = ((record or {}).get("limits") or {}).get("timeoutMs", DEFAULT_TIMEOUT_MS)
        self.timeout.setValue(ms / 1000)

    def _save_turn(self, index):
        error = save_local_values(self.config, {"assistant_harness_timeout": self.turn.itemData(index)})
        self.note.setText(error or "")
        self.note.setVisible(bool(error))
        if not error:
            self.save_succeeded.emit()
        if error:
            self.save_failed.emit(error)
            self.refresh()

    def _save_timeout(self):
        from .mcp_settings import DEFAULT_TIMEOUT_MS

        settings = mcp_settings_of(self.mcp)
        record = settings.server(self.server.currentData())
        if record is None:
            return
        limits = dict(record.get("limits") or {})
        ms = round(self.timeout.value() * 1000)
        if ms == limits.get("timeoutMs", DEFAULT_TIMEOUT_MS):
            return
        limits["timeoutMs"] = ms
        try:
            error = settings.upsert(dict(record, limits=limits))
        except OSError as exc:
            error = str(exc)
        self.note.setText(error or "")
        self.note.setVisible(bool(error))
        if not error:
            self.save_succeeded.emit()
        else:
            self.save_failed.emit(error)
        self._refresh_timeout()
