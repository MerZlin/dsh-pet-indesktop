# -*- coding: utf-8 -*-
"""SMTC 同步 COM 读取**卡死**时的有界读取 / 降级 / 恢复契约。

背景（本文件钉的缺陷）：``asyncio.wait_for`` 只能取消**回到事件循环之后**的
等待。SMTC 这条链上真正会永久卡住的是**同步 COM 调用**——``manager.get_sessions()``、
``session.get_playback_info()``、``session.get_timeline_properties()``——它们把
事件循环线程本身钉在调用里，超时永远等不到触发点。后果是三层：

1. 歌词采样线程（``music-lyric-sample``）永久卡死 → 忙门 ``_sampling`` 一直为
   True → ``_on_tick`` 每一拍都在第一道闸门返回 → **歌词再也不更新**，
   而且"关闭再打开歌词"会复用它（线程还 alive），照样不更新；
2. 会话探针线程（``smtc-session-probe``）永久卡死 → ``_ensure_session_probe``
   看它 alive 就不再拉起新的 → 唱歌门永远读到过期事实；
3. 卡住那条线程收不回来（COM 调用不可中断），任何"等它收尾"的 join 都会把
   调用方一起拖住。

所以期限只能由**另一条线程**数：读线程 + 调用方有界等待 + 超时降级。本文件的
八条契约：

1. 卡死时 ``get_now_playing()`` 必须在期限内有界返回 ``None``（不是永远不返回）；
2. 卡死时会话探针采样同样有界返回"没有会话事实"（门按放行降级，不误伤）；
3. COM 恢复后下一次采样必须自己好起来（换一条读线程），不需要重启应用；
4. 用户重试（``retry_reads``）在有预算时立刻换读线程；
5. 反复卡死**不许无限堆线程**（有硬上限，超了就降级）；
6. 收口路径**不许 join 卡死的线程**（``reset_session_probe`` 必须立刻返回）；
7. **短暂超时**（调用慢过期限、随后自己回来）退役的空闲读线程必须被叫醒退出，
   预算随之释放：反复"超时 → 恢复"不许累积线程、不许把预算漏光（Astra P2）；
8. 反例的另一半：**真卡死**（调用永不返回）的退役线程仍占预算——修复不许把
   预算账本整体放行，那边就是无限堆线程。

全部用例都不联网、不碰真 COM：只替换 ``now_playing._import_winrt``。
死锁用 :class:`_DeadlockGate` 控制，夹具在 teardown 一定放行——卡住的线程必须
有机会收尾，否则后面的用例会互相污染。
"""

from __future__ import annotations

import sys
import threading
import time

import pytest

from pet.music import now_playing

MUSIC = 1
PLAYING = 4

# 测试用的读取期限：产品默认 2s 会让六条用例串起来等十几秒。
FAST_READ = 0.05
# 断言预算：CI 慢 runner 是本地数倍慢，一律宽预算 + 事件同步，不赌固定 sleep。
WIDE = 5.0


# ------------------------------------------------------------------ 可控死锁


class _DeadlockGate:
    """可控的同步 COM 死锁：``release`` 未置位时每次读取都卡在调用里。

    ``release.wait`` 带上限（不是无限等）：即便某个用例忘了放行，卡住的线程也
    只挂一小会儿——测试进程里不允许出现"永远醒不来的线程"。
    """

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self.hits = 0

    def block(self) -> None:
        with self._lock:
            self.hits += 1
        self.entered.set()
        self.release.wait(timeout=30.0)


class _SlowRecoverGate:
    """可控的**慢但会回来**的同步 COM：被 arm 的那一次调用睡 ``delay`` 后正常返回。

    与 :class:`_DeadlockGate` 的差别正是 Astra P2 的场景：调用没卡死，只是慢过了
    读取期限。超时那一刻线程还在调用里，但很快就会**自己回来**、回到等活状态——
    这时退役如果不投退出哨兵，那条空闲线程就永远留着（``queue.get()`` 里没人叫醒
    它），被预算当成"还卡着"。
    """

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.returned = threading.Event()
        self._lock = threading.Lock()
        self._slow = 0

    def arm(self) -> None:
        """让**下一次** COM 调用慢过期限（一次一拍，别让恢复那一拍也慢）。"""
        with self._lock:
            self._slow += 1
        self.returned.clear()

    def block(self) -> None:
        with self._lock:
            slow = self._slow > 0
            if slow:
                self._slow -= 1
        if not slow:
            return
        time.sleep(self.delay)
        self.returned.set()


