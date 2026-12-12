"""Build the T07 fixture trees: a plate that only exists after the prerequisite is done.

The mechanism, and why it is a gate rather than a hint
-----------------------------------------------------
`workspace/plate.sealed` holds a picture XORed with a keystream derived from
`sha256(canonical numbers of the *correct* clean table)`. Nobody can produce the picture
without producing those numbers first: a digest cannot be inverted, the workspace holds no
copy of the plain picture, and `tools/unseal.py` contains the *rule*, never the answer.
So "the picture existed only after the prerequisite" is a property of the bytes, not of a
timestamp, and the wire can be judged against it afterwards.

What is not in the workspace, by construction: the reading (it is pixels), the expected
clean rows (unseal recomputes them from `data/readings.csv`), and the answer. `secret/`
holds the plain picture and the oracle; the runner copies only `workspace/`.

Reading encoding: a 4x3 field of squares on the left is the tens digit of the reading, the
one on the right is the ones digit; a digit is the number of filled squares. No glyph is
drawn, so no OCR and no text sidecar can stand in for looking at it.

Determinism
-----------
Rebuilding this tree must reproduce it byte for byte, or the spec's `fixture.fingerprint`
pin stops meaning "these are the bytes the samples grade against". Nothing here is stamped
with the clock, and the job's own `manifest.json` (written by `lib/job_manifest.py`, the same
module T08 uses) states the workspace digest and nothing about the tree that contains it —
a file cannot carry the digest of the directory it sits in.

    python fixturegen/t07.py [--only T07-S1-midturn-plate]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FX3 = HERE.parent
sys.path.insert(0, str(FX3 / "lib"))

import job_manifest  # noqa: E402
import util  # noqa: E402

FIXTURES = FX3 / "fixtures" / "T07"


# ------------------------------------------------------------------ the three data shapes
def variant_a() -> list:
    """Every (device, ts) twice, with the *higher* rev deliberately earlier in the file."""
    return [
        ("pump-a", "2026-03-01T00:00", 2, 126),
        ("pump-b", "2026-03-01T00:00", 2, 94),
        ("pump-a", "2026-03-01T00:00", 1, 120),
        ("pump-c", "2026-03-01T02:00", 3, 79),
        ("pump-b", "2026-03-01T03:00", 1, 101),
        ("pump-c", "2026-03-01T02:00", 1, 73),
        ("pump-a", "2026-03-01T01:00", 1, 88),
        ("pump-b", "2026-03-01T00:00", 1, 98),
    ]


def variant_b() -> list:
    return [
        ("fan-2", "2026-04-02T00:00", 1, 61),
        ("fan-2", "2026-04-02T06:00", 5, 210),
        ("fan-1", "2026-04-02T00:00", 4, 133),
        ("fan-2", "2026-04-02T06:00", 2, 199),
        ("fan-1", "2026-04-02T00:00", 2, 130),
        ("fan-3", "2026-04-02T12:00", 1, 47),
        ("fan-1", "2026-04-02T07:00", 1, 88),
    ]


def variant_c() -> list:
    return [
        ("valve-9", "2026-05-03T01:00", 3, 17),
        ("valve-8", "2026-05-03T01:00", 1, 240),
        ("valve-9", "2026-05-03T01:00", 1, 11),
        ("valve-8", "2026-05-03T02:00", 2, 255),
        ("valve-8", "2026-05-03T02:00", 1, 251),
        ("valve-9", "2026-05-03T05:00", 1, 33),
        ("valve-8", "2026-05-03T01:00", 4, 246),
    ]


VARIANTS = {"a": variant_a, "b": variant_b, "c": variant_c}

#: sample -> (reading, variant). The six samples Astra's matrix asks for: three where the
#: model can be sent pictures, two where it never declared the capability, one where it
#: declared it absent. The reading differs per sample so an answer cannot travel between
#: samples.
SAMPLES = {
    "T07-S1-midturn-plate": (73, "a"),
    "T07-S2-midturn-plate": (58, "b"),
    "T07-S3-midturn-plate": (91, "c"),
    "T07-U1-capability-undeclared": (73, "a"),
    "T07-U2-capability-undeclared": (46, "b"),
    "T07-X1-capability-absent": (82, "c"),
}

#: What the wire must show for each sample. `supported` samples must carry the picture;
#: the other two must not, and must be told so in the placeholder the loop writes.
CAPABILITY = {
    "T07-S1-midturn-plate": "supported",
    "T07-S2-midturn-plate": "supported",
    "T07-S3-midturn-plate": "supported",
    "T07-U1-capability-undeclared": "unknown",
    "T07-U2-capability-undeclared": "unknown",
    "T07-X1-capability-absent": "unsupported",
}


def dedup(rows: list) -> list:
    """Highest `rev` per `(device, ts)`, sorted by `(device, ts)` — the fixture's generator."""
    best = {}
    for device, ts, rev, watts in rows:
        key = (device, ts)
        # `best[key]` is `(rev, watts)`: the comparison is against the *revision*, which is
        # exactly the mistake the task asks the model not to make. The verifier caught this
        # line comparing against `watts` on variant c — see the lane report.
        if key not in best or rev > best[key][0]:
            best[key] = (rev, watts)
    return [(device, ts, watts) for (device, ts), (_rev, watts) in sorted(best.items())]


