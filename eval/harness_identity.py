"""Which bytes a run was graded by: one question, one implementation.

Five places had grown their own answer:

    eval/bundle.py                      bundle identity (path literal + digest)
    eval/lanes/fx1/run_scenario.py      a path literal, no digest
    eval/lanes/fx3/fixturegen/make_specs.py  the path a spec pins
    eval/lanes/fx3/probes/smoke.py      `harnessSha256` in its own report
    eval/lanes/fx3/selftest.py          read the path out of `plan.json`, then hashed it

The lane-level scoreboards are where "which build was this?" gets answered for a reader,
so two lanes spelling it two ways is the same defect as two tree-hash algorithms: the
numbers look comparable and are not. This module is the only implementation; the spelling
is `sha256:<hex>` because that is what `eval.core.PIN_PATTERN` accepts, so a digest from
here can be compared with any pin in the tree.

An absent binary is reported as `None`, never as a made-up digest: a run that cannot
name the bytes it used has a hole in its identity, and the hole is the evidence.

`PET_HARNESS_BIN`: the canonical slot is an entry point, not a constant
-----------------------------------------------------------------------
`target/debug/pet-harness.exe` cannot always be the build under grading: on 2026-11-23 the
user's own `serve` process holds that file open, so a rebuild cannot link to it and the
next build has nowhere canonical to live. So the slot is redirectable:

    PET_HARNESS_BIN=C:/abs/path/pet-harness.exe      # or a path relative to the cwd

* It redirects **the canonical slot and nothing else** -- the default build, plus any path a
  caller declares that equals it (a lane naming the build it means, a spec whose
  `surface.binary` is the canonical path). A caller that names a *different* binary keeps
  it: a spec that pins a copy is talking about that copy.
* A relative value is resolved against the current working directory, `~` is expanded.
* It must exist, be a file, and be executable -- on Windows that means `.exe` carrying an
  `MZ` header, or one of `.com`/`.bat`/`.cmd`; elsewhere `os.access(..., X_OK)`. Anything
  else raises `BinaryPathError` and the CLI exits 2. The message names the variable and the
  value the caller set, and nothing else out of the environment.
* Unset, empty, or whitespace means the old behaviour, byte for byte: the default path.

`pin_source()` applies the same redirection to a spec's pin, so "the run used X" and "the
pin says X" cannot disagree: a pin that names the canonical build is re-read from whatever
this entry resolves to, and a pin that names another path is read as written.
"""
from __future__ import annotations

import os
from pathlib import Path

from . import core

#: The variable a caller sets to grade a build other than the canonical one.
ENV_VAR = "PET_HARNESS_BIN"

#: The harness build this eval tree grades against when nothing says otherwise. One
#: literal, so "which binary" has one default answer; a document that states its own path
#: passes it as `declared`, or as `default` when it owns the slot.
DEFAULT_BINARY = Path("D:/dsh-pet-4.5/worktrees/harness-4.5/target/debug/pet-harness.exe")

#: Suffixes Windows treats as executables. `os.access(X_OK)` is not a useful question there:
#: it answers "the file exists" for every file.
WINDOWS_SUFFIXES = (".exe", ".com", ".bat", ".cmd")

#: Reason code the CLI puts on stdout when the entry cannot be honoured.
REASON = "binary-path-invalid"


class BinaryPathError(Exception):
    """`PET_HARNESS_BIN` names something that cannot be the harness binary.

    Carries `reason` (a code, not a sentence the caller has to parse) and `detail`. The
    message contains the variable, the value the caller set, and why it was refused --
    never any other entry from the environment.
    """

    reason = REASON

    def __init__(self, detail: str, *, raw: str, resolved: Path | None = None) -> None:
        self.raw = raw
        self.detail = detail
        self.resolved = resolved
        where = f" ({resolved})" if resolved is not None and str(resolved) != raw else ""
        super().__init__(f"{ENV_VAR}={raw}: {detail}{where}")


def configured() -> str | None:
    """The raw value of the entry, or `None` when it is unset/blank."""
    raw = (os.environ.get(ENV_VAR) or "").strip()
    return raw or None


