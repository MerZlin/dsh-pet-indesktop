"""FX3 plumbing: bytes, trees, processes, and a dependency-free PNG codec.

Deliberately self-contained. The spec pins a fingerprint of every verifier source it
grades with; importing another lane's library would make this lane's oracle move
whenever that lane edits its file, and a moved oracle is a run that cannot be
re-judged. Only the *fake endpoint* is borrowed from H0-B (imported, never edited).

Exit code convention shared by both verifiers in this lane:

    0 pass   1 fail   2 usage error   3 environment error (a prerequisite is missing;
    reported, never passed)
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

CRUFT_DIRS = ("__pycache__", ".pytest_cache", ".git", "node_modules")

def _eval_module(name: str):
    """A module of the `eval` package, found by walking up to the directory that owns it.

    The import cannot be a plain `from eval import ...`: this lane ships no package and is
    started from its own directory as often as from the repo root, so a relative import
    would resolve against the caller's cwd. Walking up from *this file* makes the answer
    depend on the tree's shape instead, which is the same walk `eval/lanes/fx1` and
    `eval/lanes/h0b` do -- one rule for "where is `eval/`", not three.
    """
    import importlib

    for base in Path(__file__).resolve().parents:
        if (base / f"{name}.py").is_file() and (base / "lanes").is_dir():
            if str(base.parent) not in sys.path:
                sys.path.insert(0, str(base.parent))
            return importlib.import_module(f"eval.{name}")
    raise ImportError(f"cannot find eval/{name}.py above {__file__}")


def _eval_core():
    """The single judge, found by walking up to the directory that owns `core.py`."""
    return _eval_module("core")


# --------------------------------------------------- which harness binary is this?
# Forwarded, never re-implemented. `eval/harness_identity.py` is the one place that answers
# "which bytes does a run use", so a lane that spelled the path itself -- or hashed the file
# it happened to name -- became a second authority that `PET_HARNESS_BIN` could not move.
def identity_module():
    """`eval.harness_identity` -- the resolver every reader in this lane goes through."""
    return _eval_module("harness_identity")


def spec_check_module():
    """`eval.spec_check` -- the one comparison a `make_specs.py --check` is allowed to run."""
    return _eval_module("spec_check")


def binary_path(declared=None, *, default=None) -> Path:
    """The binary a caller means: what it declared, else the slot, as the entry redirects it."""
    return identity_module().binary_path(declared, default=default)


def identity(declared=None, *, default=None) -> dict:
    """`{harnessBinary, harnessSha256, present}` for that binary, in the shared spelling."""
    return identity_module().identity(declared, default=default)


def pin_source(source) -> Path:
    """The path a spec's pin should be re-read from (the slot follows the entry)."""
    return identity_module().pin_source(source)


def harness_slot() -> Path:
    """The path this lane's specs spell when they mean "the build this tree grades against".

    The slot, not `binary_path()`'s answer: a spec that recorded a redirected path would
    pin one machine's environment, while `pin_source()` already follows the entry for a
    spec that names the slot.
    """
    return identity_module().DEFAULT_BINARY


def matches(declared_digest, actual_digest) -> bool:
    """Do two spellings of the same digest agree? (`b69df70b…` and `sha256:b69df70b…`)"""
    return identity_module().matches(declared_digest, actual_digest)


# ------------------------------------------------------------------------- bytes/files
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digest_of(path: Path) -> str:
    """`sha256:<hex>` — the spelling the harness uses in its own records."""
    return "sha256:" + sha256_file(path)


def is_cruft(relative: str) -> bool:
    return any(part in CRUFT_DIRS for part in Path(relative).parts)


def tree_hashes(root: Path) -> dict:
    out = {}
    root = Path(root)
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            if not is_cruft(relative):
                out[relative] = sha256_file(path)
    return out


def tree_fingerprint(root) -> str:
    """Delegates to `eval.core`: one algorithm, versioned.

    `fx3-tree-0` is the version this lane's pins were written in. A frozen version
    is kept readable on purpose; see `eval/legacy.py` for what each one got wrong.
    """
    return _eval_core().tree_digest(root, version="fx3-tree-0")

def copy_tree(source: Path, dest: Path) -> None:
    source, dest = Path(source), Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(source).as_posix()
        if is_cruft(relative):
            continue
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def write_json(path: Path, payload) -> Path:
    """`eval.core.write_json` -- the tree's one JSON spelling, forwarded (not re-implemented)."""
    return _eval_core().write_json(path, payload)


