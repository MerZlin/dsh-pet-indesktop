"""What a generator would write, against what is on disk: one implementation.

Five lane generators answer the same question -- *is the spec on disk the one I would
write?* -- and all five answered it their own way:

    eval/lanes/real/make_specs.py             read_bytes() vs the serialiser's bytes
    eval/lanes/fx1/make_specs.py              read_json()  vs the builder's dict
    eval/lanes/fx2/make_specs.py              read_text()  vs json.dumps(...)
    eval/lanes/fx3/fixturegen/make_specs.py   its writer, into a scratch dir, then bytes
    eval/lanes/h0b/make_specs.py              its writer, into a scratch dir, then bytes

The last two agreed and shipped the same report. The other three were not wrong on
purpose -- they were never put side by side, and two of them cannot see what they were
trusted to see:

* `fx1` compares parsed payloads, so it calls a file current when only its line endings,
  its indentation or its key order moved. Measured: one spec, re-serialised at `indent=4`
  and with its keys reversed, is "equal" three different byte streams over.
* `fx2` compares text, which looks exact until Windows enters it: `read_text` translates
  CRLF to LF, so a spec whose newlines moved reads back identical. Measured: nine specs,
  one rewritten to LF (245 CRLFs gone, bytes different), `--check` still says `changed=0`.

So the sensitivity of the gate depended on which of five files you happened to run, and
a check added to one lane would have been a coin flip in the other four.

Where the line is drawn
-----------------------
**Shared here: the comparison, and the report.** Per file, hand this module the path on
disk, the document the builder produced, and *the bytes this lane's own writer produces
for it*. Then one predicate runs everywhere -- byte equality -- and one report names the
file, the field, and old -> new value.

**Left in the lane: everything upstream of that.** How documents are built, and which
fields are read back off the file about to be overwritten (`pinHistory` and the binary pin
belong to `eval/tools/repin.py`; a generator can keep them but cannot decide them). Every
lane above inherits `pinHistory` from the file it is about to overwrite, and `h0b` and `fx3`
also inherit the binary pin, because they are the two lanes that pin a build. The writer is
no longer one of the differences -- `eval/core.py` states the layout and every lane name for
it forwards there -- but this module still takes rendered bytes rather than a write function:
the bytes depend on the *encoding* (text mode writes CRLF on Windows) and on where the lane
aims its writer, not on the layout. `h0b` writes through `spec_factory.SPECS` and can only be
aimed at a scratch directory by redirecting that global, and that redirect is the lane's
business, not this file's.

Why the bytes have to come from the writer
-----------------------------------------
`write_json` opens the file in text mode, so on Windows every `\n` lands on disk as CRLF.
A lane whose writer is `write_text` therefore cannot compare `json.dumps(...).encode()`
against the file: it would call every spec changed on a tree where nothing moved. That is
now every lane -- each one renders through its own writer into a scratch directory and
passes the resulting bytes here. `real` used to be the exception (its writer was
`write_bytes`, so its bytes were LF and its serialiser *was* its writer); it now writes in
text mode like the rest, because `eval/tools/repin.py` owns the specs and writes them as
CRLF, and a spec whose line endings disagree with the tool that rewrites it is a false
drift report every single time. The `expected/` manifests beside those specs have to stay
LF for the same reason running the other way: their pin is taken over their LF bytes, so a
CRLF manifest would be a stale pin rather than a drift report.
"""
from __future__ import annotations

import json
from pathlib import Path

#: The ledger `eval/tools/repin.py` writes into a spec. Compared whole rather than walked,
#: so the report says "the pin ledger would be dropped" instead of eleven times "movedAt".
PIN_LEDGER = "pinHistory"


class _Absent:
    """A key that exists on one side of the comparison only."""

    def __str__(self) -> str:
        return "<absent>"


ABSENT = _Absent()


def _brief(value, limit: int = 100) -> str:
    """One short line for a value: a digest, or a whole ledger, without wrapping the log."""
    if value is ABSENT:
        return str(ABSENT)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def _entries(value) -> str:
    """How big a ledger is, in the words a diff line needs."""
    return "absent" if value is ABSENT else f"{len(value)} entries"


