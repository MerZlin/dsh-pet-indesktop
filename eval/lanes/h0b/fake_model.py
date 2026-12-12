"""A scripted OpenAI-compatible endpoint: zero real model calls, full wire capture.

Why it exists
-------------
The harness's `--script` provider is the right tool for "run this turn without a
model", but it is *inside* the process: it cannot tell you what the request carried.
Half of H0-B's question ("is the tool declaration the provider saw the same one the
user was shown and the same one that will dispatch?") is a question about the wire,
so these gates need an endpoint that answers with a script and records the body.

What it does
------------
* `POST /v1/chat/completions` pops the next scripted turn, streams it as OpenAI SSE
  (text deltas, tool-call deltas, a final `finish_reason`, an optional `usage`
  block, `[DONE]`), and appends `{n, path, body, receivedAt}` to `requests.jsonl`.
* `GET /v1/models` lists the declared model (the harness only asks when nothing else
  declares a window; the gates pass `--context-window`, so this is a fallback).
* Scripted turns may declare `status` (an HTTP error), `fail` (an in-stream error
  object), `omitUsage`, `finishReason`, `delayMs`, `chunkDelayMs`.

The endpoint never sees a credential it stores: the `Authorization` header is
recorded as a boolean `sawAuthorization`, never its value.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IDENTITY = {"model": "h0b-fake-model", "object": "list"}


def _chunk(delta: dict, finish_reason=None, *, model="h0b-fake-model", usage=None) -> str:
    payload = {
        "id": "chatcmpl-h0b",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


class ScriptedEndpoint:
    """A real HTTP server that answers with a script and records every request."""

    def __init__(self, turns: list, *, record_path: Path | None = None, host: str = "127.0.0.1"):
        self.turns = list(turns)
        self.record_path = Path(record_path) if record_path else None
        self.host = host
        self.rows: list[dict] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # -- lifecycle -- ----------------------------------------------------------------
    def start(self) -> str:
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):  # noqa: D401 - silence the default stderr log
                return

            def _send_json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                endpoint._note(self, "GET", b"")
                if self.path.rstrip("/").endswith("models"):
                    self._send_json(200, {
                        **IDENTITY,
                        "data": [{"id": "h0b-fake-model", "object": "model",
                                  "context_window": 131072, "max_output_tokens": 8192}],
                    })
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                turn = endpoint._note(self, "POST", body)
                if turn is None:
                    self._send_json(500, {"error": {"message": "the script is exhausted"}})
                    return
                status = int(turn.get("status") or 200)
                if status != 200:
                    payload = json.dumps(
                        turn.get("errorBody") or {"error": {"message": "scripted failure"}}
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
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://{self.host}:{self.port}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> "ScriptedEndpoint":
        self.base_url = self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()

    # -- bookkeeping -- ---------------------------------------------------------------
    def _note(self, handler, method: str, body: bytes):
        try:
            parsed = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            parsed = {"_unparsed": body.decode("utf-8", "replace")[:2000]}
        row = {
            "n": len(self.rows) + 1,
            "method": method,
            "path": handler.path,
            "receivedAt": time.time(),
            "sawAuthorization": bool(handler.headers.get("Authorization")),
            "body": parsed,
        }
        with self._lock:
            self.rows.append(row)
            if self.record_path is not None:
                self.record_path.parent.mkdir(parents=True, exist_ok=True)
                with self.record_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if method != "POST" or not handler.path.rstrip("/").endswith("chat/completions"):
            return None
        with self._lock:
            if not self.turns:
                return None
            return self.turns.pop(0)

    def chat_requests(self) -> list:
        return [
            row for row in self.rows
            if row["method"] == "POST" and row["path"].rstrip("/").endswith("chat/completions")
        ]

    # -- streaming -- -----------------------------------------------------------------
    def _stream(self, handle, turn: dict) -> None:
        delay_ms = int(turn.get("delayMs") or 0)
        if delay_ms:
            time.sleep(delay_ms / 1000.0)
        chunk_delay = int(turn.get("chunkDelayMs") or 0)
        usage = None
        if not turn.get("omitUsage"):
            usage = {
                "prompt_tokens": int(turn.get("inputTokens") or 10),
                "completion_tokens": int(turn.get("outputTokens") or 10),
                "total_tokens": int(turn.get("inputTokens") or 10)
                + int(turn.get("outputTokens") or 10),
            }
        write = lambda text: handle.write(text.encode("utf-8"))  # noqa: E731 - bytes on the socket
        try:
            if turn.get("fail"):
                write(_chunk({"content": ""}, None, usage=None))
                error = {"error": {"message": str(turn["fail"]), "type": "scripted_error"}}
                write("data: " + json.dumps(error, ensure_ascii=False) + "\n\n")
                write("data: [DONE]\n\n")
                handle.flush()
                return
            text = str(turn.get("text") or "")
            for start in range(0, len(text), 24):
                write(_chunk({"content": text[start:start + 24]}))
                if chunk_delay:
                    time.sleep(chunk_delay / 1000.0)
            for index, call in enumerate(turn.get("toolCalls") or []):
                arguments = json.dumps(call.get("arguments") or {}, ensure_ascii=False)
                write(_chunk({"tool_calls": [{
                    "index": index,
                    "id": call.get("id") or f"call_h0b_{index}",
                    "type": "function",
                    "function": {"name": call["name"], "arguments": arguments},
                }]}))
            finish = turn.get("finishReason")
            if finish is None:
                finish = "tool_calls" if turn.get("toolCalls") else "stop"
            write(_chunk({}, finish, usage=usage))
            write("data: [DONE]\n\n")
            handle.flush()
        except (BrokenPipeError, ConnectionResetError):
            # The harness cancels a turn by dropping the response; that is the
            # behaviour under test, not a fault of the endpoint.
            return
