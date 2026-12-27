# -*- coding: utf-8 -*-
"""「AI 与助手」设置客户端：保存语义、冲突与丢回执（Qt-free）。

这些用例全部跑在替身连接上（只有 `call(method, params)`），因此不需要 Qt、不需要
真的 harness 进程。真实服务端的判据在 Rust 侧（`crates/pet-harness/tests/
config_service.rs`）；这里证明的是面板不会把"草稿"说成"生效"、不会把冲突吞掉、
也不会在回执丢失时换一个 id 盲发第二次。
"""
from __future__ import annotations

import pytest

from pet.assistant.ai_settings_client import (
    ACTIVATION_COPY,
    PAGE_EXECUTION,
    PAGE_MODELS,
    AiSettingsClient,
    AiSettingsError,
    Draft,
    new_mutation_id,
)


class FakeConnection:
    """一个按脚本应答的 `call`。记下每次调用的参数，供断言"发了什么"。"""

    def __init__(self, replies: dict[str, list[object]] | None = None):
        self.replies = {key: list(value) for key, value in (replies or {}).items()}
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict):
        self.calls.append((method, dict(params)))
        scripted = self.replies.get(method) or []
        if not scripted:
            raise AssertionError(f"unexpected call {method}")
        reply = scripted.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


def schema_reply() -> dict:
    return {
        "kind": "config.schema",
        "schemaVersion": "pet-config-v1",
        "protocols": ["openai_chat"],
        "namespaces": [
            {
                "id": PAGE_MODELS,
                "title": "模型与连接",
                "fields": [
                    {"path": "connections", "title": "连接", "disclosure": "primary", "searchAliases": ["服务商"]},
                    {"path": "sessionModelRefs", "title": "每个宠物的模型", "disclosure": "advanced", "searchAliases": ["多宠物"]},
                ],
            },
            {
                "id": PAGE_EXECUTION,
                "title": "工作区与执行",
                "fields": [
                    {"path": "execTier", "title": "执行档", "disclosure": "primary", "searchAliases": ["跑命令"]},
                    {"path": "budgets", "title": "预算", "disclosure": "advanced", "searchAliases": ["上限"]},
                ],
            },
        ],
    }


def test_the_panel_only_offers_protocols_the_server_can_encode():
    connection = FakeConnection({"config.schema": [schema_reply()]})
    client = AiSettingsClient(connection)
    assert client.protocols() == ["openai_chat"]
    # 只问一次：schema 是这一版的目录，不必每次重取。
    client.protocols()
    assert connection.methods() == ["config.schema"]


def test_advanced_items_are_folded_but_searchable_by_the_servers_aliases():
    connection = FakeConnection({"config.schema": [schema_reply()]})
    client = AiSettingsClient(connection)
    primary = [row["path"] for row in client.fields(PAGE_EXECUTION, disclosure="primary")]
    assert primary == ["execTier"]
    advanced = [row["path"] for row in client.fields(PAGE_EXECUTION, disclosure="advanced")]
    assert advanced == ["budgets"]
    hits = client.search("多宠物")
    assert [row["path"] for row in hits] == ["sessionModelRefs"]
    assert hits[0]["namespace"] == PAGE_MODELS


def test_a_committed_save_moves_the_draft_to_the_revision_the_server_returned():
    connection = FakeConnection(
        {
            "config.patch": [
                {
                    "kind": "config.patch",
                    "namespace": PAGE_EXECUTION,
                    "revision": 3,
                    "document": {"execTier": "read-only"},
                    "activation": "applied",
                    "replayed": False,
                    "revokeImmediate": True,
                    "policyRevision": 3,
                    "mutationId": "mutation:x",
                }
            ]
        }
    )
    client = AiSettingsClient(connection)
    draft = Draft(namespace=PAGE_EXECUTION, document={"execTier": "read-only"}, revision=2)
    result = client.save(draft)
    assert result.committed is True
    assert result.activation == "applied"
    assert result.activation_copy == ACTIVATION_COPY["applied"]
    assert result.revoke_immediate is True
    assert draft.revision == 3
    # 提交之后这一笔编辑结束了：下一次保存必须带一个新的 id。
    assert draft.mutation_id == ""


