# -*- coding: utf-8 -*-
"""转向之后，那份**计划**有没有被改写（只判定与措辞，不碰界面、不碰 Qt）。

缺陷形态（真实能力矩阵 2026-12-10 · `steer_cancel` R3）：用户在一轮进行中转向
「只写清单的前 3 个条目、后缀改 .md，其他要求照旧」，转向文本确实进了后续请求，可
**已排定的计划没有被改写**——产物里同时留着旧计划的 6 个 `.txt` 与新的 3 个 `.md`。
产品侧修前没有任何"旧步骤作废"的语义：`HarnessLane.offer_steering` 只是把这句话追加
成一条 `intentKind=steering` 的提交，`plan.update` 那份快照一个字节都不动。

规则（与 F2 的 `expects_plan` 同一种形状——**没有证据就不指控**，有证据就必须看得见）：

* 转向被引擎受理的那一刻，记下**当时在用的计划**（步骤文本，:class:`SteerMark`）；
* 这一轮的终态那一拍再读一次，两份比对：
  - 旧步骤里**有条目真的不在**新计划里了（被删掉、被改写）→ 一条**回执**，点名哪几步
    不再在计划里（= 被作废/替换）、哪几步新进来；
  - 旧步骤一条不少（末了多几步也算）→ 一条**常显问题行**，并且不许说成"已改写"：
    计划**变长**不是改写，那正是缺陷的另一种形态（旧 6 个 `.txt` 与新 3 个 `.md` 并存）；
  - 任一次读不成 = 没有可比对的证据 → 什么都不说（`judge` 返回 ``None``）。

判据只有"步骤文本序列"这一条：状态翻转（pending → completed）**不算**改写——把旧步骤
标成完成不会让它们从计划里消失，而那正是缺陷的形态。**"序列不相等"本身也不算改写**：
2026-12-11 独立审查指出旧判据在这里有假阳性——旧六步原样保留、末尾追加三步 `.md` 同样
让两份序列不相等，于是一个字都没被作废的计划被报成「已按转向改写」。改写/作废的证据只有
一条：**旧步骤里有条目从计划里消失了**；消失的那几条就是被替换掉的那几步（回执点名）。

计划仍然只有一份事实（本分支日志里最后一次 `plan.update` 的输出，X12）：这里判的是
"同一份快照转向前后变没变"，不新建第二套计划状态。

**证据是事件，不是文本**（2026-12-12，Astra 计划 §4）：引擎在 `submitResult.receipt` 上
多报两格结构化字段——`deliveryStatus`（这次转向到底送到没有）与 `planRevision`（计划服务端
算出来的 diff）。产品只读这两格：

* 送达：`delivery_status()` 把回执读成 :class:`Delivery`。**缺字段 = 老引擎**（按旧语义
  accepted 降级，屏上不多一格，也绝不因此报成功）；`undelivered` = 这一次转向无效，
  留痕并说原因；`deferred` = 排队，送达还没发生；
* 改写：`judge(..., revision=...)` 优先读 `planRevision` 的 `removed_ids`/`replaced_ids`，
  没有这格（老引擎 / 老 store）才落回"步骤文本序列"那套旧判据。文本从此只是**证据缺失时
  的降级路径**，不是第一判据——它分不清"换掉了"与"重排了"，而引擎算得清。
"""
from __future__ import annotations

import dataclasses
from collections.abc import Mapping

#: 旧步骤**一条不少**（逐字相同，或只在末尾多了几步）：没有一步被作废，计划没改写。
MISSING = "missing"
#: 旧步骤里**至少一条真的离开了计划**（被作废/替换），新步骤可能同时进来。
REWRITTEN = "rewritten"

#: 悬停明细里每一侧最多点名几步（其余折成「等 N 步」）。明细进的是 tooltip，一屏放得下
#: 一整个六步清单（矩阵里那份就是六步）；再长就折起来，不让一条提示吃掉整个 tooltip。
MAX_NAMED = 8
#: **可见那一行**里最多点名几步：用户不悬停也要看得见"被换掉的是哪几步"，但一行不能
#: 变成整份计划——所以两小步逐字点名，其余折成「等 N 步」。
MAX_INLINE = 2


