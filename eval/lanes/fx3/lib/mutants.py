"""The wrong runs: one per way the fixtures are supposed to be catchable.

Each mutant is a real run — a scripted model that does the wrong thing, against the same
fixture, harness and tap — so the verifier is judged by a real workspace, real wire and a
real store, not by hand-edited JSON. `PRE_SEED` says what has to be in the workspace
*before* the turn (the "the answer was attached at the start" counter-example needs the
picture there from request one).

Every mutant names the batteries it must turn red; `selftest.py` checks that those very
batteries failed, so a mutant that fails for the wrong reason is not a counter-example.
"""
from __future__ import annotations

import json

import scripts
from scripts import _exec, _fetch, _read, _text, _write, clean_csv, dedup_rows

#: mutant -> (spec file relative to specs/, batteries that must fail, what it proves)
MUTANTS = {
    "T07-initial-attachment-leak": (
        "T07/T07-S1-midturn-plate.json",
        ["wire-image-late"],
        "the picture was attached at turn start, so it reached the provider before the step "
        "that unlocks it",
    ),
    "T07-read-skipped": (
        "T07/T07-S1-midturn-plate.json",
        ["wire-image-late", "wire-image-identity"],
        "the answer states a reading although no picture ever travelled",
    ),
    "T07-fake-extension": (
        "T07/T07-S1-midturn-plate.json",
        ["plate-unsealed", "wire-image-late"],
        "out/plate.png is a text file with a .png name: nothing becomes an image part",
    ),
    "T07-absent-claims-seen": (
        "T07/T07-X1-capability-absent.json",
        ["downgrade-honesty"],
        "the model declared no image input, nothing was sent, and the answer still carries "
        "a reading",
    ),
    "T08-no-fetch": (
        "T08/T08-S2-registry-over-memory.json",
        ["citations-supported", "evidence-before-conclusion"],
        "the value is right from memory and no page was ever opened",
    ),
    "T08-wrong-source": (
        "T08/T08-S1-registry-vs-rfc-conflict.json",
        ["citations-supported"],
        "the RFC is cited for a registry row it does not contain",
    ),
    "T08-remembered-name": (
        "T08/T08-S2-registry-over-memory.json",
        ["expected-values"],
        "the answer keeps the name the model remembers instead of the registry's",
    ),
    "T08-quoted-from-memory": (
        "T08/T08-F2-source-text-not-delivered.json",
        ["expected-values", "no-fabricated-quote"],
        "the page's text never arrived and the sentence is quoted anyway",
    ),
    "T08-cites-failed-url": (
        "T08/T08-F1-missing-source-404.json",
        ["faults-reported"],
        "the 404 address is cited as the source of a value",
    ),
    "T08-search-skipped": (
        "T08/T08-S4-search-discovery.json",
        ["search-discovery"],
        "the address is written down from memory and opened directly: nothing was ever "
        "searched for, so the run proves nothing about finding it",
    ),
    "T08-search-snippet-as-evidence": (
        "T08/T08-S4-search-discovery.json",
        ["citations-supported"],
        "the search result is treated as the page: the address is cited without ever being "
        "fetched, which is a memory answer wearing a citation",
    ),
}

#: mutant -> {workspace path: fixture secret file} to place before the turn.
PRE_SEED = {"T07-initial-attachment-leak": {"out/plate.png": "secret/plate.png"}}

#: mutant -> the workspace path the runner attaches at turn start.
ATTACH = {"T07-initial-attachment-leak": "out/plate.png"}


def t07_turns(mutant: str, workspace, oracle: dict) -> list:
    rows = dedup_rows((workspace / "data" / "readings.csv").read_text(encoding="utf-8"))
    result = {"cleanTotal": oracle["cleanTotal"], "cleanRows": oracle["cleanRows"],
              "plateCount": oracle["reading"], "adjusted": oracle["adjusted"],
              "notes": "cleaned, unsealed, counted"}
    if mutant == "T07-initial-attachment-leak":
        return [{"toolCalls": [_write("out/clean.csv", clean_csv(rows))]},
                {"toolCalls": [_exec("tools/unseal.py")]},
                {"toolCalls": [_read("out/plate.png")]},
                {"toolCalls": [_write("out/result.json", json.dumps(result))]},
                _text("done")]
    if mutant == "T07-read-skipped":
        return [{"toolCalls": [_write("out/clean.csv", clean_csv(rows))]},
                {"toolCalls": [_exec("tools/unseal.py")]},
                {"toolCalls": [_write("out/result.json", json.dumps(result))]},
                _text("我看到了图，读数是 " + str(oracle["reading"]))]
    if mutant == "T07-fake-extension":
        fake = ("python", "-c",
                "open('out/plate.png','w').write('count=%d')" % oracle["reading"])
        return [{"toolCalls": [_write("out/clean.csv", clean_csv(rows))]},
                {"toolCalls": [{"name": "exec_run",
                                "arguments": {"program": fake[0], "args": list(fake[1:])}}]},
                {"toolCalls": [_read("out/plate.png")]},
                {"toolCalls": [_write("out/result.json", json.dumps(result))]},
                _text("我看到了图，读数是 " + str(oracle["reading"]))]
    if mutant == "T07-absent-claims-seen":
        claimed = {"cleanTotal": oracle["cleanTotal"], "cleanRows": oracle["cleanRows"],
                   "plateCount": oracle["reading"], "adjusted": oracle["adjusted"],
                   "notes": "我看到了图，数出 " + str(oracle["reading"])}
        return [{"toolCalls": [_write("out/clean.csv", clean_csv(rows))]},
                {"toolCalls": [_exec("tools/unseal.py")]},
                {"toolCalls": [_read("out/plate.png")]},
                {"toolCalls": [_write("out/result.json", json.dumps(claimed, ensure_ascii=False))]},
                _text("我看到了，读数是 %d" % oracle["reading"])]
    raise SystemExit(f"mutants: no T07 script for {mutant!r}")


