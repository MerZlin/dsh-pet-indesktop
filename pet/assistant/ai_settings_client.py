# -*- coding: utf-8 -*-
"""「AI 与助手」设置面板的客户端（**Qt-free**）。

面板（`pet/assistant/ai_settings.py`）只画控件，所有"这次保存到底成没成"的判据都在
这里，因为这个模块可以在没有窗口的情况下被测。它守三件事：

1. **草稿不等于生效。** 保存只在服务端回执之后才更新画面上的 revision；CAS 冲突时
   草稿**原样留给用户**，并附上服务端当前文档与逐字段差异，交给用户决定。
2. **丢回执不盲发第二次。** 每次保存带一个 `mutationId`；回执丢了就用**同一个**
   id 重试，服务端按 id 查原结果（`replayed=true`），不会写两次。
3. **不替用户编造。** 服务端 schema 说哪些协议能选、哪些项在「高级」层，面板照办；
   客户端不维护第二份白名单，也不把 `execTier`/`beforeTurn` 这类内部词直接端给用户
   ——映射表在这里，用户读到的是"能做到哪一步"，不是 token/approval 术语。

`_call` 的依赖是一个只有 `call(method, params)` 的对象（`HarnessClient` 满足它，
测试里用替身），所以这个模块不 import 任何 transport。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

log = logging.getLogger(__name__)

#: 端点回报的窗口/输出/能力怎么读，只有 `model_caps.provider_facts` 一份
#: （拼写与 Rust 侧 `limits.rs` 同一组；这里不复制第二张表）。
from . import model_caps  # noqa: E402  (放在常量之前：本模块只用到它一个函数)

#: 面板的两页，与服务端 namespace 一一对应。
PAGE_MODELS = "harness.connections"
PAGE_EXECUTION = "harness.execution"

#: `activation` → 用户读到的一句话。这是**唯一**一处把内部词翻成人话。
ACTIVATION_COPY = {
    "applied": "已生效",
    "next_turn": "下一回合生效",
    "restart_required": "重启后生效",
}

#: 执行档 → 用户关心的是"能做到哪一步"，不是档位名。
#:
#: `host-auto` 那一行跟 `harness_session.exec_tier_copy` 同步改过一次：这一档真的放开了
#: 工作区外（`docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §3.3/§3.5），所以
#: "能读写工作区外"必须出现在这里，否则面板与真实能力各说一件事。
EXEC_TIER_COPY = {
    "read-only": "只读：能看，不能改、不能跑命令",
    "workspace": "工作区协作：能改当前工作区，能跑 Python / Node / 测试，每条命令问你一次",
    "host-auto": "完全开放：授权范围内的读写与执行不逐项询问；凭据与系统敏感目录直接拒绝",
}

#: 审批档 → 一句话。
APPROVAL_COPY = {
    "ask": "动手前先问我",
    "allow": "不用问，直接做",
    "deny": "一律不做",
}


class AiSettingsError(RuntimeError):
    """设置面板能理解的一类失败（携带服务端的 errors 列表）。"""

    def __init__(self, message: str, *, errors: list[Mapping[str, Any]] | None = None):
        super().__init__(message)
        self.errors = [dict(row) for row in (errors or [])]

    def message_for(self, path: str) -> str:
        """某个字段上的第一句错误（面板放在控件旁边），没有就空串。"""
        for row in self.errors:
            if str(row.get("path", "")) == path:
                return str(row.get("message", ""))
        return ""


def new_mutation_id(prefix: str = "mutation:settings") -> str:
    """一次保存的稳定身份：重试要复用它，所以它不能是"每次调用都换一个"。"""
    return f"{prefix}:{uuid.uuid4().hex}"


@dataclass
class FieldDifference:
    path: str
    draft: Any
    current: Any


@dataclass
class SaveResult:
    """一次保存的结局：要么提交了，要么冲突了（两者都不是错误）。"""

    committed: bool
    namespace: str
    revision: int = 0
    document: dict[str, Any] = field(default_factory=dict)
    activation: str = ""
    replayed: bool = False
    revoke_immediate: bool = False
    current_revision: int = 0
    current_document: dict[str, Any] = field(default_factory=dict)
    draft: dict[str, Any] = field(default_factory=dict)
    differences: list[FieldDifference] = field(default_factory=list)

    @property
    def activation_copy(self) -> str:
        return ACTIVATION_COPY.get(self.activation, self.activation or "")

    def difference_text(self) -> str:
        """冲突时给用户看的一行摘要（逐字段留给明细层）。"""
        if not self.differences:
            return ""
        names = "、".join(row.path for row in self.differences[:3])
        more = f" 等 {len(self.differences)} 项" if len(self.differences) > 3 else ""
        return f"别人的修改已经生效（{names}{more}）；你的改动没被写进去，还留着。"


@dataclass
class Draft:
    """用户正在编辑的一份文档，以及它是从哪个 revision 长出来的。"""

    namespace: str
    document: dict[str, Any]
    revision: int
    mutation_id: str = ""

    @classmethod
    def blank(cls, namespace: str) -> "Draft":
        return cls(namespace=namespace, document={}, revision=0, mutation_id=new_mutation_id())

    def ensure_mutation_id(self) -> str:
        """一次编辑 = 一个 mutationId，直到它成功。

        重试必须带同一个 id：换一个 id 再发一次，就是"盲发第二次"，服务端会照它再
        写一遍。
        """
        if not self.mutation_id:
            self.mutation_id = new_mutation_id()
        return self.mutation_id

    def mark_committed(self, revision: int) -> None:
        self.revision = int(revision)
        self.mutation_id = ""


class AiSettingsClient:
    """把 `config.*` / `runtime.describe` 变成面板要的几件事。"""

    def __init__(self, connection: Any, *, config: Any = None):
        self._connection = connection
        self._config = config
        self._schema: dict[str, Any] | None = None

    @property
    def connection(self):
        return self._connection

    # --------------------------------------------------------------- 读
    def schema(self) -> dict[str, Any]:
        if self._schema is None:
            reply = self._call("config.schema", {})
            self._schema = dict(reply or {})
        return self._schema

    def protocols(self) -> list[str]:
        """这一版**真的能编码**的协议。面板只列这些。"""
        return [str(item) for item in self.schema().get("protocols") or []]

    def namespace_spec(self, namespace: str) -> dict[str, Any]:
        for entry in self.schema().get("namespaces") or []:
            if entry.get("id") == namespace:
                return dict(entry)
        return {}

    def fields(self, namespace: str, *, disclosure: str | None = None) -> list[dict[str, Any]]:
        rows = [dict(row) for row in self.namespace_spec(namespace).get("fields") or []]
        if disclosure is None:
            return rows
        return [row for row in rows if row.get("disclosure") == disclosure]

    def search(self, needle: str) -> list[dict[str, Any]]:
        """高级项折叠但可搜索：命中靠服务端给的别名，不靠面板自己编同义词。"""
        text = needle.strip().lower()
        if not text:
            return []
        hits: list[dict[str, Any]] = []
        for namespace in self.schema().get("namespaces") or []:
            for row in namespace.get("fields") or []:
                haystack = [str(row.get("title", "")), str(row.get("path", ""))]
                haystack.extend(str(alias) for alias in row.get("searchAliases") or [])
                if any(text in item.lower() for item in haystack):
                    hit = dict(row)
                    hit["namespace"] = namespace.get("id")
                    hits.append(hit)
        return hits

    def load(self, namespace: str) -> Draft:
        try:
            reply = dict(self._call("config.get", {"namespace": namespace}) or {})
        except Exception:
            # 设置页不该因为对话引擎离线就看不到本机已有配置。这里只读 store，
            # 写入仍严格走下面的 config.patch，绝不新增第二个 SQLite 写者。
            local = self._load_local(namespace)
            if local is not None:
                return local
            raise
        return Draft(
            namespace=namespace,
            document=dict(reply.get("document") or {}),
            revision=int(reply.get("revision") or 0),
        )

    def _load_local(self, namespace: str) -> Draft | None:
        if self._config is None:
            return None
        import json
        import sqlite3
        from pathlib import Path

        from .harness_session import harness_root

        database = Path(harness_root(self._config)) / "harness.sqlite3"
        if not database.is_file():
            return None
        try:
            with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as store:
                columns = {row[1] for row in store.execute("PRAGMA table_info(config_documents)")}
                selected = "document, revision" if "revision" in columns else "document"
                row = store.execute(
                    f"SELECT {selected} FROM config_documents WHERE namespace = ?",
                    (namespace,),
                ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        document = json.loads(row[0])
        return Draft(namespace, document=dict(document), revision=int(row[1] if len(row) > 1 else 0))

    def validate(self, namespace: str, document: Mapping[str, Any]) -> list[dict[str, Any]]:
        reply = dict(
            self._call("config.validate", {"namespace": namespace, "document": dict(document)})
            or {}
        )
        return [dict(row) for row in reply.get("errors") or []]

    def describe(self, session_id: str | None) -> dict[str, Any]:
        """这一回合**真的**会怎么跑（工具、允许集合、模型、执行档）。"""
        params: dict[str, Any] = {}
        if session_id:
            params["sessionId"] = session_id
        return dict(self._call("runtime.describe", params) or {})

    # --------------------------------------------------------------- 写
    def _with_required_workspace(self, draft: Draft) -> dict[str, Any]:
        """执行文档的 `workspace` 是必填项：草稿里没有就用服务端报的那一份补上。

        为什么必须补：`validate_execution` 对缺 `workspace` 的候选文档回
        `missing: choose a workspace`，所以一个新配置档的**第一次**保存如果没有它，
        整次保存会被拒——用户看到的是"设置没有通过校验"，而他没有填错任何东西。
        """
        from .harness_config import ensure_workspace

        patch = dict(draft.document)
        if draft.namespace != PAGE_EXECUTION:
            return patch
        described: dict[str, Any] = {}
        try:
            described = self.describe(None)
        except Exception:  # noqa: BLE001 - 读不到快照就交给服务端校验，不自己编
            described = {}
        workspace_root = str(described.get("workspaceRoot") or "")
        patch.update(ensure_workspace(patch, described=described, workspace_root=workspace_root))
        return patch

    def save(self, draft: Draft, *, retry: bool = True) -> SaveResult:
        """提交一份草稿。

        `retry=True` 表示"回执可能丢了"：同一个 mutationId 再发一次。服务端按 id 返回
        原结果（`replayed=true`），所以这是安全的，而"换一个新 id 重发"永远不安全。
        """
        mutation_id = draft.ensure_mutation_id()
        params = {
            "namespace": draft.namespace,
            "expectedRevision": draft.revision,
            "patch": self._with_required_workspace(draft),
            "mutationId": mutation_id,
        }
        reply = self._call("config.patch", params)
        result = self._interpret(draft, reply)
        if not result.committed and retry:
            # 冲突不是可以靠重试消掉的东西：重试解决的是"回执丢了"，不是"别人先写了"。
            return result
        return result

    def save_with_receipt_retry(self, draft: Draft, *, attempts: int = 2) -> SaveResult:
        """回执丢失的显式重试路径：**同一个** mutationId 再发，直到拿到答复。

        只重试协议/传输层失败（`_call` 抛异常）；服务端给出的冲突是答案，不重试。
        """
        mutation_id = draft.ensure_mutation_id()
        last: BaseException | None = None
        for attempt in range(max(1, attempts)):
            try:
                result = self.save(draft, retry=False)
                draft.mark_committed(result.revision) if result.committed else None
                return result
            except AiSettingsError:
                # 服务端**答复**了（字段非法、后端不服务配置……）：这不是"回执丢了"，
                # 再发一次只会得到同一句拒绝。原样抛给界面。
                raise
            except Exception as exc:  # noqa: BLE001 - 传输层失败要重试，其他照抛
                last = exc
                log.warning(
                    "config.patch 第 %s 次没有回执（mutationId=%s）：按原 id 重试，不换 id",
                    attempt + 1,
                    mutation_id,
                )
        assert last is not None
        raise last

    def rebase_after_conflict(self, draft: Draft, result: SaveResult) -> None:
        """冲突之后让用户能"以我的为准"再存一次。

        冲突不写盘，所以草稿还在；但它长在一个过期的 revision 上，直接再点保存只会再冲突
        一次。这里把草稿的基线挪到胜出的那个 revision，并换一个新的 mutation id ——
        **这是一个新的请求**，不是重试（重试用同一个 id，这里内容没变但基线变了）。
        """
        if result.committed:
            raise ValueError("a committed save is not a conflict")
        draft.revision = int(result.current_revision)
        draft.mutation_id = new_mutation_id()

    def _interpret(self, draft: Draft, reply: Any) -> SaveResult:
        payload = dict(reply or {})
        kind = str(payload.get("kind", ""))
        if kind == "config.patch.conflict":
            # 草稿原样留着：用户不该因为别人先保存就丢掉自己刚写的东西。
            return SaveResult(
                committed=False,
                namespace=str(payload.get("namespace", draft.namespace)),
                current_revision=int(payload.get("currentRevision") or 0),
                current_document=dict(payload.get("currentDocument") or {}),
                draft=dict(payload.get("draft") or draft.document),
                differences=[
                    FieldDifference(
                        path=str(row.get("path", "")),
                        draft=row.get("draft"),
                        current=row.get("current"),
                    )
                    for row in payload.get("differences") or []
                ],
            )
        document = dict(payload.get("document") or {})
        revision = int(payload.get("revision") or 0)
        draft.document = document
        # A commit ends this edit whichever way it arrived: the revision the server
        # answered with is the one the draft now stands on, and the next save needs a
        # fresh mutation id.
        draft.mark_committed(revision)
        return SaveResult(
            committed=True,
            namespace=str(payload.get("namespace", draft.namespace)),
            revision=revision,
            document=document,
            activation=str(payload.get("activation") or ""),
            replayed=bool(payload.get("replayed")),
            revoke_immediate=bool(payload.get("revokeImmediate")),
        )

    # --------------------------------------------------------------- 迁移
    def legacy_values(self, config: Any) -> list[dict[str, Any]]:
        """旧键 → 导入请求的搬运工（判据在 Rust：它决定每个键去哪儿）。

        只搬运**存在**的键并带上来源：缺键不能变成"用户设了默认值"，那会替用户下一
        个他没说过的决定。
        """
        rows: list[dict[str, Any]] = []
        for key in LEGACY_KEYS:
            value = _config_get(config, key)
            if value is None:
                continue
            rows.append({"key": key, "value": value, "source": "config.json"})
        return rows

    # --------------------------------------------------------------- 内
    def _call(self, method: str, params: Mapping[str, Any]) -> Any:
        try:
            return self._connection.call(method, params)
        except Exception as exc:  # noqa: BLE001 - 统一翻译成面板能显示的一类错误
            errors = _errors_from_exception(exc)
            if errors:
                raise AiSettingsError("设置没有通过校验", errors=errors) from exc
            if _rpc_code(exc) == -32601:
                # 后端不服务配置时回 `-32601 + implementedIn`（契约 §3）。面板说人话，
                # 不把 JSON-RPC 号端给用户。
                raise AiSettingsError(
                    "当前执行引擎不提供设置；"
                    "如果引擎关着，先在设置里把它打开"
                ) from exc
            raise


#: 旧配置里与执行政策有关的键（顺序即导入顺序）。`*_trust_mode` 与
#: `assistant_harness_verify` 在新链里由注册表与 HostWiring 决定，搬过去没有落点，
#: Rust 侧会记成"认识但不携带"，这里照样送去，让它如实记账。
LEGACY_KEYS = (
    "assistant_harness_exec_tier",
    "assistant_harness_approval",
    "assistant_harness_timeout",
    "assistant_harness_root",
    "assistant_harness_verify",
    "chat_agent_exec",
    "chat_agent_tool_rounds",
    "chat_agent_exec_trust_mode",
    "chat_agent_write_trust_mode",
)


def _errors_from_exception(exc: BaseException) -> list[dict[str, Any]]:
    data = getattr(exc, "data", None)
    if isinstance(data, Mapping):
        rows = data.get("errors")
        if isinstance(rows, list):
            return [dict(row) for row in rows if isinstance(row, Mapping)]
    return []


def _rpc_code(exc: BaseException) -> int | None:
    """服务端给的 JSON-RPC 码（沿 `__cause__` 找，因为连接层会包一层）。"""
    seen: BaseException | None = exc
    while seen is not None:
        code = getattr(seen, "code", None)
        if isinstance(code, int):
            return code
        seen = seen.__cause__
    return None


def _implemented_in(exc: BaseException) -> str:
    seen: BaseException | None = exc
    while seen is not None:
        data = getattr(seen, "data", None)
        if isinstance(data, Mapping):
            return str(data.get("implementedIn") or "")
        seen = seen.__cause__
    return ""


def _config_get(config: Any, key: str) -> Any:
    if config is None:
        return None
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except Exception:  # noqa: BLE001 - 配置替身读不出这一键时按"没说"处理
            return None
    if isinstance(config, Mapping):
        return config.get(key)
    return None


@dataclass(frozen=True)
class _ProbeDialect:
    """一种协议"怎么问它有哪些模型"的几个事实。

    每个字段都是**协议**的形状，不是某个厂商的名字：认证头怎么放、还缺哪个合同头、
    `/models` 挂在哪、列表在应答里的哪个键、一条记录里模型 ID 的键名与前缀。加一个协议
    就是加一行，不是加一个分支。
    """

    key_header: str
    models_path: str
    extra_headers: tuple[tuple[str, str], ...] = ()
    #: 列表在应答 JSON 里挂哪个键。OpenAI/Anthropic 是 `data`，GenerateContent 是 `models`。
    models_field: str = "data"
    #: 一条记录里"模型 ID"的键名。前两家是 `id`，GenerateContent 是 `name`。
    id_field: str = "id"
    #: 端点给每个模型名加的前缀。Gemini 的 `models/` 不是 ID 的一部分：填进模型框的是
    #: 去掉前缀之后的那段，否则发出去的路径会变成 `models/models/…`。
    id_prefix: str = ""

    def key_value(self, api_key: str) -> str:
        return api_key if self.key_header != "Authorization" else f"Bearer {api_key}"

    def model_id(self, entry: Mapping[str, Any]) -> str:
        raw = str(entry.get(self.id_field) or "")
        if self.id_prefix and raw.startswith(self.id_prefix):
            return raw[len(self.id_prefix):]
        return raw


#: 这一版**能编码**的协议 → 探测形态。与 Rust 侧
#: `pet_harness::config_service::SUPPORTED_PROTOCOLS` 同一份名单：面板能选的协议，
#: 这里就必须能探测；这里没有的协议，面板保存时也会被服务端拒。两条名单分叉的表现是
#: 用户选了一个保存得了、却"测试连接"永远说"这一版还不能编码"的协议。
_PROBE_DIALECTS: dict[str, _ProbeDialect] = {
    "openai_chat": _ProbeDialect(key_header="Authorization", models_path="/models"),
    # `anthropic-version` 是必填合同头，缺了端点直接 400；版本与
    # `pet_providers::anthropic::ANTHROPIC_VERSION` 同一个值。
    "anthropic_messages": _ProbeDialect(
        key_header="x-api-key",
        models_path="/models",
        extra_headers=(("anthropic-version", "2023-06-01"),),
    ),
    # GenerateContent：密钥收在 `x-goog-api-key`（`Authorization: Bearer` 会被拒），
    # 版本在**路径**里（`…/v1beta/models`），列表键与记录键都跟前两家不同。
    "gemini_generate_content": _ProbeDialect(
        key_header="x-goog-api-key",
        models_path="/models",
        models_field="models",
        id_field="name",
        id_prefix="models/",
    ),
    # Responses：**同一个厂商、不同的协议**。列模型的形状与 `openai_chat` 相同（`/models`、
    # `data`、`id`、Bearer），但表里必须另有这一行——键是**协议**，不是厂商：少了它，用户
    # 在面板里选中 Responses 后"测试连接"会永远说"这一版还不能编码"，而保存却能成功。
    "openai_responses": _ProbeDialect(key_header="Authorization", models_path="/models"),
}


@dataclass
class ProbeResult:
    """一次真实探测的结局。`ok=False` 时说清是哪一类失败，不笼统写"失败"。

    `facts` 与 `models` **同一顺序**：每条 ``{"id": ..., "facts": {...}}``。`facts` 是端点
    在 `/models` 里**真的说了**的东西（`source=provider`），读不到就是空字典——
    这是"界面不再让用户填窗口"的第一级来源，缺了它就只能去查随包目录。
    """

    ok: bool
    kind: str
    message: str
    models: list[str] = field(default_factory=list)
    facts: list[dict] = field(default_factory=list)
    #: 这一次**实际用的**协议（自动识别之后就是认出来的那一种；页面据此回填下拉）。
    protocol: str = ""
    #: 这一次**实际用的**接口地址（规范化之后的那一份；页面据此回填输入框）。
    base_url: str = ""
    #: 试过哪些协议（按尝试顺序）。失败时页面用它说"这些都不通"，成功时只含到成功为止。
    tried: tuple[str, ...] = ()


#: 自动识别时按这个顺序试（都是"怎么问 /models"的形状差异，不是厂商名）。
#: `openai_responses` 与 `openai_chat` 的发现形状相同，列进来只会重复发同一请求，
#: 所以它不在自动识别里——用户显式选它时照旧按它的协议探。
AUTO_PROTOCOL_ORDER: tuple[str, ...] = (
    "openai_chat",
    "anthropic_messages",
    "gemini_generate_content",
)


def normalize_base_url(url: Any) -> str:
    """用户给的接口地址 → **常见形态规范化**（P2 #9）。

    三条规矩，都只做"补最常见的那个尾巴"：

    * 去掉首尾空白与末尾的 `/`（`https://x/v1/` 与 `https://x/v1` 是同一个地址）；
    * **路径为空**才补 `/v1`（OpenAI 兼容端点的最常见形态）；用户写明的路径
      （`/openai/v1`、`/api`、`/v1beta`…）一律**原样保留**——那是他真正要打的地址；
    * 没有 `https://` / `http://` 前缀的串**不猜**（交给探测层报"地址不像网址"），
      空串原样返回。

    不做的事：不推断端口、不补 `/v1` 到已带路径的地址、不把 http 改成 https。
    """
    from urllib.parse import urlsplit, urlunsplit

    text = str(url or "").strip()
    if not text:
        return ""
    if not text.startswith(("https://", "http://")):
        return text
    trimmed = text.rstrip("/")
    parts = urlsplit(trimmed)
    if parts.path in ("", "/"):
        parts = parts._replace(path="/v1")
    return urlunsplit(parts)


def probe_connection(
    target: Mapping[str, Any],
    *,
    api_key: str | None = None,
    opener: Any = None,
    timeout: float = 5.0,
    inference_probe: bool = True,
    cancelled: Any = None,
) -> ProbeResult:
    """探测一条连接（P2 #9 起带**地址规范化**与**协议自动识别**）。

    两种情况：

    * `target["protocolCandidates"]` 给了候选（用户选的是「自定义」，协议还没定）：
      先按 `normalize_base_url` 规范化地址，再按候选顺序各探一次 `/models`，**第一个通的**
      就是识别结果；全不通时把**第一条**失败原因交出去，并用 `tried` 点名试过哪几种。
    * 没给候选（用户自己选了协议 / 选了服务商预设）：只探那一种，与改前逐字一致。

    不猜密钥、不改写用户写明的路径、不影响每角色 provider——这一层只负责"问一次端点"。
    """
    import dataclasses as _dc

    base_url = normalize_base_url(target.get("baseUrl"))
    declared = str(target.get("protocol") or "")
    raw_candidates = target.get("protocolCandidates") or ()
    candidates = tuple(str(item) for item in raw_candidates if str(item)) or ((declared,) if declared else ())
    if not candidates:
        return ProbeResult(ok=False, kind="unsupported_protocol",
                           message="当前应用不支持这种连接方式。")
    tried: list[str] = []
    first: ProbeResult | None = None
    for protocol in candidates:
        tried.append(protocol)
        if cancelled and cancelled():
            return ProbeResult(False, "cancelled", "测试已取消",
                               protocol=protocol, base_url=base_url, tried=tuple(tried))
        result = _probe_once(
            protocol, target, base_url,
            api_key=api_key, opener=opener, timeout=timeout,
            inference_probe=inference_probe, cancelled=cancelled)
        result = _dc.replace(result, protocol=protocol, base_url=base_url,
                             tried=tuple(tried))
        if result.ok:
            return result
        if first is None:
            first = result
        # 地址本身不像网址 / 被取消：换协议再试没有意义，直接给这一条
        if result.kind in ("bad_url", "cancelled", "unsupported_protocol"):
            return result
    if first is not None:
        # 返回**第一份**失败原因，但 `tried` 要说全（改了哪些都试过了）
        return _dc.replace(first, tried=tuple(tried))
    return ProbeResult(ok=False, kind="unsupported_protocol",
                       message="当前应用不支持这种连接方式。")


def _probe_once(
    protocol: str,
    target: Mapping[str, Any],
    base_url: str,
    *,
    api_key: str | None = None,
    opener: Any = None,
    timeout: float = 5.0,
    inference_probe: bool = True,
    cancelled: Any = None,
) -> ProbeResult:
    """按**一种**协议探一次（列表 + 鉴权，必要时再验一次推理）。

    密钥只用于请求头，不进日志、异常消息或返回值。列表失败与推理失败分别分类；
    推理阶段的 401/403/404 表示所填模型不可用，而不是列表地址错误。每阶段最多五秒，
    不重试；没有模型 ID 或关闭推理时，只报告列表与鉴权可用。
    """
    import json as _json
    import urllib.error
    import urllib.request

    timeout = max(0.001, min(float(timeout), 5.0))
    if cancelled and cancelled():
        return ProbeResult(False, "cancelled", "测试已取消")
    dialect = _PROBE_DIALECTS.get(protocol)
    if dialect is None:
        return ProbeResult(
            ok=False,
            kind="unsupported_protocol",
            message="当前应用不支持这种连接方式。",
        )
    if not base_url.startswith(("https://", "http://")):
        return ProbeResult(ok=False, kind="bad_url", message="接口地址要以 https:// 或 http:// 开头")
    url = f"{base_url}{dialect.models_path}"
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    # 密钥的**放法**是协议的一部分：Anthropic 端点收 `x-api-key` + 版本头，收到
    # `Authorization: Bearer` 只会回 401。探测按目标协议自己的形态发，否则面板会把
    # "你的 Key 错了"报成一个其实是我们拼错的请求。
    if api_key:
        request.add_header(dialect.key_header, dialect.key_value(api_key))
    for name, value in dialect.extra_headers:
        request.add_header(name, value)
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            payload = _json.loads(response.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return ProbeResult(ok=False, kind="unauthorized", message="密钥被拒绝（401/403），换一个或检查引用")
        if exc.code == 404:
            return ProbeResult(ok=False, kind="not_found", message="这个地址没有 /models（404）：多半是少了或多了 /v1")
        return ProbeResult(ok=False, kind="server_error", message=f"服务端返回 {exc.code}")
    except (TimeoutError, urllib.error.URLError) as exc:
        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
            return ProbeResult(ok=False, kind="timeout", message="连接超时：请稍后重试或检查网络")
        return ProbeResult(ok=False, kind="unreachable", message="地址不通：请检查接口地址与网络")
    except Exception:  # noqa: BLE001 - 不把请求或凭据带进结果
        return ProbeResult(ok=False, kind="unreachable", message="地址不通：无法读取端点响应")
    models: list[str] = []
    facts: list[dict] = []
    field = dialect.models_field
    entries = (payload.get(field) or []) if isinstance(payload, Mapping) else []
    for entry in entries:
        if isinstance(entry, Mapping):
            model_id = dialect.model_id(entry)
            if model_id:
                models.append(model_id)
                # 端点自己声明的窗口/输出/能力（拼写与 Rust 侧同一组）：
                # 这一格是"不用用户填"的第一级来源，读不到就留空，绝不补一个常见值。
                facts.append({"id": model_id,
                              "facts": model_caps.provider_facts(entry)})
    if cancelled and cancelled():
        return ProbeResult(False, "cancelled", "测试已取消", models, facts)
    model = str(target.get("modelId") or "").strip()
    if not inference_probe or not model:
        return ProbeResult(
            True, "list_only",
            "连上了，只验证了列表与鉴权；未验证模型推理"
            + ("（请填写模型 ID）" if inference_probe else "（真推理探测已关闭）"), models,
            facts,
        )
    path, body = _inference_request(protocol, model)
    request = urllib.request.Request(
        base_url + path, data=_json.dumps(body).encode("utf-8"), method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    if api_key:
        request.add_header(dialect.key_header, dialect.key_value(api_key))
    for name, value in dialect.extra_headers:
        request.add_header(name, value)
    try:
        with open_url(request, timeout=min(timeout, 5.0)) as response:
            answer = _json.loads(response.read().decode("utf-8", "replace") or "{}")
        if not _has_inference_result(protocol, answer):
            return ProbeResult(False, "model_invalid_response", "列表通，但模型未返回有效推理结果", models, facts)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return ProbeResult(False, "model_unavailable", f"列表通，但该模型不可用（HTTP {exc.code}）：检查模型 ID 与权限", models, facts)
        return ProbeResult(False, "model_error", f"列表通，但模型推理失败（HTTP {exc.code}）", models, facts)
    except (TimeoutError, urllib.error.URLError):
        return ProbeResult(False, "model_timeout", "列表通，但模型推理未完成：超时或网络不可用", models, facts)
    except Exception:  # noqa: BLE001 - 响应和异常可能包含凭据
        return ProbeResult(False, "model_invalid_response", "列表通，但模型未返回有效推理结果", models, facts)
    if cancelled and cancelled():
        return ProbeResult(False, "cancelled", "测试已取消", models, facts)
    return ProbeResult(True, "model_ok", "连上了，列表通且该模型能推理", models, facts)


def _inference_request(protocol: str, model: str) -> tuple[str, dict]:
    from urllib.parse import quote

    messages = [{"role": "user", "content": "ping"}]
    if protocol == "openai_chat":
        return "/chat/completions", {"model": model, "messages": messages, "max_tokens": 1, "stream": False}
    if protocol == "anthropic_messages":
        return "/messages", {"model": model, "messages": messages, "max_tokens": 1, "stream": False}
    if protocol == "openai_responses":
        return "/responses", {"model": model, "input": "ping", "max_output_tokens": 16, "stream": False}
    return f"/models/{quote(model, safe='')}:generateContent", {
        "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
        "generationConfig": {"maxOutputTokens": 1},
    }


def _has_inference_result(protocol: str, answer: Any) -> bool:
    if not isinstance(answer, Mapping) or answer.get("error"):
        return False
    if protocol == "openai_chat":
        return any(isinstance(row, Mapping) and isinstance(row.get("message"), Mapping)
                   and bool(row.get("finish_reason")) for row in answer.get("choices", []))
    if protocol == "anthropic_messages":
        return answer.get("type") == "message" and bool(answer.get("stop_reason"))
    if protocol == "openai_responses":
        return answer.get("status") in ("completed", "incomplete") and isinstance(answer.get("output"), list)
    return any(isinstance(row, Mapping) and bool(row.get("finishReason"))
               for row in answer.get("candidates", []))
