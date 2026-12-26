# -*- coding: utf-8 -*-
"""执行器（SPEC §4.2 的执行器部分）：U4 / U4b / U5 / 输出洪泛 / 环境消毒 / 启用探针。

全部用例都跑**真实进程**（`python.exe` / `cmd.exe`），零网络、零 mock 的进程边界：
注入只发生在 `job._api()` 的内核调用层，目标代码"到底有没有跑过"永远由真实副作用
（标记文件、psutil 观测到的 pid）来回答。
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import pathlib
import sys
import threading
import time

import psutil
import pytest

from pet import platform_facts
from pet.agent_exec import env, executor, job

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")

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


_BIRTH_UNREADABLE = object()


def _pid_birth(pid: int | None):
    """记录 pid 上**此刻那个进程**的 create_time，当作「是不是同一个进程」的身份锚点。

    必须在它活着的时候调用。`None` = 调用那一刻它就已经不存在（这本身就是「我们的进程
    已退出」的证据）；`_BIRTH_UNREADABLE` = 读不到，只能退化为只凭 pid 号判断。
    """
    if not pid:
        return _BIRTH_UNREADABLE
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError, ValueError):
        return _BIRTH_UNREADABLE


def _assert_process_gone(pid: int, birth, message: str) -> None:
    """断言**那个进程**已经不存在，而不是「那个 pid 号不存在」。

    pid 号不能当身份：Windows 会回收并复用 pid，同一个号上可能已经是别人的进程，
    「看着像孤儿」的偶发就是这么来的（取证见
    `.scratch/harness-audit-fix-20261127-171434/fd-leak/FINDINGS.md`）。
    """
    if not psutil.pid_exists(pid):
        return
    if birth is None:
        return  # 记锚点的时刻它就已经不在了
    if birth is _BIRTH_UNREADABLE:
        pytest.fail(f"{message}：pid={pid} 仍存在，且建进程时没读到 create_time，无法区分身份")
    try:
        current = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return  # 同一瞬间就已经打不开：这个 pid 上不是我们的进程
    except (psutil.Error, OSError) as exc:
        pytest.fail(f"{message}：pid={pid} 仍存在，读不到当前 create_time（{exc!r}），不能排除是我们")
    assert current != birth, (
        f"{message}：pid={pid} 仍是我们的进程"
        f"（记录的 create_time={birth!r}，当前 create_time={current!r}）"
    )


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
    observed = _CapturedProcess()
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
            patched_api("WaitForSingleObject", record_wait), \
            patched_api("CreateProcessW", _capture_created_pid(observed)):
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
    _assert_process_gone(observed.pid, observed.birth, "挂起的那个进程必须真的没了")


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


def test_wait_publication_and_release_are_one_critical_section(harness, monkeypatch):
    """发布窗口：第二个调用者进场时终态必须**已经**发布。

    这条用例把缝放大到确定可见：第一个结算线程在「跑完 `_run` 之后的第一次锁释放」
    处停住——把「放行下一个 owner」与「发布结果」拆成两个临界区时，那正是缝的位置，
    第二个调用者在那里会抢到 owner 再跑一遍收尾（`_observe` 两次、两份终态、读线程
    翻倍，实测 `observe_calls=2` / `same_outcome=false` / `readers=4`）。发布与放行
    在同一个临界区里完成时，第二个调用者只能拿到同一份终态。
    """
    script = harness.script("publish.py", SLOW_HALF_SECOND)
    handle = executor.start(harness.spec("wait-publish", (sys.executable, str(script))))
    harness.track(handle.pid)

    observe_calls: list[int] = []
    armed_by: list[threading.Thread] = []
    paused = threading.Event()
    paused_once = threading.Event()
    release = threading.Event()
    inner = handle._lock

    class _PausingLock:
        """真实锁 + 「结算线程第一次释放」处的一次性闸门（用例自身的同步设施）。"""

        def __enter__(self):
            inner.acquire()
            return self

        def __exit__(self, *exc_info):
            inner.release()
            if armed_by and threading.current_thread() is armed_by[0] and not paused_once.is_set():
                paused_once.set()
                paused.set()
                release.wait(30)  # 超时也不许把产品代码带进异常路径
            return False

    real_observe = handle._observe
    real_run = handle._run

    def counting_observe():
        observe_calls.append(1)
        return real_observe()

    def arming_run():
        try:
            return real_run()
        finally:
            armed_by.append(threading.current_thread())

    monkeypatch.setattr(handle, "_observe", counting_observe)
    monkeypatch.setattr(handle, "_run", arming_run)
    monkeypatch.setattr(handle, "_lock", _PausingLock())

    results: list[executor.ExecutionOutcome] = []
    waiter = threading.Thread(target=lambda: results.append(handle.wait()), daemon=True)
    waiter.start()
    try:
        assert paused.wait(30), "第一个调用者没有走到发布点"
        second = handle.wait()  # 就在缝里进场
    finally:
        release.set()
        waiter.join(30)

    assert not waiter.is_alive()
    assert len(observe_calls) == 1, "收尾观测只许跑一次（第二个调用者不许重复收尾）"
    assert len(results) == 1
    assert second is results[0], "两个调用者必须拿到同一份终态"
    assert len(handle._readers) == 2, "读线程不许翻倍"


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


def test_enablement_probe_passes_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(executor.job_module, "token_is_elevated", lambda: False)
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


def test_probe_failure_disables_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(executor.job_module, "token_is_elevated", lambda: False)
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
def test_probe_ignores_hkcu_autorun(tmp_path, monkeypatch):
    """AutoRun 夹具：不带 `/d` 的 `cmd /c exit 0` 会执行 AutoRun，探针的 `/d` 不许执行。

    两半都必须成立，否则用例是空转：控制组（不带 `/d`）**必须**触发 AutoRun，
    探针组（带 `/d`）**必须**不触发。

    R6 全量实测的假红与修法（2026-11-11）：`AutoRun` 是**进程级全局**开关，置着它
    期间任何 `cmd.exe` 都会触发；全量里别处起的 `cmd`（残留子进程 / 后台线程）也会
    写那个 marker，于是「marker 存在」被误判成「探针没带 `/d`」（本机实测：单跑
    3/3 绿、本文件 60 绿、全量里 1 红）。现在 AutoRun 把触发它的 `%CMDCMDLINE%`
    写进 marker，判据从「marker 在不在」换成「有没有一条**长得像本用例这组**的命令
    行（`/c exit 0`）」：外来 cmd 跑的是别的东西，冒充不了；而 `/d` 一旦从
    `PROBE_ARGV_TAIL` 里被删掉，探针自己就会触发 AutoRun 并写下同形状的一条，
    这里当场红（已用变异验证：删掉 `/d` 后复用控制组那条 argv，本用例转红）。
    """
    import winreg

    monkeypatch.setattr(executor.job_module, "token_is_elevated", lambda: False)
    probe_shape = "/c exit 0"
    config_dir = str(tmp_path / "config")
    marker = tmp_path / "autorun-fired.txt"
    command = f'echo %CMDCMDLINE%>> "{marker}"'
    key_path = r"Software\Microsoft\Command Processor"

    def recorded_lines() -> list[str]:
        if not marker.exists():
            return []
        # `%CMDCMDLINE%` 会把带空格的参数连同引号一起抄下来（实测
        # `...\cmd.exe /c "exit 0"`），所以比较前统一去掉引号。
        return [
            line.replace('"', "")
            for line in marker.read_text(encoding="utf-8", errors="replace").splitlines()
        ]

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
        recorded = recorded_lines()
        assert any(probe_shape in line for line in recorded), (
            f"AutoRun 没有记到控制组那条命令行，夹具本身失效：{recorded!r}")
        marker.unlink()

        # 探针组：`/d` 关掉 AutoRun。
        result = executor.check_enablement(config_dir)
        assert result.enabled is True, result.detail
        offenders = [line for line in recorded_lines() if probe_shape in line]
        assert not offenders, f"探针被执行了 AutoRun 里的命令（/d 失效）：{offenders}"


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


def test_decode_legitimate_replacement_character_is_text():
    """合法的 `U+FFFD`（`EF BF BD`）是正常文本，不是解码错误（分母/计数的口径）。"""
    raw = "\ufffd".encode() * 10
    decoded = executor.decode_stream(raw)
    assert decoded.binary is False, "合法 U+FFFD 不许被算成不可解码字节"
    assert decoded.text == "\ufffd" * 10


def test_decode_ratio_uses_raw_byte_denominator_not_decoded_chars():
    """§2.7.2 的分母是**原始字节数**：`中`×10 + 10 个非法字节 = 10/40 = 25% ≤ 30%。"""
    raw = "中".encode() * 10 + b"\xff" * 10
    decoded = executor.decode_stream(raw)
    assert decoded.binary is False, "按解码后字符数算会把 25% 误读成 50%"
    assert "中" in decoded.text
    assert "\ufffd" in decoded.text


def test_decode_over_ratio_is_binary():
    good = "中".encode() * 6  # 18 字节合法
    assert executor.decode_stream(good + b"\xff" * 7).binary is False, "7/25 = 28% 未过线"
    assert executor.decode_stream(good + b"\xff" * 8).binary is True, "8/26 = 30.8% 过线"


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


# --------------------------------------------------------------------------
# H1：CreateProcessW 成功之后就没有「尽力而为」了——每条异常路径都必须证明进程退出
# --------------------------------------------------------------------------


class _CapturedProcess:
    """`CreateProcessW` 真正建出来的那条进程：pid + 建出那一刻的 create_time（身份锚点）。"""

    def __init__(self) -> None:
        self.pid: int | None = None
        self.birth: object = _BIRTH_UNREADABLE


def _capture_created_pid(observed: _CapturedProcess):
    """包一层 `CreateProcessW`，把真正建出来的 pid 与它的 create_time 记下来（用来在用例外观测存活）。"""
    api = job._api()
    real_create = api.CreateProcessW

    def capture(*args):
        result = real_create(*args)
        if result:
            observed.pid = int(args[-1]._obj.dwProcessId)
            # 进程此刻一定还活着（挂起中、尚未被终止），是记身份锚点的唯一可靠时机。
            observed.birth = _pid_birth(observed.pid)
        return result

    return capture


def test_h1_fd_takeover_failure_terminates_the_created_process(harness, monkeypatch):
    """`open_osfhandle` 失败时不许只关句柄：挂起进程必须被终止并证明退出。

    证据链：`CreateProcessW` 真的建出了进程（pid 有值）→ 结果报 `failed_to_start/spawn`
    且 `job_clean` → 那个进程（不是那个 pid 号）必须真的不存在（关 Job 此时无效：还没 Assign）。
    """
    observed = _CapturedProcess()
    dead_script = harness.script("h1.py", SLEEPY)
    spec = harness.spec("h1-fd", (sys.executable, str(dead_script)))

    def broken_read_fd(handle):
        raise job.JobError("spawn", "injected open_osfhandle failure")

    monkeypatch.setattr(job, "_read_fd", broken_read_fd)
    with patched_api("CreateProcessW", _capture_created_pid(observed)):
        handle = executor.start(spec)
        outcome = handle.wait()

    assert observed.pid, "用例前提：CreateProcessW 必须真的建出了进程"
    assert (outcome.status, outcome.code) == ("failed_to_start", "spawn")
    assert outcome.job_clean is True, "终止 + 等待都成功才允许报干净"
    _assert_process_gone(observed.pid, observed.birth, "挂起进程不许留成孤儿")


def test_h1_second_fd_failure_closes_the_first_through_the_crt_only(harness, monkeypatch):
    """第二个 fd 接管失败：已转交 CRT 的第一个 fd 不许再被 `CloseHandle` 释放一遍。"""
    observed = _CapturedProcess()
    captured: dict[str, tuple[int, int]] = {}
    closed_handles: list[int] = []
    dead_script = harness.script("h1b.py", SLEEPY)
    spec = harness.spec("h1-fd2", (sys.executable, str(dead_script)))
    api = job._api()
    real_read_fd = job._read_fd
    real_close = api.CloseHandle

    def flaky_read_fd(handle):
        if "first" not in captured:
            fd = real_read_fd(handle)
            captured["first"] = (int(handle), fd)
            return fd
        raise job.JobError("spawn", "injected second fd failure")

    def record_close(handle):
        closed_handles.append(_handle_int(handle))
        return real_close(handle)

    monkeypatch.setattr(job, "_read_fd", flaky_read_fd)
    with patched_api("CreateProcessW", _capture_created_pid(observed)), \
            patched_api("CloseHandle", record_close):
        handle = executor.start(spec)
        outcome = handle.wait()

    raw_first, fd_first = captured["first"]
    assert (outcome.status, outcome.code) == ("failed_to_start", "spawn")
    _assert_process_gone(observed.pid, observed.birth, "挂起进程必须真的没了")
    assert raw_first not in closed_handles, "已转交 CRT 的句柄不许再被 CloseHandle（双重释放）"
    with pytest.raises(OSError):
        os.fstat(fd_first)  # fd 本身已经被收掉，且只收了一次


def test_h1_terminate_failure_after_spawn_is_cleanup_failed_not_clean(harness, monkeypatch):
    """fd 接管失败 + 终止验证也失败：终态必须是 `cleanup_failed/terminate_failed`。"""
    observed = _CapturedProcess()
    dead_script = harness.script("h1c.py", SLEEPY)
    spec = harness.spec("h1-fd3", (sys.executable, str(dead_script)))

    def broken_read_fd(handle):
        raise job.JobError("spawn", "injected open_osfhandle failure")

    monkeypatch.setattr(job, "_read_fd", broken_read_fd)
    with patched_api("CreateProcessW", _capture_created_pid(observed)), \
            patched_api("TerminateProcess", lambda *args: 0):
        handle = executor.start(spec)
        outcome = handle.wait()

    try:
        assert (outcome.status, outcome.code) == ("cleanup_failed", "terminate_failed")
        assert outcome.job_clean is False, "证明不了退出就不许报干净"
        assert outcome.original_status == "failed_to_start"
        assert outcome.original_code == "spawn"
        # 反向断言：既然我们没能证明它退出，它此刻就应该真的还活着（用例自己负责收尾）。
        assert psutil.pid_exists(observed.pid)
    finally:
        _kill(observed.pid)


# --------------------------------------------------------------------------
# H2：读线程建不起来 / 起不来时，已 Resume 的进程必须有清理与终态
# --------------------------------------------------------------------------


@pytest.mark.parametrize("fail_at", [1, 2], ids=["first-thread", "second-thread"])
def test_h2_reader_start_failure_settles_instead_of_raising(harness, monkeypatch, fail_at):
    """`start()` 抛异常 → `wait()` 必须返回终态（不是抛出去），且进程真的没了。"""
    calls = {"started": 0}
    real_start = executor._StreamReader.start

    def flaky_start(self):
        calls["started"] += 1
        if calls["started"] == fail_at:
            raise RuntimeError("injected thread start failure")
        return real_start(self)

    monkeypatch.setattr(executor._StreamReader, "start", flaky_start)
    script = harness.script("h2.py", SLEEPY)
    handle = executor.start(harness.spec("h2-reader", (sys.executable, str(script)), timeout_s=30))
    harness.track(handle.pid)
    outcome = handle.wait()  # 不许抛

    assert (outcome.status, outcome.code) == ("result_unknown", "internal_error")
    assert "injected thread start failure" in outcome.detail
    assert outcome.job_clean is True, "清理本身成功时必须报干净"
    assert handle.phase == "finished"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid)), "已 Resume 的进程必须被杀掉"


def test_h2_second_order_failure_still_yields_a_terminal_outcome(harness, monkeypatch):
    """收尾链自己崩掉（二次故障）：交出终态，**并且由执行器自己把资源收干净**。

    这个用例不再自己 `_kill` 兜底：只记一个终态是不够的——崩在半路的收尾会把进程、
    Job 句柄与读线程原样留下（实测 `job_open=true` / `readers_alive=2`）。
    修复后 `wait()` 的兜底会再跑一遍尽力清理，所以这里断言「进程死、Job 关、
    读线程退」三件事都由执行器完成。
    """
    def exploding_finish(self, stop, *, root_exited, detail=""):
        raise RuntimeError("injected finish chain failure")

    monkeypatch.setattr(executor.ExecutionHandle, "_finish", exploding_finish)
    script = harness.script("h2b.py", SLEEPY)
    handle = executor.start(harness.spec("h2-second-order", (sys.executable, str(script)), timeout_s=0.3))
    harness.track(handle.pid)
    outcome = handle.wait()

    assert (outcome.status, outcome.code) == ("result_unknown", "internal_error")
    assert "injected finish chain failure" in outcome.detail
    assert handle.phase == "finished"
    assert outcome.job_clean is True, "兜底清理成功时就是干净，不许为了保守写 False"
    assert handle._job._handle is None, "Job 句柄必须由兜底清理关掉"
    assert not any(reader.is_alive() for reader in handle._readers), "读线程必须已退出"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid)), "兜底清理必须杀掉进程"


def test_h2_second_order_failure_reports_cleanup_failed_when_cleanup_also_fails(harness, monkeypatch):
    """兜底清理也失败时：如实落 `cleanup_failed`（原原因进 `original_*`），不许写干净。"""
    def exploding_finish(self, stop, *, root_exited, detail=""):
        raise RuntimeError("injected finish chain failure")

    def exploding_readers(self, drain_budget=executor.READER_JOIN_LIMIT_S):
        raise OSError("injected reader stop failure")

    monkeypatch.setattr(executor.ExecutionHandle, "_finish", exploding_finish)
    monkeypatch.setattr(executor.ExecutionHandle, "_stop_readers", exploding_readers)
    script = harness.script("h2c.py", SLEEPY)
    handle = executor.start(harness.spec("h2-cleanup-also-fails", (sys.executable, str(script)), timeout_s=0.3))
    harness.track(handle.pid)
    outcome = handle.wait()

    assert (outcome.status, outcome.code) == ("cleanup_failed", "wait_failed")
    assert outcome.original_status == "result_unknown"
    assert outcome.original_code == "internal_error"
    assert outcome.job_clean is False
    assert handle._job._handle is None, "即便报 cleanup_failed，Job 句柄的关闭路径也必须走到"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid)), "终止路径仍然必须生效"


# --------------------------------------------------------------------------
# 收尾链的每一步都独立兜异常：内核层异常不许让释放路径被跳过
# --------------------------------------------------------------------------


def _raise_os_error(*args, **kwargs):
    raise OSError("injected cleanup exception")


@pytest.mark.parametrize(
    ("target", "expected_code"),
    [
        ("terminate", "terminate_failed"),
        ("_wait_job_empty", "wait_failed"),
        ("_stop_readers", "wait_failed"),
    ],
    ids=["terminate", "wait-job-empty", "stop-readers"],
)
def test_cleanup_step_exception_never_leaves_live_resources(harness, monkeypatch, target, expected_code):
    """`TerminateJobObject` / `_wait_job_empty` / `_stop_readers` 抛异常时的收尾不变式。

    修复前只兜 `JobError`，注入的 `OSError` 会穿透整条链：Job 不关、进程句柄不关、
    读线程收不到停信号（探针：`job_open=true`、`readers_alive=2`、根进程存活）。
    这里逐条断言三件事：结算返回值有（不抛）、Job 句柄已关、进程与读线程都没了。
    """
    monkeypatch.setattr(job, "CLEANUP_LIMIT_S", 0.2)
    script = harness.script(f"cleanup_{target.strip('_')}.py", SLEEPY)
    handle = executor.start(
        harness.spec(f"cleanup-step-{target.strip('_')}", (sys.executable, str(script)), timeout_s=30)
    )
    harness.track(handle.pid)
    owner = handle._job if target == "terminate" else handle
    monkeypatch.setattr(owner, target, _raise_os_error)

    started = time.monotonic()
    handle.cancel()
    outcome = handle.wait()
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"清理异常也不许把结算挂死，实测 {elapsed:.1f}s"
    assert (outcome.status, outcome.code) == ("cleanup_failed", expected_code)
    assert outcome.job_clean is False, "清理步骤自己抛了，不许宣布干净"
    assert handle.phase == "finished"
    assert handle._job._handle is None, "Job 句柄的关闭路径不许被跳过的步骤吃掉"
    assert not any(reader.is_alive() for reader in handle._readers), "读线程必须收到停信号并退出"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid)), "Job 关闭后的 KILL_ON_JOB_CLOSE 必须杀到成员"


# --------------------------------------------------------------------------
# 采集步骤抛错不许截断释放路径（第三轮复核 H1）
# --------------------------------------------------------------------------

_SYNCHRONIZE = 0x00100000


def _open_observer(pid: int) -> int:
    """开一个**独立的**观察句柄（`SYNCHRONIZE`），用来判断进程是否真的退出了。

    不复用执行器自己的进程句柄：那一个正是被测对象，关没关成不能用它自己来作证。
    """
    api = job._api()
    api.OpenProcess.restype = ctypes.c_void_p
    api.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    handle = api.OpenProcess(_SYNCHRONIZE, False, int(pid))
    assert handle, f"OpenProcess({pid}) 失败（GetLastError={ctypes.get_last_error()}）"
    return int(handle)


def _observer_says_exited(observer: int, timeout_ms: int) -> bool:
    return job._api().WaitForSingleObject(ctypes.c_void_p(observer), timeout_ms) == job.WAIT_OBJECT_0


def test_collect_streams_failure_never_truncates_the_release_path(harness, monkeypatch):
    """采集持续抛错 + `TerminateJobObject` 抛错叠加：Job 与进程句柄仍然必须关闭。

    修复前 `_collect_streams` 是 `finally` 的**第一行**：它一抛就跳过 `job.close()` 与
    `process.close()`，兜底 `_settle_after_crash` 又走同一条链撞同一个点（三次尝试同点
    失败），于是 Job 句柄泄漏、根进程照活着（探针：`job_open=true` / `process_open=true` /
    `root_wait=258`）。进程是否退出用**独立观察句柄**判，不看被测对象自己的记账。
    """
    monkeypatch.setattr(job, "CLEANUP_LIMIT_S", 0.05)
    script = harness.script("collect_fail.py", SLEEPY)
    handle = executor.start(harness.spec("collect-fail", (sys.executable, str(script)), timeout_s=30))
    harness.track(handle.pid)
    observer = _open_observer(handle.pid)

    def exploding_collection(*args, **kwargs):
        raise OSError("injected collection failure")

    try:
        with patched_api("TerminateJobObject", _raise_os_error):
            monkeypatch.setattr(handle, "_collect_streams", exploding_collection)
            handle.cancel()
            outcome = handle.wait()

        assert (outcome.status, outcome.code) == ("cleanup_failed", "terminate_failed")
        assert outcome.job_clean is False
        assert handle.phase == "finished"
        assert handle._job._handle is None, "采集抛错不许吃掉 CloseHandle(job)"
        assert handle._process.process_handle is None, "采集抛错不许吃掉进程句柄的关闭"
        assert handle._process._closed is True, "全部关完之后才许置位"
        assert _observer_says_exited(observer, 5000), "Job 关闭后的 KILL_ON_JOB_CLOSE 必须杀到根进程"
        assert "读采集缓冲失败" in outcome.detail and "TerminateJobObject 失败" in outcome.detail
    finally:
        job._api().CloseHandle(ctypes.c_void_p(observer))


def test_crashed_fallback_still_closes_handles_through_the_shortest_path(harness, monkeypatch):
    """兜底清理与首次清理撞同一故障点：只关句柄的最短路径仍要独立再试一次。

    把 `_cleanup` 整个换成一抛就崩，兜底不可能靠它清理；句柄处置只能靠独立的最短路径。
    修复前这条路径不存在：终态有了，Job 句柄与进程句柄都还开着。
    """
    def exploding_cleanup(self, stop, *, root_exited):
        raise OSError("injected cleanup chain failure")

    monkeypatch.setattr(executor.ExecutionHandle, "_cleanup", exploding_cleanup)
    script = harness.script("crash_fallback.py", SLEEPY)
    handle = executor.start(harness.spec("crash-fallback", (sys.executable, str(script)), timeout_s=0.3))
    harness.track(handle.pid)
    observer = _open_observer(handle.pid)
    try:
        handle.cancel()
        outcome = handle.wait()

        assert (outcome.status, outcome.code) == ("result_unknown", "internal_error")
        assert outcome.job_clean is False, "没等清空就只关了句柄，不许宣布干净"
        assert "已用最短路径关闭 Job 与进程句柄" in outcome.detail
        assert handle._job._handle is None, "最短释放路径必须关掉 Job 句柄"
        assert handle._process.process_handle is None, "最短释放路径必须关掉进程句柄"
        assert _observer_says_exited(observer, 5000), "关 Job 后的 KILL_ON_JOB_CLOSE 必须杀到根进程"
    finally:
        job._api().CloseHandle(ctypes.c_void_p(observer))


# --------------------------------------------------------------------------
# H3：TerminateJobObject 失败时清理仍然有界，Job 关闭路径仍然可达
# --------------------------------------------------------------------------


def test_h3_terminate_failure_still_returns_and_closes_the_job(harness, monkeypatch):
    """`TerminateJobObject` 注入失败：结算必须在外部截止内返回，且 Job 句柄被关掉。

    关不掉 Job 的话组内进程会活过整个函数（`KILL_ON_JOB_CLOSE` 是唯一兜底），
    所以这条用例同时断言「Job 关了」与「进程没了」。子进程只睡 20s：这个用例在
    修复前会卡在「关不动被挂起读占用的 fd」上，短寿命让变红时也是有限等待。
    """
    monkeypatch.setattr(job, "CLEANUP_LIMIT_S", 0.3)
    script = harness.script("h3.py", "import time\ntime.sleep(20)\n")
    handle = executor.start(harness.spec("h3-terminate", (sys.executable, str(script)), timeout_s=30))
    harness.track(handle.pid)
    job_object = handle._job
    started = time.monotonic()
    with patched_api("TerminateJobObject", lambda *args: 0):
        handle.cancel()
        outcome = handle.wait()
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"清理失败也不许把结算挂死，实测 {elapsed:.1f}s"
    assert (outcome.status, outcome.code) == ("cleanup_failed", "job_not_empty")
    assert outcome.job_clean is False
    assert job_object._handle is None, "Job 句柄的关闭路径必须仍然可达"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid)), "关 Job 后 KILL_ON_JOB_CLOSE 必须杀到成员"


# --------------------------------------------------------------------------
# M1：输出「达到上限」即触发（不是满额后再去等下一块）
# --------------------------------------------------------------------------


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_m1_output_reaching_the_limit_exactly_is_output_limit(harness, stream):
    """单流写**恰好**上限字节然后阻塞：必须立刻判 `output_limit`，不许拖到超时。"""
    limit = 262_144
    script = harness.script(
        f"exact_limit_{stream}.py",
        f"""import sys, time
