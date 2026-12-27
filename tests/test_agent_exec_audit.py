# -*- coding: utf-8 -*-
"""执行审计的 schema / 落盘 / 阶段记录（SPEC §2.5.1–§2.5.5）。

这里不碰进程：全部是纯逻辑断言（唯一合法组合表、允许列表、fsync 语义、轮转、
阶段记录的单调性与原子替换、对账归并规则）。协调器与恢复的行为断言在
`tests/test_agent_exec_coordinator.py` / `tests/test_agent_exec_recovery.py`。
"""

from __future__ import annotations

import json
import os

import pytest

from pet.agent_exec import audit

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")



# --------------------------------------------------------------------------
# §2.7.4：唯一合法组合表
# --------------------------------------------------------------------------


def test_terminal_table_is_the_single_source_of_reason():
    assert audit.terminal_reason("completed", "ok") == "exited"
    assert audit.terminal_reason("result_unknown", "phase_corrupt") == "recovered"
    assert audit.terminal_reason("failed_to_start", "turn_superseded") == "final_check_failed"
    assert audit.terminal_reason("cleanup_failed", "job_not_empty") == "cleanup_failed"
    with pytest.raises(audit.AuditSchemaError):
        audit.terminal_reason("completed", "recovered")  # v0.5 的错写法
    with pytest.raises(audit.AuditSchemaError):
        audit.terminal_reason("succeeded", "ok")


def test_terminal_row_flags_match_the_spec_columns():
    assert audit.terminal_row("cleanup_failed", "terminate_failed").sets_latch is True
    assert audit.terminal_row("denied", "audit_blocked").sets_latch is True
    assert audit.terminal_row("completed", "ok").consumes_authorization is True
    assert audit.terminal_row("denied", "denied_by_user").revokes_turn is True
    assert audit.terminal_row("denied", "cancelled_before_start").consumes_authorization is False


def test_exec_end_reason_must_be_the_reverse_lookup():
    """U10-5 的前提：`reason` 写错（例如一律 `recovered`）必须被拒写。"""
    event = audit.build_event(
        "exec_end",
        status="completed",
        reason="exited",
        code="ok",
        exit_code=0,
        duration_ms=1,
        out_bytes=0,
        err_bytes=0,
        truncated=False,
        phase="cleaning",
    )
    assert audit.validate_event(event)["reason"] == "exited"
    with pytest.raises(audit.AuditSchemaError):
        audit.validate_event(dict(event, reason="recovered"))


def test_event_outside_the_allow_list_is_rejected():
    with pytest.raises(audit.AuditSchemaError):
        audit.build_event("exec_denied", status="denied", reason="denied_policy", code="protected_path", detail="x")
    with pytest.raises(audit.AuditSchemaError):
        audit.build_event("exec_end", status="completed", reason="exited", code="ok", exit_code=0,
                          duration_ms=1, out_bytes=0, err_bytes=0, truncated=False, phase="cleaning",
                          stdout="body")
    # `build_event` 只校验专属字段的键名；值与三元组的一致性在 `validate_event` 里查
    with pytest.raises(audit.AuditSchemaError):
        audit.validate_event(audit.build_event("exec_anomaly", code="not_a_label"))


def test_nested_code_style_is_rejected():
    event = audit.build_event("exec_denied", status="denied", reason="denied_policy", code="protected_path")
    nested = dict(event, code='denied_policy{code:"protected_path"}')
    with pytest.raises(audit.AuditSchemaError):
        audit.validate_event(nested)
    # 但普通路径里的花括号不是这个形态，不该被误伤
    assert audit.validate_event(dict(event, request_digest="C:/a{b}/c"))["code"] == "protected_path"


def test_envelope_is_complete_and_key_set_is_fixed():
    event = audit.build_event("exec_anomaly", code="already_terminal")
    assert set(audit.ENVELOPE_KEYS) <= set(event)
    assert event["v"] == 1 and event["status"] is None
    with pytest.raises(audit.AuditSchemaError):
        audit.validate_event({key: value for key, value in event.items() if key != "character"})


def test_stop_reason_and_code_are_cross_checked():
    ok = audit.build_event("exec_stop", reason="final_check_failed", code="stale_at_commit", phase="approved")
    assert audit.validate_event(ok)["reason"] == "final_check_failed"
    with pytest.raises(audit.AuditSchemaError):
        audit.validate_event(dict(ok, code="timeout"))
    with pytest.raises(audit.AuditSchemaError):
        audit.validate_event(
            audit.build_event("exec_stop", reason="cleaning", code="timeout", phase="approved")
        )


def test_redaction_replaces_known_credential_shapes():
    assert audit.redact_secret_like("sk-ABCDEFGH12345678") .startswith("sha256:")
    assert audit.redact_secret_like("https://user:pass@host/x").startswith("sha256:")
    assert audit.redact_secret_like(r"C:\work\script.py") == r"C:\work\script.py"


