# -*- coding: utf-8 -*-
"""DeepSeek Harness 一键启动器测试。"""
from __future__ import annotations

import itertools
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet import platform_facts
from pet.harness_launcher import _find_launch_command, is_running


@pytest.fixture(autouse=True)
def _no_desktop_by_default(monkeypatch):
    """本文件的既有用例全部钉 web 路径：桌面端探测默认钉死「未安装/未运行」，
    双目标用例在自己的 monkeypatch 里另行覆盖（后 applied 者赢）。"""
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "desktop_install_path", lambda: None)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: False)


def test_harness_port_probe():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        assert is_running(port) is True
    finally:
        server.close()
    assert is_running(port) is False


def test_find_launch_command_resolves_web(monkeypatch):
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_which", lambda name: "dsh" if name == "dsh" else None)

    monkeypatch.setattr(hl, "_supports_no_open", lambda base: True)
    command = hl._find_launch_command()
    assert command == ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT), "--no-open"]

    monkeypatch.setattr(hl, "_supports_no_open", lambda base: False)
    command = hl._find_launch_command()
    assert command == ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT)]
    assert "--no-open" not in command


@pytest.mark.parametrize("package_installed", [True, False])
def test_find_launch_command_fallback_without_dsh(tmp_path, monkeypatch, package_installed):
    """无 dsh 命令时，按包是否存在选择 node + bin.js 或 npx。"""
    from pet import harness_launcher as hl

    root = tmp_path / "node_modules"
    bin_js = root / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
    if package_installed:
        bin_js.parent.mkdir(parents=True)
        bin_js.write_text("// fixture", encoding="utf-8")
    node = str(tmp_path / "node.exe")
    # 可执行文件与包目录只取本用例输入，避免桌面增强 PATH 找到本机 DSH。
    monkeypatch.setattr(hl, "_which", {"node": node, "npx": "npx"}.get)
    monkeypatch.setattr(hl, "static_node_modules_roots", lambda: [])
    monkeypatch.setattr(hl, "global_node_modules_roots", lambda: [root])
    monkeypatch.setattr(hl, "_supports_no_open", lambda base: False)

    expected = [node, str(bin_js)] if package_installed else ["npx", "--yes", "@deepseek-ai/dsh"]
    assert hl._find_launch_command() == [
        *expected, "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT),
    ]


def test_supports_no_open_probes_help(monkeypatch, tmp_path):
    from pet import harness_launcher as hl

    hl._NO_OPEN_CACHE.clear()
    monkeypatch.setattr(hl, "_probe_cache_path", lambda: tmp_path / "nope.json")

    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=0, stdout="--no-open  Do not open browser", stderr="")

    monkeypatch.setattr(hl.subprocess, "run", fake_run)
    assert hl._supports_no_open(["dsh"]) is True

    def fake_run_missing(*args, **kwargs):
        return SimpleNamespace(returncode=0, stdout="Usage: dsh web [options]", stderr="")

    monkeypatch.setattr(hl.subprocess, "run", fake_run_missing)
    hl._NO_OPEN_CACHE.clear()
    assert hl._supports_no_open(["dsh"]) is False


def test_supports_no_open_probe_failure_defaults_false(monkeypatch, tmp_path):
    from pet import harness_launcher as hl

    hl._NO_OPEN_CACHE.clear()
    monkeypatch.setattr(hl, "_probe_cache_path", lambda: tmp_path / "nope.json")

    def fake_run_fail(*args, **kwargs):
        raise TimeoutError("probe timeout")

    monkeypatch.setattr(hl.subprocess, "run", fake_run_fail)
    assert hl._supports_no_open(["dsh"]) is False


def test_supports_no_open_disk_cache(monkeypatch, tmp_path):
    """落盘缓存：版本匹配时直接用缓存零探测；版本变了才重新慢探测。"""
    import json as _json

    from pet import harness_launcher as hl

    cache_file = tmp_path / "cache.json"
    monkeypatch.setattr(hl, "_probe_cache_path", lambda: cache_file)
    monkeypatch.setattr(hl, "_dsh_version", lambda cmd: "0.1.1-rc.2")
    hl._NO_OPEN_CACHE.clear()

    def _explode(*args, **kwargs):
        raise AssertionError("缓存命中时不应再跑慢探测")

    # 缓存命中：probe 爆炸也不应被调用
    cache_file.write_text(_json.dumps(
        {"cmd": ["dsh"], "version": "0.1.1-rc.2", "no_open": True}), encoding="utf-8")
    monkeypatch.setattr(hl, "_probe_no_open", _explode)
    assert hl._supports_no_open(["dsh"]) is True

    # 版本变了：缓存失效，回落到慢探测
    monkeypatch.setattr(hl, "_dsh_version", lambda cmd: "0.1.2")
    hl._NO_OPEN_CACHE.clear()
    monkeypatch.setattr(hl, "_probe_no_open", lambda cmd: (False, True))
    assert hl._supports_no_open(["dsh"]) is False

    # 探测失败（probe_ok=False）不写缓存，避免把超时误判固化
    hl._NO_OPEN_CACHE.clear()
    monkeypatch.setattr(hl, "_probe_no_open", lambda cmd: (False, False))
    assert hl._supports_no_open(["dsh"]) is False
    # 缓存应保持第二段写入的 0.1.2 版本内容，未被失败探测覆盖
    assert _json.loads(cache_file.read_text(encoding="utf-8"))["version"] == "0.1.2"

    # 探测失败 + 版本不匹配的旧缓存 → 兜底沿用旧答案（开机超时不再误判）
    cache_file.write_text(_json.dumps(
        {"cmd": ["dsh"], "version": "9.9.9", "no_open": True}), encoding="utf-8")
    hl._NO_OPEN_CACHE.clear()
    assert hl._supports_no_open(["dsh"]) is True


def test_launch_harness_reuses_existing_instance_on_alt_port(monkeypatch):
    """已有 dsh web 跑在官方默认 3080 时，直接复用打开，不再新起 38080。

    ``target="web"`` 显式给出：默认的 auto 已改为 service（只起服务、不开浏览器），
    本用例钉的是 web 目标「复用并打开」这条契约。
    """
    from pet import harness_launcher as hl

    opened = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    # 401 预探钉成「不需要认证」：本用例只关心端口选择，不打真实回环请求
    monkeypatch.setattr(hl, "_web_auth_required", lambda url: False)
    # 38080 无监听，3080 有
    monkeypatch.setattr(hl, "is_running", lambda port=None: int(port or 38080) == 3080)

    def _no_spawn(command, **kwargs):  # 不应走到启动分支
        raise AssertionError("已有实例运行时不应再 spawn")

    monkeypatch.setattr(hl, "_spawn", _no_spawn)
    status, url = hl.launch_harness(target="web")
    assert status == "already"
    assert url == "http://127.0.0.1:3080"
    assert opened == ["http://127.0.0.1:3080"]


def test_launch_harness_prefers_configured_port(monkeypatch):
    """配置端口已有实例时优先复用它，不再探测 3080。"""
    from pet import harness_launcher as hl

    opened = []
    probed = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    # 401 预探钉成「不需要认证」：本用例只关心端口选择，不打真实回环请求
    monkeypatch.setattr(hl, "_web_auth_required", lambda url: False)

    def _probe(port=None):
        probed.append(int(port or 38080))
        return True  # 第一个候选（配置端口）即有监听

    monkeypatch.setattr(hl, "is_running", _probe)
    status, url = hl.launch_harness(port=38080, target="web")
    assert status == "already"
    assert probed == [38080]
    assert opened == ["http://127.0.0.1:38080"]


def test_launch_harness_no_browser_when_autostart(monkeypatch):
    """open_browser=False（随桌宠自启动）：只起服务，任何分支都不开浏览器。"""
    from pet import harness_launcher as hl

    opened = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))

    # 分支1：已有实例 → 直接返回，不开浏览器
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    status, url = hl.launch_harness(open_browser=False)
    assert status == "already"
    assert opened == []

    # 分支2：新起（带 --no-open）→ 不起等待线程、不开浏览器
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(hl, "_spawn", lambda command, **kwargs: None)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT), "--no-open"],
    )
    threads = []

    def fake_thread(target=None, daemon=None, **kwargs):
        threads.append(target)
        return SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(hl.threading, "Thread", fake_thread)
    status, url = hl.launch_harness(open_browser=False)
    assert status == "started"
    assert opened == []
    assert threads == [], "open_browser=False 不应启动等待开浏览器的线程"


def test_harness_autostart_hook_gates(tmp_path, monkeypatch):
    """AppShell._maybe_autostart_harness：三个门（system_tools 模块激活 /
    harness_autostart / agent_link.dsh）任一不成立都不触发；已有实例不重复拉起。

    真 Config + 真门方法（``AppShell.__new__`` 绕开重型 __init__）：门本身就是
    被测对象，用替身替掉它等于什么都没测（本批 K1 就是在这里加第三条门）。
    2026-10-21：第一门从 enable_chat 的历史误绑改为 system_tools 模块激活。
    """
    from pet import app as app_mod
    from pet import feature_activation as fa
    from pet import harness_launcher as hl
    from pet.config import Config
    from pet.features import MIGRATION_BASELINE

    spawned = []
    monkeypatch.setattr(
        app_mod.threading, "Thread",
        lambda target=None, daemon=None, name=None: SimpleNamespace(start=lambda: spawned.append(target)),
    )

    def _make(flag, dsh_link):
        cfg = Config(base=tmp_path)
        cfg.set("harness_autostart", flag)
        agent_cfg = dict(cfg.get("agent_link") or {})
        agent_cfg["dsh"] = dsh_link
        cfg.set("agent_link", agent_cfg)
        shell = app_mod.AppShell.__new__(app_mod.AppShell)  # 绕开重型 __init__
        shell.config = cfg
        return shell

    fa.freeze_snapshot_for_tests(MIGRATION_BASELINE)
    try:
        app_mod.AppShell._maybe_autostart_harness(_make(False, dsh_link=True))
        app_mod.AppShell._maybe_autostart_harness(_make(True, dsh_link=False))
        # system_tools 模块未激活：flag 与联动都开也不拉
        fa.freeze_snapshot_for_tests([fid for fid in MIGRATION_BASELINE if fid != "system_tools"])
        app_mod.AppShell._maybe_autostart_harness(_make(True, dsh_link=True))
        assert spawned == []

        fa.freeze_snapshot_for_tests(MIGRATION_BASELINE)
        app_mod.AppShell._maybe_autostart_harness(_make(True, dsh_link=True))
        assert len(spawned) == 1
    finally:
        fa.reset_snapshot_for_tests()

    # 「已有实例」的判定已下移到 launch_harness（它同时看 web 端口与桌面端单实例，
    # app 层按 web 端口提前 return 会把桌面端目标一起挡掉）。判据升级为两条：
    # ①必须把判定交给 launch_harness；②仍然一次都不 spawn。
    launched = []
    spawn_cmds = []
    real_launch = hl.launch_harness
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    monkeypatch.setattr(hl, "_spawn", lambda command, **kwargs: spawn_cmds.append(command))
    monkeypatch.setattr(hl, "launch_harness",
                        lambda **kw: launched.append(kw) or real_launch(**kw))
    spawned[0]()
    assert len(launched) == 1, "已有实例的判定必须交给 launch_harness"
    assert spawn_cmds == [], "已有 dsh 实例在跑时不得重复拉起"


def test_launch_harness_browser_ownership(monkeypatch):
    from pet import harness_launcher as hl

    opened = []
    threads = []

    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(hl, "_spawn", lambda command, **kwargs: None)

    def fake_thread(target=None, daemon=None, **kwargs):
        started = []

        def start():
            started.append((target, daemon))

        t = SimpleNamespace(start=start)
        threads.append((t, started))
        return t

    monkeypatch.setattr(hl.threading, "Thread", fake_thread)

    # 不带 --no-open：dsh 自己开浏览器，桌宠不重复打开
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT)],
    )
    status, url = hl.launch_harness(target="web")
    assert status == "started"
    assert opened == []
    assert threads == []

    # 带 --no-open：桌宠等待就绪后打开浏览器
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT), "--no-open"],
    )
    status, url = hl.launch_harness(target="web")
    assert status == "started"
    assert threads, "带 --no-open 时应启动等待线程"
    assert opened == []


def test_spawn_injects_augmented_path(monkeypatch):
    """子进程必须继承增强 PATH：macOS Finder 启动的 .app 原 PATH 极简，
    dsh/npx 的 shebang（/usr/bin/env node）依赖子进程环境找 node。"""
    import subprocess

    from pet import harness_launcher as hl

    captured = {}

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(hl.subprocess, "Popen", fake_popen)
    hl._spawn(["dsh", "web"])
    env = captured["kwargs"]["env"]
    assert env["PATH"] == hl._augmented_path()
    # 增强 PATH 是完整 PATH 的超集（前缀 + 原 PATH）
    original = hl._augmented_path()
    assert env["PATH"] == original


