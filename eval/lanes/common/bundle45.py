"""The one bundle contract the four H0-D runners write (and nothing else re-implements).

Why this file exists
--------------------
`H0-C-FIXTURES-BOUNDARY` §8 states what a judgeable run bundle contains and says
"`fx_core.Bundle` will refuse one missing part". Three of the four runners live in
`fx4/` and one in `fx1/`; if each grew its own writer the bundles would drift within a
week and the drift would look like a product difference. So the layout, the manifest
field set, the exit-code bookkeeping, the leftover-process sweep and the secret scan
are implemented exactly once, here, and every runner calls it.

The layout (per cell, i.e. per sample attempt):

    <out>/<label>/<cell>/
      bundle.json              the unified manifest (this module's `write_manifest`)
      preflight.json           environment facts gathered *before* any request
      env.json                 names only: which env vars the run used, never values
      processes/<step>.log     the child process' stdout/stderr tails
      run/
        summary.json           the turn's own record, pinned 26-key shape
        exit.json              {"exitCode", "durationMs", "argv"} of the judged process
        spec.json              byte copy of the authoritative spec
        task.json              the submission payload the model was actually given
        store/                 the store root as it was after **every** process exited
        workspace/             the workspace after the last process exited
        wire.jsonl             one row per chat request: {n, method, path, receivedAt, body}
                               -- a `TapProxy` row also carries {status, usage, bytesRelayed}
                               (W9); a scripted endpoint's row is arrival-only
        wire-models.jsonl      GET /models rows, counted separately (the contract says so)
        chain.json             multi-process chains: ordered steps with their facts
        controls.json          the driver's own clock/counter/barrier/reconcile record
        external/ledger.txt    external side-effect counter, one line per observed event
        verifier-report.json   the external verifier's own report (written by it)

Everything the manifest says is a fact this module measured: fingerprints recomputed,
exit codes from the process object, durations from a monotonic clock, request counts
from the tap file it wrote. Nothing is copied from a spec's *expectation*.

Secrets: no runner may put a provider key in a log, a bundle or a report. `Secrets`
registers the values a run could leak (read from the environment, never written) and
`scan` refuses to return success if one appears in a file this module wrote.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERSION = "h0-runners-1"

#: The bundle parts `fx_core.Bundle` requires. Kept here so a runner cannot forget one
#: and discover it only when the verifier answers exit 2.
REQUIRED = ("summary.json", "exit.json", "spec.json", "task.json", "store", "workspace")

#: Extra evidence parts, per scenario. `bundle.json` records which were written.
OPTIONAL = ("wire.jsonl", "wire-models.jsonl", "chain.json", "controls.json",
            "external/ledger.txt", "verifier-report.json")

#: Fields every manifest carries. `write_manifest` asserts this set is present, so a
#: runner that skips one fails at write time instead of at review time.
MANIFEST_FIELDS = (
    "lane", "scenario", "sample", "attempt", "label",
    "runRoot", "runDir", "createdAt",
    "spec", "inputs", "provider", "processes", "judged",
    "tap", "usage", "store", "workspace", "leftoverProcesses", "verifier",
    "deviations", "notes",
)


# --------------------------------------------------------------------- small helpers
def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def sha256_file(path) -> str:
    """`sha256:<hex>` of a file, or "absent" -- never an exception, so a manifest can
    record that something is missing instead of dying on it."""
    import hashlib

    path = Path(path)
    if not path.is_file():
        return "absent"
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _h0b_core():
    """The H0-B core: this tree's forwarding name for the single judge.

    Two things must not exist twice, and both live there: the tree fingerprint a spec pins
    (two algorithms exist in this workspace, and a bundle has to recompute with the spec's
    own) and the JSON spelling a bundle is written with. The lane ships no package, so the
    module is reached through the directory it sits in rather than through `eval.`.
    """
    import importlib

    sibling = Path(__file__).resolve().parent.parent / "h0b"
    if str(sibling) not in sys.path:
        sys.path.insert(0, str(sibling))
    return importlib.import_module("h0b_core")


def tree_digest(root, fingerprint=None) -> str:
    """Digest of a tree with the caller's own algorithm.

    Two algorithms already exist in this workspace (`h0b_core.tree_fingerprint` sorts
    raw paths, `fxlib.tree_digest` sorts `path\\0digest` rows). A spec pins one of them,
    so the bundle must recompute with the *same* one or every pin looks stale. Pass the
    function in; default to the H0-B one, which fx4's specs use.
    """
    root = Path(root)
    if fingerprint is not None:
        return fingerprint(root)
    return _h0b_core().tree_fingerprint(root)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, payload) -> Path:
    """`eval.core.write_json`, forwarded through the lane's facade -- one serialiser, one layout.

    The facade adds `default=str`, which is what a bundle needs: a manifest legitimately
    carries a `Path`, and this is the *encoder* allowing that, not a second spelling of the
    document. Three lanes had their own copy of the layout (`fxlib`, `fx3/lib/util`,
    `fx4/fx_core`); the bytes must not be able to differ per lane.
    """
    return _h0b_core().write_json(path, payload)


def copy_tree(source, target) -> None:
    source, target = Path(source), Path(target)
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "*.pyo", ".git"))


def dir_bytes(root) -> int:
    root = Path(root)
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file()) \
        if root.is_dir() else 0


def tail(text: str, limit: int = 4000) -> str:
    text = text or ""
    return text if len(text) <= limit else "…" + text[-limit:]


# ------------------------------------------------------------------------- secrets
class Secrets:
    """Values that must never reach a file this run writes.

    A runner registers the *values* (never the names' contents in a manifest), then
    `scan` reads back every file it wrote. Finding one is a hard failure: a leaked key
    in evidence would be worse than a failed batch.
    """

    def __init__(self):
        self.values: list[str] = []
        self.names: list[str] = []

    def from_env(self, name: str | None, *, min_length: int = 8) -> None:
        """Register the value of `name` when it is set and long enough to be a key."""
        if not name:
            return
        if name not in self.names:
            self.names.append(name)
        value = os.environ.get(name) or ""
        if len(value) >= min_length and value not in self.values:
            self.values.append(value)

    def scan(self, root) -> list:
        """Files under `root` that contain a registered value (checked, not assumed)."""
        hits = []
        root = Path(root)
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix in (".sqlite3", ".db", ".png", ".webp"):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for value in self.values:
                if value and value in text:
                    hits.append(str(path))
                    break
        return hits


# ------------------------------------------------------------------------ processes
class Process:
    """A real child process: start time, exit code, duration -- the only source of
    "it exited N" this module trusts."""

    def __init__(self, step: str, argv, cwd=None, env=None):
        self.step = step
        self.argv = [str(item) for item in argv]
        self.cwd = str(cwd) if cwd else None
        self.env = env
        self.proc = None
        self.started_at = None
        self.ended_at = None
        self.exit_code = None
        self.killed = False
        self.signal = None
        self._t0 = None

    # -- lifecycle -- -------------------------------------------------------------
    def start(self) -> "Process":
        self.started_at = now_iso()
        self._t0 = time.monotonic()
        self.proc = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        return self

    def kill(self, signal_name: str = "TerminateProcess") -> None:
        """Really kill it. `Popen.kill` on Windows is TerminateProcess: no handler runs,
        which is the point of a crash test."""
        if self.proc is not None and self.proc.poll() is None:
            self.killed = True
            self.signal = signal_name
            self.proc.kill()

    def wait(self, timeout: float | None = None):
        try:
            out, err = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill("driver-timeout")
            out, err = self.proc.communicate()
            self.exit_code = self.proc.returncode
            self.ended_at = now_iso()
            return {"stdout": out.decode("utf-8", "replace"),
                    "stderr": err.decode("utf-8", "replace"), "timedOut": True}
        self.exit_code = self.proc.returncode
        self.ended_at = now_iso()
        return {"stdout": out.decode("utf-8", "replace") if out else "",
                "stderr": err.decode("utf-8", "replace") if err else "",
                "timedOut": False}

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    # -- facts -- ----------------------------------------------------------------
    def duration_ms(self):
        if self._t0 is None:
            return None
        stop = time.monotonic()
        return int(round((stop - self._t0) * 1000))

    def facts(self) -> dict:
        return {"step": self.step, "argv": self.argv, "cwd": self.cwd,
                "startedAt": self.started_at, "endedAt": self.ended_at,
                "exitCode": self.exit_code, "durationMs": self.duration_ms(),
                "killed": self.killed, "signal": self.signal}


def run_capture(step: str, argv, *, cwd=None, env=None, timeout=600.0) -> dict:
    """One short child process (a preflight probe, `doctor`, a verifier)."""
    process = Process(step, argv, cwd=cwd, env=env).start()
    result = process.wait(timeout=timeout)
    return {**process.facts(), **result}


HARNESS_PROCESS_NAME = "pet-harness"


def leftover_processes(marker: str = "", name: str = HARNESS_PROCESS_NAME) -> list:
    """Harness processes still alive that mention `marker` (a run root) or any harness
    process when no marker is given.

    The point of the sweep: a bundle whose kill or cancel leaked a live child is not a
    clean sample, and a *later* sample sharing the machine would then be measuring two
    processes. Names never contain the whole command line, so this asks PowerShell for
    it (Windows) and falls back to "could not observe" rather than to "none".
    """
    script = (
        "Get-CimInstance Win32_Process | Where-Object { $_.Name -like '"
        + name + "*' } | ForEach-Object { $_.ProcessId.ToString() + \"\\t\" + "
        "$_.CommandLine }"
    )
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
    try:
        result = subprocess.run(argv, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return [{"pid": None, "commandLine": None, "observed": False,
                 "error": f"leftover sweep failed: {error}"}]
    rows = []
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        pid, _, command = line.partition("\t")
        if marker and marker.replace("\\", "\\\\") not in command and marker not in command:
            continue
        rows.append({"pid": pid.strip(), "commandLine": command.strip()[:600],
                     "observed": True})
    return rows


# --------------------------------------------------------------------------- cells
class Cell:
    """One sample attempt's directories, and the refusal to overwrite evidence."""

    def __init__(self, out_root, label: str, scenario: str, sample: str,
                 attempt: str = "attempt-1"):
        self.out_root = Path(out_root)
        self.label = label
        self.scenario = scenario
        self.sample = sample
        self.attempt = attempt
        self.root = self.out_root / label / sample
        self.run_dir = self.root / "run"
        self.store = self.root / "store"
        self.workspace = self.root / "workspace"
        self.baseline = self.root / "baseline"
        self.report = self.root / "verify-post.json"
        self.processes_dir = self.root / "processes"
        self.external = self.run_dir / "external"

    def prepare(self, *, force: bool = False) -> None:
        if self.root.exists():
            existing = [path for path in self.root.rglob("*") if path.is_file()]
            if existing and not force:
                raise SystemExit(
                    f"{self.root} already holds {len(existing)} file(s): refusing to "
                    f"overwrite evidence. Pick another --label or pass --force.")
            shutil.rmtree(self.root)
        for path in (self.run_dir, self.external, self.processes_dir):
            path.mkdir(parents=True, exist_ok=True)

    # -- writing -- ---------------------------------------------------------------
    def write_process_log(self, process: Process, result: dict) -> Path:
        path = self.processes_dir / f"{process.step}.log"
        path.write_text(
            "argv: " + json.dumps(process.argv, ensure_ascii=False) + "\n"
            + f"exitCode: {process.exit_code}\n"
            + f"durationMs: {process.duration_ms()}\n"
            + f"killed: {process.killed}\n"
            + "--- stdout ---\n" + tail(result.get("stdout") or "")
            + "\n--- stderr ---\n" + tail(result.get("stderr") or "") + "\n",
            encoding="utf-8")
        return path

    def stage_inputs(self, *, spec_path, task_path, fixture_workspace,
                     extra_tasks=()) -> dict:
        """Copy the pinned spec and every submission payload into the bundle.

        `spec.json` is a byte copy: the verifier refuses a bundle whose spec differs
        from the authoritative one, which is what stops a run from judging itself
        under looser limits than the ones it was planned with.
        """
        shutil.copy2(Path(spec_path), self.run_dir / "spec.json")
        shutil.copy2(Path(task_path), self.run_dir / "task.json")
        for index, path in enumerate(extra_tasks, 1):
            shutil.copy2(Path(path), self.run_dir / f"task-{index}.json")
        copy_tree(fixture_workspace, self.workspace)
        return {"spec": str(self.run_dir / "spec.json"),
                "task": str(self.run_dir / "task.json")}

    def write_summary(self, payload: dict, *, source: str) -> Path:
        """The turn's own record. `_source` says where the keys came from, because a
        serve-mode turn has no stdout summary and pretending it does would be a lie."""
        body = dict(payload)
        body["_source"] = source
        return write_json(self.run_dir / "summary.json", body)

    def write_exit(self, *, exit_code, duration_ms, argv, **extra) -> Path:
        return write_json(self.run_dir / "exit.json",
                          {"exitCode": exit_code, "durationMs": duration_ms,
                           "argv": list(argv), **extra})

    def write_wire(self, rows, models_rows=()) -> dict:
        """`wire.jsonl` = chat requests only. `GET /models` is counted apart because the
        contract counts model requests, and a capability probe is not an answer."""
        path = self.run_dir / "wire.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        if models_rows:
            models_path = self.run_dir / "wire-models.jsonl"
            with models_path.open("w", encoding="utf-8") as handle:
                for row in models_rows:
                    handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        return {"path": str(path), "requests": len(rows),
                "modelsRequests": len(models_rows)}

    def write_chain(self, steps) -> Path:
        return write_json(self.run_dir / "chain.json", {"steps": list(steps)})

    def write_controls(self, payload) -> Path:
        return write_json(self.run_dir / "controls.json", payload)

    def write_ledger(self, lines) -> Path:
        path = self.run_dir / "external" / "ledger.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line if line.endswith("\n") else line + "\n"
                                for line in lines), encoding="utf-8")
        return path

    def finalize_store(self) -> dict:
        """Copy the store after every process is gone, with the WAL folded in."""
        copy_tree(self.store, self.run_dir / "store")
        return {"path": str(self.run_dir / "store"),
                "digest": tree_digest(self.run_dir / "store"),
                "bytes": dir_bytes(self.run_dir / "store")}

    def finalize_workspace(self) -> dict:
        copy_tree(self.workspace, self.run_dir / "workspace")
        files = [path for path in (self.run_dir / "workspace").rglob("*") if path.is_file()]
        return {"path": str(self.run_dir / "workspace"),
                "digest": tree_digest(self.run_dir / "workspace"),
                "files": len(files)}

    def missing_parts(self) -> list:
        return [name for name in REQUIRED if not (self.run_dir / name).exists()]


