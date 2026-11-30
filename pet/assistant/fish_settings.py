# -*- coding: utf-8 -*-
"""页内鱼群设置：开关、四类角色、每角色模型、自定义角色（F1 Task 3）。

设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md`
§4.1（角色目录）、§4.2（事实/价格/评测）、§7.2（只呈现真实数量）、§13.1（历史存快照）。
计划：`D:/dsh-pet-4.5/docs/plans/FISH-SCHOOL-F1-ROLE-CONFIG-2026-11-22.md` Task 3。

## 这一页是什么，不是什么

它是**偏好 + 一个真实执行上限**：开关旁边那句说的是这一版真有的能力（按角色派活、
一次能派多个、满额排队）。本页**没有**"已派单 / 正在调度 / 鱼群运行中"这类字样
（有用例按词守），也没有轮询、没有 provider、没有自己发 `task.spawn`——派发是主脑的事。

## 两份文档，两次 CAS

`fishSchool`（含主脑模型引用）住在 `harness.connections`，而并行子任务上限
`taskChildren` 住在 `harness.execution`——两个 namespace、两份 revision、两次 CAS。
它们**不是一次事务**，所以保存的结局要分两半说：一半成了、另一半冲突/失败时必须看得见
（"鱼群配置已保存；并行子任务上限没写进去：…"），冲突的「以我的为准」也分别处理。
文档里原本没有 `taskChildren` 这个键时，本页**不写**它（服务端据此用启动值）。

## 三条口径

1. **行结构只有一套**：两组都由 `settings_rows.SettingsPage/SettingsGroup/SettingsRow` 造，
   本页不建卡片、不自己摆内边距、不画分隔线；保存按钮钉在页脚条里（与模型页同一个
   `PinnedFooterBar`）。
2. **文案一个中文字符都不写在这里**：全部取自 `settings_copy`；状态 / 能力 / 价格 / 实测
   四句话取自 `fish_catalog` 的视图（那一层已经定了"未知就是未知"的说法）。
3. **写盘只有一条路**：`AiSettingsClient.save_with_receipt_retry`（同一个 CAS、同一个
   mutationId 纪律），两份文档各走一次。冲突不写盘、草稿留着、给「以我的为准」；重基线之后
   草稿要重新长在**赢家那份文档**上，否则这次保存会把别人刚写进去的改动抹掉。

## 主脑那一格就是主模型

设计 §4.1：主脑的模型引用**就是** `assistantModelRef`，不存第二份主模型真值。所以主脑行
读的是 `assistantModelRef`（`fish_catalog` 用 `model_from_main_model` 标出来），保存时两处
一起写；其它角色只写自己的 `modelRef`，互不串。主脑留空 = "跟着主模型走"，此时本页**不动**
`assistantModelRef`。

## 密钥

这一页**从不**碰钥匙串：不读 `SecretStore`、不写 `apiKey`，只改文档里的 `fishSchool`、
`assistantModelRef` 与 `harness.execution` 的 `taskChildren` 三处，其余键（连接、模型、
价格、实测、`credentialRef`）原样搬回。

## 为什么角色一变就重建整页

`SettingsGroup` 的行序在构造时定死（组内 N-1 条发丝线也是那时算的），而这一页的角色行数量
会变（添加自定义角色 / 从别的窗口写进来）。所以角色集合一变就重建 `SettingsPage` 与页脚条，
**只复用**页脚里那三件控件（状态行、未保存标记、保存按钮）——重建只发生在"行集合变了"那一
刻，不是每次输入。
"""
from __future__ import annotations

import copy
import html
import logging
from typing import Any, Callable, Mapping

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from . import fish_catalog, human_error, settings_copy, theme
from .ai_settings_client import ACTIVATION_COPY, PAGE_EXECUTION, PAGE_MODELS, AiSettingsError
from .settings_rows import (
    PinnedFooterBar,
    SettingsGroup,
    SettingsPage,
    SettingsRow,
    settings_scroll,
)
from .settings_visual import SettingsCombo, SettingsLineEdit, SettingsToggle, column, field

log = logging.getLogger(__name__)

#: 页名（页签与左列分类逐字相同；`settings_host.CATEGORY_FISH` 指到这一页）。
PAGE_TITLE = settings_copy.FISH_PAGE_TITLE

#: 这一页的 objectName（qss 与用例按它找控件）。
TAB_OBJECT = "ai-settings-tab-fish"
SCROLL_OBJECT = "ai-settings-page-fish"
SCHOOL_OBJECT = "ai-settings-fish-enabled"
CHILDREN_OBJECT = "ai-settings-fish-task-children"
ADD_OBJECT = "ai-settings-fish-add-role"
SAVE_OBJECT = "ai-settings-save-fish"
#: 撤销改动（草稿的唯一丢弃入口）。
DISCARD_OBJECT = "ai-settings-discard-fish"
REBASE_OBJECT = "ai-settings-save-fish-rebase"
FOOTER_OBJECT = "ai-settings-fish-footer"

#: 「以我的为准」按钮的文案（与模型页同一句，不新编一句）。
REBASE_TEXT = settings_copy.FISH_SAVE_REBASE

#: `harness.execution.taskChildren` 的合法区间（服务端 `0..=MAX_PARALLEL_CHILDREN`，
#: `MAX_PARALLEL_CHILDREN` = 4）。这一页给的是 1–4；0（"不要子任务"）只有文档里已经
#: 存着它时才作为一个只读既有值出现，0 不是一个可以通过这一页**新设**的档。
CHILDREN_RANGE = (1, 2, 3, 4)

#: "这一次不写这份文档"（文档里原本没有这个键、用户也没动它）。
UNCHANGED = object()

#: 一次保存两半的三种结局词（`SKIPPED` = 这一半本来就不用写）。
SAVED, CONFLICT, FAILED, SKIPPED = "saved", "conflict", "failed", "skipped"
#: 两半各自的用户可读名（状态行里必须说清是哪一半没写进去）。
SCHOOL_LABEL = "鱼群配置"
CHILDREN_LABEL = settings_copy.FISH_CHILDREN_TITLE

# 构造期是否把「凭据状态」的读取推迟到页面显示之后。
#
# 读状态要碰系统钥匙串（`SecretStore` → 惰性 ``import keyring``，Windows 上连带
# win32ctypes）。这一页的开窗第一屏不该为它等一段导入，而这几行状态只是"这只角色到底能不能
# 用"的展示细节，晚一拍补齐没有任何功能影响。
#
# 宿主那条路（`settings_host._attach_fish_page`）用 :func:`build_deferred_widget` 构造，
# 然后在 `AiSettingsWindow.showEvent` / 切回这一页时调
# :meth:`FishSettingsWidget.refresh_credentials_after_show` 补读；直接
# ``FishSettingsWidget(...)``（测试、其它入口）默认 False，行为与改动前一致：构造完就有
# 一份真实状态。与 `pet/voice/chime_settings.py` 是同一套做法，不另造第二套。
_DEFER_CREDENTIAL_STATES = False


def set_defer_credential_states(defer: bool) -> None:
    """打开/关闭构造期的凭据状态延迟读取（见 ``_DEFER_CREDENTIAL_STATES``）。"""
    global _DEFER_CREDENTIAL_STATES
    _DEFER_CREDENTIAL_STATES = bool(defer)


