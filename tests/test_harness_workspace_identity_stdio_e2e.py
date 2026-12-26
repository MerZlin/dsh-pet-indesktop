# -*- coding: utf-8 -*-
"""M1：工作区身份是**冻结**的，而且产品与 Rust 进程说的是同一个 id（真 stdio）。

`workspaceId` 过去只由 `_derived_workspace_id` 按路径派生，于是目录一改名、一搬家身份就
换了，`--workspace-id` / `runtime.describe.workspaceId` / 记忆行三份事实从那刻起互相不一致。
现在的口径是"**首次登记即冻结**"（`pet/assistant/workspace_registry.py`）：登记一次之后身份
只从登记表读，改名/搬家是**显式重绑定**（id 不变，旧地址进 `formerPaths`）。

两条用例，各钉一件事：

1. **重绑定活过一次重启**：以 `workspace_a` 登记 → 走产品真实的搬家路径（
   `workspace_after_path_edit(..., keep_identity=True)` + `config.patch` 同一个 CAS）把根改到
   `workspace_b` → 关连接、等进程退出 → 用同一个 store 以 `workspace_b` 重启。五件事必须
   同时成立：argv 的 `--workspace-id`、`runtime.describe.workspaceId`、登记表的 id 三者是
   **同一个** `frozen_id`；`workspaceRoot` / `canonicalPath` 指向 `workspace_b`；`formerPaths`
   里留着 `workspace_a`；而且**没有**给 `workspace_b` 另铸一个 id。
2. **产品与 Rust 对同一串路径给出同一个 id**：三种拼写（普通、正斜杠、尾随分隔符）各起一次
   真进程，产品算出来传进 argv 的 id 必须等于 Rust `runtime.describe` 自己报出来的 id，而且
   三种拼写只有一个 id。

两条纪律：

* **不提交模型回合**，只调 `hello` / `runtime.describe` / `config.get` / `config.patch`；
* 产品真实生成的 argv 才是判据：provider 走产品自己的 provider 路径（地址指向不可达的
  本机端口，本用例一个请求都不发），因为显式 `args` 或脚本 provider 时
  `pet/assistant/harness_session.py` 的会话启动参数拼装**不会**走 `harness_session.py::provider_cli_detail`，而 `--workspace-id`
  正是在那条路径里拼的。测试自己不重算一遍 id 去自证——真实 argv 与真实返回互相印证。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pet.assistant import ai_settings_client as settings_client  # noqa: E402
from pet.assistant import harness_config  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import workspace_registry as registry  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import HarnessClient  # noqa: E402
from pet.harness_client.instance_facts import read_declared_flag  # noqa: E402

from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    harness_binary,
    isolated,
    wait_until,
)

pytestmark = [
    pytest.mark.skipif(
        harness_binary() is None, reason="pet-harness is not built on this machine"
    ),
    pytest.mark.skipif(
        os.name != "nt",
        reason="the path spellings this guards (drive letters, backslashes) are Windows ones",
    ),
]

#: 产品真的会交给 Harness 的那个 flag（`harness_session.WORKSPACE_ID_FLAG`）。
WORKSPACE_ID_FLAG = session_mod.WORKSPACE_ID_FLAG
WORKSPACE_FLAG = "--workspace"
HARNESS_NAME = "pet-harness.exe"

#: 不可达的本机端点：产品要把这一份 provider 设置翻译成 argv，但本文件一个请求都不发。
UNREACHABLE_BASE_URL = "http://127.0.0.1:9/v1"
FAKE_MODEL = "unreachable-model"
FAKE_KEY = "not-a-real-key"


# ---------------------------------------------------------------------------
# 二进制：按需复制进 tmp_path
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def harness_copy(tmp_path_factory) -> Path:
    source = harness_binary()
    assert source is not None, "pet-harness 没构建：跳过由模块级 skipif 负责"
    target = tmp_path_factory.mktemp("pet-harness-bin") / HARNESS_NAME
    shutil.copy2(source, target)
    assert target.is_file() and target.stat().st_size > 0, target
    return target


@pytest.fixture(scope="module", autouse=True)
def _point_at_the_copy(harness_copy):
    saved = os.environ.get("PET_HARNESS_BIN")
    os.environ["PET_HARNESS_BIN"] = str(harness_copy)
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("PET_HARNESS_BIN", None)
        else:
            os.environ["PET_HARNESS_BIN"] = saved


# ---------------------------------------------------------------------------
# 进程事实
# ---------------------------------------------------------------------------


def _run(argv) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):  # pragma: no cover
        return ""
    return done.stdout or ""


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    return f'"{int(pid)}"' in _run(
        ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"]
    )


def _pids_named(name: str, executable: Path | None = None) -> set[int]:
    if executable is not None:
        expected = str(executable.resolve()).replace("'", "''")
        script = (
            f"Get-CimInstance Win32_Process -Filter \"Name='{name}'\" "
            f"| Where-Object {{ $_.ExecutablePath -eq '{expected}' }} "
            "| Select-Object -ExpandProperty ProcessId"
        )
        return {
            int(line)
            for line in _run(["powershell", "-NoProfile", "-Command", script]).splitlines()
            if line.strip().isdigit()
        }
    found: set[int] = set()
    for line in _run(
        ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"]
    ).splitlines():
        row = line.strip()
        if not row.startswith('"'):
            continue
        parts = [item.strip().strip('"') for item in row.split(",")]
        if len(parts) > 1 and parts[1].isdigit():
            found.add(int(parts[1]))
    return found


def _kill(pid: int) -> None:
    if pid:
        _run(["taskkill", "/F", "/T", "/PID", str(int(pid))])


def _display(path) -> str:
    """产品/Rust 共用的规范拼写（`pet_kernel::paths::display_path` 的 Python 镜像）。"""
    return harness_config.workspace_display_path(str(path))


def _flag_value(argv, flag: str) -> str:
    """argv 里某个 flag 的值（`--flag value` 与 `--flag=value` 两种都认）。"""
    tokens = [str(item) for item in (argv or ())]
    prefix = f"{flag}="
    for index, token in enumerate(tokens):
        if token == flag:
            return tokens[index + 1] if index + 1 < len(tokens) else ""
        if token.startswith(prefix):
            return token[len(prefix):]
    return ""


# ---------------------------------------------------------------------------
# 产品那一侧：配置 + argv
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, store: Path) -> Config:
    """一份真的 `Config`：服务商指向不可达的本机端口，只用来生成 argv（不发请求）。"""
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_root", str(store))
    config.data["chat"] = {
        "enabled": True,
        "active_provider": "local-unreachable",
        "providers": {
            "local-unreachable": {
                "name": "unreachable",
                "base_url": UNREACHABLE_BASE_URL,
                "model": FAKE_MODEL,
                "api_key": FAKE_KEY,
                "context_window": 131072,
                "max_output_tokens": 8192,
            }
        },
    }
    return config


def _launch(config, workspace, store) -> tuple[tuple, dict]:
    """产品**真的**会交给 `serve` 的那一段 argv 与子进程环境。

    这里刻意不传 `script` / `args`：那两条路会让 `provider_cli_detail` 整段被跳过，
    而 `--workspace-id` 正是在会话启动参数拼装里拼的（`pet/assistant/harness_session.py`）。
    凭据同一条路径给出（产品只走 env，不进 argv），这里给的是假 key、不可达端点。
    """
    assistant = session_mod.HarnessAssistant(
        config, workspace=str(workspace), transport=session_mod.ENGINE_STDIO
    )
    assert not assistant.model_refusal, assistant.model_refusal
    _args, provider_env, refusal = session_mod.provider_cli_detail(
        config, workspace=str(workspace), root=str(store))
    assert not refusal, refusal
    return tuple(assistant.args), dict(provider_env)


def _open(store: Path, workspace, args, env: dict) -> HarnessClient:
    return HarnessClient.open_stdio(
        str(store),
        env=dict(env),
        # 只有启动事实：不提交任何回合，Harness 也就不会去找模型。
        workspace=str(workspace),
        extra_args=list(args),
        approval="allow",
    )


def _describe(client: HarnessClient) -> dict:
    """`runtime.describe`：这条连接**自己**说它是哪个工作区（不提交回合）。"""
    return dict(client.call("runtime.describe", {}) or {})


def _close_and_wait(client: HarnessClient | None, pid: int) -> None:
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 收尾不许掩盖断言
            pass
    if pid:
        try:
            wait_until(lambda: not _pid_alive(pid), timeout=20, interval=0.1)
        except AssertionError:
            _kill(pid)
            wait_until(lambda: not _pid_alive(pid), timeout=20, interval=0.1)


# ============================================================ ① 重绑定活过重启
def test_workspace_rebind_survives_restart_with_one_id_in_argv_and_runtime_describe(
        tmp_path, harness_copy):
    """搬家保留身份：重启之后 argv / runtime.describe / 登记表说的是同一个 id。"""
    residue_before = _pids_named(HARNESS_NAME, harness_copy)
    store = tmp_path / "store"
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir(parents=True, exist_ok=True)
    workspace_b.mkdir(parents=True, exist_ok=True)
    env = child_env(tmp_path)
    config = _config(tmp_path, store)

    client = None
    first_pid = 0
    second_client = None
    second_pid = 0
    try:
        with isolated(tmp_path):
            # ---- 第一次启动：workspace_a，完成首次登记 ----------------------
            args_a, provider_env = _launch(config, workspace_a, store)
            launched_id = _flag_value(args_a, WORKSPACE_ID_FLAG)
            assert launched_id, (
                f"产品的 provider 路径没有拼出 {WORKSPACE_ID_FLAG}：{list(args_a)}")
            client = _open(store, workspace_a, args_a, {**env, **provider_env})
            facts = client.hello.instance_facts
            assert facts is not None and facts.server_pid > 0
            first_pid = int(facts.server_pid)
            # 真传进子进程的那一份 argv（不是我们猜它收到了什么）。
            spawned = tuple(client.transport.argv())
            assert _flag_value(spawned, WORKSPACE_ID_FLAG) == launched_id, spawned
            assert _flag_value(spawned, WORKSPACE_FLAG) == str(workspace_a), spawned

            registered = harness_config.HarnessConfigLink(lambda: client).set_mode(
                "workspace", "ask")
            assert registered.committed, registered.reason
            described_a = _describe(client)
            assert str(described_a.get("workspaceId") or "") == launched_id, (
                f"Rust 报的工作区 id 与 argv 不一致："
                f"{described_a.get('workspaceId')!r} vs {launched_id!r}")

            document = registry.read_execution_document(store)
            assert isinstance(document, dict), "首次登记之后 store 里必须有一份执行文档"
            frozen_id = registry.registered_workspace_id(document, _display(workspace_a))
            assert frozen_id, f"首次登记没有落下身份：{document.get('workspaces')!r}"
            assert frozen_id == launched_id, (
                f"登记的身份 {frozen_id!r} 与这条连接一直在用的 {launched_id!r} 不是同一个")

            # ---- 产品真实的搬家路径（`keep_identity=True`）------------------
            settings = settings_client.AiSettingsClient(client)
            draft = settings.load(settings_client.PAGE_EXECUTION)
            moved = dict(draft.document)
            projection, registry_patch = registry.workspace_after_path_edit(
                moved, _display(workspace_b), keep_identity=True)
            assert projection["workspaceId"] == frozen_id, projection
            moved["workspace"] = projection
            moved.update(registry_patch)
            saved = settings.save_with_receipt_retry(
                settings_client.Draft(
                    settings_client.PAGE_EXECUTION, moved, int(draft.revision)),
                attempts=2,
            )
            assert saved.committed, saved.difference_text()
            assert saved.document.get("workspace") == projection, (
                f"重绑定没有落到文档里：{saved.document!r}")

            # ---- 关连接、等第一个进程退出、用同一个 store 重启 ----------------
            _close_and_wait(client, first_pid)
            client = None

            args_b, provider_env = _launch(config, workspace_b, store)
            restarted_id = _flag_value(args_b, WORKSPACE_ID_FLAG)
            assert restarted_id == frozen_id, (
                f"重启之后 argv 里的工作区身份变了：{restarted_id!r} vs {frozen_id!r}（"
                f"登记表应该有 {registry.read_execution_document(store)!r}）")

            second_client = _open(store, workspace_b, args_b, {**env, **provider_env})
            facts = second_client.hello.instance_facts
            assert facts is not None and facts.server_pid > 0
            second_pid = int(facts.server_pid)
            spawned = tuple(second_client.transport.argv())
            assert _flag_value(spawned, WORKSPACE_ID_FLAG) == frozen_id, spawned
            assert _flag_value(spawned, WORKSPACE_FLAG) == str(workspace_b), spawned

            described_b = _describe(second_client)
            # ① argv 与运行时自报的 id 是同一个（缺字段就把话说清楚，不许跳过断言）
            assert "workspaceId" in described_b, described_b
            assert str(described_b.get("workspaceId") or "") == frozen_id, (
                f"runtime.describe.workspaceId 不是冻结的那个 id："
                f"{described_b.get('workspaceId')!r} vs {frozen_id!r}")
            # ② 工作区根指向新地址（按**同一个目录**判，不按拼写）
            assert "workspaceRoot" in described_b, described_b
            root = str(described_b.get("workspaceRoot") or "")
            assert root, "runtime.describe 没有报 workspaceRoot"
            assert Path(root).resolve() == workspace_b.resolve(), (
                f"workspaceRoot={root!r} 不是 workspace_b={str(workspace_b)!r}")
            assert "\\" not in root, f"规范拼写必须是正斜杠：{root!r}"
            # ③ 登记表：一条身份、搬到新地址、旧地址留作 formerPaths
            document = registry.read_execution_document(store) or {}
            entries = registry.entries_of(document)
            mine = [entry for entry in entries if entry.workspace_id == frozen_id]
            assert len(mine) == 1, f"登记表里 {frozen_id!r} 有 {len(mine)} 条，应该只有一条"
            entry = mine[0]
            assert Path(entry.canonical_path).resolve() == workspace_b.resolve(), (
                f"登记项还在旧地址：{entry.canonical_path!r}")
            former = [Path(item).resolve() for item in entry.former_paths]
            assert workspace_a.resolve() in former, (
                f"formerPaths 里没有旧地址 {str(workspace_a)!r}：{list(entry.former_paths)}")
            # ④ 没有给 workspace_b 另铸一个 id
            others = [
                candidate for candidate in entries
                if Path(candidate.canonical_path).resolve() == workspace_b.resolve()
                and candidate.workspace_id != frozen_id
            ]
            assert not others, f"workspace_b 被另铸了身份：{[c.workspace_id for c in others]}"
            assert len(entries) == 1, (
                f"一次搬家不该多出登记项：{[e.as_document() for e in entries]}")
            document_workspace = document.get("workspace") or {}
            assert str(document_workspace.get("workspaceId") or "") == frozen_id, (
                f"文档投影指向了别的身份：{document_workspace!r}")
    finally:
        failed = sys.exc_info()[0] is not None
        _close_and_wait(client, first_pid)
        _close_and_wait(second_client, second_pid)
        if not failed:
            after = _pids_named(HARNESS_NAME, harness_copy)
            assert not (after - residue_before), (
                f"这次运行留下了 pet-harness.exe 残留：{sorted(after - residue_before)}")


# ============================================================ ② 三种拼写一个 id
def test_workspace_id_derivation_matches_between_product_and_rust_process(tmp_path, harness_copy):
    """同一串路径的不同拼写：产品传进 argv 的 id 与 Rust 自报的 id 逐字相同。"""
    residue_before = _pids_named(HARNESS_NAME, harness_copy)
    # 三种拼写指向**同一个**目录：普通、正斜杠、尾随分隔符。
    workspace = tmp_path / "spelled"
    workspace.mkdir(parents=True, exist_ok=True)
    plain = str(workspace)
    slashes = plain.replace("\\", "/")
    trailing = plain + os.sep
    spellings = [plain, slashes, trailing]

    store = tmp_path / "store"
    env = child_env(tmp_path)
    config = _config(tmp_path, store)

    seen: list[tuple[str, str, str]] = []
    residues: list[int] = []
    try:
        with isolated(tmp_path):
            for spelling in spellings:
                args, provider_env = _launch(config, spelling, store)
                product_id = _flag_value(args, WORKSPACE_ID_FLAG)
                assert product_id, (
                    f"产品没为 {spelling!r} 拼出 {WORKSPACE_ID_FLAG}：{list(args)}")
                client = _open(store, spelling, args, {**env, **provider_env})
                pid = 0
                try:
                    facts = client.hello.instance_facts
                    assert facts is not None and facts.server_pid > 0
                    pid = int(facts.server_pid)
                    residues.append(pid)
                    spawned = tuple(client.transport.argv())
                    assert _flag_value(spawned, WORKSPACE_ID_FLAG) == product_id, (
                        f"真进程拿到的不是产品算的那一个：{spawned}")
                    described = _describe(client)
                    assert "workspaceId" in described, described
                    rust_id = str(described.get("workspaceId") or "")
                    assert rust_id, f"Rust 没报 workspaceId：{described!r}"
                    assert rust_id == product_id, (
                        f"{spelling!r}：产品传的是 {product_id!r}，Rust 报的是 {rust_id!r}")
                    assert "workspaceRoot" in described, described
                    assert Path(str(described["workspaceRoot"])).resolve() == workspace.resolve()
                    seen.append((spelling, product_id, rust_id))
                finally:
                    _close_and_wait(client, pid)
    finally:
        failed = sys.exc_info()[0] is not None
        for pid in residues:
            _close_and_wait(None, pid)
        if not failed:
            after = _pids_named(HARNESS_NAME, harness_copy)
            assert not (after - residue_before), (
                f"这次运行留下了 pet-harness.exe 残留：{sorted(after - residue_before)}")

    ids = {item[1] for item in seen}
    assert len(ids) == 1, (
        f"同一串路径的三种拼写产生了 {len(ids)} 个 id：{seen}——"
        "那意味着同一个目录被当成两个工作区")