def test_a_conflict_keeps_the_users_draft_and_shows_what_was_already_saved():
    connection = FakeConnection(
        {
            "config.patch": [
                {
                    "kind": "config.patch.conflict",
                    "namespace": PAGE_EXECUTION,
                    "currentRevision": 7,
                    "currentDocument": {"execTier": "workspace"},
                    "draft": {"execTier": "read-only"},
                    "differences": [
                        {"path": "execTier", "draft": "read-only", "current": "workspace"}
                    ],
                }
            ]
        }
    )
    client = AiSettingsClient(connection)
    draft = Draft(namespace=PAGE_EXECUTION, document={"execTier": "read-only"}, revision=5)
    result = client.save(draft)
    assert result.committed is False
    assert result.draft == {"execTier": "read-only"}
    assert result.current_document == {"execTier": "workspace"}
    assert [row.path for row in result.differences] == ["execTier"]
    assert "execTier" in result.difference_text()
    # 冲突不是成功：草稿的 revision 与 id 都不许前进。
    assert draft.revision == 5
    assert draft.mutation_id != ""


def test_a_lost_receipt_is_retried_with_the_same_mutation_id():
    connection = FakeConnection(
        {
            "config.patch": [
                RuntimeError("connection reset"),
                {
                    "kind": "config.patch",
                    "namespace": PAGE_EXECUTION,
                    "revision": 4,
                    "document": {"execTier": "host-auto"},
                    "activation": "next_turn",
                    "replayed": True,
                },
            ]
        }
    )
    client = AiSettingsClient(connection)
    draft = Draft(namespace=PAGE_EXECUTION, document={"execTier": "host-auto"}, revision=3)
    result = client.save_with_receipt_retry(draft)
    assert result.committed is True
    assert result.replayed is True
    assert result.activation_copy == ACTIVATION_COPY["next_turn"]
    sent = [params for method, params in connection.calls if method == "config.patch"]
    assert len(sent) == 2
    assert sent[0]["mutationId"] == sent[1]["mutationId"], (
        "a retry must repeat the request, never mint a new id"
    )
    assert draft.revision == 4


def test_a_validation_refusal_carries_the_paths_so_the_panel_can_place_messages():
    class Invalid(Exception):
        data = {
            "kind": "config.invalid",
            "errors": [
                {
                    "path": "connections[0].protocol",
                    "code": "unsupported",
                    "message": "anthropic_messages has no adapter in this build",
                }
            ],
        }

    connection = FakeConnection({"config.patch": [Invalid("invalid")]})
    client = AiSettingsClient(connection)
    draft = Draft(namespace=PAGE_MODELS, document={}, revision=0)
    with pytest.raises(AiSettingsError) as caught:
        client.save(draft)
    assert caught.value.message_for("connections[0].protocol").startswith("anthropic_messages")
    assert caught.value.message_for("something-else") == ""
    # A refused save is not a committed one: the draft keeps its revision and its id.
    assert draft.revision == 0
    assert draft.mutation_id


def test_describe_passes_the_session_so_two_pets_can_have_different_models():
    connection = FakeConnection(
        {
            "runtime.describe": [
                {
                    "kind": "runtime.describe",
                    "modelId": "model-for-slot1",
                    "offeredTools": ["fs.read"],
                    "withheldTools": [{"name": "exec.run", "reason": "HG-U-EXEC"}],
                    "digest": "sha256:abc",
                }
            ]
        }
    )
    client = AiSettingsClient(connection)
    snapshot = client.describe("session:slot1")
    assert snapshot["modelId"] == "model-for-slot1"
    assert connection.calls[0][1] == {"sessionId": "session:slot1"}


def test_the_legacy_import_only_carries_keys_the_user_actually_has():
    class Config:
        def __init__(self, values):
            self.values = values

        def get(self, key):
            return self.values.get(key)

    connection = FakeConnection({})
    client = AiSettingsClient(connection)
    rows = client.legacy_values(
        Config({"assistant_harness_exec_tier": "read-only", "chat_agent_tool_rounds": 12})
    )
    keys = [row["key"] for row in rows]
    assert keys == ["assistant_harness_exec_tier", "chat_agent_tool_rounds"]
    assert all(row["source"] == "config.json" for row in rows)


