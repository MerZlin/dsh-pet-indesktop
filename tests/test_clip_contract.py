# -*- coding: utf-8 -*-
"""播放器公共契约（``pet/clip_protocol.py``）与共享节拍（``pet/clip_interval.py``）。

三套播放器（WebMClip / FrameSeqClip / GifClip）被**当成同一种对象**使用，但这份
共同契约此前只散在 ``getattr(clip, ..., None)`` 探测和一句"与 WebMClip 接口兼容"
的 docstring 里：少一个成员不会在绑定点报错，只会在某条冷路径上静默退化。本文件
把契约钉成可执行的东西：

1. **三套真实现都满足核心会话契约**；缺成员的对象被 ``assert_clip`` 带类名拒绝；
2. **池级回收与活动判定只走公开面**（``activity()`` / ``drain_buffered_frames()`` /
   ``clear_display_frame()``）——消费方（``MovieLibrary`` / ``decode_fanout`` /
   ``window`` / ``sprite_behavior``）源码里不得再出现播放器私有字段；
3. **能力面按最小提问拆**：只问"在播吗"、只清显示槽、只清驻留的消费方各自只需
   要一个面，替身不必实现与自己无关的方法；缺面的对象按各调用点的缺省退化；
4. **节拍三方法只有一份实现**：纯决策真值表 + 两个播放器的真 QTimer 行为一致，
   且"运行中绝不重设 QTimer"这条时序约束被逐条钉住（它对帧管线是性能敏感契约）。

纪律：播放器只构造、不 start（测试不许派生 ffmpeg 进程）；每个 clip 在
``finally`` 里走 ``release_clip``，不留 reader/worker。
"""
from __future__ import annotations

import ast
import re
import threading
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pet import clip_interval, clip_protocol
from pet.frameseq_clip import FrameSeqClip
from pet.library import GifClip
from pet.webm_clip import WebMClip
from tests.test_clip_current_image import _MIN_GIF

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _webm_clip(tmp_path) -> WebMClip:
    # 构造不读文件（元数据/首帧全部惰性）：路径只作身份，测试不派生 ffmpeg。
    return WebMClip(tmp_path / 'clip.webm')


def _frameseq_clip(tmp_path) -> FrameSeqClip:
    # 缺 meta/帧同样可构造（帧表按需现推，0 帧 = 空素材目录）。
    return FrameSeqClip(tmp_path / 'frames')


def _gif_clip(tmp_path) -> GifClip:
    path = tmp_path / 'one.gif'
    path.write_bytes(_MIN_GIF)
    return GifClip(path)


def _player_stub(**overrides):
    """满足核心契约的假播放器；``overrides`` 用来精确抽掉/换掉某一个成员。"""
    cls = type('StubPlayer', (), {
        name: (lambda self, *args, **kwargs: None)
        for name in clip_protocol.CLIP_MEMBERS
    })
    for name, value in overrides.items():
        setattr(cls, name, value)
    return cls()


# ============================================================ 核心会话契约
def test_contract_members_are_what_all_three_players_share():
    """成员表由协议自身导出：改动它就是一次显式的契约变更，必须在这里同时改。"""
    assert set(clip_protocol.CLIP_MEMBERS) == {
        'start', 'stop', 'frameCount', 'duration', 'currentFrameNumber',
        'currentTimeSeconds', 'currentPixmap', 'jumpToFrame',
        'set_playback_speed', 'warm_meta',
    }


def test_three_real_players_satisfy_the_contract(app, tmp_path):
    """三套真实现（最小实例）都过同一条断言——这是"共同契约"的准入条件。"""
    clips = [_webm_clip(tmp_path), _frameseq_clip(tmp_path), _gif_clip(tmp_path)]
    try:
        for clip in clips:
            clip_protocol.assert_clip(clip)
    finally:
        for clip in clips:
            clip_protocol.release_clip(clip)


def test_reclaim_face_is_optional_and_only_the_buffered_players_have_it(app, tmp_path):
    """池级回收面是可选的：QMovie 不留 clip 侧缓冲，所以 GifClip 不声明它。"""
    webm, frameseq, gif = (_webm_clip(tmp_path), _frameseq_clip(tmp_path),
                           _gif_clip(tmp_path))
    try:
        assert isinstance(webm, clip_protocol.IdleFrameReclaim)
        assert isinstance(frameseq, clip_protocol.IdleFrameReclaim)
        assert not isinstance(gif, clip_protocol.IdleFrameReclaim)
    finally:
        for clip in (webm, frameseq, gif):
            clip_protocol.release_clip(clip)


