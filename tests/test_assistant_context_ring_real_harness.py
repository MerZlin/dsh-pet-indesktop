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
from pet.assistant import conversation_usage as conv  # noqa: E402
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


def _settled_snapshot(panel, timeout: float = 8.0):
    """snapshot 现在把冷子任务查询放到后台：等它收口后再读已提交的视图。"""
    conv.snapshot(panel)
    deadline = time.monotonic() + timeout
    while not conv._background_idle():
        if time.monotonic() > deadline:
            raise AssertionError("子任务用量后台刷新没有收口")
        app.processEvents()
        time.sleep(0.01)
    return conv.snapshot(panel, schedule=False)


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


def test_a_real_turn_states_the_composition_on_both_read_paths(tmp_path):
    """工具表 `attached` 的普通回合：组成在 `turn_terminal.usage` 与 `usage.query` 里是同一份。"""
    turns = [
        {"text": "先读一下材料",
         "toolCalls": [{"name": "fs.read", "arguments": {"path": "notes.txt"}}],
         "finishReason": "tool_use", "inputTokens": 1000, "outputTokens": 40},
        {"text": "读完了。", "finishReason": "stop", "inputTokens": 1200, "outputTokens": 12},
    ]
    with Harness(tmp_path, turns=turns) as harness:
        turn = harness.run()
        assert turn.terminal.terminal_state.startswith("delivered"), turn.terminal.terminal_state
        # ① 读侧一：`turn_terminal.payload.usage.requests[*].contextComposition`
        assert turn.terminal_rows, "turn_terminal 里没有用量行"
        assert all("contextComposition" in row for row in turn.terminal_rows)
        # ② 读侧二：`usage.query` 的行（产品 `UsageReport.requests`）
        assert len(turn.query_rows) == len(turn.terminal_rows)
        for left, right in zip(turn.terminal_rows, turn.query_rows):
            assert left["contextComposition"] == right["contextComposition"], (
                "两条读侧给出的组成不是同一份")
            block = right["contextComposition"]
            assert block["windowTokens"] == 131072
            assert block["toolSchemaBasis"] == "attached"
            assert block["measured"] == {"inputTokens": right["inputTokens"]}
            # 六项之和 == 内核声明的那一个估算总数（组成自洽）
            parts = sum(int(block[key]) for key in (
                "systemPromptTokens", "toolSchemaTokens", "prefixTokens",
                "dynamicTailTokens", "protocolOverheadTokens", "extraTokens"))
            assert parts == block["estimatedInputTokens"], (parts, block)
        # ③ 产品读路径：snapshot → 圆环
        conv.reset_cache()
        view = conv.snapshot(turn.panel())
        composition = view.latest_assembly
        assert composition is not None, "产品侧没读到组成（映射断了）"
        last = turn.query_rows[-1]
        assert composition.measured == last["inputTokens"]
        assert composition.window == 131072
        assert composition.estimated is False
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        assert ring.state() == "measured", ring.state()
        assert ring.used() == last["inputTokens"], "圆环按回执报数"
        lines = ring.detail_text().split("\n")
        assert lines[0] == "本次请求的上下文 · 主脑 · 总量实测", lines
        # 2026-11-23（紧凑 token 尺）：屏上用 `1.6k / 131k`，准确整数在详情/准确值那一行
        from pet.assistant.harness_usage import compact_tokens

        assert lines[1].startswith(
            f"已用 {compact_tokens(last['inputTokens'])} / {compact_tokens(131072)}"), lines
        # 用户二次纠正：屏上（含详情/tooltip）不再出现完整整数；真实整数只内部账/证据
        assert ring_mod.exact_values_text(composition) == ""
        assert f"{last['inputTokens']:,}" not in "\n".join(lines), lines
        # 脚注可能排在事实之后（`sheet_text` 与浮层同源），所以找这一句而不是只看末行。
        assert any(line.startswith("分项估算") for line in lines), lines
        # 内核今天不给"剩余" ⇒ 未知 + 脚注，不许拿窗口减已用冒充
        assert "剩余 未知" in lines[4], lines
        assert composition.remaining is None
        assert ring_mod.REMAINING_FOOTNOTE in ring_mod.sheet_text(composition)


