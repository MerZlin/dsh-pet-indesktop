# -*- coding: utf-8 -*-
"""C0 帧管线计数 + C1 不可变帧所有权（`pet/perf_stats.py`）回归测试。

覆盖（批 10A 合同「必须先红的反例矩阵」1–7 条，逐条对应）：
1. 关闭插桩时**零分配**（tracemalloc 峰值差 == 0）；
2. 打开后四类解码来源分别计数（真实 FrameSeqClip 的四个解码点各触发一次）；
3. `decode_same_path_frame` 有界（2000 个不同 key → 表 ≤ 512，overflow 上涨）；
4. `snapshot()` 是浅拷贝（改返回值不影响内部）；
5. 关闭插桩时既有行为逐调用等价（计数全 0，播放状态照样推进）；
6. （C1）去拷贝路径与拷贝路径的 alpha 掩码**逐像素相同**（scale=1.0&dpr=1
   与 scale≠1 两种配置）；且解码/消费两侧没有任何 QImage 原地写接口；
7. （C1）开关打开后 `hit_copy` 降为 0，paint/tick 计数不退化。

纪律（AGENTS.md 时序测试）：播放定时器同步直调（不赌真实走时）；帧素材用 Qt
现场生成的 webp；不依赖仓库里的角色素材与 ffmpeg。
"""
from __future__ import annotations

import ast
import json
import os
import threading
import tracemalloc
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from pet import catalog
from pet import frameseq_clip as frameseq_mod
from pet import decode_fanout as fanout_mod
from pet import perf_stats
from pet import pet_sprite as sprite_mod
from pet.frameseq_clip import FrameSeqClip
from pet.pet_sprite import PetSprite

app = QApplication.instance() or QApplication([])

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 夹具
@pytest.fixture(autouse=True)
def _perf_state():
    """每个用例前后：插桩关闭 + 计数清空 + 恢复原始命中图所有权模式。

    本文件需要“每帧拷贝”的确定性计数基线，所以用期内固定拷模式；
    退出时必须恢复**进入前的原值**，而不是硬写 False——C3D 把模块默认改成
    零拷贝后，硬写 False 会跨文件污染（``test_sprite_dpr`` 读到的是被改过的
    默认值）。需要 alias 的用例自己显式 ``setattr``。
    """
    original = sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP
    perf_stats.disable()
    perf_stats.reset()
    sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP = False
    yield
    perf_stats.disable()
    perf_stats.reset()
    sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP = original


