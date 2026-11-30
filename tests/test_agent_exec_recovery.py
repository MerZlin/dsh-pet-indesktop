# -*- coding: utf-8 -*-
"""崩溃恢复（SPEC §2.5.5 规则 0 / 0.5 / 1 / 2 / 3 / 4 / 5）与残留观察（§2.4.4）。

对应验收：U7（清理失败不写 done、不删记录 + 重启后逐类处置）、U10（六个崩溃窗口的
幂等）、U12a-1（`job_*` 类的内核事实覆盖必须贯穿规则 1 的三步）、U12e（「身份匹配且
清理成功」在有/无凭据两条路上都能删）、U10-8/9/10（五类观察 + 混合读取）。

恢复用例的输入**一律是磁盘上的阶段记录**（`make_phase_record`），不是「真的 kill 自己」：
kill 既不可复现，也无法构造「凭据已写但 done 未写」这类精确窗口。观察结论由
`FakeObserver` / `FakeProcessApi` 注入，所以每条断言只依赖产品代码的判定顺序。
"""

from __future__ import annotations

import json
import os

import pytest

from pet import platform_facts
from pet.agent_exec import audit, env, job, observe
from tests.agent_exec_harness import (
    FakeObserver,
    FakeProcessApi,
    make_coordinator,
    make_credential,
    make_phase_record,
    read_events,
)

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")

PIDS = {"pid": 4242, "creation_time": 131000000000000000, "image_path": r"C:\Windows\System32\python.exe"}


@pytest.fixture
def dirs(tmp_path):
    config_dir = tmp_path / "cfg"
    workspace = tmp_path / "ws"
    config_dir.mkdir()
    workspace.mkdir()
    return str(config_dir), str(workspace)


def _recover(dirs, results=(), *, default="1", breaker=None):
    """在新「进程」里跑一次恢复（新协调器实例 + 可编排的观察层）。"""
    config_dir, workspace = dirs
    observer = FakeObserver(list(results), default=default)
    coord = make_coordinator(
        config_dir=config_dir, workspace_root=workspace, observer=observer, broker=breaker
    )
    return coord, coord.recover(), observer


def _end_rows(config_dir, request_id=None):
    rows = [event for event in read_events(config_dir) if event["event"] == "exec_end"]
    if request_id is None:
        return rows
    return [row for row in rows if row["request_id"] == request_id]


def _anomalies(config_dir):
    return [event["code"] for event in read_events(config_dir) if event["event"] == "exec_anomaly"]


# --------------------------------------------------------------------------
# U10：六个窗口的幂等
# --------------------------------------------------------------------------


def test_u10_1_credential_present_does_not_append_and_only_looks_after_resources(dirs):
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r1", phase="done", terminal=make_credential(),
                      with_sandbox=True)
    coord, report, _observer = _recover(dirs)

    assert _end_rows(config_dir, "r1") == [], "凭据在 → 不追加终态"
    assert report.disposed == 1
    assert not audit.PhaseStore(config_dir).exists("r1")
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []
    assert coord.latch is None


