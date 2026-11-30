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
- **鱼群**：`task.list` 拿到父回合的 child，child **自己的** `(sessionId, branchId)` 只从
  `task.read` 的 `childIdentity` 来；读到之后优先用它**已附着**的投影折全部回合
  （resume 的每一回合照算），没附着才退到 `usage.query` 的"该分支最近一回合"，并在
  详情里注明。读不到 ⇒ 记"读不到"，**不是 0**。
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

零 Qt：本模块只拼文本与折事件；`apply_label` 是唯一碰控件的地方（给面板留的那一行钩子）。
"""
from __future__ import annotations

import logging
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
    #: 父回合 → 它有哪些 task id。**问过一次就不再问**：终态回合的 child 集不会变，
    #: 于是稳态刷新是 0 条 RPC；未收口的 child 靠 `phases` 重探，不重新 `task.list`。
    turns: dict[str, tuple[str, ...]] = field(default_factory=dict)


_CACHE: dict[tuple, _SessionCache] = {}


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
    _CACHE.clear()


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
    label.setText(text)
    label.setToolTip(detail or "")
    label.setVisible(bool(text))
    label.setProperty("unflushed", bool(unflushed is not None
                                       and not getattr(unflushed, "empty", True)))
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
def _client_and_identity(panel):
    """→ ``(client, identity, session_id)``；引擎没接上就 ``None``（不懒建连接）。"""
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
        return assistant.client(), assistant.identity(session_id), session_id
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

    def text(self) -> str:
        return usage_mod.conversation_line(
            totals=self.totals, turns=len(self.turns), coverage=self.coverage,
            roles_unknown=self.roles_unknown)

    def detail(self) -> str:
        rows = []
        for index, (turn_id, usage) in enumerate(self.turns, start=1):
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
        return detail


def snapshot(panel) -> ConversationView:
    """当前会话的**全对话**用量（主脑 + 鱼群角色）。"""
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
    totals = usage_mod.merge_totals(usage_mod.turn_totals(usage) for _, usage in turns)
    main_turns = len(turns)
    if main_turns == 0:
        totals = None
    # 覆盖率的分母 = 终态回合数（含没有 usage 块的：那是"这一轮没有账"，要算进分母）
    terminals = sum(1 for event in events
                    if str(getattr(event, "category", "") or "") == "turn_terminal")
    coverage = (main_turns, max(main_turns, terminals)) if terminals else None
    roles, roles_unknown, latest_only, assemblies = _collect_children(
        client, identity, _cache_key(identity), [turn_id for turn_id, _ in turns])
    if roles:
        totals = usage_mod.merge_totals(
            [totals] + [item for _, item in roles if item is not None])
    # Task D：最近一次真实装配的组成（同一份 usage 行里折出来，零新增请求）。
    # 主脑的组成点名 role=ROLE_MAIN：下游按组成对象做详情/审计时不必再从外层反推角色。
    from .context_ring import ROLE_MAIN, latest_assembly

    return ConversationView(
        totals=totals, turns=tuple(turns), coverage=coverage, roles=tuple(roles),
        roles_unknown=roles_unknown, roles_latest_only=latest_only,
        window_partial=window_partial, latest_assembly=latest_assembly(turns, role=ROLE_MAIN),
        role_assemblies=tuple(assemblies))


def _collect_children(client, parent_identity, cache_key, parent_turns):
    """→ ``(roles, unknown, latest_only, assemblies)``。有界：最多 `MAX_PARENT_TURNS` 个
    父回合、`MAX_CHILD_PROBES` 个 child；**问过的父回合不再问**，同一个 child 只算一次。

    `assemblies` 是每个角色**最近一次装配**的组成（Task D 圆环用）：读不到就是 `None`，
    它只影响"这个角色能不能画环"，绝不影响用量行的加总。"""
    # Astra P1-1：键必须是**完整父身份**（profile/backend/session/branch）。只用
    # session_id 的话，同一会话的两个分支会共用一份 child 缓存 —— 分支 B 会显示分支 A
    # 的角色 tokens（相同 task id 时甚至不会重新读）。
    cache = _CACHE.get(cache_key)
    if cache is None:
        if len(_CACHE) >= MAX_SESSIONS:
            _CACHE.pop(next(iter(_CACHE)), None)
        cache = _SessionCache()
        _CACHE[cache_key] = cache
    roles: list[tuple[str, usage_mod.TurnTotals]] = []
    assemblies: list[tuple[str, "ContextComposition | None"]] = []
    unknown = 0
    latest_only = 0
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
            collected: list[str] = []
            for child in getattr(listing, "children", ()) or ():
                task_id = str(getattr(child, "task_id", "") or "")
                if not task_id:
                    continue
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
            fresh_fact = entry is None or signature != tuple(getattr(entry, "seen", ()) or ())
            upgrade = (entry is not None and entry.source == 'latest'
                       and entry.tries < MAX_UPGRADE_TRIES)
            retry_unknown = (entry is not None and entry.totals is None
                             and entry.tries < MAX_UPGRADE_TRIES)
            if (fresh_fact or upgrade or retry_unknown) \
                    and probes < MAX_CHILD_PROBES:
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
                        entry = fresh
                        cache.children[task_id] = fresh
            label = cache.labels.get(task_id) or task_id
            assemblies.append((label, getattr(entry, "composition", None)))
            if entry is None or entry.totals is None:
                unknown += 1
                continue
            if entry.source == "latest":
                latest_only += 1
            roles.append((label, entry.totals))
    return tuple(roles), unknown, latest_only, tuple(assemblies)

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
    "apply_label",
    "engine_is_harness",
    "fold_turns",
    "refresh",
    "reset_cache",
    "snapshot",
]
