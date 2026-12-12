"""The cache matrix as data, and the one place a turn's identity is decided.

Task 3 of `CACHE-CORRECTNESS-IMPLEMENTATION-2026-11-22.md` asks for a real GPT/DeepSeek
pairing over seven situations: same-role append, a task change, a role change, a model
change, a permission/tool change, a continuation after compaction, and a fish-school parent
with concurrent children — at k=3 for anything the report wants to compare.

That list is a claim about **identity**, so the matrix states identity, not prose: every
turn declares the keys it runs under (`profileFile`, `role`, `approval`, `execTier`,
`tools`, `contextWindow`, `maxOutputTokens`, `session`, `branch`), and every turn after the
first declares which of those keys it is *supposed* to move (`transition.changes`). This
module is what turns that declaration into (a) a checked fact and (b) a command line:

* `identity_deltas` recomputes the differences from the declarations and refuses a matrix
  whose prose and data disagree — a `model-switch` cell that also flips the approval is
  comparing two things at once, and the resulting number could not be attributed.
* `build_argv` produces the exact `pet-harness run` argv for one turn. Nothing in it is
  invented at call time except the tap's own loopback URL, which does not exist before the
  tap starts; the plan records that as a stated placeholder so a dry run can be compared
  with a real one.

Two rules this module keeps, because a violation would make the report wrong rather than
merely incomplete:

* a credential is a **name**. The key reaches the harness through `--api-key-env`, the
  value through the child's environment (put there by `eval/tools/provider_env.py`), and no
  function here reads or returns a value.
* the matrix never states an expected hit rate. `transition.expected` is about local
  identity (`append`, `identity-change`, `compaction`); what the supplier cached is read
  from its own response and can only ever be `unknown`, `0`, or a number.
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL_ROOT = HERE.parents[1]
REPO_ROOT = EVAL_ROOT.parent
CACHE_DIR = HERE / "cache"
DEFAULT_MATRIX = CACHE_DIR / "cache-matrix.json"

#: What a substitution looks like before the run exists. A `<...>` spelling is refused by
#: `pet-harness` if it ever reaches the wire, so a plan can never be mistaken for a run.
TAP_PLACEHOLDER = "{tap}"

#: The one turn shape the harness reads (`payload.context`, version `assistant-context-v1`).
CONTEXT_VERSION = "assistant-context-v1"

#: Minimum independent repetitions for a comparison the report draws a conclusion from.
#: `k = 1` is a link sample: it proves the chain works, not how often anything happens.
MIN_K = 3

TRANSITIONS = ("append", "identity-change", "compaction")

#: Identity keys a turn may set, and the ones a transition may name.
TURN_KEYS = frozenset(
    {"turn", "task", "transition", "profileFile", "role", "session", "branch", "approval",
     "execTier", "tools", "contextWindow", "maxOutputTokens", "taskChildren",
     "paddingChars", "model", "note", "verification"}
)

#: `tools` is a two-state fact in this build: the production table, or the production table
#: plus the test surface (`--test-tools`). Naming the flag here keeps the argv builder and
#: the identity comparison reading the same vocabulary.
TOOL_MODES = {"production": [], "with-test-tools": ["--test-tools"]}

APPROVALS = ("ask", "allow", "deny")
EXEC_TIERS = ("read-only", "workspace", "host-auto")


#: The states a declared blocker may hold. `closed` and `eval-misobservation` are both
#: "does not stand"; the second one is the honest spelling of "the product was right and this
#: matrix was wrong about it".
BLOCKER_STATES = ("open", "closed", "eval-misobservation")
CLOSED_STATES = ("closed", "eval-misobservation")


class MatrixError(ValueError):
    """The matrix cannot be used as written (a refusal, not a verdict about a run)."""


# --------------------------------------------------------------------------- loading
def load_matrix(path=None) -> dict:
    """The matrix document, validated. A problem is named, never repaired."""
    matrix_path = Path(path) if path else DEFAULT_MATRIX
    try:
        document = json.loads(matrix_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise MatrixError(f"{matrix_path} is not readable JSON ({error})") from error
    problems = validate_matrix(document)
    if problems:
        raise MatrixError(f"{matrix_path}: " + "; ".join(problems))
    document["_path"] = str(matrix_path)
    return document


#: How a turn's own work can be judged. `artifacts` needs the turn to have written something;
#: `command` runs a process and reads its exit code.
VERIFICATION_MODES = ("artifacts", "command")


def _turn_verification_problems(where: str, verification) -> list:
    """Everything wrong with a turn-level verification block."""
    if not isinstance(verification, dict):
        return [f"{where}: verification must be an object"]
    problems = []
    mode = verification.get("mode")
    if mode not in VERIFICATION_MODES:
        problems.append(f"{where}: verification.mode {mode!r} is not one of "
                        f"{list(VERIFICATION_MODES)}")
    if mode == "command":
        command = verification.get("command")
        if not isinstance(command, list) or not command or not all(
                isinstance(item, str) and item for item in command):
            problems.append(f"{where}: a command verification needs a non-empty argv")
        for forbidden in ("artifacts", "paths"):
            if verification.get(forbidden) is not None:
                problems.append(f"{where}: {forbidden} cannot be combined with mode "
                                f"'command'")
    if mode == "artifacts":
        for forbidden in ("command", "expectExitCode", "cwd"):
            if verification.get(forbidden) is not None:
                problems.append(f"{where}: {forbidden} cannot be combined with mode "
                                f"'artifacts'")
    return problems


def _resolved_turn(matrix: dict, turn: dict) -> dict:
    """A turn with the matrix defaults folded in — the shape everything else reads."""
    defaults = matrix["defaults"]
    merged = dict(defaults)
    for key in ("profileFile", "role", "session", "branch", "approval", "execTier",
                "tools", "taskChildren", "contextWindow", "maxOutputTokens"):
        if key in turn:
            merged[key] = turn[key]
    merged["turn"] = int(turn["turn"])
    merged["task"] = str(turn["task"])
    merged["transition"] = turn.get("transition")
    merged["paddingChars"] = int(turn.get("paddingChars") or 0)
    if turn.get("model"):
        merged["model"] = str(turn["model"])
    return merged


def profile_for(matrix: dict, turn: dict):
    """The eval profile a turn runs under, resolved from `profileFile`.

    Imported here rather than at module import so a caller that only wants the matrix
    (a test that checks identity arithmetic) does not need the profile tree.
    """
    from eval import profile as profile_module

    try:
        return profile_module.load_profile(turn["profileFile"])
    except profile_module.ProfileError as error:
        raise MatrixError(f"profile {turn['profileFile']!r}: {error}") from error


def turn_identity(matrix: dict, scenario: dict, turn: dict) -> dict:
    """The identity variables of one turn, as they will be pointed at a cache domain.

    `adapter` is the provider string the harness is handed, `model` its model id. The
    endpoint and the credential's name are **not** identity: the epoch is derived from
    `providerId` + `modelId` + role + session + branch + tool schema + stable bytes
    (`crates/pet-context/src/lib.rs`, `epoch_id`), so a base-URL-only change that the
    report must know about is recorded as `endpointHint` for the reader, not as a key that
    pretends to move the epoch.
    """
    resolved = _resolved_turn(matrix, turn)
    profile = profile_for(matrix, resolved)
    identity = {
        "profileFile": resolved["profileFile"],
        "adapter": profile.provider,
        "model": resolved.get("model") or profile.model,
        "role": resolved["role"] or "",
        "session": resolved["session"],
        "branch": resolved["branch"],
        "approval": resolved["approval"],
        "execTier": resolved["execTier"],
        "tools": resolved["tools"],
        "contextWindow": int(resolved["contextWindow"]),
        "maxOutputTokens": int(resolved["maxOutputTokens"]),
    }
    return identity


def identity_deltas(matrix: dict, scenario: dict) -> list:
    """For every turn after the first: the keys that moved, declared and recomputed.

    `holds` is `None` for the first turn (there is no predecessor). For the rest it is
    `sorted(declared) == sorted(actual)` — the check that makes "this cell only changes the
    model" a fact about the matrix rather than a hope about the command line.
    """
    keys = list(matrix["identityKeys"])
    rows = []
    previous = None
    for turn in scenario["turns"]:
        identity = turn_identity(matrix, scenario, turn)
        declared = (turn.get("transition") or {}).get("changes")
        row = {"turn": int(turn["turn"]), "identity": identity, "declared": None,
               "actual": [], "holds": None,
               "expected": (turn.get("transition") or {}).get("expected")}
        if previous is not None:
            actual = sorted(key for key in keys if identity[key] != previous[key])
            row["declared"] = sorted(declared or [])
            row["actual"] = actual
            row["holds"] = row["declared"] == actual
        rows.append(row)
        previous = identity
    return rows


# ------------------------------------------------------------------------ validation
def validate_matrix(document: dict) -> list:
    """Everything wrong with a matrix document, as a list rather than a first failure."""
    problems = []
    if not isinstance(document, dict):
        return ["the matrix is not a JSON object"]
    for key in ("matrixId", "version", "k", "defaults", "identityKeys", "budgets",
                "scenarios", "harnessProfile", "binary", "blockers"):
        if key not in document:
            problems.append(f"{key} is missing")
    if problems:
        return problems
    k = document.get("k")
    if not isinstance(k, int) or k < MIN_K:
        problems.append(f"k is {k!r}; a comparison needs at least {MIN_K} independent "
                        "repetitions (k=1 is a link sample, not a measurement)")
    budgets = document.get("budgets") or {}
    for key in ("maxRequests", "maxTokens", "wallClockMs", "processTimeoutSeconds",
                "maxTotalRequests"):
        if not isinstance(budgets.get(key), int) or budgets[key] <= 0:
            problems.append(f"budgets.{key} is not a positive integer")
    for blocker in document.get("blockers") or []:
        for field in ("id", "what", "blocks", "owner", "state"):
            if not str(blocker.get(field) or "").strip():
                problems.append(f"blocker {blocker.get('id')!r} has no {field}")
        state = str(blocker.get("state") or "")
        if state and state not in BLOCKER_STATES:
            problems.append(f"blocker {blocker.get('id')!r}: state {state!r} is not one of "
                            f"{list(BLOCKER_STATES)}")
        if state in CLOSED_STATES:
            for field in ("closedBy", "evidence"):
                if not blocker.get(field):
                    problems.append(f"blocker {blocker.get('id')!r} is {state!r} without "
                                    f"{field}: a closure is a claim with a reference")
    keys = document.get("identityKeys") or []
    if "model" not in keys or "role" not in keys:
        problems.append("identityKeys must name `model` and `role`: those are the axes the "
                        "report attributes a change to")
    known = set(TURN_KEYS)
    defaults = document.get("defaults") or {}
    for name in ("profileFile", "approval", "execTier", "tools"):
        if name not in defaults:
            problems.append(f"defaults.{name} is missing")
    seen = set()
    for scenario in document.get("scenarios") or []:
        scenario_id = scenario.get("id")
        if not scenario_id:
            problems.append("a scenario has no id")
            continue
        if scenario_id in seen:
            problems.append(f"scenario {scenario_id!r} appears twice")
        seen.add(scenario_id)
        turns = scenario.get("turns") or []
        if not turns:
            problems.append(f"{scenario_id}: no turns")
            continue
        if int(turns[0]["turn"]) != 1:
            problems.append(f"{scenario_id}: the first turn must be turn 1")
        if turns[0].get("transition"):
            problems.append(f"{scenario_id}: turn 1 has no predecessor, so it cannot "
                            "declare a transition")
        for turn in turns:
            if turn.get("verification") is not None:
                problems.extend(_turn_verification_problems(
                    f"{scenario_id} turn {turn.get('turn')}", turn["verification"]))
            unknown = sorted(set(turn) - known)
            if unknown:
                problems.append(f"{scenario_id} turn {turn.get('turn')}: unknown keys "
                                f"{unknown}")
            if not str(turn.get("task") or "").strip():
                problems.append(f"{scenario_id} turn {turn.get('turn')}: empty task")
            transition = turn.get("transition")
            if turn.get("turn") == 1 or transition is None:
                continue
            expected = transition.get("expected")
            if expected not in TRANSITIONS:
                problems.append(f"{scenario_id} turn {turn.get('turn')}: transition "
                                f"expected {expected!r} is not one of {list(TRANSITIONS)}")
            if not isinstance(transition.get("changes"), list):
                problems.append(f"{scenario_id} turn {turn.get('turn')}: transition "
                                "changes must be a list (empty when the identity must not move)")
            if expected == "append" and transition.get("changes"):
                problems.append(f"{scenario_id} turn {turn.get('turn')}: an append cannot "
                                "change identity keys")
            if expected == "identity-change" and not transition.get("changes"):
                problems.append(f"{scenario_id} turn {turn.get('turn')}: an identity change "
                                "must name the keys that moved")
            if expected == "compaction" and transition.get("changes"):
                problems.append(f"{scenario_id} turn {turn.get('turn')}: compaction is a "
                                "content cut; it does not move identity keys")
        if not isinstance(scenario.get("endpointChangesPerTurn"), bool):
            problems.append(f"{scenario_id}: endpointChangesPerTurn must be true or false — the "
                            "tap's own port is part of the endpoint identity, so this is a "
                            "matrix decision, not a runner detail")
        elif scenario.get("endpointChangesPerTurn"):
            stable = [turn for turn in turns
                      if (turn.get("transition") or {}).get("expected") in ("append",
                                                                             "compaction")]
            if stable:
                problems.append(f"{scenario_id}: a turn that must keep its identity "
                                f"(turn {stable[0].get('turn')}) cannot take a new tap per turn; "
                                "the port is part of the endpoint the epoch names")
        requires = scenario.get("requires") or []
        for requirement in requires:
            if requirement not in ("fish-school", "compaction"):
                problems.append(f"{scenario_id}: unknown requirement {requirement!r}")
    # The declared axes are checked against the declarations themselves: a cell whose turns
    # also move an undeclared key would attribute two causes to one number.
    for scenario in document.get("scenarios") or []:
        try:
            rows = identity_deltas(document, scenario)
        except MatrixError as error:
            problems.append(f"{scenario.get('id')}: {error}")
            continue
        except (KeyError, TypeError) as error:
            problems.append(f"{scenario.get('id')}: {type(error).__name__}: {error}")
            continue
        for row in rows:
            if row["holds"] is not False:
                continue
            extra = sorted(set(row["actual"]) - set(row["declared"]))
            missing = sorted(set(row["declared"]) - set(row["actual"]))
            detail = []
            if extra:
                detail.append(f"also moves {extra}")
            if missing:
                detail.append(f"does not move {missing}")
            problems.append(f"{scenario['id']} turn {row['turn']}: declared "
                            f"{row['declared']} but the turn " + " and ".join(detail))
    return problems


# ------------------------------------------------------------------- turn documents
def padding_block(chars: int) -> str:
    """A deterministic filler transcript of roughly `chars` characters.

    Compaction is triggered by size, so a cell that must observe a compaction needs a
    conversation that is genuinely too large rather than a flag that says so. The block is
    generated, numbered and free of timestamps: two cells with the same number of chars
    carry the same bytes, which is what makes the cell comparable across repetitions.
    """
    if chars <= 0:
        return ""
    lines = []
    total = 0
    index = 0
    while total < chars:
        index += 1
        line = (f"[pad {index:05d}] this line is filler kept only to make the transcript "
                f"large enough for a compaction to be necessary; it says nothing.\n")
        lines.append(line)
        total += len(line)
    return "".join(lines)


def turn_task_text(matrix: dict, turn: dict) -> str:
    """This turn's request, with the cell's own padding in front of it when it declares any.

    Padding exists for one cell (`post-compaction`), and it has to be a **real message** for
    the assembler to be able to fold it: this build reads the session's transcript from the
    store (`canonical_history`), so text that lives only in a host-side `history` string is
    one message the compactor cannot split. Writing it into the turn's own request keeps the
    cut honest — the thing that gets folded is what the run actually said.
    """
    resolved = _resolved_turn(matrix, turn)
    pad = padding_block(resolved["paddingChars"])
    return f"{pad}{resolved['task']}" if pad else resolved["task"]


def task_document(matrix: dict, turn: dict) -> dict:
    """The `--task` JSON one turn is given.

    No `context.history`: the store already holds this session's transcript and the loop
    assembles the prompt from it, so a host transcript on top of that would send every past
    turn twice. The existing real lane (`lanes/fx1/run_scenario.py`) hands the harness the
    same three fields for the same reason.
    """
    resolved = _resolved_turn(matrix, turn)
    document = {
        "text": turn_task_text(matrix, turn),
        "sessionId": resolved["session"],
        "branchId": resolved["branch"],
    }
    # A turn with no verification can only end `delivered_unverified`, which the turn gate
    # (review P1-1) refuses as a pass — so every scenario states how its work is judged.
    # A turn may state its own verification: the `approval: deny` turn cannot write an artifact,
    # so it is judged by a command over the tree instead.
    verification = turn.get("verification") or matrix.get("turnVerification")
    if verification:
        document["verification"] = dict(verification)
    return document


def model_config(identity: dict) -> dict:
    """The `--model-config` document for one turn's model.

    The window and the output ceiling are declared, never defaulted: the harness refuses a
    model nobody declares, and a default invented here would be a number in the evidence
    that no caller stated.
    """
    return {"models": {identity["model"]: {
        "contextWindow": identity["contextWindow"],
        "maxOutputTokens": identity["maxOutputTokens"],
        "capabilities": {"imageInput": False, "toolCalling": True},
    }}}


def build_argv(*, matrix: dict, identity: dict, binary: str, store: str, workspace: str,
               task_path: str, model_config_path: str, tap_url: str, key_env: str,
               task_children: int = 0) -> list:
    """The exact `pet-harness run` argv for one turn.

    Order is fixed so a plan and a run can be compared token by token. `tap_url` is
    `TAP_PLACEHOLDER` in a plan; nothing else is ever substituted.
    """
    budgets = matrix["budgets"]
    argv = [
        str(binary), "run",
        "--root", str(store),
        "--workspace", str(workspace),
        "--profile", matrix["harnessProfile"],
        "--provider", identity["adapter"],
        "--model", identity["model"],
        "--base-url", str(tap_url),
        "--api-key-env", key_env,
        "--model-config", str(model_config_path),
        "--task", str(task_path),
        "--max-requests", str(int(budgets["maxRequests"])),
        "--max-tokens", str(int(budgets["maxTokens"])),
        "--max-wall-clock-ms", str(int(budgets["wallClockMs"])),
        "--approval", identity["approval"],
        "--exec-tier", identity["execTier"],
        *TOOL_MODES[identity["tools"]],
    ]
    if task_children:
        argv.extend(["--task-children", str(int(task_children))])
    return argv


def transcript_turn(question: str, answer: str, *, limit: int = 4000) -> str:
    """One turn of the host's transcript, in the shape the next turn's history carries."""
    text = (answer or "").strip()
    if len(text) > limit:
        text = text[:limit] + " …[truncated]"
    return f"user: {question.strip()}\nassistant: {text}"


# ----------------------------------------------------------------------------- plan
def credential_env_name(connection_id: str) -> str:
    """The variable a *connection's* key is read from, derived exactly as the harness does.

    `crates/pet-harness/src/provider_factory.rs::credential_env_name`:
    `PET_HARNESS_CONN_KEY_` + the first 8 bytes of
    SHA-256(`pet-harness/connection-credential/` + connectionId), uppercase hex. A role's
    child reads its key from here, never from the parent's variable — so a cell that seeds a
    role catalog needs this name in the child's environment, and the name is a fact this
    function can produce without reading any value.

    The derivation is checked rather than assumed: `eval/tests/test_cache_matrix.py` pins
    `conn:main` to the name the harness itself printed when it refused a child for want of
    that variable.
    """
    import hashlib

    digest = hashlib.sha256(b"pet-harness/connection-credential/" +
                            str(connection_id).encode("utf-8")).hexdigest()
    return "PET_HARNESS_CONN_KEY_" + digest[:16].upper()


def connection_key_envs(matrix: dict) -> dict:
    """`{connectionId: env name}` for every connection the matrix seeds."""
    document = (matrix.get("connections") or {}).get("document") or {}
    return {str(connection.get("connectionId")): credential_env_name(
                str(connection.get("connectionId")))
            for connection in document.get("connections") or []}


def _host_of(url) -> str | None:
    """The `netloc` of an endpoint, which is what a tap row's `upstreamUrl` can be compared to."""
    from urllib.parse import urlsplit

    if not url:
        return None
    parts = urlsplit(str(url))
    return parts.netloc or None


