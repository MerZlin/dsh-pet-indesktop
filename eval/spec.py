"""One spec version, at the import boundary.

Two dialects grew in H0 because two lanes needed different facts:

    h0b-1            `ids.{scenario,sample,attempt}`, `surface.kind`, `criteria`
    h0c-scenario-1   flat `scenario/sample/attempt`, `taskText`, `executionSurface`,
                     `artifacts`/`counterexamples`/`dryRun`

They are the same thing said twice, and every consumer that asked "which field holds the
scenario?" answered for one of them. This module is the boundary where that stops: it
reads either dialect and hands back one `EvalSpec`. A lane keeps its own file format (it
is evidence of what was run), and nothing downstream has to know which format that was.

Normalising is not judging. Whether a cell passes is `verify.py`'s question, and whether
the asset is still current is `core.check_pin`'s; this module only refuses specs it cannot
read, with the reason.
"""
from __future__ import annotations

from pathlib import Path

from . import core, harness_identity

#: The version new specs are written in. Old dialects normalise *into* this model.
CANONICAL_SPEC_VERSION = "eval-spec-1"

#: Dialects this build can read.
#:
#: `h0b-scenario-1` is the third one, found by `eval validate` after the migration: the
#: same flat shape as `h0c-scenario-1` with an `h0b` version string, written by the H0-C
#: FX1 lane for its real-turn specs. It normalises like any other flat dialect.
DIALECTS = ("h0b-1", "h0b-scenario-1", "h0c-scenario-1")

#: Dialects that carry identity at the top level rather than under `ids`.
FLAT_DIALECTS = ("h0b-scenario-1", "h0c-scenario-1")

#: Keys every spec must state, whatever the dialect. A missing one makes the spec
#: unreadable: a runner that guessed would be deciding what the spec was supposed to.
REQUIRED = (
    "fixture",
    "oracle",
    "allowedPaths",
    "boundaries",
    "budgets",
    "terminalExpectations",
    "criteria",
)


class SpecError(core.SpecError):
    """The spec cannot be read as written."""


class EvalSpec:
    """The normalised model both dialects collapse into."""

    def __init__(self, path: Path, raw: dict, dialect: str) -> None:
        self.path = Path(path)
        self.raw = raw
        self.dialect = dialect
        problems = shape_problems(raw, dialect)
        if problems:
            raise SpecError(f"{self.path.name}: " + "; ".join(problems))

    # -- identity ------------------------------------------------------------------
    @property
    def ids(self) -> dict:
        if self.dialect not in FLAT_DIALECTS:
            ids = self.raw["ids"]
            return {"scenario": ids["scenario"], "sample": ids["sample"],
                    "attempt": ids.get("attempt", "attempt-1")}
        return {"scenario": self.raw["scenario"], "sample": self.raw["sample"],
                "attempt": self.raw.get("attempt", "attempt-1")}

    @property
    def label(self) -> str:
        return self.raw.get("label") or f"{self.ids['scenario']}/{self.ids['sample']}"

    @property
    def cell_id(self) -> str:
        ids = self.ids
        return f"{ids['scenario']}/{ids['sample']}@{ids['attempt']}"

    # -- what it grades ------------------------------------------------------------
    @property
    def fixture(self) -> dict:
        return self.raw["fixture"]

    @property
    def fixture_source(self) -> str:
        return str(self.raw["fixture"].get("source"))

    @property
    def fixture_pin(self) -> str | None:
        return self.raw["fixture"].get("fingerprint")

    @property
    def oracle(self) -> dict:
        return self.raw["oracle"]

    @property
    def surface(self) -> dict:
        """`surface` and `executionSurface` are the same field under two names."""
        return self.raw.get("surface") or self.raw.get("executionSurface") or {}

    @property
    def surface_kind(self) -> str:
        return str(self.surface.get("kind") or "unknown")

    @property
    def retained_set(self) -> list:
        return list(self.raw.get("retainedSet") or [])

    @property
    def task_text_path(self) -> str | None:
        text = self.raw.get("taskText") or {}
        return text.get("path")

    @property
    def criteria(self) -> list:
        return list(self.raw.get("criteria") or [])

    # -- what it costs --------------------------------------------------------------
    def budgets(self) -> dict:
        budgets = self.raw["budgets"]
        return {
            "maxRequests": int(budgets.get("maxRequests", 0)),
            "capTokens": int(budgets.get("capTokens", 0)),
            "wallClockMs": int(budgets.get("wallClockMs", 0)),
            "timeoutSeconds": float(budgets.get("timeoutSeconds", 0)),
        }

    # -- pins -----------------------------------------------------------------------
    def pins(self, version: str) -> list:
        """Every fingerprint this spec promises, re-read from disk under `version`.

        Where a dialect stores the pin decides nothing here: the model asks the same
        question of both. `EvalSpec.pins` returning an empty list is itself a failure --
        a spec that pins nothing cannot notice that its fixture moved.
        """
        rows = []

        def row(what, source, pinned, *, kind="dir", paths=None):
            declared = Path(source)
            # A pin that names the canonical harness build is re-read from whatever
            # `PET_HARNESS_BIN` resolves to, so a pin can never quietly describe a different
            # build than the one a run would spawn. Every other pinned path is read as
            # written.
            source = harness_identity.pin_source(declared)
            raw_pin = pinned
            pinned = core.normalize_digest(pinned)
            actual = core.fingerprint_of(source, version=version, kind=kind, paths=paths)
            entry = {"what": what, "source": str(source), "pinned": pinned,
                     "rawPinned": raw_pin, "actual": actual, "digestVersion": version}
            if source != declared:
                entry["declaredSource"] = str(declared)
            if not isinstance(pinned, str) or not core.PIN_PATTERN.match(pinned):
                entry["ok"] = False
                entry["why"] = f"pin {pinned!r} is not a sha256 digest"
            elif not source.exists():
                entry["ok"] = False
                entry["why"] = "the pinned path does not exist"
            else:
                entry["ok"] = actual == pinned
                entry["why"] = "matches" if entry["ok"] else "fingerprint does not match"
            rows.append(entry)
            return entry

        fixture = self.raw["fixture"]
        row("fixture", fixture.get("source"), fixture.get("fingerprint"),
            kind=fixture.get("kind", "dir"), paths=fixture.get("paths"))
        text = self.raw.get("taskText") or {}
        if text.get("path"):
            row("taskText", text["path"], text.get("sha256"), kind="file")
        oracle = self.raw["oracle"]
        if oracle.get("source"):
            row("oracle", oracle["source"], oracle.get("fingerprint"),
                kind=oracle.get("kind", "dir"), paths=oracle.get("paths"))
        elif oracle.get("path"):
            row("oracle", oracle["path"], oracle.get("fingerprint"), kind="file")
        # `oracle.fingerprints` is a map of extra oracle trees (hidden batteries, golden
        # directories). A pin in there is as load-bearing as the main one: FX1's T02/T03
        # cells grade against them, and a judge that only checks `oracle.fingerprint`
        # declares a tree clean while the tree it actually compares is not.
        for name, digest in sorted((oracle.get("fingerprints") or {}).items()):
            target = Path(name)
            row(f"oracle:{target.name}", name, digest,
                kind="dir" if target.is_dir() else "file")
        # `oracle.sources` is the same idea as a list: the verifier plus every tree it
        # grades against. FX1 names its hidden battery this way.
        for entry in oracle.get("sources") or []:
            path = entry.get("path")
            if not path:
                continue
            target = Path(path)
            row(f"oracle-source:{target.name}", path, entry.get("fingerprint"),
                kind="dir" if target.is_dir() else "file")
        # `binaryFingerprint`, `taskFingerprint`, `scriptFingerprint`: every one of them is
        # a file pin whose path is the same key without the suffix. Naming them one by one
        # is how a lane grows a pin the judge does not check.
        surface = self.surface
        for key, value in sorted(surface.items()):
            if not key.endswith("Fingerprint"):
                continue
            source_key = key[: -len("Fingerprint")]
            if surface.get(source_key) and value:
                row(source_key, surface[source_key], value, kind="file")
        return rows

    def stale_pins(self, version: str) -> list:
        return [item for item in self.pins(version) if not item["ok"]]


