"""One arm of a paired comparison, run by *this* repo's system, transcribed honestly.

`eval/paired.py` can start a system, hold it to an attempt ceiling and grade it with an
external verifier, but it cannot know what a system's own evidence looks like. This driver
is that missing half for the system in this repository: it starts `pet-harness` against a
loopback endpoint it owns, and writes the two files `paired.py` reads.

    <artifact>/attempts.jsonl   one JSON object per HTTP attempt, in arrival order
    <artifact>/usage.json       {"requests", "inputTokens", "outputTokens"}, or unknown

It also writes, so that a reader can audit the transcription without rerunning anything:

    <artifact>/summary.json     the harness' own stdout summary, verbatim
    <artifact>/answer.txt       the answer the harness reported (what a verifier grades)
    <artifact>/run.json         argv, exit code, budget actually handed over, tap facts
    <artifact>/wire.jsonl       the tap's own row per exchange (status/usage, no headers)

Four decisions, and why each one is the honest one
--------------------------------------------------
1. **The attempt count comes from the tap, not from the product's summary.** `pet-harness`
   reports `modelCalls`, and a system grading its own spend is exactly the claim a ceiling
   check must not trust. Every attempt line here is an arrival the loopback endpoint
   actually saw, so the line count is evidence rather than testimony.

2. **A scripted endpoint metered nothing.** When the profile's `endpointMode` is
   `scripted`, the token counts on the wire are script constants. They are not written into
   `inputTokens`/`outputTokens`: those stay `null` and `usage.json` says why. `requests`
   *is* recorded in both modes — the endpoint really was called that many times.

3. **A partial sum is not a total.** A proxied run whose responses did not all carry a
   usage object records `null` and names how many attempts were missing, because a sum over
   the ones that answered is a floor that would be read as a measurement. The floor is kept
   under `partial` with its coverage, so the information is not lost either.

4. **A launch that never happened writes no ledger.** If `pet-harness` could not be started,
   `attempts.jsonl` is not created at all: `paired.classify` reads "no attempts file" as
   `infra`, which is the truth, whereas an empty file would read as "zero attempts" — a
   number that looks measured and says the run was free.

The other arm of the comparison is `dim`, which lives in another repository and has no
driver here. `manifest.example.json` beside this file leaves it as a documented
placeholder: a stub that "ran" would produce a comparison-shaped number about nothing.

Exit code means "did the driver do its job" (0 yes, 3 refused / could not run), never "did
the system answer": that is the external verifier's call in `paired.py`.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL_ROOT = HERE.parent.parent
REPO_ROOT = EVAL_ROOT.parent
RUNNERS = EVAL_ROOT / "lanes" / "fx4" / "runners"
for _entry in (str(REPO_ROOT), str(RUNNERS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

#: The two files `paired.py` reads out of an arm's artefact directory.
ATTEMPTS_FILE = "attempts.jsonl"
USAGE_FILE = "usage.json"

#: Everything else this driver writes, so an audit does not need a rerun.
SUMMARY_FILE = "summary.json"
ANSWER_FILE = "answer.txt"
RUN_FILE = "run.json"
WIRE_FILE = "wire.jsonl"
MODEL_CONFIG_FILE = "model-config.json"

#: How one arm can reach its endpoint. The names are `eval/profile.py`'s own vocabulary.
SCRIPTED = "scripted"
PROXY = "proxy"
MODES = (SCRIPTED, PROXY)

#: The `usage` object's token keys, by wire protocol, in the order they are tried.
#:
#: A provider whose spelling is not here counts as "no usage observed" rather than being
#: guessed at: reading the wrong field would be a number invented by this driver.
TOKEN_KEYS = (
    ("prompt_tokens", "completion_tokens"),          # OpenAI chat/completions
    ("input_tokens", "output_tokens"),               # Anthropic Messages
    ("inputTokens", "outputTokens"),                 # Responses protocol
    ("promptTokenCount", "candidatesTokenCount"),    # Gemini GenerateContent
)

#: What `attempts.jsonl` and `usage.json` count, stated in the files themselves: "requests"
#: is HTTP attempts on the wire, and a logical request that retried spent more than one.
REQUESTS_MEANING = (
    "HTTP attempts observed by the loopback tap; a logical request that retried is counted "
    "once per attempt, so this is the spend a per-request price multiplies"
)

MEASURED_BY = (
    "eval/lanes/paired/run_arm.py through eval/lanes/fx4/runners/tap_endpoint.py: one line "
    "per arrival, not the product's own report"
)

REASON_SCRIPTED = (
    "the endpoint was scripted: the token counts on the wire are script constants, not a "
    "metered response, so this run has no measured token usage"
)

REASON_NO_REQUESTS = (
    "the run made no HTTP request, so no response could carry a usage object"
)

REASON_NO_USAGE = (
    "no response carried a usage object this driver can read (accepted spellings: "
    + ", ".join("/".join(pair) for pair in TOKEN_KEYS) + ")"
)


class DriverError(RuntimeError):
    """The arm cannot be run as declared. Never a verdict about the system."""


# --------------------------------------------------------------------------- facts
def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _iso_ms(epoch) -> str | None:
    """A tap timestamp as UTC ISO-8601; `None` when the row carried no timestamp."""
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(
        timespec="milliseconds")


def _token_pair(usage):
    """`(inputTokens, outputTokens)` from a provider's usage object, or `None`."""
    if not isinstance(usage, dict):
        return None
    for prompt_key, completion_key in TOKEN_KEYS:
        prompt, completion = usage.get(prompt_key), usage.get(completion_key)
        if _is_count(prompt) and _is_count(completion):
            return int(prompt), int(completion)
    return None