def test_u10_2_end_written_credential_missing_audit_rotated_away(dirs):
    """在「exec_end fsync → 凭据写入」之间崩，并且审计文件被轮转掉：结论不变。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r2", phase="cleaning",
                      stop_reason="timeout", with_sandbox=True)
    audit_path = os.path.join(config_dir, audit.AUDIT_FILENAME)
    with open(audit_path, "wb") as handle:  # 模拟「原来的真实终态行已随轮转消失」
        handle.write(b"")

    _coord, report, _observer = _recover(dirs)
    rows = _end_rows(config_dir, "r2")
    assert len(rows) == 1, "无凭据 → 追加一条阶段推断"
    assert (rows[0]["status"], rows[0]["code"], rows[0]["reason"], rows[0]["source"]) == (
        "result_unknown",
        "crash_during_run",
        "recovered",
        "recovery",
    )
    assert report.inferred == 1 and report.disposed == 1
    assert not audit.PhaseStore(config_dir).exists("r2")


def test_u10_3_launched_without_audit_is_never_reported_as_not_executed(dirs):
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r3", phase="launched", **PIDS)
    _coord, report, observer = _recover(dirs, results=["1"])
    rows = _end_rows(config_dir, "r3")
    assert len(rows) == 1
    # 「查不到 exec_launch」不得被当成未执行：launched 阶段一律 result_unknown
    assert rows[0]["status"] == "result_unknown"
    assert rows[0]["code"] == "crash_during_run"
    assert observer.calls[0][0] == PIDS["pid"]
    assert report.disposed == 1


def test_u10_4_no_append_when_credential_and_audit_written_are_durable(dirs):
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r4", phase="cleaning",
                      terminal=make_credential(audit_written=True, status="completed", code="ok",
                                               phase="cleaning"))
    _coord, report, _observer = _recover(dirs)
    assert _end_rows(config_dir, "r4") == []
    assert report.replayed == 1 and report.disposed == 1
    assert not audit.PhaseStore(config_dir).exists("r4")


def test_u10_4b_the_double_fsync_window_may_produce_two_recovered_rows(dirs):
    """§2.5.5 规则 3 窗口①：允许两行，按规则 5.2 的归并取最新一条，且**不置 latch**。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r5", phase="cleaning")
    log = audit.ExecutionAudit(config_dir)
    log.append(
        audit.build_event(
            "exec_end", source="recovery", reason="recovered", status="result_unknown",
            code="crash_during_run", request_id="r5", phase="cleaning", exit_code=None,
            duration_ms=0, out_bytes=0, err_bytes=0, truncated=False,
        )
    )
    coord, report, _observer = _recover(dirs)
    rows = _end_rows(config_dir, "r5")
    assert len(rows) == 2, "两份双 fsync 无法原子合并：第二行是允许的"
    merged = audit.merge_terminal_rows(read_events(config_dir))
    assert merged[0][1]["request_id"] == "r5"
    assert coord.latch is None, "重复窗口不是缺陷，不许因此置 latch"
    assert report.inferred == 1


def test_u10_5_end_write_failure_is_replayed_with_the_original_reason(dirs):
    config_dir, _ = dirs
    credential = make_credential(
        status="cleanup_failed", code="job_not_empty", audit_written=False,
        original_stop_reason="timeout", original_exit_code=1, exit_code=1,
    )
    make_phase_record(config_dir, request_id="r6", phase="cleaning", terminal=credential,
                      with_sandbox=True)
    _coord, report, _observer = _recover(dirs)

    rows = _end_rows(config_dir, "r6")
    assert len(rows) == 1
    row = rows[0]
    assert row["source"] == "recovery"
    assert (row["status"], row["code"]) == ("cleanup_failed", "job_not_empty")
    assert row["reason"] == "cleanup_failed", "凭据重放的 reason 必须反查原族，不得写 recovered"
    assert row["original_stop_reason"] == "timeout"
    assert row["original_exit_code"] == 1
    assert rows.count(row) == 1
    record = audit.PhaseStore(config_dir).load("r6")
    assert record is None, "重放成功 + 资源处置成立 → 写 done 并删记录"
    assert report.replayed == 1 and report.disposed == 1


def test_u10_6_corrupt_record_is_reported_and_quarantined(dirs):
    config_dir, _ = dirs
    store = audit.PhaseStore(config_dir)
    os.makedirs(store.root, exist_ok=True)
    with open(store.path_for("r7"), "wb") as handle:
        handle.write(b"{oops")
    _coord, report, _observer = _recover(dirs)
    rows = _end_rows(config_dir, "r7")
    assert len(rows) == 1 and rows[0]["code"] == "phase_corrupt"
    assert report.quarantined == 1
    assert os.listdir(os.path.join(config_dir, "exec-inflight-corrupt"))


def test_a_failed_quarantine_sets_the_latch_and_keeps_the_evidence(dirs):
    """quarantine 失败 = 记录没被处置 → latch（`recovery_write_failed`），不是只填报告。

    旧版这一支只把码填进 `RecoveryReport.latches`，`self._latch` 没置位：报告说「禁用
    执行功能」，实际执行功能照旧可用，而下次重启会再扫到同一条记录。
    """
    config_dir, _ = dirs
    store = audit.PhaseStore(config_dir)
    os.makedirs(store.root, exist_ok=True)
    with open(store.path_for("r7b"), "wb") as handle:
        handle.write(b"{oops")
    # 让 `quarantine` 必然失败：corrupt 目录的位置被一个普通文件占着（makedirs 抛 OSError）
    with open(os.path.join(config_dir, audit.INFLIGHT_CORRUPT_DIRNAME), "wb") as handle:
        handle.write(b"")

    coord, report, _observer = _recover(dirs)

    assert coord.latch is not None, "移不走证据也是「没处置」，必须真置 latch"
    assert coord.latch.reason == "recovery_write_failed"
    assert "recovery_write_failed" in report.latches
    assert report.quarantined == 0
    assert os.path.exists(store.path_for("r7b")), "移不走就原地留着（证据不许丢）"


