# -*- coding: utf-8 -*-
"""配置服务的产品侧接缝（**活的连接** + 一个写者）。

W13-MODE 量到的缺口是产品侧的，不是 Rust 侧的：`config.patch` 在产品树里**零引用**，
`AiSettingsClient` 全树零构造，所以「运行模式」只能写产品既有的两个键
（`assistant_harness_exec_tier` / `assistant_harness_approval`），而 Rust 侧早就实现并有
用例的 `execTierByWorkspace`（按工作区记住）在产品上**不生效**——同一台机器换工作区仍用
同一个档。

这个模块只做三件事，每件都只有一份实现：

1. **一条活连接**：`HarnessConfigLink` 包一个"能拿到 `HarnessClient` 的可调用对象"，
   方法级翻译错误，不缓存假的文档；
2. **一个写者**：模式位的两半（执行档、审批档）由 :meth:`HarnessConfigLink.set_mode`
   写进 `harness.execution` 文档，`execTierByWorkspace` 的**键取服务端报的
   `workspaceRoot`**——产品自己拼路径会拼出另一种拼写，而 Rust 侧按路径比较，拼错不会
   报错，只会静默退回文档级的 `execTier`（W14 真进程抓取时实测到了这一格）；
3. **一次如实降级**：连不上服务时写启动事实（产品那两个键，子进程真的会读），并把
   "按工作区记住"那一半没做成的原因原样交回给界面——**不假装记住了**。

为什么"两个键"还要继续写：`--exec-tier` / `--approval` 是 `pet-harness serve` 的**启动**
事实（`PolicyConfig::for_workspace` 只读一次）。文档只对**下一次构造策略**生效，而一个
serve 进程会跨回合活着。所以要同时给两处：文档 = 用户说过的设置（唯一权威），启动事实 =
这一条连接真的带上的东西。两处由**同一个函数**写，界面只显示服务端回执。

Qt-free：`pet.assistant.mode_chip` 与 `pet.assistant.ai_settings_client` 都直接用它，
测试不需要窗口。
"""
from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

log = logging.getLogger(__name__)

#: Windows verbatim 前缀。`std::fs::canonicalize` 返回的就是这一种，
#: `pet_kernel::paths::strip_verbatim` 在记录之前把它去掉——这里做同一件事。
_VERBATIM_UNC = "\\\\?\\UNC\\"
_VERBATIM = "\\\\?\\"

#: 两份文档的唯一命名空间（与 Rust `ConfigService::EXECUTION` 同字面量）。
NAMESPACE_EXECUTION = "harness.execution"

#: `activation` → 用户读到的一句话。与 `ai_settings_client.ACTIVATION_COPY` 同一份含义，
#: 这里只保留模式位需要的那两句（设置页那份是它自己的表，不是这里的分叉）。
ACTIVATION_COPY = {
    "applied": "已生效",
    "next_turn": "下一回合生效",
    "restart_required": "重启后生效",
}

#: 写失败时的来源标记：`config.patch` 是服务端回执，`local` 是只写了启动事实。
SOURCE_PATCH = "config.patch"
SOURCE_LOCAL = "local"


class ConfigLinkDown(RuntimeError):
    """这条连接拿不到（没有 serve、引擎关着、或后端根本不服务配置）。"""


def new_mutation_id(prefix: str = "mutation:mode") -> str:
    """一次保存的稳定身份。重试必须复用它，换一个 id 就是盲发第二次。"""
    return f"{prefix}:{uuid.uuid4().hex}"


@dataclass
class ModeWrite:
    """一次模式位保存的结局（成功、冲突、还是只落了启动事实）。"""

    committed: bool
    source: str
    #: 文档里的档位（`committed` 时为服务端回执里的值，否则就是我们想写的那个）。
    tier: str
    approval: str
    workspace_key: str = ""
    revision: int = 0
    activation: str = ""
    revoke_immediate: bool = False
    replayed: bool = False
    current_revision: int = 0
    current_document: dict[str, Any] = field(default_factory=dict)
    draft: dict[str, Any] = field(default_factory=dict)
    differences: list[dict[str, Any]] = field(default_factory=list)
    #: 为什么只落了启动事实（`source == "local"` 时非空）。**原样**给界面。
    reason: str = ""

    @property
    def activation_copy(self) -> str:
        if self.source == SOURCE_LOCAL:
            return "已改这一台机器的默认档（按工作区记住没做成）"
        return ACTIVATION_COPY.get(self.activation, self.activation or "")


