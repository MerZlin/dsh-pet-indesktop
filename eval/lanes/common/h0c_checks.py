"""Verifier plumbing shared by the three H0-C doc/data verifiers.

What is shared is mechanical only: hashing, process running, the check list, and the
JSON answer. Every judgement stays inside its own verifier so that a defect in one
scenario cannot silently change another scenario's verdict.

Exit codes are fixed across H0-C so the driver can tell a verdict from a setup error:

    0  pass
    1  at least one criterion failed
    2  setup error (the verifier could not judge) -- never counted as a pass
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

EXIT_PASS, EXIT_FAIL, EXIT_SETUP = 0, 1, 2


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class Checks:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, check_id: str, title: str, ok: bool, detail: str) -> bool:
        self.rows.append(
            {
                "id": check_id,
                "title": title,
                "status": "pass" if ok else "fail",
                "detail": detail,
            }
        )
        return ok

    def fail(self, check_id: str, title: str, detail: str) -> bool:
        return self.add(check_id, title, False, detail)

    def failed(self) -> list[dict]:
        return [row for row in self.rows if row["status"] == "fail"]

    def verdict(self) -> str:
        return "pass" if not self.failed() else "fail"


def run(command, cwd, timeout=300, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def emit(report: dict, json_out: str | None) -> int:
    """Print the verdict and, when asked, write the same bytes to a file."""
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False)
    if json_out:
        Path(json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(json_out).write_text(text + "\n", encoding="utf-8")
    print(text)
    status = report.get("exitCode")
    if status is None:
        return EXIT_SETUP
    return int(status)


def setup_error(scenario: str, detail: str, json_out: str | None = None) -> int:
    return emit(
        {
            "scenario": scenario,
            "verdict": "setup-error",
            "exitCode": EXIT_SETUP,
            "checks": [],
            "detail": detail,
        },
        json_out,
    )


def build_report(scenario: str, sample: str, checks: Checks, extra: dict | None = None) -> dict:
    report = {
        "scenario": scenario,
        "sample": sample,
        "verdict": checks.verdict(),
        "exitCode": EXIT_PASS if checks.verdict() == "pass" else EXIT_FAIL,
        "checks": checks.rows,
        "failed": [row["id"] for row in checks.failed()],
    }
    if extra:
        report.update(extra)
    return report


def stderr_note() -> str:
    return f"python={sys.version.split()[0]} executable={sys.executable}"
