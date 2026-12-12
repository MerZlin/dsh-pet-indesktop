"""A scripted SearXNG-shaped search endpoint on loopback, for the sample that needs search.

Why this exists
---------------
`T08-S4` asks the model to *find* the registry address instead of being handed it, which is
the one thing no other T08 sample exercises. It was left unrun because `web.search` needs a
host-declared backend, and every declaration the product ships wants something this lane does
not have (a vendor key). It does not have to: a **declared local endpoint** is the documented
keyless case (`crates/pet-tools/src/host.rs`: "or a local endpoint such as a self-hosted
SearXNG"), and a declaration of one *is* the endpoint grant
(`pet-harness::policy_with_declared_endpoints`), so an unattended turn may use it without an
ask (`pet-permission` net_rules, `a_declared_search_endpoint_may_be_used_without_asking_every_time`).

So the backend is this file: a real HTTP server on 127.0.0.1 that speaks the SearXNG wire the
harness itself writes (`GET <endpoint>?q=…&format=json` → `{"results": […]}`), answering from a
**script** that lives in the fixture (`search/backend.json`). What is emulated is the engine;
what is real is everything else — the harness dials it over TCP, parses the answer, classifies
a non-2xx as a failure, hands the hits to the model, and `web.fetch` then opens the page the
search revealed (a real public page, pinned by the fixture).

Two rules this server keeps, because both are ways an eval fixture lies:

* **It never invents a status.** A rule says `status`; the reply carries exactly that, and the
  request log records what was matched. The verifier compares the wire against that log, so
  "the tool said 429" cannot be a story the tool told about itself.
* **It answers nothing else.** A path outside the declared one is 404 and a missing
  `format=json` is 400, so "the tool called the endpoint the user saved" is checkable instead
  of assumed.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

#: The one query string this wire carries. SearXNG's JSON form; `pet-tools` writes both keys.
FORMAT_PARAM = "format"


def _matches(rule: dict, query: str) -> bool:
    needles = [str(item).lower() for item in rule.get("whenQueryContainsAll") or []]
    if not needles:
        return False
    lowered = query.lower()
    return all(needle in lowered for needle in needles)


class ScriptedSearchBackend:
    """Serves `script` on loopback; `start()` returns the endpoint to declare.

    `script` is the fixture file's own JSON (`{"backend", "path", "rules", "otherwise"}`), read
    once by the runner and used for two things: this server's answers, and the queries the
    scripted model sends. One file, so the answer cannot be about a query nobody asked.
    """

    def __init__(self, script: dict, *, log_path: Path | None = None,
                 host: str = "127.0.0.1") -> None:
        self.script = script
        self.path = str(script.get("path") or "/search")
        self.log_path = Path(log_path) if log_path else None
        self.host = host
        self.rows: list = []
        self.port = 0
        self._lock = threading.Lock()
        self._counter = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ------------------------------------------------------------------
    def start(self) -> str:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):  # noqa: D401 - silence the default stderr log
                return

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                backend._handle(self)

        self._server = ThreadingHTTPServer((self.host, 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="h0c-search", daemon=True)
        self._thread.start()
        return self.endpoint()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def endpoint(self) -> str:
        """The address to declare: scheme + host + port + base path, exactly what is granted."""
        return f"http://{self.host}:{self.port}{self.path}"

    # -- one request ----------------------------------------------------------------
    def _rule(self, query: str) -> tuple:
        for rule in self.script.get("rules") or []:
            if _matches(rule, query):
                return rule, str(rule.get("id") or "rule")
        otherwise = self.script.get("otherwise")
        if isinstance(otherwise, dict):
            return otherwise, str(otherwise.get("id") or "otherwise")
        return {"status": 200, "json": {"results": []}}, "otherwise"

    def _handle(self, handler) -> None:
        parts = urlsplit(handler.path)
        params = parse_qs(parts.query)
        query = (params.get("q") or [""])[0]
        with self._lock:
            self._counter += 1
            index = self._counter
        row = {"n": index, "at": round(time.time(), 3), "path": parts.path, "q": query,
               "format": (params.get(FORMAT_PARAM) or [""])[0]}
        if parts.path != self.path:
            row.update({"matched": "wrong-path", "status": 404})
            self._send_json(handler, 404, {"error": "this instance serves " + self.path})
        elif row["format"] != "json":
            row.update({"matched": "format-missing", "status": 400})
            self._send_json(handler, 400, {
                "error": "this instance answers JSON only; the request stated "
                         f"{FORMAT_PARAM}={row['format']!r}"})
        else:
            rule, matched = self._rule(query)
            status = int(rule.get("status") or 200)
            row.update({"matched": matched, "status": status})
            # A rule's own headers travel with its body, so a 429 can carry Retry-After the
            # way a real instance does without a second, partial `send_header` path.
            if "json" in rule:
                self._send_json(handler, status, rule["json"], extra=rule.get("headers"))
            else:
                self._send_text(handler, status, str(rule.get("body") or ""),
                                extra=rule.get("headers"))
        self._record(row)

    def _record(self, row: dict) -> None:
        with self._lock:
            self.rows.append(row)
            if self.log_path is None:
                return
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    @staticmethod
    def _respond(handler, status: int, body: bytes, content_type: str,
                 extra: dict | None) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        for name, value in (extra or {}).items():
            handler.send_header(str(name), str(value))
        handler.end_headers()
        handler.wfile.write(body)

    def _send_json(self, handler, status: int, payload, extra: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._respond(handler, status, body, "application/json; charset=utf-8", extra)

    def _send_text(self, handler, status: int, text: str, extra: dict | None = None) -> None:
        self._respond(handler, status, text.encode("utf-8"), "text/plain; charset=utf-8", extra)
