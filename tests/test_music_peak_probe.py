# -*- coding: utf-8 -*-
"""音频峰值探针的**线程与生命周期契约**测试。

为什么单独一个文件：唱歌动画门（``music_detect.is_music_playing``）跑在 Qt
主线程（音乐唱歌定时器槽），而读系统峰值是一次 pycaw COM 调用——实测设备
繁忙时单次能阻塞到 250ms，把那一帧拖长（issue #339：tick p99 从 31ms 跳到
250ms，窗口隐藏时同样复现）。这条约束靠"实现看起来是这样"守不住：把
``peak_value`` 换回同步调 ``GetPeakValue``，原来的行为用例**全部照绿**
（本文件就是为堵这个盲区补的，与 ``test_now_playing_session_probe.py`` 同构）。

四个契约（每条都做过消融验证，见 `docs/PR-REPORT-PEAK-PROBE-2026-10-23.md`）：

1. COM 调用发生在探针线程，**调用线程自己一次 COM 都不调**；
2. 缓存新鲜时，门读峰值是**纯缓存读**，零 COM 调用；
3. 停止消费后，探针按空闲期限**自行退出**（不留常驻轮询）；
4. 采样异常 / meter 不可用不能把探针钉死：按"没有声音"处理并继续存活，
   最终仍能按空闲期限退出。

全部用例不碰真实音频设备：只替换 ``_get_meter`` 这个 OS 边界，产品代码
（缓存、线程、判定）全走真路径。
"""
from __future__ import annotations

import sys

import gc
import math
import threading
import time
import weakref

import pytest

from pet.music import detect as music_detect
from pet.music import recognize as music_recognize

# 测试用节奏：把模块常量调到毫秒级，避免用真实 1s/8s 期限拖慢套件。
# 探针循环每次都按名字读这些常量，所以 patch 立即生效。
FAST_INTERVAL = 0.02
FAST_IDLE = 0.2
FAST_STALE = 0.06

# 模块**未被 patch 时**的真实默认值：在 import 期抓一份（见常量契约用例——
# 行为用例靠 monkeypatch 调快期限，所以默认值本身得单独钉）。
DEFAULT_PROBE_CONSTANTS = (
    music_detect.PEAK_PROBE_INTERVAL_SECONDS,
    music_detect.PEAK_PROBE_IDLE_EXIT_SECONDS,
    music_detect.PEAK_VERDICT_STALE_SECONDS,
    music_detect.PEAK_METER_RETRY_SECONDS,
)


@pytest.fixture(autouse=True)
def _fast_probe(monkeypatch):
    """Windows 分支 + 毫秒级期限 + 每个用例前后清掉探针（防跨用例串味）。"""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(music_detect, "PEAK_PROBE_INTERVAL_SECONDS", FAST_INTERVAL)
    monkeypatch.setattr(music_detect, "PEAK_PROBE_IDLE_EXIT_SECONDS", FAST_IDLE)
    monkeypatch.setattr(music_detect, "PEAK_VERDICT_STALE_SECONDS", FAST_STALE)
    music_detect.reset_peak_probe()
    yield
    music_detect.reset_peak_probe()


def _install(monkeypatch, *, meter_value=0.5, records=None):
    """装一个假 meter，记录「哪个线程读了峰值」。

    ``meter_value=None`` 模拟"meter 建不出来"（无 pycaw / 无音频设备）。
    """
    records = [] if records is None else records

    class _Meter:
        def GetPeakValue(self) -> float:
            return meter_value

    def _get_meter():
        records.append(threading.current_thread().name)
        return None if meter_value is None else _Meter()

    monkeypatch.setattr(music_detect, "_get_meter", _get_meter)
    return records


