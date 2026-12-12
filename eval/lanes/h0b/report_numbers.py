"""Fill the report's number blocks from the scoreboard, so no total is retyped.

    python report_numbers.py                      # patches the report in place
    python report_numbers.py --check              # fails if the blocks are stale

Every number in the two blocks comes from `scoreboard-ALL.json`, which `run_gates.py`
wrote from the specs (cost) and the evidence (outcomes). If a cell is re-run, re-running
this script is the only way the report changes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORT = HERE.parent / "H0-B-DRIVER-AND-GATES-2026-11-15.md"
SCOREBOARD = HERE / "scoreboard-ALL.json"
#: Delimited blocks, not bare markers: a marker that is consumed by the first patch
#: leaves the second patch with nothing to replace (measured -- the report kept showing
#: an earlier run's totals while the scoreboard had moved on).
TOTALS_BLOCK = ("<!--SCOREBOARD-TOTALS:BEGIN-->", "<!--SCOREBOARD-TOTALS:END-->")
COST_BLOCK = ("<!--COST-TABLE:BEGIN-->", "<!--COST-TABLE:END-->")


def splice(text: str, block: tuple, body: str) -> str:
    begin, end = block
    pattern = re.compile(re.escape(begin) + r".*?" + re.escape(end), re.S)
    if not pattern.search(text):
        raise SystemExit(f"report is missing the {begin} block")
    replacement = begin + "\n" + body + "\n" + end
    return pattern.sub(lambda _match: replacement, text, count=1)


def _md_table(header: list, rows: list) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(item) for item in row) + " |")
    return "\n".join(lines)


def totals_block(board: dict) -> str:
    totals = board["totals"]
    by_scenario = {}
    for cell in board["cells"]:
        entry = by_scenario.setdefault(cell["scenario"], {"cells": 0, "pass": 0,
                                                          "fail": 0, "stale": 0,
                                                          "modelCalls": 0})
        entry["cells"] += 1
        entry[cell["status"]] = entry.get(cell["status"], 0) + 1
        entry["modelCalls"] += int(cell.get("modelCalls") or 0)
    rows = [[name, entry["cells"], entry["pass"], entry["fail"], entry["stale"],
             entry["modelCalls"]] for name, entry in sorted(by_scenario.items())]
    rows.append(["**合计**", totals["cells"], totals["pass"], totals["fail"],
                 totals["stale"], totals["modelCalls"]])
    table = _md_table(["场景组", "格数", "通过", "失败", "stale", "Harness 自报 modelCalls"], rows)
    head = (
        f"生成时间 `{board['generatedAt']}`；被测二进制 "
        f"`pet-harness.exe` 指纹 `{board['harnessBinaryFingerprint']}`。\n"
        f"**真实 provider 调用：{totals['realProviderCalls']}**。\n\n"
    )
    failed = [cell for cell in board["cells"] if cell["status"] != "pass"]
    detail = ""
    if failed:
        detail = "\n\n失败/失效格与失败判据：\n\n" + _md_table(
            ["格", "状态", "退出码", "失败判据"],
            [[f"`{cell['scenario']}/{cell['sample']}`", cell["status"],
              cell.get("exitCode"), ", ".join(cell.get("failedCriteria") or [])
              or cell.get("reason") or ""] for cell in failed],
        )
    return head + table + detail


def cost_block(board: dict) -> str:
    cost = board["costFromSpecs"]
    rows = [[name, entry["cells"], entry["plannedModelCalls"], entry["maxRequests"]]
            for name, entry in sorted(cost["byScenario"].items())]
    rows.append(["**合计**", cost["cells"], cost["plannedModelCalls"], cost["maxRequests"]])
    table = _md_table(["场景组", "格数", "计划模型调用", "spec 请求上限合计"], rows)
    sets = _md_table(
        ["保留集", "格数", "计划模型调用", "请求上限合计"],
        [[name, entry["cells"], entry["plannedModelCalls"], entry["maxRequests"]]
         for name, entry in sorted(cost["byRetainedSet"].items())],
    )
    return (table + "\n\n按保留集（`retainedSet`）汇总：\n\n" + sets
            + f"\n\nspec 声明的墙钟上限合计 {cost['maxWallClockMs']} ms，"
              f"进程超时上限合计 {cost['timeoutSeconds']} s。")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    board = json.loads(SCOREBOARD.read_text(encoding="utf-8"))
    text = REPORT.read_text(encoding="utf-8")
    totals = totals_block(board)
    cost = cost_block(board)
    patched = splice(splice(text, TOTALS_BLOCK, totals), COST_BLOCK, cost)
    if args.check:
        if patched != text:
            print("report number blocks are stale; re-run without --check")
            return 1
        print("report number blocks are current")
        return 0
    REPORT.write_text(patched, encoding="utf-8")
    print(f"patched {REPORT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