def test_node_runtime_augments_finder_path_with_homebrew(monkeypatch):
    """Issue #67：macOS Finder 的极简 PATH 仍能覆盖 Homebrew bin。"""
    if os.name == "nt":
        return
    from pet import node_runtime

    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    monkeypatch.setattr(
        node_runtime.Path,
        "is_dir",
        lambda path: str(path) == "/opt/homebrew/bin",
    )
    captured = {}

    def fake_which(name, path=None):
        captured["name"] = name
        captured["path"] = path
        return "/opt/homebrew/bin/node"

    monkeypatch.setattr(node_runtime.shutil, "which", fake_which)

    assert node_runtime.which("node") == "/opt/homebrew/bin/node"
    assert captured == {
        "name": "node",
        "path": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    }


def test_npm_root_probe_skipped_when_npm_missing(monkeypatch):
    """PATH 上没有 npm 时不应执行 npm root -g（避免菜单点击卡 15 秒）。"""
    from pet import harness_launcher as hl

    calls = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        raise FileNotFoundError("npm not found")

    monkeypatch.setattr(hl, "_which", lambda name: None)
    monkeypatch.setattr(hl.subprocess, "run", fake_run)
    roots = hl._npm_global_roots()
    assert calls == [], "npm 不存在时不应探测 npm root -g"
    assert any(r.name == "node_modules" for r in roots)  # 静态候选仍保留


def test_npm_root_probe_runs_when_npm_present(monkeypatch):
    from pet import harness_launcher as hl

    calls = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        result = SimpleNamespace(returncode=0, stdout="/fake/global/node_modules\n")
        return result

    monkeypatch.setattr(hl, "_which", lambda name: "/fake/npm" if name == "npm" else None)
    monkeypatch.setattr(hl.subprocess, "run", fake_run)
    roots = hl._npm_global_roots()
    assert calls, "npm 存在时应执行 npm root -g"
    assert Path("/fake/global/node_modules") in roots


def test_node_child_processes_are_decoded_as_utf8(monkeypatch):
    """issue #410：Node 系子进程（dsh / npm）的输出必须显式按 UTF-8 解。

    不声明编码时 Python 文本模式按 ``locale.getpreferredencoding`` 解（中文
    Windows = GBK），而 node/npm/dsh 恒写 UTF-8：输出里只要有中文或 ``→ ✔`` 这类
    符号，读线程就抛 UnicodeDecodeError，调用方拿到 ``stdout=None``——
    ``--no-open`` 探测因此误判「不支持」，版本探测误判「没装」。
    """
    from pet import harness_launcher as hl

    seen: list[tuple[str, dict]] = []

    def fake_run(command, **kwargs):
        seen.append((command[0], kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(hl, "_which", lambda name: "/fake/npm" if name == "npm" else None)
    monkeypatch.setattr(hl.subprocess, "run", fake_run)

    hl._dsh_version(["dsh"])
    hl._probe_no_open(["dsh"])
    hl._npm_global_roots()

    assert len(seen) == 3, seen
    for executable, kwargs in seen:
        assert kwargs.get("encoding") == "utf-8", f"{executable} 未按 UTF-8 解"
        assert kwargs.get("errors") == "replace", f"{executable} 未兜住解码异常"


def test_console_child_processes_are_decoded_as_the_system_codepage(monkeypatch):
    """issue #410：控制台工具（powershell / taskkill）写控制台代码页，按 UTF-8 解会失败。

    这里断言的是"写的就是原先隐式生效的那一个"：``locale.getpreferredencoding``
    在中文 Windows 上是 936，与 powershell/taskkill 的控制台代码页同值 ⇒ 解析口径
    不变，只把"读线程炸掉、调用方拿到 None"换成 ``errors="replace"``。
    """
    import locale
    import os
    import subprocess

    from pet import harness_launcher as hl

    seen: list[tuple[str, dict]] = []

    def fake_run(command, **kwargs):
        seen.append((command[0], kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(platform_facts, "is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(hl.subprocess, "run", fake_run)
    monkeypatch.setattr(hl, "is_running_pid", lambda pid: False)

    hl.process_command_line(4242)
    hl._terminate_process_tree(4242)

    # 断言的是「用哪个工具 + 用哪个解码口径」，不是路径形态：powershell 现在走
    # `_powershell_exe()`（PATH 上找不到就退回系统目录的绝对路径），名字仍是同一个。
    assert [Path(executable).stem.lower() for executable, _ in seen] == [
        "powershell", "taskkill",
    ], seen
    for executable, kwargs in seen:
        assert kwargs.get("encoding") == locale.getpreferredencoding(False), \
            f"{executable} 的解码口径不等于系统代码页"
        assert kwargs.get("errors") == "replace", f"{executable} 未兜住解码异常"


# ------------------------------------------------------------------ 双目标（web / 桌面端）
def test_target_web_keeps_existing_web_command(monkeypatch):
    """① target=web：构造的启动命令与现状完全一致（web 路径行为零变化）。

    必须 ``open_browser=False``：命令带 ``--no-open`` 且要开浏览器时，产品会派生
    一个最长活 90 秒的「等就绪再开浏览器」线程，会逃出用例边界（本用例只验命令）。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_which", lambda name: "dsh" if name == "dsh" else None)
    monkeypatch.setattr(hl, "_supports_no_open", lambda base: True)
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    spawned = []
    monkeypatch.setattr(hl, "_spawn", lambda command, **kwargs: spawned.append(command))

    status, url = hl.launch_harness(target="web", open_browser=False)
    assert status == "started"
    assert spawned == [["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT), "--no-open"]]
    assert url == "http://127.0.0.1:38080"


def test_target_desktop_launches_exe_when_installed(monkeypatch, tmp_path):
    """② target=desktop 且检测到安装：拉起桌面端 exe（不开浏览器、不等就绪）。"""
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)  # 非 Windows CI 上也测 desktop 路径逻辑
    exe = tmp_path / "DeepSeek Harness.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(hl, "desktop_install_path", lambda: exe)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: False)
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    spawned = []
    monkeypatch.setattr(hl, "_spawn_desktop", lambda path: spawned.append(path))
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))

    status, info = hl.launch_harness(target="desktop")
    assert status == "started"
    assert spawned == [exe]
    assert opened == [], "桌面端路径不得打开浏览器"


def test_auto_resolves_to_service_without_probing_desktop(monkeypatch):
    """③ auto → service，且**不再做任何桌面端探测**（安装位/注册表/进程都不看）。

    语义收紧（2026-10，产品口径）：自启的本意是只拉起 dsh 服务，web/desktop
    界面必须是显式选择。旧语义（auto 装上桌面端就拐 desktop）让每次桌宠启动都
    把整个桌面端 GUI 拉起来。把两个探测入口换成会抛的替身：auto 只要碰它们一次
    就是回归。合法/非法/空值一并钉住——非法值照旧回落 auto（= service）。
    """
    from pet import harness_launcher as hl

    def _boom(*args, **kwargs):
        raise AssertionError("auto 不得再探测桌面端（安装位 / 进程枚举）")

    monkeypatch.setattr(hl, "desktop_install_path", _boom)
    monkeypatch.setattr(hl, "desktop_process_running", _boom)

    assert hl.resolve_launch_target("auto") == "service"
    assert hl.resolve_launch_target("") == "service"
    assert hl.resolve_launch_target("  AUTO  ") == "service"
    assert hl.resolve_launch_target("bogus") == "service", "非法值回退 auto（= service）"
    assert hl.resolve_launch_target("service") == "service"
    assert hl.resolve_launch_target("web") == "web"
    assert hl.resolve_launch_target("desktop") == "desktop"


def test_auto_launch_is_headless_service(monkeypatch):
    """③ auto 走 web 启动路径，但强制 headless：不开浏览器、不派生等待线程。

    ``open_browser`` 取默认 True——service 的定义就是「只起服务」，调用方传什么
    都改变不了这一点（自启路径靠这条保证不弹浏览器）。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    threads: list = []
    spawned: list[list[str]] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(hl, "_spawn", lambda command, **kwargs: spawned.append(list(command)))
    monkeypatch.setattr(
        hl.threading, "Thread",
        lambda target=None, daemon=None, **kwargs: threads.append(target),
    )
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT), "--no-open"],
    )

    status, url = hl.launch_harness(target="auto")
    assert status == "started" and url == "http://127.0.0.1:38080"
    assert spawned and spawned[0][1] == "web", "auto 必须照常把 dsh web 服务拉起来"
    assert opened == [], "auto（service）不得打开浏览器"
    assert threads == [], "auto（service）不得派生「等就绪再开页面」线程"


def test_service_target_stays_headless_even_with_open_browser_true(monkeypatch):
    """显式 service 目标：即使调用方传 ``open_browser=True`` 也不开浏览器。

    与 web 目标的判别只在这一格：web + open_browser=True + --no-open 会派生
    等待线程（见 ``test_launch_harness_browser_ownership``），service 不会。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    threads: list = []
    spawned: list[list[str]] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(hl, "_spawn", lambda command, **kwargs: spawned.append(list(command)))
    monkeypatch.setattr(
        hl.threading, "Thread",
        lambda target=None, daemon=None, **kwargs: threads.append(target),
    )
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1", "--port", str(hl.DEFAULT_PORT), "--no-open"],
    )

    status, url = hl.launch_harness(target="service", open_browser=True)
    assert status == "started"
    assert spawned, "service 必须照常起 dsh web 进程"
    assert opened == [] and threads == [], "service 目标必须强制 headless"


def test_service_target_does_not_open_browser_on_reused_instance(monkeypatch):
    """已有实例在线：service 报 already 但不开浏览器（web 目标这里会开）。"""
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    monkeypatch.setattr(
        hl, "_spawn", lambda command: (_ for _ in ()).throw(AssertionError("已有实例不得再拉起"))
    )

    status, url = hl.launch_harness(target="service", open_browser=True)
    assert status == "already" and url == "http://127.0.0.1:38080"
    assert opened == [], "service 复用已有实例时同样不得打开浏览器"


def test_explicit_desktop_not_installed_is_not_found(monkeypatch):
    """显式 desktop + 未安装 → not-found（静默回落 web 会让菜单选择失真）。"""
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_install_path", lambda: None)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: False)
    status, info = hl.launch_harness(target="desktop")
    assert status == "not-found" and info == "desktop"


def test_desktop_already_running_short_circuits(monkeypatch):
    """桌面端进程已在跑 → already，绝不重复拉起（Electron 单实例语义）。

    issue #359 起 ``already`` 要带上「有没有可唤醒的窗口」这一层：只能判到「有
    进程」时按「没有界面」上报（场景 B），不再用含糊的 ``"desktop"`` 把两种
    完全不同的处境混成一句「已在运行」。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: True)
    monkeypatch.setattr(hl, "desktop_processes", lambda: [4241])
    monkeypatch.setattr(hl, "_visible_desktop_windows", lambda pids=None: [])
    monkeypatch.setattr(hl, "_spawn_desktop", lambda path: (_ for _ in ()).throw(AssertionError("不得重复拉起")))
    status, info = hl.launch_harness(target="desktop")
    assert (status, info) == ("already", hl.DESKTOP_ALREADY_NO_WINDOW)


def test_desktop_already_raises_existing_window(monkeypatch, caplog):
    """issue #359 场景 A：窗口在 → 唤起已有窗口，并写可诊断日志。

    过去这一分支只冒一句 6 秒气泡、日志完全静默，用户视角就是「点了没反应」。
    """
    from pet import harness_launcher as hl

    window = hl.DesktopWindow(hwnd=0x1001, pid=4242, title="DeepSeek Harness")
    raised: list = []
    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: True)
    monkeypatch.setattr(hl, "desktop_processes", lambda: [4242])
    monkeypatch.setattr(hl, "_visible_desktop_windows", lambda pids=None: [window])
    monkeypatch.setattr(hl, "_focus_desktop_window", lambda w: raised.append(w) or True)
    monkeypatch.setattr(hl, "_spawn_desktop", lambda path: (_ for _ in ()).throw(AssertionError("不得重复拉起")))

    caplog.set_level("INFO")
    status, info = hl.launch_harness(target="desktop")

    assert (status, info) == ("already", hl.DESKTOP_ALREADY_WINDOW)
    assert raised == [window], "识别到已有窗口就必须尝试还原/前置"
    assert "4242" in caplog.text and "唤起" in caplog.text, (
        "already 分支必须留下 pid 可诊断的日志（issue #359 的排障前提）")


