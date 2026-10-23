# -*- coding: utf-8 -*-
"""执行器（SPEC §4.2 的执行器部分）：U4 / U4b / U5 / 输出洪泛 / 环境消毒 / 启用探针。

全部用例都跑**真实进程**（`python.exe` / `cmd.exe`），零网络、零 mock 的进程边界：
注入只发生在 `job._api()` 的内核调用层，目标代码"到底有没有跑过"永远由真实副作用
（标记文件、psutil 观测到的 pid）来回答。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sys
import threading
import time

import psutil
import pytest

from pet.agent_exec import env, executor, job

pytestmark = pytest.mark.skipif(not job.IS_WINDOWS, reason="执行器依赖 Windows Job Object")

# 子进程脚本一律用 raw string：里面的 `\n` 必须是 Python 源码里的转义，不是换行。
ENV_DUMP = r"""import json, os, pathlib, sys
pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(os.environ), ensure_ascii=False), encoding='utf-8')
"""

MARKER = r"""import pathlib, sys
pathlib.Path(sys.argv[1]).write_text('ran', encoding='utf-8')
"""

FLOOD = r"""import sys
stream = getattr(sys, sys.argv[1])
total = int(sys.argv[2])
chunk = 'x' * 8192
written = 0
while written < total:
    stream.write(chunk)
    written += len(chunk)
stream.flush()
"""

SLEEPY = r"""import time
time.sleep(60)
"""

SLOW_HALF_SECOND = r"""import time
time.sleep(0.5)
"""

STDIN_READ = r"""import sys
sys.stdout.write('stdin_len=%d' % len(sys.stdin.buffer.read()))
"""

SPAWN_THEN_EXIT = r"""import subprocess, sys
subprocess.Popen([sys.executable, sys.argv[2], sys.argv[1]])
"""

SPAWN_THEN_SLEEP = r"""import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[2], sys.argv[1]])
time.sleep(60)
"""

GRANDCHILD = r"""import os, pathlib, sys, time
root = pathlib.Path(sys.argv[1])
(root / 'alive.marker').write_text(str(os.getpid()), encoding='utf-8')
go = root / 'go.marker'
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    if go.exists():
        (root / 'side_effect.marker').write_text('ran', encoding='utf-8')
        break
    time.sleep(0.02)
"""


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


@contextlib.contextmanager
def patched_api(name, replacement):
    api = job._api()
    original = getattr(api, name)
    setattr(api, name, replacement)
    try:
        yield
    finally:
        setattr(api, name, original)


def _handle_int(handle) -> int:
    return int(handle.value) if hasattr(handle, "value") else int(handle)


def _kill(pid: int | None) -> None:
    if not pid:
        return
    try:
        process = psutil.Process(pid)
        process.kill()
        process.wait(timeout=5)
    except (psutil.Error, OSError):
        pass


def _wait_until(predicate, timeout: float = 15.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _script(scratch, name: str, body: str):
    path = scratch / name
    path.write_text(body, encoding="utf-8")
    return path


class Harness:
    """建替身 + 构环境 + 组装 `LaunchSpec`，并在用例结束时清掉替身目录。"""

    def __init__(self, config_dir, scratch):
        self.config_dir = config_dir
        self.scratch = scratch
        self._layouts = []
        self._pids = []

    def spec(self, request_id: str, argv, *, timeout_s: float = 20.0,
             stdout_limit_bytes: int = 256 * 1024, stderr_limit_bytes: int = 256 * 1024,
             trusted_exe_dirs=()) -> executor.LaunchSpec:
        layout = env.sandbox_layout(self.config_dir, request_id)
        env.create_sandbox(layout)
        self._layouts.append(layout)
        built = env.build_environment(
            layout, system_root=job.system_root(), trusted_exe_dirs=trusted_exe_dirs,
        )
        return executor.LaunchSpec(
            request_id=request_id,
            argv=tuple(argv),
            cwd=layout.cwd,
            env=built,
            timeout_s=timeout_s,
            stdout_limit_bytes=stdout_limit_bytes,
            stderr_limit_bytes=stderr_limit_bytes,
            model_body_limit_bytes=min(8192, stdout_limit_bytes),
        )

    def script(self, name: str, body: str):
        return _script(self.scratch, name, body)

    def track(self, pid: int | None) -> None:
        if pid:
            self._pids.append(pid)

    def close(self) -> None:
        for pid in self._pids:
            _kill(pid)
        for layout in self._layouts:
            env.dispose_sandbox(layout)


@pytest.fixture()
def harness(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    built = Harness(str(config_dir), scratch)
    try:
        yield built
    finally:
        built.close()


# --------------------------------------------------------------------------
# 正常路径：完成判定与采集
# --------------------------------------------------------------------------


def test_success_path_reports_completed_with_streams(harness):
    script = harness.script(
        "ok.py",
        r"""import sys
