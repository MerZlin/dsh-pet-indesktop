# -*- coding: utf-8 -*-
"""读取系统当前正在播放的曲目与播放进度（Windows）。

数据来源是 Windows 的 SMTC（System Media Transport Controls）——播放器主动
向系统上报的会话信息。网易云、QQ 音乐、Spotify、酷狗等接入 SMTC 的播放器
都会出现在同一份会话列表里，因此本模块无需为单个播放器做适配。

两个关键差异（实机实测，2026-09）：

- **曲目信息**：接入 SMTC 的播放器基本都能提供 title/artist/album。
- **播放进度**：不一定有。QQ 音乐会上报（position 随播放前进），
  网易云不上报（position/end_time 恒为 0），酷狗按官方文档同样无时间轴。

``position`` 与 ``end_time`` 是**两个独立字段**，不能用一个判据一起回答：``end_time``
是曲目长度（``Track.duration``），``position`` 是当前进度（``Playback.position``）。
"报位置不报时长"的播放器（网络电台、只填 Position 的轻量播放器、某些把 end_time 填 0
的本地播放器）照旧交位置，只把时长如实报 0。

因此 ``Playback.position`` 允许为 ``None``，表示"该播放器不提供进度"，
调用方需回退到本地计时推算。这与同类工具（如 Lyricify）的处理方式一致。

**SMTC 之外还有一个补充源**：foobar2000 默认不注册 SMTC，永远不出现在会话
列表里，所以它额外走"进程 + 主窗口标题"（``pet/music/foobar.py``）。那一路只在
**SMTC 没有在播会话**时被询问（见 :func:`_read_foobar_playback`），返回的
``app_id`` 是 :data:`foobar_playing.FOOBAR_APP_ID`，调用方据此不拿它覆盖 SMTC 的
跟踪位。

本模块只读系统信息，不触碰音频流。
"""

from __future__ import annotations

import asyncio
import logging
import math
import queue
import threading
import time
from dataclasses import dataclass
from functools import lru_cache

from . import foobar as foobar_playing
from .. import platform_facts

log = logging.getLogger(__name__)

# 判定"没有时长 / 没有位置"的阈值：小于该值的一律视为没读到（0 秒不是进度，
# 0 秒也不是曲长）。
_MIN_VALID_DURATION = 0.01

# 新鲜度闸门的阈值：**播放中**超过这么久没有任何时间轴更新，就认为播放器把
# position 与 last_updated_time 一起冻住了，这个 position 不是真进度。
# 汽水音乐实机（issue #338）：起播时写入一次 pos=0.21/end=98.1，之后播放中、
# 跨曲目、跨数分钟都不再变化。正常播放器的推送间隔接近 1 秒（见 _extrapolate），
# 5 秒给了五倍余量；暂停时不判——暂停时位置本来就该冻结。
_STALE_POSITION_SECONDS = 5.0

# "播放器刚写了新位置"的判据（秒）：相邻两拍读到的**原始** Position 相差超过它，
# 就说明播放器确实写下了第二个值——冻结的时间轴写不出第二个值。
#
# 为什么是 50 ms：与 ``lyric_controller.REPORTED_ADVANCE_FLOOR_SECONDS`` 取同一个
# 带宽，那一侧的两边余量已经写清（抖动一侧是 µs~ms，合法播放一侧 0.5 倍速下每拍
# 也有 0.5 秒）。这里只需要"抖动不冒充 seek"，两侧余量只会更大。
_POSITION_JUMP_SECONDS = 0.05

# 已记过"时间轴冻结"的播放器（归一化 app_id）。一个播放器只警告一次，免得每拍
# 刷屏；冻结是播放器行为，不随曲目变化。
_frozen_logged: set[str] = set()

# Windows.Media.MediaPlaybackType
MEDIA_TYPE_UNKNOWN = 0
MEDIA_TYPE_MUSIC = 1
MEDIA_TYPE_VIDEO = 2
MEDIA_TYPE_IMAGE = 3

# 选会话时的类型优先级（越小越优先）：音乐 > 未上报 > 视频。
# 视频排最后是因为它不该进唱歌链路；未上报(Unknown)排在中间——LX Music 这类
# 第三方播放器不上报类型，一刀切过滤会静默误伤（仓库明确反对白名单式误伤）。
_MEDIA_TYPE_RANK = {
    MEDIA_TYPE_MUSIC: 0,
    MEDIA_TYPE_UNKNOWN: 1,
    MEDIA_TYPE_VIDEO: 2,
    MEDIA_TYPE_IMAGE: 3,
}

# 已知浏览器的 SMTC app_id（经 ``normalized_app_id`` 归一：小写、取可执行文件名、
# 去 ``.exe`` 后缀后比较——浏览器被上报成安装路径时同样认得出）。
#
# 为什么需要它：浏览器把网页里的**视频**也上报成 MUSIC(1)——本机实测
# （2026-10）Edge 与 Chromium 播放 B 站视频时 playback_type 恒为 1，
# 页面还声明了空元数据（artist/album 皆空），SMTC 里没有任何字段能把
# "网页视频"与"网页音乐"分开。所以网页视频只能按会话来源（是不是浏览器）
# 否决，而不是按类型。
#
# 这是**否决表不是白名单**：表外的应用一律不受影响（退回旧行为），只有明确
# 认识的浏览器才走浏览器分支；不会因为某个播放器没被登记就被挡掉。
_BROWSER_APP_IDS = frozenset(
    {
        "msedge",
        "microsoftedge",
        "chrome",
        "chromium",
        "firefox",
        "brave",
        "bravebrowser",
        "opera",
        "vivaldi",
        "arc",
    }
)


@dataclass(frozen=True)
class Track:
    """一首曲目的元信息。"""

    title: str
    artist: str
    album: str = ""
    duration: float = 0.0
    playing: bool = False

    def key(self) -> tuple[str, str]:
        """用于判断"是否换了首歌"的标识（大小写归一）。"""
        return (self.title.strip().lower(), self.artist.strip().lower())


@dataclass(frozen=True)
class Playback:
    """一次采样结果：曲目 + 播放进度。

    ``position`` 为 ``None`` 表示当前播放器不上报进度（position/end_time 都是 0，
    或时间轴被判冻结），调用方应回退到本地计时推算；``updated_at`` 是读到该值的
    本地时刻，供调用方换算。**时长缺失不妨碍位置**：只报 ``position`` 不报
    ``end_time`` 的播放器照旧给位置，``track.duration`` 如实为 0。

    ``app_id`` 是该会话的 ``source_app_user_model_id``（如 ``cloudmusic.exe``）。
    调用方把它带回下一次采样，用于"粘住当前跟踪的播放器"——本机实测同时存在
    多个会话时（网易云在播 + 浏览器标签页待机），没有这个标识就有可能在
    两者之间乱跳。

    ``position_anchor`` 是"播放器最后写下的那条时间线"推算出的位置（issue #417）：
    只在时间轴被判冻结（``position`` 交 ``None``）时才有值，表示"采样这一刻大约
    在第几秒"。它**不是**实时真值——拖动进度条、暂停都不会让它动——所以只能当
    基准用，不能当真值用（见 ``_stale_anchor``）。

    ``playback_rate`` 是播放器的播放速率（1.0 = 常速，2.0 = 两倍速；读不到/脏值
    一律 1.0，见 :func:`read_playback_rate`）。SMTC 的时间线语义是「``Position``
    是在 ``LastUpdatedTime`` 那一刻的位置」，所以**每一秒墙钟要走
    ``playback_rate`` 秒位置**（issue #417 原文）；外推、锚点与外推到此刻之后的
    本地时钟推算都按它缩放。修复前整条链写死 1.0，2 倍速用户的位置每秒只走 1 秒。
    """

    track: Track
    position: float | None
    updated_at: float
    app_id: str = ""
    position_anchor: float | None = None
    playback_rate: float = 1.0
    #: 这条采样是否来自**窗口标题源**（不是 SMTC 会话）。多播放器扩表后 ``app_id``
    #: 是真实 exe（``aimp.exe`` 等），光看它已经不能区分"SMTC 会话"与"窗口标题"——
    #: 网易云的 app_id 也是 ``cloudmusic.exe``，两者会撞。调用方据此不把它写进
    #: SMTC 的跟踪位（见 :func:`is_window_source`）。
    window_source: bool = False


def _import_winrt():
    """惰性导入 winrt。缺失（非 Windows / 未装可选依赖）时返回 None。"""
    try:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as _Manager,
        )
    except Exception:
        return None
    return _Manager


# ------------------------------------------------------- manager 复用（issue #404 / #468）
#
# 四个 manager 消费入口（_read_async / _facts_async / _pick_playback_session /
# _play_session_async）统一走 _manager_async：每个入口紧接着都会调一次
# get_sessions()，那就是复用前的活性检查——结果直接用于本拍，不再先空跑一遍
# 探活枚举，也不在探活里吞掉首次失败。get_sessions() 抛错即 _drop_manager()
# 丢当前线程缓存、异常照原样上交（公开入口按既有口径降级），下一拍重新激活一次。
#
# ``request_async()`` 每次都是一次 SMTC 激活往返，本机实测单次 ~5.9ms 墙钟，是一拍
# 采样里最贵的一步（会话枚举 0.003ms、逐字段读取 0.002ms、峰值 COM 0.08ms——全都是
# 微秒级）。它换回来的 manager 本身是进程级单例，会话列表是**活**的（会话增删由
# 系统推送到这个对象上），所以每拍重新激活纯属白付。
#
# 按**线程**缓存，与 ``_LOOP_LOCAL``（线程常驻事件循环）同一纪律：COM 对象的使用面
# 留在创建它的线程里。缓存按 ``_import_winrt()`` 返回的类身份校验——测试把整个
# WinRT 换掉时缓存自然失效，不会串台到上一个用例的假实现。
_MANAGER_LOCAL = threading.local()
# 缓存寿命上限：SMTC 服务重启后旧对象也可能只是"永远返回空列表"而不抛异常，定期换
# 一次（5 分钟一次激活，成本可忽略）给这类失效一个有界出口。
_MANAGER_MAX_AGE_SECONDS = 300.0


