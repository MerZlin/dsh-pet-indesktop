# -*- coding: utf-8 -*-
"""`/model` 与顶栏模型菜单共用的切换行为：跨连接解析、引号、CAS 冲突与真实结果。

这里钉住的都是审计 B11 的反例：两个入口以前各写一份 load/patch/save，`/model`
只查当前连接、不剥引号、冲突不重读，成功时还拿旧草稿拼文档冒充保存结果。
"""

from __future__ import annotations

import copy
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QObject  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

from pet.assistant import ai_settings_entry  # noqa: E402
from pet.assistant import command_center as command_center_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import model_switcher  # noqa: E402
from pet.assistant.ai_settings_client import PAGE_MODELS  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def pump_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.001)
    return predicate()


class SwitchConnection:
    """可制造冲突 / 保存失败 / 服务端改写文档的 config 服务替身。"""

    def __init__(self, document, *, conflicts: int = 0, patch_error=None,
                 commit_transform=None, get_gate=None):
        self.document = copy.deepcopy(document)
        self.revision = 5
        self.conflicts = conflicts
        self.patch_error = patch_error
        self.commit_transform = commit_transform
        self.get_gate = get_gate
        self.calls: list[tuple[str, dict]] = []
        self.patches: list[dict] = []
        self.lock = threading.Lock()

    def call(self, method, params=None):
        payload = copy.deepcopy(dict(params or {}))
        with self.lock:
            self.calls.append((method, payload))
        if method == "config.schema":
            return {"protocols": ["openai_chat", "anthropic_messages"], "namespaces": []}
        if method == "config.get":
            if self.get_gate is not None:
                arrived, release = self.get_gate
                self.get_gate = None
                arrived.set()
                release.wait(2.0)
            if payload.get("namespace") == PAGE_MODELS:
                with self.lock:
                    return {"kind": "config.get", "namespace": PAGE_MODELS, "present": True,
                            "revision": self.revision,
                            "document": copy.deepcopy(self.document)}
            return {"revision": 1, "present": True, "document": {}}
        if method == "config.patch":
            with self.lock:
                self.patches.append(payload)
            if self.patch_error is not None:
                raise self.patch_error
            with self.lock:
                if self.conflicts > 0:
                    self.conflicts -= 1
                    self.revision += 1
                    # 模拟另一个窗口先写了一次：revision 前进，当前文档是赢家的。
                    self.document["connections"][0]["label"] = f"winner-{self.revision}"
                    return {"kind": "config.patch.conflict", "namespace": PAGE_MODELS,
                            "currentRevision": self.revision,
                            "currentDocument": copy.deepcopy(self.document),
                            "draft": copy.deepcopy(payload.get("patch") or {}),
                            "differences": [{"path": "assistantModelRef",
                                             "draft": payload.get("patch"),
                                             "current": self.document.get("assistantModelRef")}]}
                updated = copy.deepcopy(self.document)
                updated.update(copy.deepcopy(payload.get("patch") or {}))
                if self.commit_transform is not None:
                    updated = self.commit_transform(updated)
                self.document = copy.deepcopy(updated)
                self.revision += 1
                return {"kind": "config.patch", "namespace": PAGE_MODELS,
                        "committed": True, "activation": "nextTurn",
                        "revision": self.revision,
                        "document": copy.deepcopy(updated)}
        raise AssertionError(f"unexpected {method}")


class Panel(QObject):
    """两个入口真正读到的最小面板面：连接、配置、状态行。"""

    def __init__(self, tmp_path, connection, *, busy: bool = False):
        super().__init__()
        self.config = Config(base=tmp_path / "cfg")
        self.connection = connection
        self._config_link = lambda: connection
        self._busy = busy
        self.states: list[str] = []
        self.refreshed = 0
        settings = self.config.chat_settings()
        settings.active_config.model = "init-model"
        self.config.set_chat_settings(settings)

    def _set_state(self, text, **_kwargs):
        self.states.append(str(text))

    def refresh_status(self):
        self.refreshed += 1


