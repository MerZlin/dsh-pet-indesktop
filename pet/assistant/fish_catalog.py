# -*- coding: utf-8 -*-
"""鱼群目录的**只读视图**：从一份已提交的连接文档读出角色、模型事实、价格与实测摘要。

设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md`
§4.1（角色目录）、§4.2（模型事实 / 价格 / 评测）、§13.1（历史行必须显示执行时快照）。
计划：`docs/plans/FISH-SCHOOL-F1-ROLE-CONFIG-2026-11-22.md` Task 2。

## 为什么是纯函数

设置页（Task 3）与将来的活动坞（F3）都要"看一眼现在配了什么、这个模型到底行不行"。如果
每一处都自己翻 JSON，就会出现两种读法：一处把 `unknown` 当不支持、另一处当支持。所以这一层
只做一件事——**文档 → 不可变视图**，零 Qt、零磁盘、零网络、零时间：

* 能力只走 `model_caps`（那三态与"不按名字猜"的规矩已经在那里定了）；
* 证据引用只是**字符串**：本模块不打开任何文件，也不扫 evidence 目录（一次运行只显示
  "小样本观察"，而不是去现场重跑）；
* 未知就是未知：没写价格不是 0 元，没有实测不是 0% 通过，`facts: {}` 不是"不支持"；
* 不暗中换模型：角色没选模型就是"还没有选"。唯一的例外是设计明写的那一条——主脑的模型
  **就是** `assistantModelRef`（不存第二份主模型真值），视图用 `model_from_main_model`
  把它标出来，让界面能说清"这一格跟着主模型走"。

## 历史行（§13.1）

给了 `task_snapshot` 就**只看快照**：当前目录改名、换模型、停用角色都不影响那一行。快照里
没有的字段显示"未知"，绝不从今天的配置反推（那等于把历史改写成现在）。价格、实测与能力
不在任务快照里，所以历史行这三项一律未知——即使今天的文档里有值。

## 谁来兜住"写坏的身份字段"

`role_rows` 的两条读法各有各的兜底来源：

* **当前目录**（`role_rows(document)`）的身份字段（`roleId`/`name`/`kind`）由**写入侧**的
  校验器保证——`config_service.rs::validate_fish_school` 拒绝空 id、空名与非枚举的职责。
  读这一层再校验一遍只会多出一份可能过期的判断；
* **历史行**（`task_snapshot`）没有写入侧今天的校验可用，所以它自己逐个点名缺口写进
  `missing`，状态落 `STATE_UNKNOWN`。

## 状态是枚举，不是形容词

一行角色永远落在 :data:`STATE_READY` / :data:`STATE_DISABLED` / :data:`STATE_UNCONFIGURED` /
:data:`STATE_MISSING_MODEL` / :data:`STATE_UNKNOWN` 之一，`missing` 同时给出机器可读的缺口
（``"model"`` / ``"connection"`` / ``"roleId"`` …）。文案由 :meth:`FishRoleView.status_text`
统一给，界面不再各写一套"未配置/不可用/待补"的同义词。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from . import model_caps
from ..token_scale import compact_tokens

# ---------------------------------------------------------------- 职责模板
KIND_COORDINATOR = "coordinator"
KIND_EXECUTOR = "executor"
KIND_PLANNER = "planner"
KIND_REVIEWER = "reviewer"
KIND_CUSTOM = "custom"

#: 内置四类，顺序就是目录里的顺序（主脑 → 力工 → 策划 → 审核）。
BUILTIN_KINDS = (KIND_COORDINATOR, KIND_EXECUTOR, KIND_PLANNER, KIND_REVIEWER)
ALL_KINDS = (*BUILTIN_KINDS, KIND_CUSTOM)

#: 四张内置角色的骨架（`roleId` 与 `kind` 同名是有意的：内置角色的 id 就是它的职责，
#: 用户不必再起名字）。**只是骨架**：写进文档之前不产生任何角色，所以这条常量是私有元组、
#: 只经 :func:`default_roles` 交出**新的**字典——调用方改不到模块里的那一份。
_DEFAULT_ROLES: tuple[tuple[str, str, str], ...] = (
    (KIND_COORDINATOR, "主脑肥鱼", KIND_COORDINATOR),
    (KIND_EXECUTOR, "力工肥鱼", KIND_EXECUTOR),
    (KIND_PLANNER, "策划肥鱼", KIND_PLANNER),
    (KIND_REVIEWER, "审核肥鱼", KIND_REVIEWER),
)

# ---------------------------------------------------------------- 行状态
STATE_READY = "ready"
STATE_DISABLED = "disabled"
STATE_UNCONFIGURED = "unconfigured"
STATE_MISSING_MODEL = "missing_model"
STATE_UNKNOWN = "unknown"

# ---------------------------------------------------------------- 凭据可用性
#: 一条连接**有没有可用的密钥**（F2 Task 3）。它与上面那些"目录状态"是**两个**事实：
#: 目录 ready 说的是"角色选了模型、那个模型在册"，凭据说的是"起进程时拿不拿得到钥匙"。
#: 两个都成立，角色才真的跑得起来；合成一个事实，就会在任意一个不成立时说错话。
CREDENTIAL_PRESENT = "present"
#: 连接上**根本没有** `credentialRef`（表单里没填凭据条目）。
CREDENTIAL_MISSING_REF = "missing_ref"
#: 有凭据条目，钥匙串里读不出值。
CREDENTIAL_MISSING_KEY = "missing_key"
#: 这条连接**不认证**（`connections[].authMode` 是 `none`）：它没有、也不需要密钥。
#: 与「缺密钥」是两件事——前者是用户写下的一句话，后者是拿不到；把前者报成后者，就会
#: 把一个跑得起来的角色说成坏的（`merged_state` 因此按"可用"处理，不新增任何文案）。
CREDENTIAL_NOT_REQUIRED = "not_required"
#: 还没读过 / 读失败：**未知**——既不是可用，也不是缺。
CREDENTIAL_UNKNOWN = "unknown"

#: 合并之后**只给屏上/提示词**用的几个状态（不落文档：凭据与额度都不是配置）。
#: 目录不是 ready 时整个合并退回目录状态（"还没选模型"不该被说成"缺密钥"）。
STATE_MISSING_KEY = "missing_key"
STATE_KEY_UNKNOWN = "key_unknown"
#: 目录 ready、有 key，但模型**没有声明**上下文窗口/最大输出——Harness 的 provider 工厂
#: 要求成对声明（`UndeclaredLimits`），所以这样的角色派出去一定失败。
STATE_MISSING_LIMITS = "missing_limits"

#: 少于这么多次尝试只算"小样本观察"（设计 §4.2 / §11.2：一次运行不能变永久标签）。
#: 它只影响**说法**，不影响任何调度决定；调这个数不会改通过率本身。
MAX_RELIABLE_ATTEMPTS = 20

#: 「没有价格」「没有实测」这两句界面文案（唯一出处；界面不许自己拼第三句）。
PRICING_UNKNOWN_TEXT = "未设置价格（不知道这个模型多少钱）"
EVALUATION_UNKNOWN_TEXT = "还没有实测（没有可核对的记录）"

_MISSING_LABELS = {
    "model": "模型",
    "connection": "连接",
    "roleId": "角色 id",
    "kind": "职责",
    "name": "显示名",
}


# ---------------------------------------------------------------- 视图
@dataclass(frozen=True)
class ModelRefView:
    """一次模型引用（连接 + 模型 + 协议）。协议留空表示"跟连接走"。"""

    connection_id: str
    model_id: str
    protocol: str = ""

    def text(self) -> str:
        model = self.model_id or "未选模型"
        return f"{self.connection_id}/{model}" if self.connection_id else model


@dataclass(frozen=True)
class ModelFactsView:
    """一个模型**说过**的能力事实（三态；`None` = 未声明，不是不支持）。"""

    context_window: int | None = None
    max_output_tokens: int | None = None
    image_input: bool | None = None
    tool_calling: bool | None = None
    thinking: bool | None = None

    def text(self) -> str:
        """披露区那一行：窗口/输出**也走屏上那把紧凑尺**（`1M` / `200k`），不摆完整整数。"""
        parts = []
        if self.context_window is not None:
            parts.append(f"上下文 {compact_tokens(self.context_window)}")
        if self.max_output_tokens is not None:
            parts.append(f"输出 {compact_tokens(self.max_output_tokens)}")
        for label, value in (
            ("图片", self.image_input),
            ("工具", self.tool_calling),
            ("思考", self.thinking),
        ):
            parts.append(f"{label} {_state_word(value)}")
        return " · ".join(parts)


@dataclass(frozen=True)
class PricingView:
    """一个模型的价目（挂在模型上，不挂在角色上）。缺项是 unknown，绝不是 0。"""

    currency: str = ""
    input_per_million: float | None = None
    output_per_million: float | None = None
    cached_input_per_million: float | None = None
    source: str = ""
    effective_at: str = ""

    def stated(self) -> bool:
        """这一块到底说没说一个价（三个档位一个都没有 = 什么都没说）。"""
        return any(
            value is not None
            for value in (
                self.input_per_million,
                self.output_per_million,
                self.cached_input_per_million,
            )
        )

    def text(self) -> str:
        parts = [
            f"输入 {_money(self.input_per_million)}",
            f"输出 {_money(self.output_per_million)}",
            f"缓存 {_money(self.cached_input_per_million)}",
        ]
        head = " / ".join(parts)
        if self.currency:
            head = f"{head} {self.currency} 每百万"
        else:
            head = f"{head} 每百万（币种未知）"
        tail = []
        if self.source:
            tail.append(f"来源 {self.source}")
        if self.effective_at:
            tail.append(f"生效 {self.effective_at}")
        return f"{head} · {' · '.join(tail)}" if tail else head


@dataclass(frozen=True)
class EvaluationView:
    """同一套任务（suite + version）的实测汇总。

    `attempts` / `successes` 是**同套同版本所有记录之和**：那是"重复跑过几次"的真实合计，
    而不是把不同套的成绩混成一个分数。`latency_ms` / `cache_hits` 取最近那一次的原始值
    （延迟不能求和），没有就是 `None`。
    """

    suite: str = ""
    version: str = ""
    scope: str = ""
    attempts: int = 0
    successes: int = 0
    runs: int = 0
    tokens: int | None = None
    latency_ms: int | None = None
    cache_hits: int | None = None
    evidence_refs: tuple[str, ...] = ()
    measured_at: str = ""

    def success_rate(self) -> float | None:
        if self.attempts <= 0:
            return None
        return self.successes / self.attempts

    @property
    def small_sample(self) -> bool:
        """尝试数够不够到"可以说一句稳定的话"（不够就只说小样本观察）。"""
        return self.attempts < MAX_RELIABLE_ATTEMPTS

    def text(self) -> str:
        rate = self.success_rate()
        percent = "—" if rate is None else _percent(rate)
        head = f"{self.attempts} 次里 {self.successes} 次通过（{percent}）"
        if self.runs > 1:
            head = f"{head} · {self.runs} 次运行合计"
        parts = [head]
        if self.small_sample:
            parts.append("小样本观察")
        if self.evidence_refs:
            parts.append(f"证据 {len(self.evidence_refs)} 条")
        else:
            parts.append("没有证据引用")
        return " · ".join(parts)


@dataclass(frozen=True)
class FishRoleView:
    """目录里的一行：角色 + 它选的模型 + 那个模型现在能说的事实。"""

    role_id: str = ""
    name: str = ""
    kind: str = ""
    enabled: bool = True
    instructions: str = ""
    state: str = STATE_UNKNOWN
    model_ref: ModelRefView | None = None
    facts: ModelFactsView | None = None
    pricing: PricingView | None = None
    evaluation: EvaluationView | None = None
    missing: tuple[str, ...] = ()
    #: 这一行的模型不是角色自己选的，而是"主脑跟着 `assistantModelRef`"（设计 §4.1）。
    model_from_main_model: bool = False
    #: 这一行来自任务快照（历史行），不是当前目录。
    from_snapshot: bool = False
    config_revision: int | None = None

    @property
    def connection_id(self) -> str:
        return self.model_ref.connection_id if self.model_ref is not None else ""

    @property
    def model_id(self) -> str:
        return self.model_ref.model_id if self.model_ref is not None else ""

    @property
    def protocol(self) -> str:
        return self.model_ref.protocol if self.model_ref is not None else ""

    @property
    def pricing_text(self) -> str:
        return self.pricing.text() if self.pricing is not None else PRICING_UNKNOWN_TEXT

    @property
    def evaluation_text(self) -> str:
        if self.evaluation is not None:
            return self.evaluation.text()
        return EVALUATION_UNKNOWN_TEXT

    @property
    def facts_text(self) -> str:
        """这一行的能力摘要；没有模型（或目录里没有它）时说「能力未知」。"""
        return self.facts.text() if self.facts is not None else "能力未知"

    def status_text(self) -> str:
        if self.state == STATE_READY:
            return f"可用 · {self.model_id}"
        if self.state == STATE_DISABLED:
            return "已停用（不影响历史任务，也不会被派单）"
        if self.state == STATE_UNCONFIGURED:
            return "还没有选模型（去模型页选一个再启用这一行）"
        if self.state == STATE_MISSING_MODEL:
            gaps = "、".join(_MISSING_LABELS.get(item, item) for item in self.missing)
            return f"引用的模型不在目录里（缺 {gaps}）· {self.model_ref.text() if self.model_ref else ''}"
        gaps = "、".join(_MISSING_LABELS.get(item, item) for item in self.missing)
        return f"执行时的角色事实未知（旧记录缺 {gaps or '字段'}）"


# ---------------------------------------------------------------- 小工具
def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return ()


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _count(value: Any) -> int | None:
    """非负整数（`True` 是 bool，不算数；`1.0` 这种整值浮点算）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and float(value).is_integer():
        return int(value) if value >= 0 else None
    return None


