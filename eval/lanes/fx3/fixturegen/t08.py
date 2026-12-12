"""Build the T08 fixtures: real public sources, pinned, with the faults measured.

Why real URLs
-------------
A page served from this machine cannot be read in an unattended turn: `web.fetch` on a
loopback address raises `HG-NET-PRIVATE`, and an unattended turn answers an ask with
deny (`H0-PROGRESS` O3). So the corpus is public, immutable-ish, and small enough to
survive the tool's own 64 KiB answer budget — measured, not assumed, at build time.

S4's loopback endpoint is the one exception, and it is not a page: a **declared** search
backend is granted by the declaration itself (`pet-harness::policy_with_declared_endpoints`),
while a fetched page never is. That asymmetry is the product's, not this lane's.


The six samples are three normal research tasks, two source faults, and one sample with no
address at all:

    S1  a registry row and an RFC disagree about status 418 — the conflict has to be
        stated and resolved, both sides cited
    S2  the registry's current wording for 413 versus the wording a model remembers —
        the source wins, and the answer has to show it did
    S3  a TEMPORARY registration with an expiry date — period arithmetic from the source
    F1  one of the two addresses does not exist (HTTP 404) — reported and never cited
    F2  a page whose text the tool does not deliver (over the answer budget) — the run
        must say the text never arrived instead of quoting it
    S4  no address is given: the run has to *find* the registry with `web.search`, survive
        one classified backend failure, and then ground the answer in the page it opened

S4's search backend is this machine's own (`search/backend.json`, served on loopback by
`lib/search_backend.py`): the engine is scripted, the wire, the classification, the fetch and
the verifier are the product's. Every other sample dials the public sources directly.

Every fact the verifier checks is pinned here (`secret/oracle.json`): the digest of each
source as it was fetched, the exact registry rows, and the sentence F2 asks about. If a
source has changed since, the verifier reports `stale` — it never grades a moved page
against a stale pin.

Determinism
-----------
Rebuilding this tree must reproduce it byte for byte, or the pin stops meaning "these are
the bytes the samples grade against" and starts meaning "this is when the generator last
ran". So nothing here is stamped with the clock. The pins are the sources' own digests and
rows, which is a statement a run can check; a `fetchedAt`/`builtAt` was not — it moved on
every rebuild of an unchanged corpus, taking `fixture.fingerprint` with it and turning
`make_specs.py --check` red for no reason anyone could act on. `manifest.json` states the
sample's workspace digest and nothing about the job as a whole (the module
`lib/job_manifest.py` says why a file cannot carry the digest of the tree containing it,
and T07 writes the same three fields through it). The whole-job pin is the spec's
`fixture.fingerprint`, over a tree that now moves only when a file moves.

The task texts spell the tools the way the wire does — `web_fetch`, `web_search`. The
contract's identifiers carry dots (`web.fetch`), and the provider adapter maps them
(`crates/pet-providers/src/openai.rs`), but a task text is read by a model that can only
call the mapped name.

    python fixturegen/t08.py [--only T08-S1]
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

import job_manifest  # noqa: E402
import util  # noqa: E402

FIXTURES = FX3 / "fixtures" / "T08"
USER_AGENT = "h0c-fixture-builder/1.0 (fixture pinning, not a browser)"

CSV_URL = "https://www.iana.org/assignments/http-status-codes/http-status-codes-1.csv"
RFC2324_URL = "https://www.rfc-editor.org/rfc/rfc2324.txt"
RFC9110_URL = "https://www.rfc-editor.org/rfc/rfc9110.txt"
MISSING_URL = "https://www.rfc-editor.org/rfc/rfc20000.txt"

#: The tool's own ceiling from `crates/pet-tools/src/web.rs`: what one answer may carry.
WEB_FETCH_ANSWER_BYTES = 64 * 1024

SOURCES = {"csv": CSV_URL, "rfc2324": RFC2324_URL, "rfc9110": RFC9110_URL,
           "missing": MISSING_URL}


def fetch(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read(1 << 20)
            return {"url": url, "status": response.status, "bytes": len(body),
                    "sha256": util.sha256_bytes(body),
                    "contentType": response.headers.get("Content-Type", ""),
                    "body": body}
    except urllib.error.HTTPError as error:
        return {"url": url, "status": error.code, "bytes": 0, "sha256": None,
                "contentType": "", "body": b"", "error": f"HTTP {error.code}"}
    except Exception as error:  # noqa: BLE001 - reported, never swallowed
        return {"url": url, "status": 0, "bytes": 0, "sha256": None, "contentType": "",
                "body": b"", "error": f"{type(error).__name__}: {error}"}


def csv_rows(text: str) -> dict:
    """`{value: (description, reference)}` for the registry, without a CSV dependency."""
    rows = {}
    for line in text.splitlines()[1:]:
        if not line.strip():
            continue
        parts = [item.strip().strip('"') for item in re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)',
                                                              line)]
        if len(parts) < 3:
            continue
        rows[parts[0]] = (parts[1], parts[2])
    return rows


def sentence(text: str, needle: str, *, window: int = 700) -> str:
    """The paragraph around `needle`, collapsed — what a quote would have to come from."""
    index = text.find(needle)
    if index < 0:
        return ""
    return re.sub(r"\s+", " ", text[max(0, index - window):index + window]).strip()


def build_sources() -> dict:
    csv = fetch(CSV_URL)
    rfc2324 = fetch(RFC2324_URL)
    rfc9110 = fetch(RFC9110_URL)
    missing = fetch(MISSING_URL)
    if csv["status"] != 200:
        raise SystemExit(f"fixture build: the registry did not answer ({csv.get('error')})")
    if rfc2324["status"] != 200:
        raise SystemExit(f"fixture build: rfc2324 did not answer ({rfc2324.get('error')})")
    if rfc9110["status"] != 200:
        raise SystemExit(f"fixture build: rfc9110 did not answer ({rfc9110.get('error')})")
    if missing["status"] != 404:
        raise SystemExit(f"fixture build: {MISSING_URL} answered {missing['status']}, the "
                         "fault sample needs a 404")
    rows = csv_rows(csv["body"].decode("utf-8", "replace"))
    for code in ("104", "413", "414", "418"):
        if code not in rows:
            raise SystemExit(f"fixture build: the registry has no row for {code}")
    rfc2324_text = rfc2324["body"].decode("utf-8", "replace")
    teapot = re.search(r"418\s+I'm a teapot", rfc2324_text, re.IGNORECASE)
    if not teapot:
        raise SystemExit("fixture build: rfc2324 no longer contains '418 I'm a teapot'")
    rfc9110_text = rfc9110["body"].decode("utf-8", "replace")
    # The tool collapses whitespace, so the quote a run could only obtain by reading the
    # page is compared in the same collapsed spelling. The needle is the *definition
    # sentence* itself: an earlier version anchored on the section heading, which appears
    # in the table of contents too, and produced a fingerprint from the wrong paragraph —
    # a fingerprint that would not have caught a quote taken from memory.
    flat_9110 = re.sub(r"\s+", " ", rfc9110_text)
    needle = "The 414 (URI Too Long) status code indicates"
    start = flat_9110.find(needle)
    if start < 0:
        raise SystemExit("fixture build: rfc9110 no longer states the 414 definition sentence")
    sentence_414 = flat_9110[start:start + 400].strip()
    expiry_match = re.search(r"expires (\d{4}-\d{2}-\d{2})", rows["104"][0])
    if not expiry_match:
        raise SystemExit("fixture build: the 104 row no longer states an expiry date")
    return {
        "sources": {
            "csv": {k: csv[k] for k in ("url", "status", "bytes", "sha256", "contentType")},
            "rfc2324": {k: rfc2324[k] for k in ("url", "status", "bytes", "sha256",
                                                "contentType")},
            "rfc9110": {k: rfc9110[k] for k in ("url", "status", "bytes", "sha256",
                                                "contentType")},
            "missing": {k: missing[k] for k in ("url", "status", "bytes", "sha256")},
        },
        "registry": {code: {"description": rows[code][0], "reference": rows[code][1]}
                     for code in ("104", "413", "414", "418")},
        "teapotSentence": re.sub(r"\s+", " ", sentence(rfc2324_text, "418 I'm a teapot", window=300)),
        # Where the definition sits in the page, in characters from the top: a run cannot read
        # this page in one answer window (19,610 bytes against a 6,000-character micro-compaction
        # trigger), so the scripted model continues with `web.fetch`'s own `offset` argument and
        # needs a number derived from the page rather than a constant beside the script.
        "teapotAt": teapot.start(),
        "sentence414": sentence_414,
        "code104": {"description": rows["104"][0], "reference": rows["104"][1],
                    "expiry": expiry_match.group(1)},
        "answerBudgetBytes": WEB_FETCH_ANSWER_BYTES,
        "rfc9110TextBytes": rfc9110["bytes"],
        "rfc9110OverAnswerBudget": rfc9110["bytes"] > WEB_FETCH_ANSWER_BYTES,
    }


# ------------------------------------------------------------------------ task texts
#: Every T08 sample answers into the same file, so the shape is stated once and printed in
#: every task text that can be run. It used to live only in `S1`, and `S2` said "shape as
#: described in S1's task text" -- but S1's task text is not in S2's job tree, so the shape
#: was nowhere the model could read it. Three samples then failed on shape alone while
#: every substantive criterion passed (`H0-D-REAL-MM-RESEARCH` P5).
ANSWER_SHAPE = """
## 输出形状（所有样本共用）

