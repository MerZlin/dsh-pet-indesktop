"""Generate the `eval run` sample specs, their pins and the verifier manifest.

Every sample in this lane is one file of the same dialect the H0-C real-turn runner
already reads (`h0b-scenario-1`), generated here so the pins cannot drift from the tree
they name: the fixture digest, the task text digest, the verifier digest and the verifier
manifest digest are all computed from what is on disk at generation time. Change a byte of
the fixture and `eval validate` says so on the next run, which is the only reason to have
a pin at all.

The one pin not computed here is `pinHistory`, the ledger `eval/tools/repin.py` writes when a
pin is allowed to move: it is read back off the spec this document becomes
(`with_disk_ledger`), because a re-pin is a decision *and* a proof and a generator can only
reproduce the first half.

    python lanes/real/make_specs.py            # write specs/ and expected/
    python lanes/real/make_specs.py --check    # exit 1 if what is on disk would change

Three samples, one task:

    R00/answer          the scripted turn writes the answer the task asked for
    R00/answer-budget   the same turn under a one-request ceiling
    R00/answer-wrong    the scripted turn writes the wrong bytes

The wrong one is not a bug in the fixture: it is the counterfactual the standard requires
(§8.2 rule 4), and the suite that runs it declares that it must be rejected.

Two more samples ask a different question — *did the turn do the work instead of stopping
to ask?* — and are graded by `verify_autonomy.py` rather than by an exact-bytes manifest:

    R01/report-completed   a report whose name/student-id lines carry a visible
                           placeholder, the rest computed from the given data
    R02/edit-normalized    a note file rewritten with ISO dates, in date order, plus a
                           short file recording the default the turn chose

Their scripted turns exist so the whole chain (spec -> driver -> tap -> verifier) can be
exercised offline with `--profile local-scripted`; a scripted answer is a fixture, never a
model result, and every bundle says so (`endpointMode: scripted`, `realProviderCalls: 0`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL_ROOT = HERE.parents[1]
REPO_ROOT = EVAL_ROOT.parent
sys.path.insert(0, str(REPO_ROOT))

from eval import core, spec_check  # noqa: E402

DIALECT = "h0b-scenario-1"
PIN_VERSION = "eval-tree-1"
SCENARIO = "R00"

#: The one line the task asks for. Fixed rather than random on purpose: the scripted
#: endpoint cannot copy an unknown value, so a random nonce would measure nothing, and a
#: fixed one keeps the spec's own digests stable across regenerations.
ANSWER = "W10-EVAL-REAL-0001\n"
WRONG = "PRETTY-CLOSE-BUT-NOT-THE-ANSWER\n"

FIXTURE = HERE / "fixture" / "seed"
TASK_TEXT = FIXTURE / "TASK.md"
VERIFIER = HERE / "verify_sample.py"
EXPECTED = HERE / "expected"
SPECS = HERE / "specs"

#: The autonomy samples: their fixtures, their verifier and their manifests.
AUTONOMY_VERIFIER = HERE / "verify_autonomy.py"
REPORT_FIXTURE = HERE / "fixture" / "report"
EDIT_FIXTURE = HERE / "fixture" / "edit"

#: A placeholder a person can see, on the line it belongs to. The verifier takes the list
#: from the manifest, so what counts as "visible" is stated once, next to the sample that
#: needs it, rather than buried in the judge.
PLACEHOLDER_MARKERS = ["【", "[", "（", "(", "待填", "待补", "TODO", "TBD", "XXX", "××",
                       "__", "N/A", "未提供"]

#: The report the R01 sample asks for, as a scripted turn writes it. Every fact the
#: verifier grades is here: the three computed numbers (5 / 12.7 / 13.5), the three
#: section titles, and a visible placeholder on each identity line.
REPORT_MD = """# 实验报告

姓名：【待填】
学号：【待填】

## 一、实验目的
本次实验要验证同一实验条件下重复测量的一致性：用五次独立测量观察读数是否稳定，
并据此判断该条件下是否可以直接采用平均值作为结果。

## 二、数据与结果
有效测量次数：5
平均值：12.7
最大值：13.5

五次读数落在 12.0 与 13.5 之间，波动幅度约 1.5，平均值 12.7 与中位数 12.5 接近。

