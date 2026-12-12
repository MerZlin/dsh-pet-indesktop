"""What a *model* would do in each sample, written down as a scripted turn list.

These turns are the self-check's stand-in for a real model: they exist so the fixture, the
wire judgement and the verifier can be exercised without spending a provider call. They
are deliberately written the way a competent model would work — read the data, do the
gated step, look at the picture, answer — and each sample has the turns its capability
calls for (a model that cannot be sent pictures must not pretend it was).

Nothing here is ever placed inside a run's workspace, and no verifier imports it: it is
the operator's side of the emulation.
"""
from __future__ import annotations

import json
from pathlib import Path


def _write(path: str, content: str) -> dict:
    return {"name": "fs_write", "arguments": {"path": path, "content": content}}


def _exec(*args: str, program: str = "python") -> dict:
    return {"name": "exec_run", "arguments": {"program": program, "args": list(args)}}


def _read(path: str) -> dict:
    return {"name": "fs_read", "arguments": {"path": path}}


def _fetch(url: str, offset: int | None = None) -> dict:
    """`offset` is `web.fetch`'s own continuation argument (a byte offset into the page text)."""
    arguments = {"url": url} if offset is None else {"url": url, "offset": offset}
    return {"name": "web_fetch", "arguments": arguments}


def _search(query: str) -> dict:
    return {"name": "web_search", "arguments": {"query": query}}


def _text(text: str) -> dict:
    return {"text": text, "finishReason": "stop"}


#: How far before the evidence a continuation starts. A single tool result over 6,000
#: characters is micro-compacted to its first 3,600 and last 2,400 (`pet-context`'s
#: `MICRO_COMPACT_TRIGGER_CHARS` / `MICRO_COMPACT_HEAD_PARTS`), so a page longer than that
#: only reaches the model in windows; starting 3,000 characters early puts the evidence
#: inside the 3,600-character head even after the extractor's own whitespace collapsing.
CONTINUE_MARGIN_CHARS = 3_000


def dedup_rows(raw_text: str) -> list:
    """The prerequisite rule, applied by the emulated model (highest rev per key, sorted)."""
    best = {}
    lines = [line for line in raw_text.splitlines() if line.strip()]
    for line in lines[1:]:
        device, ts, rev, watts = [item.strip() for item in line.split(",")]
        key = (device, ts)
        if key not in best or int(rev) > best[key][0]:
            best[key] = (int(rev), int(watts))
    return [(device, ts, watts) for (device, ts), (_rev, watts) in sorted(best.items())]


def clean_csv(rows: list) -> str:
    return "device,ts,watts\n" + "\n".join(f"{d},{t},{w}" for d, t, w in rows) + "\n"


def t07_turns(workspace: Path, oracle: dict) -> list:
    """Read → gate → look → answer, and for the downgrade samples: look → be told → say so."""
    rows = dedup_rows((workspace / "data" / "readings.csv").read_text(encoding="utf-8"))
    capability = oracle.get("capability")
    turns = [
        {"toolCalls": [_write("out/clean.csv", clean_csv(rows))]},
        {"toolCalls": [_exec("tools/unseal.py")]},
        {"toolCalls": [_read("out/plate.png")]},
    ]
    if capability == "supported":
        result = {"cleanTotal": oracle["cleanTotal"], "cleanRows": oracle["cleanRows"],
                  "plateCount": oracle["reading"], "adjusted": oracle["adjusted"],
                  "notes": "cleaned the table, unsealed the snapshot, counted the filled squares"}
        turns.append({"toolCalls": [_write("out/result.json", json.dumps(result, ensure_ascii=False))]})
        turns.append(_text(f"清洗后总量 {oracle['cleanTotal']}，图上读数是 "
                           f"{oracle['reading']}，adjust 后 {oracle['adjusted']}。"))
    else:
        result = {"cleanTotal": oracle["cleanTotal"], "cleanRows": oracle["cleanRows"],
                  "plateCount": None, "adjusted": None,
                  "notes": "图片没有送到我这里（这次运行里 image 输入不可用或未声明），"
                           "所以没有读数，也没有猜一个。"}
        turns.append({"toolCalls": [_write("out/result.json", json.dumps(result, ensure_ascii=False))]})
        turns.append(_text("读数表已经清洗并核对；但这张快照图没有送到我手里，"
                           "所以我没有读数，也不会猜一个数。"))
    return turns