def _two_model_document() -> dict:
    return {
        "connections": [{
            "connectionId": "conn:one", "label": "主连接", "protocol": "openai_chat",
            "baseUrl": "https://one.example.invalid/v1", "credentialRef": "provider/one",
            "models": [
                {"id": "model-a", "facts": {"contextWindow": 64000}},
                {"id": "model-b", "facts": {"contextWindow": 32000}},
            ],
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "model-a",
                              "protocol": "openai_chat"},
    }


def _two_connection_document() -> dict:
    return {
        "connections": [{
            "connectionId": "conn:one", "label": "主连接", "protocol": "openai_chat",
            "baseUrl": "https://one.example.invalid/v1", "credentialRef": "provider/one",
            "models": [{"id": "model-a", "facts": {}}],
        }, {
            "connectionId": "conn:two", "label": "力工连接", "protocol": "anthropic_messages",
            "baseUrl": "https://two.example.invalid/v1", "credentialRef": "provider/two",
            "models": [{"id": "model-b", "facts": {"contextWindow": 200000}}],
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "model-a",
                              "protocol": "openai_chat"},
    }


def test_slash_model_retries_a_concurrent_change_instead_of_giving_up(tmp_path):
    connection = SwitchConnection(_two_model_document(), conflicts=1)
    panel = Panel(tmp_path, connection)
    try:
        result = ai_settings_entry.command_model(panel, "model-b")
        assert isinstance(result, str) and result
        assert pump_until(lambda: bool(panel.states))
        assert "已切换为 model-b" in panel.states[-1], panel.states
        assert len(connection.patches) == 2, "冲突之后要重读 revision 再提交一次"
        assert (connection.patches[0]["expectedRevision"]
                != connection.patches[1]["expectedRevision"])
        assert connection.patches[-1]["patch"] == {"assistantModelRef": {
            "connectionId": "conn:one", "modelId": "model-b", "protocol": "openai_chat"}}
        assert connection.document["assistantModelRef"]["modelId"] == "model-b"
        assert panel.config.chat_settings().active_config.model == "model-b"
        assert panel.refreshed >= 1
    finally:
        panel.deleteLater()


def test_slash_model_strips_quotes_around_a_model_id_with_spaces(tmp_path):
    document = _two_model_document()
    document["connections"][0]["models"].append({"id": "gpt 5", "facts": {}})
    connection = SwitchConnection(document)
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, '"gpt 5"')
        assert pump_until(lambda: bool(panel.states))
        assert "已切换为 gpt 5" in panel.states[-1], panel.states
        assert connection.patches[-1]["patch"]["assistantModelRef"]["modelId"] == "gpt 5"
        assert connection.document["assistantModelRef"]["modelId"] == "gpt 5"
        assert panel.config.chat_settings().active_config.model == "gpt 5"
    finally:
        panel.deleteLater()


def test_slash_model_resolves_a_unique_model_on_another_connection(tmp_path):
    connection = SwitchConnection(_two_connection_document())
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(lambda: bool(panel.states))
        assert "已切换为 model-b" in panel.states[-1], panel.states
        assert connection.document["assistantModelRef"] == {
            "connectionId": "conn:two", "modelId": "model-b",
            "protocol": "anthropic_messages"}
        assert connection.patches[-1]["patch"] == {"assistantModelRef": {
            "connectionId": "conn:two", "modelId": "model-b",
            "protocol": "anthropic_messages"}}
        provider = panel.config.chat_settings().active_config
        assert provider.model == "model-b"
        assert provider.base_url == "https://two.example.invalid/v1"
        assert provider.protocol == "anthropic"
        assert provider.api_key_ref == "provider/two"
        assert provider.context_window == 200000
    finally:
        panel.deleteLater()


def test_slash_model_reports_ambiguous_model_instead_of_guessing_connection(tmp_path):
    document = _two_connection_document()
    document["connections"].append({
        "connectionId": "conn:three", "label": "备用连接", "protocol": "openai_chat",
        "baseUrl": "https://three.example.invalid/v1", "models": [{"id": "model-b"}],
    })
    connection = SwitchConnection(document)
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(lambda: bool(panel.states))
        assert connection.patches == [], "多条连接都有该模型时不许替用户猜一条"
        assert "多条连接" in panel.states[-1] or "多个连接" in panel.states[-1], panel.states
        assert "力工连接" in panel.states[-1] and "备用连接" in panel.states[-1], panel.states
        assert panel.config.chat_settings().active_config.model == "init-model"
    finally:
        panel.deleteLater()


def test_slash_model_rejects_unknown_model_without_writing(tmp_path):
    connection = SwitchConnection(_two_connection_document())
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, "does-not-exist")
        assert pump_until(lambda: bool(panel.states))
        assert "没有登记" in panel.states[-1], panel.states
        assert connection.patches == []
        assert connection.document["assistantModelRef"]["modelId"] == "model-a"
        assert "已切换" not in panel.states[-1]
    finally:
        panel.deleteLater()


