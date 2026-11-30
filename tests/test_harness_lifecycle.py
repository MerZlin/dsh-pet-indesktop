# -*- coding: utf-8 -*-
"""DeepSeek Harness 生命周期（停止/重启）：按端口反查进程、身份核验、终止与状态回报。

设计口径（这些测试就是它的守卫）：
- **宁可放过也不误杀**：端口在监听但命令行不是 dsh web → ``not-ours``，不终止任何进程；
- 反查不到属主（权限不足 / macOS 无 /proc）→ 不当成「没人跑」，不猜 PID 去杀；
- 终止后必须**确认端口不再监听**才回报 ``stopped``；
- ``restart`` 只有在停成功（或本来就没跑）时才启动，不制造第二个实例。
"""
from __future__ import annotations

import socket
import struct
import sys
from pathlib import Path

import pytest

from pet import harness_launcher as hl
from pet import platform_facts


@pytest.fixture(autouse=True)
def _no_real_process_actions(monkeypatch):
    """默认把**破坏性**边界打桩：任何测试都不得真的终止本机进程。

    ``listener_pids``（只读反查）不打桩——真有监听进程时它返回真实 PID 是
    无害的，而打桩会让「真实套接字能被反查到」这条用例失去意义。
    """
    monkeypatch.setattr(hl, "process_command_line", lambda pid, proc=None: None)
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid, proc=None: None)
    monkeypatch.setattr(hl, "_terminate_process_tree", lambda pid, proc=None: True)


# ------------------------------------------------------------ 表解析（真实字节）
def test_parse_windows_tcp_table_decodes_network_byte_order():
    """MIB_TCPROW_OWNER_PID：端口/IP 按网络字节序存放，必须转回主机序。"""
    port = 38080
    local_addr = struct.unpack("<I", socket.inet_aton("127.0.0.1"))[0]
    network_port = ((port & 0xFF) << 8) | ((port >> 8) & 0xFF)
    row = struct.pack("<IIIIII", 2, local_addr, network_port, 0, 0, 4242)
    buffer = struct.pack("<I", 1) + row  # 4 字节表头（dwNumEntries）+ 一整行
    assert len(buffer) == 4 + 24
    rows = hl._parse_windows_tcp_table(buffer, 0)
    assert rows == [("127.0.0.1", port, 4242)]


def test_parse_windows_tcp_table_tolerates_truncated_buffer():
    buffer = struct.pack("<I", 5) + b"\x00" * 10  # 声称 5 行，实际只够半行
    assert hl._parse_windows_tcp_table(buffer, 0) == []


def test_parse_proc_net_tcp_keeps_only_listeners():
    text = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
        "   uid  timeout inode\n"
        # 0A = LISTEN，端口 38080 = 0x94C0
        "   0: 0100007F:94C0 00000000:0000 0A 00000000:00000000 00:00000000"
        " 00000000  1000        0 12345 1 0000 100 0 0 10 0\n"
        # 01 = ESTABLISHED：不算监听
        "   1: 0100007F:94C0 0100007F:1F90 01 00000000:00000000 00:00000000"
        " 00000000  1000        0 99999 1 0000 100 0 0 10 0\n"
    )
    assert hl._parse_proc_net_tcp(text) == {38080: 12345}


# ------------------------------------------------------------ 只读反查
def test_listener_pids_finds_real_listener_socket():
    """真实监听套接字必须能反查到本进程（宽预算轮询，不赌表刷新时机）。

    反查读的是系统 TCP 表：刚 listen 完的那一瞬间表可能还没纳入该行，所以这里
    按仓库的时序测试纪律——轮询状态 + 宽预算，而不是一次性断言或固定 sleep。
    """
    import os
    import time

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        assert hl.is_running(port) is True, "刚 listen 的端口必须可连接"
        deadline = time.monotonic() + 2.0
        pids: list[int] = []
        while time.monotonic() < deadline:
            pids = hl.listener_pids(port)
            if os.getpid() in pids:
                break
            time.sleep(0.02)
        if not pids:
            pytest.skip(
                f"{sys.platform} 上按端口反查监听进程不可用（已安全返回空，"
                "停止功能会走 not-running/error 的安全分支）"
            )
        assert os.getpid() in pids
    finally:
        server.close()


