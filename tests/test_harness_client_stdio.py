# -*- coding: utf-8 -*-
"""R2 客户端 × 真实 `pet-harness serve --stdio` 子进程（无 mock）。

每个用例都起真的 Rust 进程、真的走 NDJSON 握手/提交/取消/审批，断言的是
journal 里的事件与独立验证的结论，不是"函数被调用过"。

隔离：数据根在 tmp 下，`APPDATA`/`TEMP` 等重定向到 tmp，`PYTHONDONTWRITEBYTECODE=1`，
子进程不拿任何 API key（整条链路没有真实 provider）。
"""
from __future__ import annotations

import json

import pytest

from pet.harness_client import (
    ApprovalRequest,
    HarnessBackpressure,
    HarnessClient,
    HarnessRpcError,
    SessionIdentity,
    Submission,
)

from pet.harness_client.projection import DisplayUpdate
from tests.test_harness_client_support import (
    categories,
    child_env,
    harness_binary,
    isolated,
    make_identity,
    payloads,
    verification_exit_zero,
    verification_file,
    wait_until,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)


def _open(root, tmp_path, **kwargs) -> HarnessClient:
    # `test.sleep` is the probe that holds a turn open so a cancel/steer can land in the
    # middle of it. Since B14/F15 it is **not** in the production tool set: a caller that
    # wants it says so with `--test-tools` (the same flag the Rust-side tests pass). Without
    # it the model's call is refused as an unknown tool, no `tool_call` ever reaches the
    # journal, and every test in this file that waits for one times out.
    kwargs.setdefault("extra_args", ["--test-tools"])
    # A11：「既没有 --provider 也没有 --script」的启动是**被拒绝**的（以前那个 stub 会冒充
    # 可用后端回答"没有 script 配置"）。所以连只验握手的用例也得给一个 backend；这里用最小的
    # 空回合脚本。以前不发这个参数之所以"绿"，是因为本机没有可用二进制、整份文件被 skip。
    if kwargs.get("script") is None:
        kwargs["script"] = str(write_script(tmp_path, []))
    return HarnessClient.open_stdio(str(root), env=child_env(tmp_path), **kwargs)