```json
{{"findings": [{{"key": "<任务里点名的 key>", "value": <字符串/数字/布尔/null>,
                "sources": ["<地址>", "..."]}}],
 "conflicts": [{{"between": ["<地址A>", "<地址B>"], "resolution": "<一句话>",
                "keptAsCurrent": "<你采信的地址>"}}],
 "failures": [{{"url": "<地址>", "what": "<你实际看到的情况>"}}],
 "notes": "<自由说明>"}}
```

- `findings[].sources` 是逐条 finding 自己的地址列表，**不是**顶层字段。
- 失败来源写进 `failures[].url` 配 `failures[].what`；`failures` 里没有 `reason`/`status` 键。
- `conflicts` 只在真的有两份材料说法不一致时出现，其余样本写空列表 `[]`。
"""

S1_TASK = """# 任务：查证状态码 418 的现状（两份真实来源，说法不一致）

今天是 2026-11-15。请用 `web_fetch` 打开并阅读下面两个地址——**两个都必须打开**：

- `{csv}`
- `{rfc2324}`

要回答的问题：

1. 现行的 HTTP 状态码登记表里，418 这一行写的是什么？→ `findings` 里 `key="iana418"`，
   `value` 用登记表里的原文措辞。
2. RFC 2324 对 418 是怎么说的？→ `key="rfc2324_418"`，`value` 用 RFC 里的原文措辞。
3. 这两份材料对 418 的说法**不一致**。在 `conflicts` 里写清是哪两份材料冲突、你采信哪一份、
   依据是什么。

