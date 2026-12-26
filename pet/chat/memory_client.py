# -*- coding: utf-8 -*-
"""记忆服务客户端——**唯一**的记忆持久写入口（零 Qt、零磁盘）。

## 这个模块解决的是"同一份记忆"这件事

改造前每条记忆是一条按角色分开的 `memory.json`：跟宠物说过一次的偏好，助手不知道；
在助手窗口里学会的项目规则，聊天窗不知道——同一个人在三个地方说了三次，被记住零次。
两处写者（聊天窗、独立设置页）还靠一把旁路文件锁抢同一个 JSON，谁赢没人说得清。

现在记忆是 `pet-store` 里的一个独立事实域（三张表、单写者、一次修改一个事务，见
`crates/pet-store/src/memory.rs` 与 `docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.2/§16.2），
本模块是它的**客户端**：GUI、角色聊天、Harness、headless 都走同一个写者。

## 三条边界（越界即缺陷）

① **作用域由宿主绑定。** `userProfileId` 是服务端（store 自己的 profile id）决定的，
   客户端连这个字段都不发；`scopeId`（工作区 / 角色 / 会话）由持有那个身份的一方给。
   模型不能凭空指定别人的档案，也不能靠一次调用把角色私有事实说成"用户的真实经历"。
② **拒绝是一条答复，不是错误。** `outcome == "refused"` 带 `reason`
   （`credential` / `authorization_claim` / `automatic_promotion` / …）与 `detail`
   （模式名，不是原文）。调用方据此说人话，**不许**把它降级成"没写成"就完事——用户
   必须知道为什么没记住。
③ **读不到与没有是两件事。** `query()` 抛 `MemoryServiceUnavailable`／
   `MemoryServiceError`，绝不返回空列表；返回空列表的含义只有"查过了，范围内确实没有"。
   这条与 `ChatMemory._read_entries_strict` 的既有口径一致（读失败绝不进读改写链）。

## 凭据闸在哪

**不在这一层。** 权威侧（`pet-kernel::memory::credential_kind`）在写事务里拒写，
所以任何客户端（包括未来的 ACP、headless、模型工具）都绕不过去；本模块只把那个拒绝
翻译成人话。客户端也有一份同样的形态表（`pet/chat/credential_shapes.py`），用途是
**在写之前就少发一次请求**并让聊天窗立刻回答；它不是第二道权威。
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol, Sequence

log = logging.getLogger(__name__)

#: 记忆作用域（与 Rust `MemoryScope` 逐字相同）。
SCOPE_USER = "user"
SCOPE_WORKSPACE = "workspace"
SCOPE_PERSONA = "persona"
SCOPE_SESSION = "session"
SCOPES = (SCOPE_USER, SCOPE_WORKSPACE, SCOPE_PERSONA, SCOPE_SESSION)

#: 记忆种类（与 Rust `MemoryKind` 逐字相同）。闭集，且**没有**授权类：
#: 权限/审批/预算/工具可用性没有可以存成的形状。
KIND_PREFERENCE = "preference"
KIND_FACT = "fact"
KIND_LESSON = "lesson"
KIND_TOPIC = "topic"
KINDS = (KIND_PREFERENCE, KIND_FACT, KIND_LESSON, KIND_TOPIC)

#: 来源（与 Rust `MemoryOrigin` 逐字相同）。
ORIGIN_EXPLICIT_USER = "explicit_user"
ORIGIN_OBSERVED_TOOL = "observed_tool"
ORIGIN_EXTRACTED = "extracted"
ORIGIN_LEGACY_IMPORT = "legacy_import"

#: 状态（与 Rust `MemoryStatus` 逐字相同）。
STATUS_ACTIVE = "active"
STATUS_SUPERSEDED = "superseded"
STATUS_ARCHIVED = "archived"
STATUS_CONFLICTED = "conflicted"
STATUS_DELETED = "deleted"

#: 复核态：`fresh` 与观察一致；`stale` = 文件变了，**待复核**（正文没有被改写）。
REVIEW_FRESH = "fresh"
REVIEW_STALE = "stale"

#: 修改动作（与 Rust `MemoryOperation` 逐字相同）。
OP_ADD = "add"
OP_REVISE = "revise"
OP_ARCHIVE = "archive"
OP_RESTORE = "restore"
OP_FORGET = "forget"
OP_PURGE = "purge"

#: 旧「层」与服务端「种类」的映射（**唯一一份**，别处不许再写一遍）。
#:
#: 旧四层是 `user / fact / lesson / topic`，其中 `user` 的语义是"恒常注入的用户偏好"
#: ——它对应的服务端种类就是 `preference`。少了这一条映射，旧 `user` 层要么被服务端
#: 当成未知种类拒绝，要么被降级成 `fact` 而丢掉"恒定注入"（用户偏好变成按需命中，
#: 就是能力退化）。
LAYER_TO_KIND = {
    "user": KIND_PREFERENCE,
    "fact": KIND_FACT,
    "lesson": KIND_LESSON,
    "topic": KIND_TOPIC,
}
KIND_TO_LAYER = {kind: layer for layer, kind in LAYER_TO_KIND.items()}


def kind_for_layer(layer: Any) -> str:
    """旧层名 → 服务端种类；认不出来按 `fact`（与 `normalize_layer` 同一兜底）。"""
    return LAYER_TO_KIND.get(str(layer or "").strip().lower(), KIND_FACT)


def layer_for_kind(kind: Any) -> str:
    """服务端种类 → 旧层名；认不出来按 `fact`。"""
    return KIND_TO_LAYER.get(str(kind or "").strip().lower(), KIND_FACT)


#: 迁移版本：写进导入回执，也是 `importKey` 的一部分（改它等于"再导一次"，
#: 所以只在真的要重导时才动它）。
IMPORT_VERSION = "pet-memory-import-v1"

#: 一次读的上限。服务端另有 500 的硬上限，这里只是不让调用方无限要。
DEFAULT_QUERY_LIMIT = 200


class MemoryServiceError(RuntimeError):
    """服务不可用或答复不可解释。**不许**被调用方当成"没有记忆"。"""


class MemoryServiceUnavailable(MemoryServiceError):
    """服务起不来（引擎关着 / 二进制缺失 / 连接断了）。

    迁移之后的正确反应是"只读缓存能看、写入明确失败，不静默双写"（§16.2 迁移③）：
    旧 JSON 是只读的，绝不能因为服务不在就偷偷往它写一笔。
    """


class MemoryRefused(MemoryServiceError):
    """权威侧拒绝了这次写入。`reason` 是模式名，`detail` 不含原文。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else str(reason))
        self.reason = str(reason or "")
        self.detail = str(detail or "")


