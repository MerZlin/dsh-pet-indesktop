# -*- coding: utf-8 -*-
"""配置发布后通知已存在的助手面板（核心侧窄口，no-chat 产物里整包缺席）。

**为什么单独一个模块**（复审第二轮 P1-1）：三端构建脚本对 no-chat 变体一律
``--exclude-module pet.chat`` **和** ``--exclude-module pet.assistant``，而
``AppShell._apply_external_config_change`` 每次外部保存都会走一次这条通知。无条件
``from .assistant.live_panels import ...`` 就是 ``ModuleNotFoundError``：用户改一个
无关设置，整条运行期应用链断在这里，而不是"没东西可通知"。

放在 ``pet/services/`` 而不是 ``app.py`` 里，与 ``window_wiring.py`` 同一口径：
``pet/app.py`` 是 C 线结构行预算骨架（4988，零余量），新职责先拆进职责模块，调用点
只留一行转发。

判据沿用仓库唯一那一条（``pet/__main__._assistant_available`` 用的也是它）：
``module_manifest.module_present`` 查表——不 import、不执行、也不吞 ``ImportError``。
（"查表"就是这条判据的全部意义：把 ``ImportError`` 收进 ``try`` 会把真正的依赖错误
一起藏起来，而坏依赖该炸就炸。）两个包一起问：助手硬依赖 chat 的工具内核，
``pet.assistant`` 的包初始化会连带 import 它。
"""

from __future__ import annotations


def notify_open_panels(instances=()) -> int:
    """通知**已存在**的助手面板刷新状态；返回真的刷到了几个（产物不带助手 → 0）。

    `instances` 是各 `PetInstance`：``publish_to_open_panels`` 先让每份配置视图吸收
    这次 reload（有未保存草稿时它自己只刷授权快照），再 ``refresh_all``。**不碰**设置
    抽屉控件——那会把用户还没保存的草稿按配置重填吞掉。
    """
    from ..module_manifest import module_present

    if not (module_present("pet.assistant") and module_present("pet.chat")):
        return 0
    from ..assistant.live_panels import publish_to_open_panels

    return publish_to_open_panels(instances)