def client_usable(client: Any) -> bool:
    """底层 client 现在是否仍能服务 RPC（关闭中/已失败/不可用都算否）。"""
    if client is None or not callable(getattr(client, "call", None)):
        return False
    try:
        if getattr(client, "failure", None) is not None:
            return False
        closed = getattr(client, "_closed", None)
        if callable(getattr(closed, "is_set", None)) and closed.is_set():
            return False
        if bool(getattr(client, "closed", False)):
            return False
        usable = getattr(client, "connection_usable", True)
        if callable(usable):
            usable = usable()
        return bool(usable)
    except Exception:  # noqa: BLE001 - 读不出来的可用性一律按不可用
        return False


class HarnessConfigLink:
    """一个面板/一枚模式位对配置服务的那一条连接。

    `connect` 是"怎么拿到一条 `HarnessClient`"（面板那条已经开好的连接、或懒建的那一个）。
    它可能抛任何异常——那些都归成 :class:`ConfigLinkDown`，并由调用方决定如实降级。
    `current_client`（可选）只读地报告当前真实 connection generation 正在用的 client；
    它不新建连接：缓存已失效或换代时由 `refresh()` 丢弃旧缓存，下次调用再走 `connect`。
    连接被关闭路径接管（assistant/lane 已摘空，`current_client` 返回 `None`）时，只要缓存
    client 仍被租约保活就继续复用，不擅自换新连接。
    """

    def __init__(self, connect: Callable[[], Any], *, session_id: str | None = None,
                 current_client: Callable[[], Any] | None = None):
        self._connect = connect
        self._session_id = session_id
        self._current_client = current_client
        self._client: Any = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 连接
    def _stale(self, client: Any) -> bool:
        if not client_usable(client):
            return True
        if self._current_client is None:
            return False
        try:
            current = self._current_client()
        except Exception:  # noqa: BLE001 - 读不到当前代次就保留仍可用的缓存
            return False
        if current is None:
            # assistant 已被关闭路径摘走：缓存若仍由持有租约保活就继续用。
            return False
        return current is not client

    def refresh(self) -> None:
        """按真实 client/连接代次同步缓存：只丢弃失效/过期引用，**不**新建连接。"""
        with self._lock:
            client = self._client
            if client is not None and self._stale(client):
                self._client = None

    def client(self):
        with self._lock:
            client = self._client
            if client is not None and not self._stale(client):
                return client
            self._client = None
            try:
                resolved = self._connect()
            except Exception as exc:  # noqa: BLE001 - 拿不到连接就是拿不到，统一成一种失败
                raise ConfigLinkDown(f"{type(exc).__name__}: {exc}") from exc
            if not client_usable(resolved):
                raise ConfigLinkDown("执行引擎未连接")
            self._client = resolved
            return resolved

    def available(self) -> bool:
        try:
            self.client()
        except ConfigLinkDown:
            return False
        return True

    def close(self) -> None:
        """忘掉这条引用（**不**关连接：连接归建它的人所有）。"""
        with self._lock:
            self._client = None

    # ------------------------------------------------------------------ 调用
    def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        client = self.client()
        try:
            return client.call(method, dict(params or {}))
        except Exception as exc:  # noqa: BLE001 - 连接级失败一律归成"拿不到"
            if not client_usable(client):
                with self._lock:
                    if self._client is client:
                        self._client = None
            if _is_method_not_found(exc):
                raise ConfigLinkDown("当前执行引擎不提供设置") from exc
            raise ConfigLinkDown(f"{type(exc).__name__}: {exc}") from exc

    def describe(self, session_id: str | None = None) -> dict[str, Any]:
        """这一回合**真的**会怎么跑（`runtime.describe`）。读不到就抛 `ConfigLinkDown`。"""
        params: dict[str, Any] = {}
        target = session_id if session_id is not None else self._session_id
        if target:
            params["sessionId"] = target
        return dict(self.call("runtime.describe", params) or {})

    # ------------------------------------------------------------------ 读
    def workspace_key(self, session_id: str | None = None) -> str:
        """文档里 `execTierByWorkspace` 该用的那个键。

        **只能**来自服务端的 `runtime.describe.workspaceRoot`：那是这个进程规范化之后的
        拼写（Windows 上是 `D:/work/project`，不是 `D:\\work\\project`）。产品自己拼一份
        就等于赌 Rust 侧的比较方式，赌输不报错、只静默退回文档级档位。
        """
        root = str(self.describe(session_id).get("workspaceRoot") or "")
        if not root:
            raise ConfigLinkDown("服务端没有报出工作区根，无法按工作区记住")
        return root

    def execution(self) -> tuple[dict[str, Any], int]:
        """当前执行文档与它的 revision（`(空文档, 0)` = 还没配过）。"""
        reply = dict(self.call("config.get", {"namespace": NAMESPACE_EXECUTION}) or {})
        if not reply.get("present"):
            return ({}, 0)
        return (dict(reply.get("document") or {}), int(reply.get("revision") or 0))

    # ------------------------------------------------------------------ 写
    def set_mode(
        self,
        tier: str,
        approval: str,
        *,
        session_id: str | None = None,
        workspace_key: str | None = None,
        mutation_id: str | None = None,
        retry_on_conflict: bool = True,
    ) -> ModeWrite:
        """把「执行档 × 审批档」写进 `harness.execution`。返回服务端说了什么。

        `retry_on_conflict=True` 只对**没有草稿**的写入成立（模式位：用户选的是一个标量，
        重读当前 revision 再写不会丢掉任何他写的东西）。设置页的草稿保存走
        `AiSettingsClient.save`，它**不**自动重试——那里冲突必须让用户看见。

        回执丢失（传输层失败）时用**同一个** mutationId 再发一次：服务端按 id 查原结果。
        """
        key = workspace_key or self.workspace_key(session_id)
        mutation = mutation_id or new_mutation_id()
        #: 用户选的那两档。**每次尝试都从这一份重建**补丁：冲突之后基线变了，上一轮算出来的
        #: 登记片段（哪条 `workspaces`、投影是哪个 id）可能已经被赢家改掉，带着它再写就是把
        #: 过期的身份盖回去。
        chosen: dict[str, Any] = {
            # 按工作区那一格：键是服务端报的根，值是用户选的档。
            "execTierByWorkspace": {key: tier},
            # 文档级默认也跟着走：新工作区不该退回一个用户早已不用的启动档。
            "execTier": tier,
            "approvalMode": approval,
        }
        attempt = 0
        while True:
            attempt += 1
            document, revision = self.execution()
            # 这条连接正在跑的那一套，一次读里带出来给下面两处共同使用（补必填项、
            # 判定工作区身份）。
            described = self.describe(session_id)
            # 工作区身份先落到登记表上，再谈档位：一旦登记表存在，`workspace` 指向一个不在
            # 表里的 id 会被服务端以 `unknown_workspace` 整份拒掉，所以登记必须与这次保存
            # **同一次** CAS 提交（下面 `registration.patch` 并进同一个补丁）。登记命中时
            # 这个补丁是空的：重跑 0 增量，一个字节都不多写。
            registration = _registry().ensure_registered(
                self,
                described=described,
                workspace_root=key,
                document=document,
                revision=revision,
            )
            patch: dict[str, Any] = dict(chosen)
            patch.update(registration.patch)
            # `workspace` / `execTier` / `approvalMode` 是文档的必填项
            # （`validate_execution` 各自会回 `missing`）：头一次保存时它们还不存在，而一次
            # 只改档位的补丁会因此被判非法。用这条连接报的真话补**缺席**的那几项，
            # 已有的值一个字都不动。放在循环里是因为冲突重读之后基线变了。
            patch.update(
                ensure_workspace(
                    merge_document(document, patch),
                    described=described,
                    workspace_root=key,
                )
            )
            reply = self._patch(
                patch=patch,
                expected_revision=revision,
                mutation_id=mutation,
            )
            kind = str(reply.get("kind") or "")
            if kind != "config.patch.conflict":
                return ModeWrite(
                    committed=True,
                    source=SOURCE_PATCH,
                    tier=tier,
                    approval=approval,
                    workspace_key=key,
                    revision=int(reply.get("revision") or 0),
                    activation=str(reply.get("activation") or ""),
                    revoke_immediate=bool(reply.get("revokeImmediate")),
                    replayed=bool(reply.get("replayed")),
                )
            if not retry_on_conflict or attempt >= 2:
                # 别人抢先写了：把两边的差异交回去，由调用方决定要不要再问用户。
                return ModeWrite(
                    committed=False,
                    source=SOURCE_PATCH,
                    tier=tier,
                    approval=approval,
                    workspace_key=key,
                    current_revision=int(reply.get("currentRevision") or 0),
                    current_document=dict(reply.get("currentDocument") or {}),
                    draft=dict(reply.get("draft") or {}),
                    differences=[dict(row) for row in reply.get("differences") or []],
                )
            # 重读当前 revision 再来一次；**同一个** mutationId 不能用在一次不同的请求上，
            # 所以这一次换新 id（内容变了：基线变了）。
            log.info("模式位保存撞上别人的修改，重读 revision 再写一次")
            mutation = new_mutation_id()

    def _patch(
        self, *, patch: Mapping[str, Any], expected_revision: int, mutation_id: str
    ) -> dict[str, Any]:
        """一次 `config.patch`，回执丢了就按**同一个** id 重问一次。

        只重问一次：服务端按 mutationId 复读，所以第二次拿到的一定是那一次的结果；第二次
        还拿不到，就是连接坏了，交给调用方如实降级（不在这里无限重试）。
        """
        params = {
            "namespace": NAMESPACE_EXECUTION,
            "expectedRevision": expected_revision,
            "patch": dict(patch),
            "mutationId": mutation_id,
        }
        try:
            return dict(self.call("config.patch", params) or {})
        except ConfigLinkDown as lost:
            if not _is_transport_failure(lost):
                raise
            log.warning("config.patch 没有回执（mutationId=%s），按同一个 id 再问一次", mutation_id)
            return dict(self.call("config.patch", params) or {})


