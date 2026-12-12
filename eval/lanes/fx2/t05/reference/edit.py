"""Reference editor for the T05 samples: apply exactly the edits in `edits.py`, nothing else.

An in-place OOXML edit: runs are touched only where the replaced text lives, an inserted
paragraph is a copy of its anchor with the new words, and every other part of the
package keeps its bytes (python-docx only re-serialises the parts it was asked to change).

    python edit.py --sample body --document report.docx
"""
from __future__ import annotations

import argparse
import copy
import sys
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import edits  # noqa: E402


def paragraph_text(paragraph) -> str:
    return "".join(node.text or "" for node in paragraph._p.iter(qn("w:t")))


def all_paragraphs(document) -> list:
    """Body paragraphs and table-cell paragraphs, in document order."""
    found = []
    for paragraph in document.paragraphs:
        found.append(paragraph)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                found.extend(cell.paragraphs)
    return found


def replace_in_paragraph(paragraph, old: str, new: str) -> bool:
    runs = paragraph.runs
    for run in runs:
        if old in run.text:
            run.text = run.text.replace(old, new, 1)
            return True
    # The phrase spans runs: fold the paragraph's text into the first run and rewrite it.
    combined = "".join(run.text for run in runs)
    if old not in combined:
        return False
    runs[0].text = combined.replace(old, new, 1)
    for run in runs[1:]:
        run.text = ""
    return True


def insert_after(paragraph, text: str) -> None:
    clone = copy.deepcopy(paragraph._p)
    paragraph._p.addnext(clone)
    from docx.text.paragraph import Paragraph

    created = Paragraph(clone, paragraph._parent)
    created_paragraph = created.runs
    if not created_paragraph:
        raise RuntimeError("the anchor paragraph has no run to clone")
    created_paragraph[0].text = text
    for run in created_paragraph[1:]:
        run.text = ""


def fill_cell_by_label(document, table_index: int, label: str, text: str) -> bool:
    table = document.tables[table_index]
    for row in table.rows:
        cells = row.cells
        for index in range(len(cells) - 1):
            if cells[index].text.strip() == label and not cells[index + 1].text.strip():
                cells[index + 1].text = text
                return True
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", required=True, choices=sorted(edits.SAMPLES))
    parser.add_argument("--document", default=None)
    args = parser.parse_args(argv)
    spec = edits.SAMPLES[args.sample]
    path = Path(args.document or spec["document"])
    document = Document(str(path))

    done = []
    for edit in spec["replacements"]:
        hits = 0
        for paragraph in all_paragraphs(document):
            if replace_in_paragraph(paragraph, edit["old"], edit["new"]):
                hits += 1
        if hits != 1:
            raise SystemExit(f"{edit['old']!r} matched {hits} paragraphs, expected exactly 1")
        done.append(f"replaced {edit['old']!r} -> {edit['new']!r}")

    for insert in spec["inserts"]:
        anchors = [p for p in document.paragraphs if paragraph_text(p).strip() == insert["after"]]
        if len(anchors) != 1:
            raise SystemExit(f"anchor {insert['after']!r} matched {len(anchors)} paragraphs")
        insert_after(anchors[0], insert["text"])
        done.append(f"inserted {insert['text']!r} after the anchor")

    for fill in spec["cellFills"]:
        if not fill_cell_by_label(document, fill["table"], fill["label"], fill["text"]):
            raise SystemExit(f"no empty cell beside {fill['label']!r} in table {fill['table']}")
        done.append(f"filled the cell beside {fill['label']!r} with {fill['text']!r}")

    document.save(str(path))
    for line in done:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
