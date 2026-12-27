# -*- coding: utf-8 -*-
"""TickGovernor：overlay tick 的闲置降档决策（M-1，REVIEW_VERDICT 阻断项 V-1 的解）。

问题：tick 恒按屏幕刷新率（170Hz=6ms PreciseTimer）唤醒并全量跑行为/
碰撞/物理——成本恒定，与"有没有活干"无关。电池模式下恒定成本撞上
低时钟预算 → tick 溢出 → 感知为卡；且 267 次/s（叠加穿透轮询）的唤醒
切碎 CPU C-state 下潜窗口。旧架构有 idle_low_fps 等价物，本模块补齐。

设计要点（两端评审合并）：
- 四档：T0 ACTIVE（按刷新率，Precise）/ T1 IDLE_ANIM（42ms≈24fps，
  Coarse）/ T2 IDLE_STILL（250ms 心跳，Coarse）/ T3 OCCLUDED（1000ms）。
- 不变量：velocity≠0 或 interaction_state≠normal ⇒ 必 T0。
- 升档同步立即（不等 tick）；降档要求连续静默 DOWNGRADE_HOLD_MS（滞回
  防抖，碰撞余波/动画尾声不降）。
- 重绘已与 tick 解耦（V-4 帧直驱），降档不掉动画帧率；行为控制器用
  累加 dt，降档只损失掷骰粒度（≤250ms，对 30s 量级阈值无感）。

电源状态（``on_ac_power()``）**不再参与档位间隔决策**（C3C）：早先的"AC 供电时
把 T1 提到 T0 间隔"是补丁而非 T1 的原始语义——T1 里动画帧由 clip 自己的定时器
经 ``frameChanged`` 直驱上屏（V-4），tick 只是仿真拍，按屏幕刷新率跑是纯空转
（实测 30 秒 1874 拍 vs 723 帧）。T1 因此恒为 ``42ms≈24fps, CoarseTimer``，
AC 与电池一致。``on_ac_power()`` 作为带 5s 缓存的公共 API 保留（Windows
``GetSystemPowerStatus``，POSIX 恒 AC），留待其它需要电源语义的调用点。

非位移类的"满速需求"由需要它的那一方**逐拍请求**（C3C-FIX / Astra P1）：边缘探头
的过渡期（ENTERING/STRAIGHTENING/RETURNING/STRAIGHTENED）调
``PetSprite.note_tick_activity()`` → ``_kinetic_cb`` → 这里的 ``notify_kinetic()``，
档位同步回 T0；``PEEKING`` 稳态与隐藏 pause 期间**不请求**，于是稳态落 T1、
隐藏落 T3。**不要把 ``probe_active`` 之类稳态标志当活动判据**——那是把"会话还在"
误读成"正在推进"，会让档位永久 T0。T0/T2/T3 与降档滞回全部不变。

零 Qt：时钟与电源探针都可注入，offscreen 单测直接驱动（GetSystemPowerStatus
在测试里打桩，不依赖真实供电）。
"""
from __future__ import annotations

import logging
import time

from . import platform_facts

logger = logging.getLogger(__name__)

TIER_ACTIVE = 0
TIER_IDLE_ANIM = 1
TIER_IDLE_STILL = 2
TIER_OCCLUDED = 3

#: 各档 tick 间隔（T0 除外——按屏幕刷新率动态计算）
TIER_INTERVAL_MS = {
    TIER_IDLE_ANIM: 42,
    TIER_IDLE_STILL: 250,
    TIER_OCCLUDED: 1000,
}

#: 运动/输入后保持 T0 的尾巴（碰撞余波、松手后的静止判定窗口）
ACTIVE_HOLD_MS = 400.0
#: 用户交互后**按刷新率满速**的尾巴（R3）：自驱运动（碰撞余波/漂移）只要 16ms
#: 的仿真节奏就够了，真正吃满显示刷新率的只有"人在操作"这一刻。取值与
#: ``ACTIVE_HOLD_MS`` 分开，是因为两者语义不同：档位（要不要醒着）vs 节奏
#: （每拍跑多快）。
USER_ACTIVE_HOLD_MS = 400.0
#: 降档滞回：条件需连续成立这么久而非单次满足（防动画/碰撞尾声抖动）
DOWNGRADE_HOLD_MS = 800.0
#: "动画在播"判定：最近一次帧到达距今不超过它（24fps → 帧间隔 42ms，
#: 放宽到覆盖解码抖动与切 clip 空窗）
ANIMATING_WINDOW_S = 0.5

#: 电源状态缓存时长（s）：AC↔电池切换的感知延迟上界，也是查询频率上界
POWER_CACHE_TTL_S = 5.0

_power_status_type = None


def _windows_ac_line_status():
    """``GetSystemPowerStatus`` → ``ACLineStatus``：0=电池 / 1=AC / 255=未知。

    查询失败（API 返回 0 / ctypes 不可用 / 任意异常）返回 ``None``——调用方
    按 AC 处理，绝不因为读不到电源状态把动画降到 24fps。
    """
    global _power_status_type
    try:
        import ctypes

        if _power_status_type is None:

            class _SystemPowerStatus(ctypes.Structure):
                _fields_ = (
                    ("ACLineStatus", ctypes.c_ubyte),
                    ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte),
                    ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_uint32),
                    ("BatteryFullLifeTime", ctypes.c_uint32),
                )

            _power_status_type = _SystemPowerStatus
        status = _power_status_type()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return None
        return int(status.ACLineStatus)
    except Exception:
        return None


