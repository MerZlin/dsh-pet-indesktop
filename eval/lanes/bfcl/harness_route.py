"""route (b): the fat-fish harness answers BFCL entries, and BFCL's checkers grade it.

What makes this route (b) rather than route (a)
-----------------------------------------------
Route (a) hands the question to `bfcl generate`, which owns the whole turn. Here the turn is
`pet-harness run`: the harness receives a task, calls a model through its own provider path,
writes files with its own tools, and produces an answer plus a usage/terminal record. The
harness is the thing under test; BFCL supplies the questions and the judgement.

Mode is stated, never implied
-----------------------------
This adapter runs the **prompting** route: the task text carries BFCL's function documents and
the question, and the model is asked to answer with a Python-style call list. The harness offers
its production tools, not the BFCL functions as native tools — the current kernel has no
interface for injecting a caller's function schema (`--test-tools` adds only `test.sleep`). So
any number produced here is a *prompting-mode harness profile*; calling it function-calling
would misdescribe both the harness and BFCL's own prompt/FC split.

Why the answer cannot be a fixture
----------------------------------
The answer text comes out of the harness's summary (`answer`) and, before that, out of the
scripted provider's turn. Change the scripted turn and the harness's answer changes, so BFCL's
verdict changes — which is exactly what `test_bench_harness_route.py` asserts. The adapter never
contains an expected call, and it refuses to write a result row when the turn did not verify.

What a usable turn must show
----------------------------
`exitCode == 0`, a verified terminal state, at least one model call, complete usage, and an
answer that parses. Anything else raises, and the caller writes no result — a failed harness is
not a wrong answer, and scoring it as one would launder an infrastructure failure into a model
score.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL_ROOT = HERE.parents[1]
REPO_ROOT = HERE.parents[2]
for entry in (REPO_ROOT, EVAL_ROOT / "lanes" / "fx4" / "runners"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from eval import pool  # noqa: E402  (after the root is importable)

#: The mode this adapter runs. Not FC: the harness's own tools are offered, BFCL's functions are
#: described in the prompt.
MODE = "prompting"

#: Where the harness is asked to leave its answer, so the turn's verifier can read it.
ANSWER_FILE = "answer.txt"

#: Default binary: the re-downloaded build the BFCL cells were recorded against. A different
#: artifact from the release gates' slot, so it stays this lane's own default -- but the
#: archive it sits in is derived, not spelled: the literal described one machine's checkout.
DEFAULT_BINARY = (pool.ARCHIVE_ROOT / "current-harness-target-v2" / "debug"
                  / "pet-harness.exe").as_posix()

#: Terminal states that mean "a verified answer exists".
VERIFIED_STATES = ("delivered_verified", "completed", "verified")


class RouteBError(RuntimeError):
    """The turn cannot be used as a BFCL answer. Never a verdict about the model."""


def entry_prompt(category: str, entry: dict) -> str:
    """BFCL's prompting task text: function documents, the user turns, and the answer shape."""
    functions = entry.get("function") or []
    question = entry.get("question")
    turns = question if isinstance(question, list) else [question]
    lines = [
        "You are completing a function-calling task. Available functions are given as JSON",
        "schemas below. Read the user's request and answer with the function calls it needs.",
        "",
        "Available functions:",
        json.dumps(functions, ensure_ascii=False, indent=1),
        "",
        "Conversation:",
    ]
    for index, turn in enumerate(turns, start=1):
        lines.append(f"  turn {index}: {turn}")
    lines += [
        "",
        "Answer format: exactly one Python-style list of call expressions, for example",
        "  [func_a(x=1, y='two')]",
        "Use only the functions above, use their exact names and argument names, and put",
        "nothing else in the reply. Write that list to " + ANSWER_FILE + " with your file",
        "tool and then reply with the same list.",
    ]
    return "\n".join(lines)


def scripted_turns(answer_text: str) -> list:
    """The provider's canned turn: write the answer with the harness's fs tool, then say it.

    Two turns rather than one so the harness really executes a tool call — the alternative
    (answering in one message) would leave `toolExecutions: 0` and would not exercise the
    harness's tool path at all.
    """
    return [
        {"toolCalls": [{"name": "fs.write",
                        "arguments": {"path": ANSWER_FILE, "content": answer_text}}],
         "finishReason": "tool_calls"},
        {"text": answer_text, "finishReason": "stop"},
    ]


