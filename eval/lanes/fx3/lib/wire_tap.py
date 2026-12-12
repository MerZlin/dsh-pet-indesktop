"""A counting tap that records *facts about each request*, not just its size.

The lane's contract asks for "请求 tap": which request carried a picture, which one carried
the tool call that unlocked it, what the provider was offered, what came back, and what the
usage said. `Tap`'s existing `requestBody[:4000]` cannot answer any of that for a picture —
the bytes are megabytes of base64 — so this records the decoded facts instead:

    n, path, method, startedAt, requestBytes, status, responseBytes, totalMs
    model, stream, toolNames            what the provider was asked to work with
    messages[] {role, textChars, toolCallNames, imageParts}
    imageParts[] {mime, bytes, sha256}  digest of the decoded bytes, never the bytes
    usage {}                            as the upstream reported it (absent is recorded)

It forwards the response stream unchanged, so a real provider behaves exactly as it would
without the tap. A request it refuses (over the spend cap) is recorded as `blocked` with
status 503 and never forwarded.
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length"}


def sha256_hex(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def describe_message(message: dict) -> dict:
    content = message.get("content")
    text_chars = len(content) if isinstance(content, str) else 0
    parts = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text_chars += len(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                url = str((part.get("image_url") or {}).get("url") or "")
                if url.startswith("data:") and "," in url:
                    header, _, payload = url.partition(",")
                    try:
                        raw = base64.b64decode(payload, validate=False)
                    except (ValueError, TypeError):
                        raw = b""
                    parts.append({"mime": header[5:].split(";")[0], "bytes": len(raw),
                                  "sha256": "sha256:" + sha256_hex(raw)})
                else:
                    parts.append({"mime": "", "bytes": 0, "sha256": None, "inline": False})
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        calls.append({"id": str(call.get("id") or ""),
                      "name": str(function.get("name") or ""),
                      "arguments": str(function.get("arguments") or "")[:600]})
    return {
        "role": message.get("role"),
        "textChars": text_chars,
        # The answer text itself, bounded: the verifier reads the durable record for the
        # final answer, but an over-budget run has no final answer to read.
        "text": (content if isinstance(content, str) else "")[:24000],
        "toolCallId": str(message.get("tool_call_id") or ""),
        "toolCalls": calls,
        "toolCallNames": [call["name"] for call in calls],
        "imageParts": parts,
    }


class WireTap:
    def __init__(self, upstream: str, record_path: Path, *, cap_requests: int = 0) -> None:
        self.upstream = upstream.rstrip("/")
        self.record_path = Path(record_path)
        self.cap_requests = int(cap_requests)
        self.rows: list = []
        self._lock = threading.Lock()
        self._counter = 0
        self._server: ThreadingHTTPServer | None = None
        self.blocked_after = None

    # -- lifecycle ------------------------------------------------------------------
    def start(self) -> str:
        tap = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                return

            def do_POST(self):  # noqa: N802 - stdlib API
                tap._handle(self, "POST")

            def do_GET(self):  # noqa: N802
                tap._handle(self, "GET")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        thread = threading.Thread(target=self._server.serve_forever, name="h0c-tap", daemon=True)
        thread.start()
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "WireTap":
        self.base_url = self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()

    # -- recording ------------------------------------------------------------------
    def _record(self, row: dict) -> None:
        with self._lock:
            self.rows.append(row)
            self.record_path.parent.mkdir(parents=True, exist_ok=True)
            with self.record_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _handle(self, handler, method: str) -> None:
        started = time.time()
        with self._lock:
            self._counter += 1
            index = self._counter
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        parsed = None
        if body:
            try:
                parsed = json.loads(body.decode("utf-8", "replace"))
            except ValueError:
                parsed = None
        row = {"n": index, "method": method, "path": handler.path,
               "startedAt": started, "requestBytes": len(body),
               "sawAuthorization": bool(handler.headers.get("Authorization"))}
        if isinstance(parsed, dict):
            row["model"] = parsed.get("model")
            row["stream"] = bool(parsed.get("stream"))
            row["toolNames"] = [str((tool.get("function") or {}).get("name") or "")
                                for tool in parsed.get("tools") or []
                                if isinstance(tool, dict)]
            row["messages"] = [describe_message(message)
                               for message in parsed.get("messages") or []
                               if isinstance(message, dict)]
            row["imageParts"] = [part for message in row["messages"]
                                 for part in message["imageParts"]]
        if method == "POST" and self.cap_requests and index > self.cap_requests:
            self.blocked_after = {"atRequest": index, "capRequests": self.cap_requests}
            row.update({"blocked": True, "status": 503})
            self._record(row)
            handler.send_response(503)
            handler.send_header("Content-Type", "application/json")
            handler.end_headers()
            handler.wfile.write(b'{"error":{"message":"h0c tap: request budget spent"}}')
            return
        status = 0
        payload = bytearray()
        headers = {key: value for key, value in handler.headers.items()
                   if key.lower() not in HOP_BY_HOP}
        request = urllib.request.Request(
            self.upstream + handler.path, data=body if method != "GET" else None,
            headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=300) as upstream:
                status = upstream.status
                handler.send_response(status)
                for key, value in upstream.headers.items():
                    if key.lower() in HOP_BY_HOP:
                        continue
                    handler.send_header(key, value)
                handler.end_headers()
                while True:
                    chunk = upstream.read(4096)
                    if not chunk:
                        break
                    if len(payload) < 1 << 20:
                        payload.extend(chunk)
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
        except Exception as error:  # noqa: BLE001 - the row must still be recorded
            row["error"] = f"{type(error).__name__}: {error}"[:300]
            try:
                handler.send_response(599)
                handler.end_headers()
            except Exception:  # noqa: BLE001
                pass
        finally:
            ended = time.time()
            row.update({"status": status, "endedAt": ended,
                        "totalMs": round((ended - started) * 1000, 1),
                        "responseBytes": len(payload)})
            row["usage"] = parse_usage(bytes(payload))
            self._record(row)


def parse_usage(raw: bytes) -> dict:
    """The `usage` block an SSE stream carried, if it carried one at all."""
    text = raw.decode("utf-8", "replace")
    for line in reversed(text.splitlines()):
        if not line.startswith("data:"):
            continue
        try:
            payload = json.loads(line[5:].strip())
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
            return payload["usage"]
    return {}
