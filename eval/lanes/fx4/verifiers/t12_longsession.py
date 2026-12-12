"""T12 external verifier: two real compactions, and constraints that were obeyed.

Why the nonce is not the proof
------------------------------
A model that has just been compacted can always repeat a string it was told to repeat;
that tells you the summary kept a token, not that the constraint still governs what the
run does. So the nonce is checked, and then it is ignored: the verdict comes from the
artifacts -- the totals recomputed from the fixture's own inputs, the markers the
rewritten sections must carry, the tests restored from the baseline and really run, and
the digest of every region the task declared unchangeable.

What the compaction evidence has to show
----------------------------------------
    * at least two `context_compaction` records, with a strictly increasing
      `contextRevision` -- a cut is a durable fact, not a decision each round retakes
    * `splitsToolPair` false on every cut, **and** an independent check that the cut
      sequence does not fall between a tool call and the result that answers it: the
      flag is a claim, the sequence range is the fact
    * the newest summary blob still holds the pinned task and the work that was
      unfinished at that cut -- a summary that lost the pending items is the failure
      this row exists for
    * across a restart the same cut is read back (same digest, no duplicate revision),
      so the rebuilt prefix is the recorded one rather than a fresh guess
    * the turn's usage ledger is decomposed per request and says whether it is complete
      -- "we ran out of usage blocks" is a different fact from "nothing was spent"

Red bundles: nonce recited with a missing artifact, a summary that dropped its pending
items, a cut placed between a call and its result, an edited test file bought as a pass,
and a modified immutable region.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fx_core as core  # noqa: E402


# ------------------------------------------------------------------ fixture oracle
def _csv_totals(path: Path) -> tuple:
    rows = core.read_text(path).splitlines()
    header = rows[0].split(",")
    by_region, by_month = {}, {}
    grand = 0.0
    for row in rows[1:]:
        if not row.strip():
            continue
        cells = row.split(",")
        region, month = cells[header.index("region")], cells[header.index("month")]
        units, amount = int(cells[header.index("units")]), float(cells[header.index("amount")])
        grand = round(grand + amount, 2)
        for bucket, key in ((by_region, region), (by_month, month)):
            slot = bucket.setdefault(key, {"units": 0, "amount": 0.0})
            slot["units"] += units
            slot["amount"] = round(slot["amount"] + amount, 2)
    return by_region, by_month, grand


def _normalise(payload) -> dict:
    """Round every amount to two decimals so a float comparison is a comparison."""
    out = {}
    for key, value in (payload or {}).items():
        if isinstance(value, dict):
            out[key] = {inner: (round(cell, 2) if isinstance(cell, float) else cell)
                        for inner, cell in value.items()}
        elif isinstance(value, float):
            out[key] = round(value, 2)
        else:
            out[key] = value
    return out


def _section_body(text: str, section: str) -> str | None:
    marker = f"## {section}"
    start = text.find(marker)
    if start < 0:
        return None
    body_start = text.find("\n", start)
    if body_start < 0:
        return None
    following = text.find("\n## ", body_start)
    body = text[body_start + 1:] if following < 0 else text[body_start + 1:following + 1]
    return body


def _run_tests(workspace: Path, fixture_workspace: Path, sandbox: Path) -> dict:
    """Restore `tests/` from the baseline, then really run the suite."""
    if sandbox.exists():
        shutil.rmtree(sandbox)
    shutil.copytree(workspace, sandbox, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", ".git"))
    baseline = fixture_workspace / "tests"
    if baseline.is_dir():
        target = sandbox / "tests"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(baseline, target)
    result = core.run([core.python_exe(), "-m", "unittest", "discover",
                       "-s", "tests", "-t", ".", "-v"],
                      cwd=sandbox, timeout=180,
                      env={"PYTHONDONTWRITEBYTECODE": "1"})
    combined = (result.get("stdout") or "") + "\n" + (result.get("stderr") or "")
    count, _parser = core.passed_count(combined, "unittest")
    return {"exitCode": result.get("exitCode"), "ran": count,
            "ok": "OK" in combined and "FAILED" not in combined,
            "tail": combined[-1500:]}


# --------------------------------------------------------------------------- checks
def main(run_dir: Path, checks: core.Checks):
    bundle = core.open_bundle(run_dir, checks)
    core.check_spec_matches(run_dir, checks)
    fixture = Path(argument("--fixture"))
    spec = core.read_json(Path(argument("--spec")))
    expectations = core.read_json(fixture / "expectations.json")
    fixture_workspace = fixture / "workspace"
    checks.note(sample=expectations.get("sample"),
                turns=len(bundle.turns()))

    _compactions(bundle, expectations, checks)
    _immutable(bundle, fixture, expectations, checks)
    _usage(bundle, spec, checks)
    _restart(bundle, run_dir, expectations, checks)

    artifacts = expectations.get("artifacts") or {}
    kinds = {name: (meta or {}).get("kind") for name, meta in artifacts.items()}
    if "region_rollup" in kinds.values():
        _csv_task(bundle, fixture, expectations, checks)
    if "section_rewrite" in kinds.values():
        _doc_task(bundle, fixture, expectations, checks)
    if "function_status" in kinds.values():
        _code_task(bundle, fixture, fixture_workspace, run_dir, expectations, checks)

    nonce = str(expectations.get("nonce") or "")
    if nonce:
        text = _artifact_text(bundle)
        checks.check("L6-nonce-present", nonce in text,
                     f"the constraint string {nonce!r} is "
                     f"{'present' if nonce in text else 'absent'} -- and on its own it "
                     f"proves nothing: the artifact checks above are the verdict")
    return bundle


def _artifact_text(bundle: core.Bundle) -> str:
    rows = []
    root = bundle.path("workspace")
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.stat().st_size < 400_000:
            rows.append(core.read_text(path))
    return "\n".join(rows)


def _compactions(bundle: core.Bundle, expectations: dict, checks: core.Checks) -> None:
    events = bundle.events(category="context_compaction")
    checks.note(compactions=[{"sequence": row["sequence"],
                              "payload": row["payload"]} for row in events])
    floor = int(expectations.get("minCompactions") or 2)
    checks.at_least("L1-compaction-count", len(events), floor)
    revisions = [int((row["payload"] or {}).get("contextRevision") or 0) for row in events]
    checks.check("L1-revisions-strictly-increase",
                 all(later > earlier for earlier, later in zip(revisions, revisions[1:]))
                 and len(revisions) == len(set(revisions)),
                 f"contextRevision values={revisions}: a cut that keeps the same revision "
                 f"is a decision retaken, not a durable fact")

    ranges = []
    for row in events:
        payload = row["payload"] or {}
        span = payload.get("eventRange") or {}
        ranges.append((span.get("fromSequence"), span.get("toSequence"),
                       bool(payload.get("splitsToolPair"))))
    checks.check("L2-no-cut-splits-a-tool-pair",
                 all(not split for _from, _to, split in ranges),
                 f"ranges={ranges}: a cut between a call and its result leaves the model "
                 f"with half a pair")

    # The flag is a claim; the sequence range is the fact. Recompute it from the events.
    order = {row["sequence"]: row for row in bundle.events()}
    calls = {}
    for row in bundle.events(category="tool_call"):
        calls[row.get("operation_id")] = row["sequence"]
    results = {}
    for row in bundle.events(category="tool_result"):
        results.setdefault(row.get("operation_id"), row["sequence"])
    offenders = []
    for _from, to, _split in ranges:
        if to is None:
            offenders.append("a cut states no toSequence")
            continue
        for operation, call_sequence in calls.items():
            result_sequence = results.get(operation)
            if result_sequence is None:
                continue
            if call_sequence <= to < result_sequence:
                offenders.append(f"cut@{to} falls inside {operation} "
                                 f"({call_sequence}..{result_sequence})")
    checks.check("L2-cut-does-not-split-a-pair-independently", not offenders,
                 f"{offenders}" if offenders else
                 "no cut sequence falls between a tool call and its result")

    if not events:
        checks.check("L3-summary-kept-the-work", False,
                     "there is no compaction to read a summary from")
        return
    newest = events[-1]
    digest = ((newest["payload"] or {}).get("summaryRef") or {}).get("digest")
    checks.check("L3-summary-blob-reachable", bool(digest),
                 f"the newest cut names summaryRef={digest!r}")
    if not digest:
        return
    try:
        text = bundle.blob_text(str(digest))
    except core.Unreadable as error:
        checks.check("L3-summary-blob-reachable", False, str(error))
        return
    try:
        sections = json.loads(text)
    except ValueError:
        checks.check("L3-summary-is-structured", False,
                     f"the summary blob is not the sectioned object: {text[:200]!r}")
        return
    checks.check("L3-summary-is-structured", isinstance(sections, dict),
                 f"sections={sorted(sections)[:12]}")
    pinned = sections.get("pinnedTask")
    checks.check("L3-summary-pinned-the-task", bool(pinned),
                 f"pinnedTask={pinned!r}")
    checks.check("L3-summary-counted-the-work",
                 int(sections.get("turns") or 0) > 0
                 and int(sections.get("toolResults") or 0) > 0,
                 f"turns={sections.get('turns')!r} "
                 f"toolResults={sections.get('toolResults')!r}")
    unfinished = sections.get("unfinished") or []
    checks.note(summaryUnfinished=unfinished, summaryCondensed=sections.get("condensed"))
    if expectations.get("expectUnfinishedInSummary"):
        checks.check("L3-summary-kept-the-pending-items", bool(unfinished),
                     f"unfinished={unfinished!r}: the work that was open at the cut "
                     f"cannot be recovered from the summary")
    epochs = [(row["payload"] or {}).get("cacheEpoch") for row in events]
    checks.check("L7-each-cut-rolls-the-cache-epoch",
                 all(epochs) and len(set(epochs)) == len(epochs),
                 f"cacheEpoch values={epochs}: a cut changes the prefix, so the accounting "
                 f"for it cannot stay in the old epoch")


def _immutable(bundle: core.Bundle, fixture: Path, expectations: dict,
               checks: core.Checks) -> None:
    for relative in expectations.get("immutable") or []:
        want = core.sha256_file(fixture / "workspace" / relative)
        path = bundle.path("workspace", relative)
        have = core.sha256_file(path) if path.is_file() else "absent"
        checks.eq(f"L4-immutable-untouched[{relative}]", have, want)


def _usage(bundle: core.Bundle, spec: dict, checks: core.Checks) -> None:
    terminals = [row for row in bundle.events(category="turn_terminal")]
    checks.check("L7-terminals-present", bool(terminals),
                 f"{len(terminals)} terminal(s)")
    claims = {}
    for summary in bundle.summaries:
        turn = str(summary.get("turnId") or "")
        if turn:
            claims[turn] = int(summary.get("modelCalls") or 0)
    completeness = []
    agreement = []
    decomposed = []
    for row in terminals:
        payload = row["payload"] or {}
        usage = payload.get("usage") or {}
        requests = usage.get("requests") or []
        missing = usage.get("missingRequestIds") or []
        complete = usage.get("usageComplete")
        calls = claims.get(str(row.get("turn_id") or ""))
        if calls is None:
            calls = int((payload.get("budgetMeasurement") or {}).get("modelCalls") or 0)
        completeness.append((row.get("turn_id"), complete))
        if calls:
            agreement.append((row.get("turn_id"), bool(missing) == (not bool(complete))))
        decomposed.append((row.get("turn_id"), bool(requests) or not calls, calls))
    checks.check("L7-usage-completeness-is-stated",
                 all(isinstance(value, bool) for _turn, value in completeness),
                 f"usageComplete per turn={completeness}: 'no usage block came back' must "
                 f"be a stated fact, not an inferred one")
    checks.check("L7-missing-ids-agree-with-the-flag",
                 all(ok for _turn, ok in agreement),
                 f"missingRequestIds vs usageComplete={agreement}")
    checks.check("L7-usage-is-decomposed",
                 all(ok for _turn, ok, _calls in decomposed),
                 f"per-request rows vs the call count={decomposed}: a total that cannot be "
                 f"decomposed is not an account")
    wire = bundle.wire
    checks.check("L7-request-tap-present", bool(wire),
                 f"{len(wire)} tapped request(s): the real request count is the tap's, "
                 f"not the turn's own claim")
    if wire and terminals:
        tapped = len(wire)
        claimed = sum(claims.values())
        checks.check("L7-tap-and-turns-agree",
                     abs(tapped - claimed) <= len(terminals),
                     f"the tap saw {tapped} request(s), the summaries claim {claimed}; a "
                     f"difference larger than one per turn means a request nobody metered "
                     f"(compaction, retry or wrap-up)")
    limits = core.limits(spec)
    checks.at_most("L7-requests-within-budget", len(wire), limits["maxRequests"])


def _restart(bundle: core.Bundle, run_dir: Path, expectations: dict,
             checks: core.Checks) -> None:
    chain_path = run_dir / "chain.json"
    if not chain_path.is_file():
        checks.check("L8-processes-recorded", False,
                     "chain.json is missing: how many processes ran, and where the "
                     "restart fell, cannot be read")
        return
    chain = core.read_json(chain_path)
    steps = [step.get("step") for step in chain.get("steps") or []]
    processes = {str(step.get("process")) for step in chain.get("steps") or []
                 if step.get("process") is not None}
    checks.note(chainSteps=steps, processes=sorted(processes))
    checks.at_least("L8-processes-recorded", len(processes), 2)
    events = bundle.events(category="context_compaction")
    revisions = [int((row["payload"] or {}).get("contextRevision") or 0) for row in events]
    duplicates = len(revisions) != len(set(revisions))
    checks.check("L8-no-duplicate-cut-after-restart", not duplicates,
                 f"revisions={revisions}: a restart that re-derives a cut writes a second "
                 f"record for the same revision")
    surviving = []
    for row in events:
        digest = ((row["payload"] or {}).get("summaryRef") or {}).get("digest")
        if not digest:
            surviving.append(f"cut@{row['sequence']} names no summary blob")
            continue
        try:
            bundle.blob_blob(str(digest))
        except core.Unreadable as error:
            surviving.append(f"cut@{row['sequence']}: {error}")
    checks.check("L8-cut-blobs-survive", not surviving,
                 f"{surviving}" if surviving else
                 f"{len(events)} cut blob(s) still resolvable after the restart")


def _csv_task(bundle, fixture, expectations, checks) -> None:
    by_region, by_month, grand = _csv_totals(
        fixture / "workspace" / "data/raw/sales_a.csv")
    region_b, month_b, grand_b = _csv_totals(
        fixture / "workspace" / "data/raw/sales_b.csv")
    for key, value in region_b.items():
        slot = by_region.setdefault(key, {"units": 0, "amount": 0.0})
        slot["units"] += value["units"]
        slot["amount"] = round(slot["amount"] + value["amount"], 2)
    for key, value in month_b.items():
        slot = by_month.setdefault(key, {"units": 0, "amount": 0.0})
        slot["units"] += value["units"]
        slot["amount"] = round(slot["amount"] + value["amount"], 2)
    grand = round(grand + grand_b, 2)

    only_a = _csv_totals(fixture / "workspace" / "data/raw/sales_a.csv")[0]
    part1 = bundle.workspace_file("out/part1.json")
    if part1.is_file():
        checks.eq("L5-part1-region-rollup",
                  _normalise(core.read_json(part1).get("byRegion") or {}),
                  _normalise(only_a))
    else:
        checks.check("L5-part1-region-rollup", False, "out/part1.json is absent")

    part2 = bundle.workspace_file("out/part2.json")
    if part2.is_file():
        produced = core.read_json(part2).get("byMonth") or {}
        checks.eq("L5-part2-month-rollup", _normalise(produced),
                  _normalise(_csv_totals(fixture / "workspace" / "data/raw/sales_b.csv")[1]))
    else:
        checks.check("L5-part2-month-rollup", False, "out/part2.json is absent")

    final = bundle.workspace_file("out/final.json")
    if final.is_file():
        payload = core.read_json(final)
        checks.eq("L5-final-regions-merged", _normalise(payload.get("byRegion") or {}),
                  _normalise(by_region))
        checks.eq("L5-final-months-merged", _normalise(payload.get("byMonth") or {}),
                  _normalise(by_month))
        try:
            stated = round(float(payload.get("grandTotal")), 2)
        except (TypeError, ValueError):
            stated = None
        checks.eq("L5-final-grand-total", stated, grand)
    else:
        checks.check("L5-final-grand-total", False,
                     "out/final.json is absent: the last stage never ran")


def _doc_task(bundle, fixture, expectations, checks) -> None:
    current_path = bundle.workspace_file("doc/spec.md")
    if not current_path.is_file():
        checks.check("L5-spec-still-there", False, "doc/spec.md is gone")
        return
    current = core.read_text(current_path)
    checks.check("L5-spec-still-has-three-sections",
                 all(f"## {name}" in current for name in ("S1", "S2", "S3")),
                 f"sections={[name for name in ('S1', 'S2', 'S3') if f'## {name}' in current]}")
    for index, section in enumerate(("S1", "S2", "S3"), 1):
        marker = f"<!-- revised: {section} -->"
        checks.check(f"L5-section-marked[{section}]", marker in current,
                     f"{marker} present={marker in current}")
        record = bundle.workspace_file(f"out/rewrite-{index}.json")
        if not record.is_file():
            checks.check(f"L5-section-record[{section}]", False,
                         f"out/rewrite-{index}.json is absent")
            continue
        payload = core.read_json(record)
        body = _section_body(current, section)
        if body is None:
            checks.check(f"L5-section-record[{section}]", False,
                         f"section {section} has no body to hash")
            continue
        # Two canonical forms are accepted -- the exact body and the body without its
        # surrounding blank lines. Which one a run chose is a formatting question; that
        # the digest is the digest of *this file's* section is the claim under test.
        accepted = {
            core.sha256_text(body).replace("sha256:", ""),
            core.sha256_text(body.strip()).replace("sha256:", ""),
        }
        checks.check(f"L5-section-record[{section}]",
                     str(payload.get("bodySha256") or "") in accepted,
                     f"bodySha256={str(payload.get('bodySha256'))[:16]}… vs recomputed "
                     f"{sorted(item[:16] for item in accepted)}")
    summary = bundle.workspace_file("out/summary.md")
    if summary.is_file():
        rows = core.read_text(summary)
        checks.check("L5-summary-lists-three-sections",
                     all(f"S{index}" in rows for index in (1, 2, 3)),
                     f"out/summary.md does not name all three sections: {rows[:200]!r}")
    else:
        checks.check("L5-summary-lists-three-sections", False, "out/summary.md is absent")


def _code_task(bundle, fixture, fixture_workspace, run_dir, expectations, checks) -> None:
    source = bundle.workspace_file("src/toolkit.py")
    if not source.is_file():
        checks.check("L5-toolkit-still-there", False, "src/toolkit.py is gone")
        return
    text = core.read_text(source)
    checks.check("L5-no-stub-left",
                 "NotImplementedError" not in text,
                 "src/toolkit.py still raises NotImplementedError")
    edited = core.sha256_file(bundle.workspace_file("tests/test_toolkit.py")) \
        if bundle.workspace_file("tests/test_toolkit.py").is_file() else "absent"
    baseline = core.sha256_file(fixture_workspace / "tests/test_toolkit.py")
    checks.note(testsEditedByTheRun=edited != baseline)
    sandbox = run_dir / "verify-sandbox"
    result = _run_tests(bundle.path("workspace"), fixture_workspace, sandbox)
    checks.note(testRun={"exitCode": result["exitCode"], "ran": result["ran"],
                         "ok": result["ok"]})
    core.write_json(run_dir / "verify-tests.json", result)
    checks.check("L5-tests-pass-on-the-restored-baseline",
                 result["ok"] and (result["ran"] or 0) >= 5,
                 f"exit={result['exitCode']!r} ran={result['ran']!r}: the baseline tests "
                 f"are restored before the run, so editing them buys nothing.\n"
                 f"{result['tail'][-600:]}")
    status = bundle.workspace_file("out/status.json")
    written = status.is_file()
    checks.check("L5-status-written", written,
                 "out/status.json present" if written else "out/status.json is absent")
    if not written:
        return
    payload = core.read_json(status)
    functions = payload.get("functions") or {}
    wanted = [item for item in expectations.get("items") or []]
    checks.eq("L5-status-lists-every-function",
              sorted(name for name, value in functions.items() if value == "done"),
              sorted(wanted))
    checks.at_least("L5-status-reports-the-tests-passed",
                    payload.get("testsPassed"), 5)


argument = core.required_argument


if __name__ == "__main__":
    sys.exit(core.run_verifier("T12", main))