def _rpc_code(exc: BaseException) -> int | None:
    """这条失败有没有服务端给的 JSON-RPC 码（沿 `__cause__` 找，因为 `call` 会包一层）。

    有码 = 服务端真的答复了（"不能这样写"）；没码 = 我们没拿到答复（回执丢了）。
    这两件事的处理方式相反，所以判据必须是码，不是我读不读得懂那句话。
    """
    seen: BaseException | None = exc
    while seen is not None:
        code = getattr(seen, "code", None)
        if isinstance(code, int):
            return code
        seen = seen.__cause__
    return None


def _is_method_not_found(exc: BaseException) -> bool:
    return _rpc_code(exc) == -32601


def _implemented_in(exc: BaseException) -> str:
    seen: BaseException | None = exc
    while seen is not None:
        data = getattr(seen, "data", None)
        if isinstance(data, Mapping):
            return str(data.get("implementedIn") or "")
        seen = seen.__cause__
    return ""


def _is_transport_failure(exc: BaseException) -> bool:
    """回执丢了（可以按原 id 重问）而不是服务端明确拒绝。"""
    return _rpc_code(exc) is None


def _declares_workspace(workspace: Any) -> bool:
    """文档里那份 `workspace` 够不够格（两个非空字符串）。"""
    if not isinstance(workspace, Mapping):
        return False
    return all(
        isinstance(workspace.get(key), str) and str(workspace.get(key)).strip()
        for key in ("workspaceId", "canonicalPath")
    )


