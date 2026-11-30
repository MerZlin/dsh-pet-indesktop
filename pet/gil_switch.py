# -*- coding: utf-8 -*-
"""进程级 GIL 切换间隔（D3.1f）：``sys.setswitchinterval`` 的唯一设定点。

## 为什么需要它

本应用稳态下常驻 3 条帧解码线程（``frameseq_clip`` 的共享预取池）+ 监视器/DSH 等
后台线程，它们与 GUI 线程共用同一把 GIL。CPython 默认切换间隔 5ms 的语义是：一条
线程可以在持有 GIL 期间连续跑满 5ms 才被要求交锁——而单帧解码就是 ~2.03ms，
于是 GUI 线程的 16ms 拍/绘制事件最长要等一个切换周期才能拿到锁。

实测（``evidence/45/d31d-tail-fix.md`` §7.5 与 §8，冻结尺子、同一棵树只切这个开关）：

| 8 宠稳态帧间隔 | p95 | p99 |
|---|---|---|
| 默认 5ms（三轮） | 17.74 / 18.50 / 17.95（2/3 过 18ms） | 19.36 / 21.67 / 19.63 |
| **1ms（三轮）** | **16.99 / 17.61 / 17.13（3/3 过）** | **19.07 / 18.79 / 18.85（3/3 过）** |

代价：切换更频繁 ⇒ 每次切换的固定开销按比例上升；实测 CPU 与非默认值区间重叠
（8 宠稳态 77.9–80.3%），私有内存/句柄/线程数不变。

## 为什么只能这么放

- **它是解释器全局量**：``sys.setswitchinterval`` 改的是 CPython 的
  ``gil_drop_request`` 超时，**没有 per-thread 版本**。"只在某个线程里设"在实现上
  不存在——在任何线程里调用都作用于全进程。所以它不是某个控制器/服务的配置，
  而是进程启动纪律。
- **必须在任何工作线程起来之前设一次**：晚于它们的话，早期那批解码已按旧值跑过，
  形成"部分生效"的不可复现状态。故调用点放在 ``pet/app.py`` 的 ``main()`` 第一行
  （``python -m pet`` 与打包产物同一条路径），早于 ``QApplication`` 与全部控制器。
- **不放模块 import 期**：``pet.app`` 会被设置进程与大量测试 import，import 期副作用
  会污染它们，也让开关无法只在"真跑主进程"时生效。
- **不在每个工作线程里各自设**：见第一条（不存在该接口）；重复设置只会让先起的
  线程读到另一个值，反而制造不一致。

## 怎么关

``PET_GIL_SWITCH_MS``：未设 = :data:`DEFAULT_SWITCH_INTERVAL_SECS`（1.0 毫秒）；
``0`` = 关闭（保持解释器默认，A/B 的"改动前"口径）；其它值按毫秒解析并夹到
[0.1, 50]。非法值回落默认——配置错误绝不阻止桌宠启动。
"""
from __future__ import annotations

import logging
import os
import sys

#: 默认切换间隔（秒）= 1ms。
DEFAULT_SWITCH_INTERVAL_SECS = 0.001

#: 允许的值域（秒）：下界防"每字节都切"（把 CPU 全烧在切换上），上界 50ms 与
#: 解释器默认量级同阶（再大就会让 GUI 一拍被后台线程钉住）。
MIN_SWITCH_INTERVAL_SECS = 1e-4
MAX_SWITCH_INTERVAL_SECS = 0.05

#: 环境变量名（毫秒；0 = 关闭）。
ENV_KEY = "PET_GIL_SWITCH_MS"


def switch_interval_secs() -> float | None:
    """要设给 ``sys.setswitchinterval`` 的秒数；``None`` = 保持解释器默认。"""
    raw = os.environ.get(ENV_KEY)
    if raw is None:
        return DEFAULT_SWITCH_INTERVAL_SECS
    try:
        millis = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_SWITCH_INTERVAL_SECS
    if millis <= 0.0:
        return None
    return min(MAX_SWITCH_INTERVAL_SECS, max(MIN_SWITCH_INTERVAL_SECS, millis / 1000.0))


def apply_gil_switch_interval() -> None:
    """设定进程级 GIL 切换间隔（幂等；失败只记 debug，绝不阻止启动）。

    调用点纪律见模块 docstring：只能是 ``pet/app.py::main`` 的第一条语句。
    """
    seconds = switch_interval_secs()
    if seconds is None:
        return
    try:
        if abs(sys.getswitchinterval() - seconds) < 1e-9:
            return
        sys.setswitchinterval(seconds)
    except (ValueError, TypeError, AttributeError):  # pragma: no cover - 极端解释器
        logging.getLogger(__name__).debug("设置 GIL 切换间隔失败", exc_info=True)
