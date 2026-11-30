# -*- coding: utf-8 -*-
"""素材池「非播放中 clip 不留像素」不变量回归（内存瘦身第一刀）。

实测背景（.scratch/mem-probe/base-overlay-trace，tracemalloc 口径 B）：
稳态下 50.1MB Python 堆落在 ``pet/webm_clip.py::WebMClip._reader_local``（``frame = next(it)``，
即 reader 解码出来的 RGBA 帧），共 57 块 × 0.879MB —— 恰好是"若干被切走
且不再播放的 clip 各攥着一整条 8 帧队列"。

根因位置在渲染层的 stop 路径（已停播的 clip 只清显示槽、不排空帧队列，见
webm_clip._hard_stop），而 MovieLibrary 是素材池的持有者：本刀在池这一层把
不变量补上——**不在播、且 reader 线程已退出的 clip，不得再持有解码帧与
显示槽像素**。

功能等价论证（为什么不会回退任何功能）：
- 缓冲只可能被该 clip 自己的消费节拍读取；clip 不在播 = 节拍已停，这些帧在
  物理上不可能再被任何路径读取；
- ``start()`` 每次播放都重建缓冲，下一次播放拿到的是全新缓冲，绝不依赖旧
  缓冲里的任何一帧；
- 驻留（``parked``，等 re-arm 续圈）的 reader 仍存活，被 ``reader_alive``
  判据排除，续圈语义零影响；
- 显示槽由 start()/jumpToFrame() 重写，且桌宠显示的是 PetSprite 自己那份
  pixmap，清空已停播 clip 的显示槽不会造成任何可见变化
  （webm_clip._hard_stop 本来就会这么做）。

本文件同时是 ``clip_protocol.IdleFrameReclaim`` 的**消费端回归**：库侧只经
``activity()`` / ``drain_buffered_frames()`` / ``clear_display_frame()`` 驱动
回收，四条判据（在播 / reader 未退出 / 驻留 / 无回收面）逐条钉住。
"""
from __future__ import annotations

import queue
from pathlib import Path

import pet.library as library_mod
from pet import clip_protocol


FRAME_BYTES = 1024


class FakeReaderClip:
    """WebMClip 的最小替身：只暴露池级回收走的那条**公开**面。

    库侧回收的唯一入口是 ``clip_protocol.IdleFrameReclaim``：``activity()`` 一次
    给出"在播 / reader 还活着 / 是否驻留"，``drain_buffered_frames()`` 自己排空
    缓冲并报字节，``clear_display_frame()`` 自己清显示槽。替身照这条公开契约
    实现——**不再**需要库知道 ``_queue`` / ``_running`` / ``_thread`` /
    ``_soft_parked`` 这些播放器私有字段（那正是本批要消掉的反向依赖）。
    """

    def __init__(self, path, parent=None):
        self.path = Path(path)
        self._buffer = queue.Queue(maxsize=8)
        self.playing = False
        self.reader_alive = False
        self.parked = False
        self.display_cleared = 0
        self.warmed_meta = 0
        self.warmed_frame = 0

    # 预热面
    def warm_meta(self):
        self.warmed_meta += 1

    def warm_first_frame(self):
        self.warmed_frame += 1

    # 池级回收面（公开契约）
    def activity(self):
        return clip_protocol.ClipActivity(
            playing=self.playing,
            reader_alive=self.reader_alive,
            parked=self.parked,
        )

    def drain_buffered_frames(self):
        freed = 0
        while True:
            try:
                item = self._buffer.get_nowait()
            except queue.Empty:
                return freed
            freed += len(item[0])

    def clear_display_frame(self):
        self.display_cleared += 1

    def fill_queue(self, frames: int = 3) -> int:
        for index in range(frames):
            self._buffer.put((b'x' * FRAME_BYTES, index))
        return frames * FRAME_BYTES

    def queued(self) -> int:
        return self._buffer.qsize()


