# -*- coding: utf-8 -*-
"""记忆 v2d 最小基准（B12）：固定场景库 + 探针 + A/B + 检索层指标。

**这不是"提升"营销表，而是给后续常量调选用的一个可复现秤。** 设计口径：

- **确定性**：场景库给固定的 ``now`` 与 ``days_ago``，条目 key 当 id，无随机数、
  无网络、无 LLM、无 Qt、**不写任何文件**。同一份数据跑两次，报告逐字节相同。
- **共享记忆库**：顶层 ``memories`` 是一个真实规模的库（二十来条），所有探针组
  都在同一个库里检索——只有这样，"寒暄撞上无关条目"这种 B1 要治的噪声才会真的
  发生（每个探针配一个小库时永远不会撞，指标会假性完美）。
- **判分靠探针**：每个探针声明 ``expect``（应该被注入的记忆 key，空 = 不该注入）。
  ``kind`` 三档：``ask`` 该召回；``chitchat`` 寒暄空转（含"带钩子词的寒暄"），
  注入任何东西都是噪声；``trap`` 钩子词只落在已归档条目里，或只有一个词的钩子。
- **指标**（检索层，不含生成质量）：
    - ``recall@k``：``ask`` 探针里期望记忆**至少一条**被注入的比例；
    - ``注入精度``：注入条目里属于 ``expect`` 的比例（只看 ``ask`` 探针）；
    - ``空转注入率``：``chitchat`` + ``trap`` 探针里仍然注入了东西的比例（越低越省）；
    - ``沉默率``：所有探针里没有任何注入的比例；
    - ``平均注入字符``：每轮注入体积（token 成本的代理量）。
- **A/B 只在基准里模拟**：``--arm gate`` 把 B1 诚实门当成**真实门**用——命中段被判
  "不可信"就整段沉默。产品里这道门只做影子记账（``recall`` 不读它的结论），
  这里算的是"如果启用会怎样"，正负两面都打印。

用法：
    python scripts/memory_bench_v2d.py                # 两臂对照 + 影子读数
    python scripts/memory_bench_v2d.py --sweep        # 常量敏感度（给 B1 调参用）
    python scripts/memory_bench_v2d.py --json         # 机器可读结果
    python scripts/memory_bench_v2d.py --arm current  # 附某臂逐探针明细

已知局限（别把它当结论用）：探针是我们自己出题、自己判分的二十来条短句；词法
BM25 在"同义改述"上必然失败（报告 §6 承认的天花板），所以 ``recall@k`` 反映的是
"词面能对上的那部分"，不是端到端对话质量。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pet.chat.memory_recall import (  # noqa: E402 - 脚本先插 sys.path 再导入
    GATE_COVERAGE_MIN,
    GATE_MARGIN_MIN,
    RECALL_TOP_K,
    RELATIVE_MIN_RATIO,
    _QUERY_KEYWORD_LIMIT,
    _corpus_stats,
    extract_keywords,
    honest_gate,
    is_archived,
    rank_entries,
    recall,
)

SCENARIOS_PATH = Path(__file__).with_name("memory_bench_v2d_scenarios.json")
ARMS = ("current", "gate")
#: 常量敏感度网格（``--sweep``）：覆盖率 × margin，够看趋势，不追求精细。
SWEEP_COVERAGE = (0.0, 0.2, 0.34, 0.5, 0.7)
SWEEP_MARGIN = (1.0, 1.2, 1.5)


@dataclass(frozen=True)
class Probe:
    """一条探针：用户真实会说出口的一句话 + 它该不该召回。"""

    scenario: str
    query: str
    kind: str
    expect: tuple[str, ...]


@dataclass
class Scenario:
    """一个探针组：共享记忆库（+ 可选追加）+ 若干探针。"""

    key: str
    title: str
    entries: list[dict[str, Any]]
    probes: list[Probe]


@dataclass
class ProbeOutcome:
    """一条探针在一臂下的结果（只用 key，不留正文，便于对比与落盘）。"""

    probe: Probe
    #: ``recall`` 本来会注入的 key（门的读数一律按它算，与臂无关）
    raw: tuple[str, ...] = ()
    #: 本臂**真正**注入的 key（``arm="gate"`` 时被门静音的就是空）
    injected: tuple[str, ...] = ()
    chars: int = 0
    gate_inject: bool = False
    gate_reason: str = ""
    gate_coverage: float = 0.0
    gate_margin: float = 0.0

    @property
    def silenced_by_gate(self) -> bool:
        """recall 本来要注入、但门判它不可信（与臂无关的读数）。"""
        return bool(self.raw) and not self.gate_inject

    @property
    def raw_was_hit(self) -> bool:
        return bool(set(self.raw) & set(self.probe.expect))

    @property
    def silent(self) -> bool:
        return not self.injected

    @property
    def noise(self) -> bool:
        return self.probe.kind != "ask" and bool(self.injected)

    def as_dict(self) -> dict[str, Any]:
        margin = self.gate_margin
        return {
            "scenario": self.probe.scenario,
            "kind": self.probe.kind,
            "query_chars": len(self.probe.query),
            "expect": list(self.probe.expect),
            "recall_injected": list(self.raw),
            "injected": list(self.injected),
            "chars": self.chars,
            "silent": self.silent,
            "noise": self.noise,
            "gate": {
                "inject": self.gate_inject,
                "reason": self.gate_reason,
                "coverage": round(self.gate_coverage, 4),
                "margin": round(margin, 4) if margin != float("inf") else None,
            },
        }


@dataclass
class ArmReport:
    """一臂的汇总指标（全部由 outcomes 现算，避免两处口径漂移）。"""

    arm: str
    outcomes: list[ProbeOutcome] = field(default_factory=list)

    def _of_kind(self, kind: str) -> list[ProbeOutcome]:
        return [row for row in self.outcomes if row.probe.kind == kind]

    @property
    def asks(self) -> list[ProbeOutcome]:
        return self._of_kind("ask")

    @property
    def noise_probes(self) -> list[ProbeOutcome]:
        return [row for row in self.outcomes if row.probe.kind != "ask"]

    def _hits(self) -> int:
        return sum(1 for row in self.asks
                   if set(row.injected) & set(row.probe.expect))

    def _injected(self) -> int:
        return sum(len(row.injected) for row in self.asks)

    def _correct(self) -> int:
        return sum(1 for row in self.asks for key in row.injected
                   if key in row.probe.expect)

    def _noise_injected(self) -> int:
        return sum(1 for row in self.noise_probes if row.noise)

    @property
    def recall_at_k(self) -> float:
        return self._hits() / len(self.asks) if self.asks else 0.0

    @property
    def precision(self) -> float:
        return self._correct() / self._injected() if self._injected() else 0.0

    @property
    def noise_rate(self) -> float:
        probes = self.noise_probes
        return self._noise_injected() / len(probes) if probes else 0.0

    @property
    def silence_rate(self) -> float:
        count = sum(1 for row in self.outcomes if row.silent)
        return count / len(self.outcomes) if self.outcomes else 0.0

    @property
    def avg_injected_chars(self) -> float:
        if not self.outcomes:
            return 0.0
        return sum(row.chars for row in self.outcomes) / len(self.outcomes)

    def as_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm,
            "probes": len(self.outcomes),
            "asks": len(self.asks),
            "recall_at_k": round(self.recall_at_k, 4),
            "precision": round(self.precision, 4),
            "noise_rate": round(self.noise_rate, 4),
            "silence_rate": round(self.silence_rate, 4),
            "avg_injected_chars": round(self.avg_injected_chars, 1),
            "gate_silenced_hits": sum(
                1 for row in self.asks if row.silenced_by_gate and row.raw_was_hit),
            "gate_silenced_noise": sum(
                1 for row in self.noise_probes if row.silenced_by_gate),
            "gate_silenced_misses": sum(
                1 for row in self.asks
                if row.silenced_by_gate and not row.raw_was_hit),
        }


# ---------------------------------------------------------------- 场景加载
def load_library(path: Path | str | None = None) -> dict[str, Any]:
    """读场景库 JSON（``version``/``now``/``scenarios``）；结构不对直接抛。"""
    raw = json.loads(Path(path or SCENARIOS_PATH).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("scenarios"), list):
        raise ValueError("场景库缺少 scenarios 列表")
    if not isinstance(raw.get("now"), str):
        raise ValueError("场景库缺少 now（基准需要一个固定参考时刻）")
    if not isinstance(raw.get("memories", []), list):
        raise ValueError("场景库的 memories 必须是列表")
    return raw


def library_now(library: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(library["now"]))


def _build_entries(memories: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """记忆声明 → 运行时条目（``days_ago`` 换成固定时间戳，key 当 id）。"""
    entries: list[dict[str, Any]] = []
    for memory in memories:
        stamp = (now - timedelta(days=float(memory.get("days_ago", 0)))).isoformat()
        entry = {
            "id": str(memory["key"]),
            "text": str(memory["text"]),
            "layer": str(memory.get("layer", "fact")),
            "source": str(memory.get("source", "auto")),
            "hits": int(memory.get("hits", 1)),
            "created_at": stamp,
            "updated_at": stamp,
        }
        if memory.get("archived"):
            entry["archived"] = True
        if memory.get("keywords"):
            entry["keywords"] = [str(word) for word in memory["keywords"]]
        entries.append(entry)
    return entries


def build_scenarios(library: dict[str, Any]) -> list[Scenario]:
    """场景库 → ``Scenario`` 列表（共享库 + 场景自带条目）。"""
    now = library_now(library)
    shared = _build_entries(library.get("memories", []), now)
    scenarios: list[Scenario] = []
    for item in library["scenarios"]:
        key = str(item["key"])
        entries = [*shared, *_build_entries(item.get("memories", []), now)]
        probes = [
            Probe(scenario=key, query=str(probe["query"]),
                  kind=str(probe.get("kind", "ask")),
                  expect=tuple(str(expected) for expected in probe.get("expect", ())))
            for probe in item.get("probes", [])
        ]
        scenarios.append(Scenario(key=key, title=str(item.get("title", key)),
                                  entries=entries, probes=probes))
    return scenarios


# ---------------------------------------------------------------- 单臂运行
def _entry_key(entry: dict[str, Any]) -> str:
    return str(entry.get("id", "") or "")


def _query_keywords(query: str) -> set[str]:
    """与 ``recall`` 同一口径的查询关键词（同一个上限，别让两处刻度不同）。"""
    return set(extract_keywords(query, limit=_QUERY_KEYWORD_LIMIT))


def run_probe(
    entries: list[dict[str, Any]],
    probe: Probe,
    now: datetime,
    *,
    arm: str = "current",
) -> ProbeOutcome:
    """跑一条探针：``recall`` 给真实注入结果，同一份 idf 上再算诚实门裁决。

    ``arm="gate"`` 时把裁决当真实门用（判不可信就整段沉默）；``current`` 只记录
    裁决、不改注入——这正是产品里的 shadow 口径。
    """
    result = recall(entries, probe.query, now=now, turn_index=2)
    injected = tuple(_entry_key(entry) for entry in result.entries)
    texts = {_entry_key(entry): str(entry.get("text", "")) for entry in entries}
    chars = sum(len(texts.get(key, "")) for key in injected)

    idf, avgdl = _corpus_stats(
        [entry for entry in entries if not is_archived(entry, now)])
    ranked = rank_entries(entries, probe.query, now=now, idf=idf, avgdl=avgdl)
    verdict = honest_gate(ranked, _query_keywords(probe.query), idf)

    silenced = arm == "gate" and not verdict.inject
    return ProbeOutcome(
        probe=probe, raw=injected,
        injected=() if silenced else injected,
        chars=0 if silenced else chars,
        gate_inject=verdict.inject, gate_reason=verdict.reason,
        gate_coverage=verdict.coverage, gate_margin=verdict.margin,
    )


def run_arm(scenarios: list[Scenario], now: datetime, *, arm: str = "current") -> ArmReport:
    """跑完整场景库并汇总。"""
    report = ArmReport(arm=arm)
    for scenario in scenarios:
        for probe in scenario.probes:
            report.outcomes.append(run_probe(scenario.entries, probe, now, arm=arm))
    return report


def sweep_gate(
    scenarios: list[Scenario],
    now: datetime,
    *,
    coverage_grid: tuple[float, ...] = SWEEP_COVERAGE,
    margin_grid: tuple[float, ...] = SWEEP_MARGIN,
) -> list[dict[str, Any]]:
    """常量敏感度：同一批探针在不同 (coverage_min, margin_min) 下会怎样。

    只做测量，不替谁做决定：每一行都同时给出"省下的噪声"和"误挡的召回"，调参的
    取舍必须看得见代价。``recall`` 只跑一次，网格里只重算裁决。
    """
    cache: list[tuple[Probe, tuple[str, ...], int, Any, set[str], dict[str, float]]] = []
    for scenario in scenarios:
        for probe in scenario.probes:
            result = recall(scenario.entries, probe.query, now=now, turn_index=2)
            injected = tuple(_entry_key(entry) for entry in result.entries)
            texts = {_entry_key(entry): str(entry.get("text", ""))
                     for entry in scenario.entries}
            chars = sum(len(texts.get(key, "")) for key in injected)
            idf, avgdl = _corpus_stats(
                [entry for entry in scenario.entries if not is_archived(entry, now)])
            ranked = rank_entries(scenario.entries, probe.query, now=now,
                                  idf=idf, avgdl=avgdl)
            cache.append((probe, injected, chars, ranked,
                          _query_keywords(probe.query), idf))

    rows: list[dict[str, Any]] = []
    for coverage_min in coverage_grid:
        for margin_min in margin_grid:
            outcomes: list[ProbeOutcome] = []
            for probe, injected, chars, ranked, keywords, idf in cache:
                verdict = honest_gate(ranked, keywords, idf,
                                      coverage_min=coverage_min,
                                      margin_min=margin_min)
                effective = injected if verdict.inject else ()
                outcomes.append(ProbeOutcome(
                    probe=probe, raw=injected, injected=effective,
                    chars=chars if effective else 0,
                    gate_inject=verdict.inject, gate_reason=verdict.reason,
                    gate_coverage=verdict.coverage, gate_margin=verdict.margin))
            report = ArmReport(arm="gate", outcomes=outcomes)
            summary = report.as_dict()
            summary["coverage_min"] = coverage_min
            summary["margin_min"] = margin_min
            rows.append(summary)
    return rows


def measure(library: dict[str, Any] | None = None) -> dict[str, Any]:
    """跑两臂并返回可 JSON 化的结果（``--json`` 与测试共用这一个入口）。"""
    data = library if library is not None else load_library()
    scenarios = build_scenarios(data)
    now = library_now(data)
    arms = {arm: run_arm(scenarios, now, arm=arm) for arm in ARMS}
    return {
        "now": data["now"],
        "scenarios": len(scenarios),
        "entries": len({_entry_key(entry)
                        for scenario in scenarios for entry in scenario.entries}),
        "probes": sum(len(scenario.probes) for scenario in scenarios),
        "kinds": {
            kind: sum(1 for scenario in scenarios for probe in scenario.probes
                      if probe.kind == kind)
            for kind in ("ask", "chitchat", "trap")
        },
        "constants": {
            "recall_top_k": RECALL_TOP_K,
            "relative_min_ratio": RELATIVE_MIN_RATIO,
            "gate_coverage_min": GATE_COVERAGE_MIN,
            "gate_margin_min": GATE_MARGIN_MIN,
        },
        "arms": {arm: report.as_dict() for arm, report in arms.items()},
        "details": {arm: [outcome.as_dict() for outcome in report.outcomes]
                    for arm, report in arms.items()},
    }


# ---------------------------------------------------------------- 报告
def render_report(result: dict[str, Any]) -> str:
    """人读的对照表（数值全部来自本次运行，不在这里加减任何美化系数）。"""
    constants = result["constants"]
    lines = [
        f"记忆 v2d 基准 · 探针组 {result['scenarios']} 个 / 记忆 {result['entries']} 条 / "
        f"探针 {result['probes']} 条（ask {result['kinds']['ask']} · "
        f"chitchat {result['kinds']['chitchat']} · trap {result['kinds']['trap']}）"
        f" · 参考时刻 {result['now']}",
        f"常量：top_k={constants['recall_top_k']} "
        f"相对门槛={constants['relative_min_ratio']} "
        f"门 coverage≥{constants['gate_coverage_min']} "
        f"margin≥{constants['gate_margin_min']}",
        "",
        "| 臂 | recall@k | 注入精度 | 空转注入率 | 沉默率 | 平均注入字符 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for arm in ARMS:
        row = result["arms"].get(arm)
        if not row:
            continue
        label = "现状（记忆开）" if arm == "current" else "假想（诚实门生效）"
        lines.append(
            f"| {label} | {row['recall_at_k']:.0%} | {row['precision']:.0%} | "
            f"{row['noise_rate']:.0%} | {row['silence_rate']:.0%} | "
            f"{row['avg_injected_chars']:.1f} |"
        )
    current = result["arms"]["current"]
    lines += [
        "",
        "诚实门的影子读数（现状臂，**不改变**真实注入）：",
        f"- 收益：挡掉 {current['gate_silenced_noise']} 条空转/钩子注入 + "
        f"{current['gate_silenced_misses']} 条错注入（错注入被静音不损召回）",
        f"- 代价：误挡 {current['gate_silenced_hits']} 条**本来命中**的召回",
        "逐探针明细见 --json 的 details（只有 key 与长度，不含记忆正文）。",
    ]
    return "\n".join(lines)


def render_sweep(rows: list[dict[str, Any]]) -> str:
    """常量敏感度表：省下的噪声与误挡的召回必须同时出现。"""
    lines = [
        "常量敏感度（同一个记忆库、同一批探针；只测不算）",
        "",
        "| coverage≥ | margin≥ | recall@k | 空转注入率 | 省下噪声 | 误挡命中 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            f"| {row['coverage_min']:.2f} | {row['margin_min']:.2f} | "
            f"{row['recall_at_k']:.0%} | {row['noise_rate']:.0%} | "
            f"{row['gate_silenced_noise'] + row['gate_silenced_misses']} | "
            f"{row['gate_silenced_hits']} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="记忆 v2d 最小基准（确定性，无网络/无 LLM）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--sweep", action="store_true", help="附诚实门常量敏感度表")
    parser.add_argument("--library", default=str(SCENARIOS_PATH), help="场景库路径")
    parser.add_argument("--arm", choices=ARMS, default=None,
                        help="附某一臂的逐探针明细")
    args = parser.parse_args(argv)

    try:
        data = load_library(args.library)
    except (OSError, ValueError) as exc:
        # 场景库读不到/结构不对：给一句人话 + 非零退出，不甩一屏 traceback
        print(f"读不了场景库 {args.library}：{exc}", file=sys.stderr)
        return 2
    result = measure(data)
    if args.json:
        payload: dict[str, Any] = dict(result)
        if args.sweep:
            payload["sweep"] = sweep_gate(build_scenarios(data), library_now(data))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(render_report(result))
    if args.sweep:
        print()
        print(render_sweep(sweep_gate(build_scenarios(data), library_now(data))))
    if args.arm:
        print()
        for row in result["details"][args.arm]:
            print(f"{row['kind']:<9} expect={row['expect']} injected={row['injected']} "
                  f"chars={row['chars']} gate={row['gate']['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