def declared_blockers(matrix: dict) -> list:
    """The blockers the matrix states about itself, each with what it blocks and its owner.

    Review P2-1: the epoch identity does not carry a connection or an endpoint, so two
    endpoints behind one adapter are one cache domain as far as the product's own key is
    concerned. That is a Task 1 correctness gap, not a measurement detail, and a real run must
    name it rather than route around it.
    """
    return [dict(blocker) for blocker in matrix.get("blockers") or []]


def unresolved_blockers(matrix: dict, acknowledged: list) -> list:
    """Blockers that still stand, after the states the matrix states and the acks a caller gave.

    A `closed` blocker (or one recorded as an eval-side misobservation) does not stand any
    more — it is closed by evidence, not by an acknowledgement, so no `--ack-blocker` is
    needed and none would help. An `open` one stands unless the caller names it.
    """
    given = {str(name) for name in (acknowledged or [])}
    return [blocker for blocker in declared_blockers(matrix)
            if str(blocker.get("state")) not in CLOSED_STATES
            and str(blocker.get("id")) not in given]


def blocker_summary(matrix: dict) -> dict:
    """`{state: count}` plus the ids, so a preflight line can be read without opening the file."""
    blockers = declared_blockers(matrix)
    by_state = {}
    for blocker in blockers:
        by_state.setdefault(str(blocker.get("state")), []).append(str(blocker.get("id")))
    return by_state