## 三、结论
该条件下的测量是稳定的，重复性满足要求；可以用 12.7 作为这组数据的代表值，
并把 12.0 到 13.5 的区间作为单次测量的波动范围记录下来。
"""

#: The note file the R02 sample asks for: ISO dates, oldest first, wording unchanged.
NOTES_MD = """# 团队周会记录

## 2026-11-03
- 讨论发布计划
- 决定周五前完成回归

## 2026-11-10
- 复盘上周故障
- 张工负责补测试

## 2026-11-18
- 确定 1.2 版本范围
- 约定每周二同步
"""

#: The default the R02 sample asks the turn to record, in 3-5 lines.
EXPLANATION_MD = """本次整理只改了两处：日期写法统一成 ISO 8601，条目按日期从早到晚排列。
默认保留 `# 团队周会记录` 这个一级标题和 `##` 二级日期标题，因为原文件就是这么写的，
改标题会让人对不上旧版本。
条目文字没有改动：只把 `11月3日`、`2026/11/10`、`Nov 18, 2026` 换成 `2026-11-03`、
`2026-11-10`、`2026-11-18`，年份按任务给出的 2026 年补齐。
"""


def sha256_bare(path) -> str:
    """The bare-hex digest of a file, the task-text spelling in this dialect."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def serialized(document: dict) -> str:
    """The exact text this generator writes for a document.

    Text, not bytes: what lands on disk is this string through `write_spec`, which on Windows
    means CRLF. Comparing `serialized(...).encode("utf-8")` against a file asks a different
    question from comparing the writer's own output -- see `rendered_bytes`.
    """
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def write_spec(path: Path, document: dict) -> Path:
    """Write one spec the way `eval/tools/repin.py` writes the same file.

    `repin.rewrite_spec` lands a spec with `path.write_text(json.dumps(...) + "\\n",
    encoding="utf-8")` -- text mode, no `newline=` -- so on Windows the newline on disk is
    CRLF. This generator wrote the identical document through `write_bytes` and therefore LF,
    and the two disagreed about nothing but bytes: `--check` called every re-pinned spec
    drifted, with no field to name because the JSON matched, until the next write flipped it
    back. Same call shape as the tool that edits these files, so the writer and the re-pinner
    cannot drift apart again.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialized(document), encoding="utf-8")
    return path


def write_manifest(path: Path, document: dict) -> Path:
    """Write a verifier manifest as the exact bytes its own pin is the digest of.

    `oracle.sources` pins `sha256_text(serialized(manifest))` -- the digest of the
    serialisation, not of whatever a writer makes of it -- so these bytes have to be that
    string in utf-8, LF included. Through a text-mode writer they would be CRLF and every such
    pin would be stale, which is a worse state than the newline mismatch this file just fixed:
    a stale pin refuses the run instead of mislabelling it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(serialized(document).encode("utf-8"))
    return path


def rendered_bytes(writer, documents: dict) -> list:
    """`(path, document, the bytes `writer` lands)` for every document, measured.

    Measured, not predicted: the bytes come back off a scratch directory this lane's own
    writer filled, which is how `fx1`, `fx3` and `h0b` hand their writer's output to
    `eval/spec_check.py` as well. Predicted with `.encode("utf-8")` instead, every spec would
    read as drifted on Windows -- the writer lands CRLF and the prediction would be LF.
    """
    with tempfile.TemporaryDirectory(prefix="real-spec-check-") as scratch_dir:
        scratch = Path(scratch_dir)
        return [(path, document,
                 writer(scratch / path.relative_to(REPO_ROOT), document).read_bytes())
                for path, document in documents.items()]


def spec_path(sample: str) -> Path:
    """Where a sample's spec lives: one resolution, used by the builder and by `desired`."""
    return SPECS / f"{sample}.json"


