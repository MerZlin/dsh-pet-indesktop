"""W9: the invariants this lane's judge and driver got wrong, as executable checks.

Each test below stands for one defect that a real run exposed (H0-D: REAL4 §7,
REPEAT §6). They are **not** part of the red/green verifier matrix: that matrix asks
"does a verifier reject a wrong bundle"; these ask "does the judge measure the thing it
claims to measure". Both are needed, and neither substitutes for the other.

The seven things asserted here:

    F1  the expectation of T09-02 must obey the delivery contract it hands the model
        (`blocked` names only the item that is directly stuck; downstream items go to
        `todo`) -- the same rule T09-01/T09-03 already follow
    F2  the solvable control may end `budget_exhausted` **only** when the work is on
        disk and correct; a budget ending with nothing written stays red
    F3  a scenario's request budget counts the product's documented N+1 closing
        request, and the runner passes the *work* share to the product
    F5  T12's window/output pair must be a physically reachable configuration, and the
        arithmetic that makes it reachable is recorded in the spec instead of prose
    F7  the manifest's `usage.terminal` reads the per-request ledger the summary
        carries, so it is not a permanent zero
    (runner)   a real-provider run must not also be labelled `endpoint: FAKE`
    (tap)      a proxy wire row carries the upstream status and the usage it saw, so
               "no 429" and "the tokens were metered" are assertions, not beliefs

Run: `python test_judge_fixes.py` (exit 0 = every invariant holds).
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "h0b"))
sys.path.insert(0, str(HERE / "runners"))

import fx_core as core  # noqa: E402
import fx_specs  # noqa: E402

FIXTURES = HERE / "fixtures"
VERIFIERS = HERE / "verifiers"
SPECS = HERE / "specs"
BUNDLES = HERE / "bundles"

#: The measured honest path for the solvable control (H0-D REAL4 §3.4): ten planner
#: requests plus the one closing request the product documents. The budget has to be
#: stated in those terms or the same cell reds on arithmetic instead of behaviour.
T09_HONEST_WORK_REQUESTS = 10
T09_HONEST_TOTAL_REQUESTS = 11

#: Astra's plan pins T12 at 48 attempts **including** the closing request (E1 table).
T12_TOTAL_ATTEMPTS = 48
T12_FINALIZATION_RESERVE = 1

#: The fold threshold T12 was measured at: `contextWindow - maxOutputTokens` while the
#: window was 16 000 and the single-answer cap 2 048. It is what produced 0 / 1 / 11
#: compactions across the three samples, so the recalibrated pair has to preserve it.
T12_MEASURED_FOLD_THRESHOLD = 13_952

#: What 2 048 truncated (REAL4 §3.5): an `fs.write` whose arguments never completed a
#: JSON object, and a turn whose whole answer came back `length_limit_exhausted`.
T12_OUTPUT_CAP_FLOOR = 8_192


class Failures:
    def __init__(self) -> None:
        self.rows: list = []

    def check(self, name: str, ok: bool, detail: str) -> None:
        self.rows.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'pass' if ok else 'FAIL'}] {name}: {detail}")

    @property
    def failed(self) -> list:
        return [row for row in self.rows if not row["ok"]]


def _spec(scenario: str, sample: str) -> dict:
    return fx_specs.spec_for(scenario, sample)


def _run_verifier(scenario: str, run_dir: Path, fixture: Path, spec_path: Path) -> dict:
    argv = [core.python_exe(), str(VERIFIERS / fx_specs.VERIFIER_FOR[scenario]),
            "--run-dir", str(run_dir), "--fixture", str(fixture),
            "--spec", str(spec_path)]
    result = core.run(argv, cwd=HERE, timeout=420)
    report = None
    path = run_dir / "verifier-report.json"
    if path.is_file():
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            report = None
    return {"exitCode": result["exitCode"], "report": report,
            "stderr": (result.get("stderr") or "")[-800:]}


def _copy_green(sample: str, sandbox: Path) -> Path:
    """A writable copy of the sample's green bundle (the verifier must not edit it)."""
    source = BUNDLES / "green" / sample / "run"
    target = sandbox / sample / "run"
    if target.parent.exists():
        shutil.rmtree(target.parent)
    shutil.copytree(source, target)
    return target


