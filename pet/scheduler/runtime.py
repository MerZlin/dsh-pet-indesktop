# -*- coding: utf-8 -*-
"""进程级装配：调度器服务的创建、在场三源的取用、工具注册表的最小面（SPEC v3 §3.2）。

**为什么放在这里而不是 `SharedSubsystems`**：后者是"呈现/探测扇出"的容器，而调度器是
"有持久状态的业务服务"，生命周期与门控方式跟 `todo_service` 同族（懒创建 + 配置门控 +
退出释放）。放对的容器比"看起来都在共享层"重要。

**为什么在场判定不新造探测器**（D8）：三源全是既有信号——免打扰取
`quiet_mode.shared_quiet_state().suppression_active()`，挂起/锁屏由 `session_watcher` 的
`on_suspend_change` 回填，空闲秒数取 `desktop_facts.get_system_idle_seconds()`（一次
`GetLastInputInfo`），呈现面取共享 proxy 的 `has_presentation_target()`。本模块只做转发。
"""

from __future__ import annotations

import functools
import hashlib
import logging
import threading
from typing import TYPE_CHECKING

from . import engine, policy

if TYPE_CHECKING:
    from .service import SchedulerService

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


def harness_connected(client) -> None:
    service = peek_service()
    if service is not None and service.started:
        service.receipt_connection_ready.emit(client)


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
            from .. import desktop_facts

            idle_s = float(desktop_facts.get_system_idle_seconds())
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


def host_surface_available(app) -> bool:
    """Confirm only while the desktop can actually present the card."""
    try:
        if getattr(app, "_scheduler_suspended", False):
            return False
        shell = getattr(app, "shell", None)
        if getattr(getattr(shell, "driver", None), "suspended", False):
            return False
        proxy = getattr(getattr(shell, "_shared", None), "proxy", None)
        if proxy is not None:
            return bool(proxy.has_presentation_target())
        win = getattr(app, "win", None)
        return bool(win is not None and win.isVisible()
                    and not getattr(win, "isMinimized", lambda: False)())
    except Exception:  # noqa: BLE001 - confirmation requires positive evidence
        log.debug("定时任务确认面不可用", exc_info=True)
        return False


def _key_digest(value) -> str:
    """凭据摘要（**明文不进缓存键**）：只用来让"换了 Key"这件事改变指纹。

    为什么不直接放明文：`_config_fingerprint` 的结果会作为字典键存在内存里，也可能
    出现在断言/诊断输出中。摘要长度取 12 位十六进制——这里只需要"变了没有"，不是
    身份认证，碰撞后果仅是"沿用旧 Key"（与不加这一项等价），不是新的安全边界。
    """
    text = str(value or "")
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _web_settings(config):
    """联网设置的**唯一真实入口**：`config.chat_settings().web_search`。

    真实 `Config` **没有** `web_search` 属性（chat 那半边的设置放在 `data["chat"]`
    里，只经 `chat_settings()` 解析成 `ChatSettings`）。这里曾经写的是
    `getattr(config, "web_search", None)`：永远拿到 None，于是用户在设置里开了联网
    搜索，定时任务里也从来没有 `web_search` / `web_fetch`——而创建期能力表照样放行
    （`policy.TOOL_CAPABILITIES`），用户等一天才看到 `failed/tool_error`。

    返回的 `WebSearchSettings` 正好是 `agent_tools._web_tools` 需要的形状：
    `enabled` / `fetch_pages` / `engine` / `max_results` / `resolve_api_key()`。

    `chat_settings()` 每次都新建一份设置对象，所以调用方**不许**用对象身份做缓存键，
    必须取值进指纹（见 :func:`_config_fingerprint`）。
    """
    getter = getattr(config, "chat_settings", None)
    if not callable(getter):
        log.warning("配置对象没有 chat_settings()：定时任务不挂联网工具")
        return None
    try:
        settings = getter()
    except Exception:  # noqa: BLE001 - 读设置失败 ≠ 整个工具面装配失败
        log.warning("读取 chat_settings() 失败：定时任务不挂联网工具", exc_info=True)
        return None
    return getattr(settings, "web_search", None)


