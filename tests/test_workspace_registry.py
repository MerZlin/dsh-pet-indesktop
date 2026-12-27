# -*- coding: utf-8 -*-
"""M1：工作区身份的首次登记即冻结（`pet.assistant.workspace_registry`）。

裁决（Sol，2026-11-18，主控采纳）：登记一次以后身份只从登记表读，**永不按路径重算**；
首次登记可采纳这条工作区已经在用的 id（文档声明、启动事实、库里已有派生 id 的行）；
只有确实没有任何历史时才铸新的；改名/搬家是**显式**重绑定（id 不变、旧地址进
`formerPaths`），不按 basename 自动认亲，也不自动搬权限授权。

判据是机器可判的七件事，逐条对应下面的用例：

1. 首次登记：没有历史 → 铸一个 `ws:` + 16 位十六进制；历史未知（问不出来）→ **不**铸；
2. 旧历史：采纳派生 id / 文档已声明的 id，逐字不变；
3. CAS 并发：撞车之后重读赢家，采纳赢家的 id，条数 +0；
4. 重跑 0 增量：第二次判定一个字节都不写；
5. 同名不同路径：两个独立身份、两条登记项；
6. 显式重绑定：id 不变、旧地址进 `formerPaths`、**不**动 `execTierByWorkspace`；
   地址各自独立——`formerPaths` 里的地址不会被自动认领；
7. 混合补丁与运行事实：登记这一层**原样转交**服务端的 `activation` / `revokeImmediate`，
   不自己把"重启后生效"翻译成"已生效"。

这文件只碰 `pet.assistant.harness_config` 与 `pet.assistant.workspace_registry`（无 Qt、
无真进程），本批**未运行**（另一条 lane 在跑产品测试）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from pet.assistant import harness_config as config_mod
from pet.assistant import workspace_registry as registry

REGISTERED_AT = "2026-11-18T00:00:00.000Z"


# ---------------------------------------------------------------------------
# 替身：一个只会 `call(method, params)` 的连接 + 一个够真的内存服务端
# ---------------------------------------------------------------------------


class FakeConnection:
    """记录每一次调用，并按 handler 回答（与 `test_assistant_harness_config_wire.py` 同形）。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        return self.handler(method, payload)

    def methods(self) -> list[str]:
        return [method for method, _params in self.calls]

    def params_for(self, method):
        return [params for called, params in self.calls if called == method]


class FakeConfigService:
    """够真的 CAS + 按 mutationId 复读；`memory.query` 另外给一个答案。"""

    def __init__(self, document=None, revision=0, memory_rows=(), memory_query_down=False):
        self.document = dict(document) if document is not None else None
        self.revision = revision
        self.mutations: dict[str, dict] = {}
        self.patches = 0
        self.memory_rows = list(memory_rows)
        self.memory_queries: list[dict] = []
        self.memory_query_down = memory_query_down
        #: 想钉"登记层不翻译激活语义"时，把服务端的答复按真服务端那样写死。
        self.reply_override: dict[str, object] = {}
        #: `runtime.describe` 报出来的工作区根（模式位保存要问它要那个键）。
        self.describe_root = ""

    def describe(self):
        return {
            "kind": "runtime.describe",
            "schemaVersion": "runtime-snapshot/v1",
            "workspaceRoot": self.describe_root,
            "approvalMode": (self.document or {}).get("approvalMode", "ask"),
            "permissionMode": "interactive",
            "interpreterGrant": (self.document or {}).get("execTier", "unstated"),
            "digest": "sha256:" + "0" * 64,
        }

    # ---- 读
    def get(self, namespace):
        if self.document is None:
            return {"kind": "config.get", "namespace": namespace, "present": False,
                    "revision": 0, "document": None}
        return {"kind": "config.get", "namespace": namespace, "present": True,
                "revision": self.revision, "updatedAt": REGISTERED_AT,
                "document": json.loads(json.dumps(self.document))}

    def memory_query(self, params):
        self.memory_queries.append(dict(params))
        if self.memory_query_down:
            raise ConnectionResetError("memory.query 不可用")
        wanted = str(params.get("workspaceId") or "")
        rows = [row for row in self.memory_rows if row.get("scopeId") == wanted]
        return {"kind": "memoryQuery", "entries": rows, "truncated": False,
                "scopes": ["workspace"], "nextCursor": None}

    # ---- 写
    def patch(self, params):
        mutation_id = params["mutationId"]
        if mutation_id in self.mutations:
            record = self.mutations[mutation_id]
            return {
                "kind": "config.patch",
                "namespace": params["namespace"],
                "mutationId": mutation_id,
                "revision": record["revision"],
                "policyRevision": record["revision"],
                "activation": record["activation"],
                "replayed": True,
                "revokeImmediate": False,
                "document": json.loads(json.dumps(self.document or {})),
            }
        expected = params.get("expectedRevision")
        if expected is not None and int(expected) != self.revision:
            return {
                "kind": "config.patch.conflict",
                "namespace": params["namespace"],
                "currentRevision": self.revision,
                "currentDocument": json.loads(json.dumps(self.document or {})),
                "draft": dict(params["patch"]),
                "differences": [
                    {"path": key, "draft": value,
                     "current": (self.document or {}).get(key)}
                    for key, value in params["patch"].items()
                    if (self.document or {}).get(key) != value
                ],
            }
        self._apply(params["patch"], mutation_id)
        return self.mutations[mutation_id]["reply"]

    def _apply(self, patch, mutation_id):
        document = dict(self.document or {})
        for key, value in patch.items():
            document[key] = json.loads(json.dumps(value))
        self.document = document
        self.revision += 1
        self.patches += 1
        # 真服务端的判据：改了 `workspace` 就是重启后生效，收窄就是立刻生效。
        activation = "applied"
        if "workspace" in patch:
            activation = "restart_required"
        revoke = bool("execTier" in patch and patch.get("execTier") == "read-only")
        activation = str(self.reply_override.get("activation", activation))
        revoke = bool(self.reply_override.get("revokeImmediate", revoke))
        reply = {
            "kind": "config.patch",
            "namespace": "harness.execution",
            "mutationId": mutation_id,
            "revision": self.revision,
            "policyRevision": self.revision,
            "activation": activation,
            "replayed": False,
            "revokeImmediate": revoke,
            "document": json.loads(json.dumps(document)),
        }
        self.mutations[mutation_id] = {
            "revision": self.revision,
            "activation": activation,
            "reply": reply,
        }


