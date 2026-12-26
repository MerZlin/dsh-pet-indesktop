# -*- coding: utf-8 -*-
"""Round usage as the panel shows it: one line on the state row, per-request detail on hover.

Truth lives in the Harness turn (`turn_terminal.usage`, read back through `usage.query`);
this module only formats it. Two rules keep the formatting honest:

* **Never invent a number.** A provider that reported nothing gives a row whose
  `usageSource` is `provider_missing` and whose token fields are 0 with a labelled
  estimate. Printing those zeros as "0 tokens used" would claim a measurement nobody
  took, so a turn that contains them is summarised as "含 N 次无报文（估算）" and the
  rows themselves are left to speak per request.
* **Never invent a total.** `usage.query` returns rows and no aggregate
  (`contracts/context.md` L1: a total that cannot be decomposed is the defect). The
  sums here are computed from the rows this call actually returned, and a truncated
  reply says so instead of quietly presenting a partial sum as the whole.

Cached input is a *subset* of input (L8), so it is shown next to the input, never
added to it. `None` means the provider said nothing about caching — printed as
"缓存未知", not as 0.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..harness_client import USAGE_QUERY_MAX_ROWS
from ..token_scale import compact_pair, compact_tokens, thousands  # noqa: F401 - 再导出

log = logging.getLogger(__name__)

#: How many request rows the detail line lists before it stops (the rest are counted).
DETAIL_LIMIT = 12

#: `usageSource` → the user-facing word for where the numbers came from.
SOURCE_LABELS = {
    "provider_reported": "实测",
    "provider_stream_final": "实测（流末）",
    "provider_missing": "无报文",
}

#: `requestKind` → the word the panel uses for what the request was doing.
KIND_LABELS = {
    "planner": "规划",
    "answer": "回答",
    "compaction": "压缩",
    "finalization": "收尾",
}

#: `cache.missKind` → the word the panel uses for why cached input was missed.
MISS_KIND_LABELS = {
    "cache_unreported": "缓存未知",
    "cold_start": "首请求",
    "epoch_break": "前缀代换",
    "shape_change": "请求形态变化",
    "normal_append": "正常追加",
    "server_miss_or_unknown": "服务端/未知 miss",
}


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _rows(usage: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(usage, Mapping):
        return ()
    rows = usage.get("requests")
    if not isinstance(rows, (list, tuple)):
        return ()
    return tuple(row for row in rows if isinstance(row, Mapping))


def measured_rows(usage: Mapping[str, Any] | None) -> int:
    """Rows whose numbers the provider actually reported."""
    return sum(1 for row in _rows(usage) if row.get("usageSource") != "provider_missing")


def missing_rows(usage: Mapping[str, Any] | None) -> int:
    """Rows booked without a provider report (explicit estimates, not measurements)."""
    return sum(1 for row in _rows(usage) if row.get("usageSource") == "provider_missing")


def summary_line(usage: Mapping[str, Any] | None) -> str:
    """One line for the state row, or "" when there is nothing truthful to say.

    Example shapes:
        "5 次请求 · 输入 12,345（缓存 9,000）· 输出 480 · 全部实测"
        "4 次请求 · 输入 8,000（缓存未知）· 输出 300 · 含 1 次无报文（估算）"
    """
    rows = _rows(usage)
    if not rows:
        return ""
    total_input = sum(_int(row.get("inputTokens")) or 0 for row in rows)
    total_output = sum(_int(row.get("outputTokens")) or 0 for row in rows)
    caches = [row.get("cachedInputTokens") for row in rows]
    missing = missing_rows(usage)
    # A cached total is only a fact when every row reported one: summing the ones that
    # did and calling it "the cache" understates the hit without saying so.
    if caches and all(isinstance(value, int) and not isinstance(value, bool) for value in caches):
        cached = f"（缓存 {compact_tokens(sum(caches))}）"
    elif any(isinstance(value, int) and not isinstance(value, bool) for value in caches):
        cached = "（缓存部分未知）"
    else:
        cached = "（缓存未知）"
    parts = [
        f"{len(rows)} 次请求",
        f"输入 {compact_tokens(total_input)}{cached}",
        f"输出 {compact_tokens(total_output)}",
    ]
    if missing:
        parts.append(f"含 {missing} 次无报文（估算）")
    elif bool(usage.get("usageComplete")):
        parts.append("全部实测")
    # `truncated` is about the reader's ceiling, so the sum above is partial: say it.
    if bool(usage.get("truncated")):
        parts.append("明细已截断")
    return " · ".join(parts)


def _request_shape_text(row: Mapping[str, Any]) -> str:
    """Request-shape hints; empty for rows written before `requestShape` existed."""
    shape = row.get("requestShape")
    if not isinstance(shape, Mapping):
        return ""
    hints: list[str] = []
    if shape.get("toolsOffered") is False:
        hints.append("[无工具收尾]")
    if shape.get("reasoningEnabled") is False:
        hints.append("[关思考]")
    changes = shape.get("shapeChanges")
    if isinstance(changes, (list, tuple)):
        names = [name for name in changes if isinstance(name, str) and name]
        if names:
            hints.append(f"[形态变化: {', '.join(names)}]")
    return "".join(hints)


def _cache_miss_text(cache: Mapping[str, Any]) -> str:
    """Miss category/amount suffix; empty when the row predates those fields."""
    miss_kind = cache.get("missKind")
    label = (
        MISS_KIND_LABELS.get(miss_kind, miss_kind)
        if isinstance(miss_kind, str) and miss_kind
        else ""
    )
    miss_tokens = _int(cache.get("cacheMissTokens"))
    if label and miss_tokens is not None:
        return f" · {label}（未缓存 {compact_tokens(miss_tokens)}）"
    if label:
        return f" · {label}"
    if miss_tokens is not None:
        return f" · 未缓存 {compact_tokens(miss_tokens)}"
    return ""


def detail_lines(usage: Mapping[str, Any] | None) -> list[str]:
    """Per-request lines, one per booked request (bounded by `DETAIL_LIMIT`)."""
    rows = _rows(usage)
    lines: list[str] = []
    for index, row in enumerate(rows[:DETAIL_LIMIT], start=1):
        request_id = str(row.get("requestId") or "")
        kind = KIND_LABELS.get(str(row.get("requestKind") or ""), str(row.get("requestKind") or "请求"))
        source = SOURCE_LABELS.get(str(row.get("usageSource") or ""), str(row.get("usageSource") or "?"))
        head = f"#{index} {kind} · {request_id} · {source}"
        if row.get("usageSource") == "provider_missing":
            reason = ""
            missing = row.get("missing")
            if isinstance(missing, Mapping) and missing.get("reason"):
                reason = f"（{missing['reason']}）"
            estimate = row.get("estimated")
            charge = ""
            if isinstance(estimate, Mapping):
                charge = (
                    f" 估算 输入 {compact_tokens(_int(estimate.get('inputTokens')) or 0)}"
                    f" / 输出 {compact_tokens(_int(estimate.get('outputTokens')) or 0)}"
                )
            lines.append(f"{head}{reason}{_request_shape_text(row)}{charge}")
            continue
        cached = row.get("cachedInputTokens")
        cached_text = compact_tokens(cached) if isinstance(cached, int) else "未知"
        cache = row.get("cache") if isinstance(row.get("cache"), Mapping) else {}
        hit = cache.get("hitRate")
        hit_text = f" 命中 {hit:.0%}" if isinstance(hit, (int, float)) else ""
        epoch = " 前缀未变" if cache.get("prefixEpochUnchanged") is True else ""
        miss_text = _cache_miss_text(cache)
        shape_text = _request_shape_text(row)
        lines.append(
            f"{head} 输入 {compact_tokens(_int(row.get('inputTokens')) or 0)}"
            f"（缓存 {cached_text}{hit_text}）"
            f" 输出 {compact_tokens(_int(row.get('outputTokens')) or 0)}{epoch}{miss_text}{shape_text}"
        )
    if len(rows) > DETAIL_LIMIT:
        lines.append(f"…另有 {len(rows) - DETAIL_LIMIT} 次请求未列出")
    return lines


def tooltip(usage: Mapping[str, Any] | None) -> str:
    """The hover text: the one-line summary plus the per-request detail."""
    summary = summary_line(usage)
    lines = detail_lines(usage)
    if not lines:
        return summary
    return "\n".join([summary, *lines]) if summary else "\n".join(lines)


def read_usage(
    client: Any, identity: Any, turn_id: str, *, limit_rows: int = USAGE_QUERY_MAX_ROWS
) -> dict | None:
    """Fetch one turn's ledger as a plain mapping, or ``None`` when there is none.

    Defaults to the server's request-row ceiling (`USAGE_QUERY_MAX_ROWS`, 4096) so a
    real long turn is not falsely marked "明细已截断"; `summary_line` only reports
    truncation when the reply's own `truncated` flag says the ceiling was hit.

    The server refuses (rather than returning an empty list) for a turn that has not
    ended and for one whose record was pruned. Both are legitimate: a running turn has
    no ledger yet, and an aged-out one cannot be summarised. This function therefore
    answers ``None`` and leaves the panel showing no usage line, instead of drawing
    "0 次请求" over a turn that plainly ran.

    It never raises: usage is an observability side channel and must not take the
    terminal path down with it. A failure is logged at INFO (the store can be mid-close
    when a window shuts) and the caller simply shows nothing.
    """
    try:
        report = client.usage(identity, turn_id=turn_id, limit_rows=limit_rows)
    except Exception:  # noqa: BLE001 - see the docstring: never fail the terminal path
        log.info("Harness 用量读取失败（面板不显示用量行）", exc_info=True)
        return None
    return {
        "turnId": report.turn_id,
        "requests": [dict(row) for row in report.requests],
        "usageComplete": report.usage_complete,
        "missingRequestIds": list(report.missing_request_ids),
        "truncated": report.truncated,
    }


def format_source(usage: Mapping[str, Any] | None) -> str:
    """A one-word verdict on where the turn's numbers came from ("" when unknown)."""
    rows = _rows(usage)
    if not rows:
        return ""
    if missing_rows(usage):
        return "部分估算" if measured_rows(usage) else "全部估算"
    return "全部实测"