def _config_fingerprint(config) -> tuple:
    """注册表装配结果依赖的配置指纹（缓存键的另一半）。

    **这份清单必须与 `_build_registry` 实际读到的配置一一对应**：多一项只是多重建
    一次，漏一项就是"改了设置、旧授权还在生效"。逐条对应关系：

    - `chat_agent_fs_roots` → 只读白名单根（`_fs_tools(roots)`）；
    - `chat_agent_write_enabled` → 写工具到底挂不挂；
    - `chat_agent_write_root` → `write_tools(root, **write_authorization(config))` 把工作区
      根与写授权的三个注入面**固定在闭包**里。三个面里只有"档位提供者"是活的（它每次写
      现读**已落盘**的 `chat_agent_write_trust_mode`），确认面与记录面在调度器里恒为空
      （这里没有确认窗）。那一键仍然进本指纹：多重建一次只是慢一拍，而"改了设置、旧注册表
      还在按旧口径判"是安全缺陷——把档位键列进来让这条不变量在选择快照式实现时也成立；
    - `chat_settings().web_search` 的 `enabled` / `fetch_pages` / `engine` /
      `max_results` / `api_key_ref` / `api_key`（摘要）→ 联网那一族。`_web_tools`
      把整份设置对象闭包进去了，所以**改了引擎、条数、Key 都必须重建**，只盯
      `enabled` 会让"换了搜索引擎"沿用旧注册表；
    - `timeout` / `verify_ssl` → `_web_tools` 从 `config` 上读的两个网络口径。
      真实 `Config` 两者都没有 → 取 `_web_tools` 自己的缺省值（20 秒夹取 / 校验
      证书）。留这两项是让"将来把 runner 接到 provider 形状的 config 上"时不会漏键；
    - `dir` / `instance_id` → 记忆文件与工具审计文件的落点。

    值取**原始配置值**而不是解析后的路径：解析（`resolve_workspace_root` /
    `fs_roots_from_config`）要 stat 磁盘，而这里每次工具调用都会跑一次。
    """
    web = _web_settings(config)
    return (
        str(getattr(config, "dir", "") or ""),
        str(getattr(config, "instance_id", "") or ""),
        str(config.get("chat_agent_fs_roots", "") or ""),
        _write_enabled(config),
        str(config.get("chat_agent_write_root", "") or ""),
        # 写授权档位（2026-10-31）：档位提供者每次写现读已落盘那一份，所以这一项不是
        # "让它生效"的前提，而是"改了档位必须重建注册表"这条不变量的显式登记（见
        # `_config_fingerprint` 文档）。取原始值：脏值由 `exec_trust.write_trust` 收口。
        str(config.get("chat_agent_write_trust_mode", "") or ""),
        bool(web is not None and getattr(web, "enabled", False)),
        bool(getattr(web, "fetch_pages", True)),
        str(getattr(web, "engine", "") or ""),
        str(getattr(web, "max_results", "") or ""),
        str(getattr(web, "api_key_ref", "") or ""),
        _key_digest(getattr(web, "api_key", "")),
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

    **只有"成功且完整"的装配进缓存**（见 :func:`_build_registry` 的第二个返回值）：
    一次瞬时失败（磁盘抖动、路径暂时不可读）或降级装配（记忆路径解析不了 → 少了记忆
    工具与红线网关）不该被永久钉住，否则环境恢复了也永远拿不到完整工具面。
    """
    cache: dict[tuple, object] = {}
    lock = threading.Lock()

    def _registry(character: str):
        key_character = str(character or "").strip()
        key = (key_character, _config_fingerprint(config))
        with lock:
            if key in cache:
                return cache[key]
            registry, cacheable = _build_registry(config, key_character)
            if registry is not None and cacheable:
                cache[key] = registry
            return registry

    def runner(name: str, args: dict, *, character: str = "") -> tuple[bool, str, str]:
        registry = _registry(character)
        if registry is None:
            return False, "tool_unavailable", ""
        problem, reason = _args_contract_problem(registry, name, args)
        if problem:
            log.warning("定时任务工具调用的参数与真实契约不符（%s）：%s", problem, reason)
            return False, problem, reason
        outcome = registry.run(name, args)
        return bool(outcome.ok), str(outcome.code or ""), str(outcome.text)

    return runner


#: schema `type` → 判定函数。**只认这几种**；schema 声明了别的（枚举数组、`anyOf`
#: 等）就不按类型判，不猜。
_SCHEMA_TYPE_CHECKS = {
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
    "null": lambda value: value is None,
}


def _declared_types(prop) -> tuple[str, ...]:
    """schema 里一个属性声明的类型（`type` 可以是单值或联合数组）。"""
    if not isinstance(prop, dict):
        return ()
    declared = prop.get("type")
    if isinstance(declared, str):
        return (declared,)
    if isinstance(declared, list):
        return tuple(str(item) for item in declared if isinstance(item, str))
    return ()


def _type_problem(args, properties) -> list[str]:
    """按 schema 逐键核**类型**：返回"类型错的键+应有类型"的人话片段（空表 = 都对）。

    `required` 键必须**在且类型对**；非必填键给了就必须类型对（给布尔参数塞字符串同样
    不是"用户确认过的那个值"）。认不出的 schema 类型（未在 :data:`_SCHEMA_TYPE_CHECKS`
    里）不判——不猜。
    """
    if not isinstance(args, dict) or not isinstance(properties, dict):
        return []
    typed: list[str] = []
    for key in sorted(args, key=str):
        if not isinstance(key, str):
            continue
        declared = _declared_types(properties.get(key))
        checks = [(kind, _SCHEMA_TYPE_CHECKS[kind]) for kind in declared
                  if kind in _SCHEMA_TYPE_CHECKS]
        if not checks:
            continue
        value = args[key]
        if any(check(value) for _kind, check in checks):
            continue
        typed.append(f"{key} 应为 {'/'.join(kind for kind, _check in checks)}")
    return typed


def _args_contract_problem(registry, name: str, args) -> tuple[str, str]:
    """执行前的参数契约校验：返回 `(原因码, 人话原因)`，契约成立则 `("", "")`。

    创建期的参数名守卫（`policy.TOOL_CAPABILITIES` ↔ 真实 `ToolSpec.required`）只管
    **新任务**。从磁盘加载的任务不重新过 `build_task`，直接执行：`fs_write` 的旧参数
    是 `{"path": ..., "text": ...}`，而工具读的是 `content`——`_text_arg` 拿不到键就
    返回空串，于是**清空已有文件并报成功**（最差的一种：数据没了还说成了）。

    所以执行前对着**真实 schema**（`registry` 里那份 `ToolSpec.parameters`）核一次：

    - 少一个 `required` 键：拒。缺省值不是用户确认过的那个值（`content` 缺省就是空串）。
    - 多一个 schema 不认识的键：拒。`text` 这种"写入内容挂在没人读的键上"的形态，
      静默忽略等于按缺省值跑，而用户以为它写的是那句话。
    - 值的**类型**与 `properties[key]["type"]` 不符：拒（原因码 `tool_args_type`）。
      只核键集合是不够的：`{"path": "notes.txt", "content": null}` 每个键都在，
      而 `_text_arg` 把 `None` 折成空串——同一个"清空文件还报成功"。显式空串
      `content: ""` 是合法的（那是用户确认过的意图），与 `null` 必须分开。

    未知工具名不在这里判（`registry.run` 自己有 `unknown_tool`），没有 schema 也没法判。
    """
    wanted = str(name or "")
    spec = None
    for tool in getattr(registry, "tools", ()) or ():
        if getattr(tool, "name", "") == wanted:
            spec = tool
            break
    if spec is None:
        return "", ""
    parameters = getattr(spec, "parameters", None)
    if not isinstance(parameters, dict):
        return "", ""
    properties = parameters.get("properties")
    known = set(properties) if isinstance(properties, dict) else None
    present = {str(key) for key in args} if isinstance(args, dict) else set()
    missing = sorted(set(parameters.get("required") or ()) - present)
    extra = sorted(present - known) if known is not None else []
    typed = _type_problem(args, properties)
    if not missing and not extra and not typed:
        return "", ""
    parts = []
    if missing:
        parts.append("缺少 " + "/".join(missing))
    if extra:
        parts.append("不认识 " + "/".join(extra))
    if typed:
        parts.append("类型不对 " + "、".join(typed))
    reason = f"{wanted or '工具'} 的参数与工具契约不符：{'，'.join(parts)}"
    # 类型错单独一个原因码：用户可见文案要说清"这个任务的参数定义过时了"，与
    # "缺键/多键"分开呈现（`agent_progress.REASON_TEXT` / 调度器失败文案同一口径）。
    return ("tool_args_type" if typed else "tool_args_mismatch"), reason


def _build_registry(config, character: str) -> tuple[object | None, bool]:
    """一个角色的工具注册表；装配失败 → ``(None, False)``（动作记 `failed/tool_error`）。

    第二个返回值是**这份结果值不值得缓存**：

    - 装配异常 → `(None, False)`：`None` 不写缓存，下一次调用重新装配。瞬时故障
      （磁盘抖动、路径暂时不可读）不该让同配置同角色后续**永远**没有工具面。
    - 降级装配（记忆路径解析失败 → 少了记忆一族与红线网关）→ 可用的注册表但
      `cacheable=False`：`fs_*` 照旧可用（失败方向取可用），但"少了记忆"这个状态
      不进缓存，环境恢复后下一次调用自动拿回完整的工具面。
    - 其余（含 `character` 缺失这种**有意的** fail-closed）→ `(registry, True)`。
    """
    try:
        from ..chat import agent_tools as agent_tools_module

        tools: list = []
        roots = agent_tools_module.fs_roots_from_config(
            config.get("chat_agent_fs_roots", "")
        )
        if roots:
            tools.extend(agent_tools_module._fs_tools(roots))  # noqa: SLF001 - 同包工厂
        settings = _web_settings(config)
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
            #
            # 写授权三档（P7 接线）：三个注入面取自 `agent_tools.write_authorization`
            # ——与聊天/助手那条装配点**同一份实现**（两处一致不是靠复制粘贴保证的）。
            # 调度器**没有确认窗口**（到点无人值守），所以只要档位是 `confirm`，或者
            # 是 `workspace` 而这一步要覆盖/移动，判定就落到"需要确认"→ 这里没有确认面
            # → `no_surface` fail-closed：任务失败、理由可读、**一个字节都不写**。
            # 这是刻意的：不是崩溃，也不是悄悄放行（出厂默认 `always` 时行为一个字不变）。
            tools.extend(write_tools(
                root, **agent_tools_module.write_authorization(config)))
        memory_tools, lesson_source, dismissed_source, memory_ok = _memory_face(
            config, character, agent_tools_module)
        tools.extend(memory_tools)
        if not tools:
            return None, memory_ok
        return agent_tools_module.ToolRegistry(
            tools,
            audit=_tool_audit(config, character, agent_tools_module),
            lesson_source=lesson_source,
            dismissed_source=dismissed_source,
        ), memory_ok
    except Exception:  # noqa: BLE001 - 装配失败 → 动作记 failed/tool_error
        log.exception("定时任务工具面装配失败")
        return None, False


def _memory_face(config, character: str, agent_tools_module):
    """`(记忆工具, 红线网关, 裁决集合, 是否完整)`：character 缺失或路径解析不了 → 记忆一律不挂。

    两者必须一起装：只给工具不给 `lesson_source`，定时的写动作就绕过了动作红线
    （`fs_write` 的定时路径此前正在裸奔——这正是本批次要修的第二个洞）。裁决集合
    （`dismissed_source`）与条目同源同文件：少了它，用户已裁决「都留着」的冲突键会被
    当成未决冷档，红线去砍掉一方不该砍的教训。

    第四个返回值是"这次记忆面是不是**完整**装配了"：解析失败时 `False`，让缓存层
    不把"少了记忆"的降级结果钉住（见 :func:`_build_registry`）。`character` 缺失是
    **有意的** fail-closed（一句长期事实记进谁的记忆不能靠猜），所以仍算完整。
    """
    if not character:
        return [], None, None, True
    try:
        from ..chat.memory import memory_path

        path = memory_path(
            config.dir, str(getattr(config, "instance_id", "") or ""), character
        )
    except Exception:  # noqa: BLE001 - 路径解析失败 → 只少掉记忆这一族
        log.warning("定时任务记忆路径解析失败（本角色不挂记忆工具，也不挂红线网关）")
        return [], None, None, False
    tools = agent_tools_module._memory_tools(  # noqa: SLF001 - 同包工厂
        path, character_id=str(character or ''))
    # 红线网关：同一份记忆既是工具的存储，也是动作前约束的来源（与对话侧同款惰性读取）。
    lesson_source = functools.partial(agent_tools_module._load_entries, path)  # noqa: SLF001
    dismissed_source = functools.partial(  # noqa: SLF001 - 同包工厂
        agent_tools_module._load_dismissed, path)
    return tools, lesson_source, dismissed_source, True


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
    from ..assistant.harness_schedule_memory import memory_lease
    from .service import SchedulerService, ServiceDelivery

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
        memory_lease=memory_lease(config),
        receipt_lease=memory_lease(config, receipt_only=True),
        goal_submit=__import__("pet.scheduler.goal_submit", fromlist=["make_goal_submit"]).make_goal_submit(app),
        confirmed_by=confirmer,
        # 开关变化要通知装配层：关 → 交还待办 tick，开 → 重新接管（单一内核）。
        # 面板只调 `on_enabled_changed()`，所以这条接线必须在这里，不能指望面板
        # 自己去找 `_release_todo_source`。
        on_toggle=getattr(app, "on_scheduler_toggled", None),
    )
    return service