sys.stdout.write('out-line\n')
sys.stderr.write('err-line\n')
""",
    )
    outcome = executor.execute(harness.spec("ok-1", (sys.executable, str(script))))
    assert (outcome.status, outcome.code) == ("completed", "ok")
    assert outcome.exit_code == 0
    assert executor.decode_stream(outcome.stdout).text.strip() == "out-line"
    assert executor.decode_stream(outcome.stderr).text.strip() == "err-line"
    assert outcome.job_clean is True
    assert outcome.truncated is False


def test_non_zero_exit_is_not_completed(harness):
    script = harness.script("exit3.py", "import sys\nsys.exit(3)\n")
    outcome = executor.execute(harness.spec("exit3-1", (sys.executable, str(script))))
    assert (outcome.status, outcome.code) == ("non_zero_exit", "non_zero_exit")
    assert outcome.exit_code == 3


def test_stdin_is_closed_to_nul(harness):
    """stdin = NUL：读 stdin 立刻 EOF，进程不会卡在等输入上（批处理语义）。"""
    script = harness.script("stdin.py", STDIN_READ)
    outcome = executor.execute(harness.spec("stdin-1", (sys.executable, str(script)), timeout_s=20))
    assert outcome.status == "completed"
    assert executor.decode_stream(outcome.stdout).text.strip() == "stdin_len=0"
    assert outcome.duration_ms < 15_000


def test_launch_spec_refuses_relative_executable_and_cwd(harness):
    with pytest.raises(ValueError):
        executor.LaunchSpec(request_id="x", argv=("python.exe",), cwd=harness.scratch and str(harness.scratch),
                            env={"HOME": "x"}, timeout_s=1)
    with pytest.raises(ValueError):
        executor.LaunchSpec(request_id="x", argv=(sys.executable,), cwd="relative",
                            env={"HOME": "x"}, timeout_s=1)


# --------------------------------------------------------------------------
# U1a 的环境观测（真实子进程侧）
# --------------------------------------------------------------------------


def test_child_environment_is_exactly_the_allowlist(harness, monkeypatch):
    """空环境构造 + 父进程污染注入：哨兵与全部禁止项一个都不许漏进子进程（§2.6.1）。"""
    dump = harness.scratch / "env_dump.json"
    script = harness.script("dump.py", ENV_DUMP)
    polluted = str(harness.scratch / "polluted")
    monkeypatch.setenv("PET_U1A_SENTINEL", polluted)
    monkeypatch.setenv("PYTHONPATH", polluted)
    monkeypatch.setenv("NODE_OPTIONS", f"--require {polluted}")
    monkeypatch.setenv("HTTP_PROXY", polluted)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", polluted)
    monkeypatch.setenv("SSH_AUTH_SOCK", polluted)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", polluted)
    monkeypatch.setenv("UV_INDEX_URL", polluted)
    monkeypatch.setenv("USERPROFILE", polluted)

    outcome = executor.execute(harness.spec("env-1", (sys.executable, str(script), str(dump))))
    assert outcome.status == "completed", outcome.detail
    dumped = json.loads(dump.read_text(encoding="utf-8"))

    assert set(dumped) == set(env.PLATFORM_ENV_KEYS), "子进程环境必须恰好是平台允许列表"
    for key in ("PET_U1A_SENTINEL", "PYTHONPATH", "NODE_OPTIONS", "HTTP_PROXY",
                "AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK", "UV_INDEX_URL"):
        assert key not in dumped, f"{key} 从父进程漏进了子进程"
    assert polluted not in json.dumps(dumped), "父进程的污染值一个都不许出现在子进程环境里"
    for key, value in dumped.items():
        assert not env.is_forbidden_name(key), f"子进程环境里出现禁止项 {key}"

    # GIT_CONFIG_GLOBAL 是唯一例外：执行器主动注入指向替身空文件（§2.6.2 / U1a）。
    layout = env.sandbox_layout(harness.config_dir, "env-1")
    assert os.path.normcase(dumped["GIT_CONFIG_GLOBAL"]) == os.path.normcase(layout.gitconfig_global)
    assert os.path.getsize(dumped["GIT_CONFIG_GLOBAL"]) == 0
    for key, expected in (("HOME", layout.home), ("USERPROFILE", layout.home),
                          ("APPDATA", layout.appdata), ("TEMP", layout.temp)):
        assert os.path.normcase(dumped[key]) == os.path.normcase(expected)
        assert os.path.normcase(dumped[key]) != os.path.normcase(polluted)


def test_child_cwd_is_the_sandbox_cwd(harness):
    dump = harness.scratch / "cwd_dump.json"
    script = harness.script(
        "cwd.py",
        r"""import json, os, pathlib, sys
