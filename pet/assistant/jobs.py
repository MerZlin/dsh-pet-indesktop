# -*- coding: utf-8 -*-
"""长任务后台化**内核 + 数据层**：job 注册表（D3）。

缺口（`HARNESS-GAP-2026-10-31.md` §P0-5）：**没有 job 注册表，没有"跑完通知你"，
关窗即结束**。用户说"把这 20 个文件里的日期都改一下"然后切走，今天他要么盯着，
要么放弃。

本模块只做四件事，全部零 Qt、零线程、零轮询、零新依赖：

1. **注册表**：每个 job 有 id、属主（会话 + 回合）、状态（排队 / 运行 / 完成 /
   失败 / 取消）、进度、结果摘要、开始与结束时间。
2. **属主隔离**：按 `(会话, 属主)` 两级分桶。第二个会话（或同一会话的另一个回合）
   `get` 拿到 ``None``、`jobs` 拿到空元组、`cancel` / `finish` 拿到 ``False``——
   不是靠调用方自觉过滤，是**根本没查过那个桶**。
3. **完成通知**：终态时发一条 :class:`JobEvent`。去重复用 `notify.OncePerTurn`，
   限速是每个会话一个固定窗口的额度，载荷与 `notify.Notice` **同形**
   （:meth:`JobEvent.as_notice`）。出口仍是既有的 `AppShell.system_notify`
   （`entry.notifier_for`），**不新造总线**。
4. **落盘**：每个会话一个侧车 `<sessions[-<inst>]>/<ns>/jobs/<session>.json`
   ——与 `journal/` / `usage/` 同一套根，原子替换、有界、终态即写。
   关窗（:meth:`JobRegistry.close_session`）之后同一个或全新的注册表都读得回来。

**不做**（本批边界）：不接界面、不起 worker、不判"该不该转后台"。转后台的触发点
是既有的 `TURN_EXEC_BUDGET_S`，接线在下一批；worker 用协作式取消（关心跳的那一方
自己看 :attr:`Job.cancelled` 或接 `cancel=` 回调）。

三条纪律：

* **终态是终态**：取消之后迟到的 `finish` 不许把「已取消」翻成「完成」，排队中被
  取消的 job **永远不会**被提升成运行（否则用户点了停止却看到它在跑）。
* **有界**：并发 / 活动任务 / 保留条数 / 摘要长度 / 事件条数 / 缓存会话数各有写死
  的上限（见文件末尾那组常量）。超出时**拒绝**（``None``）而不是无界增长。
* **坏数据不抛**：侧车读到坏 JSON、运行时版本不认识、磁盘写不出去，一律降级
  （空列表 / 只丢落盘），绝不让一个后台任务把回合炸掉。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import notify as notify_mod
from . import terminal_report
from . import turn_journal as journal_mod
from .namespace import ASSISTANT_NAMESPACE

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 状态
#: 排队（有空位才启动）/ 运行 / 未确认 / 完成 / 失败 / 取消。终态三个不可再变。
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
#: **未确认**（H0-F06 的下游）：这一轮的连接断了，服务端可能还在跑，执行结果未知。
#: 它既不是 `running`（那就成了假忙：界面上一直转圈，实际什么都没有在等）也不是终态
#: （`failed` / `cancelled` 都是替未知下结论）。所以是第六档、**非终态**——四态仍然
#: 四个，`TERMINAL_STATUSES` 一个字都没变。
STATUS_UNCONFIRMED = "unconfirmed"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
#: 第七档（W30-N07，2026-11-17）：**已交付但没有任何独立判据核验过**。它与 `done`
#: 和 `failed` 都不同——答复真的交付了（durable 正文读得回来），只是这一轮没有任何
#: 检查判定过它。它是**终态**（这一轮结束了），但既不能说"已完成"、也不能染失败红：
#: `HarnessProjection.job_view()` 里漏映射就会落到 `failed` 缺省值，界面随即把用户的
#: 正常答复涂成失败。
STATUS_DELIVERED_UNVERIFIED = "delivered_unverified"

STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_UNCONFIRMED,
            STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED,
            STATUS_DELIVERED_UNVERIFIED)

#: 终态：一旦进入就不再接受任何变化。
TERMINAL_STATUSES = frozenset({STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED,
                               STATUS_DELIVERED_UNVERIFIED})

#: 侧车文件格式版本（不认识的版本按"读不到"处理，不猜）。
VERSION = 1

#: 目录名：与 `journal/` / `plan/` / `usage/` 同级，同一命名空间下的旁路。
JOBS_DIR_NAME = "jobs"

#: 关窗时结算的取消原因（与用户自己点的取消分开记）。
CANCEL_OWNER_CLOSED = "owner-closed"
#: 载入时发现的孤儿「运行中」记录的结算原因（进程没了，它不可能还在跑）。
INTERRUPTED = "interrupted"
#: 用户自己核对完之后**放弃**这一条（H0-W5b④）：它不是"取消了一次执行"，而是
#: "这件事我不再跟了"。与上面两个原因分开记，回看时能分清是谁的原因。
CANCEL_USER_DISMISSED = "user-dismissed-unconfirmed"

# ---------------------------------------------------------------- 「未确认」的人工处置
#: 「我核对过：这一轮做成了」——**人**的判断，不是系统结论。
VERDICT_DONE = "done"
#: 「我核对过：这一轮没做成」——同上。
VERDICT_FAILED = "failed"
#: 「我不再跟这一条了」——既不是做成也不是没做成。
VERDICT_DISMISS = "dismiss"
#: 允许的判决闭集。空串/拼错/别的状态字一律拒绝：**替未知下结论**正是这一档要防的事。
UNCONFIRMED_VERDICTS = (VERDICT_DONE, VERDICT_FAILED, VERDICT_DISMISS)
#: 人工判决在记录里自带的前缀：回看时必须看得出这不是系统判的。
VERDICT_SOURCE = "人工核对"

# ---------------------------------------------------------------- 上限（全部写死）
#: 一个会话最多同时**运行**几个 job；第 5 个排队，等有空位自动启动。
MAX_RUNNING_PER_SESSION = 4
#: 一个会话最多同时存在几个**活动**（运行 + 排队）job；再注册直接拒绝。
MAX_ACTIVE_PER_SESSION = 8
#: 一个会话最多保留几条记录（终态优先淘汰最旧的；活动任务永不淘汰）。
MAX_JOBS_PER_SESSION = 32
#: 进程内最多缓存几个会话的注册表（最久未动且已全部终态的会话被挤出内存，
#: 文件仍在磁盘上，读侧会瞬时读回）。
MAX_SESSIONS = 8

TITLE_MAX_CHARS = 80
SUMMARY_MAX_CHARS = 200
NOTE_MAX_CHARS = 120
ERROR_MAX_CHARS = 120
OWNER_MAX_CHARS = 64
KIND_MAX_CHARS = 32

#: 单个侧车文件字节上限：32 条 × 每条约 400 字节，正常 ≪ 64 KB。
MAX_STORE_BYTES = 256 * 1024

#: 「这个 job 已经发过通知」的记录条数上限（复用 `notify.OncePerTurn` 的账本）。
EVENT_MEMORY = 256
#: 每个会话在 `EVENT_WINDOW_S` 秒内最多发几条完成通知，其余如实计数压掉。
EVENT_BURST = 3
EVENT_WINDOW_S = 10.0
#: 通知正文长度上限（"任务「…」做完了，点一下回到那一轮结果"远短于此）。
NOTICE_BODY_MAX_CHARS = 160

#: 会话 id 形状：它同时是侧车文件名，非法输入是调用错误（不猜位置）。
#: 与 `turn_journal._SESSION_ID_RE` 逐字相同，漂移由用例钉住。
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: 控制字符（含换行）：用户可见文本里一律去掉，避免摘要把行撑开。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_ELLIPSIS = "…"
_TAIL = "，点一下回到那一轮结果"
_FAILED_TAIL = "，点一下回到那一轮看现场"


# ---------------------------------------------------------------- 清洗
def _clip(value, limit: int) -> str:
    """去控制字符 + 截断到上限（截断标记占一个字符位，总长正好 ``limit``）。"""
    text = "" if value is None else str(value)
    text = _CONTROL_RE.sub("", text).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + _ELLIPSIS


def _fraction(value) -> float | None:
    """进度：只认有限数，夹到 [0, 1]；别的一律 ``None``（未知就是未知，不伪造成 0）。"""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return min(1.0, max(0.0, number))


def _timestamp(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def is_valid_session_id(value) -> bool:
    """这个字符串能不能当会话（= 侧车文件名）用。"""
    return bool(SESSION_ID_RE.match(str(value or "")))


def summary_line(text) -> str:
    """→ 回复的第一行：任务的「结果摘要」（过长由注册表的 `SUMMARY_MAX_CHARS` 裁剪）。

    放在本模块而不是面板里：摘要的读者与上限都是注册表的（`_clip` 同一把尺子），
    面板只交正文。
    """
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


# ---------------------------------------------------------------- job 快照
@dataclass(frozen=True)
class Job:
    """一个 job 的**只读快照**（注册表内部另有可变记录，调用方拿不到它）。"""

    job_id: str
    session_id: str
    owner: str
    kind: str
    title: str
    status: str
    progress: float | None = None
    note: str = ""
    summary: str = ""
    error: str = ""
    cancel_reason: str = ""
    turn_id: str = ""
    created_at: float = 0.0
    started_at: float | None = None
    ended_at: float | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def duration_s(self) -> float | None:
        """从开始到结束的秒数（还没开始时 ``None``，没结束时 ``None``）。"""
        if self.started_at is None or self.ended_at is None:
            return None
        return self.ended_at - self.started_at


@dataclass
class _Job:
    """注册表内部的可变记录（`on_start` / `cancel` 两个协作式回调只存在这里）。"""

    job_id: str
    session_id: str
    owner: str
    kind: str
    title: str
    status: str
    turn_id: str
    created_at: float
    progress: float | None = None
    note: str = ""
    summary: str = ""
    error: str = ""
    cancel_reason: str = ""
    started_at: float | None = None
    ended_at: float | None = None
    on_start: Callable[[Job], None] | None = None
    cancel: Callable[[Job], None] | None = None

    def snapshot(self) -> Job:
        return Job(
            job_id=self.job_id, session_id=self.session_id, owner=self.owner,
            kind=self.kind, title=self.title, status=self.status,
            progress=self.progress, note=self.note, summary=self.summary,
            error=self.error, cancel_reason=self.cancel_reason, turn_id=self.turn_id,
            created_at=self.created_at, started_at=self.started_at, ended_at=self.ended_at,
        )

    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


# ---------------------------------------------------------------- 完成事件
@dataclass(frozen=True)
class JobEvent:
    """一条「这个 job 结束了」的事实，**与 `notify.Notice` 同形**。

    后七个字段就是 `notify.Notice` 的那七个（同名同义）：接线只要
    ``notifier(event.title, event.body, on_click=...)``，不需要把字段重新拼一遍。
    任务本身的名字在 :attr:`job_title`（与通知标题 :attr:`title` 分开，别混）。
    """

    instance_id: str
    session_id: str
    turn_id: str
    outcome: str
    code: str
    title: str
    body: str
    job_id: str
    owner: str
    kind: str
    status: str
    job_title: str
    summary: str
    error: str

    def as_notice(self) -> notify_mod.Notice:
        """→ 既有通知通道的 ``Notice``（标题/正文/点击回跳要用的四个 id）。"""
        return notify_mod.Notice(
            instance_id=self.instance_id, session_id=self.session_id,
            turn_id=self.turn_id, outcome=self.outcome, code=self.code,
            title=self.title, body=self.body,
        )


def _event_body(status: str, title: str) -> str:
    """正文：说清是哪件事 + 点一下回到哪（措辞与既有后台交付通知同一节奏）。"""
    name = _clip(title, TITLE_MAX_CHARS)
    label = f"任务「{name}」" if name else "一个后台任务"
    if status == STATUS_FAILED:
        return _clip(label + "没做成" + _FAILED_TAIL, NOTICE_BODY_MAX_CHARS)
    if status == STATUS_DELIVERED_UNVERIFIED:
        # 第五态（W30-N07）：措辞只有一个出处（`terminal_report`），而且**不许**说
        # "做完了"——那一句是关于工作本身的断言，这一档只证明答复已交付。
        return _clip(
            label + terminal_report.DELIVERED_UNVERIFIED_STATE.rstrip("。") + _TAIL,
            NOTICE_BODY_MAX_CHARS)
    return _clip(label + "做完了" + _TAIL, NOTICE_BODY_MAX_CHARS)


def _event_outcome(status: str) -> str:
    """四值口径取自 Turn Journal 的常量（同一个词，不另造一套）。

    第五态例外：产品四值里没有一个能诚实表达"已交付但没被核验"（落 failed 就是假失败、
    落 completed 就是伪称验证），所以它给 ``""``——载荷里的 `code` 就是那个状态本身，
    `notify.short_phrase` 按正文认词（正文里既没有"做完了"也没有"没做成"）。
    """
    if status == STATUS_FAILED:
        return journal_mod.OUTCOME_FAILED
    if status == STATUS_DELIVERED_UNVERIFIED:
        return ""
    return journal_mod.OUTCOME_COMPLETED


# ---------------------------------------------------------------- 路径
def _sessions_root(config, instance_id: str = "") -> Path | None:
    """`sessions[-<inst>]`（与 `turn_journal._sessions_root` 同一份公式）。"""
    base = str(getattr(config, "dir", "") or "").strip()
    if not base:
        return None
    identity = str(instance_id or getattr(config, "instance_id", "") or "").strip()
    suffix = f"-{identity}" if identity and identity != "slot-0" else ""
    return Path(base) / f"sessions{suffix}"


def jobs_root(config, *, instance_id: str = "") -> Path | None:
    """→ `<sessions[-<inst>]>/<ns>/jobs`；没有配置目录 → ``None``（不猜位置）。"""
    root = _sessions_root(config, instance_id)
    if root is None:
        return None
    return root / ASSISTANT_NAMESPACE / JOBS_DIR_NAME


def jobs_path(config, session_id, *, instance_id: str = "") -> Path | None:
    """→ 某条会话的 job 侧车路径；非法会话 id / 没有配置目录 → ``None``。"""
    root = jobs_root(config, instance_id=instance_id)
    if root is None or not is_valid_session_id(session_id):
        return None
    return root / f"{session_id}.json"


def weak_callback(owner, name):
    """把一个对象的方法包成**弱引用回调**（注册表/常驻对象持有它不会钉住 owner）。

    为什么需要（2026-10-31 生命周期回归）：`JobRegistry` 是纯 Python 常驻对象，直接存
    `owner.method` 会形成 `QWidget → registry → bound method → QWidget` 的环；C++ 已
    delete 之后 shiboken wrapper 不会像普通对象那样被 GC 收掉，反复开关面板就泄漏。
    owner 已被回收时回调静默 no-op（终态变化本来就不再有人要看）。
    """
    ref = weakref.ref(owner)

    def _call(*args, **kwargs):
        target = ref()
        if target is None:
            return None
        callback = getattr(target, str(name), None)
        if callable(callback):
            return callback(*args, **kwargs)
        return None

    return _call


def title_line(text) -> str:
    """任务名 = 用户那句话的第一行（注册表自己会裁到 `TITLE_MAX_CHARS`）。"""
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def note_turn(registry, record, text) -> bool:
    """把"现在在做什么"推到这条 job 的进度说明上（总数未知，所以不编百分比）。

    只有运行中的 job 接受（内核口径）；账本没登记/registry 缺失时静默 no-op——进度是旁路。
    """
    note = str(text or "").strip()
    if not note or registry is None or not record:
        return False
    try:
        return bool(registry.progress(record["session_id"], record["job_id"], None,
                                      owner=record["owner"], note=note))
    except Exception:  # noqa: BLE001 - 进度是旁路
        log.debug("任务进度更新失败（已忽略）", exc_info=True)
        return False


def register_turn(registry, plan) -> tuple:
    """在**真正派发之前**把这一轮登记成 job → ``(快照, 把手)``；登记不了就是 ``(None, None)``。

    失败（会话 id 不合法 / 活动任务已满 / 注册表拒绝）一律降级成"这一轮没有任务记录"：
    任务中心是旁路，不许因为它拦下一次真派发。
    """
    if registry is None:
        return None, None
    session_id = str(getattr(getattr(plan, "session", None), "session_id", "") or "")
    turn_uid = str(getattr(getattr(plan, "user_message", None), "message_id", "") or "")
    title = title_line(getattr(getattr(plan, "user_message", None), "content", ""))
    try:
        job = registry.register(session_id, turn_uid, "turn", title=title, turn_id=turn_uid)
    except Exception:  # noqa: BLE001 - 同上：登记失败不拦派发
        log.warning("任务登记失败（这一轮不登记）", exc_info=True)
        return None, None
    if job is None:
        return None, None
    return job, {"session_id": job.session_id, "job_id": job.job_id, "owner": job.owner}


def settle_turn(registry, record, outcome, *, summary: str = "", error: str = "") -> bool:
    """结算一条「本轮」job（``done`` / ``failed`` / ``cancelled`` /
    ``delivered_unverified``）→ 是否真结算了。

    面板那一侧只负责把手（句柄）摘下来并刷新界面；**几种结局怎么落到注册表**是任务
    终态自己的事，写在这里而不是骨架文件里（`JobRegistry` 的终态不可变，这一层是
    唯一允许写它的地方：迟到的"好消息"由内核自己拒绝，第二道保险在这里）。

    ``delivered_unverified``（W30-N07 第五态）必须**在** ``else`` 之前显式判掉：那一支
    是「取消」，落进去就等于把"已交付、未核验"记成"用户停了它"。
    """
    if registry is None or not record:
        return False
    session_id = record["session_id"]
    job_id = record["job_id"]
    owner = record["owner"]
    try:
        if outcome == "done":
            settled = registry.finish(session_id, job_id, owner=owner, ok=True, summary=summary)
        elif outcome == "failed":
            settled = registry.finish(session_id, job_id, owner=owner, ok=False, error=error)
        elif outcome == STATUS_DELIVERED_UNVERIFIED:
            settled = registry.deliver_unverified(
                session_id, job_id, owner=owner, summary=summary)
        else:
            settled = registry.cancel(session_id, job_id, owner=owner, reason="user_stop")
    except Exception:  # noqa: BLE001 - 结算失败只记日志（旁路不许改回合结果）
        log.warning("任务结算失败（这一轮的结果不受影响）", exc_info=True)
        return False
    return bool(settled)


def mark_unconfirmed(registry, record, note: str, *, error: str = "") -> bool:
    """把一条「本轮」job 标成**未确认**（连接断了，执行结果未知）→ 是否真标了。

    与 :func:`settle_turn` 并列的第三条路：那里是三种**已知**结局，这里是"未知"。
    落在这一层而不是骨架文件里的理由相同——任务状态怎么变是注册表的事实，面板只
    负责刷新界面。

    `record` 为空/注册表不可用一律 ``False``：旁路不允许因为它拦住回合。
    """
    if registry is None or not record:
        return False
    try:
        return bool(registry.mark_unconfirmed(
            record["session_id"], record["job_id"], owner=record["owner"],
            note=note, error=error))
    except Exception:  # noqa: BLE001 - 标注失败只记日志（这一轮的结果不受影响）
        log.warning("任务标注「未确认」失败（这一轮的结果不受影响）", exc_info=True)
        return False


def resolve_unconfirmed(registry, record, verdict, *, note: str = "") -> bool:
    """「未确认」的人工处置 → 是否真的收掉了（H0-W5b④）。

    为什么必须有这条路：`mark_unconfirmed` 之后那条 job 既不是运行中也不是终态，
    **没有任何自动路径**会把它收掉（这是对的——替未知下结论正是 F06 要修的缺陷），
    所以修前它只会一直停在「未确认」上，用户不知道能做什么。

    三个判决，一个都不许含糊（`:data:`UNCONFIRMED_VERDICTS`` 是闭集，其余一律
    ``False`` 且状态不变）：

    * :data:`VERDICT_DONE` / :data:`VERDICT_FAILED` —— **人**核对过产物之后的判断。
      记录里写明是人工判的（:data:`VERDICT_SOURCE` 前缀 + 用户自己那句话），
      回看时不会被当成系统结论；
    * :data:`VERDICT_DISMISS` —— 不再跟这一条，结算成「已取消」并留下
      :data:`CANCEL_USER_DISMISSED`：它不是"做成/没做成"，更不是"用户按了停止"。

    "重新连接"不在这里：那是**先接上再让真实终态结算**，属于 `HarnessLane.reconnect`
    的事，本函数因此不接受 `"reconnect"`。
    """
    if registry is None or not record:
        return False
    source = str(verdict or "").strip()
    if source not in UNCONFIRMED_VERDICTS:
        return False
    session_id = record["session_id"]
    job_id = record["job_id"]
    owner = record["owner"]
    said = str(note or "").strip()
    try:
        if source == VERDICT_DISMISS:
            return bool(registry.cancel(
                session_id, job_id, owner=owner, reason=CANCEL_USER_DISMISSED))
        if source == VERDICT_DONE:
            summary = f"{VERDICT_SOURCE}：做成了" + (f" · {said}" if said else "")
            return bool(registry.finish(
                session_id, job_id, owner=owner, ok=True, summary=summary))
        error = f"{VERDICT_SOURCE}：没做成" + (f" · {said}" if said else "")
        return bool(registry.finish(
            session_id, job_id, owner=owner, ok=False, error=error))
    except Exception:  # noqa: BLE001 - 处置失败只记日志（旁路不许改回合结果）
        log.warning("「未确认」的任务处置失败（不影响回合结果）", exc_info=True)
        return False


def registry_for(config, *, instance_id: str = "", sink=None, on_change=None,
                 clock=None, mono=None) -> "JobRegistry | None":
    """按配置装配一个注册表（接线方唯一入口；侧车根与 journal/usage 同根）。"""
    root = jobs_root(config, instance_id=instance_id)
    if root is None:
        return None
    return JobRegistry(
        root, instance_id=str(instance_id or getattr(config, "instance_id", "") or ""),
        sink=sink, on_change=on_change,
        clock=clock or _default_clock, mono=mono or _default_mono,
    )


def _default_clock() -> float:
    import time

    return time.time()


def _default_mono() -> float:
    import time

    return time.monotonic()


# ---------------------------------------------------------------- 分桶
@dataclass
class _Bucket:
    """一个会话的注册表桶：内存里就是这些，磁盘上是一个 JSON 文件。"""

    session_id: str
    jobs: dict[str, _Job] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    #: 最近发出去的通知时间戳（单调钟），长度 ≤ `EVENT_BURST`。
    stamps: deque = field(default_factory=deque)
    #: 被限速压掉的通知条数（如实计数，供诊断与用例核对）。
    suppressed: int = 0
    dirty: bool = False

    def active(self) -> int:
        # 「未确认」两处**都不算**：它没在跑（占着运行名额会让下一条永远排队），也不是
        # 一件"活动中的任务"（用户要处理的那条事实由常显问题行与任务记录表达）。它同时
        # 不是终态，所以既不会被 `_trim` 淘汰，也不会被 `_promote` 抬成运行。
        return sum(1 for job in self.jobs.values() if job.status in (STATUS_QUEUED, STATUS_RUNNING))

    def running(self) -> int:
        return sum(1 for job in self.jobs.values() if job.status == STATUS_RUNNING)


# ---------------------------------------------------------------- 注册表
class JobRegistry:
    """一进程一个（也可以按宠分开建，根目录跟着实例走）。

    线程安全：内部一把 ``RLock``；**回调一律在锁外**调用（回调里再进注册表不会死锁）。
    没有线程、没有定时器、没有轮询——所有推进都由公开方法的调用触发。
    """

    def __init__(self, root, *, instance_id: str = "", sink=None, on_change=None,
                 clock=None, mono=None) -> None:
        self._root = Path(root)
        self._instance_id = str(instance_id or "")
        self._sink = sink
        self._on_change = on_change
        self._clock = clock or _default_clock
        self._mono = mono or _default_mono
        self._lock = threading.RLock()
        self._buckets: "OrderedDict[str, _Bucket]" = OrderedDict()
        #: 侧车目录建一次就够（Windows 上 `mkdir(parents=True, exist_ok=True)` 实测 274 µs）。
        self._dir_ready = False
        #: 去重账本：复用既有通知通道的"先占位再发"原语，有界。
        self._claimed = notify_mod.OncePerTurn(limit=EVENT_MEMORY)

    # ------------------------------------------------------------ 诊断
    def __len__(self) -> int:
        """缓存中的会话数（≤ `MAX_SESSIONS`）。"""
        with self._lock:
            return len(self._buckets)

    def stats(self) -> dict:
        """一眼看清内存占用：缓存会话数 / 内存里几条记录 / 被限速压掉几条。"""
        with self._lock:
            jobs = sum(len(bucket.jobs) for bucket in self._buckets.values())
            suppressed = sum(bucket.suppressed for bucket in self._buckets.values())
            return {"sessions": len(self._buckets), "jobs": jobs, "suppressed": suppressed}

    # ------------------------------------------------------------ 公开：注册
    def register(self, session_id, owner, kind, *, title: str = "", turn_id: str = "",
                 on_start: Callable[[Job], None] | None = None,
                 cancel: Callable[[Job], None] | None = None) -> Job | None:
        """登记一个 job → 快照；会话 id 非法或这一会话已满 → ``None``。

        有空位就是「运行」，没空位就是「排队」，等 `_promote` 把它抬起来
        （那时才叫 ``on_start``，且**只叫一次**）。``cancel`` 是协作式停止回调：
        用户点取消时被叫一次，worker 该在这时收手。
        """
        key = str(session_id or "")
        if not is_valid_session_id(key):
            return None
        now = self._clock()
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            bucket = self._bucket_for_write(key)
            if bucket is None:
                return None
            active = bucket.active()
            if active >= MAX_ACTIVE_PER_SESSION:
                return None                     # 满了就拒绝，不排队到天荒地老
            job = _Job(
                job_id=uuid.uuid4().hex[:16],
                session_id=key,
                owner=_clip(owner, OWNER_MAX_CHARS) or key,
                kind=_clip(kind, KIND_MAX_CHARS) or "job",
                title=_clip(title, TITLE_MAX_CHARS),
                status=STATUS_RUNNING if bucket.running() < MAX_RUNNING_PER_SESSION else STATUS_QUEUED,
                turn_id=_clip(turn_id, OWNER_MAX_CHARS),
                created_at=now,
                on_start=on_start,
                cancel=cancel,
            )
            if job.status == STATUS_RUNNING:
                job.started_at = now
            bucket.jobs[job.job_id] = job
            bucket.order.append(job.job_id)
            bucket.dirty = True
            self._trim(bucket)
            snapshot = job.snapshot()
            self._collect_change(effects, snapshot)
            self._promote(bucket, effects)
        self._run(effects)
        return snapshot

    # ------------------------------------------------------------ 公开：查询
    def get(self, session_id, job_id, *, owner=None) -> Job | None:
        """→ 快照；不属于这个会话/这个属主 → ``None``（与"不存在"不可区分）。"""
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return None
        with self._lock:
            job = self._find(bucket, job_id, owner)
            return None if job is None else job.snapshot()

    def jobs(self, session_id, *, owner=None, status=None, limit=None) -> tuple[Job, ...]:
        """→ 这个会话的记录，**最新在前**；可按属主/状态收窄（会话级视图不过滤属主）。

        ``owner`` 给定时只返回该属主自己的 job——另一回合在这里看不到东西。
        """
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return ()
        wanted = str(status) if status is not None else None
        with self._lock:
            rows: list[Job] = []
            for key in reversed(bucket.order):
                job = bucket.jobs.get(key)
                if job is None:
                    continue
                if owner is not None and job.owner != str(owner):
                    continue
                if wanted is not None and job.status != wanted:
                    continue
                rows.append(job.snapshot())
                if isinstance(limit, int) and limit > 0 and len(rows) >= limit:
                    break
            return tuple(rows)

    # ------------------------------------------------------------ 公开：推进
    def progress(self, session_id, job_id, value=None, *, owner=None, note=None) -> bool:
        """更新进度（只有「运行中」接受）；非法值一律忽略并返回 ``False``。

        进度**不逐次落盘**：每步都写等于给磁盘上刑；它随该 job 的下一次终态写入
        一起落盘（终态那一笔必然带上最后的进度）。

        **``value=None`` + 有 ``note`` 时只更新说明**（D3 接线批，2026-10-31）：助手
        回合的总步数是未知的（工具链走到哪算哪），界面要说"现在在做什么"却没有任何
        诚实的百分比可给。让这一支只写 `note`、**progress 保持 `None`**（未知就是未知，
        绝不为了满足形状伪造一个 0 或 100）。`value` 非法且没给 `note` 时仍然拒绝。
        """
        amount = _fraction(value)
        has_note = note is not None
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return False
        if amount is None and not has_note:
            return False
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            job = self._find(bucket, job_id, owner)
            if job is None or job.status != STATUS_RUNNING:
                return False
            if amount is not None:
                job.progress = amount
            job.note = _clip(note, NOTE_MAX_CHARS) if has_note else job.note
            bucket.dirty = True
            self._collect_change(effects, job.snapshot())
        self._run(effects)
        return True

    def finish(self, session_id, job_id, *, owner=None, ok: bool = True,
               summary: str = "", error: str = "") -> bool:
        """结算一个 job（完成或失败）→ 是否真的结算了。

        终态之后再叫一律 ``False``（迟到的"好消息"不许改写已经发生的失败或取消）。
        """
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return False
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            job = self._find(bucket, job_id, owner)
            if job is None or job.is_terminal():
                return False
            job.status = STATUS_DONE if ok else STATUS_FAILED
            job.ended_at = self._clock()
            if job.started_at is None:
                job.started_at = job.ended_at
            # L6：终态记录不许再写着"正在…"——活动行在终态那一刻就作废（不是界面
            # 侧记得清一次，而是记录本身就清了）。
            job.note = ""
            job.summary = _clip(summary, SUMMARY_MAX_CHARS)
            job.error = _clip(error, ERROR_MAX_CHARS)
            bucket.dirty = True
            self._trim(bucket)
            self._flush(bucket)
            event = self._collect_sink(bucket, job)
            self._collect_change(effects, job.snapshot())
            self._promote(bucket, effects)
            if event is not None:
                effects.append((self._sink, event))
        self._run(effects)
        return True

    def deliver_unverified(self, session_id, job_id, *, owner=None,
                           summary: str = "") -> bool:
        """结算成**中性终止** `delivered_unverified` → 是否真的结算了。

        为什么不是复用 `finish(ok=...)`：那两个值是"做成"与"没做成"，而第五态两样都
        不是——答复真的交付了（正文来自 durable 交付），只是这一轮没有任何判据判定过。
        落 `failed` 会把用户的答复判成失败，落 `done` 是伪称验证通过；所以它有自己的
        终态值。终态不可变的纪律照旧：已经终态的一律 ``False``。
        """
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return False
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            job = self._find(bucket, job_id, owner)
            if job is None or job.is_terminal():
                return False
            job.status = STATUS_DELIVERED_UNVERIFIED
            job.ended_at = self._clock()
            if job.started_at is None:
                job.started_at = job.ended_at
            job.note = ""
            job.summary = _clip(summary, SUMMARY_MAX_CHARS)
            # `error` 留空：这一档没有"失败原因"，把一句中性结论塞进 `error` 会让
            # 卡片/通知把它当失败原因去渲染。
            job.error = ""
            bucket.dirty = True
            self._trim(bucket)
            self._flush(bucket)
            event = self._collect_sink(bucket, job)
            self._collect_change(effects, job.snapshot())
            self._promote(bucket, effects)
            if event is not None:
                effects.append((self._sink, event))
        self._run(effects)
        return True

    def cancel(self, session_id, job_id, *, owner=None, reason: str = "") -> bool:
        """取消 → 是否真的取消了（already 终态或不属于本会话/本属主 → ``False``）。

        状态**立刻**结算成「已取消」并离开「运行中」——不许留一个"取消请求中"
        这种半截状态让界面一直转圈；随后在锁外叫一次协作式停止回调。
        """
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return False
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            job = self._find(bucket, job_id, owner)
            if job is None or job.is_terminal():
                return False
            was_running = job.status == STATUS_RUNNING
            job.status = STATUS_CANCELLED
            job.ended_at = self._clock()
            if job.started_at is None:
                job.started_at = job.ended_at
            job.note = ""
            job.cancel_reason = _clip(reason, ERROR_MAX_CHARS) or "cancelled"
            bucket.dirty = True
            self._flush(bucket)
            self._collect_change(effects, job.snapshot())
            if was_running and job.cancel is not None:
                effects.append((job.cancel, job.snapshot()))
            self._promote(bucket, effects)
        self._run(effects)
        return True

    def mark_unconfirmed(self, session_id, job_id, *, owner=None, note: str = "",
                         error: str = "") -> bool:
        """把一条**还在跑**的 job 标成「未确认」→ 是否真标了。

        三件事一次做完，缺一条都会让界面继续撒谎：

        * 状态离开 `running`——它不是"还在跑"，一直在转圈就是假忙；
        * **不是终态**：`ended_at`/`cancel_reason` 一个字都不写，`failed`/`cancelled`
          都是替未知下结论（H0-F06 的纪律：断链不是结局）；
        * 说明与原因留下来（`note`/`error`），用户才有东西可以核对。

        已经是终态、已经被标过、或不属于本属主 → ``False``（幂等，不翻案）。
        """
        bucket = self._bucket_for_read(session_id)
        if bucket is None:
            return False
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            job = self._find(bucket, job_id, owner)
            if job is None or job.is_terminal():
                return False
            if job.status == STATUS_UNCONFIRMED and job.note == _clip(note, NOTE_MAX_CHARS):
                # 同一条事实再说一遍不是一条新事实（重复标注只算一次）。
                return True
            job.status = STATUS_UNCONFIRMED
            job.note = _clip(note, NOTE_MAX_CHARS)
            if error:
                job.error = _clip(error, ERROR_MAX_CHARS)
            bucket.dirty = True
            self._flush(bucket)
            # 运行名额确实空出来了（它没在跑）：排队的可以往前走。
            self._promote(bucket, effects)
            self._collect_change(effects, job.snapshot())
        self._run(effects)
        return True

    def close_session(self, session_id) -> int:
        """关窗：把这个会话还活动着的 job 结算成「已取消（关窗）」并落盘 → 结算条数。

        之后内存里不再留着这条会话（用户关掉的窗口不该继续占内存），但**结果仍在
        磁盘上**——``jobs()`` 会把它瞬时读回来，这就是"关窗之后还查得到"。
        """
        key = str(session_id or "")
        if not is_valid_session_id(key):
            return 0
        effects: list[tuple[Callable, Job]] = []
        with self._lock:
            bucket = self._buckets.pop(key, None)
            if bucket is None:
                bucket = self._read_bucket(key)   # 不缓存：关掉的会话不占内存
            settled: list[_Job] = []
            now = self._clock()
            for job in list(bucket.jobs.values()):
                if job.is_terminal():
                    continue
                job.status = STATUS_CANCELLED
                job.ended_at = now
                if job.started_at is None:
                    job.started_at = now
                job.cancel_reason = CANCEL_OWNER_CLOSED
                bucket.dirty = True
                settled.append(job)
            if bucket.dirty:
                self._flush(bucket)
            for job in settled:
                if job.cancel is not None:
                    effects.append((job.cancel, job.snapshot()))
        self._run(effects)
        return len(settled)

    # ------------------------------------------------------------ 内部：分桶与载入
    def _store_path(self, session_id: str) -> Path:
        return self._root / f"{session_id}.json"

    def _bucket_for_write(self, session_id: str) -> _Bucket | None:
        """要写东西的分桶：没有就腾位置建一个；腾不出来 → ``None``（拒绝，不增长）。"""
        bucket = self._buckets.get(session_id)
        if bucket is not None:
            self._buckets.move_to_end(session_id)
            return bucket
        if not self._make_room():
            return None
        bucket = self._read_bucket(session_id)
        self._buckets[session_id] = bucket
        return bucket

    def _bucket_for_read(self, session_id) -> _Bucket | None:
        """只读的分桶：缓存里有就用；没有就读一次（内存满了就**不缓存**）。"""
        key = str(session_id or "")
        if not is_valid_session_id(key):
            return None
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is not None:
                self._buckets.move_to_end(key)
                return bucket
            bucket = self._read_bucket(key)
            if len(self._buckets) < MAX_SESSIONS:
                self._buckets[key] = bucket
            return bucket

    def _make_room(self) -> bool:
        """挤掉一个"最久没动且已全部终态"的会话；一个都挤不掉 → ``False``。"""
        while len(self._buckets) >= MAX_SESSIONS:
            victim = None
            for key, bucket in self._buckets.items():
                if bucket.active() == 0:
                    victim = (key, bucket)
                    break
            if victim is None:
                return False
            key, bucket = victim
            if bucket.dirty:
                self._flush(bucket)
            self._buckets.pop(key, None)
        return True

    def _read_bucket(self, session_id: str) -> _Bucket:
        """从侧车读一个会话；坏文件/坏行/超大文件一律降级成空（不抛）。"""
        bucket = _Bucket(session_id)
        payload = self._read_payload(self._store_path(session_id))
        if payload is None:
            return bucket
        rows = payload.get("jobs")
        if not isinstance(rows, list):
            return bucket
        loaded: list[_Job] = []
        for row in rows:
            job = _job_from_payload(row, session_id)
            if job is not None:
                loaded.append(job)
        now = self._clock()
        for job in loaded[-MAX_JOBS_PER_SESSION:]:
            if not job.is_terminal() and job.status != STATUS_UNCONFIRMED:
                # 进程都没了，它不可能还在跑：如实结算成已取消（原因 interrupted）。
                #
                # **「未确认」不动**（H0-W5b④）：它说的就是"执行结果未知、等用户核对"，
                # 进程退出不改变这个事实。把它写成 `cancelled/interrupted` 是替未知
                # 下结论——而"重启之后那条还是一条未确认的任务"正是它要留住的东西。
                job.status = STATUS_CANCELLED
                job.ended_at = job.ended_at if job.ended_at is not None else now
                job.note = ""
                job.error = INTERRUPTED
                job.cancel_reason = job.cancel_reason or INTERRUPTED
                bucket.dirty = True
            bucket.jobs[job.job_id] = job
            bucket.order.append(job.job_id)
        if bucket.dirty:
            self._flush(bucket)          # 与磁盘对齐，下一次读不会又是"运行中"
        return bucket

    def _read_payload(self, path: Path) -> dict | None:
        try:
            if path.stat().st_size > MAX_STORE_BYTES:
                log.warning("任务侧车超过上限，按读不到处理：%s", path.name)
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("version") != VERSION:
            return None
        return data

    # ------------------------------------------------------------ 内部：写盘 / 淘汰 / 提升
    def _ensure_dir(self) -> None:
        """侧车目录只建一次：Windows 上 `mkdir(parents=True, exist_ok=True)` 实测 274 µs/次，
        而每个 job 终态都要写一次盘——不缓存这一步等于白送这部分开销。"""
        if self._dir_ready:
            return
        self._root.mkdir(parents=True, exist_ok=True)
        self._dir_ready = True

    def _flush(self, bucket: _Bucket) -> None:
        """原子写这个会话的侧车（写不出去只记一条警告：磁盘坏了也不许炸回合）。"""
        rows = [_job_payload(bucket.jobs[key]) for key in bucket.order if key in bucket.jobs]
        payload = {"version": VERSION, "session": bucket.session_id, "jobs": rows}
        path = self._store_path(bucket.session_id)
        try:
            self._ensure_dir()
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            self._dir_ready = False      # 目录被外部删掉时下一次重新建
            log.warning("任务侧车写入失败（%s）：%s", type(exc).__name__, path.name)
            return
        bucket.dirty = False

    def _trim(self, bucket: _Bucket) -> None:
        """保留上限：先淘汰最旧的**终态**记录；活动任务一条都不淘汰。"""
        while len(bucket.order) > MAX_JOBS_PER_SESSION:
            victim = None
            for key in bucket.order:
                job = bucket.jobs.get(key)
                if job is not None and job.is_terminal():
                    victim = key
                    break
            if victim is None:
                return
            bucket.order.remove(victim)
            bucket.jobs.pop(victim, None)

    def _promote(self, bucket: _Bucket, effects: list) -> None:
        """把排队中最旧的那条抬成运行（还有空位就继续），``on_start`` 只叫一次。"""
        running = bucket.running()      # 只数一次：每轮重扫全部记录是 O(n²)（实测 48 µs → 见报告）
        while running < MAX_RUNNING_PER_SESSION:
            candidate = None
            for key in bucket.order:
                job = bucket.jobs.get(key)
                if job is not None and job.status == STATUS_QUEUED:
                    candidate = job
                    break
            if candidate is None:
                return
            candidate.status = STATUS_RUNNING
            candidate.started_at = self._clock()
            running += 1
            bucket.dirty = True
            if candidate.on_start is not None:
                effects.append((candidate.on_start, candidate.snapshot()))

    def _find(self, bucket: _Bucket, job_id, owner) -> _Job | None:
        job = bucket.jobs.get(str(job_id or ""))
        if job is None:
            return None
        if owner is not None and job.owner != str(owner):
            return None
        return job

    # ------------------------------------------------------------ 内部：事件
    def _collect_change(self, effects: list, snapshot: Job) -> None:
        if self._on_change is not None:
            effects.append((self._on_change, snapshot))

    def _collect_sink(self, bucket: _Bucket, job: _Job) -> JobEvent | None:
        """终态一条事件：先占位（去重）→ 再查限速额度 → 才发（锁内只算，发在锁外）。

        第五态（`delivered_unverified`）**也在**这一档里：它同样是"这一轮结束了"。
        漏掉它的后果是普通问答（缺省不声明判据）派出去之后，用户关着窗就再也收不到
        任何"跑完了"的提示——而他等的那件事确实已经结束了。
        """
        if self._sink is None or job.status not in (
                STATUS_DONE, STATUS_FAILED, STATUS_DELIVERED_UNVERIFIED):
            return None
        if not self._claimed.claim(f"{job.session_id}:{job.job_id}"):
            return None
        now = self._mono()
        stamps = bucket.stamps
        while stamps and now - stamps[0] > EVENT_WINDOW_S:
            stamps.popleft()
        if len(stamps) >= EVENT_BURST:
            bucket.suppressed += 1
            return None
        stamps.append(now)
        return JobEvent(
            instance_id=self._instance_id,
            session_id=job.session_id,
            turn_id=job.turn_id,
            outcome=_event_outcome(job.status),
            code=job.status,
            title=notify_mod.TITLE,
            body=_event_body(job.status, job.title),
            job_id=job.job_id,
            owner=job.owner,
            kind=job.kind,
            status=job.status,
            job_title=job.title,
            summary=job.summary,
            error=job.error,
        )

    def _run(self, effects: list) -> None:
        """锁外依次执行（回调/出口坏了只记日志：旁路不许改任务状态）。"""
        for callback, payload in effects:
            try:
                callback(payload)
            except Exception:  # noqa: BLE001 - 回调是旁路
                log.exception("任务回调失败（已忽略）")


# ---------------------------------------------------------------- 序列化
def _job_payload(job: _Job) -> dict:
    return {
        "id": job.job_id,
        "owner": job.owner,
        "turn_id": job.turn_id,
        "kind": job.kind,
        "title": job.title,
        "status": job.status,
        "progress": job.progress,
        "note": job.note,
        "summary": job.summary,
        "error": job.error,
        "cancel_reason": job.cancel_reason,
        "created": job.created_at,
        "started": job.started_at,
        "ended": job.ended_at,
    }


def _job_from_payload(row, session_id: str) -> _Job | None:
    """读回一行；缺字段补默认、坏字段丢弃，认不出这一行就返回 ``None``（跳过它）。"""
    if not isinstance(row, dict):
        return None
    job_id = row.get("id")
    if not isinstance(job_id, str) or not job_id or len(job_id) > 64:
        return None
    status = row.get("status")
    if status not in STATUSES:
        return None
    owner = row.get("owner")
    if not isinstance(owner, str):
        owner = ""
    return _Job(
        job_id=job_id,
        session_id=session_id,
        owner=_clip(owner, OWNER_MAX_CHARS) or session_id,
        kind=_clip(row.get("kind"), KIND_MAX_CHARS) or "job",
        title=_clip(row.get("title"), TITLE_MAX_CHARS),
        status=status,
        turn_id=_clip(row.get("turn_id"), OWNER_MAX_CHARS),
        created_at=_timestamp(row.get("created")) or 0.0,
        progress=_fraction(row.get("progress")),
        note=_clip(row.get("note"), NOTE_MAX_CHARS),
        summary=_clip(row.get("summary"), SUMMARY_MAX_CHARS),
        error=_clip(row.get("error"), ERROR_MAX_CHARS),
        cancel_reason=_clip(row.get("cancel_reason"), ERROR_MAX_CHARS),
        started_at=_timestamp(row.get("started")),
        ended_at=_timestamp(row.get("ended")),
    )


__all__ = [
    "CANCEL_OWNER_CLOSED", "CANCEL_USER_DISMISSED", "EVENT_BURST", "EVENT_MEMORY",
    "EVENT_WINDOW_S",
    "ERROR_MAX_CHARS", "INTERRUPTED", "JOBS_DIR_NAME", "Job", "JobEvent", "JobRegistry",
    "KIND_MAX_CHARS", "MAX_ACTIVE_PER_SESSION", "MAX_JOBS_PER_SESSION",
    "MAX_RUNNING_PER_SESSION", "MAX_SESSIONS", "MAX_STORE_BYTES", "NOTE_MAX_CHARS",
    "NOTICE_BODY_MAX_CHARS", "OWNER_MAX_CHARS", "STATUSES", "STATUS_CANCELLED",
    "STATUS_DELIVERED_UNVERIFIED",
    "STATUS_DONE", "STATUS_FAILED", "STATUS_QUEUED", "STATUS_RUNNING",
    "STATUS_UNCONFIRMED", "SUMMARY_MAX_CHARS",
    "TERMINAL_STATUSES", "TITLE_MAX_CHARS", "UNCONFIRMED_VERDICTS", "VERDICT_DISMISS",
    "VERDICT_DONE", "VERDICT_FAILED", "VERDICT_SOURCE", "VERSION", "is_valid_session_id",
    "jobs_path",
    "jobs_root", "mark_unconfirmed", "note_turn", "register_turn", "registry_for",
    "resolve_unconfirmed",
    "settle_turn",
    "summary_line",
    "title_line",
]
