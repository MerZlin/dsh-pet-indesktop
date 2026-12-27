"""PetCore 单独运行时使用的夹具。全仓运行只复用防止真实 TTS 请求的夹具。"""
from __future__ import annotations

import sys

import pytest


@pytest.fixture(scope="session", autouse=True)
def _no_real_tts_synthesis(request):
    """测试里不许真的联网合成语音（edge-tts / 本地 OpenAI 兼容端点）。

    背景（2026-10-29 实测）：每个 `CoreHost` 都带真实 `SpeechService`，点击台词会在
    播报线程里触发合成。全量套件三次跑崩两次，栈都是**多个播报线程同时首次 import
    edge_tts**（模块级 `ssl.create_default_context`）+ importlib 等锁 → Windows 原生
    access violation。测试也不该依赖网络与合成耗时。

    **必须是 session 级**：函数级的 monkeypatch 在用例结束时就会还原，而播报线程常常
    活到用例之后——那时它会拿着真实实现去联网（这正是崩溃残留线程的形态）。

    需要真实合成的用例走 `SpeechService(synthesizer=...)` 这条路（自身带桩），
    不受这里影响；需要验证「网络失败分类」的用例自己注入会抛的 synthesizer。
    """
    if not any(item.path.name.startswith("test_petcore_") for item in request.session.items):
        yield
        return
    from unittest.mock import patch

    try:
        from petcore.net import tts as net_tts
        from petcore.net.errors import NETWORK, NetworkError
        from petcore.speech import service as speech_service
    except Exception:  # noqa: BLE001 - 依赖缺失时不影响其它测试
        yield
        return

    def _blocked(*_args, **_kwargs):
        raise NetworkError(reason=NETWORK)

    # 重试间隔 1.5s 在测试里只会拖慢；重试语义由各自用例显式控制。
    with patch.object(net_tts, "synthesize", _blocked), patch.object(
        speech_service, "RETRY_DELAY_S", 0.0
    ):
        yield


@pytest.fixture(scope="session", autouse=True)
def _separate_runtimes():
    yield
    assert "pet" not in sys.modules, "PetCore 测试加载了旧版应用"


@pytest.fixture(autouse=True)
def _offscreen_devices_and_dialogs(monkeypatch):
    """独立套件也不触碰真实声卡，不让原生模态框等待人工点击。"""
    from PySide6.QtMultimedia import QMediaPlayer, QSoundEffect
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMediaPlayer, "play", lambda self: None)
    monkeypatch.setattr(QSoundEffect, "play", lambda self: None)
    monkeypatch.setattr(QSoundEffect, "setSource", lambda self, source: None)
    monkeypatch.setattr(QSoundEffect, "status", lambda self: QSoundEffect.Status.Ready)
    for method in ("warning", "information", "critical", "about"):
        monkeypatch.setattr(QMessageBox, method, staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No))


@pytest.fixture(autouse=True)
def _dispose_top_level_widgets():
    """只派发目标自己的删除事件，避免全局事件队列污染下一个用例。"""
    yield
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if isinstance(app, QApplication):
        for widget in list(app.topLevelWidgets()):
            if shiboken6.isValid(widget):
                widget.deleteLater()
                QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