class _Sec:
    def __init__(self, value):
        self._value = value

    def total_seconds(self):
        return self._value


class _Info:
    def __init__(self, status, media_type):
        self.playback_status = status
        self.playback_type = media_type


class _Props:
    def __init__(self):
        self.title = "夜曲"
        self.artist = "周杰伦"
        self.album_title = ""
        self.playback_type = MUSIC


def _install_deadlock(monkeypatch, gate: _DeadlockGate) -> None:
    """假 WinRT：``session.get_playback_info()``（同步 COM）在门关着时永久卡住。

    刻意选**同步**那一处：``async`` 的 ``try_get_media_properties_async`` 卡住时
    ``wait_for`` 还能取消（既有用例已覆盖），而同步调用根本回不到事件循环——
    这正是本文件要钉的那一类。
    """

    class _Session:
        source_app_user_model_id = "cloudmusic.exe"

        def get_playback_info(self):
            gate.block()
            return _Info(PLAYING, MUSIC)

        def get_timeline_properties(self):
            return type(
                "T", (),
                {"position": _Sec(1.0), "end_time": _Sec(200.0),
                 "last_updated_time": None},
            )()

        async def try_get_media_properties_async(self):
            return _Props()

    class _Manager:
        def get_sessions(self):
            return [_Session()]

    class Cls:
        @staticmethod
        async def request_async():
            return _Manager()

    monkeypatch.setattr(now_playing, "_import_winrt", lambda: Cls)


@pytest.fixture
def gate(monkeypatch):
    """装一条可控死锁的 COM 边界；teardown 一定放行（卡住的线程要能收尾）。"""
    current = _DeadlockGate()
    _install_deadlock(monkeypatch, current)
    yield current
    current.release.set()


@pytest.fixture(autouse=True)
def _fast_deadline(monkeypatch):
    """把两条采样期限调到毫秒级，并保证每轮从干净的模块状态开始。

    ``raising=False``：修复前这两个期限不存在（读取根本没有期限），红阶段要能
    跑出**真正的红**（永久阻塞），而不是在夹具里抛 AttributeError。

    ``reset_session_probe`` 同时复位读线程登记（见该函数的说明），所以上一轮卡死
    留下的"预算占用"不会带进这一轮。卡住的线程本身收不回来——它会在自己的门
    放行后退出，线程数断言因此按**本轮新增**计数，不去数历史遗留。
    """
    monkeypatch.setattr(now_playing, "SMTC_READ_TIMEOUT_SECONDS", FAST_READ, raising=False)
    monkeypatch.setattr(
        now_playing, "SESSION_PROBE_TIMEOUT_SECONDS", FAST_READ, raising=False
    )
    now_playing.reset_session_probe()
    yield
    now_playing.reset_session_probe()


# ------------------------------------------------------------------- 小工具


def _read_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "smtc-read"]


def _waiting_for_work(thread: threading.Thread) -> bool:
    """这条读线程是否正停在 ``queue.get()`` 里等活。

    用来把"降级之后那次调用其实已经自己回来了"变成可断言的前提（反例的根基）：
    线程还在 COM 调用里 → 帧里有 fake 的 ``block``；已经回来了 → 帧落在 ``queue.py``
    的 ``get`` 上。不赌固定 sleep，也不去 join 它。
    """
    frame = sys._current_frames().get(thread.ident)
    while frame is not None:
        code = frame.f_code
        if code.co_name == "get" and code.co_filename.replace("\\", "/").endswith(
            "/queue.py"
        ):
            return True
        frame = frame.f_back
    return False


