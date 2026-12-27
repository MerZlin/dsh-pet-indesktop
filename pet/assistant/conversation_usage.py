# -*- coding: utf-8 -*-
"""**全对话**真实用量行（AUTO-MODEL Task C）：主脑 + 鱼群角色合计，输入区下方那一格。

## 它说什么

```
本对话 1,234,567 tokens · 缓存 62%
本对话约 12,345 tokens · 缓存部分未知（3/12 次未报）· 含 2 次无报文（估算）
本对话 8,192 tokens · 缓存未知 · 覆盖 3/5 轮
```

- **主脑**：当前会话已经附着的 canonical 投影里，每个 `turn_terminal.payload.usage`
  就是那一回合的账（0 次 RPC、0 次新请求）。撤回不改已发生的账，所以撤回过的回合照算。
- **鱼群**：`task.list` 返回单条用量与父回合的全部子任务合计。单条只作明细，
  合计缺报时不自行求和。旧协议按 `task.read` 的子会话身份折叠已附着的全部回合，
  没附着才退到 `usage.query` 的最近一回合。后台按代次刷新，未取到时显示「未提供」。
- **缓存**：`cachedInputTokens` 是 `inputTokens` 的**子集**（L8），所以
  `tokens = 输入 + 输出`，缓存只作为一格另说。一次都没报 ⇒ 「缓存未知」；
  报了一部分 ⇒ 「缓存部分未知（n/m 次未报）」——绝不把没报的当 0。命中率只在
  **全部**都报了的时候才算（否则会把命中率算高）。
- **估算**：`usageSource=provider_missing` 的行是估算，合计前加「约」并说清几次无报文。
- **没有数据就收起整行**：不摆「0 tokens」，也不显示任何金额（省钱不是我们要说的事）。

## 它不做什么

- 不建第二本账：这里所有数字都从既有事件/既有 `usage.query` 折出来，一次不写盘。
- 不读旧引擎那本侧车账（`pet/assistant/usage.py`）：那份在 Harness 会话里没有生产者，
  拿它显示会变成"看着有、其实是 0"。Harness 引擎下这一行只认本模块的聚合。

导入时零 Qt：本模块只拼文本与折事件；`apply_label` 是唯一碰控件的地方（给面板留的那一行
钩子），后台结果回写用的 Qt 桥是首次需要时才懒加载的。
"""
from __future__ import annotations

import logging
import threading
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping

from . import harness_usage as usage_mod

if TYPE_CHECKING:                     # 只给类型标注用：本模块导入时仍然零 Qt
    from .context_ring import ContextComposition

log = logging.getLogger(__name__)

#: 一次刷新最多为几个父回合问 `task.list`（新的在前）：用量行不该变成 RPC 风暴。
MAX_PARENT_TURNS = 6
#: 一次刷新最多探几个 child（每个 child 两条只读请求：`task.read` 拿身份 + `usage.query`）。
MAX_CHILD_PROBES = 6
#: 一个 `latest` 口径的 child 最多再试几次升级（有界：投影始终读不到就不再轮询）
MAX_UPGRADE_TRIES = 3
#: 会话数上限：换过很多条会话之后丢掉最旧的缓存（内存有界）。
MAX_SESSIONS = 8
#: 子任务/用量后台刷新线程名（测试与排障按名字认）。
CHILD_REFRESH_THREAD_NAME = "assistant-usage-children"
#: GUI 侧桥接对象挂在面板上的属性名（只在这个面板是真实 Qt 面板时有意义）。
_BRIDGE_ATTR = "_conversation_usage_bridge"


@dataclass(frozen=True)
class PoolBudget:
    """一次 `task.list` 快照里的父回合请求池事实。

    每个字段缺失都是 ``None``（未知），不是 0：老服务端没有这些字段时，界面必须说"未知"。
    `reserved_total` 只读服务端的 `reservedRequestsTotal`，不在这里重新求和 ledger 的
    `reservedByChild`；`spent` 是 ledger 的已消费请求，预留是承诺、不是已消费。
    """

    turn_id: str = ""
    budget_mode: str = ""
    work_request_limit: int | None = None
    pool_request_limit: int | None = None
    available: int | None = None
    spent: int | None = None
    reserved_total: int | None = None
    pending_children: int | None = None
    queued_children: int | None = None
    children_usage: usage_mod.TurnTotals | None = None
    has_children_usage: bool = False

    @classmethod
    def from_listing(cls, listing, turn_id: str = "") -> "PoolBudget":
        def optional_int(name: str) -> int | None:
            value = getattr(listing, name, None)
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            return value

        ledger = getattr(listing, "ledger", None)
        spent = ledger.get("spent") if isinstance(ledger, Mapping) else None
        if isinstance(spent, bool) or not isinstance(spent, int):
            spent = None
        budget_mode = str(getattr(listing, "budget_mode", "") or "")
        # TaskList 的两个 limit 字段为兼容老客户端把缺省压成了 0；只有 finite 模式下
        # pool_request_limit 才是一个真实上限，无上限/未知时不能把它读成 0。
        limit = optional_int("pool_request_limit") if budget_mode == "finite" else None
        return cls(
            turn_id=str(turn_id or ""),
            budget_mode=budget_mode,
            work_request_limit=optional_int("work_request_limit"),
            pool_request_limit=limit,
            available=optional_int("available"),
            spent=spent,
            reserved_total=optional_int("reserved_total"),
            pending_children=optional_int("pending_children"),
            queued_children=optional_int("queued_children"),
            children_usage=usage_mod.task_totals(getattr(listing, "children_usage", None)),
            has_children_usage=bool(getattr(listing, "has_children_usage", False)),
        )


