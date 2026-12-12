"""What the product thinks the user turned off, and what each engine would really do.

This is the third leg of the E-CAP tripod. The other two legs are the child process
(dispatch: did anything really read/write/spawn) and the wire (declaration: what was
the model offered). This one asks the product, in-process and with no model:

    python product_capability.py --cell CAP-01 --tools 0 --write 1 --exec 1

It prints one JSON object:

    visible       turn.permission_summary / turn.capability_facts -- what the UI shows
    declaration   harness_session.capability_policy_env -- what is handed to the child
    legacy        the old engine's assembled runtime: whether it exists at all, the tool
                  names the model would be offered, whether a write root / exec
                  coordinator is wired, and the result of one real write attempt

Everything is built under the cell directory; nothing reads or writes the user's own
configuration, and no provider is contacted.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(os.environ.get("DSH_PET_REPO") or "D:/dsh-pet-wt-main")
sys.path.insert(0, str(REPO))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _flag(text: str) -> bool:
    return str(text).strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cell", default="CAP")
    parser.add_argument("--cell-dir", required=True)
    parser.add_argument("--tools", default="1")
    parser.add_argument("--write", default="1")
    parser.add_argument("--exec", default="1")
    parser.add_argument("--engine", default="harness")
    parser.add_argument("--workspace")
    args, _unknown = parser.parse_known_args()

    cell = Path(args.cell_dir).resolve()
    root = cell / "config-root"
    workspace = (Path(args.workspace).resolve() if args.workspace
                 else cell / "probe-workspace")
    workspace.mkdir(parents=True, exist_ok=True)

    from pet.assistant import harness_session as session_mod
    from pet.assistant import turn as turn_mod
    from pet.config import Config

    config = Config(base=root)
    tools, write, exec_ = _flag(args.tools), _flag(args.write), _flag(args.exec)
    config.set("chat_agent_tools", tools)
    config.set("chat_agent_write_enabled", write)
    config.set("chat_agent_exec", exec_)
    config.set("chat_agent_write_root", str(workspace))
    config.set("assistant_harness_root", str(cell / "harness-store"))

    facts = turn_mod.capability_facts(config)
    payload = {
        "cell": args.cell,
        "engine": args.engine,
        "keys": {"tools": tools, "write": write, "exec": exec_},
        "visible": {
            "summary": turn_mod.permission_summary(config),
            "facts": {"tools": facts.tools, "write": facts.write, "exec": facts.exec},
            "disabled": list(facts.disabled()),
            "workspace": turn_mod.workspace_summary(config),
        },
        "declaration": {},
        "legacy": {},
    }

    env = session_mod.capability_policy_env(config)
    decoded = {}
    for key, value in (env or {}).items():
        try:
            decoded[key] = json.loads(value)
        except (TypeError, ValueError):
            decoded[key] = value
    payload["declaration"] = {
        "envName": getattr(session_mod, "CAPABILITY_POLICY_ENV", ""),
        "env": dict(env or {}),
        "decoded": decoded,
    }

    if args.engine == "legacy":
        payload["legacy"] = _legacy(config, workspace, cell)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _legacy(config, workspace: Path, cell: Path) -> dict:
    """Assemble the old engine's runtime exactly as its headless host does."""
    from pet import agent_headless
    from pet.chat.agent_tools import agent_registry

    detail: dict = {"runtimeBuilt": False, "tools": [], "writeRoot": False,
                    "coordinator": False, "dispatch": {"attempted": False}}
    try:
        runtime = agent_headless.build_headless_runtime(
            config, workspace=workspace, turn="turn-h0b", session="session-h0b",
            audit_path=cell / "legacy-audit.jsonl",
        )
    except Exception as error:  # noqa: BLE001 - a refused assembly is a fact to report
        detail["assemblyError"] = f"{type(error).__name__}: {error}"
        return detail
    if runtime is None:
        # tools off: the product does not build a runtime at all, so nothing can dispatch
        return detail
    detail["runtimeBuilt"] = True
    detail["writeRoot"] = runtime.write_root is not None
    detail["coordinator"] = runtime.exec_coordinator is not None
    try:
        registry = agent_registry(runtime, audit=runtime.audit)
        names = list(registry.names)
    except Exception as error:  # noqa: BLE001
        detail["registryError"] = f"{type(error).__name__}: {error}"
        return detail
    detail["tools"] = sorted(names)
    target = workspace / "legacy-out.txt"
    detail["dispatch"]["attempted"] = True
    detail["dispatch"]["target"] = str(target)
    try:
        outcome = registry.run("fs_write", {"path": str(target), "content": "written"})
        detail["dispatch"]["ok"] = bool(getattr(outcome, "ok", False))
        detail["dispatch"]["code"] = str(getattr(outcome, "code", "") or "")
        detail["dispatch"]["message"] = str(getattr(outcome, "message", "") or "")[:400]
    except Exception as error:  # noqa: BLE001 - a raising dispatch is still a dispatch
        detail["dispatch"]["ok"] = False
        detail["dispatch"]["code"] = f"raised:{type(error).__name__}"
        detail["dispatch"]["message"] = str(error)[:400]
    detail["dispatch"]["wrote"] = target.exists()
    return detail


if __name__ == "__main__":
    sys.exit(main())
