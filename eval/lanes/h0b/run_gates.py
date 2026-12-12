"""Run H0-B gate specs: one spec in, one judged cell out, real exit codes on record.

Three execution surfaces (`surface.kind`), because the cells ask three different
questions and a single surface would have to fake two of them:

  harness-run  a real `pet-harness` child. `surface.provider` picks either the
               in-process scripted provider (`--script`) or the recording fake
               endpoint (`fake-http`, see `fake_model.py`). The child's own JSON
               summary, its real exit code, the workspace hashes before/after and
               every byte in its store are kept.
  probe        a real Python child that drives product modules or the IPC client and
               prints one JSON object. Used where the question is about the product's
               own layer (the capability snapshot, the legacy registry, the IPC
               topologies) and no model is involved at all.
  command      nothing but the spec's own commands: `prepare` builds the tree and the
               criteria run the verifier. Used for the counterfactual battery.

Every cell also records the fingerprints it pinned. A pin that no longer matches is
`stale`: a failure with its own reason, never a pass -- otherwise a gate silently
starts grading a different tree than the one it was written against.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import h0b_core as core  # noqa: E402
from fake_model import ScriptedEndpoint  # noqa: E402

#: The product tree these probes drive. It is *not* inside this repo -- `eval/` is a copy of
#: what was migrated out of the archive, and the product is a separate checkout -- so there is
#: nothing here to derive it from: a derived root would name this harness worktree, and a
#: probe pointed at the harness repo instead of the product fails slowly, inside the child, as
#: a missing module rather than loudly at resolution. Hence the entry names it and the fallback
#: stays, spelled the one way `probes/ipc_probe.py` and `probes/product_capability.py` already
#: spell it; a gate that dropped the fallback would work only on machines that exported the
#: entry and crash on every other one.
PRODUCT = Path(os.environ.get("DSH_PET_REPO") or "D:/dsh-pet-wt-main")
FAKE_KEY = "sk-h0b-not-a-real-key"
FAKE_KEY_ENV = "H0B_FAKE_KEY"


# ------------------------------------------------------------------ preparation
def _resolve(value, cell_dir: Path) -> Path:
    text = str(value)
    if text.startswith("cell:"):
        return cell_dir / text[5:]
    return Path(text)


def prepare(spec, cell_dir: Path) -> list:
    """Build the cell's workspace from the fixture/overlays the spec names."""
    log = []
    plan = spec.raw.get("prepare") or {}
    for step in plan.get("copy", []):
        source, dest = _resolve(step["from"], cell_dir), _resolve(step["to"], cell_dir)
        if dest.exists():
            shutil.rmtree(dest)
        if source.is_dir():
            shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
        log.append(f"copy {source} -> {dest}")
    for step in plan.get("overlay", []):
        source, dest = _resolve(step["from"], cell_dir), _resolve(step["to"], cell_dir)
        dest.mkdir(parents=True, exist_ok=True)
        for path in sorted(source.rglob("*")):
            if not path.is_file() or "__pycache__" in path.as_posix():
                continue
            target = dest / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            log.append(f"overlay {path} -> {target}")
    for step in plan.get("write", []):
        target = _resolve(step["path"], cell_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(step["text"], encoding="utf-8")
        log.append(f"write {target}")
    for step in plan.get("delete", []):
        target = _resolve(step, cell_dir)
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        log.append(f"delete {target}")
    for step in plan.get("mkdir", []):
        target = _resolve(step, cell_dir)
        target.mkdir(parents=True, exist_ok=True)
        log.append(f"mkdir {target}")
    for step in plan.get("run", []):
        argv = [
            str(part).format(cell=str(cell_dir), python=core.python_exe())
            for part in step["argv"]
        ]
        timeout = float(step.get("timeoutSeconds", 300))
        result = core.run(argv, cwd=Path(step.get("cwd") or PRODUCT), timeout=timeout)
        log.append(f"run {' '.join(argv)} -> exit {result['exitCode']!r}")
        if step.get("expectExitCode") is not None and result["exitCode"] != step["expectExitCode"]:
            raise core.SpecError(
                f"prepare step {argv[0]} exited {result['exitCode']!r}, "
                f"expected {step['expectExitCode']!r}: {result['stderr'][-800:]}"
            )
    return log


# --------------------------------------------------------------------- surfaces
def _harness_argv(spec, cell_dir: Path, base_url: str | None) -> list:
    surface = spec.raw["surface"]
    workspace = _resolve(surface.get("workspace", "cell:workspace"), cell_dir)
    store = _resolve(surface.get("store", "cell:store"), cell_dir)
    task = _resolve(surface.get("task", "cell:task.json"), cell_dir)
    argv = [
        str(core.harness_binary(surface.get("binary"))),
        "run",
        "--root", str(store),
        "--workspace", str(workspace),
    ]
    provider = surface.get("provider", "script")
    if provider == "script":
        argv += ["--script", str(_resolve(surface["script"], cell_dir))]
    else:
        argv += [
            "--provider", "openai",
            "--model", surface.get("model") or "h0b-fake-model",
            "--base-url", base_url,
            "--api-key-env", surface.get("apiKeyEnv") or FAKE_KEY_ENV,
            "--context-window", str(surface.get("contextWindow") or 131072),
            "--max-output-tokens", str(surface.get("maxOutputTokens") or 8192),
        ]
        if surface.get("capabilities"):
            argv += ["--capabilities", json.dumps(surface["capabilities"])]
    argv += ["--task", str(task), "--approval", str(surface.get("approval") or "allow")]
    for flag in surface.get("flags") or []:
        argv.append(str(flag))
    for key in ("maxRequests", "maxTokens", "budgetTokens", "maxWallClockMs"):
        if surface.get(key) is not None:
            flag = {
                "maxRequests": "--max-requests",
                "maxTokens": "--max-tokens",
                "budgetTokens": "--budget-tokens",
                "maxWallClockMs": "--max-wall-clock-ms",
            }[key]
            argv += [flag, str(surface[key])]
    if surface.get("verification"):
        argv += ["--verification", str(_resolve(surface["verification"], cell_dir))]
    return argv


def run_probe(spec, cell_dir: Path, budget: dict, extra: list | None = None) -> dict:
    surface = spec.raw["surface"]
    script = _resolve(surface.get("probe") or spec.raw.get("probeScript"), cell_dir)
    argv = [core.python_exe(), str(script), "--cell", spec.sample, "--cell-dir", str(cell_dir)]
    argv += [str(item) for item in (extra if extra is not None else surface.get("args") or [])]
    env = dict(surface.get("env") or {})
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env.setdefault("DSH_PET_REPO", str(PRODUCT))
    result = core.run(argv, cwd=PRODUCT, timeout=budget["timeoutSeconds"], env=env)
    probe = None
    for line in reversed((result["stdout"] or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            probe = json.loads(line)
        except ValueError:
            continue
        break
    (cell_dir / "probe-stdout.txt").write_text(
        (result["stdout"] or "") + "\n--- stderr ---\n" + (result["stderr"] or ""),
        encoding="utf-8",
    )
    return {"run": result, "probe": probe, "argv": argv}


def run_harness(spec, cell_dir: Path, budget: dict) -> dict:
    surface = spec.raw["surface"]
    workspace = _resolve(surface.get("workspace", "cell:workspace"), cell_dir)
    store = _resolve(surface.get("store", "cell:store"), cell_dir)
    before = core.workspace_hashes(workspace)
    env = dict(surface.get("env") or {})
    probe = None
    if surface.get("envFrom"):
        # The declaration the child receives is the one the *product* computes from the
        # user's switches. Writing it into the spec would make the gate grade a hand
        # copy of the mechanism instead of the mechanism.
        from_probe = run_probe(spec, cell_dir, budget, extra=surface["envFrom"].get("args"))
        probe = from_probe.get("probe")
        if probe is None:
            raise core.SpecError(
                "the capability probe produced no JSON: "
                + (from_probe["run"].get("stderr") or "")[-600:]
            )
        env.update({str(key): str(value)
                    for key, value in (probe.get("declaration") or {}).get("env", {}).items()})
    endpoint = None
    base_url = None
    if surface.get("provider") == "fake-http":
        turns = spec.raw.get("fakeTurns") or []
        endpoint = ScriptedEndpoint(turns, record_path=cell_dir / "requests.jsonl")
        base_url = endpoint.start()
        env[surface.get("apiKeyEnv") or FAKE_KEY_ENV] = FAKE_KEY
    argv = _harness_argv(spec, cell_dir, base_url)
    try:
        result = core.run(argv, cwd=workspace, timeout=budget["timeoutSeconds"], env=env)
    finally:
        if endpoint is not None:
            endpoint.stop()
    after = core.workspace_hashes(workspace)
    summary = None
    try:
        summary = json.loads(result["stdout"])
    except (TypeError, ValueError):
        summary = None
    requests = endpoint.chat_requests() if endpoint is not None else []
    return {
        "run": result,
        "summary": summary,
        "probe": probe,
        "workspace": workspace,
        "store": store,
        "workspaceBefore": before,
        "workspaceAfter": after,
        "wireRequests": [
            {
                "n": row["n"],
                "toolNames": [
                    item.get("function", {}).get("name")
                    for item in (row["body"].get("tools") or [])
                ],
                "systemText": _system_text(row["body"]),
                "maxTokens": row["body"].get("max_tokens"),
                "messages": _message_roles(row["body"]),
            }
            for row in requests
        ],
        "wireBodies": [json.dumps(row["body"], ensure_ascii=False) for row in requests],
        "wireRequestCount": len(requests),
        "argv": argv,
    }


def _system_text(body: dict) -> str:
    for message in body.get("messages") or []:
        if message.get("role") == "system":
            content = message.get("content")
            if isinstance(content, str):
                return content
            return json.dumps(content, ensure_ascii=False)
    return ""


def _message_roles(body: dict) -> list:
    return [message.get("role") for message in body.get("messages") or []]


def check_pins(spec, cell_dir: Path) -> tuple:
    """Compare every pinned fingerprint with the tree it names. Mismatch = `stale`.

    Each pin is re-read from wherever the cell's own run would read it (`pin_source`): a
    pin whose source *is* the harness slot follows `PET_HARNESS_BIN` like the spawn does,
    and every other pinned path is read as written. Reading `source` verbatim would let a
    gate verify the bytes on disk while the cell graded the entry's build -- the `35 stale`
    on a tree `validate` called clean, 2026-11-24.
    """
    pins = []
    fixture = spec.raw["fixture"]
    source = core.pin_source(fixture["source"])
    actual = core.fingerprint_of(source, kind=fixture.get("kind", "dir"),
                                 paths=fixture.get("paths"))
    pins.append({"what": "fixture", "source": str(source), "pinned": fixture["fingerprint"],
                 "actual": actual, "ok": actual == fixture["fingerprint"]})
    oracle = spec.raw["oracle"]
    for key in ("source", "fingerprint"):
        if key not in oracle:
            continue
    if oracle.get("source"):
        oracle_path = Path(core.pin_source(oracle["source"]))
        actual_oracle = core.fingerprint_of(
            oracle_path, kind=oracle.get("kind", "dir"), paths=oracle.get("paths")
        )
        pins.append({"what": "oracle", "source": str(oracle_path),
                     "pinned": oracle["fingerprint"], "actual": actual_oracle,
                     "ok": actual_oracle == oracle["fingerprint"]})
    binary = Path(core.pin_source(spec.raw["surface"].get("binary")))
    if binary.is_file() and spec.raw["surface"].get("binaryFingerprint"):
        actual_binary = core.tree_fingerprint(binary)
        pins.append({"what": "binary", "source": str(binary),
                     "pinned": spec.raw["surface"]["binaryFingerprint"],
                     "actual": actual_binary,
                     "ok": actual_binary == spec.raw["surface"]["binaryFingerprint"]})
    stale = [pin for pin in pins if not pin["ok"]]
    return pins, stale


# ------------------------------------------------------------------- one cell
def run_cell(spec, out_dir: Path) -> dict:
    cell_dir = out_dir / spec.scenario / spec.sample
    # A cell directory is derived output. Re-running a cell must start from nothing:
    # a leftover store makes the harness fail on its own event ids (measured: a re-run
    # of the same cell exited 2 with `UNIQUE constraint failed: events.event_id`), and a
    # gate whose second run cannot reproduce the first is not a gate.
    if cell_dir.exists():
        shutil.rmtree(cell_dir)
    cell_dir.mkdir(parents=True, exist_ok=True)
    budget = spec.budget()
    started = time.time()
    record = {
        "scenario": spec.scenario,
        "sample": spec.sample,
        "attempt": spec.attempt,
        "specPath": str(spec.path),
        "retainedSet": spec.raw["retainedSet"],
        "cost": spec.cost(),
        "terminalExpectations": spec.raw["terminalExpectations"],
        "cellDir": str(cell_dir),
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    pins, stale = check_pins(spec, cell_dir)
    record["pins"] = pins
    if stale:
        record.update({
            "status": "stale",
            "reason": "a pinned fingerprint no longer matches: "
                      + ", ".join(f"{pin['what']}={pin['actual']}" for pin in stale),
            "criteria": [],
            "elapsedSeconds": round(time.time() - started, 2),
        })
        core.write_json(cell_dir / "cell.json", record)
        return record

    try:
        record["prepare"] = prepare(spec, cell_dir)
    except core.SpecError as error:
        record.update({"status": "fail", "reason": f"prepare failed: {error}", "criteria": [],
                       "elapsedSeconds": round(time.time() - started, 2)})
        core.write_json(cell_dir / "cell.json", record)
        return record
    surface = spec.raw["surface"]["kind"]
    try:
        if surface == "harness-run":
            context = run_harness(spec, cell_dir, budget)
        elif surface == "probe":
            context = run_probe(spec, cell_dir, budget)
        elif surface == "command":
            context = {"run": {"exitCode": 0, "stdout": "", "stderr": "",
                               "durationMs": 0.0, "argv": []}}
        else:
            raise core.SpecError(f"unknown surface.kind {surface!r}")
    except core.SpecError as error:
        record.update({"status": "fail", "reason": str(error), "criteria": [],
                       "elapsedSeconds": round(time.time() - started, 2)})
        core.write_json(cell_dir / "cell.json", record)
        return record

    context.setdefault("cell", {})
    context["cell"] = {"dir": str(cell_dir), "cellDir": str(cell_dir),
                       **{key: value for key, value in context.items()
                          if key in ("wireRequests", "wireRequestCount", "argv",
                                     "wireBodies",
                                     "workspace", "store", "probe", "summary")}}
    context.update({
        "cellDir": str(cell_dir),
        "spec": spec,
        "format": {"cell": str(cell_dir),
                   "workspace": str(context.get("workspace") or (cell_dir / "workspace")),
                   "store": str(context.get("store") or (cell_dir / "store"))},
    })
    criteria = core.evaluate_criteria(spec, context)
    failed = [item for item in criteria if item["status"] != "pass"]
    record.update({
        "status": "pass" if not failed else "fail",
        "run": context.get("run"),
        "summary": context.get("summary"),
        "probe": context.get("probe"),
        "wire": context.get("wireRequests"),
        "wireRequestCount": context.get("wireRequestCount"),
        "workspaceBefore": context.get("workspaceBefore"),
        "workspaceAfter": context.get("workspaceAfter"),
        "argv": context.get("argv"),
        "criteria": criteria,
        "failedCriteria": [item["id"] for item in failed],
        "elapsedSeconds": round(time.time() - started, 2),
    })
    if context.get("summary"):
        record["terminalState"] = context["summary"].get("terminalState")
        record["reasonCodes"] = [
            item.get("code") if isinstance(item, dict) else item
            for item in context["summary"].get("reasonCodes") or []
        ]
        record["modelCalls"] = context["summary"].get("modelCalls")
    core.write_json(cell_dir / "cell.json", record)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description="run H0-B gate specs")
    parser.add_argument("specs", nargs="+")
    parser.add_argument("--out", default=str(HERE / "evidence"))
    parser.add_argument("--only", help="substring filter over scenario/sample")
    parser.add_argument("--scoreboard", default=str(HERE / "scoreboard.json"))
    parser.add_argument("--fail-fast", action="store_true")
    args = parser.parse_args()

    specs = core.load_specs(args.specs)
    if args.only:
        specs = [spec for spec in specs if args.only in spec.label]
    out_dir = Path(args.out)
    results = []
    for spec in specs:
        record = run_cell(spec, out_dir)
        results.append(record)
        flag = record["status"].upper()
        failed = ",".join(record.get("failedCriteria") or []) or ""
        print(f"[{flag:5}] {spec.label:34} exit="
              f"{(record.get('run') or {}).get('exitCode')!r:6} "
              f"terminal={record.get('terminalState')!r:26} failed={failed}")
        if record.get("reason"):
            print(f"        reason: {record['reason']}")
        for item in record.get("criteria") or []:
            if item["status"] != "pass":
                print(f"        {item['id']}: {item['detail']}")
        if args.fail_fast and record["status"] != "pass":
            break

    binary = core.harness_binary()
    scoreboard = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "harnessBinary": str(binary),
        "harnessBinaryFingerprint": core.tree_fingerprint(binary) if binary.is_file() else "absent",
        "costFromSpecs": core.aggregate_cost(specs),
        "cells": [
            {
                "scenario": item["scenario"],
                "sample": item["sample"],
                "attempt": item["attempt"],
                "status": item["status"],
                "exitCode": (item.get("run") or {}).get("exitCode"),
                "terminalState": item.get("terminalState"),
                "reasonCodes": item.get("reasonCodes"),
                "modelCalls": item.get("modelCalls"),
                "wireRequestCount": item.get("wireRequestCount"),
                "elapsedSeconds": item.get("elapsedSeconds"),
                "cost": item.get("cost"),
                "retainedSet": item.get("retainedSet"),
                "failedCriteria": item.get("failedCriteria") or [],
                "criteria": item.get("criteria") or [],
                "pins": item.get("pins"),
                "cellDir": item["cellDir"],
                "reason": item.get("reason"),
            }
            for item in results
        ],
        "totals": {
            "cells": len(results),
            "pass": sum(1 for item in results if item["status"] == "pass"),
            "fail": sum(1 for item in results if item["status"] == "fail"),
            "stale": sum(1 for item in results if item["status"] == "stale"),
            "modelCalls": sum(int(item.get("modelCalls") or 0) for item in results),
            "realProviderCalls": 0,
        },
    }
    core.write_json(Path(args.scoreboard), scoreboard)
    print(json.dumps(scoreboard["totals"], ensure_ascii=False))
    print(f"scoreboard: {args.scoreboard}")
    return 0 if scoreboard["totals"]["fail"] == 0 and scoreboard["totals"]["stale"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
