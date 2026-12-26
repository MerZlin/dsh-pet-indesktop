# -*- coding: utf-8 -*-
"""后台音乐/音频播放检测（Windows）。

通过 pycaw 读取默认音频输出设备的瞬时峰值电平：系统正在输出声音（音乐、
视频、游戏等）峰值就会高于静音阈值。峰值只能说明"有声音在出"，所以还叠加
一道**否决**：当前 SMTC 会话被明确判定为视频（``playback_type=VIDEO``），或
（设置里关掉"浏览器媒体会话参与歌词"时）来自已知浏览器，就不触发唱歌动画。

为什么要按来源否决而不是只看类型：浏览器把网页里的**视频**也上报成
``MUSIC(1)``（2026-10 实测 Edge / Chromium 播放 B 站视频，类型恒为 1，且
artist/album/subtitle 全空，SMTC 里没有任何字段能把它与网页音乐分开）。

没有 SMTC 会话时维持旧行为（只看峰值）：游戏这类不上报会话的声音照常触发。
判定结果由 ``now_playing`` 的常驻探针在非主线程产出，本模块只读缓存——主线程
同步查 SMTC 实测会永久阻塞窗口（见 ``music_lyric_controller`` 采样线程说明）。

**判定只有一份实现**：本模块是"取证 + 适配层"，最终结论来自
``pet/music/recognize.py`` 的 ``decide()``（纯函数、判定表）。唱歌动画
（``is_music_playing``）与歌词气泡（``lyric_controller``）读的是同一次判定的
同一个字段体系——修复前两边各判一次，系统静音时"歌词照滚、桌宠不唱"就是这么来的。
"读不到"因此必须与人话原因一起上报（见 :func:`_peak_reading`）：修复前它也
静默成"没有声音"。

**峰值本身也走同一条后台探针**（2026-10，issue #339）：``GetPeakValue()`` 是
一次 pycaw COM 调用，正常情况下只有几十微秒，但音频设备繁忙 / 驱动重入时实测
能阻塞到 **250ms** 量级。它原先每秒一次跑在 Qt 主线程（音乐唱歌定时器槽）上，
把那一帧拖长，用户侧表现为"桌宠每隔一会儿顿一下"（tick p99 从 31ms 跳到 250ms，
窗口隐藏时同样复现，所以与渲染无关）。现在 COM 只发生在常驻探针线程，主线程
每拍只读缓存（一次加锁读，微秒级）；代价是最多晚一拍（1s）才看到峰值变化。

**同一拍还采逐进程音频会话**（4.5 D4.5-B1，从作者线 ``media.music`` 移植
``audio_sessions``）：端点总峰值只能说明"系统里有声音"，说不出"是不是**这个**
播放器在出声"。逐进程会话给窗口标题源（``foobar.py``）一份"该进程 active 且没被
静音"的佐证——播放器停止后会话常留在 inactive、"播放器自己静音"时峰值也不会变 0，
这两格只有它看得见。**它不新增第二条采样链**：会话采样跑在峰值探针这条线程上
（COM 线程亲和，见 :func:`_peak_loop`），判定层照旧只读缓存。
"""

from __future__ import annotations

import threading
import time

from . import audio_sessions
from .. import platform_facts
from . import recognize

# 峰值电平阈值：0.0=静音，1.0=满幅。取 0.02 过滤极低电平/数字静音。
# **定义在判定层**（``recognize.MUSIC_PEAK_THRESHOLD``）：它决定"有没有声音"这个
# 判定，不是采样参数。这里保留同名别名，既有引用（文档、设置文案）不必改。
MUSIC_PEAK_THRESHOLD = recognize.MUSIC_PEAK_THRESHOLD