pathlib.Path(sys.argv[1]).write_text(json.dumps({'cwd': os.getcwd()}), encoding='utf-8')
""",
    )
    outcome = executor.execute(harness.spec("cwd-1", (sys.executable, str(script), str(dump))))
    assert outcome.status == "completed"
    layout = env.sandbox_layout(harness.config_dir, "cwd-1")
    walked = json.loads(dump.read_text(encoding="utf-8"))["cwd"]
    assert os.path.normcase(walked) == os.path.normcase(layout.cwd)


# --------------------------------------------------------------------------
# U4 / U4b：入 Job 失败必须证明挂起进程已退出
# --------------------------------------------------------------------------


def test_u4_assign_failure_runs_nothing_and_proves_the_process_exited(harness):
    """U4：注入 `AssignProcessToJobObject` 返回 0 → 零执行 + 句柄层面证明已退出。"""
    marker = harness.scratch / "u4.marker"
    script = harness.script("u4.py", MARKER)
    resume_calls: list[int] = []
    terminate_calls: list[tuple[int, int]] = []
    wait_calls: list[tuple[int, int]] = []

    api = job._api()
    real_terminate = api.TerminateProcess
    real_wait = api.WaitForSingleObject

    def record_resume(*args):
        resume_calls.append(1)
        return 1

    def record_terminate(handle, code):
        result = real_terminate(handle, code)
        terminate_calls.append((_handle_int(handle), int(result)))
        return result

    def record_wait(handle, milliseconds):
        result = real_wait(handle, milliseconds)
        wait_calls.append((_handle_int(handle), int(result)))
        return result

    with patched_api("AssignProcessToJobObject", lambda *args: 0), \
            patched_api("ResumeThread", record_resume), \
            patched_api("TerminateProcess", record_terminate), \
            patched_api("WaitForSingleObject", record_wait):
        handle = executor.start(harness.spec("u4-1", (sys.executable, str(script), str(marker))))
        harness.track(handle.pid)
        outcome = handle.wait()

    assert resume_calls == [], "入组失败后 ResumeThread 必须一次都没被调用"
    assert not marker.exists(), "入组失败意味着目标代码零执行"
    assert (outcome.status, outcome.code) == ("failed_to_start", "job_assign")
    assert outcome.job_clean is True, "终止 + 等待都成功才允许报 job_assign"

    assert terminate_calls, "J4b 必须调用 TerminateProcess"
    assert terminate_calls[0][1] != 0, "TerminateProcess 必须返回非 0"
    root_handle = terminate_calls[0][0]
    root_waits = [result for tried, result in wait_calls if tried == root_handle]
    assert job.WAIT_OBJECT_0 in root_waits, "必须对该进程句柄等到 WAIT_OBJECT_0（不是查 Job 计数）"
    assert outcome.exit_code is not None, "终止后 GetExitCodeProcess 必须可读"
    assert not psutil.pid_exists(handle.pid), "挂起的那个进程必须真的没了"


def test_u4b_terminate_failure_does_not_fake_a_clean_stop(harness):
    """U4b：`TerminateProcess` 返回 0 → `cleanup_failed/terminate_failed` + 不装干净。"""
    marker = harness.scratch / "u4b.marker"
    script = harness.script("u4b.py", MARKER)
    with patched_api("AssignProcessToJobObject", lambda *args: 0), \
            patched_api("TerminateProcess", lambda *args: 0):
        handle = executor.start(harness.spec("u4b-1", (sys.executable, str(script), str(marker))))
        harness.track(handle.pid)
        outcome = handle.wait()

    assert not marker.exists()
    assert (outcome.status, outcome.code) == ("cleanup_failed", "terminate_failed")
    assert outcome.original_status == "failed_to_start"
    assert outcome.original_code == "job_assign"
    assert outcome.job_clean is False
    # 反向断言：既然我们没能证明它退出，它此刻就应该真的还活着（测试自己负责收尾）。
    assert psutil.pid_exists(handle.pid)


# --------------------------------------------------------------------------
# U5：根退出 ≠ 完成（后代仍在，必须整树清空）
# --------------------------------------------------------------------------


def test_u5_root_exit_with_living_descendant_is_not_completion(harness):
    """U5：根进程退出但后代还活着 → 结算不许返回；取消后整棵树在清理上限内清空。

    观测方式：`wait()` 放到后台线程，等**根句柄确实退出**后再断言 `wait()` 仍未返回。
    「仍未返回」在这里是可证的确定性质（后代存活 ⟹ 管道没有 EOF、Job 里还有进程），
    不是赌时序：错误的实现（根退出即完成）会立刻返回，用例立刻变红。
    """
    root_dir = harness.scratch
    grandchild = harness.script("grandchild.py", GRANDCHILD)
    root = harness.script("spawn_then_exit.py", SPAWN_THEN_EXIT)
    spec = harness.spec("u5-1", (sys.executable, str(root), str(root_dir), str(grandchild)), timeout_s=30)
    handle = executor.start(spec)
    settled: dict[str, object] = {}
    worker = None
    try:
        alive = root_dir / "alive.marker"
        assert _wait_until(alive.exists), "后代必须真的启动（事件驱动，不赌时序）"
        grandchild_pid = int(alive.read_text(encoding="utf-8"))
        harness.track(grandchild_pid)

        # ① 根进程句柄真的退出（这才是「根已退出」的证据）
        assert handle.wait_root(15_000) == job.WAIT_OBJECT_0
        assert handle.active_processes() > 0, "后代必须还在这个 Job 里（否则本用例测不到东西）"

        # ② 结算必须还没返回：三条件里「Job 空 + 管道 EOF」都还不成立
        worker = threading.Thread(target=lambda: settled.setdefault("outcome", handle.wait()), daemon=True)
        worker.start()
        worker.join(1.0)
        assert worker.is_alive(), "根退出不等于完成：还有活后代时结算不许返回"
        assert "outcome" not in settled

        # ③ 取消 → Job 清空、结算返回
        handle.cancel()
        worker.join(30)
        assert not worker.is_alive(), "取消后结算必须在清理上限内返回"
        outcome = settled["outcome"]
        assert (outcome.status, outcome.code) == ("cancelled", "cancelled_running")
        assert outcome.job_clean is True

        # ④ 后代从未被放行，也没有产生副作用；pid 已消失
        assert not (root_dir / "go.marker").exists()
        assert not (root_dir / "side_effect.marker").exists()
        assert _wait_until(lambda: not psutil.pid_exists(grandchild_pid))
    finally:
        handle.cancel()
        if worker is not None:
            worker.join(30)
        _kill(handle.pid)


def test_timeout_clears_the_whole_tree(harness):
    """超时停止时整棵树（含孙进程）必须清空，且过程用根句柄退出作为证据。"""
    root_dir = harness.scratch
    grandchild = harness.script("grandchild2.py", GRANDCHILD)
    root = harness.script("spawn_then_sleep.py", SPAWN_THEN_SLEEP)
    candidate = harness.spec(
        "u5-timeout", (sys.executable, str(root), str(root_dir), str(grandchild)),
        timeout_s=1.5,
    )
    started = time.monotonic()
    handle = executor.start(candidate)
    harness.track(handle.pid)
    alive = root_dir / "alive.marker"
    try:
        assert _wait_until(alive.exists), "后代必须真的启动"
        grandchild_pid = int(alive.read_text(encoding="utf-8"))
        harness.track(grandchild_pid)
        outcome = handle.wait()
        elapsed = time.monotonic() - started
    finally:
        _kill(handle.pid)

    assert (outcome.status, outcome.code) == ("timeout", "timeout")
    assert elapsed < 12, f"超时后必须立刻杀，实测 {elapsed:.1f}s"
    assert outcome.job_clean is True
    # 整树清空：根与孙进程的 pid 都不在了（句柄已在收尾里关闭，故用 pid 观测）
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid))
    assert _wait_until(lambda: not psutil.pid_exists(grandchild_pid))
    # 后代从未被放行
    assert not (root_dir / "go.marker").exists()
    assert not (root_dir / "side_effect.marker").exists()


def test_cancel_while_running_reports_cancelled(harness):
    script = harness.script("sleepy.py", SLEEPY)
    handle = executor.start(harness.spec("cancel-1", (sys.executable, str(script)), timeout_s=30))
    harness.track(handle.pid)
    assert _wait_until(lambda: handle.active_processes() == 1)
    handle.cancel()
    outcome = handle.wait()
    assert (outcome.status, outcome.code) == ("cancelled", "cancelled_running")
    assert outcome.job_clean is True
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid))


# --------------------------------------------------------------------------
# 超时与输出洪泛
# --------------------------------------------------------------------------


def test_timeout_kills_the_whole_tree(harness):
    script = harness.script("sleepy2.py", SLEEPY)
    started = time.monotonic()
    handle = executor.start(harness.spec("timeout-1", (sys.executable, str(script)), timeout_s=1.0))
    harness.track(handle.pid)
    outcome = handle.wait()
    elapsed = time.monotonic() - started
    assert (outcome.status, outcome.code) == ("timeout", "timeout")
    assert elapsed < 10, f"超时后必须立刻杀，实测 {elapsed:.1f}s"
    assert outcome.job_clean is True
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid))


def test_output_flood_is_cut_at_the_limit_and_kills_the_process(harness):
    """子进程狂写 stdout：内存有界、到限即杀，不是「停读干等」。"""
    script = harness.script("flood.py", FLOOD)
    limit = 64 * 1024
    handle = executor.start(
        harness.spec("flood-1", (sys.executable, str(script), "stdout", str(8 * 1024 * 1024)),
                     timeout_s=60, stdout_limit_bytes=limit, stderr_limit_bytes=limit)
    )
    harness.track(handle.pid)
    outcome = handle.wait()
    assert (outcome.status, outcome.code) == ("output_limit", "output_limit")
    assert outcome.out_bytes <= limit, "采集缓冲必须有界（不随子进程输出增长）"
    assert outcome.truncated is True
    assert outcome.duration_ms < 30_000, "到限必须立刻终止，不能等超时"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid))


def test_flood_in_stderr_only_keeps_stdout_intact(harness):
    script = harness.script(
        "stderr_flood.py",
        r"""import sys
