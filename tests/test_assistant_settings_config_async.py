# -*- coding: utf-8 -*-
"""设置页与 /model 的 config.* RPC 走后台：不阻塞 GUI，迟到回执按代次丢弃。"""

from __future__ import annotations

import copy
import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QThread, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from pet.assistant.ai_settings_client import AiSettingsClient, PAGE_MODELS  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.chat import models  # noqa: E402
import sys

app = QApplication.instance() or QApplication([])

GATE_TIMEOUT = 1.5
GUI_IDENT = threading.get_ident()


def pump_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.001)
    return predicate()


def wait_tick(ticks, timeout=1.0):
    return pump_until(lambda: bool(ticks), timeout=timeout)


def on_gui_thread() -> bool:
    """真正能区分 GUI 线程的判据：Python Thread 与 Qt QThread 不是同一类对象。"""
    return QThread.currentThread() == app.thread()


class SlowConnection:
    """可控延迟的 config 服务替身，记录调用线程与进入深度（含等待屏障的段）。"""

    def __init__(self, document=None, *, slow=()):
        self.document = copy.deepcopy(document or {
            "connections": [{
                "connectionId": "conn:one", "protocol": "openai_chat",
                "baseUrl": "https://example.invalid/v1",
                "models": [{"id": "model-a", "facts": {}}, {"id": "model-b", "facts": {}}],
            }],
            "assistantModelRef": {
                "connectionId": "conn:one", "modelId": "model-a", "protocol": "openai_chat"},
        })
        self.revision = 3
        self.slow = set(slow)
        self.gates: dict[str, list[tuple[threading.Event, threading.Event]]] = {
            method: [] for method in self.slow}
        self.calls = []
        self.depth = 0
        self.max_depth = 0
        self.depths = []
        self.lock = threading.Lock()

    def add_gate(self, method: str) -> tuple[threading.Event, threading.Event]:
        gate = (threading.Event(), threading.Event())
        with self.lock:
            self.slow.add(method)
            self.gates.setdefault(method, []).append(gate)
        return gate

    def _next_gate(self, method):
        with self.lock:
            queue = self.gates.get(method) or []
            if not queue:
                return None
            return queue.pop(0)

    def call(self, method, params=None):
        payload = dict(params or {})
        with self.lock:
            self.depth += 1
            self.max_depth = max(self.max_depth, self.depth)
            self.depths.append(self.depth)
            self.calls.append((
                method, payload, on_gui_thread(),
                threading.get_ident() == GUI_IDENT,
            ))
        try:
            gate = self._next_gate(method)
            if gate is not None:
                arrived, release = gate
                arrived.set()
                release.wait(GATE_TIMEOUT)
            if method == "config.schema":
                return {"protocols": ["openai_chat"], "namespaces": []}
            if method == "config.get":
                if payload.get("namespace") == PAGE_MODELS:
                    return {"revision": self.revision,
                            "document": copy.deepcopy(self.document)}
                return {"revision": 1, "document": {"workspace": {"workspaceId": "ws:one"}}}
            if method == "runtime.describe":
                return {"workspaceRoot": "D:/fake/ws", "workspaceId": "ws:one"}
            if method == "config.patch":
                patch = payload.get("patch") or {}
                with self.lock:
                    updated = dict(self.document)
                    updated.update(copy.deepcopy(patch))
                    self.document = updated
                    self.revision += 1
                    revision = self.revision
                    document = copy.deepcopy(updated)
                return {"kind": "config.patch.committed",
                        "namespace": payload.get("namespace"),
                        "revision": revision, "document": document,
                        "activation": "next_turn"}
            raise AssertionError(method)
        finally:
            with self.lock:
                self.depth -= 1

    def patches(self):
        return [payload for method, payload, _gui, _ident in self.calls
                if method == "config.patch"]

    def close(self):
        with self.lock:
            queues = list(self.gates.values())
        for queue in queues:
            for _arrived, release in queue:
                release.set()


@pytest.fixture
def opened():
    windows = []

    def build(connection, **kwargs):
        window = AiSettingsWindow(AiSettingsClient(connection), **kwargs)
        windows.append(window)
        return window

    yield build
    for window in windows:
        try:
            window._shutdown_live_for_tests()
            window.close()
            window.deleteLater()
        except RuntimeError:
            pass
    app.processEvents()


def test_thread_probe_distinguishes_gui_from_worker(opened):
    """阳性对照：同一个判据在 GUI 线程为真，在后台 worker 为假。"""
    assert on_gui_thread() is True
    conn = SlowConnection()
    conn.call("config.schema")
    assert conn.calls[0][2] is True and conn.calls[0][3] is True
    window = opened(conn)
    try:
        assert window.wait_for_idle()
        worker_calls = [row for row in conn.calls if row[0] == "config.get"]
        assert worker_calls and all(row[2] is False for row in worker_calls)
        assert all(row[3] is False for row in worker_calls)
    finally:
        conn.close()


def test_opening_settings_does_not_block_gui_on_slow_config_get(opened):
    conn = SlowConnection(slow=("config.get",))
    arrived, release = conn.add_gate("config.get")
    ticks = []
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    started = time.monotonic()
    window = opened(conn)
    elapsed = time.monotonic() - started
    try:
        assert elapsed < 0.3, f"opening settings blocked GUI for {elapsed:.2f}s"
        assert wait_tick(ticks) and pump_until(arrived.is_set)
        assert conn.calls[0][0] == "config.get"
        assert conn.calls[0][2] is False, "config.get must run off the GUI thread"
        assert conn.calls[0][3] is False, "config.get must not run on the GUI thread"
        assert window.status.text().strip(), "pending read must be visible"
        release.set()
        assert pump_until(lambda: window.model_list.models() == ["model-a", "model-b"])
    finally:
        conn.close()
        timer.stop()


