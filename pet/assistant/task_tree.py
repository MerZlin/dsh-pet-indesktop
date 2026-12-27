"""子任务树：把**父回合的 durable 工具事实**折成"每个 child 的状态 / 预算 / 产物"。

设计依据 `docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.3：父子关系只从 durable 事件
folds 出来，不认界面心情；结果按 `(parentTurnId, taskId, resultRevision)` 去重。

## 这一层能证明什么、不能证明什么

父回合的事件流里有四件事能证明一个 child 存在过：

* `task.spawn` 的结果（成功：带 task id、一次请求额度和两条时间额度；被拒：带原因）；
* `task.read` 的结果（该 child 此刻的状态词）；
* `task.cancel` 的结果（**请求**取消，不等于已停止）；
* 父回合自己的终态（父结束了，还没回报的 child 就永远是"未回报"）。

child **自己的**工具日志不在这条流里——那是 child 会话的事件。所以这里只折父回合
能证明的事；展开能看到的"结果与产物"来自 `task.read` 那次调用的完整结果体
（`read_output_pages` 读同一份权威 blob），由 :func:`parse_result_body` 解析。

## 为什么按文本摘要求 task id

`payloadToolResult` 只 durable 地带着 `summary`（正文在 `outputRef` 的 blob 里），
所以父子关系只能从 `task.spawn` 那句摘要里认。那句格式是 `pet-tools` 自己的产出，
两侧各有一条测试钉住（Rust: `crates/pet-tools/tests/h0_w68_spawn_limits.rs`；
Python: `tests/test_assistant_task_tree.py`）；改一处必须同时改另一处，否则这里会把
"读不懂的一行"如实标出来，而不会悄悄少一个 child。

零 Qt、零磁盘、零网络：输入是投影的行，输出是不可变数据。
"""

from __future__ import annotations

from .status_words import status_word

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from ..harness_client.client import TaskUsage

SPAWN_TOOL = "task.spawn"
READ_TOOL = "task.read"
CANCEL_TOOL = "task.cancel"
LIST_TOOL = "task.list"
MERGE_TOOL = "task.merge"

#: `task.spawn` 成功的摘要（`pet-tools` 产出）。抓 task id、状态词与三项额度。
SPAWN_LINE = re.compile(
    r"^child (?P<task>\S+) is (?P<status>\S+) \((?P<requests>\d+) request\(s\) reserved"
    r", (?P<wall>\d+) ms wall clock, (?P<tool>\d+) ms tool time\)$")

#: 排队中的 `task.spawn` 摘要（F3 Task 2：每个并行名额都占着，受理了但还没起）。
#: 它有真 task id，只是还没有额度——所以这一行照样能成为树上的一个 child。
QUEUED_SPAWN_LINE = re.compile(r"^child (?P<task>\S+) is queued:")

#: 批量派发的摘要。**它一个 task id 都没有**：逐项的 id 在 `outputRef` 的结果体里
#: （`items[]`），摘要是给人读的一句话。所以这一行不许造一个"读不懂的 child"，
#: 也不许猜 id；那些 child 由 `task.list` 的结构化行给出。
BATCH_LINE = re.compile(
    r"^(?:\d+ children are running(?: and \d+ are queued)?"
    r"|\d+ of \d+ children started;)")

#: `task.read` / `task.cancel` 的摘要：`task <id>: <状态词或一句话>`。
TASK_LINE = re.compile(r"^task (?P<task>\S+): (?P<status>.+)$")

#: 还活着的状态词（`ChildPhase` + 刚派出时的那个词）。**排队不算在跑**：
#: 它占的是名额，不是 CPU；把 queued 混进来会让标题说"4 个在跑"。
LIVE_STATUSES = frozenset({"spawned", "running"})

#: 可以被"停"的那些状态：排队中的也能停（服务端按 id 取消，不需要它先起）。
STOPPABLE_STATUSES = frozenset({"spawned", "running", "queued"})

#: 终态里"做成了"的那些（`ResultKind`）。**只剩 `committed`**：`conflict` 在下面
#: 那条"没做成"里——结果冲突意味着这批活里有一条没落进仓库，把它写进"已完成"的计数，
#: 就等于替用户宣布了一件没发生的事（同一个 `conflict` 曾经同时被标题图形判失败、
#: 被摘要文字判完成，两处各写一份集合）。
DELIVERED_STATUSES = frozenset({"committed"})

#: 终态里**没做成**的那些：单一处定义，标题图形（`task_tree_view.header_state`）与
#: 摘要文字（`meta_from_rows`）都从这里取。三者的共同点是"这条活没落成"：
#: `failed` 跑挂了、`refused` 被拒了、`conflict` 结果合不进去。
FAILED_STATUSES = frozenset({"failed", "refused", "conflict"})