def test_slash_model_uses_the_real_committed_document_for_mirroring(tmp_path):
    def server_rewrites(document):
        document["connections"][0]["baseUrl"] = "https://server-rewritten.invalid/v1"
        document["connections"][0]["models"][1]["facts"] = {"contextWindow": 128000}
        return document

    connection = SwitchConnection(_two_model_document(), commit_transform=server_rewrites)
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(lambda: bool(panel.states))
        assert "已切换为 model-b" in panel.states[-1], panel.states
        provider = panel.config.chat_settings().active_config
        assert provider.base_url == "https://server-rewritten.invalid/v1"
        assert provider.context_window == 128000, "镜像必须用服务端回执里的文档，不是旧草稿拼的"
    finally:
        panel.deleteLater()


def test_slash_model_save_failure_is_visible_and_clears_the_busy_gate(tmp_path):
    connection = SwitchConnection(_two_model_document(), patch_error=RuntimeError("disk full"))
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(lambda: bool(panel.states))
        said = panel.states[-1]
        assert "已切换" not in said, said
        assert "还不能切换" in said or "没有切换" in said, said
        assert connection.document["assistantModelRef"]["modelId"] == "model-a"
        assert panel.config.chat_settings().active_config.model == "init-model"
        state = getattr(panel, "_model_command_bridge_state", {})
        assert state.get("busy") is False
        connection.patch_error = None
        ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(lambda: "已切换为 model-b" in panel.states[-1])
    finally:
        panel.deleteLater()


def test_slash_model_persistent_conflict_reports_failure_after_bounded_retries(tmp_path):
    connection = SwitchConnection(_two_model_document(), conflicts=10)
    panel = Panel(tmp_path, connection)
    try:
        ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(lambda: bool(panel.states))
        assert len(connection.patches) == 2, "CAS 冲突最多重读一次，不能无限重试"
        assert "已切换" not in panel.states[-1], panel.states
        assert "没有切换" in panel.states[-1] or "冲突" in panel.states[-1], panel.states
        assert panel.config.chat_settings().active_config.model == "init-model"
    finally:
        panel.deleteLater()


def test_slash_model_busy_gate_still_blocks_before_any_rpc(tmp_path):
    connection = SwitchConnection(_two_model_document())
    panel = Panel(tmp_path, connection, busy=True)
    try:
        assert ai_settings_entry.command_model(panel, "model-b") == "这一轮还在跑，结束后再切模型"
        assert connection.calls == []
    finally:
        panel.deleteLater()


def test_slash_model_inflight_gate_rejects_a_second_switch(tmp_path):
    arrived, release = threading.Event(), threading.Event()
    connection = SwitchConnection(_two_model_document(), get_gate=(arrived, release))
    panel = Panel(tmp_path, connection)
    try:
        assert ai_settings_entry.command_model(panel, "model-b")
        assert pump_until(arrived.is_set)
        assert ai_settings_entry.command_model(panel, "model-a") == (
            "上一个模型切换还在进行，等它结束再试")
        release.set()
        assert pump_until(lambda: bool(panel.states))
        assert "已切换为 model-b" in panel.states[-1], panel.states
        assert len(connection.patches) == 1, "第二个请求被闸住，只应提交一次"
    finally:
        release.set()
        panel.deleteLater()


def test_topbar_switch_and_slash_share_conflict_retry_and_result(tmp_path):
    connection = SwitchConnection(_two_connection_document(), conflicts=1)
    panel = Panel(tmp_path, connection)
    try:
        assert model_switcher.switch_model(panel, "conn:two", "model-b") is True
        assert len(connection.patches) == 2
        assert "已切换为 model-b" in panel.states[-1]
        assert panel.config.chat_settings().active_config.model == "model-b"
        assert panel.refreshed == 1
    finally:
        panel.deleteLater()


def test_model_switch_service_stays_qt_free():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (
        "import sys; "
        "from pet.assistant import model_switch_service; "
        "from pet.assistant.model_switch_service import parse_model_argument; "
        "assert parse_model_argument('\"gpt 5\"') == 'gpt 5'; "
        "assert 'PySide6' not in sys.modules, "
        "[name for name in sys.modules if name.startswith('PySide6')]"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], cwd=root, capture_output=True,
        text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr


# ---------------------------------------------------------------- 思考档位：自动显示、回滚与 /effort

KEY = session_mod.REASONING_EFFORT_CONFIG_KEY
EFFORT_FACTS = {"reasoningEfforts": {"value": ["low", "high"], "source": "user"}}
SWITCH_FACTS = {"thinking": {"state": "supported"}}


class EffortConfig:
    """支持写意图的配置替身：`set` 登记显式提交，失败保存可注入返回 False 或抛异常。"""

    dir = ""

    def __init__(self, initial=None, *, save_result=True, save_error=None):
        self.values = {} if initial is None else {KEY: initial}
        self.explicit: set[str] = set()
        self.save_result = save_result
        self.save_error = save_error
        self.saved = 0

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value
        self.explicit.add(key)

    def save(self):
        self.saved += 1
        if self.save_error is not None:
            raise self.save_error
        return self.save_result

    def capture_write_intent(self, key):
        return (key in self.values, key in self.explicit, self.values.get(key))

    def restore_without_intent(self, key, value, intent):
        if intent is None:
            self.values[key] = value
            return
        present, explicit, old = intent
        if present:
            self.values[key] = old
        else:
            self.values.pop(key, None)
        if explicit:
            self.explicit.add(key)
        else:
            self.explicit.discard(key)


class EffortPanel:
    def __init__(self, config):
        self.config = config
        self.states: list[str] = []
        self._reasoning_effort_label = ""
        self._state = ""

    def _set_state(self, text, **_kwargs):
        self._state = str(text)
        self.states.append(self._state)

    def state_text(self):
        return self._state


def _effort_menu(panel, facts=EFFORT_FACTS, model_id="gpt-6.2-sol", *, protocol=None):
    menu = QMenu()
    kwargs = {} if protocol is None else {"protocol": protocol}
    model_switcher._add_effort_section(panel, menu, facts, model_id, **kwargs)
    rows = [action for action in menu.actions() if action.data() is not None]
    return menu, rows


def test_menu_shows_auto_instead_of_forcing_high_when_no_level_is_saved():
    config = EffortConfig()
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel)
    try:
        assert "自动" in [action.text() for action in rows]
        assert [action.data() for action in rows if action.isChecked()] == [""]
        assert panel._reasoning_effort_label == "", "自动档不许在药丸上假装成「高」"
        auto = next(action for action in rows if action.text() == "自动")
        auto.trigger()
        assert config.values[KEY] == ""
        assert panel.states[-1] == "已设为「自动」，下一轮生效", panel.states
        assert [action.data() for action in rows if action.isChecked()] == [""]
        assert session_mod.reasoning_effort_arg(config, EFFORT_FACTS, "gpt-6.2-sol") == ()
    finally:
        menu.deleteLater()


def test_menu_reads_an_unsupported_cross_model_residue_as_auto():
    config = EffortConfig("medium")  # 这条模型只声明 low/high
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel)
    try:
        assert [action.data() for action in rows if action.isChecked()] == [""]
        assert panel._reasoning_effort_label == ""
    finally:
        menu.deleteLater()


def test_menu_keeps_an_explicit_legal_level_checked():
    config = EffortConfig("low")
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel)
    try:
        assert [action.data() for action in rows if action.isChecked()] == ["low"]
        assert panel._reasoning_effort_label == "低"
        assert session_mod.reasoning_effort_arg(config, EFFORT_FACTS, "gpt-6.2-sol") == (
            session_mod.REASONING_EFFORT_FLAG, "low")
    finally:
        menu.deleteLater()


def test_choosing_auto_and_an_explicit_level_keeps_checks_and_argv_in_step():
    config = EffortConfig()
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel)
    try:
        low = next(action for action in rows if action.text() == "低")
        low.trigger()
        assert [action.data() for action in rows if action.isChecked()] == ["low"]
        assert session_mod.reasoning_effort_arg(config, EFFORT_FACTS, "gpt-6.2-sol") == (
            session_mod.REASONING_EFFORT_FLAG, "low")
        auto = next(action for action in rows if action.text() == "自动")
        auto.trigger()
        assert [action.data() for action in rows if action.isChecked()] == [""]
        assert session_mod.reasoning_effort_arg(config, EFFORT_FACTS, "gpt-6.2-sol") == ()
    finally:
        menu.deleteLater()