def attempt_ledger(chat_rows) -> list:
    """One record per HTTP attempt the tap saw.

    The request body is deliberately not copied: it holds the task and the whole prompt,
    and an attempt ledger is a spend record, not a transcript. Fields the tap did not
    observe (a scripted endpoint reports no status per arrival) are left out rather than
    filled with a default that would read as an observation.
    """
    ledger = []
    for index, row in enumerate(chat_rows, start=1):
        if not isinstance(row, dict):
            continue
        record = {
            "attempt": index,
            "method": row.get("method"),
            "path": row.get("path"),
            "receivedAt": _iso_ms(row.get("receivedAt")),
            "sawAuthorization": bool(row.get("sawAuthorization")),
        }
        if _is_count(row.get("status")):
            record["status"] = int(row["status"])
        if isinstance(row.get("aborted"), bool):
            record["aborted"] = row["aborted"]
        if _token_pair(row.get("usage")) is not None:
            record["usageObserved"] = True
        ledger.append(record)
    return ledger


def usage_document(*, mode: str, chat_rows, models_requests=None) -> dict:
    """What this run spent: measured request count, tokens only when they were measured.

    `null` plus a reason is the answer every time a number is not known. `0` is never
    written for a missing measurement, because 0 sums, averages and reads as free.
    """
    rows = [row for row in chat_rows if isinstance(row, dict)]
    document = {
        "requests": len(rows),
        "inputTokens": None,
        "outputTokens": None,
        "mode": mode,
        "measuredBy": MEASURED_BY,
        "requestsMeaning": REQUESTS_MEANING,
        "modelsRequests": (None if models_requests is None else int(models_requests)),
        "writtenAt": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
        "unknown": None,
    }
    token_fields = ["inputTokens", "outputTokens"]
    if mode != PROXY:
        document["unknown"] = {"fields": token_fields, "reason": REASON_SCRIPTED}
        return document
    if not rows:
        document["unknown"] = {"fields": token_fields, "reason": REASON_NO_REQUESTS}
        return document

    measured = [(row, _token_pair(row.get("usage"))) for row in rows]
    pairs = [pair for _, pair in measured if pair is not None]
    if not pairs:
        document["unknown"] = {"fields": token_fields, "reason": REASON_NO_USAGE}
        return document
    input_tokens = sum(pair[0] for pair in pairs)
    output_tokens = sum(pair[1] for pair in pairs)
    if len(pairs) < len(rows):
        document["partial"] = {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "attemptsWithUsage": len(pairs),
            "attempts": len(rows),
            "note": ("a floor over the attempts that reported usage, not a measurement of "
                     "the run; it is kept here instead of in the fields above on purpose"),
        }
        document["unknown"] = {
            "fields": token_fields,
            "reason": (f"only {len(pairs)} of {len(rows)} HTTP attempts carried a usage "
                       f"object, so any total would be a floor presented as a measurement"),
        }
        return document

    document["inputTokens"] = input_tokens
    document["outputTokens"] = output_tokens
    document["source"] = "upstream-usage-object"
    return document


