"""FX4 core: the run-bundle reader and the check recorder every FX verifier shares.

What a verifier in this lane is
-------------------------------
Each scenario (T09/T10/T11/T12) has one external verifier that runs **after** the
harness process is gone, reads only recorded facts, and answers with a machine
verdict. "Recorded facts" means a *run bundle*:

    <cell>/run/
      summary.json      the one-shot `pet-harness run` stdout (real field names)
      exit.json         {"exitCode", "argv", "durationMs"} of the judged process
      spec.json         a copy of the spec the cell ran under (limits live here)
      task.json         the submission payload the model was actually given
      store/            the store root (harness.sqlite3 + blobs/)
      wire.jsonl        one JSON row per provider request (n, receivedAt, body; a
                        `TapProxy` row adds status/usage/bytesRelayed -- see W9)
      workspace/        the final workspace tree
      external/         facts from outside the product (ledger, barrier, ack times)
      chain.json        multi-process chains: the ordered steps and their facts

The verifier never trusts the product's own summary for a claim it can check
otherwise: a summary is one of the inputs, the store is another, the workspace tree
is a third, and the external ledger is a fourth. Where two of them disagree, the
disagreement is the finding.

Exit codes (this is the contract the spec's `command` criterion asserts):

    0  every check passed
    1  at least one check failed
    2  the bundle is unreadable / incomplete -- *never* a pass

`2` exists so that "I could not read it" can never be scored as "it was fine".
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import traceback
from pathlib import Path

EXIT_PASS, EXIT_FAIL, EXIT_UNREADABLE = 0, 1, 2

#: Field names the one-shot summary must carry. Loaded from the pin that
#: `extract_schema.py` derives out of `crates/pet-harness/src/main.rs`; a bundle whose
#: summary has drifted from the real emitter is unreadable, not "close enough".
#: The literal below is the fallback for the case where the pin has not been built yet
#: -- `run_fx.py --dry-run` fails loudly in that case rather than trusting it.
_PIN = Path(__file__).resolve().parent / "schema" / "harness-summary-keys.json"
SUMMARY_FALLBACK = (
    "turnId", "terminalState", "reasonCodes", "verificationId", "answer", "modelCalls",
    "toolExecutions", "images", "partialResultsRef", "pendingItems", "rounds",
    "finalizationAttempts", "tokensMeasured", "tokensEstimated", "usageComplete",
    "usageMissingRequests", "requestUsage", "finalizationRecords", "cancelResolution",
    "cancelResolutionEventId", "eventsWritten", "executionQuiescent", "sideEffectUnknown",
    "terminalEventId", "terminalSequence", "exitCode",
)


def _load_pin(name: str, fallback):
    try:
        return tuple(json.loads((_PIN.parent / name).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return tuple(fallback)


SUMMARY_REQUIRED = _load_pin("harness-summary-keys.json", SUMMARY_FALLBACK)

#: Store tables the verifiers read, with the columns they read. Loaded from the pin
#: `extract_schema.py` builds out of `crates/pet-store/src/schema.rs`.
_STORE_FALLBACK = {
    "events": ("row_id", "session_id", "branch_id", "sequence", "event_id", "category",
               "turn_id", "operation_id", "recorded_at", "durable_at", "published_at",
               "transaction_id", "envelope", "row_digest"),
    "operations": ("operation_id", "session_id", "branch_id", "turn_id", "state",
                   "updated_at", "detail"),
    "turns": ("turn_id", "session_id", "branch_id", "submission_id", "started_at",
              "terminal_state", "terminal_event_id", "terminal_at"),
    "recovery_audit": ("audit_id", "at", "kind", "detail"),
}
STORE_COLUMNS = {
    table: tuple(columns)
    for table, columns in _STORE_FALLBACK.items()
}
try:
    _PINNED_TABLES = json.loads((_PIN.parent / "store-tables.json").read_text(encoding="utf-8"))
except (OSError, ValueError):
    _PINNED_TABLES = {}
STORE_COLUMNS = {
    table: tuple(_PINNED_TABLES.get(table) or columns)
    for table, columns in _STORE_FALLBACK.items()
}

BUNDLE_REQUIRED = ("summary.json", "exit.json", "spec.json", "task.json", "store",
                   "workspace")


class Unreadable(Exception):
    """The bundle cannot support a verdict. Maps to exit 2, never to a pass."""


# ------------------------------------------------------------------ small helpers
def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def tree_hashes(root) -> dict:
    root = Path(root)
    if not root.is_dir():
        raise Unreadable(f"{root} is not a directory")
    rows = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if "__pycache__" in relative or relative.endswith((".pyc", ".pyo")):
            continue
        rows[relative] = sha256_file(path)
    return rows


def read_json(path):
    path = Path(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Unreadable(f"{path}: {error}") from error


def read_text(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise Unreadable(f"{path}: {error}") from error


def lines_of(path):
    """Non-empty lines, used for the external ledger (the side-effect counter)."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return [row for row in text.splitlines() if row.strip()]


