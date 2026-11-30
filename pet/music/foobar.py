# -*- coding: utf-8 -*-
"""**播放器窗口标题源**：进程 + 主窗口标题（issue #228；4.5 D2.1 扩表）。

**为什么需要它**：一批播放器默认**不注册 SMTC**（Windows 系统媒体控制），也不会
出现在 ``now_playing`` 的会话列表里，所以歌词链路看不见它们。要让这些用户有歌词，
只有两条路：

1. **装组件走 SMTC**（foobar 的 ``foo_mediacontrol`` 等）——那条路走的就是现有的
   SMTC 采样，代码零改动，属于"用户装了我们自动就支持"，写在设置文案里推荐；
2. **读它的窗口标题**（本模块）——零依赖，但窗口标题是播放器自己渲染的字符串
   （foobar 的 titleformat 串、AIMP/Winamp 的 ``Artist - Title - AIMP``），没有
   稳定契约。所以本模块只负责"抓到标题 + 认出是谁写的"，怎么切歌名/歌手交给纯函数
   ``title.parse_window_title``（用户可在配置里给出格式串）。

**它在链路里的地位是补充源**：SMTC 有在播会话时根本不会问它（见
``now_playing._read_foobar_playback``）。原因很直接——窗口标题里没有播放状态，
播放器开着但没在播时标题可能仍停在上一首，抢 SMTC 的位会把正在听的歌顶掉。
（修复前这条局限是"歌词显示上一首"；统一判定落地后，"系统没有声音"会让歌词
跟着冻结，见 ``recognize.decide``，所以这条局限的最坏表现降到"静音时不显示"。）

**哪些进程算播放器**：:data:`KNOWN_MUSIC_EXES`（9 个，与作者线
``media.music`` 的 ``KNOWN_MUSIC_EXES`` 同一份口径）。**刻意不含 VLC / mpv /
PotPlayer**：那些以放视频为主，收进来会把看视频当成听歌。表外的应用不受影响
（SMTC 主链路照旧）。

**窗口怎么挑**：只认该进程**无属主**的可见顶层窗口（``GetWindow(hwnd, GW_OWNER)
== 0``）。播放器的「参数选项」这类对话框是主窗口的从属窗口，用这一条就能滤掉，
免得把 "Preferences" 当成歌名。仍有多条时取标题最长的一条（曲目标题几乎总比
皮肤/独立窗口的标题长）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .. import platform_facts
from . import title as music_title
from .players import PLAYERS as _LAUNCHABLE_PLAYERS

log = logging.getLogger(__name__)

FOOBAR_EXE = "foobar2000.exe"
# 作为 ``Playback.app_id`` 的回退值——**刻意不是 SMTC 会话 id**，调用方据此区分
# "这条来自窗口标题、别拿它去覆盖 SMTC 的跟踪位"（now_playing.is_foobar_source /
# is_window_source）。多播放器扩表后真实 app_id 用实际 exe，这里只作兜底。
FOOBAR_APP_ID = FOOBAR_EXE

#: 登记在 ``PLAYERS`` 里、但**不进窗口标题源**的播放器可执行名（小写）。
#:
#: 今天为空：唯一被摘掉的那一家（波点，4.5 A13 / PR #326）已按范围复审整条撤出，
#: 连注册表项一起删了。**这个接缝留着**而不是删掉，因为它保证一件长期成立的事——
#: 谁被摘、为什么被摘在这里署名，"注册表里每一个可启动播放器要么进标题源、要么在
#: 这里被点名"这条对账因此有地方落（``tests/test_music_window_source.py`` 逐键核对）。
#: 摘掉一家的方法是**在这里署名**，不是靠"注册表里少登记一格"。
TITLE_OPAQUE_PLAYER_EXES: frozenset[str] = frozenset()

#: 识别用的播放器可执行名（小写、含 ``.exe``）。
#:
#: 可启动客户端从 ``players.PLAYERS`` 取（那里是键表唯一真源），另外登记五个只用来
#: 识别、不由我们启动的播放器。与作者线 ``KNOWN_MUSIC_EXES`` 同一份口径：VLC / mpv /
#: PotPlayer **故意不在表里**（以放视频为主，会把看视频当成听歌）。
KNOWN_MUSIC_EXES: frozenset[str] = frozenset(
    ({exe.lower() for _name, exe, _dirs in _LAUNCHABLE_PLAYERS.values()}
     | {
         "foobar2000.exe",
         "aimp.exe",
         "winamp.exe",
         "musicbee.exe",
         "itunes.exe",
     })
    - TITLE_OPAQUE_PLAYER_EXES
)

# 进程扫描的缓存时长（秒）。Lyric 采样是 1s 一拍，扫描实测 2.5~2.9ms/次；缓存后
# 平均开销降到约 1.3ms/拍，同时播放器启动最多 2 秒后被发现——够快，也不至于
# 每秒扫一遍进程表。
PROCESS_SCAN_TTL_SECONDS = 2.0

# 窗口列表里最多看几条（防止某个播放器开出一堆窗口时白枚举）。
_MAX_WINDOWS = 8

_pid_lock = threading.Lock()
_pid_cache: tuple[float, tuple[tuple[int, str], ...]] | None = None
# 上一次记过的"给不出曲目"的原因（同一原因只记一次，不刷屏）。
_last_gap_reason = ""


@dataclass(frozen=True)
class WindowTrack:
    """窗口标题源的一次读取结果。

    ``found`` 为假时 ``reason`` 是**人话原因**（修复前这一层只有静默的 ``None``：
    "为什么拿不到曲目"——没装 psutil？没有播放器在跑？标题解析不出歌名？——
    用户和排查者都无从得知）。
    """

    exe: str = ""
    title: str = ""
    artist: str = ""
    reason: str = ""

    @property
    def found(self) -> bool:
        return bool(self.title)

    def pair(self) -> tuple[str, str] | None:
        return (self.title, self.artist) if self.found else None


def _scan_pids() -> tuple[tuple[int, str], ...]:
    """扫一遍已知播放器的 ``(pid, exe)``；没有 psutil / 扫描失败一律按"没在跑"。"""
    try:
        import psutil
    except Exception:
        return ()
    rows: list[tuple[int, str]] = []
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                name = str(proc.info.get("name") or "").lower()
                if name in KNOWN_MUSIC_EXES:
                    rows.append((int(proc.pid), name))
            except Exception:
                continue
    except Exception:
        log.debug("扫描播放器进程失败", exc_info=True)
        return ()
    return tuple(rows)


def player_pids(*, use_cache: bool = True) -> tuple[tuple[int, str], ...]:
    """当前在跑的已知播放器 ``(pid, exe)``（带 TTL 缓存，见模块常量）。"""
    global _pid_cache
    now = time.monotonic()
    with _pid_lock:
        cached = _pid_cache
    if use_cache and cached is not None and (now - cached[0]) <= PROCESS_SCAN_TTL_SECONDS:
        return cached[1]
    pids = _scan_pids()
    with _pid_lock:
        _pid_cache = (time.monotonic(), pids)
    return pids


def foobar_pids(*, use_cache: bool = True) -> tuple[int, ...]:
    """已知播放器进程的 pid（兼容读法；需要 exe 归属时用 :func:`player_pids`）。"""
    return tuple(pid for pid, _exe in player_pids(use_cache=use_cache))


def reset_pid_cache() -> None:
    """清掉进程缓存与"上一次记过的原因"（测试用；产品路径不需要）。"""
    global _pid_cache, _last_gap_reason
    with _pid_lock:
        _pid_cache = None
    _last_gap_reason = ""


def _player_windows(pids) -> list[tuple[int, str]]:
    """这些进程的**无属主可见顶层窗口** ``(pid, 标题)``（Windows；其他平台返回空）。"""
    if not platform_facts.is_windows() or not pids:
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return []
    wanted = {int(pid) for pid in pids}
    windows: list[tuple[int, str]] = []
    try:
        user32 = ctypes.windll.user32
        # 显式声明签名：默认 restype=c_int 会在 64 位下截断 HWND。
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.EnumWindows.restype = wintypes.BOOL

        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd, _lparam):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in wanted or not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindow(hwnd, 4):  # GW_OWNER != 0 → 从属窗口（对话框等）
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            text = str(buffer.value or "").strip()
            if text:
                windows.append((int(pid.value), text))
            return True

        user32.EnumWindows(callback(_visit), 0)
    except Exception:
        log.debug("枚举播放器窗口标题失败", exc_info=True)
        return []
    return windows


def window_unavailable_reason() -> str:
    """窗口标题源为什么给不出曲目（人话；平台/依赖不可用时也走这里）。

    只用于**诊断**：判定层不读它（判定只关心"有没有曲目"）。每条都是排查者需要
    区分的情形——平台不支持 / 缺依赖 / 播放器没在跑 / 标题里没有曲目。
    """
    if not platform_facts.is_windows():
        return "当前系统不支持读取播放器窗口标题（仅 Windows）。"
    try:
        import psutil  # noqa: F401  （只为探测依赖是否可用）
    except Exception:
        return "缺少 psutil，读不到播放器进程列表。"
    if not player_pids():
        return "没有检测到已知播放器进程。"
    return "播放器窗口标题里没有可识别的曲目（可能没在播放）。"


def _note_gap(reason: str) -> None:
    """给不出曲目时记一条日志；同一原因只记一次（每秒一拍，不许刷屏）。"""
    global _last_gap_reason
    if not reason or reason == _last_gap_reason:
        return
    _last_gap_reason = reason
    log.info("播放器窗口标题源：%s", reason)


def _audio_rows_for(exe: str, rows) -> tuple:
    """这些会话行里属于 ``exe`` 的那些（小写可执行名比对；拿不到行就空元组）。"""
    wanted = str(exe or "").strip().lower()
    if not wanted:
        return ()
    return tuple(
        row for row in (rows or ()) if str(getattr(row, "exe", "") or "").strip().lower() == wanted
    )


def _audio_verdict(exe: str, rows) -> tuple[bool, str]:
    """该进程的音频会话是否**允许**按"在播"认定（纯函数，测试的主战场）。

    只有**直接证据**才否认，且是两条正交的事实（本机实测：

    - 播放器自己被静音时会话仍 ``active``、``GetPeakValue()`` 也不变 0 → 只有
      ``muted`` 这一维能作证"没在出声"；
    - 停止播放后会话留在 ``inactive``（``expired`` 是已死）→ ``state`` 这一维作证。

    三条口径（缺一条就会"要么误判、要么把歌词冻死"）：

    - 没有该 exe 的会话行 → **不否认**（独占输出 / 蓝牙 / 虚拟声卡会让会话看不见，
      看不见不是"没在出声"；否认它等于一次独占就永久没歌词）；
    - 该 exe 的会话**全部**被静音，或**全部**不是 ``active`` → 否认（同一进程常有
      多个会话，只要有一条真的在出声就不否认）；
    - 其余 → 允许。
    """
    matched = _audio_rows_for(exe, rows)
    if not matched:
        return True, ""
    states = {str(getattr(row, "state", "") or "") for row in matched}
    if all(bool(getattr(row, "muted", False)) for row in matched):
        return False, f"「{exe}」的音频会话被静音了：不认作在播。"
    if "active" not in states:
        shown = "/".join(sorted(state or "?" for state in states))
        return False, (
            f"「{exe}」的音频会话不是 active（{shown}）：播放器没在输出声音，不认作在播。"
        )
    return True, ""


def read_track_with_source(
    title_format: str = "",
    *,
    audio: tuple = (),
    audio_available: bool = False,
) -> WindowTrack:
    """读当前**在跑的已知播放器**的曲目，并带上它的 exe 与失败原因。

    ``audio`` / ``audio_available`` 是**逐进程音频会话佐证**（4.5 D4.5-B1，来自
    ``detect.audio_evidence()``）：窗口标题是字符串，看不出播放状态——播放器开着
    没播时标题还挂着上一首。给了证据（``audio_available`` 为真）就按
    :func:`_audio_verdict` 判：只有**该进程自己的会话**证明"没在出声"（全静音 / 全都
    不是 ``active``）才不认；证据不可用（非 Windows / 缺 pycaw / 探针没跑 / 缓存过期）
    或该 exe 根本没有会话行时**行为一位不变**——降级只能是"少一份佐证"，不能变成
    "多一条否决"。

    任何异常都按"读不到"处理——歌词只是锦上添花，不能因为第三方程序影响桌宠。
    """
    if not platform_facts.is_windows():
        reason = window_unavailable_reason()
        _note_gap(reason)
        return WindowTrack(reason=reason)
    rows = player_pids()
    if not rows:
        reason = window_unavailable_reason()
        _note_gap(reason)
        return WindowTrack(reason=reason)
    exe_by_pid = {pid: exe for pid, exe in rows}
    candidates: list[tuple[int, str, str, tuple[str, str]]] = []
    denials: list[str] = []
    for pid, title in _player_windows([pid for pid, _exe in rows])[:_MAX_WINDOWS]:
        exe = exe_by_pid.get(pid, "")
        parsed = music_title.parse_window_title(title, exe, title_format)
        if parsed is None:
            continue
        if audio_available:
            allowed, denial = _audio_verdict(exe, audio)
            if not allowed:
                if denial and denial not in denials:
                    denials.append(denial)
                continue
        candidates.append((len(title), exe, title, parsed))
    if not candidates:
        if denials:
            # 有标题、但该进程这一拍确实没在出声：如实说清是哪一台、为什么。
            reason = "".join(denials)
            _note_gap(reason)
            return WindowTrack(reason=reason)
        reason = window_unavailable_reason()
        _note_gap(reason)
        return WindowTrack(reason=reason)
    # 实测性顾虑：主窗口之外仍可能残留无属主窗口（皮肤/独立窗口）。曲目标题几乎
    # 总比这些窗口的标题长，取最长的一条。
    candidates.sort(key=lambda item: item[0], reverse=True)
    _length, exe, _title, (title, artist) = candidates[0]
    _last_gap_reset()
    return WindowTrack(exe=exe, title=title, artist=artist)


def _last_gap_reset() -> None:
    """读到曲目后清掉"上一次的原因"：下次再缺曲目时重新记一条。"""
    global _last_gap_reason
    _last_gap_reason = ""


def read_track(title_format: str = "") -> tuple[str, str] | None:
    """读当前在播的 ``(歌名, 歌手)``；读不到返回 ``None``（兼容读法）。

    需要知道"是哪台播放器给的"或"为什么读不到"时用 :func:`read_track_with_source`。
    """
    return read_track_with_source(title_format).pair()