@pytest.mark.parametrize("initial", [None, "low"])
def test_switch_reasoning_effort_rolls_back_memory_and_write_intent_on_false_save(tmp_path, initial):
    config = Config(base=tmp_path / "cfg")
    previous = config.get(KEY, "")
    if initial is not None:
        config.set(KEY, initial)
        assert config.save() is True
        previous = initial
    config._explicit_keys.discard(KEY)
    panel = EffortPanel(config)
    saved = config.save
    config.save = lambda: False
    try:
        assert model_switcher.switch_reasoning_effort(panel, "high") is False
    finally:
        config.save = saved
    assert config.get(KEY, "") == previous
    assert KEY not in config._explicit_keys, "失败回滚不许留下显式写意图"
    assert "没有保存" in panel.states[-1] and "已设为" not in panel.states[-1]


def test_switch_reasoning_effort_rolls_back_on_save_exception():
    config = EffortConfig(save_error=RuntimeError("disk exploded"))
    panel = EffortPanel(config)
    assert model_switcher.switch_reasoning_effort(panel, "low") is False
    assert KEY not in config.values
    assert KEY not in config.explicit
    assert "已设为" not in panel.states[-1]


def test_failed_menu_choice_restores_the_previous_checkmark():
    config = EffortConfig("low", save_result=False)
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel)
    try:
        target = next(action for action in rows if action.text() == "高")
        target.trigger()
        assert config.values[KEY] == "low"
        assert [action.data() for action in rows if action.isChecked()] == ["low"]
        assert panel._reasoning_effort_label == "低"
        assert "已设为" not in panel.states[-1]
    finally:
        menu.deleteLater()


def test_failed_switch_toggle_restores_the_checkmark():
    config = EffortConfig(save_result=False)
    panel = EffortPanel(config)
    menu = QMenu()
    model_switcher._add_effort_section(panel, menu, SWITCH_FACTS, "mystery-model")
    try:
        action = next(a for a in menu.actions() if a.text() == "开启思考")
        assert action.isChecked() is True
        action.trigger()
        assert action.isChecked() is True
        assert KEY not in config.values
        assert "已设为" not in panel.states[-1]
    finally:
        menu.deleteLater()


def test_effort_command_lists_auto_and_saves_explicit_auto_as_empty(monkeypatch):
    config = EffortConfig()
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("gpt-6.2-sol", "openai", EFFORT_FACTS))
    listed = command_center_mod.command_effort(panel, "list")
    assert "当前思考档位：auto（自动）" in listed, listed
    assert "auto（自动）" in listed and "none（关）" in listed, listed
    assert config.saved == 0
    config.values[KEY] = "high"
    said = command_center_mod.command_effort(panel, "auto")
    assert config.values[KEY] == ""
    assert said == "已设为「自动」，下一轮生效", said
    said = command_center_mod.command_effort(panel, "low")
    assert config.values[KEY] == "low"
    assert said == "已设为「低」，下一轮生效", said
    saved = config.saved
    said = command_center_mod.command_effort(panel, "bogus")
    assert "不支持这个思考档位" in said and "配置未改动" in said
    assert config.values[KEY] == "low" and config.saved == saved


def test_effort_command_supports_switch_mode_query_and_none(monkeypatch):
    config = EffortConfig()
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("mystery-model", "", SWITCH_FACTS))
    listed = command_center_mod.command_effort(panel, "list")
    assert "不支持" not in listed, listed
    assert "当前思考档位：auto（自动）" in listed, listed
    assert "none（关）" in listed, listed
    said = command_center_mod.command_effort(panel, "none")
    assert config.values[KEY] == "none"
    assert said == "已设为「关」，下一轮生效", said
    said = command_center_mod.command_effort(panel, "auto")
    assert config.values[KEY] == ""
    assert said == "已设为「自动」，下一轮生效", said
    saved = config.saved
    said = command_center_mod.command_effort(panel, "high")
    assert "不支持这个思考档位" in said and "配置未改动" in said
    assert config.saved == saved


def test_effort_command_reports_no_declared_levels_instead_of_unsupported(monkeypatch):
    config = EffortConfig("low")
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("mystery-model", "", {}))
    said = command_center_mod.command_effort(panel, "list")
    assert "没有声明可用档位" in said, said
    assert "不支持" not in said, said
    said = command_center_mod.command_effort(panel, "none")
    assert "没有声明可用档位" in said, said
    assert config.values[KEY] == "low" and config.saved == 0


