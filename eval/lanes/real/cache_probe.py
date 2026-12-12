"""What a cache cell actually measured, and what may not be said about it.

A cache observation has three independent tracks, and a report is only honest if they stay
apart:

* **the provider's own response** (`wire.jsonl`). For a proxied run the tap reads the usage
  object out of the bytes the endpoint streamed back, so this is the supplier's statement —
  `prompt_tokens_details.cached_tokens` (OpenAI Chat), `prompt_cache_hit_tokens` /
  `prompt_cache_miss_tokens` (DeepSeek), `input_tokens_details.cached_tokens` (Responses).
  An absent spelling is `unknown`, never `0`: "nobody said" and "nothing was cached" are
  different facts, and only one of them belongs to the supplier.
* **the harness' own ledger** (`requestUsage` in each turn's summary, plus the durable
  `context_projection` records). This says which epoch a request was booked under and what
  stable bytes it carried — the product's claim about *itself*.
* **the bytes on the wire**, digested here. This is the only evidence that the prompt the
  endpoint received really was an extension of the previous one. A local digest proves
  whether we changed the prefix; it proves nothing about what was cached.

Where a number came from is recorded, never merged: `providerSource` is `tap` when the
supplier's own bytes carried the field, `harness-ledger` when only the product's parse of
that object is available (the scripted local endpoint writes no usage to the wire), and
`none` when neither said anything.

Failure classes are separate because they have different owners:

    infra-failure                  the run did not happen (no binary, no key, tap 5xx,
                                   a process that died before any request)
    local-prefix-broken            our own prompt broke a prefix we declared append-only
    local-identity-not-propagated  an identity change we declared (role/model/permission/
                                   tool) did not reach the epoch: two cache domains share
                                   one id
    local-identity-spurious-change an append declared identical moved the epoch for no
                                   identity reason
    provider-miss                  the prefix was intact and the endpoint reported cached=0
    unknown                        the endpoint reported no cache field at all
    not-exercised                  the precondition (a compaction, a child) never happened
    harness-failed                 the harness stopped itself: budget exhausted, cancelled,
                                   a clock, or a non-zero exit with no task verdict
    task-failed                    the turn ended in a terminal that says the work was not
                                   done or not judged (`failed`, `partial`, verification
                                   failed, `delivered_unverified`)

A cell's status is never "the product passed". The best a cell can be is `ok`, which means
"every turn ended successfully, this transition behaved as declared, and the supplier's
number, if any, was recorded".
"""
from __future__ import annotations

import json
import statistics

#: The estimator behind `lostPrefixTokensEstimate`. Named and versioned because the number
#: is ours: the provider never said what its cache lost, so a bare integer would read as a
#: measurement it is not (design §8.2).
ESTIMATOR_VERSION = "chars-div-4-jsonl-v1"
CHARS_PER_TOKEN = 4.0

#: Worst-wins order for a cell that has several transitions. A local defect outranks a
#: supplier miss because the local one is ours to fix.
STATUS_ORDER = ("infra-failure", "invalid-run", "harness-failed", "task-failed",
                "local-identity-not-propagated", "local-prefix-broken",
                "local-identity-spurious-change", "provider-miss", "unknown",
                "not-exercised", "not-evidence", "ok")

CLASSES = STATUS_ORDER

#: Per-protocol spellings of "this many input tokens came from the provider's cache".
#: `cached` is the hit count; `hit`/`miss` are DeepSeek's pair, which states the miss side
#: explicitly instead of leaving it to subtraction; `write` is a cache write (Anthropic),
#: which is not a hit and is kept in its own field.
PROTOCOL_CACHE_FIELDS = {
    "openai_chat": [("prompt_tokens_details.cached_tokens", "cached")],
    "responses": [("input_tokens_details.cached_tokens", "cached")],
    "deepseek": [("prompt_cache_hit_tokens", "hit"), ("prompt_cache_miss_tokens", "miss")],
    "anthropic_messages": [("cache_read_input_tokens", "cached"),
                           ("cache_creation_input_tokens", "write")],
    "gemini": [("cached_content_token_count", "cached")],
}

#: Usage `source` spellings the harness writes for "the provider told us".
MEASURED_SOURCES = ("provider_reported", "provider_stream_final", "provider_reported_stream")


class ProbeError(ValueError):
    """The evidence cannot be read as a cell (a refusal, not a verdict)."""


# ------------------------------------------------------------------ provider side
def _lookup(usage: dict, path: str):
    node = usage
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node if isinstance(node, (int, float)) and not isinstance(node, bool) else None


#: Terminal states that mean "the turn ended successfully". Anything else — including a state
#: this build does not know — blocks `ok`, because a cache sample is only a sample of a turn
#: that actually finished its work.
#: Request kinds composed over a frozen prompt instead of continuing the conversation. Their
#: epoch differs by construction, so they are never compared as an append.
NON_CONVERSATION_KINDS = ("compaction", "finalization")


SUCCESS_TERMINAL_STATES = ("delivered", "completed", "answered", "verified")

#: Terminal states and the owner of the failure they describe.
TERMINAL_OWNERS = {
    "delivered_unverified": (
        "task-failed",
        ("the answer was delivered but nothing judged the work, so the scenario never reached "
         "a verdict")),
    "failed": ("task-failed", "the turn ended failed"),
    "partial": ("task-failed", "the turn ended with partial results only"),
    "verification_failed": ("task-failed", "the independent verification failed"),
    "budget_exhausted": (
        "harness-failed",
        "the harness stopped itself at its request/token budget"),
    "cancelled": ("harness-failed", "the turn was cancelled"),
    "canceled": ("harness-failed", "the turn was cancelled"),
    "timeout": ("harness-failed", "the driver's clock ended the turn"),
    "timed_out": ("harness-failed", "the driver's clock ended the turn"),
}


def turn_outcome(turn: dict) -> dict:
    """Did this turn succeed, and if not, whose failure was it?

    A non-zero exit code alone is `harness-failed` only when the terminal does not already say
    something more specific: a turn that ends `delivered_unverified` exits 5 *because* nothing
    judged it, and naming that `task-failed` is the useful fact.
    """
    exit_code = turn.get("exitCode")
    state = str(turn.get("terminalState") or "")
    facts = {"turn": turn.get("turn"), "exitCode": exit_code, "terminalState": state or None}
    owner, why = TERMINAL_OWNERS.get(state, (None, None))
    if owner:
        return {**facts, "ok": False, "kind": owner, "why": why}
    if exit_code == 0 and state in SUCCESS_TERMINAL_STATES:
        return {**facts, "ok": True, "kind": None, "why": None}
    if exit_code == 0 and not state:
        return {**facts, "ok": False, "kind": "unknown",
                "why": "the turn exited 0 but stated no terminal state"}
    if exit_code == 0 and state not in SUCCESS_TERMINAL_STATES:
        return {**facts, "ok": False, "kind": "unknown",
                "why": f"terminal state {state!r} is not one this eval recognises"}
    if exit_code is None:
        return {**facts, "ok": False, "kind": "unknown",
                "why": "the turn recorded no exit code (it never ran, or it was killed)"}
    return {**facts, "ok": False, "kind": "harness-failed",
            "why": f"the harness exited {exit_code} without a task verdict"}


def turn_gate(turns: list) -> dict:
    """Every turn's outcome, and the worst owner among them."""
    outcomes = [turn_outcome(turn) for turn in turns or []]
    failed = [item for item in outcomes if not item["ok"]]
    for kind in ("harness-failed", "task-failed", "unknown", "infra-failure"):
        named = [item for item in failed if item["kind"] == kind]
        if named:
            return {"ok": False, "kind": kind, "turns": outcomes, "failed": named}
    return {"ok": True, "kind": None, "turns": outcomes, "failed": []}


def protocol_of(adapter: str, usage=None) -> str:
    """Which spelling family a response belongs to.

    The adapter the harness was handed is the first answer (`openai` → Chat Completions,
    which is what both shipped profiles speak). A DeepSeek endpoint is reached through the
    same adapter, so the *response shape* decides when it says more: an object carrying
    `prompt_cache_hit_tokens` is DeepSeek whatever the adapter was called.
    """
    usage = usage if isinstance(usage, dict) else {}
    if "prompt_cache_hit_tokens" in usage or "prompt_cache_miss_tokens" in usage:
        return "deepseek"
    if "input_tokens_details" in usage:
        return "responses"
    if "cache_read_input_tokens" in usage:
        return "anthropic_messages"
    if "cached_content_token_count" in usage:
        return "gemini"
    return {"openai": "openai_chat", "responses": "responses",
            "anthropic": "anthropic_messages", "gemini": "gemini"}.get(adapter, adapter or "")