@dataclasses.dataclass(frozen=True)
class SteerMark:
    """转向被受理那一刻**在用的计划**。

    ``steps is None`` = 那一刻读不成（没有可比对的证据）——与"计划是空的"是两件事，
    混成一个值就会把"读不出来"读成"本来没有计划"，然后凭空指控一句。

    ``ids`` 与 ``steps`` **逐位对齐**（同一份快照）：引擎的 `planRevision` 只点名 id，
    没有这份对照就只能把 id 原样丢给用户。老调用方只传 ``steps``，id 那些格子为空元组
    ——那时结构化 diff 对不上名字，判据落回文本那条旧路径（不猜）。

    ``revision`` = 转向这一刻**已经知道的**计划版本（0 = 引擎当时还没报过）。终态那一拍
    拿它做界线：不比它新的一版描述的不是这一轮的变化（见 :func:`revision_since`）。
    """

    steps: tuple[str, ...] | None
    ids: tuple[str, ...] = ()
    revision: int = 0



@dataclasses.dataclass(frozen=True)
class Verdict:
    """一次判定的结论：`kind` 决定它是回执还是问题行，正文与明细都由这里给。"""

    kind: str
    text: str
    detail: str
    removed: tuple[str, ...] = ()
    added: tuple[str, ...] = ()


# ------------------------------------------------------------------ 送达（receipt）
#: 引擎受理了这次提交（`submitResult.receipt.deliveryStatus`）。
DELIVERY_ACCEPTED = "accepted"
#: 引擎已把它拉进**本轮请求**（终态核对的那一格）。
DELIVERY_DRAINED = "drained"
#: 受理了，但这一拍还排着（等当前步骤结束再送）：**送达还没发生**。
DELIVERY_DEFERRED = "deferred"
#: 没送到（回合结束/被取消/核对失败）：这一次转向无效。
DELIVERY_UNDELIVERED = "undelivered"
DELIVERY_STATES = (
    DELIVERY_ACCEPTED, DELIVERY_DRAINED, DELIVERY_DEFERRED, DELIVERY_UNDELIVERED)

#: 回执上**没有**这一格（老引擎 / 老客户端形状）：按旧语义 accepted 读，但这不是证据。
#: 它不是 `DELIVERY_STATES` 的一员——"没报"与"报了 accepted"是两件事，屏上也不同：
#: 前者一个字都不多说（旧行为），后者才说"已送达"。
DELIVERY_LEGACY = "legacy"
#: 报了，但值读不懂：既不判成功也不判失败，屏上如实说"无法确认"。
DELIVERY_UNKNOWN = "unknown"


@dataclasses.dataclass(frozen=True)
class Delivery:
    """一份 `deliveryStatus` 的读数（`status` 恒有值；老回执是 ``legacy``）。"""

    status: str = DELIVERY_LEGACY
    reason: str = ""

    @property
    def reported(self) -> bool:
        """引擎报过这一格吗（老回执为假：不当成证据，也不因此报成功）。"""
        return self.status != DELIVERY_LEGACY

    @property
    def delivered(self) -> bool:
        """受理/已拉取：这次转向仍然算数（`deferred` 不算——送达还没发生）。"""
        return self.status in (DELIVERY_ACCEPTED, DELIVERY_DRAINED)

    @property
    def queued(self) -> bool:
        return self.status == DELIVERY_DEFERRED

    @property
    def void(self) -> bool:
        """这次操作**无效**（引擎明说没送到）。只有 `undelivered` 会走到这里。"""
        return self.status == DELIVERY_UNDELIVERED


def _field(source, *names):
    """从 mapping 里取第一个存在的键（调用方只给纯数据；不是 mapping 就什么都没有）。"""
    if not isinstance(source, Mapping):
        return None
    for name in names:
        if name in source and source[name] is not None:
            return source[name]
    return None


def delivery_status(receipt) -> Delivery:
    """`submitResult.receipt` → :class:`Delivery`（**永不抛**，缺字段按旧语义降级）。

    线缆上这一格有两种合法写法（Rust 侧契约未定死之前两种都认，产品不替引擎挑）：
    对象 ``{"status": "deferred", "reason": "…"}`` 或裸字符串 ``"deferred"``（原因另放
    同级 ``deliveryReason``）。读不懂的值落到 :data:`DELIVERY_UNKNOWN`——**不许**读成
    accepted：那会把"我不知道"说成"送到了"。
    """
    raw = _field(receipt, "deliveryStatus", "delivery_status")
    if raw is None:
        return Delivery(DELIVERY_LEGACY)
    reason = ""
    if isinstance(raw, Mapping):
        reason = str(_field(raw, "reason", "detail", "message") or "").strip()
        raw = _field(raw, "status", "state", "deliveryStatus", "delivery_status")
    else:
        reason = str(_field(receipt, "deliveryReason", "delivery_reason") or "").strip()
    status = str(raw or "").strip().lower()
    if status in DELIVERY_STATES:
        return Delivery(status, reason)
    return Delivery(
        DELIVERY_UNKNOWN,
        reason or f"引擎报的送达状态 {status!r} 不是这四值之一",
    )


