# -*- coding: utf-8 -*-
"""识别诊断文本（``pet/music/diagnostics.py``）：渲染纯函数 + 有界采集。

用户报"不唱歌 / 歌词不对"时，看一眼就知道**是哪一层**出的问题：系统媒体会话说了
什么、逐进程音频会话里有谁在出声、窗口标题读到了哪台播放器、判定为什么这么下。
所以这一层有两个硬约束：

1. **渲染是纯函数**：零 I/O、零 Qt、零 COM，同样输入同样输出（设置页按钮与命令行
   探针共用同一份格式，两处说法不许漂移）；
2. **采集必须有界**：底层有 5 处同步 COM 调用，卡住时设置页不能永久停在"正在采样"，
   超时要如实说"这次没读到"，而不是编一份空结论。

隐私边界也是硬约束：这段文本的用途是**让用户复制给别人看**，所以本地路径只留文件名，
不带 URL、代理地址、进程完整路径与歌词正文。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from pet.music import audio_sessions as A
from pet.music import diagnostics as D
from pet.music import recognize as R


@pytest.fixture(autouse=True)
def _no_real_os_boundaries(monkeypatch):
    """采集的默认取数缝全部换掉：本文件钉渲染与有界预算，**不许真的碰 OS**。

    为什么必须显式换掉：``collect()`` 的默认 ``peak_fn`` 会拉起真实的音频探针
    （``detect.peak_evidence``）。在这台有真实声卡的机器上，它会立刻写入一份
    "系统静音"的真读数并留下一条探针线程，随后同一进程里跑歌词用例就会读到
    "有正面证据的静音"——上游那些用例自身没错，却被本文件的副作用带红。
    """
    from pet.music import detect, foobar, now_playing

    monkeypatch.setattr(
        detect, "peak_evidence", lambda allow_start=True: (None, False, "测试替身：不采峰值。")
    )
    monkeypatch.setattr(
        detect, "audio_evidence", lambda allow_start=True: ((), False, "测试替身：不采会话。")
    )
    monkeypatch.setattr(
        now_playing,
        "session_verdict",
        lambda allow_browser=True: SimpleNamespace(
            accepted=None, playing=None, reason="测试替身：不采系统媒体会话。"
        ),
    )
    monkeypatch.setattr(
        foobar,
        "read_track_with_source",
        lambda title_format="", **_kw: foobar.WindowTrack(reason="测试替身：不读窗口标题。"),
    )
    yield
    # ``test_collect_is_bounded`` 故意让采集线程被预算放弃（0.2 s 预算 vs 2 s 的慢缝）。
    # 它跑完之后线程还在睡，**本夹具的桩却在用例结束时撤掉了**：线程醒来才走到
    # ``_default_peak()`` → 真 ``detect.peak_evidence(allow_start=True)`` →
    # 在本机拉起真实音频探针、落下一份"系统静音"读数，污染同进程后续用例。
    # 4.5 全量门第四次就是这么红的：``probe_watch`` 抓到探针起点线程名
    # ``music-diagnostics``，堆栈正是 ``pet/music/diagnostics.py::collect`` 里那两段
    # （``work`` → ``peak_fn`` → ``_default_peak`` → detect.peak_evidence），随后
    # 149 条歌词用例里有 112 条
    # 读到 ``audio=silent``（阳性静音证据），第二拍起被判软暂停。
    # 所以桩还有效时先把在跑的诊断线程有界收口——线程的寿命不许越过这里的桩。
    for thread in threading.enumerate():
        if thread.name == "music-diagnostics" and thread.is_alive():
            thread.join(timeout=5.0)
    detect.reset_peak_probe()


def _report(**over):
    base = dict(
        status=R.STATUS_PLAYING,
        audio_state=R.AUDIO_AUDIBLE,
        session_state=R.SESSION_PLAYING,
        reasons=("系统在出声，且有一路被接受的媒体会话在播放。",),
        peak=0.42,
        peak_available=True,
        threshold=R.MUSIC_PEAK_THRESHOLD,
        audio_rows=(),
        audio_available=True,
        audio_reason="",
        session_reason="有被接受的媒体会话在播放。",
        window_exe="",
        window_title="",
        window_reason="没有检测到已知播放器进程。",
    )
    base.update(over)
    return D.Report(**base)


# ------------------------------------------------------------------ 渲染


def test_render_lists_every_layer():
    """四层都要出现：判定 / 峰值 / 音频会话 / 窗口标题（缺一层就没法排障）。"""
    text = D.render(_report())
    assert "判定：" in text and "在播" in text
    assert "音频峰值" in text and "0.42" in text
    assert "逐进程音频会话" in text
    assert "播放器窗口标题" in text


def test_render_shows_the_threshold_once():
    """阈值只写一处且带数值：用户报"静音却不唱"时这一行是关键（不新增第二个数字）。"""
    text = D.render(_report(threshold=0.02))
    assert text.count("阈值") == 1
    assert "0.02" in text


def test_render_lists_audio_rows_with_state_mute_and_peak():
    rows = (
        A.AudioSession(pid=1234, exe="cloudmusic.exe", state="active", muted=False, peak=0.31),
        A.AudioSession(pid=5678, exe="chrome.exe", state="inactive", muted=True, peak=0.0),
    )
    text = D.render(_report(audio_rows=rows))
    assert "2 个" in text and "Active 1" in text
    assert "cloudmusic.exe" in text and "mute=no" in text and "0.31" in text
    assert "chrome.exe" in text and "mute=yes" in text


def test_render_reports_zero_sessions_distinctly_from_unavailable():
    """0 个会话（枚举成功）与不可用（读不到）必须写成两句不同的话。"""
    zero = D.render(_report(audio_rows=(), audio_available=True))
    unavailable = D.render(
        _report(audio_rows=(), audio_available=False, audio_reason="缺少 pycaw。")
    )
    assert "0 个" in zero
    assert "不可用" in unavailable and "pycaw" in unavailable


def test_render_reports_missing_peak_as_unreadable():
    text = D.render(
        _report(peak=None, peak_available=False, peak_reason="音频峰值接口不可用。")
    )
    assert "读不到" in text and "音频峰值接口不可用" in text


def test_render_forwards_reasons():
    """判定层的理由原样透出（"为什么不唱"必须在诊断里可读）。"""
    text = D.render(_report(reasons=("在播的会话全部被否决（视频类型）。",)))
    assert "在播的会话全部被否决" in text


def test_render_prints_the_window_track():
    text = D.render(
        _report(window_exe="foobar2000.exe", window_title="晴天", window_artist="周杰伦")
    )
    assert "foobar2000.exe" in text and "晴天" in text and "周杰伦" in text


def test_render_explains_a_missing_window_track():
    text = D.render(_report(window_reason="没有检测到已知播放器进程。"))
    assert "没有检测到已知播放器进程" in text


def test_render_includes_the_collection_error():
    text = D.render(_report(error="采集超时（3 秒）。"))
    assert "采集超时" in text


def test_render_is_pure_and_repeatable():
    report = _report()
    first = D.render(report)
    second = D.render(report)
    assert first == second
    assert report == _report(), "渲染不许改输入"


# ---------------------------------------------------------------- 去隐私


def test_render_hides_local_paths_in_titles():
    """播放器放本地文件时窗口标题带完整路径，而这段文本会被复制出去。"""
    text = D.render(_report(window_title=r"C:\Users\me\Music\x.flac"))
    assert "Users" not in text
    assert "x.flac" in text


def test_render_hides_installation_paths_in_executables():
    text = D.render(
        _report(window_exe=r"C:\Users\me\AppData\Local\Netease\cloudmusic.exe")
    )
    assert "AppData" not in text
    assert "cloudmusic.exe" in text


def test_render_truncates_overlong_titles():
    text = D.render(_report(window_title="歌" * 400))
    assert len(text) < 1200, "超长标题会淹没排障信息"


# ---------------------------------------------------------------- 采集


def test_collect_uses_the_injected_seams():
    """三个来源都可注入：设置页与 CLI 走同一份编排，测试不必碰 COM。"""
    report = D.collect(
        decision_fn=lambda: R.Decision(
            status=R.STATUS_PAUSED,
            audio=R.AUDIO_SILENT,
            session=R.SESSION_PLAYING,
            soft_paused=True,
            reasons=("系统输出没有声音。",),
        ),
        audio_fn=lambda: ((), True, ""),
        window_fn=lambda: ("aimp.exe", "晴天", "周杰伦", ""),
        session_fn=lambda: SimpleNamespace(
            accepted=True, playing=True, reason="有被接受的媒体会话在播放。"
        ),
    )
    assert report.status == R.STATUS_PAUSED
    assert report.audio_state == R.AUDIO_SILENT
    assert report.window_exe == "aimp.exe"
    assert "暂停" in D.render(report)


def test_collect_is_bounded(monkeypatch):
    """底层 COM 卡死时采集必须按时返回并把超时说清楚（不许永久转圈）。"""
    def slow_decision():
        time.sleep(2.0)
        return R.Decision()

    monkeypatch.setattr(D, "COLLECT_TIMEOUT_SECONDS", 0.2)
    started = time.monotonic()
    report = D.collect(decision_fn=slow_decision)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"采集没有按预算返回（{elapsed:.2f}s）"
    assert "超时" in report.error
    assert "超时" in D.render(report)


def test_collect_never_raises_when_a_source_throws():
    """某一层抛异常只能是"这一层没读到"，不能让诊断按钮整个失败。"""
    def boom():
        raise RuntimeError("controller unavailable")

    report = D.collect(decision_fn=boom)
    assert report.error
    assert D.render(report)


def test_collect_marks_unavailable_audio_sessions(monkeypatch):
    report = D.collect(
        decision_fn=lambda: R.Decision(),
        audio_fn=lambda: ((), False, "缺少 pycaw，拿不到逐进程音频会话。"),
        window_fn=lambda: ("", "", "", "没有检测到已知播放器进程。"),
        session_fn=lambda: SimpleNamespace(accepted=None, playing=None, reason=""),
    )
    assert report.audio_available is False
    assert "pycaw" in D.render(report)
