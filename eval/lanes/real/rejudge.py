"""Offline re-judge of a finished `eval run` cell: delivery and budget, read apart.

Astra 终审 P2 要求两件事同时成立：

* **交付**（产物 + 终态 + verifier + 残留进程/凭据）与**预算**（`maxModelCalls`）是两组判据，
  报告不能把"交付成功但调用数超旧上限"混成一句产品失败；
* spec 声明 `maxRequests = 4` 时，一轮合法的总调用上限是 **4 次工作 + 1 次收尾 = 5**。

`run_one.judge` 已经是新的口径，但历史运行是按**旧上限**判过的，而且它们记录的是"当时
在force的判据"。这里只做**离线复判**：读已落盘的 `real-run.json` 与它旁边的
`bundle.json` / `run/summary.json` / `run/controls.json`，用合法上限重算一遍，写成同目录下的
`rejudged.json`。**原始 `real-run.json` 一个字节都不改**——历史（含原始 fail）留在原处，
派生判定单独成文，两者一起读才知道"当时怎么判的、按今天的口径又是什么"。

不花真实请求：这里只读文件。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL_ROOT = HERE.parents[1]
for entry in (EVAL_ROOT.parent, EVAL_ROOT):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from eval import core, verify
from eval.lanes.real import run_one

REJUDGED_NAME = "rejudged.json"


def _read(path: Path):
    return core.read_json(path) if path.is_file() else None


def rejudge(run_path: Path, *, write: bool = True) -> dict:
    """按"工作 + 收尾"的合法上限复判一个已落盘的 cell；返回派生判定。"""
    run_path = Path(run_path)
    run = _read(run_path)
    if not isinstance(run, dict):
        raise FileNotFoundError(f"no readable real-run.json at {run_path}")
    cell_dir = run_path.parent
    bundle = _read(cell_dir / "bundle.json")
    summary = _read(cell_dir / "run" / "summary.json") or {}
    controls = _read(cell_dir / "run" / "controls.json")
    budgets = run.get("budget") or {}
    expect = run.get("expect") or {}

    _status, failed, facts = run_one.judge(
        bundle, expect, summary or {}, controls, budgets if isinstance(budgets, dict) else None)
    original_cell = run.get("cell") or {}
    original = {
        "status": original_cell.get("status"),
        "failedCriteria": list(original_cell.get("failedCriteria") or []),
        "declaredMaxModelCalls": expect.get("maxModelCalls"),
    }
    derived = {
        "source": str(run_path),
        "suiteId": run.get("suiteId"),
        "generatedAt": original_cell.get("cellId"),
        "original": original,
        "delivery": {
            "ok": bool(facts.get("deliveryOk")),
            "criteria": [row.split(":", 1)[1] for row in failed
                         if row.startswith(run_one.GROUP_DELIVERY + ":")],
            "verifierVerdict": facts.get("verifierVerdict"),
            "terminalState": facts.get("terminalState"),
            "cause": facts.get("cause"),
        },
        "budget": {
            "ok": bool(facts.get("budgetOk")),
            "modelCalls": facts.get("modelCalls"),
            "declaredMaxModelCalls": facts.get("declaredMaxModelCalls"),
            "legalMaxModelCalls": facts.get("legalMaxModelCalls"),
            "wrapUpAllowance": run_one.WRAP_UP_ALLOWANCE,
            "criteria": [row.split(":", 1)[1] for row in failed
                         if row.startswith(run_one.GROUP_BUDGET + ":")],
        },
        "derivedStatus": verify.PASS if not failed else verify.FAIL,
        "criteria": list(failed),
        "note": ("派生判定：交付与预算分开看；合法调用上限 = 工作请求 + 收尾请求。"
                 "原始 real-run.json 未改动，它记录的仍是当时的判据。"),
    }
    if write:
        core.write_json(cell_dir / REJUDGED_NAME, derived)
        derived["written"] = str(cell_dir / REJUDGED_NAME)
    return derived


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="re-judge a finished cell offline")
    parser.add_argument("run", nargs="+", help="path(s) to real-run.json")
    parser.add_argument("--report", default=None,
                        help="write the derived verdicts here instead of next to each run")
    args = parser.parse_args(argv)
    out = []
    for raw in args.run:
        out.append(rejudge(Path(raw), write=args.report is None))
    if args.report:
        core.write_json(Path(args.report), {"cells": out, "source": "offline re-judge"})
    print(json.dumps({"cells": len(out),
                      "deliveryOk": sum(1 for row in out if row["delivery"]["ok"]),
                      "budgetOk": sum(1 for row in out if row["budget"]["ok"]),
                      "derivedPass": sum(1 for row in out
                                         if row["derivedStatus"] == verify.PASS)},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
