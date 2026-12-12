"""`pet-harness serve --stdio` as a client, plus the read-only store watcher.

Two things the crash/cancel runners need and cannot get from a one-shot `run`:

* **a turn the driver can still talk to** -- cancel it, call it late, submit the next
  one on the same store. `serve --stdio` speaks JSON-RPC 2.0 over this process'
  stdin/stdout (`contracts/ipc-v1.md`), which is the same protocol the product's pipe
  carries, minus the pipe.
* **an order point that is not a clock** -- the durable event stream is the barrier. The
  driver waits for a store fact (a `tool_call` with no result, a `turn_terminal`), then
  acts. Waiting is a bounded poll of the store, never a sleep chosen to "probably" land
  in the window; if the fact never appears the driver reports that instead of acting.

Nothing here invents a fact: `ackAt` is `time.time()` at the moment the response to
`turn.cancel` came back, `ackSequence` is the server's own answer, and `requestAt`
counts come from the tap.
"""
from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from pathlib import Path

CLIENT_KIND = "fx4-h0d-runner"
PROTOCOL = "ipc/1"
SESSION_BACKEND = "backend:local-harness"


class ServeError(RuntimeError):
    pass


class HarnessServe:
    """A real `pet-harness serve --stdio` child, driven over NDJSON frames."""

    def __init__(self, binary, *, store, workspace, profile, provider_args,
                 env=None, step="serve", log=None):
        self.binary = str(binary)
        self.store = Path(store)
        self.workspace = Path(workspace)
        self.profile = profile
        self.provider_args = [str(item) for item in provider_args]
        self.env = env
        self.step = step
        self.log_path = Path(log) if log else None
        self.process = None
        self.scope = {}
        self.durable: list = []
        self.display: list = []
        self.notifications: list = []
        self.approval_requests: list = []
        self.frames: list = []
        self.errors: list = []
        self._queue: queue.Queue = queue.Queue()
        self._responses: dict = {}
        self._waiters: dict = {}
        self._lock = threading.Lock()
        self._reader = None
        self._next_id = 0
        self.handshake_frames: list = []

    # -- lifecycle -- -------------------------------------------------------------
    def argv(self) -> list:
        return [self.binary, "serve", "--root", str(self.store),
                "--workspace", str(self.workspace), "--profile", self.profile,
                "--stdio", *self.provider_args]

    def start(self):
        from bundle45 import Process, now_iso  # local import: same directory on sys.path

        self.process = Process(self.step, self.argv(), env=self.env)
        self._started_at = now_iso()
        self.process.start()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._stderr_lines: list = []
        self._keepalive_stop = None
        self._approve_stop = None
        self.approval_answers: list = []
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        return self

    def _drain_stderr(self) -> None:
        """Read the child's stderr or a chatty child deadlocks on a full pipe.

        Kept (last 200 lines) because a harness that dies mid-turn says why on stderr,
        and a runner that drops it can only report "it exited", not why.
        """
        stream = self.process.proc.stderr
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self._stderr_lines.append(line[:500])
                    del self._stderr_lines[:-200]
        except (OSError, ValueError):
            return

    def _read_loop(self) -> None:
        stream = self.process.proc.stdout
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    with self._lock:
                        self.errors.append({"kind": "unparsed", "text": line[:500]})
                    continue
                self._dispatch(frame)
        except (ValueError, OSError) as error:  # the pipe closed under us
            with self._lock:
                self.errors.append({"kind": "reader", "text": str(error)})
        finally:
            self._queue.put(("eof", None))
            with self._lock:
                for waiter in list(self._waiters.values()):
                    if waiter is not None:
                        waiter.set()

    def _dispatch(self, frame: dict) -> None:
        with self._lock:
            if "method" in frame:
                self.frames.append(frame)
                method = frame.get("method")
                params = frame.get("params") or {}
                if method == "event":
                    envelope = params.get("envelope") or {}
                    bucket = self.durable if params.get("class") == "durable" else self.display
                    bucket.append(envelope)
                elif method == "approval.request":
                    self.approval_requests.append({"at": time.time(), "params": params})
                else:
                    self.notifications.append(frame)
                return
            identifier = frame.get("id")
            if identifier is not None:
                self.frames.append(frame)
                self._responses[identifier] = frame
                waiter = self._waiters.get(identifier)
                if waiter is not None:
                    waiter.set()
                self._queue.put(("response", identifier))

    # -- frames -- ----------------------------------------------------------------
    def _send(self, frame: dict) -> None:
        text = json.dumps(frame, ensure_ascii=False) + "\n"
        handle = self.process.proc.stdin
        if handle is None:
            raise ServeError("the server's stdin is closed")
        try:
            handle.write(text.encode("utf-8"))
            handle.flush()
        except (BrokenPipeError, OSError) as error:
            raise ServeError(f"the server is gone: {error}") from error

    def call(self, method: str, params: dict, *, timeout: float = 30.0) -> dict:
        with self._lock:
            self._next_id += 1
            identifier = self._next_id
            event = threading.Event()
            self._responses[identifier] = None
            self._waiters[identifier] = event
        self._send({"jsonrpc": "2.0", "id": identifier, "method": method,
                    "params": params})
        received = event.wait(timeout)
        with self._lock:
            frame = self._responses.get(identifier)
            self._waiters.pop(identifier, None)
        if not received or frame is None:
            if not self.process.alive():
                raise ServeError(f"the server exited while waiting for {method} "
                                 f"(exit {self.process.proc.returncode})")
            raise ServeError(f"no response to {method} within {timeout}s")
        return frame

    # -- handshake -- -------------------------------------------------------------
    def hello_and_attach(self, session_id: str, branch_id: str = "branch:main") -> dict:
        hello = self.call("hello", {
            "protocolVersion": PROTOCOL, "minProtocolVersion": PROTOCOL,
            "clientKind": CLIENT_KIND, "clientVersion": "1",
            "features": [{"name": "durable-stream", "required": True}],
            "transport": "stdio",
        })
        if (hello.get("result") or {}).get("kind") != "hello":
            raise ServeError(f"hello was refused: {hello}")
        result = hello["result"]
        self.handshake_frames.append(hello)
        self.scope = {"instanceId": result.get("instanceId"),
                      "instanceEpoch": result.get("instanceEpoch")}
        self.session_id = session_id
        self.branch_id = branch_id
        attach = self.call("session.attach", {
            "identity": self.identity(),
            "cursor": {"mode": "live_only", **self.scope, "sequence": 0},
            "subscription": {"wantDisplay": True, "streams": [], "wantDiagnostics": False},
        })
        if (attach.get("result") or {}).get("kind") != "attach":
            raise ServeError(f"session.attach was refused: {attach}")
        self.handshake_frames.append(attach)
        self.start_keepalive()
        return self.scope

    # -- keeping the connection open ------------------------------------------------
    def start_keepalive(self, interval: float = 3.0) -> None:
        """Send `ping` while nothing else is being said.

        A `serve --stdio` connection closes itself when no frame arrives for the
        connection's own idle budget (30 s at production limits, measured shorter here).
        A driver waiting on a barrier is silent by nature, so without this the server
        would exit mid-window and the run would look like "the process died" instead of
        "we waited". `ping` is the protocol's own keepalive; it changes nothing about the
        turn.
        """
        self._keepalive_stop = threading.Event()

        def beat():
            while not self._keepalive_stop.wait(interval):
                if self.process is None or self.process.proc.poll() is not None:
                    return
                try:
                    self.call("ping", {"nonce": "fx4-keepalive"}, timeout=interval)
                except ServeError:
                    return

        self._keepalive_thread = threading.Thread(target=beat, daemon=True)
        self._keepalive_thread.start()

    def stop_keepalive(self) -> None:
        if getattr(self, "_keepalive_stop", None) is not None:
            self._keepalive_stop.set()

    # -- answering approvals --------------------------------------------------------
    def start_auto_approve(self, decision: str = "allow", interval: float = 0.1) -> None:
        """Answer each `approval.request` with `decision`, on the record.

        Only used where the fixture *needs* the side effect to happen (T11-02: the write
        must exist before the crash). The answers are recorded in `self.approval_answers`
        so the bundle can show who answered what -- and the answer carries the five-part
        identity the protocol requires, so it can only answer its own operation.
        """
        self.approval_answers: list = []
        self._approve_stop = threading.Event()

        def answer_loop():
            answered = set()
            while not self._approve_stop.wait(interval):
                if self.process is None or self.process.proc.poll() is not None:
                    return
                for entry in list(self.approval_requests):
                    params = entry["params"]
                    identifier = params.get("requestId")
                    if not identifier or identifier in answered:
                        continue
                    identity = dict(params.get("identity") or {})
                    identity["operationId"] = params.get("operationId")
                    identity["requestId"] = identifier
                    try:
                        response = self.call("approval.respond", {
                            "identity": identity,
                            "requestId": identifier,
                            "decision": decision,
                            "approvalRevision": int(params.get("approvalRevision") or 1),
                            "targetDigest": params.get("targetDigest") or "",
                        }, timeout=30)
                    except ServeError as error:
                        self.approval_answers.append({"requestId": identifier,
                                                      "error": str(error)})
                        answered.add(identifier)
                        continue
                    answered.add(identifier)
                    self.approval_answers.append(
                        {"requestId": identifier, "decision": decision,
                         "at": time.time(), "answer": response.get("result")
                         or response.get("error")})

        self._approve_thread = threading.Thread(target=answer_loop, daemon=True)
        self._approve_thread.start()

    def stop_auto_approve(self) -> None:
        if getattr(self, "_approve_stop", None) is not None:
            self._approve_stop.set()

    def identity(self, **extra) -> dict:
        body = {"profileId": self.profile,
                "instanceId": self.scope.get("instanceId"),
                "instanceEpoch": self.scope.get("instanceEpoch"),
                "backendId": SESSION_BACKEND,
                "sessionId": self.session_id,
                "branchId": self.branch_id}
        body.update(extra)
        return {key: value for key, value in body.items() if value is not None}

    # -- the four calls a chain makes -- -------------------------------------------
    def submit(self, text: str, submission_id: str, *, extra_payload=None) -> dict:
        payload = {"text": text, **(extra_payload or {})}
        response = self.call("session.submit", {
            "identity": self.identity(),
            "submission": {"submissionId": submission_id, "payload": payload},
        })
        result = response.get("result") or {}
        receipt = result.get("receipt") or {}
        if receipt.get("status") != "accepted":
            raise ServeError(f"the submission was not accepted: {response}")
        return {"turnId": receipt.get("turnId"), "receipt": receipt,
                "submittedAt": time.time()}

    def cancel(self, *, turn_id=None, reason="user_stop", timeout=30.0) -> dict:
        sent_at = time.time()
        response = self.call("turn.cancel", {
            "identity": self.identity(turnId=turn_id), "reason": reason},
            timeout=timeout)
        ack_at = time.time()
        out = {"sentAt": sent_at, "ackAt": ack_at, "frame": response}
        if "error" in response:
            out["error"] = response["error"]
            out["refused"] = True
        else:
            result = response.get("result") or {}
            out["result"] = result
            out["refused"] = result.get("kind") != "cancel"
            out["ackSequence"] = result.get("ackSequence")
        return out

    def reconcile(self, *, turn_id, operation_id, resolved_state, note,
                  evidence_ref=None, timeout=30.0) -> dict:
        response = self.call("operation.reconcile", {
            "identity": self.identity(turnId=turn_id, operationId=operation_id),
            "resolvedState": resolved_state,
            "note": note,
            "evidenceRef": evidence_ref or note,
            "reconcileOwner": "user",
            "attestation": "user_attested",
        }, timeout=timeout)
        return response

    def shutdown(self, timeout=15.0) -> dict:
        try:
            return self.call("server.shutdown", {"identity": self.identity()},
                             timeout=timeout)
        except ServeError as error:
            return {"error": {"message": str(error)}}

    # -- waiting -- ---------------------------------------------------------------
    def wait_durable(self, predicate, *, timeout: float, what: str = "an event"):
        """Wait for a durable envelope that satisfies `predicate`.

        A bounded poll of what the server has already published: the loop condition is
        the predicate, and `timeout` only decides when to stop waiting and say so.
        """
        deadline = time.monotonic() + timeout
        seen = 0
        while True:
            with self._lock:
                events = list(self.durable)
            while seen < len(events):
                event = events[seen]
                seen += 1
                if predicate(event):
                    return event
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)

    def stop(self, *, grace: float = 5.0) -> dict:
        """Ask the server to shut down; kill it if it does not. Returns the real facts."""
        answer = self.shutdown()
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if self.process.proc.poll() is not None:
                break
            time.sleep(0.02)
        killed = self.process.proc.poll() is None
        if killed:
            self.process.kill("TerminateProcess-after-shutdown")
        return {"shutdownAnswer": answer, "killedAfterShutdown": killed,
                **self._settle()}

    def force_kill(self, signal_name: str = "TerminateProcess") -> dict:
        """The kill the crash samples are about: no handler, no flush, no goodbye."""
        was_alive = self.process.proc.poll() is None
        self.process.kill(signal_name)
        return {"wasAlive": was_alive, "killed": self.process.killed,
                "signal": self.process.signal, **self._settle()}

    def _settle(self) -> dict:
        """Collect the exit code and the tail of both streams without `communicate`.

        The two reader threads own the pipes; calling `communicate` here would fight
        them for the same handles.
        """
        self.stop_keepalive()
        self.stop_auto_approve()
        deadline = time.monotonic() + 20
        while self.process.proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        code = self.process.proc.poll()
        self.process.exit_code = code
        self.process.ended_at = __import__("bundle45").now_iso()
        if self._reader is not None:
            self._reader.join(timeout=2)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)
        return {"exitCode": code, "stderr": list(self._stderr_lines)}