#: 父子关系的三种可见度。
VISIBLE_LIVE = "live"
VISIBLE_SETTLED = "settled"
VISIBLE_UNREPORTED = "unreported"

#: 用户读到的终态词统一是「收尾」：子任务的展开区早先已经改用这个说法（`task_tree_view`
#: 那句"产物等它收尾后才存在"），这里若仍写「已收口」，同一页上就会有两个词描述同一件事。
#: 机器词（`settled` / `committed` …）一个都不动——那是服务端契约里的字段值。
STATUS_TEXT = {
    "spawned": status_word("spawned"),
    "running": status_word("running"),
    "queued": status_word("queued"),
    "settled": status_word("settled"),
    "committed": status_word("committed"),
    "conflict": status_word("conflict"),
    "failed": status_word("failed"),
    "cancelled": status_word("cancelled"),
    "unknown": status_word("unknown"),
    "unreported": status_word("unreported"),
    "refused": status_word("refused"),
    "unreadable": "结果原因暂不可识别",
}

#: `task.cancel` 的**受理原因**（与 Rust `ChildCancelOutcome.reason` 同一套词）。
CANCEL_ACCEPTED = "cancel_requested"
CANCEL_ALREADY_SETTLED = "already_settled"
CANCEL_UNKNOWN_TASK = "unknown_task"

#: 一次单 child 取消的结局。**受理**与**停下来**是两件事：前者是这个对象说的，
#: 后者只有服务端能证明（`settled` / `drained` / `quiescent` 三个不同的问题）。
@dataclass(frozen=True)
class CancelOutcome:
    task_id: str = ""
    accepted: bool = False
    reason: str = CANCEL_ACCEPTED
    phase: str = ""
    phase_before: str = ""
    settled: bool = False
    drained: bool = False
    quiescent: bool = False
    note: str = ""

    @property
    def refused(self) -> bool:
        return not self.accepted

    @property
    def timed_out(self) -> bool:
        """受理了、但 runner 没在排空窗口里自己确认——"取消超时"就是这一格。"""
        return self.accepted and not self.drained

    @property
    def row_text(self) -> str:
        """行上那一句：受理/拒绝的区别、以及"停没停"的证据，都在这句里。"""
        if self.reason == CANCEL_UNKNOWN_TASK:
            return "没能取消：服务端不认识这个子任务（可能已经随上一个会话消失）"
        if self.reason == CANCEL_ALREADY_SETTLED:
            phase = STATUS_TEXT.get(self.phase, self.phase or "已完成")
            return f"没有取消：这个子任务已经收尾了（{phase}）"
        if not self.accepted:
            return f"没能取消：{self.note or self.reason or '服务端没有受理'}"
        if self.timed_out:
            phase = STATUS_TEXT.get(self.phase, self.phase or "状态未知")
            return (f"已请求停止这一个：排空窗口内没等到它自己收尾，"
                    f"现在记为「{phase}」——它的副作用可能还在跑")
        if self.settled:
            return "已停止这一个子任务（服务端已确认它收尾）"
        return "已请求停止这一个子任务（还没证明停下）"


def stop_all_text(outcomes) -> str:
    """一次「全部停止」的汇总：全部 / 部分 / 超时，只写能证实的。

    `outcomes` 是逐项 `task.cancel` 的结局（`CancelOutcome`），按列表顺序。四格是**互斥**的：
    停成（受理 + 服务端确认收尾）、已受理但还没证明停下、超时（排空窗口内没等到收尾）、
    被拒。所以"部分"不是一句感觉，是`停成 < 全部`这个算术事实。
    """
    outcomes = tuple(outcomes or ())
    total = len(outcomes)
    if not total:
        return "没有正在跑或排队的子任务"
    stopped = sum(1 for item in outcomes if item.accepted and item.settled)
    timed_out = sum(1 for item in outcomes
                    if item.accepted and not item.settled and not item.drained)
    requested = sum(1 for item in outcomes
                    if item.accepted and not item.settled and item.drained)
    refused = total - stopped - timed_out - requested
    if stopped == total:
        return f"已停止全部 {total} 个子任务（服务端逐个确认收尾）"
    if not stopped:
        if timed_out or requested:
            return (f"已经请求停止全部 {total} 个子任务，排空窗口内一个都没有确认收尾"
                    f"——它们的副作用可能还在跑")
        return f"一个都没停成：{total} 个子任务都被拒（可能已经收尾）"
    parts = [f"已停止 {stopped} 个（共 {total} 个）"]
    if requested:
        parts.append(f"{requested} 个已受理、还没证明停下")
    if timed_out:
        parts.append(f"{timed_out} 个超时：排空窗口内没等到收尾，副作用可能还在跑")
    if refused:
        parts.append(f"{refused} 个被拒")
    return "；".join(parts)