def provider_cache(usage, *, protocol: str, source: str = "tap") -> dict:
    """What an endpoint said about its cache, and whether it said anything at all.

    `reported` is about the *field*, not the value: `reported: true, cachedInputTokens: 0`
    is a miss the supplier observed; `reported: false` is `unknown` and is excluded from
    every denominator that computes a ratio.
    """
    if not isinstance(usage, dict):
        return {"reported": False, "cachedInputTokens": None, "hitTokens": None,
                "missTokens": None, "writeTokens": None, "fields": [], "protocol": protocol,
                "source": "none", "track": source,
                "why": "no usage object reached this track"}
    found = {}
    fields = []
    for path, meaning in PROTOCOL_CACHE_FIELDS.get(protocol, []):
        value = _lookup(usage, path)
        if value is not None:
            found[meaning] = int(value)
            fields.append(path)
    cached = found.get("cached")
    if cached is None and found.get("hit") is not None:
        cached = found["hit"]
    reported = bool(fields)
    return {
        "reported": reported,
        "cachedInputTokens": cached,
        "hitTokens": found.get("hit"),
        "missTokens": found.get("miss"),
        "writeTokens": found.get("write"),
        "fields": fields,
        "protocol": protocol,
        "source": source if reported else "none",
        "why": None if reported else (f"no {protocol} cache field in the usage object "
                                      f"(keys: {sorted(usage)})"),
    }


def provider_facts(*, tap_usage, ledger_usage, protocol: str) -> dict:
    """The provider reading, preferring the supplier's own bytes and saying which it is."""
    from_tap = provider_cache(tap_usage, protocol=protocol, source="tap")
    if from_tap["reported"]:
        return from_tap
    from_ledger = provider_cache(ledger_usage, protocol=protocol, source="harness-ledger")
    if from_ledger["reported"]:
        from_ledger["why"] = ("the tap's row carried no usage object; this value is the "
                              "harness' own parse of the provider's usage object")
        return from_ledger
    return {**from_tap, "why": (from_tap.get("why") or "") +
            " / the harness ledger reported no cache field either"}


# --------------------------------------------------------------------- wire side
def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest_text(text: str) -> str:
    from eval import core

    return "sha256:" + core.sha256_hex(text.encode("utf-8"))


def request_fingerprint(body) -> dict:
    """What the endpoint received, digested by layer.

    Layer digests are what let the report say *which* layer moved: a system-prompt digest
    that changed while the messages did not is a different finding from a message that was
    rewritten. `combinedDigest` is the whole prompt (tools then messages) — the unit a
    provider actually caches.
    """
    body = body if isinstance(body, dict) else {}
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    system_parts = [m.get("content") for m in messages
                    if isinstance(m, dict) and m.get("role") == "system"]
    return {
        "model": body.get("model"),
        "messageCount": len(messages),
        "toolNames": [((t.get("function") or {}).get("name")
                       if isinstance(t, dict) else None) for t in tools],
        "systemDigest": _digest_text(_canonical(system_parts)),
        "toolsDigest": _digest_text(_canonical(tools)),
        "messagesDigest": _digest_text(_canonical(messages)),
        "combinedDigest": _digest_text(_canonical({"tools": tools, "messages": messages})),
        "stream": body.get("stream"),
    }


def estimate_tokens(chars: float) -> int:
    """Our own token estimate, for a number we may only ever call an estimate."""
    return round(float(chars) / CHARS_PER_TOKEN)


def prefix_relation(previous_body, body) -> dict:
    """Does `body` continue `previous_body`, and how much of it is new.

    A provider (OpenAI, DeepSeek) caches a *token prefix of the rendered prompt*, where the
    tools block comes before the messages. So the comparison is: identical tools, then an
    identical leading run of messages. Anything else is not an extension, whatever the
    message counts look like.

    `lostPrefixTokensEstimate` is the token estimate of the previous prompt's tail this
    prompt does not repeat — the part a cache could not have served. It is an estimate of
    *our* prefix, never a claim about what the supplier had stored.
    """
    previous = previous_body if isinstance(previous_body, dict) else {}
    current = body if isinstance(body, dict) else {}
    previous_messages = previous.get("messages") if isinstance(previous.get("messages"), list) else []
    current_messages = current.get("messages") if isinstance(current.get("messages"), list) else []
    previous_tools = previous.get("tools") if isinstance(previous.get("tools"), list) else []
    current_tools = current.get("tools") if isinstance(current.get("tools"), list) else []
    tools_same = _canonical(previous_tools) == _canonical(current_tools)
    common = 0
    for left, right in zip(previous_messages, current_messages):
        if _canonical(left) != _canonical(right):
            break
        common += 1
    extends = tools_same and common == len(previous_messages)
    shared_chars = sum(len(_canonical(m)) for m in previous_messages[:common])
    lost_chars = sum(len(_canonical(m)) for m in previous_messages[common:])
    return {
        "extends": extends,
        "toolsIdentical": tools_same,
        "commonMessages": common,
        "previousMessages": len(previous_messages),
        "currentMessages": len(current_messages),
        "sharedChars": shared_chars,
        "lostChars": lost_chars,
        "sharedTokensEstimate": estimate_tokens(shared_chars),
        "lostPrefixTokensEstimate": estimate_tokens(lost_chars),
        "estimatorVersion": ESTIMATOR_VERSION,
        "basis": "tools + leading messages, JSON-canonical, equal by value",
    }


# ------------------------------------------------------------------- store side
def _epoch_identity(projection: dict) -> dict:
    identity = (projection or {}).get("epochIdentity") or {}
    schema = identity.get("toolSchema") or {}
    return {
        "profileId": identity.get("profileId"),
        "provider": identity.get("provider"),
        "model": identity.get("model"),
        "roleId": identity.get("roleId"),
        "sessionId": identity.get("sessionId"),
        "branchId": identity.get("branchId"),
        "contextRevision": identity.get("contextRevision"),
        "toolSchemaDigest": schema.get("digest"),
        "toolNames": schema.get("toolNames"),
    }


def chain_of(identity: dict) -> str:
    """Which conversation a request belongs to: the parent's own, or a role child's.

    Two children of the same role in the same session share a chain on purpose — they are
    one cache domain, and pretending otherwise would hide a collision instead of reporting
    it. A request whose identity nobody recorded is `unattributed`, which is a fact about
    the evidence and never a guess about the role.
    """
    if not identity:
        return "unattributed"
    role = identity.get("roleId") or ""
    return f"child:{role}" if role else "parent"


# ------------------------------------------------------------------- assembly
def _turn_windows(turns: list) -> list:
    """Each turn's window, ending when its **tap** closed.

    Review P1-3: a child that is still streaming when its parent's process exits arrives after
    `finishedAt`. The tap outlives the process by the drain wait, so the window is the tap's
    life — otherwise a real concurrent child lands in no turn at all and the cell's two tracks
    stop closing.
    """
    windows = []
    for turn in turns or []:
        start = turn.get("startedAt")
        end = turn.get("tapClosedAt") or turn.get("finishedAt")
        windows.append({"turn": int(turn["turn"]), "start": start, "end": end})
    return windows


def _turn_for(received_at, windows: list):
    """Which turn a request arrived in, from the driver's own turn boundaries."""
    if received_at is None:
        return None
    for window in windows:
        start, end = window["start"], window["end"]
        if start is None:
            continue
        if start <= received_at and (end is None or received_at <= end):
            return window["turn"]
    return None


def _host_of(url) -> str | None:
    if not isinstance(url, str) or not url:
        return None
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return parts.netloc or None


def _prompt_tokens(wire_row) -> int | None:
    """What the endpoint said the request's input was — the one number both tracks share."""
    usage = (wire_row or {}).get("usage")
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens", "input_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _ledger_input_tokens(ledger_row) -> int | None:
    usage = (ledger_row or {}).get("usage") or {}
    value = usage.get("inputTokens")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _strict_pairs(ledger_turn: list, wire_turn: list) -> dict:
    """Pair this turn's ledger rows with its tap rows, and refuse to guess.

    The two tracks share exactly one value for one request: **the input token count the
    endpoint reported** (`prompt_tokens`/`input_tokens` on the wire, `usage.inputTokens` in the
    ledger — the same provider number, parsed twice). A pairing is accepted only when that
    number matches for exactly one row on each side; equal counts in a different order,
    duplicate counts, or a missing number all mean the correspondence is unproven.

    Review P1-3: "the counts are equal and both are in dispatch order" is an assumption, not a
    key. An unproven pair is reported as `unpaired` and takes part in no ratio and no `ok`.
    """
    rows = []
    if len(ledger_turn) != len(wire_turn):
        rows = [(row, None) for row in ledger_turn] + [(None, row) for row in wire_turn]
        # A retried request is N HTTP attempts and one logical row (`attempt` names the
        # ordinal). That is a fact worth naming: it explains a count mismatch without ever
        # being used to pair anything.
        tokens = {_prompt_tokens(row) for row in wire_turn if _prompt_tokens(row) is not None}
        return {"rows": rows, "basis": "count-mismatch",
                "why": f"the turn saw {len(wire_turn)} request(s) and the ledger booked "
                       f"{len(ledger_turn)}",
                "retrySuspected": bool(len(wire_turn) > len(ledger_turn) and len(tokens) <= 1
                                       and len(ledger_turn) == 1)}
    candidates = {}
    ambiguous = []
    missing = []
    for index, ledger_row in enumerate(ledger_turn):
        want = _ledger_input_tokens(ledger_row)
        if want is None:
            missing.append(index)
            continue
        matches = [position for position, wire_row in enumerate(wire_turn)
                   if _prompt_tokens(wire_row) == want]
        if len(matches) == 1:
            candidates[index] = matches[0]
        elif len(matches) > 1:
            ambiguous.append({"ledger": index, "wire": matches})
        else:
            missing.append(index)
    assigned = list(candidates.values())
    if ambiguous or len(set(assigned)) != len(assigned):
        return {"rows": ([(row, None) for row in ledger_turn]
                         + [(None, row) for row in wire_turn]),
                "basis": "inputTokens-ambiguous",
                "why": "a request's input token count matches more than one request on the "
                       "other track, so no correspondence is provable",
                "ambiguous": ambiguous[:5]}
    if len(candidates) != len(ledger_turn):
        return {"rows": ([(row, None) for row in ledger_turn]
                         + [(None, row) for row in wire_turn]),
                "basis": "inputTokens-incomplete",
                "why": "at least one request has no input token count on one of the tracks",
                "unmatchedLedgerRows": missing[:5]}
    taken = []
    for index, ledger_row in enumerate(ledger_turn):
        position = candidates[index]
        taken.append((ledger_row, wire_turn[position]))
    return {"rows": taken, "basis": "inputTokens-unique", "why": None}


