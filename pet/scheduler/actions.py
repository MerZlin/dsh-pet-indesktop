# -*- coding: utf-8 -*-
"""三类动作适配器：`NotifyAction` / `ToolAction` / `ExecAction`（SPEC v3 §2.1.2 / §3.3）。

**调度器不 join、不等待任何动作**：三个适配器都在派发后立即返回，结局经回调回到
调度器（GUI 线程）再写 `state`/审计。

- `NotifyAction`：纯呈现，同步、很快，直接在当前 tick 里交付。
- `ToolAction`：工具层的 handler 可能是网络/文件 IO，**不能在 GUI 线程里跑**——
  一次 web 请求会把桌宠冻住几十秒。它在一条短命 worker 线程里执行（动作层自己的事，
  调度器只持有回调；调度器自身仍然 0 常驻线程）。
- `ExecAction`：v2 的 `ExecCoordinator.submit()` 是**阻塞**的（确认等待 + 执行等待），
  签名看着像投递、实际是同步等待。同一原因，它也在短命 worker 线程里跑，并把
  `request_id` 通过 `in_flight_of_origin(origin="scheduler")` 暴露给撤回路径
  （§2.11-V3 要求外部能对某个 `request_id` 调 `request_cancel`）。

`request_id` 为什么不在 `submit()` 的返回值里拿：那要等终态，而撤回必须在**确认等待中**
发生。v2 的 `in_flight_of_origin` 是只读观测面（按来源 + 回合查询在途请求），
调度器据此在自己的回合里精确定位那一个 request_id——不猜、不按"最新一条"猜。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from . import engine, model, policy, timeline

__all__ = ["ActionReport", "ExecAction", "NotifyAction", "ToolAction", "default_thread_factory"]

log = logging.getLogger(__name__)


def default_thread_factory(name: str):
    return threading.Thread(target=lambda: None, name=name, daemon=True)


def _spawn(name: str, target) -> threading.Thread:
    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    return thread


@dataclass
class ActionReport:
    """一次动作的结局（归属由调用方按 occurrence key 对账）。"""

    status: str
    code: str
    view: dict = field(default_factory=dict)
    request_id: str = ""
    exec_status: str = ""
    exec_code: str = ""
    detail: str = ""


class NotifyAction:
    """A1：纯呈现。交付语义**完全复用**既有链路（§2.6.2 表第一行）。"""

    def __init__(self, deliver) -> None:
        """`deliver(task, decision) -> ActionReport`（呈现链由服务注入，便于替身）。"""
        self._deliver = deliver

    def dispatch(self, task, decision, *, on_done) -> None:
        try:
            report = self._deliver(task, decision)
        except Exception as exc:  # noqa: BLE001 - 呈现失败也不许炸 tick
            log.exception("定时提醒呈现失败")
            report = ActionReport(
                engine.END_FAILED, "presentation_failed",
                detail=f"{type(exc).__name__}",
            )
        if not isinstance(report, ActionReport):
            report = ActionReport(engine.END_DELIVERED, "ok")
        on_done(report)


class ToolAction:
    """A2/A3：调用既有工具层（handler 签名 `dict -> ToolOutcome`）。

    `runner(name, args, *, character="") -> (ok: bool, code: str, text: str)` 由装配层
    注入；缺少工具 / 工具报错一律 `failed/tool_error`（D17：失败必须能进面板与审计，
    不是只写日志）。`character` 是**任务定义**里的角色：工具面（记忆文件、红线记忆、
    审计归属）按它装配，所以它必须从任务里取，不能由装配层猜一个默认值。
    """

    def __init__(self, runner, *, spawn=None) -> None:
        self._runner = runner
        self._spawn = spawn or _spawn

    def dispatch(self, task, decision, *, on_done) -> None:
        action = dict(task.get("action") or {})
        name = str(action.get("tool") or "")
        args = dict(action.get("args") or {})
        character = str(task.get("character") or "")

        def _run() -> None:
            started = threading.Event()
            del started
            try:
                ok, code, text = self._runner(name, args, character=character)
            except Exception as exc:  # noqa: BLE001 - 工具边界
                log.warning("定时任务调用工具失败：%s（%s）", name, type(exc).__name__)
                on_done(
                    ActionReport(
                        engine.END_FAILED,
                        "tool_error",
                        detail=f"{type(exc).__name__}",
                    )
                )
                return
            if ok:
                on_done(
                    ActionReport(
                        engine.END_EXECUTED,
                        "ok",
                        view={"status": "ok", "text": str(text or ""), "exit_code": None},
                    )
                )
            else:
                on_done(
                    ActionReport(
                        engine.END_FAILED,
                        "tool_error",
                        view={"status": "error", "text": str(text or ""), "exit_code": None},
                        detail=str(code or ""),
                    )
                )

        self._spawn("scheduler-tool", _run)


class ExecAction:
    """A4：v2 协调器的普通客户端（不绕过闸门、不预处理授权、不缓存确认结果）。"""

    def __init__(self, coordinator, *, spawn=None) -> None:
        self._coordinator = coordinator
        self._spawn = spawn or _spawn

    # ---- 回合身份 --------------------------------------------------------

    @staticmethod
    def turn_uid_for(key: str) -> str:
        """一个 occurrence 一个新回合（§2.11-V1）：不借用户回合，也不会互相撕。"""
        return f"sched-{key}"

    def pending_request_id(self, key: str) -> str:
        """在途请求的 id（撤回路径要它）；没有则空串。"""
        coordinator = self._coordinator
        finder = getattr(coordinator, "in_flight_of_origin", None)
        if not callable(finder):
            return ""
        turn_uid = self.turn_uid_for(key)
        try:
            entries = finder(engine_origin())
        except Exception:  # noqa: BLE001 - 观测失败按"没有在途"处理（不误撤别人的请求）
            log.exception("查询在途执行请求失败")
            return ""
        for entry in entries or ():
            request_id, _state, entry_turn = (tuple(entry) + ("", "", ""))[:3]
            if str(entry_turn) == turn_uid:
                return str(request_id or "")
        return ""

    def cancel(self, request_id: str, reason: str = "cancelled") -> bool:
        if not request_id:
            return False
        try:
            ack = self._coordinator.request_cancel(str(request_id), str(reason))
        except Exception:  # noqa: BLE001 - 撤回失败不许炸调度器
            log.exception("撤回定时执行请求失败")
            return False
        return bool(getattr(ack, "accepted", False))

    # ---- 派发 ------------------------------------------------------------

    def dispatch(self, task, decision, *, on_done) -> None:
        from ..agent_exec.coordinator import ORIGIN_SCHEDULER, Submission

        action = dict(task.get("action") or {})
        turn_uid = self.turn_uid_for(decision.key)
        try:
            self._coordinator.request_turn_supersede(turn_uid, origin=ORIGIN_SCHEDULER)
        except Exception:  # noqa: BLE001 - 回合发布失败：请求会被 v2 硬拒（fail-closed）
            log.exception("定时回合发布失败")
        submission = Submission(
            turn_uid=turn_uid,
            session_id=model.SESSION_ID,
            character=str(task.get("character") or ""),
            payload={
                "recipe_id": action.get("recipe_id"),
                "params": dict(action.get("params") or {}),
            },
            origin=ORIGIN_SCHEDULER,
            source_note=source_note_for(task, decision),
        )

        def _run() -> None:
            try:
                result = self._coordinator.submit(submission)
            except Exception as exc:  # noqa: BLE001 - 协调器按状态全包异常，这里是最后一道
                log.exception("定时执行请求异常")
                on_done(
                    ActionReport(
                        engine.END_FAILED, "internal_error",
                        detail=f"{type(exc).__name__}",
                    )
                )
                return
            status, code, hard = engine.merge_exec_terminal(
                detail_field(result, "status"), detail_field(result, "code")
            )
            on_done(
                ActionReport(
                    status,
                    code,
                    view={
                        "status": detail_field(result, "status"),
                        "exit_code": detail_field(result, "exit_code"),
                        "text": _decode(detail_field(result, "stdout")),
                    },
                    request_id=str(detail_field(result, "request_id") or ""),
                    exec_status=str(detail_field(result, "status") or ""),
                    exec_code=str(detail_field(result, "code") or ""),
                    detail="hard" if hard else "",
                )
            )

        self._spawn("scheduler-exec", _run)


def source_note_for(task, decision) -> str:
    """定时来源行（v3 §2.11-B1）：任务标题 + 原定时刻，**由调度器一侧拼**。

    模型的参数包进不来这一行（`exec_tool` 只转发 recipe/params），所以卡上的归因
    只可能来自用户确认过的那条任务定义。单行是硬要求：标题先按 `model.clean_title`
    去掉换行/控制字符，再压空白与限长——标题再怎么构造也只能落成「一行来源说明」，
    伪造不出第二段提示。
    """
    title = _one_line(task.get("title") if isinstance(task, dict) else "") or "（未命名任务）"
    planned = timeline.parse_iso_utc(getattr(decision, "planned_utc", "") or "")
    if planned is None:
        return f"定时任务「{title}」"
    local = planned.astimezone(timeline.local_zone())
    return f"定时任务「{title}」（原定 {local.strftime('%Y-%m-%d %H:%M')}）"


def detail_field(result, name: str):
    return getattr(result, name, None)


def _one_line(text, *, limit: int = 80) -> str:
    """压成一行纯文本：与 `model.clean_title` 同口径去控制/双向字符，再限长。"""
    cleaned = model.clean_title(text)
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def _decode(chunk) -> str:
    if isinstance(chunk, bytes):
        return chunk.decode("utf-8", "replace")
    return "" if chunk is None else str(chunk)


def engine_origin() -> str:
    """调度器来源常量（延迟取，避免模块级 import 把 v2 拉进纯逻辑层）。"""
    from ..agent_exec.coordinator import ORIGIN_SCHEDULER

    return ORIGIN_SCHEDULER


def silent_eligible(task) -> bool:
    return policy.is_silent_eligible(task.get("action") if isinstance(task, dict) else None)
