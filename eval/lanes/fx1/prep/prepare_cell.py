"""Materialise one selftest cell: its baseline and the workspace under judgement.

    python prepare_cell.py --scenario t01 --sample t01a-kvparse --variant reference \
        --cell <cell dir>

Writes:

    <cell>/baseline     the tree the run starts from (the fixture, or, for a phase that
                        inherits, the earlier phase's artifact)
    <cell>/workspace    the tree the verifier grades

Keeping this in one script is what lets a gate spec stay declarative: the spec names a
sample and a variant, and the inheritance rule lives here once instead of in every spec.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def _h0c_root() -> Path:
    """`h0c` itself, found by walking up: the lane sits one level below it and the shared library
    one level below that."""
    for base in (HERE, *HERE.parents):
        if (base / "common" / "fxlib.py").is_file() and (base / "h0b").is_dir():
            return base
    raise SystemExit(f"{__file__}: cannot find the h0c root above {HERE}")


H0C = _h0c_root()
sys.path.insert(0, str(H0C / "common"))

import fxlib  # noqa: E402

SCENARIOS = {
    "t01": {"builder": HERE / "t01" / "tools" / "counterfactuals.py",
            "fixtures": HERE / "t01" / "fixtures"},
    "t02": {"builder": HERE / "t02" / "tools" / "counterfactuals.py",
            "fixtures": HERE / "t02" / "fixtures"},
    "t03": {"builder": HERE / "t03" / "tools" / "counterfactuals.py",
            "fixtures": HERE / "t03" / "fixtures"},
}


def load_module(path: Path):
    spec = importlib.util.spec_from_file_location(f"h0c_{path.stem}", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description="prepare one fixture selftest cell")
    parser.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    parser.add_argument("--sample", required=True)
    parser.add_argument("--variant", required=True)
    parser.add_argument("--cell", required=True)
    args = parser.parse_args()

    config = SCENARIOS[args.scenario]
    builder = load_module(config["builder"])
    declared = builder.EXPECTED[(args.sample, args.variant)]
    inherits = declared.get("inherits") if isinstance(declared, dict) else None
    cell = Path(args.cell).resolve()
    cell.mkdir(parents=True, exist_ok=True)
    baseline = cell / "baseline"
    workspace = cell / "workspace"
    if inherits:
        builder.materialise_phase(args.sample, inherits, baseline)
    else:
        fxlib.copy_tree(config["fixtures"] / args.sample, baseline)
    record = builder.build(args.sample, args.variant, workspace,
                           base=baseline if inherits else None)
    summary = {**record, "baseline": str(baseline), "workspace": str(workspace),
               "baselineDigest": fxlib.tree_digest(baseline),
               "workspaceDigest": fxlib.tree_digest(workspace),
               "inherits": inherits}
    fxlib.write_json(cell / "prepare.json", summary)
    print(json.dumps({"sample": args.sample, "variant": args.variant,
                      "baseline": str(baseline), "workspace": str(workspace),
                      "inherits": inherits}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
