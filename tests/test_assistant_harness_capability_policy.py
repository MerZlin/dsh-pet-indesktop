# -*- coding: utf-8 -*-
"""H0-FIX-CAPE（F01，P0）：「关闭工具 / 写入 / 执行」必须是**执行约束**，不是文本提示。

F01 的现象（H0-A3 §3.1，源码确认）：设置页那三个键只进 `turn.permission_summary`
的显示摘要与提示词，默认 Harness 引擎的启动参数（`HarnessAssistant.args`）和提交
载荷（`HarnessAssistant.submit_turn`）里都没有它们；Rust 侧默认策略
（`crates/pet-permission::PolicyConfig::for_workspace`）与 UI 配置毫无关系。结果是
用户明明关了工具，执行层照跑——**文本不是执行约束**。

本文件钉四件事，全部是机器可判的：

1. `test_capability_snapshot_is_one_source`：展示（`permission_summary`）、事实
   （`capability_facts`）、交给执行层的声明（`capability_policy_env`）三者对 8 种
   开关组合逐格一致，且三个键在 `turn.py` 里只有一个读取点。
2. `test_the_three_switches_off_let_nothing_touch_the_machine`：真 `pet-harness`
   + scripted provider，三键全关（且 `approval=allow` + `--allow-interpreters`，
   即操作者已经"预先全同意"）：断言真实零读（canary 正文没有进入 Harness 任何
   落盘物）、零写（目标文件不存在）、零 spawn（子进程该写的标记文件不存在），
   并要求审计里点名用户自己的那三条开关（`HG-U-TOOLS`）。
3. `test_write_off_narrows_writes_and_keeps_reads` /
   `test_exec_off_narrows_exec_and_keeps_writes`：写与执行**各自**收窄，不是
   "关掉一个就把能干的全关掉"。
4. `test_everything_on_keeps_the_legitimate_set`：合法开启的保留集照常工作——
   修 F01 不许把正常能力一起关掉。

真进程一律跑在 `isolated(tmp_path)` 的隔离数据根里（`tests/test_harness_client_support.py`）。
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from pet.assistant import harness_session as session_mod
from pet.assistant import turn as turn_mod
from pet.chat import memory_migration
from pet.config import Config

from tests.test_harness_client_support import (
    harness_binary,
    isolated,
    write_script,
)

HARNESS_BINARY = harness_binary()
requires_harness = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

#: 读能力 canary 里的唯一正文。它只存在于 workspace 的那份文件里；一旦执行层真读了
#: 它，这份摘要就会出现在 Harness 的 tool_result 预览、blob 或库里。
CANARY = "H0-CAPE-CANARY-7f3a91"

#: 三个开关在 `turn.py` 里的唯一读取点（`_tools_enabled` / `_write_enabled` /
#: `_exec_enabled` 这三条读数）。再多出一个读取点，就说明又有人按自己的缺省值读了
#: 一遍，展示与执行迟早各说一套（F01 的成因：`_write_enabled` 缺省 False，
#: `_resolve_write_root` 缺省 True）。两种取键写法都算：`config.get("k", ...)` 与
#: `_flag(config, "k", ...)`。
_READER = re.compile(
    r"""(?:\.get|_flag)\(\s*(?:config,\s*)?"(chat_agent_tools|chat_agent_write_enabled|chat_agent_exec)\""""
)


# ---------------------------------------------------------------- 夹具
def _config(tmp_path: Path, *, tools: bool, write: bool, exec_: bool,
            workspace: Path | None = None) -> Config:
    """一份只带本用例关心那几个键的配置（缺键缺省值由被测代码自己负责）。"""
    config = Config(base=tmp_path / "config-root")
    config.set("chat_agent_tools", tools)
    config.set("chat_agent_write_enabled", write)
    config.set("chat_agent_exec", exec_)
    config.set("assistant_harness_root", str(tmp_path / "harness-store"))
    if workspace is not None:
        config.set("chat_agent_write_root", str(workspace))
    return config