def rows_text(usage: Mapping[str, Any] | None, limit: int = DETAIL_LIMIT) -> Iterable[str]:
    """Alias kept explicit for callers that want the bounded list only."""
    return detail_lines(usage)[:limit]


# ---------------------------------------------------------------- 全对话累计（Task C）
#: 一条用量行最多点名几个角色 / 几个回合（详情有界：不把 64 条请求摊成一面墙）。
ROLE_DETAIL_LIMIT = 6
TURN_DETAIL_LIMIT = 5


@dataclass(frozen=True)
class TurnTotals:
    """一个回合的合计（只从这一回合的请求行加出来，**不推测**没报的格）。

    `cached` 是 ``None`` 而不是 0 的两种情况必须分开说：供应商一次都没报缓存（全部未知），
    还是只有一部分请求报了（部分未知）。所以另带两个计数：
    `cache_reported` / `cache_unreported`。
    """

    requests: int = 0
    input: int = 0
    output: int = 0
    cached: int | None = None
    cache_reported: int = 0
    cache_unreported: int = 0
    measured: int = 0
    missing: int = 0
    complete: bool = False
    truncated: bool = False
    # 子任务汇总只有 token 数，不能从它推断请求数和逐次缓存覆盖率。
    includes_summary: bool = False

    @property
    def estimated(self) -> bool:
        """有没有请求是**估算**填进来的（那一行就不是纯实测）。"""
        return self.missing > 0

    @property
    def cache_rate(self) -> float | None:
        """缓存命中率（缓存是输入的**子集**，分母就是输入，不再加一次）。

        只有"每一次请求都报了缓存"才算一个率；部分缺报时返回 ``None`` ——
        拿"报了的那几次"当全量，会把命中率算高（缺的那几次大概率是没命中）。
        """
        if self.cached is None or self.input <= 0 or self.cache_unreported:
            return None
        return self.cached / self.input


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def turn_totals(usage: Mapping[str, Any] | None) -> TurnTotals | None:
    """一个回合的 `usage` 块 → 合计；没有请求行就是 ``None``（不是 0 次）。"""
    rows = _rows(usage)
    if not rows:
        return None
    total_input = 0
    total_output = 0
    cached = 0
    reported = 0
    unreported = 0
    measured = 0
    missing = 0
    for row in rows:
        incoming = _int(row.get("inputTokens"))
        outgoing = _int(row.get("outputTokens"))
        if incoming is None or outgoing is None or min(incoming, outgoing) < 0:
            return None
        total_input += incoming
        total_output += outgoing
        if row.get("usageSource") == "provider_missing":
            missing += 1
        else:
            measured += 1
        value = row.get("cachedInputTokens")
        if _is_int(value):
            cached += value
            reported += 1
        else:
            unreported += 1
    return TurnTotals(
        requests=len(rows),
        input=total_input,
        output=total_output,
        # 部分缺报 ⇒ 合计缓存**未知**（None），同时留两个计数给措辞用。
        cached=cached if (reported and not unreported) else None,
        cache_reported=reported,
        cache_unreported=unreported,
        measured=measured,
        missing=missing,
        complete=bool(usage.get("usageComplete")) if isinstance(usage, Mapping) else False,
        truncated=bool(usage.get("truncated")) if isinstance(usage, Mapping) else False,
    )