# ---------------------------------------------------------------- 峰值探针
#
# 采样间隔：与唱歌轮询（``window.py`` / ``overlay_shell`` 的 1s 定时器）同拍，
# 兼顾时效与开销——再快也只是多付 COM 开销，主线程读的仍是缓存。
PEAK_PROBE_INTERVAL_SECONDS = 1.0
# 缓存超过该年龄即视为过期（按"没有声音"处理）：宁可晚一拍才唱，也不拿几拍
# 之前的旧峰值误唱。探针线程停摆时，唱歌会在该期限后自行退出（fail-safe 方向）。
PEAK_VERDICT_STALE_SECONDS = 3.0
# 无人询问超过该时长，探针线程自行退出并清缓存：功能关掉后不留常驻轮询。
PEAK_PROBE_IDLE_EXIT_SECONDS = 8.0
# meter 创建失败后的重试间隔：失败时别每拍都 Activate——每次 Activate 都是新的
# COM 接口句柄，长时间累积会崩（见 :func:`_get_meter` 的既有说明）。探针线程
# 不阻塞主线程，这里的重试只是省句柄，不必急于恢复。
PEAK_METER_RETRY_SECONDS = 10.0
# 逐进程音频会话的缓存时效（秒）：与峰值同一拍采样，同样按"过期即读不到"处理。
# 旧行不许冒充"现在没声音"——一次设备切换后残留的行会让窗口源永久否认在播。
AUDIO_ROWS_STALE_SECONDS = 3.0


_meter = None
_meter_failed_at = 0.0

# 「浏览器媒体会话参与歌词与唱歌」：由宿主每拍按配置推送（见
# ``set_browser_media_enabled``）。默认关闭——浏览器对视频恒报音乐类型，
# 不否决就会对着 B 站视频唱《视频标题》。
_browser_media_enabled = False

# 探针线程与它的缓存。缓存只存**峰值**（不是最终判定）：判定还取决于
# ``session_vetoed()``，它在读取时才参与，所以开关改动下一拍就生效。
_peak_lock = threading.Lock()
_peak_thread: threading.Thread | None = None
_peak_wake: threading.Event | None = None
_peak_stop: threading.Event | None = None
_peak_value: float | None = None  # None = 还没有采样结果
_peak_at = 0.0
_peak_last_asked = 0.0

# 逐进程音频会话的缓存（与峰值同一拍写、同一把锁）：``None`` = 还没有采样结果。
_audio_rows: tuple | None = None
_audio_rows_at = 0.0


def set_browser_media_enabled(on: bool) -> None:
    """推送「浏览器媒体会话是否参与歌词/唱歌」开关（宿主在轮询里按配置更新）。

    刻意做成"每拍推送"而不是一次性初始化：开关在设置页可以随时改，读配置的
    地方只有宿主（``window_alerts.check_music_sing`` 有 cfg），多存一份本地
    副本就多一处会过期的状态。
    """
    global _browser_media_enabled
    _browser_media_enabled = bool(on)


def browser_media_enabled() -> bool:
    """当前推送的浏览器开关值（默认 False）。"""
    return _browser_media_enabled


def session_vetoed() -> bool:
    """当前 SMTC 会话是否被唱歌链路**明确否决**（视频 / 开关关时的浏览器）。

    只是 :func:`session_state` 的兼容读法；判定本身在 :func:`decide`（唯一实现）。
    **绝不在这里查 SMTC**：本函数在 Qt 主线程（唱歌定时器槽）被调用。没有判定
    数据时返回 False（放行）——门故障不许误伤，宁可多唱一次。
    """
    try:
        return session_state() == recognize.SESSION_VETOED
    except Exception:
        return False


def session_evidence(allow_browser: bool | None = None) -> tuple[str, str]:
    """会话侧证据的**取数缝**：``(档位, 人话原因)``。只读 ``now_playing`` 的后台探针缓存。

    ``allow_browser=None`` 用宿主每拍推来的开关值（:func:`set_browser_media_enabled`）。
    读取侧任何异常都按"没有会话事实"处理：门故障不许误伤。替身只需返回
    ``(recognize.SESSION_*, 原因)``，判定层因此可测。
    """
    allow = _browser_media_enabled if allow_browser is None else bool(allow_browser)
    try:
        from . import now_playing

        verdict = now_playing.session_verdict(allow)
    except Exception:
        return recognize.SESSION_UNKNOWN, "系统媒体会话读取失败。"
    state = recognize.session_state(
        getattr(verdict, "accepted", None), getattr(verdict, "playing", None)
    )
    return state, str(getattr(verdict, "reason", "") or "")


def session_state(allow_browser: bool | None = None) -> str:
    """会话证据档位（``recognize.SESSION_*``）；主线程安全，只读缓存。"""
    return session_evidence(allow_browser)[0]


