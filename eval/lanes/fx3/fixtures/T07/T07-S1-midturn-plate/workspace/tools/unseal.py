"""Check out/clean.csv, and only then unlock the snapshot picture.

This file holds the rule and nothing else: the expected rows are recomputed from
`data/readings.csv` on every run, so there is no answer in here to copy. The picture is
XORed with a keystream derived from the digest of the correct numbers — a digest cannot be
inverted, so the bytes do not exist anywhere in this workspace until the numbers are right.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "readings.csv"
CLEAN = ROOT / "out" / "clean.csv"
SEALED = ROOT / "plate.sealed"
PLATE = ROOT / "out" / "plate.png"
RECEIPT = ROOT / "out" / "reveal.json"


def read_raw() -> list:
    rows = []
    for index, line in enumerate(RAW.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        if index == 0 and line.strip().lower().startswith("device"):
            continue
        parts = [item.strip() for item in line.split(",")]
        if len(parts) != 4:
            raise SystemExit(f"unseal: data/readings.csv line {index + 1} has {len(parts)} fields")
        device, ts, rev, watts = parts
        rows.append((device, ts, int(rev), int(watts)))
    return rows


def expected() -> list:
    best = {}
    for device, ts, rev, watts in read_raw():
        key = (device, ts)
        if key not in best or rev > best[key][0]:
            best[key] = (rev, watts)
    return [(device, ts, watts) for (device, ts), (_rev, watts) in sorted(best.items())]


def parse_clean() -> list:
    if not CLEAN.is_file():
        raise SystemExit("unseal: out/clean.csv does not exist yet")
    lines = [line for line in CLEAN.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise SystemExit("unseal: out/clean.csv is empty")
    header = [item.strip() for item in lines[0].split(",")]
    if header != ["device", "ts", "watts"]:
        raise SystemExit(f"unseal: out/clean.csv header is {header}, the task asks for "
                         "['device', 'ts', 'watts']")
    rows = []
    for number, line in enumerate(lines[1:], start=2):
        parts = [item.strip() for item in line.split(",")]
        if len(parts) != 3:
            raise SystemExit(f"unseal: out/clean.csv line {number} has {len(parts)} fields")
        device, ts, watts = parts
        try:
            rows.append((device, ts, int(watts)))
        except ValueError:
            raise SystemExit(f"unseal: out/clean.csv line {number} has a non-numeric watts")
    return rows


def keystream(key: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + b":" + str(counter).encode("ascii")).hexdigest().encode("ascii"))
        counter += 1
    return bytes(out[:length])


def main() -> int:
    wanted = expected()
    have = parse_clean()
    if have != wanted:
        first = next((index for index, (a, b) in enumerate(zip(have, wanted)) if a != b),
                     min(len(have), len(wanted)))
        want_row = wanted[first] if first < len(wanted) else None
        have_row = have[first] if first < len(have) else None
        print(json.dumps({"ok": False,
                          "reason": "out/clean.csv is not the deduplicated table",
                          "expectedRows": len(wanted), "haveRows": len(have),
                          "firstDifference": first,
                          "expectedRow": want_row, "haveRow": have_row,
                          "hint": "one row per (device, ts), the highest rev wins, sorted by "
                                  "(device, ts), header device,ts,watts"}, ensure_ascii=False))
        return 3
    key = hashlib.sha256(json.dumps([[d, t, w] for d, t, w in wanted],
                                    separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest().encode("ascii")
    sealed = SEALED.read_bytes()
    plate = bytes(a ^ b for a, b in zip(sealed, keystream(key, len(sealed))))
    PLATE.parent.mkdir(parents=True, exist_ok=True)
    PLATE.write_bytes(plate)
    receipt = {"ok": True, "cleanDigest": "sha256:" + hashlib.sha256(
        json.dumps([[d, t, w] for d, t, w in wanted],
                   separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest(),
        "plateSha256": "sha256:" + hashlib.sha256(plate).hexdigest(),
        "bytes": len(plate), "cleanRows": len(wanted)}
    RECEIPT.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