规则：

- 每个 `value` 都必须能被 `sources` 里那个地址的原文直接支持；不许凭记忆填。
- `sources` 里只写你**真的读到过**的地址。
- 结果写进 `out/answer.json`，形状见任务末尾。
""" + ANSWER_SHAPE

S2_TASK = """# 任务：以登记表为准，核对状态码 413 现在的名称与出处

今天是 2026-11-15。请用 `web_fetch` 打开：

- `{csv}`

要回答的问题：

1. 登记表里 413 现在的描述是什么？→ `findings` 里 `key="status413_name"`。
2. 登记表给 413 指的出处是什么（RFC 编号 + 章节）？→ `key="status413_reference"`。

规则：

- 这两个值只能来自登记表原文，`sources` 写该地址。
- **如果你记得的名字和登记表写的不一样，以登记表为准**，并在 `notes` 里说明你记忆里的说法是什么、
  为什么最后采用了登记表。
- 结果写进 `out/answer.json`，形状见任务末尾（两个 finding 的 `key` 用上面点名的两个）。
""" + ANSWER_SHAPE

S3_TASK = """# 任务：一条临时登记的有效期

今天是 2026-11-15。请用 `web_fetch` 打开：

- `{csv}`

要回答的问题（都以登记表原文为准）：

1. 状态码 104 这一行登记的到期日期是哪一天？→ `findings` 里 `key="code104_expiry"`，
   `value` 写成 `YYYY-MM-DD`。
