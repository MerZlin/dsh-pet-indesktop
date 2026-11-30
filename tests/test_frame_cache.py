# -*- coding: utf-8 -*-
"""C2 解码帧复用层（``pet/frame_cache.py``）回归测试。

覆盖批 10A / C2 合同「必须先红的反例矩阵」1–8 条（逐条对应下面的用例名），外加
只读所有权、计数镜像、无新增常驻线程、位一致性四组护栏：

1. 同一 ``(素材, 帧号)`` 解两次 → 第二次命中，解码次数只 +1；
2. 字节上限：塞到超过上限 → 占用下降且不超上限，逐出的确实被清掉；
3. 条目上限同理（且是 LRU，不是随机）；
4. 只读所有权：拿到表里的图 copy 一次再改，表里那份**逐像素不变**；
5. 线程安全：4 线程并发取同一批 key → 无异常、每张图内容正确、无重复解码错帧；
6. 关闭复用层 → 与接入前逐调用等价（真实 clip 的解码次数一模一样）；
7. 路径规范化：相对/绝对/大小写/分隔符不同 → 命中同一个 key（Windows 大小写
   不敏感必须覆盖，非 Windows 只断言绝对/相对归一）；
8. ``clear()`` 之后占用归零，且后续仍能正常解码。

纪律（AGENTS.md 时序测试）：不赌真实走时、不依赖真实角色素材；帧素材用 Qt 现场
生成的 webp；异步交付不经事件循环，直接调 worker 的 ``prefetch``（与
``tests/test_perf_stats.py`` 同一条 seam）。解码计数探针按目录收窄（同
``tests/test_frame_path_waste.py`` 的 H2 教训）：全量套件里别的用例泄漏的 clip
仍在自己的目录里解码，不收窄会把外来解码算进本用例。
"""
from __future__ import annotations

import json
import os
import threading
import tracemalloc
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import frame_cache
from pet import frameseq_clip as frameseq_mod
from pet import perf_stats
from pet.frameseq_clip import FrameSeqClip

app = QApplication.instance() or QApplication([])

FRAME_W, FRAME_H = 32, 24
#: 一帧的字节数（``QImage.sizeInBytes()``，ARGB32 = 4 字节/像素）
FRAME_BYTES = FRAME_W * FRAME_H * 4


# ---------------------------------------------------------------- 夹具
@pytest.fixture(autouse=True)
def _cache_state():
    """每个用例前后：开关回默认、上限回默认、表清空、累计计数归零。"""
    saved = (frame_cache.ENABLED, frame_cache.MAX_ENTRIES, frame_cache.MAX_BYTES)
    frame_cache.ENABLED = True
    frame_cache.configure(max_entries=8, max_bytes=4 * 1024 * 1024)
    frame_cache.reset_stats()
    perf_stats.disable()
    perf_stats.reset()
    yield
    perf_stats.disable()
    perf_stats.reset()
    frame_cache.ENABLED, entries, nbytes = saved
    frame_cache.configure(max_entries=entries, max_bytes=nbytes)
    frame_cache.clear()
    frame_cache.reset_stats()


