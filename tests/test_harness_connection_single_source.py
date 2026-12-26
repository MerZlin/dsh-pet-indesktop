from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from pet.assistant.ai_settings_client import AiSettingsClient, PAGE_MODELS
from pet.assistant.harness_session import HarnessAssistant, PROVIDER_KEY_ENV
from pet.harness_client import HarnessSupervisor
from tests.test_harness_client_support import child_env, harness_binary, isolated


KEY = "test-only-panel-key-not-a-real-credential"


class LaunchConfig:
    def __init__(self, root):
        self.root = root

    def get(self, key, default=None):
        return {
            "assistant_harness_root": str(self.root),
            "assistant_harness_engine": "stdio",
        }.get(key, default)

    def chat_settings(self):
        return SimpleNamespace(active_config=SimpleNamespace(
            base_url="https://old.example.invalid/v1", model="old-model",
            protocol="openai_chat", api_key=KEY,
            context_window=32768, max_output_tokens=4096, max_tokens=1024,
        ))


def _document(model="panel-new-model", connection="conn:default"):
    return {
        "connections": [{
            "connectionId": connection, "protocol": "openai_chat",
            "baseUrl": "https://panel.example.invalid/v1",
            "credentialRef": "provider/default",
            "models": [{"id": model, "facts": {
                "contextWindow": {"value": 32768, "source": "user"},
            }}],
        }],
        "assistantModelRef": {"connectionId": connection, "modelId": model},
        "sessionModelRefs": {},
    }


def _args_value(args, flag):
    assert flag in args, args
    return args[args.index(flag) + 1]


@pytest.fixture(params=[None, "conn:default"])
def real_service(tmp_path, request):
    if harness_binary() is None:
        pytest.skip("pet-harness is not built on this machine")
    with isolated(tmp_path):
        root = tmp_path / "store"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        supervisor = HarnessSupervisor(tmp_path / "supervisor", connect_timeout=30)
        lease = supervisor.acquire(
            "profile:connection-regression", root=root, workspace=workspace,
            transport="stdio", env={**child_env(tmp_path), PROVIDER_KEY_ENV: KEY},
            extra_args=("--provider", "openai_chat", "--model", "panel-new-model",
                        "--base-url", "https://panel.example.invalid/v1",
                        "--api-key-env", PROVIDER_KEY_ENV,
                        "--context-window", "32768", "--max-output-tokens", "4096")
                       + (("--connection-id", request.param) if request.param else ()),
        )
        try:
            yield root, workspace, lease.client, lease
        finally:
            lease.close()
            supervisor.close()


def _save(client, document):
    settings = AiSettingsClient(client)
    draft = settings.load(PAGE_MODELS)
    draft.document = document
    result = settings.save(draft)
    assert result.committed, result
    return settings


def test_real_patch_preserves_adapter_identity_and_agrees_without_connection_flag(real_service):
    _root, _workspace, client, _lease = real_service
    settings = AiSettingsClient(client)
    before = settings.describe(None)
    _save(client, _document())
    after = settings.describe(None)
    print("before=" + json.dumps({key: before.get(key) for key in (
        "providerId", "modelId", "modelAgreesWithConfiguration")}, sort_keys=True))
    print("after=" + json.dumps({key: after.get(key) for key in (
        "providerId", "modelId", "modelAgreesWithConfiguration")}, sort_keys=True))
    assert after["modelAgreesWithConfiguration"] is True, (
        "modelAgreesWithConfiguration=false: adapter identity is not a directory identity"
    )
    assert after["providerId"] == "openai-compatible:panel-new-model"
    assert after["connectionId"] in (None, "conn:default")
    changed = _document(connection="conn:other")
    _save(client, changed)
    compared = settings.describe(None)
    assert compared["modelAgreesWithConfiguration"] is (after["connectionId"] is None)


@pytest.mark.parametrize("model,connection", [
    ("panel-new-model", "conn:default"),
    ("another-model", "conn:alternate"),
    ("model.with-boundary-名", "conn:third"),
])
def test_panel_save_is_the_next_launch_single_source(real_service, model, connection, monkeypatch):
    from pet.chat import models

    class FixtureSecretStore:
        def get(self, ref):
            return KEY if ref == "provider/default" else ""

    monkeypatch.setattr(models, "SecretStore", FixtureSecretStore)
    root, workspace, client, lease = real_service
    assistant = HarnessAssistant(LaunchConfig(root), workspace=workspace)
    document = _document(model, connection)
    _save(client, document)
    assert assistant.apply_capability_policy() is True
    assert _args_value(assistant.args, "--model") == model
    assert _args_value(assistant.args, "--connection-id") == connection
    assert _args_value(assistant.args, "--base-url") == document["connections"][0]["baseUrl"]
    assert KEY not in json.dumps(assistant.args)
    assert KEY not in json.dumps(client.call("config.get", {"namespace": PAGE_MODELS}))
    assert assistant.env[PROVIDER_KEY_ENV] == KEY
    assert KEY not in os.fspath(root)
    lease.close()
    try:
        live = assistant.client().call("runtime.describe", {})
        assert live["modelId"] == model
        assert live["connectionId"] == connection
        assert live["providerId"] == f"openai-compatible:{model}"
        assert live["modelAgreesWithConfiguration"] is True
        print("next-launch=" + json.dumps({key: live[key] for key in (
            "connectionId", "providerId", "modelId", "modelAgreesWithConfiguration")},
            ensure_ascii=False))
    finally:
        assistant.close()


def test_missing_or_broken_connection_directory_is_not_invented(tmp_path):
    import sqlite3

    from pet.assistant.harness_session import HarnessUnavailable, _connection_launch_facts

    assert _connection_launch_facts(tmp_path) == {}
    database = tmp_path / "harness.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
        assert _connection_launch_facts(tmp_path) == {}
        connection.execute("INSERT INTO config_documents VALUES (?, ?)",
                           (PAGE_MODELS, "not-json"))
    with pytest.raises(HarnessUnavailable, match="模型连接目录"):
        _connection_launch_facts(tmp_path)
