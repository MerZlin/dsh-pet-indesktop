# -*- coding: utf-8 -*-
"""自言自语配图目录里的 GIF 要在气泡里逐帧播放（issue #353）。

回归面：
- (a) 扫描目录时 ``.gif`` 与静态图一视同仁（``list_self_talk_images``）；
- (b) 播放对象是真 ``QMovie``，起播、逐帧、收尾（stop + deleteLater，不留帧定时器）；
- (c) 超大 GIF 被拒并给出可读原因（文件字节 / 帧数 / 边长三条预算）；
- (d) 静态图路径逐字不变（不挂 QMovie、尺寸公式不变、显式 pixmap 直供照旧）。

全部用真 ``QMovie`` + offscreen 平台跑，不 mock Qt：播放行为本身就是要验证的对象。
"""
from __future__ import annotations

import os

import pytest
from PIL import Image
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QMovie, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from pet.speech_bubble import (
    SELF_TALK_GIF_MAX_BYTES,
    SELF_TALK_GIF_MAX_FRAMES,
    SELF_TALK_GIF_MAX_SIDE,
    PetSpeechBubble,
    list_self_talk_images,
)

ANCHOR = QRect(0, 0, 320, 320)


def _get_app():
    return QApplication.instance() or QApplication([])


def _make_gif(path, *, size=(64, 48), frames=3, duration_ms=60):
    """两色交替的 GIF（红/蓝各占整帧），帧数可控。"""
    base = Image.new("P", size, 0)
    base.putpalette([255, 0, 0, 0, 0, 255] + [0] * 762)
    images = []
    for index in range(frames):
        frame = base.copy()
        frame.paste(index % 2, (0, 0, size[0], size[1]))
        images.append(frame)
    images[0].save(
        path,
        save_all=True,
        append_images=images[1:],
        duration=duration_ms,
        loop=0,
    )
    return path


def _make_png(path, *, size=(40, 30), color=(0, 200, 0)):
    Image.new("RGB", size, color).save(path)
    return path


def _wait_until(predicate, timeout_ms: int = 5000, step_ms: int = 10) -> bool:
    """推进事件循环直到 predicate 成立（禁止固定 sleep 猜时序）。"""
    import time as _time

    deadline = _time.monotonic() + timeout_ms / 1000.0
    while _time.monotonic() < deadline:
        if predicate():
            return True
        QTest.qWait(step_ms)
    return bool(predicate())


def _grow_file(path, total_bytes: int) -> None:
    """把有效的 GIF 补零到指定大小：超字节预算的文件现实里就是这样。"""
    data = path.read_bytes()
    path.write_bytes(data + b"\x00" * max(0, total_bytes - len(data)))


# --------------------------------------------------------------- (a) 扫描


def test_self_talk_directory_lists_gif_alongside_stills(tmp_path):
    """配图目录里的 .gif 必须进清单，不被静默跳过。"""
    gif = _make_gif(tmp_path / "animated.gif")
    png = _make_png(tmp_path / "still.png")

    assert list_self_talk_images(str(tmp_path)) == [gif, png]
    # 大小写后缀同样认（Windows 上用户目录里常见 .GIF）
    upper = _make_gif(tmp_path / "UPPER.GIF")
    assert upper in list_self_talk_images(str(tmp_path))


# ------------------------------------------------------- (b) 起播 / 收尾