def test_desktop_residual_process_without_window_is_reported(monkeypatch, caplog):
    """issue #359 场景 B：主窗口已关、进程未退 → 专用 info + 日志，绝不重复拉起。

    重复 spawn 在 Electron 单实例语义下只会把请求转给那个正在退出的进程，
    界面照样不出现（还会让用户以为「这次总算拉起」），所以这里只上报。
    """
    from pet import harness_launcher as hl

    exe = Path("E:/Program Files/DSH/DeepSeek Harness.exe")
    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: True)
    monkeypatch.setattr(hl, "desktop_processes", lambda: [4243])
    monkeypatch.setattr(hl, "_visible_desktop_windows", lambda pids=None: [])
    monkeypatch.setattr(hl, "desktop_install_path", lambda: exe)
    monkeypatch.setattr(hl, "_focus_desktop_window", lambda w: (_ for _ in ()).throw(
        AssertionError("没有窗口时不得尝试唤起")))
    monkeypatch.setattr(hl, "_spawn_desktop", lambda path: (_ for _ in ()).throw(AssertionError("不得重复拉起")))

    caplog.set_level("INFO")
    status, info = hl.launch_harness(target="desktop")

    assert (status, info) == ("already", hl.DESKTOP_ALREADY_NO_WINDOW)
    assert "4243" in caplog.text, "残留进程必须留下 pid"
    assert str(exe) in caplog.text, "日志要写清该手动启动哪个程序（不要用户自己找路径）"


def test_desktop_already_window_foreground_refused_is_reported(monkeypatch, caplog):
    """窗口在但系统拒绝抢前台（Windows 前台锁）→ 不能谎报「已唤起」。"""
    from pet import harness_launcher as hl

    window = hl.DesktopWindow(hwnd=0x1002, pid=4244, title="DeepSeek Harness")
    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: True)
    monkeypatch.setattr(hl, "desktop_processes", lambda: [4244])
    monkeypatch.setattr(hl, "_visible_desktop_windows", lambda pids=None: [window])
    monkeypatch.setattr(hl, "_focus_desktop_window", lambda w: False)
    monkeypatch.setattr(hl, "_spawn_desktop", lambda path: (_ for _ in ()).throw(AssertionError("不得重复拉起")))

    caplog.set_level("INFO")
    status, info = hl.launch_harness(target="desktop")

    assert (status, info) == ("already", hl.DESKTOP_ALREADY_UNRAISED)
    assert any(record.levelname == "WARNING" for record in caplog.records), (
        "抢前台失败是要用户自己动手的情形，日志级别不能是 INFO")


def test_self_launched_desktop_never_killed_on_exit(monkeypatch):
    """④ desktop 由 pet 拉起后，退出收口**完全不碰**终止链路（只登记不终止）。

    消融判别：desktop 分支连身份核验都不该做——命中
    ``process_command_line`` / ``is_running_pid`` / ``_terminate_process_tree``
    任一个，就说明它掉进了 web 的收口路径（那才是会误杀用户主力应用的那条路）。
    """
    from pet import harness_launcher as hl

    touched: list[str] = []

    def _touch(name: str, result):
        def _stub(*args, **kwargs):
            touched.append(name)
            return result
        return _stub

    # 构造一个「活着的自拉起 desktop」登记：真 Popen 句柄由假子进程替身担任
    class _FakeProc:
        pid = 424242
        def poll(self):
            return None

    monkeypatch.setattr(hl, "_terminate_process_tree", _touch("_terminate_process_tree", True))
    monkeypatch.setattr(hl, "is_running_pid", _touch("is_running_pid", True))
    monkeypatch.setattr(
        hl, "process_command_line", _touch("process_command_line", "DeepSeek Harness.exe"))

    with hl._OWNERSHIP_LOCK:
        hl._SELF_LAUNCHED_PIDS.clear()
        hl._SELF_LAUNCHED_KIND.clear()
        hl._LAUNCHED_CHILDREN.clear()
        hl._LAUNCHED_CHILDREN.append(_FakeProc())
        hl._record_self_launched(424242, kind="desktop")
    try:
        terminated = hl.stop_self_launched_harness()
        assert terminated == [], "desktop 自拉起登记不得被退出收口终止"
        assert touched == [], f"desktop 分支不得触及任何核验/终止边界：{touched}"
        assert 424242 in hl._SELF_LAUNCHED_PIDS, "登记保留（可考），只是不杀"
    finally:
        with hl._OWNERSHIP_LOCK:
            hl._SELF_LAUNCHED_PIDS.clear()
            hl._SELF_LAUNCHED_KIND.clear()
            hl._LAUNCHED_CHILDREN.clear()


def test_dead_desktop_registration_is_forgotten(monkeypatch):
    """desktop 登记的子进程已退出（用户关了桌面端）→ 销登记，不累积死 pid。

    「不杀」不等于「不管」：收口顺序必须是「先按句柄判死销记，再对活 desktop
    跳过终止」；反了的话每次退出都留一条永不消费的死 pid。
    """
    from pet import harness_launcher as hl

    touched: list[str] = []
    monkeypatch.setattr(
        hl, "_terminate_process_tree",
        lambda pid, proc=None: touched.append("_terminate_process_tree") or True)

    class _DeadProc:
        pid = 424244
        def poll(self):
            return 0  # 桌面端已被用户关掉

    with hl._OWNERSHIP_LOCK:
        hl._SELF_LAUNCHED_PIDS.clear()
        hl._SELF_LAUNCHED_KIND.clear()
        hl._LAUNCHED_CHILDREN.clear()
        hl._LAUNCHED_CHILDREN.append(_DeadProc())
        hl._record_self_launched(424244, kind="desktop")
    try:
        terminated = hl.stop_self_launched_harness()
        assert hl._SELF_LAUNCHED_PIDS == [], "已退出的 desktop 登记必须销掉（不累积死 pid）"
        assert terminated == [] and touched == [], "销登记不是终止，绝不发终止命令"
    finally:
        with hl._OWNERSHIP_LOCK:
            hl._SELF_LAUNCHED_PIDS.clear()
            hl._SELF_LAUNCHED_KIND.clear()
            hl._LAUNCHED_CHILDREN.clear()


def test_spawn_desktop_registers_kind_desktop(monkeypatch, tmp_path):
    """真 ``_spawn_desktop`` 的登记语义：pid 入表且 kind=desktop（「不杀」的依据）。"""
    from pet import harness_launcher as hl

    exe = tmp_path / "DeepSeek Harness.exe"
    exe.write_bytes(b"MZ")

    class _RealFakeProc(hl.subprocess.Popen):
        def __init__(self):
            self.pid = 424245
        def poll(self):
            return None

    monkeypatch.setattr(hl.subprocess, "Popen", lambda command, **kw: _RealFakeProc())
    with hl._OWNERSHIP_LOCK:
        hl._SELF_LAUNCHED_PIDS.clear()
        hl._SELF_LAUNCHED_KIND.clear()
        hl._LAUNCHED_CHILDREN.clear()
    try:
        hl._spawn_desktop(exe)
        assert hl._SELF_LAUNCHED_PIDS == [424245]
        assert hl._SELF_LAUNCHED_KIND.get(424245) == "desktop", "kind 错记会让收口误杀桌面端"
    finally:
        with hl._OWNERSHIP_LOCK:
            hl._SELF_LAUNCHED_PIDS.clear()
            hl._SELF_LAUNCHED_KIND.clear()
            hl._LAUNCHED_CHILDREN.clear()


# ------------------------------------------------------------------ 桌面端安装探测
def test_registry_display_name_accepts_bounded_version_suffix():
    """卸载项 DisplayName 实测为「DeepSeek Harness 0.2.0-rc.2」：只认全名会让
    自定义安装位（默认位不存在时的唯一一路）永远探测不到。版本后缀受约束接受。"""
    from pet import harness_launcher as hl

    assert hl._display_name_matches("DeepSeek Harness") is True
    assert hl._display_name_matches("  DeepSeek Harness 0.2.0-rc.2  ") is True
    assert hl._display_name_matches("DeepSeek Harness 1.0") is True
    # 放宽成「前缀相同」会误认别的程序：只接受后面跟版本号（数字开头）的形态
    assert hl._display_name_matches("DeepSeek Harness Helper") is False
    assert hl._display_name_matches("DeepSeek HarnessX 1.0") is False
    # 只有空白差异仍是同一个产品（两侧 strip 后等价）
    assert hl._display_name_matches("DeepSeek Harness ") is True
    assert hl._display_name_matches("") is False
    assert hl._display_name_matches(None) is False


def test_registry_display_icon_strips_icon_index():
    """DisplayIcon 形如 ``"C:\\...\\DeepSeek Harness.exe",0``：不剥索引会拼出带
    ``,0`` 的假路径，``is_file()`` 永远为假。"""
    from pet import harness_launcher as hl

    exe = r"C:\Program Files\DeepSeek Harness\DeepSeek Harness.exe"
    assert hl._strip_icon_index(f'"{exe}",0') == exe
    assert hl._strip_icon_index(f"{exe},0") == exe
    assert hl._strip_icon_index(f"{exe},-1") == exe
    assert hl._strip_icon_index(exe) == exe
    assert hl._strip_icon_index(f"{exe},") == f"{exe},"
    assert hl._strip_icon_index(r"C:\x\a,0.exe") == r"C:\x\a,0.exe"
    assert hl._strip_icon_index("") == ""


def test_registry_probe_finds_versioned_name_and_icon_path(tmp_path, monkeypatch):
    """端到端（winreg 替身）：DisplayName 带版本 + 只有 DisplayIcon（带 ``,0``）→ 命中 exe。"""
    import sys
    import types

    from pet import harness_launcher as hl

    exe = tmp_path / "DeepSeek Harness.exe"
    exe.write_bytes(b"MZ")

    class _Key:
        def __init__(self, subs=(), values=None):
            self._subs = list(subs)
            self._values = dict(values or {})
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False

    sub_key = _Key(values={
        "DisplayName": "DeepSeek Harness 0.2.0-rc.2",
        "InstallLocation": "",
        "DisplayIcon": f'"{exe}",0',
    })
    root_key = _Key(subs=["DeepSeekHarness"])

    fake = types.ModuleType("winreg")
    fake.HKEY_CURRENT_USER = 1
    fake.HKEY_LOCAL_MACHINE = 2
    fake.OpenKey = lambda root, path: root_key if isinstance(root, int) else sub_key
    fake.QueryInfoKey = lambda key: (len(key._subs), 0, 0)
    fake.EnumKey = lambda key, i: key._subs[i]
    def _query_value(key, name):
        if name not in key._values:
            raise OSError(f"missing {name}")
        return key._values[name], 6
    fake.QueryValueEx = _query_value

    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setitem(sys.modules, "winreg", fake)

    assert hl._desktop_exe_from_registry() == exe


def test_desktop_unsupported_platform_keeps_web_default(monkeypatch):
    """非 Windows（本轮不支持桌面端）：auto 走 service，显式 desktop 明确报不支持。

    占位实现曾把 macOS 的 ``/Applications/*.app`` 目录当成桌面端可执行文件：
    auto 会拐到 desktop、然后 Popen 一个目录。能力位钉死后不许回归；auto 现已
    统一落到 service（与平台无关，非 Windows 只是「更不可能拐到 desktop」）。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", False)
    assert hl.desktop_install_path() is None
    assert hl.desktop_processes() == []
    assert hl.desktop_process_running() is False
    assert hl.resolve_launch_target("auto") == "service", "auto 恒为 service（不探测桌面端）"
    assert hl.resolve_launch_target("desktop") == "desktop"
    assert hl.launch_harness(target="desktop") == ("unsupported", "desktop")


def test_already_running_never_opens_a_page_after_cancel(monkeypatch):
    """取消闸必须在「已有实例」这条**无需拉起**的路径上同样生效。

    旧实现只在 ``_spawn`` 之前问 cancel_check：自动拉起（随桌宠启动）在关机/会话
    结束窗口里命中「已有实例」时会照样打开浏览器页面 —— 取消对这条没有 spawn
    目标的分支完全无效，用户已经关掉的东西又被推到面前。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "_web_auth_required", lambda url: False)
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)

    def _no_spawn(command, **kwargs):  # pragma: no cover - 已有实例不应 spawn
        raise AssertionError("已有实例运行时不应再 spawn")

    monkeypatch.setattr(hl, "_spawn", _no_spawn)

    status, url = hl.launch_harness(target="web", cancel_check=lambda: True)

    assert status == "aborted", f"取消命中却报 {status}"
    assert url == "http://127.0.0.1:38080"
    assert opened == [], "取消命中后不得打开任何页面"


def test_desktop_aborts_when_cancel_check_hits(monkeypatch, tmp_path):
    """desktop 直接路径的 abort 闸：cancel_check 命中 → aborted，绝不 spawn。

    回归（2026-10 双目标尾项）：app 的 cancel_check 原来只认退出/会话结束标记，
    「探测期间用户把开关关掉」不算数——desktop 路径上这一格的代价是真弹出一个
    用户刚说不想要的 GUI 窗口（web 路径只是多一个后台 node）。
    """
    from pet import harness_launcher as hl

    exe = tmp_path / "DeepSeek Harness.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_install_path", lambda: exe)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: False)
    spawned: list = []
    monkeypatch.setattr(hl, "_spawn_desktop", lambda path: spawned.append(path))

    assert hl.launch_harness(target="desktop", cancel_check=lambda: True) == ("aborted", "desktop")
    assert spawned == [], "abort 路径绝不 spawn 桌面端"


