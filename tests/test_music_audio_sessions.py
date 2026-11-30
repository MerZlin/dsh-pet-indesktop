# -*- coding: utf-8 -*-
"""逐进程 WASAPI 音频会话（``pet/music/audio_sessions.py``）：合并口径 + COM 生命周期。

为什么需要这一层：产品的峰值探针只读**默认输出端点的总峰值**，它能回答"系统里
有没有声音"，回答不了"是不是**这个**播放器在出声"。于是"播放器自己静音了、别的东西
还在响"会被算成在放；窗口标题源也拿不到"这台播放器有没有真的在输出"的佐证（作者线
``media.music`` 的 ``audio_sessions.py`` 正是补这一格的实现，本条链从它移植）。

两条必须钉死的口径（都来自实测，写错了会静默失效）：

- **``GetAllSessions()`` 不许用**：它每次调用都重新取端点并 ``Activate``（本机实测
  ~23ms），1Hz 采样路径上不能这么花。枚举走缓存 manager 的
  ``GetSessionEnumerator``。
- **COM 接口线程亲和**：comtypes 的接口指针不能在别的线程白用，所以 manager 缓存
  带"是哪个线程建的"；换线程就重建，线程退出前 ``close()`` 配对 ``CoUninitialize``。

全部用例不碰真实音频设备：只替换 ``_enumerate_rows`` / ``pycaw.utils.AudioUtilities``
这两个 OS 边界，合并、过滤、节流、线程归属这些产品逻辑全走真路径。
"""
from __future__ import annotations

import sys

import threading
import time
import types

import pytest

from pet.music import audio_sessions as A


def _row(pid, state=1, muted=False, peak=0.0, exe="cloudmusic.exe"):
    """一行原始会话（``_enumerate_rows`` 的元组形状，state 是未映射的整数）。"""
    return (pid, state, muted, peak, exe)


# --------------------------------------------------------- 按 pid 合并的口径


def test_merge_skips_the_system_sounds_session():
    """pid 0 是 Windows 自己的"系统声音"，不是应用——不能当成一个播放器。"""
    merged = A._merge_rows([_row(0, exe=""), _row(4242)])
    assert [row.pid for row in merged] == [4242]


def test_merge_keeps_one_row_per_process():
    """同一进程多个会话（网易云实测两个）必须合并成一条，否则"半个进程出声"会
    被算成两个不同结论。"""
    merged = A._merge_rows([_row(7), _row(7)])
    assert len(merged) == 1


def test_merge_prefers_active_state():
    """任一会话 Active 即 active：主窗口会话与音频服务会话状态可以不同。"""
    merged = A._merge_rows([_row(7, state=0), _row(7, state=1)])
    assert merged[0].state == "active"


def test_merge_peak_is_the_loudest_session():
    """"有一点声音"这个事实不能被另一条静默会话盖掉。"""
    merged = A._merge_rows([_row(7, peak=0.0), _row(7, peak=0.42)])
    assert merged[0].peak == pytest.approx(0.42)


def test_merge_muted_only_when_every_session_is_muted():
    """主窗口没静音、只有一个辅助会话静音时，声音照样出得来。"""
    assert A._merge_rows([_row(7, muted=True), _row(7, muted=False)])[0].muted is False
    assert A._merge_rows([_row(7, muted=True), _row(7, muted=True)])[0].muted is True


def test_unknown_state_code_is_inactive():
    """认不出的状态码按 inactive 处理：宁可少报"在播"，不凭脏码让桌宠唱起来。"""
    assert A._merge_rows([_row(7, state=99)])[0].state == "inactive"


def test_peak_is_clamped_to_unit_range():
    """实测浏览器会话能读到 1.1989（混音放大溢出）：在这里收口，调用方不必各防一手。"""
    assert A._merge_rows([_row(7, peak=1.1989)])[0].peak == pytest.approx(1.0)
    assert A._merge_rows([_row(7, peak=-3.0)])[0].peak == pytest.approx(0.0)


def test_executable_name_is_normalised_and_backfilled():
    """exe 取小写；第一条拿不到进程名时由后面的会话补上。"""
    merged = A._merge_rows([_row(7, exe=""), _row(7, exe="CloudMusic.EXE")])
    assert merged[0].exe == "cloudmusic.exe"


# ------------------------------------------------------------- snapshot 的接缝


def test_snapshot_merges_the_rows(monkeypatch):
    monkeypatch.setattr(A, "_enumerate_rows", lambda: [_row(7, peak=0.3)])
    rows = A.snapshot()
    assert [(row.pid, row.state) for row in rows] == [(7, "active")]