def test_gif_bubble_plays_movie_not_first_frame(tmp_path):
    """GIF 走 QMovie 逐帧播放，不再把首帧当静态图画。"""
    _get_app()
    gif = _make_gif(tmp_path / "two.gif", frames=4)
    bubble = PetSpeechBubble()

    seen: list[int] = []
    assert bubble.show_image(gif, ANCHOR, 6000, pet_scale=1.0, image_scale=1.0) is True

    movie = bubble._image_movie
    assert isinstance(movie, QMovie), "GIF 必须由 QMovie 播放，而不是静态 QPixmap"
    assert movie.state() == QMovie.MovieState.Running
    movie.frameChanged.connect(seen.append)

    # 帧真的在换：至少观察到两个不同的帧号
    assert _wait_until(lambda: len(set(seen)) >= 2), f"帧没有推进：{seen}"
    assert bubble._source_pixmap.isNull() is False
    # 绘制源与 label 同尺寸（缩放口径与静态图一致，1:1 贴图不再二次采样）
    assert bubble._source_pixmap.size() == bubble.label.size()
    assert bubble._source_pixmap.size().width() <= 220
    # 鱼大小变化触发的 reflow 不能把配图尺寸算漂了
    label_size = bubble.label.size()
    bubble.reflow(ANCHOR, pet_scale=0.8)
    assert bubble.label.size() == label_size
    assert bubble._image_movie is movie
    bubble.dismiss()


def test_gif_movie_is_stopped_and_destroyed_on_hide(tmp_path):
    """气泡收起即 stop() + deleteLater()：不留悬垂 QMovie，也不留帧定时器。"""
    _get_app()
    gif = _make_gif(tmp_path / "two.gif", frames=4)
    bubble = PetSpeechBubble()
    assert bubble.show_image(gif, ANCHOR, 6000, pet_scale=1.0) is True

    movie = bubble._image_movie
    assert isinstance(movie, QMovie)
    seen: list[int] = []
    movie.frameChanged.connect(seen.append)
    assert _wait_until(lambda: len(seen) >= 2)

    bubble.dismiss()
    assert bubble.isVisible() is False
    assert bubble._image_movie is None, "收起后必须摘掉播放对象引用"
    # deleteLater 在事件循环里执行：等它真销毁（C++ 侧没了，帧定时器随之消失）
    assert _wait_until(lambda: not isValid(movie)), "QMovie 未被销毁（deleteLater 未生效）"
    frames_before = len(seen)
    QTest.qWait(200)
    assert len(seen) == frames_before, "播放对象销毁后不应再有帧信号"


def test_gif_movie_is_replaced_when_content_switches(tmp_path):
    """换文本 / 换图都要先收掉上一段动画，避免同一气泡里两段动画抢绘制。"""
    _get_app()
    first = _make_gif(tmp_path / "a.gif", frames=3)
    second = _make_gif(tmp_path / "b.gif", size=(80, 60), frames=3)
    bubble = PetSpeechBubble()

    assert bubble.show_image(first, ANCHOR, 6000) is True
    old = bubble._image_movie
    assert isinstance(old, QMovie)

    # 换成另一张 GIF：旧播放器销毁
    assert bubble.show_image(second, ANCHOR, 6000) is True
    new = bubble._image_movie
    assert isinstance(new, QMovie) and new is not old
    assert _wait_until(lambda: not isValid(old)), "换图时旧的 QMovie 未销毁"

    # 换成文本：动画必须停
    bubble.show_text("换成文字了", ANCHOR, 3000)
    assert bubble._image_movie is None
    assert _wait_until(lambda: not isValid(new)), "切文本时 QMovie 未销毁"
    bubble.dismiss()


# --------------------------------------------------------- (c) 预算与拒绝