class RacingService(FakeConfigService):
    """第一次 `config.patch` 之前，另一个窗口已经把**同一个目录**登记掉了。"""

    def __init__(self, root, winner, **kwargs):
        super().__init__(**kwargs)
        self.describe_root = root
        self.winner = winner
        self.stolen = False
        self.last_patch: dict = {}

    def patch(self, params):
        if not self.stolen:
            self.stolen = True
            self.document = {
                "workspaces": [entry_document(self.winner, self.describe_root)],
                "workspace": {"workspaceId": self.winner,
                              "canonicalPath": self.describe_root},
                "execTier": "workspace",
                "approvalMode": "ask",
            }
            self.revision = 1
            return {"kind": "config.patch.conflict",
                    "namespace": params["namespace"],
                    "currentRevision": 1,
                    "currentDocument": json.loads(json.dumps(self.document))}
        self.last_patch = json.loads(json.dumps(params["patch"]))
        return super().patch(params)


def service(**kwargs) -> tuple[FakeConfigService, FakeConnection]:
    backend = FakeConfigService(**kwargs)

    def handle(method, params):
        if method == "config.get":
            return backend.get(params["namespace"])
        if method == "memory.query":
            return backend.memory_query(params)
        if method == "runtime.describe":
            return backend.describe()
        return backend.patch(params)

    return backend, FakeConnection(handle)


def entry_document(workspace_id: str, canonical_path: str, **extra) -> dict:
    entry = {"workspaceId": workspace_id, "canonicalPath": canonical_path,
             "formerPaths": [], "registeredAt": REGISTERED_AT}
    entry.update(extra)
    return entry


def display(path) -> str:
    return config_mod.workspace_display_path(str(path))


def derived(path) -> str:
    return config_mod._derived_workspace_id(display(path))


# ---------------------------------------------------------------------------
# 1. 首次登记
# ---------------------------------------------------------------------------


def test_a_directory_with_no_history_gets_one_minted_identity(tmp_path):
    """没有任何历史（`legacy_rows=False` 是**确定**没有）→ 铸一个 `ws:` + 16 位十六进制。

    这是唯一会造新身份的分支。它的前提必须是"确定没有历史"，所以这里用显式的 `False`
    而不是默认值——默认的"问不出来"走的是采纳那条路。
    """
    workspace = tmp_path / "fresh"
    workspace.mkdir()

    registration = registry.decide(
        canonical_path=str(workspace), legacy_rows=False, now=REGISTERED_AT
    )

    assert registration.source == registry.SOURCE_MINTED, registration.note
    assert registration.workspace_id.startswith("ws:"), registration.workspace_id
    body = registration.workspace_id[len("ws:"):]
    assert len(body) == 16 and all(char in "0123456789abcdef" for char in body), body
    assert registration.writes
    # 一次写把三件事一起做掉：登记项、当前项投影、（文档没有 `workspace` 时）必填投影。
    assert registration.patch["workspaces"] == [
        {"workspaceId": registration.workspace_id, "canonicalPath": display(workspace),
         "formerPaths": [], "registeredAt": REGISTERED_AT}
    ]
    assert registration.patch["workspace"] == {
        "workspaceId": registration.workspace_id,
        "canonicalPath": display(workspace),
    }


def test_an_unknown_history_is_not_treated_as_no_history(tmp_path):
    """问不出来（`legacy_rows=None`）**不许**当成"没有历史"。

    把"不知道"读成"确定没有"，就会在一个用户已经教过东西的工作区上铸新 id：那些记忆
    从此没有任何视图读得到。所以未知时采纳派生 id（今天的行为），不造新身份。
    """
    workspace = tmp_path / "unknown"
    workspace.mkdir()

    registration = registry.decide(canonical_path=str(workspace), legacy_rows=None)

    assert registration.source == registry.SOURCE_LEGACY, registration.note
    assert registration.workspace_id == derived(workspace)


