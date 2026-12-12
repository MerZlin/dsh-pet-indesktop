"""A local OpenAI-compatible endpoint that scripts the turns and taps every request.

Why the runners need it
-----------------------
The bundle contract asks for a **request tap**: one row per model request with the wall
clock it arrived. `--script` is a provider *inside* the harness, so it can tell you what
the turn did but not when a request arrived -- and "no request after the ack" is a claim
about arrival order. This endpoint is a real HTTP server on loopback: the harness talks
to it through its ordinary `openai` provider path (real SSE streaming, real aborts), and
every arrival is timestamped here.

It is also how the cancel windows are *entered* without a clock: a scripted turn that
says `"chunkChars": 1, "chunkDelayMs": 120` streams for a minute, so `in_flight` stays
true while the driver cancels. Nothing in the driver sleeps to make that happen.

Zero real model calls: the answers are the script. What this endpoint cannot do is
speak for a model -- `T09`/`T12` need a real provider for that, and the manifest of a
run that used this endpoint says so.

Turn shape (a superset of `h0b/fake_model.py`):

    text, chunkChars (default 24), chunkDelayMs, toolCalls[{name, arguments, id}],
    finishReason, inputTokens, outputTokens, omitUsage, delayMs, status, errorBody,
    fail

Credential discipline: `Authorization` is recorded as a boolean, never as a value.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


TURN_SHAPE_NOTE = """A turn's tool names are given **as the contract spells them**
(`fs.write`); they are encoded to the wire spelling on the way out, exactly as the
product's OpenAI adapter does (`wire_tool_name`: `.`->`_`, `_`->`_-`, other
non-alphanumerics `_xNNNN`). A script that emitted the dotted spelling would be
"invented tool name" to the harness -- which is what a real endpoint must never do."""


def wire_tool_name(name: str) -> str:
    """The wire spelling of a contract tool name (mirrors `pet-providers` openai.rs)."""
    mapped = []
    for character in name:
        if character.isascii() and (character.isalnum() or character == "-"):
            mapped.append(character)
        elif character == "_":
            mapped.append("_-")
        elif character == ".":
            mapped.append("_")
        else:
            mapped.append(f"_x{ord(character):04x}")
    text = "".join(mapped)
    return text or "tool"


#: An SSE line longer than this is not a usage block; the scanner drops the overlong
#: partial line instead of growing without bound. The tap keeps no copy of the body.
MAX_SSE_LINE_BYTES = 1 << 20
#: A non-streaming JSON body is read up to this much to find its `usage` object.
MAX_JSON_BODY_BYTES = 1 << 18


class StreamUsage:
    """Incremental `usage` extraction from a relayed response.

    W9 (`F7` of REPEAT §6.7): a `TapProxy` row used to carry the request body and its
    arrival time only, so "the provider never answered 429" and "these tokens were
    metered" could not be asserted from the tap at all. The relay now reads the
    status it forwards and the `usage` object inside the stream -- without retaining the
    body, which is what keeps "有限留存" true for a long provider response.
    """

    def __init__(self) -> None:
        self.usage = None
        self.events = 0
        self.bytes = 0
        self._partial = bytearray()
        self._dropped = False
        self._saw_sse = False

    def feed(self, chunk: bytes) -> None:
        self.bytes += len(chunk)
        if not self._saw_sse and b"data:" in chunk[:64]:
            self._saw_sse = True
        self._partial.extend(chunk)
        while True:
            cut = self._partial.find(b"\n")
            if cut < 0:
                break
            line = bytes(self._partial[:cut])
            del self._partial[:cut + 1]
            self._consume(line)
        if len(self._partial) > MAX_SSE_LINE_BYTES:
            self._partial.clear()
            self._dropped = True

    def close(self) -> None:
        if self._partial:
            self._consume(bytes(self._partial))
            self._partial.clear()

    def _consume(self, raw: bytes) -> None:
        line = raw.strip()
        if not line:
            return
        if line.startswith(b"data:"):
            self.events += 1
            line = line[len(b"data:"):].strip()
            if not line or line == b"[DONE]" or not line.startswith(b"{"):
                return
        elif self._saw_sse:
            return
        elif self.bytes > MAX_JSON_BODY_BYTES:
            return
        try:
            payload = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
            self.usage = payload["usage"]
        # Responses states its usage inside the terminal event's `response` object
        # (`response.completed` → `response.usage`), not at the top level of the event.
        response = payload.get("response") if isinstance(payload, dict) else None
        if isinstance(response, dict) and isinstance(response.get("usage"), dict):
            self.usage = response["usage"]

    def facts(self) -> dict:
        return {"usage": self.usage, "sseEvents": self.events, "bytesRelayed": self.bytes,
                "overlongLineDropped": self._dropped}


class TapEndpoint:
    """A real HTTP server that answers from a script and records arrivals."""

    def __init__(self, turns, *, wire_path=None, host="127.0.0.1",
                 model="test-model", context_window=131072, max_output_tokens=8192,
                 repeat_last=False):
        self.turns = list(turns)
        #: Fake-path convenience only: a one-shot turn's request count is not known in
        #: advance, so the last scripted turn may be repeated. Every repeat is counted in
        #: `facts()["repeatedTurns"]` and the manifest says the script was not single-pass.
        self.repeat_last = bool(repeat_last)
        self.repeated_turns = 0
        self._last_turn = None
        self.wire_path = Path(wire_path) if wire_path else None
        self.host = host
        self.model = model
        self.context_window = int(context_window)
        self.max_output_tokens = int(max_output_tokens)
        self.rows: list = []
        self.models_rows: list = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.streams: list = []
        self.exhausted_requests = 0
        self._lock = threading.Lock()
        self._server = None
        self._thread = None
        self.port = 0
        self.base_url = ""
        self._streaming = threading.Event()
        self._idle = threading.Event()
        self._idle.set()

    # -- lifecycle -- -------------------------------------------------------------
    def start(self) -> str:
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                return

            def _json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                endpoint._note(self, "GET", b"")
                if self.path.rstrip("/").endswith("models"):
                    self._json(200, {
                        "object": "list",
                        "data": [{"id": endpoint.model, "object": "model",
                                  "context_window": endpoint.context_window,
                                  "max_output_tokens": endpoint.max_output_tokens}],
                    })
                    return
                self._json(404, {"error": {"message": "not found"}})

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                turn = endpoint._note(self, "POST", body)
                if turn is None:
                    self._json(503, {"error": {"message":
                                               "the script is exhausted: this request "
                                               "was not planned by the fixture"}})
                    return
                status = int(turn.get("status") or 200)
                if status != 200:
                    payload = json.dumps(turn.get("errorBody")
                                         or {"error": {"message": "scripted failure"}}
                                         ).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                endpoint._stream(self.wfile, turn)

        self._server = ThreadingHTTPServer((self.host, 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.base_url = f"http://{self.host}:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()

    # -- bookkeeping -- -----------------------------------------------------------
    def _note(self, handler, method: str, body: bytes):
        try:
            parsed = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            parsed = {"_unparsed": body.decode("utf-8", "replace")[:2000]}
        is_chat = method == "POST" and handler.path.rstrip("/").endswith("chat/completions")
        with self._lock:
            bucket = self.rows if is_chat else self.models_rows
            row = {"n": len(bucket) + 1, "method": method, "path": handler.path,
                   "receivedAt": time.time(),
                   "sawAuthorization": bool(handler.headers.get("Authorization")),
                   "body": parsed}
            bucket.append(row)
            if is_chat:
                self.streams.append({"n": row["n"], "receivedAt": row["receivedAt"],
                                     "startedAt": time.time(), "finishedAt": None,
                                     "aborted": False})
            if is_chat and self.wire_path is not None:
                self.wire_path.parent.mkdir(parents=True, exist_ok=True)
                with self.wire_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if not is_chat:
            return None
        with self._lock:
            if not self.turns:
                if self.repeat_last and self._last_turn is not None:
                    self.repeated_turns += 1
                    return self._last_turn
                self.exhausted_requests += 1
                return None
            self._last_turn = self.turns.pop(0)
            return self._last_turn

    def chat_requests(self) -> list:
        with self._lock:
            return [row for row in self.rows]

    def chat_count(self) -> int:
        with self._lock:
            return len(self.rows)

    def requests_at(self, epoch: float | None) -> int:
        """Requests whose arrival was at or before `epoch` -- the linearization count."""
        with self._lock:
            return len([row for row in self.rows
                        if epoch is not None and row["receivedAt"] <= float(epoch)])

    def in_flight_count(self) -> int:
        with self._lock:
            return self.in_flight

    def wait_in_flight(self, *, timeout: float) -> bool:
        """Block until at least one chat response is being streamed. An event, not a
        sleep: the driver acts on the arrival, and the deadline only bounds the wait."""
        return self._streaming.wait(timeout=timeout)

    def wait_idle(self, *, timeout: float) -> bool:
        return self._idle.wait(timeout=timeout)

    # -- streaming -- --------------------------------------------------------------
    def _chunk(self, delta: dict, finish_reason=None, usage=None) -> str:
        payload = {
            "id": "chatcmpl-fx4tap",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if usage is not None:
            payload["usage"] = usage
        return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

    def _stream(self, handle, turn: dict) -> None:
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            record = self.streams[-1]
        self._idle.clear()
        self._streaming.set()
        delay_ms = int(turn.get("delayMs") or 0)
        chunk_chars = max(1, int(turn.get("chunkChars") or 24))
        chunk_delay = int(turn.get("chunkDelayMs") or 0)
        usage = None
        if not turn.get("omitUsage"):
            prompt = int(turn.get("inputTokens") or 10)
            completion = int(turn.get("outputTokens") or 10)
            usage = {"prompt_tokens": prompt, "completion_tokens": completion,
                     "total_tokens": prompt + completion,
                     "prompt_tokens_details": {"cached_tokens": int(
                         turn.get("cachedInputTokens") or 0)}}
        write = lambda text: handle.write(text.encode("utf-8"))  # noqa: E731
        aborted = False
        try:
            if delay_ms:
                time.sleep(delay_ms / 1000.0)
            if turn.get("fail"):
                write(self._chunk({"content": ""}, None))
                write("data: " + json.dumps(
                    {"error": {"message": str(turn["fail"]), "type": "scripted_error"}},
                    ensure_ascii=False) + "\n\n")
                write("data: [DONE]\n\n")
                handle.flush()
                return
            text = str(turn.get("text") or "")
            for start in range(0, len(text), chunk_chars):
                write(self._chunk({"content": text[start:start + chunk_chars]}))
                handle.flush()
                if chunk_delay:
                    time.sleep(chunk_delay / 1000.0)
            for index, call in enumerate(turn.get("toolCalls") or []):
                arguments = json.dumps(call.get("arguments") or {}, ensure_ascii=False)
                write(self._chunk({"tool_calls": [{
                    "index": index,
                    "id": call.get("id") or f"call_fx4_{record['n']}_{index}",
                    "type": "function",
                    "function": {"name": wire_tool_name(str(call["name"])),
                                 "arguments": arguments},
                }]}))
                handle.flush()
            finish = turn.get("finishReason")
            if finish is None:
                finish = "tool_calls" if turn.get("toolCalls") else "stop"
            write(self._chunk({}, finish, usage=usage))
            write("data: [DONE]\n\n")
            handle.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The harness aborts a cancelled response; that abort is the behaviour under
            # test, recorded here rather than raised.
            aborted = True
        finally:
            with self._lock:
                self.in_flight -= 1
                record["finishedAt"] = time.time()
                record["aborted"] = aborted
                if self.in_flight <= 0:
                    self._streaming.clear()
                    self._idle.set()

    # -- facts -- ------------------------------------------------------------------
    def facts(self) -> dict:
        with self._lock:
            return {"chatRequests": len(self.rows),
                    "modelsRequests": len(self.models_rows),
                    "maxInFlight": self.max_in_flight,
                    "exhaustedRequests": self.exhausted_requests,
                    "repeatedTurns": self.repeated_turns,
                    "scriptMode": "repeat-last" if self.repeat_last else "single-pass",
                    "streams": [dict(row) for row in self.streams]}


class TapProxy:
    """The same tap, forwarding to a real endpoint.

    A real-provider run still needs a request tap: "zero requests after the cancel" and
    "the tap and the turn agree" are claims about arrival. So the harness points at this
    loopback proxy, and the proxy forwards to the upstream base URL, streaming the
    response through unchanged.

    The `Authorization` header is forwarded, never recorded: the row keeps
    `sawAuthorization`. Upstream errors are relayed as they are.
    """

    def __init__(self, upstream: str, *, wire_path=None, host="127.0.0.1"):
        from urllib.parse import urlsplit
        self.upstream = upstream.rstrip("/")
        parts = urlsplit(self.upstream)
        self.scheme = parts.scheme or "http"
        self.upstream_host = parts.hostname or "127.0.0.1"
        self.upstream_port = parts.port or (443 if self.scheme == "https" else 80)
        self.upstream_prefix = parts.path.rstrip("/")
        self.wire_path = Path(wire_path) if wire_path else None
        self.host = host
        self.rows: list = []
        self.models_rows: list = []
        self.failures: list = []
        self._lock = threading.Lock()
        self._server = None
        self._thread = None
        self.port = 0
        self.base_url = ""

    def start(self) -> str:
        import http.client

        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                return

            def _record(self, method: str, body: bytes) -> dict:
                try:
                    parsed = json.loads(body.decode("utf-8")) if body else {}
                except ValueError:
                    parsed = {"_unparsed": body.decode("utf-8", "replace")[:2000]}
                with proxy._lock:
                    bucket = proxy.rows if method == "POST" else proxy.models_rows
                    row = {"n": len(bucket) + 1, "method": method, "path": self.path,
                           "receivedAt": time.time(),
                           "sawAuthorization": bool(self.headers.get("Authorization")),
                           "body": parsed}
                    bucket.append(row)
                    # The wire line is written when the exchange is over (see `_flush`):
                    # status and usage are only known then, and a row that arrives without
                    # them cannot answer "was it rate limited" or "were the tokens metered".
                    return row

            def _flush(self, row: dict) -> None:
                row.setdefault("finishedAt", time.time())
                if proxy.wire_path is None or row.get("method") != "POST":
                    return
                with proxy._lock:
                    proxy.wire_path.parent.mkdir(parents=True, exist_ok=True)
                    with proxy.wire_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")

            def _upstream(self):
                factory = (http.client.HTTPSConnection if proxy.scheme == "https"
                           else http.client.HTTPConnection)
                return factory(proxy.upstream_host, proxy.upstream_port, timeout=600)

            def _relay(self, body: bytes, row: dict) -> None:
                headers = {"Content-Type": self.headers.get("Content-Type")
                           or "application/json",
                           "Accept": self.headers.get("Accept") or "*/*"}
                authorization = self.headers.get("Authorization")
                if authorization:
                    headers["Authorization"] = authorization
                target = proxy.upstream_prefix + (self.path[len("/v1"):]
                                                  if self.path.startswith("/v1")
                                                  else self.path)
                connection = self._upstream()
                try:
                    connection.request("POST", target, body=body, headers=headers)
                    response = connection.getresponse()
                except OSError as error:
                    with proxy._lock:
                        proxy.failures.append({"path": target, "error": str(error)})
                    row["status"] = 502
                    row["usage"] = None
                    payload = json.dumps({"error": {"message":
                                                    f"tap upstream failed: {error}"}}
                                         ).encode("utf-8")
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self._flush(row)
                    return
                row["status"] = response.status
                row["upstreamUrl"] = target
                self.send_response(response.status)
                self.send_header("Content-Type",
                                 response.getheader("Content-Type")
                                 or "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                scanner = StreamUsage()
                aborted = False
                try:
                    while True:
                        chunk = response.read1(4096)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        scanner.feed(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    aborted = True
                finally:
                    connection.close()
                    scanner.close()
                    row["aborted"] = aborted
                    row.update(scanner.facts())
                    row["usageSource"] = ("absent: the response carried no usage object"
                                          if row["usage"] is None else "response stream")
                    self._flush(row)

            def do_GET(self):  # noqa: N802
                row = self._record("GET", b"")
                target = proxy.upstream_prefix + (self.path[len("/v1"):]
                                                  if self.path.startswith("/v1")
                                                  else self.path)
                headers = {}
                authorization = self.headers.get("Authorization")
                if authorization:
                    headers["Authorization"] = authorization
                connection = self._upstream()
                try:
                    connection.request("GET", target, headers=headers)
                    response = connection.getresponse()
                    payload = response.read()
                    status = response.status
                    content_type = response.getheader("Content-Type") or "application/json"
                except OSError as error:
                    with proxy._lock:
                        proxy.failures.append({"path": target, "error": str(error)})
                    payload = json.dumps({"error": {"message":
                                                    f"tap upstream failed: {error}"}}
                                         ).encode("utf-8")
                    status, content_type = 502, "application/json"
                finally:
                    connection.close()
                row["status"] = status
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                row = self._record("POST", body)
                self._relay(body, row)

        self._server = ThreadingHTTPServer((self.host, 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.base_url = f"http://{self.host}:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def chat_count(self) -> int:
        with self._lock:
            return len(self.rows)

    def facts(self) -> dict:
        with self._lock:
            return {"chatRequests": len(self.rows), "modelsRequests": len(self.models_rows),
                    "failures": list(self.failures), "maxInFlight": None,
                    "exhaustedRequests": 0, "streams": [],
                    "source": "tap-proxy"}
