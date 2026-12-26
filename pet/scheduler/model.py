# -*- coding: utf-8 -*-
"""定时任务的数据模型：schema 校验、上限校验、运行态形状（SPEC v3 §2.1 / §2.9）。

**零 Qt、纯函数、零 I/O**：本模块只回答"这份 draft 能不能变成任务"以及"运行态长什么样"。
最大/最小常量全部写死在代码里（D16：预算与上限是代码常量，不做配置键——可调等于没有）。

`task` 一经落盘不可变（D2）：`state`（enabled/paused/cancelled/finished）是唯一可变字段；
运行期计数（`last_planned_utc` / `fired[]` / `deny_streak` / `fail_streak` /
`dispatched[]`）不属于 task，写在 `scheduler-state` 里。
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime, timedelta

from . import policy, timeline

__all__ = [
    "CATCHUP_VALUES",
    "CONDITION_TYPES",
    "CARD_PARAM_CHARS",
    "DENY_STREAK_PAUSE",
    "FAIL_STREAK_PAUSE",
    "MAX_OCCURRENCE_RECORDS",
    "MAX_ARG_CHARS",
    "MAX_CHARACTER_ID_CHARS",
    "MAX_PERIOD_S",
    "MAX_PERIODIC",
    "MAX_REARM_MS",
    "MAX_SCHEDULE_CONFIRMS_PER_TURN",
    "CLOCK_BACKWARD_TOLERANCE_S",
    "MAX_TASKS",
    "MAX_TITLE_CHARS",
    "MIN_ARM_MS",
    "MIN_LEAD_S",
    "MIN_PERIOD_S",
    "MISSED_GRACE_S",
    "PRESENCE_IDLE_S",
    "REJECT_CHARACTER_MISMATCH",
    "REJECT_CODES",
    "REJECT_MEMORY_CREDENTIAL",
    "REJECT_MEMORY_ONESHOT_ONLY",
    "REJECT_SCHEMA_INVALID",
    "SCHEDULE_CONFIRM_TIMEOUT_S",
    "USER_CONFIRM_TIMEOUT_S",
    "SESSION_ID",
    "STATE_CANCELLED",
    "STATE_ENABLED",
    "STATE_FINISHED",
    "STATE_PAUSED",
    "TASK_STATES",
    "TASK_FIELDS",
    "build_task",
    "clean_state",
    "clean_text",
    "clean_title",
    "empty_state",
    "new_runtime",
    "task_capacity_reject_code",
    "task_runtime",
    "valid_character_id",
]

# ---------------------------------------------------------------- 上限与时间常量（D16）

MAX_TASKS = 50
MAX_PERIODIC = 20
MIN_PERIOD_S = 300
MAX_PERIOD_S = 7 * 86400
MIN_LEAD_S = 30
MISSED_GRACE_S = 1800
#: 回拨容忍（§2.2.2-3）：`now` 比上次见到的墙钟还早超过它 → 记 clock_backward，
#: 不重算历史、不重发已盖戳的 occurrence。
CLOCK_BACKWARD_TOLERANCE_S = 120
PRESENCE_IDLE_S = 300
MAX_REARM_MS = 60_000
MIN_ARM_MS = 100
DENY_STREAK_PAUSE = 2
FAIL_STREAK_PAUSE = 5
MAX_OCCURRENCE_RECORDS = 50
MAX_SCHEDULE_CONFIRMS_PER_TURN = 3
#: 用户确认窗口的等待预算（秒）：写确认条（`pet/assistant/write_confirm.py`）与这里的
#: 定时任务创建/取消卡共用**这一份**，不各写一个字面量。两处都是"等人点一下才允许
#: 一次写入"，窗口长短不同只会让同一件事在两处难度不同；而任务卡上要读的是标题、
#: 计划、未来三次、参数正文、条件、分级——40 s 读不完就等于"没建成就超时"。
#:
#: 它住在零 Qt 的这里：两个确认面一个在纯数据模型、一个在 Qt 层，后者从这里取，
#: 反向 import 会把 Qt 拖进判定层（`tests/test_architecture.py` 机器化断言）。
USER_CONFIRM_TIMEOUT_S = 120
SCHEDULE_CONFIRM_TIMEOUT_S = USER_CONFIRM_TIMEOUT_S
MAX_BUBBLES_PER_REPLAN = 1

MAX_TITLE_CHARS = 80
MAX_NOTIFY_TEXT_CHARS = 200
ACTION_HARNESS_MEMORY = policy.ACTION_HARNESS_MEMORY
MAX_CONDITION_TEXT_CHARS = 200
#: 角色 id 的长度上限（**不是** slot 编号：`character` 是配置里的角色 id 字符串，
#: 与聊天侧 `character_id` 同一命名空间，默认角色是 `catalog.DEFAULT_CHARACTER`）。
MAX_CHARACTER_ID_CHARS = 128
#: 后台目标 id 的形状。
#:
#: 生产里的目标 id 由 Rust `goals::rpc` 的 `create` 生成 `goal:<16 hex>`
#: （`crates/pet-harness/src/goals/rpc.rs:325`）——**带一个命名空间冒号**。进
#: `submissionId` 的不是它本身，而是 `crate::suffix()` 剥掉冒号前缀之后的尾巴
#: （`crates/pet-harness/src/lib.rs:1311`：`split_once(':')` 取右半），所以"只许
#: `[A-Za-z0-9._-]`"这条判据该压在**尾段**上。早先的写法把整串都压成无冒号形态，
#: 结果是每一个真实目标 id 在创建期都被拒（`schema_invalid`）——"创建面能过、到点才
#: 失败"的反面：压根建不出来。
MAX_GOAL_ID_CHARS = 64
_GOAL_ID_TAIL = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_GOAL_ID_RE = re.compile(rf"\A{_GOAL_ID_TAIL}\Z")
#: `命名空间:尾段`；冒号**至多一个**（否则 `submissionId` 就不再是"一个冒号两段"）。
_GOAL_ID_NAMESPACED_RE = re.compile(rf"\A[A-Za-z0-9][A-Za-z0-9._-]{{0,31}}:{_GOAL_ID_TAIL}\Z")

#: 动作参数里单个字符串的上限（`_validate_action` 用它拒超长参数；确认卡的清洗
#: 也以它为界，所以卡上的"原文究竟多长"只看这一个常量）。
MAX_ARG_CHARS = 4000
#: 确认卡上一个**正文参数**的显示上限。`memory_remember`（`text`）/ `fs_write`（`content`）
#: 的关键参数就是正文，用户在批准前必须看见要落盘的那句话，所以它不再被剔除；超过上限
#: 截断显示（不改变落盘内容）。控制字符先清掉，凭据由创建期的凭据闸挡在卡片之前。
CARD_PARAM_CHARS = 120
#: 运行态里 `last_end.detail`（终态具体原因码）的清洗上限。原因码是短标识符
#: （`tool_args_type` / 异常类型名 / `hard`），64 字足够；限长只是为了不让手改过的
#: 盘上文件把整份 state 撑大。
RUNTIME_DETAIL_CHARS = 64

#: 「系统会话」的常量 session_id（D11：不建对话线程、不进会话列表、不写聊天消息）。
SESSION_ID = "scheduler"

TASK_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1

STATE_ENABLED = "enabled"
STATE_PAUSED = "paused"
STATE_CANCELLED = "cancelled"
STATE_FINISHED = "finished"
TASK_STATES = (STATE_ENABLED, STATE_PAUSED, STATE_CANCELLED, STATE_FINISHED)

CONDITION_ALWAYS = "always"
CONDITION_STATUS_IN = "status_in"
CONDITION_OUTPUT_CONTAINS = "output_contains"
CONDITION_VALUE_THRESHOLD = "value_threshold"
CONDITION_TYPES = (
    CONDITION_ALWAYS,
    CONDITION_STATUS_IN,
    CONDITION_OUTPUT_CONTAINS,
    CONDITION_VALUE_THRESHOLD,
)
CATCHUP_VALUES = (policy.CATCHUP_ONCE_WITHIN_GRACE, policy.CATCHUP_NONE)

#: task 的字段全集（多字段 = `schema_invalid`：不许夹带私有字段）。
TASK_FIELDS = frozenset(
    {
        "v",
        "task_id",
        "title",
        "kind",
        "schedule",
        "action",
        "condition",
        "delivery",
        "catchup",
        "allow_absent_egress",
        "character",
        "created_at_utc",
        "created_from_turn",
        "state",
    }
)

#: draft 允许模型提交的字段（`task_id` 由可信端产生：模型给了也只是被忽略 + 记 anomaly）。
DRAFT_FIELDS = frozenset(
    {
        "title",
        "kind",
        "schedule",
        "action",
        "condition",
        "delivery",
        "catchup",
        "allow_absent_egress",
        "character",
    }
)

REJECT_SCHEMA_INVALID = "schema_invalid"
REJECT_LIMIT_EXCEEDED = "limit_exceeded"
REJECT_TIME_IN_PAST = "time_in_past"
REJECT_PERIOD_TOO_SHORT = "period_too_short"
REJECT_CONDITION_INVALID = "condition_invalid"
REJECT_UNKNOWN_RECIPE = "unknown_recipe"
REJECT_NO_SURFACE = "no_surface"
REJECT_DENIED_BY_USER = "denied_by_user"
REJECT_NOT_FOUND = "not_found"
REJECT_AMBIGUOUS_ID = "ambiguous_id"
REJECT_ORIGIN_FORBIDDEN = "origin_forbidden"
REJECT_STORE_BLOCKED = "store_blocked"
REJECT_DENIED_DISABLED = "denied_scheduler_disabled"
#: 记忆正文命中凭据形态（创建期）：任务定义本身明文落盘，所以必须在创建时就拦。
REJECT_MEMORY_CREDENTIAL = "memory_credential_rejected"
#: 写记忆只允许一次性计划（`at`/`after`）：周期重申会把条目 `source` 翻成 manual。
REJECT_MEMORY_ONESHOT_ONLY = "memory_oneshot_only"
#: 动作里的工具在定时任务的工具面上装配不到（`policy.UNMOUNTED_TOOLS`）。
#: 这类任务"创建能过、到点必失败"，用户白等一次——创建期直接拒。
REJECT_TOOL_NOT_MOUNTED = "tool_not_mounted"
#: 任务归属角色 ≠ 这一轮的受信身份（或根本拿不到受信身份）。
#: 归属决定"到点把记忆写进哪个角色的 `memory.json`"，所以它是**身份判据**不是普通参数：
#: 模型的声明一律不能覆盖运行环境给的身份（4.5.0 终审 A：助手能借这一条把记忆写进角色）。
REJECT_CHARACTER_MISMATCH = "character_mismatch"

#: 拒绝族全清单（§2.7.4；封闭集合，测试逐条钉住）。
REJECT_CODES = (
    REJECT_DENIED_DISABLED,
    REJECT_SCHEMA_INVALID,
    REJECT_LIMIT_EXCEEDED,
    REJECT_TIME_IN_PAST,
    REJECT_PERIOD_TOO_SHORT,
    REJECT_CONDITION_INVALID,
    REJECT_UNKNOWN_RECIPE,
    REJECT_NO_SURFACE,
    REJECT_DENIED_BY_USER,
    REJECT_NOT_FOUND,
    REJECT_AMBIGUOUS_ID,
    REJECT_ORIGIN_FORBIDDEN,
    REJECT_STORE_BLOCKED,
    REJECT_MEMORY_CREDENTIAL,
    REJECT_MEMORY_ONESHOT_ONLY,
    REJECT_TOOL_NOT_MOUNTED,
    REJECT_CHARACTER_MISMATCH,
)

_ABSOLUTE_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/)")

#: Windows 保留设备名：以这些名字建目录/写文件会失败或被重定向到设备。
#: 判据按**主干**比对（`CON.txt`、`com1` 同样命中），大小写不敏感，并且先做 NFKC
#: 归一——Windows 同样保留上标写法（`COM¹` / `LPT²`）与全角写法（`ＣＯＮ`），上标
#: `¹²³` 是 Unicode `No` 类别，落在下面那份禁字符类别表外面。
_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

#: Windows 文件名里非法的字符（`/ \ :` 由 `_safe_component` 挡，这里补其余几个）。
_ILLEGAL_NAME_CHARS = frozenset('<>"|?*')

#: 不允许出现在角色 id 里的 Unicode 类别：
#: `Cc` 控制符（含 DEL 0x7F）、`Cf` 格式符（U+200B 零宽空格 / U+202E 方向覆盖）、
#: `Cs` 代理项、`Co` 私用区、`Cn` 未分配。它们会让"看起来一样的两个 id"落到
#: 不同目录，或者让路径在 Windows 上不可建。
_FORBIDDEN_CHAR_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn")


def _is_reserved_device_name(name: str) -> bool:
    """`CON` / `CON.txt` / `com1` / `COM¹` 这类 Windows 设备名（扩展名不算数）。

    NFKC 归一之后比对：上标数字（`¹²³`）与全角字母会归到 ASCII 形态，于是 Windows
    真正会当设备名处理的那些写法一起被挡住——它们既不在 :data:`_FORBIDDEN_CHAR_CATEGORIES`
    里，`_safe_component` 也放行（`No` / `Lu` 类别都"正常"）。
    """
    stem = unicodedata.normalize("NFKC", str(name).split(".", 1)[0]).strip().upper()
    return stem in _RESERVED_DEVICE_NAMES


def clean_text(text, *, limit: int) -> str:
    """纯文本清洗 + 限长（同 v2 §1.7 纪律）：去控制字符/双向字符、压空白、截断。

    不做"看起来像命令就拒绝"这类启发式——这些文本只进数据区，不参与任何执行决策。
    """
    body = "" if text is None else str(text)
    out: list[str] = []
    for char in body:
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn"):
            continue
        out.append(char)
    return " ".join("".join(out).split())[: int(limit)]


def clean_title(text) -> str:
    """任务标题：清洗口径同 :func:`clean_text`，长度上限是 `MAX_TITLE_CHARS`。"""
    return clean_text(text, limit=MAX_TITLE_CHARS)


def valid_character_id(value) -> bool:
    """`character` 是不是一个可用的**角色 id**（单段目录名，长度 ≤ `MAX_CHARACTER_ID_CHARS`）。

    为什么是"角色 id"而不是数字 slot：任务到点要把记忆写进
    `<sessions>/<character_id>/memory.json`，而聊天侧的读取路径正是
    `SessionStore(config, instance_id).root / character_id / "memory.json"`
    （`pet/chat/widgets.py` 的 `ChatMemory(...)`）。两边必须是同一个字符串，
    否则写入成功、聊天窗口永远看不到那条记忆。

    校验规则复用**同一个路径组件判据** `pet/pack_download._safe_component`
    ——角色 id 被拼进安装路径时用的就是它（不许分隔符 / 盘符 / 上跳 / 点号 /
    控制字符 / 空）。这里只多两条：长度上限，以及"原样即规范"——传进来的必须是
    **最终落盘的那个字符串**（`build_task` 已经在调它之前做过去空白归一），
    免得 `"shenshen "` 与聊天侧的 `"shenshen"` 变成两个目录。

    **在它之上再加一层更严的 Windows 文件名判据**（不改 `_safe_component`：那个函数
    还服务于角色包安装，改动影响面不可控）。`_safe_component` 只拒
    `空 / . / .. / 分隔符 / 盘符 / ord<32`，下面这些它能放过去，而它们都会让
    "角色目录"这件事失真：

    - **保留设备名** `CON` / `PRN` / `AUX` / `NUL` / `COM1-9` / `LPT1-9`（含
      `CON.txt` 这种带扩展名的形态，以及 Windows 同样保留的上标写法 `COM¹` / `LPT²`
      与全角写法 `ＣＯＮ`）：建目录直接失败，任务到点永远写不进记忆；
    - **尾点 / 尾空格**：Windows 会把 `shenshen.` 别名成 `shenshen`，两个不同的 id
      落进同一个目录，记忆互相串；
    - **DEL（0x7F）与 Unicode 格式/控制字符**（U+200B 零宽空格、U+202E 方向覆盖、
      私用区/未分配码位）：看起来一模一样、实际不同的两个 id，路径也可能不可建；
    - **Windows 文件名非法字符** `<>"|?*`（`/` `\\` `:` 已由 `_safe_component` 挡）。
    """
    text = str(value or "")
    if not text or len(text) > MAX_CHARACTER_ID_CHARS:
        return False
    # 原样即规范：前后空白一出现就已经不是"最终落盘的那个字符串"了。
    if text != text.strip() or text.endswith("."):
        return False
    if _is_reserved_device_name(text) or _ILLEGAL_NAME_CHARS.intersection(text):
        return False
    if any(unicodedata.category(char) in _FORBIDDEN_CHAR_CATEGORIES for char in text):
        return False
    from ..pack_download import _safe_component  # 惰性：纯逻辑层不背网络的导入成本

    try:
        _safe_component(text, "character")
    except ValueError:
        return False
    return True


def _reject(code: str) -> tuple[None, str]:
    return None, code


def _validate_action(action) -> str | None:
    if not isinstance(action, dict):
        return REJECT_SCHEMA_INVALID
    cls = action.get("class")
    if cls == policy.ACTION_NOTIFY:
        if set(action) - {"class", "text"}:
            return REJECT_SCHEMA_INVALID
        text = action.get("text")
        if not isinstance(text, str) or not text.strip():
            return REJECT_SCHEMA_INVALID
        if len(text) > MAX_NOTIFY_TEXT_CHARS or any(
            unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in text
        ):
            return REJECT_SCHEMA_INVALID
        return None
    if cls == policy.ACTION_TOOL:
        if set(action) - {"class", "tool", "args"}:
            return REJECT_SCHEMA_INVALID
        tool = str(action.get("tool") or "")
        capability = policy.tool_capability(tool)
        if capability is None:
            return REJECT_SCHEMA_INVALID
        # 能力表收了、但工具面装配不到（屏幕工具需要 GUI 抓屏通道）：创建期就拒。
        # 这类任务"创建能过、到点必失败"，用户白等一次才发现。
        if not policy.tool_mounted(tool):
            return REJECT_TOOL_NOT_MOUNTED
        args = action.get("args", {})
        if not isinstance(args, dict):
            return REJECT_SCHEMA_INVALID
        if any(not isinstance(key, str) or not key for key in args):
            return REJECT_SCHEMA_INVALID
        if capability.keys and not set(capability.keys) <= set(args):
            return REJECT_SCHEMA_INVALID
        for value in args.values():
            if isinstance(value, str):
                if len(value) > MAX_ARG_CHARS:
                    return REJECT_SCHEMA_INVALID
                # 绝对路径一律拒：动作参数只能是工作区相对路径（v2 §2.6.6 同口径）。
                if _ABSOLUTE_PATH_RE.match(value.strip()):
                    return REJECT_SCHEMA_INVALID
                if ".." in value.replace("\\", "/").split("/"):
                    return REJECT_SCHEMA_INVALID
            elif isinstance(value, (int, float, bool)) or value is None:
                continue
            else:
                return REJECT_SCHEMA_INVALID
        # 禁止出现的东西（§2.1.1 末条）：自由命令/环境覆盖/工作目录覆盖。
        if set(args) & {"env", "cwd", "command", "cmd", "argv", "shell", "script"}:
            return REJECT_SCHEMA_INVALID
        return None
    if cls == policy.ACTION_GOAL:
        # 目标推进只带一个 goal_id。它**不**带标题、目标正文或任何自由文本：目标正文住在
        # harness 的 store 里，任务定义只记"该推进哪一个"（任务文件是明文落盘的）。
        if set(action) - {"class", "goal_id"}:
            return REJECT_SCHEMA_INVALID
        goal_id = action.get("goal_id")
        if not isinstance(goal_id, str) or not goal_id.strip():
            return REJECT_SCHEMA_INVALID
        # 形状在创建期就收：这个 id 会进 harness 的 `submission:goal-window-<id>-<key>`，
        # 而 Rust 侧拼的是 `crate::suffix(goal_id)`（剥掉第一个冒号之前的部分），所以允许
        # 一个命名空间前缀；**尾段**仍按 `submissionId` 的字符集卡死。
        # 放着不查的代价是"创建能过、到点必失败"（W18 记录过的非法状态：
        # `dedupKey.submissionId is not a namespaced id`）。
        if (
            len(goal_id) > MAX_GOAL_ID_CHARS
            or not (_GOAL_ID_RE.match(goal_id) or _GOAL_ID_NAMESPACED_RE.match(goal_id))
        ):
            return REJECT_SCHEMA_INVALID
        return None
    if cls == policy.ACTION_EXEC:
        if set(action) - {"class", "recipe_id", "params"}:
            return REJECT_SCHEMA_INVALID
        recipe_id = action.get("recipe_id")
        if not isinstance(recipe_id, str) or not recipe_id:
            return REJECT_SCHEMA_INVALID
        from ..agent_exec.recipes import RECIPES

        recipe = next((item for item in RECIPES if item.recipe_id == recipe_id), None)
        if recipe is None:
            return REJECT_UNKNOWN_RECIPE
        params = action.get("params", {})
        if not isinstance(params, dict):
            return REJECT_SCHEMA_INVALID
        specs = {spec.name: spec for spec in recipe.params}
        if set(params) - set(specs):
            return REJECT_SCHEMA_INVALID
        for name, spec in specs.items():
            if name not in params:
                if spec.required:
                    return REJECT_SCHEMA_INVALID
                continue
            value = params[name]
            if spec.kind == "int":
                if isinstance(value, bool) or not isinstance(value, int):
                    return REJECT_SCHEMA_INVALID
                if spec.minimum is not None and value < spec.minimum:
                    return REJECT_SCHEMA_INVALID
                if spec.maximum is not None and value > spec.maximum:
                    return REJECT_SCHEMA_INVALID
            elif spec.kind == "relpath":
                if not isinstance(value, str) or not value:
                    return REJECT_SCHEMA_INVALID
                if _ABSOLUTE_PATH_RE.match(value.strip()):
                    return REJECT_SCHEMA_INVALID
                if ".." in value.replace("\\", "/").split("/"):
                    return REJECT_SCHEMA_INVALID
            elif spec.kind == "enum":
                if not isinstance(value, str) or value not in spec.choices:
                    return REJECT_SCHEMA_INVALID
            else:
                return REJECT_SCHEMA_INVALID
        return None
    return REJECT_SCHEMA_INVALID


def _validate_condition(condition, action) -> str | None:
    if condition is None:
        return None
    if not isinstance(condition, dict):
        return REJECT_CONDITION_INVALID
    if set(condition) - {"type", "params"}:
        return REJECT_CONDITION_INVALID
    kind = condition.get("type", CONDITION_ALWAYS)
    params = condition.get("params", {})
    if kind not in CONDITION_TYPES:
        return REJECT_CONDITION_INVALID
    if not isinstance(params, dict):
        return REJECT_CONDITION_INVALID
    row = policy.action_row(action)
    if kind == CONDITION_ALWAYS:
        return None if not params else REJECT_CONDITION_INVALID
    if kind == CONDITION_STATUS_IN:
        if row not in (policy.ROW_TOOL_READ, policy.ROW_TOOL_WRITE, policy.ROW_EXEC):
            return REJECT_CONDITION_INVALID
        statuses = params.get("status")
        if not isinstance(statuses, (list, tuple)) or not statuses:
            return REJECT_CONDITION_INVALID
        if any(not isinstance(item, str) or not item for item in statuses):
            return REJECT_CONDITION_INVALID
        return None if set(params) <= {"status"} else REJECT_CONDITION_INVALID
    if kind == CONDITION_OUTPUT_CONTAINS:
        if row not in (policy.ROW_TOOL_READ, policy.ROW_TOOL_WRITE):
            return REJECT_CONDITION_INVALID
        text = params.get("text")
        if not isinstance(text, str) or not text:
            return REJECT_CONDITION_INVALID
        if len(text) > MAX_CONDITION_TEXT_CHARS:
            return REJECT_CONDITION_INVALID
        if not isinstance(params.get("case_sensitive", False), bool):
            return REJECT_CONDITION_INVALID
        return None if set(params) <= {"text", "case_sensitive"} else REJECT_CONDITION_INVALID
    # value_threshold
    if row not in (policy.ROW_TOOL_READ, policy.ROW_TOOL_WRITE, policy.ROW_EXEC):
        return REJECT_CONDITION_INVALID
    if params.get("field") not in ("exit_code", "float"):
        return REJECT_CONDITION_INVALID
    if params.get("op") not in (">", ">=", "<", "<="):
        return REJECT_CONDITION_INVALID
    value = params.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return REJECT_CONDITION_INVALID
    return None if set(params) <= {"field", "op", "value"} else REJECT_CONDITION_INVALID


def _validate_schedule(kind, schedule, now: datetime, tz) -> tuple[dict | None, str]:
    if not isinstance(schedule, dict):
        return None, REJECT_SCHEMA_INVALID
    if kind == timeline.KIND_AT:
        if set(schedule) - {"at_utc", "at_local"}:
            return None, REJECT_SCHEMA_INVALID
        planned = timeline.parse_iso_utc(schedule.get("at_utc"))
        if planned is None:
            return None, REJECT_SCHEMA_INVALID
        if planned < timeline.as_utc(now) + timedelta(seconds=MIN_LEAD_S):
            return None, REJECT_TIME_IN_PAST
        return {"at_utc": timeline.format_iso_utc(planned),
                "at_local": str(schedule.get("at_local") or "")[:64]}, ""
    if kind == timeline.KIND_AFTER:
        if set(schedule) - {"delay_s", "at_local"}:
            return None, REJECT_SCHEMA_INVALID
        delay = schedule.get("delay_s")
        if isinstance(delay, bool) or not isinstance(delay, int):
            return None, REJECT_SCHEMA_INVALID
        if delay < MIN_LEAD_S:
            return None, REJECT_TIME_IN_PAST
        planned = timeline.as_utc(now) + timedelta(seconds=delay)
        return {"at_utc": timeline.format_iso_utc(planned),
                "at_local": str(schedule.get("at_local") or "")[:64]}, ""
    if kind != timeline.KIND_EVERY:
        return None, REJECT_SCHEMA_INVALID
    if "period_s" in schedule:
        if set(schedule) - {"period_s"}:
            return None, REJECT_SCHEMA_INVALID
        period = schedule.get("period_s")
        if isinstance(period, bool) or not isinstance(period, int):
            return None, REJECT_SCHEMA_INVALID
        if period < MIN_PERIOD_S or period > MAX_PERIOD_S:
            return None, REJECT_PERIOD_TOO_SHORT
        return {"period_s": period, "anchor_utc": timeline.format_iso_utc(now)}, ""
    if "anchor_local_hhmm" not in schedule:
        return None, REJECT_SCHEMA_INVALID
    if set(schedule) - {"anchor_local_hhmm", "days"}:
        return None, REJECT_SCHEMA_INVALID
    if timeline.parse_hhmm(schedule.get("anchor_local_hhmm")) is None:
        return None, REJECT_SCHEMA_INVALID
    days = schedule.get("days", "daily")
    if days == "daily":
        cleaned_days = "daily"
    elif isinstance(days, (list, tuple)) and days:
        try:
            cleaned = sorted({int(item) for item in days})
        except (TypeError, ValueError):
            return None, REJECT_SCHEMA_INVALID
        if any(item < 1 or item > 7 for item in cleaned):
            return None, REJECT_SCHEMA_INVALID
        cleaned_days = cleaned
    else:
        return None, REJECT_SCHEMA_INVALID
    return {"anchor_local_hhmm": schedule["anchor_local_hhmm"], "days": cleaned_days}, ""


def _validate_delivery(delivery) -> tuple[dict, str]:
    if delivery is None:
        return {"channel": "bubble", "coalesce": True}, ""
    if not isinstance(delivery, dict) or set(delivery) - {"channel", "coalesce"}:
        return {}, REJECT_SCHEMA_INVALID
    channel = delivery.get("channel", "bubble")
    if channel not in ("bubble", "system_notify", "panel"):
        return {}, REJECT_SCHEMA_INVALID
    coalesce = delivery.get("coalesce", True)
    if not isinstance(coalesce, bool):
        return {}, REJECT_SCHEMA_INVALID
    return {"channel": channel, "coalesce": coalesce}, ""


def task_capacity_reject_code(existing, kind: str) -> str:
    active = [
        task for task in existing
        if isinstance(task, dict) and task.get("state") != STATE_CANCELLED
    ]
    if len(active) >= MAX_TASKS:
        return REJECT_LIMIT_EXCEEDED
    if kind == timeline.KIND_EVERY:
        if sum(task.get("kind") == timeline.KIND_EVERY for task in active) >= MAX_PERIODIC:
            return REJECT_LIMIT_EXCEEDED
    return ""


def build_task(
    draft,
    *,
    now: datetime,
    existing: "list[dict] | tuple[dict, ...]" = (),
    task_id: str | None = None,
    created_from_turn: str = "",
    tz=None,
    harness_memory: bool = False,
) -> tuple[dict | None, str]:
    """把模型提交的 draft 变成一条可落盘的 task；返回 `(task, code)`。

    `code == ""` 表示通过；否则是 §2.7.4 的拒绝族之一（**零落盘、零弹卡**）。
    `task_id` 由可信端产生（`uuid4().hex`），模型提交的同名字段被忽略——调用方据
    `draft` 里是否含 `task_id` 记一条 `scheduler_anomaly/id_ignored`。
    """
    tz = tz or timeline.local_zone()
    if not isinstance(draft, dict):
        return _reject(REJECT_SCHEMA_INVALID)
    if set(draft) - DRAFT_FIELDS - {"task_id"}:
        return _reject(REJECT_SCHEMA_INVALID)
    title = clean_title(draft.get("title"))
    if not title:
        return _reject(REJECT_SCHEMA_INVALID)
    kind = draft.get("kind")
    if kind not in timeline.KINDS:
        return _reject(REJECT_SCHEMA_INVALID)
    schedule, code = _validate_schedule(kind, draft.get("schedule"), now, tz)
    if code:
        return _reject(code)
    action = draft.get("action")
    if harness_memory:
        if kind == timeline.KIND_EVERY:
            return _reject(REJECT_MEMORY_ONESHOT_ONLY)
        text = action.get("text") if isinstance(action, dict) else None
        if (not isinstance(text, str) or not text
                or text != clean_text(text, limit=CARD_PARAM_CHARS)
                or action != {"class": ACTION_HARNESS_MEMORY, "scope": "workspace",
                              "kind": "fact", "text": text}):
            return _reject(REJECT_SCHEMA_INVALID)
    else:
        code = _validate_action(action)
        if code:
            return _reject(code)
    condition = draft.get("condition")
    code = _validate_condition(condition, action)
    if code:
        return _reject(code)
    # 写记忆只允许一次性计划（`at`/`after`）。周期重申会把条目的 `source` 翻成 manual
    # ——`ChatMemory.add` 的"用户又钉了一遍"语义会把一条模型条目升级成静态红线，
    # 而用户从没说过第二遍。这类计划模型不该提出来，所以给一个能行动的拒绝码。
    if kind == timeline.KIND_EVERY and policy.is_memory_write(action):
        return _reject(REJECT_MEMORY_ONESHOT_ONLY)
    delivery, code = _validate_delivery(draft.get("delivery"))
    if code:
        return _reject(code)
    allow_egress = draft.get("allow_absent_egress", False)
    if not isinstance(allow_egress, bool):
        return _reject(REJECT_SCHEMA_INVALID)
    if allow_egress and not policy.requires_egress_grant(action):
        return _reject(REJECT_SCHEMA_INVALID)
    character = str(draft.get("character") or "").strip()
    # `character` 是**角色 id**（与聊天侧 `character_id` 同一命名空间），不是数字 slot。
    # 缺失或非法一律拒：写进哪个角色的记忆必须由任务定义决定，装配层不猜一个默认值
    # ——旧实现默认 `"0"`，于是默认角色（`shenshen`）的窗口里创建「到点记一句话」，
    # 任务报成功，记忆却落在 `sessions/0/memory.json`，聊天窗口永远看不到。
    if not valid_character_id(character):
        return _reject(REJECT_SCHEMA_INVALID)
    if code := task_capacity_reject_code(existing, kind):
        return _reject(code)
    # catchup 由动作类决定（§2.4）：副作用类不接受用户覆盖成 once_within_grace。
    requested = draft.get("catchup")
    default = policy.catchup_default(action)
    if requested in (None, ""):
        catchup = default
    elif requested == default or (requested == policy.CATCHUP_NONE):
        catchup = default if default == policy.CATCHUP_NONE else requested
    else:
        return _reject(REJECT_SCHEMA_INVALID)
    task = {
        "v": TASK_SCHEMA_VERSION,
        "task_id": str(task_id or uuid.uuid4().hex),
        "title": title,
        "kind": kind,
        "schedule": schedule,
        "action": dict(action),
        "condition": dict(condition or {"type": CONDITION_ALWAYS, "params": {}}),
        "delivery": delivery,
        "catchup": catchup,
        "allow_absent_egress": bool(allow_egress),
        "character": character,
        "created_at_utc": timeline.format_iso_utc(now),
        "created_from_turn": str(created_from_turn or "")[:64],
        "state": STATE_ENABLED,
    }
    return task, ""


# ---------------------------------------------------------------- 运行态

def new_runtime() -> dict:
    return {
        "last_planned_utc": "",
        "fired": [],
        "deny_streak": 0,
        "fail_streak": 0,
        "paused_reason": "",
        "dispatched": [],
        "last_end": None,
        "waiting_return": "",
    }


def empty_state() -> dict:
    return {"version": STATE_SCHEMA_VERSION, "tasks": {}, "last_seen_wall": ""}


def clean_runtime(raw) -> dict:
    runtime = new_runtime()
    if not isinstance(raw, dict):
        return runtime
    waiting = raw.get("waiting_return")
    if isinstance(waiting, str) and timeline.parse_iso_utc(waiting) is not None:
        runtime["waiting_return"] = timeline.format_iso_utc(timeline.parse_iso_utc(waiting))
    last = raw.get("last_planned_utc")
    if isinstance(last, str) and timeline.parse_iso_utc(last) is not None:
        runtime["last_planned_utc"] = timeline.format_iso_utc(timeline.parse_iso_utc(last))
    fired = raw.get("fired")
    if isinstance(fired, list):
        keys = [str(item) for item in fired if isinstance(item, str) and item][-MAX_OCCURRENCE_RECORDS:]
        runtime["fired"] = keys
    for name in ("deny_streak", "fail_streak"):
        try:
            runtime[name] = max(0, int(raw.get(name, 0) or 0))
        except (TypeError, ValueError):
            runtime[name] = 0
    reason = raw.get("paused_reason")
    runtime["paused_reason"] = str(reason) if isinstance(reason, str) else ""
    dispatched = raw.get("dispatched")
    entries = []
    if isinstance(dispatched, list):
        for item in dispatched[:MAX_OCCURRENCE_RECORDS]:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            planned = item.get("planned_utc")
            if not isinstance(key, str) or not key:
                continue
            if not isinstance(planned, str) or timeline.parse_iso_utc(planned) is None:
                continue
            entries.append(
                {
                    "key": key,
                    "planned_utc": timeline.format_iso_utc(timeline.parse_iso_utc(planned)),
                    "kind": str(item.get("kind") or ""),
                    "request_id": str(item.get("request_id") or ""),
                }
            )
    runtime["dispatched"] = entries
    last_end = raw.get("last_end")
    if isinstance(last_end, dict) and isinstance(last_end.get("status"), str):
        runtime["last_end"] = {
            "status": str(last_end.get("status")),
            "code": str(last_end.get("code") or ""),
            "ts_wall": str(last_end.get("ts_wall") or ""),
            "planned_utc": str(last_end.get("planned_utc") or ""),
            # 第四轮复审：具体原因码随终态一起持久化，气泡错过/重启之后面板才有话可说。
            # 向后兼容：**老 state 没有这个键** → 空串（不炸、不补写历史）；非字符串值
            # （手改过的盘上文件）同样清洗成空串，限长只影响显示无关紧要的垃圾。
            "detail": clean_text(last_end.get("detail"), limit=RUNTIME_DETAIL_CHARS)
            if isinstance(last_end.get("detail"), str) else "",
        }
    return runtime


def clean_state(raw) -> dict | None:
    """解析态的清洗；结构不可辨认 → ``None``（= 损坏，按 §2.2.4 全部转 paused）。"""
    if not isinstance(raw, dict):
        return None
    tasks = raw.get("tasks")
    if not isinstance(tasks, dict):
        return None
    state = empty_state()
    queued = raw.get("receipt_outbox", {})
    if (not isinstance(queued, dict) or any(not isinstance(item, dict)
            or not isinstance(item.get("receipt"), dict)
            or not isinstance(item["receipt"].get("taskId"), str) for item in queued.values())):
        return None
    if queued:
        state["receipt_outbox"] = queued
    from .receipt_capacity import FULL, clean_full

    if raw.get("receipt_gap") is True:
        state["receipt_gap"] = True
    if full := clean_full(raw.get(FULL)):
        state[FULL] = full
    seen = raw.get("last_seen_wall")
    if isinstance(seen, str) and timeline.parse_iso_utc(seen) is not None:
        state["last_seen_wall"] = timeline.format_iso_utc(timeline.parse_iso_utc(seen))
    for task_id, runtime in tasks.items():
        name = str(task_id or "").strip()
        if not name:
            continue
        state["tasks"][name] = clean_runtime(runtime)
    return state


def task_runtime(state, task_id: str) -> dict:
    """取（必要时就地创建）某任务的运行态。"""
    tasks = state.setdefault("tasks", {})
    runtime = tasks.get(task_id)
    if not isinstance(runtime, dict):
        runtime = new_runtime()
        tasks[task_id] = runtime
    return runtime


def remember_fired(runtime: dict, key: str) -> None:
    """盖戳（环形 `MAX_OCCURRENCE_RECORDS`，表满淘汰最旧）。"""
    fired = runtime.setdefault("fired", [])
    if key in fired:
        return
    fired.append(key)
    overflow = len(fired) - MAX_OCCURRENCE_RECORDS
    if overflow > 0:
        del fired[:overflow]