def test_self_launched_web_still_collected(monkeypatch):
    """对照：web 自拉起登记照旧被收口终止（原行为不破）。"""
    from pet import harness_launcher as hl

    killed = []
    def _fake_terminate(pid, proc=None):
        killed.append(pid)
        if proc is not None:
            proc.dead = True
        return True
    monkeypatch.setattr(hl, "_terminate_process_tree", _fake_terminate)
    monkeypatch.setattr(hl, "is_running_pid", lambda pid: True)
    monkeypatch.setattr(hl, "process_command_line", lambda pid: "node dsh web --port 38080")
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: "node.exe")

    class _FakeProc:
        pid = 424243
        dead = False
        def poll(self):
            # 存活直到被终止（收口链路：存活复核 → 终止 → poll 确认死亡）
            return 0 if self.dead else None

    with hl._OWNERSHIP_LOCK:
        hl._SELF_LAUNCHED_PIDS.clear()
        hl._SELF_LAUNCHED_KIND.clear()
        hl._LAUNCHED_CHILDREN.clear()
        hl._LAUNCHED_CHILDREN.append(_FakeProc())
        hl._record_self_launched(424243, kind="web")
    try:
        terminated = hl.stop_self_launched_harness()
        assert 424243 in terminated, "web 自拉起登记必须照常收口"
    finally:
        with hl._OWNERSHIP_LOCK:
            hl._SELF_LAUNCHED_PIDS.clear()
            hl._SELF_LAUNCHED_KIND.clear()
            hl._LAUNCHED_CHILDREN.clear()


# ------------------------------------------------------- issue #381：401 与认证链接
# dsh web 的浏览器鉴权是两步：一次性 launch token（只打印在 stdout）换 30 天签名
# cookie；裸地址只有在浏览器已有有效 cookie 时才 200，否则恒 401 + 一行
# "dsh web authentication required"。桌宠过去在端口一通就开裸地址，于是全新安装 /
# 换浏览器 / 清 cookie / 满 30 天必然进不去（issue #381）。以下用例钉两条契约：
# ①新起实例从子进程 stdout 取认证链接直接打开；②复用已有实例时先问一句「还认不认」，
# 要重新认证就如实上报，绝不再开一张打不开的页面。


class _FakeDshWeb:
    """本地假 dsh web（真套接字）：``/`` 按给定状态码应答，并记下收到的请求。"""

    def __init__(self, status: int):
        self.status = int(status)
        self.requests: list[dict] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server 的约定名
                outer.requests.append(
                    {"path": self.path, "cookie": self.headers.get("Cookie")})
                self.send_response(outer.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):  # 静音：别把请求打到 stderr
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def test_web_auth_probe_only_treats_401_as_reauthentication():
    """预探只认 401：200 = cookie 仍有效；连不上既不是「需要认证」也不是「没问题」。

    顺带钉住凭据纪律：预探只发一个裸 GET（`/`、无 query、不带 Cookie），不读响应体
    ——判定只需要首个状态码，认证页正文没必要进内存。
    """
    from pet import harness_launcher as hl

    with _FakeDshWeb(401) as server:
        assert hl._web_auth_required(server.url) is True
        assert server.requests[0]["path"] == "/"
        assert server.requests[0]["cookie"] is None, "预探不得夹带任何 cookie"

    with _FakeDshWeb(200) as server:
        assert hl._web_auth_required(server.url) is False

    # 端口没人监听（连不上）：未知 ≠ 需要认证——不能因为服务刚停就改走「要认证」分支
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    assert hl._web_auth_required(f"http://127.0.0.1:{closed_port}") is False
    assert hl._web_auth_required("http://127.0.0.1:?token=broken") is False


def test_bare_entry_status_reports_the_code_the_page_would_show():
    """等待线程按状态码分档（>= 400 = 死页）：预探必须把码原样交出来。

    只回答「是不是 401」不够——已开页面的死活也要按同一个事实判，所以判定缝只有
    一个 ``_bare_entry_status``。探不到（连不上 / URL 非法）必须是 ``None``：那既不是
    「要认证」，也不是「明确 >= 400」。
    """
    from pet import harness_launcher as hl

    for code in (200, 401, 404, 500):
        with _FakeDshWeb(code) as server:
            assert hl._bare_entry_status(server.url) == code

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    assert hl._bare_entry_status(f"http://127.0.0.1:{closed_port}") is None
    assert hl._bare_entry_status("http://127.0.0.1:?token=broken") is None


def test_reuse_branch_reports_needs_auth_instead_of_opening_dead_page(monkeypatch, caplog):
    """复用已有实例但它要求重新认证：不开那张 401 页面，如实上报 needs-auth。

    issue #381 的「复用分支无法自愈」：桌宠拿不到别的进程的 token，也不该假设浏览器
    里一定有 cookie。裸地址过去只是把用户送到一行纯文本，没有入口也没有解释。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {})  # 别的用例的缓存不得串味

    with _FakeDshWeb(401) as server:
        status, info = hl.launch_harness(port=server.port, target="web")

    assert status == "needs-auth"
    assert info == f"http://127.0.0.1:{server.port}", "回报仍是那个实例的地址"
    assert opened == [], "要求重新认证时不得打开打不开的页面"
    assert all("token=" not in rec.getMessage() for rec in caplog.records), \
        "日志里不得出现 token 原文"


def test_reuse_branch_still_opens_bare_url_when_cookie_valid(monkeypatch):
    """浏览器 cookie 仍有效（`/` 回 200）：照旧直接开裸地址，不加任何一步。"""
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)

    with _FakeDshWeb(200) as server:
        status, info = hl.launch_harness(port=server.port, target="web")

    assert (status, info) == ("already", f"http://127.0.0.1:{server.port}")
    assert opened == [f"http://127.0.0.1:{server.port}"]


def test_reuse_branch_keeps_old_behaviour_when_probe_cannot_answer(monkeypatch):
    """预探本身出错（这里模拟连接抛 OSError）：按旧行为开裸地址，不新增死路。"""
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {})

    def _boom(*args, **kwargs):
        raise OSError("connect failed")

    monkeypatch.setattr(hl.http.client, "HTTPConnection", _boom)
    status, url = hl.launch_harness(port=38080, target="web")
    assert status == "already"
    assert opened == ["http://127.0.0.1:38080"]


def test_reuse_branch_reuses_token_captured_earlier_in_this_process(monkeypatch):
    """本进程拉起过的实例又要求认证：直接递上当初那个链接，不必重启服务。

    重启 dsh web 会打断用户跑着的会话，所以能复用就复用。token 只在内存里
    （``_RECENT_TOKEN_URLS``），进程退出即消失；实例重启后 token 失效，因此命中前
    必须复核它还能被服务端认账。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)

    with _FakeDshWeb(401) as server:  # 裸地址要认证
        token_url = f"{server.url}/?token=remembered-token"
        monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS",
                            {f"127.0.0.1:{server.port}": token_url})
        # 服务端认账（这里用 303 形态的假探测，避免再起第二个服务）
        monkeypatch.setattr(hl, "_first_status",
                            lambda url: 303 if url == token_url else 401)
        status, info = hl.launch_harness(port=server.port, target="web")

    assert (status, info) == ("already", f"http://127.0.0.1:{server.port}")
    assert opened == [token_url], "能复用就不要再让用户重启服务"


def test_reuse_branch_rejects_stale_remembered_token(monkeypatch):
    """内存里的旧 token 已被服务端拒（重启过 / 过期）：照样走「需要重新认证」。"""
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    monkeypatch.setattr(hl, "_first_status", lambda url: 401)  # 裸地址与 token 都拒

    with _FakeDshWeb(401) as server:
        monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS",
                            {f"127.0.0.1:{server.port}": f"{server.url}/?token=stale"})
        status, _info = hl.launch_harness(port=server.port, target="web")

    assert status == "needs-auth"
    assert opened == []


def _capture_wait_thread(monkeypatch, hl):
    """把 launch_harness 派生的等待线程换成可手跑的闭包（收集 target）。

    后台擦除线程（``_TOKEN_SCRUBBER_THREAD_NAME``）不在这里覆盖：它跟着**子进程**的
    寿命走，本组用例用假进程跑不出真实的退出边界，见文件末尾「token 全生命周期擦除」
    那一族的真实子进程用例。
    """
    targets: list = []

    def _thread(target=None, daemon=None, name=None, **kwargs):
        if name == getattr(hl, "_TOKEN_SCRUBBER_THREAD_NAME", None):
            return SimpleNamespace(start=lambda: None, join=lambda timeout=None: None)
        return SimpleNamespace(start=lambda: targets.append(target))

    monkeypatch.setattr(hl.threading, "Thread", _thread)
    return targets


def test_wait_and_open_opens_token_url_from_child_stdout(monkeypatch, caplog):
    """新起实例：子进程 stdout 里的 token 链接就是浏览器该打开的地址。

    这正是 dsh 给宿主准备的唯一通道（``--no-open`` 下它不自己开页面），过去被
    DEVNULL 丢掉了，于是用户拿到一张 401 页。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )

    def fake_spawn(command, capture=None):
        assert capture is not None, "web + --no-open 必须要求捕获子进程 stdout"
        capture.feed(b"[plugin] whale-memory ready\n")
        capture.feed(b"dsh web: http://127.0.0.1:38999/?token=abc-DEF_123\n")

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    targets = _capture_wait_thread(monkeypatch, hl)

    status, url = hl.launch_harness(port=38999, target="web")
    assert status == "started" and url == "http://127.0.0.1:38999"
    assert len(targets) == 1
    targets[0]()  # 直跑等待线程体：首拍即捕获 token，走不到端口宽限分支
    assert opened == ["http://127.0.0.1:38999/?token=abc-DEF_123"]
    assert all("token=" not in rec.getMessage() for rec in caplog.records), \
        "认证链接只能交给浏览器，不得写进日志"


def test_wait_and_open_never_opens_token_of_another_port(monkeypatch):
    """别家 authority 的 token 一律不认：裸地址还能进就开本端口的裸地址。"""
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    ready = {"on": False}  # 拉起时端口还没通，等待期间才就绪
    monkeypatch.setattr(hl, "is_running", lambda port=None: ready["on"])
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: 200)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    clock = _FakeClock()  # 开过页面后还要盯一个宽限期（只擦不开），不能真睡
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))

    def fake_spawn(command, capture=None):
        capture.feed(b"dsh web: http://127.0.0.1:3080/?token=foreign\n")

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    ready["on"] = True
    targets[0]()
    assert opened == ["http://127.0.0.1:38999"], "只能开本端口的地址"


def test_wait_and_open_opens_bare_url_at_once_when_it_still_works(monkeypatch):
    """裸地址还能进（浏览器 cookie 仍有效 / 这版 dsh 不要认证）：照旧立刻打开。

    这条是老行为的保护带：不要为了修 401 让所有用户都白等一个宽限期。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    probed: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    ready = {"on": False}  # 拉起时端口还没通（走新起分支），等待期间才就绪
    monkeypatch.setattr(hl, "is_running", lambda port=None: ready["on"])
    monkeypatch.setattr(
        hl, "_bare_entry_status", lambda url: probed.append(url) and 200)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    monkeypatch.setattr(hl, "_spawn", lambda command, capture=None: None)
    clock = _FakeClock()  # 首拍就开页面；之后的「只擦不开」宽限期用假时钟走完
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    ready["on"] = True
    targets[0]()
    assert opened == ["http://127.0.0.1:38999"]
    assert probed == ["http://127.0.0.1:38999"]
    assert hl._POLL_TOKEN_SECONDS in clock.sleeps, "页面开过之后仍要在快档上盯迟到链接"


def test_wait_and_open_waits_out_the_grace_then_gives_up_when_auth_required(
        monkeypatch, caplog):
    """裸地址确实 401 且等不到 token：宽限期满也不开那张死页，只留一条警告。"""
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    ready = {"on": False}
    monkeypatch.setattr(hl, "is_running", lambda port=None: ready["on"])
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: 401)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    monkeypatch.setattr(hl, "_spawn", lambda command, capture=None: None)
    clock = itertools.count(0.0, 1.0)
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=lambda: next(clock), sleep=lambda seconds: None))
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    ready["on"] = True
    targets[0]()
    assert opened == [], "已知会 401 的页面不必再开一次"
    assert any("401" in rec.getMessage() for rec in caplog.records), \
        "放弃时要在日志里说清原因"


def test_stdout_capture_waits_for_whole_lines_and_prefers_latest():
    """stdout 切片契约：只认完整行（半行等下一块）、一批多条取最后一条。"""
    from pet import harness_launcher as hl

    capture = hl._StdoutCapture()
    capture.feed(b"dsh web: http://127.0.0.1:38999/?tok")
    assert capture.token_url() is None, "半行不能当完整链接"

    capture.feed(b"en=partial\n")
    assert capture.token_url() == "http://127.0.0.1:38999/?token=partial"

    capture.feed(b"dsh web: http://127.0.0.1:38999/?token=old\n")
    capture.feed(b"dsh web: http://127.0.0.1:38999/?token=new\n")
    assert capture.token_url() == "http://127.0.0.1:38999/?token=new"

    capture.feed(b"[plugin] unrelated line\n")
    assert capture.token_url() == "http://127.0.0.1:38999/?token=new", \
        "后续无关输出不得冲掉已捕获的链接"