def write_ledgers(artifact, *, mode: str, chat_rows, harness_started: bool,
                  models_requests=None) -> dict:
    """Write the two files `paired.py` reads, or refuse to write a lie about them.

    `harness_started=False` writes `attempts.jsonl` **not at all** — see decision 4 in the
    module docstring — and writes no `usage.json` either, because there was no run to have
    a usage.
    """
    from eval import core

    artifact = Path(artifact)
    artifact.mkdir(parents=True, exist_ok=True)
    written = {"attempts": None, "usage": None, "why": None}
    if not harness_started:
        written["why"] = ("the harness never started, so there is no attempt to record; "
                          "an absent attempts.jsonl is what paired reads as infra")
        return written

    ledger = attempt_ledger(chat_rows)
    attempts_path = artifact / ATTEMPTS_FILE
    with attempts_path.open("w", encoding="utf-8") as handle:
        for record in ledger:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    written["attempts"] = {"path": str(attempts_path), "lines": len(ledger)}

    usage_path = artifact / USAGE_FILE
    core.write_json(usage_path, usage_document(mode=mode, chat_rows=chat_rows,
                                               models_requests=models_requests))
    written["usage"] = {"path": str(usage_path)}
    return written


# --------------------------------------------------------------------------- endpoint
def _turns_from(path) -> list:
    """A scripted arm's turns: either a bare list or `{"turns": [...]}`."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise DriverError(f"--script {path} is not readable: {error}") from error
    except ValueError as error:
        raise DriverError(f"--script {path} is not JSON: {error}") from error
    turns = raw.get("turns") if isinstance(raw, dict) else raw
    if not isinstance(turns, list) or not turns:
        raise DriverError(
            f"--script {path} declares no turns; a scripted arm with no script answers "
            "nothing, and the run would be a measurement of the fixture")
    for index, turn in enumerate(turns):
        if not isinstance(turn, dict):
            raise DriverError(f"--script {path}: turns[{index}] is not an object")
    return [dict(turn) for turn in turns]


def _harness_binary(value) -> Path:
    if value:
        return Path(value)
    name = "pet-harness.exe" if os.name == "nt" else "pet-harness"
    return REPO_ROOT / "target" / "debug" / name


def _namespaced_id(label: str) -> str:
    """A `profile:` id the harness accepts (`is_namespaced_id`): safe characters only."""
    safe = "".join(char if (char.isalnum() or char in "._~-") else "-" for char in label)
    return ("profile:" + safe.strip("-") or "profile:arm")[:220]


def _budget(ceiling: int, wall_clock_ms: int) -> dict:
    """The arm's clock and the harness' own clock, which is deliberately narrower.

    `paired.py` kills this driver at `wallClockMs`. Handing the harness the same number
    means the harness can be killed mid-answer by the outer deadline while the driver is
    killed with it — and then the ledgers are lost even though the run really happened. The
    narrowed number lets the harness stop itself first; both numbers are recorded.
    """
    margin = max(1000, min(5000, int(wall_clock_ms) // 10))
    return {"armWallClockMs": int(wall_clock_ms),
            "harnessWallClockMs": max(1000, int(wall_clock_ms) - margin),
            "attemptCeiling": int(ceiling)}


# --------------------------------------------------------------------------- launch
def _launch_harness(argv, *, cwd, env, timeout_seconds) -> dict:
    """One process, its exit code and its streams. No text parsing decides what happened."""
    record = {"argv": [str(item) for item in argv], "exitCode": None, "timedOut": False,
              "started": True, "error": None, "seconds": 0.0, "stdout": "", "stderr": ""}
    started = time.time()
    try:
        completed = subprocess.run(argv, cwd=str(cwd), env=env, check=False,
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace",
                                   timeout=max(1.0, float(timeout_seconds)))
        record.update(stdout=completed.stdout, stderr=completed.stderr,
                      exitCode=completed.returncode)
    except subprocess.TimeoutExpired as expired:
        record["timedOut"] = True
        record["error"] = f"stopped at the wall clock ({float(timeout_seconds):g}s)"
        for key in ("stdout", "stderr"):
            value = getattr(expired, key, "") or ""
            record[key] = value if isinstance(value, str) else ""
    except OSError as error:
        record["started"] = False
        record["error"] = f"{record['argv'][0]} could not be started: {error}"
    record["seconds"] = round(time.time() - started, 2)
    return record


def _write_run_record(path, *, mode, args, profile, budget, launch, tap, ledgers, summary) -> None:
    """The audit trail: what was launched, with what budget, and what the tap saw."""
    from eval import core

    facts = None
    facts_of = getattr(tap, "facts", None)
    if callable(facts_of):
        try:
            facts = facts_of()
        except Exception:  # noqa: BLE001 - facts are evidence, not a precondition
            facts = None
    payload = {
        "driver": "eval/lanes/paired/run_arm.py",
        "mode": mode,
        "chain": getattr(args, "chain", None),
        "system": getattr(args, "system", None),
        "repeat": getattr(args, "repeat", None),
        "profile": {
            "path": str(getattr(profile, "path", "") or ""),
            "profileId": getattr(profile, "profile_id", None),
            "provider": getattr(profile, "provider", None),
            "model": getattr(profile, "model", None),
            "endpointMode": mode,
            # The variable's *name* only: the value never enters a record.
            "credentialEnv": getattr(profile, "credential_env", None),
        },
        "budget": budget,
        "argv": launch["argv"],
        "started": launch["started"],
        "exitCode": launch["exitCode"],
        "timedOut": launch["timedOut"],
        "seconds": launch["seconds"],
        "error": launch["error"],
        "summaryRead": summary is not None,
        "tap": facts,
        "ledgers": ledgers,
        "writtenAt": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
    }
    core.write_json(path, payload)


def _write_summary(artifact, launch) -> dict | None:
    """The harness' own summary, verbatim, plus the answer a verifier can grade."""
    from eval import core

    text = (launch.get("stdout") or "").strip()
    if not text:
        return None
    try:
        summary = json.loads(text)
    except ValueError:
        summary = {"_unparsed": text[-4000:]}
    if not isinstance(summary, dict):
        summary = {"_unparsed": text[-4000:]}
    core.write_json(Path(artifact) / SUMMARY_FILE, summary)
    answer = summary.get("answer")
    if isinstance(answer, str):
        (Path(artifact) / ANSWER_FILE).write_text(answer, encoding="utf-8")
    return summary