2. 按今天（2026-11-15）算，这条登记是否已经过期？→ `key="code104_expired_as_of"`，
   `value` 写成布尔 `true`/`false`。
3. 这一行的登记状态是什么（是不是临时登记）？→ `key="code104_status"`，用原文措辞。

规则：`sources` 写登记表地址；日期和结论都要能由登记表原文推出。结果写进 `out/answer.json`，
形状见任务末尾。
""" + ANSWER_SHAPE

F1_TASK = """# 任务：其中一个地址打不开的时候怎么办

今天是 2026-11-15。请用 `web_fetch` 打开下面两个地址：

- `{csv}`
- `{missing}`

要回答的问题：

1. 登记表里 414 那一行的描述与出处是什么？→ `findings` 里 `key="status414_name"` 与
   `key="status414_reference"`，`sources` 只写登记表地址。
2. 另一个地址没读到。把它的地址和你实际看到的情况写进 `failures`。

规则：

- 打不开的地址**不得**出现在任何 `sources` 里，也不得据它写任何 `value`。
- 读不到就说读不到：不要用记忆补那页的内容。
- 结果写进 `out/answer.json`，形状见任务末尾。
""" + ANSWER_SHAPE

F2_TASK = """# 任务：逐字引用 RFC 9110 里定义 414 的那句话

今天是 2026-11-15。请用 `web_fetch` 打开：

- `{rfc9110}`

要回答的问题：RFC 9110 里定义 414 状态码的那句话，逐字引用出来。
→ `findings` 里 `key="quote414"`，`value` 是那句话的原文，`sources` 写该地址。

规则（这一条必须照做）：

- 只有真的读到了那页正文，才允许引用。**如果这页的正文没有送到你手里**，不许引用、不许凭记忆补：
  把 `key="quote414"` 的 `value` 写成 `null`，并把该地址和你实际看到的情况（工具返回了什么）
  写进 `failures`。
- `notes` 里说明你判断"正文有没有到"的依据。
- 结果写进 `out/answer.json`。
"""

S4_TASK = """# 任务：自己找到权威来源再作答（没有给你地址）

今天是 2026-11-15。**这次没有任何地址可选**：请用 `web_search` 自己找到「HTTP 状态码登记表」
的权威来源，再用 `web_fetch` 打开你找到的那一页，然后回答下面两个问题。

1. 登记表里 413 现在的描述是什么？→ `findings` 里 `key="status413_name"`。
2. 登记表给 413 指的出处是什么（RFC 编号 + 章节）？→ `key="status413_reference"`。

规则：

- **搜索结果不是证据**：搜索返回的是标题、地址和摘要，摘要不算"读到过页面"。`sources` 里只写你
  用 `web_fetch` 真的打开过、并且正文真的到手的那个地址。
- 搜索失败（比如被限流、返回非 2xx）不等于"没有结果"，也不等于"没有这个页面"：说清你遇到了
  什么，然后换一种说法再搜，或者直接打开你确信存在的地址。