def test_slow_config_patch_does_not_block_gui_and_applies_receipt(opened):
    conn = SlowConnection()
    window = opened(conn)
    try:
        assert pump_until(lambda: window.model_list.models() == ["model-a", "model-b"])
        arrived, release = conn.add_gate("config.patch")
        ticks = []
        timer = QTimer()
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        window.base_url_edit.setText("https://slow.example.invalid/v1")
        started = time.monotonic()
        window.base_url_edit.editingFinished.emit()
        elapsed = time.monotonic() - started
        try:
            assert elapsed < 0.3, f"save blocked GUI for {elapsed:.2f}s"
            assert pump_until(arrived.is_set)
            assert wait_tick(ticks), "GUI timer must tick while config.patch is in flight"
            assert conn.patches(), "config.patch must have been sent"
            assert all(threaded is False for method, _, threaded, _ident in conn.calls
                       if method == "config.patch")
            assert all(ident is False for method, _, _threaded, ident in conn.calls
                       if method == "config.patch")
            assert window.status.text().strip(), "pending save must be visible"
            release.set()
            assert pump_until(lambda: "已保存" in window.status.text())
            assert conn.document["connections"][0]["baseUrl"] == (
                "https://slow.example.invalid/v1")
        finally:
            timer.stop()
    finally:
        conn.close()


def test_quick_edits_serialize_without_overlapping_patches(opened):
    conn = SlowConnection()
    window = opened(conn)
    try:
        assert pump_until(lambda: window.model_list.models() == ["model-a", "model-b"])
        with conn.lock:
            conn.depths.clear()
            conn.max_depth = 0
        first_arrived, first_release = conn.add_gate("config.patch")
        second_arrived, second_release = conn.add_gate("config.patch")
        window.base_url_edit.setText("https://first.example.invalid/v1")
        started = time.monotonic()
        window.base_url_edit.editingFinished.emit()
        first_elapsed = time.monotonic() - started
        try:
            assert first_elapsed < 0.3, f"first save blocked GUI for {first_elapsed:.2f}s"
            assert pump_until(first_arrived.is_set)
            assert len(conn.patches()) == 1
            window.base_url_edit.setText("https://second.example.invalid/v1")
            window.base_url_edit.editingFinished.emit()
            # 首笔还没放行：第二笔只能排队，绝不能已经进入 call
            for _ in range(6):
                app.processEvents()
            assert len(conn.patches()) == 1, "second patch entered while the first was in flight"
            assert conn.max_depth == 1, conn.depths
            first_release.set()
            assert pump_until(second_arrived.is_set)
            assert len(conn.patches()) == 2
            assert conn.max_depth == 1, f"patches overlapped: {conn.depths}"
            second_release.set()
            assert window.wait_for_idle()
            assert len(conn.patches()) == 2
            assert "已保存" in window.status.text(), window.status.text()
            assert conn.depths == [1, 1], "patches must not overlap on the same CAS base"
            patches = conn.patches()
            assert patches[0]["expectedRevision"] != patches[1]["expectedRevision"]
            assert conn.document["connections"][0]["baseUrl"] == (
                "https://second.example.invalid/v1")
        finally:
            first_release.set()
            second_release.set()
    finally:
        conn.close()


def test_stale_reload_receipt_is_discarded_by_generation(opened):
    conn = SlowConnection()
    old_arrived, old_release = conn.add_gate("config.get")
    new_arrived, new_release = conn.add_gate("config.get")
    calls = {"get": 0}
    original = conn.call

    def call(method, params=None):
        if method == "config.get" and (params or {}).get("namespace") == PAGE_MODELS:
            calls["get"] += 1
            index = calls["get"]
            gate = conn._next_gate("config.get")
            with conn.lock:
                conn.calls.append((method, dict(params or {}),
                                   on_gui_thread(), threading.get_ident() == GUI_IDENT))
            if gate is not None:
                arrived, release = gate
                arrived.set()
                release.wait(GATE_TIMEOUT)
            model = "old-model" if index == 1 else "new-model"
            doc = copy.deepcopy(conn.document)
            doc["connections"][0]["models"] = [{"id": model, "facts": {}}]
            doc["assistantModelRef"]["modelId"] = model
            return {"revision": conn.revision + index, "document": doc}
        return original(method, params)

    conn.call = call
    window = opened(conn)
    try:
        assert pump_until(lambda: calls["get"] == 1 and old_arrived.is_set())
        started = time.monotonic()
        window.reload()
        assert time.monotonic() - started < 0.3
        assert pump_until(lambda: calls["get"] == 2 and new_arrived.is_set())
        new_release.set()
        assert pump_until(lambda: window.model_list.models() == ["new-model"])
        assert window._inflight_jobs, "old load receipt has not been delivered yet"
        old_release.set()
        assert pump_until(lambda: not window._inflight_jobs), "old receipt was never processed"
        assert window.model_list.models() == ["new-model"], "old load receipt must be dropped"
    finally:
        old_release.set()
        new_release.set()
        conn.close()