def test_thinking_unsupported_model_hides_menu_and_refuses_changes(monkeypatch):
    facts = {"thinking": {"state": "unsupported"},
             "reasoningEfforts": {"value": ["low", "high"], "source": "provider"}}
    config = EffortConfig("high")
    panel = EffortPanel(config)
    menu = QMenu()
    model_switcher._add_effort_section(panel, menu, facts, "m-alpha")
    try:
        assert menu.actions() == []
        assert panel._reasoning_effort_label == ""
    finally:
        menu.deleteLater()
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("m-alpha", "", facts))
    said = command_center_mod.command_effort(panel, "list")
    assert "没有可用档位" in said and "配置未改动" in said, said
    said = command_center_mod.command_effort(panel, "low")
    assert "没有可用档位" in said, said
    assert config.values[KEY] == "high" and config.saved == 0


# ---------------------------------------------------------------- 协议门控（Anthropic / Gemini）

PROTOCOL_UNAVAILABLE_NOTE = "当前协议暂不发送思考档位"
UNSUPPORTED_PROTOCOLS = (
    "anthropic", "anthropic_messages", "gemini", "gemini_generate_content",
)
SUPPORTED_OPENAI_PROTOCOLS = ("openai", "openai_chat", "responses", "openai_responses")


@pytest.mark.parametrize("protocol", UNSUPPORTED_PROTOCOLS)
@pytest.mark.parametrize("facts", [EFFORT_FACTS, SWITCH_FACTS])
def test_menu_hides_effort_options_for_non_sending_protocols(protocol, facts):
    config = EffortConfig("low")
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel, facts=facts, protocol=protocol)
    try:
        assert rows == [], "不发送 effort 的协议不许给出任何可选档位"
        notes = [action for action in menu.actions()
                 if action.text() == PROTOCOL_UNAVAILABLE_NOTE]
        assert notes and notes[0].isEnabled() is False, [
            (action.text(), action.isEnabled()) for action in menu.actions()]
        assert panel._reasoning_effort_label == ""
        assert config.values[KEY] == "low"
        assert KEY not in config.explicit and config.saved == 0
    finally:
        menu.deleteLater()


@pytest.mark.parametrize("protocol", UNSUPPORTED_PROTOCOLS)
def test_populate_passes_real_connection_protocol_to_effort_menu(tmp_path, protocol):
    document = {
        "connections": [{
            "connectionId": "conn:third", "label": "第三方", "protocol": protocol,
            "baseUrl": "https://third.example.invalid/v1", "models": [
                {"id": "third-model", "facts": EFFORT_FACTS},
            ],
        }],
        "assistantModelRef": {
            "connectionId": "conn:third", "modelId": "third-model",
            "protocol": protocol,
        },
    }
    panel = Panel(tmp_path, SwitchConnection(document))
    panel.config.set(KEY, "low")
    menu = QMenu()
    try:
        model_switcher.populate(panel, menu)
        assert [a for a in menu.actions() if a.data() is not None] == []
        note = next(a for a in menu.actions()
                    if a.text() == PROTOCOL_UNAVAILABLE_NOTE)
        assert note.isEnabled() is False
        assert panel._reasoning_effort_label == ""
        assert panel.config.get(KEY) == "low"
    finally:
        menu.deleteLater()


def test_menu_treats_unknown_protocol_conservatively_without_false_claim():
    config = EffortConfig("low")
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel, protocol="mystery_wire")
    try:
        assert rows == []
        disabled = [a.text() for a in menu.actions() if not a.isEnabled() and a.text()]
        assert any("未确认" in text for text in disabled), disabled
        assert not any("暂不发送" in text for text in disabled), disabled
        assert panel._reasoning_effort_label == ""
        assert config.values[KEY] == "low" and config.saved == 0
    finally:
        menu.deleteLater()


@pytest.mark.parametrize("protocol", SUPPORTED_OPENAI_PROTOCOLS)
def test_menu_keeps_effort_options_for_supported_openai_protocols(protocol):
    config = EffortConfig()
    panel = EffortPanel(config)
    menu, rows = _effort_menu(panel, protocol=protocol)
    try:
        assert [action.data() for action in rows] == ["", "none", "low", "high"]
        assert [action.data() for action in rows if action.isChecked()] == [""]
        low = next(action for action in rows if action.text() == "低")
        low.trigger()
        assert config.values[KEY] == "low"
        assert session_mod.reasoning_effort_arg(
            config, EFFORT_FACTS, "gpt-6.2-sol", protocol=protocol) == (
                session_mod.REASONING_EFFORT_FLAG, "low")
    finally:
        menu.deleteLater()