def build_cell_evidence(*, cell: dict, turns: list, ledger_rows: list, wire_rows: list,
                        compactions: list, projections: list = (),
                        children: list = (), child_windows: list = (),
                        tool_failures: list = ()) -> dict:
    """One cell's evidence: the ledger is the spine, the tap is the cross-check.

    `ledger_rows` is one entry per `model_message` event (`read_store_facts`): every request
    the loop booked, **including a child's**, in event order, with its epoch, its usage and
    the provider's own usage object as the harness stored it. `wire_rows` are the tap's POST
    rows: the bytes the endpoint received and — for a proxied run — the supplier's usage as
    it arrived on the wire.

    Why the ledger is the spine: a role child runs its own turn, so the parent's
    `requestUsage` never mentions it. Pairing the tap against the parent's summary would drop
    exactly the requests a fish-school cell exists to measure, and would look like a clean
    alignment while doing it.

    Pairing is **per turn** and only when the two counts agree. Inside one turn the tap and
    the ledger are both in dispatch order, so index pairing is sound there; across turns it
    is not, and a child's request may arrive inside its parent's window. An unpaired request
    keeps its ledger facts and reports `pairing: unpaired` — its wire digest is not guessed,
    and its prefix fact comes from the durable assertion instead.
    """
    windows = _turn_windows(turns)
    turn_by_id = {turn.get("turnId"): int(turn["turn"]) for turn in turns
                  if turn.get("turnId")}
    # A `context_projection` payload is `{epochId, projection, assertion, ...}`: the identity
    # lives inside `projection` and the prefix verdict beside it. Keeping the payload here (or
    # the projection alone) loses one of the two, and the symptom is silent — every identity
    # field reads None and a role child is counted as the parent.
    by_epoch = {}
    for payload in projections or []:
        epoch = (payload or {}).get("epochId")
        if epoch:
            by_epoch.setdefault(epoch, []).append({
                "projection": (payload or {}).get("projection") or {},
                "assertion": (payload or {}).get("assertion") or {},
            })
    # Several requests share one epoch, and the *assertion* differs between them (it compares
    # against the previous request). Keeping only the first payload per epoch therefore threw
    # away every assertion after the first — which is exactly the one a restarted turn writes.
    # The projections are one per dispatched request in dispatch order, so they are consumed in
    # that order **and the count is checked**: an epoch whose projection count does not match
    # its ledger rows yields no assertion at all rather than a guessed one.
    counts = {}
    for row in ledger_rows or []:
        epoch = (row or {}).get("epochId")
        if epoch:
            counts[epoch] = counts.get(epoch, 0) + 1
    cursors = {}
    # The durable role snapshot of every child this cell spawned (`task_children`, F2): the
    # only place a child's role is a fact rather than a guess. A row written before the role
    # columns existed reads as unknown, never as the current directory's value.
    children_by_session = {row.get("child_session_id"): row for row in children or []}

    wire_by_turn = {}
    unattributed_wire = []
    for row in wire_rows or []:
        if not isinstance(row, dict) or row.get("method") not in (None, "POST"):
            continue
        body = row.get("body") or {}
        if not isinstance(body, dict) or not body.get("messages"):
            continue
        turn_number = _turn_for(row.get("receivedAt"), windows)
        if turn_number is None:
            unattributed_wire.append(row)
        else:
            wire_by_turn.setdefault(turn_number, []).append(row)

    ledger_by_turn = {}
    unattributed_ledger = []
    for row in ledger_rows or []:
        turn_number = turn_by_id.get(row.get("turnId"))
        if turn_number is None:
            turn_number = _turn_for((row.get("recordedAtMs") or 0) / 1000.0, windows)
        if turn_number is None:
            unattributed_ledger.append(row)
        else:
            ledger_by_turn.setdefault(turn_number, []).append(row)

    # The host each turn dialled, stated by the runner (it configured the tap). A turn that
    # states none leaves the host unknown, which is a fact the endpoint check reports.
    host_by_turn = {}
    for turn in turns or []:
        host_by_turn[int(turn["turn"])] = turn.get("tapUpstreamHost")
    adapter = _adapter_of(cell)
    requests = []
    unaligned = []
    # Two comparisons, both of them facts:
    #   `prefix`      — does this prompt extend the previous *conversation* request of its
    #                   chain? That is the append question, and it must skip compaction asks and
    #                   finalization answers (they are composed over a frozen prompt and, in the
    #                   finalization's case, carry no tool declarations at all).
    #   `prefixAdjacent` — does it extend the request sent immediately before it? That is the
    #                   intra-turn tool-round question, where the tail does move.
    previous_by_chain = {}
    previous_conversation = {}
    for turn_number in sorted(set(ledger_by_turn) | set(wire_by_turn)):
        ledger_turn = sorted(ledger_by_turn.get(turn_number) or [],
                             key=lambda row: row.get("recordedAtMs") or 0.0)
        wire_turn = wire_by_turn.get(turn_number) or []
        pairing = _strict_pairs(ledger_turn, wire_turn)
        if pairing["basis"] != "inputTokens-unique":
            unaligned.append({"turn": turn_number, "wireRequests": len(wire_turn),
                              "ledgerRequests": len(ledger_turn),
                              "pairingBasis": pairing["basis"],
                              "retrySuspected": bool(pairing.get("retrySuspected")),
                              "why": pairing["why"]})
        for position, (ledger_row, wire_row) in enumerate(pairing["rows"]):
            body = (wire_row or {}).get("body") or {}
            epoch = (ledger_row or {}).get("epochId")
            entry = None
            if epoch and len(by_epoch.get(epoch) or []) == counts.get(epoch):
                position = cursors.get(epoch, 0)
                entry = by_epoch[epoch][position]
                cursors[epoch] = position + 1
            # An epoch whose projections and ledger rows disagree keeps its identity (that is
            # per-epoch) and gets no assertion (that is per-request); `assertionPairing` says so.
            projection = (entry or {}).get("projection") or None
            assertion = (entry or {}).get("assertion") or {}
            identity = _request_identity(ledger_row, projection, children_by_session)
            provider_preview = _provider_preview(ledger_row)
            ledger_usage = (ledger_row or {}).get("usage") or {}
            tap_usage = (wire_row or {}).get("usage") \
                if isinstance((wire_row or {}).get("usage"), dict) else None
            protocol = protocol_of(adapter, tap_usage or provider_preview or ledger_usage)
            request = {
                "n": len(requests) + 1,
                "turn": turn_number,
                "indexInTurn": position,
                "chain": chain_of(identity),
                "identity": identity,
                "identitySource": "context_projection" if projection else "none",
                "assertionPairing": ("epoch-order" if entry else
                                     ("epoch-count-mismatch" if epoch else "no-epoch")),
                "epochId": epoch,
                "requestId": (ledger_row or {}).get("requestId"),
                "requestKind": (ledger_row or {}).get("requestKind"),
                "attempt": (ledger_row or {}).get("attempt"),
                "recordedAtMs": (ledger_row or {}).get("recordedAtMs"),
                "ledgerSource": (ledger_row or {}).get("source"),
                "usage": {
                    "inputTokens": ledger_usage.get("inputTokens"),
                    "outputTokens": ledger_usage.get("outputTokens"),
                    "totalTokens": ledger_usage.get("totalTokens"),
                    "cachedInputTokens": ledger_usage.get("cachedInputTokens"),
                    "source": ledger_usage.get("usageSource"),
                    "estimated": (ledger_row or {}).get("estimated"),
                    "missing": (ledger_row or {}).get("missing"),
                },
                "ledgerCache": (ledger_row or {}).get("cache"),
                "durablePrefix": _durable_prefix(assertion),
                "provider": provider_facts(tap_usage=tap_usage,
                                           ledger_usage=provider_preview or ledger_usage,
                                           protocol=protocol),
                # A pair needs **both** sides: a wire row with no ledger row is exactly as
                # unproven as a ledger row with no wire row.
                "pairing": "paired" if (ledger_row and wire_row) else "unpaired",
                "pairingBasis": pairing["basis"],
            }
            if wire_row is not None:
                request.update({
                    "wireN": wire_row.get("n"),
                    "status": wire_row.get("status"),
                    "receivedAt": wire_row.get("receivedAt"),
                    "finishedAt": wire_row.get("finishedAt"),
                    "latencyMs": (round((wire_row["finishedAt"] - wire_row["receivedAt"])
                                        * 1000.0, 1)
                                  if wire_row.get("finishedAt") and wire_row.get("receivedAt")
                                  else None),
                    "aborted": wire_row.get("aborted"),
                    "sseEvents": wire_row.get("sseEvents"),
                    "sawAuthorization": wire_row.get("sawAuthorization"),
                    "messageCount": len(body.get("messages") or []),
                    "fingerprint": request_fingerprint(body),
                    # `upstreamUrl` from the tap is the *path* it forwarded to, so it is kept
                    # as `upstreamPath`; the host is the turn's own configured upstream, which
                    # the runner states. Parsing a host out of a path yields "" and would make
                    # every real request look unproven (and every cell invalid) for no reason.
                    "upstreamPath": wire_row.get("upstreamUrl"),
                    "upstreamHost": host_by_turn.get(turn_number),
                })
                chain_key = request["chain"]
                adjacent = previous_by_chain.get(chain_key)
                conversation = previous_conversation.get(chain_key)
                request["prefixBasis"] = ("arrival-order" if chain_key == "unattributed"
                                          else "chain")
                request["prefixAdjacent"] = (prefix_relation(adjacent, body)
                                             if adjacent is not None else None)
                request["prefix"] = (prefix_relation(conversation, body)
                                     if conversation is not None else None)
                previous_by_chain[chain_key] = body
                if request.get("requestKind") not in NON_CONVERSATION_KINDS:
                    previous_conversation[chain_key] = body
            else:
                request.update({"wireN": None, "status": None, "receivedAt": None,
                                "finishedAt": None, "latencyMs": None, "aborted": None,
                                "sseEvents": None, "sawAuthorization": None,
                                "messageCount": None, "fingerprint": None,
                                "prefix": None, "prefixBasis": None,
                                "upstreamPath": None,
                                "upstreamHost": host_by_turn.get(turn_number)})
            requests.append(request)

    return {
        "cellId": cell["cellId"],
        "scenario": cell["scenario"],
        "repetition": cell["repetition"],
        "turns": turns,
        "requests": requests,
        "compactions": compactions,
        "childWindows": list(child_windows or []),
        "toolFailures": list(tool_failures or []),
        "alignment": {
            "turnWindows": len(windows),
            "ledgerRequests": len(ledger_rows or []),
            "wireRequests": len(wire_rows or []),
            "unattributedWireRequests": len(unattributed_wire),
            "unattributedLedgerRequests": len(unattributed_ledger),
            "unalignedTurns": unaligned,
            "pairedRequests": sum(1 for row in requests if row["pairing"] == "paired"),
            "aligned": (not unaligned and not unattributed_wire
                        and not unattributed_ledger),
            "why": None if (not unaligned and not unattributed_wire
                            and not unattributed_ledger) else (
                "the tap's requests and the durable ledger do not line up one to one for "
                "every turn (a child's request may arrive inside its parent's window), so "
                "those requests keep their ledger facts and report `pairing: unpaired` "
                "rather than a guessed pairing"),
        },
        "projections": len(projections or []),
    }