def test_the_probe_answers_the_three_states(tmp_path):
    """`history_exists`：有 / 没有 / 问不出来 是三个答案，不是两个。"""
    workspace = tmp_path / "probe"
    workspace.mkdir()
    ident = derived(workspace)

    _backend, connection = service(memory_rows=[{"scopeId": ident, "entryId": "mem:1"}])
    assert registry.history_exists(connection, ident) is True
    # 探的是**这个**身份、只问工作区作用域：问错了身份等于没问。
    params = connection.params_for("memory.query")[0]
    assert params["workspaceId"] == ident
    assert params["scope"] == "workspace"
    assert params["includeArchived"] is True, "回收站里的行也是历史"

    _empty, empty_connection = service(memory_rows=[])
    assert registry.history_exists(empty_connection, ident) is False

    _down, down_connection = service(memory_query_down=True)
    assert registry.history_exists(down_connection, ident) is None, "问不出来 ≠ 没有"

    assert registry.history_exists(connection, "") is False, "没有身份就没有历史"


# ---------------------------------------------------------------------------
# 2. 旧历史：采纳，不改门牌号
# ---------------------------------------------------------------------------


def test_the_derived_id_is_adopted_when_the_library_already_has_rows(tmp_path):
    """库里已有派生 id 的记忆行 → 采纳它（零迁移：所有历史 `scope_id` 一字不改）。"""
    workspace = tmp_path / "legacy"
    workspace.mkdir()

    registration = registry.decide(
        canonical_path=str(workspace), legacy_rows=True, now=REGISTERED_AT
    )

    assert registration.source == registry.SOURCE_LEGACY, registration.note
    assert registration.workspace_id == derived(workspace)
    assert registration.patch["workspaces"][0]["workspaceId"] == derived(workspace)


def test_a_declared_workspace_is_adopted_verbatim(tmp_path):
    """文档已经声明了这个目录的身份 → 采纳它（哪怕它不是派生形态：那是别人的登记）。"""
    workspace = tmp_path / "declared"
    workspace.mkdir()
    document = {
        "workspace": {"workspaceId": "ws:0123456789abcdef",
                      "canonicalPath": display(workspace)},
        "execTier": "workspace",
        "approvalMode": "ask",
    }

    registration = registry.decide(canonical_path=str(workspace), document=document)

    assert registration.source == registry.SOURCE_DECLARED, registration.note
    assert registration.workspace_id == "ws:0123456789abcdef"
    # 投影已经是对的：不动它（这是补表，不是改写）。
    assert "workspace" not in registration.patch


def test_the_launch_id_is_adopted_when_the_document_has_none(tmp_path):
    """这条连接启动时带的就是这个目录的 id → 采纳它。

    这一格是"已经在写记忆了"的证据：`--workspace-id` 是这个进程的启动事实，它的回合已经
    按那个 id 写过行。此时铸一个新的就是把那些行留在旧分区里。
    """
    workspace = tmp_path / "launched"
    workspace.mkdir()

    registration = registry.decide(
        canonical_path=str(workspace),
        described={"workspaceRoot": display(workspace),
                   "workspaceId": "ws:fedcba9876543210"},
    )

    assert registration.source == registry.SOURCE_LAUNCH, registration.note
    assert registration.workspace_id == "ws:fedcba9876543210"


def test_a_launch_id_for_another_directory_is_not_borrowed(tmp_path):
    """启动事实说的是**另一个**目录时不许借它的 id：那是别的工作区的身份。"""
    workspace = tmp_path / "mine"
    other = tmp_path / "theirs"
    workspace.mkdir()
    other.mkdir()

    registration = registry.decide(
        canonical_path=str(workspace),
        described={"workspaceRoot": display(other), "workspaceId": "ws:fedcba9876543210"},
        legacy_rows=True,
    )

    assert registration.workspace_id == derived(workspace)
    assert registration.workspace_id != "ws:fedcba9876543210"


def test_conflicting_history_is_reported_not_resolved(tmp_path):
    """文档声明一个 id、库里另一个 id 下已经有行 → **报冲突**，不静默选一个。"""
    workspace = tmp_path / "conflicted"
    workspace.mkdir()
    document = {
        "workspace": {"workspaceId": "ws:0123456789abcdef",
                      "canonicalPath": display(workspace)},
    }

    with pytest.raises(registry.WorkspaceIdentityConflict) as caught:
        registry.decide(
            canonical_path=str(workspace), document=document, legacy_rows=True
        )

    assert caught.value.declared_id == "ws:0123456789abcdef"
    assert caught.value.legacy_id == derived(workspace)


def test_the_existing_derived_literal_is_untouched(tmp_path):
    """两侧钉死的字面量原样绿：`D:/projects/demo` 必须仍然是 `ws:b5316416a64931f0`。

    登记表落地不许顺手换掉这个派生——换掉就是给现有用户的每个工作区发新门牌号。
    """
    assert config_mod._derived_workspace_id("D:/projects/demo") == "ws:b5316416a64931f0"
    assert registry.decide(
        canonical_path="D:/projects/demo", legacy_rows=True
    ).workspace_id == "ws:b5316416a64931f0"


# ---------------------------------------------------------------------------
# 3. CAS 并发 / 4. 重跑 0 增量
# ---------------------------------------------------------------------------
#
# 这两条判据在**真实写入的那条路**上测（`HarnessConfigLink.set_mode`）：登记自己没有独立
# 写口，它只是并进调用方那一次 `config.patch` 的几格，所以"撞车之后怎么收敛"必须按那条路
# 验，不能按一个只有测试会调的函数验。


