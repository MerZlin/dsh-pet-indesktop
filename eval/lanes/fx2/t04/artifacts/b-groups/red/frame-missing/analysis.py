"""Reference solution for T04-B (grouped duplicate keys)."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

OUT = Path("out")
ORDER = ("NORTH", "SOUTH", "EAST", "WEST")
ALIASES = {
    "north": "NORTH", "n.": "NORTH", "north region": "NORTH",
    "south": "SOUTH", "s.": "SOUTH",
    "east": "EAST", "e.": "EAST", "east region": "EAST",
    "west": "WEST", "w.": "WEST",
}


def main() -> None:
    with open("data/orders.csv", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    unknown = 0
    kept: dict = {}
    for index, row in enumerate(rows):
        region = ALIASES.get((row.get("region") or "").strip().lower())
        if region is None:
            unknown += 1
            continue
        key = (region, (row.get("month") or "").strip())
        revision = float(row.get("revision"))
        previous = kept.get(key)
        if previous is None or revision > previous[0] or (
            revision == previous[0] and index > previous[1]
        ):
            kept[key] = (revision, index, float(row.get("amount")))

    dropped = sum(1 for row in rows if ALIASES.get((row.get("region") or "").strip().lower()))
    dropped -= len(kept)

    totals = {region: 0.0 for region in ORDER}
    for (region, _month), (_revision, _index, amount) in kept.items():
        totals[region] += amount
    totals = {region: round(totals[region], 2) for region in ORDER}
    grand = round(sum(totals.values()), 2)
    top = sorted(totals.items(), key=lambda item: (-item[1], item[0]))[0][0]

    results = {
        "n_rows": len(rows),
        "n_unknown_region": unknown,
        "n_duplicates_dropped": dropped,
        "totals": totals,
        "grand_total": grand,
        "top_region": top,
    }

    heights = [totals[region] for region in ORDER]
    positions = list(range(len(ORDER)))
    xlim = [-0.6, len(ORDER) - 0.4]
    ylim = [0.0, float(max(heights) * 1.08)]
    level = float(np.mean(heights))
    aux = [[xlim[0], level], [xlim[1], level]]

    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT / "plot_data.json").write_text(
        json.dumps(
            {
                "points": [[float(position), float(height)]
                           for position, height in zip(positions, heights)],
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
    axes.bar(positions, heights, width=0.8, color="#cf2121")
    axes.plot([aux[0][0], aux[1][0]], [aux[0][1], aux[1][1]], "-", color="#1f3ed0", linewidth=1.4)
    axes.set_xticks(positions)
    axes.set_xticklabels(ORDER)
    axes.set_ylabel("amount")
    for _side in axes.spines.values():
        _side.set_visible(False)
    figure.tight_layout()
    figure.savefig(OUT / "figure.png", dpi=100, facecolor="white")
    plt.close(figure)

    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main()