class FrameLessClip:
    """只有预热面、没有回收面的替身（GifClip 形态）：池级回收必须跳过它。"""

    def __init__(self, path, parent=None):
        self.path = Path(path)
        self.warmed_meta = 0

    def warm_meta(self):
        self.warmed_meta += 1


def _make_lib(tmp_path, monkeypatch):
    monkeypatch.setattr(library_mod, 'WebMClip', FakeReaderClip)
    videos = tmp_path / 'videos'
    folders = {
        'idle': ['待机呼吸休闲.webm'],
        'click': ['点击回应-开心跃动.webm', '点击回应-害羞惊讶.webm'],
        'random': ['吃白饭.webm', '写代码.webm'],
    }
    for folder, files in folders.items():
        directory = videos / folder
        directory.mkdir(parents=True, exist_ok=True)
        for name in files:
            (directory / name).write_bytes(b'fake')
    return library_mod.MovieLibrary(asset_dir=videos, prewarm_policy='balanced')


def _clips(lib):
    return list(lib.movies().values())


# --------------------------------------------------------------- 回收生效
def test_release_idle_frames_drains_stopped_clip(tmp_path, monkeypatch):
    lib = _make_lib(tmp_path, monkeypatch)
    clip = _clips(lib)[0]
    clip.display_cleared = 0  # 计数归零：构造期的 movie() 回收也会清槽
    expected = clip.fill_queue(3)

    freed = lib.release_idle_frames()

    assert clip.queued() == 0, '已停播且生产者已退出的 clip 不得再攥着解码帧'
    assert freed >= expected, f'应报告回收字节数，实际 {freed} < {expected}'
    assert clip.display_cleared == 1, '显示槽像素也属于同一笔残留'


def test_release_idle_frames_keeps_playing_clip(tmp_path, monkeypatch):
    lib = _make_lib(tmp_path, monkeypatch)
    clip = _clips(lib)[0]
    clip.display_cleared = 0
    clip.fill_queue(2)
    clip.playing = True

    lib.release_idle_frames()

    assert clip.queued() == 2, '正在播放的 clip 缓冲是活数据，绝不能动'
    assert clip.display_cleared == 0


def test_release_idle_frames_keeps_live_reader_clip(tmp_path, monkeypatch):
    """圈末软停驻留（parked）的 reader 仍存活：续圈要靠这条缓冲。"""
    lib = _make_lib(tmp_path, monkeypatch)
    clip = _clips(lib)[0]
    clip.display_cleared = 0
    clip.fill_queue(2)
    clip.parked = True
    clip.reader_alive = True

    lib.release_idle_frames()

    assert clip.queued() == 2
    assert clip.display_cleared == 0


def test_release_idle_frames_reclaims_parked_clip_whose_reader_died(
        tmp_path, monkeypatch):
    """驻留宽限期满后 reader 自行退出：那时缓冲同样不可能再被读到。

    但**显示槽必须保留**——"软停驻留绝不清"是播放器自己的契约（驻留的 clip
    可能仍是当前显示对象、可能被 re-arm 续圈）。这条把"缓冲可排空"与"显示槽
    保留"两个正交判据一起钉住。
    """
    lib = _make_lib(tmp_path, monkeypatch)
    clip = _clips(lib)[0]
    clip.display_cleared = 0
    clip.fill_queue(2)
    clip.parked = True
    clip.reader_alive = False   # 宽限期满，reader 已退出

    lib.release_idle_frames()

    assert clip.queued() == 0
    assert clip.display_cleared == 0, '驻留中的显示槽不许清（re-arm 续圈要用）'


def test_release_idle_frames_skips_live_reader_even_when_not_playing(
        tmp_path, monkeypatch):
    lib = _make_lib(tmp_path, monkeypatch)
    clip = _clips(lib)[0]
    clip.fill_queue(1)
    clip.reader_alive = True

    lib.release_idle_frames()

    assert clip.queued() == 1


