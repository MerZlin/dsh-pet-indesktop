# -*- coding: utf-8 -*-
"""「高级」页（设置页重构 B3，S6 补引擎分域与允许动手影响）：三组、九行、改完即写。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §1.5（三组与逐字
文案）、§2.3/§2.4（轮数上限与额外可读目录）、§2.5（#20–#28）、§2.6（#29–#36）、§5 B3；
S6：`ui-overhaul/DESIGN-DIRECTION.md`「高级、目录与迁移」。

这一页以前是"旧抽屉平铺"：五张卡 + 一层「更多」折叠 + 页脚「保存/撤销改动」+ 一整套草稿
机制。现在它是四页之一（左列「高级」），按用户目标分三组：

    执行引擎（能不能动手 + 开着的影响 / 写文件问不问 / 两个超时）
    工具（工具管理、旧引擎配方：两条一次性入口）
    诊断与数据（默认收起：内置引擎事实 / 旧引擎事实 / 两种引擎共用事实；
                旧引擎目录只在旧引擎下出现；迁移入口两种引擎都保留）

四条口径：

1. **行结构只有一套**：三组都用 `settings_rows.SettingsPage/SettingsGroup/SettingsRow`
   造；本页不 `card()`、不自己摆布局、不画分组线。原有逐字文案全部取自 `settings_copy`
   （四页逐字文案的唯一出处）；S6 新增的「开着的影响」与诊断分节标题因
   `settings_copy.py` 不在本批写集里，放在本模块顶部常量并保持无内部术语。
2. **没有保存按钮**（§1.0 第 4 条：偏好即时）。每改一个控件就当场写：成功发
   `settings_saved`（宿主那枚 `SaveNotice` 是唯一回执），失败写进页脚那一行且**不发**
   成功信号。
3. **写盘路径都是既有的**：普通键走 `settings_sections.save_local_values`
   （`config.set` + 落盘 + 失败回滚**写意图**）；写文件档位那条授权键走本模块既有的
   `_apply_write_trust`（先落盘、后生效 + 回滚不产生写意图）；MCP 超时走
   `mcp_settings.McpSettings.upsert`（`ToolTimingSettings` 那份）；额外可读目录走
   `extra_read_dirs.write_roots`（同一个 `save_local_values`）。**没有第二个写入者。**
4. **权限档位只在顶栏**（§1.0 第 5 条）：`chat_agent_exec_trust_mode` 那一行、页内确认条、
   「已生效：…」全部删除；`chat_agent_write_enabled` / `chat_agent_exec` 两枚开关也从
   用户面移除（§2.5 #21/#22）——键、默认值与运行时读侧一个字节都没动，它们的当前值在
   「诊断与数据」里以只读事实出现（`settings_diagnostics`）。

**兼容缝（不是死代码，谁在调都写着）**：`panel.py` 仍在调 `activate()`
（`:3015`）/ `sync_pending()`（`:3295`）/ `stash_pending()`（`:7465`）/ `is_dirty()`
（`:3544`）与模块级的 `has_stashed_draft()`（`:3548`），`settings_host.py` 仍在调
`use_inline_layout()`（`:220`）。除 `stash_pending()` 外是空实现（脏恒 False）；
`stash_pending()` 在关窗收口时把仍在排队/加载期的模型写盘连接交给存活控制器持有到
最后一笔，调用方因此一个字节都不用改；每个方法的 docstring 都写着"这是兼容 seam +
谁在调"，删的时候两处一起改。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import settings_diagnostics, theme
from .settings_copy import (
    ADVANCED_GROUP_DIAG,
    ADVANCED_GROUP_ENGINE,
    ADVANCED_GROUP_TOOLS,
    ADVANCED_MANAGE_ACTION,
    ADVANCED_MANAGE_DESC,
    ADVANCED_MANAGE_TITLE,
    ADVANCED_MIGRATION_ACTION,
    ADVANCED_MIGRATION_DESC,
    ADVANCED_MIGRATION_TITLE,
    ADVANCED_RECIPES_ACTION,
    ADVANCED_RECIPES_DESC,
    ADVANCED_RECIPES_TITLE,
    ADVANCED_TOOLS_GATE_DESC,
    ADVANCED_TOOLS_GATE_TITLE,
    ADVANCED_WRITE_ROOT_RESTART,
    ADVANCED_WRITE_ROOT_TITLE,
    ADVANCED_WRITE_TRUST_DESC,
    ADVANCED_WRITE_TRUST_TITLE,
)
from .settings_rows import (
    ROW_SEPARATOR_INSET,
    SettingsGroup,
    SettingsPage,
    SettingsRow,
    sync_height,
)
from .settings_visual import CONTENT_WIDTH
from .settings_sections import ToolTimingSettings, save_local_values
from .settings_visual import SettingsLineEdit, SettingsToggle

log = logging.getLogger(__name__)

#: 写文件授权档位键与它的三档取值（与 `pet/config.py::WRITE_TRUST_MODES` /
#: `pet/chat/exec_trust.py::WRITE_TRUST_MODES` 同值；`tests/test_write_trust_end_to_end.py`
#: 三处对账）。**出厂默认 `always`**（= 引入写授权之前的行为）。
#:
#: 词表（2026-11-23）：这三档问的是"**写文件**要不要先问你"，与执行档
#: （只读 / 工作区协作 / 完全开放）和审批档（每次问我 / 预先批准 / 一律拒绝）是三件事。
#: 改前第一档也叫「逐条确认」，与执行档的旧名字撞在同一个词上；现在三档都带"写/覆盖"，
#: 四个轴之间没有一个词重复（`tests/test_assistant_permission_vocabulary.py` 钉住）。
WRITE_TRUST_ROW_KEY = "chat_agent_write_trust_mode"
WRITE_TRUST_LABELS = ("每次写都问", "覆盖、移动才问", "都不问")
WRITE_TRUST_KEYS = ("confirm", "workspace", "always")
WRITE_TRUST_CHOICES = tuple(zip(WRITE_TRUST_KEYS, WRITE_TRUST_LABELS))

#: 审批三档的**短名**（值与 `pet-harness --approval` 逐字相同，见
#: `harness_session.approval_mode` 的白名单）。
APPROVAL_CHOICES = (
    ("ask", "每次问我"),
    ("allow", "预先批准"),
    ("deny", "一律拒绝"),
)

#: 能力清单的状态词表（F03）：只允许这四个值。
CAPABILITY_ENABLED = "启用"
CAPABILITY_DISABLED = "已关闭"
CAPABILITY_UNCONFIGURED = "未配置"
CAPABILITY_UNAVAILABLE = "不可用"
CAPABILITY_STATES = (
    CAPABILITY_ENABLED, CAPABILITY_DISABLED, CAPABILITY_UNCONFIGURED, CAPABILITY_UNAVAILABLE,
)
#: 清单行里"来源"那一截的前缀。
CAPABILITY_SOURCE_PREFIX = "来源："

#: 这一页造出来的那几枚控件在 ``rows`` 里的行键（既有 objectName 一律保留：测试、
#: 截图脚本与「点设置 → 迁移」那条线都按它们找）。2026-11-30 起 `assistant_harness_engine`
#: 不再有行（开关删除，读取保留），所以 `ROW_ENGINE` 也一起删了。
ROW_TOOLS_GATE = "chat_agent_tools"
#: 「现在应用」那枚按钮的字（唯一出处）。
APPLY_ENGINE_TEXT = "现在应用"
ROW_WRITE_TRUST = "chat_agent_write_trust_mode"
ROW_WRITE_ROOT = "chat_agent_write_root"
ROW_MANAGE = "assistant_ai_settings"
ROW_RECIPES = "chat_agent_exec_status"
ROW_MIGRATION = "assistant_migration_entry"

#: 诊断组里那块内容的 objectName（只读事实 + 写入目录 + 迁移入口都在里面）。
DIAGNOSTICS_OBJECT = "assistant-settings-diagnostics"

#: 高级页的引擎影响说明与诊断分节标题：先说开着能做什么、再点明两种引擎各自受什么约束
#: （权限档 / 旧写入目录与写授权）；原有逐字契约（`ADVANCED_TOOLS_GATE_DESC` 等）继续从
#: `settings_copy` 取。诊断组默认折叠，刷新/切引擎读回不改变折叠态。
TOOLS_IMPACT_COPY = (
    "开着时，助手可以读写文件、运行命令、建定时任务和读网页；"
    "能用到哪一步由当前引擎与权限档决定：内置引擎按审批档，旧引擎另看旧写入目录与写授权。"
)
DIAG_HEADING_BUILTIN = "内置引擎"
DIAG_HEADING_LEGACY = "旧引擎"
DIAG_HEADING_SHARED = "两种引擎共用"
DIAG_HEADING_DIRS = "旧引擎目录"


class WriteTrustPicker(QFrame):
    """写文件授权的**三态选择**（逐条确认 / 工作区内免确认 / 完全免确认）。

    为什么是分段按钮而不是下拉框：三档的后果差别很大（新建不问 vs 覆盖也不问），
    一次能把三档并排看见比藏进下拉更诚实；与工具轮数那组用同一套分段样式
    （`assistant-write-trust-seg`，见 `assistant_styles.qss`）。

    **它没有草稿态**：`clicked` 只在用户真点的时候发（`setChecked` 不发），页面据此
    当场写盘（`_on_write_trust_clicked` → `_apply_write_trust`）。`value()` 永远返回
    **配置里那一份**，不是按钮状态——回显读已落盘值，不把入参当结果。
    """

    #: 用户真点击某一档（载荷是档位名：`confirm` / `workspace` / `always`）
    chosen = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-write-trust")
        # 整宽控件行：三枚分段按钮并排已经要 258px，侧放在"说明列 + 16 + 控件列"里会把
        # 整个内容列的最小宽顶到 352（940 窗下正文只有 486 可用，实测会裁右边）。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # 函数级 import：`pet/assistant` 在打开助手时才被 import，这里为两个字符串常量
        # 付一次模块导入是值得的（措辞真源只有一份，不许在界面里再写一遍）。
        from ..chat.exec_trust import write_tier_copy

        self._buttons: dict[str, QPushButton] = {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        for tier, text in WRITE_TRUST_CHOICES:
            button = QPushButton(text, self)
            button.setObjectName("assistant-write-trust-seg")
            button.setProperty("seg", True)
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            # 读屏念的名词必须与屏上的行标题同一个词（行标题是「写文件前问我」）：
            # 原来这里还念改前的「写文件确认档位」，而卡面类目已经是「需要确认」。
            button.setAccessibleName(f"写文件前问我：{text}")
            # 每一档的**后果**在悬停时也说得出来（与授权层同一份措辞：
            # `exec_trust.write_tier_copy`）。逐条确认那一档额外说明定时任务的后果——
            # 那是用户最可能撞上的一个"功能看起来没生效"。
            button.setToolTip(
                write_tier_copy(tier) + ("定时任务没有确认窗，所以在这一档下会拒绝写文件。"
                                         if tier == "confirm" else ""))
            button.setAccessibleDescription(write_tier_copy(tier))
            button.clicked.connect(
                lambda _checked=False, value=tier: self.chosen.emit(value))
            layout.addWidget(button)
            self._buttons[tier] = button
        layout.addStretch(1)
        self._value = "always"
        self.set_tier("always")

    def set_tier(self, tier: str) -> None:
        """把按钮状态对到真实档位（**不发 `chosen`**：程序回显不是用户选择）。"""
        from ..chat.exec_trust import write_trust

        value = write_trust(tier)
        self._value = value
        for candidate, button in self._buttons.items():
            button.setChecked(candidate == value)

    def value(self) -> str:
        """当前档位（= 最后一次 :meth:`set_tier` 的那一份配置值）。"""
        return self._value

    def buttons(self) -> dict[str, QPushButton]:
        """三枚按钮（自审/测试读；键是档位名）。"""
        return dict(self._buttons)


def _capture_write_intent(config, key):
    """快照某键的待写意图（配置层 `_explicit_keys` + 路由层 pending），回滚时原样还原。"""
    capture = getattr(config, "capture_write_intent", None)
    return capture(key) if callable(capture) else None


def _restore_without_intent(config, key, value, intent) -> None:
    """把一键退回操作前的值且**不产生写意图**；没有待写登记概念的配置面回落 `set()`。

    回落的那一类（每宠快照视图/测试替身）根本没有 `_explicit_keys`，也就不存在"回滚被
    登记成一次提交"这条缺陷——它们的 `set` 就是它们唯一的那份真值。
    """
    restore = getattr(config, "restore_without_intent", None)
    if callable(restore):
        restore(key, value, intent)
        return
    config.set(key, value)


# ---------------------------------------------------------------- F02：Harness 事实
#: 审批三档**对用户意味着什么**。模型那一份在 `prompt.HARNESS_APPROVAL_RULES`
#: （同一套档位、不同的读者），措辞分开写是刻意的：播报回声守卫会把与提示词连续重合
#: ≥16 字的播报当回声丢掉（`STATUS_PROMPT_WINDOW`），而这一页的说明会进播报/日志。
APPROVAL_USER_COPY = {
    "ask": "需要审批的动作会弹出来问你；不回答或拒绝就不做。",
    "allow": "不弹卡直接做（等价 yolo 档）；工作区外的路径、敏感目录、私网地址、"
             "没开解释器授权的脚本执行仍然会被拒绝。",
    "deny": "任何需要审批的动作一律拒绝，只有预先批准的动作可能执行。",
}


def approval_copy(tier) -> str:
    """审批档的人话（不认识的取值按最严的 ask 说，绝不暗示"更宽松"）。"""
    value = str(tier or "").strip().lower()
    return APPROVAL_USER_COPY.get(value, APPROVAL_USER_COPY["ask"])


#: 「没有判据」的两种情形在界面/读数里是**两档**（W30-N07）：`unset` = 用户什么都没写，
#: `off` = 用户显式写了 off/none/false/0/no。两者对 Harness 都一样（都不声明 VerifySpec），
#: 但对用户不一样——把"没配"说成"你已经关掉了"就是在替用户承认一件他没做过的事。
VERIFY_MODE_UNSET = "unset"
VERIFY_MODE_OFF = "off"


def verify_mode_facts(config) -> tuple[str, str]:
    """`assistant_harness_verify` 的读数 → ``(档位名, 人话)``。

    判据只有一处（`harness_session.verification_default`）：这里是**读数**，不是第二套
    判定。四档分别是 ``command`` / ``artifacts`` / ``unset`` / ``off``，其中后两档的
    spec 都是 ``None``（都不声明独立判据），分开只为说对话：**没写任何东西 ≠ 你关掉了**。
    写坏了照旧抛 `VerifyConfigError`（那是配置错误，不是一档）。
    W58 之前 ``artifacts`` 这一档**没有配置落点**（`verification_spec` 只产命令 spec），
    所以这只是永远亮不起来的读数；现在它对应 `assistant_harness_verify` 里的
    ``artifacts`` / ``{"mode": "artifacts"}`` 两种写法。
    """
    from . import harness_session as session_mod

    try:
        raw = config.get("assistant_harness_verify", "")
    except Exception:  # noqa: BLE001 - 读不出这一键 = 没有可复述的声明
        raw = ""
    text = str(raw or "").strip()
    spec = session_mod.verification_default(config, "")
    if spec is None:
        if text:
            return VERIFY_MODE_OFF, (
                "已关闭验证（off/none/false/0/no）：这一轮不做检查，"
                "缺什么就如实说什么。")
        return VERIFY_MODE_UNSET, (
            "没有设置验证：这一轮不做额外检查，照常给出答复。")
    mode = str(spec.get("mode") or "command").strip().lower()
    if mode == "artifacts":
        return "artifacts", (
            "产物档：只核对这一轮写下的产物还在、字节与读出时一致、结构完整。"
            "没有做功能验证——它不是「测试通过」。")
    command = " ".join(str(item) for item in (spec.get("command") or ()))
    return "command", f"命令档：真的跑一次进程，退出码非 0 就是没通过（{command}）。"


@dataclass(frozen=True)
class CapabilityFact:
    """能力清单里的一行：**名称 + 状态 + 来源 + 说明**（F03）。

    `source` 是"这个结论从哪来"（哪个配置键 / 哪个模块 / 哪张工具表）。没有来源的能力
    陈述就是口号——审查报告把它列为缺陷，正是因为旧文案（"只剩聊天与联网"）说不出
    联网到底由谁提供，而实际默认 Harness 根本没有搜索/网页读取工具。
    """

    name: str
    state: str
    detail: str
    source: str

    def line(self) -> str:
        text = f"{self.name}：{self.state} · {CAPABILITY_SOURCE_PREFIX}{self.source}"
        return f"{text} —— {self.detail}" if self.detail else text


def _engine_state(config) -> tuple[str, str]:
    """→ (引擎名, 是不是 Harness)。判据只有一处：`harness_session.engine_mode`。"""
    from . import harness_session as session_mod

    try:
        engine = session_mod.engine_mode(config)
    except Exception:  # noqa: BLE001 - 读不出来按"默认 Harness"说（与 engine_mode 同一条）
        engine = session_mod.ENGINE_DEFAULT
    if engine == session_mod.ENGINE_OFF:
        return "旧引擎（进程内）", False
    return f"Harness（{engine}）", True


def _harness_binary_state() -> tuple[str, str]:
    """Harness 可执行文件找不找得到 → (状态, 说明)。**只查路径**：不起进程、不联网。"""
    try:
        from ..harness_client import HarnessBinaryMissing, locate_pet_harness

        path = locate_pet_harness()
    except HarnessBinaryMissing as error:
        return CAPABILITY_UNAVAILABLE, f"没找到 pet-harness：{error}"
    except Exception as error:  # noqa: BLE001 - 查找失败本身就是一条可见事实
        return CAPABILITY_UNAVAILABLE, f"没找到 pet-harness：{type(error).__name__}"
    return CAPABILITY_ENABLED, f"{path}"


def _vision_state(config) -> tuple[str, str, str]:
    """看图能力的**声明**（不是能力推断）→ (状态, 说明, 来源)。

    判据与发给 Harness 的那份声明同源（`harness_session.capability_args` →
    `chat.agent_screen.vision_route`）：产品不猜模型能力，只复述用户已经做过的那条选择。
    """
    from . import harness_session as session_mod

    source = "视觉路由（chat.agent_screen.vision_route → capability_args）"
    try:
        provider = config.chat_settings().active_config
    except Exception:  # noqa: BLE001 - 读不出设置 = 没有可复述的声明
        provider = None
    if provider is None:
        return CAPABILITY_UNCONFIGURED, "还没有对话服务商设置，这一轮不声明看图能力。", source
    try:
        args = session_mod.capability_args(provider)
    except Exception:  # noqa: BLE001 - 推导不出来 = 没有声明
        args = ()
    declared = None
    for index, item in enumerate(args):
        if item == session_mod.CAPABILITIES_FLAG and index + 1 < len(args):
            try:
                declared = json.loads(args[index + 1]).get("imageInput")
            except (TypeError, ValueError):
                declared = None
    if declared is True:
        return CAPABILITY_ENABLED, "已声明聊天模型自己看图：图片会随请求发出。", source
    if declared is False:
        return CAPABILITY_DISABLED, (
            "已声明聊天模型不看图（另配了视觉端点）：图片不会随请求发出。"), source
    return CAPABILITY_UNCONFIGURED, (
        "没有声明看图能力：图片不会随请求发出；要发就先去视觉路由里选「聊天模型自己看图」。",
    ), source


def capability_inventory(config) -> tuple[CapabilityFact, ...]:
    """当前配置下**真实**的能力清单（F03）：一行一项，带来源与状态。

    **零请求**：只读配置与文件路径（不读钥匙串、不探测 provider、不起 Harness 进程）。
    设置页每次重开都会跑它，所以这条边界是硬要求——`cards.model_configured` 的注释里
    写着同一条（开窗第一屏不许读 `SecretStore`）。

    联网那一行是这一条缺陷的正主：默认 Harness 的工具表里**没有**搜索/网页读取工具，
    所以这里只能报"不可用"并说清原因。底层工具由 W3 的 T2b 提供，接线之后这一行的判据
    要跟着换（换成真实的工具表探测），而不是在这里改一句文案。
    """
    from . import harness_session as session_mod
    from . import turn as turn_mod

    facts = turn_mod.capability_facts(config)
    engine_name, is_harness = _engine_state(config)
    # B10：联网那两行的判据就是"交给 Harness 的那份声明"，同一个函数，不另判一套。
    web_facts = session_mod.web_tool_facts(config, read_secret=False)
    # 有效能力不是"每个开关各报一次"：工具总开关关着时，写/执行**实际用不上**
    # （没有工具入口）。照配置值报"写文件：启用"会让用户以为还能写——那正是这一批要
    # 消掉的那种"界面说的不是真会发生的事"。所以这里按**生效**判，并在说明里点明原因。
    write_on = facts.write and facts.tools
    exec_on = facts.exec and facts.tools
    rows: list[CapabilityFact] = [
        CapabilityFact(
            "执行引擎", CAPABILITY_ENABLED,
            (f"{engine_name}：助手回合交给它执行；审批/工具/验证三项的读数都以它实际读的"
             "配置为准。") if is_harness else
            (f"{engine_name}：读旧授权档位（chat_agent_exec_trust_mode 等），Harness 的"
             "三项设置对它不生效。"),
            "assistant_harness_engine（缺省 = Harness）",
        ),
        CapabilityFact(
            "文件与命令工具",
            CAPABILITY_ENABLED if facts.tools else CAPABILITY_DISABLED,
            ("工具表由 pet-harness 的内置注册表提供，本页不复制那份清单（参数与名称以随请求"
             "附上的工具定义为准）。") if facts.tools else
            "用户关掉了「允许助手干活」：Harness 会拒绝全部工具调用。",
            "chat_agent_tools → Harness 执行策略（capability_policy_env）",
        ),
        CapabilityFact(
            "写文件",
            CAPABILITY_ENABLED if write_on else CAPABILITY_DISABLED,
            (f"可写根：{turn_mod.workspace_summary(config)}；工作区外一律拒绝。")
            if write_on else
            ("工具总开关关着：这一项即使开着也用不上（没有工具入口去写）。"
             if facts.write else
             "写关着：新建、覆盖、移动都会被拒；工作区外一律拒绝。"),
            "chat_agent_write_enabled / chat_agent_write_root",
        ),
        CapabilityFact(
            "执行命令",
            CAPABILITY_ENABLED if exec_on else CAPABILITY_DISABLED,
            (f"审批档 {session_mod.approval_mode(config)}：{approval_copy(session_mod.approval_mode(config))}"
             if is_harness else "旧引擎按内置配方执行（见「配方与执行状态」）。")
            if exec_on else
            ("工具总开关关着：这一项即使开着也用不上（没有工具入口去执行）。"
             if facts.exec else "执行关着：任何命令都不会运行。"),
            "chat_agent_exec → Harness 执行策略" if is_harness else "chat_agent_exec",
        ),
        # W9-EXEC-TIER（2026-11-15）：执行档是**用户自己的选择**，所以它必须出现在这份
        # 清单里，与它真正派生的 dispatch 说同一句话。判据与交给子进程的 argv 同源
        # （`harness_session.exec_tier` → `--exec-tier`），不另判一套。
        CapabilityFact(
            "运行模式",
            CAPABILITY_ENABLED if exec_on else CAPABILITY_DISABLED,
            _exec_tier_detail(config, is_harness, exec_on),
            # 来源点成**输入框那一枚模式位**（可改的地方只有那里），不再指向设置页的分段键：
            # 用户读完这一行要去改，得被指到真的能改的那个控件上。
            "顶栏的权限按钮 → "
            f"{session_mod.EXEC_TIER_CONFIG_KEY} → pet-harness --exec-tier",
        ),
        CapabilityFact(
            "联网（网页读取）",
            CAPABILITY_ENABLED if (is_harness and facts.tools) else CAPABILITY_UNAVAILABLE,
            ("web.fetch：助手能打开你或它自己给出的 http(s) 地址并把正文读回来；每次读取都"
             "记下来源 URL、最终地址、状态码、提取方式和被截断的部分。本页不联网、不试读。")
            if is_harness and facts.tools else
            ("Harness 才能读网页；当前引擎是旧引擎（进程内），它走自己的联网设置。"
             if not is_harness else
             "工具总开关关着：网页读取也用不上（没有工具入口）。"),
            "pet-harness 内置工具表（web.fetch）",
        ),
        CapabilityFact(
            "联网（搜索）",
            web_facts.search_state,
            web_facts.search_detail,
            web_facts.search_source,
        ),
    ]

    vision_state, vision_detail, vision_source = _vision_state(config)
    rows.append(CapabilityFact("看图（图片输入）", vision_state, vision_detail, vision_source))

    # 判据写坏是**这一条**的错误，不是整份清单的错误（W30-N07，2026-11-17）：修前这里
    # 没有 try，`verify_mode_facts` 抛 `VerifyConfigError` 会一路穿到
    # `_refresh_capability_inventory` 的兜底，于是"写坏了一个键"被渲染成"能力清单读不出来"
    # ——用户照样看不到执行引擎、联网、审批档这些**完全无关**的事实，也看不到到底是哪个
    # 键写坏了。现在按行收口：只有这一行说写坏了（原文与改法来自那条异常的正文），
    # 其余行照常。
    try:
        verify_mode, verify_detail = verify_mode_facts(config)
    except session_mod.VerifyConfigError as error:
        verify_mode = "broken"
        # 那条异常的正文是给人看的（`harness_lane` 也直接显示它），里面带 `**…**` 强调
        # 记号——QLabel 不渲染 Markdown，这一行又必须与其它行同一种朴素写法，所以这里
        # 去掉记号本身，其余每个字（写坏了什么、原值、怎么改）原样保留。
        verify_detail = str(error).replace("**", "")
    verify_state = {
        "command": CAPABILITY_ENABLED,
        "artifacts": CAPABILITY_ENABLED,
        # 什么都没写 ≠ 用户关掉了（两档分开说，与 `verify_mode_facts` 同源）。
        VERIFY_MODE_UNSET: CAPABILITY_UNCONFIGURED,
        VERIFY_MODE_OFF: CAPABILITY_DISABLED,
        "broken": CAPABILITY_UNAVAILABLE,
    }.get(verify_mode, CAPABILITY_UNCONFIGURED)
    rows.append(CapabilityFact(
        "验证方式", verify_state, verify_detail, "assistant_harness_verify"))

    if is_harness:
        tier = session_mod.approval_mode(config)
        rows.append(CapabilityFact(
            "审批档", CAPABILITY_ENABLED, f"{tier}：{approval_copy(tier)}",
            "assistant_harness_approval"))
        binary_state, binary_detail = _harness_binary_state()
        rows.append(CapabilityFact("Harness 可执行文件", binary_state, binary_detail,
                                   "PET_HARNESS_BIN / 构建产物"))
        args = session_mod.extra_args(config)
        rows.append(CapabilityFact(
            "Harness 额外参数",
            CAPABILITY_ENABLED if args else CAPABILITY_UNCONFIGURED,
            ("原样交给 pet-harness 的 argv（本页只显示、不编辑）：" + " ".join(args))
            if args else "没有设置额外参数（assistant_harness_args 为空）。",
            "assistant_harness_args"))

    try:
        from .cards import model_configured

        configured = bool(model_configured(config))
    except Exception:  # noqa: BLE001 - 判不出来就不替用户下结论
        configured = True
    rows.append(CapabilityFact(
        "模型服务商",
        CAPABILITY_ENABLED if configured else CAPABILITY_UNCONFIGURED,
        ("设置里已经有模型名与地址；凭据不在这一页读。") if configured else
        "设置里还没填模型名或服务商地址：填好之前任何能力都用不上。",
        "对话服务商设置（chat）"))
    return tuple(rows)


def capability_inventory_text(config) -> str:
    """清单的**呈现**形态（多行纯文本，抽屉里那一行直接显示它）。"""
    return "\n".join(row.line() for row in capability_inventory(config))


def _exec_tier_detail(config, is_harness: bool, exec_on: bool) -> str:
    """「运行模式」那一行的说明：模式名 + 它会跑什么 + 它只是你机器上的普通程序 + 去哪儿改。

    「只是你机器上的普通程序」这条事实就是原来的「不是 OS 沙箱」——它不能省：放开的
    那两档真的能碰工作区外的东西，省掉这句就是在许诺一层并不存在的保护。这里只把词换成
    人话（上屏那句正文仍由 `mode_chip.MODE_COPY` 给，不在本模块）。

    三种「说不上」要分开说，别混成一句：
    ① 旧引擎根本不读这个键（它有自己的一套配方执行）；
    ② 执行能力关着（`chat_agent_exec` / 工具总开关）：档位即使写着"工作区协作"也用不上；
    ③ 档位这一键本身读不懂（脏值/手改）：按最严的只读执行，并把原因写出来。

    **模式位是组合**：执行档 × 审批档（`mode_chip.MODE_COMBINATIONS`），所以这一行也用
    `mode_chip` 的口径说"当前模式"，而不是只念执行档的名字——否则用户会看到「本机自动执行」
    却在每条命令上被问一次，那种落差正是这一批要消掉的东西。文案的**唯一来源**是
    `mode_chip.MODE_COPY`：清单行、chip、弹层、确认框说同一句话。
    """
    from . import harness_session as session_mod
    from . import mode_chip

    tier = session_mod.exec_tier(config)
    problem = session_mod.exec_tier_problem(config)
    conflict = session_mod.exec_tier_conflict(config)
    mode = mode_chip.mode_of(config)
    name = mode_chip.mode_label(mode)
    head = f"当前模式「{name}」：{mode_chip.mode_copy(mode)}"
    if mode == mode_chip.MODE_CUSTOM:
        head += (f"（执行档 {session_mod.EXEC_TIER_LABELS[tier]}、"
                 f"审批档 {session_mod.approval_mode(config)}）")
    if not is_harness:
        head += "（当前引擎是旧引擎（进程内），它不读这一档——切到 Harness 才生效。）"
    if not exec_on:
        head = f"当前模式写的是「{name}」，但执行能力关着（见上一项），所以什么都不会跑。"
    notes = [note for note in (problem, conflict) if note]
    notes.append("使用顶栏的权限按钮更改。")
    return "\n".join([head, *notes])


def harness_scope_hint(config) -> str:
    """一行"现在真正生效的是哪几项"（改完重开抽屉时第一眼看到的东西）。"""
    from . import harness_session as session_mod

    engine_name, is_harness = _engine_state(config)
    if not is_harness:
        return (f"当前引擎：{engine_name}；下面三行只对 Harness 生效，"
                "切到 Harness 之后才会被读到。")
    tier = session_mod.approval_mode(config)
    try:
        verify_mode, _detail = verify_mode_facts(config)
    except session_mod.VerifyConfigError:
        # 判据写坏只坏这一项：这一行讲的是"下一回合按什么跑"，不该因为它整行读不出来
        # （与能力清单同一条按行收口的规则，W30-N07）。
        verify_mode = "写坏了（这一轮不提交）"
    return f"当前引擎：{engine_name}；审批 {tier} · 验证 {verify_mode}。"


def _hairline(parent: QWidget) -> QWidget:
    """组内发丝线（1px、左右各内缩 `ROW_SEPARATOR_INSET`）。

    与 `settings_rows` 里那条是同一支笔（同样的 objectName → 同样的页面局部 QSS 规则），
    抄一份的理由只有一个：诊断组的**只读事实行**不是 `SettingsRow`（它们是整句灰字，
    没有标题、没有控件），所以拿不到 `SettingsGroup` 为 `rows` 自动配的那几条线。
    形状与缩进逐字相同，见 `tests/test_assistant_settings_advanced.py` 的线数用例。
    """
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


class AssistantSettingsDrawer(SettingsPage):
    """「高级」页：`执行引擎` / `工具` / `诊断与数据` 三组。

    历史名字保留（`panel.py` / 测试 / 截图脚本都按 `settings_drawer` 找它）：它现在是
    一个 `SettingsPage`，不再是"抽屉里的平铺表单"。
    """

    #: 一次写成功（宿主接 `SaveNotice`：即时保存的唯一回执）
    settings_saved = Signal()
    #: 请求打开「可用配方与执行状态」（面板负责弹窗）
    exec_status_requested = Signal()
    #: 请求切到「旧数据迁移」页（一次性维护动作）
    migration_requested = Signal()
    #: 请求切到「任务记录」页。**没有发射点了**（A5 起入口只剩侧栏底部那一颗），信号与
    #: 面板那条接线保留：它是页面之间唯一的"我要去记录页"接缝。
    task_log_requested = Signal()
    #: "还有没有未保存的改动"变了。**即时写入之后这个信号恒为 False 且不再发射**，
    #: 保留它是因为 `panel.py` 接着它（`unsaved_changed.connect(...)`）；见 `is_dirty()`。
    unsaved_changed = Signal(bool)
    #: 用户点了「工具管理 › 管理…」：面板把同一页切到工具管理二级页
    ai_pages_requested = Signal()

    def __init__(self, config, parent=None) -> None:
        self.config = config
        #: 行键 → 控件（有行的控件就是配置键同名的那个控件；动作行是整行）
        self.rows: dict[str, QWidget] = {}
        self._rows_by_key: dict[str, SettingsRow] = {}
        groups, footer = self._build()
        super().__init__(groups, footer=footer, parent=parent)
        self.note = footer
        #: 三组（`SettingsPage.groups` 的别名：`sections` 是既有测试与截图脚本按着读的名字）
        self.sections = list(self.groups)
        # 整页横向铺满宿主那一列：`SettingsPage` 是裸 QWidget（默认 Preferred），不铺满时
        # 只剩自己的 sizeHint（实测 488），内容列拿不到 `CONTENT_WIDTH` 的余量。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        # 控件与写盘都归页面：`ToolTimingSettings` 只当控件宿主（两行归本页的组）
        self.timing.setParent(self)
        self._wire()
        if config is None:
            for control in self.rows.values():
                control.setEnabled(False)
        self.refresh()

    def _wire(self) -> None:
        """所有信号接线（**必须在 `super().__init__()` 之后**）。

        为什么单独一段：`_build()` 跑在 `SettingsPage.__init__` 之前，那时本对象的
        QObject 部分还不存在——在那一刻碰 `self.某个 Signal` 会把它绑到一个空源上，
        之后永远抛 `RuntimeError: Signal source has been deleted`。
        """
        self._tools_toggle.clicked.connect(
            lambda checked: self._write({"chat_agent_tools": bool(checked)}))
        self._write_trust.chosen.connect(self._on_write_trust_clicked)
        self._write_root.editingFinished.connect(self._save_write_root)
        # 行内那句"改目录后要重启"跟着**输入**走（不等失焦）：用户改了马上要看得见它，
        # 改回原值也要马上收回去。它只动一句提示，不写盘。
        self._write_root.textChanged.connect(self._sync_write_root_restart_note)
        self._manage_btn.clicked.connect(
            lambda _checked=False: self.ai_pages_requested.emit())
        self._recipes_btn.clicked.connect(
            lambda _checked=False: self.exec_status_requested.emit())
        self._migration_btn.clicked.connect(
            lambda _checked=False: self.migration_requested.emit())
        self.timing.save_succeeded.connect(self._on_written)
        self.timing.save_failed.connect(self._on_failed)

    # ------------------------------------------------------------------ 构建
    def _row(self, key: str, title: str, desc: str, control: QWidget | None = None,
             action: QWidget | None = None) -> SettingsRow:
        """造一行（登记行键与定位点）。`settingRow_<key>` 是既有定位点，保留。"""
        row = SettingsRow(title, desc, control=control, action=action)
        row.setObjectName(f"settingRow_{key}")
        self.rows[key] = control if control is not None else row
        self._rows_by_key[key] = row
        return row

    def _tool_counts(self) -> tuple[int, int]:
        """(已启用技能数, 外部工具台数)——「工具管理」那一句里的两个计数。

        读不到就是 0 并记一条日志：这是**入口说明**，不是能力判据；为了它整组不显示，
        比少一个数字更糟。真正的清单与状态在二级页里。
        """
        skills = servers = 0
        try:
            from . import agent_pages

            skills = len([row for row in agent_pages.catalog_for(self.config).rows()
                          if getattr(row, "enabled", False)])
            servers = len(agent_pages.settings_for(self.config).servers())
        except Exception:  # noqa: BLE001 - 计数读不出来不进页面结论，也不拦着页面开
            log.info("工具计数读不出来（按 0 显示）", exc_info=True)
        return skills, servers

    def _build(self):
        """造三组（+ 页脚失败说明）。**不碰 `self` 作为父控件**：本方法在
        `SettingsPage.__init__` 之前跑，`self` 的 C++ 对象还不存在。"""
        # ---- 组 1「执行引擎」-------------------------------------------------
        # 2026-11-30（设置瘦身第一批）：组内第一行原本是「用内置引擎运行」开关（`ROW_ENGINE`），
        # 那一行删掉了。产品口径是"默认内置引擎"，而**读取保留**——`harness_session.engine_mode`
        # 仍认 `assistant_harness_engine`，显式选过旧引擎（`off`）的用户继续走旧引擎，只是不再
        # 有开关可拨：审计点名的那批用户没有被强制切走。
        self._tools_toggle = SettingsToggle()
        self._tools_toggle.setObjectName("assistantChatAgentTools")
        tools_row = self._row(ROW_TOOLS_GATE, ADVANCED_TOOLS_GATE_TITLE,
                              ADVANCED_TOOLS_GATE_DESC, control=self._tools_toggle)
        self.tools_impact_note = QLabel(TOOLS_IMPACT_COPY, tools_row.copy)
        self.tools_impact_note.setObjectName("settings-row-desc")
        self.tools_impact_note.setWordWrap(True)
        self.tools_impact_note.setFont(theme.sans_font(theme.AUX_PX))
        # 标题 → 开着的影响 → 原有关掉说明：先说影响，再补关掉后的结果。
        tools_row.copy.layout().insertWidget(1, self.tools_impact_note)
        combined = f"{TOOLS_IMPACT_COPY} {ADVANCED_TOOLS_GATE_DESC}"
        tools_row.setAccessibleDescription(combined)
        if tools_row.control is not None:
            tools_row.control.setAccessibleDescription(combined)

        # 行内提示（重启后生效 / 写盘失败）：平时为空且不占位。
        # 它原来挂在引擎那一行上；引擎行删除后挂在组内第一行（工具开关）上。提示**内容**
        # 一个字没变：它说的是运行模式（exec tier）改了要重启，与引擎开关无关。
        self.execution_switch_note = QLabel("")
        #: P2 附项 A-④：需要重启的那点差别，页内给一枚「现在应用」（收口旧接线 →
        #: 下一次派发按新配置重建）。改前只有一句"重启后生效"，用户只能自己重启应用。
        self.apply_engine_button = QPushButton(APPLY_ENGINE_TEXT)
        self.apply_engine_button.setObjectName("assistantApplyEngine")
        self.apply_engine_button.setAutoDefault(False)
        self.apply_engine_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_engine_button.clicked.connect(self._apply_engine_now)
        self.apply_engine_button.hide()
        self.execution_switch_note.setObjectName("assistant-settings-help")
        self.execution_switch_note.setWordWrap(True)
        self.execution_switch_note.hide()
        tools_row.copy.layout().addWidget(self.execution_switch_note)
        tools_row.copy.layout().addWidget(
            self.apply_engine_button, 0, Qt.AlignmentFlag.AlignLeft)

        self._write_trust = WriteTrustPicker()
        write_trust_row = self._row(
            ROW_WRITE_TRUST, ADVANCED_WRITE_TRUST_TITLE,
            f"只对旧引擎生效，不影响内置引擎的写入或审批。{ADVANCED_WRITE_TRUST_DESC}",
            control=self._write_trust,
        )

        from .agent_pages import page_for_mcp

        self.timing = ToolTimingSettings(page_for_mcp(self.config))
        (mcp_row,) = self.timing.rows()
        # 这一页的字号是 12/13/14 三档（行标题 13、说明 12）。下拉与数字框不是 QLabel/
        # QAbstractButton，宿主那条 `QLabel / QAbstractButton { font-size }` 规则盖不到它们，
        # 于是它们会退回应用默认字号（点值，`pixelSize() == -1`）——整页因此多出第五档。
        # 显式给这两枚控件本页的档位（B7 收口时若 QSS 补了规则，这里留着也不冲突）。
        for control in (self.timing.server, self.timing.timeout):
            control.setFont(theme.sans_font(theme.AUX_PX))
        self._rows_by_key["assistant_mcp_timeout"] = mcp_row
        engine_group = SettingsGroup(ADVANCED_GROUP_ENGINE, (
            tools_row, write_trust_row, mcp_row,
        ))

        # ---- 组 2「工具」-----------------------------------------------------
        self._manage_btn = self._action_button("assistantAiSettingsBtn",
                                               ADVANCED_MANAGE_ACTION, "打开工具管理")
        self._recipes_btn = self._action_button("assistantExecStatusBtn",
                                                ADVANCED_RECIPES_ACTION, ADVANCED_RECIPES_TITLE)
        manage_row = self._row(ROW_MANAGE, ADVANCED_MANAGE_TITLE, ADVANCED_MANAGE_DESC,
                               action=self._manage_btn)
        recipes_row = self._row(ROW_RECIPES, ADVANCED_RECIPES_TITLE, ADVANCED_RECIPES_DESC,
                               action=self._recipes_btn)
        tools_group = SettingsGroup(ADVANCED_GROUP_TOOLS, (manage_row, recipes_row))

        # ---- 组 3「诊断与数据」（整组默认收起）--------------------------------
        diag_content = QWidget()
        diag_content.setObjectName(DIAGNOSTICS_OBJECT)
        content_layout = QVBoxLayout(diag_content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        #: 七行只读事实（内容由 `refresh()` 填，句式来自 `settings_copy`）
        self.fact_labels: list[QLabel] = []
        self._diag_separators: list[QWidget] = []

        def add_sep() -> QWidget:
            sep = _hairline(diag_content)
            content_layout.addWidget(sep)
            self._diag_separators.append(sep)
            return sep

        def add_fact() -> QLabel:
            label = QLabel("", diag_content)
            label.setObjectName("settings-row-desc")
            label.setWordWrap(True)
            label.setContentsMargins(0, theme.SETTINGS_ROW_PAD_Y,
                                     0, theme.SETTINGS_ROW_PAD_Y)
            content_layout.addWidget(label)
            self.fact_labels.append(label)
            return label

        add_fact()                                  # 0 执行引擎（通用）
        add_sep()                                   # 0
        self.diag_builtin_heading = self._diag_heading(
            diag_content, DIAG_HEADING_BUILTIN)
        content_layout.addWidget(self.diag_builtin_heading)
        add_fact()                                  # 1 审批（内置引擎）
        add_sep()                                   # 1
        add_fact()                                  # 2 验证（内置引擎）
        add_sep()                                   # 2
        self.diag_legacy_heading = self._diag_heading(
            diag_content, DIAG_HEADING_LEGACY)
        content_layout.addWidget(self.diag_legacy_heading)
        add_fact()                                  # 3 工具轮数上限（旧引擎）
        add_sep()                                   # 3
        add_fact()                                  # 4 额外可读目录（旧引擎）
        add_sep()                                   # 4
        self.diag_shared_heading = self._diag_heading(
            diag_content, DIAG_HEADING_SHARED)
        content_layout.addWidget(self.diag_shared_heading)
        add_fact()                                  # 5 搜索来源（通用）
        add_sep()                                   # 5
        add_fact()                                  # 6 允许写文件/执行命令（通用）
        add_sep()                                   # 6（下方：旧引擎目录 / 迁移）

        self.diag_dirs_heading = self._diag_heading(
            diag_content, DIAG_HEADING_DIRS)
        content_layout.addWidget(self.diag_dirs_heading)
        #: P2 附项 A-②：「额外可读目录」在页内加/删（同一条既有键、同一个 writer）。
        from .extra_read_dirs import ExtraReadDirsEditor

        self.extra_read_dirs = ExtraReadDirsEditor(self.config, diag_content)
        self.extra_read_dirs.setObjectName("assistantExtraReadDirsEditor")
        self.extra_read_dirs.changed.connect(self._refresh_diagnostics)
        content_layout.addWidget(self.extra_read_dirs)
        add_sep()                                   # 7

        self._write_root = SettingsLineEdit()
        self._write_root.setObjectName("assistantChatAgentWriteRoot")
        self._write_root.setPlaceholderText("默认：桌面")
        self._write_root.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        write_root_row = self._row(ROW_WRITE_ROOT, ADVANCED_WRITE_ROOT_TITLE, "",
                                   control=self._write_root)
        # 「改目录后要重启应用才生效。」只在用户把目录改成与已保存值不同时出现（§1.5）
        self.write_root_restart_note = QLabel(ADVANCED_WRITE_ROOT_RESTART)
        self.write_root_restart_note.setObjectName("assistantWriteRootRestart")
        self.write_root_restart_note.setWordWrap(True)
        self.write_root_restart_note.hide()
        write_root_row.copy.layout().addWidget(self.write_root_restart_note)
        content_layout.addWidget(write_root_row)
        add_sep()                                   # 8

        self._migration_btn = self._action_button("assistantMigrationBtn",
                                                  ADVANCED_MIGRATION_ACTION,
                                                  ADVANCED_MIGRATION_TITLE)
        migration_row = self._row(ROW_MIGRATION, ADVANCED_MIGRATION_TITLE,
                                  ADVANCED_MIGRATION_DESC, action=self._migration_btn)
        content_layout.addWidget(migration_row)
        self._write_root_row = write_root_row
        self._migration_row = migration_row
        self._diagnostics_builtin: bool | None = None
        diag_group = SettingsGroup(ADVANCED_GROUP_DIAG, (), detail=diag_content)
        self._diag_content = diag_content

        # ---- 页脚：写盘失败的那一句（成功由宿主的 `SaveNotice` 给回执）----------
        note = QLabel("")
        note.setObjectName("assistant-settings-help")
        note.setWordWrap(True)
        note.hide()
        return (engine_group, tools_group, diag_group), note

    @staticmethod
    def _diag_heading(parent: QWidget, text: str) -> QWidget:
        """诊断区里的分节标题（容器包一个 13px QLabel，保持原事实行的直接子项顺序）。"""
        holder = QWidget(parent)
        holder.setObjectName("assistantDiagnosticsScope")
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(0)
        label = QLabel(text, holder)
        label.setObjectName("settings-row-title")
        label.setWordWrap(True)
        label.setAccessibleName(text)
        layout.addWidget(label)
        holder.hide()
        return holder

    @staticmethod
    def _action_button(object_name: str, text: str, accessible: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(object_name)
        button.setProperty("variant", "small")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        button.setAccessibleName(accessible)
        return button

    # ------------------------------------------------------------------ 读
    def refresh(self) -> None:
        """按配置重填（进页 / 写完之后）。只回填，不写盘：`setChecked` / `setPlainText`
        这类调用不发 `clicked` / `activated`。"""
        cfg = self.config
        if cfg is None:
            return
        # 引擎开关那一行已删（2026-11-30）：不再有 `_engine_toggle` 要回填；`refresh` 只
        # 按配置重填**还留在页上**的控件。
        self._tools_toggle.setChecked(bool(cfg.get("chat_agent_tools", True)))
        self._write_root.setText(str(cfg.get("chat_agent_write_root", "") or ""))
        self.timing.refresh()
        self.refresh_write_trust()
        self._refresh_diagnostics()
        self._sync_write_root_restart_note()
        self._refresh_tool_rows()
        self._refresh_execution_note()

    def _apply_axis(self) -> None:
        """内容列居中在这一列里，横向留白**就是 `SETTINGS_PAGE_PAD`**（B7 起宿主不再叠）。

        为什么这一页当年不吃 `SettingsPage` 那份 24px 页边距：那时页内宿主还给了一圈
        (32, 0, 32, 20)，两份相加会把内容列的最小宽顶到 376，而 860×580 那一档右列只有
        406（减掉列边距后 342）——于是整页横滚。B7 把**宿主那一圈删掉**（四页各加一遍
        等于白丢 48px），于是这里反过来必须自己给：`pad + 居中余量`，与
        `SettingsPage._apply_axis` 同一个算术，纵向仍留 0（上下由宿主的 20 与页头负责）。
        """
        pad = theme.SETTINGS_PAGE_PAD
        spare = self.width() - 2 * pad - CONTENT_WIDTH
        side = pad + max(0, spare) // 2
        self.outer.setContentsMargins(side, 0, side, 0)

    def _refresh_diagnostics(self) -> None:
        scoped = settings_diagnostics.scoped_facts(self.config)
        built_in = settings_diagnostics.uses_builtin_engine(self.config)
        for label, fact in zip(self.fact_labels, scoped, strict=True):
            label.setText(fact.text)
            applies = (
                fact.scope == settings_diagnostics.FACT_BOTH
                or (built_in and fact.scope == settings_diagnostics.FACT_BUILTIN)
                or (not built_in and fact.scope == settings_diagnostics.FACT_LEGACY)
            )
            label.setVisible(applies)
        self._apply_engine_scope(built_in)

    def _apply_engine_scope(self, built_in: bool) -> None:
        """诊断与目录按当前引擎分开：内置引擎只看内置事实，旧引擎才出现旧目录。"""
        if self._diagnostics_builtin == built_in:
            return
        self._diagnostics_builtin = built_in
        legacy = not built_in
        self.diag_builtin_heading.setVisible(built_in)
        self.diag_legacy_heading.setVisible(legacy)
        self.diag_shared_heading.setVisible(True)
        self.diag_dirs_heading.setVisible(legacy)
        self.extra_read_dirs.setVisible(legacy)
        self._write_root_row.setVisible(legacy)
        self._migration_row.setVisible(True)
        # 0..8 九个分隔：内置引擎去掉隐藏事实与旧目录之间的线，只留 0/1/2/5/6。
        visible_separators = {0, 1, 2, 5, 6} if built_in else {0, 3, 4, 5, 6, 7, 8}
        for index, separator in enumerate(self._diag_separators):
            separator.setVisible(index in visible_separators)
        sync_height(self._diag_content)

    def section_titles(self) -> list[str]:
        """三组的标题（按屏上顺序；测试与自审读它）。"""
        return [group.title_text for group in self.sections]

    def _refresh_tool_rows(self) -> None:
        """两行入口说明里的计数（技能 / 外部工具 / 内置配方）——都从真表派生。"""
        from ..agent_exec.recipes import RECIPES

        skills, servers = self._tool_counts()
        self._set_row_desc(ROW_MANAGE, ADVANCED_MANAGE_DESC.format(N=skills, M=servers))
        self._set_row_desc(ROW_RECIPES, ADVANCED_RECIPES_DESC.format(K=len(RECIPES)))

    def _set_row_desc(self, key: str, text: str) -> None:
        row = self._rows_by_key.get(key)
        if row is None:
            return
        row.description_text = str(text)
        row.desc_label.setText(str(text))
        row.setAccessibleDescription(str(text))

    def _refresh_execution_note(self) -> None:
        """组内那行提示：只在"启动参数与配置不一致"时出现（重启后生效）。

        写盘失败不写在这里：失败是**这一次操作**的结果，统一落在页脚那一行（与
        联网/人设两页同一条口径），否则同一句反馈会长出两个出处。

        它挂在组内第一行（`ROW_TOOLS_GATE`，引擎行删除后的第一行）上，所以这里同步的
        也是那一行的高度。
        """
        text = self._execution_mode_restart_copy()
        self.execution_switch_note.setText(text)
        self.execution_switch_note.setVisible(bool(text))
        self.apply_engine_button.setVisible(bool(text))
        # 提示行显隐会改变本行的高：行是 Fixed 策略，父布局缓存了上一次的 sizeHint，
        # 光靠 `setVisible` 收不回去（见 `settings_rows.sync_height` 的实测）。
        row = self._rows_by_key.get(ROW_TOOLS_GATE)
        if row is not None:
            row.sync_height()

    def _execution_mode_restart_copy(self) -> str:
        from . import harness_session as session
        from .ai_settings_entry import host_of

        if session.engine_mode(self.config) == session.ENGINE_OFF:
            return ""
        lane = getattr(host_of(self), "_harness_lane", None)
        launch = getattr(lane, "_assistant", None)
        client = getattr(launch, "_client", None)
        if client is None or client.failure is not None:
            return ""

        # 只读现有连接的启动参数；诊断页不新建连接，也不拿当前配置冒充启动档。
        args = launch.args
        if session.EXEC_TIER_FLAG not in args:
            return ""
        index = args.index(session.EXEC_TIER_FLAG) + 1
        startup = session.EXEC_TIER_LABELS.get(args[index]) if index < len(args) else None
        configured = session.EXEC_TIER_LABELS[session.exec_tier(self.config)]
        if not startup or startup == configured:
            return ""
        return f"运行模式已更改，重启后生效：现在是「{startup}」，重启后是「{configured}」"

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        """切回这一页时重读一次（别的入口可能在这期间改过配置；这里没有草稿要保）。"""
        super().showEvent(event)
        self.refresh()

    # ------------------------------------------------------------------ 写
    def _write(self, values: dict) -> bool:
        """一条即时写入：走既有的 `save_local_values`（`set` + 落盘 + 失败回滚写意图）。

        成功发 `settings_saved`（宿主 `SaveNotice`），失败把原因写在页脚且**不报成功**。
        """
        # 非 `OSError` 的异常 `save_local_values` 不接（它只把 OS 错误翻成人话），所以
        # 这一层自己先记下操作前的值与写意图，异常时按同一条 `restore_without_intent`
        # 退回——回滚**不是一次提交**，不许留下"要点名写这个键"的意图。
        previous = [(key, self.config.get(key) if self.config is not None else None,
                     _capture_write_intent(self.config, key)) for key in values]
        try:
            error = save_local_values(self.config, values)
        except Exception as exc:  # noqa: BLE001 - 写盘路径不许把异常抛到 UI 上
            log.exception("设置项写盘失败")
            for key, value, intent in previous:
                _restore_without_intent(self.config, key, value, intent)
            self._on_failed(f"未保存：写配置时出错（{type(exc).__name__}），改动没有生效。")
            self.refresh()
            return False
        if error:
            # 配置层已经把值回滚了（`save_local_values` 里那条 restore_without_intent），
            # 控件必须跟着退回真实值：留着"看起来改成功了"的控件就是一句假话。
            self._on_failed(error)
            self.refresh()
            return False
        self._on_written()
        return True

    def _on_written(self) -> None:
        self.note.clear()
        self.note.hide()
        self.settings_saved.emit()

    def _on_failed(self, error: str) -> None:
        self.note.setText(str(error))
        self.note.show()

    def _apply_engine_now(self) -> None:
        """「现在应用」：把引擎/执行档的改动**现在**应用掉（复用 lane 的收口 + 懒建）。

        不重启应用、不换会话、不动草稿：只收口那条已起来的接线，下一次派发按新配置重建。
        这一轮还在跑时 lane 会拒绝并说清原因（那时按钮点下去只得到一句真话）。
        """
        from .ai_settings_entry import host_of

        lane = getattr(host_of(self), "_harness_lane", None)
        apply_now = getattr(lane, "apply_engine_now", None)
        if not callable(apply_now):
            self._on_failed("这个窗口拿不到执行接线：这次没有应用任何改动")
            return
        if not apply_now():
            self._refresh_execution_note()
            return
        self._refresh_execution_note()

    def _save_write_root(self) -> None:
        """旧引擎写入目录：改完即写（失焦 / 回车），写完按落盘那一份收起重启提示。"""
        if self.config is None:
            return
        text = self._write_root.text().strip()
        if text == str(self.config.get("chat_agent_write_root", "") or "").strip():
            return                                  # 没变：不写盘、不报"已保存"
        if self._write({ROW_WRITE_ROOT: text}):
            self._refresh_diagnostics()
        self._sync_write_root_restart_note()

    def _sync_write_root_restart_note(self, *_args) -> None:
        """重启提示只在控件里的目录与**已保存的那一份**不同时出现。

        它讲的是"这一次改动还没生效"，所以判据是"与磁盘上那一份比"（`config.get`），
        不是"文本框里有没有字"：把目录清空（= 回到默认桌面）同样是一次真改动，也要提示。
        没改动、写成功之后它必须收回去。
        """
        current = self._write_root.text().strip()
        try:
            saved = str(self.config.get("chat_agent_write_root", "") or "").strip()
        except Exception:  # noqa: BLE001 - 读不到配置时按"没有改动"处理
            saved = current
        note = self.write_root_restart_note
        wanted = current != saved
        # 这个处理器挂在 `textChanged` 上（每敲一个字都来一次），所以只在**真的翻面**时
        # 才去结算行高：`isHidden()` 说的是"这一句自己有没有被藏起来"，取反才是它当前的
        # 显隐状态（与祖先是否可见无关）。
        flipped = (not note.isHidden()) != wanted
        note.setVisible(wanted)
        if flipped:
            # 提示显隐改变本行的高：行是 Fixed 策略，父布局缓存了上一次的 sizeHint，
            # 光靠 `setVisible` 收不回去（见 `settings_rows.sync_height` 的实测）。与引擎行同一口径。
            row = self._rows_by_key.get(ROW_WRITE_ROOT)
            if row is not None:
                row.sync_height()

    # ---- 写文件授权（三档，即时写盘） ------------------------------------
    def write_trust_mode(self) -> str:
        """写文件档位：读**已经落盘**的那一份（与授权判定同一份真值）。

        回显读已提交值而不是控件值：主配置还有未保存草稿时 `reload()` 会跳过整份重读，
        内存里可能留着别人的旧值——界面得说磁盘上那一份。
        """
        from ..chat.exec_trust import write_trust_persisted

        return write_trust_persisted(self.config)

    def refresh_write_trust(self) -> None:
        """回显写文件档位（`set_tier` 不发 `chosen`，所以不会触发写盘）。"""
        self._write_trust.set_tier(self.write_trust_mode())

    def _on_write_trust_clicked(self, tier: str) -> None:
        """用户**真点击**才进来（程序回显走 `set_tier`，不经过这里）。"""
        self._apply_write_trust(str(tier))

    def _apply_write_trust(self, tier: str) -> bool:
        """当场 `set` + `save`（这一行不等页脚的「保存」），**先落盘、后生效**。

        为什么必须即时：档位是"接下来那些写要不要问你"，跟着批量保存走会出现"界面显示
        逐条确认、磁盘完全免确认"这种自相矛盾的界面。为什么"生效"在落盘之后：运行态读的
        是 `Config.persisted_get`（`exec_trust.write_trust_persisted`），所以 `set` 之后、
        `save()` 还没回来的整段时间里写的仍然是旧档位；写失败时**全程**是旧档位。

        写不进去就回退控件**并回退内存值**，提示语按**回退后的真实档位**生成。
        """
        from ..chat.exec_trust import write_tier_copy

        previous = self.write_trust_mode()
        intent = _capture_write_intent(self.config, WRITE_TRUST_ROW_KEY)
        try:
            self.config.set(WRITE_TRUST_ROW_KEY, tier)
            ok = bool(self.config.save())
        except Exception as exc:  # noqa: BLE001 - 保存失败要如实上报，不吞
            log.exception("写文件授权档位保存失败")
            restored = self._rollback_write_trust(previous, intent)
            self._on_failed(f"未保存：写配置时出错（{type(exc).__name__}）；"
                            f"现在仍是{write_tier_copy(restored)}")
            return False
        if not ok:
            restored = self._rollback_write_trust(previous, intent)
            self._on_failed(f"未保存：配置没能写到磁盘（磁盘空间或权限）；"
                            f"现在仍是{write_tier_copy(restored)}")
            return False
        self.refresh_write_trust()
        self._refresh_diagnostics()
        self._on_written()
        return True

    def _rollback_write_trust(self, previous: str, intent=None) -> str:
        """控件与内存值一起退回操作前，返回**真实生效**的档位（读已落盘那一份）。

        **回滚不是一次提交**：走"只改内存、不登记写意图"的入口并还原路由层 pending，
        否则失败回滚会留下一条"要点名写这个授权键"的意图，下一次无关保存（哪怕只存人设）
        就把磁盘强覆盖回旧档位、且没有确认。
        """
        try:
            _restore_without_intent(self.config, WRITE_TRUST_ROW_KEY, previous, intent)
        except Exception:  # noqa: BLE001 - 回退失败也要让控件显示真实方向
            log.exception("回退写文件授权档位失败（按真实档位显示）")
        self.refresh_write_trust()
        return self.write_trust_mode()

    # ---- 兼容缝（见模块文档最后一段） ------------------------------------
    def is_dirty(self) -> bool:
        """恒 False：这一页改完即写，没有"还没保存的改动"这种状态。

        **兼容 seam**：`panel.py::AssistantPanel._sync_settings_flag`按它给侧栏「设置」挂未保存
        标记，所以方法必须还在；值恒假就是即时写入的正确回答。
        """
        return False

    def activate(self) -> None:
        """面板打开这一页时调（`panel.py::AssistantPanel.open_task_log_for_session`）。**空实现**：即时写入之后没有草稿要保，
        也不需要"有草稿就别回填"那套判据；回填交给 `showEvent`。"""

    def sync_pending(self) -> None:
        """面板切回对话页时调（`panel.py::AssistantPanel.back_to_conversation`）。**空实现**：没有待保存状态可广播。"""

    def stash_pending(self) -> None:
        """面板关窗时调（`panel.py::AssistantPanel._release`）。即时写入已经提交；若模型
        写盘或加载期提交还在排队，把真实 lane 连接交给存活控制器持有到最后一笔收口。"""
        try:
            from .ai_settings_entry import host_of

            host = host_of(self)
            settings_host = getattr(host, "settings_host", None)
            window = getattr(settings_host, "_ai_window", None)
            hold = getattr(window, "_hold_connection_for_close", None)
            if callable(hold):
                hold(host)
        except Exception:  # noqa: BLE001 - 关窗收口不许因为交接连接而抛
            log.warning("关窗交接模型写盘连接失败（已忽略）", exc_info=True)

    def use_inline_layout(self) -> None:
        """宿主装配时调（`settings_host.py::SettingsHost.__init__`）。**空实现**：这一页自己就是
        `SettingsPage`（组面 + 发丝线 + 内容轴全在原语里），不再需要"把行压平"那套改造。

        **这是一个兼容 seam，不是死代码**：`settings_host.SettingsHost.__init__` 在把本页
        装进宿主时调它。留着的成本是三行文档，删掉的成本是宿主那一行要跟着改——而宿主是
        唯一的产品装配点。等宿主自己不再需要这个形状时，两处一起删。
        """


def has_stashed_draft(config) -> bool:  # noqa: ARG001 - 兼容缝，参数保留调用形状
    """恒 False：进程级草稿注册表已随草稿机制删除。

    **兼容 seam**：`panel.py::AssistantPanel._sync_settings_flag` 在没有抽屉实例时按它报"上一次关窗留下的
    草稿"（`panel.py::AssistantPanel._sync_settings_flag`）；即时写入之后不存在这种草稿，所以恒假就是正确回答。参数保留
    调用形状（`has_stashed_draft(config)`），删它就要同时改面板那一处分支。
    """
    return False


__all__ = [
    "APPROVAL_CHOICES",
    "AssistantSettingsDrawer",
    "CAPABILITY_STATES",
    "ROW_MANAGE",
    "ROW_MIGRATION",
    "ROW_RECIPES",
    "ROW_TOOLS_GATE",
    "ROW_WRITE_ROOT",
    "ROW_WRITE_TRUST",
    "WRITE_TRUST_CHOICES",
    "WRITE_TRUST_KEYS",
    "WRITE_TRUST_LABELS",
    "WRITE_TRUST_ROW_KEY",
    "approval_copy",
    "capability_inventory",
    "capability_inventory_text",
    "harness_scope_hint",
    "has_stashed_draft",
    "verify_mode_facts",
]
