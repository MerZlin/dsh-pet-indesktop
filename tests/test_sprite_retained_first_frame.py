# -*- coding: utf-8 -*-
"""#373/#378：帧序列 clip 圈末重绑时「帧号 0 + 上一圈末帧」的伪签名（offscreen）。

``frameseq_clip.start()`` 有意**不清显示槽**（清掉会让桌宠在帧 0 到货前取不到
帧、整块区域闪消失一瞬），于是 ``start()`` 之后的一小段窗口里 clip 自报
``currentFrameNumber() == 0`` 而 ``currentImage()`` 还是上一圈末帧
（实测：``_cur == 0`` / ``_img_frame == 240`` / ``currentImage()`` 是同一个对象）。
``PetSprite._rebuild_pixmap`` 的签名只含 ``(clip, 帧号, 镜像, 缩放, DPR)``：
落在这个窗口里的一次重绘会把旧末帧按帧号 0 盖章，真帧 0 到货时签名已相同 →
快路径跳过重建 → **每圈第 0 帧被上一圈末帧顶替**（实跑实证：末帧多停一拍，
随后直接跳到帧 1）。用户可见：#373「环缝处一边的尾巴还没消失、另一边的就出现」
与切到播过的动画时首帧还是上次的结束姿势；#378「同一只宠在不同动画间身体尺寸
变来变去」（被顶替的末帧常常是蹲/伸懒腰等不同体型姿势）。

产品路径：idle 圈末 ``_idle_tail_done`` → ``_enter_idle`` → ``_pick`` 在单条
idle 素材时回落到同一条 → ``_bind_with_gen`` → ``sprite.bind_clip(同名)``；
``bind_clip`` 对已有显示槽的 clip 不 ``jumpToFrame(0)``，因此必然踩中该窗口。

契约（本文件逐条钉住）：
1. 真帧 0 到货后必须上屏（不得被伪签名吞掉）；
2. 帧 0 到货前仍显示上一圈末帧——反闪烁语义不变，绝不能变成透明；
3. 交付的还是**同一张图**时不得凭空重建；而缩放/DPR 变化
   （``_invalidate_frames``，V-10/D2）必须照旧重建，不受本闸门影响。

纪律（AGENTS.md 时序测试）：全部同步直调，不起 QTimer、不 sleep；帧交付用
显式 ``deliver``（＝ ``frameseq_clip._on_loaded`` 的 ``frameChanged``），
"画出来是什么颜色"走真实 ``PetSprite.paint`` + 真实 QPainter。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

CANVAS_W, CANVAS_H = 640, 360
#: 帧号 → 颜色（每帧各自的纯色，画到屏幕上一读就知道是哪一帧）
FRAME_COLOURS = (QColor(255, 0, 0), QColor(0, 255, 0), QColor(0, 0, 255))


class RetainedSlotClip(QObject):
    """忠实重放 ``frameseq_clip.start()`` 的显示槽语义（接口对齐真 clip）。

    - ``start()``：帧号归 0，**显示槽不动**（真 clip 注释：清空会让 sprite.paint
      取不到帧、区域画透明 = 桌宠闪消失一瞬）；帧 0 由 worker 异步交付；
    - ``deliver(i)``：worker 交付源帧 i（= ``_on_loaded`` 的 ``_apply`` +
      ``frameChanged``）；
    - ``displayedFrameNumber()``：显示槽里那张源帧的帧号（真
      ``FrameSeqClip.displayedFrameNumber`` 的 ``_img_frame``）——与
      ``currentFrameNumber()``（播放位置 ``_cur``）是两件事，``start()`` 之后
      二者会短暂不一致，这正是「帧号 0 + 上一圈末帧」窗口的定义。
    """

    frameChanged = Signal(int)

    def __init__(self, frames: int = len(FRAME_COLOURS),
                 colours: tuple = FRAME_COLOURS) -> None:
        super().__init__()
        self._frames = frames
        self._index = 0
        self._images = {}
        for i in range(frames):
            image = QImage(CANVAS_W, CANVAS_H, QImage.Format.Format_ARGB32)
            image.fill(colours[i % len(colours)])
            self._images[i] = image
        self._shown = self._images[0]
        self._shown_frame = 0
        self.start_count = 0

    def frameCount(self) -> int:
        return self._frames

    def currentFrameNumber(self) -> int:
        return self._index

    def displayedFrameNumber(self) -> int:
        return self._shown_frame

    def currentImage(self) -> QImage:
        return self._shown

    def start(self) -> bool:
        self.start_count += 1
        self._index = 0                 # frameseq_clip.start(): self._cur = 0
        return True                     # 显示槽保留上一圈末帧，等真帧 0 到货

    def stop(self) -> None:
        pass

    def deliver(self, index: int) -> None:
        self._index = index
        self._shown = self._images[index]
        self._shown_frame = index
        self.frameChanged.emit(index)

    def jumpToFrame(self, _index):
        """ClipProtocol 核心成员：替身不做真实跳帧，接受即成功。"""
        return True

    def set_playback_speed(self, speed):
        """ClipProtocol 核心成员：记下倍率，替身不改变帧交付节拍。"""
        self.playback_speed = float(speed)


class FakeLibrary:
    """轻量库协议：movie(名字) 恒返回同一条 clip（单条 idle 素材的真实情形）。"""

    no_mirror: set = frozenset()
    move_strides: dict = {}
    move_curves: dict = {}

    def __init__(self, clip) -> None:
        self._clip = clip

    def movie(self, name, **_kw):
        return self._clip


def _make_sprite() -> tuple[PetSprite, RetainedSlotClip]:
    clip = RetainedSlotClip()
    sprite = PetSprite(FakeLibrary(clip), pos=QPointF(0, 0), scale=1.0)
    assert sprite.bind_clip("idle") is True
    return sprite, clip


def _drawn_colour(sprite: PetSprite) -> QColor:
    """真实 paint 到一张画布上，读中心像素（用户实际看到的那一帧）。

    R3：帧准备在 worker 线程里做，这里先把"待准备的那一帧"**就地结算**——异步只
    改变"什么时候画出来"，不改变"该画哪一张"，所以断言口径不变。
    """
    sprite.flush_prep()
    canvas = QImage(200, 200, QImage.Format.Format_ARGB32)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    try:
        sprite.paint(painter)
    finally:
        painter.end()
    return canvas.pixelColor(100, 100)


def _play_to_last_frame(sprite: PetSprite, clip: RetainedSlotClip) -> None:
    """先把这条 clip 播到末帧（= 上一圈已经播过它，显示槽停在末帧）。"""
    last = len(FRAME_COLOURS) - 1
    clip.deliver(last)
    assert _drawn_colour(sprite) == FRAME_COLOURS[last]


# ---------------------------------------------------------------- 1. 核心反例
def test_true_frame_zero_reaches_the_screen_after_loop_rebind():
    """圈末同名重绑：帧 0 到货前的一次重绘不得把旧末帧按帧号 0 盖章。

    旧代码在这里红：``bind_clip`` 后 ``_frame_sig = None`` 只保证**一次**重建，
    而这次重建恰好落在「帧号已归 0、显示槽还是末帧」的窗口里 → 盖章成帧号 0；
    真帧 0 到货时签名相同 → 快路径跳过 → 帧 0 永不上屏。
    """
    sprite, clip = _make_sprite()
    _play_to_last_frame(sprite, clip)

    # 圈末重绑（真实产品路径：_enter_idle → _bind_with_gen → bind_clip 同名）
    assert sprite.bind_clip("idle") is True
    assert clip.currentFrameNumber() == 0
    # 帧 0 到货前的一次重绘：仍在显示上一圈末帧（反闪烁语义，见契约 2）
    assert _drawn_colour(sprite) == FRAME_COLOURS[2]

    clip.deliver(0)                     # 真帧 0 到货
    assert _drawn_colour(sprite) == FRAME_COLOURS[0]


def test_true_frame_zero_reaches_the_screen_when_switching_back_to_a_played_clip():
    """切回一条播过的 clip：首帧必须是它自己的帧 0，不是上次的结束姿势。

    #378 的观感来源之一：被顶替的末帧常常是另一个体型（蹲下/伸懒腰），于是
    「切换动画时身体尺寸变来变去」。
    """
    clip = RetainedSlotClip()
    library = FakeLibrary(clip)
    sprite = PetSprite(library, pos=QPointF(0, 0), scale=1.0)
    assert sprite.bind_clip("idle") is True
    clip.deliver(2)
    assert _drawn_colour(sprite) == FRAME_COLOURS[2]

    # 切走再切回（库缓存里是同一条 clip，显示槽仍是上次的末帧）
    assert sprite.bind_clip("idle") is True
    assert _drawn_colour(sprite) == FRAME_COLOURS[2]   # 到货前仍显示旧帧
    clip.deliver(0)
    assert _drawn_colour(sprite) == FRAME_COLOURS[0]


# ---------------------------------------------------------------- 2/3. 反闪烁与不误伤
def test_retained_last_frame_still_drawn_before_frame_zero_arrives():
    """契约 2：帧 0 到货前**不许**画成透明（那是"桌宠闪消失一瞬"）。"""
    sprite, clip = _make_sprite()
    _play_to_last_frame(sprite, clip)
    assert sprite.bind_clip("idle") is True
    colour = _drawn_colour(sprite)
    assert colour.alpha() == 255
    assert colour == FRAME_COLOURS[2]


def test_scale_change_rebuilds_even_though_the_source_image_is_unchanged():
    """契约 3：同一张源图 + 缩放变化仍必须重建（V-10/D2 的唯一作废入口）。

    这条用例守的是本修复的副作用面：闸门按「源图对象同一性」判"不是新帧"，
    绝不能在 ``scale``/DPR 变化时把重建一起挡掉。
    """
    sprite, _clip = _make_sprite()
    sprite._rebuild_pixmap()
    before = sprite._pixmap
    assert before is not None

    sprite.scale = 0.5
    assert sprite._pixmap is not None and sprite._pixmap is not before
    assert sprite._pixmap.width() == round(CANVAS_W * 0.5)

    sprite.set_dpr(1.5)
    assert sprite._pixmap.width() == round(CANVAS_W * 0.5 * 1.5)


# ---------------------------------------------------------------- 4. A→B→A
#: 第二条 clip 的调色板（与 FRAME_COLOURS 不相交：读一次像素就知道画的是谁的哪一帧）
CLIP_B_COLOURS = (QColor(255, 255, 0), QColor(0, 255, 255), QColor(255, 0, 255))
#: A 的末帧（蓝）/ B 的末帧（洋红）
CLIP_A_LAST = FRAME_COLOURS[2]
CLIP_B_LAST = CLIP_B_COLOURS[2]


class TwoClipLibrary:
    """两个**不同** clip 的库：A→B→A 必须真的经过 B。

    旧的 "switching back" 用例两次都绑同一个 ``idle``，只覆盖了同名重绑，
    证明不了「上次记录的源图来自另一条 clip」这一路径。
    """

    no_mirror: set = frozenset()
    move_strides: dict = {}
    move_curves: dict = {}

    def __init__(self, clips: dict) -> None:
        self._clips = clips

    def movie(self, name, **_kw):
        return self._clips[name]


class NoSlotInfoClip(RetainedSlotClip):
    """不自报显示槽帧号的 clip（WebM/Gif 一类后端）：sprite 只能退回源图身份。"""

    displayedFrameNumber = None          # 属性在但不可调用 → 走回退判据


def _two_clip_sprite():
    clip_a = RetainedSlotClip()
    clip_b = RetainedSlotClip(colours=CLIP_B_COLOURS)
    sprite = PetSprite(TwoClipLibrary({"idle": clip_a, "run": clip_b}),
                       pos=QPointF(0, 0), scale=1.0)
    return sprite, clip_a, clip_b


def _play_a_then_b_back_to_a(sprite, clip_a, clip_b) -> None:
    """真走 A→B→A：A 播到末帧 → 换 B 播到末帧 → 换回 A（A 的槽还停在自末帧）。"""
    last = len(FRAME_COLOURS) - 1
    assert sprite.bind_clip("idle") is True
    clip_a.deliver(last)
    assert _drawn_colour(sprite) == CLIP_A_LAST

    assert sprite.bind_clip("run") is True
    clip_b.deliver(last)
    assert _drawn_colour(sprite) == CLIP_B_LAST

    assert sprite.bind_clip("idle") is True       # 回到 A：start() 只把帧号归 0
    assert clip_a.currentFrameNumber() == 0
    assert clip_a.displayedFrameNumber() == last  # 显示槽仍是 A 上次停下的末帧


def test_switching_back_between_clips_keeps_the_screen_until_a_real_frame_arrives():
    """A→B→A：第三绑后的重绘不得把 A 的残留末帧按帧号 0 盖章。

    旧代码在这里红：签名里没有「这是哪张源帧」，「上次源图」记的是 **B** 的
    末帧，而交付的 A 残留末帧与它不是同一张图 → 绕过"同图 + 帧号回退"闸门被
    盖章成 A/0：画面先跳回 A 上次停下的姿势（177 px 的俯卧帧），真帧 0 到货时
    签名已相同、被快路径吞掉（#378）。
    """
    sprite, clip_a, clip_b = _two_clip_sprite()
    _play_a_then_b_back_to_a(sprite, clip_a, clip_b)

    # 真帧 0 到货前：画面仍是 B 的末帧——换图只由真帧驱动，等待期不换姿势
    assert _drawn_colour(sprite) == CLIP_B_LAST


def test_true_frame_zero_reaches_the_screen_when_switching_between_two_clips():
    """A→B→A：第三次绑 A 之后上屏的必须是 A 的**真第 0 帧**。

    断言落在像素上（A 的帧 0 是纯红），不是帧号：旧代码帧号一路都是 0，但
    画出来的仍是 A 上次停下的末帧（纯蓝）——这正是 #378「切换动画时首帧还是
    上次的结束姿势」的运行时成因。
    """
    sprite, clip_a, clip_b = _two_clip_sprite()
    _play_a_then_b_back_to_a(sprite, clip_a, clip_b)

    # 真实节奏：bind_clip 置脏 → 下一 tick 必有一次重绘，落在这个窗口里
    _drawn_colour(sprite)
    clip_a.deliver(0)                     # A 的真帧 0 到货
    assert _drawn_colour(sprite) == FRAME_COLOURS[0]

    # 再验一步「不是靠帧号蒙对」：帧 1 也必须上屏（签名没卡在 A/0）
    clip_a.deliver(1)
    assert _drawn_colour(sprite) == FRAME_COLOURS[1]


def test_switch_back_shows_true_frame_zero_for_a_clip_that_cannot_report_its_slot():
    """后端不自报显示槽帧号时（WebM 一类），判据必须退回**源帧身份**而不是帧号。

    这类 clip 回答不了"槽里是哪一帧"，所以等待期的那一拍只能按源图身份判
    （可能画出一次残留末帧——这是该后端的信息上限）；契约是：真帧 0 一到，
    它必须上屏。旧代码里这一条同样被吞（A/0 已盖章），因此这条用例也是红的。
    """
    clip_a = NoSlotInfoClip()
    clip_b = NoSlotInfoClip(colours=CLIP_B_COLOURS)
    sprite = PetSprite(TwoClipLibrary({"idle": clip_a, "run": clip_b}),
                       pos=QPointF(0, 0), scale=1.0)
    last = len(FRAME_COLOURS) - 1
    assert sprite.bind_clip("idle") is True
    clip_a.deliver(last)
    assert sprite.bind_clip("run") is True
    clip_b.deliver(last)
    assert _drawn_colour(sprite) == CLIP_B_LAST
    assert sprite.bind_clip("idle") is True

    _drawn_colour(sprite)                 # 等待期的一拍（画什么不作断言，见 docstring）
    clip_a.deliver(0)
    assert _drawn_colour(sprite) == FRAME_COLOURS[0]
