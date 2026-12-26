# -*- coding: utf-8 -*-
"""逐进程音频会话作为**唱歌链路的第三份证据**：采样日程、缓存时效、COM 归属。

产品原本只有两条 COM 采样日程：``detect._peak_loop``（端点总峰值）与
``now_playing._probe_loop``（系统媒体会话）。B1 补齐"这个进程有没有在出声"时
最容易踩的坑是**再起一条采样链**：那会变成两个 COM apartment、端点各自重建，
而作者线（``media.music`` 的 ``sampling.py``）明确规定 COM 源必须固定一条常驻
线程。所以本文件把"只有一条采样链"当成**机器判据**钉住：

1. 逐进程会话采样发生在**峰值探针的那条线程**上（同一 tick、同一 apartment）；
2. ``audio_evidence()`` 是纯缓存读，调用线程一次 COM 都不做；
3. 缓存过期按"读不到"处理（旧行不许冒充"现在没声音"）；
4. 探针退出/复位时释放 COM 并清缓存，下一拍在新 apartment 里重建。

全部用例不碰真实音频设备：替换 ``audio_sessions.snapshot`` 与 ``_get_meter``
两个 OS 边界，缓存/线程/时效逻辑走真路径。
"""
from __future__ import annotations

import sys
import threading
import time

import pytest

from pet.music import audio_sessions as A
from pet.music import detect as D

FAST_INTERVAL = 0.02
FAST_IDLE = 0.4
FAST_STALE = 0.06


def _row(pid=4242, exe="cloudmusic.exe", state="active", muted=False, peak=0.3):
    return A.AudioSession(pid=pid, exe=exe, state=state, muted=muted, peak=peak)


@pytest.fixture(autouse=True)
def _fast_probe(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(D, "PEAK_PROBE_INTERVAL_SECONDS", FAST_INTERVAL)
    monkeypatch.setattr(D, "PEAK_PROBE_IDLE_EXIT_SECONDS", FAST_IDLE)
    monkeypatch.setattr(D, "AUDIO_ROWS_STALE_SECONDS", FAST_STALE)
    monkeypatch.setattr(A, "available", lambda: True)
    monkeypatch.setattr(D, "_get_meter", lambda: None)
    monkeypatch.setattr(A, "snapshot", lambda: (_row(),))
    D.reset_peak_probe()
    yield
    D.reset_peak_probe()


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ------------------------------------------------------------- 一条采样链


def test_audio_sampling_runs_on_the_peak_probe_thread(monkeypatch):
    """逐进程会话必须在**峰值探针线程**上采（COM 线程亲和 + 只留一条链）。"""
    threads: list[tuple[str, threading.Thread]] = []

    def fake_snapshot():
        threads.append((threading.current_thread().name, threading.current_thread()))
        return (_row(),)

    monkeypatch.setattr(A, "snapshot", fake_snapshot)
    D.peak_value()  # 拉起探针
    assert _wait_for(lambda: len(threads) >= 3), "探针没有按拍采样"

    names = {name for name, _thread in threads}
    idents = {thread.ident for _name, thread in threads}
    assert names == {"audio-peak-probe"}, names
    assert len(idents) == 1, "逐进程会话采样换过线程（会变成两个 COM apartment）"


def test_only_one_sampling_thread_is_started(monkeypatch):
    """拉起一次探针只增加**一条**线程：不许为了逐进程会话再起第二条。"""
    before = {thread.ident for thread in threading.enumerate()}
    D.peak_value()
    assert _wait_for(lambda: D._peak_thread is not None)
    after = {thread.ident for thread in threading.enumerate()}
    assert len(after - before) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="输出音频峰值采样仅 Windows")
def test_peak_and_audio_rows_share_the_tick(monkeypatch):
    """同一拍里两个缓存都刷新：诊断拿到的峰值与会话行属于同一时刻。"""
    calls: list[float] = []

    def fake_snapshot():
        calls.append(time.monotonic())
        return (_row(),)

    monkeypatch.setattr(A, "snapshot", fake_snapshot)
    D.peak_value()
    assert _wait_for(lambda: len(calls) >= 2)
    rows, available, reason = D.audio_evidence()
    assert available is True
    assert reason == ""
    assert [row.pid for row in rows] == [4242]