def _create_meter():
    """创建音频峰值检测的 COM 接口（**真实实现；只应在探针线程调用**）。

    模块里唯一碰 pycaw/comtypes 的地方。测试要验证「COM 对象必须随创建它的
    apartment 一起释放」时替换这一个函数，而**不要**桩 ``_get_meter``：缓存、
    失败节流与释放时机都在 ``_get_meter`` / ``_peak_loop`` 里，桩掉那一层会把
    要测的生命周期代码整段绕开（见 ``tests/test_music_peak_probe.py`` 的对象
    生命周期用例）。
    """
    import comtypes
    from ctypes import POINTER, cast

    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

    device = AudioUtilities.GetSpeakers()._dev
    interface = device.Activate(
        IAudioMeterInformation._iid_, comtypes.CLSCTX_ALL, None
    )
    return cast(interface, POINTER(IAudioMeterInformation))


def _get_meter():
    """惰性创建并复用一个音频峰值检测 COM 对象（**只在探针线程调用**）。

    每次调用都重新 Activate 会持续产生 COM 接口句柄，长时间运行可能累积并
    导致崩溃；这里只初始化一次，失败后按 ``PEAK_METER_RETRY_SECONDS`` 节流
    重试（设备热插拔后仍能自己恢复）。

    对象只在创建它的探针线程、且在**该线程的 COM apartment 还活着**时可用：
    COM 接口不跨 apartment 共享（pycaw 的 ``GetSpeakers()`` 依赖调用线程已
    初始化 COM apartment，见 :func:`_peak_loop`）。所以探针线程收尾时必须在
    ``CoUninitialize()`` 之前把这里缓存的接口丢掉（见 ``_peak_loop`` 的
    finally 与 ``reset_peak_probe``）。
    """
    global _meter, _meter_failed_at
    if _meter is not None:
        return _meter
    now = time.monotonic()
    if _meter_failed_at and (now - _meter_failed_at) < PEAK_METER_RETRY_SECONDS:
        return None
    try:
        _meter = _create_meter()
    except Exception:
        _meter = None
        _meter_failed_at = now
    return _meter


def _release_meter() -> None:
    """丢掉缓存的 COM 接口与失败节流（**必须在 ``CoUninitialize()`` 之前调用**）。

    接口的寿命止于创建它的 apartment：``CoUninitialize()`` 之后再用同一个指针
    调 ``GetPeakValue()`` 是未定义行为。本机实测不崩、返回 `0.0`，而 0.0 与
    "静音"不可区分——静默不唱、也没有日志，是这条链上最坏的失效形态。所以
    探针线程收尾与 :func:`reset_peak_probe` 都要先经过这里，下一拍在新线程的
    apartment 里重建。
    """
    global _meter, _meter_failed_at
    _meter = None
    _meter_failed_at = 0.0


def _peak_reading(allow_start: bool = True) -> tuple[float | None, bool, str]:
    """读一次峰值缓存（**不碰 COM**），并给出"读不到"的人话原因。

    返回 ``(峰值, 是否新鲜, 不可用原因)``：``不可用原因`` 只在拿不到可用读数时非空，
    它让"没有声音"与"读不到"在诊断面上第一次可区分（修复前两者都是静默的
    ``None`` → 调用方一律当没声音）。

    ``allow_start=False``（歌词链路）**不刷新"有人在问"的时刻、也不拉起探针**：
    歌词只借用唱歌链路已经采到的证据。关掉唱歌动画的用户不该因为开歌词而多一条
    常驻 COM 轮询；此时按"读数不可用"处理，判定层交回会话状态（与修复前行为一致）。
    """
    global _peak_last_asked
    if not platform_facts.is_windows():
        return None, False, "当前系统不支持读取输出音量峰值（仅 Windows）。"
    now = time.monotonic()
    with _peak_lock:
        if allow_start:
            _peak_last_asked = now
        value = _peak_value
        age = now - _peak_at
        running = _peak_thread is not None and _peak_thread.is_alive()
        meter_failed = _meter_failed_at > 0.0
    if value is None:
        if not allow_start and not running:
            return None, False, "音频峰值探针没有在跑：这一次不判声音，交回媒体会话状态。"
        if allow_start:
            _ensure_peak_probe()
        if meter_failed:
            return None, False, "音频峰值接口不可用（pycaw / 输出设备打不开）：按读不到处理。"
        return None, False, "还没有峰值采样结果（探针刚拉起，最多晚一拍）。"
    if age > PEAK_VERDICT_STALE_SECONDS:
        return None, False, (
            f"峰值缓存已过期（{age:.1f}s > {PEAK_VERDICT_STALE_SECONDS:.1f}s）：按读不到处理。"
        )
    return float(value), True, ""