def _make_frames(dir_path: Path, count: int = 4, size: tuple[int, int] = (32, 24)) -> None:
    """Qt 现场生成 count 帧带 alpha 图案的 webp + meta.json（帧名 f_%04d.webp）。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    w, h = size
    for i in range(count):
        img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        for y in range(h // 2):
            for x in range(w // 2):
                img.setPixel(x, y, (0xFF << 24) | ((i * 40) << 16) | (0x20 << 8) | 0x60)
        assert img.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp", 100)
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "source": "x.webm", "frames": count,
                    "encoder": "test-fixture"}),
        encoding="utf-8")


class _FakeClip(QObject):
    """与 WebMClip/FrameSeqClip 同形的假 clip：一张可换的 QImage + 显式信号。"""

    frameChanged = Signal(int)
    finished = Signal()

    def __init__(self, image: QImage) -> None:
        super().__init__()
        self.image = image
        self.frame = 0
        self.playback_speed = 1.0
        self.start_count = 0
        self.stop_count = 0

    def currentFrameNumber(self):
        return self.frame

    def currentImage(self):
        return self.image

    def currentPixmap(self):
        return None

    def frameCount(self):
        return 2

    def duration(self):
        return 1.0

    def start(self):
        self.start_count += 1
        return True

    def stop(self):
        self.stop_count += 1

    def jumpToFrame(self, _index):
        return True

    def set_playback_speed(self, speed):
        self.playback_speed = float(speed)

    def set_recycle_minutes(self, _minutes):
        return None


class _FakeLibrary:
    """最小库壳：``bind_clip`` 只要求 ``library.movie(name, allow_swap=True)``。"""

    def __init__(self, clip) -> None:
        self.clip = clip
        self.no_mirror: set = set()

    def movie(self, _name, allow_swap=False):
        return self.clip


def _patterned_image() -> QImage:
    """CANVAS 尺寸（640×360）的测试帧：大片透明 + 锯齿边 + 上下两段不同 alpha。

    尺寸必须是 ``catalog.CANVAS_W×CANVAS_H``：``_rebuild_pixmap`` 的恒等短路
    （scale=1.0 & dpr=1）只在这种情况下成立，那正是"命中图会与解码侧同指针"的
    配置，也是位一致性必须覆盖的那一档。只画一部分像素（其余透明），避免
    23 万次 setPixel 把测试拖慢。
    """
    w, h = catalog.CANVAS_W, catalog.CANVAS_H
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    for y in range(0, h // 2):
        for x in range(0, w // 2):
            if (x + y) % 3 == 0:
                continue                       # 锯齿边：alpha 边界密集
            alpha = 255 if y < h // 4 else 128  # 上实心 / 下半透明（预设乘值域）
            img.setPixel(x, y, (alpha << 24) | ((x * 7) & 0xFF) << 16
                          | ((y * 5) & 0xFF) << 8 | 0x33)
    return img


def _alpha_mask(img: QImage) -> bytes:
    """整幅 alpha 掩码（逐像素，读原始缓冲的每像素 alpha 字节，不是"看起来一样"）。

    ARGB32/ARGB32_Premultiplied 在内存里是 ``B,G,R,A``（小端），故每像素第 4 个
    字节即 alpha；按 ``bytesPerLine()`` 分行取，兼容行尾填充。这比 ``pixel()``
    更严格：``pixel()`` 会把预乘色回解成直通色，掩码比对只关心 alpha 字节本身。
    """
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    raw = bytes(img.constBits())
    return b"".join(raw[y * bpl + 3:y * bpl + w * 4:4] for y in range(h))


def _make_sprite(clip, *, scale: float, dpr: float) -> PetSprite:
    sprite = PetSprite(_FakeLibrary(clip), pos=QPointF(10, 10), scale=scale)
    sprite.set_dpr(dpr)
    assert sprite.bind_clip("idle") is True
    return sprite


# ================================================================ 1. 关闭零分配
def _allocations(call_list, rounds: int = 200) -> tuple[int, int]:
    """跑 ``rounds`` 轮 ``call_list``，返回 (常驻分配增量, 峰值增量) 字节数。"""
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        for _ in range(rounds):
            for call in call_list:
                call()
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return current - baseline, peak - baseline


def test_disabled_calls_allocate_nothing():
    """关闭时每个计数点**不产生任何对象**（与同形空调用对照组逐字节相同）。

    阈值依据：0 字节增量，且与对照组**完全相等**。为什么要有对照组：测量循环
    自己会分配（``range()`` 对象等），那部分与被测代码无关。所以拿同样次数、
    同样结构的"空 lambda"跑一遍当基线，要求计数点的 (current, peak) 增量与它
    一模一样 —— 差值 0 就证明计数点比空调用多分配了 **0 字节**。任何偷偷构造的
    元组/字典/字符串（哪怕立即丢弃）都会抬高 ``reset_peak()`` 之后的峰值：
    CPython 把发生过的分配记进 traced peak，释放不会把 peak 降回去。
    """
    assert perf_stats.ENABLED is False
    path = REPO / "assets" / "f_0001.webp"
    calls = (
        lambda: perf_stats.note_decode_prefetch(path, 3),
        lambda: perf_stats.note_decode_sync_fallback(path, 3),
        lambda: perf_stats.note_decode_direct(path, 3),
        lambda: perf_stats.note_decode_warm(path, 3),
        lambda: perf_stats.note_frame_due_missing(),
        lambda: perf_stats.note_hit_copy(),
        lambda: perf_stats.note_hit_alias(),
        lambda: perf_stats.note_paint(),
        lambda: perf_stats.note_dirty_px(1024),
        lambda: perf_stats.note_paint_px(1024),
        lambda: perf_stats.note_frame_rebuild(),
        lambda: perf_stats.note_scale(),
        lambda: perf_stats.note_mirror(),
        lambda: perf_stats.note_fanout_publish(),
        lambda: perf_stats.note_fanout_deliver(2),
        lambda: perf_stats.note_fanout_drop(),
        lambda: perf_stats.note_fanout_feed("frame"),
    )
    control = tuple(lambda: None for _ in calls)
    for call in calls:              # 预热：首轮可能触发常量/字节码层面的分配
        call()
    measured = _allocations(calls)
    baseline = _allocations(control)
    assert measured == baseline, (
        f"关闭态计数点比空调用多分配了: current {measured[0] - baseline[0]}B, "
        f"peak {measured[1] - baseline[1]}B（对照组 {baseline}）")
    assert measured[1] - baseline[1] == 0
    assert perf_stats.snapshot()["decode_total"] == 0
    assert perf_stats.snapshot()["decode_key_count"] == 0


# ================================================================ 2. 四类解码来源
def test_decode_sources_counted_separately(tmp_path):
    """真实 FrameSeqClip 的四个解码点各触发一次 → 三分类 + warm 子集分别计数。"""
    d = tmp_path / "clip"
    _make_frames(d, 3)
    clip = FrameSeqClip(d)
    try:
        perf_stats.enable()
        perf_stats.reset()

        clip.warm_first_frame()                          # :716 预热直读 → direct+warm
        assert clip.jumpToFrame(1) is True               # :637 前台直读 → direct
        clip._worker.prefetch(2)                         # :328 预取 worker → prefetch

        # :898 看门狗同步兜底：让等待超时且连续超时次数已到降级阈值
        clip._running = True
        clip._awaiting = 2
        clip._stall_count = frameseq_mod.PREFETCH_STALL_LIMIT
        clip._awaiting_since = frameseq_mod._now() - 10.0
        clip._check_prefetch_watchdog()                  # → sync_fallback（仍是帧 2）

        snap = perf_stats.snapshot()
        assert snap["decode_prefetch"] == 1
        assert snap["decode_direct"] == 2                # warm + jumpToFrame 各一次
        assert snap["decode_warm"] == 1                  # warm ⊂ direct
        assert snap["decode_sync_fallback"] == 1
        assert snap["decode_total"] == 4
        assert snap["decode_key_count"] == 3             # (帧0, 帧1, 帧2) 三个 key
        assert snap["decode_repeat"] == 1                # 帧 2 被 prefetch + 兜底各解一次
    finally:
        clip.close()


def test_frame_due_missing_counted(tmp_path):
    """到期帧未就绪（``_advance`` 的等待分支）逐 tick 计数。"""
    d = tmp_path / "clip"
    _make_frames(d, 4)
    clip = FrameSeqClip(d)
    try:
        perf_stats.enable()
        perf_stats.reset()
        clip._running = True
        clip._cur = 0
        clip._pending.clear()          # 帧 1 没到货 → 到期未就绪
        clip._advance()
        clip._advance()
        assert perf_stats.snapshot()["frame_due_missing"] == 2
    finally:
        clip.close()


# ================================================================ 3. key 表有界
def test_decode_key_table_is_bounded(monkeypatch):
    """2000 个不同 (path, frame) → 表大小 ≤ 512，超出的按固定策略停记并计 overflow。"""
    orig_note = perf_stats.note_decode_prefetch
    main_tid = threading.get_ident()
    monkeypatch.setattr(perf_stats, "note_decode_prefetch",
                        lambda p, f: orig_note(p, f) if threading.get_ident() == main_tid else None)
    perf_stats.enable()
    perf_stats.reset()
    for i in range(2000):
        perf_stats.note_decode_prefetch(Path("/frames") / f"clip{i}" / "f_0001.webp", i % 5)
    snap = perf_stats.snapshot()
    assert snap["decode_prefetch"] == 2000                 # 计数本身不丢
    assert snap["decode_key_count"] == perf_stats.MAX_DECODE_KEYS
    assert snap["decode_key_count"] <= 512
    assert snap["decode_new_key"] == perf_stats.MAX_DECODE_KEYS
    assert snap["decode_key_overflow"] == 2000 - perf_stats.MAX_DECODE_KEYS
    assert snap["decode_repeat"] == 0
    assert len(perf_stats.decode_table()) == perf_stats.MAX_DECODE_KEYS


def test_decode_key_table_counts_repeats_then_stops_recording_new_keys():
    """表满后：已记 key 继续累加（重复率仍测得到），新 key 停记。"""
    perf_stats.enable()
    perf_stats.reset()
    for i in range(perf_stats.MAX_DECODE_KEYS):
        perf_stats.note_decode_prefetch(f"/p{i}.webp", 0)
    before = perf_stats.snapshot()
    assert before["decode_key_overflow"] == 0
    perf_stats.note_decode_prefetch("/p0.webp", 0)          # 表内 key → 仍累加
    perf_stats.note_decode_prefetch("/brand_new.webp", 0)   # 表外 key → 停记
    after = perf_stats.snapshot()
    assert after["decode_repeat"] == 1
    assert after["decode_key_overflow"] == 1
    assert after["decode_key_count"] == perf_stats.MAX_DECODE_KEYS
    assert perf_stats.decode_table()[0] == ("/p0.webp", 0, 2)


# ================================================================ 4. 快照浅拷贝
def test_snapshot_is_a_shallow_copy():
    perf_stats.enable()
    perf_stats.note_paint()
    snap = perf_stats.snapshot()
    assert snap["paint_calls"] == 1
    snap["paint_calls"] = 999
    snap["decode_total"] = 12345
    again = perf_stats.snapshot()
    assert again["paint_calls"] == 1
    assert again["decode_total"] == 0
    assert perf_stats.paint_calls == 1


def test_reset_clears_counters_and_table():
    perf_stats.enable()
    perf_stats.note_decode_prefetch("/a.webp", 1)
    perf_stats.note_paint()
    perf_stats.reset()
    snap = perf_stats.snapshot()
    assert snap["decode_total"] == 0
    assert snap["paint_calls"] == 0
    assert snap["decode_key_count"] == 0
    assert perf_stats.ENABLED is True        # reset 不动开关
    perf_stats.disable()
    assert perf_stats.ENABLED is False


# ================================================================ 5. 关闭态行为等价
def test_disabled_playback_is_unchanged(tmp_path):
    """关闭插桩时播放/跳帧/预热逐调用等价，且一个计数都不记。"""
    d = tmp_path / "clip"
    _make_frames(d, 3)
    clip = FrameSeqClip(d)
    try:
        assert perf_stats.ENABLED is False
        assert clip.jumpToFrame(2) is True
        assert clip.currentFrameNumber() == 2
        first = clip.currentImage()
        assert first is not None and not first.isNull()
        assert clip.jumpToFrame(0) is True
        assert clip.currentFrameNumber() == 0
        clip.warm_first_frame()          # 显示槽已有帧 → 幂等返回，不解码
        assert clip.currentImage() is not None
        snap = perf_stats.snapshot()
        assert snap["decode_total"] == 0
        assert snap["paint_calls"] == 0
        assert snap["hit_copy"] == 0
        assert snap["decode_key_count"] == 0
    finally:
        clip.close()


# ================================================================ 6/7. C1 位一致性
@pytest.mark.parametrize("scale,dpr", [(1.0, 1.0), (1.5, 2.0)])
def test_alias_hit_image_is_bit_identical(scale, dpr):
    """去拷贝路径与拷贝路径的 alpha 掩码**逐像素相同**（含半透明与透明边）。"""
    clip = _FakeClip(_patterned_image())

    sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP = False
    copy_sprite = _make_sprite(clip, scale=scale, dpr=dpr)
    assert copy_sprite._rebuild_pixmap() is True
    copy_mask = _alpha_mask(copy_sprite._hit_image)
    copy_image = copy_sprite._hit_image
    assert copy_image is not clip.image          # 默认路径确实是另一份缓冲

    sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP = True
    alias_sprite = _make_sprite(clip, scale=scale, dpr=dpr)
    assert alias_sprite._rebuild_pixmap() is True
    alias_mask = _alpha_mask(alias_sprite._hit_image)

    assert alias_mask == copy_mask
    assert alias_sprite._hit_image.size() == copy_image.size()
    if (scale, dpr) == (1.0, 1.0):
        # 恒等短路后别名真的发生（这就是默认路径当初要拷贝的原因）
        assert alias_sprite._hit_image is clip.image
    else:
        assert alias_sprite._hit_image is not clip.image


def test_alias_path_survives_frame_replacement_and_is_never_written():
    """解码侧**只替换**帧图像：别名命中图的内容不被改，新帧到来即换引用。"""
    first = _patterned_image()
    clip = _FakeClip(first)
    sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP = True
    sprite = _make_sprite(clip, scale=1.0, dpr=1.0)
    assert sprite._rebuild_pixmap() is True
    kept = sprite._hit_image
    baseline = _alpha_mask(kept)
    assert kept is first

    # 消费侧（命中/绘制）不写命中图
    for x in range(0, 32, 4):
        for y in range(0, 24, 4):
            sprite.alpha_at(QPointF(x, y))
    canvas = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    try:
        sprite.paint(painter)
    finally:
        painter.end()
    assert _alpha_mask(kept) == baseline

    # 解码侧换代：整张图替换（不是原地写入），旧别名内容照旧不变
    second = _patterned_image()
    second.setPixel(0, 0, 0xFF00FF00)
    clip.image = second
    clip.frame = 1
    assert sprite._rebuild_pixmap() is True
    assert sprite._hit_image is second
    assert _alpha_mask(kept) == baseline


def test_decode_side_never_writes_images_in_place():
    """静态断言：解码/消费两侧没有任何 QImage **原地写**接口。

    C1 所有权契约第 2 条（"解码侧只替换整张图、不往已交付的缓冲里写"）不能只
    靠注释：这里扫真实源码，``bits()`` / ``scanLine()`` / ``setPixel*()`` /
    ``fill()`` / ``QPainter(<某张 image>)`` 任何一处出现即失败（这些都会往共享
    缓冲里写；``constBits()`` / ``constScanLine()`` / ``pixel()`` 只读，不算）。
    """
    offenders = []
    watched = (
        "pet/frameseq_clip.py",
        "pet/pet_sprite.py",
        "pet/webm_clip.py",
        "pet/library.py",
        "pet/decode_fanout.py",
    )
    for rel in watched:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"bits", "scanLine", "setPixel", "setPixelColor",
                                      "setPixelColorDevice", "fill"}:
                    offenders.append(f"{rel}:{node.lineno}:{node.func.attr}()")
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == "QPainter" and node.args):
                # QPainter(<image>) 会往构造目标上画；本文件守的是"帧管线不拿
                # 共享 QImage 当画布"。QPainter(self) 这类 QWidget 画布不放行
                # 误判，只按首个参数的标识符判断（Astra P2 指出旧 docstring
                # 声称覆盖、代码却没查）。
                first = node.args[0]
                label = ""
                if isinstance(first, ast.Name):
                    label = first.id
                elif isinstance(first, ast.Attribute):
                    label = first.attr
                if any(token in label.lower() for token in
                       ("image", "img", "frame", "canvas", "pixmap")):
                    offenders.append(f"{rel}:{node.lineno}:QPainter({label})")
    assert offenders == [], f"帧管线出现 QImage 原地写接口: {offenders}"


def test_alias_mode_drops_hit_copy_without_degrading_paint_metrics():
    """C1 验收：开关打开后 ``hit_copy`` 归 0，paint/rebuild 计数与拷贝模式一致。"""

    def run(alias_mode: bool) -> dict:
        perf_stats.reset()
        perf_stats.enable()
        sprite_mod.HIT_IMAGE_TAKE_OWNERSHIP = alias_mode
        clip = _FakeClip(_patterned_image())
        sprite = _make_sprite(clip, scale=1.0, dpr=1.0)
        canvas = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
        painter = QPainter(canvas)
        try:
            for frame in range(6):
                clip.frame = frame
                clip.frameChanged.emit(frame)     # 与真实 clip 同一条上屏通道
                sprite.paint(painter)
        finally:
            painter.end()
        perf_stats.disable()
        return perf_stats.snapshot()

    copy_stats = run(False)
    alias_stats = run(True)

    assert copy_stats["hit_copy"] == copy_stats["frame_rebuild"] > 0
    assert copy_stats["hit_alias"] == 0
    assert alias_stats["hit_copy"] == 0
    assert alias_stats["hit_alias"] == alias_stats["frame_rebuild"] > 0
    for key in ("paint_calls", "paint_px", "paint_dirty_px", "frame_rebuild"):
        assert alias_stats[key] == copy_stats[key], f"{key} 退化: {alias_stats[key]} != {copy_stats[key]}"


# ================================================================ 8. sprite 侧计数
def test_sprite_paint_counters():
    """paint_calls / paint_px / frame_rebuild / mirror / scale 各自真的在数。"""
    clip = _FakeClip(_patterned_image())
    sprite = PetSprite(_FakeLibrary(clip), pos=QPointF(0, 0), scale=2.0)
    sprite.set_dpr(1.0)
    sprite.facing = "right"
    assert sprite.bind_clip("idle") is True
    perf_stats.enable()
    canvas = QImage(128, 128, QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(canvas)
    try:
        sprite.paint(painter)                 # 首次：重建 + 镜像 + 缩放 + 命中图
        sprite.paint(painter)                 # 签名不变：不重建
    finally:
        painter.end()
    snap = perf_stats.snapshot()
    assert snap["paint_calls"] == 2
    assert snap["frame_rebuild"] == 1
    assert snap["mirror_calls"] == 1
    assert snap["scale_calls"] == 1
    assert snap["paint_px"] > 0
    assert snap["hit_copy"] == 1
    perf_stats.disable()


def test_notify_dirty_counts_union_area():
    """脏区像素 = 旧/新矩形并集面积；未挂 overlay 时不计。"""
    clip = _FakeClip(_patterned_image())
    sprite = PetSprite(_FakeLibrary(clip), pos=QPointF(0, 0))
    seen = []
    perf_stats.enable()
    sprite._dirty_cb = lambda old, new: seen.append((old, new))
    sprite._notify_dirty(QRect(0, 0, 10, 10), QRect(5, 0, 10, 10))
    assert perf_stats.snapshot()["paint_dirty_px"] == 15 * 10
    sprite._dirty_cb = None
    sprite._notify_dirty(QRect(0, 0, 10, 10), QRect(0, 0, 10, 10))
    assert perf_stats.snapshot()["paint_dirty_px"] == 150
    assert len(seen) == 1


# ================================================================ 9. fanout 计数
def test_fanout_counters():
    """decode_fanout：扇出/投递/丢帧/poll 分布都计数（默认关闭时一条都不记）。"""
    sink = fanout_mod._SourceSink()
    sub = fanout_mod._Subscription.__new__(fanout_mod._Subscription)
    sub.ring = fanout_mod._RingBuffer(capacity=4)
    sub.session = fanout_mod._FanoutFeedSession(sub.ring)
    sink.attach(sub)

    perf_stats.enable()
    for src in range(6):                      # 6 帧进 cap=4 的环 → 丢 2
        sink.on_frame(b"frame", src)
    snap = perf_stats.snapshot()
    assert snap["fanout_publish"] == 6
    assert snap["fanout_deliver"] == 6
    assert snap["fanout_drop"] == 2

    kinds = [sub.session.poll()[0] for _ in range(6)]
    assert kinds[:4] == ["frame"] * 4
    assert kinds[4:] == ["none", "none"]
    snap = perf_stats.snapshot()
    assert snap["fanout_feed_frame"] == 4
    assert snap["fanout_feed_none"] == 2

    sub.session.abort("disband")
    assert sub.session.poll()[0] == "abort"
    assert perf_stats.snapshot()["fanout_feed_end"] == 1


# ================================================================ 10. 默认关闭
def test_perf_counters_default_disabled():
    """插桩模块级开关默认关（关闭态才是零开销基线）。

    命中图所有权是另一件事：C3D 已把 ``HIT_IMAGE_TAKE_OWNERSHIP`` 默认改成
    True（零拷贝），本文件只是用 fixture 在用例期内固定成拷贝模式来数
    ``hit_copy``，不再把“默认拷贝”当成模块契约。默认值由
    ``tests/test_hit_image_default.py`` 单独钉住。
    """
    perf_stats.disable()
    assert perf_stats.ENABLED is False
    assert perf_stats.snapshot()["decode_total"] == 0


def test_enable_disable_roundtrip():
    perf_stats.enable()
    perf_stats.note_mirror()
    perf_stats.disable()
    perf_stats.note_mirror()
    perf_stats.enable()
    assert perf_stats.snapshot()["mirror_calls"] == 1
    perf_stats.disable()


def test_import_time_env_switch(monkeypatch):
    """``PET_FRAME_STATS`` 可在进程启动时开启（导入期一次，测试不设它）。"""
    perf_stats.disable()
    monkeypatch.setenv("PET_FRAME_STATS", "1")
    try:
        perf_stats._configure_from_env()
        assert perf_stats.ENABLED is True
    finally:
        perf_stats.disable()
        monkeypatch.delenv("PET_FRAME_STATS", raising=False)
    assert perf_stats.ENABLED is False


def test_tracemalloc_baseline_probe():
    """自检：确认 tracemalloc 在本环境里**确实**能看到分配（否则第 1 条断言无意义）。"""
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        sink = [() for _ in range(50)]        # noqa: F841 - 故意产生 50 个元组
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak - baseline >= 50 * 8
    assert current - baseline > 0
