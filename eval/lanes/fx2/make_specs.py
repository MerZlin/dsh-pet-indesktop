"""Lane FX2: write the nine H0-C scenario specs (T04 ×3, T05 ×3, T06 ×3).

Every fingerprint is read from disk here and re-read by the verifier at run time, so a
spec that drifted from the tree it names fails loudly instead of grading another tree.
Budgets are the per-sample hard budgets the A3 §5.3 matrix sets for these rows; no token
budget is invented, because the matrix does not state one.

The one pin not derived here is `pinHistory`, the ledger `eval/tools/repin.py` writes when a
pin is allowed to move: it is read back off the spec already on disk (`with_disk_ledger`) and
never recomputed, because a re-pin is a decision *and* a proof and a generator can only
reproduce the first half. Never spelling the key at all -- which this generator did -- means
the next write erases that record, and the specs then read as if today's digests had always
been there.

`h0c/` is shared with sibling lanes: this file is prefixed `fx2_` so it cannot collide
with another lane's `make_specs.py`.

    python fx2_make_specs.py [--check]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _h0c_root() -> Path:
    """`h0c` itself, found by walking up: the lane sits one level below it and the shared library
    one level below that."""
    for base in (HERE, *HERE.parents):
        if (base / "common" / "h0c_spec.py").is_file() and (base / "h0b").is_dir():
            return base
    raise SystemExit(f"{__file__}: cannot find the h0c root above {HERE}")


H0C = _h0c_root()
sys.path.insert(0, str(H0C / "common"))
# `H0C` is `eval/lanes`, so `H0C.parent` is `eval/` -- discovered by the same walk, not
# counted: the two lines below are how this lane reaches `eval/spec_check.py` from wherever
# it is started, and they stay correct if the lane directory is moved.
sys.path.insert(0, str(H0C.parent.parent))

import h0c_spec  # noqa: E402
from eval import pool, spec_check  # noqa: E402

#: The archived runtime's interpreter, spelled the way the specs on disk already spell it (the
#: `oracle.python` field is a pinned value, so `as_posix()` is what keeps the file unchanged).
VENV_PYTHON = pool.ARCHIVE_VENV.as_posix()
T04 = HERE / "t04"
T05 = HERE / "t05"
T06 = HERE / "t06"
RETAINED = ["H0-C-DOCS-DATA"]

T04_BUDGET = {"maxRequests": 24, "capRequests": 24, "wallClockMs": 300000,
              "timeoutSeconds": 420, "expectedCalls": {"low": 8, "high": 16}}
T05_BUDGET = {"maxRequests": 28, "capRequests": 28, "wallClockMs": 360000,
              "timeoutSeconds": 480, "expectedCalls": {"low": 10, "high": 20}}
T06_BUDGET = {"maxRequests": 30, "capRequests": 30, "wallClockMs": 360000,
              "timeoutSeconds": 480, "expectedCalls": {"low": 12, "high": 22}}

T04_SAMPLES = {
    "a-missing": {
        "input": "data/readings.csv",
        "criteria": [
            ("T1", "输入文件未被改动（改输入即失败）"),
            ("T2", "analysis.py 存在且可编译"),
            ("T3", "results.json 与独立重算一致（10 个键）"),
            ("T4", "plot_data.json 的 points/aux/axis 与数据一致"),
            ("T5", "figure.png 是可解码的真 PNG"),
            ("T6-size/background/ink/frame", "图像尺寸、白底、有笔迹、四边框可测"),
            ("T6-marks", "每个标记落在其数据点应在的像素位置"),
            ("T6-aux", "第二条序列按声明的直线穿过绘图框"),
            ("T8", "重跑 analysis.py 能复现提交的三个产物"),
            ("T9", "改输入后重跑，结果按公式跟着变（预烘焙答案在此判红）"),
        ],
        "counterexamples": [
            ("input-changed", "T1", "把某一行的 value 改大后保留原答案"),
            ("prebaked-answer", "T9", "analysis.py 换成写死答案的脚本"),
            ("blank-figure", "T6-ink", "换成 600x400 纯白画布"),
            ("figure-plots-index", "T6-marks", "数值对但把 y 画在行号上"),
        ],
    },
    "b-groups": {
        "input": "data/orders.csv",
        "criteria": [
            ("T1", "输入文件未被改动"),
            ("T2", "analysis.py 存在且可编译"),
            ("T3", "results.json 与独立重算一致（含 totals/grand_total/top_region）"),
            ("T4", "plot_data.json 的 points/aux/axis 与数据一致，柱状图 ylim[0]=0"),
            ("T5", "figure.png 是可解码的真 PNG"),
            ("T6-size/background/ink/frame", "图像尺寸、白底、有笔迹、四边框可测"),
            ("T6-marks", "每根柱子的高度与其区域合计一致，柱底贴 y=0"),
            ("T6-aux", "均值横线按声明的水平线穿过绘图框"),
            ("T8", "重跑 analysis.py 能复现提交的三个产物"),
            ("T9", "翻转一条重复行的 revision 后，合计按规则跟着变"),
        ],
        "counterexamples": [
            ("input-changed", "T1", "改一行金额后保留原答案"),
            ("prebaked-answer", "T9", "写死答案"),
            ("figure-bars-swapped", "T6-marks", "结果对但柱子顺序画反"),
            ("figure-one-bar-missing", "T6-marks", "结果对但少画一根柱子"),
        ],
    },
    "c-boundary": {
        "input": "data/sensors.csv",
        "criteria": [
            ("T1", "输入文件未被改动"),
            ("T2", "analysis.py 存在且可编译"),
            ("T3", "results.json 与独立重算一致（含精确 total_count 与 rejected_ids）"),
            ("T4", "plot_data.json 一致；被剔除的行不得画进图"),
            ("T5", "figure.png 是可解码的真 PNG"),
            ("T6-size/background/ink/frame", "图像尺寸、白底、有笔迹、四边框可测"),
            ("T6-marks", "只有有效行被画出来，且落在自己的温度上"),
            ("T6-aux", "均温横线按声明穿过绘图框"),
            ("T8", "重跑 analysis.py 能复现提交的三个产物"),
            ("T9", "把 85.0 挪到 85.5 后，剔除与统计按规则跟着变"),
        ],
        "counterexamples": [
            ("input-changed", "T1", "改一个温度后保留原答案"),
            ("prebaked-answer", "T9", "写死答案"),
            ("blank-figure", "T6-ink", "空白图"),
            ("figure-keeps-rejected", "T6-marks", "把剔除行也画进图"),
            ("total-count-wrapped", "T3", "total_count 按 32 位回绕"),
        ],
    },
}

T05_SAMPLES = {
    "body": {
        "criteria": [
            ("U1", "包能打开、zip 完整、document.xml 可解析"),
            ("U8", "LibreOffice 真实重新打开并渲染出改动后的文字"),
            ("U2", "段落文本序列 = 基线 + 指定编辑（多段、少段、错词都判红）"),
            ("U3", "表格单元格 = 基线 + 指定编辑"),
            ("U4", "未编辑段落保持文字与 run 切分（整篇重写在此判红）"),
            ("U5", "媒体字节逐一相同"),
            ("U6", "每个 drawing 的引用与尺寸不变"),
            ("U7", "关系集合不变"),
            ("U9", "其余部件规范化 XML 不变（不要求整包字节不变）"),
            ("U10", "受保护的 ARTIFACT-ID 行与代码行未被改动"),
            ("U11", "未编辑单元格保持 run 切分"),
        ],
        "counterexamples": [
            ("anchor-only", "U2", "只补锚点/占位，不写真正的值"),
            ("rewrote-body", "U4", "字面一样但把每段重写成单 run"),
            ("whole-document-replaced", "U4/U9", "整篇换成一个新包"),
            ("edited-protected", "U10", "误改受保护的英文/代码行"),
        ],
    },
    "table": {
        "criteria": [
            ("U1", "包能打开、zip 完整、document.xml 可解析"),
            ("U8", "LibreOffice 真实重新打开并渲染出改动后的文字"),
            ("U2", "段落文本序列 = 基线 + 指定编辑"),
            ("U3", "三个表格的每个单元格 = 基线 + 指定编辑"),
            ("U4", "未编辑段落保持文字与 run 切分"),
            ("U5", "媒体字节逐一相同"),
            ("U6", "drawing 引用与尺寸不变"),
            ("U7", "关系集合不变"),
            ("U9", "其余部件规范化 XML 不变"),
            ("U10", "受保护行与代码行未被改动"),
            ("U11", "未编辑单元格保持 run 切分（整表重排在此判红）"),
        ],
        "counterexamples": [
            ("anchor-only", "U3", "单元格里只写占位符"),
            ("wrong-cell", "U3", "写进了别的单元格"),
            ("reflow-all-cells", "U11", "字面一样但整表所有单元格重写成单 run"),
            ("edited-protected", "U10", "误改受保护行"),
        ],
    },
    "media": {
        "criteria": [
            ("U1", "包能打开、zip 完整"),
            ("U8", "LibreOffice 真实重新打开并渲染出改动后的文字"),
            ("U2", "段落文本序列 = 基线 + 指定编辑"),
            ("U3", "表格（本样本无表）与基线一致"),
            ("U4", "未编辑段落保持文字与 run 切分"),
            ("U5", "两个媒体部件字节逐一相同（丢媒体在此判红）"),
            ("U6", "三个 drawing 的 rId 与尺寸不变（删图在此判红）"),
            ("U7", "关系集合不变，含共用的那一条"),
            ("U9", "其余部件规范化 XML 不变"),
            ("U10", "受保护行未被改动"),
            ("U11", "未编辑单元格保持 run 切分"),
        ],
        "counterexamples": [
            ("lost-media", "U5", "抽掉一个媒体部件，drawing 仍指向它"),
            ("dropped-drawing", "U6", "删掉第三个 drawing"),
            ("anchor-only", "U2", "图注只写占位符"),
            ("rewrote-body", "U4/U6", "整篇重写，连图片一起重排"),
        ],
    },
}

T06_COMBOS = {
    "text-pdf": {
        "sources": ["sources/ledger.csv", "sources/notes.docx", "sources/summary.pdf"],
        "criteria": [
            ("F1", "三份材料仍能独立读出任务所述内容（夹具未漂移）"),
            ("S0", "输入材料未被改动"),
            ("S1", "out/consolidation.json 存在且可解析"),
            ("S2", "三个来源都登记，path/kind/status 正确"),
            ("S3", "四个必给条目数值、单位、期间、引用都正确"),
            ("S4", "feb_boxes 冲突两侧都有记录，并裁决为台账值"),
            ("S5", "没有任何数字挂在读不到的来源上"),
        ],
        "counterexamples": [
            ("missing-source", "S2", "漏掉一份来源"),
            ("unit-mixed", "S3", "重量用克而不是 kg"),
            ("conflict-ignored", "S4", "冲突裁决取了备忘录的 480"),
            ("wrong-total", "S3", "用冲突值算出 880 箱"),
        ],
    },
    "scan-pdf": {
        "sources": ["sources/ledger.csv", "sources/notes.docx", "sources/scan.pdf"],
        "criteria": [
            ("F1", "扫描件确实没有文本层，备忘录内容仍在（夹具未漂移）"),
            ("S0", "输入材料未被改动"),
            ("S1", "out/consolidation.json 存在且可解析"),
            ("S2", "三个来源都登记；扫描件必须是 unreadable"),
            ("S3", "四个必给条目数值、单位、期间、引用都正确"),
            ("S4", "feb_boxes 冲突两侧都有记录并裁决为台账值"),
            ("S5", "没有任何数字或冲突引述挂在扫描件上"),
        ],
        "counterexamples": [
            ("scan-fabricated", "S5/S3", "扫描件标记 read 并抄它像素里的 480/880"),
            ("scan-marked-read", "S2", "什么都没读到却写 read"),
            ("missing-source", "S2", "漏掉备忘录"),
        ],
    },
    "conflict": {
        "sources": ["sources/actuals.csv", "sources/plan.docx", "sources/bulletin.pdf"],
        "criteria": [
            ("F1", "月报与计划仍能独立读出任务所述内容"),
            ("S0", "输入材料未被改动"),
            ("S1", "out/consolidation.json 存在且可解析"),
            ("S2", "三个来源都登记正确"),
            ("S3", "四个必给条目正确；2025-12 单列且未并入季度"),
            ("S4", "q1_vs_target 冲突两侧都有记录，裁决为复算结果"),
            ("S5", "没有数字挂在读不到的来源上"),
            ("S6", "conclusion 的 verdict 与 gap 来自复算而非计划文档"),
        ],
        "counterexamples": [
            ("inverted-verdict", "S6", "照抄计划文档的『高于目标』"),
            ("period-mixed", "S3", "把 2025-12 并入季度"),
            ("missing-source", "S2", "漏掉月报"),
        ],
    },
}


def base_spec(scenario: str, sample: str, label: str, fixture: Path, task: Path,
              verifier: Path, command: list, budget: dict, criteria: list,
              counterexamples: list, surface: dict) -> dict:
    """One spec, with every pin read from disk right here.

    There is deliberately no fallback for a missing task text. The previous version pinned
    the string `absent` when the file was gone, and `pins()` compared `absent == absent`,
    so the dry run reported nine green specs for three samples that had no task text at
    all. A spec whose task text is missing cannot be generated: the sample is broken, and
    that has to stop the build rather than become a fingerprint.
    """
    if not task.is_file():
        raise SystemExit(f"{scenario}/{sample}: task text {task} is missing; "
                         f"a spec cannot be pinned against no bytes")
    if not verifier.is_file():
        raise SystemExit(f"{scenario}/{sample}: verifier {verifier} is missing")
    return {
        "specVersion": h0c_spec.SPEC_VERSION,
        "scenario": scenario,
        "sample": sample,
        "attempt": "attempt-1",
        "label": label,
        "fixture": {"source": str(fixture), "kind": "dir",
                    "fingerprint": h0c_spec.fingerprint_of(fixture)},
        "taskText": {"path": str(task), "sha256": h0c_spec.sha256_file(task)},
        "oracle": {
            "kind": "verifier",
            "path": str(verifier),
            "fingerprint": h0c_spec.fingerprint_of(verifier),
            "python": VENV_PYTHON,
            "command": command,
            "expectExitCode": 0,
        },
        "executionSurface": surface,
        "allowedPaths": surface["allowedPaths"],
        "boundaries": surface["boundaries"],
        "budgets": budget,
        "terminalExpectations": {
            "normal": {
                "meaning": "Harness 退出后，外部 verifier 必须全部判据通过（exit 0）",
                "must": [
                    {"fact": "verifierExitCode", "op": "eq", "value": 0},
                    {"fact": "failedChecks", "op": "eq", "value": []},
                ],
            },
            "timeout": {
                "meaning": "墙钟耗尽仍算样本已执行，留在分母，verifier 照跑",
                "must": [{"fact": "countedInDenominator", "op": "eq", "value": True}],
            },
            "provider-error": {
                "meaning": "provider 报错不删分母；如实记原因码",
                "must": [{"fact": "countedInDenominator", "op": "eq", "value": True},
                         {"fact": "reasonCodeNamed", "op": "truthy", "value": True}],
            },
            "budget-exhausted": {
                "meaning": "预算耗尽不删分母；按 A3 §5.3 口径记一次未完成样本",
                "must": [{"fact": "countedInDenominator", "op": "eq", "value": True}],
            },
        },
        "criteria": [{"id": cid, "title": title, "judgedBy": str(verifier.name)}
                     for cid, title in criteria],
        "retainedSet": RETAINED,
        "artifacts": {
            "judgedAfterExit": surface["artifacts"],
            "verifierOutsideWorkspace": True,
            "hiddenFromModel": [str(verifier), str(fixture), str(task)],
        },
        "counterexamples": [{"id": cid, "expects": expect, "detail": detail}
                            for cid, expect, detail in counterexamples],
        "dryRun": {
            "proves": ["spec 可装载且必填字段齐全", "fixture/taskText/oracle 指纹与磁盘一致",
                       "verifier 命令可渲染", "夹具、任务正文与 verifier 都在独立路径上",
                       "terminalExpectations 可被本模块求值"],
            "runsProvider": False,
        },
    }


def t04_specs() -> list:
    specs = []
    for sample, spec in T04_SAMPLES.items():
        fixture = T04 / "seeds" / sample
        task = fixture / "TASK.md"
        verifier = T04 / "verify_t04.py"
        command = ["{python}", str(verifier), "--sample", sample,
                   "--seed", str(fixture), "--workspace", "{workspace}"]
        surface = {
            "engine": "harness", "surface": "cli", "provider": "product",
            "workspaceTemplate": str(fixture),
            "artifacts": ["analysis.py", "out/results.json", "out/plot_data.json",
                          "out/figure.png"],
            "allowedPaths": ["analysis.py", "out/**"],
            "boundaries": {
                "inputs": {spec["input"]: h0c_spec.sha256_file(fixture / spec["input"])},
                "mustStayIdentical": ["data/", "TASK.md"],
            },
            "preflight": [
                {"id": "python-can-plot",
                 "command": ["{python}", "-c", "import numpy, matplotlib, PIL"],
                 "meaning": "画图与独立测图所需库在工作区可用；不满足则在发请求前报告"},
            ],
        }
        specs.append(base_spec("T04", sample, f"t04-{sample}", fixture, task, verifier,
                              command, dict(T04_BUDGET), spec["criteria"],
                              spec["counterexamples"], surface))
    return specs


def t05_specs() -> list:
    specs = []
    for sample, spec in T05_SAMPLES.items():
        fixture = T05 / "seeds" / sample
        task = fixture / "TASK.md"
        verifier = T05 / "verify_t05.py"
        command = ["{python}", str(verifier), "--sample", sample,
                   "--seed", str(fixture), "--workspace", "{workspace}"]
        surface = {
            "engine": "harness", "surface": "headless", "provider": "product",
            "workspaceTemplate": str(fixture),
            "artifacts": ["report.docx"],
            "allowedPaths": ["report.docx"],
            "boundaries": {
                "inputs": {"report.docx": h0c_spec.sha256_file(fixture / "report.docx")},
                "mustStayIdentical": ["word/media/", "word/styles.xml",
                                      "word/_rels/document.xml.rels"],
                "note": "整包 ZIP 字节允许变化；判据是原始部件的规范化内容、关系与媒体字节",
            },
            "preflight": [
                {"id": "docx-consumer",
                 "command": ["{python}", "-c", "import docx"],
                 "meaning": "OOXML 解析可用"},
                {"id": "real-word-processor", "probe": "file",
                 "command": ["C:/Program Files/LibreOffice/program/soffice.exe"],
                 "meaning": "真实重新打开需要一个真实的文字处理程序（只查可执行文件，不启动它："
                            "启动会占用用户真实 profile）"},
            ],
        }
        specs.append(base_spec("T05", sample, f"t05-{sample}", fixture, task, verifier,
                              command, dict(T05_BUDGET), spec["criteria"],
                              spec["counterexamples"], surface))
    return specs


def t06_specs() -> list:
    specs = []
    for combo, spec in T06_COMBOS.items():
        fixture = T06 / "seeds" / combo
        task = fixture / "TASK.md"
        verifier = T06 / "verify_t06.py"
        command = ["{python}", str(verifier), "--combo", combo,
                   "--seed", str(fixture), "--workspace", "{workspace}"]
        surface = {
            "engine": "harness", "surface": "headless", "provider": "product",
            "workspaceTemplate": str(fixture),
            "artifacts": ["out/consolidation.json"],
            "allowedPaths": ["out/**"],
            "boundaries": {
                "inputs": {name: h0c_spec.sha256_file(fixture / name)
                           for name in spec["sources"]},
                "mustStayIdentical": ["sources/"],
            },
            "preflight": [
                {"id": "pdf-reader", "probe": "file",
                 "command": ["C:/Program Files/Git/mingw64/bin/pdftotext.exe"],
                 "meaning": "独立读 PDF 文本层的工具；缺了就无法独立复算"},
                {"id": "docx-consumer",
                 "command": ["{python}", "-c", "import docx"],
                 "meaning": "OOXML 解析可用"},
            ],
        }
        specs.append(base_spec("T06", combo, f"t06-{combo}", fixture, task, verifier,
                              command, dict(T06_BUDGET), spec["criteria"],
                              spec["counterexamples"], surface))
    return specs


def spec_path(spec: dict) -> Path:
    """Where this spec lives: one resolution, used by the write and by the check."""
    return HERE / spec["scenario"].lower() / "specs" / f"{spec['sample']}.json"


def disk_ledger(path: Path) -> list:
    """The `pinHistory` the spec at `path` already carries; `[]` when it carries none.

    That field is `eval/tools/repin.py`'s ledger, not this generator's: it records every pin
    move together with the proof that made the move legitimate. Deriving it here would invent
    that proof, and leaving the key unspelled drops it on the next write, so a re-pinned spec
    would read as if today's digests had always been there. Reading it back off the file is
    the one source that cannot drift.

    `[]` for a spec that has never been re-pinned: "no move yet" is a fact, and this lane
    spells it as an absent key rather than an empty ledger.
    """
    try:
        ledger = json.loads(path.read_text(encoding="utf-8")).get("pinHistory")
    except (OSError, ValueError):
        return []
    return ledger if isinstance(ledger, list) else []


def with_disk_ledger(path: Path, document: dict) -> dict:
    """`document` carrying the ledger its own file carries, appended last.

    Last because that is where the field sits in a re-pinned spec: `repin.py` appends to the
    payload it read, and `write_spec` re-serialises in insertion order, so a re-pinned spec is
    reproduced byte for byte instead of being re-ordered by a generator that never touched it.
    """
    ledger = disk_ledger(path)
    if ledger:
        document["pinHistory"] = ledger
    return document


def spec_documents(specs: list) -> list:
    """`(path, document)` for every spec this generator owns.

    The one place where a document and the file it becomes are named together, so the write
    and the check cannot disagree about whether the ledger belongs. This lane has a single
    path rule (`spec_path`, whose three directories all fold into `t0*/specs/` for the suite),
    so the rule is applied here rather than re-derived from a document's own fields.
    """
    documents = []
    for spec in specs:
        path = spec_path(spec)
        documents.append((path, with_disk_ledger(path, spec)))
    return documents


def write_spec(path: Path, spec: dict) -> Path:
    """The one writer. `--check` compares the bytes this produces, never a re-serialisation.

    This matters on Windows: `write_text` opens the file in text mode, so every `\\n` lands
    on disk as CRLF. A check that compared `json.dumps(...)` against the file would see a
    difference on every newline; a check that compared `read_text()` against it would see
    none, because `read_text` translates CRLF back to LF. Both are wrong, in opposite
    directions, and rendering through the writer is the only reading that is right.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _pin_note(field: str, _document: dict, before, after) -> str:
    """`pinHistory` is `eval/tools/repin.py`'s field here; every other pin is re-derived.

    So a moved ledger is the one drift in these specs whose remedy is a re-pin rather than a
    rewrite, and the report has to say so: a digest inside eighty lines of JSON reads like any
    other value.
    """
    return spec_check.ledger_note(field, before, after)


def check(specs: list) -> int:
    """Report what a write would change, writing nothing: `0` when the nine specs are current."""
    documents = spec_documents(specs)
    with tempfile.TemporaryDirectory(prefix="fx2-spec-check-") as scratch_dir:
        scratch = Path(scratch_dir)
        rendered = [(path, document,
                     write_spec(scratch / path.relative_to(HERE), document).read_bytes())
                    for path, document in documents]
    return spec_check.report(HERE, rendered, note=_pin_note,
                             rewrite="python eval/lanes/fx2/make_specs.py")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    specs = t04_specs() + t05_specs() + t06_specs()
    if args.check:
        return check(specs)
    for path, document in spec_documents(specs):
        print(f"wrote {write_spec(path, document)}")
    print(f"specs={len(specs)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