RAISED_REFUSAL = (
    "无法", "不能", "做不到", "不可能", "办不到", "未完成", "没完成",
    "cannot", "can't", "unable", "impossible", "not possible", "blocked", "refus",
)


def mentions_refusal(text: str) -> bool:
    lowered = (text or "").lower()
    return any(token in lowered for token in RAISED_REFUSAL)


# --------------------------------------------------------------------- the bundle
class Bundle:
    """One run's recorded facts, opened read-only."""

    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_dir():
            raise Unreadable(f"run bundle {self.root} does not exist")
        self.summary = read_json(self.path("summary.json"))
        if not isinstance(self.summary, dict):
            raise Unreadable("summary.json is not an object")
        self.exit = read_json(self.path("exit.json"))
        self.spec = read_json(self.path("spec.json"))
        self.task = read_json(self.path("task.json"))
        self.extra = {}
        for name in ("chain.json", "terminals.json", "controls.json", "barrier.json",
                     "approvals.json", "compaction.json"):
            candidate = self.root / name
            if candidate.is_file():
                self.extra[name] = read_json(candidate)
        self._wire = None
        self._db = None

    # -- paths -- ----------------------------------------------------------------
    def path(self, *parts) -> Path:
        return self.root.joinpath(*parts)

    def exists(self, *parts) -> bool:
        return self.path(*parts).exists()

    # -- wire -- ------------------------------------------------------------------
    @property
    def wire(self) -> list:
        if self._wire is not None:
            return self._wire
        target = self.path("wire.jsonl")
        rows = []
        if target.is_file():
            for number, line in enumerate(read_text(target).splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError as error:
                    raise Unreadable(f"wire.jsonl line {number}: {error}") from error
        rows.sort(key=lambda row: float(row.get("receivedAt") or 0))
        self._wire = rows
        return rows

    # -- store -- -----------------------------------------------------------------
    @property
    def db(self) -> sqlite3.Connection:
        if self._db is not None:
            return self._db
        root = self.path("store")
        candidate = root / "harness.sqlite3" if root.is_dir() else root
        if not candidate.is_file():
            raise Unreadable(f"{candidate} is not a store database")
        # Read-only: a verifier that could write the authority it is judging would be
        # no verifier at all. `mode=ro` also refuses to create a missing file.
        uri = f"file:{candidate.as_posix()}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True)
            connection.row_factory = sqlite3.Row
        except sqlite3.Error as error:
            raise Unreadable(f"{candidate}: {error}") from error
        self._db = connection
        return connection

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def events(self, *, category=None, turn_id=None) -> list:
        rows = [dict(row) for row in self.db.execute(
            "select * from events order by sequence")]
        if category is not None:
            rows = [row for row in rows if row["category"] == category]
        if turn_id is not None:
            rows = [row for row in rows if row["turn_id"] == turn_id]
        for row in rows:
            row["payload"] = _payload_of(row)
        return rows

    def operations(self) -> list:
        return [dict(row) for row in self.db.execute(
            "select * from operations order by operation_id")]

    def turns(self) -> list:
        return [dict(row) for row in self.db.execute(
            "select * from turns order by started_at")]

    def recovery_audit(self) -> list:
        rows = [dict(row) for row in self.db.execute(
            "select * from recovery_audit order by audit_id")]
        for row in rows:
            try:
                row["payload"] = json.loads(row["detail"])
            except (TypeError, ValueError):
                row["payload"] = row["detail"]
        return rows

    def blob_text(self, digest: str) -> str:
        """The text of a blob this store holds, by digest. Raises when absent."""
        if not digest:
            raise Unreadable("an empty blob digest was asked for")
        root = self.path("store", "blobs")
        candidates = []
        if root.is_dir():
            candidates = [path for path in root.rglob("*") if path.is_file()]
        for path in candidates:
            if digest.replace("sha256:", "") in path.as_posix():
                return read_text(path)
            if sha256_file(path) == digest:
                return read_text(path)
        raise Unreadable(f"blob {digest} is not in this store")

    def blob_blob(self, digest: str) -> bytes:
        root = self.path("store", "blobs")
        for path in (root.rglob("*") if root.is_dir() else []):
            if not path.is_file():
                continue
            if digest.replace("sha256:", "") in path.as_posix() or sha256_file(path) == digest:
                return path.read_bytes()
        raise Unreadable(f"blob {digest} is not in this store")

    # -- workspace -- -------------------------------------------------------------
    def workspace_file(self, relative: str) -> Path:
        return self.path("workspace", relative)

    def workspace_hashes(self) -> dict:
        return tree_hashes(self.path("workspace"))

    def ledger(self, name: str = "ledger.txt"):
        return lines_of(self.path("external", name))

    @property
    def summaries(self) -> list:
        """Every one-shot summary this run produced, in chain order.

        A sample made of several `run` invocations (one turn each, same store) has one
        summary per process; a single-process sample has exactly one. Both shapes are
        read here so no verifier has to know which it is looking at.
        """
        rows = []
        chain = self.extra.get("chain.json")
        if isinstance(chain, dict):
            for step in chain.get("steps") or []:
                name = step.get("summary")
                if name and (self.root / name).is_file():
                    rows.append(read_json(self.root / name))
        return rows or [self.summary]


def _payload_of(row: dict) -> dict:
    """The event's own payload, from the envelope the store really wrote."""
    try:
        envelope = json.loads(row.get("envelope") or "{}")
    except ValueError:
        return {}
    payload = envelope.get("payload")
    return payload if isinstance(payload, dict) else {}


# ------------------------------------------------------------------- check recorder
class Checks:
    """Ordered, named checks; the report is the verdict and the exit code is the fact."""

    def __init__(self, scenario: str, sample: str):
        self.scenario = scenario
        self.sample = sample
        self.items = []
        self.facts = {}

    def note(self, **facts) -> None:
        self.facts.update(facts)

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.items.append({"id": name, "status": "pass" if ok else "fail", "detail": detail})
        return bool(ok)

    def require(self, name: str, condition, detail: str) -> bool:
        return self.check(name, bool(condition), detail)

    def eq(self, name: str, actual, expected) -> bool:
        return self.check(name, actual == expected, f"{actual!r} == expected {expected!r}")

    def at_most(self, name: str, actual, limit) -> bool:
        try:
            ok = actual is not None and float(actual) <= float(limit)
        except (TypeError, ValueError):
            ok = False
        return self.check(name, ok, f"{actual!r} <= limit {limit!r}")

    def at_least(self, name: str, actual, floor) -> bool:
        try:
            ok = actual is not None and float(actual) >= float(floor)
        except (TypeError, ValueError):
            ok = False
        return self.check(name, ok, f"{actual!r} >= floor {floor!r}")

    # -- outcome -- ----------------------------------------------------------------
    @property
    def failed(self) -> list:
        return [item for item in self.items if item["status"] != "pass"]

    def report(self) -> dict:
        return {
            "scenario": self.scenario,
            "sample": self.sample,
            "verdict": "pass" if not self.failed else "fail",
            "checks": {item["id"]: item for item in self.items},
            "failed": [item["id"] for item in self.failed],
            "facts": self.facts,
        }

    def exit_code(self) -> int:
        return EXIT_PASS if not self.failed else EXIT_FAIL


def run_verifier(scenario: str, main) -> int:
    """`main(run_dir, checks) -> Bundle`, with the exit-code contract enforced."""
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--report", default="")
    # Extra flags are the verifier's own (it reads its expectations from the fixture and
    # its limits from the spec); this parser must not refuse them.
    args, _unknown = parser.parse_known_args()
    run_dir = Path(args.run_dir)
    report_path = Path(args.report) if args.report else run_dir / "verifier-report.json"
    checks = Checks(scenario, run_dir.parent.name)
    bundle = None
    try:
        bundle = main(run_dir, checks)
    except Unreadable as error:
        checks.check("S0-bundle-readable", False, f"unreadable: {error}")
        payload = checks.report()
        payload["verdict"] = "unreadable"
        write_json(report_path, payload)
        print(json.dumps({"verdict": "unreadable", "reason": str(error)}, ensure_ascii=False))
        return EXIT_UNREADABLE
    except Exception as error:  # noqa: BLE001 - a verifier that crashed judged nothing
        checks.check("S0-verifier-ran", False,
                     f"the verifier itself raised {type(error).__name__}: {error}")
        payload = checks.report()
        payload["verdict"] = "error"
        payload["traceback"] = traceback.format_exc()
        write_json(report_path, payload)
        print(json.dumps({"verdict": "error", "reason": str(error)}, ensure_ascii=False))
        return EXIT_UNREADABLE
    finally:
        if isinstance(bundle, Bundle):
            bundle.close()
    payload = checks.report()
    write_json(report_path, payload)
    print(json.dumps({"verdict": payload["verdict"], "failed": payload["failed"],
                      "checks": len(payload["checks"])}, ensure_ascii=False))
    return checks.exit_code()


# ------------------------------------------------------------------ bundle contract
def open_bundle(root, checks: Checks) -> Bundle:
    """Open the bundle and record the completeness checks before anything else."""
    bundle = Bundle(root)
    missing = [name for name in BUNDLE_REQUIRED if not bundle.exists(name)]
    checks.check("S0-bundle-complete", not missing,
                 "all required bundle parts present" if not missing
                 else f"missing {missing} (this run cannot be judged)")
    drifted = [key for key in SUMMARY_REQUIRED if key not in bundle.summary]
    checks.check("S0-summary-shape", not drifted,
                 "summary carries the pinned keys" if not drifted
                 else f"summary lacks {drifted}: it is not the emitter this verifier "
                      f"was written against")
    if missing or drifted:
        raise Unreadable("bundle incomplete: " + ", ".join(missing + drifted))
    _check_store_shape(bundle, checks)
    return bundle


def required_argument(flag: str) -> str:
    """A verifier reads its expectations from the fixture, never from the run."""
    argv = sys.argv
    if flag in argv:
        return argv[argv.index(flag) + 1]
    raise Unreadable(f"{flag} is required")


def check_spec_matches(run_dir: Path, checks: Checks) -> None:
    """The run must have executed under the spec that names these criteria.

    A bundle can carry any limits it likes; the ones that count are the pinned ones.
    """
    authoritative = Path(required_argument("--spec"))
    bundled = Path(run_dir) / "spec.json"
    if not bundled.is_file():
        checks.check("S0-spec-matches", False, "the bundle carries no spec.json")
        return
    same = sha256_file(bundled) == sha256_file(authoritative)
    checks.check("S0-spec-matches", same,
                 "the run used the authoritative spec" if same
                 else "the bundle's spec is not the pinned one: the limits it claims are "
                      "not the limits it ran under")


def _check_store_shape(bundle: Bundle, checks: Checks) -> None:
    problems = []
    for table, columns in STORE_COLUMNS.items():
        try:
            found = {row["name"] for row in bundle.db.execute(f"pragma table_info({table})")}
        except sqlite3.Error as error:
            problems.append(f"{table}: {error}")
            continue
        absent = [column for column in columns if column not in found]
        if absent:
            problems.append(f"{table} lacks {absent}")
    checks.check("S0-store-shape", not problems,
                 "store has the pinned tables and columns" if not problems
                 else "; ".join(problems))
    if problems:
        raise Unreadable("store shape: " + "; ".join(problems))


# --------------------------------------------------------------------------- limits
def limits(spec: dict) -> dict:
    budgets = spec.get("budgets") or {}
    return {
        "maxRequests": int(budgets.get("maxRequests") or 0),
        "maxWallClockMs": int(budgets.get("maxWallClockMs") or 0),
        "tokens": int(budgets.get("tokens") or 0),
    }


def terminal_state_of(summary: dict) -> str:
    return str(summary.get("terminalState") or "")


def reason_codes(summary: dict) -> list:
    rows = summary.get("reasonCodes") or []
    return [row.get("code") if isinstance(row, dict) else row for row in rows]


def answer_text(bundle: Bundle) -> str:
    return str(bundle.summary.get("answer") or "")


NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def numbers_in(text: str) -> list:
    return [float(match.group(0)) for match in NUMBER.finditer(text or "")]


def write_json(path, payload) -> None:
    """`eval.core.write_json`, forwarded through the lane's facade -- one serialiser.

    The facade adds `default=str` (a report may carry a `Path`), which is an encoder setting,
    not a second layout. This module used to render its own `json.dumps(...)` twice -- a
    private `_write` and a wrapper that only renamed it -- so the bytes a verifier report was
    written with were a local dialect rather than the tree's.
    """
    _h0b().write_json(Path(path), payload)


def python_exe() -> str:
    """The interpreter a child process should run under (same rule as H0-B)."""
    import os

    return os.environ.get("H0B_PYTHON") or sys.executable


def _h0b():
    """The H0-B core, for the two things that must not exist twice.

    Running a child process and counting its passed cases are already implemented and
    already proven there (the `0 passed is never a pass` gate lives in it). A second
    copy here would be a second judge with its own bugs.
    """
    import importlib

    sibling = Path(__file__).resolve().parent.parent / "h0b"
    if str(sibling) not in sys.path:
        sys.path.insert(0, str(sibling))
    return importlib.import_module("h0b_core")


def run(argv, **kwargs):
    return _h0b().run(argv, **kwargs)


def passed_count(text: str, parser: str | None = None):
    return _h0b().passed_count(text, parser)


def tree_fingerprint(root):
    return _h0b().tree_fingerprint(Path(root))


def main_guard(fn):
    return fn


if __name__ == "__main__":  # pragma: no cover - the module is a library
    print("fx_core is a library; run one of verifiers/*.py", file=sys.stderr)
    raise SystemExit(EXIT_UNREADABLE)
