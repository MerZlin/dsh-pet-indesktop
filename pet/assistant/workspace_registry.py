# -*- coding: utf-8 -*-
"""工作区登记表：一个目录一个**冻结**的身份（M1）。

为什么需要它：`workspaceId` 过去只由 :func:`pet.assistant.harness_config._derived_workspace_id`
按路径派生，于是**目录一改名、一搬家，身份就换了**。记忆按 `scope_id` 分区（权威设计
§16.2），换 id 就是换工作区：用户教过它的事再也读不回来，而 `--workspace-id`、
`runtime.describe.workspaceId` 与记忆行三份事实从那一刻起互相不一致。

裁决（Sol，2026-11-18，主控采纳）是**首次登记即冻结**：

* 登记一次以后，身份只从登记表读，**永不按路径重算**；
* 首次登记可以**采纳**这条工作区已经在用的 id（文档已有的 `workspace` 声明、这条连接
  启动时带的那一个、或库里已有派生 id 的记忆行）——不给历史记忆换门牌号；
* 只有"这个目录确实没有任何历史"时才铸新 id（`ws:` + uuid4 hex 前 16 位）；
* 改名/搬家是**显式重绑定**：id 不变，旧路径落进 `formerPaths`；不按 basename 或相似度
  自动匹配，也不自动搬权限授权（`execTierByWorkspace` 是用户按路径说过的话）。

**存在哪**：`harness.execution` 文档里的 `workspaces` 数组。不新开表、不新开 IPC 命名
空间——配置服务已经是单写者 + revision + CAS + 按 `mutationId` 复读
（`crates/pet-harness/src/config_service.rs`），登记表要的正是这三样。`workspace` 保持
"**当前**那一格"的含义，并且必须是登记表当前项的投影；服务端拒两者不一致
（同一文件里的 `validate_workspace_registry`）。

**这一层只有两层**：

* **纯函数**（查表、建条目、重绑定、挑 id）：不碰 I/O，测试直接调；
* **一个"该写什么"的判定**：:func:`ensure_registered` 读一次文档、算出该写什么（返回补丁片段，由调用方
  并进它本来就要发的那一次 `config.patch`，于是共享同一个 CAS）。**没有第三个动作**：登记
  自己从不写盘，所以"谁提交了身份"与"谁提交了档位"永远是同一次提交。

启动那一侧（`--workspace-id` 是**启动**事实，拼 argv 时还没有连接可问）走
:func:`launch_workspace_id`：store 里的配置文档以 `mode=ro` **只读**打开（先例：
`pet/assistant/harness_session.py::_connection_launch_facts`），命中登记表就用登记 id，
读不到登记表才用派生 id——没有登记表可读时，派生是唯一诚实的答案。

**不做的事**（每一条都是 §16.2 的反例）：不按 basename/相似度自动认亲；不在观察时顺手改
记忆；不为统一格式重写历史 `scope_id`；不因为"读不到"就把已经登记的身份重新派生。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .harness_config import (
    NAMESPACE_EXECUTION,
    _derived_workspace_id,
    workspace_display_path,
)

log = logging.getLogger(__name__)

#: 登记表在 `harness.execution` 文档里的键（Rust 侧 `validate_workspace_registry`）。
REGISTRY_KEY = "workspaces"

#: 这一次的身份是从哪来的。是**给人读的原因**，不是另一套 id 空间。
SOURCE_REGISTRY = "registry"  # 登记表里已经有这个目录
SOURCE_DECLARED = "declared"  # 文档的 `workspace` 已经声明了这个目录
SOURCE_LAUNCH = "launch"  # 这条连接启动时带的就是这个 id
SOURCE_LEGACY = "legacy"  # 库里已有派生 id 的记忆行（或问不出来）：采纳它
SOURCE_MINTED = "minted"  # 这个目录确实没有任何历史：铸一个新的
SOURCE_DERIVED = "derived"  # 启动兜底：没有登记表可读，按路径派生（今天的行为）


class WorkspaceRegistryError(RuntimeError):
    """登记表这一侧说不下去的一次（拿不到文档、要重绑的 id 不存在…）。"""


class WorkspaceIdentityConflict(WorkspaceRegistryError):
    """同一个目录已经有两个身份的证据：**报冲突**，不静默换一个。

    例子：文档的 `workspace` 声明了一个 id，而库里那个目录的派生 id 下已经有记忆行。
    两边都"已有历史"，此时任选一个都会让另一半事实变成孤儿——只有让人看见才有正确答案。
    """

    def __init__(self, message: str, *, declared_id: str = "", legacy_id: str = ""):
        super().__init__(message)
        self.declared_id = declared_id
        self.legacy_id = legacy_id


# ---------------------------------------------------------------------------
# 一条登记项
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkspaceEntry:
    """一个已登记的工作区：一个身份 + 它现在的地址 + 曾用过的地址。"""

    workspace_id: str
    canonical_path: str
    former_paths: tuple[str, ...] = ()
    registered_at: str = ""

    @classmethod
    def from_document(cls, value: Any) -> "WorkspaceEntry | None":
        """文档里的一格 → 一条登记项；不成形的返回 `None`（服务端也会拒它）。"""
        if not isinstance(value, Mapping):
            return None
        workspace_id = str(value.get("workspaceId") or "").strip()
        canonical_path = workspace_display_path(str(value.get("canonicalPath") or ""))
        if not workspace_id or not canonical_path:
            return None
        former: list[str] = []
        raw = value.get("formerPaths")
        if isinstance(raw, (list, tuple)):
            for item in raw:
                text = workspace_display_path(str(item or ""))
                # 现在的地址不算"曾用地址"，重复的只留一份：同一句话写两遍不是两条事实。
                if text and text != canonical_path and text not in former:
                    former.append(text)
        return cls(
            workspace_id=workspace_id,
            canonical_path=canonical_path,
            former_paths=tuple(former),
            registered_at=str(value.get("registeredAt") or "").strip(),
        )

    def as_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "workspaceId": self.workspace_id,
            "canonicalPath": self.canonical_path,
            "formerPaths": list(self.former_paths),
        }
        if self.registered_at:
            document["registeredAt"] = self.registered_at
        return document

    def projection(self) -> dict[str, str]:
        """`workspace` 那一格：登记项的**当前**投影（服务端要求两者一致）。"""
        return {"workspaceId": self.workspace_id, "canonicalPath": self.canonical_path}

    def moved_to(self, canonical_path: str, *, now: str = "") -> "WorkspaceEntry":
        """同一个身份搬到一个新地址：旧地址进 `formerPaths`，id 一个字都不改。"""
        display = workspace_display_path(canonical_path)
        former = list(self.former_paths)
        # 空地址不进 `formerPaths`：服务端会拒一条空路径（"a former path is a path"），而
        # "从来没记过地址"本来也不是一条曾用地址。
        if self.canonical_path and self.canonical_path != display and self.canonical_path not in former:
            former.append(self.canonical_path)
        return replace(
            self,
            canonical_path=display,
            former_paths=tuple(former),
            registered_at=self.registered_at or now,
        )


# ---------------------------------------------------------------------------
# 纯函数：查表 / 建表 / 挑 id
# ---------------------------------------------------------------------------


def entries_of(document: Mapping[str, Any] | None) -> list[WorkspaceEntry]:
    """文档里的登记表（没有就是空的，不是错误：登记表落地之前的文档合法）。"""
    raw = (document or {}).get(REGISTRY_KEY)
    if not isinstance(raw, (list, tuple)):
        return []
    entries: list[WorkspaceEntry] = []
    for item in raw:
        entry = WorkspaceEntry.from_document(item)
        if entry is not None:
            entries.append(entry)
    return entries


def entry_for_path(
    document: Mapping[str, Any] | None, canonical_path: str
) -> WorkspaceEntry | None:
    """按**现在的地址**查。只认 `canonicalPath`——`formerPaths` 是历史，不是现在的地址。"""
    display = workspace_display_path(canonical_path)
    if not display:
        return None
    for entry in entries_of(document):
        if entry.canonical_path == display:
            return entry
    return None


def registered_workspace_id(document: Mapping[str, Any] | None, canonical_path: str) -> str:
    """登记表里这个目录的身份；没登记过返回空串。"""
    entry = entry_for_path(document, canonical_path)
    return entry.workspace_id if entry is not None else ""


def registry_document(entries: list[WorkspaceEntry]) -> dict[str, Any]:
    """一整张登记表 → 一次补丁里的那一格。

    整段给，因为 `merge_patch` 对数组是**替换**：只发新增的那一条会把别人的条目删掉。
    """
    return {REGISTRY_KEY: [entry.as_document() for entry in entries]}


def with_entry(
    entries: list[WorkspaceEntry], entry: WorkspaceEntry
) -> list[WorkspaceEntry]:
    """按 id 覆盖或追加（同一个 id 只有一条：两条就是两个目录共用一个身份）。"""
    replaced: list[WorkspaceEntry] = []
    found = False
    for existing in entries:
        if existing.workspace_id == entry.workspace_id:
            replaced.append(entry)
            found = True
        else:
            replaced.append(existing)
    if not found:
        replaced.append(entry)
    return replaced


def minted_workspace_id() -> str:
    """一个**新的**工作区身份。形如 `ws:` + 16 位十六进制，与既有的 `ws:` 空间同形。"""
    return f"ws:{uuid.uuid4().hex[:16]}"


def utc_now_millis() -> str:
    """登记时间：与 Rust `now_rfc3339_millis` 同形（UTC、毫秒、`Z`）。

    只用来回答"这个身份是什么时候登记的"。它不是判据——判据是登记表里的 id 本身。
    """
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def workspace_after_path_edit(
    document: Mapping[str, Any] | None,
    canonical_path: str,
    *,
    keep_identity: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """设置页改（或没改）工作区路径之后，`workspace` 是什么、登记表要不要跟着写。

    返回 `(投影, 补丁片段)`。规则，一条也不多：

    * **路径没变** → 身份原样。普通保存**绝不**重算一个已登记的身份——"每存一次就换个门
      牌号"正是记忆散了的原因；
    * **路径变了 + `keep_identity`（用户勾了"搬过来的"）** → 身份的 id 不变，旧地址进
      `formerPaths`。这就是显式重绑定，只是和这次保存共用同一个 CAS；
    * **路径变了、新地址已登记** → 用登记的 id。这是**切换**到另一个工作区，不是重绑定
      （`keep_identity` 在这里不生效：那个目录已经是别的工作区，不能抢）；
    * **路径变了、新地址没登记** → 派生 id（今天的行为），登记表已存在时把这一格写进去：
      一旦表存在，服务端会以 `unknown_workspace` 拒掉"指向表外的 id"。

    改名/搬家走的是第一和第二条；第二条必须由人勾一次，平台不猜哪两个目录是同一个。
    """
    canonical = workspace_display_path(canonical_path)
    current = dict(document or {})
    previous = current.get("workspace")
    previous = previous if isinstance(previous, Mapping) else {}
    previous_id = str(previous.get("workspaceId") or "").strip()
    previous_path = workspace_display_path(str(previous.get("canonicalPath") or ""))
    entries = entries_of(current)
    if canonical and canonical == previous_path and previous_id:
        return ({"workspaceId": previous_id, "canonicalPath": canonical}, {})
    registered = registered_workspace_id(current, canonical) if canonical else ""
    if keep_identity and previous_id and not registered:
        # 搬家是**在原有条目上**搬：先找这个 id 的现有条目，再 `.moved_to()`。
        # 从空条目重建会把前面几次搬家的 `formerPaths` 和最初的 `registeredAt` 一起丢掉——
        # A→B→C 之后就只剩 B，A 与登记时间都没了，而"这个身份是什么时候登记的"是它自己的
        # 事实，不该被一次搬家重置。
        existing = next((item for item in entries if item.workspace_id == previous_id), None)
        if existing is not None:
            moved = existing.moved_to(canonical)
        else:
            moved = WorkspaceEntry(previous_id, previous_path, (), "").moved_to(canonical)
        return (
            moved.projection(),
            registry_document(with_entry(entries, moved)),
        )
    ident = registered or _derived_workspace_id(canonical)
    projection = {"workspaceId": ident, "canonicalPath": canonical}
    if registered or not ident or REGISTRY_KEY not in current:
        # 没登记表可写（旧文档：`seed_required_fields` 会把它补上），或者本来就是登记过的。
        return (projection, {})
    return (projection, registry_document(with_entry(entries, WorkspaceEntry(ident, canonical))))


def registration_patch_for(
    document: Mapping[str, Any] | None,
    *,
    workspace_id: str = "",
    canonical_path: str = "",
    registered_at: str = "",
) -> dict[str, Any]:
    """给**还没有登记表**的旧文档补一份登记——**不**挑 id、**不**发新身份。

    这一步的职责只有一个：把文档里**已经在用**的那一个身份记进表里，让它从此有名字。
    id 取 `workspace_id` 或 `workspace.workspaceId`，路径取 `canonical_path` 或
    `workspace.canonicalPath`，所以它从不改身份。

    三种情况返回空补丁，每次都是有意的：

    * 文档里已经有 `workspaces`（哪怕是空的）——整段替换会删掉别人的条目，交给
      :func:`ensure_registered`；
    * 文档还没声明 `workspace`——没有身份可记；
    * 路径或 id 取不到——不编一个。
    """
    current = dict(document or {})
    if REGISTRY_KEY in current:
        return {}
    projection = current.get("workspace")
    declared = projection if isinstance(projection, Mapping) else {}
    ident = str(workspace_id or declared.get("workspaceId") or "").strip()
    display = workspace_display_path(str(canonical_path or declared.get("canonicalPath") or ""))
    if not ident or not display:
        return {}
    return registry_document(
        [WorkspaceEntry(ident, display, (), str(registered_at or "").strip())]
    )


def _declared_workspace(document: Mapping[str, Any] | None) -> tuple[str, str] | None:
    """文档的 `workspace` 那一格：`(id, 规范路径)`，没声明或不成形返回 `None`。"""
    projection = (document or {}).get("workspace")
    if not isinstance(projection, Mapping):
        return None
    ident = str(projection.get("workspaceId") or "").strip()
    display = workspace_display_path(str(projection.get("canonicalPath") or ""))
    if not ident or not display:
        return None
    return (ident, display)


# ---------------------------------------------------------------------------
# 一次"该不该登记、登记成什么"
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Registration:
    """一次登记判定的结果。

    `patch` 为空 = **不需要写**（登记表里已经有了）。这就是"重跑 0 增量"的实现：第二次
    调同一个动作用的是同一份文档，算出的是空补丁，也就不会有第二次写。

    这一层**不写盘**：写入是调用方那一次 `config.patch`（模式位保存 / 设置页保存），登记
    只是并进去的几格。所以"谁提交了身份"与"谁提交了档位"永远是同一件事。
    """

    workspace_id: str
    source: str
    entry: WorkspaceEntry
    #: 要并进调用方那一次 `config.patch` 的片段。空 = 登记表里已经有了，一个字节都不写。
    patch: dict[str, Any] = field(default_factory=dict)
    #: 判定时读到的那一份文档与它的 revision（调用方用它做 CAS 的基线）。
    document: dict[str, Any] = field(default_factory=dict)
    revision: int = 0
    note: str = ""

    @property
    def writes(self) -> bool:
        """这一次要不要真的发一条 `config.patch`。"""
        return bool(self.patch)


def decide(
    *,
    canonical_path: str,
    document: Mapping[str, Any] | None = None,
    described: Mapping[str, Any] | None = None,
    legacy_rows: bool | None = None,
    revision: int = 0,
    now: str = "",
) -> Registration:
    """这个目录该用哪个身份、要不要写、写什么。纯函数（不碰连接，不发 RPC）。

    `legacy_rows` 是"库里有没有挂在派生 id 下的记忆行"的三态：`True` 有、`False` 确定
    没有、`None` 问不出来。`None` **不等于** `False`——把"问不出来"当成"没有"，会在一个
    用户已经教过东西的工作区上铸新 id，那些记忆从此没有人再读到。
    """
    display = workspace_display_path(canonical_path)
    if not display:
        raise WorkspaceRegistryError("没有工作目录就没有工作区身份（不编一个空工作区）")
    current = dict(document or {})
    entries = entries_of(current)
    snapshot = dict(described or {})

    existing = entry_for_path(current, display)
    if existing is not None:
        return Registration(
            workspace_id=existing.workspace_id,
            source=SOURCE_REGISTRY,
            entry=existing,
            document=current,
            revision=revision,
            note=f"这个目录已经登记为 {existing.workspace_id}，不再重算",
        )

    declared = _declared_workspace(current)
    launch_id = str(snapshot.get("workspaceId") or "").strip()
    launch_root = workspace_display_path(str(snapshot.get("workspaceRoot") or ""))
    legacy_id = _derived_workspace_id(display)

    if declared is not None and declared[1] == display:
        # 文档已经为这个目录声明过身份：采纳它，不给历史记忆换门牌号。
        if legacy_rows and legacy_id and declared[0] != legacy_id:
            raise WorkspaceIdentityConflict(
                f"这个目录有两份历史：文档声明的是 {declared[0]}，而库里 {legacy_id} 下已经有"
                " 记忆行。两个都选都有人看不见自己写过的，所以这里不替你选。",
                declared_id=declared[0],
                legacy_id=legacy_id,
            )
        chosen, source = declared[0], SOURCE_DECLARED
    elif launch_id and launch_root == display:
        # 这条连接启动时带的就是这个目录的 id：它已经在为这个工作区写记忆了。
        chosen, source = launch_id, SOURCE_LAUNCH
    elif legacy_rows is False:
        # 唯一一个确定"从来没有身份"的分支：可以铸新的。
        chosen, source = minted_workspace_id(), SOURCE_MINTED
    else:
        # 有历史，或者问不出来。两种情况都不许重算成别的值。
        chosen, source = legacy_id, SOURCE_LEGACY

    entry = WorkspaceEntry(
        workspace_id=chosen,
        canonical_path=display,
        registered_at=str(now or "").strip(),
    )
    registered = list(entries)
    if (
        declared is not None
        and declared[1] != display
        and not any(item.workspace_id == declared[0] for item in registered)
    ):
        # 文档现在那一格也在被用着，它必须一起进表：一旦登记表存在，`workspace` 指向一个
        # 不在表里的 id 就会被服务端整份拒掉（`unknown_workspace`）。采纳它自己的 id，不
        # 铸新的——它是已经在用的身份。
        registered.append(WorkspaceEntry(declared[0], declared[1], (), ""))
    patch = registry_document(with_entry(registered, entry))
    if declared is None:
        # `workspace` 是登记表当前项的投影（服务端要求一致）。只有文档**根本没有**这一格
        # 时才补它：登记另一个目录不是"切换过去"，切换是用户的动作，不是登记这一层的。
        patch["workspace"] = entry.projection()
    return Registration(
        workspace_id=chosen,
        source=source,
        entry=entry,
        patch=patch,
        document=current,
        revision=revision,
        note=_NOTE_BY_SOURCE[source],
    )


_NOTE_BY_SOURCE = {
    SOURCE_REGISTRY: "登记表命中：只读，永不重算",
    SOURCE_DECLARED: "采纳文档已经声明的身份（兼容已有 workspace 与 scope_id）",
    SOURCE_LAUNCH: "采纳这条连接启动时带的身份（它已经在为这个工作区写记忆）",
    SOURCE_LEGACY: "采纳这个目录已有的派生 id（不给历史记忆换门牌号）",
    SOURCE_MINTED: "这个目录没有任何历史：铸一个新的身份",
}


# ---------------------------------------------------------------------------
# 读：一条活连接 / 一个 store
# ---------------------------------------------------------------------------


def _document_and_revision(
    link: Any, session_id: str | None = None
) -> tuple[dict[str, Any], int]:
    """这份执行文档与它的 revision（一次 `config.get`，或活连接自己的那一次读）。"""
    read = getattr(link, "execution", None)
    if callable(read):
        document, revision = read()
        return (dict(document or {}), int(revision or 0))
    reply = dict(link.call("config.get", {"namespace": NAMESPACE_EXECUTION}) or {})
    if not reply.get("present"):
        return ({}, 0)
    return (dict(reply.get("document") or {}), int(reply.get("revision") or 0))


def history_exists(
    link: Any, workspace_id: str, *, session_id: str | None = None
) -> bool | None:
    """库里有没有挂在 `workspace_id` 下的工作区记忆行。

    `True`/`False` 是服务端给的答案，`None` 是"问不出来"（后端不提供 `memory.query`、
    连接坏了、答复不成形）。三者必须分开——见 :func:`decide` 里 `legacy_rows` 的说明。
    """
    ident = str(workspace_id or "").strip()
    if not ident:
        return False
    params: dict[str, Any] = {
        "scope": "workspace",
        "workspaceId": ident,
        "limit": 1,
        # 回收站里的行也是历史：它们迟早会被恢复，恢复后照样住在这个 id 下。
        "includeArchived": True,
    }
    if session_id:
        params["sessionId"] = session_id
    try:
        reply = dict(link.call("memory.query", params) or {})
    except Exception as exc:  # noqa: BLE001 - 问不出来 = 不知道，不是"没有"
        log.info("查不到 %s 的记忆行（按未知历史处理，不铸新身份）：%s", ident, exc)
        return None
    entries = reply.get("entries")
    if not isinstance(entries, (list, tuple)):
        return None
    return bool(entries)


def ensure_registered(
    link: Any,
    *,
    described: Mapping[str, Any] | None = None,
    workspace_root: str = "",
    legacy_rows: bool | None = None,
    session_id: str | None = None,
    now: str = "",
    probe_history: bool = True,
    document: Mapping[str, Any] | None = None,
    revision: int | None = None,
) -> Registration:
    """读一次文档，说清楚"这个目录该用哪个 id、要不要写、写什么"。**不写**。

    调用方把返回的 `patch` 并进它本来就要发的那一次 `config.patch`，于是登记与它自己的
    改动共享同一个 CAS——不多一次写，也不多一个 revision。

    `document` / `revision` 给"调用方刚刚已经读过这一份"的场景（模式位保存）：用的是**同
    一份**快照，不读第二次，也就不会出现补丁长在另一份基线上。
    """
    if document is None or revision is None:
        read_document, read_revision = _document_and_revision(link, session_id)
        document = read_document if document is None else document
        revision = read_revision if revision is None else revision
    root = workspace_root or str((described or {}).get("workspaceRoot") or "")
    registration = decide(
        canonical_path=root,
        document=document,
        described=described,
        legacy_rows=legacy_rows,
        revision=revision,
        now=now or utc_now_millis(),
    )
    if probe_history and legacy_rows is None and registration.writes:
        probed = history_exists(link, _derived_workspace_id(registration.entry.canonical_path))
        if probed is not None:
            registration = decide(
                canonical_path=root,
                document=document,
                described=described,
                legacy_rows=probed,
                revision=revision,
                now=now or utc_now_millis(),
            )
    return registration


# ---------------------------------------------------------------------------
# 写：一次 CAS
# ---------------------------------------------------------------------------


def read_execution_document(store_root: Any) -> dict[str, Any] | None:
    """从 store 里只读地取出执行文档。

    只读是这一层的结构性保证：`mode=ro` 打开，文件不存在就直接返回 `None`——不建库、不
    迁移、不写回。先例是 `harness_session._connection_launch_facts`（同一个库、同一种打开
    方式），所以这里不需要第二条读法。
    """
    raw = str(store_root or "").strip()
    if not raw:
        return None
    database = Path(raw) / "harness.sqlite3"
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute(
                "SELECT document FROM config_documents WHERE namespace = ?",
                (NAMESPACE_EXECUTION,),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - 读不到 = 没有登记表可读，交给调用方如实降级
        log.warning("读不到执行文档（%s）：%s", database, exc)
        return None
    if row is None:
        return None
    try:
        document = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        log.warning("执行文档不是 JSON（%s）：%s", database, exc)
        return None
    return dict(document) if isinstance(document, Mapping) else None


def launch_workspace_id(store_root: Any, workspace_root: Any) -> tuple[str, str]:
    """子进程要带的工作区身份：`(id, 来源)`。

    * 登记表里有这个目录 → 登记 id（`registry`）：身份只认登记表；
    * 没有登记表 / 读不到 / 这个目录没登记 → 派生 id（`derived`）：拼 argv 时还没有连接，
      而"没有登记表可读"时派生是唯一诚实的答案（今天就是这样）；
    * 地址是空的 → `("", "none")`：宁可让模型收到一条诚实的 `scope_not_owned`，也不编一个
      id 把记忆写进别人的工作区。
    """
    display = workspace_display_path(str(workspace_root or ""))
    if not display:
        return ("", "none")
    document = read_execution_document(store_root)
    if document:
        entry = entry_for_path(document, display)
        if entry is not None:
            return (entry.workspace_id, SOURCE_REGISTRY)
    return (_derived_workspace_id(display), SOURCE_DERIVED)


__all__ = [
    "REGISTRY_KEY",
    "SOURCE_DECLARED",
    "SOURCE_DERIVED",
    "SOURCE_LAUNCH",
    "SOURCE_LEGACY",
    "SOURCE_MINTED",
    "SOURCE_REGISTRY",
    "Registration",
    "WorkspaceEntry",
    "WorkspaceIdentityConflict",
    "WorkspaceRegistryError",
    "decide",
    "ensure_registered",
    "entries_of",
    "entry_for_path",
    "history_exists",
    "launch_workspace_id",
    "minted_workspace_id",
    "read_execution_document",
    "registration_patch_for",
    "registry_document",
    "registered_workspace_id",
    "utc_now_millis",
    "with_entry",
]