# ---------------------------------------------------------------- read-only store
class StoreWatch:
    """The store, opened read-only, polled for the facts a barrier is made of.

    `mode=ro` because a watchdog that could write the authority it is watching would be
    part of the system under test. A missing table or a lock is reported as "not
    observable yet" -- never as "the fact is absent".
    """

    def __init__(self, root):
        root = Path(root)
        # A store root that does not exist yet is still a *root*: the database appears
        # inside it when the harness opens. Resolving it as a file (which is what
        # `root.is_dir()` alone did) makes every read fail with "unable to open
        # database file" and the barrier never fires -- a silent "not observable".
        self.path = root if (root.exists() and not root.is_dir()) else root / "harness.sqlite3"
        self.last_error = None

    def _connect(self):
        connection = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True,
                                     timeout=5.0)
        connection.row_factory = sqlite3.Row
        # A watcher that cannot see the writer's WAL would report "no operation is
        # open" for a tool that is running, and the barrier would never fire. Prove the
        # read path works instead of assuming it.
        connection.execute("select count(*) from events").fetchone()
        return connection

    def query(self, sql: str, params=()) -> list:
        try:
            connection = self._connect()
        except sqlite3.Error as error:
            self.last_error = f"{self.path}: {error}"
            return []
        try:
            rows = [dict(row) for row in connection.execute(sql, params)]
        except sqlite3.Error as error:
            self.last_error = f"{sql}: {error}"
            return []
        finally:
            connection.close()
        return rows

    # -- facts -- -----------------------------------------------------------------
    def events(self, *, category=None, turn_id=None) -> list:
        rows = self.query("select * from events order by sequence")
        if category is not None:
            rows = [row for row in rows if row["category"] == category]
        if turn_id is not None:
            rows = [row for row in rows if row["turn_id"] == turn_id]
        for row in rows:
            row["payload"] = payload_of(row)
        return rows

    def operations(self) -> list:
        return self.query("select * from operations order by operation_id")

    def open_operations(self, *, turn_id=None) -> list:
        resolved = {row["operation_id"] for row in self.events(category="tool_result")}
        rows = [row for row in self.operations()
                if row["state"] in ("intent", "started", "authorized")
                and row["operation_id"] not in resolved]
        if turn_id:
            rows = [row for row in rows if row["turn_id"] == turn_id]
        return rows

    def high_watermark(self) -> int:
        rows = self.query("select max(sequence) as top from events")
        return int((rows[0]["top"] if rows else 0) or 0)

    def has_event(self, category: str, needle: str = "") -> bool:
        for row in self.events(category=category):
            if not needle:
                return True
            if needle in json.dumps(row.get("payload") or {}, ensure_ascii=False):
                return True
        return False


def payload_of(row: dict) -> dict:
    try:
        envelope = json.loads(row.get("envelope") or "{}")
    except ValueError:
        return {}
    payload = envelope.get("payload")
    return payload if isinstance(payload, dict) else {}


class Barrier:
    """A condition polled until it holds, with the observed facts recorded.

    Every wait reports `fired` and what it saw. A barrier that never fires is a finding
    ("the sample did not enter the window it claims"), never a silent pass.
    """

    def __init__(self, predicate, *, what: str, timeout: float, interval: float = 0.02):
        self.predicate = predicate
        self.what = what
        self.timeout = timeout
        self.interval = interval

    def wait(self) -> dict:
        started = time.monotonic()
        deadline = started + self.timeout
        last = None
        while True:
            ok, last = self.predicate()
            if ok:
                return {"fired": True, "what": self.what, "observed": last,
                        "waitedMs": int((time.monotonic() - started) * 1000)}
            if time.monotonic() >= deadline:
                return {"fired": False, "what": self.what, "observed": last,
                        "waitedMs": int((time.monotonic() - started) * 1000)}
            time.sleep(self.interval)
