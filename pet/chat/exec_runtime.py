# -*- coding: utf-8 -*-
"""受控执行 v2：产品装配（SPEC §1.15 / §2.4.1 / §2.6.6 / §2.5.6 / §3 架构末段）。

一个进程**一个**执行器实例（不进任何服务注册表，§3）：协调器持有回合、预算、单槽与
指纹账本，per-turn 新建会把它们全部打散。这里的职责只有五件：

1. **开关**：`chat_agent_exec`（4.5.0 UX 返工起默认开）依赖 `chat_agent_tools`（§1.15）。关着时
   连探针都不跑——对话路径与没有该功能时逐调用一致。
2. **启用前置**：`executor.check_enablement`（平台 / 提权令牌 / 自检探针，§2.4.1）+
   §2.6.6 的「工作区与保护根重叠」。任一不通过 → latch（§2.5.6），**不降级启用**。
3. **恢复**：启用后立刻跑一次 `coordinator.recover()`（§2.5.5，只在启动后跑一次）。
4. **回合发布、停止与应用退出**：`bind_turn()` 在新用户输入时发布回合失效（T9b 的发布点，
   输入线程）；`cancel_turn_executions()` 停止一个回合（走协调器的原子入口 `cancel_turn`）；
   `shutdown()` 对在途请求逐个 `request_cancel(..., "app_exit")`（T10c）。
5. **工作区固定**：装配过之后，执行工作区**在本次进程内固定**——改配置里的工作区既不换
   实例、也不新建协调器（详见 :func:`exec_runtime_for`）。
6. **确认面**：`_default_broker()` = `QtConfirmBroker`（接上既有的免打扰/全屏信号，
   `quiet_mode` 的唯一判据；免打扰期间请求走 `no_surface`，T6，不弹卡、零执行）
   外面套一层 `pet.chat.exec_trust.TrustConfirmBroker`（2026-10-25 授权档位）：
   `confirm` 档原样转发（与今天逐位相同），`always` 档**先写免确认记录再批准**，
   写不出去就回落弹卡（fail-closed）。两层的分工是「能不能弹」与「要不要弹」——
   哪个都不参与预算/账本/围栏/审计链，那些全部留在协调器里，一个字没动。

锁序提醒（§2.3.6）：`WorkspaceGate._lock` → `ExecCoordinator._lock`。本模块只按这个
方向取锁，不反向。
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Callable

from ..agent_exec import executor as executor_module
from ..agent_exec.coordinator import ORIGIN_USER, ExecCoordinator, WorkspaceGate
from ..agent_exec.exe import ExeRegistry
from ..agent_exec.policy import paths_overlap
from ..agent_exec.port import RecipeRequestPort, turn_write_history

log = logging.getLogger(__name__)

__all__ = [
    "ExecRuntime",
    "cancel_turn_executions",
    "exec_enabled",
    "exec_runtime_for",
    "peek_exec_runtime",
    "reset_exec_runtime",
    "shutdown_exec_runtime",
    "workspace_root_for",
]

_LOCK = threading.Lock()
_RUNTIME: "ExecRuntime | None" = None
_RUNTIME_KEY: tuple[str, str] | None = None
#: 装配时的「工作区配置原文」（`config.dir` + `chat_agent_write_root` + 默认根）。
#: 单例已在时判断"工作区配置动过没有"只比这组值：解析真实路径要付保护区集合那串
#: realpath，而那串开销唯一的用途就是这条 warning（见 :func:`exec_runtime_for`）。
_RUNTIME_SETTING: tuple[tuple[str, str, str], ...] | None = None
#: 退出钩子只装一次（`aboutToQuit` 允许多次 connect，但重复装没有意义）。
_EXIT_HOOKED = False
#: **进程级** latch（复审 P0-3）：latch 是"这个进程不许再执行"的一次性状态翻转，不能被
#: "换个工作区 → 新建一个协调器"洗掉。实例重建时立刻重放到新协调器上。
_PROCESS_LATCH: tuple[str, str] | None = None
#: 恢复扫描每进程只跑一次（复审 P0-3）：二次扫描会把**活任务**当恢复对象处理。
_RECOVERED = False
#: 进程级 latch 记录自己的锁：装配时可能已经持有 `_LOCK`（不可重入），不能共用。
_STATE_LOCK = threading.Lock()


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def exec_enabled(config) -> bool:
    """总开关：`chat_agent_exec`（4.5.0 起默认开）且依赖 `chat_agent_tools` 开（§1.15）。"""
    if config is None:
        return False
    if not _truthy(config.get("chat_agent_tools", True)):
        return False
    return _truthy(config.get("chat_agent_exec", False))


def workspace_root_for(config) -> str:
    """执行工作区 = L1 写入工作区（同一个根，`WorkspaceGate` 的代次才对得上）。"""
    from ..config import default_agent_write_root

    from .agent_write import resolve_workspace_root

    return str(resolve_workspace_root(config.get("chat_agent_write_root", ""), default=default_agent_write_root()))


def _workspace_setting(config) -> tuple[str, str, str]:
    """工作区配置的**原文**（`resolve_workspace_root` 的两个入参 + 配置目录）。

    与 :func:`workspace_root_for` 同一份来源，只是不解析路径：它用来回答"这一回合的
    工作区配置和装配那一刻还是不是同一份"。
    """
    from ..config import default_agent_write_root

    return (str(config.dir), str(config.get("chat_agent_write_root", "") or ""),
            str(default_agent_write_root()))


def _protected_roots(config, app_dir: str) -> tuple[str, ...]:
    """§2.6.6 的保护根：配置目录 + 应用安装目录（应用数据根与配置目录通常同一处）。"""
    roots = [str(config.dir)]
    if app_dir:
        roots.append(str(app_dir))
    return tuple(roots)


@dataclass
class ExecRuntime:
    """产品侧的执行器装配结果。"""

    coordinator: ExecCoordinator
    port: RecipeRequestPort
    registry: ExeRegistry
    workspace_root: str
    config_dir: str
    turn_uid: str = ""
    _turn_start_gen: int = 0
    _write_tools_mounted: bool = False

    # ---- 回合发布（T9b） -------------------------------------------------

    def bind_turn(self, turn_uid: str) -> None:
        """新用户输入：发布回合失效（输入线程，只取协调器锁，无 I/O）。

        `turn_uid` 就是本回合的用户消息 id（`build_agent_runtime` 的 `turn`）。空串
        表示调用方没给回合身份——此时不发布（协调器会把空 `turn_uid` 判为无效回合，
        执行请求被 `turn_superseded` 硬拒，这比拿一个假回合放行安全）。
        """
        text = str(turn_uid or "")
        if not text:
            return
        if text == self.turn_uid:
            return  # 同一回合（重试/工具循环）：不重置该回合的写入起点
        self.turn_uid = text
        self._turn_start_gen = self.coordinator.gate.generation
        try:
            self.coordinator.request_turn_supersede(text)
        except Exception:  # noqa: BLE001 - 发布失败不许炸对话路径
            log.exception("回合发布失败（执行功能受影响，对话继续）")

    # ---- 升档历史 --------------------------------------------------------

    def write_history(self):
        """`WorkspaceGate` 的观测 → `WriteHistory`（§1.3/§1.4 的升档输入）。

        `complete` 的口径见 `RecipeRequestPort` 的模块 docstring：**没有 L1 写工具时**
        本进程不存在应用侧写入口，历史因此是完整的空历史；写工具已挂上但还没走
        `WorkspaceGate`（阶段四遗留）时如实给 `complete=False`，按不可信升档。
        """
        gate = self.coordinator.gate
        return turn_write_history(
            session_id="",
            turn_uid=self.turn_uid,
            generation_at_turn_start=self._turn_start_gen,
            generation_now=gate.generation,
            touched=tuple(gate.touched_paths_with_generation()),
            complete=not self._write_tools_mounted,
        )

    # ---- 退出 ------------------------------------------------------------

    def shutdown(self) -> None:
        """应用退出（T10c）：对在途请求逐个发布 `app_exit` 取消意图。

        只发布意图——终态仍由协调器线程按 §2.3.7 收尾（尽力写 `exec_end`；来不及写时
        下次启动按阶段记录恢复，§2.5.5）。
        """
        for request_id, _state in self.coordinator.in_flight():
            try:
                self.coordinator.request_cancel(request_id, "app_exit")
            except Exception:  # noqa: BLE001 - 退出路径不许抛
                continue


def exec_runtime_for(
    config,
    *,
    broker=None,
    app_dir: str | None = None,
    enablement: Callable[[], object] | None = None,
) -> "ExecRuntime | None":
    """按配置装配一次（进程级单例）；关着或启用前置失败 → `None`。

    启用前置失败**不留半成品**：latch 会写进协调器，设置页显示原因（§2.5.6）。这里
    返回 `None` 让工具不挂载——但那个协调器仍然保留在单例里，于是「禁用原因」看得见、
    「不再弹窗」也成立（闸门第 1 步）。

    **换工作区不换协调器（复审 P0-3 / 二轮 P0-A）**：单槽、取消意图、latch、预算、指纹账本
    全是**实例内**状态，所以"键变了就新建一个"等于"换目录即可绕过单槽与 latch"。二轮复审
    把上一版的"有在飞请求或已 latch 时才不换"也证伪了：`_early_gate()` 占槽之后 `evaluate` /
    `build` 在锁外跑，那段时间 `in_flight()` 是空的，于是照样能装配出**第二个**协调器——旧
    引用（工具回合抓到的协调器、上一窗口的 `ExecRuntime`）仍然能向旧实例提交，两套单槽/预算
    谁也不管谁。因此这里改成**执行工作区在本次进程内固定**：

    1. 实例一旦装配，工作区键变化**既不替换实例、也不新建协调器**（只记一条 warning，
       按配置原文比对，不为此重解析路径——解析是保护区集合那串 `realpath` 的唯一消费者）；
       要换工作区就必须重启应用——设置页那一行如实写"下次启动后生效"；
    2. latch 提到**:data:`_PROCESS_LATCH`**：万一实例被重建，协调器立刻重新 latch，不许变干净；
    3. 恢复扫描每进程只跑一次（:data:`_RECOVERED`）：重建的实例不再扫 `exec-inflight/`。
    """
    if not exec_enabled(config):
        return None
    config_dir = str(config.dir)
    setting = _workspace_setting(config)
    global _RUNTIME, _RUNTIME_KEY, _RUNTIME_SETTING, _PROCESS_LATCH, _RECOVERED
    with _LOCK:
        if _RUNTIME is not None:
            # 先把当前实例上的 latch 记进进程级（任何一次装配都记）。
            _remember_latch(_RUNTIME.coordinator)
            # 工作区在本次进程内固定（见上），所以这里只需要回答"配置动过没有"：
            # 原文一致就一个路径都不解析（逐回合解析那串 realpath 只为下面这条 warning）。
            if _RUNTIME_SETTING != setting:
                _RUNTIME_SETTING = setting
                moved = workspace_root_for(config)
                if _RUNTIME_KEY != (config_dir, os.path.normcase(moved)):
                    log.warning(
                        "工作区已改动（%s → %s），但执行器的工作区在本次进程内固定："
                        "沿用已装配的实例，改动要重启应用才生效",
                        _RUNTIME.workspace_root, moved)
            return _RUNTIME

        workspace_root = workspace_root_for(config)
        key = (config_dir, os.path.normcase(workspace_root))

        registry = ExeRegistry.build(app_dir=app_dir or _app_dir())
        protected = _protected_roots(config, app_dir or _app_dir())
        gate = WorkspaceGate(protected)
        port = RecipeRequestPort(
            config_dir=config_dir,
            workspace_root=workspace_root,
            registry=registry,
            protected_roots=protected,
            generation_provider=lambda: gate.generation,
        )
        runtime_broker = broker if broker is not None else _default_broker(config)
        coordinator = ExecCoordinator(
            config_dir=config_dir,
            workspace_root=workspace_root,
            port=port,
            broker=runtime_broker,
            gate=gate,
        )
        runtime = ExecRuntime(
            coordinator=coordinator,
            port=port,
            registry=registry,
            workspace_root=workspace_root,
            config_dir=config_dir,
            _write_tools_mounted=bool(config.get("chat_agent_write_enabled", False)),
        )
        gate.set_anomaly_sink(coordinator._anomaly_sink)
        port.set_history_provider(runtime.write_history)

        # ---- 进程级 latch 先重放（重建的实例不许因为重建就变干净）----
        replayed = _PROCESS_LATCH
        if replayed is not None:
            coordinator.latch_up(*replayed)
        # ---- 启用前置（§2.4.1 + §2.6.6）----
        if coordinator.latch is None:
            overlap = _overlap_code(workspace_root, protected)
            if overlap is not None:
                coordinator.latch_up(overlap, workspace_root)
            else:
                try:
                    result = (
                        enablement() if enablement is not None
                        else executor_module.check_enablement(config_dir)
                    )
                except Exception as exc:  # noqa: BLE001 - 自检自己崩了 = 不能证明可用
                    coordinator.latch_up("probe_failed", str(exc))
                else:
                    if not getattr(result, "enabled", False):
                        coordinator.latch_up(
                            str(getattr(result, "code", "probe_failed") or "probe_failed"),
                            str(getattr(result, "detail", "") or ""),
                        )
        _remember_latch(coordinator)
        if coordinator.latch is None and not _RECOVERED:
            # 恢复扫描每进程只跑一次：二次扫描会把**活任务**当成恢复对象。
            _RECOVERED = True
            try:
                coordinator.recover()
            except Exception:  # noqa: BLE001 - 恢复失败由协调器自己 latch
                log.exception("执行恢复扫描失败")
            _remember_latch(coordinator)

        _RUNTIME = runtime
        _RUNTIME_KEY = key
        _RUNTIME_SETTING = setting
    # 锁外装退出钩子：它自己也要取 `_LOCK`，`threading.Lock` 不可重入（锁内调用=自锁）。
    _install_exit_hook()
    return runtime


def _remember_latch(coordinator) -> None:
    """把协调器上的 latch 记进**进程级**（首个 latch 为准：与协调器自己的粘滞口径一致）。"""
    global _PROCESS_LATCH
    try:
        latch = coordinator.latch
    except Exception:  # noqa: BLE001 - 只影响重建时的重放
        return
    if latch is None:
        return
    with _STATE_LOCK:
        if _PROCESS_LATCH is None:
            _PROCESS_LATCH = (str(latch.reason), str(latch.path or ""))


def _install_exit_hook() -> None:
    """T10c：进程退出时对在途请求逐个发布 `app_exit` 取消意图（只装一次）。

    挂在 `QApplication.aboutToQuit` 上而不是自己抢 `atexit`：执行器的一切都活在 Qt 事件
    循环里，退出信号比解释器收尾早，那时协调器线程还活着、`handle.cancel()` 才来得及把
    `TerminateJobObject` 发出去。来不及写审计时由下次启动按阶段记录恢复（§2.5.5）。

    **回调不许闭包绑实例（复审 P0-3）**：协调器可以被重建，绑第一个实例的钩子会去给一个
    已经被替换掉的协调器发取消意图。这里只调模块入口 :func:`shutdown_exec_runtime`，
    它每次现读 `_RUNTIME`。
    """
    global _EXIT_HOOKED
    with _LOCK:
        if _EXIT_HOOKED:
            return
        _EXIT_HOOKED = True
    try:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
    except Exception:  # noqa: BLE001 - 无 Qt（测试/headless）时没有退出信号可挂
        app = None
    if app is None:
        return

    def _on_quit() -> None:
        shutdown_exec_runtime()

    app.aboutToQuit.connect(_on_quit)


def _overlap_code(workspace_root: str, protected: tuple[str, ...]) -> str | None:
    """§2.6.6：工作区与任一保护根存在包含关系 → 拒绝启用（双向都算）。"""
    for root in protected:
        try:
            if paths_overlap(workspace_root, root):
                return "workspace_overlaps_protected"
        except (OSError, ValueError):
            return "workspace_overlaps_protected"
    return None


def _app_dir() -> str:
    """应用安装目录（打包运行时含 `runtime/`；源码运行时是 `pet/` 的上一级）。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.dirname(here)


