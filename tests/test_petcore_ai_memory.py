from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from petcore.config import Config

from tests import test_petcore_ai_mod as ai_mod

memory_mod = None


def setup_module():
    global memory_mod
    memory_mod = _load_memory()


@pytest.fixture(scope="module")
def qt_app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _load_memory():
    import importlib.util
    import sys

    path = ai_mod.MOD_DIR / "host" / "memory.py"
    spec = importlib.util.spec_from_file_location("ai_chat_memory", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_extract_memory_from_user_text() -> None:
    assert memory_mod.extract_memory("记住我喜欢红茶") == "我喜欢红茶"
    assert memory_mod.extract_memory("以后别叫我小明") == "别叫我小明"
    assert memory_mod.extract_memory("今天天气不错") == ""
    assert memory_mod.extract_memory("记住") == ""


def test_memory_store_add_search_global_and_clear(tmp_path: Path) -> None:
    store = memory_mod.MemoryStore(tmp_path / "memory", "鲸鱼娘")
    store.add("我喜欢红茶", scope="character")
    store.add("主人住在杭州", scope="global")
    assert store.count("character") == 1
    assert store.search("红茶", scope="character")[0].content == "我喜欢红茶"
    assert store.search("杭州", scope="global")[0].content == "主人住在杭州"
    found = store.search_all("红茶 杭州", limit=5)
    assert {entry.content for entry in found} == {"我喜欢红茶", "主人住在杭州"}

    store.add("我喜欢红茶", scope="character")
    assert store.count("character") == 1
    assert store.search("红茶", scope="character")[0].hits == 1

    assert store.clear("character") == 1
    assert store.count("character") == 0


def test_memory_store_skips_bad_lines_and_prunes(tmp_path: Path) -> None:
    store = memory_mod.MemoryStore(tmp_path / "memory", "test", max_entries=10)
    store.add("条目一")
    path = store._path("character")
    path.write_text(path.read_text(encoding="utf-8") + "{bad json}\n", encoding="utf-8")
    assert store.count("character") == 1

    for index in range(20):
        store.add(f"条目{index}")
    assert store.count("character") <= 10


def _runtime(tmp_path: Path):
    context = ai_mod._context(tmp_path)
    data = tmp_path / "data"
    context.ports.storage = SimpleNamespace(data_dir=lambda owner: data / str(owner))
    runtime = ai_mod._create_host(context).runtime_factory(context)
    return runtime, context


def test_runtime_remembers_and_injects_memory(tmp_path: Path) -> None:
    runtime, context = _runtime(tmp_path)
    runtime._remember_text("记住我喜欢红茶")
    assert "红茶" in runtime._memory_context("我喜欢喝什么")

    context.ports.chat.history_messages = [
        {"role": "user", "content": "记住我喜欢红茶"}
    ]
    runtime._on_submit("记住我喜欢红茶", 2)
    assert context.ports.chat.done_event.wait(5)
    messages = context.ports.api.requests[0]["messages"]
    assert any(
        item.get("role") == "system" and "红茶" in str(item.get("content"))
        for item in messages
    )


def test_runtime_global_memory_prefix(tmp_path: Path) -> None:
    runtime, _context = _runtime(tmp_path)
    runtime._remember_text("全局记住主人住在杭州")
    store = runtime._memory_store()
    assert store is not None
    assert store.count("global") == 1
    assert store.count("character") == 0


@pytest.mark.parametrize("quick", [False, True])
def test_new_chat_sends_owner_name_without_replaying_the_question(
    qt_app, tmp_path: Path, quick: bool
) -> None:
    """真实新会话、收件箱、记忆端口和扩展，只在 API 出口截获请求。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from petcore.ui.chat import ChatController, QuickChatController
    from petcore.ui.memory_service import MemoryService
    from petcore.ui.ports import QtScheduler

    context = ai_mod._context(tmp_path)
    host, ports = context.host, context.ports
    host.root = tmp_path
    host.memory = ports.memory = MemoryService(host, tmp_path)
    host.chat = ports.chat = ChatController(host, tmp_path)
    host.quick_chat = ports.quick_chat = QuickChatController(host)
    ports.scheduler = QtScheduler()
    runtime = ai_mod._create_host(context).runtime_factory(context)
    runtime.start()
    owner = "ai.chat"
    assert host.chat.open(owner, pet_slot=0)
    window = host.chat.window_for(owner, 0)
    try:
        window.input.setPlainText("我叫小林")
        QTest.keyClick(window.input, Qt.Key.Key_Return)
        assert ai_mod._wait_until(qt_app, lambda: "答案" in window.transcript_text(), 10)
        for text in ("第一次看海", "下次一起吃饭吧", "你知道我的名字吗？", "记得我叫什么吗？"):
            host.chat.append_to_session(owner, "user", text, pet_slot=0)
        window.new_session_button.click()
        assert not host.chat.history(owner, pet_slot=0)
        query = "我叫什么？"
        if quick:
            assert host.quick_chat.open(owner, pet_slot=0)
            bubble = host.quick_chat.bubble_for(owner, 0)
            bubble.input.setText(query)
            QTest.keyClick(bubble.input, Qt.Key.Key_Return)
        else:
            window.input.setPlainText(query)
            QTest.keyClick(window.input, Qt.Key.Key_Return)
        assert ai_mod._wait_until(
            qt_app,
            lambda: any(m["role"] == "assistant" and m["content"] == "答案"
                        for m in host.chat.history(owner, pet_slot=0)),
            10,
        )
        messages = ports.api.requests[-1]["messages"]
        assert [m["content"] for m in messages if m["role"] != "system"] == [query]
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        assert "我叫小林" in system
        assert query not in system
    finally:
        runtime.stop()
        host.memory.stop()
        host.quick_chat.close(owner, pet_slot=0)
        window.close()
        window.deleteLater()


def test_settings_page_memory_switches(qt_app, tmp_path: Path) -> None:
    context = ai_mod._context(tmp_path)
    definition = ai_mod._create_host(context)
    host = SimpleNamespace(
        config=Config(tmp_path),
        features=SimpleNamespace(ports=SimpleNamespace(api=ai_mod.FakeApi())),
    )
    page = definition.settings_factory(host)
    try:
        assert page.memory_check.isChecked() is True
        assert page.memory_share_check.isChecked() is True
        assert page.memory_import_check.isChecked() is True
        page.memory_check.setChecked(False)
        page.memory_share_check.setChecked(False)
        page.memory_import_check.setChecked(False)
        page.memory_inject.setValue(5)
        page.memory_max.setValue(800)
        page.identity_dir_edit.setText(str(tmp_path / "identity"))
        page.feiyu_root_edit.setText(str(tmp_path / "feiyu"))
        page.feiyu_session_edit.setText("shared")
        page._on_changed()
        assert host.config.get("ai_memory_enabled") is False
        assert host.config.get("ai_memory_share_channels") is False
        assert host.config.get("ai_memory_import_dsh") is False
        assert host.config.get("ai_memory_inject") == 5
        assert host.config.get("ai_memory_max_entries") == 800
        assert host.config.get("ai_memory_identity_dir") == str(tmp_path / "identity")
        assert host.config.get("ai_memory_feiyu_root") == str(tmp_path / "feiyu")
        assert host.config.get("ai_memory_feiyu_session") == "shared"
    finally:
        page.close()


def test_external_memory_source_keys_are_normalized(tmp_path: Path) -> None:
    config = Config(tmp_path)
    assert config.get("ai_memory_identity_dir") == ""
    assert config.get("ai_memory_feiyu_root") == ""
    assert config.get("ai_memory_feiyu_session") == "__default__"
    config.set("ai_memory_identity_dir", "  C:/identity  ")
    config.set("ai_memory_feiyu_root", "  D:/feiyu  ")
    config.set("ai_memory_feiyu_session", "   ")
    config.save()
    reloaded = Config.load(tmp_path)
    assert reloaded.get("ai_memory_identity_dir") == "C:/identity"
    assert reloaded.get("ai_memory_feiyu_root") == "D:/feiyu"
    assert reloaded.get("ai_memory_feiyu_session") == "__default__"