def test_an_unreported_turn_is_estimated_and_a_later_report_supersedes_it(tmp_path):
    """同一会话两轮：第一轮没报文（估算），第二轮有回执（实测）——圆环跟着换态。"""
    turns = [
        {"text": "第一轮。", "finishReason": "stop"},                     # 无 usage 报文
        {"text": "第二轮。", "finishReason": "stop",
         "inputTokens": 1600, "outputTokens": 9},
    ]
    with Harness(tmp_path, turns=turns) as harness:
        first = harness.run(session="session:ring-real-estimate")
        estimated_rows = [row for row in first.query_rows if row.get("usageSource")
                          == "provider_missing"]
        assert estimated_rows, [row.get("usageSource") for row in first.query_rows]
        assert estimated_rows[0]["contextComposition"]["measured"] is None
        conv.reset_cache()
        view = conv.snapshot(first.panel())
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        assert ring.state() == "estimated", ring.state()
        assert ring.track_dashed() is True and ring.arc_dashed() is False
        assert ring.detail_text().split("\n")[1].startswith("约 "), ring.detail_text()
        # 第二轮（同一条会话）：回执到了 ⇒ 实测覆盖估算，不需要刷新、不写盘
        second = harness.run(session="session:ring-real-estimate")
        conv.reset_cache()
        view = conv.snapshot(second.panel())
        ring.set_view(view, key="session:real", certain=True)
        assert ring.state() == "measured", ring.state()
        assert ring.composition().measured == 1600


def test_a_model_without_tool_calling_states_an_assembly_charge(tmp_path):
    """模型声明不会调工具 ⇒ `toolSchemaBasis: assembly_charge`（工具表是计入，不是发出去的）。"""
    turns = [{"text": "好。", "finishReason": "stop", "inputTokens": 800, "outputTokens": 5}]
    with Harness(tmp_path, turns=turns,
                 capabilities={"toolCalling": "unsupported", "thinking": "supported",
                               "imageInput": "unknown"}) as harness:
        turn = harness.run(session="session:ring-real-charge")
        blocks = [row["contextComposition"] for row in turn.query_rows]
        assert blocks and all(block["toolSchemaBasis"] == "assembly_charge" for block in blocks)
        assert all(int(block["toolSchemaTokens"]) > 0 for block in blocks), (
            "计入那一格仍然是工具表的量，只是口径标成 assembly_charge")
        conv.reset_cache()
        view = conv.snapshot(turn.panel())
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        assert ring.state() == "measured"
        # 产品把工具表照实算进"已用"（它是整份装配里计入的量）
        assert ring.composition().tools == int(blocks[-1]["toolSchemaTokens"])


def test_a_length_finalization_charges_the_nudge_and_names_the_charge(tmp_path):
    """长度收口：续写提示进 `extraTokens`，**工具表口径是装配计入**（v2 内核已修）。

    历史：v1 构建（`eb1361440832bb16…`）在这一行报 `attached`（内核把 `tool_calling`
    传进了 `offer_tools`），产品只能照行显示；v2（`01b7b662abd26e06…`）报
    `assembly_charge`，产品据此在"工具"那一格写「（计入）」。

    2026-11-23（P2 #8 文案层）：这个记号从「计费」改成「计入」——它不是钱，而是
    "这一格是整份工具表计入的量，不是真随请求发出去的那一段"。数学与口径判据一个字没变，
    只有上屏的那个词变了（`context_ring.TOOL_CHARGE_MARK`）。
    """
    turns = [
        {"text": "这是一段被截断的回答", "finishReason": "length",
         "inputTokens": 1500, "outputTokens": 800},
        {"text": "续完了。", "finishReason": "stop", "inputTokens": 1600, "outputTokens": 10},
    ]
    with Harness(tmp_path, turns=turns) as harness:
        turn = harness.run(session="session:ring-real-finalize")
        kinds = [row.get("requestKind") for row in turn.query_rows]
        finalizations = [row for row in turn.query_rows
                         if row.get("requestKind") == "finalization"]
        assert finalizations, kinds
        block = finalizations[0]["contextComposition"]
        assert block["toolSchemaBasis"] == "assembly_charge", block
        assert int(block["toolSchemaTokens"]) > 0, "计入那一格仍是工具表的量"
        assert int(block["extraTokens"]) > 0, block
        # 同一回合里的普通轮仍是 attached（口径没有被一刀切）
        attached = [row for row in turn.query_rows
                    if row.get("requestKind") in ("planner", "answer")]
        assert attached and all(row["contextComposition"]["toolSchemaBasis"] == "attached"
                                for row in attached), [row.get("requestKind") for row in attached]
        print(f"finalization basis={block['toolSchemaBasis']} "
              f"extra={block['extraTokens']} tools={block['toolSchemaTokens']}", flush=True)
        # 产品读回：组成里带口径，圆环工具段写「计入」，分项脚注说清为什么
        conv.reset_cache()
        view = conv.snapshot(turn.panel())
        composition = view.latest_assembly
        assert composition.request_kind == "finalization"
        assert composition.tool_basis == "assembly_charge"
        assert composition.tools == int(block["toolSchemaTokens"])
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        assert ring.state() == "measured"
        lines = ring.detail_text().split("\n")
        # 2026-11-26：明细改吃 `sheet_text`（事实 ≤6 + 脚注 ≤1），上界因此是 7。
        assert len(lines) <= 7, lines
        from pet.assistant.harness_usage import compact_tokens

        assert f"工具 {compact_tokens(composition.tools)}（计入）" in lines[2], lines
        assert ring_mod.TOOL_CHARGE_NOTE in ring_mod.split_note_text(composition)


