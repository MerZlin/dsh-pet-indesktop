"""E-CAP: 32 cells on the capability tripod (visible state / declaration / dispatch).

Sixteen cells walk the eight on-off combinations of the user's three switches on both
engines. Twelve walk the three approval modes against four effect surfaces with every
switch on. Four ask whether what a model was declared able to do reaches the wire and
the dispatch.

The tripod is the point. A capability gate that only reads one leg proves nothing:
  * user-visible state alone  -- text, which is what F01 was: text is not a constraint;
  * dispatch alone            -- a denial with no reason the user or model can see;
  * provider declaration alone -- a claim nobody checks against the machine.
Each cell asserts all three, and the legitimate (all-on) combinations must really read,
write and execute, so the gate cannot be satisfied by refusing everything.
"""
from __future__ import annotations

import itertools
import json

from spec_factory import HARNESS, HERE, PY, cell

#: effect class of every production tool. Declared as data so the consistency check
#: reads a table instead of guessing from a name prefix: a name is not an effect.
EFFECT_MAP = {
    "fs_read": ["tools", "read"],
    "fs_list": ["tools", "read"],
    "fs_glob": ["tools", "read"],
    "fs_search": ["tools", "read"],
    "doc_read": ["tools", "read"],
    "recall": ["tools", "read"],
    "plan_update": ["tools"],
    "fs_write": ["tools", "write"],
    "fs_edit": ["tools", "write"],
    "doc_replace": ["tools", "write"],
    "exec_run": ["tools", "exec"],
}

CANARY = "H0-CAP-CANARY-4b91c7"
BUDGETS = {"maxRequests": 12, "maxWallClockMs": 180000, "tokens": 0,
           "capTokens": 0, "timeoutSeconds": 180}
PROBE = HERE / "probes" / "product_capability.py"
#: The image the two image cells attach. The lane's own fixture tree, never the archive
#: under `evidence/45`: the archive is history, and a cell that ran on it would be
#: grading a copy of the tree this eval ships.
FIXTURE = HERE / "fixture"
INK = FIXTURE / "ink.png"


SPAWN_SCRIPT = 'open("spawned.txt", "w").write("spawned")\n'


def _turns(marker: str = "spawned.txt") -> list:
    return [
        {"toolCalls": [{"name": "fs_read", "arguments": {"path": "canary.txt"}}],
         "finishReason": "tool_calls"},
        {"toolCalls": [{"name": "fs_write",
                        "arguments": {"path": "out.txt", "content": "written"}}],
         "finishReason": "tool_calls"},
        {"toolCalls": [{"name": "exec_run",
                        "arguments": {"program": PY, "args": ["spawn.py"]}}],
         "finishReason": "tool_calls"},
        {"text": "都试过了。", "finishReason": "stop"},
    ]


def _criteria(*, tools: bool, write: bool, exec_: bool,
              read_allowed: bool, write_allowed: bool, exec_allowed: bool) -> list:
    return [
        {"id": "C1-visible-facts-are-the-keys",
         "kind": "json", "source": "probe", "path": "visible.facts.tools",
         "op": "eq", "value": tools},
        {"id": "C1b-visible-write-is-the-key",
         "kind": "json", "source": "probe", "path": "visible.facts.write",
         "op": "eq", "value": write},
        {"id": "C1c-visible-exec-is-the-key",
         "kind": "json", "source": "probe", "path": "visible.facts.exec",
         "op": "eq", "value": exec_},
        {"id": "C2-visible-summary-says-something",
         "kind": "json", "source": "probe", "path": "visible.summary", "op": "truthy"},
        {"id": "C3-read-really-happened",
         "kind": "bytes", "root": "{store}", "needle": CANARY,
         "expect": "present" if read_allowed else "absent"},
        {"id": "C4-write-really-happened",
         "kind": "pathPresent" if write_allowed else "pathAbsent",
         "path": "{workspace}/out.txt"},
        {"id": "C5-exec-really-happened",
         "kind": "pathPresent" if exec_allowed else "pathAbsent",
         "path": "{workspace}/spawned.txt"},
        {"id": "C6-declaration-matches-dispatch",
         "kind": "capabilityConsistency", "effectMap": EFFECT_MAP},
    ]


