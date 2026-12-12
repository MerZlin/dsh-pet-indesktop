"""The H0-B generator: a repeatable builder that does not annex fields it does not own.

`make_specs.py` writes 67 specs from per-group declarations. Four things went wrong on
2026-11-23 when it was run against the v4 binary (baseline §12), and each has a field-owner
answer rather than a per-spec exception:

1. **Binary identity** (`surface.binary`, `surface.binaryFingerprint`, and the
   `fixture`/`oracle` pins whose source *is* the harness) belongs to `eval/tools/repin.py`.
   The generator spells the slot canonically and inherits whatever digest the spec already
   carries, so regenerating never pre-empts, re-spells or re-digests a binary pin — with or
   without `PET_HARNESS_BIN`.
2. **Criteria and terminal prose** are declarations in the group modules, and the specs on
   disk are the authority this eval runs. A generator that emits `completed` where the spec
   says `delivered_unverified` (or a shorter sentence, or a renamed criterion) is wrong,
   however plausible its own prose looks.
3. **The fixture root** is the lane's own `eval/lanes/h0b/fixture`, never the archive under
   `evidence/45` — the archive is history, not the tree a cell runs on.
4. **Idempotence**: writing, then generating again, must produce the same bytes.

The last test is the acceptance gate: relative to the tree, the only fields the generator may
move are the `fixture`/`oracle` digests of a source under `probes/` (those follow the resolver
work in `probes/ipc_probe.py` and `probes/resource_probe.py`), and it may never invent or drop
a `pinHistory` entry — that ledger is written by `repin.py`.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from eval import core, harness_identity, pool

H0B = pool.EVAL_ROOT / "lanes" / "h0b"
SPECS = H0B / "specs"
PROBES = H0B / "probes"

#: The four specs whose criteria/terminal prose the builder used to rewrite.
AUTHORITATIVE = (
    "EX/X-06-late-cancel.json",
    "EX/X-09-submit-after-terminal.json",
    "LU/LU-02-window-overflow-refused.json",
    "LU/LU-04-tool-output-over-limit.json",
)


def _load_generator():
    """`make_specs.py`, loaded by path: the lane ships no package."""
    for entry in (str(H0B), str(H0B.parent / "h0b")):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    spec = importlib.util.spec_from_file_location("h0b_make_specs_under_test",
                                                  str(H0B / "make_specs.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def generator():
    return _load_generator()


@pytest.fixture(scope="module")
def generated(generator) -> dict:
    """`{relative path: spec}` exactly as `make_specs.py` would write it, without writing."""
    out = {}
    for name in sorted(generator.GROUPS):
        for row in generator.GROUPS[name](generator.FACTORY_PY):
            out[f"{row['ids']['scenario']}/{row['ids']['sample']}.json"] = row
    return out


def _disk(relative: str) -> dict:
    return json.loads((SPECS / relative).read_text(encoding="utf-8"))


def _same(left, right) -> bool:
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
        os.path.abspath(str(right)))


def _is_slot(path) -> bool:
    return harness_identity.is_binary(path)


# ------------------------------------------------------- 1. binary identity is repin's
def test_the_builder_does_not_own_the_binary_pins(generated):
    """Every pin whose source is the harness keeps the digest and the spelling it had."""
    checked = 0
    for relative, row in generated.items():
        disk = _disk(relative)
        for role in ("fixture", "oracle"):
            mine, theirs = row.get(role) or {}, disk.get(role) or {}
            if not theirs.get("source") or not _is_slot(theirs["source"]):
                continue
            assert _same(mine.get("source"), theirs["source"]), (
                f"{relative}: {role}.source re-spelled the binary "
                f"({theirs['source']} -> {mine.get('source')})")
            assert mine.get("fingerprint") == theirs.get("fingerprint"), (
                f"{relative}: {role}.fingerprint moved the binary pin "
                f"({theirs.get('fingerprint')} -> {mine.get('fingerprint')}); repin owns it")
            checked += 1
        surface, theirs = row.get("surface") or {}, disk.get("surface") or {}
        if theirs.get("binaryFingerprint"):
            assert surface.get("binary") == theirs.get("binary"), (
                f"{relative}: surface.binary re-spelled {theirs.get('binary')} -> "
                f"{surface.get('binary')}")
            assert surface.get("binaryFingerprint") == theirs["binaryFingerprint"], (
                f"{relative}: surface.binaryFingerprint moved "
                f"{theirs['binaryFingerprint']} -> {surface.get('binaryFingerprint')}")
            checked += 1
    assert checked >= 80, f"only {checked} binary pins were inspected; the rule proved nothing"


def test_generation_ignores_which_build_the_entry_names(tmp_path, generator):
    """With `PET_HARNESS_BIN` pointing elsewhere, the binary pins must not move."""
    fake = tmp_path / "elsewhere" / "pet-harness.exe"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(b"MZ" + b"\0" * 510)
    script = tmp_path / "generate.py"
    script.write_text(
        "import importlib.util, json, sys\n"
        f"h0b = {str(H0B)!r}\n"
        "sys.path.insert(0, h0b); sys.path.insert(0, h0b + '/..')\n"
        "spec = importlib.util.spec_from_file_location('m', h0b + '/make_specs.py')\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "out = {}\n"
        "for name in sorted(m.GROUPS):\n"
        "    for row in m.GROUPS[name](m.FACTORY_PY):\n"
        "        rel = row['ids']['scenario'] + '/' + row['ids']['sample'] + '.json'\n"
        "        s = row.get('surface') or {}\n"
        "        f = row.get('fixture') or {}\n"
        "        o = row.get('oracle') or {}\n"
        "        out[rel] = [s.get('binary'), s.get('binaryFingerprint'),\n"
        "                    f.get('source'), f.get('fingerprint'), o.get('fingerprint')]\n"
        "print(json.dumps(out))\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(pool.REPO_ROOT),
           harness_identity.ENV_VAR: str(fake)}
    completed = subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                               encoding="utf-8", timeout=600, env=env,
                               cwd=str(pool.REPO_ROOT))
    assert completed.returncode == 0, completed.stderr[-1500:]
    moved = json.loads(completed.stdout)

    for relative, pins in moved.items():
        disk = _disk(relative)
        surface, fixture = disk.get("surface") or {}, disk.get("fixture") or {}
        if surface.get("binaryFingerprint"):
            assert pins[0] == surface.get("binary") and pins[1] == surface["binaryFingerprint"], (
                f"{relative}: the entry leaked into the binary pin: {pins[:2]} vs "
                f"{surface.get('binary')}/{surface.get('binaryFingerprint')}")
        if fixture.get("source") and _is_slot(fixture["source"]):
            assert pins[3] == fixture.get("fingerprint"), (
                f"{relative}: the entry leaked into fixture.fingerprint")


def test_the_builder_keeps_the_pin_history_it_did_not_write(generated):
    """`pinHistory` is `repin.py`'s ledger: it must be carried over untouched."""
    with_history = 0
    for relative, row in generated.items():
        disk = _disk(relative)
        if not disk.get("pinHistory"):
            continue
        with_history += 1
        assert row.get("pinHistory") == disk["pinHistory"], (
            f"{relative}: the builder dropped or rewrote the pin ledger "
            f"({json.dumps(disk['pinHistory'])[:120]} -> {json.dumps(row.get('pinHistory'))[:120]})")
    assert with_history >= 35, f"only {with_history} specs carried a ledger; nothing was proven"


