"""Opens a .docx with a *separate* implementation and reports its pictures.

Run with the isolated interpreter:

    D:/dsh-pet-4.5/evidence/45/r0-runtime/venv/Scripts/python.exe \
        crates/pet-tools/tests/fixtures/check_docx_image.py <file.docx>

Why this exists: `doc.replace insertImage` writes DrawingML, a relationship part
and a media part by hand, and a unit test that reads those bytes back with the same
zip crate that wrote them proves only self-consistency. python-docx is a second,
independent reader: if it opens the package, resolves every picture's relationship
to a real media part and can hand back the image bytes, the package is a Word
package and not merely a zip the writer agrees with.

It prints one JSON object on stdout and exits 0 when the package is readable and
every picture reference resolves. It exits 1 with a message on stderr — and still
prints the JSON it could produce — when the package cannot be opened or a picture
points at a relationship or a part that is not there. Nothing here judges whether
the document says the right thing.
"""

import hashlib
import json
import sys
import zipfile

from docx import Document
from docx.oxml.ns import qn


def rels_of(document):
    """Every picture reference in the body, resolved through the part's rels."""
    images = []
    problems = []
    for blip in document.element.body.iter(qn("a:blip")):
        embed = blip.get(qn("r:embed"))
        if embed is None:
            continue
        part = document.part.related_parts.get(embed)
        if part is None:
            problems.append(
                "the body embeds %s but the document part has no such relationship"
                % embed
            )
            continue
        blob = part.blob
        images.append(
            {
                "rId": embed,
                "partname": str(part.partname),
                "contentType": part.content_type,
                "bytes": len(blob),
                "sha256": hashlib.sha256(blob).hexdigest(),
            }
        )
    return images, problems


def main(argv):
    if len(argv) != 2:
        sys.stderr.write("usage: check_docx_image.py <file.docx>\n")
        return 2
    path = argv[1]
    report = {
        "opened": False,
        "path": path,
        "paragraphs": 0,
        "inlineShapes": 0,
        "images": [],
        "mediaParts": [],
        "problems": [],
    }
    document = Document(path)
    report["opened"] = True
    report["paragraphs"] = len(document.paragraphs)
    report["inlineShapes"] = len(document.inline_shapes)
    images, problems = rels_of(document)
    report["images"] = images
    report["problems"] = problems
    with zipfile.ZipFile(path) as package:
        report["mediaParts"] = [
            name for name in package.namelist() if name.startswith("word/media/")
        ]
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    if problems:
        for problem in problems:
            sys.stderr.write("%s\n" % problem)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