def planned_cells(matrix: dict, *, out_root, label: str) -> list:
    """Every cell the matrix implies, with its turns' identities and its documents' paths.

    A cell is one store, one workspace and one tap: `k` repetitions are `k` cells, because
    a repetition that shared a store would inherit the previous one's cache domain.
    """
    cells = []
    for scenario in matrix["scenarios"]:
        for repetition in range(1, int(matrix["k"]) + 1):
            cell_id = f"{scenario['id']}-r{repetition}"
            root = Path(out_root) / label / cell_id
            turns = []
            for turn in scenario["turns"]:
                identity = turn_identity(matrix, scenario, turn)
                resolved = _resolved_turn(matrix, turn)
                profile = profile_for(matrix, resolved)
                number = int(turn["turn"])
                turns.append({
                    "turn": number,
                    "cellId": cell_id,
                    "scenario": scenario["id"],
                    "repetition": repetition,
                    "identity": identity,
                    "role": resolved["role"],
                    "expectations": {
                        "model": identity["model"],
                        "endpointHost": _host_of(profile.base_url),
                        "profileFile": identity["profileFile"],
                    },
                    "taskChildren": int(resolved["taskChildren"]),
                    "paddingChars": int(resolved["paddingChars"]),
                    "taskPath": str(root / "run" / f"task-{number}.json"),
                    "modelConfigPath": str(root / "run" / f"model-config-{number}.json"),
                    "transition": turn.get("transition"),
                    "verification": turn.get("verification"),
                    "task": resolved["task"],
                })
            cells.append({
                "cellId": cell_id,
                "scenario": scenario["id"],
                "repetition": repetition,
                "root": str(root),
                "store": str(root / "store"),
                "workspace": str(root / "workspace"),
                "runDir": str(root / "run"),
                "requires": list(scenario.get("requires") or []),
                "endpointChangesPerTurn": bool(scenario.get("endpointChangesPerTurn")),
                "question": scenario.get("question"),
                "criterion": scenario.get("criterion"),
                "turns": turns,
            })
    return cells