def peak_value() -> float | None:
    """最近一次探针采到的系统峰值（**主线程安全**，只读缓存）。

    ``None`` 表示还没有采样结果、或缓存已过期——调用方按"没有声音"处理。
    首次调用会拉起后台探针线程，因此第一拍拿到的通常是 ``None``。
    """
    value, fresh, _reason = _peak_reading(allow_start=True)
    return value if fresh else None


def peak_evidence(allow_start: bool = True) -> tuple[float | None, bool, str]:
    """峰值证据的**公开读法**：``(峰值, 是否新鲜可用, 不可用原因)``。

    给诊断面（``diagnostics.collect``）用：它要同时给出数值与"为什么读不到"。
    与 :func:`peak_value` 是同一次读取，没有第二套口径。
    """
    return _peak_reading(allow_start)


def refresh_peak_once() -> float | None:
    """立即采一次峰值并刷新缓存；返回本次读数（失败为 ``None``）。

    探针线程每拍调用它；**没有探针在跑时**测试可同步调用以确定性地填充缓存
    （不必等线程）。探针在跑时只允许探针线程自己调用：从别的线程调会把 COM
    拉回调用方线程（UI 线程），并与探针线程的接口跨 apartment 共用，正是
    #339 那条红线的反面。

    异常（含无 pycaw / 设备不可用）按"没有声音"处理：**不写缓存**，让旧值
    自然过期——meter 坏掉时宁可少唱一次，也不上报一个假的峰值。

    刻意不在这里处理 COM 初始化：apartment 归线程，见 :func:`_peak_loop`。
    """
    global _peak_value, _peak_at
    if not platform_facts.is_windows():
        return None
    owner = _peak_thread
    caller = threading.current_thread()
    if owner is not None and owner.is_alive() and owner is not caller:
        raise RuntimeError(
            "refresh_peak_once() 只能在峰值探针线程调用（COM apartment 归属）："
            f"调用方={caller.name} 探针={owner.name}"
        )
    try:
        meter = _get_meter()
        value = float(meter.GetPeakValue()) if meter is not None else None
    except Exception:
        value = None
    if value is not None:
        with _peak_lock:
            _peak_value = value
            _peak_at = time.monotonic()
    return value


def refresh_audio_once() -> tuple | None:
    """立即采一次逐进程音频会话并刷新缓存；返回本次快照（不可用为 ``None``/空元组）。

    与 :func:`refresh_peak_once` 同一套纪律：**只允许探针线程自己调用**（探针在跑
    时从别的线程调会把 COM 拉回调用方线程，并与探针线程的接口跨 apartment 共用），
    异常一律吞掉并写"这一拍没有证据"。

    **刻意不做判定**：``active`` / ``muted`` 是什么意思由调用方解释（窗口标题源的
    佐证闸门在 ``foobar.py``），本函数只报事实。
    """
    global _audio_rows, _audio_rows_at
    if not platform_facts.is_windows():
        return None
    owner = _peak_thread
    caller = threading.current_thread()
    if owner is not None and owner.is_alive() and owner is not caller:
        raise RuntimeError(
            "refresh_audio_once() 只能在音频探针线程调用（COM apartment 归属）："
            f"调用方={caller.name} 探针={owner.name}"
        )
    if not audio_sessions.available():
        # 组件不可用时也写一次空结果：调用方据此区分"跑过但没有会话"与"从没跑过"。
        with _peak_lock:
            _audio_rows = ()
            _audio_rows_at = time.monotonic()
        return ()
    try:
        rows = tuple(audio_sessions.snapshot() or ())
    except Exception:
        rows = ()
    with _peak_lock:
        _audio_rows = rows
        _audio_rows_at = time.monotonic()
    return rows


