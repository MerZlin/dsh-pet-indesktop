# -*- coding: utf-8 -*-
"""音乐识别的**唯一判定入口**：纯函数、零 I/O、零 Qt、零 COM。

## 为什么要有这一层

本层落地之前，同一份"现在在放什么"被两条链各判了一次：

- ``window_alerts.check_music_sing`` 用 ``detect.is_music_playing()``（默认端点峰值
  + 系统媒体会话否决）判**唱不唱**；
- ``MusicLyricController`` 用 SMTC 曲目的 ``playing`` 判**滚不滚词**。

两条判据互不知情，于是能同时给出相反结论（都是用户可见的）：

1. **系统静音 / 音量拖到 0 / 输出设备换掉**：会话说在播、歌词每拍照常换行，
   而峰值在阈值以下 → 桌宠已经不唱了。"桌宠不唱但歌词还在动"。
2. **播放器只是暂停、别的东西在出声（游戏 / 语音 / 不上报 SMTC 的播放器）**：
   峰值高于阈值 → 桌宠唱着，歌词却冻在上一句的暂停态。
3. **foobar 开着没播**（窗口标题源读到上一首）：歌词显示"我在唱某首"，
   桌宠不唱。

这不是"某一处算错了"，而是**没有单一真相**：两条链各掌握一半证据。本模块把证据
先固化成 :class:`Facts`，判定只写一遍（:func:`decide`），两个消费者都读
:class:`Decision`——唱歌读 :attr:`Decision.playing`，歌词读
:attr:`Decision.silent`（有**正面证据**的静音才许冻结，理由见该属性）。结构上与
作者线（``media.music`` 1.2.0 的 ``recognizer.decide``）同构，证据集按我方现状
裁剪（见下）。

## 两条证据，各自能回答什么

- **音频**（:data:`AUDIO_AUDIBLE` / :data:`AUDIO_SILENT` / :data:`AUDIO_UNAVAILABLE`）：
  我方只有"**默认输出端点的总峰值**"（``detect.refresh_peak_once``），不是作者线的
  逐进程 WASAPI 会话。它只能回答"系统里有没有声音"，不能回答"是不是这个播放器在
  出声"——所以它只在两个方向用力：有声音时**印证**在播；新鲜读数为 0 时**否决**
  在播（静音 / 音量为 0 / 输出设备已失效）。逐进程会话留到 5.0（需要真机播放会话
  才能验收）。
- **系统媒体会话**（:data:`SESSION_PLAYING` / :data:`SESSION_IDLE` /
  :data:`SESSION_VETOED` / :data:`SESSION_UNKNOWN`）：谁在放、放的是不是歌
  （视频与"开关关着的浏览器"由否决表挡掉）。

## 三条不猜的纪律（与作者线同源）

- **读不到 ≠ 没在放**：峰值不可用（组件缺失、探针没起、缓存过期）时不许据此判
  "没在放"，要交回会话状态。否则一次 COM 失败就把唱歌永久钉死，而且没有日志——
  "静默不唱"正是我方已记录的失效形态（换默认输出设备后接口失效，峰值恒 0）。
- **新鲜读数为 0 是证据，但要迟滞**：这种情况判暂停时必须带
  :attr:`Decision.soft_paused`，调用方按 2 拍确认（前奏 / 间奏 / 淡出里的一拍静音
  不该立刻把播放收掉）。
- **没有在播会话时，音频就是唯一证据**：游戏、语音、不上报 SMTC 的播放器都会出声，
  这一支保持修复前的行为（有声音就算在放），理由写进 ``reasons``，不许静默。

判定不在本模块里做任何"多等一会儿""再采一次"的动作：拿到的就是这一拍的事实。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: 峰值电平阈值：0.0 = 静音，1.0 = 满幅。取 0.02 过滤极低电平 / 数字静音。
#:
#: **本批不改数值**（派单红线）：它是实机调出来的，且换成逐进程会话后是否需要
#: 重定只能真机验；这里只是把它的**唯一一份定义**从 ``detect.py`` 挪到判定层
#: （``detect.MUSIC_PEAK_THRESHOLD`` 现在是同一个值的别名）。
MUSIC_PEAK_THRESHOLD = 0.02

#: 只因峰值判据而判出的「暂停」要连续几拍才被调用方采信（作者线
#: ``SOFT_PAUSE_CONFIRM_TICKS`` 同口径）。1Hz 采样下即 2 秒。
SOFT_PAUSE_CONFIRM_TICKS = 2

# ---------------------------------------------------------------- 证据档位

AUDIO_AUDIBLE = "audible"
"""新鲜峰值读数高于阈值：系统里确实有声音在出。"""

AUDIO_SILENT = "silent"
"""新鲜峰值读数在阈值以下：静音 / 音量为 0 / 输出设备已失效。"""

AUDIO_UNAVAILABLE = "unavailable"
"""没有可用读数（非 Windows / 缺组件 / 探针没起 / 缓存过期）——**不等于**没在放。"""

SESSION_PLAYING = "playing"
"""有被接受的会话自报在播。"""

SESSION_IDLE = "idle"
"""有会话事实，但没有一个在播（全部暂停 / 一个会话都没有）。"""

SESSION_VETOED = "vetoed"
"""有在播会话，但全部被否决（明确的视频，或开关关着的已知浏览器）。"""

SESSION_UNKNOWN = "unknown"
"""没有会话事实（探针未就绪 / 非 Windows / 读失败）。"""

SESSION_STATES = frozenset(
    {SESSION_PLAYING, SESSION_IDLE, SESSION_VETOED, SESSION_UNKNOWN}
)

# ---------------------------------------------------------------- 判定状态

STATUS_PLAYING = "playing"
STATUS_PAUSED = "paused"
STATUS_ABSENT = "absent"


@dataclass(frozen=True)
class Facts:
    """**一次判定需要的全部事实**（由调用方/adapter 采集，本模块不改它们）。

    每个"读不到"都带一个 ``*_reason``：把"为什么拿不到"变成可诊断的值，而不是
    静默的 ``None`` / ``False``（我方修复前正是静默——见模块 docstring 第 3 条）。
    """

    #: 默认输出端点的最近峰值（0..1）；``None`` = 没有读数。
    peak: float | None = None
    #: 这条证据**整体**是否可用（非 Windows / 没有 pycaw → False）。
    peak_available: bool = True
    #: 手上有读数时它是否还在有效期内（探针停摆后旧值不许冒充"现在没声音"）。
    peak_fresh: bool = True
    #: 没读数/不可用时的人话原因（原样透出到 ``Decision.reasons``）。
    peak_reason: str = ""

    #: 会话证据档位（:data:`SESSION_PLAYING` 等）。
    session: str = SESSION_UNKNOWN
    #: 会话侧的档位原因（如"在播会话全部被否决（视频 / 关闭时的浏览器）。"）。
    session_reason: str = ""

    #: 判"有声"的阈值（默认 :data:`MUSIC_PEAK_THRESHOLD`，注入只为测试边界）。
    threshold: float = MUSIC_PEAK_THRESHOLD

    def audio_state(self) -> str:
        """这一份事实的音频档位（三档之一，见模块常量）。

        NaN / Inf 是脏读数：``NaN > 阈值`` 恒假，不挡住就会被当成"静音"而误停
        播放，所以按"读不到"处理。
        """
        if not self.peak_available or self.peak is None or not self.peak_fresh:
            return AUDIO_UNAVAILABLE
        try:
            value = float(self.peak)
        except (TypeError, ValueError):
            return AUDIO_UNAVAILABLE
        if not math.isfinite(value):
            return AUDIO_UNAVAILABLE
        return AUDIO_AUDIBLE if value > self.threshold else AUDIO_SILENT


@dataclass(frozen=True)
class Decision:
    """一次判定的结果。消费者只许读这里，不许自己再推导一遍。"""

    status: str = STATUS_ABSENT
    #: 本次用到的证据档位（诊断面 + :attr:`silent` 的判据）。
    audio: str = AUDIO_UNAVAILABLE
    session: str = SESSION_UNKNOWN
    #: 只因峰值判据而判的「暂停」：调用方按 :data:`SOFT_PAUSE_CONFIRM_TICKS` 迟滞。
    soft_paused: bool = False
    reasons: tuple[str, ...] = ()

    @property
    def playing(self) -> bool:
        """是否在放音乐。**唱歌动画读这一个**（需要证据或会话支持）。"""
        return self.status == STATUS_PLAYING

    @property
    def paused(self) -> bool:
        return self.status == STATUS_PAUSED

    @property
    def absent(self) -> bool:
        return self.status == STATUS_ABSENT

    @property
    def silent(self) -> bool:
        """是否有**正面证据**说明此刻没有声音（新鲜峰值读数在阈值以下）。

        **歌词链路读这一个**，理由：歌词要停，必须"知道没在出声"；"**没读到**"
        不许停——否则一次 COM 失败 / 探针没起就把歌词冻死，而唱歌与歌词的分歧
        会从"两条真相"变成"两条都坏"。读到但过期不算正面证据（旧读数不代表现在）。
        """
        return self.audio == AUDIO_SILENT


#: 判定表：``(音频档位, 会话档位) -> (状态, soft_paused)``。
#:
#: 12 行全覆盖（``tests/test_music_recognize.py`` 逐行钉住，并有一条用例守
#: "覆盖完整"）。行义见 ``tests/test_music_recognize.py`` 的 ``DECISION_TABLE``
#: 注释——**改判定先改那张表**，不要在两个消费者的分支里各改一处。
VERDICT_TABLE: dict[tuple[str, str], tuple[str, bool]] = {
    # 有声音：印证在播；会话只能否决"这不是歌"。
    (AUDIO_AUDIBLE, SESSION_PLAYING): (STATUS_PLAYING, False),
    (AUDIO_AUDIBLE, SESSION_IDLE): (STATUS_PLAYING, False),
    (AUDIO_AUDIBLE, SESSION_VETOED): (STATUS_ABSENT, False),
    (AUDIO_AUDIBLE, SESSION_UNKNOWN): (STATUS_PLAYING, False),
    # 静音（**有正面证据**）：会话说在播也不许继续算在放（本批统一的那一行）。
    (AUDIO_SILENT, SESSION_PLAYING): (STATUS_PAUSED, True),
    (AUDIO_SILENT, SESSION_IDLE): (STATUS_ABSENT, False),
    (AUDIO_SILENT, SESSION_VETOED): (STATUS_ABSENT, False),
    (AUDIO_SILENT, SESSION_UNKNOWN): (STATUS_ABSENT, False),
    # 读不到：不许据此判没在放，交回会话状态。
    (AUDIO_UNAVAILABLE, SESSION_PLAYING): (STATUS_PLAYING, False),
    (AUDIO_UNAVAILABLE, SESSION_IDLE): (STATUS_ABSENT, False),
    (AUDIO_UNAVAILABLE, SESSION_VETOED): (STATUS_ABSENT, False),
    (AUDIO_UNAVAILABLE, SESSION_UNKNOWN): (STATUS_ABSENT, False),
}

#: 每格的**基础**理由（调用方把 ``peak_reason`` / ``session_reason`` 拼在前面）。
_CELL_REASONS: dict[tuple[str, str], str] = {
    (AUDIO_AUDIBLE, SESSION_PLAYING): "系统在出声，且有一路被接受的媒体会话在播放。",
    (AUDIO_AUDIBLE, SESSION_IDLE): "系统在出声，但没有在播的媒体会话：按音频判定（游戏 / 不上报系统媒体信息的播放器）。",
    (AUDIO_AUDIBLE, SESSION_VETOED): "系统在出声，但在播的媒体会话全部被否决（视频 / 关闭时的浏览器）：不认。",
    (AUDIO_AUDIBLE, SESSION_UNKNOWN): "系统在出声，但还没有媒体会话事实：按音频判定。",
    (AUDIO_SILENT, SESSION_PLAYING): "系统输出没有声音（静音 / 音量为 0 / 输出设备已失效），而媒体会话说在播：按暂停处理。",
    (AUDIO_SILENT, SESSION_IDLE): "系统没有声音，也没有在播的媒体会话。",
    (AUDIO_SILENT, SESSION_VETOED): "系统没有声音，在播的媒体会话还被否决：不在播。",
    (AUDIO_SILENT, SESSION_UNKNOWN): "系统没有声音，也没有媒体会话事实：不在播。",
    (AUDIO_UNAVAILABLE, SESSION_PLAYING): "音频峰值读数不可用，按系统媒体会话状态判断。",
    (AUDIO_UNAVAILABLE, SESSION_IDLE): "音频读数不可用，媒体会话也不在播：不在播。",
    (AUDIO_UNAVAILABLE, SESSION_VETOED): "音频读数不可用，在播的媒体会话被否决：不在播。",
    (AUDIO_UNAVAILABLE, SESSION_UNKNOWN): "音频与会话证据都不可用：不在播（不猜）。",
}


def session_state(accepted: bool | None, playing: bool | None) -> str:
    """会话侧三态 + "有没有在播" → 四档会话证据（纯函数，与选择器共用一份口径）。

    ``accepted`` 是**否决规则**的结论（``now_playing.song_session_accepted``）：
    ``True`` 有两层含义——"有被接受的在播会话"与"根本没有在播会话，规则放行"。
    所以必须再看 ``playing`` 才分得清"歌在放"与"别的东西在出声"。
    """
    if accepted is None:
        return SESSION_UNKNOWN
    if accepted is False:
        # 在播会话存在但全被否决。``playing`` 为假时按否决处理只是防御性兜底
        # （``_allows_singing_from_facts`` 在无在播会话时恒放行）。
        return SESSION_VETOED
    return SESSION_PLAYING if playing else SESSION_IDLE


def decide(facts: Facts) -> Decision:
    """一次事实 → 一次判定。**唯一实现**：两个消费者都读它的返回值。"""
    audio = facts.audio_state()
    session = facts.session if facts.session in SESSION_STATES else SESSION_UNKNOWN
    status, soft_paused = VERDICT_TABLE[(audio, session)]

    reasons: list[str] = []
    if audio == AUDIO_UNAVAILABLE and facts.peak_reason:
        reasons.append(facts.peak_reason)
    if session != SESSION_UNKNOWN and facts.session_reason:
        reasons.append(facts.session_reason)
    reasons.append(_CELL_REASONS[(audio, session)])

    return Decision(
        status=status,
        audio=audio,
        session=session,
        soft_paused=soft_paused,
        reasons=tuple(reasons),
    )