def task_usage_line(main: TurnTotals | None, children: TurnTotals | None) -> tuple[str, bool]:
    """同一父回合的分项与是否可计入全对话合计。"""
    if children is None:
        return "子任务合计未提供", False
    child_tokens = children.input + children.output
    if main is None or not main.complete or main.truncated or main.estimated:
        return f"子任务合计 {compact_tokens(child_tokens)} tokens（主任务用量不完整）", False
    main_tokens = main.input + main.output
    return (f"主任务 {compact_tokens(main_tokens)} + 子任务 {compact_tokens(child_tokens)}"
            f" = 合计 {compact_tokens(main_tokens + child_tokens)} tokens"), True


def task_totals(usage) -> TurnTotals | None:
    if usage is None:
        return None
    return TurnTotals(input=usage.input_tokens, output=usage.output_tokens,
                      cached=usage.cached_input_tokens, complete=True, includes_summary=True)


def merge_totals(items: Iterable[TurnTotals | None]) -> TurnTotals:
    """把若干回合的合计加成一份（缓存仍然只在**全部**报了的时候才是数）。"""
    requests = total_input = total_output = cached = 0
    reported = unreported = measured = missing = 0
    complete = True
    truncated = False
    any_row = False
    includes_summary = False
    unknown_cache = False
    for item in items:
        if item is None:
            continue
        any_row = True
        includes_summary |= item.includes_summary
        unknown_cache |= item.cached is None and (item.includes_summary or item.requests > 0)
        requests += item.requests
        total_input += item.input
        total_output += item.output
        if item.cached is not None:
            cached += item.cached
        reported += item.cache_reported
        unreported += item.cache_unreported
        measured += item.measured
        missing += item.missing
        complete = complete and item.complete
        truncated = truncated or item.truncated
    return TurnTotals(
        requests=requests,
        input=total_input,
        output=total_output,
        cached=cached if (reported or includes_summary) and not unknown_cache else None,
        cache_reported=reported,
        cache_unreported=unreported,
        measured=measured,
        missing=missing,
        includes_summary=includes_summary,
        complete=bool(complete and any_row),
        truncated=truncated,
    )


