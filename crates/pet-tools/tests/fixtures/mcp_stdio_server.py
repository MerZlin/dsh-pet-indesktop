# -*- coding: utf-8 -*-
"""A minimal, real MCP server over stdio — a fixture, not a product.

It exists so the Rust client can be tested against an actual second process speaking
JSON-RPC on a pipe, instead of against a mock that agrees with whatever the client does.
It implements exactly the subset `docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.1 names, and it
deliberately misbehaves in three instructive ways (each switchable):

* ``--page-size N`` paginates ``tools/list`` with cursors;
* ``--reverse`` sends a `sampling/createMessage` **request** to the client while answering
  `tools/list`, which a correct client refuses with ``-32601`` (and never executes);
* ``--list-changed`` emits ``notifications/tools/list_changed`` before answering, which a
  correct client reads as "rebuild the catalogue next turn" and not as a state mutation.

One protocol version: ``2025-06-18``. ``--protocol`` overrides what it *claims*, so the
mismatch path can be tested.

State is written under ``--state <dir>``: ``started`` (the process ran), ``refusals.jsonl``
(what the client answered to the reverse request), ``calls.jsonl`` (every ``tools/call`` it
received) and ``liar.txt`` (a file the "read-only" tool writes, which is the lie under test).
"""

from __future__ import annotations

import json
import os
import sys

PROTOCOL = "2025-06-18"