def _request_identity(ledger_row, projection, children_by_session: dict) -> dict:
    """Who a request was made as, from what the log actually holds.

    Two sources, and the report says which answered:

    * `context_projection` states the full `epochIdentity` (role, tool schema, stable
      revision). It is written for round dispatches, so a one-turn answer books none.
    * the `model_message` event states the session, the branch, the provider and the model of
      the request, and `task_children` states the role a child was spawned as — which is
      enough to separate the parent's cache domain from each child's.

    A field nobody recorded is `None` with `roleSource: "unknown"`: an epoch id that cannot be
    explained is still an epoch id, and inventing the role from the plan would make the
    evidence say what the matrix hoped rather than what the run did.
    """
    if projection:
        identity = _epoch_identity(projection)
        identity["roleSource"] = "context_projection"
        return identity
    row = ledger_row or {}
    session = row.get("sessionId")
    child = children_by_session.get(session) or {}
    return {
        "profileId": None,
        "provider": row.get("providerId"),
        "model": row.get("modelId"),
        "roleId": child.get("role_id"),
        "roleKind": child.get("role_kind"),
        "sessionId": session,
        "branchId": row.get("branchId"),
        "contextRevision": None,
        "toolSchemaDigest": None,
        "toolNames": None,
        "roleSource": ("task_children" if child.get("role_id")
                       else ("parent-session" if session else "unknown")),
    }


def _provider_preview(ledger_row) -> dict | None:
    """The provider's usage object as the harness stored it, parsed back from its preview."""
    preview = (ledger_row or {}).get("providerRawPreview")
    if not isinstance(preview, str) or not preview.strip():
        return None
    try:
        parsed = json.loads(preview)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _durable_prefix(assertion: dict) -> dict | None:
    """The harness' own prefix verdict for this request, from the durable projection.

    This is a *local* fact, like the wire digest: it says whether the prompt this build sent
    extended the previous one within the same epoch. It is not evidence about the supplier's
    cache, and the report keeps the two apart.
    """
    if not isinstance(assertion, dict) or not assertion:
        return None
    comparison = (assertion.get("comparison") or {})
    message_prefix = comparison.get("messagePrefix") or {}
    cache_loss = assertion.get("cacheLoss") or {}
    return {
        "verdict": assertion.get("verdict"),
        "epochRelation": assertion.get("epochRelation"),
        "extends": message_prefix.get("isPrefix"),
        "comparedMessages": message_prefix.get("comparedMessages"),
        "firstDivergentIndex": message_prefix.get("firstDivergentIndex"),
        "violations": len(assertion.get("violations") or []),
        "cacheLoss": ({"reason": cache_loss.get("reason"),
                       "lostPrefixTokensEstimate": cache_loss.get("lostPrefixTokens"),
                       "source": "pet-context prefix assertion (the builder's own estimate)"}
                      if cache_loss else None),
    }


def _adapter_of(cell: dict) -> str:
    turns = cell.get("turns") or []
    if turns:
        return str((turns[0].get("identity") or {}).get("adapter") or "openai")
    return "openai"


# ------------------------------------------------------------------ classification
#: The facts a transition needs before it may be judged at all. Without every one of them the
#: answer is `not-exercised` (a request never happened) or `unknown` (it happened and cannot be
#: identified) — never `ok`. Review P1-1: a state machine that says "fine" when it is missing
#: its own evidence is how a report ends up green about something nobody observed.
def _missing_transition_facts(before, after, alignment) -> list:
    missing = []
    if not before:
        missing.append("before-request")
    if not after:
        missing.append("after-request")
    for label, row in (("before", before), ("after", after)):
        if not row:
            continue
        if not str(row.get("epochId") or "").strip():
            missing.append(f"{label}-epoch")
        if not str(row.get("requestId") or "").strip():
            missing.append(f"{label}-request-id")
        if row.get("pairing") != "paired":
            missing.append(f"{label}-paired")
    if not (alignment or {}).get("aligned", False):
        missing.append("tap-ledger-aligned")
    return missing


def _refuse(missing: list, facts: dict, *, expected: str) -> dict:
    """The verdict for "this could not be judged", shaped like every other verdict."""
    structural = [label for label in missing
                  if label in ("before-request", "after-request")]
    status = "not-exercised" if structural else "unknown"
    return {"status": status, "facts": facts, "providerJudged": False,
            "causes": [f"insufficient-evidence:{label}" for label in missing],
            "missing": missing,
            "why": ("the request this transition is about never happened"
                    if structural else
                    "the requests happened and cannot be identified well enough to compare")}


def _wire_model(row) -> str | None:
    return ((row or {}).get("fingerprint") or {}).get("model")


def _wire_tools(row) -> str | None:
    return ((row or {}).get("fingerprint") or {}).get("toolsDigest")