def pool_summary_text(pool: PoolBudget | None) -> str:
    """把任务用量写成一行用户可辨认的预算摘要；缺字段写未知，不填 0 假数。"""
    if pool is None or pool.budget_mode not in ("finite", "unbounded"):
        return "子任务用量：未知（预算信息未提供）"

    def known(value: int | None) -> str:
        return "未知" if value is None else str(value)

    tail = [
        f"进行中 {known(pool.pending_children)}",
        f"排队中 {known(pool.queued_children)}",
    ]
    if pool.budget_mode == "unbounded":
        parts = [f"本轮请求次数：{known(pool.spent)}", "不限",
                 f"为子任务预留 {known(pool.reserved_total)}", *tail]
    else:
        parts = [
            f"本轮请求次数：{known(pool.spent)}/{known(pool.pool_request_limit)}",
            f"为子任务预留 {known(pool.reserved_total)}",
            f"可用 {known(pool.available)}",
            *tail,
        ]
    return " · ".join(parts)


@dataclass
class _ChildEntry:
    """一个 child 的用量读数（带"这是哪一回合折出来的"来源，详情要说实话）。"""

    totals: usage_mod.TurnTotals | None = None
    source: str = ""      # projection / latest / unknown
    phase: str = ""
    #: 已经为"升级/重试"读过几次（有界，见 `MAX_UPGRADE_TRIES`）
    tries: int = 0
    #: 上次读到的 child 坐标 `(sessionId, branchId)`：有了它，判断"投影有没有新东西"
    #: 不需要再发 RPC（`client.projection()` 是内存读）。
    coords: tuple = ()
    #: 上一次探测时的**事实签名** `(phase, 投影标记)`。只有签名变了（或还有配额）才重读——
    #: "新事实才新读"，不按时间轮询。
    seen: tuple = ()
    #: 这个 child **最近一次真实装配**的组成（Task D 圆环用；`None` = 读不到）。
    #: 与总量同一份 usage 行里折出来，所以不额外发请求。
    composition: "ContextComposition | None" = None


@dataclass
class _SessionCache:
    """一条会话的取数缓存（进程内，不落盘）。"""
    #: task_id → 那一行的用量读数（含"读不到"这一档，``source="unknown"``）
    children: dict[str, _ChildEntry] = field(default_factory=dict)
    #: task_id → 角色名 / 模型（`task.list` 那一帧的快照）
    labels: dict[str, str] = field(default_factory=dict)
    #: task_id → 服务端的 phase（只有未收口的才重探）
    phases: dict[str, str] = field(default_factory=dict)
    #: 每条鱼的列表用量只作分项；父回合合计只取同一帧的 childrenUsage。
    task_usage: dict[str, usage_mod.TurnTotals | None] = field(default_factory=dict)
    #: 未收口的 child 随列表刷新，全部收口后复用同一份快照。
    turns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: 父回合 → 最近一次 `task.list` 快照里的请求池事实（与 children 同一帧，不另发 RPC）。
    budgets: dict[str, PoolBudget] = field(default_factory=dict)
    #: 单飞代次：每次起后台刷新 +1；迟到/超时的回执按代次丢弃。
    generation: int = 0
    #: 正在飞的那一代（0 = 没有在飞）。同一会话同一时刻只起一条后台刷新。
    inflight: int = 0
    #: 保护本缓存读写；绝不在持有它时等 RPC（只在纯内存拷贝/提交时拿）。
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)


_CACHE: dict[tuple, _SessionCache] = {}
_CACHE_LOCK = threading.RLock()


def _cache_key(identity) -> tuple:
    """→ 完整父身份（profile / backend / session / branch）。

    Astra P1-1：只用 session 一条会跨分支串账；三缺一都可能在多 profile/多分支下混。
    """
    return (str(getattr(identity, "profile_id", "") or ""),
            str(getattr(identity, "backend_id", "") or ""),
            str(getattr(identity, "session_id", "") or ""),
            str(getattr(identity, "branch_id", "") or ""))