async def _manager_async(manager_cls):
    """取当前线程复用的 SMTC manager（类身份 + 寿命校验，失效就重新激活）。"""
    cached = getattr(_MANAGER_LOCAL, "manager", None)
    if (
        cached is not None
        and getattr(_MANAGER_LOCAL, "cls", None) is manager_cls
        and (time.monotonic() - getattr(_MANAGER_LOCAL, "at", 0.0))
        <= _MANAGER_MAX_AGE_SECONDS
    ):
        return cached
    manager = await manager_cls.request_async()
    _MANAGER_LOCAL.manager = manager
    _MANAGER_LOCAL.cls = manager_cls
    _MANAGER_LOCAL.at = time.monotonic()
    return manager


def _drop_manager() -> None:
    """丢掉当前线程缓存的 manager（会话枚举异常后下一拍重新激活）。"""
    _MANAGER_LOCAL.manager = None
    _MANAGER_LOCAL.cls = None
    _MANAGER_LOCAL.at = 0.0


async def _sessions_of(manager) -> list[_SessionSnapshot]:
    """采一轮逐会话快照；失败就丢掉缓存的 manager 并照原样抛出去。

    异常语义不变（调用方各有兜底：``get_now_playing`` 返回 None、探针按"没有会话"
    放行），只是顺手让下一个失败不再复用可能已经坏掉的对象。
    """
    try:
        return _session_snapshots(manager)
    except Exception:
        _drop_manager()
        raise


def player_process_running(exe_name: str) -> bool:
    """指定可执行名的进程是否在跑。纯进程扫描，不碰 WinRT。

    按调用方传入的 exe 名精确匹配，**不维护播放器白名单**——白名单会把
    名单外的播放器（如 LX Music）静默挡掉。
    扫描失败时返回 True（不拦截），宁可多试一次也不误伤。
    """
    wanted = str(exe_name or "").strip().lower()
    if not wanted:
        return False
    try:
        import psutil
    except Exception:
        return True
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                name = str(proc.info.get("name") or "").lower()
            except Exception:
                continue
            if name == wanted:
                return True
    except Exception:
        return True
    return False


def _session_status(session) -> int | None:
    """读会话的播放状态；读不到返回 ``None``（不抛，视作未知）。"""
    try:
        # PlaybackStatus.PLAYING == 4
        return int(session.get_playback_info().playback_status)
    except Exception:
        return None


def _session_app_id(session) -> str:
    try:
        return str(getattr(session, "source_app_user_model_id", "") or "")
    except Exception:
        return ""


def normalized_app_id(app_id: str | None) -> str:
    """归一化 SMTC app_id：**取可执行文件名**、小写、去空白、去 ``.exe`` 后缀。

    实测同一台机器上 app_id 形状不统一（``Chrome`` / ``MSEdge`` /
    ``cloudmusic.exe``），比较前必须归一，否则 ``Chrome`` 与 ``chrome.exe``
    会被当成两个应用。

    取 basename 同样是必须的：有些 Win32 播放器把 app_id 报成**完整安装路径**
    （``C:\\Program Files\\...\\cloudmusic.exe``），只做 ``endswith`` 会让
    "会话在播 / 静音"这条证据与跟踪位永远匹配不上，还会把安装路径带进给用户
    看的文本。取不到文件名（如以分隔符结尾）返回空串——各调用方一律把空串当
    "未知应用"（不否决、不参与匹配），与此前一致。
    """
    value = str(app_id or "").strip().lower().replace("\\", "/")
    value = value.rsplit("/", 1)[-1].strip()
    if value.endswith(".exe"):
        value = value[:-4]
    return value


@lru_cache(maxsize=1)
def _firefox_app_ids() -> frozenset[str]:
    """Read Firefox's registered install identities once per process (Windows).

    Firefox uses an install-path hash as its SMTC AppUserModelID, not its exe
    name. TaskBarIDs records that mapping for both per-user and system installs.
    Inspect both registry views so 32-bit installs work in a 64-bit pet too.
    Never infer browser identity merely from a hex-shaped ID: unknown players
    must remain accepted. A new install is discovered after restarting the pet.
    """
    if not platform_facts.is_windows():
        return frozenset()
    try:
        import winreg
    except ImportError:
        return frozenset()
    identities: set[str] = set()
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(
                    hive, r"Software\Mozilla\Firefox\TaskBarIDs", 0,
                    winreg.KEY_READ | view,
                ) as key:
                    index = 0
                    while True:
                        try:
                            _path, value, kind = winreg.EnumValue(key, index)
                        except OSError:
                            break
                        index += 1
                        if kind == winreg.REG_SZ and isinstance(value, str):
                            identity = normalized_app_id(value)
                            if identity:
                                identities.add(identity)
            except OSError:
                # Missing/inaccessible keys must not disable media detection.
                continue
    return frozenset(identities)


def is_browser_session(app_id: str | None) -> bool:
    """该会话是否来自已知浏览器（见 :data:`_BROWSER_APP_IDS` 的表外放行说明）。

    表外应用一律返回 False——只否决明确认识的浏览器，不做白名单式拦截。
    """
    identity = normalized_app_id(app_id)
    return identity in _BROWSER_APP_IDS or bool(identity and identity in _firefox_app_ids())


def is_foobar_source(app_id: str | None) -> bool:
    """这条采样是否来自 foobar2000 窗口标题源（非 SMTC 会话）。

    调用方据此**不要**把它写进 SMTC 的跟踪位（``tracked_app_id``）：那个位是给
    会话选取用的，塞一个 SMTC 里不存在的 id 会白白丢掉"粘住当前播放器"的能力。

    多播放器扩表后**优先用** :func:`is_window_source`（按采样自带的来源标记判，
    不受 exe 撞名影响）；本函数保留为兼容读法。
    """
    return str(app_id or "").strip().lower() == foobar_playing.FOOBAR_APP_ID


def is_window_source(playback) -> bool:
    """这条采样是否来自窗口标题源（任何已登记的播放器，不只是 foobar2000）。

    为什么不按 ``app_id`` 猜："是不是已知播放器 exe"会把**走 SMTC 的**网易云
    （``cloudmusic.exe``）也判成窗口源，于是歌词控制器不再更新跟踪位——那正是
    "暂停一下跳到浏览器那首歌"的老 bug。来源标记由采样层自己写
    （``Playback.window_source``），兼容 ``is_foobar_source`` 以覆盖不带宽带的
    旧替身（单测直接构造的 ``Playback``）。

    与 :func:`is_supplementary_source` **同一个判据**：两个名字问的是同一件事——
    "这条采样不是 SMTC 会话"。名字保留：调用点与文档都是按"窗口源"说的，改名只会
    制造一次无声的语义漂移。
    """
    return is_supplementary_source(playback)


#: 不上报 SMTC 的播放器（补充源，**已归一**的名字）。今天只有 foobar2000（标题源）；
#: 新增一家只改这一处，别在判定里散着写 ``== foobar2000.exe``。
#:
#: 用 :func:`normalized_app_id` 归一而不是直接比 exe 名：同一个 app_id 可能有
#: ``foo.exe`` / ``Foo.exe`` / 完整安装路径几种形状（见该函数），直接比会在第三种
#: 形状上静默失效。
_SUPPLEMENTARY_APP_IDS = frozenset(
    {
        normalized_app_id(foobar_playing.FOOBAR_APP_ID),
    }
)


def is_supplementary_source(playback) -> bool:
    """这条采样是否来自**补充源**（不上报系统媒体会话的播放器）。

    与 :func:`is_window_source` 的区别是**语义**而不是实现：窗口标题源是补充源的
    一个子集。补充源不在 SMTC 的会话列表里，因此遵守同一条口径：**只在 SMTC 没有
    在播会话时才被询问**，且**都不占 SMTC 的跟踪位**（``tracked_app_id``）。

    判定优先看采样自带的标记（``window_source``），拿不到时回落到
    :data:`_SUPPLEMENTARY_APP_IDS`——单测里直接构造的 ``Playback`` 替身只有
    ``app_id``，这条兼容读法保证判据只有一个（不会出现"产品路径判得对、替身判错"）。
    """
    if bool(getattr(playback, "window_source", False)):
        return True
    identity = normalized_app_id(getattr(playback, "app_id", ""))
    return bool(identity) and identity in _SUPPLEMENTARY_APP_IDS


def _read_media_type(holder) -> int:
    """读 ``playback_type``（读不到一律按 Unknown）。

    属性同时挂在 ``PlaybackInfo`` 与 ``MediaProperties`` 上（两处同值，实测）。
    调用方应把同一个 ``PlaybackInfo`` 对象复用给 :func:`_read_playback_status`
    （见 :func:`_session_snapshot`）——每个会话每次采样只读一次它。

    必须兜住异常：只装 ``winrt-Windows.Media.Control`` 时，访问该属性会因缺少
    定义枚举的 ``winrt-Windows.Media`` 而抛 AttributeError；属性为 None 同样
    按 Unknown。**绝不能让它冒到 `_read_async` 的字段兜底**——那会把整次采样
    变成 None，"读不到类型"就退化成"播放器没了"。
    """
    try:
        value = getattr(holder, "playback_type", None)
        return MEDIA_TYPE_UNKNOWN if value is None else int(value)
    except Exception:
        return MEDIA_TYPE_UNKNOWN


def _read_playback_status(holder) -> int | None:
    """读 ``playback_status``（读不到返回 None，不抛）。"""
    try:
        return int(holder.playback_status)
    except Exception:
        return None


