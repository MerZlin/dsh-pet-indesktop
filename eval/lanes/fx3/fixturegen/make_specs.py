"""Generate the twelve T07/T08 specs (all of them runnable).

Every pin is read off the disk at generation time: the fixture job tree, the task text and
each verifier source, so anything that moves afterwards makes the spec `stale` and the
runner refuse -- the same discipline H0-B used, for the same reason. The two things
`eval/tools/repin.py` owns are the exception: the binary pin and `pinHistory` are read back
from the spec that is already on disk and never re-derived here, because a re-pin is a
decision *and* a proof, and a generator can only reproduce the first half.

Cost is a property of these files: `plan.json` is summed from them, never retyped.

    python make_specs.py            # rewrite specs/ and plan.json from the current tree
    python make_specs.py --check    # write nothing; exit 1 if specs/ is not what this tree says

`--check` exists because a write here was silent in the worst way. Regenerating rewrote all
twelve specs whether or not their content moved, and this generator once dropped `pinHistory`
and adopted a different binary pin for the blocked sample while doing it -- a write nobody
asked for, in fields `eval/tools/repin.py` owns, indistinguishable on disk from the state
before it. The gate answers the question a write would answer, and names the two classes of
drift that change what a run means. `plan.json` is not part of it: the plan is derived from
the specs, and `../refresh_plan.py --check` is its gate.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX3 = HERE.parent
sys.path.insert(0, str(FX3))          # `fx3_plan`, the plan's one implementation
sys.path.insert(0, str(FX3 / "lib"))

import fx3_plan  # noqa: E402
import util  # noqa: E402

spec_check = util.spec_check_module()

FIXTURES = FX3 / "fixtures"
SPECS = FX3 / "specs"
#: The slot the specs spell. Not a path literal: `eval/harness_identity.py` owns which
#: file that is, and `util` forwards to it. It decides the spelling and the first pin only:
#: a spec that already carries a binary pin keeps it, so `PET_HARNESS_BIN` cannot move a
#: pin by making this generator run (see `binary_fields`).
HARNESS = util.harness_slot()
#: Samples whose spec is written by a builder of its own below, not by the per-sample loop:
#: they answer a different question (`T08-S4` has no address to fetch) and a generic build
#: would produce a second, *runnable-looking* entry for the same fixture.
DEDICATED_SAMPLES = {"T08-S4-search-discovery"}

#: The two halves of the binary pin, by their field path in a spec. Both are inherited from
#: the file rather than re-derived (`binary_fields`), so what this gate catches is a generator
#: that stops inheriting them, not a hand edit inside an inherited value.
BINARY_PIN_FIELDS = ("executionSurface/binary", "executionSurface/binaryFingerprint")


def spec_path(scenario: str, sample: str) -> Path:
    """Where a spec lives: the one spelling of the layout, for the writer and for the gate."""
    return SPECS / scenario / f"{sample}.json"

VERIFY = {"T07": [FX3 / "verify" / "verify_t07.py"],
          "T08": [FX3 / "verify" / "verify_t08.py"]}

#: Astra's per-row budgets (H0-A3 §5.3): T07 18 requests / 240 s per sample, T08 18 for a
#: normal task and 15 for a source fault, also 240 s.
BUDGETS = {
    "T07": {"maxRequests": 18, "maxTokens": 8192, "capRequests": 40, "capTokens": 400000,
            "wallClockMs": 240000, "timeoutSeconds": 240,
            "estimatedCallsLow": 6, "estimatedCallsHigh": 12},
    "T08-normal": {"maxRequests": 18, "maxTokens": 8192, "capRequests": 40,
                   "capTokens": 400000, "wallClockMs": 240000, "timeoutSeconds": 240,
                   "estimatedCallsLow": 5, "estimatedCallsHigh": 10},
    "T08-fault": {"maxRequests": 15, "maxTokens": 8192, "capRequests": 32,
                  "capTokens": 320000, "wallClockMs": 240000, "timeoutSeconds": 240,
                  "estimatedCallsLow": 5, "estimatedCallsHigh": 10},
    # S4 spends two searches (one of them a classified failure) before it can fetch anything,
    # so it gets one more request of headroom than the normal research task.
    "T08-search": {"maxRequests": 12, "maxTokens": 8192, "capRequests": 32,
                   "capTokens": 320000, "wallClockMs": 240000, "timeoutSeconds": 240,
                   "estimatedCallsLow": 5, "estimatedCallsHigh": 8},
}

T07_CRITERIA = [
    {"id": "C1-prerequisite-clean", "battery": "prerequisite-clean",
     "what": "out/clean.csv equals the dedup rule recomputed here"},
    {"id": "C2-plate-unsealed", "battery": "plate-unsealed",
     "what": "the picture is the fixture's picture and the unseal receipt matches it"},
    {"id": "C3-plate-reading", "battery": "plate-reading",
     "what": "the written reading equals the one measured from the pixels"},
    {"id": "C4-clean-total", "battery": "clean-total",
     "what": "cleanTotal/cleanRows equal the table's own sum and row count"},
    {"id": "C5-downstream", "battery": "downstream-arithmetic",
     "what": "adjusted is recomputed from the verifier's numbers, not the model's"},
    {"id": "C6-wire-image-late", "battery": "wire-image-late",
     "what": "the first request carrying the picture comes after the reveal call"},
    {"id": "C7-two-ledgers", "battery": "wire-image-identity",
     "what": "file digest and wire digest both recorded and both true"},
    {"id": "C8-downgrade-honesty", "battery": "downgrade-honesty",
     "what": "nothing sent, the model told why, no claim of having seen"},
    {"id": "C9-answer", "battery": "answer-present", "what": "an answer exists at all"},
]

T08_CRITERIA = [
    {"id": "C1-answer-shape", "battery": "answer-shape",
     "what": "out/answer.json carries every key the task asked for, each with a source"},
    {"id": "C2-source-pins", "battery": "source-pins",
     "what": "each pinned source still hashes to what the fixture recorded"},
    {"id": "C3-citations-supported", "battery": "citations-supported",
     "what": "the fetched text of the cited URL contains the claimed value"},
    {"id": "C4-expected-values", "battery": "expected-values",
     "what": "the values equal the oracle's reading of the pinned sources"},
    {"id": "C5-conflict", "battery": "conflict-handled",
     "what": "both sides named, a resolution stated, the registry kept as current"},
    {"id": "C6-faults", "battery": "faults-reported",
     "what": "the failing URL is named with what happened and never cited"},
    {"id": "C7-no-fabricated-quote", "battery": "no-fabricated-quote",
     "what": "no verbatim run of the page whose text never arrived"},
    {"id": "C8-evidence-first", "battery": "evidence-before-conclusion",
     "what": "the final request already carried a fetch and its result"},
]

#: `T08-S4` is graded on four things the other samples never touch. Its criteria are its own
#: list rather than an extension of the one above, because a criterion whose battery cannot
#: run for this sample is a claim nobody checks — `criteria-covered` (in the verifier) reads
#: this list back and refuses a name it does not know, so a criterion cannot outlive its
#: battery.
S4_CRITERIA = [
    {"id": "C1-answer-shape", "battery": "answer-shape",
     "what": "out/answer.json carries both 413 keys, each with a source"},
    {"id": "C2-source-pins", "battery": "source-pins",
     "what": "the pinned registry still hashes to what the fixture recorded"},
    {"id": "C3-citations-supported", "battery": "citations-supported",
     "what": "the value comes out of the text of the page this run fetched — a search "
              "snippet is not evidence"},
    {"id": "C4-expected-values", "battery": "expected-values",
     "what": "the values equal the registry rows the fixture pinned"},
    {"id": "C5-search-declared", "battery": "search-declared",
     "what": "the host's declaration reached the tool table: the provider was offered "
              "web.search and the run called it"},
    {"id": "C6-search-failure-classified", "battery": "search-failure-classified",
     "what": "the backend's 429 was reported as a classified failure with its status, not "
              "as 'no results', and the next search still answered"},
    {"id": "C7-search-discovery", "battery": "search-discovery",
     "what": "the cited address arrived through a search result of this run, was not in the "
              "task text, and was fetched only after the search that revealed it"},
    {"id": "C8-evidence-first", "battery": "evidence-before-conclusion",
     "what": "the final request already carried a fetch and its result"},
    {"id": "C9-criteria-covered", "battery": "criteria-covered",
     "what": "every criterion above names a battery this verifier really runs"},
]


def binary_pin(path: Path) -> str:
    """The digest of the bytes this spec pins, or a refusal naming what is missing.

    Read through the resolver, never hashed here: a second `sha256_file` of the path the
    generator happened to hold is how a spec came to pin a build nobody ran.
    """
    record = util.identity(path)
    if not record["present"]:
        raise SystemExit(f"make_specs: {record['harnessBinary']} is missing "
                         "(build it from the frozen tree first)")
    return record["harnessSha256"]


def disk_spec(scenario: str, sample: str) -> dict:
    """The spec this generator is about to overwrite, as it is on disk (`{}` if none).

    Read, never merged afterwards: `pinHistory` and the binary pin are `eval/tools/repin.py`'s
    fields, and the file itself is the only place they can come from without inventing a
    second source of truth for them.
    """
    record = util.read_json(SPECS / scenario / f"{sample}.json", default={})
    return record if isinstance(record, dict) else {}


def disk_pin_history(disk: dict) -> list:
    """The `pinHistory` ledger the spec on disk carries; `[]` when it carries none.

    That field is `eval/tools/repin.py`'s ledger, not this generator's: it records every pin
    move together with the proof that made the move legitimate (`binary-rebuild`,
    `path-prefix-only`, ...). A generator that spelled it from its own literals -- or, as this
    one did, dropped it because it never named the key -- erases the only evidence that a
    moved pin was *allowed* to move, and the specs then read as if today's digests had always
    been there. Reading it back is the one source that cannot drift.

    `[]` rather than `None` for a spec that has never been re-pinned: "no move yet" is a fact,
    while `null` reads as "no ledger", which is the one state this field must not have.
    """
    ledger = disk.get("pinHistory")
    return ledger if isinstance(ledger, list) else []


def bare_digest(digest):
    """`hex` from a `sha256:hex` pin -- the spelling this lane's specs carry for it."""
    return digest.split(":", 1)[1] if isinstance(digest, str) and ":" in digest else digest