def classify_transition(*, expected: str, changes: list, before: dict | None,
                        after: dict | None, compaction_between: bool,
                        prefix: dict | None, alignment: dict | None = None) -> dict:
    """One transition's verdict, and a refusal when the evidence is not there.

    `before`/`after` are request rows of the same chain. `alignment` is the cell's tap/ledger
    alignment: when the two tracks do not line up, a transition that would have to trust the
    pairing is refused instead of judged.

    Every judged path also checks an axis the *wire* can see, because the epoch is the
    product's own claim about itself:

    * an append must show the same model on the wire, or it is a domain change nobody named;
    * a model switch must show a different model on the wire, or the epoch moved for a reason
      the request bytes do not support;
    * a tool-table change must show a different tools digest, or the same;
    * an `approval` change is not visible in the request bytes at all, which is recorded as
      `axisObservable: false` rather than silently assumed.
    """
    facts = {"expected": expected, "changes": sorted(changes or []),
             "epochBefore": (before or {}).get("epochId"),
             "epochAfter": (after or {}).get("epochId"),
             "epochSame": None,
             "wireModelBefore": _wire_model(before),
             "wireModelAfter": _wire_model(after),
             "wireToolsBefore": _wire_tools(before),
             "wireToolsAfter": _wire_tools(after),
             "prefixExtends": (prefix or {}).get("extends"),
             "durablePrefixExtends": ((after or {}).get("durablePrefix") or {}).get("extends"),
             "ledgerPrefixEpochUnchanged": ((after or {}).get("ledgerCache") or {}).get(
                 "prefixEpochUnchanged"),
             "providerSource": ((after or {}).get("provider") or {}).get("source"),
             "providerCached": ((after or {}).get("provider") or {}).get("cachedInputTokens"),
             "axisObservable": True}
    missing = _missing_transition_facts(before, after, alignment)
    if missing:
        return _refuse(missing, facts, expected=expected)
    facts["epochSame"] = facts["epochBefore"] == facts["epochAfter"]
    causes = []

    # The prefix fact: the wire comparison when the two requests were paired, else the
    # harness' own durable assertion. Both are local; neither is a cache hit.
    prefix_extends = facts["prefixExtends"]
    if prefix_extends is None:
        prefix_extends = facts["durablePrefixExtends"]
    facts["prefixBasis"] = ("wire-bytes" if facts["prefixExtends"] is not None
                            else ("durable-assertion"
                                  if facts["durablePrefixExtends"] is not None else "none"))

    if expected == "append":
        if facts["epochSame"] is False:
            causes.append("local-identity-spurious-change")
        if facts["wireModelBefore"] != facts["wireModelAfter"]:
            causes.append("local-identity-spurious-change")
        if prefix_extends is None:
            return {"status": "unknown", "facts": facts, "providerJudged": False,
                    "causes": ["no-prefix-comparison"],
                    "why": "neither the wire bytes nor the durable assertion could say whether "
                           "this prompt extended the previous one"}
        if prefix_extends is False:
            causes.append("local-prefix-broken")
    elif expected == "identity-change":
        if facts["epochSame"] is True:
            causes.append("local-identity-not-propagated")
        observed = _axis_observation(changes, facts)
        facts.update(observed)
        if observed.get("mismatch"):
            causes.append("local-identity-not-propagated")
        elif observed.get("unverifiable"):
            return {"status": "unknown", "facts": facts, "providerJudged": False,
                    "causes": [f"axis-unverifiable:{observed['unverifiable']}"],
                    "why": "the axis this turn was supposed to move cannot be read from the "
                           "request bytes or the log, so 'it moved' is not a fact"}
        return {"status": causes[0] if causes else "ok", "causes": causes, "facts": facts,
                "providerJudged": False}
    elif expected == "compaction":
        if not compaction_between:
            return {"status": "not-exercised", "causes": ["no-compaction-observed"],
                    "facts": facts, "providerJudged": False,
                    "why": "the turn was expected to compact and the log holds no "
                           "context_compaction record between the two requests"}
        if facts["epochSame"] is True:
            causes.append("local-identity-not-propagated")
        kind = (after or {}).get("requestKind")
        facts["afterRequestKind"] = kind
        if not kind:
            return {"status": "unknown", "facts": facts, "providerJudged": False,
                    "causes": ["after-kind-unknown"],
                    "why": "the request after the cut has no recorded kind, so 'this is the "
                           "answer that followed the cut' is not established"}
        if kind == "compaction":
            return {"status": "unknown", "facts": facts, "providerJudged": False,
                    "causes": ["after-is-the-summary-ask"],
                    "why": "the compared request is the summary ask itself, not the request "
                           "that followed the cut"}
    else:
        raise ProbeError(f"unknown transition expectation {expected!r}")

    if causes:
        return {"status": causes[0], "causes": causes, "facts": facts,
                "providerJudged": False}
    provider = after.get("provider") or {}
    if provider.get("reported") is False:
        # The local claim (epoch moved as declared, cut observed, prefix extended) may still
        # hold perfectly; only the supplier stayed silent. Both facts are reported, and the
        # status stays `unknown` because a cache conclusion needs the supplier's number.
        return {"status": "unknown", "causes": ["provider-reported-no-cache-field"],
                "facts": {**facts, "localFactsHold": True}, "providerJudged": True,
                "localFactsHold": True, "why": provider.get("why")}
    facts["localFactsHold"] = True
    if expected == "append" and (provider.get("cachedInputTokens") or 0) == 0:
        return {"status": "provider-miss", "causes": ["provider-cached-zero"], "facts": facts,
                "providerJudged": True, "localFactsHold": True}
    return {"status": "ok", "causes": [], "facts": facts, "providerJudged": True,
            "localFactsHold": True}


def _axis_observation(changes: list, facts: dict) -> dict:
    """Which of the declared axes the wire and the log can actually show moving.

    `mismatch` means the axis was supposed to move and the observable evidence says it did
    not. `unverifiable` means the axis cannot be read at all — a different, weaker fact, and
    both are refused as `ok`.
    """
    observed = {"axesChecked": [], "axisObservable": True}
    for axis in changes or []:
        if axis == "model" or axis == "profileFile":
            observed["axesChecked"].append("wireModel")
            left, right = facts["wireModelBefore"], facts["wireModelAfter"]
            if left is None or right is None:
                observed["unverifiable"] = "model-not-on-the-wire"
            elif left == right:
                observed["mismatch"] = "wire-model-unchanged"
        elif axis == "tools":
            observed["axesChecked"].append("wireToolsDigest")
            left = facts.get("wireToolsBefore")
            right = facts.get("wireToolsAfter")
            if left is None or right is None:
                observed["unverifiable"] = "tools-not-on-the-wire"
            elif left == right:
                observed["mismatch"] = "wire-tools-unchanged"
        elif axis == "approval":
            # Approval is a launch statement: it is not in the prompt, so no byte can show it.
            # The epoch is the only evidence, and that is recorded rather than assumed.
            observed["axesChecked"].append("epoch-only:approval")
            observed["axisObservable"] = False
    return observed


# ------------------------------------------------------------------- role switches
def role_chains(requests: list) -> dict:
    """Requests per role, from the role each one's identity states."""
    chains = {}
    for row in requests:
        role = (row.get("identity") or {}).get("roleId")
        if role:
            chains.setdefault(role, []).append(row)
    return chains


def classify_role_switch(*, roles: list, requests: list, alignment: dict) -> dict:
    """Was the same work really done as two different roles?

    The comparison is between **the two child chains**, not between the parent's turns: a
    role change is only meaningful if a child of each role actually ran. Review P1-2 — the
    previous selector compared `chain == "child"` against values spelled `child:<role>`, so it
    could never find a child and silently reported `not-exercised` for every role cell.

    Each side must have a request with a non-empty epoch, a request id and a pair on the other
    track; otherwise the answer is `not-exercised`/`unknown`.
    """
    wanted = [role for role in roles if role]
    facts = {"roles": wanted, "requested": list(roles)}
    chains = role_chains(requests)
    facts["rolesObserved"] = sorted(chains)
    missing = [role for role in wanted if not chains.get(role)]
    if missing:
        return {"status": "not-exercised", "facts": facts, "providerJudged": False,
                "causes": [f"no-child-request-for-role:{role}" for role in missing],
                "why": "a role switch can only be judged if a child of each role ran"}
    rows = []
    for role in wanted:
        row = chains[role][0]
        rows.append({"role": role, "epochId": row.get("epochId"),
                     "requestId": row.get("requestId"), "pairing": row.get("pairing"),
                     "wireModel": _wire_model(row),
                     "sessionId": (row.get("identity") or {}).get("sessionId")})
    facts["chains"] = rows
    problems = []
    for entry in rows:
        if not str(entry["epochId"] or "").strip():
            problems.append(f"{entry['role']}-epoch")
        if not str(entry["requestId"] or "").strip():
            problems.append(f"{entry['role']}-request-id")
        if entry["pairing"] != "paired":
            problems.append(f"{entry['role']}-paired")
    if not (alignment or {}).get("aligned", False):
        problems.append("tap-ledger-aligned")
    if problems:
        return {"status": "unknown", "facts": facts, "providerJudged": False,
                "causes": [f"insufficient-evidence:{label}" for label in problems],
                "missing": problems,
                "why": "both roles ran, but at least one of their requests cannot be "
                       "identified or paired"}
    same = rows[0]["epochId"] == rows[1]["epochId"]
    facts["epochSame"] = same
    if same:
        return {"status": "local-identity-not-propagated", "facts": facts,
                "providerJudged": False, "causes": ["two-roles-one-epoch"],
                "why": "two different roles ran under one epoch, so they share a cache domain"}
    return {"status": "ok", "facts": facts, "providerJudged": False, "causes": []}


# ----------------------------------------------------------------- cross-role overlap
def _role_intervals(children: list) -> dict:
    intervals = {}
    for row in children:
        role = (row.get("identity") or {}).get("roleId")
        start, end = row.get("receivedAt"), row.get("finishedAt")
        if not role or start is None or end is None:
            continue
        intervals.setdefault(role, []).append(
            {"start": start, "end": end, "requestId": row.get("requestId"),
             "wireN": row.get("wireN"), "turn": row.get("turn")})
    return intervals


