# -*- coding: utf-8 -*-
"""C4 取消场景的一次性驱动（由 `tests/test_agent_headless_cancel.py` 起子进程运行）。

为什么要单独一个进程：`GenerateConsoleCtrlEvent` 由控制台发起，而同一 pytest 进程在
同一会话里连发第二次 ctrl 事件时会被控制台的记账吞掉（实测：第一次到，第二次不到）。
这里每个场景由**一个干净的控制台进程**发起，与真实用户在控制台按 Ctrl+Break 同形：
信号发给真实的 headless 子进程，不是测试替身。

用法：``python -m tests.helpers.cancel_scenario <kind> <tmpdir>``
输出一行 JSON，包含 headless 事件、屏障证据及只读 durable 记录。
Windows 子进程在隔离的 ``APPDATA`` 下运行，不写用户目录。
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import pathlib
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time

REPO = pathlib.Path(__file__).resolve().parents[2]
WINDOWS = sys.platform.startswith("win")
SIGBREAK = getattr(signal, "SIGBREAK", None)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def write_script(tmp: pathlib.Path, turns: list[dict]) -> pathlib.Path:
    path = tmp / "harness-script.json"
    path.write_text(
        json.dumps(
            {
                "providerId": "test-scripted",
                "modelId": "test-model",
                "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
                "turns": turns,
            }
        ),
        encoding="utf-8",
    )
    return path


def spawn(tmp: pathlib.Path, script: pathlib.Path, approval: str = "allow") -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO)
    # 隔离：`Config` 的根取自 `APPDATA`（`_default_base`），所以这一行才是"不写用户
    # store"的开关；缺了它，剧本回合会被写进真实应用 store。
    env["APPDATA"] = str(tmp / "appdata")
    env["LOCALAPPDATA"] = str(tmp / "appdata")
    (tmp / "appdata").mkdir(parents=True, exist_ok=True)
    (tmp / "workspace").mkdir(parents=True, exist_ok=True)
    from pet.config import Config

    config = Config(base=tmp / "appdata", instance_id="")
    config.set("assistant_harness_args", ["--test-tools"])
    config.set("assistant_harness_root", str(tmp / "harness-store"))
    assert config.save(), "the isolated test config must be persisted"
    env.pop("DSH_PET_INSTANCE", None)
    argv = [
        sys.executable,
        "-m",
        "pet",
        "--agent",
        "跑一个很长的回合",
        "--workspace",
        str(tmp / "workspace"),
        "--json",
        "--harness",
        "--harness-script",
        str(script),
        "--harness-approval",
        approval,
    ]
    if "--verify" in os.environ.get("CANCEL_SCENARIO_ARGS", ""):
        pass
    extra = os.environ.get("CANCEL_SCENARIO_EXTRA", "").strip()
    if extra:
        argv.extend(extra.split())
    return subprocess.Popen(
        argv,
        cwd=str(tmp),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
    )


def read_durable(tmp: pathlib.Path) -> list[dict]:
    path = tmp / "harness-store" / "harness.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
        ready = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
        ).fetchone()
        if ready is None:
            return []
        return [json.loads(row[0]) for row in connection.execute(
            "SELECT envelope FROM events ORDER BY row_id"
        )]


def stdout_queue(process: subprocess.Popen) -> queue.Queue:
    lines = queue.Queue()

    def read() -> None:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                try:
                    lines.put(json.loads(line))
                except json.JSONDecodeError:
                    continue
        finally:
            lines.put(None)

    threading.Thread(target=read, daemon=True).start()
    return lines


def started_sleep(events: list[dict]) -> dict | None:
    calls = {
        event["payload"]["operationId"]
        for event in events
        if event.get("category") == "tool_call"
        and event["payload"].get("toolName") == "test.sleep"
    }
    return next((event for event in events
                 if event.get("category") == "operation_transition"
                 and event["payload"].get("operationId") in calls
                 and event["payload"].get("toState") == "started"), None)


def read_until(lines: queue.Queue, events: list[dict], predicate, deadline: float,
               *, tmp: pathlib.Path, tool: bool = False) -> dict:
    """屏障只认模型正文已到或指定工具的 durable started，不认受理/排队。"""
    while time.monotonic() < deadline:
        if tool:
            found = started_sleep(read_durable(tmp))
        else:
            found = next((event for event in events if predicate(event)), None)
        if found is not None:
            return found
        try:
            event = lines.get(timeout=min(0.05, max(0.001, deadline - time.monotonic())))
        except queue.Empty:
            continue
        if event is None:
            break
        events.append(event)
    raise SystemExit(
        "barrier never arrived; saw: " + ", ".join(str(e.get("type")) for e in events)
    )


def drain(process: subprocess.Popen, lines: queue.Queue, events: list[dict]) -> int:
    deadline = time.monotonic() + 180
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("headless stdout never closed")
        event = lines.get(timeout=remaining)
        if event is None:
            break
        events.append(event)
    return process.wait(timeout=max(0.001, deadline - time.monotonic()))


def send_ctrl_break(pid: int) -> None:
    if not (WINDOWS and SIGBREAK is not None):
        os.kill(pid, signal.SIGINT)
        return
    os.kill(pid, signal.CTRL_BREAK_EVENT)


def scenario(kind: str, tmp: pathlib.Path) -> dict:
    if kind == "provider":
        turns = [{"text": "这一轮本该慢慢说很多话", "finishReason": "stop",
                  "chunkChars": 1, "chunkDelayMs": 30000}]
        barrier = lambda event: event.get("type") == "text" and bool(event.get("text"))  # noqa: E731
    elif kind == "tool":
        turns = [
            {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 30000}}],
             "finishReason": "tool_use"},
            {"text": "不该到这里", "finishReason": "stop"},
        ]
        barrier = lambda event: event.get("type") == "tool_call"  # noqa: E731
    elif kind == "completed":
        turns = [{"text": "普通回答", "finishReason": "stop"}]
        barrier = None
    else:  # pragma: no cover - 参数错就是调用方错
        raise SystemExit(f"unknown scenario {kind!r}")

    process = spawn(tmp, write_script(tmp, turns))
    lines = stdout_queue(process)
    events: list[dict] = []
    barrier_event = None
    try:
        if barrier is None:
            code = drain(process, lines, events)
        else:
            barrier_event = read_until(
                lines, events, barrier, time.monotonic() + 120,
                tmp=tmp, tool=kind == "tool")
            if kind == "tool":
                # durable started 落库在工具处理器真正进入 test.sleep 之前一点点：
                # 留 300ms 有界沉降再发 CTRL_BREAK，避免信号落在准入间隙被判成 not_started
                time.sleep(0.3)
            send_ctrl_break(process.pid)
            code = drain(process, lines, events)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
    stderr = process.stderr.read() if process.stderr is not None else ""
    finished = [event for event in events if event.get("type") == "turn_finished"]
    record = [event for event in events if event.get("type") == "cancel_resolution"]
    return {
        "kind": kind,
        "exit": code,
        "barrier": barrier_event,
        "durable": read_durable(tmp),
        "traces": [event["trace"] for event in events if event.get("type") == "trace"],
        "texts": [event["text"] for event in events if event.get("type") == "text"],
        "records": record,
        "finished": finished,
        "kinds": [event.get("type") for event in events],
        "statuses": [event.get("text") for event in events if event.get("type") == "status"],
        "stopNote": any(
            "停止" in str(event.get("text") or "")
            for event in events
            if event.get("type") == "status"
        ),
        "record": record[0] if record else None,
        "errors": [
            event for event in events if event.get("type") == "error"
        ],
        "stderrTail": stderr[-400:],
        "tailAfterTerminal": [
            event.get("type")
            for event in events[events.index(finished[0]) + 1:] if finished
        ] if finished else [],
    }


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        raise SystemExit("usage: cancel_scenario <kind> <tmpdir>")
    kind = argv[0]
    tmp = pathlib.Path(argv[1]).resolve()
    tmp.mkdir(parents=True, exist_ok=True)
    print(json.dumps(scenario(kind, tmp), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