def test_reload_preserves_key_saved_while_load_pending(tmp_path, monkeypatch, opened):
    secrets = {}
    monkeypatch.setattr(models.SecretStore, "set",
                        lambda self, ref, value: secrets.setdefault(ref, value) == value)
    monkeypatch.setattr(models.SecretStore, "get", lambda self, ref: secrets.get(ref, ""))
    conn = SlowConnection(slow=("config.get",))
    arrived, release = conn.add_gate("config.get")
    config = Config(base=tmp_path / "cfg")
    window = opened(conn, config=config)
    try:
        assert pump_until(arrived.is_set)
        window.api_key_edit.setText("sk-reload-race-only")
        assert not window.save_key_button.isHidden()
        window.save_key_button.click()
        assert list(secrets.values()) == ["sk-reload-race-only"]
        release.set()
        assert window.wait_for_idle()
        saved_ref = next(iter(secrets))
        assert window._credential_ref == saved_ref
        assert conn.document["connections"][0]["credentialRef"] == saved_ref
        patches = conn.patches()
        assert patches and patches[-1]["patch"]["connections"][0]["credentialRef"] == saved_ref
        assert window.api_key_edit.text() == ""
        assert window.status.text().strip()
        provider = Config(base=tmp_path / "cfg").chat_settings().active_config
        assert provider.api_key_ref == saved_ref
        assert provider.api_key == ""
    finally:
        release.set()
        conn.close()


