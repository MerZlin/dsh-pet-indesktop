# -*- coding: utf-8 -*-
"""K6B1 持久 Turn Journal：一个助手回合的**事实账本**与崩溃恢复的**唯一推导**。

**要解决的问题**：进程崩溃/异常退出后，重开助手会话只能看到"用户问了、助手没答"。
那一轮到底调过哪些工具、写过哪个文件、结果有没有落地——会话正文里没有，审计里只有
"执行过"的行，工作记录只是"最近几条结果"的抽样。用户于是只有两个坏选择：重跑一遍
（可能把写动作做第二次）或者当没发生过（可能留下半成品）。

本模块给一个回合一条**有界、版本化、原子替换**的事件流水，并从同一份流水推导出
"这一轮发生了什么、还缺什么、能怎么补救"。

七条硬约束（全部有测试钉住）：

1. **只记事实**：`turn_started` / `model_call` / `tool_call` / `steering` /
   `cancel_requested` / `generation_terminal` / `delivery_committed` /
   `recovery_prepared` / `recovery_action` 这些闭集事件，字段只有 id、闭集状态、
   原因码与计数。**不复制**用户正文、工具输出、Key、绝对路径，也不新开一份原文日志：
   会话仍是正文真源，审计仍是执行细节真源，本文件只回答"哪些动作发生了、哪些结果没回来"。
2. **一个有界文件**：`sessions[-<inst>]/assistant/journal/<session_id>/<turn_id>.json`。
   采用 **checkpoint + 最近事件尾部**：事件太多时把最早的事件折叠进精确的累计事实
   （完成/失败计数、未闭合调用、取消、补充、恢复动作），而不是直接丢掉。被折叠的
   事件数写进 `compacted_events`；**事实完整性**另由 `incomplete` / `omitted_*` 表达。
   未闭合的回合永不因保留策略被删。写入用临时文件 + `os.replace`，崩溃时读侧只会
   看到上一份完整文件，不会读到半截 JSON。
3. **单一 fold**：正常终态与重启恢复用**同一个** :func:`fold_events`。`completed`
   碰上未闭合/被裁掉且无法确认的调用一律拒绝假完成（:func:`derive_terminal`）。
4. **未知 = 结果未知**：`tool_call.started` 没有对应 `result` 的调用，以及超过清单
   容量、无法确认的调用，一律算"结果未知"，永不猜成功或失败，也永不无限等待。
5. **写入失败可观测、不阻断**：任何异常只记 `write_failures` 让调用方看得见
   （`healthy` / `recoverable`），对话照常继续；写不进去就**不宣称可恢复**。
6. **交付与生成分离**：`generation_terminal` 只表示 provider 生成结束；
   `delivery_committed` 只在回复与补充结算**持久成功**之后由 GUI 记录。两者之间崩溃
   必须恢复成"交付未确认"，不能把"生成完成"当成"这一轮已经交付"。
7. **隔离与零变化**：只有助手命名空间的会话有 journal；角色/实例/工作区各有身份，
   普通 AI/角色对话没有这个钩子时逐字节不变。

恢复动作采用 prepared/committed 两阶段：`recovery_prepared` 先落盘，只有新回合的
dispatch intent 与新 journal 的 `turn_started` 都落定之后才写 `recovery_action`
（提交）。同一把进程内锁内**重读磁盘**再比较，因此两个已加载的 writer 也只有
一个能消费旧卡。未提交的准备记录不消费卡片，失败可重试。

`pet/chat/providers.py` 不 import 本模块（核心 chat 不反向依赖助手层），两边靠
事件闭集与 `TurnJournal` 的公开方法对齐。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import uuid
import copy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .namespace import ASSISTANT_NAMESPACE
#: B2：终止原因码与 code 表的**唯一定义**（provider 侧共用；见 `OUTCOMES` 邻位的注释）。
from ..chat import terminal_reason as _terminal_reason
from ..chat.terminal_reason import (
    REASON_AWAITING_USER, REASON_FAILED, REASON_NORMAL_END,
    REASON_OUTPUT_TRUNCATED, REASON_PARTIAL_ARTIFACTS, REASON_PENDING_PLAN,
    REASON_PLANNER_DEGRADED, REASON_ROUNDS_EXHAUSTED, REASON_TIME_EXHAUSTED,
    REASON_TOOL_DENIED, REASON_TOOL_FAILED, REASON_USER_DENIED, REASON_USER_STOPPED,
)
#: 显式重导出（`X as X` 是 ruff 认的"这是给别人用的"写法）：读侧/测试要能
#: 从 `turn_journal` 直接拿到"哪些码是 provider 写的"与那份唯一优先级。
from ..chat.terminal_reason import (
    GENERATION_CODES as GENERATION_CODES,
    REASONS as REASONS,
    TERMINATION_ORDER as TERMINATION_ORDER,
)

log = logging.getLogger(__name__)

#: 当前文件格式版本。v1 仍可读（旧 journal 兼容：有 terminal 且无裁剪时按已交付处理，
#: 有裁剪/降级时按"证据不完整"处理，不猜成功）。
VERSION = 2
LEGACY_VERSION = 1

#: journal 目录名（与 `work/` / `plan/` 同级，同一命名空间）。
JOURNAL_DIR_NAME = "journal"

#: 回合级快照目录名（`pet/assistant/turn_rewind` 的落点；与 `journal/` 同级，
#: 但两者互不读写：快照是旁路，删掉不影响任何 journal 事实）。
REWIND_DIR_NAME = "rewind"

# ---------------------------------------------------------------- 事件闭集
EVENT_TURN_STARTED = "turn_started"
EVENT_MODEL_CALL = "model_call"
EVENT_TOOL_CALL = "tool_call"
EVENT_STEERING = "steering"
EVENT_CANCEL_REQUESTED = "cancel_requested"
EVENT_GENERATION_TERMINAL = "generation_terminal"
EVENT_DELIVERY_COMMITTED = "delivery_committed"
EVENT_TURN_TERMINAL = "turn_terminal"
EVENT_RECOVERY_PREPARED = "recovery_prepared"
EVENT_RECOVERY_ACTION = "recovery_action"
#: 写失败的自述标记：让**下一次启动**知道这份流水不完整（不能宣称可恢复）。
EVENT_DEGRADED = "journal_degraded"
EVENT_KINDS = frozenset({
    EVENT_TURN_STARTED, EVENT_MODEL_CALL, EVENT_TOOL_CALL, EVENT_STEERING,
    EVENT_CANCEL_REQUESTED, EVENT_GENERATION_TERMINAL, EVENT_DELIVERY_COMMITTED,
    EVENT_TURN_TERMINAL, EVENT_RECOVERY_PREPARED, EVENT_RECOVERY_ACTION,
    EVENT_DEGRADED,
})

PHASE_PLANNER = "planner"
PHASE_ANSWER = "answer"
PHASES = (PHASE_PLANNER, PHASE_ANSWER)

MODEL_STARTED = "started"
MODEL_COMPLETED = "completed"
MODEL_FAILED = "failed"
#: 真实提交点判负：这次请求**一个字节都没发**（与 `failed` 严格区分）。
MODEL_ABORTED = "aborted"
MODEL_STATES = frozenset({MODEL_STARTED, MODEL_COMPLETED, MODEL_FAILED, MODEL_ABORTED})

TOOL_STARTED = "started"
TOOL_RESULT = "result"
TOOL_PHASES = (TOOL_STARTED, TOOL_RESULT)

STEERING_OFFERED = "offered"
STEERING_INJECTED = "injected"
STEERING_PHASES = (STEERING_OFFERED, STEERING_INJECTED)

OUTCOME_COMPLETED = "completed"
OUTCOME_FAILED = "failed"
OUTCOME_STOPPED = "stopped"
OUTCOME_ABANDONED = "abandoned"
OUTCOMES = frozenset({OUTCOME_COMPLETED, OUTCOME_FAILED, OUTCOME_STOPPED, OUTCOME_ABANDONED})

ACTION_CONTINUE = "continue"
ACTION_RETRY = "retry"
ACTION_ABANDON = "abandon"
ACTIONS = frozenset({ACTION_CONTINUE, ACTION_RETRY, ACTION_ABANDON})

#: 读盘状态：missing 只用于 `load_turn` 返回 None；其余都要让用户看见。
READ_OK = "ok"
READ_LEGACY = "legacy"
READ_CORRUPT = "corrupt"
READ_UNSUPPORTED = "unsupported"
READ_OVERSIZE = "oversize"
READ_INCOMPLETE = "incomplete"
READ_DISPATCH = "dispatch"
READ_BAD_STATES = frozenset({READ_CORRUPT, READ_UNSUPPORTED, READ_OVERSIZE, READ_INCOMPLETE})

#: 原因码（稳定字符串：界面、测试、报告都按它检索）。
CODE_OPEN_CALL = "journal_open_call_unresolved"
CODE_DEGRADED = "journal_degraded"
CODE_EMPTY_ANSWER = "journal_empty_answer"
CODE_INCOMPLETE = "journal_evidence_incomplete"
CODE_GENERATION_MISSING = "journal_generation_missing"
CODE_READ_CORRUPT = "journal_read_corrupt"
CODE_READ_UNSUPPORTED = "journal_read_unsupported"
CODE_READ_OVERSIZE = "journal_read_oversize"
CODE_DELIVERY_WITHOUT_GENERATION = "journal_delivery_without_generation"
CODE_DISPATCH_ONLY = "journal_dispatch_only"

#: B2 终止原因码（`REASON_*`）：四值 `OUTCOMES` 说"结束了没有"，这些码说"**以什么
#: 方式**结束"。定义在 `pet.chat.terminal_reason`——provider 是这些事实的产生方，
#: 而核心 chat 按架构纪律不 import 助手层，两边必须共用同一份码表；本模块在顶部
#: import 进来并原样重导出，读侧因此仍可在 `OUTCOMES` / `CODE_*` 邻位取到它们。

# ---------------------------------------------------------------- 硬上限
#: 每回合保留的最近事件数（第一条 `turn_started` 始终保留，便于人眼看懂文件）。
MAX_EVENTS = 64
TAIL_EVENTS = 32
#: 单文件字节上限（checkpoint 固定大小 + 32 条事件约 10 KB，留足余量）。
MAX_FILE_BYTES = 32 * 1024
#: 每个会话保留多少个**已收口**回合（未收口的一个都不删）。
MAX_TURNS_KEPT = 20
#: 清理余量：攒够这么多个多余文件才清理一次（磁盘硬上限仍是 keep + slack）。
PRUNE_SLACK = 4
#: 同时跟踪的 tool call 数上限（给"未知调用清单"定界，防止畸形流水拖爆界面）。
MAX_TRACKED_CALLS = 24
#: 仍在进行中的调用身份上限：超过时不再假装知道精确数量，而是记 omitted_open。
#: 与展示清单同值，保证"24 调用上限"只有一处口径；超出部分按未知下限处理。
MAX_OPEN_CALLS = MAX_TRACKED_CALLS
MAX_STEERING_IDS = 16
MAX_MODEL_CALLS = 16
MAX_CALL_ID_CHARS = 96
MAX_TOOL_NAME_CHARS = 48
MAX_CODE_CHARS = 48
MAX_ID_CHARS = 64

#: 9A5a：`model_call` 的**可选**请求上下文（provider 标识/模型名/轮次/规模）。
#: 全部有界：超长或类型不符的字段整条丢弃，事件本身照留（旧事件没有这些键也照旧合法）。
MAX_PROVIDER_CHARS = 64
MAX_MODEL_CHARS = 64
MAX_ROUND_NO = 999
MAX_REQUEST_MESSAGES = 100000
MAX_REQUEST_CHARS = 10 ** 9
#: 绝不许落盘的敏感标记：命中即**整字段丢弃**（不截断成"看起来不像 Key"的残片）。
_SECRET_MARKERS = (
    "sk-", "bearer", "authorization", "api_key", "apikey", "api-key",
    "access_token", "access-key", "token=", "key=", "password", "secret",
)
#: 标签允许的字符集（比事件闭集多一个 `/`：模型名常见 `vendor/model`）。
_LABEL_SAFE_RE = re.compile(r"[^A-Za-z0-9_.:/\-]")
#: URL 的 scheme 前缀（`https://`、`my+proto://`…）：标签里一律先剥掉。
_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
#: provider 标签里"从这里往后属于路径/query/fragment"的分隔符。
_LABEL_STOP_CHARS = "/?#"
#: 索引/恢复扫描的每批上限。目录名枚举也有预算，不是"每次把全目录解析一遍"。
INDEX_SCAN_LIMIT = 512
RECOVERY_SCAN_LIMIT = 64
PRUNE_SCAN_LIMIT = 256

#: 补充持久存储（K6B1 P1-1）。正文是用户真打过的话，单独存放，不进 journal 事实。
MAX_SUPPLEMENT_ITEMS = 16
MAX_SUPPLEMENT_FILE_BYTES = 256 * 1024
MAX_SUPPLEMENT_ATTACHMENT_BYTES = 20 * 1024 * 1024

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")


def safe_dir_name(text) -> str:
    """id → **目录名**：把 `:` 换成 `~`，其余字符一个不动。

    为什么要这一步（H0-W76 缺陷 2）：本版的会话/回合 id 是 namespaced 形状
    （`session:6f42…` / `turn:9a1c…-5`），而**冒号在 Windows 文件名里非法**——
    `CreateFileW("…\\turn:9a1c…")` 会把它当成 NTFS 备用数据流分隔符，`mkdir` 直接
    失败。所以"校验能过"和"能当目录名"是两件事，必须分开：校验用白名单
    （:data:`_SESSION_ID_RE`），落盘用这一次可逆映射。

    安全论证：白名单只允许 `A-Za-z0-9_.:-`，所以正斜杠、反斜杠、控制字符、空白都
    不可能出现在输入里；整名等于 `.` 或 `..` 由 :func:`_valid_id` 拒绝。**长度上限仍是
    64**（这次只放宽字符集，不放宽长度）：两台引擎的 id 都远在这以内
    （`session:` + 24 hex = 32、`turn:` + 24 hex + `-n` ≈ 30），而"更长的名字"没有现实
    来源——把它放宽到几百字只会让路径长度预算在某个长配置目录下悄悄爆掉。
    `~` **不在**白名单里，因此它是这次映射独有的产物：`turn:a` → `turn~a`，而没有
    任何合法 id 本身能是 `turn~a`（`~` 不允许），映射不会与别的 id 撞名。
    `-`/`_`/`.` 全部原样保留，所以旧的 uuid-hex 目录名**逐字节不变**
    （`safe_dir_name("4ba2c0a5…") == "4ba2c0a5…"`），升级不会让历史快照失效。
    """
    return str(text or "").replace(":", "~")


def _valid_id(text) -> bool:
    """一个 id 形状是否合法：白名单 + 拒绝 `.` / `..`（后者是唯一的路径语义名）。"""
    value = str(text or "")
    if value in (".", ".."):
        return False
    return bool(_SESSION_ID_RE.match(value))


#: 事件里允许出现的字符串字符集：id / 工具名 / 原因码都只可能是这些字符。
_SAFE_TEXT_RE = re.compile(r"[^A-Za-z0-9_.:\-]")

#: 进程内读改写锁：同一进程里两个回合可能同时写各自的文件，但目录级保留策略
#: 会互相看到；跨进程不共享这把锁，而 `os.replace` 保证读侧永远看到完整文件。
_IO_LOCK = threading.Lock()
_SUPPLEMENT_LOCK = threading.Lock()

#: 恢复块标题（`prepare_turn` 会把它整段包进既有的【不可信内容】信封）。
RECOVERY_HEAD = "【上一回合未完成】"
RECOVERY_CARD_TITLE = "上次这一轮没做完"


# ---------------------------------------------------------------- 时间与清洗
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_text(value, limit: int) -> str:
    """闭集安全文本：只留下已知字符集，并截断到上限（绝不保留原文片段）。"""
    body = _SAFE_TEXT_RE.sub("", str(value or ""))
    return body[: int(limit)]


def _safe_id(value) -> str:
    return _safe_text(value, MAX_CALL_ID_CHARS)


def _operation_id(value) -> str:
    text = str(value or "")
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else ""


def _safe_count(value, limit: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(int(limit), number))


def _safe_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _label_text(value, limit: int) -> str:
    """标签正文：命中敏感标记或超长 → 丢弃（返回空串），否则只留标识字符。

    超长不是"截断成另一个标识"，而是"这本来就不是一个标识"，所以整字段丢掉。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if any(marker in text.lower() for marker in _SECRET_MARKERS):
        return ""
    body = _LABEL_SAFE_RE.sub("", text)
    if not body or len(body) > int(limit):
        return ""
    return body


