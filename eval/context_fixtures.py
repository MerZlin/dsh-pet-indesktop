"""Execute the context fixtures under ``contracts/fixtures/context/``.

Each fixture carries prose ``rules`` next to machine-readable assertions
(``records``, ``cases``, ``invalidRecords``, ``invalidCases``, ``digestVectors``,
``counterexamples``, ``scenarios``).  This module reads every fixture in a
directory, recomputes every assertion it can decide from the fixture content
alone, and reports the ones that do not hold.

Assertions the executor cannot decide are reported as *undecidable* with the
missing input or unknown field named.  They are never counted as passing, and
they force exit code 2.

Exit codes:
  0  every decided assertion holds
  1  at least one decided assertion does not hold
  2  a fixture is unreadable, an unknown field showed up, or some assertion
     cannot be decided

Usage:
  python -m eval.context_fixtures --fixtures contracts/fixtures/context
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UNKNOWN = 2

# Canonical JSON form ("g1-cjson-v1"): sorted keys, no separator padding, real
# UTF-8 rather than \u escapes.  The form is not declared inside the fixtures,
# so it is established by reproducing the fixtures' own expected digests -- see
# the comment above _RECIPE_CHECKS.
_CANON = {"sort_keys": True, "separators": (",", ":"), "ensure_ascii": False}

TOP_LEVEL_FIELDS = frozenset({
    "caseId", "fixtureVersion", "purpose", "contractRef", "ruleNamespace",
    "rules", "records", "cases", "invalidRecords", "invalidCases",
    "observations", "digestVectors", "scenarios", "counterexamples",
    "reconciliation", "aggregationQueries",
})

SECTION_FIELDS = {
    "digestVectors": frozenset({"id", "recipe", "path", "text", "expectedDigest"}),
    "cases": frozenset({"id", "previous", "current", "assertion", "expectedViolations"}),
    "invalidCases": frozenset({
        "id", "ruleId", "expectedViolations", "previous", "current", "assertion",
        "records", "observation", "note",
    }),
    "invalidRecords": frozenset({
        "ruleId", "rejectLevel", "schemaRef", "record", "expectedViolations",
        "why", "support",
    }),
    "counterexamples": frozenset({
        "id", "previousCanonicalText", "currentCanonicalText", "naiveStartsWith",
        "structuredPrefixHolds", "note",
    }),
    "observations": frozenset({"id", "statement"}),
}

ASSERTION_FIELDS = frozenset({
    "kind", "assertionId", "previousProjectionId", "currentProjectionId",
    "previousEpochId", "currentEpochId", "epochRelation", "verdict",
    "comparison", "violations", "cacheLoss",
})
COMPARISON_FIELDS = frozenset({
    "method", "bytesStartWithCheckUsed", "referenceComplete", "stableFieldsEqual",
    "toolSchemaOrderEqual", "messagePrefix",
})
MESSAGE_PREFIX_FIELDS = frozenset({"isPrefix", "comparedMessages", "firstDivergentIndex"})
CACHE_LOSS_FIELDS = frozenset({"reason", "lostPrefixTokens", "recorded"})
VIOLATION_FIELDS = frozenset({"ruleId", "detail"})

PREFIX_ASSERTION_KIND = "prefix_assertion"
STRUCTURED_METHOD = "structured_message_prefix"
LEGAL_CACHE_LOSS_REASONS = frozenset({
    "model_switch", "tool_schema_change", "compaction", "branch_fork", "role_switch",
})

# Rule E1: the epoch identity inputs.  contextRevision / assembleRevision is
# explicitly *not* one of them.
EPOCH_IDENTITY_INPUTS = ("profileId", "sessionId", "branchId", "provider", "model", "roleId")

MISSING_ZERO_FIELDS = ("inputTokens", "cachedInputTokens", "outputTokens", "totalTokens")


# --------------------------------------------------------------------------
# canonical forms and digests
# --------------------------------------------------------------------------

def canonical_json(obj) -> bytes:
    return json.dumps(obj, **_CANON).encode("utf-8")


def digest_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest_text(text: str) -> str:
    return digest_bytes(text.encode("utf-8"))


def _latest(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


_PATH_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


def resolve_path(doc, path: str):
    """Resolve ``records[0].identity``-style paths inside one fixture."""
    cur = doc
    for name, index in _PATH_TOKEN.findall(path):
        if name:
            if not isinstance(cur, dict) or name not in cur:
                raise KeyError(f"path segment {name!r} missing in {path!r}")
            cur = cur[name]
        else:
            if not isinstance(cur, list) or int(index) >= len(cur):
                raise KeyError(f"index {index} out of range in {path!r}")
            cur = cur[int(index)]
    return cur


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------

class Report:
    def __init__(self) -> None:
        self.fixtures = 0
        self.checks = 0
        self.failures: list[dict] = []
        self.undecided: list[dict] = []
        self.notes: list[str] = []

    def passed(self) -> None:
        self.checks += 1

    def fail(self, code: str, subject: str, detail: str) -> None:
        self.checks += 1
        self.failures.append({"code": code, "subject": subject, "detail": detail})

    def cannot_decide(self, subject: str, reason: str) -> None:
        self.undecided.append({"subject": subject, "reason": reason})

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def exit_code(self) -> int:
        if self.undecided:
            return EXIT_UNKNOWN
        if self.failures:
            return EXIT_FAILED
        return EXIT_OK


def _unknown_fields(obj, allowed: frozenset, where: str, report: Report) -> bool:
    """Flag every key the executor does not recognise.  True when it found one."""
    if not isinstance(obj, dict):
        report.cannot_decide(where, f"期望是对象，实际是 {type(obj).__name__}")
        return True
    stray = sorted(set(obj) - allowed)
    if stray:
        report.cannot_decide(where, f"不认识的字段：{', '.join(stray)}")
        return True
    return False


# --------------------------------------------------------------------------
# digest vectors
# --------------------------------------------------------------------------

def _recipe_text_bytes(vector, doc):
    return digest_text(vector["text"])


def _recipe_prefix_digest(vector, doc):
    prefix = resolve_path(doc, vector["path"])
    if not isinstance(prefix, dict) or "prefixDigest" not in prefix:
        raise KeyError("prefix 对象没有 prefixDigest 可去掉")
    return digest_bytes(canonical_json({k: v for k, v in prefix.items() if k != "prefixDigest"}))


def _recipe_system_prompt_digest(vector, doc):
    return digest_text(resolve_path(doc, vector["path"])["text"])


def _recipe_tail_digest(vector, doc):
    return digest_text(resolve_path(doc, vector["path"])["text"])


def _recipe_tool_definition_digest(vector, doc):
    return digest_bytes(canonical_json(resolve_path(doc, vector["path"])["definition"]))


# Each recipe below reproduces its vector's own expectedDigest from the fixture
# content, so the recipe is confirmed by the fixture rather than assumed.  The
# canonical form shared by the JSON recipes is also corroborated by two
# independent recipes (prefix + tool definition).
_RECIPE_CHECKS = {
    "text_bytes_digest": _recipe_text_bytes,
    "system_prompt_digest": _recipe_system_prompt_digest,
    "tail_digest": _recipe_tail_digest,
    "prefix_digest": _recipe_prefix_digest,
    "tool_definition_digest": _recipe_tool_definition_digest,
}

_UNDECIDABLE_RECIPES = {
    "epoch_digest": (
        "向量只给出 identity；规则 E2 要求 digest = sha256(canon({identity, stableBytes}))，"
        "而 stableBytesDigest 在 fixture 里是全 0 占位，缺 stableBytes 输入"
    ),
    "message_digest": (
        "消息对象只带 contentRef（event:...）；被摘要的事件正文不在本 fixture 内，"
        "canon(消息去 messageDigest) 也复现不出期望值，缺输入且配方未声明"
    ),
    "tool_schema_digest": (
        "工具 schema 的摘要配方未在本文件声明；canon(列表/工具名/定义/定义摘要/名称+顺序) "
        "均复现不出期望值，配方未知"
    ),
}


def check_digest_vectors(doc, name: str, report: Report) -> None:
    for vector in doc.get("digestVectors") or []:
        subject = f"{name} digestVectors[{vector.get('id')}]"
        if _unknown_fields(vector, SECTION_FIELDS["digestVectors"], subject, report):
            continue
        recipe = vector.get("recipe")
        if recipe in _UNDECIDABLE_RECIPES:
            report.cannot_decide(subject, f"recipe={recipe} 无法由本 fixture 重算：{_UNDECIDABLE_RECIPES[recipe]}")
            continue
        check = _RECIPE_CHECKS.get(recipe)
        if check is None:
            report.cannot_decide(subject, f"不认识的 recipe：{recipe!r}")
            continue
        try:
            actual = check(vector, doc)
        except (KeyError, TypeError) as exc:
            report.cannot_decide(subject, f"recipe={recipe} 的输入取不到：{exc}")
            continue
        expected = vector.get("expectedDigest")
        if actual != expected:
            report.fail(recipe, subject, f"重算 {actual} != 声明 {expected}")
        else:
            report.passed()


# --------------------------------------------------------------------------
# counterexamples (rule S3: the byte-prefix shortcut)
# --------------------------------------------------------------------------

def _structured_prefix_holds(previous_text: str, current_text: str):
    try:
        previous = json.loads(previous_text)
        current = json.loads(current_text)
    except json.JSONDecodeError:
        return "unparseable"
    if isinstance(previous, dict) and isinstance(current, dict):
        epoch_a = previous.get("epoch")
        epoch_b = current.get("epoch")
        if epoch_a is not None and epoch_b is not None and epoch_a != epoch_b:
            return "cross_epoch"
        messages_a = previous.get("messages")
        messages_b = current.get("messages")
        if isinstance(messages_a, list) and isinstance(messages_b, list):
            if len(messages_a) > len(messages_b):
                return False
            return all(
                canonical_json(a) == canonical_json(b)
                for a, b in zip(messages_a, messages_b)
            )
    return "undetermined"


def check_counterexamples(doc, name: str, report: Report) -> None:
    for item in doc.get("counterexamples") or []:
        subject = f"{name} counterexamples[{item.get('id')}]"
        if _unknown_fields(item, SECTION_FIELDS["counterexamples"], subject, report):
            continue
        previous = item.get("previousCanonicalText")
        current = item.get("currentCanonicalText")
        if not isinstance(previous, str) or not isinstance(current, str):
            report.cannot_decide(subject, "缺 previousCanonicalText / currentCanonicalText")
            continue
        naive = current.startswith(previous)
        if naive != item.get("naiveStartsWith"):
            report.fail(
                "S3", subject,
                f"整份文本 startsWith 实算 {naive} != 声明 {item.get('naiveStartsWith')}",
            )
            continue
        holds = _structured_prefix_holds(previous, current)
        declared = item.get("structuredPrefixHolds")
        if holds == "undetermined":
            report.cannot_decide(subject, "两份 canonical 文本里没有 messages 也没有 epoch，结构化前缀无从判定")
            continue
        if holds != declared:
            report.fail("S3", subject, f"结构化前缀实算 {holds!r} != 声明 {declared!r}")
            continue
        report.passed()


# --------------------------------------------------------------------------
# prefix assertions (rules S1/S2/S3/S4/S5/S6, E1/E4/E5)
# --------------------------------------------------------------------------

def _projections(doc) -> dict:
    """Projection records by id.  ``token_estimate`` rows also carry a
    ``projectionId``, but only as a reference, so filter on the record shape."""
    found = {}
    for rec in doc.get("records") or []:
        if not isinstance(rec, dict) or not rec.get("projectionId"):
            continue
        if rec.get("kind") == "request_projection" or "epochIdentity" in rec:
            found[rec["projectionId"]] = rec
    return found


def _stable_prefix_signature(projection) -> bytes:
    prefix = projection.get("prefix") or {}
    return canonical_json({
        "systemPrompt": prefix.get("systemPrompt"),
        "stableFields": prefix.get("stableFields"),
        "toolSchemas": [
            [tool.get("toolName"), tool.get("definitionDigest")]
            for tool in prefix.get("toolSchemas") or []
        ],
    })


def _tool_order_ok(projection) -> bool:
    schemas = (projection.get("prefix") or {}).get("toolSchemas") or []
    return all(tool.get("orderIndex") == index for index, tool in enumerate(schemas))


def _recompute_message_prefix(previous, current) -> dict:
    previous_digests = [m.get("messageDigest") for m in previous.get("messages") or []]
    current_digests = [m.get("messageDigest") for m in current.get("messages") or []]
    compared = len(previous_digests)
    divergent = None
    for index in range(compared):
        if index >= len(current_digests) or current_digests[index] != previous_digests[index]:
            divergent = index
            break
    return {
        "isPrefix": divergent is None and len(current_digests) >= compared,
        "comparedMessages": compared,
        "firstDivergentIndex": divergent,
    }


def _identity_inputs(projection) -> dict:
    identity = projection.get("epochIdentity") or {}
    inputs = {key: identity.get(key) for key in EPOCH_IDENTITY_INPUTS}
    inputs["toolSchema.digest"] = (identity.get("toolSchema") or {}).get("digest")
    return inputs


def _relevant_violation_codes(assertion) -> set[str]:
    codes = set()
    for item in assertion.get("violations") or []:
        if isinstance(item, dict) and item.get("ruleId"):
            codes.add(item["ruleId"])
    return codes


def _epoch_records(doc) -> dict:
    return {
        rec["epochId"]: rec
        for rec in doc.get("records") or []
        if isinstance(rec, dict) and rec.get("kind") == "cache_epoch" and rec.get("epochId")
    }


def _assertion_problems(assertion, previous, current, subject: str, report: Report, epochs=None):
    """Return {code: detail} for every way the recorded assertion contradicts its inputs."""
    problems: dict[str, str] = {}
    comparison = assertion.get("comparison") or {}
    relation = assertion.get("epochRelation")
    verdict = assertion.get("verdict")
    cache_loss = assertion.get("cacheLoss")
    message_prefix = comparison.get("messagePrefix")
    same_epoch = relation == "same_epoch"
    cross_epoch = relation == "cross_epoch"

    if assertion.get("kind") != PREFIX_ASSERTION_KIND:
        report.note(f"{subject}: 未识别的 assertion.kind={assertion.get('kind')!r}，跳过结构化判定")

    # S3 -- the comparison must be message-structured, never a byte startsWith.
    if comparison.get("method") != STRUCTURED_METHOD:
        problems["S3"] = f"method={comparison.get('method')!r}，应为 {STRUCTURED_METHOD!r}"
    if comparison.get("bytesStartWithCheckUsed") is not False:
        problems["S3"] = (
            f"bytesStartWithCheckUsed={comparison.get('bytesStartWithCheckUsed')!r}，"
            "整份 JSON startsWith 不得作为前缀依据"
        )

    # S5 -- a truncated / unclosed reference cannot ground a prefix claim.
    if comparison.get("referenceComplete") is not True:
        problems["S5"] = f"referenceComplete={comparison.get('referenceComplete')!r}，截断基准不能作前缀依据"

    # S4 -- epochRelation and messagePrefix must pair.
    if same_epoch and message_prefix is None:
        problems["S4"] = "同 epoch 却没有断言消息前缀"
    if cross_epoch and message_prefix is not None:
        problems["S4"] = "跨 epoch 不得断言消息前缀"

    # S6 -- the recorded numbers must agree with a recompute over message digests.
    if isinstance(message_prefix, dict):
        recomputed = _recompute_message_prefix(previous, current)
        for key, value in recomputed.items():
            if message_prefix.get(key) != value:
                problems["S6"] = (
                    f"messagePrefix.{key} 声明 {message_prefix.get(key)!r} != 重算 {value!r}"
                )
                break
        if message_prefix.get("isPrefix") is True and message_prefix.get("firstDivergentIndex") is not None:
            problems["S6"] = "isPrefix=true 却给了 firstDivergentIndex"

    # S1 / P4 -- stable fields and tool order are only asserted inside one epoch.
    if same_epoch:
        declared_stable = comparison.get("stableFieldsEqual")
        actual_stable = _stable_prefix_signature(previous) == _stable_prefix_signature(current)
        if declared_stable != actual_stable:
            problems["S1"] = f"stableFieldsEqual 声明 {declared_stable!r} != 重算 {actual_stable!r}"
        declared_order = comparison.get("toolSchemaOrderEqual")
        actual_order = _tool_order_ok(previous) and _tool_order_ok(current)
        if declared_order != actual_order:
            problems["P4"] = f"toolSchemaOrderEqual 声明 {declared_order!r} != 重算 {actual_order!r}"
        if actual_stable is False and verdict != "violation":
            problems.setdefault("S1", "同 epoch 内稳定字段不等，却没判 violation")
        if actual_order is False and verdict != "violation":
            problems.setdefault("P4", "同 epoch 内工具定义顺序错位，却没判 violation")

    # E1 -- an epoch identity input that changed must have opened a new epoch.
    if previous.get("epochId") == current.get("epochId"):
        drifted = [
            key for key, value in _identity_inputs(previous).items()
            if _identity_inputs(current).get(key) != value
        ]
        if drifted:
            problems["E1"] = f"同一 epochId 下 identity 输入发生变化：{', '.join(drifted)}"

    # E4 / E5 -- legal invalidation bookkeeping.
    if same_epoch and cache_loss is not None:
        problems["E4"] = "同 epoch 不得带 cacheLoss"
    if same_epoch and verdict == "legal_invalidation":
        problems["E5"] = "同 epoch 不得判成 legal_invalidation"
    if cross_epoch:
        if not isinstance(cache_loss, dict):
            problems["E4"] = "跨 epoch 必须记录 cacheLoss"
        else:
            if cache_loss.get("recorded") is not True:
                problems["E4"] = "cacheLoss.recorded 不是 true"
            reason = cache_loss.get("reason")
            if reason == "content_drift":
                if verdict != "violation":
                    problems["E5"] = "content_drift 记的是前缀被替换，必须判 violation"
            elif reason in LEGAL_CACHE_LOSS_REASONS:
                if verdict != "legal_invalidation":
                    problems["E5"] = f"合法失效原因 {reason!r} 却判成 {verdict!r}"
            else:
                problems["E4"] = f"不认识的失效原因 {reason!r}"
        # The epoch being left must already be closed (rule E4).  The projection
        # record carries the authoritative epoch id; the assertion's declared id
        # is sometimes a placeholder.
        previous_epoch_id = previous.get("epochId") or assertion.get("previousEpochId")
        epoch_record = (epochs or {}).get(previous_epoch_id)
        if epoch_record is None:
            report.cannot_decide(
                subject,
                f"记录里没有旧 epoch {previous_epoch_id!r} 的 cache_epoch 记录，旧 epoch 是否关闭无法判定",
            )
        elif epoch_record.get("closedAt") is None:
            problems["E4"] = f"跨 epoch 时旧 epoch {previous_epoch_id!r} 仍未关闭"

    # S2 -- a non-prefix message sequence cannot be recorded as ok.
    if verdict == "ok":
        if isinstance(message_prefix, dict) and message_prefix.get("isPrefix") is not True:
            problems.setdefault("S2", "消息不是前缀延长，却判 ok")
        if comparison.get("messagePrefix") is None and same_epoch:
            problems.setdefault("S4", "同 epoch 缺消息前缀断言，却判 ok")

    # verdict / violations must agree.
    recorded = _relevant_violation_codes(assertion)
    if verdict == "violation" and not recorded:
        problems["verdict"] = "verdict=violation 但 violations 为空"
    if verdict in ("ok", "legal_invalidation") and recorded:
        problems["verdict"] = f"verdict={verdict} 却带 violations={sorted(recorded)}"

    return problems


def _assertion_entry(entry, doc, name: str, section: str, report: Report) -> None:
    assertion = entry.get("assertion")
    subject = f"{name} {section}[{entry.get('id')}]"
    if _unknown_fields(assertion, ASSERTION_FIELDS, subject, report):
        return
    if _unknown_fields(assertion.get("comparison") or {}, COMPARISON_FIELDS, subject, report):
        return
    if isinstance(assertion.get("comparison", {}).get("messagePrefix"), dict) and _unknown_fields(
        assertion["comparison"]["messagePrefix"], MESSAGE_PREFIX_FIELDS, subject, report
    ):
        return
    if isinstance(assertion.get("cacheLoss"), dict) and _unknown_fields(
        assertion["cacheLoss"], CACHE_LOSS_FIELDS, subject, report
    ):
        return
    for item in assertion.get("violations") or []:
        if _unknown_fields(item, VIOLATION_FIELDS, subject, report):
            return

    by_id = _projections(doc)
    previous = by_id.get(assertion.get("previousProjectionId"))
    current = by_id.get(assertion.get("currentProjectionId"))
    if previous is None or current is None:
        missing = [
            pid for pid, rec in (
                (assertion.get("previousProjectionId"), previous),
                (assertion.get("currentProjectionId"), current),
            ) if rec is None
        ]
        report.cannot_decide(subject, f"记录里找不到投影：{', '.join(map(str, missing))}")
        return

    problems = _assertion_problems(
        assertion, previous, current, subject, report, _epoch_records(doc)
    )

    if not problems:
        if section == "cases":
            # A case claims its recorded judgement is the right one.
            report.passed()
        else:
            report.fail(
                entry.get("ruleId") or "rule",
                subject,
                f"声明违反 {entry.get('ruleId')!r}，但按投影对重算未发现违规",
            )
        return

    if section == "cases":
        for code, detail in problems.items():
            report.fail(code, subject, detail)
        return

    # An invalidCase claims a violation of `ruleId`; the executor must catch it.
    declared = entry.get("ruleId")
    if declared in problems:
        report.passed()
    else:
        report.fail(
            declared or ",".join(sorted(problems)), subject,
            f"声明违反 {declared!r}，但实算只发现：{', '.join(sorted(problems))}（{'; '.join(problems.values())}）",
        )


# --------------------------------------------------------------------------
# ledger arithmetic (rules L2/L3/L4/L5/L6/L7/L9)
# --------------------------------------------------------------------------

def _rows(records):
    return [rec for rec in records if isinstance(rec, dict) and rec.get("kind") == "usage_request"]


def _rollups(records):
    return [rec for rec in records if isinstance(rec, dict) and rec.get("kind") == "usage_rollup"]


def _logical_request_key(row) -> tuple:
    identity = row.get("identity") or {}
    return tuple(identity.get(k) for k in ("profileId", "sessionId", "branchId", "turnId", "requestId"))


def _attempt_key(row) -> tuple:
    return _logical_request_key(row) + (row.get("attempt"),)


def _is_missing(row) -> bool:
    return row.get("usageSource") == "provider_missing"


def l2_row(row) -> list[str]:
    problems = []
    total = row.get("totalTokens")
    parts = (row.get("inputTokens") or 0) + (row.get("outputTokens") or 0)
    if total != parts:
        problems.append(f"{row.get('usageId')}: totalTokens {total} != input+output {parts}")
    return problems


def l3_row(row) -> list[str]:
    problems = []
    cached = row.get("cachedInputTokens")
    if isinstance(cached, int) and isinstance(row.get("inputTokens"), int) and cached > row["inputTokens"]:
        problems.append(f"{row.get('usageId')}: cachedInputTokens {cached} > inputTokens {row['inputTokens']}")
    reasoning = row.get("reasoningTokens")
    if isinstance(reasoning, int) and isinstance(row.get("outputTokens"), int) and reasoning > row["outputTokens"]:
        problems.append(f"{row.get('usageId')}: reasoningTokens {reasoning} > outputTokens {row['outputTokens']}")
    return problems


def l6_row(row) -> list[str]:
    if not _is_missing(row):
        return []
    problems = []
    nonzero = [field for field in MISSING_ZERO_FIELDS if row.get(field) not in (0, None)]
    if nonzero:
        problems.append(f"{row.get('usageId')}: provider_missing 却带数字 {', '.join(nonzero)}")
    reason = (row.get("missing") or {}).get("reason")
    if not reason:
        problems.append(f"{row.get('usageId')}: provider_missing 缺 missing.reason")
    return problems


def l4_rows(rows) -> list[str]:
    problems = []
    seen: dict = {}
    for row in rows:
        key = _attempt_key(row)
        if key in seen:
            problems.append(f"{row.get('usageId')}: (session,branch,turn,request,attempt) 与 {seen[key]} 重复")
        seen[key] = row.get("usageId")
    return problems


def _dangling_derived_ids(rollup, rows_by_id) -> list[str]:
    return [uid for uid in rollup.get("derivedFrom") or [] if uid not in rows_by_id]


def l5_rollup(rollup, rows_by_id) -> list[str]:
    if _dangling_derived_ids(rollup, rows_by_id):
        return []  # caller reports the missing rows as undecidable
    derived = [rows_by_id[uid] for uid in rollup.get("derivedFrom") or []]
    problems = []
    for field in MISSING_ZERO_FIELDS:
        actual = sum(row.get(field) or 0 for row in derived)
        declared = rollup.get(field)
        if declared != actual:
            problems.append(f"{rollup.get('rollupId')}: {field} {declared} != 派生行之和 {actual}")
    return problems


def l7_rollup(rollup, rows_by_id) -> list[str]:
    derived_from = rollup.get("derivedFrom") or []
    if not derived_from:
        return [f"{rollup.get('rollupId')}: derivedFrom 为空，累计不可拆"]
    if _dangling_derived_ids(rollup, rows_by_id):
        return []
    derived = [rows_by_id[uid] for uid in derived_from]
    problems = []
    if rollup.get("attemptCount") != len(derived_from):
        problems.append(
            f"{rollup.get('rollupId')}: attemptCount {rollup.get('attemptCount')} != 派生行数 {len(derived_from)}"
        )
    requests = {_logical_request_key(row) for row in derived}
    if rollup.get("requestCount") != len(requests):
        problems.append(
            f"{rollup.get('rollupId')}: requestCount {rollup.get('requestCount')} != 逻辑请求数 {len(requests)}"
        )
    return problems


def l9_rollup(rollup, rows_by_id) -> list[str]:
    derived_from = rollup.get("derivedFrom") or []
    if not derived_from:
        return [f"{rollup.get('rollupId')}: derivedFrom 为空，无法区分尝试账与请求账"]
    if _dangling_derived_ids(rollup, rows_by_id):
        return []
    grouped: dict = {}
    for uid in derived_from:
        row = rows_by_id[uid]
        grouped.setdefault(_logical_request_key(row), []).append(row)
    expected_missing = sorted(
        key[-1] for key, attempt_rows in grouped.items()
        if _is_missing(max(attempt_rows, key=lambda row: row.get("attempt") or 0))
    )
    expected_superseded = sorted(
        row.get("usageId")
        for attempt_rows in grouped.values()
        for row in attempt_rows
        if _is_missing(row) and row is not max(attempt_rows, key=lambda r: r.get("attempt") or 0)
    )
    problems = []
    declared_missing = sorted(rollup.get("missingRequestIds") or [])
    if declared_missing != expected_missing:
        problems.append(
            f"{rollup.get('rollupId')}: missingRequestIds {declared_missing} != 最后一次 attempt 仍缺失的逻辑请求 {expected_missing}"
        )
    declared_superseded = sorted(rollup.get("supersededAttemptIds") or [])
    if declared_superseded != expected_superseded:
        problems.append(
            f"{rollup.get('rollupId')}: supersededAttemptIds {declared_superseded} != 被取代的缺失 attempt {expected_superseded}"
        )
    if bool(rollup.get("usageComplete")) != (not expected_missing):
        problems.append(
            f"{rollup.get('rollupId')}: usageComplete {rollup.get('usageComplete')} 与 missingRequestIds 不符"
        )
    return problems


RECONCILIATION_FIELDS = {
    "requestCount": lambda rows: len(rows),
    "inputTokens": lambda rows: sum(row.get("inputTokens") or 0 for row in rows),
    "outputTokens": lambda rows: sum(row.get("outputTokens") or 0 for row in rows),
    "cachedInputTokens": lambda rows: sum(row.get("cachedInputTokens") or 0 for row in rows),
    "totalTokens": lambda rows: sum(row.get("totalTokens") or 0 for row in rows),
    "plannerRequests": lambda rows: sum(1 for row in rows if row.get("requestKind") == "planner"),
    "answerRequests": lambda rows: sum(1 for row in rows if row.get("requestKind") == "answer"),
}


def _ledger_problems(records) -> tuple[list[tuple[str, str]], list[str]]:
    rows = _rows(records)
    rows_by_id = {row.get("usageId"): row for row in rows}
    problems: list[tuple[str, str]] = []
    for row in rows:
        problems += [("L2", detail) for detail in l2_row(row)]
        problems += [("L3", detail) for detail in l3_row(row)]
        problems += [("L6", detail) for detail in l6_row(row)]
    problems += [("L4", detail) for detail in l4_rows(rows)]
    for rollup in _rollups(records):
        problems += [("L5", detail) for detail in l5_rollup(rollup, rows_by_id)]
        problems += [("L7", detail) for detail in l7_rollup(rollup, rows_by_id)]
        problems += [("L9", detail) for detail in l9_rollup(rollup, rows_by_id)]
    undecided = []
    for rollup in _rollups(records):
        absent = _dangling_derived_ids(rollup, rows_by_id)
        if absent:
            undecided.append(
                f"{rollup.get('rollupId')}: derivedFrom 指向的行不在 payload 内（{', '.join(absent)}），"
                "回行校验缺输入"
            )
    return problems, undecided


def check_ledger(doc, name: str, report: Report) -> None:
    records = doc.get("records") or []
    if not _rows(records) and not _rollups(records):
        return
    problems, undecided = _ledger_problems(records)
    for code, detail in problems:
        report.fail(code, f"{name} records", detail)
    if not problems and not undecided:
        report.passed()
    for item in undecided:
        report.cannot_decide(f"{name} records", item)

    reconciliation = doc.get("reconciliation")
    if isinstance(reconciliation, dict):
        expected = reconciliation.get("expected")
        if isinstance(expected, dict):
            rows = _rows(records)
            stray = sorted(set(expected) - set(RECONCILIATION_FIELDS))
            if stray:
                report.cannot_decide(f"{name} reconciliation", f"不认识的字段：{', '.join(stray)}")
            for field in sorted(set(expected) & set(RECONCILIATION_FIELDS)):
                actual = RECONCILIATION_FIELDS[field](rows)
                if actual != expected[field]:
                    report.fail(
                        "L7", f"{name} reconciliation", f"{field} 声明 {expected[field]} != 由行重算 {actual}"
                    )
                else:
                    report.passed()


# --------------------------------------------------------------------------
# token estimates (rules T1/T1b/T2)
# --------------------------------------------------------------------------

def _estimate_problems(estimate, projections) -> tuple[list[tuple[str, str]], list[str]]:
    baseline = estimate.get("baseline") or {}
    increments = estimate.get("increments") or []
    parts = (
        (baseline.get("systemPromptTokens") or 0)
        + (baseline.get("toolSchemaTokens") or 0)
        + (baseline.get("protocolOverheadTokens") or 0)
    )
    if baseline.get("totalTokens") != parts:
        return [(
            "T1b",
            f"baseline.totalTokens {baseline.get('totalTokens')} != 三个分项之和 {parts}",
        )], []
    total = baseline["totalTokens"] + sum(item.get("tokens") or 0 for item in increments)
    if estimate.get("estimatedInputTokens") != total:
        return [(
            "T1",
            f"estimatedInputTokens {estimate.get('estimatedInputTokens')} != baseline+增量 {total}",
        )], []
    projection = projections.get(estimate.get("projectionId"))
    if projection is None:
        return [], [f"找不到 projection {estimate.get('projectionId')!r}，T2 缺输入"]
    identity = projection.get("epochIdentity") or {}
    declared = (estimate.get("provider"), estimate.get("model"))
    actual = (identity.get("provider"), identity.get("model"))
    if declared != actual:
        return [("T2", f"估算 provider/model {declared} != 投影 epoch 的 {actual}")], []
    return [], []


def check_token_estimates(doc, name: str, report: Report) -> None:
    estimates = [
        rec for rec in doc.get("records") or []
        if isinstance(rec, dict) and rec.get("kind") == "token_estimate"
    ]
    if not estimates:
        return
    projections = _projections(doc)
    for estimate in estimates:
        subject = f"{name} records[{estimate.get('estimateId')}]"
        problems, undecided = _estimate_problems(estimate, projections)
        for code, detail in problems:
            report.fail(code, subject, detail)
        if not problems:
            report.passed()
        for reason in undecided:
            report.cannot_decide(subject, reason)


# --------------------------------------------------------------------------
# compaction scenarios (rules K1/K2/K3)
# --------------------------------------------------------------------------

def _scenario_detections(scenario):
    """Detected {K1,K2,K3} violations for one compaction scenario, plus reasons
    why part of the scenario could not be aligned at all."""
    detections: list[tuple[str, str]] = []
    cut = scenario.get("cut") or {}
    messages = scenario.get("messages") or []
    event = scenario.get("event") or {}
    payload = event.get("payload") or {}
    old_epoch = scenario.get("oldEpoch") or {}
    new_epoch = scenario.get("newEpoch") or {}

    at = cut.get("atMessageIndex")
    if not isinstance(at, int) or at < 0 or at > len(messages):
        return [], [f"cut.atMessageIndex={at!r} 无法与 messages 对齐"]
    left = messages[at - 1] if at > 0 else None
    right = messages[at] if at < len(messages) else None
    splits = (
        bool(left) and bool(right)
        and left.get("pairRole") == "call" and right.get("pairRole") == "result"
        and left.get("toolCallId") == right.get("toolCallId")
    )
    if splits:
        detections.append(("K1", f"切点 {at} 把 tool_call/tool_result 劈到了两侧"))
    if payload.get("splitsToolPair") is not splits:
        detections.append((
            "K1",
            f"payload.splitsToolPair 声明 {payload.get('splitsToolPair')!r} != 由消息实算 {splits!r}",
        ))

    pointer = cut.get("losslessPointer") or {}
    pointer_missing = [
        field for field in ("eventRangeStart", "eventRangeEnd", "rawRef") if not pointer.get(field)
    ]
    if pointer_missing:
        detections.append(("K2", f"losslessPointer 缺 {', '.join(pointer_missing)}"))
    elif not (pointer["rawRef"] or {}).get("digest"):
        detections.append(("K2", "losslessPointer.rawRef 缺 digest（无损指针不可回查）"))

    new_revision = (new_epoch.get("identity") or {}).get("contextRevision")
    if payload.get("contextRevision") != new_revision:
        detections.append((
            "K3",
            f"payload.contextRevision {payload.get('contextRevision')} != 新 epoch revision {new_revision}",
        ))
    if payload.get("cacheEpoch") != old_epoch.get("epochId"):
        detections.append((
            "K3",
            f"payload.cacheEpoch {payload.get('cacheEpoch')!r} != 旧 epoch {old_epoch.get('epochId')!r}",
        ))
    invalidation_reason = (old_epoch.get("invalidation") or {}).get("reason")
    if invalidation_reason != "compaction":
        detections.append(("K3", f"旧 epoch 失效原因是 {invalidation_reason!r}，应为 'compaction'"))
    return detections, []


UNDECIDABLE_SCENARIO_RULES = {
    "K4": "cut.summary 只有计数（claims 是整数），没有可回查的证据范围，K4 缺输入",
}


def check_scenarios(doc, name: str, report: Report) -> None:
    for scenario in doc.get("scenarios") or []:
        subject = f"{name} scenarios[{scenario.get('id')}]"
        expected = scenario.get("expected") or {}
        declared = set(expected.get("violations") or [])
        if expected.get("verdict") not in ("legal", "illegal"):
            report.cannot_decide(subject, f"expected.verdict={expected.get('verdict')!r} 不认识")
            continue
        undecidable = declared & set(UNDECIDABLE_SCENARIO_RULES)
        for code in sorted(undecidable):
            report.cannot_decide(subject, UNDECIDABLE_SCENARIO_RULES[code])

        detections, unaligned = _scenario_detections(scenario)
        for reason in unaligned:
            report.cannot_decide(subject, reason)
        if unaligned:
            continue
        detected = {code for code, _ in detections}
        decided_expected = declared - undecidable

        if not decided_expected and not detections:
            report.passed()
            continue
        if detections and decided_expected and detected == decided_expected:
            report.passed()
            continue
        detail = "; ".join(f"{code}: {text}" for code, text in detections) or "未发现任何违规"
        report.fail(
            ",".join(sorted(decided_expected)) or "scenario",
            subject,
            f"expected.violations={sorted(declared)} 但实算={sorted(detected)}（{detail}）",
        )


# --------------------------------------------------------------------------
# invalid entries that cite a single rule
# --------------------------------------------------------------------------

_ROW_RULES = {
    "L2": l2_row,
    "L3": l3_row,
    "L6": l6_row,
}
_ESTIMATE_RULES = frozenset({"T1", "T1b", "T2"})
_LIST_RULES = {
    "L4": lambda records: l4_rows(_rows(records)),
    "L5": lambda records: _rollup_problems(records, l5_rollup),
    "L7": lambda records: _rollup_problems(records, l7_rollup),
    "L9": lambda records: _rollup_problems(records, l9_rollup),
}
_ROLLUP_ONLY_REASON = (
    "payload 只有 rollup，derivedFrom 指向的 usage_request 行不在其内，{rule} 回行校验缺输入"
)


def _rollup_problems(records, check) -> list[str]:
    rows_by_id = {row.get("usageId"): row for row in _rows(records)}
    return [
        detail for rollup in _rollups(records) for detail in check(rollup, rows_by_id)
    ]


def _pair_problems(rule_id: str, previous, current) -> list[str]:
    if rule_id == "E1":
        if previous.get("epochId") != current.get("epochId"):
            return []
        drifted = [
            key for key, value in _identity_inputs(previous).items()
            if _identity_inputs(current).get(key) != value
        ]
        return [f"同一 epochId 下 identity 输入发生变化：{', '.join(drifted)}"] if drifted else []
    if rule_id == "P1":
        if previous.get("epochId") != current.get("epochId"):
            return []
        return (
            ["同一 epoch 内稳定前缀不逐字节相等（prefix 被替换）"]
            if _stable_prefix_signature(previous) != _stable_prefix_signature(current)
            else []
        )
    return []


def _single_payload_problems(rule_id, record, doc):
    """Decide an invalidRecords entry whose payload is one object.

    Returns ``(problems, undecided)``; ``problems is None`` means the executor
    has no checker for this rule id.
    """
    if rule_id in _ROW_RULES:
        return _ROW_RULES[rule_id](record), []
    if rule_id in _ESTIMATE_RULES:
        if record.get("kind") != "token_estimate":
            return [], [f"ruleId={rule_id} 需要 token_estimate 形状的 payload，实际 kind={record.get('kind')!r}"]
        return _estimate_problems(record, _projections(doc))
    if rule_id in _LIST_RULES:
        if record.get("kind") != "usage_rollup":
            return [], [f"ruleId={rule_id} 需要 usage_rollup 形状的 payload，实际 kind={record.get('kind')!r}"]
        absent = [str(uid) for uid in record.get("derivedFrom") or []]
        return [], [
            _ROLLUP_ONLY_REASON.format(rule=rule_id)
            + (f"（derivedFrom: {', '.join(absent)}）" if absent else "")
        ]
    return None, []


def check_invalid_entries(doc, name: str, report: Report) -> None:
    for section in ("invalidRecords", "invalidCases"):
        for entry in doc.get(section) or []:
            subject = f"{name} {section}[{entry.get('id') or entry.get('ruleId')}]"
            if _unknown_fields(entry, SECTION_FIELDS[section], subject, report):
                continue
            if section == "invalidRecords" and entry.get("rejectLevel") == "schema":
                report.cannot_decide(
                    subject,
                    f"rejectLevel=schema：需要 schemaRef={entry.get('schemaRef')!r} 指向的外部 JSON Schema，"
                    "本 fixture 内没有",
                )
                continue
            rule_id = entry.get("ruleId")
            if isinstance(entry.get("assertion"), dict):
                _assertion_entry(entry, doc, name, section, report)
                continue
            if section == "invalidCases" and entry.get("previous") and entry.get("current"):
                if rule_id not in ("E1", "P1"):
                    report.cannot_decide(subject, f"ruleId={rule_id!r} 的判定器不在执行器内（只有 E1/P1 可按投影对判定）")
                    continue
                problems = _pair_problems(rule_id, entry["previous"], entry["current"])
                if problems:
                    report.passed()
                else:
                    report.fail(rule_id, subject, f"声明违反 {rule_id}，但按投影对实算未发现违规")
                continue
            if section == "invalidRecords" and isinstance(entry.get("record"), dict):
                problems, undecided = _single_payload_problems(rule_id, entry["record"], doc)
                if problems is None:
                    report.cannot_decide(subject, f"ruleId={rule_id!r} 的判定器不在执行器内")
                    continue
                for reason in undecided:
                    report.cannot_decide(subject, reason)
                if problems:
                    report.passed()
                elif not undecided:
                    report.fail(rule_id, subject, f"声明违反 {rule_id}，但按 payload 实算未发现违规")
                continue
            if isinstance(entry.get("records"), list):
                check = _LIST_RULES.get(rule_id)
                if check is None:
                    report.cannot_decide(subject, f"ruleId={rule_id!r} 的判定器不在执行器内")
                    continue
                rows_by_id = {row.get("usageId"): row for row in _rows(entry["records"])}
                dangling = [
                    uid for rollup in _rollups(entry["records"])
                    for uid in _dangling_derived_ids(rollup, rows_by_id)
                ]
                if dangling:
                    report.cannot_decide(
                        subject,
                        f"derivedFrom 指向的行不在 payload 内（{', '.join(dangling)}），{rule_id} 回行校验缺输入",
                    )
                    continue
                problems = check(entry["records"])
                if problems:
                    report.passed()
                else:
                    report.fail(rule_id, subject, f"声明违反 {rule_id}，但按 payload 实算未发现违规")
                continue
            report.cannot_decide(subject, f"ruleId={rule_id!r} 的 payload 形状不认识（既无 assertion，也无 record/records）")


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------

def execute_one(path: Path, report: Report) -> None:
    name = path.name
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        report.cannot_decide(name, f"读不了：{_latest(exc)}")
        return
    if not isinstance(doc, dict):
        report.cannot_decide(name, f"顶层不是对象：{type(doc).__name__}")
        return
    report.fixtures += 1
    if _unknown_fields(doc, TOP_LEVEL_FIELDS, name, report):
        return
    for section in SECTION_FIELDS:
        for entry in doc.get(section) or []:
            if not isinstance(entry, dict):
                report.cannot_decide(f"{name} {section}", f"条目不是对象：{type(entry).__name__}")
                return

    check_digest_vectors(doc, name, report)
    check_counterexamples(doc, name, report)
    check_scenarios(doc, name, report)
    check_ledger(doc, name, report)
    check_token_estimates(doc, name, report)

    for entry in doc.get("cases") or []:
        if isinstance(entry.get("assertion"), dict):
            _assertion_entry(entry, doc, name, "cases", report)
    # invalidCases entries that carry an assertion are handled here, so they are
    # not evaluated twice.
    check_invalid_entries(doc, name, report)

    prose_rules = sorted((doc.get("rules") or {}).keys())
    if prose_rules:
        report.note(f"{name}: rules 是散文（{len(prose_rules)} 条：{', '.join(prose_rules)}），不作为断言执行")


def execute(fixtures_dir) -> Report:
    report = Report()
    directory = Path(fixtures_dir)
    if not directory.is_dir():
        report.cannot_decide(str(directory), "fixture 目录不存在")
        return report
    paths = sorted(directory.glob("*.json"))
    if not paths:
        report.cannot_decide(str(directory), "目录里没有 *.json")
        return report
    for path in paths:
        execute_one(path, report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Execute contracts/fixtures/context/*.json assertions.")
    parser.add_argument("--fixtures", default="contracts/fixtures/context", help="fixture directory")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(argv)

    report = execute(args.fixtures)
    if args.json:
        print(json.dumps({
            "fixtures": report.fixtures,
            "checks": report.checks,
            "failures": report.failures,
            "undecided": report.undecided,
            "exitCode": report.exit_code,
        }, ensure_ascii=False, indent=2))
        return report.exit_code

    print(
        f"fixtures: {report.fixtures}  assertions decided: {report.checks}  "
        f"failures: {len(report.failures)}  undecided: {len(report.undecided)}"
    )
    for item in report.failures:
        print(f"FAIL [{item['code']}] {item['subject']}: {item['detail']}")
    for item in report.undecided:
        print(f"UNDECIDED {item['subject']}: {item['reason']}")
    for note in report.notes:
        print(f"NOTE {note}")
    print(f"exit={report.exit_code}")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
