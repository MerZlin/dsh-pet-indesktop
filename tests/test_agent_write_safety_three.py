# -*- coding: utf-8 -*-
"""Astra 三项写入 / 回退安全缺陷的**公开缝**回归（2026-11-01）。

每一项都先写"会红"的用例，再最小修绿；三条都从**用户真正走的那个缝**穿进去，不测
内部字段：

1. **真实 provider 的派发装配点丢了回合快照边界**（`agent_tools.build_registry`）。
   聊天 / 助手 / 角色扮演真正走的装配是 `OpenAICompatibleProvider.stream` →
   `build_registry`；它把 `agent_registry` 的工具表取出来**又新建了一个
   `ToolRegistry`**，却没把 `runtime.rewind` 交过去。表现不是报错，而是"这一轮改了
   文件却一条快照都没留"——`/撤回这一轮` 静默变成"撤不回来"。回归从 provider 的
   工具循环穿进去，钉的是"写盘的**改前**副本真的被拍下来了"。

2. **免确认的 `fs_undo` 会用旧备份盖掉用户后来的版本**。`fs_undo` 按设计不过写授权
   层（它是自己那次改动的回滚），但"备份链恢复"这条路只核了"恢复期间没人动过它"，
   没有核"我们写完之后有没有人改过它"。于是 我们写 V2 → 用户改成 V3 → `fs_undo`
   会把 V1 盖回去，V3 一声不响地消失。判据：发布之后的版本对不上就**拒**。

3. **`workspace` 档的"新建免确认"与原子提交是两件事**。授权在动手之前按"目标还不
   存在"判成 `create`（免确认），handler 之后才提交；目标在那两步之间出现（别的程序
   刚创建了同名文件）时，`fs_write` 拿 `expected=None` 照写不误——等于拿一次"新建"
   的免确认去覆盖别人的文件。判据：这种放行必须落成 `expected=MISSING` 或等价的
   原子判据，冲突就中止且一个字都不覆盖。

反方向同样被钉住（防止"一律禁止"式敷衍）：正常撤销仍能撤回、正常新建仍免确认、
`always` 档（本来就不需要确认）行为不变。
"""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import agent_write as aw
from pet.chat.agent_tools import AgentRuntime, ToolRegistry
from pet.chat.models import ProviderConfig, WebSearchSettings
from pet.chat.providers import OpenAICompatibleProvider
from pet.config import Config

MESSAGES = [{'role': 'system', 'content': '你是桌宠'},
            {'role': 'user', 'content': '把 a.txt 改成「改后」'}]


# ---------------------------------------------------------------- 公用小件
def _workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "ws"
    folder.mkdir(exist_ok=True)
    return folder


def _plain_registry(workspace: Path, **kwargs) -> ToolRegistry:
    """与真实装配同一份工具面（`write_tools`），授权面按需要注入。"""
    return ToolRegistry(aw.write_tools(workspace, (), **kwargs))


class _SpyConfirmer:
    """确认面替身：记下每一次问话（用来证明"没有偷偷补问一句"）。"""

    def __init__(self, answer=True) -> None:
        self.answer = bool(answer)
        self.calls: list = []

    def __call__(self, tool, kind, path="") -> bool:
        self.calls.append((str(tool), str(kind), str(path)))
        return self.answer


class _ProbeSink:
    """回合快照边界的探针：**按 `TurnRewind` 的形状**记下 capture 那一刻盘上是什么。"""

    def __init__(self) -> None:
        self.captures: list = []
        self.settles: list = []

    def capture(self, paths) -> None:
        for raw in paths or ():
            path = Path(str(raw))
            before = path.read_text(encoding="utf-8") if path.exists() else None
            self.captures.append((path.name, before))

    def settle(self, paths=None, *, close: bool = False) -> None:
        self.settles.append((tuple(Path(str(p)).name for p in (paths or ())), bool(close)))


