# -*- coding: utf-8 -*-
"""目标的**完成判定**读数：引擎的 `evaluator_verdict` 事件 → 屏上的三态一句话。

## 一句话

内核终审指出的缺口：独立评审的结论（`pass` / `fail` / `unknown`，含 unknown 的理由与
材料依据）只落在事件与记录里，用户看不见。本模块只做**只读**翻译，不重新判定、不猜。

## 数据从哪来（与 Rust 侧逐字对应）

`crates/pet-harness/src/goals/evaluator.rs::publish` 写出的事件 payload：

```
{"kind":"evaluator_verdict","evaluatorId":…,"goalId":…,"goalRevision":…,
 "parentTurnId":…,"subjectDigest":…,"verdict":"pass|fail|unknown",
 "evidenceRef":"blob:<sha256>","evidenceDigest":"<sha256>"}
```

`reason` **不在事件里**：它在 `evidenceRef` 指向的 `EvaluatorRecord` 记录里（同一个 blob
也被那条事件引用，所以 `blob.read` 的"只读被引用摘要"门槛正好放行）。记录里还有
`material`（`artifacts` 文件名、`evidence` 判据 id、`truncated`）、`parse` /
`parseReason`、`findings`——"缺什么材料"只能从这些字段说，不能从别的猜。

## 绑定规则

一个判定只对 `(goalId, goalRevision)` 成立（Rust 的 `read_verdict` 同一条口径）。
所以这里按**证据行自己的 `goalRevision`** 找事件，不拿卡片当前的 revision 去套——
目标折叠后 revision 会前进一档，拿当前值去找会把刚判过的结论丢掉。

## 降级

老引擎没有这些字段（没有 hello 报出的 store 根、没有 `evaluator_verdict` 事件、记录读
不回来）时一律返回 `None`：调用方不显示新块、不报错、不占位。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass

from .memory_turn_refs import open_readonly, store_root_of

log = logging.getLogger(__name__)

#: `evaluator.rs::EVALUATOR_EVENT_KIND`。
VERDICT_EVENT_KIND = "evaluator_verdict"
#: 事件 `category`：判定记录落在分支泳道（`Category::Branch`）。
EVENT_CATEGORY = "branch"

#: 三态的中文结论。集合是闭的：认不出的 verdict 一律不显示（不发明第四种答案）。
VERDICT_LABELS = {"pass": "通过", "fail": "未通过", "unknown": "无法确定"}

#: 引擎自己写的 unknown 原因的**原文常量**（`evaluator.rs` 的 `UNKNOWN_*` 与
#: `review.rs` 的那一句）。键是原文，值是人话：冒号后的细节（判据 id / 文件名）
#: 由 `_remainder` 取出来，和这句人话一起上屏；认不出的原因原文照录，不编。
_UNKNOWN_NO_MACHINE = (
    "no required machine-checkable criterion: a person decides this goal, not the evaluator")
_UNKNOWN_NO_SUBJECT = (
    "nothing to judge: no artifact, rubric or evidence reference was part of this request")
_UNKNOWN_CANCELLED = (
    "the evaluation was cancelled before the evaluator was asked; no judgement happened")
_UNKNOWN_UNAVAILABLE = "the evaluator request failed; no judgement happened"
_UNKNOWN_UNPROVEN = (
    "the answer rested on incomplete material: a required artifact, rubric or evidence "
    "reference was not completely readable")
_UNKNOWN_SUPERSEDED = (
    "the material changed while the evaluation ran; the snapshot this answer judged is void")
_UNKNOWN_REVISION = "the goal revision changed before the evaluation ran"

_REASON_COPY = {
    _UNKNOWN_NO_MACHINE: "没有机器可判的判据，这份目标由人来验收。",
    _UNKNOWN_NO_SUBJECT: "没有任何可判的材料：产物、评分规则、证据引用都是空的。",
    _UNKNOWN_CANCELLED: "评审在提问之前就被取消了，没有发生判定。",
    _UNKNOWN_UNAVAILABLE: "评审请求失败，没有发生判定。",
    _UNKNOWN_UNPROVEN: "判定所依据的材料没有完整读到。",
    _UNKNOWN_SUPERSEDED: "判定期间材料变了，这次判定作废。",
    _UNKNOWN_REVISION: "评审开始前目标已改版，这次判定作废。",
}


@dataclass(frozen=True)
class Verdict:
    """一次独立评审的结论（只含事件与记录里真有的事实）。"""

    verdict: str
    #: 上屏的那一句（引擎原因的中文转述；认不出就是引擎原文）。
    reason: str
    #: 引擎原因原文（悬停/取证用，不丢）。
    detail: str
    #: 判定依据里点过名的材料（产物路径 + 证据判据 id），引擎没给就是空。
    materials: tuple[str, ...]
    #: "缺什么材料 + 为什么不足"的逐条人话；空 = 这条结论没有材料缺口。
    gaps: tuple[str, ...]


def _store_root(client) -> str:
    """这条连接自报的 store 根（`hello.storeRoot`）；没报就是空串（老端点/假连接）。

    先走 `memory_turn_refs.store_root_of`（审计/记忆读库共用的那一份解析），它认不出
    这一层形状时再读 `hello.instance_facts`——真客户端的事实挂在 `hello` 上，不挂在
    客户端本身。两条都不命中就返回空串：**不猜**配置默认路径。
    """
    root = store_root_of(client)
    if root:
        return root
    hello = getattr(client, "hello", None)
    facts = getattr(hello, "instance_facts", None)
    return str(getattr(facts, "store_root", "") or "").strip()


def _event_payload(root: str, goal_id: str, revision: int) -> dict:
    """这条目标这个修订上**最新**的一条判定事件 payload（读不到就是空 dict）。"""
    if not root or not goal_id:
        return {}
    database, problem = open_readonly(root)
    if database is None:
        log.info("判定事件读不到：%s", problem)
        return {}
    try:
        row = database.execute(
            "SELECT envelope FROM events WHERE category=? "
            "AND published_at IS NOT NULL AND json_valid(envelope) "
            "AND json_extract(envelope, '$.payload.kind')=? "
            "AND json_extract(envelope, '$.payload.goalId')=? "
            "AND json_extract(envelope, '$.payload.goalRevision')=? "
            "ORDER BY sequence DESC LIMIT 1",
            (EVENT_CATEGORY, VERDICT_EVENT_KIND, goal_id, int(revision)),
        ).fetchone()
    except sqlite3.Error as error:
        log.warning("判定事件读不到：%s", error)
        return {}
    finally:
        database.close()
    if row is None:
        return {}
    try:
        envelope = json.loads(row[0])
    except (TypeError, ValueError) as error:
        log.warning("判定事件不是 JSON：%s", error)
        return {}
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    return payload if isinstance(payload, dict) else {}


def _record(client, reference) -> dict:
    """`evidenceRef`（`blob:<sha256>`）指向的判定记录；读不回来就是空 dict。"""
    digest = str(reference or "").strip()
    if digest.startswith("blob:"):
        digest = digest[len("blob:"):]
    if not digest.startswith("sha256:"):
        return {}
    read = getattr(client, "read_blob_text", None)
    if not callable(read):
        return {}
    try:
        raw = read(digest)
    except Exception as error:  # noqa: BLE001 - 记录是取证，读不到只降级
        log.info("判定记录读不到：%s", error)
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as error:
        log.warning("判定记录不是 JSON：%s", error)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _strings(value) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item).strip() for item in value if str(item or "").strip())


def _remainder(reason: str, constant: str) -> str:
    """`"<常量>: <细节>"` 里的细节；原因就是常量本身、或不是它，都返回空串。"""
    if not reason.startswith(constant):
        return ""
    tail = reason[len(constant):]
    return tail[1:].strip() if tail.startswith(":") else ""


def _gap_lines(reason: str, record: dict) -> tuple[str, ...]:
    """把记录里的材料事实翻成"缺什么 + 为什么不足"；只说记录里真有的话。"""
    material = record.get("material") if isinstance(record.get("material"), dict) else {}
    artifacts = _strings(material.get("artifacts"))
    gaps: list[str] = []
    if bool(material.get("truncated")):
        names = "、".join(artifacts) or "（引擎没有列出具体文件）"
        gaps.append(f"评审材料在上限处被截断：{names}；没读到的部分不在这次判定里。")
    criteria = _remainder(reason, _UNKNOWN_UNPROVEN)
    if criteria:
        gaps.append(f"这些判据的材料没有完整读到：{criteria}。")
        if artifacts:
            gaps.append(f"读到的材料：{'、'.join(artifacts)}（其中至少一项不完整）。")
    changed = _remainder(reason, _UNKNOWN_SUPERSEDED)
    if changed:
        gaps.append(f"判定期间这些材料变了：{changed}。")
    if str(record.get("parse") or "") == "unparsable":
        why = str(record.get("parseReason") or "").strip()
        gaps.append(f"判定答复没能解析：{why}" if why else "判定答复没能解析。")
    return tuple(gaps)


def _verdict(payload: dict, record: dict) -> Verdict | None:
    verdict = str(payload.get("verdict") or "").strip()
    if verdict not in VERDICT_LABELS:
        return None
    reason_raw = str(record.get("reason") or "").strip()
    reason = reason_raw
    for constant, copy in _REASON_COPY.items():
        if reason_raw == constant or reason_raw.startswith(constant + ":"):
            reason = copy
            break
    material = record.get("material") if isinstance(record.get("material"), dict) else {}
    materials = _strings(material.get("artifacts")) + _strings(material.get("evidence"))
    return Verdict(verdict, reason, reason_raw, materials, _gap_lines(reason_raw, record))


def read(client, goal_id: str, revision) -> Verdict | None:
    """这条目标这个修订上的判定；任何一环缺失都返回 `None`（调用方按旧行为降级）。"""
    try:
        number = int(revision)
    except (TypeError, ValueError):
        return None
    root = _store_root(client)
    payload = _event_payload(root, str(goal_id or ""), number)
    if not payload:
        return None
    return _verdict(payload, _record(client, payload.get("evidenceRef")))


def read_all(client, pairs) -> dict:
    """一批 `(goalId, goalRevision)` → `{(goalId, revision): Verdict}`（去重、逐条容错）。"""
    verdicts: dict = {}
    for goal_id, revision in dict.fromkeys(
            (str(goal or ""), revision) for goal, revision in pairs):
        if (goal_id, revision) in verdicts:
            continue
        verdict = read(client, goal_id, revision)
        if verdict is not None:
            verdicts[(goal_id, revision)] = verdict
    return verdicts


__all__ = ["VERDICT_EVENT_KIND", "VERDICT_LABELS", "Verdict", "read", "read_all"]