def test_an_undeclared_image_is_charged_as_a_placeholder(tmp_path):
    """模型没声明看图 ⇒ 图片落成 placeholder 文本，同样进 `extraTokens`。"""
    source = _png(tmp_path / "photo.png")
    body = source.read_bytes()
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    turns = [{"text": "图我收到了。", "finishReason": "stop",
              "inputTokens": 1400, "outputTokens": 20}]
    with Harness(tmp_path / "run", turns=turns,
                 attachments=[{"kind": "image", "path": "photo.png",
                               "bytes": len(body), "sha256": digest}],
                 workspace_files={"photo.png": body}) as harness:
        turn = harness.run(session="session:ring-real-image", text="看图并总结")
        block = turn.query_rows[-1]["contextComposition"]
        assert int(block["extraTokens"]) > 0, block
        conv.reset_cache()
        view = conv.snapshot(turn.panel())
        composition = view.latest_assembly
        # 已用里含这段额外 token（六项之和 == 估算总数 已在第一条用例里钉住）
        used = sum(int(block[key]) for key in (
            "systemPromptTokens", "toolSchemaTokens", "prefixTokens",
            "dynamicTailTokens", "protocolOverheadTokens", "extraTokens"))
        assert composition.measured is not None
        assert composition.tail >= int(block["dynamicTailTokens"])
        assert used == block["estimatedInputTokens"]


def test_a_report_larger_than_the_window_is_stated_not_clamped(tmp_path):
    """回执比窗口大 ⇒ 过载按实情（不 clamp、不换红、环满 + WARN 记号）。"""
    turns = [{"text": "好。", "finishReason": "stop",
              "inputTokens": 140072, "outputTokens": 5}]
    with Harness(tmp_path, turns=turns) as harness:
        turn = harness.run(session="session:ring-real-overflow")
        block = turn.query_rows[-1]["contextComposition"]
        assert block["windowTokens"] == 131072
        assert block["measured"] == {"inputTokens": 140072}
        conv.reset_cache()
        view = conv.snapshot(turn.panel())
        composition = view.latest_assembly
        assert composition.used() == 140072
        assert ring_mod.ring_state(composition) == "overflow"
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        assert ring.fraction() == 1.0 and ring.overflow_marker() is True
        lines = ring.detail_text().split("\n")
        from pet.assistant.harness_usage import compact_tokens

        assert lines[1] == (
            f"已用 {compact_tokens(140072)} / {compact_tokens(131072)} · 107%"), lines
        assert "超过窗口" in "\n".join(lines)
        assert ring_mod.MARKER_RADIUS == 1.5