# --------------------------------------------------------------------------
# 写盘：fsync 语义 + 单份轮转
# --------------------------------------------------------------------------


def test_append_writes_one_jsonl_line(tmp_path):
    log = audit.ExecutionAudit(str(tmp_path))
    log.append(audit.build_event("exec_anomaly", code="already_consumed", request_id="r1"))
    raw = open(log.path, "rb").read()
    assert raw.endswith(b"\n")
    assert json.loads(raw.decode("utf-8"))["code"] == "already_consumed"


def test_rotation_moves_the_previous_file_and_failures_raise(tmp_path):
    log = audit.ExecutionAudit(str(tmp_path), max_bytes=200)
    log.append(audit.build_event("exec_anomaly", code="already_consumed"))
    log.append(audit.build_event("exec_anomaly", code="already_terminal"))
    assert os.path.exists(log.path + ".1"), "超过上限 → 单份轮转（沿用既有 jsonl 口径）"

    # 轮转失败 = AuditWriteError（不允许退化为非持久化写）：把 `.1` 变成一个非空目录，
    # `os.replace(file, dir)` 必然失败。
    os.remove(log.path + ".1")
    os.makedirs(log.path + ".1")
    with open(os.path.join(log.path + ".1", "keep"), "w", encoding="utf-8") as handle:
        handle.write("x")
    with open(log.path, "ab") as handle:
        handle.write(b"x" * 300)
    with pytest.raises(audit.AuditWriteError):
        log.append(audit.build_event("exec_anomaly", code="already_terminal"))


def test_append_rejects_schema_errors_before_touching_the_file(tmp_path):
    log = audit.ExecutionAudit(str(tmp_path))
    with pytest.raises(audit.AuditSchemaError):
        log.append({"event": "exec_end"})
    assert not os.path.exists(log.path)


# --------------------------------------------------------------------------
# §2.5.5：阶段记录
# --------------------------------------------------------------------------


def _record(**overrides):
    payload = dict(
        request_id="r1",
        phase="approved",
        ts="2026-10-23T10:00:00+0800",
        attempt_id="a1",
        session_id="s1",
        character="pet",
        request_digest="d1",
        turn_uid="t1",
        recipe_id="py_run_file",
    )
    payload.update(overrides)
    return audit.PhaseRecord(**payload)


def test_phase_record_roundtrip_through_the_store(tmp_path):
    store = audit.PhaseStore(str(tmp_path))
    record = _record(pid=4242, process_creation_time=99, image_path="C:/x.exe")
    store.write(record)
    loaded = store.load("r1")
    assert loaded == record
    assert not os.path.exists(store.path_for("r1") + ".tmp"), "临时文件必须被替换掉"


def test_phase_advance_is_monotonic():
    record = _record()
    launched = record.advance("launched")
    assert launched.phase == "launched"
    with pytest.raises(audit.PhaseOrderError):
        launched.advance("approved")


def test_corrupt_record_is_detected_and_quarantined(tmp_path):
    store = audit.PhaseStore(str(tmp_path))
    store.root and os.makedirs(store.root, exist_ok=True)
    with open(store.path_for("bad"), "wb") as handle:
        handle.write(b"{not json")
    records, corrupt = store.scan()
    assert records == [] and corrupt == ["bad"]
    with pytest.raises(audit.PhaseRecordCorrupt):
        store.load("bad")
    target = store.quarantine("bad")
    assert target and os.path.exists(target)
    assert not store.exists("bad")


def test_terminal_credential_only_accepts_table_triples():
    with pytest.raises(audit.AuditSchemaError):
        audit.TerminalCredential(
            status="completed", code="timeout", exit_code=0, duration_ms=1, out_bytes=0,
            err_bytes=0, truncated=False, phase="cleaning", audit_written=True,
        )
    credential = audit.TerminalCredential(
        status="cleanup_failed", code="job_not_empty", exit_code=1, duration_ms=2, out_bytes=3,
        err_bytes=4, truncated=True, phase="cleaning", audit_written=True,
        original_stop_reason="timeout", original_exit_code=1,
    )
    assert credential.reason == "cleanup_failed"
    assert audit.TerminalCredential.from_json(credential.to_json()) == credential


def test_store_write_failure_raises_phase_record_error(tmp_path):
    blocker = tmp_path / "exec-inflight"
    blocker.write_text("not a directory", encoding="utf-8")  # 让 makedirs 失败
    store = audit.PhaseStore(str(tmp_path))
    with pytest.raises(audit.PhaseRecordError):
        store.write(_record())


# --------------------------------------------------------------------------
# §2.5.5 规则 5.2：对账归并（不是过滤）
# --------------------------------------------------------------------------


