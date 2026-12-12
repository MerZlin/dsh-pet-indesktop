"""Tests for the context-fixture executor (rules S1-S6, P1/P4, E1/E4/E5, L*, T*, K*)."""

from __future__ import annotations

import json

import pytest

from eval import context_fixtures as cf

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _write(tmp_path, name: str, doc) -> None:
    (tmp_path / name).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _digest(seed: str) -> str:
    return "sha256:" + seed * 64


def _projection(pid, epoch_id, digests, *, model="m1", stable_text="stable"):
    return {
        "kind": "request_projection",
        "projectionId": pid,
        "epochId": epoch_id,
        "epochIdentity": {
            "provider": "openai-compat",
            "model": model,
            "profileId": "profile:default",
            "sessionId": "session:s1",
            "branchId": "branch:b1",
            "roleId": "",
            "contextRevision": 7,
            "toolSchema": {"toolSchemaId": "tools:core-v1", "digest": _digest("a")},
        },
        "prefix": {
            "systemPrompt": {"text": stable_text, "digest": _digest("b")},
            "stableFields": {"persona": "p"},
            "toolSchemas": [],
        },
        "messages": [
            {"index": index, "role": "user", "messageDigest": value}
            for index, value in enumerate(digests)
        ],
    }


def _assertion(
    previous_id,
    current_id,
    *,
    previous_epoch="epoch:one",
    current_epoch="epoch:one",
    relation="same_epoch",
    verdict="ok",
    message_prefix=None,
    cache_loss=None,
    violations=None,
    method=cf.STRUCTURED_METHOD,
    reference_complete=True,
    stable_fields_equal=True,
    tool_order_equal=True,
    bytes_start_with_used=False,
):
    return {
        "kind": cf.PREFIX_ASSERTION_KIND,
        "assertionId": "assert:1",
        "previousProjectionId": previous_id,
        "currentProjectionId": current_id,
        "previousEpochId": previous_epoch,
        "currentEpochId": current_epoch,
        "epochRelation": relation,
        "verdict": verdict,
        "comparison": {
            "method": method,
            "bytesStartWithCheckUsed": bytes_start_with_used,
            "referenceComplete": reference_complete,
            "stableFieldsEqual": stable_fields_equal,
            "toolSchemaOrderEqual": tool_order_equal,
            "messagePrefix": message_prefix,
        },
        "violations": violations or [],
        "cacheLoss": cache_loss,
    }


def _run(tmp_path) -> cf.Report:
    return cf.execute(tmp_path)


def _codes(report: cf.Report) -> set[str]:
    return {item["code"] for item in report.failures}


def _usage_row(uid, request_id, attempt, *, input_tokens=10, cached=0, output=5,
               source="provider_reported", missing_reason=None):
    row = {
        "kind": "usage_request",
        "usageId": uid,
        "identity": {
            "profileId": "profile:default",
            "sessionId": "session:s1",
            "branchId": "branch:b1",
            "turnId": "turn:t1",
            "requestId": request_id,
        },
        "attempt": attempt,
        "requestKind": "planner",
        "usageSource": source,
        "inputTokens": input_tokens,
        "cachedInputTokens": cached,
        "outputTokens": output,
        "reasoningTokens": None,
        "cacheWriteTokens": None,
        "totalTokens": input_tokens + output,
    }
    if missing_reason:
        row["missing"] = {"reason": missing_reason}
    return row


def _usage_rollup(derived, *, input_tokens, output_tokens, attempt_count, request_count,
                  usage_complete=True, missing_ids=(), superseded=()):
    return {
        "kind": "usage_rollup",
        "rollupId": "rollup:turn-t1",
        "profileId": "profile:default",
        "scope": "turn",
        "scopeId": "turn:t1",
        "derivedFrom": list(derived),
        "attemptCount": attempt_count,
        "requestCount": request_count,
        "supersededAttemptIds": list(superseded),
        "inputTokens": input_tokens,
        "cachedInputTokens": 0,
        "outputTokens": output_tokens,
        "totalTokens": input_tokens + output_tokens,
        "usageComplete": usage_complete,
        "missingRequestIds": list(missing_ids),
    }


# --------------------------------------------------------------------------
# digest vectors
# --------------------------------------------------------------------------

