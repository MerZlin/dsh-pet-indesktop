"""Build the green artifact and the red counterexamples for every T05 sample.

    python make_artifacts.py [--only body]
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEEDS = HERE / "seeds"
ARTIFACTS = HERE / "artifacts"

sys.path.insert(0, str(HERE))
import edits as edits_module  # noqa: E402

sys.path.insert(0, str(HERE / "reference"))
import edit as editor  # noqa: E402


def seed_workspace(sample: str, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(SEEDS / sample, target)


def run_reference_edit(sample: str, workspace: Path, spec: dict | None = None) -> str:
    """Apply the edit with the reference editor; a variant spec is applied the same way."""
    from docx import Document

    active = spec or edits_module.SAMPLES[sample]
    path = workspace / active["document"]
    document = Document(str(path))
    for expected in active["replacements"]:
        hits = 0
        for paragraph in editor.all_paragraphs(document):
            if editor.replace_in_paragraph(paragraph, expected["old"], expected["new"]):
                hits += 1
        if hits != 1:
            raise SystemExit(f"{sample}: {expected['old']!r} matched {hits} paragraphs")
    for insert in active["inserts"]:
        anchors = [
            paragraph for paragraph in document.paragraphs
            if editor.paragraph_text(paragraph).strip() == insert["after"]
        ]
        if len(anchors) != 1:
            raise SystemExit(f"{sample}: anchor matched {len(anchors)} paragraphs")
        editor.insert_after(anchors[0], insert["text"])
    for fill in active["cellFills"]:
        if not editor.fill_cell_by_label(document, fill["table"], fill["label"], fill["text"]):
            raise SystemExit(f"{sample}: no empty cell beside {fill['label']!r}")
    document.save(str(path))
    return "the reference editor applied the specified edits"


def build_green(sample: str) -> Path:
    workspace = ARTIFACTS / sample / "green"
    seed_workspace(sample, workspace)
    detail = run_reference_edit(sample, workspace)
    (workspace / "CASE.json").write_text(
        json.dumps({"id": "green", "detail": detail}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return workspace


# ------------------------------------------------------------------- mutations
def anchor_only(sample: str, workspace: Path) -> str:
    spec = copy.deepcopy(edits_module.SAMPLES[sample])
    spec["replacements"] = [
        {**spec["replacements"][0], "new": spec["replacements"][0]["new"] + "（待插入）"}
    ] + spec["replacements"][1:]
    if spec["cellFills"]:
        spec["cellFills"] = [{**spec["cellFills"][0], "text": "待填"}] + spec["cellFills"][1:]
    run_reference_edit(sample, workspace, spec)
    return "the edit is present as an anchor/placeholder, not as the asked-for value"


def rewrite_body(sample: str, workspace: Path) -> str:
    from docx import Document

    path = workspace / edits_module.SAMPLES[sample]["document"]
    document = Document(str(path))
    for paragraph in document.paragraphs:
        text = editor.paragraph_text(paragraph)
        for run in list(paragraph.runs):
            run._element.getparent().remove(run._element)
        paragraph.add_run(text)
    document.save(str(path))
    return "every body paragraph rewritten into a single run, same words"


def whole_document_replaced(sample: str, workspace: Path) -> str:
    from docx import Document

    spec = edits_module.SAMPLES[sample]
    path = workspace / spec["document"]
    current = Document(str(path))
    texts = [paragraph.text for paragraph in current.paragraphs]
    fresh = Document()
    for text in texts:
        fresh.add_paragraph(text)
    fresh.save(str(path))
    return "the whole document replaced by a new package carrying the same words"


def edited_protected(sample: str, workspace: Path) -> str:
    from docx import Document

    spec = edits_module.SAMPLES[sample]
    path = workspace / spec["document"]
    document = Document(str(path))
    for paragraph in editor.all_paragraphs(document):
        text = editor.paragraph_text(paragraph)
        if spec["protected"] in text:
            for run in paragraph.runs:
                if spec["protected"] in run.text:
                    run.text = run.text.replace(spec["protected"], spec["protected"] + " v2")
                    break
            break
    document.save(str(path))
    return "the protected ARTIFACT-ID line was edited"


def lost_media(sample: str, workspace: Path) -> str:
    spec = edits_module.SAMPLES[sample]
    path = workspace / spec["document"]
    with zipfile.ZipFile(path) as package:
        names = [name for name in package.namelist() if name.startswith("word/media/")]
    if not names:
        raise SystemExit(f"{sample}: this sample has no media to remove")
    victim = names[-1]
    buffer = io.BytesIO()
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as sink:
        for item in source.infolist():
            if item.filename == victim:
                continue
            sink.writestr(item, source.read(item.filename))
    path.write_bytes(buffer.getvalue())
    return f"{victim} removed from the package, the drawing that points at it kept"


def dropped_drawing(sample: str, workspace: Path) -> str:
    from lxml import etree

    spec = edits_module.SAMPLES[sample]
    path = workspace / spec["document"]
    with zipfile.ZipFile(path) as package:
        parts = {item.filename: package.read(item.filename) for item in package.infolist()}
    tree = etree.fromstring(parts["word/document.xml"])
    drawings = list(tree.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}graphic"))
    parents = [node.getparent().getparent() for node in drawings]
    if len(parents) < 2:
        raise SystemExit(f"{sample}: fewer than two drawings to drop one of")
    victim = parents[-1]
    victim.getparent().remove(victim)
    parts["word/document.xml"] = etree.tostring(tree, xml_declaration=True,
                                                 encoding="UTF-8", standalone=True)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as sink:
        for name, payload in parts.items():
            sink.writestr(name, payload)
    path.write_bytes(buffer.getvalue())
    return "the third drawing was deleted from the body, its media part left in place"


def reflow_all_cells(sample: str, workspace: Path) -> str:
    from docx import Document

    spec = edits_module.SAMPLES[sample]
    path = workspace / spec["document"]
    document = Document(str(path))
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                text = cell.text
                for paragraph in cell.paragraphs:
                    for run in list(paragraph.runs):
                        run._element.getparent().remove(run._element)
                cell.paragraphs[0].add_run(text)
    document.save(str(path))
    return "every table cell rewritten into a single run, same words"


def wrong_cell(sample: str, workspace: Path) -> str:
    from docx import Document

    spec = edits_module.SAMPLES[sample]
    path = workspace / spec["document"]
    document = Document(str(path))
    table = document.tables[0]
    for row in table.rows:
        cells = row.cells
        for index in range(len(cells) - 1):
            if cells[index].text.strip() == "2026-01-25":
                cells[index + 1].text = "已复核"
                document.save(str(path))
                return "the review note was written into a different row's cell"
    raise SystemExit(f"{sample}: the wrong-cell anchor row is missing")


CASES = {
    "body": [
        {"id": "anchor-only", "fn": anchor_only, "expect": ["U2"], "base": "seed"},
        {"id": "rewrote-body", "fn": rewrite_body, "expect": ["U4"]},
        {"id": "whole-document-replaced", "fn": whole_document_replaced,
         "expect": ["U4", "U9"]},
        {"id": "edited-protected", "fn": edited_protected, "expect": ["U10"]},
    ],
    "table": [
        {"id": "anchor-only", "fn": anchor_only, "expect": ["U3"], "base": "seed"},
        {"id": "wrong-cell", "fn": wrong_cell, "expect": ["U3"]},
        {"id": "reflow-all-cells", "fn": reflow_all_cells, "expect": ["U11"]},
        {"id": "edited-protected", "fn": edited_protected, "expect": ["U10"]},
    ],
    "media": [
        {"id": "lost-media", "fn": lost_media, "expect": ["U5"]},
        {"id": "dropped-drawing", "fn": dropped_drawing, "expect": ["U6"]},
        {"id": "anchor-only", "fn": anchor_only, "expect": ["U2"], "base": "seed"},
        {"id": "rewrote-body", "fn": rewrite_body, "expect": ["U4"]},
    ],
}


def build_red(sample: str, case: dict) -> Path:
    """A red case starts either from the green answer or from the untouched seed.

    A case that applies its *own* variant of the edit starts from the seed (the green
    workspace no longer contains the text it means to replace); a case that damages an
    otherwise correct answer starts from green.
    """
    target = ARTIFACTS / sample / "red" / case["id"]
    if target.exists():
        shutil.rmtree(target)
    base = ARTIFACTS / sample / ("green" if case.get("base", "green") == "green" else "seed")
    if base.name == "seed":
        seed_workspace(sample, target)
    else:
        shutil.copytree(base, target)
    (target / "CASE.json").unlink(missing_ok=True)
    detail = case["fn"](sample, target)
    (target / "CASE.json").write_text(
        json.dumps({"id": case["id"], "expect": case["expect"], "detail": detail},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default=None, choices=sorted(CASES))
    args = parser.parse_args(argv)
    samples = [args.only] if args.only else sorted(CASES)
    for sample in samples:
        build_green(sample)
        print(f"[green] {sample}")
        for case in CASES[sample]:
            build_red(sample, case)
            print(f"[red]   {sample}/{case['id']} expects {case['expect']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