def _read_system_power_status():
    """平台电源读数（ACLineStatus）；非 Windows 返回 ``None``。

    本函数是电源边界（真系统调用在 ``_windows_ac_line_status``）：测试打桩
    ``GetSystemPowerStatus`` 即替换本函数。
    """
    if not platform_facts.is_windows():
        return None
    return _windows_ac_line_status()


def read_power_status() -> bool:
    """当前是否 AC 供电；POSIX / 未知读数 / 查询失败一律视为 AC。"""
    return _read_system_power_status() != 0


class TickGovernor:
    """tick 档位状态机：输入活动信号，输出目标档位（overlay 应用到 QTimer）。"""

    def __init__(self, clock=time.monotonic, *,
                 power_probe=read_power_status) -> None:
        self._clock = clock
        self._power_probe = power_probe
        self._tier = TIER_ACTIVE
        self._last_kinetic: float | None = None
        #: 最近一次**用户输入**（按下/拖动/松手/右键/弹弓）的时刻；自驱运动不写它
        self._last_user_kinetic: float | None = None
        self._quiet_since: float | None = None
        # 电源状态缓存（懒查询：构造/build 期零系统调用）
        self._ac: bool | None = None
        self._ac_checked_at: float | None = None

    @property
    def tier(self) -> int:
        return self._tier

    @property
    def kinetic_tail(self) -> bool:
        """最近一次运动/输入是否仍在 ``ACTIVE_HOLD_MS`` 尾巴内（档位判定输入）。"""
        last = self._last_kinetic
        return last is not None and (self._clock() - last) * 1000.0 < ACTIVE_HOLD_MS

    def on_ac_power(self) -> bool:
        """是否 AC 供电（``POWER_CACHE_TTL_S`` 缓存，5s 轮询一次系统读数）。

        探针异常按 AC——升档只花 CPU，降档才是用户可见的流畅度损失。
        """
        now = self._clock()
        if (self._ac is None or self._ac_checked_at is None
                or (now - self._ac_checked_at) >= POWER_CACHE_TTL_S):
            try:
                ac = bool(self._power_probe())
            except Exception:
                logger.debug("tick: 电源状态查询失败，按 AC 处理", exc_info=True)
                ac = True
            self._ac = ac
            self._ac_checked_at = now
        return self._ac

    def notify_kinetic(self) -> None:
        """记录一次运动/输入（set_pos 位移、velocity 写入、鼠标事件）。"""
        self._last_kinetic = self._clock()

    def notify_user_kinetic(self) -> None:
        """记录一次**用户输入**（R3）：只有它才把 tick 提到显示刷新率。

        为什么要区分来源：真机实测 8 宠稳态里 62% 的样本是 T0（6 ms），而 8 只宠
        的实际位移中位数只有 0–1 px/s——它们只是被碰撞/抛掷余波推着轻微漂移，
        ``velocity≠0`` 就让整机按 170 Hz 跑仿真与合成（166 拍/秒、143 帧/秒），
        而素材只有 24 fps。自驱运动按 16 ms 的仿真节奏足够；只有人在拖/甩/点时，
        逐刷新率的位移才有人眼能看见的收益。
        """
        now = self._clock()
        self._last_kinetic = now
        self._last_user_kinetic = now

    @property
    def user_kinetic_recent(self) -> bool:
        """最近 ``USER_ACTIVE_HOLD_MS`` 内是否有用户输入（节奏判定输入）。"""
        last = self._last_user_kinetic
        return last is not None and (self._clock() - last) * 1000.0 < USER_ACTIVE_HOLD_MS

    def evaluate(self, *, any_motion: bool, animating: bool, visible: bool) -> int:
        """评估并返回当前档位（升档立即、降档滞回）。

        any_motion: 任一 sprite velocity≠0 或 interaction_state≠normal；
        animating:  最近 ANIMATING_WINDOW_S 内有动画帧到达；
        visible:    overlay 可见。
        """
        now = self._clock()
        recent_kinetic = (
            self._last_kinetic is not None
            and (now - self._last_kinetic) * 1000.0 < ACTIVE_HOLD_MS
        )
        if any_motion or recent_kinetic:
            desired = TIER_ACTIVE
        elif not visible:
            desired = TIER_OCCLUDED
        elif animating:
            desired = TIER_IDLE_ANIM
        else:
            desired = TIER_IDLE_STILL

        if desired <= self._tier:
            # 升档（或平档）：立即；静默计时作废
            self._tier = desired
            self._quiet_since = None
        else:
            # 降档（含遮挡）：要求条件连续成立 DOWNGRADE_HOLD_MS——遮挡
            # 不特殊化立即降档：可见性瞬态抖动/未 show 即驱动 tick 的
            # 嵌入方（含 offscreen 测试）不能被跳过仿真
            if self._quiet_since is None:
                self._quiet_since = now
            elif (now - self._quiet_since) * 1000.0 >= DOWNGRADE_HOLD_MS:
                self._tier = desired
                self._quiet_since = None
        return self._tier