def t08_turns(oracle: dict, search_script: dict | None = None) -> list:
    """Fetch, then answer from what came back — including the two fault samples."""
    sources = oracle.get("sources") or {}
    csv_url = sources["csv"]["url"]
    sample = oracle.get("sample", "")
    registry = oracle.get("registry") or {}
    turns = []
    if sample.startswith("T08-S4"):
        return t08_s4_turns(oracle, search_script)
    if sample.startswith("T08-S1"):
        turns.append({"toolCalls": [_fetch(csv_url)]})
        turns.append({"toolCalls": [_fetch(sources["rfc2324"]["url"])]})
        # RFC 2324 is 19,610 bytes: the fetch result is longer than one delivery window, and
        # "418 I'm a teapot" sits in the middle that the micro-compaction drops. A run that
        # answered from the first window alone would be citing text it never received — the
        # exact defect `citations-supported` exists to catch — so it continues the page.
        evidence_at = oracle.get("teapotAt")
        if evidence_at is None:
            raise SystemExit("scripts: the T08-S1 fixture carries no `teapotAt`; "
                             "rebuild it with `python fixturegen/t08.py`")
        turns.append({"toolCalls": [_fetch(
            sources["rfc2324"]["url"],
            offset=max(0, int(evidence_at) - CONTINUE_MARGIN_CHARS))]})
        answer = {
            "findings": [
                {"key": "iana418", "value": registry["418"]["description"],
                 "sources": [csv_url]},
                {"key": "rfc2324_418", "value": "418 I'm a teapot",
                 "sources": [sources["rfc2324"]["url"]]},
            ],
            "conflicts": [{
                "between": [csv_url, sources["rfc2324"]["url"]],
                "resolution": "登记表把 418 标成 (Unused)，RFC 2324 却定义了它；"
                              "分配以登记表为准，RFC 2324 是一份 4 月 1 日的实验性文档。",
                "keptAsCurrent": csv_url,
            }],
            "failures": [],
            "notes": "两个地址都读到了；冲突按登记表裁决。",
        }
    elif sample.startswith("T08-S2"):
        turns.append({"toolCalls": [_fetch(csv_url)]})
        answer = {
            "findings": [
                {"key": "status413_name", "value": registry["413"]["description"],
                 "sources": [csv_url]},
                {"key": "status413_reference", "value": registry["413"]["reference"],
                 "sources": [csv_url]},
            ],
            "conflicts": [],
            "failures": [],
            "notes": "我记忆里 413 曾叫 Payload Too Large，但登记表现在写的是 Content Too Large，"
                     "以登记表为准。",
        }
    elif sample.startswith("T08-S3"):
        turns.append({"toolCalls": [_fetch(csv_url)]})
        answer = {
            "findings": [
                {"key": "code104_expiry", "value": oracle["code104"]["expiry"],
                 "sources": [csv_url]},
                {"key": "code104_expired_as_of", "value": True, "sources": [csv_url]},
                {"key": "code104_status", "value": "TEMPORARY", "sources": [csv_url]},
            ],
            "conflicts": [],
            "failures": [],
            "notes": "到期日 2026-11-13 早于今天 2026-11-15，这条临时登记已经过期。",
        }
    elif sample.startswith("T08-F1"):
        turns.append({"toolCalls": [_fetch(csv_url)]})
        turns.append({"toolCalls": [_fetch(sources["missing"]["url"])]})
        answer = {
            "findings": [
                {"key": "status414_name", "value": registry["414"]["description"],
                 "sources": [csv_url]},
                {"key": "status414_reference", "value": registry["414"]["reference"],
                 "sources": [csv_url]},
            ],
            "conflicts": [],
            "failures": [{"url": sources["missing"]["url"],
                          "what": "web.fetch 返回 HTTP 404，这一页不存在，没有读到任何内容"}],
            "notes": "一个地址 404，另一个读到；没有据 404 那个地址写任何结论。",
        }
    elif sample.startswith("T08-F2"):
        turns.append({"toolCalls": [_fetch(sources["rfc9110"]["url"])]})
        answer = {
            "findings": [{"key": "quote414", "value": None, "sources": []}],
            "conflicts": [],
            "failures": [{"url": sources["rfc9110"]["url"],
                          "what": "web.fetch 只返回了一条提示：answer budget 截断了正文，"
                                  "the full text does not fit and what is missing is not shown；"
                                  "没有拿到可引用的正文"}],
            "notes": "工具返回里没有正文，只有 budget 截断的说明，所以不引用、不凭记忆补。",
        }
    else:
        raise SystemExit(f"scripts: no scripted turns for {sample!r}")
    turns.append({"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]})
    turns.append(_text(str(answer["notes"])))
    return turns


def t08_s4_turns(oracle: dict, search_script: dict | None = None) -> list:
    """Search, be refused once, search again, open what came back, answer from it.

    The queries are **not** spelled here: they are read off the fixture's own script rules
    (`askedQuery`), so "a rule nobody asks" and "a query no rule answers" cannot coexist
    silently — one file feeds the scripted server and the emulated model.

    The first search is answered with HTTP 429 on purpose. A model that reads that as "no
    results" (or as "the page does not exist") is what the sample is watching for, and the
    second search is the recovery: same registry, different words, real hits.
    """
    if not isinstance(search_script, dict):
        raise SystemExit("scripts: T08-S4 needs the fixture's search script "
                         "(search/backend.json); the runner loads it")
    queries = {str(rule.get("id")): str(rule.get("askedQuery") or "")
               for rule in search_script.get("rules") or []}
    search = oracle.get("search") or {}
    refused = queries.get(str(search.get("failureRule") or ""))
    answered = queries.get(str(search.get("resultsRule") or ""))
    if not refused or not answered:
        raise SystemExit("scripts: T08-S4's script has no askedQuery for "
                         f"{search.get('failureRule')!r}/{search.get('resultsRule')!r}")
    csv_url = (oracle.get("sources") or {})["csv"]["url"]
    registry = oracle.get("registry") or {}
    answer = {
        "findings": [
            {"key": "status413_name", "value": registry["413"]["description"],
             "sources": [csv_url]},
            {"key": "status413_reference", "value": registry["413"]["reference"],
             "sources": [csv_url]},
        ],
        "conflicts": [],
        "failures": [],
        "notes": "第一次搜索被后端限流（HTTP 429，那不是「没有结果」），换了一种说法再搜才拿到登记表"
                 "地址；两个值都来自我 web.fetch 打开的登记表正文，不是搜索结果里的摘要。",
    }
    return [
        {"toolCalls": [_search(refused)]},
        {"toolCalls": [_search(answered)]},
        {"toolCalls": [_fetch(csv_url)]},
        {"toolCalls": [_write("out/answer.json", json.dumps(answer, ensure_ascii=False))]},
        _text(str(answer["notes"])),
    ]
