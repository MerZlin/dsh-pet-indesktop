"""PetCore 降帧播放在真实 Qt 事件循环里保持原动画时长。"""

import json
import time
from pathlib import Path
from threading import Event

from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from petcore.media.codecs import frameseq_provision
from petcore.media.codecs.frameseq_clip import FrameSeqClip

app = QApplication.instance() or QApplication([])


def _pump_until(cond, timeout_s=10.0):
    """事件泵：等到 cond 为真（异步预取交付经 queued 信号，需要事件循环）。"""
    t0 = time.monotonic()
    while not cond():
        QApplication.processEvents()
        if time.monotonic() - t0 > timeout_s:
            raise AssertionError("事件泵超时：异步交付未到达")
        time.sleep(0.005)


def _make_frames(dir_path: Path, count: int = 4, size: tuple[int, int] = (32, 24)) -> None:
    """Qt 现场生成 count 帧带 alpha 图案的 webp + meta.json。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    w, h = size
    for i in range(count):
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        # 左上 4x4 不透明块（颜色随帧号变），其余透明——验证 alpha 与帧区分
        for y in range(4):
            for x in range(4):
                img.setPixel(x, y, (0xFF << 24) | ((i * 60) << 16) | 0x3366)
        assert img.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp", 100)
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "source": "x.webm", "frames": count,
                    # 采纳闸门要求 encoder 与该目录档位一致（这里的夹具是热集 clip）
                    "encoder": frameseq_provision.ENCODER_DESC}),
        encoding="utf-8")


def test_delayed_worker_retirement_keeps_current_clip_alive(tmp_path):
    """等旧 worker 被真实销毁后再派发它的通知，当前播放器仍应可用。"""
    frames = tmp_path / "retirement"
    _make_frames(frames)
    clip = FrameSeqClip(frames)
    old = clip._worker
    destroyed = Event()
    old.destroyed.connect(destroyed.set, Qt.ConnectionType.DirectConnection)
    try:
        clip._revive_prefetch_worker()
        assert QMetaObject.invokeMethod(old, "retire", Qt.ConnectionType.QueuedConnection)
        assert destroyed.wait(15), "old worker did not retire"
        QCoreApplication.sendPostedEvents(clip, QEvent.Type.MetaCall)
        assert not clip._drained, "a stale acknowledgement released a live clip"
    finally:
        clip.close()
    _pump_until(lambda: clip._drained, timeout_s=15.0)


def test_frame_divisor_skips_frames_and_keeps_duration(tmp_path):
    """闲置降帧：divisor=2 时每拍前进 2 帧、间隔 ×2（帧数减半、时长不变）。"""
    d = tmp_path / "clip"
    _make_frames(d, count=6)
    clip = FrameSeqClip(d)
    frames, done = [], []
    clip.frameChanged.connect(frames.append)
    clip.finished.connect(lambda: done.append(1))
    try:
        base = round(1000.0 / 24.0)
        clip.set_frame_divisor(2)
        assert clip._interval_ms() == base * 2
        clip.start()
        clip._timer.stop()
        _pump_until(lambda: frames == [0])
        clip._advance()
        _pump_until(lambda: frames == [0, 2])
        clip._advance()
        _pump_until(lambda: frames == [0, 2, 4])
        clip._advance()  # 6 >= 6：越末 finished
        assert done == [1]
        # 运行中改除数：停表后立即落地新间隔（在跑时排到下一拍）。
        assert clip.start() is True
        clip._timer.stop()
        clip.set_frame_divisor(1)
        assert clip._interval_ms() == base
        assert clip._timer.interval() == base
    finally:
        clip.close()