# ---------------------------------------------------------------- 上下文占用的措辞（Task D）
#: 屏上 token 数字的**唯一一把尺**住在 `pet/token_scale.py`（引擎层的用户可见报错也要用它，
#: 不能为了一个数字让 `pet/chat/` 反过来 import 助手 UI）。这里只做再导出，调用点不改名。


def percent_text(ratio: float | None) -> str:
    """占用百分比（规范 §4.1 规则，与真值同一把尺）。

    * ``≥10%`` 取整（``10%`` / ``110%``）；
    * ``<10%`` 一位小数（``9.6%``）；
    * ``>0`` 且不足 ``0.05%`` 写「不足 1%」——一个四舍五入会变成 ``0.0%`` 的真读数；
    * 只有真 ``0`` 才写 ``0%``；比率未知（``None``）返回空串，不许填 0。
    """
    if ratio is None:
        return ""
    ratio = float(ratio)
    if ratio <= 0:
        return "0%"
    if ratio < 0.0005:
        return "不足 1%"
    percent = ratio * 100.0
    return f"{percent:.1f}%" if percent < 9.95 else f"{percent:.0f}%"


def assembly_used_text(used: int | None, window: int | None, *,
                       estimated: bool = False, partial: bool = False,
                       with_percent: bool = True) -> str:
    """「已用 12,345 / 128,000 · 9.6%」——分母未知时只说分子并说明算不出比例。

    估算那一档用「约」站在「已用」的位置（规范 §4.1 的第 2 段原文：`约 12,345 / 128,000`），
    缺段时数字前加「至少」（这是下界，不是整份）。``with_percent=False`` 给明细面板用：
    百分比已经在标题行说了一次，浮层里不重复第二遍（视觉复核第 3 项）。
    """
    if used is None:
        return ""
    number = ("至少 " if partial else "") + compact_tokens(used)
    # 下界比"约"更强：缺报时先说是下界（估算那一档在标题行与末行已经写过「估算」）。
    head_word = "已用 " if partial else ("约 " if estimated else "已用 ")
    if window:
        text = f"{head_word}{number} / {compact_tokens(window)}"
        return f"{text} · {percent_text(used / window)}" if with_percent else text
    return f"{head_word}{number}（还算不出比例）"