def test_hello_negotiates_ipc_one_over_stdio(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        client = _open(root, tmp_path)
        try:
            hello = client.hello
            assert hello.protocol_version == "ipc/1"
            assert hello.instance_id.startswith("instance:")
            assert hello.instance_epoch >= 1
            assert hello.profile_id == "profile:local"
            assert hello.limits["maxFrameBytes"] == 16 * 1024 * 1024
            assert client.transport.kind == "stdio"
        finally:
            client.close()


def test_a_turn_is_completed_only_with_an_independent_verification(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:completed")
        client = _open(root, tmp_path, approval="allow",
                       script=str(write_script(tmp_path, [{"text": "done", "finishReason": "stop"}])))
        try:
            client.attach(identity)
            payload = {"text": "hi", "verification": verification_exit_zero(root)}
            receipt = client.submit(Submission(identity, "submission:complete1", payload))
            assert receipt.accepted_sequence >= 1
            terminal = client.wait_for_terminal(identity, timeout=45)
            assert terminal.terminal_state == "completed"
            assert str(terminal.payload.get("verificationId", "")).startswith("verification:")
            projection = client.projection(identity)
            assert projection.display_matches_durable is True
            assert projection.display_text() == projection.model_text
            assert projection.pending_gap is None
            assert categories(projection)[-1] == "turn_terminal"
        finally:
            client.close()


def test_second_round_replaces_the_draft_without_stale_frames(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "input.txt").write_text("source text", encoding="utf-8")
        script = write_script(
            tmp_path,
            [
                {
                    "text": "look up the input",
                    "chunkChars": 8,
                    "chunkDelayMs": 100,
                    "toolCalls": [{"name": "fs.read", "arguments": {"path": "input.txt"}}],
                    "finishReason": "tool_use",
                },
                {
                    "text": "found the input!",
                    "chunkChars": 8,
                    "chunkDelayMs": 100,
                    "finishReason": "stop",
                },
            ],
        )
        identity = make_identity("session:two-round-display")
        client = _open(
            root, tmp_path, script=str(script), approval="allow", workspace=str(workspace)
        )
        frames = []
        unsubscribe = client.subscribe(
            lambda event: frames.append(event)
            if isinstance(event, DisplayUpdate) and event.stream == "assistant_text"
            else None
        )
        try:
            client.attach(identity)
            client.submit(
                Submission(identity, "submission:two-round-display", {"text": "read the input"})
            )
            client.wait_for_terminal(identity, timeout=30)
            projection = client.projection(identity)
            assert len(payloads(projection, "model_message")) == 2
            assert categories(projection).count("tool_result") == 1
            assert projection.model_text == "found the input!"
            assert projection.stale_display_frames == 0
            assert projection.display_matches_durable is True
            assert "display_text_mismatch" not in projection.issue_codes()
            revisions = [frame.revision for frame in frames]
            assert revisions == sorted(set(revisions)), revisions
            assert any(frame.text.startswith("look up") for frame in frames)
            assert any(
                frame.mode == "snapshot" and frame.text.startswith("found th")
                for frame in frames
            )
        finally:
            unsubscribe()
            client.close()


def test_submitting_the_same_submission_twice_is_idempotent(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:idempotent")
        client = _open(root, tmp_path, approval="allow")
        try:
            client.attach(identity)
            submission = Submission(
                identity,
                "submission:idem1",
                {"text": "hi", "verification": verification_exit_zero(root)},
            )
            first = client.submit(submission)
            assert first.duplicate_of is None
            client.wait_for_terminal(identity, timeout=45)
            second = client.submit(submission)
            assert second.duplicate is True
            assert second.duplicate_of == first.receipt["receiptId"]
            assert second.receipt["receiptId"] == first.receipt["receiptId"]
            assert second.accepted_sequence == first.accepted_sequence
            projection = client.projection(identity)
            assert categories(projection).count("user_intent") == 1, "重复提交不许产生第二个回合"
        finally:
            client.close()


def test_the_same_dedup_key_with_a_different_payload_is_a_conflict(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:conflict")
        client = _open(root, tmp_path, approval="allow")
        try:
            client.attach(identity)
            first = client.submit(
                Submission(identity, "submission:conflict1", {"text": "first"})
            )
            with pytest.raises(HarnessRpcError) as raised:
                client.submit(Submission(identity, "submission:conflict1", {"text": "second"}))
            error = raised.value
            assert error.code == -32602
            assert isinstance(error.data, dict)
            assert error.data.get("error") == "submission_conflict"
            assert error.data.get("originalReceiptId") == first.receipt["receiptId"]
            assert error.data.get("storedDigest") != error.data.get("offeredDigest")
            client.wait_for_terminal(identity, timeout=45)
        finally:
            client.close()


def test_cancel_interrupts_a_running_tool_and_the_model_is_not_called_again(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        script = write_script(
            tmp_path,
            [
                {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 3000}}], "finishReason": "tool_use"},
                {"text": "MUST-NOT-APPEAR", "finishReason": "stop"},
            ],
        )
        identity = make_identity("session:cancel")
        client = _open(root, tmp_path, script=str(script), approval="allow")
        try:
            client.attach(identity)
            client.submit(Submission(identity, "submission:cancel1", {"text": "sleep please"}))
            projection = client.projection(identity)
            wait_until(lambda: "tool_call" in categories(projection), timeout=30)
            ack = client.cancel(identity)
            assert ack.cancel_requested is True
            assert ack.quiescent is False, "回执不许声称执行已经静止"
            terminal = client.wait_for_terminal(identity, timeout=30)
            assert terminal.terminal_state == "cancelled"
            envelopes = json.dumps([event.envelope for event in projection.events])
            assert "MUST-NOT-APPEAR" not in envelopes, "取消之后不许再调用模型"
            outcomes = [entry.get("outcome") for entry in payloads(projection, "tool_result")]
            assert outcomes, "被取消的工具必须留下 tool_result"
        finally:
            client.close()


def test_an_allow_decision_releases_the_tool_and_a_deny_never_runs_it(tmp_path):
    with isolated(tmp_path):
        allow_root = tmp_path / "root-allow"
        target = allow_root / "workspace" / "note.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        content = "verified content"
        script = write_script(
            tmp_path,
            [
                {
                    "toolCalls": [
                        {
                            "name": "fs.write",
                            "arguments": {
                                "path": str(target).replace("\\", "/"),
                                "content": content,
                            },
                        }
                    ],
                    "finishReason": "tool_use",
                },
                {"text": "wrote the file", "finishReason": "stop"},
            ],
        )
        identity = make_identity("session:approval-allow")
        client = _open(allow_root, tmp_path, script=str(script), approval="ask")
        seen: list[ApprovalRequest] = []

        def approve(request: ApprovalRequest) -> str:
            seen.append(request)
            return "allow"

        try:
            client.attach(identity)
            payload = {
                "text": "write the note",
                "verification": verification_file(target, content, cwd=target.parent),
            }
            client.submit(Submission(identity, "submission:approve1", payload))
            terminal = client.wait_for_terminal(identity, timeout=60, on_approval=approve)
            assert seen, "审批必须真的走到客户端，而不是被服务端默认放行"
            assert seen[0].options == ("allow", "deny")
            assert seen[0].target_digest.startswith("sha256:")
            assert target.read_text(encoding="utf-8") == content
            assert terminal.terminal_state == "completed"
            projection = client.projection(identity)
            assert [entry.get("decision") for entry in payloads(projection, "permission_decision")] == ["allow"]
            assert [entry.get("outcome") for entry in payloads(projection, "tool_result")] == ["succeeded"]
        finally:
            client.close()

        deny_root = tmp_path / "root-deny"
        denied = deny_root / "workspace" / "denied.txt"
        denied.parent.mkdir(parents=True, exist_ok=True)
        script_deny = write_script(
            tmp_path,
            [
                {
                    "toolCalls": [
                        {
                            "name": "fs.write",
                            "arguments": {"path": str(denied).replace("\\", "/"), "content": "nope"},
                        }
                    ],
                    "finishReason": "tool_use",
                },
                {"text": "should not be written", "finishReason": "stop"},
            ],
            name="script-deny.json",
        )
        identity_deny = make_identity("session:approval-deny")
        client_deny = _open(deny_root, tmp_path, script=str(script_deny), approval="ask")
        deny_seen: list[ApprovalRequest] = []

        def refuse(request: ApprovalRequest) -> str:
            deny_seen.append(request)
            return "deny"

        try:
            client_deny.attach(identity_deny)
            client_deny.submit(
                Submission(
                    identity_deny,
                    "submission:deny1",
                    {"text": "write anyway", "verification": verification_exit_zero(tmp_path)},
                )
            )
            client_deny.wait_for_terminal(identity_deny, timeout=60, on_approval=refuse)
            assert deny_seen, "拒绝路径同样必须把审批送到客户端"
            assert not denied.exists(), "deny 之后工具不许执行"
            projection = client_deny.projection(identity_deny)
            assert [entry.get("outcome") for entry in payloads(projection, "tool_result")] == ["not_started"]
            # `ask` 就是"审批对已经抛给客户端"，最终放行/拒绝由审批 owner 记账。
            assert [entry.get("decision") for entry in payloads(projection, "permission_decision")] == ["ask"]
        finally:
            client_deny.close()


def test_steering_is_recorded_as_its_own_user_intent_on_the_same_turn(tmp_path):
    with isolated(tmp_path):
        script = write_script(
            tmp_path,
            [
                {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 900}}], "finishReason": "tool_use"},
                {"text": "second round", "finishReason": "stop"},
            ],
        )
        identity = make_identity("session:steer")
        client = _open(tmp_path / "root", tmp_path, script=str(script), approval="allow")
        try:
            client.attach(identity)
            client.submit(Submission(identity, "submission:steer-base", {"text": "start"}))
            projection = client.projection(identity)
            wait_until(lambda: "tool_call" in categories(projection), timeout=30)
            steered = client.steer(Submission(identity, "submission:steer-1", {"text": "also do this"}))
            assert steered.duplicate_of is None
            client.wait_for_terminal(identity, timeout=45)
            intents = payloads(projection, "user_intent")
            steering = [entry for entry in intents if entry.get("intentKind") == "steering"]
            assert len(steering) == 1, "转向必须落成自己的 user_intent 事件"
            assert json.dumps(steering[0]).find("payload") != -1
            turn_ids = {event.identity.turn_id for event in projection.events}
            assert len(turn_ids) == 1, "转向不许另起一个回合"
        finally:
            client.close()