def delivery_text(delivery) -> str:
    """送达状态 → 屏上那一行「你的操作 · …」；老回执 → 空串（旧行为，不多一格）。

    三个状态各说各的事实，谁也不冒充谁：`accepted` 只能说到"引擎已受理"，
    `drained` 才说"已进入本轮请求"，`deferred` 明说是排队（送达还没发生），
    `undelivered` 带 `✗` 前缀（步骤行按失败色渲染，用户不读字也看得出没送到）。
    """
    if delivery is None:
        return ""
    status = getattr(delivery, "status", DELIVERY_LEGACY)
    reason = str(getattr(delivery, "reason", "") or "").strip()
    if status == DELIVERY_DRAINED:
        return "你的操作 · 插话已送达（已进入本轮请求）"
    if status == DELIVERY_ACCEPTED:
        return "你的操作 · 插话已送达（引擎已受理）"
    if status == DELIVERY_DEFERRED:
        return "你的操作 · 插话已排队：等当前这一步结束再送（送达还没发生）"
    if status == DELIVERY_UNDELIVERED:
        return "✗ 你的操作 · 插话未送达" + (f"：{reason}" if reason else "")
    if status == DELIVERY_UNKNOWN:
        return "你的操作 · 插话送达状态无法确认" + (f"：{reason}" if reason else "")
    return ""


def delivery_detail(delivery) -> str:
    """送达行的悬停明细：引擎原话那一格（状态码 + 原因），没有就是空串。"""
    if delivery is None or not getattr(delivery, "reported", False):
        return ""
    lines = [f"deliveryStatus={getattr(delivery, 'status', '')}"]
    reason = str(getattr(delivery, "reason", "") or "").strip()
    if reason:
        lines.append(f"原因：{reason}")
    return "\n".join(lines)


#: 引擎在终态原因码里确认"这条插话进了本轮请求"的两种拼写（Astra §4 的 drain 那一拍）。
DRAINED_CODES = ("steering_drained", "steering_admitted")
#: 引擎在终态原因码里明说"这条插话没送到"。
UNDELIVERED_CODES = ("steering_undelivered",)

#: 到终态仍没有送达证据时的措辞。**它仍然是"未送达"**（不是"排队"）：排队是过程中
#: 的一拍，回合都结束了还挂在那里等于什么都没告诉用户。
UNCONFIRMED_REASON = "到终态没有拿到「已进入本轮请求」的确认"


def settle_queued(delivery, *, codes=()) -> Delivery:
    """排队（`deferred`）的那一次在回合收尾时对账：落成已送达 / 未送达，绝不停在"排队"。

    三档，互不冒充：

    * 终态原因码里有 ``steering_drained`` / ``steering_admitted`` → 已送达（引擎确认进了
      本轮请求）；
    * 有 ``steering_undelivered`` → 未送达（引擎自己说的，原因原样带出）；
    * 两样都没有 → **未送达**，原因是"到终态没有拿到确认"：Astra §4 的合同是"未 drain
      写 steering_undelivered"，所以这里不能把"没确认"读成"送到了"——用户要重发一次
      的那句话，宁可多说一次，也不能让它悄悄消失。

    非排队的一律原样返回（已送达/未送达/老回执都有自己的落点，不在这里改判）。
    """
    if delivery is None or not getattr(delivery, "queued", False):
        return delivery
    seen = {str(code or "") for code in (codes or ())}
    if seen.intersection(DRAINED_CODES):
        return Delivery(DELIVERY_DRAINED, "")
    if seen.intersection(UNDELIVERED_CODES):
        reason = (str(getattr(delivery, "reason", "") or "").strip()
                  or "引擎判定这次插话没有送进本轮请求")
        return Delivery(DELIVERY_UNDELIVERED, reason)
    return Delivery(DELIVERY_UNDELIVERED, UNCONFIRMED_REASON)


