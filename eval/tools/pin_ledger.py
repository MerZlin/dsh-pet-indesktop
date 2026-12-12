"""`eval/PIN-HISTORY.json` states facts: one row per moved asset, not one per pin site.

A re-pin moves *one asset* -- a rebuilt binary, a re-copied directory -- and that one move
lands in every pin that already held its digest. The ledger used to record one row per
landing: 108 rows for one binary digest change, each repeating the same `old`, the same
`new` and the same `source`, differing only in `what`/`spec`/`cell`. A reader could not
tell 108 moved assets from one move with 108 sites, and the tool that consumes the file
(`eval/tools/unpin.py`) does not read those three fields at all: it matches by value.

So the row is the *move*, and where it landed is that row's coverage:

    {
      "at": "2026-11-29T07:16:14",            when the move was made
      "kind": "binary-rebuild",               which proof allowed it
      "source": "D:\\\\…\\\\target\\\\debug\\\\pet-harness.exe",
      "old": "sha256:…", "new": "sha256:…",
      "detail": "… is a build output; there is no archive copy",
      "specCount": 60, "siteCount": 108,      what a reviewer checks against the corpus
      "specs": [                              one row per spec the move landed in
        {"spec": "lanes/h0b/specs/CAP/CAP-A-allow-exec.json",
         "cell": "CAP/CAP-A-allow-exec@attempt-1",
         "digestVersion": "h0b-tree-0",
         "sites": [{"what": "fixture", "path": "fixture.fingerprint"}, …]}
      ]
    }

Three things about that shape are load-bearing rather than cosmetic:

* **`specCount`/`siteCount` are recomputed from `specs`** by `summarize()` and re-checked
  by `problems()`. They are the two numbers the A9 acceptance reads ("rows == moved
  assets", "coverage == the sites that really moved"), so they must not be able to drift
  from the rows they summarise.
* **`digestVersion` is per spec, not per move.** One binary move is `h0b-tree-0` in one
  lane and `fx3-tree-0` in another; a per-move field could only keep one of them, and the
  lane whose spelling got dropped is the lane whose verification version is no longer
  recorded.
* **`path` is the JSON path inside the spec, or `null`.** A row folded from the
  pre-contract ledger (`fold`) has only the role the old `what` field named; `fold` proves
  the path when exactly one field of the spec now holds the new digest under that role,
  and states `null` when it cannot. A guessed path would be worse than an absent one: the
  revert cross-checks paths, so a wrong path reads as drift that never happened.

Nothing is deleted on the way in. `fold` rewrites per-site rows into moves and keeps the
spec, the cell, the pin role and the count; an audit reads the same facts it used to, in
one place instead of 108.
"""
from __future__ import annotations

from pathlib import Path

from eval import core, pool

#: The ledger file. `repin.write` and `unpin` both act on this path, so it is named here
#: once instead of twice.
LEDGER = pool.EVAL_ROOT / "PIN-HISTORY.json"

#: What makes two rows *the same move*. `kind` belongs in it -- a rebuild and a
#: path-prefix-only re-pin are different decisions even if they touch one file -- and
#: `at`/`detail` do not: those describe the run, not which asset it moved.
IDENTITY = ("source", "old", "new", "kind")

#: Keys inside a spec that record a move instead of holding a pin. A revert must not
#: rewrite them: the record is the evidence that the move happened.
RECORD_KEYS = ("pinHistory",)


class LedgerError(ValueError):
    """A row cannot be read as a move. Never a verdict about the pins."""


# ------------------------------------------------------------------ digest spellings
def spellings(digest) -> tuple:
    """Both ways a pin of this digest may appear: `sha256:<hex>` and bare `<hex>`.

    The ledger records the prefixed form; fx3's own dialect writes bare hex. A revert that
    only knew one spelling would report 11 of 107 sites as "already reverted", which is
    the difference between a rollback that works and a rollback that says it did.
    """
    text = str(digest)
    bare = text.split(":", 1)[1] if text.startswith("sha256:") else text
    return text, bare