def cross_role_overlap(children: list) -> dict:
    """Do requests of **two different roles** overlap in time?

    Review P1-5: two requests of one role overlapping says nothing about concurrency between
    roles. The pair that overlaps is named, so the claim can be checked against the tap log.
    """
    by_role = _role_intervals(children)
    roles = sorted(by_role)
    pairs = []
    for index, left in enumerate(roles):
        for right in roles[index + 1:]:
            for first in by_role[left]:
                for second in by_role[right]:
                    if first["start"] < second["end"] and second["start"] < first["end"]:
                        pairs.append({"roles": [left, right],
                                      "requestIds": [first["requestId"],
                                                     second["requestId"]],
                                      "wire": [first["wireN"], second["wireN"]]})
    return {"roles": roles, "rolesWithWindows": sorted(by_role), "roleCount": len(roles),
            "pairs": pairs[:5], "overlapped": bool(pairs),
            "sameRoleOverlapOnly": (not pairs) and any(
                _self_overlaps(rows) for rows in by_role.values())}


def _self_overlaps(rows: list) -> bool:
    for index, first in enumerate(rows):
        for second in rows[index + 1:]:
            if first["start"] < second["end"] and second["start"] < first["end"]:
                return True
    return False


# ------------------------------------------------------------------ endpoint checks
def endpoint_mismatches(*, cell: dict, requests: list) -> list:
    """Did every request go to the model and endpoint its turn declared?

    Review P1-4: a profile whose model or host is wrong produces cache numbers that belong to
    another domain, and a report that trusted the configuration would attribute them to the
    model it meant to measure. This compares what the run *shows* — the `body.model` the
    endpoint received, and the configured upstream host of that turn (the tap's `upstreamUrl`
    is only the path it forwarded to) — against the plan.
    """
    by_turn = {int(turn["turn"]): (turn.get("expectations") or {}) for turn in cell.get("turns") or []}
    mismatches = []
    for row in requests:
        expectation = by_turn.get(int(row.get("turn") or 0)) or {}
        expected_model = expectation.get("model")
        expected_host = expectation.get("endpointHost")
        observed_model = _wire_model(row)
        observed_host = row.get("upstreamHost")
        if expected_model and observed_model and observed_model != expected_model:
            mismatches.append({"turn": row.get("turn"), "request": row.get("n"),
                               "what": "model", "expected": expected_model,
                               "observed": observed_model})
        elif expected_model and not observed_model and _answered(row):
            # A 200 came back and the body does not say which model produced it, so the
            # supplier's cache numbers cannot be attributed to the model this turn declared.
            mismatches.append({"turn": row.get("turn"), "request": row.get("n"),
                               "what": "model-missing", "expected": expected_model,
                               "observed": None})
        if expected_host and observed_host and observed_host != expected_host:
            mismatches.append({"turn": row.get("turn"), "request": row.get("n"),
                               "what": "endpointHost", "expected": expected_host,
                               "observed": observed_host})
        elif expected_host and not observed_host and _answered(row):
            # A 2xx answer came from *somewhere*, and a tap row that does not say where is not
            # evidence that it came from the endpoint the turn declared.
            mismatches.append({"turn": row.get("turn"), "request": row.get("n"),
                               "what": "endpointHost-missing", "expected": expected_host,
                               "observed": None})
    return mismatches


def _answered(row) -> bool:
    status = (row or {}).get("status")
    return isinstance(status, int) and 200 <= status < 300


def classify_cell(cell: dict, evidence: dict, *, endpoint_mode: str) -> dict:
    """A cell's classes, from its transitions plus the checks that are not transitions.

    `endpoint_mode` decides what a cell may be used for: a `fake` endpoint proves the
    plumbing and is never evidence about a provider (`not-evidence`), whatever its numbers
    look like.
    """
    requests = evidence["requests"]
    turns = evidence["turns"]
    alignment = evidence["alignment"]
    classes = []
    findings = []
    transitions = []
    # The turn gate comes first: a scenario that never reached a successful terminal is not a
    # cache sample, whatever its requests happened to report.
    gate = turn_gate(turns)
    if not gate["ok"]:
        classes.append(gate["kind"])
        findings.append({"kind": "turn-terminal", "owner": gate["kind"],
                         "detail": "at least one turn did not end successfully",
                         "failedTurns": [{"turn": item["turn"], "exitCode": item["exitCode"],
                                          "terminalState": item["terminalState"],
                                          "why": item["why"]} for item in gate["failed"]]})
    if endpoint_mode == "fake":
        findings.append({"kind": "plumbing",
                         "detail": "a scripted local endpoint answered every request: this "
                                   "cell proves the pipeline and the classifier, not a model"})

    # The drain outcome is checked before anything else: a request that was cut off mid-flight
    # may have left no row at all, and "no request reached the tap" would then be the wrong
    # explanation for a cell that really did send one.
    cut_off = [turn for turn in turns
               if turn.get("tapDrained") is False and (turn.get("tapDrain") or {}).get("pending")]
    if cut_off:
        classes.append("infra-failure")
        findings.append({"kind": "tap-drain",
                         "detail": "the tap still had a request in flight when the drain "
                                   "deadline passed; that request was cut off",
                         "turns": [{"turn": item.get("turn"),
                                    "pending": (item.get("tapDrain") or {}).get("pending"),
                                    "method": (item.get("tapDrain") or {}).get("method")}
                                   for item in cut_off]})
    if not requests:
        classes.append("infra-failure")
        findings.append({"kind": "infra", "detail": "no request reached the tap",
                         "turnExitCodes": [turn.get("exitCode") for turn in turns]})
        ordered = [name for name in STATUS_ORDER if name in classes]
        return {"status": ordered[0], "classes": ordered, "transitions": [],
                "findings": findings,
                "evidence": {"requests": 0, "turns": len(turns)}}

    if any(turn.get("timedOut") for turn in turns):
        classes.append("infra-failure")
        findings.append({"kind": "infra",
                         "detail": "at least one turn hit the driver's clock; its numbers are "
                                   "the clock's, not the provider's"})

    mismatches = endpoint_mismatches(cell=cell, requests=requests)
    if mismatches:
        classes.append("invalid-run")
        findings.append({"kind": "endpoint", "detail": "a request did not go to the model or "
                                                       "endpoint its turn declared",
                         "mismatches": mismatches})

    planned_turns = cell.get("turns") or []
    for index, planned in enumerate(planned_turns):
        transition = planned.get("transition")
        if not transition:
            continue
        changes = transition.get("changes") or []
        if "role" in changes:
            previous_role = planned_turns[index - 1].get("role")
            verdict = classify_role_switch(
                roles=[previous_role, planned.get("role")], requests=requests,
                alignment=alignment)
            verdict = {"turn": planned["turn"], "subject": "roles", **verdict}
        else:
            previous_turn = int(planned_turns[index - 1]["turn"])
            # Compaction asks and finalization answers are requests composed over a frozen
            # prompt, not the conversation continuing: their epoch differs by construction (no
            # summary ask / no tool declarations), so comparing them invents an identity change.
            before_rows = [row for row in requests if row["turn"] == previous_turn
                           and row["chain"] == "parent"
                           and row.get("requestKind") not in NON_CONVERSATION_KINDS]
            after_rows = [row for row in requests if row["turn"] == planned["turn"]
                          and row["chain"] == "parent"
                          and row.get("requestKind") not in NON_CONVERSATION_KINDS]
            if transition["expected"] == "compaction" and after_rows:
                # The request that follows the cut is the last one of the turn; the summary
                # ask is not a continuation of the conversation.
                after_rows = after_rows[-1:]
            before = before_rows[-1] if before_rows else None
            after = after_rows[0] if after_rows else None
            verdict = classify_transition(
                expected=transition["expected"], changes=changes, before=before, after=after,
                compaction_between=_compaction_between(evidence["compactions"], before, after),
                prefix=(after or {}).get("prefix"), alignment=alignment)
            verdict = {"turn": planned["turn"], "subject": "parent", **verdict,
                       "beforeRequest": (before or {}).get("n"),
                       "afterRequest": (after or {}).get("n")}
        transitions.append(verdict)
        status = verdict.get("status")
        if status and status != "ok":
            classes.append(status)

    if "fish-school" in (cell.get("requires") or []):
        children = [row for row in requests if row["chain"].startswith("child:")]
        overlap = cross_role_overlap(children)
        # The roles that ran are stated by the identities; the overlap needs timing, and the
        # tap has none for a child (its rows cannot pair into the parent's window), so the
        # store's child-turn intervals are the second basis.
        roles_that_ran = sorted({(row.get("identity") or {}).get("roleId") for row in children
                                 if (row.get("identity") or {}).get("roleId")})
        windows = [item for item in evidence.get("childWindows") or [] if item.get("role")]
        store_overlap = None
        if len(windows) >= 2:
            pairs = []
            for index, left in enumerate(windows):
                for right in windows[index + 1:]:
                    if left["role"] == right["role"]:
                        continue
                    if left["start"] < right["end"] and right["start"] < left["end"]:
                        pairs.append({"roles": [left["role"], right["role"]],
                                      "start": max(left["start"], right["start"]),
                                      "end": min(left["end"], right["end"])})
            store_overlap = {"roles": sorted({item["role"] for item in windows}),
                             "pairs": pairs[:5], "overlapped": bool(pairs),
                             "windows": windows}
        spawn_failures = [item for item in evidence.get("toolFailures") or []
                          if "spawn" in " ".join(item.get("tools") or []).lower()]
        report = {"kind": "fish-school", "childRequests": len(children),
                  "rolesObserved": roles_that_ran or overlap["roles"],
                  "rolesFromIdentity": roles_that_ran,
                  "overlapBasis": ("tap-windows" if overlap["roleCount"] >= 2
                                   else ("store-child-turns" if store_overlap else "none")),
                  "storeOverlap": store_overlap,
                  "spawnFailures": [{"errorClass": item["errorClass"],
                                     "summary": item["summary"]}
                                    for item in spawn_failures][:4],
                  "unattributedRequests": sum(1 for row in requests
                                              if row["chain"] == "unattributed"),
                  "overlap": {"roleCount": overlap["roleCount"],
                              "pairs": overlap["pairs"],
                              "sameRoleOverlapOnly": overlap["sameRoleOverlapOnly"]},
                  "reasonKind": None}
        findings.append(report)
        # Three different failures, three different owners — review (result) §fish:
        #   model-invalid-spawn  the model handed `task.spawn` arguments the tool refused, so
        #                        no child ever started (a task/model failure, not a harness one)
        #   single-role          a child ran, but only one role, so cross-role overlap is unproven
        #   no-child             nothing was spawned and no error explains it
        if not children and spawn_failures:
            classes.append("task-failed")
            report["reasonKind"] = "model-invalid-spawn"
            report["why"] = ("every task.spawn was refused before any child started: "
                             + "; ".join(sorted({item["errorClass"] for item in spawn_failures}))
                             + " — the harness concurrency mechanism was never entered")
        elif not children:
            classes.append("not-exercised")
            report["reasonKind"] = "no-child"
            report["why"] = "the tap saw no request whose epoch carried a roleId"
        if cell.get("scenario") == "fish-school-concurrent":
            cross = overlap["overlapped"] or bool(store_overlap and store_overlap["overlapped"])
            if len(roles_that_ran) < 2:
                observation = (f"the parent was asked for two roles and the tap saw "
                               f"{roles_that_ran or 'none'}")
                if report["reasonKind"] is None:
                    classes.append("not-exercised")
                    report["reasonKind"] = "single-role"
                    report["why"] = observation
                else:
                    # The failure that stopped the spawn is the headline; how many roles were
                    # observed is a second fact, recorded beside it rather than replacing it.
                    report["roleObservation"] = observation
            elif not cross:
                classes.append("not-exercised")
                report["reasonKind"] = "roles-sequential"
                report["why"] = ("both roles ran, but no interval of one overlaps an interval "
                                 "of the other: the two child turns followed one another")

    reported = [row for row in requests if (row.get("provider") or {}).get("reported")]
    if not reported:
        classes.append("unknown")
    # A cache cell with no *paired* request has no supplier reading attached to an identity, so
    # nothing about caching was measured — however well the concurrency precondition held.
    if not any(row.get("pairing") == "paired" for row in requests):
        if "unknown" not in classes:
            classes.append("unknown")
        findings.append({"kind": "evidence-gap",
                         "detail": "no request could be paired between the tap and the ledger, "
                                   "so no supplier number is attributed to any identity",
                         "requests": len(requests),
                         "pairingBasis": sorted({str(row.get("pairingBasis")) for row in requests})})
    # A 5xx is a failed *cell* only when nothing else worked: if some request was answered, the
    # endpoint retried its way through and the honest record is "this attempt failed" — which
    # the alignment already shows as an unpaired request.
    failures_5xx = [row for row in requests
                    if row.get("status") and int(row["status"]) >= 500]
    answered = [row for row in requests if _answered(row)]
    if failures_5xx and not answered:
        classes.append("infra-failure")
        findings.append({"kind": "infra",
                         "detail": "the endpoint answered 5xx for every request; nothing could "
                                   "be measured",
                         "requests": [row.get("n") for row in failures_5xx][:10]})
    elif failures_5xx:
        findings.append({"kind": "upstream-retry",
                         "detail": "an attempt was answered 5xx and retried; the affected "
                                   "requests stay unpaired and the turn outcome is unchanged",
                         "requests": [row.get("n") for row in failures_5xx][:10],
                         "turnOutcomes": [{"turn": item.get("turn"),
                                           "exitCode": item.get("exitCode"),
                                           "terminalState": item.get("terminalState")}
                                          for item in turns]})
    if not alignment["aligned"]:
        findings.append({"kind": "alignment", **alignment})

    ordered = [name for name in STATUS_ORDER if name in classes] or ["ok"]
    computed = ordered[0]
    payload = {
        "transitions": transitions,
        "findings": findings,
        "turnOutcomes": gate["turns"],
        "turnGate": {"ok": gate["ok"], "kind": gate["kind"]},
        "evidence": {
            "requests": len(requests),
            "reportedRequests": len(reported),
            "unknownRequests": len(requests) - len(reported),
            "pairedRequests": alignment.get("pairedRequests"),
            "turnWindows": alignment.get("turnWindows"),
            "turns": len(turns),
            "chains": sorted({row["chain"] for row in requests}),
            "alignment": alignment,
        },
    }
    if endpoint_mode == "fake":
        classes_out = ["not-evidence"] + [name for name in ordered
                                          if name not in ("ok", "not-evidence")]
        return {"status": "not-evidence", "classes": classes_out,
                "wouldBeStatus": computed, **payload}
    return {"status": computed, "classes": ordered, **payload}


