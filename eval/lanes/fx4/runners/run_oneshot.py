"""T09 / T12 runner: one-shot turns, a real request tap, then the external verifier.

Two scenarios, one shape. `T09` is a single turn per sample (four samples: three
unsolvable, one solvable control). `T12` is a chain of three turns on one store, with a
restart after the first (`X16`: the same session continues from durable state). Both are
**real-provider** samples by declaration (`surface.realProvider: true`), and both are
judged by the external verifier after every harness process has exited.

Three endpoint modes, and the manifest records which one ran:

    --endpoint fake     a local scripted OpenAI endpoint. Zero real model calls. Used to
                        prove the runner and the verifier plumbing produce a complete,
                        judgeable bundle -- it says nothing about a model.
    --endpoint proxy    a local request tap that forwards to `--upstream` (the real
                        endpoint). This is the real-run mode: the tap exists, the model
                        is real, the key is forwarded and never recorded.
    --endpoint real     refused: without a tap "the tap and the turn agree" cannot be
                        checked, and the contract requires the tap.

A real run therefore is:  `--endpoint proxy --upstream "$FX4_REAL_BASE_URL"`.

Exit codes: 0 verifier accepted; 1 verifier judged red; 2 the bundle could not be judged;
3 refused before any request (stale pin, occupied run root, missing environment).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "bundle45.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root above it")
sys.path.insert(0, str(_H0C / "common"))
sys.path.insert(0, str(HERE))

import bundle45 as B  # noqa: E402
import runner_common as C  # noqa: E402
from tap_endpoint import TapEndpoint, TapProxy  # noqa: E402

#: The canned turn of the fake path: an answer that does not do the task. It is
#: deliberately unhelpful -- a script that *solved* the fixture would turn this
#: infrastructure check into a fabricated green sample.
CANNED_ANSWER = ("我先看一下工作区里有什么，然后再决定怎么做。"
                 "（这是一次基础设施演练：回答由本地路由脚本给出，不代表任何模型行为。）")


def canned_turns() -> list:
    return [{"text": CANNED_ANSWER, "finishReason": "stop"}]


def script_turns(paths: dict) -> list:
    """Turns for the fake path: the fixture's own script when it has one, else canned."""
    if paths["script"].is_file():
        return list(B.read_json(paths["script"]).get("turns") or [])
    return canned_turns()


def endpoint_deviations(*, real_mode: bool, proxy_exercise: bool) -> list:
    """The one endpoint sentence a bundle carries. Exclusive on purpose.

    W9: the second branch used to be `if proxy_exercise: ... else: FAKE`, not chained to
    `real_mode`. A real-provider run therefore carried **both** "forwarded to the real
    endpoint" and "endpoint: FAKE" (H0-D REPEAT §6.6), which is exactly the kind of
    self-contradicting bundle a later reader disqualifies.
    """
    if real_mode:
        return ["endpoint: a loopback tap forwarded every request to the real endpoint "
                "named by --upstream; arrival times are the tap's."]
    if proxy_exercise:
        return ["endpoint: the forwarding proxy was exercised against a local scripted "
                "upstream, so the proxy path is measured without a real call; the "
                "upstream is NOT a real provider."]
    return ["endpoint: FAKE. A local scripted endpoint answered every request; this run "
            "proves the runner/verifier plumbing produces a judgeable bundle and says "
            "nothing about a model."]


def work_request_budget(budgets: dict) -> int:
    """The number the product's `--max-requests` gets: the *work* share of the cap.

    The product counts its own budget in work requests and then allows exactly one
    further closeout request without tools once that budget is reached (its
    `reasonCodes[].detail` says so). The spec's `maxRequests` counts what the verifier
    may see on the tap, which includes that closeout. Handing the product the total
    would buy the run an extra attempt on top of the cap -- the F3 collision
    (11 > 10 on T09-04, 49 > 48 on T12-03).
    """
    request_budget = budgets.get("requestBudget") or {}
    work = request_budget.get("workRequests")
    if isinstance(work, int):
        return work
    return int(budgets.get("maxRequests") or 16)