def read_playback_rate(holder) -> float:
    """读播放速率（``PlaybackInfo.playback_rate``）；缺失/脏值一律按常速 1.0。

    为什么需要它（issue #417 原文的修法第一条）：

        current = position + (now - lastUpdatedTime) * playbackRate   # Playing 时

    ``Position`` 是 ``LastUpdatedTime`` 那一刻的位置，2 倍速下每过一秒墙钟位置要
    走两秒。修复前全链按 1.0 假设，于是三处都偏：外推（新鲜时间轴）偏
    (rate−1)×推送间隔、锚点（事件驱动型播放器）偏 (rate−1)×时间戳年龄（可达
    几分钟，整首错位）、本地时钟推算每秒差 (rate−1) 秒（越唱越偏）。

    ``holder`` 既可以是 SMTC 的 ``PlaybackInfo``，也可以是 :class:`Playback`
    自己（控制器每拍读一次）。四种脏值都回 1.0，理由各不同：

    - 读不到 / ``None``：播放器没填这个字段（多数老播放器），只能按常速；
    - ``0`` / 负数：负速率会把位置算成负的、0 速率等于位置永不推进，两者都不是
      真实播放状态；
    - ``NaN`` / ``inf``：会把位置算成 NaN/无穷，下游 ``max(0.0, ...)`` 也救不回来
      （NaN 参与比较恒假），必须在这里挡住。

    **不夹上下限**：真实倍速是 0.5~3 这类小数值，夹带会骗人（夹到 4.0 就等于
    谎报播放器速率）；越界的锚点另有 ``_stale_anchor`` 的"落不进这首歌就丢掉"
    判据兜底，越界的外推另有 ``_extrapolate`` 的曲尾钳位。
    """
    try:
        value = getattr(holder, "playback_rate", None)
        if value is None:
            return 1.0
        rate = float(value)
    except Exception:
        return 1.0
    if not math.isfinite(rate) or rate <= 0.0:
        return 1.0
    return rate


def _source_allows_singing(media_type: int, browser: bool, allow_browser: bool) -> bool:
    """否决规则本体（唯一一份实现，选择器与动画门共用）：

    - 明确 ``VIDEO(2)`` → 否决；
    - ``allow_browser=False``（浏览器开关关）且会话来自已知浏览器 → 否决；
    - 其余（音乐、Unknown、表外应用）→ 放行。
    """
    if media_type == MEDIA_TYPE_VIDEO:
        return False
    if not allow_browser and browser:
        return False
    return True


@dataclass(frozen=True)
class _SessionSnapshot:
    """一个会话的采样快照。

    存在的理由有两条，都是被实测逼出来的：

    1. **每个会话每次采样只读一次** ``PlaybackInfo``：类型、播放状态都从同一份
       读出复用。此前"选会话时读一遍、算类型排名时再读一遍、否决时又读一遍"，
       单会话一次采样读 5 次（HEAD 基线 2 次）——同一份数据反复取是白开销。
    2. 选择阶段就要能问"这个会话能不能进唱歌链路"（见
       :func:`_pick_singing_session`），而那个判断需要类型与来源同时在场。
    """

    session: object
    app_id: str
    media_type: int
    status: int | None
    browser: bool
    #: 播放速率（1.0 = 常速）。与类型/状态同一次 ``PlaybackInfo`` 读出，见
    #: :func:`read_playback_rate`；采样层与控制器都读这一份，不各自再问一次。
    rate: float = 1.0

    @property
    def playing(self) -> bool:
        return self.status == 4  # PLAYING

    def allows_singing(self, allow_browser: bool) -> bool:
        """该会话是否算"歌"（**不看是否在播**：暂停的视频/浏览器会话同样不该被
        当成歌曲显示出来）。"""
        return _source_allows_singing(self.media_type, self.browser, allow_browser)

    @property
    def type_rank(self) -> int:
        return _MEDIA_TYPE_RANK.get(
            self.media_type, _MEDIA_TYPE_RANK[MEDIA_TYPE_UNKNOWN]
        )


def _session_snapshot(session) -> _SessionSnapshot:
    """读一次 ``PlaybackInfo``，把该会话的类型/状态/来源固化下来。"""
    app_id = _session_app_id(session)
    try:
        info = session.get_playback_info()
    except Exception:
        info = None
    return _SessionSnapshot(
        session=session,
        app_id=app_id,
        media_type=_read_media_type(info),
        status=_read_playback_status(info),
        browser=is_browser_session(app_id),
        rate=read_playback_rate(info),
    )


def _session_snapshots(manager) -> list[_SessionSnapshot]:
    return [_session_snapshot(session) for session in manager.get_sessions()]


async def _pick_playing_session(manager, tracked_app_id: str | None = None):
    """选出应跟踪的会话（**传输控制**用：切歌 / 暂停恢复 / 启动播放器）。

    实机常见同时存在多个会话（如网易云在播 + 浏览器标签页待机），必须跟随
    真正在播的那个；但**不能**在用户只是暂停一下的时候跳到别的会话上去。

    规则（按优先级）：
    1. 当前跟踪的会话仍在播 → 保持它（多会话同播时不被抢走）。
    2. 否则取正在播的会话（多个时按会话枚举顺序取第一个）。
    3. 全都没在播 → **留在当前跟踪的会话上**。旧实现直接退回
       ``sessions[0]``，实测那条正是 Chrome（浏览器标签页），于是用户暂停
       网易云的瞬间，桌宠就跳到浏览器里那首歌上去了。
    4. 没有跟踪对象也无人在播 → 退回第一个（保持旧兼容行为）。

    **这是传输控制的选择器，语义与唱歌链路刻意隔离**：用户在看视频时点
    「暂停」就该暂停那个视频，所以这里既不做媒体类型分层、也不做唱歌链路的
    否决（哪怕那句判决是"这不是歌"）。歌词/唱歌用
    :func:`_pick_singing_session`——只有它会在**可接受候选中**重选。
    """
    sessions = list(manager.get_sessions())
    if not sessions:
        return None
    wanted = normalized_app_id(tracked_app_id)
    tracked_session = None
    tracked_status: int | None = None
    playing: list = []
    for session in sessions:
        status = _session_status(session)
        if wanted and normalized_app_id(_session_app_id(session)) == wanted:
            tracked_session, tracked_status = session, status
        if status == 4:  # PLAYING
            playing.append(session)
    if tracked_session is not None and tracked_status == 4:
        return tracked_session
    if playing:
        return playing[0]
    if tracked_session is not None:
        return tracked_session
    return sessions[0]


def _pick_singing_session(
    snapshots: list[_SessionSnapshot],
    tracked_app_id: str | None,
    allow_browser: bool,
) -> _SessionSnapshot | None:
    """在**可接受候选**里为歌词/唱歌链路选会话。

    与传输控制的关键区别：被否决的会话（明确 VIDEO、或开关关时的已知浏览器）
    **在选择阶段就被剔除**，而不是先选出赢家再否决。只否决赢家会漏掉两种情况：

    - 浏览器报 MUSIC(1)，同播的表外音乐播放器（LX Music 报 Unknown）优先级更低
      → 赢家是浏览器 → 否决后整条链路空掉，音乐明明在播却"没有歌"；
    - 两个 MUSIC 会话（浏览器 + 原生播放器）时，赢家随枚举顺序摇摆。

    规则（候选集合内，按优先级）：
    1. 有候选在播 → 先按媒体类型分层（音乐 > 未上报），层内优先当前跟踪的
       候选，否则取该层里枚举顺序最靠前的那个；
    2. 没有候选在播 → 留在被跟踪的候选上（暂停时不跳走）；
    3. 否则取第一个候选（保持旧兼容行为）；
    4. 一个候选都没有（只有视频/被否决的浏览器会话）→ ``None``（与"没有会话"
       同一口径：不显示、不取词、不唱歌）。
    """
    accepted = [s for s in snapshots if s.allows_singing(allow_browser)]
    if not accepted:
        return None
    wanted = normalized_app_id(tracked_app_id)
    tracked = None
    if wanted:
        tracked = next(
            (s for s in accepted if normalized_app_id(s.app_id) == wanted), None
        )
    playing = [s for s in accepted if s.playing]
    if playing:
        best = min(s.type_rank for s in playing)
        tier = [s for s in playing if s.type_rank == best]
        if tracked is not None and tracked.playing and tracked.type_rank == best:
            return tracked
        return tier[0]
    if tracked is not None:
        return tracked
    return accepted[0]


def _window_audio_evidence() -> tuple[tuple, bool]:
    """窗口标题源的**逐进程音频会话佐证**（只读缓存，零 COM；失败即"没有佐证"）。

    为什么不在这里拉起采样：歌词链路只借用唱歌链路已经采到的证据——关掉唱歌动画
    的用户不该因为开歌词而多一条常驻 COM 轮询（与 ``detect._peak_reading`` 的
    ``allow_start=False`` 同口径）。佐证不可用时窗口源行为一位不变。
    """
    try:
        from . import detect as music_detect

        rows, available, _reason = music_detect.audio_evidence(allow_start=False)
    except Exception:
        return (), False
    return (tuple(rows or ()), bool(available))


def _read_foobar_playback(allow_foobar: bool, title_format: str) -> Playback | None:
    """窗口标题补充源：读已登记播放器的主窗口标题，包成一次采样结果。

    三条刻意的口径：

    - **不抢 SMTC 的位**：只有调用方在"SMTC 没有在播会话"时才走到这里
      （见 :func:`_read_async`）；返回的采样带 ``window_source=True``（``app_id``
      是真实 exe），调用方据此不覆盖 SMTC 的跟踪位——光比 exe 名不够，网易云走
      SMTC 时 app_id 也是 ``cloudmusic.exe``。
    - **进度恒为 ``None``**：窗口标题里没有时间轴，交给调用方按本地时钟推算
      （与网易云同一个口径，手动对齐入口照常可用）。
    - **只当"在播"**：窗口标题分辨不出播放状态，能读到的曲目按在播处理；用户
      开着播放器但没在播时可能读到上一首——这是本能力的已知局限，所以开关默认
      关、文案里如实写明。统一判定落地后，"系统没有声音"会让歌词一起冻结，
      这条局限的最坏表现降到"静音时不显示"。

    **逐进程音频会话佐证**（4.5 D4.5-B1）：读取时顺带把音频探针缓存里的会话行
    交给 :func:`foobar.read_track_with_source`——播放器自己静音、或停止后会话
    留在 ``inactive`` 时，标题还挂着上一首但该进程确实没在出声，这一份证据能
    否掉它。证据不可用（探针没跑 / 过期 / 非 Windows）时行为一位不变。
    """
    if not allow_foobar:
        return None
    rows, available = _window_audio_evidence()
    found = foobar_playing.read_track_with_source(
        str(title_format or ""), audio=rows, audio_available=available
    )
    if not found.found:
        return None
    return Playback(
        track=Track(title=found.title, artist=found.artist, playing=True),
        position=None,
        updated_at=time.monotonic(),
        app_id=found.exe or foobar_playing.FOOBAR_APP_ID,
        window_source=True,
    )


