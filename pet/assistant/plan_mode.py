# -*- coding: utf-8 -*-
"""P1-1：计划模式（**引导而非强制**）——四态状态机 + 计划产物 + 只读闸 + 提示词注入。

**要解决的问题**：助手现在一上来就能改文件。用户（小白）最怕的正是这件事：还没看
懂要干什么，盘上已经变了。计划模式给"先给方案 → 你点头 → 我再动手"这条链路一个
内核：状态、计划稿、批准、注入都在这里，界面留给下一批接。

**为什么不做成硬闸**：dsh 自己的计划模式 README 就写明"引导而非强制，每个工具仍
可用"（`packages/plan/plan-mode/README.zh.md:183`），它的强制靠 sandbox 与 approval
两个**独立**旋钮；我们这边执行面本来就是白名单配方，再套一层"每步都要点确认"的硬
闸只会让用户多点几次、模型多绕几圈。所以本模块的取向是：

1. **有明确出口的引导**：进入 planning 后提示词里会有一段说明（模型知道自己只能
   调研、产出计划、等批准），越界调用拿到**一句读得懂的原因**（不是弹窗——用户明确
   说过不喜欢弹窗打断），模型据此自己纠正；
2. **落盘事实不让步**：`planning` / `awaiting_approval` 态下执行侧工具（写 / 删 /
   迁移 / 记忆写 / 执行 / 定时）在 `ToolRegistry` 那一层就被拒，**真的一个字节都不
   动**；只读工具照常可用（计划模式是"只调研"，不是"什么都干不了"）；
3. **fail-open 的方向是刻意的**：闸门自己坏掉时**放行**（回到旧行为）。计划模式不是
   安全边界——安全边界是工作区围栏、备份、`fs_undo` 与执行器那 8 条配方；把引导层
   做成 fail-closed 会让一次读盘异常变成"用户什么都做不了"。

四态与转换（`transition()` 是**纯函数**，非法转换抛 :class:`IllegalTransition`）::

    off ──enter──▶ planning ──submit──▶ awaiting_approval ──approve──▶ executing
     │               │  ▲                    │  ▲                        │
     │               │  └──────revise────────┼──┘                        │
     │               │                       └────────revise──────────────┘
     └───────────────┴──────────── void / leave ──────────────────────────▶ off

* `approve` 只能从 `awaiting_approval` 出发——`planning` 直接批准是非法的，这就是
  "未批准不能执行"的结构保证；
* `submit` 在 `awaiting_approval` 上也合法（= 改计划，版本 +1 并仍是草稿）；
* `revise` 从 `awaiting_approval` / `executing` 回到 `planning`，**批准状态一起收回**；
* `void`（作废）把稿子留在盘上、状态置 `voided`，此后再也进不了 `executing`；
* `leave`（退出）不改变稿子，`off` 时重复点不报错。

**与 K3 任务账本（:mod:`pet.assistant.plan`）的关系**——这是本模块最容易被误读的一
点，所以写死在这里：**两者不是两套真源，是两张不同的表**。

============  ==========================  ================================
              `plan/<sid>.json`（K3 账本）  `plan-mode/<sid>.json`（本模块）
============  ==========================  ================================
回答什么      执行中的进度（待办/进行中/完成）  执行前的提案 + 批准结论
谁写          模型（`todo_write` 工具）        状态机（用户动作 / `submit_plan`）
生命周期      跨回合滚动                       从进入到作废/退出
注入          未完成项（有重锚判定）            模式说明 + 计划正文
============  ==========================  ================================

共用的是**实现**，不是数据：同一个会话根（`plan.sessions_root`）、同一份清洗
（`plan.sanitize_text` / `credential_kind` / `has_absolute_path`）、同一个原子写入口
（`plan.write_json_atomic`）、同一套体积与条数上限（`plan.MAX_ITEMS` / `MAX_ITEM_CHARS`
/ `MAX_FILE_BYTES`）。这几条都有用例钉住（`tests/test_assistant_plan_mode.py` §6）。

**注入预算**：整段（说明 + 计划正文 + 不可信信封）硬上限 :data:`MAX_INJECT_CHARS`；
模板是定长的，**不随历史长度变化**，计划再长也只截断正文并如实标注还剩几步。

**不新增**：偏好键、设置项、Qt 依赖、线程、定时器、网络。状态只存在那一个 JSON 里
（进程内不留影子副本），所以读盘即真相、重启即复原、删会话即一起删。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import plan as plan_ledger
from .namespace import ASSISTANT_NAMESPACE
from .prompt import TIME_HEAD

if TYPE_CHECKING:  # 仅为注解：运行期不 import（工具面在打开助手的同步路径之外）
    from ..chat.agent_tools import ToolSpec

log = logging.getLogger(__name__)

#: 产物格式版本。未知版本按"读不懂"处理（fail-soft → 当成 off），不猜字段。
VERSION = 1

# ---------------------------------------------------------------- 四态
STATE_OFF = "off"
STATE_PLANNING = "planning"
STATE_AWAITING_APPROVAL = "awaiting_approval"
STATE_EXECUTING = "executing"
#: 顺序即界面的显示顺序（也是"只能往这个方向走"的叙事顺序）。
STATES = (STATE_OFF, STATE_PLANNING, STATE_AWAITING_APPROVAL, STATE_EXECUTING)
STATE_LABELS = {
    STATE_OFF: "关闭",
    STATE_PLANNING: "规划中",
    STATE_AWAITING_APPROVAL: "等批准",
    STATE_EXECUTING: "执行中",
}

#: 计划稿的批准状态。与 state 分开：`executing` 只是一个位置，"批准过"是另一件事，
#: 手改文件把 state 改成 executing 也不会因此变成"已批准"（`may_execute` 的真值表）。
STATUS_DRAFT = "draft"
STATUS_APPROVED = "approved"
STATUS_VOIDED = "voided"
STATUSES = (STATUS_DRAFT, STATUS_APPROVED, STATUS_VOIDED)
STATUS_LABELS = {
    STATUS_DRAFT: "草稿（还没批准）",
    STATUS_APPROVED: "已批准",
    STATUS_VOIDED: "已作废",
}

# ---------------------------------------------------------------- 动作
EVENT_ENTER = "enter"
EVENT_SUBMIT = "submit"
EVENT_APPROVE = "approve"
EVENT_REVISE = "revise"
EVENT_VOID = "void"
EVENT_LEAVE = "leave"
EVENTS = (EVENT_ENTER, EVENT_SUBMIT, EVENT_APPROVE, EVENT_REVISE, EVENT_VOID, EVENT_LEAVE)
EVENT_LABELS = {
    EVENT_ENTER: "进入计划模式",
    EVENT_SUBMIT: "提交计划",
    EVENT_APPROVE: "批准计划",
    EVENT_REVISE: "修改计划",
    EVENT_VOID: "作废计划",
    EVENT_LEAVE: "退出计划模式",
}

#: 转换表：唯一的一份"谁能走到哪"。表外的一律非法（包括 off→approve 这种跳步）。
_TRANSITIONS = {
    (STATE_OFF, EVENT_ENTER): STATE_PLANNING,
    (STATE_OFF, EVENT_LEAVE): STATE_OFF,
    (STATE_PLANNING, EVENT_SUBMIT): STATE_AWAITING_APPROVAL,
    (STATE_PLANNING, EVENT_REVISE): STATE_PLANNING,
    (STATE_PLANNING, EVENT_VOID): STATE_OFF,
    (STATE_PLANNING, EVENT_LEAVE): STATE_OFF,
    (STATE_AWAITING_APPROVAL, EVENT_SUBMIT): STATE_AWAITING_APPROVAL,
    (STATE_AWAITING_APPROVAL, EVENT_APPROVE): STATE_EXECUTING,
    (STATE_AWAITING_APPROVAL, EVENT_REVISE): STATE_PLANNING,
    (STATE_AWAITING_APPROVAL, EVENT_VOID): STATE_OFF,
    (STATE_AWAITING_APPROVAL, EVENT_LEAVE): STATE_OFF,
    (STATE_EXECUTING, EVENT_REVISE): STATE_PLANNING,
    (STATE_EXECUTING, EVENT_VOID): STATE_OFF,
    (STATE_EXECUTING, EVENT_LEAVE): STATE_OFF,
}

# ---------------------------------------------------------------- 上限
#: 步数 / 单步字数 / 文件字节：**直接取账本的那三个常量**（一份真源，不抄第二份）。
MAX_STEPS = plan_ledger.MAX_ITEMS
MAX_STEP_CHARS = plan_ledger.MAX_ITEM_CHARS
MAX_FILE_BYTES = plan_ledger.MAX_FILE_BYTES
#: 目标一句话的长度上限（它只用来给计划定标题，不是正文）。
MAX_GOAL_CHARS = 80
#: 注入整段的硬上限（说明 + 计划正文 + 不可信信封）。定长模板，不随历史增长。
MAX_INJECT_CHARS = 700

# ---------------------------------------------------------------- 原因码
CODE_ILLEGAL_TRANSITION = "plan_mode_illegal_transition"
CODE_NO_PLAN = "plan_mode_no_plan"
CODE_VOIDED = "plan_mode_voided"
CODE_TOO_MANY_STEPS = "plan_mode_too_many_steps"
CODE_INVALID_STEPS = "plan_mode_invalid_steps"
CODE_EMPTY_PLAN = "plan_mode_empty_plan"
CODE_EMPTY_STEP = "plan_mode_empty_step"
CODE_STEP_TOO_LONG = "plan_mode_step_too_long"
CODE_CREDENTIAL = "plan_mode_credential"
CODE_PATH = "plan_mode_path"
CODE_WRITE_FAILED = "plan_mode_write_failed"
#: **执行侧工具被计划模式拦住**的原因码。界面侧的人话在下一批接 UI 时补进
#: `pet/chat/agent_progress` 的 `DENIED_CODES` / `DENIED_TEXT`（那里只管"界面怎么说"，
#: 模型看到的是本模块给的一整句话，两者不冲突）。
CODE_READONLY = "plan_mode_readonly"
#: **默认引擎**上同一条闸的理由码（Rust 侧 `HostSwitch::Plan` →
#: `PolicyConfig::plan_mode`，H0-W76）。它不是第二套判据，只是同一句话在另一个进程里
#: 的拼写：产品拿它把人话换上来，用户读到的是同一句「计划模式里批准前不动手」。
HARNESS_READONLY_CODE = "HG-PLAN-READONLY"

# ---------------------------------------------------------------- 提示词
#: 注入段的段头（段序断言按它定位；也在 `tests/` 里被逐字使用）。
PLAN_MODE_HEAD = "【计划模式】"
#: 计划正文的段头（在不可信信封**里面**）。
PLAN_BODY_HEAD = "【当前计划】"

_TRUNCATION = "……（后面还有 {count} 步未显示）"

#: 每个状态那一段定长说明。**只跟状态有关**——这就是"注入不随历史增长"的结构保证。
_INSTRUCTIONS = {
    STATE_PLANNING: (
        PLAN_MODE_HEAD + "\n"
        "现在只做规划，不动手。这一阶段你只调研：读文件、列目录、搜索，把情况搞清楚。\n"
        "写文件、改记忆、执行命令、建定时任务都会被拒绝（会给你一句原因，不会弹窗打断）。\n"
        "想清楚之后用 submit_plan 交一份能照着做的计划：目标、要改哪些地方、步骤顺序、"
        "每步怎么验证。\n"
        "提交之后等用户批准：批准之前一个字都不会落地，也不要说事情已经做完。"
    ),
    STATE_AWAITING_APPROVAL: (
        PLAN_MODE_HEAD + "\n"
        "计划已提交，正等用户批准。批准之前不动手：写文件、改记忆、执行命令、建定时任务"
        "都会被拒绝（会给你一句原因）。\n"
        "用户要改就用 submit_plan 重新交一份；用户批准之后你才会进入执行。\n"
        "现在只回答用户对这一份计划的问题，不要宣称已经做了什么。"
    ),
    STATE_EXECUTING: (
        PLAN_MODE_HEAD + "\n"
        "计划已获用户批准，现在按计划执行。按下面的步骤顺序做，每完成一步就把真实结果"
        "说清楚。\n"
        "只做计划里的事。计划外那些能自己查证、能读回或能撤销的（读、查、草稿）先自己"
        "做，并在回复里说清你多做了什么；真正要改授权、改目标或不可逆的（写盘、删除、"
        "执行），先把原因说清再等用户点头。要改顺序或改内容就重新提交计划。"
    ),
}


# ---------------------------------------------------------------- 异常
class PlanModeError(RuntimeError):
    """计划模式的操作被拒（转换非法 / 计划不合规 / 写不出去）。``code`` 是稳定原因码。"""

    def __init__(self, message, code: str = ""):
        super().__init__(message)
        self.code = str(code or "")


class IllegalTransition(PlanModeError):
    """状态机不接受这个动作（例如 planning 直接 approve）。"""


# ---------------------------------------------------------------- 快照
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class PlanSnapshot:
    """一个会话此刻的计划模式事实（只读快照；``present=False`` = 从来没有计划稿）。

    ``may_execute`` 是**唯一的**"能不能动手"判据：写侧（`ToolRegistry` 那道闸）与
    读侧（界面、测试）都问它，不各算一套。
    """

    state: str = STATE_OFF
    status: str = STATUS_DRAFT
    goal: str = ""
    steps: tuple = ()
    revision: int = 0
    present: bool = False
    created_at: str = ""
    updated_at: str = ""
    approved_at: str = ""
    voided_at: str = ""
    path: Path | None = None

    @property
    def may_execute(self) -> bool:
        """现在工具能不能动手（写 / 删 / 执行 / 定时）。"""
        return may_execute(self)

    @property
    def can_execute_plan(self) -> bool:
        """这份计划能不能被执行（只有"已批准的执行态"才算）。"""
        return can_execute_plan(self)

    @property
    def readonly(self) -> bool:
        """现在是不是"只读调研"阶段（界面的徽标/提示按它变）。"""
        return not self.may_execute


def may_execute(snapshot) -> bool:
    """**工具能不能动手**（写 / 删 / 执行 / 定时）——闸门用的就是这一个判据。

    * `off`：计划模式没开，一切按用户原来的开关走（``True``）；
    * `planning` / `awaiting_approval`：一律 ``False``（草稿、以及"批准了但还没进执行"
      都不算能动手的理由）；
    * `executing`：只有 `status == approved` 才算（见 :func:`can_execute_plan`）。
    """
    state = str(getattr(snapshot, "state", STATE_OFF) or STATE_OFF)
    if state == STATE_OFF:
        return True
    return can_execute_plan(snapshot)


def can_execute_plan(snapshot) -> bool:
    """**这份计划能不能被执行**：`executing` + `approved` 才算，别的都不算。

    与 :func:`may_execute` 的区别只在 `off`：退出/作废之后"工具能用"（用户自己的开关
    说话），但"这份计划要被执行"永远不成立——那才叫"作废之后不会再被执行"。
    """
    state = str(getattr(snapshot, "state", STATE_OFF) or STATE_OFF)
    if state != STATE_EXECUTING:
        return False
    return str(getattr(snapshot, "status", "") or "") == STATUS_APPROVED


# ---------------------------------------------------------------- 路径
def plan_mode_path(config, session_id, *,
                   character_id: str = ASSISTANT_NAMESPACE) -> Path | None:
    """→ 该助手会话的计划产物路径；非助手命名空间 / 非法会话 id 返回 ``None``。

    会话 id 的合法性**借账本那一条判**（`plan.plan_path` 是唯一定义处）：文件名里
    不许有 ``..``、分隔符或盘符，这里不另写一份正则。
    """
    if str(character_id or "") != ASSISTANT_NAMESPACE:
        return None
    ledger = plan_ledger.plan_path(config, session_id, character_id=character_id)
    if ledger is None:
        return None
    return plan_ledger.sessions_root(config) / "plan-mode" / ledger.name


# ---------------------------------------------------------------- 读写
def _read(path: Path, session_id) -> dict | None:
    """读并做格式闸；读不懂返回 ``None``（调用方降级成 off，绝不猜字段）。"""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            log.warning("计划产物超过大小上限，按没有计划处理：%s", path)
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        log.warning("计划产物读取失败（按没有计划处理）：%s (%s)", path, type(exc).__name__)
        return None
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return None
    if str(data.get("session_id") or "") != str(session_id):
        return None
    return data


def _summary(path: Path, session_id) -> tuple[str, str] | None:
    """只取 ``(state, status)`` 的**轻量**读法：闸门每次工具调用都要问，路径上不做
    正文清洗（清洗是 12 步满长计划里最贵的一段，实测 ~0.4 ms）。

    这里不返回任何计划正文，所以"不洗正文"不构成泄露面：正文要显示时走
    :func:`snapshot`（它照样逐条清洗）。
    """
    data = _read(path, session_id)
    if data is None:
        return None
    state = str(data.get("state") or STATE_OFF)
    if state not in STATES:
        return None
    status = str(data.get("status") or STATUS_DRAFT)
    if status not in STATUSES:
        status = STATUS_DRAFT
    return state, status


def _clean_goal(text) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    return plan_ledger.sanitize_text(raw)[:MAX_GOAL_CHARS]


def _clean_steps(rows) -> tuple:
    """读盘侧清洗（磁盘可被手改：凭据/路径/超长一律就地处理，不信任写入方）。"""
    steps: list[str] = []
    for row in list(rows or ())[:MAX_STEPS]:
        if not isinstance(row, str):
            continue
        text = plan_ledger.sanitize_text(row)
        if not text:
            continue
        steps.append(text[:MAX_STEP_CHARS])
    return tuple(steps)


def snapshot(config, session_id, *,
             character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """读一个会话此刻的计划模式事实（**fail-soft**：读不到 = 没有计划模式）。

    进程内不留影子副本：每次调用都读那一个 JSON（几微秒），所以"界面显示的"与
    "闸门判的"永远是同一份磁盘事实，重启也不会漂。
    """
    path = plan_mode_path(config, session_id, character_id=character_id)
    if path is None:
        return PlanSnapshot()
    data = _read(path, session_id)
    if data is None:
        return PlanSnapshot(path=path)
    state = str(data.get("state") or STATE_OFF)
    if state not in STATES:
        return PlanSnapshot(path=path)
    status = str(data.get("status") or STATUS_DRAFT)
    if status not in STATUSES:
        status = STATUS_DRAFT
    try:
        revision = int(data.get("revision") or 0)
    except (TypeError, ValueError):
        revision = 0
    return PlanSnapshot(
        state=state,
        status=status,
        goal=_clean_goal(data.get("goal")),
        steps=_clean_steps(data.get("steps")),
        revision=max(0, revision),
        present=True,
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
        approved_at=str(data.get("approved_at") or ""),
        voided_at=str(data.get("voided_at") or ""),
        path=path,
    )


def state_of(config, session_id, *, character_id: str = ASSISTANT_NAMESPACE) -> str:
    """只要状态（**轻量**：不做正文清洗，闸门/徽标的高频路径用它）。"""
    path = plan_mode_path(config, session_id, character_id=character_id)
    if path is None:
        return STATE_OFF
    summary = _summary(path, session_id)
    return summary[0] if summary is not None else STATE_OFF


def gate_snapshot(config, session_id, *,
                  character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """闸门用的快照：只有 `state` / `status`（+ `present`），不带计划正文。

    与 :func:`snapshot` **同一次读盘、同一套格式闸**，只是省掉正文清洗——闸门本来
    不看正文，也没机会把它泄出去。两者对同一个文件的 `state`/`status` 判定逐字节
    一致（有用例钉住）。
    """
    path = plan_mode_path(config, session_id, character_id=character_id)
    if path is None:
        return PlanSnapshot()
    summary = _summary(path, session_id)
    if summary is None:
        return PlanSnapshot(path=path)
    state, status = summary
    return PlanSnapshot(state=state, status=status, present=True, path=path)


def _save(config, session_id, artifact: dict, *,
          character_id: str = ASSISTANT_NAMESPACE) -> None:
    path = plan_mode_path(config, session_id, character_id=character_id)
    if path is None:
        raise PlanModeError("这条会话没有可写的计划产物（不是助手会话）", CODE_WRITE_FAILED)
    try:
        # 函数级取：`write_json_atomic` 是账本与本模块共用的**唯一**原子写入口。
        plan_ledger.write_json_atomic(
            path, artifact, max_bytes=MAX_FILE_BYTES,
            too_big=f"计划超过大小上限（{MAX_FILE_BYTES} 字节）",
            failed="计划没写进磁盘",
        )
    except plan_ledger.PlanWriteError as exc:
        raise PlanModeError(str(exc), CODE_WRITE_FAILED) from exc


def delete_plan_mode(config, session_id, *,
                     character_id: str = ASSISTANT_NAMESPACE) -> bool:
    """删掉某条会话的计划产物（会话删除时由 `plan.delete_plan` 连带调用）。"""
    path = plan_mode_path(config, session_id, character_id=character_id)
    if path is None:
        return False
    try:
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
        except OSError:
            pass
        return True
    except OSError as exc:
        log.warning("计划产物删除失败：%s (%s)", path, type(exc).__name__)
        return False


# ---------------------------------------------------------------- 状态机
def transition(state, event) -> str:
    """**纯函数**：`(状态, 动作) → 新状态`；表外的一律 :class:`IllegalTransition`。

    拒绝理由是**一句人话**：说清现在是什么状态、这个动作叫什么、此刻能做什么。
    """
    current = str(state or STATE_OFF)
    action = str(event or "")
    if current not in STATES:
        raise IllegalTransition(f"未知的计划模式状态：{current}", CODE_ILLEGAL_TRANSITION)
    if action not in EVENTS:
        raise IllegalTransition(f"未知的计划模式动作：{action}", CODE_ILLEGAL_TRANSITION)
    target = _TRANSITIONS.get((current, action))
    if target is None:
        allowed = [EVENT_LABELS[item] for item in EVENTS if (current, item) in _TRANSITIONS]
        tail = "、".join(allowed) if allowed else "什么都不做"
        raise IllegalTransition(
            f"现在是「{STATE_LABELS[current]}」，不能「{EVENT_LABELS[action]}」："
            f"这里只能{tail}。",
            CODE_ILLEGAL_TRANSITION,
        )
    return target


def _artifact(previous: PlanSnapshot, session_id, *, state: str, status: str,
              steps, goal: str, revision: int, now: str,
              approved_at: str = "", voided_at: str = "") -> dict:
    return {
        "version": VERSION,
        "session_id": str(session_id),
        "state": state,
        "status": status,
        "goal": goal,
        "steps": [str(step) for step in steps],
        "revision": int(revision),
        "created_at": previous.created_at or now,
        "updated_at": now,
        "approved_at": approved_at,
        "voided_at": voided_at,
    }


def _load_present(config, session_id, character_id) -> PlanSnapshot:
    return snapshot(config, session_id, character_id=character_id)


def enter(config, session_id, *, goal="", character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """进入规划态（**只有用户能开**：这个函数是界面入口，不是模型工具）。

    已有计划稿时开一份新稿（旧稿的步数与批准状态都不继承），版本号继续往上加，
    这样"第几次规划"在磁盘上可查。
    """
    current = _load_present(config, session_id, character_id)
    state = transition(current.state, EVENT_ENTER)
    now = _now()
    # 版本号只在**提交**时加：`enter` 只是开一张空稿，第几次"提交过计划"才是版本。
    artifact = _artifact(
        current, session_id, state=state, status=STATUS_DRAFT, steps=(),
        goal=_clean_goal(goal) or current.goal, revision=current.revision, now=now)
    _save(config, session_id, artifact, character_id=character_id)
    return snapshot(config, session_id, character_id=character_id)


def normalize_steps(raw) -> tuple[tuple, str, str]:
    """校验一份计划步骤；``(步骤元组, 原因码, 人话原因)``，合法时后两项为空串。

    与账本同一条纪律：**明确拒绝**，不做"静默截掉一半"。凭据与绝对路径在**清洗前**
    就判（清洗会把它们替换掉，替换完就再也看不出原件里有密钥了）。
    """
    if not isinstance(raw, (list, tuple)):
        return (), CODE_INVALID_STEPS, (
            "steps 必须是一个字符串列表（每一步一句话），例如 [\"读一遍现有实现\"]")
    if len(raw) > MAX_STEPS:
        return (), CODE_TOO_MANY_STEPS, (
            f"计划最多 {MAX_STEPS} 步（这次给了 {len(raw)} 步）：把太细的合并掉，"
            "只留真要做的")
    steps: list[str] = []
    for index, entry in enumerate(raw, start=1):
        if not isinstance(entry, str):
            return (), CODE_INVALID_STEPS, f"第 {index} 步不是字符串"
        kind = plan_ledger.credential_kind(entry)
        if kind:
            return (), CODE_CREDENTIAL, (
                f"第 {index} 步里有疑似凭据（{kind}）：计划里不许写密钥、口令或令牌")
        if plan_ledger.has_absolute_path(entry):
            return (), CODE_PATH, (
                f"第 {index} 步里有绝对路径：计划只写要做什么，路径在回答里说")
        text = plan_ledger.sanitize_text(entry)
        if not text:
            return (), CODE_EMPTY_STEP, f"第 {index} 步没写内容：每一步都要说清做什么"
        if len(text) > MAX_STEP_CHARS:
            return (), CODE_STEP_TOO_LONG, (
                f"第 {index} 步有 {len(text)} 字，超过 {MAX_STEP_CHARS} 字："
                "把它拆成两步，或删掉细节")
        steps.append(text)
    if not steps:
        return (), CODE_EMPTY_PLAN, (
            "计划是空的：至少写一步（要做什么），空计划不能提交也不能批准")
    return tuple(steps), "", ""


def submit(config, session_id, steps, *, goal=None,
           character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """提交（或更新）计划 → `awaiting_approval`；校验不过抛 :class:`PlanModeError`。

    校验**先于**状态变更与落盘：被拒的计划既不改状态，也不在磁盘上留半份稿子。
    """
    current = _load_present(config, session_id, character_id)
    target = transition(current.state, EVENT_SUBMIT)
    clean, code, reason = normalize_steps(steps)
    if code:
        raise PlanModeError(reason, code)
    now = _now()
    artifact = _artifact(
        current, session_id, state=target, status=STATUS_DRAFT, steps=clean,
        goal=_clean_goal(goal) if goal is not None else current.goal,
        revision=current.revision + 1, now=now,
    )
    _save(config, session_id, artifact, character_id=character_id)
    return snapshot(config, session_id, character_id=character_id)


def approve(config, session_id, *,
            character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """用户批准 → `executing`。**这是唯一能让执行侧工具放行的动作**。"""
    current = _load_present(config, session_id, character_id)
    target = transition(current.state, EVENT_APPROVE)
    if not current.steps:
        raise PlanModeError(
            "还没有可批准的计划：先让助手提交一份（至少一步）再来批准", CODE_NO_PLAN)
    if current.status == STATUS_VOIDED:
        raise PlanModeError(
            "这份计划已经作废了：要重新批准必须先重新进入计划模式并提交新计划",
            CODE_VOIDED)
    now = _now()
    artifact = _artifact(
        current, session_id, state=target, status=STATUS_APPROVED, steps=current.steps,
        goal=current.goal, revision=current.revision, now=now, approved_at=now,
    )
    _save(config, session_id, artifact, character_id=character_id)
    return snapshot(config, session_id, character_id=character_id)


def revise(config, session_id, steps=None, *,
           character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """回到规划态（**批准一起收回**）：可以顺手换一份步骤，也可以只是回去想。

    从 `executing` 也能进来——执行中发现计划不对时必须有一条回头的路，而回头就意味着
    重新上锁、重新批准。
    """
    current = _load_present(config, session_id, character_id)
    target = transition(current.state, EVENT_REVISE)
    clean = current.steps
    revision = current.revision
    if steps is not None:
        clean, code, reason = normalize_steps(steps)
        if code:
            raise PlanModeError(reason, code)
        revision += 1
    now = _now()
    artifact = _artifact(
        current, session_id, state=target, status=STATUS_DRAFT, steps=clean,
        goal=current.goal, revision=revision, now=now,
    )
    _save(config, session_id, artifact, character_id=character_id)
    return snapshot(config, session_id, character_id=character_id)


def void(config, session_id, *,
         character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """作废：退出计划模式，稿子留在盘上、状态置 `voided`，**此后再也不能执行**。"""
    current = _load_present(config, session_id, character_id)
    target = transition(current.state, EVENT_VOID)
    now = _now()
    artifact = _artifact(
        current, session_id, state=target, status=STATUS_VOIDED, steps=current.steps,
        goal=current.goal, revision=current.revision, now=now, voided_at=now,
    )
    _save(config, session_id, artifact, character_id=character_id)
    return snapshot(config, session_id, character_id=character_id)


def leave(config, session_id, *,
          character_id: str = ASSISTANT_NAMESPACE) -> PlanSnapshot:
    """退出计划模式（不改稿子）。`off` 时重复调用是**无操作**，不是错误。"""
    current = _load_present(config, session_id, character_id)
    target = transition(current.state, EVENT_LEAVE)
    if not current.present:
        return PlanSnapshot(state=target, path=current.path)
    now = _now()
    artifact = _artifact(
        current, session_id, state=target, status=current.status, steps=current.steps,
        goal=current.goal, revision=current.revision, now=now,
        approved_at=current.approved_at, voided_at=current.voided_at,
    )
    _save(config, session_id, artifact, character_id=character_id)
    return snapshot(config, session_id, character_id=character_id)


# ---------------------------------------------------------------- 执行侧闸门
#: 三句拒绝理由（都只有一句，且都说清"没动任何东西"与"下一步怎么做"）。
_DENIAL = {
    STATE_PLANNING: (
        "现在是计划模式（只调研不动手）：{tool} 这次没有执行，一个字节都没动"
        "——先把方案用 submit_plan 交上来等用户批准，批准之后我再动手。"
    ),
    STATE_AWAITING_APPROVAL: (
        "计划还在等用户批准：{tool} 这次没有执行，一个字节都没动"
        "——批准之后我再动手。"
    ),
}
_DENIAL_UNAPPROVED = (
    "这份计划没有获得批准（未提交或已作废）：{tool} 这次没有执行，一个字节都没动"
    "——先让用户批准计划，或退出计划模式。"
)


def denial_reason(snapshot_or_state, tool="这一步") -> str:
    """这个状态**为什么不能动手**（一句人话）；能动手时返回空串。

    `off` 与"已批准的 executing"返回空串——闸门因此不需要自己维护工具名单。
    传状态字符串时按"没有批准证据"处理（字符串里没有 `status`）。
    """
    if isinstance(snapshot_or_state, str):
        state = str(snapshot_or_state or STATE_OFF)
        approved = False
    else:
        state = str(getattr(snapshot_or_state, "state", STATE_OFF) or STATE_OFF)
        approved = may_execute(snapshot_or_state)
    name = str(tool or "这一步")
    if state == STATE_OFF:
        return ""
    if state == STATE_EXECUTING and approved:
        return ""
    template = _DENIAL.get(state) or _DENIAL_UNAPPROVED
    return template.format(tool=name)


#: 播报行里那句人话（P1-2 界面侧）。原因码 `plan_mode_readonly` 由
#: `pet.chat.agent_progress` 原样落到步骤行上（`_SAFE_CODE_RE` 允许它通过，所以屏上
#: 原本是**英文码**）。界面在**上屏与落盘之前**把它换成这一句：用户看到的是一个原因，
#: 不是一串内部标识。
#:
#: 方向刻意是"替换一个稳定的码，不是加一条表格"：`DENIED_TEXT` 属于核心侧播报
#: （另一个批次在改），界面这边不该等它。哪边先落地都成立——码被换成句子之后，
#: 这里再找 `CODE_READONLY` 就什么也找不到，函数原样返回。
READONLY_STEP_TEXT = "计划模式里批准前不动手"


def readable_step(text) -> str:
    """把播报行里的只读闸理由码换成一句人话（其余字符一律不动）。

    两个拼写都换：旧引擎的 `plan_mode_readonly` 与默认引擎 harness 的
    `HG-PLAN-READONLY`（H0-W76）。换出来的**是同一句**——用户不该因为"这一刻工具在哪个
    进程里跑"读到两种说法。

    只做字符串替换：行首的 glyph、工具名、既有动词都保持原样，所以 `cards.line_is_step`
    仍认得出它是步骤行（重开时会回到步骤条，不落进思考面板）。
    """
    raw = str(text or "")
    for code in (CODE_READONLY, HARNESS_READONLY_CODE):
        if code in raw:
            raw = raw.replace(code, READONLY_STEP_TEXT)
    return raw


def readonly_gate(config, session_id, *, character_id: str = ASSISTANT_NAMESPACE,
                  exempt=()):
    """→ 交给 `ToolRegistry` 的闸门：``名字 → 拒绝理由（空串 = 放行）``。

    **只回答"这个模式下能不能动手"**；"哪些工具算动手"由核心侧按
    `ToolSpec.read_only` 判（声明驱动，本模块不维护第二份工具清单）。
    `exempt` 里的名字永远放行：计划模式自己的 `submit_plan` 必须能提交，否则
    进了规划就再也出不去。

    注意 **`todo_write`（K3 任务账本）在 `planning` 态同样被拒**：它是"执行中的
    进度表"，批准之前根本没有进度可记；这一阶段的产物走 `submit_plan`。到了
    `executing` 它照常可用（那才是它该出现的时机）。
    """
    allowed = {TOOL_NAME, *[str(name) for name in tuple(exempt or ())]}

    def gate(name) -> str:
        if str(name or "") in allowed:
            return ""
        return denial_reason(
            gate_snapshot(config, session_id, character_id=character_id),
            str(name or "这一步"))

    return gate


# ---------------------------------------------------------------- 提示词注入
def render_plan_body(snapshot_or_none, *, budget: int) -> str:
    """计划正文（不含说明段）：目标 + 有界步骤列表；放不下就**如实**说还剩几步。"""
    goal = str(getattr(snapshot_or_none, "goal", "") or "").strip()
    steps = tuple(getattr(snapshot_or_none, "steps", ()) or ())
    header = PLAN_BODY_HEAD
    if goal:
        header += f"\n目标：{goal}"
    header += f"\n共 {len(steps)} 步："
    lines: list[str] = []
    used = len(header)
    for index, step in enumerate(steps, start=1):
        line = f"{index}. {step}"
        if used + len(line) + 1 > budget:
            lines.append(_TRUNCATION.format(count=len(steps) - (index - 1)))
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join([header, *lines])


#: Harness 引擎的计划说明。工具面不同：这个引擎里**没有** `submit_plan`（那是产品自己
#: 的工具，只挂在旧引擎上），计划由真实的 `plan.update` 记；回合结束时产品把最后一份
#: 快照交给状态机，计划卡就是这么出现的（`harness_lane._adopt_harness_plan`）。
#: 原文里不能出现 `submit_plan`——模型照着去调一个不存在的工具，是这条一直没被发现的
#: 缺陷（2026-11-21 自主性批）。
_HARNESS_INSTRUCTIONS = {
    STATE_PLANNING: (
        PLAN_MODE_HEAD + "\n"
        "现在只做规划，不动手。这一阶段你只调研：读文件、列目录、搜索，把情况搞清楚。\n"
        "写文件、改记忆、执行命令、建定时任务都会被拒绝（会给你一句原因，不会弹窗打断）。\n"
        "把要做的步骤用 plan.update 记下来：目标、要改哪些地方、步骤顺序、每步怎么验证。"
        "本轮结束时产品会按这份快照生成计划卡，等用户批准之后你才会进入执行。"
    ),
    STATE_AWAITING_APPROVAL: (
        PLAN_MODE_HEAD + "\n"
        "计划已记录，正等用户批准。批准之前不动手：写文件、改记忆、执行命令、建定时任务"
        "都会被拒绝（会给你一句原因）。\n"
        "用户要改就再用 plan.update 更新那份快照；批准之后你才会进入执行。\n"
        "现在只回答用户对这一份计划的问题，不要宣称已经做了什么。"
    ),
    STATE_EXECUTING: _INSTRUCTIONS[STATE_EXECUTING],
}


def harness_instruction(state) -> str:
    """Harness 引擎这一回合要注入的计划说明（`off` / 未知态返回空串）。"""
    return _HARNESS_INSTRUCTIONS.get(str(state or STATE_OFF), "")



def render_for_prompt(snapshot_or_none) -> str:
    """这一回合要注入的整段（说明 + 计划正文）；``off`` / 空状态返回空串。

    返回的是**整段**：说明部分是本地定长模板（可信），计划正文来自模型自己且磁盘
    可被手改，所以正文再套一层【不可信内容】信封，与其它工具资料同一个口径。
    整段硬上限 :data:`MAX_INJECT_CHARS`，超了先截正文并标注。
    """
    state = str(getattr(snapshot_or_none, "state", STATE_OFF) or STATE_OFF)
    if state == STATE_OFF:
        return ""
    instruction = _INSTRUCTIONS.get(state)
    if not instruction:
        return ""
    # 启动第二刀：`wrap_untrusted` 只是字符串包装，函数级 import 让"打开助手"不必为
    # 整个工具面付钱（与 `plan._prompt_note` 同一条手法）。
    from ..chat.agent_tools import wrap_untrusted

    budget = MAX_INJECT_CHARS
    if len(instruction) >= budget:
        return instruction[:budget]
    # 信封本身也占预算：先把信封长度量出来，再给正文剩多少。
    envelope = len(wrap_untrusted(""))
    room = budget - len(instruction) - 1 - envelope
    body = render_plan_body(snapshot_or_none, budget=max(1, room))
    if not body:
        return instruction
    block = f"{instruction}\n{wrap_untrusted(body)}"
    if len(block) > budget:  # 兜底：预算算术改动后也不许越界
        block = block[:budget]
    return block


def apply_to_messages(messages, block):
    """把注入段放进 system 消息：**时间块之前**（时间块永远是最后一段）。

    `prompt.build_assistant_messages` 的段序是契约（任务安全规则 → … → 时间块），
    本模块不改那个文件：这里按时间块的段头定位并插在它前面；找不到段头（契约漂移）
    就退到末尾——宁可位置差一点，也不静默丢掉这段说明。
    """
    text = str(block or "").strip()
    if not text or not messages:
        return messages
    head = messages[0]
    if not isinstance(head, dict) or str(head.get("role")) != "system":
        return messages
    system = str(head.get("content") or "")
    marker = "\n\n" + TIME_HEAD
    if marker in system:
        head["content"] = system.replace(marker, f"\n\n{text}{marker}", 1)
    else:
        log.warning("system 里没有时间块段头，计划模式说明改放末尾")
        head["content"] = f"{system}\n\n{text}"
    return messages


# ---------------------------------------------------------------- 工具面
TOOL_NAME = "submit_plan"

_DESCRIPTION = (
    "把一份计划交给用户批准（计划模式下唯一的出口）。传整份步骤列表：每步一句话，"
    "最多 12 步；提交后进入「等批准」，用户批准之前不会执行任何写/删/执行动作。"
    "只放要做什么，不写绝对路径与凭据。"
)


def _parameters() -> dict:
    return {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "description": (
                    f"计划步骤（整份替换，最多 {MAX_STEPS} 步；每步不超过 "
                    f"{MAX_STEP_CHARS} 字）"),
                "items": {"type": "string"},
            },
            "goal": {
                "type": "string",
                "description": f"一句话说清这次要达成什么（不超过 {MAX_GOAL_CHARS} 字）",
            },
        },
        "required": ["steps"],
    }


def render_submitted(snapshot_or_none) -> str:
    """工具结果正文：**整份**计划 + 明确的"等批准"。"""
    snap = snapshot_or_none
    steps = tuple(getattr(snap, "steps", ()) or ())
    if not steps:
        return "计划是空的，没有提交。"
    lines = [f"{index}. {step}" for index, step in enumerate(steps, start=1)]
    header = f"计划已提交（共 {len(steps)} 步），现在等用户批准："
    tail = "批准之前不会写文件、不会执行命令；用户要改就用这个工具重新提交一份。"
    return "\n".join([header, *lines, tail])


def submit_tool_available(snapshot_or_none) -> bool:
    """这个状态该不该把 `submit_plan` 挂给模型（只有规划/等批准两态）。"""
    return str(getattr(snapshot_or_none, "state", STATE_OFF) or STATE_OFF) in (
        STATE_PLANNING, STATE_AWAITING_APPROVAL)


def make_submit_tool(config, session_id, *,
                     character_id: str = ASSISTANT_NAMESPACE) -> "ToolSpec | None":
    """→ `submit_plan` 的 ToolSpec；不是助手会话 → ``None``。"""
    from ..chat.agent_tools import ToolOutcome, ToolSpec

    if plan_mode_path(config, session_id, character_id=character_id) is None:
        return None

    def handler(args: dict) -> ToolOutcome:
        payload = args if isinstance(args, dict) else {}
        goal = payload.get("goal")
        try:
            snap = submit(
                config, session_id, payload.get("steps"),
                goal=goal if isinstance(goal, str) else None, character_id=character_id)
        except PlanModeError as exc:
            return ToolOutcome(str(exc), False, code=exc.code or CODE_INVALID_STEPS)
        except Exception as exc:  # noqa: BLE001 - 计划边界：任何异常都不许炸对话
            log.warning("计划提交异常：%s", type(exc).__name__)
            return ToolOutcome(
                f"计划没保存（{type(exc).__name__}）", False, code=CODE_WRITE_FAILED)
        return ToolOutcome(
            render_submitted(snap), True, code="",
            audit_args={"steps": len(snap.steps), "revision": snap.revision},
            detail=f"计划已提交 · {len(snap.steps)} 步，等批准",
        )

    return ToolSpec(
        name=TOOL_NAME,
        description=_DESCRIPTION,
        parameters=_parameters(),
        handler=handler,
        # 它只写本会话的计划产物（会话目录内、有体积上限），不动用户数据；
        # 但在计划模式里它**必须**能写，所以它不是只读工具、由 `readonly_gate` 豁免。
        read_only=False,
    )


__all__ = [
    "CODE_CREDENTIAL",
    "CODE_EMPTY_PLAN",
    "CODE_EMPTY_STEP",
    "CODE_ILLEGAL_TRANSITION",
    "CODE_INVALID_STEPS",
    "CODE_NO_PLAN",
    "CODE_PATH",
    "CODE_READONLY",
    "CODE_STEP_TOO_LONG",
    "CODE_TOO_MANY_STEPS",
    "CODE_VOIDED",
    "CODE_WRITE_FAILED",
    "EVENTS",
    "EVENT_APPROVE",
    "EVENT_ENTER",
    "EVENT_LABELS",
    "EVENT_LEAVE",
    "EVENT_REVISE",
    "EVENT_SUBMIT",
    "EVENT_VOID",
    "IllegalTransition",
    "MAX_FILE_BYTES",
    "MAX_GOAL_CHARS",
    "MAX_INJECT_CHARS",
    "MAX_STEPS",
    "MAX_STEP_CHARS",
    "PLAN_BODY_HEAD",
    "PLAN_MODE_HEAD",
    "PlanModeError",
    "PlanSnapshot",
    "READONLY_STEP_TEXT",
    "STATES",
    "STATUSES",
    "STATUS_APPROVED",
    "STATUS_DRAFT",
    "STATUS_LABELS",
    "STATUS_VOIDED",
    "STATE_AWAITING_APPROVAL",
    "STATE_EXECUTING",
    "STATE_LABELS",
    "STATE_OFF",
    "STATE_PLANNING",
    "TOOL_NAME",
    "VERSION",
    "apply_to_messages",
    "approve",
    "can_execute_plan",
    "delete_plan_mode",
    "denial_reason",
    "enter",
    "gate_snapshot",
    "leave",
    "make_submit_tool",
    "may_execute",
    "normalize_steps",
    "plan_mode_path",
    "readable_step",
    "readonly_gate",
    "render_for_prompt",
    "render_plan_body",
    "render_submitted",
    "revise",
    "snapshot",
    "state_of",
    "submit",
    "submit_tool_available",
    "transition",
    "void",
]