def _terminal(request_id, *, source, reason, status="result_unknown", code="crash_during_run", ts=1.0):
    return {
        "event": "exec_end",
        "request_id": request_id,
        "source": source,
        "reason": reason,
        "status": status,
        "code": code,
        "ts_mono": ts,
    }


def test_merge_prefers_real_then_replay_then_inference():
    events = [
        _terminal("r1", source="recovery", reason="recovered", ts=3.0),
        _terminal("r1", source="recovery", reason="exited", status="completed", code="ok", ts=2.0),
        _terminal("r1", source="coordinator", reason="timeout", status="timeout", code="timeout", ts=1.0),
    ]
    merged = audit.merge_terminal_rows(events)
    assert len(merged) == 1
    assert merged[0][1]["reason"] == "timeout", "真实行优先于凭据重放与阶段推断"


def test_merge_takes_the_latest_within_the_same_tier():
    events = [
        _terminal("r1", source="recovery", reason="recovered", ts=1.0),
        _terminal("r1", source="recovery", reason="recovered", ts=5.0),
    ]
    merged = audit.merge_terminal_rows(events)
    assert merged[0][1]["ts_mono"] == 5.0


def test_merge_never_filters_recovery_rows_by_source():
    """凭据重放也带 `source:"recovery"`：按 source 过滤会连最可信的恢复行一起丢掉。"""
    events = [_terminal("r1", source="recovery", reason="exited", status="completed", code="ok")]
    merged = audit.merge_terminal_rows(events)
    assert merged[0][1]["status"] == "completed"


# --------------------------------------------------------------------------
# §2.6.4：替身目录的确定性清扫
# --------------------------------------------------------------------------


def test_sweep_removes_only_orphan_sandboxes(tmp_path):
    root = tmp_path / "exec-sandbox"
    for name in ("live", "orphan", "probe-123"):
        (root / name).mkdir(parents=True)
    swept = audit.sweep_orphan_sandboxes(str(tmp_path), live_request_ids={"live"})
    assert sorted(swept) == ["orphan", "probe-123"]
    assert sorted(os.listdir(root)) == ["live"]


# --------------------------------------------------------------------------
# §2.5.3 / §2.5.4：路径脱敏（绝对路径与用户名段不进审计）
# --------------------------------------------------------------------------


def test_paths_are_relativized_before_they_reach_the_audit(tmp_path):
    home = os.path.expanduser("~")
    roots = (("<workspace>", str(tmp_path)), ("<home>", home))

    assert audit.relativize_path(str(tmp_path), roots) == "<workspace>"
    inside = os.path.join(str(tmp_path), "sub", "a.py")
    assert audit.relativize_path(inside, roots) == "<workspace>/sub/a.py"
    home_file = os.path.join(home, "doc.txt")
    assert audit.relativize_path(home_file, roots) == "<home>/doc.txt"
    # 不在任何根之下：原样返回，但先过一次用户名段脱敏
    assert audit.relativize_path(r"C:\Windows\System32\cmd.exe", roots) == r"C:\Windows\System32\cmd.exe"
    assert audit.relativize_path(r"D:\Users\bob\notes\x.txt", roots) == "<user>/notes/x.txt"
    # 相对路径本来就安全
    assert audit.relativize_path("scripts/run.py", roots) == "scripts/run.py"

    # 相对化之后仍然做凭据值扫描
    assert audit.redact_path_for_audit("https://user:pass@host/x", roots).startswith("sha256:")
    assert audit.redact_argv_for_audit((inside, "-c", "pass"), roots) == ["<workspace>/sub/a.py", "-c", "pass"]
    pairs = audit.redact_pairs_for_audit((("path", home_file), ("sha256", "0" * 64)), roots)
    assert pairs == [["path", "<home>/doc.txt"], ["sha256", "0" * 64]]


def test_the_execution_audit_and_the_tool_audit_share_one_process_wide_lock(tmp_path, monkeypatch):
    """同一份 `chat-agent-audit.jsonl` 的两个写者必须持**同一把**锁（§2.5.1）。"""
    from pet.chat import agent_tools

    assert agent_tools.AUDIT_FILE_LOCK is audit.audit_file_lock

    entered: list[bool] = []

    class Recording:
        def __enter__(self):
            entered.append(True)

        def __exit__(self, *exc):
            entered.append(False)
            return False

    monkeypatch.setattr(agent_tools, "AUDIT_FILE_LOCK", Recording())
    log = agent_tools.AgentAuditLog(tmp_path / "chat-agent-audit.jsonl")
    log.record("fs_read", {}, True, 10, 1.0)
    assert entered == [True, False], "通用工具审计行必须在同一把锁内写（轮转与追加同一临界区）"
    assert (tmp_path / "chat-agent-audit.jsonl").exists()