def _read_supplementary_playback(
    allow_foobar: bool,
    foobar_title_format: str,
) -> Playback | None:
    """补充源入口：SMTC 没有在播会话时问一次 foobar2000（窗口标题源）。

    为什么收成一个入口：这段判定原先写在 ``_read_async`` 的两个分支里，各一句；
    收成一处之后"什么时候问补充源"只有一个判据，加一家也只改这里。
    """
    return _read_foobar_playback(allow_foobar, foobar_title_format)


class _TimelineMemory:
    """一个播放器**上一拍**读到的原始时间轴字段，以及"它最后一次被写下"的本地时刻。

    为什么需要跨拍记忆：判"时间轴冻结"（issue #338 / #417）只看 ``last_updated_time``
    的年龄，等于假设"播放器每次改 ``Position`` 都会一起重盖时间戳"。事件驱动型播放器
    （LX-Music、多数 Electron 播放器）不满足这个假设：用户拖动进度条时它可能只写
    ``Position``。这时位置是全新的真值，年龄却仍然陈旧 —— 旧实现据此判"冻结"，把
    用户刚 seek 到的位置丢掉，换成一条按陈旧年龄外推出来的锚点（``60 + 30 = 90``），
    控制器收到 ``None`` 就从 seek **之前**的位置接着走；播放器此后不再推送，
    于是一整首歌的歌词停在原地。

    能用的证据只有两条，都在这一层看得见：

    1. ``last_updated_time`` 新鲜（年龄 ≤ :data:`_STALE_POSITION_SECONDS`) —— 按
       SMTC 语义它就是权威（「``Position`` 是 ``LastUpdatedTime`` 那一刻的位置」），
       照旧外推（issue #417 的推外修正靠这一条）；
    2. 原始 ``Position`` 变了（超过抖动带宽 :data:`_POSITION_JUMP_SECONDS`）——
       冻结的播放器写不出第二个值，所以"值变了"本身就是"刚写过"的证据。

    证据 2 只在时间戳不新鲜时才用：时间戳新鲜时它的精度（亚秒级推送间隔）比"这一拍
    刚写过"更准，拿证据 2 覆盖它反而会把 #417 的推外修正抹掉（最多一整拍滞后）。

    实现上只记**一个**量：``written_at``（``time.monotonic()``）。"时间轴年龄"永远是
    ``now - written_at``，冻结判据、外推、锚点三处共用这一个数——三处各算一个年龄正是
    旧实现互相打架的来源。``written_at`` 只前进不后退（:meth:`observe` 取较晚的证据）：
    已经知道它在这个时刻被写过，后面一条更陈旧的时间戳不能把这件事抹掉。
    """

    __slots__ = ("position", "written_at")

    def __init__(self) -> None:
        #: 上一拍读到的原始 ``Position``（秒）；``None`` = 还没采过。
        self.position: float | None = None
        #: "时间轴最后一次被写下"的本地单调时刻；``None`` = 无从判断。
        self.written_at: float | None = None

    def observe(
        self, *, position: float, stamp_age: float | None, now: float
    ) -> float | None:
        """吸收这一拍的原始字段，返回更新后的 ``written_at``。

        ``stamp_age`` 是 ``last_updated_time`` 的年龄；``None`` 表示时间戳缺失/无效
        （1601 纪元等），此时只能靠"值变了"这条证据，首拍则如实返回 ``None``
        （= 无从判断，调用方必须放行，不能当成冻结）。
        """
        moved = (
            self.position is not None
            and abs(position - self.position) >= _POSITION_JUMP_SECONDS
        )
        self.position = position
        candidate: float | None = None
        if stamp_age is not None:
            if moved and stamp_age > _STALE_POSITION_SECONDS:
                # 时间戳说它很久没动，值却说它刚变过：后者是硬证据（死值不会变）。
                candidate = now
            else:
                candidate = now - stamp_age
        elif moved:
            candidate = now
        if candidate is None:
            return self.written_at
        # 时间戳落在未来（播放器时钟偏了）时按"就是现在"算：负年龄会让时间轴永远
        # 显得新鲜，冻结判据再也打不着，而且那条未来时刻会把 written_at 顶死。
        candidate = min(candidate, now)
        if self.written_at is None or candidate > self.written_at:
            self.written_at = candidate
        return self.written_at


#: 每个播放器（归一化 app_id）一份时间轴记忆。进程级、只读时间轴字段，不落盘。
#: 数量上限就是同时接入 SMTC 的应用数量（个位数~几十），无需淘汰。
_timeline_memory: dict[str, _TimelineMemory] = {}


def reset_timeline_memory() -> None:
    """清空时间轴记忆（测试与诊断用；产品路径由 :func:`reset_readers` 一并清）。

    "上一拍的值"只在**连续的采样**里才有意义：换一条读线程（= 新的 COM 公寓、新的
    会话枚举）之后拿旧样本当基准没有任何根据。
    """
    _timeline_memory.clear()


def _write_age(app_id: str, position: float, stamp_age: float | None,
               now: float) -> float | None:
    """把这一拍交给该播放器的记忆，返回"时间轴最后一次被写下"距今多少秒。

    线程口径：``_read_async`` 只跑在专用读线程上、串行执行（见 ``_Reader``），所以
    这里的读改写不需要锁。唯一的并发缝隙是"退役但卡在 COM 里的旧读线程稍后返回"
    ——它那次写入最多让下一拍多信/少信一条样本，且 :func:`reset_readers` 换代时
    整份记忆都会清空，不会长期串台。
    """
    key = normalized_app_id(app_id) or "unknown"
    memory = _timeline_memory.get(key)
    if memory is None:
        memory = _TimelineMemory()
        _timeline_memory[key] = memory
    written_at = memory.observe(position=position, stamp_age=stamp_age, now=now)
    if written_at is None:
        return None
    return max(0.0, now - written_at)


async def _read_async(
    tracked_app_id: str | None = None,
    *,
    allow_browser: bool = True,
    allow_foobar: bool = False,
    foobar_title_format: str = "",
) -> Playback | None:
    manager_cls = _import_winrt()
    if manager_cls is None:
        # 没有 WinRT（非 Windows / 未装可选依赖）：SMTC 无从查起。补充源（foobar
        # 窗口标题）不依赖 WinRT，仍可作补充——不行时才返回 None。
        return _read_supplementary_playback(allow_foobar, foobar_title_format)
    manager = await _manager_async(manager_cls)
    snapshots = await _sessions_of(manager)
    # 这份快照本来就是探针要的那份数据：免费交出去，探针不必再自己枚举一遍
    # （见 _publish_session_facts / _probe_loop 的复用分支，issue #404）。
    _publish_session_facts(snapshots)
    snapshot = _pick_singing_session(snapshots, tracked_app_id, allow_browser)
    # 补充源（foobar 窗口标题）：SMTC 有在播会话时绝不去问（见
    # _read_supplementary_playback）。
    if snapshot is None or not snapshot.playing:
        fallback = _read_supplementary_playback(allow_foobar, foobar_title_format)
        if fallback is not None:
            return fallback
    if snapshot is None:
        # 没有可接受的候选：既可能是"没有会话"，也可能是"只有在播的视频/被否决
        # 的浏览器会话"。两种都与"无标题"同一口径——不显示、不取词、不唱歌。
        return None
    session = snapshot.session

    # 读字段要各自兜住：session 选取与读取之间可能失效，或某个播放器给的
    # 时间轴字段异常（end_time 为 None 等）。让异常冒到最外层会被当成
    # "播放器没了"，控制器于是清空歌词、下一拍重新取词（三次网络请求）。
    try:
        props = await session.try_get_media_properties_async()
        timeline = session.get_timeline_properties()
        end_time = float(timeline.end_time.total_seconds())
        raw_position = float(timeline.position.total_seconds())
    except Exception:
        return None

    # 播放状态来自选择时那个快照（本会话本次采样只读一次 PlaybackInfo）。
    # 读不到状态时按 HEAD 的字段兜底口径处理：整次采样作废，而不是当成"暂停"。
    if snapshot.status is None:
        return None

    title = str(getattr(props, "title", "") or "").strip()
    artist = str(getattr(props, "artist", "") or "").strip()
    if not title and not artist:
        return None

    # 播放器不上报时间轴时 end_time 与 position 恒为 0，此时标记为"无进度"。
    #
    # 时长与位置是 SMTC 里**两个独立字段**，不能用一个判据一起回答：``end_time``
    # 是曲目长度、``position`` 是当前进度。旧实现把 `position` 绑在 `end_time > 0`
    # 上，于是"报位置不报时长"的播放器（网络电台、只填 Position 的轻量播放器、
    # 某些把 end_time 填 0 的本地播放器）被判成"不上报进度"：每一拍读到的真实进度
    # 被丢成 None，歌词改按本地时钟估算、「歌词对齐」整组解灰。
    has_duration = end_time > _MIN_VALID_DURATION
    has_position = has_duration or raw_position > _MIN_VALID_DURATION
    is_playing = snapshot.playing

    now = _mono_now()
    # 时间轴"最后一次被写下"距今多久：跨拍记忆，见 _TimelineMemory。三处判据
    # （外推 / 锚点 / 冻结闸门）共用这一个年龄。
    write_age = _write_age(
        snapshot.app_id, raw_position, _timeline_age_seconds(timeline), now
    )

    position = raw_position if has_position else None
    anchor = None
    if position is not None:
        # 锚点先算：下面那道闸门一旦判出"时间轴冻结"，position 就交成 None 了，
        # 而这条冻住的时间线是"歌已经播了一阵才开歌词"时唯一还存在的真实信息
        # （issue #417）。
        anchor = _stale_anchor(
            position, timeline, is_playing=is_playing, end=end_time,
            rate=snapshot.rate, age=write_age,
        )
        position = _extrapolate(position, timeline, is_playing=is_playing,
                                end=end_time, rate=snapshot.rate, age=write_age)
        # 新鲜度闸门（issue #338）：外推放弃死值之后，还得把"这不是真进度"这件事
        # 明确交出去——否则下游会把它当真值，歌词永远停在第一句、手动对齐也置灰。
        position = _drop_frozen_position(
            position, timeline, is_playing=is_playing, app_id=snapshot.app_id,
            age=write_age,
        )
        if position is not None:
            # 时间轴还新鲜：position 本身就是实时真值，不需要锚点。
            anchor = None

    track = Track(
        title=title,
        artist=artist,
        album=str(getattr(props, "album_title", "") or "").strip(),
        duration=end_time if has_duration else 0.0,
        playing=is_playing,
    )
    return Playback(
        track=track,
        position=position,
        updated_at=now,
        app_id=snapshot.app_id,
        position_anchor=anchor,
        playback_rate=snapshot.rate,
    )