def test_u10_7_recovery_write_failure_keeps_the_record_and_latches(dirs):
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r8", phase="approved")
    os.makedirs(os.path.join(config_dir, audit.AUDIT_FILENAME), exist_ok=True)  # 审计路径变成目录
    coord, report, _observer = _recover(dirs)
    assert audit.PhaseStore(config_dir).exists("r8"), "写不出去就保留记录（不许假装处理过）"
    assert coord.latch is not None and coord.latch.reason == "recovery_write_failed"
    assert "recovery_write_failed" in report.latches


def test_u10_8_five_observation_classes_for_an_approved_record(dirs):
    """五类观察各构造一次：结果 1 / 2 / 3 / 4a / 4b 的处置互不相同。"""
    expectations = {
        "1": (True, None, False),
        "2": (True, "orphan_present", False),
        "3": (False, None, True),
        "4a": (True, None, False),
        "4b": (False, None, True),
    }
    for result, (deleted, anomaly, latched) in expectations.items():
        config_dir = os.path.join(dirs[0], result)
        os.makedirs(config_dir, exist_ok=True)
        make_phase_record(config_dir, request_id=f"r8{result}", phase="approved", **PIDS)
        coord, report, _observer = _recover((config_dir, dirs[1]), results=[result], default=result)
        assert (audit.PhaseStore(config_dir).load(f"r8{result}") is None) is deleted, result
        if anomaly:
            assert anomaly in _anomalies(config_dir), result
        else:
            assert "orphan_present" not in _anomalies(config_dir), result
        assert (coord.latch is not None) is latched, result
        rows = _end_rows(config_dir, f"r8{result}")
        assert rows and rows[0]["code"] == "crash_before_resume", result
        assert (report.disposed == 1) is deleted, result


def test_u10_8_no_pid_record_is_disposed_without_a_latch(dirs):
    """窗口乙的产物（不带 pid）：不进观察结果表、不置 latch、记 orphan_present。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r9", phase="approved", pid=None)
    coord, report, observer = _recover(dirs)
    assert observer.calls == [], "没有 pid 就没有观察对象"
    assert "orphan_present" in _anomalies(config_dir)
    assert coord.latch is None
    assert not audit.PhaseStore(config_dir).exists("r9")
    assert report.disposed == 1


def test_u10_9_existing_terminal_does_not_skip_resource_disposal(dirs):
    """有凭据 + 替身目录还在 + pid 指向存活且身份一致的进程 → 结果 4a → 处置完成。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r10", phase="cleaning", terminal=make_credential(
        status="non_zero_exit", code="non_zero_exit", phase="cleaning"), with_sandbox=True, **PIDS)
    coord, report, _observer = _recover(dirs, results=["4a"])
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []
    assert not audit.PhaseStore(config_dir).exists("r10")
    assert _end_rows(config_dir, "r10") == [], "已有终态 → 没有第二条"
    assert "orphan_present" not in _anomalies(config_dir)
    assert coord.latch is None


# --------------------------------------------------------------------------
# U7：清理失败 → 重启后按逐类表处置
# --------------------------------------------------------------------------


def test_u7_job_not_empty_with_a_dead_pid_is_disposed_on_restart(dirs):
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r11", phase="cleaning",
                      terminal=make_credential(), **PIDS)  # code=job_not_empty
    coord, report, _observer = _recover(dirs, results=["1"])
    assert _end_rows(config_dir, "r11") == [], "有凭据 → 不追加"
    assert not audit.PhaseStore(config_dir).exists("r11")
    assert coord.latch is None and report.disposed == 1


def test_u12a_1_kernel_covering_applies_to_result_3_for_the_job_family(dirs):
    """U12a-1：`job_*` 类 + 结果 3 → 步 2 覆盖 → 步 3 落 disposed（写 done + 删记录）。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r12", phase="cleaning",
                      terminal=make_credential(code="job_not_empty"), **PIDS)
    coord, report, _observer = _recover(dirs, results=["3"])
    assert not audit.PhaseStore(config_dir).exists("r12"), "覆盖生效 → 记录可删"
    assert "orphan_present" in _anomalies(config_dir), "覆盖仍留诊断"
    assert coord.latch is None, "覆盖成立时不置 latch"
    assert report.disposed == 1


def test_u12a_1_reverse_control_terminate_failed_with_result_3_is_kept(dirs):
    """同一注入、不同记录类：`terminate_failed` 的入组身份未知 → 结果 3 必须保留 + latch。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r13", phase="cleaning",
                      terminal=make_credential(code="terminate_failed"), **PIDS)
    coord, report, _observer = _recover(dirs, results=["3"])
    assert audit.PhaseStore(config_dir).exists("r13"), "不许因为「打不开」就当成不存在"
    assert coord.latch is not None and coord.latch.reason == "recovery_cleanup_failed"
    assert "orphan_present" not in _anomalies(config_dir)
    assert report.not_disposed == 1