def _stub_session_evidence(monkeypatch, state: str):
    """把会话证据钉成给定档位（判定层的取数缝，不是判定本身）。

    修复前这里桩的是 ``session_vetoed``（"会不会被否决"的布尔读法）；判定层统一后
    会话证据是**四档 + 原因**，桩点随之移动到 ``session_evidence``。断言一字未改：
    本文件钉的是峰值探针的线程与生命周期契约，不是会话规则。
    """
    monkeypatch.setattr(
        music_detect,
        "session_evidence",
        lambda allow_browser=None: (state, "测试替身：会话证据已钉死。"),
    )


def _wait_until(predicate, *, timeout=5.0, interval=0.01):
    """宽预算轮询（事件同步，不赌固定 sleep）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _probe_alive() -> bool:
    thread = music_detect._peak_thread
    return thread is not None and thread.is_alive()


def test_probe_constants_are_finite_and_ordered():
    """常量契约：期限都必须是有限值，且关系合理。

    为什么单独钉：行为用例靠 monkeypatch 把期限调快（否则套件要等真实的
    1s/8s），所以"默认值被改成 ``math.inf``"这种退化**不会**被行为用例发现——
    而它正好等价于"探针永不退出"。这里直接对常量本身取断言，堵掉这个盲区。
    """
    interval, idle, stale, retry = DEFAULT_PROBE_CONSTANTS

    for name, value in (
        ("采样间隔", interval), ("空闲退出", idle), ("缓存过期", stale), ("meter 重试", retry)
    ):
        assert math.isfinite(value), f"{name} 必须是有限值（inf = 永不退出）"
        assert value > 0, f"{name} 必须为正"
    assert interval < idle, "采样间隔必须小于空闲退出期限，否则探针永远来不及退出"
    assert stale >= interval, "缓存有效期不该短于一次采样间隔"


def test_com_call_happens_on_probe_thread_not_the_caller(monkeypatch):
    """契约 1：门被问时，COM 调用发生在探针线程，调用线程一次都不调。

    消融可判别：把 ``peak_value`` 换回"当场同步读 GetPeakValue"，调用线程名
    就会出现在记录里，本用例立即红——这正是主线程阻塞窗口那条红线的守门人。
    首拍没有采样结果、也没有会话事实（冷启动），门必须按"没有声音"处理
    （宁可晚一拍唱，也不在主线程读）。

    「峰值读不到、但会话明确说在播」是另一条判定行（读不到 ≠ 没在放），
    单独由 ``test_unavailable_peak_falls_back_to_session`` 钉住；本用例刻意
    用"什么都没读到"的冷启动姿势，不把两件事混成一个断言。
    """
    records = _install(monkeypatch)
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_UNKNOWN)
    caller = threading.current_thread().name

    assert music_detect.is_music_playing() is False, "首拍无数据 → 按没有声音处理"
    assert _wait_until(lambda: records), "探针应在一个宽预算内完成首次采样"
    assert caller not in records, f"调用线程自己读了峰值：{records}"
    assert set(records) == {"audio-peak-probe"}, records


def test_fresh_cache_read_never_touches_the_com(monkeypatch):
    """契约 2：缓存新鲜时门读峰值是纯缓存读，零 COM 调用。"""
    records = _install(monkeypatch)
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_PLAYING)
    music_detect.refresh_peak_once()
    records.clear()

    for _ in range(20):
        assert music_detect.is_music_playing() is True

    assert records == [], "缓存新鲜时不许再读 COM"


def test_probe_exits_after_idle_deadline(monkeypatch):
    """契约 3：停止消费后探针按空闲期限自行退出（不留常驻轮询）。

    消融可判别：把 ``PEAK_PROBE_IDLE_EXIT_SECONDS`` 改成 ``math.inf``（或删掉
    退出分支），线程会一直活着，本用例红。
    """
    _install(monkeypatch)

    for _ in range(5):
        music_detect.peak_value()
        time.sleep(FAST_INTERVAL)
    assert _probe_alive(), "消费期间探针应在跑"

    assert _wait_until(lambda: not _probe_alive(), timeout=5.0), "空闲后探针应自行退出"

    with music_detect._peak_lock:
        assert music_detect._peak_value is None, "退出时缓存要清空（下次重新采）"


def test_probe_survives_sampling_errors_and_still_exits(monkeypatch):
    """契约 4：采样异常不能让探针死掉，也不能挡住空闲退出。

    meter 建不出来时按"没有声音"处理（不写缓存），线程继续服务；停止消费后
    照常退出。消融可判别：让异常打死线程，本用例红。
    """
    records = _install(monkeypatch, meter_value=None)

    for _ in range(5):
        music_detect.peak_value()
        time.sleep(FAST_INTERVAL)

    assert _wait_until(lambda: len(records) >= 2), "异常后探针必须继续采（不是一次就死）"
    assert _probe_alive(), "采样异常不许把探针线程打死"
    assert music_detect.is_music_playing() is False, "没有峰值 → 不唱"

    assert _wait_until(lambda: not _probe_alive(), timeout=5.0), "空闲后仍应退出"


def test_probe_restarts_after_exit(monkeypatch):
    """退出不是"永久停摆"：再有人问就重新拉起（功能反复开关的路径）。"""
    _install(monkeypatch)

    music_detect.peak_value()
    assert _wait_until(lambda: not _probe_alive(), timeout=5.0)

    music_detect.peak_value()
    assert _wait_until(_probe_alive), "再次被问时必须重新拉起探针"


def test_stale_cache_is_treated_as_no_sound(monkeypatch):
    """缓存过期后**旧读数**不许冒充"现在有声音"。

    这里把 ``_ensure_peak_probe`` 换成 no-op 模拟"探针停摆、没人补数"：否则
    过期时门会拉起探针，而探针启动即采一拍，用例自己就会和它抢时序。

    会话证据用冷启动姿势（没有事实）：这一行的判决是"不在播"，所以断言仍是
    ``False``——本用例钉的是"不许拿旧值唱"。"峰值读不到但会话明确说在播"走的是
    另一行（读不到 ≠ 没在放），由 ``test_unavailable_peak_falls_back_to_session`` 覆盖。
    """
    _install(monkeypatch)
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_UNKNOWN)
    monkeypatch.setattr(music_detect, "_ensure_peak_probe", lambda: None)
    music_detect.refresh_peak_once()
    with music_detect._peak_lock:
        music_detect._peak_at = time.monotonic() - FAST_STALE * 2

    assert music_detect.peak_value() is None
    assert music_detect.is_music_playing() is False


def test_unavailable_peak_falls_back_to_session(monkeypatch):
    """峰值读数不可用 + 会话说在播 → **按会话判在播**（读不到 ≠ 没在放）。

    为什么必须有这一条：修复前"没有声音"与"读不到"不可区分，两次降级都折叠成
    ``False``，于是换掉默认输出设备后峰值恒 0、桌宠**静默**再也不唱（没有日志）。
    判定表把它写成"交回会话状态"，这条用例守的就是那一行。
    """
    _install(monkeypatch)  # meter 还没产出读数
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_PLAYING)
    monkeypatch.setattr(music_detect, "_ensure_peak_probe", lambda: None)

    decision = music_detect.decide()
    assert decision.audio == music_recognize.AUDIO_UNAVAILABLE
    assert decision.playing is True, decision.reasons
    assert music_detect.is_music_playing() is True


def test_silent_system_is_not_music(monkeypatch):
    """峰值在阈值以下（数字静音）不算音乐。"""
    _install(monkeypatch, meter_value=0.0)
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_PLAYING)
    music_detect.refresh_peak_once()

    assert music_detect.is_music_playing() is False


def test_session_veto_still_beats_peak(monkeypatch):
    """否决叠加：峰值再高，当前会话被否决（视频/浏览器）也不唱。"""
    _install(monkeypatch)
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_VETOED)
    music_detect.refresh_peak_once()

    assert music_detect.is_music_playing() is False


def test_non_windows_short_circuits_without_starting_probe(monkeypatch):
    """非 Windows：恒 false，且不拉起探针线程（不留无意义的常驻线程）。"""
    monkeypatch.setattr(sys, "platform", "linux")

    assert music_detect.peak_value() is None
    assert music_detect.is_music_playing() is False
    assert music_detect._peak_thread is None

# ------------------------------------------- COM 对象生命周期（本地合流复审补的）
#
# 探针线程会「空闲退出 → 再被问时重启」，而 `_get_meter()` 的缓存是整个探针里
# 唯一跨线程存活的状态。COM 接口的合法寿命止于创建它的 apartment 的
# `CoUninitialize()`：apartment 拆掉之后再用同一个指针调 `GetPeakValue()` 是
# 未定义行为。本机实测**不崩、返回 0.0**，而 0.0 与「静音」不可区分——正好是最
# 坏的静默失效形态：既不唱、也不报错、日志里什么都没有。
#
# 这些用例替换 `_create_meter`（真正创建 COM 对象那一步），而**不桩
# `_get_meter`**：缓存、失败节流、线程收尾全走真代码，否则要测的生命周期整段被
# 绕开——这正是这批缺陷此前没有任何用例发现的原因。


class _FakeMeter:
    """假 COM 峰值接口：跨线程使用即视为违反 apartment 契约（会抛）。"""

    def __init__(self, value: float = 0.5) -> None:
        self.value = float(value)
        self.owner = threading.current_thread().name
        self.owner_ident = threading.get_ident()
        self.reads = 0
        self.cross_thread_uses = 0

    def GetPeakValue(self) -> float:
        self.reads += 1
        if threading.get_ident() != self.owner_ident:
            self.cross_thread_uses += 1
            raise RuntimeError(
                "跨 apartment 使用已销毁的 COM 接口："
                f"{self.owner} -> {threading.current_thread().name}"
            )
        return self.value


def _install_fake_com(monkeypatch, *, value=0.5, fail_times=0):
    """把 COM 创建换成可回收的假对象；返回（弱引用表, 统计）。"""
    refs = []
    stats = {"made": 0, "failed": 0, "owners": [], "fail_left": fail_times}

    def _create():
        if stats["fail_left"] > 0:
            stats["fail_left"] -= 1
            stats["failed"] += 1
            raise OSError("没有默认音频设备")
        meter = _FakeMeter(value)
        refs.append(weakref.ref(meter))
        stats["made"] += 1
        stats["owners"].append(threading.current_thread().name)
        return meter

    monkeypatch.setattr(music_detect, "_create_meter", _create)
    return refs, stats


def test_probe_exit_releases_the_com_meter(monkeypatch):
    """线程退出必须在 `CoUninitialize()` 之前丢掉 COM 接口。

    apartment 由线程持有，线程收尾时接口就已失效；留在模块全局上就是悬空指针。
    修前：`_meter` 一直活着（弱引用不死），重启后的线程直接复用它。
    """
    refs, stats = _install_fake_com(monkeypatch)

    music_detect.peak_value()
    assert _wait_until(lambda: stats["made"] == 1), "探针应采到第一拍"
    assert _wait_until(lambda: not _probe_alive(), timeout=5.0), "空闲后探针应退出"

    assert music_detect._meter is None, "线程退出后必须丢掉 COM 接口（apartment 已销毁）"
    gc.collect()
    assert refs and refs[0]() is None, "旧接口必须真的被释放（没有残留强引用）"


def test_probe_restart_recreates_the_com_meter(monkeypatch):
    """重启后的探针要在自己的 apartment 里重建接口，而不是复用旧的。"""
    refs, stats = _install_fake_com(monkeypatch)
    _stub_session_evidence(monkeypatch, music_recognize.SESSION_PLAYING)

    music_detect.peak_value()
    assert _wait_until(lambda: stats["made"] == 1)
    assert _wait_until(lambda: not _probe_alive(), timeout=5.0)
    assert refs[0]() is None, "先确认旧接口已随上一轮线程释放"

    music_detect.peak_value()
    assert _wait_until(lambda: stats["made"] == 2), "重启后必须重建 COM 接口"

    new = refs[1]()
    assert new is not None and music_detect._meter is new
    assert new.owner == "audio-peak-probe", new.owner
    assert stats["owners"] == ["audio-peak-probe", "audio-peak-probe"], stats["owners"]
    # 新接口真的读得到峰值：门要能开（跨 apartment 守卫没被踩到）
    assert _wait_until(lambda: music_detect.is_music_playing() is True)
    assert new.cross_thread_uses == 0


def test_reset_peak_probe_releases_the_com_meter(monkeypatch):
    """`reset_peak_probe()` 是热重置/测试清理路径，同样要丢接口。"""
    refs, _stats = _install_fake_com(monkeypatch)

    assert music_detect.refresh_peak_once() == 0.5
    assert music_detect._meter is not None

    music_detect.reset_peak_probe()

    assert music_detect._meter is None
    gc.collect()
    assert refs[0]() is None, "reset 之后旧接口必须被释放"


def test_meter_failure_throttle_does_not_leak_into_the_next_apartment(monkeypatch):
    """失败节流属于「这一次创建」，换 apartment 必须一起清掉。

    否则一次创建失败会让重启后的探针在 `PEAK_METER_RETRY_SECONDS`（10s）里再也
    不试，用户侧就是「关掉再打开唱歌就再也不唱」，且没有任何日志。
    """
    _refs, stats = _install_fake_com(monkeypatch, fail_times=1)

    assert music_detect.refresh_peak_once() is None
    assert stats["failed"] == 1 and music_detect._meter is None
    assert music_detect._meter_failed_at > 0.0

    music_detect.reset_peak_probe()

    assert music_detect._meter_failed_at == 0.0, "reset 必须清掉失败节流时间戳"
    assert music_detect.refresh_peak_once() == 0.5, "清掉节流后必须能立刻重建"


def test_ensure_peak_probe_starts_exactly_one_thread_under_concurrency(monkeypatch):
    """`_ensure_peak_probe()` 的「登记 + start」必须在同一个临界区里。

    把 `Thread.start` 包一层（先停 50ms 再真启动）把「已登记、还没起来」的窗口
    撑开成必现：start 在锁外时，第二个调用方看到 `is_alive()` 为假就会再拉一条
    探针——两条线程、两个 apartment、一个模块级 `_meter`。start 在锁内时，第二个
    调用方会先被锁挡住，拿到锁时线程已经活着。
    """
    real_start = threading.Thread.start
    started = []

    def slow_start(self):
        if self.name == "audio-peak-probe":
            time.sleep(0.05)
            started.append(self)
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", slow_start)

    barrier = threading.Barrier(4)

    def ask():
        barrier.wait()
        music_detect.peak_value()

    askers = [threading.Thread(target=ask, name=f"asker-{i}") for i in range(4)]
    for thread in askers:
        thread.start()
    for thread in askers:
        thread.join(timeout=5.0)

    assert len(started) == 1, f"只许拉起一条探针，实际 {len(started)} 条"
    assert _wait_until(lambda: not _probe_alive(), timeout=5.0)


def test_refresh_peak_once_refuses_foreign_thread_while_probe_runs(monkeypatch):
    """探针在跑时，同步采一拍只允许探针线程自己调。

    主线程直接调会把 COM 拉回 UI 线程，并与探针线程的接口跨 apartment 共用
    （#339 那条红线的反面）。没有探针在跑时仍然允许——既有用例靠它确定性地喂
    一拍，不能为此额外起线程。
    """
    _install_fake_com(monkeypatch)
    assert music_detect.refresh_peak_once() == 0.5, "没有探针在跑 → 允许"

    music_detect.reset_peak_probe()  # 清掉缓存，否则下一拍只读缓存、不起探针
    assert music_detect.peak_value() is None, "无缓存 → 这一拍要拉起探针"
    assert _wait_until(_probe_alive), "探针应已拉起"

    with pytest.raises(RuntimeError):
        music_detect.refresh_peak_once()