def _default_broker(config=None):
    """产品确认面：Qt 确认框 + **授权档位包装器**（2026-10-25）。

    `surface_provider` 只回答「要不要弹卡」：免打扰（手动或 `quiet_also_on_fullscreen`
    的全屏等效）期间为 ``False``，于是一次执行请求按 `no_surface` 收尾——v2 §2.3.2 T6：
    `denied/denied_no_surface`、不扣预算、不写账本、零执行。它**不是**授权通道：
    ``True`` 只意味着「可以弹」，之后仍然要一次真实点击，回执还要绑定展示的那份摘要。

    外层 :class:`pet.chat.exec_trust.TrustConfirmBroker` 在用户显式打开「免确认执行」
    （`chat_agent_exec_trust_mode == "always"`）时跳过那张卡：先写一条免确认记录再批准
    （写不出去就回落弹卡）。`trust_provider` 是**闭包**，每次 `ask()` 现读——改档位不需要
    重启。免打扰与完全授权同时成立时照常执行：`quiet` 只管「要不要弹卡」，不管「能不能
    干活」，这也正是设置页开启文案里如实告知的那一条。
    """
    from .exec_confirm import QtConfirmBroker
    from .exec_trust import TrustConfirmBroker, trust_active

    inner = QtConfirmBroker(surface_provider=lambda: _surface_available(config))
    return TrustConfirmBroker(
        inner,
        trust_provider=lambda: trust_active(config),
        config_dir=str(getattr(config, "dir", "") or ""),
    )


