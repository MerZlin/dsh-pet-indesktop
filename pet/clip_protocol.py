# -*- coding: utf-8 -*-
"""三套播放器（WebMClip / FrameSeqClip / GifClip）与消费方之间的公共契约。

三个播放器的实现差别很大（ffmpeg reader / 异步预取 / QMovie），但它们被**当成
同一种对象**使用。这份"共同契约"此前只散落在各处 ``getattr(clip, ..., None)``
探测和一句"与 WebMClip 接口兼容"的 docstring 里：少一个成员不会在绑定处报错，
只会在某条冷路径上静默退化（或 AttributeError 落进 Qt 槽，表现成"点了没反应"）。
本模块把它写成可执行的东西：

- ``ClipProtocol``：**三套实现都真正提供**的核心会话契约。每个播放器在自己的
  ``__init__`` 末尾用 ``assert_clip(self)`` 自检——不满足就是编程错误，当场带类名
  抛出（构造即绑定点：库只造这三类播放器）；
- 其余 Protocol 是**可选能力面**：谁有能力谁声明，消费方用 ``isinstance`` 判定，
  不再靠字符串探测猜（``ClipActivitySource`` 活动快照、``ClearableDisplayClip``
  清显示槽、``ParkClearable`` 清圈末软停驻留、``IdleFrameReclaim`` 池级帧回收、
  ``FirstFrameWarmable`` / ``FirstFrameWarmCancellable`` 首帧预热与取消、
  ``SourcePathClip`` 单源文件、``ImageFrameClip`` 零拷贝显示帧）。每个面按**最小
  提问**拆：只问"它在播吗"的消费方不该被迫证明自己会排空缓冲，只清显示槽的
  消费方也不该被要求会清驻留——面拆窄了，替身才只需要实现自己真有的事；
- ``release_clip``：**唯一**的收口顺序实现（close → cleanup → stop）；
- ``ClipActivity`` / ``FirstFrameWarmPolicy``：只读快照与静态声明，取代对播放器
  私有字段（``_queue`` / ``_running`` / ``_thread`` / ``_soft_parked``）的窥探。
  私有字段的名字与含义是**播放器自己的**实现选择；消费方要问的是"它现在在播吗/
  缓冲还会被写吗/这是驻留吗"，那是契约问题，必须有公开且带生命周期含义的答案。
  读法：``clip_activity()`` 给"只问状态、不持有整个回收面"的消费方（缺面 =
  ``None``，缺省归调用方）；已经按 ``IdleFrameReclaim`` 判过整面的消费方
  （``library.release_idle_frames``）直读 ``activity()`` 即可。写法的对应物是
  ``ParkClearable``——驻留标记同样是播放器的实现选择，能读不等于消费方可以按
  字段名去写。

本模块零 Qt 依赖（``tests/test_architecture.py::test_pure_logic_modules_do_not_import_qt``
守这一条）：协议只用 typing/dataclass 表达，不 import 播放器或 Qt 类型。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@runtime_checkable
class ClipProtocol(Protocol):
    """播放器核心会话契约：三套实现都提供的成员，消费方可以直读，无需探测。

    "三套都提供"是这条协议的**准入条件**，不是口号：``assert_clip`` 在每个播放器
    构造完成时逐项检查。刻意不收进来的成员各自落在一个可选能力面里：
    ``clear_display_frame`` 在 ``ClearableDisplayClip``（``IdleFrameReclaim`` 继承
    它）、``warm_first_frame`` 在 ``FirstFrameWarmable``、``close`` 在
    ``release_clip`` 的收口顺序里。

    **消费方直读，不再探测（F6 收口）**：本协议保证的成员在消费方一律直读
    （``clip.start()`` / ``clip.stop()`` / ``clip.jumpToFrame(0)`` /
    ``clip.set_playback_speed(x)`` / ``clip.frameCount()`` 等）。把它们写成
    ``getattr(clip, "名字", None)`` + ``callable()`` 的字符串探测，等于把契约藏进
    字符串：成员改名不会有任何编译期反馈，只会在某条冷路径上静默退回某个缺省。
    守卫是 ``tests/test_clip_contract.py::test_consumers_read_clip_core_members_directly``
    （源码面扫描，``pet_sprite.py`` / ``sprite_behavior.py`` / ``overlay_shell.py`` /
    ``sprite_menu_facade.py`` / ``window.py`` 五处都必须零命中）。
    只读的帧计数口（``pet_sprite._clip_frame_number``、``sprite_behavior`` 的两个
    ``_clip_frame_*``）仍然**容错**：它们是每拍都跑的判据，半销毁播放器
    （``RuntimeError``）与非播放器替身（``AttributeError`` / 成员是 ``None`` 属性导致
    的 ``TypeError``）都不许把异常带进 tick。容错不等于探测——成员名在代码里。

    **已知缺口**：``pause``/``resume`` 只有 WebMClip 与 FrameSeqClip 提供
    （GifClip 用 QMovie 的 start/stop 表达），唯一消费方 ``PetSprite.bind_clip``
    仍按能力可选调用。把它们升级成声明的能力面要连同消费方一起改，本批不做——
    在这里登记，避免下一个人以为"三套都暂停过"或悄悄加一份新的探测。守卫
    ``tests/test_clip_contract.py::test_pause_and_resume_stay_optional`` 钉住"它们
    不在 ``CLIP_MEMBERS`` 里、而消费方仍按能力可选调用"这一对事实。
    """

    def start(self) -> Any:
        """起播。返回 ``False`` = 明确拒绝（素材坏了/进程起不来）；``None`` 按接受处理。"""

    def stop(self) -> None:
        """停播（置停止信号 + 停消费节拍；不销毁对象）。"""

    def frameCount(self) -> int:
        """总帧数（未知时给出 ≥1 的保守值）。"""

    def duration(self) -> float:
        """总时长（秒，已按当前播放速率换算）。"""

    def currentFrameNumber(self) -> int:
        """当前显示帧的源时间线帧号（0-based）。"""

    def currentTimeSeconds(self) -> float:
        """当前显示帧的源时间线时间（秒）。"""

    def currentPixmap(self) -> Any:
        """当前显示帧的 QPixmap；无帧时返回 ``None``。"""

    def jumpToFrame(self, frame_index: int) -> bool:
        """跳帧（低频同步路径）；返回是否成功。"""

    def set_playback_speed(self, speed: float) -> None:
        """写播放速率（用户速率 × 飞行倍率）。"""

    def warm_meta(self) -> None:
        """预热元数据（帧数/时长）；线程安全，可重复调用。"""


#: ``ClipProtocol`` 的成员名：由协议自身导出，避免"协议改了一处、检查表没改"的漂移。
CLIP_MEMBERS: tuple[str, ...] = tuple(
    name for name in dir(ClipProtocol) if not name.startswith("_"))


def assert_clip(obj: object) -> None:
    """断言 ``obj`` 满足 ``ClipProtocol``（结构化检查，失败信息带类名）。

    不写成 ``try/except AttributeError`` 静默跳过：缺成员就是契约违约，而调用方
    是播放器自己的 ``__init__``（刚把自己造完的那一刻）——越早炸、越靠近"这个
    播放器对外承诺了什么"，越容易定位到是谁改了签名。
    """
    missing = [name for name in CLIP_MEMBERS if not callable(getattr(obj, name, None))]
    if missing:
        raise TypeError(
            f"{type(obj).__name__} 不满足 ClipProtocol：缺少可调用成员 {missing}"
            "（见 pet/clip_protocol.py：这三套播放器共同的核心会话契约）")


@dataclass(frozen=True)
class ClipActivity:
    """播放器活动快照：**只读**，反映调用瞬间，不阻塞也不改变播放状态。

    语义按"池级回收要不要动这个 clip"写，而不是按某个播放器的私有字段写：

    - ``playing``：消费节拍在跑（定时器正按帧率交付帧）；
    - ``reader_alive``：本 clip 仍挂着自己的 reader/解码线程，它可能继续往缓冲
      里写帧（含圈末"驻留等续圈"的 reader）；
    - ``parked``：停播是圈末软停驻留（等下一次 ``start()`` 续圈），显示槽
      **必须**保留。

    ``playing or reader_alive`` 为真 = 缓冲是活数据；两者皆假 = 缓冲是遗弃数据
    （下一次 ``start()`` 一定重建）。``parked`` 与"能不能排空"**正交**：驻留
    标记还在但 reader 已退出时缓冲可排空，显示槽仍要留。
    """

    playing: bool
    reader_alive: bool
    parked: bool


@runtime_checkable
class ClipActivitySource(Protocol):
    """可选能力面：能给出只读活动快照（``activity()``）。

    单独声明而不是并进 ``IdleFrameReclaim``：只问"它在播吗 / 它还在解码吗"的
    消费方（fan-out 的发布者存活判定、窗口的共享解码注册判定）不该为了让判定
    成立去实现排空/清槽——面越窄，替身要假装的事越少。
    """

    def activity(self) -> ClipActivity:
        """当前活动快照（只读、无副作用，GUI 线程可随时调）。"""


def clip_activity(clip: object) -> ClipActivity | None:
    """读活动快照的宽容入口；对象不声明该能力时返回 ``None``。

    给"只问一次状态、不持有整个回收面"的消费方用（fan-out 的发布者存活判定、
    窗口的共享解码注册判定）：这类调用点不该为了读一个 bool 去实现/依赖排空与
    清槽。已经按 ``IdleFrameReclaim`` 判过整面的调用点（库级残留帧回收）直读
    ``activity()`` 就行，不必绕这里。

    两个消费方都要"问一次状态、拿不到就按各自缺省"，而缺省**必须不同**（存活
    判定宁可信其活，注册判定按未在播处理）——所以这里只负责读取与兜底，缺省
    留给调用方，避免把两种语义挤进同一个默认值。

    读取本身吞错：``activity()`` 打在 C++ 侧已销毁的半死对象上会抛
    ``RuntimeError``，而这是只读判定，绝不能把异常带进 GUI 槽或 fan-out 的
    源分派。
    """
    if not isinstance(clip, ClipActivitySource):
        return None
    try:
        return clip.activity()
    except Exception:
        logger.debug('读取 clip 活动快照失败: %r', clip, exc_info=True)
        return None


@runtime_checkable
class ClearableDisplayClip(Protocol):
    """可选能力面：能显式清空显示槽（切走后释放原生位图，纯内存优化）。

    单独成一个面而不是只挂在 ``IdleFrameReclaim`` 上：切动画的窗口只想清显示
    槽，不该为此证明自己会排空缓冲，也不该因为不会排空就静默跳过清槽。
    """

    def clear_display_frame(self) -> None:
        """清空显示槽（驻留中不得调用——显示槽属于驻留语义）。"""


@runtime_checkable
class ParkClearable(Protocol):
    """可选能力面：圈末软停驻留可被显式清除（``ClipActivity.parked`` 的写口）。

    只读快照能回答"现在驻留着吗"，回答不了"我要它从头播"。窗口切动画/原地
    重播要求 ``start()`` 走 fresh start，而 ``stop()`` 可能把 clip 停在圈末驻留
    等 re-arm——驻留是**播放器自己的**实现选择，清除它必须由播放器提供一个明确
    入口；窗口按字段名直接写内部标记的话，字段一改名就静默失效，表现成"动画从
    圈边界续播而不是从帧 0 重来"。

    语义：调用后 ``activity().parked`` 为假，下一次 ``start()`` 走 fresh start。
    只有具备圈末驻留机制的播放器（当前仅 ``WebMClip``）声明这个面；GifClip /
    帧序列 / 测试替身没有驻留，本来就没有要清的东西。
    """

    def clear_park(self) -> None:
        """清除圈末软停驻留（保证下一次 ``start()`` 从帧 0 重来）。"""


@runtime_checkable
class IdleFrameReclaim(ClipActivitySource, ClearableDisplayClip, Protocol):
    """可选能力面：池级残留帧回收（``MovieLibrary.release_idle_frames`` 的入口）。

    生命周期（三个方法的调用前提是这条契约的一部分）：

    - ``activity()``（继承自 ``ClipActivitySource``）：任意时刻可调（GUI 线程，
      只读、无副作用）；
    - ``drain_buffered_frames()``：只在 ``activity()`` 报告"非 playing 且非
      reader_alive"时调用——排空缓冲并返回释放的字节数，不改播放时序；
    - ``clear_display_frame()``（继承自 ``ClearableDisplayClip``）：同上，且
      ``parked`` 为真时**不得**调用（显示槽属于驻留语义）。

    没有这个面的播放器（GifClip：QMovie 不留 clip 侧帧缓冲；测试替身）不参与
    池级回收——它们的"残留"本来就不存在。
    """

    def drain_buffered_frames(self) -> int:
        """排空缓冲，返回释放的字节数（调用前提见协议文档）。"""


@runtime_checkable
class FirstFrameWarmable(Protocol):
    """可选能力面：能预热首帧（GifClip 不提供：QMovie 自己按需解帧）。"""

    def warm_first_frame(self) -> None:
        """预热首帧（幂等；可在后台线程调用）。"""


@runtime_checkable
class FirstFrameWarmCancellable(Protocol):
    """可选能力面：能取消**在飞**的首帧预热（隐藏/切角色时用）。

    与 ``FirstFrameWarmable`` 分开问：两个调用点各自只用其中一个能力，合并成
    "两个成员都必须有"会让只实现其中一个的对象在那个调用点静默失效——静默
    失效正是这份契约要消灭的东西。
    """

    def cancel_first_frame_warm(self) -> None:
        """取消在飞的首帧预热。"""


@runtime_checkable
class SourcePathClip(Protocol):
    """可选能力面：由一个源文件驱动的播放器（WebM/Gif）；帧序列没有源文件。"""

    path: Any


@runtime_checkable
class ImageFrameClip(Protocol):
    """可选能力面：能给出零拷贝 QImage 显示帧的播放器（WebM/帧序列）。"""

    def currentImage(self) -> Any:
        """当前显示帧的 QImage（无帧时返回 ``None`` 或空图）。"""


@dataclass(frozen=True)
class FirstFrameWarmPolicy:
    """首帧预热的**静态声明**（类属性，缺省全 False）。

    ``trivial``：首帧冷解码代价可忽略 → 同角色兄弟库不必重复预热；
    ``adoptable``：首帧可被兄弟库取用（预热前值得有界等一等）。
    """

    trivial: bool = False
    adoptable: bool = False


def first_frame_warm_policy(clip: object) -> FirstFrameWarmPolicy:
    """读播放器的首帧预热声明。

    这两个是**类属性声明**而不是能力方法：缺席的含义就是"不声明"，与 ``False``
    逐位等价。所以这里用带缺省的读取，而不是 ``isinstance`` 能力判定——两个
    单标志位各拆一个协议只会把一件声明变成两处判断。
    """
    return FirstFrameWarmPolicy(
        trivial=bool(getattr(clip, "FIRST_FRAME_WARM_TRIVIAL", False)),
        adoptable=bool(getattr(clip, "FIRST_FRAME_WARM_ADOPTABLE", False)),
    )


#: 收口顺序是**契约**，不是风格：close（帧序列：停止接收 → 队列屏障 → 在 worker
#: 自己的线程上销毁 → 排空确认）→ cleanup（WebM：terminate reader/ffmpeg 并按代次
#: 收尾）→ stop（Gif：QMovie 停表）。历史回归（终审 B4）：旧写法 "stop, close,
#: cleanup" 且首个可调用即 break，而每个 clip 都有 stop() —— 于是 close() 永远
#: 不执行，worker 留在共享线程上。
_RELEASE_ORDER: tuple[str, ...] = ("close", "cleanup", "stop")


def release_clip(clip: object) -> str | None:
    """按 ``_RELEASE_ORDER`` 完整释放一个 clip；返回实际跑到的入口名（无 = None）。

    只跑**第一个**可用入口：每个播放器只声明一种完整释放方式，多调一次就是在
    已销毁的对象上做第二遍收尾。半销毁（C++ 侧已删）或收尾抛错不得阻断调用方
    ——异常记 debug 后吞掉（池级收口必须尽力而为，与既有语义一致）。
    """
    for name in _RELEASE_ORDER:
        entry = getattr(clip, name, None)
        if not callable(entry):
            continue
        try:
            entry()
        except Exception:
            logger.debug("释放 clip 时 %s() 失败: %r", name, clip, exc_info=True)
        return name
    return None
