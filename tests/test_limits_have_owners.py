r"""Guard: every numeric upper bound in the two source trees has an owner.

Scope is fixed and may not be narrowed to make this test green:
``crates/**/*.rs`` (this worktree) plus ``pet/**/*.py`` (the 4.5 product tree
at ``DEFAULT_PY_TREE``; override with ``$PET_LIMITS_PY_ROOT``).  The scan
patterns are defined once in ``limits_registry``:

R1 ``Duration::from_(secs|millis|micros)(N)``
R2 a name containing MAX/MIN/LIMIT/CAP/TIMEOUT/TTL/BUDGET/GRACE/DEADLINE/
   THRESHOLD/QUOTA, assigned ``=`` or ``:`` a numeric literal (optional type
   annotation, optional dict-key quote, optional ``*``/``+``/``/`` chain).

Every hit must appear in ``limits_registry.ENTRIES``.  ``legacy_todo`` entries
are allowed to be numerous — that is the honest state — but their number may
not grow past ``LEGACY_TODO_BASELINE``; fix an entry or lower the baseline.
"""

from pathlib import Path

import limits_registry as limits

# Measured 2026-12-12 right after the audit was applied.  Only lower this when
# legacy entries are actually owned; raising it needs a dated reason in the
# commit message, because the number is the debt itself.
LEGACY_TODO_BASELINE = 1793

_SCAN_CACHE: list[limits.Hit] | None = None


def hits() -> list[limits.Hit]:
    """Scan once per pytest process; the result does not depend on test order."""
    global _SCAN_CACHE
    if _SCAN_CACHE is None:
        _SCAN_CACHE = limits.scan_all()
    return _SCAN_CACHE


def test_scan_reaches_both_real_trees():
    rust_root, python_root = limits.resolve_roots()
    anchors = (
        rust_root / "pet-tools" / "src" / "lib.rs",
        rust_root / "pet-loop" / "src" / "lib.rs",
        python_root / "assistant" / "turn_watchdog.py",
        python_root / "chat" / "attachment_prepare.py",
    )
    missing = [str(path) for path in anchors if not path.is_file()]
    assert not missing, (
        "limits scan roots are wrong or the trees moved; refusing to pass on an "
        f"empty scan. missing anchors: {missing}. Override with PET_LIMITS_RS_ROOT "
        "/ PET_LIMITS_PY_ROOT."
    )
    found = hits()
    assert any(h.path.startswith("crates/") for h in found), "no Rust hits: scan scope shrank"
    assert any(h.path.startswith("pet/") for h in found), "no Python hits: scan scope shrank"


def test_every_numeric_bound_has_a_registry_entry():
    owner = limits.entry_index()
    missing = [h for h in hits() if h.key not in owner]
    report = "\n".join(
        f"{h.path}:{h.line}  symbol={h.symbol_or_literal}  value={h.value}  rule={h.rule}"
        for h in missing
    )
    assert not missing, (
        f"{len(missing)} numeric upper bound(s) have no owner in "
        f"tests/limits_registry.py (one line per hit):\n{report}"
    )


def test_registry_has_no_stale_entries():
    seen = {h.key for h in hits()}
    stale = [
        (entry["path"], entry["symbol_or_literal"])
        for entry in limits.ENTRIES
        if (entry["path"], entry["symbol_or_literal"]) not in seen
    ]
    report = "\n".join(f"{path}  symbol={symbol}" for path, symbol in stale)
    assert not stale, (
        f"{len(stale)} registry entr(ies) no longer match any source hit; delete "
        f"them so the table describes the tree it lives in:\n{report}"
    )


def test_registry_schema_is_valid():
    problems = limits.validate_entries(limits.ENTRIES)
    assert not problems, "invalid registry entries:\n" + "\n".join(problems)


def test_legacy_todo_count_stays_within_baseline():
    legacy = [entry for entry in limits.ENTRIES if entry["status"] == "legacy_todo"]
    assert len(legacy) <= LEGACY_TODO_BASELINE, (
        f"legacy_todo grew to {len(legacy)} (baseline {LEGACY_TODO_BASELINE}). "
        "Own or delete one of the new entries instead of stacking debt."
    )


def test_token_prefilter_does_not_hide_a_declared_bound():
    """The speed prefilter must be provably lossless for every bound token."""
    for token in sorted(limits.BOUND_TOKENS):
        text = f"{token} = 1\nMY_{token}_VALUE: int = 2\n"
        found = {
            hit.symbol_or_literal
            for hit in limits.scan_file(Path("synthetic.py"), text, rel_base=Path("."))
        }
        assert {token, f"MY_{token}_VALUE"} <= found, (
            f"prefilter dropped a declaration carrying token {token}: {sorted(found)}"
        )
    duration = limits.scan_file(
        Path("synthetic.rs"), "let d = Duration::from_secs(1);\n", rel_base=Path(".")
    )
    assert [h.symbol_or_literal for h in duration] == ["Duration::from_secs(1)"]
