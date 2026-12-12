"""Keep a lane's pin-history *input* equal to the record its specs carry.

Pin history currently exists in three places for FX4, and only the middle one can lag:

    eval/PIN-HISTORY.json              the global ledger a re-pin run writes
    eval/lanes/fx4/pin-history.json    the lane's input: `fx_specs.spec_for` copies it
                                       into every spec, and `make_specs.py --check`
                                       compares each spec against it
    eval/lanes/fx4/specs/**/*.json     the thirteen specs, each carrying the moves

The input cannot be recomputed from the tree -- the old digest of a rebuilt object is
gone with the object -- so it has to be recorded, and until now the only thing making it
current was a person remembering to append the move `repin.py --write` had just written
into thirteen specs. It lagged three times (2026-11-17 15:40, 2026-11-17 18:41,
2026-11-18 04:27), and each time `make_specs.py --check` reported all thirteen specs as
"differs from the builder" while the specs were the correct record. A stale pin means
"the thing I promised to grade is not the thing on disk"; a stale *history* meant the
opposite -- thirteen correct specs accused of being hand-edited.

So the input is no longer an independent record: it is the **projection** of what the
specs carry, and this module is the only code that produces it. A projection keeps no
state of its own, so it cannot lag -- it can only disagree, and disagreement is what
`make_specs.py --check`, `repin.py --write`'s closing check and
`eval/tests/test_fx4_pin_history_sync.py` all report.

Why the global ledger is not the source (the alternative fix): `repin.py` holds the moves
one run could see -- whatever the file already carried, folded, plus that run's -- so the
ledger is run-scoped, not a history: most of the six moves the specs carry today are not in
it, and five of them exist nowhere else but this lane's input and the specs. It also names
the proof `kind` rather than `proof`, and states one row per moved asset where this input
needs a per-scenario view (2026-11-17 18:41: one re-pin moved T09 from `22de04c7` and
T10-T12 from `79a2923f`). Deriving the lane input from it would lose history, and would make
one file whose write lifecycle belongs to every suite depend on a lane's per-scenario
fan-out.

The move's shape is `fx_specs.pin_history`'s seven keys, in that order. Anything this
module writes is read back by that function, so the two spellings of a move are here and
there -- nowhere else.
"""
from __future__ import annotations

import json
from pathlib import Path

from eval import core, pool

LANE = "fx4"

#: Where the lane's derived specs live. A spec's scenario is its parent directory name:
#: `make_specs.py` writes `specs/<scenario>/<sample>.json`, so that is the key the
#: builder's per-scenario filter has to agree with.
SPECS = pool.EVAL_ROOT / "lanes" / LANE / "specs"

#: The lane's pin-history input. `fx_specs.HISTORY` must keep pointing here.
INPUT = pool.EVAL_ROOT / "lanes" / LANE / "pin-history.json"

#: The shape of a move, in spec key order. `fx_specs.pin_history` copies exactly these.
MOVE_KEYS = ("what", "old", "new", "digestVersion", "proof", "detail", "at")

#: How this file is serialised. The lane's input has been hand-maintained at indent=1
#: since before the migration; writing it any other way would reformat 100 lines of an
#: audit record on the first re-pin, which is noise in the one diff a reviewer reads.
INDENT = 1


class LaneHistoryError(Exception):
    """The lane's input and the specs cannot be reconciled by appending."""


def scenario_of(path) -> str:
    return Path(path).parent.name


def move_of(raw: dict, where: str) -> dict:
    """One move, reduced to `MOVE_KEYS`. A missing key is an error, not a `null`."""
    missing = [key for key in MOVE_KEYS if key not in raw]
    if missing:
        raise LaneHistoryError(f"{where}: move {raw.get('what')!r} states no {missing}")
    return {key: raw[key] for key in MOVE_KEYS}


def _identity(move: dict) -> tuple:
    return tuple(move[key] for key in MOVE_KEYS)


def spec_records() -> dict:
    """`{scenario: [move, ...]}` from the specs on disk, in the order they carry them.

    Every spec of one scenario must carry the *same* list: they are copies of one
    builder output, and a scenario whose specs disagree has no single projection.
    """
    records, seen = {}, {}
    for path in sorted(SPECS.rglob("*.json")):
        raw = core.read_json(path)
        moves = [move_of(move, str(path)) for move in raw.get("pinHistory") or []]
        scenario = scenario_of(path)
        if scenario in records and records[scenario] != moves:
            raise LaneHistoryError(
                f"{scenario}: {path.name} carries a different pin history than the other "
                f"{scenario} specs ({len(moves)} moves vs {len(records[scenario])}); the "
                "lane input is a projection and needs one list per scenario"
            )
        records.setdefault(scenario, moves)
        seen.setdefault(scenario, []).append(path.name)
    return records


