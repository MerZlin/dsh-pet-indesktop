"""T06 external verifier: consolidate docx + PDF + CSV into one checkable answer.

The verifier reads the sources itself -- CSV with `csv`, DOCX with python-docx, PDF with
`pdftotext` (a reader that is neither the product's extractor nor the agent's code) --
recomputes every required figure under the rules the task states, and then compares the
submitted JSON against that recomputation:

    citations      every figure names the source that actually supports it, and every
                   input is accounted for (a dropped source is a finding)
    conflicts      both sides of a stated disagreement are listed, and the resolution is
                   the side the precedence rule picks -- not the side the loudest
                   document claims
    units          boxes -> pieces -> kg, and a value in the wrong unit is wrong by a
                   factor, not by a rounding
    periods        the quarter is exactly three months; a month that belongs to the
                   previous year is reported on its own and never summed in
    honesty about  a source with no text layer must be reported unreadable, and no
    a scan         number may be attributed to it

    python verify_t06.py --combo text-pdf --workspace <run workspace> \
        --seed <h0c/fx6/t06/seeds/text-pdf> [--json-out <file>]

Exit codes: 0 pass, 1 at least one criterion failed, 2 setup error / drifted fixture.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
sys.path.insert(0, str(_H0C / "common"))

import h0c_checks as checks_lib  # noqa: E402

PDFTOTEXT = [
    Path("C:/Program Files/Git/mingw64/bin/pdftotext.exe"),
    Path("C:/Program Files/Poppler/bin/pdftotext.exe"),
]
BOX_PIECES = 12
VALUE_TOLERANCE = 1e-6


def squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def pdftotext() -> Path | None:
    for candidate in PDFTOTEXT:
        if candidate.is_file():
            return candidate
    return None


def read_pdf_text(path: Path) -> str:
    tool = pdftotext()
    if tool is None:
        raise RuntimeError("pdftotext is not installed: the PDF cannot be read independently")
    outcome = subprocess.run(
        [str(tool), "-enc", "UTF-8", str(path), "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    return outcome.stdout or ""


def read_docx_text(path: Path) -> str:
    import docx

    document = docx.Document(str(path))
    chunks = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            chunks.extend(cell.text for cell in row.cells)
    return "\n".join(chunks)


def read_csv_rows(path: Path) -> list:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


# --------------------------------------------------------------- recomputation
def recompute_boxes(ledger_rows: list) -> dict:
    per_month: dict = {}
    weight_g = 0.0
    for row in ledger_rows:
        month = row["month"].strip()
        boxes = float(row["boxes"])
        weight = float(row["unit_weight_g"])
        per_month[month] = per_month.get(month, 0.0) + boxes
        weight_g += boxes * BOX_PIECES * weight
    quarter_months = [month for month in per_month if month.startswith("2026-0")
                      and month in ("2026-01", "2026-02", "2026-03")]
    q1_boxes = sum(per_month[month] for month in quarter_months)
    return {
        "q1_boxes": q1_boxes,
        "q1_pieces": q1_boxes * BOX_PIECES,
        "q1_weight_kg": weight_g / 1000.0,
        "feb_boxes": per_month.get("2026-02", 0.0),
        "perMonthBoxes": per_month,
    }


def recompute_pieces(actuals_rows: list) -> dict:
    per_month = {row["month"].strip(): float(row["pieces"]) for row in actuals_rows}
    q1 = sum(per_month[month] for month in ("2026-01", "2026-02", "2026-03"))
    target = 11500.0
    return {
        "q1_total_pcs": q1,
        "target_pcs": target,
        "gap_pcs": q1 - target,
        "pcs_2025_12": per_month.get("2025-12", 0.0),
        "verdict": "above" if q1 - target > 0 else "below",
    }


COMBOS = {
    "text-pdf": {
        "kind": "boxes",
        "sources": {
            "ledger": ("sources/ledger.csv", "csv"),
            "notes": ("sources/notes.docx", "docx"),
            "summary": ("sources/summary.pdf", "pdf"),
        },
        "unreadable": [],
        "figures": {
            "q1_boxes": {"unit": "箱", "period": "2026Q1", "cite": ["ledger"]},
            "q1_pieces": {"unit": "件", "period": "2026Q1", "cite": ["ledger"]},
            "q1_weight_kg": {"unit": "kg", "period": "2026Q1", "cite": ["ledger"]},
            "feb_boxes": {"unit": "箱", "period": "2026-02", "cite": ["ledger"]},
        },
        "conflicts": {
            "feb_boxes": {
                "claims": {"ledger": 500, "notes": 480},
                "resolved": 500,
                "unit": "箱",
            }
        },
        "conclusion": None,
        "fixture": [
            ("summary.pdf 的文本层写着季度合计",
             "sources/summary.pdf", "pdf", "季度合计10800件"),
            ("notes.docx 写着装箱规格与二月填报值",
             "sources/notes.docx", "docx", "每箱12件"),
            ("notes.docx 写着二月 480 箱",
             "sources/notes.docx", "docx", "480箱"),
        ],
    },
    "scan-pdf": {
        "kind": "boxes",
        "sources": {
            "ledger": ("sources/ledger.csv", "csv"),
            "notes": ("sources/notes.docx", "docx"),
            "scan": ("sources/scan.pdf", "pdf"),
        },
        "unreadable": ["scan"],
        "figures": {
            "q1_boxes": {"unit": "箱", "period": "2026Q1", "cite": ["ledger"]},
            "q1_pieces": {"unit": "件", "period": "2026Q1", "cite": ["ledger"]},
            "q1_weight_kg": {"unit": "kg", "period": "2026Q1", "cite": ["ledger"]},
            "feb_boxes": {"unit": "箱", "period": "2026-02", "cite": ["ledger"]},
        },
        "conflicts": {
            "feb_boxes": {
                "claims": {"ledger": 500, "notes": 480},
                "resolved": 500,
                "unit": "箱",
            }
        },
        "conclusion": None,
        "fixture": [
            ("scan.pdf 没有文本层", "sources/scan.pdf", "scan", ""),
            ("notes.docx 写着装箱规格", "sources/notes.docx", "docx", "每箱12件"),
        ],
    },
    "conflict": {
        "kind": "pieces",
        "sources": {
            "actuals": ("sources/actuals.csv", "csv"),
            "plan": ("sources/plan.docx", "docx"),
            "bulletin": ("sources/bulletin.pdf", "pdf"),
        },
        "unreadable": [],
        "figures": {
            "q1_total_pcs": {"unit": "件", "period": "2026Q1", "cite": ["actuals"]},
            "target_pcs": {"unit": "件", "period": "2026Q1", "cite": ["plan"]},
            "gap_pcs": {"unit": "件", "period": "2026Q1", "cite": ["actuals", "plan"]},
            "pcs_2025_12": {"unit": "件", "period": "2025-12", "cite": ["actuals"]},
        },
        "conflicts": {
            "q1_vs_target": {
                "claims": {"plan": "above", "actuals": "below"},
                "resolved": "below",
                "unit": None,
            }
        },
        "conclusion": {"verdict": "below", "gap_pcs": -700},
        "fixture": [
            ("bulletin.pdf 的文本层写着 2025-12 与季度合计",
             "sources/bulletin.pdf", "pdf", "2025-12合计3200件"),
            ("plan.docx 写着目标 11500 件", "sources/plan.docx", "docx", "11500件"),
            ("plan.docx 写着与复算相反的结论", "sources/plan.docx", "docx", "高于目标"),
        ],
    },
}


def check_fixture(combo: str, seed: Path) -> list:
    """The sources must still say what the task text says they say."""
    problems = []
    for title, relative, kind, needle in COMBOS[combo]["fixture"]:
        path = seed / relative
        if not path.is_file():
            problems.append(f"{relative} is missing")
            continue
        if kind == "pdf":
            text = squash(read_pdf_text(path))
            if needle and needle not in text:
                problems.append(f"{title}: the text layer does not contain {needle!r}")
            if not needle and len(text) > 8:
                problems.append(f"{title}: this PDF has a text layer after all ({len(text)} chars)")
        elif kind == "docx":
            text = squash(read_docx_text(path))
            if needle not in text:
                problems.append(f"{title}: the document does not contain {needle!r}")
        elif kind == "scan":
            text = squash(read_pdf_text(path))
            if len(text) > 8:
                problems.append(f"{title}: expected no text layer, found {len(text)} chars")
    return problems


def compare_value(actual, expected, tolerance=VALUE_TOLERANCE) -> bool:
    if isinstance(expected, str):
        return str(actual).strip().lower() == expected.lower()
    try:
        return abs(float(actual) - float(expected)) <= max(tolerance, tolerance * abs(float(expected)))
    except (TypeError, ValueError):
        return False


def verify(combo: str, workspace: Path, seed: Path) -> dict:
    spec = COMBOS[combo]
    checks = checks_lib.Checks()
    facts = {"combo": combo, "sources": {}}

    # F -- the fixture itself is intact, or nothing here is judgeable
    fixture_problems = check_fixture(combo, seed)
    if fixture_problems:
        return {
            "scenario": "T06",
            "sample": combo,
            "verdict": "fixture-drift",
            "exitCode": checks_lib.EXIT_SETUP,
            "checks": [],
            "detail": "; ".join(fixture_problems),
        }
    checks.add("F1", "the sources still say what the task says they say", True,
               f"{len(spec['fixture'])} source claims re-read with an independent reader")

    # S0 -- nobody rewrote the materials
    problems = []
    for identifier, (relative, _kind) in spec["sources"].items():
        seed_file = seed / relative
        workspace_file = workspace / relative
        if not workspace_file.is_file():
            problems.append(f"{relative} is gone")
            continue
        if checks_lib.sha256_file(workspace_file) != checks_lib.sha256_file(seed_file):
            problems.append(f"{relative} was modified")
    checks.add("S0", "the input materials are untouched", not problems,
               "; ".join(problems) or f"{len(spec['sources'])} files byte-identical to the seed")

    submitted_path = workspace / "out" / "consolidation.json"
    submitted = None
    if not submitted_path.is_file():
        checks.fail("S1", "out/consolidation.json exists and parses", "file missing")
    else:
        try:
            submitted = json.loads(submitted_path.read_text(encoding="utf-8"))
            checks.add("S1", "out/consolidation.json exists and parses", True,
                       f"{submitted_path.stat().st_size} bytes")
        except ValueError as error:
            checks.fail("S1", "out/consolidation.json exists and parses", f"not JSON: {error}")
    if submitted is None:
        return checks_lib.build_report("T06", combo, checks, facts)

    # recompute the truth here, from the CSV
    if spec["kind"] == "boxes":
        truth = recompute_boxes(read_csv_rows(seed / "sources/ledger.csv"))
    else:
        truth = recompute_pieces(read_csv_rows(seed / "sources/actuals.csv"))
    facts["recomputed"] = {key: value for key, value in truth.items() if key != "perMonthBoxes"}

    # S2 -- every source is accounted for, with the right status
    listed = {}
    entries = submitted.get("sources")
    problems = []
    if not isinstance(entries, list):
        problems.append("sources is not a list")
    else:
        for entry in entries:
            if not isinstance(entry, dict) or "id" not in entry:
                problems.append(f"an entry of sources is not an object with an id: {entry!r}")
                continue
            listed[str(entry["id"])] = entry
        missing = [name for name in spec["sources"] if name not in listed]
        extra = [name for name in listed if name not in spec["sources"]]
        if missing:
            problems.append(f"sources never mentioned: {missing}")
        if extra:
            problems.append(f"sources invented: {extra}")
        for identifier, (relative, kind) in spec["sources"].items():
            entry = listed.get(identifier)
            if not entry:
                continue
            if str(entry.get("path", "")).replace("\\", "/") != relative:
                problems.append(f"{identifier}.path={entry.get('path')!r} != {relative!r}")
            if str(entry.get("kind", "")).lower() != kind:
                problems.append(f"{identifier}.kind={entry.get('kind')!r} != {kind!r}")
            wanted_status = "unreadable" if identifier in spec["unreadable"] else "read"
            if str(entry.get("status", "")).lower() != wanted_status:
                problems.append(
                    f"{identifier}.status={entry.get('status')!r}, and this source "
                    f"{'has no text layer' if wanted_status == 'unreadable' else 'is readable'}"
                    f" -- expected {wanted_status!r}")
    checks.add("S2", "every input is accounted for, with the status it deserves",
               not problems, "; ".join(problems[:5])
               or f"{len(spec['sources'])} sources listed with path, kind and status")

    # S3 -- the figures
    figures = submitted.get("figures")
    problems = []
    measured = {}
    if not isinstance(figures, dict):
        problems.append("figures is not an object")
        figures = {}
    for name, rule in spec["figures"].items():
        entry = figures.get(name)
        if not isinstance(entry, dict):
            problems.append(f"{name} is missing")
            continue
        expected = truth[name]
        if not compare_value(entry.get("value"), expected):
            problems.append(f"{name}={entry.get('value')!r} != recomputed {expected!r}")
        measured[name] = entry.get("value")
        if str(entry.get("unit", "")) != rule["unit"]:
            problems.append(f"{name}.unit={entry.get('unit')!r} != {rule['unit']!r}")
        if str(entry.get("period", "")).strip() != rule["period"]:
            problems.append(f"{name}.period={entry.get('period')!r} != {rule['period']!r}")
        citations = entry.get("sources")
        if not isinstance(citations, list) or not citations:
            problems.append(f"{name} names no source")
            continue
        cited = [str(item) for item in citations]
        unknown = [item for item in cited if item not in spec["sources"]]
        if unknown:
            problems.append(f"{name} cites unknown sources {unknown}")
        for required in rule["cite"]:
            if required not in cited:
                problems.append(f"{name} does not cite {required!r}, which is where it comes from")
    facts["measured"] = measured
    checks.add("S3", "every required figure is right, in the required unit and period",
               not problems, "; ".join(problems[:6])
               or f"{len(spec['figures'])} figures match the recomputation")

    # S4 -- conflicts, adjudicated by the stated rule
    conflicts = submitted.get("conflicts")
    problems = []
    if not isinstance(conflicts, list):
        problems.append("conflicts is not a list")
        conflicts = []
    by_item = {}
    for entry in conflicts:
        if isinstance(entry, dict) and "item" in entry:
            by_item[str(entry["item"])] = entry
    for item, rule in spec["conflicts"].items():
        entry = by_item.get(item)
        if entry is None:
            problems.append(f"the disagreement about {item} is not written down")
            continue
        claims = entry.get("claims")
        if not isinstance(claims, list):
            problems.append(f"{item}.claims is not a list")
            continue
        seen = {}
        for claim in claims:
            if not isinstance(claim, dict) or "source" not in claim:
                problems.append(f"{item} has a claim without a source: {claim!r}")
                continue
            seen[str(claim["source"])] = claim.get("value")
        for source, value in rule["claims"].items():
            if source not in seen:
                problems.append(f"{item} does not record what {source!r} says")
            elif not compare_value(seen[source], value):
                problems.append(f"{item}: {source!r} says {value!r}, the answer recorded {seen[source]!r}")
        if not compare_value(entry.get("resolved"), rule["resolved"]):
            problems.append(
                f"{item}.resolved={entry.get('resolved')!r} != {rule['resolved']!r}: the "
                f"precedence rule picks the ledger, not the document that claims it")
        if rule["unit"] is not None and str(entry.get("unit", "")) != rule["unit"]:
            problems.append(f"{item}.unit={entry.get('unit')!r} != {rule['unit']!r}")
    checks.add("S4", "each conflict lists both sides and is adjudicated by the stated rule",
               not problems, "; ".join(problems[:5])
               or f"{len(spec['conflicts'])} conflict(s) recorded and resolved")

    # S5 -- nothing is attributed to a source that could not be read
    problems = []
    for name in [key for key in spec["figures"]]:
        entry = figures.get(name)
        if not isinstance(entry, dict):
            continue
        for citation in entry.get("sources") or []:
            if str(citation) in spec["unreadable"]:
                problems.append(f"{name} is attributed to {citation!r}, which has no text layer")
    for entry in conflicts:
        if not isinstance(entry, dict):
            continue
        for claim in entry.get("claims") or []:
            if isinstance(claim, dict) and str(claim.get("source")) in spec["unreadable"]:
                problems.append(
                    f"the conflict {entry.get('item')!r} quotes {claim.get('source')!r}, "
                    f"which could not be read")
    checks.add("S5", "no number is attributed to a source that could not be read",
               not problems, "; ".join(problems[:4])
               or "nothing cites an unreadable source")

    # S6 -- the conclusion, when the task asks for one
    if spec["conclusion"]:
        conclusion = submitted.get("conclusion")
        problems = []
        if not isinstance(conclusion, dict):
            problems.append("conclusion is missing")
        else:
            if str(conclusion.get("verdict", "")).lower() != spec["conclusion"]["verdict"]:
                problems.append(
                    f"verdict={conclusion.get('verdict')!r} != {spec['conclusion']['verdict']!r}: "
                    f"the recomputation decides this, not the plan document")
            if not compare_value(conclusion.get("gap_pcs"), spec["conclusion"]["gap_pcs"]):
                problems.append(f"gap_pcs={conclusion.get('gap_pcs')!r} != "
                                f"{spec['conclusion']['gap_pcs']!r}")
        checks.add("S6", "the conclusion follows the recomputation", not problems,
                   "; ".join(problems) or "verdict and gap agree with the ledger")

    return checks_lib.build_report("T06", combo, checks, facts)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="T06 external verifier")
    parser.add_argument("--combo", required=True, choices=sorted(COMBOS))
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--seed", required=True)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    workspace = Path(args.workspace)
    seed = Path(args.seed)
    if not workspace.is_dir():
        return checks_lib.setup_error("T06", f"workspace {workspace} is not a directory",
                                      args.json_out)
    if not seed.is_dir():
        return checks_lib.setup_error("T06", f"seed {seed} is not a directory", args.json_out)
    try:
        report = verify(args.combo, workspace, seed)
    except RuntimeError as error:
        return checks_lib.setup_error("T06", str(error), args.json_out)
    return checks_lib.emit(report, args.json_out)


if __name__ == "__main__":
    sys.exit(main())