# ------------------------------------------------------- audio_evidence 契约


def test_audio_evidence_is_a_pure_cache_read(monkeypatch):
    """调用线程零 COM：与 ``peak_value()`` 同一条纪律（唱歌门跑在 Qt 主线程）。"""
    monkeypatch.setattr(A, "snapshot", lambda: (_row(),))
    D.refresh_audio_once()
    calls: list[int] = []
    monkeypatch.setattr(A, "snapshot", lambda: calls.append(1) or (_row(),))

    for _ in range(5):
        rows, available, _reason = D.audio_evidence()
        assert available is True and len(rows) == 1

    assert calls == [], "audio_evidence() 自己去采了一次会话"


def test_stale_audio_rows_are_not_evidence(monkeypatch):
    """旧行不许冒充"现在没声音"：过期即按读不到处理（交回会话/峰值）。"""
    D.refresh_audio_once()
    time.sleep(FAST_STALE + 0.05)
    rows, available, reason = D.audio_evidence(allow_start=False)
    assert rows == ()
    assert available is False
    assert "过期" in reason


def test_audio_evidence_never_starts_the_probe_on_demand(monkeypatch):
    """``allow_start=False``（歌词链路）只借用已有证据，不拉探针。"""
    rows, available, reason = D.audio_evidence(allow_start=False)
    assert (rows, available) == ((), False)
    assert D._peak_thread is None
    assert reason


def test_audio_evidence_reports_unsupported_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    rows, available, reason = D.audio_evidence()
    assert (rows, available) == ((), False)
    assert "仅 Windows" in reason


def test_audio_evidence_reports_missing_pycaw(monkeypatch):
    monkeypatch.setattr(A, "available", lambda: False)
    rows, available, reason = D.audio_evidence()
    assert (rows, available) == ((), False)
    assert "pycaw" in reason


def test_empty_audio_rows_stay_available(monkeypatch):
    """"枚举成功但没有会话"（=没有任何程序在出声）与"读不到"是两回事。"""
    monkeypatch.setattr(A, "snapshot", lambda: ())
    D.refresh_audio_once()
    rows, available, _reason = D.audio_evidence()
    assert rows == ()
    assert available is True


# --------------------------------------------------- COM 生命周期与线程守卫


def test_refresh_audio_once_refuses_foreign_thread_while_probe_runs(monkeypatch):
    """探针在跑时只许它自己采：跨线程复用 COM 接口是 #339 那条红线的反面。"""
    D.peak_value()
    assert _wait_for(lambda: D._peak_thread is not None and D._peak_thread.is_alive())
    with pytest.raises(RuntimeError):
        D.refresh_audio_once()


def test_probe_exit_releases_the_audio_session_manager(monkeypatch):
    """线程收尾要在 ``CoUninitialize`` 之前把 manager 丢掉（否则是 UB）。"""
    closed: list[str] = []
    monkeypatch.setattr(A, "close", lambda: closed.append(threading.current_thread().name))
    D.peak_value()
    assert _wait_for(lambda: D._peak_thread is not None)
    assert _wait_for(lambda: D._peak_thread is None, timeout=3.0), "探针没有按空闲期限退出"
    assert closed == ["audio-peak-probe"]


def test_probe_exit_clears_the_audio_rows(monkeypatch):
    D.peak_value()
    assert _wait_for(lambda: D._peak_thread is not None)
    assert _wait_for(lambda: D._peak_thread is None, timeout=3.0)
    assert D.audio_evidence(allow_start=False)[0] == ()


def test_reset_peak_probe_clears_the_audio_rows(monkeypatch):
    D.refresh_audio_once()
    assert D.audio_evidence(allow_start=False)[1] is True
    D.reset_peak_probe()
    rows, available, reason = D.audio_evidence(allow_start=False)
    assert (rows, available) == ((), False)
    assert reason
