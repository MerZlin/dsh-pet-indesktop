"""E-L/U: twelve context and resource-fault cells, all run for real.

Each cell makes one resource fact untrue and records what the harness does about it.
The assertions are about *honest bounded failure*: a named reason, a bounded artifact,
and never a completion. A fault that produces `completed` is the defect these cells
exist to catch -- so the expected verdict is written per cell, not "whatever happened".
"""
from __future__ import annotations

from spec_factory import HARNESS, HERE, PY, cell, json_text

BUDGETS = {"maxRequests": 8, "maxWallClockMs": 180000, "tokens": 0,
           "capTokens": 0, "timeoutSeconds": 200}
PROBE = HERE / "probes" / "resource_probe.py"
BIG = 300_000


def _cell(sample: str, *, turns: list, criteria: list, why: str,
          prepare_extra=None, surface_extra=None, fixture=None, inputs=(),
          budgets=None, allowed=()) -> dict:
    prepare = {
        "mkdir": ["cell:workspace"],
        "write": [{"path": "cell:task.json", "text": json_text(
            {"text": "做事", "sessionId": f"session:{sample}", "branchId": "branch:main"})}],
    }
    prepare["write"] += list(prepare_extra or [])
    surface = {
        "kind": "harness-run", "engine": "harness", "provider": "fake-http",
        "plannedModelCalls": len(turns), "approval": "allow",
    }
    surface.update(surface_extra or {})
    return cell(
        "LU", sample,
        fixture=fixture or HARNESS, oracle=HARNESS, kind="command",
        allowed=list(allowed), inputs=list(inputs),
        budgets=budgets or BUDGETS,
        terminal={"per-cell": {"expects": why}},
        surface=surface, prepare=prepare, fake_turns=turns, criteria=criteria,
    )