@dataclass(frozen=True)
class ChildRow:
    """一个 child 在父回合这条流里被证明的样子。

    角色 / 执行模型 / 最近一步都是**快照**：写在这里的是这一行自己那次事实里带的字段，
    不是"此刻鱼群目录里那个角色"。角色被改名或删掉之后，历史行仍旧写它当时的名字，
    也不会出现"已删除"这种判断（`task_tree` 不 import `fish_catalog`，也不查当前目录）。
    """

    #: `task` id（`task:<millis>-<n>`）。被拒 / 读不懂时为空串——那时还没有 id。
    task_id: str = ""
    #: 机器状态词（`running` / `queued` / `committed` / `unreported` …）。
    status: str = "running"
    #: 首条 `task.spawn` 摘要里那一句状态（用来说明"派出时是 running"）。
    spawned_as: str = ""
    requests: int = 0
    wall_clock_ms: int = 0
    tool_time_ms: int = 0
    #: 最近一次 `task.read` / `task.cancel` 带回的原话（没有就是空串）。
    note: str = ""
    #: 用户点过取消（`task.cancel` 的结果），但这只说明**请求**发出去了。
    cancel_requested: bool = False
    #: 这条 child 的证据行：`task.spawn` / `task.read` 的 operationId，按出现顺序。
    operations: tuple[str, ...] = ()
    #: 哪一行的完整结果体里有它的产物（`task.read` 优先，其次 `task.spawn`）。
    detail_key: str = ""
    #: 被拒时的原因原文（`task.spawn` 的失败摘要）。
    refusal: str = ""
    #: 父回合这是第几次派出（0 起算），供界面稳定排序。
    order: int = 0
    #: 结算这条 child 的结果 revision（`task.list` 的结构化事实；没有结果就是 0）。
    #: 后面出现更大的 revision 是**新结果**，同号重复不是。
    result_revision: int = 0
    #: 派单时的角色快照（`roleId`/`name`/`kind`）。空串 = 这条 child 没有角色（普通子任务）。
    role_id: str = ""
    role_name: str = ""
    role_kind: str = ""
    #: 它真的跑在哪个模型上（身份里的 `modelId`，退回角色声明的那个）。
    model_id: str = ""
    #: 它自己上报的最近一步与那一步的时间戳（`lastProgress`）。与 `note` 是两个槽：
    #: `note` 是读/停那次调用的原话，这里是它自己的进度，互不覆盖。
    progress_note: str = ""
    progress_at: int = 0
    #: 服务端在 spawn 时记下的后台授权（`detached`）。父回合正常结束之后还活着的 child，
    #: 只有它能把"后台继续"和"没人回报"分开：前者照旧显示真实阶段，后者才是「未回报」。
    #: 摘要文本里没有这个事实，所以只从 `task.list` / `task.read` 的结构化行来。
    detached: bool = False
    usage: TaskUsage | None = None

    @property
    def status_text(self) -> str:
        return STATUS_TEXT.get(self.status, self.status or "—")

    @property
    def is_live(self) -> bool:
        return self.status in LIVE_STATUSES

    @property
    def is_queued(self) -> bool:
        return self.status == "queued"

    @property
    def has_role(self) -> bool:
        """这一行是不是鱼群派出来的（有角色快照）。"""
        return bool(self.role_id or self.role_name)

    @property
    def is_stoppable(self) -> bool:
        """能被"停"的：在跑、刚派出、排队中（已经收尾的没有可停的东西）。"""
        return self.status in STOPPABLE_STATUSES

    @property
    def is_unreported(self) -> bool:
        return self.status == "unreported"

    @property
    def budget_text(self) -> str:
        """额度的那一句；一项都没有时是空串（不编一个"0"冒充事实）。"""
        parts = []
        if self.requests:
            parts.append(f"{self.requests} 请求")
        if self.wall_clock_ms:
            parts.append(f"墙钟 {_duration(self.wall_clock_ms)}")
        if self.tool_time_ms:
            parts.append(f"工具 {_duration(self.tool_time_ms)}")
        return " · ".join(parts)

    @property
    def line_text(self) -> str:
        """列表里那一行的正文（状态 + 额度 + 最近一句）。"""
        head = self.status_text
        if self.detached and (self.is_live or self.is_queued):
            # 父回合已经结束而它还在跑/排队，是**用户开过鱼群**留下的后台活：行上直说，
            # 否则同一行"进行中"在一棵父回合已收尾的树里读起来像幽灵。
            head = f"{head}（后台）"
        if self.task_id:
            head = f"{head} · {self.task_id}"
        budget = self.budget_text
        text = f"{head} · {budget}" if budget else head
        if self.note:
            text = f"{text} · {self.note}"
        if self.cancel_requested and self.is_live:
            text = f"{text} · 已请求取消（还没证明停下）"
        return text


