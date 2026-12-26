# -*- coding: utf-8 -*-
"""识别诊断：把一次采样渲染成给人看的多行文本（设置页「识别诊断」与命令行探针共用）。

（4.5 D4.5-B1 从作者线 ``media.music`` 1.2.0 的 ``host/diagnostics.py`` 移植，
按我方证据集改写：我方判定层是 ``recognize.Decision``（状态 / 音频档位 / 会话档位 /
理由），没有作者线的 ``source``/``confidence``/``evidence`` 四元组。）

**为什么需要它**：用户报"不唱歌 / 歌词不对"时，四层证据各自看到了什么必须能一次
看全——系统媒体会话说了什么、峰值是多少、逐进程音频会话里谁在出声、窗口标题读到
哪台播放器。此前只有 ``Decision.reasons`` 一句人话，排查只能靠猜。

两个硬约束：

1. :func:`render` 是**纯函数**：零 I/O、零 Qt、零 COM，同样输入同样输出。设置页与
   命令行读同一份格式，两处说法不许漂移。
2. :func:`collect` 是**有界**的：底层有 5 处同步 COM 调用，卡住时设置页不能永久
   停在"正在采样"。超时如实说"这次没读到"，不编一份空结论。

**不写任何隐私内容**：只有可执行名 / 曲名 / 状态与数值；没有 URL、没有代理地址、
没有进程完整路径、没有歌词正文。曲名与窗口标题里若带本地路径（放本地文件时很常见），
只留文件名——这段文本的用途正是**让用户复制出去贴工单**。
"""

from __future__ import annotations

import re
import threading

from . import recognize

#: 采集预算（秒）。正常采样实测毫秒级，给三个数量级的宽余；超时只是兜底。
COLLECT_TIMEOUT_SECONDS = 3.0

#: 形如 ``C:\Users\me\Music\x.flac`` 的盘符路径：放本地文件时窗口标题会带上它。
_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")
#: 曲名/窗口标题的最大展示长度（再长就不是排障信息了）。
_TITLE_LIMIT = 80

_STATUS_LABELS = {
    recognize.STATUS_PLAYING: "在播",
    recognize.STATUS_PAUSED: "暂停",
    recognize.STATUS_ABSENT: "不在播",
}


def _safe_title(text) -> str:
    """窗口标题 → 可安全贴进工单的展示文本（带盘符的路径只留文件名）。"""
    value = str(text or "")
    if _DRIVE_PATH_RE.search(value):
        value = value.replace("\\", "/").rsplit("/", 1)[-1]
    if len(value) > _TITLE_LIMIT:
        value = value[: _TITLE_LIMIT - 1] + "…"
    return value


