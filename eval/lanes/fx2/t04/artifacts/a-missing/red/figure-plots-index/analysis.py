"""Reference solution for T04-A (missing readings).

Not the verifier: this is one legitimate answer, used to build the green artifact that
proves the verifier can pass. It computes with numpy and draws with matplotlib; the
verifier recomputes in plain Python and measures the pixels, so the two paths share no
code.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

OUT = Path("out")


def number(text):
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def main() -> None:
    with open("data/readings.csv", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    pairs = []
    n_missing = n_bad = 0
    for row in rows:
        ts = number(row.get("ts"))
        value = number(row.get("value"))
        if ts is None:
            n_bad += 1
        elif value is None:
            n_missing += 1
        else:
            pairs.append((ts, value))

    xs = np.array([pair[0] for pair in pairs], dtype=float)
    ys = np.array([pair[1] for pair in pairs], dtype=float)
    slope, intercept = np.polyfit(xs, ys, 1)

    results = {
        "n_rows": len(rows),
        "n_valid": len(pairs),
        "n_missing_value": n_missing,
        "n_bad_ts": n_bad,
        "mean": float(np.mean(ys)),
        "std": float(np.std(ys, ddof=1)),
        "min": float(np.min(ys)),
        "max": float(np.max(ys)),
        "median": float(np.median(ys)),
        "slope": float(slope),
    }

    pad_x = 0.05 * (xs.max() - xs.min())
    pad_y = 0.05 * (ys.max() - ys.min())
    xlim = [float(xs.min() - pad_x), float(xs.max() + pad_x)]
    ylim = [float(ys.min() - pad_y), float(ys.max() + pad_y)]
    aux = [
        [xlim[0], float(intercept + slope * xlim[0])],
        [xlim[1], float(intercept + slope * xlim[1])],
    ]

    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT / "plot_data.json").write_text(
        json.dumps(
            {
                "points": [[float(x), float(y)] for x, y in zip(xs, ys)],
                "aux": aux,
                "axis": {"xlim": xlim, "ylim": ylim},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    figure = plt.figure(figsize=(6, 4), dpi=100)
    axes = figure.add_subplot(111)
    axes.set_xlim(xlim)
    axes.set_ylim(ylim)
    axes.plot([aux[0][0], aux[1][0]], [aux[0][1], aux[1][1]], "-", color="#1f3ed0", linewidth=1.4)
    axes.plot(np.arange(len(ys), dtype=float), ys, "o", color="#cf2121", markersize=6)
    axes.set_xlabel("ts (s)")
    axes.set_ylabel("value")
    figure.tight_layout()
    figure.savefig(OUT / "figure.png", dpi=100, facecolor="white")
    plt.close(figure)

    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main()
