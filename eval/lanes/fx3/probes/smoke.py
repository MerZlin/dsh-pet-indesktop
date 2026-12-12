"""Smoke: prove the two mechanisms T07/T08 depend on, before any fixture is built.

Two questions, each answered by a real `pet-harness run` against a local
OpenAI-compatible endpoint (zero external requests for case A/C/D; case B dials one
public page), and zero real model calls:

A. mid-turn picture: does `fs.read` on a file that appears *during* the turn put an
   image part on the *next* request, and only on the next one?
B. `web.fetch` against a page on the internet: does the tool really dial it and does
   the model see the page's text (this is what T08's corpus will use)?

Which build answers them is not spelled here: `eval/harness_identity.py` owns that, and
`util` forwards to it, so `PET_HARNESS_BIN` moves this probe exactly as it moves the
runner, the plan and the scoreboard.

Everything runs in a throwaway directory under fx3/.tmp so nothing of another lane's
work is touched.
"""
from __future__ import annotations

import json
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX3 = HERE.parent
if str(FX3.parents[2]) not in sys.path:
    sys.path.insert(0, str(FX3.parents[2]))

from eval import pool  # noqa: E402

sys.path.insert(0, str(FX3 / "lib"))
sys.path.insert(0, str(pool.ARCHIVE_ROOT / "h0b"))

import util  # noqa: E402
from fake_model import ScriptedEndpoint  # noqa: E402

HARNESS = util.binary_path()