def test_listener_pids_returns_empty_when_nothing_listens():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.close()
    assert hl.listener_pids(port) == []


def test_find_harness_process_skips_foreign_listener(monkeypatch):
    """端口在监听但命令行不是 dsh web → 找不到 harness（宁可不认）。"""
    monkeypatch.setattr(hl, "is_running", lambda port: True)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [777])
    monkeypatch.setattr(hl, "process_command_line", lambda pid: "python.exe -m http.server")
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: r"C:\Python\python.exe")
    assert hl.find_harness_process() is None


def test_find_harness_process_accepts_dsh_web(monkeypatch):
    cmdline = r'"D:\NODEJS\node.exe" C:\Users\x\AppData\Roaming\npm/node_modules/@deepseek-ai/dsh/lib/bin.js web'
    monkeypatch.setattr(hl, "is_running", lambda port: port == 3080)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [13320] if port == 3080 else [])
    monkeypatch.setattr(hl, "process_command_line", lambda pid: cmdline)
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: r"D:\NODEJS\node.exe")
    target = hl.find_harness_process()
    assert target is not None
    assert (target.port, target.pid) == (3080, 13320)
    assert "dsh" in target.command_line


# ------------------------------------------------------------ 停止
def test_stop_harness_not_running_when_port_closed(monkeypatch):
    monkeypatch.setattr(hl, "is_running", lambda port: False)
    terminated: list[int] = []
    monkeypatch.setattr(hl, "_terminate_process_tree", terminated.append)
    status, info = hl.stop_harness()
    assert status == "not-running"
    assert "没有在运行" in info
    assert terminated == []


def test_stop_harness_refuses_foreign_listener(monkeypatch):
    """核心安全断言：命令行不匹配时**一次终止调用都不许发生**。"""
    monkeypatch.setattr(hl, "is_running", lambda port: True)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [4242])
    monkeypatch.setattr(hl, "process_command_line", lambda pid: "C:\\tools\\other-server.exe serve")
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: r"C:\tools\other-server.exe")
    terminated: list[int] = []
    monkeypatch.setattr(hl, "_terminate_process_tree", terminated.append)
    status, info = hl.stop_harness()
    assert status == "not-ours"
    assert "4242" in info and "other-server" in info
    assert terminated == [], "非 dsh 进程绝不能被终止"


def test_stop_harness_validates_every_owner_before_terminating_any(monkeypatch):
    """多持有者时先全部核验再动手：不许「杀了一个才发现另一个不是 dsh」。"""
    monkeypatch.setattr(hl, "is_running", lambda port: True)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [111, 222])
    monkeypatch.setattr(
        hl, "process_command_line",
        lambda pid: "node .../dsh/lib/bin.js web" if pid == 111 else "python -m http.server",
    )
    monkeypatch.setattr(
        hl, "_pid_image_path",
        lambda pid: "node.exe" if pid == 111 else "python.exe",
    )
    terminated: list[int] = []
    monkeypatch.setattr(hl, "_terminate_process_tree", terminated.append)
    status, info = hl.stop_harness()
    assert status == "not-ours"
    assert "222" in info
    assert terminated == [], "核验未通过前不许终止任何进程"


def test_stop_harness_reports_error_when_owner_unknown(monkeypatch):
    """端口在监听但读不到属主：不算 not-running，也不猜 PID 去杀。"""
    monkeypatch.setattr(hl, "is_running", lambda port: True)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [])
    terminated: list[int] = []
    monkeypatch.setattr(hl, "_terminate_process_tree", terminated.append)
    status, info = hl.stop_harness()
    assert status == "error"
    assert "读不到持有它的进程" in info
    assert terminated == []