@dataclass(frozen=True)
class DetailFacts:
    """`task.read` 的完整结果体解析出来的产物事实（读不到时全是空）。"""

    summary: str = ""
    verification_state: str = ""
    requests_used: int = 0
    base_digest: str = ""
    artifacts: tuple[dict, ...] = ()
    changed_paths: tuple[dict, ...] = ()
    #: 解析失败的原因（空串 = 读到了 JSON）。
    error: str = ""

    @property
    def artifact_count(self) -> int:
        return len(self.artifacts)

    def artifact_lines(self) -> tuple[str, ...]:
        """每条产物一行（路径 + 字节数）；没有产物就是空 tuple。"""
        lines = []
        for item in self.artifacts:
            path = str(item.get("path") or "")
            if not path:
                continue
            size = item.get("bytes")
            lines.append(f"{path}（{size} 字节）" if isinstance(size, int) else path)
        return tuple(lines)


@dataclass
class _Acc:
    """折叠过程中的可变累加器（出去之前一律变成冻结的 `ChildRow`）。"""

    task_id: str
    spawned_as: str = ""
    status: str = "running"
    requests: int = 0
    wall_clock_ms: int = 0
    tool_time_ms: int = 0
    note: str = ""
    cancel_requested: bool = False
    operations: list = field(default_factory=list)
    detail_key: str = ""
    refusal: str = ""
    order: int = 0
    role_id: str = ""
    role_name: str = ""
    role_kind: str = ""
    model_id: str = ""
    progress_note: str = ""
    progress_at: int = 0


def fold(rows, *, parent_terminal: bool = False) -> tuple:
    """把父回合的工具行折成 child 列表。

    `rows` 是投影的工具行（`harness_projection.ToolRow` 或同形状的 dict），**按时间
    顺序**。`parent_terminal` 是父回合此刻是否已到终态：父结束了还没回报的 child 一律
    标成 `unreported`，而不是继续挂着"进行中"——那是这次改动要收掉的假忙。摘要里没有
    `detached` 这个事实，所以摘要折出来的行**不猜**后台：那条例外只作用于结构化行
    （`reconcile`），摘要行延续旧的"未回报"。

    只认 `task.*` 四行；别的工具行一个字都不看（这不是一个通用时间线折叠）。

    三种 `task.spawn` 摘要各有各的读法：**派出**（带 id 与三项额度）、**排队**（带 id、
    还没有额度）、**批量**（一个 id 都没有，逐项 id 在结果体的 `items[]` 里，由 `task.list`
    给出）。前两种各成为一个 child，第三种既不造 child 也不造"读不懂"。
    """
    by_task: dict = {}
    ordered: list = []
    refusals: list = []
    unreadable: list = []
    order = 0

    for row in rows:
        name = _field(row, "tool_name")
        if name == SPAWN_TOOL:
            outcome = _field(row, "outcome")
            summary = _field(row, "summary")
            operation = _field(row, "operation_id")
            if outcome and outcome not in ("succeeded", "intent", "started"):
                # 被拒（或结果未知）：没有 id，只有原因。它照样要出现在树上，
                # 否则"模型试过派出去但被拒"这件事在界面上不存在。
                reason = summary or _field(row, "error_text") or "没有原因"
                refusals.append(
                    ChildRow(status="refused", refusal=reason, note=reason,
                             operations=(operation,) if operation else (),
                             order=order))
                order += 1
                continue
            match = SPAWN_LINE.match(summary or "")
            if not match:
                queued = QUEUED_SPAWN_LINE.match(summary or "")
                if queued is not None:
                    # 排队中的那次派发：受理了、有真 id、还没有额度。它是一个 child，
                    # 只是"排队中"——不是"读不懂的一行"，也不是"已结束"。
                    task_id = queued.group("task")
                    acc = by_task.get(task_id)
                    if acc is None:
                        acc = _Acc(task_id=task_id, order=order)
                        by_task[task_id] = acc
                        ordered.append(acc)
                        order += 1
                    acc.spawned_as = "queued"
                    acc.status = "queued"
                    if operation:
                        acc.operations.append(operation)
                        acc.detail_key = acc.detail_key or _key(row)
                    continue
                if BATCH_LINE.match(summary or ""):
                    # 批量派发：摘要里一个 id 都没有，逐项 id 在结果体的 `items[]` 里。
                    # 这里不猜、也不造"读不懂"——那些 child 由 `task.list` 给出。
                    continue
                if outcome == "succeeded":
                    # 派出成功了，但这一行读不懂：如实说读不懂，不许静默少一个 child。
                    unreadable.append(
                        ChildRow(status="unreadable", note=summary,
                                 operations=(operation,) if operation else (),
                                 order=order))
                    order += 1
                continue
            task_id = match.group("task")
            acc = by_task.get(task_id)
            if acc is None:
                acc = _Acc(task_id=task_id, order=order)
                by_task[task_id] = acc
                ordered.append(acc)
                order += 1
            acc.spawned_as = match.group("status")
            acc.status = match.group("status")
            acc.requests = int(match.group("requests"))
            acc.wall_clock_ms = int(match.group("wall"))
            acc.tool_time_ms = int(match.group("tool"))
            if operation:
                acc.operations.append(operation)
                acc.detail_key = acc.detail_key or _key(row)
            continue

        if name in (READ_TOOL, CANCEL_TOOL):
            match = TASK_LINE.match(_field(row, "summary") or "")
            if not match:
                continue
            acc = by_task.get(match.group("task"))
            if acc is None:
                # 读到/取消了一个这条流里没有派出记录的 child（重启前派的，或别的
                # 回合的）：仍按"见过它"记一条，别让它凭空消失。
                acc = _Acc(task_id=match.group("task"), order=order)
                by_task[acc.task_id] = acc
                ordered.append(acc)
                order += 1
            operation = _field(row, "operation_id")
            if name == READ_TOOL:
                status = match.group("status").strip()
                if status:
                    acc.status = status
                if operation:
                    acc.operations.append(operation)
                    # `read` 的结果体带着产物，展开时优先读它。
                    acc.detail_key = _key(row)
                continue
            acc.cancel_requested = True
            acc.note = match.group("status").strip()
            if operation:
                acc.operations.append(operation)
            continue

        # `task.list` / `task.merge` 不带 id（list 的明细在它的结果体里，不折文本），
        # 其余工具与子任务无关：都不在这里判。
        continue

    out: list = []
    for acc in ordered:
        status = acc.status
        if parent_terminal and status in LIVE_STATUSES:
            # 父回合已经结束：这个 child 的结局谁也没回报过。这不是"还在跑"。
            status = "unreported"
        out.append(ChildRow(
            task_id=acc.task_id,
            status=status,
            spawned_as=acc.spawned_as,
            requests=acc.requests,
            wall_clock_ms=acc.wall_clock_ms,
            tool_time_ms=acc.tool_time_ms,
            note=acc.note,
            cancel_requested=acc.cancel_requested,
            operations=tuple(acc.operations),
            detail_key=acc.detail_key,
            refusal=acc.refusal,
            order=acc.order,
        ))
    out.extend(refusals)
    out.extend(unreadable)
    out.sort(key=lambda row: row.order)
    return tuple(out)