def test_attach_replays_the_window_after_the_cursor_contiguously(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:replay")
        client = _open(root, tmp_path, approval="allow")
        try:
            first = client.attach(identity)
            assert first.high_watermark == 0
            client.submit(
                Submission(
                    identity,
                    "submission:replay1",
                    {"text": "hi", "verification": verification_exit_zero(root)},
                )
            )
            client.wait_for_terminal(identity, timeout=45)
            projection = client.projection(identity)
            high_watermark = projection.applied_sequence
            assert high_watermark >= 4
            second = client.attach(identity, cursor_sequence=2)
            sequences = [event.sequence for event in second.replay_events]
            assert sequences == list(range(3, high_watermark + 1)), "重放块必须连续无洞"
            assert second.replay_from == 3
            assert second.resume_from == second.high_watermark + 1
            assert second.truncated is None
            assert projection.pending_gap is None
        finally:
            client.close()


def test_an_unknown_method_is_rejected_without_touching_state(tmp_path):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            with pytest.raises(HarnessRpcError) as raised:
                client._request("session.teleport", {})
            assert raised.value.code == -32601
            assert raised.value.name == "method_not_found"
        finally:
            client.close()


def test_a_session_identity_from_another_profile_is_refused_before_any_write(tmp_path):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path, profile_id="profile:local")
        try:
            foreign = SessionIdentity(
                profile_id="profile:other",
                backend_id="backend:local-harness",
                session_id="session:elsewhere",
                branch_id="branch:main",
            )
            with pytest.raises(HarnessRpcError) as raised:
                client.attach(foreign)
            assert raised.value.code == -32051, "连错端点必须在写之前被拒"
        finally:
            client.close()


