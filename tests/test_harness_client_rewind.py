"""Exercise rewind against the real stdio process without a live model."""
from __future__ import annotations

import pytest

from pet.harness_client import HarnessRpcError
from tests.test_assistant_harness_wiring import _assistant, _tool_then_text
from tests.test_harness_client_support import harness_binary, isolated, wait_until, write_script

pytestmark = pytest.mark.skipif(
    harness_binary() is None, reason="pet-harness binary is unavailable",
)


@pytest.mark.parametrize("case", ["restore", "conflict", "approve", "cancel"])
def test_stdio_rewind_restores_only_the_tool_committed_version(tmp_path, case):
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        target.write_bytes(b"original A")
        script = write_script(tmp_path, _tool_then_text(target, "tool B"))
        asks = case in ("approve", "cancel")
        assistant = _assistant(tmp_path, workspace=workspace, script=script,
                               approval="ask" if asks else "allow")
        try:
            turn = assistant.submit_turn("write the note", session_id="rewind-wire",
                                         turn_id="rewind-source", nonce="rewind-source")
            turn.submit()
            if asks:
                wait_until(lambda: bool(turn.pending_approvals()), timeout=15)
                turn.approve(turn.pending_approvals()[0].request_id, "allow")
            view = turn.wait(timeout=30)
            assert view.tools[0].outcome == "succeeded"
            assert target.read_bytes() == b"tool B"
            if case == "conflict":
                target.write_bytes(b"external C")
            client = turn.client
            read = client.read_rewind(turn.identity, turn.harness_turn_id)
            assert len(read["entries"]) == 1
            assert read["entries"][0]["before"]["totalBytes"] == len(b"original A")

            def restore():
                return client.restore_rewind(turn.identity, turn.harness_turn_id,
                                             revision=read["revision"], mutation_id="mutation:rewind-wire")

            with pytest.raises(HarnessRpcError, match="revision changed"):
                client.restore_rewind(turn.identity, turn.harness_turn_id,
                                      revision="sha256:" + "0" * 64,
                                      mutation_id="mutation:rewind-wire")
            assert target.read_bytes() == (b"external C" if case == "conflict" else b"tool B")
            accepted = restore()
            assert accepted["duplicate"] is False
            restore_id = accepted["turnId"]

            def terminal():
                return next((event for event in client.projection(turn.identity).events
                             if event.category == "turn_terminal" and event.identity.turn_id == restore_id),
                            None)

            if asks:
                projection = client.projection(turn.identity)
                wait_until(lambda: bool(projection.pending_approvals()), timeout=15)
                approval = projection.pending_approvals()[0]
                assert approval.identity.turn_id == restore_id
                assert target.read_bytes() == b"tool B"
                if case == "cancel":
                    assert client.cancel(turn.identity, turn_id=restore_id).cancel_requested
                else:
                    client.respond_approval(approval, "allow", identity=turn.identity)
            wait_until(terminal, timeout=15)
            expected_state = {"conflict": "failed", "cancel": "cancelled"}.get(case, "delivered_unverified")
            assert terminal().payload["terminalState"] == expected_state
            expected = {"conflict": b"external C", "cancel": b"tool B"}.get(case, b"original A")
            assert target.read_bytes() == expected
            assert restore() == {**accepted, "duplicate": True}
        finally:
            assistant.close()


def test_stdio_rewind_refuses_a_different_session(tmp_path):
    """旧会话或别的会话不能读、也不能撤当前会话的文件版本。"""
    from dataclasses import replace

    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "note.txt"
        target.write_bytes(b"original A")
        script = write_script(tmp_path, _tool_then_text(target, "tool B"))
        assistant = _assistant(tmp_path, workspace=workspace, script=script, approval="allow")
        try:
            turn = assistant.submit_turn("write the note", session_id="rewind-owner",
                                         turn_id="rewind-owner", nonce="rewind-owner")
            turn.submit()
            view = turn.wait(timeout=30)
            assert view.tools[0].outcome == "succeeded"
            other = replace(turn.identity, session_id="session:someone-else")
            other_read = turn.client.read_rewind(other, turn.harness_turn_id)
            assert other_read["entries"] == [], "别的会话读不到这份记录，而不是拿到内容"
            read = turn.client.read_rewind(turn.identity, turn.harness_turn_id)
            with pytest.raises(HarnessRpcError):
                turn.client.restore_rewind(
                    other, turn.harness_turn_id, revision=read["revision"],
                    mutation_id="mutation:wrong-session")
            assert target.read_bytes() == b"tool B"
        finally:
            assistant.close()
