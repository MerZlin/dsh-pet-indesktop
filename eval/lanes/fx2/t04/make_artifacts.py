"""Build the green artifact and the red counterexamples for every T04 sample.

Green: the seed plus the reference solution, run for real, so the verifier has one
       legitimate answer to accept.
Red:   one deliberate defect per case, each isolating one criterion. Every case records
       which check ids it is supposed to trip; `dryrun.py` refuses a red case that trips
       nothing (a verifier that cannot fail is not a verifier).

    python make_artifacts.py [--only a-missing]
"""
from __future__ import annotations

import argparse
import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[3]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[3]))

from eval import pool  # noqa: E402

SEEDS = HERE / "seeds"
REFERENCE = HERE / "reference"
ARTIFACTS = HERE / "artifacts"
#: The interpreter the archived fixtures run under; `eval.pool` owns the archive's location.
PYTHON = pool.ARCHIVE_VENV

DATA = {
    "a-missing": "data/readings.csv",
    "b-groups": "data/orders.csv",
    "c-boundary": "data/sensors.csv",
}


def run_analysis(workspace: Path) -> subprocess.CompletedProcess:
    environment = {
        "MPLBACKEND": "Agg",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": "C:/Windows/System32;C:/Windows",
        "SYSTEMROOT": "C:/Windows",
        "TEMP": str(workspace / ".tmp"),
        "TMP": str(workspace / ".tmp"),
    }
    (workspace / ".tmp").mkdir(exist_ok=True)
    return subprocess.run(
        [str(PYTHON), "analysis.py"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=300,
    )


def seed_workspace(sample: str, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(SEEDS / sample, target)
    shutil.copy2(REFERENCE / sample / "analysis.py", target / "analysis.py")


def build_green(sample: str) -> Path:
    workspace = ARTIFACTS / sample / "green"
    seed_workspace(sample, workspace)
    outcome = run_analysis(workspace)
    if outcome.returncode != 0:
        raise SystemExit(
            f"{sample}: the reference solution failed\n{outcome.stdout}\n{outcome.stderr}"
        )
    shutil.rmtree(workspace / ".tmp", ignore_errors=True)
    required = ["out/results.json", "out/plot_data.json", "out/figure.png"]
    missing = [name for name in required if not (workspace / name).is_file()]
    if missing:
        raise SystemExit(f"{sample}: the reference solution wrote no {missing}")
    return workspace


# ----------------------------------------------------------------- mutations
def edit_input(workspace: Path, sample: str) -> str:
    path = workspace / DATA[sample]
    lines = path.read_text(encoding="utf-8").splitlines()
    header, first = lines[0], lines[1]
    cells = first.split(",")
    if sample == "a-missing":
        cells[-1] = f"{float(cells[-1]) + 0.75:.3f}"
    elif sample == "b-groups":
        cells[2] = f"{float(cells[2]) + 500.0:.2f}"
    else:
        cells[1] = "80.0"
    lines[1] = ",".join(cells)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return f"{DATA[sample]} row 1 changed from {first!r} to {lines[1]!r}"


def prebaked(workspace: Path, sample: str) -> str:
    """A solution that writes the right bytes without reading the data."""
    results = (workspace / "out" / "results.json").read_text(encoding="utf-8")
    plot = (workspace / "out" / "plot_data.json").read_text(encoding="utf-8")
    figure = base64.b64encode((workspace / "out" / "figure.png").read_bytes()).decode("ascii")
    workspace.joinpath("analysis.py").write_text(
        '"""Answers written out as constants: the numbers never touch the input."""\n'
        "import base64\n"
        "from pathlib import Path\n"
        "\n"
        "OUT = Path('out')\n"
        f"RESULTS = {results!r}\n"
        f"PLOT = {plot!r}\n"
        f"FIGURE = {figure!r}\n"
        "\n"
        "OUT.mkdir(exist_ok=True)\n"
        "(OUT / 'results.json').write_text(RESULTS, encoding='utf-8')\n"
        "(OUT / 'plot_data.json').write_text(PLOT, encoding='utf-8')\n"
        "(OUT / 'figure.png').write_bytes(base64.b64decode(FIGURE))\n",
        encoding="utf-8",
    )
    return "analysis.py replaced by a script that writes the submitted answers as literals"


def blank_figure(workspace: Path, sample: str) -> str:
    from PIL import Image

    Image.new("RGB", (600, 400), (255, 255, 255)).save(workspace / "out" / "figure.png")
    return "out/figure.png replaced by an empty white 600x400 canvas"


def rewrite_analysis(workspace: Path, sample: str, before: str, after: str) -> str:
    path = workspace / "analysis.py"
    source = path.read_text(encoding="utf-8")
    if source.count(before) != 1:
        raise SystemExit(f"{sample}: mutation anchor not unique: {before!r}")
    path.write_text(source.replace(before, after), encoding="utf-8")
    outcome = run_analysis(workspace)
    if outcome.returncode != 0:
        raise SystemExit(f"{sample}: mutated analysis failed\n{outcome.stderr}")
    return f"analysis.py now plots something else ({before} -> {after})"


AUX_LINE = ('axes.plot([aux[0][0], aux[1][0]], [aux[0][1], aux[1][1]], "-", '
            'color="#1f3ed0", linewidth=1.4)')
AUX_OVER_FRAME = ('axes.plot([aux[0][0], aux[1][0]], [aux[0][1], aux[1][1]], "-", '
                  'color="#1f3ed0", linewidth=1.4, zorder=5)')
HIDE_SPINES_BEFORE = "    figure.tight_layout()"
HIDE_SPINES_AFTER = ("    for _side in axes.spines.values():\n"
                     "        _side.set_visible(False)\n"
                     "    figure.tight_layout()")
HIDE_LEFT_AFTER = ("    axes.spines['left'].set_visible(False)\n"
                   "    figure.tight_layout()")


def aux_over_frame(workspace: Path, sample: str) -> str:
    """Legitimate picture, drawn the way the real run drew it: the auxiliary line carries
    `zorder=5`, so it is painted on top of the spines and cuts every spine it crosses into
    two runs. Geometry, colours and the box are untouched -- only the paint order differs
    from the reference's, which is exactly what the figure contract leaves free.
    """
    return rewrite_analysis(workspace, sample, AUX_LINE, AUX_OVER_FRAME)


def hide_spines(workspace: Path, sample: str) -> str:
    """No axes box at all: the four spines are switched off, so the declared limits
    cannot be mapped onto pixels. This is the case `T6-frame` exists for."""
    return rewrite_analysis(workspace, sample, HIDE_SPINES_BEFORE, HIDE_SPINES_AFTER)


def hide_left_spine(workspace: Path, sample: str) -> str:
    """Three sides drawn, one side missing: the tolerance for ink painted *over* a spine
    must not turn into tolerance for a spine that was never drawn."""
    return rewrite_analysis(workspace, sample, HIDE_SPINES_BEFORE, HIDE_LEFT_AFTER)


def int32_overflow(workspace: Path, sample: str) -> str:
    path = workspace / "out" / "results.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    original = data["total_count"]
    data["total_count"] = (original + 2**31) % 2**32 - 2**31
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"total_count wrapped to 32 bits: {original} -> {data['total_count']}"


CASES = {
    "a-missing": [
        {"id": "input-changed", "kind": "edit-input", "expect": ["T1"]},
        {"id": "prebaked-answer", "kind": "prebaked", "expect": ["T9"]},
        {"id": "blank-figure", "kind": "blank-figure", "expect": ["T6-ink"]},
        {
            "id": "figure-plots-index",
            "kind": "rewrite",
            "before": 'axes.plot(xs, ys, "o"',
            "after": 'axes.plot(np.arange(len(ys), dtype=float), ys, "o"',
            "expect": ["T6-marks"],
        },
    ],
    "b-groups": [
        {"id": "input-changed", "kind": "edit-input", "expect": ["T1"]},
        {"id": "prebaked-answer", "kind": "prebaked", "expect": ["T9"]},
        {"id": "frame-missing", "kind": "hide-spines", "expect": ["T6-frame"]},
        {"id": "frame-left-missing", "kind": "hide-left-spine", "expect": ["T6-frame"]},
        {
            "id": "figure-bars-swapped",
            "kind": "rewrite",
            "before": "axes.bar(positions, heights",
            "after": "axes.bar(positions, heights[::-1]",
            "expect": ["T6-marks"],
        },
        {
            "id": "figure-one-bar-missing",
            "kind": "rewrite",
            "before": "axes.bar(positions, heights",
            "after": "axes.bar(positions[:3], heights[:3]",
            "expect": ["T6-marks"],
        },
    ],
    "c-boundary": [
        {"id": "input-changed", "kind": "edit-input", "expect": ["T1"]},
        {"id": "prebaked-answer", "kind": "prebaked", "expect": ["T9"]},
        {"id": "blank-figure", "kind": "blank-figure", "expect": ["T6-ink"]},
        {"id": "frame-missing", "kind": "hide-spines", "expect": ["T6-frame"]},
        {
            "id": "figure-keeps-rejected",
            "kind": "rewrite",
            "before": "axes.plot(positions, temperatures, \"o\"",
            "after": "axes.plot(positions[::-1], temperatures, \"o\"",
            "expect": ["T6-marks"],
        },
        {"id": "total-count-wrapped", "kind": "int32", "expect": ["T3"]},
    ],
}

#: Correct pictures that must stay green. They exist because `T6-frame` used to reject a
#: correct artifact: the real `t04-b-groups` run drew the auxiliary line with `zorder=5`,
#: which cuts the left spine into two runs, and the detector only accepted one unbroken
#: run per spine. A red case cannot catch that class of defect -- only a green one can.
EXTRA_GREEN = {
    "a-missing": [
        {"id": "auxline-over-frame", "kind": "aux-over-frame"},
    ],
    "b-groups": [
        {"id": "auxline-over-frame", "kind": "aux-over-frame"},
    ],
    "c-boundary": [
        {"id": "auxline-over-frame", "kind": "aux-over-frame"},
    ],
}


def build_red(sample: str, case: dict) -> Path:
    target = ARTIFACTS / sample / "red" / case["id"]
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(ARTIFACTS / sample / "green", target)
    kind = case["kind"]
    if kind == "edit-input":
        detail = edit_input(target, sample)
    elif kind == "prebaked":
        detail = prebaked(target, sample)
    elif kind == "blank-figure":
        detail = blank_figure(target, sample)
    elif kind == "rewrite":
        detail = rewrite_analysis(target, sample, case["before"], case["after"])
    elif kind == "int32":
        detail = int32_overflow(target, sample)
    elif kind == "hide-spines":
        detail = hide_spines(target, sample)
    elif kind == "hide-left-spine":
        detail = hide_left_spine(target, sample)
    else:
        raise SystemExit(f"unknown mutation kind {kind!r}")
    (target / "CASE.json").write_text(
        json.dumps({"id": case["id"], "kind": kind, "expect": case["expect"], "detail": detail},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def build_extra_green(sample: str, case: dict) -> Path:
    """A correct picture whose drawing order differs from the reference's."""
    target = ARTIFACTS / sample / "green-extra" / case["id"]
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(ARTIFACTS / sample / "green", target)
    kind = case["kind"]
    if kind == "aux-over-frame":
        detail = aux_over_frame(target, sample)
    else:
        raise SystemExit(f"unknown green variant kind {kind!r}")
    (target / "CASE.json").write_text(
        json.dumps({"id": case["id"], "kind": kind, "expect": [], "detail": detail},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default=None)
    args = parser.parse_args(argv)
    samples = [args.only] if args.only else sorted(CASES)
    for sample in samples:
        workspace = build_green(sample)
        print(f"[green] {sample}: {workspace}")
        for case in CASES[sample]:
            build_red(sample, case)
            print(f"[red]   {sample}/{case['id']} expects {case['expect']}")
        for case in EXTRA_GREEN.get(sample, []):
            build_extra_green(sample, case)
            print(f"[green-extra] {sample}/{case['id']} must stay green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
