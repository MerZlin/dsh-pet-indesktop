# -*- coding: utf-8 -*-
"""`harness.execution.taskChildren` 是一条真配置（F0 Task 4）。

现场：`taskChildren` 一直是 CLI 参数与进程内的一个数——产品这一侧的配置服务里根本没有这个
键（`unknown_field: taskChildren is not part of harness.execution v1`），所以"最多几个子任务"
这件事没法从设置面读到、也没法改；而 `task.spawn` 的描述还在说"你的高级设置允许 1–4"，
那是一个**没有的**界面。

这份文件钉四条（都在真进程上跑：`pet-harness serve` + 真 RPC 客户端）：

1. 服务**公布**了这个字段：`config.schema` 的 `harness.execution` 里有 `taskChildren`，
   并且能用"子任务/并行"这类词搜到——F1 的画布才有东西可画；
2. 合法值（0..4 的整数）能存进去，`config.get` 读得回来，重启后还在；
3. `-1` / `5` / `"2"` / `true` 被**校验拒绝**，且文档不变（不是"存进去再纠正"）；
4. 工具描述不再声称存在一个高级设置界面：这个数字的来源是文档，拒绝里带的是真实数字。

运行时的效果（0 拒绝新 spawn、1/2/4 的真实上限、运行中改值只影响下一次 spawn）在 Rust 侧：
`crates/pet-harness/tests/task_foundation.rs` 的 `task_children_*` / `a_cap_saved_at_runtime_*`。
"""

from __future__ import annotations
import sys

import pytest

from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    harness_binary,
    isolated,
    write_script,
)

requires_harness = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness is not built on this machine"
)

EXECUTION = "harness.execution"
PROFILE = "profile:f0-task4"


def _serve(tmp_path, *, round_index: int = 1):
    """一条真 `pet-harness serve`，与它的一条真连接。调用方负责 `close()`。"""
    from pet.harness_client import HarnessSupervisor

    script = write_script(tmp_path, [])
    supervisor = HarnessSupervisor(
        tmp_path / f"sup{round_index}", connect_timeout=30.0
    )
    lease = supervisor.acquire(
        PROFILE,
        root=tmp_path / "store",
        script=str(script),
        approval="ask",
        workspace=tmp_path / "ws",
        transport=("pipe" if sys.platform == "win32" else "stdio"),
        env=child_env(tmp_path),
        extra_args=("--exec-tier", "workspace", "--task-children", "2"),
    )
    return supervisor, lease


def _document(**extra):
    document = {
        "workspace": {"workspaceId": "ws:f0", "canonicalPath": "D:/fake/workspace"},
        "execTier": "workspace",
        "approvalMode": "ask",
        "budgets": {
            "maxRequests": 40,
            "maxInputTokens": 400000,
            "maxOutputTokens": 32000,
            "maxWallClockSeconds": 1800,
        },
        "disabledTools": [],
        "hostServices": {"webSearchEngine": "none"},
    }
    document.update(extra)
    return document


# ---------------------------------------------------------------------------
# 1. 服务公布了这个字段
# ---------------------------------------------------------------------------

@requires_harness
def test_the_execution_schema_publishes_task_children(tmp_path):
    from pet.assistant.ai_settings_client import AiSettingsClient

    with isolated(tmp_path):
        supervisor, lease = _serve(tmp_path)
        try:
            client = AiSettingsClient(lease.client)
            fields = client.fields(EXECUTION)
            paths = [str(field.get("path")) for field in fields]
            assert "taskChildren" in paths, f"面板要能画它：{paths}"
            row = next(field for field in fields if field.get("path") == "taskChildren")
            assert row.get("kind") == "integer", row
            assert client.search("子任务"), "用用户会打的词要搜得到"
        finally:
            lease.close()
            supervisor.close()


# ---------------------------------------------------------------------------
# 2/3. 合法值存得进、非法值进不去
# ---------------------------------------------------------------------------