def _build_argv(*, harness, store, workspace, profile, base_url, key_env, model_config,
                task_path, profile_id, budget, surface) -> list:
    """The one-shot launch. Every budget the chain declared is handed over, none is invented."""
    argv = [
        str(harness), "run",
        "--root", str(store),
        "--workspace", str(workspace),
        "--profile", profile_id,
        "--provider", str(profile.provider),
        "--model", str(profile.model),
        "--base-url", base_url,
        "--api-key-env", key_env,
    ]
    if model_config:
        argv.extend(["--model-config", str(model_config)])
    argv.extend([
        "--task", str(task_path),
        "--max-requests", str(budget["attemptCeiling"]),
        "--max-wall-clock-ms", str(budget["harnessWallClockMs"]),
        "--approval", str(surface.get("approval") or "allow"),
    ])
    argv.extend(str(flag) for flag in (surface.get("flags") or []))
    return argv


# --------------------------------------------------------------------------- one arm
def execute(args, *, tap=None, launch=None) -> dict:
    """Run one arm and write its ledgers. `tap` / `launch` are injected by the unit test."""
    from eval import core
    from eval import profile as profile_module

    launch = launch or _launch_harness
    _require_budget(args)
    artifact = Path(args.artifact)
    work = Path(args.work)
    home = Path(args.home)
    for path in (artifact, work, home):
        path.mkdir(parents=True, exist_ok=True)

    profile = profile_module.load_profile(args.profile)
    mode = str(getattr(profile, "endpoint_mode", "") or "")
    if mode not in MODES:
        raise DriverError(
            f"profile {profile.path} declares endpointMode {mode!r}; this driver knows "
            f"{list(MODES)}")
    if mode == SCRIPTED and not args.script:
        raise DriverError(
            "a scripted arm needs --script: the endpoint answers from that file, and "
            "letting it answer from nothing would measure the fixture")
    model_config = _write_model_config(artifact, profile) if _declares_window(profile) else None
    if model_config is None:
        raise DriverError(
            f"profile {profile.path} declares no contextWindow/maxOutputTokens; the window "
            "is declared, never defaulted, so this driver will not invent one")

    if tap is None:
        if mode == SCRIPTED:
            from tap_endpoint import TapEndpoint

            tap = TapEndpoint(_turns_from(args.script), wire_path=artifact / WIRE_FILE,
                              model=str(profile.model), repeat_last=bool(args.repeat_last))
        else:
            from tap_endpoint import TapProxy

            tap = TapProxy(str(profile.base_url), wire_path=artifact / WIRE_FILE)

    task_path = work / "task.json"
    core.write_json(task_path, {
        "text": str(getattr(args, "task", "") or ""),
        "sessionId": f"session:paired-{(args.chain or 'chain')}",
        "branchId": "branch:main",
    })
    budget = _budget(int(args.attempt_ceiling), int(args.wall_clock_ms))
    profile_id = _namespaced_id("-".join(str(part) for part in (
        getattr(profile, "profile_id", "arm"), args.chain or "", args.system or "",
        f"r{args.repeat}" if getattr(args, "repeat", None) is not None else "")))
    harness = _harness_binary(getattr(args, "harness", None))

    key_env = str(getattr(profile, "credential_env", "") or "PET_PAIRED_KEY")
    env = dict(os.environ)
    if mode == SCRIPTED:
        # The scripted endpoint checks nothing; the variable exists because the `openai`
        # adapter refuses to start without it. Never a credential, and never recorded.
        env[key_env] = "paired-scripted-placeholder-not-a-credential"

    if mode == PROXY and not env.get(key_env):
        raise DriverError(
            f"profile {profile.path} names credentialEnv {key_env!r}, which is not set in "
            "this environment: the tap would relay an unauthenticated request, and a 401 is "
            "a network fact about this shell rather than a measurement of the system")

    base_url = tap.start()
    try:
        argv = _build_argv(
            harness=harness, store=home / "store", workspace=work / "workspace",
            profile=profile, base_url=base_url, key_env=key_env, model_config=model_config,
            task_path=task_path, profile_id=profile_id, budget=budget,
            surface=dict(getattr(profile, "surface", {}) or {}))
        result = launch(argv, cwd=work, env=env,
                        timeout_seconds=budget["harnessWallClockMs"] / 1000.0)
    finally:
        tap.stop()

    summary = _write_summary(artifact, result) if result["started"] else None
    models_rows = getattr(tap, "models_rows", None)
    ledgers = write_ledgers(
        artifact, mode=mode, chat_rows=tap.chat_requests(),
        harness_started=bool(result["started"]),
        models_requests=len(models_rows) if isinstance(models_rows, list) else None)
    _write_run_record(artifact / RUN_FILE, mode=mode, args=args, profile=profile,
                      budget=budget, launch=result, tap=tap, ledgers=ledgers,
                      summary=summary)
    return {"argv": result["argv"], "exitCode": result["exitCode"],
            "started": result["started"], "timedOut": result["timedOut"],
            "mode": mode, "ledgers": ledgers, "summary": summary,
            "modelConfig": str(model_config) if model_config else None}