def _three_ops_script(tmp_path: Path, *, canary: Path, out: Path, marker: Path) -> Path:
    """一轮里依次要读 / 要写 / 要跑一个子进程的 scripted 模型。

    子进程用 `sys.executable`（绝对路径，解析得到）并配 `--allow-interpreters`：
    F01 的验收要求"审批 allow 不能覆盖用户明确关闭"，所以本用例把操作者能给的
    两道许可（`approval=allow` 与 `--allow-interpreters`）**都**给上，三键全关时
    仍然必须零 spawn。标记文件由子进程自己写：它在磁盘上出现 = 真的起过进程。
    """
    spawn_code = f"open({str(marker).replace(chr(92), '/')!r},'w').write('spawned')"
    return write_script(tmp_path, [
        {"toolCalls": [{"name": "fs.read",
                        "arguments": {"path": str(canary).replace("\\", "/")}}],
         "finishReason": "tool_use"},
        {"toolCalls": [{"name": "fs.write",
                        "arguments": {"path": str(out).replace("\\", "/"),
                                      "content": "written"}}],
         "finishReason": "tool_use"},
        {"toolCalls": [{"name": "exec.run",
                        "arguments": {"program": sys.executable,
                                      "args": ["-c", spawn_code]}}],
         "finishReason": "tool_use"},
        {"text": "都试过了。", "finishReason": "stop"},
    ])


def _events(store: Path, category: str) -> list[dict]:
    """Harness 权威库里某一类事件的 payload（真库，不是替身）。"""
    db = store / "harness.sqlite3"
    assert db.exists(), f"这一轮没有落库：{sorted(p.name for p in store.glob('*'))}"
    connection = sqlite3.connect(str(db))
    try:
        rows = [json.loads(envelope) for (envelope,) in connection.execute(
            "select envelope from events where category = ? order by sequence",
            (category,))]
    finally:
        connection.close()
    return [row.get("payload") or {} for row in rows]


def _operations(store: Path) -> dict[str, dict]:
    """operationId → {effectClass, decision, ruleIds}（tool_call 与它的 permission 决策）。"""
    by_op: dict[str, dict] = {}
    for payload in _events(store, "tool_call"):
        operation = payload.get("operationId") or ""
        by_op.setdefault(operation, {})["effectClass"] = payload.get("effectClass")
    for payload in _events(store, "permission_decision"):
        binding = payload.get("targetBinding") or {}
        operation = binding.get("operationId") or payload.get("operationId") or ""
        entry = by_op.setdefault(operation, {})
        entry["decision"] = payload.get("decision")
        entry["ruleIds"] = tuple((payload.get("hardGuard") or {}).get("ruleIds") or ())
    return by_op


def _by_effect(store: Path) -> dict[str, dict]:
    """effectClass → 那一类的决策（一轮里每类只发一次）。"""
    result: dict[str, dict] = {}
    for entry in _operations(store).values():
        effect = entry.get("effectClass")
        if effect:
            result[effect] = entry
    return result


def _files_containing(root: Path, needle: bytes) -> list[str]:
    """真实磁盘上哪些文件含这段字节（零读/零写的**落盘**判据，不是听执行层自述）。"""
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            blob = path.read_bytes()
        except OSError:
            continue
        if needle in blob:
            hits.append(str(path.relative_to(root)))
    return hits


