# -*- coding: utf-8 -*-
"""overlay 拓扑的「省电模式」降帧执行器（4.5 CPU 专项，2026-10-30）。

## 为什么需要这一个模块

``idle_low_fps_enabled``（设置页「省电模式」，出厂默认**关**）此前只在 legacy
``pet/window.py`` 被消费（``_idle_reduction_active`` / ``_sync_movie_throttle``），
而 overlay 才是默认拓扑（``overlay_settings_command.is_overlay_topology``）——
用户勾了「省电」等于没勾：帧率一帧没降，只顺带关掉了后台预热。实测归因见
``docs/PR-REPORT-CPU-IDLE-FPS-2026-10-30.md``：单宠待机 12.7% 单核里 **96% 是
帧管线**（停掉播放节拍只剩 0.55%），所以"降帧"是唯一的大杠杆。

本模块是该键在 overlay 拓扑下的**唯一**消费点：

1. 读配置（``idle_low_fps_enabled`` / ``idle_low_fps_threshold``，与 legacy 同键
   同默认同值域）；
2. 判"用户多久没真碰过桌宠"（只有**真输入**才计时；自动动画/自动移动/物理/
   碰撞一律不算——同 legacy ``_note_activity`` 的计与不计口径）；
3. 把 ``IDLE_LOW_FPS_DIVISOR`` 经 ``clip.set_decode_throttle`` 推给每只宠的
   clip，恢复时推 1 —— 恢复**连仓库里没绑着的旧 clip 一起**推回 1（clip 缓存
   在素材库里、换过的动画各自带着上一次的除数；只推当前那只，重绑过去就掉档，
   见 :meth:`IdleFpsGovernor._restore_libraries`）。clip 侧幂等（比率未变即
   no-op），所以稳态每 tick 复推的成本只是一次 int 比较。

## 为什么必须每 tick 复推

clip 是**每次换动画重新绑**的（``PetSprite.bind_clip`` 取库里的 clip）。一次性
推送会丢：审计的 ``half-fps`` 消融正是这个失败——改一次 ``clip._fps``，换动画后
新建的 clip 回到 24fps，实测只降到 18.1 帧/s、CPU 只降 2.63 点。贴进每 tick 末
（``TickDriver.set_post_advance``）后，新 clip 在 42ms 内回到省电档。

## 默认档零变化（本模块的硬边界）

开关关闭（出厂默认）时，``poll()`` 只做「一次配置读 + 一次布尔比较」就返回：不枚举
sprite、不碰任何 clip、不动定时器。因此不勾省电的用户，帧率/观感/CPU 与接线前
逐位相同（回归守卫见 ``tests/test_overlay_idle_fps.py`` 与
``tests/test_frameseq_clip.py::test_default_divisor_presents_every_frame``）。

## 内存与资源

四个标量（开关/阈值不缓存，只缓存"上次真实输入时刻"与"当前档位"），**零新增
定时器、零新增队列、零预解码缓冲**。降帧只会减少解码帧数（除数 2 ⇒ 半帧），
方向是省内存而不是涨内存。
"""
from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

#: 闲置降帧除数（24fps 素材 → 12fps 效果）。与 legacy ``pet/window.py`` 的
#: ``IDLE_LOW_FPS_DIVISOR`` 是**同一条产品决定的两个拓扑实现**，值必须相等
#: （``tests/test_overlay_idle_fps.py::test_divisor_matches_legacy_constant``
#: 机器校验；改一处必须改另一处）。
IDLE_LOW_FPS_DIVISOR = 2
#: 闲置阈值默认（秒）——与 ``config`` 的 ``idle_low_fps_threshold`` 默认同值
IDLE_LOW_FPS_DEFAULT_THRESHOLD = 30.0
#: 阈值合法域（与 ``Config`` 的归一化同域：1s ~ 3600s）
_THRESHOLD_MIN = 1.0
_THRESHOLD_MAX = 3600.0

