# -*- coding: utf-8 -*-
"""鱼群的**只读视图**与开关读取（全自动模式后保留 legacy 兼容读取）。

新配置只写 `fishSchool: {"enabled": bool}`；旧文档里带 `roles[]` 仍可读（历史兼容与
活动坞/快照展示），但不再驱动新调度。这里保留：

* :func:`school_enabled` —— 开关的唯一判定（只有明确的 `true` 才算开）；
* 模型事实 / 价格 / 实测 / 旧角色行的只读视图（零 Qt、零磁盘、零网络、零时间）；
* 历史快照行（`role_rows(..., task_snapshot=...)`）只读执行时快照，绝不回头读今天的目录；
* 凭据状态词常量（给 `harness_session.connection_credential_states` 用）。

未知就是未知：没写价格不是 0 元，没有实测不是 0% 通过，`facts: {}` 不是"不支持"。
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
#: 与「缺密钥」是两件事——前者是用户写下的一句话，后者是拿不到。
CREDENTIAL_NOT_REQUIRED = "not_required"
#: 还没读过 / 读失败：**未知**——既不是可用，也不是缺。
CREDENTIAL_UNKNOWN = "unknown"

#: 少于这么多次尝试只算"小样本观察"（设计 §4.2 / §11.2：一次运行不能变永久标签）。
#: 它只影响**说法**，不影响任何调度决定；调这个数不会改通过率本身。
MAX_RELIABLE_ATTEMPTS = 20

#: 「没有价格」「没有实测」这两句界面文案（唯一出处；界面不许自己拼第三句）。
PRICING_UNKNOWN_TEXT = "价格未设置"
EVALUATION_UNKNOWN_TEXT = "还没有实测"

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
        return self.model_id or "未选模型"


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
        return " · ".join(parts) if parts else "未声明"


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
    """三态 → 一个词。`None` 说「未知」而不是「未声明」：false 仍读作"不支持"，
    两者不合并。"""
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
# ---------------------------------------------------------------- 读：开关
def school_enabled(document: Any) -> bool:
    """鱼群开关：只有**明确的 `true`** 才算开（`"yes"`/`1`/缺字段一律关）。"""
    school = _mapping(_mapping(document).get("fishSchool"))
    return school.get("enabled") is True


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


def role_rows(
    document: Any, *, task_snapshot: Any = None
) -> tuple[FishRoleView, ...]:
    """目录行（不可变）。给了 `task_snapshot` 就只返回那一条**历史行**。

    - `task_snapshot` 不是映射（`None` 之外）时返回空元组：一份读不懂的历史不该变成一行
      看起来正常的角色；
    - 没有角色时返回空元组（自动模式下没有手工角色目录）；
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
    "STATE_MISSING_MODEL",
    "STATE_READY",
    "STATE_UNCONFIGURED",
    "STATE_UNKNOWN",
    "evaluation_summary",
    "model_facts",
    "model_pricing",
    "role_rows",
    "school_enabled",
]