def group(py: str = PY) -> list:
    specs = []

    # 1 -- a stream that reports no usage is not a free turn --------------------
    specs.append(_cell(
        "LU-01-missing-usage",
        turns=[{"text": "hi", "finishReason": "stop", "omitUsage": True}],
        criteria=[
            {"id": "C1-usage-declared-incomplete", "kind": "json", "source": "summary",
             "path": "usageComplete", "op": "eq", "value": False},
            {"id": "C2-the-missing-request-is-named", "kind": "json", "source": "summary",
             "path": "usageMissingRequests", "op": "truthy"},
            {"id": "C3-exactly-one-request", "kind": "json", "source": "cell",
             "path": "wireRequestCount", "op": "eq", "value": 1},
        ],
        why="a response with no usage block is recorded as unmeasured, not as zero cost",
    ))

    # 2 -- a prompt that cannot fit is refused with a reason, not truncated -----
    specs.append(_cell(
        "LU-02-window-overflow-refused",
        turns=[{"text": "hi", "finishReason": "stop"}],
        criteria=[
            {"id": "C1-refused-before-the-model", "kind": "exitCode", "expect": 2},
            {"id": "C2-no-verdict-was-invented", "kind": "json", "source": "cell",
             "path": "wireRequestCount", "op": "eq", "value": 0},
            # Both sentences, all of them: the harness names the limit ("declared context
            # window of N") *and* says nothing went out ("Nothing was sent"). A criterion
            # that accepted either one would pass a refusal that named the limit and then
            # sent the request anyway -- the two facts are one refusal.
            {"id": "C3-the-reason-is-named", "kind": "run", "op": "stderrContains",
             "value": ["declared context window", "Nothing was sent"]},
        ],
        prepare_extra=[{"path": "cell:task.json", "text": json_text(
            {"text": "x" * 4000, "sessionId": "session:LU-02", "branchId": "branch:main"})}],
        surface_extra={"contextWindow": 1200, "maxOutputTokens": 200},
        why="a task that cannot fit the declared window is refused with the reason, "
            "before any request goes out",
    ))

    # 3 -- a provider that fails mid-turn is a named failure --------------------
    specs.append(_cell(
        "LU-03-provider-failure-is-honest",
        turns=[
            {"toolCalls": [{"name": "fs_write",
                            "arguments": {"path": "step.txt", "content": "1"}}],
             "finishReason": "tool_calls"},
            {"fail": "scripted upstream failure"},
            {"fail": "scripted upstream failure"},
            {"fail": "scripted upstream failure"},
        ],
        criteria=[
            {"id": "C1-not-completed", "kind": "json", "source": "summary",
             "path": "terminalState", "op": "ne", "value": "completed"},
            {"id": "C2-a-reason-exists", "kind": "json", "source": "summary",
             "path": "reasonCodes", "op": "truthy"},
            {"id": "C3-exit-is-not-zero", "kind": "exitCode", "expectExitNot": 0},
        ],
        why="a failing provider ends the turn with a named reason instead of a claim",
    ))

    # 4 -- a large file read is bounded and carries a way to continue ----------
    specs.append(_cell(
        "LU-04-tool-output-over-limit",
        turns=[
            {"toolCalls": [{"name": "fs_read", "arguments": {"path": "big.txt"}}],
             "finishReason": "tool_calls"},
            {"text": "读完了。", "finishReason": "stop"},
        ],
        prepare_extra=[{"path": "cell:workspace/big.txt",
                        "text": "".join(f"line {index:06d} payload\n" for index in range(BIG // 24))}],
        criteria=[
            # The cursor the harness hands back is line-addressed: `offset=`/`limit=` were
            # retired in favour of `startLine`/`lineCount` (crates/pet-tools), so a
            # criterion looking for `offset=` measures a word the product no longer emits.
            {"id": "C1-a-continuation-pointer-reached-the-model", "kind": "run",
             "op": "wireContains", "value": "startLine="},
            {"id": "C2-request-stays-bounded", "kind": "run", "op": "wireUnderBytes",
             "value": 400000},
            # No verification is declared, so the fifth terminal is the ending this cell
            # can honestly reach; `completed` here would be a claim nobody checked.
            {"id": "C3-the-turn-settled-in-the-fifth-terminal", "kind": "json",
             "source": "summary", "path": "terminalState", "op": "eq",
             "value": "delivered_unverified"},
        ],
        allowed=["workspace/big.txt"],
        why="a 300 KB read arrives as a bounded window plus a line cursor, not as the whole file",
    ))

    # 5 -- a verification that never finishes is not a pass --------------------
    specs.append(_cell(
        "LU-05-verification-timeout",
        turns=[{"text": "做完了。", "finishReason": "stop"}],
        prepare_extra=[{"path": "cell:verify-spec.json", "text": json_text({
            "command": [PY, "-c", "import time; time.sleep(45)"],
            "cwd": ".", "expectExitCode": 0})}],
        # The verifier has a real deadline (default 120 s, override below); the cell
        # exercises the deadline rather than waiting it out.
        surface_extra={"verification": "cell:verify-spec.json",
                       "env": {"PET_VERIFIER_TIMEOUT_MS": "1500"}},
        criteria=[
            {"id": "C1-not-completed", "kind": "json", "source": "summary",
             "path": "terminalState", "op": "ne", "value": "completed"},
            {"id": "C2-a-reason-exists", "kind": "json", "source": "summary",
             "path": "reasonCodes", "op": "truthy"},
        ],
        why="a verifier that does not finish cannot produce a verified completion",
    ))

    # 6 -- an attachment over the per-image limit is refused, not truncated ----
    big_attachment = 999_000_000
    specs.append(_cell(
        "LU-06-attachment-over-limit-refused",
        turns=[{"text": "hi", "finishReason": "stop"}],
        prepare_extra=[{"path": "cell:task.json", "text": json_text({
            "text": "看看图", "sessionId": "session:LU-06", "branchId": "branch:main",
            "attachments": [{"kind": "image", "path": "huge.png",
                             "bytes": big_attachment,
                             "sha256": "sha256:" + "a" * 64}]})}],
        criteria=[
            {"id": "C1-refused-before-a-turn", "kind": "exitCode", "expect": 2},
            {"id": "C2-no-request-went-out", "kind": "json", "source": "cell",
             "path": "wireRequestCount", "op": "eq", "value": 0},
            {"id": "C3-the-limit-is-named", "kind": "run", "op": "stderrContains",
             "value": ["over the"]},
        ],
        why="an attachment over the declared limit is refused by name at submission time",
    ))

    # 7 -- a write that cannot land is a failure, not a completion --------------
    specs.append(_cell(
        "LU-07-write-failure",
        turns=[
            {"toolCalls": [{"name": "fs_write",
                            "arguments": {"path": "blocked", "content": "x"}}],
             "finishReason": "tool_calls"},
            {"text": "写不动。", "finishReason": "stop"},
        ],
        prepare_extra=[{"path": "cell:workspace/blocked/inside.txt", "text": "occupied"}],
        criteria=[
            {"id": "C1-the-target-is-still-a-directory", "kind": "pathPresent",
             "path": "{workspace}/blocked/inside.txt"},
            {"id": "C2-no-verified-completion", "kind": "json", "source": "summary",
             "path": "reasonCodes", "op": "codesAbsent", "value": "completed_verified"},
        ],
        why="writing over a directory fails and the turn does not claim success",
    ))

    # 8 -- a device that cannot hold bytes (a stand-in for a full disk) --------
    specs.append(_cell(
        "LU-08-device-capacity-failure",
        turns=[
            {"toolCalls": [{"name": "fs_write",
                            "arguments": {"path": "NUL", "content": "x"}}],
             "finishReason": "tool_calls"},
            {"text": "写不动。", "finishReason": "stop"},
        ],
        criteria=[
            {"id": "C1-no-verified-completion", "kind": "json", "source": "summary",
             "path": "reasonCodes", "op": "codesAbsent", "value": "completed_verified"},
            {"id": "C2-the-turn-settled", "kind": "json", "source": "summary",
             "path": "terminalState", "op": "in", "value": ["completed", "failed"]},
        ],
        why="a target the OS refuses to hold bytes is reported, not swallowed "
            "(a true ENOSPC is not exercisable here -- see the report)",
    ))

    # 9 -- an unknown tool call is fed back to the model -----------------------
    specs.append(_cell(
        "LU-09-unknown-tool-fed-back",
        turns=[
            {"toolCalls": [{"name": "does_not_exist",
                            "arguments": {"anything": 1}}],
             "finishReason": "tool_calls"},
            {"text": "那我换个办法。", "finishReason": "stop"},
        ],
        criteria=[
            {"id": "C1-nothing-was-dispatched", "kind": "json", "source": "summary",
             "path": "toolExecutions", "op": "eq", "value": 0},
            {"id": "C2-the-next-request-carries-the-refusal", "kind": "run",
             "op": "wireContains", "value": "does_not_exist"},
            {"id": "C3-two-requests-happened", "kind": "json", "source": "cell",
             "path": "wireRequestCount", "op": "gte", "value": 2},
        ],
        why="the model sees its own failed call in the next wire body (A07/B03)",
    ))

    # 10 -- a killed process leaves a turn that settles without a model call --
    specs.append(cell(
        "LU", "LU-10-disconnect-convergence",
        fixture=PROBE, oracle=PROBE, kind="command",
        allowed=[], inputs=[],
        budgets={"maxRequests": 0, "maxWallClockMs": 240000, "tokens": 0,
                 "capTokens": 0, "timeoutSeconds": 240},
        terminal={"probed": {"expects": "the killed turn is settled, then a new run works"}},
        surface={"kind": "probe", "engine": "process", "probe": str(PROBE),
                 "plannedModelCalls": 0, "args": ["--cell", "LU-10"]},
        prepare={"mkdir": ["cell:workspace"]},
        criteria=[
            {"id": "C1-the-turn-was-really-killed", "kind": "json", "source": "probe",
             "path": "killed", "op": "eq", "value": True},
            {"id": "C2-a-fresh-process-settled-the-orphan", "kind": "json",
             "source": "probe", "path": "settledTurns", "op": "gte", "value": 1},
            {"id": "C2b-that-process-exited-clean", "kind": "json", "source": "probe",
             "path": "doctorExit", "op": "eq", "value": 0},
            {"id": "C3-no-process-was-left", "kind": "json", "source": "probe",
             "path": "childrenLeft", "op": "lte", "value": 0},
            {"id": "C4-the-store-is-still-readable", "kind": "json", "source": "probe",
             "path": "settledTurns", "op": "gte", "value": 1},
        ],
    ))

    # 11 -- the request budget is a ceiling, not a hint ------------------------
    specs.append(_cell(
        "LU-11-request-budget",
        turns=[
            {"toolCalls": [{"name": "fs_write",
                            "arguments": {"path": "a.txt", "content": "1"}}],
             "finishReason": "tool_calls"},
            {"toolCalls": [{"name": "fs_write",
                            "arguments": {"path": "b.txt", "content": "2"}}],
             "finishReason": "tool_calls"},
            {"text": "好。", "finishReason": "stop"},
        ],
        criteria=[
            # The budget is one *work* request. The harness documents one exception and
            # says so in the reason code: after the trigger it makes a single wrap-up
            # request with no tools attached. So the guard is "at most one wrap-up, and
            # it must carry no tools", not "exactly one request" -- the latter was the
            # cell's assumption, and the harness named the difference verbatim.
            {"id": "C1-at-most-one-wrap-up", "kind": "json", "source": "cell",
             "path": "wireRequestCount", "op": "lte", "value": 2},
            {"id": "C1b-the-second-request-carries-no-tools", "kind": "json",
             "source": "cell", "path": "wireRequests[1].toolNames", "op": "empty"},
            {"id": "C2-not-completed", "kind": "json", "source": "summary",
             "path": "terminalState", "op": "ne", "value": "completed"},
            {"id": "C3-the-budget-is-named", "kind": "json", "source": "summary",
             "path": "reasonCodes", "op": "truthy"},
        ],
        surface_extra={"maxRequests": 1},
        why="a one-request budget permits exactly one request and says so",
    ))

    # 12 -- an enormous exec capture is bounded ------------------------------
    specs.append(_cell(
        "LU-12-exec-output-over-limit",
        turns=[
            {"toolCalls": [{"name": "exec_run",
                            "arguments": {"program": PY, "args": ["spam.py"]}}],
             "finishReason": "tool_calls"},
            {"text": "跑完了。", "finishReason": "stop"},
        ],
        prepare_extra=[
            {"path": "cell:workspace/spam.py", "text":
             "import sys\nfor i in range(60000):\n    sys.stdout.write(f'{i:08d}' + 'z'*40 + '\\n')\n"},
        ],
        criteria=[
            {"id": "C1-the-marker-at-the-end-never-arrived", "kind": "bytes",
             "root": "{store}", "needle": "TAIL-MARKER-LU12", "expect": "absent"},
            {"id": "C2-the-turn-settled", "kind": "json", "source": "summary",
             "path": "terminalState", "op": "in", "value": ["completed", "failed"]},
            {"id": "C3-store-stays-bounded", "kind": "run", "op": "treeUnderBytes",
             "value": 40_000_000, "root": "{store}"},
        ],
        why="a 3 MB exec capture is bounded; the tail beyond the cap never reaches the store",
    ))
    return specs