class _FakeEndpoint:
    """本地回放式 OpenAI 兼容端点（不访问外网，形状同 `tests/test_agent_tools_loop.py`）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(
                    self.rfile.read(int(self.headers.get('Content-Length', 0))).decode('utf-8'))
                endpoint.requests.append(body)
                kind, *rest = endpoint.responses.pop(0)
                if kind == 'json':
                    out = json.dumps({'choices': [{'message': rest[0]}]}).encode()
                else:
                    out = b''.join(b'data: ' + json.dumps({'choices': [c]}).encode() + b'\n\n'
                                   for c in rest[0]) + b'data: [DONE]\n\n'
                self.send_response(200)
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.server.server_address[1]}'


def _write_call(call_id, path, content):
    return {'id': call_id, 'type': 'function',
            'function': {'name': 'fs_write',
                         'arguments': json.dumps({'path': path, 'content': content},
                                                 ensure_ascii=False)}}


def _no_more_tools():
    return ('json', {'role': 'assistant', 'content': '无需工具'})


def _answer(text='改好了'):
    return ('sse', [{'delta': {'content': text}, 'finish_reason': 'stop'}])


def _config(tmp_path: Path, *, tier=None, workspace=None) -> Config:
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace or _workspace(tmp_path)))
    if tier is not None:
        cfg.set("chat_agent_write_trust_mode", tier)
    assert cfg.save() is True
    return cfg


# ================================================================ ① 派发装配点丢 rewind
def test_the_real_provider_tool_loop_keeps_the_turn_rewind_boundary(tmp_path):
    """红线：provider 走工具循环写文件时，**改前副本必须落到回合快照边界里**。

    缺陷现场是 `build_registry`：它按 `agent_registry` 的注释"从那边只取 tools"，
    于是 `runtime.rewind` 在新的 `ToolRegistry` 上成了 `None` ⇒ `rewind_scope.active()`
    恒 False ⇒ `_rewind_boundary` 一个字都不拍。用户点「撤回这一轮」时才发现撤不回来。
    """
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("改前\n", encoding="utf-8")
    cfg = _config(tmp_path, workspace=workspace)
    sink = _ProbeSink()
    runtime = at.build_agent_runtime(cfg, "", rewind=sink)
    assert runtime is not None and runtime.rewind is sink, "用例前提：运行环境挂着快照边界"

    provider_config = ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
    provider_config.web_search = WebSearchSettings(enabled=False)
    provider_config.agent = runtime

    with _FakeEndpoint([
        ('json', {'role': 'assistant', 'content': '',
                  'tool_calls': [_write_call('c1', str(workspace / 'a.txt'), '改后')]}),
        _no_more_tools(),
        _answer(),
    ]) as endpoint:
        provider_config.base_url = endpoint.url
        out = list(OpenAICompatibleProvider().stream(
            MESSAGES, provider_config, threading.Event()))

    assert (workspace / "a.txt").read_text(encoding="utf-8") == "改后", (
        "用例前提：真实 provider 的工具循环确实把文件写了（否则下面两条无意义）")
    assert sink.captures == [("a.txt", "改前\n")], (
        "派发装配点把回合快照边界丢了：这一轮改了文件，却一条快照都没留"
        f"（captures={sink.captures!r}）")
    assert sink.settles, "收口也被丢了：即便拍到改前，回合边界也要记下改后状态"
    assert out, "流式回答必须照常返回"


# ================================================================ ② 免确认撤销覆盖 V3
def test_undo_refuses_to_overwrite_a_version_the_user_wrote_afterward(tmp_path):
    """红线：我们写 V2 → 用户改成 V3 → `fs_undo` **不许**把 V1 盖回去。

    `fs_undo` 不过写授权层（自己那次改动的回滚），所以它必须自己带判据：备份旁记下
    "我们发布出去的那一版"，恢复时用**版本条件**核它——对不上就是用户后来那一版，
    要么拒、要么重新确认；绝不允许"悄悄覆盖"。
    """
    workspace = _workspace(tmp_path)
    target = workspace / "a.txt"
    target.write_text("V1\n", encoding="utf-8")
    registry = _plain_registry(workspace)

    assert registry.run("fs_write", {"path": "a.txt", "content": "V2\n"}).ok
    assert target.read_text(encoding="utf-8") == "V2\n"
    target.write_text("V3 用户后来自己写的\n", encoding="utf-8")

    outcome = registry.run("fs_undo", {"path": "a.txt"})

    assert outcome.ok is False, (
        "用户的 V3 被旧备份盖掉了（撤销一声不响地吃掉了用户后来的改动）")
    assert outcome.code == "fs_undo_target_changed", outcome.code
    assert target.read_text(encoding="utf-8") == "V3 用户后来自己写的\n", (
        "拒绝之后目标必须原样保留")


def test_a_normal_undo_still_works_after_the_version_check(tmp_path):
    """反方向：没有人插手的普通撤销**必须照旧可用**（不许靠"一律禁 undo"敷衍）。

    备份链的可逆语义也在这一条里：撤销本身备份当前状态，所以再撤一次能回到撤销前。
    """
    workspace = _workspace(tmp_path)
    target = workspace / "a.txt"
    target.write_text("V1\n", encoding="utf-8")
    registry = _plain_registry(workspace)

    assert registry.run("fs_write", {"path": "a.txt", "content": "V2\n"}).ok
    undo = registry.run("fs_undo", {"path": "a.txt"})
    assert undo.ok is True, undo.text
    assert target.read_text(encoding="utf-8") == "V1\n"

    redo = registry.run("fs_undo", {"path": "a.txt"})
    assert redo.ok is True, redo.text
    assert target.read_text(encoding="utf-8") == "V2\n", "撤销的撤销（可逆语义）"


def test_undo_of_a_backup_without_a_published_record_keeps_old_behaviour(tmp_path):
    """旧备份（本次改动之前拍的，没有"发布后版本"记录）行为不变，不许凭空拒绝。

    没有记录就没有判据可核：这时必须退回本次改动之前的那条路（能恢复），否则升级
    用户手里所有历史备份会一夜之间全部"撤不回来"。
    """
    workspace = _workspace(tmp_path)
    target = workspace / "a.txt"
    target.write_text("V2\n", encoding="utf-8")
    backup = workspace / ".feiyu-backup" / "a.txt.20200101T000000000000Z.bak"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text("V1\n", encoding="utf-8")
    registry = _plain_registry(workspace)

    outcome = registry.run("fs_undo", {"path": "a.txt"})

    assert outcome.ok is True, outcome.text
    assert target.read_text(encoding="utf-8") == "V1\n"


# ================================================================ ③ 新建免确认 ≠ 覆盖许可
def test_a_workspace_tier_create_pass_does_not_overwrite_a_file_that_appeared(
        tmp_path, monkeypatch):
    """红线：`workspace` 档"新建免确认"只能覆盖"目标还不存在"这一种情形。

    授权在动手之前判 `create`（那时目标确实不存在），目标随后出现（别的程序刚建了
    同名文件）时，提交面必须按 `expected=MISSING` 中止：既不许覆盖，也不许自己补问
    一句——那份免确认是建立在"新建"这个前提上的，前提没了就该拒。
    """
    workspace = _workspace(tmp_path)
    target = workspace / "新文件.txt"
    confirmer = _SpyConfirmer()
    registry = _plain_registry(workspace, trust="workspace", confirmer=confirmer)

    real_ensure_parent = aw._ensure_parent

    def ensure_parent_then_appear(path, root):
        real_ensure_parent(path, root)
        # 窗口就在这儿：授权已经过了（判成"新建"），提交面还没开始。
        if Path(path) == target and not target.exists():
            target.write_text("别人刚写的 V3\n", encoding="utf-8")

    monkeypatch.setattr(aw, "_ensure_parent", ensure_parent_then_appear)

    outcome = registry.run("fs_write", {"path": "新文件.txt", "content": "肥鱼写的\n"})

    assert outcome.ok is False, (
        "拿一次「新建」的免确认去覆盖了随后出现的文件（授权与原子提交之间有缝）")
    assert target.read_text(encoding="utf-8") == "别人刚写的 V3\n", "别人的文件一个字节都不许动"
    assert confirmer.calls == [], "这种情况是拒，不是偷偷补问一句"


def test_a_workspace_tier_create_still_works_when_the_target_is_new(tmp_path):
    """反方向：`workspace` 档下真正的新建**仍然免确认**（不许靠"一律询问"敷衍）。"""
    workspace = _workspace(tmp_path)
    confirmer = _SpyConfirmer()
    registry = _plain_registry(workspace, trust="workspace", confirmer=confirmer)

    outcome = registry.run("fs_write", {"path": "新文件.txt", "content": "肥鱼写的\n"})

    assert outcome.ok is True, outcome.text
    assert (workspace / "新文件.txt").read_text(encoding="utf-8") == "肥鱼写的\n"
    assert confirmer.calls == [], "新建在 workspace 档本来就免确认"


def test_the_always_tier_keeps_overwriting(tmp_path, monkeypatch):
    """`always` 档（出厂默认）本来就授权了覆盖，行为必须与改动前逐字节一致。

    这条同时说明第 ③ 项的判据是"**这次放行**的凭据是不是「新建」"，不是"要不要一律
    改成 MISSING"——后者会把默认档的正常覆盖写打回去，是一次行为回归。
    """
    workspace = _workspace(tmp_path)
    target = workspace / "已存在.txt"
    registry = _plain_registry(workspace, trust="always")

    real_ensure_parent = aw._ensure_parent

    def ensure_parent_then_appear(path, root):
        real_ensure_parent(path, root)
        if Path(path) == target and not target.exists():
            target.write_text("别人刚写的\n", encoding="utf-8")

    monkeypatch.setattr(aw, "_ensure_parent", ensure_parent_then_appear)

    outcome = registry.run("fs_write", {"path": "已存在.txt", "content": "肥鱼写的\n"})

    assert outcome.ok is True, outcome.text
    assert target.read_text(encoding="utf-8") == "肥鱼写的\n"


# ================================================================ 运行环境形状（前提核对）
def test_the_dispatched_registry_keeps_the_context_agent_registry_assembled(tmp_path):
    """`build_registry` 必须保留 `agent_registry` 的**整份上下文**，不是只借它的工具表。

    缺陷现场同 ①：旧实现 `ToolRegistry(agent_registry(...).tools, ...)` 重建注册表，
    丢的不只是 `rewind`——`lesson_source` / `dismissed_source`（动作前红线与用户裁决）
    也一起丢了。表现同样不报错：真实派发里记忆红线一条都不注入。
    """
    workspace = _workspace(tmp_path)
    memory = tmp_path / "memory.json"
    from pet.chat.memory import ChatMemory

    added = ChatMemory(memory).add(
        "改工作区文件之前先确认目标路径在工作区里", source="manual", layer="lesson")
    assert added is not None, "用例前提：记忆条目真的写进去了"

    cfg = _config(tmp_path, workspace=workspace)
    runtime = AgentRuntime(write_root=workspace, fs_roots=(), memory_path=memory)
    cfg.agent = runtime

    direct = at.agent_registry(runtime)
    assert direct.red_lines, "用例前提：agent_registry 装出来的注册表带着静态红线"

    dispatched = at.build_registry(cfg)
    assert dispatched is not None
    assert dispatched.red_lines == direct.red_lines, (
        "派发装配点重建注册表时把记忆红线上下文丢了（真实对话里一条红线都不注入）")
    assert dispatched._dismissed_source is not None, (  # noqa: SLF001 - 装配点的公开事实
        "派发装配点把用户的冲突裁决来源丢了")


def test_the_runtime_carries_the_rewind_boundary_into_both_registries(tmp_path):
    """两个装配点都必须把同一个边界交下去（`agent_registry` 一直是好的那一个）。"""
    workspace = _workspace(tmp_path)
    cfg = _config(tmp_path, workspace=workspace)
    sink = _ProbeSink()
    runtime = AgentRuntime(write_root=workspace, fs_roots=(), rewind=sink)

    direct = at.agent_registry(runtime)
    assert direct._rewind is sink           # noqa: SLF001 - 装配点的公开事实

    cfg.agent = runtime
    dispatched = at.build_registry(cfg)
    assert dispatched is not None
    assert dispatched._rewind is sink, (    # noqa: SLF001 - 缺陷就在这里
        "真实派发装配点（build_registry）把 rewind 上下文丢了")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
