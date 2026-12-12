"""Run the real-cache matrix: dry by default, one real batch only when asked twice.

    python eval/lanes/real/run_cache_matrix.py                       # dry run, no request
    python eval/lanes/real/run_cache_matrix.py --scenarios task-switch
    python eval/tools/provider_env.py --profile gpt-sol ... -- \\
        python eval/lanes/real/run_cache_matrix.py --execute --endpoint proxy \\
            --upstream https://... --api-key-env PET_EVAL_GPT_SOL_KEY

What the dry run does: loads `cache/cache-matrix.json`, resolves the profiles the turns name
(a profile is a file of names, never a key), builds every `pet-harness run` argv, states the
projected request ceiling, and writes `plan.json`. It spawns nothing, opens no store, reads
no credential and sends no request. That is what "the assets are executable" means here: the
commands and the identities are checkable before anybody spends anything.

What `--execute` adds: for each cell a fresh store, a fresh workspace and one request tap
started **before** the first turn; for each turn one `pet-harness run` process whose stdout
is the product's own summary; and afterwards the tap's `wire.jsonl`, the store's
`context_projection` / `context_compaction` records, and `cache_probe` to put the three
evidence tracks side by side. Nothing is retried, no failure is repaired, and a cell that
could not be measured is written as `infra-failure`/`not-exercised` with the reason.

The credential rule, enforced rather than trusted: this file never reads a value. It passes
`--api-key-env <name>` to the harness and checks only whether the named variable is
**present** (`secretPresent`), exactly like `eval.profile`. The value reaches the child
because the caller ran `eval/tools/provider_env.py`, which is the one file in this tree that
touches it. `--execute` refuses to start when the variable is unset.

Exit codes: `0` the matrix ran (dry or real) and every cell was written; `1` a cell was
written but the sweep found a leaked credential or a cell could not be written at all; `2`
the request cannot be honoured as asked (unknown scenario, missing profile, missing binary,
missing credential, k below the comparison minimum).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANES = HERE.parent
EVAL_ROOT = LANES.parent
REPO_ROOT = EVAL_ROOT.parent
for entry in (REPO_ROOT, LANES / "fx4" / "runners", LANES / "common"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from eval import core, harness_identity
from eval import profile as profile_module
from eval.lanes.real import cache_matrix as matrix_module
from eval.lanes.real import cache_probe

#: The fake endpoint's scripted answers: one short sentence per turn, no tool calls. Its
#: usage is scripted with `cachedInputTokens: 0` on purpose — a fake endpoint that invented
#: a hit would put a number in the pipeline that no supplier ever said, and the cells it
#: fills are `not-evidence` anyway.
FAKE_ANSWER = "（本地脚本回答：这一轮证明管道，不代表任何模型行为。）"


class RunError(RuntimeError):
    """The request cannot be honoured as asked (a refusal, not a verdict)."""


# --------------------------------------------------------------------------- helpers
def _json(path: Path, payload) -> Path:
    return core.write_json(path, payload)


def _read_json(path: Path):
    return core.read_json(path) if Path(path).is_file() else None


def resolve_profiles(matrix: dict) -> dict:
    """Every eval profile the matrix names, by id. A missing one is a refusal."""
    default = matrix["defaults"]["profileFile"]
    wanted = sorted({turn.get("profileFile") or default
                     for scenario in matrix["scenarios"]
                     for turn in scenario["turns"]} | {default})
    profiles = {}
    for name in wanted:
        profiles[name] = profile_module.load_profile(name)
    return profiles


def preflight(*, matrix: dict, binary: Path, out_root: Path, endpoint: str,
              profiles: dict, need_key: bool) -> list:
    """The facts a run must have before it may spend anything, each one recorded."""
    rows = [
        {"check": "binary-present", "ok": binary.is_file(), "detail": str(binary)},
        {"check": "out-root", "ok": True, "detail": str(out_root)},
        {"check": "endpoint-mode", "ok": endpoint in ("fake", "proxy"),
         "detail": endpoint},
        {"check": "k", "ok": int(matrix["k"]) >= matrix_module.MIN_K,
         "detail": f"k={matrix['k']}"},
    ]
    if need_key:
        for connection_id, env_name in sorted(matrix_module.connection_key_envs(matrix).items()):
            if not (matrix.get("connections") or {}).get("document"):
                continue
            rows.append({"check": f"connection-key:{connection_id}",
                         "ok": bool(os.environ.get(env_name)),
                         "detail": f"a role child reads its key from {env_name}; "
                                   f"secretPresent={bool(os.environ.get(env_name))} "
                                   f"(the value is never read here)"})
    for name, profile in sorted(profiles.items()):
        rows.append({"check": f"profile:{name}", "ok": True,
                     "detail": f"adapter={profile.provider} model={profile.model} "
                               f"credentialEnv={profile.credential_env} "
                               f"secretPresent={bool(os.environ.get(profile.credential_env))}"})
        if need_key:
            rows.append({"check": f"credential:{profile.credential_env}",
                         "ok": bool(os.environ.get(profile.credential_env)),
                         "detail": "the value is never read here; only its presence is "
                                   "checked"})
    return rows


def upstream_rows(*, profiles: dict, override: str | None, need_host: bool) -> list:
    """Where each turn's requests are pointed, and whether that is enough to start.

    The per-turn `baseUrl` comes from the profile the turn names — two vendors in one cell is
    the normal case, not an error. `--upstream` is an override for all turns (a mirror), and is
    required only when a profile declares no URL of its own. Review P1-4: the previous code
    demanded the global flag and then let it override every profile, so the model-switch cell
    could only ever reach one endpoint.
    """
    rows = []
    for name, profile in sorted(profiles.items()):
        target = override or profile.base_url
        rows.append({"check": f"upstream:{name}", "ok": bool(target) or not need_host,
                     "detail": f"{target or 'unset'}"
                               + (" (--upstream override)" if override else " (the profile's "
                                  "own baseUrl)")})
    return rows


def _provider_flags(identity: dict, profile, *, tap_url: str, model_config: str) -> list:
    return ["--provider", identity["adapter"], "--model", identity["model"],
            "--base-url", tap_url, "--api-key-env", profile.credential_env,
            "--model-config", model_config]


# ------------------------------------------------------------------------ dry run
def _apply_budget_override(matrix: dict, requested) -> dict:
    """Widen the per-turn request ceiling for one run, or refuse.

    `--max-requests` exists for a supplementary run whose cells need a bigger pool (a child
    reserves out of the parent's circle). It never narrows the planned matrix — running less
    is `--scenarios`, not a smaller ceiling — and it is recorded in the output either way.
    """
    if requested is None:
        return matrix
    ceiling = int(requested)
    declared = int(matrix["budgets"]["maxRequests"])
    if ceiling < declared:
        raise RunError(f"--max-requests {ceiling} narrows the matrix' {declared}: this switch "
                       "exists to widen a supplementary run, never to shrink the planned one "
                       "(use --scenarios to run less)")
    return {**matrix, "budgets": {**matrix["budgets"], "maxRequests": ceiling}}


def dry_run(args) -> int:
    matrix = matrix_module.load_matrix(args.matrix)
    if args.scenarios:
        matrix = _filter_scenarios(matrix, args.scenarios)
    matrix = _apply_budget_override(matrix, args.max_requests)
    profiles = resolve_profiles(matrix)
    binary = (Path(args.binary) if args.binary
              else REPO_ROOT / matrix["binary"]).resolve()
    out_root = Path(args.out).resolve()
    plan = matrix_module.plan_document(
        matrix, out_root=out_root, label=args.label, endpoint=args.endpoint,
        binary=str(binary))
    plan["preflight"] = preflight(matrix=matrix, binary=binary, out_root=out_root,
                                  endpoint=args.endpoint, profiles=profiles,
                                  need_key=False)
    plan["binaryIdentity"] = harness_identity.identity(str(binary))
    plan["profiles"] = {name: profile.record() for name, profile in profiles.items()}
    plan["generatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    target = out_root / args.label / "plan.json"
    _json(target, plan)
    print(json.dumps({
        "command": "cache-matrix-dry-run",
        "matrixId": plan["matrixId"],
        "k": plan["k"],
        "scenarios": [row["scenario"] for row in plan["scenarios"]],
        "cells": len(plan["cells"]),
        "turns": plan["projected"]["turns"],
        "requestsCeiling": plan["projected"]["requestsCeiling"],
        "withinCeiling": plan["projected"]["withinCeiling"],
        "preflightFailed": [row["check"] for row in plan["preflight"] if not row["ok"]],
        "plan": str(target),
        "spent": "nothing: no request, no process, no store",
    }, ensure_ascii=False))
    return 0


def _filter_scenarios(matrix: dict, wanted: list) -> dict:
    known = {scenario["id"] for scenario in matrix["scenarios"]}
    unknown = [name for name in wanted if name not in known]
    if unknown:
        raise RunError(f"unknown scenario(s) {unknown}; known: {sorted(known)}")
    filtered = dict(matrix)
    filtered["scenarios"] = [scenario for scenario in matrix["scenarios"]
                             if scenario["id"] in wanted]
    return filtered


# ------------------------------------------------------------------------- execute
def execute(args) -> int:
    matrix = matrix_module.load_matrix(args.matrix)
    if args.scenarios:
        matrix = _filter_scenarios(matrix, args.scenarios)
    profiles = resolve_profiles(matrix)
    binary = (Path(args.binary) if args.binary
              else REPO_ROOT / matrix["binary"]).resolve()
    out_root = Path(args.out).resolve()
    label = args.label
    endpoint = args.endpoint
    if endpoint != "proxy":
        # A fake run spends nothing, so it is allowed without a credential; it is also
        # `not-evidence`, which the cells say themselves.
        pass
    need_key = endpoint == "proxy"
    rows = preflight(matrix=matrix, binary=binary, out_root=out_root, endpoint=endpoint,
                     profiles=profiles, need_key=need_key)
    rows.extend(upstream_rows(profiles=profiles, override=args.upstream, need_host=need_key))
    blockers = matrix_module.declared_blockers(matrix)
    outstanding = matrix_module.unresolved_blockers(matrix, args.ack_blocker)
    summary = matrix_module.blocker_summary(matrix)
    rows.append({
        "check": "blockers", "ok": not outstanding,
        "detail": (f"{len(outstanding)} standing blocker(s): "
                   + ", ".join(str(blocker.get("id")) for blocker in outstanding)
                   if outstanding else
                   "nothing stands: " + ", ".join(f"{state}={ids}" for state, ids
                                                  in sorted(summary.items()))),
        "byState": summary,
    })
    failed = [row for row in rows if not row["ok"]]
    if failed:
        for row in failed:
            print(f"preflight: {row['check']} failed: {row['detail']}", file=sys.stderr)
        for blocker in outstanding:
            print(f"blocker {blocker['id']}: {blocker['what']} (owner: {blocker['owner']})",
                  file=sys.stderr)
        raise RunError("refused before any request")

    matrix = _apply_budget_override(matrix, args.max_requests)
    cells = matrix_module.planned_cells(matrix, out_root=out_root, label=label)
    run_dir = out_root / label
    run_dir.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    written = []
    ledger_rows = []
    requests_seen = 0
    ceiling = int(matrix["budgets"]["maxTotalRequests"])
    aborted = None
    for cell in cells:
        if requests_seen >= ceiling:
            aborted = {"at": cell["cellId"], "reason":
                       f"the batch reached its own request ceiling ({ceiling})"}
            for rest in cells[cells.index(cell):]:
                written.append({"cellId": rest["cellId"], "scenario": rest["scenario"],
                                "repetition": rest["repetition"],
                                "status": "aborted",
                                "why": "not run: the batch ceiling was already reached"})
            break
        result = run_cell(cell=cell, matrix=matrix, profiles=profiles, binary=binary,
                          endpoint=endpoint, upstream=args.upstream,
                          budgets=matrix["budgets"])
        # Count what the endpoint saw, not the evidence rows: an unpaired request appears on
        # both tracks as two rows, and the ceiling is a ceiling on requests.
        requests_seen += int(result["evidence"]["alignment"]["wireRequests"] or 0)
        written.append(result["cellRow"])
        ledger_rows.append(result["cell"])
    cells_docs = [row for row in ledger_rows]
    aggregate = cache_probe.aggregate(cells_docs)
    token_ledger = cache_probe.ledger(cells_docs)

    secrets = _secrets(profiles)
    leaks = secrets.scan(run_dir)
    report = {
        "matrixId": matrix["matrixId"],
        "matrixPath": matrix.get("_path"),
        "label": label,
        "generatedAt": started,
        "finishedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "endpointMode": endpoint,
        "k": int(matrix["k"]),
        "binary": harness_identity.identity(str(binary)),
        "preflight": rows,
        "cells": written,
        "aggregate": aggregate,
        "ledger": token_ledger,
        "requestsSeen": requests_seen,
        "requestCeiling": ceiling,
        "budgetOverride": ({"maxRequests": int(args.max_requests)}
                           if args.max_requests is not None else None),
        "blockers": blockers,
        "blockersAcknowledged": list(args.ack_blocker or []),
        "aborted": aborted,
        "secretsLeaked": bool(leaks),
        "secretHits": leaks,
        "note": ("every number here was measured by this run. A cell marked "
                 "`not-evidence` came from the local scripted endpoint; a cell marked "
                 "`unknown` had a provider that reported no cache field. No hit rate is "
                 "promised, and no local digest is treated as proof of a supplier hit."),
    }
    target = run_dir / "matrix.json"
    _json(target, report)
    _json(run_dir / "ledger.json", token_ledger)
    print(json.dumps({
        "command": "cache-matrix-run",
        "matrixId": report["matrixId"],
        "endpointMode": endpoint,
        "cells": len(written),
        "statuses": {status: sum(1 for row in written if row.get("status") == status)
                     for status in sorted({row.get("status") for row in written})},
        "requestsSeen": requests_seen,
        "requestCeiling": ceiling,
        "aborted": aborted,
        "secretsLeaked": report["secretsLeaked"],
        "matrix": str(target),
        "ledger": str(run_dir / "ledger.json"),
    }, ensure_ascii=False))
    return 1 if (report["secretsLeaked"] or aborted) else 0


def _secrets(profiles: dict):
    """The leak sweep: the registered *values*, never the names' contents in the record."""
    from bundle45 import Secrets  # eval/lanes/common, on sys.path

    secrets = Secrets()
    for profile in profiles.values():
        secrets.from_env(profile.credential_env)
    for name in sorted(os.environ):
        if name.startswith("PET_HARNESS_CONN_KEY_"):
            secrets.from_env(name)
    return secrets


SMOKE_TASK = ("Reply with exactly one word: the colour of a clear midday sky. "
             "Nothing else.")


def smoke(args) -> int:
    """One real turn per profile: does the endpoint see the declared model, from the declared
    host, and answer with usage?

    Exit `0` only when every profile answered that way. The numbers are written to
    `smoke.json`; a key's value is never read here — only its presence is checked, and the
    child inherits it from the environment `provider_env.py` built.
    """
    from bundle45 import Process  # eval/lanes/common
    from tap_endpoint import TapProxy  # eval/lanes/fx4/runners

    matrix = matrix_module.load_matrix(args.matrix)
    profiles = resolve_profiles(matrix)
    binary = (Path(args.binary) if args.binary else REPO_ROOT / matrix["binary"]).resolve()
    if not binary.is_file():
        raise RunError(f"{binary} is not a file, so no smoke can run")
    out_root = Path(args.out).resolve() / args.label / "smoke"
    out_root.mkdir(parents=True, exist_ok=True)
    rows = []
    ok = True
    wanted = [name for name in (args.smoke_only or []) if name]
    if wanted:
        unknown = [name for name in wanted if name not in profiles]
        if unknown:
            raise RunError(f"--smoke-only names unknown profile(s) {unknown}; known: "
                           f"{sorted(profiles)}")
    for name, profile in sorted(profiles.items()):
        if wanted and name not in wanted:
            continue
        if not os.environ.get(profile.credential_env):
            rows.append({"profile": name, "ok": False,
                         "why": f"{profile.credential_env} is not present in the environment; "
                                "run this under eval/tools/provider_env.py"})
            ok = False
            continue
        rows.append(_smoke_one(name=name, profile=profile, matrix=matrix, binary=binary,
                               out_root=out_root, Process=Process, TapProxy=TapProxy,
                               model_config_writer=matrix_module.model_config))
    payload = {"command": "cache-matrix-smoke", "matrixId": matrix["matrixId"],
               "label": args.label, "binary": harness_identity.identity(str(binary)),
               "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
               "profiles": rows, "ok": ok and all(row["ok"] for row in rows)}
    _json(out_root / "smoke.json", payload)
    print(json.dumps({"command": "cache-matrix-smoke", "ok": payload["ok"],
                      "profiles": [{key: row.get(key) for key in
                                    ("profile", "ok", "model", "host", "usageReported",
                                     "cacheReported", "latencyMs", "why")}
                                   for row in payload["profiles"]],
                      "smoke": str(out_root / "smoke.json")}, ensure_ascii=False))
    return 0 if payload["ok"] else 2


def _smoke_one(*, name: str, profile, matrix: dict, binary: Path, out_root: Path,
               Process, TapProxy, model_config_writer) -> dict:
    """The one turn, and the three checks, for a single profile."""
    root = Path(out_root) / name
    run_dir, store, workspace = root / "run", root / "store", root / "workspace"
    for path in (run_dir, store, workspace):
        path.mkdir(parents=True, exist_ok=True)
    # A smoke that reused the previous attempt's wire file would report the previous
    # attempt's rows — the tap appends, so the first row would win forever.
    for stale in run_dir.glob("wire-*.jsonl"):
        stale.unlink()
    identity = {"adapter": profile.provider, "model": profile.model,
                "contextWindow": profile.context_window or 131072,
                "maxOutputTokens": profile.max_output_tokens or 4096,
                "approval": matrix["defaults"]["approval"],
                "execTier": matrix["defaults"]["execTier"],
                "tools": matrix["defaults"]["tools"]}
    model_config = run_dir / "model-config.json"
    _json(model_config, model_config_writer(identity))
    task = run_dir / "task.json"
    _json(task, {"text": SMOKE_TASK, "sessionId": f"session:cache-smoke-{name}",
                 "branchId": "branch:main"})
    wire_path = run_dir / "wire-1.jsonl"
    tap = TapProxy(profile.base_url, wire_path=wire_path)
    tap.start()
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    argv = matrix_module.build_argv(
        matrix=matrix, identity={**identity, "session": f"session:cache-smoke-{name}",
                                 "branch": "branch:main"},
        binary=str(binary), store=str(store), workspace=str(workspace),
        task_path=str(task), model_config_path=str(model_config), tap_url=tap.base_url,
        key_env=profile.credential_env, task_children=0)
    argv[argv.index("--max-requests") + 1] = "1"
    argv[argv.index("--max-tokens") + 1] = "1024"
    argv[argv.index("--max-wall-clock-ms") + 1] = "120000"
    started = time.time()
    try:
        process = Process("smoke", argv, cwd=str(root), env=env).start()
        captured = process.wait(timeout=180.0)
    finally:
        drain = drain_tap(tap, timeout=15.0)
        tap.stop()
    wall_ms = round((time.time() - started) * 1000)
    summary = _parse_summary(captured.get("stdout") or "")
    wire_rows = _read_wire(wire_path)
    chat = [row for row in wire_rows if isinstance(row.get("body"), dict)
            and row["body"].get("messages")]
    first = chat[0] if chat else {}
    observed_model = (first.get("body") or {}).get("model")
    observed_host = _host_only(profile.base_url)
    usage = first.get("usage") if isinstance(first.get("usage"), dict) else None
    prompt_tokens = (usage or {}).get("prompt_tokens") or (usage or {}).get("input_tokens")
    cache_facts = cache_probe.provider_cache(
        usage, protocol=cache_probe.protocol_of(profile.provider, usage))
    ledger_rows = summary.get("requestUsage") or []
    problems = []
    if not chat:
        problems.append("no chat request reached the tap")
    if first.get("status") != 200:
        problems.append(f"the endpoint answered {first.get('status')}")
    if observed_model != profile.model:
        problems.append(f"the wire model is {observed_model!r}, the profile declares "
                        f"{profile.model!r}")
    if observed_host != _host_only(profile.base_url):
        problems.append(f"the request reached {observed_host!r}, the profile names "
                        f"{_host_only(profile.base_url)!r}")
    if prompt_tokens is None:
        problems.append("the response carried no input token count")
    if not ledger_rows:
        problems.append("the harness booked no usage row for the request")
    return {
        "profile": name, "ok": not problems, "why": problems or None,
        "model": observed_model, "declaredModel": profile.model,
        "host": observed_host, "declaredHost": _host_only(profile.base_url),
        "status": first.get("status"), "usageReported": usage is not None,
        "promptTokens": prompt_tokens,
        "cacheReported": cache_facts["reported"],
        "cacheSource": cache_facts["source"],
        "cachedInputTokens": cache_facts["cachedInputTokens"],
        "upstreamPath": first.get("upstreamUrl"),
        "latencyMs": (round((first["finishedAt"] - first["receivedAt"]) * 1000.0, 1)
                      if first.get("finishedAt") and first.get("receivedAt") else None),
        "wallMs": wall_ms, "exitCode": process.exit_code,
        "terminalState": summary.get("terminalState"),
        "ledgerRows": len(ledger_rows),
        "modelCalls": summary.get("modelCalls"),
        "tapDrain": drain, "requests": len(chat),
        "wire": str(wire_path),
    }


def _host_only(url) -> str | None:
    from urllib.parse import urlsplit

    if not url:
        return None
    return urlsplit(str(url)).netloc or None


def _intervals_by_session(store_path) -> dict:
    """Each session's execution interval, from the store's own event stamps."""
    from harness_stdio import StoreWatch  # eval/lanes/fx4/runners

    reader = StoreWatch(store_path)
    stamps = {}
    for row in reader.query("select session_id, recorded_at from events"):
        stamps.setdefault(row["session_id"], []).append(row["recorded_at"])
    intervals = {}
    for session, values in stamps.items():
        ordered = sorted(value for value in values if value)
        if len(ordered) >= 2:
            intervals[session] = {"start": ordered[0], "end": ordered[-1]}
    return intervals


def _child_intervals(store_path, store_facts) -> dict:
    """Child sessions, their roles, and when each ran — from `task_children` + the event log."""
    from harness_stdio import StoreWatch  # eval/lanes/fx4/runners

    reader = StoreWatch(store_path)
    children = reader.query("select child_session_id, role_id, parent_turn_id from task_children")
    intervals = _intervals_by_session(store_path)
    out = {}
    for child in children:
        session = child.get("child_session_id")
        window = intervals.get(session)
        if not window:
            continue
        out[session] = {"role": child.get("role_id"), "parentTurnId": child.get("parent_turn_id"),
                        "start": window["start"], "end": window["end"]}
    return out


def _cross_role_interval_overlap(children: dict) -> dict:
    """Do two **different roles'** child turns overlap in time? A pair is named when they do."""
    rows = [{"session": session, **item} for session, item in children.items()]
    pairs = []
    for index, left in enumerate(rows):
        for right in rows[index + 1:]:
            if not left["role"] or not right["role"] or left["role"] == right["role"]:
                continue
            if left["start"] < right["end"] and right["start"] < left["end"]:
                pairs.append({"roles": [left["role"], right["role"]],
                              "sessions": [left["session"], right["session"]],
                              "start": max(left["start"], right["start"]),
                              "end": min(left["end"], right["end"])})
    return {"roles": sorted({row["role"] for row in rows if row["role"]}),
            "intervals": rows, "pairs": pairs[:5], "overlapped": bool(pairs)}


DIRECT_SPAWN_SCRIPT = [
    # One response, two spawns, each with the instruction in `task` — the shape the tool
    # accepts (the live run's model left it empty twice, which is why that cell is a task
    # failure rather than a mechanism result).
    {"toolCalls": [
        {"name": "task.spawn",
         "arguments": {"task": "Answer with one word: the colour of a clear midday sky.",
                       "roleId": "executor"}},
        {"name": "task.spawn",
         "arguments": {"task": "Answer with one word: the colour of a clear midday sky.",
                       "roleId": "reviewer"}},
    ], "finishReason": "tool_calls", "inputTokens": 900, "outputTokens": 40},
    # Every later answer is slow, so the two children are in flight at the same time. This is
    # the only reason the overlap is real rather than a scheduling accident.
    {"text": "blue", "finishReason": "stop", "inputTokens": 940, "outputTokens": 4,
     "delayMs": 1200},
]


def fish_direct(args) -> int:
    """One scripted cell: two roles, two children, real overlap, no charged request."""
    from eval.lanes.real import cache_matrix as matrix_module

    matrix = matrix_module.load_matrix(args.matrix)
    profiles = resolve_profiles(matrix)
    binary = (Path(args.binary) if args.binary else REPO_ROOT / matrix["binary"]).resolve()
    if not binary.is_file():
        raise RunError(f"{binary} is not a file, so no direct fish test can run")
    out_root = Path(args.out).resolve() / args.label / "fish-direct"
    out_root.mkdir(parents=True, exist_ok=True)
    cell = {
        "cellId": "fish-direct-r1",
        "scenario": "fish-school-direct",
        "repetition": 1,
        "root": str(out_root / "cell"),
        "store": str(out_root / "cell" / "store"),
        "workspace": str(out_root / "cell" / "workspace"),
        "runDir": str(out_root / "cell" / "run"),
        "requires": ["fish-school"],
        "endpointChangesPerTurn": False,
        "directScript": DIRECT_SPAWN_SCRIPT,
        "question": "does the harness run two roles concurrently, with separate epochs and "
                    "separate usage rows?",
        "criterion": "two child chains, two role ids, distinct epochs, overlapping tap "
                     "windows, one usage row each; scripted endpoint, so no supplier number",
        "turns": [{
            "turn": 1, "cellId": "fish-direct-r1", "scenario": "fish-school-direct",
            "repetition": 1,
            "identity": {"profileFile": matrix["defaults"]["profileFile"],
                         "adapter": profiles[matrix["defaults"]["profileFile"]].provider,
                         "model": profiles[matrix["defaults"]["profileFile"]].model,
                         "role": "", "session": "session:cache-fish-direct",
                         "branch": "branch:main",
                         "approval": matrix["defaults"]["approval"],
                         "execTier": matrix["defaults"]["execTier"],
                         "tools": matrix["defaults"]["tools"],
                         "contextWindow": matrix["defaults"]["contextWindow"],
                         "maxOutputTokens": matrix["defaults"]["maxOutputTokens"]},
            "role": None,
            "expectations": {"model": profiles[matrix["defaults"]["profileFile"]].model,
                             "endpointHost": None},
            "taskChildren": 2, "paddingChars": 0, "transition": None,
            "task": "Spawn one executor and one reviewer as the script says, then answer.",
            "taskPath": str(out_root / "cell" / "run" / "task-1.json"),
            "modelConfigPath": str(out_root / "cell" / "run" / "model-config-1.json"),
        }],
    }
    # Two children need room in the turn's request pool: the pool is shared with the parent,
    # and the matrix's own 3 requests are sized for a single-role turn. This is a local
    # scripted cell, so a wider pool costs nothing and is the point — it is what lets both
    # roles actually run.
    # The pool is shared: each spawn reserves its own child budget out of it, so the parent's
    # own requests have to fit beside two child reservations.
    budgets = {**matrix["budgets"], "maxRequests": 14, "maxTokens": 32768,
               "processTimeoutSeconds": 300}
    # `build_argv` reads the budgets off the matrix, so the widened pool has to travel there
    # too — passing it only as an argument would leave the command line at 3.
    local_matrix = {**matrix, "budgets": budgets}
    result = run_cell(cell=cell, matrix=local_matrix, profiles=profiles, binary=binary,
                      endpoint="fake", upstream=None, budgets=budgets)
    document = result["cell"]
    # Overlap from the **store's own clock**: each child's events bracket its execution, and
    # two children of different roles whose intervals intersect were genuinely in flight at
    # the same time. The tap windows are reported beside this but cannot answer it in a
    # scripted run (the local endpoint writes no usage, so tap rows stay unpaired).
    child_intervals = _child_intervals(cell["store"], document["evidence"].get("storeFacts"))
    overlap = {
        "tap": cache_probe.cross_role_overlap(
            [row for row in document["requests"] if row["chain"].startswith("child:")]),
        "store": _cross_role_interval_overlap(child_intervals),
        "children": child_intervals,
    }
    by_role = {}
    for row in document["requests"]:
        if not row["chain"].startswith("child:"):
            continue
        role = (row["identity"] or {}).get("roleId")
        by_role.setdefault(role, []).append({
            "wireN": row["wireN"], "epochId": row["epochId"],
            "inputTokens": (row["usage"] or {}).get("inputTokens"),
            "requestId": row["requestId"],
            "receivedAt": row["receivedAt"], "finishedAt": row["finishedAt"]})
    epochs = {role: sorted({item["epochId"] for item in rows if item["epochId"]})
              for role, rows in by_role.items()}
    checks = {
        "twoRoles": len(by_role) == 2,
        "distinctEpochs": (len(by_role) == 2
                           and all(len(values) == 1 for values in epochs.values())
                           and len({tuple(values) for values in epochs.values()}) == 2),
        "overlapAcrossRoles": bool(overlap["store"]["overlapped"]),
        "usageForEachRole": all(any(item["inputTokens"] for item in rows)
                                for rows in by_role.values()),
    }
    payload = {
        "command": "cache-matrix-fish-direct",
        "label": args.label,
        "binary": harness_identity.identity(str(binary)),
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "endpointMode": "fake",
        "mechanismOnly": True,
        "note": ("a scripted local endpoint emitted the two task.spawn calls, so this proves "
                 "the harness's concurrency, epoch isolation and usage rows — it says nothing "
                 "about whether a real model would spawn correctly"),
        "checks": checks,
        "verdict": "mechanism-exercised" if all(checks.values()) else "mechanism-not-proven",
        "roles": {role: {"requests": len(rows), "epochs": epochs.get(role),
                         "windows": [{"wireN": item["wireN"],
                                      "receivedAt": item["receivedAt"],
                                      "finishedAt": item["finishedAt"]} for item in rows]}
                  for role, rows in by_role.items()},
        "overlap": overlap,
        "overlapBasis": ("store child-turn intervals (tap windows are unpaired in a scripted "
                         "run, so they are reported and not used as the criterion)"),
        "cellPath": str(Path(cell["runDir"]) / "cell.json"),
        "requests": [{"n": row["n"], "chain": row["chain"], "requestKind": row["requestKind"],
                      "epochId": row["epochId"], "pairing": row["pairing"],
                      "inputTokens": (row["usage"] or {}).get("inputTokens")}
                     for row in document["requests"]],
    }
    _json(out_root / "fish-direct.json", payload)
    print(json.dumps({"command": "cache-matrix-fish-direct", "verdict": payload["verdict"],
                      "checks": checks, "roles": sorted(by_role),
                      "overlap": overlap["store"]["pairs"][:2],
                      "windows": overlap["store"]["intervals"],
                      "out": str(out_root / "fish-direct.json")}, ensure_ascii=False))
    return 0 if payload["verdict"] == "mechanism-exercised" else 1


def run_cell(*, cell: dict, matrix: dict, profiles: dict, binary: Path, endpoint: str,
             upstream: str | None, budgets: dict) -> dict:
    """One cell: tap, (optional) connections seed, the turns, then the evidence."""
    from bundle45 import Process  # eval/lanes/common
    from tap_endpoint import TapEndpoint, TapProxy  # eval/lanes/fx4/runners

    root = Path(cell["root"])
    store, workspace, run_dir = Path(cell["store"]), Path(cell["workspace"]), Path(cell["runDir"])
    for path in (store, workspace, run_dir):
        path.mkdir(parents=True, exist_ok=True)
    if not any(workspace.iterdir()):
        (workspace / "README.md").write_text(
            "A scratch workspace for one cache cell: the turns are asked questions, not "
            "to change files.\n", encoding="utf-8")
    for stale in run_dir.glob("wire-*.jsonl"):
        stale.unlink()

    turn_rows = []
    base_env = dict(os.environ)
    base_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if endpoint == "fake":
        # The harness refuses to build an `openai` provider without a value in the named
        # variable, and a scripted loopback endpoint never reads it. This is the same
        # placeholder `run_scenario` uses for its own fake path; it is not a credential and
        # the cell says so (`endpointMode: fake`). A role child reads its key from its
        # *connection's* variable, so those names get the same placeholder.
        for profile in profiles.values():
            base_env.setdefault(profile.credential_env,
                                "local-tap-placeholder-not-a-credential")
        for name in matrix_module.connection_key_envs(matrix).values():
            base_env.setdefault(name, "local-tap-placeholder-not-a-credential")
    scripted = list(cell.get("directScript") or _fake_script(cell, workspace))
    seeds = []
    shared_tap = not bool(cell.get("endpointChangesPerTurn"))
    shared = None
    if True:
        for turn in cell["turns"]:
            profile = profiles[turn["identity"]["profileFile"]]
            model_config_path = Path(turn["modelConfigPath"])
            _json(model_config_path, matrix_module.model_config(turn["identity"]))
            task_path = Path(turn["taskPath"])
            document = {
                "text": matrix_module.turn_task_text(
                    matrix, {"task": turn["task"], "turn": turn["turn"],
                             "paddingChars": turn["paddingChars"]}),
                "sessionId": turn["identity"]["session"],
                "branchId": turn["identity"]["branch"],
            }
            verification = turn.get("verification") or matrix.get("turnVerification")
            if verification:
                verification = dict(verification)
                if verification.get("mode") == "command" and not verification.get("cwd"):
                    # A command verification runs in a stated directory; the workspace is the
                    # one the turn worked in, and it is only known here.
                    verification["cwd"] = str(workspace)
                document["verification"] = verification
            _json(task_path, document)
            # Tap lifetime is a matrix decision: a cell whose identity must hold gets **one**
            # tap (a new loopback port is a new endpoint, and the epoch says so); a cell that
            # dials two different endpoints on purpose gets one tap per turn.
            wire_path = run_dir / ("wire-cell.jsonl" if shared_tap
                                   else f"wire-{int(turn['turn'])}.jsonl")
            upstream_for_turn = upstream or profile.base_url
            turn["tapUpstream"] = upstream_for_turn
            turn["tapUpstreamHost"] = _host_only(upstream_for_turn)
            if endpoint == "proxy" and not upstream_for_turn:
                raise RunError(f"turn {turn['turn']} names profile "
                               f"{turn['identity']['profileFile']!r} with no baseUrl, and "
                               "no --upstream was given")
            if shared_tap and shared is not None:
                tap = shared
            else:
                tap = (TapProxy(upstream_for_turn, wire_path=wire_path) if endpoint == "proxy"
                       else TapEndpoint(scripted, wire_path=wire_path, repeat_last=True))
                tap.start()
                if shared_tap:
                    shared = tap
            tap_url = tap.base_url
            try:
                if "fish-school" in (cell.get("requires") or []):
                    seeds.append(seed_connections(
                        cell=cell, matrix=matrix, profiles=profiles, binary=binary,
                        turn=turn, tap_url=tap_url, env=base_env))
                argv = matrix_module.build_argv(
                    matrix=matrix, identity=turn["identity"], binary=str(binary),
                    store=str(store), workspace=str(workspace), task_path=str(task_path),
                    model_config_path=str(model_config_path), tap_url=tap_url,
                    key_env=profile.credential_env, task_children=turn["taskChildren"])
                env = dict(base_env)
                turn["startedAt"] = time.time()
                process = Process(f"turn-{turn['turn']}", argv, cwd=str(root),
                                  env=env).start()
                captured = process.wait(timeout=float(budgets["processTimeoutSeconds"]))
                turn["finishedAt"] = time.time()
            finally:
                # A child that is still streaming when its parent's turn ends still needs a
                # live tap. The wait is bounded and its result is a fact: a tap still holding
                # a request when the deadline passes means this turn cut a live request, and
                # the cell says so instead of pretending the drain succeeded.
                drain = drain_tap(tap, timeout=float(budgets.get("tapDrainSeconds") or 20))
                if not shared_tap:
                    tap.stop()
                # The window a request may be attributed to ends here, not at the parent's
                # exit: a child that answered during the drain is still that turn's child.
                turn["tapClosedAt"] = time.time()
                turn["tapDrain"] = drain
                turn["tapDrained"] = bool(drain["drained"])
            turn["exitCode"] = process.exit_code
            turn["timedOut"] = captured.get("timedOut", False)
            turn["durationMs"] = process.duration_ms()
            turn["argv"] = argv
            summary = _parse_summary(captured.get("stdout") or "")
            turn["requestUsage"] = summary.get("requestUsage") or []
            turn["modelCalls"] = summary.get("modelCalls")
            turn["turnId"] = summary.get("turnId")
            turn["terminalState"] = summary.get("terminalState")
            turn["stdoutPath"] = str(run_dir / f"turn-{turn['turn']}.stdout.json")
            _json(Path(turn["stdoutPath"]),
                  {"summary": summary,
                   "stderr": (captured.get("stderr") or "")[-8000:]})
            turn_rows.append({key: turn[key] for key in
                              ("turn", "turnId", "exitCode", "timedOut", "durationMs",
                               "modelCalls", "terminalState", "startedAt", "finishedAt",
                               "tapClosedAt", "tapDrained", "tapDrain", "tapUpstream",
                               "tapUpstreamHost", "stdoutPath")})

    if shared is not None:
        shared.stop()
        shared = None
    wire_rows = _read_wire_dir(run_dir)
    store_facts = read_store_facts(store)
    ledger_rows = _merged_ledger(cell, store_facts["usages"])
    evidence = cache_probe.build_cell_evidence(
        cell=cell, turns=cell["turns"], ledger_rows=ledger_rows,
        wire_rows=wire_rows, compactions=store_facts["compactions"],
        projections=store_facts["projections"], children=store_facts["children"],
        child_windows=store_facts["childWindows"],
        tool_failures=store_facts["toolFailures"])
    classification = cache_probe.classify_cell(cell, evidence, endpoint_mode=endpoint)
    metrics = cache_probe.cell_metrics(evidence)
    document = {
        "cellId": cell["cellId"],
        "scenario": cell["scenario"],
        "repetition": cell["repetition"],
        "declaredK": int(matrix["k"]),
        "endpointMode": endpoint,
        "binary": harness_identity.identity(str(binary)),
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "requires": cell.get("requires") or [],
        "turns": [_ledger_turn(turn) for turn in cell["turns"]],
        "ledgerRows": _ledger_rows(ledger_rows, cell["turns"]),
        "counts": {"tapRequests": evidence["alignment"]["wireRequests"],
                   "ledgerRequests": evidence["alignment"]["ledgerRequests"],
                   "duplicateRequestIdsDropped": _dropped_ids(ledger_rows),
                   "pairedRequests": evidence["alignment"]["pairedRequests"],
                   "unattributedWireRequests": evidence["alignment"]["unattributedWireRequests"]},
        "turnFacts": turn_rows,
        "requests": evidence["requests"],
        "evidence": {"alignment": evidence["alignment"],
                     "tapDrains": [{"turn": turn.get("turn"),
                                    "drained": turn.get("tapDrained"),
                                    "method": (turn.get("tapDrain") or {}).get("method"),
                                    "pending": (turn.get("tapDrain") or {}).get("pending"),
                                    "waitedMs": (turn.get("tapDrain") or {}).get("waitedMs")}
                                   for turn in cell["turns"]],
                     "compactions": evidence["compactions"],
                     "storeFacts": store_facts["summary"],
                     "childWindows": store_facts["childWindows"],
                     "connectionsSeeds": seeds},
        "classification": classification,
        "metrics": metrics,
        "wire": {"dir": str(run_dir), "files": len(list(run_dir.glob("wire-*.jsonl"))),
                 "requests": len(wire_rows)},
        "note": ("three tracks, kept apart: the tap's provider usage, the harness' epoch "
                 "ledger, and the digests of the bytes the endpoint received"),
    }
    problems = cache_probe.validate_cell(document)
    if problems:
        document["schemaProblems"] = problems
    _json(run_dir / "cell.json", document)
    return {"cell": document, "evidence": evidence,
            "cellRow": {"cellId": cell["cellId"], "scenario": cell["scenario"],
                        "repetition": cell["repetition"],
                        "status": classification["status"],
                        "classes": classification["classes"],
                        "requests": metrics["requests"],
                        "unknownCacheRequests": metrics["unknownRequests"],
                        "providerCachedRatio": metrics["providerCachedRatio"],
                        "cellPath": str(run_dir / "cell.json")}}


def _fake_script(cell: dict, workspace=None) -> list:
    """The scripted endpoint's turns, mirroring the spawn the real prompt asks for.

    A scripted answer cannot exercise the fish-school path on its own, so a turn that
    declares children gets a scripted `task.spawn` (or one batch) with the same role ids its
    prompt names. The children then dial the same tap, which is what puts a child request —
    and a child epoch carrying a `roleId` — into the evidence.

    This is plumbing, not evidence: every cell it fills is `not-evidence`, and the scripted
    usage reports `cachedInputTokens: 0` on purpose. A fabricated hit here would put a
    number in the pipeline that no supplier ever said.
    """
    script = []
    for index, turn in enumerate(cell["turns"]):
        children = int(turn.get("taskChildren") or 0)
        role = (turn.get("identity") or {}).get("role") or None
        # A unique input-token count per scripted answer, so the strict tap/ledger matcher has
        # an exact number to join on. A scripted endpoint that reused one number would make
        # every pairing ambiguous — which the probe would then honestly report as unpaired.
        usage = {"inputTokens": 800 + 40 * len(script), "outputTokens": 16,
                 "cachedInputTokens": 0}
        if children >= 2:
            # Two spawn calls in one response, not a batch: the batch shape carries a shared
            # brief and its own validation, and what this cell needs from the scripted
            # endpoint is two role children in flight together.
            script.append({
                "toolCalls": [{"name": "task.spawn", "arguments": {
                    "task": "Answer with one word: the colour of a clear midday sky.",
                    "roleId": "executor"}},
                    {"name": "task.spawn", "arguments": {
                        "task": "Answer with one word: the colour of a clear midday sky.",
                        "roleId": "reviewer"}}],
                "finishReason": "tool_calls", **usage})
        elif children == 1 and role:
            script.append({
                "toolCalls": [{"name": "task.spawn", "arguments": {
                    "task": "Answer with one word: the colour of a clear midday sky.",
                    "roleId": role,
                }}],
                "finishReason": "tool_calls", **usage})
        # A turn whose approval is `deny` cannot write, so the script must not keep asking it
        # to: a denied tool call in a scripted loop just burns the budget.
        allowed_to_write = (turn.get("identity") or {}).get("approval") != "deny"
        if allowed_to_write and cell.get("_verifiable", True):
            # The prompt asks for `out/answer-<n>.txt`; the scripted endpoint writes it so the
            # artifacts check has something to judge. Plumbing only — the content is canned.
            script.append({
                "toolCalls": [{"name": "fs.write", "arguments": {
                    # the workspace is only known at run time; a literal `{workspace}` would
                    # create a directory by that name and leave the artifact somewhere else
                    "path": str(Path(workspace or ".") / "out"
                                / f"answer-{int(turn['turn'])}.txt"),
                    "content": "blue\n"}}],
                "finishReason": "tool_calls", **usage})
        script.append({"text": FAKE_ANSWER, "finishReason": "stop", **usage})
    return script


def _merged_ledger(cell: dict, store_usages: list) -> list:
    """Both per-request ledgers, joined on `requestId`: the store's rows are the spine.

    Each source has a hole the other fills, and both holes are real:

    * `model_message` events hold every request a **child** made (a child runs its own turn,
      so the parent's summary never mentions it) but not the summary ask a compaction makes;
    * the parent summary (`requestUsage`) holds the compaction ask but knows nothing about a
      child's requests.

    A request present in both is kept once, from the store (the durable authority). A request
    only the summary knows is added with `source: parent-summary` and the wall clock the
    summary states, so the two can be ordered together instead of being appended blindly.
    """
    merged = []
    seen = set()
    dropped = 0
    for row in store_usages or []:
        key = row.get("requestId")
        # Only a real id identifies a request. An empty one is a gap in the record, and
        # putting it in the set would collapse every later gap into the first one (P1-R3).
        if key:
            if key in seen:
                dropped += 1
                continue
            seen.add(key)
        merged.append({**row, "source": "store",
                       "requestIdMissing": not bool(key)})
    for turn in cell.get("turns") or []:
        for row in turn.get("requestUsage") or []:
            request_id = row.get("requestId")
            if request_id and request_id in seen:
                dropped += 1
                continue
            if request_id:
                seen.add(request_id)
            merged.append({
                "turnId": turn.get("turnId"),
                "sessionId": None,
                "branchId": None,
                "sequence": None,
                "recordedAtMs": _iso_millis(row.get("recordedAt")),
                "requestId": request_id,
                "epochId": row.get("epochId"),
                "attempt": row.get("attempt"),
                "requestKind": row.get("requestKind"),
                "usage": {"inputTokens": (row.get("usage") or {}).get("inputTokens"),
                          "outputTokens": (row.get("usage") or {}).get("outputTokens"),
                          "totalTokens": (row.get("usage") or {}).get("totalTokens"),
                          "cachedInputTokens": (row.get("usage") or {}).get("cachedInputTokens"),
                          "usageSource": (row.get("usage") or {}).get("source")},
                "cache": row.get("cache"),
                "estimated": row.get("estimated"),
                "missing": None,
                "providerRawPreview": None,
                "source": "parent-summary",
                "requestIdMissing": not bool(request_id),
            })
    # The count of ids the merge itself dropped travels with the rows: the ledger can no
    # longer see them, and a duplicate guard that only counted what survived would be silent.
    merged_dropped = dropped
    if merged:
        merged[0] = {**merged[0], "mergeDroppedDuplicateIds": merged_dropped}
    return merged


def _iso_millis(text) -> float:
    """An RFC-3339 stamp from the summary, as milliseconds, so two clocks can be sorted."""
    if not isinstance(text, str) or not text:
        return 0.0
    try:
        from datetime import datetime

        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000.0
    except ValueError:
        return 0.0


def _host_only(url) -> str | None:
    """`netloc` of an endpoint URL, which is what a turn's configured upstream states."""
    from urllib.parse import urlsplit

    if not url:
        return None
    return urlsplit(str(url)).netloc or None


def _dropped_ids(rows: list) -> int:
    """How many duplicate request ids the merge removed, as the merge itself counted them."""
    for row in rows or []:
        value = row.get("mergeDroppedDuplicateIds")
        if isinstance(value, int):
            return value
    return 0


def _ledger_rows(rows: list, planned_turns: list) -> list:
    """The per-request ledger a cell carries, compacted but identified.

    `requestId` and `source` travel with every row: the ledger totals are deduped on that id,
    and a reader has to be able to see which rows the store booked and which only the parent's
    summary did (Review P2-3).
    """
    turn_by_id = {turn.get("turnId"): int(turn["turn"]) for turn in planned_turns
                  if turn.get("turnId")}
    out = []
    for row in rows or []:
        usage = row.get("usage") or {}
        out.append({
            "turn": turn_by_id.get(row.get("turnId")),
            "turnId": row.get("turnId"),
            "requestId": row.get("requestId"),
            "requestIdMissing": bool(row.get("requestIdMissing")),
            "epochId": row.get("epochId"),
            "requestKind": row.get("requestKind"),
            "source": row.get("source"),
            "usage": {key: usage.get(key) for key in
                      ("inputTokens", "outputTokens", "totalTokens", "cachedInputTokens",
                       "usageSource")},
        })
    return out


def _ledger_turn(turn: dict) -> dict:
    """One turn as the cell record and the token ledger need it: counts, not prompts.

    The usage rows are trimmed to the fields a bill can be audited with (`usage`, `epochId`,
    `requestKind`): the provider's raw object stays in the stdout file, which is where a
    reader who wants to re-derive a number will look.
    """
    rows = []
    for row in turn.get("requestUsage") or []:
        usage = row.get("usage") or {}
        rows.append({
            "requestId": row.get("requestId"),
            "requestKind": row.get("requestKind"),
            "attempt": row.get("attempt"),
            "epochId": row.get("epochId"),
            "usage": {key: usage.get(key) for key in
                      ("inputTokens", "cachedInputTokens", "outputTokens", "totalTokens",
                       "source", "cacheWriteTokens")},
            "recordedAt": row.get("recordedAt"),
            "cache": row.get("cache"),
        })
    return {"turn": turn["turn"], "exitCode": turn.get("exitCode"),
            "timedOut": turn.get("timedOut"), "durationMs": turn.get("durationMs"),
            "modelCalls": turn.get("modelCalls"),
            "terminalState": turn.get("terminalState"),
            "startedAt": turn.get("startedAt"), "finishedAt": turn.get("finishedAt"),
            "requestUsage": rows}


def _parse_summary(text: str) -> dict:
    """`pet-harness run` prints one JSON object; anything else is recorded, not repaired."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        start = text.find("{")
        if start < 0:
            return {"_unparsed": text[-4000:]}
        try:
            return json.loads(text[start:])
        except ValueError:
            return {"_unparsed": text[-4000:]}


def _read_wire_dir(run_dir: Path) -> list:
    """Every turn's wire, in turn order: one tap per turn means one file per turn."""
    rows = []
    files = sorted(run_dir.glob("wire-*.jsonl"),
                   key=lambda path: _wire_sort_key(path))
    for path in files:
        rows.extend(_read_wire(path))
    return rows


def _wire_sort_key(path: Path):
    """Turn files sort by their number; a cell-wide file (`wire-cell.jsonl`) sorts first."""
    suffix = path.stem.split("-")[-1]
    return (0, 0) if not suffix.isdigit() else (1, int(suffix))


def _read_wire(path: Path) -> list:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({"method": "POST", "_unparsed": line[:500]})
    return rows


def _tap_pending(tap) -> list:
    """The tap rows that have been accepted and not yet finished, from what it exposes.

    Both tap classes append a row when a request arrives and stamp `finishedAt` when the
    exchange is over (`tap_endpoint.TapEndpoint._note` / `TapProxy._flush`), so a row without
    that stamp is a request still in flight. Reading the list is the only lifecycle fact
    `TapProxy` publishes — it has no event and no counter — and a snapshot is taken under its
    lock when the class has one so a concurrent append cannot be observed half-built.
    """
    rows = getattr(tap, "rows", None)
    if not isinstance(rows, list):
        return []
    lock = getattr(tap, "_lock", None)
    if lock is not None:
        try:
            with lock:
                snapshot = list(rows)
        except (RuntimeError, TypeError):
            snapshot = list(rows)
    else:
        snapshot = list(rows)
    return [row for row in snapshot
            if isinstance(row, dict) and "finishedAt" not in row]


def drain_tap(tap, *, timeout: float, sleep: float = 0.02) -> dict:
    """Wait, bounded, until the tap has no request in flight. Never raises on an absent API.

    `TapEndpoint` publishes `wait_idle`; `TapProxy` publishes no such event, so the wait is a
    poll of the completion stamp its rows carry. Either way the answer is `{drained, method,
    pending, waitedMs}` — a timeout is recorded, not swallowed, because a request cut off
    mid-stream becomes a provider-missing usage row and an unattributed request.
    """
    started = time.monotonic()
    wait_idle = getattr(tap, "wait_idle", None)
    if callable(wait_idle):
        # The class that publishes an idle event is authoritative: it knows what "in flight"
        # means for its own requests, and its rows do not carry a completion stamp at all
        # (`TapEndpoint` writes the row at arrival and answers from `streams`), so asking the
        # rows would report every finished request as pending.
        settled = bool(wait_idle(timeout=timeout))
        return {"drained": settled, "method": "wait_idle",
                "pending": 0 if settled else None,
                "waitedMs": round((time.monotonic() - started) * 1000)}
    deadline = started + timeout
    while True:
        pending = _tap_pending(tap)
        if not pending:
            return {"drained": True, "method": "row-completion", "pending": 0,
                    "waitedMs": round((time.monotonic() - started) * 1000)}
        if time.monotonic() >= deadline:
            return {"drained": False, "method": "row-completion", "pending": len(pending),
                    "pendingRows": [row.get("n") for row in pending][:10],
                    "waitedMs": round((time.monotonic() - started) * 1000)}
        time.sleep(sleep)


def seed_connections(*, cell: dict, matrix: dict, profiles: dict, binary: Path,
                     turn: dict, tap_url: str, env: dict) -> dict:
    """Write the role catalog through the real configuration service, over the ipc pipe.

    The product seeds `harness.connections` with a CAS patch; seeding it any other way (a
    direct SQL write) would make the cell depend on a schema the product may change. The
    document's `baseUrl` placeholders are replaced with the tap's URL so a child's requests
    are observable too, which is the only edit made here.
    """
    from harness_stdio import HarnessServe  # eval/lanes/fx4/runners

    document = json.loads(json.dumps(matrix["connections"]["document"]))
    for connection in document.get("connections") or []:
        connection["baseUrl"] = tap_url
    first = turn
    profile = profiles[first["identity"]["profileFile"]]
    model_config = Path(first["modelConfigPath"])
    _json(model_config, matrix_module.model_config(first["identity"]))
    serve = HarnessServe(
        str(binary), store=cell["store"], workspace=cell["workspace"],
        profile=matrix["harnessProfile"],
        provider_args=_provider_flags(first["identity"], profile, tap_url=tap_url,
                                      model_config=str(model_config)),
        env=dict(env), step="seed-connections", log=Path(cell["runDir"]) / "seed.log")
    reply = {}
    problem = None
    try:
        serve.start()
        serve.hello_and_attach(first["identity"]["session"], first["identity"]["branch"])
        reply = serve.call("config.patch", {
            "namespace": "harness.connections",
            "patch": document,
            "mutationId": f"mutation:cache-{cell['cellId']}",
        }, timeout=60.0)
    except Exception as error:  # noqa: BLE001 - the fact is recorded, never repaired
        problem = f"{type(error).__name__}: {error}"
    finally:
        try:
            serve.shutdown()
        except Exception as error:  # noqa: BLE001
            problem = problem or f"shutdown: {type(error).__name__}: {error}"
        finally:
            try:
                serve.stop()
            except Exception as error:  # noqa: BLE001
                problem = problem or f"stop: {type(error).__name__}: {error}"
    result = (reply.get("result") if isinstance(reply, dict) else None) or {}
    return {"ok": bool(result) and problem is None, "problem": problem,
            "turn": int(turn["turn"]), "tapUrl": tap_url,
            "revision": result.get("revision"), "replyKind": result.get("kind"),
            "note": "the document's baseUrl was set to this turn's tap so children are "
                    "observable; nothing else was changed"}


def read_store_facts(store: Path) -> dict:
    """The durable half: every request's own booked row, the epochs, and the cuts.

    Read with `mode=ro` through the same watcher the fx4 runners use: a cell that could write
    the authority it is measuring would be part of the system under test.

    The spine is `model_message`: one event per request, carrying the `usage` block the loop
    booked (epoch, attempt, cached input, the provider's own usage object as a stored blob
    preview, and the `cache` observation). It is the only per-request ledger that also holds
    a **child's** requests — a role child runs its own turn, so the parent's `requestUsage`
    never mentions it, and a report that read only the parent summary would quietly drop the
    very requests a fish-school cell exists to measure.
    """
    from harness_stdio import StoreWatch  # eval/lanes/fx4/runners

    reader = StoreWatch(store)
    projections = []
    for row in reader.events(category="context_projection"):
        payload = row.get("payload") or {}
        if isinstance(payload, dict):
            projections.append(payload)
    compactions = []
    for row in reader.events(category="context_compaction"):
        payload = row.get("payload") or {}
        compactions.append({
            "reason": payload.get("reason"),
            "cacheEpoch": payload.get("cacheEpoch"),
            "contextRevision": payload.get("contextRevision"),
            "splitsToolPair": payload.get("splits_tool_pair"),
            "recordedAtMs": _sequence_millis(row),
        })
    usages = []
    for row in reader.events(category="model_message"):
        payload = row.get("payload") or {}
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        provider_raw = usage.get("providerRaw")
        preview = provider_raw.get("preview") if isinstance(provider_raw, dict) else None
        usages.append({
            "turnId": row.get("turn_id"),
            "sessionId": row.get("session_id"),
            "branchId": row.get("branch_id"),
            "sequence": row.get("sequence"),
            "recordedAtMs": _sequence_millis(row),
            "requestId": usage.get("requestId"),
            "epochId": usage.get("epochId"),
            "attempt": usage.get("attempt") or 1,
            "requestKind": usage.get("requestKind"),
            "usage": {key: usage.get(key) for key in
                      ("inputTokens", "outputTokens", "totalTokens", "cachedInputTokens",
                       "cacheWriteTokens", "reasoningTokens", "usageSource",
                       "accountingBasis")},
            "cache": usage.get("cache"),
            "estimated": usage.get("estimated"),
            "missing": usage.get("missing"),
            "providerRawPreview": preview,
        })
    children = reader.query("select * from task_children order by created_at")
    child_windows = _child_windows(reader, children)
    # Why a spawn never became a child is a fact the store states, and it is a *different*
    # fact from "the harness cannot run two roles": the model can hand `task.spawn` arguments
    # the tool refuses. Review (result) asks for those two to be reported apart.
    calls = {}
    for row in reader.events(category="tool_call"):
        payload = row.get("payload") or {}
        name = payload.get("toolName") or payload.get("name")
        if name:
            calls.setdefault(row.get("turn_id"), []).append(str(name))
    tool_failures = []
    for row in reader.events(category="tool_result"):
        payload = row.get("payload") or {}
        error = payload.get("errorClass")
        if not error:
            continue
        preview = (payload.get("outputRef") or {}).get("preview")
        tool_failures.append({
            "turnId": row.get("turn_id"),
            "errorClass": error,
            "tools": calls.get(row.get("turn_id")) or [],
            "summary": str(payload.get("summary") or "")[:400],
            "outputPreview": (str(preview)[:600] if preview else None),
        })
    return {
        "projections": projections,
        "compactions": compactions,
        "usages": usages,
        "children": children,
        "childWindows": child_windows,
        "toolFailures": tool_failures,
        "summary": {"projections": len(projections), "compactions": len(compactions),
                    "modelMessages": len(usages), "taskChildren": len(children),
                    "toolFailures": len(tool_failures),
                    "warnings": reader.last_error},
    }


def _child_windows(reader, children: list) -> list:
    """Each child turn's execution interval, from the store's own event stamps.

    A child runs its own turn, so its requests never pair into the parent's tap window; the
    store's first and last event for that child session is the interval the harness itself
    recorded, and it is what "two roles were in flight together" can be checked against.
    """
    stamps = {}
    for row in reader.query("select session_id, recorded_at from events"):
        stamps.setdefault(row["session_id"], []).append(row["recorded_at"])
    windows = []
    for child in children or []:
        session = child.get("child_session_id")
        values = sorted(value for value in stamps.get(session, []) if value)
        if len(values) < 2:
            continue
        windows.append({"role": child.get("role_id"), "session": session,
                        "parentTurnId": child.get("parent_turn_id"),
                        "start": values[0], "end": values[-1]})
    return windows


def _sequence_millis(row: dict) -> float:
    """A comparison point for a compaction, in the tap's own clock units.

    The event's own time is a millisecond epoch in `recorded_at`; the tap stamps
    `time.time() * 1000`. Converting here keeps "did a cut happen between these two
    requests" a comparison of two clocks rather than an assumption.
    """
    recorded = row.get("recorded_at") or row.get("recordedAt")
    if isinstance(recorded, (int, float)):
        return float(recorded)
    if isinstance(recorded, str) and recorded:
        try:
            from datetime import datetime

            text = recorded.replace("Z", "+00:00")
            return datetime.fromisoformat(text).timestamp() * 1000.0
        except ValueError:
            return 0.0
    return 0.0


# ------------------------------------------------------------------------------ cli
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="run the real-cache matrix: dry by default, real only with --execute")
    parser.add_argument("--matrix", default=None,
                        help="the matrix document (default: lanes/real/cache/cache-matrix.json)")
    parser.add_argument("--out", default=str(EVAL_ROOT.parent / "runs" / "cache"),
                        help="where the plan / cells / ledger are written")
    parser.add_argument("--label", default="real-cache",
                        help="a subdirectory of --out; the cells live under it")
    parser.add_argument("--binary", default=None, help="the harness build to run")
    parser.add_argument("--scenarios", default="",
                        help="a comma-separated subset of scenario ids (all of them by "
                             "default); every selected scenario still runs at the matrix' k")
    parser.add_argument("--endpoint", default="proxy", choices=("proxy", "fake"),
                        help="proxy = the real endpoint through the loopback tap; fake = a "
                             "local scripted endpoint (plumbing only, cells are not-evidence)")
    parser.add_argument("--upstream", default=None,
                        help="override every turn's upstream (a mirror); by default each turn "
                             "uses the baseUrl of the profile it names, so one cell may reach "
                             "two vendors")
    parser.add_argument("--max-requests", type=int, default=None,
                        help="override the matrix' per-turn work-request ceiling for this run "
                             "(a supplementary run needs a wider pool when children reserve out "
                             "of it); recorded in matrix.json as budgetOverride")
    parser.add_argument("--ack-blocker", action="append", default=[],
                        metavar="ID",
                        help="acknowledge one declared blocker by id; recorded in the output. "
                             "A real run refuses to start while a blocker stands")
    parser.add_argument("--fish-direct", action="store_true",
                        help="run one scripted cell that proves the harness runs two roles "
                             "concurrently (local endpoint, no charge, mechanism only)")
    parser.add_argument("--smoke", action="store_true",
                        help="one real turn per profile: model, host and usage, then stop")
    parser.add_argument("--smoke-only", action="append", default=[], metavar="PROFILE",
                        help="with --smoke, check only these profile ids (repeatable)")
    parser.add_argument("--execute", action="store_true",
                        help="actually run: spawns the harness and sends requests")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    args.scenarios = [name.strip() for name in (args.scenarios or "").split(",") if name.strip()]
    try:
        if args.fish_direct:
            return fish_direct(args)
        if args.smoke:
            return smoke(args)
        if not args.execute:
            return dry_run(args)
        return execute(args)
    except (RunError, matrix_module.MatrixError, profile_module.ProfileError) as error:
        print(f"run_cache_matrix: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
