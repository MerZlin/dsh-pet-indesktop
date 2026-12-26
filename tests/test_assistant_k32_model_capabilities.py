# -*- coding: utf-8 -*-
"""K32 正式面板模型能力/思考档位接线测试：复用生产 model_switcher 与 command_center 核心。

只把引擎进程 RPC 与它的 store 写盘替换成进程内确定性边界；`AiSettingsClient`、
`ModelSwitchService`、`model_switcher`、`command_center`、`model_caps`、
`harness_attachments` 与 K32 面板/设置页/输入台全部跑真实代码。不启动子进程、不访问网络。
"""
from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel

from pet.config import Config
from pet.assistant import harness_attachments as attach_mod
from pet.assistant import harness_session as hsm
from pet.assistant import model_caps
from pet.assistant import model_switcher
from pet.assistant.k32_ui import panel as k32_panel_mod
from pet.assistant.k32_ui.panel import K32RecoveredPanel

_REAL_K32_ENSURE_READY = __import__(
    "pet.assistant.k32_ui.backend", fromlist=["K32BackendController"]
).K32BackendController.ensure_ready


def _pump(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _pump_until(cond, timeout_s=10.0):
    import time
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        _pump(25)
    QApplication.processEvents()
    return bool(cond())


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance()
    if inst is None:
        inst = QApplication([])
    return inst


class FakeCasClient:
    """引擎 config.get/config.patch 的进程内替身，同时维护 store sqlite 供只读连接事实使用。"""

    failure = None
    _closed = None
    closed = False
    connection_usable = True

    def __init__(self, store_dir: Path, document: dict):
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.store_dir / "harness.sqlite3"
        self.docs: dict[str, dict] = {"harness.connections": copy.deepcopy(document)}
        self.revisions: dict[str, int] = {"harness.connections": 1}
        self._init_db()

    def _init_db(self):
        con = sqlite3.connect(str(self.db_path))
        try:
            con.execute("CREATE TABLE IF NOT EXISTS config_documents (namespace TEXT PRIMARY KEY, document TEXT, revision INTEGER)")
            con.execute("DELETE FROM config_documents WHERE namespace=?", ("harness.connections",))
            con.execute(
                "INSERT INTO config_documents(namespace, document, revision) VALUES(?,?,?)",
                ("harness.connections", json.dumps(self.docs["harness.connections"], ensure_ascii=False), self.revisions["harness.connections"]),
            )
            con.commit()
        finally:
            con.close()

    def _sync_sqlite(self, ns):
        con = sqlite3.connect(str(self.db_path))
        try:
            con.execute("INSERT OR REPLACE INTO config_documents(namespace, document, revision) VALUES(?,?,?)",
                        (ns, json.dumps(self.docs[ns], ensure_ascii=False), self.revisions[ns]))
            con.commit()
        finally:
            con.close()

    def call(self, method: str, params=None):
        params = dict(params or {})
        ns = params.get("namespace", "harness.connections")
        if method == "config.get":
            doc = copy.deepcopy(self.docs.get(ns, {}))
            return {"document": doc, "revision": self.revisions.get(ns, 0)}
        if method == "config.patch":
            expected = int(params.get("expectedRevision") or 0)
            cur_rev = int(self.revisions.get(ns, 0))
            cur_doc = copy.deepcopy(self.docs.get(ns, {}))
            if expected != cur_rev:
                return {"kind": "config.patch.conflict", "currentRevision": cur_rev,
                        "currentDocument": cur_doc, "namespace": ns, "differences": []}
            merged = {**cur_doc, **copy.deepcopy(dict(params.get("patch") or {}))}
            self.docs[ns] = merged
            self.revisions[ns] = cur_rev + 1
            if ns == "harness.connections":
                self._sync_sqlite(ns)
            return {"kind": "config.patch.committed", "namespace": ns,
                    "revision": self.revisions[ns], "document": copy.deepcopy(merged),
                    "activation": "next_turn", "replayed": False}
        if method == "runtime.describe":
            return {"workspaceRoot": params.get("workspaceRoot") or ""}
        if method == "config.validate":
            return {"errors": []}
        raise AssertionError(f"unexpected RPC in unit test: {method} {params}")


def _doc():
    return {
        "connections": [{
            "connectionId": "conn:one", "label": "测试连接", "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:9/v1",
            "models": [
                {"id": "m-alpha", "facts": {
                    "imageInput": {"state": False, "source": "user"},
                    "contextWindow": {"value": 256000, "source": "user"},
                    "reasoningEfforts": {"value": ["low", "high"], "source": "user"},
                }},
                {"id": "m-beta", "facts": {
                    "imageInput": {"state": True, "source": "user"},
                    "contextWindow": {"value": 500000, "source": "user"},
                    "reasoningEfforts": {"value": ["low", "medium"], "source": "user"},
                }},
                {"id": "m-plain", "facts": {}},
            ],
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "m-alpha"},
    }


def _panel(app, tmp_path, monkeypatch, doc=None):
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", hsm.ENGINE_STDIO)
    cfg.set("assistant_harness_root", str(tmp_path / "store"))
    cfg.set("chat_agent_write_root", str(tmp_path / "ws"))
    cfg.set("chat", {
        "enabled": True, "active_provider": "p1",
        "providers": {"p1": {"name": "P1", "base_url": "http://127.0.0.1:9", "model": "m-alpha", "chat_path": "/chat/completions"}},
    })
    cfg.save()
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    fake = FakeCasClient(tmp_path / "store", doc or _doc())

    monkeypatch.setattr(k32_panel_mod.K32RecoveredPanel, "_try_idle_prewarm_settings", lambda self: None)
    from pet.assistant.k32_ui.backend import K32BackendController
    monkeypatch.setattr(K32BackendController, "ensure_ready", lambda self: None)
    win = K32RecoveredPanel(cfg, workspace=str(tmp_path / "ws"))
    win.controller._ready = True
    win.controller._client_ref = fake
    monkeypatch.setattr(win.controller, "live_client", lambda: fake)
    fake_assistant = SimpleNamespace(
        available=lambda: True,
        unavailable_reason=lambda: "",
        client=lambda: fake,
        workspace=str(tmp_path / "ws"),
        args=(),
        apply_capability_policy=lambda: None,
        submit_refusal=lambda: "",
    )
    win.controller._assistant = fake_assistant
    win.show()
    _pump(50)
    return win, cfg, fake


def _close_win(win):
    win._close_confirmed = True
    win.close()
    _pump(60)


def test_k32_model_menu_uses_production_populate_and_pill_shows_effort(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    try:
        win.open_model_menu()
        _pump(50)
        menu = getattr(win, "_model_menu", None)
        menus = [w for w in app.topLevelWidgets() if w.objectName() == "assistant-model-menu" and w.isVisible()]
        m = menu if menu is not None else (menus[-1] if menus else None)
        assert m is not None and m.isVisible()
        actions = m.actions()
        texts = [a.text() for a in actions]
        assert model_switcher.REASONING_EFFORT_SECTION in texts, texts
        rows = [a for a in actions if a.data() is not None]
        assert [a.data() for a in rows] == ["", "none", "low", "high"], [a.data() for a in rows]
        auto_row = next(a for a in rows if a.data() == "")
        assert auto_row.isChecked() is True and auto_row.text() == "自动"
        high_row = next(a for a in rows if a.data() == "high")
        high_row.trigger()
        _pump(60)
        assert cfg.get("chat_reasoning_effort") == "high"
        assert "m-alpha" in win.composer.model_btn.text() and "高" in win.composer.model_btn.text(), win.composer.model_btn.text()
        assert "高" in win.composer.model_btn.toolTip()
    finally:
        _close_win(win)


def test_k32_effort_command_list_switch_save_and_undeclared_via_real_bridge(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    try:
        win.show_page("chat")
        win.handle_command_text("/effort list")
        _pump(30)
        listed = win.state_text()
        assert "m-alpha" in listed and "low" in listed and "high" in listed, listed
        assert cfg.get("chat_reasoning_effort", "") in ("", None)

        # Real composer typing + Enter path for /effort high
        win.set_input_text("/effort high")
        win.composer.edit.setFocus()
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        _pump(80)
        assert cfg.get("chat_reasoning_effort") == "high"
        assert Config(base=cfg.dir.parent).get("chat_reasoning_effort") == "high"
        assert "已设为" in win.state_text() and "下一轮生效" in win.state_text(), win.state_text()
        assert "m-alpha" in win.composer.model_btn.text() and "高" in win.composer.model_btn.text(), win.composer.model_btn.text()

        win.handle_command_text("/effort low")
        _pump(40)
        assert cfg.get("chat_reasoning_effort") == "low" and "低" in win.composer.model_btn.text()

        win.handle_command_text("/effort bogus-level")
        _pump(40)
        assert "不支持这个思考档位" in win.state_text(), win.state_text()
        assert cfg.get("chat_reasoning_effort") == "low"

        win.handle_command_text("/effort auto")
        _pump(40)
        assert cfg.get("chat_reasoning_effort") == "" and win.composer.model_btn.text() == "m-alpha"

        # Switch active ref to m-plain which declares no effort levels -> no fake effort option
        fake.docs["harness.connections"]["assistantModelRef"]["modelId"] = "m-plain"
        fake._sync_sqlite("harness.connections")
        win.refresh_status()
        before_plain_cfg = cfg.get("chat_reasoning_effort")
        win.handle_command_text("/effort low")
        _pump(40)
        assert "没有声明可用档位" in win.state_text(), {"stateText": win.state_text(), "effort": cfg.get("chat_reasoning_effort")}
        assert cfg.get("chat_reasoning_effort") == before_plain_cfg, "未声明档位时不得伪造写盘"
    finally:
        _close_win(win)


def test_k32_menu_switch_model_reuses_cas_core_without_fact_cross_bleed(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    try:
        win.open_model_menu()
        _pump(50)
        menus = [w for w in app.topLevelWidgets() if w.objectName() == "assistant-model-menu" and w.isVisible()]
        m = menus[-1]
        act_beta = next(a for a in m.actions() if "m-beta" in a.text() and not a.isSeparator())
        act_beta.trigger()
        _pump(80)
        doc = fake.docs["harness.connections"]
        assert doc["assistantModelRef"]["modelId"] == "m-beta"
        assert cfg.chat_settings().active_config.model == "m-beta"
        # New semantics: auto ("") does not fake a level on the pill; explicit menu pick shows it.
        assert "m-beta" in win.composer.model_btn.text(), win.composer.model_btn.text()
        win.open_model_menu()
        _pump(40)
        m2 = win._model_menu
        medium_act = next(a for a in m2.actions() if a.data() == "medium")
        medium_act.trigger()
        _pump(60)
        assert cfg.get("chat_reasoning_effort") == "medium" and "m-beta" in win.composer.model_btn.text() and "中" in win.composer.model_btn.text(), win.composer.model_btn.text()
        alpha, beta = doc["connections"][0]["models"][:2]
        assert alpha["facts"]["imageInput"] == {"state": False, "source": "user"}
        assert alpha["facts"]["contextWindow"]["value"] == 256000
        assert beta["facts"]["imageInput"] == {"state": True, "source": "user"}
        assert beta["facts"]["reasoningEfforts"]["value"] == ["low", "medium"]
    finally:
        _close_win(win)


def test_k32_settings_effort_changed_refreshes_pill_without_double_config_write(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    writes = []
    orig_set = cfg.set

    def counting_set(key, value, *args, **kwargs):
        if key == hsm.REASONING_EFFORT_CONFIG_KEY:
            writes.append(value)
        return orig_set(key, value, *args, **kwargs)

    try:
        built = win.settings_page.ensure_built()
        assert built is True
        aiw = win.settings_page._ai_window
        assert aiw is not None
        _pump(1200)
        # Ensure ModelFactsEditor is configured with config and bound to m-alpha row
        editor = aiw.model_facts
        assert editor._config is cfg or editor._config is not None
        editor.set_config(cfg)
        editor.reset(fake.docs["harness.connections"]["connections"][0]["models"], "m-alpha",
                     connection="conn:one", known={})
        monkeypatch.setattr(cfg, "set", counting_set)
        editor.set_effort_declaration(["low", "high"])
        editor.choose_effort("low")
        _pump(100)
        assert cfg.get("chat_reasoning_effort") == "low"
        assert writes == ["low"], f"K32 重复写了 chat_reasoning_effort：{writes}"
        assert "低" in win.composer.model_btn.text(), win.composer.model_btn.text()
    finally:
        _close_win(win)


def test_k32_attachment_picker_gate_follows_image_fact_tristate(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    png = tmp_path / "pic.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    txt = tmp_path / "note.txt"
    txt.write_text("hello", encoding="utf-8")
    try:
        # unsupported imageInput
        doc = fake.docs["harness.connections"]
        doc["connections"][0]["models"][0]["facts"]["imageInput"] = {"state": False, "source": "user"}
        fake._sync_sqlite("harness.connections")
        win._refresh_image_pick_gate()
        _pump(30)
        attach_btn = getattr(win.composer, "attach_btn", None)
        assert attach_btn is not None, "Composer 未暴露 attach_btn 以同步生产图片选择闸"
        assert "不能看图" in attach_btn.toolTip()
        notices = []
        win.composer.attachmentNotice.connect(lambda text, warn: notices.append(text))
        win.composer.add_attachment(str(png))
        _pump(20)
        assert str(png) not in win.composer.attachment_paths
        assert notices and "图片" in notices[-1]
        win.composer.add_attachment(str(txt))
        assert str(txt) in win.composer.attachment_paths

        captured = []
        monkeypatch.setattr(QFileDialog, "getOpenFileNames",
                            staticmethod(lambda *a: (captured.append(a[-1]) or ([], ""))))
        win.composer.pick_attachment()
        assert captured and "*.png" not in captured[-1].split(";;")[0], captured

        # supported imageInput -> picker filter & add accept png again
        doc["connections"][0]["models"][0]["facts"]["imageInput"] = {"state": True, "source": "user"}
        fake._sync_sqlite("harness.connections")
        win._refresh_image_pick_gate()
        captured.clear()
        win.composer.pick_attachment()
        from pet.chat.attachments import dialog_filter
        assert captured and captured[-1] == dialog_filter()
        win.composer.add_attachment(str(png))
        assert str(png) in win.composer.attachment_paths
    finally:
        _close_win(win)


def test_effort_decl_controls_render_plain_labels_without_switch_overlay(app):
    import shiboken6
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QPushButton
    from pet.assistant.settings_sections import ModelFactsEditor

    ed = ModelFactsEditor(self_disclosure=False)
    try:
        for level in ("low", "medium", "high"):
            box = ed.effort_decl_checks[level]
            assert isinstance(box, QPushButton) and box.isCheckable(), f"{level} 不是可切换档位按钮"
            fm = box.fontMetrics()
            assert box.sizeHint().width() >= fm.horizontalAdvance(box.text()) + 20
        low = ed.effort_decl_checks["low"]
        before = low.isChecked()
        QTest.mouseClick(low, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(low.width() // 2, low.height() // 2))
        assert low.isChecked() is not before, "真实鼠标事件没有切换档位按钮"
    finally:
        shiboken6.delete(ed)


def _allow_alpha_images(win, fake):
    doc = fake.docs["harness.connections"]
    doc["connections"][0]["models"][0]["facts"]["imageInput"] = {"state": True, "source": "user"}
    fake._sync_sqlite("harness.connections")
    win.refresh_status()
    win._refresh_image_pick_gate()


def test_k32_image_only_send_sends_minimal_prompt_and_clears_chips(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    _allow_alpha_images(win, fake)
    from PIL import Image, ImageDraw
    png = tmp_path / "marker-FISH739.png"
    img = Image.new("RGB", (640, 200), "white")
    ImageDraw.Draw(img).text((20, 80), "FISH739", fill="black")
    img.save(str(png))
    sent = []
    real_client = fake

    class _StubTurn:
        consumer_busy = False
        client = real_client

        def start(self):
            pass

    def fake_submit(sid, text, files):
        sent.append((text, list(files)))
        return _StubTurn(), sid, text, "m-alpha", {}, {"kind": "ok"}

    monkeypatch.setattr(win.controller, "_submit_turn_sync", fake_submit)
    monkeypatch.setattr(win.controller, "_subscribe_questions_sync", lambda *a, **k: None)
    try:
        win.show_page("chat")
        win.composer.add_attachment(str(png))
        win.set_input_text("")
        _pump(30)
        assert win.composer.attachment_paths == [str(png)]
        assert win.composer.send_btn.property("empty") is False, "只有图片附件时发送钮不得呈现空禁用态"
        before_turns = len(win._optimistic_blocks)
        win.composer.edit.setFocus()
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        assert _pump_until(lambda: bool(sent) and not win.controller._preparing, 10.0)
        _pump(80)
        prompt_text, sent_files = sent[0]
        assert prompt_text and "FISH739" not in prompt_text, prompt_text
        assert sent_files == [str(png)]
        assert win.composer.attachment_paths == []
        assert not win.composer.attach_host.isVisibleTo(win)
        assert win.composer.input_text() == ""
        assert len(win._optimistic_blocks) <= before_turns
    finally:
        win.controller._active_turn = None
        _close_win(win)


def test_k32_stage_failure_restores_both_typed_text_and_attachment_chips(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    _allow_alpha_images(win, fake)
    missing_png = tmp_path / "nonexistent-fish-xyz.png"
    assert not missing_png.exists()
    try:
        win.show_page("chat")
        win.composer.add_attachment(str(missing_png))
        assert win.composer.attachment_paths == [str(missing_png)]
        typed = "这张失败图片附带的一段说明文字"
        win.set_input_text(typed)
        win.composer.edit.setFocus()
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        ok = _pump_until(
            lambda: win.composer.input_text() == typed
            and win.composer.attachment_paths == [str(missing_png)]
            and not win.controller._preparing, 15.0)
        _pump(80)
        assert ok, {"text": win.composer.input_text(), "files": win.composer.attachment_paths,
                    "notice": win.state_text()}
        assert win.composer.attach_host.isVisibleTo(win), "失败恢复后附件芯片宿主必须重新可见"

        # 纯图片（无文字）提交 stage 失败：附件芯片恢复，且不塞入合成的看图提示词
        win.composer.clear_attachments()
        win.set_input_text("")
        win.composer.add_attachment(str(missing_png))
        win.composer.edit.setFocus()
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        ok2 = _pump_until(
            lambda: win.composer.attachment_paths == [str(missing_png)]
            and not win.controller._preparing, 15.0)
        _pump(80)
        assert ok2, {"files": win.composer.attachment_paths, "notice": win.state_text()}
        assert win.composer.input_text() == "", win.composer.input_text()
    finally:
        _close_win(win)


def test_k32_non_openai_protocol_pill_hides_effort_and_menu_keeps_notice(app, tmp_path, monkeypatch):
    from pet.assistant import command_center

    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    try:
        cfg.set("chat_reasoning_effort", "high")
        cfg.save()
        win.refresh_status()
        assert "高" in win.composer.model_btn.text(), win.composer.model_btn.text()
        assert command_center.current_model_protocol(win) == "openai_chat"
        from pet.assistant.ai_settings import AiSettingsWindow
        monkeypatch.setattr(AiSettingsWindow, "_schedule_auto_discover", lambda self: None)
        win.show_page("settings", settings_tab="models")
        assert _pump_until(lambda: win.settings_page._ai_window is not None)
        editor = win.settings_page._ai_window.model_facts
        assert editor.effort_row.isVisibleTo(win.settings_page._ai_window)

        def reload_editor():
            win.settings_page._ai_window.reload()
            assert win.settings_page._ai_window.wait_for_idle()

        doc = fake.docs["harness.connections"]
        for proto in ("anthropic", "anthropic_messages", "gemini", "gemini_generate_content"):
            doc["connections"][0]["protocol"] = proto
            doc["assistantModelRef"]["protocol"] = proto
            fake._sync_sqlite("harness.connections")
            assert command_center.current_model_protocol(win) == proto
            reload_editor()
            assert editor.effort_decl_row.isHidden()
            assert editor.effort_row.isHidden()
            assert not editor.effort_combo.isEnabled()
            win.refresh_status()
            assert win._reasoning_effort_label == ""
            assert "高" not in win.composer.model_btn.text(), (proto, win.composer.model_btn.text())
            assert "m-alpha" in win.composer.model_btn.text()
            assert cfg.get("chat_reasoning_effort") == "high", "协议门控不得改写用户已选档位配置"

            win.open_model_menu()
            _pump(60)
            menu = win._model_menu
            assert menu is not None
            texts = [a.text() for a in menu.actions()]
            assert model_switcher.REASONING_EFFORT_PROTOCOL_UNAVAILABLE_NOTE in texts, texts
            note_act = next(a for a in menu.actions()
                            if a.text() == model_switcher.REASONING_EFFORT_PROTOCOL_UNAVAILABLE_NOTE)
            assert not note_act.isEnabled()
            assert win._reasoning_effort_label == ""
            assert "高" not in win.composer.model_btn.text(), (proto, win.composer.model_btn.text())
            menu.close()
            _pump(30)

        doc["connections"][0]["protocol"] = "openai_chat"
        doc["assistantModelRef"]["protocol"] = "openai_chat"
        fake._sync_sqlite("harness.connections")
        reload_editor()
        assert editor.effort_row.isVisibleTo(win.settings_page._ai_window)
        assert editor.effort_combo.isEnabled()
        win.refresh_status()
        assert "高" in win.composer.model_btn.text(), win.composer.model_btn.text()
        assert win._reasoning_effort_label == "高"
    finally:
        _close_win(win)


def test_k32_model_menu_effort_section_header_renders_text_not_invisible_separator(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    try:
        win.open_model_menu()
        _pump(60)
        menu = win._model_menu
        assert menu is not None
        headers = [a for a in menu.actions() if a.text() == model_switcher.REASONING_EFFORT_SECTION]
        assert headers and any(not a.isSeparator() for a in headers), (
            "Windows QMenu 对 separator=True 的 addSection 只画线不画字，思考档位段头必须转成非 separator 文本项")
        img = menu.grab().toImage()
        menu.close()
    finally:
        _close_win(win)


class _FakeRecClient:
    def __init__(self, owner):
        self.owner = owner
        self.closed = False
        self.failure = None
        self.connection_usable = True

    def call(self, method, params=None):
        return {}


class _FakeRecAssistant:
    instances = []
    events = []

    def __init__(self, config, **kwargs):
        self.config = config
        self.kwargs = dict(kwargs)
        self.script = str(kwargs.get("script") or "")
        self.closed = False
        self.policy_calls = 0
        self._client = None
        type(self).instances.append(self)
        type(self).events.append(("assistant_init", self.script or "main"))

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def submit_refusal(self):
        return ""

    def apply_capability_policy(self):
        self.policy_calls += 1
        return False

    def client(self):
        type(self).events.append(("client_open", self.script or "main"))
        if self._client is None or self._client.closed:
            self._client = _FakeRecClient(self)
        return self._client

    def close(self):
        self.closed = True
        if self._client is not None:
            self._client.closed = True
        type(self).events.append(("assistant_close", self.script or "main"))


def _fresh_recovery_ctrl(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    ctrl = win.controller
    _pump_until(lambda: not ctrl._starting and not ctrl._work_callbacks, 10.0)
    _FakeRecAssistant.instances = []
    _FakeRecAssistant.events = []
    old_a = ctrl._assistant
    if old_a is not None:
        try:
            old_a.close()
        except Exception:
            pass
    ctrl._assistant = None
    ctrl._client_ref = None
    ctrl._ready = False
    ctrl._starting = False
    from pet.assistant.k32_ui.backend import K32BackendController
    monkeypatch.setattr(ctrl, "live_client", K32BackendController.live_client.__get__(ctrl, K32BackendController))
    monkeypatch.setattr("pet.assistant.k32_ui.backend.HarnessAssistant", _FakeRecAssistant)
    return win, cfg, fake, ctrl


def test_k32_settings_models_page_builds_via_recovery_client_when_engine_not_ready(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    ctrl = win.controller
    ctrl._ready = False
    ctrl._assistant = None
    ctrl._client_ref = None
    monkeypatch.setattr(ctrl, "config_client", lambda: fake, raising=False)
    monkeypatch.setattr(ctrl, "live_client", lambda: (_ for _ in ()).throw(AssertionError("main live_client called")))
    try:
        assert not win.settings_page._built
        built = win.settings_page.ensure_built()
        assert built is True, "主引擎未就绪时模型设置页必须能装配"
        assert win.settings_page._ai_window is not None
        assert win.settings_page._ai_window.model_facts is not None
    finally:
        _close_win(win)


def test_k32_config_client_recovery_script_spec_reuse_and_release(app, tmp_path, monkeypatch):
    win, cfg, fake, ctrl = _fresh_recovery_ctrl(app, tmp_path, monkeypatch)
    try:
        main_a = _FakeRecAssistant(cfg)
        main_client = main_a.client()
        ctrl._assistant = main_a
        ctrl._client_ref = main_client
        ctrl._ready = True
        assert ctrl.config_client() is main_client
        assert not any(i.script for i in _FakeRecAssistant.instances), "主客户端健康时不得多开恢复服务"

        ctrl._ready = False
        rc = ctrl.config_client()
        rec_instances = [i for i in _FakeRecAssistant.instances if i.script]
        assert len(rec_instances) == 1 and rc is rec_instances[0].client()
        rec_a = rec_instances[0]
        assert main_a.closed, "进入恢复配置服务前必须释放主失败实例，避免主服务与恢复服务并存"
        close_idx = _FakeRecAssistant.events.index(("assistant_close", "main"))
        rec_open_idx = _FakeRecAssistant.events.index(("client_open", rec_a.script))
        assert close_idx < rec_open_idx

        spec = json.loads(Path(rec_a.script).read_text(encoding="utf-8"))
        assert spec == {
            "providerId": "config-recovery", "modelId": "config-only",
            "limits": {"contextWindow": 4096, "maxOutputTokens": 1024}, "turns": [],
        }, spec
        assert ctrl.config_client() is rc
        assert len([i for i in _FakeRecAssistant.instances if i.script]) == 1

        script_file = Path(rec_a.script)
        ctrl.release_recovery_service()
        assert rec_a.closed and not script_file.exists(), "释放恢复服务必须关闭实例并清理临时 script 文件"
        rc2 = ctrl.config_client()
        assert rc2 is not None and rc2 is not rc
    finally:
        _close_win(win)


def test_k32_ensure_ready_releases_recovery_then_starts_fresh_main(app, tmp_path, monkeypatch):
    win, cfg, fake, ctrl = _fresh_recovery_ctrl(app, tmp_path, monkeypatch)
    try:
        stale_main = _FakeRecAssistant(cfg)
        ctrl._assistant = stale_main
        ctrl._ready = False
        ctrl.config_client()
        rec_a = [i for i in _FakeRecAssistant.instances if i.script][0]
        script_dir = Path(rec_a.script).parent
        monkeypatch.setattr(ctrl, "refresh_sessions", lambda: None)
        monkeypatch.setattr(ctrl, "refresh_model_catalog", lambda: None)
        monkeypatch.setattr(ctrl, "refresh_workspace_labels", lambda: "ws")
        from pet.assistant.k32_ui.backend import K32BackendController
        monkeypatch.setattr(ctrl, "ensure_ready", _REAL_K32_ENSURE_READY.__get__(ctrl, K32BackendController))

        ctrl.ensure_ready()
        assert _pump_until(lambda: ctrl._ready and not ctrl._starting, 10.0), "修复后 ensure_ready 应启动新的主实例并置 ready"
        assert ctrl._recovery_assistant is None and rec_a.closed
        assert not script_dir.exists(), "主引擎启动前恢复临时脚本目录必须已删除"
        fresh_main = ctrl._assistant
        assert fresh_main is not stale_main and fresh_main is not None and stale_main.closed
        assert fresh_main.policy_calls >= 1, "新主实例启动链路须执行 apply_capability_policy"
        rec_close_idx = max(i for i, e in enumerate(_FakeRecAssistant.events)
                            if e == ("assistant_close", rec_a.script))
        main_open_after = next(i for i in range(rec_close_idx + 1, len(_FakeRecAssistant.events))
                               if _FakeRecAssistant.events[i] == ("client_open", "main"))
        assert rec_close_idx < main_open_after
    finally:
        _close_win(win)


def test_k32_close_backend_releases_recovery_service(app, tmp_path, monkeypatch):
    win, cfg, fake, ctrl = _fresh_recovery_ctrl(app, tmp_path, monkeypatch)
    win._close_confirmed = True
    ctrl.config_client()
    rec_a = [i for i in _FakeRecAssistant.instances if i.script][0]
    script_file = Path(rec_a.script)
    assert script_file.is_file()
    ctrl.close_backend()
    assert rec_a.closed and not script_file.exists(), "面板关闭释放后端时恢复服务与临时脚本必须同步收口"
    _close_win(win)


def test_k32_failed_model_save_conflict_keeps_draft_and_never_reconnects(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    ctrl = win.controller
    ctrl._ready = False
    ctrl._assistant = None
    ctrl._client_ref = None
    patch_calls = []
    orig_call = fake.call

    def recording_call(method, params=None):
        if method == "config.patch":
            patch_calls.append(dict(params or {}))
        return orig_call(method, params)

    monkeypatch.setattr(fake, "call", recording_call)
    monkeypatch.setattr(ctrl, "config_client", lambda: fake)
    saved_signals = []
    win.settings_page.modelConfigurationSaved.connect(lambda: saved_signals.append(1))
    ensure_calls = []
    monkeypatch.setattr(ctrl, "ensure_ready", lambda: ensure_calls.append(1))
    try:
        assert win.settings_page.ensure_built() is True
        aiw = win.settings_page._ai_window
        editor = aiw.model_facts
        editor.set_config(cfg)
        assert _pump_until(lambda: editor._model == "m-alpha", 15.0), f"editor._model={editor._model}"
        _pump(200)
        # Another writer advances the store revision after our draft loaded -> real config.patch.conflict.
        fake.revisions["harness.connections"] = int(fake.revisions.get("harness.connections", 1)) + 1
        cidx = editor.window_combo.findData("custom")
        if cidx >= 0:
            editor.window_combo.setCurrentIndex(cidx)
        editor.window_edit.setText("333333")
        editor.window_edit.editingFinished.emit()
        pump_end = __import__("time").monotonic() + 15.0
        while __import__("time").monotonic() < pump_end:
            _pump(100)
            if patch_calls and aiw.status.text().strip() and getattr(aiw, "_pending_status_text", "x") == "":
                break
        _pump(400)
        assert patch_calls, "窗口预设改动必须走到 config.patch RPC"
        assert saved_signals == [] and ensure_calls == [], "冲突保存失败不得发出 saved/modelConfigurationSaved 或触发重连"
        assert editor.edits, "冲突后编辑器草稿 edits 必须保留"
        assert aiw.status.text().strip(), "保存冲突必须在状态行给出明确可见提示"
        assert not ctrl._ready
    finally:
        _close_win(win)


def test_k32_one_click_send_while_not_ready_auto_sends_once_on_ready(app, tmp_path, monkeypatch):
    win, cfg, fake = _panel(app, tmp_path, monkeypatch)
    ctrl = win.controller
    ctrl._ready = False
    ctrl._starting = False
    ready_calls = []
    monkeypatch.setattr(ctrl, "ensure_ready", lambda: ready_calls.append(1))
    sent = []

    class _T:
        client = fake

        def start(self):
            pass

    monkeypatch.setattr(ctrl, "_submit_turn_sync",
                        lambda sid, text, files: (sent.append((text, list(files))) or (_T(), sid, text, "m-alpha", {}, {})))
    monkeypatch.setattr(ctrl, "_subscribe_questions_sync", lambda *a, **k: None)
    try:
        win.show_page("chat")
        win.set_input_text("恢复后只点一次就发出去")
        win.composer.edit.setFocus()
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        _pump(50)
        assert win.input_text() == "恢复后只点一次就发出去", "未就绪时不得清空用户输入"
        assert ready_calls == [1] and sent == []

        ctrl._ready = True
        win._on_ready_changed(True, "")
        _pump(80)
        assert [s[0] for s in sent] == ["恢复后只点一次就发出去"], sent
        assert win.input_text() == ""

        ctrl._ready = False
        win.set_input_text("引擎仍未好就先留着")
        win.composer.edit.setFocus()
        QTest.keyClick(win.composer.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        _pump(30)
        win._on_ready_changed(False, "配置仍不完整")
        _pump(50)
        assert len(sent) == 1 and win.input_text() == "引擎仍未好就先留着"
    finally:
        win.controller._active_turn = None
        _close_win(win)
