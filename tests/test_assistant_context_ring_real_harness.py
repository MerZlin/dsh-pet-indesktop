# -*- coding: utf-8 -*-
"""AUTO-MODEL Task D 的**真内核联调**：`contextComposition` 走真 `pet-harness` 进产品圆环。

这不是 fixture 测试：每个回合用例都用定位器选中的真二进制（可用 `PET_HARNESS_BIN` 指定）起一个
`serve --stdio`，用**真 RPC**（`session.submit` → `turn_terminal` → `usage.query`）拿回行，
然后让**产品自己的读路径**（`conversation_usage.snapshot` → `ContextRingButton`）消费它。
模型是内核自带的 `test-scripted` provider：脚本化回复 + 受控 usage，**不出网、不碰真实
模型、不读用户配置**（`tests.test_harness_client_support.isolated` 把 APPDATA/TEMP 全锁进
tmp，store/workspace 都是临时目录）。

覆盖的 Astra 场景（哪一条真过、哪一条到不了，见
`evidence/45/CONTEXT-RING-IMPLEMENTATION-2026-11-23.md` 的「第三轮：真内核联调」）：

1. 工具表 `attached` 的普通回合：组成同时出现在 `turn_terminal.usage` 与 `usage.query` 两
   条读侧，且产品圆环按**回执**报数（实测覆盖估算）；
2. 供应商没报文 ⇒ `measured: null` ⇒ 圆环走估算态（虚线轨道 + 灰弧）；
3. 模型声明"不会调工具" ⇒ `toolSchemaBasis: assembly_charge`（工具表是计费，不是真发出去）；
4. 长度收口（finalization）把"续写提示"按额外 token 计进同一行（`extraTokens > 0`）；
5. 图片附件在模型没声明看图时落成 placeholder 文本，同样进 `extraTokens`；
6. 真子任务（`task.spawn`）：`task.list` → `task.read` → 子会话 `usage.query` 拿到**它自己的**
   组成，圆环的角色行因此有"已用 / 窗口"；
7. 两个分支互不串：换分支后角色选择回主脑，组成各归各分支；
8. 旧形状（行里没有 `contextComposition`）⇒ 圆环 `no_data`，不猜；
9. 回执大于窗口 ⇒ 过载按实情显示（不 clamp）。
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import context_ring as ring_mod  # noqa: E402
from pet.harness_client import SessionIdentity, locate_pet_harness  # noqa: E402
from pet.harness_client.client import HarnessClient, Submission  # noqa: E402
from pet.harness_client.locate import binary_name  # noqa: E402

from tests.test_harness_client_support import (  # noqa: E402
    child_env,
    harness_binary,
    isolated,
    make_identity,
    write_script,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None and not os.environ.get("PET_HARNESS_BIN", "").strip(),
    reason="pet-harness is not built on this machine")


# ---------------------------------------------------------------- 真进程夹具
def _png(path: Path, size: int = 48) -> Path:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + bytes([180, 90, 30]) * size for _ in range(size))
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw))
                     + chunk(b"IEND", b""))
    return path


class RealTurn:
    """一轮真回合的全部事实：客户端、身份、终态、两条读侧的行。"""

    def __init__(self, client, identity, session_id, terminal, terminal_rows, query_rows):
        self.client = client
        self.identity = identity
        self.session_id = session_id
        self.terminal = terminal
        self.terminal_rows = terminal_rows
        self.query_rows = query_rows

    def panel(self, *, config=None):
        """把真客户端包成产品读路径要的那个最小面板（读的每一个数都是真 RPC）。"""
        assistant = SimpleNamespace(
            client=lambda: self.client,
            identity=lambda session_id, **_: self._identity_for(session_id))
        lane = SimpleNamespace(
            _assistant=assistant, close=lambda: None,
            harness_session_id=lambda: self.session_id)
        return SimpleNamespace(config=config, _harness_lane=lane,
                               _current_session_id=lambda: self.session_id,
                               context_ring=None)

    def _identity_for(self, session_id):
        if session_id == self.session_id:
            return self.identity
        return SessionIdentity(profile_id=self.identity.profile_id,
                               backend_id=self.identity.backend_id,
                               session_id=session_id, branch_id=self.identity.branch_id)


def _turn_id(client, identity) -> str:
    for event in client.projection(identity).events:
        if event.category == "turn_terminal":
            return str(getattr(event.identity, "turn_id", ""))
    return ""


def _rows_from_terminal(client, identity) -> list[dict]:
    rows: list[dict] = []
    for event in client.projection(identity).events:
        if event.category != "turn_terminal":
            continue
        usage = (event.payload or {}).get("usage") or {}
        rows = [dict(row) for row in usage.get("requests") or ()]
    return rows


class Harness:
    """一个真 `serve --stdio` 进程 + 一条真连接（用完必关）。"""

    def __init__(self, tmp_path: Path, *, turns, limits=None, capabilities=None,
                 approval="allow", attachments=None, workspace_files=None):
        self.tmp = tmp_path
        self.turns = turns
        self.limits = limits
        self.capabilities = capabilities
        self.approval = approval
        self.attachments = attachments
        self.workspace_files = dict(workspace_files or {})
        self.client = None
        self._isolated = None
        self._seen_turns: dict[str, str] = {}

    def __enter__(self):
        self._isolated = isolated(self.tmp)
        self._isolated.__enter__()
        root = self.tmp / "root"
        workspace = self.tmp / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "notes.txt").write_text("给圆环用的材料\n", encoding="utf-8")
        for name, body in self.workspace_files.items():
            (workspace / name).write_bytes(body)
        script_path = write_script(self.tmp, self.turns)
        script = json.loads(script_path.read_text(encoding="utf-8"))
        if self.limits:
            script["limits"] = dict(self.limits)
        if self.capabilities:
            script["capabilities"] = dict(self.capabilities)
        script_path.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
        self.client = HarnessClient.open_stdio(
            str(root), env=child_env(self.tmp), script=str(script_path),
            approval=self.approval, workspace=str(workspace),
            backend_id="backend:local-harness", extra_args=["--test-tools"])
        self.script_path = script_path
        self.workspace = workspace
        return self

    def __exit__(self, *exc):
        try:
            if self.client is not None:
                self.client.close()
        finally:
            self.client = None
            self._isolated.__exit__(*exc)
        return False

    def run(self, *, branch: str = "branch:main", text: str = "干活",
            session: str = "session:ring-real", settle_children: float = 0.0) -> RealTurn:
        identity = make_identity(session, branch=branch)
        payload: dict = {"text": text}
        if self.attachments:
            payload["attachments"] = [dict(item) for item in self.attachments]
        self.client.attach(identity)
        submission_id = "submission:ring-" + hashlib.sha256(
            f"{session}|{branch}|{time.time_ns()}".encode("utf-8")).hexdigest()[:20]
        previous = self._seen_turns.get(identity.branch_id, "")
        self.client.submit(Submission(identity, submission_id, payload))
        # 一条连接会跨回合活着：投影里已经有上一回合的终态，所以要等的是**这一回合**
        # 的 `turn_terminal`——按它的 `turnId` 认（拿旧终态返回会让下一次提交撞上
        # "回合还在跑"）。
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                item = self.client.next_event(timeout=1.0)
            except Exception:  # noqa: BLE001 - 读超时就继续等（事件还没来）
                continue
            if str(getattr(item, "category", "")) != "turn_terminal":
                continue
            turn_id = str(getattr(getattr(item, "identity", None), "turn_id", "") or "")
            if turn_id and turn_id != previous:
                self._seen_turns[identity.branch_id] = turn_id
                break
        terminal = self.client.wait_for_terminal(identity, timeout=120)
        if settle_children:
            time.sleep(settle_children)
        return RealTurn(self.client, identity, identity.session_id,
                        terminal, _rows_from_terminal(self.client, identity),
                        [dict(row) for row in self.client.usage(identity).requests])


# ---------------------------------------------------------------- 1. 二进制与读侧
def test_the_binary_under_test_is_the_build_the_environment_names():
    """`PET_HARNESS_BIN` 指的就是主控给的那份构建（联调结论只对这份构建成立）。"""
    located = locate_pet_harness()
    assert located.is_file(), located
    digest = hashlib.sha256(located.read_bytes()).hexdigest()
    override = os.environ.get("PET_HARNESS_BIN", "").strip()
    if override:
        named = Path(override).expanduser()
        if named.is_dir():
            named = named / binary_name()
        assert named.is_file(), named
        assert located.resolve() == named.resolve(), (located, named)
        assert digest == hashlib.sha256(named.read_bytes()).hexdigest(), named
    print(f"harness binary: {located.resolve().as_posix()} sha256:{digest}", flush=True)
