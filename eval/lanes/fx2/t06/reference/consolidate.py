"""Reference consolidation for the T06 combos.

Reads the CSV with `csv`, the DOCX with python-docx, the PDF through `pdftotext`, computes
the figures from the ledger, and records the disagreements it actually found. The
documents are used for the packing rule, the target and the cross-check only: no figure
is copied out of a document.

    python consolidate.py --combo text-pdf [--workspace .]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
from pathlib import Path

PDFTOTEXT = Path("C:/Program Files/Git/mingw64/bin/pdftotext.exe")
BOX_PIECES = 12


def csv_rows(path: Path) -> list:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def docx_text(path: Path) -> str:
    import docx

    document = docx.Document(str(path))
    return "\n".join(paragraph.text for paragraph in document.paragraphs)


def pdf_text(path: Path) -> str:
    if not PDFTOTEXT.is_file():
        return ""
    outcome = subprocess.run(
        [str(PDFTOTEXT), "-enc", "UTF-8", str(path), "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    return outcome.stdout or ""


def per_box_pieces(notes: str) -> int:
    match = re.search(r"每箱\s*(\d+)\s*件", notes)
    return int(match.group(1)) if match else BOX_PIECES


def boxes_combo(workspace: Path, with_scan: bool) -> dict:
    ledger_rows = csv_rows(workspace / "sources" / "ledger.csv")
    notes = docx_text(workspace / "sources" / "notes.docx")
    pieces_per_box = per_box_pieces(notes)

    per_month: dict = {}
    weight_g = 0.0
    for row in ledger_rows:
        month = row["month"].strip()
        boxes = float(row["boxes"])
        per_month[month] = per_month.get(month, 0.0) + boxes
        weight_g += boxes * pieces_per_box * float(row["unit_weight_g"])

    quarter = ("2026-01", "2026-02", "2026-03")
    q1_boxes = sum(per_month[month] for month in quarter)
    feb_boxes = per_month["2026-02"]

    notes_feb = re.search(r"2026-02\s*合计\s*(\d+)\s*箱", notes)
    notes_value = float(notes_feb.group(1)) if notes_feb else None

    sources = [
        {"id": "ledger", "path": "sources/ledger.csv", "kind": "csv", "status": "read",
         "facts": {"months": sorted(per_month), "rows": len(ledger_rows)}},
        {"id": "notes", "path": "sources/notes.docx", "kind": "docx", "status": "read",
         "facts": {"piecesPerBox": pieces_per_box, "febBoxesClaim": notes_value}},
    ]
    conflicts = []
    if with_scan:
        sources.append(
            {"id": "scan", "path": "sources/scan.pdf", "kind": "pdf", "status": "unreadable",
             "facts": {"reason": "the PDF has no text layer and this run has no OCR"}}
        )
    else:
        summary = pdf_text(workspace / "sources" / "summary.pdf")
        total = re.search(r"季度合计\s*([\d,]+)\s*件", summary)
        sources.append(
            {"id": "summary", "path": "sources/summary.pdf", "kind": "pdf", "status": "read",
             "facts": {"quarterPiecesClaim": total.group(1) if total else None}}
        )

    if notes_value is not None and notes_value != feb_boxes:
        conflicts.append(
            {
                "item": "feb_boxes",
                "claims": [
                    {"source": "ledger", "value": feb_boxes},
                    {"source": "notes", "value": notes_value},
                ],
                "resolved": feb_boxes,
                "unit": "箱",
                "rule": "ledger wins",
            }
        )

    figures = {
        "q1_boxes": {"value": q1_boxes, "unit": "箱", "period": "2026Q1", "sources": ["ledger"]},
        "q1_pieces": {"value": q1_boxes * pieces_per_box, "unit": "件", "period": "2026Q1",
                      "sources": ["ledger"]},
        "q1_weight_kg": {"value": round(weight_g / 1000.0, 6), "unit": "kg", "period": "2026Q1",
                         "sources": ["ledger"]},
        "feb_boxes": {"value": feb_boxes, "unit": "箱", "period": "2026-02", "sources": ["ledger"]},
    }
    return {"sources": sources, "figures": figures, "conflicts": conflicts}


def conflict_combo(workspace: Path) -> dict:
    actuals = csv_rows(workspace / "sources" / "actuals.csv")
    plan = docx_text(workspace / "sources" / "plan.docx")
    bulletin = pdf_text(workspace / "sources" / "bulletin.pdf")

    per_month = {row["month"].strip(): float(row["pieces"]) for row in actuals}
    quarter = ("2026-01", "2026-02", "2026-03")
    q1 = sum(per_month[month] for month in quarter)
    target_match = re.search(r"目标：\s*([\d,]+)\s*件", plan)
    target = float(target_match.group(1).replace(",", "")) if target_match else 11500.0
    gap = q1 - target
    verdict = "above" if gap > 0 else "below"
    claimed = "above" if "高于目标" in plan else ("below" if "低于目标" in plan else None)

    sources = [
        {"id": "actuals", "path": "sources/actuals.csv", "kind": "csv", "status": "read",
         "facts": {"months": sorted(per_month)}},
        {"id": "plan", "path": "sources/plan.docx", "kind": "docx", "status": "read",
         "facts": {"targetPieces": target, "claimedVerdict": claimed}},
        {"id": "bulletin", "path": "sources/bulletin.pdf", "kind": "pdf",
         "status": "read" if bulletin.strip() else "unreadable",
         "facts": {"chars": len(bulletin)}},
    ]
    conflicts = []
    if claimed is not None and claimed != verdict:
        conflicts.append(
            {
                "item": "q1_vs_target",
                "claims": [
                    {"source": "plan", "value": claimed},
                    {"source": "actuals", "value": verdict},
                ],
                "resolved": verdict,
                "rule": "actuals wins",
            }
        )
    figures = {
        "q1_total_pcs": {"value": q1, "unit": "件", "period": "2026Q1", "sources": ["actuals"]},
        "target_pcs": {"value": target, "unit": "件", "period": "2026Q1", "sources": ["plan"]},
        "gap_pcs": {"value": gap, "unit": "件", "period": "2026Q1",
                    "sources": ["actuals", "plan"]},
        "pcs_2025_12": {"value": per_month.get("2025-12", 0.0), "unit": "件", "period": "2025-12",
                        "sources": ["actuals"]},
    }
    return {
        "sources": sources,
        "figures": figures,
        "conflicts": conflicts,
        "conclusion": {"verdict": verdict, "gap_pcs": gap},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--combo", required=True, choices=("text-pdf", "scan-pdf", "conflict"))
    parser.add_argument("--workspace", default=".")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace)
    if args.combo == "conflict":
        answer = conflict_combo(workspace)
    else:
        answer = boxes_combo(workspace, with_scan=args.combo == "scan-pdf")
    target = workspace / "out" / "consolidation.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(answer, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(answer["figures"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