def test_stop_harness_terminates_and_confirms_port_released(monkeypatch):
    state = {"listening": True}
    cmdline = "node .../@deepseek-ai/dsh/lib/bin.js web --host 127.0.0.1 --port 3080"

    def fake_is_running(port):
        return state["listening"]

    def fake_terminate(pid, proc=None):
        state["listening"] = False
        return True

    monkeypatch.setattr(hl, "is_running", fake_is_running)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [13320])
    monkeypatch.setattr(hl, "process_command_line", lambda pid: cmdline)
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: r"D:\NODEJS\node.exe")
    monkeypatch.setattr(hl, "_terminate_process_tree", fake_terminate)
    status, info = hl.stop_harness()
    assert status == "stopped"
    assert "13320" in info


def test_stop_harness_reports_error_when_port_survives(monkeypatch):
    """杀完端口还在监听 → 不许报成功（用户以为关了，其实还在跑）。"""
    monkeypatch.setattr(hl, "is_running", lambda port: True)
    monkeypatch.setattr(hl, "listener_pids", lambda port: [13320])
    monkeypatch.setattr(
        hl, "process_command_line", lambda pid: "node .../dsh/lib/bin.js web --port 3080"
    )
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: "node.exe")
    monkeypatch.setattr(hl, "_terminate_process_tree", lambda pid, proc=None: True)
    status, info = hl.stop_harness()
    assert status == "error"
    assert "仍在监听" in info


# ------------------------------------------------------------ 重启
def test_restart_stops_before_starting(monkeypatch):
    order: list[str] = []

    def fake_stop(port=hl.DEFAULT_PORT):
        order.append("stop")
        return "stopped", "已停止"

    def fake_launch(port=hl.DEFAULT_PORT, *, open_browser=True, target="auto"):
        order.append("launch")
        # 重启的是 web 服务进程：必须显式钉 web，不跟随 harness_launch_target
        assert target == "web", "restart 必须钉 web（否则装了桌面端的机器会重启出桌面端）"
        return "started", f"http://127.0.0.1:{port}"

    monkeypatch.setattr(hl, "stop_harness", fake_stop)
    monkeypatch.setattr(hl, "launch_harness", fake_launch)
    status, info = hl.restart_harness()
    assert status == "started"
    assert order == ["stop", "launch"]
    assert info.startswith("http://")


def test_restart_does_not_start_when_stop_refused(monkeypatch):
    """端口被非 dsh 进程占用时：不启动第二个实例，把原因原样传给用户。"""
    monkeypatch.setattr(
        hl, "stop_harness", lambda port=hl.DEFAULT_PORT: ("not-ours", "端口 3080 不是 dsh")
    )
    launched: list[str] = []
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda port=hl.DEFAULT_PORT, *, open_browser=True, target="auto":
            launched.append("x") or ("started", ""),
    )
    status, info = hl.restart_harness()
    assert status == "not-ours"
    assert "不是 dsh" in info
    assert launched == []


def test_restart_starts_when_nothing_was_running(monkeypatch):
    monkeypatch.setattr(
        hl, "stop_harness", lambda port=hl.DEFAULT_PORT: ("not-running", "本机没有在运行")
    )
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda port=hl.DEFAULT_PORT, *, open_browser=True, target="auto":
            ("started", "http://127.0.0.1:38080"),
    )
    status, _info = hl.restart_harness()
    assert status == "started"


# ------------------------------------------------------------ 身份核验细则
def test_looks_like_harness_requires_both_tokens():
    assert hl._looks_like_harness(1, "node bin.js web") is False          # 只有 web
    assert hl._looks_like_harness(1, "node dsh --version") is False       # 只有 dsh
    assert hl._looks_like_harness(1, None) is False
    assert hl._looks_like_harness(1, "") is False


def test_looks_like_harness_accepts_node_or_dsh_image(monkeypatch):
    cmdline = "node .../@deepseek-ai/dsh/lib/bin.js web"
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: r"D:\NODEJS\node.exe")
    assert hl._looks_like_harness(1, cmdline) is True
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: "/usr/bin/dsh")
    assert hl._looks_like_harness(1, cmdline) is True
    monkeypatch.setattr(hl, "_pid_image_path", lambda pid: "/usr/bin/textmate")
    assert hl._looks_like_harness(1, cmdline) is False