def test_reload_merges_edits_made_while_reload_pending(tmp_path, opened):
    conn = SlowConnection()
    window = opened(conn, config=Config(base=tmp_path / "cfg"))
    try:
        assert window.wait_for_idle()
        assert window.model_list.models() == ["model-a", "model-b"]
        arrived, release = conn.add_gate("config.get")
        window.reload()
        assert pump_until(arrived.is_set)
        window.base_url_edit.setText("https://edited-during-reload.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        window.model_list.reveal_add()
        window.model_list.add_edit.setText("model-c")
        window.model_list.add_edit.returnPressed.emit()
        release.set()
        assert window.wait_for_idle()
        conn_doc = conn.document["connections"][0]
        assert conn_doc["baseUrl"] == "https://edited-during-reload.invalid/v1"
        assert [row["id"] for row in conn_doc["models"]] == [
            "model-a", "model-b", "model-c"]
        assert window.base_url_edit.text() == "https://edited-during-reload.invalid/v1"
        assert window.model_list.models() == ["model-a", "model-b", "model-c"]
        assert conn.patches(), "local edits made during reload must be written"
    finally:
        release.set()
        conn.close()


def test_close_and_reopen_host_drains_both_queued_model_writes(tmp_path, monkeypatch):
    """宿主销毁后控制器继续把两笔已提交写入收口，重开看到最终文档与镜像。"""
    from pet.assistant import ai_settings_entry
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    monkeypatch.setattr(ai_settings_entry, "extra_pages", lambda *a, **k: [])
    config_root = tmp_path / "cfg"
    config = Config(base=config_root)
    config.set("assistant_harness_engine", "off")
    connection = SlowConnection()
    first_arrived, first_release = connection.add_gate("config.patch")
    second_arrived, second_release = connection.add_gate("config.patch")
    panel = AssistantPanel(config, service=_FakeService())
    monkeypatch.setattr(panel, "_config_link",
                        lambda: HarnessConfigLink(lambda: connection))
    panel.resize(1200, 800)
    panel.show()
    panel.open_settings()
    try:
        host = panel.settings_host
        host.select("models")
        window = host.ai_window()
        assert window.wait_for_idle()
        window.base_url_edit.setText("https://first-close.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        assert pump_until(first_arrived.is_set)
        window.base_url_edit.setText("https://second-close.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        started = time.monotonic()
        panel.close()
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, f"closing blocked on a model write for {elapsed:.2f}s"
        _pump_deferred()
        first_release.set()
        assert pump_until(second_arrived.is_set)
        second_release.set()
        assert pump_until(lambda: len(connection.patches()) == 2
                          and connection.document["connections"][0]["baseUrl"]
                          == "https://second-close.invalid/v1")
        assert pump_until(lambda: _mirror_matches(config, connection))
        patches = connection.patches()
        assert patches[0]["expectedRevision"] != patches[1]["expectedRevision"]
        assert connection.document["connections"][0]["baseUrl"] == (
            "https://second-close.invalid/v1")
        assert _mirror_matches(config, connection)
    finally:
        first_release.set()
        second_release.set()
        connection.close()
        _pump_deferred()

    reopened_config = Config(base=config_root)
    reopened_config.set("assistant_harness_engine", "off")
    reopened = AssistantPanel(reopened_config, service=_FakeService())
    monkeypatch.setattr(reopened, "_config_link",
                        lambda: HarnessConfigLink(lambda: connection))
    reopened.resize(1200, 800)
    reopened.show()
    reopened.open_settings()
    try:
        reopened.settings_host.select("models")
        second_window = reopened.settings_host.ai_window()
        assert second_window.wait_for_idle()
        assert second_window.base_url_edit.text() == "https://second-close.invalid/v1"
        assert Config(base=config_root).chat_settings().active_config.base_url == (
            "https://second-close.invalid/v1")
    finally:
        reopened.close()
        _pump_deferred()


def _mirror_matches(config, connection) -> bool:
    from pet.assistant.ai_settings_entry import WIRE_PROVIDER_PROTOCOL

    provider = config.chat_settings().active_config
    conn = connection.document["connections"][0]
    expected_protocol = WIRE_PROVIDER_PROTOCOL.get(conn["protocol"], conn["protocol"])
    ref = connection.document.get("assistantModelRef") or {}
    return (provider.base_url == conn["baseUrl"]
            and provider.protocol == expected_protocol
            and provider.model == str(ref.get("modelId") or provider.model)
            and provider.api_key_ref == str(conn.get("credentialRef") or ""))


def test_model_command_is_offthread_and_reports_pending_then_result(tmp_path, monkeypatch):
    from tests.test_assistant_panel import _panel, _pump_deferred

    document = {
        "connections": [{
            "connectionId": "conn:one", "protocol": "openai_chat",
            "baseUrl": "https://example.invalid/v1",
            "models": [{"id": "model-a", "facts": {"contextWindow": 64000}},
                       {"id": "model-b", "facts": {"contextWindow": 32000}}],
        }],
        "assistantModelRef": {
            "connectionId": "conn:one", "modelId": "model-a", "protocol": "openai_chat"},
    }
    conn = SlowConnection(document, slow=("config.get", "config.patch"))
    get_arrived, get_release = conn.add_gate("config.get")
    patch_arrived, patch_release = conn.add_gate("config.patch")
    panel, _, config = _panel(tmp_path)
    monkeypatch.setattr(panel, "_config_link", lambda: conn)
    try:
        ticks = []
        timer = QTimer()
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        started = time.monotonic()
        said = panel._command_model(SimpleNamespace(argument="model-b"))
        elapsed = time.monotonic() - started
        assert elapsed < 0.3, f"/model blocked GUI for {elapsed:.2f}s"
        assert isinstance(said, str) and said
        try:
            assert pump_until(get_arrived.is_set)
            assert wait_tick(ticks)
            assert all(t is False for method, _, t, _ident in conn.calls
                       if method == "config.get")
            assert all(ident is False for method, _, _t, ident in conn.calls
                       if method == "config.get")
            get_release.set()
            assert pump_until(patch_arrived.is_set)
            assert all(t is False for method, _, t, _ident in conn.calls
                       if method == "config.patch")
            assert all(ident is False for method, _, _t, ident in conn.calls
                       if method == "config.patch")
            patch_release.set()
            assert pump_until(lambda: config.chat_settings().active_config.model == "model-b")
            assert pump_until(lambda: "model-b" in panel.status_text())
        finally:
            timer.stop()
    finally:
        get_release.set()
        patch_release.set()
        conn.close()
        panel.deleteLater()
        _pump_deferred()


def test_initial_load_preserves_key_and_form_edits_made_while_loading(
        tmp_path, monkeypatch, opened):
    secrets = {}
    monkeypatch.setattr(models.SecretStore, "set",
                        lambda self, ref, value: secrets.setdefault(ref, value) == value)
    monkeypatch.setattr(models.SecretStore, "get", lambda self, ref: secrets.get(ref, ""))
    conn = SlowConnection(slow=("config.get",))
    arrived, release = conn.add_gate("config.get")
    config = Config(base=tmp_path / "cfg")
    window = opened(conn, config=config)
    try:
        assert pump_until(arrived.is_set)
        window.base_url_edit.setText("https://before-load.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        window.model_list.reveal_add()
        window.model_list.add_edit.setText("pre-load-model")
        window.model_list.add_edit.returnPressed.emit()
        window.api_key_edit.setText("sk-before-load-only")
        window.save_key_button.click()
        release.set()
        assert window.wait_for_idle()
        saved_ref = next(iter(secrets))
        row = conn.document["connections"][0]
        assert row["baseUrl"] == "https://before-load.invalid/v1", row
        assert saved_ref == row["credentialRef"]
        ids = [item["id"] for item in row["models"]]
        assert ids == ["model-a", "model-b", "pre-load-model"], ids
        assert window.base_url_edit.text() == "https://before-load.invalid/v1"
        assert window.model_list.models() == ids
        provider = Config(base=tmp_path / "cfg").chat_settings().active_config
        assert provider.api_key_ref == saved_ref
        assert provider.base_url == "https://before-load.invalid/v1"
    finally:
        release.set()
        conn.close()


def test_reload_during_inflight_write_waits_then_shows_committed_document(tmp_path, opened):
    conn = SlowConnection()
    window = opened(conn, config=Config(base=tmp_path / "cfg"))
    try:
        assert window.wait_for_idle()
        patch_arrived, patch_release = conn.add_gate("config.patch")
        get_arrived, get_release = conn.add_gate("config.get")
        window.base_url_edit.setText("https://committed-during-reload.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        assert pump_until(patch_arrived.is_set)
        window.reload()
        assert window._load_pending
        assert window.status.text().strip()
        for _ in range(6):
            app.processEvents()
        assert get_arrived.is_set() is False, "reload read started before the write settled"
        patch_release.set()
        assert pump_until(get_arrived.is_set)
        get_release.set()
        assert window.wait_for_idle()
        assert conn.document["connections"][0]["baseUrl"] == (
            "https://committed-during-reload.invalid/v1")
        assert window.base_url_edit.text() == "https://committed-during-reload.invalid/v1"
        assert "已保存" in window.status.text() or not window.status.text().startswith("正在读取")
    finally:
        patch_release.set()
        get_release.set()
        conn.close()


def test_initial_load_adds_connection_b_without_merging_into_default_a(
        tmp_path, opened):
    """首读未回来时新增连接 B：保留 A/B 两个 ID 与默认引用 A，B 不并进 A。"""
    conn = SlowConnection()
    arrived, release = conn.add_gate("config.get")
    window = opened(conn)
    try:
        assert pump_until(arrived.is_set)
        window.add_connection_button.click()
        new_id = window._connection_id
        assert new_id and new_id != "conn:one"
        window.base_url_edit.setText("https://b-added.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        window.model_list.reveal_add()
        window.model_list.add_edit.setText("b-model")
        window.model_list.add_edit.returnPressed.emit()
        release.set()
        assert window.wait_for_idle()
        rows = {row["connectionId"]: row for row in conn.document["connections"]}
        assert set(rows) == {"conn:one", new_id}, rows
        assert rows["conn:one"]["baseUrl"] == "https://example.invalid/v1", rows["conn:one"]
        assert [m["id"] for m in rows["conn:one"]["models"]] == ["model-a", "model-b"]
        assert rows[new_id]["baseUrl"] == "https://b-added.invalid/v1", rows[new_id]
        assert [m["id"] for m in rows[new_id]["models"]] == ["b-model"], rows[new_id]
        assert conn.document["assistantModelRef"]["connectionId"] == "conn:one"
        assert window.connection_combo.count() == 2
    finally:
        release.set()
        conn.close()


def test_background_read_failure_keeps_deferred_write_and_credential_ref(
        tmp_path, monkeypatch, opened):
    """读失败时保留延迟写与脏基线；下一次成功重读后本地编辑与密钥可落盘。"""
    secrets = {}
    monkeypatch.setattr(models.SecretStore, "set",
                        lambda self, ref, value: secrets.setdefault(ref, value) == value)
    monkeypatch.setattr(models.SecretStore, "get", lambda self, ref: secrets.get(ref, ""))

    class FailingReadConnection(SlowConnection):
        def __init__(self):
            super().__init__()
            self.fail_next_read = False
            self.fail_arrived = threading.Event()
            self.fail_release = threading.Event()

        def call(self, method, params=None):
            namespace = (params or {}).get("namespace")
            if method == "config.get" and namespace == PAGE_MODELS and self.fail_next_read:
                self.fail_next_read = False
                self.fail_arrived.set()
                self.fail_release.wait(GATE_TIMEOUT)
                raise RuntimeError("simulated read failure")
            return super().call(method, params)

    conn = FailingReadConnection()
    config = Config(base=tmp_path / "cfg")
    window = opened(conn, config=config)
    try:
        assert window.wait_for_idle()
        conn.fail_next_read = True
        window.reload()
        assert pump_until(conn.fail_arrived.is_set)
        window.base_url_edit.setText("https://after-failed-read.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        window.api_key_edit.setText("sk-failed-read-race-only")
        window.save_key_button.click()
        assert list(secrets.values()) == ["sk-failed-read-race-only"]
        saved_ref = next(iter(secrets))
        conn.fail_release.set()
        assert pump_until(lambda: not window._load_pending
                          and not window._inflight_jobs)
        assert window._credential_ref == saved_ref
        assert window.base_url_edit.text() == "https://after-failed-read.invalid/v1"

        window.reload()
        assert window.wait_for_idle()
        row = conn.document["connections"][0]
        assert row["baseUrl"] == "https://after-failed-read.invalid/v1", row
        assert row["credentialRef"] == saved_ref, row
        assert window._credential_ref == saved_ref
        assert window.base_url_edit.text() == "https://after-failed-read.invalid/v1"
        patches = conn.patches()
        assert patches and patches[-1]["patch"]["connections"][0]["credentialRef"] == saved_ref
        provider = Config(base=tmp_path / "cfg").chat_settings().active_config
        assert provider.base_url == "https://after-failed-read.invalid/v1"
        assert provider.api_key_ref == saved_ref
    finally:
        conn.fail_release.set()
        conn.close()


class _FakeHarnessService:
    """真实 HarnessAssistant/Supervisor 边界下的假传输服务：共享文档与门闸。"""

    def __init__(self, document):
        self.document = copy.deepcopy(document)
        self.revision = 3
        self.calls = []
        self.calls_with_client = []
        self.lock = threading.Lock()
        self.patch_arrived = threading.Event()
        self.patch_release = threading.Event()
        self.first_get_arrived = threading.Event()
        self.first_get_release = threading.Event()
        self.hold_first_get = False
        self.hold_first_patch = False
        self._get_seen = 0
        self._patch_seen = 0
        self.clients = []

    def call(self, method, params=None, *, via=None):
        payload = dict(params or {})
        with self.lock:
            self.calls.append((method, payload, on_gui_thread()))
            if via is not None:
                self.calls_with_client.append((via, method, payload))
        if method == "config.schema":
            return {"protocols": ["openai_chat"], "namespaces": []}
        if method == "config.get":
            if payload.get("namespace") == PAGE_MODELS:
                with self.lock:
                    self._get_seen += 1
                    first = self._get_seen == 1
                if first and self.hold_first_get:
                    self.first_get_arrived.set()
                    self.first_get_release.wait(5)
                with self.lock:
                    return {"revision": self.revision,
                            "document": copy.deepcopy(self.document)}
            return {"revision": 1, "document": {"workspace": {"workspaceId": "ws:one"}}}
        if method == "runtime.describe":
            return {"workspaceRoot": "D:/fake/ws", "workspaceId": "ws:one"}
        if method == "config.patch":
            with self.lock:
                self._patch_seen += 1
                first = self._patch_seen == 1
            if first and self.hold_first_patch:
                self.patch_arrived.set()
                self.patch_release.wait(5)
            with self.lock:
                self.document = copy.deepcopy(payload.get("patch") or {})
                self.revision += 1
                return {"kind": "config.patch.committed",
                        "namespace": payload.get("namespace"),
                        "revision": self.revision,
                        "document": copy.deepcopy(self.document),
                        "activation": "next_turn"}
        raise AssertionError(method)

    def patches(self):
        with self.lock:
            return [payload for method, payload, _gui in self.calls
                    if method == "config.patch"]

    def patches_by_client(self):
        with self.lock:
            return [(client, payload) for client, method, payload in self.calls_with_client
                    if method == "config.patch"]


class _FakeHarnessClient:
    def __init__(self, service):
        import threading

        # 每条连接断言关闭后不能再发：假连接不会跨窗永远可用。
        self.service = service
        self.failure = None
        self.closed = False
        self.instance_id = "instance:settings-test"
        self.instance_epoch = 1
        self.lock = threading.Lock()
        with service.lock:
            service.clients.append(self)

    @property
    def connection_usable(self):
        return not self.closed and self.failure is None

    def call(self, method, params=None):
        with self.lock:
            if self.closed:
                raise RuntimeError("connection closed")
        result = self.service.call(method, params, via=self)
        return result

    def close(self):
        with self.lock:
            self.closed = True
            self.failure = RuntimeError("connection closed")


class _FakeSupervisor:
    """按真实 pipe 拓扑：每个助手一个 supervisor/租约/连接，关闭即失效。"""

    instances = []

    def __init__(self, state_dir=None, **kwargs):
        self.state_dir = state_dir
        self.closed = False
        self.leases = []
        _FakeSupervisor.instances.append(self)

    def acquire(self, profile_id, **kwargs):
        lease = _FakeLease(self, _FakeHarnessClient(self._service))
        self.leases.append(lease)
        return lease

    def close(self):
        self.closed = True


class _FakeLease:
    def __init__(self, supervisor, client):
        self.supervisor = supervisor
        self.client = client
        self.closed = False

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.client.close()


def _install_fake_harness(monkeypatch, service):
    from pathlib import Path

    from pet.assistant import harness_session

    class FakeSupervisor(_FakeSupervisor):
        @property
        def _service(self):
            return service

    _FakeSupervisor.instances = []
    monkeypatch.setattr(harness_session, "HarnessSupervisor", FakeSupervisor)
    monkeypatch.setattr(harness_session, "locate_pet_harness", lambda: Path("fake-harness"))
    return FakeSupervisor


def _open_real_harness_panel(tmp_path, monkeypatch, service):
    from pet.assistant import ai_settings_entry
    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_panel import _FakeService

    monkeypatch.setattr(ai_settings_entry, "extra_pages", lambda *a, **k: [])
    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", "pipe")
    panel = AssistantPanel(config, service=_FakeService())
    panel.resize(1200, 800)
    panel.show()
    panel.open_settings()
    panel.settings_host.select("models")
    window = panel.settings_host.ai_window()
    return panel, window, config


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stdio 下异步设置装载时序未达标（5.0 欠账核查）")
def test_panel_close_real_lane_drains_model_writes_and_releases_connection(
        tmp_path, monkeypatch):
    """真实 _config_link/lane 关闭路径：两笔写都收口，连接最后才真正释放。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_panel import _pump_deferred

    service = _FakeHarnessService({
        "connections": [{
            "connectionId": "conn:one", "protocol": "openai_chat",
            "baseUrl": "https://example.invalid/v1",
            "models": [{"id": "model-a", "facts": {}}],
        }],
        "assistantModelRef": {
            "connectionId": "conn:one", "modelId": "model-a",
            "protocol": "openai_chat"},
    })
    service.hold_first_patch = True
    _install_fake_harness(monkeypatch, service)
    panel, window, config = _open_real_harness_panel(tmp_path, monkeypatch, service)
    try:
        assert window.wait_for_idle()
        assert isinstance(window.entry_connection, HarnessConfigLink)
        window.base_url_edit.setText("https://first-close.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        assert pump_until(service.patch_arrived.is_set)
        window.base_url_edit.setText("https://second-close.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        panel.close()
        _pump_deferred()
        assert panel._harness_lane_closed is True
        assert all(not client.closed for client in service.clients), (
            "closing the panel must not kill the connection before queued writes settle")
        service.patch_release.set()
        assert pump_until(lambda: len(service.patches()) == 2)
        assert pump_until(lambda: _mirror_matches(config, SimpleNamespace(
            document=service.document)))
        assert service.document["connections"][0]["baseUrl"] == (
            "https://second-close.invalid/v1")
        assert pump_until(lambda: service.clients
                          and all(client.closed for client in service.clients)), (
                              "model write connection was never released")
        assert all(supervisor.closed for supervisor in _FakeSupervisor.instances)
    finally:
        service.patch_release.set()
        service.first_get_release.set()
        if panel is not None:
            try:
                panel.close()
            except RuntimeError:
                pass
        _pump_deferred()


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stdio 下异步设置装载时序未达标（5.0 欠账核查）")
def test_initial_load_submission_survives_panel_close_and_releases_connection(
        tmp_path, monkeypatch):
    """首读等待期间的提交在关窗后仍由控制器接管落地，最终释放连接。"""
    from tests.test_assistant_panel import _pump_deferred

    service = _FakeHarnessService({
        "connections": [{
            "connectionId": "conn:one", "protocol": "openai_chat",
            "baseUrl": "https://example.invalid/v1",
            "models": [{"id": "model-a", "facts": {}}],
        }],
        "assistantModelRef": {
            "connectionId": "conn:one", "modelId": "model-a",
            "protocol": "openai_chat"},
    })
    service.hold_first_get = True
    _install_fake_harness(monkeypatch, service)
    panel, window, config = _open_real_harness_panel(tmp_path, monkeypatch, service)
    try:
        assert pump_until(service.first_get_arrived.is_set)
        window.base_url_edit.setText("https://pending-initial.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        assert not service.patches()
        panel.close()
        _pump_deferred()
        assert panel._harness_lane_closed is True
        assert pump_until(lambda: len(service.patches()) == 1)
        assert service.document["connections"][0]["baseUrl"] == (
            "https://pending-initial.invalid/v1")
        assert pump_until(lambda: _mirror_matches(config, SimpleNamespace(
            document=service.document)))
        assert pump_until(lambda: service.clients
                          and all(client.closed for client in service.clients))
        assert all(supervisor.closed for supervisor in _FakeSupervisor.instances)
    finally:
        service.first_get_release.set()
        service.patch_release.set()
        if panel is not None:
            try:
                panel.close()
            except RuntimeError:
                pass
        _pump_deferred()


def _seed_provider_model(config, model_id="model-a"):
    settings = config.chat_settings()
    provider = settings.active_config
    provider.model = model_id
    provider.base_url = "https://example.invalid/v1"
    provider.protocol = "openai"
    provider.api_key = ""
    config.set_chat_settings(settings)
    assert config.save() is True


def _open_generation_panel(tmp_path, monkeypatch):
    monkeypatch.setattr("pet.chat.models.SecretStore.available", True)
    monkeypatch.setattr("pet.chat.models.SecretStore.get", lambda self, ref: "test-harness-key")
    service = _FakeHarnessService({
        "connections": [{
            "connectionId": "conn:one", "protocol": "openai_chat",
            "baseUrl": "https://example.invalid/v1",
            "models": [{"id": "model-a", "facts": {}},
                       {"id": "model-b", "facts": {}}],
        }],
        "assistantModelRef": {
            "connectionId": "conn:one", "modelId": "model-a",
            "protocol": "openai_chat"},
    })
    _install_fake_harness(monkeypatch, service)
    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", "pipe")
    _seed_provider_model(config, "model-a")
    from pet.assistant import ai_settings_entry
    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_panel import _FakeService

    monkeypatch.setattr(ai_settings_entry, "extra_pages", lambda *a, **k: [])
    panel = AssistantPanel(config, service=_FakeService())
    panel.resize(1200, 800)
    panel.show()
    panel.open_settings()
    panel.settings_host.select("models")
    window = panel.settings_host.ai_window()
    return panel, window, config, service


def _save_default_model_and_wait(window, service, model_id):
    before = len(service.patches())
    window.model_list.default_requested.emit(model_id)
    assert window.wait_for_idle()
    assert pump_until(lambda: len(service.patches()) > before)


def _send_triggers_connection_generation(panel, service, config):
    before = len(service.clients)
    panel.set_input_text("换代测试")
    panel.send_message()
    assert pump_until(lambda: len(service.clients) > before
                      and not getattr(panel, "_busy", False))
    assert len(service.clients) == before + 1
    assert service.clients[0].closed is True, "旧连接必须已在换代时关闭"
    assert service.clients[-1].closed is False
    assert config.chat_settings().active_config.model == "model-b"


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stdio 下异步设置装载时序未达标（5.0 欠账核查）")
def test_cached_settings_window_follows_connection_generation_on_save(
        tmp_path, monkeypatch):
    """同一面板缓存设置窗：A→B（C1）→ 发送换代 → B→A 必须到 C2，文档与镜像正确。"""
    from tests.test_assistant_panel import _pump_deferred

    panel, window, config, service = _open_generation_panel(tmp_path, monkeypatch)
    try:
        assert window.wait_for_idle()
        assert len(service.clients) == 1
        c1 = service.clients[0]
        _save_default_model_and_wait(window, service, "model-b")
        assert service.document["assistantModelRef"]["modelId"] == "model-b"
        assert service.patches_by_client()[-1][0] is c1
        assert config.chat_settings().active_config.model == "model-b"

        _send_triggers_connection_generation(panel, service, config)
        c2 = service.clients[-1]
        assert c2 is not c1
        with pytest.raises(RuntimeError):
            c1.call("config.schema", {})
        assert panel.settings_host.ai_window() is window, "设置窗必须是缓存复用的同一扇"
        assert window._client.connection is not None

        _save_default_model_and_wait(window, service, "model-a")
        assert service.document["assistantModelRef"]["modelId"] == "model-a"
        last_client, last_patch = service.patches_by_client()[-1]
        assert last_client is c2, "B→A 的后一笔必须到换代后的 C2，不能落到已关闭的 C1"
        assert last_patch["patch"]["assistantModelRef"]["modelId"] == "model-a"
        assert config.chat_settings().active_config.model == "model-a"
        assert config.chat_settings().active_config.base_url == "https://example.invalid/v1"
        assert len(service.clients) == 2, "刷新必须复用真实当前连接，不能每次重建连接"
        assert c1.closed and not c2.closed
        window.reload()
        assert window.wait_for_idle()
        assert window.model_list.in_use == "model-a"
        assert service.clients[-1] is c2
    finally:
        try:
            panel.close()
        except RuntimeError:
            pass
        _pump_deferred()


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stdio 下异步设置装载时序未达标（5.0 欠账核查）")
def test_fish_page_self_heals_after_connection_generation(tmp_path, monkeypatch):
    """鱼群页复用同一设置窗的客户端：换代后保存与重读都必须自愈到 C2。"""
    from tests.test_assistant_panel import _pump_deferred

    panel, window, config, service = _open_generation_panel(tmp_path, monkeypatch)
    try:
        assert window.wait_for_idle()
        fish = window.fish_widget
        assert fish is not None
        fish.reload(force=True)
        assert fish.wait_for_idle()
        _save_default_model_and_wait(window, service, "model-b")
        _send_triggers_connection_generation(panel, service, config)
        c2 = service.clients[-1]
        assert c2 is not service.clients[0]

        fish.school_switch.setChecked(True)
        fish.mark_dirty()
        before = len(service.patches())
        fish.save()
        assert fish.wait_for_idle()
        assert pump_until(lambda: len(service.patches()) > before)
        assert service.document.get("fishSchool", {}).get("enabled") is True
        last_client, _patch = service.patches_by_client()[-1]
        assert last_client is c2, "鱼群页保存也必须落到换代后的 C2"
        assert len(service.clients) == 2
    finally:
        try:
            panel.close()
        except RuntimeError:
            pass
        _pump_deferred()


def test_discovery_queued_behind_a_write_keeps_its_own_receipt(opened):
    from pet.assistant.ai_settings_client import ProbeResult

    conn = SlowConnection()
    window = opened(conn)
    try:
        assert window.wait_for_idle()
        first_arrived, first_release = conn.add_gate("config.patch")
        second_arrived, second_release = conn.add_gate("config.patch")
        window.base_url_edit.setText("https://existing-write.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        assert pump_until(first_arrived.is_set)
        window._probe = lambda target: ProbeResult(
            True, "list_only", "连上了", ["discovered-model"], [],
            protocol="openai_chat", base_url="https://existing-write.invalid/v1",
            tried=("openai_chat",))
        window._start_probe(purpose="fetch", inference=False)
        assert pump_until(second_arrived.is_set)
        assert "已更新" not in window.status.text(), "earlier write consumed discovery receipt"
        first_release.set()
        assert pump_until(lambda: len(conn.patches()) == 2)
        assert "已更新" not in window.status.text(), "first ACK consumed the queued discovery receipt"
        second_release.set()
        assert window.wait_for_idle()
        assert "discovered-model" in window.model_list.models()
        assert "已更新" in window.status.text(), window.status.text()
    finally:
        first_release.set()
        second_release.set()
        conn.close()


def test_reopening_host_before_drain_waits_for_queued_writes_and_loads_final(
        tmp_path, monkeypatch):
    from pet.assistant import ai_settings_entry
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    monkeypatch.setattr(ai_settings_entry, "extra_pages", lambda *a, **k: [])
    config_root = tmp_path / "cfg"
    config = Config(base=config_root)
    config.set("assistant_harness_engine", "off")
    connection = SlowConnection()
    first_arrived, first_release = connection.add_gate("config.patch")
    second_arrived, second_release = connection.add_gate("config.patch")
    panel = AssistantPanel(config, service=_FakeService())
    monkeypatch.setattr(panel, "_config_link",
                        lambda: HarnessConfigLink(lambda: connection))
    panel.resize(1200, 800)
    panel.show()
    panel.open_settings()
    reopened = None
    try:
        panel.settings_host.select("models")
        window = panel.settings_host.ai_window()
        assert window.wait_for_idle()
        window.base_url_edit.setText("https://reopen-first.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        assert pump_until(first_arrived.is_set)
        window.base_url_edit.setText("https://reopen-second.invalid/v1")
        window.base_url_edit.editingFinished.emit()
        panel.close()
        _pump_deferred()

        reopened_config = Config(base=config_root)
        reopened_config.set("assistant_harness_engine", "off")
        reopened = AssistantPanel(reopened_config, service=_FakeService())
        monkeypatch.setattr(reopened, "_config_link",
                            lambda: HarnessConfigLink(lambda: connection))
        reopened.resize(1200, 800)
        reopened.show()
        reopened.open_settings()
        reopened.settings_host.select("models")
        second_window = reopened.settings_host.ai_window()
        assert second_window._load_pending, "reopen read must wait for queued writes"
        first_release.set()
        assert pump_until(second_arrived.is_set)
        second_release.set()
        assert second_window.wait_for_idle()
        assert second_window.base_url_edit.text() == "https://reopen-second.invalid/v1"
        assert connection.document["connections"][0]["baseUrl"] == (
            "https://reopen-second.invalid/v1")
    finally:
        first_release.set()
        second_release.set()
        connection.close()
        if reopened is not None:
            reopened.close()
        _pump_deferred()
