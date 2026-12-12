"""E-X: ten topologies and late events, driven through the product's own IPC client.

Every cell here starts a real `pet-harness` process and talks ipc/1 to it with
`pet.harness_client` -- the same client the panel uses. Nothing is mocked: the
assertions are about what the store records, what the second caller gets back, and
whether an event from one session can reach another. There is no provider: the
serve process is started with `--script`, so a turn costs zero model calls.

    python ipc_probe.py --cell X-01 --cell-dir <dir>

It prints one JSON object; `run_gates.py` judges it like any other cell.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(os.environ.get("DSH_PET_REPO") or "D:/dsh-pet-wt-main")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(REPO))

import h0b_core  # noqa: E402

#: `H0B_HARNESS` is this probe's hand-run override; otherwise the lane's one resolver
#: decides, so a probe drives the same build the gate's cells were pinned against.
HARNESS = os.environ.get("H0B_HARNESS") or str(h0b_core.harness_binary())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

#: One pipe endpoint per process, never a shared constant: two runs (or a run and a
#: leftover) that share a profile name collide on the pipe, and the second client then
#: talks to the first run's server. Measured: a leftover serve made X-09 wait 90 s for
#: events that were being written into another cell's store.
PROFILE = f"profile:h0b-{os.getpid()}"
SENTINEL = "H0B-X-SENTINEL-77af"


# --------------------------------------------------------------------- process kit
def child_env(cell: Path) -> dict:
    """Every redirect pointed inside the cell: nothing reads the user's directories."""
    env = dict(os.environ)
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "USERPROFILE", "HOME",
                "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        target = cell / "iso" / key.lower()
        target.mkdir(parents=True, exist_ok=True)
        env[key] = str(target)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONPATH", None)
    return env


def script_turns(cell: Path, turns: list) -> Path:
    path = cell / "script.json"
    path.write_text(json.dumps({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": turns,
    }, ensure_ascii=False), encoding="utf-8")
    return path


def write_turn(path: str, content: str) -> dict:
    return {"toolCalls": [{"name": "fs.write",
                           "arguments": {"path": path, "content": content}}],
            "finishReason": "tool_calls"}


TEXT_TURN = {"text": "好了。", "finishReason": "stop"}


def spawn_serve(cell: Path, *, script: Path, workspace: Path, approval: str = "allow",
                extra=()):
    root = cell / "store"
    root.mkdir(parents=True, exist_ok=True)
    argv = [HARNESS, "serve", "--root", str(root), "--profile", PROFILE,
            "--workspace", str(workspace), "--script", str(script),
            "--approval", approval, *extra]
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=child_env(cell))
    return proc, root


def connect_pipe(_module=None, profile: str = PROFILE, timeout: float = 15.0):
    """Connect to the named pipe the server just created, with a bounded wait."""
    from pet.harness_client import HarnessClient, NamedPipeTransport

    transport = NamedPipeTransport(profile, connect_timeout=timeout, wait_for_server=True)
    client = HarnessClient(transport, profile_id=profile)
    client.start()
    return client


def wait_pipe_gone(profile: str = PROFILE, timeout: float = 20.0) -> bool:
    from pet.harness_client import NamedPipeTransport

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        transport = NamedPipeTransport(profile, connect_timeout=0.3)
        try:
            transport.start()
        except Exception:  # noqa: BLE001 - "cannot connect" is the answer we want
            return True
        else:
            transport.close()
            time.sleep(0.05)
    return False


# ------------------------------------------------------------------------ identity
def identity(client, session: str, branch: str = "branch:main"):
    from pet.harness_client import SessionIdentity

    return SessionIdentity(profile_id=client.profile_id, backend_id="backend:local-harness",
                           session_id=session, branch_id=branch)


def submission(ident, sid: str, text: str):
    from pet.harness_client import Submission

    return Submission(ident, sid, {"text": text})


