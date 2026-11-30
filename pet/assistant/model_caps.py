# -*- coding: utf-8 -*-
"""**按模型**的能力声明：三态事实、契约键、以及它们对请求的影响（零 Qt）。

## 为什么需要这一层

用户点名批评过的那处败笔（Kimi Code「能导入新模型却选不了图片/视频输入，只能文字」）
被拆成三条可核事实（`evidence/45/H0-W62-UPSTREAM-SETTINGS-SPEC` §4）：

1. 能力靠**模型名前缀猜**（`kimi-code-latest/docs/zh/configuration/providers.md:18`）；
2. 唯一修正手段是手写 TOML，而那份 schema 是 `z.array(z.string())`——无枚举、无校验，
   写错一个字符串不报错，只是静默不生效（`schema.ts:73`）；
3. 供应商管理器里**零能力编辑代码**（该文件 grep `capabilit` 计数 0）。

所以这一层立三条规矩：

* **不猜**：`None` 就是 `None`（未声明）。任何"按名字推断"的写法都不许进来。
* **三态**：每个能力是 `True`（声明支持）/ `False`（声明不支持）/ `None`（未声明）。
  未声明与"不支持"是**两件不同的事**——前者 Harness 按 unknown 处理（图片不发但会告诉
  模型有这份文件、工具照发、思考照要），后者才是明确收窄。
* **契约只认三个布尔键**：`--capabilities` 里出现未知键，`pet-providers` 直接 `Err`
  （`crates/pet-providers/src/capabilities.rs:65-66`），助手根本起不来。所以
  `videoInput` 这类键**永远不进命令行**；视频事实只落在连接目录里，并由
  `pet/video_input.py` 在附件入口如实拒收（本版 Harness 没有视频面）。
  契约里**还有一个字符串数组键**（思考档位，:data:`EFFORTS_KEY`）：它不是三态，
  走单独的函数 :func:`efforts_of`，不进 :data:`CONTRACT_KEYS`。

## 事实存在哪

`harness.connections` 文档里 `connections[i].models[j].facts`——Rust 侧
`config_service.rs::validate_connections` 明确定义过的合法形状：每条事实
`{"state": "supported"|"unsupported"|"unknown", "value": null|正整数, "source": ...}`。
这一格是**服务端认可的**按模型事实位，不是我们新发明的字段；写它还能顺带吃到服务端
`capability_facts()` 事实页的回显。

**没有第二条存储**：`harness_session.capability_args` 读的是同一份文档的同一次读
（`_connection_launch_facts` 把它一起带出来），"设置页说的"与"这一轮真正声明的"因此
不可能分叉——那是 H0-F04 记录过的那类 bug。

## 「文档里没有这条模型」与「用户说了未声明」

这两件事必须分开，否则升级老用户会静默失去图片能力：

* 文档里**没有**任何契约键（老配置的 `facts: {}`）⇒ :func:`capability_payload` 返回
  ``None`` ⇒ 调用方沿用旧声明（视觉路由那条用户勾选），行为一位不变；
* 文档里**有**契约键、只是值为 `unknown` ⇒ 返回 `{}` ⇒ 一个 `--capabilities` 都不传，
  这就是用户说的"未声明"。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

# ---------------------------------------------------------------- 契约键
#: `--capabilities` 认识的三个键（`crates/pet-providers/src/capabilities.rs:65-66`）。
#: 顺序即 `capability_payload` 的输出顺序；**不许**在这里加第四个——未知键会让 Harness
#: 直接 Err。真要有新能力，先扩那边的契约。
CONTRACT_KEYS = ("imageInput", "toolCalling", "thinking")

IMAGE_KEY = "imageInput"
TOOL_KEY = "toolCalling"
THINKING_KEY = "thinking"
#: `--capabilities` 里"这个模型接受哪些思考档位"的键（`crates/pet-providers/src/capabilities.rs`
#: 认它，值与 Rust 侧 `ReasoningEffort` 的 wire 拼写逐字相同）。
#:
#: 它**不进** :data:`CONTRACT_KEYS`，理由不是风格：那个元组喂的是
#: `capability_payload` 的**三态**判决（未声明 ⇒ 整个键不出现、值是真布尔），而档位是
#: **一条字符串数组**、而且"键不存在"（老配置，什么都别声明）与"键在但读不出档位"
#: （写坏了 ⇒ 声明为空）是两件必须分开的事。三种取值塞不进布尔三态，所以它有自己
#: 的函数 :func:`efforts_of`。
EFFORTS_KEY = "reasoningEfforts"

#: 合法的思考档位数（小写）。顺序即菜单/声明里的顺序，取值与 Rust 侧
#: `ReasoningEffort::{None,Low,Medium,High}` 的 wire 值逐字相同（`Unspecified` 不在这里：
#: 它的意思是"不传这个参数"）。
EFFORT_LEVELS = ("none", "low", "medium", "high")
#: 保留按模型存放的既有视频三态；本版只读回显，不进契约键，也不授权传输。
VIDEO_KEY = "inputVideo"
#: 数值事实的键（这一版由 `ProviderConfig` 持有并消费，见 :data:`FIELDS` 的 `consumer`）。
CONTEXT_WINDOW_KEY = "contextWindow"
MAX_OUTPUT_TOKENS_KEY = "maxOutputTokens"

STATE_SUPPORTED = "supported"
STATE_UNSUPPORTED = "unsupported"
STATE_UNKNOWN = "unknown"

SOURCE_USER = "user"
SOURCE_CATALOG = "catalog"
SOURCE_PROVIDER = "provider"
SOURCE_ABSENT = "absent"

SOURCE_LABELS = {
    SOURCE_USER: "你自己填的",
    SOURCE_PROVIDER: "接口告诉的",
    SOURCE_CATALOG: "内置目录",
    SOURCE_ABSENT: "未声明",
}

#: 界面上那一枚三态下拉的取值与文案（``data`` 就是三态本身：``None`` / ``True`` / ``False``）。
TRISTATE_CHOICES = (
    (None, "未声明（按供应商回报；图片不会被发送）"),
    (True, "支持"),
    (False, "不支持"),
)


@dataclass(frozen=True)
class FieldSpec:
    """一条能力字段：界面上写什么、落盘落到哪个键、声明之后**什么真的会变**。

    `key` 为 ``None`` 表示这一条不落进 `facts`（主键、显示名、只读来源）。
    `kind` 决定界面上给什么控件：

    * ``"text"`` —— 文本（模型 id / 显示名）；
    * ``"locked"`` —— 恒真且不可关（文本输入永远可发，照 zcode 的锁法）；
    * ``"tristate"`` —— 三态下拉（未声明 / 支持 / 不支持）；
    * ``"readonly_tristate"`` —— 只读回显既有三态；
    * ``"number"`` —— 数值事实（这一版由 `ProviderConfig` 持有，这一页只读回显）；
    * ``"derived"`` —— 只读展示（来源）。
    """

    field: str
    key: str | None
    kind: str
    default: Any
    label: str
    consumer: str


#: 规格 §4.2.1 的字段表（逐条可核；`:data:` 与界面/落盘一一对应）。
#:
#: 2026-11-23（AUTO-MODEL Task B）：**普通路径不再让用户填技术参数**。
#: * 「最大输出」整条从表里删除：它完全自动（元数据上限与本次剩余取小，见 Task A）；
#: * 三个三态能力改成 ``kind="auto"``：由接口回报（`source=provider`）或内置目录
#:   （`source=catalog`）自动填，页面不再给下拉——"这个模型能不能看图"不该是用户的作业；
#: * 只剩「上下文窗口」是 ``kind="number"``，而且**只有自动链失败时**才出现（可选覆盖）。
FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec("id", None, "text", "", "模型",
              "请求体的 model 字段：写什么发什么，不做前缀猜测"),
    FieldSpec("display_name", None, "text", "", "显示名",
              "只影响这一页的列表（空 = 用模型 id）"),
    FieldSpec("input_text", None, "locked", True, "文本输入",
              "恒真、界面锁定：永远可以发文本"),
    FieldSpec("input_image", IMAGE_KEY, "auto", None, "能看图吗",
              "自动：接口回报 / 内置目录；写到 `facts.imageInput`，驱动 `--capabilities`"),
    FieldSpec("tool_calling", TOOL_KEY, "auto", None, "能调工具吗",
              "自动：接口回报 / 内置目录；未声明时 Harness 照发工具"),
    FieldSpec("thinking", THINKING_KEY, "auto", None, "能思考吗",
              "自动：接口回报 / 内置目录；未声明时照要思考"),
    FieldSpec("context_window", CONTEXT_WINDOW_KEY, "number", None, "上下文窗口",
              "`--context-window`：自动识别失败时的一次性覆盖（可选）"),
    FieldSpec("input_video", VIDEO_KEY, "readonly_tristate", None, "视频输入",
              "`facts.inputVideo` 只读回显；本版 Harness 没有视频输入面，不进入传输"),
    FieldSpec("source", None, "derived", SOURCE_ABSENT, "能力来源",
              "这一页的「来源」行，只读"),
)

#: 「视频这件事本版能做什么」那句话的**出处搬到了** `pet/video_input.py`
#: （`DECLARATION_CAVEAT`）。搬家的理由：G6 之后视频有两个消费方（设置页那一行与
#: 附件入口的拒收），一句话只能有一个定义处，而附件那一侧在 `pet/chat/`，不该反向
#: import 助手设置页。这里保留一个转出函数，既有调用方（与本文件的读者）不用改名字。
def video_fact_text() -> str:
    """「视频输入」那一行的说明（唯一出处在 `pet/video_input.py`）。"""
    from ..video_input import DECLARATION_CAVEAT

    return DECLARATION_CAVEAT


# ---------------------------------------------------------------- 读
def _entry(facts: Mapping[str, Any] | None, key: str) -> Any:
    if not isinstance(facts, Mapping):
        return None
    return facts.get(key)


def state_of(facts: Mapping[str, Any] | None, key: str) -> bool | None:
    """一条事实的三态：``True`` / ``False`` / ``None``（未声明或读不懂）。

    读不懂的值按"未声明"处理而**不是**按"不支持"：`false` 会让 Harness 收窄能力，
    而"这一格写坏了"根本推不出"这个模型不行"。
    """
    entry = _entry(facts, key)
    if isinstance(entry, bool):
        return entry
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("state")
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    if text == STATE_SUPPORTED:
        return True
    if text == STATE_UNSUPPORTED:
        return False
    return None


def source_of(facts: Mapping[str, Any] | None, key: str) -> str:
    """一条事实的来源（``user`` / ``catalog`` / ``absent``）；写坏了照实说写坏了。"""
    entry = _entry(facts, key)
    if not isinstance(entry, Mapping):
        return SOURCE_ABSENT if entry is None else str(entry)
    return str(entry.get("source") or SOURCE_ABSENT)


def declared_limit(value) -> int | None:
    """一段输入 / 配置值 → 正整数上限；读不懂一律 ``None``（不折成 0）。

    归一交给 `pet.chat.models._declared_limit`——"什么算一个合法上限"全仓只有那一份判断
    （裸整数、整值浮点、可解析文本收；``bool`` / ``0`` / 负数 / 小数 / 空串一律 None）。
    这里是那份判断的**公开入口**：设置页要判一个数值输入框里的字，不该去 import 私有名
    （复制一份判断就是第二个真源）。
    """
    from ..chat.models import _declared_limit

    return _declared_limit(value)


def limit_value(facts: Mapping[str, Any] | None, key: str) -> int | None:
    """一条**数值**事实 → 正整数；未声明 / 读不懂一律 ``None``（不折成 0）。

    接受两种既有形状：裸整数（``{"contextWindow": 64000}``）与带 ``value`` 的事实项
    （``{"contextWindow": {"state": "supported", "value": 64000}}``）。归一交给
    `pet.chat.models._declared_limit`——"什么算一个合法上限"全仓只有那一份判断，这里
    只负责把两种形状拆成同一个值。
    """
    entry = _entry(facts, key)
    if isinstance(entry, Mapping):
        entry = entry.get("value")

    return declared_limit(entry)


def declared_keys(facts: Mapping[str, Any] | None) -> tuple[str, ...]:
    """这条模型**被明写过**的契约键（顺序同 :data:`CONTRACT_KEYS`）。"""
    if not isinstance(facts, Mapping):
        return ()
    return tuple(key for key in CONTRACT_KEYS if key in facts)


def capability_payload(facts: Mapping[str, Any] | None) -> dict[str, bool] | None:
    """这条模型的能力声明 → `--capabilities` 的 JSON 体。

    三种回答，一个都不许合并：

    * ``None`` —— 这条模型**没有**任何契约键（老配置的 `facts: {}`）⇒ 调用方沿用旧声明
      （视觉路由那条用户勾选），行为一位不变；
    * ``{}`` —— 用户明写过，但每一项都是"未声明" ⇒ **一个 `--capabilities` 都不传**
      （Harness 的缺省就是 unknown：图片不发、工具照发、思考照要）；
    * ``{...}`` —— 只写**声明过的**那几项，值是真布尔（`capabilities.rs:172-188` 认
      `true`/`false`）。未声明的键整个不出现，也不写 `"unknown"`——不写更不容易被读成
      "声明过"。
    """
    keys = declared_keys(facts)
    if not keys:
        return None
    payload: dict[str, bool] = {}
    for key in keys:
        state = state_of(facts, key)
        if state is not None:
            payload[key] = bool(state)
    return payload


def efforts_of(facts: Mapping[str, Any] | None) -> tuple[str, ...] | None:
    """这条模型声明过哪些思考档位；**三种回答，一个都不许合并**。

    * ``None`` —— `facts` 里**根本没有** :data:`EFFORTS_KEY` 这个键（老配置）⇒
      调用方什么都别声明，命令行一个字节都不变；
    * ``()`` —— 键在，但读不出任何合法档位（写坏了 / 空列表）⇒ 声明为空，等于
      "这个模型不声明档位"（Rust 侧因此不会把任何一档写进请求）；
    * ``("low", "high")`` —— 声明过的档位，**顺序照文档里的顺序**，只保留
      :data:`EFFORT_LEVELS` 里的小写值，重复的只留第一次。

    接受的形状（都是既有配置里真的会出现的写法）：``{"value": ["low","high"]}``、
    ``{"value": "low,high"}``、裸列表 ``["low","high"]``、裸字符串 ``"low,high"``。
    读不懂的**元素**丢掉而不是整条作废——一份写坏了半格的事实不该让整个模型失声。
    """
    if not isinstance(facts, Mapping) or EFFORTS_KEY not in facts:
        return None
    entry = facts.get(EFFORTS_KEY)
    if isinstance(entry, Mapping):
        entry = entry.get("value")
    if isinstance(entry, str):
        candidates: Iterable[Any] = entry.split(",")
    elif isinstance(entry, (list, tuple)):
        candidates = entry
    else:
        candidates = ()
    levels: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        text = item.strip().lower()
        if text in EFFORT_LEVELS and text not in levels:
            levels.append(text)
    return tuple(levels)


# ---------------------------------------------------------------- 自动事实（provider / 目录）
#: `/models` 一条记录里"上下文窗口"的键名——**与 Rust 侧同一组拼写**
#: （`crates/pet-providers/src/limits.rs:200-243`）。顺序即优先级。
WINDOW_SPELLINGS = ("context_length", "max_context_length", "max_model_len",
                    "inputTokenLimit")
#: "最大输出"的键名（`top_provider.max_completion_tokens` 是 OpenRouter 的嵌套形状）。
OUTPUT_SPELLINGS = ("max_completion_tokens", "outputTokenLimit")


def _first_positive(entry: Mapping[str, Any], keys) -> int | None:
    for key in keys:
        limit = declared_limit(entry.get(key))
        if limit is not None:
            return limit
    return None


def provider_facts(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    """`/models` 的一条记录 → 事实字典（每条 `source: provider`）。**读不到就不写。**

    这是"端点自己说了什么"的唯一读法，拼写与 Rust 侧那份名单一致：
    OpenRouter / vLLM / LM Studio 用 `context_length` / `max_model_len` /
    `max_context_length`，Gemini 用 `inputTokenLimit` / `outputTokenLimit`，
    OpenRouter 的输出上限在 `top_provider.max_completion_tokens`。

    能力只收**端点明确声明**的那几项（OpenRouter 的 `architecture.input_modalities` 与
    `supported_parameters`）：没有这个键就当没说，绝不按模型名推。
    """
    if not isinstance(entry, Mapping):
        return {}
    facts: dict[str, Any] = {}
    window = _first_positive(entry, WINDOW_SPELLINGS)
    if window is not None:
        facts[CONTEXT_WINDOW_KEY] = {"value": window, "source": SOURCE_PROVIDER}
    output = _first_positive(entry, OUTPUT_SPELLINGS)
    if output is None:
        nested = entry.get("top_provider")
        if isinstance(nested, Mapping):
            output = declared_limit(nested.get("max_completion_tokens"))
    if output is not None:
        facts[MAX_OUTPUT_TOKENS_KEY] = {"value": output, "source": SOURCE_PROVIDER}
    architecture = entry.get("architecture")
    if isinstance(architecture, Mapping):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list):
            names = {str(item).strip().lower() for item in modalities}
            facts[IMAGE_KEY] = {
                "state": state_name("image" in names), "source": SOURCE_PROVIDER}
    parameters = entry.get("supported_parameters")
    if isinstance(parameters, list):
        names = {str(item).strip().lower() for item in parameters}
        facts[TOOL_KEY] = {
            "state": state_name("tools" in names or "tool_choice" in names),
            "source": SOURCE_PROVIDER}
        facts[THINKING_KEY] = {
            "state": state_name("reasoning" in names or "include_reasoning" in names),
            "source": SOURCE_PROVIDER}
    return facts


#: 自动来源之间的优先级：端点实时回报比随包目录新（目录是发版时冻结的）。
def _auto_rank(fact) -> int:
    """一条既有事实"有多硬"：用户 > 端点 > 目录 > 未声明。"""
    source = str(fact.get("source") or "") if isinstance(fact, Mapping) else ""
    if source == SOURCE_USER:
        return 3
    if source == SOURCE_PROVIDER:
        return 2
    if source == SOURCE_CATALOG:
        return 1
    return 0


def merge_facts(existing: Mapping[str, Any] | None, *, provider=None, catalog=None,
                ) -> tuple[dict[str, Any], tuple[str, ...]]:
    """把自动来源并进**用户/既有事实**，返回 ``(新事实, 这次真的补/改的键)``。

    优先级是硬的（`_auto_rank`）：**用户显式值永远不被覆盖**；端点实时回报可以改掉
    旧的端点/目录值（它更新）；目录只填空缺（不抢端点的位置、更不抢用户的）。
    读不懂的旧值也当"未声明"处理（占着位置但不硬）。

    先算出"自动来源里每个键最终该是哪个值"（端点压过目录），再与既有值比一次——
    这样同一格不会被两条自动来源各记一次"改过"。
    """
    merged = dict(existing) if isinstance(existing, Mapping) else {}
    best: dict[str, Any] = {}
    for block in (catalog or {}, provider or {}):
        if not isinstance(block, Mapping):
            continue
        for key, fact in block.items():
            if isinstance(fact, Mapping) and _auto_rank(fact) > _auto_rank(best.get(key)):
                best[key] = fact
    changed: list[str] = []
    for key, fact in best.items():
        current = merged.get(key)
        if current == fact:
            continue
        if _auto_rank(current) >= _auto_rank(fact) and _auto_rank(current) == 3:
            continue  # 用户说过的话最大
        merged[key] = dict(fact)
        changed.append(key)
    return merged, tuple(changed)


def merge_rows(rows, *, provider=None, catalog=None,
               ) -> tuple[list, tuple[tuple[str, str], ...]]:
    """按**模型行**合并自动事实，返回 ``(新行, [(模型 id, 补/改的键), …])``。

    `provider` / `catalog` 都是 ``{model id: facts}``：前者是 `/models` 的实时回报，
    后者是随包目录。优先级在 `merge_facts` 里（用户 > 端点 > 目录）。
    """
    result: list = []
    changed: list[tuple[str, str]] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            result.append(row)
            continue
        model_id = str(row.get("id") or "").strip()
        provider_facts = (provider or {}).get(model_id) or {}
        catalog_facts = (catalog or {}).get(model_id) or {}
        merged, filled = merge_facts(row.get("facts"), provider=provider_facts,
                                     catalog=catalog_facts)
        if not filled:
            # 没补没改：**逐字返回**同一行（一次保存不该把别人写的来源改写一遍）
            result.append(row)
            continue
        changed.extend((model_id, key) for key in filled)
        result.append(dict(row, facts=merged))
    return result, tuple(changed)


# ---------------------------------------------------------------- 写
def state_name(value: bool | None) -> str:
    if value is True:
        return STATE_SUPPORTED
    if value is False:
        return STATE_UNSUPPORTED
    return STATE_UNKNOWN


def write_state(facts: Mapping[str, Any] | None, key: str, value: bool | None,
                *, source: str = SOURCE_USER) -> dict[str, Any]:
    """写一条三态进事实表（返回**新**字典，不改入参）。

    取值没变时**原样保留**旧的那条：一次保存不该把"供应商回报"的来源改写成"用户声明"
    ——用户这一次什么都没说。取值变了才动 `source`，因为那时它确实是用户说的。
    """
    base = dict(facts) if isinstance(facts, Mapping) else {}
    current = state_of(base, key)
    if key in base and current == value:
        return base
    entry = base.get(key)
    entry = dict(entry) if isinstance(entry, Mapping) else {}
    entry["state"] = state_name(value)
    entry["source"] = source
    base[key] = entry
    return base


# ---------------------------------------------------------------- 界面文案
def image_badge(value: bool | None) -> str:
    """一个模型的图片能力徽标（三档都**有字**，不留空——空着会被读成"没这条"）。"""
    if value is True:
        return "图片 ✓（能看图）"
    if value is False:
        return "图片 ✗（不能看图）"
    return "图片 ?（未声明）"


def image_summary(rows: Iterable[tuple[str, Mapping[str, Any] | None]]) -> str:
    """「每个模型能不能看图」的一览：逐条点名 + 徽标，一眼扫完。"""
    parts = []
    for model_id, facts in rows:
        name = str(model_id or "").strip()
        if not name:
            continue
        parts.append(f"{name}：{image_badge(state_of(facts, IMAGE_KEY))}")
    return "　".join(parts)


def source_text(facts: Mapping[str, Any] | None) -> str:
    """「来源」那一行：逐个能力说清这个结论是从哪来的（没有来源的能力陈述就是口号）。

    三态是未声明时这一行就说"未声明"——写"用户声明"会让人以为用户表过态（新建模型时
    三态是被登记动作顺带写下的 unknown，不是用户勾过的一档）。
    """
    parts = []
    for key, label in ((IMAGE_KEY, "图片"), (TOOL_KEY, "工具"), (THINKING_KEY, "思考"),
                       (VIDEO_KEY, "视频")):
        if not (isinstance(facts, Mapping) and key in facts):
            parts.append(f"{label}：未声明")
            continue
        if state_of(facts, key) is None:
            parts.append(f"{label}：未声明")
            continue
        name = source_of(facts, key)
        parts.append(f"{label}：{SOURCE_LABELS.get(name, name)}")
    return "；".join(parts)