def test_release_idle_frames_skips_clip_without_reclaim_face(tmp_path, monkeypatch):
    """没有回收面的播放器（GifClip 形态）不参与池级回收，也绝不报错。

    契约面是**可选能力**：缺它就等于"本播放器不攒残留帧"，不是错误。
    """
    lib = _make_lib(tmp_path, monkeypatch)
    lib._movies['frame-less'] = FrameLessClip(tmp_path / 'x.gif')

    assert lib.release_idle_frames() == 0


def test_release_idle_frames_tolerates_broken_clip(tmp_path, monkeypatch):
    """单个素材的对象面坏掉（C++ 侧半销毁等）不得拖垮整池回收。"""
    lib = _make_lib(tmp_path, monkeypatch)
    clips = _clips(lib)
    broken, healthy = clips[0], clips[1]
    healthy.fill_queue(2)

    def _boom():
        raise RuntimeError('C++ object already deleted')

    broken.drain_buffered_frames = _boom  # type: ignore[method-assign]

    lib.release_idle_frames()

    assert healthy.queued() == 0, '一个坏素材不能让其余素材的回收被跳过'


# --------------------------------------------------------------- 触发时机
def test_movie_creation_trims_idle_siblings(tmp_path, monkeypatch):
    """切换动画（movie() 新建 clip）时顺手回收兄弟 clip 的残留帧。

    这是事件驱动的触发点：切走旧 clip 的那一刻就是残留产生的时刻。
    """
    lib = _make_lib(tmp_path, monkeypatch)
    monkeypatch.setattr(lib, '_priority_names', lambda: ([], ['吃白饭']))
    lib.movie('吃白饭')  # 建出该 clip
    idle = lib.movie('写代码')

    stale = lib.movie('点击回应-开心跃动')  # 高优先级 clip：构造期已建
    stale.fill_queue(3)
    assert stale.queued() == 3

    # 新建第三个 clip（模拟切换到新动画）时回收已停播的兄弟。
    # D3.1e：movie() 触发的这条回收按 ``RELEASE_IDLE_THROTTLE_SECS`` 限流
    # （同一拍里 8 只宠各建一个 clip 时只会真扫一次），所以这里把窗口显式
    # 拨过去——断言不变：**该回收的兄弟仍然被回收**。限流本身由
    # ``test_movie_creation_trim_is_throttled_but_still_happens`` 单独钉住。
    monkeypatch.setattr(lib, '_priority_names', lambda: ([], ['吃白饭', '写代码']))
    lib._movies.pop('写代码', None)
    lib._release_idle_at = 0.0
    lib.movie('写代码')

    assert stale.queued() == 0
    assert idle is not None


def test_movie_creation_trim_is_throttled_but_still_happens(tmp_path, monkeypatch):
    """限流：窗口内的连续新建不重复全库扫；窗口过后照样回收（不是"永不扫"）。"""
    from pet import library as library_mod

    lib = _make_lib(tmp_path, monkeypatch)
    monkeypatch.setattr(lib, '_priority_names', lambda: ([], ['吃白饭', '写代码']))
    stale = lib.movie('点击回应-开心跃动')
    stale.fill_queue(3)

    calls: list[int] = []
    real = lib.release_idle_frames
    monkeypatch.setattr(lib, 'release_idle_frames', lambda: (calls.append(1), real())[1])
    monkeypatch.setattr(library_mod, 'RELEASE_IDLE_THROTTLE_SECS', 10.0)

    lib._release_idle_at = 0.0   # 构造期预热建 clip 时已经扫过：先把窗口拨过去
    lib._movies.pop('吃白饭', None)
    lib.movie('吃白饭')          # 第一次：真扫（窗口起点）
    assert len(calls) == 1
    stale.fill_queue(2)
    lib._movies.pop('写代码', None)
    lib.movie('写代码')          # 窗口内：跳过，**帧留在内存里是有界的**（≤ 窗口）
    assert len(calls) == 1
    assert stale.queued() == 2

    lib._release_idle_at = 0.0   # 窗口拨过去
    lib._movies.pop('吃白饭', None)
    lib.movie('吃白饭')
    assert len(calls) == 2       # 窗口过后照样扫
    assert stale.queued() == 0  # 真该释放的帧没被留在内存里