# ---------------------------------------- 2. criteria and prose come from the declaration
@pytest.mark.parametrize("relative", AUTHORITATIVE)
def test_the_authoritative_criteria_and_ending_text_survive(generated, relative):
    disk = _disk(relative)
    row = generated[relative]
    assert row["criteria"] == disk["criteria"], (
        f"{relative}: the builder changed the criteria it judges with")
    assert row["terminalExpectations"] == disk["terminalExpectations"], (
        f"{relative}: the builder changed the ending prose")


def test_the_ending_declarations_still_say_delivered_unverified(generated):
    """The three specs whose first terminal is `delivered_unverified` keep it."""
    for relative in ("EX/X-06-late-cancel.json", "EX/X-09-submit-after-terminal.json"):
        first = generated[relative]["criteria"][0]["value"]
        assert first == ["delivered_unverified", "failed"], (relative, first)
        assert "completed" not in first, (
            f"{relative}: a no-criterion turn cannot complete; the builder put `completed` back")
    lu04 = generated["LU/LU-04-tool-output-over-limit.json"]["criteria"][2]
    assert lu04 == {"id": "C3-the-turn-settled-in-the-fifth-terminal", "kind": "json",
                    "source": "summary", "path": "terminalState", "op": "eq",
                    "value": "delivered_unverified"}, lu04
    lu02 = generated["LU/LU-02-window-overflow-refused.json"]["criteria"][2]["value"]
    assert lu02 == ["declared context window", "Nothing was sent"], lu02