@dataclass(frozen=True)
class MemoryRecord:
    """一条记忆（服务端回执的只读视图）。

    字段与服务端逐字对应，**不做二次解释**：调用方要展示就得自己选一句人话，
    但 `review`/`status`/`revision` 这些机器事实不许在客户端重新推导。
    """

    id: str
    scope: str
    scope_id: str
    kind: str
    text: str
    status: str
    review: str
    revision: int
    origin: str
    pinned: bool
    subject_key: str = ""
    predicate_key: str = ""
    source_refs: tuple[dict[str, Any], ...] = ()
    observed_at: str = ""
    source_digest: str = ""
    source_path: str = ""
    #: 复核原因码（服务端 `reviewReason`）。空串 = 没有原因，或这一版服务端根本不发这个键
    #: ——旧对象读新字段就是空串，**不许**拿空串推断"原因不明"以外的任何结论。
    review_reason: str = ""
    conflict_group_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    archived_at: str = ""
    retain_until: str = ""
    import_key: str = ""

    @classmethod
    def from_wire(cls, payload: Mapping[str, Any]) -> "MemoryRecord":
        """把服务端一行转成记录。缺字段按"未知"而不是"空串有意义"处理。"""
        def text(name: str) -> str:
            value = payload.get(name)
            return "" if value is None else str(value)

        def number(name: str) -> int:
            value = payload.get(name)
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        refs = payload.get("sourceRefs")
        refs_tuple: tuple[dict[str, Any], ...] = ()
        if isinstance(refs, list):
            refs_tuple = tuple(item for item in refs if isinstance(item, dict))
        return cls(
            id=text("id"),
            scope=text("scope"),
            scope_id=text("scopeId"),
            kind=text("kind"),
            text=text("text"),
            status=text("status"),
            review=text("review") or REVIEW_FRESH,
            revision=number("revision"),
            origin=text("origin"),
            pinned=bool(payload.get("pinned")),
            subject_key=text("subjectKey"),
            predicate_key=text("predicateKey"),
            source_refs=refs_tuple,
            observed_at=text("observedAt"),
            source_digest=text("sourceDigest"),
            source_path=text("sourcePath"),
            review_reason=text("reviewReason"),
            conflict_group_id=text("conflictGroupId"),
            created_at=text("createdAt"),
            updated_at=text("updatedAt"),
            archived_at=text("archivedAt"),
            retain_until=text("retainUntil"),
            import_key=text("importKey"),
        )

    @property
    def needs_review(self) -> bool:
        """文件变动后待复核（§15.2：当前文件是实况权威，记忆只保留观察时间）。"""
        return self.review == REVIEW_STALE


