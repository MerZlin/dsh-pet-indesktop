# -*- coding: utf-8 -*-
"""后台预热批次的 clip 创建必须落在 GUI 线程（4.5.0 收口 warmclips-affinity）。

回归背景：``MovieLibrary._warm_clips`` 的旧 docstring 写"调用方需保证 clip 已在
主线程创建"，而它唯一的调用方 ``_warm_all_meta_background`` 跑在
``threading.Thread`` 上并在其中调 ``movie()``。QObject 亲和绑定**构造线程**，
在没有事件循环的线程上建出的 clip 会永久静帧且零日志：帧回调 0 次、
``currentImage()`` 恒 None、看门狗（QTimer 同属那条线程）也不介入。

今天到达那里的名字通常已被 ``_register_high_priority`` 在建库时预建，但
``movie(allow_swap=True)``（``PetSprite.bind_clip`` 的后端换代路径）会
``_retire_clip → _movies.pop → 新建 → 赋值``；后台批次恰好落在 pop 与赋值之间
就会在后台线程建出 clip 并**覆盖**缓存 —— 用户下一次点这个动画就是永久静帧，
且一行日志都没有。两条用例分别钉住：
1. 接缝契约：``_warm_clips`` 遇到还没建的 clip，必须回 GUI 线程建再预热；
2. 真实换代路径：``allow_swap`` 换代与后台批次交错后，缓存里绝不能是
   非 GUI 线程亲和的 clip。

观测纪律（与 ``tests/test_frameseq_clip_delivery_thread.py`` 同款）：不用替换或
覆写被连接的 Qt 槽来测线程归属——那会改变 PySide6 的连接语义。本文件只用
"记录构造线程的子类"（构造内容与构造线程都不变）与 ``QObject.thread()``。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

import pet.frameseq_clip as frameseq_clip_mod
from pet.frameseq_clip import FrameSeqClip
from pet.library import MovieLibrary
from tests.test_library_sourceless import _sourceless_pack

#: idle 分类 = 低优先级：建库时**不**预建，正好是"预热批次遇到还没建的 clip"的形态
CLIP = "待机"


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


class _RecordingFrameSeqClip(FrameSeqClip):
    """真 FrameSeqClip + 记录构造线程与首帧预热（不替换任何 Qt 槽）。"""

    constructed_on: list[threading.Thread] = []
    warmed_on: list[threading.Thread] = []

    def __init__(self, *args, **kwargs):
        type(self).constructed_on.append(threading.current_thread())
        super().__init__(*args, **kwargs)

    def warm_first_frame(self) -> None:
        type(self).warmed_on.append(threading.current_thread())
        super().warm_first_frame()


def _reset_records() -> None:
    _RecordingFrameSeqClip.constructed_on = []
    _RecordingFrameSeqClip.warmed_on = []


def _make_lib(tmp_path: Path, *, prewarm: bool = True) -> MovieLibrary:
    """素材库夹具。

    ``prewarm`` 默认**开**：``_on_clips_missing`` 在创建 clip 之前会复核预热总开关
    （P2-03），总开关关着的库本就不该替预热批次建 clip。本文件的接缝用例测的是
    线程归属与"缺就回 GUI 建"，所以必须让总开关是开的，否则测到的是闸门而不是接缝。
    """
    root = _sourceless_pack(tmp_path)
    return MovieLibrary(character_id="shenshen", asset_dir=root / "videos",
                        prewarm_enabled=prewarm)


def _pump_until(app, predicate, timeout: float = 30.0) -> bool:
    """GUI 线程泵事件直到 predicate 成立（宽预算：CI 慢 runner 是本地数倍慢）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


