from datetime import datetime
from types import SimpleNamespace

import pytest

from pet.assistant import harness_context, harness_session, session
from pet.chat import agent_progress, agent_tools, memory_binding, memory_migration
from pet.chat.memory import ChatMemory
from tests.test_harness_client_support import harness_binary, isolated, write_script


@pytest.fixture(autouse=True)
def isolated_binding(monkeypatch):
    monkeypatch.setattr(memory_binding, "_provider", None)
    monkeypatch.setattr(memory_binding, "_harness_roots", set())


@pytest.fixture
def harness_memory(tmp_path):
    if harness_binary() is None:
        pytest.skip("pet-harness is not built on this machine")
    config = SimpleNamespace(dir=str(tmp_path), get={}.get)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assistants = []
    with isolated(tmp_path) as env:
        def connect():
            assistant = harness_session.HarnessAssistant(
                config, engine=harness_session.ENGINE_STDIO, workspace=workspace,
                script=write_script(tmp_path, []), approval="deny", env=env,
            )
            assistants.append(assistant)
            return assistant, assistant.client()

        try:
            yield config, connect
        finally:
            for assistant in reversed(assistants):
                assistant.close()


def _registry(config):
    runtime = agent_tools.AgentRuntime(
        memory_path=session.memory_path_for(config), character_id=session.character_id(),
    )
    return agent_tools.agent_registry(runtime)


def _remember(config, text):
    return _registry(config).run("memory_remember", {"text": text})


def test_never_bound_remember_still_writes_legacy(tmp_path):
    config = SimpleNamespace(dir=str(tmp_path))
    assert _remember(config, "蓝鲸项目使用声纳").ok
    assert [entry["text"] for entry in session.memory(config).load()] == ["蓝鲸项目使用声纳"]


def test_disconnected_chat_memory_does_not_modify_legacy_file(harness_memory):
    config, connect = harness_memory
    legacy = session.memory(config)
    legacy.add("蓝鲸项目使用声纳")
    before = legacy.path.read_bytes()
    assistant, _ = connect()
    assistant.close()

    assert session.memory(config).add("蓝鲸项目使用水听器") is None
    assert legacy.add("蓝鲸项目使用声纳") is None
    assert legacy.path.read_bytes() == before


@pytest.mark.parametrize("close_owner", [False, True])
def test_disconnected_remember_reports_failure(harness_memory, close_owner):
    config, connect = harness_memory
    assistant, client = connect()
    if close_owner:
        assistant.close()
    else:
        client.close()

    text = "蓝鲸项目使用水听器"
    events = list(_registry(config).run_stream("memory_remember", {"text": text}))
    outcome = events[-1]
    assert not outcome.ok, outcome.text
    assert outcome.code == "memory_service_unavailable"
    assert "记忆服务暂不可用" in outcome.text
    assert "已记住" not in outcome.text and text not in outcome.text
    assert not session.memory_path_for(config).exists()
    progress = events[-2]
    assert progress.phase == agent_progress.PHASE_FAIL
    lines = agent_progress.ProgressNarrator().narrate(progress)
    assert any("记忆服务暂不可用" in line and text not in line for line in lines)


def test_reconnect_imports_old_memory_and_harness_recall_uses_it(harness_memory):
    config, connect = harness_memory
    text = "蓝鲸项目使用紫色试验台"
    assistant, original = connect()
    original.close()
    legacy = session.memory_path_for(config)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        '{"version":1,"entries":[{"id":"legacy-1","text":"蓝鲸项目使用紫色试验台"}]}',
        encoding="utf-8",
    )
    before = legacy.read_bytes()

    client = assistant.client()
    assert client is not original
    related = harness_context._related_memory(config, "蓝鲸项目", datetime.now().astimezone())
    assert text in related
    receipt = memory_migration.read_receipt(config.dir)
    assert receipt["sources"][0]["imported"] == 1
    assert assistant.client() is client
    assert memory_migration.read_receipt(config.dir) == receipt
    assistant.close()
    connect()
    replay = memory_migration.read_receipt(config.dir)
    assert replay["sources"][0]["outcome"] == "replayed"
    assert replay["sources"][0]["batchId"] == receipt["sources"][0]["batchId"]
    rows = session.memory(config).load()
    assert [entry["text"] for entry in rows] == [text]
    new_text = "蓝鲸项目使用水听器"
    assert _remember(config, new_text).ok
    assert {entry["text"] for entry in session.memory(config).load()} == {text, new_text}
    assert legacy.read_bytes() == before


def test_existing_migration_receipt_prevents_offline_fallback(tmp_path):
    config = SimpleNamespace(dir=str(tmp_path))
    legacy = session.memory_path_for(config)
    memory_migration.receipt_path(tmp_path).write_text(
        '{"legacyReadStopped":true}', encoding="utf-8",
    )
    assert ChatMemory(legacy).add("蓝鲸项目使用声纳") is None
    assert not legacy.exists()
