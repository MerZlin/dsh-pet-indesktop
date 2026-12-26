# -*- coding: utf-8 -*-
"""P2-01：队列派发被明确拒绝后，不许被已排定的自动回调再次取件重试。

真实面板 + 真实 Qt 事件顺序：发送边界模拟 Harness `_fail` 的
`_set_busy(True)` → 明确拒绝 → `_set_busy(False)`（面板据此排下一次自动派发）。
修前失败恢复队首后，刚排定的回调下一帧又把同一条取走，两条队列会无限循环。
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as panel_mod  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


def _drain(seconds: float = 0.08) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _queued_panel(tmp_path, count: int):
    panel, service, _cfg = _panel(tmp_path)
    panel.set_input_text("占位回合")
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    assert panel._busy is True
    for index in range(count):
        panel.set_input_text(str(index))
        panel.send_message()
        app.processEvents()
    expected = tuple(str(index) for index in range(count))
    assert panel.queued_items() == expected
    return panel, service, rid


def _install_send(panel, monkeypatch, attempts, mode, *, cap=4):
    """替换发送边界：稳定明确拒绝，或不确定拒绝，或放行成功。"""

    def fake_send(text, **_kwargs):
        attempts.append(text)
        if mode["allow_success"]:
            panel._set_busy(True)
            return True
        # 驱动上限只用于防止修前死循环把测试挂死；正常路径一次就停。
        if len(attempts) >= cap:
            return False
        panel._set_busy(True)
        if mode["uncertain"]:
            panel._harness_submit_uncertain = True
            panel._set_state("提交未确认", kind=panel_mod.STATE_FAILED, tooltip="未确认")
        else:
            panel._set_state("失败", kind=panel_mod.STATE_FAILED, tooltip="明确拒绝")
        panel._set_busy(False)
        return False

    monkeypatch.setattr(panel, "_send_text", fake_send)


@pytest.mark.parametrize("count", [2, 3])
def test_explicit_rejection_retries_head_once_and_holds_until_release(tmp_path, monkeypatch, count):
    panel, service, rid = _queued_panel(tmp_path, count)
    expected = tuple(str(index) for index in range(count))
    attempts: list[str] = []
    mode = {"allow_success": False, "uncertain": False}
    _install_send(panel, monkeypatch, attempts, mode)
    try:
        service.finished.emit(rid, "答")
        _drain()

        assert attempts == ["0"], f"明确拒绝后队首只许自动尝试一次：{attempts}"
        assert panel.queued_items() == expected, "失败后顺序原样保留"
        assert panel.queue_held() is True, "显式拒绝后切到 hold，等用户按「发出」"

        # 已排定的自动回调继续跑也不许再取件。
        _drain()
        assert attempts == ["0"], f"已排定的回调不许再次取件：{attempts}"

        # 用户显式放行：同一条再试一次；成功之后其余按序继续。
        mode["allow_success"] = True
        attempts.clear()
        assert panel.release_queued() is True
        _drain()
        assert attempts == ["0"], f"手动放行只再尝试一条：{attempts}"
        assert panel.queued_items() == expected[1:]
        assert panel.queue_held() is False

        while panel.queued_items():
            assert panel._busy is True
            panel._set_busy(False)
            _drain()
        panel._set_busy(False)
        _drain()

        assert attempts == list(expected), f"成功路径按提交顺序继续：{attempts}"
        assert panel.queued_items() == ()
        assert panel.queue_count() == 0
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_uncertain_ack_keeps_hold_and_never_resubmits(tmp_path, monkeypatch):
    panel, service, rid = _queued_panel(tmp_path, 2)
    attempts: list[str] = []
    mode = {"allow_success": False, "uncertain": True}
    _install_send(panel, monkeypatch, attempts, mode)
    try:
        service.finished.emit(rid, "答")
        _drain()
        _drain()

        assert attempts == ["0"], f"ACK 不确定不许自动重发：{attempts}"
        assert panel.queued_items() == ("0", "1")
        assert panel.queue_held() is True
        assert panel._busy is False
    finally:
        panel.deleteLater()
        _pump_deferred()