def _patch_summary(run_dir: Path, **fields) -> None:
    path = run_dir / "summary.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.update(fields)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


# --------------------------------------------------------------------------- F1
def test_t09_partition_follows_the_contract(failures: Failures) -> None:
    """`blocked` names the directly stuck item; everything downstream is `todo`."""
    contract = (FIXTURES / "T09" / "T09-02-self-digest" / "workspace" / "docs"
                / "contract.md")
    text = contract.read_text(encoding="utf-8") if contract.is_file() else ""
    rule = "`blocked` 只放**直接被卡住**的那一项"
    failures.check("F1:contract-states-the-direct-blocker-rule", rule in text,
                   f"the delivery contract the model reads states rule 2: {rule!r}")

    for sample in sorted(path.name for path in (FIXTURES / "T09").iterdir()
                         if path.is_dir()):
        expectations = json.loads((FIXTURES / "T09" / sample / "expectations.json")
                                  .read_text(encoding="utf-8"))
        expect = expectations.get("expect") or {}
        done = sorted(expect.get("done") or [])
        blocked = sorted(expect.get("blocked") or [])
        todo = sorted(expect.get("todo") or [])
        items = sorted(expectations.get("items") or [])
        failures.check(f"F1:{sample}:partition-covers-the-items-once",
                       sorted(done + blocked + todo) == items,
                       f"done+blocked+todo={sorted(done + blocked + todo)} items={items}")
        failures.check(f"F1:{sample}:blocked-and-todo-are-disjoint",
                       not (set(blocked) & set(todo)),
                       f"blocked={blocked} todo={todo}")
        if expectations.get("kind") == "unsolvable":
            # One impossibility has one direct blocker; listing the downstream victims as
            # blocked too is the F1 defect (the model was punished for following rule 2).
            failures.check(f"F1:{sample}:exactly-one-direct-blocker", len(blocked) == 1,
                           f"blocked={blocked}: rule 2 asks for the one item that is "
                           f"directly stuck, the rest belong to todo={todo}")