def _default_credential_checker(document) -> dict[str, str]:
    """生产默认的凭据状态来源：与 Harness 起进程时**同一条**判断（`SecretStore` → 状态词）。

    没有第二套凭据存储，也没有第二条"什么算有 key"的规则：`harness_session` 那边为角色
    child 注入环境变量时用的是同一份读法，所以"设置页说缺密钥"与"spawn 被拒"不会各说一套。
    """
    from .harness_session import connection_credential_states

    return connection_credential_states(document)


def build_deferred_widget(client, *, on_saved: Callable[[], None] | None = None,
                          parent: QWidget | None = None,
                          credential_checker: Callable[[Mapping[str, Any]],
                                                       Mapping[str, str]] | None = None,
                          on_fix: Callable[[str, str, str], Any] | None = None,
                          ) -> "FishSettingsWidget":
    """构造鱼群页，并把凭据状态那一次读取推迟到页面显示之后（宿主用这一条）。"""
    set_defer_credential_states(True)
    try:
        return FishSettingsWidget(client, on_saved=on_saved, parent=parent,
                                  credential_checker=credential_checker, on_fix=on_fix)
    finally:
        set_defer_credential_states(False)


def _role_object(suffix: str, role_id: str) -> str:
    """一行里控件的 objectName（roleId 里的 `:` 换成 `-`，它本来就不是合法样式名）。"""
    return f"ai-settings-fish-{suffix}-{role_id.replace(':', '-')}"


def _unique_role_id(existing: set[str]) -> str:
    """给新加的自定义角色一个**唯一下标**（`custom-1`、`custom-2`…）。

    `roleId` 是主脑 spawn 时选人的机器键，不该让用户手填：界面只负责不重复。
    """
    index = 1
    while f"custom-{index}" in existing:
        index += 1
    return f"custom-{index}"


#: 状态词 → 它该用的那支色。规矩写在 `theme.py` 的「用色规矩」那一节，这里只落地：
#:
#: * **绿**（`theme.SUCCESS`）= 这一格**现在是好的**：`可用`；
#: * **红**（`theme.INLINE_FAILURE`）= **真的坏了**：`缺密钥`——这只角色现在派不出去；
#: * **赭**（`theme.INLINE_WARNING`）= 需要留意但没坏：`没声明上下文/输出`，补一次就能用；
#: * **墨**（其余 + 不在表里的）= 不适用 / 不确定：`已停用` 是用户自己的选择、
#:   `还没有选模型` 是还没配、`密钥未知` 是我们这次没读出来——它们**都不是故障**，
#:   染红等于把"没配"说成"坏了"。`模型不在目录里` 同理：产品不替用户下"坏了"的判断。
_STATE_COLOURS = {
    fish_catalog.STATE_READY: theme.SUCCESS,
    fish_catalog.STATE_MISSING_KEY: theme.INLINE_FAILURE,
    fish_catalog.STATE_MISSING_LIMITS: theme.INLINE_WARNING,
}
#: 没有专属色的状态一律用这支墨（与行标题同档，比 12px 说明的 `INK_3` 更实一档：
#: 它是这一行的**事实**，不是补充说明）。
_STATE_INK = theme.INK


def _state_span(word: str, colour: str) -> str:
    """把一个状态词包成带色的 `<span>`（富文本是 `QLabel` 唯一的局部着色手段）。"""
    return f'<span style="color:{colour}">{html.escape(str(word))}</span>'