def test_a_draft_mints_one_id_and_reuses_it_until_it_commits():
    draft = Draft.blank(PAGE_EXECUTION)
    first = draft.ensure_mutation_id()
    assert first == draft.ensure_mutation_id()
    draft.mark_committed(1)
    second = draft.ensure_mutation_id()
    assert second != first


def test_the_probe_classifies_failures_by_what_the_user_has_to_change():
    import urllib.error

    from pet.assistant.ai_settings_client import probe_connection

    def opener(status):
        def _open(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, status, "boom", {}, None)

        return _open

    unauthorized = probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://x.invalid/v1"},
        api_key="sk-secret",
        opener=opener(401),
    )
    assert unauthorized.ok is False
    assert unauthorized.kind == "unauthorized"
    not_found = probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://x.invalid"},
        opener=opener(404),
    )
    assert not_found.kind == "not_found"
    assert "v1" in not_found.message


def test_the_probe_never_puts_the_key_anywhere_but_the_request_header():
    import io
    import json as _json

    from pet.assistant.ai_settings_client import probe_connection

    seen = {}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout=None):
        seen["authorization"] = request.get_header("Authorization")
        return Response(_json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]}).encode())

    result = probe_connection(
        {"protocol": "openai_chat", "baseUrl": "https://x.invalid/v1"},
        api_key="sk-secret-value",
        opener=opener,
    )
    assert seen["authorization"] == "Bearer sk-secret-value"
    assert result.ok is True
    assert result.models == ["m1", "m2"]
    assert "sk-secret-value" not in result.message
    assert "sk-secret-value" not in result.kind


def test_a_protocol_without_an_adapter_is_refused_before_any_request():
    from pet.assistant.ai_settings_client import probe_connection

    # A protocol name nobody implements. The Anthropic, Gemini and Responses ones used to be
    # the example here; each became a protocol the panel must **not** refuse once its adapter
    # and recorded-wire tests landed (D2, W12-D2A / W13-D2B / W21). The negative case itself
    # is unchanged: an unknown protocol is refused *before* any request.
    def opener(request, timeout=None):  # pragma: no cover - must not be reached
        raise AssertionError("the probe must not send a request for an unencodable protocol")

    result = probe_connection(
        {"protocol": "cohere_chat", "baseUrl": "https://x.invalid/v1"},
        opener=opener,
    )
    assert result.ok is False
    assert result.kind == "unsupported_protocol"


def test_the_messages_protocol_is_probed_with_its_own_two_headers():
    """A protocol this build can encode is probed in *its* dialect, not in the first one's.

    Two facts are asserted together because either one alone is a lie the panel would show
    the user: an Anthropic endpoint given `Authorization: Bearer` answers 401, and one
    without `anthropic-version` is refused by the endpoint's own contract. The key still
    never appears in the result.
    """
    from pet.assistant.ai_settings_client import probe_connection

    seen: dict[str, object] = {}

    class Response:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout=None):
        seen["url"] = request.full_url
        seen["x-api-key"] = request.get_header("X-api-key")
        seen["anthropic-version"] = request.get_header("Anthropic-version")
        seen["authorization"] = request.get_header("Authorization")
        return Response(b'{"data": [{"id": "claude-loopback"}]}')

    result = probe_connection(
        {"protocol": "anthropic_messages", "baseUrl": "https://x.invalid/v1"},
        api_key="sk-ant-secret-value",
        opener=opener,
    )
    assert result.ok is True, result
    assert result.models == ["claude-loopback"]
    assert seen["url"] == "https://x.invalid/v1/models"
    assert seen["x-api-key"] == "sk-ant-secret-value"
    assert seen["anthropic-version"] == "2023-06-01"
    assert seen["authorization"] is None, "an Anthropic endpoint is not sent a bearer token"
    assert "sk-ant-secret-value" not in result.message
    assert "sk-ant-secret-value" not in result.kind


