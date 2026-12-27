# -*- coding: utf-8 -*-
"""帧序列交付的线程亲和性守卫（4.5.0 收口 · frameseq-affinity）。

背景：``pet/frameseq_clip.py`` 的 ``_PrefetchWorker.loaded`` 是 ``QueuedConnection``
（``frameseq_clip.py::FrameSeqClip._on_loaded``），槽 ``_on_loaded`` 必须在 clip 所属线程（GUI）执行；
QPixmap 也只能在 GUI 线程构建。

**观测纪律（本文件的存在理由）**：不许通过"替换/覆写被连接的槽"来观测线程——
本机 PySide6 6.11.2 实测，把 ``_on_loaded`` 换成一个普通函数，或在子类里用
``@Slot`` 覆写它，都会让那条 connect **退化成直连**（回调改在预取线程同步执行）。
按那种手法测出来的"非 GUI 线程"是探针副作用，不是产品行为。因此这里只在
**不是信号接收者**的纯 Python 调用点上观测：

- ``FrameSeqClip._apply``——``_on_loaded`` 体内直接调用它（同一线程），
  并记下直接调用者（断言确实是 ``_on_loaded``）；
- ``frameseq_clip.QPixmap``——模块名绑定即 seam，记录每次 pixmap 构建的线程；
- ``frameseq_clip.QImage``——记录解码发生在哪条线程（证明跨线程路径真的跨线程）。
"""
from __future__ import annotations

import json
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication

from pet import frameseq_clip as frameseq_clip_mod
from pet import frameseq_provision
from pet.frameseq_clip import FrameSeqClip

app = QApplication.instance() or QApplication([])

GUI_IDENT = threading.get_ident()


def _pump_until(cond, timeout_s=10.0):
    """事件泵：queued 交付需要事件循环（宽预算，不赌固定 sleep）。"""
    t0 = time.monotonic()
    while not cond():
        QApplication.processEvents()
        if time.monotonic() - t0 > timeout_s:
            raise AssertionError("事件泵超时：异步交付未到达")
        time.sleep(0.005)


def _make_frames(dir_path: Path, count: int = 6, size: tuple[int, int] = (32, 24)) -> None:
    """Qt 现场生成 count 帧带 alpha 的 webp + meta.json（与本目录既有夹具同口径）。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    w, h = size
    for i in range(count):
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        for y in range(4):
            for x in range(4):
                img.setPixel(x, y, (0xFF << 24) | ((i * 40) << 16) | 0x3366)
        assert img.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp", 100)
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "source": "x.webm", "frames": count,
                    "encoder": frameseq_provision.ENCODER_DESC}),
        encoding="utf-8")


class _ApplyObserver:
    """观测 ``_apply``：谁（哪条线程）上屏、直接调用者是谁。"""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._orig = FrameSeqClip._apply

    def __enter__(self):
        rows = self.rows
        orig = self._orig

        def _apply(self, img, frame):
            import sys

            caller = sys._getframe(1).f_code.co_name
            rows.append({"ident": threading.get_ident(), "caller": caller,
                         "frame": frame})
            return orig(self, img, frame)

        FrameSeqClip._apply = _apply
        return self

    def __exit__(self, *exc):
        FrameSeqClip._apply = self._orig
        return False

    def from_loader(self) -> list[dict]:
        return [r for r in self.rows if r["caller"] == "_on_loaded"]


class _ThreadRecorder:
    """记录某次调用的线程（``QImage`` / ``QPixmap`` 的模块名绑定替身）。"""

    def __init__(self) -> None:
        self.idents: list[int] = []


@pytest.fixture
def decode_threads(monkeypatch, tmp_path):
    """``frameseq_clip.QImage`` 替身：记录解码线程，禁用帧复用层（否则命中就不解）。"""
    rec = _ThreadRecorder()
    orig = frameseq_clip_mod.QImage
    scope = os.path.normcase(str(tmp_path))

    def _load(path):
        if os.path.normcase(str(path)).startswith(scope):
            rec.idents.append(threading.get_ident())
        return orig(path)

    monkeypatch.setattr(frameseq_clip_mod, "QImage", _load)
    monkeypatch.setattr(frameseq_clip_mod.frame_cache, "ENABLED", False)
    frameseq_clip_mod.frame_cache.clear()
    return rec


@pytest.fixture
def pixmap_threads(monkeypatch):
    """``frameseq_clip.QPixmap`` 替身：记录每一次 pixmap 构建的线程。"""
    rec = _ThreadRecorder()
    orig_from_image = QPixmap.fromImage

    class _Spy:
        @staticmethod
        def fromImage(image):                 # noqa: N802 - Qt 命名
            rec.idents.append(threading.get_ident())
            return orig_from_image(image)

    monkeypatch.setattr(frameseq_clip_mod, "QPixmap", _Spy)
    return rec


def test_prefetch_delivery_commits_display_on_gui_thread(tmp_path, decode_threads):
    """``loaded`` 的 QueuedConnection 必须真的成立：``_on_loaded`` 在 GUI 线程执行。

    观测点选 ``_apply``（``_on_loaded`` 的直接调用），因此不替换信号接收者，
    也就不会改变连接语义。若哪天 connect 被改成直连（或 ``_on_loaded`` 被换成
    普通函数），``_apply`` 就会出现在预取线程上——本用例随即变红。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=6)
    clip = FrameSeqClip(d)
    hits: list[int] = []
    clip.frameChanged.connect(hits.append)
    obs = _ApplyObserver()
    try:
        assert clip.thread() is app.thread(), "clip 的线程亲和必须是 GUI 线程"
        with obs:
            assert clip.start() is True
            _pump_until(lambda: len(hits) >= 4)

        loader_rows = obs.from_loader()
        assert loader_rows, "没有任何一次 _on_loaded → _apply（交付链没跑起来）"
        off_gui = [r for r in loader_rows if r["ident"] != GUI_IDENT]
        assert not off_gui, (
            "loaded 交付在非 GUI 线程完成了上屏——QueuedConnection 语义不成立："
            f"{off_gui[:3]}（rows={loader_rows[:6]}）")
        # 前提校验：本次交付确实走了跨线程解码，否则"线程相同"是废话
        assert decode_threads.idents, "本次没有发生解码（帧复用层没关？）"
        assert any(i != GUI_IDENT for i in decode_threads.idents), \
            f"解码没有发生在后台线程：{decode_threads.idents}"
        assert clip.currentImage() is not None
    finally:
        clip.close()