@pytest.mark.parametrize(
    "result,deleted",
    [("1", True), ("2", True), ("4a", True), ("3", False), ("4b", False)],
)
def test_u7_terminate_failed_records_follow_the_observation_table(dirs, result, deleted):
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r14", phase="cleaning",
                      terminal=make_credential(code="terminate_failed"), **PIDS)
    coord, _report, _observer = _recover(dirs, results=[result])
    assert (audit.PhaseStore(config_dir).load("r14") is None) is deleted, result
    assert (coord.latch is None) is deleted, result


def test_u12e_identity_match_with_successful_termination_deletes_both_paths(dirs):
    """U12e：一次扫描里两条记录，都观察到 4a → 两条都删、都不记 orphan_present、都不 latch。"""
    config_dir, _ = dirs
    make_phase_record(config_dir, request_id="r15-cred", phase="cleaning",
                      terminal=make_credential(code="terminate_failed"), with_sandbox=True, **PIDS)
    make_phase_record(config_dir, request_id="r16-nocred", phase="approved",
                      with_sandbox=True, **PIDS)
    coord, report, _observer = _recover(dirs, results=["4a", "4a"])

    store = audit.PhaseStore(config_dir)
    assert store.load("r15-cred") is None and store.load("r16-nocred") is None
    assert "orphan_present" not in _anomalies(config_dir)
    assert coord.latch is None
    assert report.disposed == 2
    # 无凭据那条按 phase 推断追加终态；有凭据那条不追加
    assert _end_rows(config_dir, "r15-cred") == []
    inferred = _end_rows(config_dir, "r16-nocred")
    assert len(inferred) == 1 and inferred[0]["code"] == "crash_before_resume"


# --------------------------------------------------------------------------
# §2.4.4 / §2.5.5 规则 0.5：观察结果的判定顺序（含混合读取）
# --------------------------------------------------------------------------


def test_u10_10_mixed_reads_arrangement_a_and_b_are_result_2():
    """排列甲：创建时间不一致 + 映像路径读不出 → 结果 2（**先判不一致**）。"""
    api = FakeProcessApi(
        creation_time=111,
        creation_readable=True,
        image_path=None,
        image_readable=False,
    )
    observation = observe.observe_process(
        4242, creation_time=999, image_path=r"C:\x.exe", api=api
    )
    assert observation.result == observe.OBSERVATION_REUSED
    assert api.terminated == 0, "别人的进程不许杀"

    # 排列乙：创建时间读不出 + 映像路径不一致 → 同样是结果 2
    api_b = FakeProcessApi(
        creation_time=None,
        creation_readable=False,
        image_path=r"C:\other.exe",
        image_readable=True,
    )
    observation_b = observe.observe_process(
        4242, creation_time=999, image_path=r"C:\x.exe", api=api_b
    )
    assert observation_b.result == observe.OBSERVATION_REUSED
    assert api_b.terminated == 0


def test_u10_10_control_c_consistent_creation_but_unreadable_image_is_result_3():
    api = FakeProcessApi(creation_time=999, creation_readable=True, image_path=None, image_readable=False)
    observation = observe.observe_process(4242, creation_time=999, image_path=r"C:\x.exe", api=api)
    assert observation.result == observe.OBSERVATION_UNKNOWN
    assert api.terminated == 0, "身份没确认完不许杀"