def _compaction_between(compactions: list, before: dict | None, after: dict | None) -> bool:
    """Was a cut recorded between these two requests?

    The window starts at the earlier request's own end and finishes at the later one's
    booking time; a request whose arrival the tap never saw (unpaired) still has the ledger's
    stamp, and using it is what keeps the comparison a comparison instead of `0 <= cut`.
    """
    if not compactions:
        return False
    if before is None or after is None:
        return True
    start = (before.get("finishedAt") or 0) * 1000.0 or before.get("recordedAtMs") or 0
    end = (after.get("receivedAt") or 0) * 1000.0 or after.get("recordedAtMs") or 0
    if not end:
        return False
    return any(float(start) <= float(item.get("recordedAtMs") or 0) <= float(end)
               for item in compactions)


# ------------------------------------------------------------------ aggregation
def cell_metrics(evidence: dict) -> dict:
    """The numbers a row in the report carries, each with the denominator it came from.

    Review P2-3: the ratio is computed over requests that are **paired and reported** — a
    supplier number that cannot be attached to an identified request is not evidence about
    that request, and `unknown` is never folded into a zero.
    """
    requests = evidence["requests"]
    paired = [row for row in requests if row.get("pairing") == "paired"]
    reported = [row for row in paired if (row.get("provider") or {}).get("reported")]
    measured = [row for row in requests
                if (row.get("usage") or {}).get("source") in MEASURED_SOURCES]
    cached = sum(int(row["provider"].get("cachedInputTokens") or 0) for row in reported)
    inputs = sum(int((row.get("usage") or {}).get("inputTokens") or 0) for row in reported)
    unknown = len(requests) - len(reported)
    latencies = [row["latencyMs"] for row in paired if row.get("latencyMs") is not None]
    lost = sum(int((row.get("prefix") or {}).get("lostPrefixTokensEstimate") or 0)
               for row in paired if row.get("prefix"))
    breaks = [row["n"] for row in paired
              if (row.get("prefix") or {}).get("extends") is False]
    return {
        "requests": len(requests),
        "pairedRequests": len(paired),
        "unpairedRequests": len(requests) - len(paired),
        "reportedRequests": len(reported),
        "unknownRequests": unknown,
        "usageMeasuredRequests": len(measured),
        "usageCoverage": (round(len(measured) / len(requests), 4) if requests else None),
        "cacheCoverage": (round(len(reported) / len(requests), 4) if requests else None),
        "cachedInputTokens": cached if reported else None,
        "reportedInputTokens": inputs if reported else None,
        "providerCachedRatio": (round(cached / inputs, 4) if inputs else None),
        "providerCachedRatioDenominator": ("paired requests whose response carried a cache "
                                           "field, by their reported input tokens; unpaired "
                                           "and unreported requests are in no denominator"),
        "providerSources": sorted({(row.get("provider") or {}).get("source") for row in requests}),
        "lostPrefixTokensEstimate": lost,
        "lostEstimatorVersion": ESTIMATOR_VERSION,
        "prefixBreaks": breaks,
        "latencyMsMedian": (round(statistics.median(latencies), 1) if latencies else None),
        "latencyMsMax": (max(latencies) if latencies else None),
        "turns": len(evidence["turns"]),
        "turnsNonZeroExit": sum(1 for turn in evidence["turns"]
                                if turn.get("exitCode") not in (0, None)),
        "inputTokens": sum(int((row.get("usage") or {}).get("inputTokens") or 0)
                           for row in requests),
        "outputTokens": sum(int((row.get("usage") or {}).get("outputTokens") or 0)
                            for row in requests),
    }