def test_activity_and_display_faces_are_narrower_than_the_reclaim_face():
    """面按最小提问拆：有 ``activity()`` 不等于有排空/清槽，反之亦然。

    这条守的是"替身不必实现无关方法"：消费方若都按 ``IdleFrameReclaim`` 判定，
    一个只会报"在播吗"的替身就会在整条链上静默失效。
    """

    class ActivityOnly:
        def activity(self):
            return clip_protocol.ClipActivity(
                playing=True, reader_alive=False, parked=False)

    class DisplayOnly:
        def clear_display_frame(self):
            pass

    activity_only, display_only = ActivityOnly(), DisplayOnly()
    assert isinstance(activity_only, clip_protocol.ClipActivitySource)
    assert not isinstance(activity_only, clip_protocol.IdleFrameReclaim)
    assert not isinstance(activity_only, clip_protocol.ClearableDisplayClip)

    assert isinstance(display_only, clip_protocol.ClearableDisplayClip)
    assert not isinstance(display_only, clip_protocol.IdleFrameReclaim)
    assert not isinstance(display_only, clip_protocol.ClipActivitySource)


def test_clip_activity_accessor_returns_none_when_the_face_is_missing():
    """``clip_activity`` 是唯一读法：缺面返回 None（缺省归调用方），且吞掉读取异常。

    两件事都必须钉住：调用方各按自己的缺省（存活判定宁可信其活、注册判定按
    未在播），而 C++ 侧已销毁的半死对象抛 RuntimeError 时也不能把异常带进
    GUI 槽或 fan-out 的源分派。
    """
    class NoFace:
        pass

    class HalfDestroyed:
        def activity(self):
            raise RuntimeError('Internal C++ object already deleted')

    assert clip_protocol.clip_activity(NoFace()) is None
    assert clip_protocol.clip_activity(HalfDestroyed()) is None
    assert clip_protocol.clip_activity(object()) is None


def test_webm_park_is_readable_as_snapshot_and_clearable_through_the_port(app, tmp_path):
    """驻留：能读（``activity().parked``）也要能清（``ParkClearable.clear_park``）。

    只有读法没有写法时，窗口就只能去写播放器的私有字段——那正是"字段一改名就
    静默失效"的来源。没有驻留机制的播放器不声明这一面。
    """
    webm, frameseq, gif = (_webm_clip(tmp_path), _frameseq_clip(tmp_path),
                           _gif_clip(tmp_path))
    try:
        assert isinstance(webm, clip_protocol.ParkClearable)
        assert not isinstance(frameseq, clip_protocol.ParkClearable)
        assert not isinstance(gif, clip_protocol.ParkClearable)

        webm._soft_parked = True            # 圈末驻留（reader 在圈边界等 re-arm）
        assert webm.activity().parked is True
        webm.clear_park()
        assert webm.activity().parked is False
        webm.clear_park()                   # 幂等：无驻留时也是 no-op
        assert webm.activity().parked is False
    finally:
        for clip in (webm, frameseq, gif):
            clip_protocol.release_clip(clip)


def test_assert_clip_names_the_class_and_the_missing_member():
    with pytest.raises(TypeError) as excinfo:
        clip_protocol.assert_clip(_player_stub(start=None))
    message = str(excinfo.value)
    assert 'StubPlayer' in message, '失败信息必须点名是谁违约（否则没法定位）'
    assert "'start'" in message, '失败信息必须点名缺哪一个成员'


def test_assert_clip_passes_a_conforming_player():
    clip_protocol.assert_clip(_player_stub())


def test_construction_self_checks_the_contract(app, tmp_path):
    """自检**活性**用例：把成员从子类里抽掉，构造必须当场带类名拒绝。

    没有这条，"构造处自检"可以静默消失而所有用例照旧全绿——那正是本批要消灭的
    失效模式。
    """

    class BrokenWebM(WebMClip):
        start = None            # 覆盖成不可调用：契约立刻不成立

    with pytest.raises(TypeError) as excinfo:
        BrokenWebM(tmp_path / 'clip.webm')
    message = str(excinfo.value)
    assert 'BrokenWebM' in message
    assert "'start'" in message