def test_u10_10_identity_match_splits_into_4a_and_4b():
    matched = FakeProcessApi(
        creation_time=999,
        creation_readable=True,
        image_path=r"C:\x.exe",
        image_readable=True,
        terminate_rc=1,
        wait_rc=observe.WAIT_OBJECT_0,
    )
    assert observe.observe_process(
        4242, creation_time=999, image_path=r"C:\x.exe", api=matched
    ).result == observe.OBSERVATION_TERMINATED
    assert matched.closed == 1

    not_terminated = FakeProcessApi(
        creation_time=999,
        creation_readable=True,
        image_path=r"C:\x.exe",
        image_readable=True,
        terminate_rc=0,
    )
    assert observe.observe_process(
        4242, creation_time=999, image_path=r"C:\x.exe", api=not_terminated
    ).result == observe.OBSERVATION_TERMINATION_UNPROVEN

    never_exits = FakeProcessApi(
        creation_time=999,
        creation_readable=True,
        image_path=r"C:\x.exe",
        image_readable=True,
        terminate_rc=1,
        wait_rc=observe.WAIT_TIMEOUT,
    )
    assert observe.observe_process(
        4242, creation_time=999, image_path=r"C:\x.exe", api=never_exits
    ).result == observe.OBSERVATION_TERMINATION_UNPROVEN


def test_u10_8_observation_of_a_missing_pid_is_result_1():
    api = FakeProcessApi(open_ok=False, last_error=observe.ERROR_INVALID_PARAMETER)
    assert observe.observe_process(1, creation_time=1, image_path="C:/x", api=api).result == (
        observe.OBSERVATION_MISSING
    )
    # 打不开但不是「不存在」 → 结果 3（不得当成不存在）
    denied = FakeProcessApi(open_ok=False, last_error=5)
    assert observe.observe_process(1, creation_time=1, image_path="C:/x", api=denied).result == (
        observe.OBSERVATION_UNKNOWN
    )


# --------------------------------------------------------------------------
# 端到端：协调器写下的记录必须能被恢复流程消化
# --------------------------------------------------------------------------


def test_end_to_end_cleanup_failed_record_is_recovered_by_a_new_process(dirs):
    """真实清理失败（注入 ActiveProcesses 恒 1）→ 新进程恢复：不追加终态、写 done、删记录。"""
    import threading

    from pet.agent_exec import confirm
    from tests.agent_exec_harness import PYTHON, SLOW, patched_api, submission

    config_dir, workspace = dirs
    broker = confirm.ManualConfirmBroker()
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, broker=broker)
    coord.request_turn_supersede("t1")

    def fake_query(handle, info_class, buffer, length, returned):
        if info_class != job.JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION:
            return 0
        info = buffer._obj if hasattr(buffer, "_obj") else None
        if info is None:  # pragma: no cover
            return 0
        info.ActiveProcesses = 1
        return 1

    box: dict = {}
    with patched_api("QueryInformationJobObject", fake_query):
        import unittest.mock as mock

        with mock.patch.object(job, "CLEANUP_LIMIT_S", 0.2):
            thread = threading.Thread(
                target=lambda: box.update(
                    result=coord.submit(submission({"argv": (PYTHON, "-c", SLOW), "timeout_s": 1}))
                ),
                daemon=True,
            )
            thread.start()
            broker.wait_until_asked(after=broker.ask_count)
            broker.answer(broker.presentations()[-1].request_id, "allow")
            thread.join(60)

    result = box["result"]
    assert result.status == "cleanup_failed"
    request_id = result.request_id
    store = audit.PhaseStore(config_dir)
    record = store.load(request_id)
    assert record is not None and record.terminal is not None
    assert record.phase == "cleaning"
    assert len(_end_rows(config_dir, request_id)) == 1

    # 新进程：残留 pid 已经不在（结果 1）→ 处置完成 → 写 done + 删记录
    coord2, report, observer = _recover(dirs, results=["1"])
    assert store.load(request_id) is None
    assert len(_end_rows(config_dir, request_id)) == 1, "不追加第二条终态"
    assert coord2.latch is None
    assert report.disposed == 1
    assert observer.calls and observer.calls[0][0] == record.pid
    assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []


# --------------------------------------------------------------------------
# 恢复的收尾记录：done 里必须是最新凭据；扫描失败必须 latch 且不标「已恢复」
# --------------------------------------------------------------------------


