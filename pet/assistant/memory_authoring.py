# -*- coding: utf-8 -*-
"""记忆页的**写侧**（新增 / 编辑）——判据、措辞与两个「不许假装」（M2）。

`MemoryPage` 以 mixin 拿到**同一份方法名**（与 `pet/assistant/problem_notice.py` 的做法
一致）：面板/控件壳的调用点一字未改，而"新增一条""改一条"的全部判据住在这里。

## 为什么写侧单独一层

读侧（`memory_page.py`）回答"库里现在有什么"；写侧回答"这一笔要不要发、发什么、失败了
怎么说"。后者有四条彼此独立的判据，每一条都对应一次**不许发帧**：

1. **作用域与身份**：这一页只写「个人（跨项目）」与「这个工作区」。`persona` / `session`
   两档要角色身份 / 活会话，这一页都没有——编一个出来就是替它们写事实。
   `user` 档**不发** `scopeId`（服务端 `bind_user_scope` 在写事务里用 store 自己的
   profile id 覆写它）；`workspace` 档必须是服务端自己报的那个 `workspaceId`。
2. **正文**：空/只有空白不发；超过 `MAX_TEXT_CHARS` 不发（那是 Rust
   `pet_kernel::memory::MAX_MEMORY_TEXT_CHARS` 的同值先拦，权威仍在服务端）。
3. **来源文件**（M3 的生产者）：用户只给**工作区相对路径**，摘要由
   `pet/chat/memory_observe.source_digest`（整份文件流式 sha256）算——**人填不了摘要、
   模型也自报不了**。来源不在工作区里、读不到、或者这一档不是 workspace ⇒ 拒绝这次写入，
   不存一个将来永远核不到的路径。
4. **CAS 与输入不丢**：`revise` 带 `expectedRevision`；冲突/拒绝/传输失败都把**用户写的
   那一版**留着（`draft_text`）并说清原因；同内容重试用**同一个** `mutationId`（服务端按 id
   复读，不会写第二条）。编辑正文时**不动**已记录的来源（草稿不带那两格，服务端保留旧值），
   所以改个错别字既不会丢来源，也不会把"待复核"悄悄洗成 fresh。

## 宿主（`MemoryPage`）必须提供的几格

`_connection` / `_workspace_id` / `_workspace_root` / `_described` / `_turn` /
`_action` / `_pending_new` / `_drafts` / `_revise_pending` / `_now`，外加 `load()`
（写成功之后回读）、`_refusal_text(reply)`（把服务端的拒绝翻成人话）与
`readonly_reason(row)`（只读行的判据）。它们是**同一个对象**上的协作格，不是第二份状态。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 只为类型注解：运行期用鸭子类型，绝不 import 页面（会成环）
    from .memory_page import MemoryRow


#: 新增 / 编辑两个写口（与 `pet/chat/memory_client.py` 的 `OP_ADD` / `OP_REVISE` 逐字相同）。
#: 它们不进行内动作表：`ACTION_LABELS` 决定"那一行给不给按钮"，而新增是一条**表单**、
#: 编辑是**单元格就地改**，都不是"一行一个动作按钮"那种形状。
OP_ADD = "add"
OP_REVISE = "revise"

#: 写失败时那句话的主语（`<主语>没有成功：<原因>`）。
WRITE_LABELS = {OP_ADD: "没有记下", OP_REVISE: "没有改成"}

#: 这一页**能写**的两个作用域 → 一句话。`persona` / `session` 刻意不在表里：这一页没有
#: 角色身份、也没有活会话，编一个出来就是替它们写事实。
WRITE_SCOPES = {
    "user": "个人（跨项目）",
    "workspace": "这个工作区",
}

#: 不给写的那两个作用域 → 为什么（用户点不到，但判据层要能说清，测试也要能问）。
SCOPE_REFUSED = {
    "persona": ("「这个角色的私事」只能在角色自己的对话里记：这一页没有角色身份，"
                "替你编一个就是替那个角色写事实"),
    "session": ("「这一次会话」只能在这一轮对话里记：这一页没有活会话，"
                "编一个会话身份就是给不存在的对话写事实"),
}

#: 种类 → 一句话（与 Rust `MemoryKind` 逐字对应的四个值）。
KIND_LABELS = {
    "preference": "偏好",
    "fact": "事实",
    "lesson": "经验",
    "topic": "话题",
}

#: 从正文猜**种类**的关键词（P2 附项 A-3：用户只在"高级"里改，默认由产品猜）。
#:
#: 为什么值得猜：`preference / fact / lesson / topic` 是**归档维度**，不是用户在写一句话时
#: 会想的东西；让它默认落在最贴近的一档，比逼用户先学一套分类更省事。判据故意保守——
#: 只认明显措辞，认不出来就落 `fact`（事实是最大的一档，也是"用户告诉我一件事"的默认）。
#: 用户一旦自己在「类型」里选过，就再也不用这个猜测（页面用 `_kind_touched` 记账）。
KIND_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("preference", ("喜欢", "偏好", "习惯", "以后都", "别再", "不要", "希望", "优先", "请始终", "我喜欢")),
    ("lesson", ("踩过", "教训", "下次注意", "上次", "踩坑", "别再犯", "经验是", "记住这次")),
    ("topic", ("在聊", "主题", "这个项目叫", "我们最近在", "话题")),
)


def infer_kind(text: Any) -> str:
    """一句话 → 记忆种类（认不出来就是 ``fact``；永远返回四个合法值之一）。"""
    body = str(text or "")
    for kind, words in KIND_HINTS:
        if any(word in body for word in words):
            return kind
    return "fact"


#: 一条记忆正文的字符上限（与 Rust `pet_kernel::memory::MAX_MEMORY_TEXT_CHARS` 同值）。
#: 这里只是**先拦一次**并说清；权威仍然是服务端（它拒了照样原样搬原因）。
MAX_TEXT_CHARS = 2000

#: 行内编辑那一列（正文）的判据：`0` 是「记忆」那一格。
TEXT_COLUMN = 0


@dataclass
class WriteOutcome:
    """写侧一次执行的纯数据结局（worker 只返回它，页面状态由调用者提交）。"""

    action: str = ""
    accepted: bool = False
    #: 服务端回执里的新版本（只有 accepted 且回执带 entry 时非零）：同一行后继项
    #: 只允许凭这个由本队列 committed 的前驱推进 CAS 基线。
    accepted_revision: int = 0
    pending_new: dict[str, Any] | None = None
    drafts: dict[str, str] | None = None
    revise_pending: dict[str, dict[str, Any]] | None = None
    described: tuple[str, str] | None = None
    reading: Any = None
    injected: Any = None
    injected_set: bool = False


def describe_connection(connection: Any) -> tuple[str, str]:
    """服务端自己报的 `(workspaceId, workspaceRoot)`；报不出就是两个空串（不猜）。"""
    describe = getattr(connection, "describe", None)
    try:
        reply = (describe() if callable(describe) else connection.call("runtime.describe", {})) or {}
    except Exception:  # noqa: BLE001 - an unavailable workspace is not guessed
        reply = {}
    if not isinstance(reply, dict):
        return "", ""
    return str(reply.get("workspaceId") or "").strip(), str(reply.get("workspaceRoot") or "").strip()


def scope_reason_for(scope: Any, *, workspace_id: str = "", described_id: str = "") -> str:
    """纯判据版的 `scope_reason`（工作线程不碰页面状态）。"""
    name = str(scope or "").strip()
    if name in SCOPE_REFUSED:
        return SCOPE_REFUSED[name]
    if name not in WRITE_SCOPES:
        return f"这一页不写 {name or '(空)'} 这种作用域（只写「个人」与「这个工作区」）"
    if name == "workspace" and not (workspace_id or described_id):
        return ("「这个工作区」这一档要服务端先报出工作区 id，"
                "这条连接还没有报出来（`runtime.describe.workspaceId` 为空）")
    return ""


def source_fields_for(source_path: Any, scope: Any, *, workspace_root: str = "",
                      described_root: Any = "", now: Any = None):
    """来源文件 → `(相对路径, 摘要, 观察时间, 问题)`；纯值版（读盘可在工作线程）。"""
    raw = str(source_path or "").strip()
    if not raw:
        return "", "", "", ""
    from ..chat.memory_observe import (
        digest_of_file,
        relative_source_path,
        resolve_source,
        utc_millis,
    )

    relative = relative_source_path(raw)
    if not relative:
        return "", "", "", (
            f"来源路径 {raw!r} 不是一个工作区内的相对路径"
            "（不能是绝对路径、盘符路径或带 `..` 的路径）。")
    if str(scope or "") != "workspace":
        return "", "", "", (
            "只有「这个工作区」的记忆能记来源文件：服务端的核对判据只认 workspace 域，"
            "别的域记了也永远不会被核。")
    root = str(workspace_root or "").strip()
    if not root:
        root = str(described_root() if callable(described_root) else (described_root or "")).strip()
    if not root:
        return "", "", "", (
            "拿不到工作区根（`runtime.describe.workspaceRoot`），没法核对来源文件，"
            "所以没有记这一条。")
    resolved = resolve_source(root, relative)
    if resolved is None:
        return "", "", "", (
            f"来源文件不在工作区里、或者这会儿读不到：{relative}。"
            "没有记下来（不存一个将来永远核不到的路径）。")
    clock = now or (lambda: None)
    return relative, digest_of_file(resolved), utc_millis(clock()), ""


def send_mutation(connection: Any, operation: str, *, draft: Any = None,
                  entry_id: str | None = None, expected_revision: int | None = None,
                  mutation_id: str | None = None):
    """发一次 `memory.mutate`；返回 `(reply, "")` 或 `(None, 一句原因)`。"""
    from ..chat.memory_client import HarnessMemoryService, MemoryServiceError

    service = HarnessMemoryService(connection)
    try:
        return service.mutate(
            operation=operation,
            draft=draft,
            entry_id=entry_id,
            expected_revision=expected_revision,
            mutation_id=mutation_id,
        ), ""
    except MemoryServiceError as error:
        return None, str(error)
    except Exception as error:  # noqa: BLE001 - 传输层怎么炸都要变成一句人话
        return None, f"{type(error).__name__}: {error}"


def reusable_mutation(pending: dict[str, Any] | None, composing: dict[str, Any]) -> str:
    """同内容的重试复用**同一个** `mutationId`（服务端按 id 复读，不会写第二条）。"""
    from ..chat.memory_client import new_mutation_id

    pending = pending or {}
    keys = ("text", "kind", "scope", "source_path")
    same = pending.get("mutationId") and all(
        str(pending.get(key) or "") == str(composing.get(key) or "") for key in keys
    )
    return str(pending["mutationId"]) if same else new_mutation_id()


def reusable_revise(pending_map: dict[str, dict[str, Any]] | None, entry_id: str,
                    body: str, kind: str, source: str):
    """同上（按行记）；返回 `(mutationId, 新的 _revise_pending 副本)`。"""
    from ..chat.memory_client import new_mutation_id

    updated = dict(pending_map or {})
    pending = updated.get(entry_id) or {}
    same = (
        pending.get("mutationId")
        and str(pending.get("text") or "") == body
        and str(pending.get("kind") or "") == kind
        and str(pending.get("source_path") or "") == source
    )
    mutation_id = str(pending["mutationId"]) if same else new_mutation_id()
    updated[entry_id] = {
        "text": body, "kind": kind, "source_path": source, "mutationId": mutation_id,
    }
    return mutation_id, updated


def refusal_text(reply: Any) -> str:
    """服务端没写成时的那一句（原因照实说，不降级成一句"没成功"）。"""
    if reply.outcome == "refused":
        detail = f"（{reply.detail}）" if reply.detail else ""
        return f"服务端拒绝了这次修改，原因是 {reply.reason or '没有说明'}{detail}"
    if reply.outcome == "conflict":
        if int(reply.current_revision or 0) <= 0:
            return "服务端说这条记忆已经不在了（可能被别处彻底删掉），先重新读一遍"
        return (f"这条记忆在你看到之后已经被改过（现在是第 {reply.current_revision} 版），"
                "先看一遍再改")
    return f"服务端回了 {reply.outcome or '一个说不清的结果'}"


def safe_read_page(page: Any):
    """一次回读（工作线程/同步共用）；意外异常也翻成一句可见说明，不丢进线程。"""
    from . import settings_copy

    try:
        return page.read()
    except Exception as error:  # noqa: BLE001 - 回读失败必须变成一句人话
        return (settings_copy.MEMORY_PROBLEM.format(
            原因=f"{type(error).__name__}: {error}"), None, None)


def execute_add(page: Any, *, described: tuple[str, str] | None,
                pending_new: dict[str, Any] | None, turn_session: str,
                text: Any, kind: Any, scope: Any, source_path: Any) -> WriteOutcome:
    """新增一条：校验、发帧、回读。纯数据返回，页面状态由调用者提交。"""
    called = {"described": described}

    def resolved_described() -> tuple[str, str]:
        if called["described"] is None:
            called["described"] = describe_connection(page._connection)
        return called["described"]

    workspace_id = str(getattr(page, "_workspace_id", "") or "")
    workspace_root = str(getattr(page, "_workspace_root", "") or "")

    def outcome(**kwargs: Any) -> WriteOutcome:
        if called["described"] is not None and described is None:
            kwargs.setdefault("described", called["described"])
        return WriteOutcome(**kwargs)

    body = " ".join(str(text or "").split())
    if not body:
        return outcome(action="没有记下：正文是空的。")
    if len(body) > MAX_TEXT_CHARS:
        return outcome(action=(f"没有记下：正文有 {len(body)} 个字符，"
                               f"超过服务端一条的上限 {MAX_TEXT_CHARS}。"))
    scope_name = str(scope or "workspace").strip()
    described_id = workspace_id
    if scope_name == "workspace" and not described_id:
        described_id = (resolved_described() or ("", ""))[0]
    refusal = scope_reason_for(scope_name, workspace_id=workspace_id,
                               described_id=described_id)
    if refusal:
        return outcome(action=f"没有记下：{refusal}。")
    kind_name = str(kind or "fact").strip()
    if kind_name not in KIND_LABELS:
        return outcome(action=f"没有记下：不认识的种类 {kind_name!r}。")
    scope_id = "" if scope_name == "user" else (workspace_id or resolved_described()[0])
    source_rel, digest, observed_at, problem = source_fields_for(
        source_path, scope_name, workspace_root=workspace_root,
        described_root=lambda: resolved_described()[1], now=page._now)
    if problem:
        return outcome(action=f"没有记下：{problem}")
    from ..chat.memory_client import MemoryDraft

    composing = {
        "text": body,
        "kind": kind_name,
        "scope": scope_name,
        "source_path": source_rel,
    }
    mutation_id = reusable_mutation(pending_new, composing)
    source_ref = {"engine": "memory_page"}
    if turn_session:
        source_ref["sessionId"] = turn_session
    draft = MemoryDraft(
        scope=scope_name,
        scope_id=scope_id,
        kind=kind_name,
        text=body,
        origin="explicit_user",
        source_refs=[source_ref],
        observed_at=observed_at,
        source_digest=digest,
        source_path=source_rel,
    )
    next_pending = {**composing, "mutationId": mutation_id}
    reply, error = send_mutation(page._connection, OP_ADD, draft=draft,
                                 mutation_id=mutation_id)
    if reply is None:
        return outcome(
            action=f"{WRITE_LABELS[OP_ADD]}：{error}。你写的那一条还在上面，可以再按一次。",
            pending_new=next_pending, reading=safe_read_page(page))
    if reply.outcome in ("applied", "merged", "replayed"):
        if reply.outcome == "merged":
            action = ("这条记忆本来就有（同作用域同正文）：服务端把来源合并了、"
                      "版本 +1，没有多出一行。")
        elif reply.outcome == "replayed":
            action = "这条记忆上次已经写进去了（同一次修改的重问），没有写第二条。"
        else:
            action = "已记下这一条：下一个回合它就会进上下文。"
        return outcome(action=action, accepted=True, pending_new={},
                       reading=safe_read_page(page))
    return outcome(
        action=f"{WRITE_LABELS[OP_ADD]}：{refusal_text(reply)}。你写的那一条还在上面。",
        pending_new=next_pending, reading=safe_read_page(page))


def execute_revise(page: Any, *, described: tuple[str, str] | None,
                   drafts: dict[str, str] | None,
                   revise_pending: dict[str, dict[str, Any]] | None,
                   row: Any, text: Any, kind: Any, source_path: Any) -> WriteOutcome:
    """编辑一条：校验、CAS 发帧、回读。返回纯数据结局。"""
    called = {"described": described}

    def resolved_described() -> tuple[str, str]:
        if called["described"] is None:
            called["described"] = describe_connection(page._connection)
        return called["described"]

    workspace_root = str(getattr(page, "_workspace_root", "") or "")
    drafts_now = dict(drafts or {})
    pending_now = dict(revise_pending or {})

    def outcome(**kwargs: Any) -> WriteOutcome:
        if called["described"] is not None and described is None:
            kwargs.setdefault("described", called["described"])
        return WriteOutcome(**kwargs)

    blocked = page.readonly_reason(row)
    if blocked:
        return outcome(action=f"没有改动：{blocked}。", drafts=drafts_now,
                       revise_pending=pending_now)
    if row.in_recycle:
        return outcome(action="没有改动：这条在回收站里（已删除），要改先恢复它。",
                       drafts=drafts_now, revise_pending=pending_now)
    body = " ".join(str(text or "").split())
    if not body:
        return outcome(action="没有改成：正文是空的。", drafts=drafts_now,
                       revise_pending=pending_now)
    if len(body) > MAX_TEXT_CHARS:
        return outcome(action=(f"没有改成：正文有 {len(body)} 个字符，"
                               f"超过服务端一条的上限 {MAX_TEXT_CHARS}。"),
                       drafts=drafts_now, revise_pending=pending_now)
    kind_name = str(kind or row.kind or "fact").strip()
    if kind_name not in KIND_LABELS:
        return outcome(action=f"没有改成：不认识的种类 {kind_name!r}。",
                       drafts=drafts_now, revise_pending=pending_now)
    new_source = None if source_path is None else str(source_path or "").strip()
    source_rel, digest, observed_at, problem = ("", "", "", "")
    if new_source:
        source_rel, digest, observed_at, problem = source_fields_for(
            new_source, row.scope, workspace_root=workspace_root,
            described_root=lambda: resolved_described()[1], now=page._now)
        if problem:
            return outcome(action=f"没有改成：{problem}", drafts=drafts_now,
                           revise_pending=pending_now)
    if body == row.text and kind_name == row.kind and not new_source:
        drafts_now.pop(row.id, None)
        pending_now.pop(row.id, None)
        return outcome(action="没有改动：正文与种类都和现在一样。", drafts=drafts_now,
                       revise_pending=pending_now)
    from ..chat.memory_client import MemoryDraft

    draft = MemoryDraft(
        scope=row.scope,
        scope_id=row.scope_id,
        kind=kind_name,
        text=body,
        origin=row.origin or "explicit_user",
        observed_at=observed_at,
        source_digest=digest,
        source_path=source_rel,
    )
    mutation_id, pending_now = reusable_revise(
        pending_now, row.id, body, kind_name, source_rel)
    reply, error = send_mutation(
        page._connection, OP_REVISE, draft=draft, entry_id=row.id,
        expected_revision=row.revision, mutation_id=mutation_id)
    if reply is None:
        drafts_now[row.id] = body
        return outcome(
            action=(f"{WRITE_LABELS[OP_REVISE]}：{error}。"
                    "你改的那一版还留在这一行上，可以再点一次。"),
            drafts=drafts_now, revise_pending=pending_now, reading=safe_read_page(page))
    if reply.outcome in ("applied", "merged", "replayed"):
        drafts_now.pop(row.id, None)
        pending_now.pop(row.id, None)
        entry = getattr(reply, "entry", None)
        committed_revision = 0
        if entry is not None:
            try:
                committed_revision = int(getattr(entry, "revision", 0) or 0)
            except (TypeError, ValueError):
                committed_revision = 0
        return outcome(
            action="已经改成你写的那一版（服务端回了新版本，页面照它重读了一遍）。",
            accepted=True, accepted_revision=committed_revision,
            drafts=drafts_now, revise_pending=pending_now,
            reading=safe_read_page(page))
    drafts_now[row.id] = body
    return outcome(
        action=(f"{WRITE_LABELS[OP_REVISE]}：{refusal_text(reply)}。"
                "你写的那一版还留在这一行上。"),
        drafts=drafts_now, revise_pending=pending_now, reading=safe_read_page(page))


class MemoryAuthoringMixin:
    """记忆页的写侧（新增 / 行内改）：判据、措辞、CAS 与「输入不丢」。"""

    # ---------------------------------------------------------------- 新增（顶部那一行「记住」）
    def available_scopes(self) -> tuple[str, ...]:
        """这一页现在**真的能写**的作用域（顺序固定：跨项目在前）。

        只看已经报出来的那两份身份，不在 GUI 线程上同步问服务端：开页时那次
        `runtime.describe` 的结果由 `_described` 缓存，读回来之后这里自然多出工作区档。
        """
        described = self._described or ("", "")
        described_id = self._workspace_id or described[0]
        return tuple(
            scope for scope in ("user", "workspace")
            if scope == "user" or described_id
        )

    def scope_reason(self, scope: Any) -> str:
        """这个作用域为什么不能写（空串 = 能写）。判不准就拒，不猜。"""
        name = str(scope or "").strip()
        if name == "workspace" and not self._workspace_id:
            return scope_reason_for(name, workspace_id=self._workspace_id,
                                    described_id=self._described_workspace()[0])
        return scope_reason_for(name, workspace_id=self._workspace_id)

    def pending_input(self) -> dict[str, Any]:
        """顶部那一行还没写成的输入（空 dict = 没有）。失败时**不清**，重试还是同一份。"""
        return dict(self._pending_new)

    def add(self, text: Any, *, kind: Any = "fact", scope: Any = "workspace",
            source_path: Any = "") -> bool:
        """新增一条记忆（`memory.mutate` 的 `add`），成功之后照常回读。

        四条判据都在发帧之前：正文不空、作用域可写、作用域身份对得上、来源路径真的在
        工作区里。**任何一条不成立都一个帧都不发**，并把原因写在 `action_message()`。
        失败时输入（正文/种类/作用域/来源/`mutationId`）留在 `pending_input()` 里：
        重试是同一次修改（服务端按 `mutationId` 复读），输入一个字都不丢。
        """
        outcome = execute_add(
            self, described=self._described, pending_new=dict(self._pending_new),
            turn_session=self._turn.session_id, text=text, kind=kind, scope=scope,
            source_path=source_path)
        return self._commit_write_outcome(outcome)

    # ---------------------------------------------------------------- 编辑（行内改正文）
    def editable_reason(self, row: MemoryRow) -> str:
        """为什么这一行的正文不能就地改（空串 = 能改）。"""
        reason = self.readonly_reason(row)
        if reason:
            return reason
        if row.in_recycle:
            return "这条在回收站里（已删除），要改先恢复它"
        return ""

    def draft_text(self, row: MemoryRow) -> str:
        """这一行现在该显示的正文：用户改过但还没写成的那一版优先（输入不丢）。"""
        return self._drafts.get(row.id, row.text)

    def has_draft(self, row: MemoryRow) -> bool:
        """这一行上有没有"还没写成"的那一版。"""
        return row.id in self._drafts

    def discard_draft(self, row: MemoryRow) -> None:
        """放弃这一行上没写成的那一版（回到服务端那一份）。"""
        self._drafts.pop(row.id, None)

    def revise(self, row: MemoryRow, text: Any, *, kind: Any = None,
               source_path: Any = None) -> bool:
        """改一条的正文（`memory.mutate` 的 `revise`），带 CAS，成功之后回读。

        * `expectedRevision` 就是页面上读到的 `row.revision`：别人先改了 ⇒ 服务端回
          `conflict`，这里把**用户改的那一版留在行上**（`draft_text`）并说清现在是第几版。
        * 来源文件：`source_path=None`（行内改正文就是这一种）⇒ **不动**旧的
          `sourcePath`/`sourceDigest`——服务端只在草稿带了这两格时才覆盖，所以"改个错别字"
          不会顺手把来源丢掉，也不会把"待复核"悄悄洗成 fresh。只有当调用方明确给了一个
          新路径时，才用同一个摘要函数重算（人只给路径，摘要不由人填）。
          **空串与 `None` 同义（都不改来源）**：这一页没有"把来源清掉"的入口——`forget`
          与 `revise` 都不是干那个的，硬清会留下一条说不清出处的记忆。
        * 正文与现在一样 ⇒ **一个帧都不发**（不是一次"成功"，也不会白涨一版）。
        * 传输失败时连 `mutationId` 一起留着：同内容重试是**同一次修改**。
        """
        outcome = execute_revise(
            self, described=self._described, drafts=dict(self._drafts),
            revise_pending={key: dict(value) for key, value in self._revise_pending.items()},
            row=row, text=text, kind=kind, source_path=source_path)
        return self._commit_write_outcome(outcome)

    def _commit_write_outcome(self, outcome: WriteOutcome) -> bool:
        """把写侧结局落到页面状态（GUI/同步共用）。"""
        if outcome.described is not None:
            self._described = outcome.described
        if outcome.action:
            self._action = outcome.action
        if outcome.pending_new is not None:
            self._pending_new = outcome.pending_new
        if outcome.drafts is not None:
            self._drafts = outcome.drafts
        if outcome.revise_pending is not None:
            self._revise_pending = outcome.revise_pending
        if outcome.reading is not None:
            if outcome.injected_set:
                self.apply_reading(outcome.reading, injected=outcome.injected)
            else:
                self.apply_reading(outcome.reading)
        return outcome.accepted

    # ---------------------------------------------------------------- 写的两个共用零件
    def _send(self, operation: str, *, draft: Any = None, entry_id: str | None = None,
              expected_revision: int | None = None, mutation_id: str | None = None):
        """发一次 `memory.mutate`；返回 `(reply, "")` 或 `(None, 一句原因)`。"""
        return send_mutation(
            self._connection, operation, draft=draft, entry_id=entry_id,
            expected_revision=expected_revision, mutation_id=mutation_id)

    def _reusable_mutation(self, composing: dict[str, Any]) -> str:
        """同内容的重试复用**同一个** `mutationId`（服务端按 id 复读，不会写第二条）。"""
        return reusable_mutation(self._pending_new, composing)

    def _reusable_revise(self, entry_id: str, body: str, kind: str, source: str) -> str:
        """同上，但按**行**记：同一行、同内容的失败重试仍然是那一次修改。"""
        mutation_id, updated = reusable_revise(
            self._revise_pending, entry_id, body, kind, source)
        self._revise_pending = updated
        return mutation_id

    def _source_fields(self, source_path: Any, scope: Any):
        """来源文件 → `(相对路径, 摘要, 观察时间, 问题)`；不记来源时前三格是空串。

        摘要由 `pet/chat/memory_observe.py` 的唯一实现算（整份文件流式 sha256）：
        **人只给路径，摘要不由人填、不由模型自报**。来源文件不在工作区内或读不到 ⇒
        拒绝这一次写入（存一个将来永远核不到的路径，等于给"待复核"造噪声）。
        """
        return source_fields_for(
            source_path, scope, workspace_root=self._workspace_root,
            described_root=lambda: self._described_workspace()[1], now=self._now)

