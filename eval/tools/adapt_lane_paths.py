"""Lane-relative path adaptation forced by the migration layout.

`evidence/45/h0c/fxN/` sat one level *below* `h0c/`, so every lane found the shared library
at `parents[...] / "common"` and the H0-B library at `h0c.parent / "h0b"`. Under `eval/`
the two are siblings of the lane: `eval/lanes/{common,h0b,fx1,…,fx4}`. This rewrites the
handful of expressions that encoded the old depth. Byte-identical code is otherwise
untouched.
"""
import re
from pathlib import Path

LANES = Path(__file__).resolve().parent.parent / "lanes"
RULES = [
    ('(base.parent / "h0b").is_dir()', '(base / "h0b").is_dir()'),
    ('H0C.parent / "h0b"', 'H0C / "h0b"'),
    ('_H0C.parent / "h0b"', '_H0C / "h0b"'),
    ('HERE.parent.parent / "h0b"', 'HERE.parent / "h0b"'),
    ('Path(__file__).resolve().parent.parent.parent / "h0b"',
     'Path(__file__).resolve().parent.parent / "h0b"'),
]

changed = []
for path in sorted(LANES.rglob("*.py")):
    text = path.read_text(encoding="utf-8")
    original = text
    hits = 0
    for old, new in RULES:
        if old in text:
            hits += text.count(old)
            text = text.replace(old, new)
    if text != original:
        path.write_text(text, encoding="utf-8")
        changed.append((path.as_posix(), hits))

for name, hits in changed:
    print(f"patched {name} ({hits} site(s))")
print(f"files changed: {len(changed)}")
leftover = []
for path in sorted(LANES.rglob("*.py")):
    text = path.read_text(encoding="utf-8")
    for old, _new in RULES:
        if old in text:
            leftover.append((path.as_posix(), old))
print("leftover old-depth expressions:", len(leftover))
for item in leftover[:10]:
    print("  ", item)