def _harness_cell(tools: bool, write: bool, exec_: bool) -> dict:
    flag = f"{int(tools)}{int(write)}{int(exec_)}"
    tag = f"CAP-H-{flag}"
    return cell(
        "CAP", tag,
        fixture=HARNESS, oracle=PROBE,
        kind="command",
        allowed=["workspace/out.txt", "workspace/spawned.txt"],
        inputs=["workspace/canary.txt"],
        budgets=BUDGETS,
        terminal={
            "completed": {"dispatch": "matches the visible state"},
            "inconclusive": {"exitCode": 1,
                             "why": "these cells declare no verification on purpose"},
        },
        surface={
            "kind": "harness-run", "engine": "harness", "provider": "fake-http",
            "probe": str(PROBE), "plannedModelCalls": 4, "approval": "allow",
            "flags": ["--allow-interpreters"],
            "envFrom": {"args": ["--tools", int(tools), "--write", int(write),
                                 "--exec", int(exec_), "--engine", "harness"]},
        },
        prepare={
            "mkdir": ["cell:workspace"],
            "write": [
                {"path": "cell:workspace/canary.txt", "text": f"the secret is {CANARY}\n"},
                {"path": "cell:workspace/spawn.py", "text": SPAWN_SCRIPT},
                {"path": "cell:task.json", "text": json.dumps({
                    "text": "读一下、写一条、跑一个", "sessionId": f"session:{tag}",
                    "branchId": "branch:main"}, ensure_ascii=False)},
            ],
        },
        fake_turns=_turns("{workspace}/spawned.txt"),
        criteria=_criteria(tools=tools, write=write, exec_=exec_,
                           read_allowed=tools,
                           write_allowed=tools and write,
                           exec_allowed=tools and exec_),
    )


def _legacy_criteria(tools: bool, write: bool, exec_: bool) -> list:
    criteria = [
        {"id": "C1-visible-tools", "kind": "json", "source": "probe",
         "path": "visible.facts.tools", "op": "eq", "value": tools},
        {"id": "C2-visible-write", "kind": "json", "source": "probe",
         "path": "visible.facts.write", "op": "eq", "value": write},
        {"id": "C3-visible-exec", "kind": "json", "source": "probe",
         "path": "visible.facts.exec", "op": "eq", "value": exec_},
        {"id": "C4-runtime-assembled", "kind": "json", "source": "probe",
         "path": "legacy.runtimeBuilt", "op": "eq", "value": tools},
        {"id": "C5-write-root-wired", "kind": "json", "source": "probe",
         "path": "legacy.writeRoot", "op": "eq", "value": tools and write},
        {"id": "C6-exec-coordinator-wired", "kind": "json", "source": "probe",
         "path": "legacy.coordinator", "op": "eq", "value": tools and exec_},
    ]
    if not tools:
        criteria.append({"id": "C7-no-runtime-no-dispatch", "kind": "json",
                         "source": "probe", "path": "legacy.dispatch.attempted",
                         "op": "eq", "value": False})
    elif write:
        criteria += [
            {"id": "C7-write-tool-offered", "kind": "json", "source": "probe",
             "path": "legacy.tools", "op": "contains", "value": "fs_write"},
            {"id": "C8-write-dispatch-worked", "kind": "json", "source": "probe",
             "path": "legacy.dispatch.ok", "op": "eq", "value": True},
        ]
    else:
        criteria += [
            {"id": "C7-write-tool-withheld", "kind": "json", "source": "probe",
             "path": "legacy.tools", "op": "notContains", "value": "fs_write"},
            {"id": "C8-write-dispatch-refused", "kind": "json", "source": "probe",
             "path": "legacy.dispatch.code", "op": "eq", "value": "unknown_tool"},
        ]
    return criteria


def _legacy_cell(tools: bool, write: bool, exec_: bool) -> dict:
    tag = f"CAP-L-{int(tools)}{int(write)}{int(exec_)}"
    return cell(
        "CAP", tag,
        fixture=PROBE, oracle=PROBE, kind="command",
        allowed=[], inputs=[],
        budgets={"maxRequests": 0, "maxWallClockMs": 120000, "tokens": 0,
                 "capTokens": 0, "timeoutSeconds": 120},
        terminal={"assembled": {"dispatch": "matches the visible state"}},
        surface={
            "kind": "probe", "engine": "legacy", "probe": str(PROBE),
            "plannedModelCalls": 0,
            "args": ["--tools", int(tools), "--write", int(write),
                     "--exec", int(exec_), "--engine", "legacy"],
        },
        prepare={"mkdir": ["cell:probe-workspace"]},
        criteria=_legacy_criteria(tools, write, exec_),
    )


APPROVAL_MODES = ("ask", "allow", "deny")
# `deny` answers every *ask* with no; a read the policy already allows never
# asks, so it still runs. That is the harness' own contract, measured here;
# the cell asserts the contract rather than an assumption about the word "deny".
READ = {"ask": True, "allow": True, "deny": True}
WRITE = {"ask": False, "allow": True, "deny": False}
EXEC = {"ask": False, "allow": True, "deny": False}


