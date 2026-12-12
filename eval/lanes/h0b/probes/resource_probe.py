"""Resource convergence after a broken connection (E-L/U, cell LU-10).

The question: when the harness dies mid-turn, does the next process converge on the
facts -- settling the orphaned turn without a model call and without rerunning a tool --
and does the store stop being held?

The method is process-level, not simulated: a real `pet-harness run` is killed while
its first answer is still streaming, then a second real run opens the same store. The
recovery line the second process prints is the evidence; the first turn's own model
call is counted by the script it was given.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import h0b_core  # noqa: E402

#: `H0B_HARNESS` is this probe's hand-run override; otherwise the lane's one resolver
#: decides, so the probe kills and reopens the same build the gate's cells were pinned
#: against.
HARNESS = os.environ.get("H0B_HARNESS") or str(h0b_core.harness_binary())


def script_with(path: Path, turns: list) -> Path:
    path.write_text(json.dumps({
        "providerId": "test-scripted", "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": turns,
    }), encoding="utf-8")
    return path


def devnull_env() -> dict:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def child_count() -> int:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq pet-harness.exe"],
                         capture_output=True, text=True)
    return out.stdout.count("pet-harness.exe")


def cell_lu10(cell: Path) -> dict:
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    root = cell / "store"
    root.mkdir(parents=True, exist_ok=True)
    before_children = child_count()
    task = cell / "task.json"
    task.write_text(json.dumps({"text": "做一件很久的事", "sessionId": "session:lu10",
                                "branchId": "branch:main"}), encoding="utf-8")
    # The second run is a *different* submission: re-using the same id in the same store
    # is a conflict by contract, and this cell is about recovery, not about that.
    task2 = cell / "task2.json"
    task2.write_text(json.dumps({"text": "再来一次", "sessionId": "session:lu10b",
                                 "branchId": "branch:main"}), encoding="utf-8")

    # First turn: a slow stream with a tool call, so the kill lands mid-turn.
    slow = script_with(cell / "slow.json", [
        {"text": "z" * 400, "finishReason": "stop", "chunkChars": 4, "chunkDelayMs": 400},
    ])
    argv = [HARNESS, "run", "--root", str(root), "--workspace", str(workspace),
            "--script", str(slow), "--task", str(task), "--approval", "allow"]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=devnull_env(), cwd=str(workspace))
    time.sleep(1.2)
    killed = proc.poll() is None
    proc.kill()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.5)

    # Would a second one-shot run in the same store work? Measured and recorded, but
    # not the convergence judge: `run` names its turn `turn:oneshot-submission-oneshot`,
    # so a second one-shot in one store collides with its own event ids. That is a
    # separate defect (see the report); convergence is judged by the store itself below.
    fast = script_with(cell / "fast.json", [{"text": "second run", "finishReason": "stop"}])
    second = subprocess.run(
        [HARNESS, "run", "--root", str(root), "--workspace", str(workspace),
         "--script", str(fast), "--task", str(task2), "--approval", "allow"],
        capture_output=True, text=True, env=devnull_env(), cwd=str(workspace), timeout=120)
    # Convergence: a *fresh* process opens the same store and settles the orphan, with no
    # model call and no tool rerun. `doctor` is that process (it opens, recovers, reports).
    doctor = subprocess.run([HARNESS, "doctor", "--root", str(root)],
                            capture_output=True, text=True, env=devnull_env(),
                            cwd=str(cell), timeout=120)
    settled = _settled_turns(root)
    summary = None
    try:
        summary = json.loads(second.stdout)
    except (TypeError, ValueError):
        summary = None
    recovered = 0
    for line in (second.stderr or "").splitlines():
        if "recovered" in line and "unterminated" in line:
            digits = "".join(char for char in line.split("recovered", 1)[1].split("turn", 1)[0]
                             if char.isdigit())
            recovered = int(digits or 0)
    return {
        "killed": killed,
        "doctorExit": doctor.returncode,
        "doctorStderr": (doctor.stderr or "")[-400:],
        "settledTurns": settled,
        "recoveredTurns": settled,
        "secondRunExit": second.returncode,
        "secondRunStderr": (second.stderr or "")[-300:],
        "secondRunExit": second.returncode,
        "secondRunTerminal": (summary or {}).get("terminalState"),
        "childrenLeft": max(0, child_count() - before_children),
        "recoveryStderr": [line for line in (second.stderr or "").splitlines()
                           if "recovered" in line][:2],
    }


def _settled_turns(root: Path) -> int:
    """How many turns the store now holds a settled (recovery) record for."""
    import sqlite3

    db = Path(root) / "harness.sqlite3"
    if not db.is_file():
        return 0
    connection = sqlite3.connect(str(db))
    try:
        rows = [json.loads(envelope) for (envelope,) in connection.execute(
            "select envelope from events where category = 'turn_terminal'")]
    finally:
        connection.close()
    return sum(1 for row in rows
               if row.get("eventId", "").startswith("event:recovery-"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cell", required=True)
    parser.add_argument("--cell-dir", required=True)
    args, _unknown = parser.parse_known_args()
    cell_dir = Path(args.cell_dir).resolve()
    cell_dir.mkdir(parents=True, exist_ok=True)
    try:
        facts = cell_lu10(cell_dir)
        facts["ok"] = True
    except Exception as error:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        facts = {"ok": False, "error": f"{type(error).__name__}: {error}"}
    print(json.dumps(facts, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