def test_idle_trim_timer_lifecycle(tmp_path, monkeypatch):
    """低频兜底回收定时器：随低优先级预热排期开、随隐藏/关闭停。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    lib = _make_lib(tmp_path, monkeypatch)
    assert not lib._idle_trim_timer.isActive()

    lib.schedule_low_priority_warm()
    assert lib._idle_trim_timer.isActive()

    lib.pause_warm()
    assert not lib._idle_trim_timer.isActive()
    app.processEvents()


def test_idle_trim_timer_timeout_runs_sweep(tmp_path, monkeypatch):
    lib = _make_lib(tmp_path, monkeypatch)
    clip = _clips(lib)[0]
    clip.fill_queue(2)

    lib._on_idle_trim()

    assert clip.queued() == 0


def test_idle_trim_timer_restarts_on_resume_warm(tmp_path, monkeypatch):
    """隐藏→恢复（pause_warm/resume_warm）必须把池级回收定时器一并重启。

    改前 resume_warm 只重启低优先级预热定时器，而 _idle_trim_timer 的唯一
    启动点在 schedule_low_priority_warm——生产中只在建库/角色交接时调。
    首次隐藏后池级兜底回收终身停摆：3 宠库的残留帧（release_idle_frames
    的 10s 兜底）单调增长。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    lib = _make_lib(tmp_path, monkeypatch)
    lib.schedule_low_priority_warm()
    try:
        assert lib._idle_trim_timer.isActive()

        # 两轮完整隐藏/恢复：低优先级批次跑完后 incomplete 为假，回收定时器
        # 照样得活过来（它不该依赖预热是否还有活干）
        for _ in range(2):
            lib.pause_warm()
            assert not lib._idle_trim_timer.isActive(), '隐藏即停（既有语义不变）'
            lib.resume_warm()
            assert lib._idle_trim_timer.isActive(), '恢复显示必须重新开表'

        # 幂等：已开表时重复恢复不得重开（周期不被推后）
        lib.pause_warm()
        lib.resume_warm()
        remaining = lib._idle_trim_timer.remainingTime()
        lib.resume_warm()
        lib.resume_warm()
        assert lib._idle_trim_timer.isActive()
        assert lib._idle_trim_timer.remainingTime() <= remaining, \
            '重复 resume_warm 不得重开定时器'
        app.processEvents()
    finally:
        lib.shutdown()


def test_idle_trim_timer_restarts_on_resume_warm_for_peer_library(
        tmp_path, monkeypatch):
    """兄弟库（预热责任不在本库）的池级回收同样随隐藏/恢复重启。

    三宠同角色 = 三份库：预热责任只由首个库持有，兄弟库不排低优先级预热，
    但**池级回收管的是本库自己的内存**（schedule_low_priority_warm 对兄弟库
    照旧开表）——所以恢复显示时的重启不能藏在"责任持有者"分支后面。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    lib1 = _make_lib(tmp_path, monkeypatch)
    try:
        lib1.schedule_low_priority_warm()
        lib2 = library_mod.MovieLibrary(
            asset_dir=tmp_path / 'videos', prewarm_policy='balanced')
        try:
            lib2.schedule_low_priority_warm()
            assert lib2._warm_peer is True, '第二份库必须是兄弟库，否则本用例没意义'
            assert lib2._idle_trim_timer.isActive()

            lib2.pause_warm()
            assert not lib2._idle_trim_timer.isActive()
            lib2.resume_warm()
            assert lib2._idle_trim_timer.isActive(), '兄弟库的池级回收也必须重启'
            app.processEvents()
        finally:
            lib2.shutdown()
    finally:
        lib1.shutdown()
