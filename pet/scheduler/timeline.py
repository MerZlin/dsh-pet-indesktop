# -*- coding: utf-8 -*-
"""定时任务时间层：到期计算、occurrence 身份、未来 N 次触发、DST/回拨规则。

**零 Qt、零网络、纯函数**（SPEC v3 §3.1）：所有"什么时候该响"的算术都在这里，
调用方注入 `now` 与时区，因此全部可用例在无窗口、无真实时钟的进程里确定性复算。

时间纪律（§2.2.2，逐条落在这里）：

- **墙钟管到期，单调钟只管时长**：本模块只接受 `datetime`（aware UTC）与 `zoneinfo`
  时区，从不读 `time.monotonic()`。用它做"上次到现在多久"在重启后必错。
- **存储一律 UTC 瞬时（`Z`，秒精度）**，展示由调用方按本地时区渲染。
- **DST**：`anchor_local` 的缺位时刻取其后第一个有效瞬时（并让调用方记一次
  `scheduler_anomaly`）；重复时刻只触发一次（取较早的那一次，occurrence key 由
  UTC 瞬时派生，天然唯一）。
- **`next_planned_after` 严格大于 now**：这是 §2.3.3 防自旋的唯一保证——任何
  "到期点 ≤ now"的 occurrence 必须先被处置并推进，然后才允许重排。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

__all__ = [
    "DueScan",
    "KIND_AFTER",
    "KIND_AT",
    "KIND_EVERY",
    "KINDS",
    "as_utc",
    "due_points",
    "format_iso_utc",
    "human_schedule",
    "local_zone",
    "localize",
    "next_fires",
    "next_planned_after",
    "occurrence_key",
    "occurrence_token",
    "parse_hhmm",
    "parse_iso_utc",
]

KIND_AT = "at"
KIND_AFTER = "after"
KIND_EVERY = "every"
KINDS = (KIND_AT, KIND_AFTER, KIND_EVERY)

#: 逐条列出到期点的上限（每任务每次 replan）。超出时由 `DueScan.truncated` 表达，
#: 更早的点折叠成一条 `missed/superseded_by_newer`（`detail` 里带条数）——不静默丢。
MAX_DUE_SCAN = 50
#: `anchor_local` 的扫描上界（天）：7 天周期 + 400 天余量，足够覆盖任何合法配置。
MAX_ANCHOR_SCAN_DAYS = 400


def local_zone():
    """当前本地时区（每次调用重读：系统时区变更后下一次复算即生效）。"""
    return datetime.now().astimezone().tzinfo


def as_utc(moment: datetime) -> datetime:
    """把 aware datetime 折成本地无关的 UTC 瞬时（naive 视为本地时间）。"""
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(timezone.utc)


def parse_iso_utc(text) -> datetime | None:
    """解析 `...Z` / `+00:00` / 带偏移的 ISO8601 → aware UTC；非法返回 ``None``。"""
    body = str(text or "").strip()
    if not body:
        return None
    if body.endswith(("Z", "z")):
        body = body[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(body)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc)


def format_iso_utc(moment: datetime) -> str:
    """秒精度 ISO8601 `Z`（存储与 occurrence 身份的唯一形态）。"""
    return as_utc(moment).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_hhmm(text) -> tuple[int, int] | None:
    body = str(text or "").strip()
    if len(body) != 5 or body[2] != ":":
        return None
    try:
        hour, minute = int(body[:2]), int(body[3:])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def localize(moment: datetime, tz=None) -> datetime:
    return as_utc(moment).astimezone(tz or local_zone())


def occurrence_key(task_id: str, planned_utc_iso: str) -> str:
    """occurrence 身份（§2.2.3）：由**计划时刻**派生，不由实际触发时刻派生。"""
    body = f"{str(task_id)}|{str(planned_utc_iso)}"
    return sha256(body.encode("utf-8")).hexdigest()[:16]


def occurrence_token(planned_utc_iso: str) -> str:
    """同一任务不同 occurrence 的短标签（诊断/面板用；不参与幂等）。"""
    return sha256(str(planned_utc_iso).encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------- 锚点与到期

def _schedule(task) -> dict:
    value = task.get("schedule") if isinstance(task, dict) else None
    return value if isinstance(value, dict) else {}


def _anchor_utc(task) -> datetime | None:
    """`every` 的节奏锚点（创建时刻），也用于 `at`/`after` 的唯一到期点。"""
    kind = task.get("kind") if isinstance(task, dict) else None
    schedule = _schedule(task)
    if kind in (KIND_AT, KIND_AFTER):
        return parse_iso_utc(schedule.get("at_utc"))
    if kind == KIND_EVERY:
        if schedule.get("period_s") is not None:
            return parse_iso_utc(schedule.get("anchor_utc")) or parse_iso_utc(
                task.get("created_at_utc")
            )
        return None
    return None


def _first_planned(task) -> datetime | None:
    kind = task.get("kind")
    schedule = _schedule(task)
    if kind in (KIND_AT, KIND_AFTER):
        return parse_iso_utc(schedule.get("at_utc"))
    if kind == KIND_EVERY and schedule.get("period_s") is not None:
        anchor = _anchor_utc(task)
        return None if anchor is None else anchor + timedelta(seconds=int(schedule["period_s"]))
    return None


def _period_candidate(task, now: datetime) -> datetime | None:
    """`period_s` 任务在 `now` 之前（含）的最后一个计划点（闭式，不逐点扫）。"""
    schedule = _schedule(task)
    anchor = _anchor_utc(task)
    if anchor is None or schedule.get("period_s") is None:
        return None
    period = int(schedule["period_s"])
    if period <= 0 or now < anchor + timedelta(seconds=period):
        return None
    steps = int((now - anchor).total_seconds() // period)
    while steps > 0 and anchor + timedelta(seconds=steps * period) > now:
        steps -= 1
    if steps <= 0:
        return None
    return anchor + timedelta(seconds=steps * period)


def _wall_to_utc(day: date, hour: int, minute: int, tz) -> tuple[datetime, bool]:
    """本地墙钟 → UTC 瞬时；返回 `(utc, dst_adjusted)`。

    - 正常时刻：两个 fold 给出同一瞬时 → 不加调整。
    - 重复时刻（回拨）：取**较早**的那一次（fold=0），只触发一次。
    - 缺位时刻（前拨）：取其后第一个有效瞬时（fold=0 的换算结果），并置
      `dst_adjusted=True`（调用方记一次 `scheduler_anomaly/clock_jump_forward`）。
    """
    naive = datetime(day.year, day.month, day.day, hour, minute)
    first = naive.replace(tzinfo=tz, fold=0)
    second = naive.replace(tzinfo=tz, fold=1)
    utc_first = first.astimezone(timezone.utc)
    utc_second = second.astimezone(timezone.utc)
    if utc_first == utc_second:
        return utc_first, False
    back_first = utc_first.astimezone(tz).replace(tzinfo=None)
    if back_first == naive:
        # 重复时刻：两个 fold 都还原到同一墙钟 → 取较早的一次。
        return utc_first, False
    # 缺位时刻：fold=1 落在缺口之前，fold=0 落在缺口之后（= 其后第一个有效瞬时）。
    return utc_first, True


def _anchor_days(task) -> tuple[int, ...] | None:
    """`anchor_local` 允许的 ISO 星期（1=周一）；`None` = 每天。"""
    days = _schedule(task).get("days")
    if days in (None, "", "daily"):
        return None
    if not isinstance(days, (list, tuple)):
        return None
    out: list[int] = []
    for raw in days:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if 1 <= value <= 7 and value not in out:
            out.append(value)
    return tuple(sorted(out)) or None


def _anchor_candidates_after(task, after: datetime, *, tz, limit: int):
    """`anchor_local` 在 `after` 之后的候选时刻（含 DST 调整标记）。"""
    hhmm = parse_hhmm(_schedule(task).get("anchor_local_hhmm"))
    if hhmm is None:
        return [], False
    hour, minute = hhmm
    days = _anchor_days(task)
    start = after.astimezone(tz).date()
    out: list[datetime] = []
    adjusted = False
    for offset in range(MAX_ANCHOR_SCAN_DAYS):
        day = start + timedelta(days=offset)
        if days is not None and day.isoweekday() not in days:
            continue
        utc, dst_adjusted = _wall_to_utc(day, hour, minute, tz)
        if utc <= after:
            continue
        adjusted = adjusted or dst_adjusted
        out.append(utc)
        if len(out) >= limit:
            break
    return out, adjusted


def next_planned_after(task, after: datetime, *, last_planned_utc=None, tz=None) -> datetime | None:
    """**严格大于** `after` 的下一个计划时刻（`None` = 这个任务不会再有下一次）。

    `at`/`after` 是一次性任务：已过就不再返回。`every` 在锚点序列上取下一个点。
    `last_planned_utc` 给出时把"已处置到的点"作为下界（引擎推进后不会回退）。
    """
    tz = tz or local_zone()
    moment = as_utc(after)
    floor = moment
    stored = parse_iso_utc(last_planned_utc)
    if stored is not None and stored > floor:
        floor = stored
    kind = task.get("kind") if isinstance(task, dict) else None
    if kind in (KIND_AT, KIND_AFTER):
        planned = _first_planned(task)
        return planned if planned is not None and planned > floor else None
    if kind != KIND_EVERY:
        return None
    schedule = _schedule(task)
    if schedule.get("period_s") is not None:
        anchor = _anchor_utc(task)
        if anchor is None:
            return None
        period = int(schedule["period_s"])
        if period <= 0:
            return None
        steps = int((floor - anchor).total_seconds() // period) + 1
        candidate = anchor + timedelta(seconds=max(steps, 1) * period)
        while candidate <= floor:
            candidate += timedelta(seconds=period)
        return candidate
    candidates, _adjusted = _anchor_candidates_after(task, floor, tz=tz, limit=1)
    return candidates[0] if candidates else None


@dataclass(frozen=True, slots=True)
class DueScan:
    """一次"哪些 occurrence 已到期且未处置"的扫描结论（纯数据）。"""

    points: tuple[datetime, ...] = ()
    newest: datetime | None = None
    #: 到期点太多、没能逐条列出的条数（>0 时由引擎折叠成一条 missed 记录）。
    truncated: int = 0
    dst_adjusted: bool = False

    @property
    def count(self) -> int:
        return len(self.points) + int(self.truncated)


def due_points(
    task,
    fired: "set[str] | frozenset[str] | tuple[str, ...]",
    now: datetime,
    *,
    last_planned_utc=None,
    tz=None,
    cap: int = MAX_DUE_SCAN,
) -> DueScan:
    """扫描 `task` 在 `now`（含）之前、尚未处置的到期点（升序）。

    `fired` 是 `state` 里该任务的 occurrence key 集合：**已经出现过（含错过的）
    key 一律跳过**——幂等只靠这枚盖戳（D4）。
    """
    tz = tz or local_zone()
    moment = as_utc(now)
    seen = set(fired or ())
    task_id = str(task.get("task_id") or "") if isinstance(task, dict) else ""
    floor = parse_iso_utc(last_planned_utc)
    kind = task.get("kind") if isinstance(task, dict) else None

    def _unhandled(planned: datetime) -> bool:
        if planned > moment:
            return False
        if floor is not None and planned <= floor:
            return False
        return occurrence_key(task_id, format_iso_utc(planned)) not in seen

    if kind in (KIND_AT, KIND_AFTER):
        planned = _first_planned(task)
        points = (planned,) if planned is not None and _unhandled(planned) else ()
        return DueScan(points=points, newest=points[-1] if points else None)

    if kind != KIND_EVERY:
        return DueScan()

    schedule = _schedule(task)
    if schedule.get("period_s") is not None:
        anchor = _anchor_utc(task)
        period_raw = schedule.get("period_s")
        if anchor is None or period_raw is None:
            return DueScan()
        period = int(period_raw)
        if period <= 0:
            return DueScan()
        first_index = 1
        if floor is not None and floor >= anchor:
            first_index = max(1, int((floor - anchor).total_seconds() // period) + 1)
        points: list[datetime] = []
        index = first_index
        # 逐点扫到 now 为止；到 cap 就停，剩下的由闭式补出"最新点"和条数。
        while len(points) < cap:
            candidate = anchor + timedelta(seconds=index * period)
            if candidate > moment:
                break
            if occurrence_key(task_id, format_iso_utc(candidate)) not in seen:
                points.append(candidate)
            index += 1
        newest = _period_candidate(task, moment)
        if newest is not None and floor is not None and newest <= floor:
            newest = None
        newest = newest or (points[-1] if points else None)
        listed = {format_iso_utc(item) for item in points}
        truncated = 0
        if newest is not None and format_iso_utc(newest) not in listed:
            # cap 截断：把"最新点之后没被逐条列出的更早到期点"折成条数。
            latest_index = int((newest - anchor).total_seconds() // period)
            truncated = max(0, latest_index - first_index + 1 - len(points))
            # 逐条列举的总量不超过 cap：让位一格给 newest（它才是要派发的那个）。
            points = points[-(cap - 1):] if cap > 1 else []
            points.append(newest)
        return DueScan(points=tuple(points), newest=newest, truncated=truncated)

    candidates, adjusted = _anchor_candidates_after(
        task, floor if floor is not None else moment - timedelta(days=MAX_ANCHOR_SCAN_DAYS),
        tz=tz, limit=cap + 1,
    )
    points = [item for item in candidates if item <= moment and _unhandled(item)]
    truncated = 0
    if len(points) > cap:
        truncated = len(points) - cap
        points = points[-cap:]
    newest = points[-1] if points else None
    return DueScan(points=tuple(points), newest=newest, truncated=truncated, dst_adjusted=adjusted)


# ---------------------------------------------------------------- 展示

def human_schedule(task) -> str:
    """计划的一行自然语言摘要（确认卡、面板、`schedule_list` 共用）。"""
    if not isinstance(task, dict):
        return "—"
    kind = task.get("kind")
    schedule = _schedule(task)
    tz = local_zone()
    if kind in (KIND_AT, KIND_AFTER):
        planned = parse_iso_utc(schedule.get("at_utc"))
        if planned is None:
            return "一次性（时刻缺失）"
        local = planned.astimezone(tz)
        weekday = "一二三四五六日"[local.weekday()]
        return f"一次性：周{weekday} {local.strftime('%Y-%m-%d %H:%M')}"
    if kind == KIND_EVERY:
        if schedule.get("period_s") is not None:
            seconds = int(schedule["period_s"])
            if seconds % 3600 == 0:
                return f"每 {seconds // 3600} 小时一次"
            if seconds % 60 == 0:
                return f"每 {seconds // 60} 分钟一次"
            return f"每 {seconds} 秒一次"
        hhmm = schedule.get("anchor_local_hhmm") or ""
        days = _anchor_days(task)
        if days is None:
            return f"每天 {hhmm}"
        names = "一二三四五六日"
        text = "、".join(f"周{names[day - 1]}" for day in days)
        return f"每{text} {hhmm}"
    return "（未知计划）"


def next_fires(task, now: datetime, count: int = 3, *, tz=None) -> tuple[datetime, ...]:
    """未来 `count` 次触发时刻（UTC 瞬时，升序）——确认卡与审计都用这一份复算。"""
    tz = tz or local_zone()
    moment = as_utc(now)
    out: list[datetime] = []
    cursor = moment
    for _ in range(max(0, int(count))):
        nxt = next_planned_after(task, cursor, tz=tz)
        if nxt is None:
            break
        out.append(nxt)
        cursor = nxt
    return tuple(out)


def next_fire_local_text(task, now: datetime, *, tz=None) -> str:
    """"下次什么时候"（本地时间 + 相对时长，面板每行都要能回答）。"""
    tz = tz or local_zone()
    fires = next_fires(task, now, 1, tz=tz)
    if not fires:
        return "不再触发"
    local = fires[0].astimezone(tz)
    delta = fires[0] - as_utc(now)
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        rel = f"{minutes} 分钟后"
    elif minutes < 60 * 24:
        rel = f"{minutes // 60} 小时后"
    else:
        rel = f"{minutes // (60 * 24)} 天后"
    return f"{local.strftime('%m-%d %H:%M')}（{rel}）"