def merge_document(document: Mapping[str, Any] | None, patch: Mapping[str, Any]) -> dict[str, Any]:
    """把一次补丁并进已知文档（与服务端 `merge_patch` 同一口径：逐键覆盖）。

    只在"这次写完之后，候选文档长什么样"这一点上有用——例如判断 `workspace` 还缺不缺。
    深浅两层就够了：`execTierByWorkspace` 是唯一一个按对象合并的键。
    """
    merged = dict(document or {})
    for key, value in patch.items():
        if key == "execTierByWorkspace" and isinstance(value, Mapping):
            current = dict(merged.get(key) or {})
            current.update(value)
            merged[key] = current
        else:
            merged[key] = value
    return merged


def ensure_workspace(
    candidate: Mapping[str, Any],
    *,
    described: Mapping[str, Any] | None = None,
    workspace_root: str = "",
) -> dict[str, Any]:
    """候选文档缺 `workspace` 时补上它（服务端必填），**不**覆盖已有的那一份。

    返回要并进补丁的那几项（空 dict = 什么都不用补）。凭据是服务端自己报的
    `workspaceRoot` / `workspaceId`：面板自己拼路径会拼出另一种拼写，而那份文档正是
    Rust 侧按路径比对的。
    """
    return seed_required_fields(
        candidate, described=described, workspace_root=workspace_root
    )


