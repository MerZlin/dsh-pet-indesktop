# -*- coding: utf-8 -*-
"""识屏问答回写会话：聊天窗从未打开时的兜底写盘（issues #379 / #366 / #356）。

三条 issue 是同一个根因：``sync_look_to_chat`` 的兜底分支曾调用
``self._identity_config()``——那是 ``AppShell`` 的方法，``PetInstance`` 上没有，
于是「本次运行从未打开过聊天窗」时识屏问答同步必抛 ``AttributeError``，被整段
``except Exception`` 吞成一行日志，会话一条都没写。

本文件钉住两件事：

1. **兜底写盘真的落进会话存储**，且落进**本宠自己的**角色与目录（角色与会话目录
   同源于一份每宠路由视图，这是 ``services/look_session_sync`` 的红线）；
2. 那处 ``except`` 的日志**能定位**（槽位身份 / 角色 / 目录）——不允许退回
   「同步失败」四个字加一条无从追的栈。
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace  # noqa: E402

from pet import catalog, pet_profiles  # noqa: E402
from pet.app import PetInstance  # noqa: E402
from pet.chat.session_store import SessionStore  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.services import look_session_sync  # noqa: E402
from pet.settings_slot_config import route_settings_config  # noqa: E402

LOOK_TAG = "[看看屏幕]"


def _make_instance(tmp_path, *, character: str = "look-cat", slot: int = 0):
    """真实 ``PetInstance`` + 与生产同构的每宠路由视图；聊天窗从未创建。

    主宠 = ``SlotRoutedConfig(..., 0)``、子宠 = ``route_settings_config(...)``，
    两个生产构造点都是 slot 视图。这里不塞裸全局 ``Config``——那样测不出
    「角色与会话目录读错视图」这族回归。
    """
    view = route_settings_config(Config(base=tmp_path, instance_id=f"slot-{slot}"))
    result = pet_profiles.write_profile_settings(view.dir, slot, {"character": character})
    assert result.status == "ok", result
    view.reload()
    assert view.get("character") == character, "前提：路由视图必须读到本次选的角色"
    inst = PetInstance(SimpleNamespace(enable_chat=True), view, slot_id=slot)
    assert inst.chat_window is None, "前提：本次运行从未打开过聊天窗（兜底分支）"
    return inst, view


def _store_for(view) -> SessionStore:
    return SessionStore(view.dir, view.instance_id)


def test_fallback_writes_session_when_chat_window_never_opened(tmp_path):
    """issue #379 的验收面：无聊天窗时，识屏问答真的一字不落写进会话文件。"""
    inst, view = _make_instance(tmp_path)

    assert inst.sync_look_to_chat(LOOK_TAG, "屏幕上是一只猫。") is True

    store = _store_for(view)
    assert store.flush(timeout=10)
    sessions = store.list("look-cat")
    assert sessions, "会话没写进去 = 兜底分支又崩了（#379 / #366 / #356）"
    assert [(m.role, m.content) for m in sessions[0].messages] == [
        ("user", LOOK_TAG), ("assistant", "屏幕上是一只猫。")]


def test_fallback_does_not_recreate_session_deleted_after_latest_read(tmp_path, monkeypatch):
    inst, view = _make_instance(tmp_path)
    store = _store_for(view)
    assert inst.sync_look_to_chat(LOOK_TAG, "initial reply")
    assert store.flush()
    assert store.list("look-cat")
    original_latest = SessionStore.latest

    def delete_after_latest(session_store, character_id):
        session = original_latest(session_store, character_id)
        if session is not None:
            assert session_store.delete(session)
            assert session_store.flush()
        return session

    monkeypatch.setattr(SessionStore, "latest", delete_after_latest)
    assert look_session_sync.append_look_turn(view, LOOK_TAG, "late reply") is False
    assert store.flush(timeout=10)
    assert store.list("look-cat") == []


def test_fallback_character_is_never_the_global_default(tmp_path):
    """角色取每宠视图，不是全局面那个出厂默认残留（否则串进别人的会话）。"""
    inst, view = _make_instance(tmp_path)
    assert view.get("character") != catalog.DEFAULT_CHARACTER, (
        "前提：本用例选的角色必须不是出厂默认，断言才有区分度")

    inst.sync_look_to_chat(LOOK_TAG, "看到了。")

    store = _store_for(view)
    assert store.flush(timeout=10)
    assert store.list("look-cat"), "问答必须写进档案选定角色的会话"
    assert not store.list(catalog.DEFAULT_CHARACTER), "不许串到出厂默认角色的会话"


def test_fallback_keeps_the_per_pet_session_directory(tmp_path):
    """子宠的兜底写盘落在自己的 ``sessions-slot-N``，身份与会话目录同源。"""
    inst, view = _make_instance(tmp_path, character="look-dog", slot=1)

    inst.sync_look_to_chat(LOOK_TAG, "汪。")

    store = _store_for(view)
    assert store.root.name == "sessions-slot-1", store.root
    assert store.flush(timeout=10)
    assert store.list("look-dog")
    assert not SessionStore(view.dir, "slot-0").list("look-dog"), (
        "主宠的会话目录里不许出现子宠的识屏问答")


def test_open_chat_window_branch_still_routes_to_append_look_sync(tmp_path):
    """既有分支不回归：聊天窗存在时走窗口内同步，不另写会话文件。"""
    inst, view = _make_instance(tmp_path)
    calls = []
    inst.chat_window = SimpleNamespace(
        append_look_sync=lambda user_text, reply: calls.append((user_text, reply)))

    inst.chat_window.append_look_sync = lambda user_text, reply: False
    assert inst.sync_look_to_chat(LOOK_TAG, "窗口在，走窗口。") is False

    inst.chat_window.append_look_sync = lambda user_text, reply: calls.append((user_text, reply)) or True
    assert inst.sync_look_to_chat(LOOK_TAG, "窗口在，走窗口。") is True
    assert calls == [(LOOK_TAG, "窗口在，走窗口。")]
    store = _store_for(view)
    assert store.flush(timeout=10)
    assert not store.list("look-cat"), "窗口内同步不该再落一份会话文件"


def test_failure_log_names_slot_character_and_directory(tmp_path, caplog, monkeypatch):
    """那处 ``except`` 的日志必须能定位：槽位身份 / 角色 / 目录 + 原始栈。"""
    view = route_settings_config(Config(base=tmp_path, instance_id="slot-2"))
    result = pet_profiles.write_profile_settings(view.dir, 2, {"character": "look-owl"})
    assert result.status == "ok", result
    view.reload()

    class _BrokenStore(SessionStore):
        def latest(self, character_id):
            raise RuntimeError("磁盘被占用（本用例注入）")

    monkeypatch.setattr(root_store_module(), "SessionStore", _BrokenStore)

    with caplog.at_level(logging.ERROR, logger=look_session_sync.__name__):
        look_session_sync.append_look_turn(view, LOOK_TAG, "答复")

    records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(records) == 1, [r.getMessage() for r in records]
    record = records[0]
    assert record.exc_info is not None, "整段异常不许被静默吞掉（要留 traceback）"
    message = record.getMessage()
    assert "instance='slot-2'" in message, message
    assert "character='look-owl'" in message, message
    assert f"dir={view.dir!r}" in message, message


def root_store_module():
    """``services.look_session_sync`` 里延迟 import 的那个模块对象。"""
    import pet.chat.session_store as module

    return module
