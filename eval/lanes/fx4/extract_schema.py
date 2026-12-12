"""Pin the shapes the FX verifiers read, straight out of the Rust source.

A verifier that hand-copies field names is one rename away from silently judging the
wrong thing: the store keeps writing, the summary keeps printing, and the check simply
stops finding what it looks for (`null == expected` on a missing key is the classic
fake green). So every shape this lane depends on is extracted from the source that
emits it and stored under `schema/`:

    harness-summary-keys.json    `pet-harness run` stdout, from main.rs
    store-tables.json            table -> columns, from pet-store/src/schema.rs
    terminal-payload-keys.json   TurnTerminalPayload, from pet-kernel/src/event.rs
    compaction-payload-keys.json what compaction_plan_from_event reads, from pet-context
    event-categories.json        Category variants, from pet-kernel/src/event.rs

`--check` re-extracts and compares: drift is reported as a failure, never re-pinned
silently. That is the same discipline the specs use for their fingerprints.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA = HERE / "schema"

#: This file is `eval/lanes/fx4/extract_schema.py`, three levels below the repo root, so the
#: root is `HERE.parents[2]`. The pinned shapes come from two places: the Rust sources under
#: `crates/` and the lifecycle contract under `contracts/`. Both are resolved from this file:
#: the constant that used to sit here was one machine's absolute checkout path, so the pin
#: described that machine rather than the tree it is about.
REPO_ROOT = HERE.parents[2]
CRATES_ROOT = REPO_ROOT / "crates"
CONTRACTS_ROOT = REPO_ROOT / "contracts"

#: The repo root goes on the path for `eval.core`, the tree's one JSON writer: a pinned
#: shape and a spec are the same kind of derived output and get the same spelling.
sys.path.insert(0, str(REPO_ROOT))

from eval.core import write_json  # noqa: E402

#: Where each pinned shape comes from, and which extractor parses it. The extractor is handed
#: this path and reads nothing else: a second copy of the path inside the function is how a
#: pin goes on describing a file nobody touched.
SOURCES = {
    "harness-summary-keys.json": (CRATES_ROOT / "pet-harness/src/main.rs", "summary_block"),
    "store-tables.json": (CRATES_ROOT / "pet-store/src/schema.rs", "create_tables"),
    "terminal-payload-keys.json": (CRATES_ROOT / "pet-kernel/src/event.rs",
                                   "struct:TurnTerminalPayload"),
    "compaction-payload-keys.json": (CRATES_ROOT / "pet-context/src/lib.rs",
                                     "fn:compaction_plan_from_event"),
    "event-categories.json": (CRATES_ROOT / "pet-kernel/src/event.rs", "enum:Category"),
    "contract-keys.json": (CONTRACTS_ROOT / "turn-lifecycle.schema.json", "json_schema"),
}

#: The `$defs` the FX verifiers read out of the lifecycle contract, because they are
#: the durable objects a cancel / a recovery / a terminal is judged from.
CONTRACT_DEFS = ("cancelPayload", "toolResolution", "resumePayload", "terminalPayload",
                 "budgetMeasurement")


def _text(source: Path) -> str:
    return source.read_text(encoding="utf-8", errors="replace")


def contract_keys(source: Path) -> dict:
    raw = json.loads(_text(source))
    defs = raw.get("$defs") or {}
    out = {}
    for name in CONTRACT_DEFS:
        node = defs.get(name)
        if not isinstance(node, dict):
            raise SystemExit(f"turn-lifecycle.schema.json has no $def {name}")
        out[name] = sorted((node.get("properties") or {}).keys())
    for enum_name in ("toolOutcome", "pairState", "terminalState"):
        node = defs.get(enum_name) or {}
        values = node.get("enum") or (node.get("oneOf") or [{}])[0].get("enum")
        if values:
            out[f"{enum_name}Values"] = list(values)
        elif "$ref" in node:
            target = str(node["$ref"]).split("/")[-1]
            deeper = defs.get(target) or {}
            values = deeper.get("enum")
            if values:
                out[f"{enum_name}Values"] = list(values)
    return out


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _block_after(text: str, marker: str, *, open_token: str, close_token: str) -> str:
    start = text.index(marker)
    start = text.index(open_token, start)
    depth, index = 0, start
    while index < len(text):
        if text[index] == open_token:
            depth += 1
        elif text[index] == close_token:
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
        index += 1
    raise ValueError(f"unbalanced {open_token} after {marker!r}")


def summary_block(source: Path) -> list:
    text = _text(source)
    # `run()` prints the one-shot summary; `serve` prints a different object.
    block = _block_after(text, "let summary = json!({", open_token="{", close_token="}")
    keys = re.findall(r'^\s{8}"([A-Za-z][A-Za-z0-9]*)":', block, re.MULTILINE)
    return sorted(dict.fromkeys(keys))


def create_tables(source: Path) -> dict:
    text = _text(source)
    tables = {}
    for match in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", text, re.S):
        name, body = match.group(1), match.group(2)
        columns = []
        for line in body.splitlines():
            line = line.strip().rstrip(",")
            if not line or line.startswith(("UNIQUE", "PRIMARY", "FOREIGN", "CHECK")):
                continue
            token = line.split()[0]
            if token in {"--"} or token.startswith("--"):
                continue
            columns.append(token)
        tables[name] = columns
    return tables


def _struct_fields(source: Path, struct_name: str) -> list:
    text = _text(source)
    block = _block_after(text, f"pub struct {struct_name} {{",
                         open_token="{", close_token="}")
    fields = re.findall(r"^\s{4}pub ([a-z_][a-z0-9_]*):", block, re.MULTILINE)
    return sorted({_camel(name) for name in fields})


def terminal_payload_keys(source: Path) -> list:
    return _struct_fields(source, "TurnTerminalPayload")


def compaction_payload_keys(source: Path) -> list:
    text = _text(source)
    start = text.index("pub fn compaction_plan_from_event(")
    end = text.index("\n}\n", start)
    body = text[start:end]
    keys = set(re.findall(r'payload\s*\.\s*get\("([A-Za-z0-9_]+)"\)', body))
    keys |= set(re.findall(r'payload\s*\.\s*pointer\("/?([A-Za-z0-9_/]+)"\)', body))
    # Nested reads (`/eventRange/fromSequence`) count by their root segment too.
    expanded = set()
    for key in keys:
        expanded.add(key)
        expanded.add(key.split("/")[0])
    return sorted(expanded)


def event_categories(source: Path) -> list:
    text = _text(source)
    block = _block_after(text, "pub enum Category {", open_token="{", close_token="}")
    names = re.findall(r"^\s{4}([A-Z][A-Za-z]*)", block, re.MULTILINE)
    out = []
    for name in names:
        out.append(re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower())
    return sorted(set(out))


EXTRACTORS = {
    "summary_block": summary_block,
    "create_tables": create_tables,
    "struct:TurnTerminalPayload": terminal_payload_keys,
    "fn:compaction_plan_from_event": compaction_payload_keys,
    "enum:Category": event_categories,
    "json_schema": contract_keys,
}


def render() -> dict:
    return {name: EXTRACTORS[how](path) for name, (path, how) in SOURCES.items()}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    rendered = render()
    problems = []
    for name, payload in rendered.items():
        target = SCHEMA / name
        if arguments.check:
            if not target.is_file():
                problems.append(f"absent pin: {name}")
                continue
            pinned = json.loads(target.read_text(encoding="utf-8"))
            if pinned != payload:
                added = sorted(set(_flatten(payload)) - set(_flatten(pinned)))
                removed = sorted(set(_flatten(pinned)) - set(_flatten(payload)))
                problems.append(f"{name}: drift (added {added}, removed {removed})")
        else:
            write_json(target, payload)
    if arguments.check:
        if problems:
            print("\n".join(problems))
            return 1
        print(f"schema pins match the source: {len(rendered)} file(s)")
        return 0
    for name, payload in rendered.items():
        size = len(payload) if hasattr(payload, "__len__") else 0
        print(f"pinned {name}: {size} entr(ies)")
    return 0


def _flatten(payload) -> list:
    if isinstance(payload, dict):
        rows = []
        for key, value in payload.items():
            rows.append(str(key))
            rows.extend(f"{key}.{item}" for item in _flatten(value))
        return rows
    if isinstance(payload, list):
        return [str(item) for item in payload]
    return [str(payload)]


if __name__ == "__main__":
    sys.exit(main())