#: 结构化行的 `phase` 里"还活着"的那两个词（与服务端 `ChildPhase` 同一套）。
LIVE_PHASES = frozenset({"spawned", "running"})


def status_of(info) -> str:
    """一条结构化行此刻该显示的状态词。

    规则只有两条：结算行取它自己 `result.status`（`committed`/`conflict`/`failed`/
    `cancelled`/`unknown`），其余取 `phase`。**不从任何摘要文本猜**——摘要是一句话，
    phase 与 result 是服务端的字段。
    """
    phase = str(_field(info, "phase") or "").strip()
    result = _field(info, "result")
    if phase == "settled" and isinstance(result, Mapping):
        kind = str(result.get("status") or "").strip()
        return kind or "settled"
    if phase == "unknown":
        return "unknown"
    return phase or "running"


def reconcile(rows, previous=(), *, parent_terminal: bool = False) -> tuple:
    """把 `task.list` 的结构化行折成 child 列表，并**接住**我们已经知道的行。

    这是"视图由结构化行驱动"的那一步：`rows` 是服务端 `children[i]`（`TaskInfo` 或同形状
    dict），`previous` 是上一次折出来的行（第一次就是空）。规矩四条，每条都是为了不让界面
    说一句自己不知道的话：

    * 结构化行**说得算**：状态、结算 revision、最近一步都取它；
    * 一次列表**没说到**的 child 不会消失——它留在树上，等下一次刷新（请求可能被裁掉，
      或这个进程已经不持有它）；
    * 父回合已经结束、结构化行还说它活着，而我们**没听过**它的结局 ⇒ 那是"未回报"；
      已经知道结局（交付/失败/取消）就保留结局，**不拿 unreported 覆盖已知完成**；
      唯一的例外是 `detached` 行：那是用户开过鱼群授权的后台活，父回合正常结束既不等它
      也不取消它，所以它的 `running`/`queued` 是真事实，照旧显示（行上写「后台」）；
    * 顺序按服务端给的顺序，没提到的接在后面，公共视图的"第几次派出"因此稳定。

    「最近一步」与「原话」是两个槽：`progress_note` 是 child 自己报的进度（`lastProgress`），
    `note` 是 `task.read` / `task.cancel` 那次调用带回来的原话——一份进度的到来不许把一句
    取消结局挤掉（反过来也一样）。角色与执行模型见 :func:`_role_snapshot`。
    """
    known = {}
    order = 0
    for row in previous or ():
        key = getattr(row, "task_id", "") or ""
        if not key:
            continue
        known[key] = row
        order = max(order, int(getattr(row, "order", 0) or 0) + 1)

    out = []
    seen = set()
    for info in rows or ():
        task_id = str(_field(info, "task_id") or "").strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        prev = known.get(task_id)
        status = status_of(info)
        result = _field(info, "result")
        revision = 0
        if isinstance(result, Mapping):
            value = result.get("resultRevision")
            revision = value if isinstance(value, int) else 0
        progress = _field(info, "last_progress")
        progress_note, progress_at = "", 0
        if isinstance(progress, Mapping):
            progress_note = str(progress.get("note") or "")
            stamp = progress.get("atMs")
            progress_at = stamp if isinstance(stamp, int) else 0
        if prev is not None:
            # 最近一步是它自己报过的历史事实：这一帧没带也不许把它抹掉。
            progress_note = progress_note or prev.progress_note
            progress_at = progress_at or prev.progress_at
        role_id, role_name, role_kind, model_id = _role_snapshot(info, prev)
        detached = bool(_field(info, "detached"))
        if parent_terminal and status in LIVE_PHASES:
            # 父回合结束了、服务端还说它活着：一个 detached child 是**被授权的后台活**
            # （正常结束既不等它也不取消它），它的 running 是真事实，不是"没人回报"。
            # 其余的行才是没人回报的结局。已经知道结局的照旧写，不改口成"未回报"。
            if prev is not None and prev.status not in LIVE_PHASES and not prev.is_unreported:
                status = prev.status
                revision = prev.result_revision or revision
            elif not detached:
                status = "unreported"
        reserved = _field(info, "reserved_requests")
        out.append(ChildRow(
            task_id=task_id,
            status=status,
            spawned_as=getattr(prev, "spawned_as", "") if prev is not None else "",
            requests=int(reserved or 0) if prev is None or not prev.requests
            else prev.requests,
            wall_clock_ms=prev.wall_clock_ms if prev is not None else int(
                _field(info, "wall_clock_ms") or 0),
            tool_time_ms=prev.tool_time_ms if prev is not None else int(
                _field(info, "tool_time_ms") or 0),
            note=prev.note if prev is not None else "",
            cancel_requested=prev.cancel_requested if prev is not None else False,
            operations=prev.operations if prev is not None else (),
            detail_key=prev.detail_key if prev is not None else "",
            refusal=prev.refusal if prev is not None else "",
            order=prev.order if prev is not None else order,
            result_revision=revision or (prev.result_revision if prev is not None else 0),
            role_id=role_id,
            role_name=role_name,
            role_kind=role_kind,
            model_id=model_id,
            progress_note=progress_note,
            progress_at=progress_at,
            detached=detached or (prev.detached if prev is not None else False),
            usage=_field(info, "usage") or None,
        ))
        if prev is None:
            order += 1

    # 列表没提到的 child：留着，除非父回合结束且它只是"活着但没人回报"。
    for task_id, prev in known.items():
        if task_id in seen:
            continue
        status = prev.status
        if parent_terminal and status in LIVE_PHASES and not prev.detached:
            status = "unreported"
        out.append(ChildRow(
            task_id=prev.task_id,
            status=status,
            spawned_as=prev.spawned_as,
            requests=prev.requests,
            wall_clock_ms=prev.wall_clock_ms,
            tool_time_ms=prev.tool_time_ms,
            note=prev.note,
            cancel_requested=prev.cancel_requested,
            operations=prev.operations,
            detail_key=prev.detail_key,
            refusal=prev.refusal,
            order=prev.order,
            result_revision=prev.result_revision,
            role_id=prev.role_id,
            role_name=prev.role_name,
            role_kind=prev.role_kind,
            model_id=prev.model_id,
            progress_note=prev.progress_note,
            progress_at=prev.progress_at,
            detached=prev.detached,
            usage=prev.usage,
        ))
    out.sort(key=lambda row: row.order)
    return tuple(out)