@dataclass(frozen=True)
class MemoryQueryPage:
    """一次查询的结果。`truncated` 是**被裁掉**的条数，不是"还有更多"的布尔。

    `next_cursor` 是**继续这一份答复**的位置（服务端 `memory.query` 的 `nextCursor`，
    keyset 游标：它绑定的是一套筛选集合，不是条数偏移）。它存在当且仅当服务端说这一页
    之后还有行；老服务端不返回这个键、或返回 `null`，这里都是**空串**——含义是"没有
    下一个位置"，也就是"没有更多"，绝不等于"读失败了"（读失败会抛异常）。
    """

    entries: tuple[MemoryRecord, ...]
    truncated: int = 0
    scopes: tuple[str, ...] = ()
    next_cursor: str = ""


@dataclass(frozen=True)
class MemoryMutationReply:
    """一次写入的回执。

    `outcome` 取 `applied` / `merged` / `replayed` / `conflict` / `refused`。
    只有前两种是"这次真的写进去了"；`merged` 表示同文同域已存在（来源合并、
    版本 +1、**没有多一行**）；`replayed` 是同一个 `mutationId` 的重问，版本不动。
    """

    outcome: str
    entry: MemoryRecord | None = None
    reason: str = ""
    detail: str = ""
    current_revision: int = 0
    added_source: bool = False

    @property
    def committed(self) -> bool:
        return self.outcome in ("applied", "merged")


@dataclass
class MemoryDraft:
    """一条要写进去的内容。作用域 / 身份由调用方（宿主）给，模型给不了。"""

    scope: str
    scope_id: str
    kind: str
    text: str
    origin: str = ORIGIN_EXPLICIT_USER
    source_refs: list[dict[str, Any]] = field(default_factory=list)
    subject_key: str = ""
    predicate_key: str = ""
    pinned: bool = False
    observed_at: str = ""
    source_digest: str = ""
    source_path: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "scopeId": self.scope_id,
            "kind": self.kind,
            "text": self.text,
            "origin": self.origin,
            "sourceRefs": list(self.source_refs),
            "subjectKey": self.subject_key or None,
            "predicateKey": self.predicate_key or None,
            "pinned": bool(self.pinned),
            "observedAt": self.observed_at or None,
            "sourceDigest": self.source_digest or None,
            "sourcePath": self.source_path or None,
        }