def test_warm_commit_lands_on_gui_thread(tmp_path):
    """同一族的第二条 queued 连接：后台预热线程解出的帧 0 由 GUI 线程提交。

    观测点 ``_commit_warm_first_frame`` 本身就是接收者，所以不能替换它——改为
    在 ``_apply`` 上认调用者：提交成功即意味着 ``_apply(..., 0)`` 的调用者
    是 ``_commit_warm_first_frame`` 且线程是 GUI。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=4)
    clip = FrameSeqClip(d)
    obs = _ApplyObserver()
    try:
        worker = threading.Thread(target=clip.warm_first_frame, daemon=True)
        with obs:
            worker.start()
            worker.join(10.0)
            assert not worker.is_alive()
            _pump_until(lambda: clip._img_frame == 0)
        commits = [r for r in obs.rows if r["caller"] == "_commit_warm_first_frame"]
        assert commits, f"预热提交没有落地：{obs.rows}"
        assert all(r["ident"] == GUI_IDENT for r in commits), \
            f"预热提交在非 GUI 线程执行：{commits}"
    finally:
        clip.close()


def test_no_pixmap_is_built_off_gui_thread_during_cross_thread_load(
        tmp_path, decode_threads, pixmap_threads):
    """QPixmap 只能在 GUI 线程构建：真实跨线程加载期间一次都不许破例。

    非空洞性由两条断言保证：① 交付链真的跑了（有解码、有上屏）；② GUI 侧
    消费者 ``currentPixmap()`` 真的建了 pixmap（记录非空）。
    """
    d = tmp_path / "clip"
    _make_frames(d, count=6)
    clip = FrameSeqClip(d)
    hits: list[int] = []
    clip.frameChanged.connect(hits.append)
    try:
        assert clip.start() is True
        _pump_until(lambda: len(hits) >= 4)
        pm = clip.currentPixmap()
        assert pm is not None and not pm.isNull()
        assert pixmap_threads.idents, "本次没有构建过 pixmap（用例空洞）"
        off_gui = [i for i in pixmap_threads.idents if i != GUI_IDENT]
        assert not off_gui, \
            f"非 GUI 线程构建了 QPixmap：{pixmap_threads.idents}"
        assert any(i != GUI_IDENT for i in decode_threads.idents), \
            "解码没走后台线程：跨线程前提不成立"
    finally:
        clip.close()