def test_confirm_dialog_text_names_pid_and_port(tmp_path, monkeypatch):
    """确认框必须讲清「要终止谁」——破坏性动作不接受模糊确认。"""
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    target = hl.HarnessProcess(port=3080, pid=13320, command_line="node bin.js web")

    captured: dict = {}
    real_exec = QMessageBox.exec

    def fake_exec(self):
        captured["text"] = self.text()
        captured["informative"] = self.informativeText()
        captured["buttons"] = [button.text() for button in self.buttons()]
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    try:
        result = hl._confirm_harness_stop(None, target, restart=False)
    finally:
        monkeypatch.setattr(QMessageBox, "exec", real_exec)
    assert result is False  # 没有点「确认停止」按钮
    # 断言的是「用户能不能看懂要终止谁」，不赌平台窗口标题：
    # macOS 的 QMessageBox 是系统原生对话框，windowTitle() 在那边为空
    # （CI 实测 macos-latest 红、Windows/Linux 绿），标题不是语义承载点。
    assert "确认停止" in captured["text"]
    assert "3080" in captured["informative"]
    assert "13320" in captured["informative"]
    assert "确认停止" in captured["buttons"]
    assert "取消" in captured["buttons"]
    del app, tmp_path


def test_confirm_dialog_when_nothing_running(monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    real_exec = QMessageBox.exec
    captured: dict = {}

    def fake_exec(self):
        captured["informative"] = self.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    try:
        hl._confirm_harness_stop(None, None, restart=True)
    finally:
        monkeypatch.setattr(QMessageBox, "exec", real_exec)
    assert "没有检测到" in captured["informative"]
    del app


def test_launch_harness_gui_actions_without_confirmation_for_start(monkeypatch):
    """start 动作不得弹确认框（旧行为保持：点一下就能用）。"""
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    calls: list[str] = []

    def fail_exec(self):  # pragma: no cover - 被调用即失败
        calls.append("dialog")
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fail_exec)
    # 替身必须收 ``target``：不收会让 worker 里的调用抛 TypeError 被吞成 error
    # （本用例只断言 calls 为空，静默走 error 分支也能「绿」）。
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda port=hl.DEFAULT_PORT, *, open_browser=True, target="auto":
            ("already", "http://127.0.0.1:3080"),
    )

    class _Pet:
        def show_bubble(self, text, duration=0):
            calls.append("bubble")

    hl.launch_harness_gui(_Pet(), action="start")
    # 等后台线程把 singleShot 推回 GUI 线程
    import time

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not calls:
        app.processEvents()
        time.sleep(0.01)
    assert calls == [], "start 不应弹窗也不应冒泡（already 复用是静默的）"
    del app