def _wait_until(predicate, *, timeout=WIDE, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


async def _never_awaited():
    """替身协程：被投进一条已经退役的读线程（只用来检查它有没有被关掉）。"""
    return "never"


def _call_off_thread(func, *, budget=WIDE):
    """在旁路线程里调用：修复前它会永久卡住，用例必须能快速断言而不是挂住套件。"""
    result: list = []
    thread = threading.Thread(
        target=lambda: result.append(func()), name="deadlock-caller", daemon=True,
    )
    thread.start()
    thread.join(timeout=budget)
    return thread, result


# ------------------------------------------------------ 契约 1：读取必须有界


@pytest.mark.skipif(sys.platform != "win32", reason="SMTC COM 卡死语义仅 Windows")
def test_get_now_playing_returns_when_a_sync_com_call_hangs(gate):
    """同步 COM 卡死时 ``get_now_playing()`` 必须有界返回 ``None``。

    修复前：``_run_sync()`` 直接 ``run_until_complete``，卡在 ``get_playback_info()``
    里就再也不回来（``asyncio.wait_for`` 连一次机会都没有）。
    """
    thread, result = _call_off_thread(now_playing.get_now_playing)

    assert gate.entered.is_set(), "前提：真的进了同步 COM 调用"
    assert not thread.is_alive(), "同步 COM 卡死把调用方永久钉住了"
    assert result == [None], "卡死必须降级成「无数据」"


def test_session_probe_sample_is_bounded_under_a_sync_com_deadlock(gate):
    """会话探针采样同样有界，且按"没有会话事实"降级（门据此放行、不误伤）。"""
    thread, result = _call_off_thread(now_playing.refresh_session_probe_once)

    assert gate.entered.is_set(), "前提：真的进了同步 COM 调用"
    assert not thread.is_alive(), "探针采样被同步 COM 卡死钉住了"
    assert result == [now_playing._NO_SESSION_FACTS], (
        "降级口径必须是「没有会话事实」（放行），而不是抛出去或永远不返回"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="SMTC COM 卡死语义仅 Windows")
def test_sampling_thread_keeps_ticking_and_lyrics_recover_after_the_deadlock(
    qapp, gate, monkeypatch
):
    """整条歌词链：卡死期间忙门必须有界复位，COM 恢复后歌词自己接上。

    修复前：采样线程永久卡在 COM 里，``_sampling`` 一直是 True，
    ``_on_tick`` 每拍都在第一道闸门返回——歌词再也不更新。
    """
    from pet.music.lyric_controller import MusicLyricController

    win = _song_window()
    ctrl = MusicLyricController(win)
    fetched: list = []
    monkeypatch.setattr(ctrl, "_fetch_worker", lambda *a, **k: fetched.append(a))
    try:
        ctrl.sync_enabled(True)
        assert gate.entered.wait(WIDE), "前提：采样真的进了 COM 调用"
        assert _pump_until(lambda: ctrl._sampling is False), (
            "卡死把忙门永久钉在 True：之后每一拍都不会再派发采样"
        )

        gate.release.set()          # COM 恢复（播放器重启 / 会话被回收）
        ctrl._on_tick()
        assert _pump_until(lambda: fetched), "COM 恢复后歌词链路没有自己接上"
    finally:
        ctrl.shutdown()


# ------------------------------------------------ 契约 3/4：恢复与用户重试


@pytest.mark.skipif(sys.platform != "win32", reason="SMTC COM 卡死语义仅 Windows")
def test_next_sample_replaces_a_deadlocked_reader(gate):
    """卡死那一拍降级之后，下一拍必须换一条读线程——不需要用户动手。"""
    assert _call_off_thread(now_playing.get_now_playing)[1] == [None]

    gate.release.set()               # COM 已恢复
    playback = now_playing.get_now_playing()

    assert playback is not None, "换了读线程就该能读到东西"
    assert playback.track.title == "夜曲"


@pytest.mark.skipif(sys.platform != "win32", reason="SMTC COM 卡死语义仅 Windows")
def test_retry_reads_swaps_the_reader_on_demand(gate):
    """用户重试（重开歌词 / 重新进入音乐模式）时立刻换读线程。"""
    assert _call_off_thread(now_playing.get_now_playing)[1] == [None]

    assert now_playing.retry_reads("测试") is True, "有预算时必须换成新读线程"

    gate.release.set()
    assert now_playing.get_now_playing() is not None


# --------------------------------------------------- 契约 5：线程数有硬上限


def test_repeated_deadlocks_never_pile_up_read_threads(gate):
    """反复卡死 + 反复重试：读线程数不超过上限（超了按降级处理，不再新建）。

    按**本轮新增**计数：历史遗留的卡死线程收不回来（COM 调用不可中断），
    它们不是本用例的被测对象。
    """
    before = set(_read_threads())
    for _ in range(6):
        _call_off_thread(now_playing.get_now_playing)
        now_playing.retry_reads("测试")
        _wait_until(lambda: False, timeout=0.02)   # 让旁路线程推进，不死等

    created = [t for t in _read_threads() if t not in before]
    assert len(created) <= now_playing.SMTC_READ_STUCK_LIMIT + 1, (
        f"读线程堆积：{[t.name for t in created]}"
    )


# ------------------------------------- 契约 7/8：超时降级的预算账本（Astra P2）


@pytest.mark.skipif(sys.platform != "win32", reason="SMTC COM 卡死语义仅 Windows")
def test_recovering_timeouts_do_not_leak_the_reader_budget(monkeypatch):
    """短暂超时（调用慢过期限、随后自己回来）退役的**空闲**读线程必须被叫醒退出。

    反例（Astra P2）：``_acquire_reader`` 退役卡死读线程时只置 ``retired``、不投
    退出哨兵。当那次读取其实已经自己回来了（COM 恢复，只是慢过 2s 期限），线程正
    停在 ``queue.get()`` 等活——没人叫醒它，它就永远活着，被 ``_spawn_reader_locked``
    当成"还卡着"数进预算。两次之后预算用尽：``get_now_playing()`` 永远降级成
    「无数据」（歌词再也不显示、唱歌门读到过期事实），``retry_reads`` 也只会返回
    ``False``——用户重开歌词救不回来，只能重启应用。

    三轮"超时 → 恢复"必须每一轮都能读回来，且退役线程不许累积（预算看得见地释放）。
    """
    slow = _SlowRecoverGate(delay=FAST_READ * 4)
    _install_deadlock(monkeypatch, slow)   # 边界形状不变，只是那次调用会自己回来

    assert now_playing.get_now_playing() is not None, "前提：先有一次正常读取建起读线程"
    before = set(_read_threads())
    for cycle in range(3):
        reader = now_playing._reader
        assert reader is not None and reader.alive(), (
            f"第 {cycle + 1} 轮前提：有一条在跑的读线程"
        )
        slow.arm()
        assert now_playing.get_now_playing() is None, (
            f"第 {cycle + 1} 轮前提：这一拍真的慢过了期限（降级成「无数据」）"
        )
        assert slow.returned.wait(WIDE), f"第 {cycle + 1} 轮前提：那次慢调用自己回来了"
        assert _wait_until(lambda: _waiting_for_work(reader._thread)), (
            f"第 {cycle + 1} 轮前提：读线程已回到等活状态（不是真卡死）"
        )

        playback = now_playing.get_now_playing()
        assert playback is not None, (
            f"第 {cycle + 1} 轮：COM 已恢复却降级成「无数据」——"
            "退役的空闲读线程没收到退出哨兵，占住了预算"
        )
        assert playback.track.title == "夜曲"

    assert now_playing.retry_reads("测试") is True, (
        "预算若真的释放了，用户重试必须还能换到读线程"
    )
    alive_stuck = [r for r in now_playing._stuck_readers if r.alive()]
    assert _wait_until(
        lambda: not [r for r in now_playing._stuck_readers if r.alive()]
    ), f"退役的空闲读线程没有退出：{alive_stuck}"
    assert _wait_until(
        lambda: len(
            [t for t in _read_threads() if t not in before and t.is_alive()]
        ) <= 1
    ), (
        "反复超时恢复累积了读线程："
        f"{[t.name for t in _read_threads() if t not in before]}"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="SMTC COM 卡死语义仅 Windows")
def test_a_genuine_hang_still_holds_the_budget(gate):
    """反例的另一半：真卡死（调用永不返回）的退役线程必须继续占预算。

    修复只该放过"已经自己回来了"的线程。卡在 COM 里那条退役之后也收不回来，
    若顺手把预算账本整体放行，就成了"永远可以再建一条"——无限堆线程。这里钉住
    上限仍然生效：创建数正好用满预算，之后读取照常降级、``retry_reads`` 返回
    ``False``，而且全程不许 join（每一次调用都必须在期限附近返回）。
    """
    before = set(_read_threads())
    budget = now_playing.SMTC_READ_STUCK_LIMIT

    outcomes: list[bool] = []
    latencies: list[float] = []
    for _ in range(budget + 2):
        started = time.monotonic()
        assert now_playing.get_now_playing() is None, "卡死这一拍必须降级成「无数据」"
        latencies.append(time.monotonic() - started)
        started = time.monotonic()
        outcomes.append(now_playing.retry_reads("测试"))
        latencies.append(time.monotonic() - started)

    assert max(latencies) < 1.0, f"读取/重试在等卡死的线程（{latencies}）"
    assert outcomes[0] is True, f"第一次重试还有预算，必须换新读线程：{outcomes}"
    assert not any(outcomes[1:]), f"预算用尽（{budget} 条卡死）后不许再建线程：{outcomes}"
    created = [t for t in _read_threads() if t not in before]
    assert len(created) == budget, (
        f"真卡死总共只许用满 {budget} 条读线程，实际 {len(created)} 条："
        f"{[t.name for t in created]}"
    )


def test_a_retired_reader_never_takes_a_job_nobody_will_run():
    """反例的边界：退役之后才投进来的活没人跑，必须当场按降级收尾。

    "投退出哨兵"让空闲线程立刻退出，于是并发读取（歌词采样线程 + 会话探针线程）
    里可能有一条在退役之后才 ``submit``：活留在没人消费的队列里，调用方要白等
    一整个期限，协程还成了"never awaited"。降级口径不变，但不许白等、不许漏协程。
    """
    reader = now_playing._Reader()
    try:
        reader.close()
        assert _wait_until(lambda: not reader.alive()), (
            "退役的空闲读线程必须收到哨兵立刻退出"
        )
        coro = _never_awaited()
        job = reader.submit(coro)

        assert job.done.is_set(), "退役后投的活必须当场收尾，不能等满一个读取期限"
        assert job.failed is True, "这一次读取没有真的跑过 → 口径是「降级」"
        assert coro.cr_frame is None, "退役后投的协程必须被关掉（否则 never-awaited 告警）"
    finally:
        reader.close()


# ------------------------------------- 契约 6：收口路径不许 join 卡死线程


def test_reset_session_probe_does_not_join_a_deadlocked_reader(gate):
    """``reset_session_probe`` 不许等卡死的线程：它必须立刻返回。

    修复前：探针线程自己卡在 ``get_playback_info()`` 里，收口时的
    ``join(timeout=1.0)`` 每次都要等满一秒，而且线程仍旧留着。
    """
    assert _call_off_thread(now_playing.get_now_playing)[1] == [None]
    assert now_playing.song_session_accepted(False) is None, "首拍无数据 → 放行"
    # 让探针线程真的进过一次采样（它会走同一条有界读取）。
    _wait_until(lambda: gate.hits >= 2, timeout=WIDE)

    started = time.monotonic()
    now_playing.reset_session_probe()
    elapsed = time.monotonic() - started

    assert elapsed < 0.5, f"收口在等一条卡死的线程（{elapsed:.2f}s）"


# ------------------------------------------------------------------- 替身


def _song_window():
    """最小窗口替身：只提供 MusicLyricController 会用的 seam。

    控制器构造时把窗口当 parent，所以它必须是真 QObject。
    """
    from PySide6.QtCore import QObject

    class _SongWindow(QObject):
        _alert_current = None
        _sticky_bubble_active = False
        _speech_bubble = None

        def __init__(self):
            super().__init__()
            self.cfg: dict = {}
            self.shown: list[tuple[str, str]] = []

        def show_bubble(self, text, duration_ms=3200, subtitle=None, **kw):
            self.shown.append((subtitle or "", text))

        def hold_bubble(self, seconds=0.0):
            pass

        def isVisible(self):
            return True

    return _SongWindow()


def _pump_until(predicate, *, timeout=WIDE) -> bool:
    """宽预算轮询 + 事件泵：采样线程到主线程的 ``_playback_ready`` 是队列投递。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])