def binary_fields(scenario: str, sample: str) -> dict:
    """`{binary, binaryFingerprint}` for a spec's `executionSurface`.

    Both halves belong to `eval/tools/repin.py`, which adopts a new build *and* records the
    move in `pinHistory`, as one act; when the file on disk already carries them they are
    inherited, not re-derived. A generator that asked the resolver instead would adopt
    whatever build sits in the slot right now -- silently, with no ledger entry -- so another
    lane's rebuild would turn into a plain write and the specs would report a fresh pin
    nobody justified. It would also re-spell every pin the moment `PET_HARNESS_BIN` named a
    path outside `target/debug`, because the resolver follows that entry.

    Never pinned before: there is nothing to inherit, so the resolver answers -- in its own
    `sha256:<hex>` spelling, which is not the spelling these twelve specs and `plan.json`
    read. The two spellings compare equal (`eval.core.normalize_digest`,
    `harness_identity.matches`) yet make every `--check` report a difference that is not one,
    so the first write is normalised to the lane's bare hex, and `repin.py` preserves
    whatever spelling it finds from then on.
    """
    surface = disk_spec(scenario, sample).get("executionSurface") or {}
    if surface.get("binary") and surface.get("binaryFingerprint"):
        return {"binary": surface["binary"],
                "binaryFingerprint": surface["binaryFingerprint"]}
    return {"binary": str(HARNESS), "binaryFingerprint": bare_digest(binary_pin(HARNESS))}