def _surface_available(config) -> bool:
    """可展示 = 当前不在免打扰（含全屏等效）。

    读状态失败按**可展示**（显示层 fail-open）：读不到免打扰不能变成「整体拒绝」，
    那会把一次读取故障变成一次静默的少授权。
    """
    return not _quiet_suppressed(config)


def _quiet_suppressed(config) -> bool:
    """免打扰判据（复用 `quiet_mode` 的唯一口径，不另起探测器）。"""
    try:
        from .. import quiet_mode

        also_on_fullscreen = quiet_mode.DEFAULT_QUIET_ALSO_ON_FULLSCREEN
        if config is not None:
            also_on_fullscreen = bool(
                config.get("quiet_also_on_fullscreen", also_on_fullscreen)
            )
        return bool(
            quiet_mode.shared_quiet_state().suppression_active(
                also_on_fullscreen=also_on_fullscreen
            )
        )
    except Exception:  # noqa: BLE001 - 只影响展示：读不到就当没有免打扰
        log.debug("读取免打扰状态失败（确认卡按可展示处理）", exc_info=True)
        return False


def peek_exec_runtime() -> "ExecRuntime | None":
    """只读当前进程已有的执行器实例（**不装配、不探针、不恢复**）。

    设置/状态展示必须走这里：装配会跑启用自检（真的起 `cmd.exe`）并做恢复扫描，
    这件事只能由主进程在真正要执行时做一次——设置进程顺手装配一遍会与主进程抢
    `exec-inflight/` 里的阶段记录。
    """
    return _RUNTIME