sys.{stream}.buffer.write(b'x' * {limit})
sys.{stream}.flush()
time.sleep(60)
""",
    )
    spec = harness.spec(
        f"m1-exact-{stream}", (sys.executable, str(script)), timeout_s=30,
        stdout_limit_bytes=limit, stderr_limit_bytes=limit,
    )
    handle = executor.start(spec)
    harness.track(handle.pid)
    started = time.monotonic()
    outcome = handle.wait()
    elapsed = time.monotonic() - started

    assert (outcome.status, outcome.code) == ("output_limit", "output_limit")
    gathered = outcome.out_bytes if stream == "stdout" else outcome.err_bytes
    assert gathered == limit, f"{stream} 恰好写满上限必须被完整采集（实测 {gathered}）"
    assert outcome.truncated is True
    assert elapsed < 10, f"达到上限必须立刻判，实测 {elapsed:.1f}s"
    assert _wait_until(lambda: not psutil.pid_exists(handle.pid))


def test_m1_output_just_below_the_limit_is_completed(harness):
    """边界对照：上限 - 1 字节不算触限，进程自然退出 → `completed`。"""
    limit = 262_144
    script = harness.script(
        "below_limit.py",
        r"""import sys
sys.stdout.buffer.write(b'x' * 262143)
sys.stderr.buffer.write(b'y' * 262143)
""",
    )
    outcome = executor.execute(
        harness.spec("m1-below", (sys.executable, str(script)),
                     timeout_s=30, stdout_limit_bytes=limit, stderr_limit_bytes=limit)
    )
    assert (outcome.status, outcome.code) == ("completed", "ok")
    assert outcome.out_bytes == limit - 1
    assert outcome.err_bytes == limit - 1
    assert outcome.truncated is False


# --------------------------------------------------------------------------
# M2：单次 Job 查询失败不是清理失败（清理验证要照做）
# --------------------------------------------------------------------------


def test_m2_transient_query_failure_does_not_skip_cleanup_validation(harness):
    api = job._api()
    real_query = api.QueryInformationJobObject
    calls = {"n": 0}

    def flaky_query(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            return 0  # 第一次查询瞬时失败，之后恢复
        return real_query(*args)

    script = harness.script("m2.py", "pass\n")
    handle = executor.start(harness.spec("m2-query", (sys.executable, str(script))))
    with patched_api("QueryInformationJobObject", flaky_query):
        outcome = handle.wait()

    assert (outcome.status, outcome.code) == ("result_unknown", "internal_error"), (
        "完成判定证不出来 → result_unknown（不是 cleanup_failed）"
    )
    assert outcome.job_clean is True, "一次瞬时失败不许把清理验证整段跳过"
    assert calls["n"] >= 2, "清理阶段必须继续查询（重试预算 3 次 / 3s）"


def test_m2_persistent_query_failure_is_still_job_query_failed(harness):
    """反向对照：查询一直失败 → 证明不了清空，仍然 `cleanup_failed/job_query_failed`。"""
    script = harness.script("m2b.py", SLEEPY)
    handle = executor.start(harness.spec("m2-persist", (sys.executable, str(script)), timeout_s=0.3))
    harness.track(handle.pid)
    with patched_api("QueryInformationJobObject", lambda *args: 0):
        outcome = handle.wait()
    assert (outcome.status, outcome.code) == ("cleanup_failed", "job_query_failed")
    assert outcome.job_clean is False


# --------------------------------------------------------------------------
# M3：执行时长在进入 cleaning 时冻结，清理时长单列
# --------------------------------------------------------------------------


def test_m3_duration_excludes_cleanup_and_cleanup_is_reported_separately(harness, monkeypatch):
    def slow_empty(self, limit):
        time.sleep(0.4)
        return True

    monkeypatch.setattr(executor.ExecutionHandle, "_wait_job_empty", slow_empty)
    script = harness.script("m3.py", SLEEPY)
    handle = executor.start(harness.spec("m3-duration", (sys.executable, str(script)), timeout_s=0.15))
    harness.track(handle.pid)
    outcome = handle.wait()

    assert (outcome.status, outcome.code) == ("timeout", "timeout")
    assert outcome.duration_ms < 400, (
        f"执行时长必须停在进 cleaning 那一刻（超时 150ms，实测 {outcome.duration_ms}ms）"
    )
    assert outcome.cleanup_ms >= 350, f"清理时长必须单列（实测 {outcome.cleanup_ms}ms）"



# --------------------------------------------------------------------------
# 接缝（LaunchHooks）的防误用：Resume 恰好一次、Resume 之后不算「未执行」
# --------------------------------------------------------------------------


def test_commit_hook_resumes_exactly_once_and_the_proxy_dies_with_the_callback(harness):
    """接缝拿到的不是裸 `process.resume`：第二次调用、回调之外调用都必须炸。

    裸方法交出去的后果是内核事实层面的误用（挂起计数被多减一次）而不是一个 Python
    异常，所以这条守卫必须是代码而不是注释。
    """
    from pet.agent_exec.executor import LaunchAbort, LaunchHooks

    marker = harness.scratch / "resume-once.marker"
    script = harness.script("resume_once.py", MARKER)
    spec = harness.spec("r-resume-once", (sys.executable, str(script), str(marker)))
    stash: list = []
    second_call: list = []

    def commit(pid, resume):
        resume()
        try:
            resume()
        except LaunchAbort as exc:
            second_call.append(str(exc))
        stash.append(resume)

    handle = executor.start(spec, hooks=LaunchHooks(commit=commit))
    harness.track(handle.pid)
    assert handle.outcome is None
    outcome = handle.wait()

    assert outcome.status == "completed", outcome
    assert marker.exists(), "目标代码真的跑过了（这不是「零执行」路径）"
    assert second_call and "二次调用" in second_call[0]
    with pytest.raises(LaunchAbort):
        stash[0]()


def test_exception_after_a_successful_resume_is_not_reported_as_not_executed(harness):
    """Resume 之后抛异常 ≠ 启动失败：按运行期收尾落 `result_unknown`，且清理必须被证明。

    上一版把这种异常和「J4 之前失败」走同一条 `_abort_suspended`：报 `failed_to_start`
    等于对用户宣布「代码没跑」，而 Resume 已经成功。
    """
    from pet.agent_exec.executor import LaunchHooks

    marker = harness.scratch / "resume-then-raise.marker"
    script = harness.script("resume_raise.py", MARKER)
    spec = harness.spec("r-resume-raise", (sys.executable, str(script), str(marker)))

    def commit(pid, resume):
        resume()
        raise RuntimeError("接缝在 Resume 之后崩了")

    handle = executor.start(spec, hooks=LaunchHooks(commit=commit))
    harness.track(handle.pid)
    assert handle.outcome is None, "Resume 成功 → 必须交回可观测句柄，而不是一个 failed_to_start 终态"
    outcome = handle.wait()

    assert (outcome.status, outcome.code) == ("result_unknown", "internal_error"), outcome
    assert outcome.stop == "internal_error"
    assert outcome.job_clean is True, "运行期收尾必须证明清空（不是「不知道」）"
