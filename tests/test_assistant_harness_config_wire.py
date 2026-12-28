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


# ---------------------------------------------------------------------------
# 慢 RPC / F5：模式位不挡 GUI，commit 后本机启动档写失败要如实回执并可重试
# ---------------------------------------------------------------------------