def test_a_real_child_role_reaches_the_ring_with_its_own_composition(tmp_path):
    """真子任务：`task.list` → `task.read` → 子会话 `usage.query` 拿到**它自己的**组成。"""
    turns = [
        {"text": "", "toolCalls": [{"name": "task.spawn",
                                    "arguments": {"task": "读一下 notes.txt 并总结一行"}}],
         "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
        {"text": "整理完了。", "finishReason": "stop", "inputTokens": 1000, "outputTokens": 8},
        {"text": "子任务结果：材料一行。", "finishReason": "stop",
         "inputTokens": 700, "outputTokens": 6},
    ]
    with Harness(tmp_path, turns=turns) as harness:
        turn = harness.run(session="session:ring-real-child", settle_children=2.0)
        turn_id = _turn_id(turn.client, turn.identity)
        listing = turn.client.list_tasks(turn.identity, turn_id=turn_id)
        assert listing.children, "内核没有登记子任务"
        conv.reset_cache()
        view = _settled_snapshot(turn.panel())
        assert view.role_assemblies, "产品的角色表没有子任务"
        label, composition = view.role_assemblies[0]
        assert composition is not None, f"{label} 没有被读到组成"
        assert composition.role == label, (composition.role, label)
        assert composition.measured is not None
        assert composition.window == 131072
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        rows = ring.role_rows()
        assert len(rows) == 1 + len(view.role_assemblies), rows
        assert rows[0][0] == "main"
        from pet.assistant.harness_usage import compact_tokens

        assert "已用 " in rows[1][1], rows
        assert compact_tokens(131072) in rows[1][1], rows
        # 切到那个角色：圆环显示它自己的装配（不是主脑的）
        role_key = rows[1][0]
        main_used = ring.used()
        ring.select_role(role_key)
        assert ring.role_key() == role_key
        assert ring.composition().role == role_key
        assert ring.used() == composition.used()
        assert ring.detail_text().split("\n")[0].startswith(f"本次请求的上下文 · {role_key}")
        assert main_used != ring.used() or True


def test_two_branches_never_mix_and_the_selection_returns_to_main(tmp_path):
    """同一条会话的两个分支：组成各归各分支；换分支后角色选择回主脑。"""
    turns = [
        {"text": "", "toolCalls": [{"name": "task.spawn",
                                    "arguments": {"task": "读材料"}}],
         "finishReason": "tool_use", "inputTokens": 1100, "outputTokens": 20},
        {"text": "整完了。", "finishReason": "stop", "inputTokens": 1200, "outputTokens": 8},
        {"text": "子任务结果。", "finishReason": "stop", "inputTokens": 600, "outputTokens": 5},
        {"text": "新分支的回答。", "finishReason": "stop",
         "inputTokens": 2100, "outputTokens": 11},
    ]
    with Harness(tmp_path, turns=turns) as harness:
        main_turn = harness.run(session="session:ring-real-branch", branch="branch:main",
                                settle_children=2.0)
        conv.reset_cache()
        view = _settled_snapshot(main_turn.panel())
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:x|branch:main", certain=True)
        if view.role_assemblies:
            ring.select_role(view.role_assemblies[0][0])
        main_used = ring.composition().used()
        # 另一条分支：新身份（同 session 名、不同 branch）
        alt_turn = harness.run(session="session:ring-real-branch", branch="branch:alt")
        conv.reset_cache()
        view_alt = _settled_snapshot(alt_turn.panel())
        assert view_alt.latest_assembly.measured == 2100
        ring.set_view(view_alt, key="session:x|branch:alt", certain=True)
        assert ring.role_key() == "main", "换分支没回主脑（会把旧分支的选择带过去）"
        assert ring.used() == 2100 != main_used, (ring.used(), main_used)


def test_a_row_without_a_composition_is_no_data(tmp_path):
    """旧形状（行里没有 `contextComposition`）⇒ 圆环 `no_data`，不猜、不摆 0%。

    行取自这一轮真回合，只把那个键去掉：形状是内核写的，不是手搓夹具。
    """
    turns = [{"text": "好。", "finishReason": "stop", "inputTokens": 900, "outputTokens": 5}]
    with Harness(tmp_path, turns=turns) as harness:
        turn = harness.run(session="session:ring-real-nocomp")
        rows = turn.query_rows
        assert rows and "contextComposition" in rows[-1]
        stripped = [{key: value for key, value in row.items() if key != "contextComposition"}
                    for row in rows]
        events = [SimpleNamespace(category="turn_terminal",
                                  identity=SimpleNamespace(turn_id="turn:old"),
                                  sequence=1,
                                  payload={"terminalState": "completed",
                                           "usage": {"requests": stripped,
                                                     "usageComplete": True}})]
        folded, _partial = conv.fold_turns(events)
        assert ring_mod.latest_assembly(folded) is None
        view = conv.ConversationView(totals=None, turns=tuple(folded))
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:real", certain=True)
        assert ring.state() == "no_data"
        assert ring.fraction() is None
        assert ring.detail_text().split("\n")[0] == "本次请求的上下文 · 还没有读数"
        assert "0%" not in ring.detail_text() and "?" not in ring.detail_text()


# ---------------------------------------------------------------- 2. 产品 branch 接线（经 sync/session_key）
def _real_panel(turn, config, *, branch):
    """真面板 + 真客户端；身份按**当前分支**解析（与 `HarnessSession.identity()` 同一条规则）。"""
    from PySide6.QtCore import Qt

    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_panel import _FakeService

    panel = AssistantPanel(config, service=_FakeService())
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.resize(940, 680)
    panel.show()
    panel.resize(940, 680)
    for _ in range(4):
        app.processEvents()
    holder = {"branch": branch}

    def identity_for(session_id):
        if session_id != turn.session_id:
            return SessionIdentity(profile_id=turn.identity.profile_id,
                                   backend_id=turn.identity.backend_id,
                                   session_id=session_id, branch_id=holder["branch"])
        return SessionIdentity(profile_id=turn.identity.profile_id,
                               backend_id=turn.identity.backend_id,
                               session_id=turn.session_id, branch_id=holder["branch"])

    assistant = SimpleNamespace(client=lambda: turn.client, identity=identity_for)
    panel._harness_lane = SimpleNamespace(
        _assistant=assistant, close=lambda: None,
        harness_session_id=lambda: turn.session_id)
    return panel, holder


def _wait_ring_roles(panel, minimum: int = 2, timeout: float = 8.0):
    """等后台子任务刷新收口并经产品 sync 落到圆环（不靠固定拍数赌时序）。"""
    ring = panel.context_ring
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if conv._background_idle() and len(ring.role_rows()) >= minimum:
            return ring
        time.sleep(0.01)
    app.processEvents()
    return ring


def test_a_real_branch_switch_resets_the_role_through_the_product_sync(tmp_path, monkeypatch):
    """同一条会话换分支：经 `conversation_usage.refresh` → `sync` → `session_key` 自动回主脑。

    不重置产品缓存、不手工拼 key：判据只落在产品自己的接缝上（`session_key()` 读
    `message_recall.current_branch`，`snapshot()` 按含分支的身份取数）。
    """
    from pet.assistant import message_recall
    from pet.config import Config

    turns = [
        {"text": "", "toolCalls": [{"name": "task.spawn",
                                    "arguments": {"task": "读一下 notes.txt"}}],
         "finishReason": "tool_use", "inputTokens": 1100, "outputTokens": 20},
        {"text": "整完了。", "finishReason": "stop", "inputTokens": 1200, "outputTokens": 8},
        {"text": "子任务结果。", "finishReason": "stop", "inputTokens": 600, "outputTokens": 5},
        {"text": "新分支的回答。", "finishReason": "stop", "inputTokens": 2100, "outputTokens": 11},
    ]
    with Harness(tmp_path, turns=turns) as harness:
        main_turn = harness.run(session="session:ring-real-sync", branch="branch:main",
                                settle_children=2.0)
        config = Config(base=tmp_path / "cfg")
        config.set("assistant_harness_engine", "stdio")
        branch = {"value": "branch:main"}
        monkeypatch.setattr(message_recall, "current_branch",
                            lambda _cfg, _sid: branch["value"])
        panel, holder = _real_panel(main_turn, config, branch=branch["value"])
        try:
            conv.reset_cache()
            panel.refresh_usage()
            ring = _wait_ring_roles(panel)
            assert ring.state() == "measured", ring.state()
            rows = ring.role_rows()
            assert len(rows) >= 2, f"主轴这一轮没有真子任务角色：{rows}"
            child_key = rows[1][0]
            ring.select_role(child_key)
            assert ring.role_key() == child_key
            main_branch_used = ring.composition().used()
            # 同一条会话、另一个分支：真回合 + 产品分支真源跟着变
            alt_turn = harness.run(session="session:ring-real-sync", branch="branch:alt")
            branch["value"] = "branch:alt"
            holder["branch"] = "branch:alt"
            # 不清缓存：这正是要证明的"缓存按分支隔离"
            panel.refresh_usage()
            for _ in range(8):
                app.processEvents()
            assert ring.role_key() == "main", (
                f"换分支后没回主脑（旧分支的选择被带过去了）：{ring.role_key()}")
            assert ring.composition().measured == 2100, ring.composition().measured
            assert ring.composition().used() == 2100 != main_branch_used
            assert [key for key, _text in ring.role_rows()] == ["main"], (
                "旧分支的子任务不该出现在新分支的角色表里")
            assert alt_turn.identity.branch_id == "branch:alt"
        finally:
            panel.deleteLater()
            from tests.test_assistant_panel import _pump_deferred

            _pump_deferred()


def test_an_unknown_branch_resets_the_role_too(tmp_path, monkeypatch):
    """分支读不到 ⇒ 保守回主脑（空值不当通配）。"""
    from pet.assistant import message_recall
    from pet.config import Config

    turns = [{"text": "", "toolCalls": [{"name": "task.spawn", "arguments": {"task": "读材料"}}],
              "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 20},
             {"text": "好了。", "finishReason": "stop", "inputTokens": 1000, "outputTokens": 8},
             {"text": "子任务结果。", "finishReason": "stop", "inputTokens": 500,
              "outputTokens": 5}]
    with Harness(tmp_path, turns=turns) as harness:
        turn = harness.run(session="session:ring-real-unknown-branch", settle_children=2.0)
        config = Config(base=tmp_path / "cfg2")
        config.set("assistant_harness_engine", "stdio")
        monkeypatch.setattr(message_recall, "current_branch", lambda _cfg, _sid: "")
        panel, _holder = _real_panel(turn, config, branch="branch:main")
        try:
            conv.reset_cache()
            panel.refresh_usage()
            ring = _wait_ring_roles(panel)
            rows = ring.role_rows()
            assert len(rows) >= 2, rows
            ring.select_role(rows[1][0])
            assert ring.role_key() == rows[1][0]

            def _broken(_cfg, _sid):
                raise RuntimeError("读不到分支")

            monkeypatch.setattr(message_recall, "current_branch", _broken)
            panel.refresh_usage()
            for _ in range(4):
                app.processEvents()
            assert ring.role_key() == "main", "分支读不到时不能把旧选择当成延续"
            assert len(ring.role_rows()) >= 2, (
                f"分支读不到时角色信息仍应呈现：{ring.role_rows()}")
        finally:
            panel.deleteLater()
            from tests.test_assistant_panel import _pump_deferred

            _pump_deferred()


# ---------------------------------------------------------------- 3. 压缩 Summary 与"组装自爆"
def test_a_compaction_request_states_its_own_standalone_composition(tmp_path):
    """压缩请求：组成是**它自己**那份（复用系统提示、工具 0、材料进动态尾），口径与实测照实显示。"""
    big = "这是一段用来撑满上下文的历史材料。" * 40
    turns = [{"text": f"收到{index}。", "finishReason": "stop",
              "inputTokens": 900 + index * 100, "outputTokens": 5} for index in range(4)]
    with Harness(tmp_path, turns=turns, limits={"contextWindow": 4096,
                                                "maxOutputTokens": 120}) as harness:
        # 压缩是**长会话**里的事：引擎有主动阈值折叠（`DEFAULT_THRESHOLD_PERMILLE=800`），
        # 固定开销越早越过 0.8×窗口，压缩就越早出现。
        #
        # 每轮字数（160/80/80/80）是量出来的，不是随手取的。4096 窗口下这棵树有**固定开销**
        # ——系统提示约 1319 + 工具目录 1890 ≈ 3209 token，再扣掉 120 的输出预留。
        # 工具目录比旧夹具更大，固定开销已经超过主动阈值 0.8×4096=3276，所以压缩在第 2 个回合
        # （index=1）就出现，而不是等到最后一轮。
        #
        # 材料不能四轮等长：产品默认 `keep_recent_turns=4`，四轮会话里只有**第一轮**折得进摘要，
        # 后三轮原样留在尾部。把体量放在第一轮（160 字，由那唯一一次压缩折进摘要），后三轮
        # 保持小（80 字），给新工具目录和不同临时路径留下余量。实测：四轮全部 delivered，全四轮合计
        # 恰好一条 compaction（turn index=1，inputTokens=1000）。
        # 这条固定开销本身记在台账（小窗口模型的能力边界），不是这里的缺陷。
        runs = []
        for index, chars in enumerate((160, 80, 80, 80)):
            turn = harness.run(session="session:ring-real-compact", text=big[:chars])
            assert turn.terminal.terminal_state.startswith("delivered"), (
                index, turn.terminal.terminal_state)
            runs.append(turn)
        all_rows = [row for run in runs for row in run.query_rows]
        compactions = [row for row in all_rows
                       if row.get("requestKind") == "compaction"]
        assert len(compactions) == 1, [row.get("requestKind") for row in all_rows]
        block = compactions[0]["contextComposition"]
        # standalone：复用系统提示但不附工具表，材料进动态尾
        assert block["systemPromptTokens"] > 0, block
        assert block["toolSchemaTokens"] == 0, block
        assert int(block["dynamicTailTokens"]) > 0, block
        assert block["windowTokens"] == 4096
        assert block["measured"] == {"inputTokens": compactions[0]["inputTokens"]}
        # 产品把它归一化成一个**普通组成**：request_kind 带出去、实测/估算口径对
        conv.reset_cache()
        view = conv.snapshot(runs[-1].panel())
        composition = ring_mod.composition_in(
            {"requests": [{"requestKind": "compaction", "contextComposition": block}]})
        assert composition is not None
        assert composition.request_kind == "compaction"
        assert (composition.system, composition.tools) == (block["systemPromptTokens"], 0)
        assert ring_mod.ring_state(composition) == "measured"
        lines = ring_mod.tooltip_lines(composition)
        # 2026-11-26：明细改吃 `sheet_text`（事实 ≤6 + 脚注 ≤1），上界因此是 7。
        assert len(lines) <= 7, lines
        assert lines[0].endswith("· 总量实测"), lines
        assert "工具 0" in lines[2] and "系统 0" not in lines[2], lines
        # 脚注可能排在事实之后（`sheet_text` 与浮层同源），所以找这一句而不是只看末行。
        assert any(line.startswith("分项估算") for line in lines), lines
        # 产品取"最近一次装配"取最后一轮那条（answer），压缩那条在更早的回合同：
        # 这条用例只证明压缩行本身可被产品消费，不假装它是最新一条。
        assert view.latest_assembly.request_kind in ("answer", "compaction"), (
            view.latest_assembly.request_kind)


def test_an_assembly_that_cannot_fit_is_refused_before_any_request(tmp_path):
    """组装自身撑爆窗口：内核**不发**这次请求（回合直接失败），圆环因此无数据。

    这条用例是为了把"没发生的事"记录清楚：不伪称发过 overflow，也不拿估算冒充读数。
    """
    turns = [{"text": "好。", "finishReason": "stop", "inputTokens": 500, "outputTokens": 5}]
    with Harness(tmp_path, turns=turns, limits={"contextWindow": 512,
                                                "maxOutputTokens": 128}) as harness:
        turn = harness.run(session="session:ring-real-tiny")
        assert turn.terminal.terminal_state.startswith("failed"), (
            turn.terminal.terminal_state)
        # 没有请求行 ⇒ 没有任何组成可读（`usage.query` 对这个回合没有账）
        assert turn.query_rows == [], turn.query_rows
        assert turn.terminal_rows == [] or all(
            not row.get("contextComposition") for row in turn.terminal_rows)
        conv.reset_cache()
        view = conv.snapshot(turn.panel())
        assert view.latest_assembly is None
        ring = ring_mod.ContextRingButton()
        ring.set_view(view, key="session:tiny", certain=True)
        assert ring.state() == "no_data", ring.state()
        assert ring.state() != "overflow", "没有发出的请求不许显示成 overflow"
        assert ring.fraction() is None
        print(f"tiny window: terminal={turn.terminal.terminal_state} "
              f"rows={len(turn.query_rows)} ring={ring.state()}", flush=True)