def test_spawn_gives_child_stdout_a_sink_that_outlives_the_pet(tmp_path, monkeypatch):
    """子进程 stdout 落到数据目录的日志文件，且抓到的认证链接会被就地擦掉。

    为什么不是管道（那样 token 连磁盘都不碰）：桌宠退出会关掉管道读端，子进程下一次
    写 stdout 直接 EPIPE 崩掉，而 dsh 按设计要活过桌宠。本机实测 node v22.23.2：
    读端关闭后 ``Error: EPIPE: broken pipe`` → 退出码 1。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_probe_cache_path",
                        lambda: tmp_path / "harness_probe_cache.json")
    log_path = hl._stdout_log_path()
    seen: dict = {}

    class _FakeProc:
        pid = 424242

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        seen.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(hl.subprocess, "Popen", fake_popen)
    capture = hl._StdoutCapture()
    hl._spawn(["dsh", "web"], capture=capture)

    sink = seen["stdout"]
    assert sink is not hl.subprocess.DEVNULL, "要开界面时必须接住 stdout"
    assert getattr(sink, "name", sink) == str(log_path), "stdout 必须落在日志文件上"
    assert sink.closed, "父侧句柄必须在 Popen 后立刻关闭"
    assert capture.scan() is None, "日志还没内容时扫描不产生链接"

    # 子进程写日志 → 扫描抓到链接 → 同一行被就地擦掉（文件长度不变）
    announce = (b"[plugin] whale-memory ready\n"
                b"dsh web: http://127.0.0.1:38999/?token=abc-DEF_123\n")
    log_path.write_bytes(announce)
    assert capture.scan() == "http://127.0.0.1:38999/?token=abc-DEF_123"
    after = log_path.read_bytes()
    assert b"token=abc-DEF_123" not in after, "认证链接不得长期留在日志里"
    assert b"whale-memory ready" in after, "其余运行日志照旧保留（便于排查）"
    assert len(after) == len(announce), "擦除是等长替换，不动子进程的写偏移"

    # 不传 capture 的路径（只起服务/自启）保持 DEVNULL：不写盘
    hl._spawn(["dsh", "web"])
    assert seen["stdout"] is hl.subprocess.DEVNULL
    assert log_path.read_bytes() == after, "只起服务的路径不该再动这份日志"


def test_capture_without_a_log_sink_reads_nothing(tmp_path, monkeypatch):
    """数据目录不可写（``_spawn`` 回落 DEVNULL）：不许去读上一次留下的旧日志。

    否则磁盘上的旧 token 会被当成这次实例的链接打开——用户到手还是一个 401 死页。
    """
    from pet import harness_launcher as hl

    stale = tmp_path / "harness-web-stdout.log"
    stale.write_bytes(b"dsh web: http://127.0.0.1:38080/?token=stale-from-last-run\n")
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: stale)

    capture = hl._StdoutCapture()  # 没有 attach ⇒ 不认文件
    assert capture.scan() is None
    # 对照：真的 attach 过才读
    capture.attach(stale)
    assert capture.scan() == "http://127.0.0.1:38080/?token=stale-from-last-run"


def test_gui_explains_reauthentication_instead_of_opening_page(monkeypatch):
    """菜单入口拿到 needs-auth：弹可操作说明，浏览器一次都不开。"""
    from PySide6.QtWidgets import QApplication

    from pet import harness_launcher as hl

    app = QApplication.instance() or QApplication([])
    notified: list = []
    opened: list[str] = []
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda *a, **kw: ("needs-auth", "http://127.0.0.1:38080"))
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "_notify_web_needs_auth", lambda parent: notified.append(parent))

    class _Pet:
        def show_bubble(self, text, duration=0):
            pass

    pet = _Pet()
    hl.launch_harness_gui(pet, action="start", target="web")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not notified:
        app.processEvents()
        time.sleep(0.01)
    assert notified == [pet], "需要重新认证时必须给出可操作提示"
    assert opened == [], "提示之外不得再去开那张 401 页面"
    del app


def test_needs_auth_notice_names_the_recovery_path():
    """提示文案必须同时说清「现在什么状态」与「我该点哪里」，且不含凭据字样。"""
    from pet import harness_launcher as hl

    text, body = hl._WEB_NEEDS_AUTH_NOTICE
    assert "重新认证" in text
    assert "重启服务" in body, "必须指出可操作入口（菜单项名）"
    assert "30" in body, "说明 cookie 有效期，否则用户不知道多久会再犯"
    assert "token" not in body.lower(), "提示文案不得出现凭据字样"


# ------------------------------------------------- 认证书的最小暴露口径（token）
# 桌宠接住的一次性 launch token 能换 30 天浏览器 cookie，所以它只有一条合法去向：
# 拼成认证 URL 交给浏览器。日志、异常、回报文本里一个字符都不许出现。
#
# 真实泄漏点不是假设：Windows 上 ``webbrowser.open`` 走 ``os.startfile``，失败时抛的
# OSError 会把 URL 当 filename 写进消息（本机实测 ``[WinError 2] 系统找不到指定的
# 文件。: '<path>'``），而 GUI 的 worker 把 ``str(exc)`` 原样塞进
# ``QMessageBox.critical(f"操作失败：{info}")``——用户截一张图发 issue，就等于把
# 一次性凭据公开了。

_SECRET = "abc-DEF_123.secret"


def _diagnostic_text(caplog) -> str:
    """日志记录的**完整**诊断文本：含 exc_info 的 traceback，不只是 getMessage。"""
    formatter = logging.Formatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


class _FakeClock:
    """可推进的假时钟：sleep 推进时间，并记下每次睡的秒数（用于钉轮询档位）。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_browser_open_failure_never_leaks_the_token_into_logs_or_the_report(
        monkeypatch, caplog):
    """浏览器打不开时，token 不许经异常消息漏进日志或回报文本。

    回报文本 ``info`` 会被调用方放进错误框（``操作失败：{info}``），日志会被用户
    贴进 issue——两处都不能出现 token 原文。
    """
    from pet import harness_launcher as hl

    token_url = f"http://127.0.0.1:38999/?token={_SECRET}"

    def explode(url):
        raise OSError(2, "系统找不到指定的文件。", url)  # os.startfile 的真实形态

    monkeypatch.setattr(hl.webbrowser, "open", explode)
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {"127.0.0.1:38999": token_url})
    monkeypatch.setattr(
        hl, "_first_status", lambda url: 303 if url == token_url else 401)
    caplog.set_level("DEBUG")

    status, info = hl.launch_harness(port=38999, target="web")

    assert _SECRET not in info, "回报文本会进错误框，不许带 token"
    assert _SECRET not in _diagnostic_text(caplog), "日志（含 traceback）不许带 token"
    assert status == "error", "打不开浏览器要如实报失败，不能假装已经打开"


def test_wait_thread_swallows_browser_failure_without_leaking_token(
        monkeypatch, caplog, capsys):
    """等待线程里浏览器打不开：不许把异常抛给线程（会打到 stderr），也不许带 token。"""
    from pet import harness_launcher as hl

    token_url = f"http://127.0.0.1:38999/?token={_SECRET}"

    def explode(url):
        raise OSError(2, "系统找不到指定的文件。", url)

    monkeypatch.setattr(hl.webbrowser, "open", explode)
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )

    def fake_spawn(command, capture=None):
        capture.feed(f"dsh web: {token_url}\n".encode())

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    targets = _capture_wait_thread(monkeypatch, hl)
    caplog.set_level("DEBUG")

    hl.launch_harness(port=38999, target="web")
    targets[0]()  # 首拍即捕获 token；浏览器抛异常也必须在这里被吞掉

    assert _SECRET not in _diagnostic_text(caplog), "日志（含 traceback）不许带 token"
    assert _SECRET not in capsys.readouterr().err, "线程里不许把异常打到 stderr"


def test_wait_thread_wipes_a_half_written_token_line_left_on_disk(
        monkeypatch, tmp_path):
    """进程恰在两次扫描之间退出：半行认证链接留在日志里，等待收尾必须擦掉。

    ``scan`` 只消费完整行（写了一半的 URL 不算链接），所以这条尾巴只能由收尾那一遍
    处理；否则数据目录里会永久留一段足以拼出 token 的字节（inv-381 已如实登记这个窗口）。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    half = b"[plugin] ready\ndsh web: http://127.0.0.1:38999/?token=half-written"
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: log)
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )

    def fake_spawn(command, capture=None):
        log.write_bytes(half)
        capture.attach(log)

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    clock = _FakeClock()
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    targets[0]()  # 端口始终不通 → 走到就绪超时后返回（收尾那一遍必须擦）

    after = log.read_bytes()
    assert b"token=half-written" not in after, "半行 token 不许留在磁盘上"
    assert b"[plugin] ready" in after, "其余运行日志照旧保留（排查用）"


def test_token_wait_polls_tightly_only_after_the_port_is_up(monkeypatch, caplog):
    """token 的落盘暴露窗口 = 两次扫描的间隔：端口一通就切到 50 ms 档。

    端口没通时 token 不可能存在（dsh 在 bind 之后才打印链接），这段维持便宜的 0.5 s；
    一旦确认 401（等 token），暴露窗口从 500 ms 压到 50 ms。实测一次 ``scan()`` 常态
    约 0.1 ms ⇒ 50 ms 档 = 2 ms/s（约 0.2% 的一个后台线程）。
    """
    from pet import harness_launcher as hl

    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: 401)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    monkeypatch.setattr(hl, "_spawn", lambda command, capture=None: None)
    clock = _FakeClock()
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))
    # 1 秒后才就绪：之前走 0.5 s 档，之后就绪 + 401 走 50 ms 档
    monkeypatch.setattr(hl, "is_running", lambda port=None: clock.now >= 1.0)
    caplog.set_level("DEBUG")
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    targets[0]()

    assert opened == []
    assert clock.sleeps[0] == hl._POLL_PORT_SECONDS, "端口没通时按 0.5 s 轮询"
    assert set(clock.sleeps) == {hl._POLL_PORT_SECONDS, hl._POLL_TOKEN_SECONDS}, \
        "只允许两档：等端口 0.5 s / 等 token 50 ms"
    assert clock.sleeps[-1] == hl._POLL_TOKEN_SECONDS, "确认 401 后必须切快档"
    assert clock.sleeps.count(hl._POLL_TOKEN_SECONDS) >= 10, \
        "宽限期内的每一拍都该在快档上"


def test_redaction_keeps_the_address_and_drops_the_credential():
    """脱敏只抹凭据值，保留能定位问题的地址与参数名。"""
    from pet import harness_launcher as hl

    redacted = hl._redact(f"http://127.0.0.1:38080/?token={_SECRET}&lang=zh")
    assert _SECRET not in redacted
    assert "127.0.0.1:38080" in redacted and "token=***" in redacted
    plain = "http://127.0.0.1:38080/"
    assert hl._redact(plain) == plain, "没有凭据的文本原样返回"


def test_late_token_after_the_page_opened_is_still_scrubbed(monkeypatch, tmp_path):
    """页面已经开了、认证链接**迟到**：那一行也必须被擦掉，且不许再开第二个页面。

    本机实测（dsh 0.1.5-rc.2，见 docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md）：
    端口就绪时裸地址回 404（不是 401），于是等待线程立刻打开裸地址就退出了；而 dsh 在
    就绪后 **6.7~7.3 秒**才打印认证链接——那一行落进日志就再也没人擦。所以「已经开过
    页面」之后仍要盯一个宽限期。

    这条钉的是**页面本身是活的**（2xx）那一档：只擦不开，不再多开一次。
    裸地址回 4xx/5xx 的那一档见下面「补开一次」那一族用例。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    token_url = f"http://127.0.0.1:38999/?token={_SECRET}"
    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: log)
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {})
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: 200)  # 裸地址能进
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    clock = _FakeClock()
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))
    monkeypatch.setattr(hl, "is_running", lambda port=None: clock.now >= 1.0)

    def fake_spawn(command, capture=None):
        log.write_bytes(b"[plugin] ready\n")
        capture.attach(log)

        # 就绪 7 秒后才打印认证链接（实测滞后区间）；用 sleep 的推进来模拟
        original_sleep = clock.sleep

        def sleep_then_announce(seconds):
            before = clock.now
            original_sleep(seconds)
            if before < 8.0 <= clock.now:
                with open(log, "ab") as fh:
                    fh.write(f"dsh web: {token_url}\n".encode())

        monkeypatch.setattr(hl.time, "sleep", sleep_then_announce)

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    targets[0]()

    assert opened == ["http://127.0.0.1:38999"], "开过裸地址就够了，不该再开第二个页面"
    assert clock.now >= 8.0, "开过页面之后仍要盯一段时间，否则迟到的 token 没人擦"
    assert _SECRET.encode() not in log.read_bytes(), "迟到的认证链接也必须擦掉"
    assert b"[plugin] ready" in log.read_bytes(), "其余运行日志照旧保留"
    assert hl._RECENT_TOKEN_URLS.get("127.0.0.1:38999"), \
        "迟到抓到也算抓到：留给下一次点菜单复用"


