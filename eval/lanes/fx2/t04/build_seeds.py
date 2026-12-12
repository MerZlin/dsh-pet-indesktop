"""Write the three T04 seed inputs (deterministic; the pins are taken from these bytes).

The CSVs are generated from explicit formulas and explicit row lists rather than random
draws, so the fixture is the same on every machine and a diff in it is a real change.

    python build_seeds.py            # writes seeds/<sample>/data/*.csv
"""
from __future__ import annotations

import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEEDS = HERE / "seeds"


def readings() -> str:
    """24 rows: 19 usable, 4 value-missing (empty / blank / NA), 1 unusable timestamp."""
    rows = []
    for index in range(24):
        ts = round(index * 0.5, 1)
        value = 3.2 + 0.85 * ts + 0.6 * math.sin(1.7 * ts)
        rows.append((f"{ts:.1f}", f"{value:.3f}"))
    rows[4] = ("2.0", "")
    rows[7] = ("", rows[7][1])
    rows[11] = ("5.5", "NA")
    rows[16] = ("8.0", "   ")
    rows[19] = ("9.5", "")
    lines = ["ts,value"]
    lines += [f"{ts},{value}" for ts, value in rows]
    return "\n".join(lines) + "\n"


ORDERS = [
    ("North", "2026-01", "1200.50", "1"),
    ("north", "2026-01", "1310.25", "2"),
    (" N. ", "2026-02", "980.00", "1"),
    ("north region", "2026-03", "1750.75", "3"),
    ("NORTH", "2026-03", "1600.00", "2"),
    ("south", "2026-01", "2100.00", "1"),
    ("S.", "2026-01", "2100.00", "1"),
    ("south", "2026-02", "1875.40", "2"),
    ("south", "2026-03", "1500.10", "1"),
    ("south", "2026-03", "1620.90", "2"),
    ("east", "2026-01", "640.00", "1"),
    ("E.", "2026-02", "705.25", "1"),
    ("east region", "2026-03", "812.35", "1"),
    ("west", "2026-01", "430.75", "1"),
    ("w.", "2026-02", "388.10", "1"),
    ("West", "2026-02", "401.55", "2"),
    ("west", "2026-03", "512.00", "1"),
    ("central", "2026-01", "999.99", "1"),
    ("northeast", "2026-02", "888.88", "1"),
    (" NORTH-WEST ", "2026-03", "777.77", "1"),
    ("south", "2026-01", "2050.00", "0"),
    ("north", "2026-02", "940.00", "0"),
    ("east", "2026-01", "651.00", "0"),
    ("west", "2026-01", "425.00", "0"),
]

SENSORS = [
    ("S01", "21.5", "12"),
    ("S02", "-40.0", "7"),
    ("S03", "85.0", "9"),
    ("S04", "-40.001", "4"),
    ("S05", "85.0001", "3"),
    ("S06", "0.0", "2147483647"),
    ("S07", "-0.0", "5"),
    ("S08", "+0063.5", "8"),
    ("S09", " 41.5 ", "6"),
    ("S10", "120.0", "2"),
    ("S11", "33.3", "0"),
    ("S12", "12.75", "2147483647"),
    ("S13", "-12.5", "11"),
    ("S14", "1e6", "1"),
    ("S15", "84.999", "4"),
    ("S16", "-39.999", "2"),
    ("S17", "55.25", "0"),
    ("S18", "7.5", "13"),
]


def table(header: str, rows) -> str:
    return "\n".join([header] + [",".join(row) for row in rows]) + "\n"


def main() -> int:
    targets = {
        SEEDS / "a-missing" / "data" / "readings.csv": readings(),
        SEEDS / "b-groups" / "data" / "orders.csv": table("region,month,amount,revision", ORDERS),
        SEEDS / "c-boundary" / "data" / "sensors.csv": table("id,temp_c,count", SENSORS),
    }
    for path, text in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        print(f"{path}  {len(text)} bytes  {len(text.splitlines()) - 1} data rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