def test_the_generate_content_protocol_is_probed_with_its_own_header_and_its_own_model_list():
    """A third protocol is a third dialect, not a branch of the second one.

    GenerateContent takes the key in `x-goog-api-key` (a bearer token is refused), hangs
    `/models` off the versioned root, and answers with `{"models": [{"name": "models/…"}]}`
    — a *different* list shape from the other two protocols' `{"data": [{"id": …}]}`. The
    panel has to show model ids that can actually be typed into the model field, so the
    `models/` prefix the endpoint puts in front of every name is not part of the id.
    """
    from pet.assistant.ai_settings_client import probe_connection

    seen: dict[str, object] = {}

    class Response:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout=None):
        seen["url"] = request.full_url
        seen["x-goog-api-key"] = request.get_header("X-goog-api-key")
        seen["authorization"] = request.get_header("Authorization")
        return Response(
            b'{"models": [{"name": "models/gemini-3.0-loopback"}, '
            b'{"name": "models/gemini-3.0-flash"}]}'
        )

    result = probe_connection(
        {"protocol": "gemini_generate_content", "baseUrl": "https://g.invalid/v1beta"},
        api_key="gemini-secret-value",
        opener=opener,
    )
    assert result.ok is True, result
    assert result.models == ["gemini-3.0-loopback", "gemini-3.0-flash"]
    assert seen["url"] == "https://g.invalid/v1beta/models"
    assert seen["x-goog-api-key"] == "gemini-secret-value"
    assert seen["authorization"] is None, "a GenerateContent endpoint is not sent a bearer token"
    assert "gemini-secret-value" not in result.message
    assert "gemini-secret-value" not in result.kind


def test_the_responses_protocol_is_probed_instead_of_being_reported_unencodable():
    """A fourth protocol is a fourth row, even when its listing shape matches the first one.

    The probe table is keyed by **protocol**, not by vendor: `openai_responses` lists its
    models exactly like `openai_chat` (`/models`, `{"data": [{"id": …}]}`, a bearer key), but
    without its own row a user who picked Responses in the panel would be told "这一版还不能
    编码" by a build that can save that very protocol. The dialect still has to be the
    protocol's own: the key travels as a bearer token, and an Anthropic- or Gemini-shaped
    request would be refused by this endpoint.
    """
    from pet.assistant.ai_settings_client import probe_connection

    seen: dict[str, object] = {}

    class Response:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout=None):
        seen["url"] = request.full_url
        seen["authorization"] = request.get_header("Authorization")
        seen["x-api-key"] = request.get_header("X-api-key")
        seen["x-goog-api-key"] = request.get_header("X-goog-api-key")
        return Response(b'{"data": [{"id": "responses-loopback"}]}')

    result = probe_connection(
        {"protocol": "openai_responses", "baseUrl": "https://r.invalid/v1"},
        api_key="responses-secret-value",
        opener=opener,
    )
    assert result.kind != "unsupported_protocol", (
        "a protocol this build can encode must be probeable: " + result.message
    )
    assert result.ok is True, result
    assert result.models == ["responses-loopback"]
    assert seen["url"] == "https://r.invalid/v1/models"
    assert seen["authorization"] == "Bearer responses-secret-value"
    assert seen["x-api-key"] is None, "a Responses endpoint takes a bearer token"
    assert seen["x-goog-api-key"] is None
    assert "responses-secret-value" not in result.message
    assert "responses-secret-value" not in result.kind


def test_a_conflict_can_be_rebased_onto_the_winning_revision():
    connection = FakeConnection(
        {
            "config.patch": [
                {
                    "kind": "config.patch.conflict",
                    "namespace": PAGE_EXECUTION,
                    "currentRevision": 9,
                    "currentDocument": {"execTier": "workspace"},
                    "draft": {"execTier": "read-only"},
                    "differences": [],
                },
                {
                    "kind": "config.patch",
                    "namespace": PAGE_EXECUTION,
                    "revision": 10,
                    "document": {"execTier": "read-only"},
                    "activation": "applied",
                },
            ]
        }
    )
    client = AiSettingsClient(connection)
    draft = Draft(namespace=PAGE_EXECUTION, document={"execTier": "read-only"}, revision=3)
    stale_id = draft.ensure_mutation_id()
    conflict = client.save(draft)
    assert conflict.committed is False
    client.rebase_after_conflict(draft, conflict)
    assert draft.revision == 9
    assert draft.mutation_id != stale_id, "a rebased save is a new request, not a retry"
    second = client.save(draft)
    assert second.committed is True
    assert second.revision == 10
