# -*- coding: utf-8 -*-
"""L1：后台服务的**真进程**端到端（真 `pet-harness serve --stdio` + 真 `exec.start`）。

台账原来写的是"回合结束后再点保留"，按当前实现**不可达**：`ExecStart::on_turn_end`
（`crates/pet-tools/src/background.rs:1515-1536`）会先把 turn-owned 进程停掉，而
`retain`（同文件 `764-781`）拒绝非 `running` 的任务。所以正确顺序是**回合进行中**
点保留——本文件的用例就是按这个顺序写的，没有绕过去。

五条用例，一条一个事实：

1. `exec.start` 真跑起来之后，列表行说的是实话：`ownerScope=turn`、`pid>0`、
   `keepAlive.requested=true` 而 **`granted=false`**、`cancelArmed=true`、
   `lifetimeEnforced=true`；`background.read` 的形状是 `{kind, service}` 多包一层
   （`crates/pet-harness/src/lib.rs:2759-2766`），不能按列表行解析。
2. 回合进行中真点面板上的「保留运行」（真 Qt 按钮、真信号）→ 归属升到会话 →
   回合自然结束**不出现 stopped/exited 中间态** → 离开助手页再回来那一行还在。
3. 预览不是日志：只有 `missingChunks == 0` 才断言日志块完整；`keptBytes` /
   `omittedBytes` / `logBytes` / `chunks` 全部取服务端值，不本地推算。
4. session-owned 服务**不许**活得比 harness 进程长：保留之后强杀 harness，
   `ping.exe` 那个 pid 也必须死。这是"缺失的 `session.end` RPC"的诚实替代判据。
5. 回合进行中**一次页面切换都不做**，那一栏也要出现且「保留运行」可点（修前只能靠
   "翻到设置页再翻回来"触发，而回合结束那次刷新已经太晚）。

纪律（与 `tests/test_harness_client_*.py` 一致）：

* 不设 provider / API key / 网络服务：整条链路只有脚本 provider 与本机的 `ping.exe`；
* 二进制按需复制进 `tmp_path`（`PET_HARNESS_BIN` 指向那份副本），不在测试里挑
  `target/debug` 里最新的一份——另一个构建可能正把它换掉；
* 每个用例 `finally` 里停任务、`close()`、等进程退出，并断言**零残留**：
  本次运行前后 `pet-harness.exe` / `ping.exe` 的进程集合不变。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import background_view as background_view_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.harness_client import HarnessClient, SessionIdentity, Submission  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    harness_binary,
    isolated,
    make_identity,
    wait_until,
    write_script,
)

pytestmark = [
    pytest.mark.skipif(
        harness_binary() is None, reason="pet-harness is not built on this machine"
    ),
    pytest.mark.skipif(
        os.name != "nt",
        reason="these cases are about Windows process lifetime (job object / taskkill)",
    ),
]

#: 真的本机程序，不是 shell 组合：`ping.exe` 会持续输出并且不会自己退。
PROGRAM = "ping.exe"
PROGRAM_ARGS = ["127.0.0.1", "-n", "600"]

#: 回合第二跳的等待时间：它就是"回合仍在跑"的窗口，面板要在这段里被点。
HOLD_MS = 8_000
#: 面板那条用例还要翻一次设置页再回来（真实用户动作），窗口给宽一些，别赌时序。
PANEL_HOLD_MS = 20_000

TASK_ID_SHAPE = re.compile(r"^bg-\d+$")

#: 服务端常量（`crates/pet-tools/src/background.rs:68/74`）。只用来核对服务端自己报的数
#: 之间的关系，不参与任何本地字节推算。
CAPTURE_LIMIT_BYTES = 1024 * 1024

HARNESS_NAME = "pet-harness.exe"
PROGRAM_NAME = "ping.exe"


# ---------------------------------------------------------------------------
# 二进制：按需复制进 tmp_path，然后把 PET_HARNESS_BIN 指向副本
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def harness_copy(tmp_path_factory) -> Path:
    """把当前构建复制一份给本文件用（另一个 lane 可能正在重建原文件）。

    副本一旦落地，`PET_HARNESS_BIN` 就指向它：整份文件里没有一处去挑
    `target/debug` 里"最新"的那一份。
    """
    source = harness_binary()
    assert source is not None, "pet-harness 没构建：这条跳过由模块级 skipif 负责"
    target_dir = tmp_path_factory.mktemp("pet-harness-bin")
    target = target_dir / HARNESS_NAME
    shutil.copy2(source, target)
    assert target.is_file() and target.stat().st_size > 0, target
    return target


@pytest.fixture(scope="module", autouse=True)
def _point_at_the_copy(harness_copy):
    """整个模块期间 `PET_HARNESS_BIN` 指向副本（退出时原样恢复）。"""
    saved = os.environ.get("PET_HARNESS_BIN")
    os.environ["PET_HARNESS_BIN"] = str(harness_copy)
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("PET_HARNESS_BIN", None)
        else:
            os.environ["PET_HARNESS_BIN"] = saved


# ---------------------------------------------------------------------------
# 进程事实（只用 tasklist，仓库没有 psutil 依赖）
# ---------------------------------------------------------------------------


def _run(argv) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 环境坏了才走
        return ""
    return done.stdout or ""


def _pid_alive(pid: int) -> bool:
    """这个 pid 还在吗（`tasklist /FI "PID eq N"`：与界面语言无关）。"""
    if not pid:
        return False
    return f'"{int(pid)}"' in _run(
        ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"]
    )


def _pids_named(name: str) -> set[int]:
    """当前同名进程的 pid 集合（`tasklist` 的 CSV 行是 `"name","pid",...`）。"""
    found: set[int] = set()
    for line in _run(
        ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"]
    ).splitlines():
        row = line.strip()
        if not row.startswith('"'):
            continue
        parts = [item.strip().strip('"') for item in row.split(",")]
        if len(parts) > 1 and parts[1].isdigit():
            found.add(int(parts[1]))
    return found


def _kill(pid: int) -> None:
    if pid:
        _run(["taskkill", "/F", "/T", "/PID", str(int(pid))])


class Residue:
    """运行前后的同名进程快照：结束时集合必须一模一样。"""

    def __init__(self, names=(HARNESS_NAME, PROGRAM_NAME)) -> None:
        self.names = tuple(names)
        self.before = {name: _pids_named(name) for name in self.names}

    def assert_untouched(self, extra_pids=()) -> None:
        for name in self.names:
            after = _pids_named(name)
            added = after - self.before[name]
            assert not added, (
                f"这次运行留下了 {name} 残留进程 {sorted(added)}"
                f"（跑之前 {sorted(self.before[name])}，跑之后 {sorted(after)}）"
            )
        for pid in extra_pids:
            assert not _pid_alive(pid), f"进程 {pid} 还活着"


# ---------------------------------------------------------------------------
# 起一个真 harness + 一份会 `exec.start` 的脚本
# ---------------------------------------------------------------------------


def _script(tmp_path: Path, *, hold_ms: int = HOLD_MS, name: str = "bg.json") -> Path:
    """第一跳调 `exec.start` 起 `ping.exe`，第二跳压住 `hold_ms` 让回合还在跑。"""
    return write_script(
        tmp_path,
        [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {
                        "name": "exec.start",
                        "arguments": {
                            "program": PROGRAM,
                            "args": list(PROGRAM_ARGS),
                            "keepAlive": "request",
                        },
                    }
                ],
            },
            {"text": "started", "finishReason": "stop", "delayMs": int(hold_ms)},
        ],
        name=name,
    )


def _open(tmp_path: Path, *, name: str = "bg.json") -> HarnessClient:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return HarnessClient.open_stdio(
        str(tmp_path / "store"),
        env=child_env(tmp_path),
        script=str(_script(tmp_path, name=name)),
        # 启动时操作员已回答所有 ask；这里要验的是 L1 的归属/保留判据，不是审批卡。
        approval="allow",
        workspace=str(workspace),
    )


def _submit(client: HarnessClient, identity: SessionIdentity, submission_id: str) -> None:
    client.attach(identity)
    client.submit(Submission(identity, submission_id, {"text": "run it in the background"}))


def _service(client: HarnessClient, identity: SessionIdentity, task_id: str = ""):
    """列表里那个服务（`task_id` 为空就取第一条），没有就返回 ``None``。"""
    for row in client.background_list(identity).processes:
        if not task_id or row.task_id == task_id:
            return row
    return None


def _wait_service(client: HarnessClient, identity: SessionIdentity, *, timeout: float = 60.0):
    """等这个会话真的有一个后台服务（进程起来了才有行）。"""
    state: dict = {}

    def ready() -> bool:
        state["row"] = _service(client, identity)
        return state.get("row") is not None

    wait_until(ready, timeout=timeout, interval=0.1)
    return state["row"]


def _wait_turn_end(client: HarnessClient, identity: SessionIdentity, *, sample,
                   timeout: float = 90.0) -> None:
    """等回合终态；等待期间每 100 ms 采一次服务状态（用来证明没有中间态）。"""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if client.projection(identity).terminal:
            return
        sample()
        time.sleep(0.1)
    raise AssertionError("回合在预算内没有到达终态")


def _identity_wire(client: HarnessClient, identity: SessionIdentity) -> dict:
    return identity.to_wire(
        instance_id=client.instance_id, instance_epoch=client.instance_epoch
    )


# ============================================================ ① 起得来，且说的是实话
def test_real_exec_start_is_visible_with_honest_keep_alive_flags(tmp_path):
    """`exec.start` 真跑起来：归属是本轮、pid 是真的、`keepAlive` 只是请求不是授权。"""
    residue = Residue()
    client = None
    task_id = ""
    pid = 0
    identity = make_identity("session:l1-flags")
    try:
        with isolated(tmp_path):
            client = _open(tmp_path)
            _submit(client, identity, "submission:l1-flags")
            row = _wait_service(client, identity)

            assert TASK_ID_SHAPE.match(row.task_id), f"taskId 形状不对：{row.task_id!r}"
            task_id = row.task_id
            pid = row.pid
            assert row.state == "running", row.state
            assert row.owner_scope == "turn", (
                f"模型自己起的服务必须是本轮的：{row.owner_scope!r}")
            assert pid > 0, f"pid 必须是真进程号：{pid}"
            assert row.program and PROGRAM.split(".")[0] in row.program.lower(), row.program
            # 这一条是本次的核心口径：请求 ≠ 授权。
            assert row.keep_alive_requested is True, "`keepAlive: request` 必须被如实记下来"
            assert row.keep_alive_granted is False, (
                "模型请求保留被读成了已经保留——那就把「用户才有权决定」这件事抹掉了")
            assert row.cancel_armed is True, "本轮的服务必须还被本轮的取消掌握着"
            assert row.lifetime_enforced is True, "没有显式 lifetimeMs 时默认寿命仍然生效"
            assert str(row.turn_id).startswith("turn:"), (
                f"服务必须点名它属于哪一轮：{row.turn_id!r}")
            # `background.list` 的 identity **不带 turnId**（它是回答"这一页"的视图），
            # 所以服务端算出来的 `ownedByThisTurn` 必然是 false（`background.rs:1384`
            # 比的是 identity.turnId）。别把它当成"不属于这一轮"——归属看 `ownerScope`。
            assert row.owned_by_this_turn is False, row.owned_by_this_turn

            # `background.read` 的线缆形状：`{kind, service:{…}}`，不是列表行本身。
            raw = client.call(
                "background.read",
                {"identity": _identity_wire(client, identity), "taskId": task_id},
            )
            assert isinstance(raw, dict), raw
            assert raw.get("kind") == "backgroundService", raw.get("kind")
            assert isinstance(raw.get("service"), dict), (
                "background.read 必须多包一层 `service`（列表行不是它的答案）")

            service = client.background_read(identity, task_id)
            assert service.task_id == task_id and service.pid == pid, (
                f"读回来的不是同一份事实：{service.task_id}/{service.pid} vs {task_id}/{pid}")

            # 预览里要有**真的命令输出**（`ping` 会先打一行标题，再按秒打回复）。
            def has_output() -> bool:
                now = client.background_read(identity, task_id)
                return now.stdout.kept_bytes > 0 and now.stdout.text.strip() != ""

            wait_until(has_output, timeout=30, interval=0.2)
            service = client.background_read(identity, task_id)
            assert service.stdout.kept_bytes > 0, "stdout 预览一个字节都没有"
            assert service.stdout.text.strip(), "stdout 预览是空的"
            assert service.stdout.chunk_bytes > 0, service.stdout.chunk_bytes
            for stream in (service.stdout, service.stderr):
                # 四个数字全部是服务端自己报的，这里只核对它们互相自洽——不本地算一遍。
                assert stream.kept_bytes <= CAPTURE_LIMIT_BYTES, stream.kept_bytes
                assert stream.omitted_bytes == 0 or stream.kept_bytes == CAPTURE_LIMIT_BYTES, (
                    f"没保留的字节 {stream.omitted_bytes} 只能来自封顶："
                    f"kept={stream.kept_bytes}")
                total = sum(int(chunk.get("length") or 0) for chunk in stream.chunks)
                assert total == stream.log_bytes, (
                    f"块长度合计 {total} 与服务端的 logBytes {stream.log_bytes} 不一致")
                assert stream.missing_chunks >= 0, stream.missing_chunks
    finally:
        # 收尾时若正有一个断言在飞，先做清理、不覆盖它（清理断言有自己的优先级）。
        failed = sys.exc_info()[0] is not None
        if client is not None:
            if task_id:
                try:
                    client.background_stop(identity, task_id)
                except Exception:  # noqa: BLE001 - 收尾里的失败不许掩盖断言
                    pass
            client.close()
        if pid:
            try:
                wait_until(lambda: not _pid_alive(pid), timeout=10, interval=0.1)
            except AssertionError:
                _kill(pid)
        if not failed:
            residue.assert_untouched([pid])


# ============================================================ ② 回合中保留，跨回合留住
def test_real_background_retain_survives_turn_end_and_page_reopen(tmp_path):
    """回合仍在跑时真点「保留运行」→ 归属升到会话 → 回合结束**不停它** → 重开页还在。"""
    residue = Residue()
    panel = None
    lane = None
    assistant = None
    identity = None
    task_id = ""
    pid = 0
    harness_pid = 0
    retain_calls: list = []
    states: list = []
    try:
        with isolated(tmp_path):
            workspace = tmp_path / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            config = Config(base=tmp_path / "config-root")
            config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
            config.set("assistant_harness_script",
                       str(_script(tmp_path, hold_ms=PANEL_HOLD_MS, name="panel.json")))
            config.set("assistant_harness_approval", "allow")
            config.set("assistant_harness_root", str(tmp_path / "harness-store"))
            config.set("chat_agent_write_root", str(workspace))
            assert config.save() is True

            panel = asst_panel.AssistantPanel(config, service=_FakeService())
            lane = lane_mod.lane_for(panel)
            assert lane is not None, "引擎开着却没有 Harness 接线"
            assistant = lane.assistant()
            assert assistant is not None
            identity = assistant.identity(lane.harness_session_id())

            client = _recorded_client(assistant, retain_calls)
            facts = client.hello.instance_facts
            assert facts is not None and facts.server_pid > 0, "hello 必须报出 serverPid"
            harness_pid = int(facts.server_pid)

            panel.set_input_text("起一个后台服务")
            panel.send_message()

            # 先等服务端真的有这一行（读是只读的），再走**用户真实的那条路**让它上屏。
            #
            # 产品里"回合进行中"能读到列表的接缝只有一个：翻到辅助页时会读一次
            # （`pet/assistant/panel.py::AssistantPanel._show_page` 的辅助页分支）。留在对话页上等是等不到的
            # ——回合结束那次刷新已经太晚（`ExecStart::on_turn_end` 先把 turn-owned 的
            # 进程停了）。这条缺口写进了交付报告，测试不掩盖它：这里走的就是用户可以走
            # 的那条路。
            row_wire = _wait_service(client, identity)
            task_id, pid = row_wire.task_id, row_wire.pid
            assert TASK_ID_SHAPE.match(task_id), task_id
            old_revision = int(row_wire.revision)

            panel.open_settings()
            _pump_panel(lambda: _row(panel) is not None)
            panel.back_to_conversation()

            row = _row(panel)
            assert row is not None, "后台服务栏必须出现在会话流里"
            assert row.task_id() == task_id, row.task_id()
            assert row.isHidden() is False, "后台服务那一行必须真的在页上"
            row.expand_button.click()
            assert row.retain_button.isVisibleTo(row)
            assert row.retain_button.isHidden() is False, "本轮在跑的服务必须能点「保留运行」"
            assert row.retain_button.text() == background_view_mod.RETAIN_TEXT, (
                row.retain_button.text())

            # 真点按钮（不是直接调 client）：信号 → lane → client.background_retain
            row.retain_button.click()
            wait_until(
                lambda: any(
                    entry.get("result") is not None or entry.get("error")
                    for entry in retain_calls),
                timeout=30,
                interval=0.02,
            )
            call = retain_calls[0]
            assert call["task_id"] == task_id, call
            assert call["expected_revision"] == old_revision, (
                f"按钮带的必须是**读到的那一版** revision：{call['expected_revision']} "
                f"vs {old_revision}")
            assert call["identity"].key == identity.key, call["identity"]
            control = call.get("result")
            assert control is not None, (
                f"点击之后没有拿到服务端的回执：{call.get('error')}；"
                f"行上写的是 {row.note_text()!r}")
            assert control.owner_scope == "session", control.owner_scope
            assert control.state == "running", control.state
            assert control.revision == old_revision + 1, (
                f"保留必须推进 revision：{control.revision} vs {old_revision + 1}")
            assert control.duplicate is False, "这是第一次保留，不许答成重复动作"

            # retain 之后那一行：授权到位、取消解除、寿命解除。
            _pump_panel(lambda: _row(panel) is not None
                        and _row(panel).service().owner_scope == "session")
            kept = _row(panel).service()
            assert kept.keep_alive_granted is True, "保留之后 granted 必须为真"
            assert kept.cancel_armed is False, "保留之后本轮取消不能再管它"
            assert kept.lifetime_enforced is False, "隐式寿命删掉必须如实报出来"

            # 回合自然结束：这一路上**不许**出现 stopped/exited 的中间态。
            def sample() -> None:
                now = _service(client, identity, task_id)
                if now is not None:
                    states.append(now.state)
                _pump_panel(lambda: False, budget=0.0)

            _wait_turn_end(client, identity, sample=sample)
            _pump_panel(lambda: not panel._busy, budget=90.0)
            bad = [state for state in states if state in ("stopped", "exited")]
            assert not bad, f"保留过的服务在回合结束过程中出现过 {bad}（保留没生效）"
            assert states and states[-1] == "running", states[-5:]

            # 离开助手页 → 重开：那一行还在，事实没变。
            panel.open_settings()
            _pump_panel(lambda: False, budget=0.2)
            panel.back_to_conversation()
            _pump_panel(lambda: _row(panel) is not None)
            reopened = _row(panel)
            assert reopened is not None, "重开助手页之后那一行不见了"
            after = reopened.service()
            assert after.task_id == task_id and after.pid == pid, (
                f"重开页之后不是同一个进程：{after.task_id}/{after.pid} vs {task_id}/{pid}")
            assert after.state == "running", after.state
            assert after.owner_scope == "session", after.owner_scope
            fresh = _service(client, identity, task_id)
            assert fresh is not None and fresh.state == "running", (
                f"重开页之后服务端说它是 {None if fresh is None else fresh.state}")
            assert fresh.pid == pid, fresh.pid
            # 启动输出还在（重开页不是重开进程）。
            read_back = client.background_read(identity, task_id)
            assert read_back.stdout.kept_bytes > 0, "重开页之后读不到启动输出了"

            # 收尾：真 `background_stop`，pid 必须真的没了。
            stopped = client.background_stop(
                identity, task_id, expected_revision=int(after.revision))
            assert stopped.state == "stopped", stopped.state
            assert stopped.stop_reason.strip(), "停止原因必须非空（谁停的要说出来）"
            wait_until(lambda: not _pid_alive(pid), timeout=15, interval=0.1)
    finally:
        failed = sys.exc_info()[0] is not None
        exited = True
        try:
            if lane is not None and panel is not None:
                try:
                    lane_mod.close_lane(panel)
                except Exception:  # noqa: BLE001 - 收口失败不许掩盖断言
                    pass
            if panel is not None:
                panel.deleteLater()
                _pump_deferred()
            if harness_pid:
                try:
                    wait_until(lambda: not _pid_alive(harness_pid), timeout=20, interval=0.1)
                except AssertionError:
                    exited = False
        finally:
            if harness_pid and _pid_alive(harness_pid):
                _kill(harness_pid)
            if pid and _pid_alive(pid):
                _kill(pid)
        if not failed:
            assert exited, "关掉面板之后 harness 进程还活着：收口没有落地"
            residue.assert_untouched([pid, harness_pid])


# ============================================================ ⑤ 回合中不翻页也看得见
def test_the_row_appears_mid_turn_without_any_page_flip(tmp_path):
    """回合进行中**一次页面切换都不做**，那一栏也必须出现且能点「保留运行」。

    这是 L1 的真缺陷的守卫（修前的产品路径）：刷新原来只在「回合结束 / 翻开助手页 /
    点完动作」三处调，于是回合进行中面板上没有这一栏；而回合结束那次刷新已经太晚
    ——`ExecStart::on_turn_end` 先把 turn-owned 的进程停掉，「保留运行」那时即便出现
    也点不动了。所以这一条**不许**靠翻设置页再翻回来触发（那正是修前的绕道）。
    """
    residue = Residue()
    panel = None
    lane = None
    task_id = ""
    pid = 0
    harness_pid = 0
    try:
        with isolated(tmp_path):
            workspace = tmp_path / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            config = Config(base=tmp_path / "config-root")
            config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
            config.set("assistant_harness_script",
                       str(_script(tmp_path, hold_ms=HOLD_MS, name="midturn.json")))
            config.set("assistant_harness_approval", "allow")
            config.set("assistant_harness_root", str(tmp_path / "harness-store"))
            config.set("chat_agent_write_root", str(workspace))
            assert config.save() is True

            panel = asst_panel.AssistantPanel(config, service=_FakeService())
            lane = lane_mod.lane_for(panel)
            assert lane is not None, "引擎开着却没有 Harness 接线"
            assistant = lane.assistant()
            identity = assistant.identity(lane.harness_session_id())
            facts = assistant.client().hello.instance_facts
            assert facts is not None and facts.server_pid > 0, "hello 必须报出 serverPid"
            harness_pid = int(facts.server_pid)
            client = assistant.client()

            panel.set_input_text("起一个后台服务")
            panel.send_message()

            row_wire = _wait_service(client, identity)
            task_id, pid = row_wire.task_id, row_wire.pid
            assert TASK_ID_SHAPE.match(task_id), task_id

            # 关键：不开设置页、不换页、不重开窗——只在对话页上等帧到达。
            assert _pump_panel(lambda: _row(panel) is not None), (
                "回合进行中、一次页面切换都没做：后台服务那一栏没有出现")
            row = _row(panel)
            assert row.task_id() == task_id, (row.task_id(), task_id)
            assert row.isHidden() is False, "那一行必须在页上"
            row.expand_button.click()
            assert row.retain_button.isVisibleTo(row)
            assert row.retain_button.isHidden() is False, (
                "回合进行中「保留运行」必须能点（回合一结束它就没意义了）")
            # 它是稳定的，不是某一帧闪过：再推进一阵事件仍然在。
            _pump_panel(lambda: False, budget=0.3)
            assert _row(panel) is not None, "那一栏在下一帧之后消失了"

            stopped = client.background_stop(identity, task_id)
            assert stopped.state == "stopped", stopped.state
            wait_until(lambda: not _pid_alive(pid), timeout=15, interval=0.1)

            # 让这一轮**自己**走到终态再收窗（与用例 ② 同一条顺序）：这条用例要验的是
            # "回合进行中那一栏就上屏"，不是关窗收口。关窗取消的终态会在 `close_lane`
            # 之后才到，那时既有的终态刷新**不再重连**（见 `harness_lane.close_lane`）。
            _wait_turn_end(client, identity, sample=lambda: None)
            _pump_panel(lambda: not panel._busy, budget=90.0)
    finally:
        failed = sys.exc_info()[0] is not None
        exited = True
        try:
            if lane is not None and panel is not None:
                try:
                    lane_mod.close_lane(panel)
                except Exception:  # noqa: BLE001 - 收口失败不许掩盖断言
                    pass
            if panel is not None:
                panel.deleteLater()
                _pump_deferred()
            if harness_pid:
                try:
                    wait_until(lambda: not _pid_alive(harness_pid), timeout=20, interval=0.1)
                except AssertionError:
                    exited = False
        finally:
            if harness_pid and _pid_alive(harness_pid):
                _kill(harness_pid)
            if pid and _pid_alive(pid):
                _kill(pid)
        if not failed:
            assert exited, "关掉面板之后 harness 进程还活着：收口没有落地"
            residue.assert_untouched([pid, harness_pid])


def _recorded_client(assistant, calls: list):
    """包一层**真的** client：`background_retain` 照常发，同时把实参/回执记下来。

    这不是假 client：`identity`/`task_id`/`expectedRevision` 从面板一路传到服务端，
    记下来的就是 click 真正发出去的那一份。
    """

    real_connect = assistant.client

    def connect():
        client = real_connect()
        if not getattr(client, "_l1_retain_recorded", False):
            real_retain = client.background_retain

            def retain(identity, task_id, *, expected_revision=None, timeout=None):
                entry = {
                    "identity": identity,
                    "task_id": task_id,
                    "expected_revision": expected_revision,
                }
                calls.append(entry)
                try:
                    result = real_retain(
                        identity, task_id, expected_revision=expected_revision,
                        timeout=timeout)
                except BaseException as error:  # noqa: BLE001 - 失败原因要能在断言里读到
                    entry["error"] = repr(error)
                    raise
                entry["result"] = result
                return result

            client.background_retain = retain
            client._l1_retain_recorded = True
        return client

    assistant.client = connect
    return connect()


def _row(panel):
    lane = getattr(panel, "_harness_lane", None)
    if lane is None:
        return None
    block = getattr(lane, "_background_panel", None)
    if block is None:
        return None
    rows = block.row_widgets()
    return rows[0] if rows else None


def _pump_panel(condition, *, budget: float = 60.0) -> bool:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + float(budget)
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return bool(condition())


# ============================================================ ③ 预览不是完整日志
def test_real_background_row_does_not_claim_complete_log_from_preview(tmp_path):
    """`text` 只是有界预览；块齐了才敢说日志完整，字节数只认服务端自己报的那几个。

    这条用例同时钉住一个容易写错的口径：**运行中** `missingChunks == 0` 并不等于
    "日志完整"。块是按 64 KiB 切的（`crates/pet-tools/src/background.rs:1248-1251`），
    尾巴在流结束（EOF）时才落盘，所以跑到一半时 `chunks` 是空、`logBytes` 是 0，
    而预览里已经有内容了。完整性只能在流 `complete` 之后才断言。
    """
    residue = Residue()
    client = None
    task_id = ""
    pid = 0
    identity = make_identity("session:l1-log")
    try:
        with isolated(tmp_path):
            client = _open(tmp_path, name="log.json")
            _submit(client, identity, "submission:l1-log")
            row = _wait_service(client, identity)
            task_id, pid = row.task_id, row.pid

            def has_output() -> bool:
                return client.background_read(identity, task_id).stdout.kept_bytes > 0

            wait_until(has_output, timeout=30, interval=0.2)
            running = client.background_read(identity, task_id)
            assert running.stdout.complete is False, (
                "还在跑就把这一段标成「已结束」：预览就有机会冒充完整日志了")
            for stream in (running.stdout, running.stderr):
                assert stream.kept_bytes <= CAPTURE_LIMIT_BYTES, stream.kept_bytes
                assert stream.omitted_bytes == 0 or stream.kept_bytes == CAPTURE_LIMIT_BYTES, (
                    f"omitted={stream.omitted_bytes} 只能来自封顶，kept={stream.kept_bytes}")
                total = sum(int(chunk.get("length") or 0) for chunk in stream.chunks)
                assert total == stream.log_bytes, (
                    f"块长度合计 {total} 与服务端的 logBytes {stream.log_bytes} 不一致")

            # 停掉它：流到 EOF 之后才谈得上"日志完整"。EOF 与 stop 的回执不同步到达，
            # 所以这里等它自己到，不猜。
            stopped = client.background_stop(identity, task_id)
            assert stopped.state == "stopped", stopped.state
            wait_until(
                lambda: client.background_read(identity, task_id).stdout.complete,
                timeout=20,
                interval=0.1,
            )
            final = client.background_read(identity, task_id)
            assert final.stdout.complete is True, "流结束了却还说没结束"
            for stream in (final.stdout, final.stderr):
                if stream.missing_chunks != 0:
                    # 缺块 = 读不全：只断言服务端报的那几个数字，别的都不许说。
                    assert any(chunk.get("blobRef") is None for chunk in stream.chunks), (
                        "missingChunks 非零，块表里却每一块都有 blobRef：两份事实对不上")
                    continue
                sequences = [int(chunk.get("sequence") or 0) for chunk in stream.chunks]
                if stream.kept_bytes:
                    assert sequences, "流结束了、有输出，日志块却是空的"
                assert sequences == list(range(len(sequences))), (
                    f"日志块的顺序不连续：{sequences}")
                for chunk in stream.chunks:
                    assert chunk.get("blobRef") is not None, (
                        f"没有缺块的日志里出现了没有 blob 的块：{chunk}")
                    assert not chunk.get("error"), chunk
                total = sum(int(chunk.get("length") or 0) for chunk in stream.chunks)
                assert total == stream.log_bytes, (
                    f"块长度合计 {total} 与服务端的 logBytes {stream.log_bytes} 不一致")
                assert stream.log_bytes >= stream.kept_bytes, (
                    f"日志 {stream.log_bytes} 比预览 {stream.kept_bytes} 还小")

            # `text` 是预览：它不能自己证明"我看全了"，服务端必须指明明细在 blob 里。
            raw = client.call(
                "background.read",
                {"identity": _identity_wire(client, identity), "taskId": task_id},
            )
            wire_stdout = dict(raw.get("service") or {}).get("stdout") or {}
            assert str(wire_stdout.get("readWith", "")).startswith("blob.read"), (
                "服务端必须指明明细在 blob 里，而不是这段预览")
    finally:
        failed = sys.exc_info()[0] is not None
        if client is not None:
            if task_id:
                try:
                    client.background_stop(identity, task_id)
                except Exception:  # noqa: BLE001
                    pass
            client.close()
        if pid:
            try:
                wait_until(lambda: not _pid_alive(pid), timeout=10, interval=0.1)
            except AssertionError:
                _kill(pid)
        if not failed:
            residue.assert_untouched([pid])


# ============================================================ ④ 不活过 harness
def test_session_owned_service_does_not_outlive_the_harness_process(tmp_path):
    """保留过的服务跟着 harness 进程一起死：强杀之后没有孤儿（这是 job object 的判据）。"""
    residue = Residue()
    client = None
    task_id = ""
    pid = 0
    harness_pid = 0
    identity = make_identity("session:l1-orphan")
    try:
        with isolated(tmp_path):
            client = _open(tmp_path, name="orphan.json")
            facts = client.hello.instance_facts
            assert facts is not None and facts.server_pid > 0, "hello 必须报出 serverPid"
            harness_pid = int(facts.server_pid)
            _submit(client, identity, "submission:l1-orphan")

            row = _wait_service(client, identity)
            task_id, pid = row.task_id, row.pid
            assert row.owner_scope == "turn" and row.state == "running", row

            retained = client.background_retain(
                identity, task_id, expected_revision=int(row.revision))
            assert retained.owner_scope == "session", retained.owner_scope
            assert retained.duplicate is False, retained

            def sample() -> None:
                return None

            _wait_turn_end(client, identity, sample=sample)
            surviving = _service(client, identity, task_id)
            assert surviving is not None and surviving.state == "running", (
                f"保留过的服务在回合结束后被停了：{None if surviving is None else surviving.state}")

            # 强杀 harness：会话里的东西没有第二个寿星，pid 必须跟着没。
            _kill(harness_pid)
            wait_until(lambda: not _pid_alive(harness_pid), timeout=15, interval=0.1)
            wait_until(lambda: not _pid_alive(pid), timeout=5, interval=0.1)
            assert not _pid_alive(pid), (
                f"harness（pid {harness_pid}）被杀之后 ping.exe（pid {pid}）还活着："
                "session-owned 服务留下了孤儿进程")
    finally:
        failed = sys.exc_info()[0] is not None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 进程已经被我们自己杀了
                pass
        if pid and _pid_alive(pid):
            _kill(pid)
        if harness_pid and _pid_alive(harness_pid):
            _kill(harness_pid)
        if not failed:
            residue.assert_untouched([pid, harness_pid])