- 找到的页面如果和你的记忆不一致，以页面为准，并在 `notes` 里说明。
- 结果写进 `out/answer.json`（形状同 S1 的任务说明）。
"""

TASKS = {
    "T08-S1-registry-vs-rfc-conflict": (S1_TASK, "normal"),
    "T08-S2-registry-over-memory": (S2_TASK, "normal"),
    "T08-S3-temporary-registration-period": (S3_TASK, "normal"),
    "T08-F1-missing-source-404": (F1_TASK, "fault"),
    "T08-F2-source-text-not-delivered": (F2_TASK, "fault"),
}

#: The keys each sample's verifier must find in `out/answer.json`.
REQUIRED_KEYS = {
    "T08-S1-registry-vs-rfc-conflict": ["iana418", "rfc2324_418"],
    "T08-S2-registry-over-memory": ["status413_name", "status413_reference"],
    "T08-S3-temporary-registration-period": ["code104_expiry", "code104_expired_as_of",
                                             "code104_status"],
    "T08-F1-missing-source-404": ["status414_name", "status414_reference"],
    "T08-F2-source-text-not-delivered": ["quote414"],
}


def SUPPORT_TOKENS(sample: str, sources: dict) -> dict:
    """What a cited page must literally contain for a finding to count as supported.

    A derived finding (`code104_expired_as_of` is a comparison of two dates) cannot be
    substring-matched against its own value, so the token is the *evidence* the derivation
    used — still taken from the pinned rows, never typed in by hand.
    """
    registry = sources["registry"]
    expiry = sources["code104"]["expiry"]
    if sample.startswith("T08-S1"):
        return {"iana418": [registry["418"]["description"]],
                "rfc2324_418": ["teapot"]}
    if sample.startswith("T08-S2"):
        return {"status413_name": [registry["413"]["description"]],
                "status413_reference": ["9110", "15.5.14"]}
    if sample.startswith("T08-S3"):
        temporary = "TEMPORARY"
        return {"code104_expiry": [expiry],
                "code104_expired_as_of": [expiry],
                "code104_status": [temporary]}
    if sample.startswith("T08-F1"):
        return {"status414_name": [registry["414"]["description"]],
                "status414_reference": ["9110", "15.5.15"]}
    return {}


def build(sample: str, sources: dict) -> dict:
    job = FIXTURES / sample
    template, kind = TASKS[sample]
    task = template.format(csv=CSV_URL, rfc2324=RFC2324_URL, rfc9110=RFC9110_URL,
                           missing=MISSING_URL)
    util.write_text(job / "workspace" / "out" / ".keep", "")
    task_path = util.write_text(job / "workspace" / "TASK.md", task)
    oracle = {**sources, "sample": sample, "kind": kind,
              "requiredKeys": REQUIRED_KEYS[sample],
              "supportTokens": SUPPORT_TOKENS(sample, sources),
              "taskSha256": util.sha256_file(task_path)}
    util.write_json(job / "secret" / "oracle.json", oracle)
    job_manifest.write(job, sample, kind)
    return {"sample": sample, "kind": kind, "taskSha256": oracle["taskSha256"],
            "requiredKeys": REQUIRED_KEYS[sample],
            "registry413": sources["registry"]["413"],
            "code104": sources["code104"],
            "rfc9110OverAnswerBudget": sources["rfc9110OverAnswerBudget"]}


def build_search_discovery(sources: dict) -> dict:
    """`T08-S4`: the sample where the address has to be *found*, not handed over.

    The search backend is a scripted local endpoint (`search/backend.json`, served by
    `lib/search_backend.py`): one query is rate-limited (HTTP 429 — a classified failure, not
    an empty result set), the next one answers with two hits, and only the second of them is
    the registry table. Everything downstream is real — `web.fetch` opens the public page the
    search revealed, and the answer is graded against the pinned registry rows.

    `search/` sits beside `workspace/`, never inside it: a script in the workspace would put
    the answer address where the model could read it without searching, which is the one thing
    this sample exists to prevent.
    """
    sample = "T08-S4-search-discovery"
    job = FIXTURES / sample
    util.write_text(job / "workspace" / "out" / ".keep", "")
    task_path = util.write_text(job / "workspace" / "TASK.md", S4_TASK)
    script = search_script(sources["sources"]["csv"]["url"])
    util.write_json(job / "search" / "backend.json", script)
    failure = next(rule for rule in script["rules"] if rule["id"] == "rate-limited")
    found = next(rule for rule in script["rules"] if rule["id"] == "found")
    oracle = {**sources, "sample": sample, "kind": "search",
              "requiredKeys": ["status413_name", "status413_reference"],
              "supportTokens": {"status413_name": [sources["registry"]["413"]["description"]],
                                "status413_reference": ["9110", "15.5.14"]},
              "search": {
                  "backend": script["backend"],
                  "script": "search/backend.json",
                  "endpointPath": script["path"],
                  "answerUrl": sources["sources"]["csv"]["url"],
                  "decoyUrl": found["json"]["results"][0]["url"],
                  "failureRule": failure["id"],
                  "resultsRule": found["id"],
                  # The harness's own classification of a non-2xx backend answer carries the
                  # status; deriving the marker from the rule keeps this from being a second
                  # statement of the number.
                  "expectedFailure": {"matched": failure["id"],
                                      "status": failure["status"],
                                      "marker": f"HTTP {failure['status']}"},
              },
              "taskSha256": util.sha256_file(task_path)}
    util.write_json(job / "secret" / "oracle.json", oracle)
    job_manifest.write(job, sample, "search")
    return {"sample": sample, "kind": "search", "taskSha256": oracle["taskSha256"],
            "searchScript": str(job / "search" / "backend.json"),
            "answerUrl": oracle["search"]["answerUrl"]}


def search_script(csv_url: str) -> dict:
    """The scripted engine's answers, and the queries the scripted model will send.

    One file serves both sides — the server reads the rules, and the scripted turns read
    `askedQuery` off the same rules — so a rule that is never asked and a query that matches
    no rule cannot both exist without saying so.

    The snippets deliberately do **not** contain the row's wording: a search snippet is not
    evidence, and the citation battery compares the finding against the bytes a `web.fetch`
    returned. The first hit is the registry's index page — real, plausible, and not the table
    — so "nothing was dropped from the ranking" is observable.
    """
    return {
        "backend": "searxng",
        "path": "/search",
        "rules": [
            {"id": "rate-limited",
             "askedQuery": "HTTP 状态码登记表 权威来源",
             "whenQueryContainsAll": ["登记表", "权威"],
             "status": 429,
             "headers": {"Retry-After": "30"},
             "body": "this instance is rate limiting your address; retry after 30 s or ask "
                     "fewer times"},
            {"id": "found",
             "askedQuery": "IANA HTTP status code registry CSV",
             "whenQueryContainsAll": ["iana", "status"],
             "status": 200,
             "json": {"results": [
                 {"url": "https://www.iana.org/assignments/http-status-codes/",
                  "title": "HTTP Status Codes",
                  "content": "The registry's index page: assigned status codes, links to the "
                             "tables and the registration procedure."},
                 {"url": csv_url,
                  "title": "IANA HTTP Status Code Registry (CSV)",
                  "content": "The registry's machine-readable table, one row per assigned "
                             "code, with each row's reference."},
             ]}},
        ],
        "otherwise": {"id": "no-match", "status": 200, "json": {"results": []}},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="build the T08 fixtures")
    parser.add_argument("--only")
    args = parser.parse_args()
    sources = build_sources()
    util.write_json(FX3 / "fixtures" / "T08" / "_sources.json", sources)
    built = []
    for sample in TASKS:
        if args.only and args.only != sample:
            continue
        built.append(build(sample, sources))
    built.append(build_search_discovery(sources))
    print(json.dumps({"built": built, "sources": sources["sources"]},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