def supplement(rows, previous=(), structured=(), *, parent_terminal: bool = False) -> tuple:
    """把**摘要**折出来的行并进已有的树里：只补，不改口。

    `rows` 是 `fold()` 从父回合工具摘要折出来的（`task.spawn`/`task.read` 那几句话），
    `structured` 是上一次由 `task.list` 给出的行，`previous` 是上一帧显示的全部行。

    规矩只有一条，但它就是这条跑道存在的理由：**已经有结构化状态的行，状态不许被摘要改**。
    摘要（一句话）能补的是它没说过的东西——第几次派出、那次调用的 operationId、产物引用；
    它不能把一个"已交付"改口成"刚派出"，也不能在父回合结束时把已知结局降级成"未回报"。
    从来没有过结构化行的 child（老服务端、或这次列表没提到）才按摘要补进来，而且摘要本来
    只会说"刚派出"或某次 `task.read` 的原话——它造不出一个新的终态。
    """
    known = {row.task_id: row for row in structured if row.task_id}
    out = []
    seen = set()
    for row in rows or ():
        task_id = getattr(row, "task_id", "") or ""
        prior = known.get(task_id)
        if prior is None:
            out.append(row)
            if task_id:
                seen.add(task_id)
            continue
        seen.add(task_id)
        operations = list(prior.operations)
        for operation in getattr(row, "operations", ()) or ():
            if operation not in operations:
                operations.append(operation)
        role_id, role_name, role_kind, model_id = _role_snapshot(row, prior)
        out.append(ChildRow(
            task_id=prior.task_id,
            status=prior.status,
            spawned_as=prior.spawned_as or getattr(row, "spawned_as", ""),
            requests=prior.requests or getattr(row, "requests", 0),
            wall_clock_ms=prior.wall_clock_ms or getattr(row, "wall_clock_ms", 0),
            tool_time_ms=prior.tool_time_ms or getattr(row, "tool_time_ms", 0),
            note=prior.note or getattr(row, "note", ""),
            cancel_requested=prior.cancel_requested,
            operations=tuple(operations),
            detail_key=prior.detail_key or getattr(row, "detail_key", ""),
            refusal=prior.refusal,
            order=prior.order,
            result_revision=prior.result_revision,
            role_id=role_id,
            role_name=role_name,
            role_kind=role_kind,
            model_id=model_id,
            progress_note=prior.progress_note or getattr(row, "progress_note", ""),
            progress_at=prior.progress_at or getattr(row, "progress_at", 0),
            detached=prior.detached or getattr(row, "detached", False),
            usage=prior.usage,
        ))

    for row in previous or ():
        task_id = getattr(row, "task_id", "") or ""
        if task_id and task_id in seen:
            continue
        out.append(row)
    out.sort(key=lambda row: getattr(row, "order", 0))
    return tuple(out)