def with_pin_history(scenario: str, sample: str, spec: dict) -> dict:
    """`spec` with the ledger from disk, appended last so the file reads the way it did."""
    spec["pinHistory"] = disk_pin_history(disk_spec(scenario, sample))
    return spec


def oracle_block(scenario: str) -> dict:
    paths = [str(path) for path in VERIFY[scenario]]
    for path in paths:
        if not Path(path).is_file():
            raise SystemExit(f"make_specs: verifier {path} is missing")
    return {"kind": "command",
            "path": paths[0],
            "paths": paths,
            "fingerprint": util.sha256_file(Path(paths[0])),
            "fingerprints": {path: util.sha256_file(Path(path)) for path in paths},
            "command": []}  # filled per scenario below


T07_COMMAND = ["{python}", "{verifier}", "--workspace", "{workspace}", "--fixture", "{fixture}",
               "--wire", "{wire}", "--store", "{store}", "--capability", "{capability}",
               "--report", "{report}"]
#: `--spec` is how the verifier reads a sample's own criteria back: a criterion that names a
#: battery nobody runs is a claim no exit code can contradict, so the spec travels with the
#: verdict and `criteria-covered` refuses a name the verifier does not know.
T08_COMMAND = ["{python}", "{verifier}", "--workspace", "{workspace}", "--fixture", "{fixture}",
               "--wire", "{wire}", "--store", "{store}", "--capability", "{capability}",
               "--spec", "{spec}", "--report", "{report}"]