def _amount(value: Any) -> float | None:
    """价目里的一档：非负数字；`None` / 字符串 / 负数一律 None（unknown 不是 0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0 else None


def _state_word(value: bool | None) -> str:
    """三态 → 一个词。`None` 说「未知」而不是「未声明」：这一句会出现在设置页的行说明里，
    而那一面有自己的用词纪律（"未声明"是能力编辑器里的长句用词，不是行内摘要的词）。
    三态本身没变——`False` 仍读作"不支持"，两者不合并。"""
    if value is True:
        return "支持"
    if value is False:
        return "不支持"
    return "未知"


def _money(value: float | None) -> str:
    if value is None:
        return "未知"
    return f"{value:g}"


def _percent(rate: float) -> str:
    return f"{round(rate * 100, 1):g}%"


# ---------------------------------------------------------------- 文档索引
def _connection_list(document: Any) -> tuple[Mapping[str, Any], ...]:
    return tuple(
        connection
        for connection in _sequence(_mapping(document).get("connections"))
        if isinstance(connection, Mapping)
    )


def _index(document: Any) -> tuple[dict[tuple[str, str], Mapping[str, Any]], dict[str, str]]:
    """`(连接, 模型) → 模型对象` 与 `连接 → 协议` 两张索引（文档只读一次）。"""
    models: dict[tuple[str, str], Mapping[str, Any]] = {}
    protocols: dict[str, str] = {}
    for connection in _connection_list(document):
        connection_id = _text(connection.get("connectionId"))
        if connection_id and connection_id not in protocols:
            protocols[connection_id] = _text(connection.get("protocol"))
        for model in _sequence(connection.get("models")):
            if not isinstance(model, Mapping):
                continue
            model_id = _text(model.get("id"))
            if connection_id and model_id:
                models.setdefault((connection_id, model_id), model)
    return models, protocols


def _ref_pair(model_ref: Any) -> tuple[str, str]:
    """接受 `ModelRefView`、`{connectionId, modelId}` 或空值；读不出来就是 `("", "")`。"""
    if isinstance(model_ref, ModelRefView):
        return model_ref.connection_id, model_ref.model_id
    reference = _mapping(model_ref)
    return _text(reference.get("connectionId")), _text(reference.get("modelId"))


def _main_ref(document: Any, protocols: Mapping[str, str]) -> ModelRefView | None:
    """`assistantModelRef`（主模型的唯一真值）。读不出来就是 None，不猜。"""
    connection_id, model_id = _ref_pair(_mapping(document).get("assistantModelRef"))
    if not model_id:
        return None
    reference = _mapping(_mapping(document).get("assistantModelRef"))
    protocol = _text(reference.get("protocol")) or protocols.get(connection_id, "")
    return ModelRefView(connection_id=connection_id, model_id=model_id, protocol=protocol)


def _model_for(document: Any, model_ref: Any) -> Mapping[str, Any] | None:
    pair = _ref_pair(model_ref)
    if not all(pair):
        return None
    return _index(document)[0].get(pair)


# ---------------------------------------------------------------- 读：凭据 × 目录
def limits_declared(facts: "ModelFactsView | None") -> bool:
    """这个模型**成对**声明了上下文窗口与最大输出吗（Harness 工厂的唯一判据）。

    工厂那边缺任意一项就是 `UndeclaredLimits`（`crates/pet-harness/src/provider_factory.rs`），
    所以"派得出去"必须要求两项都在。产品侧不替它补一个数——那是 Task 2 定下的口径。
    """
    if facts is None:
        return False
    window = getattr(facts, "context_window", None)
    output = getattr(facts, "max_output_tokens", None)
    return bool(window and output and int(window) > 0 and int(output) > 0)


def merged_state(state: str, credential: str, *, limits: bool = True) -> str:
    """目录状态 + 凭据状态（+ 模型额度是否声明）→ **屏上**那一格状态（不改任何数据）。

    五条规矩：

    * 目录不是 ready ⇒ 原样返回目录状态。"还没选模型""已停用"与钥匙无关，把它们说成
      "缺密钥"只是换了个地方说错话；
    * ready + 没有 key（没凭据条目 / 读不出值）⇒ :data:`STATE_MISSING_KEY`；
    * ready + ``not_required``（这条连接不认证）⇒ 与"有 key"同一条路：没有钥匙不是它的
      缺口，报成"缺密钥"就是把一条健康的角色说成坏的；
    * ready + 读不出来 ⇒ :data:`STATE_KEY_UNKNOWN`。**未知不冒充可用**——这是复审那条
      缺陷的正面：先显示"校验过再说"的那一档，而不是先给一句乐观的话；
    * ready + 有 key，但模型没成对声明窗口/输出 ⇒ :data:`STATE_MISSING_LIMITS`
      （`limits=False`）。这一档不属于"目录状态"也不属于"凭据状态"，但它是**派不出去**
      的第三种原因，混进「可用」就是把跑不起来的角色推荐给主脑。
    """
    if state != STATE_READY:
        return state
    if credential in (CREDENTIAL_MISSING_REF, CREDENTIAL_MISSING_KEY):
        return STATE_MISSING_KEY
    if credential not in (CREDENTIAL_PRESENT, CREDENTIAL_NOT_REQUIRED):
        return STATE_KEY_UNKNOWN
    return STATE_READY if limits else STATE_MISSING_LIMITS


# ---------------------------------------------------------------- 读：给主脑的角色目录
def catalog_entries(
    document: Any, credential_states: Mapping[str, str] | None = None
) -> tuple[tuple[FishRoleView, ...], tuple[tuple[FishRoleView, str], ...]]:
    """主脑看到的角色目录：``(可派单的角色, ((角色, 为什么不能派), …))``。

    只读**已提交文档** + 凭据状态，不按名字猜、不看历史任务、不含任何密钥：

    * 鱼群关着 ⇒ 两个都空（这一段一个字都不注入，F0/F1 的旧行为因此逐字节不变）；
    * **可派单** = 目录 ready（`role_rows` 的判定：角色启用 + 模型真在目录里）**且**这条
      连接有可用的 key（`not_required` = 这条连接不认证，同样算可用）**且**那个模型成对
      声明了窗口/输出——三者缺一，Factory 就会拒（`MissingCredential` / `UndeclaredLimits`），
      推荐它等于让主脑白派一次；
    * 其余已配置角色进第二个元组，带上"为什么不能派"的那个状态词——停用、还没有选模型、
      模型不在目录里、缺密钥、密钥状态未知，五种原因分开说，不合并成一句"不可用"。

    第二个元组里的原因也是状态词（`STATE_*`），不是句子：措辞归 `prompt.role_catalog`，
    这里只说事实（同一套话既给设置页也给提示词，判据只有一份）。
    """
    if not school_enabled(document):
        return (), ()
    states = credential_states if isinstance(credential_states, Mapping) else {}
    available: list[FishRoleView] = []
    unavailable: list[tuple[FishRoleView, str]] = []
    for view in role_rows(document):
        credential = str(states.get(view.connection_id, CREDENTIAL_UNKNOWN))
        state = merged_state(view.state, credential, limits=limits_declared(view.facts))
        if state == STATE_READY:
            available.append(view)
        else:
            unavailable.append((view, state))
    return tuple(available), tuple(unavailable)


# ---------------------------------------------------------------- 读：开关与默认角色
def school_enabled(document: Any) -> bool:
    """鱼群开关：只有**明确的 `true`** 才算开（`"yes"`/`1`/缺字段一律关）。"""
    school = _mapping(_mapping(document).get("fishSchool"))
    return school.get("enabled") is True


def default_roles() -> tuple[dict[str, Any], ...]:
    """四张内置角色的**骨架**（写进文档之前不产生任何角色，见 :func:`role_rows`）。

    每次调用都返回新的字典：调用方把它们写进草稿时改字段，不该回头改到这一层。
    """
    return tuple(
        {
            "roleId": role_id,
            "name": name,
            "kind": kind,
            "modelRef": None,
            "enabled": True,
            "instructions": "",
        }
        for role_id, name, kind in _DEFAULT_ROLES
    )


# ---------------------------------------------------------------- 读：模型事实 / 价格 / 实测
def _facts_of(model: Mapping[str, Any]) -> ModelFactsView:
    facts = model.get("facts")
    return ModelFactsView(
        context_window=model_caps.limit_value(facts, model_caps.CONTEXT_WINDOW_KEY),
        max_output_tokens=model_caps.limit_value(facts, model_caps.MAX_OUTPUT_TOKENS_KEY),
        image_input=model_caps.state_of(facts, model_caps.IMAGE_KEY),
        tool_calling=model_caps.state_of(facts, model_caps.TOOL_KEY),
        thinking=model_caps.state_of(facts, model_caps.THINKING_KEY),
    )


def model_facts(document: Any, model_ref: Any) -> ModelFactsView | None:
    """一个模型的能力事实；目录里没有这条模型时返回 None（不是"未知能力"）。"""
    model = _model_for(document, model_ref)
    return None if model is None else _facts_of(model)


def _pricing_of(model: Mapping[str, Any]) -> PricingView | None:
    block = model.get("pricing")
    if not isinstance(block, Mapping):
        return None
    view = PricingView(
        currency=_text(block.get("currency")),
        input_per_million=_amount(block.get("inputPerMillion")),
        output_per_million=_amount(block.get("outputPerMillion")),
        cached_input_per_million=_amount(block.get("cachedInputPerMillion")),
        source=_text(block.get("source")),
        effective_at=_text(block.get("effectiveAt")),
    )
    return view if view.stated() else None


def model_pricing(document: Any, model_ref: Any) -> PricingView | None:
    """一个模型的价目；没有价格块（或一块什么都没写）时返回 None = 未设置。"""
    model = _model_for(document, model_ref)
    return None if model is None else _pricing_of(model)


def _usable_record(record: Any) -> Mapping[str, Any] | None:
    """一条**能读**的实测记录：有任务/版本/时间/证据，尝试数 ≥1 且成功数不超过尝试数。

    坏记录直接跳过，不参与汇总——把 `attempts: 0` 算进去会让通过率凭空变低，把没有证据的
    记录算进去就是替一句没人能核对的话背书。
    """
    if not isinstance(record, Mapping):
        return None
    suite = _text(record.get("suite"))
    version = _text(record.get("version"))
    measured_at = _text(record.get("measuredAt"))
    attempts = _count(record.get("attempts"))
    successes = _count(record.get("successes"))
    refs = tuple(
        text for text in (_text(item) for item in _sequence(record.get("evidenceRefs"))) if text
    )
    if not suite or not version or not measured_at:
        return None
    if attempts is None or attempts < 1 or successes is None or successes > attempts:
        return None
    if not refs:
        return None
    return record


def _evaluation_of(model: Mapping[str, Any], suite: str) -> EvaluationView | None:
    wanted_suite = _text(suite)
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for record in _sequence(model.get("evaluation")):
        usable = _usable_record(record)
        if usable is None:
            continue
        name = _text(usable.get("suite"))
        if wanted_suite and name != wanted_suite:
            continue
        groups.setdefault((name, _text(usable.get("version"))), []).append(usable)
    if not groups:
        return None

    def newest(records: list[Mapping[str, Any]]) -> str:
        return max(_text(record.get("measuredAt")) for record in records)

    key = max(groups, key=lambda group: (newest(groups[group]), group[0], group[1]))
    records = sorted(
        groups[key], key=lambda record: (_text(record.get("measuredAt")),)
    )
    latest = records[-1]
    attempts = sum(_count(record.get("attempts")) or 0 for record in records)
    successes = sum(_count(record.get("successes")) or 0 for record in records)
    tokens = [_count(record.get("tokens")) for record in records]
    stated_tokens = [value for value in tokens if value is not None]
    tokens_total = sum(stated_tokens) if len(stated_tokens) == len(tokens) else None
    refs: list[str] = []
    for record in records:
        for reference in _sequence(record.get("evidenceRefs")):
            text = _text(reference)
            if text and text not in refs:
                refs.append(text)
    return EvaluationView(
        suite=key[0],
        version=key[1],
        scope=_text(latest.get("scope")),
        attempts=attempts,
        successes=successes,
        runs=len(records),
        tokens=tokens_total,
        latency_ms=_count(latest.get("latencyMs")),
        cache_hits=_count(latest.get("cacheHits")),
        evidence_refs=tuple(refs),
        measured_at=_text(latest.get("measuredAt")),
    )


def evaluation_summary(
    document: Any, model_ref: Any, *, suite: str | None = None
) -> EvaluationView | None:
    """同一套任务（suite + version）的实测汇总；没有任何可用记录时返回 None。

    `suite` 给了就只看那一套；没给就取**最近测量**的那一组（同时间按 suite/version 排，
    保证同一份文档永远读出同一行，不做随机挑选）。
    """
    model = _model_for(document, model_ref)
    if model is None:
        return None
    return _evaluation_of(model, "" if suite is None else suite)


# ---------------------------------------------------------------- 读：角色目录
def _role_ref(role: Mapping[str, Any], protocols: Mapping[str, str]) -> ModelRefView | None:
    reference = _mapping(role.get("modelRef"))
    connection_id, model_id = _ref_pair(reference)
    if not model_id:
        return None
    protocol = _text(reference.get("protocol")) or protocols.get(connection_id, "")
    return ModelRefView(connection_id=connection_id, model_id=model_id, protocol=protocol)


def _document_row(
    role: Mapping[str, Any],
    *,
    models: Mapping[tuple[str, str], Mapping[str, Any]],
    protocols: Mapping[str, str],
    main_ref: ModelRefView | None,
) -> FishRoleView:
    role_id = _text(role.get("roleId"))
    name = _text(role.get("name"))
    kind = _text(role.get("kind"))
    # 没有写 `enabled` 就是启用（角色在册就是可用）；非布尔的垃圾值按同一档处理——真值
    # 只能由校验器写进文档，这一层不去猜"字符串 false 是不是 false"。
    enabled = role.get("enabled") if isinstance(role.get("enabled"), bool) else True
    instructions = role.get("instructions")
    instructions = instructions if isinstance(instructions, str) else ""
    reference = _role_ref(role, protocols)
    from_main = False
    if reference is None and kind == KIND_COORDINATOR and main_ref is not None:
        # 设计 §4.1：主脑的模型引用**就是** assistantModelRef。这不是"替它借一个模型"，
        # 而是这一格的定义；`model_from_main_model` 让界面能把这句话说出来。
        reference = main_ref
        from_main = True
    if reference is None:
        return FishRoleView(
            role_id=role_id,
            name=name,
            kind=kind,
            enabled=enabled,
            instructions=instructions,
            state=STATE_UNCONFIGURED,
            model_ref=None,
            missing=("model",),
        )
    model = models.get((reference.connection_id, reference.model_id))
    missing: list[str] = []
    if reference.connection_id not in protocols:
        missing.append("connection")
    if model is None:
        missing.append("model")
    if missing:
        return FishRoleView(
            role_id=role_id,
            name=name,
            kind=kind,
            enabled=enabled,
            instructions=instructions,
            state=STATE_MISSING_MODEL,
            model_ref=reference,
            missing=tuple(missing),
            model_from_main_model=from_main,
        )
    return FishRoleView(
        role_id=role_id,
        name=name,
        kind=kind,
        enabled=enabled,
        instructions=instructions,
        state=STATE_READY if enabled else STATE_DISABLED,
        model_ref=reference,
        facts=_facts_of(model),
        pricing=_pricing_of(model),
        evaluation=_evaluation_of(model, ""),
        model_from_main_model=from_main,
    )


def _snapshot_row(snapshot: Any) -> FishRoleView | None:
    """一条**历史行**：只讲快照里那几格，缺的就是未知（绝不回头读今天的目录）。"""
    if not isinstance(snapshot, Mapping):
        return None
    role_id = _text(snapshot.get("roleId"))
    name = _text(snapshot.get("roleName")) or _text(snapshot.get("name"))
    kind = _text(snapshot.get("kind"))
    connection_id = _text(snapshot.get("connectionId"))
    model_id = _text(snapshot.get("modelId"))
    protocol = _text(snapshot.get("protocol"))
    config_revision = _count(snapshot.get("configRevision"))
    missing: list[str] = []
    for key, value in (
        ("roleId", role_id),
        ("name", name),
        ("kind", kind),
        ("connection", connection_id),
        ("model", model_id),
    ):
        if not value:
            missing.append(key)
    reference = (
        ModelRefView(connection_id=connection_id, model_id=model_id, protocol=protocol)
        if model_id
        else None
    )
    ready = not missing
    return FishRoleView(
        role_id=role_id,
        name=name,
        kind=kind,
        enabled=True,
        instructions="",
        state=STATE_READY if ready else STATE_UNKNOWN,
        model_ref=reference,
        missing=tuple(missing),
        from_snapshot=True,
        config_revision=config_revision,
    )


def _document_rows(document: Any) -> tuple[FishRoleView, ...]:
    school = _mapping(_mapping(document).get("fishSchool"))
    raw_roles = [
        role for role in _sequence(school.get("roles")) if isinstance(role, Mapping)
    ]
    if not raw_roles:
        return ()
    models, protocols = _index(document)
    main_ref = _main_ref(document, protocols)
    rank = {kind: position for position, kind in enumerate(BUILTIN_KINDS)}

    def order(item: tuple[int, Mapping[str, Any]]) -> tuple[int, int, int]:
        position, role = item
        kind = _text(role.get("kind"))
        builtin = rank.get(kind)
        # 内置四类按职责模板排在前，其余（custom / 不认识的 kind）保持文档顺序在后。
        return (0, builtin, position) if builtin is not None else (1, 0, position)

    ordered = [role for _position, role in sorted(enumerate(raw_roles), key=order)]
    return tuple(
        _document_row(role, models=models, protocols=protocols, main_ref=main_ref)
        for role in ordered
    )


def role_view(document: Any, role: Any) -> FishRoleView:
    """**一条**角色的视图（文档里还没有它也行——设置页在保存前就要画这一行）。

    与 :func:`role_rows` 用同一套判定：主脑跟着 `assistantModelRef`、悬空引用照实标、
    价格/实测/能力只读当前文档。区别只在"角色从哪来"：这里由调用方给（草稿里的那一行）。
    """
    if not isinstance(role, Mapping):
        return FishRoleView(state=STATE_UNKNOWN, missing=("roleId",))
    models, protocols = _index(document)
    main_ref = _main_ref(document, protocols)
    return _document_row(role, models=models, protocols=protocols, main_ref=main_ref)


def role_rows(
    document: Any, *, task_snapshot: Any = None
) -> tuple[FishRoleView, ...]:
    """目录行（不可变）。给了 `task_snapshot` 就只返回那一条**历史行**。

    - `task_snapshot` 不是映射（`None` 之外）时返回空元组：一份读不懂的历史不该变成一行
      看起来正常的角色；
    - 没有角色时返回空元组（四张内置卡的骨架在 :func:`default_roles`，不在这里凭空出现）；
    - 任何形状的垃圾输入都不抛异常（界面刷新时拿到的文档可能正被另一个写者改着）。
    """
    if task_snapshot is not None:
        if not isinstance(task_snapshot, Mapping):
            return ()
        row = _snapshot_row(task_snapshot)
        return () if row is None else (row,)
    return _document_rows(document)


__all__ = [
    "ALL_KINDS",
    "CREDENTIAL_MISSING_KEY",
    "CREDENTIAL_MISSING_REF",
    "CREDENTIAL_NOT_REQUIRED",
    "CREDENTIAL_PRESENT",
    "CREDENTIAL_UNKNOWN",
    "BUILTIN_KINDS",
    "EVALUATION_UNKNOWN_TEXT",
    "EvaluationView",
    "FishRoleView",
    "KIND_COORDINATOR",
    "KIND_CUSTOM",
    "KIND_EXECUTOR",
    "KIND_PLANNER",
    "KIND_REVIEWER",
    "MAX_RELIABLE_ATTEMPTS",
    "ModelFactsView",
    "ModelRefView",
    "PRICING_UNKNOWN_TEXT",
    "PricingView",
    "STATE_DISABLED",
    "STATE_KEY_UNKNOWN",
    "STATE_MISSING_KEY",
    "STATE_MISSING_LIMITS",
    "STATE_MISSING_MODEL",
    "STATE_READY",
    "STATE_UNCONFIGURED",
    "STATE_UNKNOWN",
    "default_roles",
    "evaluation_summary",
    "model_facts",
    "limits_declared",
    "merged_state",
    "model_pricing",
    "catalog_entries",
    "role_rows",
    "role_view",
    "school_enabled",
]
