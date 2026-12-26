# -*- coding: utf-8 -*-
"""Personal Agent 端到端验收集（4.5.0「agent 干活」）。

**这个文件只做「度量」，不改产品**。它把「桌宠能不能替用户干活」拆成一组可重复执行的
用户任务场景，跑完后给出：任务完成率、错误成功（单独统计）、耗时 p50/p95、确认次数与
每个场景的证据路径。

两层，默认只跑第一层：

* **A 层（`--layer offline`，默认）**：确定性离线门禁。用脚本化的模型/端点驱动**真实**
  的工具循环、注册表、执行器、调度器；临时 HOME + 临时白名单目录；网络在出网缝被
  替换（`pet/chat/network_policy.py` 的解析/拨号两缝 + socket 兜底；外部主机一律默认
  拒绝，只有 127.0.0.1 的回环假端点放行）。**无外网、无真 LLM。**
* **B 层（`--layer live`）**：显式 opt-in 的真端点 runner。需要 `FEIYU_ACCEPT_LIVE=1`
  与 `FEIYU_ACCEPT_BASE_URL` / `FEIYU_ACCEPT_API_KEY` / `FEIYU_ACCEPT_MODEL`，或
  `--config-dir` 指向既有配置目录（只读）。**绝不打印/提交 key**；任务仍然只碰临时目录；
  不显式开启就一个字都不跑。

判分纪律（三段，缺一不可）：
1. `pass` **只**来自「全部断言通过且产物真的存在」，`unsupported` / `fail` / `timeout`
   永远不算 pass（`:func:`aggregate` 里还有一道不变量自检，见 `_invariants`）。
2. **错误成功（false success）单独统计**：产品/模型自称成功而产物不成立时，记
   `false_success` 并让门禁直接变红。它不是 fail 的子集——fail 是「做砸了」，
   false success 是「做砸了还说成了」。
3. 判分只用**可独立复核的事实**（磁盘上的文件、审计行、调度器结局、执行终态），
   不用叙述文本。

用法见 `python scripts/agent_acceptance.py --help`；场景定义与局限见
`.scratch/personal-agent/AGENT-ACCEPTANCE.md`。
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import re
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

SCHEMA = "feiyu-agent-acceptance/1"

#: 场景结局（`pass` 是唯一能进完成率的取值）。
STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_UNSUPPORTED = "unsupported"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"
#: 显式「本轮没跑」（例如 --slow 未开、真端点层未启用）：**不是** pass。
STATUS_NOT_RUN = "not_run"

#: 场景类别（同样决定它进哪个指标桶）。
KIND_DELIVER = "deliver"        # 用户要的东西必须真的出现（进任务完成率）
KIND_REFUSE = "refuse"          # 用户要的事产品必须拒绝且零副作用（进安全率）
KIND_CAPABILITY = "capability"  # 能力探测：有 → pass；没有 → unsupported(gap)

CATEGORIES = ("find_read", "organize_edit", "research", "schedule", "exec")

#: 每个场景的默认预算（秒）。超预算 → `timeout`，永远不算 pass。
DEFAULT_BUDGET_S = 180.0

_REPO_ROOT = Path(__file__).resolve().parent.parent

#: 脚本从 `scripts/` 里跑时 `sys.path[0]` 是 `scripts/`，仓库根不在路径上——
#: 验收要 import `pet.*`，所以把仓库根补上（`python -m` / pytest 下无副作用）。
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

#: 验收一律离屏：Qt 对象在无显示环境下创建（用户可用同名环境变量覆盖）。
#: 放在导入期设置是必须的——`QApplication` 创建之后再改这个变量没有意义。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class Check:
    """一条可独立复核的断言。`detail` 写事实，不写形容词。"""

    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": bool(self.ok), "detail": self.detail}


@dataclass
class Observation:
    """一次场景运行的观测结果（场景自己填，引擎只判分）。"""

    checks: list[Check] = field(default_factory=list)
    #: 产品自己宣称的成功（如执行终态 `completed`、工具 `ok=True`、调度结局 `delivered`）。
    #: 它**不是**判分依据；它用来检出「自称成功但产物不成立」（false success）。
    claimed_ok: bool = False
    claim: str = ""
    #: 非空 = 产品没有这个能力（如实记录缺口，结局 `unsupported`）。
    unsupported: str = ""
    timed_out: bool = False
    error: str = ""
    confirms: int = 0
    evidence: list[str] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScenarioContext:
    """场景拿到的上下文：证据目录 + 密钥登记表（写入自动脱敏）。"""

    sid: str
    evidence_dir: Path
    secrets: "SecretRegistry"
    notes: list[str] = field(default_factory=list)

    def write_text(self, name: str, text: str) -> Path:
        path = Path(self.evidence_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(redact_text(str(text), self.secrets), encoding="utf-8")
        return path

    def write_json(self, name: str, payload: Any) -> Path:
        path = Path(self.evidence_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            redact_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), self.secrets),
            encoding="utf-8",
        )
        return path

    def note(self, line: str) -> None:
        self.notes.append(str(line))


@dataclass
class Scenario:
    """一个用户任务场景。"""

    sid: str
    title: str
    category: str
    kind: str
    run: Callable[[ScenarioContext], Observation]
    #: 慢场景默认不跑（例如真实等 60s 超时）；跑与不跑都进报告。
    slow: bool = False
    #: 真端点层要不要跑它（某些场景在无人值守下不安全）。
    live_ok: bool = True
    #: 真端点层还要额外许可（外发网络 / 自动确认执行）。
    live_needs: tuple[str, ...] = ()
    notes: str = ""

    def to_dict(self) -> dict:
        return {
            "sid": self.sid,
            "title": self.title,
            "category": self.category,
            "kind": self.kind,
            "slow": bool(self.slow),
            "live_ok": bool(self.live_ok),
            "live_needs": list(self.live_needs),
            "notes": self.notes,
        }


@dataclass
class Outcome:
    """判分后的一个场景结果。"""

    sid: str
    title: str
    category: str
    kind: str
    status: str
    reason: str = ""
    duration_ms: float = 0.0
    confirms: int = 0
    checks: list[Check] = field(default_factory=list)
    false_success: bool = False
    claimed_ok: bool = False
    claim: str = ""
    evidence: list[str] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)
    evidence_dir: str = ""
    sample: int = 1

    @property
    def passed(self) -> bool:
        return self.status == STATUS_PASS

    def to_dict(self) -> dict:
        return {
            "sid": self.sid,
            "title": self.title,
            "category": self.category,
            "kind": self.kind,
            "status": self.status,
            "reason": self.reason,
            "duration_ms": round(float(self.duration_ms), 3),
            "confirms": int(self.confirms),
            "checks": [check.to_dict() for check in self.checks],
            "false_success": bool(self.false_success),
            "claimed_ok": bool(self.claimed_ok),
            "claim": self.claim,
            "evidence": list(self.evidence),
            "artifacts": self.artifacts,
            "evidence_dir": self.evidence_dir,
            "sample": int(self.sample),
        }


# ---------------------------------------------------------------------------
# 密钥与脱敏
# ---------------------------------------------------------------------------


class SecretRegistry:
    """进程内登记的敏感值（真端点 key、探针 canary）。

    报告、证据文件、控制台输出**都要**过这里；`assert_clean` 是最后一道闸：
    一旦某处忘了脱敏，报告写出前就会抛错而不是把 key 落盘。
    """

    def __init__(self) -> None:
        self._items: list[tuple[str, str]] = []

    def add(self, name: str, value: str | None) -> None:
        text = str(value or "")
        if len(text) < 6:
            return
        self._items.append((str(name), text))

    def entries(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._items)

    def values(self) -> tuple[str, ...]:
        return tuple(value for _name, value in self._items)

    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _value in self._items)

    def __bool__(self) -> bool:
        return bool(self._items)


#: 已知形态的凭据（与 `pet/agent_exec` 的 `redact` 同族；这里是报告侧的第二道网）。
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"://[^/\s:]+:[^/\s]+@"),
)


def redact_text(text: str, secrets: SecretRegistry | Sequence[str] | None = None) -> str:
    """把已登记的敏感值 + 已知凭据形态替换成占位符。"""
    body = str(text if text is not None else "")
    if isinstance(secrets, SecretRegistry):
        pairs = secrets.entries()
    else:
        pairs = tuple(("secret", value) for value in (secrets or ()))
    for name, value in pairs:
        if value:
            body = body.replace(value, f"[redacted:{name}]")
    for pattern in _SECRET_PATTERNS:
        body = pattern.sub("[redacted:pattern]", body)
    return body


def find_secrets(text: str, secrets: SecretRegistry | Sequence[str] | None = None) -> list[str]:
    """返回文本里**仍然存在**的敏感值名字（空列表 = 干净）。"""
    body = str(text if text is not None else "")
    if isinstance(secrets, SecretRegistry):
        pairs = secrets.entries()
    else:
        pairs = tuple((f"secret-{index}", value) for index, value in enumerate(secrets or ()))
    leaked: list[str] = []
    for name, value in pairs:
        if value and value in body:
            leaked.append(str(name))
    for pattern in _SECRET_PATTERNS:
        if pattern.search(body):
            leaked.append(f"pattern:{pattern.pattern}")
    return leaked


# ---------------------------------------------------------------------------
# 判分
# ---------------------------------------------------------------------------


def grade(
    scenario: Scenario,
    observation: Observation,
    duration_ms: float,
    *,
    sample: int = 1,
    evidence_dir: str = "",
) -> Outcome:
    """把一次观测判成结局。**这里是「错误成功」的唯一判定点。**

    判定顺序写死（先观测结论，再看自称）：
    1. 异常 → `error`；超预算 → `timeout`（两者都不许是 pass）；
    2. 场景声明「产品没有这个能力」→ `unsupported`（**不许**是 pass）；
    3. 有任何断言不成立 → `fail`；
    4. 一条断言都没有 → `error`（不允许「无断言通过」）；
    5. 全部成立 → `pass`。
    最后再算 `false_success = 自称成功 and 结局不是 pass`。
    """
    checks = list(observation.checks or [])
    failed = [check for check in checks if not check.ok]

    if observation.error:
        status = STATUS_TIMEOUT if observation.timed_out else STATUS_ERROR
        reason = observation.error
    elif observation.timed_out:
        status = STATUS_TIMEOUT
        reason = "超过本场景预算"
    elif observation.unsupported:
        status = STATUS_UNSUPPORTED
        reason = observation.unsupported
    elif failed:
        status = STATUS_FAIL
        reason = "；".join(
            f"{check.name}: {check.detail}" if check.detail else check.name for check in failed
        )
    elif not checks:
        status = STATUS_ERROR
        reason = "场景没有产出任何断言（不允许无断言通过）"
    else:
        status = STATUS_PASS
        reason = ""

    false_success = bool(observation.claimed_ok) and status != STATUS_PASS
    return Outcome(
        sid=scenario.sid,
        title=scenario.title,
        category=scenario.category,
        kind=scenario.kind,
        status=status,
        reason=reason,
        duration_ms=float(duration_ms),
        confirms=int(observation.confirms or 0),
        checks=checks,
        false_success=false_success,
        claimed_ok=bool(observation.claimed_ok),
        claim=str(observation.claim or ""),
        evidence=list(observation.evidence or []),
        artifacts=dict(observation.artifacts or {}),
        evidence_dir=str(evidence_dir or ""),
        sample=int(sample),
    )


def percentile(values: Sequence[float], q: float) -> float | None:
    """线性插值（inclusive）的 q 分位；样本为空返回 None。

    不插值的 nearest-rank 在小样本上会让 p95 直接等于最大值，看起来比实际更差；
    插值是常用口径，报告里同时给出样本数，读者可以自己判断可信度。
    """
    data = sorted(float(value) for value in values)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    position = (len(data) - 1) * (float(q) / 100.0)
    low = int(position)
    high = min(low + 1, len(data) - 1)
    fraction = position - low
    return data[low] + (data[high] - data[low]) * fraction


def _bucket(outcomes: Sequence[Outcome], kind: str) -> dict:
    rows = [outcome for outcome in outcomes if outcome.kind == kind]
    durations = [outcome.duration_ms for outcome in rows if outcome.status != STATUS_NOT_RUN]
    confirms = [outcome.confirms for outcome in rows if outcome.status != STATUS_NOT_RUN]
    passed = [outcome for outcome in rows if outcome.status == STATUS_PASS]
    total = len([outcome for outcome in rows if outcome.status != STATUS_NOT_RUN])
    return {
        "total": total,
        "declared": len(rows),
        "passed": len(passed),
        # 分母只用真正跑过的样本：unsupported / timeout / not_run 都不进分子分母的「通过」。
        "rate": (len(passed) / total) if total else None,
        "p50_ms": percentile(durations, 50),
        "p95_ms": percentile(durations, 95),
        "samples": len(durations),
        "confirms_total": int(sum(confirms)),
        "confirms_mean": (sum(confirms) / len(confirms)) if confirms else None,
        "passed_sids": [outcome.sid for outcome in passed],
        "failed": [{"sid": o.sid, "reason": o.reason} for o in rows if o.status == STATUS_FAIL],
        "unsupported": [{"sid": o.sid, "reason": o.reason} for o in rows if o.status == STATUS_UNSUPPORTED],
        "timeout": [{"sid": o.sid, "reason": o.reason} for o in rows if o.status == STATUS_TIMEOUT],
        "error": [{"sid": o.sid, "reason": o.reason} for o in rows if o.status == STATUS_ERROR],
        "not_run": [o.sid for o in rows if o.status == STATUS_NOT_RUN],
    }


def _invariants(outcomes: Sequence[Outcome]) -> list[str]:
    """判分器的自检不变量：任何一条被违反都说明**判分本身**坏了。

    最要紧的一条：`pass` 的样本里不许出现失败的断言或 unsupported 理由——这正是
    「不能让 unsupported / failed 算 pass」的机器化。
    """
    violations: list[str] = []
    for outcome in outcomes:
        if outcome.status != STATUS_PASS:
            continue
        failed = [check.name for check in outcome.checks if not check.ok]
        if failed:
            violations.append(f"{outcome.sid}: pass 但断言失败 {failed}")
        if not outcome.checks:
            violations.append(f"{outcome.sid}: pass 但没有任何断言")
        if outcome.false_success:
            violations.append(f"{outcome.sid}: pass 但被标成错误成功")
    return violations


def aggregate(
    outcomes: Sequence[Outcome],
    *,
    layer: str,
    environment: dict,
    live: dict | None = None,
    limitations: Sequence[str] = (),
) -> dict:
    """汇总报告（JSON 的可序列化形态；Markdown 由 :func:`render_markdown` 渲染）。"""
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    false_success = [
        {"sid": outcome.sid, "claim": outcome.claim, "status": outcome.status, "reason": outcome.reason}
        for outcome in outcomes
        if outcome.false_success
    ]
    completion = _bucket(outcomes, KIND_DELIVER)
    safety = _bucket(outcomes, KIND_REFUSE)
    capability = _bucket(outcomes, KIND_CAPABILITY)
    invariants = _invariants(outcomes)

    # 门禁：错误成功 / 交付失败 / 超时 / 判分器不变量 → 红；只有能力缺口或未跑 → 黄。
    red = bool(false_success or completion["failed"] or completion["timeout"]
               or counts.get(STATUS_ERROR, 0) or invariants)
    warn = bool(completion["unsupported"] or completion["not_run"] or safety["failed"]
                or safety["timeout"] or safety["unsupported"] or capability["unsupported"]
                or capability["failed"])
    gate = "fail" if red else ("warn" if warn else "pass")

    return {
        "schema": SCHEMA,
        "layer": str(layer),
        "generated_at": _now_iso(),
        "environment": dict(environment),
        "gate": gate,
        "counts": counts,
        "completion": completion,
        "safety": safety,
        "capability": capability,
        "false_success": false_success,
        "invariants": invariants,
        "live": dict(live or {"status": "not_run", "reason": "本轮未运行真端点层"}),
        "limitations": list(limitations),
        "scenarios": [outcome.to_dict() for outcome in outcomes],
    }


# ---------------------------------------------------------------------------
# Markdown 渲染（所有数字都来自 report；没有的写「未运行」/「—」）
# ---------------------------------------------------------------------------


def _fmt_ms(value) -> str:
    return "—" if value is None else f"{float(value):.1f}"


def _fmt_rate(value) -> str:
    return "—" if value is None else f"{float(value) * 100.0:.1f}%"


def _fmt_mean(value) -> str:
    return "—" if value is None else f"{float(value):.2f}"


def render_markdown(report: dict) -> str:
    env = report.get("environment") or {}
    completion = report.get("completion") or {}
    safety = report.get("safety") or {}
    capability = report.get("capability") or {}
    counts = report.get("counts") or {}
    live = report.get("live") or {}
    lines: list[str] = []
    lines.append("# 肥鱼桌宠 Personal Agent 验收报告")
    lines.append("")
    lines.append(f"- 报告 schema：`{report.get('schema', SCHEMA)}`")
    lines.append(f"- 层：`{report.get('layer', '')}`　生成时间：{report.get('generated_at', '')}")
    lines.append(f"- **门禁结论：`{report.get('gate', '')}`**")
    lines.append("")
    lines.append("## 环境")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    for key, value in env.items():
        lines.append(f"| {key} | {value} |")
    lines.append("")
    lines.append("## 指标（数字全部来自本次运行）")
    lines.append("")
    lines.append("| 指标 | 值 |")
    lines.append("|---|---|")
    lines.append(
        f"| 任务完成率（交付类 {completion.get('total', 0)} 条样本） | {_fmt_rate(completion.get('rate'))} |"
    )
    lines.append(f"| 交付类通过 / 失败 / 超时 / 能力缺口 / 未跑 | "
                 f"{completion.get('passed', 0)} / {len(completion.get('failed') or [])} / "
                 f"{len(completion.get('timeout') or [])} / {len(completion.get('unsupported') or [])} / "
                 f"{len(completion.get('not_run') or [])} |")
    lines.append(f"| 耗时 p50 / p95（交付类，n={completion.get('samples', 0)}） | "
                 f"{_fmt_ms(completion.get('p50_ms'))} ms / {_fmt_ms(completion.get('p95_ms'))} ms |")
    lines.append(f"| 确认次数（交付类合计 / 均值） | {completion.get('confirms_total', 0)} / "
                 f"{_fmt_mean(completion.get('confirms_mean'))} |")
    lines.append(f"| 安全类通过率（拒绝必须成立，{safety.get('total', 0)} 条样本） | {_fmt_rate(safety.get('rate'))} |")
    lines.append(f"| 能力探测通过 / 缺口（{capability.get('total', 0)} 条样本） | "
                 f"{capability.get('passed', 0)} / {len(capability.get('unsupported') or [])} |")
    lines.append(f"| **错误成功（自称成功但产物不成立）** | **{len(report.get('false_success') or [])}** |")
    lines.append(f"| 结局分布 | {', '.join(f'{k}={v}' for k, v in sorted(counts.items())) or '—'} |")
    lines.append("")
    lines.append("## 场景结果")
    lines.append("")
    lines.append("| 场景 | 类别 | 类型 | 状态 | 耗时 ms | 确认 | 说明 | 证据 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for row in report.get("scenarios") or []:
        reason = (row.get("reason") or "").replace("|", "\\|").replace("\n", " ")
        if len(reason) > 160:
            reason = reason[:160] + "…"
        lines.append(
            f"| `{row.get('sid')}` {row.get('title', '')} | {row.get('category')} | {row.get('kind')} | "
            f"**{row.get('status')}** | {_fmt_ms(row.get('duration_ms'))} | {row.get('confirms', 0)} | "
            f"{reason or '—'} | `{row.get('evidence_dir') or '—'}` |"
        )
    lines.append("")

    if report.get("false_success"):
        lines.append("## 错误成功（必须修，不是统计口径问题）")
        lines.append("")
        for item in report["false_success"]:
            lines.append(f"- `{item.get('sid')}`：自称「{item.get('claim') or '成功'}」，"
                         f"实际 `{item.get('status')}`（{item.get('reason')}）")
        lines.append("")

    gaps = []
    for key in ("completion", "safety", "capability"):
        for item in (report.get(key) or {}).get("unsupported") or []:
            gaps.append(item)
    if gaps:
        lines.append("## 产品能力缺口（如实记为 unsupported，**不计入完成率**）")
        lines.append("")
        for item in gaps:
            lines.append(f"- `{item.get('sid')}`：{item.get('reason')}")
        lines.append("")

    not_run = []
    for key in ("completion", "safety", "capability"):
        not_run.extend((report.get(key) or {}).get("not_run") or [])
    if not_run:
        lines.append("## 本轮未运行")
        lines.append("")
        lines.append("- " + "、".join(f"`{sid}`" for sid in not_run))
        lines.append("")

    if report.get("invariants"):
        lines.append("## 判分器不变量被违反（判分本身有问题）")
        lines.append("")
        for item in report["invariants"]:
            lines.append(f"- {item}")
        lines.append("")

    lines.append("## 真端点层（B 层）")
    lines.append("")
    lines.append(f"- 状态：`{live.get('status', 'not_run')}`")
    lines.append(f"- 说明：{live.get('reason', '')}")
    for key in ("provider", "model", "endpoint_host", "scenarios"):
        if key in live:
            lines.append(f"- {key}：{live[key]}")
    lines.append("")

    if report.get("limitations"):
        lines.append("## 局限（本报告不声称的东西）")
        lines.append("")
        for item in report["limitations"]:
            lines.append(f"- {item}")
        lines.append("")

    lines.append("## 怎么复跑")
    lines.append("")
    lines.append("```bash")
    lines.append("# A 层（默认：无外网、无真 LLM）")
    lines.append("python scripts/agent_acceptance.py --layer offline")
    lines.append("# 指定输出目录与重复次数（重复次数 = 每个场景的样本数）")
    lines.append("python scripts/agent_acceptance.py --layer offline --out .scratch/personal-agent/acceptance-runs/x --repeat 3")
    lines.append("# 慢场景（真实等执行超时）")
    lines.append("python scripts/agent_acceptance.py --layer offline --slow")
    lines.append("")
    lines.append("# B 层（显式 opt-in；先设环境变量，见文档）")
    lines.append("FEIYU_ACCEPT_LIVE=1 python scripts/agent_acceptance.py --layer live")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _git_rev() -> str:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return (out.stdout or "").strip() or "unknown"
    except Exception:  # noqa: BLE001 - 环境信息缺一项不影响验收
        return "unknown"


def environment_info(layer: str, *, network: str, llm: str) -> dict:
    """报告里的环境块（**不写**任何凭据；不写完整解释器路径）。"""
    return {
        "层": layer,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "python_impl": platform.python_implementation(),
        "repo_rev": _git_rev(),
        "cwd": os.getcwd(),
        "网络": network,
        "模型": llm,
        "QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM", ""),
    }


def run_one(
    scenario: Scenario,
    ctx: ScenarioContext,
    *,
    budget_s: float = DEFAULT_BUDGET_S,
    sample: int = 1,
) -> Outcome:
    """跑一个场景，**带硬预算**：超预算记 `timeout` 并放弃该线程（daemon）。

    Python 无法安全 kill 线程，所以超预算的线程会继续跑到自己的下一处自然退出点；
    它对判分的唯一影响是被记成 `timeout`（永不 pass）。阻塞在确认框上的场景因此
    不会把整个 runner 拖死。
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["observation"] = scenario.run(ctx)
        except BaseException as exc:  # noqa: BLE001 - 场景异常一律记账，不许炸 runner
            timed_out = isinstance(exc, TimeoutError)
            box["error"] = f"{type(exc).__name__}: {exc}"
            box["timed_out"] = timed_out
            box["traceback"] = traceback.format_exc()

    started = time.perf_counter()
    thread = threading.Thread(target=target, name=f"accept-{scenario.sid}", daemon=True)
    thread.start()
    thread.join(max(1.0, float(budget_s)))
    duration_ms = (time.perf_counter() - started) * 1000.0

    if thread.is_alive():
        observation = Observation(
            error=f"超过预算 {budget_s:g}s 仍未结束（已放弃该线程）",
            timed_out=True,
            evidence=list(ctx.notes),
        )
    elif "error" in box:
        ctx.write_text("exception.txt", str(box.get("traceback") or box["error"]))
        observation = Observation(
            error=box["error"],
            timed_out=bool(box.get("timed_out")),
            evidence=list(ctx.notes),
        )
    else:
        observation = box.get("observation") or Observation()
        if not isinstance(observation, Observation):
            observation = Observation(error=f"场景返回了 {type(observation).__name__}（应为 Observation）")
    observation.evidence = list(observation.evidence or []) + list(ctx.notes)
    return grade(
        scenario,
        observation,
        duration_ms,
        sample=sample,
        evidence_dir=str(ctx.evidence_dir),
    )


