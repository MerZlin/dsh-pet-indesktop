# -*- coding: utf-8 -*-
"""`schedule_create` / `schedule_list` / `schedule_cancel` / `schedule_pause` / `schedule_resume`
（SPEC v3 §2.7）。

五条纪律，逐条落在本模块：

1. **模型侧解析、可信端只收结构化 schema**（D13）：这里不认"明天下午三点"，只认
   `at` 的 ISO8601、`after` 的秒数、`every` 的周期/锚点。解析错的东西会在确认卡上
   当场暴露（用户拒绝即可），而不是在到点时失败。
2. **创建与取消必过确定性确认卡**（D12）；暂停/恢复**不需要**卡（可逆、只减少执行）。
3. **定时回合不许创建任务**（§2.7.5-1）：`origin=scheduler` → `origin_forbidden`。
   否则"读一个网页 → 创建新任务 → 未来执行"就成了一条自繁殖通道。
4. **`schedule_cancel` 只认具体 id**：没有 `cancel_all`（注入诱发"取消所有"的破坏面是
   全部持久意图）。
5. **拒绝族零落盘、零弹卡、不扣确认预算**（§2.7.4），提示语简短可行动、不承诺重试。
   "零落盘"管的是**持久意图**（任务定义与运行态）；拒绝这件事本身要留一条最小审计
   （原因码 + 操作名，正文零），否则"用户说了却没发生"在磁盘上只有沉默。落点是
   `SchedulerService.note_reject`，走 v3 自己的 `scheduler-audit.jsonl` 的
   `scheduler_anomaly`，不新建文件、不改信封。
6. **归属是身份判据，不是普通参数**（4.5.0 终审 A）：任务 `character` 决定到点把记忆
   写进哪个角色的 `memory.json`，所以它只能来自这一轮的**受信身份**
   （`scheduler_tools(character_id=...)`）。schema 不再向模型提供 `character`；模型
   显式给别的角色 → `character_mismatch` 拒；`pause`/`resume`/`cancel` 同样先核归属，
   跨归属（含没有归属的老任务）一律拒，且**不弹卡、不回报任务正文**。缺陷原形是
   助手那一轮显式给一个角色 id，创建被放过、到点把「记一句话」写进了角色记忆。
"""

from __future__ import annotations

import logging

from ..chat.agent_tools import ToolOutcome, ToolSpec
from . import model, timeline

log = logging.getLogger(__name__)

__all__ = [
    "CREATE_TOOL",
    "LIST_TOOL",
    "CANCEL_TOOL",
    "PAUSE_TOOL",
    "RESUME_TOOL",
    "TOOL_NAMES",
    "hint_for",
    "scheduler_tools",
]

CREATE_TOOL = "schedule_create"
LIST_TOOL = "schedule_list"
CANCEL_TOOL = "schedule_cancel"
PAUSE_TOOL = "schedule_pause"
RESUME_TOOL = "schedule_resume"
TOOL_NAMES = (CREATE_TOOL, LIST_TOOL, CANCEL_TOOL, PAUSE_TOOL, RESUME_TOOL)

#: §2.7.4 的提示语（对模型，简短、可行动；**不许**出现"稍后自动重试"这类承诺）。
_HINTS = {
    model.REJECT_DENIED_DISABLED: "定时任务未开启，请在任务面板开启后再试。",
    model.REJECT_SCHEMA_INVALID: "任务格式不合法：请按 schema 重新提交。",
    model.REJECT_CHARACTER_MISMATCH: (
        "这条任务只能归属当前对话的身份（助手就是助手自己），不能指定别的角色；"
        "请去掉 character 重新提交。"
    ),
    model.REJECT_LIMIT_EXCEEDED: (
        f"任务数已达上限 {model.MAX_TASKS}（周期任务上限 {model.MAX_PERIODIC}）。请先取消不用的任务。"
    ),
    model.REJECT_TIME_IN_PAST: f"这个时刻已经过去（或太近）。请给一个至少 {model.MIN_LEAD_S} 秒后的时间。",
    model.REJECT_PERIOD_TOO_SHORT: "周期任务最短 5 分钟、最长 7 天。",
    model.REJECT_CONDITION_INVALID: "该条件不能用于这种动作。",
    model.REJECT_UNKNOWN_RECIPE: "没有这个配方，可用配方见设置页的执行器列表。",
    model.REJECT_NO_SURFACE: "现在没有可显示确认的窗口。",
    model.REJECT_DENIED_BY_USER: "用户取消了这次操作。",
    model.REJECT_NOT_FOUND: "没找到这个任务。",
    model.REJECT_AMBIGUOUS_ID: "有多个任务匹配，请说得更具体。",
    model.REJECT_ORIGIN_FORBIDDEN: "定时任务不能在自动触发里创建。",
    model.REJECT_STORE_BLOCKED: "任务没能保存到磁盘，请检查磁盘空间/权限。",
    model.REJECT_MEMORY_CREDENTIAL: (
        "这条记忆里有像密码或密钥的内容，不能写进长期记忆（凭据不该长期保存）。"
        "要记就记「有这件事」，不要记值本身。"
    ),
    model.REJECT_MEMORY_ONESHOT_ONLY: (
        "写记忆只能用在一次性任务（kind=at / after）上：周期重申会改写记忆条目的来源。"
    ),
    model.REJECT_TOOL_NOT_MOUNTED: (
        "这个工具在定时任务里用不了（现在只能调用读文件、写工作区、联网检索、写记忆这几族）。"
    ),
}