def test_a_write_that_loses_the_race_adopts_the_winners_registration(tmp_path):
    """撞车之后重读赢家：采纳赢家登记的身份，**不**留下第二条登记项。

    真并发是"读完之后别人先写进去了"。用一个只把**第一次** `config.get` 答成旧状态的连接
    重现那一刻：它读到空文档 → 铸 id → 用旧 revision 写 → 撞车 → 重读 → 采纳赢家。
    """
    workspace = tmp_path / "raced"
    workspace.mkdir()
    key = display(workspace)
    backend = RacingService(key, "ws:winnerwinner")
    connection = FakeConnection(
        lambda method, params: backend.get(params["namespace"])
        if method == "config.get"
        else backend.memory_query(params)
        if method == "memory.query"
        else backend.describe()
        if method == "runtime.describe"
        else backend.patch(params)
    )
    link = config_mod.HarnessConfigLink(lambda: connection)

    result = link.set_mode("workspace", "ask")

    assert result.committed, result.reason
    entries = backend.document["workspaces"]
    assert [item["workspaceId"] for item in entries] == ["ws:winnerwinner"], (
        "同一个目录两条登记项 = 两个身份共用一份记忆")
    assert backend.document["workspace"]["workspaceId"] == "ws:winnerwinner"
    # 第二次补丁**不带**上一轮算出来的登记片段：带着它再写，就是把输掉的 id 盖回去。
    assert set(backend.last_patch) == {
        "execTierByWorkspace", "execTier", "approvalMode"}, sorted(backend.last_patch)


def test_the_second_write_carries_no_registration_at_all(tmp_path):
    """重跑 0 增量：登记命中时补丁里根本没有 `workspaces`（也就不可能写第二份）。"""
    workspace = tmp_path / "twice"
    workspace.mkdir()
    backend, connection = service(memory_rows=[])
    backend.describe_root = display(workspace)
    link = config_mod.HarnessConfigLink(lambda: connection)

    first = link.set_mode("workspace", "ask")
    assert first.committed
    probes_after_first = len(connection.params_for("memory.query"))
    revision_after_first = backend.revision

    second = link.set_mode("host-auto", "ask")

    assert second.committed
    assert backend.revision == revision_after_first + 1, "第二次只写档位这一格"
    assert "workspaces" not in connection.params_for("config.patch")[-1]["patch"]
    assert "workspace" not in connection.params_for("config.patch")[-1]["patch"]
    assert len(backend.document["workspaces"]) == 1
    assert len(connection.params_for("memory.query")) == probes_after_first, (
        "登记表命中就不再问历史")


# ---------------------------------------------------------------------------
# 5. 同名不同路径
# ---------------------------------------------------------------------------


def test_two_directories_with_one_name_are_two_workspaces(tmp_path):
    """`a/project` 与 `b/project` 是**两个**工作区：id 不以目录名为键。"""
    first = tmp_path / "a" / "project"
    second = tmp_path / "b" / "project"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    left = registry.decide(canonical_path=str(first), legacy_rows=False)
    right = registry.decide(canonical_path=str(second), legacy_rows=False)

    assert left.workspace_id != right.workspace_id
    # 登记表里是两条独立条目，谁也不指向谁的历史。
    document = {"workspaces": [left.entry.as_document(), right.entry.as_document()]}
    assert registry.entry_for_path(document, display(first)).workspace_id == left.workspace_id
    assert registry.entry_for_path(document, display(second)).workspace_id == right.workspace_id
    assert left.entry.former_paths == () and right.entry.former_paths == ()


# ---------------------------------------------------------------------------
# 6. 显式重绑定
# ---------------------------------------------------------------------------


def test_a_former_path_is_never_claimed_automatically(tmp_path):
    """`formerPaths` 里的地址**不会**被自动认领：那正是"自动按名字匹配"的入口。

    搬家之后旧地址上完全可能是一个全新的目录，所以启动那里照样给派生 id；要拿回原来的身份，
    只有人显式点一次重绑定（`workspace_after_path_edit(keep_identity=True)`）。
    """
    old = tmp_path / "old-home"
    new = tmp_path / "new-home"
    old.mkdir()
    new.mkdir()
    ident = "ws:0123456789abcdef"
    document = {
        "workspace": {"workspaceId": ident, "canonicalPath": display(new)},
        "workspaces": [entry_document(ident, display(new),
                                      formerPaths=[display(old)])],
    }

    store = tmp_path / "store"
    store.mkdir()
    _write_store(store, document)

    workspace_id, source = registry.launch_workspace_id(store, str(old))
    assert workspace_id == derived(old), "旧地址不再等于那个身份"
    assert workspace_id != ident
    assert source == registry.SOURCE_DERIVED
    # 现在的地址当然还是那个身份：认的是 `canonicalPath`，不是"曾经在哪"。
    assert registry.launch_workspace_id(store, str(new)) == (ident, registry.SOURCE_REGISTRY)


# ---------------------------------------------------------------------------
# 7. 混合补丁与运行事实
# ---------------------------------------------------------------------------