def _provider_label(value, limit: int = MAX_PROVIDER_CHARS) -> str:
    """provider 的**非敏感标识**：给 URL 就只留主机名。

    scheme / 凭据 / 端口 / 路径 / query / fragment 全部丢掉——journal 里只该出现
    "卡在哪个服务"，绝不该出现端点全址或 Key。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    text = _SCHEME_PREFIX_RE.sub("", text)
    cut = len(text)
    for sep in _LABEL_STOP_CHARS:
        position = text.find(sep)
        if 0 <= position < cut:
            cut = position
    text = text[:cut]
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    label = text.split(":", 1)[0]
    return _label_text(label, limit)


def _model_label(value, limit: int = MAX_MODEL_CHARS) -> str:
    """模型名标签（允许 `vendor/model`）：同样丢弃 scheme、query、凭据与超长。

    给了 URL 就当 URL 处理（连路径一起丢）：模型名不会是"带 scheme 的地址"，而把
    URL 的第一段路径留在流水里没有任何价值。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    stripped = _SCHEME_PREFIX_RE.sub("", text)
    is_url = stripped != text
    text = stripped
    stops = ("?", "#", "/") if is_url else ("?", "#")
    cut = len(text)
    for sep in stops:
        position = text.find(sep)
        if 0 <= position < cut:
            cut = position
    text = text[:cut]
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    return _label_text(text, limit)


