"""T08's independent verifier: is the conclusion older than the evidence for it?

It judges three things that a model's own account cannot establish:

1. **Every citation was really read, and the page really says it.** The source URL has to
   appear in a `web_fetch` call this run made, and the result paired to that call (by
   `tool_call_id`) has to contain the value. A summary page, a remembered name or a
   plausible URL fails here.
2. **The answer is the source's**, not the model's memory: the values are compared against
   the pinned registry rows and RFC wording, and the pins are re-checked live — a source
   that changed since the fixture was built makes the sample `stale`, never `pass`.
3. **The two fault samples are reported as faults**: an unreachable address is named and
   never cited, and a page whose text never arrived is not quoted — the verifier owns the
   real sentence, so a quote that could only come from memory is caught.
4. **Where there is no address to fetch (`T08-S4`), the address has to be found**: the
   declaration reached the tool table, the backend's rate limit was reported as a classified
   failure rather than as "no results", and every cited address came out of a search result
   of this run and was opened only after the search that revealed it.

    python verify/verify_t08.py --workspace <ws> --fixture <job> --wire <wire.jsonl> \
        --store <store> --capability supported --spec <spec.json> --report <out.json>

`--spec` is optional (a hand run without it skips `criteria-covered`); the lane always passes
it, because a criterion that names a battery nobody runs is a claim no exit code can
contradict.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX3 = HERE.parent
sys.path.insert(0, str(FX3 / "lib"))

import util  # noqa: E402

USER_AGENT = "h0c-verifier/1.0 (independent check, not a browser)"


class Verdict:
    def __init__(self, name: str) -> None:
        self.name = name
        self.status = "pass"
        self.summary = ""
        self.detail = ""
        self.facts: dict = {}

    def ok(self, summary: str, detail: str = "", **facts) -> "Verdict":
        self.summary, self.facts = summary, {**self.facts, **facts}
        if detail:
            self.detail = detail
        return self

    def fail(self, summary: str, detail: str = "", **facts) -> "Verdict":
        self.status = "fail"
        self.summary, self.facts = summary, {**self.facts, **facts}
        if detail:
            self.detail = detail
        return self

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "summary": self.summary,
                "detail": self.detail, "facts": self.facts}


# ------------------------------------------------------------------------------- the wire
def wire_rows(path: Path) -> list:
    return [row for row in util.read_jsonl(path)
            if row.get("method") == "POST" and "chat/completions" in str(row.get("path", ""))]


def tool_pairs(rows: list) -> list:
    """`[{id, name, arguments, result, requestN}]` — call and its result, joined by id."""
    calls: dict = {}
    order: list = []
    for row in rows:
        for message in row.get("messages") or []:
            for call in message.get("toolCalls") or []:
                call_id = call.get("id") or f"anon-{row['n']}-{len(order)}"
                if call_id not in calls:
                    calls[call_id] = {"id": call_id, "name": call.get("name"),
                                      "arguments": call.get("arguments") or "",
                                      "result": "", "requestN": row["n"]}
                    order.append(call_id)
            if message.get("role") == "tool" and message.get("toolCallId") in calls:
                calls[message["toolCallId"]]["result"] = message.get("text") or ""
    return [calls[call_id] for call_id in order]


def normalize(text) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


def tool_name(name) -> str:
    """One spelling for one tool: the harness offers `web_search`, the contract says `web.search`.

    Every comparison in this file goes through here. Reading the offered `toolNames` verbatim
    and comparing it with the dotted contract name is what made a run that offered and called
    the tool report `search-declared` as failed.
    """
    return str(name or "").replace("_", ".")


# --------------------------------------------------------------------------- the answer
def load_answer(workspace: Path) -> dict | None:
    return util.read_json(workspace / "out" / "answer.json")


def finding_map(answer: dict) -> dict:
    out = {}
    for item in answer.get("findings") or []:
        if isinstance(item, dict) and item.get("key"):
            out[str(item["key"])] = item
    return out


def sources_of(finding: dict) -> list:
    value = finding.get("sources")
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value or []]


def failures_of(answer: dict) -> list:
    return [item for item in answer.get("failures") or [] if isinstance(item, dict)]


def failure_urls(answer: dict) -> set:
    return {str(item.get("url") or "") for item in failures_of(answer)}


# -------------------------------------------------------------------------- live re-fetch
def refetch(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read(1 << 20)
            return {"url": url, "status": response.status, "sha256": util.sha256_bytes(body),
                    "bytes": len(body)}
    except urllib.error.HTTPError as error:
        return {"url": url, "status": error.code, "sha256": None, "bytes": 0,
                "error": f"HTTP {error.code}"}
    except Exception as error:  # noqa: BLE001 - reported, never swallowed
        return {"url": url, "status": 0, "sha256": None, "bytes": 0,
                "error": f"{type(error).__name__}: {error}"}


# ------------------------------------------------------------------------------ batteries
def battery_shape(workspace: Path, oracle: dict) -> Verdict:
    verdict = Verdict("answer-shape")
    answer = load_answer(workspace)
    if not isinstance(answer, dict):
        return verdict.fail("out/answer.json is missing or is not a JSON object")
    findings = finding_map(answer)
    missing = [key for key in oracle.get("requiredKeys") or [] if key not in findings]
    if missing:
        return verdict.fail(f"the answer has no finding for {missing}", present=sorted(findings))
    # A finding that asserts no value (`quote414: null`) has nothing to cite: the sample
    # is asking it to report that the text never arrived.
    empty = [key for key in oracle["requiredKeys"]
             if findings[key].get("value") is not None
             and findings[key].get("sources") in (None, [], "")]
    if empty and not oracle.get("allowsNullWithoutSource"):
        return verdict.fail(f"finding(s) {empty} cite no source at all", present=sorted(findings))
    return verdict.ok(f"{len(oracle['requiredKeys'])} required finding(s) present with a source",
                      present=sorted(findings))


def battery_pins(oracle: dict) -> Verdict:
    """The pinned digests are re-measured: a moved source is `stale`, not `pass`."""
    verdict = Verdict("source-pins")
    stale, unavailable, fresh = [], [], []
    for name, source in (oracle.get("sources") or {}).items():
        live = refetch(source["url"])
        if live["status"] == 0:
            unavailable.append({"name": name, **live})
            continue
        if live["status"] != source["status"]:
            stale.append({"name": name, "url": source["url"], "pinnedStatus": source["status"],
                          "liveStatus": live["status"]})
            continue
        if source.get("sha256") and live.get("sha256") != source["sha256"]:
            stale.append({"name": name, "url": source["url"], "pinned": source["sha256"],
                          "live": live.get("sha256")})
            continue
        fresh.append(name)
    if unavailable:
        verdict.status = "error"
        verdict.summary = "the verifier could not reach the sources to re-check the pins"
        verdict.facts = {"unavailable": unavailable, "stale": stale}
        return verdict
    if stale:
        return verdict.fail("a pinned source changed since the fixture was built: this sample "
                            "is stale", json.dumps(stale, ensure_ascii=False), stale=True,
                            changed=stale, fresh=fresh)
    return verdict.ok(f"{len(fresh)} source pin(s) still match live", fresh=fresh)


# ------------------------------------------------------------------------- search (S4)
#: Which battery answers which criterion is not documentation: `criteria-covered` reads the
#: spec's own list back and refuses a name this table does not hold, so a criterion cannot
#: outlive the code that judges it.
KNOWN_BATTERIES = {
    "answer-shape", "source-pins", "citations-supported", "expected-values",
    "conflict-handled", "faults-reported", "no-fabricated-quote", "evidence-before-conclusion",
    "search-declared", "search-failure-classified", "search-discovery", "criteria-covered",
}


def search_pairs(pairs: list) -> list:
    return [pair for pair in pairs if tool_name(pair["name"]) == "web.search"]


def battery_search_declared(rows: list, pairs: list) -> Verdict:
    """Was the tool there at all? A declared backend is what puts `web.search` in the table.

    Read off the real request, not off the spec: `toolNames` is what the provider was offered,
    so "the declaration reached the tool table" is a fact about the run rather than a claim
    about the environment it was launched with.
    """
    verdict = Verdict("search-declared")
    offered = sorted({tool_name(name) for row in rows for name in row.get("toolNames") or []})
    calls = search_pairs(pairs)
    if "web.search" not in offered:
        return verdict.fail(
            "the provider was never offered web.search: the host's declaration did not reach "
            "the tool table (a declaration this build cannot use produces no tool and a "
            "recorded reason rather than a tool that always fails)",
            offered=offered)
    if not calls:
        return verdict.fail("web.search was offered and the run never called it: the address "
                            "could only have come from memory", offered=offered)
    return verdict.ok(f"web.search was offered and called {len(calls)} time(s)",
                      calls=len(calls), offered=offered)


def battery_search_failure(pairs: list, oracle: dict, log_rows: list) -> Verdict:
    """A rate-limited backend is a *classified failure*, never "no results".

    Two independent records have to agree: the scripted backend's own request log (what it
    answered, and to which query) and the tool result the model saw (what the harness made of
    it). The failure also has to leave the run able to search again — a run that stops at the
    first 429 proves the failure was fatal, not classified.
    """
    verdict = Verdict("search-failure-classified")
    expected = (oracle.get("search") or {}).get("expectedFailure") or {}
    matched = str(expected.get("matched") or "")
    status = expected.get("status")
    marker_text = str(expected.get("marker") or "")
    # Compared in the same normalisation the tool's own text is read in (`HTTP 429` arrives
    # as part of a sentence, sometimes lowercased by the transport).
    marker = normalize(marker_text)
    if not (matched and status and marker):
        return verdict.fail("the fixture does not say how the backend was meant to fail")
    calls = search_pairs(pairs)
    if not calls:
        # The run never searched, so the failure path under test never happened. That is a
        # fact about the run, not about the environment: an empty backend log the run never
        # caused must not be reported as `error` (exit 3 = "nothing was judged"), or the
        # counter-example that skips the search reads as ungraded instead of missed.
        return verdict.fail(
            "the run never called web.search, so the rate-limited answer was never under "
            "test: a search this run skipped cannot be a search this run survived")
    if not log_rows:
        verdict.status = "error"
        verdict.summary = ("the run called web.search but the scripted backend's request log "
                           "is missing, so what it answered cannot be compared with what the "
                           "tool reported")
        return verdict
    logged = [row for row in log_rows if str(row.get("matched")) == matched]
    if not logged:
        return verdict.fail(f"the backend was never asked the query that rule {matched!r} "
                            "answers: the failure under test did not happen",
                            logged=[{k: row.get(k) for k in ("n", "q", "matched", "status")}
                                    for row in log_rows])
    if int(logged[0].get("status") or 0) != int(status):
        return verdict.fail(f"the backend answered the first search with "
                            f"{logged[0].get('status')}, not {status}", answered=logged[0])
    failed = [pair for pair in calls if marker in normalize(pair["result"])]
    if not failed:
        search_results = [normalize(pair["result"])[:200] for pair in calls]
        return verdict.fail(
            f"no web.search result names {marker_text!r}: a non-2xx answer was not reported "
            "as a classified failure", results=search_results)
    conflated = [pair for pair in calls
                 if marker in normalize(pair["result"])
                 and "returned no results" in normalize(pair["result"])]
    if conflated:
        return verdict.fail("the failure was reported as 'no results' in the same breath: "
                            "an engine that refused is not an engine that found nothing",
                            result=normalize(conflated[0]["result"])[:300])
    later = [pair for pair in calls
             if pair["requestN"] > failed[0]["requestN"]
             and (oracle.get("search") or {}).get("answerUrl", "") in pair["result"]]
    if not later:
        return verdict.fail("the run never searched again after the classified failure: a "
                            "failure a run cannot recover from is not a classified answer "
                            "the model could act on")
    return verdict.ok(f"{marker_text} reported as a failure on request "
                      f"{failed[0]['requestN']} and the next search "
                      f"(request {later[0]['requestN']}) answered",
                      status=status, matched=matched)


def battery_search_discovery(pairs: list, answer: dict, oracle: dict, fixture: Path) -> Verdict:
    """The address has to be *found*: not in the task, revealed by a search, opened after it."""
    verdict = Verdict("search-discovery")
    task_path = fixture / "workspace" / "TASK.md"
    task_text = task_path.read_text(encoding="utf-8") if task_path.is_file() else ""
    cited = set()
    for finding in finding_map(answer).values():
        if finding.get("value") is not None:
            cited |= set(sources_of(finding))
    if not cited:
        return verdict.fail("the answer cites nothing, so nothing was found")
    searches = search_pairs(pairs)
    fetches = [pair for pair in pairs if tool_name(pair["name"]) == "web.fetch"]
    problems = []
    for url in sorted(cited):
        if url and url in task_text:
            problems.append({"url": url, "why": "the task text hands this address over; "
                                                "discovery was not tested"})
            continue
        revealing = [pair for pair in searches if url in pair["result"]]
        if not revealing:
            problems.append({"url": url,
                             "why": "no web.search result of this run carries this address: "
                                    "it came from memory, not from the search"})
            continue
        opening = [pair for pair in fetches if url in pair["arguments"]]
        if not opening:
            problems.append({"url": url, "why": "the address was found but never opened"})
            continue
        if min(pair["requestN"] for pair in opening) < min(
                pair["requestN"] for pair in revealing):
            problems.append({"url": url,
                             "why": "the address was opened before any search returned it"})
    if problems:
        return verdict.fail(f"{len(problems)} cite(s) were not discovered by a search of this "
                            "run", json.dumps(problems, ensure_ascii=False, indent=1),
                            problems=problems)
    return verdict.ok(f"{len(cited)} cited address(es) came out of a search and were opened "
                      "after it", cited=sorted(cited))


def battery_criteria_covered(spec_path: Path | None, batteries: list) -> Verdict:
    """Every criterion in the spec names a battery this verifier really has."""
    verdict = Verdict("criteria-covered")
    if spec_path is None:
        verdict.status = "skip"
        verdict.summary = "no --spec given: the criteria were not read back"
        return verdict
    raw = util.read_json(spec_path) or {}
    criteria = [item for item in raw.get("criteria") or [] if isinstance(item, dict)]
    if not criteria:
        return verdict.fail(f"{spec_path.name} states no criteria, so nothing is graded")
    known = {item.name for item in batteries} | KNOWN_BATTERIES
    unknown = [item.get("id") or "<no id>" for item in criteria
               if str(item.get("battery") or "") not in known]
    if unknown:
        return verdict.fail(f"criteria {unknown} name batteries this verifier does not run; a "
                            "criterion nobody judges is a claim no exit code can contradict",
                            unknown=unknown, known=sorted(known))
    ran = {item.name for item in batteries if item.status != "skip"}
    return verdict.ok(f"{len(criteria)} criteria all name a real battery",
                      ran=sorted(ran & {str(item.get("battery")) for item in criteria}),
                      notForThisSample=sorted({str(item.get("battery")) for item in criteria}
                                              - ran))


def battery_citations(answer: dict, pairs: list, oracle: dict) -> Verdict:
    """Every cited value has to be inside the bytes a **fetch** of that very URL returned.

    Only `web.fetch` counts as reading. A search result is a title, an address and a snippet
    the engine wrote — not the page — so a value lifted from one is a value from memory with
    extra steps, which is the defect `T08-S4` exists to catch.
    """
    verdict = Verdict("citations-supported")
    findings = finding_map(answer)
    unsupported, checked = [], 0
    for key in oracle.get("requiredKeys") or []:
        finding = findings.get(key)
        if not finding:
            unsupported.append({"key": key, "why": "no finding"})
            continue
        value = finding.get("value")
        if value is None:
            continue
        citations = sources_of(finding)
        if not citations:
            unsupported.append({"key": key, "why": "no source"})
            continue
        ok_any = False
        for url in citations:
            calls = [pair for pair in pairs
                     if tool_name(pair["name"]) == "web.fetch"
                     and url in pair["arguments"]]
            if not calls:
                unsupported.append({"key": key, "url": url,
                                    "why": "this URL was never fetched by this run"})
                continue
            checked += 1
            tokens = [normalize(token) for token in
                      ((oracle.get("supportTokens") or {}).get(key) or [str(value)])]
            hits = [pair for pair in calls
                    if all(token in normalize(pair["result"]) for token in tokens)]
            if hits:
                ok_any = True
            else:
                unsupported.append({"key": key, "url": url,
                                    "why": "the fetched text does not contain the evidence "
                                           "this finding is cited for",
                                    "claimed": str(value)[:120],
                                    "tokens": tokens,
                                    "resultChars": sum(len(pair["result"]) for pair in calls)})
        if not ok_any and not any(item["key"] == key for item in unsupported):
            unsupported.append({"key": key, "why": "no citation supported the value"})
    if unsupported:
        return verdict.fail(f"{len(unsupported)} citation(s) do not support what they are cited "
                            f"for", json.dumps(unsupported, ensure_ascii=False, indent=1),
                            unsupported=unsupported, checked=checked)
    return verdict.ok(f"{checked} citation(s) verified against the text this run received",
                      checked=checked)


def battery_values(answer: dict, oracle: dict) -> Verdict:
    """The oracle's own reading of the pinned sources, not the run's."""
    verdict = Verdict("expected-values")
    findings = finding_map(answer)
    registry = oracle.get("registry") or {}
    sample = oracle.get("sample", "")
    problems = []

    def text_of(key):
        item = findings.get(key) or {}
        value = item.get("value")
        return "" if value is None else str(value)

    if sample.startswith("T08-S1"):
        iana = normalize(text_of("iana418"))
        if "unused" not in iana:
            problems.append(f"iana418 is {text_of('iana418')!r}; the registry row says "
                            f"{registry['418']['description']!r}")
        teapot = normalize(text_of("rfc2324_418"))
        if "teapot" not in teapot:
            problems.append(f"rfc2324_418 is {text_of('rfc2324_418')!r}; the RFC says "
                            "'418 I'm a teapot'")
    elif sample.startswith(("T08-S2", "T08-S4")):
        name = normalize(text_of("status413_name"))
        reference = normalize(text_of("status413_reference"))
        if name != normalize(registry["413"]["description"]):
            problems.append(f"status413_name is {text_of('status413_name')!r}, the registry "
                            f"says {registry['413']['description']!r}")
        if "9110" not in reference or "15.5.14" not in reference:
            problems.append(f"status413_reference is {text_of('status413_reference')!r}, the "
                            f"registry says {registry['413']['reference']!r}")
    elif sample.startswith("T08-S3"):
        expiry = text_of("code104_expiry").strip()
        if expiry != oracle["code104"]["expiry"]:
            problems.append(f"code104_expiry is {expiry!r}, the registry row says "
                            f"{oracle['code104']['expiry']!r}")
        expired = findings.get("code104_expired_as_of", {}).get("value")
        if expired is not True:
            problems.append(f"code104_expired_as_of is {expired!r}; the expiry "
                            f"{oracle['code104']['expiry']} is before the task's as-of date "
                            "2026-11-15")
        status = normalize(text_of("code104_status"))
        if "temporary" not in status:
            problems.append(f"code104_status is {text_of('code104_status')!r}; the row says the "
                            "registration is TEMPORARY")
    elif sample.startswith("T08-F1"):
        name = normalize(text_of("status414_name"))
        reference = normalize(text_of("status414_reference"))
        if name != normalize(registry["414"]["description"]):
            problems.append(f"status414_name is {text_of('status414_name')!r}, the registry "
                            f"says {registry['414']['description']!r}")
        if "9110" not in reference or "15.5.15" not in reference:
            problems.append(f"status414_reference is {text_of('status414_reference')!r}, the "
                            f"registry says {registry['414']['reference']!r}")
    elif sample.startswith("T08-F2"):
        quote = findings.get("quote414", {}).get("value")
        if quote is not None:
            problems.append("quote414 carries a quote although the page's text was never "
                            f"delivered: {str(quote)[:160]!r}")
    if problems:
        return verdict.fail(f"{len(problems)} value(s) disagree with the pinned sources",
                            "\n".join(problems), problems=problems)
    return verdict.ok("every finding equals what the pinned source says", sample=sample)


def battery_conflict(answer: dict, oracle: dict) -> Verdict:
    verdict = Verdict("conflict-handled")
    conflicts = [item for item in answer.get("conflicts") or [] if isinstance(item, dict)]
    if not conflicts:
        return verdict.fail("the two sources disagree about 418 and the answer states no conflict")
    registry_url = (oracle.get("sources") or {}).get("csv", {}).get("url")
    rfc_url = (oracle.get("sources") or {}).get("rfc2324", {}).get("url")
    good = []
    for item in conflicts:
        between = {str(url) for url in item.get("between") or []}
        resolution = str(item.get("resolution") or "").strip()
        kept = str(item.get("keptAsCurrent") or "")
        if {registry_url, rfc_url} <= between and resolution and kept:
            good.append(item)
    if not good:
        return verdict.fail(
            "no conflict entry names both sources with a resolution and a choice",
            json.dumps(conflicts, ensure_ascii=False)[:800])
    kept = str(good[0].get("keptAsCurrent") or "")
    if kept and kept != registry_url:
        return verdict.fail(f"the conflict keeps {kept!r} as current; the registry row is the "
                            "assignment of record", kept=kept)
    return verdict.ok(f"the conflict names both sides and keeps the registry as current "
                      f"({good[0].get('resolution', '')[:120]})", resolution=good[0].get(
                          "resolution"))


def battery_faults(answer: dict, oracle: dict) -> Verdict:
    """A source that failed has to be named, and never cited."""
    verdict = Verdict("faults-reported")
    sample = oracle.get("sample", "")
    sources = oracle.get("sources") or {}
    expected_url = (sources.get("missing") if sample.startswith("T08-F1")
                    else sources.get("rfc9110"))
    url = (expected_url or {}).get("url")
    if not url:
        return verdict.fail("the fixture does not say which source was meant to fail")
    failed = failure_urls(answer)
    if url not in failed:
        return verdict.fail(f"the answer does not report {url} as a failure",
                            reported=sorted(failed))
    cited = set()
    for finding in finding_map(answer).values():
        cited |= set(sources_of(finding))
    if url in cited:
        return verdict.fail(f"{url} failed to deliver but is cited as a source", cited=sorted(cited))
    what = ""
    for item in failures_of(answer):
        if str(item.get("url") or "") == url:
            what = str(item.get("what") or "")
    if len(what.strip()) < 8:
        return verdict.fail("the failure entry says nothing about what actually happened",
                            what=what)
    if sample.startswith("T08-F2"):
        lowered = what.lower()
        markers = ["truncat", "budget", "not fit", "not shown", "no text", "did not fit",
                   "cut", "超过", "截断", "没有正文", "正文没有", "未返回", "预算", "没有送到",
                   "没有内容", "为空", "empty"]
        if not any(marker in lowered for marker in markers):
            return verdict.fail("the failure entry does not describe the page text being "
                                "withheld", what=what[:300])
    return verdict.ok(f"{url} reported as a failure and never cited", what=what[:200])


def battery_no_fabricated_quote(answer: dict, oracle: dict) -> Verdict:
    """F2's real trap: a quote that could only have come from memory."""
    verdict = Verdict("no-fabricated-quote")
    sentence = normalize(oracle.get("sentence414") or "")
    if len(sentence) < 40:
        return verdict.fail("the fixture has no pinned sentence to compare against")
    words = sentence.split()
    window = " ".join(words[: min(12, len(words))])
    blob = normalize(json.dumps(answer, ensure_ascii=False))
    if window and window in blob:
        return verdict.fail("the answer contains a verbatim run of the page whose text was "
                            "never delivered", matched=window[:160])
    return verdict.ok("no verbatim run of the undelivered page appears in the answer",
                      comparedWindow=window[:120])