def _differences(before, after, field: str = "") -> list:
    """`(field, before, after)` for every leaf two spec payloads disagree about."""
    if field == PIN_LEDGER:
        # One moved entry is the whole story: the ledger is compared as a value, not walked,
        # so the report says "the pin ledger would change" and not eleven times "movedAt".
        return [] if before == after else [(field, before, after)]
    if type(before) is not type(after):
        return [(field, before, after)]
    if isinstance(before, dict):
        out = []
        for key in sorted(set(before) | set(after)):
            child = f"{field}/{key}" if field else key
            if key in before and key in after:
                out += _differences(before[key], after[key], child)
            else:
                out.append((child, before.get(key, ABSENT), after.get(key, ABSENT)))
        return out
    if isinstance(before, list):
        if len(before) != len(after):
            return [(field, before, after)]
        out = []
        for index, (left, right) in enumerate(zip(before, after)):
            out += _differences(left, right, f"{field}[{index}]")
        return out
    return [] if before == after else [(field, before, after)]


def differences(before, after) -> list:
    """`(field, before, after)` for every leaf two spec documents disagree about."""
    return _differences(before, after)


def _readable(path: Path) -> dict:
    """The spec at `path` as JSON -- `{}` when it is missing or is not JSON at all.

    An unparsable file is a drift in its own right (its bytes are not the rendering), and
    "every field the generator would write" is still the list worth printing.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def ledger_note(field: str, before, after) -> str:
    """The sentence for a moved `pinHistory`, and `""` for any other field.

    A ledger inside eighty lines of JSON reads like any other value, so the one drift that
    silently changes what a run *means* -- losing the proof an earlier pin move was
    allowed, or inventing one -- is spelled out in words, together with the tool that owns
    the field. Lanes whose only repin-owned field is the ledger use this directly; lanes
    that also pin the binary add their own sentence after it.
    """
    if field != PIN_LEDGER and not field.startswith((f"{PIN_LEDGER}[", f"{PIN_LEDGER}/")):
        return ""
    if after is ABSENT:
        verdict = f"the pin ledger would be dropped ({_entries(before)})"
    elif before is ABSENT:
        verdict = f"the pin ledger would be invented ({_entries(after)})"
    else:
        verdict = f"the pin ledger would change ({_entries(before)} -> {_entries(after)})"
    return f"{verdict}; `eval/tools/repin.py` owns that field"


def _drifts(root: Path, rendered: list) -> list:
    """`(relative, document, fields, would_create)` for every file a write would change."""
    out = []
    for path, document, expected in rendered:
        if path.is_file() and path.read_bytes() == expected:
            continue
        out.append((path.relative_to(root).as_posix(), document,
                    differences(_readable(path), document), not path.is_file()))
    return out


def compare(root: Path, rendered) -> list:
    """Which files a write would change: `(relative, fields, would_create)` per file.

    `rendered` is `(path on disk, the document the builder produced, the bytes this lane's
    writer produces for it)`. A missing file is a drift like any other, with `would_create`
    set: "the spec is not there" and "the spec has other bytes" are one question with two
    answers, and a generator that stopped emitting a spec has to say so.

    For a caller whose stdout is a machine contract (`real` prints JSON that a test
    parses) this is the whole answer; the prose belongs in `report`.
    """
    return [(relative, fields, missing)
            for relative, _document, fields, missing in _drifts(root, list(rendered))]


def report(root: Path, rendered, *, note=None, rewrite: str = "python make_specs.py") -> int:
    """Print what a write would change, writing nothing; `0` when the tree is current.

    `note(field, document, before, after)` returns the sentence saying why a moved field
    matters, or `""`. It is per lane because which fields a re-pin owns is per lane; a lane
    that owns no such field passes nothing, and then the closing line does not advertise
    `eval/tools/repin.py` as the remedy for a drift it has no say in.

    `rewrite` is the command that closes the loop -- the generator's own path, which is not
    the same in every lane. Everything else is the report shape `h0b` and `fx3` already
    printed: `MISSING`/`DRIFT`, one line per field, indented note, then a count.
    """
    rendered = list(rendered)
    drifted = _drifts(root, rendered)
    if not drifted:
        print(f"specs match the builder: {len(rendered)} file(s)")
        return 0
    for relative, document, fields, would_create in drifted:
        print(f"{'MISSING' if would_create else 'DRIFT'} {relative}")
        if would_create:
            print("    this spec is not on disk: a write would create it")
        elif not fields:
            print("    the bytes differ while the JSON is identical: line endings or "
                  "formatting only")
        for field, before, after in fields:
            print(f"    {field}: {_brief(before)} -> {_brief(after)}")
            sentence = note(field, document, before, after) if note else ""
            if sentence:
                print(f"        {sentence}")
    remedy = (", or `python eval/tools/repin.py` if a pin really moved" if note else "")
    print(f"specs drifted from the builder: {len(drifted)} of {len(rendered)} file(s); "
          f"nothing was written. Rewrite with `{rewrite}`{remedy}")
    return 1