# ------------------------------------------- 迟到的认证链接：裸地址是死页时补开一次
_BARE_ENTRY = "http://127.0.0.1:38999"


def _late_token_run(monkeypatch, tmp_path, *, bare_status, announcements):
    """新起一个假 dsh web：端口 1 秒后就绪，认证链接在指定时刻才落盘。

    ``announcements`` 是 ``[(秒, 完整链接), …]``（同一批里只算最后一条，所以两次公告
    要错开时刻）。返回 ``(opened, log_path, clock)``。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    opened: list[str] = []
    clock = _FakeClock()
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: log)
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {})
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: bare_status)
    monkeypatch.setattr(hl, "is_running", lambda port=None: clock.now >= 1.0)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )

    def sleep_then_announce(seconds):
        before = clock.now
        clock.sleep(seconds)
        for when, url in announcements:
            if before < when <= clock.now:
                with open(log, "ab") as fh:
                    fh.write(f"dsh web: {url}\n".encode())

    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=sleep_then_announce))

    def fake_spawn(command, capture=None):
        log.write_bytes(b"[plugin] ready\n")
        capture.attach(log)

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    targets[0]()
    return opened, log, clock


@pytest.mark.parametrize("bare_status", [404, 500])
def test_wait_and_open_reopens_the_token_page_once_when_the_bare_page_was_dead(
        bare_status, monkeypatch, tmp_path, caplog):
    """裸地址明确 >= 400（本机实测就绪时回 404）：迟到的认证链接要再补开一次。

    旧行为「开过就只擦不开」在这条路径上等于没修：开出去的那张是死页，真正能进的
    认证链接 6.7~7.3 秒后才到，用户手里一直没有有效入口。
    """
    from pet import harness_launcher as hl

    caplog.set_level(logging.DEBUG)
    token_url = f"{_BARE_ENTRY}/?token={_SECRET}"
    opened, log, clock = _late_token_run(
        monkeypatch, tmp_path, bare_status=bare_status,
        announcements=[(8.0, token_url)])

    assert opened == [_BARE_ENTRY, token_url], \
        f"裸地址回 {bare_status} 就是一张死页，迟到的认证链接必须补开一次：{opened}"
    assert clock.now >= 8.0, "补开之后仍要继续盯到宽限期结束"
    assert _SECRET.encode() not in log.read_bytes(), "抓到的认证链接仍要等长擦除"
    assert _SECRET not in _diagnostic_text(caplog), "补开这一次也不许把 token 写进日志"
    assert hl._RECENT_TOKEN_URLS.get("127.0.0.1:38999") == token_url


def test_wait_and_open_never_reopens_twice_for_repeated_announcements(
        monkeypatch, tmp_path):
    """dsh 会在同一份 stdout 里多次公告：补开只许一次，绝不反复开页。"""
    first = f"{_BARE_ENTRY}/?token={_SECRET}"
    second = f"{_BARE_ENTRY}/?token={_SECRET}-2"
    opened, log, _clock = _late_token_run(
        monkeypatch, tmp_path, bare_status=404,
        announcements=[(8.0, first), (9.0, second)])

    assert opened == [_BARE_ENTRY, first], f"补开只许一次：{opened}"
    assert b"token=" not in log.read_bytes(), "每一条公告都要擦掉"


def test_wait_and_open_only_scrubs_when_the_bare_status_is_unknown(
        monkeypatch, tmp_path):
    """状态探不出来（连不上/被拦）：不算「明确 >= 400」，维持只擦不开。"""
    token_url = f"{_BARE_ENTRY}/?token={_SECRET}"
    opened, log, _clock = _late_token_run(
        monkeypatch, tmp_path, bare_status=None,
        announcements=[(8.0, token_url)])

    assert opened == [_BARE_ENTRY], f"判不出来就别补开：{opened}"
    assert _SECRET.encode() not in log.read_bytes()


def test_wait_and_open_never_opens_a_foreign_token_even_when_the_bare_page_died(
        monkeypatch, tmp_path):
    """别家 authority 的链接一律不认——裸地址是死页也不例外（不许拿错 token 换 cookie）。"""
    foreign = f"http://127.0.0.1:3080/?token={_SECRET}"
    opened, log, _clock = _late_token_run(
        monkeypatch, tmp_path, bare_status=404,
        announcements=[(8.0, foreign)])

    assert opened == [_BARE_ENTRY], f"只许开本端口：{opened}"
    assert _SECRET.encode() not in log.read_bytes(), "别家的链接同样要擦掉"


def test_wait_and_open_opens_the_late_token_but_never_the_bare_page_when_auth_required(
        monkeypatch, tmp_path):
    """裸地址 401 那一档不受影响：过去不开死页，认证链接到了照旧只开它。"""
    token_url = f"{_BARE_ENTRY}/?token={_SECRET}"
    opened, _log, _clock = _late_token_run(
        monkeypatch, tmp_path, bare_status=401,
        announcements=[(8.0, token_url)])

    assert opened == [token_url], f"401 的裸地址只有一行死页，认证页才是入口：{opened}"


# ------------------------------------------------------------ DSH_PORT 解析
def test_dsh_port_env_is_parsed_leniently(monkeypatch, caplog):
    """DSH_PORT 坏值只能回落 38080 + 一条警告，绝不许把启动拖死。

    旧实现在模块级直接 ``int(os.environ["DSH_PORT"])``：用户把 DSH_PORT 设成
    非数字（随手写了端口名/多打了个空格/被别的工具塞了别名），``import pet.app``
    当场抛 ValueError——桌宠整个起不来，窗口都不出现，用户看不到任何关于
    DSH_PORT 的线索。
    """
    from pet import harness_launcher as hl

    monkeypatch.setenv("DSH_PORT", "38o80")  # 字母 o：手滑的典型值
    with caplog.at_level(logging.WARNING):
        assert hl._default_port() == hl.DEFAULT_PORT_FALLBACK
    assert any("DSH_PORT" in rec.getMessage() for rec in caplog.records), \
        "坏值必须留一条可诊断的警告，而不是静默吞掉"

    monkeypatch.setenv("DSH_PORT", " 39001 ")  # 空白可容忍：仍是合法端口
    assert hl._default_port() == 39001

    for bad in ("70000", "-1", "0"):  # 端口范围外同样回落
        monkeypatch.setenv("DSH_PORT", bad)
        assert hl._default_port() == hl.DEFAULT_PORT_FALLBACK

    monkeypatch.delenv("DSH_PORT")
    assert hl._default_port() == hl.DEFAULT_PORT_FALLBACK


def test_importing_the_launcher_survives_a_non_numeric_dsh_port(tmp_path):
    """真进程复现：子进程里 DSH_PORT 是坏值也必须 import 得动。

    同进程改写环境变量证明不了这件事——模块级的 int() 只在**第一次导入**时执行，
    所以必须起一个干净解释器。``import pet.harness_launcher`` 就是 ``import
    pet.app`` 崩掉的那一跳（pet.app 只是把本模块导进来）。
    """
    env = {**os.environ, "DSH_PORT": "not-a-port"}
    proc = subprocess.run(
        [sys.executable, "-c",
         "import pet.harness_launcher as h; print(h.DEFAULT_PORT)"],
        cwd=str(Path(__file__).resolve().parents[1]), env=env,
        capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, f"坏 DSH_PORT 不许让导入失败：{proc.stderr[-800:]}"
    assert proc.stdout.strip().splitlines()[-1] == "38080"


# ---------------------------------------------------- 子进程立即退出 / stderr
def test_spawn_merges_child_stderr_into_the_stdout_sink(tmp_path, monkeypatch):
    """有落盘 sink 时 stderr 并进同一份日志（失败原因才拿得到）；没有就仍是丢弃。

    ``stderr=DEVNULL`` 是「启动失败但一个字都留不下」的根：dsh 起不来（参数不认识 /
    node 缺失 / 端口被占）时原因全在 stderr，而桌宠只看到子进程无声消失。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_probe_cache_path",
                        lambda: tmp_path / "harness_probe_cache.json")
    seen: dict = {}

    class _FakeProc:
        pid = 424243

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        seen.clear()
        seen.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(hl.subprocess, "Popen", fake_popen)
    hl._spawn(["dsh", "web"], capture=hl._StdoutCapture())
    assert seen["stdout"] is not hl.subprocess.DEVNULL
    assert seen["stderr"] is hl.subprocess.STDOUT, \
        "stderr 必须并进同一份日志，否则失败原因无从摘要"

    # 不带 capture 的路径（只起服务/自启）照旧不写盘：stderr 也不许单独开一份
    hl._spawn(["dsh", "web"])
    assert seen["stdout"] is hl.subprocess.DEVNULL
    assert seen["stderr"] is hl.subprocess.DEVNULL


def test_launch_reports_immediate_child_exit_instead_of_started(tmp_path, monkeypatch, caplog):
    """子进程立刻退出：不许报 started，更不许再派生那个 90 秒等待线程。

    旧行为是「Popen 成功 = started」：参数错/缺 node/端口被占全部表现为子进程
    一秒内退出，而界面显示「正在后台启动…」，用户干等到 90 秒超时、期间零反馈。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_probe_cache_path",
                        lambda: tmp_path / "harness_probe_cache.json")
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    script = (
        "import sys\n"
        "sys.stderr.write(\"Error: unknown option '--port'\\n\")\n"
        "sys.exit(3)\n"
    )
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: [sys.executable, "-c", script, "--no-open"],
    )
    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    targets = _capture_wait_thread(monkeypatch, hl)
    before = list(hl._SELF_LAUNCHED_PIDS)

    with caplog.at_level(logging.WARNING):
        status, info = hl.launch_harness(port=38999, target="web")

    assert status == "error", f"立刻退出不能算 started：{status} {info}"
    assert "3" in info, "退出码要如实报出来"
    assert "unknown option" in info, f"stderr 摘要要能定位原因：{info}"
    assert "token=" not in info
    assert targets == [], "已经确认起不来，就不该再派生等待线程（那正是 90 秒静默）"
    assert hl._SELF_LAUNCHED_PIDS == before, "失败的拉起不许留一条自拉起登记"
    assert opened == []
    assert any("unknown option" in rec.getMessage() or "退出" in rec.getMessage()
               for rec in caplog.records), "失败必须留一条日志（自启路径没有界面反馈）"


def test_error_hint_prefers_the_top_level_error_line_over_a_source_echo(tmp_path):
    """诊断行要取「顶格的那句报错」，不取缩进的源码回显 / 栈帧。

    实况（本机复跑起跑窗口探针）：子进程 stderr 是 traceback 形态时，最先出现的
    ``error`` 字样常在被缩进回显的**源码行**里（``    import sys; sys.stderr.write("Error: …``
    ），旧实现按「第一行含 error」取到它，用户看到的是半截源码，真正的
    ``SyntaxError: …`` 就在最后一行且顶格。Node 的崩溃输出同样是「顶格 Error: …
    + 缩进栈帧」的形状，所以判据是「不缩进」而不是行号。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    log.write_text(
        "Traceback (most recent call last):\n"
        '  File "<string>", line 1\n'
        '    import sys; sys.stderr.write("Error: boom"\n'
        "                                 ^\n"
        "SyntaxError: unterminated string literal\n",
        encoding="utf-8",
    )

    hint = hl._error_hint(log)

    assert hint.startswith("SyntaxError:"), f"取到的不是真正的报错行：{hint}"


def test_error_hint_falls_back_to_the_first_match_when_all_are_indented(tmp_path):
    """全是缩进行（例如只有栈帧）时保持旧行为：取第一条命中，绝不返回空串。"""
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    log.write_text(
        "noise\n    at throwError (C:/x/error.js:1:1)\n    at next (C:/x/a.js:2:2)\n",
        encoding="utf-8",
    )

    hint = hl._error_hint(log)

    assert "throwError" in hint, hint


def test_wait_and_open_stops_when_the_child_dies(tmp_path, monkeypatch, caplog):
    """起跑窗口内没死、等就绪期间才死：等待线程要及时收手，不许耗满 90 秒。"""
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: log)
    monkeypatch.setattr(hl, "_probe_cache_path",
                        lambda: tmp_path / "harness_probe_cache.json")
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: 200)
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    clock = _FakeClock()
    proc = SimpleNamespace(returncode=1, poll=lambda: 1 if clock.now >= 3.0 else None)

    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep))
    monkeypatch.setattr(hl, "_spawn", lambda command, capture=None: proc)
    targets = _capture_wait_thread(monkeypatch, hl)

    with caplog.at_level(logging.WARNING):
        hl.launch_harness(port=38999, target="web")
        targets[0]()

    assert clock.now < hl._READY_TIMEOUT_SECONDS, \
        f"子进程已死就不该继续等满 {hl._READY_TIMEOUT_SECONDS} 秒（实际 {clock.now}）"
    assert any("退出" in rec.getMessage() for rec in caplog.records), \
        "子进程中途退出要留一条日志"


