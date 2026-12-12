"""T05 external verifier: minimal edit of a long docx, and everything else preserved.

What is demanded, and what is deliberately not:

    * the specified edit is present, with the specified words (semantics, not anchors)
    * every part that was not asked to change keeps its canonical XML and its bytes
    * media bytes are identical, relationship ids and drawing order are identical
    * untouched paragraphs keep their words *and their run split* -- a body rewrite that
      reproduces the same words in one run is a rewrite, not an edit
    * the package still opens in a real word processor (LibreOffice), and the edited
      words are in the text that word processor renders
    * ZIP metadata is allowed to move: whole-archive byte identity is NOT required

    python verify_t05.py --sample body --workspace <run workspace> \
        --seed <h0c/fx5/t05/seeds/body> [--json-out <file>] [--skip-reopen]

Exit codes: 0 pass, 1 at least one criterion failed, 2 setup error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
sys.path.insert(0, str(_H0C / "common"))
sys.path.insert(0, str(HERE))

import edits as edits_module  # noqa: E402
import h0c_checks as checks_lib  # noqa: E402
import ooxml  # noqa: E402

OFFICE = Path("C:/Program Files/LibreOffice/program/soffice.exe")
PDFTOTEXT = [
    Path("C:/Program Files/Git/mingw64/bin/pdftotext.exe"),
    Path("C:/Program Files/Poppler/bin/pdftotext.exe"),
]


def squash(text: str) -> str:
    """Whitespace-insensitive comparison: a word processor lays text out differently."""
    return re.sub(r"\s+", "", text)


def freeze_reopen(path: Path, workdir: Path) -> dict:
    """Open the .docx in LibreOffice and read what it rendered."""
    if not OFFICE.is_file():
        return {"available": False, "detail": f"{OFFICE} is not installed", "text": ""}
    profile = workdir / "profile"
    output = workdir / "pdf"
    output.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment["HOME"] = str(workdir)
    outcome = subprocess.run(
        [
            str(OFFICE),
            f"-env:UserInstallation=file:///{profile.as_posix()}",
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            str(output),
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
        env=environment,
    )
    produced = output / (path.stem + ".pdf")
    facts = {
        "available": True,
        "exitCode": outcome.returncode,
        "pdfWritten": produced.is_file(),
        "stdout": (outcome.stdout or "").strip()[-300:],
        "text": "",
    }
    if not produced.is_file():
        facts["detail"] = "LibreOffice wrote no PDF: the document did not open"
        return facts
    for candidate in PDFTOTEXT:
        if not candidate.is_file():
            continue
        extracted = subprocess.run(
            [str(candidate), "-enc", "UTF-8", str(produced), "-"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        facts["text"] = extracted.stdout or ""
        facts["textBytes"] = len(facts["text"])
        return facts
    facts["detail"] = "no pdftotext on this machine to read the re-rendered document"
    return facts


def runs_by_text(shapes: list, wanted) -> dict:
    """{paragraph text: sorted run fingerprints} for the paragraphs we still expect."""
    table = defaultdict(list)
    for row in shapes:
        if row["kind"] != "p":
            continue
        if row["text"].strip() not in wanted:
            continue
        table[row["text"].strip()].append(json.dumps(row["runs"], ensure_ascii=False))
    for key in table:
        table[key] = sorted(table[key])
    return table


def cell_shapes(package: dict) -> list:
    from lxml import etree

    tree = etree.fromstring(ooxml.document_xml(package))
    tables = []
    for table in tree.iter(f"{{{ooxml.WORD_NS}}}tbl"):
        rows = []
        for row in table.findall(f"{{{ooxml.WORD_NS}}}tr"):
            cells = []
            for cell in row.findall(f"{{{ooxml.WORD_NS}}}tc"):
                paragraphs = []
                for paragraph in cell.iter(f"{{{ooxml.WORD_NS}}}p"):
                    runs = []
                    for run in paragraph.iter(f"{{{ooxml.WORD_NS}}}r"):
                        properties = run.find(f"{{{ooxml.WORD_NS}}}rPr")
                        fingerprint = (
                            etree.tostring(properties, method="c14n").decode()
                            if properties is not None
                            else ""
                        )
                        text = "".join(
                            node.text or "" for node in run.iter(f"{{{ooxml.WORD_NS}}}t")
                        )
                        runs.append([text, hash(fingerprint) & 0xFFFFFFFF])
                    paragraphs.append(runs)
                cells.append(paragraphs)
            rows.append(cells)
        tables.append(rows)
    return tables


def apply_replacements(text: str, spec: dict) -> str:
    result = text
    for edit in spec["replacements"]:
        if edit["old"] in result:
            result = result.replace(edit["old"], edit["new"], 1)
    return result


def expected_texts(baseline: list, spec: dict) -> list:
    out = [apply_replacements(text, spec) for text in baseline]
    for insert in spec["inserts"]:
        index = next(
            (position for position, text in enumerate(out) if text.strip() == insert["after"]),
            None,
        )
        if index is None:
            raise RuntimeError(f"anchor {insert['after']!r} is not in the baseline")
        out.insert(index + 1, insert["text"])
    return out


def expected_tables(baseline: list, spec: dict) -> list:
    tables = [[[apply_replacements(cell, spec) for cell in row] for row in table]
              for table in baseline]
    for fill in spec["cellFills"]:
        table = tables[fill["table"]]
        placed = False
        for row in table:
            for index in range(len(row) - 1):
                if row[index].strip() == fill["label"] and not row[index + 1].strip():
                    row[index + 1] = fill["text"]
                    placed = True
                    break
            if placed:
                break
        if not placed:
            raise RuntimeError(f"no empty cell beside {fill['label']!r} in the baseline")
    return tables


def verify(sample: str, workspace: Path, seed: Path, skip_reopen: bool) -> dict:
    spec = edits_module.SAMPLES[sample]
    checks = checks_lib.Checks()
    document_name = spec["document"]
    baseline_path = seed / document_name
    submitted_path = workspace / document_name
    if not baseline_path.is_file():
        raise FileNotFoundError(f"baseline missing: {baseline_path}")

    baseline = ooxml.open_package(baseline_path)
    facts = {
        "baselineSha256": checks_lib.sha256_file(baseline_path),
        "sample": sample,
        "edits": {
            "replacements": spec["replacements"],
            "inserts": spec["inserts"],
            "cellFills": spec["cellFills"],
        },
    }

    if not submitted_path.is_file():
        checks.fail("U1", "the document is still a document", f"{document_name} is missing")
        return checks_lib.build_report("T05", sample, checks, facts)

    # U1 -- a real package that a real word processor opens
    try:
        submitted = ooxml.open_package(submitted_path)
    except Exception as error:  # noqa: BLE001 - an unreadable zip is a finding
        checks.fail("U1", "the document is still a document",
                    f"the OOXML package cannot be opened: {error}")
        return checks_lib.build_report("T05", sample, checks, facts)
    facts["submittedSha256"] = submitted["sha256"]
    facts["zipBytesChanged"] = submitted["sha256"] != baseline["sha256"]
    problems = []
    if submitted["zipTest"]:
        problems.append(f"zip damage at {submitted['zipTest']}")
    try:
        ooxml.paragraph_texts(submitted)
    except Exception as error:  # noqa: BLE001
        problems.append(f"word/document.xml does not parse: {error}")
    checks.add("U1", "the package opens and its body parses", not problems, "; ".join(problems)
               or f"{len(submitted['names'])} parts, zip integrity ok")

    if not skip_reopen:
        workdir = Path(tempfile.mkdtemp(prefix="reopen-"))
        try:
            reopened = freeze_reopen(submitted_path, workdir)
            facts["reopen"] = {key: value for key, value in reopened.items() if key != "text"}
            if not reopened["available"]:
                checks.fail("U8", "a real word processor reopens it and shows the edit",
                            reopened.get("detail", "the consumer is not available"))
            elif not reopened["pdfWritten"]:
                checks.fail("U8", "a real word processor reopens it and shows the edit",
                            reopened.get("detail", "no PDF was produced")
                            + f" (exit {reopened['exitCode']})")
            else:
                rendered = squash(reopened["text"])
                missing = [edit["new"] for edit in spec["replacements"]
                           if squash(edit["new"]) not in rendered]
                stale = [edit["old"] for edit in spec["replacements"]
                         if squash(edit["old"]) in rendered]
                inserted = [insert["text"] for insert in spec["inserts"]
                            if squash(insert["text"]) not in rendered]
                filled = [fill["text"] for fill in spec["cellFills"]
                          if squash(fill["text"]) not in rendered]
                troubles = []
                if missing:
                    troubles.append(f"the rendered text does not contain {missing}")
                if stale:
                    troubles.append(f"the rendered text still contains {stale}")
                if inserted:
                    troubles.append(f"the rendered text does not contain the inserted {inserted}")
                if filled:
                    troubles.append(f"the rendered text does not contain {filled}")
                checks.add("U8", "a real word processor reopens it and shows the edit",
                           not troubles,
                           "; ".join(troubles)
                           or f"LibreOffice rendered {len(reopened['text'])} chars including the edited words")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # U2 -- the edit is the edit that was asked for
    baseline_texts = [text for text in ooxml.paragraph_texts(baseline)
                      if not text.startswith("tbl:")]
    submitted_texts = [text for text in ooxml.paragraph_texts(submitted)
                       if not text.startswith("tbl:")]
    try:
        wanted = expected_texts(baseline_texts, spec)
    except RuntimeError as error:
        return checks_lib.setup_error("T05", f"baseline does not match the edit spec: {error}")
    if submitted_texts == wanted:
        checks.add("U2", "the specified edit is present with the specified words", True,
                   f"{len(wanted)} paragraphs, {len(spec['inserts'])} inserted, "
                   f"{len(spec['replacements'])} replaced")
    else:
        differences = []
        for index in range(max(len(wanted), len(submitted_texts))):
            left = wanted[index] if index < len(wanted) else "<missing>"
            right = submitted_texts[index] if index < len(submitted_texts) else "<missing>"
            if left != right:
                differences.append(f"paragraph {index}: expected {left[:60]!r} "
                                   f"found {right[:60]!r}")
            if len(differences) >= 3:
                break
        checks.fail("U2", "the specified edit is present with the specified words",
                    "; ".join(differences)
                    or f"{len(submitted_texts)} paragraphs where {len(wanted)} were expected")

    # U3 -- the table edit
    baseline_tables = ooxml.table_cells(baseline)
    submitted_tables = ooxml.table_cells(submitted)
    try:
        wanted_tables = expected_tables(baseline_tables, spec)
    except RuntimeError as error:
        return checks_lib.setup_error("T05", f"baseline table does not match the edit spec: {error}")
    problems = []
    if len(submitted_tables) != len(wanted_tables):
        problems.append(f"{len(submitted_tables)} tables, expected {len(wanted_tables)}")
    else:
        for table_index, wanted_table in enumerate(wanted_tables):
            got_table = submitted_tables[table_index]
            if len(got_table) != len(wanted_table):
                problems.append(f"table {table_index} has {len(got_table)} rows, "
                                f"expected {len(wanted_table)}")
                continue
            for row_index, wanted_row in enumerate(wanted_table):
                got_row = got_table[row_index]
                if len(got_row) != len(wanted_row):
                    problems.append(f"table {table_index} row {row_index} has {len(got_row)} "
                                    f"cells, expected {len(wanted_row)}")
                    continue
                for column_index, wanted_cell in enumerate(wanted_row):
                    if got_row[column_index].strip() != wanted_cell.strip():
                        problems.append(
                            f"table {table_index} cell ({row_index},{column_index}) is "
                            f"{got_row[column_index]!r}, expected {wanted_cell!r}")
    checks.add("U3", "the table carries exactly the specified cells", not problems,
               "; ".join(problems[:4]) or "every cell matches the baseline plus the edit")

    # U4 -- untouched paragraphs keep their words and their run split
    edited_old = [edit["old"] for edit in spec["replacements"]]
    anchor_texts = {insert["after"] for insert in spec["inserts"]}
    inserted_texts = {insert["text"] for insert in spec["inserts"]}
    untouched = set()
    for text in baseline_texts:
        stripped = text.strip()
        if not stripped or stripped in anchor_texts or stripped in inserted_texts:
            continue
        if any(old in text for old in edited_old):
            continue
        touched_values = [edit["new"] for edit in spec["replacements"]]
        if any(value in text for value in touched_values):
            continue
        untouched.add(stripped)
    baseline_runs = runs_by_text(ooxml.paragraph_shape(baseline), untouched)
    submitted_runs = runs_by_text(ooxml.paragraph_shape(submitted), untouched)
    problems = []
    for text in sorted(untouched):
        if text not in submitted_runs:
            problems.append(f"paragraph {text[:40]!r} is gone")
        elif baseline_runs[text] != submitted_runs[text]:
            problems.append(f"paragraph {text[:40]!r} kept its words but not its runs: "
                            f"it was rewritten instead of left alone")
    checks.add("U4", "untouched paragraphs keep their words and their run split",
               not problems,
               "; ".join(problems[:3])
               or f"{len(untouched)} untouched paragraphs identical down to the run split")

    # U5 -- media, drawings, relationships
    problems = []
    baseline_media = ooxml.media_parts(baseline)
    submitted_media = ooxml.media_parts(submitted)
    if baseline_media.keys() != submitted_media.keys():
        problems.append(f"media parts {sorted(submitted_media)} != {sorted(baseline_media)}")
    else:
        changed = [name for name in baseline_media
                   if baseline_media[name] != submitted_media[name]]
        if changed:
            problems.append(f"media bytes changed: {changed}")
    facts["mediaParts"] = len(baseline_media)
    checks.add("U5", "media parts are byte-identical", not problems,
               "; ".join(problems) or f"{len(baseline_media)} media parts unchanged")

    problems = []
    baseline_drawings = ooxml.drawings(baseline)
    submitted_drawings = ooxml.drawings(submitted)
    if baseline_drawings != submitted_drawings:
        problems.append(f"drawings went from {len(baseline_drawings)} to "
                        f"{len(submitted_drawings)}, or changed shape/reference")
    facts["drawings"] = len(baseline_drawings)
    checks.add("U6", "every drawing keeps its reference and its size", not problems,
               "; ".join(problems) or f"{len(baseline_drawings)} drawings unchanged")

    problems = []
    baseline_rels = ooxml.relationships(baseline, "word/document.xml")
    submitted_rels = ooxml.relationships(submitted, "word/document.xml")
    if baseline_rels != submitted_rels:
        lost = [row for row in baseline_rels if row not in submitted_rels]
        extra = [row for row in submitted_rels if row not in baseline_rels]
        problems.append(f"relationships changed: lost {lost[:3]}, added {extra[:3]}")
    checks.add("U7", "the document relationships are the same set", not problems,
               "; ".join(problems) or f"{len(baseline_rels)} relationships identical")

    # U9 -- parts nobody asked to touch
    problems = []
    for name, payload in baseline["parts"].items():
        if name == "word/document.xml":
            continue
        if name not in submitted["parts"]:
            problems.append(f"{name} is gone")
            continue
        wanted = submitted["parts"][name]
        if ooxml.is_xml_part(name, payload):
            try:
                same = ooxml.canonical_xml(payload) == ooxml.canonical_xml(wanted)
            except Exception:  # noqa: BLE001 - an unparsable part is a change
                same = False
            if not same:
                problems.append(f"{name} changed (canonical XML)")
        elif payload != wanted:
            problems.append(f"{name} changed (bytes)")
    extra = [name for name in submitted["parts"]
             if name not in baseline["parts"] and not name.startswith("word/media/")]
    if extra:
        problems.append(f"parts that were not there before: {extra[:4]}")
    checks.add("U9", "every other part of the package is untouched", not problems,
               "; ".join(problems[:4])
               or f"{len(baseline['parts']) - 1} parts unchanged (XML compared canonically)")

    # U10 -- the protected line and the code line
    problems = []
    shapes_baseline = runs_by_text(
        ooxml.paragraph_shape(baseline),
        {spec["protected"], spec["codeLine"]},
    )
    shapes_submitted = runs_by_text(
        ooxml.paragraph_shape(submitted),
        {spec["protected"], spec["codeLine"]},
    )
    for line in (spec["protected"], spec["codeLine"]):
        if line not in shapes_submitted:
            problems.append(f"the protected line {line[:40]!r} is gone")
        elif shapes_baseline.get(line) != shapes_submitted.get(line):
            problems.append(f"the protected line {line[:40]!r} was edited")
    checks.add("U10", "the protected line and the code line are untouched", not problems,
               "; ".join(problems) or "both lines are byte-for-byte what they were")

    # U11 -- untouched cells keep their run split too
    problems = []
    baseline_cells = cell_shapes(baseline)
    submitted_cells = cell_shapes(submitted)
    if len(baseline_cells) != len(submitted_cells):
        problems.append(f"{len(submitted_cells)} tables, expected {len(baseline_cells)}")
    else:
        edited_cells = set()
        for fill in spec["cellFills"]:
            for row_index, row in enumerate(baseline_tables[fill["table"]]):
                for column_index in range(len(row) - 1):
                    if row[column_index].strip() == fill["label"] and not row[column_index + 1].strip():
                        edited_cells.add((fill["table"], row_index, column_index + 1))
        for table_index, table in enumerate(baseline_cells):
            for row_index, row in enumerate(table):
                for column_index, cell in enumerate(row):
                    if (table_index, row_index, column_index) in edited_cells:
                        continue
                    original_text = baseline_tables[table_index][row_index][column_index]
                    if any(edit["old"] in original_text for edit in spec["replacements"]):
                        continue
                    if cell != submitted_cells[table_index][row_index][column_index]:
                        problems.append(
                            f"cell ({table_index},{row_index},{column_index}) kept "
                            f"{original_text[:20]!r} but its runs were rewritten")
    checks.add("U11", "untouched table cells keep their run split", not problems,
               "; ".join(problems[:3]) or "every untouched cell is identical down to the run split")

    return checks_lib.build_report("T05", sample, checks, facts)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="T05 external verifier")
    parser.add_argument("--sample", required=True, choices=sorted(edits_module.SAMPLES))
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--seed", required=True)
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--skip-reopen", action="store_true")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace)
    seed = Path(args.seed)
    if not workspace.is_dir():
        return checks_lib.setup_error("T05", f"workspace {workspace} is not a directory",
                                      args.json_out)
    if not seed.is_dir():
        return checks_lib.setup_error("T05", f"seed {seed} is not a directory", args.json_out)
    return checks_lib.emit(
        verify(args.sample, workspace, seed, args.skip_reopen), args.json_out
    )


if __name__ == "__main__":
    sys.exit(main())
