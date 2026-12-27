# -*- coding: utf-8 -*-
"""`/btw` 旁路问答（Python 侧）：命令声明、Qt-free 服务、客户端与历史端口。

这些用例全部不需要起 Harness 子进程：客户端/助手连接层用最小替身直接钉住线缆形状、
入参校验、结构化结果与失败不伪造回答；命令面用真实 `CommandRegistry` 钉住解析、
空参数本地提示（零模型调用）、原始命令历史、普通/未知命令不被吞。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.assistant import command_center as center_mod  # noqa: E402
from pet.assistant import commands as commands_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.harness_client import HarnessProtocolError, SideQuestionResult  # noqa: E402
from pet.harness_client.client import HarnessClient  # noqa: E402
from pet.harness_client.identity import is_namespaced_id  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _wire_result(**changes):
    value = {
        "kind": "sideQuestion",
        "sideQuestionId": "side:abc-1",
        "status": "completed",
        "question": "为什么？",
        "answer": "因为如此。",
        "usage": {"inputTokens": 120, "outputTokens": 24},
        "cache": {
            "usedSnapshot": True,
            "sourceTurnId": "turn:main-1",
            "cacheReadTokens": 42,
            "cacheWriteTokens": 7,
        },
    }
    value.update(changes)
    return value


class FakeClient:
    """记录调用并返回可配置结果的 Harness 连接替身。"""

    def __init__(self, result=None, error=None, cancel_result=None, cancel_error=None):
        self.calls = []
        self.cancel_calls = []
        self.side_question_ids = []
        self.result = result if result is not None else _wire_result()
        self.error = error
        self.cancel_result = cancel_result
        self.cancel_error = cancel_error
        self.failure = None

    def side_question(
        self, session_id, question, *, branch_id=None, side_question_id=None, timeout=None
    ):
        self.calls.append((session_id, question, branch_id, timeout))
        self.side_question_ids.append(side_question_id)
        if self.error is not None:
            raise self.error
        if isinstance(self.result, SideQuestionResult):
            return self.result
        mapping = dict(self.result)
        mapping.pop("kind", None)
        return SideQuestionResult.from_wire(mapping)

    def side_question_cancel(
        self, session_id, side_question_id, *, branch_id=None, timeout=None
    ):
        self.cancel_calls.append((session_id, side_question_id, branch_id, timeout))
        if self.cancel_error is not None:
            raise self.cancel_error
        if self.cancel_result is not None:
            return self.cancel_result
        return {
            "kind": "sideQuestionCancel",
            "sessionId": session_id,
            "sideQuestionId": side_question_id,
            "branchId": branch_id or None,
            "status": "cancel_requested",
            "cancelRequested": True,
            "alreadyRequested": False,
        }


# --------------------------------------------------------------------------- 声明/解析


def test_btw_is_declared_required_argument_and_safe():
    spec = commands_mod.DEFAULT_REGISTRY.get("btw")
    assert spec is not None
    assert spec.title == "旁路问答"
    assert spec.argument_mode == commands_mod.ARG_REQUIRED
    assert spec.argument_hint
    assert spec.danger == commands_mod.DANGER_SAFE
    assert tuple(s.name for s in commands_mod.BUILTIN_SPECS)[-2:] == ("btw", "help")


def test_btw_parse_and_plain_unknown_commands_are_not_swallowed():
    registry = commands_mod.CommandRegistry()
    parsed = registry.parse("/btw 为什么旁路不会打断主任务？")
    assert parsed.kind == commands_mod.KIND_COMMAND
    assert parsed.name == "btw"
    assert parsed.argument == "为什么旁路不会打断主任务？"
    assert parsed.text == "/btw 为什么旁路不会打断主任务？"

    empty = registry.parse("/btw")
    assert empty.kind == commands_mod.KIND_COMMAND and empty.name == "btw"
    assert empty.argument == ""

    plain = registry.parse("普通一句话 /btw 不是命令")
    assert plain.kind == commands_mod.KIND_PLAIN and not plain.is_command

    unknown = registry.parse("/btwq 某某")
    assert unknown.kind == commands_mod.KIND_UNKNOWN and not unknown.is_known
    outcome = registry.invoke(unknown)
    assert outcome.status == commands_mod.STATUS_UNKNOWN
    assert "/btwq" in outcome.message


def test_panel_style_wiring_leaves_no_declared_command_unbound():
    """模拟面板 `_bind_command_handlers` 只绑既有 14 条：`/btw` 也必须已接上。"""
    registry = commands_mod.CommandRegistry()
    for spec in commands_mod.BUILTIN_SPECS:
        if spec.name == "btw":
            continue
        registry.bind(spec.name, lambda call: "ok")
    assert registry.unbound() == ()
    assert callable(registry.handler("btw"))


def test_explicit_btw_binding_overrides_the_builtin_default():
    registry = commands_mod.CommandRegistry()
    registry.bind("btw", lambda call: f"custom:{call.argument}")
    outcome = registry.invoke(registry.parse("/btw 问题"))
    assert outcome.status == commands_mod.STATUS_EXECUTED
    assert outcome.value == "custom:问题"


# --------------------------------------------------------------------------- 命令中心服务


def test_empty_btw_returns_local_usage_with_zero_model_calls():
    client = FakeClient(error=AssertionError("empty /btw must not touch the model"))
    history = center_mod.InputHistory()
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
        history=history,
    )
    registry = commands_mod.CommandRegistry()
    service.bind(registry)

    outcome = registry.invoke(registry.parse("/btw"))
    assert outcome.status == commands_mod.STATUS_NEEDS_ARGUMENT
    assert outcome.value == "Usage: /btw <question>"
    assert outcome.message == "Usage: /btw <question>"
    assert outcome.text == "/btw"
    assert client.calls == [], "空参数绝不允许调用模型"
    assert history.entries() == ("/btw",)

    spaced = registry.invoke(registry.parse("/btw    "))
    assert spaced.status == commands_mod.STATUS_NEEDS_ARGUMENT
    assert spaced.value == center_mod.USAGE_TEXT
    assert spaced.text == "/btw    "
    assert client.calls == []


def test_command_center_does_not_record_missing_required_argument_as_executed():
    """空参 `/btw` 由 handler 给本地 Usage，但 CommandCenter 不把它当成执行成功记历史。"""
    history = center_mod.InputHistory()
    client = FakeClient(error=AssertionError("empty /btw must not touch the model"))
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
    )
    registry = commands_mod.CommandRegistry()
    center = center_mod.CommandCenter(registry, history=history, side_question=service)

    outcome = center.invoke(center.parse("/btw"))
    assert outcome.status == commands_mod.STATUS_NEEDS_ARGUMENT
    assert outcome.value == center_mod.USAGE_TEXT
    assert client.calls == []
    assert history.entries() == ()


def test_btw_goes_through_client_and_history_keeps_the_original_command():
    client = FakeClient()
    history = center_mod.InputHistory()
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
        history=history,
    )
    registry = commands_mod.CommandRegistry()
    service.bind(registry)

    raw = "/btw   为什么   A/B 测试不会打断主任务？"
    outcome = registry.invoke(registry.parse(raw))
    assert outcome.status == commands_mod.STATUS_EXECUTED
    result = outcome.value
    assert isinstance(result, SideQuestionResult)
    assert result.status == "completed"
    assert result.answer == "因为如此。"
    assert result.side_question_id == "side:abc-1"
    assert result.usage == {"inputTokens": 120, "outputTokens": 24}
    assert result.cache["usedSnapshot"] is True
    assert result.cache["sourceTurnId"] == "turn:main-1"
    assert client.calls == [("session:test", "为什么   A/B 测试不会打断主任务？", None, None)]
    assert history.entries() == (raw,), "输入历史必须保留原始命令文本"
    # 线上 camelCase 键与界面侧 SideQuestionResult.from_value 的字段集逐字相同。
    assert set(result) == {
        "sideQuestionId", "status", "question", "answer", "error", "usage", "cache",
    }


def test_command_center_records_raw_text_only_for_executed_commands():
    history = center_mod.InputHistory()
    client = FakeClient()
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
    )
    registry = commands_mod.CommandRegistry()
    center = center_mod.CommandCenter(registry, history=history, side_question=service)

    plain = center.invoke(center.parse("随便说一句"))
    assert plain.status == commands_mod.STATUS_SKIPPED
    unknown = center.invoke(center.parse("/nosuch"))
    assert unknown.status == commands_mod.STATUS_UNKNOWN
    assert history.entries() == ()

    raw = "/btw 原始   文本"
    executed = center.invoke(center.parse(raw))
    assert executed.status == commands_mod.STATUS_EXECUTED
    assert history.entries() == (raw,)
    assert client.calls and client.calls[0][1] == "原始   文本"


def test_provider_error_becomes_a_structured_failure_and_never_a_fake_answer():
    client = FakeClient(error=RuntimeError("模型服务不可用"))
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
    )
    result = service.ask("会失败吗？")
    assert isinstance(result, SideQuestionResult)
    assert result.status == "failed"
    assert result.answer == ""
    assert "模型服务不可用" in result.error
    assert result.question == "会失败吗？"
    assert result.cache.get("usedSnapshot") is False


def test_unconnected_or_missing_session_returns_failure_without_calling_anything():
    unconnected = center_mod.SideQuestionService(client_provider=lambda: None)
    result = unconnected.ask("你好？")
    assert result.status == "failed" and result.answer == ""

    client = FakeClient()
    no_session = center_mod.SideQuestionService(
        client_provider=lambda: client, session_id_provider=lambda: "",
    )
    result = no_session.ask("你好？")
    assert result.status == "failed" and client.calls == []


def test_history_failure_does_not_break_the_command_response():
    class BrokenHistory:
        def record(self, _text):
            raise RuntimeError("disk full")

    client = FakeClient()
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
        history=BrokenHistory(),
    )
    result = service.ask("问题")
    assert result.status == "completed"
    assert client.calls


def test_service_accepts_an_assistant_transport():
    class FakeAssistant:
        def __init__(self):
            self.calls = []

        def ask_side_question(self, question, *, session_id="", branch_id="", timeout=None):
            self.calls.append((session_id, question, branch_id, timeout))
            return SideQuestionResult.from_wire(_wire_result(kind=None))

    assistant = FakeAssistant()
    service = center_mod.SideQuestionService(
        client_provider=lambda: assistant,
        session_id_provider=lambda: "session:test",
    )
    result = service.ask("走助手连接层")
    assert result.status == "completed"
    assert assistant.calls == [("session:test", "走助手连接层", "", None)]


def test_result_mapping_is_accepted_by_the_side_question_ui_value_object():
    pytest.importorskip("PySide6")
    from pet.assistant.side_question_ui import SideQuestionResult as UiResult

    result = SideQuestionResult.from_wire(_wire_result())
    ui_value = UiResult.from_value(result)
    assert ui_value.sideQuestionId == "side:abc-1"
    assert ui_value.answer == "因为如此。"
    assert ui_value.cache["sourceTurnId"] == "turn:main-1"
    assert ui_value.usage["inputTokens"] == 120


# --------------------------------------------------------------------------- 客户端/连接层


def _client_with(request):
    client = HarnessClient.__new__(HarnessClient)
    calls = []

    def fake_request(method, params, timeout=None, **_kwargs):
        calls.append((method, dict(params), timeout))
        return request(params)

    client._request = fake_request
    return client, calls


def test_client_sends_contract_request_and_parses_result():
    client, calls = _client_with(lambda params: _wire_result())
    result = client.side_question("session:abc", "  为什么？  ", timeout=12.5)
    assert isinstance(result, SideQuestionResult)
    assert calls == [
        ("session.sideConversation", {"sessionId": "session:abc", "question": "为什么？"}, 12.5)
    ]
    assert result.status == "completed"
    assert result.question == "为什么？"
    assert result.answer == "因为如此。"
    assert result.cache == {
        "usedSnapshot": True,
        "sourceTurnId": "turn:main-1",
        "cacheReadTokens": 42,
        "cacheWriteTokens": 7,
    }


def test_client_sends_explicit_branch_id_and_rejects_bad_branch_id():
    client, calls = _client_with(lambda params: _wire_result())
    result = client.side_question(
        "session:abc", "问题", branch_id="branch:beta", timeout=3.0
    )
    assert result.status == "completed"
    assert calls == [(
        "session.sideConversation",
        {"sessionId": "session:abc", "question": "问题", "branchId": "branch:beta"},
        3.0,
    )]

    calls.clear()
    with pytest.raises(ValueError):
        client.side_question("session:abc", "问题", branch_id="not-namespaced")
    assert calls == []


def test_client_rejects_empty_question_and_bad_session_locally():
    client, calls = _client_with(lambda params: _wire_result())
    with pytest.raises(ValueError):
        client.side_question("session:abc", "   ")
    with pytest.raises(ValueError):
        client.side_question("not-namespaced", "问题")
    assert calls == []


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda value: value.update(kind="other"), "kind"),
        (lambda value: value.pop("sideQuestionId"), "missing"),
        (lambda value: value.update(status="weird"), "status"),
        (lambda value: value.update(usage=["not", "an", "object"]), "usage"),
        (lambda value: value.update(cache={"usedSnapshot": "yes"}), "usedSnapshot"),
    ],
)
def test_client_refuses_malformed_wire_results(mutate, message):
    def response(_params):
        value = _wire_result()
        mutate(value)
        return value

    client, _calls = _client_with(response)
    with pytest.raises(HarnessProtocolError, match=message):
        client.side_question("session:abc", "问题")


def test_side_question_result_mapping_is_the_camel_case_wire_shape():
    result = SideQuestionResult.from_wire(_wire_result())
    assert dict(result) == {
        "sideQuestionId": "side:abc-1",
        "status": "completed",
        "question": "为什么？",
        "answer": "因为如此。",
        "error": "",
        "usage": {"inputTokens": 120, "outputTokens": 24},
        "cache": {
            "usedSnapshot": True,
            "sourceTurnId": "turn:main-1",
            "cacheReadTokens": 42,
            "cacheWriteTokens": 7,
        },
    }


class BranchAwareClient:
    """HarnessClient 替身：实现 `_history_identity` 需要的 authority 查询。"""

    def __init__(self):
        self.calls = []
        self.cancel_calls = []
        self.asked_ids = []
        self.history_calls = []
        self.instance_id = "instance:test"
        self.instance_epoch = 1
        self.failure = None

    def call(self, method, params=None, *, timeout=None):
        self.history_calls.append((method, dict(params or {}), timeout))
        if method == "history.memorySources":
            return {
                "kind": "historyMemorySources",
                "authority": {"available": True, "currentBranchId": "branch:current"},
            }
        raise AssertionError(f"unexpected call: {method}")

    def side_question(
        self, session_id, question, *, branch_id=None, side_question_id=None, timeout=None
    ):
        self.calls.append((session_id, question, branch_id, timeout))
        self.asked_ids.append(side_question_id)
        return SideQuestionResult.from_wire(_wire_result(kind=None))

    def side_question_cancel(
        self, session_id, side_question_id, *, branch_id=None, timeout=None
    ):
        from pet.harness_client import SideQuestionCancelResult

        self.cancel_calls.append((session_id, side_question_id, branch_id, timeout))
        return SideQuestionCancelResult.from_wire({
            "kind": "sideQuestionCancel",
            "sessionId": session_id,
            "sideQuestionId": side_question_id,
            "branchId": branch_id or None,
            "status": "cancel_requested",
            "cancelRequested": True,
            "alreadyRequested": False,
        })


def test_harness_assistant_side_question_passes_the_current_explicit_branch():
    client = BranchAwareClient()
    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    assistant.profile_id = "profile:local"
    assistant.backend_id = "backend:local-harness"
    assistant.client = lambda: client

    result = assistant.ask_side_question("问题", session_id="产品会话 1", timeout=7.0)
    assert result.status == "completed"
    sent_session, sent_question, sent_branch, sent_timeout = client.calls[0]
    assert is_namespaced_id(sent_session)
    assert sent_session == session_mod.session_token("产品会话 1")
    assert sent_question == "问题"
    assert sent_branch == "branch:current", "当前分支由既有 message_recall 权威解析后显式传递"
    assert sent_timeout == 7.0
    assert client.history_calls and client.history_calls[0][0] == "history.memorySources"

    # 显式 branchId 优先，不再向服务端解析默认头。
    client.calls.clear()
    client.history_calls.clear()
    assistant.ask_side_question(
        "问题二", session_id="产品会话 1", branch_id="branch:explicit", timeout=5.0
    )
    assert client.calls == [
        (session_mod.session_token("产品会话 1"), "问题二", "branch:explicit", 5.0)
    ]
    assert client.history_calls == []

    client.calls.clear()
    assistant.ask_side_question("问题", session_id="session:already")
    assert client.calls[0][0] == "session:already"
    assert client.calls[0][2] == "branch:current"

    with pytest.raises(ValueError):
        assistant.ask_side_question("   ", session_id="session:already")
    with pytest.raises(ValueError):
        assistant.ask_side_question("问题", session_id="")


def test_service_forwards_explicit_branch_id_to_client_assistant_and_raw_call():
    client = FakeClient()
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
        branch_id_provider=lambda: "branch:beta",
    )
    result = service.ask("带分支的问题")
    assert result.status == "completed"
    assert client.calls == [("session:test", "带分支的问题", "branch:beta", None)]

    class FakeAssistant:
        def __init__(self):
            self.calls = []

        def ask_side_question(self, question, *, session_id="", branch_id="", timeout=None):
            self.calls.append((session_id, question, branch_id, timeout))
            return SideQuestionResult.from_wire(_wire_result(kind=None))

    assistant = FakeAssistant()
    assistant_service = center_mod.service_for_assistant(
        assistant, "session:test", branch_id_provider=lambda: "branch:beta"
    )
    assistant_service.ask("走助手")
    assert assistant.calls == [("session:test", "走助手", "branch:beta", None)]

    class RawTransport:
        def __init__(self):
            self.calls = []

        def call(self, method, params=None, *, timeout=None):
            self.calls.append((method, dict(params or {}), timeout))
            return _wire_result()

    raw = RawTransport()
    raw_service = center_mod.SideQuestionService(
        client_provider=lambda: raw,
        session_id_provider=lambda: "session:test",
        branch_id_provider=lambda: "branch:gamma",
    )
    assert raw_service.ask("走 raw call").status == "completed"
    assert raw.calls == [(
        "session.sideConversation",
        {"sessionId": "session:test", "question": "走 raw call", "branchId": "branch:gamma"},
        None,
    )]


def test_service_keeps_legacy_clients_without_branch_keyword_compatible():
    class LegacyClient:
        def __init__(self):
            self.calls = []

        def side_question(self, session_id, question, *, timeout=None):
            self.calls.append((session_id, question, timeout))
            return SideQuestionResult.from_wire(_wire_result(kind=None))

    legacy = LegacyClient()
    service = center_mod.SideQuestionService(
        client_provider=lambda: legacy,
        session_id_provider=lambda: "session:test",
    )
    assert service.ask("旧客户端").status == "completed"
    assert legacy.calls == [("session:test", "旧客户端", None)]


def test_side_question_service_modules_import_no_qt_and_no_panel():
    check = (
        "import sys\n"
        "import pet.assistant.commands\n"
        "import pet.assistant.command_center\n"
        "import pet.harness_client\n"
        "import pet.harness_client.side_question\n"
        "print('qt=' + (','.join(sorted(m for m in sys.modules if m.split('.')[0] == 'PySide6')) or '-'))\n"
        "print('panel=' + str('pet.assistant.panel' in sys.modules))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", check], cwd=str(ROOT), capture_output=True, text=True, timeout=180,
    )
    assert done.returncode == 0, done.stderr
    assert "qt=-" in done.stdout, done.stdout
    assert "panel=False" in done.stdout, done.stdout


# --------------------------------------------------------------------------- 真实取消


def test_client_side_question_cancel_params_and_result():
    from pet.harness_client import SideQuestionCancelResult

    def response(params):
        return {
            "kind": "sideQuestionCancel",
            "sessionId": params["sessionId"],
            "sideQuestionId": params["sideQuestionId"],
            "branchId": params.get("branchId"),
            "status": "cancel_requested",
            "cancelRequested": True,
            "alreadyRequested": False,
        }

    client, calls = _client_with(response)
    result = client.side_question_cancel(
        "session:abc", "side:one", branch_id="branch:beta", timeout=4.0
    )
    assert isinstance(result, SideQuestionCancelResult)
    assert calls == [(
        "session.sideQuestionCancel",
        {"sessionId": "session:abc", "sideQuestionId": "side:one", "branchId": "branch:beta"},
        4.0,
    )]
    assert result.status == "cancel_requested"
    assert result.cancel_requested is True
    assert result.already_requested is False
    assert result.session_id == "session:abc"
    assert result.side_question_id == "side:one"
    assert result.branch_id == "branch:beta"

    calls.clear()
    client.side_question_cancel("session:abc", "side:one")
    assert calls == [(
        "session.sideQuestionCancel",
        {"sessionId": "session:abc", "sideQuestionId": "side:one"},
        None,
    )]


def test_client_side_question_cancel_rejects_bad_ids_and_malformed_result():
    client, calls = _client_with(lambda params: {})
    with pytest.raises(ValueError):
        client.side_question_cancel("bad", "side:one")
    with pytest.raises(ValueError):
        client.side_question_cancel("session:abc", "bad")
    with pytest.raises(ValueError):
        client.side_question_cancel("session:abc", "side:one", branch_id="bad")
    assert calls == []

    for bad in (
        {"kind": "other"},
        {"status": "weird"},
        {"cancelRequested": "yes"},
        {"status": "already_finished", "finalStatus": "weird"},
    ):
        def response(_params, bad=bad):
            value = {
                "kind": "sideQuestionCancel",
                "sessionId": "session:abc",
                "sideQuestionId": "side:one",
                "status": "cancel_requested",
                "cancelRequested": True,
                "alreadyRequested": False,
            }
            value.update(bad)
            return value

        client, _calls = _client_with(response)
        with pytest.raises(HarnessProtocolError):
            client.side_question_cancel("session:abc", "side:one")


def test_client_side_question_sends_optional_caller_id():
    client, calls = _client_with(lambda params: _wire_result())
    client.side_question(
        "session:abc", "问题", branch_id="branch:beta", side_question_id="side:pre-1"
    )
    assert calls == [(
        "session.sideConversation",
        {
            "sessionId": "session:abc",
            "question": "问题",
            "branchId": "branch:beta",
            "sideQuestionId": "side:pre-1",
        },
        None,
    )]


def test_service_cancel_forwards_to_client_and_local_cancel_skips_the_model():
    client = FakeClient()
    history = center_mod.InputHistory()
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
        branch_id_provider=lambda: "branch:beta",
        history=history,
    )
    result = service.ask("带 id 的问题", side_question_id="side:svc-1")
    assert result.status == "completed"
    assert client.side_question_ids == ["side:svc-1"]

    cancel = service.cancel("side:svc-1", timeout=3.0)
    assert cancel.status == "cancel_requested"
    assert client.cancel_calls == [("session:test", "side:svc-1", "branch:beta", 3.0)]

    # Cancelling before the worker reaches the transport never calls the model/client.
    service.mark_cancelled("side:pre-cancelled")
    client.calls.clear()
    result = service.ask("不应该发出", side_question_id="side:pre-cancelled")
    assert result.status == "cancelled"
    assert result.answer == ""
    assert result.side_question_id == "side:pre-cancelled"
    assert client.calls == []


def test_service_cancel_failure_raises_for_the_controller_to_display():
    client = FakeClient(cancel_error=RuntimeError("取消通道失败"))
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
    )
    with pytest.raises(RuntimeError, match="取消通道失败"):
        service.cancel("side:one")


def test_service_cancel_requires_a_supported_transport():
    class LegacyClient:
        def side_question(self, session_id, question, *, timeout=None):
            return SideQuestionResult.from_wire(_wire_result(kind=None))

    service = center_mod.SideQuestionService(
        client_provider=lambda: LegacyClient(),
        session_id_provider=lambda: "session:test",
    )
    with pytest.raises(RuntimeError, match="不支持取消"):
        service.cancel("side:one")


def test_harness_assistant_cancel_uses_current_connection_and_explicit_branch():
    client = BranchAwareClient()
    assistant = session_mod.HarnessAssistant.__new__(session_mod.HarnessAssistant)
    assistant.profile_id = "profile:local"
    assistant.backend_id = "backend:local-harness"
    assistant.client = lambda: client

    assistant.ask_side_question(
        "带 id 的问题", session_id="产品会话 1", side_question_id="side:ui-1"
    )
    assert client.asked_ids == ["side:ui-1"]
    assert client.calls[0][2] == "branch:current"

    cancel = assistant.cancel_side_question(
        "side:ui-1", session_id="产品会话 1", branch_id="branch:current", timeout=6.0
    )
    assert cancel.status == "cancel_requested"
    assert client.cancel_calls == [(
        session_mod.session_token("产品会话 1"),
        "side:ui-1",
        "branch:current",
        6.0,
    )]

    client.cancel_calls.clear()
    assistant.cancel_side_question("side:ui-1", session_id="产品会话 1")
    assert client.cancel_calls == [(
        session_mod.session_token("产品会话 1"), "side:ui-1", None, None
    )]

    with pytest.raises(ValueError):
        assistant.cancel_side_question("", session_id="产品会话 1")
    with pytest.raises(ValueError):
        assistant.cancel_side_question("side:ui-1", session_id="")


def _not_found_cancel(session_id, side_question_id, branch_id=None):
    return {
        "kind": "sideQuestionCancel",
        "sessionId": session_id,
        "sideQuestionId": side_question_id,
        "branchId": branch_id or None,
        "status": "not_found",
        "cancelRequested": False,
        "alreadyRequested": False,
    }


def test_service_pre_cancel_not_found_after_local_mark_waits_for_real_terminal():
    client = FakeClient(
        result={
            "kind": "sideQuestion",
            "sideQuestionId": "side:svc-pre",
            "status": "cancelled",
            "question": "预取消",
            "error": "cancelled",
            "cache": {"usedSnapshot": False},
        },
        cancel_result=_not_found_cancel("session:test", "side:svc-pre"),
    )
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
        branch_id_provider=lambda: "branch:main",
    )
    service.mark_cancelled("side:svc-pre")
    cancel = service.cancel("side:svc-pre", timeout=3.0)
    assert cancel.status == "cancel_requested", (
        "a not_found after a local pre-cancel mark means the ask thread has not "
        "reached the engine yet; the controller must wait for the real terminal result"
    )
    assert cancel.cancel_requested is True
    assert cancel.already_requested is False
    assert cancel.session_id == "session:test"
    assert cancel.side_question_id == "side:svc-pre"
    assert client.cancel_calls == [
        ("session:test", "side:svc-pre", "branch:main", 3.0)
    ]
    result = service.ask("预取消", side_question_id="side:svc-pre")
    assert result.status == "cancelled"
    assert result.error == "cancelled"


def test_service_cancel_not_found_without_local_mark_stays_not_found():
    client = FakeClient(cancel_result=_not_found_cancel("session:test", "side:unknown"))
    service = center_mod.SideQuestionService(
        client_provider=lambda: client,
        session_id_provider=lambda: "session:test",
    )
    cancel = service.cancel("side:unknown")
    assert cancel.status == "not_found"
    assert cancel.cancel_requested is False
    assert cancel.already_requested is False