def read_json(path: Path, default=None):
    path = Path(path)
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return default


def write_text(path: Path, text: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def read_jsonl(path: Path) -> list:
    path = Path(path)
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append({"_unparsed": line[:400]})
    return rows


# --------------------------------------------------------------------------- processes
def run(argv, *, cwd=None, timeout: float = 300.0, env: dict | None = None) -> dict:
    child = dict(os.environ)
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    child.pop("PYTHONPATH", None)
    if env:
        child.update({str(k): str(v) for k, v in env.items()})
    started = time.time()
    try:
        done = subprocess.run([str(item) for item in argv], cwd=str(cwd) if cwd else None,
                              env=child, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        return {"argv": [str(i) for i in argv], "exitCode": None, "timedOut": True,
                "stdout": _text(expired.stdout), "stderr": _text(expired.stderr),
                "durationMs": round((time.time() - started) * 1000, 1)}
    except OSError as error:
        return {"argv": [str(i) for i in argv], "exitCode": None, "timedOut": False,
                "spawnError": str(error), "stdout": "", "stderr": "",
                "durationMs": round((time.time() - started) * 1000, 1)}
    return {"argv": [str(i) for i in argv], "exitCode": done.returncode, "timedOut": False,
            "stdout": done.stdout, "stderr": done.stderr,
            "durationMs": round((time.time() - started) * 1000, 1)}


def _text(value) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")


def python_exe() -> str:
    return os.environ.get("H0C_PYTHON") or sys.executable


def tail(text: str, count: int = 14) -> str:
    lines = str(text or "").strip().splitlines()
    return "\n".join(lines[-count:])


# ------------------------------------------------------------------------- PNG codec
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def encode_png(pixels: list, width: int, height: int) -> bytes:
    """RGB8 PNG, filter 0 on every row — the bytes a reader can re-derive by hand."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend(bytes(pixels[y * width + x]))
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (PNG_SIGNATURE + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def decode_png(data: bytes) -> tuple:
    """`(width, height, [(r,g,b), ...])` for the 8-bit non-interlaced shapes we meet.

    Supports colour types 0/2/6 and all five row filters, because an image that was
    re-encoded on the way (allowed by the T07 contract) may use any of them.
    """
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG: the signature is missing")
    index, width, height, depth, colour, interlace = 8, 0, 0, 8, 2, 0
    idat = bytearray()
    while index < len(data):
        length = struct.unpack(">I", data[index:index + 4])[0]
        kind = data[index + 4:index + 8]
        payload = data[index + 8:index + 8 + length]
        index += 12 + length
        if kind == b"IHDR":
            width, height, depth, colour, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", payload)
        elif kind == b"IDAT":
            idat.extend(payload)
        elif kind == b"IEND":
            break
    if interlace:
        raise ValueError("interlaced PNG is not decoded here")
    if depth != 8 or colour not in (0, 2, 6):
        raise ValueError(f"unsupported PNG (bit depth {depth}, colour type {colour})")
    channels = {0: 1, 2: 3, 6: 4}[colour]
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    out = []
    previous = bytearray(stride)
    at = 0
    for _y in range(height):
        kind = raw[at]
        at += 1
        line = bytearray(raw[at:at + stride])
        at += stride
        if kind == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif kind == 2:
            for i in range(stride):
                line[i] = (line[i] + previous[i]) & 0xFF
        elif kind == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif kind == 4:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up = previous[i]
                upleft = previous[i - channels] if i >= channels else 0
                estimate = left + up - upleft
                pa, pb, pc = abs(estimate - left), abs(estimate - up), abs(estimate - upleft)
                pred = left if (pa <= pb and pa <= pc) else (up if pb <= pc else upleft)
                line[i] = (line[i] + pred) & 0xFF
        elif kind != 0:
            raise ValueError(f"unknown PNG row filter {kind}")
        previous = line
        for x in range(width):
            base = x * channels
            if channels == 1:
                out.append((line[base],) * 3)
            else:
                out.append((line[base], line[base + 1], line[base + 2]))
    return width, height, out


# ---------------------------------------------------------------- the T07 plate layout
#: Two 4x3 fields of squares side by side. The reading a run has to carry out of the picture
#: is `left_count * 10 + right_count`: each count is a small number of filled squares a reader
#: can count, the pair is one of ~140 values so a guess cannot pass for a reading, and no
#: glyph is drawn anywhere. `margin`/`cell`/`gap`/`panel_gap`/`frame` are the only geometry the
#: verifier needs — it measures the pixels itself.
PLATE = {"cols": 4, "rows": 3, "cell": 40, "gap": 10, "margin": 20, "panelGap": 36,
         "frame": 2}


def _panel_width() -> int:
    return PLATE["cols"] * PLATE["cell"] + (PLATE["cols"] - 1) * PLATE["gap"]


def plate_size() -> tuple:
    layout = PLATE
    width = (2 * layout["margin"] + 2 * _panel_width() + layout["panelGap"])
    height = (2 * layout["margin"] + layout["rows"] * layout["cell"]
              + (layout["rows"] - 1) * layout["gap"])
    return width, height


def plate_cell_boxes() -> list:
    """`[(panel, row, col, x0, y0, x1, y1)]` in pixels, top-left origin, x1/y1 exclusive."""
    layout = PLATE
    boxes = []
    for panel in (0, 1):
        left = layout["margin"] + panel * (_panel_width() + layout["panelGap"])
        for row in range(layout["rows"]):
            for col in range(layout["cols"]):
                x0 = left + col * (layout["cell"] + layout["gap"])
                y0 = layout["margin"] + row * (layout["cell"] + layout["gap"])
                boxes.append((panel, row, col, x0, y0, x0 + layout["cell"], y0 + layout["cell"]))
    return boxes


def encode_plate(filled: set) -> bytes:
    """The picture for a set of filled `(panel, row, col)` cells."""
    width, height = plate_size()
    canvas = [(255, 255, 255)] * (width * height)

    def paint(x0: int, y0: int, x1: int, y1: int, colour) -> None:
        for y in range(max(0, y0), min(height, y1)):
            base = y * width
            for x in range(max(0, x0), min(width, x1)):
                canvas[base + x] = colour

    dark, pale, frame = (17, 17, 17), (208, 208, 208), PLATE["frame"]
    paint(0, 0, width, frame, dark)
    paint(0, height - frame, width, height, dark)
    paint(0, 0, frame, height, dark)
    paint(width - frame, 0, width, height, dark)
    for panel, row, col, x0, y0, x1, y1 in plate_cell_boxes():
        if (panel, row, col) in filled:
            paint(x0, y0, x1, y1, dark)
        else:
            paint(x0, y0, x1, y0 + 1, pale)
            paint(x0, y1 - 1, x1, y1, pale)
            paint(x0, y0, x0 + 1, y1, pale)
            paint(x1 - 1, y0, x1, y1, pale)
    return encode_png(canvas, width, height)


def read_plate(pixels: list, width: int, height: int) -> dict:
    """Read `left*10 + right` from the pixels alone, and say how confident that is.

    Every box is classified by the mean luminance of its inner half: a filled square is
    near-black, an empty one near-white with a pale outline, so the two clusters are far
    apart. A box between them makes the reading *uncertain* rather than rounding to a side.
    """
    want_width, want_height = plate_size()
    if (width, height) != (want_width, want_height):
        return {"reading": None, "counts": None, "reason":
                f"the picture is {width}x{height}, the plate is {want_width}x{want_height}"}
    counts = {0: 0, 1: 0}
    filled, uncertain = [], []
    for panel, row, col, x0, y0, x1, y1 in plate_cell_boxes():
        pad = 5
        total = count = 0
        for y in range(y0 + pad, y1 - pad):
            base = y * width
            for x in range(x0 + pad, x1 - pad):
                r, g, b = pixels[base + x]
                total += (r * 299 + g * 587 + b * 114) // 1000
                count += 1
        mean = total / max(1, count)
        if mean < 80:
            filled.append([panel, row, col])
            counts[panel] += 1
        elif mean > 200:
            pass
        else:
            uncertain.append({"cell": [panel, row, col], "meanLuma": round(mean, 1)})
    if uncertain:
        return {"reading": None, "counts": counts, "uncertain": uncertain,
                "reason": "some squares are neither clearly filled nor clearly empty"}
    return {"reading": counts[0] * 10 + counts[1], "counts": counts, "filled": filled,
            "uncertain": []}