def plan_document(matrix: dict, *, out_root, label: str, endpoint: str, binary: str,
                  k: int | None = None) -> dict:
    """The dry run: what would be executed, with every command line, and nothing spawned.

    `commands` is `{cellId: [argv, ...]}` with the tap's URL left as `TAP_PLACEHOLDER`.
    `identityDeltas` is the matrix's own claim about itself, recomputed — a reader can see
    "this cell changes only the model" without reading `build_argv`.
    """
    document = dict(matrix)
    if k is not None:
        document["k"] = int(k)
        problems = validate_matrix(document)
        if problems:
            raise MatrixError("; ".join(problems))
    cells = planned_cells(document, out_root=out_root, label=label)
    per_scenario = []
    for scenario in document["scenarios"]:
        per_scenario.append({"scenario": scenario["id"],
                             "title": scenario.get("title"),
                             "requires": list(scenario.get("requires") or []),
                             "cells": int(document["k"]),
                             "deltas": identity_deltas(document, scenario)})
    commands = {}
    for cell in cells:
        argv_rows = []
        for turn in cell["turns"]:
            profile = profile_for(document, {"profileFile": turn["identity"]["profileFile"]})
            argv_rows.append({
                "turn": turn["turn"],
                "argv": build_argv(
                    matrix=document, identity=turn["identity"], binary=binary,
                    store=cell["store"], workspace=cell["workspace"],
                    task_path=turn["taskPath"],
                    model_config_path=turn["modelConfigPath"],
                    tap_url=TAP_PLACEHOLDER, key_env=profile.credential_env,
                    task_children=turn["taskChildren"]),
                "apiKeyEnv": profile.credential_env,
                "transition": turn["transition"],
            })
        commands[cell["cellId"]] = argv_rows
    return {
        "matrixId": document["matrixId"],
        "matrixPath": document.get("_path") or str(DEFAULT_MATRIX),
        "label": label,
        "outRoot": str(out_root),
        "endpointMode": endpoint,
        "binary": binary,
        "k": int(document["k"]),
        "scenarios": per_scenario,
        "cells": cells,
        "commands": commands,
        "budgets": document["budgets"],
        "projected": projected_cost(document, cells),
        "connectionKeyEnvs": connection_key_envs(document),
        "blockers": declared_blockers(document),
        "resolvedAtRunTime": [
            "the tap's loopback base URL",
            "the credential's value (through the child's environment only)",
        ],
        "note": ("dry run: no provider resolved, no key read, no process spawned, no request "
                 "sent, nothing written outside the plan"),
    }


def projected_cost(document: dict, cells: list) -> dict:
    """The request ceiling the matrix would spend if every turn used its whole budget.

    Stated before a real run, not after: `maxRequests` is per turn, the wrap-up request the
    harness allows at its ceiling is one more, and a caller who authorizes a batch wants the
    upper bound rather than an average that assumes good behaviour.
    """
    per_turn = int(document["budgets"]["maxRequests"]) + 1
    turns = sum(len(cell["turns"]) for cell in cells)
    ceiling = turns * per_turn
    return {
        "turns": turns,
        "requestsPerTurnCeiling": per_turn,
        "requestsCeiling": ceiling,
        "maxTotalRequests": int(document["budgets"]["maxTotalRequests"]),
        "withinCeiling": ceiling <= int(document["budgets"]["maxTotalRequests"]),
        "note": ("one work request per `maxRequests` plus the wrap-up request a turn at its "
                 "ceiling may still make; a real run stops at `maxTotalRequests` regardless"),
    }