def _mapping(old, new) -> dict:
    """`{new spelling: old spelling}`, so a match keeps the spelling it found."""
    return dict(zip(spellings(new), spellings(old)))


# ------------------------------------------------------------ walking a spec by value
def replace_values(node, old: str, new: str, *, trail: str = "", skip=RECORD_KEYS) -> list:
    """Replace every spelling of `new` with the matching `old`, keeping the move record.

    Matching is by value, not by label: the history's `what` is a label written by the
    tool that moved the pin, and a revert that searched by label would rewrite whichever
    field the label happened to name. Returns the JSON path of every site it changed.
    """
    pairs = _mapping(old, new)
    hits = []

    def walk(current, here):
        if isinstance(current, dict):
            for key, value in current.items():
                path = f"{here}.{key}" if here else str(key)
                if key in skip:
                    continue
                if isinstance(value, str) and value in pairs:
                    current[key] = pairs[value]
                    hits.append(path)
                else:
                    walk(value, path)
        elif isinstance(current, list):
            for index, value in enumerate(current):
                path = f"{here}[{index}]"
                if isinstance(value, str) and value in pairs:
                    current[index] = pairs[value]
                    hits.append(path)
                else:
                    walk(value, path)

    walk(node, trail)
    return hits


def find_values(node, digest, *, trail: str = "", skip=RECORD_KEYS) -> list:
    """Every JSON path where `digest` currently sits, in either spelling. Reads only."""
    wanted = set(spellings(digest))
    hits = []

    def walk(current, here):
        if isinstance(current, dict):
            for key, value in current.items():
                path = f"{here}.{key}" if here else str(key)
                if key in skip:
                    continue
                if isinstance(value, str) and value in wanted:
                    hits.append(path)
                else:
                    walk(value, path)
        elif isinstance(current, list):
            for index, value in enumerate(current):
                path = f"{here}[{index}]"
                if isinstance(value, str) and value in wanted:
                    hits.append(path)
                else:
                    walk(value, path)

    walk(node, trail)
    return hits


def role_of_path(path: str) -> str | None:
    """The pin role a JSON path names, in `eval.spec.pins()`'s vocabulary.

    Only the shapes that carry a name are mapped; a path whose role cannot be read from
    the path alone (`oracle.sources[2].fingerprint` needs the source's own name) comes
    back `None`, which is how a fold knows to state the role without inventing a location.
    """
    if path == "fixture.fingerprint":
        return "fixture"
    if path == "taskText.sha256":
        return "taskText"
    if path == "oracle.fingerprint":
        return "oracle"
    if path.startswith("oracle.fingerprints."):
        return f"oracle:{Path(path.split('.', 2)[2]).name}"
    for surface in ("surface", "executionSurface"):
        if path == f"{surface}.kind":
            return None
        if path.startswith(f"{surface}.") and path.endswith("Fingerprint"):
            return path[len(surface) + 1:-len("Fingerprint")]
    return None


# ------------------------------------------------------------------------ the document
def load(path=None) -> dict:
    """The ledger document. An absent file is an empty ledger, not an error."""
    path = Path(path) if path is not None else LEDGER
    if not path.is_file():
        return {"entries": []}
    try:
        ledger = core.read_json(path)
    except ValueError as error:
        raise LedgerError(f"{path}: the ledger is not JSON ({error})") from error
    if not isinstance(ledger, dict):
        raise LedgerError(f"{path}: the ledger is {type(ledger).__name__}, not an object")
    return ledger


def save(ledger: dict, path=None) -> Path:
    return core.write_json(Path(path) if path is not None else LEDGER, ledger)


def moves(ledger: dict) -> list:
    return list(ledger.get("entries") or [])