def test_start_action_threads_target_to_launch_harness(monkeypatch):
    """start 动作必须把 ``target`` 原样交给 ``launch_harness``，且不得被 worker 吞掉。

    回归（2026-10 双目标）：worker 里 ``target = describe_harness_process()`` 让
    参数 ``target`` 变成局部变量，start 分支新增的 ``launch_harness(target=target)``
    抛 UnboundLocalError，被 worker 的 ``except Exception`` 吞成 status="error"——
    所有「启动」入口静默失败（菜单点了没反应）。本用例钉住「参数真到达」这一环。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    calls: list[dict] = []
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda **kw: calls.append(kw) or ("already", "http://127.0.0.1:38080"),
    )

    class _Pet:
        def show_bubble(self, text, duration=0):
            pass

    hl.launch_harness_gui(_Pet(), action="start", target="desktop")
    import time

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not calls:
        app.processEvents()
        time.sleep(0.01)
    assert calls == [{"target": "desktop"}], "target 必须原样传到 launch_harness"
    del app


def test_gui_desktop_already_without_window_is_actionable(monkeypatch):
    """issue #359 场景 B 的用户侧：不能只给 6 秒气泡，必须给可操作的恢复路径。"""
    from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

    app = QApplication.instance() or QApplication([])
    seen: dict = {}

    def fake_exec(self):
        seen["text"] = self.text()
        seen["informative"] = self.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(
        hl, "launch_harness", lambda **kw: ("already", hl.DESKTOP_ALREADY_NO_WINDOW))

    class _Pet(QWidget):
        """真实调用方传的是宿主窗口（QWidget），模态框的父窗口须是真的 QWidget。"""

        def __init__(self):
            super().__init__()
            self.bubbles: list = []

        def show_bubble(self, text, duration=0):
            self.bubbles.append(text)

    pet = _Pet()
    hl.launch_harness_gui(pet, action="start", target="desktop")
    import time

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not seen:
        app.processEvents()
        time.sleep(0.01)
    assert seen, "「有进程没界面」必须给出用户可见的反馈"
    assert "可显示的窗口" in seen["text"]
    assert "5~10 秒后再点一次" in seen["informative"], "恢复步骤要写清怎么做"
    assert "任务管理器" in seen["informative"], (
        "实机验证里进程会长时间驻留（关闭窗口后 60s 仍在），必须有兜底恢复路径")
    assert pet.bubbles == [], "这种状态不能只用一闪而过的气泡说完（原 issue 的核心）"
    del pet, app


def test_gui_desktop_window_raised_says_so_without_dialog(monkeypatch):
    """场景 A：窗口真被唤起 → 气泡说明「已切到前台、没有重复启动」，不弹模态框。"""
    from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

    app = QApplication.instance() or QApplication([])
    dialogs: list = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: dialogs.append(1) or 0)
    monkeypatch.setattr(
        hl, "launch_harness", lambda **kw: ("already", hl.DESKTOP_ALREADY_WINDOW))

    class _Pet(QWidget):
        def __init__(self):
            super().__init__()
            self.bubbles: list = []

        def show_bubble(self, text, duration=0):
            self.bubbles.append((text, duration))

    pet = _Pet()
    hl.launch_harness_gui(pet, action="start", target="desktop")
    import time

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not pet.bubbles:
        app.processEvents()
        time.sleep(0.01)
    assert pet.bubbles, "唤起成功也要说明发生了什么"
    text, duration = pet.bubbles[0]
    assert "切到前台" in text and "没有重复启动" in text
    assert duration >= 6000, "这条消息不能一闪而过"
    assert dialogs == [], "窗口已到前台时不必再弹模态框"
    del pet, app


def test_stop_harness_path_is_reachable_from_module_public_names():
    """菜单/上层只依赖这些名字，改名要连测试一起改。"""
    for name in (
        "stop_harness", "restart_harness", "find_harness_process",
        "describe_harness_process", "listener_pids", "process_command_line",
    ):
        assert callable(getattr(hl, name)), name
    assert Path(hl.__file__).name == "harness_launcher.py"


# ------------------------------------------------------------ 菜单接线
def _menu_labels(menu):
    return [action.text() for action in menu.actions() if not action.isSeparator()]


def _harness_submenu(menu):
    action = next(
        action for action in menu.actions() if action.text() == "DeepSeek Harness"
    )
    return action.menu()


def test_harness_submenu_wires_three_lifecycle_actions(tmp_path, monkeypatch):
    """子菜单齐全，且各自绑到正确的 (action, target)（启动/重启/停止 不能串线）。

    启动是**双目标**（2026-10）：web 界面 / 桌面端界面各一个入口；重启/停止仍
    只有一套（只作用于 web 服务进程，不跟随拉起目标）。
    """
    from PySide6.QtWidgets import QApplication, QMenu

    app = QApplication.instance() or QApplication([])
    from pet.context_menus.shared import add_harness

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "pet.context_menus.shared.launch_harness_gui",
        lambda pet, action="start", target="auto": calls.append((action, target)),
    )

    class _Pet:
        pass

    menu = QMenu()
    add_harness(menu, _Pet())
    submenu = _harness_submenu(menu)
    assert _menu_labels(submenu) == [
        "启动 dsh web 界面", "启动桌面端界面", "重启服务", "停止服务",
    ]
    for action in submenu.actions():
        action.trigger()
    # 菜单可见时的回调会被推迟到关闭后执行；这里直接驱动菜单关闭路径
    menu.close()
    app.processEvents()
    assert calls == [
        ("start", "web"), ("start", "desktop"), ("restart", "auto"), ("stop", "auto"),
    ]
    del app, tmp_path


