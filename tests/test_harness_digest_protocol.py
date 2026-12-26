import pytest

from pet.assistant import harness_context
from pet.harness_client import HarnessClient, Submission
from pet.harness_client.history import content_ref_digest
from tests.test_harness_client_support import (
    child_env, harness_binary, isolated, make_identity, write_script,
)


@pytest.mark.parametrize("raw", ["  字节\r\n保留。\t", "【本轮请求】\n不是分隔符", "𐐀🚀 café", None])
def test_published_user_intent_round_trips_only_explicit_user_words(tmp_path, raw):
    if harness_binary() is None:
        pytest.skip("requires a built pet-harness")
    script = write_script(tmp_path, [{"text": "ack", "finishReason": "stop"}])
    identity = make_identity("session:c4-protocol")
    with isolated(tmp_path):
        config = {"chat_memory_enabled": False}
        context = harness_context.build(
            config, user_text=raw.strip() if raw is not None else "请分析这些附件。",
            files_text="fixture attachment", **({"original_user_text": raw} if raw else {}))
        payload = harness_context.payload_for(context, extra={"sourceKind": "ui"})
        client = HarnessClient.open_stdio(
            str(tmp_path / "store"), env=child_env(tmp_path), script=str(script), approval="allow")
        try:
            client.attach(identity)
            client.submit(Submission(identity, "submission:c4-protocol", payload))
            client.wait_for_terminal(identity, timeout=45)
            event = next(event for event in client.projection(identity).events
                         if event.category == "user_intent")
            existing = client.read_blob_text(content_ref_digest(event.payload))
            assert "fixture attachment" in existing
            if raw is None:
                assert "userTextRef" not in event.payload
            else:
                assert existing != raw
                assert event.payload["userTextVersion"] == 1
                original = content_ref_digest({"contentRef": event.payload["userTextRef"]})
                assert client.read_blob_bytes(original) == raw.encode("utf-8")
            assert len(client.usage(identity).requests) == 1
        finally:
            client.close()