# --------------------------------------------------------------------- rows and counts
def move_id(entry: dict) -> tuple:
    missing = [key for key in IDENTITY if key not in entry]
    if missing:
        raise LedgerError(f"{entry.get('kind') or entry.get('new')}: row states no {missing}")
    return tuple(entry[key] for key in IDENTITY)


def coverage(entry: dict) -> list:
    rows = entry.get("specs")
    if not isinstance(rows, list):
        raise LedgerError(
            f"{entry.get('new')}: row has no `specs` coverage list -- it is either the "
            "pre-contract shape (one row per site) or not a ledger row at all; run "
            "`python eval/tools/repin.py --write` to fold it")
    return rows


def sites_of(entry: dict) -> list:
    return [site for row in coverage(entry) for site in row.get("sites") or []]


def site_count(entry: dict) -> int:
    return len(sites_of(entry))


def spec_count(entry: dict) -> int:
    return len(coverage(entry))


def counts(entries) -> dict:
    """`{moves, specs, sites}` for a list of moves -- the three numbers a report states."""
    return {"moves": len(entries),
            "specs": sum(spec_count(entry) for entry in entries),
            "sites": sum(site_count(entry) for entry in entries)}


def problems(entry: dict) -> list:
    """Everything this row says that its own coverage does not support. Empty is healthy."""
    found = []
    try:
        rows = coverage(entry)
        move_id(entry)
    except LedgerError as error:
        return [str(error)]
    if entry.get("specCount") != len(rows):
        found.append(f"specCount says {entry.get('specCount')}, the coverage lists "
                     f"{len(rows)} specs")
    counted = sum(len(row.get("sites") or []) for row in rows)
    if entry.get("siteCount") != counted:
        found.append(f"siteCount says {entry.get('siteCount')}, the coverage holds "
                     f"{counted} sites")
    for row in rows:
        if not row.get("spec"):
            found.append(f"a coverage row names no spec: {row}")
        for site in row.get("sites") or []:
            if not isinstance(site, dict) or "what" not in site:
                found.append(f"{row.get('spec')}: a site states no pin role: {site}")
            elif site.get("path") is not None and not isinstance(site["path"], str):
                found.append(f"{row.get('spec')}: site path is {site['path']!r}")
    seen = [row.get("spec") for row in rows]
    if len(seen) != len(set(seen)):
        found.append("one spec is listed twice in the same move")
    reverted = [key for key in ("revertedAt", "revertedBy") if key in entry]
    if len(reverted) == 1:
        found.append("a reverted move states only one of revertedAt/revertedBy")
    return found


# ------------------------------------------------------------------------ summarizing
def site(what, path) -> dict:
    return {"what": what, "path": path}


def coverage_row(spec: str, cell, digest_version, sites) -> dict:
    """One spec's share of a move: its cell, its pin version, and the fields that moved."""
    unique = {(item["what"], item["path"]): item for item in sites}
    ordered = [unique[key] for key in sorted(unique, key=lambda k: (k[1] or "", k[0]))]
    return {"spec": spec, "cell": cell, "digestVersion": digest_version, "sites": ordered}


def summarize(*, at, kind, source, old, new, detail, coverage_rows) -> dict:
    """One move, with its counts recomputed from the spec rows it landed in."""
    rows = sorted((dict(row) for row in coverage_rows), key=lambda row: row["spec"])
    entry = {"at": at, "kind": kind, "source": source, "old": old, "new": new,
             "detail": detail,
             "specCount": len(rows),
             "siteCount": sum(len(row.get("sites") or []) for row in rows),
             "specs": rows}
    return entry