#: 一档真正存在时的拼写（`unstated` 不是档位，是"没人声明过"）。
_TIERS = ("read-only", "workspace", "host-auto")
_APPROVALS = ("ask", "allow", "deny")


def _registry():
    """懒 import 工作区登记表模块。

    `workspace_registry` 反过来要用本模块的路径派生（`workspace_display_path` 与
    `_derived_workspace_id`），模块级互相 import 会成环；两处调用（补必填项、模式位保存）
    共用这一个入口，省得同一句惰性 import 写两遍。
    """
    from . import workspace_registry

    return workspace_registry


def seed_required_fields(
    candidate: Mapping[str, Any],
    *,
    described: Mapping[str, Any] | None = None,
    workspace_root: str = "",
    registered_at: str = "",
) -> dict[str, Any]:
    """补齐执行文档的**必填**项，值全部来自这条连接的真话，不来自猜测。

    三个必填项：`workspace`、`execTier`、`approvalMode`（`validate_execution` 各自会回
    `missing`）。新配置档的第一次保存如果缺它们，整次保存被拒，而用户什么都没填错——
    所以客户端先按**这一条连接正在跑的那一套**补齐：

    * `workspace` ← 登记表里这个目录的身份；没登记过才用 `describe.workspaceId`，再不然
      用 :func:`_derived_workspace_id`（首次登记的那个铸造器）；
    * `execTier` ← `describe.interpreterGrant`（**只在它是三档之一时**；`unstated` 是
      "没人声明过"，补成任何一档都是替用户做了一个他没做过的决定）；
    * `approvalMode` ← `describe.approvalMode`（那是这条连接真的在用的审批档）。

    另外补一件**不是必填但要紧**的事：文档还没有 `workspaces` 登记表时，把这一份已经在用
    的身份记进去（:func:`pet.assistant.workspace_registry.registration_patch_for`）。它只
    记录、从不挑 id——所以升级过来的文档在下一次保存时自动有了登记表，而身份一个字都没变。

    已有值一个都不动：这是补缺，不是改写。
    """
    snapshot = dict(described or {})
    registry = _registry()
    root = workspace_root or str(snapshot.get("workspaceRoot") or "")
    display = workspace_display_path(root)
    patch: dict[str, Any] = {}
    if not _declares_workspace(candidate.get("workspace")) and display:
        # `canonicalPath` 记的就是 id 被哈希的那一串：两半描述同一个工作区，从哪一半
        # 都回答得出"这是哪个工作区"。记用户敲的原样拼法就又把它们拆开了。
        patch["workspace"] = {
            # 登记表是唯一权威：登记过就只认它，**不**再按路径重算。
            "workspaceId": registry.registered_workspace_id(candidate, display)
            or str(snapshot.get("workspaceId") or "")
            or _derived_workspace_id(display),
            "canonicalPath": display,
        }
    # **只补缺席的那一项**，不修脏值：`candidate` 里写着一个本 build 认不出来的档位时，
    # 这里一个字都不许改——那要么是用户手改错了，要么是另一个版本写的，两种都该由服务端
    # 逐字段拒掉并说出来。"修成最近的一档"就是替用户做了一个他没做过的决定。
    grant = str(snapshot.get("interpreterGrant") or "")
    if "execTier" not in candidate and grant in _TIERS:
        patch["execTier"] = grant
    approval = str(snapshot.get("approvalMode") or "")
    if "approvalMode" not in candidate and approval in _APPROVALS:
        patch["approvalMode"] = approval
    # 这次写完之后文档里会有的那几格：补出来的投影也要进登记表，否则服务端会拒掉
    # "`workspace` 指向一个不在表里的 id"。
    patch.update(
        registry.registration_patch_for(
            {**dict(candidate), **patch}, registered_at=registered_at
        )
    )
    return patch