def _safe_app_id(value) -> str:
    """可执行名 → 可安全贴进工单的展示名（有些播放器把 app_id 报成完整路径）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if "\\" not in text and "/" not in text:
        return text
    return text.replace("\\", "/").rsplit("/", 1)[-1].strip()


class Report:
    """一次诊断采样的全部事实（``render`` 的输入；构造后不再改变）。"""

    __slots__ = (
        "status",
        "audio_state",
        "session_state",
        "reasons",
        "peak",
        "peak_available",
        "peak_reason",
        "threshold",
        "audio_rows",
        "audio_available",
        "audio_reason",
        "session_reason",
        "window_exe",
        "window_title",
        "window_artist",
        "window_reason",
        "lyric_state",
        "error",
    )

    def __init__(
        self,
        *,
        status: str = "",
        audio_state: str = "",
        session_state: str = "",
        reasons: tuple = (),
        peak: float | None = None,
        peak_available: bool = False,
        peak_reason: str = "",
        threshold: float = recognize.MUSIC_PEAK_THRESHOLD,
        audio_rows: tuple = (),
        audio_available: bool = False,
        audio_reason: str = "",
        session_reason: str = "",
        window_exe: str = "",
        window_title: str = "",
        window_artist: str = "",
        window_reason: str = "",
        lyric_state: str = "",
        error: str = "",
    ) -> None:
        self.status = status
        self.audio_state = audio_state
        self.session_state = session_state
        self.reasons = tuple(reasons or ())
        self.peak = peak
        self.peak_available = bool(peak_available)
        self.peak_reason = peak_reason
        self.threshold = float(threshold)
        self.audio_rows = tuple(audio_rows or ())
        self.audio_available = bool(audio_available)
        self.audio_reason = audio_reason
        self.session_reason = session_reason
        self.window_exe = window_exe
        self.window_title = window_title
        self.window_artist = window_artist
        self.window_reason = window_reason
        self.lyric_state = lyric_state
        self.error = error

    def __eq__(self, other) -> bool:
        if not isinstance(other, Report):
            return NotImplemented
        return all(getattr(self, name) == getattr(other, name) for name in self.__slots__)

    def __repr__(self) -> str:  # pragma: no cover - 只为排障
        body = ", ".join(f"{name}={getattr(self, name)!r}" for name in self.__slots__)
        return f"Report({body})"


# ------------------------------------------------------------------ 渲染（纯）


def _verdict_lines(report: Report) -> list[str]:
    status = _STATUS_LABELS.get(report.status, report.status or "?")
    parts = [
        f"判定：{status}",
        f"音频证据={report.audio_state or '?'}",
        f"会话证据={report.session_state or '?'}",
    ]
    return [" · ".join(parts)]


def _peak_lines(report: Report) -> list[str]:
    if report.peak is None or not report.peak_available:
        reason = report.peak_reason or "没有读数"
        return [f"音频峰值：读不到（{reason}）"]
    return [f"音频峰值：{float(report.peak):.2f}（阈值 {report.threshold:g}）"]


def _session_lines(report: Report) -> list[str]:
    return [f"系统媒体会话：{report.session_reason or '没有会话事实。'}"]


def _audio_lines(report: Report) -> list[str]:
    rows = report.audio_rows
    if not report.audio_available:
        return [f"逐进程音频会话：不可用（{report.audio_reason or '读不到'}）"]
    if not rows:
        return ["逐进程音频会话：0 个（没有程序在输出声音）"]
    active = sum(1 for row in rows if str(getattr(row, "state", "")) == "active")
    lines = [f"逐进程音频会话：{len(rows)} 个（Active {active}）"]
    for row in rows:
        lines.append(
            f"  {_safe_app_id(getattr(row, 'exe', '')) or '未知进程'}  "
            f"pid={getattr(row, 'pid', 0)}  "
            f"{str(getattr(row, 'state', '') or '?')}  "
            f"mute={'yes' if bool(getattr(row, 'muted', False)) else 'no'}  "
            f"peak={float(getattr(row, 'peak', 0.0) or 0.0):.2f}"
        )
    return lines


def _window_lines(report: Report) -> list[str]:
    if report.window_exe or report.window_title:
        track = _safe_title(report.window_title)
        artist = _safe_title(report.window_artist)
        suffix = f" — {artist}" if artist and artist != track else ""
        return [
            "播放器窗口标题：1 个",
            f"  {_safe_app_id(report.window_exe) or '未知进程'}  「{track}」{suffix}",
        ]
    return [f"播放器窗口标题：0 个（{report.window_reason or '没有可用窗口'}）"]


def render(report: Report) -> str:
    """一次诊断采样 → 给人看的多行文本（**纯函数**，设置页与 CLI 共用）。"""
    lines: list[str] = ["识别诊断（只读；不含本机路径、URL 与歌词正文）"]
    lines.extend(_verdict_lines(report))
    lines.extend(_peak_lines(report))
    lines.extend(_session_lines(report))
    lines.extend(_audio_lines(report))
    lines.extend(_window_lines(report))
    if report.lyric_state:
        lines.append(f"歌词：{report.lyric_state}")
    if report.reasons:
        lines.append("理由：")
        lines.extend(f"  · {reason}" for reason in report.reasons)
    if report.error:
        lines.append(f"采集：{report.error}")
    return "\n".join(lines)


# ------------------------------------------------------------------ 采集（有界）


def _default_decision():
    from . import detect

    return detect.decide(allow_start=True)


def _default_peak() -> tuple:
    from . import detect

    return detect.peak_evidence(allow_start=True)


def _default_audio() -> tuple:
    from . import detect

    return detect.audio_evidence(allow_start=True)


def _default_session():
    from . import detect, now_playing

    # 与唱歌门读同一个开关值：诊断说的必须是**这次判定**用的那一份口径。
    return now_playing.session_verdict(detect.browser_media_enabled())


def _default_window(title_format: str) -> tuple:
    from . import detect, foobar

    rows, available, _reason = detect.audio_evidence(allow_start=False)
    found = foobar.read_track_with_source(
        str(title_format or ""), audio=rows, audio_available=available
    )
    return (found.exe, found.title, found.artist, found.reason)


def _collect_inline(
    *,
    title_format: str,
    lyric_state: str,
    decision_fn,
    peak_fn,
    audio_fn,
    window_fn,
    session_fn,
) -> Report:
    """真正干活的那次采集（在短命线程里跑；任何一层失败只影响它自己那一节）。"""
    errors: list[str] = []
    decision = None
    try:
        decision = decision_fn()
    except Exception as exc:
        errors.append(f"判定层读取失败（{exc}）")
    peak = (None, False, "")
    try:
        peak = tuple(peak_fn())  # type: ignore[assignment]
    except Exception as exc:
        errors.append(f"音频峰值读取失败（{exc}）")
    audio = ((), False, "没有读到")
    try:
        audio = tuple(audio_fn())  # type: ignore[assignment]
    except Exception as exc:
        errors.append(f"逐进程音频会话读取失败（{exc}）")
    window = ("", "", "", "")
    try:
        window = tuple(window_fn())  # type: ignore[assignment]
    except Exception as exc:
        errors.append(f"播放器窗口标题读取失败（{exc}）")
    session_reason = ""
    try:
        verdict = session_fn()
        session_reason = str(getattr(verdict, "reason", "") or "")
    except Exception as exc:
        errors.append(f"系统媒体会话读取失败（{exc}）")
    return Report(
        status=str(getattr(decision, "status", "") or ""),
        audio_state=str(getattr(decision, "audio", "") or ""),
        session_state=str(getattr(decision, "session", "") or ""),
        reasons=tuple(getattr(decision, "reasons", ()) or ()),
        peak=peak[0] if len(peak) > 0 else None,
        peak_available=bool(peak[1]) if len(peak) > 1 else False,
        peak_reason=str(peak[2]) if len(peak) > 2 else "",
        threshold=recognize.MUSIC_PEAK_THRESHOLD,
        audio_rows=tuple(audio[0] or ()) if audio else (),
        audio_available=bool(audio[1]) if len(audio) > 1 else False,
        audio_reason=str(audio[2]) if len(audio) > 2 else "",
        session_reason=session_reason,
        window_exe=str(window[0] or "") if window else "",
        window_title=str(window[1] or "") if len(window) > 1 else "",
        window_artist=str(window[2] or "") if len(window) > 2 else "",
        window_reason=str(window[3] or "") if len(window) > 3 else "",
        lyric_state=str(lyric_state or ""),
        error="；".join(errors),
    )


def collect(
    *,
    title_format: str = "",
    lyric_state: str = "",
    timeout: float | None = None,
    decision_fn=None,
    peak_fn=None,
    audio_fn=None,
    window_fn=None,
    session_fn=None,
) -> Report:
    """采一次诊断（**有界**；五个来源都可注入，测试不必碰 COM/Qt）。

    为什么在短命线程里采：``audio_sessions.snapshot`` 里有 5 处同步 COM 调用，卡住
    时没有任何事件循环能轮上（作者线的现场是设置页「正在采样…」永久转圈）。超时
    返回一条带"超时"字样的报告——**说清没读到，好过编一份空结论**。
    """
    budget = COLLECT_TIMEOUT_SECONDS if timeout is None else float(timeout)
    kwargs = dict(
        title_format=str(title_format or ""),
        lyric_state=lyric_state,
        decision_fn=decision_fn or _default_decision,
        peak_fn=peak_fn or _default_peak,
        audio_fn=audio_fn or _default_audio,
        window_fn=window_fn or (lambda: _default_window(title_format)),
        session_fn=session_fn or _default_session,
    )
    box: list[Report] = []
    done = threading.Event()

    def work() -> None:
        try:
            box.append(_collect_inline(**kwargs))
        except Exception as exc:  # 兜底：这一层出问题也要回一份能看的报告
            box.append(Report(error=f"采集失败（{exc}）"))
        finally:
            done.set()

    threading.Thread(target=work, name="music-diagnostics", daemon=True).start()
    if not done.wait(max(0.05, budget)):
        return Report(
            error=f"采集超时（{budget:g} 秒）：有一层系统接口可能卡住了，稍后重试。"
        )
    return box[0] if box else Report(error="采集没有产出结果。")