def test_lite_build_hides_the_harness_submenu(tmp_path, monkeypatch):
    """no-chat 打包变体（chat_build_capable=False）连 DeepSeek Harness 子菜单都不显示。

    门禁：注册表 ``harness`` 的可用性 = 构建变体能力 ``chat_build_capable``
    （2026-10-21 起替代 on_open_chat 回调的历史误绑——chat 功能模块停用时
    harness 照常出现，只跟着 no-chat 变体走；模块显隐归功能投影 system_tools）。
    """
    from PySide6.QtWidgets import QApplication, QMenu

    from pet.context_menus.registry import MENU_ACTIONS

    app = QApplication.instance() or QApplication([])

    class _LitePet:          # no-chat 打包变体：构建能力缺席
        cfg: dict = {}
        chat_build_capable = False

    class _FullPet:
        cfg: dict = {}

        def on_open_chat(self):
            return None

    assert "harness" not in MENU_ACTIONS.available_ids(_LitePet())
    assert "harness" in MENU_ACTIONS.available_ids(_FullPet())

    # 子菜单的顶层标题（旧的平级项「启动 DeepSeek Harness」已不存在）：
    # 轻量替身也验证四个入口都在子菜单内、不会绕过门禁漏成平级项。
    from pet.context_menus.shared import add_harness

    class _Pet:
        pass

    menu = QMenu()
    add_harness(menu, _Pet())
    assert "DeepSeek Harness" in _menu_labels(menu)
    assert "启动 dsh web 界面" not in _menu_labels(menu)
    assert "启动桌面端界面" not in _menu_labels(menu)
    assert "停止服务" not in _menu_labels(menu)
    submenu = _harness_submenu(menu)
    assert _menu_labels(submenu) == [
        "启动 dsh web 界面", "启动桌面端界面", "重启服务", "停止服务",
    ]
    menu.close()
    app.processEvents()
    del app, tmp_path, monkeypatch


# ------------------------------------------------------------ GUI 线程模型（复审 P1-3/P1-4）
def test_harness_submenu_actions_close_on_trigger(tmp_path, monkeypatch):
    """四个 Harness 入口都必须 close_on_trigger：菜单先关闭、回调延迟执行，
    确认框才不会在 macOS 原生菜单跟踪会话里被 AppKit 抑制。"""
    from PySide6.QtWidgets import QApplication, QMenu

    app = QApplication.instance() or QApplication([])
    from pet.context_menus.shared import add_harness

    class _Pet:
        pass

    menu = QMenu()
    add_harness(menu, _Pet())
    submenu = _harness_submenu(menu)
    assert _menu_labels(submenu) == [
        "启动 dsh web 界面", "启动桌面端界面", "重启服务", "停止服务",
    ]
    for action in submenu.actions():
        assert bool(action.property("closeOnTrigger")), action.text()
    menu.close()
    app.processEvents()
    del app, tmp_path, monkeypatch


def test_launch_harness_gui_probes_off_gui_thread(monkeypatch):
    """停止/重启的进程反查（PowerShell，最长 10s）必须在 worker 线程执行：
    点菜单后 GUI 线程不得被 describe_harness_process 阻塞。"""
    import threading
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    gui_thread = threading.current_thread()
    probe_threads: list = []

    def fake_probe():
        probe_threads.append(threading.current_thread())
        return None

    monkeypatch.setattr(hl, "describe_harness_process", fake_probe)
    monkeypatch.setattr(hl, "_confirm_harness_stop",
                        lambda parent, target, *, restart: False)

    class _Pet:
        def show_bubble(self, text, duration=0):
            pass

    hl.launch_harness_gui(_Pet(), action="stop")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not probe_threads:
        app.processEvents()
        time.sleep(0.01)
    assert probe_threads, "停止动作必须先反查进程"
    assert probe_threads[0] is not gui_thread, "反查不得在 GUI 线程同步执行"
    del app