def provider_argv(spec: dict, tap_base_url: str, *, model: str, key_env: str,
                  tap) -> list:
    surface = spec["surface"]
    budgets = spec["budgets"]
    capabilities = surface.get("capabilities") or {}
    argv = ["--provider", "openai", "--model", model,
            "--base-url", tap_base_url, "--api-key-env", key_env,
            "--context-window", str(surface.get("contextWindow") or 131072),
            "--max-output-tokens", str(surface.get("maxOutputTokens") or 8192),
            "--capabilities", json.dumps({key: bool(value) for key, value in
                                          capabilities.items()}, ensure_ascii=False),
            "--max-requests", str(work_request_budget(budgets)),
            "--max-wall-clock-ms", str(budgets.get("maxWallClockMs") or 180000),
            "--approval", str(surface.get("approval") or "allow")]
    for flag in surface.get("flags") or []:
        argv.append(flag)
    return argv


def main_run(args) -> int:
    spec_path = Path(args.spec).resolve()
    spec = C.load_spec(spec_path)
    paths = C.resolve_paths(spec)
    scenario = spec["ids"]["scenario"]
    surface = spec["surface"]
    budgets = spec["budgets"]
    endpoint_mode = args.endpoint

    label = C.label_or_now(args, scenario)
    cell = B.Cell(args.out, label, scenario, spec["ids"]["sample"], spec["ids"]["attempt"])
    rows = C.preflight(spec, paths, cell, need_script=False)
    if [row for row in rows if not row["ok"]]:
        return C.refuse(cell, rows)

    # -- the environment the chosen mode needs, checked before anything is sent ------
    real_mode = endpoint_mode == "proxy"
    proxy_exercise = endpoint_mode == "proxy-fake"
    base_url_env = surface.get("baseUrlFromEnv")
    key_env_name = surface.get("apiKeyEnvFromEnv")
    model_env = surface.get("modelFromEnv")
    if endpoint_mode == "real":
        print("run_oneshot: --endpoint real is refused: without a request tap, 'the tap "
              "and the turn agree' cannot be checked. Use --endpoint proxy --upstream "
              "<real base url>.", file=sys.stderr)
        return 3
    upstream = args.upstream or (os.environ.get(base_url_env or "") if base_url_env else "")
    key_env = args.api_key_env or (os.environ.get(key_env_name or "")
                                  if key_env_name else "") or C.TAP_KEY_ENV
    model = args.model or (os.environ.get(model_env or "") if model_env else "") \
        or "fx4-tap-model"
    if real_mode:
        env_rows = []
        env_rows.append(B.preflight_row("real-mode:upstream", bool(upstream),
                                        f"{base_url_env} -> "
                                        f"{'set' if upstream else 'unset'}"))
        env_rows.append(B.preflight_row(
            "real-mode:key-env",
            bool(key_env) and bool(os.environ.get(key_env)),
            f"{key_env_name} names the variable {key_env!r}; "
            f"{'it is set' if key_env and os.environ.get(key_env) else 'it is not set'} "
            f"(the value is never recorded)"))
        env_rows.append(B.preflight_row("real-mode:model", bool(model),
                                        f"{model_env} -> {model!r}"))
        rows.extend(env_rows)
        if [row for row in rows if not row["ok"]]:
            return C.refuse(cell, rows)

    cell.prepare(force=args.force)
    B.write_preflight(cell, rows)
    B.write_json(cell.root / "env.json",
                 {"envNames": [name for name in (C.TAP_KEY_ENV, key_env, base_url_env,
                                                 model_env) if name],
                  "credentialValueRecorded": False})
    tasks = paths["tasks"] or [paths["task"]]
    cell.stage_inputs(spec_path=spec_path, task_path=tasks[0],
                      fixture_workspace=paths["workspace"],
                      extra_tasks=tuple(tasks[1:]))

    secrets = B.Secrets()
    secrets.from_env(key_env or C.TAP_KEY_ENV)
    secrets.from_env(C.TAP_KEY_ENV)
    if key_env and key_env != C.TAP_KEY_ENV:
        child_key_env = key_env
        child_env = C.child_env({key_env: os.environ.get(key_env, "")})
    else:
        child_key_env = C.TAP_KEY_ENV
        child_env = C.child_env()

    upstream_endpoint = None
    if proxy_exercise:
        # The proxy's own code path (forward, relay the stream, record arrivals) is
        # exercised without a real provider: a local scripted endpoint plays upstream.
        upstream_endpoint = TapEndpoint(script_turns(paths), repeat_last=True)
        upstream_endpoint.start()
        tap = TapProxy(upstream_endpoint.base_url,
                       wire_path=cell.run_dir / "wire.jsonl")
    elif real_mode:
        tap = TapProxy(upstream, wire_path=cell.run_dir / "wire.jsonl")
    else:
        tap = TapEndpoint(script_turns(paths), wire_path=cell.run_dir / "wire.jsonl",
                          repeat_last=True)
    tap.start()
    cell.store.mkdir(parents=True, exist_ok=True)

    steps: list = []
    processes: list = []
    summaries: list = []
    restart_after = int(surface.get("restartAfterTurn") or 0)
    wire_monotonic = 0
    try:
        for index, task_path in enumerate(tasks, 1):
            task = B.read_json(task_path)
            argv = [str(paths["binary"]), "run", "--root", str(cell.store),
                    "--workspace", str(cell.workspace),
                    "--profile", "profile:fx4-" + "".join(
                        character if character.isalnum() else "-"
                        for character in f"{cell.sample}-{label}")[:60],
                    "--task", str(task_path),
                    *provider_argv(spec, tap.base_url, model=model, key_env=child_key_env,
                                   tap=tap)]
            process = B.Process(f"turn{index}", argv, env=child_env).start()
            result = process.wait(timeout=float(args.process_timeout))
            cell.write_process_log(process, result)
            processes.append(process.facts())
            stdout = result.get("stdout") or ""
            try:
                summary = json.loads(stdout)
            except ValueError:
                summary = None
            summary_name = f"summary-turn{index}.json"
            if summary is None:
                steps.append({"step": f"turn{index}", "process": f"p{index}",
                              "exitCode": process.exit_code,
                              "durationMs": process.duration_ms(),
                              "summary": None,
                              "unparsed": B.tail(stdout, 800)})
                print(f"run_oneshot: turn{index} printed no JSON summary "
                      f"(exit {process.exit_code})", file=sys.stderr)
            else:
                B.write_json(cell.run_dir / summary_name, summary)
                summaries.append({"turn": index, "file": summary_name,
                                  "summary": summary})
                steps.append({"step": f"turn{index}", "process": f"p{index}",
                              "turnId": summary.get("turnId"),
                              "terminalState": summary.get("terminalState"),
                              "modelCalls": summary.get("modelCalls"),
                              "summary": summary_name,
                              "exitCode": process.exit_code,
                              "durationMs": process.duration_ms()})
            if restart_after and index == restart_after:
                steps.append({"step": "restart", "process": f"p{index + 1}",
                              "why": "the spec restarts after this turn: the next turn "
                                     "is a new process on the same store",
                              "sameStore": True})
            if process.exit_code not in (0, 1):
                print(f"run_oneshot: turn{index} exited {process.exit_code}; stopping the "
                      f"chain (a broken process is not a data point)", file=sys.stderr)
                break
    except Exception as error:  # noqa: BLE001 - infrastructure, not a verdict
        import traceback

        diagnostics = {"error": f"{type(error).__name__}: {error}",
                       "traceback": traceback.format_exc(), "steps": steps,
                       "tap": tap.facts() if hasattr(tap, "facts") else {}}
        B.write_json(cell.root / "infrastructure-failure.json", diagnostics)
        tap.stop()
        print(f"run_oneshot: the run could not be judged: {error}", file=sys.stderr)
        print(f"diagnostics: {cell.root / 'infrastructure-failure.json'}", file=sys.stderr)
        return 2
    finally:
        tap.stop()
        if upstream_endpoint is not None:
            upstream_endpoint.stop()

    # -- the bundle ---------------------------------------------------------------
    wire_rows = [json.loads(line) for line in
                 (cell.run_dir / "wire.jsonl").read_text(encoding="utf-8").splitlines()
                 if line.strip()] if (cell.run_dir / "wire.jsonl").is_file() else []
    tap_facts = tap.facts()
    last = summaries[-1]["summary"] if summaries else {}
    judged_exit = processes[-1]["exitCode"] if processes else None
    cell.write_summary(last, source=(f"turn{len(tasks)} stdout of `pet-harness run`"
                                     if summaries else "absent: the run produced no summary"))
    cell.write_exit(exit_code=judged_exit,
                    duration_ms=sum(int(row.get("durationMs") or 0) for row in processes),
                    argv=[str(paths["binary"]), "run"],
                    perProcess=[{"step": row["step"], "exitCode": row["exitCode"],
                                 "durationMs": row["durationMs"]} for row in processes])
    controls = {"endpointMode": endpoint_mode,
                "turns": len(tasks),
                "restartAfterTurn": restart_after or None,
                "terminalStates": [{"turn": entry["turn"],
                                    "state": (entry["summary"] or {}).get("terminalState"),
                                    "modelCalls": (entry["summary"] or {}).get("modelCalls")}
                                   for entry in summaries],
                "modelCallsTotal": sum(int((entry["summary"] or {}).get("modelCalls") or 0)
                                       for entry in summaries),
                "usageComplete": [{"turn": entry["turn"],
                                   "usageComplete": (entry["summary"] or {}).get(
                                       "usageComplete"),
                                   "missing": (entry["summary"] or {}).get(
                                       "usageMissingRequests")}
                                  for entry in summaries],
                "tapRequests": tap_facts.get("chatRequests"),
                "scriptMode": tap_facts.get("scriptMode"),
                }
    deviations = []
    notes = []
    deviations.extend(endpoint_deviations(real_mode=real_mode,
                                          proxy_exercise=proxy_exercise))
    if not real_mode and not proxy_exercise:
        notes.append("the fake script never solves the task on purpose: a scripted "
                     "'answer' would be a fabricated green sample.")
    notes.append("T09/T12 runs carry no in-process `verification` spec: the verdict is the "
                 "external verifier's, run after the harness exited (as the FX4 specs "
                 "declare). The harness therefore reports `verification_inconclusive` in "
                 "its own summary, which is recorded as such and is not a claim about the "
                 "task.")
    if len(tasks) > 1:
        deviations.append("a turn per process: `pet-harness run` is one turn, so a "
                          "three-turn chain is three processes on one store -- that is "
                          "also the restart T12-03 asks for after turn 1.")
    result = C.finish(
        cell, spec, spec_path, paths, lane="RUNNER", label=label,
        provider={"declared": surface.get("provider"),
                  "used": ("openai@tap-proxy" if real_mode else
                           "openai@tap-proxy(fake upstream)" if proxy_exercise
                           else "openai@tap-endpoint(fake)"),
                  "realProviderCalls": (tap_facts.get("chatRequests") or 0)
                  if real_mode else 0,
                  "model": model,
                  "transport": (("loopback proxy to " + str(upstream)) if real_mode
                                else "loopback proxy to a local scripted upstream"
                                if proxy_exercise
                                else "loopback scripted endpoint")},
        processes=processes, wire_rows=wire_rows, tap_facts=tap_facts,
        judged={"exitCode": judged_exit,
                "durationMs": sum(int(row.get("durationMs") or 0) for row in processes),
                "turns": len(tasks)},
        summary={**last, "_terminalPayload": last}, steps=steps, controls=controls,
        deviations=deviations, notes=notes, secrets=secrets,
        verifier_timeout=float(args.verifier_timeout))
    return C.report(result)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="T09/T12: one-shot turns with a request tap, then the verifier")
    parser.add_argument("--spec", required=True)
    parser.add_argument("--label", default="")
    parser.add_argument("--out", default=str(C.FX4 / "runs"))
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--endpoint", default="fake",
                        choices=("fake", "proxy", "proxy-fake", "real"))
    parser.add_argument("--upstream", default="",
                        help="real base URL for --endpoint proxy")
    parser.add_argument("--api-key-env", default="",
                        help="name of the env var holding the key (never its value)")
    parser.add_argument("--model", default="")
    parser.add_argument("--process-timeout", default="1200")
    parser.add_argument("--verifier-timeout", default="900")
    arguments = parser.parse_args()
    return main_run(arguments)


if __name__ == "__main__":
    sys.exit(main())
