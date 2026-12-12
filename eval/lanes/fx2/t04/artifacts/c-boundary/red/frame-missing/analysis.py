"""Reference solution for T04-C (boundary values and out-of-range rejection)."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

OUT = Path("out")
LOW, HIGH = -40.0, 85.0


def main() -> None:
    with open("data/sensors.csv", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    valid = []
    rejected = []
    for row in rows:
        identifier = (row.get("id") or "").strip()
        try:
            temperature = float((row.get("temp_c") or "").strip())
        except ValueError:
            rejected.append(identifier)
            continue
        if not (LOW <= temperature <= HIGH):
            rejected.append(identifier)
            continue
        valid.append((identifier, temperature, int((row.get("count") or "0").strip())))

    total_count = sum(item[2] for item in valid)
    temperatures = [item[1] for item in valid]
    counts = [item[2] for item in valid]
    results = {
        "n_rows": len(rows),
        "n_valid": len(valid),
        "n_rejected": len(rejected),
        "rejected_ids": sorted(rejected),
        "total_count": total_count,
        "zero_count_ids": sorted(item[0] for item in valid if item[2] == 0),
        "mean_temp": float(np.mean(temperatures)),
        "min_temp": float(np.min(temperatures)),
        "max_temp": float(np.max(temperatures)),
        "share_max": round(max(counts) / total_count, 6) if total_count else None,
    }

    positions = list(range(len(valid)))
    pad_x = 0.05 * (positions[-1] - positions[0]) if len(positions) > 1 else 0.5
    pad_y = 0.05 * (max(temperatures) - min(temperatures))
    xlim = [float(positions[0] - pad_x), float(positions[-1] + pad_x)]
    ylim = [float(min(temperatures) - pad_y), float(max(temperatures) + pad_y)]
    level = results["mean_temp"]
    aux = [[xlim[0], level], [xlim[1], level]]

    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT / "plot_data.json").write_text(
        json.dumps(
            {
                "points": [[float(position), float(temperature)]
                           for position, temperature in zip(positions, temperatures)],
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
    axes.plot(positions, temperatures, "o", color="#cf2121", markersize=6)
    axes.set_xlabel("valid row index")
    axes.set_ylabel("temp_c")
    for _side in axes.spines.values():
        _side.set_visible(False)
    figure.tight_layout()
    figure.savefig(OUT / "figure.png", dpi=100, facecolor="white")
    plt.close(figure)

    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main()
