# -*- coding: utf-8 -*-
"""定时任务策略层：动作 → 在场要求 / 静默资格 / catchup 默认值（SPEC v3 §2.5）。

**分级唯一来源是 v2**（`pet/agent_exec`）。本模块只做两件事：

1. 把动作（`notify` / `tool` / `exec`）翻译成 v2 的分级口径——`exec` 查配方表的
   `min_tier`，`tool` 查工具能力表 `TOOL_CAPABILITIES`（工具层自己没有 tier 声明，
   这张表就是那声明的唯一落点，见 `tests/test_scheduler_policy.py` 的漂移守卫：
   表里每个工具名都必须在对应工具装配模块的源码里出现）。
2. 把分级折成 `A1..A4` 四类动作行（§2.1.2 那张表），并给出三类派生结论：
   是否可静默执行（`is_silent_eligible`）、是否必须有外发授权
   （`requires_egress_grant`）、`catchup` 的默认值。

**本模块零 Qt、零网络、零模型调用**（§3.1 纪律）：它只是查表与比较。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..agent_exec.policy import L0, L1
from ..agent_exec.recipes import RECIPES

__all__ = [
    "ACTION_EXEC",
    "ACTION_GOAL",
    "ACTION_NOTIFY",
    "ACTION_TOOL",
    "CATCHUP_NONE",
    "CATCHUP_ONCE_WITHIN_GRACE",
    "MEMORY_WRITE_TOOLS",
    "ROW_EXEC",
    "ROW_NOTIFY",
    "ROW_TOOL_READ",
    "ROW_TOOL_WRITE",
    "TOOL_CAPABILITIES",
    "ToolCapability",
    "UNMOUNTED_TOOLS",
    "absent_policy_label",
    "action_row",
    "catchup_default",
    "effective_tier",
    "egress_blocked",
    "human_action",
    "is_memory_write",
    "is_silent_eligible",
    "presence_present",
    "recipe_ids",
    "recipe_tier",
    "requires_egress_grant",
    "requires_presence",
    "row_label",
    "tool_capability",
    "tool_mounted",
]

ACTION_NOTIFY = "notify"
ACTION_TOOL = "tool"
ACTION_HARNESS_MEMORY = "harness_memory"
ACTION_EXEC = "exec"
#: 第四类动作：推进一个**后台目标**（harness 侧 `submit_goal_window`）。
#:
#: 它不新开一行 A1..A4：目标推进会买一个完整回合（会写文件、会跑工具），所以它落在
#: **A3**（需要人在场、到点直接做、不弹确认）——与"工具写"同一行，`catchup` 默认 `none`
#: （错过三个窗口不能补跑三次，那正是同一份工作被买三次的形态）。
ACTION_GOAL = "goal"
ACTION_CLASSES = (ACTION_NOTIFY, ACTION_TOOL, ACTION_EXEC, ACTION_GOAL)

#: 四类动作行（§2.1.2 的表行号）。A1/A2 可无人静默，A3/A4 必须人当场在。
ROW_NOTIFY = "A1"
ROW_TOOL_READ = "A2"
ROW_TOOL_WRITE = "A3"
ROW_EXEC = "A4"

CATCHUP_ONCE_WITHIN_GRACE = "once_within_grace"
CATCHUP_NONE = "none"


@dataclass(frozen=True, slots=True)
class ToolCapability:
    """一个工具的定时任务能力声明：分级 + 是否有外发能力。"""

    tier: int
    egress: bool
    #: 该工具**必填**的参数键（创建期用来拒绝"缺参数"的任务；空 = 不校验键集合）。
    #:
    #: 键名只有一处真源：真实 `ToolSpec.parameters["required"]`
    #: （`pet/chat/agent_write.py` 的 `fs_*`、`agent_tools.py` 的 `fs_read`/`web_*`/
    #: `memory_remember`）。这里写错一个键，创建期能过、到点却拿到空参数——
    #: `fs_write` 曾经写的是 `text` 而真实工具读 `content`，于是定时写入变成
    #: 「创建空文件 / 清空已有文件」，还报成功。`tests/test_scheduler_runtime.py` 的
    #: 漂移守卫逐条断言两者相等。
    keys: tuple[str, ...] = ()

    @property
    def readonly(self) -> bool:
        return self.tier == int(L0)


#: 工具能力表（v0.5 工具层没有 tier 声明，这里是那声明的唯一落点）。
#:
#: 只收**可以出现在定时任务里**的工具：写工作区（L1）、只读（L0）。
#: `exec_shell` 不在表内——执行类动作必须走 `action.class == "exec"` 的配方路径，
#: 把 `exec_shell` 写成 tool 动作会让分级绕过配方声明（§2.1.2 的 A4 行）。
#:
#: **K4 的发现类只读工具（`fs_find` / `fs_grep` / `fs_read_many`）刻意不在表内**：
#: 它们是只读的，但一次调用会遍历整棵目录、批量读 16 个文件，成本与「一次读一个
#: 文件」完全不是一个量级；定时任务在无人看管时反复触发这类扫描不是本批要开的口子。
#: 于是「不开放给 scheduler」是这一行的**明确决定**，不是忘了加——创建期
#: `model.build_task` 会以 `tool_not_mounted` 拒绝，`tests/test_agent_fs_discovery.py`
#: 与 `tests/test_scheduler_runtime.py` 都钉住这个结论。将来要开放，必须先单独
#: 决定扫描预算与在场要求（A2 静默执行会让它无人时也扫）。
#:
#: **K4B 的目录操作（`fs_mkdir` / `fs_copy` / `fs_delete` / `fs_restore` / `fs_batch`）
#: 同样不在表内**，理由比上面更硬：它们真的会移动/删除用户的文件（虽然删除是可恢复的
#: 移入删除区），而定时任务在无人时触发、没有确认面。装配面也不在：调度器
#: `runtime._build_registry` 只调 `agent_write.write_tools`（既有写事务面），这批工具
#: 只挂在助手的 `agent_registry` 上——那是有意的，不是"暂时漏了"。要开放必须先在
#: `tests/test_scheduler_runtime.py` 的漂移守卫与在场要求上单独做一次决定。
TOOL_CAPABILITIES: dict[str, ToolCapability] = {
    "fs_read": ToolCapability(int(L0), False, ("path",)),
    "fs_list": ToolCapability(int(L0), False, ("path",)),
    "web_search": ToolCapability(int(L0), True, ("query",)),
    "web_fetch": ToolCapability(int(L0), True, ("url",)),
    # 本地 OCR 不外发；screen_look 把截图发给用户配置的模型，算外发。
    # 两者都在 :data:`UNMOUNTED_TOOLS`：调度器没有抓屏通道，创建期就拒。
    "screen_ocr": ToolCapability(int(L0), False),
    "screen_look": ToolCapability(int(L0), True),
    "fs_write": ToolCapability(int(L1), False, ("path", "content")),
    "fs_edit": ToolCapability(int(L1), False, ("path", "old_text", "new_text")),
    "fs_undo": ToolCapability(int(L1), False, ("path",)),
    # 移动也是 L1：源侧会被真删掉，所以它跟写一样需要在场（不可静默）。
    # 调度器的工具面不传只读根（`runtime.make_tool_runner`），因此定时任务里
    # fs_move 只能搬工作区内部的文件。
    "fs_move": ToolCapability(int(L1), False, ("source", "target")),
    # 写记忆在表内（`runtime.make_tool_runner` 真的挂得上）；`memory_forget` **不在**表内：
    # 忘记是删除，删错一条长期记忆没有确认面能补救，创建期就拒（`schema_invalid`）。
    # 到点执行时记忆工具的凭据闸、三层锁、去重合并全继承对话侧实现。
    "memory_remember": ToolCapability(int(L1), False, ("text",)),
}

#: 写记忆的工具（唯一来源）：创建期凭据闸与"只允许一次性计划"两条规则都看它。
#: 单独一张表而不是新加 `ToolCapability` 字段——分级表回答"这是 L 几、会不会外发"，
#: 而"能不能用在周期任务上"是创建期的形状规则，不是分级事实。
MEMORY_WRITE_TOOLS = frozenset({"memory_remember"})

#: 能力表里有、但定时任务**装配不到**的工具（`runtime.make_tool_runner` 的面）。
#:
#: 屏幕工具需要 GUI 抓屏通道注入，调度器没有这条通道，所以只可能"创建能过、到点必失败"。
#: 这份清单是**声明**不是默许：创建期直接拒（`model.REJECT_TOOL_NOT_MOUNTED`），
#: 不再让用户白等一天；`tests/test_scheduler_runtime.py` 的漂移守卫同时要求
#: "能力表 − 真实可达 = 这份清单"，新增工具时强制做一次选择。
#:
#: 放在 policy 而不是 runtime：`model`（纯逻辑层）在创建期就要读它，而 runtime 会
#: import Qt 服务层，纯逻辑层不能反过来依赖它。
UNMOUNTED_TOOLS = frozenset({"screen_ocr", "screen_look"})


def tool_capability(name: str) -> ToolCapability | None:
    return TOOL_CAPABILITIES.get(str(name or ""))


def tool_mounted(name: str) -> bool:
    """这个工具在定时任务的工具面上真的挂得上吗（创建期校验用）。"""
    wanted = str(name or "")
    return wanted in TOOL_CAPABILITIES and wanted not in UNMOUNTED_TOOLS


def is_memory_write(action) -> bool:
    """该动作是不是**写记忆**（`memory_remember`）。

    两处依赖它：`model.build_task` 拒 `every`（周期重申会把记忆条目的 `source`
    翻成 manual，可能把模型条目升级成"用户手钉"的静态红线）；`service.create_task`
    的创建期凭据闸（任务定义本身明文落盘，不能等到点才拦）。
    """
    if not isinstance(action, dict) or action.get("class") != ACTION_TOOL:
        return False
    return str(action.get("tool") or "") in MEMORY_WRITE_TOOLS


def recipe_ids() -> tuple[str, ...]:
    return tuple(recipe.recipe_id for recipe in RECIPES)


def recipe_tier(recipe_id: str) -> int | None:
    """配方的最小分级（v2 配方表的 `min_tier`）；未知配方 → ``None``。"""
    wanted = str(recipe_id or "")
    for recipe in RECIPES:
        if recipe.recipe_id == wanted:
            return int(recipe.min_tier)
    return None


def effective_tier(action) -> int | None:
    """动作的有效分级（v2 口径）。``None`` = 本版不接受这种动作。

    与 v2 §1.4 同口径：这里给的是**最小**分级；执行时的实际分级仍由 v2 的闸门
    重算（配方 exe 身份、升档历史等都在那边），调度器不多算一遍。
    """
    if not isinstance(action, dict):
        return None
    cls = action.get("class")
    if cls == ACTION_NOTIFY:
        return int(L0)
    if cls == ACTION_TOOL:
        capability = tool_capability(action.get("tool"))
        return None if capability is None else capability.tier
    if cls == ACTION_EXEC:
        return recipe_tier(action.get("recipe_id"))
    if cls == ACTION_GOAL:
        # 与"工具写"同级（L1）：它同样能改工作区，只是改的人是一个回合而不是一个工具。
        return int(L1)
    return None


def action_row(action) -> str:
    """动作 → 四类行之一（未知动作按最严的 A4 处理）。"""
    if not isinstance(action, dict):
        return ROW_EXEC
    cls = action.get("class")
    if cls == ACTION_NOTIFY:
        return ROW_NOTIFY
    if cls == ACTION_TOOL:
        capability = tool_capability(action.get("tool"))
        if capability is None:
            return ROW_EXEC
        return ROW_TOOL_READ if capability.readonly else ROW_TOOL_WRITE
    if cls in (ACTION_GOAL, ACTION_HARNESS_MEMORY):
        # 目标推进 = 一个会写文件的回合：A3，不是 A4（A4 是配方执行、每次弹确认）。
        return ROW_TOOL_WRITE
    return ROW_EXEC


def is_silent_eligible(action) -> bool:
    """**静默执行**是否允许（§2.5.1 前三条）。

    静默 ⇔ A1（纯呈现）或 A2（L0 且只读）。外发这一条不在这里——它需要
    `allow_absent_egress` 与"人不在场"两个运行期事实，落在
    :func:`egress_blocked`；把两者混成一个函数会让"在场时外发也算不合格"。
    """
    return action_row(action) in (ROW_NOTIFY, ROW_TOOL_READ)


def requires_egress_grant(action) -> bool:
    capability = tool_capability((action or {}).get("tool")) if isinstance(action, dict) else None
    return bool(capability is not None and capability.egress)


def egress_blocked(action, *, present: bool, allow_absent_egress: bool) -> bool:
    """无人在场 + 有外发能力 + 没勾 `allow_absent_egress` → 不许执行（§2.6.2）。"""
    if present:
        return False
    return requires_egress_grant(action) and not bool(allow_absent_egress)


def requires_presence(action) -> bool:
    """该动作是否必须"人当场在"（A3/A4）。"""
    return not is_silent_eligible(action)


def catchup_default(action) -> str:
    """`catchup` 的默认值由动作类决定（§2.4）：副作用类一律 `none`。"""
    return CATCHUP_ONCE_WITHIN_GRACE if is_silent_eligible(action) else CATCHUP_NONE


def presence_present(presence) -> bool:
    """在场判定（§2.6.1）：三源 + 呈现面。

    `surface` **不参与** `present`：没有可见窗但人在键鼠前，A1 仍可走系统通知、
    A3/A4 记 `skipped/no_surface`（§2.6.3 第二行），这与"人不在"是两个原因码。
    """
    if presence is None:
        return True
    if bool(getattr(presence, "quiet", False)):
        return False
    if bool(getattr(presence, "suspended", False)):
        return False
    idle_cap = int(getattr(presence, "idle_cap_s", 0) or 0)
    idle = float(getattr(presence, "idle_s", 0.0) or 0.0)
    return not (idle_cap > 0 and idle >= idle_cap)


def row_label(row: str) -> str:
    """确认卡上的分级行（B2 文案纪律：不许暗示"训练过就自动批准"）。"""
    return {
        ROW_NOTIFY: "纯提醒，没有人时也会记账，等你回来汇报",
        ROW_TOOL_READ: "只读，无人时也会执行",
        ROW_TOOL_WRITE: "需要你在场（到点会直接做，不需要确认）",
        ROW_EXEC: "需要你在场，而且每次都会弹确认",
    }.get(row, "需要你在场")


def absent_policy_label(action) -> str:
    return (
        "你不在时：暂存到回来再汇报"
        if is_silent_eligible(action)
        else "你不在时：跳过"
    )


def human_action(action) -> str:
    """动作摘要的一行描述（卡片与面板共用；参数摘要由调用方拼）。"""
    if not isinstance(action, dict):
        return "（无动作）"
    cls = action.get("class")
    if cls == ACTION_NOTIFY:
        return "提醒：" + str(action.get("text") or "")
    if cls == ACTION_TOOL:
        capability = tool_capability(action.get("tool"))
        tier = "L0" if capability is None else f"L{capability.tier}"
        return f"调用工具 {action.get('tool')}（{tier}）"
    if cls == ACTION_EXEC:
        return f"执行配方 {action.get('recipe_id')}"
    if cls == ACTION_GOAL:
        return f"推进后台目标 {action.get('goal_id')}"
    return "（未知动作）"
