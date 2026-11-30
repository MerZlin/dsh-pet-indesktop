# -*- coding: utf-8 -*-
"""启动早期异常落盘留痕的回归测试（issue #411 第 ① 项）。

要证的四件事（对应任务验收）：

1. **正常启动零副作用**：真入口（``python -m pet``）走完一条不抛异常的启动路径，
   配置目录里不许出现 ``pet-startup-failure.log``，既有 ``pet-*.log`` 一个字节不动；
2. **``_setup_logging`` 之前抛异常 → 落盘且退出语义不变**：用**真子进程跑真入口**，
   在 ``Config()``（``_setup_logging`` 之前的第一处构造）处炸，盘上必须有记录、
   退出码仍是 1、stderr 行为仍与安装钩子前一致；
3. **钩子自身出错不递归、不吞原异常**：写盘炸掉时链上的原钩子照常收到同一个异常；
4. **不记录任何凭据**：URL userinfo / ``token=…`` / ``Bearer …`` 一律打码，argv 与
   环境变量根本不进记录。

第 2 条刻意不用 mock 钩子：探针在临时目录里 ``runpy.run_module("pet")``，走的是
``pet/__main__.py`` 里真实的 ``sys.exit(_main())``，钩子来自 ``_main()`` 的第一句。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from pet import startup_failure_log as mod
from pet.config import APP_DIR_NAME

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 记录行的统一形状：``_trace`` 同格式（``%Y-%m-%d %H:%M:%S`` 前缀 + 一行事件）。
_LINE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} startup-failure")

#: 探针 A：真入口 + ``_setup_logging`` 之前的异常（Config 是 main() 里 _setup_logging
#: 之前的第一处构造）。消息里塞一个凭据，用来验证打码。
_PRE_LOGGING_PROBE = '''
import runpy
import sys

sys.argv = ["pet"]

from pet.config import Config


def _boom(self, *args, **kwargs):
    raise RuntimeError("启动早期失败 secret_token=sk-PROBESECRET proxy=user:hunter2@example.com")


Config.__init__ = _boom
runpy.run_module("pet", run_name="__main__")
'''

#: 探针 B：真入口 + 早期线程异常。线程异常按原语义不改进程退出码，所以探针在
#: ``Config()`` 里把它跑完再 ``SystemExit(0)``——退出码 0 正好证明"链回去了"。
_EARLY_THREAD_PROBE = '''
import runpy
import sys
import threading

sys.argv = ["pet"]

from pet.config import Config


def _fail():
    raise ZeroDivisionError("早期线程炸了")


def _boom(self, *args, **kwargs):
    worker = threading.Thread(target=_fail, name="early-boom")
    worker.start()
    worker.join()
    raise SystemExit(0)


Config.__init__ = _boom
runpy.run_module("pet", run_name="__main__")
'''


#: 探针 C：真入口 + 早期异常 + **没有 stderr**（pythonw 的真实形态）。这是 #411
#: "双击无反应、无日志"的机器复现：留痕不能依赖 stderr 能不能写。
_NO_STDERR_PROBE = '''
import runpy
import sys

sys.argv = ["pet"]

from pet.config import Config


def _boom(self, *args, **kwargs):
    sys.stderr = None
    raise RuntimeError("无 stderr 的早期失败 token=sk-NOSTDERR")


Config.__init__ = _boom
runpy.run_module("pet", run_name="__main__")
'''


def _config_dir_for(base: Path) -> Path:
    """子进程/本进程 ``config._default_base() / APP_DIR_NAME`` 会落到的目录。"""
    if sys.platform == "win32":
        return base / APP_DIR_NAME
    if sys.platform == "darwin":
        return base / "Library" / "Application Support" / APP_DIR_NAME
    return base / ".config" / APP_DIR_NAME


@pytest.fixture(autouse=True)
def _isolated_config_root(monkeypatch, tmp_path):
    """本文件所有用例都不许碰真实用户配置目录——钩子是真会写盘的。"""
    if sys.platform == "win32":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("HOME", str(tmp_path))


def _child_env(tmp_path: Path) -> dict:
    """子进程 env：隔离配置根 + 仓库根上 sys.path（探针在临时目录里）。"""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    parts = [str(REPO_ROOT)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    if sys.platform == "win32":
        env["APPDATA"] = str(tmp_path)
    else:
        env["HOME"] = str(tmp_path)
    return env


def _pet_logs(config_dir: Path) -> list[str]:
    """配置目录里既有的 ``pet-*.log*``（不含本项留痕文件）。"""
    if not config_dir.is_dir():
        return []
    return sorted(
        path.name for path in config_dir.glob("pet-*.log*")
        if path.name != mod.LOG_NAME
    )


@pytest.fixture
def installed(monkeypatch):
    """装上钩子，用例结束后把解释器级状态还回去（钩子是全局的）。"""
    saved = (sys.excepthook, threading.excepthook)
    monkeypatch.setattr(mod, "_installed", False)
    monkeypatch.setattr(mod, "_prev_excepthook", None)
    monkeypatch.setattr(mod, "_prev_thread_hook", None)
    assert mod.install() is True
    try:
        yield mod
    finally:
        sys.excepthook, threading.excepthook = saved


def _raise_and_catch(message: str = "早期失败") -> tuple:
    """造一份真实的 (exc_type, exc_value, traceback)。"""
    try:
        raise RuntimeError(message)
    except RuntimeError:
        return sys.exc_info()


# ------------------------------------------------------------------ 单元行为
def test_install_wires_both_hooks_and_chains_to_previous(monkeypatch):
    """``install()`` 幂等，且两个钩子都把异常原样链给安装前的实现。"""
    seen_hooks: list[tuple] = []
    seen_thread: list[object] = []
    monkeypatch.setattr(sys, "excepthook", lambda *a: seen_hooks.append(a))
    monkeypatch.setattr(threading, "excepthook", lambda args: seen_thread.append(args))
    monkeypatch.setattr(mod, "_installed", False)
    monkeypatch.setattr(mod, "_prev_excepthook", None)
    monkeypatch.setattr(mod, "_prev_thread_hook", None)
    try:
        assert mod.install() is True
        assert mod.install() is False, "重复安装必须直接返回 False，不叠加链"
        assert sys.excepthook is mod._excepthook
        assert threading.excepthook is mod._thread_excepthook

        info = _raise_and_catch("原异常")
        sys.excepthook(*info)
        assert len(seen_hooks) == 1
        assert seen_hooks[0] == info, "原异常（类型/值/回溯）必须原样传给原钩子"

        args = types.SimpleNamespace(
            exc_type=info[0], exc_value=info[1], exc_traceback=info[2],
            thread=threading.current_thread())
        threading.excepthook(args)
        assert seen_thread == [args]
    finally:
        sys.excepthook, threading.excepthook = sys.__excepthook__, threading.__excepthook__


def test_pre_logging_exception_lands_in_config_dir_in_trace_format(
        installed, monkeypatch, tmp_path):
    """记录落在 ``<config dir>/pet-startup-failure.log``，每行都是 ``_trace`` 同格式。"""
    config_dir = _config_dir_for(tmp_path)
    info = _raise_and_catch("配置读不出来")
    sys.excepthook(*info)

    log = config_dir / mod.LOG_NAME
    assert log.is_file(), "早期异常必须在配置目录留下记录"
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines, "记录不能是空文件"
    for line in lines:
        assert _LINE.match(line), f"每行都必须与 _trace 同格式（时间戳前缀）：{line!r}"
    header = lines[0]
    assert "kind=excepthook" in header
    assert "type=RuntimeError" in header
    assert 'msg="' in header and "配置读不出来" in header
    assert re.search(r"\bpid=\d+", header)
    assert "thread=MainThread" in header
    assert re.search(r"\blogging=(ready|pending)\b", header)
    frames = [line for line in lines[1:] if "startup-failure-frame" in line]
    assert frames, "只有头行没有栈帧等于没法定位"
    assert re.search(r"file=.+ line=\d+ func=.+", frames[0])


def test_records_append_and_leave_existing_pet_log_untouched(
        installed, monkeypatch, tmp_path):
    """追加写、不改既有日志（正常启动/既有 ``pet-<pid>.log`` 逐字节不变）。"""
    config_dir = _config_dir_for(tmp_path)
    config_dir.mkdir(parents=True, exist_ok=True)
    existing = config_dir / "pet-12345.log"
    existing.write_text("既有日志内容\n", encoding="utf-8")

    sys.excepthook(*_raise_and_catch("第一次"))
    sys.excepthook(*_raise_and_catch("第二次"))

    text = (config_dir / mod.LOG_NAME).read_text(encoding="utf-8")
    headers = [line for line in text.splitlines() if "kind=excepthook" in line]
    assert len(headers) == 2, "两次失败必须是追加的两条记录"
    assert "第一次" in headers[0] and "第二次" in headers[1]
    assert existing.read_text(encoding="utf-8") == "既有日志内容\n"
    assert _pet_logs(config_dir) == ["pet-12345.log"]


def test_credentials_are_never_recorded(installed, monkeypatch, tmp_path):
    """URL userinfo / ``token=`` / ``Bearer`` 打码；argv 与环境变量根本不进记录。"""
    config_dir = _config_dir_for(tmp_path)
    monkeypatch.setenv("DSH_PET_PROBE_SECRET", "env-secret-value")
    monkeypatch.setattr(sys, "argv", ["pet", "--token", "argv-secret-value"])
    info = _raise_and_catch(
        "请求 https://user:hunter2@api.example.com/v1 失败 "
        "proxy=user:proxy-pw@127.0.0.1:7890 "
        "token=abc123secret Authorization: Bearer bearer-secret-value")
    sys.excepthook(*info)

    text = (config_dir / mod.LOG_NAME).read_text(encoding="utf-8")
    for secret in ("hunter2", "proxy-pw", "abc123secret", "bearer-secret-value",
                   "argv-secret-value", "env-secret-value"):
        assert secret not in text, f"凭据不许落盘：{secret}"
    assert "https://***@api.example.com" in text, "打码要留住 host，否则没法定位"
    assert "***@127.0.0.1:7890" in text, "无 scheme 的 user:pass@ 同样要打码"
    assert "token=***" in text


def test_hook_failure_does_not_recurse_and_keeps_the_original_exception(
        installed, monkeypatch):
    """写盘自己炸：只丢这一条记录，绝不递归、绝不吞掉原异常。"""
    calls: list[int] = []

    def exploding_append(text):
        calls.append(1)
        raise OSError("盘上写不动")

    monkeypatch.setattr(mod, "_append", exploding_append)
    seen: list[tuple] = []
    monkeypatch.setattr(mod, "_prev_excepthook", lambda *a: seen.append(a))

    info = _raise_and_catch("原异常不能被吞")
    sys.excepthook(*info)      # 不许抛出去

    assert calls == [1], "钩子内失败必须只尝试一次（递归就会在这里堆 call）"
    assert seen == [info], "原异常必须原样链给原钩子"


def test_thread_hook_records_and_chains(installed, monkeypatch, tmp_path):
    """线程异常同样落盘，并链给原 ``threading.excepthook``（进程语义不变）。"""
    config_dir = _config_dir_for(tmp_path)
    seen: list[object] = []
    monkeypatch.setattr(mod, "_prev_thread_hook", lambda args: seen.append(args))

    info = _raise_and_catch("线程里炸了")
    args = types.SimpleNamespace(
        exc_type=info[0], exc_value=info[1], exc_traceback=info[2],
        thread=types.SimpleNamespace(name="probe-worker"))
    threading.excepthook(args)

    text = (config_dir / mod.LOG_NAME).read_text(encoding="utf-8")
    assert "kind=thread" in text
    assert "type=RuntimeError" in text
    assert "thread=probe-worker" in text
    assert seen == [args]


def test_log_name_is_inside_the_existing_pet_log_cleanup_namespace(tmp_path):
    """文件名必须落在 ``pet-*.log*`` 清理命名空间内（随 7 天策略回收，不另立规则）。"""
    from pet.app import _cleanup_old_pet_logs

    old = tmp_path / mod.LOG_NAME
    old.write_text("很久以前的启动失败\n", encoding="utf-8")
    stamp = 40 * 86400
    os.utime(old, (old.stat().st_atime - stamp, old.stat().st_mtime - stamp))
    assert _cleanup_old_pet_logs(tmp_path) == 1
    assert not old.exists()


def test_calling_entry_main_in_process_does_not_hijack_host_hooks(monkeypatch):
    """in-process 调用 ``_main()`` 不许换掉宿主进程的解释器级钩子。

    钩子是进程级的：``tests/test_settings_process_isolation.py`` 等用例直接调
    ``pet.__main__._main()``，若在那里安装，pytest 进程的 ``sys.excepthook`` /
    ``threading.excepthook`` 会被换掉，之后的线程异常还会往真实用户配置目录写文件。
    """
    import pet.__main__ as entry

    before = (sys.excepthook, threading.excepthook)
    monkeypatch.setattr(entry, "_run_settings", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["pet", "--settings"])
    assert entry._main() == 0
    assert (sys.excepthook, threading.excepthook) == before


# -------------------------------------------------------------- 真入口子进程
def test_normal_entry_start_writes_no_log(tmp_path):
    """真 ``python -m pet`` 走一条不抛异常的启动路径：不许多出任何文件。

    ``--slot 999`` 是 ``app.main`` 里**早于** QApplication/单实例门的一处参数校验，
    返回 1 就退出（不建窗、不进事件循环）——用它证明"正常启动零副作用"，同时
    顺带证明参数校验的既有 stderr 行为没被钩子改掉。
    """
    config_dir = _config_dir_for(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "pet", "--slot", "999"],
        cwd=str(REPO_ROOT), env=_child_env(tmp_path),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300,
    )
    assert proc.returncode == 1, proc.stderr
    assert "无效的 --slot 参数" in proc.stderr
    assert not (config_dir / mod.LOG_NAME).exists(), "正常启动不许留痕文件"
    assert _pet_logs(config_dir) == []


def test_real_entry_records_failure_before_setup_logging(tmp_path):
    """真子进程跑真入口，在 ``_setup_logging`` 之前抛异常：盘上有记录，退出码不变。"""
    config_dir = _config_dir_for(tmp_path)
    probe = tmp_path / "_pre_logging_probe.py"
    probe.write_text(_PRE_LOGGING_PROBE, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(probe)], cwd=str(REPO_ROOT), env=_child_env(tmp_path),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )

    assert proc.returncode == 1, f"未捕获异常的原语义是退出码 1\n{proc.stderr}"
    assert "RuntimeError" in proc.stderr, "原钩子必须照常把 traceback 打到 stderr"
    log = config_dir / mod.LOG_NAME
    assert log.is_file(), "pythonw 没有 stderr 时，落盘记录是唯一能查的东西"
    text = log.read_text(encoding="utf-8")
    assert "kind=excepthook" in text
    assert "logging=pending" in text, "这条失败必须在 _setup_logging 之前"
    assert "type=RuntimeError" in text
    assert "startup-failure-frame file=" in text and "func=_boom" in text
    assert "sk-PROBESECRET" not in text and "hunter2" not in text
    # _setup_logging 没跑过 → 不许有 pet-<pid>.log（除门自己的留痕）。
    assert _pet_logs(config_dir) in ([], ["pet-overlay-gate.log"])


def test_record_survives_a_process_without_stderr(tmp_path):
    """pythonw 的形态（``sys.stderr is None``）：记录照样落盘，退出码仍是 1。"""
    config_dir = _config_dir_for(tmp_path)
    probe = tmp_path / "_no_stderr_probe.py"
    probe.write_text(_NO_STDERR_PROBE, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(probe)], cwd=str(REPO_ROOT), env=_child_env(tmp_path),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )

    assert proc.returncode == 1, f"钩子不该改退出码\n{proc.stderr}"
    log = config_dir / mod.LOG_NAME
    assert log.is_file(), "没有 stderr 时，落盘就是唯一的证据（#411 的原场景）"
    text = log.read_text(encoding="utf-8")
    assert "kind=excepthook" in text
    assert "type=RuntimeError" in text
    assert "sk-NOSTDERR" not in text


def test_real_entry_thread_failure_is_recorded_without_changing_exit_code(tmp_path):
    """真子进程里早期线程异常：落盘 + 退出码仍按原语义（线程异常不改退出码）。"""
    config_dir = _config_dir_for(tmp_path)
    probe = tmp_path / "_early_thread_probe.py"
    probe.write_text(_EARLY_THREAD_PROBE, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(probe)], cwd=str(REPO_ROOT), env=_child_env(tmp_path),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )

    assert proc.returncode == 0, proc.stderr
    assert "Exception in thread early-boom" in proc.stderr, "原线程钩子必须照常打 traceback"
    text = (config_dir / mod.LOG_NAME).read_text(encoding="utf-8")
    assert "kind=thread" in text
    assert "type=ZeroDivisionError" in text
    assert "thread=early-boom" in text