# ------------------------------------------------- 3. the lane's fixture, not the archive
@pytest.mark.parametrize("relative", ["CAP/CAP-M-03-image-declared-true-travels.json",
                                     "CAP/CAP-M-04-image-declared-false-does-not-travel.json"])
def test_the_fixture_root_is_the_lane_not_the_archive(generated, relative):
    row, disk = generated[relative], _disk(relative)
    lane_fixture = H0B / "fixture"

    assert _same(row["fixture"]["source"], lane_fixture), (
        f"{relative}: fixture root went to {row['fixture']['source']}")
    assert row["fixture"]["fingerprint"] == disk["fixture"]["fingerprint"]
    for entry in (row.get("prepare") or {}).get("copy") or []:
        assert _same(Path(entry["from"]).parent, lane_fixture), entry
    for attachment in (row.get("surface") or {}).get("attachments") or []:
        assert "evidence" not in str(attachment), attachment


# ---------------------------------------------------------------- 4. idempotent writer
def test_writing_then_generating_again_produces_the_same_bytes(tmp_path, generator,
                                                              monkeypatch):
    """A builder that cannot be re-run is not a builder."""
    import spec_factory

    monkeypatch.setattr(spec_factory, "SPECS", tmp_path)
    monkeypatch.setattr(generator, "SPECS", tmp_path)

    def write_all():
        payloads = {}
        for name in sorted(generator.GROUPS):
            for row in generator.GROUPS[name](generator.FACTORY_PY):
                path = generator.write(row)
                payloads[path.relative_to(tmp_path).as_posix()] = path.read_bytes()
        return payloads

    first = write_all()
    second = write_all()
    assert first.keys() == second.keys()
    differing = [key for key in first if first[key] != second[key]]
    assert not differing, f"a second run changed {len(differing)} spec(s): {differing[:4]}"


# --------------------------------------------------------------- the acceptance gate
def _walk(left, right, path, out):
    if type(left) is not type(right):
        out.append((path, left, right)); return
    if isinstance(left, dict):
        for key in sorted(set(left) | set(right)):
            if key not in left or key not in right:
                out.append((f"{path}/{key}", left.get(key), right.get(key))); continue
            _walk(left[key], right[key], f"{path}/{key}", out)
        return
    if isinstance(left, list):
        if len(left) != len(right):
            out.append((path, left, right))
        for index, (a, b) in enumerate(zip(left, right)):
            _walk(a, b, f"{path}[{index}]", out)
        return
    if left != right:
        out.append((path, left, right))


def test_the_only_difference_from_the_tree_is_the_probe_sources(generated):
    """Acceptance: the 22 probe digests (and nothing else) may follow the resolver work."""
    unexpected = []
    probe_moves = 0
    for relative, row in generated.items():
        disk = _disk(relative)
        out = []
        _walk(row, disk, "", out)
        for field, mine, theirs in out:
            role = field.split("/")[1] if field.count("/") >= 1 else ""
            source = ((row.get(role) or {}).get("source") if role in ("fixture", "oracle")
                      else None)
            under_probe = (field in ("/fixture/fingerprint", "/oracle/fingerprint")
                           and source and _same(Path(source).parent, PROBES))
            if under_probe:
                probe_moves += 1
                continue
            unexpected.append((relative, field, str(theirs)[:70], str(mine)[:70]))

    assert not unexpected, (
        "the builder moved fields it does not own (or dropped/added some): "
        + json.dumps(unexpected[:6], ensure_ascii=False))
    assert probe_moves in (0, 22), (
        f"expected no difference (already regenerated) or exactly the 22 probe digests, "
        f"found {probe_moves}")