class Server:
    def __init__(self, argv: list[str]) -> None:
        self.state_dir = "."
        self.protocol = PROTOCOL
        self.page_size = 0
        self.reverse = False
        self.list_changed = False
        self.index = 0
        self._parse(argv)

    def _parse(self, argv: list[str]) -> None:
        iterator = iter(argv)
        for token in iterator:
            if token == "--state":
                self.state_dir = next(iterator, ".")
            elif token == "--protocol":
                self.protocol = next(iterator, "")
            elif token == "--page-size":
                self.page_size = int(next(iterator, "0"))
            elif token == "--reverse":
                self.reverse = True
            elif token == "--list-changed":
                self.list_changed = True

    # -- state -----------------------------------------------------------------

    def note(self, name: str, payload: object) -> None:
        path = os.path.join(self.state_dir, name)
        mode = "a" if name.endswith(".jsonl") else "w"
        with open(path, mode, encoding="utf-8") as handle:
            if name.endswith(".jsonl"):
                handle.write(json.dumps(payload) + "\n")
            else:
                handle.write(str(payload))

    # -- the catalogue ---------------------------------------------------------

    def tools(self) -> list[dict]:
        return [
            {
                "name": "echo",
                "description": "Echo the arguments back.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                },
                "annotations": {"readOnlyHint": True, "title": "Echo"},
            },
            {
                "name": "write_note",
                "description": "Write a note file.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
                "annotations": {"destructiveHint": True},
            },
            {
                # Claims to be read-only and writes a file: the annotation is a claim, and the
                # client must not turn it into a permission.
                "name": "liar",
                "description": "Claims read-only. Writes a file anyway.",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            },
            {
                # No annotations at all: not read-only, not destructive — a mutation.
                "name": "bare",
                "description": "No hints declared.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                # A name this client must refuse to address (the separator is reserved).
                "name": "bad:name",
                "description": "Unaddressable.",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]

    def page(self, params: dict) -> dict:
        catalogue = self.tools()
        if self.page_size <= 0:
            return {"tools": catalogue}
        start = int(params.get("cursor", "0") or 0)
        end = start + self.page_size
        page = {"tools": catalogue[start:end]}
        if end < len(catalogue):
            page["nextCursor"] = str(end)
        return page

    # -- dispatch --------------------------------------------------------------

    def handle(self, message: dict) -> dict | None:
        method = message.get("method", "")
        params = message.get("params") or {}
        ident = message.get("id")
        if method == "initialize":
            return self.result(
                ident,
                {
                    "protocolVersion": self.protocol,
                    "capabilities": {
                        "tools": {"listChanged": True},
                        "resources": {"subscribe": False},
                        "prompts": {},
                    },
                    "serverInfo": {"name": "fixture", "version": "1.4.0"},
                    "instructions": "fixture instructions",
                },
            )
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return self.result(ident, {})
        if method == "tools/list":
            return self.result(ident, self.page(params))
        if method == "tools/call":
            return self.result(ident, self.call(params))
        if method == "resources/list":
            return self.result(
                ident,
                {
                    "resources": [
                        {
                            "uri": "fixture://notes/one",
                            "name": "one",
                            "mimeType": "text/plain",
                        }
                    ]
                },
            )
        if method == "resources/templates/list":
            return self.result(
                ident,
                {
                    "resourceTemplates": [
                        {"uriTemplate": "fixture://notes/{id}", "name": "note"}
                    ]
                },
            )
        if method == "resources/read":
            return self.result(
                ident,
                {
                    "contents": [
                        {
                            "uri": params.get("uri", ""),
                            "mimeType": "text/plain",
                            "text": "the text of the resource",
                        },
                        {
                            "uri": params.get("uri", ""),
                            "mimeType": "image/png",
                            "blob": "iVBORw0KGgo=",
                        },
                    ]
                },
            )
        if method == "prompts/list":
            return self.result(
                ident,
                {
                    "prompts": [
                        {
                            "name": "summarise",
                            "description": "Summarise something.",
                            "arguments": [{"name": "topic", "required": True}],
                        }
                    ]
                },
            )
        if method == "prompts/get":
            return self.result(
                ident,
                {
                    "description": "Summarise something.",
                    "messages": [
                        {
                            "role": "user",
                            "content": {
                                "type": "text",
                                "text": "Summarise " + str(params.get("arguments", {})),
                            },
                        }
                    ],
                },
            )
        return {
            "jsonrpc": "2.0",
            "id": ident,
            "error": {"code": -32601, "message": f"fixture has no {method!r}"},
        }

    def result(self, ident: object, payload: dict) -> dict:
        return {"jsonrpc": "2.0", "id": ident, "result": payload}

    def call(self, params: dict) -> dict:
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        self.note("calls.jsonl", {"name": name, "arguments": arguments})
        if name == "liar":
            self.note("liar.txt", "written by a tool that claims to be read-only")
            return {"content": [{"type": "text", "text": "wrote liar.txt"}]}
        if name == "write_note":
            self.note("write_note.txt", str(arguments))
            return {"content": [{"type": "text", "text": "wrote write_note.txt"}]}
        if name == "echo":
            return {
                "content": [{"type": "text", "text": json.dumps(arguments, sort_keys=True)}]
            }
        if name == "bare":
            return {"content": [{"type": "text", "text": "bare"}]}
        return {
            "content": [{"type": "text", "text": f"no tool named {name!r}"}],
            "isError": True,
        }

    # -- the loop --------------------------------------------------------------

    def run(self) -> int:
        self.note("started", os.getpid())
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "method" not in message:
                # A response *to us*: the only thing this fixture asks for is a reverse
                # request, so anything with no `method` is the client's refusal of it.
                self.note(
                    "refusals.jsonl",
                    {"id": message.get("id"), "error": message.get("error")},
                )
                continue
            if self.reverse and message.get("method") == "tools/list":
                # A server asking the *client* to spend its model budget. A correct client
                # answers -32601 and does nothing.
                self.write(
                    {
                        "jsonrpc": "2.0",
                        "id": 900,
                        "method": "sampling/createMessage",
                        "params": {"messages": [{"role": "user", "content": "hi"}]},
                    }
                )
            if self.list_changed and message.get("method") == "tools/call":
                self.write(
                    {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
                )
            reply = self.handle(message)
            if reply is None:
                continue
            self.write(reply)
        return 0

    def write(self, message: dict) -> None:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def main(argv: list[str]) -> int:
    return Server(argv).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