def test_oversized_gif_is_rejected_with_reason(tmp_path):
    """超预算的 GIF 必须拒播并给出可读原因，不许把内存吃穿。"""
    _get_app()

    # 帧数超限
    too_many_frames = _make_gif(
        tmp_path / "many.gif", size=(8, 8), frames=SELF_TALK_GIF_MAX_FRAMES + 1)
    bubble = PetSpeechBubble()
    assert bubble.show_image(too_many_frames, ANCHOR, 6000) is False
    assert bubble._image_movie is None
    reason = bubble.last_image_reject_reason()
    assert str(SELF_TALK_GIF_MAX_FRAMES + 1) in reason
    assert str(SELF_TALK_GIF_MAX_FRAMES) in reason
    assert "帧" in reason

    # 文件字节超限（先看 stat：连解码都不该开始）
    huge = _make_gif(tmp_path / "huge.gif", size=(80, 60), frames=3)
    _grow_file(huge, SELF_TALK_GIF_MAX_BYTES + 1024 * 1024)
    assert bubble.show_image(huge, ANCHOR, 6000) is False
    assert bubble._image_movie is None
    reason = bubble.last_image_reject_reason()
    assert "MB" in reason and str(SELF_TALK_GIF_MAX_BYTES // (1024 * 1024)) in reason

    # 边长超限
    wide = _make_gif(tmp_path / "wide.gif", size=(SELF_TALK_GIF_MAX_SIDE + 2, 16), frames=2)
    assert bubble.show_image(wide, ANCHOR, 6000) is False
    assert bubble._image_movie is None
    reason = bubble.last_image_reject_reason()
    assert str(SELF_TALK_GIF_MAX_SIDE) in reason and "px" in reason


def test_rejected_gif_still_reports_success_on_next_valid_image(tmp_path):
    """拒绝原因只在被拒时存在；随后一次正常出图要清掉它，不残留误导。"""
    _get_app()
    huge = _make_gif(tmp_path / "huge.gif", frames=2)
    _grow_file(huge, SELF_TALK_GIF_MAX_BYTES + 1024)
    png = _make_png(tmp_path / "ok.png")
    bubble = PetSpeechBubble()

    assert bubble.show_image(huge, ANCHOR, 6000) is False
    assert bubble.last_image_reject_reason()
    assert bubble.show_image(png, ANCHOR, 6000) is True
    assert bubble.last_image_reject_reason() == ""
    bubble.dismiss()


# ------------------------------------------------------ (d) 静态图回归


def test_static_image_path_is_unchanged(tmp_path):
    """静态图：不挂 QMovie、绘制源仍是解码后的 QPixmap、尺寸公式不变。"""
    _get_app()
    png = _make_png(tmp_path / "still.png", size=(200, 100))
    bubble = PetSpeechBubble()

    assert bubble.show_image(png, ANCHOR, 3000, pet_scale=1.0, image_scale=1.0) is True
    assert bubble._image_movie is None
    assert bubble.last_image_reject_reason() == ""
    expected = QPixmap(str(png))
    assert bubble._source_pixmap.cacheKey() == expected.cacheKey()
    # label 尺寸 = 220x140 盒子内等比（200x100 → 220x110，被高度上限 140 放行）
    assert bubble.label.size() == QSize(220, 110)
    bubble.dismiss()


def test_gif_plays_in_breath_bubble_style(tmp_path):
    """呼吸泡样式的 GIF：帧保持原尺寸交给几何层缩放，播放与收尾同样成立。"""
    _get_app()
    gif = _make_gif(tmp_path / "breath.gif", size=(64, 48), frames=4)
    bubble = PetSpeechBubble(style_id="breath_bubble")

    assert bubble.show_image(gif, ANCHOR, 6000, pet_scale=1.0) is True
    movie = bubble._image_movie
    assert isinstance(movie, QMovie)
    assert movie.state() == QMovie.MovieState.Running
    # 呼吸泡不设缩放尺寸：裁剪路径按原始帧尺寸算，设了会与几何层打架
    assert movie.scaledSize().isValid() is False
    assert bubble._source_pixmap.size() == QSize(64, 48)

    seen: list[int] = []
    movie.frameChanged.connect(seen.append)
    assert _wait_until(lambda: len(set(seen)) >= 2), f"帧没有推进：{seen}"

    bubble.dismiss()
    assert bubble._image_movie is None
    assert _wait_until(lambda: not isValid(movie))


def test_static_image_keeps_pixmap_direct_supply(tmp_path):
    """overlay 拓扑的 pixmap 直供路径不变：给的 pixmap 就是绘制源。"""
    _get_app()
    png = _make_png(tmp_path / "still.png", size=(120, 90))
    supplied = QPixmap(str(png))
    bubble = PetSpeechBubble()

    assert bubble.show_image(
        png, ANCHOR, 3000, pet_scale=1.0, image_scale=1.0, pixmap=supplied) is True
    assert bubble._image_movie is None
    assert bubble._source_pixmap.cacheKey() == supplied.cacheKey()
    bubble.dismiss()


def test_gif_layout_matches_still_of_same_canvas(tmp_path):
    """同一画布尺寸下，GIF 的布局结果必须与静态图逐像素同口径（含热改后重排）。"""
    _get_app()
    gif = _make_gif(tmp_path / "a.gif", size=(64, 48), frames=2)
    png = _make_png(tmp_path / "a.png", size=(64, 48))

    still = PetSpeechBubble()
    assert still.show_image(png, ANCHOR, 3000, image_scale=2.0) is True
    expected = still.label.size()
    still.dismiss()

    bubble = PetSpeechBubble()
    assert bubble.show_image(gif, ANCHOR, 6000, image_scale=2.0) is True
    assert bubble.label.size() == expected

    # 「配图大小」热改后 reflow：GIF 必须像静态图一样跟着变，不能缩不回去
    bubble._image_scale = 1.0
    bubble.reflow(ANCHOR)
    small = PetSpeechBubble()
    assert small.show_image(png, ANCHOR, 3000, image_scale=1.0) is True
    assert bubble.label.size() == small.label.size()
    bubble.dismiss()
    small.dismiss()


def test_gif_ignores_supplied_first_frame_pixmap(tmp_path):
    """overlay 拓扑会给一张首帧 pixmap：GIF 必须无视它、仍然播动画。"""
    _get_app()
    gif = _make_gif(tmp_path / "anim.gif", frames=4)
    first_frame = QPixmap(str(gif))
    assert first_frame.isNull() is False  # 静态解码确实能拿到首帧（这就是旧行为）
    bubble = PetSpeechBubble()

    assert bubble.show_image(
        gif, ANCHOR, 6000, pet_scale=1.0, pixmap=first_frame) is True
    movie = bubble._image_movie
    assert isinstance(movie, QMovie)
    assert movie.state() == QMovie.MovieState.Running
    seen: list[int] = []
    movie.frameChanged.connect(seen.append)
    assert _wait_until(lambda: len(set(seen)) >= 2), f"帧没有推进：{seen}"
    bubble.dismiss()
    assert _wait_until(lambda: not isValid(movie))


def test_corrupt_gif_is_rejected_not_crashing(tmp_path):
    """坏 GIF（截断/非图）不能抛异常：拒播并给原因。"""
    _get_app()
    broken = tmp_path / "broken.gif"
    broken.write_bytes(b"GIF89a" + os.urandom(32))
    bubble = PetSpeechBubble()
    assert bubble.show_image(broken, ANCHOR, 3000) is False
    assert bubble._image_movie is None
    assert bubble.last_image_reject_reason()


def test_gif_playback_uses_no_extra_thread():
    """GIF 播放不许为动画常驻线程：QMovie 的帧定时器跑在 GUI 线程。"""
    _get_app()
    import threading

    before = threading.active_count()
    bubble = PetSpeechBubble()
    bubble.show_text("无图", ANCHOR, 1000)
    QTest.qWait(50)
    assert threading.active_count() == before
    bubble.dismiss()


@pytest.mark.parametrize("suffix", [".gif", ".GIF"])
def test_gif_detection_is_suffix_based(tmp_path, suffix):
    """后缀判定（大小写都要认）——GIF 才走 QMovie 分支。"""
    _get_app()
    path = _make_gif(tmp_path / f"case{suffix}", frames=2)
    bubble = PetSpeechBubble()
    assert bubble.show_image(path, ANCHOR, 3000) is True
    assert isinstance(bubble._image_movie, QMovie)
    bubble.dismiss()
