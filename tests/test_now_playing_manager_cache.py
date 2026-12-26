# -*- coding: utf-8 -*-
"""SMTC manager 跨入口复用与生命周期回归（issue #468）。

#468：``now_playing.py`` 仍有入口绕过 ``_manager_async`` 每拍 ``request_async()``，
在系统 NPSMSvc 里累积登记。本文件离线钉住：

1. 四个 manager 消费入口在同一线程共享同一份缓存 manager；
2. 缓存 manager 的 ``get_sessions()`` 失败 → 当拍如实报错且不偷重建，下一拍恰好
   重建一次；永久故障不被缓存掩盖，也不在单次调用里触发重试风暴；
3. 缓存按线程与 ``manager_cls`` 类身份隔离；
4. 线程退出 / 读线程退役后，其缓存的 manager 随之释放，不留强引用。

全部用例不碰真实 WinRT：只替换 ``now_playing._import_winrt`` 与进程探测。
"""
from __future__ import annotations

import gc
import threading
import weakref

import pytest

from pet.music import now_playing


class _Sec:
    def __init__(self, value: float):
        self._value = value

    def total_seconds(self) -> float:
        return self._value


class _Session:
    source_app_user_model_id = "cloudmusic.exe"

    def get_playback_info(self):
        return type(
            "I", (), {
                "playback_status": 4,
                "playback_type": 1,
                "playback_rate": 1.0,
                "controls": type(
                    "C", (), {"is_next_enabled": True, "is_previous_enabled": True}
                )(),
            },
        )()

    def get_timeline_properties(self):
        return type(
            "T", (), {
                "position": _Sec(1.0), "end_time": _Sec(200.0), "last_updated_time": None,
            },
        )()

    async def try_get_media_properties_async(self):
        return type("P", (), {"title": "夜曲", "artist": "周杰伦", "album_title": ""})()

    async def try_skip_previous_async(self):
        return True

    async def try_skip_next_async(self):
        return True

    async def try_toggle_play_pause_async(self):
        return True

    async def try_play_async(self):
        return True


class _TrackedManager:
    def __init__(self, label, broken_generations, generation):
        self.label = label
        self.generation = generation
        self._broken = broken_generations
        self.used_threads = []

    def get_sessions(self):
        self.used_threads.append(threading.current_thread().name)
        if self.generation in self._broken:
            raise RuntimeError(f"simulated SMTC outage on manager {self.label}")
        return [_Session()]


def _install_tracked_winrt(monkeypatch, *, outage=None):
    """返回 ``(activations, broken_generations, attempts, current_gen)``。"""
    activations = []
    broken_generations = set()
    attempts = []
    current_gen = [1]
    outage = outage if outage is not None else {"down": False}

    class _Cls:
        @staticmethod
        async def request_async():
            attempts.append(threading.current_thread().name)
            if outage["down"]:
                raise RuntimeError("simulated request_async outage")
            mgr = _TrackedManager(
                len(activations) + 1, broken_generations, current_gen[0]
            )
            activations.append(mgr)
            return mgr

    monkeypatch.setattr(now_playing, "_import_winrt", lambda: _Cls)
    monkeypatch.setattr(now_playing, "player_process_running", lambda exe: True)
    monkeypatch.setattr(now_playing.platform_facts, "is_windows", lambda: True)
    return activations, broken_generations, attempts, current_gen


@pytest.fixture
def _clean_manager_state():
    now_playing.reset_session_probe()
    now_playing._drop_manager()
    yield
    now_playing._drop_manager()
    now_playing.reset_session_probe()


def test_four_entries_share_one_per_thread_manager(monkeypatch, _clean_manager_state):
    """同一线程上四个 manager 消费入口与公开控制入口反复调用只激活一次。"""
    activations, *_ = _install_tracked_winrt(monkeypatch)

    for _ in range(20):
        assert now_playing._run_sync(now_playing._read_async(None)) is not None
        assert now_playing._run_sync(now_playing._facts_async()) != ()
        assert now_playing._run_sync(now_playing._pick_playback_session()) is not None
        assert now_playing._run_sync(now_playing._play_session_async("cloudmusic.exe")) is True
        assert now_playing.toggle_play_pause() is True
        assert now_playing.skip_track("next") is True
        assert now_playing.play_session_for("cloudmusic.exe") is True

    assert len(activations) == 1, (
        f"四个入口共享每线程 manager 失败：20 轮共激活 {len(activations)} 次，期望 1 次"
    )
    assert set(activations[0].used_threads) == {threading.current_thread().name}


def test_media_sampling_ticks_activate_once_on_reader_thread(monkeypatch, _clean_manager_state):
    """歌词采样 + 会话探针（走 _Reader）多拍只激活一次，且 OS 请求不在调用线程。"""
    activations, _, attempts, _ = _install_tracked_winrt(monkeypatch)

    for _ in range(30):
        assert now_playing.get_now_playing() is not None
        assert now_playing.refresh_session_probe_once() != ()

    assert len(activations) == 1, f"采样每拍重新激活：{len(activations)} 次"
    assert set(attempts) == {"smtc-read"}, f"request_async 跑错线程：{set(attempts)}"
    assert set(activations[0].used_threads) == {"smtc-read"}