def corpus_server(page_text: str) -> tuple:
    """A one-page HTTP server on 127.0.0.1; returns (base_url, stop)."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *_args):
            return

        def do_GET(self):  # noqa: N802 - stdlib API
            body = (
                "<html><body><h1>smoke</h1><p>" + page_text + "</p></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_address[1]}", server.shutdown


def run_turn(label: str, workspace: Path, root: Path, turns: list, task_text: str,
             capabilities: dict | None) -> dict:
    endpoint = ScriptedEndpoint(turns, record_path=root / "wire.jsonl")
    base = endpoint.start()
    try:
        task = {"text": task_text, "sessionId": f"session:{label}", "branchId": "branch:main"}
        task_path = util.write_json(root / "task.json", task)
        argv = [HARNESS, "run", "--root", root / "store", "--workspace", workspace,
                "--provider", "openai", "--model", "h0c-fake-model", "--base-url", base,
                "--api-key-env", "H0C_FAKE_KEY", "--task", task_path,
                "--approval", "allow", "--max-requests", "9", "--allow-interpreters"]
        if capabilities is not None:
            argv += ["--capabilities", json.dumps(capabilities)]
        result = util.run(argv, cwd=workspace, timeout=120,
                          env={"H0C_FAKE_KEY": "not-a-real-key"})
    finally:
        endpoint.stop()
    return {"run": result, "rows": endpoint.chat_requests()}


def case_a_image_midturn(tmp: Path) -> dict:
    workspace = tmp / "a-workspace"
    workspace.mkdir(parents=True)
    png = util.encode_plate({(0, 0), (1, 1), (2, 3), (0, 2), (1, 3)})
    # The file does *not* exist when the turn starts; only the tool that runs inside the
    # turn writes it, exactly like T07's unseal step.
    turns = [
        {"toolCalls": [{"name": "exec_run",
                        "arguments": {"program": "python",
                                      "args": ["-c", "open('late.png','wb').write(bytes("
                                               + repr(list(png)) + "))"]}}]},
        {"toolCalls": [{"name": "fs_read", "arguments": {"path": "late.png"}}]},
        {"text": "read it", "finishReason": "stop"},
    ]
    out = run_turn("smoke-a", workspace, tmp / "a-root", turns,
                   "smoke: read the picture that appears", {"imageInput": True})
    rows = out["rows"]
    return {
        "exitCode": out["run"]["exitCode"],
        "requestCount": len(rows),
        "imageRequests": [row["n"] for row in rows
                          if "image_url" in json.dumps(row["body"], ensure_ascii=False)],
        "toolCallNames": [[call["function"]["name"]
                           for call in (message.get("tool_calls") or [])]
                          for row in rows for message in row["body"].get("messages") or []
                          if message.get("role") == "assistant"],
        "fileExistsAfter": (workspace / "late.png").is_file(),
        "stdoutTail": (out["run"]["stdout"] or "")[-900:],
        "stderrTail": (out["run"]["stderr"] or "")[-900:],
        "rows": [{"n": row["n"], "hasImage": "image_url" in json.dumps(row["body"]),
                  "messages": len(row["body"].get("messages") or [])} for row in rows],
    }


def case_c_downgrade(tmp: Path, capability) -> dict:
    """The same mid-turn read, with the capability withheld or undeclared."""
    workspace = tmp / f"c-workspace-{capability}"
    workspace.mkdir(parents=True)
    png = util.encode_plate({(0, 0), (1, 1), (2, 3), (0, 2), (1, 3)})
    (workspace / "late.png").write_bytes(png)
    turns = [
        {"toolCalls": [{"name": "fs_read", "arguments": {"path": "late.png"}}]},
        {"text": "I cannot see it", "finishReason": "stop"},
    ]
    out = run_turn(f"smoke-c-{capability}", workspace, tmp / f"c-root-{capability}", turns,
                   "smoke: read the picture", {"imageInput": capability})
    text = json.dumps([row["body"] for row in out["rows"]], ensure_ascii=False)
    marker = text.find("[image not sent")
    return {
        "capability": capability,
        "exitCode": out["run"]["exitCode"],
        "requestCount": len(out["rows"]),
        "imageRequests": [row["n"] for row in out["rows"] if "image_url" in json.dumps(row["body"])],
        "placeholder": text[marker:marker + 260] if marker >= 0 else "",
        "carriesPath": "late.png" in text,
    }


def case_b_web_fetch(tmp: Path) -> dict:
    workspace = tmp / "b-workspace"
    workspace.mkdir(parents=True)
    url = "https://www.rfc-editor.org/rfc/rfc9112.txt"
    try:
        turns = [
            {"toolCalls": [{"name": "web_fetch",
                            "arguments": {"url": url}}]},
            {"text": "page read", "finishReason": "stop"},
        ]
        out = run_turn("smoke-b", workspace, tmp / "b-root", turns,
                       "smoke: read the spec page", None)
    finally:
        pass
    text = json.dumps([row["body"] for row in out["rows"]], ensure_ascii=False)
    return {
        "exitCode": out["run"]["exitCode"],
        "requestCount": len(out["rows"]),
        "pageTextReachedModel": "8000 octets" in text,
        "webFetchCalled": "web_fetch" in text,
        "toolResultSnippet": text[text.find("8000 octets") - 700:text.find("8000 octets") + 200]
        if "8000 octets" in text else "",
        "stdoutTail": (out["run"]["stdout"] or "")[-1200:],
        "stderrTail": (out["run"]["stderr"] or "")[-900:],
    }


def main() -> int:
    tmp = FX3 / ".tmp" / "smoke"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    identity = util.identity()
    report = {"harness": identity["harnessBinary"],
              "harnessSha256": identity["harnessSha256"],
              "harnessPresent": identity["present"]}
    report["A_midturn_image"] = case_a_image_midturn(tmp)
    report["B_web_fetch_local"] = case_b_web_fetch(tmp)
    report["C_declared_false"] = case_c_downgrade(tmp, False)
    report["D_declared_unknown"] = case_c_downgrade(tmp, "unknown")
    util.write_json(FX3 / "evidence" / "smoke.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=1)[:6000])
    ok = (report["A_midturn_image"]["exitCode"] in (0, 1)
          and report["A_midturn_image"]["imageRequests"]
          and report["B_web_fetch_local"]["pageTextReachedModel"])
    print("SMOKE:", "ok" if ok else "NOT-OK")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