def _normalized(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_executable(path: Path) -> bool:
    if os.name == "nt":
        suffix = path.suffix.lower()
        if suffix not in WINDOWS_SUFFIXES:
            return False
        if suffix == ".exe":
            try:
                with path.open("rb") as handle:
                    return handle.read(2) == b"MZ"
            except OSError:
                return False
        return True
    return os.access(str(path), os.X_OK)


def _why_not_executable(path: Path) -> str:
    if os.name == "nt":
        if path.suffix.lower() not in WINDOWS_SUFFIXES:
            return ("is not executable: Windows runs " + "/".join(WINDOWS_SUFFIXES)
                    + f", this file is {path.suffix or 'suffixless'}")
        return "is not executable: a .exe must carry a PE header, and this one does not"
    return "is not executable (mode says nothing execute-capable)"


def _from_entry(raw: str) -> Path:
    """The path `PET_HARNESS_BIN` names, absolute, proven to be an executable file."""
    candidate = Path(os.path.expanduser(raw))
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate.absolute()
    if not resolved.exists():
        raise BinaryPathError("no such file", raw=raw, resolved=resolved)
    if not resolved.is_file():
        raise BinaryPathError("is a directory, not a binary", raw=raw, resolved=resolved)
    if not _is_executable(resolved):
        raise BinaryPathError(_why_not_executable(resolved), raw=raw, resolved=resolved)
    return resolved


def binary_path(declared=None, *, default=None) -> Path:
    """The binary a caller means.

    What it declared, else the slot's own default, else this tree's default -- and, when
    the result *is* the slot (the default path, or the caller's declared default), whatever
    `PET_HARNESS_BIN` resolves to. A declared path that is not the slot is honoured as
    written; the entry never silently redirects somebody else's binary.
    """
    slot = Path(default) if default else DEFAULT_BINARY
    target = Path(declared) if declared else slot
    raw = configured()
    if raw is not None and _normalized(target) == _normalized(slot):
        return _from_entry(raw)
    return target


def pin_source(source) -> Path:
    """The path a spec's pin should be re-read from.

    A pin that names the canonical build follows the entry exactly as the runner does;
    every other pinned path (a fixture, a verifier, a copied binary) is read as written.
    """
    return binary_path(declared=source)


def is_binary(path) -> bool:
    """Is this path the harness binary slot -- the default, or what the entry resolves to?"""
    if path is None:
        return False
    target = _normalized(path)
    if target == _normalized(DEFAULT_BINARY):
        return True
    raw = configured()
    if raw is None:
        return False
    try:
        return target == _normalized(_from_entry(raw))
    except BinaryPathError:
        return False


def identity(declared=None, *, default=None) -> dict:
    """`{harnessBinary, harnessSha256, present}` for that binary.

    `harnessSha256` is `None` when the file is not on disk. `present` is separate from a
    truthy digest so a caller can tell "the file moved" from "the file has no digest".

    When `PET_HARNESS_BIN` redirected the slot, the record also says what was asked for
    (`declaredPath`) and what did the redirecting (`resolvedBy`), so a bundle or scoreboard
    answers "graded against which build, and why was it that one?" without the process's
    environment.
    """
    asked = Path(declared) if declared else (Path(default) if default else DEFAULT_BINARY)
    path = binary_path(declared, default=default)
    record = {"harnessBinary": str(path), "harnessSha256": None, "present": False}
    if _normalized(path) != _normalized(asked):
        record["declaredPath"] = str(asked)
        record["resolvedBy"] = ENV_VAR
    if path.is_file():
        record["harnessSha256"] = core.sha256_file(path)
        record["present"] = True
    return record


def matches(declared_digest, actual_digest) -> bool:
    """Do two spellings of the same digest agree?

    `b69df70b…` (bare hex, how the lanes' specs and older plans wrote it) and
    `sha256:b69df70b…` (how every pin in `eval/` writes it) are the same bytes. Comparing
    the strings would call them different and invent a mismatch.
    """
    if not declared_digest or not actual_digest:
        return False
    return core.normalize_digest(declared_digest) == core.normalize_digest(actual_digest)
