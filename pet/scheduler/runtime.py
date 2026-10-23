# -*- coding: utf-8 -*-
"""进程级装配：调度器服务的创建、在场三源的取用、工具注册表的最小面（SPEC v3 §3.2）。

**为什么放在这里而不是 `SharedSubsystems`**：后者是"呈现/探测扇出"的容器，而调度器是
"有持久状态的业务服务"，生命周期与门控方式跟 `todo_service` 同族（懒创建 + 配置门控 +
退出释放）。放对的容器比"看起来都在共享层"重要。

**为什么在场判定不新造探测器**（D8）：三源全是既有信号——免打扰取
`quiet_mode.shared_quiet_state().suppression_active()`，挂起/锁屏由 `session_watcher` 的
`on_suspend_change` 回填，空闲秒数取 `vision.get_system_idle_seconds()`（一次
`GetLastInputInfo`），呈现面取共享 proxy 的 `has_presentation_target()`。本模块只做转发。
"""

from __future__ import annotations

import logging
import threading

from . import engine
from .service import SchedulerService, ServiceDelivery

__all__ = [
    "build_service",
    "clear_service",
    "make_tool_runner",
    "peek_service",
    "presence_provider",
    "set_service",
]

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_SERVICE: SchedulerService | None = None


def peek_service() -> SchedulerService | None:
    """只读当前进程的调度器（**不装配**）：工具面与菜单用它，避免顺手建一遍服务。"""
    return _SERVICE


def set_service(service: SchedulerService | None) -> None:
    global _SERVICE
    with _LOCK:
        _SERVICE = service


def clear_service() -> None:
    set_service(None)


def presence_provider(app):
    """在场快照的取用口（每次 fire 现取一次，不做常驻状态，§2.6.1）。"""

    def _snapshot() -> engine.Presence:
        quiet = False
        surface = True
        idle_s = 0.0
        try:
            from .. import quiet_mode

            config = getattr(app, "config", None)
            also_on_fullscreen = quiet_mode.DEFAULT_QUIET_ALSO_ON_FULLSCREEN
            if config is not None:
                also_on_fullscreen = bool(
                    config.get("quiet_also_on_fullscreen", also_on_fullscreen)
                )
            quiet = bool(
                quiet_mode.shared_quiet_state().suppression_active(
                    also_on_fullscreen=also_on_fullscreen
                )
            )
        except Exception:  # noqa: BLE001 - 免打扰取不到按"没有免打扰"
            log.debug("读取免打扰状态失败", exc_info=True)
        try:
            from .. import vision

            idle_s = float(vision.get_system_idle_seconds())
        except Exception:  # noqa: BLE001 - Windows 之外没有 GetLastInputInfo
            idle_s = 0.0
        try:
            shell = getattr(app, "shell", None)
            shared = getattr(shell, "_shared", None)
            proxy = getattr(shared, "proxy", None)
            if proxy is not None:
                surface = bool(proxy.has_presentation_target())
            else:
                win = getattr(app, "win", None)
                surface = bool(win is not None and win.isVisible())
        except Exception:  # noqa: BLE001 - 呈现面判定失败按"有"（保守方向留给动作行）
            surface = True
        return engine.presence_snapshot(quiet=quiet, idle_s=idle_s, surface=surface)

    return _snapshot


def make_tool_runner(config):
    """定时任务能用到的工具面（最小、只读 + 工作区写 + 联网检索）。

    刻意**不**复用 `build_registry`：那条路径会装配执行器（跑启用自检、恢复扫描），
    而调度器只在自己要执行 `action.class == "exec"` 时才需要执行器。这里按配置装配
    `fs_*` / `web_*` / `fs_write` 这几族，与对话侧同一批 `ToolSpec` 工厂，因此参数语义
    不会分叉。

    诚实边界：`memory_*` 与屏幕工具不在这一面里（前者需要按角色解析记忆文件、
    后者需要 GUI 抓屏通道注入）。声明了这些动作的任务到点会记 `failed/tool_error`。
    """
    holder: dict = {}
    lock = threading.Lock()

    def _registry():
        with lock:
            if "registry" in holder:
                return holder["registry"]
            registry = None
            try:
                from ..chat import agent_tools as agent_tools_module

                tools: list = []
                roots = agent_tools_module.fs_roots_from_config(
                    config.get("chat_agent_fs_roots", "")
                )
                if roots:
                    tools.extend(agent_tools_module._fs_tools(roots))  # noqa: SLF001 - 同包工厂
                settings = getattr(config, "web_search", None)
                if settings is not None and bool(getattr(settings, "enabled", False)):
                    tools.extend(agent_tools_module._web_tools(config, settings))  # noqa: SLF001
                if _write_enabled(config):
                    from ..chat.agent_write import resolve_workspace_root, write_tools
                    from ..config import default_agent_write_root

                    root = resolve_workspace_root(
                        config.get("chat_agent_write_root", ""),
                        default=default_agent_write_root(),
                    )
                    # 刻意**不**传只读根：定时任务里 fs_move 只能搬工作区内部，
                    # 免得「到点了把下载里的文件移走」这种无人确认的真删除。
                    tools.extend(write_tools(root))
                registry = agent_tools_module.ToolRegistry(tools) if tools else None
            except Exception:  # noqa: BLE001 - 装配失败 → 动作记 failed/tool_error
                log.exception("定时任务工具面装配失败")
                registry = None
            holder["registry"] = registry
            return registry

    def runner(name: str, args: dict) -> tuple[bool, str, str]:
        registry = _registry()
        if registry is None:
            return False, "tool_unavailable", ""
        outcome = registry.run(name, args)
        return bool(outcome.ok), str(outcome.code or ""), str(outcome.text)

    return runner


def _write_enabled(config) -> bool:
    flag = config.get("chat_agent_write_enabled", False)
    if isinstance(flag, str):
        return flag.strip().lower() in {"1", "true", "yes", "on"}
    return bool(flag)


def _peek_coordinator():
    from ..chat.exec_runtime import peek_exec_runtime

    runtime = peek_exec_runtime()
    return None if runtime is None else runtime.coordinator


def build_service(app) -> SchedulerService | None:
    """按配置装配一次（进程级单例由调用方持有）。`config.dir` 缺失 → ``None``。"""
    config = getattr(app, "config", None)
    config_dir = getattr(config, "dir", None)
    if config_dir is None:
        return None
    instance_id = str(getattr(config, "instance_id", "") or "")
    presence = presence_provider(app)

    confirmer = None
    try:
        from .create_confirm import QtScheduleConfirm

        confirmer = QtScheduleConfirm(parent_provider=lambda: getattr(app, "win", None))
    except Exception:  # noqa: BLE001 - 没有 Qt/建不出确认面：创建一律 no_surface（fail-closed）
        log.exception("定时任务确认面装配失败（本次无法创建任务）")

    service = SchedulerService(
        config_dir=config_dir,
        instance_id=instance_id,
        delivery=ServiceDelivery(app, presence),
        presence_provider=presence,
        enabled_provider=lambda: bool(config.get("scheduler_enabled", False)),
        coordinator_provider=_peek_coordinator,
        tool_runner=make_tool_runner(config),
        confirmed_by=confirmer,
    )
    return service