def reset_cache() -> None:
    """测试与换引擎时清空（进程内缓存，不落盘）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def _background_idle() -> bool:
    """后台子任务刷新是否都收口了（测试与诊断用）。"""
    with _CACHE_LOCK:
        caches = list(_CACHE.values())
    for cache in caches:
        with cache.lock:
            if cache.inflight:
                return False
    return True


# ---------------------------------------------------------------- 入口（面板的那一行钩子）
def engine_is_harness(panel) -> bool:
    """这条面板现在跑的是 Harness 引擎吗（读配置，不探连接）。"""
    try:
        from .harness_session import ENGINE_OFF, engine_mode

        return engine_mode(getattr(panel, "config", None)) != ENGINE_OFF
    except Exception:  # noqa: BLE001 - 配置读不出来就按旧引擎走（既有行为不变）
        log.info("引擎模式读不出来：用量行按旧引擎处理", exc_info=True)
        return False


def refresh(panel) -> tuple[str, str]:
    """→ ``(一行文字, 悬停详情)``；没有可用数据时是 ``("", "")``（整行收起）。"""
    try:
        view = snapshot(panel)
    except Exception:  # noqa: BLE001 - 读数是旁路，炸了也不许把面板带下水
        log.warning("全对话用量聚合失败（这一格收起）", exc_info=True)
        _sync_ring(panel, None)
        return "", ""
    _sync_ring(panel, view)          # Task D：圆环与用量行**同一拍**刷新
    return view.text(), view.detail()


def _sync_ring(panel, view) -> None:
    """把这一份视图交给上下文圆环（局部 import：本模块导入时仍然零 Qt）。"""
    try:
        from . import context_ring as ring_mod

        ring_mod.sync(panel, view)
    except Exception:  # noqa: BLE001 - 环是旁路，读不到就保留上一帧
        log.warning("上下文圆环同步失败（用量行不受影响）", exc_info=True)


def apply_label(label, text: str, detail: str, *, unflushed=None) -> None:
    """把结论写到输入区下方那一格（唯一的控件接触点；面板只留一行调用）。"""
    if not label.wordWrap():
        label.setWordWrap(True)
    pending = unflushed is not None and not getattr(unflushed, "empty", True)
    caption = "用量未保存" if pending else "用量明细"
    label.setText(caption if text else "")
    label.setToolTip(chr(10).join(filter(None, (text, detail))))
    label.setAccessibleName(text)
    label.setAccessibleDescription(detail or "")
    label.setVisible(bool(text))
    label.setProperty("unflushed", pending)
    style = label.style()
    if style is not None:
        style.unpolish(label)
        style.polish(label)


# ---------------------------------------------------------------- 折（纯函数）
def fold_turns(events) -> tuple[list[tuple[str, Mapping[str, Any]]], bool]:
    """durable 事件 → ``[(turn_id, usage), …]``（按出现顺序），以及"窗口是否只读到中途"。

    只认 `turn_terminal` 且**自带 usage 块**的那些：没有 usage 的终态（例如开跑就失败）
    是"这一轮没有账"，它会被计入覆盖率的分母（可见、可解释），而不是当成 0 tokens。
    """
    folded: list[tuple[str, Mapping[str, Any]]] = []
    seen: set[str] = set()
    first_sequence = 0
    for index, event in enumerate(events or ()):
        if index == 0:
            first_sequence = int(getattr(event, "sequence", 0) or 0)
        if str(getattr(event, "category", "") or "") != "turn_terminal":
            continue
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            continue
        turn_id = str(getattr(getattr(event, "identity", None), "turn_id", "") or "")
        if not turn_id or turn_id in seen:
            continue
        usage = payload.get("usage")
        if not isinstance(usage, Mapping):
            continue
        seen.add(turn_id)
        folded.append((turn_id, usage))
    # 保留窗口从序列 1 开始 ⇒ 这一份是整条会话；否则前面的回合没读到（覆盖率要说）。
    return folded, first_sequence > 1


# ---------------------------------------------------------------- 取数
_MISSING = object()


def _existing_client(assistant):
    """只用已有连接：``client()`` 会懒建连接，``identity()`` 会同步等在线权威。"""
    client = getattr(assistant, "_client", _MISSING)
    if client is _MISSING:
        return assistant.client()      # 轻量面板替身只提供 client() 这一道缝
    if client is None or getattr(client, "failure", None) is not None:
        return None
    usable = getattr(client, "connection_usable", True)
    if callable(usable):
        usable = usable()
    return client if usable else None


def _lane_identity(lane, client, session_id):
    """当前回合或历史页自己的已核实身份（同一连接、同一会话）；没有就返回 None。"""
    turn = getattr(lane, "turn", None)
    source = turn if turn is not None else getattr(lane, "_history_pager", None)
    if source is None or getattr(source, "client", None) is not client:
        return None
    if getattr(source, "_refresh", None) is not None:
        return None
    identity = getattr(source, "identity", None)
    if identity is None:
        return None
    if str(getattr(identity, "session_id", "") or "") != session_id:
        return None
    branch = str(getattr(identity, "branch_id", "") or "")
    if not branch:
        return None
    if turn is not None:
        try:
            if lane._selected_branch(session_id) != branch:
                return None
        except Exception:  # noqa: BLE001 - 分支未知就不能拿旧回合的身份
            return None
    return identity


def _cached_identity(lane, assistant, client, session_id):
    """离线/缓存身份；绝不调用在线 ``identity()``（它默认会等 125 s）。"""
    identity = _lane_identity(lane, client, session_id)
    if identity is not None:
        return identity
    resolver = getattr(assistant, "_history_identity", None)
    if callable(resolver):
        return resolver(session_id, client=None)
    if hasattr(assistant, "_client"):
        return None                    # 生产替身缺离线解析口：身份未知，跳过
    return assistant.identity(session_id)


def _client_and_identity(panel):
    """→ ``(client, identity, session_id)``；身份未知就 ``None``（跳过这一拍）。"""
    lane = getattr(panel, "_harness_lane", None)
    if lane is None:
        return None
    assistant = getattr(lane, "_assistant", None)   # 刻意不走 `lane.assistant()`：它会长连接
    if assistant is None:
        return None
    try:
        session_id = str(lane.harness_session_id() or "")
        if not session_id:
            return None
        client = _existing_client(assistant)
        if client is None:
            return None
        identity = _cached_identity(lane, assistant, client, session_id)
        if identity is None or not str(getattr(identity, "session_id", "") or ""):
            return None
        return client, identity, session_id
    except Exception:  # noqa: BLE001 - 身份拼不出来就没账，不是这一格的失败
        log.info("会话身份拼不出来（用量行收起）", exc_info=True)
        return None


@dataclass
class ConversationView:
    """一次聚合的结果（面板只读它拼出的两段文字）。"""

    totals: usage_mod.TurnTotals | None = None
    turns: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    coverage: tuple[int, int] | None = None
    roles: tuple[tuple[str, usage_mod.TurnTotals | None], ...] = ()
    roles_unknown: int = 0
    roles_latest_only: int = 0
    window_partial: bool = False
    #: Task D 圆环：**主脑**最近一次真实装配的组成（`None` = 这个会话还没有读数）。
    #: 与上面的 `totals`（全对话累计）是两笔账，永不互相推算。
    latest_assembly: "ContextComposition | None" = None
    #: 鱼群角色各自的最近一次装配（`None` = 这个角色读不到）；顺序即 `task.list` 快照顺序。
    role_assemblies: tuple[tuple[str, "ContextComposition | None"], ...] = ()
    #: 子任务/用量刷新正在后台取（或还没取过）：未知的那一格显示「未提供」，不阻塞。
    roles_pending: bool = False
    #: 最新父回合的请求池快照（`None` = 还没取到/未知，仍要如实写未知而不是 0）。
    pool_budget: PoolBudget | None = None
    task_lines: tuple[str, ...] = ()
    turn_numbers: tuple[int, ...] = ()
    task_scope: str = ""

    def budget_line(self) -> str:
        """`鱼群请求池：…` 一行；没有任何回合事实时为空（整块不出现）。"""
        if not self.turns and self.pool_budget is None:
            return ""
        return pool_summary_text(self.pool_budget)

    def text(self) -> str:
        line = usage_mod.conversation_line(
            totals=self.totals, turns=len(self.turns), coverage=self.coverage,
            roles_unknown=self.roles_unknown)
        if self.task_lines and self.totals is None:
            line = self.task_lines[-1] if len(self.task_lines) == 1 else "部分任务用量未提供，查看各轮详情"
        if self.task_scope:
            line = f"{line} · {self.task_scope}"
        if self.roles_pending:
            line = " · ".join(part for part in (line, "子任务用量未提供") if part)
        return line

    def detail(self) -> str:
        rows = []
        numbers = self.turn_numbers or range(1, len(self.turns) + 1)
        for index, (_, usage) in zip(numbers, self.turns, strict=True):
            label = f"第 {index} 轮"
            rows.append((label, usage_mod.turn_totals(usage)))
        detail = usage_mod.conversation_detail(
            totals=self.totals, turn_rows=rows, roles=self.roles,
            coverage=self.coverage, roles_unknown=self.roles_unknown,
            window_partial=self.window_partial)
        if self.roles_latest_only:
            detail = (detail + "\n" if detail else "") + (
                f"（{self.roles_latest_only} 个角色按最近一回合合计：它们更早的回合没有附着，"
                "未计入）")
        if self.task_lines:
            detail = "\n".join(filter(None, (detail, self.task_scope, *self.task_lines)))
        budget = self.budget_line()
        if budget and (not self.task_lines or self.pool_budget and self.pool_budget.budget_mode):
            detail = (detail + "\n" if detail else "") + budget
        if self.roles_pending:
            detail = (detail + "\n" if detail else "") + (
                "子任务用量未提供：正在后台取，取到后自动更新，不阻塞界面")
        return detail


def snapshot(panel, *, schedule: bool = True) -> ConversationView:
    """当前会话的**全对话**用量（主脑 + 鱼群角色）。

    子任务/用量查询不在调用线程里等：缓存里有的立刻折进视图，冷事实交给后台线程按代次
    刷新；`schedule=False` 只读当前缓存（测试/内部取已收口的那一份）。
    """
    wiring = _client_and_identity(panel)
    if wiring is None:
        return ConversationView()
    client, identity, session_id = wiring
    try:
        events = tuple(client.projection(identity).events)
    except Exception:  # noqa: BLE001 - 投影读不出来就当没有账（不猜）
        log.info("会话投影读不出来（用量行收起）", exc_info=True)
        return ConversationView()
    turns, window_partial = fold_turns(events)
    main_by_id = {turn_id: usage_mod.turn_totals(usage) for turn_id, usage in turns}
    main_turns = sum(item is not None for item in main_by_id.values())
    totals = usage_mod.merge_totals(main_by_id.values()) if main_turns else None
    # 覆盖率的分母 = 终态回合数（含没有 usage 块的：那是"这一轮没有账"，要算进分母）
    terminal_ids = [str(getattr(getattr(event, "identity", None), "turn_id", "") or "")
                    for event in events if getattr(event, "category", "") == "turn_terminal"]
    coverage = (main_turns, max(main_turns, len(terminal_ids))) if terminal_ids else None
    cache_key = _cache_key(identity)
    parent_turns = tuple(dict.fromkeys(filter(None, terminal_ids)))
    cache = _session_cache(cache_key)
    with _CACHE_LOCK, cache.lock:
        cached = _copy_cache(cache)
    if schedule:
        _schedule_child_refresh(panel, client, identity, cache_key, parent_turns)
    roles, roles_unknown, latest_only, assemblies, legacy = _cached_children(cached, parent_turns)
    pool_budget = _cached_budget(cached, parent_turns)
    pending = _needs_listing(cached, parent_turns)
    numbers = {turn_id: n for n, turn_id in enumerate(parent_turns, 1)}
    task_lines = []
    incomplete = False
    summaries = []
    for turn_id in parent_turns[-MAX_PARENT_TURNS:]:
        budget = cached.budgets.get(turn_id)
        if not budget or not budget.has_children_usage:
            continue
        children = budget.children_usage
        if not cached.turns.get(turn_id) and not (children and (children.input or children.output)):
            continue
        line, matched = usage_mod.task_usage_line(main_by_id.get(turn_id), children)
        task_lines.append(f"第 {numbers[turn_id]} 轮：{line}")
        if matched:
            summaries.append(children)
        else:
            incomplete = True
    if incomplete:
        totals = None
    elif legacy or summaries:
        totals = usage_mod.merge_totals([totals, *legacy, *summaries])
    # Task D：最近一次真实装配的组成（同一份 usage 行里折出来，零新增请求）。
    # 主脑的组成点名 role=ROLE_MAIN：下游按组成对象做详情/审计时不必再从外层反推角色。
    from .context_ring import ROLE_MAIN, latest_assembly

    return ConversationView(
        totals=totals, turns=tuple(turns), coverage=coverage, roles=tuple(roles),
        roles_unknown=roles_unknown, roles_latest_only=latest_only,
        window_partial=window_partial, latest_assembly=latest_assembly(turns, role=ROLE_MAIN),
        role_assemblies=tuple(assemblies), roles_pending=pending, pool_budget=pool_budget,
        task_lines=tuple(task_lines), turn_numbers=tuple(numbers[tid] for tid, _ in turns),
        task_scope=(f"子任务仅计最近 {MAX_PARENT_TURNS} 轮"
                    if task_lines and len(parent_turns) > MAX_PARENT_TURNS else ""))


def _session_cache(cache_key: tuple) -> _SessionCache:
    """取（或建）一条会话的缓存；只在短临界区里动全局表。"""
    with _CACHE_LOCK:
        cache = _CACHE.get(cache_key)
        if cache is None:
            if len(_CACHE) >= MAX_SESSIONS:
                _CACHE.pop(next(iter(_CACHE)), None)
            cache = _SessionCache()
            _CACHE[cache_key] = cache
        return cache


def _copy_cache(cache: _SessionCache) -> _SessionCache:
    """只读视图用的浅拷贝（条目对象本身不被就地改写；后台提交是整表替换）。"""
    return _SessionCache(children=dict(cache.children), labels=dict(cache.labels),
                         phases=dict(cache.phases), turns=dict(cache.turns),
                         budgets=dict(cache.budgets), task_usage=dict(cache.task_usage))


def _clone_entry(entry: _ChildEntry) -> _ChildEntry:
    return _ChildEntry(totals=entry.totals, source=entry.source, phase=entry.phase,
                       tries=entry.tries, coords=tuple(entry.coords or ()),
                       seen=tuple(entry.seen or ()), composition=entry.composition)


def _clone_cache(cache: _SessionCache) -> _SessionCache:
    """后台线程自己的副本：worker 只改它，提交时再按代次整表替换回缓存。"""
    return _SessionCache(
        children={task_id: _clone_entry(entry)
                  for task_id, entry in cache.children.items() if entry is not None},
        labels=dict(cache.labels), phases=dict(cache.phases), turns=dict(cache.turns),
        budgets=dict(cache.budgets), task_usage=dict(cache.task_usage))


def _cached_children(cache: _SessionCache, parent_turns):
    """只读缓存里已知的子任务（**零 RPC**）：界面这一拍不等待冷缓存查询。"""
    roles: list[tuple[str, usage_mod.TurnTotals]] = []
    assemblies: list[tuple[str, "ContextComposition | None"]] = []
    unknown = 0
    latest_only = 0
    legacy = []
    counted: set[str] = set()
    for turn_id in list(parent_turns)[-MAX_PARENT_TURNS:]:
        task_ids = cache.turns.get(turn_id)
        if task_ids is None:
            continue
        for task_id in task_ids:
            if task_id in counted:
                continue
            counted.add(task_id)
            entry = cache.children.get(task_id)
            label = cache.labels.get(task_id) or task_id
            assemblies.append((label, getattr(entry, "composition", None)))
            item = cache.task_usage.get(task_id, getattr(entry, "totals", None))
            if item is None:
                unknown += 1
                continue
            if task_id not in cache.task_usage:
                if entry.source == "latest":
                    latest_only += 1
                legacy.append(item)
            roles.append((label, item))
    return tuple(roles), unknown, latest_only, tuple(assemblies), legacy


def _cached_budget(cache: _SessionCache, parent_turns) -> PoolBudget | None:
    """最新父回合的请求池快照；它还没被列过时是未知（不拿更早回合的池冒充）。"""
    turns = list(parent_turns)[-MAX_PARENT_TURNS:]
    if not turns:
        return None
    return cache.budgets.get(turns[-1])


def _needs_listing(cache: _SessionCache, parent_turns) -> bool:
    """还有父回合没列过子任务（冷缓存/列表失败）——这一格显示「未提供」。"""
    return any(turn_id not in cache.turns
               for turn_id in list(parent_turns)[-MAX_PARENT_TURNS:])


def _child_visible(cache: _SessionCache, parent_turns) -> tuple:
    """可见事实签名：只用于判断后台刷新有没有值得重画的变化。"""
    rows = []
    counted: set[str] = set()
    for turn_id in list(parent_turns)[-MAX_PARENT_TURNS:]:
        task_ids = cache.turns.get(turn_id)
        if task_ids is None:
            continue
        for task_id in task_ids:
            if task_id in counted:
                continue
            counted.add(task_id)
            entry = cache.children.get(task_id)
            rows.append((task_id, cache.labels.get(task_id) or task_id,
                         getattr(entry, "totals", None),
                         getattr(entry, "source", ""),
                         getattr(entry, "composition", None)))
    return tuple(rows)


def _probe_needed(entry, listed_usage, signature) -> bool:
    """列表已给用量时，只在首次或有新事实时为上下文圆环读子会话。"""
    fresh_fact = (entry is None
                  or signature != tuple(getattr(entry, "seen", ()) or ()))
    if listed_usage:
        return fresh_fact
    upgrade = (entry is not None and entry.source == "latest"
               and entry.tries < MAX_UPGRADE_TRIES)
    retry_unknown = (entry is not None and entry.totals is None
                     and entry.tries < MAX_UPGRADE_TRIES)
    return fresh_fact or upgrade or retry_unknown


def _refresh_needed(client, cache: _SessionCache, parent_turns) -> bool:
    """缓存里还有没有必须问服务端的新事实（只读内存标记，**零 RPC**）。

    与 `_collect_children` 的触发条件同源：问过的父回合不再问；child 投影标记/phase
    变化才算新事实，重试/升级也按 `MAX_UPGRADE_TRIES` 封顶。
    """
    if not parent_turns or MAX_CHILD_PROBES <= 0:
        return False
    if _needs_listing(cache, parent_turns):
        return True
    counted: set[str] = set()
    for turn_id in list(parent_turns)[-MAX_PARENT_TURNS:]:
        task_ids = cache.turns.get(turn_id)
        if task_ids is None:
            return True
        if any(str(cache.phases.get(tid) or "") != "settled" for tid in task_ids):
            return True
        for task_id in task_ids:
            if task_id in counted:
                continue
            counted.add(task_id)
            entry = cache.children.get(task_id)
            phase = str(cache.phases.get(task_id) or "")
            marker = _projection_marker(client, getattr(entry, "coords", ()) if entry else ())
            signature = _signature(phase, marker)
            if _probe_needed(entry, task_id in cache.task_usage, signature):
                return True
    return False


def _schedule_child_refresh(panel, client, parent_identity, cache_key, parent_turns):
    """有冷事实就起一条后台刷新（按代次）；调用线程立刻返回，绝不等 RPC。"""
    if not parent_turns:
        return False
    cache = _session_cache(cache_key)
    with _CACHE_LOCK, cache.lock:
        if cache.inflight:
            return False
        if not _refresh_needed(client, cache, parent_turns):
            return False
        cache.generation += 1
        generation = cache.generation
        cache.inflight = generation
        local = _clone_cache(cache)
    port = _gui_port(panel)
    try:
        threading.Thread(
            target=_child_refresh_worker,
            args=(client, parent_identity, cache_key, cache, generation, local,
                  tuple(parent_turns), port),
            name=CHILD_REFRESH_THREAD_NAME, daemon=True,
        ).start()
    except Exception:  # noqa: BLE001 - 起不了线程就退回已有缓存
        log.warning("全对话用量后台刷新线程起不来（保留上一份缓存）", exc_info=True)
        _commit_child_refresh(cache_key, cache, generation, None)
        return False
    return True


def _commit_child_refresh(cache_key, cache, generation, local,
                          parent_turns=()) -> bool:
    """按代次提交后台结果：过期/被清空/被换掉的代次直接丢弃。"""
    with _CACHE_LOCK, cache.lock:
        if cache.inflight == generation:
            cache.inflight = 0
        if local is None or _CACHE.get(cache_key) is not cache:
            return False
        if cache.generation != generation:
            return False
        changed = (cache.turns != local.turns
                   or cache.budgets != local.budgets
                   or cache.task_usage != local.task_usage
                   or _child_visible(cache, parent_turns) != _child_visible(local, parent_turns))
        cache.task_usage = local.task_usage
        cache.children = local.children
        cache.labels = local.labels
        cache.phases = local.phases
        cache.turns = local.turns
        cache.budgets = local.budgets
        return changed


def _child_refresh_worker(client, parent_identity, cache_key, cache, generation,
                          local, parent_turns, port):
    """后台线程：查子任务/用量并提交缓存；完成后把纯数据投回 GUI 线程触发重画。"""
    finished = False
    try:
        _collect_children(client, parent_identity, local, parent_turns)
        finished = True
    except Exception:  # noqa: BLE001 - 观测旁路失败保留上一份缓存
        log.warning("子任务用量后台刷新失败（保留上一份）", exc_info=True)
    changed = _commit_child_refresh(cache_key, cache, generation,
                                    local if finished else None, parent_turns)
    if not changed or port is None:
        return
    try:
        from . import offthread

        offthread.deliver(port, (cache_key, generation), what="全对话用量子任务刷新")
    except Exception:  # noqa: BLE001 - 通知失败不影响缓存
        log.info("子任务用量刷新通知投递失败（已忽略）", exc_info=True)


_USAGE_BRIDGE_CLASS = None


def _usage_bridge_class():
    """GUI 线程上的刷新桥（懒加载：本模块导入时仍然零 Qt）。"""
    global _USAGE_BRIDGE_CLASS
    if _USAGE_BRIDGE_CLASS is not None:
        return _USAGE_BRIDGE_CLASS
    from PySide6.QtCore import QObject, Qt

    from . import offthread

    class _UsageBridge(QObject):
        def __init__(self, panel):
            super().__init__(panel if isinstance(panel, QObject) else None)
            self._panel_ref = weakref.ref(panel)
            self._port = offthread.ResultPort(self)
            self._port.posted.connect(self._on_posted, Qt.ConnectionType.QueuedConnection)

        def port(self):
            return self._port.port()

        def _on_posted(self, payload):
            if not isinstance(payload, tuple) or len(payload) != 2:
                log.warning("全对话用量后台刷新收到不认识的结局：%r", payload)
                return
            panel = self._panel_ref()
            if panel is None:
                return
            refresh = getattr(panel, "refresh_usage", None)
            if not callable(refresh):
                return
            try:
                refresh()
            except Exception:  # noqa: BLE001 - 刷新是旁路，不许把面板带下水
                log.warning("全对话用量后台刷新回写失败（已忽略）", exc_info=True)

    _USAGE_BRIDGE_CLASS = _UsageBridge
    return _USAGE_BRIDGE_CLASS


def _gui_port(panel):
    """面板在真实 Qt GUI 线程上时的投递口；没有事件循环/不是 GUI 线程就返回 None。"""
    try:
        from PySide6.QtCore import QCoreApplication, QThread
    except Exception:  # noqa: BLE001 - 没有 Qt 的进程（headless/纯数据测试）
        return None
    app = QCoreApplication.instance()
    if app is None:
        return None
    try:
        if QThread.currentThread() is not app.thread():
            return None
    except Exception:  # noqa: BLE001
        return None
    if not callable(getattr(panel, "refresh_usage", None)):
        return None
    bridge = getattr(panel, _BRIDGE_ATTR, None)
    if bridge is None:
        try:
            bridge = _usage_bridge_class()(panel)
            setattr(panel, _BRIDGE_ATTR, bridge)
        except Exception:  # noqa: BLE001 - 桥建不起来时后台结果仍会进缓存
            log.info("全对话用量刷新桥接建不起来（后台结果仍会进缓存）", exc_info=True)
            return None
    try:
        return bridge.port()
    except Exception:  # noqa: BLE001
        return None


def _collect_children(client, parent_identity, cache, parent_turns):
    """后台只填缓存副本；角色分项与全对话合计由 snapshot 读取同一份快照。"""
    probes = 0
    counted: set[str] = set()
    for turn_id in list(parent_turns)[-MAX_PARENT_TURNS:]:
        task_ids = cache.turns.get(turn_id)
        # 缓存里还有没收口的 child ⇒ 这次重列一次（**每个父回合最多 1 次**）：否则 phase 永远停在
        # 第一次读到的 "running"，收口之后的"最终那一次读取"就没有新事实可触发。
        stale = task_ids is None or any(
            str(cache.phases.get(tid) or "") != "settled" for tid in task_ids)
        if stale:
            try:
                listing = client.list_tasks(parent_identity, turn_id=turn_id)
            except Exception:  # noqa: BLE001 - 这一轮问不到 child：如实"读不到"，不是没有
                log.info("task.list 读不到（父回合 %s）", turn_id, exc_info=True)
                continue
            parent = getattr(listing, "parent_turn_id", "")
            if parent and parent != turn_id:
                log.info("子任务列表的父回合不匹配，忽略该快照")
                continue
            cache.budgets[turn_id] = PoolBudget.from_listing(listing, turn_id)
            collected: list[str] = []
            for child in getattr(listing, "children", ()) or ():
                task_id = str(getattr(child, "task_id", "") or "")
                if not task_id:
                    continue
                if cache.budgets[turn_id].has_children_usage or getattr(child, "usage", None):
                    cache.task_usage[task_id] = usage_mod.task_totals(getattr(child, "usage", None))
                else:
                    cache.task_usage.pop(task_id, None)
                cache.labels[task_id] = _role_label(child)
                cache.phases[task_id] = str(getattr(child, "phase", "") or "")
                collected.append(task_id)
            task_ids = tuple(collected)
            cache.turns[turn_id] = task_ids
        for task_id in task_ids:
            if task_id in counted:
                continue
            counted.add(task_id)
            entry = cache.children.get(task_id)
            phase = str(cache.phases.get(task_id) or "")
            # '新事实才新读'：签名 = (phase, child 投影标记)。同一状态下跨刷新不再重读；
            # phase 收口、或投影长出真实回合 ⇒ 签名变化 ⇒ 允许那一次最终读取（不被配额耗尽挡住）。
            marker = _projection_marker(client, getattr(entry, "coords", ()) if entry else ())
            signature = _signature(phase, marker)
            if _probe_needed(entry, task_id in cache.task_usage, signature) and probes < MAX_CHILD_PROBES:
                probes += 1
                fresh = _probe_child(client, parent_identity, turn_id, task_id,
                                     phase=phase,
                                     role=cache.labels.get(task_id, ""))
                if fresh is not None:
                    if fresh.source in ('latest', 'unknown') and entry is not None:
                        # **失败不破坏最后一份真实账**：保留 totals/source，只把尝试次数 +1。
                        entry.tries = int(getattr(entry, 'tries', 0) or 0) + 1
                        entry.seen = fresh.seen or signature
                        if fresh.coords:
                            entry.coords = fresh.coords
                        if fresh.source == 'latest' and fresh.totals is not None:
                            entry.totals, entry.source = fresh.totals, 'latest'
                        if fresh.composition is not None:
                            entry.composition = fresh.composition
                    else:
                        cache.children[task_id] = fresh


def _role_label(child) -> str:
    """角色那一行怎么称呼它：角色名 → 模型 id → task id（取第一个非空的）。"""
    for value in (getattr(child, "role_name", "") or "",
                  getattr(child, "execution_model_id", "") or "",
                  str(getattr(child, "task_id", "") or "")):
        if str(value).strip():
            return str(value).strip()
    return "角色"


def _projection_marker(client, coords) -> tuple:
    """child 投影的**内存**标记（事件数, 最后序号）；读不到就是空元组（不额外发 RPC）。"""
    if not coords:
        return ()
    from pet.harness_client.identity import SessionIdentity

    try:
        identity = SessionIdentity(
            profile_id=client.profile_id, backend_id=client.backend_id,
            session_id=str(coords[0]), branch_id=str(coords[1]))
        events = tuple(client.projection(identity).events)
    except Exception:  # noqa: BLE001 - 读不到就当"没有新事实"
        return ()
    if not events:
        return (0, 0)
    return (len(events), int(getattr(events[-1], "sequence", 0) or 0))


def _signature(phase, marker) -> tuple:
    return (str(phase or ""), tuple(marker or ()))


def _probe_child(client, parent_identity, parent_turn: str, task_id: str, *, phase="",
                 role: str = ""):
    """读一个 child 的用量：先看它已附着的投影（折**全部**回合），否则问最近一回合。

    返回的 entry 带上 `coords`（child 自己的坐标，供**不发 RPC** 地判断"投影有没有新东西"）
    与 `seen`（这次探测时的事实签名：phase + 投影标记）。``role`` 是这个 child 的显示名，
    一并写进它的组成（`ContextComposition.role`）——组成对象自己是下游读的那一份。
    """
    from pet.harness_client.identity import SessionIdentity

    coordinates = None
    try:
        view = client.read_child(parent_identity, task_id, turn_id=parent_turn)
        coordinates = getattr(view, "child_identity", None)
    except Exception:  # noqa: BLE001 - 读不到身份 = 用法未知（详情里会点数）
        log.info("task.read 读不到 child %s", task_id, exc_info=True)
        return _ChildEntry(None, "unknown", "", seen=_signature(phase, ()))
    if not coordinates:
        # 老服务端没有 `childIdentity`：身份不可核对，不许拿父回合的身份去问它的账。
        return _ChildEntry(None, "unknown", "", seen=_signature(phase, ()))
    session_id, branch_id = coordinates
    coords = (str(session_id), str(branch_id))
    seen = _signature(phase, _projection_marker(client, coords))
    identity = SessionIdentity(
        profile_id=client.profile_id, backend_id=client.backend_id,
        session_id=str(session_id), branch_id=str(branch_id))
    try:
        turns, _partial = fold_turns(tuple(client.projection(identity).events))
    except Exception:  # noqa: BLE001
        turns = []
    from .context_ring import composition_in, latest_assembly

    if turns:
        return _ChildEntry(usage_mod.merge_totals(
            usage_mod.turn_totals(usage) for _turn, usage in turns), "projection", "",
            coords=coords, seen=seen, composition=latest_assembly(turns, role=role))
    try:
        report = client.usage(identity)
    except Exception:  # noqa: BLE001 - 没有终态/已被裁掉：这是"读不到"，不是 0
        log.info("child %s 的 usage.query 读不到", task_id, exc_info=True)
        return _ChildEntry(None, "unknown", "")
    latest = {
        "requests": [dict(row) for row in report.requests],
        "usageComplete": report.usage_complete,
        "truncated": report.truncated,
    }
    return _ChildEntry(usage_mod.turn_totals(latest), "latest", "", coords=coords,
                       seen=seen, composition=composition_in(latest, role=role))


__all__ = [
    "ConversationView",
    "MAX_CHILD_PROBES",
    "MAX_PARENT_TURNS",
    "PoolBudget",
    "apply_label",
    "engine_is_harness",
    "fold_turns",
    "pool_summary_text",
    "refresh",
    "reset_cache",
    "snapshot",
]
