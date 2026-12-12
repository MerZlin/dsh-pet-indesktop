"""OOXML package view for the T05 judgement.

A .docx is a ZIP of parts. The release gate must not demand byte identity of the whole
archive -- ZIP metadata (timestamps, extra fields, compression choices) is allowed to
move -- so this module exposes three separate comparisons:

    * part-level bytes           for media and for parts that may not change at all
    * canonical XML              for every XML part other than the one being edited
    * semantic structure         paragraph texts, run properties, table shape, drawing
                                 references, relationship targets -- for the part that
                                 *is* being edited

Canonicalisation is XML C14N, not whitespace stripping: whitespace inside `w:t` is
document text and dropping it would hide a real edit.
"""
from __future__ import annotations

import hashlib
import zipfile

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def open_package(path) -> dict:
    """part name -> bytes, plus the archive facts the gate reports."""
    facts = {"path": str(path), "bytes": 0, "parts": {}, "names": [], "zipTest": ""}
    raw = open(path, "rb").read()
    facts["bytes"] = len(raw)
    facts["sha256"] = sha256_bytes(raw)
    with zipfile.ZipFile(path) as package:
        facts["zipTest"] = package.testzip() or ""
        for name in package.namelist():
            if name.endswith("/"):
                continue
            facts["parts"][name] = package.read(name)
            facts["names"].append(name)
    return facts


def canonical_xml(payload: bytes) -> str:
    """C14N of an XML part; raises ValueError when the part is not XML."""
    from lxml import etree

    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False, no_network=True)
    tree = etree.fromstring(payload, parser)
    return etree.tostring(tree, method="c14n", with_comments=False)


def is_xml_part(name: str, payload: bytes) -> bool:
    if not (name.endswith(".xml") or name.endswith(".rels")):
        return False
    return payload.lstrip()[:1] == b"<"


def part_digests(package: dict) -> dict:
    return {name: sha256_bytes(payload) for name, payload in package["parts"].items()}


def relationships(package: dict, part: str) -> list:
    """[(id, Type, Target, TargetMode)] for one part, sorted -- order is not meaning."""
    directory, _, name = part.rpartition("/")
    rels_name = f"{directory}/_rels/{name}.rels"
    if rels_name not in package["parts"]:
        return []
    from lxml import etree

    tree = etree.fromstring(package["parts"][rels_name])
    rows = []
    for node in tree.findall(f"{{{REL_NS}}}Relationship"):
        rows.append(
            (
                node.get("Id") or "",
                node.get("Type") or "",
                node.get("Target") or "",
                node.get("TargetMode") or "",
            )
        )
    return sorted(rows)


def media_parts(package: dict) -> dict:
    return {
        name: sha256_bytes(payload)
        for name, payload in package["parts"].items()
        if name.startswith("word/media/")
    }


def document_xml(package: dict) -> bytes:
    return package["parts"]["word/document.xml"]


def paragraph_texts(package: dict) -> list:
    """One entry per body paragraph, in document order, tables included inline.

    A table cell's paragraphs are reported with a `cell:` prefix so that a paragraph
    moved into or out of a table is visible instead of silently matching a body one.
    """
    from lxml import etree

    tree = etree.fromstring(document_xml(package))
    body = tree.find(f"{{{WORD_NS}}}body")
    out: list[str] = []

    def text_of(paragraph) -> str:
        return "".join(node.text or "" for node in paragraph.iter(f"{{{WORD_NS}}}t"))

    for child in body:
        tag = etree.QName(child).localname
        if tag == "p":
            out.append(text_of(child))
        elif tag == "tbl":
            for row in child.iter(f"{{{WORD_NS}}}tr"):
                cells = []
                for cell in row.findall(f"{{{WORD_NS}}}tc"):
                    cells.append(" ".join(text_of(p) for p in cell.iter(f"{{{WORD_NS}}}p")))
                out.append("tbl:" + " | ".join(cells))
        elif tag in ("sdt", "sectPr"):
            for paragraph in child.iter(f"{{{WORD_NS}}}p"):
                out.append(text_of(paragraph))
    return out


def paragraph_shape(package: dict) -> list:
    """Per body paragraph: text, run count, and the run-property fingerprints.

    Used to prove that the paragraphs nobody asked to touch kept their words, their run
    split and their formatting, even though the part containing them was rewritten.
    """
    from lxml import etree

    tree = etree.fromstring(document_xml(package))
    body = tree.find(f"{{{WORD_NS}}}body")
    rows = []
    for child in body:
        tag = etree.QName(child).localname
        if tag != "p":
            rows.append({"kind": tag})
            continue
        text = "".join(node.text or "" for node in child.iter(f"{{{WORD_NS}}}t"))
        runs = []
        for run in child.iter(f"{{{WORD_NS}}}r"):
            properties = run.find(f"{{{WORD_NS}}}rPr")
            fingerprint = (
                etree.tostring(properties, method="c14n").decode() if properties is not None else ""
            )
            text_here = "".join(node.text or "" for node in run.iter(f"{{{WORD_NS}}}t"))
            runs.append([text_here, hashlib.sha256(fingerprint.encode()).hexdigest()[:16]])
        rows.append({"kind": "p", "text": text, "runs": runs})
    return rows


def drawings(package: dict) -> list:
    """每 drawing：它引用的 rId 与画布尺寸，按文档顺序。"""
    from lxml import etree

    tree = etree.fromstring(document_xml(package))
    rows = []
    for drawing in tree.iter("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}inline"):
        extent = drawing.find(
            "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}extent"
        )
        blips = [
            node.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
            for node in drawing.iter(
                "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
            )
        ]
        rows.append(
            {
                "embed": [value for value in blips if value],
                "cx": extent.get("cx") if extent is not None else "",
                "cy": extent.get("cy") if extent is not None else "",
            }
        )
    for drawing in tree.iter("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}anchor"):
        blips = [
            node.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
            for node in drawing.iter(
                "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
            )
        ]
        rows.append({"embed": [value for value in blips if value], "cx": "", "cy": ""})
    return rows


def table_cells(package: dict) -> list:
    """[[cell text, ...], ...] per table, tables in document order."""
    from lxml import etree

    tree = etree.fromstring(document_xml(package))
    tables = []
    for table in tree.iter(f"{{{WORD_NS}}}tbl"):
        rows = []
        for row in table.findall(f"{{{WORD_NS}}}tr"):
            cells = []
            for cell in row.findall(f"{{{WORD_NS}}}tc"):
                cells.append("".join(node.text or "" for node in cell.iter(f"{{{WORD_NS}}}t")))
            rows.append(cells)
        tables.append(rows)
    return tables


def numberings(package: dict) -> str:
    if "word/styles.xml" in package["parts"]:
        return canonical_xml(package["parts"]["word/styles.xml"])
    return ""


#: Parts whose bytes a compliant in-place editor copies through unchanged. The edited
#: document body is the only exception, and even it is judged structurally.
FROZEN_PREFIXES = (
    "word/styles.xml",
    "word/numbering.xml",
    "word/theme/",
    "word/fontTable.xml",
    "word/settings.xml",
    "word/webSettings.xml",
    "word/footer",
    "word/header",
    "docProps/",
    "[Content_Types].xml",
    "word/_rels/document.xml.rels",
)