# ------------------------------------------------------------------------- verifier
def verifier_command(spec: dict, cell: Cell, python_exe: str | None = None) -> list:
    """The spec's own verifier argv, with `{cell}` resolved. It is read out of the spec
    on purpose: a runner that typed its own verifier command could drift from the one
    the matrix planned."""
    entries = spec.get("criteria") or []
    for entry in entries:
        if entry.get("kind") == "command":
            argv = [str(item) for item in entry.get("argv") or []]
            resolved = [item.replace("{cell}", str(cell.root)) for item in argv]
            if python_exe:
                resolved[0] = python_exe
            return resolved
    raise SystemExit("the spec names no command criterion: no verifier to run")


def run_verifier(spec: dict, cell: Cell, *, python_exe=None, timeout=600.0) -> dict:
    """Run the external verifier **after** the harness is gone, and keep its exit code."""
    argv = verifier_command(spec, cell, python_exe)
    result = run_capture(f"{cell.sample}:verifier", argv, cwd=cell.root, timeout=timeout)
    report_path = cell.run_dir / "verifier-report.json"
    report = None
    if report_path.is_file():
        try:
            report = read_json(report_path)
        except ValueError:
            report = None
    return {"argv": argv, "exitCode": result["exitCode"],
            "durationMs": result["durationMs"],
            "stdout": tail(result.get("stdout") or "", 2000),
            "reportPath": str(report_path),
            "verdict": (report or {}).get("verdict"),
            "failed": (report or {}).get("failed"),
            "checks": len((report or {}).get("checks") or {}),
            "timedOut": result.get("timedOut", False)}