sys.stdout.write('stdout-payload\n')
sys.stdout.flush()
for _ in range(2000):
    sys.stderr.write('e' * 8192)
sys.stderr.flush()
""",
    )
    spec = harness.spec("flood-3", (sys.executable, str(script)),
                        timeout_s=60, stdout_limit_bytes=64 * 1024, stderr_limit_bytes=64 * 1024)
    outcome = executor.execute(spec)
    assert (outcome.status, outcome.code) == ("output_limit", "output_limit")
    assert executor.decode_stream(outcome.stdout).text.strip() == "stdout-payload"
    assert outcome.out_bytes < 1024


# --------------------------------------------------------------------------
# 清理失败：三种「证明不了干净」各自落明确状态
# --------------------------------------------------------------------------


def _fake_query_active(active: int):
    """让 `ActiveProcesses` 恒为 `active`（模拟清不干净 / 查询坏掉）。"""
    accounting = job._JOBOBJECT_BASIC_ACCOUNTING_INFORMATION

    def fake(handle, info_class, buffer, length, returned):
        if info_class == job.JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION:
            info = buffer._obj if hasattr(buffer, "_obj") else None
            if info is None:  # pragma: no cover - ctypes 传入的是指针
                return 0
            info.ActiveProcesses = active
            return 1
        return 0

    return fake


def test_cleanup_not_empty_is_reported_with_original_reason(harness, monkeypatch):
    """J11：清不干净 → `cleanup_failed/job_not_empty`，原停止原因进 `original_*`。"""
    monkeypatch.setattr(job, "CLEANUP_LIMIT_S", 0.2)
    script = harness.script("sleepy3.py", SLEEPY)
    handle = executor.start(harness.spec("cleanup-1", (sys.executable, str(script)), timeout_s=0.5))
    harness.track(handle.pid)
    with patched_api("QueryInformationJobObject", _fake_query_active(1)):
        outcome = handle.wait()
    assert (outcome.status, outcome.code) == ("cleanup_failed", "job_not_empty")
    assert outcome.original_status == "timeout"
    assert outcome.original_code == "timeout"
    assert outcome.job_clean is False
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid)), "杀进程本身仍必须生效"


def test_job_query_failure_is_cleanup_failed_not_empty(harness):
    """§2.4.2：查询失败不许当成 `ActiveProcesses == 0`。"""
    script = harness.script("ok2.py", "pass\n")
    handle = executor.start(harness.spec("cleanup-2", (sys.executable, str(script))))
    with patched_api("QueryInformationJobObject", lambda *args: 0):
        outcome = handle.wait()
    assert (outcome.status, outcome.code) == ("cleanup_failed", "job_query_failed")
    assert outcome.job_clean is False


def test_query_failing_only_during_cleanup_is_cleanup_failed(harness):
    """清理期的查询失败必须落 `cleanup_failed/job_query_failed`，不许异常穿透 `wait()`。"""
    script = harness.script("sleepy4.py", SLEEPY)
    handle = executor.start(harness.spec("cleanup-4", (sys.executable, str(script)), timeout_s=0.4))
    harness.track(handle.pid)
    state = {"terminated": False}
    api = job._api()
    real_terminate = api.TerminateJobObject
    real_query = api.QueryInformationJobObject

    def terminate(handle_, code):
        state["terminated"] = True
        return real_terminate(handle_, code)

    def query(*args):
        if state["terminated"]:
            return 0  # 只在清理期坏掉（运行期查询是好的，所以走得到清理）
        return real_query(*args)

    with patched_api("TerminateJobObject", terminate), patched_api("QueryInformationJobObject", query):
        outcome = handle.wait()

    assert (outcome.status, outcome.code) == ("cleanup_failed", "job_query_failed")
    assert outcome.original_status == "timeout"
    assert outcome.job_clean is False
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid))


def test_wait_is_single_flight(harness, monkeypatch):
    """两个线程同时 `wait()` 只跑一遍收尾（重复收尾会把终态算两遍、重复关句柄）。"""
    calls: list[int] = []
    real_run = executor.ExecutionHandle._run

    def counting_run(self):
        calls.append(1)
        return real_run(self)

    monkeypatch.setattr(executor.ExecutionHandle, "_run", counting_run)
    script = harness.script("slow.py", SLOW_HALF_SECOND)
    handle = executor.start(harness.spec("wait-1", (sys.executable, str(script))))
    results: list[object] = []
    threads = [
        threading.Thread(target=lambda: results.append(handle.wait()), daemon=True)
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(results) == 2
    assert calls == [1], "收尾只许跑一次"
    assert results[0] is results[1], "两个调用者必须拿到同一份终态"
    assert results[0].status == "completed"


def test_job_close_failure_is_cleanup_failed(harness):
    """J12：`CloseHandle(job)` 失败 → `cleanup_failed/job_close_failed`。"""
    script = harness.script("ok3.py", "pass\n")
    spec = harness.spec("cleanup-3", (sys.executable, str(script)))
    recorded: dict[str, int] = {}
    api = job._api()
    real_set = api.SetInformationJobObject
    real_close = api.CloseHandle

    def record_set(handle, *rest):
        recorded["job"] = _handle_int(handle)
        return real_set(handle, *rest)

    def close_that_fails_for_the_job(handle):
        if _handle_int(handle) == recorded.get("job"):
            return 0
        return real_close(handle)

    with patched_api("SetInformationJobObject", record_set), \
            patched_api("CloseHandle", close_that_fails_for_the_job):
        outcome = executor.execute(spec)
    assert (outcome.status, outcome.code) == ("cleanup_failed", "job_close_failed")
    assert outcome.original_status == "completed"
    assert outcome.job_clean is False


# --------------------------------------------------------------------------
# 启动期失败：逐条 code，零执行
# --------------------------------------------------------------------------


def test_missing_executable_is_spawn_failure(harness):
    spec = harness.spec("spawn-1", (str(harness.scratch / "no-such.exe"),))
    handle = executor.start(spec)
    outcome = handle.wait()
    assert (outcome.status, outcome.code) == ("failed_to_start", "spawn")
    assert handle.phase == "finished"
    assert outcome.job_clean is True


def test_job_create_failure_is_reported_without_running_anything(harness):
    marker = harness.scratch / "jobcreate.marker"
    script = harness.script("jcreate.py", MARKER)
    spec = harness.spec("jobcreate-1", (sys.executable, str(script), str(marker)))
    with patched_api("CreateJobObjectW", lambda *args: 0):
        outcome = executor.start(spec).wait()
    assert (outcome.status, outcome.code) == ("failed_to_start", "job_create")
    assert not marker.exists()


def test_job_config_failure_is_reported_without_running_anything(harness):
    marker = harness.scratch / "jobconfig.marker"
    script = harness.script("jconfig.py", MARKER)
    spec = harness.spec("jobconfig-1", (sys.executable, str(script), str(marker)))
    with patched_api("SetInformationJobObject", lambda *args: 0):
        outcome = executor.start(spec).wait()
    assert (outcome.status, outcome.code) == ("failed_to_start", "job_config")
    assert not marker.exists()


# --------------------------------------------------------------------------
# 读线程异常：即使退出码 0 也不得判完成（U12b 的执行器半边）
# --------------------------------------------------------------------------


class _ExplodingReader(executor._StreamReader):
    """读线程边界注入：拿到半截输出后抛异常（`os.read` 崩掉的等价形态）。"""

    def run(self) -> None:
        try:
            self.buffer.extend(b"partial-output")
            self.error = OSError("injected read failure")
            self._on_error(self.label, self.error)
        finally:
            self._finished()


def test_reader_error_is_result_unknown_even_with_zero_exit(harness, monkeypatch):
    """§2.7.4：读线程异常 → `result_unknown/internal_error`（输出不完整时不许判成功）。"""
    monkeypatch.setattr(executor, "_StreamReader", _ExplodingReader)
    script = harness.script("ok4.py", "pass\n")
    outcome = executor.execute(harness.spec("reader-1", (sys.executable, str(script))))
    assert (outcome.status, outcome.code) == ("result_unknown", "internal_error")
    assert outcome.ok is False


def test_zero_exit_with_reader_error_is_never_completed():
    """直接钉住判定规则本身（不依赖注入时序）：读线程异常覆盖「退出码 0」。"""
    classify = executor.ExecutionHandle._classify
    assert classify("exited", 0, OSError("boom")) == ("result_unknown", "internal_error")
    assert classify("exited", 0, None) == ("completed", "ok")
    # 「证明不了退出码」同样不许判成功
    assert classify("exited", None, None) == ("result_unknown", "internal_error")


# --------------------------------------------------------------------------
# 启用自检探针（§2.4.1）
# --------------------------------------------------------------------------


def test_enablement_probe_passes_and_cleans_up(tmp_path):
    config_dir = str(tmp_path / "config")
    result = executor.check_enablement(config_dir)
    assert result.enabled is True, result.detail
    assert result.outcome is not None
    assert (result.outcome.status, result.outcome.code) == ("completed", "ok")
    assert result.outcome.exit_code == 0
    assert result.outcome.job_clean is True
    assert result.sandbox_disposed is True
    sandbox_root = os.path.join(config_dir, "exec-sandbox")
    leftovers = os.listdir(sandbox_root) if os.path.isdir(sandbox_root) else []
    assert leftovers == [], f"探针替身必须删干净（残留：{leftovers}）"


def test_probe_uses_cmd_with_disable_autorun_argument(tmp_path):
    """探针命令是 `cmd.exe /d /c exit 0`：`/d` 是硬要求（draft03 R5）。"""
    assert executor.PROBE_ARGV_TAIL == ("/d", "/c", "exit 0")
    config_dir = str(tmp_path / "config")
    spec, layout = executor.probe_spec(config_dir, "probe-shape")
    try:
        assert os.path.basename(spec.argv[0]).lower() == "cmd.exe"
        assert spec.argv[1:] == ("/d", "/c", "exit 0")
        assert spec.timeout_s == executor.PROBE_TIMEOUT_S == 5.0
        assert spec.stdout_limit_bytes == executor.PROBE_OUTPUT_LIMIT_BYTES
        assert os.path.normcase(spec.cwd) == os.path.normcase(layout.cwd)
        assert set(spec.env) == set(env.PLATFORM_ENV_KEYS)
    finally:
        env.dispose_sandbox(layout)


def test_probe_failure_disables_execution(tmp_path):
    config_dir = str(tmp_path / "config")
    with patched_api("SetInformationJobObject", lambda *args: 0):
        result = executor.check_enablement(config_dir)
    assert result.enabled is False
    assert result.code == "job_config"
    assert "启用自检失败" in result.detail


def test_probe_non_zero_exit_disables_execution(tmp_path):
    """探针换成一个必定非 0 退出的命令：结论必须是「不可用」，不许当成功。"""
    config_dir = str(tmp_path / "config")
    original = executor.PROBE_ARGV_TAIL
    try:
        executor.PROBE_ARGV_TAIL = ("/d", "/c", "exit 7")
        result = executor.run_probe(config_dir)
    finally:
        executor.PROBE_ARGV_TAIL = original
    assert result.enabled is False
    assert result.code == "non_zero_exit"
    assert result.outcome.exit_code == 7


@pytest.mark.skipif(sys.platform != "win32", reason="AutoRun 是 Windows 注册表机制")
def test_probe_ignores_hkcu_autorun(tmp_path):
    """AutoRun 夹具：`cmd /c exit 0` 会执行 AutoRun，探针的 `/d` 不许执行。

    两半都必须成立，否则用例是空转：控制组（不带 `/d`）**必须**触发 AutoRun，
    探针组（带 `/d`）**必须**不触发。
    """
    import winreg

    config_dir = str(tmp_path / "config")
    marker = tmp_path / "autorun-fired.txt"
    command = f'echo fired> "{marker}"'
    key_path = r"Software\Microsoft\Command Processor"

    with _auto_run_value(winreg, key_path, command):
        # 控制组：同一个 launcher、同一套环境，只去掉 /d。
        spec, layout = executor.probe_spec(config_dir, "probe-control")
        try:
            control = executor.LaunchSpec(
                request_id=spec.request_id,
                argv=(spec.argv[0], "/c", "exit 0"),
                cwd=spec.cwd,
                env=spec.env,
                timeout_s=spec.timeout_s,
            )
            control_outcome = executor.execute(control)
        finally:
            env.dispose_sandbox(layout)
        assert control_outcome.status == "completed", control_outcome.detail
        assert marker.exists(), "控制组必须触发 AutoRun——否则本用例证明不了任何事"
        marker.unlink()

        # 探针组：`/d` 关掉 AutoRun。
        result = executor.check_enablement(config_dir)
        assert result.enabled is True, result.detail
        assert not marker.exists(), "探针被执行了 AutoRun 里的命令（/d 失效）"


@contextlib.contextmanager
def _auto_run_value(winreg, key_path: str, command: str):
    """临时写入 HKCU 的 `Command Processor\\AutoRun`，退出时逐字还原。"""
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        try:
            previous, previous_type = winreg.QueryValueEx(key, "AutoRun")
        except FileNotFoundError:
            previous, previous_type = None, None
        winreg.SetValueEx(key, "AutoRun", 0, winreg.REG_SZ, command)
    try:
        yield
    finally:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            if previous is None:
                try:
                    winreg.DeleteValue(key, "AutoRun")
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(key, "AutoRun", 0, previous_type, previous)


# --------------------------------------------------------------------------
# 解码（§2.7.2）
# --------------------------------------------------------------------------


def test_decode_plain_text():
    decoded = executor.decode_stream("版本 0.1\n".encode())
    assert decoded.binary is False
    assert decoded.text.startswith("版本")
    assert decoded.total_bytes == len("版本 0.1\n".encode())


def test_decode_nul_bytes_is_binary():
    decoded = executor.decode_stream(b"abc\x00def")
    assert decoded.binary is True
    assert decoded.text == "[binary 7 bytes]"


def test_decode_mostly_undecodable_is_binary():
    decoded = executor.decode_stream(b"\xff" * 100)
    assert decoded.binary is True


def test_decode_sparse_invalid_bytes_keeps_text():
    decoded = executor.decode_stream("hello 世界".encode() + b"\xff!")
    assert decoded.binary is False
    assert "hello 世界" in decoded.text


def test_decode_empty_stream():
    decoded = executor.decode_stream(b"")
    assert (decoded.text, decoded.total_bytes, decoded.binary) == ("", 0, False)


# --------------------------------------------------------------------------
# 包级导入面：执行器不得被 `import pet.agent_exec` 顺带拉进来
# --------------------------------------------------------------------------


def test_package_import_does_not_pull_in_the_executor():
    """执行器模块依赖 Windows 的 ctypes，包级导入必须保持平台无关（阶段三/四装配前提）。"""
    import subprocess

    code = (
        "import sys, pet.agent_exec;"
        "pulled = [name for name in ('job', 'env', 'executor')"
        " if 'pet.agent_exec.' + name in sys.modules];"
        "assert not pulled, pulled;"
        "print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
        cwd=str(pathlib.Path(executor.__file__).resolve().parents[2]),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