def _context_int(value, limit: int) -> int:
    """可选整数事实：bool/字符串/负数/超上限一律**不算事实**（返回 -1 = 丢弃）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return -1
    if value < 0 or value > int(limit):
        return -1
    return int(value)


def _model_context_fields(*, round_no=None, provider="", model="",
                          messages=None, chars=None) -> dict:
    """`model_call` 的可选请求上下文：只留有界、脱敏的事实。

    参数缺省（或不合格）时**一个键都不加**——所以不传新参数的调用点与 9A5a 之前
    逐字节相同，旧 journal 也照旧可读。
    """
    fields: dict = {}
    value = _context_int(round_no, MAX_ROUND_NO)
    if value >= 0:
        fields["round"] = value
    label = _provider_label(provider)
    if label:
        fields["provider"] = label
    label = _model_label(model)
    if label:
        fields["model"] = label
    value = _context_int(messages, MAX_REQUEST_MESSAGES)
    if value >= 0:
        fields["messages"] = value
    value = _context_int(chars, MAX_REQUEST_CHARS)
    if value >= 0:
        fields["chars"] = value
    return fields


def _valid_model_context(event) -> bool:
    """读侧校验：可选字段**缺失合法**；存在则必须是有界的类型（否则整条事件不可信）。"""
    for key, limit in (("round", MAX_ROUND_NO),
                       ("messages", MAX_REQUEST_MESSAGES),
                       ("chars", MAX_REQUEST_CHARS)):
        if key not in event:
            continue
        value = event.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        if value < 0 or value > limit:
            return False
    for key, limit in (("provider", MAX_PROVIDER_CHARS), ("model", MAX_MODEL_CHARS)):
        if key not in event:
            continue
        value = event.get(key)
        if not isinstance(value, str) or len(value) > limit:
            return False
    return True


# ---------------------------------------------------------------- 路径
def _sessions_root(config) -> Path:
    identity = str(getattr(config, "instance_id", "") or "").strip()
    suffix = f"-{identity}" if identity and identity != "slot-0" else ""
    return Path(str(getattr(config, "dir", ""))) / f"sessions{suffix}"


def _assistant_root(config) -> Path:
    return _sessions_root(config) / ASSISTANT_NAMESPACE


def journal_dir(config, session_id, *, character_id=ASSISTANT_NAMESPACE):
    """→ 该会话的 journal 目录；非助手命名空间 / 非法 id / 没有配置目录 → ``None``。

    ``session_id`` 是目录名的一部分：非法输入是调用错误，不是"换个位置写"。
    """
    if str(character_id or "") != ASSISTANT_NAMESPACE:
        return None
    if not str(getattr(config, "dir", "") or "").strip():
        return None
    text = str(session_id or "")
    if not _valid_id(text):
        return None
    return _assistant_root(config) / JOURNAL_DIR_NAME / safe_dir_name(text)


def journal_path(config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE):
    """→ 该回合的 journal 文件路径；任何身份/名字不合法都返回 ``None``。"""
    folder = journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    text = str(turn_id or "")
    if not _valid_id(text):
        return None
    return folder / f"{safe_dir_name(text)}.json"


def rewind_dir(config, session_id, turn_id=None, *,
               character_id=ASSISTANT_NAMESPACE):
    """→ 该会话（或该回合）的 rewind 快照目录；口径与 :func:`journal_dir` 完全一致。

    回合级快照（``pet/assistant/turn_rewind``）是 journal 的**旁路**：同一棵树、
    同一套实例/会话隔离与 id 校验，但**不写 journal 文件**——所以旧 journal 不需要
    迁移，快照删掉也不影响任何既有事实。目录布局：``<assistant_root>/rewind/
    <session_id>/<turn_id>/``（``journal/`` 的同一级）。
    """
    if str(character_id or "") != ASSISTANT_NAMESPACE:
        return None
    if not str(getattr(config, "dir", "") or "").strip():
        return None
    text = str(session_id or "")
    if not _valid_id(text):
        return None
    base = _assistant_root(config) / REWIND_DIR_NAME / safe_dir_name(text)
    if turn_id is None:
        return base
    name = str(turn_id or "")
    if not _valid_id(name):
        return None
    return base / safe_dir_name(name)


def _index_path(folder: Path) -> Path:
    return folder / ".index.json"


def _scan_cursor_path(folder: Path) -> Path:
    return folder / ".scan-cursor"


def _sidecar_path(path: Path) -> Path:
    return path.with_suffix(".recovery")


# ---------------------------------------------------------------- 折叠
@dataclass(frozen=True)
class TurnFold:
    """一个回合从事件折叠出来的**全部**事实（正常与恢复共用这一份）。

    只读派生：任何"这一轮算不算做完""还缺哪些结果"都从字段算，调用方不另写判据。
    """

    turn_id: str = ""
    session_id: str = ""
    started: bool = False
    #: 最后一次模型请求的阶段（`planner` / `answer`），空串 = 一个都没发
    phase: str = ""
    #: provider 生成终态（与交付分开）
    generation_terminal: str = ""
    generation_code: str = ""
    #: 交付终态（GUI 在回复/补充持久成功后确认）；空串 = 没有确认交付
    terminal: str = ""
    terminal_code: str = ""
    cancel_requested: bool = False
    stopped_by_user: bool = False
    #: 模型请求事实：((phase, state), …) 按发生顺序
    model_calls: tuple = ()
    #: 工具调用事实：({"call_id","invocation_id","provider_call_id","tool","state","ok","code"}, …)
    tool_calls: tuple = ()
    #: `started` 之后没有 `result` 的调用 id：结果**未知**
    open_calls: tuple = ()
    completed_tools: int = 0
    failed_tools: int = 0
    steering_offered: tuple = ()
    steering_injected: tuple = ()
    recovery_prepared: str = ""
    recovery_id: str = ""
    new_turn_id: str = ""
    recovery_action: str = ""
    #: 流水自述不完整（写入失败过）
    degraded: bool = False
    write_failures: int = 0
    #: 有事件/调用没有被精确记录，不能据此报成功或继续
    incomplete: bool = False
    coverage_incomplete: bool = False
    omitted_events: int = 0
    compacted_events: int = 0
    omitted_calls: int = 0
    omitted_open_calls: int = 0
    #: 读盘状态（ok/legacy/corrupt/unsupported/oversize/incomplete/dispatch）
    read_state: str = READ_OK
    read_code: str = ""
    delivery_committed: bool = False
    delivery_message_id: str = ""
    #: 记录里的工作区身份与当前不同（旧相对路径不得按新权限解释）
    workspace_changed: bool = False
    events: tuple = ()
    #: 9A5a：最近一次模型请求的**有界**上下文（-1/空串 = 没有这个事实，逐字段独立取最近一次有效值）
    request_round: int = -1
    request_provider: str = ""
    request_model: str = ""
    request_messages: int = -1
    request_chars: int = -1

    @property
    def has_request_context(self) -> bool:
        """有没有一条可说的请求上下文事实（没有时恢复话术一个字节都不加）。"""
        return bool(
            self.request_provider or self.request_model
            or self.request_round >= 0 or self.request_messages >= 0
            or self.request_chars >= 0)

    @property
    def unknown_tools(self) -> int:
        """结果未知的调用数（open_calls + 无法确认的 omitted_open 下限）。"""
        return len(self.open_calls) + max(0, int(self.omitted_open_calls or 0))

    @property
    def steering_pending(self) -> tuple:
        """提出过、但**没有**随任何请求发出的补充（恢复时必须说清"没生效"）。"""
        injected = set(self.steering_injected)
        return tuple(item for item in self.steering_offered if item not in injected)

    @property
    def open(self) -> bool:
        """没有确认交付（`delivery_committed` 缺席）。"""
        return not self.delivery_committed

    @property
    def needs_recovery(self) -> bool:
        """需要弹恢复卡：有开始、没有交付、也没有被处理过。"""
        if self.recovery_action:
            return False
        if self.read_state in READ_BAD_STATES:
            return True
        if not self.started:
            return False
        return not self.delivery_committed

    @property
    def can_continue(self) -> bool:
        """证据完整才允许「继续」；损坏/超限/裁剪到无法确认时只能重试或放弃。"""
        if self.read_state in READ_BAD_STATES:
            return False
        if self.degraded or self.incomplete:
            return False
        if self.omitted_open_calls:
            return False
        return True


def _valid_event(event) -> bool:
    if not isinstance(event, dict):
        return False
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in EVENT_KINDS:
        return False
    if kind == EVENT_MODEL_CALL:
        return (event.get("phase") in PHASES and event.get("state") in MODEL_STATES
                and _valid_model_context(event))
    if kind == EVENT_TOOL_CALL:
        return (event.get("phase") in TOOL_PHASES and isinstance(
            event.get("invocation_id") or event.get("call_id"), str)
            and ("operation_id" not in event or bool(_operation_id(event["operation_id"]))))
    if kind == EVENT_STEERING:
        return event.get("phase") in STEERING_PHASES and isinstance(
            event.get("message_id"), str)
    if kind in (EVENT_GENERATION_TERMINAL, EVENT_TURN_TERMINAL):
        return event.get("outcome") in OUTCOMES
    if kind == EVENT_RECOVERY_ACTION:
        return event.get("action") in ACTIONS
    if kind == EVENT_RECOVERY_PREPARED:
        return event.get("action") in ACTIONS
    return True


@dataclass
class _Facts:
    """fold 的可变工作集：checkpoint 与尾部事件都折进它。"""

    turn_id: str = ""
    session_id: str = ""
    started: bool = False
    phase: str = ""
    generation_terminal: str = ""
    generation_code: str = ""
    terminal: str = ""
    terminal_code: str = ""
    cancel_requested: bool = False
    model_calls: list = field(default_factory=list)
    calls: dict = field(default_factory=dict)
    order: list = field(default_factory=list)
    open_calls: dict = field(default_factory=dict)
    completed_tools: int = 0
    failed_tools: int = 0
    steering_offered: list = field(default_factory=list)
    steering_injected: list = field(default_factory=list)
    recovery_prepared: str = ""
    recovery_id: str = ""
    new_turn_id: str = ""
    recovery_action: str = ""
    degraded: bool = False
    write_failures: int = 0
    incomplete: bool = False
    omitted_events: int = 0
    compacted_events: int = 0
    omitted_calls: int = 0
    omitted_open_calls: int = 0
    delivery_committed: bool = False
    delivery_message_id: str = ""
    read_state: str = READ_OK
    read_code: str = ""
    legacy: bool = False
    request_round: int = -1
    request_provider: str = ""
    request_model: str = ""
    request_messages: int = -1
    request_chars: int = -1
    kept: list = field(default_factory=list)


def _append_unique(bucket: list, value: str, limit: int) -> None:
    if value and value not in bucket:
        if len(bucket) < limit:
            bucket.append(value)
        else:
            # 清单容量满了：事实仍在（injected 集合/offered 差集），只是不再列出 ID。
            pass


def _apply_model_context(facts: _Facts, event) -> None:
    """把一条 `model_call` 的请求上下文折进 facts。

    每个字段**独立**取最近一次有效值：后一条事件没带这个字段时，前一条的事实不能
    凭空消失（恢复卡说的是"最后一次知道的"，不是"最后一条事件的"）。
    """
    value = _context_int(event.get("round"), MAX_ROUND_NO)
    if value >= 0:
        facts.request_round = value
    label = _provider_label(event.get("provider"))
    if label:
        facts.request_provider = label
    label = _model_label(event.get("model"))
    if label:
        facts.request_model = label
    value = _context_int(event.get("messages"), MAX_REQUEST_MESSAGES)
    if value >= 0:
        facts.request_messages = value
    value = _context_int(event.get("chars"), MAX_REQUEST_CHARS)
    if value >= 0:
        facts.request_chars = value


def _apply_event(facts: _Facts, event) -> bool:
    """把一条**已经验证过**的事件折进 `facts`。"""
    if not _valid_event(event):
        return False
    facts.kept.append(dict(event))
    kind = event["kind"]
    if kind == EVENT_TURN_STARTED:
        facts.started = True
    elif kind == EVENT_MODEL_CALL:
        facts.phase = str(event["phase"])
        if len(facts.model_calls) < MAX_MODEL_CALLS:
            facts.model_calls.append((facts.phase, str(event["state"])))
        _apply_model_context(facts, event)
    elif kind == EVENT_TOOL_CALL:
        invocation = str(event.get("invocation_id") or event.get("call_id") or "")
        if not invocation:
            return False
        provider_id = _safe_text(event.get("provider_call_id"), MAX_CALL_ID_CHARS)
        if not provider_id and not event.get("invocation_id"):
            provider_id = str(event.get("call_id") or "")
        tool = _safe_text(event.get("tool"), MAX_TOOL_NAME_CHARS)
        phase = event.get("phase")
        if phase == TOOL_STARTED:
            entry = facts.calls.get(invocation)
            if entry is None:
                if len(facts.order) >= MAX_TRACKED_CALLS:
                    facts.omitted_calls += 1
                else:
                    entry = {
                        "call_id": invocation,
                        "invocation_id": invocation,
                        "provider_call_id": provider_id,
                        "tool": tool,
                        "operation_id": _operation_id(event.get("operation_id")),
                        "state": TOOL_STARTED,
                        "ok": False,
                        "code": "",
                    }
                    facts.calls[invocation] = entry
                    facts.order.append(invocation)
                if len(facts.open_calls) >= MAX_OPEN_CALLS:
                    facts.omitted_open_calls += 1
                    facts.incomplete = True
                else:
                    facts.open_calls[invocation] = {
                        "call_id": invocation,
                        "invocation_id": invocation,
                        "provider_call_id": provider_id,
                        "tool": tool,
                        "operation_id": _operation_id(event.get("operation_id")),
                    }
            else:
                if tool:
                    entry["tool"] = tool
                if provider_id:
                    entry["provider_call_id"] = provider_id
        elif phase == TOOL_RESULT:
            open_entry = facts.open_calls.pop(invocation, None)
            operation = _operation_id(event.get("operation_id"))
            if open_entry is not None:
                # 即使展示清单已超过 24 条，也要用配对 started 校验操作身份。
                if operation != open_entry.get("operation_id", ""):
                    facts.incomplete = True
                if event.get("ok"):
                    facts.completed_tools += 1
                else:
                    facts.failed_tools += 1
            else:
                # result 没有配对 started：这是一条真实结果，仍然计数，但不假装
                # 知道它的调用身份；同时标记"证据不完整"，禁止据此报成功。
                if event.get("ok"):
                    facts.completed_tools += 1
                else:
                    facts.failed_tools += 1
                facts.incomplete = True
            entry = facts.calls.get(invocation)
            if entry is not None:
                operation = _operation_id(event.get("operation_id"))
                if operation != entry.get("operation_id", ""):
                    facts.incomplete = True
                entry["state"] = TOOL_RESULT
                entry["ok"] = bool(event.get("ok"))
                entry["code"] = _safe_text(event.get("code"), MAX_CODE_CHARS)
    elif kind == EVENT_STEERING:
        message_id = str(event["message_id"])
        bucket = facts.steering_offered if event["phase"] == STEERING_OFFERED else (
            facts.steering_injected)
        _append_unique(bucket, message_id, MAX_STEERING_IDS)
    elif kind == EVENT_CANCEL_REQUESTED:
        facts.cancel_requested = True
    elif kind == EVENT_GENERATION_TERMINAL:
        facts.generation_terminal = str(event["outcome"])
        facts.generation_code = _safe_text(event.get("code"), MAX_CODE_CHARS)
    elif kind == EVENT_DELIVERY_COMMITTED:
        facts.delivery_committed = True
        facts.delivery_message_id = _safe_text(
            event.get("message_id"), MAX_ID_CHARS)
    elif kind == EVENT_TURN_TERMINAL:
        facts.terminal = str(event["outcome"])
        facts.terminal_code = _safe_text(event.get("code"), MAX_CODE_CHARS)
        # v1 兼容：旧 terminal 同时代表交付；新格式只把它当交付终态。
        if facts.read_state == READ_LEGACY:
            facts.delivery_committed = True
            if not facts.generation_terminal:
                facts.generation_terminal = facts.terminal
    elif kind == EVENT_RECOVERY_PREPARED:
        facts.recovery_prepared = str(event["action"])
        facts.recovery_id = _safe_text(event.get("recovery_id"), MAX_ID_CHARS)
        facts.new_turn_id = _safe_text(event.get("new_turn_id"), MAX_ID_CHARS)
    elif kind == EVENT_RECOVERY_ACTION:
        facts.recovery_action = str(event["action"])
        facts.recovery_id = _safe_text(event.get("recovery_id"), MAX_ID_CHARS)
        facts.new_turn_id = _safe_text(event.get("new_turn_id"), MAX_ID_CHARS)
    elif kind == EVENT_DEGRADED:
        facts.degraded = True
        facts.write_failures = max(
            facts.write_failures,
            _safe_count(event.get("write_failures"), 100000))
    return True


def _facts_to_fold(facts: _Facts) -> TurnFold:
    open_calls = tuple(facts.open_calls)
    # 注入过的一定也算"提出过"：事件可能分两次到（offer 在面板、commit 在生成线程），
    # 少一条 offered 不该让"这条补充生效过"变成不可见。
    offered = list(facts.steering_offered)
    for message_id in facts.steering_injected:
        if message_id not in offered:
            offered.append(message_id)
    degraded = bool(facts.degraded or facts.write_failures)
    incomplete = bool(facts.incomplete or facts.omitted_open_calls)
    coverage_incomplete = bool(
        incomplete or degraded or facts.read_state in READ_BAD_STATES
        or (facts.read_state == READ_LEGACY and facts.omitted_events))
    stopped = bool(facts.cancel_requested and facts.terminal in ("", OUTCOME_STOPPED))
    return TurnFold(
        turn_id=facts.turn_id,
        session_id=facts.session_id,
        started=facts.started,
        phase=facts.phase,
        generation_terminal=facts.generation_terminal,
        generation_code=facts.generation_code,
        terminal=facts.terminal,
        terminal_code=facts.terminal_code,
        cancel_requested=facts.cancel_requested,
        stopped_by_user=stopped,
        model_calls=tuple(facts.model_calls),
        tool_calls=tuple([facts.calls[i] for i in facts.order]),
        open_calls=open_calls,
        completed_tools=facts.completed_tools,
        failed_tools=facts.failed_tools,
        steering_offered=tuple(offered),
        steering_injected=tuple(facts.steering_injected),
        recovery_prepared=facts.recovery_prepared,
        recovery_id=facts.recovery_id,
        new_turn_id=facts.new_turn_id,
        recovery_action=facts.recovery_action,
        degraded=degraded,
        write_failures=max(facts.write_failures, 1 if degraded else 0),
        incomplete=incomplete,
        coverage_incomplete=coverage_incomplete,
        omitted_events=facts.omitted_events,
        compacted_events=facts.compacted_events,
        omitted_calls=facts.omitted_calls,
        omitted_open_calls=facts.omitted_open_calls,
        read_state=facts.read_state,
        read_code=facts.read_code,
        delivery_committed=facts.delivery_committed,
        delivery_message_id=facts.delivery_message_id,
        workspace_changed=False,
        events=tuple(facts.kept),
        request_round=facts.request_round,
        request_provider=facts.request_provider,
        request_model=facts.request_model,
        request_messages=facts.request_messages,
        request_chars=facts.request_chars,
    )


def fold_events(events, *, turn_id="", session_id="", workspace_id="",
                workspace_now="", read_state=READ_OK, read_code="",
                omitted_events=0, compacted_events=0, write_failures=0,
                legacy=False) -> TurnFold:
    """把一串事件折成 :class:`TurnFold`；畸形事件逐条丢弃，绝不抛给对话。

    ``workspace_id`` 是流水里记下的身份，``workspace_now`` 是当前身份：两者都非空
    且不同 → `workspace_changed`（旧相对路径不得按新权限解释）。
    """
    facts = _Facts(
        turn_id=str(turn_id or ""), session_id=str(session_id or ""),
        read_state=read_state, read_code=read_code,
        omitted_events=max(0, int(omitted_events or 0)),
        compacted_events=max(0, int(compacted_events or 0)),
        write_failures=max(0, int(write_failures or 0)),
        legacy=bool(legacy),
    )
    for event in events or ():
        _apply_event(facts, event)
    folded = _facts_to_fold(facts)
    stored_workspace = str(workspace_id or "")
    now_workspace = str(workspace_now or "")
    changed = bool(stored_workspace and now_workspace and stored_workspace != now_workspace)
    if changed:
        folded = _replace_fold(folded, workspace_changed=True)
    return folded


def _replace_fold(folded: TurnFold, **changes) -> TurnFold:
    data = dict(folded.__dict__)
    data.update(changes)
    return TurnFold(**data)


def _with_degraded(folded: TurnFold, write_failures: int) -> TurnFold:
    return _replace_fold(
        folded, degraded=True,
        write_failures=max(int(write_failures or 0), folded.write_failures),
        coverage_incomplete=True)


def derive_terminal(folded, requested) -> tuple:
    """→ ``(终态, 原因码)``：**正常收口与恢复共用的唯一结算**。

    规则：
    * 未闭合/无法确认的 tool call 存在时，`completed` 是假完成 → 判 `failed`；
    * 证据损坏/超限/不完整时，`completed` 同样拒绝；
    * 其它情况照调用方的判定走，不偷偷改写（停止就是停止，失败就是失败）。
    """
    value = str(requested or "")
    if value not in OUTCOMES:
        return OUTCOME_FAILED, "journal_invalid_outcome"
    if value == OUTCOME_COMPLETED:
        if folded is None:
            return OUTCOME_FAILED, CODE_GENERATION_MISSING
        if folded.coverage_incomplete or folded.incomplete:
            return OUTCOME_FAILED, CODE_INCOMPLETE
        if folded.open_calls or folded.omitted_open_calls:
            return OUTCOME_FAILED, CODE_OPEN_CALL
    return value, ""


def derive_delivery(folded, requested) -> tuple:
    """交付结算：生成终态优先，GUI 的请求只能让结果更 conservative，不能把失败改成功。"""
    value = str(requested or "")
    if folded is None:
        resolved, code = derive_terminal(None, value)
        return resolved, code or CODE_GENERATION_MISSING
    if value not in OUTCOMES:
        return OUTCOME_FAILED, "journal_invalid_outcome"
    generation = str(folded.generation_terminal or "")
    if value == OUTCOME_COMPLETED:
        if generation and generation != OUTCOME_COMPLETED:
            return generation, folded.generation_code or "journal_generation_not_completed"
        if not generation:
            return OUTCOME_FAILED, CODE_GENERATION_MISSING
        return derive_terminal(folded, OUTCOME_COMPLETED)
    if generation == OUTCOME_COMPLETED and value in (OUTCOME_FAILED, OUTCOME_STOPPED):
        # GUI 在持久化/交付阶段判了失败或停止：以用户可见结果为准。
        return value, ""
    if generation and generation != OUTCOME_COMPLETED and value == OUTCOME_COMPLETED:
        return generation, folded.generation_code
    return value, ""


def unresolved_tool_failures(folded) -> tuple:
    """→ ``({身份: 原因码}, 判据码)``：**没被洗白的工具失败**（助手终态与 headless 共用）。

    身份是 ``(工具名, 操作摘要)``：只有同一身份的后续明确成功才算"复测通过"，同工具不同
    路径、或者旧记录里没有 64 位操作摘要的那种"成功"，一律**不许**洗白（`CODE_INCOMPLETE`）。
    累计的 ``failed_tools`` 不因为洗白而变小——审计数记的是"发生过"，判据问的是"还悬着"。

    ``({}, "")`` 表示工具侧干净。同一条判据同时喂两个面：助手任务终态
    （`terminal_report.TurnSettle`）与 headless 退出码（`agent_headless._turn_status`）——
    同一轮不可能一个说做成、一个说没做成。
    """
    unresolved: dict = {}
    failed_tools = 0
    if int(getattr(folded, "omitted_calls", 0) or 0) and int(
            getattr(folded, "failed_tools", 0) or 0):
        return unresolved, CODE_INCOMPLETE
    for call in getattr(folded, "tool_calls", ()) or ():
        tool = str(call.get("tool") or "")
        operation = str(call.get("operation_id") or "")
        if not tool or call.get("state") != TOOL_RESULT:
            return unresolved, CODE_OPEN_CALL
        identity = (tool, operation)
        if call.get("ok") is True:
            if operation:
                unresolved.pop(identity, None)
        else:
            failed_tools += 1
            unresolved[identity] = str(call.get("code") or "tool_failed")
            if not re.fullmatch(r"[0-9a-f]{64}", operation):
                # 旧记录没有操作摘要：这条失败**永远**无法被同身份的成功洗白。
                # 仍然登记进 unresolved（措辞要数得出来），但判据码说明证据不足。
                return unresolved, CODE_INCOMPLETE
    if failed_tools != int(getattr(folded, "failed_tools", 0) or 0):
        return unresolved, CODE_INCOMPLETE
    if unresolved:
        return unresolved, next(iter(unresolved.values()))
    return unresolved, ""


def derive_termination(folded, requested, *, pending_supplements=None) -> tuple:
    """→ ``(终止原因码, 四值终态)``：这一轮**以什么方式**结束。

    与 :func:`derive_terminal` 的分工写在两边都不许混：那里判"能不能说 completed"
    （证据完整性），这里判"用哪一句用户可见的话说它结束了"（`REASON_*` 归类）。
    四值终态因此**不被本函数改写**——它只在 `derive_terminal` 的结论上加一个标签。

    ``pending_supplements`` 是"提出了但没随任何请求发出去的补充条数"。面板知道队列
    的确切结算结果，传它；不传时按流水自己的 `steering_pending` 算，两种来源给出同
    一个结论。

    没有事实可看时（``folded is None``：假 service、旧路径、读不到的流水）只能说
    "生成已经结完"——不猜降级，也不猜失败。旧 journal 记录里没有 `REASON_*` 码，
    因此走同一条兜底（一律按"只知道是 completed"显示）。
    """
    value = str(requested or "")
    if value not in OUTCOMES:
        return REASON_FAILED, OUTCOME_FAILED
    if folded is None:
        return (
            REASON_NORMAL_END if value == OUTCOME_COMPLETED else REASON_FAILED), value
    outcome, _code = derive_terminal(folded, value)
    # provider 能写下的码只有一个（生成侧事实）。历史记录里这个字段还可能是
    # `journal_*` 一类的读侧码——只认"真的可能被写下来的那几种"，其它一律当没有。
    written = str(folded.generation_code or "")
    if written and not _terminal_reason.is_generation_code(written):
        written = ""
    # 超时/拒绝两档只看**还悬着**的调用：同一 (工具, 操作摘要) 后来明确成功过一次，
    # 那条旧事实就不再是"这一轮没做成"的理由（与 headless 退出码同一份判据）。
    # 真阶段预算耗尽另有一条独立入口：生成侧写下的 `generation_code`（下面那个分支），
    # 它不看工具历史。
    open_codes = list(unresolved_tool_failures(folded)[0].values())
    denied_by_user = sum(
        1 for code in open_codes if code in _terminal_reason.USER_DENIED_CODES)
    denied_by_gate = sum(
        1 for code in open_codes if code in _terminal_reason.TOOL_DENIED_CODES)
    timed_out = any(code in _terminal_reason.TIME_CODES for code in open_codes)
    pending = (len(folded.steering_pending) if pending_supplements is None
               else max(0, int(pending_supplements or 0)))
    # 顺序即 `TERMINATION_ORDER`：provider 侧 `pick()` 用的就是这同一条。
    if folded.stopped_by_user:
        return REASON_USER_STOPPED, outcome
    if written == REASON_OUTPUT_TRUNCATED:
        return REASON_OUTPUT_TRUNCATED, outcome
    if written == REASON_ROUNDS_EXHAUSTED:
        return REASON_ROUNDS_EXHAUSTED, outcome
    if written == REASON_TIME_EXHAUSTED or timed_out:
        return REASON_TIME_EXHAUSTED, outcome
    if written == REASON_PLANNER_DEGRADED:
        return REASON_PLANNER_DEGRADED, outcome
    if denied_by_user:
        return REASON_USER_DENIED, outcome
    if denied_by_gate:
        return REASON_TOOL_DENIED, outcome
    if folded.completed_tools and folded.failed_tools:
        return REASON_PARTIAL_ARTIFACTS, outcome
    if folded.failed_tools:
        return REASON_TOOL_FAILED, outcome
    if pending:
        return REASON_AWAITING_USER, outcome
    if (folded.unknown_tools or folded.workspace_changed
            or outcome in (OUTCOME_STOPPED, OUTCOME_ABANDONED)):
        # 没有收口：结果未知的调用、工作区身份变过、非用户按下的中断。
        return REASON_PENDING_PLAN, outcome
    if outcome == OUTCOME_FAILED:
        return REASON_FAILED, outcome
    return REASON_NORMAL_END, outcome


# ---------------------------------------------------------------- checkpoint
def _empty_checkpoint(session_id, turn_id, workspace_id="") -> dict:
    return {
        "started": False,
        "phase": "",
        "generation_terminal": "",
        "generation_code": "",
        "terminal": "",
        "terminal_code": "",
        "cancel_requested": False,
        "model_calls": [],
        "tool_calls": [],
        "open_calls": [],
        "completed_tools": 0,
        "failed_tools": 0,
        "steering_offered": [],
        "steering_injected": [],
        "recovery_prepared": "",
        "recovery_id": "",
        "new_turn_id": "",
        "recovery_action": "",
        "degraded": False,
        "write_failures": 0,
        "incomplete": False,
        "omitted_events": 0,
        "compacted_events": 0,
        "omitted_calls": 0,
        "omitted_open_calls": 0,
        "delivery_committed": False,
        "delivery_message_id": "",
        "workspace_id": str(workspace_id or ""),
        # 9A5a：请求上下文（旧 checkpoint 没有这些键 → 读侧默认"没有这个事实"）
        "request_round": -1,
        "request_provider": "",
        "request_model": "",
        "request_messages": -1,
        "request_chars": -1,
    }


def _facts_from_checkpoint(checkpoint, session_id, turn_id, workspace_id="") -> _Facts:
    data = checkpoint if isinstance(checkpoint, dict) else {}
    facts = _Facts(
        turn_id=str(turn_id or ""),
        session_id=str(session_id or ""),
        started=bool(data.get("started")),
        phase=_safe_text(data.get("phase"), 16),
        generation_terminal=_safe_text(data.get("generation_terminal"), 16),
        generation_code=_safe_text(data.get("generation_code"), MAX_CODE_CHARS),
        terminal=_safe_text(data.get("terminal"), 16),
        terminal_code=_safe_text(data.get("terminal_code"), MAX_CODE_CHARS),
        cancel_requested=bool(data.get("cancel_requested")),
        model_calls=[(str(p), str(s)) for p, s in (data.get("model_calls") or [])
                     if p in PHASES and s in MODEL_STATES][:MAX_MODEL_CALLS],
        completed_tools=_safe_count(data.get("completed_tools"), 10**9),
        failed_tools=_safe_count(data.get("failed_tools"), 10**9),
        steering_offered=[str(item) for item in (data.get("steering_offered") or [])
                          if isinstance(item, str)][:MAX_STEERING_IDS],
        steering_injected=[str(item) for item in (data.get("steering_injected") or [])
                           if isinstance(item, str)][:MAX_STEERING_IDS],
        recovery_prepared=_safe_text(data.get("recovery_prepared"), 16),
        recovery_id=_safe_text(data.get("recovery_id"), MAX_ID_CHARS),
        new_turn_id=_safe_text(data.get("new_turn_id"), MAX_ID_CHARS),
        recovery_action=_safe_text(data.get("recovery_action"), 16),
        degraded=bool(data.get("degraded")),
        write_failures=_safe_count(data.get("write_failures"), 100000),
        incomplete=bool(data.get("incomplete")),
        omitted_events=_safe_count(data.get("omitted_events"), 10**9),
        compacted_events=_safe_count(data.get("compacted_events"), 10**9),
        omitted_calls=_safe_count(data.get("omitted_calls"), 10**9),
        omitted_open_calls=_safe_count(data.get("omitted_open_calls"), 10**9),
        delivery_committed=bool(data.get("delivery_committed")),
        delivery_message_id=_safe_text(data.get("delivery_message_id"), MAX_ID_CHARS),
        request_round=_context_int(data.get("request_round"), MAX_ROUND_NO),
        request_provider=_provider_label(data.get("request_provider")),
        request_model=_model_label(data.get("request_model")),
        request_messages=_context_int(data.get("request_messages"), MAX_REQUEST_MESSAGES),
        request_chars=_context_int(data.get("request_chars"), MAX_REQUEST_CHARS),
    )
    # 未闭合调用必须一起回来：它们不是"清单"，而是"结果未知"的事实。
    raw_open = data.get("open_calls") or []
    if isinstance(raw_open, list):
        for entry in raw_open[:MAX_OPEN_CALLS]:
            if not isinstance(entry, dict):
                continue
            invocation = _safe_id(entry.get("invocation_id") or entry.get("call_id"))
            if not invocation:
                continue
            record = {
                "call_id": invocation,
                "invocation_id": invocation,
                "provider_call_id": _safe_text(entry.get("provider_call_id"), MAX_CALL_ID_CHARS),
                "tool": _safe_text(entry.get("tool"), MAX_TOOL_NAME_CHARS),
                "operation_id": _operation_id(entry.get("operation_id")),
            }
            facts.open_calls[invocation] = record
            if invocation not in facts.calls and len(facts.order) < MAX_TRACKED_CALLS:
                facts.calls[invocation] = {
                    "call_id": invocation, "invocation_id": invocation,
                    "provider_call_id": record["provider_call_id"],
                    "operation_id": record["operation_id"],
                    "tool": record["tool"], "state": TOOL_STARTED,
                    "ok": False, "code": "",
                }
                facts.order.append(invocation)
    # 已收口调用的展示清单（最多 24 条；计数仍是精确累计值）。
    for entry in (data.get("tool_calls") or [])[:MAX_TRACKED_CALLS]:
        if not isinstance(entry, dict):
            continue
        invocation = _safe_id(entry.get("invocation_id") or entry.get("call_id"))
        if not invocation or invocation in facts.calls:
            continue
        state = entry.get("state")
        if state not in TOOL_PHASES:
            continue
        facts.calls[invocation] = {
            "call_id": invocation,
            "invocation_id": invocation,
            "provider_call_id": _safe_text(entry.get("provider_call_id"), MAX_CALL_ID_CHARS),
            "tool": _safe_text(entry.get("tool"), MAX_TOOL_NAME_CHARS),
                "operation_id": _operation_id(entry.get("operation_id")),
            "state": state,
            "ok": bool(entry.get("ok")),
            "code": _safe_text(entry.get("code"), MAX_CODE_CHARS),
        }
        facts.order.append(invocation)
    return facts


def _clone_facts(facts: _Facts) -> _Facts:
    return copy.deepcopy(facts)


def _checkpoint_from_facts(facts: _Facts, workspace_id="") -> dict:    return {
        "started": bool(facts.started),
        "phase": facts.phase,
        "generation_terminal": facts.generation_terminal,
        "generation_code": facts.generation_code,
        "terminal": facts.terminal,
        "terminal_code": facts.terminal_code,
        "cancel_requested": bool(facts.cancel_requested),
        "model_calls": [list(item) for item in facts.model_calls[-MAX_MODEL_CALLS:]],
        # 未闭合调用单独存 open_calls；这里只存已收口的展示清单，避免同一
        # invocation 在 checkpoint 里出现两份。
        "tool_calls": [dict(facts.calls[i]) for i in facts.order[:MAX_TRACKED_CALLS]
                       if facts.calls[i]["state"] == TOOL_RESULT],
        "open_calls": [dict(facts.open_calls[i]) for i in list(facts.open_calls)[:MAX_OPEN_CALLS]],
        "completed_tools": int(facts.completed_tools),
        "failed_tools": int(facts.failed_tools),
        "steering_offered": list(facts.steering_offered),
        "steering_injected": list(facts.steering_injected),
        "recovery_prepared": facts.recovery_prepared,
        "recovery_id": facts.recovery_id,
        "new_turn_id": facts.new_turn_id,
        "recovery_action": facts.recovery_action,
        "degraded": bool(facts.degraded),
        "write_failures": int(facts.write_failures),
        "incomplete": bool(facts.incomplete),
        "omitted_events": int(facts.omitted_events),
        "compacted_events": int(facts.compacted_events),
        "omitted_calls": int(facts.omitted_calls),
        "omitted_open_calls": int(facts.omitted_open_calls),
        "delivery_committed": bool(facts.delivery_committed),
        "delivery_message_id": facts.delivery_message_id,
        "workspace_id": str(workspace_id or ""),
        "request_round": int(facts.request_round),
        "request_provider": facts.request_provider,
        "request_model": facts.request_model,
        "request_messages": int(facts.request_messages),
        "request_chars": int(facts.request_chars),
    }


def _fold_payload(payload) -> TurnFold:
    """把 v1/v2 payload 折成 TurnFold（读侧唯一入口）。"""
    version = payload.get("version")
    session_id = str(payload.get("session_id") or "")
    turn_id = str(payload.get("turn_id") or "")
    workspace_id = str(payload.get("workspace_id") or "")
    events = payload.get("events") or ()
    if version == LEGACY_VERSION:
        folded = fold_events(
            events, turn_id=turn_id, session_id=session_id,
            workspace_id=workspace_id,
            omitted_events=_safe_count(payload.get("omitted_events"), 10**9),
            write_failures=_safe_count(payload.get("write_failures"), 100000),
            legacy=True, read_state=READ_LEGACY)
        if folded.omitted_events or folded.degraded:
            folded = _replace_fold(
                folded, delivery_committed=False, incomplete=True,
                coverage_incomplete=True, read_state=READ_INCOMPLETE,
                read_code=CODE_INCOMPLETE)
        return folded
    checkpoint = payload.get("checkpoint")
    facts = _facts_from_checkpoint(checkpoint, session_id, turn_id, workspace_id)
    facts.compacted_events = max(facts.compacted_events,
        _safe_count(payload.get("compacted_events"), 10**9))
    facts.read_state = READ_OK
    for event in events:
        _apply_event(facts, event)
    if _safe_count(payload.get("write_failures"), 100000):
        facts.degraded = True
        facts.write_failures = _safe_count(payload.get("write_failures"), 100000)
    if _safe_count(payload.get("omitted_events"), 10**9):
        facts.omitted_events = _safe_count(payload.get("omitted_events"), 10**9)
        facts.incomplete = True
    if bool(facts.incomplete or facts.omitted_open_calls):
        facts.read_state = READ_INCOMPLETE
        facts.read_code = CODE_INCOMPLETE
    folded = _facts_to_fold(facts)
    if folded.delivery_committed and not folded.terminal:
        # 交付确认必须与终态成对；单独一条 delivery 只可能是半截写入/手改。
        folded = _replace_fold(folded, delivery_committed=False, incomplete=True,
                               coverage_incomplete=True)
    return folded


# ---------------------------------------------------------------- 读盘
def _empty_payload(session_id, turn_id, workspace_id="") -> dict:
    return {
        "version": VERSION,
        "session_id": str(session_id or ""),
        "turn_id": str(turn_id or ""),
        "character_id": ASSISTANT_NAMESPACE,
        "workspace_id": str(workspace_id or ""),
        "created_at": _now(),
        "updated_at": _now(),
        "omitted_events": 0,
        "compacted_events": 0,
        "write_failures": 0,
        "checkpoint": _empty_checkpoint(session_id, turn_id, workspace_id),
        "events": [],
    }


@dataclass(frozen=True)
class _ReadResult:
    payload: dict | None
    state: str = READ_OK
    code: str = ""


def _read_payload_ex(path, *, session_id=None, turn_id=None) -> _ReadResult:
    if path is None:
        return _ReadResult(None, "missing", "")
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return _ReadResult(None, "missing", "")
    except OSError:
        return _ReadResult(None, READ_CORRUPT, CODE_READ_CORRUPT)
    if size > MAX_FILE_BYTES:
        log.warning("回合流水超过大小上限，保留原文件并标记不可读：%s", path)
        return _ReadResult(None, READ_OVERSIZE, CODE_READ_OVERSIZE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        log.warning("回合流水读取失败（保留原文件，标记不可读）：%s (%s)",
                    path, type(exc).__name__)
        return _ReadResult(None, READ_CORRUPT, CODE_READ_CORRUPT)
    if not isinstance(data, dict):
        return _ReadResult(None, READ_CORRUPT, CODE_READ_CORRUPT)
    version = data.get("version")
    if version not in (LEGACY_VERSION, VERSION):
        return _ReadResult(None, READ_UNSUPPORTED, CODE_READ_UNSUPPORTED)
    if session_id is not None and str(data.get("session_id") or "") != str(session_id):
        return _ReadResult(None, READ_CORRUPT, CODE_READ_CORRUPT)
    if turn_id is not None and str(data.get("turn_id") or "") != str(turn_id):
        return _ReadResult(None, READ_CORRUPT, CODE_READ_CORRUPT)
    raw_events = data.get("events")
    if not isinstance(raw_events, list):
        return _ReadResult(None, READ_CORRUPT, CODE_READ_CORRUPT)
    if version == VERSION and not isinstance(data.get("checkpoint"), dict):
        # 写了一半的 v2（或手改）：不能装作"没有事件"。
        return _ReadResult(None, READ_INCOMPLETE, CODE_INCOMPLETE)
    payload = _empty_payload(
        data.get("session_id"), data.get("turn_id"), data.get("workspace_id"))
    payload["version"] = version
    payload["created_at"] = str(data.get("created_at") or payload["created_at"])
    payload["updated_at"] = str(data.get("updated_at") or payload["updated_at"])
    payload["omitted_events"] = _safe_count(data.get("omitted_events"), 10**9)
    payload["compacted_events"] = _safe_count(data.get("compacted_events"), 10**9)
    payload["write_failures"] = _safe_count(data.get("write_failures"), 100000)
    if version == VERSION:
        payload["checkpoint"] = data.get("checkpoint") or _empty_checkpoint(
            payload["session_id"], payload["turn_id"], payload["workspace_id"])
    payload["events"] = [dict(event) for event in raw_events if _valid_event(event)]
    if len(payload["events"]) != len(raw_events):
        # 合法 JSON 里混着畸形事件也属于证据不完整：保留可读部分供展示，
        # 但不许把被丢弃的事件当成“从未发生”，写入器也不得覆盖原证据。
        return _ReadResult(payload, READ_INCOMPLETE, CODE_INCOMPLETE)
    return _ReadResult(payload, READ_OK, "")


def _read_payload(path, *, session_id=None, turn_id=None) -> dict | None:
    """兼容旧调用：只返回可读 payload；损坏/超限/未知版本一律 ``None``。"""
    return _read_payload_ex(path, session_id=session_id, turn_id=turn_id).payload


def _write_payload(path, payload) -> None:
    """原子替换（临时文件 + ``os.replace``，不 fsync）。

    不 fsync 的取舍与 `work_record` / `plan` 相同：这是一条**旁路事实流水**，不是会话
    正文；原子替换已保证读侧不会看到半截 JSON，省掉每个事件一次的磁盘同步等待
    （事件发生在生成线程里，不该被它拖慢）。
    """
    data = dict(payload)
    data.setdefault("version", VERSION)
    events = [event for event in (data.get("events") or []) if _valid_event(event)]
    data["events"] = events
    data["updated_at"] = _now()
    encoded = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        # 兜底：checkpoint 已经承载主要事实，这里只裁尾部事件并如实累计。
        while len(data["events"]) > 1 and len(encoded) > MAX_FILE_BYTES:
            data["events"].pop(1)
            data["compacted_events"] = _safe_count(
                data.get("compacted_events"), 10**9) + 1
            data["checkpoint"] = data.get("checkpoint") or {}
            encoded = (json.dumps(
                data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            # checkpoint 本身超限（只可能来自手改/畸形）：保留最小完整文件，
            # 读侧会把它当 incomplete，而不是悄悄丢掉。
            data.pop("checkpoint", None)
            data["events"] = data["events"][:1]
            encoded = (json.dumps(
                data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(encoded)
            handle.flush()
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 索引 / 游标
def _read_index(folder: Path) -> dict | None:
    path = _index_path(folder)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    turns = data.get("turns")
    if not isinstance(turns, dict):
        return None
    clean = {}
    for key, value in turns.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        clean[key] = {
            "mtime": _safe_float(value.get("mtime")),
            "resolved": bool(value.get("resolved")),
            "unreadable": bool(value.get("unreadable")),
        }
    return {"version": 1, "cursor": str(data.get("cursor") or ""), "turns": clean}


def _write_index(folder: Path, index: dict) -> None:
    path = _index_path(folder)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        body = json.dumps({"version": 1, "cursor": str(index.get("cursor") or ""),
                           "turns": index.get("turns") or {}},
                          ensure_ascii=False, indent=1) + "\n"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _index_ensure(folder: Path, *, scan_limit=INDEX_SCAN_LIMIT) -> dict:
    """读/补齐索引：目录名枚举有预算，journal 解析另有预算。

    索引本身只存 turn_id → (mtime, resolved, unreadable)，不存正文。索引缺失/损坏时
    只重建**一批**名字（按 cursor 推进），绝不在这里解析整目录。
    """
    index = _read_index(folder)
    if index is None:
        index = {"version": 1, "cursor": "", "turns": {}}
    cursor = str(index.get("cursor") or "")
    names = []
    try:
        with os.scandir(folder) as scan:
            for entry in scan:
                try:
                    if not entry.is_file() or not entry.name.endswith(".json"):
                        continue
                    if entry.name.startswith("."):
                        continue
                    if cursor and entry.name <= cursor:
                        continue
                    names.append((entry.name, entry.stat().st_mtime))
                    if len(names) >= max(1, int(scan_limit)):
                        break
                except OSError:
                    continue
    except OSError:
        return index
    if names:
        for name, mtime in names:
            turn_id = name[:-5]
            if turn_id not in index["turns"]:
                index["turns"][turn_id] = {
                    "mtime": float(mtime), "resolved": False, "unreadable": False}
        index["cursor"] = names[-1][0]
        _write_index(folder, index)
    elif cursor:
        # 扫到尾部：下一轮从头开始，游标不代表"目录为空"。
        index["cursor"] = ""
        _write_index(folder, index)
    return index


def _index_update(folder: Path, turn_id: str, *, resolved: bool,
                  unreadable: bool = False, mtime: float | None = None) -> None:
    index = _read_index(folder) or {"version": 1, "cursor": "", "turns": {}}
    index["turns"][str(turn_id)] = {
        "mtime": float(mtime if mtime is not None else _now_epoch()),
        "resolved": bool(resolved),
        "unreadable": bool(unreadable),
    }
    _write_index(folder, index)


def _index_forget(folder: Path, turn_id: str) -> None:
    index = _read_index(folder)
    if not index:
        return
    if str(turn_id) in index["turns"]:
        del index["turns"][str(turn_id)]
        _write_index(folder, index)


def _now_epoch() -> float:
    return datetime.now().timestamp()


def _read_scan_cursor(folder: Path) -> str:
    try:
        return _scan_cursor_path(folder).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_scan_cursor(folder: Path, value: str) -> None:
    try:
        _scan_cursor_path(folder).write_text(str(value or ""), encoding="utf-8")
    except OSError:
        pass


def _journal_files(folder, *, limit=None):
    """→ ``[(path, mtime), …]`` 按时间从旧到新；``limit`` 只限制返回条数。

    保留这个函数给测试/诊断用；热路径的恢复与清理走索引，不在这里解析整目录。
    """
    entries = []
    try:
        with os.scandir(folder) as scan:
            for entry in scan:
                try:
                    if not entry.is_file() or not entry.name.endswith(".json"):
                        continue
                    if entry.name.startswith("."):
                        continue
                    entries.append((Path(entry.path), entry.stat().st_mtime))
                except OSError:
                    continue
    except OSError:
        return []
    entries.sort(key=lambda item: (item[1], item[0].name))
    if limit is not None:
        entries = entries[-max(1, int(limit)):]
    return entries


# ---------------------------------------------------------------- 恢复动作 sidecar
def _read_sidecar(path: Path) -> dict | None:
    try:
        data = json.loads(_sidecar_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    return data


def _write_sidecar(path: Path, data: dict) -> bool:
    tmp = None
    try:
        body = json.dumps({"version": 1, **data}, ensure_ascii=False) + "\n"
        tmp = _sidecar_path(path).with_name(
            f".{_sidecar_path(path).name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp, _sidecar_path(path))
        return True
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def _sidecar_events(path: Path) -> list:
    data = _read_sidecar(path)
    if not data:
        return []
    events = []
    prepared = data.get("prepared")
    if isinstance(prepared, dict) and prepared.get("action") in ACTIONS:
        events.append({
            "kind": EVENT_RECOVERY_PREPARED, "action": prepared.get("action"),
            "recovery_id": _safe_text(prepared.get("recovery_id"), MAX_ID_CHARS),
            "new_turn_id": _safe_text(prepared.get("new_turn_id"), MAX_ID_CHARS),
        })
    committed = data.get("committed")
    if isinstance(committed, dict) and committed.get("action") in ACTIONS:
        events.append({
            "kind": EVENT_RECOVERY_ACTION, "action": committed.get("action"),
            "recovery_id": _safe_text(committed.get("recovery_id"), MAX_ID_CHARS),
            "new_turn_id": _safe_text(committed.get("new_turn_id"), MAX_ID_CHARS),
        })
    return events


# ---------------------------------------------------------------- 公开读盘
def _unreadable_fold(config, session_id, turn_id, result, *, workspace_id=None) -> TurnFold:
    path = journal_path(config, session_id, turn_id)
    events = _sidecar_events(path) if path is not None else []
    facts = _Facts(
        turn_id=str(turn_id or ""), session_id=str(session_id or ""),
        started=True, read_state=result.state, read_code=result.code,
        incomplete=True,
    )
    for event in events:
        _apply_event(facts, event)
    folded = _facts_to_fold(facts)
    return _replace_fold(folded, coverage_incomplete=True,
                         workspace_changed=_workspace_changed(
                             None, workspace_id))


def _workspace_changed(stored, now) -> bool:
    stored = str(stored or "")
    now = str(now or "")
    return bool(stored and now and stored != now)


def load_turn(config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE,
              workspace_id=None) -> TurnFold | None:
    """读一个回合的折叠。

    * 文件不存在 → ``None``（真的没有证据）；
    * 损坏/未知版本/超限 → 返回 ``read_state`` 为对应值的 TurnFold，``needs_recovery``
      为真，调用方必须显示"结果未知"而不是当作没有发生；
    * 正常 → 返回 fold（v1 标记 legacy；有裁剪/降级时 incomplete）。
    """
    path = journal_path(config, session_id, turn_id, character_id=character_id)
    result = _read_payload_ex(path, session_id=session_id, turn_id=turn_id)
    if result.payload is None:
        if result.state == "missing":
            return None
        return _unreadable_fold(config, session_id, turn_id, result,
                                workspace_id=workspace_id)
    payload = result.payload
    folded = _fold_payload(payload)
    if result.state != READ_OK:
        folded = _replace_fold(
            folded, incomplete=True, coverage_incomplete=True,
            read_state=result.state, read_code=result.code or CODE_INCOMPLETE)
    sidecar = _sidecar_events(path) if path is not None else []
    if sidecar:
        # sidecar 只用于不可读文件的恢复动作；可读文件正常走正文事件。
        facts = _facts_from_checkpoint(
            payload.get("checkpoint") if payload.get("version") == VERSION else None,
            payload.get("session_id"), payload.get("turn_id"),
            payload.get("workspace_id"))
        if payload.get("version") == LEGACY_VERSION:
            for event in payload.get("events") or ():
                _apply_event(facts, event)
        else:
            for event in payload.get("events") or ():
                _apply_event(facts, event)
        for event in sidecar:
            _apply_event(facts, event)
        folded = _facts_to_fold(facts)
    stored = str(payload.get("workspace_id") or "")
    now = "" if workspace_id is None else str(workspace_id or "")
    if _workspace_changed(stored, now):
        folded = _replace_fold(folded, workspace_changed=True)
    if payload.get("write_failures"):
        folded = _with_degraded(folded, payload["write_failures"])
    if not folded.started:
        # provider 还没写 turn_started，但 dispatch intent 已经落盘：这一轮确实被
        # 用户提交过（停止/补充也可能已记录），不能因为缺 start 就当作没发生。
        try:
            intent = dispatch_path(config, session_id, turn_id,
                                   character_id=character_id)
        except Exception:  # noqa: BLE001
            intent = None
        if intent is not None and intent.exists():
            folded = _replace_fold(
                folded, started=True, read_state=READ_DISPATCH,
                read_code=CODE_DISPATCH_ONLY)
    return folded


@dataclass(frozen=True)
class RecoveryScan:
    """一次恢复扫描的结果：已读卡片 + 索引里的未完成总数（用于"另有 N 条"）。"""

    views: tuple = ()
    unresolved_total: int = 0
    scanned: int = 0
    truncated: int = 0
    unreadable: int = 0


def load_recovery(config, session_id, *, character_id=ASSISTANT_NAMESPACE,
                  workspace_id=None, limit=MAX_TURNS_KEPT,
                  scan_limit=RECOVERY_SCAN_LIMIT) -> RecoveryScan:
    """只读恢复扫描：索引 + 最多 ``scan_limit`` 个文件解析；启动零请求零执行。"""
    folder = journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return RecoveryScan()
    index = _index_ensure(folder)
    entries = sorted(index["turns"].items(), key=lambda item: (item[1].get("mtime", 0.0), item[0]))
    candidate = entries[-max(1, int(scan_limit)):]
    views = []
    unreadable = 0
    for turn_id, meta in candidate:
        if meta.get("unreadable"):
            unreadable += 1
        folded = load_turn(config, session_id, turn_id, character_id=character_id,
                           workspace_id=workspace_id)
        if folded is None:
            continue
        if folded.needs_recovery:
            views.append(folded)
        if folded.read_state in READ_BAD_STATES:
            _index_update(folder, turn_id, resolved=False, unreadable=True,
                          mtime=meta.get("mtime"))
        elif folded.delivery_committed or folded.recovery_action:
            _index_update(folder, turn_id, resolved=True,
                          unreadable=False, mtime=meta.get("mtime"))
    # 目录里可能还有索引尚未扫到的文件（索引每批只补 512 个名字）；明确告知上限。
    unresolved = sum(1 for _turn, meta in entries
                     if not meta.get("resolved") or meta.get("unreadable"))
    truncated = max(0, len(entries) - len(candidate))
    # dispatch intent 在 provider 写 turn_started 之前就是唯一的"这一轮已经派发"证据。
    # 它不复制正文；有对应 journal 时以 journal 为准。
    known = {view.turn_id for view in views}
    for intent in load_dispatch_intents(
            config, session_id, character_id=character_id):
        turn_id = intent["turn_id"]
        if turn_id in known:
            continue
        path = journal_path(config, session_id, turn_id, character_id=character_id)
        if path is not None and path.exists():
            continue
        facts = _Facts(
            turn_id=turn_id, session_id=session_id, started=True,
            read_state=READ_DISPATCH, read_code=CODE_DISPATCH_ONLY,
        )
        folded = _facts_to_fold(facts)
        if _workspace_changed(intent.get("workspace_id"), workspace_id):
            folded = _replace_fold(folded, workspace_changed=True)
        views.append(folded)
        unresolved += 1
    if limit is not None:
        views = views[-max(1, int(limit)):]
    return RecoveryScan(views=tuple(views), unresolved_total=unresolved,
                        scanned=len(candidate), truncated=truncated,
                        unreadable=unreadable)


def load_open_turns(config, session_id, *, character_id=ASSISTANT_NAMESPACE,
                    workspace_id=None, limit=MAX_TURNS_KEPT) -> list:
    """兼容旧 API：→ 需要恢复的回合（只读；损坏/超限也在内）。"""
    return list(load_recovery(
        config, session_id, character_id=character_id,
        workspace_id=workspace_id, limit=limit).views)


def _needs_index_resolved(folded: TurnFold) -> bool:
    return bool(folded.delivery_committed or folded.recovery_action)


def _prune(folder: Path, *, keep=MAX_TURNS_KEPT, slack=PRUNE_SLACK) -> None:
    """保留策略：**只删已收口且已处理过**的回合；未完成的一个都不动。

    旧实现每次只看最旧的 keep+slack 个，最旧 24 个全是 open 时会永久饥饿。
    这里用索引：resolved 的终态回合按时间删除，open 只计数不阻塞；每次最多处理
    ``PRUNE_SCAN_LIMIT`` 条，避免全目录解析。
    """
    if folder is None:
        return
    # 廉价门：目录还没攒到 keep+slack 时连索引都不必建（首笔写入因此不付扫描成本）。
    try:
        count = 0
        with os.scandir(folder) as scan:
            for entry in scan:
                if (entry.is_file() and entry.name.endswith(".json")
                        and not entry.name.startswith(".")):
                    count += 1
                    if count > max(1, int(keep)) + max(0, int(slack)):
                        break
    except OSError:
        return
    if count <= max(1, int(keep)) + max(0, int(slack)):
        return
    index = _index_ensure(folder)
    entries = sorted(index["turns"].items(), key=lambda item: (item[1].get("mtime", 0.0), item[0]))
    total = len(entries)
    if total <= max(1, int(keep)) + max(0, int(slack)):
        return
    removable = [(turn_id, meta) for turn_id, meta in entries
                 if meta.get("resolved") and not meta.get("unreadable")]
    budget = min(len(removable), max(1, int(keep)) + max(0, int(slack)), PRUNE_SCAN_LIMIT)
    surplus = max(0, total - max(1, int(keep)))
    for turn_id, meta in removable[:budget]:
        if surplus <= 0:
            break
        path = folder / f"{turn_id}.json"
        try:
            path.unlink()
        except OSError:
            continue
        _index_forget(folder, turn_id)
        try:
            _sidecar_path(path).unlink()
        except OSError:
            pass
        surplus -= 1


# ---------------------------------------------------------------- 补充持久存储
@dataclass(frozen=True)
class SupplementOffer:
    accepted: bool
    message_id: str = ""
    code: str = ""
    reason: str = ""
    stored: int = 0


def supplement_store_path(config, session_id, *, character_id=ASSISTANT_NAMESPACE):
    folder = journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    return folder.parent.parent / "supplements" / f"{session_id}.json"


def _supplement_files_dir(config, session_id) -> Path | None:
    path = supplement_store_path(config, session_id)
    if path is None:
        return None
    return path.with_name(f"{path.stem}.files")


def _supplement_read(path: Path) -> tuple[dict | None, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "items": []}, READ_OK
    except (OSError, ValueError, TypeError) as exc:
        log.warning("补充存储读取失败（保留原文件，不覆盖）：%s (%s)", path, type(exc).__name__)
        return None, READ_CORRUPT
    if not isinstance(data, dict) or data.get("version") != 1:
        return None, READ_UNSUPPORTED
    items = data.get("items")
    if not isinstance(items, list):
        return None, READ_CORRUPT
    clean = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("state") not in ("pending", "committed"):
            continue
        message_id = _safe_id(item.get("message_id"))
        if not message_id:
            continue
        clean.append({
            "message_id": message_id,
            "turn_id": _safe_id(item.get("turn_id")),
            "session_id": str(item.get("session_id") or ""),
            "state": item.get("state"),
            "display_text": str(item.get("display_text") or ""),
            "request_text": str(item.get("request_text") or ""),
            "attachments": [
                {"name": str(ref.get("name") or ""), "path": str(ref.get("path") or "")}
                for ref in (item.get("attachments") or []) if isinstance(ref, dict)
            ],
            "created_at": str(item.get("created_at") or ""),
            "updated_at": str(item.get("updated_at") or ""),
        })
    return {"version": 1, "items": clean}, READ_OK


def _supplement_write(path: Path, data: dict) -> bool:
    tmp = None
    try:
        body = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
        if len(body.encode("utf-8")) > MAX_SUPPLEMENT_FILE_BYTES:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def _copy_attachment(ref, files_dir: Path, message_id: str, index: int,
                     budget: list) -> dict | None:
    path = Path(str(ref))
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if budget[0] <= 0 or size > budget[0]:
        return None
    try:
        from ..chat.attachments import is_clipboard_cache_file
    except Exception:  # noqa: BLE001 - 附件模块不可用时只保留外部引用
        is_clipboard_cache_file = lambda _p: False  # noqa: E731
    target = None
    if is_clipboard_cache_file(path):
        target_dir = files_dir / message_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{index}-{path.name}"
        try:
            shutil.copyfile(path, target)
        except OSError:
            return None
        budget[0] -= size
        return {"name": path.name, "path": str(target)}
    # 普通文件只存引用：不复制用户的原文件，也不扩大它的生命周期。
    return {"name": path.name, "path": str(path)}


class SupplementStore:
    """已 offer 补充正文/受控附件的**独立**持久存储（不进入 journal 事实文件）。

    路径按实例（`sessions[-inst]`）与会话隔离；角色非助手直接禁用。状态迁移按
    message_id 幂等：pending → committed → settled。只有 `offer` 写成功之后，面板
    才允许清空输入；写失败保留输入并给原因。
    """

    def __init__(self, config, session_id, *, character_id=ASSISTANT_NAMESPACE):
        self.path = supplement_store_path(config, session_id, character_id=character_id)
        self.session_id = str(session_id or "")
        self.enabled = self.path is not None

    def _load(self) -> tuple[list | None, str]:
        if self.path is None:
            return None, "supplement_disabled"
        data, state = _supplement_read(self.path)
        if data is None:
            return None, "supplement_corrupt"
        return data["items"], READ_OK

    def _save(self, items) -> bool:
        if self.path is None:
            return False
        return _supplement_write(self.path, {"version": 1, "items": list(items)})

    def items(self, turn_id=None) -> tuple:
        items, _state = self._load()
        if not items:
            return ()
        if turn_id is not None:
            items = [item for item in items if item["turn_id"] == str(turn_id)]
        return tuple(dict(item) for item in items)

    def offer(self, *, display_text, request_text, message_id, turn_id,
              attachments=()) -> SupplementOffer:
        with _SUPPLEMENT_LOCK:
            items, state = self._load()
            if items is None:
                return SupplementOffer(False, code=state,
                                       reason="补充的本地保存不可用，这句话没有加入")
            if any(item["message_id"] == str(message_id) for item in items):
                return SupplementOffer(False, code="supplement_duplicate",
                                       reason="这句补充已经在保存里了", stored=len(items))
            if len(items) >= MAX_SUPPLEMENT_ITEMS:
                return SupplementOffer(
                    False, code="supplement_full",
                    reason=f"待取的补充最多保存 {MAX_SUPPLEMENT_ITEMS} 条，先取回处理",
                    stored=len(items))
            files_dir = _supplement_files_dir_by_path(self.path)
            budget = [MAX_SUPPLEMENT_ATTACHMENT_BYTES]
            refs = []
            for index, ref in enumerate(attachments or ()):
                made = _copy_attachment(ref, files_dir, str(message_id), index, budget)
                if made is not None:
                    refs.append(made)
            item = {
                "message_id": str(message_id),
                "turn_id": str(turn_id),
                "session_id": self.session_id,
                "state": "pending",
                "display_text": str(display_text or ""),
                "request_text": str(request_text or ""),
                "attachments": refs,
                "created_at": _now(),
                "updated_at": _now(),
            }
            items.append(item)
            if not self._save(items):
                self._discard_files(str(message_id))
                return SupplementOffer(
                    False, code="supplement_write_failed",
                    reason="补充没能安全保存，这句话与附件都留在输入区", stored=len(items) - 1)
            return SupplementOffer(True, message_id=str(message_id), stored=len(items))

    def commit(self, message_id) -> bool:
        target = str(message_id or "")
        with _SUPPLEMENT_LOCK:
            items, _state = self._load()
            if items is None:
                return False
            changed = False
            found = False
            for item in items:
                if item["message_id"] != target:
                    continue
                found = True
                if item["state"] == "pending":
                    item["state"] = "committed"
                    item["updated_at"] = _now()
                    changed = True
                break
            if not found:
                return False
            return True if not changed else self._save(items)

    def settle(self, message_id, *, disposition="") -> bool:
        target = str(message_id or "")
        with _SUPPLEMENT_LOCK:
            items, _state = self._load()
            if items is None:
                return False
            kept = [item for item in items if item["message_id"] != target]
            if len(kept) == len(items):
                return True
            if not self._save(kept):
                return False
            self._discard_files(target)
            return True

    def settle_turn(self, turn_id, *, disposition="") -> int:
        target = str(turn_id or "")
        with _SUPPLEMENT_LOCK:
            items, _state = self._load()
            if items is None:
                return 0
            kept = [item for item in items if item["turn_id"] != target]
            removed = len(items) - len(kept)
            if removed and not self._save(kept):
                return 0
            for item in items:
                if item["turn_id"] == target:
                    self._discard_files(item["message_id"])
            return removed

    def _discard_files(self, message_id: str) -> None:
        files_dir = _supplement_files_dir_by_path(self.path)
        if files_dir is None:
            return
        target = files_dir / str(message_id)
        try:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass


def _supplement_files_dir_by_path(path: Path | None) -> Path:
    if path is None:
        return Path(os.devnull)
    return path.with_name(f"{path.stem}.files")


# ---------------------------------------------------------------- dispatch intent
def dispatch_path(config, session_id, turn_id, *, character_id=ASSISTANT_NAMESPACE):
    folder = journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return None
    text = str(turn_id or "")
    if not _valid_id(text):
        return None
    return (folder.parent / "dispatch" / safe_dir_name(session_id)
            / f"{safe_dir_name(text)}.json")


def record_dispatch_intent(config, session_id, turn_id, *,
                           character_id=ASSISTANT_NAMESPACE,
                           workspace_id="") -> bool:
    """在启动 worker **之前**落一个很小的 pending-turn 标记。

    它不复制正文（会话里已经有用户消息），只回答"这条用户提交已经进入派发"。
    这样即使 provider 尚未写 `turn_started`，崩溃后也能恢复这一轮；也覆盖
    "停止/补充先于 started" 的窗口。写失败必须让调用方在启动 worker 前放弃。
    """
    path = dispatch_path(config, session_id, turn_id, character_id=character_id)
    if path is None:
        return False
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({
            "version": 1,
            "session_id": str(session_id),
            "turn_id": str(turn_id),
            "workspace_id": str(workspace_id or ""),
            "created_at": _now(),
        }, ensure_ascii=False) + "\n"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def clear_dispatch_intent(config, session_id, turn_id, *,
                          character_id=ASSISTANT_NAMESPACE) -> None:
    path = dispatch_path(config, session_id, turn_id, character_id=character_id)
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def load_dispatch_intents(config, session_id, *,
                          character_id=ASSISTANT_NAMESPACE) -> list:
    folder = journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return []
    intent_dir = folder.parent / "dispatch" / str(session_id)
    found = []
    try:
        with os.scandir(intent_dir) as scan:
            for entry in scan:
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                try:
                    data = json.loads(Path(entry.path).read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    continue
                if not isinstance(data, dict) or data.get("version") != 1:
                    continue
                turn_id = str(data.get("turn_id") or "")
                if not _valid_id(turn_id):
                    continue
                found.append({
                    "turn_id": turn_id,
                    "session_id": str(data.get("session_id") or ""),
                    "workspace_id": str(data.get("workspace_id") or ""),
                    "path": Path(entry.path),
                })
    except OSError:
        return []
    return found


# ---------------------------------------------------------------- 恢复话术（纯函数）
def request_context_line(folded) -> str:
    """「上一次卡在哪个请求上」的一句话。

    没有任何请求上下文事实（旧 journal / 没传新参数的调用点）时返回空串：调用方
    据此一个字都不加，恢复话术与 9A5a 之前**逐字节相同**。
    """
    if folded is None or not folded.has_request_context:
        return ""
    head = ""
    if folded.request_provider:
        head = (f"{folded.request_provider} 的 {folded.request_model}"
                if folded.request_model else str(folded.request_provider))
    elif folded.request_model:
        head = f"模型 {folded.request_model}"
    tail = ""
    if folded.phase == PHASE_ANSWER:
        tail = "回答请求"
    elif folded.request_round >= 0:
        tail = f"第 {folded.request_round + 1} 轮规划请求"
    if folded.request_chars >= 0:
        piece = f"约 {folded.request_chars} 字"
        tail = f"{tail}，{piece}" if tail else piece
    if folded.request_messages >= 0:
        piece = f"{folded.request_messages} 条消息"
        tail = f"{tail}，{piece}" if tail else piece
    if head:
        return f"上一次在等 {head}{f'，{tail}' if tail else ''}"
    if tail:
        return f"上一次在{tail}"
    return ""


def recovery_card_text(folded) -> tuple:
    """恢复卡的三段事实 → ``(标题, 详情, 是否允许继续)``。纯函数（无 Qt）。"""
    if folded is None:
        return RECOVERY_CARD_TITLE, "没有可恢复的回合", False
    parts: list = []
    can_continue = bool(folded.can_continue)
    if folded.read_state in (READ_CORRUPT, READ_UNSUPPORTED, READ_OVERSIZE):
        label = {
            READ_CORRUPT: "损坏",
            READ_UNSUPPORTED: "版本未知",
            READ_OVERSIZE: "超过大小上限",
        }[folded.read_state]
        parts.append(f"这一轮的恢复记录不可读（{label}），结果未知；原文件已保留")
        can_continue = False
    elif folded.read_state == READ_DISPATCH:
        parts.append("这一轮在真正开始前就中断了；没有工具动作，也没有可确认的回复")
    elif folded.incomplete or folded.coverage_incomplete:
        parts.append("这一轮的事件记录不完整，无法据此准确判断结果")
        can_continue = False
    if folded.degraded:
        parts.append(
            f"这一轮的记录写入失败过 {max(1, folded.write_failures)} 次，"
            "只能当作下限")
        can_continue = False
    if folded.tool_calls:
        parts.append(
            f"已完成 {folded.completed_tools} 个工具结果 · "
            f"结果未知 {folded.unknown_tools} 个")
        if folded.failed_tools:
            parts.append(f"其中 {folded.failed_tools} 个工具失败")
    elif folded.read_state != READ_DISPATCH:
        parts.append("没有工具动作，只是回答没有收口")
    if folded.omitted_calls or folded.omitted_open_calls:
        extra = folded.omitted_open_calls or folded.omitted_calls
        parts.append(f"至少还有 {extra} 个调用未完整记录（按结果未知处理）")
    if folded.stopped_by_user:
        parts.append("你当时按下了停止")
    elif folded.terminal == OUTCOME_STOPPED:
        parts.append("这一轮是在退出或中断中被切断的")
    if folded.generation_terminal == OUTCOME_COMPLETED and not folded.delivery_committed:
        parts.append("生成已经结束，但回复没有确认保存（交付未确认）")
    elif folded.generation_terminal and not folded.delivery_committed:
        parts.append(f"生成终态是 {folded.generation_terminal}，但回复没有确认保存")
    context_line = request_context_line(folded)
    if context_line:
        parts.append(context_line)
    if folded.steering_pending:
        parts.append(f"{len(folded.steering_pending)} 条补充没有生效")
    if folded.workspace_changed:
        parts.append("工作区或权限变过：旧路径不能再按现在的权限解释")
    return RECOVERY_CARD_TITLE, " · ".join(parts), can_continue


def recovery_text(folded) -> str:
    """「继续」注入的整段：折叠结果 + 未知调用清单 + 先核对的硬要求。

    只描述事实与要求，不含任何用户/工具正文（流水里本来就没有）。
    """
    if folded is None:
        return ""
    lines = [RECOVERY_HEAD]
    if folded.read_state in READ_BAD_STATES:
        lines.append("这一轮的恢复记录不可读或不完整，以下只能当作下限。")
    if folded.degraded:
        lines.append(
            "这一轮的事件记录不完整（写入失败过），以下数字来自最后一次成功落盘，"
            "只能当作下限。")
    if folded.terminal:
        lines.append(f"上一回合终态：{folded.terminal}（{folded.terminal_code or '无原因码'}）。")
    elif folded.generation_terminal:
        lines.append(
            f"上一回合生成终态：{folded.generation_terminal}"
            f"（{folded.generation_code or '无原因码'}），但交付没有确认。")
    else:
        lines.append("上一回合没有收口（进程退出或崩溃），终态未知。")
    context_line = request_context_line(folded)
    if context_line:
        lines.append(f"{context_line}。")
    lines.append(
        f"已完成 {folded.completed_tools} 个工具结果，"
        f"{folded.unknown_tools} 个工具调用的**结果未知**。")
    if folded.failed_tools:
        lines.append(f"其中 {folded.failed_tools} 个工具以失败结束。")
    if folded.omitted_calls or folded.omitted_open_calls:
        lines.append(
            f"至少还有 {folded.omitted_open_calls or folded.omitted_calls} 个调用的记录"
            "不完整，必须按结果未知处理。")
    unknown = [entry for entry in folded.tool_calls
               if entry["call_id"] in set(folded.open_calls)]
    if unknown:
        listed = "、".join(
            f"{entry['tool'] or '未知工具'}（invocation={entry['call_id']}"
            + (f"，provider_call_id={entry['provider_call_id']}"
               if entry.get("provider_call_id") else "") + "）"
            for entry in unknown)
        lines.append(f"结果未知的调用：{listed}。")
    if folded.stopped_by_user:
        lines.append("用户当时按下过停止，这一轮不是自然结束的。")
    if folded.steering_pending:
        lines.append(
            f"有 {len(folded.steering_pending)} 条补充没有生效（没有进入任何请求，"
            "也不会被自动补发）。")
    if folded.workspace_changed:
        lines.append(
            "工作区或权限与那一轮不同：旧相对路径不能按现在的权限重新解释。")
    lines.append(
        "先核对磁盘与任务账本上的真实产物，确认这些动作到底发生了什么，再决定下一步。"
        "不要重放旧的规划或工具序列，也不要把结果未知的调用当成成功或失败。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 写入器
class TurnJournal:
    """一个助手回合的事件写入器（由 ``prepare_turn`` 装配，provider 在生成线程里写）。

    空流水（没开始过）不建文件；没有 journal 钩子的普通对话一个字节都不变。
    """

    def __init__(self, config, *, session_id, turn_id,
                 character_id=ASSISTANT_NAMESPACE, workspace_id="", now=None):
        self.config = config
        self.session_id = str(session_id or "")
        self.turn_id = str(turn_id or "")
        self.character_id = str(character_id or "")
        self.workspace_id = str(workspace_id or "")
        self.path = journal_path(
            config, self.session_id, self.turn_id, character_id=self.character_id)
        self.enabled = bool(self.path is not None)
        self.write_failures = 0
        self._lock = threading.Lock()
        self._created = False
        self._degraded_marked = False
        self._blocked_state = ""
        self._now = now
        self._payload = _empty_payload(self.session_id, self.turn_id, self.workspace_id)
        self._base_facts = _facts_from_checkpoint(
            self._payload["checkpoint"], self.session_id, self.turn_id, self.workspace_id)
        self._facts = _clone_facts(self._base_facts)
        self.supplements = SupplementStore(
            config, self.session_id, character_id=self.character_id) if self.enabled else None
        if not self.enabled:
            return
        result = _read_payload_ex(self.path, session_id=self.session_id,
                                  turn_id=self.turn_id)
        if result.payload is not None and result.state == READ_OK:
            self._payload = result.payload
            if result.payload.get("version") == LEGACY_VERSION:
                self._migrate_legacy_payload()
            else:
                self._base_facts = _facts_from_checkpoint(
                    self._payload.get("checkpoint"), self.session_id, self.turn_id,
                    self.workspace_id)
                self._facts = _clone_facts(self._base_facts)
                for event in self._payload.get("events") or ():
                    _apply_event(self._facts, event)
            if not self._payload.get("workspace_id"):
                self._payload["workspace_id"] = self.workspace_id
                self._payload["checkpoint"]["workspace_id"] = self.workspace_id
            self.write_failures = _safe_count(self._payload.get("write_failures"), 100000)
            self._created = True
        elif result.state == "missing":
            pass
        else:
            # 损坏/未知版本/超限：保留原文件，本写入器不覆盖它；恢复动作走 sidecar。
            self._blocked_state = result.state
            self.write_failures = max(1, self.write_failures)

    # ------------------------------------------------------------ 读数
    @property
    def healthy(self) -> bool:
        """这条流水本进程写入是否一直成功（写失败过就不许宣称可恢复）。"""
        return bool(self.enabled and not self._blocked_state and self.write_failures == 0)

    @property
    def recoverable(self) -> bool:
        return bool(self.healthy and (self._payload.get("events") or self._facts.started))

    @property
    def blocked_state(self) -> str:
        return self._blocked_state

    def events(self) -> tuple:
        with self._lock:
            return tuple(dict(event) for event in self._payload.get("events") or ())

    def fold(self) -> TurnFold:
        with self._lock:
            payload = self._payload
            if self._blocked_state:
                facts = _Facts(
                    turn_id=self.turn_id, session_id=self.session_id, started=True,
                    read_state=self._blocked_state,
                    read_code={
                        READ_CORRUPT: CODE_READ_CORRUPT,
                        READ_UNSUPPORTED: CODE_READ_UNSUPPORTED,
                        READ_OVERSIZE: CODE_READ_OVERSIZE,
                        READ_INCOMPLETE: CODE_INCOMPLETE,
                    }.get(self._blocked_state, CODE_INCOMPLETE),
                    incomplete=True, degraded=True,
                    write_failures=max(1, self.write_failures),
                )
                sidecar = _sidecar_events(self.path) if self.path is not None else []
                for event in sidecar:
                    _apply_event(facts, event)
                folded = _facts_to_fold(facts)
                return _replace_fold(folded, coverage_incomplete=True)
            facts = _clone_facts(self._facts)
            facts.kept = [dict(event) for event in payload.get("events") or ()]
            if self.write_failures:
                facts.degraded = True
                facts.write_failures = max(facts.write_failures, self.write_failures)
            return _facts_to_fold(facts)

    # ------------------------------------------------------------ 写事件
    def _append(self, event: dict, *, once=None) -> bool:
        """追加一条事件并原子替换文件（`_append_many` 的单条形式）。"""
        return self._append_many([event], once=(
            None if once is None else (lambda _new, old: once(old))))

    def _append_many(self, batch, *, once=None) -> bool:
        """把几条事件**一次**原子写进流水：同一把锁、一次 payload 替换。

        ``once(new, old)`` 给出时，先在同一把锁里逐条判断"这种事件是不是已经有过"
        ——面板与生成线程会**并发**记事件，判断与追加必须是一个原子步。已经存在的那些
        从这一批里去掉；一条都不剩 = 没有可写的东西（幂等，返回 False）。

        **要么全写、要么全不写**（复核 P1）：写失败时把这批事件从内存 payload 里撤回，
        盘上与内存都不会留下"交付记录在、终态不在"的半条事实。
        """
        if not self.enabled or self._blocked_state:
            return False
        events = [dict(event) for event in (batch or ())]
        if not events:
            return False
        with self._lock:
            # 写之前先留一份内存快照：写失败时 payload（含 compaction 折叠过的旧内容）、
            # `_facts` 与 `_base_facts` 一起回到这一刻——盘上没有的东西，内存里也不许有。
            snapshot = (copy.deepcopy(self._payload), copy.deepcopy(self._facts),
                        copy.deepcopy(self._base_facts))
            existing = self._payload.setdefault("events", [])
            if once is not None:
                events = [event for event in events
                          if not any(once(event, old) for old in existing)]
                if not events:
                    return False
            existing.extend(events)
            for event in events:
                _apply_event(self._facts, event)
            self._compact_locked()
            if self.write_failures:
                self._payload["write_failures"] = self.write_failures
                self._facts.degraded = True
                self._facts.write_failures = max(self._facts.write_failures,
                                                 self.write_failures)
            try:
                self._write_locked()
            except Exception as exc:  # noqa: BLE001 - 流水是旁路，绝不许拦住对话
                # 这一批整批撤回：payload（compaction 改过的旧内容也算）与 fold 事实一起回滚。
                payload, facts, base_facts = snapshot
                self._payload.clear()
                self._payload.update(payload)
                self._facts = facts
                self._base_facts = base_facts
                self.write_failures += 1
                self._payload["write_failures"] = self.write_failures
                self._facts.degraded = True
                self._facts.write_failures = self.write_failures
                log.warning("回合流水写入失败（已跳过，本次不可宣称可恢复）：%s (%s)",
                            self.path, type(exc).__name__)
                self._mark_degraded_locked()
                return False
            created = not self._created
            self._created = True
            # 索引不必每个事件都重写；首条事件也先不建（恢复扫描会按目录名懒建），
            # 交付/恢复动作才把 resolved 从 false 改成 true。
            if any(event.get("kind") in (
                    EVENT_DELIVERY_COMMITTED, EVENT_RECOVERY_ACTION) for event in events):
                resolved = _needs_index_resolved(_facts_to_fold(self._facts))
                try:
                    _index_update(self.path.parent, self.turn_id, resolved=resolved,
                                  unreadable=False, mtime=_now_epoch())
                except Exception:  # noqa: BLE001 - 索引是旁路
                    pass
        if created:
            with _IO_LOCK:
                _prune(self.path.parent)
        return True

    def _compact_locked(self) -> None:
        """checkpoint + 最近尾部：把最早的事件折进累计事实，而不是直接丢掉。"""
        events = self._payload.setdefault("events", [])
        # 保留第一条（turn_started）和最近 TAIL_EVENTS 条；被移出的折进 checkpoint。
        while len(events) > TAIL_EVENTS + 1:
            event = events.pop(1)
            _apply_event(self._base_facts, event)
            self._payload["compacted_events"] = _safe_count(
                self._payload.get("compacted_events"), 10**9) + 1
        # 内存里的 fold 事件与磁盘尾部同源；checkpoint 已经承载被移出的事实。
        self._facts.kept = [dict(event) for event in events]
        self._base_facts.kept = []
        self._payload["checkpoint"] = _checkpoint_from_facts(
            self._base_facts, self.workspace_id)

    def _write_locked(self) -> None:
        self._payload["checkpoint"] = _checkpoint_from_facts(
            self._base_facts, self.workspace_id)
        self._payload["compacted_events"] = _safe_count(
            self._payload.get("compacted_events"), 10**9)
        _write_payload(self.path, self._payload)

    def _reload_locked(self) -> None:
        """在同一把锁内重读磁盘：恢复协议不能靠构造函数时的旧快照。"""
        if self._blocked_state or self.path is None:
            return
        result = _read_payload_ex(self.path, session_id=self.session_id,
                                  turn_id=self.turn_id)
        if result.payload is None or result.state != READ_OK:
            if result.state != "missing":
                self._blocked_state = result.state
                self.write_failures = max(1, self.write_failures)
            return
        self._payload = result.payload
        if self._payload.get("version") == LEGACY_VERSION:
            self._migrate_legacy_payload()
        else:
            self._base_facts = _facts_from_checkpoint(
                self._payload.get("checkpoint"), self.session_id, self.turn_id,
                self.workspace_id)
            self._facts = _clone_facts(self._base_facts)
            for event in self._payload.get("events") or ():
                _apply_event(self._facts, event)
        self.write_failures = max(
            self.write_failures,
            _safe_count(self._payload.get("write_failures"), 100000))

    def _migrate_legacy_payload(self) -> None:
        """v1 → v2：旧事件拆成 checkpoint（较早）+ 尾部（最近），terminal 视为已交付。"""
        old_events = list(self._payload.get("events") or ())
        migrated = _empty_payload(self.session_id, self.turn_id, self.workspace_id)
        migrated["created_at"] = str(self._payload.get("created_at") or migrated["created_at"])
        migrated["write_failures"] = _safe_count(
            self._payload.get("write_failures"), 100000)
        migrated["omitted_events"] = _safe_count(
            self._payload.get("omitted_events"), 10**9)
        tail = old_events[-TAIL_EVENTS:]
        base = _Facts(
            turn_id=self.turn_id, session_id=self.session_id,
            read_state=READ_LEGACY, legacy=True,
            omitted_events=migrated["omitted_events"],
            write_failures=migrated["write_failures"],
        )
        for event in old_events[:-len(tail)] if tail else old_events:
            _apply_event(base, event)
        facts = _clone_facts(base)
        for event in tail:
            _apply_event(facts, event)
        base.kept = []
        self._payload = migrated
        self._base_facts = base
        self._facts = facts
        self._payload["events"] = tail
        self._payload["compacted_events"] = max(0, len(old_events) - len(tail))
        self._payload["checkpoint"] = _checkpoint_from_facts(base, self.workspace_id)
        # 旧 terminal 已经由 `_apply_event` 在 base/tail 里映射成 delivery_committed。

    def _mark_degraded_locked(self) -> None:
        if self._degraded_marked or self.path is None:
            return
        self._degraded_marked = True
        try:
            event = {
                "kind": EVENT_DEGRADED,
                "write_failures": self.write_failures,
                "at": (self._now() if self._now else _now()),
            }
            self._payload.setdefault("events", []).append(event)
            _apply_event(self._facts, event)
            _apply_event(self._base_facts, event)
            self._base_facts.kept = []
            self._payload["checkpoint"] = _checkpoint_from_facts(
                self._base_facts, self.workspace_id)
            _write_payload(self.path, self._payload)
        except Exception:  # noqa: BLE001 - 连自述都写不进去：磁盘确实不可用
            log.warning("回合流水的降级标记也写不进去：%s", self.path)

    def note_turn_started(self, *, source="") -> None:
        """回合开始（首个 provider 请求之前）。幂等：同一条流水只记一次。"""
        self._append(
            {"kind": EVENT_TURN_STARTED, "source": _safe_text(source, 16),
             "at": (self._now() if self._now else _now())},
            once=lambda event: event.get("kind") == EVENT_TURN_STARTED)
        if self.started:
            clear_dispatch_intent(
                self.config, self.session_id, self.turn_id, character_id=self.character_id)

    @property
    def started(self) -> bool:
        return bool(self._facts.started or self._payload.get("checkpoint", {}).get("started"))

    def record_dispatch_intent(self) -> bool:
        """启动 worker 之前的 session pending-turn 标记（写失败则不得启动）。"""
        return record_dispatch_intent(
            self.config, self.session_id, self.turn_id,
            character_id=self.character_id, workspace_id=self.workspace_id)

    def note_model(self, phase, state, *, code="", round=None, provider="",
                   model="", messages=None, chars=None) -> None:
        """一次模型请求的开始/终态（`aborted` = 一个字节都没发）。

        9A5a：`round/provider/model/messages/chars` 是**可选**的有界请求上下文
        （哪个 provider、哪个模型、第几轮、多大）。缺省或不合格时一个键都不写，
        事件与 9A5a 之前逐字节相同；`provider` 会自动退化成主机名、绝不落 Key/query。
        """
        if phase not in PHASES or state not in MODEL_STATES:
            return
        event = {"kind": EVENT_MODEL_CALL, "phase": phase, "state": state,
                 "code": _safe_text(code, MAX_CODE_CHARS)}
        event.update(_model_context_fields(
            round_no=round, provider=provider, model=model,
            messages=messages, chars=chars))
        self._append(event)

    def note_tool_started(self, invocation_id, tool, *, provider_call_id="",
                          operation_id="") -> None:
        """工具执行前记录本地调用身份与可选操作摘要，不保存参数正文。"""
        safe = _safe_id(invocation_id)
        if not safe:
            return
        event = {"kind": EVENT_TOOL_CALL, "phase": TOOL_STARTED,
                 "call_id": safe, "invocation_id": safe,
                 "provider_call_id": _safe_text(provider_call_id, MAX_CALL_ID_CHARS),
                 "tool": _safe_text(tool, MAX_TOOL_NAME_CHARS)}
        if operation := _operation_id(operation_id):
            event["operation_id"] = operation
        self._append(event)

    def note_tool_result(self, invocation_id, tool, ok, *, code="",
                         provider_call_id="", operation_id="") -> None:
        """真实 `ToolOutcome` 之后落一笔（唯一的"结果已知"来源）。"""
        safe = _safe_id(invocation_id)
        if not safe:
            return
        event = {"kind": EVENT_TOOL_CALL, "phase": TOOL_RESULT,
                 "call_id": safe, "invocation_id": safe,
                 "provider_call_id": _safe_text(provider_call_id, MAX_CALL_ID_CHARS),
                 "tool": _safe_text(tool, MAX_TOOL_NAME_CHARS), "ok": bool(ok),
                 "code": _safe_text(code, MAX_CODE_CHARS)}
        if operation := _operation_id(operation_id):
            event["operation_id"] = operation
        self._append(event)

    def note_steering(self, phase, message_id) -> bool:
        """补充提出/已随本轮请求发出（只记 message id，不记正文）。"""
        safe = _safe_id(message_id)
        if phase not in STEERING_PHASES or not safe:
            return False
        written = self._append({"kind": EVENT_STEERING, "phase": phase,
                                "message_id": safe})
        if phase == STEERING_INJECTED and self.supplements is not None:
            # 提交事实与正文持久状态是两条独立的写入；任何一条失败都不能阻断请求。
            try:
                self.supplements.commit(safe)
            except Exception:  # noqa: BLE001
                log.warning("补充提交状态写入失败（事实仍以 journal 为准）", exc_info=True)
        return written

    def note_steering_committed(self, message_id) -> bool:
        """真实 commit 成功接缝：先声明 injected，再迁移补充存储。"""
        return self.note_steering(STEERING_INJECTED, message_id)

    def note_cancel(self, *, source="user") -> None:
        """停止入口记的那一笔（幂等：同一条流水只记一次）。"""
        self._append(
            {"kind": EVENT_CANCEL_REQUESTED, "source": _safe_text(source, 16)},
            once=lambda event: event.get("kind") == EVENT_CANCEL_REQUESTED)

    def note_generation_terminal(self, outcome, *, code="") -> tuple:
        """provider 生成结束（**不是**交付完成）。返回派生后的生成终态。"""
        folded = self.fold()
        resolved, resolved_code = derive_terminal(folded, outcome)
        self._append({"kind": EVENT_GENERATION_TERMINAL, "outcome": resolved,
                      "code": _safe_text(code, MAX_CODE_CHARS) or resolved_code},
                     once=lambda event: event.get("kind") == EVENT_GENERATION_TERMINAL
                     and event.get("outcome"))
        return resolved, _safe_text(code, MAX_CODE_CHARS) or resolved_code

    def derive_generation(self, outcome) -> tuple:
        """provider 在 finally 里用的**同一个**结算：工作记录与流水不许各判一套。"""
        return derive_terminal(self.fold(), outcome)

    def close(self, outcome, *, code="") -> tuple:
        """兼容旧 API：只记录 generation terminal，不确认交付。

        旧的调用方（以及只测 journal 的用例）若需要"已交付"，必须再调
        :meth:`confirm_delivery`；provider 现在只用 `note_generation_terminal`。
        """
        return self.note_generation_terminal(outcome, code=code)

    def confirm_delivery(self, outcome, *, code="", reply_message_id="") -> tuple:
        """回复/补充持久成功之后确认交付 → ``(终态, 原因码, 是否写入)``。

        `delivery_committed` 与 `turn_terminal` 是**同一次** payload 写（复核 P1）：
        分两次写就会出现"交付记录在、终态不在"的半条事实，而 `or` 判成功还会把这半条
        当成已交付。任一步失败 → 两条都不落盘、返回 `written=False`（幂等 once 不变：
        已经写过就什么都不写，也返回 False）。
        """
        folded = self.fold()
        resolved, resolved_code = derive_delivery(folded, outcome)
        resolved_text = _safe_text(code, MAX_CODE_CHARS) or resolved_code
        written = self._append_many([
            {
                "kind": EVENT_DELIVERY_COMMITTED,
                "outcome": resolved,
                "code": resolved_text,
                "message_id": _safe_text(reply_message_id, MAX_ID_CHARS),
            },
            {"kind": EVENT_TURN_TERMINAL, "outcome": resolved, "code": resolved_text},
        ], once=lambda new, old: new.get("kind") == old.get("kind"))
        if written:
            clear_dispatch_intent(
                self.config, self.session_id, self.turn_id,
                character_id=self.character_id)
            try:
                _index_update(self.path.parent, self.turn_id, resolved=True,
                              unreadable=False, mtime=_now_epoch())
            except Exception:  # noqa: BLE001
                pass
        return resolved, resolved_text, bool(written)

    def settle_supplements(self, *, disposition="") -> int:
        """本回合所有补充已持久落到会话/已由用户处理：从待取存储移除。"""
        if self.supplements is None:
            return 0
        return self.supplements.settle_turn(self.turn_id, disposition=disposition)

    # ------------------------------------------------------------ 恢复动作
    def _recovery_fold_locked(self) -> TurnFold:
        if self._blocked_state:
            facts = _Facts(
                turn_id=self.turn_id, session_id=self.session_id, started=True,
                read_state=self._blocked_state, incomplete=True,
                write_failures=max(1, self.write_failures))
            sidecar = _sidecar_events(self.path) if self.path is not None else []
            for event in sidecar:
                _apply_event(facts, event)
            return _facts_to_fold(facts)
        result = _read_payload_ex(self.path, session_id=self.session_id,
                                  turn_id=self.turn_id)
        if result.payload is None:
            return _facts_to_fold(_Facts(
                turn_id=self.turn_id, session_id=self.session_id,
                read_state=result.state or "missing"))
        return _fold_payload(result.payload)

    def begin_recovery(self, action, recovery_id, *, new_turn_id="") -> bool:
        """prepared 阶段：只落"准备恢复"，不消费旧卡。"""
        value = str(action or "")
        rid = _safe_id(recovery_id)
        if value not in ACTIONS or not rid:
            return False
        with _IO_LOCK:
            if self._blocked_state:
                sidecar = _read_sidecar(self.path) if self.path is not None else None
                if sidecar and isinstance(sidecar.get("committed"), dict):
                    return False
                prepared = {"action": value, "recovery_id": rid,
                            "new_turn_id": _safe_id(new_turn_id)}
                return _write_sidecar(self.path, {"prepared": prepared})
            folded = self._recovery_fold_locked()
            if folded.recovery_action:
                return False
            update_existing = False
            if folded.recovery_prepared and folded.recovery_id == rid:
                if _safe_id(new_turn_id) and _safe_id(new_turn_id) != folded.new_turn_id:
                    update_existing = True
                else:
                    return True
            elif folded.recovery_prepared and folded.recovery_prepared == value:
                # 同一个动作已经有一个未提交的 prepared：另一个 writer 不许把它
                # 覆盖成自己的 recovery_id（否则先派发的新回合会在 commit 时输掉）。
                return False
            self._reload_locked()
            if self.fold().recovery_action:
                return False
            if not update_existing:
                # 重读之后如果另一个 writer 已经用**同一个动作**登记了 prepared，
                # 这里同样拒绝（跨进程/两个已加载 writer 的兜底）。
                current = self.fold()
                if (current.recovery_prepared
                        and current.recovery_id != rid
                        and current.recovery_prepared == value):
                    return False
            written = self._append({
                "kind": EVENT_RECOVERY_PREPARED, "action": value,
                "recovery_id": rid, "new_turn_id": _safe_id(new_turn_id),
            })
            return bool(written)

    def commit_recovery(self, recovery_id) -> bool:
        """committed 阶段：同一把锁内**重读磁盘**，只有匹配的 prepared 才能消费旧卡。"""
        rid = _safe_id(recovery_id)
        if not rid:
            return False
        with _IO_LOCK:
            if self._blocked_state:
                sidecar = _read_sidecar(self.path) if self.path is not None else None
                if not sidecar or not isinstance(sidecar.get("prepared"), dict):
                    return False
                prepared = sidecar["prepared"]
                if _safe_id(prepared.get("recovery_id")) != rid:
                    return False
                if isinstance(sidecar.get("committed"), dict):
                    return False
                committed = {
                    "action": prepared.get("action"),
                    "recovery_id": rid,
                    "new_turn_id": _safe_id(prepared.get("new_turn_id")),
                }
                return _write_sidecar(self.path, {"prepared": prepared,
                                                  "committed": committed})
            folded = self._recovery_fold_locked()
            if folded.recovery_action:
                return False
            if not folded.recovery_prepared or folded.recovery_id != rid:
                return False
            self._reload_locked()
            folded = self.fold()
            if folded.recovery_action:
                return False
            if not folded.recovery_prepared or folded.recovery_id != rid:
                return False
            if not self._append({
                "kind": EVENT_RECOVERY_ACTION,
                "action": folded.recovery_prepared,
                "recovery_id": rid,
                "new_turn_id": folded.new_turn_id,
            }):
                return False
            if folded.recovery_prepared in (ACTION_RETRY, ACTION_ABANDON):
                if not folded.terminal:
                    self._append({
                        "kind": EVENT_TURN_TERMINAL, "outcome": OUTCOME_ABANDONED,
                        "code": f"recovery_{folded.recovery_prepared}",
                    }, once=lambda event: event.get("kind") == EVENT_TURN_TERMINAL)
            try:
                _index_update(self.path.parent, self.turn_id, resolved=True,
                              unreadable=False, mtime=_now_epoch())
            except Exception:  # noqa: BLE001
                pass
            clear_dispatch_intent(
                self.config, self.session_id, self.turn_id,
                character_id=self.character_id)
            return True

    def note_recovery(self, action) -> bool:
        """兼容 API：一次完成 prepared+committed（调用方已持卡、无需新回合关联时）。"""
        rid = uuid.uuid4().hex
        if not self.begin_recovery(action, rid, new_turn_id=uuid.uuid4().hex):
            return False
        return self.commit_recovery(rid)


def delete_journal(config, session_id, *, character_id=ASSISTANT_NAMESPACE) -> bool:
    """删除某条助手会话的全部流水/索引/补充（会话删除时调用）；不碰别的会话。"""
    folder = journal_dir(config, session_id, character_id=character_id)
    if folder is None:
        return False
    removed = False
    try:
        for path in folder.iterdir():
            if not path.is_file():
                continue
            try:
                path.unlink()
                removed = True
            except OSError:
                continue
        try:
            folder.rmdir()
        except OSError:
            pass
    except OSError as exc:
        log.warning("回合流水删除失败：%s (%s)", folder, type(exc).__name__)
        return False
    store = supplement_store_path(config, session_id, character_id=character_id)
    if store is not None:
        for path in (store, store.with_name(f"{store.stem}.files")):
            try:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                elif path.is_file():
                    path.unlink()
            except OSError:
                pass
    intent_dir = folder.parent / "dispatch" / str(session_id)
    try:
        if intent_dir.is_dir():
            shutil.rmtree(intent_dir, ignore_errors=True)
    except OSError:
        pass
    # 回合级快照（`turn_rewind`）跟着会话一起走：留着就是没人再能用的字节。
    # 老数据没有这个目录，`rewind_dir` 照样返回路径，`is_dir()` 为假 → 什么都不做。
    snapshots = rewind_dir(config, session_id, character_id=character_id)
    try:
        if snapshots is not None and snapshots.is_dir():
            shutil.rmtree(snapshots, ignore_errors=True)
    except OSError:
        pass
    return removed


__all__ = [
    "ACTION_ABANDON", "ACTION_CONTINUE", "ACTION_RETRY", "ACTIONS",
    "CODE_DEGRADED", "CODE_DELIVERY_WITHOUT_GENERATION", "CODE_DISPATCH_ONLY",
    "CODE_EMPTY_ANSWER", "CODE_GENERATION_MISSING", "CODE_INCOMPLETE",
    "CODE_OPEN_CALL", "CODE_READ_CORRUPT", "CODE_READ_OVERSIZE",
    "CODE_READ_UNSUPPORTED",
    "EVENT_CANCEL_REQUESTED", "EVENT_DEGRADED", "EVENT_DELIVERY_COMMITTED",
    "EVENT_GENERATION_TERMINAL", "EVENT_KINDS", "EVENT_MODEL_CALL",
    "EVENT_RECOVERY_ACTION", "EVENT_RECOVERY_PREPARED", "EVENT_STEERING",
    "EVENT_TOOL_CALL", "EVENT_TURN_STARTED", "EVENT_TURN_TERMINAL",
    "JOURNAL_DIR_NAME", "MAX_EVENTS", "MAX_FILE_BYTES", "MAX_MODEL_CHARS",
    "MAX_OPEN_CALLS", "MAX_PROVIDER_CHARS", "MAX_REQUEST_CHARS",
    "MAX_REQUEST_MESSAGES", "MAX_ROUND_NO",
    "MAX_SUPPLEMENT_ATTACHMENT_BYTES", "MAX_SUPPLEMENT_FILE_BYTES",
    "MAX_SUPPLEMENT_ITEMS", "MAX_TRACKED_CALLS", "MAX_TURNS_KEPT", "PRUNE_SLACK",
    "MODEL_ABORTED", "MODEL_COMPLETED", "MODEL_FAILED", "MODEL_STARTED", "MODEL_STATES",
    "OUTCOME_ABANDONED", "OUTCOME_COMPLETED", "OUTCOME_FAILED", "OUTCOME_STOPPED",
    "OUTCOMES", "PHASES", "PHASE_ANSWER", "PHASE_PLANNER", "READ_BAD_STATES",
    "READ_CORRUPT", "READ_DISPATCH", "READ_INCOMPLETE", "READ_LEGACY", "READ_OK",
    "READ_OVERSIZE", "READ_UNSUPPORTED", "REWIND_DIR_NAME",
    "RECOVERY_CARD_TITLE", "RECOVERY_HEAD", "RECOVERY_SCAN_LIMIT", "RecoveryScan",
    "STEERING_INJECTED", "STEERING_OFFERED", "TOOL_PHASES", "TOOL_RESULT",
    "TOOL_STARTED", "TurnFold", "TurnJournal", "VERSION", "SupplementOffer",
    "SupplementStore", "clear_dispatch_intent", "delete_journal", "derive_delivery",
    "derive_terminal", "dispatch_path", "fold_events", "journal_dir", "journal_path",
    "load_dispatch_intents", "load_open_turns", "load_recovery", "load_turn",
    "record_dispatch_intent", "recovery_card_text", "recovery_text",
    "request_context_line", "rewind_dir",
    "supplement_store_path",
]