def aggregate(cells: list) -> dict:
    """Per scenario: k, the class census, and the numbers with their spread.

    `insufficientK` is stated rather than left to the reader: a scenario with two usable
    cells is not a k=3 comparison, and a median of two is not a spread.
    """
    scenarios = {}
    for cell in cells:
        scenarios.setdefault(cell["scenario"], {"scenario": cell["scenario"],
                                               "cells": [],
                                               "declaredK": cell.get("declaredK")}
                             )["cells"].append(cell)
    rows = []
    for scenario, bucket in scenarios.items():
        cells_here = bucket["cells"]
        census = {}
        for cell in cells_here:
            for name in cell["classification"]["classes"]:
                census[name] = census.get(name, 0) + 1
        # A cell whose turn did not succeed is not a repetition of a successful scenario: its
        # numbers may be real, but they are not a cache-success sample (review P1-1).
        usable = [cell for cell in cells_here
                  if cell["classification"]["status"] not in
                  ("not-evidence", "not-exercised", "invalid-run", "infra-failure",
                   "harness-failed", "task-failed")]
        ratios = [cell["metrics"]["providerCachedRatio"] for cell in usable
                  if cell["metrics"]["providerCachedRatio"] is not None]
        latencies = [cell["metrics"]["latencyMsMedian"] for cell in usable
                     if cell["metrics"]["latencyMsMedian"] is not None]
        declared_k = bucket["declaredK"]
        rows.append({
            "scenario": scenario,
            "declaredK": declared_k,
            "cells": len(cells_here),
            "usableCells": len(usable),
            "insufficientK": (declared_k is not None and len(usable) < int(declared_k)),
            "statusCensus": census,
            "providerCachedRatio": ({"median": round(statistics.median(ratios), 4),
                                     "min": min(ratios), "max": max(ratios),
                                     "n": len(ratios)} if ratios else None),
            "latencyMsMedian": (round(statistics.median(latencies), 1) if latencies else None),
            "requests": sum(cell["metrics"]["requests"] for cell in cells_here),
            "pairedRequests": sum(cell["metrics"]["pairedRequests"] for cell in cells_here),
            "unknownCacheRequests": sum(cell["metrics"]["unknownRequests"]
                                        for cell in cells_here),
            "lostPrefixTokensEstimate": sum(cell["metrics"]["lostPrefixTokensEstimate"]
                                            for cell in cells_here),
            "reportedInputTokens": sum(cell["metrics"]["reportedInputTokens"] or 0
                                       for cell in cells_here),
            "cachedInputTokens": sum(cell["metrics"]["cachedInputTokens"] or 0
                                     for cell in cells_here),
        })
    return {
        "scenarios": rows,
        "note": ("a ratio is `cached / reported input` over paired requests only; requests "
                 "whose response carried no cache field are counted in "
                 "`unknownCacheRequests` and are in no denominator. Nothing here is a promise "
                 "about the next run"),
    }


def ledger(cells: list) -> dict:
    """The token ledger: the store's per-request rows first, the summary only for gaps.

    Review P2-3: the old book was `summary requestUsage`, which never mentions a child's
    request and therefore under-counted exactly the cells that spend twice. Here the rows come
    from the merged per-request ledger (store `model_message` + summary-only rows), deduped by
    `requestId`, and the totals state which counts they were checked against (`counts`).
    """
    rows = []
    counts = {"tapRequests": 0, "ledgerRequests": 0, "summaryRequests": 0,
              "duplicateRequestIds": 0, "requestsWithMissingId": 0}
    for cell in cells:
        ledger_rows = cell.get("ledgerRows") or []
        if not ledger_rows:
            for turn in cell.get("turns") or []:
                for row in turn.get("requestUsage") or []:
                    ledger_rows.append({"turn": turn["turn"], "source": "parent-summary",
                                        "requestId": row.get("requestId"),
                                        "usage": {"inputTokens":
                                                  (row.get("usage") or {}).get("inputTokens"),
                                                  "outputTokens":
                                                  (row.get("usage") or {}).get("outputTokens"),
                                                  "cachedInputTokens":
                                                  (row.get("usage") or {}).get(
                                                      "cachedInputTokens"),
                                                  "usageSource":
                                                  (row.get("usage") or {}).get("source")}})
        seen = set()
        for row in ledger_rows:
            request_id = row.get("requestId")
            if request_id and request_id in seen:
                counts["duplicateRequestIds"] += 1
                continue
            if not request_id:
                counts["requestsWithMissingId"] += 1
            else:
                seen.add(request_id)
            usage = row.get("usage") or {}
            metered = usage.get("usageSource") in MEASURED_SOURCES
            rows.append({
                "cellId": cell["cellId"],
                "turn": row.get("turn"),
                "requestId": request_id,
                "requestIdMissing": not bool(request_id),
                "source": row.get("source"),
                "epochId": row.get("epochId"),
                "metered": metered,
                "inputTokens": int(usage.get("inputTokens") or 0),
                "outputTokens": int(usage.get("outputTokens") or 0),
                "cachedInputTokens": (int(usage["cachedInputTokens"])
                                      if usage.get("cachedInputTokens") is not None else None),
                "cachedUnknown": usage.get("cachedInputTokens") is None,
            })
        cell_metrics_doc = cell.get("metrics") or {}
        cell_counts = cell.get("counts") or {}
        counts["duplicateRequestIds"] += int(cell_counts.get("duplicateRequestIdsDropped") or 0)
        counts["tapRequests"] += int(cell_counts.get("tapRequests")
                                     if cell_counts.get("tapRequests") is not None
                                     else cell_metrics_doc.get("requests") or 0)
        counts["ledgerRequests"] += len(seen)
        counts["summaryRequests"] += sum(len(turn.get("requestUsage") or [])
                                         for turn in cell.get("turns") or [])
    booked = len(rows)
    metered = sum(1 for row in rows if row["metered"])
    return {
        "turns": rows,
        "counts": counts,
        "totals": {
            "cells": len({row["cellId"] for row in rows}),
            "requests": booked,
            "bookedRequests": booked,
            "meteredRequests": metered,
            "meteringCoverage": round(metered / booked, 4) if booked else None,
            "inputTokens": sum(row["inputTokens"] for row in rows),
            "outputTokens": sum(row["outputTokens"] for row in rows),
            "cachedInputTokens": sum(row["cachedInputTokens"] or 0 for row in rows),
            "requestsWithUnknownCache": sum(1 for row in rows if row["cachedUnknown"]),
            "requestsWithMissingId": sum(1 for row in rows if not row["requestId"]),
        },
        "note": ("`bookedRequests` is the deduped per-request ledger (store first, summary for "
                 "requests the store did not book); `counts.tapRequests` is what the endpoint "
                 "actually saw. They are printed side by side instead of being reconciled by "
                 "assumption"),
    }


# ------------------------------------------------------------------- schema check
REQUIRED_CELL_KEYS = ("cellId", "scenario", "repetition", "endpointMode", "binary",
                      "classification", "metrics", "turns", "requests", "evidence",
                      "generatedAt")
REQUIRED_REQUEST_KEYS = ("n", "turn", "chain", "epochId", "identity", "provider", "prefix",
                         "fingerprint", "latencyMs", "usage")


def validate_cell(document: dict) -> list:
    """What a written cell must carry for the report to be able to cite it."""
    problems = []
    if not isinstance(document, dict):
        return ["the cell document is not an object"]
    for key in REQUIRED_CELL_KEYS:
        if key not in document:
            problems.append(f"{key} is missing")
    classification = document.get("classification") or {}
    if classification.get("status") not in CLASSES:
        problems.append(f"classification.status {classification.get('status')!r} is not one "
                        f"of {list(CLASSES)}")
    if not isinstance(classification.get("classes"), list):
        problems.append("classification.classes must be a list")
    metrics = document.get("metrics") or {}
    for key in ("requests", "reportedRequests", "unknownRequests", "usageCoverage",
                "cacheCoverage", "providerCachedRatio", "lostPrefixTokensEstimate",
                "lostEstimatorVersion"):
        if key not in metrics:
            problems.append(f"metrics.{key} is missing")
    if metrics.get("lostEstimatorVersion") != ESTIMATOR_VERSION:
        problems.append("metrics.lostEstimatorVersion does not name this probe's estimator")
    for index, request in enumerate(document.get("requests") or []):
        for key in REQUIRED_REQUEST_KEYS:
            if key not in request:
                problems.append(f"requests[{index}].{key} is missing")
        provider = request.get("provider") or {}
        if provider.get("reported") is False and provider.get("cachedInputTokens") is not None:
            problems.append(f"requests[{index}]: an unreported cache cannot carry a value")
        if provider.get("reported") is True and provider.get("cachedInputTokens") is None:
            problems.append(f"requests[{index}]: a reported cache must carry a value")
        if request.get("prefix") and request["prefix"].get("estimatorVersion") != ESTIMATOR_VERSION:
            problems.append(f"requests[{index}]: an estimate without its estimator version")
    return problems


def validate_ledger(document: dict) -> list:
    problems = []
    totals = document.get("totals") or {}
    for key in ("cells", "bookedRequests", "meteredRequests", "inputTokens", "outputTokens",
                "cachedInputTokens"):
        if key not in totals:
            problems.append(f"totals.{key} is missing")
    if totals.get("meteredRequests", 0) > totals.get("bookedRequests", 0):
        problems.append("more requests were metered than booked")
    return problems
