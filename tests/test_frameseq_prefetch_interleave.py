# -*- coding: utf-8 -*-
"""预取窗口的请求完整性：停播→再起播、乱序到货、看门狗重发、坏帧交付。

## 为什么（Astra 终审，阻断项 E）

``_prefetch_window`` 的文档写着"在途 + 已到货 ≤ ``PREFETCH_LOOKAHEAD``"，``_request``
也确实按"已到货/在途"去重。但去重只在**稳态**被验证过（``test_frameseq_prefetch_
lookahead.py`` 用的是假 worker、顺序交付、不跨停播）。真实产品里的交错是：

1. 停播（``stop()`` 清 ``_pending``、保留 ``_inflight``）→ 再起播（窗口重新锚到 0）；
2. 乱序到货（窗口内后面的帧先到）；
3. 看门狗到点重发同一帧（清在途标记后重投）；
4. 坏帧交付（``_on_loaded`` 拿到空图后早退，不续窗）。

这四条各自都可能把"请求完整性"弄坏：重复请求（同一帧解两遍）、漏请求（窗口
被吃掉、播放等一张永远不会来的图）、驻留峰值破上界。本文件用**真实的
``_PrefetchWorker``（共享 QThread + 真事件循环）**把这四条逐一压出来，并断言：

- ① 同一帧不会在"上一次请求还没交付"时被再次请求（看门狗重发是显式例外，且只一次）；
- ② 整圈播放不漏请求：0..N-1 每一帧都投递过、都送达过；
- ③ ``_pending + _inflight`` 的峰值不超过 ``PREFETCH_LOOKAHEAD``；
- ④ 坏帧不让播放链崩、不让在途集合无界增长，重试永远是"在上一次交付之后"。

e2e 四条之外还有一组**确定性**用例（``窗口前移`` 小节）：真实 worker 的交付时序在
快慢机器上不同，靠它压"起播第一拍早于帧 0 交付"这条交错会时红时绿。那组的做法是
停掉帧表定时器、交付全部囤在 ``DeliveryTap`` 里，由测试逐拍决定"先推进还是先交付"
——产品路径（``_request`` 记账、``_on_loaded``、``_advance``、看门狗）一步不换。

时序纪律（AGENTS.md）：不 sleep 赌时序——墙上时钟经 ``frameseq_clip._now`` 注入，
事件循环用"轮询事件 + 宽预算"同步（``_pump``）。
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Qt, Slot
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet import frameseq_clip, perf_stats
from pet.frameseq_clip import FrameSeqClip
from tests.test_frameseq_clip import _make_frames

app = QApplication.instance() or QApplication([])

#: 轮询预算（宽）：CI 慢 runner 上真实 worker 的一次解码往返也可能要几十毫秒。
PUMP_TIMEOUT_S = 15.0


def _pump(predicate, timeout_s: float = PUMP_TIMEOUT_S) -> bool:
    """跑事件循环直到 predicate 成立；返回是否成立（不抛，交给调用方断言）。"""
    deadline = time.monotonic() + timeout_s
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return predicate()
        time.sleep(0.001)


class FakeClock:
    """看门狗钟（``frameseq_clip._now`` 的注入点）：不真睡。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, ms: float) -> None:
        self.now += float(ms) / 1000.0


class RequestSpy:
    """按**产品口径**记账：真的调 ``clip._request``，只多记一笔。

    替换 worker 或替换窗口都会让"窗口语义"变成测试自己的实现，所以这里只在
    真实调用外挂一个计数器：``enqueued`` 是真正进了 worker 队列的帧号。
    """

    def __init__(self, clip: FrameSeqClip) -> None:
        self.clip = clip
        self.enqueued: list[int] = []
        self._original = clip._request
        clip._request = self._spy

    def _spy(self, idx: int) -> None:
        outstanding = idx in self.clip._inflight or idx in self.clip._pending
        self._original(idx)
        if not outstanding and idx in self.clip._inflight:
            self.enqueued.append(idx)

    def count(self, idx: int) -> int:
        return self.enqueued.count(idx)