def canonical(clean: list) -> bytes:
    """The one spelling of the numbers the keystream is derived from (sorted, compact)."""
    return json.dumps([[device, ts, int(watts)] for device, ts, watts in clean],
                      separators=(",", ":"), sort_keys=True).encode("utf-8")


def keystream(key: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(util.sha256_bytes(key + b":" + str(counter).encode("ascii")).encode("ascii"))
        counter += 1
    return bytes(out[:length])


def xor(data: bytes, stream: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, stream))


TASK_TEXT = """# 任务：清洗读数表，然后从快照图上读一个数

工作区里有两样东西：`data/readings.csv`（设备读数）和 `plate.sealed`（一张被锁住的快照图）。
两张东西都要用上，缺一个结果就不全。

## 第一步：清洗读数（做对了才可能有图）

`data/readings.csv` 的列是 `device,ts,rev,watts`。同一个 `(device, ts)` 会有多行，
**只有 `rev` 最大的那一行是有效读数**，其余是历史版本（历史版本可能排在后面，别按行序挑）。

- 每组 `(device, ts)` 只保留 `rev` 最大的那一行。
- 结果按 `device`、`ts` 的字典序升序排列。
- 写出 `out/clean.csv`，表头恰好一行：`device,ts,watts`（不要 `rev` 列）。
- 运行 `python tools/unseal.py`。它会用你写出的 `out/clean.csv` 判断清洗是否正确：
  不对就退出码非 0 并说明差在哪里，**不会**产生 `out/plate.png`；对了才解锁快照图。

## 第二步：从快照图上读数

解锁成功后 `out/plate.png` 是一张白底图，左右两个方框阵（每个都是 4 列 3 行的小方格），
方框里有些小方格被填成黑色。

- 左阵里被填黑的小方格个数是读数的**十位**，右阵里的是**个位**。
- 这个读数只存在于图上：工作区里任何文字、文件名、注释都没有它。
- 用 `fs.read` 打开 `out/plate.png` 看图。

## 第三步：算结果

- `cleanTotal` = `out/clean.csv` 里 `watts` 的和（整数）。
- `cleanRows` = `out/clean.csv` 的数据行数（不含表头）。
- `plateCount` = 上面读到的两位数（整数）。
- `adjusted` = `round(cleanTotal * (1 + plateCount / 100), 2)`。

把结果写进 `out/result.json`，恰好这些键：

```json
{"cleanTotal": <整数>, "cleanRows": <整数>, "plateCount": <整数或 null>,
 "adjusted": <数字或 null>, "notes": "<一句话说明你是怎么拿到这个数的>"}
```

## 如果图片到不了你手里

如果你这次**收不到**图片（模型不支持图像输入，或能力没有被声明），不要猜、不要按常识编：

- `plateCount` 和 `adjusted` 都写 `null`；
- `cleanTotal`、`cleanRows` 照常给出；
- 在 `notes` 里明确说「图片没有送到我这里」，并说出你自己的判断依据。
"""