def shape_problems(raw: dict, dialect: str) -> list:
    """Everything wrong with a spec's shape, as a list rather than a first failure."""
    problems = []
    if "specVersion" not in raw:
        problems.append("missing specVersion")
    elif raw["specVersion"] != dialect:
        problems.append(f"specVersion {raw['specVersion']!r} is not dialect {dialect!r}")
    for key in REQUIRED:
        if key not in raw:
            problems.append(f"missing {key}")
    if dialect not in FLAT_DIALECTS:
        ids = raw.get("ids") or {}
        for key in ("scenario", "sample"):
            if not str(ids.get(key) or "").strip():
                problems.append(f"ids.{key} is empty")
    else:
        for key in ("scenario", "sample"):
            if not str(raw.get(key) or "").strip():
                problems.append(f"{key} is empty")
    if not raw.get("criteria"):
        problems.append("criteria is empty, so nothing is judged")
    fixture = raw.get("fixture") or {}
    if not fixture.get("source"):
        problems.append("fixture.source is empty")
    if not (raw.get("terminalExpectations") or {}):
        problems.append("terminalExpectations is empty")
    return problems


def dialect_of(path) -> str:
    """The dialect a spec file declares. Unknown is an error, never a guess."""
    raw = core.read_json(path)
    version = raw.get("specVersion")
    if version not in DIALECTS:
        raise SpecError(
            f"{Path(path).name}: specVersion {version!r} is not one of {list(DIALECTS)}; "
            "a spec in an unknown dialect cannot be judged by this build"
        )
    return version


def load(path, dialect: str | None = None) -> EvalSpec:
    path = Path(path)
    try:
        raw = core.read_json(path)
    except (OSError, ValueError) as error:
        raise SpecError(f"{path}: unreadable spec ({error})") from error
    dialect = dialect or raw.get("specVersion")
    if dialect not in DIALECTS:
        raise SpecError(f"{path.name}: specVersion {dialect!r} is not one of {list(DIALECTS)}")
    return EvalSpec(path, raw, dialect)


def load_many(paths, dialect: str | None = None) -> list:
    """Load every spec, keeping every failure instead of stopping at the first.

    A suite that halts on the first unreadable spec reports one problem and hides the
    rest; `validate` has to be able to say "9 of 148 specs are unreadable" in one pass.
    """
    specs, problems = [], []
    for path in paths:
        try:
            specs.append(load(path, dialect))
        except SpecError as error:
            problems.append(str(error))
    return specs, problems
