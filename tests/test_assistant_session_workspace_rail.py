# -*- coding: utf-8 -*-
"""会话落盘工作区与侧栏按工作区分区回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QListWidgetItem  # noqa: E402

from pet.assistant import chrome as chrome_mod  # noqa: E402
from pet.assistant import harness_sessions as hs_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat.models import ChatMessage, ChatSession  # noqa: E402
from pet.chat.session_store import SessionMeta, SessionStore  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_chat_session_and_sidecar_roundtrip_workspace(tmp_path):
    store = SessionStore(str(tmp_path))
    ws = str(tmp_path / "proj-alpha")
    s = asst_session.new_session(Config(base=tmp_path), workspace=ws)
    s.messages.append(ChatMessage("user", "hello"))
    assert store.save(s) is True
    assert store.flush(timeout=5.0) is True

    loaded = store.load(s.session_id, asst_session.character_id())
    assert loaded is not None
    assert loaded.workspace == ws

    metas = store.list_meta(asst_session.character_id())
    assert len(metas) == 1
    assert metas[0].workspace == ws


def test_legacy_session_and_sidecar_without_workspace_stay_valid(tmp_path):
    store = SessionStore(str(tmp_path))
    s = ChatSession.create(asst_session.character_id(), "", "")
    s.messages.append(ChatMessage("user", "legacy"))
    assert store.save(s) is True
    assert store.flush(timeout=5.0) is True

    raw = (tmp_path / "sessions" / asst_session.character_id() / f"{s.session_id}.json").read_text(encoding="utf-8")
    assert "workspace" not in json.loads(raw)

    metas = store.list_meta(asst_session.character_id())
    assert len(metas) == 1
    assert metas[0].workspace == ""


def test_harness_session_index_persists_workspace(tmp_path):
    cfg = Config(base=tmp_path)
    ws = str(tmp_path / "repo-beta")
    hs_mod.note_session(cfg, "session:w1", title="重构侧栏", workspace=ws)
    metas = hs_mod.list_sessions(cfg)
    assert len(metas) == 1
    assert metas[0].workspace == ws
    assert metas[0].as_dict()["workspace"] == ws