def _extrapolate(
    position: float, timeline, *, is_playing: bool, end: float, rate: float = 1.0,
    age: float | None = None,
) -> float:
    """把采样时刻的 position 外推到"现在"，消除轮询粒度造成的滞后。

    SMTC 的 ``position`` 不是连续快照，而是某个瞬间的采样值，
    ``last_updated_time`` 记录它被采样的时刻。播放器推送间隔可能接近一秒，
    直接用 position 会让歌词比声音慢最多一个间隔——实测 QQ 音乐存在
    不超过 1 秒的音画不同步，正是这个原因。按微软的推荐做法做外推修正：

        位置 ≈ position + (现在 - last_updated_time) × playback_rate

    **乘速率**（issue #417）：``Position`` 是 ``LastUpdatedTime`` 那一刻的位置，
    非 1 倍速下每过一秒墙钟位置要走 ``rate`` 秒，不乘就把倍速下的滞后按常速算了。
    只在正在播放时外推（暂停时位置本就该冻结），并夹到 [0, 总时长] 内。

    ``age`` 是"这条时间轴最后一次被写下"距今多少秒（见 ``_TimelineMemory``）。
    省略时退回时间戳年龄（既有口径）。两者只在"值刚变过、时间戳却没重盖"时不同，
    那时 ``age`` 是 0 → 落在下面的前向偏移判据之外 → 不外推：那个值就是这一刻的
    位置，按陈旧年龄去外推会把用户刚 seek 到的位置再往前推一大截。
    """
    if not is_playing:
        return position
    try:
        delta = _timeline_age_seconds(timeline) if age is None else age
        # 只接受合理的前向偏移：负值或过大值说明时钟/字段异常，宁可不修。
        if delta is None or not (0.0 < delta < 5.0):
            return position
        corrected = position + delta * (rate if rate > 0.0 else 1.0)
        if end > 0:
            corrected = min(corrected, end)
        return max(0.0, corrected)
    except Exception:
        return position


def _utc_now():
    """UTC 当前时间（独立函数便于测试注入）。"""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _mono_now() -> float:
    """本地单调时钟（独立函数便于测试注入：时间轴年龄要用它数）。

    时间戳年龄来自 ``last_updated_time``（UTC），"这一拍"的年龄来自本地单调时钟。
    两者在测试里必须能被同一个虚拟时钟驱动，否则伪造的"戳老了几十秒"配上真实的
    "墙钟走了几毫秒"，跨拍记忆会得出与真实采样完全不同的结论。
    """
    return time.monotonic()


def _timeline_age_seconds(timeline) -> float | None:
    """``last_updated_time`` 距现在多少秒；字段缺失或无效时返回 ``None``。

    返回 ``None`` 表示"无从判断新鲜度"，调用方必须放行——某些播放器给的是
    epoch(1601-01-01) 这类无效值，只装了一部分 winrt 定义时读到的是 ``None``，
    都不该被当成"时间轴冻结"。
    """
    try:
        stamp = timeline.last_updated_time
        if stamp is None or getattr(stamp, "year", 0) < 2000:
            return None
        return _utc_now().timestamp() - stamp.timestamp()
    except Exception:
        return None


def _drop_frozen_position(
    position: float, timeline, *, is_playing: bool, app_id: str = "",
    age: float | None = None,
) -> float | None:
    """播放中但时间轴很久没更新 → 这个 ``position`` 不是真进度，返回 ``None``。

    第三种播放器形态（issue #338，汽水音乐实机）：**有时长、有位置，但位置是死的**。
    网易云完全没有时间轴（position/end_time 恒为 0）走的是另一条分支，酷狗同理；
    只有"报了 end_time 却冻住 position"这种会被旧实现当成"有真进度"，于是每拍都
    拿到 0.21，歌词永远停在第 0.2 秒那一句，而「歌词对齐」因为"有真值"整组置灰。

    返回 ``None`` 与"完全不上报进度"同一口径：调用方回退本地时钟估算，手动对齐
    随之恢复可用。**只在播放中判定**——暂停时位置本来就该冻结。

    ``age`` 是"这条时间轴最后一次被写下"距今多少秒（``_TimelineMemory``）。省略时
    退回时间戳年龄。两者的差别正是这条闸门的第二个缺陷：**位置跳变（用户拖进度条）
    而时间戳没重盖的播放器**，按时间戳年龄会判成冻结，把一条全新的真值换成按陈旧
    年龄外推的锚点，控制器于是从 seek 之前的位置接着走——用户拖完进度条歌词不动。
    记忆里"值变了"就是"刚写过"的硬证据，那一拍 ``age`` 是 0。
    """
    if not is_playing:
        return position
    if age is None:
        age = _timeline_age_seconds(timeline)
    if age is None or age <= _STALE_POSITION_SECONDS:
        return position
    _warn_frozen_timeline(app_id, position, age)
    return None


def _stale_anchor(
    position: float, timeline, *, is_playing: bool, end: float, rate: float = 1.0,
    age: float | None = None,
) -> float | None:
    """时间轴被判冻结时，"播放器最后写下的那条时间线"能给出的位置锚点。

    SMTC 的语义是「``Position`` 是在 ``LastUpdatedTime`` 那一刻的位置」，消费者应
    自行推算（issue #417 原文）。事件驱动型播放器（LX-Music、多数 Electron 播放器）
    只在 play / seek / 切歌时写一次，此后整个播放过程中 ``Position`` 与
    ``LastUpdatedTime`` 都不动——**那条定住的时间线仍然是有效信息**：
    ``position + (现在 - LastUpdatedTime) × playback_rate`` 就是"如果它一直在播，
    现在该在第几秒"。

    **必须乘速率**：这条锚点的年龄可达几分钟（歌播到一半才开歌词），1.5 倍速下
    不乘就是 (rate−1)×age 的整首错位——比"从第 0 秒起算"的偏差还大。

    为什么不直接放进 ``position``：它**不是**实时真值（拖动进度条、暂停都不会让它
    变），冒充真值就会把歌词整体锁死在错的位置，而且手动对齐会被"有真值"置灰。
    所以它只作为**基准**交出去，用来在"歌已经播了一阵才打开歌词"时建立第一个锚点。

    ``age`` 同理是"这条时间轴最后一次被写下"的年龄（``_TimelineMemory``）：用户
    拖动进度条之后，起算点是**那次 seek**，不是那条没重盖的旧时间戳——按旧戳算会把
    锚点整首推后（seek 到 1:00、戳停在 30 秒前 ⇒ 锚点 90 秒）。

    返回 ``None``：暂停中（位置本来就该冻着）、时间戳无效或还新鲜（那时
    ``position`` 本身就是真值）、时间轴缺失、**锚点落不进这首歌**（见下）。超出曲长
    时不再夹到曲尾，而是整个丢掉。

    越界判据里的 ``age >= end`` 用的是**墙钟**年龄、不乘速率：时间轴比整首歌还老，
    说明它根本不属于当前这首（汽水音乐跨曲目都不刷新时间线），与播放快慢无关。
    """
    if not is_playing:
        return None
    if age is None:
        age = _timeline_age_seconds(timeline)
    if age is None or age <= _STALE_POSITION_SECONDS:
        return None
    anchor = position + age * (rate if rate > 0.0 else 1.0)
    if end > 0 and (age >= end or anchor >= end):
        # 两种情况都说明这条时间线不属于当前这首：①时间轴比整首歌还老（汽水音乐跨
        # 曲目都不刷新时间线，issue #338 实机）；②按 SMTC 语义推出来的位置已经越过
        # 曲尾。**旧实现把它夹到 ``end`` 交上去**，控制器拿它当基准就
        # 把歌词直接放到最后一句——比"从第 0 秒起算"更糟（P1-2）。宁可丢掉锚点，
        # 让调用方退回从 0 起算。
        return None
    return max(0.0, anchor)


def _warn_frozen_timeline(app_id: str, position: float, age: float) -> None:
    """每个播放器只警告一次（冻结是播放器行为，不是每拍的偶发事件）。"""
    identity = normalized_app_id(app_id) or "unknown"
    if identity in _frozen_logged:
        return
    _frozen_logged.add(identity)
    log.warning(
        "该播放器不推进播放进度（position 冻结在 %.2fs，%.1fs 没有更新），"
        "已回退按本地时钟估算: %s",
        position, age, app_id or "unknown",
    )


