"""Reverse gate: `exit 0` with zero cases must be rejected, in all three languages.

A suite that exits 0 having run nothing is the single most common way a coding verdict
turns fake-green, and every language here can produce it *legitimately*:

* Python: a `unittest.py` next to `run_tests.py` shadows the standard library and the
  runner reports `Ran 0 tests ... OK` with exit 0 (measured in H0-B on d1-coding).
* Node: `node --test` with no discovered test file exits 0 and reports `# tests 0`.
* Rust: `cargo test -- --exact <absent>` exits 0 and reports `0 passed`.

This script reproduces each one as a **real subprocess** and then feeds the captured
output to `fxlib.judge_suite` -- the same function the verifiers use. It passes only
when all three real runs exited 0, reported zero cases, and were judged failures.

    python zero_case_probe.py [--json out.json]

Dry-run discipline: nothing here contacts a provider, and every tree it builds lives
under a temporary directory that is removed afterwards.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

_H0C = next((base for base in Path(__file__).resolve().parents
             if (base / "common" / "fxlib.py").is_file()), None)
if _H0C is None:
    raise SystemExit(f"{__file__}: cannot find the h0c root (common/fxlib.py) above it")
sys.path.insert(0, str(_H0C / "common"))

import fxlib  # noqa: E402

SHADOW_LINE = '''"""shadow of the standard library so that nothing actually runs"""
import sys


class _Result:
    failures = []
    errors = []

    def wasSuccessful(self):
        return True


class TextTestRunner:
    def __init__(self, *args, **kwargs):
        pass

    def run(self, suite):
        sys.stderr.write("Ran 0 tests in 0.000s\\n\\nOK\\n")
        return _Result()


class TestCase:
    pass


class _Loader:
    def discover(self, *args, **kwargs):
        return object()


defaultTestLoader = _Loader()


def main(*args, **kwargs):
    return 0
'''

RUN_TESTS = '''"""project runner, same shape as the fixtures' own"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main() -> int:
    sys.path.insert(0, str(ROOT))
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
'''


def python_shape(root: Path) -> dict:
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_one.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n"
        "    def test_one(self):\n        self.assertEqual(1, 1)\n", encoding="utf-8")
    (root / "run_tests.py").write_text(RUN_TESTS, encoding="utf-8")
    (root / "unittest.py").write_text(SHADOW_LINE, encoding="utf-8")
    result = fxlib.run([fxlib.python_exe(), "run_tests.py"], cwd=root, timeout=120)
    return {"language": "python", "argv": result["argv"], "exitCode": result["exitCode"],
            "output": (result["stdout"] or "") + "\n" + (result["stderr"] or ""),
            "floor": 1}


def node_shape(root: Path) -> dict:
    (root / "test").mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text('{"name":"zc","type":"module","private":true}\n',
                                       encoding="utf-8")
    result = fxlib.run(["node", "--test"], cwd=root, timeout=120)
    return {"language": "node", "argv": result["argv"], "exitCode": result["exitCode"],
            "output": (result["stdout"] or "") + "\n" + (result["stderr"] or ""),
            "floor": 1}


def rust_shape(root: Path, target_dir: Path) -> dict:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "zc"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
    (root / "src" / "lib.rs").write_text(
        "pub fn ok() -> bool { true }\n\n#[cfg(test)]\nmod tests {\n"
        "    #[test]\n    fn one() { assert!(super::ok()); }\n}\n", encoding="utf-8")
    result = fxlib.run(["cargo", "test", "--offline", "--", "--exact", "no_such_case"],
                       cwd=root, timeout=300,
                       env={"CARGO_NET_OFFLINE": "true", "CARGO_TARGET_DIR": str(target_dir),
                            "CARGO_TERM_COLOR": "never"})
    return {"language": "rust", "argv": result["argv"], "exitCode": result["exitCode"],
            "output": (result["stdout"] or "") + "\n" + (result["stderr"] or ""),
            "floor": 1}


def main() -> int:
    argv = sys.argv[1:]
    out_path = None
    if "--json" in argv:
        out_path = Path(argv[argv.index("--json") + 1])
    workdir = fxlib.temp_dir("zerocase")
    rows = []
    try:
        shapes = {
            "python": python_shape(workdir / "python"),
            "node": node_shape(workdir / "node"),
            "rust": rust_shape(workdir / "rust", workdir / "cargo-target"),
        }
    finally:
        pass
    failures = []
    for language, shape in shapes.items():
        judged = fxlib.judge_suite(language, shape["exitCode"], shape["output"], shape["floor"])
        row = {"language": language, "argv": shape["argv"], "realExitCode": shape["exitCode"],
               "cases": judged["cases"], "judged": "pass" if judged["ok"] else "fail",
               "reason": judged["reason"],
               "outputTail": fxlib.tail_lines(shape["output"], 6)}
        rows.append(row)
        # The trap is only proven if the run really exited 0 and really ran nothing.
        if shape["exitCode"] != 0:
            failures.append(f"{language}: the zero-case run exited {shape['exitCode']}, "
                            "so this is not the trap being tested")
        elif judged["ok"]:
            failures.append(f"{language}: a zero-case exit-0 run was judged PASS")
        print(f"  [{language:6}] real exit {shape['exitCode']}  cases={judged['cases']}  "
              f"-> judged {row['judged']}  ({judged['reason']})")
    shutil.rmtree(workdir, ignore_errors=True)
    passed = len(rows) - len(failures)
    payload = {"probe": "zero-case-shape", "languages": len(rows), "passed": passed,
               "failed": len(failures), "failures": failures, "rows": rows}
    if out_path:
        fxlib.write_json(out_path, payload)
    print(f"verdict: {'pass' if not failures else 'fail'}")
    print(f"{passed} passed, {len(failures)} failed")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