# ------------------------------------------------- 第二条 token 落盘/擦除窗口
def test_stdout_capture_keeps_scanning_after_the_first_token(tmp_path):
    """第二条认证链接也要被抓到并擦掉（旧实现抓到第一条就再也不读文件）。

    为什么重要：``scan`` 一旦命中就提前返回，后面追加的任何内容既不会被读到、
    也就不会被擦——而 dsh 会在同一个 stdout 里多次公告链接。文件里躺着的第二份
    凭据和第一份是同等的信息量。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    log.write_bytes(b"dsh web: http://127.0.0.1:38999/?token=first\n")
    capture = hl._StdoutCapture()
    capture.attach(log)

    assert capture.scan() == "http://127.0.0.1:38999/?token=first"
    assert b"token=first" not in log.read_bytes()

    with open(log, "ab") as fh:
        fh.write(b"dsh web: http://127.0.0.1:38999/?token=second\n")

    assert capture.scan() == "http://127.0.0.1:38999/?token=second", \
        "第二条链接必须被读到（否则既不擦也复用不了）"
    assert b"token=second" not in log.read_bytes(), "第二条链接同样要等长擦除"


def test_wait_and_open_still_opens_our_token_after_a_foreign_announce(
        tmp_path, monkeypatch):
    """先到的别家 authority 链接不许锁死通道：本端口的迟到链接仍要被认。

    桌面端/别的实例先公告一条不属于本端口的链接时，旧 ``scan`` 会把那条一直当
    「已有结果」返回，本端口的链接永远读不到——用户等到宽限期满也拿不到认证页。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    our = "http://127.0.0.1:38999/?token=ours-late"
    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: log)
    monkeypatch.setattr(hl, "_probe_cache_path",
                        lambda: tmp_path / "harness_probe_cache.json")
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {})
    monkeypatch.setattr(hl, "is_running", lambda port=None: False)  # 就绪前只轮询端口
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: 401)  # 裸地址 401
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: ["dsh", "web", "--host", "127.0.0.1",
                           "--port", "38999", "--no-open"],
    )
    clock = _FakeClock()
    state = {"sleeps": 0}

    def sleep_then_announce(seconds):
        clock.sleep(seconds)
        state["sleeps"] += 1
        if state["sleeps"] == 2:  # 第二拍才轮到本端口的公告
            with open(log, "ab") as fh:
                fh.write(f"dsh web: {our}\n".encode())

    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=sleep_then_announce))

    def fake_spawn(command, capture=None):
        log.write_bytes(b"dsh web: http://127.0.0.1:3080/?token=foreign\n")
        capture.attach(log)

    monkeypatch.setattr(hl, "_spawn", fake_spawn)
    targets = _capture_wait_thread(monkeypatch, hl)

    hl.launch_harness(port=38999, target="web")
    targets[0]()

    assert opened == [our], f"本端口的迟到链接必须被认：{opened}"
    assert (tmp_path / "harness-web-stdout.log").read_bytes().count(b"token=") == 0, \
        "两条链接都必须被擦掉"


# ------------------------------------------------- token 全生命周期擦除（Astra 反例）
#
# 等待线程的三条退出路径——首条 token 到达、401 宽限期满、裸页宽限期满——都以
# 「页面决策完成」为终点，而 dsh 会在同一份 stdout 里继续公告认证链接。擦除因此不能
# 挂在等待线程的寿命上，必须跟着**子进程**走。下面这族用例全部用真实子进程验证
# 「等待线程已经 return 之后」落盘的凭据也会被擦掉，最后真查磁盘字节。
_SECOND_SECRET = "late-SECOND_456.secret"

_CHILD_PRELUDE = """\
import os, sys, time

def emit(text):
    sys.stdout.write(text)
    sys.stdout.flush()

def wait_for(path, timeout=120.0):
    end = time.time() + timeout
    while time.time() < end:
        if os.path.exists(path):
            return True
        time.sleep(0.02)
    return False
"""


def _record_launch_threads(monkeypatch, hl):
    """让 launch_harness 派生的线程照常真跑，同时留下句柄供 join。

    这些反例的边界就是「等待线程已经 return」：不 join 就分不清「后台擦除擦掉了」
    与「等待线程走之前顺手擦掉了」——红绿都会说谎。
    """
    real_thread = threading.Thread
    created: list[tuple[object, threading.Thread]] = []

    def _thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        created.append((kwargs.get("target"), thread))
        return thread

    monkeypatch.setattr(hl.threading, "Thread", _thread)
    return created


def _join_launch_thread(created, name: str, timeout: float = 60.0):
    for target, thread in created:
        if getattr(target, "__name__", "") == name:
            thread.join(timeout)
            assert not thread.is_alive(), f"{name} 在 {timeout:.0f} 秒内没有退出"
            return thread
    raise AssertionError(f"launch_harness 没有派生 {name} 线程")


def _wait_until(predicate, *, timeout: float, what: str) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what}：{timeout:.0f} 秒内没有发生")


def _scrubber_threads() -> list:
    from pet import harness_launcher as hl

    name = getattr(hl, "_TOKEN_SCRUBBER_THREAD_NAME", None)
    if name is None:
        return []  # 还没有后台擦除这回事：这条用例要的正是它缺席时磁盘会怎样
    return [t for t in threading.enumerate() if t.name == name]


def _real_child_run(monkeypatch, tmp_path, body: str, *, bare_status: int,
                    port_up: bool):
    """用**真实子进程**跑一遍 launch_harness；子进程按测试给的 go 文件推进。

    为什么不用假 spawn：擦除线程的生命周期绑在子进程句柄上，替身进程证明不了
    「子进程退出即收手」；而这条链路要的就是磁盘为真（日志真落盘、真被擦）。

    子进程参数：``argv[1]`` 放行第一步、``argv[2]`` 放行退出、``argv[3]`` 写完标记。
    标记文件是必需的同步点：擦除可能在测试第一次轮询之前就已经完成，只靠「文件里
    有没有 token」判定「写没写过」会让 red 变成看运气。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    go1 = tmp_path / "go1"
    go2 = tmp_path / "go2"
    wrote = tmp_path / "wrote"
    opened: list[str] = []
    page_seen = threading.Event()
    ready = {"up": False}

    def _open(url):
        opened.append(url)
        page_seen.set()
        return True

    monkeypatch.setattr(hl.webbrowser, "open", _open)
    monkeypatch.setattr(hl, "_stdout_log_path", lambda: log)
    monkeypatch.setattr(hl, "_RECENT_TOKEN_URLS", {})
    monkeypatch.setattr(hl, "_bare_entry_status", lambda url: bare_status)
    monkeypatch.setattr(hl, "is_running", lambda port=None: ready["up"])
    monkeypatch.setattr(
        hl, "_find_launch_command",
        lambda port=None: [sys.executable, "-c", _CHILD_PRELUDE + body,
                           str(go1), str(go2), str(wrote), "--no-open"])
    created = _record_launch_threads(monkeypatch, hl)

    status, url = hl.launch_harness(port=38999, target="web")
    assert status == "started", (status, url)
    ready["up"] = port_up
    proc = hl._LAUNCHED_CHILDREN[-1]
    assert proc.poll() is None, "合成子进程应当还活着（起跑窗口内不许退出）"
    return SimpleNamespace(log=log, go1=go1, go2=go2, wrote=wrote, opened=opened,
                           seen=page_seen, created=created, proc=proc, url=url)



def _kill_child(proc) -> None:
    from pet import harness_launcher as hl

    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        hl._forget_self_launched(getattr(proc, "pid", 0))


def test_second_token_after_the_first_page_is_still_scrubbed(monkeypatch, tmp_path):
    """Astra 反例 1：首条 token 到达、等待线程 return 之后公告的凭据也必须被擦。

    旧实现把「擦除」绑在等待线程的寿命上：开完认证页线程就收工，而 dsh 会在同一份
    stdout 里重复公告认证链接——第二条落盘后无人扫描，数据目录里永久留着与第一条
    同等信息量的凭据。
    """
    first = f"http://127.0.0.1:38999/?token={_SECRET}"
    second = f"http://127.0.0.1:38999/?token={_SECOND_SECRET}"
    body = (
        f'emit("dsh web: {first}\\n")\n'
        "wait_for(sys.argv[1])\n"
        f'emit("dsh web: {second}\\n")\n'
        'open(sys.argv[3], "w").close()\n'
        "wait_for(sys.argv[2])\n"
        'emit("[plugin] done\\n")\n'
    )
    run = _real_child_run(monkeypatch, tmp_path, body, bare_status=200, port_up=False)
    try:
        _wait_until(run.seen.is_set, timeout=60.0, what="首条 token 的认证页没被打开")
        _join_launch_thread(run.created, "_wait_and_open")
        assert run.opened == [first], f"只该开这一张认证页：{run.opened}"
        assert _SECRET.encode() not in run.log.read_bytes()

        scrubbers = _scrubber_threads()
        assert scrubbers, "等待线程已收工：此刻必须有后台擦除在场，否则后到的 token 无人擦"
        assert all(t.daemon for t in scrubbers), "后台擦除是守护线程：不许阻碍桌宠退出"

        run.go1.touch()  # 等待线程已经 return，现在才让子进程公告第二条
        _wait_until(run.wrote.exists, timeout=20.0, what="子进程没有把第二条公告写下去")
        _wait_until(lambda: b"token=" not in run.log.read_bytes(),
                    timeout=20.0, what="等待线程收工后落盘的第二条凭据没有被擦掉")
        assert _SECOND_SECRET.encode() not in run.log.read_bytes()
        assert run.opened == [first], "后台擦除只擦不开：不许多开一张认证页"
    finally:
        _kill_child(run.proc)


def test_late_batch_of_tokens_after_the_wait_thread_returns_is_fully_scrubbed(
        monkeypatch, tmp_path):
    """等待线程 return 后一次写入多条公告：整批都要擦，且不许再开第二张页。

    与「第二条公告」用例的区别是这一批三条在同一拍落盘——``scan`` 取最后一条做
    复用，但擦除必须按行覆盖**整批**；漏掉前两条同样是把凭据留在磁盘上。
    """
    first = f"http://127.0.0.1:38999/?token={_SECRET}"
    late = [
        f"http://127.0.0.1:38999/?token=late-A_{_SECOND_SECRET}",
        f"http://127.0.0.1:38999/?token=late-B_{_SECOND_SECRET}",
        f"http://127.0.0.1:38999/?token=late-C_{_SECOND_SECRET}",
    ]
    batch = "".join(f"dsh web: {url}\\n" for url in late)
    body = (
        f'emit("dsh web: {first}\\n")\n'
        "wait_for(sys.argv[1])\n"
        f'emit("{batch}")\n'
        'open(sys.argv[3], "w").close()\n'
        "wait_for(sys.argv[2])\n"
    )
    run = _real_child_run(monkeypatch, tmp_path, body, bare_status=200, port_up=False)
    try:
        _wait_until(run.seen.is_set, timeout=60.0, what="首条 token 的认证页没被打开")
        _join_launch_thread(run.created, "_wait_and_open")
        assert run.opened == [first], f"只该开首条 token 那一张页：{run.opened}"

        run.go1.touch()
        _wait_until(run.wrote.exists, timeout=20.0, what="子进程没有把整批公告写下去")
        _wait_until(lambda: b"token=" not in run.log.read_bytes(),
                    timeout=20.0, what="等待线程收工后的整批凭据没有擦干净")
        raw = run.log.read_bytes()
        for url in late:
            assert url.split("token=", 1)[1].encode() not in raw, \
                f"整批里仍有凭据残片：{url}"
        assert run.opened == [first], "后台擦除只擦不开：不许多开页面"
    finally:
        _kill_child(run.proc)


def test_token_after_the_401_give_up_is_still_scrubbed(monkeypatch, tmp_path, caplog):
    """Astra 反例 2：401 宽限期满、等待线程放弃之后才到的 token 也要被擦。"""
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_TOKEN_GRACE_SECONDS", 0.6)  # 同一条分支，缩到能测
    late = f"http://127.0.0.1:38999/?token={_SECOND_SECRET}"
    body = (
        "wait_for(sys.argv[1])\n"
        f'emit("dsh web: {late}\\n")\n'
        'open(sys.argv[3], "w").close()\n'
        "wait_for(sys.argv[2])\n"
    )
    caplog.set_level(logging.DEBUG)
    run = _real_child_run(monkeypatch, tmp_path, body, bare_status=401, port_up=True)
    try:
        _join_launch_thread(run.created, "_wait_and_open")
        assert run.opened == [], "401 的裸地址就是一行死页，不该开"
        run.go1.touch()
        _wait_until(run.wrote.exists, timeout=20.0, what="子进程没有把迟到的公告写下去")
        _wait_until(lambda: b"token=" not in run.log.read_bytes(),
                    timeout=20.0, what="401 放弃之后落盘的凭据没有被擦掉")
        assert _SECOND_SECRET.encode() not in run.log.read_bytes()
        assert hl._RECENT_TOKEN_URLS.get("127.0.0.1:38999") == late, \
            "后台抓到的链接也要记进内存：下一次点菜单的复用桥依赖它"
        assert _SECOND_SECRET not in _diagnostic_text(caplog), "擦除线程不许把凭据写进日志"
    finally:
        _kill_child(run.proc)


def test_token_after_the_page_scrub_window_is_still_scrubbed(monkeypatch, tmp_path):
    """Astra 反例 3：裸页已开、只擦不开的宽限期（线上 60 秒）满之后，也还要继续擦。"""
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_TOKEN_GRACE_SECONDS", 0.6)
    late = f"http://127.0.0.1:38999/?token={_SECOND_SECRET}"
    body = (
        "wait_for(sys.argv[1])\n"
        f'emit("dsh web: {late}\\n")\n'
        'open(sys.argv[3], "w").close()\n'
        "wait_for(sys.argv[2])\n"
    )
    run = _real_child_run(monkeypatch, tmp_path, body, bare_status=200, port_up=True)
    try:
        _wait_until(run.seen.is_set, timeout=60.0, what="裸地址没被打开")
        _join_launch_thread(run.created, "_wait_and_open")
        assert run.opened == [run.url], f"裸地址能进就只开它：{run.opened}"
        run.go1.touch()
        _wait_until(run.wrote.exists, timeout=20.0, what="子进程没有把迟到的公告写下去")
        _wait_until(lambda: b"token=" not in run.log.read_bytes(),
                    timeout=20.0, what="宽限期满后落盘的凭据没有被擦掉")
        assert _SECOND_SECRET.encode() not in run.log.read_bytes()
        assert run.opened == [run.url], "宽限期满之后也不许多开页面"
    finally:
        _kill_child(run.proc)


def test_token_written_as_the_child_exits_is_scrubbed_and_the_scrubber_stops(
        monkeypatch, tmp_path):
    """Astra 反例 4：子进程在退出那一刻写的 token（连换行都没有）也要擦，擦除随它收手。"""
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_TOKEN_GRACE_SECONDS", 0.6)
    late = f"http://127.0.0.1:38999/?token={_SECOND_SECRET}"
    body = (
        "wait_for(sys.argv[1])\n"
        f'emit("dsh web: {late}")\n'  # 半行：没换行就退出
        'open(sys.argv[3], "w").close()\n'
    )
    run = _real_child_run(monkeypatch, tmp_path, body, bare_status=200, port_up=True)
    try:
        _wait_until(run.seen.is_set, timeout=60.0, what="裸地址没被打开")
        _join_launch_thread(run.created, "_wait_and_open")
        run.go1.touch()
        _wait_until(run.wrote.exists, timeout=20.0, what="子进程没有把半行公告写下去")
        assert run.proc.wait(timeout=60) == 0, "合成子进程应当正常退出"
        _wait_until(lambda: not _scrubber_threads(), timeout=20.0,
                    what="子进程已退出，擦除线程却还在跑")
        assert b"token=" not in run.log.read_bytes()
        assert _SECOND_SECRET.encode() not in run.log.read_bytes()
    finally:
        _kill_child(run.proc)


def test_half_written_token_completed_after_the_final_scrub_is_still_scrubbed(tmp_path):
    """收尾那一遍之后子进程把这一行补完：整行仍要能认出来并擦掉。

    收尾若把「没有换行的尾巴」也当成已消费，后半个 URL 就成了无主碎片：它不含
    ``token=`` 前缀，扫描器永远认不出来，token 值就永久留在磁盘上。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    log.write_bytes(b"dsh web: http://127.0.0.1:38999/?to")
    capture = hl._StdoutCapture()
    capture.attach(log)
    capture.final_scrub()
    with open(log, "ab") as fh:
        fh.write(f"ken={_SECRET}\n".encode())

    assert capture.scan() == f"http://127.0.0.1:38999/?token={_SECRET}", \
        "补完的整行必须被认成一条链接"
    assert _SECRET.encode() not in log.read_bytes(), "补完的整行必须擦掉"