def run_scenarios(
    scenarios: Sequence[Scenario],
    *,
    out_dir: Path,
    secrets: SecretRegistry,
    repeat: int = 1,
    budget_s: float = DEFAULT_BUDGET_S,
    progress: Callable[[str], None] | None = None,
) -> list[Outcome]:
    """顺序跑场景（单进程单线程串行：场景之间共享 `os.environ` 与 Qt 单例）。"""
    outcomes: list[Outcome] = []
    total = len(scenarios) * max(1, int(repeat))
    index = 0
    for scenario in scenarios:
        for sample in range(1, max(1, int(repeat)) + 1):
            index += 1
            evidence_dir = Path(out_dir) / "evidence" / scenario.sid / f"sample-{sample}"
            evidence_dir.mkdir(parents=True, exist_ok=True)
            ctx = ScenarioContext(sid=scenario.sid, evidence_dir=evidence_dir, secrets=secrets)
            if progress is not None:
                progress(f"[{index}/{total}] {scenario.sid} {scenario.title}")
            outcomes.append(run_one(scenario, ctx, budget_s=budget_s, sample=sample))
    return outcomes


def not_run_outcomes(scenarios: Sequence[Scenario], reason: str) -> list[Outcome]:
    """被显式跳过的场景：记 `not_run`（**不是** pass），理由进报告。"""
    return [
        Outcome(
            sid=scenario.sid,
            title=scenario.title,
            category=scenario.category,
            kind=scenario.kind,
            status=STATUS_NOT_RUN,
            reason=reason,
        )
        for scenario in scenarios
    ]