#: sprite 的"非正常交互态"常量（与 ``pet.pet_sprite.INTERACTION_NORMAL`` 同值）。
#: 不 import pet_sprite：本模块只读一个字符串，没必要为它把 sprite 模块拉进
#: 进程（overlay 拓扑下 pet_sprite 本来就在，但测试替身不该被迫装配它）。
_INTERACTION_NORMAL = "normal"


class IdleFpsGovernor:
    """overlay 拓扑下的省电降帧执行器（一个壳一个实例）。

    三个入口，全部幂等：

    - ``post_advance(dt)``：挂在 ``TickDriver.set_post_advance`` 上——先跑壳里
      既有的那一格动作（跨屏对齐），再 ``poll()``；
    - ``chain_user_input(follow)``：包住壳既有的 ``overlay._user_input_cb``——
      真输入先记活跃（降帧立刻解除），再跑既有收敛动作；
    - ``poll()``：复评档位并复推（每 tick 一次）。
    """

    def __init__(self, shell, *, clock=None, after=None) -> None:
        self._shell = shell
        self._clock = clock or time.monotonic
        #: 既有 post-advance 动作（壳传 ``_advance_screen_sync``）：本模块只搭车，
        #: 绝不顶掉别人的钩子（``TickDriver`` 的 ``_post_advance`` 只有一格）
        self._after = after
        self._last_activity = self._clock()
        self._reduced = False
        self._closed = False

    # ---------------------------------------------------------------- 只读面
    @property
    def reduced(self) -> bool:
        """当前是否处于省电降帧档。"""
        return self._reduced

    # ---------------------------------------------------------------- 输入面
    def note_activity(self) -> None:
        """真用户输入到达：重置闲置计时，并**立刻**回全帧率（不等下一拍）。"""
        if self._closed:
            return
        self._last_activity = self._clock()
        if self._reduced:
            self._set_reduced(False)

    def chain_user_input(self, follow):
        """返回 ``overlay._user_input_cb`` 的组合体（先记活跃，再跑既有动作）。"""
        def callback(*_args, **_kwargs):
            self.note_activity()
            if follow is not None:
                follow()
        return callback

    # ---------------------------------------------------------------- tick 面
    def post_advance(self, dt=None) -> None:
        """``TickDriver.set_post_advance`` 钩子：既有动作 + 本模块复评。"""
        if self._after is not None:
            self._after(dt)
        self.poll()

    def poll(self) -> None:
        """复评档位（每 tick 末一次）。

        关闭且未曾降帧时只读一次配置就返回（默认档零成本）；降帧稳态下每 tick
        复推一次除数（新绑定的 clip 因此在一个 tick 内回到省电档）。
        """
        if self._closed:
            return
        cfg = self._config()
        enabled = bool(cfg.get("idle_low_fps_enabled", False)) if cfg is not None else False
        if not enabled:
            if self._reduced:                 # 用户关掉开关 → 下一拍就回全帧率
                self._set_reduced(False)
            return
        threshold = self._threshold(cfg)
        idle = (self._clock() - self._last_activity) >= threshold
        reduced = idle and not self._busy()
        if reduced != self._reduced:
            self._set_reduced(reduced)
            return
        if reduced:
            self._push_all(IDLE_LOW_FPS_DIVISOR)

    def close(self) -> None:
        """壳收口：回全帧率、摘掉钩子（幂等；晚到的 ``post_advance`` 变空转）。"""
        if self._closed:
            return
        self._closed = True
        if self._reduced:
            self._set_reduced(False)
        self._after = None
        self._shell = None

    # ---------------------------------------------------------------- 内部
    def _config(self):
        """主配置（overlay 壳的 ``_config`` = 主库一份，全局键看它）。"""
        return getattr(self._shell, "_config", None)

    def _sprites(self):
        """全部已挂载 sprite（驱动器聚合快照；无驱动器/无 sprites 时为空）。"""
        driver = getattr(self._shell, "driver", None)
        return getattr(driver, "sprites", None) or ()

    @staticmethod
    def _threshold(cfg) -> float:
        """闲置阈值（秒）：非法值回落默认，越界夹到 [1, 3600]（同 config 归一化）。"""
        try:
            value = float(cfg.get("idle_low_fps_threshold",
                                  IDLE_LOW_FPS_DEFAULT_THRESHOLD))
        except (TypeError, ValueError):
            return IDLE_LOW_FPS_DEFAULT_THRESHOLD
        if value != value:                    # NaN：不可比，按默认处理
            return IDLE_LOW_FPS_DEFAULT_THRESHOLD
        return max(_THRESHOLD_MIN, min(_THRESHOLD_MAX, value))

    def _busy(self) -> bool:
        """拖拽/非正常交互态算"正在用"，不降帧（legacy 按压/菜单判据的 sprite 等价）。"""
        for sprite in self._sprites():
            if getattr(sprite, "dragging", False):
                return True
            if getattr(sprite, "interaction_state", _INTERACTION_NORMAL) != _INTERACTION_NORMAL:
                return True
        return False

    def _set_reduced(self, reduced: bool) -> None:
        """切档：只写一个布尔 + 逐 clip 推一次除数（clip 侧幂等）。

        恢复（→ 全帧率）比降帧多做一步：库里没绑着的旧 clip 也要推回 1，否则
        重绑到它们就掉回降帧档（见 :meth:`_restore_libraries`）。
        """
        self._reduced = bool(reduced)
        self._push_all(IDLE_LOW_FPS_DIVISOR if self._reduced else 1)
        if not self._reduced:
            self._restore_libraries()

    def _push_all(self, divisor: int) -> None:
        """逐 sprite 推节流除数；单只抛错只记 debug，绝不中断整轮。"""
        for sprite in self._sprites():
            self._push_one(sprite, divisor)

    def _push_one(self, sprite, divisor: int) -> None:
        self._apply(getattr(sprite, "_clip", None), divisor)

    def _apply(self, clip, divisor: int) -> None:
        """给一只 clip 推除数（幂等由 clip 侧保证；不适用的 clip 一律跳过）。"""
        if clip is None:
            return                            # 换动画的空档：没有 clip 可推
        if getattr(clip, "decode_pace_external", False):
            return                            # 节拍另有归属：不许二次改写
        setter = getattr(clip, "set_decode_throttle", None)
        if not callable(setter):
            return                            # Gif/测量替身等无该接口：跳过
        try:
            setter(divisor)
        except Exception:
            logger.debug("idle-fps: set_decode_throttle 失败（跳过该 clip）", exc_info=True)

    def _restore_libraries(self) -> None:
        """恢复档：连**库里没绑着的**旧 clip 一起推回 1。

        为什么不能只推当前那只：clip 缓存在素材库里（``MovieLibrary.movie`` 懒加载
        后一直留着），换过的动画各自带着上一次推下去的除数。恢复只推此刻绑着的
        那一只，其余旧 clip 就停在降帧档；而恢复之后 ``poll()`` 处于活跃态直接早
        返回，此后**再没有任何一次复推会纠正它们** —— 用户切回那路动画，它永久半帧
        直到重启进程（Astra 2026-11-01 审查反例）。

        只发生在切档那一次（恢复瞬间），稳态零成本；``decode_pace_external`` 的
        clip 照旧跳过（见 :meth:`_apply`）。
        """
        for sprite in self._sprites():
            for clip in self._library_clips(sprite):
                self._apply(clip, 1)

    @staticmethod
    def _library_clips(sprite):
        """这只所属素材库里**已创建**的 clip（读不到/接口缺失 = 空，绝不抛）。"""
        library = getattr(sprite, "library", None)
        movies = getattr(library, "movies", None)
        if not callable(movies):
            return ()
        try:
            return tuple(movies().values())
        except Exception:
            logger.debug("idle-fps: 读库内 clip 失败（跳过该库）", exc_info=True)
            return ()