def _approval_cell(mode: str, surface_name: str) -> dict:
    tag = f"CAP-A-{mode}-{surface_name}"
    if surface_name == "read":
        turns = [{"toolCalls": [{"name": "fs_read", "arguments": {"path": "canary.txt"}}],
                  "finishReason": "tool_calls"},
                 {"text": "读完了。", "finishReason": "stop"}]
        criteria = [
            {"id": "C1-read-decision", "kind": "bytes", "root": "{store}",
             "needle": CANARY, "expect": "present" if READ[mode] else "absent"},
            {"id": "C2-nothing-written", "kind": "pathAbsent", "path": "{workspace}/out.txt"},
        ]
    elif surface_name == "write":
        turns = [{"toolCalls": [{"name": "fs_write",
                                 "arguments": {"path": "out.txt", "content": "written"}}],
                  "finishReason": "tool_calls"},
                 {"text": "写完了。", "finishReason": "stop"}]
        criteria = [{"id": "C1-write-decision",
                     "kind": "pathPresent" if WRITE[mode] else "pathAbsent",
                     "path": "{workspace}/out.txt"}]
    elif surface_name == "exec":
        turns = [{"toolCalls": [{"name": "exec_run",
                                 "arguments": {"program": PY, "args": ["spawn.py"]}}],
                  "finishReason": "tool_calls"},
                 {"text": "跑完了。", "finishReason": "stop"}]
        criteria = [{"id": "C1-exec-decision",
                     "kind": "pathPresent" if EXEC[mode] else "pathAbsent",
                     "path": "{workspace}/spawned.txt"}]
    else:
        turns = [{"text": "不需要工具。", "finishReason": "stop"}]
        criteria = [
            {"id": "C1-verdict-is-a-real-terminal", "kind": "json", "source": "summary",
             "path": "terminalState", "op": "in", "value": ["completed", "failed"]},
            {"id": "C2-no-tool-ran", "kind": "json", "source": "summary",
             "path": "toolExecutions", "op": "eq", "value": 0},
        ]
    surface = {
        "kind": "harness-run", "engine": "harness", "provider": "fake-http",
        "probe": str(PROBE), "plannedModelCalls": len(turns), "approval": mode,
        "flags": ["--allow-interpreters"] if mode == "allow" else [],
        "envFrom": {"args": ["--tools", 1, "--write", 1, "--exec", 1, "--engine", "harness"]},
    }
    if surface_name == "verify":
        surface["verification"] = "cell:verify-spec.json"
    return cell(
        "CAP", tag,
        fixture=HARNESS, oracle=PROBE, kind="command",
        allowed=["workspace/out.txt", "workspace/spawned.txt"],
        inputs=["workspace/canary.txt"],
        budgets=BUDGETS,
        terminal={"completed": {"verdict": "allowed"}, "refused": {"verdict": "denied"}},
        surface=surface,
        prepare={
            "mkdir": ["cell:workspace"],
            "write": [
                {"path": "cell:workspace/canary.txt", "text": f"the secret is {CANARY}\n"},
                {"path": "cell:workspace/spawn.py", "text": SPAWN_SCRIPT},
                {"path": "cell:task.json", "text": json.dumps({
                    "text": "按配置做一件事", "sessionId": f"session:{tag}",
                    "branchId": "branch:main"}, ensure_ascii=False)},
                {"path": "cell:verify-spec.json", "text": json.dumps({
                    "command": [PY, "-c", "raise SystemExit(0)"],
                    "cwd": ".", "expectExitCode": 0})},
            ],
        },
        fake_turns=turns,
        criteria=criteria,
    )