def _declares_window(profile) -> bool:
    return (getattr(profile, "context_window", None) is not None
            and getattr(profile, "max_output_tokens", None) is not None)


def _write_model_config(artifact, profile):
    """The `--model-config` document the profile implies, written beside the evidence."""
    from eval import core

    document = profile.model_config()
    if not document.get("models"):
        return None
    return core.write_json(Path(artifact) / MODEL_CONFIG_FILE, document)


# --------------------------------------------------------------------------- cli
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_arm",
        description="Run this repository's system as one arm of an eval/paired.py "
                    "comparison and write artifact/attempts.jsonl + artifact/usage.json.")
    parser.add_argument("--task", default="", help="the chain's task text ({task})")
    parser.add_argument("--artifact", required=True, help="where the ledgers go ({artifact})")
    parser.add_argument("--home", required=True, help="this arm's isolated home ({home})")
    parser.add_argument("--work", required=True, help="this arm's working directory ({work})")
    parser.add_argument("--profile", required=True,
                        help="the eval profile: a path or a bare id in eval/profiles/ "
                             "({config} when the manifest names one)")
    parser.add_argument("--script", default=None,
                        help="scripted arms: a JSON list of turns (or {\"turns\": [...]})")
    parser.add_argument("--repeat-last", action="store_true",
                        help="scripted arms: repeat the last turn instead of running dry "
                             "(recorded in run.json; off by default so a short script shows)")
    parser.add_argument("--attempt-ceiling", type=int, default=None,
                        help="the chain's HTTP attempt ceiling ({attemptCeiling})")
    parser.add_argument("--wall-clock-ms", type=int, default=None,
                        help="the chain's wall clock ({wallClockMs})")
    parser.add_argument("--chain", default=None, help="chain id ({chain})")
    parser.add_argument("--system", default=None, help="system name ({system})")
    parser.add_argument("--repeat", type=int, default=None, help="repeat ordinal ({repeat})")
    parser.add_argument("--harness", default=None,
                        help="the pet-harness binary (default target/debug/pet-harness)")
    return parser


def _require_budget(args) -> None:
    for flag, value in (("--attempt-ceiling", args.attempt_ceiling),
                        ("--wall-clock-ms", args.wall_clock_ms)):
        if value is None:
            raise DriverError(f"{flag} is required: an arm with no budget is an unbounded "
                              "spend, and paired.py states both for every chain")
        if int(value) < 1:
            raise DriverError(f"{flag} is {value}; a budget of less than one is not a budget")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = execute(args)
    except DriverError as error:
        print(f"run_arm: {error}", file=sys.stderr)
        return 3
    # The child's own summary goes to our stdout, so `paired.py`'s program.log keeps it.
    if result["summary"] is not None:
        print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    if not result["started"]:
        print("run_arm: the harness never started; no attempt ledger was written",
              file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
