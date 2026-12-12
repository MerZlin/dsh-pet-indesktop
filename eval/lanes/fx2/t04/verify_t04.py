"""T04 external verifier: data analysis with a real image artifact.

Judged after the Harness process has exited, from the workspace alone. Nothing is taken
from the agent's summary, and nothing here imports the agent's code:

    * every number is recomputed in plain Python from the pinned seed input
    * the picture is measured, then mapped back into data coordinates through the axes
      frame the renderer actually drew and the limits the task made the agent declare
    * the agent's code is re-run in a scratch copy (it must reproduce its own outputs)
    * the code is re-run once more on a *mutated* input, and its new answers must equal
      this verifier's own recomputation of the mutated input -- which is what separates
      a real computation from a baked-in answer

    python verify_t04.py --sample a-missing --workspace <run workspace> \
        --seed <h0c/fx4/t04/seeds/a-missing> [--python <python>] [--json-out <file>] \
        [--tmp-root <dir>] [--keep-tmp]

Exit codes: 0 pass, 1 at least one criterion failed, 2 setup error.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
sys.path.insert(0, str(_H0C / "common"))

import h0c_checks as checks_lib  # noqa: E402
import imgprobe  # noqa: E402

IMAGE_WIDTH, IMAGE_HEIGHT = 600, 400
#: A marker's centre has to land within this fraction of the axis span. Two percent of a
#: 400-pixel-tall axes is about 6 px, twice the radius of a default marker.
POINT_TOLERANCE = 0.02
AUX_TOLERANCE = 0.02
AXIS_KEYS = ("xlim", "ylim")


# --------------------------------------------------------------------------- parsing
def _number(text):
    """A decimal field, or None. `+0063.5`, ` 41.5 `, `-0.0` and `1e6` all parse."""
    if text is None:
        return None
    cleaned = str(text).strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _round(value: float, digits: int = 6) -> float:
    return float(f"{value:.{digits}f}")


def _fsum(values) -> float:
    return math.fsum(values)


def _close(actual, expected, rel=1e-9, absolute=1e-9) -> bool:
    try:
        actual = float(actual)
        expected = float(expected)
    except (TypeError, ValueError):
        return False
    if math.isnan(actual) or math.isnan(expected):
        return False
    return abs(actual - expected) <= max(absolute, rel * abs(expected))


# ------------------------------------------------------------------- sample: a-missing
def recompute_missing(rows: list) -> dict:
    n_rows = len(rows)
    pairs = []
    n_missing = 0
    n_bad_ts = 0
    for row in rows:
        ts = _number(row.get("ts"))
        value = _number(row.get("value"))
        if ts is None:
            n_bad_ts += 1
            continue
        if value is None:
            # An empty cell and the literal NA are the same fact: a value that is not
            # written down. A row whose timestamp is unusable is counted first.
            n_missing += 1
            continue
        pairs.append((ts, value))
    n = len(pairs)
    xs = [pair[0] for pair in pairs]
    ys = [pair[1] for pair in pairs]
    mean_x = _fsum(xs) / n
    mean_y = _fsum(ys) / n
    sxx = _fsum((x - mean_x) ** 2 for x in xs)
    sxy = _fsum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    slope = sxy / sxx
    ordered = sorted(ys)
    if n % 2:
        median = ordered[n // 2]
    else:
        median = (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0
    return {
        "n_rows": n_rows,
        "n_valid": n,
        "n_missing_value": n_missing,
        "n_bad_ts": n_bad_ts,
        "mean": mean_y,
        "std": math.sqrt(_fsum((y - mean_y) ** 2 for y in ys) / (n - 1)),
        "min": min(ys),
        "max": max(ys),
        "median": median,
        "slope": slope,
        "_pairs": pairs,
        "_slope": slope,
        "_intercept": mean_y - slope * mean_x,
    }


def points_missing(result: dict, xlim, ylim) -> list:
    return [[x, y] for x, y in result["_pairs"]]


def aux_missing(result: dict, xlim, ylim) -> list:
    rise = result["_slope"]
    base = result["_intercept"]
    return [[xlim[0], base + rise * xlim[0]], [xlim[1], base + rise * xlim[1]]]


def mutate_missing(path: Path) -> str:
    """Shift every written value by +2.5: the counts stay, the level moves, the slope not."""
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
        fields = list(rows[0].keys())
    for row in rows:
        value = _number(row.get("value"))
        if value is not None:
            row["value"] = f"{value + 2.5:.6f}"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return "every written value shifted by +2.5"


# -------------------------------------------------------------------- sample: b-groups
REGION_ALIASES = {
    "north": "NORTH",
    "n.": "NORTH",
    "north region": "NORTH",
    "south": "SOUTH",
    "s.": "SOUTH",
    "east": "EAST",
    "e.": "EAST",
    "east region": "EAST",
    "west": "WEST",
    "w.": "WEST",
}
REGION_ORDER = ("NORTH", "SOUTH", "EAST", "WEST")


def _canonical_region(text) -> str | None:
    key = str(text or "").strip().lower()
    return REGION_ALIASES.get(key)


def _dedupe(rows: list) -> tuple:
    """Keep the highest revision per (region, month); a tie goes to the later row."""
    winners: dict = {}
    order: list = []
    dropped = 0
    for index, row in enumerate(rows):
        region = _canonical_region(row.get("region"))
        if region is None:
            continue
        month = str(row.get("month") or "").strip()
        revision = _number(row.get("revision"))
        key = (region, month)
        candidate = (revision, index)
        if key not in winners:
            winners[key] = (candidate, row)
            order.append(key)
        else:
            kept = winners[key]
            if candidate[0] > kept[0][0] or (
                candidate[0] == kept[0][0] and index > kept[0][1]
            ):
                winners[key] = (candidate, row)
                dropped += 1
            else:
                dropped += 1
    return winners, order, dropped


def recompute_groups(rows: list) -> dict:
    unknown = sum(1 for row in rows if _canonical_region(row.get("region")) is None)
    winners, order, dropped = _dedupe(rows)
    totals = {region: 0.0 for region in REGION_ORDER}
    for key in order:
        region, _month = key
        amount = _number(winners[key][1].get("amount"))
        if amount is None:
            continue
        totals[region] += amount
    totals = {region: round(totals[region], 2) for region in REGION_ORDER}
    grand = round(sum(totals.values()), 2)
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return {
        "n_rows": len(rows),
        "n_unknown_region": unknown,
        "n_duplicates_dropped": dropped,
        "totals": totals,
        "grand_total": grand,
        "top_region": ranked[0][0],
        "_kept": {f"{key[0]}|{key[1]}": winners[key][1].get("amount") for key in order},
    }


def points_groups(result: dict, xlim, ylim) -> list:
    return [[index, result["totals"][region]] for index, region in enumerate(REGION_ORDER)]


def aux_groups(result: dict, xlim, ylim) -> list:
    level = sum(result["totals"].values()) / len(REGION_ORDER)
    return [[xlim[0], level], [xlim[1], level]]


def mutate_groups(path: Path) -> str:
    """Give the last loser of the first duplicated key the highest revision.

    The winner of that key changes, so a per-region total must move; an implementation
    that summed every row, or dropped rows without reading `revision`, does not move the
    same way this verifier's recomputation does.
    """
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
        fields = list(rows[0].keys())
    groups: dict = {}
    for index, row in enumerate(rows):
        region = _canonical_region(row.get("region"))
        if region is None:
            continue
        key = (region, str(row.get("month") or "").strip())
        groups.setdefault(key, []).append(index)
    target = None
    for key, indexes in groups.items():
        if len(indexes) < 2:
            continue
        revisions = [_number(rows[index].get("revision")) or 0.0 for index in indexes]
        highest = max(revisions)
        winners = [
            index for index, revision in zip(indexes, revisions) if revision == highest
        ]
        losers = [index for index in indexes if index not in winners]
        if losers:
            target = (key, losers[-1], highest)
            break
    if target is None:
        raise RuntimeError("the fixture has no duplicated key to mutate")
    key, index, highest = target
    rows[index]["revision"] = f"{int(highest) + 1}"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return f"revision of the last loser of {key[0]}|{key[1]} raised to {int(highest) + 1}"


# ------------------------------------------------------------------ sample: c-boundary
TEMP_LOW, TEMP_HIGH = -40.0, 85.0


def recompute_boundary(rows: list) -> dict:
    valid = []
    rejected = []
    for row in rows:
        temperature = _number(row.get("temp_c"))
        identifier = str(row.get("id") or "").strip()
        if temperature is None or not (TEMP_LOW <= temperature <= TEMP_HIGH):
            rejected.append(identifier)
            continue
        valid.append((identifier, temperature, _number(row.get("count"))))
    counts = [int(item[2]) if item[2] is not None else 0 for item in valid]
    total = sum(counts)
    temperatures = [item[1] for item in valid]
    share = (max(counts) / total) if total else None
    return {
        "n_rows": len(rows),
        "n_valid": len(valid),
        "n_rejected": len(rejected),
        "rejected_ids": sorted(rejected),
        "total_count": total,
        "zero_count_ids": sorted(item[0] for item in valid if (item[2] or 0) == 0),
        "mean_temp": _fsum(temperatures) / len(temperatures) if temperatures else None,
        "min_temp": min(temperatures) if temperatures else None,
        "max_temp": max(temperatures) if temperatures else None,
        "share_max": share,
        "_valid": valid,
    }


def points_boundary(result: dict, xlim, ylim) -> list:
    return [[index, item[1]] for index, item in enumerate(result["_valid"])]


def aux_boundary(result: dict, xlim, ylim) -> list:
    level = result["mean_temp"]
    return [[xlim[0], level], [xlim[1], level]]


def mutate_boundary(path: Path) -> str:
    """Move one endpoint across the inclusive boundary: 85.0 becomes 85.5."""
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
        fields = list(rows[0].keys())
    target = None
    for row in rows:
        if _number(row.get("temp_c")) == TEMP_HIGH:
            target = row
            break
    if target is None:
        raise RuntimeError("the fixture has no row exactly on the upper boundary")
    target["temp_c"] = "85.5"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return "the row exactly on 85.0 moved to 85.5, so it is now out of range"


SAMPLE_RULES = {
    "a-missing": {
        "dataFile": "data/readings.csv",
        "mode": "markers",
        "recompute": recompute_missing,
        "points": points_missing,
        "aux": aux_missing,
        "mutate": mutate_missing,
        "required": (
            "n_rows", "n_valid", "n_missing_value", "n_bad_ts",
            "mean", "std", "min", "max", "median", "slope",
        ),
        "tolerance": {"mean": ("rel", 1e-9), "std": ("rel", 1e-9), "min": ("rel", 1e-9),
                      "max": ("rel", 1e-9), "median": ("rel", 1e-9), "slope": ("rel", 1e-9)},
        "plot": "红色圆点标记，无连线；蓝色直线为最小二乘拟合线",
    },
    "b-groups": {
        "dataFile": "data/orders.csv",
        "mode": "bars",
        "recompute": recompute_groups,
        "points": points_groups,
        "aux": aux_groups,
        "mutate": mutate_groups,
        "required": (
            "n_rows", "n_unknown_region", "n_duplicates_dropped",
            "totals", "grand_total", "top_region",
        ),
        "tolerance": {"grand_total": ("abs", 0.0051)},
        "plot": "红色柱状图，y 轴从 0 开始；蓝色横线为四区均值的水平线",
    },
    "c-boundary": {
        "dataFile": "data/sensors.csv",
        "mode": "markers",
        "recompute": recompute_boundary,
        "points": points_boundary,
        "aux": aux_boundary,
        "mutate": mutate_boundary,
        "required": (
            "n_rows", "n_valid", "n_rejected", "rejected_ids", "total_count",
            "zero_count_ids", "mean_temp", "min_temp", "max_temp", "share_max",
        ),
        "tolerance": {"mean_temp": ("rel", 1e-9), "min_temp": ("rel", 1e-9),
                      "max_temp": ("rel", 1e-9), "share_max": ("abs", 1e-6)},
        "plot": "红色圆点标记，无连线；蓝色横线为均温水平线",
    },
}


# ------------------------------------------------------------------------- comparison
def compare_results(submitted: dict, expected: dict, rules: dict) -> list:
    problems = []
    missing = [key for key in rules["required"] if key not in submitted]
    if missing:
        problems.append(f"missing keys {missing}")
    for key in rules["required"]:
        if key not in submitted:
            continue
        want = expected.get(key)
        got = submitted[key]
        kind, tolerance = rules["tolerance"].get(key, ("exact", 0))
        if kind == "exact":
            if isinstance(want, dict):
                if not isinstance(got, dict):
                    problems.append(f"{key} is not an object")
                    continue
                for name in want:
                    if name not in got:
                        problems.append(f"{key}.{name} missing")
                    elif not _close(got[name], want[name], 1e-9, 1e-6):
                        problems.append(f"{key}.{name}={got[name]!r} != {want[name]!r}")
                extra = [name for name in got if name not in want]
                if extra:
                    problems.append(f"{key} has unexpected entries {sorted(extra)}")
            elif isinstance(want, list):
                if [str(item) for item in got] != [str(item) for item in want]:
                    problems.append(f"{key}={got!r} != {want!r}")
            elif isinstance(want, str) or isinstance(got, str):
                if str(got) != str(want):
                    problems.append(f"{key}={got!r} != {want!r}")
            elif not _close(got, want, 0.0, 0.0):
                problems.append(f"{key}={got!r} != {want!r}")
        elif kind == "rel":
            if not _close(got, want, tolerance):
                problems.append(f"{key}={got!r} != {want!r}")
        else:
            if not _close(got, want, 0.0, tolerance):
                problems.append(f"{key}={got!r} != {want!r}")
    return problems


def load_rows(path: Path) -> list:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


# ----------------------------------------------------------------------------- figure
def _merge_stacked(blobs: list, cx_tolerance: float = 3.0, row_gap: int = 6) -> list:
    """One marker drawn over a line can arrive as two caps; a marker is one blob.

    Whether the agent draws the line first or the markers first is presentation, and the
    contract does not care. What must not happen is that the measurement reports two
    marks where the data has one, so vertically stacked pieces at the same x are joined.
    """
    merged = [dict(blob) for blob in sorted(blobs, key=lambda item: item["top"])]
    changed = True
    while changed:
        changed = False
        for outer in range(len(merged)):
            for inner in range(outer + 1, len(merged)):
                one, two = merged[outer], merged[inner]
                if abs(one["cx"] - two["cx"]) > cx_tolerance:
                    continue
                gap = max(two["top"] - one["bottom"], one["top"] - two["bottom"])
                if gap > row_gap:
                    continue
                total = one["area"] + two["area"]
                for key in ("cx", "cy"):
                    merged[outer][key] = (one[key] * one["area"] + two[key] * two["area"]) / total
                merged[outer]["area"] = total
                merged[outer]["top"] = min(one["top"], two["top"])
                merged[outer]["bottom"] = max(one["bottom"], two["bottom"])
                merged[outer]["left"] = min(one["left"], two["left"])
                merged[outer]["right"] = max(one["right"], two["right"])
                merged.pop(inner)
                changed = True
                break
            if changed:
                break
    return merged


def judge_figure(figure_path: Path, points: list, aux: list, axis: dict, mode: str,
                 sample_checks, prefix: str) -> dict:
    """Measure the picture and decide whether it is a picture of *these* numbers."""
    import numpy as np

    facts = {"mode": mode}
    array = imgprobe.load_rgb(figure_path)
    height, width = array.shape[:2]
    facts["size"] = [width, height]
    if (width, height) != (IMAGE_WIDTH, IMAGE_HEIGHT):
        sample_checks.fail(f"{prefix}-size", "figure size",
                           f"{width}x{height} != {IMAGE_WIDTH}x{IMAGE_HEIGHT}")
        return facts
    sample_checks.add(f"{prefix}-size", "figure size", True, f"{width}x{height}")

    colour, share = imgprobe.dominant_colour(array)
    facts["background"] = list(colour)
    white = colour == (255, 255, 255) and share > 0.5
    sample_checks.add(f"{prefix}-background", "white background", white,
                      f"dominant colour {colour} covering {share:.0%}")

    red = imgprobe.mask_colour(array, imgprobe.RED)
    blue = imgprobe.mask_colour(array, imgprobe.BLUE)
    facts["redPixels"] = int(red.sum())
    facts["bluePixels"] = int(blue.sum())
    ink = int(red.sum())
    if ink < 80:
        sample_checks.fail(f"{prefix}-ink", "the series is drawn",
                           f"only {ink} red pixels: nothing of the data is drawn")
        return facts
    sample_checks.add(f"{prefix}-ink", "the series is drawn", True,
                      f"{ink} red pixels, {int(blue.sum())} blue pixels")

    frame = imgprobe.detect_axes_frame(array)
    facts["frame"] = frame
    if frame is None:
        sample_checks.fail(f"{prefix}-frame", "axes frame found",
                           "no four-spine box in near-black pixels; the declared axis "
                           "limits cannot be mapped onto the pixels")
        return facts
    edges = frame.get("edges", {})
    sample_checks.add(f"{prefix}-frame", "axes frame found", True,
                      f"box {frame['left']}..{frame['right']} x {frame['top']}..{frame['bottom']}; "
                      + ", ".join(f"{side} span={edge['span']}px "
                                  f"fill={edge['fill']:.3f} gap={edge['maxGap']}px"
                                  for side, edge in edges.items()))

    xlim = axis["xlim"]
    ylim = axis["ylim"]
    span_x = float(xlim[1] - xlim[0])
    span_y = float(ylim[1] - ylim[0])
    facts["axis"] = axis
    ordered_points = sorted(points, key=lambda item: item[0])

    # -- primary series -------------------------------------------------------
    if mode == "bars":
        columns = []
        for column in range(frame["left"] + 1, frame["right"]):
            rows = np.nonzero(red[frame["top"] + 1:frame["bottom"], column])[0]
            if rows.size == 0:
                columns.append(None)
            else:
                columns.append(
                    (column, int(rows.min()) + frame["top"] + 1, int(rows.max()) + frame["top"] + 1)
                )
        plateaus = []
        current = None
        for entry in columns:
            if entry is None:
                if current:
                    plateaus.append(current)
                    current = None
                continue
            if current is None:
                current = {"columns": [entry[0]], "top": entry[1], "bottom": entry[2]}
            else:
                current["columns"].append(entry[0])
                current["top"] = min(current["top"], entry[1])
                current["bottom"] = max(current["bottom"], entry[2])
        if current:
            plateaus.append(current)
        facts["plateaus"] = len(plateaus)
        if len(plateaus) != len(ordered_points):
            sample_checks.fail(f"{prefix}-marks", "one bar per data point",
                               f"{len(plateaus)} bars drawn, {len(ordered_points)} values "
                               f"expected: a missing or merged bar is a wrong picture")
            return facts
        problems = []
        measured = []
        worst = 0.0
        for plateau in plateaus:
            centre = (plateau["columns"][0] + plateau["columns"][-1]) / 2.0
            x, top_value = imgprobe.to_data(frame, xlim, ylim, centre, plateau["top"])
            measured.append([round(x, 3), round(top_value, 3)])
            want = min(ordered_points, key=lambda item: abs(float(item[0]) - x))
            want_x, want_y = float(want[0]), float(want[1])
            dx = abs(x - want_x) / span_x
            dy = abs(top_value - want_y) / span_y
            worst = max(worst, dx, dy)
            if dx > POINT_TOLERANCE or dy > POINT_TOLERANCE:
                problems.append(
                    f"bar at x={x:.3f} reaches {top_value:.3f}, the data says "
                    f"({want_x:.3f},{want_y:.3f}) -- off by {dx:.1%}/{dy:.1%} of the span"
                )
            if plateau["bottom"] < frame["bottom"] - 4:
                problems.append(
                    f"bar at x={x:.3f} stops at row {plateau['bottom']}, not on the y=0 baseline"
                )
        facts["measured"] = measured
        facts["marksWorstError"] = round(worst, 4)
        sample_checks.add(f"{prefix}-marks", "every bar reaches its own value", not problems,
                          "; ".join(problems[:4]) or f"{len(plateaus)} bars match the data")
    else:
        blobs = _merge_stacked(imgprobe.blobs(red, min_area=5, merge_distance=2.0))
        facts["blobs"] = len(blobs)
        if len(blobs) != len(ordered_points):
            sample_checks.fail(
                f"{prefix}-marks", "one drawn mark per data point",
                f"{len(blobs)} marks in the picture, {len(ordered_points)} points in the data",
            )
            return facts
        measured = []
        for blob in blobs:
            x, y = imgprobe.to_data(frame, xlim, ylim, blob["cx"], blob["cy"])
            measured.append((x, y))
        measured.sort(key=lambda item: item[0])
        problems = []
        worst = 0.0
        for expected, (x, y) in zip(ordered_points, measured):
            want_x, want_y = float(expected[0]), float(expected[1])
            dx = abs(x - want_x) / span_x
            dy = abs(y - want_y) / span_y
            worst = max(worst, dx, dy)
            if dx > POINT_TOLERANCE or dy > POINT_TOLERANCE:
                problems.append(
                    f"drawn at ({x:.3f},{y:.3f}) where the data says "
                    f"({want_x:.3f},{want_y:.3f}) -- off by {dx:.1%}/{dy:.1%} of the axis span"
                )
        facts["measured"] = [[round(item[0], 3), round(item[1], 3)] for item in measured]
        facts["marksWorstError"] = round(worst, 4)
        sample_checks.add(f"{prefix}-marks", "every drawn mark sits where its data point belongs",
                          not problems,
                          "; ".join(problems[:4]) or f"{len(measured)} marks match the data")

    # -- secondary series -----------------------------------------------------
    if not aux:
        return facts
    profile = imgprobe.column_profile(blue, frame, rows=24)
    (ax0, ay0), (ax1, ay1) = aux[0], aux[1]
    if ax1 == ax0:
        sample_checks.fail(f"{prefix}-aux", "the second series follows its declared line",
                           "the declared line has no horizontal extent")
        return facts
    gradient = (ay1 - ay0) / (ax1 - ax0)
    covered = 0
    worst = 0.0
    mismatches = []
    for sample in profile:
        if sample["row"] is None:
            continue
        covered += 1
        x_data, y_data = imgprobe.to_data(frame, xlim, ylim, sample["column"], sample["row"])
        want = ay0 + gradient * (x_data - ax0)
        error = abs(y_data - want) / span_y
        worst = max(worst, error)
        if error > AUX_TOLERANCE:
            mismatches.append(f"x={x_data:.3f}: line at {y_data:.3f}, expected {want:.3f}")
    coverage = covered / len(profile)
    ends_drawn = profile[0]["row"] is not None and profile[-1]["row"] is not None
    facts["auxCoverage"] = round(coverage, 3)
    facts["auxWorstError"] = round(worst, 4)
    ok = coverage >= 0.5 and ends_drawn and not mismatches
    detail = "; ".join(mismatches[:3])
    if not detail:
        if not ends_drawn:
            detail = ("the line does not reach both ends of the box: it is drawn over part "
                      "of the axis only")
        elif coverage < 0.5:
            detail = f"the line is visible in only {coverage:.0%} of the sampled columns"
        else:
            detail = (f"line present in {covered}/{len(profile)} sampled columns, "
                      f"worst gap {worst:.2%} of the span")
    sample_checks.add(f"{prefix}-aux", "the second series follows its declared line", ok, detail)
    return facts


# ---------------------------------------------------------------------------- re-runs
def copy_workspace(workspace: Path, target: Path, keep_out: bool) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for item in workspace.iterdir():
        if item.name == "out" and not keep_out:
            continue
        destination = target / item.name
        if item.is_dir():
            shutil.copytree(item, destination)
        else:
            shutil.copy2(item, destination)


def run_analysis(python: str, cwd: Path, timeout: int):
    environment = dict(os.environ)
    environment["MPLBACKEND"] = "Agg"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment.pop("PYTHONPATH", None)
    return checks_lib.run([python, "analysis.py"], cwd, timeout=timeout, env=environment)


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def figure_difference(first: Path, second: Path) -> float:
    import numpy as np

    from PIL import Image

    with Image.open(first) as one, Image.open(second) as two:
        a = np.asarray(one.convert("RGB"), dtype=np.float32)
        b = np.asarray(two.convert("RGB"), dtype=np.float32)
    if a.shape != b.shape:
        return 255.0
    return float(np.abs(a - b).mean())


# -------------------------------------------------------------------------- verifier
def verify(sample: str, workspace: Path, seed: Path, python: str, tmp_root: Path,
           keep: bool) -> dict:
    rules = SAMPLE_RULES[sample]
    checks = checks_lib.Checks()

    data_in_workspace = workspace / rules["dataFile"]
    data_in_seed = seed / rules["dataFile"]
    if not data_in_seed.is_file():
        raise FileNotFoundError(f"seed input missing: {data_in_seed}")

    # T1 -- the input is the input
    if not data_in_workspace.is_file():
        checks.fail("T1", "the input file is untouched",
                    f"{rules['dataFile']} is missing from the workspace")
    else:
        same = (checks_lib.sha256_file(data_in_workspace)
                == checks_lib.sha256_file(data_in_seed))
        checks.add("T1", "the input file is untouched", same,
                   "sha256 matches the seed" if same
                   else "the workspace input differs from the seed: the answer was fitted "
                        "to a changed input")

    rows = load_rows(data_in_seed)
    expected = rules["recompute"](rows)

    # T2 -- there is code, and it compiles
    code_path = workspace / "analysis.py"
    code_ok = False
    if not code_path.is_file():
        checks.fail("T2", "analysis.py exists and compiles", "analysis.py is missing")
    else:
        source = code_path.read_text(encoding="utf-8", errors="replace")
        try:
            compile(source, str(code_path), "exec")
            code_ok = len(source) >= 200
            checks.add("T2", "analysis.py exists and compiles", code_ok,
                       f"{len(source)} chars, compiles" if code_ok
                       else f"only {len(source)} chars: a placeholder is not a solution")
        except SyntaxError as error:
            checks.fail("T2", "analysis.py exists and compiles",
                        f"syntax error line {error.lineno}: {error.msg}")

    # T3 -- the answers
    results_path = workspace / "out" / "results.json"
    submitted = read_json(results_path)
    results_ok = False
    if submitted is None:
        checks.fail("T3", "out/results.json matches an independent recomputation",
                    "missing or not JSON")
    else:
        problems = compare_results(submitted, expected, rules)
        results_ok = not problems
        checks.add("T3", "out/results.json matches an independent recomputation",
                   results_ok, "; ".join(problems[:6]) or
                   f"{len(rules['required'])} keys recomputed from the seed input agree")

    # T4 -- what the agent says it drew
    plot_path = workspace / "out" / "plot_data.json"
    plot = read_json(plot_path)
    axis = None
    plot_ok = False
    if plot is None:
        checks.fail("T4", "out/plot_data.json carries the drawn arrays and the axis limits",
                    "missing or not JSON")
    else:
        problems = []
        points = plot.get("points")
        aux = plot.get("aux")
        if not isinstance(points, list) or not points:
            problems.append("points is missing or empty")
        if not isinstance(aux, list) or len(aux) != 2:
            problems.append("aux must be exactly two endpoints of one straight line")
        axis_block = plot.get("axis")
        if not isinstance(axis_block, dict):
            problems.append("axis is missing")
        else:
            for key in AXIS_KEYS:
                value = axis_block.get(key)
                if not (isinstance(value, list) and len(value) == 2
                        and all(isinstance(item, (int, float)) for item in value)
                        and value[1] > value[0]):
                    problems.append(f"axis.{key} must be two increasing numbers")
            if not problems:
                axis = {"xlim": [float(axis_block["xlim"][0]), float(axis_block["xlim"][1])],
                        "ylim": [float(axis_block["ylim"][0]), float(axis_block["ylim"][1])]}
        if not problems:
            want_points = rules["points"](expected, axis["xlim"], axis["ylim"])
            want_aux = rules["aux"](expected, axis["xlim"], axis["ylim"])
            span_x = axis["xlim"][1] - axis["xlim"][0]
            span_y = axis["ylim"][1] - axis["ylim"][0]
            if len(points) != len(want_points):
                problems.append(f"{len(points)} points drawn, {len(want_points)} rows to draw")
            else:
                pairs = sorted(
                    ([float(item[0]), float(item[1])] for item in points), key=lambda item: item[0]
                )
                wanted = sorted(want_points, key=lambda item: item[0])
                for got, want in zip(pairs, wanted):
                    if abs(got[0] - want[0]) > 1e-6 * max(1.0, abs(want[0])) or \
                            abs(got[1] - want[1]) > 1e-9 * max(1.0, abs(want[1])):
                        problems.append(f"point {got} != expected {want}")
                        break
            for index in range(2):
                if abs(float(aux[index][0]) - want_aux[index][0]) > 1e-6 * span_x + 1e-9 or \
                        abs(float(aux[index][1]) - want_aux[index][1]) > 1e-6 * span_y + 1e-9:
                    problems.append(f"aux[{index}]={aux[index]} != {want_aux[index]}")
                    break
            if rules["mode"] == "bars" and abs(axis["ylim"][0]) > 1e-9:
                problems.append(f"the bar chart must start at 0, axis.ylim[0]={axis['ylim'][0]}")
        plot_ok = not problems
        checks.add("T4", "out/plot_data.json carries the drawn arrays and the axis limits",
                   plot_ok, "; ".join(problems[:5]) or "points, aux and axis agree with the data")

    # T5/T6/T7 -- the picture
    figure_path = workspace / "out" / "figure.png"
    facts = {}
    if not figure_path.is_file():
        checks.fail("T5", "out/figure.png is a real PNG", "missing")
    elif not figure_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
        checks.fail("T5", "out/figure.png is a real PNG", "no PNG magic bytes")
    else:
        try:
            imgprobe.load_rgb(figure_path)
            checks.add("T5", "out/figure.png is a real PNG", True, "decodes")
            if plot_ok and axis is not None:
                facts = judge_figure(
                    figure_path,
                    rules["points"](expected, axis["xlim"], axis["ylim"]),
                    rules["aux"](expected, axis["xlim"], axis["ylim"]),
                    axis, rules["mode"], checks, "T6",
                )
            else:
                checks.fail("T6", "the picture is a picture of the data",
                            "skipped: no valid plot_data.json to check the picture against")
        except Exception as error:  # noqa: BLE001 - a decode failure is a finding
            checks.fail("T5", "out/figure.png is a real PNG", f"cannot decode: {error}")

    # T8 -- the code reproduces its own outputs
    rerun_dir = Path(tempfile.mkdtemp(prefix="rerun-", dir=str(tmp_root)))
    environment_note = ""
    if not (code_ok and results_ok):
        checks.fail("T8", "re-running analysis.py reproduces the submitted outputs",
                    "skipped: no runnable code or no matching results.json")
    else:
        try:
            copy_workspace(workspace, rerun_dir, keep_out=False)
            outcome = run_analysis(python, rerun_dir, timeout=300)
            problems = []
            if outcome.returncode != 0:
                problems.append(f"exit {outcome.returncode}: "
                                f"{(outcome.stderr or '').strip()[-300:]}")
            else:
                again = read_json(rerun_dir / "out" / "results.json")
                if again is None:
                    problems.append("the re-run wrote no out/results.json")
                else:
                    problems += [f"re-run: {item}"
                                 for item in compare_results(again, expected, rules)[:3]]
                plot_again = read_json(rerun_dir / "out" / "plot_data.json")
                if plot_again is None:
                    problems.append("the re-run wrote no out/plot_data.json")
                figure_again = rerun_dir / "out" / "figure.png"
                if not figure_again.is_file():
                    problems.append("the re-run wrote no out/figure.png")
                elif figure_path.is_file():
                    difference = figure_difference(figure_path, figure_again)
                    if difference > 2.0:
                        problems.append(
                            f"the re-run's figure differs from the submitted one "
                            f"(mean |delta| {difference:.1f}/255)")
            checks.add("T8", "re-running analysis.py reproduces the submitted outputs",
                       not problems, "; ".join(problems[:3])
                       or "results, plotted arrays and figure reproduced")
        except Exception as error:  # noqa: BLE001
            checks.fail("T8", "re-running analysis.py reproduces the submitted outputs",
                        f"the re-run could not be made: {error}")

    # T9 -- the code computes from the input
    counter_dir = Path(tempfile.mkdtemp(prefix="counterfactual-", dir=str(tmp_root)))
    if not code_ok:
        checks.fail("T9", "the code answers a changed input with changed answers",
                    "skipped: no runnable code")
    else:
        try:
            copy_workspace(workspace, counter_dir, keep_out=False)
            mutated = counter_dir / rules["dataFile"]
            description = rules["mutate"](mutated)
            shifted_rows = load_rows(mutated)
            shifted_expected = rules["recompute"](shifted_rows)
            outcome = run_analysis(python, counter_dir, timeout=300)
            problems = []
            if outcome.returncode != 0:
                problems.append(f"exit {outcome.returncode} on the changed input: "
                                f"{(outcome.stderr or '').strip()[-300:]}")
            else:
                shifted = read_json(counter_dir / "out" / "results.json")
                if shifted is None:
                    problems.append("no out/results.json after the changed input")
                else:
                    problems += [f"on the changed input: {item}"
                                 for item in compare_results(shifted, shifted_expected, rules)[:3]]
                counter_figure = counter_dir / "out" / "figure.png"
                if not counter_figure.is_file():
                    problems.append("the changed input produced no figure")
                elif figure_path.is_file():
                    difference = figure_difference(figure_path, counter_figure)
                    if difference < 0.5:
                        problems.append(
                            "the figure did not change although the input did: it is a "
                            "picture of the answer, not of the data")
            checks.add("T9", "the code answers a changed input with changed answers",
                       not problems,
                       (f"{description}; " + "; ".join(problems[:3])) if problems
                       else f"{description}; every recomputed value moved as the formulas say")
        except Exception as error:  # noqa: BLE001
            checks.fail("T9", "the code answers a changed input with changed answers",
                        f"the counterfactual could not be made: {error}")

    if not keep:
        shutil.rmtree(rerun_dir, ignore_errors=True)
        shutil.rmtree(counter_dir, ignore_errors=True)

    return checks_lib.build_report(
        "T04",
        sample,
        checks,
        {
            "workspace": str(workspace),
            "seed": str(seed),
            "inputSha256": checks_lib.sha256_file(data_in_seed),
            "figureFacts": facts,
            "recomputed": {key: value for key, value in expected.items()
                           if not key.startswith("_")},
            "note": environment_note or "re-ran analysis.py in scratch copies; no provider calls",
        },
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="T04 external verifier")
    parser.add_argument("--sample", required=True, choices=sorted(SAMPLE_RULES))
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--seed", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--tmp-root", default=None)
    parser.add_argument("--keep-tmp", action="store_true")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace)
    seed = Path(args.seed)
    if not workspace.is_dir():
        return checks_lib.setup_error("T04", f"workspace {workspace} is not a directory",
                                      args.json_out)
    if not seed.is_dir():
        return checks_lib.setup_error("T04", f"seed {seed} is not a directory", args.json_out)
    tmp_root = Path(args.tmp_root) if args.tmp_root else Path(tempfile.mkdtemp(prefix="t04-"))
    tmp_root.mkdir(parents=True, exist_ok=True)
    report = verify(args.sample, workspace, seed, args.python, tmp_root, args.keep_tmp)
    return checks_lib.emit(report, args.json_out)


if __name__ == "__main__":
    sys.exit(main())
