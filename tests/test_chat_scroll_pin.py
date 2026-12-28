# -*- coding: utf-8 -*-
"""贴底补偿拍：三个宿主**共用同一个**实现与同一条判据（4.5 A13 / PR #245 第三块）。

``tests/test_chat_scroll_lifecycle.py`` 钉的是两个聊天窗的**生命周期**（关窗/切会话
后迟到的一拍不许夺回视口）。这一份补的是 PR #245 落地的另一半，以及"共用"这件事
本身：

1. 助手面板不再用 ``QTimer.singleShot(0, self, self._follow_bottom)`` 排拍——那块
   没有句柄也没有取消口，每次请求都往事件队列排一个待派发的可调用对象；
2. 三个宿主（现代聊天窗 / 经典聊天窗 / 助手面板）指向**同一个**模块，而不是各自
   再写一份贴底计时器；
3. ``ScrollPin`` 的可合并语义（一窗只有一拍在飞）对助手面板同样成立。

**口径差异必须写清、也要被钉住**：聊天窗那边的迟到回调**会**夺回视口（它修的是
"用户上翻被拽回底部"）；助手面板的迟到回调只是再跑一次 ``_scroll_to_bottom(force=False)``，
里面还会再判一次 ``_stick_to_bottom``，所以它**伤不到**用户。这一份验的是资源与
"一条判据"，不是同一个 bug 的第二次修复。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.scroll_pin import ScrollPin  # noqa: E402

app = QApplication.instance() or QApplication([])

PET_DIR = Path(__file__).resolve().parent.parent / "pet"


def _source(relative: str) -> str:
    return (PET_DIR / relative).read_text(encoding="utf-8")


def _pump(seconds: float = 0.2) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


# ------------------------------------------------------------ ② 合并语义（可观察）
@pytest.mark.parametrize(
    "relative,import_line",
    [
        ("chat/widgets.py", "from .scroll_pin import ScrollPin"),
        ("chat/legacy_widgets.py", "from .scroll_pin import ScrollPin"),
    ],
)
def test_every_bottom_pin_host_uses_the_shared_module(relative, import_line):
    """宿主都从 ``chat/scroll_pin.py`` 拿实现——不许各自再抄一份计时器。"""
    source = _source(relative)
    assert import_line in source
    assert "class ScrollPin" not in source, f"{relative} 又自己实现了一套贴底计时器"


class _Host(QObject):
    """最小的宿主替身（真 QObject：``ScrollPin`` 拿它当 Qt parent）：只记落地次数。"""

    def __init__(self) -> None:
        super().__init__()
        self.applied = 0

    def apply(self) -> None:
        self.applied += 1


def test_many_requests_collapse_into_one_shot():
    """一串请求只落地一拍——这是"一窗只有一拍在飞"的可观察断言。"""
    host = _Host()
    pin = ScrollPin(host, host.apply)
    for _ in range(50):
        pin.request()
    _pump()
    assert host.applied == 1


def test_a_cancelled_shot_never_lands():
    """取消之后那一拍不执行（已经投递到队列的 ``timeout`` 也被 ``_armed`` 拦住）。"""
    host = _Host()
    pin = ScrollPin(host, host.apply)
    pin.request()
    pin.cancel()
    _pump()
    assert host.applied == 0


def test_a_request_after_the_shot_lands_again():
    """一拍落地之后再请求，还能再落地一次（不是"只用一次就废"）。"""
    host = _Host()
    pin = ScrollPin(host, host.apply)
    pin.request()
    _pump()
    pin.request()
    _pump()
    assert host.applied == 2