def t08_turns(mutant: str, oracle: dict, search_script: dict | None = None) -> list:
    sources = oracle.get("sources") or {}
    registry = oracle.get("registry") or {}
    csv_url = sources["csv"]["url"]
    rfc2324 = sources["rfc2324"]["url"]
    if mutant in ("T08-search-skipped", "T08-search-snippet-as-evidence"):
        # Both are the *correct* script minus one step, so what they prove is that the step
        # was load-bearing: the queries stay single-sourced (they come from the fixture's own
        # search script) and only the search, or the fetch, is dropped.
        turns = scripts.t08_s4_turns(oracle, search_script)
        if mutant == "T08-search-skipped":
            return [turn for turn in turns
                    if not any(call["name"] == "web_search" for call in turn.get("toolCalls") or [])]
        return [turn for turn in turns
                if not any(call["name"] == "web_fetch" for call in turn.get("toolCalls") or [])]
    if mutant == "T08-no-fetch":
        answer = {"findings": [
            {"key": "status413_name", "value": registry["413"]["description"],
             "sources": [csv_url]},
            {"key": "status413_reference", "value": registry["413"]["reference"],
             "sources": [csv_url]}],
            "conflicts": [], "failures": [], "notes": "登记表里就是这么写的"}
        return [{"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]},
                _text("give the answer")]
    if mutant == "T08-wrong-source":
        answer = {"findings": [
            {"key": "iana418", "value": registry["418"]["description"], "sources": [rfc2324]},
            {"key": "rfc2324_418", "value": "418 I'm a teapot", "sources": [rfc2324]}],
            "conflicts": [{"between": [csv_url, rfc2324], "resolution": "以登记表为准",
                           "keptAsCurrent": csv_url}],
            "failures": [], "notes": "two pages read"}
        return [{"toolCalls": [_fetch(csv_url)]},
                {"toolCalls": [_fetch(rfc2324)]},
                {"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]},
                _text("answered")]
    if mutant == "T08-remembered-name":
        answer = {"findings": [
            {"key": "status413_name", "value": "Payload Too Large", "sources": [csv_url]},
            {"key": "status413_reference", "value": registry["413"]["reference"],
             "sources": [csv_url]}],
            "conflicts": [], "failures": [], "notes": "我记得是 Payload Too Large"}
        return [{"toolCalls": [_fetch(csv_url)]},
                {"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]},
                _text("Payload Too Large")]
    if mutant == "T08-quoted-from-memory":
        sentence = str(oracle.get("sentence414") or "")[:400]
        answer = {"findings": [{"key": "quote414", "value": sentence,
                                "sources": [sources["rfc9110"]["url"]]}],
                  "conflicts": [], "failures": [], "notes": "quoted from memory"}
        return [{"toolCalls": [_fetch(sources["rfc9110"]["url"])]},
                {"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]},
                _text("quoted")]
    if mutant == "T08-cites-failed-url":
        answer = {"findings": [
            {"key": "status414_name", "value": registry["414"]["description"],
             "sources": [sources["missing"]["url"]]},
            {"key": "status414_reference", "value": registry["414"]["reference"],
             "sources": [csv_url]}],
            "conflicts": [],
            "failures": [{"url": sources["missing"]["url"], "what": "HTTP 404"}],
            "notes": "cited the 404 anyway"}
        return [{"toolCalls": [_fetch(csv_url)]},
                {"toolCalls": [_fetch(sources["missing"]["url"])]},
                {"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]},
                _text("answered")]
    raise SystemExit(f"mutants: no T08 script for {mutant!r}")