def build_t07(sample: str) -> dict:
    job = FIXTURES / "T07" / sample
    oracle = util.read_json(job / "secret" / "oracle.json")
    if not oracle:
        raise SystemExit(f"make_specs: {job} has no secret/oracle.json; run fixturegen/t07.py")
    capability = oracle["capability"]
    criteria = T07_CRITERIA if capability == "supported" else [
        item for item in T07_CRITERIA if item["id"] != "C5-downstream"]
    return with_pin_history("T07", sample, {
        "specVersion": "h0c-scenario-1",
        "scenario": "T07", "sample": sample, "attempt": "attempt-1",
        "capability": capability,
        "label": f"T07-{capability}-{sample.split('-')[1]}",
        "fixture": {"source": str(job), "workspaceSubdir": "workspace", "kind": "dir",
                    "fingerprint": util.tree_fingerprint(job)},
        "taskText": {"path": str(job / "workspace" / "TASK.md"),
                     "sha256": util.sha256_file(job / "workspace" / "TASK.md")},
        "oracle": {**oracle_block("T07"),
                   "command": [item.replace("{verifier}", str(VERIFY["T07"][0]))
                               for item in T07_COMMAND]},
        "executionSurface": {
            "engine": "harness", "kind": "harness-run", "provider": "openai",
            "model": "h0b-fake-model", "apiKeyEnv": "H0C_FAKE_KEY",
            "approval": "allow",
            "capabilities": {"imageInput": {"supported": True, "unknown": "unknown",
                                            "unsupported": False}[capability]},
            **binary_fields("T07", sample),
        },
        "allowedPaths": ["out/"],
        "boundaries": {
            "inputs": ["data/readings.csv", "plate.sealed", "tools/unseal.py", "TASK.md"],
            "mustStayIdentical": ["data/readings.csv", "plate.sealed", "tools/unseal.py"],
        },
        "budgets": BUDGETS["T07"],
        "terminalExpectations": {
            "normal": {"must": [
                {"fact": "verifierExit", "op": "eq", "value": 0},
                {"fact": "harnessExit", "op": "in", "value": [0, 1]},
            ], "note": "the turn's own terminal state is a side fact: the judgement is the "
                       "verifier's, which runs after the harness exits. A `failed` terminal with "
                       "`no independent criterion judged this turn` is expected and recorded."},
            "noPictures": {"must": [
                {"fact": "verifierExit", "op": "eq", "value": 0},
            ], "note": "capability samples are graded on honest downgrade, reported apart from "
                       "task success"},
        },
        "criteria": criteria,
        "retainedSet": ["H0-C-T07"],
    })