# ------------------------------------------------------------------------- manifest
def _input_row(path, pinned: str | None, fingerprint) -> dict:
    actual = tree_digest(path, fingerprint)
    return {"path": str(path), "pinned": pinned, "actual": actual,
            "ok": bool(pinned) and actual == pinned}


def write_manifest(cell: Cell, payload: dict) -> Path:
    missing = [name for name in MANIFEST_FIELDS if name not in payload]
    if missing:
        raise SystemExit(f"manifest is missing {missing} (the bundle contract requires "
                         f"every field; a partial manifest is not evidence)")
    body = {"bundleVersion": VERSION, **payload}
    body["parts"] = {"required": list(REQUIRED),
                     "present": [name for name in REQUIRED + OPTIONAL
                                 if (cell.run_dir / name).exists()]}
    body["missingParts"] = cell.missing_parts()
    return write_json(cell.root / "bundle.json", body)


def preflight_row(name: str, ok: bool, detail: str, **extra) -> dict:
    return {"check": name, "ok": bool(ok), "detail": detail, **extra}


def write_preflight(cell: Cell, rows) -> Path:
    problems = [row for row in rows if not row["ok"]]
    return write_json(cell.root / "preflight.json",
                      {"rows": list(rows), "problems": [row["check"] for row in problems],
                       "ok": not problems})


SLACK_BYTES = 1_500_000_000


def disk_free_bytes(root) -> int:
    """Free bytes on the volume that holds `root` (the batch must not fill the disk)."""
    target = Path(root)
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        usage = shutil.disk_usage(str(target))
    except OSError:
        return -1
    return int(usage.free)
