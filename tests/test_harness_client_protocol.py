# -*- coding: utf-8 -*-
"""R2 客户端纯函数层：分帧、错误码、身份、投影算术（无子进程、无 Qt）。

这里的断言都是"契约的可执行形式"：分帧在解析前限长、空行不是错帧、身份五元组
完整、display 的洞不许拼接、durable 的洞必须缓冲等补齐。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import time

import pytest

from pet.harness_client import (
    CODE_NAMES,
    FULL_RESYNC_CODES,
    HarnessBinaryMissing,
    HarnessFrameTooLarge,
    HarnessProtocolError,
    Routing,
    RpcCode,
    SessionIdentity,
    SessionProjection,
    Submission,
    derive_submission_id,
    endpoint_id_for,
    locate_pet_harness,
    payload_digest,
    pipe_name_for,
)
from pet.harness_client.projection import (
    ApprovalRequest,
    DisplayGapNotice,
    DisplayUpdate,
    DurableEvent,
    EventIdentity,
    SequenceGapNotice,
    approval_from_notification,
    event_from_notification,
)
from pet.harness_client.protocol import NdjsonReader, encode_request
from tests.test_harness_client_support import make_identity


def _reader(chunks, **kwargs) -> NdjsonReader:
    iterator = iter(list(chunks))

    def read(_size: int) -> bytes:
        try:
            return next(iterator)
        except StopIteration:
            return b""

    return NdjsonReader(read, **kwargs)


# --------------------------------------------------------------- 分帧（ipc-v1 §4）
def test_frames_are_split_on_newlines_and_crlf_is_stripped():
    reader = _reader([b'{"a":1}\r\n{"b":', b'2}\n'])
    assert reader.read_frame() == {"a": 1}
    assert reader.read_frame() == {"b": 2}
    assert reader.read_frame() is None


def test_blank_lines_are_counted_not_treated_as_errors():
    reader = _reader([b"\n\n   \n", b'{"ok":true}\n'])
    assert reader.read_frame() == {"ok": True}
    assert reader.skipped_blank_lines == 3


def test_a_partial_frame_at_eof_is_incomplete_not_silently_empty():
    reader = _reader([b'{"half":'])
    with pytest.raises(HarnessProtocolError, match="framing_incomplete"):
        reader.read_frame()


def test_a_bom_is_a_framing_error():
    reader = _reader([b'\xef\xbb\xbf{"a":1}\n'])
    with pytest.raises(HarnessProtocolError, match="BOM"):
        reader.read_frame()


def test_invalid_utf8_is_a_framing_error():
    reader = _reader([b'{"a":"\xff"}\n'])
    with pytest.raises(HarnessProtocolError, match="UTF-8"):
        reader.read_frame()


def test_a_frame_over_the_byte_limit_fails_before_parsing():
    payload = b'{"x":"' + b"a" * 64 + b'"}\n'
    reader = _reader([payload], max_frame_bytes=16)
    with pytest.raises(HarnessFrameTooLarge):
        reader.read_frame()


def test_a_non_object_frame_is_rejected():
    reader = _reader([b"[1,2,3]\n"])
    with pytest.raises(HarnessProtocolError, match="JSON object"):
        reader.read_frame()


def test_encode_request_uses_the_contract_envelope():
    raw = encode_request(7, "session.submit", {"identity": {}})
    assert raw.endswith(b"\n")
    frame = json.loads(raw)
    assert frame["jsonrpc"] == "2.0"
    assert frame["id"] == 7
    assert frame["method"] == "session.submit"
    assert frame["params"] == {"identity": {}}


def test_encode_request_refuses_positional_params():
    with pytest.raises(HarnessProtocolError):
        encode_request(1, "ping", ["not", "an", "object"])  # type: ignore[arg-type]


# ------------------------------------------------------------------ 错误码（§12）
def test_error_codes_match_the_contract_numbers_and_names():
    expected = {
        "parse_error": -32700,
        "invalid_request": -32600,
        "method_not_found": -32601,
        "invalid_params": -32602,
        "internal_error": -32603,
        "version_mismatch": -32001,
        "protocol_violation": -32002,
        "hello_required": -32003,
        "hello_already_done": -32004,
        "feature_unsupported": -32005,
        "cursor_expired": -32010,
        "cursor_pruned": -32011,
        "epoch_changed": -32012,
        "cursor_from_future": -32013,
        "attach_overrun": -32014,
        "backpressure": -32020,
        "queue_full": -32021,
        "connection_quota_exceeded": -32022,
        "session_quota_exceeded": -32023,
        "memory_budget_exceeded": -32024,
        "subscription_quota_exceeded": -32025,
        "approval_quota_exceeded": -32026,
        "frame_too_large": -32030,
        "parse_depth_exceeded": -32031,
        "framing_error": -32032,
        "duplicate_inflight_id": -32040,
        "unauthorized": -32041,
        "not_attached": -32042,
        "approval_already_resolved": -32043,
        "approval_expired": -32044,
        "endpoint_denied": -32050,
        "instance_mismatch": -32051,
    }
    assert {code.name.lower(): int(code) for code in RpcCode} == expected
    assert {int(code): code.name.lower() for code in RpcCode} == CODE_NAMES


def test_full_resync_codes_are_exactly_the_cursor_failures():
    assert {int(code) for code in FULL_RESYNC_CODES} == {-32010, -32011, -32012, -32013}


# ----------------------------------------------------------------- 端点名派生
def test_pipe_name_is_derived_from_the_profile_and_store_root(monkeypatch):
    import hashlib

    from pet.harness_client import transport

    monkeypatch.setattr(transport.os.path, "exists", lambda path: False)
    monkeypatch.setattr(
        transport.os.path, "abspath", lambda path: str(path).rstrip("/\\"))
    profile = "profile:one"
    root = r"C:\Users\Example\Pet Store"
    legacy = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:16]
    # store_root=None 保留旧口径（诊断/兼容测试）；生产调用必须传 root。
    assert pipe_name_for(profile) == r"\\.\pipe\pet-harness-" + legacy
    assert endpoint_id_for(profile) == "endpoint:" + legacy
    assert "profile" not in pipe_name_for(profile)
    digest = hashlib.sha256(
        (profile + "\nc:/users/example/pet store").encode("utf-8")).hexdigest()[:16]
    assert pipe_name_for(profile, root) == r"\\.\pipe\pet-harness-" + digest
    assert pipe_name_for(profile, root) != pipe_name_for(profile)
    assert pipe_name_for("profile:one", root) != pipe_name_for("profile:two", root)


def test_pipe_name_fixed_vector_matches_the_cross_language_contract(monkeypatch):
    from pet.harness_client import transport

    profile = "profile:local"
    expected = r"\\.\pipe\pet-harness-7b9d6ca5f10a66c7"
    monkeypatch.setattr(transport.os.path, "exists", lambda path: False)
    monkeypatch.setattr(
        transport.os.path, "abspath", lambda path: str(path).rstrip("/\\"))
    for spelling in (
        r"C:\Users\Example\Pet Store",
        r"c:/users/example/pet store",
        r"\\?\C:\Users\Example\Pet Store",
    ):
        assert pipe_name_for(profile, spelling) == expected, spelling
    assert transport.canonical_store_root(r"\\?\C:\Users\Example\Pet Store") == (
        "c:/users/example/pet store")
    # 保留上一版的固定向量作对照。
    assert pipe_name_for(
        "profile:local", r"C:\Users\Me\Harness\Store") == (
        r"\\.\pipe\pet-harness-d463e39542e5124f")


def test_pipe_name_uses_abspath_for_a_nonexistent_relative_root(tmp_path, monkeypatch):
    import os

    from pet.harness_client.transport import canonical_store_root

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "missing" / "store"
    assert not root.exists()
    canonical = canonical_store_root("missing/store")
    expected = os.path.abspath(str(root)).replace("\\", "/").lower()
    assert canonical == expected, canonical
    assert pipe_name_for("profile:relative", "missing/store") == (
        pipe_name_for("profile:relative", root))


def test_pipe_name_spells_one_root_the_same_way_and_splits_different_roots(tmp_path):
    profile = "profile:shared"
    root = tmp_path / "store"
    root.mkdir()
    (root / "sub").mkdir()
    names = {
        pipe_name_for(profile, spelling)
        for spelling in (
            str(root),
            str(root).replace("\\", "/"),
            str(root) + "/",
            str(root / "sub" / ".."),
        )
    }
    assert len(names) == 1, names
    assert pipe_name_for(profile, root) != pipe_name_for(profile, tmp_path / "other")
    assert pipe_name_for(profile, root) != pipe_name_for("profile:two", root)


# --------------------------------------------------------------------- 身份
def test_identity_rejects_non_namespaced_ids():
    with pytest.raises(ValueError, match="profileId"):
        SessionIdentity("profile", "backend:x", "session:x", "branch:x")
    with pytest.raises(ValueError, match="sessionId"):
        SessionIdentity("profile:x", "backend:x", "session x", "branch:x")


def test_identity_wire_carries_the_instance_and_never_routing_metadata():
    identity = make_identity()
    wire = identity.to_wire(instance_id="instance:abc", instance_epoch=3)
    assert wire["instanceId"] == "instance:abc"
    assert wire["instanceEpoch"] == 3
    assert set(wire) == {
        "profileId",
        "instanceId",
        "instanceEpoch",
        "backendId",
        "sessionId",
        "branchId",
    }
    routing = Routing(pet_id=3, origin="panel")
    assert routing.as_metadata() == {"petId": 3, "origin": "panel"}
    assert "petId" not in wire and "origin" not in wire


def test_routing_rejects_out_of_range_pet_identity():
    with pytest.raises(ValueError, match="petId"):
        Routing(pet_id=129)


def test_submission_scope_is_the_full_five_field_identity():
    identity = make_identity()
    submission = Submission(identity, "submission:abc123", {"text": "hi"})
    assert submission.scope == {
        "profileId": "profile:local",
        "backendId": "backend:local-harness",
        "sessionId": "session:r2-client",
        "branchId": "branch:main",
        "submissionId": "submission:abc123",
    }
    params = submission.to_wire_params(instance_id="instance:abc", instance_epoch=2)
    assert params["submission"]["submissionId"] == "submission:abc123"
    assert params["identity"]["instanceEpoch"] == 2


def test_submission_requires_a_namespaced_id_and_a_payload():
    identity = make_identity()
    with pytest.raises(ValueError, match="submissionId"):
        Submission(identity, "abc", {"text": "hi"})
    with pytest.raises(ValueError, match="payload"):
        Submission(identity, "submission:abc", {})


def test_payload_digest_is_canonical_across_key_order():
    left = {"b": 2, "a": 1}
    right = {"a": 1, "b": 2}
    assert payload_digest(left) == payload_digest(right)
    assert payload_digest(left).startswith("sha256:")
    assert len(payload_digest(left)) == len("sha256:") + 64


def test_derived_submission_id_is_stable_for_the_same_nonce_and_payload():
    identity = make_identity()
    first = derive_submission_id(identity, {"text": "hi"}, "nonce-1")
    second = derive_submission_id(identity, {"text": "hi"}, "nonce-1")
    other = derive_submission_id(identity, {"text": "hi"}, "nonce-2")
    changed = derive_submission_id(identity, {"text": "bye"}, "nonce-1")
    assert first == second
    assert first != other and first != changed
    assert first.startswith("submission:")


# --------------------------------------------------------------------- 投影
def _event(sequence: int, category: str, payload: dict, *, turn: str = "turn:a-1") -> DurableEvent:
    identity = EventIdentity(
        profile_id="profile:local",
        backend_id="backend:local-harness",
        session_id="session:r2-client",
        branch_id="branch:main",
        instance_id="instance:abc",
        instance_epoch=1,
        turn_id=turn,
    )
    return DurableEvent(
        identity=identity,
        sequence=sequence,
        category=category,
        payload=payload,
        envelope={"category": category, "payload": payload, "sequence": sequence},
    )


def _projection() -> SessionProjection:
    return SessionProjection(make_identity())


def test_durable_events_apply_in_order_and_reach_a_terminal_state():
    projection = _projection()
    assert projection.apply_durable(_event(1, "user_intent", {"text": "hi"})) == []
    assert projection.apply_durable(_event(2, "model_message", {"blocks": [{"kind": "text", "text": "hello"}]})) == []
    terminal = _event(3, "turn_terminal", {"terminalState": "completed"})
    assert projection.apply_durable(terminal) == []
    assert projection.applied_sequence == 3
    assert projection.terminal_state == "completed"
    assert projection.model_text == "hello"
    assert projection.terminal is True


def test_out_of_order_durable_frames_are_buffered_not_rendered():
    projection = _projection()
    projection.apply_durable(_event(1, "user_intent", {}))
    notices = projection.apply_durable(_event(4, "model_message", {"blocks": []}))
    assert len(notices) == 1 and isinstance(notices[0], SequenceGapNotice)
    assert notices[0].expected == 2 and notices[0].got == 4
    assert projection.applied_sequence == 1, "3 还没到就不许把 4 当成顺序里的下一条"
    assert projection.pending_gap == (2, 3)
    projection.apply_durable(_event(2, "tool_call", {}))
    projection.apply_durable(_event(3, "tool_result", {}))
    assert projection.applied_sequence == 4
    assert projection.pending_gap is None
    assert [event.sequence for event in projection.events] == [1, 2, 3, 4]


def test_a_duplicate_durable_frame_is_counted_and_not_reapplied():
    projection = _projection()
    projection.apply_durable(_event(1, "user_intent", {}))
    assert projection.apply_durable(_event(1, "user_intent", {})) == []
    assert projection.applied_sequence == 1
    assert projection.duplicates == 1
    assert len(projection.events) == 1


def _display(revision: int, covers: int, text: str, *, mode: str = "delta", complete: bool = False) -> DisplayUpdate:
    return DisplayUpdate(
        identity=EventIdentity(
            profile_id="profile:local",
            backend_id="backend:local-harness",
            session_id="session:r2-client",
            branch_id="branch:main",
            instance_id="instance:abc",
            instance_epoch=1,
        ),
        stream="assistant_text",
        revision=revision,
        covers_from_revision=covers,
        mode=mode,
        text=text,
        complete=complete,
    )


def test_display_deltas_accumulate_when_the_covers_arithmetic_holds():
    projection = _projection()
    assert projection.apply_display(_display(1, 1, "a")) == []
    assert projection.apply_display(_display(2, 2, "b")) == []
    assert projection.display_text() == "ab"
    assert projection.display_gap is False


def test_display_overlap_is_legal_and_not_duplicated():
    projection = _projection()
    projection.apply_display(_display(1, 1, "abc"))
    projection.apply_display(_display(3, 2, "def"))
    assert projection.display_text() == "abcdef"


def test_a_display_hole_stops_projection_and_is_reported():
    projection = _projection()
    projection.apply_display(_display(1, 1, "a"))
    notices = projection.apply_display(_display(4, 3, "d"))
    assert len(notices) == 1 and isinstance(notices[0], DisplayGapNotice)
    assert notices[0].expected_from == 2 and notices[0].got == 3
    assert projection.display_gap is True
    assert projection.display_text() == "a", "洞两侧的文本不许直接拼接"


def test_a_snapshot_repairs_a_display_hole():
    projection = _projection()
    projection.apply_display(_display(1, 1, "a"))
    projection.apply_display(_display(4, 3, "d"))
    assert projection.apply_display(_display(9, 1, "a+b+c+d", mode="snapshot")) == []
    assert projection.display_gap is False
    assert projection.display_text() == "a+b+c+d"


def test_a_snapshot_must_cover_from_revision_one():
    projection = _projection()
    notices = projection.apply_display(_display(5, 4, "partial", mode="snapshot"))
    assert len(notices) == 1 and isinstance(notices[0], DisplayGapNotice)
    assert projection.display_gap is True


def test_stale_display_frames_are_ignored():
    projection = _projection()
    projection.apply_display(_display(3, 1, "abc"))
    projection.apply_display(_display(2, 1, "x"))
    assert projection.display_text() == "abc"
    assert projection.stale_display_frames == 1


def test_terminal_finalizes_display_and_compares_it_with_durable_text():
    projection = _projection()
    projection.apply_display(_display(1, 1, "the answer", complete=True))
    projection.apply_durable(_event(1, "model_message", {"blocks": [{"kind": "text", "text": "the answer"}]}))
    projection.apply_durable(_event(2, "turn_terminal", {"terminalState": "completed"}))
    assert projection.display_matches_durable is True
    assert projection.is_draft() is False


def test_terminal_records_a_display_mismatch_instead_of_hiding_it():
    projection = _projection()
    projection.apply_display(_display(1, 1, "a lie", complete=True))
    projection.apply_durable(_event(1, "model_message", {"blocks": [{"kind": "text", "text": "the truth"}]}))
    projection.apply_durable(_event(2, "turn_terminal", {"terminalState": "completed"}))
    assert projection.display_matches_durable is False


# --------------------------------------------------- 压缩摘要不是正文（purpose）
#: 一个压缩了自己历史的回合里，模型为被切掉的那段写的摘要。它与答案在同一条
#: `assistant_text` 上逐字节没有区别，所以判据只能是帧上的 `purpose`。
SUMMARY_TEXT = '{"unfinished":["the cut\'s own words"]}'


def _display_frame(revision, text, *, purpose=None, mode="delta", complete=False):
    """一条 display 线缆帧（`ipc.schema.json::displayEventFrameParams` 的形状）。"""
    frame = {
        "class": "display",
        "identity": {
            "profileId": "profile:local",
            "backendId": "backend:local-harness",
            "sessionId": "session:r2-client",
            "branchId": "branch:main",
            "instanceId": "instance:abc",
            "instanceEpoch": 1,
        },
        "stream": "assistant_text",
        "mode": mode,
        "revision": revision,
        "coversFromRevision": 1 if mode == "snapshot" else revision,
        "text": text,
        "textDigest": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "complete": complete,
        "droppedSinceLast": 0,
    }
    if purpose is not None:
        frame["purpose"] = purpose
    return frame


def test_a_display_frame_without_a_purpose_reads_as_an_answer():
    """这个字段出现之前录下的帧是**答案**：老数据不许被当成摘要而丢掉正文。"""
    update = event_from_notification(_display_frame(1, "the answer"))
    assert update.purpose == "answer"

    projection = _projection()
    projection.apply_display(update)
    assert projection.display_text() == "the answer"
    assert projection.compaction_summary_frames == 0


def test_a_compaction_summary_frame_never_enters_the_answer_body():
    """摘要帧不是正文：不累加、不占答案的 revision，也不参与终态对账（C5）。"""
    projection = _projection()
    # 压缩请求先说话。它的 revision 从 1 开始，因为每个模型请求各有一条自己的计数器
    # （`StreamingSink::new` 每次请求都新建），而两条流都叫 `assistant_text`。
    projection.apply_display(
        event_from_notification(_display_frame(1, SUMMARY_TEXT, purpose="compactionSummary"))
    )
    projection.apply_display(
        event_from_notification(
            _display_frame(2, SUMMARY_TEXT + " tail", purpose="compactionSummary")
        )
    )
    assert projection.display_text() == "", "摘要不许进气泡正文"
    assert projection.compaction_summary_frames == 2
    assert projection.stale_display_frames == 0
    # 然后是答案，它自己的 revision 也从 1 开始：摘要没有占掉它的位置。
    projection.apply_display(event_from_notification(_display_frame(1, "the answer ")))
    projection.apply_display(event_from_notification(_display_frame(2, "as delivered.")))
    assert projection.display_text() == "the answer as delivered."
    assert projection.display_gap is False
    projection.apply_durable(
        _event(1, "model_message", {"blocks": [{"kind": "text", "text": "the answer as delivered."}]})
    )
    projection.apply_durable(_event(2, "turn_terminal", {"terminalState": "completed"}))
    assert projection.display_matches_durable is True, "草稿只含答案，与 durable 正文一致"


def test_an_unknown_purpose_is_a_bad_frame_not_a_guess():
    """封闭枚举：不认识的用途不许被猜成正文，也不许被猜成摘要。"""
    projection = _projection()
    projection.apply_display(event_from_notification(_display_frame(1, "the answer ")))
    projection.apply_display(
        event_from_notification(_display_frame(2, "who knows", purpose="assistant_text"))
    )
    assert projection.display_text() == "the answer "
    assert "unknown_payload_ignored" in projection.issue_codes()


# --------------------------------------------------------------- 通知分派
def test_event_notifications_are_typed_by_traffic_class():
    durable = event_from_notification(
        {
            "class": "durable",
            "sequence": 1,
            "envelope": {
                "category": "user_intent",
                "identity": {
                    "profileId": "profile:local",
                    "backendId": "backend:local-harness",
                    "sessionId": "session:x",
                    "branchId": "branch:main",
                    "instanceId": "instance:abc",
                    "instanceEpoch": 1,
                },
                "payload": {},
            },
        }
    )
    assert isinstance(durable, DurableEvent) and durable.sequence == 1
    display = event_from_notification(
        {
            "class": "display",
            "identity": {
                "profileId": "profile:local",
                "backendId": "backend:local-harness",
                "sessionId": "session:x",
                "branchId": "branch:main",
                "instanceEpoch": 1,
            },
            "stream": "assistant_text",
            "revision": 2,
            "coversFromRevision": 1,
            "mode": "snapshot",
            "text": "hi",
            "complete": False,
        }
    )
    assert isinstance(display, DisplayUpdate) and display.mode == "snapshot"
    with pytest.raises(HarnessProtocolError, match="unknown traffic class"):
        event_from_notification({"class": "telepathy"})


def test_approval_notification_carries_the_two_hop_fields():
    request = approval_from_notification(
        {
            "identity": {
                "profileId": "profile:local",
                "backendId": "backend:local-harness",
                "sessionId": "session:x",
                "branchId": "branch:main",
                "instanceEpoch": 1,
            },
            "requestId": "request:perm-1",
            "approvalRevision": 2,
            "expiresAt": "2026-01-01T00:00:00.000Z",
            "targetDigest": "sha256:" + "0" * 64,
            "summary": "fs.write: write a file",
            "options": ["allow", "deny"],
            "notificationId": "notification:perm-1",
        }
    )
    assert isinstance(request, ApprovalRequest)
    assert request.request_id == "request:perm-1"
    assert request.approval_revision == 2
    assert request.options == ("allow", "deny")


# ------------------------------------------------------------- 二进制定位接口
def test_a_missing_binary_is_a_visible_error_with_the_search_list(tmp_path, monkeypatch):
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "nope" / "pet-harness.exe"))
    with pytest.raises(HarnessBinaryMissing) as raised:
        locate_pet_harness()
    assert raised.value.searched, "错误里必须带搜索清单，而不是一句 not found"
    assert "pet-harness" in str(raised.value)


def test_an_explicit_binary_path_is_used_verbatim(tmp_path):
    fake = tmp_path / "pet-harness.exe"
    fake.write_bytes(b"")
    fake.chmod(0o755)
    assert locate_pet_harness(fake) == fake


# ------------------------------------------------------------------ Qt-free 守卫
def test_the_client_package_has_no_qt_imports_in_source():
    import ast
    from pathlib import Path

    package = Path(__file__).resolve().parents[1] / "pet" / "harness_client"
    offenders = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            module = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in {"PySide6", "PyQt5", "PyQt6", "shiboken6"}:
                        module = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in {"PySide6", "PyQt5", "PyQt6", "shiboken6"}:
                    module = node.module
            if module:
                offenders.append(f"{path.name}:{module}")
    assert offenders == [], f"harness_client must stay Qt-free: {offenders}"


def test_the_client_package_imports_without_qt_available(tmp_path):
    """在"Qt 装不上"的进程里 import 一次：UI/headless 共用同一份 API 的前提。"""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    script = tmp_path / "qt_free_probe.py"
    script.write_text(
        chr(10).join(
            [
                "import sys",
                "class Blocker:",
                "    def find_spec(self, name, path=None, target=None):",
                "        if name.split('.')[0] in {'PySide6', 'PyQt5', 'PyQt6', 'shiboken6'}:",
                "            raise ImportError('Qt is not available in this probe')",
                "        return None",
                "sys.meta_path.insert(0, Blocker())",
                "sys.path.insert(0, sys.argv[1])",
                "import pet.harness_client as package",
                "assert package.HarnessClient and package.HarnessSupervisor",
                "assert not [m for m in sys.modules if m.split('.')[0] in {'PySide6', 'PyQt6'}]",
                "print('qt-free ok')",
            ]
        ),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(script), str(repo_root)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert completed.returncode == 0, completed.stderr
    assert "qt-free ok" in completed.stdout


def test_the_projection_keeps_a_bounded_event_window_without_losing_the_cursor():
    projection = SessionProjection(make_identity(), max_events=2)
    for sequence in range(1, 6):
        projection.apply_durable(_event(sequence, "tool_call", {}))
    assert projection.applied_sequence == 5
    assert [event.sequence for event in projection.events] == [4, 5]


def test_the_binary_location_interface_documents_both_dev_and_packaged_paths(monkeypatch):
    # 这份"接口说明"要在**没有 override** 的口径下读：`dev_candidates_ranked()` 明确把
    # `PET_HARNESS_BIN` / `PET_HARNESS_DEV_TARGETS` 当隔离边界（"Do not leak unrelated
    # binaries from ancestor worktrees"），设了它就不枚举祖先开发树，`dev` 因此为空。
    # 那是实现里写明的行为，不是缺陷；不隔离的话，谁在本机设了这个变量跑全量，这条就假红。
    monkeypatch.delenv("PET_HARNESS_BIN", raising=False)
    monkeypatch.delenv("PET_HARNESS_DEV_TARGETS", raising=False)
    from pet.harness_client.locate import description

    rules = description()
    assert rules["environmentOverride"] == "PET_HARNESS_BIN"
    assert rules["dev"], "开发定位必须给出候选清单"
    assert any("target" in path for path in rules["dev"]), "开发定位必须指向构建产物目录"
    assert rules["packagedPatterns"], "打包定位必须给出一份布局接口"
    assert any("<meipass>" in pattern for pattern in rules["packagedPatterns"])
    assert any("<executable-dir>" in pattern for pattern in rules["packagedPatterns"])
    assert all("pet-harness" in pattern for pattern in rules["packagedPatterns"])


def test_typed_events_keep_the_wire_params_for_a_ui_projection():
    """`raw` 是给上层只读投影用的原始 params：同一条事件不许被转述两遍。"""
    params = {
        "class": "durable",
        "sequence": 7,
        "delivery": "live",
        "subscriptionId": "subscription:x-1",
        "envelope": {
            "category": "tool_result",
            "identity": {
                "profileId": "profile:local",
                "backendId": "backend:local-harness",
                "sessionId": "session:x",
                "branchId": "branch:main",
                "instanceId": "instance:abc",
                "instanceEpoch": 1,
            },
            "payload": {"outcome": "succeeded"},
        },
    }
    event = event_from_notification(params)
    assert event.raw == params
    assert {"method": "event", "params": event.raw}["params"]["sequence"] == 7

    display = event_from_notification(
        {
            "class": "display",
            "identity": {
                "profileId": "profile:local",
                "backendId": "backend:local-harness",
                "sessionId": "session:x",
                "branchId": "branch:main",
                "instanceEpoch": 1,
            },
            "stream": "assistant_text",
            "revision": 1,
            "coversFromRevision": 1,
            "mode": "snapshot",
            "text": "hi",
            "complete": False,
        }
    )
    assert display.raw and display.raw["class"] == "display"


# ------------------------------------------------ RPC 预算（一次 RPC 等得完什么）
#: 用户决策 TTL：审批/提问/写确认等人点一下的窗口，超时按 deny/default 收口（Harness
#: 业务规则，不是模型请求超时）。
_USER_DECISION_TTL_S = 120.0
#: 传输余量：帧编解码 + 管道往返 + 服务端调度。
_TRANSPORT_MARGIN_S = 5.0


def test_the_default_rpc_budget_covers_the_user_decision_ttl_not_a_turn_limit():
    """普通控制 RPC 的默认等待覆盖 120 s 用户决策 TTL + 5 s 传输余量。

    这是**单条 RPC 的回答等待**，不是回合上限：长任务走事件流短 poll
    （`HarnessTurn._pump` 每 0.1 s 取一次），回合墙钟只来自调用方显式
    `terminal_timeout`。三处默认值都要钉住——产品三条入口都经 supervisor 建连接，
    只改客户端那一个默认等于没改。
    """
    from pet.harness_client import HarnessClient
    from pet.harness_client import client as client_module
    from pet.harness_client.supervisor import HarnessSupervisor

    assert client_module.DEFAULT_REQUEST_TIMEOUT_MS == 125_000
    assert client_module.DEFAULT_REQUEST_TIMEOUT_S == 125.0
    assert client_module.DEFAULT_REQUEST_TIMEOUT_MS == int(
        (_USER_DECISION_TTL_S + _TRANSPORT_MARGIN_S) * 1000)
    assert client_module.DEFAULT_REQUEST_TIMEOUT_S >= _USER_DECISION_TTL_S
    for factory in (HarnessClient.__init__, HarnessClient.open_stdio,
                    HarnessSupervisor.__init__):
        default = inspect.signature(factory).parameters["request_timeout"].default
        assert default == client_module.DEFAULT_REQUEST_TIMEOUT_S == 125.0, factory
    # 不传时真的落在连接上：默认值不是"文档里的一句话"。
    assert HarnessClient(object()).request_timeout == 125.0


def test_an_explicit_request_timeout_is_not_overridden_by_the_default():
    """显式预算照旧生效：默认值只补空缺（诊断面 / 探针 / 测试替身都靠这一点）。"""
    from pet.harness_client import HarnessClient

    assert HarnessClient(object(), request_timeout=0.4).request_timeout == 0.4


def test_next_event_honours_a_short_poll_timeout_instead_of_blocking_for_the_rpc_budget():
    """事件等待是一次短 poll：到点抛 `HarnessTimeout`，不做 125 s 一次性阻塞。"""
    from pet.harness_client import HarnessClient, HarnessTimeout

    client = HarnessClient(object())
    started = time.monotonic()
    with pytest.raises(HarnessTimeout):
        client.next_event(timeout=0.05)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, elapsed