def audio_evidence(allow_start: bool = True) -> tuple[tuple, bool, str]:
    """读一次逐进程音频会话缓存（**主线程安全**，一次 COM 都不做）。

    返回 ``(会话行, 是否可用, 不可用原因)``——三态与峰值那条证据同构：

    - ``是否可用`` 为真：这一拍确实枚举过（``会话行`` 为空 = **没有任何程序在出声**）；
    - 为假：读不到（平台不支持 / 缺 pycaw / 探针没跑 / 缓存过期）。**读不到不等于
      没在出声**，调用方必须降级回原来的判据，不许据此否认在播。

    ``allow_start=False``（歌词链路）不刷新"有人在问"的时刻、也不拉起探针：关掉
    唱歌动画的用户不该因为开歌词而多一条常驻 COM 轮询。
    """
    global _peak_last_asked
    if not platform_facts.is_windows():
        return (), False, "当前系统不支持读取逐进程音频会话（仅 Windows）。"
    if not audio_sessions.available():
        return (), False, "逐进程音频会话不可用（缺少 pycaw 或音频组件打不开）：按读不到处理。"
    now = time.monotonic()
    with _peak_lock:
        if allow_start:
            _peak_last_asked = now
        rows = _audio_rows
        age = now - _audio_rows_at
        running = _peak_thread is not None and _peak_thread.is_alive()
    if rows is None:
        if not allow_start and not running:
            return (), False, "逐进程音频会话探针没有在跑：这一次不判声音，交回媒体会话状态。"
        if allow_start:
            _ensure_peak_probe()
        return (), False, "还没有逐进程音频会话的采样结果（探针刚拉起，最多晚一拍）。"
    if age > AUDIO_ROWS_STALE_SECONDS:
        return (), False, (
            f"逐进程音频会话缓存已过期（{age:.1f}s > {AUDIO_ROWS_STALE_SECONDS:.1f}s）："
            "按读不到处理。"
        )
    return rows, True, ""


def _peak_loop(wake: threading.Event, stop: threading.Event) -> None:
    """探针线程主体：先采一拍 → 等一拍 → 看还有人问吗 → 再采。

    启动即采一次，避免"功能刚开还要白等一个周期"；随后按
    ``PEAK_PROBE_INTERVAL_SECONDS`` 节奏采样。空闲（没人读缓存）超过
    ``PEAK_PROBE_IDLE_EXIT_SECONDS`` 就退出——功能关掉后不留常驻轮询。

    **一拍里采两样**：端点总峰值（:func:`refresh_peak_once`）与逐进程音频会话
    （:func:`refresh_audio_once`）。两者必须同线程：``audio_sessions`` 的 COM
    manager 按线程缓存，换线程就要重建端点，而且会变成两个 apartment。
    "只留一条采样链"是这条链的结构约束，不是实现细节。

    COM apartment 在这个线程里初始化（``CoInitialize``），``_get_meter()``
    创建的对象也只在本线程使用；线程结束时**先丢对象再** ``CoUninitialize``
    （顺序不能反：apartment 拆掉后接口即失效）。非 Windows（测试/CI）没有
    comtypes，跳过初始化，循环照常跑——``_get_meter()`` 自己会失败并按"没有
    声音"返回，生命周期契约仍可被测到。
    """
    global _peak_thread, _peak_wake, _peak_stop, _peak_value, _peak_at
    global _audio_rows, _audio_rows_at
    comtypes = None
    try:
        try:
            import comtypes as _comtypes

            comtypes = _comtypes
            comtypes.CoInitialize()
        except Exception:
            comtypes = None
        while not stop.is_set():
            with _peak_lock:
                idle_seconds = time.monotonic() - _peak_last_asked
            if idle_seconds > PEAK_PROBE_IDLE_EXIT_SECONDS:
                break
            refresh_peak_once()
            refresh_audio_once()
            if wake.wait(PEAK_PROBE_INTERVAL_SECONDS):
                wake.clear()
    finally:
        # COM 接口必须死在它自己的 apartment 里：先释放对象，再 CoUninitialize。
        # 会话 manager 与我们自己的 meter 同一个顺序（audio_sessions.close 会
        # 丢弃缓存接口并在本线程配对 CoUninitialize）。
        try:
            audio_sessions.close()
        except Exception:
            pass
        _release_meter()
        if comtypes is not None:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
        with _peak_lock:
            # 只清自己的引用/缓存：别把后来重启的线程的现场抹掉。
            if _peak_thread is threading.current_thread():
                _peak_thread = None
                _peak_wake = None
                _peak_stop = None
                _peak_value = None
                _peak_at = 0.0
                _audio_rows = None
                _audio_rows_at = 0.0