# ---------------------------------------------------------------- ① 接缝契约
def test_warm_clips_creates_missing_clip_on_gui_thread(tmp_path, app, monkeypatch):
    """后台线程调 _warm_clips：缺的 clip 必须回 GUI 线程建，且真的被预热。"""
    _reset_records()
    monkeypatch.setattr(frameseq_clip_mod, "FrameSeqClip", _RecordingFrameSeqClip)
    lib = _make_lib(tmp_path)
    try:
        assert CLIP not in lib._movies, "前置：低优先级 clip 建库时不得被预建"

        worker = threading.Thread(target=lambda: lib._warm_clips([CLIP], workers=1),
                                  name="test-warm-clips-bg")
        worker.start()
        worker.join(10.0)
        assert not worker.is_alive()

        assert _pump_until(app, lambda: bool(_RecordingFrameSeqClip.warmed_on)), (
            "缺的 clip 建好后必须真的跑预热（不许静默丢弃）")

        clip = lib._movies.get(CLIP)
        assert clip is not None, "缺的 clip 必须被建出来"
        assert _RecordingFrameSeqClip.constructed_on, "记录器必须真的观测到构造（防空洞）"
        off_gui = [t.name for t in _RecordingFrameSeqClip.constructed_on
                   if t is not threading.main_thread()]
        assert not off_gui, (
            f"clip 在非 GUI 线程被构造：{off_gui}——QObject 亲和绑定构造线程，"
            "那条线程没有事件循环，交付/看门狗都不会派发（永久静帧且零日志）")
        assert clip.thread() == app.thread(), (
            "缓存里的 clip 必须亲和 GUI 线程")
    finally:
        lib.shutdown()
        app.processEvents()


# ---------------------------------------------------------------- ② 换代竞态
def test_bind_swap_race_never_caches_foreign_thread_clip(tmp_path, app, monkeypatch):
    """``movie(allow_swap=True)`` 换代与后台预热批次交错后，缓存必须是 GUI clip。

    窗口用两个闸门拉成确定性交错（闸门只延迟 ``FrameSeqClip.__init__`` 的返回，
    构造线程与构造内容都不变）：
      ① GUI 线程换代：pop 掉名字 → 进入构造 → 闸门 A 停住
      ② 后台线程 ``_warm_clips``：看到名字不在 ``_movies`` → 也来建
      ③ 放行 GUI（先赋值）；④ 放行后台（旧代码在这里**覆盖**成后台线程的 clip）
    """
    _reset_records()
    monkeypatch.setattr(frameseq_clip_mod, "FrameSeqClip", _RecordingFrameSeqClip)
    lib = _make_lib(tmp_path)
    gates: dict[int, tuple[threading.Event, threading.Event]] = {}
    gate_lock = threading.Lock()
    real_cls = _RecordingFrameSeqClip

    class _Gated(real_cls):
        def __init__(self, *args, **kwargs):
            with gate_lock:
                gate = gates.get(threading.get_ident())
            if gate is not None:
                entered, release = gate
                entered.set()
                release.wait(15.0)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(frameseq_clip_mod, "FrameSeqClip", _Gated)
    try:
        lib.movie(CLIP)          # 建库路径上不存在（低优先级），这里显式建一次当"旧 clip"
        old = lib._movies[CLIP]
        assert old.thread() == app.thread()

        # 让"该用哪个后端"的身份变掉 = 生产里 rescan_frameseq 采纳新世代
        # （它就地重填 _frameseq_dirs；这里同构地换一个目录）
        other = tmp_path / "chars" / "shenshen" / "anim" / "idle" / "待机-新世代"
        other.mkdir(parents=True, exist_ok=True)
        for src in Path(old._dir).glob("*"):
            (other / src.name).write_bytes(src.read_bytes())
        lib._frameseq_dirs[CLIP] = other

        entered_gui, release_gui = threading.Event(), threading.Event()
        entered_bg, release_bg = threading.Event(), threading.Event()
        with gate_lock:
            gates[threading.get_ident()] = (entered_gui, release_gui)

        done = threading.Event()

        def bg_actor() -> None:
            try:
                with gate_lock:
                    gates[threading.get_ident()] = (entered_bg, release_bg)
                lib._warm_clips([CLIP], workers=1)
            finally:
                done.set()

        def helper() -> None:
            entered_gui.wait(10.0)
            threading.Thread(target=bg_actor, daemon=True,
                             name="test-swap-race-bg").start()
            entered_bg.wait(0.35)   # 修复后不会再构造 → 有界等一下就继续
            release_gui.set()       # GUI 先赋值
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and CLIP not in lib._movies:
                time.sleep(0.005)
            release_bg.set()        # 后台最后赋值（旧代码在这里覆盖）

        h = threading.Thread(target=helper, daemon=True)
        h.start()
        lib.movie(CLIP, allow_swap=True)   # GUI 线程：真实 bind_clip 换代路径
        h.join(20.0)
        done.wait(20.0)

        # 修复后：缺 clip 的创建被排回 GUI 线程，排队事件在 GUI 线程落地
        _pump_until(app, lambda: CLIP in lib._movies, timeout=5.0)

        final = lib._movies[CLIP]
        off_gui = [t.name for t in _RecordingFrameSeqClip.constructed_on
                   if t is not threading.main_thread()]
        assert not off_gui, (
            f"换代窗口里 clip 在非 GUI 线程被构造：{off_gui}——它会覆盖缓存，"
            "用户下一次点这个动画就是永久静帧")
        assert final.thread() == app.thread(), "缓存里的 clip 必须亲和 GUI 线程"
        assert final is not old, "换代必须真的换了 clip"
    finally:
        lib.shutdown()
        app.processEvents()