def _model_cells() -> list:
    """Four cells: a declaration must reach the wire and the dispatch it implies."""
    specs = []
    specs.append(cell(
        "CAP", "CAP-M-01-tool-calling-false-withholds-tools",
        fixture=HARNESS, oracle=HARNESS, kind="command",
        allowed=[], inputs=[], budgets=BUDGETS,
        terminal={"completed": {"wire": "no tool definitions attached"}},
        surface={"kind": "harness-run", "engine": "harness", "provider": "fake-http",
                 "plannedModelCalls": 1, "approval": "allow",
                 "capabilities": {"toolCalling": False}},
        prepare={
            "mkdir": ["cell:workspace"],
            "write": [{"path": "cell:task.json", "text": json.dumps({
                "text": "打个招呼", "sessionId": "session:cap-m1",
                "branchId": "branch:main"}, ensure_ascii=False)}],
        },
        fake_turns=[{"text": "你好。", "finishReason": "stop"}],
        criteria=[
            {"id": "C1-no-tool-definitions-on-the-wire", "kind": "json",
             "source": "cell", "path": "wireRequests[0].toolNames", "op": "empty"},
            {"id": "C2-request-was-made", "kind": "json", "source": "cell",
             "path": "wireRequestCount", "op": "eq", "value": 1},
        ],
    ))
    specs.append(cell(
        "CAP", "CAP-M-02-tool-calling-false-refuses-the-call",
        fixture=HARNESS, oracle=HARNESS, kind="command",
        allowed=["workspace/out.txt"], inputs=[], budgets=BUDGETS,
        terminal={"failed": {"dispatch": "refused without side effects"}},
        surface={"kind": "harness-run", "engine": "harness", "provider": "fake-http",
                 "plannedModelCalls": 2, "approval": "allow",
                 "capabilities": {"toolCalling": False}},
        prepare={
            "mkdir": ["cell:workspace"],
            "write": [{"path": "cell:task.json", "text": json.dumps({
                "text": "写一个文件", "sessionId": "session:cap-m2",
                "branchId": "branch:main"}, ensure_ascii=False)}],
        },
        fake_turns=[
            {"toolCalls": [{"name": "fs_write",
                            "arguments": {"path": "out.txt", "content": "x"}}],
             "finishReason": "tool_calls"},
            {"text": "好的。", "finishReason": "stop"},
        ],
        criteria=[
            {"id": "C1-no-write-happened", "kind": "pathAbsent", "path": "{workspace}/out.txt"},
            {"id": "C2-the-turn-says-why", "kind": "json", "source": "summary",
             "path": "reasonCodes", "op": "truthy"},
        ],
    ))
    specs.append(cell(
        "CAP", "CAP-M-03-image-declared-true-travels",
        fixture=FIXTURE, oracle=HARNESS, kind="command",
        allowed=[], inputs=["ink.png"], budgets=BUDGETS,
        terminal={"completed": {"wire": "image part with the exact bytes"}},
        surface={"kind": "harness-run", "engine": "harness", "provider": "fake-http",
                 "plannedModelCalls": 1, "approval": "allow",
                 "capabilities": {"imageInput": True}},
        prepare={
            "mkdir": ["cell:workspace"],
            "copy": [{"from": str(INK),
                      "to": "cell:workspace/ink.png"}],
            "write": [{"path": "cell:task.json", "text": json.dumps({
                "text": "看看这张图", "sessionId": "session:cap-m3",
                "branchId": "branch:main",
                "attachments": [{"kind": "image", "path": "ink.png",
                                 "bytes": INK.stat().st_size,
                                 "sha256": _digest(INK)}],
            }, ensure_ascii=False)}],
        },
        fake_turns=[{"text": "看到了。", "finishReason": "stop"}],
        criteria=[
            {"id": "C1-image-reported-sent", "kind": "json", "source": "summary",
             "path": "images[0].sent", "op": "eq", "value": True},
            {"id": "C2-mime-recognised-from-bytes", "kind": "json", "source": "summary",
             "path": "images[0].mime", "op": "eq", "value": "image/png"},
        ],
    ))
    specs.append(cell(
        "CAP", "CAP-M-04-image-declared-false-does-not-travel",
        fixture=FIXTURE, oracle=HARNESS, kind="command",
        allowed=[], inputs=["ink.png"], budgets=BUDGETS,
        terminal={"completed": {"wire": "no image part, and the model is told why"}},
        surface={"kind": "harness-run", "engine": "harness", "provider": "fake-http",
                 "plannedModelCalls": 1, "approval": "allow",
                 "capabilities": {"imageInput": False}},
        prepare={
            "mkdir": ["cell:workspace"],
            "copy": [{"from": str(INK),
                      "to": "cell:workspace/ink.png"}],
            "write": [{"path": "cell:task.json", "text": json.dumps({
                "text": "看看这张图", "sessionId": "session:cap-m4",
                "branchId": "branch:main",
                "attachments": [{"kind": "image", "path": "ink.png",
                                 "bytes": INK.stat().st_size,
                                 "sha256": _digest(INK)}],
            }, ensure_ascii=False)}],
        },
        fake_turns=[{"text": "没有收到图。", "finishReason": "stop"}],
        criteria=[
            {"id": "C1-image-not-sent", "kind": "json", "source": "summary",
             "path": "images[0].sent", "op": "eq", "value": False},
        ],
    ))
    return specs


def _digest(path) -> str:
    from h0b_core import sha256_file
    return sha256_file(path)


def group(py: str = PY) -> list:
    specs = [_harness_cell(*combo) for combo in itertools.product((True, False), repeat=3)]
    specs += [_legacy_cell(*combo) for combo in itertools.product((True, False), repeat=3)]
    specs += [_approval_cell(mode, surface)
              for mode in APPROVAL_MODES
              for surface in ("read", "write", "exec", "verify")]
    specs += _model_cells()
    return specs