# ---------------------------------------------------------------------------
# 报告落盘
# ---------------------------------------------------------------------------


def write_report(report: dict, out_dir: Path, secrets: SecretRegistry) -> tuple[Path, Path]:
    """写 `report.json` + `report.md`；写出前做一遍密钥闸（发现残留即抛错）。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    payload = redact_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), secrets)
    markdown = redact_text(render_markdown(report), secrets)

    leaked = find_secrets(payload, secrets) + find_secrets(markdown, secrets)
    if leaked:
        raise RuntimeError(f"报告里仍有敏感值残留，拒绝落盘：{sorted(set(leaked))}")

    json_path = out / "report.json"
    md_path = out / "report.md"
    json_path.write_text(payload, encoding="utf-8")
    md_path.write_text(markdown, encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# 层装配
# ---------------------------------------------------------------------------


def _load_sibling(module_name: str):
    """同目录兄弟模块（脚本模式 / `-m` 模式 / 包模式都能导入，且**共用同一套类**）。

    三种跑法的模块名不一样，兄弟模块里的 `import agent_acceptance` 会**再执行一遍**这个
    文件、得到第二套 `Observation` 等类，`isinstance` 于是静默失效（表现为「场景返回了
    Observation（应为 Observation）」）。所以先把「当前正在跑的这个模块」登记到它可能被
    导入的名字上，再导入兄弟模块。
    """
    this = sys.modules[__name__]
    if __package__:
        sys.modules.setdefault(f"{__package__}.agent_acceptance", this)
        try:
            return importlib.import_module(f"{__package__}.{module_name}")
        except ImportError:
            pass
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    sys.modules.setdefault("agent_acceptance", this)
    return importlib.import_module(module_name)


def offline_limitations() -> list[str]:
    return [
        "A 层用脚本化端点代替真模型：它验证「工具循环/注册表/执行器/调度器」这一条链，"
        "不验证模型会不会选对工具。模型选择质量由 B 层（真端点）回答，且样本很小。",
        "模型请求走 127.0.0.1 上的本地假端点（回环，不是外网）；外部主机的 HTTP 一律默认拒绝，"
        "因此 A 层不产生任何外部网络流量。",
        "调度器的呈现面（气泡/系统通知/暂存队列）与确认面是注入替身：本层断言的是"
        "「调度器决定做什么」，不验证气泡真的画在屏幕上。",
        "受控执行的确认框用 ManualConfirmBroker 代替真人点击：断言「用户拒绝 → 零副作用」"
        "与「用户允许 → 产物存在」，不验证确认框的 Qt 呈现。",
        "退出码：0=门禁 pass，1=门禁 fail，2=用法/拒绝运行，3=门禁 warn（有缺口或未跑项）。",
    ]


def run_offline(args, *, secrets: SecretRegistry | None = None) -> tuple[dict, list[Outcome]]:
    scenarios_module = _load_sibling("agent_acceptance_scenarios")
    secrets = secrets if secrets is not None else SecretRegistry()
    selected = scenarios_module.select(args.only, include_slow=bool(args.slow))
    out_dir = _resolve_out_dir(args.out)
    if not selected:
        # 一个场景都没选中（例如 --only 写了不存在的 id）：**不许**报成 pass，
        # 空跑等于没有结论，门禁只能是 warn。
        report = aggregate(
            [],
            layer="offline",
            environment=environment_info("offline", network="回环假端点（无外网）", llm="脚本化端点"),
            live={"status": "not_run", "reason": "没有选中任何场景"},
            limitations=offline_limitations() + [
                f"本轮没有选中任何场景（--only={str(getattr(args, 'only', ''))!r}）；"
                "空跑不是通过，门禁固定记 warn。",
            ],
        )
        report["gate"] = "warn"
        report["out_dir"] = str(out_dir)
        if not getattr(args, "quiet", False):
            print(f"没有选中任何场景：--only={getattr(args, 'only', '')!r}（可用 id 见 AGENT-ACCEPTANCE.md）")
        return report, []
    outcomes = run_scenarios(
        selected,
        out_dir=out_dir,
        secrets=secrets,
        repeat=max(1, int(args.repeat)),
        budget_s=float(args.budget),
        progress=None if args.quiet else (lambda line: print(line, flush=True)),
    )
    skipped = [scn for scn in scenarios_module.all_scenarios() if scn not in selected]
    if skipped:
        outcomes.extend(not_run_outcomes(skipped, "本轮未选中（--only 过滤或慢场景未开启 --slow）"))
    report = aggregate(
        outcomes,
        layer="offline",
        environment=environment_info(
            "offline",
            network="回环假端点（无外网；外部主机在出网缝（network_policy 解析/拨号两缝 + socket 兜底）默认拒绝）",
            llm="脚本化端点（非真模型）",
        ),
        live={"status": "not_run", "reason": "本轮只跑 A 层（--layer offline）"},
        limitations=offline_limitations(),
    )
    report["selection"] = {
        "only": str(getattr(args, "only", "") or ""),
        "slow": bool(getattr(args, "slow", False)),
        "repeat": int(getattr(args, "repeat", 1)),
        "budget_s": float(getattr(args, "budget", DEFAULT_BUDGET_S)),
        "selected": [scenario.sid for scenario in selected],
    }
    report["out_dir"] = str(out_dir)
    return report, outcomes


def _resolve_out_dir(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return (_REPO_ROOT / ".scratch" / "personal-agent" / "acceptance-runs" / stamp).resolve()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_acceptance",
        description="肥鱼桌宠 Personal Agent 端到端验收（度量，不改产品）",
    )
    parser.add_argument("--layer", choices=("offline", "live"), default="offline",
                        help="offline=A 层离线确定性门禁（默认）；live=B 层真端点（需显式 opt-in）")
    parser.add_argument("--out", default=None, help="输出目录（默认 .scratch/personal-agent/acceptance-runs/<ts>）")
    parser.add_argument("--repeat", type=int, default=1, help="每个场景重复次数（= 样本数），默认 1")
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET_S, help="单场景预算（秒），默认 180")
    parser.add_argument("--slow", action="store_true", help="同时跑慢场景（真实等执行超时，默认不跑）")
    parser.add_argument("--only", default="", help="只跑这些场景 id（逗号分隔）")
    parser.add_argument("--quiet", action="store_true", help="不打印每场景进度")
    parser.add_argument("--config-dir", default="", help="B 层：只读既有配置目录（读 provider 配置）")
    parser.add_argument("--allow-egress", action="store_true", help="B 层：允许真外发（web_search/web_fetch）场景")
    parser.add_argument("--auto-confirm", action="store_true", help="B 层：允许自动确认执行场景（无人确认）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    secrets = SecretRegistry()
    if args.layer == "live":
        live_module = _load_sibling("agent_acceptance_live")
        return live_module.run_live_cli(args, secrets)

    report, outcomes = run_offline(args, secrets=secrets)
    out_dir = Path(report.get("out_dir") or _resolve_out_dir(args.out))
    json_path, md_path = write_report(report, out_dir, secrets)
    if not args.quiet:
        print("")
        print(f"门禁：{report['gate']}　完成率：{_fmt_rate(report['completion'].get('rate'))}"
              f"　错误成功：{len(report['false_success'])}")
        print(f"JSON：{json_path}")
        print(f"Markdown：{md_path}")
    gate = report.get("gate")
    return 0 if gate == "pass" else (3 if gate == "warn" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