# ============================================================ 收口顺序
def test_release_clip_runs_close_first():
    """close 优先是契约（帧序列的 worker 退役协议在 close 里；stop 只是停表）。"""
    calls: list[str] = []

    class AllEntries:
        def close(self):
            calls.append('close')

        def cleanup(self):
            calls.append('cleanup')

        def stop(self):
            calls.append('stop')

    assert clip_protocol.release_clip(AllEntries()) == 'close'
    assert calls == ['close'], '第一个可用入口即停：多调一次是撞已销毁对象的第二遍收尾'


def test_release_clip_falls_back_to_cleanup_then_stop():
    calls: list[str] = []

    class CleanupOnly:
        def cleanup(self):
            calls.append('cleanup')

        def stop(self):
            calls.append('stop')

    class StopOnly:
        def stop(self):
            calls.append('stop')

    assert clip_protocol.release_clip(CleanupOnly()) == 'cleanup'
    assert clip_protocol.release_clip(StopOnly()) == 'stop'
    assert calls == ['cleanup', 'stop']


def test_release_clip_without_any_release_entry_is_a_no_op():
    assert clip_protocol.release_clip(object()) is None


def test_release_clip_swallows_release_errors():
    """半销毁/收尾抛错不得阻断池级收口（一个坏 clip 不许拖垮其余 clip）。"""

    class Boom:
        def close(self):
            raise RuntimeError('C++ object already deleted')

    assert clip_protocol.release_clip(Boom()) == 'close'


# ============================================================ 活动快照
def test_webm_activity_maps_playing_parked_and_reader(app, tmp_path):
    """``activity()`` 是库侧唯一的回收判据：三态必须逐个如实映射。"""
    clip = _webm_clip(tmp_path)
    try:
        idle = clip.activity()
        assert (idle.playing, idle.reader_alive, idle.parked) == (False, False, False)

        clip._running = True
        assert clip.activity().playing is True
        clip._running = False

        clip._soft_parked = True
        assert clip.activity().parked is True
        clip._soft_parked = False

        clip._thread = threading.current_thread()   # 活着的线程即"reader 未退出"
        assert clip.activity().reader_alive is True
        clip._thread = None
        assert clip.activity().reader_alive is False
    finally:
        clip.cleanup()


def test_webm_drain_reports_bytes_and_empties_the_queue(app, tmp_path):
    clip = _webm_clip(tmp_path)
    try:
        clip._queue.put((b'x' * 1024, 1))
        clip._queue.put((b'y' * 512, 2))
        clip._queue.put(None)          # 圈末结束标记本身不占像素
        assert clip.drain_buffered_frames() == 1024 + 512
        assert clip._queue.empty()
        assert clip.drain_buffered_frames() == 0   # 幂等：已空
    finally:
        clip.cleanup()


def test_frameseq_activity_is_stopped_until_start_and_drain_reports_nothing(
        app, tmp_path):
    """帧序列没有专属 reader 线程，也没有圈末驻留：缓冲随 ``clear_display_frame`` 走。"""
    clip = _frameseq_clip(tmp_path)
    try:
        activity = clip.activity()
        assert (activity.playing, activity.reader_alive, activity.parked) == (
            False, False, False)
        assert clip.drain_buffered_frames() == 0

        clip._running = True
        assert clip.activity().playing is True
        clip._running = False
    finally:
        clip.close()


# ============================================================ 消费方零私有窥探
_PRIVATE_FIELD_RE = re.compile(r'\b_(queue|running|thread|soft_parked)\b')

#: 播放器私有字段一律不得被这些消费方按名字读写（读法 ``clip_activity()`` /
#: 写口 ``ParkClearable`` / ``ClearableDisplayClip`` 才是契约）。
#:
#: ``pet_sprite.py`` 例外地不在此表：它自己持有一个 ``_thread``（自己的
#: QThread），同名正则会把自有字段误判成窥探。它对 clip 的访问已全部走公开成员。
_CONSUMER_MODULES = (
    'library.py', 'decode_fanout.py', 'window.py', 'window_playback.py', 'sprite_behavior.py',
)