@pytest.mark.parametrize("entry", ["read", "facts", "pick", "play_session"])
def test_failed_manager_drops_cache_and_rebuilds_once(entry, monkeypatch, _clean_manager_state):
    """get_sessions 失败：当拍如实报错且不偷重建，下一拍恰好重建一次并复用新 manager。"""
    activations, broken, _, current_gen = _install_tracked_winrt(monkeypatch)
    calls = {
        "read": lambda: now_playing._run_sync(now_playing._read_async(None)),
        "facts": lambda: now_playing._run_sync(now_playing._facts_async()),
        "pick": lambda: now_playing._run_sync(now_playing._pick_playback_session()),
        "play_session": lambda: now_playing._run_sync(
            now_playing._play_session_async("cloudmusic.exe")
        ),
    }[entry]

    assert calls() is not None
    assert len(activations) == 1, "前提：首拍已建立并缓存 manager"

    broken.add(current_gen[0])
    with pytest.raises(RuntimeError):
        calls()
    assert len(activations) == 1, (
        f"{entry} 在失败当拍就重新激活（或未缓存、每拍激活）：{len(activations)} 次"
    )

    current_gen[0] += 1
    for _ in range(5):
        assert calls() is not None
    assert len(activations) == 2, (
        f"{entry} 失败后未恰好重建一次：总激活 {len(activations)} 次，期望 2 次"
    )


def test_persistent_outage_never_serves_stale_cache_and_bounds_attempts(
    monkeypatch, _clean_manager_state
):
    """永久故障不被缓存掩盖：公开入口按口径降级、不吐旧数据；每次调用最多 1 次激活尝试。"""
    outage = {"down": False}
    _, broken, attempts, _ = _install_tracked_winrt(monkeypatch, outage=outage)

    assert now_playing.get_now_playing() is not None
    assert now_playing.toggle_play_pause() is True
    before = len(attempts)

    outage["down"] = True
    broken.add(1)

    with pytest.raises(RuntimeError):
        now_playing._run_sync(now_playing._read_async(None))
    assert len(attempts) - before <= 1, "单次失败调用内出现了多次激活尝试（重试风暴）"

    for _ in range(5):
        assert now_playing.get_now_playing() is None, "服务挂掉时不许拿缓存伪装成正常曲目"
        assert now_playing.toggle_play_pause() is False
        assert now_playing.skip_track("next") is False
        assert now_playing.play_session_for("cloudmusic.exe") is False

    assert len(attempts) - before <= 1 + 20, (
        f"故障期间每次调用不止尝试一次激活：共 {len(attempts) - before} 次"
    )

    outage["down"] = False
    broken.clear()
    assert now_playing.get_now_playing() is not None, "服务恢复后必须能自愈，不被坏缓存卡死"


def test_manager_cache_isolated_by_thread_and_manager_class(monkeypatch, _clean_manager_state):
    """不同线程各自持有自己的 manager；manager_cls 身份变化时旧缓存不复用。"""
    activations, *_ = _install_tracked_winrt(monkeypatch)
    results = {}
    errors = []
    barrier = threading.Barrier(2, timeout=5.0)

    def worker(tag):
        try:
            for _ in range(3):
                now_playing._run_sync(now_playing._read_async(None))
            results[tag] = now_playing._MANAGER_LOCAL.manager
            barrier.wait()
            now_playing._run_sync(now_playing._read_async(None))
            results[tag + "_after"] = now_playing._MANAGER_LOCAL.manager
        except Exception as exc:  # 线程断言回传主线程
            errors.append(exc)
        finally:
            now_playing._drop_manager()

    t1 = threading.Thread(target=worker, args=("t1",), name="cache-t1")
    t2 = threading.Thread(target=worker, args=("t2",), name="cache-t2")
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errors, errors
    assert not t1.is_alive() and not t2.is_alive()

    assert results["t1"] is results["t1_after"]
    assert results["t2"] is results["t2_after"]
    assert results["t1"] is not results["t2"], "不同线程串用了同一个 manager 缓存"
    assert len(activations) == 2, f"每线程应各激活一次，实际 {len(activations)} 次"

    # 主线程先缓存 _Cls 的 manager；不手动 _drop_manager，只换 manager_cls 类对象。
    now_playing._run_sync(now_playing._read_async(None))
    cls_a_manager = now_playing._MANAGER_LOCAL.manager
    cls_b_managers = []

    class _ClsB:
        @staticmethod
        async def request_async():
            mgr = _TrackedManager("cls-b", set(), 1)
            cls_b_managers.append(mgr)
            return mgr

    monkeypatch.setattr(now_playing, "_import_winrt", lambda: _ClsB)
    for _ in range(3):
        now_playing._run_sync(now_playing._read_async(None))
    assert len(cls_b_managers) == 1, "_ClsB 未激活或同一线程未复用新类缓存"
    assert now_playing._MANAGER_LOCAL.manager is cls_b_managers[0]
    assert now_playing._MANAGER_LOCAL.manager is not cls_a_manager


def test_retired_threads_release_cached_manager_without_leak(monkeypatch, _clean_manager_state):
    """短生命周期线程退出与 _Reader 退役后，其缓存的 manager 必须释放（无强引用残留）。"""
    activations, *_ = _install_tracked_winrt(monkeypatch)

    # 不在 worker 末尾手动 _drop_manager：测的是线程自然退出本身释放 local 缓存。
    def natural_exit():
        now_playing._run_sync(now_playing._read_async(None))

    worker = threading.Thread(target=natural_exit, name="cache-once")
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert len(activations) == 1
    ref = weakref.ref(activations[0])
    activations.clear()
    gc.collect()
    assert ref() is None, "线程退出后 manager 仍被强引用持有（线程缓存泄漏）"

    assert now_playing.get_now_playing() is not None
    reader = now_playing._reader
    assert reader is not None
    ref = weakref.ref(activations[-1])
    activations.clear()
    reader_thread = reader._thread

    now_playing.reset_readers()
    reader_thread.join(timeout=5.0)
    assert not reader_thread.is_alive(), "退役的空闲读线程没有退出"
    gc.collect()
    assert ref() is None, "读线程退役后其缓存的 manager 未释放"

    assert now_playing.get_now_playing() is not None, "退役后新读线程应能重建并正常采样"