def test_recovery_writes_the_newest_credential_into_the_done_record(dirs):
    """⑤ 的 `phase=done` 必须带上**本次恢复刚写好的**凭据（不是旧对象）。

    构造：把 `PhaseStore.delete` 变成失败，于是记录留在磁盘上可以检查。上一版的
    `_infer_terminal` / `_mark_audit_written` 各自 `replace` 出一个新对象就丢掉，
    `_recover_finish` 继续用旧对象写 done —— 磁盘上留下的是「done + terminal=None」，
    下次恢复会再推断一条终态。
    """
    config_dir, workspace = dirs
    make_phase_record(config_dir, request_id="r-cred", phase="approved")
    store = audit.PhaseStore(config_dir)
    original_delete = store.delete
    store.delete = lambda request_id: False  # 删不掉 → 记录留在磁盘上供检查

    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, phases=store)
    coord.recover()

    record = store.load("r-cred")
    assert record is not None, "删不掉时记录当然还在"
    assert record.phase == "done", "⑤ 已经写过 done"
    assert record.terminal is not None, "done 记录里必须带终态凭据（不是 None）"
    assert record.terminal.code == "crash_before_resume"
    assert record.terminal.audit_written is True
    assert coord.latch is not None and coord.latch.reason == "recovery_write_failed"

    # 第二次恢复（这次删得掉）：**不得**再追加一条终态，处理完就收干净
    store.delete = original_delete
    coord2 = make_coordinator(config_dir=config_dir, workspace_root=workspace, phases=store)
    report2 = coord2.recover()
    assert len(_end_rows(config_dir, "r-cred")) == 1, "凭据 + audit_written=true 已落盘 → 不重复追加"
    assert report2.replayed == 1 and report2.inferred == 0
    assert not store.exists("r-cred")


def test_a_failed_scan_latches_and_does_not_mark_the_process_recovered(dirs):
    """扫描失败 = 不知道有什么残留：latch + **不**标恢复完成（下次调用真的再扫）。"""
    config_dir, workspace = dirs
    make_phase_record(config_dir, request_id="r-scan", phase="approved")
    store = audit.PhaseStore(config_dir)
    original_scan = store.scan
    calls = {"n": 0}

    def flaky_scan():
        calls["n"] += 1
        if calls["n"] == 1:
            raise audit.PhaseRecordCorrupt("in-flight 目录不可读")
        return original_scan()

    store.scan = flaky_scan
    coord = make_coordinator(config_dir=config_dir, workspace_root=workspace, phases=store)

    report = coord.recover()
    assert "recovery_cleanup_failed" in report.latches
    assert coord.latch is not None and coord.latch.reason == "recovery_cleanup_failed"
    assert audit.PhaseStore(config_dir).exists("r-scan"), "扫都没扫成，记录一条都不许动"
    assert _end_rows(config_dir, "r-scan") == []

    # 没有把「已恢复」提前置真：第二次调用会真的再扫一遍，并把这条记录处理掉
    report2 = coord.recover()
    assert calls["n"] == 2
    assert report2.scanned == 1 and report2.inferred == 1
    assert not audit.PhaseStore(config_dir).exists("r-scan")


# --------------------------------------------------------------------------
# U10：真进程 kill / 真恢复（不注入观察层）
# --------------------------------------------------------------------------


def test_u10_a_real_residual_process_is_terminated_and_the_record_is_swept(dirs):
    """真残留进程：真实 `OpenProcess` 身份比对 → `TerminateProcess` → 记录可删。

    这条用例**不注入**观察层：写一条带真实 pid / 创建时间 / 映像路径的阶段记录，
    让恢复流程自己去观察、自己确认身份一致（4a）、自己把进程杀掉并等它退出。
    上一版只有 `FakeObserver`，等于「观察结论由测试写好」，证不了真内核路径。
    """
    import subprocess
    import sys

    config_dir, workspace = dirs
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        identity = observe.process_identity(child.pid)
        make_phase_record(
            config_dir,
            request_id="r-real",
            phase="launched",
            pid=child.pid,
            creation_time=identity.creation_time,
            image_path=identity.image_path,
            with_sandbox=True,
        )
        coord = make_coordinator(config_dir=config_dir, workspace_root=workspace)
        report = coord.recover()

        assert coord.latch is None, "4a（身份一致 + 终止成功）不该 latch"
        assert report.disposed == 1
        assert not audit.PhaseStore(config_dir).exists("r-real"), "处置已证明完成 → 写 done 并删记录"
        rows = _end_rows(config_dir, "r-real")
        assert len(rows) == 1 and rows[0]["code"] == "crash_during_run"
        assert os.listdir(os.path.join(config_dir, "exec-sandbox")) == []

        # 真进程被终止（不是「假装杀过」）：等它退出，拿真实退出码
        assert child.wait(timeout=20) is not None
        assert child.poll() is not None
    finally:
        if child.poll() is None:  # pragma: no cover - 只有断言失败时才会走到
            child.kill()
            child.wait(timeout=10)