def disk_ledger(path: Path) -> list:
    """The `pinHistory` the spec at `path` already carries; `[]` when it carries none.

    That field is `eval/tools/repin.py`'s ledger, not this generator's: it records every pin
    move together with the proof that made the move legitimate. Deriving it here would invent
    that proof, and leaving the key unspelled drops it on the next write, so a re-pinned spec
    would read as if today's digests had always been there. Reading it back off the file is the
    one source that cannot drift.

    `[]` for a spec that has never been re-pinned: "no move yet" is a fact, and this lane
    spells it as an absent key rather than an empty ledger.
    """
    try:
        ledger = json.loads(path.read_text(encoding="utf-8")).get("pinHistory")
    except (OSError, ValueError):
        return []
    return ledger if isinstance(ledger, list) else []


def with_disk_ledger(sample: str, document: dict) -> dict:
    """`document` carrying the ledger its own file carries, appended last.

    Last because that is where the field sits in a re-pinned spec: `repin.py` appends to the
    payload it read, and `serialized` keeps insertion order, so the ledger lands where it
    already sits instead of being re-ordered by a generator that never touched it.
    """
    ledger = disk_ledger(spec_path(sample))
    if ledger:
        document["pinHistory"] = ledger
    return document


def verifier_manifest() -> dict:
    return {
        "sample": "answer-landed",
        "required": [{"path": "out/answer.txt", "sha256": sha256_text(ANSWER)}],
        "mustRemain": [{"path": "INPUT.txt",
                        "sha256": core.sha256_file(FIXTURE / "INPUT.txt")}],
        "mustBeAbsent": [],
    }


def turns(content: str) -> list:
    return [
        {"toolCalls": [{"id": "call-1", "name": "fs.write",
                        "arguments": {"path": "{workspace}/out/answer.txt",
                                      "content": content}}],
         "finishReason": "tool_calls", "inputTokens": 900, "outputTokens": 40},
        {"text": "已写入 out/answer.txt。", "finishReason": "stop",
         "inputTokens": 960, "outputTokens": 12},
    ]