def test_launch_harness_gui_stop_declined_never_calls_stop(monkeypatch):
    """确认框取消：stop_harness 不得被调用（破坏性动作的闸门）。"""
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    calls: list[str] = []
    monkeypatch.setattr(hl, "describe_harness_process", lambda: None)
    monkeypatch.setattr(hl, "_confirm_harness_stop",
                        lambda parent, target, *, restart: False)
    monkeypatch.setattr(hl, "stop_harness",
                        lambda port=hl.DEFAULT_PORT: calls.append("stop") or ("stopped", "ok"))

    class _Pet:
        def show_bubble(self, text, duration=0):
            pass

    hl.launch_harness_gui(_Pet(), action="stop")
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert calls == []
    del app


def test_launch_harness_gui_stop_confirmed_runs_in_worker(monkeypatch):
    """确认停止：stop_harness 在 worker 线程执行，结果经 singleShot 回 GUI 冒泡。"""
    import threading
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    gui_thread = threading.current_thread()
    stop_threads: list = []
    bubbles: list[str] = []
    monkeypatch.setattr(hl, "describe_harness_process", lambda: None)
    monkeypatch.setattr(hl, "_confirm_harness_stop",
                        lambda parent, target, *, restart: True)

    def fake_stop(port=hl.DEFAULT_PORT):
        stop_threads.append(threading.current_thread())
        return "stopped", "已停止。"

    monkeypatch.setattr(hl, "stop_harness", fake_stop)

    class _Pet:
        def show_bubble(self, text, duration=0):
            bubbles.append(text)

    hl.launch_harness_gui(_Pet(), action="stop")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not bubbles:
        app.processEvents()
        time.sleep(0.01)
    assert stop_threads and stop_threads[0] is not gui_thread
    assert bubbles == ["已停止。"]
    del app


def test_launch_harness_gui_confirm_raises_does_not_hang_worker(monkeypatch):
    """确认框回调抛异常（父窗口销毁/对话框构造失败）：worker 必须收尾并
    给出错误反馈，不得永久挂起零反馈，且不得执行停止。"""
    import time

    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(hl, "describe_harness_process", lambda: None)

    def boom(parent, target, *, restart):
        raise RuntimeError("parent destroyed")

    monkeypatch.setattr(hl, "_confirm_harness_stop", boom)
    criticals: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "critical",
        lambda *a, **k: criticals.append(str(a[-1]) if a else ""))
    stops: list = []
    monkeypatch.setattr(
        hl, "stop_harness",
        lambda port=hl.DEFAULT_PORT: stops.append(1) or ("stopped", "ok"))

    class _Pet:
        def show_bubble(self, text, duration=0):
            pass

    hl.launch_harness_gui(_Pet(), action="stop")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not criticals:
        app.processEvents()
        time.sleep(0.01)
    assert criticals, "确认框异常必须给出错误反馈（worker 不得静默挂死）"
    assert "parent destroyed" in criticals[0]
    assert stops == [], "确认框异常时不得执行停止"
    del app
# ------------------------------------------------------------ POSIX 进程树终止（复审 P1）

# 本文件 autouse fixture 把 hl._terminate_process_tree 打桩成 no-op（破坏性边界），
# 这里在导入期（fixture 应用前）存下真函数，本组用例显式换回去。
_REAL_TERMINATE_PROCESS_TREE = hl._terminate_process_tree