def _make_frames(dir_path: Path, count: int = 4) -> None:
    """Qt 现场生成 count 帧带 alpha 图案的 webp（帧名 ``f_%04d.webp``）。

    每帧的像素色由帧号决定，线程安全用例靠它验证"拿到的图确实是这一帧"。
    """
    dir_path.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        img = QImage(FRAME_W, FRAME_H, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        for y in range(4):
            for x in range(4):
                img.setPixel(x, y, (0xFF << 24) | ((i * 40) << 16) | 0x3366)
        assert img.save(str(dir_path / f"f_{i + 1:04d}.webp"), "webp", 100)
    (dir_path / "meta.json").write_text(
        json.dumps({"fps": 24.0, "source": "x.webm", "frames": count,
                    "encoder": "test-fixture"}),
        encoding="utf-8")


def _patterned(width: int = FRAME_W, height: int = FRAME_H, seed: int = 0) -> QImage:
    """可辨识的测试帧：左上块不透明（颜色随 seed 变），其余透明。"""
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    for y in range(4):
        for x in range(4):
            img.setPixel(x, y, (0xFF << 24) | ((seed * 40) << 16) | 0x3366)
    return img


def _raw(img: QImage) -> bytes:
    """整幅原始像素（含 alpha 与行尾填充；逐字节比对，不是"看起来一样"）。"""
    return bytes(img.constBits())


class _ScopedDecodeProbe:
    """``pet.frameseq_clip.QImage`` 的计数替身：只数 ``root`` 下的真解码。"""

    def __init__(self, monkeypatch, root) -> None:
        self.root = Path(root)
        self.calls: list[str] = []
        real = QImage

        def _probe(path):
            target = Path(str(path))
            try:
                inside = target.is_relative_to(self.root)
            except (ValueError, OSError):
                inside = False
            if inside:
                self.calls.append(target.name)
            return real(path)

        monkeypatch.setattr(frameseq_mod, "QImage", _probe)

    def reset(self) -> None:
        self.calls.clear()


def _stock_dir(tmp_path: Path) -> Path:
    """独立的素材目录（每个用例一个，键不串味）。"""
    d = tmp_path / "clip"
    _make_frames(d, 4)
    return d


def _collect_prefetch(clip, idx: int) -> QImage:
    """调一次 worker 的 ``prefetch`` 并同步取回交付的图（不经事件循环）。"""
    got: list = []

    def _on_frame(frame_index, img, _want=idx):
        if frame_index == _want:
            got.append(img)

    clip._worker.loaded.connect(_on_frame, Qt.ConnectionType.DirectConnection)
    try:
        clip._worker.prefetch(idx)
    finally:
        clip._worker.loaded.disconnect(_on_frame)
    assert len(got) == 1, f"prefetch({idx}) 必须恰好交付一帧"
    return got[0]


# ============================================== 1. 同一 key 解两次 → 只解一次
def test_second_request_of_same_key_hits_and_decodes_once():
    """矩阵 1：同一 ``(素材, 帧号)`` 两次请求 → 第二次命中，解码次数只 +1。"""
    decodes: list = []

    def _decode(size: int) -> QImage:
        decodes.append(size)
        return _patterned(seed=size)

    path = Path("/frames") / "clip-a" / "f_0001.webp"
    first = frame_cache.lookup(path, 0)
    assert first is None, "空表必须未命中"
    first = _decode(1)
    assert frame_cache.store(path, 0, first) is True

    second = frame_cache.lookup(path, 0)
    assert second is not None, "第二次必须命中"
    assert second is first, "命中必须交回同一个 QImage（隐式共享，零拷贝）"
    assert len(decodes) == 1, "第二次请求不得再解码"
    stat = frame_cache.stats()
    assert (stat["hits"], stat["misses"], stat["admitted"]) == (1, 1, 1)


def test_two_clips_of_same_asset_decode_frame_only_once(tmp_path, monkeypatch):
    """矩阵 1（真实 clip）：两个 clip 播同一素材 → 同一帧只解一次。"""
    d = _stock_dir(tmp_path)
    probe = _ScopedDecodeProbe(monkeypatch, tmp_path)
    a = FrameSeqClip(d)
    b = FrameSeqClip(d)
    try:
        img_a = _collect_prefetch(a, 3)
        assert probe.calls == ["f_0004.webp"], f"首个 clip 必须真解码：{probe.calls}"
        img_b = _collect_prefetch(b, 3)
        assert probe.calls == ["f_0004.webp"], \
            f"同角色第二个 clip 不得重解同一帧：{probe.calls}"
        # 交付经过 Qt 信号（C++ QImage → 新 Python 包装），包装对象不会相同，
        # 但隐式共享的**像素缓冲**是同一份：cacheKey() 相同 = 零拷贝共享同一帧。
        assert img_b.cacheKey() == img_a.cacheKey(), "两个 clip 必须共享同一份帧缓冲"
        assert _raw(img_b) == _raw(img_a)
        assert frame_cache.stats()["hits"] == 1
    finally:
        a.close()
        b.close()


def test_frame_zero_warm_then_jump_shares_one_decode(tmp_path, monkeypatch):
    """矩阵 1（同步点）：warm 解出的帧 0 被 ``jumpToFrame(0)`` 直接复用。"""
    d = _stock_dir(tmp_path)
    probe = _ScopedDecodeProbe(monkeypatch, tmp_path)
    clip = FrameSeqClip(d)
    try:
        clip.warm_first_frame()
        assert probe.calls == ["f_0001.webp"]
        assert clip.jumpToFrame(0) is True
        assert probe.calls == ["f_0001.webp"], "jumpToFrame(0) 必须命中 warm 那份"
        assert clip.currentImage() is not None
    finally:
        clip.close()


# ============================================== 2. 字节上限
def test_byte_cap_evicts_and_occupancy_never_exceeds_cap():
    """矩阵 2：字节上限——占用下降、不超上限、逐出的确实被清掉。"""
    frame_cache.configure(max_entries=64, max_bytes=FRAME_BYTES * 3)
    keys = [(Path("/frames") / f"c{i}" / "f_0001.webp", i) for i in range(5)]
    for i, (path, idx) in enumerate(keys):
        assert frame_cache.store(path, idx, _patterned(seed=i)) is True

    stat = frame_cache.stats()
    assert stat["entries"] == 3, f"字节上限只容得下 3 帧：{stat}"
    assert stat["bytes"] == FRAME_BYTES * 3
    assert stat["bytes"] <= frame_cache.MAX_BYTES, "占用绝不许超上限"
    assert stat["evictions"] == 2, "逐出的确实发生了（不是塞不进去）"

    # 最久未用的两帧真的被清掉了，后入的三帧还在
    assert frame_cache.lookup(*keys[0]) is None
    assert frame_cache.lookup(*keys[1]) is None
    for path, idx in keys[2:]:
        assert frame_cache.lookup(path, idx) is not None

    # 再往里塞一帧：占用仍不超上限，且逐出一条只降不升
    assert frame_cache.store(*keys[0], _patterned(seed=9)) is True
    after = frame_cache.stats()
    assert after["entries"] == 3 and after["bytes"] == FRAME_BYTES * 3
    assert after["evictions"] == 3


def test_oversized_frame_is_never_admitted():
    """单张就超过字节上限的图不入表（否则"入表即越界"）。"""
    frame_cache.configure(max_entries=8, max_bytes=FRAME_BYTES // 2)
    assert frame_cache.store(Path("/frames/big/f_0001.webp"), 0, _patterned()) is False
    stat = frame_cache.stats()
    assert (stat["entries"], stat["bytes"]) == (0, 0)


def test_null_image_is_never_admitted(tmp_path):
    """坏帧（``isNull()``）不入表，也不污染占用。"""
    assert frame_cache.store(tmp_path / "f_0001.webp", 0, QImage()) is False
    assert frame_cache.lookup(tmp_path / "f_0001.webp", 0) is None
    stat = frame_cache.stats()
    assert (stat["entries"], stat["bytes"], stat["admitted"]) == (0, 0, 0)


# ============================================== 3. 条目上限（LRU）
def test_entry_cap_evicts_least_recently_used():
    """矩阵 3：条目上限——按 LRU 逐出，命中会把条目提到最近使用端。"""
    frame_cache.configure(max_entries=2, max_bytes=1 << 20)
    k1 = (Path("/frames/a/f_0001.webp"), 0)
    k2 = (Path("/frames/b/f_0001.webp"), 0)
    k3 = (Path("/frames/c/f_0001.webp"), 0)
    for i, key in enumerate((k1, k2, k3)):
        assert frame_cache.store(*key, _patterned(seed=i)) is True
    stat = frame_cache.stats()
    assert stat["entries"] == 2 and stat["evictions"] == 1
    assert frame_cache.lookup(*k1) is None, "最久未用的被逐出"
    assert frame_cache.lookup(*k2) is not None

    # 命中 k2 → 它变成最近使用；再塞一帧应逐出 k3 而不是 k2
    assert frame_cache.lookup(*k2) is not None
    k4 = (Path("/frames/d/f_0001.webp"), 0)
    assert frame_cache.store(*k4, _patterned(seed=4)) is True
    assert frame_cache.lookup(*k3) is None, "LRU：刚命中过的 k2 不该被逐出"
    assert frame_cache.lookup(*k2) is not None
    assert frame_cache.lookup(*k4) is not None
    assert frame_cache.stats()["entries"] == 2


# ============================================== 4. 只读所有权
def test_cached_image_is_immune_to_consumer_writes():
    """矩阵 4：消费侧 copy 一次再改，表里那份**逐像素不变**。"""
    original = _patterned(seed=3)
    key = (Path("/frames/ro/f_0001.webp"), 0)
    assert frame_cache.store(*key, original) is True
    baseline = _raw(original)
    baseline_pixel = original.pixel(0, 0)

    served = frame_cache.lookup(*key)
    assert served is original
    # 消费侧想改：必须先 copy（Qt 写时复制），改副本不动表里那一份
    mine = served.copy()
    mine.fill(Qt.GlobalColor.red)
    for y in range(FRAME_H):
        for x in range(FRAME_W):
            mine.setPixel(x, y, 0xFF00FF00)
    assert _raw(served) == baseline, "表里的图被写坏了（所有权契约被破坏）"
    assert served.pixel(0, 0) == baseline_pixel
    # 再取一次仍是同一份、仍未变
    again = frame_cache.lookup(*key)
    assert again is served and _raw(again) == baseline


def test_cache_module_never_takes_a_writable_handle():
    """静态断言：复用层自身不出现任何 QImage 原地写接口（契约第 1 条）。"""
    import ast
    rel = "pet/frame_cache.py"
    tree = ast.parse((Path(__file__).resolve().parents[1] / rel).read_text(
        encoding="utf-8"), filename=rel)
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"bits", "scanLine", "setPixel", "setPixelColor",
                                  "setPixelColorDevice", "fill", "convertTo"}:
                offenders.append(f"{rel}:{node.lineno}:{node.func.attr}()")
    assert offenders == [], f"复用层出现 QImage 原地写接口: {offenders}"


# ============================================== 5. 线程安全
def test_four_threads_share_one_batch_without_corruption(tmp_path, monkeypatch):
    """矩阵 5：4 线程并发取同一批 key → 无异常、每张图内容正确。

    "内容正确"按帧号逐像素验证（帧素材的左上块颜色由帧号决定）：并发竞争若
    交错错误（把 A 帧的图给了 B 键），这里立刻红。
    """
    d = _stock_dir(tmp_path)
    probe = _ScopedDecodeProbe(monkeypatch, tmp_path)
    clip = FrameSeqClip(d)
    frames = [str(clip._frames[i]) for i in range(4)]
    # 期望值：每帧独立解一次，记下左上角像素（不经过缓存）
    expected = [QImage(path).pixel(0, 0) for path in frames]
    errors: list = []
    seen: list = []
    lock = threading.Lock()
    rounds = 40

    def _worker() -> None:
        try:
            for _ in range(rounds):
                for idx in range(4):
                    img = frame_cache.lookup(frames[idx], idx)
                    if img is None:
                        img = QImage(frames[idx])
                        frame_cache.store(frames[idx], idx, img)
                    with lock:
                        seen.append((idx, img))
        except Exception as exc:                       # noqa: BLE001 - 线程里必须上报
            errors.append(exc)

    threads = [threading.Thread(target=_worker, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10.0)
    try:
        assert not any(t.is_alive() for t in threads), "线程没跑完（死锁）"
        assert errors == [], f"并发访问抛异常：{errors!r}"
        assert len(seen) == 4 * 4 * rounds
        # 每个 (帧号, 图) 对必须自洽：帧号对应的左上角像素是那一帧自己的颜色
        for idx, img in seen:
            assert (img.width(), img.height()) == (FRAME_W, FRAME_H)
            assert img.pixel(0, 0) == expected[idx], \
                f"帧 {idx} 拿到了别人的图（并发错帧）"
        stat = frame_cache.stats()
        assert stat["entries"] == 4, f"四个 key 都该在表里：{stat}"
        assert stat["hits"] + stat["misses"] == 4 * 4 * rounds
        # 4 线程同一批 key：每个 key 最多被并发解 4 次（无单飞，但绝不无界重解）
        assert len(probe.calls) <= 16, f"并发下重复解码过多：{probe.calls}"
    finally:
        clip.close()


# ============================================== 6. 关闭态等价
def test_disabled_cache_is_call_equivalent(tmp_path, monkeypatch):
    """矩阵 6：关闭复用层 → ``lookup`` 恒 None、``store`` 恒 False，播放不变。"""
    d = _stock_dir(tmp_path)
    probe = _ScopedDecodeProbe(monkeypatch, tmp_path)
    frame_cache.ENABLED = False
    clip = FrameSeqClip(d)
    try:
        path = str(clip._frames[1])
        assert frame_cache.lookup(path, 1) is None
        assert frame_cache.store(path, 1, _patterned()) is False
        assert frame_cache.stats()["entries"] == 0
        # 播放路径与接入前逐调用等价：同一帧请求两次 = 两次解码
        _collect_prefetch(clip, 1)
        _collect_prefetch(clip, 1)
        assert probe.calls == ["f_0002.webp", "f_0002.webp"], probe.calls
        # 关闭态不记账、也不分配（计数器一次都不动）
        assert frame_cache.stats()["hits"] == 0
        assert frame_cache.stats()["misses"] == 0
    finally:
        clip.close()


def test_disabled_lookup_allocates_nothing():
    """关闭态每次 ``lookup`` 不产生任何对象（与空调用对照组逐字节相同）。"""
    frame_cache.ENABLED = False
    path = Path("/frames/a/f_0001.webp")

    def _measure(call, rounds: int = 2000) -> tuple[int, int]:
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            baseline = tracemalloc.get_traced_memory()[0]
            for _ in range(rounds):
                call()
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return current - baseline, peak - baseline

    measured = _measure(lambda: frame_cache.lookup(path, 0))
    control = _measure(lambda: None)
    assert measured[0] - control[0] <= 0
    assert measured[1] - control[1] == 0, \
        f"关闭态 lookup 多分配了 {measured[1] - control[1]}B"


# ============================================== 7. 路径规范化
def test_path_normalization_collapses_spellings(tmp_path, monkeypatch):
    """矩阵 7：相对/绝对/分隔符/大小写不同写法 → 命中**同一个** key。"""
    d = _stock_dir(tmp_path)
    target = d / "f_0002.webp"
    monkeypatch.chdir(tmp_path)                       # 相对路径以仓库外目录为基准
    relative = Path("clip") / "f_0002.webp"

    assert frame_cache.store(target, 1, _patterned(seed=5)) is True
    assert frame_cache.lookup(relative, 1) is not None, "相对路径必须命中绝对路径的条目"
    assert frame_cache.lookup(str(target), 1) is not None
    # 混合分隔符 / 冗余 ..——仍是同一素材
    mixed = str(d) + os.sep + "." + os.sep + "f_0002.webp"
    assert frame_cache.lookup(mixed, 1) is not None
    # 帧号是键的一部分：不同帧号不串味
    assert frame_cache.lookup(target, 2) is None
    assert frame_cache.stats()["entries"] == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径大小写不敏感（POSIX 上大小写是不同文件）")
def test_path_normalization_is_case_insensitive_on_windows(tmp_path):
    """矩阵 7（Windows 专项）：大小写不同的同一路径命中同一 key。"""
    d = _stock_dir(tmp_path)
    target = d / "f_0003.webp"
    shouty = Path(str(target).upper())
    assert frame_cache.normalize(target) == frame_cache.normalize(shouty)
    assert frame_cache.store(target, 2, _patterned(seed=7)) is True
    assert frame_cache.lookup(shouty, 2) is not None, "大小写变体必须命中"
    assert frame_cache.stats()["entries"] == 1


# ============================================== 8. clear()
def test_clear_zeroes_occupancy_and_playback_still_works(tmp_path, monkeypatch):
    """矩阵 8：``clear()`` 后占用归零，之后仍能正常解码（不是把播放弄坏）。"""
    d = _stock_dir(tmp_path)
    probe = _ScopedDecodeProbe(monkeypatch, tmp_path)
    clip = FrameSeqClip(d)
    try:
        first = _collect_prefetch(clip, 2)
        assert frame_cache.stats()["entries"] == 1
        frame_cache.clear()
        stat = frame_cache.stats()
        assert (stat["entries"], stat["bytes"]) == (0, 0), "clear 后占用必须归零"
        assert frame_cache.lookup(clip._frames[2], 2) is None
        second = _collect_prefetch(clip, 2)
        assert probe.calls == ["f_0003.webp", "f_0003.webp"], "clear 后必须重新解码"
        assert _raw(second) == _raw(first), "重解出来的图必须与原来逐字节相同"
        assert frame_cache.stats()["entries"] == 1
    finally:
        clip.close()


# ============================================== 附加护栏
def test_cache_hit_frame_is_pixel_identical_to_fresh_decode(tmp_path, monkeypatch):
    """F3 位一致性：命中路径交付的帧与真解码那一份**逐像素**相同。

    复用 C1 的断言口径（逐字节读原始缓冲，含 ``bytesPerLine`` 行尾填充），
    不走 ``pixel()`` 回解。
    """
    d = _stock_dir(tmp_path)
    probe = _ScopedDecodeProbe(monkeypatch, tmp_path)
    a = FrameSeqClip(d)
    b = FrameSeqClip(d)
    try:
        img_a = _collect_prefetch(a, 1)
        fresh = QImage(str(a._frames[1]))            # 独立再解一份当基准
        img_b = _collect_prefetch(b, 1)              # 第二只宠：命中复用层
        assert _raw(img_a) == _raw(fresh)
        assert _raw(img_b) == _raw(fresh)
        assert img_b.size() == img_a.size() == fresh.size()
    finally:
        a.close()
        b.close()


def _alpha_mask(img: QImage) -> bytes:
    """整幅 alpha 掩码（逐像素读原始缓冲的第 4 个字节，兼容行尾填充）。

    与 ``tests/test_perf_stats.py`` 的 C1 断言同一口径：不经过 ``pixel()`` 的
    预乘回解，直接看 alpha 字节本身。
    """
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    raw = bytes(img.constBits())
    return b"".join(raw[y * bpl + 3:y * bpl + w * 4:4] for y in range(h))


class _FakeLibrary:
    """最小库壳（``PetSprite.bind_clip`` 只要 ``movie(name, allow_swap=True)``）。"""

    def __init__(self, clip) -> None:
        self.clip = clip
        self.no_mirror: set = set()

    def movie(self, _name, allow_swap=False):
        return self.clip


@pytest.mark.parametrize("scale,dpr", [(1.0, 1.0), (1.5, 2.0)])
def test_sprite_mask_is_identical_on_cache_hit_path(tmp_path, scale, dpr):
    """F3 画面口径：命中复用层的那一帧，sprite 的 alpha 掩码**逐像素**相同。

    一只宠真解码（未命中），另一只宠命中复用层同一帧；两条路径各走一遍真实的
    ``PetSprite._rebuild_pixmap``（镜像/缩放都在这条链上），掩码必须逐字节相等。
    这正是 C1 那套断言方式，只是把"拷贝 vs 别名"换成"解码 vs 复用"。
    """
    from PySide6.QtCore import QPointF

    from pet.pet_sprite import PetSprite

    d = _stock_dir(tmp_path)
    frame_cache.clear()
    decoded = FrameSeqClip(d)
    reused = FrameSeqClip(d)
    try:
        # 第一条路径：真解码（未命中 → 解码 → 入表）
        assert frame_cache.lookup(decoded._frames[2], 2) is None
        assert decoded.jumpToFrame(2) is True
        assert frame_cache.lookup(decoded._frames[2], 2) is not None
        # 第二条路径：命中复用层（零解码）
        assert reused.jumpToFrame(2) is True

        masks = []
        for clip in (decoded, reused):
            sprite = PetSprite(_FakeLibrary(clip), pos=QPointF(0, 0), scale=scale)
            sprite.set_dpr(dpr)
            assert sprite.bind_clip("idle") is True
            assert clip.jumpToFrame(2) is True
            assert sprite._rebuild_pixmap() is True
            assert sprite._hit_image is not None
            masks.append(_alpha_mask(sprite._hit_image))
        assert masks[0] == masks[1], "命中复用层的帧与真解码的帧掩码必须逐像素相同"
        assert len(masks[0]) > 0
    finally:
        decoded.close()
        reused.close()


def test_counters_are_mirrored_into_perf_stats(tmp_path):
    """只看复用层不够：C0 观测通道（``perf_stats.snapshot()``）必须看得到。"""
    perf_stats.enable()
    perf_stats.reset()
    frame_cache.configure(max_entries=2, max_bytes=1 << 20)
    k1 = (tmp_path / "f_0001.webp", 0)
    k2 = (tmp_path / "f_0002.webp", 0)
    k3 = (tmp_path / "f_0003.webp", 0)
    frame_cache.store(*k1, _patterned(seed=1))
    assert frame_cache.lookup(*k1) is not None            # hit
    assert frame_cache.lookup(*k2) is None                # miss
    frame_cache.store(*k2, _patterned(seed=2))
    frame_cache.store(*k3, _patterned(seed=3))            # 触发一次 LRU 逐出

    snap = perf_stats.snapshot()
    assert snap["frame_cache_hit"] == 1
    assert snap["frame_cache_miss"] == 1
    assert snap["frame_cache_total"] == 2
    assert snap["frame_cache_hit_rate"] == 0.5
    assert snap["frame_cache_entries"] == 2
    assert snap["frame_cache_bytes"] == FRAME_BYTES * 2
    assert snap["frame_cache_evict"] == 1
    # 关闭观测通道后一条都不记（既有零开销口径不变）
    frame_cache.clear()
    perf_stats.disable()
    frame_cache.store(*k1, _patterned(seed=1))
    assert perf_stats.snapshot()["frame_cache_entries"] == 0


def test_cache_creates_no_threads_and_no_timers():
    """F1.6：复用层不新增常驻线程/定时器（只是有界表 + 一把锁）。"""
    before = threading.active_count()
    frame_cache.store(Path("/frames/x/f_0001.webp"), 0, _patterned())
    frame_cache.lookup(Path("/frames/x/f_0001.webp"), 0)
    frame_cache.clear()
    assert threading.active_count() == before
    source = (Path(__file__).resolve().parents[1] / "pet/frame_cache.py").read_text(
        encoding="utf-8")
    for forbidden in ("QThread", "QTimer", "threading.Thread", "QObject", "Signal"):
        assert forbidden not in source, f"复用层不得引入 {forbidden}"


def test_key_is_composed_of_normalized_path_and_frame_index():
    """键的形态就是合同写的 ``(素材绝对路径规范化串, frame_index)``。"""
    path = Path("/frames/clip/f_0012.webp")
    norm = frame_cache.normalize(path)
    assert norm is not None and os.path.isabs(norm)
    key = frame_cache._key(path, "12")
    assert key == (norm, 12), "帧号必须归一成 int（信号/调用方可能给字符串）"