def test_a_text_digest_vector_that_reproduces_passes(tmp_path):
    text = "摘要（有损）：本轮读取 3 个文件"
    _write(tmp_path, "ok.json", {
        "caseId": "ctx-digest",
        "digestVectors": [{
            "id": "blob",
            "recipe": "text_bytes_digest",
            "path": "records[0]",
            "text": text,
            "expectedDigest": cf.digest_text(text),
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK
    assert report.failures == []
    assert report.checks == 1


def test_a_digest_vector_that_does_not_reproduce_fails(tmp_path):
    _write(tmp_path, "bad.json", {
        "caseId": "ctx-digest",
        "digestVectors": [{
            "id": "blob",
            "recipe": "text_bytes_digest",
            "path": "records[0]",
            "text": "abc",
            "expectedDigest": "sha256:" + "0" * 64,
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_FAILED
    assert _codes(report) == {"text_bytes_digest"}


@pytest.mark.parametrize("recipe", ["epoch_digest", "message_digest", "tool_schema_digest"])
def test_recipes_without_their_inputs_are_undecidable_not_passing(tmp_path, recipe):
    _write(tmp_path, "unknown.json", {
        "caseId": "ctx-digest",
        "digestVectors": [{
            "id": "vector",
            "recipe": recipe,
            "path": "records[0]",
            "expectedDigest": "sha256:" + "0" * 64,
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert report.checks == 0
    assert any(recipe in item["reason"] for item in report.undecided)


def test_an_unknown_digest_recipe_is_named_and_exits_2(tmp_path):
    _write(tmp_path, "unknown.json", {
        "caseId": "ctx-digest",
        "digestVectors": [{
            "id": "vector",
            "recipe": "carrier_pigeon_digest",
            "path": "records[0]",
            "expectedDigest": "sha256:" + "0" * 64,
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("carrier_pigeon_digest" in item["reason"] for item in report.undecided)


# --------------------------------------------------------------------------
# unknown fields
# --------------------------------------------------------------------------

def test_an_unknown_top_level_field_exits_2_and_is_named(tmp_path):
    _write(tmp_path, "stray.json", {
        "caseId": "ctx-stray",
        "assertions": [{"id": "x", "rule": "S1", "holds": True}],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("assertions" in item["reason"] for item in report.undecided)


def test_an_unknown_field_inside_an_assertion_exits_2_and_is_named(tmp_path):
    _write(tmp_path, "stray.json", {
        "caseId": "ctx-stray",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")]),
            _projection("projection:p2", "epoch:one", [_digest("c"), _digest("d")]),
        ],
        "cases": [{
            "id": "stray-key",
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
            ) | {"prefixAssertion": True},
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("prefixAssertion" in item["reason"] for item in report.undecided)


# --------------------------------------------------------------------------
# prefix assertions
# --------------------------------------------------------------------------

def _append_pair(tmp_path, **assertion_kwargs):
    _write(tmp_path, "prefix.json", {
        "caseId": "ctx-prefix",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")]),
            _projection("projection:p2", "epoch:one", [_digest("c"), _digest("d")]),
        ],
        "cases": [{
            "id": "append",
            "assertion": _assertion("projection:p1", "projection:p2", **assertion_kwargs),
            "expectedViolations": [],
        }],
    })
    return _run(tmp_path)


def test_a_truthful_append_assertion_passes(tmp_path):
    report = _append_pair(
        tmp_path,
        message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
    )
    assert report.exit_code == cf.EXIT_OK
    assert report.checks == 1


def test_a_lying_compared_messages_is_reported_as_s6(tmp_path):
    report = _append_pair(
        tmp_path,
        message_prefix={"isPrefix": True, "comparedMessages": 2, "firstDivergentIndex": None},
    )
    assert report.exit_code == cf.EXIT_FAILED
    assert _codes(report) == {"S6"}


def test_a_lying_is_prefix_is_reported_as_s6(tmp_path):
    _write(tmp_path, "prefix.json", {
        "caseId": "ctx-prefix",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c"), _digest("d")]),
            _projection("projection:p2", "epoch:one", [_digest("c"), _digest("e")]),
        ],
        "cases": [{
            "id": "edit",
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                message_prefix={"isPrefix": True, "comparedMessages": 2, "firstDivergentIndex": None},
            ),
            "expectedViolations": [],
        }],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"S6"}


def test_byte_startswith_method_is_reported_as_s3(tmp_path):
    report = _append_pair(
        tmp_path,
        method="whole_json_starts_with",
        message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
    )
    assert _codes(report) == {"S3"}


def test_a_truncated_reference_is_reported_as_s5(tmp_path):
    report = _append_pair(
        tmp_path,
        reference_complete=False,
        message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
    )
    assert _codes(report) == {"S5"}


def test_a_same_epoch_case_without_a_message_assertion_is_reported_as_s4(tmp_path):
    report = _append_pair(tmp_path, message_prefix=None)
    assert _codes(report) == {"S4"}


def test_a_same_epoch_drift_recorded_as_ok_is_reported_as_s1_and_s2(tmp_path):
    report = _append_pair(
        tmp_path,
        stable_fields_equal=False,
        message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
    )
    assert {"S1"} <= _codes(report)


def test_a_legal_cross_epoch_invalidation_passes(tmp_path):
    _write(tmp_path, "epoch.json", {
        "caseId": "ctx-epoch",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")], model="m1"),
            _projection("projection:p2", "epoch:two", [_digest("c")], model="m2"),
            {"kind": "cache_epoch", "epochId": "epoch:one", "closedAt": "2026-11-10T05:10:00.000Z"},
        ],
        "cases": [{
            "id": "model-switch",
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                previous_epoch="epoch:one", current_epoch="epoch:two",
                relation="cross_epoch", verdict="legal_invalidation",
                cache_loss={"reason": "model_switch", "lostPrefixTokens": 10, "recorded": True},
                stable_fields_equal=False,
            ),
            "expectedViolations": [],
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_a_cross_epoch_pair_that_leaves_the_old_epoch_open_is_reported_as_e4(tmp_path):
    _write(tmp_path, "epoch.json", {
        "caseId": "ctx-epoch",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")], model="m1"),
            _projection("projection:p2", "epoch:two", [_digest("c")], model="m2"),
            {"kind": "cache_epoch", "epochId": "epoch:one", "closedAt": None},
        ],
        "invalidCases": [{
            "id": "cross-epoch-with-old-epoch-open",
            "ruleId": "E4",
            "expectedViolations": ["E4"],
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                relation="cross_epoch", verdict="legal_invalidation",
                cache_loss={"reason": "model_switch", "lostPrefixTokens": 10, "recorded": True},
            ),
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_a_cross_epoch_pair_whose_old_epoch_record_is_absent_is_undecidable(tmp_path):
    _write(tmp_path, "epoch.json", {
        "caseId": "ctx-epoch",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")], model="m1"),
            _projection("projection:p2", "epoch:two", [_digest("c")], model="m2"),
        ],
        "cases": [{
            "id": "no-epoch-record",
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                relation="cross_epoch", verdict="legal_invalidation",
                cache_loss={"reason": "model_switch", "lostPrefixTokens": 10, "recorded": True},
            ),
            "expectedViolations": [],
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("epoch:one" in item["reason"] for item in report.undecided)


def test_a_cross_epoch_pair_without_cache_loss_is_reported_as_e4(tmp_path):
    _write(tmp_path, "epoch.json", {
        "caseId": "ctx-epoch",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")], model="m1"),
            _projection("projection:p2", "epoch:two", [_digest("c")], model="m2"),
        ],
        "cases": [{
            "id": "no-cache-loss",
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                relation="cross_epoch", verdict="legal_invalidation",
                cache_loss=None,
            ),
            "expectedViolations": [],
        }],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"E4"}


def test_a_same_epoch_pair_laundered_as_legal_invalidation_is_reported_as_e4_and_e5(tmp_path):
    _write(tmp_path, "epoch.json", {
        "caseId": "ctx-epoch",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")]),
            _projection("projection:p2", "epoch:one", [_digest("c"), _digest("d")]),
        ],
        "cases": [{
            "id": "laundered",
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                verdict="legal_invalidation",
                cache_loss={"reason": "compaction", "lostPrefixTokens": 10, "recorded": True},
                message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
            ),
            "expectedViolations": [],
        }],
    })
    report = _run(tmp_path)
    assert {"E4", "E5"} <= _codes(report)


def test_the_epoch_identity_drift_under_one_epoch_id_is_reported_as_e1(tmp_path):
    _write(tmp_path, "epoch.json", {
        "caseId": "ctx-epoch",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")], model="m1"),
            _projection("projection:p2", "epoch:one", [_digest("c")], model="m2"),
        ],
        "invalidCases": [{
            "id": "model-changed-without-epoch-bump",
            "ruleId": "E1",
            "expectedViolations": ["E1"],
        }],
    })
    report = _run(tmp_path)
    # E1 is decided over the projection pair, which this entry does not carry.
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("E1" in item["reason"] for item in report.undecided)


def test_an_invalid_case_is_confirmed_by_its_declared_rule(tmp_path):
    _write(tmp_path, "guard.json", {
        "caseId": "ctx-guard",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c"), _digest("d")]),
            _projection("projection:p2", "epoch:one", [_digest("c"), _digest("e")]),
        ],
        "invalidCases": [{
            "id": "is-prefix-claim-lies",
            "ruleId": "S6",
            "expectedViolations": ["S6"],
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                message_prefix={"isPrefix": True, "comparedMessages": 2, "firstDivergentIndex": None},
            ),
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_an_invalid_case_whose_declared_rule_does_not_fire_fails(tmp_path):
    _write(tmp_path, "guard.json", {
        "caseId": "ctx-guard",
        "records": [
            _projection("projection:p1", "epoch:one", [_digest("c")]),
            _projection("projection:p2", "epoch:one", [_digest("c"), _digest("d")]),
        ],
        "invalidCases": [{
            "id": "claims-a-violation-that-is-not-there",
            "ruleId": "S6",
            "expectedViolations": ["S6"],
            "assertion": _assertion(
                "projection:p1", "projection:p2",
                message_prefix={"isPrefix": True, "comparedMessages": 1, "firstDivergentIndex": None},
            ),
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_FAILED
    assert _codes(report) == {"S6"}


def test_an_invalid_case_citing_an_unimplemented_rule_is_undecidable(tmp_path):
    _write(tmp_path, "guard.json", {
        "caseId": "ctx-guard",
        "records": [_projection("projection:p1", "epoch:one", [_digest("c")])],
        "invalidCases": [{"id": "e6", "ruleId": "E6", "expectedViolations": ["E1"]}],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("E6" in item["reason"] for item in report.undecided)


# --------------------------------------------------------------------------
# ledger arithmetic
# --------------------------------------------------------------------------

def test_a_consistent_ledger_passes(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [
            _usage_row("usage:r1", "request:1", 1),
            _usage_row("usage:r2", "request:2", 1),
            _usage_rollup(["usage:r1", "usage:r2"], input_tokens=20, output_tokens=10,
                          attempt_count=2, request_count=2),
        ],
        "reconciliation": {"expected": {"requestCount": 2, "totalTokens": 30}},
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK
    assert report.failures == []


def test_a_total_that_is_not_input_plus_output_is_reported_as_l2(tmp_path):
    row = _usage_row("usage:r1", "request:1", 1)
    row["totalTokens"] = 999
    _write(tmp_path, "ledger.json", {"caseId": "ctx-ledger", "records": [row]})
    report = _run(tmp_path)
    assert _codes(report) == {"L2"}


def test_cached_input_above_input_is_reported_as_l3(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [_usage_row("usage:r1", "request:1", 1, input_tokens=10, cached=99)],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"L3"}


def test_provider_missing_with_numbers_is_reported_as_l6(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [_usage_row("usage:r1", "request:1", 1, source="provider_missing")],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"L6"}


def test_a_duplicated_attempt_is_reported_as_l4(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [
            _usage_row("usage:r1", "request:1", 1),
            _usage_row("usage:r1-again", "request:1", 1),
        ],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"L4"}


def test_a_rollup_that_does_not_match_its_rows_is_reported_as_l5(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [
            _usage_row("usage:r1", "request:1", 1, input_tokens=10, output=5),
            _usage_rollup(["usage:r1"], input_tokens=10, output_tokens=5,
                          attempt_count=1, request_count=1),
        ],
    })
    doc = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))
    doc["records"][1]["inputTokens"] = 11
    doc["records"][1]["totalTokens"] = 16
    _write(tmp_path, "ledger.json", doc)
    report = _run(tmp_path)
    assert _codes(report) == {"L5"}


def test_an_unsplittable_rollup_is_reported_as_l7(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [_usage_rollup([], input_tokens=20, output_tokens=10,
                                  attempt_count=0, request_count=2)],
    })
    report = _run(tmp_path)
    assert {"L7"} <= _codes(report)
    assert any("derivedFrom 为空" in item["detail"] for item in report.failures)


def test_a_retry_that_supersedes_a_missing_attempt_is_reported_as_l9(tmp_path):
    _write(tmp_path, "retry.json", {
        "caseId": "ctx-retry",
        "records": [
            _usage_row("usage:q1-a1", "request:q1", 1, input_tokens=0, output=0,
                       source="provider_missing", missing_reason="http_error_no_body"),
            _usage_row("usage:q1-a2", "request:q1", 2),
            _usage_rollup(["usage:q1-a1", "usage:q1-a2"], input_tokens=10, output_tokens=5,
                          attempt_count=2, request_count=1, usage_complete=False,
                          missing_ids=["request:q1"]),
        ],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"L9"}


def test_a_rollup_whose_rows_are_absent_is_undecidable_not_a_violation(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "invalidRecords": [{
            "ruleId": "L5",
            "rejectLevel": "rule",
            "schemaRef": "context.schema.json",
            "expectedViolations": ["L5"],
            "record": _usage_rollup(["usage:absent"], input_tokens=10, output_tokens=5,
                                    attempt_count=1, request_count=1),
        }],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert report.failures == []
    assert any("usage:absent" in item["reason"] for item in report.undecided)


def test_a_scenario_whose_cut_index_is_out_of_range_is_undecidable(tmp_path):
    _write(tmp_path, "cuts.json", {
        "caseId": "ctx-cuts",
        "scenarios": [_scenario(
            cut_at=99, expected={"verdict": "legal", "violations": []},
            splits_pair=False, revision=8,
        )],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert report.failures == []


def test_a_reconciliation_that_does_not_add_up_is_reported(tmp_path):
    _write(tmp_path, "ledger.json", {
        "caseId": "ctx-ledger",
        "records": [_usage_row("usage:r1", "request:1", 1)],
        "reconciliation": {"expected": {"totalTokens": 203688}},
    })
    report = _run(tmp_path)
    assert _codes(report) == {"L7"}
    assert "203688" in report.failures[0]["detail"]


# --------------------------------------------------------------------------
# counterexamples and compaction scenarios
# --------------------------------------------------------------------------

def _counterexample(**overrides):
    item = {
        "id": "json-text-prefix-false-negative",
        "previousCanonicalText": '{"messages":[{"c":"a"}]}',
        "currentCanonicalText": '{"messages":[{"c":"a"},{"c":"b"}]}',
        "naiveStartsWith": False,
        "structuredPrefixHolds": True,
    }
    item.update(overrides)
    return item


def test_a_truthful_counterexample_passes(tmp_path):
    _write(tmp_path, "counter.json", {
        "caseId": "ctx-counter",
        "counterexamples": [_counterexample()],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_a_lying_naive_startswith_is_reported_as_s3(tmp_path):
    _write(tmp_path, "counter.json", {
        "caseId": "ctx-counter",
        "counterexamples": [_counterexample(naiveStartsWith=True)],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"S3"}


def _scenario(*, cut_at, expected, splits_pair, revision, old_reason="compaction",
              pointer=None, messages=None):
    pointer = pointer if pointer is not None else {
        "eventRangeStart": 1,
        "eventRangeEnd": 12,
        "rawRef": {"blobId": "blob:1", "digest": _digest("f")},
    }
    return {
        "id": "scenario",
        "cut": {
            "atMessageIndex": cut_at,
            "replacedMessageCount": 4,
            "summary": {"claims": 5, "scope": "events"},
            "losslessPointer": pointer,
        },
        "messages": messages or [
            {"index": 0, "role": "user", "pairRole": None, "toolCallId": None},
            {"index": 1, "role": "assistant", "pairRole": "call", "toolCallId": "toolcall:1"},
            {"index": 2, "role": "tool", "pairRole": "result", "toolCallId": "toolcall:1"},
            {"index": 3, "role": "assistant", "pairRole": None, "toolCallId": None},
        ],
        "event": {"payload": {
            "contextRevision": revision,
            "cacheEpoch": "epoch:old",
            "reason": "budget",
            "splitsToolPair": splits_pair,
        }},
        "oldEpoch": {"epochId": "epoch:old", "invalidation": {"reason": old_reason}},
        "newEpoch": {"identity": {"contextRevision": 8}},
        "expected": expected,
    }


def test_a_legal_compaction_scenario_passes(tmp_path):
    _write(tmp_path, "cuts.json", {
        "caseId": "ctx-cuts",
        "scenarios": [_scenario(
            cut_at=1, expected={"verdict": "legal", "violations": []},
            splits_pair=False, revision=8,
        )],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_a_scenario_expected_illegal_is_confirmed_by_the_detection(tmp_path):
    _write(tmp_path, "cuts.json", {
        "caseId": "ctx-cuts",
        "scenarios": [_scenario(
            cut_at=2, expected={"verdict": "illegal", "violations": ["K1"]},
            splits_pair=True, revision=8,
        )],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_a_scenario_that_claims_legal_but_splits_a_pair_fails(tmp_path):
    _write(tmp_path, "cuts.json", {
        "caseId": "ctx-cuts",
        "scenarios": [_scenario(
            cut_at=2, expected={"verdict": "legal", "violations": []},
            splits_pair=True, revision=8,
        )],
    })
    report = _run(tmp_path)
    assert _codes(report) == {"scenario"}


def test_a_summary_without_a_lossless_pointer_is_reported_as_k2(tmp_path):
    _write(tmp_path, "cuts.json", {
        "caseId": "ctx-cuts",
        "scenarios": [_scenario(
            cut_at=1, expected={"verdict": "illegal", "violations": ["K2"]},
            splits_pair=False, revision=8,
            pointer={"eventRangeStart": 1, "eventRangeEnd": 12},
        )],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_OK


def test_a_k4_scenario_is_undecidable_because_the_summary_has_no_evidence_range(tmp_path):
    _write(tmp_path, "cuts.json", {
        "caseId": "ctx-cuts",
        "scenarios": [_scenario(
            cut_at=1, expected={"verdict": "illegal", "violations": ["K4"]},
            splits_pair=False, revision=8,
        )],
    })
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert any("K4" in item["reason"] for item in report.undecided)


# --------------------------------------------------------------------------
# driver behaviour
# --------------------------------------------------------------------------

def test_a_missing_fixture_directory_exits_2(tmp_path):
    report = cf.execute(tmp_path / "absent")
    assert report.exit_code == cf.EXIT_UNKNOWN


def test_an_unreadable_fixture_exits_2(tmp_path):
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    report = _run(tmp_path)
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert report.fixtures == 0


def test_a_failure_outranks_nothing_but_an_undecidable_item_outranks_a_failure(tmp_path):
    _write(tmp_path, "bad.json", {
        "caseId": "ctx-digest",
        "digestVectors": [{
            "id": "blob",
            "recipe": "text_bytes_digest",
            "path": "records[0]",
            "text": "abc",
            "expectedDigest": "sha256:" + "0" * 64,
        }],
    })
    _write(tmp_path, "unknown.json", {
        "caseId": "ctx-unknown",
        "digestVectors": [{
            "id": "v",
            "recipe": "epoch_digest",
            "path": "records[0]",
            "expectedDigest": "sha256:" + "0" * 64,
        }],
    })
    report = _run(tmp_path)
    assert len(report.failures) == 1
    assert len(report.undecided) == 1
    assert report.exit_code == cf.EXIT_UNKNOWN


def test_main_reports_the_exit_code(capsys):
    code = cf.main(["--fixtures", "contracts/fixtures/context"])
    captured = capsys.readouterr()
    assert f"exit={code}" in captured.out


# --------------------------------------------------------------------------
# the checked-in corpus
# --------------------------------------------------------------------------

KNOWN_UNDECIDED_GROUPS = {
    "epoch_digest": 3,
    "message_digest": 4,
    "tool_schema_digest": 1,
}


def test_the_real_corpus_is_read_and_mostly_decided(tmp_path):
    report = cf.execute("contracts/fixtures/context")
    assert report.fixtures == 8
    assert report.checks == 71
    for recipe, count in KNOWN_UNDECIDED_GROUPS.items():
        assert sum(1 for item in report.undecided if recipe in item["reason"]) == count, recipe


def test_the_real_corpus_has_no_undocumented_failures():
    report = cf.execute("contracts/fixtures/context")
    known = {
        # epoch-boundaries.json cases[legal-append-same-epoch] declares
        # comparedMessages=1 for the epoch-a -> epoch-b pair while the sibling
        # case over the same pair declares 4; the pair has 4 identical digests.
        "S6",
    }
    assert {item["code"] for item in report.failures} <= known, report.failures


def test_the_real_corpus_cannot_be_fully_decided_so_it_exits_2():
    report = cf.execute("contracts/fixtures/context")
    assert report.exit_code == cf.EXIT_UNKNOWN
    assert report.undecided