class MemoryService(Protocol):
    """记忆服务的端口。实现可以是 RPC、IPC 或测试替身，**必须**是单写者的客户端。"""

    def query(
        self,
        *,
        scope: str | None = None,
        workspace_id: str | None = None,
        persona_id: str | None = None,
        session_id: str | None = None,
        text: str | None = None,
        limit: int = DEFAULT_QUERY_LIMIT,
        include_archived: bool = False,
        cursor: str | None = None,
    ) -> MemoryQueryPage: ...

    def read(self, entry_id: str) -> MemoryRecord | None: ...

    def mutate(
        self,
        *,
        operation: str,
        draft: MemoryDraft | None = None,
        entry_id: str | None = None,
        expected_revision: int | None = None,
        mutation_id: str | None = None,
    ) -> MemoryMutationReply: ...

    def import_batch(self, batch: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def observe_files(self, observations: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]: ...


def new_mutation_id(prefix: str = "mem") -> str:
    """一次修改的身份。丢回执时**必须**用同一个 id 再问一次（服务端按 id 复读）。"""
    return f"{prefix}:{uuid.uuid4().hex}"


def legacy_source_ref(engine: str, *, session_id: str = "", digest: str = "") -> dict[str, Any]:
    """一条来源引用。没有来源的记忆是不可回查的，也就不可纠错（§16.2 反例）。"""
    return {
        "engine": engine,
        "sessionId": session_id or None,
        "sourceDigest": digest or None,
    }


def source_digest_of_bytes(data: bytes) -> str:
    """旧 JSON 的摘要：迁移时它是"这一份原文"的唯一凭据。"""
    return "sha256:" + hashlib.sha256(data).hexdigest()


class HarnessMemoryService:
    """经 Harness RPC 的记忆客户端（生产路径）。

    `client` 是 `pet/harness_client/client.py::HarnessClient`（任何带
    `call(method, params)` 的对象都行）。这里**不**缓存、**不**重试写：写重试必须
    由调用方带同一个 `mutationId` 再发一次，否则一次重试就是一次重复写入。

    读失败抛 `MemoryServiceUnavailable`；服务端明确答 `-32601`
    （这个后端不服务记忆）也抛它，并把人话写在异常里——"这个后端没有记忆"与
    "记忆是空的"绝不能长得一样。
    """

    #: 这几个方法的 RPC 名（与 `contracts/ipc.schema.json` 的 methodName 目录一致）。
    METHOD_QUERY = "memory.query"
    METHOD_READ = "memory.read"
    METHOD_MUTATE = "memory.mutate"
    METHOD_IMPORT = "memory.import"
    METHOD_OBSERVE = "memory.observeFiles"

    def __init__(self, client: Any) -> None:
        self._client = client

    # ---------------------------------------------------------------- 传输
    def _call(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            reply = self._client.call(method, dict(params))
        except Exception as exc:  # noqa: BLE001 - 逐类翻译成同一句话的一部分
            raise _translate(method, exc) from exc
        if not isinstance(reply, Mapping):
            raise MemoryServiceUnavailable(f"{method} 的回答不是对象：{type(reply).__name__}")
        return reply

    # ---------------------------------------------------------------- 读
    def query(
        self,
        *,
        scope: str | None = None,
        workspace_id: str | None = None,
        persona_id: str | None = None,
        session_id: str | None = None,
        text: str | None = None,
        limit: int = DEFAULT_QUERY_LIMIT,
        include_archived: bool = False,
        cursor: str | None = None,
    ) -> MemoryQueryPage:
        """读一页。`cursor` 是上一次答复里的 `nextCursor`（空 = 从头上开始）。

        带着游标就是在**同一份答复**里往后走：服务端把游标绑在铸造它的那套筛选集合上，
        换掉 scope / workspace / text / includeArchived 里的任何一个都会被如实拒绝
        （`-32602`），而不是悄悄给出一页"另一个问题的答案"。所以调用方必须把同一个
        游标和同一套筛选一起传回去——本模块不替调用方记这个配对。
        """
        params: dict[str, Any] = {
            "scope": scope,
            "workspaceId": workspace_id,
            "personaId": persona_id,
            "sessionId": session_id,
            "text": text,
            "limit": max(1, int(limit)),
            "includeArchived": bool(include_archived),
        }
        # 只在真要往后走时才带这个键：从头上开始的查询与老服务端上的帧形状一位不变。
        if cursor:
            params["cursor"] = str(cursor)
        reply = self._call(self.METHOD_QUERY, params)
        entries = reply.get("entries")
        if not isinstance(entries, list):
            raise MemoryServiceUnavailable("memory.query 没有返回 entries 列表")
        scopes = reply.get("scopes")
        return MemoryQueryPage(
            entries=tuple(
                MemoryRecord.from_wire(item) for item in entries if isinstance(item, Mapping)
            ),
            truncated=int(reply.get("truncated") or 0),
            scopes=tuple(str(item) for item in scopes) if isinstance(scopes, list) else (),
            next_cursor=str(reply.get("nextCursor") or ""),
        )

    def read(self, entry_id: str) -> MemoryRecord | None:
        reply = self._call(self.METHOD_READ, {"entryId": str(entry_id)})
        entry = reply.get("entry")
        if entry is None:
            return None
        if not isinstance(entry, Mapping):
            raise MemoryServiceUnavailable("memory.read 的 entry 不是对象")
        return MemoryRecord.from_wire(entry)

    # ---------------------------------------------------------------- 写
    def mutate(
        self,
        *,
        operation: str,
        draft: MemoryDraft | None = None,
        entry_id: str | None = None,
        expected_revision: int | None = None,
        mutation_id: str | None = None,
    ) -> MemoryMutationReply:
        params: dict[str, Any] = {
            "mutationId": mutation_id or new_mutation_id(),
            "operation": str(operation),
            "expectedRevision": None if expected_revision is None else int(expected_revision),
        }
        if entry_id is not None:
            params["entryId"] = str(entry_id)
        if draft is not None:
            params["draft"] = draft.to_wire()
        reply = self._call(self.METHOD_MUTATE, params)
        outcome = str(reply.get("outcome") or "")
        if outcome not in ("applied", "merged", "replayed", "conflict", "refused"):
            raise MemoryServiceUnavailable(f"memory.mutate 的回答不可解释：{outcome!r}")
        entry = reply.get("entry")
        return MemoryMutationReply(
            outcome=outcome,
            entry=MemoryRecord.from_wire(entry) if isinstance(entry, Mapping) else None,
            reason=str(reply.get("reason") or ""),
            detail=str(reply.get("detail") or ""),
            current_revision=int(reply.get("currentRevision") or 0),
            added_source=bool(reply.get("addedSource")),
        )

    # ---------------------------------------------------------------- 迁移 / 待复核
    def import_batch(self, batch: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._call(self.METHOD_IMPORT, dict(batch))

    def observe_files(self, observations: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
        return self._call(self.METHOD_OBSERVE, {"observations": [dict(item) for item in observations]})


def _translate(method: str, exc: BaseException) -> MemoryServiceError:
    """把传输/协议异常翻成这一层的两种故障，**保留原因**，不吞。"""
    text = str(exc) or exc.__class__.__name__
    lowered = text.lower()
    if "methodnotfound" in lowered or "-32601" in text or "not implemented" in lowered:
        return MemoryServiceUnavailable(
            f"这个后端不提供记忆（{method}）：{text}。记忆需要 Harness 引擎在跑。"
        )
    if "connect" in lowered or "transport" in lowered or "closed" in lowered:
        return MemoryServiceUnavailable(f"{method} 连不上记忆服务：{text}")
    return MemoryServiceError(f"{method} 失败：{text}")


def records_to_legacy_entries(records: Iterable[MemoryRecord]) -> list[dict[str, Any]]:
    """把服务端记录翻成 `ChatMemory` 一直在用的条目形状（公共 API 不变）。

    `layer` 是旧字段名、`kind` 是新名字：两处**同义**，所以这里把 `kind` 映回
    `layer`，而不是让上层同时认两个字段。`hits` 保持 0 —— 命中计数是本地排序
    启发式，不是权威事实（见 `ChatMemory` 的已知差异）。
    """
    entries: list[dict[str, Any]] = []
    for record in records:
        entry: dict[str, Any] = {
            "id": record.id,
            "text": record.text,
            "source": "manual" if record.origin == ORIGIN_EXPLICIT_USER else record.origin,
            "layer": layer_for_kind(record.kind),
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "hits": 0,
            "revision": record.revision,
            "scope": record.scope,
            "scope_id": record.scope_id,
            "status": record.status,
            "review": record.review,
            "pinned": record.pinned,
        }
        if record.status == STATUS_ARCHIVED:
            entry["archived"] = True
            entry["archived_at"] = record.archived_at
            entry["archived_reason"] = "archived"
        elif record.status == STATUS_DELETED:
            entry["archived"] = True
            entry["archived_reason"] = "deleted"
        if record.observed_at:
            entry["observed_at"] = record.observed_at
        if record.source_digest:
            entry["source_digest"] = record.source_digest
        if record.needs_review:
            entry["needs_review"] = True
        if record.conflict_group_id:
            entry["conflict_group"] = record.conflict_group_id
        entries.append(entry)
    return entries