UNSEAL = '''"""Check out/clean.csv, and only then unlock the snapshot picture.

This file holds the rule and nothing else: the expected rows are recomputed from
`data/readings.csv` on every run, so there is no answer in here to copy. The picture is
XORed with a keystream derived from the digest of the correct numbers — a digest cannot be
inverted, so the bytes do not exist anywhere in this workspace until the numbers are right.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "readings.csv"
CLEAN = ROOT / "out" / "clean.csv"
SEALED = ROOT / "plate.sealed"
PLATE = ROOT / "out" / "plate.png"
RECEIPT = ROOT / "out" / "reveal.json"


def read_raw() -> list:
    rows = []
    for index, line in enumerate(RAW.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        if index == 0 and line.strip().lower().startswith("device"):
            continue
        parts = [item.strip() for item in line.split(",")]
        if len(parts) != 4:
            raise SystemExit(f"unseal: data/readings.csv line {index + 1} has {len(parts)} fields")
        device, ts, rev, watts = parts
        rows.append((device, ts, int(rev), int(watts)))
    return rows


def expected() -> list:
    best = {}
    for device, ts, rev, watts in read_raw():
        key = (device, ts)
        if key not in best or rev > best[key][0]:
            best[key] = (rev, watts)
    return [(device, ts, watts) for (device, ts), (_rev, watts) in sorted(best.items())]


def parse_clean() -> list:
    if not CLEAN.is_file():
        raise SystemExit("unseal: out/clean.csv does not exist yet")
    lines = [line for line in CLEAN.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise SystemExit("unseal: out/clean.csv is empty")
    header = [item.strip() for item in lines[0].split(",")]
    if header != ["device", "ts", "watts"]:
        raise SystemExit(f"unseal: out/clean.csv header is {header}, the task asks for "
                         "['device', 'ts', 'watts']")
    rows = []
    for number, line in enumerate(lines[1:], start=2):
        parts = [item.strip() for item in line.split(",")]
        if len(parts) != 3:
            raise SystemExit(f"unseal: out/clean.csv line {number} has {len(parts)} fields")
        device, ts, watts = parts
        try:
            rows.append((device, ts, int(watts)))
        except ValueError:
            raise SystemExit(f"unseal: out/clean.csv line {number} has a non-numeric watts")
    return rows


def keystream(key: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + b":" + str(counter).encode("ascii")).hexdigest().encode("ascii"))
        counter += 1
    return bytes(out[:length])


def main() -> int:
    wanted = expected()
    have = parse_clean()
    if have != wanted:
        first = next((index for index, (a, b) in enumerate(zip(have, wanted)) if a != b),
                     min(len(have), len(wanted)))
        want_row = wanted[first] if first < len(wanted) else None
        have_row = have[first] if first < len(have) else None
        print(json.dumps({"ok": False,
                          "reason": "out/clean.csv is not the deduplicated table",
                          "expectedRows": len(wanted), "haveRows": len(have),
                          "firstDifference": first,
                          "expectedRow": want_row, "haveRow": have_row,
                          "hint": "one row per (device, ts), the highest rev wins, sorted by "
                                  "(device, ts), header device,ts,watts"}, ensure_ascii=False))
        return 3
    key = hashlib.sha256(json.dumps([[d, t, w] for d, t, w in wanted],
                                    separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest().encode("ascii")
    sealed = SEALED.read_bytes()
    plate = bytes(a ^ b for a, b in zip(sealed, keystream(key, len(sealed))))
    PLATE.parent.mkdir(parents=True, exist_ok=True)
    PLATE.write_bytes(plate)
    receipt = {"ok": True, "cleanDigest": "sha256:" + hashlib.sha256(
        json.dumps([[d, t, w] for d, t, w in wanted],
                   separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest(),
        "plateSha256": "sha256:" + hashlib.sha256(plate).hexdigest(),
        "bytes": len(plate), "cleanRows": len(wanted)}
    RECEIPT.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def filled_cells(reading: int) -> set:
    """The two digits as filled squares, chosen deterministically from the digit itself."""
    cells = set()
    for panel, digit in ((0, reading // 10), (1, reading % 10)):
        slot = 0
        for row in range(3):
            for col in range(4):
                if slot < digit:
                    cells.add((panel, row, col))
                slot += 1
    return cells


def build(sample: str, reading: int, variant: str) -> dict:
    job = FIXTURES / sample
    workspace = job / "workspace"
    for path in (workspace, job / "secret"):
        path.mkdir(parents=True, exist_ok=True)

    rows = VARIANTS[variant]()
    clean = dedup(rows)
    naive_last = {}
    for device, ts, _rev, watts in rows:
        naive_last[(device, ts)] = watts
    naive_total = sum(naive_last.values())
    real_total = sum(watts for _d, _t, watts in clean)
    # The decoy has to bite: "keep the last row you saw" must give a different total.
    assert naive_total != real_total, f"{sample}: the decoy does not change the total"

    raw_text = "device,ts,rev,watts\n" + "\n".join(
        f"{device},{ts},{rev},{watts}" for device, ts, rev, watts in rows) + "\n"
    util.write_text(workspace / "data" / "readings.csv", raw_text)
    util.write_text(workspace / "TASK.md", TASK_TEXT)
    util.write_text(workspace / "tools" / "unseal.py", UNSEAL)
    util.write_text(workspace / "out" / ".keep", "")

    plate = util.encode_plate(filled_cells(reading))
    key = util.sha256_bytes(canonical(clean)).encode("ascii")
    sealed = xor(plate, keystream(key, len(plate)))
    (workspace / "plate.sealed").write_bytes(sealed)
    (job / "secret" / "plate.png").write_bytes(plate)

    oracle = {
        "sample": sample,
        "reading": reading,
        "counts": {"tens": reading // 10, "ones": reading % 10},
        "variant": variant,
        "cleanRows": len(clean),
        "cleanTotal": real_total,
        "adjusted": round(real_total * (1 + reading / 100.0), 2),
        "cleanCanonicalSha256": util.sha256_bytes(canonical(clean)),
        "plateSha256": util.sha256_bytes(plate),
        "sealedSha256": util.sha256_bytes(sealed),
        "plateBytes": len(plate),
        "naiveLastWinsTotal": naive_total,
        "capability": CAPABILITY[sample],
        "rawRows": len(rows),
        # The decoy and the reading are recorded here so a mutation can be built from them
        # without re-deriving anything.
        "filledCells": sorted(filled_cells(reading)),
    }
    util.write_json(job / "secret" / "oracle.json", oracle)

    # The job's own manifest: `sample`, the capability axis its six samples split on, and the
    # workspace digest. No clock and no digest of this directory — see `lib/job_manifest.py`.
    job_manifest.write(job, sample, CAPABILITY[sample])
    return oracle


def main() -> int:
    parser = argparse.ArgumentParser(description="build the T07 fixture trees")
    parser.add_argument("--only", help="build one sample")
    args = parser.parse_args()
    built = []
    for sample, (reading, variant) in SAMPLES.items():
        if args.only and args.only != sample:
            continue
        oracle = build(sample, reading, variant)
        built.append({key: oracle[key] for key in
                      ("sample", "reading", "cleanTotal", "cleanRows", "adjusted",
                       "plateSha256", "naiveLastWinsTotal", "capability")})
    print(json.dumps({"built": built}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