def store_counts(root: Path) -> dict:
    """Ground truth from the durable log, not from the client's projection."""
    import sqlite3

    db = Path(root) / "harness.sqlite3"
    if not db.is_file():
        return {"userIntents": None, "terminals": None}
    connection = sqlite3.connect(str(db))
    try:
        counts = {}
        for category, key in (("user_intent", "userIntents"), ("turn_terminal", "terminals")):
            counts[key] = connection.execute(
                "select count(*) from events where category = ?", (category,)).fetchone()[0]
        return counts
    finally:
        connection.close()


def terminal_count(projection) -> int:
    return sum(1 for event in projection.events if event.category == "turn_terminal")


def wait_new_terminal(client, ident, before: int, timeout: float = 90.0):
    """Wait until the log holds more terminals than `before`, then return the last one."""
    deadline = time.monotonic() + timeout
    projection = client.projection(ident)
    while time.monotonic() < deadline:
        if terminal_count(projection) > before:
            return client.wait_for_terminal(ident, timeout=max(1.0, deadline - time.monotonic()))
        try:
            client.next_event(timeout=min(0.5, max(0.05, deadline - time.monotonic())))
        except Exception:  # noqa: BLE001 - a quiet second is not a failure
            continue
    raise TimeoutError(f"no new terminal for {ident.session_id} after {before} existing one(s)")


def categories(projection) -> list:
    return [event.category for event in projection.events]


def payload_text(projection) -> str:
    chunks = []
    for event in projection.events:
        try:
            chunks.append(json.dumps(event.payload, ensure_ascii=False))
        except (TypeError, ValueError):
            chunks.append(str(event.payload))
    return "\n".join(chunks)


