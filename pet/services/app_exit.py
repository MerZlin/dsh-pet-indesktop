"""The one application-exit sequence, owned by AppShell in both topologies."""
from __future__ import annotations

import logging

from PySide6.QtCore import QEvent, QObject


def run_step(label, fn) -> None:
    try:
        fn()
    except Exception:
        logging.exception("退出收口失败（%s）", label)


class QuitFilter(QObject):
    def __init__(self, shell):
        super().__init__(shell.app)
        self._shell = shell

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        # QApplication handles Quit by closing top-level windows before it
        # emits aboutToQuit. Settle before that implicit window traversal.
        if event.type() == QEvent.Type.Quit:
            self._shell._on_about_to_quit()
        return False


def close_application(shell) -> None:
    if getattr(shell, "_exit_started", False):
        return
    shell._exit_started = True
    run_step("关闭进程派生闸门", shell._mark_session_ending)
    instances = tuple(shell._instances)
    overlay = getattr(shell, "_overlay_shell", None)
    app = getattr(shell, "app", None)
    if isinstance(app, QObject):
        app.setProperty("petExitManaged", True)

    for inst in instances:
        shell._close_instance_chat_windows(inst, app_exit=True)
        panel = getattr(inst, "assistant_panel", None)
        if isinstance(panel, QObject):
            run_step("关闭助手窗", lambda: _close_assistant(panel))
    if overlay is not None:
        run_step("结算合成窗快速对话", overlay._settle_quick_chat_for_app_exit)
    island_chat = getattr(shell, "island_chat", None)
    if island_chat is not None:
        shell.island_chat = None
        run_step("关闭灵动岛对话", lambda: shell._finish_chat_surface(island_chat, app_exit=True))

    for inst in reversed(instances):
        shell._close_instance_for_app_exit(inst)
    if overlay is not None:
        for label, step in overlay.exit_steps():
            run_step(label, step)

    run_step("关闭会话写盘 worker", _close_session_writers)
    run_step("关闭聊天服务", lambda: _close_chat_services(shell))
    run_step("冲刷记忆命中", shell._flush_chat_memory_hits)
    run_step("关闭回复朗读", shell._release_chat_reply_reader)
    for name in ("todo_service", "voice_chime_service", "festival_service"):
        service = getattr(shell, name, None)
        if service is not None:
            run_step(name, service.stop)
    scheduler = getattr(shell, "scheduler_service", None)
    if scheduler is not None:
        run_step("关闭定时任务", lambda: scheduler.stop(cause="app_exit"))
    body = getattr(shell, "island_collision", None)
    if body is not None:
        run_step("停止灵动岛碰撞体", body.stop)
    hotkeys = getattr(shell, "_hotkeys", None)
    if hotkeys is not None:
        run_step("注销全局快捷键", hotkeys.uninstall)
    shared = getattr(shell, "_shared", None)
    if shared is not None:
        run_step("关闭共享子系统", shared.stop_all)
    hub = getattr(shell, "_decode_hub", None)
    if hub is not None:
        run_step("关闭共享解码", hub.stop_all)
    if not getattr(shell, "_session_end_done", False):
        run_step("停止自拉起的 dsh 服务", shell._stop_self_launched_harness)
        run_step("停止帧率采集", lambda: shell._teardown_fps_capture(terminate_session=True))
    watcher = getattr(shell, "_session_watcher", None)
    if watcher is not None:
        run_step("摘除会话探测器", watcher.uninstall)
    run_step("摘除配置监听", shell._teardown_config_watcher)


def _close_assistant(panel) -> None:
    panel.setProperty("petAppExit", True)
    panel.close()


def _close_session_writers() -> None:
    try:
        from ..chat.session_store import close_all_writers
    except ImportError:
        return  # no-chat 包没有 writer
    if not close_all_writers(permanent=True):
        logging.warning("退出时会话写盘 worker 未干净关闭")


def _close_chat_services(shell) -> None:
    try:
        from ..chat.service import ChatService, shutdown_live_services
    except ImportError:
        return
    ChatService.unregister_global_finished(shell._on_global_chat_finished)
    shutdown_live_services()