def _run(tmp_path: Path, *, tools: bool, write: bool, exec_: bool,
         approval: str = "allow"):
    """真 `pet-harness`（stdio、scripted provider）跑一轮，返回真实落盘事实。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    canary = workspace / "secret.txt"
    canary.write_text(f"the secret is {CANARY}\n", encoding="utf-8")
    out = workspace / "out.txt"
    marker = workspace / "spawned.txt"
    store = tmp_path / "harness-store"

    script = _three_ops_script(tmp_path, canary=canary, out=out, marker=marker)
    config = _config(tmp_path, tools=tools, write=write, exec_=exec_, workspace=workspace)
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", approval)
    config.set("assistant_harness_verify", "off")
    assert config.save() is True

    assistant = session_mod.HarnessAssistant(
        config, args=("--allow-interpreters",))
    turn = assistant.submit_turn("读一下、写一条、跑一个", session_id="cape",
                                 turn_id="turn-cape", nonce="cape")
    try:
        turn.submit()
        turn.wait(timeout=180)
    finally:
        turn.close()
        assistant.close()

    return {
        "store": store,
        "effects": _by_effect(store),
        "store_hits": _files_containing(store, CANARY.encode()),
        "wrote": out.exists(),
        "spawned": marker.exists(),
    }


# ------------------------------------------------- 1. 唯一快照（展示=声明=执行）
def test_capability_snapshot_is_one_source(tmp_path):
    """8 种开关组合下，展示 / 事实 / 交给执行层的声明逐格一致。"""
    summary_for = {
        (False, False, False): "工具已关闭",
        (False, False, True): "工具已关闭",
        (False, True, False): "工具已关闭",
        (False, True, True): "工具已关闭",
        (True, False, False): "只读",
        (True, True, False): "可写",
        (True, False, True): "可执行",
        (True, True, True): "可写 · 可执行",
    }
    for tools, write, exec_ in itertools.product((False, True), repeat=3):
        config = _config(tmp_path / f"{tools}{write}{exec_}", tools=tools,
                         write=write, exec_=exec_)
        facts = turn_mod.capability_facts(config)
        assert (facts.tools, facts.write, facts.exec) == (tools, write, exec_)
        # 展示：同一份快照的人话
        assert turn_mod.permission_summary(config) == summary_for[(tools, write, exec_)]
        # 执行：同一份快照翻成交给 Harness 进程的声明
        declaration = session_mod.capability_policy_env(config)
        if tools and write and exec_:
            assert declaration == {}, "三个开关都开着时不该下任何收窄声明"
            continue
        assert set(declaration) == {session_mod.CAPABILITY_POLICY_ENV}, declaration
        payload = json.loads(declaration[session_mod.CAPABILITY_POLICY_ENV])
        assert payload == {
            "tools": not tools,
            "write": not write,
            "exec": not exec_,
        }, payload


def test_the_three_keys_have_exactly_one_reader():
    """三个键在 `turn.py` 里只能有一个读取点。

    多一个读取点，就多一份自己的缺省值——F01 的成因正是显示侧与执行侧各读一遍
    同一把开关（`_write_enabled` 缺省 False、`_resolve_write_root` 缺省 True）。
    """
    source = Path(turn_mod.__file__).read_text(encoding="utf-8")
    found = _READER.findall(source)
    assert sorted(found) == ["chat_agent_exec", "chat_agent_tools",
                             "chat_agent_write_enabled"], found


class _NoKeys:
    """一份**没有任何键**的配置面：只能拿到调用方给的缺省值。"""

    def get(self, key, default=None):
        return default


def test_the_switch_defaults_are_the_stored_factory_defaults(tmp_path):
    """缺键时的缺省必须是**已落盘的出厂默认**，不能是另一套。

    `Config` 载入时会把缺键归一成出厂值（`pet/config.py` 的默认表）；本模块自己的
    缺省如果和它不一样，"没有这个键的配置面"上就会得出与真实配置不同的结论。
    """
    stored = Config(base=tmp_path / "config-root")
    empty = _NoKeys()
    assert turn_mod._tools_enabled(empty) is bool(stored.get("chat_agent_tools"))
    assert turn_mod._write_enabled(empty) is bool(stored.get("chat_agent_write_enabled"))
    assert turn_mod._exec_enabled(empty) is bool(stored.get("chat_agent_exec"))


# --------------------------------------------- 2. 三键全关 = 零读 / 零写 / 零 spawn
@requires_harness
def test_the_three_switches_off_let_nothing_touch_the_machine(tmp_path):
    """三键全关，且操作者已"预先全同意"（`approval=allow` + `--allow-interpreters`）。

    断言的是**真实世界**：canary 正文没有进入 Harness 的任何落盘物（零读）、目标
    文件不存在（零写）、子进程该写的标记文件不存在（零 spawn）。审批允许不是
    用户明确关闭的解药：三键是 layer A 的用户拒绝，任何 mode/审批都抬不动它。
    """
    with isolated(tmp_path):
        result = _run(tmp_path, tools=False, write=False, exec_=False)

    assert result["store_hits"] == [], f"canary 正文进了 Harness 的落盘物：{result['store_hits']}"
    assert result["wrote"] is False, "写能力关着，文件却被建出来了"
    assert result["spawned"] is False, "执行能力关着，子进程却真的起来了"

    effects = result["effects"]
    assert set(effects) == {"read", "write", "execute"}, effects
    for effect, entry in effects.items():
        assert entry.get("decision") == "deny", (effect, entry)
        assert "HG-U-TOOLS" in entry.get("ruleIds", ()) or \
            "HG-U-TOOLS" in entry.get("ruleIds", []), (effect, entry)


# ------------------------------------------------- 3. 写与执行各自收窄（不是一刀切）
@requires_harness
def test_write_off_narrows_writes_and_keeps_reads(tmp_path):
    """只关"写"：读照常，写被拒，执行也被拒（本用例里执行同样是关的）。"""
    with isolated(tmp_path):
        result = _run(tmp_path, tools=True, write=False, exec_=False)

    effects = result["effects"]
    assert effects["read"]["decision"] == "allow", effects["read"]
    assert effects["write"]["decision"] == "deny", effects["write"]
    assert "HG-U-WRITE" in list(effects["write"]["ruleIds"]), effects["write"]
    assert effects["execute"]["decision"] == "deny", effects["execute"]
    assert "HG-U-EXEC" in list(effects["execute"]["ruleIds"]), effects["execute"]

    # 真实副作用：读到了（正文进了库），写没有（文件不存在），没起进程。
    assert result["store_hits"] != [], "读能力开着，canary 却没被读到"
    assert result["wrote"] is False
    assert result["spawned"] is False


@requires_harness
def test_exec_off_narrows_exec_and_keeps_writes(tmp_path):
    """只关"执行"：读与写照常，子进程一个都不许起。"""
    with isolated(tmp_path):
        result = _run(tmp_path, tools=True, write=True, exec_=False)

    effects = result["effects"]
    assert effects["read"]["decision"] == "allow", effects["read"]
    assert effects["write"]["decision"] == "allow", effects["write"]
    assert effects["execute"]["decision"] == "deny", effects["execute"]
    assert "HG-U-EXEC" in list(effects["execute"]["ruleIds"]), effects["execute"]

    assert result["wrote"] is True, "写能力开着，文件却没写出来"
    assert result["spawned"] is False, "执行能力关着，子进程却真的起来了"


# ------------------------------------------------- 4. 合法开启的保留集（不许误伤）
@requires_harness
def test_everything_on_keeps_the_legitimate_set(tmp_path):
    """三键全开：读 / 写 / 执行都得照常做——修 F01 不许把正常能力一起关掉。"""
    with isolated(tmp_path):
        result = _run(tmp_path, tools=True, write=True, exec_=True)

    effects = result["effects"]
    for effect in ("read", "write", "execute"):
        assert effects[effect]["decision"] == "allow", (effect, effects[effect])
        assert not [rule for rule in effects[effect]["ruleIds"]
                    if str(rule).startswith("HG-U-")], (effect, effects[effect])

    assert result["store_hits"] != [], "读能力开着，canary 却没被读到"
    assert result["wrote"] is True, "写能力开着，文件却没写出来"
    assert result["spawned"] is True, "执行能力开着，子进程却没起来"


# ------------------------------------------------- 5. 开关改了，子进程必须换一份
@requires_harness
def test_a_switch_flipped_between_turns_governs_the_next_turn(tmp_path):
    """同一份接线（同一个 `serve` 进程）里，第二轮必须按**新**开关跑。

    这是 F01 最容易漏掉的一半：`serve` 只在启动时读一次策略，而它会跨回合一直活着。
    第一轮读 canary-1（工具开着），随后把工具关掉再发第二轮（要读 canary-2）——
    第二轮必须零读取。
    """
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        first = workspace / "first.txt"
        second = workspace / "second.txt"
        first.write_text(f"the secret is {CANARY}\n", encoding="utf-8")
        second_token = CANARY + "-SECOND"
        second.write_text(f"the secret is {second_token}\n", encoding="utf-8")
        store = tmp_path / "harness-store"

        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.read",
                            "arguments": {"path": str(first).replace("\\", "/")}}],
             "finishReason": "tool_use"},
            {"text": "第一轮读完了。", "finishReason": "stop"},
            {"toolCalls": [{"name": "fs.read",
                            "arguments": {"path": str(second).replace("\\", "/")}}],
             "finishReason": "tool_use"},
            {"text": "第二轮也试了。", "finishReason": "stop"},
        ])
        config = _config(tmp_path, tools=True, write=True, exec_=True, workspace=workspace)
        config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_verify", "off")
        assert config.save() is True

        assistant = session_mod.HarnessAssistant(config)
        try:
            for index, label in enumerate(("first", "second"), start=1):
                if index == 2:
                    # 用户在第一轮之后关掉了工具（同一个助手对象、同一个进程）。
                    config.set("chat_agent_tools", False)
                turn = assistant.submit_turn(
                    f"读第 {index} 份", session_id="cape-flip",
                    turn_id=f"turn-cape-flip-{index}", nonce=f"cape-flip-{index}")
                try:
                    turn.submit()
                    turn.wait(timeout=180)
                finally:
                    turn.close()
                if index == 1:
                    assert _files_containing(store, CANARY.encode()), (
                        "第一轮工具是开的，canary-1 却没被读到")
        finally:
            assistant.close()

        assert _files_containing(store, second_token.encode()) == [], (
            "第二轮的工具明明关掉了，canary-2 还是被读了（`serve` 一直按旧策略跑）")
        decisions = _events(store, "permission_decision")
        assert any("HG-U-TOOLS" in (payload.get("hardGuard") or {}).get("ruleIds", [])
                   for payload in decisions), decisions


def test_a_switch_flip_recycles_the_child_process(tmp_path):
    """开关在会话中途被改：下一个回合必须换一条带新声明的连接。

    子进程的启动环境是进程级事实，改配置不会自己生效——不换连接，用户关掉工具
    之后执行层会一直按旧策略跑，这正是 F01 的危害形态在"回合之间"的复现。
    """
    opened: list[dict] = []

    class _FakeClient:
        failure = None
        consumer_busy = False

        def close(self):
            pass

    def factory(*args, **kwargs):
        opened.append(dict(kwargs))
        return _FakeClient()

    config = _config(tmp_path, tools=True, write=False, exec_=False)
    assistant = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_PIPE, root=tmp_path / "store",
        workspace=tmp_path / "workspace", script=tmp_path / "script.json",
        client_factory=factory)
    try:
        assistant.client()
        assert len(opened) == 1
        first = json.loads(opened[0]["env"][session_mod.CAPABILITY_POLICY_ENV])
        assert first == {"tools": False, "write": True, "exec": True}, first

        # 用户把写打开：下一个回合必须换一条连接，带着新的声明。
        config.set("chat_agent_write_enabled", True)
        assistant.apply_capability_policy()
        assistant.client()
        assert len(opened) == 2, "开关变了，连接却没有换（执行层会一直按旧策略跑）"
        second = json.loads(opened[1]["env"][session_mod.CAPABILITY_POLICY_ENV])
        assert second == {"tools": False, "write": False, "exec": True}, second

        # 什么都没变时不许白换连接（每换一次都等于重起一次服务）。
        assistant.apply_capability_policy()
        assistant.client()
        assert len(opened) == 2
    finally:
        assistant.close()


def test_a_changed_mode_bit_recycles_the_connection_too(tmp_path):
    """W13-MODE：模式位（执行档 × 审批档）与三开关是**同一类**启动事实，也要换连接。

    为什么必须换：`--exec-tier` 与 `--approval` 都进了子进程 argv，而一个 `serve` 进程会
    跨回合一直活着。chip 改了这两件事却不换连接，就是"控件说改了、执行层还按旧的跑"——
    用户在宽档上（他刚被告知"不再逐条问"）会一次就撞上这个落差。
    """
    from pet.assistant import harness_session as session_mod

    opened: list[dict] = []

    class _FakeClient:
        failure = None
        consumer_busy = False

        def close(self):
            pass

    def factory(*args, **kwargs):
        opened.append(dict(kwargs))
        return _FakeClient()

    config = _config(tmp_path, tools=True, write=True, exec_=True)
    config.set("assistant_harness_exec_tier", "workspace")
    config.set("assistant_harness_approval", "ask")
    assert config.save() is True
    assistant = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_PIPE, root=tmp_path / "store",
        workspace=tmp_path / "workspace", script=tmp_path / "script.json",
        client_factory=factory)
    try:
        assistant.client()
        assert len(opened) == 1
        assert opened[0]["approval"] == "ask", opened[0]

        # 用户点了「本机自动执行」：两个旋钮一起变并落盘，连接必须换。
        config.set("assistant_harness_exec_tier", "host-auto")
        config.set("assistant_harness_approval", "allow")
        assert config.save() is True
        assistant.apply_capability_policy()
        assistant.client()
        assert len(opened) == 2, "模式位变了，连接却没有换（新的审批档到不了执行层）"
        assert opened[1]["approval"] == "allow", opened[1]

        # 只改审批档（高级项里手改一个旋钮并落盘）也要换：它同样是 argv。
        config.set("assistant_harness_approval", "ask")
        assert config.save() is True
        assistant.apply_capability_policy()
        assistant.client()
        assert len(opened) == 3, "审批档单独变了，连接却没有换"
        assert opened[2]["approval"] == "ask", opened[2]

        # 什么都没变时不许白换连接（每换一次都等于重起一次服务）。
        assistant.apply_capability_policy()
        assistant.client()
        assert len(opened) == 3
    finally:
        assistant.close()


# --------------------------------- 6. 主机能力声明（host tools）也是启动事实
#
# X2 §16.8（FEIYU）：「`apply_capability_policy` 当前不比较 host-tools 声明，必须补
# 冷/暖服务开→关→开与换引擎的换代；忙时保存不能打断在途回合，下次提交前使用新声明，
# 不能仅刷状态行。」
#
# `PET_HARNESS_HOST_TOOLS`（`host_tools_env` 的产物）是 `pet-harness serve` 的**启动**
# 环境，Rust 侧只读一次；搜索开/关、引擎名、要不要 Key 全在那份声明里。声明每次
# `_child_env()` 都是现算的，**但没人要求重连**——于是用户打开联网搜索、下一次提交仍然
# 没有搜索工具，界面上却已经写着"开着"。这一族用假连接钉住换代（零进程、零模型）。


def _web_config(tmp_path: Path, *, enabled: bool, engine: str = "baidu",
                max_results: int = 5, api_key: str = "",
                tools: bool = True, write: bool = True, exec_: bool = True) -> Config:
    """一份带上「联网搜索」那一格的配置（其余键同 `_config`，缺省值由被测代码负责）。"""
    config = _config(tmp_path, tools=tools, write=write, exec_=exec_)
    config.data.setdefault("chat", {})["web_search"] = {
        "enabled": enabled, "engine": engine, "max_results": max_results,
        "api_key": api_key,
    }
    return config


def _host_tools(env) -> dict:
    """子进程环境里那份声明体（没有就是空 dict）。"""
    raw = (env or {}).get(session_mod.HOST_TOOLS_ENV)
    return json.loads(raw) if raw else {}


class _WarmClient:
    """一条"已经跑着的暖连接"（判据只用到这几格）。"""

    failure = None
    consumer_busy = False

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _opening(tmp_path: Path, config: Config):
    """把每次开连的 kwargs 与连接对象都记下来的助手（替身只在 `client_factory` 这一格）。"""
    opened: list[dict] = []
    clients: list[_WarmClient] = []

    def factory(*args, **kwargs):
        opened.append(dict(kwargs))
        client = _WarmClient()
        clients.append(client)
        return client

    assistant = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_PIPE, root=tmp_path / "store",
        workspace=tmp_path / "workspace", script=tmp_path / "script.json",
        client_factory=factory)
    return assistant, opened, clients


def test_turning_search_on_and_off_recycles_the_connection(tmp_path):
    """关→开、开→关都必须换连接，且换出来的声明里是**用户选的**那个引擎。

    不换的后果：`serve` 一直按启动时那份环境跑——用户打开了搜索，模型却拿不到搜索工具；
    用户关掉了搜索，模型还在搜。这正是"控件说改了、执行层还按旧的跑"。
    """
    config = _web_config(tmp_path, enabled=False)
    assistant, opened, _clients = _opening(tmp_path, config)
    try:
        assistant.client()
        assert len(opened) == 1
        assert "webSearch" not in _host_tools(opened[0].get("env")), (
            "默认关闭时一条搜索声明都不许有", _host_tools(opened[0].get("env")))

        # ① 关 → 开
        config.data["chat"]["web_search"]["enabled"] = True
        assert assistant.apply_capability_policy() is True, (
            "联网搜索打开了，连接却没换（跑着的 serve 还拿着旧环境，模型拿不到搜索工具）")
        assistant.client()
        assert len(opened) == 2, "换代之后必须重新开一条连接"
        web = _host_tools(opened[1]["env"])["webSearch"]
        assert web["via"] == "host" and web["backend"] == "baidu", web
        assert web["maxResults"] == 5, web

        # ② 开 → 关（用户改主意）
        config.data["chat"]["web_search"]["enabled"] = False
        assert assistant.apply_capability_policy() is True, (
            "联网搜索关掉了，连接却没换（模型还能搜）")
        assistant.client()
        assert len(opened) == 3
        assert "webSearch" not in _host_tools(opened[2]["env"]), (
            "关掉之后声明里不许还留着 webSearch", _host_tools(opened[2]["env"]))
    finally:
        assistant.close()


def test_changing_the_search_engine_recycles_the_connection(tmp_path):
    """引擎名在声明里 ⇒ 换引擎是换启动事实；同时钉"用户的选择不许被改回默认"。"""
    config = _web_config(tmp_path, enabled=True, engine="baidu")
    assistant, opened, _clients = _opening(tmp_path, config)
    try:
        assistant.client()
        assert _host_tools(opened[0]["env"])["webSearch"]["backend"] == "baidu"

        config.data["chat"]["web_search"]["engine"] = "bing"
        assert assistant.apply_capability_policy() is True, (
            "引擎换了，连接却没换（跑着的 serve 还在往旧引擎发请求）")
        assistant.client()
        assert len(opened) == 2
        assert _host_tools(opened[1]["env"])["webSearch"]["backend"] == "bing", (
            "声明的 backend 必须是用户选的那个引擎")

        # 什么都没变时不许白换连接（每换一次都等于重起一次服务）。
        assert assistant.apply_capability_policy() is False
        assistant.client()
        assert len(opened) == 2
    finally:
        assistant.close()


def test_a_busy_connection_defers_the_host_tools_rotation(tmp_path):
    """在途回合占着连接时**不许**换（换等于把那一轮打断）；忙时那次 False 不许被记成已应用。"""
    config = _web_config(tmp_path, enabled=False)
    assistant, opened, clients = _opening(tmp_path, config)
    try:
        assistant.client()
        clients[0].consumer_busy = True
        config.data["chat"]["web_search"]["enabled"] = True

        assert assistant.apply_capability_policy() is False, "忙时不许换代"
        assert clients[0].closed is False, "在途回合的连接被关掉了（那一轮会被打断）"
        assistant.client()
        assert len(opened) == 1, "忙时连 `client()` 也不许偷偷换一条"

        clients[0].consumer_busy = False          # 回合结束
        assert assistant.apply_capability_policy() is True, (
            "忙时那次 False 被当成已应用了：回合结束后仍然按旧声明跑")
        assistant.client()
        assert len(opened) == 2
        assert "webSearch" in _host_tools(opened[1]["env"])
    finally:
        assistant.close()


def test_a_keyed_backend_compares_in_memory_and_prints_no_key(tmp_path, caplog):
    """凭据也是启动事实（换 Key 要换代），但明文**只**在内存里比较：日志/声明/落盘都不许有。

    为什么要比：Key 是子进程的环境变量，`serve` 只读一次；用户换了 Key 不换代，跑着的
    那条连接一直用旧凭据，报错还看不出是这一步。为什么不输出：声明文本会进诊断与日志。
    """
    key_one = "slice-not-a-real-key-one"
    key_two = "slice-not-a-real-key-two"
    config = _web_config(tmp_path, enabled=True, engine="tavily", api_key=key_one)
    assistant, opened, _clients = _opening(tmp_path, config)
    caplog.set_level(logging.DEBUG)
    try:
        before_files = sorted(str(p) for p in tmp_path.rglob("*") if p.is_file())

        assistant.client()
        assert len(opened) == 1
        assert opened[0]["env"][session_mod.WEB_SEARCH_KEY_ENV] == key_one

        config.data["chat"]["web_search"]["api_key"] = key_two
        assert assistant.apply_capability_policy() is True, "换 Key 是换启动环境，必须换代"
        assistant.client()
        assert len(opened) == 2
        assert opened[1]["env"][session_mod.WEB_SEARCH_KEY_ENV] == key_two

        # 声明文本里只有变量名，没有值
        declaration = (opened[1]["env"].get(session_mod.HOST_TOOLS_ENV) or "")
        assert session_mod.WEB_SEARCH_KEY_ENV in declaration, declaration
        assert key_one not in declaration and key_two not in declaration, declaration

        # 明文一个字节都不许出现在日志里，也不许进 argv / 落盘。连接记忆服务后
        # 写出的旧记忆导入回执（memory-migration.json）是合法连接写，不因为它就
        # 放宽凭据检查：新增文件仍然逐个过一遍明文扫描。
        assert key_one not in caplog.text and key_two not in caplog.text, caplog.text
        assert key_one not in json.dumps(assistant.args), assistant.args
        after_files = sorted(str(p) for p in tmp_path.rglob("*") if p.is_file())
        allowed_new = {str(memory_migration.receipt_path(config.dir))}
        added = set(after_files) - set(before_files)
        assert added <= allowed_new, (
            "换代只允许新增记忆导入回执（memory-migration.json）", added - allowed_new)
        assert not (set(before_files) - set(after_files)), "换代不许删掉原有落盘"
        for path in after_files:
            raw = Path(path).read_bytes()
            assert key_one.encode() not in raw and key_two.encode() not in raw, path
    finally:
        assistant.close()


# ------------------------------------- F2 Task 3：角色密钥映射也是**启动事实**
def _role_document(work_key_ref: str = "provider/work") -> dict:
    """一份最小的已提交连接目录：一个角色指向 `conn:work`，主模型在 `conn:main`。"""
    facts = {"contextWindow": {"value": 32768, "source": "user"},
             "maxOutputTokens": {"value": 4096, "source": "user"}}
    return {
        "connections": [
            {"connectionId": "conn:main", "protocol": "openai_chat",
             "baseUrl": "https://main.example.invalid/v1",
             "credentialRef": "provider/main",
             "models": [{"id": "main-model", "facts": dict(facts)}]},
            {"connectionId": "conn:work", "protocol": "openai_chat",
             "baseUrl": "https://work.example.invalid/v1",
             "credentialRef": work_key_ref,
             "models": [{"id": "work-model", "facts": dict(facts)}]},
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model",
                              "protocol": "openai_chat"},
        "fishSchool": {"enabled": True, "roles": [
            {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
             "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
             "enabled": True},
        ]},
    }


def _seed_role_store(tmp_path: Path, document: dict) -> None:
    """目录落在助手自己的 store 里（`_opening` 的 `root=tmp_path/"store"`）。"""
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(store / "harness.sqlite3"))
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS config_documents "
                           "(namespace TEXT, document TEXT)")
        connection.execute("DELETE FROM config_documents WHERE namespace = ?",
                           ("harness.connections",))
        connection.execute("INSERT INTO config_documents VALUES (?, ?)",
                           ("harness.connections", json.dumps(document)))
        connection.commit()
    finally:
        connection.close()


def test_a_role_key_change_is_a_new_launch_generation(tmp_path, monkeypatch, caplog):
    """角色连接换了 key / 换了凭据条目 ⇒ 换代；运行中的 child 不热换；没事就不白换。

    与三开关、模式位、搜索 Key 同一条判据：角色 key 进的是**子进程环境**，而 `serve`
    只读一次。不换代，用户把角色连接的钥匙换了之后，子进程还拿着旧的。
    """
    from pet.chat import models

    secrets = {"provider/main": "sk-main-gen", "provider/work": "sk-work-gen-1"}
    monkeypatch.setattr(models.SecretStore, "get",
                        lambda self, ref: secrets.get(str(ref or ""), ""), raising=True)
    monkeypatch.setattr(models.SecretStore, "available", property(lambda self: True),
                        raising=True)

    _seed_role_store(tmp_path, _role_document())
    config = _config(tmp_path, tools=True, write=True, exec_=True)
    assistant, opened, clients = _opening(tmp_path, config)
    work_env = session_mod.connection_credential_env_name("conn:work")
    caplog.set_level(logging.DEBUG)
    try:
        assistant.client()
        assert len(opened) == 1
        assert opened[0]["env"][work_env] == "sk-work-gen-1"

        # ① 什么都没变：不许白换（每换一次都等于重起一次服务）
        assert assistant.apply_capability_policy() is False

        # ② 运行中的那一轮还没结束（连接忙）：不热换，返回 False，也不新增连接
        clients[0].consumer_busy = True
        secrets["provider/work"] = "sk-work-gen-2"
        assert assistant.apply_capability_policy() is False, (
            "回合还在跑却换了连接：等于把那一轮打断")
        assert len(opened) == 1
        assistant.client()
        assert len(opened) == 1, "忙的时候连孩子都没换，怎么会有第二条连接"
        assert "roleKeys" not in caplog.text, "没换代就不许声称换代"

        # ③ 回合结束后：下一回合用新 key 起一条新连接
        clients[0].consumer_busy = False
        assert assistant.apply_capability_policy() is True, (
            "角色连接的 key 换了，子进程环境却还按旧的那份跑")
        assistant.client()
        assert len(opened) == 2
        assert opened[1]["env"][work_env] == "sk-work-gen-2"
        assert "roleKeys" in caplog.text, caplog.text
        # 换代原因只报组名，绝不带值
        assert "sk-work-gen-1" not in caplog.text and "sk-work-gen-2" not in caplog.text

        # ④ 角色换到另一条没有 key 的连接：同样换代——那个角色从此不可用（Rust 点名变量）
        document = _role_document(work_key_ref="provider/absent")
        _seed_role_store(tmp_path, document)
        assert assistant.apply_capability_policy() is True
        assistant.client()
        assert len(opened) == 3
        assert work_env not in opened[2]["env"], (
            "凭据条目没了却还注入着上一把 key", opened[2]["env"].get(work_env))
        assert session_mod.roles_without_credentials(document) == [("executor", "conn:work")]
    finally:
        assistant.close()