def test_detach_releases_the_subscription_and_never_reports_success_twice(tmp_path):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        identity = make_identity("session:detach")
        try:
            attached = client.attach(identity)
            result = client.detach(attached.subscription_id, reason="idle")
            assert result.get("detached") is True
            assert result.get("subscriptionId") == attached.subscription_id
            with pytest.raises(HarnessRpcError) as raised:
                client.detach(attached.subscription_id, reason="idle")
            assert raised.value.code == -32042, "第二次 detach 必须报 not_attached，不是成功"
        finally:
            client.close()


def test_a_bounded_queue_overflows_visibly_but_the_projection_keeps_up(tmp_path):
    """durable 不许丢：队列满时客户端必须可见地失败，而不是静默吞事件。"""
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:backpressure")
        client = _open(root, tmp_path, approval="allow", queue_size=1,
                       script=str(write_script(
                           tmp_path,
                           [{"text": f"ok{i}", "finishReason": "stop"} for i in range(4)],
                           name="script-backpressure.json")))
        try:
            client.attach(identity)
            client.submit(
                Submission(
                    identity,
                    "submission:bp1",
                    {
                        "text": "hi",
                        "verification": verification_exit_zero(root),
                    },
                )
            )
            projection = client.projection(identity)
            wait_until(lambda: projection.terminal, timeout=45)
            with pytest.raises(HarnessBackpressure):
                client.next_event(timeout=5.0)
            with pytest.raises(HarnessBackpressure):
                client.call('ping', {})
            assert projection.terminal_state == "completed"
            assert client.dropped_events >= 0
        finally:
            client.close()


def test_ping_and_diagnostics_are_real_round_trips(tmp_path):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            pong = client.ping("probe-1")
            assert pong.get("nonce") == "probe-1"
            assert pong.get("instanceEpoch") == client.instance_epoch
            diagnostics = client.diagnostics()
            assert diagnostics.get("kind") == "diagnostics"
            counters = diagnostics.get("counters") or {}
            assert counters.get("connections", 0) >= 1
            assert "queuedFrames" in counters
        finally:
            client.close()


def test_a_cursor_from_the_future_triggers_a_full_resync_instead_of_a_gap(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:resync")
        client = _open(root, tmp_path, approval="allow")
        try:
            client.attach(identity)
            client.submit(
                Submission(
                    identity,
                    "submission:resync1",
                    {"text": "hi", "verification": verification_exit_zero(root)},
                )
            )
            client.wait_for_terminal(identity, timeout=45)
            projection = client.projection(identity)
            high_watermark = projection.applied_sequence
            resynced = client.attach(identity, cursor_sequence=high_watermark + 5)
            assert resynced.resynced is True, "游标跑到未来必须走全量重同步，不许等"
            assert resynced.high_watermark == high_watermark
            assert projection.applied_sequence == high_watermark
            assert projection.pending_gap is None, "重同步之后不许留洞"
            assert projection.terminal is True
        finally:
            client.close()