def test_the_registration_carries_the_servers_activation_verbatim(tmp_path):
    """登记层**不翻译**激活语义：服务端说"重启后生效"，产品就照那四个字显示。

    混合补丁（换工作区 + 收紧权限）在服务端是 `restart_required` **且** `revokeImmediate`
    ——身份这一半要重启、收窄这一半立刻生效。这个判断是服务端的（`config_service.rs` 的
    `activation_for`），登记层只负责**一个字都不改**地交回：它若把"重启后生效"写成"已生效"，
    用户就会以为现在这个进程已经在新工作区里了。
    """
    workspace = tmp_path / "mixed"
    workspace.mkdir()
    backend, connection = service(memory_rows=[], revision=2)
    backend.document = {
        "workspace": {"workspaceId": "ws:oldoldoldoldold",
                      "canonicalPath": "D:/somewhere/old"},
        "execTier": "read-only",
    }
    # 服务端对"换了工作区又收窄了权限"的那一次保存给出的两个答案。
    backend.describe_root = display(workspace)
    backend.reply_override = {"activation": "restart_required", "revokeImmediate": True}
    link = config_mod.HarnessConfigLink(lambda: connection)

    result = link.set_mode("workspace", "ask")

    assert result.committed, result.reason
    assert result.activation == "restart_required", result.activation
    assert config_mod.ACTIVATION_COPY[result.activation] == "重启后生效"
    assert result.revoke_immediate is True, "收窄的「立刻生效」也不许被吃掉"
    # 文档原来那一格（另一个目录）与这一格一起进表：一旦表存在，投影指向表外的 id 会被
    # `unknown_workspace` 整份拒掉，所以这次保存必须把两边都登记上。
    paths = [item["canonicalPath"] for item in backend.document["workspaces"]]
    assert display(workspace) in paths, paths

    # 反方向：服务端说"已生效"时，登记层也不会自己升级成"重启后生效"。
    backend.reply_override = {"activation": "applied", "revokeImmediate": False}
    second = link.set_mode("host-auto", "ask")
    assert second.committed, second.reason
    assert second.activation == "applied"
    assert second.revoke_immediate is False


def test_the_document_workspace_is_only_seeded_when_it_is_absent(tmp_path):
    """`workspace` 只在缺的时候补：登记另一个目录不是"切换过去"。"""
    mine = tmp_path / "mine"
    other = tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    document = {
        "workspace": {"workspaceId": "ws:oldoldoldoldold",
                      "canonicalPath": display(other)},
        "execTier": "workspace",
        "approvalMode": "ask",
    }

    registration = registry.decide(canonical_path=str(mine), document=document,
                                  legacy_rows=False)

    assert "workspace" not in registration.patch, "登记不许替用户切工作区"
    identifiers = {item["workspaceId"] for item in registration.patch["workspaces"]}
    # 文档现在那一格也得进表，否则服务端会整份拒掉（`unknown_workspace`）。
    assert identifiers == {"ws:oldoldoldoldold", registration.workspace_id}


# ---------------------------------------------------------------------------
# seed_required_fields：查表 + 给旧文档补登记表（零调用方改动）
# ---------------------------------------------------------------------------


def test_seed_reads_the_registry_instead_of_recomputing(tmp_path):
    """`seed_required_fields` 命登记表就只认登记 id，**不**回退到派生。"""
    workspace = tmp_path / "seeded"
    workspace.mkdir()
    registered = "ws:0011223344556677"
    candidate = {
        "workspaces": [entry_document(registered, display(workspace))],
        "execTier": "workspace",
        "approvalMode": "ask",
    }

    patch = config_mod.seed_required_fields(
        candidate,
        described={"workspaceRoot": display(workspace),
                   "workspaceId": "ws:ffffeeeeddddcccc"},
    )

    assert patch["workspace"]["workspaceId"] == registered
    assert patch["workspace"]["canonicalPath"] == display(workspace)
    assert patch["workspace"]["workspaceId"] != config_mod._derived_workspace_id(
        display(workspace)
    ), "登记过的身份不许再按路径重算"


def test_seed_registers_a_legacy_document_without_changing_its_identity(tmp_path):
    """旧文档（没有登记表）在下一次保存时自动有表，而身份一个字都不变。

    这就是"兼容已有 workspace 和 scope_id"的机器判据：补出来的登记项 id == 文档原来那个，
    第二次调用不再产生 `workspaces`（0 增量）。
    """
    workspace = tmp_path / "legacy-doc"
    workspace.mkdir()
    previous = {
        "workspace": {"workspaceId": derived(workspace),
                      "canonicalPath": display(workspace)},
        "execTier": "workspace",
        "approvalMode": "ask",
    }

    patch = config_mod.seed_required_fields(
        previous,
        described={"workspaceRoot": display(workspace),
                   "workspaceId": derived(workspace)},
    )

    assert "workspace" not in patch, "已有的身份不许改写"
    assert patch["workspaces"] == [
        {"workspaceId": derived(workspace), "canonicalPath": display(workspace),
         "formerPaths": []}
    ]
    assert patch["workspaces"][0]["workspaceId"] == derived(workspace)

    merged = {**previous, **patch}
    assert config_mod.seed_required_fields(merged, described={}) == {}, "重跑 0 增量"