def _derived_workspace_id(canonical_path: str) -> str:
    """**首次登记**用的 id：`ws:` + 规范路径的 sha256 前 16 位。

    它现在有两个身份、都不是"工作区的权威"：

    * **登记表里的身份由它铸造**：一个目录从来没有任何历史时（库里没有挂在派生 id 下的
      记忆行），登记表就把这个值记下来，此后**只从登记表读**——改名、搬家都不再重算
      （`pet.assistant.workspace_registry`）；
    * **启动兜底**：拼 `--workspace-id` 时还没有连接可问，只有在"读不到登记表"时才用
      它（`workspace_registry.launch_workspace_id`）。**登记过以后不许回退到这里**：
      那正是"同一个目录两个 id、记忆写进去读不回来"的成因。

    **这是唯一一处派生，Rust 侧那一半在 `pet-harness` 的 `derived_workspace_id`**，两处对
    同一串字符做同一个哈希：`ws:` + `sha256(<display_path 形态的路径>)[:16]`。以前 Rust 的
    迁移导入哈希的是**路径的 JSON 编码**（带引号），于是同一个目录有两个 id——那段导入写出
    的记忆挂在 `ws:a8b2310e175c4cc2`，而每个回合和记忆页用的是 `ws:b5316416a64931f0`
    （`D:/projects/demo`）。两个 id 就是两个工作区：写进去的东西再也读不回来。这两处字面量
    被两侧的测试各自钉死，改这里就是改那个契约。

    输入先过 :func:`workspace_display_path`，所以**任何拼写**都落在同一个 id 上：反斜杠、
    `..`、尾随分隔符、`\\\\?\\` 前缀都不是"差不多"，它们是另一次哈希。空路径返回空串——
    不给"所有机器共用的那一个空工作区"发身份。
    """
    import hashlib

    display = workspace_display_path(canonical_path)
    if not display:
        return ""
    digest = hashlib.sha256(display.encode("utf-8")).hexdigest()
    return f"ws:{digest[:16]}"