def shutdown_exec_runtime() -> None:
    """对在途请求发布 `app_exit`（T10c）。没有实例时是空操作。"""
    runtime = _RUNTIME
    if runtime is None:
        return
    try:
        runtime.shutdown()
    except Exception:  # noqa: BLE001 - 退出路径不许抛
        log.exception("执行器退出收尾失败")


def reset_exec_runtime() -> None:
    """测试用：清掉进程级单例**和进程级 latch / 恢复标记**（产品里不调用）。"""
    global _RUNTIME, _RUNTIME_KEY, _RUNTIME_SETTING, _PROCESS_LATCH, _RECOVERED
    with _LOCK:
        _RUNTIME = None
        _RUNTIME_KEY = None
        _RUNTIME_SETTING = None
    with _STATE_LOCK:
        _PROCESS_LATCH = None
    _RECOVERED = False


def cancel_turn_executions(
    coordinator,
    turn_uid: str,
    *,
    origin: str = ORIGIN_USER,
    reason: str = "cancelled",
) -> tuple[str, ...]:
    """停止一个回合：调协调器的**原子**取消入口（`cancel_turn`），返回被登记意图的 request_id。

    复审二轮 P0-B：上一版在这里"先 `in_flight_of_origin()` 枚举、再逐个 `request_cancel()`"。
    那是两步，中间可以插进一条新的提交（`_early_gate` 占槽之后 `evaluate`/`build` 都在锁外，
    那段时间它是空的）；而且它还得靠调用方补一步"切换当前回合"才能挡住迟到的提交，那一步会
    把别的窗口的回合一起作废。现在整件事由协调器在**同一把锁内**完成：

    1. 先永久拒绝该 `(origin, turn_uid)` 的新提交（之后进闸门的提交落 `turn_superseded`）；
    2. 再登记该回合现有请求的取消意图；锁外才通知 broker/handle。

    只发布意图（终态仍由协调器线程产生，§2.3.4），并且**只挑自己能认领的那一条**：按
    `(origin, turn_uid)` 精确匹配。不许按"最新一条"猜——猜错就是把别人的确认框撤掉，
    或者把调度器/别的窗口正在跑的任务杀掉。

    `turn_uid` 为空时返回空元组（认不出回合就不取消：宁可让用户再点一次停止，也不许
    用"猜"来杀进程）。
    """
    wanted = str(turn_uid or "")
    if coordinator is None or not wanted:
        return ()
    try:
        return tuple(coordinator.cancel_turn(wanted, origin=origin, reason=reason))
    except Exception:  # noqa: BLE001 - 停止路径不许抛，但也不许谎报已取消
        log.exception("撤销回合执行失败（本次不取消执行）")
        return ()