def composition_facts(*, system: int | None, tools: int | None, history: int | None,
                      tail: int | None, reserved: int | None,
                      remaining: int | None) -> list[tuple[str, str]]:
    """组成六行 ``(标签, 数值)``；缺报的格是「未报」/「未知」，**不是 0**。"""
    def part(value: int | None) -> str:
        return "未报" if value is None else compact_tokens(value)

    return [
        ("系统", part(system)),
        ("工具", part(tools)),
        ("历史", part(history)),
        ("动态尾", part(tail)),
        ("预留输出", part(reserved)),
        ("剩余", "未知" if remaining is None else compact_tokens(remaining)),
    ]


def _cache_phrase(totals: TurnTotals) -> str:
    """缓存那一格：一个数（全部报了）/ 部分未知（报了但不全）/ 未知（一次都没报）。

    绝不把"没报"打印成 0 —— 那是替供应商声明"缓存一次没命中"。
    """
    if totals.includes_summary:
        rate = totals.cache_rate
        return f"缓存 {rate:.0%}" if rate is not None else "缓存未知"
    if totals.cache_reported <= 0:
        return "缓存未知"
    if totals.cache_unreported:
        return f"缓存部分未知（{totals.cache_unreported}/{totals.requests} 次未报）"
    rate = totals.cache_rate
    return f"缓存 {rate:.0%}" if rate is not None else "缓存未知"