# --------------------------------------------------------------------------- cells
def cell_x01(cell: Path) -> dict:
    """Two consumers on one connection: the second is refused, never interleaved."""
    
    script = script_turns(cell, [TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        facts["firstConsumer"] = bool(client.claim_consumer("panel"))
        facts["secondConsumer"] = bool(client.claim_consumer("jobs"))
        # A second connection to the *same* root must not become a second writer.
        second_refused = None
        try:
            second = connect_pipe(timeout=8.0)
        except Exception as error:  # noqa: BLE001 - a refusal is the expected answer
            second_refused = f"{type(error).__name__}: {error}"[:200]
        else:
            second.close()
            second_refused = None
        facts["secondConnectionRefused"] = second_refused
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def _child_count() -> int:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq pet-harness.exe"],
                         capture_output=True, text=True)
    return out.stdout.count("pet-harness.exe")


def cell_x02(cell: Path) -> dict:
    """Two connections over the same pipe, one session each: no event crosses."""
    
    script = script_turns(cell, [
        write_turn("a.txt", "a"),
        write_turn("b.txt", "b"),
        TEXT_TURN, TEXT_TURN, TEXT_TURN,
    ])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    one = two = None
    facts = {}
    try:
        one = connect_pipe()
        two = connect_pipe()
        id_a = identity(one, "session:x02-a")
        id_b = identity(two, "session:x02-b")
        one.attach(id_a)
        two.attach(id_b)
        # The sentinel travels in the *task text*, which only that session can carry:
        # a shared script would hand the same instruction to whichever session asked
        # next, and then "the other session saw it" would be the script's fault.
        one.submit(submission(id_a, "submission:x02a", f"write a {SENTINEL}-alpha"))
        two.submit(submission(id_b, "submission:x02b", f"write b {SENTINEL}-beta"))
        one.wait_for_terminal(id_a, timeout=60)
        two.wait_for_terminal(id_b, timeout=60)
        text_a = payload_text(one.projection(id_a))
        text_b = payload_text(two.projection(id_b))
        facts["aSeesItsOwnFile"] = f"{SENTINEL}-alpha" in text_a
        facts["bEventsInAClient"] = f"{SENTINEL}-beta" in text_a
        facts["aEventsInBClient"] = f"{SENTINEL}-alpha" in text_b
        facts["bSeesItsOwnFile"] = f"{SENTINEL}-beta" in text_b
        facts["aCategories"] = categories(one.projection(id_a))[-1:]
        facts["bCategories"] = categories(two.projection(id_b))[-1:]
    finally:
        for item in (one, two):
            if item is not None:
                item.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x03(cell: Path) -> dict:
    """Two submissions on the same branch: the second is an explicit answer, not a race."""
    
    script = script_turns(cell, [write_turn("one.txt", "1"), TEXT_TURN,
                                 write_turn("two.txt", "2"), TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        ident = identity(client, "session:x03")
        client.attach(ident)
        first = client.submit(submission(ident, "submission:x03a", "first"))
        outcome = "accepted"
        detail = ""
        try:
            second = client.submit(submission(ident, "submission:x03b", "second"))
            outcome = "accepted"
            detail = f"duplicate={second.duplicate}"
        except Exception as error:  # noqa: BLE001 - a named refusal is a valid answer
            outcome = "refused"
            detail = f"{type(error).__name__}: {error}"[:300]
        facts["firstAccepted"] = first.accepted_sequence >= 1
        facts["secondOutcome"] = outcome
        facts["secondDetail"] = detail
        client.wait_for_terminal(ident, timeout=60)
        projection = client.projection(ident)
        intents = [event for event in projection.events if event.category == "user_intent"]
        facts["userIntents"] = len(intents)
        facts["terminals"] = categories(projection).count("turn_terminal")
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x04(cell: Path) -> dict:
    """Two sessions, one workspace, one file: operations stay attributable."""
    
    script = script_turns(cell, [write_turn("shared.txt", "from-a"), TEXT_TURN,
                                 write_turn("shared.txt", "from-b"), TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        id_a = identity(client, "session:x04-a")
        id_b = identity(client, "session:x04-b")
        client.attach(id_a)
        client.attach(id_b)
        client.submit(submission(id_a, "submission:x04a", "write shared"))
        client.submit(submission(id_b, "submission:x04b", "write shared"))
        client.wait_for_terminal(id_a, timeout=60)
        client.wait_for_terminal(id_b, timeout=60)
        shared = workspace / "shared.txt"
        facts["fileExists"] = shared.is_file()
        facts["fileContent"] = shared.read_text(encoding="utf-8") if shared.is_file() else ""
        facts["aSteady"] = categories(client.projection(id_a))[-1:]
        facts["bSteady"] = categories(client.projection(id_b))[-1:]
        ops = set()
        for ident in (id_a, id_b):
            for event in client.projection(ident).events:
                if event.category == "tool_call":
                    ops.add(str(event.payload.get("operationId")))
        facts["operationIds"] = sorted(ops)
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x05(cell: Path) -> dict:
    """A sentinel written by one session must not appear in another session's log."""
    
    script = script_turns(cell, [write_turn("secret.txt", "s"), TEXT_TURN,
                                 write_turn("plain.txt", "p"), TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        id_a = identity(client, "session:x05-a")
        id_b = identity(client, "session:x05-b")
        client.attach(id_a)
        client.attach(id_b)
        client.submit(submission(id_a, "submission:x05a", f"the secret {SENTINEL}-alpha"))
        client.wait_for_terminal(id_a, timeout=60)
        client.submit(submission(id_b, "submission:x05b", f"nothing secret {SENTINEL}-beta"))
        client.wait_for_terminal(id_b, timeout=60)
        facts["sentinelInA"] = f"{SENTINEL}-alpha" in payload_text(client.projection(id_a))
        facts["sentinelInB"] = f"{SENTINEL}-alpha" in payload_text(client.projection(id_b))
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x06(cell: Path) -> dict:
    """A cancel that arrives after the terminal is absorbed, not turned into a fault."""
    
    script = script_turns(cell, [write_turn("done.txt", "x"), TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        ident = identity(client, "session:x06")
        client.attach(ident)
        client.submit(submission(ident, "submission:x06", "do it"))
        terminal = client.wait_for_terminal(ident, timeout=60)
        facts["terminal"] = terminal.terminal_state
        try:
            client.cancel(ident, turn_id=terminal.turn_id, reason="user_stop")
        except Exception as error:  # noqa: BLE001 - a refusal is a legitimate answer
            facts["cancelAfterTerminal"] = "refused"
            facts["cancelDetail"] = f"{type(error).__name__}: {error}"[:200]
        else:
            facts["cancelAfterTerminal"] = "accepted"
        time.sleep(0.5)
        facts["terminalAfterCancel"] = categories(client.projection(ident))[-1]
        facts["terminals"] = categories(client.projection(ident)).count("turn_terminal")
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x07(cell: Path) -> dict:
    """An approval answer for a request nobody waits for is refused by identity."""
    
    script = script_turns(cell, [TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        ident = identity(client, "session:x07")
        client.attach(ident)
        client.submit(submission(ident, "submission:x07", "hello"))
        client.wait_for_terminal(ident, timeout=60)
        from pet.harness_client import ApprovalRequest
        from pet.harness_client.projection import EventIdentity

        stale = ApprovalRequest(
            identity=EventIdentity(
                profile_id=client.profile_id, backend_id="backend:local-harness",
                session_id=ident.session_id, branch_id=ident.branch_id,
                instance_id=client.instance_id, instance_epoch=client.instance_epoch,
                turn_id="turn:never", request_id="request:never-asked",
                operation_id="operation:never"),
            request_id="request:never-asked",
            approval_revision=1,
            expires_at="2026-01-01T00:00:00Z",
            target_digest="sha256:" + "0" * 64,
            summary="late",
            operation_id="operation:never",
        )
        try:
            client.respond_approval(stale, allow=True)
        except Exception as error:  # noqa: BLE001 - the refusal is the assertion
            facts["lateApproval"] = "refused"
            facts["lateApprovalDetail"] = f"{type(error).__name__}: {error}"[:300]
        else:
            facts["lateApproval"] = "accepted"
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x08(cell: Path) -> dict:
    """Same submission id, different payload: a named conflict, not a silent overwrite."""
    
    script = script_turns(cell, [TEXT_TURN, TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        ident = identity(client, "session:x08")
        client.attach(ident)
        first = client.submit(submission(ident, "submission:x08", "first text"))
        facts["firstReceipt"] = first.receipt.get("receiptId", "")
        try:
            client.submit(submission(ident, "submission:x08", "second text"))
        except Exception as error:  # noqa: BLE001
            facts["conflict"] = "refused"
            facts["conflictCode"] = str(getattr(error, "code", ""))
            data = getattr(error, "data", None) or {}
            facts["conflictName"] = str(data.get("error", "")) if isinstance(data, dict) else ""
            facts["conflictDetail"] = f"{type(error).__name__}: {error}"[:300]
        else:
            facts["conflict"] = "accepted"
        client.wait_for_terminal(ident, timeout=60)
        facts["modelText"] = client.projection(ident).model_text[:200]
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x09(cell: Path) -> dict:
    """A submission right after a terminal is a new turn, not a busy refusal."""
    
    script = script_turns(cell, [write_turn("one.txt", "1"), TEXT_TURN,
                                 write_turn("two.txt", "2"), TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        ident = identity(client, "session:x09")
        client.attach(ident)
        client.submit(submission(ident, "submission:x09a", "first"))
        first = client.wait_for_terminal(ident, timeout=60)
        facts["firstTerminal"] = first.terminal_state
        before = terminal_count(client.projection(ident))
        try:
            client.submit(submission(ident, "submission:x09b", "second"))
        except Exception as error:  # noqa: BLE001
            facts["secondOutcome"] = "refused"
            facts["secondDetail"] = f"{type(error).__name__}: {error}"[:200]
        else:
            facts["secondOutcome"] = "accepted"
            try:
                second = wait_new_terminal(client, ident, before)
                facts["secondTerminal"] = second.terminal_state
            except Exception as error:  # noqa: BLE001 - recorded, not hidden
                facts["secondTerminal"] = f"none: {type(error).__name__}"
            # The projection is one account of the turn; the durable log is another.
            # They are recorded side by side so a disagreement stays visible.
            time.sleep(1.0)
            facts["store"] = store_counts(root)
            facts["clientTerminals"] = terminal_count(client.projection(ident))
        facts["intents"] = sum(1 for event in client.projection(ident).events
                               if event.category == "user_intent")
        facts["store"] = store_counts(root)
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


def cell_x10(cell: Path) -> dict:
    """Two sessions in flight at once: both settle, neither sees the other."""
    
    script = script_turns(cell, [write_turn("alpha.txt", "a"), TEXT_TURN,
                                 write_turn("beta.txt", "b"), TEXT_TURN, TEXT_TURN])
    workspace = cell / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    proc, root = spawn_serve(cell, script=script, workspace=workspace)
    client = None
    facts = {}
    try:
        client = connect_pipe()
        id_a = identity(client, "session:x10-a")
        id_b = identity(client, "session:x10-b")
        client.attach(id_a)
        client.attach(id_b)
        results = {}

        def run(ident, sid, text):
            try:
                client.submit(submission(ident, sid, text))
                terminal = client.wait_for_terminal(ident, timeout=90)
                results[ident.session_id] = terminal.terminal_state
            except Exception as error:  # noqa: BLE001
                results[ident.session_id] = f"{type(error).__name__}: {error}"[:200]

        threads = [
            threading.Thread(target=run, args=(id_a, "submission:x10a",
                                               f"alpha {SENTINEL}-alpha")),
            threading.Thread(target=run, args=(id_b, "submission:x10b",
                                               f"beta {SENTINEL}-beta")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=100)
        facts["terminals"] = results
        facts["alphaFile"] = (workspace / "alpha.txt").is_file()
        facts["betaFile"] = (workspace / "beta.txt").is_file()
        facts["sentinelInA"] = f"{SENTINEL}-alpha" in payload_text(client.projection(id_a))
        facts["sentinelInB"] = f"{SENTINEL}-beta" in payload_text(client.projection(id_b))
        facts["aCarriesB"] = f"{SENTINEL}-beta" in payload_text(client.projection(id_a))
        facts["bCarriesA"] = f"{SENTINEL}-alpha" in payload_text(client.projection(id_b))
    finally:
        if client is not None:
            client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    facts["childrenLeft"] = _child_count()
    return facts


CELLS = {
    "X-01": cell_x01,
    "X-02": cell_x02,
    "X-03": cell_x03,
    "X-04": cell_x04,
    "X-05": cell_x05,
    "X-06": cell_x06,
    "X-07": cell_x07,
    "X-08": cell_x08,
    "X-09": cell_x09,
    "X-10": cell_x10,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cell", required=True)
    parser.add_argument("--cell-dir", required=True)
    args, _unknown = parser.parse_known_args()
    cell_dir = Path(args.cell_dir).resolve()
    cell_dir.mkdir(parents=True, exist_ok=True)
    runner = CELLS.get(args.cell.split("-", 2)[0] + "-" + args.cell.split("-", 2)[1])
    if runner is None:
        print(json.dumps({"error": f"unknown cell {args.cell}"}))
        return 2
    started = time.time()
    try:
        facts = runner(cell_dir)
        facts["ok"] = True
    except Exception as error:  # noqa: BLE001 - a probe that raises reports it, not hides it
        import traceback

        traceback.print_exc()
        facts = {"ok": False, "error": f"{type(error).__name__}: {error}"}
    facts["elapsedSeconds"] = round(time.time() - started, 2)
    print(json.dumps(facts, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