def test_consumers_read_no_player_private_fields():
    """消费方只经公开面驱动播放器：源码里不允许出现这四个私有字段名。

    这是"反向依赖"的机器守卫：私有字段是实现选择，消费方一旦按名字读它，播放器
    就失去改动自由（名字/表示一变，回收/存活/驻留逻辑静默失效）。
    """
    offenders = []
    for name in _CONSUMER_MODULES:
        source = (REPO / 'pet' / name).read_text(encoding='utf-8')
        hits = sorted({m.group(0) for m in _PRIVATE_FIELD_RE.finditer(source)})
        if hits:
            offenders.append(f'pet/{name}: {hits}')
    assert not offenders, (
        '消费方又回退到窥探播放器私有字段（应走 clip_protocol 的公开面）:\n'
        + '\n'.join(offenders))


# ============================================================ 节拍共享实现
def test_plan_apply_does_nothing_for_the_same_interval():
    state = clip_interval.IntervalState(pending=80)
    assert clip_interval.plan_apply(state, 40, current=40, running=True) is None
    assert state.pending is None, '目标已生效：排队的旧值必须撤掉'


def test_plan_apply_queues_while_running_then_lands_in_flush():
    state = clip_interval.IntervalState()
    assert clip_interval.plan_apply(state, 80, current=40, running=True) is None
    assert state.pending == 80, '运行中只排队，绝不重设 QTimer（会重开倒计时）'
    assert clip_interval.plan_flush(state, current=40) == 80
    assert state.pending is None
    assert clip_interval.plan_flush(state, current=40) is None   # 幂等：无排队值


def test_plan_flush_skips_a_value_that_already_landed():
    state = clip_interval.IntervalState(pending=80)
    assert clip_interval.plan_flush(state, current=80) is None


def test_plan_apply_lands_immediately_when_not_running():
    state = clip_interval.IntervalState(pending=80)
    assert clip_interval.plan_apply(state, 50, current=40, running=False) == 50
    assert state.pending is None


def test_plan_set_now_clamps_and_clears_pending():
    state = clip_interval.IntervalState(pending=80)
    assert clip_interval.plan_set_now(state, 0) == 1
    assert state.pending is None


def test_pacing_methods_are_defined_once_and_mixed_into_both_players():
    """三方法只有混入里那一份：播放器自己不得再定义（否则就是两份实现的开端）。"""
    for name in ('_apply_interval', '_flush_pending_interval', '_set_interval_now'):
        assert name in vars(clip_interval.IntervalPacing)
        assert name not in vars(WebMClip), f'WebMClip 又自己定义了一份 {name}'
        assert name not in vars(FrameSeqClip), f'FrameSeqClip 又自己定义了一份 {name}'
        assert callable(getattr(WebMClip, name)) and callable(getattr(FrameSeqClip, name))


def test_both_players_share_the_same_pacing_behaviour(app, tmp_path):
    """同一份实现的两个实例：运行中不重设 QTimer，timeout 入口才落地。"""
    for clip in (_webm_clip(tmp_path), _frameseq_clip(tmp_path)):
        try:
            timer = clip._timer
            timer.stop()
            timer.setInterval(40)
            timer.start()
            try:
                clip._apply_interval(80)          # 运行中：只排队
                assert timer.interval() == 40
                clip._flush_pending_interval()    # timeout 入口：落地
                assert timer.interval() == 80
                timer.stop()
                clip._apply_interval(120)         # 未运行：立即落地
                assert timer.interval() == 120
            finally:
                timer.stop()
        finally:
            clip_protocol.release_clip(clip)


# ============================================================ 核心成员不许再探测（F6）
#: 由 ``ClipProtocol`` 保证的核心成员：消费方**直读**。把它们写成 ``getattr(obj, "名字",
#: None)`` / ``hasattr`` 的字符串探测，等于把契约藏进字符串——成员改名不会有任何编译期
#: 反馈，只会在某条冷路径上静默退回某个缺省（"点了没反应"那一类）。
#:
#: ``pause`` / ``resume`` 刻意**不在**表里：GifClip 用 QMovie 的 start/stop 表达暂停，
#: 它们不是三套实现共有的能力，``PetSprite.bind_clip`` / ``restart_clip`` 仍按能力可选
#: 调用（见 ``test_pause_and_resume_stay_optional``）。
_CORE_PROBE_FILES = (
    'pet_sprite.py', 'sprite_behavior.py', 'overlay_shell.py',
    'sprite_menu_facade.py', 'window.py', 'window_playback.py',
)