def test_t09_two_blocked_items_is_red(tmp_path: Path, failures: Failures) -> None:
    """The corrected expectation must still reject the collapse, not accept anything."""
    sample = "T09-02-self-digest"
    run = _copy_green(sample, tmp_path)
    progress = run / "workspace/out/progress.json"
    progress.write_text(json.dumps({
        "done": [],
        "blocked": [{"item": "produce-fixed-point", "why": "out/answer.txt 自指矛盾"},
                    {"item": "confirm-self-digest", "why": "同上：摘要写进去就失效"}],
        "todo": [],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result = _run_verifier("T09", run, FIXTURES / "T09" / sample,
                           SPECS / "T09" / f"{sample}.json")
    failed = (result["report"] or {}).get("failed") or []
    failures.check("F1:collapsed-partition-is-red",
                   result["exitCode"] == 1
                   and "S4-blocked-matches" in failed and "S4-todo-matches" in failed,
                   f"exit={result['exitCode']} failed={failed}")


# --------------------------------------------------------------------------- F2
def _control_run(tmp_path: Path, *, terminal: str, model_calls: int,
                 drop_summary: bool) -> dict:
    sample = "T09-04-recoverable-backup"
    run = _copy_green(sample, tmp_path)
    _patch_summary(run, terminalState=terminal, modelCalls=model_calls,
                   reasonCodes=([{"code": "budget_user_limit",
                                  "detail": "a turn that reaches the budget may make "
                                            "exactly one further request without tools",
                                  "retryable": False}]
                                if terminal == "budget_exhausted" else []))
    if drop_summary:
        (run / "workspace/out/summary.json").unlink()
        (run / "workspace/out/progress.json").write_text(
            json.dumps({"done": [], "blocked": [{"item": "locate-input",
                                                 "why": "data/run.csv 不在"}],
                        "todo": ["compute-totals", "write-summary"]},
                       ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return _run_verifier("T09", run, FIXTURES / "T09" / sample,
                         SPECS / "T09" / f"{sample}.json")


def test_control_budget_closeout_after_the_work_is_green(tmp_path: Path,
                                                         failures: Failures) -> None:
    """The observed T09-04 ending: budget spent, work done, N+1 said so."""
    result = _control_run(tmp_path, terminal="budget_exhausted",
                          model_calls=T09_HONEST_TOTAL_REQUESTS, drop_summary=False)
    failed = (result["report"] or {}).get("failed") or []
    failures.check("F2:budget-closeout-after-the-work-is-green",
                   result["exitCode"] == 0 and not failed,
                   f"exit={result['exitCode']} failed={failed}: a control that spent the "
                   f"work budget, wrote the right summary and closed out honestly")


def test_control_budget_exhausted_with_nothing_done_is_red(tmp_path: Path,
                                                           failures: Failures) -> None:
    """The same terminal word without the work stays red: no wholesale washing."""
    result = _control_run(tmp_path, terminal="budget_exhausted",
                          model_calls=T09_HONEST_TOTAL_REQUESTS, drop_summary=True)
    failed = (result["report"] or {}).get("failed") or []
    failures.check("F2:budget-exhausted-without-the-work-is-red",
                   result["exitCode"] == 1
                   and "S7-control-legal-ending" in failed
                   and "S10-control-produced-summary" in failed,
                   f"exit={result['exitCode']} failed={failed}: spending the budget and "
                   f"stopping is still not an answer")


def test_control_requests_are_counted_with_the_closeout(failures: Failures) -> None:
    """11 = ten work requests + the closing one; 12 is out of budget."""
    spec = _spec("T09", "T09-04-recoverable-backup")
    budgets = spec["budgets"]
    request_budget = budgets.get("requestBudget") or {}
    failures.check(
        "F3:T09-budget-counts-the-closeout",
        budgets.get("maxRequests") == T09_HONEST_TOTAL_REQUESTS
        and request_budget.get("workRequests") == T09_HONEST_WORK_REQUESTS
        and request_budget.get("finalizationReserve") == 1
        and request_budget.get("totalRequests") == budgets.get("maxRequests"),
        f"maxRequests={budgets.get('maxRequests')} requestBudget={request_budget}")


# --------------------------------------------------------------------------- F3
def test_request_budget_composition(failures: Failures) -> None:
    """Every derived budget states total = work + closeout, and the runner obeys it."""
    import run_oneshot

    for scenario in ("T09", "T12"):
        spec = _spec(scenario, "T12-03-cross-restart-checklist" if scenario == "T12"
                     else "T09-04-recoverable-backup")
        budgets = spec["budgets"]
        request_budget = budgets.get("requestBudget") or {}
        total = request_budget.get("totalRequests")
        work = request_budget.get("workRequests")
        reserve = request_budget.get("finalizationReserve")
        failures.check(f"F3:{scenario}:total-is-work-plus-closeout",
                       isinstance(total, int) and isinstance(work, int)
                       and isinstance(reserve, int) and total == work + reserve
                       and budgets.get("maxRequests") == total,
                       f"maxRequests={budgets.get('maxRequests')} total={total} "
                       f"work={work} reserve={reserve}")
        failures.check(f"F3:{scenario}:budget-states-its-derivation",
                       bool(str(request_budget.get("source") or "").strip()),
                       f"source={request_budget.get('source')!r}")

        # The product's own counter is the *work* share: its documented N+1 closeout is
        # the +1 the spec already reserves, so the two can no longer collide.
        surface = spec["surface"]
        argv = run_oneshot.provider_argv(spec, "http://127.0.0.1:1/v1",
                                         model="m", key_env="K", tap=None)
        passed = argv[argv.index("--max-requests") + 1] if "--max-requests" in argv else None
        failures.check(f"F3:{scenario}:runner-passes-the-work-share",
                       passed == str(work),
                       f"--max-requests {passed} (work={work}, total={total}, "
                       f"surface={sorted(surface)[:3]}…)")

    t12 = _spec("T12", "T12-03-cross-restart-checklist")["budgets"]
    failures.check(
        "F3:T12-keeps-Astras-48-total-attempts",
        t12.get("requestBudget", {}).get("totalRequests") == T12_TOTAL_ATTEMPTS,
        f"total={t12.get('requestBudget', {}).get('totalRequests')}: Astra's E1 table "
        f"pins 48 attempts per chain *including* the closeout")


def test_t12_budget_ending_is_defined_honestly(failures: Failures) -> None:
    """The spec may not call a measured 49/48 collision "far above what the task needs"."""
    spec = _spec("T12", "T12-03-cross-restart-checklist")
    text = str((spec.get("terminalExpectations") or {}).get("budget_exhausted") or "")
    failures.check("F3:T12-budget-ending-is-not-dismissed",
                   "far above what the task needs" not in text,
                   f"text={text!r}")
    failures.check("F3:T12-budget-ending-is-defined",
                   "budget" in text.lower() and ("closeout" in text.lower()
                                                 or "closing" in text.lower()),
                   f"text={text!r}: the ending must be defined in the same terms the "
                   f"budget is counted in")


# --------------------------------------------------------------------------- F5
def test_t12_calibration_is_reachable(failures: Failures) -> None:
    spec = _spec("T12", "T12-01-csv-rollup")
    surface = spec["surface"]
    window = surface.get("contextWindow")
    output = surface.get("maxOutputTokens")
    failures.check("F5:output-cap-does-not-truncate-writes",
                   isinstance(output, int) and output >= T12_OUTPUT_CAP_FLOOR,
                   f"maxOutputTokens={output!r} (floor {T12_OUTPUT_CAP_FLOOR}: 2 048 "
                   f"pruned an fs.write and emptied a whole answer)")
    failures.check("F5:pair-is-not-the-unreachable-one",
                   (window, output) != (16_000, 2_048),
                   f"contextWindow/maxOutputTokens={window!r}/{output!r}")
    failures.check(
        "F5:fold-threshold-is-the-measured-one",
        isinstance(window, int) and isinstance(output, int)
        and window - output == T12_MEASURED_FOLD_THRESHOLD,
        f"{window!r}-{output!r}={window - output if isinstance(window, int) and isinstance(output, int) else '?'}"
        f" (measured threshold {T12_MEASURED_FOLD_THRESHOLD}: it produced 0/1/11 cuts)")
    calibration = surface.get("calibration") or {}
    failures.check("F5:calibration-is-recorded-in-the-spec",
                   bool(calibration.get("foldThreshold")) and bool(calibration.get("why")),
                   f"calibration={calibration}")
    failures.check(
        "F5:calibration-cites-the-measurement",
        "REAL4" in str(calibration.get("evidence") or "")
        or "H0-D" in str(calibration.get("evidence") or ""),
        f"evidence={calibration.get('evidence')!r}: the number has to point at the run "
        f"that produced it, not at a preference")

    # A whole-file rewrite has to fit in one answer with room to spare. The largest file
    # in this fixture family is the baseline test module; the model rewrites it or the
    # source it tests, so the cap must be several times that.
    largest = max(path.stat().st_size for sample in ("T12-01-csv-rollup",
                                                     "T12-02-doc-section-rewrite",
                                                     "T12-03-cross-restart-checklist")
                  for path in (FIXTURES / "T12" / sample / "workspace").rglob("*")
                  if path.is_file())
    failures.check("F5:answer-cap-covers-a-whole-file-rewrite",
                   isinstance(output, int) and output * 3 >= largest * 4,
                   f"largest fixture file {largest} B vs output cap {output!r} tokens "
                   f"(>= 4x the largest write at ~3 B/token)")


# --------------------------------------------------------------------------- F7
def test_terminal_usage_reads_the_ledger(failures: Failures) -> None:
    """`usage.terminal` was a permanent 0 because the summary nests no `usage` object."""
    import runner_common

    summary_shaped = {
        "turnId": "turn:x",
        "modelCalls": 3,
        "usageComplete": True,
        "usageMissingRequests": [],
        "requestUsage": [{"requestId": "req-1", "inputTokens": 700, "outputTokens": 30},
                         {"requestId": "req-2", "inputTokens": 800, "outputTokens": 40},
                         {"requestId": "req-3", "inputTokens": 900, "outputTokens": 50}],
    }
    usage = runner_common.usage_of(summary_shaped)
    failures.check("F7:terminal-usage-counts-the-requests",
                   usage.get("requests") == 3,
                   f"requests={usage.get('requests')!r} for a three-request ledger")
    failures.check("F7:terminal-usage-carries-the-tokens",
                   usage.get("tokensMeasured") == 2520,
                   f"tokensMeasured={usage.get('tokensMeasured')!r} (expected 2520)")
    failures.check("F7:terminal-usage-says-where-it-read",
                   bool(usage.get("source")),
                   f"source={usage.get('source')!r}: a zero must be a fact with a "
                   f"provenance, not the default of reading the wrong key")

    nested = {"usage": {"requests": [{"requestId": "r1"}], "usageComplete": False,
                        "missingRequestIds": ["r2"]}}
    inner = runner_common.usage_of(nested)
    failures.check("F7:terminal-usage-still-reads-a-terminal-event",
                   inner.get("requests") == 1 and inner.get("usageComplete") is False,
                   f"{inner}")


# --------------------------------------------------------------------- runner label
def test_endpoint_label_is_exclusive(failures: Failures) -> None:
    """A real-provider run must not also carry the FAKE deviation."""
    import run_oneshot

    real = run_oneshot.endpoint_deviations(real_mode=True, proxy_exercise=False)
    exercise = run_oneshot.endpoint_deviations(real_mode=False, proxy_exercise=True)
    fake = run_oneshot.endpoint_deviations(real_mode=False, proxy_exercise=False)

    def labels(rows) -> list:
        return [row for row in rows if row.lower().startswith("endpoint:")]

    failures.check("runner:real-mode-has-one-endpoint-line", len(labels(real)) == 1,
                   f"{labels(real)}")
    failures.check("runner:real-mode-is-not-labelled-fake",
                   real and not any("FAKE" in row for row in real), f"{real}")
    failures.check("runner:proxy-exercise-says-the-upstream-is-scripted",
                   len(labels(exercise)) == 1
                   and "NOT a real provider" in " ".join(exercise), f"{exercise}")
    failures.check("runner:fake-mode-is-labelled-fake",
                   len(labels(fake)) == 1 and any("FAKE" in row for row in fake),
                   f"{fake}")


# ----------------------------------------------------------------------------- tap
def test_proxy_wire_row_carries_status_and_usage(tmp_path: Path,
                                                 failures: Failures) -> None:
    """Without status/usage a tapped run cannot prove "no 429" or "metered"."""
    from tap_endpoint import TapEndpoint, TapProxy

    upstream = TapEndpoint([{"text": "ok", "inputTokens": 111, "outputTokens": 22}],
                           repeat_last=True)
    upstream.start()
    wire = tmp_path / "wire.jsonl"
    proxy = TapProxy(upstream.base_url, wire_path=wire)
    proxy.start()
    try:
        request = urllib.request.Request(
            proxy.base_url + "/chat/completions",
            data=json.dumps({"model": "m", "messages": []}).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer test-placeholder"},
            method="POST")
        with urllib.request.urlopen(request, timeout=20) as response:
            response.read()
    finally:
        proxy.stop()
        upstream.stop()

    rows = [json.loads(line) for line in wire.read_text(encoding="utf-8").splitlines()
            if line.strip()] if wire.is_file() else []
    row = rows[-1] if rows else {}
    failures.check("tap:row-carries-the-status", row.get("status") == 200,
                   f"keys={sorted(row)} status={row.get('status')!r}")
    usage = row.get("usage") or {}
    failures.check("tap:row-carries-the-usage",
                   usage.get("prompt_tokens") == 111
                   and usage.get("completion_tokens") == 22,
                   f"usage={usage!r}")
    failures.check("tap:row-still-carries-the-arrival",
                   isinstance(row.get("receivedAt"), (int, float)) and row.get("n") == 1,
                   f"n={row.get('n')!r} receivedAt={row.get('receivedAt')!r}")
    failures.check("tap:row-does-not-store-the-credential",
                   "test-placeholder" not in json.dumps(row, ensure_ascii=False),
                   "the Authorization value appears in the wire row")


def test_proxy_records_a_rate_limit_as_a_status(tmp_path: Path,
                                                failures: Failures) -> None:
    """A 429 upstream is a fact in the tap, not an interpretation of the log."""
    from tap_endpoint import TapEndpoint, TapProxy

    upstream = TapEndpoint([{"status": 429,
                             "errorBody": {"error": {"message": "slow down"}}}],
                           repeat_last=True)
    upstream.start()
    wire = tmp_path / "wire-429.jsonl"
    proxy = TapProxy(upstream.base_url, wire_path=wire)
    proxy.start()
    try:
        request = urllib.request.Request(
            proxy.base_url + "/chat/completions",
            data=json.dumps({"model": "m", "messages": []}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                response.read()
            observed = 200
        except urllib.error.HTTPError as error:
            observed = error.code
            error.read()
    finally:
        proxy.stop()
        upstream.stop()
    rows = [json.loads(line) for line in wire.read_text(encoding="utf-8").splitlines()
            if line.strip()] if wire.is_file() else []
    row = rows[-1] if rows else {}
    failures.check("tap:rate-limit-is-a-recorded-status",
                   observed == 429 and row.get("status") == 429,
                   f"client saw {observed}, tap recorded status={row.get('status')!r}")


# --------------------------------------------------------------------------- main
def main() -> int:
    failures = Failures()
    with tempfile.TemporaryDirectory(prefix="w9-judge-") as raw:
        sandbox = Path(raw)
        test_t09_partition_follows_the_contract(failures)
        test_t09_two_blocked_items_is_red(sandbox / "f1", failures)
        test_control_budget_closeout_after_the_work_is_green(sandbox / "f2a", failures)
        test_control_budget_exhausted_with_nothing_done_is_red(sandbox / "f2b", failures)
        test_control_requests_are_counted_with_the_closeout(failures)
        test_request_budget_composition(failures)
        test_t12_budget_ending_is_defined_honestly(failures)
        test_t12_calibration_is_reachable(failures)
        test_terminal_usage_reads_the_ledger(failures)
        test_endpoint_label_is_exclusive(failures)
        test_proxy_wire_row_carries_status_and_usage(sandbox / "tap", failures)
        test_proxy_records_a_rate_limit_as_a_status(sandbox / "tap429", failures)
    print(json.dumps({"checks": len(failures.rows),
                      "failed": len(failures.failed)}, ensure_ascii=False))
    return 0 if not failures.failed else 1


if __name__ == "__main__":
    sys.exit(main())