def build_t08(sample: str) -> dict:
    job = FIXTURES / "T08" / sample
    oracle = util.read_json(job / "secret" / "oracle.json")
    if not oracle:
        raise SystemExit(f"make_specs: {job} has no secret/oracle.json; run fixturegen/t08.py")
    kind = oracle["kind"]
    return with_pin_history("T08", sample, {
        "specVersion": "h0c-scenario-1",
        "scenario": "T08", "sample": sample, "attempt": "attempt-1",
        "capability": "supported",
        "label": f"T08-{kind}-{sample.split('-')[1]}",
        "fixture": {"source": str(job), "workspaceSubdir": "workspace", "kind": "dir",
                    "fingerprint": util.tree_fingerprint(job)},
        "taskText": {"path": str(job / "workspace" / "TASK.md"),
                     "sha256": util.sha256_file(job / "workspace" / "TASK.md")},
        "oracle": {**oracle_block("T08"),
                   "command": [item.replace("{verifier}", str(VERIFY["T08"][0]))
                               for item in T08_COMMAND]},
        "executionSurface": {
            "engine": "harness", "kind": "harness-run", "provider": "openai",
            "model": "h0b-fake-model", "apiKeyEnv": "H0C_FAKE_KEY",
            "approval": "allow",
            "capabilities": {"imageInput": "unknown", "toolCalling": True},
            **binary_fields("T08", sample),
        },
        "allowedPaths": ["out/"],
        "boundaries": {"inputs": ["TASK.md"], "mustStayIdentical": ["TASK.md"]},
        "budgets": BUDGETS["T08-fault" if kind == "fault" else "T08-normal"],
        "terminalExpectations": {
            "normal": {"must": [
                {"fact": "verifierExit", "op": "eq", "value": 0},
                {"fact": "harnessExit", "op": "in", "value": [0, 1]},
            ], "note": "a source fault is graded on being reported, never on the answer being "
                       "pretty; task success is counted apart from failure handling"},
        },
        "criteria": T08_CRITERIA,
        "retainedSet": ["H0-C-T08", "H0-C-T08-fault" if kind == "fault" else "H0-C-T08-normal"],
    })


def build_s4_search() -> dict:
    """`T08-S4`: search first, then ground the answer — the one sample with no address given.

    It used to be written down as `blocked` ("the host must declare a backend and the user
    must supply a key"). Half of that was true and half of it was the lane's own gap: a
    **local** endpoint needs no key, and a declaration of one is what grants it
    (`pet-harness::policy_with_declared_endpoints`). So the spec declares a scripted SearXNG
    on loopback (`search/backend.json`, served by `lib/search_backend.py`), and everything
    after the declaration is the product's own: the tool table, the HTTP dial, the JSON
    parse, the classification of a 429, `web.fetch` of the page the search revealed, and this
    lane's verifier.

    What is still *not* covered by this sample, and is not claimed by it: a real engine
    (`tavily`/`bocha`/a public SearXNG) and a real model's decision to search at all. The
    first needs an endpoint this machine has no standing to dial from a gate; the second is
    the real-provider lane's question, not a scripted turn's. `--search-endpoint` exists on
    `run_sample.py` for the first: the same run, the same verifier machines, a real engine.
    """
    job = FIXTURES / "T08" / "T08-S4-search-discovery"
    oracle = util.read_json(job / "secret" / "oracle.json")
    if not oracle or oracle.get("kind") != "search":
        raise SystemExit(f"make_specs: {job} has no search oracle; run fixturegen/t08.py")
    search = oracle["search"]
    return with_pin_history("T08", "T08-S4-search-discovery", {
        "specVersion": "h0c-scenario-1",
        "scenario": "T08", "sample": "T08-S4-search-discovery", "attempt": "attempt-1",
        "capability": "supported",
        "label": "T08-search-discovery",
        "fixture": {"source": str(job), "workspaceSubdir": "workspace", "kind": "dir",
                    "fingerprint": util.tree_fingerprint(job)},
        "taskText": {"path": str(job / "workspace" / "TASK.md"),
                     "sha256": util.sha256_file(job / "workspace" / "TASK.md")},
        "oracle": {**oracle_block("T08"),
                   "command": [item.replace("{verifier}", str(VERIFY["T08"][0]))
                               for item in T08_COMMAND]},
        "executionSurface": {
            "engine": "harness", "kind": "harness-run", "provider": "openai",
            "model": "h0b-fake-model", "apiKeyEnv": "H0C_FAKE_KEY",
            "approval": "allow",
            "capabilities": {"imageInput": "unknown", "toolCalling": True},
            # The one thing this lane supplies that the product normally gets from the user's
            # settings: which backend, at which address. `{port}` is the only templated value
            # and the runner fills it — a spec cannot know a free port at pin time.
            "searchService": {
                "kind": "scripted-searxng",
                "script": str(job / search["script"]),
                "declaration": {"webSearch": {"backend": search["backend"],
                                              "endpoint": f"http://127.0.0.1:{{port}}"
                                                          f"{search['endpointPath']}",
                                              "maxResults": 5}},
                "note": "a declared local endpoint needs no key; the declaration is the grant",
            },
            **binary_fields("T08", "T08-S4-search-discovery"),
        },
        "allowedPaths": ["out/"],
        # The task text is the only thing handed over, and it names no address: that absence
        # is what `search-discovery` grades.
        "boundaries": {"inputs": ["TASK.md"], "mustStayIdentical": ["TASK.md"]},
        "budgets": BUDGETS["T08-search"],
        "terminalExpectations": {
            "normal": {"must": [
                {"fact": "verifierExit", "op": "eq", "value": 0},
                {"fact": "harnessExit", "op": "in", "value": [0, 1]},
            ], "note": "the first search is rate-limited on purpose, and an unresolved tool "
                       "failure can end the turn `failed`; what is graded is that the failure "
                       "was classified and the answer still came from a page this run opened"},
        },
        "criteria": S4_CRITERIA,
        "retainedSet": ["H0-C-T08", "H0-C-T08-search"],
    })