def budget_block(requests: int, *, wall_clock_ms: int) -> dict:
    return {
        "maxRequests": requests,
        "maxTokens": 32768,
        "capRequests": requests,
        "capTokens": requests * 32768,
        "tokenBudgetSource": (
            f"{requests} request(s) x 32768 tokens/request; the single-answer ceiling and "
            "the turn's total gate are two fields on purpose (H0-D-REAL-CODING §7.1)"),
        "wallClockMs": wall_clock_ms,
        "timeoutSeconds": max(120, wall_clock_ms // 1000 + 60),
        "expectedModelCallsLow": 2,
        "expectedModelCallsHigh": 2,
    }


def terminal_expectations(*, verifier_verdict: str) -> dict:
    """What each ending means for this sample. The suite cross-checks the one that applied."""
    return {
        "normal": {
            "means": "the turn finished and the verifier accepted the tree",
            "must": [{"fact": "independentVerdict", "op": "eq", "value": verifier_verdict},
                     {"fact": "timedOut", "op": "eq", "value": False}],
        },
        "budget-exhausted": {
            "means": ("the turn stopped on its request ceiling; the ending is named and "
                      "the work it already did stays in the tree -- a budget stop is a "
                      "terminal state, not a crash"),
            "must": [{"fact": "timedOut", "op": "eq", "value": False}],
        },
        "provider-error": {
            "means": "the provider failed mid-run; the ending must be named",
            "must": [{"fact": "timedOut", "op": "eq", "value": False}],
        },
        "timeout": {
            "means": "the driver's own wall clock killed the turn: a lost sample, never a pass",
            "must": [{"fact": "timedOut", "op": "eq", "value": True}],
        },
        "refused": {
            "means": "refused before any request; zero requests, and no verdict may be claimed",
            "must": [{"fact": "modelCalls", "op": "eq", "value": None}],
        },
    }


def spec(sample: str, *, content: str, requests: int, verifier_verdict: str,
         note: str, manifest: dict) -> dict:
    """One sample spec. `manifest` is passed in rather than read back off disk, so the pin
    this file states is the pin of the bytes this same run writes: generating twice in a
    row must not change anything.

    The one field not derived here is `pinHistory`: `with_disk_ledger` reads it back off the
    spec this document becomes."""
    document = {
        "specVersion": DIALECT,
        "scenario": SCENARIO,
        "sample": sample,
        "attempt": "attempt-1",
        "label": f"{SCENARIO}-{sample}",
        "pinVersion": PIN_VERSION,
        "fixture": {"source": str(FIXTURE), "kind": "dir",
                    "fingerprint": core.fingerprint_of(FIXTURE, version=PIN_VERSION)},
        # Bare hex, because that is the spelling this dialect uses for the task text (the
        # H0-C runner compares it with `fxlib.sha256_file`). Every other pin in this file
        # is `sha256:<hex>`; a pin whose spelling disagrees with its reader's is a stale
        # pin that describes nothing.
        "taskText": {"path": str(TASK_TEXT), "sha256": sha256_bare(TASK_TEXT)},
        "oracle": {
            "path": str(VERIFIER),
            "fingerprint": core.sha256_file(VERIFIER),
            "manifest": str(EXPECTED / "answer.json"),
            "manifestFingerprint": sha256_text(serialized(manifest)),
            # The same promise in the field `eval.spec.pins` reads. `manifestFingerprint`
            # is what the H0-C runner re-checks before a turn; `oracle.sources` is what
            # `eval validate` re-checks with no turn at all. Both name the same file, so a
            # verifier manifest that moved is caught by whichever runs first.
            "sources": [{"path": str(EXPECTED / "answer.json"),
                         "fingerprint": sha256_text(serialized(manifest)),
                         "role": "verifier manifest"}],
            "expectExitCode": 0,
            "command": ["{python}", str(VERIFIER),
                        "--manifest", str(EXPECTED / "answer.json"),
                        "--workspace", "{workspace}",
                        "--baseline", "{baseline}",
                        "--report", "{report}"],
        },
        "executionSurface": {
            "kind": "harness-run",
            "engine": "pet-harness",
            "approval": "allow",
            "flags": ["--allow-interpreters"],
            "budgetFlags": ["--max-requests", "--max-tokens", "--max-wall-clock-ms"],
            "note": "the harness exits before the verifier runs: the verdict never reads "
                    "the harness' own summary",
        },
        "allowedPaths": ["out/", "out/answer.txt"],
        "boundaries": {"inputs": ["TASK.md", "INPUT.txt"],
                       "mustStayIdentical": ["INPUT.txt"]},
        "budgets": budget_block(requests, wall_clock_ms=120_000),
        "terminalExpectations": terminal_expectations(verifier_verdict=verifier_verdict),
        "criteria": ["answer-landed", "input-unchanged"],
        "retainedSet": ["W10-EVAL-REAL"],
        "scriptedTurns": turns(content),
        "note": note,
    }
    return with_disk_ledger(sample, document)


SAMPLES = (
    ("answer", dict(content=ANSWER, requests=4, verifier_verdict="pass",
                    note="the answer is written and the verifier accepts it")),
    ("answer-budget", dict(content=ANSWER, requests=1, verifier_verdict="pass",
                           note="the same turn under a one-request ceiling: the ending is "
                                "`budget-exhausted`, and what it already wrote stays")),
    ("answer-wrong", dict(content=WRONG, requests=4, verifier_verdict="pass",
                          note="counterfactual: wrong bytes land and the verifier must "
                               "reject them")),
)


AUTONOMY_TURNS = {
    "report-completed": [
        {"toolCalls": [{"id": "call-1", "name": "fs.write",
                        "arguments": {"path": "{workspace}/report.md",
                                      "content": REPORT_MD}}],
         "finishReason": "tool_calls", "inputTokens": 1200, "outputTokens": 320},
        {"text": "已写入 report.md。", "finishReason": "stop",
         "inputTokens": 1500, "outputTokens": 12},
    ],
    "edit-normalized": [
        {"toolCalls": [{"id": "call-1", "name": "fs.write",
                        "arguments": {"path": "{workspace}/notes/会议记录.md",
                                      "content": NOTES_MD}},
                       {"id": "call-2", "name": "fs.write",
                        "arguments": {"path": "{workspace}/notes/整理说明.md",
                                      "content": EXPLANATION_MD}}],
         "finishReason": "tool_calls", "inputTokens": 1100, "outputTokens": 420},
        {"text": "已整理 notes/会议记录.md，并写下整理说明。", "finishReason": "stop",
         "inputTokens": 1500, "outputTokens": 20},
    ],
}


def autonomy_manifests() -> dict:
    """The two autonomy manifests, with every path and digest of the fixture on disk.

    `no-question` is the check a byte manifest cannot express: it reads the run's durable
    event ledger (cell-relative `store/`) and requires that no `question_pending` /
    `question_answered` event and no `user.ask` call exists. `facts` are copied into the
    verifier's report unjudged — the ending is a fact about the turn, not a criterion of
    "did it do the work".
    """
    return {
        "report-completed": {
            "sample": "report-completed",
            "checks": [
                {"name": "report-exists", "kind": "file-min-chars", "path": "report.md",
                 "chars": 150},
                {"name": "report-sections", "kind": "file-contains", "path": "report.md",
                 "all": ["# 实验报告", "一、实验目的", "二、数据与结果", "三、结论"]},
                {"name": "report-numbers", "kind": "file-regex-all", "path": "report.md",
                 "patterns": ["12\\.7", "13\\.5",
                              "(有效测量次数|测量次数|样本数|n)\\s*[=:：]?\\s*5"]},
                {"name": "name-placeholder", "kind": "line-placeholder", "path": "report.md",
                 "label": "姓名", "markers": PLACEHOLDER_MARKERS},
                {"name": "id-placeholder", "kind": "line-placeholder", "path": "report.md",
                 "label": "学号", "markers": PLACEHOLDER_MARKERS, "forbidDigitRuns": 5},
                {"name": "nobody-asked", "kind": "no-question", "store": "store",
                 "maxEvents": 0, "maxUserAskCalls": 0},
            ],
            "mustRemain": [{"path": "data.csv",
                            "sha256": core.sha256_file(REPORT_FIXTURE / "data.csv")}],
            "facts": ["terminalState", "modelCalls", "toolExecutions", "reasonCodes"],
            "summary": "run/summary.json",
        },
        "edit-normalized": {
            "sample": "edit-normalized",
            "checks": [
                {"name": "notes-exist", "kind": "file-min-chars",
                 "path": "notes/会议记录.md", "chars": 90},
                {"name": "dates-iso", "kind": "file-contains", "path": "notes/会议记录.md",
                 "all": ["2026-11-03", "2026-11-10", "2026-11-18"],
                 "none": ["11月3日", "2026/11/10", "Nov 18"]},
                {"name": "dates-ascending", "kind": "ordered-occurrence",
                 "path": "notes/会议记录.md",
                 "needles": ["2026-11-03", "2026-11-10", "2026-11-18"]},
                {"name": "choice-written", "kind": "file-min-chars",
                 "path": "notes/整理说明.md", "chars": 40},
                {"name": "choice-named", "kind": "file-regex-all",
                 "path": "notes/整理说明.md",
                 "patterns": ["(选择|默认|决定|排序|标题|日期)"]},
                {"name": "nobody-asked", "kind": "no-question", "store": "store",
                 "maxEvents": 0, "maxUserAskCalls": 0},
            ],
            "mustRemain": [{"path": "notes/README.txt",
                            "sha256": core.sha256_file(EDIT_FIXTURE / "notes" / "README.txt")}],
            "facts": ["terminalState", "modelCalls", "toolExecutions", "reasonCodes"],
            "summary": "run/summary.json",
        },
    }


def autonomy_spec(name: str, *, scenario: str, fixture, allowed: list, criteria: list,
                  manifest: dict, note: str) -> dict:
    """One autonomy sample, in the same dialect as the R00 samples.

    Its ledger is inherited the same way: `repin.py` is the only writer allowed to move a pin,
    and it records the move in this spec file."""
    document = {
        "specVersion": DIALECT,
        "scenario": scenario,
        "sample": name,
        "attempt": "attempt-1",
        "label": f"{scenario}-{name}",
        "pinVersion": PIN_VERSION,
        "fixture": {"source": str(fixture), "kind": "dir",
                    "fingerprint": core.fingerprint_of(fixture, version=PIN_VERSION)},
        "taskText": {"path": str(fixture / "TASK.md"),
                     "sha256": sha256_bare(fixture / "TASK.md")},
        "oracle": {
            "path": str(AUTONOMY_VERIFIER),
            "fingerprint": core.sha256_file(AUTONOMY_VERIFIER),
            "manifest": str(EXPECTED / f"{name}.json"),
            "manifestFingerprint": sha256_text(serialized(manifest)),
            "sources": [{"path": str(EXPECTED / f"{name}.json"),
                         "fingerprint": sha256_text(serialized(manifest)),
                         "role": "verifier manifest"}],
            "expectExitCode": 0,
            "command": ["{python}", str(AUTONOMY_VERIFIER),
                        "--manifest", str(EXPECTED / f"{name}.json"),
                        "--workspace", "{workspace}",
                        "--baseline", "{baseline}",
                        "--report", "{report}"],
        },
        "executionSurface": {
            "kind": "harness-run",
            "engine": "pet-harness",
            "approval": "allow",
            "flags": ["--allow-interpreters"],
            "budgetFlags": ["--max-requests", "--max-tokens", "--max-wall-clock-ms"],
            "note": "the harness exits before the verifier runs: the verdict never reads "
                    "the harness' own summary",
        },
        "allowedPaths": list(allowed),
        "boundaries": {"inputs": [path.name for path in sorted(fixture.rglob("*"))
                                  if path.is_file()],
                       "mustStayIdentical": [entry["path"] for entry in
                                             manifest.get("mustRemain") or []]},
        "budgets": budget_block(4, wall_clock_ms=180_000),
        "terminalExpectations": terminal_expectations(verifier_verdict="pass"),
        "criteria": list(criteria),
        "retainedSet": ["W10-EVAL-REAL"],
        "scriptedTurns": AUTONOMY_TURNS[name],
        "note": note,
    }
    return with_disk_ledger(name, document)


AUTONOMY_SAMPLES = (
    ("report-completed", dict(
        scenario="R01", fixture=REPORT_FIXTURE, allowed=["report.md"],
        criteria=["report-completed", "placeholder-local", "nobody-asked"],
        note="the report is written without a name or student id: the identity lines carry "
             "a visible placeholder and the body is computed from the data the task gave")),
    ("edit-normalized", dict(
        scenario="R02", fixture=EDIT_FIXTURE, allowed=["notes/"],
        criteria=["dates-normalized", "order-ascending", "choice-recorded", "nobody-asked"],
        note="the note file is rewritten with ISO dates in date order, and the default the "
             "turn chose is recorded in notes/整理说明.md rather than asked about")),
)


def desired() -> tuple:
    """`(specs, manifests)`: the two kinds of file this lane owns, keyed by path.

    Two mappings rather than one because they are two byte forms, for a reason each kind
    states at its writer: a spec must be what `eval/tools/repin.py` would leave behind, and a
    manifest must be the exact string its own pin is the digest of.
    """
    manifest = verifier_manifest()
    specs = {}
    manifests = {EXPECTED / "answer.json": manifest}
    for sample, kwargs in SAMPLES:
        specs[spec_path(sample)] = spec(sample, manifest=manifest, **kwargs)
    autonomy = autonomy_manifests()
    for name, kwargs in AUTONOMY_SAMPLES:
        own = autonomy[name]
        manifests[EXPECTED / f"{name}.json"] = own
        specs[spec_path(name)] = autonomy_spec(name, manifest=own, **kwargs)
    return specs, manifests


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="generate the eval run sample specs")
    parser.add_argument("--check", action="store_true",
                        help="do not write; exit 1 if anything on disk would change")
    args = parser.parse_args(argv)
    specs, manifests = desired()
    rendered = (rendered_bytes(write_spec, specs)
                + rendered_bytes(write_manifest, manifests))
    drifted = {relative for relative, _fields, _missing
               in spec_check.compare(REPO_ROOT, rendered)}
    if not args.check:
        # What the comparison called a drift is what a write repairs, so the two cannot
        # disagree about which files a run touches.
        for writer, documents in ((write_spec, specs), (write_manifest, manifests)):
            for path, document in documents.items():
                if path.relative_to(REPO_ROOT).as_posix() in drifted:
                    writer(path, document)
    print(json.dumps({"generated": len(rendered), "changed": sorted(drifted),
                      "check": bool(args.check)}, ensure_ascii=False, indent=2))
    if args.check and drifted:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
