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

import functools
import logging
import threading

from . import engine, policy
from .service import SchedulerService, ServiceDelivery

__all__ = [
    "UNMOUNTED_TOOLS",
    "build_service",
    "clear_service",
    "make_tool_runner",
    "peek_service",
    "presence_provider",
    "set_service",
]

log = logging.getLogger(__name__)

#: 能力表（`policy.TOOL_CAPABILITIES`）里有、但定时任务**装配不到**的工具。
#: 唯一来源是 `policy.UNMOUNTED_TOOLS`（纯逻辑层要在创建期读它，不能反过来 import
#: 本模块）：屏幕工具需要 GUI 抓屏通道注入，调度器没有这条通道。这份清单是**声明**
#: 不是默许——创建期已经拒（`model.REJECT_TOOL_NOT_MOUNTED`），到点的 `tool_error`
#: 只是兜底；`tests/test_scheduler_runtime.py` 的漂移守卫要求能力表里的每个工具要么
#: 真的挂在注册表上，要么明确登记在这里。
UNMOUNTED_TOOLS = policy.UNMOUNTED_TOOLS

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


def _config_fingerprint(config) -> tuple:
    """注册表装配结果依赖的配置指纹（缓存键的另一半）。

    **这份清单必须与 `_build_registry` 实际读到的配置一一对应**：多一项只是多重建
    一次，漏一项就是"改了设置、旧授权还在生效"。逐条对应关系：

    - `chat_agent_fs_roots` → 只读白名单根（`_fs_tools(roots)`）；
    - `chat_agent_write_enabled` → 写工具到底挂不挂；
    - `chat_agent_write_root` → `write_tools(root)` 把工作区根**固定在闭包**里；
    - `web_search.enabled` / `.fetch_pages` / `timeout` / `verify_ssl` → 联网那一族；
    - `dir` / `instance_id` → 记忆文件与工具审计文件的落点。

    值取**原始配置值**而不是解析后的路径：解析（`resolve_workspace_root` /
    `fs_roots_from_config`）要 stat 磁盘，而这里每次工具调用都会跑一次。
    """
    settings = getattr(config, "web_search", None)
    return (
        str(getattr(config, "dir", "") or ""),
        str(getattr(config, "instance_id", "") or ""),
        str(config.get("chat_agent_fs_roots", "") or ""),
        _write_enabled(config),
        str(config.get("chat_agent_write_root", "") or ""),
        bool(settings is not None and getattr(settings, "enabled", False)),
        bool(getattr(settings, "fetch_pages", True)),
        getattr(config, "timeout", None),
        bool(getattr(config, "verify_ssl", True)),
    )


def make_tool_runner(config):
    """定时任务能用到的工具面（按角色装配：只读 + 工作区写 + 联网检索 + 写记忆）。

    刻意**不**复用 `build_registry`：那条路径会装配执行器（跑启用自检、恢复扫描），
    而调度器只在自己要执行 `action.class == "exec"` 时才需要执行器。这里按配置装配
    `fs_*` / `web_*` / `fs_write` / `memory_remember` 这几族，与对话侧同一批 `ToolSpec`
    工厂，因此参数语义、凭据闸、三层锁全部继承，不会分叉。

    **注册表按「角色 + 配置指纹」缓存**（:func:`_config_fingerprint`）：记忆文件、红线
    记忆与审计归属按角色分开，同一角色同一配置共用一份（红线记忆每个注册表只读一次
    盘）。指纹不是优化而是**安全边界**——只按角色缓存时，用户在设置里关掉「允许写文件」
    或改掉工作区根之后，旧注册表里的写入工具仍然可用，`fs_move` 还会从**旧根**搬源
    文件（真删除）。`character` 缺失 → **不挂记忆工具**（fail-closed：一句长期事实记进
    哪个角色的记忆里，必须由任务定义决定，装配层不猜）。

    `runner(name, args, *, character="")`：`character` 是角色 id，由动作层从任务定义里
    带过来（与聊天侧 `character_id` 同一命名空间）。

    诚实边界：屏幕工具（`screen_ocr` / `screen_look`）仍不在这一面里，见
    :data:`UNMOUNTED_TOOLS`；这类动作**创建期**就被拒（`tool_not_mounted`），到点的
    `failed/tool_error` 只是历史任务的兜底。
    """
    cache: dict[tuple, object] = {}
    lock = threading.Lock()

    def _registry(character: str):
        key_character = str(character or "").strip()
        key = (key_character, _config_fingerprint(config))
        with lock:
            if key in cache:
                return cache[key]
            registry = _build_registry(config, key_character)
            cache[key] = registry
            return registry

    def runner(name: str, args: dict, *, character: str = "") -> tuple[bool, str, str]:
        registry = _registry(character)
        if registry is None:
            return False, "tool_unavailable", ""
        outcome = registry.run(name, args)
        return bool(outcome.ok), str(outcome.code or ""), str(outcome.text)

    return runner


def _build_registry(config, character: str):
    """一个角色的工具注册表；装配失败 → ``None``（动作记 `failed/tool_error`）。"""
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
        memory_tools, lesson_source = _memory_face(config, character, agent_tools_module)
        tools.extend(memory_tools)
        if not tools:
            return None
        return agent_tools_module.ToolRegistry(
            tools,
            audit=_tool_audit(config, character, agent_tools_module),
            lesson_source=lesson_source,
        )
    except Exception:  # noqa: BLE001 - 装配失败 → 动作记 failed/tool_error
        log.exception("定时任务工具面装配失败")
        return None


def _memory_face(config, character: str, agent_tools_module):
    """`(记忆工具, 红线网关)`：character 缺失或记忆路径解析不了 → 两者都不挂（fail-closed）。

    两者必须一起装：只给工具不给 `lesson_source`，定时的写动作就绕过了动作红线
    （`fs_write` 的定时路径此前正在裸奔——这正是本批次要修的第二个洞）。
    """
    if not character:
        return [], None
    try:
        from ..chat.memory import memory_path

        path = memory_path(
            config.dir, str(getattr(config, "instance_id", "") or ""), character
        )
    except Exception:  # noqa: BLE001 - 路径解析失败 → 只少掉记忆这一族
        log.warning("定时任务记忆路径解析失败（本角色不挂记忆工具，也不挂红线网关）")
        return [], None
    tools = agent_tools_module._memory_tools(path)  # noqa: SLF001 - 同包工厂
    # 红线网关：同一份记忆既是工具的存储，也是动作前约束的来源（与对话侧同款惰性读取）。
    lesson_source = functools.partial(agent_tools_module._load_entries, path)  # noqa: SLF001
    return tools, lesson_source


def _tool_audit(config, character: str, agent_tools_module):
    """逐工具审计（`AgentAuditLog`）；装配失败 → ``None``（动作照跑，只是少了这行记录）。

    与记忆面**解耦**：记忆路径解析失败不该让 `fs_write` 连审计都没有。审计正文口径沿用
    `AgentAuditLog` 的 `summarize_args`（`text` 只记 `text_chars`），本文件不新增存正文。
    注册表按角色缓存，所以这里不带 occurrence key（详见 PR 报告 §七-2）。
    """
    if not character:
        return None
    try:
        from . import store

        return agent_tools_module.AgentAuditLog(
            store.tool_audit_path(config.dir, str(getattr(config, "instance_id", "") or "")),
            character=character,
            session="scheduler",
        )
    except Exception:  # noqa: BLE001 - 审计装配失败：告警但不挡住工具
        log.warning("定时任务工具审计装配失败（本次工具调用没有审计行）")
        return None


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
