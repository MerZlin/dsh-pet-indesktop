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


def _seed_provider_model(config, model_id="model-a"):
    settings = config.chat_settings()
    provider = settings.active_config
    provider.model = model_id
    provider.base_url = "https://example.invalid/v1"
    provider.protocol = "openai"
    provider.api_key = ""
    config.set_chat_settings(settings)
    assert config.save() is True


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