def test_snapshot_returns_empty_when_enumeration_raises(monkeypatch):
    """枚举异常一律吞掉返回空元组：音乐识别绝不能因为第三方播放器把桌宠带崩。"""

    def boom():
        raise RuntimeError("endpoint gone")

    monkeypatch.setattr(A, "_enumerate_rows", boom)
    assert A.snapshot() == ()


def test_snapshot_returns_empty_when_rows_are_malformed(monkeypatch):
    """脏行（形状不对）不许冒泡：调用方拿到的只能是"没有证据"。"""
    monkeypatch.setattr(A, "_enumerate_rows", lambda: [object()])
    assert A.snapshot() == ()


def test_available_is_false_off_windows(monkeypatch):
    monkeypatch.setattr(A, "_available", None)
    monkeypatch.setattr(sys, "platform", "linux")
    assert A.available() is False


def test_available_is_false_without_pycaw(monkeypatch):
    """缺 pycaw 时整条证据不可用——这与"没有会话"是两回事（调用方据此降级）。"""
    monkeypatch.setattr(A, "_available", None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "pycaw.utils", None)
    assert A.available() is False


# ----------------------------------------------------- manager 缓存与线程亲和


class _Manager:
    def __init__(self, name: str) -> None:
        self.name = name


class _Speakers:
    def __init__(self, calls: list[float], manager: _Manager | None) -> None:
        self._calls = calls
        self._manager = manager

    @property
    def AudioSessionManager(self):
        self._calls.append(time.monotonic())
        if self._manager is None:
            raise RuntimeError("no endpoint")
        return self._manager


def _stub_speakers(monkeypatch, manager: _Manager | None):
    calls: list[float] = []
    utils = types.SimpleNamespace(GetSpeakers=lambda: _Speakers(calls, manager))
    module = types.ModuleType("pycaw.utils")
    module.AudioUtilities = utils
    monkeypatch.setitem(sys.modules, "pycaw.utils", module)
    return calls


def test_manager_is_cached_for_the_same_thread(monkeypatch):
    """稳态必须复用：1Hz 采样下每拍重建端点等于每秒一次 24ms 的 Activate。"""
    calls = _stub_speakers(monkeypatch, _Manager("m"))
    A.reset()
    assert A._session_manager().name == "m"
    assert A._session_manager().name == "m"
    assert len(calls) == 1


def test_manager_is_rebuilt_on_a_different_thread(monkeypatch):
    """COM 接口线程亲和：换线程必须重建（否则跨 apartment 使用是未定义行为）。"""
    calls = _stub_speakers(monkeypatch, _Manager("m"))
    A.reset()
    A._session_manager()
    result: list[object] = []

    def work() -> None:
        result.append(A._session_manager())
        A.close()

    thread = threading.Thread(target=work, name="music-test-audio-thread")
    thread.start()
    thread.join(5.0)
    assert result and result[0] is not None
    assert len(calls) == 2, "换线程要重建端点"


def test_broken_endpoint_is_throttled(monkeypatch):
    """端点打不开时按 30 秒冷却：设备被独占时每拍都去 Activate 只会更糟。"""
    calls = _stub_speakers(monkeypatch, None)
    A.reset()
    assert A._session_manager() is None
    assert A._session_manager() is None
    assert len(calls) == 1


def _stub_comtypes(monkeypatch):
    module = types.ModuleType("comtypes")
    module.uninit_calls = 0

    def _uninit() -> None:
        module.uninit_calls += 1

    module.CoInitialize = lambda: None
    module.CoUninitialize = _uninit
    monkeypatch.setitem(sys.modules, "comtypes", module)
    return module


def test_close_pairs_co_uninitialize_in_the_owning_thread(monkeypatch):
    """线程退出前 ``close()`` 必须配对一次 ``CoUninitialize``，否则 apartment 一直挂着。"""
    comtypes = _stub_comtypes(monkeypatch)
    _stub_speakers(monkeypatch, _Manager("m"))
    A.reset()

    def work() -> None:
        A._co_initialize()
        A._session_manager()
        A.close()

    thread = threading.Thread(target=work, name="music-test-close-thread")
    thread.start()
    thread.join(5.0)
    assert comtypes.uninit_calls == 1


def test_close_outside_its_apartment_does_not_uninitialize(monkeypatch):
    """没由我们 ``CoInitialize`` 过就不许 ``CoUninitialize``（会吃别人的引用计数）。"""
    comtypes = _stub_comtypes(monkeypatch)
    _stub_speakers(monkeypatch, _Manager("m"))
    A.reset()
    A.close()
    assert comtypes.uninit_calls == 0