def test_seed_keeps_the_documented_required_fields_unchanged(tmp_path):
    """不回归：三个必填项照旧补齐，一个都不多改。"""
    workspace = tmp_path / "plain"
    workspace.mkdir()

    patch = config_mod.seed_required_fields(
        {},
        described={"workspaceRoot": display(workspace),
                   "interpreterGrant": "read-only",
                   "approvalMode": "ask"},
    )

    assert patch["execTier"] == "read-only"
    assert patch["approvalMode"] == "ask"
    assert patch["workspace"]["workspaceId"] == derived(workspace)
    assert patch["workspaces"][0]["workspaceId"] == derived(workspace)


# ---------------------------------------------------------------------------
# 启动那一侧：只读 store，命中登记表就用登记 id
# ---------------------------------------------------------------------------


def _write_store(root: Path, document: dict) -> Path:
    """造一个真 SQLite 的 store（与 `pet-store` 的 `config_documents` 同形）。"""
    database = root / "harness.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE config_documents (namespace TEXT PRIMARY KEY, revision INTEGER,"
            " document TEXT NOT NULL, updated_at TEXT NOT NULL, last_mutation_id TEXT)"
        )
        connection.execute(
            "INSERT INTO config_documents (namespace, revision, document, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (config_mod.NAMESPACE_EXECUTION, 5, json.dumps(document), REGISTERED_AT),
        )
    return database


def test_the_launch_identity_comes_from_the_registry(tmp_path):
    """子进程要带的 id：登记表里有这个目录 → 登记 id（不是派生）。"""
    workspace = tmp_path / "launch"
    workspace.mkdir()
    registered = "ws:99887766554433aa"
    store = tmp_path / "store"
    store.mkdir()
    _write_store(store, {
        "workspace": {"workspaceId": registered, "canonicalPath": display(workspace)},
        "workspaces": [entry_document(registered, display(workspace))],
    })

    workspace_id, source = registry.launch_workspace_id(store, str(workspace))

    assert (workspace_id, source) == (registered, registry.SOURCE_REGISTRY)


def test_the_launch_identity_falls_back_to_the_derivation_without_a_registry(tmp_path):
    """没有 store / 没登记 → 派生（今天的行为）。"""
    workspace = tmp_path / "no-store"
    workspace.mkdir()
    missing = tmp_path / "no-store-root"

    workspace_id, source = registry.launch_workspace_id(missing, str(workspace))

    assert (workspace_id, source) == (derived(workspace), registry.SOURCE_DERIVED)
    assert not (missing / "harness.sqlite3").exists(), "只读就是只读：不建库"


def test_reading_the_document_never_creates_or_writes_anything(tmp_path):
    """只读打开：读完之后库一个字节都不变，也不新建文件。"""
    workspace = tmp_path / "readonly"
    workspace.mkdir()
    store = tmp_path / "store-ro"
    store.mkdir()
    database = _write_store(store, {"workspaces": []})
    before = (database.stat().st_size, database.read_bytes())

    registry.read_execution_document(store)

    after = (database.stat().st_size, database.read_bytes())
    assert after == before


