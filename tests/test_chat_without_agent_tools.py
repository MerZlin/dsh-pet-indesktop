# -*- coding: utf-8 -*-
"""AI 对话不再挂 Personal Agent 现实工具（S5-3）。

4.5 产品口径：**肥鱼助手是唯一的 Agent 工具消费者**。AI 对话保留只读联网问答、
记忆注入、「记住：」、场景扮演、会话与语音，但不再构造 `AgentRuntime`——
于是 fs 读/写、执行、定时、模型自发记忆这些工具在对话里彻底消失。

两条判据：
1. **行为**：chat 配置拼出来的工具注册表里只有联网工具（`web_search`/`web_fetch`）；
2. **源码**：两套聊天窗不再调用 `build_agent_runtime`（防止有人"顺手加回来"）。
"""

from __future__ import annotations

from pathlib import Path

from pet.chat import agent_tools as at
from pet.config import Config

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"

#: 对话里**不该**再出现的工具（现实工具 + 模型自发记忆 + 定时任务）。
FORBIDDEN_TOOLS = frozenset({
    "fs_read", "fs_list", "fs_find", "fs_grep", "fs_read_many",
    "fs_write", "fs_edit", "fs_undo", "fs_move",
    "memory_remember", "memory_forget",
    "screen_ocr", "screen_look",
    "exec_shell",
    "schedule_create", "schedule_list", "schedule_cancel",
    "schedule_pause", "schedule_resume",
})
#: 该保留的只读联网工具。
WEB_TOOLS = frozenset({"web_search", "web_fetch"})


class _Config:
    """chat 侧装配只需要 `dir` / `instance_id` / `get` 与 `web_search` 设置。"""

    def __init__(self, base, web_enabled=True):
        self.dir = str(base)
        self.instance_id = ""
        self._data = {"chat_agent_tools": True}
        self.web_search = type("WS", (), {"enabled": web_enabled, "engine": "baidu",
                                          "api_key_ref": "", "api_key": "",
                                          "max_results": 5, "fetch_pages": True})()
        self.agent = None

    def get(self, key, default=None):
        return self._data.get(key, default)


def test_chat_registry_has_no_agent_tools_and_keeps_web_search(tmp_path):
    cfg = _Config(tmp_path)
    registry = at.build_registry(cfg)
    assert registry is not None
    names = set(registry.names)
    assert WEB_TOOLS <= names, f"联网问答必须还在：{sorted(names)}"
    assert not (names & FORBIDDEN_TOOLS), f"对话里不该再有这些工具：{sorted(names & FORBIDDEN_TOOLS)}"


def test_chat_registry_is_web_only_so_the_loop_uses_the_web_prompt(tmp_path):
    cfg = _Config(tmp_path)
    registry = at.build_registry(cfg)
    assert at.web_only(registry) is True
    # 没有 agent 运行环境 → 轮数退回泛化前的 3 轮（与"没有工具时代"逐调用一致）
    assert at.max_rounds(cfg) == at.LEGACY_WEB_ROUNDS


def test_chat_without_web_search_has_no_registry(tmp_path):
    cfg = _Config(tmp_path, web_enabled=False)
    assert at.build_registry(cfg) is None


# ------------------------------------------------------------------ 源码守卫
def _sources(*relative):
    return {rel: (PET / rel).read_text(encoding="utf-8") for rel in relative}


def test_chat_windows_never_build_an_agent_runtime():
    sources = _sources("chat/widgets.py", "chat/legacy_widgets.py", "chat/session_controller.py", "quick_chat.py")
    for rel, text in sources.items():
        assert "build_agent_runtime(" not in text, f"{rel} 仍在构造 AgentRuntime（4.5 口径不允许）"
        # 允许**显式置空**（`config.agent = None`）：这正是 4.5 的口径；
        # 但不许出现任何"注入运行环境"的赋值。
        injected = [
            line.strip() for line in text.splitlines()
            if "config.agent" in line and "None" not in line
        ]
        assert not injected, f"{rel} 仍在注入 agent 运行环境：{injected}"


def test_chat_windows_do_not_import_the_agent_runtime_builder():
    sources = _sources("chat/widgets.py", "chat/legacy_widgets.py", "chat/session_controller.py")
    for rel, text in sources.items():
        assert "from .agent_tools import build_agent_runtime" not in text, rel
        assert "import build_agent_runtime" not in text, rel


def test_assistant_is_the_only_agent_runtime_constructor():
    """全仓只有助手装配处构造 AgentRuntime（`agent_tools.py` 自身是定义处）。"""
    offenders = []
    for path in sorted(PET.rglob("*.py")):
        rel = path.relative_to(PET).as_posix()
        if rel in {"chat/agent_tools.py"} or rel.startswith("assistant/"):
            continue
        text = path.read_text(encoding="utf-8")
        if "build_agent_runtime(" in text:
            offenders.append(rel)
    assert offenders == [], f"这些模块仍在构造 AgentRuntime：{offenders}"