def test_scrubber_hands_the_log_back_when_a_new_spawn_truncates_it(monkeypatch, tmp_path):
    """新一次 spawn 截断重建日志之后，旧擦除线程必须立刻交还这份文件。

    否则连着点两次「启动」（第一次的实例还没 bind）时，旧线程会把新实例写下的认证
    链接抢先擦掉——等待线程读不到那条链接，页面就开不出来（没漏凭据，但入口没了）。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    log.write_bytes(b"[plugin] ready\n")
    capture = hl._StdoutCapture()
    capture.attach(log)
    scrubber = hl._TokenScrubber(
        capture, SimpleNamespace(poll=lambda: None), "http://127.0.0.1:38999")
    monkeypatch.setattr(hl, "_STDOUT_LOG_GENERATION", hl._STDOUT_LOG_GENERATION + 1)
    scrubber.start()

    log.write_bytes(
        f"dsh web: http://127.0.0.1:38999/?token={_SECOND_SECRET}\n".encode())
    _wait_until(lambda: not _scrubber_threads(), timeout=20.0,
                what="日志换了一代，旧擦除线程却还在跑")
    assert _SECOND_SECRET.encode() in log.read_bytes(), \
        "换人之后的日志归新实例：旧线程不许抢先擦掉它还没读到的链接"


def test_full_lifecycle_acceptance_leaves_no_token_bytes_on_disk(monkeypatch, tmp_path):
    """全生命周期验收：一个合成子进程走完「首条公告 → 重复公告 → 退出前半行」。

    三个时刻分别在三条旧退出路径之后：首条公告开页即 return、重复公告落在 return
    之后、半行落在子进程退出那一刻。唯一的硬判据是收尾读磁盘——一个 ``token=``
    都不许剩；顺带钉住「只开一张页」「非凭据内容照旧保留」「擦除随子进程消失」。
    """
    from pet import harness_launcher as hl

    first = f"http://127.0.0.1:38999/?token={_SECRET}"
    second = f"http://127.0.0.1:38999/?token={_SECOND_SECRET}"
    tail_secret = "tail-THIRD_789.secret"
    body = (
        f'emit("dsh web: {first}\\n")\n'
        "wait_for(sys.argv[1])\n"
        f'emit("[plugin] second announce\\ndsh web: {second}\\n")\n'
        'open(sys.argv[3], "w").close()\n'
        "wait_for(sys.argv[2])\n"
        f'emit("dsh web: http://127.0.0.1:38999/?token={tail_secret}")\n'  # 半行退出
    )
    run = _real_child_run(monkeypatch, tmp_path, body, bare_status=200, port_up=False)
    try:
        _wait_until(run.seen.is_set, timeout=60.0, what="首条公告的认证页没被打开")
        _join_launch_thread(run.created, "_wait_and_open")
        run.go1.touch()
        _wait_until(run.wrote.exists, timeout=20.0, what="第二条公告没有落盘")
        _wait_until(lambda: b"token=" not in run.log.read_bytes(),
                    timeout=20.0, what="重复公告没有被擦掉")
        run.go2.touch()
        assert run.proc.wait(timeout=60) == 0, "合成子进程应当正常退出"
        _wait_until(lambda: not _scrubber_threads(), timeout=20.0,
                    what="子进程已退出，擦除线程却还活着")

        raw = run.log.read_bytes()
        assert b"token=" not in raw, raw[:300]
        for secret in (_SECRET, _SECOND_SECRET, tail_secret):
            assert secret.encode() not in raw, f"磁盘上仍有凭据残片：{secret}"
        assert b"[plugin] second announce" in raw, "非凭据内容照旧保留（排查用）"
        assert run.opened == [first], f"只该开这一张认证页：{run.opened}"
    finally:
        _kill_child(run.proc)


def test_stdout_capture_rescans_when_the_log_is_truncated(tmp_path):
    """日志被截断/换新后读位置会越过文件尾：必须从头再扫，否则新 token 无人擦。

    ``_spawn`` 换代有全局代数闸，但日志也可能被外部清空/轮转（用户排障、磁盘
    清理工具、日志库换文件）。旧位置比新文件还大时，``seek(offset)`` 永远读到
    EOF，之后写进去的凭据既不擦也认不出。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    long_prefix = b"[plugin] " + b"x" * 260 + b"\n"
    log.write_bytes(
        long_prefix + b"dsh web: http://127.0.0.1:38999/?token=first\n")
    capture = hl._StdoutCapture()
    capture.attach(log)
    assert capture.scan() == "http://127.0.0.1:38999/?token=first"
    assert b"token=first" not in log.read_bytes()

    log.write_bytes(b"")  # 外部截断：读位置仍停在旧文件尾
    with open(log, "ab") as fh:
        fh.write(
            f"dsh web: http://127.0.0.1:38999/?token={_SECOND_SECRET}\n".encode())

    assert capture.scan() == f"http://127.0.0.1:38999/?token={_SECOND_SECRET}", \
        "截断后的新文件必须从头扫（否则新凭据永远读不到）"
    assert _SECOND_SECRET.encode() not in log.read_bytes(), "新文件里的凭据同样要擦掉"


def test_scrubber_keeps_scrubbing_past_the_old_fallback_horizon(monkeypatch, tmp_path):
    """子进程还活着时，擦除不许因为「兜底时长到了」收工。

    旧实现有一个 1800 s 的硬上限：到点就 ``return``，之后 dsh 再公告的认证链接
    就永久留在数据目录里（本机 dsh 按设计可连续运行数天）。这里把那个上限缩成
    0.2 s，并**故意在它之后**才写 token——只要擦除跟着子进程走，磁盘就必须被擦
    干净；子进程退出后线程也必须收手。
    """
    from pet import harness_launcher as hl

    log = tmp_path / "harness-web-stdout.log"
    log.write_bytes(b"[plugin] ready\n")
    capture = hl._StdoutCapture()
    capture.attach(log)
    alive = {"on": True}

    class _LiveProc:
        def poll(self):
            return None if alive["on"] else 0

    # 兼容旧实现：这个常量今天不该再限制线程寿命（没有它也必须绿）。
    monkeypatch.setattr(hl, "_SCRUB_MAX_SECONDS", 0.2, raising=False)
    scrubber = hl._TokenScrubber(
        capture, _LiveProc(), "http://127.0.0.1:38999")
    scrubber.start()
    try:
        time.sleep(1.5)  # 远宽于 0.2 s 的假上限，也宽于 0.5 s 的扫描间隔
        assert any(t.name == hl._TOKEN_SCRUBBER_THREAD_NAME
                   for t in threading.enumerate()), \
            "子进程还活着，擦除线程不许因旧兜底上限提前退出"

        with open(log, "ab") as fh:
            fh.write(
                f"dsh web: http://127.0.0.1:38999/?token={_SECOND_SECRET}\n".encode())
        _wait_until(lambda: b"token=" not in log.read_bytes(), timeout=10.0,
                    what="兜底上限之后写入的凭据没有被擦掉")
        assert _SECOND_SECRET.encode() not in log.read_bytes()
    finally:
        alive["on"] = False
        _wait_until(lambda: not _scrubber_threads(), timeout=10.0,
                    what="子进程已退出，擦除线程却没有收手")

# --------------------------------------------------- 收口身份核验不依赖 PATH
@pytest.mark.skipif(os.name != "nt", reason="powershell 身份核验是 Windows 专属分支")
def test_command_line_probe_survives_a_minimal_path(monkeypatch):
    """PATH 里没有 powershell 时也要能读命令行：收口身份核验不许依赖 PATH。

    真机复现（R4-DSH 离线验收第一轮）：把 PATH 收成「只有假 dsh 目录」后，
    ``process_command_line`` 找不到 powershell → 读不到命令行 → 自拉起收口按
    「宁可不杀」放过 → ``stop_self_launched_harness`` 返回空表、服务端口仍在监听，
    用户看到的是「关了也没关掉」。桌面进程继承的 PATH 本来就可能是残缺的，所以这里
    退回系统目录的绝对路径。
    """
    from pet import harness_launcher as hl

    monkeypatch.setattr(hl, "_which", lambda name, *a, **k: None)

    exe = hl._powershell_exe()
    assert Path(exe).is_file(), f"没找到 powershell：{exe}"

    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        return SimpleNamespace(returncode=0, stdout="cmd.exe /c dsh web\n")

    monkeypatch.setattr(hl.subprocess, "run", fake_run)
    assert hl.process_command_line(4242) == "cmd.exe /c dsh web"
    assert Path(seen["args"][0]).is_file(), "读命令行必须用绝对路径的 powershell"