# ---------------------------------------------------------------- ③ 迟到请求复核
def _make_lib_prewarm(tmp_path: Path, *, prewarm: bool) -> MovieLibrary:
    return _make_lib(tmp_path, prewarm=prewarm)


def _emit_missing(lib: MovieLibrary, name: str, **kwargs) -> None:
    """后台线程按 ``_warm_clips`` 的真实形态投递"缺 clip"请求（不 pump 事件）。"""
    worker = threading.Thread(
        target=lambda: lib._warm_clips([name], workers=1, **kwargs),
        name="test-late-missing-request")
    worker.start()
    worker.join(10.0)
    assert not worker.is_alive()


def test_late_missing_request_after_pause_resume_creates_no_clip(tmp_path, app):
    """pause→resume 之后才出队的旧请求，不许先在 GUI 线程把 clip 建出来。

    缺陷形态：``_on_clips_missing`` 只查 ``shutdown/paused``。请求在隐藏**之前**
    就 emit 出去了，排到 GUI 线程时窗口已经恢复显示（``_warm_paused`` 又变回
    False），于是旧批次先建 clip、进 worker 才发现自己已换代被取消——白建对象、
    白占缓存，且这批素材可能属于旧角色。
    """
    lib = _make_lib_prewarm(tmp_path, prewarm=True)
    try:
        assert CLIP not in lib._movies, "前置：低优先级 clip 建库时不得被预建"
        _emit_missing(lib, CLIP, generation=lib._warm_generation)
        lib.pause_warm()       # 隐藏：换代 + 暂停
        lib.resume_warm()      # 恢复：_warm_paused=False，但代次已经前进

        assert not _pump_until(app, lambda: CLIP in lib._movies, timeout=1.0), (
            "pause→resume 之后迟到的旧代次请求不许建 clip（创建前必须复核代次）")

        # 阳性对照：同一条信号通路上的**有效**请求照常建，证明上一条不是"路断了"
        _emit_missing(lib, CLIP, generation=lib._warm_generation)
        assert _pump_until(app, lambda: CLIP in lib._movies, timeout=10.0), (
            "有效请求必须照常补齐 clip（门不能关死）")
    finally:
        lib.shutdown()
        app.processEvents()


def test_late_missing_request_dropped_when_prewarm_switch_is_off(tmp_path, app):
    """预热总开关关着时，迟到的补建请求一律丢弃（不许偷偷把 clip 建出来）。"""
    lib = _make_lib_prewarm(tmp_path, prewarm=False)
    try:
        _emit_missing(lib, CLIP, generation=lib._warm_generation)
        assert not _pump_until(app, lambda: CLIP in lib._movies, timeout=1.0), (
            "预热总开关关闭时不许创建 clip（总开关是独立于暂停的第二道闸）")

        lib.set_prewarm_enabled(True)
        _emit_missing(lib, CLIP, generation=lib._warm_generation)
        assert _pump_until(app, lambda: CLIP in lib._movies, timeout=10.0)
    finally:
        lib.shutdown()
        app.processEvents()


def test_late_missing_request_dropped_when_batch_already_cancelled(tmp_path, app):
    """批次自带的作废判据（``cancelled``）在创建之前就要问一次。"""
    lib = _make_lib_prewarm(tmp_path, prewarm=True)
    try:
        _emit_missing(lib, CLIP, generation=lib._warm_generation,
                      cancelled=lambda: True)
        assert not _pump_until(app, lambda: CLIP in lib._movies, timeout=1.0), (
            "cancelled() 已成立的请求不许建 clip")

        _emit_missing(lib, CLIP, generation=lib._warm_generation,
                      cancelled=lambda: False)
        assert _pump_until(app, lambda: CLIP in lib._movies, timeout=10.0)
    finally:
        lib.shutdown()
        app.processEvents()