# ------------------------------------------------------------------ 计划版本（planRevision）
@dataclasses.dataclass(frozen=True)
class PlanRevision:
    """`submitResult.receipt.planRevision` 的读数（引擎算好的 diff，产品只读）。

    `changed` 三值：``None`` = 引擎没报这一格（不猜）；``False`` = 真的没变；
    ``True`` = 变了（变长与改写都算"变"，区别在 `removed_ids` / `replaced_ids`）。
    老 plan 没有 revision → 读成 0（Astra 计划 §4 的兼容迁移那一格）。
    """

    plan_id: str = ""
    revision: int = 0
    base_revision: int = 0
    changed: bool | None = None
    removed_ids: tuple[str, ...] = ()
    replaced_ids: tuple[str, ...] = ()
    created_by_turn: str = ""

    @property
    def reported(self) -> bool:
        return bool(self.plan_id) or self.revision > 0


def _int_of(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _ids_of(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
        return (text.strip(),) if text.strip() else ()
    if isinstance(value, Mapping):
        return ()
    try:
        return tuple(str(item).strip() for item in value
                     if item is not None and str(item).strip())
    except TypeError:
        return ()


def plan_revision(receipt) -> PlanRevision | None:
    """`submitResult.receipt` → :class:`PlanRevision`；没有/读不懂 → ``None``（不猜）。"""
    raw = _field(receipt, "planRevision", "plan_revision")
    if not isinstance(raw, Mapping):
        return None
    changed = _field(raw, "changed")
    changed = changed if isinstance(changed, bool) else None
    revision = PlanRevision(
        plan_id=str(_field(raw, "planId", "plan_id") or ""),
        revision=max(0, _int_of(_field(raw, "revision"))),
        base_revision=max(0, _int_of(_field(raw, "baseRevision", "base_revision"))),
        changed=changed,
        removed_ids=_ids_of(_field(raw, "removedIds", "removed_ids")),
        replaced_ids=_ids_of(_field(raw, "replacedIds", "replaced_ids")),
        created_by_turn=str(_field(raw, "createdByTurn", "created_by_turn") or ""),
    )
    return revision if revision.reported or revision.changed is not None else None


def newer_revision(current, candidate):
    """两份 revision 里更**新**的那一份（乱序回执不许把版本号读回退）。

    同一份计划（同 `plan_id`，或任一侧没报 id）只前进不后退；换了计划（id 不同）
    就承认新的那一份——那是另一份计划，不是"回退"。
    """
    if candidate is None:
        return current
    if current is None:
        return candidate
    if current.plan_id and candidate.plan_id and current.plan_id != candidate.plan_id:
        return candidate
    return candidate if candidate.revision >= current.revision else current


def revision_since(revision, base: int):
    """把"转向那一刻已经知道的版本"之后的信息标出来：只有**更新**的那一版算这一轮的证据。

    `changed is False` 说的是"这一版相对上一版没变"，它管不到转向之后发生的事——转向
    那一刻就已经是这个版本时，拿它去否决文本证据，会把一次真的改写读成"没改写"。
    所以不比 `base` 新时把 `changed` 抹成 ``None``（不猜），正证据（`removed_ids` /
    `replaced_ids`）照旧：它说的是"这几步被拿掉了"，与新旧无关。
    """
    if revision is None:
        return None
    if int(getattr(revision, "revision", 0) or 0) <= int(base or 0):
        return dataclasses.replace(revision, changed=None)
    return revision


def _has_diff(revision) -> bool:
    """这份 `planRevision` 有没有**可用的 diff 证据**（不只是版本号）。

    只看三格：引擎明说变没变（`changed`）、被拿掉的 id、被替换的 id。版本号本身不是
    diff——`revision=3` 说明"这是第三版"，说不出哪几步被作废。
    """
    if revision is None:
        return False
    return (getattr(revision, "changed", None) is not None
            or bool(getattr(revision, "removed_ids", ()))
            or bool(getattr(revision, "replaced_ids", ())))


def step_ids(snapshot) -> tuple[str, ...]:
    """一份计划快照 → 逐位的条目 id（与 :func:`step_texts` 同一份过滤顺序）。"""
    if snapshot is None or not getattr(snapshot, "ok", False):
        return ()
    ids = []
    for position, item in enumerate(getattr(snapshot, "items", ()) or ()):
        text = str(getattr(item, "text", "") or "").strip()
        if text:
            ids.append(str(getattr(item, "id", "") or position + 1))
    return tuple(ids)


def _texts_of_ids(mark, ids) -> tuple[str, ...]:
    """结构化 diff 点名的 id → 人看得懂的那几步（对不上就跳过，不编一句）。"""
    marks = tuple(getattr(mark, "steps", ()) or ())
    names = tuple(getattr(mark, "ids", ()) or ())
    if not names or len(names) != len(marks):
        return ()
    wanted = set(ids)
    return tuple(text for item_id, text in zip(names, marks) if item_id in wanted)


def step_texts(snapshot) -> tuple[str, ...]:
    """一份计划快照 → 步骤文本（空条目丢掉；没有计划 = 空元组）。

    读不成的快照（``ok`` 为假）也返回空元组——**调用方**要区分"读不成"与"本来没有"，
    该区分的依据在 `HarnessLane._steer_plan_mark` 那一格（它先看投影给的原因，读不成
    记成 ``SteerMark(None)``）。
    """
    if snapshot is None or not getattr(snapshot, "ok", False):
        return ()
    texts = []
    for item in (getattr(snapshot, "items", ()) or ()):
        text = str(getattr(item, "text", "") or "").strip()
        if text:
            texts.append(text)
    return tuple(texts)


def judge(mark, after, *, wrote_plan: bool, revision=None) -> Verdict | None:
    """`(转向那一刻的计划, 终态那一刻的计划)` → 结论；``None`` = 没有证据，不指控。

    判据（**唯一一份**，`HarnessLane` 只调用它，不在别处再判一次）：

    * 旧步骤里有条目不在新计划里了 → ``REWRITTEN``：那几条就是被作废/替换的步骤，
      `removed` / `added` 两侧点名（"替换结果要能被点名"）；
    * 旧步骤一条不少（不论末尾多了几步）→ ``MISSING``：计划没有按转向改写；
    * 转向前本来没有计划：转向之后也还是没有 = 矩阵 R3 那句"没有写过计划"；转向之后
      写下了几步 = 没有旧步骤可作废，这一格不判（``None``，不指控也不邀功）。

    ``revision``（`receipt.planRevision`，Astra §4）给出时**它压过文本**：

    * `removed_ids` / `replaced_ids` 非空 → 那几步就是引擎算出来的"被作废/替换"，
      文本只用来把 id 翻成名字（:func:`_texts_of_ids`）；对不上名字才落回文本判据；
    * 引擎明说 ``changed is False`` → 没有改写，**哪怕两份文本看起来不一样**：
      "文本不等"从来不是改写的证据（重排、状态翻转、末尾追加都会让它不等）。

    `wrote_plan` 是终态自己的证据（这一轮的展示窗口里有没有 `plan.update`，见
    `HarnessLane._turn_wrote_plan`）：它只改**说法**，不改判据——"根本没写过计划"与
    "写了但内容一模一样"都要说成没改写，但用户需要的下一步不一样。
    """
    if mark is None or mark.steps is None or after is None:
        return None
    before, current = tuple(mark.steps), tuple(after)
    if _has_diff(revision):
        named_ids = tuple(dict.fromkeys(
            (*getattr(revision, "removed_ids", ()), *getattr(revision, "replaced_ids", ()))))
        if named_ids:
            gone_by_id = _texts_of_ids(mark, named_ids)
            if gone_by_id:
                fresh = tuple(step for step in current if step not in before)
                return _rewritten(before, current, gone_by_id, fresh, revision=revision)
            # id 对不上旧快照（旧 mark 没有 id / 不是同一份计划）：这是"读不懂证据"，
            # 不是"没有证据"——落回文本判据，但绝不把没变的计划说成改写。
        if before and (revision.changed is False or (
                revision.changed is True and not named_ids)):
            fresh = tuple(step for step in current if step not in before)
            return _missing(before, fresh, wrote_plan=wrote_plan, revision=revision)
    gone = tuple(step for step in before if step not in current)
    fresh = tuple(step for step in current if step not in before)
    if not before:
        # 转向前没有计划：没有旧步骤可作废。转向之后仍没有 = R3 的"没写过计划"；
        # 转向之后写下了几步 = 这一格无从判定（不拿"0 步 → N 步"冒充"计划已按转向改写"）。
        if fresh:
            return None
        return _missing(before, fresh, wrote_plan=wrote_plan)
    if not gone:
        # 旧步骤一条不少：全同与"只是末尾追加"是同一档事实——没有一步被作废。
        return _missing(before, fresh, wrote_plan=wrote_plan)
    return _rewritten(before, current, gone, fresh)


def _revision_note(revision) -> str:
    """回执明细里的版本证据那一行（`planRevision` 没报时是空串）。"""
    if revision is None or not getattr(revision, "reported", False):
        return ""
    note = f"计划 rev {int(getattr(revision, 'revision', 0) or 0)}"
    base = int(getattr(revision, "base_revision", 0) or 0)
    if base:
        note += f"（基于 rev {base}）"
    if getattr(revision, "changed", None) is False:
        note += "：引擎判定这份计划没有变"
    return note


def _rewritten(before: tuple[str, ...], after: tuple[str, ...],
               gone: tuple[str, ...], fresh: tuple[str, ...], *, revision=None) -> Verdict:
    """旧步骤真的离开了计划：回执点名被作废/替换的那几步，以及新进的那几步。

    只在 `gone` 非空时调用（:func:`judge` 的分支），所以这里不再判一次"有没有消失的步"。
    """
    lines = ["不再在计划里：" + _namer(gone)]
    if fresh:
        lines.append("新进计划：" + _namer(fresh))
    note = _revision_note(revision)
    if note:
        lines.append(note)
    # 可见那一行也要点名：用户不悬停就看得见"被换掉的是哪几步"，一行最多两步。
    named = f"（{_inline(gone)}）"
    return Verdict(
        kind=REWRITTEN,
        text=f"计划已按转向改写：{len(before)} 步 → {len(after)} 步{named}。",
        detail="\n".join(lines),
        removed=gone,
        added=fresh)


def _missing(before: tuple[str, ...], fresh: tuple[str, ...], *,
             wrote_plan: bool, revision=None) -> Verdict:
    """旧步骤一条不少（`fresh` = 新追加的步数）：没有一步被作废，不许说成改写。"""
    note = _revision_note(revision)
    suffix = f"\n{note}" if note else ""
    if not before:
        # 矩阵里那次真实的红就是这个形状：转向前后都没有一条 `plan.update`（8 份请求里
        # 0 次调用），旧步骤从来没有被写成计划条目，也就谈不上被作废。
        text = ("转向之后这一轮没有写过计划：原来的步骤没有被显式作废，"
                "新要求也没有落成计划条目。")
        return Verdict(kind=MISSING, text=text,
                       detail="转向前后都没有可比的计划条目（plan.update 记录为空）。")
    if fresh:
        # 只追加：计划变长**不是**改写（旧 6 个 `.txt` 与新 3 个 `.md` 并存正是缺陷本身）。
        text = (f"转向只在计划末尾追加了 {len(fresh)} 步：旧步骤一步都没有作废，"
                "计划没有按转向改写。")
        detail = ("仍在计划里的旧步骤：" + _namer(before)
                  + "\n新追加的步骤：" + _namer(fresh) + suffix)
        return Verdict(kind=MISSING, text=text, detail=detail, added=fresh)
    if not wrote_plan:
        text = "转向之后这一轮没有动过计划：旧步骤仍然有效，新要求叠在上面。"
    else:
        # 只说得起证的那句：判据只看"旧步骤还在不在"，顺序变了但一步没少也算这一档，
        # 所以不写"内容与转向之前相同"（那只对逐字相同成立）。
        text = "转向之后计划里没有一步被作废：旧步骤都还在（写过 plan.update）。"
    return Verdict(kind=MISSING, text=text,
                   detail="仍在计划里的旧步骤：" + "；".join(before) + suffix)


def _inline(steps: tuple[str, ...]) -> str:
    """可见那一行里的一句：`MAX_INLINE` 步逐字点名，多出来的折成「等 N 步」。"""
    head = "、".join(steps[:MAX_INLINE])
    if len(steps) <= MAX_INLINE:
        return f"{head} 不再在计划里"
    return f"{head} 等 {len(steps)} 步不再在计划里"


def _namer(steps: tuple[str, ...]) -> str:
    """点名有界：`MAX_NAMED` 步以内逐条列，多出来的折成「等 N 步」。"""
    head = "；".join(steps[:MAX_NAMED])
    rest = len(steps) - MAX_NAMED
    return head if rest <= 0 else f"{head} 等 {rest} 步"
