# -*- coding: utf-8 -*-
"""W16-D5B：`ChatMemory(...)` 构造点接上记忆服务，且"没有服务"就是原来的行为。

这一份钉三件事，都是**在真实源码上**可机检的：

① **没有构造点漏掉服务**。任何构造点回到
   `ChatMemory(path)`（不给 `service=`）就会在这个进程里静默写回文件——那正是
   "改造后行为按旧契约"的一种，而它不会自己报错。所以这里按源码逐个核对，不靠人记。
② **绑定层不缓存**。`current()` 每次问一次工厂：缓存一份"上次能用的服务"就会在
   引擎断开之后继续把写往一条死连接上送；缓存一份记忆内容则是第二份真相。
③ 工厂抛异常或返回 None 时，`current()` 都返回 None，不让获取连接的异常冒泡。
   仅未绑定、未迁移的配置根继续使用旧文件；断连行为另见 `test_chat_memory_disconnect.py`。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from pet.chat import memory_binding  # noqa: E402
from pet.chat.memory import ChatMemory  # noqa: E402

REPO = Path(__file__).resolve().parents[1]

CONSTRUCTION_SITES = (
    "pet/assistant/session.py",
    "pet/chat/agent_tools.py",
    "pet/chat/ai_settings_page.py",
    "pet/chat/memory.py",
    "pet/chat/memory_extract.py",
    "pet/chat/session_controller.py",
    "pet/services/dream.py",
)


def _source(path: str) -> str:
    return (REPO / path).read_text(encoding="utf-8")


def _call_text(source: str, start: int) -> str:
    """从构造点开始取到括号配平的那一段（够判断有没有 `service=`）。"""
    depth = 0
    for index in range(start, len(source)):
        char = source[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    return source[start:]


def test_every_construction_site_passes_a_service():
    """每个 `ChatMemory(...)` 都带 `service=`：漏一个就是一处悄悄回到文件模式。"""
    offenders: list[str] = []
    for path in CONSTRUCTION_SITES:
        source = _source(path)
        for match in re.finditer(r"ChatMemory\(", source):
            line_start = source.rfind("\n", 0, match.start()) + 1
            line_end = source.find("\n", match.start())
            line = source[line_start:line_end]
            if "``" in line:
                # 文档字符串里的反引号代码片段（``lambda: ChatMemory(path).load()``），
                # 不是构造点：它连括号都不配对，跑起来也不会被调用。
                continue
            call = _call_text(source, match.end() - 1)
            if "..." in call or "…" in call:
                # 文档里的省略号（`new ChatMemory(...)`）：不是一次构造。
                continue
            if "service=" not in call:
                lineno = source[:match.start()].count("\n") + 1
                offenders.append(f"{path}:{lineno}: {call.splitlines()[0].strip()}")
    assert not offenders, (
        "这些构造点没有把记忆服务递进去（会静默回到文件模式）：\n" + "\n".join(offenders)
    )


def test_the_binding_starts_with_no_service():
    """默认没有服务：进程里没有活着的引擎时，行为与改造前逐位相同。"""
    memory_binding.use_provider(None)
    assert memory_binding.current() is None


def test_a_registered_provider_is_what_the_sites_get():
    sentinel = object()
    memory_binding.use_provider(lambda: sentinel)
    try:
        assert memory_binding.current() is sentinel
    finally:
        memory_binding.use_provider(None)


def test_the_binding_does_not_cache_the_answer():
    """工厂每次都被问：服务换了、断了，绑定层立刻跟着换。"""
    asked: list[int] = []

    def provider():
        asked.append(1)
        return None if len(asked) > 1 else object()

    memory_binding.use_provider(provider)
    try:
        assert memory_binding.current() is not None
        assert memory_binding.current() is None
    finally:
        memory_binding.use_provider(None)
    assert len(asked) == 2, "每一问都必须真的问一次工厂"


def test_a_failing_provider_is_no_service_and_not_an_error():
    def provider():
        raise RuntimeError("engine went away")

    memory_binding.use_provider(provider)
    try:
        assert memory_binding.current() is None
    finally:
        memory_binding.use_provider(None)


def test_without_a_service_the_memory_file_is_the_store(tmp_path: Path):
    """`service=None` 就是原来的文件模式：写一笔能在盘上读到。"""
    memory_binding.use_provider(None)
    path = tmp_path / "memory.json"
    memory = ChatMemory(path, service=memory_binding.current())
    memory.add("深色主题", "manual", layer="user")
    assert path.is_file(), "文件模式下必须真的落盘"
    entries = ChatMemory(path).load()
    assert any("深色主题" in str(entry.get("text", "")) for entry in entries)


def test_a_persona_scope_is_never_invented():
    assert memory_binding.persona_scope("cat") == "cat"
    assert memory_binding.persona_scope("") == ""
    assert memory_binding.persona_scope(None) == ""


def test_the_engine_session_registers_and_drops_the_binding():
    """接线是活的：助手拿到连接时登记，关掉时注销。

    只读源码形状也算判据——这一层没有真实引擎可起（引擎是 Rust 二进制），而"登记点
    存在且成对"正是这一批要保证的东西。
    """
    source = _source("pet/assistant/harness_session.py")
    assert "memory_binding.use_provider(self._memory_service," in source
    assert "memory_binding.release_provider(self._memory_service)" in source