def _merge(into: dict, entry: dict) -> dict:
    """Fold two records of the same move into one. Coverage unions; nothing is dropped."""
    rows = {row["spec"]: row for row in into["specs"]}
    for row in entry["specs"]:
        if row["spec"] not in rows:
            rows[row["spec"]] = row
            continue
        held = rows[row["spec"]]
        held["sites"] = coverage_row(row["spec"], None, None,
                                      (held.get("sites") or []) + (row.get("sites") or [])
                                      )["sites"]
        for key in ("cell", "digestVersion"):
            if not held.get(key) and row.get(key):
                held[key] = row[key]
    merged = summarize(at=into.get("at") or entry.get("at"), kind=into["kind"],
                       source=into["source"], old=into["old"], new=into["new"],
                       detail=into.get("detail") or entry.get("detail"),
                       coverage_rows=rows.values())
    for key in ("revertedAt", "revertedBy"):
        inherited = into.get(key) or entry.get(key)
        if inherited:
            merged[key] = inherited
    return merged


def _holding_paths(spec_path: Path, digest, cache: dict):
    """`find_values` for one spec, or `None` when the spec cannot be read (or is gone)."""
    key = str(spec_path)
    if key not in cache:
        try:
            cache[key] = core.read_json(spec_path)
        except (OSError, ValueError):
            cache[key] = None
    raw = cache[key]
    if raw is None:
        return None
    return find_values(raw, digest)


def _legacy_entry(row: dict, *, root: Path, updated_at, cache: dict) -> dict:
    """A pre-contract row -- one per site -- read back as one move's coverage.

    The old shape recorded `what` but never the field it touched, so the path is proved
    here: the spec is asked where the new digest currently sits, and the site takes that
    path only when exactly one field answers to this row's role. Otherwise the role is
    kept and the path says `null`, which is the truth about what the old ledger recorded.
    """
    spec = row.get("spec")
    if not spec:
        raise LedgerError(f"{row.get('new')}: a pre-contract row names no spec")
    what = row.get("what")
    found = _holding_paths(root / spec, row["new"], cache) or []
    matching = [path for path in found if role_of_path(path) == what]
    path = matching[0] if len(matching) == 1 else None
    return summarize(at=row.get("at") or updated_at, kind=row["kind"], source=row["source"],
                     old=row["old"], new=row["new"], detail=row.get("detail"),
                     coverage_rows=[coverage_row(spec, row.get("cell"),
                                                  row.get("digestVersion"),
                                                  [site(what, path)])])


def _summarized_entry(row: dict) -> dict:
    """A row that already states coverage: re-counted from its own spec rows, marks kept."""
    move_id(row)  # a row that cannot name its move cannot be folded
    entry = summarize(at=row.get("at"), kind=row.get("kind"), source=row.get("source"),
                      old=row.get("old"), new=row.get("new"), detail=row.get("detail"),
                      coverage_rows=[coverage_row(held["spec"], held.get("cell"),
                                                  held.get("digestVersion"),
                                                  held.get("sites") or [])
                                     for held in row["specs"]])
    for key in ("revertedAt", "revertedBy"):
        if row.get(key):
            entry[key] = row[key]
    return entry


def fold(entries, *, root=None, updated_at=None) -> list:
    """Fold ledger rows -- pre-contract per-site rows and summarized rows alike -- into moves.

    Rows are merged by `move_id`, so a per-site row and a summarized row of the same move
    end up as one. `updated_at` is the only timestamp a pre-contract row has ever had
    (the ledger's own write stamp), which is why it is what those rows are folded with
    rather than a fabricated per-row time.
    """
    root = Path(root) if root is not None else pool.EVAL_ROOT
    cache, moves, order = {}, {}, []
    for row in entries:
        entry = (_summarized_entry(row) if isinstance(row.get("specs"), list)
                 else _legacy_entry(row, root=root, updated_at=updated_at, cache=cache))
        key = move_id(entry)
        if key in moves:
            moves[key] = _merge(moves[key], entry)
        else:
            moves[key] = entry
            order.append(key)
    return [moves[key] for key in sorted(order, key=lambda key: (
        moves[key].get("at") or "", key[0] or "", key[1] or "", key[2] or ""))]