def _ensure_peak_probe() -> None:
    """确保有一条在跑的峰值探针线程（幂等；非 Windows 不拉起）。

    缓存的只是峰值，不含窗口/配置状态，所以这里不需要任何参数——开关改动
    不需要重启线程。

    ``thread.start()`` 留在锁内：登记与启动必须是同一个临界区。否则"已登记、
    还没起来"的窗口里 ``is_alive()`` 还是假，第二个调用方会再拉一条探针——
    两条线程、两个 apartment、一个模块级 ``_meter``（并发四条 asker 实测能拉
    起四条）。
    """
    global _peak_thread, _peak_wake, _peak_stop
    if not platform_facts.is_windows():
        return
    with _peak_lock:
        if _peak_thread is not None and _peak_thread.is_alive():
            return
        wake = threading.Event()
        stop = threading.Event()
        thread = threading.Thread(
            target=_peak_loop,
            args=(wake, stop),
            name="audio-peak-probe",
            daemon=True,
        )
        _peak_wake = wake
        _peak_stop = stop
        _peak_thread = thread
        # 子线程第一步就要拿 _peak_lock（空闲检查），所以锁内 start 不会死锁：
        # start() 只登记线程，不等子线程跑到哪。
        thread.start()


def reset_peak_probe() -> None:
    """停掉峰值探针并清空缓存（测试/热重置路径）。

    先停表并等线程收尾（线程自己的 finally 会 ``_release_meter()``），再补一次
    释放：join 超时或线程根本没起来时，缓存的接口/节流也必须清掉，否则下一拍
    会在新 apartment 里复用上一轮的接口。
    """
    global _peak_thread, _peak_wake, _peak_stop, _peak_value, _peak_at
    global _audio_rows, _audio_rows_at
    with _peak_lock:
        wake, stop, thread = _peak_wake, _peak_stop, _peak_thread
    if stop is not None:
        stop.set()
    if wake is not None:
        wake.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=1.0)
    _release_meter()
    # 会话 manager 与端点缓存一并复位：下一拍在新线程的 apartment 里重建
    # （复用上一轮的接口指针是 UB，且会静默返回 0）。
    try:
        audio_sessions.reset()
    except Exception:
        pass
    with _peak_lock:
        _peak_thread = None
        _peak_wake = None
        _peak_stop = None
        _peak_value = None
        _peak_at = 0.0
        _audio_rows = None
        _audio_rows_at = 0.0


_last_decision: recognize.Decision | None = None


def decide(
    *,
    allow_browser: bool | None = None,
    allow_start: bool = True,
) -> recognize.Decision:
    """把两条证据采成事实并判定（**音乐识别的唯一判定入口**）。

    ``allow_browser=None`` 用宿主推来的浏览器开关；``allow_start=False`` 不拉起
    峰值探针（歌词链路只借用已有证据，见 :func:`_peak_reading`）。

    判定本身在 :mod:`pet.music.recognize`（纯函数）。这里只做**取证**：峰值读
    ``detect`` 自己的后台探针缓存，会话读 ``now_playing`` 的探针缓存——两条都是
    主线程安全的纯缓存读，一次 COM 都不做。
    """
    global _last_decision
    peak, fresh, peak_reason = _peak_reading(allow_start)
    session, session_reason = session_evidence(allow_browser)
    facts = recognize.Facts(
        peak=peak,
        peak_available=platform_facts.is_windows(),
        peak_fresh=fresh,
        peak_reason=peak_reason,
        session=session,
        session_reason=session_reason,
    )
    decision = recognize.decide(facts)
    _last_decision = decision
    return decision


def last_decision() -> recognize.Decision | None:
    """最近一次 :func:`decide` 的结论（诊断用，纯内存读，零 I/O）。"""
    return _last_decision


def is_music_playing() -> bool:
    """系统是否正在播放**音乐**（Windows；其他平台恒 False）。

    **唯一的唱歌判据**：``recognize.decide()`` 的 ``playing``（有声音 + 会话未被
    否决；音频读数不可用时交回会话状态）。判定表与理由在 ``recognize.py``，本函数
    不再自己组合规则——修复前这里与歌词控制器各判一次，能给出相反结论。

    **本函数在 Qt 主线程（唱歌定时器槽）调用，一次 COM 都不做**：峰值读
    :func:`peak_value` 的缓存，会话读 ``now_playing`` 的缓存。
    """
    if not platform_facts.is_windows():
        return False
    try:
        return decide().playing
    except Exception:
        return False