def project(records: dict) -> list:
    """The lane input's `moves`: one entry per distinct move, naming who carries it.

    Order is the order the specs carry their moves: index 0 of every scenario first,
    then index 1, and so on. Within one index the scenarios are visited in sorted order,
    so a moment where two scenarios moved from different digests (2026-11-17 18:41:
    T09 from `22de04c7`, T10-T12 from `79a2923f`) becomes two entries at the same
    position, each filtered back to its own scenarios by `moves_for`. A move every
    scenario carries is written without a `scenarios` key, which is what
    `fx_specs.pin_history` reads as "applies to all".
    """
    scenarios = sorted(records)
    if not scenarios:
        return []
    depth = max(len(records[scenario]) for scenario in scenarios)
    entries = []
    for index in range(depth):
        slot = []
        for scenario in scenarios:
            moves = records[scenario]
            if index >= len(moves):
                continue
            move = moves[index]
            for entry in slot:
                if _identity(entry["move"]) == _identity(move):
                    entry["scenarios"].append(scenario)
                    break
            else:
                slot.append({"move": move, "scenarios": [scenario]})
        entries.extend(slot)
    projected = []
    for entry in entries:
        move = dict(entry["move"])
        if entry["scenarios"] != scenarios:
            move["scenarios"] = entry["scenarios"]
        projected.append(move)
    return projected


def derived_moves() -> list:
    return project(spec_records())


def read_input() -> dict:
    """The lane's input. Unreadable is an error with a name, never an empty history."""
    if not INPUT.is_file():
        return {"moves": []}
    try:
        return core.read_json(INPUT)
    except ValueError as error:
        raise LaneHistoryError(f"{INPUT}: the lane input is not JSON ({error})") from error


def render(lane: dict) -> str:
    return json.dumps(lane, ensure_ascii=False, indent=INDENT) + "\n"


def write_input(lane: dict) -> Path:
    INPUT.parent.mkdir(parents=True, exist_ok=True)
    INPUT.write_text(render(lane), encoding="utf-8")
    return INPUT


def moves_for(moves: list, scenario: str) -> list:
    """The per-scenario view `fx_specs.pin_history` computes. Kept identical on purpose."""
    return [move_of(move, "lane input") for move in moves
            if not move.get("scenarios") or scenario in move["scenarios"]]


def projection_problems(lane: dict | None = None) -> list:
    """Empty when the lane's input is exactly the projection of the record.

    Two questions, because they fail differently: per scenario (what the builder
    compares, and what a stale input breaks) and as a whole file (is it the canonical
    projection, i.e. would the next append be unambiguous).
    """
    try:
        records = spec_records()
        lane = read_input() if lane is None else lane
    except LaneHistoryError as error:
        return [str(error)]
    moves = lane.get("moves") or []
    problems = []
    for scenario in sorted(records):
        expected = records[scenario]
        found = moves_for(moves, scenario)
        for index in range(max(len(expected), len(found))):
            want = expected[index] if index < len(expected) else None
            have = found[index] if index < len(found) else None
            if want == have:
                continue
            if have is None:
                problems.append(
                    f"{scenario}: move #{index + 1} is missing from the lane input: the "
                    f"specs carry {_say(want)}")
            elif want is None:
                problems.append(
                    f"{scenario}: move #{index + 1} is in the lane input but not in the "
                    f"specs: {_say(have)}")
            else:
                problems.append(
                    f"{scenario}: move #{index + 1} differs -- the lane input says "
                    f"{_say(have)}, the specs carry {_say(want)}")
            break
    if not problems and moves != project(records):
        problems.append(
            "the moves are the right ones per scenario but not the canonical projection "
            f"({len(moves)} entries vs {len(project(records))}); rewrite with "
            "`python eval/tools/repin.py --resync-lane`")
    return problems


def _say(move) -> str:
    if move is None:
        return "nothing"
    return (f"{move['old']} -> {move['new']} at {move['at']} "
            f"({move['proof']})")


def append_new_moves() -> list:
    """Append the moves the specs gained since the input was last written.

    Only an *extension* is applied. When the record and the input disagree anywhere but
    at the end, something other than a re-pin wrote one of them (a spec rewritten by a
    writer that emits no `pinHistory`, or a hand edit), and revising history to match is
    a decision for a person -- `--resync-lane` -- not a side effect of a re-pin.
    """
    records = spec_records()
    target = project(records)
    current = read_input().get("moves") or []
    if current == target:
        return []
    if current != target[:len(current)]:
        raise LaneHistoryError(
            "the lane input disagrees with the specs before the end "
            f"({len(current)} moves vs {len(target)}); this is not a re-pin's append. "
            "Inspect both, then use `python eval/tools/repin.py --resync-lane` to adopt "
            "the specs' record as the input")
    added = target[len(current):]
    lane = read_input()
    lane["moves"] = target
    write_input(lane)
    return added


def resync() -> tuple:
    """Rewrite the input as the record's projection, whatever it was. `(before, after)`."""
    before = read_input().get("moves") or []
    after = derived_moves()
    lane = read_input()
    lane["moves"] = after
    write_input(lane)
    return before, after