def hint_for(code: str) -> str:
    return _HINTS.get(str(code or ""), "操作没有完成。")


def _draft_from_args(args: dict) -> dict:
    """把工具参数原样当 draft（`task_id` 由可信端生成；模型给了就忽略并记 anomaly）。"""
    body = dict(args or {})
    body.pop("task_id", None)
    return body


def _format_task_line(row: dict) -> str:
    """`schedule_list` 的一行（读 `SchedulerService.snapshot()` 的行字典）。"""
    return (
        f"- {str(row.get('task_id') or '')[:8]} 「{str(row.get('title') or '')[:40]}」 "
        f"{row.get('human_schedule')} · {row.get('action_text')} "
        f"· {row.get('row_label')} · 状态={row.get('state')} · 下次={row.get('next_fire')}"
    )


def scheduler_tools(
    *,
    service_provider,
    turn_uid: str = "",
    turn_origin: str = "user",
    origin_of=None,
    confirm_provider=None,
    character_id: str = "",
) -> list[ToolSpec]:
    """构造五条 `schedule_*` 工具（装配层在调度器可用时挂载）。

    `service_provider()` 返回当前的 :class:`pet.scheduler.service.SchedulerService`
    （不存在 → `denied_scheduler_disabled`）；`confirm_provider()` 返回创建/取消的
    确认面（有 `.confirm(card)`，返回 `allow`/`deny`/`expired`/`no_surface`）。

    `character_id` 是**发起这一轮的受信身份**（聊天侧 `AgentRuntime.character_id`，助手
    是保留命名空间）。它不只用来填缺省值，而是任务的**唯一**归属来源：schema 里没有
    `character` 字段，模型给别的角色直接拒（`character_mismatch`），写操作也按它核归属。
    提醒/记忆归属哪个角色不该由模型猜，也不该由装配层猜默认值；拿不到就 fail-closed
    （创建按 `schema_invalid` 拒，写操作按 `character_mismatch` 拒），绝不落一个 `"0"`。
    """

    def _service():
        return service_provider() if callable(service_provider) else service_provider

    def _identity() -> str:
        """这一轮的**受信身份**（聊天窗口 = 角色 id，助手 = 保留命名空间）。

        任务归属决定"到点把记忆写进哪个角色的 `memory.json`"，所以它是身份判据：
        只能来自运行环境，模型的声明一律不能覆盖它。
        """
        return str(character_id or "").strip()

    def _claimed_other_identity(operation: str, claim) -> ToolOutcome | None:
        """模型自己声明了一个**别的**归属 → 拒（稳定原因码，零落盘零弹卡）。

        模型照着本轮身份再写一遍不算越权（旧提示词还会这么填）；形状非法的 id 仍然
        交给 `build_task` 按 `schema_invalid` 拒——判据只留一处，这里只判"归属对不对"。
        """
        claimed = str(claim or "").strip()
        if not claimed or claimed == _identity():
            return None
        if not model.valid_character_id(claimed):
            return None
        return _failed(operation, model.REJECT_CHARACTER_MISMATCH)

    def _not_mine(task) -> bool:
        """这条任务不属于本轮的受信身份（含"没有归属的老任务"与"自己也没身份"）。

        写操作（暂停/恢复/取消）改的是**别人的**持久意图，跨归属一律拒；空归属同样
        拒——宁可让模型请用户去面板处理，也不能靠一个空归属猜过去。
        """
        owner = str((task or {}).get("character") or "").strip()
        me = _identity()
        return not me or not owner or owner != me

    def _origin() -> str:
        if callable(origin_of):
            try:
                resolved = origin_of(turn_uid)
            except Exception:  # noqa: BLE001 - 解析失败按给定来源（保守方向在下面）
                resolved = None
            if resolved:
                return str(resolved)
        return str(turn_origin or "user")

    def _failed(operation: str, code: str, *, task_id: str = "",
                decision: str = "") -> ToolOutcome:
        """失败收口：给模型一句可行动的提示，同时留一条最小失败审计。

        审计只回答"有人试过、被什么挡住"：原因码 + 操作名 + （最多）任务 id 与决定
        类别。任务标题、记忆正文、路径一个都不进——`SchedulerService.note_reject`
        再把这三个 token 过一遍白名单形状校验。调度器压根不存在时（服务为 `None`）
        没有落点，也就没有审计：这一条是**诚实边界**，不是遗漏。
        """
        service = _service()
        note = getattr(service, "note_reject", None)
        if callable(note):
            try:
                note(operation, code, task_id=str(task_id or ""), decision=decision)
            except Exception:  # noqa: BLE001 - 审计写不进去不许改结论
                log.exception("定时任务失败审计写入异常（结论不变）")
        return ToolOutcome(hint_for(code), False, code=code)

    def _forbidden(operation: str) -> ToolOutcome | None:
        if _origin() == "scheduler":
            return _failed(operation, model.REJECT_ORIGIN_FORBIDDEN)
        return None

    # ---- schedule_create -------------------------------------------------

    def create(args: dict) -> ToolOutcome:
        blocked = _forbidden(CREATE_TOOL)
        if blocked is not None:
            return blocked
        service = _service()
        if service is None:
            return _failed(CREATE_TOOL, model.REJECT_DENIED_DISABLED)
        draft = _draft_from_args(args)
        # 归属只能来自这一轮的受信身份（schema 里已经没有 `character` 字段）。
        # 模型显式给**别的角色** = 想让到点把记忆写进别人的文件：拒，并给稳定原因码。
        rejected = _claimed_other_identity(CREATE_TOOL, draft.get("character"))
        if rejected is not None:
            return rejected
        # 模型没填 → 一律用受信身份（拿不到身份就留空，让 `build_task` 按
        # `schema_invalid` 拒：fail-closed，不猜一个角色，更不落旧的 `"0"`——那会把记忆
        # 写到别的角色的文件里）。形状非法的声明原样留着，由 `build_task` 判
        # `schema_invalid`：「形状不对」与「归属不对」是两个原因码。
        if not str(draft.get("character") or "").strip():
            draft["character"] = _identity()
        task, code = service.create_task(draft, turn=turn_uid)
        if code:
            # `create_task` 自己已经落过失败审计（它知道卡上的决定是拒绝还是超时），
            # 这里只翻成对模型的提示，不重复记一行。
            return ToolOutcome(hint_for(code), False, code=code)
        now = service._now()  # noqa: SLF001 - 同一份时钟，避免"卡上/返回里"两套时间
        fires = timeline.next_fires(task, now, 3)
        local = [item.astimezone(timeline.local_zone()).strftime("%m-%d %H:%M") for item in fires]
        text = (
            f"已创建定时任务「{task.get('title')}」（id={str(task.get('task_id'))[:8]}）。"
            f"计划：{timeline.human_schedule(task)}。未来 3 次：{'、'.join(local) or '无'}。"
        )
        return ToolOutcome(text, True, code="")

    # ---- schedule_list ---------------------------------------------------

    def list_tasks(args: dict) -> ToolOutcome:
        blocked = _forbidden(LIST_TOOL)
        if blocked is not None:
            return blocked
        service = _service()
        if service is None:
            return _failed(LIST_TOOL, model.REJECT_DENIED_DISABLED)
        rows = service.snapshot(include_host=False)
        if not rows:
            return ToolOutcome("当前没有任何定时任务。", True)
        lines = [_format_task_line(row) for row in rows]
        return ToolOutcome("定时任务（共 %d 条）：\n" % len(rows) + "\n".join(lines), True)

    # ---- schedule_cancel -------------------------------------------------

    def cancel(args: dict) -> ToolOutcome:
        blocked = _forbidden(CANCEL_TOOL)
        if blocked is not None:
            return blocked
        service = _service()
        if service is None:
            return _failed(CANCEL_TOOL, model.REJECT_DENIED_DISABLED)
        prefix = str((args or {}).get("task_id_prefix") or "")
        matches, code = service.match_task_prefix(prefix, include_host=False)
        if code:
            return _failed(CANCEL_TOOL, code)
        task = matches[0]
        task_id = str(task.get("task_id") or "")
        # 归属先于确认卡：别人的任务连卡都不弹（弹卡就得把标题写到用户眼前，
        # 而这条任务不属于这个身份），也不把正文回给模型。
        if _not_mine(task):
            return _failed(CANCEL_TOOL, model.REJECT_CHARACTER_MISMATCH)
        confirmer = confirm_provider() if callable(confirm_provider) else confirm_provider
        # 没有确认面就**不建卡**：卡是 Qt 对象（`create_confirm`），headless 的契约是
        # 连 PySide6 都不导入，而这里原来在模块顶层就把它拉了进来。判据与 `_ask` 同一个
        # （`_surfaced`），所以"没有面"仍然只回一句 `no_surface`，不多不少。
        if _surfaced(confirmer) is None:
            return _failed(CANCEL_TOOL, model.REJECT_NO_SURFACE,
                           task_id=task_id, decision="no_surface")
        from .create_confirm import cancel_card

        card = cancel_card(task)
        decision = _ask(confirmer, card)
        if decision == "no_surface":
            return _failed(CANCEL_TOOL, model.REJECT_NO_SURFACE,
                           task_id=task_id, decision="no_surface")
        if decision != "allow":
            return _failed(CANCEL_TOOL, model.REJECT_DENIED_BY_USER, task_id=task_id,
                           decision="card_timeout" if decision == "expired" else "card_denied")
        # 落盘失败由 `cancel_task` 自己记审计（它知道是 store_blocked）。
        if not service.cancel_task(task_id):
            return ToolOutcome(hint_for(model.REJECT_STORE_BLOCKED), False,
                               code=model.REJECT_STORE_BLOCKED)
        return ToolOutcome(f"已取消「{task.get('title')}」。", True)

    # ---- schedule_pause / schedule_resume --------------------------------

    def pause(args: dict) -> ToolOutcome:
        blocked = _forbidden(PAUSE_TOOL)
        if blocked is not None:
            return blocked
        service = _service()
        if service is None:
            return _failed(PAUSE_TOOL, model.REJECT_DENIED_DISABLED)
        matches, code = service.match_task_prefix(str((args or {}).get("task_id_prefix") or ""), include_host=False)
        if code:
            return _failed(PAUSE_TOOL, code)
        task = matches[0]
        if _not_mine(task):
            return _failed(PAUSE_TOOL, model.REJECT_CHARACTER_MISMATCH)
        if not service.pause_task(str(task.get("task_id"))):
            return ToolOutcome(hint_for(model.REJECT_STORE_BLOCKED), False,
                               code=model.REJECT_STORE_BLOCKED)
        return ToolOutcome(f"已暂停「{task.get('title')}」。", True)

    def resume(args: dict) -> ToolOutcome:
        blocked = _forbidden(RESUME_TOOL)
        if blocked is not None:
            return blocked
        service = _service()
        if service is None:
            return _failed(RESUME_TOOL, model.REJECT_DENIED_DISABLED)
        matches, code = service.match_task_prefix(str((args or {}).get("task_id_prefix") or ""), include_host=False)
        if code:
            return _failed(RESUME_TOOL, code)
        task = matches[0]
        if _not_mine(task):
            return _failed(RESUME_TOOL, model.REJECT_CHARACTER_MISMATCH)
        if not service.resume_task(str(task.get("task_id"))):
            return ToolOutcome(hint_for(model.REJECT_STORE_BLOCKED), False,
                               code=model.REJECT_STORE_BLOCKED)
        return ToolOutcome(f"已恢复「{task.get('title')}」。", True)

    schedule_schema = {
        "type": "object",
        "description": (
            "触发计划。kind=at 用 {at_utc: ISO8601 Z}；kind=after 用 {delay_s: 秒}；"
            "kind=every 用 {period_s: 秒}（300..604800）或 {anchor_local_hhmm: 'HH:MM', days: 'daily' 或 [1..7]}。"
        ),
        "additionalProperties": True,
    }
    action_schema = {
        "type": "object",
        "description": (
            "动作。class=notify 用 {text}；class=tool 用 {tool, args}（只读工具如 fs_read/web_search，"
            "或 L1 写工具）；class=exec 用 {recipe_id, params}（执行配方，每次到点都会弹确认）。"
            "memory_remember 也能当定时动作，但**只能用在一次性任务（at / after）**上，"
            "且正文会原样落盘：像密码/密钥的内容会被拒绝创建。"
        ),
        "additionalProperties": True,
    }
    return [
        ToolSpec(
            name=CREATE_TOOL,
            description=(
                "创建一个定时任务。时间是**结构化**的（不认自然语言）：一次性给 ISO8601 时刻，"
                "或给延迟秒数，或给周期。创建前用户会看到一张确认卡，用户点创建才生效。"
                "任务归属**固定是当前对话的身份**（助手就是助手自己），不需要也不能指定别的角色。"
                f"限制：最多 {model.MAX_TASKS} 条（周期任务最多 {model.MAX_PERIODIC} 条）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": f"任务标题（≤{model.MAX_TITLE_CHARS} 字符纯文本）"},
                    "kind": {"type": "string", "enum": list(timeline.KINDS)},
                    "schedule": schedule_schema,
                    "action": action_schema,
                    "condition": {"type": "object", "description": "可选：always / status_in / output_contains / value_threshold"},
                    "delivery": {"type": "object", "description": "可选：{channel, coalesce}"},
                    "allow_absent_egress": {"type": "boolean", "description": "无人时是否允许联网（默认否）"},
                },
                "required": ["title", "kind", "schedule", "action"],
            },
            handler=create,
            audit_mode="none",
            # 创建本身不毁任何东西；它可逆（schedule_cancel / schedule_pause）。
            read_only=False,
        ),
        ToolSpec(
            name=LIST_TOOL,
            description="列出全部定时任务与下次触发时刻（只读，不需要确认）。",
            parameters={"type": "object", "properties": {}, "required": []},
            handler=list_tasks,
            audit_mode="none",
            read_only=True, concurrent_safe=True,
        ),
        ToolSpec(
            name=CANCEL_TOOL,
            description="取消一个定时任务（不可恢复）。需要给出任务 id 的前缀，且必须唯一命中。",
            parameters={
                "type": "object",
                "properties": {"task_id_prefix": {"type": "string"}},
                "required": ["task_id_prefix"],
            },
            handler=cancel,
            audit_mode="none",
            # 取消=把任务从这里删掉（工具描述原文「不可恢复」）；它自己的确认卡在
            # `_ask`（`confirm_provider` 缺失时回 `no_surface`），注册表不重复问。
            read_only=False, destructive=True,
        ),
        ToolSpec(
            name=PAUSE_TOOL,
            description="暂停一个定时任务（可逆，不影响已安排的其他任务）。",
            parameters={
                "type": "object",
                "properties": {"task_id_prefix": {"type": "string"}},
                "required": ["task_id_prefix"],
            },
            handler=pause,
            audit_mode="none",
            # 暂停可逆（schedule_resume 恢复），不删数据。
            read_only=False,
        ),
        ToolSpec(
            name=RESUME_TOOL,
            description="恢复一个被暂停的定时任务。",
            parameters={
                "type": "object",
                "properties": {"task_id_prefix": {"type": "string"}},
                "required": ["task_id_prefix"],
            },
            handler=resume,
            audit_mode="none",
            read_only=False,
        ),
    ]


def _surfaced(confirmer):
    """这个确认面能不能真问一句；`None` = 没有面（不建卡、不 import Qt）。"""
    if confirmer is None:
        return None
    asker = getattr(confirmer, "confirm", confirmer)
    return asker if callable(asker) else None


def _ask(confirmer, card: dict) -> str:
    asker = _surfaced(confirmer)
    if asker is None:
        return "no_surface"
    try:
        return str(asker(card))
    except Exception:  # noqa: BLE001 - 确认面异常按拒绝（fail-closed）
        return "deny"