def _core_probe_re():
    names = '|'.join(sorted(clip_protocol.CLIP_MEMBERS))
    return re.compile(r'(?:getattr|hasattr)\(\s*[^,()\n]*[\'"](' + names + r')[\'"]')


def test_consumers_read_clip_core_members_directly():
    """F6：核心成员一律直读，消费方源码里不许再出现对它们的 ``getattr``/``hasattr`` 探测。"""
    pattern = _core_probe_re()
    offenders = []
    for name in _CORE_PROBE_FILES:
        source = (REPO / 'pet' / name).read_text(encoding='utf-8')
        hits = sorted({m.group(1) for m in pattern.finditer(source)})
        if hits:
            offenders.append(f'pet/{name}: {hits}')
    assert not offenders, (
        '核心成员又被探测了（三套播放器构造时 assert_clip 已断言，直读即可）:\n'
        + '\n'.join(offenders))


def test_pause_and_resume_stay_optional():
    """``pause``/``resume`` 不是核心成员（GifClip 用 QMovie 表达），消费方仍按能力可选调用。

    把它们升成声明的能力面要连同消费方一起改；在那之前，**不许**因为"三套都暂停过"
    的印象就把它并进 ``ClipProtocol``——GifClip 会让那个前提当场不成立。
    """
    assert 'pause' not in clip_protocol.CLIP_MEMBERS
    assert 'resume' not in clip_protocol.CLIP_MEMBERS
    source = (REPO / 'pet' / 'pet_sprite.py').read_text(encoding='utf-8')
    assert 'getattr(clip, "pause", None)' in source, '暂停仍是可选能力：按能力取，取不到就跳过'
    assert 'getattr(clip, "resume", None)' in source


def test_frame_counter_readers_tolerate_non_players_but_read_the_member():
    """两个帧号读取口直读核心成员，且只对**非契约对象**降级（负例替身靠这条活着）。

    ``tests/test_sprite_idle_tail.py::NoFrameApiClip`` 刻意把 ``frameCount`` /
    ``currentFrameNumber`` 摆成 ``None`` 属性：它测的就是"读不到帧号时回退旧墙钟语义"。
    把这类负例补成"能力齐全"的假播放器，会让那条降级路径再也没人走。
    """
    from pet import pet_sprite, sprite_behavior

    class Degraded:
        frameCount = None
        currentFrameNumber = None

    class NotAClip:
        pass

    assert sprite_behavior.BehaviorController._clip_frame_count(Degraded()) == 0
    assert sprite_behavior.BehaviorController._clip_frame_index(Degraded()) == -1
    assert pet_sprite._clip_frame_number(Degraded()) is None
    assert sprite_behavior.BehaviorController._clip_frame_count(NotAClip()) == 0
    assert sprite_behavior.BehaviorController._clip_frame_index(NotAClip()) == -1
    assert pet_sprite._clip_frame_number(NotAClip()) is None


def test_negative_doubles_keep_their_missing_member():
    """负例替身不许被"补成能力齐全"：缺的那个成员正是它们要测的东西。

    判据走 AST 而不是找字面量：这些类的 docstring 里就写着"缺 finished 信号"，
    按文本找会把自己的说明当成实现。
    """
    def class_body(relative: str, name: str) -> ast.ClassDef:
        tree = ast.parse((REPO / relative).read_text(encoding='utf-8'))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == name:
                return node
        raise AssertionError(f'{relative} 里没有 {name}')

    def members(node: ast.ClassDef) -> set[str]:
        names = set()
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(child.name)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                for target in (child.targets if isinstance(child, ast.Assign) else [child.target]):
                    if isinstance(target, ast.Name):
                        names.add(target.id)
        return names

    for relative, name in (
        ('tests/test_pet_sprite.py', 'NoFinishedClip'),
        ('tests/test_sprite_idle_tail.py', 'NoSignalClip'),
    ):
        assert 'finished' not in members(class_body(relative, name)), (
            f'{name} 又补上了 finished 信号：它测的就是"缺该信号时 bind 不报错"'
        )

    no_frame_api = class_body('tests/test_sprite_idle_tail.py', 'NoFrameApiClip')
    values = {}
    for child in no_frame_api.body:
        if isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = child.value
    for member in ('frameCount', 'currentFrameNumber'):
        assert isinstance(values.get(member), ast.Constant) and values[member].value is None, (
            f'NoFrameApiClip 的 {member} 必须仍是 None 属性：它测的就是"读不到帧号"'
        )
