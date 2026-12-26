# -*- coding: utf-8 -*-
"""DSH 外部对话的**产品入口**（B2/A10 收口）：菜单项 + 设置页行 + 弹窗。

这一批补的是"用户能不能开、能不能看出为什么没开"，所以用例只钉这几件事：

1. 两个入口真的存在（右键菜单「Agent 联动 → 外部对话…」、设置页「Agent 联动」框里一行）；
2. **打开 ≠ 启用**：只打开弹窗不会写任何启用文件、不会起监听；
3. 启用/停用只动**这个 profile 自己的**启用文件，停用顺手擦掉运行时描述；
4. 每个 profile 的状态与失败原因用产品人话说完（不显示内部码）；
5. 只读投影有界、不写本地权威、关窗即收线程（没有后台常驻）。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from pet.agent_link import dsh_channel
from pet.agent_link.channel_dialog import (
    DshChannelDialog,
    _human_reason,
    build_channel_row,
    frame_line,
    open_dsh_channel_dialog,
    state_text,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def profile(tmp_path):
    root = tmp_path / "profiles" / "web"
    root.mkdir(parents=True)
    (root / "package.json").write_text(
        json.dumps({"name": "dsh-profile-web", "private": True}), encoding="utf-8")
    return root


def _write_endpoint(profile: Path, port: int, *, token: str = "t" * 40) -> None:
    """把某个 profile 摆成"已启用且有端点"的状态（只写该 profile 自己的文件）。"""
    (profile / dsh_channel.CONFIG_NAME).write_text(json.dumps({
        "version": 1, "enabled": True, "host": "127.0.0.1", "port": port,
        "askApproval": True, "sandboxMode": "",
    }), encoding="utf-8")
    (profile / dsh_channel.INFO_NAME).write_text(json.dumps({
        "version": "2.0.0", "bootId": "b" * 32, "host": "127.0.0.1", "port": port,
        "origin": f"http://127.0.0.1:{port}", "token": token,
        "pid": 4242, "startedAt": 1,
    }), encoding="utf-8")


class _FakeClient:
    """可控客户端：按脚本吐帧，然后等 stop（不碰任何真端口）。"""

    def __init__(self, frames: list[dict], *, reason: str = "", stop_after: int = 0):
        self.frames = list(frames)
        self.reason = reason
        self.stop_after = stop_after
        self.closed = False
        self.calls = 0

    def events(self, stop, *, idle_sleep: float = 0.5, since: int = 0):
        self.calls += 1
        yield {"kind": "connection", "ok": True, "reason": ""}
        for index, frame in enumerate(self.frames):
            if stop.is_set():
                return
            yield frame
            if self.stop_after and index + 1 >= self.stop_after:
                if self.reason:
                    yield {"kind": "connection", "ok": False, "reason": self.reason}
                return
        while not stop.is_set():
            stop.wait(0.05)

    def history(self, **_kwargs):
        return []

    def close_active(self) -> None:
        self.closed = True


# ------------------------------------------------------------------ 纯文案
def test_state_text_is_user_language():
    from pet.agent_link.dsh_channel import ChannelStatus

    assert state_text(ChannelStatus(enabled=False, available=False)) == "未启用"
    assert state_text(ChannelStatus(enabled=True, available=False,
                                    detail="端口已被占用（另一个 profile 或别的程序）")) \
        == "已启用但连不上 · 端口已被占用（另一个 profile 或别的程序）"
    assert state_text(ChannelStatus(enabled=True, available=True, port=4321)) \
        == "已启用 · 端口 4321"


def test_state_text_never_leaks_internal_codes():
    """不可用时必须给一句人话，不能只剩内部码。"""
    from pet.agent_link.dsh_channel import ChannelStatus

    status = ChannelStatus(enabled=True, available=False, reason="endpoint_unavailable")
    text = state_text(status)
    assert "endpoint_unavailable" not in text


def test_frame_line_labels():
    assert frame_line({"kind": "assistant", "text": "好"}) == "DSH：好"
    assert frame_line({"kind": "user", "text": "在吗"}) == "你（外部）：在吗"
    assert frame_line({"kind": "tool-call", "tool": "bash", "args": "{}"}) == "工具调用：bash {}"
    assert frame_line({"kind": "turn-end", "reason": "completed"}) == "回合结束：completed"


def test_human_reason_maps_codes():
    err = dsh_channel.ChannelError("non_loopback_host")
    assert "本机" in _human_reason(err)
    assert _human_reason(dsh_channel.ChannelError("bad_port")) == "端口不对"
    assert _human_reason(dsh_channel.ChannelError("weird", "细节")) == "细节"


# ------------------------------------------------------------------ 入口存在
def test_context_menu_has_the_entry(qapp):
    from pet.context_menus.shared import add_agent_link_menu

    fired: list[int] = []

    class _Cfg:
        def get(self, _key, default=None):
            return {}

    class _Pet:
        cfg = _Cfg()

        def toggle_agent_link(self, *_a, **_k):
            return None

        def open_dsh_channel_dialog(self):
            fired.append(1)

    menu = QMenu()
    add_agent_link_menu(menu, _Pet())
    sub = next(a.menu() for a in menu.actions() if a.text() == "Agent 联动")
    entry = [a for a in sub.actions() if a.text() == "外部对话…"]
    assert len(entry) == 1, "右键菜单必须有「外部对话…」"
    assert entry[0].isCheckable() is False, "它不是开关：勾选态会让人以为已在监听"
    entry[0].trigger()
    assert fired == [1]


def test_settings_row_exists_and_opens_dialog(qapp, monkeypatch):
    host = QWidget()
    row = build_channel_row(host)
    assert row.objectName() == "settingRow_dsh_channel"

    from pet.agent_link import channel_dialog as mod

    opened: list[object] = []
    monkeypatch.setattr(mod, "open_dsh_channel_dialog", lambda parent, **k: opened.append(parent))
    btn = row.control
    assert btn.text() == "打开…"
    btn.click()
    assert opened == [host], "点「打开…」必须打开这个弹窗"


def test_open_reuses_one_window(qapp, profile, monkeypatch):
    host = QWidget()
    first = open_dsh_channel_dialog(host, profiles=lambda: [])
    second = open_dsh_channel_dialog(host, profiles=lambda: [])
    assert first is second, "重复打开必须复用同一个窗口"
    first.close()


# ------------------------------------------------------------------ 打开 ≠ 启用
def test_opening_does_not_enable_anything(qapp, profile):
    dialog = DshChannelDialog(profiles=lambda: [profile])
    try:
        rows = dialog.rows()
        assert [r["name"] for r in rows] == ["web"]
        assert rows[0]["status"].enabled is False
        assert rows[0]["status"].available is False
        # 关键：只打开窗口不得写启用文件
        assert not (profile / dsh_channel.CONFIG_NAME).exists(), (
            "打开弹窗不得等于启用")
        assert not (profile / dsh_channel.INFO_NAME).exists()
        assert "一个都没启用" in dialog.hint_label.text()
    finally:
        dialog.close()


def test_empty_profile_list_is_honest(qapp, tmp_path):
    dialog = DshChannelDialog(profiles=lambda: [])
    try:
        assert dialog.rows() == []
        assert "还没找到 DSH 的配置" in dialog.card_layout.itemAt(0).widget().text()
    finally:
        dialog.close()


# ------------------------------------------------------------------ 启用 / 停用
def test_enable_then_disable_round_trip(qapp, profile):
    dialog = DshChannelDialog(profiles=lambda: [profile])
    try:
        dialog._on_enable(profile)
        raw = json.loads((profile / dsh_channel.CONFIG_NAME).read_text(encoding="utf-8"))
        assert raw["enabled"] is True
        assert "token" not in json.dumps(raw).lower()
        assert raw["port"] > 0
        status = dsh_channel.channel_status(profile)
        assert status.enabled is True
        assert status.available is False, "没起监听时不能报可用"
        assert "需要重启一次 DSH" in dialog.hint_label.text()

        dialog._on_disable(profile)
        raw = json.loads((profile / dsh_channel.CONFIG_NAME).read_text(encoding="utf-8"))
        assert raw["enabled"] is False
        assert not (profile / dsh_channel.INFO_NAME).exists()
        assert "已停用" in dialog.hint_label.text()
    finally:
        dialog.close()


def test_port_in_use_reason_is_shown(qapp, profile):
    """失败原因要落到用户看得见的那句话上（不是内部码）。"""
    _write_endpoint(profile, 4321)
    (profile / dsh_channel.STATUS_NAME).write_text(
        json.dumps({"bootId": "x", "listening": False, "port": 4321,
                    "error": "port_in_use"}), encoding="utf-8")
    (profile / dsh_channel.INFO_NAME).unlink()   # 起不来 = 没有 info
    dialog = DshChannelDialog(profiles=lambda: [profile])
    try:
        text = state_text(dialog.rows()[0]["status"])
        assert "端口已被占用" in text, text
        assert "port_in_use" not in text
    finally:
        dialog.close()


def test_disable_removes_endpoint_marker(qapp, profile):
    _write_endpoint(profile, 4321)
    assert (profile / dsh_channel.INFO_NAME).exists()
    # 这一条只看"停用会不会擦掉端点描述"，不该真去连一个没人监听的端口：真客户端
    # 的 connect 上限是 4s，而关窗收线只有 2s，等不到时会给同进程后面的用例留一根
    # 同名线程（`test_close_stops_the_stream` 那条全局线程扫描就是这么偶尔红的）。
    dialog = DshChannelDialog(profiles=lambda: [profile],
                              client_factory=lambda *a, **k: _FakeClient([]))
    try:
        dialog._on_disable(profile)
        assert not (profile / dsh_channel.INFO_NAME).exists()
    finally:
        dialog.close()


# ------------------------------------------------------------------ 只读投影
def test_projection_renders_and_is_bounded(qapp, profile):
    _write_endpoint(profile, 4321)
    frames = [{"kind": "assistant", "seq": i, "text": f"第{i}条"} for i in range(1, 8)]
    fake = _FakeClient(frames)
    dialog = DshChannelDialog(profiles=lambda: [profile], client_factory=lambda *a, **k: fake)
    try:
        deadline = time.time() + 5
        while time.time() < deadline and len(dialog._projection.items()) < len(frames):
            qapp.processEvents()
            time.sleep(0.02)
        dialog._render_projection()
        text = dialog.transcript.toPlainText()
        assert "DSH：第1条" in text
        assert "DSH：第7条" in text
        assert dialog.transcript.maximumBlockCount() == 200, "投影区必须有界"
        assert dialog._projection.namespace == "dsh-external"
        assert dialog._projection.local_permission_changes == 0
    finally:
        dialog.close()


def test_close_stops_the_stream(qapp, profile):
    _write_endpoint(profile, 4321)
    fake = _FakeClient([{"kind": "assistant", "seq": 1, "text": "hi"}])
    dialog = DshChannelDialog(profiles=lambda: [profile], client_factory=lambda *a, **k: fake)
    deadline = time.time() + 5
    while time.time() < deadline and dialog._worker is None:
        qapp.processEvents()
        time.sleep(0.02)
    assert dialog._worker is not None, "有可用端点时应当开始订阅"
    worker = dialog._worker
    dialog.close()
    assert worker.is_alive() is False, "关窗必须把订阅线程收掉（没有后台常驻）"
    assert fake.closed is True
    assert not [t for t in threading.enumerate() if t.name == "pet-dsh-channel-view"]


def test_unavailable_channel_does_not_start_a_thread(qapp, profile):
    """外部不可用时只是显示原因：不起线程、不弹错、不影响别的功能。"""
    dialog = DshChannelDialog(profiles=lambda: [profile])
    try:
        assert dialog._worker is None, "没有可用端点时不得起订阅线程"
        assert "没有可用的通道" in dialog.transcript_label.text(), (
            "不可用时要说清原因，而不是留一句「正在加载」")
        # 状态区照常渲染这一行（未启用），不影响任何其它功能。
        assert [r["name"] for r in dialog.rows()] == ["web"]
    finally:
        dialog.close()


def test_dialog_does_not_touch_local_authority(qapp, profile, monkeypatch):
    """弹窗只读：不得调用本地权限/会话写入点。"""
    calls: list[str] = []

    def _boom(name):
        def _inner(*_a, **_k):
            calls.append(name)
            raise AssertionError(f"外部对话弹窗不该调用 {name}")
        return _inner

    for attr in ("write_session", "append_message", "set_permission"):
        monkeypatch.setattr(dsh_channel, attr, _boom(attr), raising=False)
    dialog = DshChannelDialog(profiles=lambda: [profile])
    try:
        dialog._on_enable(profile)
        dialog._on_disable(profile)
        dialog._render_projection()
    finally:
        dialog.close()
    assert calls == []