async def _pick_playback_session(tracked_app_id: str | None = None):
    """取当前应操作的 SMTC 会话（优先正在播放的那个）。

    """
    manager_cls = _import_winrt()
    if manager_cls is None:
        return None
    manager = await _manager_async(manager_cls)
    try:
        return await _pick_playing_session(manager, tracked_app_id)
    except Exception:
        _drop_manager()
        raise


async def _skip_async(to_previous: bool) -> bool:
    session = await _pick_playback_session()
    if session is None:
        return False
    # 先看播放器是否真的声明支持切歌：方法存在不代表允许（比如网络电台）。
    controls = session.get_playback_info().controls
    flag = "is_previous_enabled" if to_previous else "is_next_enabled"
    if not bool(getattr(controls, flag, False)):
        return False
    method = (
        session.try_skip_previous_async if to_previous else session.try_skip_next_async
    )
    return bool(await method())


_LOOP_LOCAL = threading.local()


def _run_sync(coro):
    """在调用线程的**常驻**事件循环里跑协程。

    每秒一拍的歌词/会话采样如果各走 ``asyncio.run()``，每拍都要新建并销毁一个
    事件循环（新建循环的开销实测是这条链的大头——py-spy 火焰图上
    ``new_event_loop``/线程引导占了采样线程的近一半）。循环按线程常驻
    （thread-local），WinRT 调用始终落在同一个循环上；线程退出时由解释器回收。

    **只由专用读线程（:class:`_Reader`）与传输控制入口调用**：产品路径上的
    采样读取一律走 :func:`_bounded_read`（期限由另一条线程数）。主线程依旧不许
    调——同步 COM 卡住时 ``run_until_complete`` 会永久阻塞，见
    ``music_lyric_controller`` 的采样线程说明。
    """
    loop = getattr(_LOOP_LOCAL, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _LOOP_LOCAL.loop = loop
    return loop.run_until_complete(coro)


# --------------------------------------------------- 有界读取（防同步 COM 卡死）
#
# ``asyncio.wait_for`` 只能取消**回到事件循环之后**的等待，而这条链上真正会永久
# 卡住的是**同步 COM 调用**：``manager.get_sessions()``、``session.get_playback_info()``、
# ``session.get_timeline_properties()``。它们把事件循环线程本身钉在调用里，超时
# 永远等不到触发点（探针的 ``wait_for`` 对这类卡死一次都触发不了）。而卡住的那次
# COM 调用**不可中断**——线程收不回来，任何"等它收尾"的 join 都会把调用方一起拖住。
#
# 所以期限只能由**另一条线程**数：COM 读取固定在一条专用读线程上跑，调用方按
# 期限等结果，超时就**降级**（``None`` / "没有会话"）并把这条读线程退役；下一次
# 读取换一条新的（新的公寓 = 新的 COM 对象，实测这种卡死按公寓生效）。
#
# 三条边界，缺一条都会退化成新的缺陷：
#
# - **线程数有硬上限**：退役的读线程里可能还卡着一次收不回来的调用，所以"换一条"
#   必须有预算（:data:`SMTC_READ_STUCK_LIMIT`）。超了就降级运行，绝不无限堆线程；
# - **不 join 卡死的线程**：退役只投退出哨兵（:meth:`_Reader.close`）+ 丢引用——
#   空闲的立刻退出（短暂超时那种：调用已经自己回来了），正卡在调用里的在调用
#   返回后自行退出；两条路径都不 join；
# - **正常路径不涨开销**：读线程是常驻的（不是每次新建），每拍只多一次事件交接。

# 单次 SMTC 读取的期限（秒）。正常读取实测 5~10ms（manager 激活 ~5.9ms 是最大头，
# 会话枚举/字段读取都是微秒级），两个数量级余量；更长的等待已经等于"这次读不回"。
SMTC_READ_TIMEOUT_SECONDS = 2.0
# 允许同时"卡住不还"的读线程数。1 = 当前那条，2 = 再加一条已退役的。上限存在的
# 理由：卡死的那次调用收不回来，线程只能留在进程里，不设上限就是无限堆线程。
SMTC_READ_STUCK_LIMIT = 2
# 读线程名：线程数上限的判定与测试都按它数。全部有界 COM 读取共用**一条**公寓
# （AGENTS：COM 对象的使用面留在创建它的线程里），该读线程上只共用一份 manager
# 缓存；直接走 ``_run_sync`` 的控制入口则用各自调用线程的 ``_MANAGER_LOCAL``。
_READER_THREAD_NAME = "smtc-read"

# 读取降级的统一返回值（与"读到 None = 没有会话"不是一回事，故用独立哨兵）。
_READ_DEGRADED = object()


class _ReadJob:
    """一次提交给读线程的读取：协程 + 一次性完成事件。"""

    __slots__ = ("coro", "done", "value", "failed", "abandoned")

    def __init__(self, coro) -> None:
        self.coro = coro
        self.done = threading.Event()
        self.value = None
        self.failed = False
        self.abandoned = False


class _Reader:
    """一条专用 COM 读线程：串行执行提交上来的协程，期限由调用方数。

    **不要在读线程内部再调 :func:`_bounded_read`**：队列是串行的，那样会自己
    等自己。当前没有这种调用（读线程里只跑 ``_read_async`` / ``_facts_async``，
    它们不再往下取帧），加新读取时注意别破坏这条。
    """

    def __init__(self) -> None:
        self._jobs: queue.Queue = queue.Queue()
        #: 收口与提交互斥：投哨兵和投活不许交错，否则活会排在哨兵后面没人跑。
        self._submit_lock = threading.Lock()
        #: 调用方已放弃它（超时/重试）：当前这次调用结束后退出，别再来抢活。
        self.retired = False
        #: 最近一次读取超过期限还没回来（由调用方在超时时置位）。
        self.stuck = False
        self.timeout_logged = False
        self._thread = threading.Thread(
            target=self._run, name=_READER_THREAD_NAME, daemon=True
        )
        self._thread.start()

    def alive(self) -> bool:
        return self._thread.is_alive()

    def submit(self, coro) -> _ReadJob:
        job = _ReadJob(coro)
        with self._submit_lock:
            if self.retired:
                # 已经退役（投过退出哨兵）：线程可能刚吃完哨兵走人，活投进来没人跑。
                # 当场按降级收尾——不把协程留在没人消费的队列里，也不让调用方白等
                # 一整个期限（并发读取时另一条链路可能在退役之后才提交）。
                job.abandoned = True
                job.failed = True
                _close_coro(coro)
                job.done.set()
                return job
            self._jobs.put(job)
        return job

    def close(self) -> None:
        """请它退出：空闲时立刻退出；正卡在调用里则在调用返回后退出。"""
        with self._submit_lock:
            self.retired = True
            self._jobs.put(None)

    def _drain(self) -> None:
        """收尾时把排队的作业标记完成（它们的调用方各自有自己的期限，别让人白等）。"""
        while True:
            try:
                pending = self._jobs.get_nowait()
            except queue.Empty:
                return
            if pending is not None:
                pending.abandoned = True
                _close_coro(pending.coro)
                pending.done.set()

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            if job.abandoned:
                _close_coro(job.coro)
                continue
            try:
                job.value = _run_sync(job.coro)
            except BaseException:
                job.failed = True
            finally:
                job.done.set()
            if self.retired:
                self._drain()
                return


_reader_lock = threading.Lock()
_reader: _Reader | None = None
_stuck_readers: list[_Reader] = []


def _spawn_reader_locked() -> _Reader | None:
    """在锁内新建读线程；已退役却还活着的线程占满预算时返回 ``None``。"""
    global _reader
    # 退役后自己退出的线程要把名额放回来（卡住的那次调用返回后它就会走）。
    _stuck_readers[:] = [reader for reader in _stuck_readers if reader.alive()]
    if len(_stuck_readers) >= SMTC_READ_STUCK_LIMIT:
        return None
    _reader = _Reader()
    return _reader


def _acquire_reader() -> _Reader | None:
    """取一条可用读线程；没有可用且超出预算时返回 ``None``（本次降级）。"""
    global _reader
    with _reader_lock:
        if _reader is not None and not _reader.alive():
            _reader = None
        if _reader is not None and _reader.stuck:
            # 这条读线程上一次读取没在期限内回来：不再往里投活，换一条。
            # 退役必须走 ``close()``（投退出哨兵），不能只置 ``retired``：超时可能
            # 只是**慢**——那次调用随后自己回来了，线程正停在 ``_jobs.get()`` 等活，
            # 没有哨兵就没人叫醒它，它会一直活着被当成"还卡着"占住预算；两次之后
            # 预算漏光，读取永久降级、``retry_reads`` 也救不回来（Astra P2）。
            _reader.close()
            _stuck_readers.append(_reader)
            _reader = None
        if _reader is None:
            return _spawn_reader_locked()
        return _reader


def _warn_read_timeout(reader: _Reader, timeout: float, what: str) -> None:
    """每条读线程只报一次：卡死是环境状态，不该每拍刷屏。

    只报期限与用途（不碰 URL / 异常原文 / 会话标识）——这条链的日志纪律见
    ``lyric.py`` 代理回退那段。
    """
    if reader.timeout_logged:
        return
    reader.timeout_logged = True
    log.warning(
        "SMTC %s 读取超过 %.1fs 未返回：本次按无数据降级，这条读线程不再复用"
        "（同步 COM 调用不可中断，只能换一条线程重试）",
        what, timeout,
    )


def _close_coro(coro) -> None:
    """丢掉一个永远不会跑的协程（避免 "coroutine was never awaited" 警告）。"""
    closer = getattr(coro, "close", None)
    if closer is None:
        return
    try:
        closer()
    except Exception:
        pass


def _bounded_read(coro, *, timeout: float, what: str):
    """在专用读线程上跑一次 COM 读取，**最多等 ``timeout`` 秒**。

    返回读取结果；超时/异常/预算用尽一律返回 :data:`_READ_DEGRADED`
    （调用方各自按"无数据"降级——歌词不显示、门放行，不误伤）。

    绝不抛异常：这条链的任何一层都不该因为第三方 COM 状态影响桌宠本体。
    """
    reader = _acquire_reader()
    if reader is None:
        _close_coro(coro)
        return _READ_DEGRADED
    job = reader.submit(coro)
    if not job.done.wait(timeout):
        with _reader_lock:
            reader.stuck = True
        job.abandoned = True
        _warn_read_timeout(reader, timeout, what)
        return _READ_DEGRADED
    if job.failed:
        return _READ_DEGRADED
    return job.value


def retry_reads(reason: str = "") -> bool:
    """用户重试：放弃当前读线程（若它被判定卡死）并（在预算内）换一条新的。

    返回是否已有可用的新读线程。预算用尽时返回 ``False``——那时再换就是无限堆
    线程，歌词/识别照常**降级**运行（有界、不堵死），恢复只能靠重启应用。

    调用点：用户重新开启歌词 / 重新进入音乐模式（``lyric_controller.sync_enabled``）。
    这是"卡死之后用户能自己救回来"的唯一入口，所以有预算时必须真的换掉。
    """
    global _reader
    with _reader_lock:
        current = _reader
        if current is not None and current.alive() and not current.stuck:
            return True          # 还在正常工作：不需要换
        if current is None and not _stuck_readers:
            return True          # 从没卡死过（甚至没读过）：别白建一条线程
        if current is not None:
            current.retired = True
            current.close()
            _stuck_readers.append(current)
            _reader = None
        fresh = _spawn_reader_locked()
    if fresh is None:
        log.warning(
            "SMTC 读取已连续卡死 %d 次，不再新建读线程（%s）："
            "歌词/唱歌按无数据降级运行，重启应用可恢复",
            SMTC_READ_STUCK_LIMIT, reason or "用户重试",
        )
        return False
    return True


def reset_readers() -> None:
    """丢掉所有读线程登记（测试 / 诊断用；产品路径只走 :func:`retry_reads`）。

    卡在 COM 调用里的线程杀不掉，这里只投退出哨兵 + 丢引用：空闲的立刻退出，
    卡在调用里的会在调用返回后自行退出。

    时间轴记忆一并清空：那条记忆是"上一拍读到什么"的跨拍比较，换一条读线程（新的
    COM 公寓、新的会话枚举）之后拿旧样本当基准没有任何根据。
    """
    global _reader
    reset_timeline_memory()
    with _reader_lock:
        for reader in [_reader, *_stuck_readers]:
            if reader is not None:
                reader.close()
        _reader = None
        _stuck_readers.clear()


def skip_track(direction: str = "next") -> bool:
    """切换到下一首/上一首（``direction`` 为 ``"next"`` 或 ``"previous"``）。

    返回是否成功；不支持切歌的播放器、或没有会话时返回 ``False``。
    与 :func:`get_now_playing` 一样绝不抛异常。走的始终是系统媒体会话上的公开接口
    （播放器自己实现的那一个），不模拟键盘、不注入进程。
    """
    if not platform_facts.is_windows():
        return False
    try:
        return _run_sync(_skip_async(direction == "previous"))
    except Exception:
        return False


async def _play_pause_async() -> bool:
    session = await _pick_playback_session()
    if session is None:
        return False
    return bool(await session.try_toggle_play_pause_async())


def toggle_play_pause() -> bool:
    """暂停/恢复当前播放器。返回是否成功（无会话或不支持时为 False）。

    与 :func:`skip_track` 同一口径：走系统媒体会话，不模拟键盘。
    """
    if not platform_facts.is_windows():
        return False
    try:
        return _run_sync(_play_pause_async())
    except Exception:
        return False


async def _play_session_async(exe_name: str) -> bool:
    manager_cls = _import_winrt()
    if manager_cls is None:
        return False
    # 该播放器进程不在就直接放弃：既省掉一次可能永久阻塞的调用，
    # 也让调用方可以据此判断"需要先启动它"。
    if not player_process_running(exe_name):
        return False
    manager = await _manager_async(manager_cls)
    try:
        sessions = manager.get_sessions()
    except Exception:
        _drop_manager()
        raise
    wanted = str(exe_name or "").strip().lower()
    for session in sessions:
        if wanted and wanted in str(session.source_app_user_model_id).lower():
            return bool(await session.try_play_async())
    return False


def play_session_for(exe_name: str) -> bool:
    """让指定播放器开始播放；找不到它的会话时返回 False。"""
    if not platform_facts.is_windows():
        return False
    try:
        return _run_sync(_play_session_async(exe_name))
    except Exception:
        return False


def get_now_playing(
    tracked_app_id: str | None = None,
    *,
    allow_browser: bool = True,
    allow_foobar: bool = False,
    foobar_title_format: str = "",
) -> Playback | None:
    """返回当前播放信息；无播放器/无会话/任何异常时返回 ``None``。

    ``tracked_app_id`` 是上一次采样得到的 ``Playback.app_id``，用于让会话选取
    粘住当前跟踪的播放器（见 :func:`_pick_playing_session`）。

    ``allow_browser=False``（设置页「浏览器媒体会话参与歌词」关闭）时，来自
    已知浏览器的会话按"不是歌"处理并返回 ``None``——实测浏览器把网页视频也
    上报成音乐类型，类型过滤挡不住它，只能按会话来源否决。默认 ``True`` 保持
    旧行为（采样层不替调用方做策略决定，由持有配置的调用方显式传入）。

    ``allow_foobar=True``（设置页「foobar2000 歌词」开启）时，SMTC **没有在播
    会话**的情况下读 foobar2000 主窗口标题作为补充源（它默认不注册 SMTC，见
    ``pet/music/foobar.py``）。``foobar_title_format`` 是用户在 foobar 里配置的
    窗口标题格式串，空串 = 自动（不猜歌名/歌手顺序）。

    本函数绝不抛异常——歌词只是锦上添花，不能因为第三方接口异常影响桌宠本体。

    **读取有界**：COM 调用跑在专用读线程上，这里最多等
    :data:`SMTC_READ_TIMEOUT_SECONDS`，超时就返回 ``None``（见
    :func:`_bounded_read`）。同步 COM 卡死时，期限只能由另一条线程数——原先
    在调用线程上直接 ``run_until_complete`` 会永久卡住（歌词采样线程因此再也
    不回来）。即便如此仍**不许在主线程上调用**：那会把窗口钉住最长一个期限。
    """
    if not platform_facts.is_windows():
        return None
    result = _bounded_read(
        _read_async(
            tracked_app_id,
            allow_browser=allow_browser,
            allow_foobar=allow_foobar,
            foobar_title_format=foobar_title_format,
        ),
        timeout=SMTC_READ_TIMEOUT_SECONDS,
        what="播放信息",
    )
    return None if result is _READ_DEGRADED else result


# --------------------------------------------------------- 唱歌链路会话探针
#
# ``music_detect.is_music_playing`` 跑在 Qt 主线程（音乐唱歌定时器槽），而查
# SMTC 走 ``_run_sync()``（线程常驻事件循环）——主线程同步查实测会永久阻塞窗口（同类教训见
# ``music_lyric_controller`` 的采样线程说明）。所以"当前会话是什么"由下面这条
# 常驻后台线程产出，主线程只读缓存。
#
# 缓存的是**会话事实**（有没有会话 / 类型 / 是不是浏览器）而不是最终判定：
# 判定还取决于设置里的浏览器开关，缓事实能让开关一改下一拍就生效（不必等
# 探针重采），规则也只有一份实现（:func:`_allows_singing_from_facts`）。

# 采样间隔：比唱歌轮询（1s）宽松，兼顾时效与开销。
SESSION_PROBE_TTL_SECONDS = 2.0
# 单次采样超时：正常采样实测 ~5ms，给三个数量级的宽余。没有它，一次永不返回
# 的 WinRT 请求会把探针线程永久钉在采样里（实测复现：停止询问后线程也不退出，
# 只能等进程结束），"空闲自行退出"的设计就作废了。
# 期限**由读线程这一侧的调用方数**（:func:`_bounded_read`）：同步 COM 卡死时
# ``asyncio.wait_for`` 一次都触发不了，只有另一条线程能守这个期限。
SESSION_PROBE_TIMEOUT_SECONDS = 3.0
# 缓存超过该年龄即视为过期（按"无数据"处理 → 放行）。
SESSION_VERDICT_STALE_SECONDS = SESSION_PROBE_TTL_SECONDS * 2
# 无人询问超过该时长，探针线程自行退出并清缓存：功能关掉后不留常驻轮询。
SESSION_PROBE_IDLE_EXIT_SECONDS = 8.0

# 会话事实表：每个会话一项 ``(媒体类型, 是否已知浏览器, 是否在播)``。
# 空元组 = 采样到了、但一个会话都没有；``None`` = 还没有采样结果（两回事）。
_NO_SESSION_FACTS: tuple = ()

_probe_lock = threading.Lock()
_probe_thread: threading.Thread | None = None
_probe_wake: threading.Event | None = None
_probe_stop: threading.Event | None = None
_session_facts: tuple | None = None
_session_facts_at = 0.0
_last_asked = 0.0
# 最近一次由**采样线程**发布事实的时刻（探针自己采的不算）。探针据此跳过重复枚举。
_facts_from_playback_at = 0.0


def _publish_session_facts(snapshots) -> None:
    """把一次采样得到的逐会话事实写进探针缓存，并标明"这份来自采样线程"。

    免费：``get_now_playing`` 的快照本来就在手上（每个会话一次 PlaybackInfo）。
    发布的是**事实**（类型/来源/是否在播），不是判定——浏览器开关照样在读取时才
    参与，所以开关改动仍然下一拍生效。

    副作用是门的时效变**紧**：歌词链路开着时事实 1s 一刷（而不是探针的 2s），
    ``song_session_accepted`` 因此更少落到"无数据放行"那一支。
    """
    global _session_facts, _session_facts_at, _facts_from_playback_at
    facts = tuple((s.media_type, s.browser, s.playing) for s in snapshots)
    now = time.monotonic()
    with _probe_lock:
        _session_facts = facts
        _session_facts_at = now
        _facts_from_playback_at = now


def _facts_published_by_playback_recently() -> bool:
    """采样线程是否在本拍间隔内刚发布过事实（是则探针不必再自己枚举一遍）。"""
    with _probe_lock:
        at = _facts_from_playback_at
    return at > 0.0 and (time.monotonic() - at) <= SESSION_PROBE_TTL_SECONDS


def _allows_singing_from_facts(facts: tuple, allow_browser: bool) -> bool:
    """动画门判定：当前**在播**的会话里至少有一个被唱歌链路接受。

    - 没有任何会话、或没有在播会话 → 放行（旧行为）：此时出声的可能是游戏、
      或不上报 SMTC 的播放器，按会话否决会误伤；
    - 有在播会话但**全部**被否决（视频 / 开关关时的浏览器）→ 否决；
    - 有在播且可接受的（音乐、Unknown、表外应用）→ 放行。

    这里逐会话判定而不是"先挑一个赢家再判"：浏览器报 MUSIC、同播的表外音乐
    播放器报 Unknown 时，只判赢家会把"有歌在播"错判成"没有歌"。
    """
    playing = [
        (media_type, browser)
        for media_type, browser, is_playing in facts
        if is_playing
    ]
    if not playing:
        return True
    return any(
        _source_allows_singing(media_type, browser, allow_browser)
        for media_type, browser in playing
    )


@dataclass(frozen=True)
class SessionVerdict:
    """会话侧的一次判定：能不能算"有歌在放"，以及**为什么**。

    三个字段缺一不可：``accepted`` 是否决规则的结论（三态——``None`` 表示还没有
    会话事实），``playing`` 表示这一批事实里**有没有**在播的会话。为什么必须分开：
    ``accepted=True`` 有两层含义（"有被接受的在播会话"与"根本没有在播会话，规则
    放行"），只看它无法区分"歌在放"与"别的东西在出声"。

    ``reason`` 是给人看的：修复前这条链只有静默的 ``True/False/None``，
    "为什么不算在放"（视频否决？浏览器开关关着？没有会话？）无处可查。
    """

    accepted: bool | None = None
    playing: bool | None = None
    reason: str = ""


def _verdict_from_facts(facts: tuple, allow_browser: bool) -> SessionVerdict:
    """事实表 + 浏览器开关 → :class:`SessionVerdict`（纯函数，判定层的唯一口径）。"""
    playing_rows = [(media_type, browser) for media_type, browser, is_playing in facts if is_playing]
    accepted = _allows_singing_from_facts(facts, allow_browser)
    if not facts:
        reason = "没有系统媒体会话。"
    elif not playing_rows:
        reason = f"{len(facts)} 个系统媒体会话都不在播放（暂停 / 停止）。"
    elif accepted:
        reason = "有被接受的媒体会话在播放。"
    elif allow_browser:
        reason = "在播的会话是视频 / 图片类型：不算在放音乐。"
    else:
        reason = "在播的会话全部被否决（视频类型，或「浏览器媒体会话参与」关着时的浏览器）。"
    return SessionVerdict(accepted=accepted, playing=bool(playing_rows), reason=reason)


async def _facts_async() -> tuple:
    """采一次全部会话，产出 :data:`_NO_SESSION_FACTS` 形状的事实表。"""
    manager_cls = _import_winrt()
    if manager_cls is None:
        return _NO_SESSION_FACTS  # 无 WinRT（非 Windows / 未装依赖）：无从否决
    manager = await _manager_async(manager_cls)
    # 每个会话只读一次 PlaybackInfo（见 _SessionSnapshot 的说明）。
    return tuple(
        (s.media_type, s.browser, s.playing) for s in await _sessions_of(manager)
    )


def refresh_session_probe_once() -> tuple:
    """立即采一次并刷新缓存；返回逐会话事实表。

    探针线程每拍调用它；测试可同步调用以确定性地填充缓存（不必等线程）。
    任何异常/超时都按"没有会话"处理——门故障绝不误伤（无会话=放行），
    且**必须**让控制权回到探针循环，否则挂起的采样会把线程钉死。

    期限走 :func:`_bounded_read`（读线程 + 调用方有界等待）：同步 COM 卡死时
    ``await wait_for`` 不会触发，只能由这里数期限。
    """
    global _session_facts, _session_facts_at
    facts = _bounded_read(
        _facts_async(),
        timeout=SESSION_PROBE_TIMEOUT_SECONDS,
        what="会话事实",
    )
    if facts is _READ_DEGRADED or not isinstance(facts, tuple):
        facts = _NO_SESSION_FACTS
    with _probe_lock:
        _session_facts = facts
        _session_facts_at = time.monotonic()
    return facts


def _probe_loop(wake: threading.Event, stop: threading.Event) -> None:
    """探针线程主体：等一拍 → 看还有人问吗 → 采样。空闲即自行退出。"""
    global _probe_thread, _probe_wake, _probe_stop, _session_facts, _session_facts_at
    global _facts_from_playback_at
    try:
        while not stop.is_set():
            if wake.wait(SESSION_PROBE_TTL_SECONDS):
                wake.clear()
            if stop.is_set():
                break
            with _probe_lock:
                idle_seconds = time.monotonic() - _last_asked
            if idle_seconds > SESSION_PROBE_IDLE_EXIT_SECONDS:
                break
            # 采样线程（歌词/会话采样，1s 一拍）刚发布过同一份事实：本拍不再自己
            # 枚举一遍。缓存的时间戳由发布方刷新，门读到的时效只会更紧，不会更松。
            if _facts_published_by_playback_recently():
                continue
            refresh_session_probe_once()
    finally:
        with _probe_lock:
            # 只清自己的引用/缓存：别把后来重启的线程的现场抹掉。
            if _probe_thread is threading.current_thread():
                _probe_thread = None
                _probe_wake = None
                _probe_stop = None
                _session_facts = None
                _session_facts_at = 0.0
                _facts_from_playback_at = 0.0


def _ensure_session_probe() -> None:
    """确保有一条在跑的探针线程（幂等）。

    探针只负责采"当前会话是什么"，不关心浏览器开关——开关在读取判定时才参与，
    所以这里没有配置参数，开关改动也就不需要重启线程。
    """
    global _probe_thread, _probe_wake, _probe_stop
    with _probe_lock:
        if _probe_thread is not None and _probe_thread.is_alive():
            return
        wake = threading.Event()
        stop = threading.Event()
        thread = threading.Thread(
            target=_probe_loop,
            args=(wake, stop),
            name="smtc-session-probe",
            daemon=True,
        )
        _probe_wake = wake
        _probe_stop = stop
        _probe_thread = thread
    thread.start()


def session_verdict(allow_browser: bool = True) -> SessionVerdict:
    """当前系统媒体会话的判定 + 原因（**主线程安全**，只读缓存）。

    ``accepted`` / ``playing`` 为 ``None`` 表示还没有会话事实可用——调用方按
    **放行**处理（保持旧行为，不因门故障误伤）；``accepted is False`` 才是明确
    否决（视频 / 开关关时的浏览器）。

    首次调用会拉起后台探针线程，因此第一拍拿到的通常是"没有事实"。
    """
    global _last_asked
    allow_browser = bool(allow_browser)
    now = time.monotonic()
    with _probe_lock:
        _last_asked = now
        facts = _session_facts
        fresh = (
            facts is not None
            and (now - _session_facts_at) <= SESSION_VERDICT_STALE_SECONDS
        )
    if fresh:
        return _verdict_from_facts(facts, allow_browser)
    # 缓存过期/尚未产出：先拉起或复用探针，本拍按"无数据"放行。
    _ensure_session_probe()
    return SessionVerdict(
        accepted=None, playing=None, reason="会话事实还没有采样结果（探针刚拉起）。"
    )


def song_session_accepted(allow_browser: bool = True) -> bool | None:
    """当前 SMTC 会话是否被唱歌链路接受（**主线程安全**，只读缓存）。

    只是 :func:`session_verdict` 的兼容读法（``accepted`` 一维）；需要"有没有在播
    会话"或"为什么"的调用方读那个函数。返回 ``None`` 表示还没有会话事实可用。
    """
    return session_verdict(allow_browser).accepted


def reset_session_probe() -> None:
    """停掉探针线程并清空缓存（测试用；产品路径不需要）。

    **不 join 卡住的线程**：探针的采样期限本身有界（见 :func:`_bounded_read`），
    所以正常收口是毫秒级的；但万一它还停在一次读取里，等它就等于把调用方一起
    拖住（而线程本来就收不回来）。这里只给一个很短的确认窗口，剩下的交给它
    自己走完：``_probe_loop`` 的 finally 只清"自己那一代"的引用，所以晚到的
    收尾不会抹掉后来重启的探针现场。
    """
    global _probe_thread, _probe_wake, _probe_stop, _session_facts, _session_facts_at
    global _facts_from_playback_at
    with _probe_lock:
        wake, stop, thread = _probe_wake, _probe_stop, _probe_thread
    if stop is not None:
        stop.set()
    if wake is not None:
        wake.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=0.2)
    with _probe_lock:
        _probe_thread = None
        _probe_wake = None
        _probe_stop = None
        _session_facts = None
        _session_facts_at = 0.0
        _facts_from_playback_at = 0.0
    # 读线程登记一并清掉：这个函数的语义是"把探针相关状态复位到刚启动"，而采样
    # 读取现在走的是另一条专用线程。不清就会把上一轮的"卡死预算"带进下一轮。
    reset_readers()