def answer_to_result(answer: str) -> str:
    """The BFCL `result` string: one call list, taken from the harness's answer.

    Route (a)'s result files hold the model's raw text in this same field, and BFCL's own
    decoder parses it. Keeping the same shape is what makes the two routes comparable; the only
    transformation here is removing a markdown fence or surrounding prose, and refusing text
    that has no balanced bracket group at all.
    """
    if not isinstance(answer, str) or not answer.strip():
        raise RouteBError("the harness produced no answer text")
    text = answer.strip()
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()
    start = text.find("[")
    if start < 0:
        raise RouteBError(f"no call list in the answer: {text[:120]!r}")
    depth, end = 0, -1
    for index in range(start, len(text)):
        if text[index] == "[":
            depth += 1
        elif text[index] == "]":
            depth -= 1
            if depth == 0:
                end = index
                break
    if end < 0:
        raise RouteBError(f"unbalanced call list in the answer: {text[:120]!r}")
    return text[start:end + 1]


def usage_from_summary(summary: dict) -> dict:
    """`{input, output, cached}` summed from the harness's own per-request usage records."""
    prompt = completion = cached = 0
    for row in summary.get("requestUsage") or []:
        usage = row.get("usage") or row.get("tokens") or {}
        prompt += int(usage.get("promptTokens") or usage.get("inputTokens") or 0)
        completion += int(usage.get("completionTokens") or usage.get("outputTokens") or 0)
        cache = row.get("cache") or {}
        cached += int(cache.get("cachedInputTokens") or 0)
    return {"input": prompt, "output": completion, "cached": cached}


def validate_turn(summary: dict, returncode: int) -> dict:
    """The facts a usable turn must show. Raises `RouteBError` naming the first failure.

    Split out from `run_entry` so the rule can be tested against synthetic summaries: the
    distinction it enforces — a failed turn is not a wrong answer — is the whole point, and it
    should not need a subprocess to check.
    """
    facts = {
        "exitCode": returncode,
        "turnId": summary.get("turnId"),
        "terminalState": summary.get("terminalState"),
        "verificationStatus": summary.get("verificationStatus"),
        "modelCalls": summary.get("modelCalls"),
        "toolExecutions": summary.get("toolExecutions"),
        "usageComplete": summary.get("usageComplete"),
        "reasonCodes": [code.get("code") for code in summary.get("reasonCodes") or []],
    }
    if returncode != 0:
        raise RouteBError(f"the harness exited {returncode} ({facts['terminalState']}, "
                          f"{facts['reasonCodes']}); a non-zero exit is not an answer")
    if facts["terminalState"] not in VERIFIED_STATES:
        raise RouteBError(f"the turn ended {facts['terminalState']!r} with verification "
                          f"{facts['verificationStatus']!r}; an unverified turn is not an answer")
    if not facts["modelCalls"]:
        raise RouteBError("the turn recorded no model call")
    if facts["usageComplete"] is not True:
        raise RouteBError("the turn's usage record is incomplete")
    return facts