def conversation_line(*, totals: TurnTotals | None, turns: int,
                      coverage: tuple[int, int] | None = None,
                      roles_unknown: int = 0) -> str:
    """输入区下方那**一行**：``本对话 12,345 tokens · 缓存 62%``。

    * 没有数据 ⇒ ``""``（调用方据此把整行收起，不摆一个 0）；
    * 有估算 ⇒ 数字前加「约」，并说清几次没报文（那一格不是实测）；
    * 覆盖率 ``(known, total)`` 不全 ⇒ 附「覆盖 3/5 轮」；
    * 不出现金额、不出现"省了多少钱"。
    """
    if totals is None or totals.requests <= 0:
        return ""
    tokens = totals.input + totals.output
    prefix = "约 " if totals.estimated else ""
    parts = [f"本对话 {prefix}{compact_tokens(tokens)} tokens", _cache_phrase(totals)]
    if coverage is not None and coverage[1] > coverage[0]:
        parts.append(f"覆盖 {coverage[0]}/{coverage[1]} 轮")
    elif totals.missing:
        parts.append(f"含 {totals.missing} 次无报文（估算）")
    if roles_unknown:
        # 角色那一路读不到也是一格缺口：说在**这一行**（不展开也能看见），但不说是 0。
        parts.append(f"{roles_unknown} 个角色读不到（未提供）")
    return " · ".join(parts)


def conversation_detail(*, totals: TurnTotals | None,
                        turn_rows: Iterable[tuple[str, TurnTotals | None]] = (),
                        roles: Iterable[tuple[str, TurnTotals | None]] = (),
                        coverage: tuple[int, int] | None = None,
                        roles_unknown: int = 0,
                        window_partial: bool = False) -> str:
    """悬停/展开的详情：输入 / 输出 / 缓存 / 覆盖率 / 各角色 + 最近几轮（单轮只在这里）。

    每一段都是"有什么说什么"：读不到的格写"未知"，不填 0；角色读不出来就点名几次
    读不出来（``roles_unknown``），不假装这一轮没有角色。
    """
    lines: list[str] = []
    if totals is not None and totals.requests > 0:
        cache = _cache_phrase(totals)
        measured = ("" if totals.includes_summary else
                    f" · 实测 {totals.measured}/{totals.requests} 次")
        total = int(totals.input) + int(totals.output)
        # 2026-11-23 用户二次纠正：**所有上屏数字都用紧凑尺**，详情里也不再附完整整数。
        # 真实整数只活在内部账/原始证据（`usage.query` 的返回值、审计文件）里。
        lines.append(
            f"本对话：合计 {compact_tokens(total)} · "
            f"输入 {compact_tokens(totals.input)} · 输出 {compact_tokens(totals.output)} · "
            f"{cache}{measured}"
        )
        if totals.missing:
            lines.append(f"其中 {totals.missing} 次供应商没报文（估算，已标「约」）")
        if coverage is not None:
            lines.append(f"回合覆盖：{coverage[0]}/{coverage[1]} 轮有可用用量账")
        elif window_partial:
            lines.append("回合覆盖：只读到保留窗口内的回合")
        if totals.truncated:
            lines.append("明细被读取上界截断：上面是已返回的那部分")
    role_lines = []
    for name, item in roles:
        if item is None or (not item.includes_summary and item.requests <= 0):
            role_lines.append(f"· {name}：没有可用的用量账")
            continue
        role_lines.append(
            f"· {name}：输入 {compact_tokens(item.input)} · "
            f"输出 {compact_tokens(item.output)} · {_cache_phrase(item)}"
        )
        if len(role_lines) >= ROLE_DETAIL_LIMIT:
            break
    if role_lines:
        lines.append("角色：")
        lines.extend(role_lines)
    if roles_unknown:
        lines.append(f"另有 {roles_unknown} 个角色的用量读不到（未提供，不是 0）")
    recent = [(label, item) for label, item in turn_rows if item is not None]
    if recent:
        lines.append("最近几轮：")
        for label, item in recent[-TURN_DETAIL_LIMIT:]:
            lines.append(
                f"· {label}：输入 {compact_tokens(item.input)} · "
                f"输出 {compact_tokens(item.output)} · {_cache_phrase(item)}"
            )
    return "\n".join(lines)