class DeliveryTap(QObject):
    """接住真实 worker 的 ``loaded``，按调用方给的顺序喂给 clip（乱序到货用）。

    直接 ``clip._on_loaded`` 在 GUI 线程执行与产品逐位相同——只是顺序由测试决定，
    这正是"乱序"要压的那一维。``collected`` 也用来核对"每帧只交付一次"。
    """

    def __init__(self, clip: FrameSeqClip) -> None:
        super().__init__()
        self.clip = clip
        self.worker = clip._worker
        self.buffer: list[tuple[int, QImage]] = []
        self.collected: list[int] = []
        self.worker.loaded.disconnect(clip._on_loaded)
        self.worker.loaded.connect(self._collect, Qt.ConnectionType.QueuedConnection)

    @Slot(int, QImage)
    def _collect(self, idx: int, img: QImage) -> None:
        self.buffer.append((idx, img))
        self.collected.append(idx)

    def flush(self, *, reverse: bool = False) -> None:
        items, self.buffer = self.buffer, []
        for idx, img in reversed(items) if reverse else items:
            self.clip._on_loaded(idx, img)

    def restore(self) -> None:
        """把交付连接还给 clip：``close()`` 会按原样断开它，先还原才不产生 libpyside 警告。"""
        try:
            self.worker.loaded.disconnect(self._collect)
        except (RuntimeError, TypeError):
            pass
        self.worker.loaded.connect(self.clip._on_loaded, Qt.ConnectionType.QueuedConnection)


def _residency(clip: FrameSeqClip) -> int:
    return len(clip._pending) + len(clip._inflight)


def _pump_with_tap(tap: "DeliveryTap", predicate, *, reverse: bool = True,
                   timeout_s: float = PUMP_TIMEOUT_S, sample=None) -> bool:
    """跑事件循环，并且每一轮都把截获的交付按指定顺序喂给 clip（乱序到货用）。"""
    deadline = time.monotonic() + timeout_s
    while True:
        app.processEvents()
        if tap.buffer:
            tap.flush(reverse=reverse)
        if sample is not None:
            sample()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return predicate()
        time.sleep(0.001)


@pytest.fixture(autouse=True)
def _perf_stats_off():
    perf_stats.disable()
    perf_stats.reset()
    yield
    perf_stats.disable()
    perf_stats.reset()


def _clip(tmp_path, name: str = "clip", count: int = 60) -> FrameSeqClip:
    d = tmp_path / name
    _make_frames(d, count=count)
    return FrameSeqClip(d)


def test_stop_then_start_keeps_residency_inside_the_window(tmp_path, monkeypatch):
    """停播 → 再起播：上一圈的**在途**请求还在队列里，新窗口不能再吃一份预算。

    ``stop()`` 清 ``_pending``（上一圈已到货的帧）但**保留** ``_inflight``——那是对的，
    清了就会让 ``_request`` 重投一份已在队列里的解码。问题在起播侧：窗口重新锚到
    第 0 帧时，旧的在途请求（例如第 5 圈的下一帧）既不属于新窗口、又会在到货后
    被收进 ``_pending``，于是"在途 + 已到货"= 新窗口 L 帧 + 旧的 1 帧 = L+1。
    """
    lookahead = frameseq_clip.PREFETCH_LOOKAHEAD
    clip = _clip(tmp_path)
    spy = RequestSpy(clip)
    peak = 0
    try:
        assert clip.start() is True
        assert _pump(lambda: clip.currentFrameNumber() >= 5), "起播后必须能推进到第 5 帧"
        peak = max(peak, _residency(clip))
        stale = set(clip._inflight)             # 上一圈还在途的帧号
        assert stale, "停播前必须真有在途请求，否则本用例没压到这条交错"

        clip.stop()
        clip.start()
        peak = max(peak, _residency(clip))
        # 再跑几拍把旧请求的交付也接住：它们若被收进 _pending，峰值就超上界
        _pump(lambda: clip.currentFrameNumber() >= 6)
        for _ in range(20):
            app.processEvents()
            peak = max(peak, _residency(clip))
            if peak > lookahead:
                break

        assert peak <= lookahead, (
            f"停播→再起播把驻留峰值推到 {peak} 帧（上界 {lookahead}）；"
            f"上一圈在途={sorted(stale)}，当前 pending={sorted(clip._pending)} "
            f"inflight={sorted(clip._inflight)}")
    finally:
        clip.close()