def run_entry(binary: str, category: str, entry: dict, out_dir: Path, *,
              scripted_answer: str | None = None, model: str = "pet-harness-bfcl-scripted",
              max_requests: int = 6, wall_clock_ms: int = 180000,
              real_provider: bool = False) -> dict:
    """One harness turn for one BFCL entry; returns the result row and its provenance.

    Raises `RouteBError` when the turn is not a usable answer (non-zero exit, unverified
    terminal state, no model call, incomplete usage, unparsable answer).
    """
    from tap_endpoint import TapEndpoint  # the lane's proven loopback endpoint

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prompt = entry_prompt(category, entry)
    task_path = out_dir / "task.json"
    task_path.write_text(json.dumps({
        "text": prompt,
        "sessionId": f"session:bfcl-{entry['id']}".replace("/", "-"),
        "branchId": "branch:main",
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    verifier = HERE / "verify_answer.py"
    verify_spec = out_dir / "verify-spec.json"
    verify_spec.write_text(json.dumps({
        "command": [sys.executable, str(verifier), ANSWER_FILE],
        "cwd": str(out_dir / "workspace"),
        "expectExitCode": 0,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    workspace = out_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    store = out_dir / "store"
    store.mkdir(parents=True, exist_ok=True)

    # Two modes, and the record says which one ran:
    #   scripted — a local loopback answers, 0 provider calls, used for the offline integration;
    #   real     — the harness talks to the endpoint named by OPENAI_BASE_URL, spending money,
    #              used only under the approved paid pair.
    tap = None
    if real_provider:
        # In real mode the model id must be the provider's own: a scripted placeholder is rejected
        # by the endpoint (HTTP 403 MODEL_UNSUPPORTED) and one wasted attempt is one wasted request
        # against a declared ceiling. The caller states it; the scripted default never leaks here.
        if model == "pet-harness-bfcl-scripted":
            raise RouteBError("real_provider needs the real model id; the scripted placeholder "
                              "would be sent to the endpoint and rejected")
        base_url = os.environ.get("OPENAI_BASE_URL")
        if not base_url:
            raise RouteBError("real_provider needs OPENAI_BASE_URL in this process's environment "
                              "(set it to the public host; the key stays in the child)")
        api_key_env = "OPENAI_API_KEY"
        wire = None
    else:
        if scripted_answer is None:
            raise RouteBError("scripted mode needs scripted_answer")
        tap = TapEndpoint(scripted_turns(scripted_answer), model=model,
                          wire_path=out_dir / "wire.jsonl", repeat_last=True)
        tap.start()
        base_url = tap.base_url
        api_key_env = "BFCL_HARNESS_KEY"
        wire = str(out_dir / "wire.jsonl")
    env = dict(os.environ)
    env.setdefault(api_key_env, "local-tap-placeholder-not-a-credential")
    started = time.monotonic()
    argv = [binary, "run", "--root", str(store), "--workspace", str(workspace),
            "--profile", "profile:bfcl-route-b",
            "--provider", "openai", "--model", model, "--base-url", base_url,
            "--api-key-env", api_key_env,
            "--context-window", "131072", "--max-output-tokens", "8192",
            "--capabilities", '{"imageInput": false, "toolCalling": true}',
            "--task", str(task_path),
            "--max-requests", str(max_requests), "--max-tokens", "32768",
            "--max-wall-clock-ms", str(wall_clock_ms),
            "--verification", str(verify_spec), "--approval", "allow"]
    try:
        process = subprocess.run(argv, capture_output=True, text=True, env=env,
                                 timeout=wall_clock_ms / 1000 + 60)
    finally:
        if tap is not None:
            tap.stop()
    latency = round(time.monotonic() - started, 3)
    (out_dir / "harness-stdout.json").write_text(process.stdout or "", encoding="utf-8")
    (out_dir / "harness-stderr.txt").write_text(process.stderr or "", encoding="utf-8")

    try:
        summary = json.loads(process.stdout or "{}")
    except ValueError:
        raise RouteBError(f"the harness printed no JSON summary (exit {process.returncode}); "
                          "stderr tail: " + (process.stderr or "")[-300:]) from None
    facts = validate_turn(summary, process.returncode) | {
        "store": str(store), "mode": MODE, "provider": "real" if real_provider else "scripted",
        "wire": wire, "baseUrlHost": base_url.split("//")[-1].split("/")[0]}

    result_text = answer_to_result(summary.get("answer") or "")
    tokens = usage_from_summary(summary)
    return {"id": entry["id"], "result": result_text,
            "input_token_count": tokens["input"], "output_token_count": tokens["output"],
            "latency": latency,
            "provenance": facts | {"cachedTokens": tokens["cached"],
                                   "taskText": str(task_path),
                                   "verifiedFile": str(workspace / ANSWER_FILE)}}


def write_result_file(project_root: Path, registry_name: str, category: str,
                      general_category: str, rows: list) -> Path:
    """Write the rows where `bfcl evaluate` looks for them, in its JSONL shape."""
    directory = Path(project_root) / "result" / registry_name / general_category
    if general_category == "agentic":
        directory = directory / "memory" / "kv"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"BFCL_v4_{category}_result.json"
    existing = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                existing[json.loads(line)["id"]] = json.loads(line)
    for row in rows:
        existing[row["id"]] = row
    path.write_text("\n".join(json.dumps(existing[key], ensure_ascii=False)
                              for key in sorted(existing)) + "\n", encoding="utf-8")
    return path


def _resolved_binary(value: str) -> str:
    """The build to spawn: `--binary`, or `PET_HARNESS_BIN`, or this lane's own default.

    `eval/harness_identity.py` is the one implementation; this lane's default is a
    different artifact from the release gates', so it passes its own slot.
    """
    root = HERE.parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from eval import harness_identity  # noqa: E402  (after the root is importable)

    return str(harness_identity.binary_path(value, default=Path(DEFAULT_BINARY)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="route (b): run BFCL entries through pet-harness")
    parser.add_argument("--binary", default=DEFAULT_BINARY)
    parser.add_argument("--entry", required=True, help="BFCL entry id, e.g. simple_python_0")
    parser.add_argument("--category", required=True)
    parser.add_argument("--scripted-answer", required=True,
                        help="the text the scripted provider answers with (the model stand-in)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    args.binary = _resolved_binary(args.binary)
    data = json.loads((HERE / ".." / ".." / ".." / ".venvs-bfcl-data.json").read_text(
        encoding="utf-8")) if False else None
    try:
        from bfcl_eval.utils import load_dataset_entry
        entry = next(item for item in load_dataset_entry(args.category)
                     if item["id"] == args.entry)
        row = run_entry(args.binary, args.category, entry, Path(args.out),
                        scripted_answer=args.scripted_answer)
    except (RouteBError, StopIteration, Exception) as error:  # noqa: BLE001
        print(f"route-b: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(row, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