@requires_harness
def test_a_legal_task_children_is_stored_and_a_bad_one_is_refused_and_not_stored(tmp_path):
    from pet.assistant.ai_settings_client import AiSettingsClient
    from pet.assistant.harness_config import HarnessConfigLink

    with isolated(tmp_path):
        supervisor, lease = _serve(tmp_path)
        try:
            client = AiSettingsClient(lease.client)
            link = HarnessConfigLink(lambda: lease.client)
            for good in (0, 1, 2, 4):
                errors = client.validate(EXECUTION, _document(taskChildren=good))
                assert not errors, f"{good} 是合法的：{errors}"

            for bad in (-1, 5, "2", True):
                errors = client.validate(EXECUTION, _document(taskChildren=bad))
                assert any(
                    str(error.get("path")) == "taskChildren" for error in errors
                ), f"{bad!r} 必须被拒绝，并且点名这个字段：{errors}"

            # 存一个真的 0（"不要子任务"是一个选择，不是"没设置"），走产品自己的保存路径。
            draft = client.load(EXECUTION)
            draft.document = dict(draft.document or {}) | {"taskChildren": 0}
            committed = client.save(draft)
            assert committed.committed is True, committed
            document, revision = link.execution()
            assert document["taskChildren"] == 0, document
            assert revision >= 1
        finally:
            lease.close()
            supervisor.close()


@requires_harness
def test_a_refused_task_children_leaves_the_open_document_alone(tmp_path):
    """拒绝是"这一份没写"，不是"写进去再改回来"。"""
    from pet.assistant.ai_settings_client import AiSettingsClient
    from pet.assistant.harness_config import HarnessConfigLink

    with isolated(tmp_path):
        supervisor, lease = _serve(tmp_path)
        try:
            client = AiSettingsClient(lease.client)
            link = HarnessConfigLink(lambda: lease.client)
            before, _revision = link.execution()
            for bad in (5, -1, "2", True):
                errors = client.validate(EXECUTION, _document(taskChildren=bad))
                assert errors, bad
            after, revision = link.execution()
            assert after == before, "校验失败不许动文档"
            assert "taskChildren" not in after, after
            assert revision >= 0
        finally:
            lease.close()
            supervisor.close()


# ---------------------------------------------------------------------------
# 4. 重启后它还在（这条配置属于文档，不属于某一次进程启动）
# ---------------------------------------------------------------------------

@requires_harness
def test_task_children_survives_a_restart(tmp_path):
    from pet.assistant.ai_settings_client import AiSettingsClient
    from pet.assistant.harness_config import HarnessConfigLink

    with isolated(tmp_path):
        for round_index in (1, 2):
            supervisor, lease = _serve(tmp_path, round_index=round_index)
            try:
                link = HarnessConfigLink(lambda: lease.client)
                if round_index == 1:
                    client = AiSettingsClient(lease.client)
                    draft = client.load(EXECUTION)
                    draft.document = dict(draft.document or {}) | {"taskChildren": 1}
                    committed = client.save(draft)
                    assert committed.committed is True, committed
                else:
                    document, _revision = link.execution()
                    assert document.get("taskChildren") == 1, document
            finally:
                lease.close()
                supervisor.close()


# ---------------------------------------------------------------------------
# 5. 工具描述与真实能力一致
# ---------------------------------------------------------------------------

def test_the_spawn_description_does_not_promise_a_settings_screen():
    """`task.spawn` 的描述只陈述这个版本**有**的东西。

    这句话由 `pet-tools` 的源码给出（Rust 侧有自己的用例读同一段文字）；这里钉的是产品这边
    能看到的那一份副本（`harness_client/_generated_manifest.json` 里带的是描述吗？不带——所以
    这一条只查产品侧没有硬编码同一句假话）。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for relative in (
        "pet/assistant/harness_lane.py",
        "pet/assistant/task_tree.py",
    ):
        text = (root / relative).read_text(encoding="utf-8")
        assert "advanced setting" not in text, relative