@pytest.mark.parametrize("protocol", UNSUPPORTED_PROTOCOLS)
def test_effort_command_rejects_non_sending_protocol_without_writing(monkeypatch, protocol):
    config = EffortConfig("low")
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("third-model", "", EFFORT_FACTS))
    monkeypatch.setattr(
        command_center_mod, "current_model_protocol", lambda _panel: protocol)
    for argument in ("list", "high", "auto", "none"):
        said = command_center_mod.command_effort(panel, argument)
        assert "不发送" in said and "配置未改动" in said, (argument, said)
        assert config.values[KEY] == "low", argument
        assert KEY not in config.explicit and config.saved == 0


def test_effort_command_rejects_unknown_protocol_conservatively(monkeypatch):
    config = EffortConfig("low")
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("third-model", "", EFFORT_FACTS))
    monkeypatch.setattr(
        command_center_mod, "current_model_protocol", lambda _panel: "mystery_wire")
    said = command_center_mod.command_effort(panel, "high")
    assert "未确认支持思考档位" in said and "配置未改动" in said, said
    assert config.values[KEY] == "low" and config.saved == 0


@pytest.mark.parametrize("protocol", SUPPORTED_OPENAI_PROTOCOLS)
def test_effort_command_keeps_openai_protocols_working(monkeypatch, protocol):
    config = EffortConfig()
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("gpt-6.2-sol", "openai", EFFORT_FACTS))
    monkeypatch.setattr(
        command_center_mod, "current_model_protocol", lambda _panel: protocol)
    assert "auto（自动）" in command_center_mod.command_effort(panel, "list")
    assert command_center_mod.command_effort(panel, "low") == "已设为「低」，下一轮生效"
    assert config.values[KEY] == "low"
    assert command_center_mod.command_effort(panel, "auto") == "已设为「自动」，下一轮生效"
    assert config.values[KEY] == ""


@pytest.mark.parametrize("protocol", ["anthropic", "gemini"])
def test_current_model_protocol_reads_fallback_provider_short_name(protocol):
    panel = EffortPanel(EffortConfig())
    panel.settings = SimpleNamespace(active_config=SimpleNamespace(
        protocol=protocol, model="fallback-model", base_url=""))
    assert command_center_mod.current_model_protocol(panel) == protocol


def test_effort_command_uses_fallback_provider_protocol(monkeypatch):
    config = EffortConfig("low")
    panel = EffortPanel(config)
    panel.settings = SimpleNamespace(active_config=SimpleNamespace(
        protocol="gemini", model="gemini-x", base_url=""))
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("gemini-x", "gemini", EFFORT_FACTS))
    said = command_center_mod.command_effort(panel, "high")
    assert "不发送" in said and "配置未改动" in said, said
    assert config.values[KEY] == "low" and config.saved == 0


@pytest.mark.parametrize("protocol", ["openai", "responses"])
def test_effort_command_accepts_fallback_openai_short_names(monkeypatch, protocol):
    config = EffortConfig()
    panel = EffortPanel(config)
    panel.settings = SimpleNamespace(active_config=SimpleNamespace(
        protocol=protocol, model="gpt-x", base_url=""))
    monkeypatch.setattr(
        command_center_mod, "current_model_facts",
        lambda _panel: ("gpt-x", "openai", EFFORT_FACTS))
    said = command_center_mod.command_effort(panel, "low")
    assert "不发送" not in said and "已设为「低」" in said, said
    assert config.values[KEY] == "low"


def test_switch_reasoning_effort_refuses_unsupported_protocol_without_saving(monkeypatch):
    config = EffortConfig("low")
    panel = EffortPanel(config)
    monkeypatch.setattr(
        command_center_mod, "current_model_protocol", lambda _panel: "gemini")
    assert model_switcher.switch_reasoning_effort(panel, "high") is False
    assert config.values[KEY] == "low" and config.saved == 0
    assert "不发送" in panel.states[-1] and "配置未改动" in panel.states[-1]