def test_out_of_order_arrivals_stay_inside_the_window_and_lose_nothing(tmp_path):
    """乱序到货：窗口内后面的帧先到，驻留峰值不破界，且整圈不漏请求。

    每一拍都把这一批交付**倒序**喂给 clip（真 worker 解出来的图，只是顺序反了），
    然后核对：0..N-1 每一帧恰好请求一次、恰好交付一次。
    """
    lookahead = frameseq_clip.PREFETCH_LOOKAHEAD
    count = 40
    clip = _clip(tmp_path, count=count)
    spy = RequestSpy(clip)
    tap = DeliveryTap(clip)
    peak = 0

    def sample() -> None:
        nonlocal peak
        peak = max(peak, _residency(clip))

    try:
        assert clip.start() is True
        assert _pump_with_tap(
            tap, lambda: clip.currentFrameNumber() >= count - 1, sample=sample), (
                f"乱序到货下播放没有走完整圈（停在帧 {clip.currentFrameNumber()}）")

        assert peak <= lookahead, (
            f"乱序到货把驻留峰值推到 {peak} 帧（上界 {lookahead}）："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
        # ② 不漏请求 / ① 不重复请求：整圈每帧恰好一次
        expected = list(range(count))
        assert sorted(set(spy.enqueued)) == expected, (
            f"有帧从没被请求过：缺 {sorted(set(expected) - set(spy.enqueued))}")
        assert sorted(tap.collected) == expected, (
            f"有帧从没交付过：缺 {sorted(set(expected) - set(tap.collected))}")
        assert len(spy.enqueued) == len(expected), (
            f"有帧被请求了不止一次：{sorted(i for i in set(spy.enqueued) if spy.count(i) > 1)}")
        assert len(tap.collected) == len(expected), (
            f"有帧被交付了不止一次：{sorted(i for i in set(tap.collected) if tap.collected.count(i) > 1)}")
    finally:
        tap.restore()
        clip.close()


def test_watchdog_resends_a_stalled_frame_exactly_once(tmp_path, monkeypatch):
    """看门狗超时重发：同一帧只重投一次，且重投**之后**播放能继续。

    交付被压在 GUI 事件队列里（故意不 pump）＝ 实机"GUI 线程被占住"的形态：请求
    还在 ``_inflight`` 里、图已经解完但没进 clip。看门狗到点清标记重发一次；
    再调一次 ``_advance`` 不得再发（计时已重置，不能变成刷屏风暴）。
    """
    clock = FakeClock()
    monkeypatch.setattr(frameseq_clip, "_now", clock)
    clip = _clip(tmp_path, count=30)
    spy = RequestSpy(clip)
    try:
        assert clip.start() is True
        assert _pump(lambda: clip.displayedFrameNumber() == 0), "第 0 帧必须真的上屏"
        # 从这里开始不再 pump：worker 的交付只会排在 GUI 队列里（"GUI 被占住"）。
        # 先把已到货的帧消费掉，直到播放真的停在某个还没到货的帧上——那才是看门狗
        # 的观测条件（在途有它、pending 没有它）。
        for _ in range(30):
            if clip._awaiting >= 0:
                break
            clip._advance()
        assert clip._awaiting >= 0, (
            f"没能造出等待态：pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
        awaited = clip._awaiting
        before = clip.currentFrameNumber()
        assert awaited in clip._inflight, (awaited, sorted(clip._inflight))

        clock.advance_ms(frameseq_clip.PREFETCH_STALL_MS + 1.0)
        clip._advance()                          # 到点：看门狗重发同一帧
        assert spy.count(awaited) == 2, (
            f"看门狗应当只重发一次帧 {awaited}，实测 {spy.count(awaited)} 次：{spy.enqueued}")

        clip._advance()                          # 计时已重置：不得再重发
        assert spy.count(awaited) == 2, (
            f"看门狗在同一个等待窗口里重发了不止一次：{spy.enqueued}")

        # 恢复交付：播放必须继续（重发/迟到两种交付都不能把链卡死，也不能留下
        # 一份"迟到交付"变成常驻 pending）
        assert _pump(lambda: clip.currentFrameNumber() > before), (
            f"看门狗重发后播放没有恢复（停在帧 {clip.currentFrameNumber()}）")
        assert _residency(clip) <= frameseq_clip.PREFETCH_LOOKAHEAD, (
            f"看门狗路径把驻留推到 {_residency(clip)} 帧："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
    finally:
        clip.close()


def test_bad_frame_delivery_does_not_break_the_playback_chain(tmp_path, monkeypatch):
    """坏帧交付：不崩、不把在途集合撑大、重试永远在上一次交付之后。

    做法是真的坏一帧：把该帧的文件内容替换成非图片字节（``QImage`` 解出来是空图），
    worker 的交付路径与产品逐字相同。产品对空图的态度是"保持现状、不续窗"，
    于是一旦停在坏帧上，播放会一直等它——本用例钉住的是**有界**：每次重试都在
    上一次交付之后（不存在同时在飞的两份请求），驻留不越界。
    """
    clock = FakeClock()
    monkeypatch.setattr(frameseq_clip, "_now", clock)
    clip = _clip(tmp_path, count=30)
    # 帧 3 坏掉（其它帧照旧可解）
    bad = clip._frames[3]
    with open(bad, "wb") as handle:
        handle.write(b"not a webp at all")
    spy = RequestSpy(clip)
    peak = 0
    try:
        assert clip.start() is True
        deadline = time.monotonic() + PUMP_TIMEOUT_S
        while time.monotonic() < deadline:
            app.processEvents()
            peak = max(peak, _residency(clip))
            # 推进看门狗：真让"停在坏帧"这条路走够几轮重试
            clock.advance_ms(frameseq_clip.PREFETCH_STALL_MS / 2.0)
            clip._advance()
            if spy.count(3) >= 4:
                break
            time.sleep(0.001)

        assert spy.count(3) >= 2, (
            f"停在坏帧上时播放必须继续等它（并重试），实测只请求了 {spy.count(3)} 次")
        assert peak <= frameseq_clip.PREFETCH_LOOKAHEAD, (
            f"坏帧路径把驻留推到 {peak} 帧："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
        # 同一帧不会有两份请求同时在飞：坏帧每次交付（空图）都会把标记摘掉，
        # 于是请求数 ≈ 交付数 + 至多一次在途
        assert len(clip._inflight) <= frameseq_clip.PREFETCH_LOOKAHEAD, sorted(clip._inflight)
        # 播放位置卡在坏帧之前（产品语义：不跳帧），显示槽仍是有效图
        assert clip.currentFrameNumber() < 3, clip.currentFrameNumber()
        img = clip._img
        assert img is not None and not img.isNull(), "坏帧绝不能上屏"
    finally:
        clip.close()


# ------------------------------------------------------------ 窗口前移（确定性）
#
# 上面四条 e2e 用例压的是同一批交错，但真实 worker 的交付时序随机器快慢变化：
# "起播第一拍早于帧 0 交付"这条交错能不能被压到，取决于 41.7ms 的定时器和 2.5ms
# 的解码谁先落地。这一组把时序拿回手里——**停表 + 交付囤在 tap 里**，由测试逐拍
# 决定"先推进还是先交付"，产品路径一步不换（``_request`` 真记账、``_on_loaded``
# 与 ``_advance`` 全走产品实现），因此同一条交错每次都红/每次都绿。

def _quiesce(clip: FrameSeqClip) -> None:
    """停掉帧表定时器：本次播放的每一拍都由测试自己调 ``_advance`` 决定。"""
    clip._timer.stop()


def _collect_into_tap(tap: "DeliveryTap", want: int,
                      timeout_s: float = PUMP_TIMEOUT_S) -> bool:
    """跑事件循环直到 tap 收够 ``want`` 张（worker 真解码，只是不喂给 clip）。"""
    return _pump(lambda: len(tap.buffer) >= want, timeout_s)


def _drive(clip: FrameSeqClip, tap: "DeliveryTap", until, *, sample=None,
           reverse_every: int = 3, timeout_s: float = PUMP_TIMEOUT_S) -> bool:
    """测试自己当定时器：收交付 → 按序喂 clip → 推进一拍，直到 ``until()`` 成立。

    定时器已由 ``_quiesce`` 停掉，所以"谁先落地"完全由这里决定；``sample`` 在
    每一步（收交付前/喂交付后/推进后）各采一次，用来钉"任何时刻"的驻留上界。
    """
    steps = 0
    deadline = time.monotonic() + timeout_s
    while True:
        app.processEvents()                  # worker 的交付落进 tap（不进 clip）
        if sample is not None:
            sample()
        tap.flush(reverse=bool(reverse_every) and steps % reverse_every == 0)
        if sample is not None:
            sample()
        clip._advance()
        if sample is not None:
            sample()
        if until():
            return True
        if time.monotonic() >= deadline:
            return until()
        steps += 1
        time.sleep(0.001)


def test_window_slide_before_the_first_delivery_keeps_the_bound(tmp_path):
    """起播第一拍早于帧 0 的交付：窗口前移必须淘汰旧在途帧，驻留仍是 L。

    这是 e2e「坏帧交付」用例背后**确定性**的根因形态：``start()`` 在帧 0 上等待
    （``_awaiting == _cur == 0``，窗口铺的是帧 0..L-1），定时器先到点 →
    ``_advance`` 把等待位推到帧 1 并按新窗口铺 1..L。旧实现不摘帧 0 的标记，
    并集就是 L+1 帧（实测 4 帧，而 ``PREFETCH_LOOKAHEAD`` 是 3）。
    """
    lookahead = frameseq_clip.PREFETCH_LOOKAHEAD
    clip = _clip(tmp_path, count=20)
    spy = RequestSpy(clip)
    tap = DeliveryTap(clip)
    peak = 0

    def sample() -> None:
        nonlocal peak
        peak = max(peak, _residency(clip))

    try:
        assert clip.start() is True
        _quiesce(clip)
        # 起播窗口：帧 0..L-1 一次铺满，且驻留正好等于窗口深度
        assert sorted(clip._inflight) == list(range(lookahead)), sorted(clip._inflight)
        sample()
        assert peak <= lookahead, f"起播就破了上界：{sorted(clip._inflight)}"

        # worker 解完了，但交付全压在 GUI 队列里（clip 一帧都没收到）
        assert _collect_into_tap(tap, lookahead), f"worker 没有交付：{tap.collected}"
        assert _residency(clip) == lookahead, (
            f"交付没被压住：pending={sorted(clip._pending)} "
            f"inflight={sorted(clip._inflight)}")

        clip._advance()                     # 定时器先到点：等待位从帧 0 推到帧 1
        assert clip._awaiting == 1, clip._awaiting
        sample()
        assert peak <= lookahead, (
            f"窗口前移后驻留 {_residency(clip)} 帧（上界 {lookahead}）："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}；"
            "播放已经走过的帧必须从在途集合里淘汰")
        assert spy.count(0) == 1, (
            f"被淘汰的帧 0 不该被重投，实测请求 {spy.count(0)} 次：{spy.enqueued}")

        # 交付接上（乱序）：播放链照旧往前走，驻留全程在界内
        assert _drive(clip, tap, lambda: clip.currentFrameNumber() >= 4,
                      sample=sample), (
            f"窗口前移后播放链断了（停在帧 {clip.currentFrameNumber()}）")
        assert peak <= lookahead, (
            f"恢复交付后驻留 {peak} 帧（上界 {lookahead}）："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
    finally:
        tap.restore()
        clip.close()


def test_repeated_window_slides_and_out_of_order_arrivals_keep_the_bound(tmp_path):
    """连续前移 + 乱序交付：每一步之后驻留都在上界内，整圈不漏一帧。

    每一轮：收交付 → 按正序/倒序喂给 clip → ``_advance`` 推进一拍，三步之间各采
    一次样。初始那一步刻意"先推进、后交付"，让窗口在旧在途帧上再往前挪一次。
    """
    lookahead = frameseq_clip.PREFETCH_LOOKAHEAD
    count = 24
    clip = _clip(tmp_path, count=count)
    spy = RequestSpy(clip)
    tap = DeliveryTap(clip)
    peak = 0

    def sample() -> None:
        nonlocal peak
        peak = max(peak, _residency(clip))

    try:
        assert clip.start() is True
        _quiesce(clip)
        sample()
        clip._advance()                     # 先推进（此时帧 0..L-1 都还在途）
        sample()

        assert _drive(clip, tap, lambda: clip.currentFrameNumber() >= count - 1,
                      sample=sample), (
            f"连续前移 + 乱序到货下播放没走完整圈（停在帧 {clip.currentFrameNumber()}）")
        assert peak <= lookahead, (
            f"连续前移把驻留推到 {peak} 帧（上界 {lookahead}）："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
        assert sorted(set(spy.enqueued)) == list(range(count)), (
            f"有帧从没被请求过：缺 {sorted(set(range(count)) - set(spy.enqueued))}")
        assert sorted(set(tap.collected)) == list(range(count)), (
            f"有帧从没交付过：缺 {sorted(set(range(count)) - set(tap.collected))}")
    finally:
        tap.restore()
        clip.close()


def test_bad_frame_retry_never_doubles_up_and_keeps_the_bound(tmp_path, monkeypatch):
    """坏帧（确定性）：每次重试都在上一次交付之后，窗口不因重试变宽。

    e2e 那条同型用例压的是"重试真的发生"（含看门狗重发）；这里把看门狗冻住
    （假钟不前进，超时永远到不了），只压**补窗**这条路径的形态：坏帧交付把在途
    标记摘掉之后补窗才重投，因此同一帧不会有两份请求同时在飞（请求数 ≤ 交付数 + 1）。
    """
    lookahead = frameseq_clip.PREFETCH_LOOKAHEAD
    clock = FakeClock()
    monkeypatch.setattr(frameseq_clip, "_now", clock)
    clip = _clip(tmp_path, count=20)
    bad = clip._frames[3]
    with open(bad, "wb") as handle:
        handle.write(b"not a webp at all")
    spy = RequestSpy(clip)
    tap = DeliveryTap(clip)
    peak = 0

    def sample() -> None:
        nonlocal peak
        peak = max(peak, _residency(clip))

    try:
        assert clip.start() is True
        _quiesce(clip)
        assert _collect_into_tap(tap, lookahead), f"worker 没有交付：{tap.collected}"
        tap.flush()
        sample()

        assert _drive(clip, tap, lambda: spy.count(3) >= 4, sample=sample,
                      reverse_every=0), (
            f"停在坏帧上时补窗必须继续重投它，实测只请求了 {spy.count(3)} 次")
        assert peak <= lookahead, (
            f"坏帧路径把驻留推到 {peak} 帧（上界 {lookahead}）："
            f"pending={sorted(clip._pending)} inflight={sorted(clip._inflight)}")
        # 同一帧不会有两份请求同时在飞：坏帧每次交付（空图）都先摘标记，
        # 于是请求数 ≤ 交付数 + 至多一份在途
        assert spy.count(3) <= tap.collected.count(3) + 1, (
            f"帧 3 同时有两份请求在飞：请求 {spy.count(3)} 次、交付 "
            f"{tap.collected.count(3)} 次")
        assert clip.currentFrameNumber() < 3, clip.currentFrameNumber()
    finally:
        tap.restore()
        clip.close()


def test_cancelled_clip_releases_the_window_and_ignores_late_deliveries(tmp_path):
    """取消/关闭：收口后驻留归零，迟到的交付与请求都不再记账。

    ``close()`` 之后不会再有任何交付被消费（``_closed`` 早退），留在 ``_inflight``
    里的标记只会让"驻留"这个账在收口后还挂着几帧。
    """
    clip = _clip(tmp_path, count=12)
    spy = RequestSpy(clip)
    try:
        assert clip.start() is True
        _quiesce(clip)
        assert _residency(clip) == frameseq_clip.PREFETCH_LOOKAHEAD, sorted(clip._inflight)
        sent_before = list(spy.enqueued)

        clip.close()
        assert _residency(clip) == 0, (
            f"收口后仍挂着驻留：pending={sorted(clip._pending)} "
            f"inflight={sorted(clip._inflight)}")

        # 迟到的交付 / 迟到的窗口调整 / 迟到的一拍：一律不记账、不投递
        clip._on_loaded(0, QImage(4, 4, QImage.Format.Format_ARGB32))
        clip._prefetch_window()
        clip._advance()
        assert _residency(clip) == 0, (
            f"收口后的迟到路径又把驻留填回去了：pending={sorted(clip._pending)} "
            f"inflight={sorted(clip._inflight)}")
        assert spy.enqueued == sent_before, (
            f"收口后仍有新请求：{spy.enqueued[len(sent_before):]}")
    finally:
        clip.close()