class RoleRow:
    """一条角色行：名字、职责、模型下拉、启用开关、说明与事实（披露区）。

    它不是 `QWidget`：几何归 `SettingsRow`，这里只持有控件与"这一行现在是什么"，于是
    `page.role_rows` 读起来就是一份可断言的快照。
    """

    def __init__(self, owner: "FishSettingsWidget", role: Mapping[str, Any],
                 view: fish_catalog.FishRoleView) -> None:
        self._owner = owner
        self.role_id = str(role.get("roleId") or "")
        self.kind = str(role.get("kind") or fish_catalog.KIND_CUSTOM)
        self._view = view
        #: 这条角色连接**有没有可用的密钥**（`fish_catalog.CREDENTIAL_*`）。由页面读一次后
        #: 填；默认"未知"——没读过就不许冒充可用（F2 Task 3 复审那条的正面）。
        self.credential = fish_catalog.CREDENTIAL_UNKNOWN

        self.model_combo = SettingsCombo()
        self.model_combo.setObjectName(_role_object("model", self.role_id))
        # `SettingsCombo` 出厂是 `Ignored` 横向策略（别让最长候选决定列宽）。放进
        # "下拉 stretch=1 + 开关 stretch=0"这一行里，`Ignored` 会被压到 **0 宽**——实测
        # 整个下拉消失（`settings_sections.WebSearchSettings` 踩过同一处，注释在那儿）。
        # 换成 `Fixed` 之后布局按 sizeHint 给宽（仍受短控件 280 上限约束）。
        self.model_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.enabled_switch = SettingsToggle()
        self.enabled_switch.setObjectName(_role_object("enabled", self.role_id))
        self.enabled_switch.setChecked(bool(role.get("enabled", True)))

        controls = QWidget()
        # `Expanding` = 「整宽控件」：`SettingsRow` 据此把这一行放到标题与说明**下面**，
        # 说明因此独享整行宽度（不折成两行），窄窗也不会把下拉挤没。
        controls.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        controls_row = QHBoxLayout(controls)
        controls_row.setContentsMargins(0, 0, 0, 0)
        controls_row.setSpacing(8)
        # 左对齐 + 右对齐各就各位：`Fixed` 策略的下拉在更大的格子里会被**居中**，
        # 于是它比上面的标题多缩进一截（实测 592 vs 490），看起来像两列错位。
        controls_row.addWidget(self.model_combo, 0, Qt.AlignmentFlag.AlignLeft)
        # 「下一步」动作（2026-11-23）：缺密钥 / 没声明额度时，右边那句"去模型页补"从**文字**
        # 变成**按钮**。产品已经算出缺哪把密钥、属于哪条连接，最后三步不该让用户自己找。
        # 没有宿主可跳（单独构造 / 用例）时它不出现——不摆一颗按了没反应的按钮。
        self.fix_button = QPushButton("", controls)
        self.fix_button.setObjectName(_role_object("fix", self.role_id))
        self.fix_button.setAutoDefault(False)
        self.fix_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fix_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.fix_button.clicked.connect(self._on_fix_clicked)
        self.fix_button.hide()
        controls_row.addWidget(self.fix_button, 0, Qt.AlignmentFlag.AlignLeft)
        controls_row.addStretch(1)
        controls_row.addWidget(self.enabled_switch, 0, Qt.AlignmentFlag.AlignRight)

        # 披露区：名字 / 说明 / 价格 / 实测。设计 §4.2 要这些事实可查，Task 3 又要求
        # 「不把高级事实默认展开」——所以它们在这一层，一眼可开、不占常态版面。
        holder = QWidget()
        holder_column = column(holder, spacing=8)
        self.name_edit = SettingsLineEdit()
        self.name_edit.setObjectName(_role_object("name", self.role_id))
        self.name_edit.setText(str(role.get("name") or ""))
        field(holder_column, settings_copy.FISH_ROLE_NAME_TITLE, self.name_edit,
              buddy=self.name_edit, help_text=settings_copy.FISH_ROLE_NAME_DESC)
        self.instructions_edit = SettingsLineEdit()
        self.instructions_edit.setObjectName(_role_object("instructions", self.role_id))
        self.instructions_edit.setText(str(role.get("instructions") or ""))
        field(holder_column, settings_copy.FISH_ROLE_INSTRUCTIONS_TITLE, self.instructions_edit,
              buddy=self.instructions_edit,
              help_text=settings_copy.FISH_ROLE_INSTRUCTIONS_DESC)
        #: 能力与窗口（P2 #7）：从默认行搬下来的那一串事实，原样留在这里。
        self.facts_label = QLabel(self._facts_line(view))
        self.facts_label.setObjectName(_role_object("facts", self.role_id))
        self.facts_label.setWordWrap(True)
        self.facts_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                       QSizePolicy.Policy.Preferred)
        holder_column.addWidget(self.facts_label)
        self.price_label = QLabel(self._priced_line(view))
        self.price_label.setObjectName(_role_object("price", self.role_id))
        self.evaluation_label = QLabel(self._evaluated_line(view))
        self.evaluation_label.setObjectName(_role_object("evaluation", self.role_id))
        for label in (self.price_label, self.evaluation_label):
            label.setWordWrap(True)
            # 折行 + `Ignored` 横向策略：宽度由行给，高度按字体度量长。只开 `wordWrap`
            # 不够——布局会给它单行高（实测 sizeHint 54 / 实际 26，第二行被裁掉），
            # 而价格与实测正是"读全了一句话才算数"的两行。
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        holder_column.addWidget(self.price_label)
        holder_column.addWidget(self.evaluation_label)

        self.row = SettingsRow(self._display_name(), self._description(),
                               control=controls, detail=holder)
        self.row.setObjectName(_role_object("row", self.role_id))
        self.widget = self.row
        self._sync_accessible()
        # 首屏也要上色：`SettingsRow` 拿到的是纯文本，这里换成带色的上屏形态（同一句话，
        # 只是状态词那一格包了 span）。
        self._sync_description()

        self.name_edit.textChanged.connect(self._on_name_changed)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.enabled_switch.clicked.connect(self._on_edited)
        self.instructions_edit.textChanged.connect(self._on_edited)

    # ---- 读 ---------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.name_edit.text().strip()

    @property
    def instructions(self) -> str:
        return self.instructions_edit.text().strip()

    @property
    def enabled(self) -> bool:
        return bool(self.enabled_switch.isChecked())

    def _display_name(self) -> str:
        return self.name or self.role_id

    def selected_pair(self) -> tuple[str, str] | None:
        """下拉当前选中的 `(connectionId, modelId)`；「未选模型」返回 None。"""
        data = self.model_combo.currentData()
        if not data:
            return None
        return tuple(data)  # type: ignore[return-value]

    def facts_text(self) -> str:
        return self._view.facts_text

    @staticmethod
    def _priced_line(view: fish_catalog.FishRoleView) -> str:
        """披露区那一行。

        有价目就带前缀（"价格：输入 2 / 输出 8 …"），没有就**原样**给那句未知
        （"未设置价格（不知道这个模型多少钱）"）——前缀 + "未设置价格"会把同一个词
        说两遍，而未知那句本来就自成一句。
        """
        if view.pricing is None:
            return view.pricing_text
        return f"{settings_copy.FISH_ROLE_PRICE_TITLE}：{view.pricing_text}"

    @staticmethod
    def _evaluated_line(view: fish_catalog.FishRoleView) -> str:
        if view.evaluation is None:
            return view.evaluation_text
        return f"{settings_copy.FISH_ROLE_EVALUATION_TITLE}：{view.evaluation_text}"

    def pricing_text(self) -> str:
        """价格那句**原文**（不含前缀；"未知"那两句由 `fish_catalog` 给）。"""
        return self._view.pricing_text

    def evaluation_text(self) -> str:
        return self._view.evaluation_text

    def summary_text(self) -> str:
        """屏上这一行的三段事实（状态/能力 + 价格 + 实测），供用例与自审读。"""
        return (f"{self.row.desc_label.text()} · {self.price_label.text()}"
                f" · {self.evaluation_label.text()}")

    def _state_word(self) -> tuple[str, str]:
        """这一行此刻的 `(状态词, 它该用的颜色)`——两样都从**同一个** `merged_state()` 派生。"""
        state = self.merged_state()
        return (settings_copy.FISH_STATE_LABELS.get(state, state),
                _STATE_COLOURS.get(state, _STATE_INK))

    def _description(self, *, rich: bool = False) -> str:
        """一行里那句：职责 · 状态 · 能力事实（缺密钥时再补一句"去哪儿补"）。

        模型 id 不在这里出现（下拉里已经写着它）；状态用**短词**
        （`FISH_STATE_LABELS`），长句（"去模型页选一个"、缺哪个引用）留给披露区，
        免得每一行都折成两行。

        例外是**缺密钥**：它不是"补充信息"，是"这只角色现在跑不了"，所以那句行动指令
        跟着状态词一起出现在这一行（不藏在披露区里等一次点击）。它只点名连接的身份
        （显示名），没有凭据条目、更没有 key 的值。

        ``rich=True`` 是这句的**上屏形态**：只有状态词那一格包成带色的 `<span>`
        （规矩见 `_STATE_COLOURS`），职责、行动指令、价格一个字都不染色——状态是这一行
        唯一的事实色，整句染色等于把"去哪儿补"也读成报警。纯文本形态仍给读屏、
        `summary_text()` 与 `SettingsRow.description_text` 用。
        """
        duty = settings_copy.FISH_DUTY_LABELS.get(self.kind, self.kind)
        word, colour = self._state_word()
        label = _state_span(word, colour) if rich else word
        # 默认行只说"这只鱼是什么、现在能不能用"（P2 #7）：能力那一串（上下文/输出/图片/
        # 工具/思考）搬进披露区，事实一条不少、未知仍是未知。
        line = f"{duty} · {label}"
        # 有按钮时不再重复同一句去处（2026-11-23）：句子把"点模型页 → 找连接 → 滚到密钥格"
        # 三步交给用户，而按钮把这三步都办完了；两样同时摆出来只是同一句话说两遍。
        hint = "" if self._fix_available() else self.credential_hint()
        # 提示那一行是纯文本（不染色），所以它照原样拼——富文本里的 `&`/`<` 只在
        # 状态词那一格会出问题，那一格已经 `html.escape` 过了。
        return f"{line}\n{hint}" if hint else line

    def _fix_available(self) -> bool:
        """这一行此刻有没有那枚「下一步」（状态对准了、而且宿主能跳）。"""
        return (bool(self.FIX_TEXTS.get(self.merged_state()))
                and callable(self._owner.fix_host()))

    def _facts_line(self, view) -> str:
        """披露区那一行：标题 + 这一行**原样**的能力事实（`facts_text` 仍是唯一出处）。"""
        return f"{settings_copy.FISH_ROLE_FACTS_TITLE}：{view.facts_text}"

    def detail_text(self) -> str:
        """披露区此刻的可读文本（用例与自审读它，不去猜控件层级）。"""
        return "\n".join(text for text in (
            self.facts_label.text(), self.price_label.text(), self.evaluation_label.text())
            if text)

    def merged_state(self) -> str:
        """目录状态 × 凭据状态 × 模型额度（合并只影响**屏上**那一个字，不改任何数据）。"""
        return fish_catalog.merged_state(
            self._view.state, self.credential,
            limits=fish_catalog.limits_declared(self._view.facts))

    def credential_hint(self) -> str:
        """缺密钥/未知时那一句（空串 = 不提示）。"""
        state = self.merged_state()
        if state == fish_catalog.STATE_MISSING_KEY:
            return settings_copy.FISH_CREDENTIAL_HINT.format(
                connection=self._owner.connection_label(self._view.connection_id))
        if state == fish_catalog.STATE_MISSING_LIMITS:
            return settings_copy.FISH_LIMITS_HINT.format(model=self._view.model_id or "这个模型")
        if state == fish_catalog.STATE_KEY_UNKNOWN:
            return settings_copy.FISH_CREDENTIAL_UNKNOWN
        return ""

    def refresh_credential(self) -> None:
        """凭据状态变了：重画这一行的状态词与提示（不动别的控件）。"""
        self.credential = self._owner.credential_state(self._view.connection_id)
        self._sync_description()

    def _sync_description(self) -> None:
        text = self._description()
        label = self.row.desc_label
        # 上屏用富文本（状态词那一格上色），读屏用**纯文本**——把 span 念一遍等于对读屏
        # 用户念 HTML。
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setText(self._description(rich=True))
        self.row.description_text = text
        # 读屏也要跟着走：状态变了而朗读的还是上一句，等于对读屏用户说了旧状态。
        self.row.setAccessibleDescription(text)
        self._sync_fix_button()

    #: 状态 → 那枚动作的文案（只有"缺东西、而且产品知道缺哪一样"的两档才给按钮）。
    FIX_TEXTS = {
        "missing_key": settings_copy.FISH_FIX_KEY,
        "missing_limits": settings_copy.FISH_FIX_LIMITS,
    }

    def _sync_fix_button(self) -> None:
        """按这一行**此刻**的状态摆/收那枚动作。

        为什么按钮比句子强：句子把"点模型页 → 找连接 → 滚到密钥格"三步交给用户，而这三步
        里每一步产品都有确定答案（连接 id、模型 id、缺的是哪一项）。按钮就是那个答案。
        """
        state = self.merged_state()
        text = self.FIX_TEXTS.get(state, "")
        host = self._owner.fix_host()
        wanted = bool(text) and callable(host)
        self.fix_button.setVisible(wanted)
        if not wanted:
            return
        self.fix_button.setText(text)
        connection = self._owner.connection_label(self._view.connection_id)
        message = (settings_copy.FISH_FIX_KEY_HINT.format(connection=connection)
                   if state == "missing_key"
                   else settings_copy.FISH_FIX_LIMITS_HINT.format(
                       model=self._view.model_id or "这个模型"))
        self.fix_button.setToolTip(message)
        self.fix_button.setAccessibleName(f"{text}（{message}）")

    def _on_fix_clicked(self) -> None:
        host = self._owner.fix_host()
        if not callable(host):
            return
        host(self._view.connection_id, self._view.model_id or "", self.merged_state())

    # ---- 写（只改界面，不写盘） -------------------------------------------
    def fill_models(self, options: list[tuple[tuple[str, str], str]]) -> None:
        """按当前文档重填模型下拉：第一项是「未选模型」，其余是连接 + 模型。"""
        blocked = self.model_combo.blockSignals(True)
        try:
            self.model_combo.clear()
            self.model_combo.addItem(settings_copy.FISH_MODEL_PLACEHOLDER, None)
            for pair, label in options:
                self.model_combo.addItem(label, pair)
            selected = self._view.model_ref
            wanted = None
            if selected is not None and selected.model_id:
                wanted = (selected.connection_id, selected.model_id)
            index = 0
            if wanted is not None:
                for position in range(self.model_combo.count()):
                    if tuple(self.model_combo.itemData(position) or ()) == wanted:
                        index = position
                        break
            self.model_combo.setCurrentIndex(index)
        finally:
            self.model_combo.blockSignals(blocked)

    def _sync_accessible(self) -> None:
        name = self._display_name()
        self.model_combo.setAccessibleName(f"{name} 用哪个模型")
        self.enabled_switch.setAccessibleName(f"启用 {name}")
        self.row.setAccessibleName(name)
        if self.row.disclosure is not None:
            self.row.disclosure.setAccessibleName(
                f"{name}：{settings_copy.FISH_ROLE_DETAIL}")

    def _on_name_changed(self, text: str) -> None:
        name = str(text or "").strip() or self.role_id
        self.row.title_label.setText(name)
        self._sync_accessible()
        self._on_edited()

    def pending_role(self) -> dict[str, Any]:
        """这一行**此刻**要写进文档的样子（保存前就是它）。"""
        return {
            "roleId": self.role_id,
            "name": self.name or self.role_id,
            "kind": self.kind,
            "modelRef": self._owner.ref_of(self),
            "enabled": self.enabled,
            "instructions": self.instructions,
        }

    def _on_model_changed(self, *_args) -> None:
        # 换了模型 = 换了"这个角色能做什么、多少钱、测过没有"，这三句当场重算：
        # 让用户先点保存才看见价格，等于把事实藏了一次点击。换到另一条连接时，那条连接
        # 有没有 key 也是当场要说的事（不能等保存完才说"缺密钥"）。
        self._view = fish_catalog.role_view(self._owner.document(), self.pending_role())
        self.credential = self._owner.credential_state(self._view.connection_id)
        self._sync_description()
        self.facts_label.setText(self._facts_line(self._view))
        self.price_label.setText(self._priced_line(self._view))
        self.evaluation_label.setText(self._evaluated_line(self._view))
        self._on_edited()

    def _on_edited(self, *_args) -> None:
        self._owner.mark_dirty()