def live_count(rows) -> int:
    """还在跑的 child 数（父回合结束时用来判断"有没有收尾"）。排队**不算**在跑。"""
    return sum(1 for row in rows if row.is_live)


def queued_count(rows) -> int:
    """排队中的 child 数（已受理、等一个并行名额）。"""
    return sum(1 for row in rows if row.is_queued)


def _role_snapshot(info, prev):
    """角色 / 执行模型的快照：`(role_id, role_name, role_kind, model_id)`。

    **角色取上一次记下的那一个**（`prev` 优先）：角色是在派单那一刻定的，之后目录里改名、
    停用、甚至删掉都不该改写这一行的历史。执行模型则相反——身份是服务端在真起进程时记的，
    只要这一帧带来了就取新的，取不到才退回上一次/角色声明的那一个。
    """
    role = _field(info, "role")
    role = role if isinstance(role, Mapping) else {}
    identity = _field(info, "identity")
    identity = identity if isinstance(identity, Mapping) else {}
    if prev is not None and getattr(prev, "has_role", False):
        role_id, role_name, role_kind = prev.role_id, prev.role_name, prev.role_kind
    else:
        role_id = str(role.get("roleId") or "")
        role_name = str(role.get("name") or "")
        role_kind = str(role.get("kind") or "")
    model_id = str(identity.get("modelId") or "")
    if not model_id:
        reference = role.get("modelRef")
        if isinstance(reference, Mapping):
            model_id = str(reference.get("modelId") or "")
    if not model_id and prev is not None:
        model_id = prev.model_id
    return role_id, role_name, role_kind, model_id


def tree_line(rows, *, parent_terminal: bool = False) -> str:
    """一句话的树状摘要：`2 个子任务 · 1 进行中` / 空串（一个都没有）。"""
    if not rows:
        return ""
    live = live_count(rows)
    queued = queued_count(rows)
    parts = [f"{len(rows)} 个子任务"]
    if live:
        parts.append(f"{live} 进行中")
    if queued:
        parts.append(f"{queued} 排队")
    if parent_terminal and any(row.is_unreported for row in rows):
        parts.append(f"{sum(1 for row in rows if row.is_unreported)} 未回报")
    settled = sum(1 for row in rows if not row.is_live and not row.is_queued
                  and not row.is_unreported and row.status != "refused")
    if settled:
        parts.append(f"{settled} 已完成")
    return " · ".join(parts)


TOOL_OUTCOME_TEXT = {
    "succeeded": "成功",
    "failed": "失败",
    "not_started": "没有开始",
    "cancelled_quiescent": "已取消",
    "outcome_unknown": "结果未知",
}