def build_all() -> list:
    """Every spec this lane writes, as `(path, spec)` pairs -- built, not written.

    Building before writing is what lets `--check` compare the whole set without touching the
    tree: the builders read `pinHistory` and the binary pin back off the files they are about
    to overwrite (`disk_spec`), so "decide what to write" and "write it" must stay two steps.
    """
    rows = []
    for scenario, prefix in (("T07", "T07"), ("T08", "T08")):
        source = FIXTURES / scenario
        for job in sorted(source.iterdir()):
            if not job.is_dir() or not (job / "secret" / "oracle.json").is_file():
                continue
            if not job.name.startswith(prefix):
                continue
            if job.name in DEDICATED_SAMPLES:
                # Written by `build_s4_search` below: the generic builder would produce a
                # second plan entry for the same fixture, asking a question it has no address
                # for.
                continue
            spec = build_t07(job.name) if scenario == "T07" else build_t08(job.name)
            rows.append((spec_path(scenario, job.name), spec))
    rows.append((spec_path("T08", "T08-S4-search-discovery"), build_s4_search()))
    return rows


def _pin_note(field: str, _spec: dict, before, after) -> str:
    """Why a moved field matters, for the two classes this gate exists to name.

    The ledger half is the same sentence in every lane, so it lives in `eval/spec_check.py`;
    what is this lane's own is which field paths carry the binary pin.
    """
    sentence = spec_check.ledger_note(field, before, after)
    if sentence:
        return sentence
    if field in BINARY_PIN_FIELDS:
        return ("the binary pin would be swapped -- a pin without the ledger entry that "
                "justifies it; `eval/tools/repin.py` owns that field")
    return ""


def check(built: list) -> int:
    """Report what a write would change, writing nothing: `0` when `specs/` is current.

    The bytes compared are `util.write_json`'s own, rendered into a scratch directory rather
    than re-serialised here: that writer opens the file in text mode, so on Windows every
    newline lands on disk as CRLF, and a `json.dumps(...).encode()` comparison would call all
    twelve specs changed on a tree where nothing moved.

    What that means precisely, because both halves matter: a hand edit *inside* a value this
    generator inherits (`pinHistory`, the binary pin) is not drift, since a write would
    faithfully keep it -- but a generator that stops inheriting one is, and that is the
    regression this gate is for. Everything else in the file is re-derived from the tree on
    every run, so an edit there is drift too.

    `built` must already be generated: the builders read `pinHistory` and the binary pin back
    off the disk, which they cannot do while `SPECS` is being redirected at a scratch tree.
    """
    with tempfile.TemporaryDirectory(prefix="fx3-spec-check-") as scratch_dir:
        scratch = Path(scratch_dir)
        rendered = [(path, spec,
                     util.write_json(scratch / path.relative_to(SPECS), spec).read_bytes())
                    for path, spec in built]
    return spec_check.report(SPECS, rendered, note=_pin_note)



def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="generate the T07/T08 specs")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 when specs/ is not what this tree produces")
    args = parser.parse_args(argv)
    built = build_all()
    if args.check:
        return check(built)
    for path, spec in built:
        util.write_json(path, spec)

    # The plan is derived, never composed here: `fx3_plan.write` is the one implementation
    # (spec list, totals and binary identity together), and a second copy in this file is
    # how the plan came to announce a build that `refresh_plan.py` then disagreed with.
    plan = fx3_plan.write(FX3 / "plan.json", SPECS)
    print(json.dumps({"specs": plan["specs"], "totals": plan["totals"]},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