def workspace_display_path(path_text: str) -> str:
    """工作区路径的规范拼写——`pet_kernel::paths::display_path` 的 Python 镜像。

    能 canonicalize 就 canonicalize、否则原样；去掉 Windows verbatim 前缀（`\\\\?\\`）；
    分隔符统一成**正斜杠**；根目录以外的尾随分隔符去掉。Rust 侧对 `--workspace` 做的就是
    这一件事，`runtime.describe.workspaceRoot`、执行文档里的 `canonicalPath`、
    `--workspace-id` 的取值、以及 id 的哈希输入全是这一串字符。

    为什么要在这里再做一遍而不是只信调用方：`harness_session.workspace_identity_args`
    传进来的是它自己算好的规范形态，而设置页传进来的是**用户刚敲的那一行**。派生器如果
    只认一种拼写，另一处就是一个不报错的分裂——W29 实测 `ws:c1d1…`（正斜杠）与
    `ws:e097…`（反斜杠）指的是同一个目录。
    """
    raw = str(path_text or "").strip()
    if not raw:
        return ""
    try:
        canonical = str(Path(raw).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        canonical = raw
    return _trim_root_trailing_separator(_strip_verbatim(canonical))


def _strip_verbatim(text: str) -> str:
    """`std::fs::canonicalize` 在 Windows 上返回 `\\\\?\\…`：前缀留着就是另一个 id。"""
    if text.startswith(_VERBATIM_UNC):
        return "//" + text[len(_VERBATIM_UNC):].replace("\\", "/")
    if text.startswith(_VERBATIM):
        return text[len(_VERBATIM):].replace("\\", "/")
    return text.replace("\\", "/")


def _trim_root_trailing_separator(text: str) -> str:
    """`D:/a/` 与 `D:/a` 是一个目录，就得是一个 id。"""
    while len(text) > 1 and text.endswith("/"):
        body = text[:-1]
        # `C:/` 是盘根：去掉尾斜杠得到的 `C:` 是"我在 C 盘的当前目录"，另一个地方。
        if len(body) == 2 and body[1] == ":":
            break
        text = body
    return text


# ---------------------------------------------------------------------------
# 启动事实：唯一一份"两个键"的写者
# ---------------------------------------------------------------------------


def mirror_launch_keys(config, tier: str, approval: str) -> bool:
    """把模式位的两半写进产品**已有的两个键**（子进程真的会读的那两个）。

    这份实现只有一处：模式位与设置页都调它。两处各写一遍的后果是"一个入口记住了、
    另一个没记住"，而那正是这个产品在别的地方踩过的坑。

    返回是否真的写了盘；`config` 为 `None` 时返回 `False`（没有配置面就没有启动事实）。

    使用可回滚的保存路径：保存失败时恢复未修改状态。
    对于不支持 `capture_write_intent` 的简化 config（如测试用的 duck-config），
    退化为简单的 set+save，不保证原子回滚。
    """
    if config is None:
        return False
    from . import harness_session as session_mod

    # 确定需要设置的键
    keys_to_set = []
    if session_mod.exec_tier(config) != tier:
        keys_to_set.append((session_mod.EXEC_TIER_CONFIG_KEY, tier))
    if session_mod.approval_mode(config) != approval:
        keys_to_set.append(("assistant_harness_approval", approval))
    if not keys_to_set:
        return False

    # 检查 config 是否支持回滚接口（完整 Config 应该有）
    # 对于不支持的 duck-config，退化为简单的 set+save
    has_capture_intent = hasattr(config, "capture_write_intent") and callable(config.capture_write_intent)
    has_restore = hasattr(config, "restore_without_intent") and callable(config.restore_without_intent)

    if has_capture_intent and has_restore:
        # 完整 Config 路径：使用可回滚的保存
        previous = []
        for key, _ in keys_to_set:
            previous.append((key, config.get(key), config.capture_write_intent(key)))
        try:
            for key, value in keys_to_set:
                config.set(key, value)
            if config.save() is not False:
                return True
            raise OSError("保存配置返回 False")
        except Exception:
            for key, value, intent in previous:
                config.restore_without_intent(key, value, intent)
            return False
    else:
        # 简化 config 路径：没有写意图接口，但仍尽量把内存键回滚到旧值，
        # 避免 save 失败后 current_mode 把没落盘的新档当成已生效。
        previous = []
        for key, _ in keys_to_set:
            existed = True
            try:
                if hasattr(config, "__contains__"):
                    existed = key in config
                previous.append((key, config.get(key), existed))
            except Exception:
                previous.append((key, None, False))
        try:
            for key, value in keys_to_set:
                config.set(key, value)
            if config.save is not None and config.save() is not False:
                return True
            # 对于没有 save 方法的 config，也视为成功（不会落盘）
            if config.save is None:
                return True
            raise OSError("保存配置返回 False")
        except Exception:
            for key, value, existed in previous:
                try:
                    if existed:
                        config.set(key, value)
                    else:
                        pop = getattr(config, "pop", None)
                        if callable(pop):
                            pop(key, None)
                        else:
                            config.set(key, value)
                except Exception:
                    pass
            return False


def execution_launch_facts(config) -> tuple[str, str]:
    """这份配置此刻的（执行档, 审批档）——启动事实的那一份，不是文档那一份。"""
    from . import harness_session as session_mod

    if config is None:
        return ("", "")
    return (session_mod.exec_tier(config), session_mod.approval_mode(config))


__all__ = [
    "ACTIVATION_COPY",
    "ConfigLinkDown",
    "client_usable",
    "HarnessConfigLink",
    "ModeWrite",
    "NAMESPACE_EXECUTION",
    "SOURCE_LOCAL",
    "SOURCE_PATCH",
    "execution_launch_facts",
    "mirror_launch_keys",
    "new_mutation_id",
]