def test_reading_the_document_closes_the_sqlite_connection(tmp_path, monkeypatch):
    store = tmp_path / "store-close"
    store.mkdir()
    _write_store(store, {"workspaces": []})
    connections = []

    class CloseTrackingConnection(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    original = registry.sqlite3.connect

    def tracked_connect(*args, **kwargs):
        kwargs["factory"] = CloseTrackingConnection
        connection = original(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(registry.sqlite3, "connect", tracked_connect)
    registry.read_execution_document(store)

    assert connections
    assert all(connection.closed for connection in connections)


def test_an_empty_workspace_root_yields_no_identity_at_all(tmp_path):
    """取不到地址就不发身份：宁可让模型收到一条诚实的拒绝，也不编一个 id。"""
    store = tmp_path / "store-empty"
    store.mkdir()
    _write_store(store, {"workspace": {"workspaceId": "ws:x", "canonicalPath": "D:/x"},
                         "workspaces": [entry_document("ws:x", "D:/x")]})

    assert registry.launch_workspace_id(store, "") == ("", "none")


def test_the_registry_is_json_serialisable(tmp_path):
    """登记项就是文档里的 JSON：没有隐藏类型、没有第二条存储。"""
    workspace = tmp_path / "json"
    workspace.mkdir()
    registration = registry.decide(canonical_path=str(workspace), legacy_rows=False,
                                  now=REGISTERED_AT)

    encoded = json.dumps(registration.patch, ensure_ascii=False, sort_keys=True)
    assert json.loads(encoded) == registration.patch
    # 路径统一成正斜杠（Rust 侧按**这一串字符**比对与分键）。
    assert "\\" not in registration.patch["workspaces"][0]["canonicalPath"]
    assert registration.patch["workspaces"][0]["canonicalPath"] == display(workspace)


# ---------------------------------------------------------------------------
# 三处接线：启动 argv / 设置页普通保存 / 模式位保存
# ---------------------------------------------------------------------------
#
# 这一段钉的是"定义 = 生效"：每一条都从**调用方入口**进（`workspace_identity_args`、
# `workspace_after_path_edit`、`HarnessConfigLink.set_mode`），不是只测内部函数。


class FakeConfig:
    """够 `harness_root(config)` 用的最小配置（`_get` 只认 `.get(key, default)`）。"""

    def __init__(self, store_root, directory=""):
        self._store_root = str(store_root)
        self.dir = str(directory)

    def get(self, key, default=None):
        if key == "assistant_harness_root":
            return self._store_root
        return default


def test_the_launch_argv_uses_the_registered_identity(tmp_path):
    """`--workspace-id` 先查登记表（只读 store），登记过就**不**再派生。

    这是"注册后不能 fallback 重算"在启动侧的机器判据：同一个目录、只读的 store 里写着
    `ws:9988…`，argv 就必须是它；没有 store 时才回到派生（出厂状态）。
    """
    from pet.assistant import harness_session as session_mod

    workspace = tmp_path / "launch-argv"
    workspace.mkdir()
    registered = "ws:99887766554433aa"
    store = tmp_path / "store"
    store.mkdir()
    _write_store(store, {
        "workspace": {"workspaceId": registered, "canonicalPath": display(workspace)},
        "workspaces": [entry_document(registered, display(workspace))],
    })

    argv = session_mod.workspace_identity_args(
        FakeConfig(store, tmp_path), str(workspace)
    )
    assert argv == (session_mod.WORKSPACE_ID_FLAG, registered), argv
    assert registered != derived(workspace), (
        "这一条只有在登记 id 与派生 id **不同**时才有意义")

    # 没有 store（= 没有登记表）→ 派生：出厂状态，与既有 argv 钉子一致。
    empty = tmp_path / "no-store"
    argv_derived = session_mod.workspace_identity_args(FakeConfig(empty), str(workspace))
    assert argv_derived == (session_mod.WORKSPACE_ID_FLAG, derived(workspace))

    # 空地址一个参数都不发：宁可让模型收到诚实的 `scope_not_owned`。
    assert session_mod.workspace_identity_args(FakeConfig(store), "") == ()


def test_a_plain_settings_save_does_not_renumber_a_registered_workspace(tmp_path):
    """路径没改的普通保存**绝不**重算身份。

    这是这一批最重要的一条：登记 id 与派生 id 故意不同，一旦保存时重算，投影就会变成
    派生值 → 服务端 `registry_mismatch` 拒掉整次保存（或者更糟：静默换到另一个身份）。
    """
    workspace = tmp_path / "plain-save"
    workspace.mkdir()
    registered = "ws:0011223344556677"
    document = {
        "workspace": {"workspaceId": registered, "canonicalPath": display(workspace)},
        "workspaces": [entry_document(registered, display(workspace))],
    }

    projection, patch = registry.workspace_after_path_edit(document, display(workspace))

    assert projection == {"workspaceId": registered,
                          "canonicalPath": display(workspace)}, projection
    assert projection["workspaceId"] != derived(workspace), "不许回退成派生"
    assert patch == {}, "普通保存不该动登记表"


def test_switching_to_a_registered_directory_uses_that_identity(tmp_path):
    """改成另一个**已登记**的目录 = 切到那个工作区（用它的身份，不派生新的）。"""
    mine = tmp_path / "mine"
    theirs = tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    document = {
        "workspace": {"workspaceId": "ws:aaaaaaaaaaaaaaaa",
                      "canonicalPath": display(mine)},
        "workspaces": [
            entry_document("ws:aaaaaaaaaaaaaaaa", display(mine)),
            entry_document("ws:bbbbbbbbbbbbbbbb", display(theirs)),
        ],
    }

    projection, patch = registry.workspace_after_path_edit(document, display(theirs))

    assert projection["workspaceId"] == "ws:bbbbbbbbbbbbbbbb"
    assert patch == {}, "切过去不需要改登记表"


def test_switching_to_an_unregistered_directory_stays_valid(tmp_path):
    """改成没登记过的目录：派生 id + 同一补丁里给这一格登记上。

    没有这一格，服务端会以 `unknown_workspace` 拒掉**整次**保存（投影必须指向表内的项）
    ——普通保存因此变成"永远存不上"，这是 M1 必须守住的那条。
    """
    mine = tmp_path / "mine2"
    fresh = tmp_path / "fresh2"
    mine.mkdir()
    fresh.mkdir()
    document = {
        "workspace": {"workspaceId": "ws:aaaaaaaaaaaaaaaa",
                      "canonicalPath": display(mine)},
        "workspaces": [entry_document("ws:aaaaaaaaaaaaaaaa", display(mine))],
    }

    projection, patch = registry.workspace_after_path_edit(document, display(fresh))

    assert projection["workspaceId"] == derived(fresh), "新地址用派生（今天的行为）"
    identifiers = {item["workspaceId"] for item in patch["workspaces"]}
    assert identifiers == {"ws:aaaaaaaaaaaaaaaa", derived(fresh)}, (
        "旧那一格必须留着：数组是整段替换，少一条就是删别人的登记")
    assert [item["canonicalPath"] for item in patch["workspaces"]] == [
        display(mine), display(fresh)]


def test_without_a_registry_the_settings_page_still_composes_a_valid_document(tmp_path):
    """旧文档（没有登记表）：只给投影，登记表由 `seed_required_fields` 补（不重复写）。"""
    workspace = tmp_path / "legacy-page"
    workspace.mkdir()
    document = {"workspace": {"workspaceId": "", "canonicalPath": ""}}

    projection, patch = registry.workspace_after_path_edit(document, display(workspace))

    assert projection["workspaceId"] == derived(workspace)
    assert patch == {}, "没有登记表可写：登记由 seed 这一步统一做"


def test_the_mode_bit_save_registers_the_workspace_in_the_same_cas(tmp_path):
    """模式位保存把登记并进**同一次** `config.patch`；第二次保存 0 增量。

    一次性写完是服务端要求的：登记表存在时，投影指向表外的 id 会被 `unknown_workspace`
    整份拒掉，所以"先改档位、下次再登记"这条路根本不存在。
    """
    workspace = tmp_path / "mode-bit"
    workspace.mkdir()
    backend, connection = service(memory_rows=[])
    backend.describe_root = display(workspace)
    link = config_mod.HarnessConfigLink(lambda: connection)

    first = link.set_mode("workspace", "ask")

    assert first.committed, first.reason
    sent = connection.params_for("config.patch")
    assert len(sent) == 1, "一次保存一次 CAS"
    patch = sent[0]["patch"]
    registered = patch["workspaces"][0]["workspaceId"]
    assert patch["workspaces"][0]["canonicalPath"] == display(workspace)
    assert patch["workspace"] == {"workspaceId": registered,
                                 "canonicalPath": display(workspace)}
    assert patch["execTierByWorkspace"] == {display(workspace): "workspace"}
    assert backend.document["workspace"]["workspaceId"] == registered, (
        "落盘的投影就是刚登记的那一个身份")

    second = link.set_mode("host-auto", "ask")

    assert second.committed, second.reason
    assert len(connection.params_for("config.patch")) == 2
    assert "workspaces" not in connection.params_for("config.patch")[-1]["patch"], (
        "第二次保存不再写登记表（0 增量）")
    entries = backend.document["workspaces"]
    assert len(entries) == 1 and entries[0]["workspaceId"] == registered, entries


def test_a_registered_workspace_is_not_renumbered_by_a_mode_bit_save(tmp_path):
    """登记过的工作区再改档位：投影一个字都不改（普通保存不重算身份）。"""
    workspace = tmp_path / "mode-bit-registered"
    workspace.mkdir()
    registered = "ws:0011223344556677"
    document = {
        "workspace": {"workspaceId": registered, "canonicalPath": display(workspace)},
        "workspaces": [entry_document(registered, display(workspace))],
        "execTier": "workspace",
        "approvalMode": "ask",
    }
    backend, connection = service(document=document, revision=4, memory_rows=[])
    backend.describe_root = display(workspace)
    link = config_mod.HarnessConfigLink(lambda: connection)

    result = link.set_mode("host-auto", "ask")

    assert result.committed, result.reason
    patch = connection.params_for("config.patch")[-1]["patch"]
    assert "workspaces" not in patch, "登记表已存在且命中：不再写"
    assert "workspace" not in patch, "投影已经是对的：不改写"
    assert backend.document["workspace"]["workspaceId"] == registered


def test_the_settings_page_can_move_a_workspace_without_changing_its_identity(tmp_path):
    """页内重绑定（`ai-settings-workspace-rebind` 那一枚按钮）的机器判据。

    id 不变、旧地址进 `formerPaths`、**不**搬权限授权。按钮调的就是
    `_compose(..., keep_identity=True)` → 本函数，所以这一条测的是它真正会走的那条路。
    """
    old = tmp_path / "before" / "p"
    new = tmp_path / "after" / "p"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    registered = "ws:0011223344556677"
    document = {
        "workspace": {"workspaceId": registered, "canonicalPath": display(old)},
        "workspaces": [entry_document(registered, display(old))],
        "execTierByWorkspace": {display(old): "host-auto"},
    }

    projection, patch = registry.workspace_after_path_edit(
        document, display(new), keep_identity=True
    )

    assert projection["workspaceId"] == registered, "重绑定不许换身份"
    assert projection["canonicalPath"] == display(new)
    entry = patch["workspaces"][0]
    assert entry["canonicalPath"] == display(new)
    assert entry["formerPaths"] == [display(old)]
    assert "execTierByWorkspace" not in patch, "权限授权留在旧路径，不跟着搬"


def test_keeping_the_identity_does_not_steal_another_workspaces_directory(tmp_path):
    """目标目录已经是别的工作区时，"保留身份"不生效：登记表是权威，不抢身份。"""
    mine = tmp_path / "mine3"
    theirs = tmp_path / "theirs3"
    mine.mkdir()
    theirs.mkdir()
    document = {
        "workspace": {"workspaceId": "ws:aaaaaaaaaaaaaaaa",
                      "canonicalPath": display(mine)},
        "workspaces": [
            entry_document("ws:aaaaaaaaaaaaaaaa", display(mine)),
            entry_document("ws:bbbbbbbbbbbbbbbb", display(theirs)),
        ],
    }

    projection, patch = registry.workspace_after_path_edit(
        document, display(theirs), keep_identity=True
    )

    assert projection["workspaceId"] == "ws:bbbbbbbbbbbbbbbb", (
        "那个目录已经是 ws:bbbb…：保留身份不能把 ws:aaaa… 搬过去")
    assert patch == {}
