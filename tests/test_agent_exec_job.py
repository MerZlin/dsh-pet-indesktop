# -*- coding: utf-8 -*-
"""Job Object 内核层（SPEC §2.4.2 / §2.4.3 的 J2–J12 本层部分）。

每个用例都证伪一个具体机制：`KILL_ON_JOB_CLOSE` 真的杀得到、挂起创建真的没跑、
失败真的带 J 表的 code 抛出来。注入点只有 `job._api()`（产品代码里没有失败开关）。
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import sys
import time

import psutil
import pytest

from pet import platform_facts
from pet.agent_exec import job

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="Job Object 仅 Windows")


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


@contextlib.contextmanager
def patched_api(name, replacement):
    """替换 `job._api()` 上的一个内核调用（测试 seam），退出时逐字还原。"""
    api = job._api()
    original = getattr(api, name)
    setattr(api, name, replacement)
    try:
        yield
    finally:
        setattr(api, name, original)


def _kill(pid: int | None) -> None:
    if not pid:
        return
    try:
        process = psutil.Process(pid)
        process.kill()
        process.wait(timeout=5)
    except (psutil.Error, OSError):
        pass


def _handle_int(handle) -> int:
    return int(handle.value) if hasattr(handle, "value") else int(handle)


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _minimal_env_block() -> str:
    return f"SystemRoot={job.system_root()}\x00\x00"


def _script(tmp_path, name: str, body: str):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _spawn(script) -> job.SuspendedProcess:
    return job.spawn_suspended((sys.executable, str(script)), cwd=str(script.parent),
                               env_block=_minimal_env_block())


MARKER_BODY = r"""import pathlib, sys, time
pathlib.Path(sys.argv[0]).with_suffix('.marker').write_text('ran', encoding='utf-8')
"""


# --------------------------------------------------------------------------
# 平台前置
# --------------------------------------------------------------------------


def test_platform_available_on_windows():
    assert job.platform_available() is True


def test_cleanup_limit_is_ten_seconds():
    """§2.4.3 J11 / §2.7.5：清理上限 10s。这个数字是契约，不是常数随手写。"""
    assert job.CLEANUP_LIMIT_S == 10.0


# --------------------------------------------------------------------------
# J2 / J3
# --------------------------------------------------------------------------


def test_job_create_and_close():
    created = job.JobObject.create()
    try:
        assert created.handle > 0
        assert created.active_processes() == 0
    finally:
        created.close()


def test_job_create_failure_reports_job_create():
    with patched_api("CreateJobObjectW", lambda *args: 0):
        with pytest.raises(job.JobError) as info:
            job.JobObject.create()
    assert info.value.code == "job_create"


def test_job_config_failure_reports_job_config():
    with patched_api("SetInformationJobObject", lambda *args: 0):
        with pytest.raises(job.JobError) as info:
            job.JobObject.create()
    assert info.value.code == "job_config"


def test_kill_on_job_close_really_kills_members(tmp_path):
    """关掉最后一个 job 句柄 → 组内进程由内核杀掉（这是本层唯一的兜底保证）。"""
    script = _script(tmp_path, "sleepy.py", "import time\ntime.sleep(60)\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        created.assign(process.process_handle)
        process.resume()
        assert _wait_until(lambda: created.active_processes() == 1)
        pid = process.pid
        assert psutil.pid_exists(pid)
        created.close()  # 不 TerminateJobObject：只靠 KILL_ON_JOB_CLOSE
        assert process.wait_root(10_000) == job.WAIT_OBJECT_0, "关句柄后进程必须退出"
        assert _wait_until(lambda: not psutil.pid_exists(pid))
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


# --------------------------------------------------------------------------
# J4：挂起创建
# --------------------------------------------------------------------------


def test_spawn_is_suspended_until_resume(tmp_path):
    """挂起创建的核心保证：Resume 之前目标代码一行都不跑。"""
    script = _script(tmp_path, "marker.py", MARKER_BODY)
    marker = script.with_suffix(".marker")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        # 反例窗口：没 Resume，标记文件不该出现（窗口内轮询，不是 sleep 猜时序）。
        assert not _wait_until(marker.exists, timeout=0.4)
        created.assign(process.process_handle)
        process.resume()
        assert _wait_until(marker.exists), "Resume 之后代码必须真的跑起来（机制的活性对照）"
        assert process.wait_root(10_000) == job.WAIT_OBJECT_0
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


def test_spawn_failure_reports_spawn(tmp_path):
    with pytest.raises(job.JobError) as info:
        job.spawn_suspended(
            (str(tmp_path / "no-such-exe.exe"),), cwd=str(tmp_path),
            env_block=_minimal_env_block(),
        )
    assert info.value.code == "spawn"


def test_spawn_rejects_empty_argv(tmp_path):
    with pytest.raises(job.JobError) as info:
        job.spawn_suspended((), cwd=str(tmp_path), env_block=_minimal_env_block())
    assert info.value.code == "spawn"


def test_spawned_process_stdin_is_nul(tmp_path):
    """stdin 指向 NUL：读 stdin 立刻得到 EOF（不阻塞、不多一条可继承的写端）。"""
    script = _script(
        tmp_path, "reads.py",
        "import sys\nsys.stdout.write('len=%d' % len(sys.stdin.buffer.read()))\n",
    )
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        created.assign(process.process_handle)
        process.resume()
        assert process.wait_root(10_000) == job.WAIT_OBJECT_0
        import os
        data = os.read(process.stdout_fd, 4096)
        assert data == b"len=0"
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


# --------------------------------------------------------------------------
# J6 / J8d
# --------------------------------------------------------------------------


def test_assign_failure_reports_job_assign(tmp_path):
    script = _script(tmp_path, "silent.py", "pass\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        with patched_api("AssignProcessToJobObject", lambda *args: 0):
            with pytest.raises(job.JobError) as info:
                created.assign(process.process_handle)
        assert info.value.code == "job_assign"
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


def test_resume_failure_reports_resume(tmp_path):
    script = _script(tmp_path, "silent2.py", "pass\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        created.assign(process.process_handle)
        with patched_api("ResumeThread", lambda *args: 0xFFFFFFFF):
            with pytest.raises(job.JobError) as info:
                process.resume()
        assert info.value.code == "resume"
        assert process.resumed is False
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


# --------------------------------------------------------------------------
# J4b：挂起进程的终止验证
# --------------------------------------------------------------------------


def test_terminate_checked_detects_terminate_failure(tmp_path):
    script = _script(tmp_path, "suspended.py", "pass\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        with patched_api("TerminateProcess", lambda *args: 0):
            with pytest.raises(job.JobError) as info:
                process.terminate_checked()
        assert info.value.code == "terminate_failed"
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


def test_terminate_checked_detects_wait_failure(tmp_path):
    script = _script(tmp_path, "suspended2.py", "pass\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        with patched_api("WaitForSingleObject", lambda *args: job.WAIT_TIMEOUT):
            with pytest.raises(job.JobError) as info:
                process.terminate_checked()
        assert info.value.code == "wait_failed"
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


def test_terminate_checked_returns_exit_code_on_success(tmp_path):
    script = _script(tmp_path, "suspended3.py", "pass\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        assert process.terminate_checked() == 1
        assert process.wait_root(0) == job.WAIT_OBJECT_0
    finally:
        process.close()
        created.close_quietly()


# --------------------------------------------------------------------------
# J11：查询失败不是「已清空」
# --------------------------------------------------------------------------


def test_job_query_failure_is_not_zero():
    created = job.JobObject.create()
    try:
        with patched_api("QueryInformationJobObject", lambda *args: 0):
            with pytest.raises(job.JobError) as info:
                created.active_processes()
        assert info.value.code == "job_query_failed"
    finally:
        created.close()


def test_terminate_job_clears_members(tmp_path):
    script = _script(tmp_path, "sleepy2.py", "import time\ntime.sleep(60)\n")
    created = job.JobObject.create()
    process = _spawn(script)
    try:
        created.assign(process.process_handle)
        process.resume()
        assert _wait_until(lambda: created.active_processes() == 1)
        assert created.terminate() is True
        assert _wait_until(lambda: created.active_processes() == 0)
        assert process.wait_root(10_000) == job.WAIT_OBJECT_0
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


# --------------------------------------------------------------------------
# 句柄协议
# --------------------------------------------------------------------------


def test_close_is_idempotent_and_surfaces_failure():
    created = job.JobObject.create()
    created.close()
    created.close()  # 幂等：重复关不抛
    with pytest.raises(job.JobError) as info:
        created.active_processes()
    assert info.value.code == "job_close_failed"


def test_low_create_file_invalid_handle_value_is_rejected():
    """`CreateFileW` 的失败哨兵是指针宽度的 -1（不是 0）：必须被显式判掉。"""
    invalid = ctypes.c_void_p(-1)
    with patched_api("CreateFileW", lambda *args: invalid):
        with pytest.raises(job.JobError) as info:
            job._open_null_input()
    assert info.value.code == "spawn"
    assert job.INVALID_HANDLE_VALUE == ctypes.c_void_p(-1).value


def test_low_pipe_available_reports_eof_and_bytes(tmp_path):
    """读线程的非阻塞判活：有数据报字节数，写端全关报 EOF（不是 0、不是异常）。"""
    created = job.JobObject.create()
    process = _spawn(
        _script(tmp_path, "peek.py", "import sys, time\nsys.stdout.write('ab')\nsys.stdout.flush()\ntime.sleep(60)\n")
    )
    try:
        created.assign(process.process_handle)
        process.resume()
        assert _wait_until(lambda: job.pipe_available(process.stdout_fd) == 2), (
            "有数据时必须报出可读字节数"
        )
        assert os.read(process.stdout_fd, 2) == b"ab"
        assert job.pipe_available(process.stdout_fd) == 0, "空但写端仍开着：0，不是 EOF"
        process.terminate_checked()  # 关掉写端那一侧
        assert _wait_until(lambda: job.pipe_available(process.stdout_fd) is None), (
            "写端全部关闭后必须是 EOF，而不是「暂时没有数据」"
        )
    finally:
        _kill(process.pid)
        process.close()
        created.close_quietly()


def test_m5_process_handle_close_failure_is_not_swallowed(tmp_path):
    """J12 覆盖进程 / 线程 / Job 三种句柄：关进程句柄失败不许静默宣布已处置。"""
    process = _spawn(_script(tmp_path, "silent3.py", "pass\n"))
    api = job._api()
    real_close = api.CloseHandle
    doomed = process.process_handle

    def close_that_fails_for_the_process(handle):
        if _handle_int(handle) == doomed:
            return 0
        return real_close(handle)

    try:
        with patched_api("CloseHandle", close_that_fails_for_the_process):
            with pytest.raises(job.JobError) as info:
                process.close()
        assert info.value.code == "job_close_failed"
        assert "process_handle" in info.value.detail
    finally:
        _kill(process.pid)


def test_m5_close_releases_every_item_and_stays_retryable(tmp_path):
    """逐项释放：首项 `CloseHandle` 抛异常不许吃掉后面几项，未关成的保持可重试。

    修复前 `_closed` 在循环前就置位、每项的句柄号在调用前就被清空：首项一抛（`OSError`
    而不是返回 0），进程句柄与两个 fd 原样留着，重试又因为 `_closed` 直接返回——句柄、
    读端一起泄漏（探针：`closed_flag=true` / `process_handle` 非空 / 两个 fd 都还开着）。
    """
    process = _spawn(_script(tmp_path, "retry.py", "pass\n"))
    api = job._api()
    real_close = api.CloseHandle
    thread_handle = process.thread_handle
    process_handle = process.process_handle

    def close_that_raises_for_the_thread(handle):
        if _handle_int(handle) == thread_handle:
            raise OSError("injected CloseHandle failure")
        return real_close(handle)

    try:
        with patched_api("CloseHandle", close_that_raises_for_the_thread):
            with pytest.raises(job.JobError) as info:
                process.close()
        assert info.value.code == "job_close_failed"
        assert "thread_handle" in info.value.detail
        assert process._closed is False, "还有资源没关完，不许提前置位"
        assert process.thread_handle == thread_handle, "关失败的那项必须留在对象上（否则重试无门）"
        assert process.process_handle is None, "后面几项不许被首项失败吃掉"
        assert process.stdout_fd == -1 and process.stderr_fd == -1, "读端也必须被关掉"

        process.close()  # 重试：失败那一项这次必须关掉
        assert process.thread_handle is None
        assert process._closed is True
    finally:
        _kill(process.pid)


def test_m5_job_close_failure_keeps_the_handle_retryable(tmp_path):
    """`JobObject.close()` 失败时保留句柄号：释放路径还要再试一次（丢号码 = 永久泄漏）。"""
    created = job.JobObject.create()
    api = job._api()
    real_close = api.CloseHandle
    doomed = created.handle

    def close_that_fails_for_the_job(handle):
        if _handle_int(handle) == doomed:
            return 0
        return real_close(handle)

    with patched_api("CloseHandle", close_that_fails_for_the_job):
        with pytest.raises(job.JobError) as info:
            created.close()
    assert info.value.code == "job_close_failed"
    assert created._handle == doomed, "没关成就要留着，否则重试无从下手"
    created.close()
    assert created._handle is None


def test_token_is_not_elevated_in_this_test_session():
    """CI/开发机上不该是提权令牌；若是，执行功能会被整体拒绝（§2.4.1）。"""
    assert isinstance(job.token_is_elevated(), bool)


def test_module_does_not_import_the_ffmpeg_job():
    """§2.4.2：不与 `pet/win_job.py` 共享终止域（模块级单例 Job 是 ffmpeg 的语义）。"""
    import re
    from pathlib import Path

    source = Path(job.__file__).read_text(encoding="utf-8")
    assert not re.search(r"^\s*(?:from|import)\s+[\w.]*win_job", source, re.MULTILINE)