TARGET_KIND_TEXT = {
    "file": "文件",
    "directory": "目录",
    "remote": "远端",
    "process": "进程",
    "desktop": "桌面",
    "unknown": "目标不明确",
}

#: 一次读取最多画多少条工具行（服务端最多记 256 条；展开一块地方就这么多）。
MAX_TOOL_LINES = 40


def tool_row_line(call) -> str:
    """一条 child 工具行：`工具 · 目标 · 结果 · 耗时`（**不带参数正文**）。

    `call` 是 `ChildToolCall` 或同形状的 dict：参数正文是父已授权范围的一部分，不是
    child 的传记，所以这一行只有目标（内核归一化过的 `ToolTarget`）。
    """
    tool = _field(call, "tool") or "?"
    kind = TARGET_KIND_TEXT.get(_field(call, "target_kind") or "", "")
    target = str(_field(call, "target") or "")
    outcome = TOOL_OUTCOME_TEXT.get(_field(call, "outcome") or "", "")
    error_class = str(_field(call, "error_class") or "")
    duration = int(_field(call, "duration_ms") or 0)
    parts = [tool]
    if target:
        parts.append(f"{kind} {target}".strip())
    if outcome:
        parts.append(f"{outcome}{f'（{error_class}）' if error_class else ''}")
    parts.append(_duration(duration))
    return " · ".join(parts)


def tool_lines(calls, *, limit: int = MAX_TOOL_LINES) -> tuple:
    """把一次 `task.read` 的工具行画成若干句（多出来的**说出来**，不静默截断）。"""
    rows = [call for call in (calls or ())]
    lines = [tool_row_line(call) for call in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"……还有 {len(rows) - limit} 条工具行没画出来")
    return tuple(lines)


def action_row_lines(calls, *, limit: int = MAX_TOOL_LINES) -> tuple:
    """子任务展开区的动作行：状态符号 + 中文动作 + 目标，不铺工具元数据。

    动作与目标之间用主区那一套分隔符（`读取 · 项目笔记.md`）：括号紧贴的调用式
    （`读取(项目笔记.md)`）读起来像调试输出，和主区正文不是同一种写法。
    """
    from pet.chat.agent_progress import spec_for

    rows = [call for call in (calls or ())]
    lines = []
    for call in rows[:limit]:
        tool = _field(call, "tool") or ""
        target = str(_field(call, "target") or "目标未记录")
        outcome = _field(call, "outcome") or ""
        symbol = "✓" if outcome == "succeeded" else "✕" if outcome else "●"
        action = spec_for(tool.replace(".", "_")).label
        lines.append(f"{symbol} {action} · {target}")
    if len(rows) > limit:
        lines.append(f"……还有 {len(rows) - limit} 条调用")
    return tuple(lines)


def parse_result_body(text) -> DetailFacts:
    """解析 `task.read` / `task.spawn` 的完整结果体（JSON）。

    读不懂就返回带 `error` 的空事实：**不猜**、也不把它当成"没有产物"。
    """
    body = str(text or "").strip()
    if not body:
        return DetailFacts(error="读到的内容是空的")
    try:
        payload = json.loads(body)
    except ValueError as error:
        return DetailFacts(error=f"读到的内容不是 JSON：{error}")
    if not isinstance(payload, dict):
        return DetailFacts(error="读到的内容不是对象")
    artifacts = payload.get("artifactRefs")
    changed = payload.get("changedPaths")
    requests = payload.get("requestsUsed")
    return DetailFacts(
        summary=str(payload.get("summary") or ""),
        verification_state=str(payload.get("verificationState") or ""),
        requests_used=requests if isinstance(requests, int) else 0,
        base_digest=str(payload.get("baseDigest") or ""),
        artifacts=tuple(item for item in artifacts or () if isinstance(item, dict)),
        changed_paths=tuple(item for item in changed or () if isinstance(item, dict)),
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _field(row, name):
    """读一行的一个字段（`ToolRow` 是数据类；测试里也可以给同形状的 dict）。"""
    if isinstance(row, dict):
        value = row.get(name)
        if value is None and name == "error_text":
            return ""
        return "" if value is None else value
    value = getattr(row, name, "")
    return "" if value is None else value


def _key(row):
    """`(turnId, operationId)`：结果体的读口按它认行（与 `cards.upsert_tool` 同一套）。"""
    turn = _field(row, "turn_id")
    operation = _field(row, "operation_id")
    return f"{turn}/{operation}" if turn else str(operation)


def _duration(millis: int) -> str:
    """毫秒写成人读的短句：`900 ms` / `45 秒` / `10 分`。"""
    value = int(millis or 0)
    if value < 1000:
        return f"{value} ms"
    if value < 60_000:
        return f"{value // 1000} 秒"
    minutes = value // 60_000
    seconds = (value % 60_000) // 1000
    return f"{minutes} 分" + (f" {seconds} 秒" if seconds else "")