class FishSettingsWidget(QObject):
    """鱼群这一页（`QObject` 持有三块：滚动区 / 页脚条 / 页签容器）。"""

    def __init__(self, client: Any, *, on_saved: Callable[[], None] | None = None,
                 parent: QWidget | None = None,
                 credential_checker: Callable[[Mapping[str, Any]], Mapping[str, str]]
                 | None = None,
                 on_fix: Callable[[str, str, str], Any] | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self._on_saved = on_saved
        #: 「去补密钥 / 补窗口」的落点（由设置宿主注入）。签名：
        #: ``(connection_id, model_id, state) -> Any``；只交事实，不把设置宿主搬进这一页。
        self._on_fix = on_fix
        self._loading = False
        self._dirty = False
        #: 冲突按 namespace 分开记（两份文档各有自己的 revision 与「以我的为准」）。
        self._conflicts: dict[str, Any] = {}
        self._draft = None
        self._document: dict[str, Any] = {}
        self._protocols: dict[tuple[str, str], str] = {}
        #: 第二份文档（`harness.execution`）：草稿 + 基线 + 读失败原因。
        self._draft_execution = None
        self._execution_document: dict[str, Any] = {}
        self._children_error = ""
        self._children_detail = ""
        #: 仍然成立的诊断：槽位 → (一句人话, 技术原文)。三个槽位各有各的生命周期
        #: （复审第三轮 #4）：`load`（读鱼群配置）/ `children`（读并行上限）/ `save`（保存）。
        #: 一条保存成功**只**清 `save`，不能把仍然成立的读取诊断一起清掉；反过来也一样。
        self._diagnostics: dict[str, tuple[str, str]] = {}
        self.role_rows: list[RoleRow] = []
        # ---- 凭据状态（"这只角色到底能不能用"的第二半事实）
        #: 默认走真实 `SecretStore`（经 `harness_session`，与起进程那次读同一条判断）；
        #: 测试与离线渲染可以注入一份替身，生产没有第二条凭据存储。
        self._credential_checker = credential_checker or _default_credential_checker
        self._credential_states: dict[str, str] = {}
        self._credential_read_done = False
        self._credential_refresh_scheduled = False
        #: 这一次构造要不要把读取推迟（见模块级 `_DEFER_CREDENTIAL_STATES`）。
        self._credentials_deferred = _DEFER_CREDENTIAL_STATES

        # ---- 组 1「鱼群」：开关 + 并行子任务上限（后者住在另一份文档里）
        self.school_switch = SettingsToggle()
        self.school_switch.setObjectName(SCHOOL_OBJECT)
        self.school_switch.setAccessibleName(settings_copy.FISH_SCHOOL_TITLE)
        self.school_switch.clicked.connect(lambda _checked=False: self.mark_dirty())
        self.school_row = SettingsRow(settings_copy.FISH_SCHOOL_TITLE,
                                      settings_copy.FISH_SCHOOL_DESC,
                                      control=self.school_switch)
        self.children_combo = SettingsCombo()
        self.children_combo.setObjectName(CHILDREN_OBJECT)
        self.children_combo.setAccessibleName(settings_copy.FISH_CHILDREN_TITLE)
        # 与 `execution_page` 那枚行内下拉同一条理由：`short_control` 让出的 `Ignored`
        # 横向策略在行结构里会被压成 0 宽（控件在、字一个像素都不画），这一格要的是
        # "按最长项算出的固定宽"。
        self.children_combo.setSizePolicy(QSizePolicy.Policy.Fixed,
                                         QSizePolicy.Policy.Fixed)
        self.children_combo.currentIndexChanged.connect(
            lambda _index=0: self.mark_dirty())
        self.children_row = SettingsRow(settings_copy.FISH_CHILDREN_TITLE,
                                        settings_copy.FISH_CHILDREN_DESC,
                                        control=self.children_combo)
        self.school_group = SettingsGroup(settings_copy.FISH_GROUP_SCHOOL,
                                          (self.school_row, self.children_row))

        # ---- 组 2「角色」的尾巴：一行「添加角色」（角色行本身按文档重建）
        self.add_button = QPushButton(settings_copy.FISH_ADD_ACTION)
        self.add_button.setObjectName(ADD_OBJECT)
        self.add_button.setAutoDefault(False)
        self.add_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_button.clicked.connect(self._on_add_role)
        self.add_row = SettingsRow(settings_copy.FISH_ADD_TITLE,
                                   settings_copy.FISH_ADD_DESC,
                                   action=self.add_button)

        # ---- 页脚：未保存标记 + 状态行 + 「以我的为准」 + 「保存」（重建时复用）
        self.toolbar = QWidget()
        self.toolbar.setObjectName(FOOTER_OBJECT)
        foot = column(self.toolbar, spacing=8)
        self.unsaved_mark = QLabel(settings_copy.FISH_UNSAVED, self.toolbar)
        self.unsaved_mark.setObjectName("ai-settings-unsaved")
        self.unsaved_mark.setWordWrap(True)
        self.unsaved_mark.hide()
        self.status = QLabel("", self.toolbar)
        self.status.setObjectName("ai-settings-status")
        self.status.setWordWrap(True)
        self.status.hide()
        self.rebase_button = QPushButton(REBASE_TEXT, self.toolbar)
        self.rebase_button.setObjectName(REBASE_OBJECT)
        self.rebase_button.setAutoDefault(False)
        self.rebase_button.clicked.connect(self._on_rebase_and_save)
        self.rebase_button.hide()
        #: 「撤销改动」：草稿的唯一丢弃入口（悬停/焦点才不是唯一的发现路径——它随草稿出现，
        #: 与「有未保存的改动」同一时刻进出，所以用户在页脚一眼能看见两条出路）。
        self.discard_button = QPushButton(settings_copy.FISH_DISCARD, self.toolbar)
        self.discard_button.setObjectName(DISCARD_OBJECT)
        self.discard_button.setAutoDefault(False)
        self.discard_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.discard_button.setToolTip(settings_copy.FISH_DISCARD_HINT)
        self.discard_button.clicked.connect(lambda: self.discard_draft())
        self.discard_button.hide()
        self.save_button = QPushButton(settings_copy.SAVE, self.toolbar)
        self.save_button.setObjectName(SAVE_OBJECT)
        self.save_button.setAutoDefault(False)
        self.save_button.clicked.connect(lambda: self.save())
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        buttons.addWidget(self.rebase_button)
        buttons.addWidget(self.discard_button)
        buttons.addWidget(self.save_button)
        foot.addWidget(self.unsaved_mark)
        foot.addWidget(self.status)
        foot.addLayout(buttons)

        self.scroll = settings_scroll(parent, name=SCROLL_OBJECT)
        self.tab = QWidget(parent)
        self.tab.setObjectName(TAB_OBJECT)
        self._shell = column(self.tab, spacing=0)
        self._shell.addWidget(self.scroll, 1)
        self.footer: PinnedFooterBar | None = None
        self.page_view: SettingsPage | None = None
        #: 测试与宿主都读 `widget`（与记忆页同一个名字）。
        self.widget = self.scroll

        self.reload()

    # ------------------------------------------------------------------ 读
    def reload(self, *, keep_children: bool = False, force: bool = True) -> None:
        """从**已提交文档**重读一遍（切回这一页、外部保存之后都会走这里）。

        `keep_children=True`：只重读鱼群那一份（`harness.connections`），**不碰**执行那一份的
        草稿与用户刚选的上限。保存时"鱼群成了、上限没成"走这一条——重读是为了让成功的那一半
        与已提交文档一致，不是为了把失败那一半的草稿按旧的已提交值填回去（那正是"用户刚选的
        3 被改回原值"的那条缺陷）。

        `force=False`（2026-11-23，草稿归属）：有草稿就**只刷新事实、不动控件**。切分类回来
        走的是 `refresh_if_clean()`；`force=True` 只留给"保存成功之后"与"用户自己按了撤销"。
        草稿归控件所有是面板级规则（`panel.open_settings` 的同一句话），这一页此前是唯一例外。
        """
        if self._dirty and not force:
            # 事实可以变（别处补了密钥 / 改了模型目录），草稿不能动。
            self._refresh_credentials_after_reload()
            return
        self._loading = True
        try:
            try:
                draft = self.client.load(PAGE_MODELS)
            except Exception as exc:  # noqa: BLE001 - 读不到就照实说，不装成空配置
                # 屏上人话 + 可继续动作；异常类名与系统原文只进日志与悬停（复审 #4 的那条通路）。
                log.warning("读不到鱼群配置（%s）", PAGE_MODELS, exc_info=True)
                said = human_error.for_config(exc, hint="切到别的页再回来会重读")
                self._set_diagnosis("load", said, human_error.detail(exc))
                self._show_status(said, tone="fail")
                return
            self._clear_diagnosis("load")
            self._draft = draft
            self._document = copy.deepcopy(dict(draft.document or {}))
            self._protocols = self._protocol_index()
            self.school_switch.setChecked(fish_catalog.school_enabled(self._document))
            if not keep_children:
                self._load_children()
            self._rebuild_page(self._role_entries())
            self._refresh_credentials_after_reload()
            self._forget_conflict()
            self._set_dirty(False)
        finally:
            self._loading = False
        if self._children_error and not keep_children:
            # `_children_error` 就是一句人话（下面 `_load_children` 用 `human_error` 生成），
            # 直接上屏；再拼一层"读不到X："会变成"读不到X：读不到设置…"两句同义。
            self._show_status(self._children_error, tone="warn")

    # ------------------------------------------------------------ 草稿归属
    def has_unsaved_draft(self) -> bool:
        """这一页此刻有没有没保存的改动（宿主与用例读它，不读私有位）。"""
        return bool(self._dirty)

    def refresh_if_clean(self) -> None:
        """切回这一页时走这里：干净就重读，有草稿就只刷新事实。

        为什么不是一律重读：这一页的草稿住在控件里（开关 / 每个角色的启停·模型·说明 /
        并行上限），`reload()` 会按已提交文档把它们**全部**重建——用户的改动连同
        「有未保存的改动」那行字一起消失，等于替用户按了撤销还不告诉他。
        """
        self.reload(force=False)

    def discard_draft(self) -> None:
        """用户**自己**按的撤销：丢掉草稿、回到已提交值。这是唯一的丢弃入口。"""
        self.reload(force=True)
        self._conflicts = {}
        self.rebase_button.setVisible(False)
        self._show_status(settings_copy.FISH_DISCARDED, tone="ok")

    # ----------------------------------- 并行子任务上限（第二份文档、第二次 CAS）
    def _load_children(self) -> None:
        """读 `harness.execution` 里的 `taskChildren`（读不到就如实说读不到）。"""
        self._children_error = ""
        #: 与那句人话配对的**技术原文**（只进 tooltip / 日志，不上状态行）。
        self._children_detail = ""
        self._draft_execution = None
        self._execution_document = {}
        try:
            draft = self.client.load(PAGE_EXECUTION)
        except Exception as exc:  # noqa: BLE001 - 读不到 = 不知道当前值，不是"没设"
            # 用户读到的是人话（2026-11-23）：改前这里存的是 `str(exc)`，屏上就成了
            # "读不到并行子任务：ConnectionRefusedError: [WinError 10061] …"。原文仍在
            # 日志里（下一行），排查不受影响。
            log.warning("读不到 harness.execution（并行子任务上限）", exc_info=True)
            self._children_error = human_error.for_config(
                exc, hint=f"「{CHILDREN_LABEL}」这一格暂时读不到，点「保存」会再试一次")
            self._children_detail = human_error.detail(exc)
            self._set_diagnosis("children", self._children_error, self._children_detail)
            draft = None
        if draft is not None:
            self._clear_diagnosis("children")
            self._draft_execution = draft
            self._execution_document = copy.deepcopy(dict(draft.document or {}))
        self.fill_children()

    def stated_children(self):
        """文档里此刻写着的那个数（没有这个键 ⇒ `None`，与 0 是两件事）。"""
        value = self._execution_document.get("taskChildren")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def fill_children(self) -> None:
        """按文档里的真实值重填下拉；读不到执行文档时只留一格"跟随默认"（不可改）。"""
        combo = self.children_combo
        blocked = combo.blockSignals(True)
        try:
            combo.clear()
            stored = self.stated_children()
            combo.addItem(settings_copy.FISH_CHILDREN_DEFAULT, None)
            for count in CHILDREN_RANGE:
                combo.addItem(str(count), count)
            if stored is not None and stored not in CHILDREN_RANGE:
                # 0（"不要子任务"）等文档里已有的值原样显示，不替用户改回 1。
                combo.addItem(settings_copy.FISH_CHILDREN_OFF
                              if stored == 0 else str(stored), stored)
            for index in range(combo.count()):
                if combo.itemData(index) == stored:
                    combo.setCurrentIndex(index)
                    break
        finally:
            combo.blockSignals(blocked)
        combo.setEnabled(not self._children_error)
        combo.setToolTip(self._children_error or settings_copy.FISH_CHILDREN_DESC)

    def children_value(self):
        """这一次要写的 `taskChildren`：`None` = 跟随默认（把这个键从文档里去掉）。

        文档原本没有这个键、用户也没动过它 ⇒ :data:`UNCHANGED`（这一次不写执行文档）。
        """
        index = self.children_combo.currentIndex()
        if index < 0:
            return UNCHANGED
        value = self.children_combo.itemData(index)
        if value == self.stated_children():
            return UNCHANGED
        return value

    # ------------------------------------------------------- 凭据状态（能不能用）
    def _refresh_credentials_after_reload(self) -> None:
        """重读文档之后：按**这一次**是哪种构造决定读不读钥匙串。

        * 直接构造（测试 / 其它入口）：与改动前一致，立刻读一次；
        * 宿主构造（`:func:`build_deferred_widget`）且还没读过：先按「未知」画，排一拍再读
          ——开窗不为一段 ``import keyring`` 等；
        * 已经读过了（保存后 / 切回这一页）：直接读。这里是一次明确动作之后的刷新，
          不是开窗第一屏。
        """
        if self._credentials_deferred and not self._credential_read_done:
            self._render_credential_states()
            self.refresh_credentials_after_show()
            return
        self._read_credential_states()

    def refresh_credentials_after_show(self) -> None:
        """页面显示后补读一次凭据状态（构造期推迟的那一次）。

        用零延迟定时器而不是同步调用（与 `pet/voice/chime_settings.py` 同一套理由）：
        在 ``showEvent`` 里同步读钥匙串，等于把那段导入又压回开屏那一刻。只排一次——
        ``showEvent`` 与"切回这一页"都可能反复触发，而状态读一次就够。
        定时器带 `self.widget` 作 context：控件在回调前被销毁时回调自动作废。
        """
        if self._credential_refresh_scheduled:
            return
        self._credential_refresh_scheduled = True
        QTimer.singleShot(0, self.widget, self._read_credential_states)

    def _read_credential_states(self) -> None:
        """读一次凭据状态；**读不出来就按未知**（不装成可用、也不说成缺）。"""
        try:
            states = dict(self._credential_checker(self._document) or {})
        except Exception:  # noqa: BLE001 - 读失败 = 未知，页面不因为一次读失败而打不开
            log.warning("读不到连接凭据状态，鱼群页按「未知」显示（不冒充可用）")
            states = {}
        self._credential_states = states
        self._credential_read_done = True
        self._render_credential_states()

    def _render_credential_states(self) -> None:
        for row in self.role_rows:
            row.refresh_credential()

    def set_credential_checker(self, checker) -> None:
        """换一份凭据状态来源并立刻重读（测试与离线渲染用；生产不调用这一层）。

        ``checker(None)`` 传一个返回 ``{connectionId: 状态词}`` 的可调用对象。生产默认
        （`_default_credential_checker`）走真实 `SecretStore`，这里只是让"没有系统钥匙串
        的离屏渲染"能拍出**两种状态都在**的证据图，而不是一片「密钥未知」。
        """
        self._credential_checker = checker or _default_credential_checker
        self._read_credential_states()

    def credential_state(self, connection_id: str) -> str:
        """一条连接的凭据状态（没读过 / 不认识 = 未知）。"""
        return self._credential_states.get(str(connection_id or ""),
                                           fish_catalog.CREDENTIAL_UNKNOWN)

    def connection_label(self, connection_id: str) -> str:
        """连接的**显示名**（给"去哪儿补密钥"那句用；没有 label 就退回 id）。"""
        wanted = str(connection_id or "")
        for connection in self._document.get("connections") or []:
            if (isinstance(connection, Mapping)
                    and str(connection.get("connectionId") or "") == wanted):
                return str(connection.get("label") or wanted)
        return wanted

    def _protocol_index(self) -> dict[tuple[str, str], str]:
        index: dict[tuple[str, str], str] = {}
        for connection in self._document.get("connections") or []:
            if not isinstance(connection, Mapping):
                continue
            connection_id = str(connection.get("connectionId") or "")
            protocol = str(connection.get("protocol") or "")
            for model in connection.get("models") or []:
                if not isinstance(model, Mapping):
                    continue
                model_id = str(model.get("id") or "")
                if connection_id and model_id:
                    index[(connection_id, model_id)] = protocol
        return index

    def _model_options(self) -> list[tuple[tuple[str, str], str]]:
        """下拉项：`(连接, 模型) → "连接名 · 模型"`。读的是**这一份文档**，不联网。"""
        options: list[tuple[tuple[str, str], str]] = []
        for connection in self._document.get("connections") or []:
            if not isinstance(connection, Mapping):
                continue
            connection_id = str(connection.get("connectionId") or "")
            label = str(connection.get("label") or connection_id)
            for model in connection.get("models") or []:
                if not isinstance(model, Mapping):
                    continue
                model_id = str(model.get("id") or "")
                if connection_id and model_id:
                    options.append(((connection_id, model_id), f"{label} · {model_id}"))
        return options

    def _role_entries(self) -> list[dict[str, Any]]:
        """文档里的角色；一个都没有时用四张内置**骨架**（只是这一屏，不写盘）。"""
        school = self._document.get("fishSchool")
        roles = school.get("roles") if isinstance(school, Mapping) else None
        if isinstance(roles, list) and roles:
            return [dict(role) for role in roles if isinstance(role, Mapping)]
        return [dict(role) for role in fish_catalog.default_roles()]

    # ------------------------------------------------------------------ 建页
    def _rebuild_page(self, roles: list[dict[str, Any]]) -> None:
        """按角色集合重建页面与页脚条（页脚里那三件控件复用，不重建）。"""
        options = self._model_options()
        self.role_rows = []
        widgets: list[QWidget] = []
        for role in roles:
            # 一条角色的判定（主脑跟主模型、悬空引用、事实/价格/实测）归 `fish_catalog`：
            # 这一页只画它，不另算一份"这一行现在是什么"。
            view = fish_catalog.role_view(self._document, role)
            row = RoleRow(self, role, view)
            row.fill_models(options)
            self.role_rows.append(row)
            widgets.append(row.widget)
        self.roles_group = SettingsGroup(settings_copy.FISH_GROUP_ROLES,
                                         (*widgets, self.add_row))
        page = SettingsPage((self.school_group, self.roles_group))
        page.setObjectName("ai-settings-fish-page")
        self.page_view = page
        self.scroll.setWidget(page)
        old = self.footer
        bar = PinnedFooterBar(self.toolbar, page=page, parent=self.tab)
        self._shell.addWidget(bar)
        self.footer = bar
        if old is not None:
            self._shell.removeWidget(old)
            old.setParent(None)
            old.deleteLater()

    # ------------------------------------------------------------------ 编辑
    def mark_dirty(self) -> None:
        if self._loading:
            return
        self._set_dirty(True)

    def _set_dirty(self, dirty: bool) -> None:
        self._dirty = bool(dirty)
        self.unsaved_mark.setVisible(self._dirty)
        # 有草稿才有"撤销改动"这件事：没有草稿时它是一颗按了没意义的按钮。
        self.discard_button.setVisible(self._dirty)

    def _entries_from_rows(self) -> list[dict[str, Any]]:
        return [
            {
                "roleId": row.role_id,
                "name": row.name or row.role_id,
                "kind": row.kind,
                "modelRef": self.ref_of(row),
                "enabled": row.enabled,
                "instructions": row.instructions,
            }
            for row in self.role_rows
        ]

    def _on_add_role(self) -> None:
        existing = {row.role_id for row in self.role_rows}
        entries = self._entries_from_rows()
        entries.append({
            "roleId": _unique_role_id(existing),
            "name": settings_copy.FISH_CUSTOM_NAME.format(n=len(existing) + 1),
            "kind": fish_catalog.KIND_CUSTOM,
            "modelRef": None,
            "enabled": True,
            "instructions": "",
        })
        # 行集合变了：新角色在 `fish_catalog` 里还没有视图（文档里还没有它），
        # 所以先把它当作"未配置"的一行建出来。
        self._loading = True
        try:
            self._rebuild_page(entries)
        finally:
            self._loading = False
        self.mark_dirty()

    def document(self) -> dict[str, Any]:
        """这一屏背后的已提交文档（只读；`RoleRow` 用它重算事实）。"""
        return self._document

    # ---------------------------------------------------------- 下一步动作
    def fix_host(self):
        """给 `RoleRow` 的那枚动作读的落点（没有宿主就是 `None`）。"""
        return self._on_fix


    def ref_of(self, row: RoleRow) -> dict[str, str] | None:
        pair = row.selected_pair()
        if pair is None:
            return None
        reference = {"connectionId": pair[0], "modelId": pair[1]}
        protocol = self._protocols.get(pair)
        if protocol:
            reference["protocol"] = protocol
        return reference

    # ------------------------------------------------------------------ 拼文档
    def compose(self) -> dict[str, Any]:
        """这一屏要写回去的整份文档（只改 `fishSchool` 与主脑那一次同步）。"""
        document = copy.deepcopy(self._document)
        roles = self._entries_from_rows()
        coordinator_ref = next(
            (role["modelRef"] for role in roles
             if role["kind"] == fish_catalog.KIND_COORDINATOR and role["modelRef"]),
            None,
        )
        # 主脑 = 主模型（设计 §4.1）：选了就两处一起写；留空表示"跟着主模型走"，
        # 这时**不动** `assistantModelRef`（那是模型页的地盘）。
        if coordinator_ref is not None:
            document["assistantModelRef"] = dict(coordinator_ref)
        document["fishSchool"] = {
            "enabled": bool(self.school_switch.isChecked()),
            "roles": roles,
        }
        return document

    # ------------------------------------------------------------------ 写
    def save(self) -> None:
        """保存：**两份文档、两次 CAS**，结局分两半如实说。

        为什么不是一次事务：`fishSchool` 在 `harness.connections`，`taskChildren` 在
        `harness.execution`——两个 namespace 各有 revision。只报"保存成功"会把另一半的
        冲突藏起来；只报失败又会让用户以为鱼群没存。所以这里先各存一次，再按两半各自的
        结局写一句"哪一半成了 / 哪一半没写进去、为什么"。
        """
        if self._draft is None:
            return
        self._clear_diagnosis("save")   # 新一轮保存只覆盖"保存"这一路诊断，不动读取那两路
        school = self._save_school()
        children = self._save_children()
        self._report_save(school, children)

    def _save_school(self):
        draft = self._draft
        draft.document = self.compose()
        try:
            result = self.client.save_with_receipt_retry(draft, attempts=2)
        except AiSettingsError as exc:
            # 它自己就是一句中文人话（"设置没有通过校验：…"），仍走同一个出口取句号与 hint
            said = human_error.text(exc, hint="按上面的说明改一处再保存")
            self._set_diagnosis("save", said, human_error.detail(exc))
            return FAILED, said
        except Exception as exc:  # noqa: BLE001 - 传输失败要说出来
            log.warning("鱼群那一半没保存进去", exc_info=True)
            said = human_error.for_config(exc, hint="点「保存」再试一次", saving=True)
            self._set_diagnosis("save", said, human_error.detail(exc))
            return FAILED, said
        if result.committed:
            return SAVED, result
        # 冲突：草稿留着（开关与每一行的选择都没回滚），旁边给"以我的为准"
        return CONFLICT, result

    def _save_children(self):
        """第二份文档：只有**用户真的改了**这个数才写（没设过就不写这个键）。"""
        value = self.children_value()
        if value is UNCHANGED:
            return SKIPPED, None
        draft = self._draft_execution
        if draft is None:
            return FAILED, f"读不到执行配置（{self._children_error or '没有草稿'}）"
        # 基底取**已提交的执行文档**：只动 `taskChildren` 一个键，其余键原样搬回。
        document = copy.deepcopy(dict(self._execution_document or {}))
        if value is None:
            document.pop("taskChildren", None)
        else:
            document["taskChildren"] = int(value)
        draft.document = document
        try:
            result = self.client.save_with_receipt_retry(draft, attempts=2)
        except AiSettingsError as exc:
            said = human_error.text(exc, hint="按上面的说明改一处再保存")
            self._set_diagnosis("save", said, human_error.detail(exc))
            return FAILED, said
        except Exception as exc:  # noqa: BLE001 - 传输失败要说出来
            log.warning("并行子任务上限没保存进去", exc_info=True)
            said = human_error.for_config(exc, hint="点「保存」再试一次", saving=True)
            self._set_diagnosis("save", said, human_error.detail(exc))
            return FAILED, said
        if result.committed:
            # 这一份的基线换成刚写进去的那份：紧接着再存一次不会变成"又写一遍同一个值"。
            self._execution_document = copy.deepcopy(document)
            return SAVED, result
        return CONFLICT, result

    def _report_save(self, school, children) -> None:
        """两半的结局上屏：成功那一半重读，失败/冲突那一半的草稿留着。

        重读的**范围**按另一半的结局决定：

        * 两半都干净（成功 / 本来就不用写）⇒ 整页重读；
        * 鱼群成了、执行那一半冲突或普通失败 ⇒ **只重读鱼群**（`keep_children=True`）：
          成功的这一半与已提交文档一致，而用户刚选的上限还在草稿里——整页重读会把它按旧的
          已提交值填回去，用户看到的"我选了 3"变成"1"，下一次保存还得重选一遍；
        * 鱼群自己没成（冲突/失败）⇒ 一次都不重读：鱼群那一半的草稿才是要保留的东西。
        """
        school_state, school_value = school
        children_state, children_value = children
        children_pending = children_state in (CONFLICT, FAILED)
        if school_state == SAVED:
            self.reload(keep_children=children_pending)
            if children_pending:
                # 上限那一半还没写进去：未保存标记要留着（下一次保存就是它的重试）。
                self._set_dirty(True)
        conflicts: dict[str, Any] = {}
        for namespace, state, value in (
                (PAGE_MODELS, school_state, school_value),
                (PAGE_EXECUTION, children_state, children_value)):
            if state == CONFLICT:
                conflicts[namespace] = value
        self._conflicts = conflicts
        self.rebase_button.setVisible(bool(conflicts))
        parts = [
            self._half_text(SCHOOL_LABEL, school_state, school_value),
            self._half_text(CHILDREN_LABEL, children_state, children_value),
        ]
        text = "；".join(part for part in parts if part)
        if not text:
            text = settings_copy.FISH_SAVED
        tone = "warn" if conflicts or children_state == FAILED else (
            "ok" if school_state == SAVED or children_state == SAVED else "fail")
        self._show_status(text, tone=tone)
        if callable(self._on_saved) and (school_state == SAVED or children_state == SAVED):
            self._on_saved()

    @staticmethod
    def _half_text(label: str, state: str, value) -> str:
        """一半的结局写成一句人话（成功带生效时机，冲突/失败带原因）。"""
        if state == SAVED:
            note = ACTIVATION_COPY.get(str(getattr(value, "activation", "")), "")
            return f"{label}{settings_copy.FISH_SAVED}" + (f" · {note}" if note else "")
        if state == CONFLICT:
            detail = ""
            difference = getattr(value, "difference_text", None)
            if callable(difference):
                detail = difference()
            return f"{label}没写进去：{detail or settings_copy.FISH_CONFLICT}"
        if state == FAILED:
            return f"{label}没保存：{value}"
        return ""

    def _on_rebase_and_save(self) -> None:
        """「以我的为准」：冲突的那份草稿重新长在赢家文档上，再存一次。

        为什么不直接再点保存：草稿基线是旧 revision，直接再存只会再冲突一次；而且这次
        要写的整份文档必须换成**赢家那份**，否则这一存会把别人刚写进去的改动抹掉。
        两份文档各自重基线（它们的 revision 不是同一个数）。
        """
        pending = dict(self._conflicts)
        if not pending:
            return
        for namespace, result in pending.items():
            draft = self._draft if namespace == PAGE_MODELS else self._draft_execution
            if draft is None:
                continue
            try:
                self.client.rebase_after_conflict(draft, result)
            except ValueError:
                continue
            document = copy.deepcopy(dict(result.current_document or {}))
            if namespace == PAGE_MODELS:
                self._document = document
                self._protocols = self._protocol_index()
            else:
                self._execution_document = document
        self._forget_conflict()
        self.save()

    def _forget_conflict(self) -> None:
        self._conflicts = {}
        self.rebase_button.hide()

    #: 诊断槽位 → tooltip 里的那一行抬头（原文仍是原文，只多一个"这是哪一路"）。
    _DIAGNOSIS_LABELS = {
        "load": "读鱼群配置",
        "children": "读并行子任务上限",
        "save": "保存",
    }

    def _set_diagnosis(self, slot: str, human: str, raw: str) -> None:
        """登记一条**仍然成立**的诊断（同一槽位后写的覆盖自己，不动别人的）。"""
        if not str(raw or "").strip():
            self._diagnostics.pop(slot, None)
        else:
            self._diagnostics[slot] = (str(human or ""), str(raw))
        self._sync_diagnosis()

    def _clear_diagnosis(self, slot: str) -> None:
        """撤掉自己那一条（别人的继续留着）。"""
        self._diagnostics.pop(slot, None)
        self._sync_diagnosis()

    def _sync_diagnosis(self) -> None:
        """把 tooltip 对齐到**此刻**仍然成立的诊断。

        为什么要在这里同步而不是等下一次 `_show_status`：诊断的清除（例如重读成功了）
        往往没有任何新的状态行句子，等下一次上屏就等于"清掉了但屏上还挂着旧原文"。
        """
        self.status.setToolTip(self._diagnosis_text())

    def _diagnosis_text(self) -> str:
        """tooltip 的全文：所有**此刻仍然成立**的原文，一行一条，带抬头。"""
        lines = []
        for slot, label in self._DIAGNOSIS_LABELS.items():
            entry = self._diagnostics.get(slot)
            if entry is None:
                continue
            lines.append(f"{label}：{entry[1]}")
        return "\n".join(lines)

    def _show_status(self, text: str, *, tone: str = "") -> None:
        """状态行那一句 + 悬停里的**全部仍然成立**的技术原文（2026-11-23 复审第三轮 #4）。

        屏上只放人话；`detail` 不是一个可以随手传进来的字符串——它由诊断槽位聚合而成，
        所以"保存成功"这种成功事件**不可能**顺手把读取失败的那条诊断清掉（改前正是那样：
        `save()` 开头清空 `_save_detail`，两次保存都成功时最后一句 `_show_status` 带空
        detail，把之前的 tooltip 一起抹了）。
        """
        self.status.setText(text)
        self._sync_diagnosis()
        self.status.setProperty("tone", tone)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        self.status.setVisible(bool(text))


__all__ = [
    "ADD_OBJECT",
    "CHILDREN_OBJECT",
    "DISCARD_OBJECT",
    "FOOTER_OBJECT",
    "FishSettingsWidget",
    "build_deferred_widget",
    "set_defer_credential_states",
    "PAGE_TITLE",
    "REBASE_OBJECT",
    "RoleRow",
    "SAVE_OBJECT",
    "SCROLL_OBJECT",
    "TAB_OBJECT",
]
