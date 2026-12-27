"""Check the Windows backend against PetCore's own runtime constants without loading pet."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from petcore.platform import fps
from scripts.verify_presentmon import format_human, inspect


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="source root or PyInstaller _internal directory")
    path = parser.parse_args().root.joinpath(*fps.BACKEND_RELATIVE_DIR, fps.BACKEND_EXE_NAME)
    report = inspect(path, fps.BACKEND_EXE_NAME, fps.REQUIRED_SHA256)
    failed = bool(report["problems"])
    print(format_human(report), file=sys.stderr if failed else sys.stdout)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
