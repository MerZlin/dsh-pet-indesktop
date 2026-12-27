"""Sample real Windows desktop facts once, without a window or input injection.

Run in an existing terminal: python -B scripts/probe_desktop_facts.py
Pass --show-title only when the foreground title is safe to print. This checks
native input to the passthrough policy; it does not toggle or verify click-through.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show-title", action="store_true", help="Print the foreground title")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pet import desktop_facts, platform_facts

    if not platform_facts.is_windows():
        print("Windows desktop required.", file=sys.stderr)
        return 2

    visibility = desktop_facts.get_cursor_visibility()
    idle_s = desktop_facts.get_system_idle_seconds()
    info = desktop_facts.foreground_window_info()
    print(f"cursor_visibility: {visibility}")
    print(f"system_idle_seconds: {idle_s:.3f} (0 also covers probe failure)")
    if info is None:
        print("foreground: no usable window")
    else:
        print(f"foreground_process: {info['process'] or '(unavailable)'}")
        print(f"foreground_rect: {info['rect']}")
        if args.show_title:
            print(f"foreground_title: {info['title']!r}")
    if visibility == "UNKNOWN" or not info or not info["process"]:
        print("Native sample inconclusive: cursor state or foreground process unavailable.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