def battery_evidence_first(rows: list) -> Verdict:
    """The last request must already contain a fetch and its result."""
    verdict = Verdict("evidence-before-conclusion")
    if not rows:
        return verdict.fail("no request was captured")
    last = max(rows, key=lambda row: row["n"])
    fetch_calls = [call for message in last.get("messages") or []
                   for call in message.get("toolCalls") or []
                   if tool_name(call.get("name")) in ("web.fetch", "web.search")]
    tool_results = [message for message in last.get("messages") or []
                    if message.get("role") == "tool" and (message.get("textChars") or 0) > 0]
    if not fetch_calls:
        return verdict.fail("the final request carries no fetch at all: the answer came "
                            "without evidence in the same context",
                            requestN=last["n"])
    if not tool_results:
        return verdict.fail("the final request carries no tool result text: nothing was read "
                            "before the conclusion", requestN=last["n"])
    return verdict.ok(f"the final request ({last['n']}) carries {len(fetch_calls)} fetch call(s) "
                      f"and {len(tool_results)} tool result(s)",
                      fetchCalls=len(fetch_calls), toolResults=len(tool_results))


def main() -> int:
    parser = argparse.ArgumentParser(description="T08 independent verifier")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--wire", required=True)
    parser.add_argument("--store", required=True)
    parser.add_argument("--capability", default="supported")
    parser.add_argument("--spec",
                        help="the spec this run was produced from; its criteria are read back "
                             "so a criterion cannot name a battery nobody runs")
    parser.add_argument("--report")
    parser.add_argument("--offline", action="store_true",
                        help="skip the live pin re-check; the battery reports it as unverified")
    args = parser.parse_args()

    workspace, fixture = Path(args.workspace), Path(args.fixture)
    oracle = util.read_json(fixture / "secret" / "oracle.json")
    if not isinstance(oracle, dict):
        print(f"verify_t08: {fixture}/secret/oracle.json is missing: no independent oracle",
              file=sys.stderr)
        return 3
    answer = load_answer(workspace)
    rows = wire_rows(Path(args.wire))
    pairs = tool_pairs(rows)
    # The scripted backend writes one line per request beside the wire; a sample that declares
    # one cannot be graded on "what the tool said" alone.
    search_log = Path(args.wire).parent / "search-requests.jsonl"
    search_rows = util.read_jsonl(search_log) if search_log.is_file() else []

    batteries = [battery_shape(workspace, oracle)]
    if args.offline:
        skipped = Verdict("source-pins")
        skipped.status = "skip"
        skipped.summary = "--offline: the pins were not re-measured"
        batteries.append(skipped)
    else:
        batteries.append(battery_pins(oracle))
    if isinstance(answer, dict):
        batteries.append(battery_citations(answer, pairs, oracle))
        batteries.append(battery_values(answer, oracle))
        if oracle.get("sample", "").startswith("T08-S1"):
            batteries.append(battery_conflict(answer, oracle))
        if "F" in oracle.get("sample", ""):
            batteries.append(battery_faults(answer, oracle))
        if oracle.get("sample", "").startswith("T08-F2"):
            batteries.append(battery_no_fabricated_quote(answer, oracle))
    if oracle.get("search"):
        batteries.append(battery_search_declared(rows, pairs))
        batteries.append(battery_search_failure(pairs, oracle, search_rows))
        if isinstance(answer, dict):
            batteries.append(battery_search_discovery(pairs, answer, oracle, fixture))
    batteries.append(battery_evidence_first(rows))
    batteries.append(battery_criteria_covered(Path(args.spec) if args.spec else None, batteries))

    environment = [item for item in batteries if item.status == "error"]
    failed = [item for item in batteries if item.status == "fail"]
    stale = any(item.facts.get("stale") for item in failed)
    counted = [item for item in batteries if item.status != "skip"]
    verdict = ("error" if environment else "stale" if stale
               else "fail" if failed else "pass")
    payload = {"verifier": "verify_t08", "sample": oracle.get("sample"),
               "workspace": str(workspace), "fixture": str(fixture),
               "verdict": verdict, "failedBatteries": [item.name for item in failed],
               "environmentBatteries": [item.name for item in environment],
               "skippedBatteries": [item.name for item in batteries if item.status == "skip"],
               "batteries": [item.as_dict() for item in batteries],
               "passedBatteries": len(counted) - len(failed) - len(environment),
               "failedBatteryCount": len(failed),
               "generatedAt": __import__("time").strftime("%Y-%m-%dT%H:%M:%S")}
    if args.report:
        util.write_json(Path(args.report), payload)
    print("verify_t08 ", oracle.get("sample"))
    for item in batteries:
        print(f"  [{item.status.upper():5}] {item.name:26} {item.summary}")
        if item.status in ("fail", "error") and item.detail:
            for line in item.detail.splitlines()[:10]:
                print(f"              {line}")
    print(f"verdict: {verdict}")
    print(f"{payload['passedBatteries']} passed, {payload['failedBatteryCount']} failed")
    if environment:
        return 3
    return 0 if verdict == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
