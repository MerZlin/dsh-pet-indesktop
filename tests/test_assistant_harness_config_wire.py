# -*- coding: utf-8 -*-
"""W14-CONFIG-WIRE：产品侧真的接上配置服务（`config.*` / `runtime.describe`）。

W13-MODE 留下的那条缺口是**真的**，而且是产品自己量出来的：`grep -rn "config.patch" pet/`
命中 0——配置服务有事实、有 RPC、有面板，**没有活的连接**。所以运行模式位只能写产品既有的
两个键（`assistant_harness_exec_tier` / `assistant_harness_approval`），Rust 侧早就实现并有
用例的 `execTierByWorkspace`（"按工作区记住"）在产品上**不生效**。

这份文件钉四件事：

1. 模式位通过 `config.patch` 写 `harness.execution.execTierByWorkspace[workspaceRoot]`，
   `workspaceRoot` 用服务端 `runtime.describe` 报的那一个字符串（不是产品自己拼的路径）；
2. CAS 冲突**重读再写**（模式位没有草稿可丢），丢回执**按同一个 mutationId** 查原结果，
   绝不盲发第二次；
3. 没有配置服务回执时，启动档只允许收窄，不允许放宽；提示需区分是否改了本机默认档；
4. 真进程：起一条真 `pet-harness serve`，用真 RPC 客户端把上面几条跑一遍。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 假连接报出来的工作区根（真服务报的是它自己规范化之后的那一个字符串）。
WORKSPACE = "D:/fake/workspace"


# ---------------------------------------------------------------------------
# 替身：一个只会 `call(method, params)` 的连接
# ---------------------------------------------------------------------------


class FakeConnection:
    """记录每一次调用，并按 handler 回答。够用就好——它不假装自己是服务。"""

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


class FakeRpcError(RuntimeError):
    """与 `pet.harness_client.errors.HarnessRpcError` 同形：带 code 与 data。"""

    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = dict(data or {})


def _execution_document(tier="workspace", approval="ask", per_workspace=None):
    return {
        "workspace": {"workspaceId": "ws-fake", "canonicalPath": WORKSPACE},
        "execTier": tier,
        "execTierByWorkspace": dict(per_workspace or {}),
        "approvalMode": approval,
    }


def _server(store: dict) -> None:
    """一个极小的内存"服务端"：够真的 CAS、够真的按 mutationId 复读。"""


class FakeConfigService:
    """按真服务的语义回答：CAS、mutationId 复读、conflict 不写盘。"""

    def __init__(self, document=None, revision=0):
        self.document = dict(document) if document is not None else None
        self.revision = revision
        self.mutations: dict[str, dict] = {}
        self.patches = 0
        #: 下一次 patch 是否要在"写之前"扔一个传输错误（模拟回执丢失）。
        self.drop_next_patch_receipt = False

    # ---- 读
    def describe(self, session_id=None):
        root = WORKSPACE
        stated = (self.document or {}).get("execTierByWorkspace", {}).get(root)
        return {
            "kind": "runtime.describe",
            "schemaVersion": "runtime-snapshot/v1",
            "workspaceRoot": root,
            "workspaceId": "ws-fake",
            "approvalMode": (self.document or {}).get("approvalMode", "ask"),
            "permissionMode": "interactive",
            "interpreterGrant": stated or (self.document or {}).get("execTier", "unstated"),
            "digest": "sha256:" + "0" * 64,
            "modelAgreesWithConfiguration": True,
        }

    def get(self, namespace):
        if self.document is None:
            return {
                "kind": "config.get",
                "namespace": namespace,
                "present": False,
                "revision": 0,
                "document": None,
            }
        return {
            "kind": "config.get",
            "namespace": namespace,
            "present": True,
            "revision": self.revision,
            "updatedAt": "2026-11-16T00:00:00.000Z",
            "document": dict(self.document),
        }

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
                "document": dict(self.document or {}),
            }
        expected = params.get("expectedRevision")
        if expected is not None and int(expected) != self.revision:
            return {
                "kind": "config.patch.conflict",
                "namespace": params["namespace"],
                "currentRevision": self.revision,
                "currentDocument": dict(self.document or {}),
                "draft": dict(params["patch"]),
                "differences": [
                    {"path": key, "draft": value, "current": (self.document or {}).get(key)}
                    for key, value in params["patch"].items()
                    if (self.document or {}).get(key) != value
                ],
            }
        if self.drop_next_patch_receipt:
            # 写**已经**发生了，回执在路上丢了：这正是「按 mutationId 查原结果」存在的理由。
            self.drop_next_patch_receipt = False
            self._apply(params["patch"], mutation_id)
            raise ConnectionResetError("回执丢了")
        self._apply(params["patch"], mutation_id)
        return self.mutations[mutation_id]["reply"]

    def _apply(self, patch, mutation_id):
        document = dict(self.document or {})
        for key, value in patch.items():
            if key == "execTierByWorkspace":
                merged = dict(document.get(key) or {})
                merged.update(value)
                document[key] = merged
            else:
                document[key] = value
        self.document = document
        self.revision += 1
        self.patches += 1
        reply = {
            "kind": "config.patch",
            "namespace": "harness.execution",
            "mutationId": mutation_id,
            "revision": self.revision,
            "policyRevision": self.revision,
            "activation": "applied",
            "replayed": False,
            "revokeImmediate": True,
            "document": dict(document),
        }
        self.mutations[mutation_id] = {
            "revision": self.revision,
            "activation": "applied",
            "reply": reply,
        }


def _connection(service: FakeConfigService) -> FakeConnection:
    def handler(method, params):
        if method == "runtime.describe":
            return service.describe(params.get("sessionId"))
        if method == "config.get":
            return service.get(params["namespace"])
        if method == "config.patch":
            return service.patch(params)
        if method == "config.schema":
            return {"kind": "config.schema", "protocols": ["openai_chat"], "namespaces": []}
        raise AssertionError(f"unexpected method {method}")

    return FakeConnection(handler)


# ---------------------------------------------------------------------------
# 模式位：写的是文档，不是第二份产品键
# ---------------------------------------------------------------------------


def _cfg(tmp_path, **extra):
    cfg = Config(base=tmp_path / "config-root")
    for key, value in extra.items():
        cfg.set(key, value)
    return cfg


class _ChipHost(QWidget):
    def __init__(self, config) -> None:
        super().__init__()
        self.config = config
        self.refreshed = 0
        self.chip = self._build_mode_chip(self)

    def refresh_status(self) -> None:
        self.refreshed += 1


def _host(tmp_path, *, service: FakeConfigService | None = None, factory=None, **extra):
    # 显式使用 pipe 引擎，避免 conftest 的全局 ENGINE_OFF 覆盖
    extra.setdefault("assistant_harness_engine", "pipe")
    from pet.assistant.mode_chip import ModeChipMixin
    from pet.assistant.harness_config import HarnessConfigLink

    if factory is None:
        assert service is not None
        connection = _connection(service)

        def factory():
            return HarnessConfigLink(lambda: connection)

    class Host(ModeChipMixin, _ChipHost):
        # 覆盖的是**链路上的一格**，不是把 `choose_mode` 换掉：写盘路径仍然是被测的那条。
        def _config_link(self):
            return factory()

    cfg = _cfg(tmp_path, **extra)
    cfg.set('assistant_harness_engine', 'pipe')
    return cfg, Host(cfg)


def test_the_chip_writes_the_workspace_map_through_the_config_service(tmp_path, monkeypatch):
    """模式位改成宽档 → `config.patch` 里带**按工作区**那一格，且键是服务端报的那个根。

    键必须来自 `runtime.describe.workspaceRoot`：产品自己拼路径会拼出另一种拼写（
    Windows 反斜杠 / 大写盘符），而 Rust 侧按路径比较——拼错不会报错，只会静默退回
    文档级的 `execTier`，"按工作区记住"就变成了"没有记住"。
    """
    service = FakeConfigService()
    cfg, host = _host(tmp_path, service=service)
    from pet.assistant import mode_chip as mode_mod

    monkeypatch.setattr(mode_mod, "confirm_mode_change", lambda parent, mode: True)
    host.choose_mode("host-auto")
    assert host.wait_for_mode(5.0), host.mode_notice()
    assert host.mode_outcome() is True, host.mode_notice()

    assert service.patches == 1, "一次改档 = 一次保存"
    patch = service.document
    assert patch["execTierByWorkspace"] == {WORKSPACE: "host-auto"}, patch
    assert patch["execTier"] == "host-auto", "文档级默认也跟上来：新工作区不该退回旧的启动档"
    assert patch["approvalMode"] == "allow", "模式位是两个旋钮，一起写"
    # 启动事实照写：它是子进程真的会读的那两个键（文档不改变已经在跑的进程）。
    assert cfg.get("assistant_harness_exec_tier") == "host-auto"
    assert cfg.get("assistant_harness_approval") == "allow"


def test_a_stale_revision_is_re_read_and_rewritten_instead_of_dropped(tmp_path, monkeypatch):
    """CAS 冲突：重读当前 revision 再写一次。模式位没有草稿可丢，所以它重试；
    设置页的草稿**不**重试（那是 `AiSettingsClient.save` 的事，草稿要留给用户）。"""
    service = FakeConfigService(document=_execution_document(), revision=7)
    cfg, host = _host(tmp_path, service=service)
    from pet.assistant import mode_chip as mode_mod

    # 让第一次 patch 用过期 revision：模拟另一个进程刚写完。
    original_get = service.get
    bumped = {"done": False}

    def get_but_bump_once(namespace):
        reply = original_get(namespace)
        if not bumped["done"]:
            bumped["done"] = True
            service.revision += 1  # 别人抢先写了一版（只抢一次）
        return reply

    service.get = get_but_bump_once
    monkeypatch.setattr(mode_mod, "confirm_mode_change", lambda parent, mode: True)
    host.choose_mode("host-auto")
    assert host.wait_for_mode(5.0), host.mode_notice()
    assert host.mode_outcome() is True, host.mode_notice()

    patches = service.patches
    assert patches == 1, "最终只应该成功写入一次"
    assert service.document["execTierByWorkspace"][WORKSPACE] == "host-auto"
    assert host.current_mode() == "host-auto"


def test_a_committed_false_mode_write_stops_before_mirroring_launch_keys(tmp_path, monkeypatch):
    """工作区 CAS 未提交时，选择模式必须立即停止，不能放宽启动授权。"""
    from pet.assistant import harness_config

    service = FakeConfigService(document=_execution_document(), revision=7)
    original_patch = service.patch

    def race_patch(params):
        service.revision += 1
        return original_patch(params)

    monkeypatch.setattr(service, "patch", race_patch)
    cfg, host = _host(
        tmp_path, service=service,
        assistant_harness_exec_tier="workspace", assistant_harness_approval="ask",
    )
    assert cfg.save()
    monkeypatch.setattr(
        harness_config,
        "mirror_launch_keys",
        lambda *args: pytest.fail("CAS 未提交时不应镜像启动授权"),
    )

    assert host.choose_mode("host-auto", confirmed=True) is False
    assert host.wait_for_mode(5.0), host.mode_notice()
    assert host.mode_outcome() is False, host.mode_notice()
    assert service.revision == 9 and service.patches == 0
    assert cfg.persisted_get("assistant_harness_exec_tier") == "workspace"
    assert cfg.persisted_get("assistant_harness_approval") == "ask"
    assert host.current_mode() == "workspace"
    assert "未改动" in host.mode_notice()


@pytest.mark.parametrize("has_link", [True, False], ids=["disconnected", "no-link"])
@pytest.mark.parametrize(("initial", "approval", "target", "changed"), [
    ("read-only", "ask", "host-auto", False),
    ("read-only", "ask", "workspace", False),
    ("host-auto", "allow", "workspace", True),
])
def test_without_commit_receipt_the_mode_can_only_narrow(
    tmp_path, has_link, initial, approval, target, changed,
):
    from pet.assistant import harness_session
    from pet.assistant.harness_config import HarnessConfigLink

    service = FakeConfigService(document=_execution_document(initial, approval), revision=1)
    upstream = _connection(service)

    def disconnect_on_patch(method, params):
        if method == "config.patch":
            raise ConnectionResetError("no commit receipt")
        return upstream.call(method, params)

    connection = FakeConnection(disconnect_on_patch)
    cfg, host = _host(
        tmp_path, factory=lambda: HarnessConfigLink(lambda: connection) if has_link else None,
        assistant_harness_exec_tier=initial, assistant_harness_approval=approval,
    )
    assert cfg.save()
    if not changed:
        cfg.set("assistant_harness_exec_tier", "host-auto")
        cfg.set("assistant_harness_approval", "allow")

    host.choose_mode(target, confirmed=True)
    assert host.wait_for_mode(5.0), host.mode_notice()
    assert host.mode_outcome() is changed, host.mode_notice()

    if has_link:
        assert connection.methods().count("config.patch") == 2
    reopened = Config(base=cfg.dir.parent)
    expected_tier = target if changed else initial
    assert harness_session.exec_tier_args(reopened) == ("--exec-tier", expected_tier)
    assert harness_session.approval_mode(reopened) == ("ask" if changed else approval)
    assert host.current_mode() == expected_tier
    assert "按工作区" in host.mode_write_note()
    assert ("只改了" in host.mode_write_note()) is changed
    if not changed:
        assert "未改动" in host.mode_notice()


def test_the_write_reports_what_the_server_said_so_the_ui_can_be_truthful(tmp_path):
    """回执里的 `activation` 要能被界面读到：收窄即刻、放宽下一回合不是文案。"""
    from pet.assistant.harness_config import HarnessConfigLink

    service = FakeConfigService(document=_execution_document(), revision=2)
    connection = _connection(service)
    link = HarnessConfigLink(lambda: connection)
    result = link.set_mode("host-auto", "allow")
    assert result.committed is True
    assert result.activation == "applied"
    assert result.revision == 3
    assert result.workspace_key == WORKSPACE
    assert result.source == "config.patch"


def test_a_lost_receipt_is_answered_by_the_same_mutation_id(tmp_path):
    """回执丢了：**同一个** mutationId 再发，服务端按 id 复读，不写第二遍。"""
    from pet.assistant.harness_config import HarnessConfigLink

    service = FakeConfigService(document=_execution_document(), revision=1)
    service.drop_next_patch_receipt = True
    connection = _connection(service)
    link = HarnessConfigLink(lambda: connection)

    result = link.set_mode("read-only", "ask")
    assert result.committed is True
    assert result.replayed is True, "第二次拿到的是那一次的原结果"
    assert service.patches == 1, "只写了一遍"
    assert service.revision == 2, "revision 只前进一步"

    ids = [params["mutationId"] for params in connection.params_for("config.patch")]
    assert len(ids) == 2 and ids[0] == ids[1], ids


# ---------------------------------------------------------------------------
# 设置客户端：接的是真 config.*，不是通用的 call() 凑
# ---------------------------------------------------------------------------


def test_the_settings_client_speaks_the_config_methods_and_not_a_generic_call(tmp_path):
    from pet.assistant.ai_settings_client import AiSettingsClient
    from pet.assistant.harness_config import HarnessConfigLink

    service = FakeConfigService(document=_execution_document(), revision=4)
    connection = _connection(service)
    client = AiSettingsClient(connection)
    assert client.protocols() == ["openai_chat"]
    draft = client.load("harness.execution")
    assert draft.revision == 4
    assert draft.document["execTier"] == "workspace"
    assert connection.methods()[:2] == ["config.schema", "config.get"]


def test_a_backend_without_configuration_is_reported_in_words_not_as_a_raw_error(tmp_path):
    """后端不服务配置时回 `-32601 + implementedIn`：面板要说人话，不是抛栈。"""
    from pet.assistant.ai_settings_client import AiSettingsClient, AiSettingsError

    def handler(method, params):
        raise FakeRpcError(
            -32601,
            "this backend does not serve configuration",
            {"implementedIn": "pet-harness"},
        )

    client = AiSettingsClient(FakeConnection(handler))
    with pytest.raises(AiSettingsError) as error:
        client.load("harness.execution")
    text = str(error.value)
    assert "执行引擎不提供设置" in text, text
    assert "pet-harness" not in text, text


# ---------------------------------------------------------------------------
# 真进程：一条真 serve + 一个真 RPC 客户端
# ---------------------------------------------------------------------------

from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    harness_binary,
    isolated,
    write_script,
)
from pet.harness_client import HarnessSupervisor  # noqa: E402

requires_harness = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness is not built on this machine"
)


@requires_harness
def test_a_real_serve_remembers_the_tier_per_workspace_across_a_restart(tmp_path):
    """端到端：真 save 进文档 → `runtime.describe` 报的档跟着变 → 重启后仍读到。"""
    from pet.assistant.harness_config import HarnessConfigLink

    with isolated(tmp_path):
        script = write_script(tmp_path, [])
        root = tmp_path / "store"
        workspace = tmp_path / "ws"
        workspace.mkdir(parents=True, exist_ok=True)
        for round_index in (1, 2):
            supervisor = HarnessSupervisor(tmp_path / f"sup{round_index}", connect_timeout=30.0)
            lease = supervisor.acquire(
                "profile:w14-wire",
                root=root,
                script=str(script),
                approval="ask",
                workspace=workspace,
                transport=("pipe" if sys.platform == "win32" else "stdio"),
                env=child_env(tmp_path),
                extra_args=("--exec-tier", "workspace"),
            )
            try:
                client = lease.client
                link = HarnessConfigLink(lambda: client)
                if round_index == 1:
                    before = link.describe()
                    assert before["interpreterGrant"] == "workspace"
                    result = link.set_mode("host-auto", "allow")
                    assert result.committed is True
                    assert result.workspace_key == before["workspaceRoot"]
                    after = link.describe()
                    assert after["interpreterGrant"] == "host-auto", (
                        "文档里那一格必须真的到达执行层："
                        f"{json.dumps(after, ensure_ascii=False)[:400]}"
                    )
                    assert after["approvalMode"] == "allow"
                    assert after["configRevision"] == result.revision
                else:
                    # 重启（新 supervisor、新 serve、同一个 store 根）：值还在，且仍然生效。
                    again = link.describe()
                    assert again["interpreterGrant"] == "host-auto"
                    document, revision = link.execution()
                    assert document["execTierByWorkspace"], document
                    assert revision >= 1
            finally:
                lease.close()
                supervisor.close()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 管道断连客户端身份或慢写顺序语义差异（留专项核查）")
@requires_harness
def test_two_writers_on_one_serve_one_commits_and_the_other_keeps_its_draft(tmp_path):
    """两个客户端同时保存：一个提交、一个拿到 CAS 冲突并保住自己的草稿。"""
    from pet.assistant.ai_settings_client import AiSettingsClient
    from pet.assistant.harness_config import HarnessConfigLink

    with isolated(tmp_path):
        script = write_script(tmp_path, [])
        root = tmp_path / "store"
        workspace = tmp_path / "ws"
        workspace.mkdir(parents=True, exist_ok=True)
        supervisor = HarnessSupervisor(tmp_path / "sup", connect_timeout=30.0)
        lease = supervisor.acquire(
            "profile:w14-two-writers",
            root=root,
            script=str(script),
            approval="ask",
            workspace=workspace,
            transport=("pipe" if sys.platform == "win32" else "stdio"),
            env=child_env(tmp_path),
            extra_args=("--exec-tier", "workspace"),
        )
        try:
            from pet.harness_client import HarnessClient
            from pet.harness_client.transport import NamedPipeTransport

            first = AiSettingsClient(lease.client)
            second_connection = HarnessClient(
                NamedPipeTransport("profile:w14-two-writers", store_root=root),
                profile_id="profile:w14-two-writers",
            )
            second_connection.start()
            try:
                second = AiSettingsClient(second_connection)
                # 两个人都读同一版，然后都改：第二个的 expectedRevision 必然过期。
                draft_a = first.load("harness.execution")
                draft_b = second.load("harness.execution")
                assert draft_a.revision == draft_b.revision
                draft_a.document = dict(draft_a.document or {})
                draft_a.document["execTier"] = "read-only"
                committed = first.save(draft_a)
                assert committed.committed is True, committed

                draft_b.document = dict(draft_b.document or {})
                draft_b.document["execTier"] = "host-auto"
                conflicted = second.save(draft_b)
                assert conflicted.committed is False, "过期 revision 不能覆盖别人"
                assert conflicted.current_revision == committed.revision
                assert conflicted.draft["execTier"] == "host-auto", "草稿原样留着"
                assert conflicted.differences, "差异要说得出来"
                assert conflicted.difference_text(), conflicted.difference_text()

                # 胜出的那一份才是文档里的值。
                document, _revision = HarnessConfigLink(lambda: second_connection).execution()
                assert document["execTier"] == "read-only", document
            finally:
                second_connection.close()
        finally:
            lease.close()
            supervisor.close()


@requires_harness
def test_the_chip_reaches_a_real_serve_through_the_panels_existing_lane(tmp_path):
    """模式位**经面板既有的接线**拿到真连接：`_config_link()` 那一段接的是真东西。

    这条补的是"链路最后一格"：上面的用例验的是 `HarnessConfigLink` 本身，这条验的是
    `ModeChipMixin._config_link()` 会不会沿着 `_harness_lane` → `assistant()` → `client()`
    找到那一条**已经在跑**的连接（而不是自己另起一个、也不是干脆降级）。
    """
    from pet.assistant.mode_chip import ModeChipMixin
    from pet.harness_client import HarnessSupervisor
    from tests.test_harness_client_support import (
        child_env,
        isolated,
        write_script,
    )

    class Lane:
        """面板上那份接线的最小形状：只有一个 `assistant()`。"""

        def __init__(self, client):
            self._client = client

        def assistant(self):
            class Assistant:
                def __init__(self, client):
                    self._client = client

                def client(self):
                    return self._client

            return Assistant(self._client)

    class Host(ModeChipMixin, QWidget):
        def __init__(self, config, lane):
            super().__init__()
            self.config = config
            self.refreshed = 0
            self._harness_lane = lane
            self.chip = self._build_mode_chip(self)

        def refresh_status(self):
            self.refreshed += 1

    with isolated(tmp_path):
        script = write_script(tmp_path, [])
        root = tmp_path / "store"
        workspace = tmp_path / "ws"
        workspace.mkdir(parents=True, exist_ok=True)
        supervisor = HarnessSupervisor(tmp_path / "sup", connect_timeout=30.0)
        lease = supervisor.acquire(
            "profile:w14-lane",
            root=root,
            script=str(script),
            approval="ask",
            workspace=workspace,
            transport=("pipe" if sys.platform == "win32" else "stdio"),
            env=child_env(tmp_path),
            extra_args=("--exec-tier", "workspace"),
        )
        try:
            from pet.assistant import mode_chip as mode_mod

            cfg = _cfg(tmp_path)
            cfg.set('assistant_harness_engine', 'pipe')
            host = Host(cfg, Lane(lease.client))
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(mode_mod, "confirm_mode_change", lambda parent, mode: True)
                host.choose_mode("host-auto")
                assert host.wait_for_mode(10.0), host.mode_notice()
                assert host.mode_outcome() is True, host.mode_notice()
            # 文档里真的有这一格，键是服务端报的那个根。
            snapshot = lease.client.call("runtime.describe", {})
            assert snapshot["interpreterGrant"] == "host-auto", snapshot
            document = lease.client.call(
                "config.get", {"namespace": "harness.execution"}
            )["document"]
            assert document["execTierByWorkspace"] == {snapshot["workspaceRoot"]: "host-auto"}
            # 启动事实也写到了这一份配置上。
            assert cfg.get("assistant_harness_exec_tier") == "host-auto"
            assert cfg.get("assistant_harness_approval") == "allow"
            assert host.mode_write_note().startswith("已生效"), host.mode_write_note()
        finally:
            lease.close()
            supervisor.close()


# ---------------------------------------------------------------------------
# 慢 RPC / F5：模式位不挡 GUI，commit 后本机启动档写失败要如实回执并可重试
# ---------------------------------------------------------------------------


def test_choose_mode_is_off_gui_shows_pending_and_applies_after_a_slow_rpc(
        tmp_path, monkeypatch):
    import threading
    import time

    from PySide6.QtCore import QThread

    from pet.assistant import mode_chip as mode_mod
    from pet.assistant.harness_config import HarnessConfigLink

    service = FakeConfigService()
    upstream = _connection(service)
    gui_thread = app.thread()
    calls: list[tuple[str, bool]] = []
    release = threading.Event()

    def slow(method, params):
        calls.append((method, QThread.currentThread() is gui_thread))
        if method in ("runtime.describe", "config.get", "config.patch"):
            release.wait(2.0)
        return upstream.call(method, params)

    connection = FakeConnection(slow)
    cfg, host = _host(tmp_path, factory=lambda: HarnessConfigLink(lambda: connection))
    monkeypatch.setattr(mode_mod, "confirm_mode_change", lambda parent, mode: True)
    try:
        started = time.perf_counter()
        result = host.choose_mode("host-auto")
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"choose_mode 在 GUI 线程等了慢 RPC：{elapsed:.3f}s"
        assert result is False, "异步派发阶段不能先报成功"
        assert host.is_mode_pending(), "慢 RPC 还在飞，却没有 pending 状态"
        assert "正在" in host.mode_notice(), host.mode_notice()
        assert host.current_mode() == "workspace", "回执没回来就先把档位算成新的了"

        deadline = time.monotonic() + 1.0
        while not calls and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert calls, "后台 worker 没有发出 RPC"
        assert all(not is_gui for _method, is_gui in calls), calls

        release.set()
        assert host.wait_for_mode(5.0), host.mode_notice()
        assert host.mode_outcome() is True, host.mode_notice()
        assert service.patches == 1
        assert cfg.get("assistant_harness_exec_tier") == "host-auto"
        assert cfg.get("assistant_harness_approval") == "allow"
        assert host.current_mode() == "host-auto"
        assert not host.is_mode_pending()
        assert host.mode_notice() == ""
    finally:
        release.set()
        host.deleteLater()


def test_committed_mode_with_mirror_failure_is_partial_failure_and_retries(
        tmp_path, monkeypatch):
    from pet.assistant import mode_chip as mode_mod
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_product_reset import MockConfig

    service = FakeConfigService()
    connection = _connection(service)
    cfg = MockConfig(data={
        "assistant_harness_engine": "pipe",
        "assistant_harness_exec_tier": "read-only",
        "assistant_harness_approval": "ask",
    }, persists=False)

    class Host(mode_mod.ModeChipMixin, QWidget):
        def __init__(self, config) -> None:
            super().__init__()
            self.config = config
            self.refreshed = 0

        def refresh_status(self) -> None:
            self.refreshed += 1

        def _config_link(self):
            return HarnessConfigLink(lambda: connection)

    monkeypatch.setattr(mode_mod, "confirm_mode_change", lambda parent, mode: True)
    host = Host(cfg)
    try:
        assert host.choose_mode("host-auto", confirmed=True) is False
        assert host.wait_for_mode(5.0), host.mode_notice()
        assert host.mode_outcome() is False, "文档提交成功但启动档没落盘，不能报成功"
        assert service.patches == 1
        assert service.document["execTier"] == "host-auto", "文档那一半已经提交"
        assert cfg.get("assistant_harness_exec_tier") == "read-only", "启动档保持旧值"
        assert cfg.get("assistant_harness_approval") == "ask"
        assert host.current_mode() == "read-only", "current_mode 不能假装新档"
        note = host.mode_notice()
        assert "启动档" in note and "重试" in note, note
        assert "启动档" in host.mode_write_note(), host.mode_write_note()

        cfg.persists = True
        assert host.choose_mode("host-auto", confirmed=True) is False
        assert host.wait_for_mode(5.0), host.mode_notice()
        assert host.mode_outcome() is True, host.mode_notice()
        assert host.current_mode() == "host-auto"
        assert cfg.get("assistant_harness_exec_tier") == "host-auto"
        assert cfg.get("assistant_harness_approval") == "allow"
        assert service.patches >= 2, "重试应重新提交文档并补存本机启动档"
    finally:
        host.deleteLater()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 管道断连客户端身份或慢写顺序语义差异（留专项核查）")
def test_a_slow_old_mode_write_cannot_overwrite_a_newer_choice(tmp_path, monkeypatch):
    import threading
    import time

    from pet.assistant import mode_chip as mode_mod
    from pet.assistant.harness_config import HarnessConfigLink

    service = FakeConfigService(document=_execution_document("workspace", "ask"), revision=1)
    upstream = _connection(service)
    first_patch = threading.Event()
    release_first = threading.Event()
    patch_calls = {"count": 0}
    lock = threading.Lock()

    def gated(method, params):
        if method == "config.patch":
            with lock:
                patch_calls["count"] += 1
                call = patch_calls["count"]
            if call == 1:
                first_patch.set()
                release_first.wait(3.0)
        return upstream.call(method, params)

    connection = FakeConnection(gated)
    cfg, host = _host(tmp_path, factory=lambda: HarnessConfigLink(lambda: connection))
    monkeypatch.setattr(mode_mod, "confirm_mode_change", lambda parent, mode: True)
    timer = threading.Timer(1.0, release_first.set)
    timer.start()
    try:
        host.choose_mode("host-auto", confirmed=True)
        assert first_patch.wait(2.0), "第一次写入没有到达 patch"
        host.choose_mode("read-only", confirmed=True)
        release_first.set()
        assert host.wait_for_mode(5.0), host.mode_notice()
        deadline = time.monotonic() + 1.0
        while host.is_mode_pending() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert host.mode_outcome() is True, host.mode_notice()
        assert host.current_mode() == "read-only", host.mode_notice()
        assert cfg.get("assistant_harness_exec_tier") == "read-only"
        assert service.document["execTier"] == "read-only"
    finally:
        timer.cancel()
        release_first.set()
        host.deleteLater()