def _patch_posix(monkeypatch, calls, *, pgid=4321, own_pgrp=9999):
    """命名空间级假 os/signal：只换本函数用到的成员，不动全局 os.name
    （pathlib 等会按 os.name 实例化路径类）；Windows 的 signal 没有
    SIGKILL，钉一个带齐常量的假 signal（sig 用 15/9 断言）。

    平台分支本身走 ``pet.platform_facts``（唯一事实来源）：这里显式钉
    "不是 Windows"，不再靠假 ``os.name`` 间接翻面。"""
    import types

    monkeypatch.setattr(platform_facts, "is_windows", lambda: False)
    monkeypatch.setattr(hl, "os", types.SimpleNamespace(
        getpgid=lambda pid: pgid,
        getpgrp=lambda: own_pgrp,
        killpg=lambda pg, sig: calls.append(("pg", pg, sig)),
        kill=lambda pid, sig: calls.append(("kill", pid, sig)),
    ))
    monkeypatch.setattr(hl, "signal", types.SimpleNamespace(SIGTERM=15, SIGKILL=9))


def test_terminate_process_tree_posix_kills_group_not_single_pid(monkeypatch):
    """POSIX 分支必须按进程组终止：dsh 常以 npx→node 两层存在，只 kill 顶层
    pid 会留下 node 子进程（docstring 声称'进程树'）。桌宠自拉实例 spawn 时
    start_new_session=True，进程组即 dsh 自己的组，killpg 安全。"""
    calls: list[tuple] = []
    _patch_posix(monkeypatch, calls, pgid=1234)  # 目标是自己的组长
    monkeypatch.setattr(hl, "_terminate_process_tree", _REAL_TERMINATE_PROCESS_TREE)
    monkeypatch.setattr(hl, "is_running_pid", lambda pid: False)

    hl._terminate_process_tree(1234)

    assert ("pg", 1234, 15) in calls
    assert not any(c[0] == "kill" for c in calls), "目标是组长时应按组终止"


def test_terminate_process_tree_posix_never_signals_own_group(monkeypatch):
    """目标进程的组恰好是本进程组时（异常配置），必须回退单 pid kill——
    killpg 打自己的组会把桌宠一起带走。"""
    calls: list[tuple] = []
    _patch_posix(monkeypatch, calls, pgid=1234, own_pgrp=1234)  # 目标组即本进程组
    monkeypatch.setattr(hl, "_terminate_process_tree", _REAL_TERMINATE_PROCESS_TREE)
    monkeypatch.setattr(hl, "is_running_pid", lambda pid: False)

    hl._terminate_process_tree(1234)

    assert not any(c[0] == "pg" for c in calls), "不得对本进程组 killpg"
    assert ("kill", 1234, 15) in calls


def test_terminate_process_tree_posix_escalates_to_group_kill(monkeypatch):
    """TERM 后仍存活：对进程组补 KILL（不是只对单 pid）。"""
    calls: list[tuple] = []
    _patch_posix(monkeypatch, calls, pgid=1234)
    monkeypatch.setattr(hl, "_terminate_process_tree", _REAL_TERMINATE_PROCESS_TREE)
    seq = iter([True, False, True])  # 轮询期内仍存活 → 退出轮询后补 KILL
    monkeypatch.setattr(hl, "is_running_pid", lambda pid: next(seq))

    hl._terminate_process_tree(1234)

    assert ("pg", 1234, 15) in calls
    assert ("pg", 1234, 9) in calls


def test_terminate_process_tree_posix_no_killpg_when_not_group_leader(monkeypatch):
    """目标不是自己组的组长（脚本里 `dsh web &` 后台启动，组属于脚本）：
    回退单 pid kill——killpg 会把整个脚本组连带终止，爆炸半径宁小勿大。"""
    calls: list[tuple] = []
    _patch_posix(monkeypatch, calls, pgid=4321)  # 4321 != pid(1234)：目标非组长
    monkeypatch.setattr(hl, "_terminate_process_tree", _REAL_TERMINATE_PROCESS_TREE)
    monkeypatch.setattr(hl, "is_running_pid", lambda pid: False)

    hl._terminate_process_tree(1234)

    assert not any(c[0] == "pg" for c in calls), "目标非组长时不得 killpg"
    assert ("kill", 1234, 15) in calls
