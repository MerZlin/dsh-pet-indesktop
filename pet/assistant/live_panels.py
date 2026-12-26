# -*- coding: utf-8 -*-
"""已存在的助手面板登记表（进程级，弱引用）。

为什么需要它（复审 P1-2）：顶部那行事实（工作区 / 权限）与「免确认执行」徽标都是**配置的
可见回声**，但助手面板以前只在本窗口保存、构造、发消息这三处刷新。外部写盘——独立设置
进程落盘后主进程 watcher 的 reload（`AppShell._apply_external_config_change`）——只刷了
聊天窗，于是助手顶部停在旧结论：用户关掉了完全授权，徽标还亮着。

**纪律（写在这里而不是调用方）**：通知只调 `refresh_status()`（状态行 + 徽标 + tooltip）。
绝不碰 `settings_drawer.refresh()`——那会把抽屉控件按配置重填，用户还没保存的草稿当场
消失（等于替他撤销改动）。

弱引用：busy 关窗只隐藏，idle 关窗才销毁（`pet/chat/lifecycle.release_window_when_idle`）；
这张表在任何情况下都不许延长窗口寿命，也不许拿一个已删除的 C++ 对象去刷新
（`RuntimeError` 时把它摘掉）。
"""

from __future__ import annotations

import logging
import weakref

log = logging.getLogger(__name__)

__all__ = [
    "has_panel_for", "publish_to_open_panels", "refresh_all", "register", "registered_count",
    "unregister",
]

#: 活着的助手面板（弱集合：不阻止析构，也不改变既有生命周期）。
_PANELS: "weakref.WeakSet" = weakref.WeakSet()


def register(panel) -> None:
    """登记一个面板（`AssistantPanel.__init__` 调用）。"""
    _PANELS.add(panel)


def unregister(panel) -> None:
    """显式摘掉（关窗收口用；弱集合本身也会随对象回收自动清理）。"""
    _PANELS.discard(panel)


def registered_count() -> int:
    """当前登记的面板数（测试与自审读）。"""
    return len(_PANELS)


def has_panel_for(config) -> bool:
    """这份配置在这台进程里有没有活着的产品面板。

    "有没有面板"是**按宿主**问的，不是按进程问的：面板归属由它自己的 `config.dir`
    说明，与 `services.scheduler.assembly_for` 判定"这份配置是不是产品壳的"用同一把
    尺（同一目录 = 同一宿主）。拿进程级总数当判据会把一个宿主的窗口算到另一个宿主
    的连接上——能力声明是按连接协商的，声明了却没人能回答 `scheduleHost.request`。
    """
    directory = getattr(config, "dir", None)
    if directory is None:
        return False
    for panel in _PANELS:
        if getattr(getattr(panel, "config", None), "dir", None) == directory:
            return True
    return False


def refresh_all() -> int:
    """配置发布完成后刷新**已存在**面板的状态；返回真的刷到了几个。

    单个面板刷新失败不许拖累其他窗口：记一条日志继续。已销毁的 C++ 对象
    （`RuntimeError`）顺手摘掉——那是"窗口已经关了"，不是故障。
    """
    refreshed = 0
    for panel in list(_PANELS):
        refresh = getattr(panel, "refresh_status", None)
        if not callable(refresh):
            _PANELS.discard(panel)
            continue
        try:
            refresh()
        except RuntimeError:
            _PANELS.discard(panel)
            continue
        except Exception:  # noqa: BLE001 - 一个面板炸了不许影响别的窗口
            log.exception("助手面板状态刷新失败")
            continue
        refreshed += 1
    return refreshed


def publish_to_open_panels(instances=()) -> int:
    """「配置已经发布」的统一收口（`AppShell._apply_external_config_change` 调）。

    两件事，顺序不能反：

    1. **先让各实例的配置视图吸收这次 reload**：进程内多窗各自 `route_settings_config`
       建了**另一份**主配置对象，不重读就还是旧值——面板读到的"已落盘档位"跟着一起旧。
       有未保存草稿时 `SlotRoutedConfig.reload()` 自己跳过主配置那一路（不破坏编辑基线）。
    2. 再通知已存在的面板**只刷新状态**（`refresh_all`）。绝不碰设置抽屉的控件，否则
       用户还没保存的草稿会被按配置重填吞掉。

    **读取失败不许当成发布成功（复审三审 P0-1）**：`reload` 返回 `False` = 这次没拿到
    可信快照（撞锁/内容损坏）。以前这里把返回值扔掉了，于是"源文件已被外部改成 confirm、
    本进程刷新撞上锁超时"与"刷新成功"在调用方看起来一模一样。现在如实记一条警告并计入
    失败数；运行态那一侧的撤权由 `Config` 自己完成（`_withdraw_persisted_authorization`
    → `trust_active()` 为 False → 确认卡照常弹），这里**再刷新一次面板**就是让徽标跟上
    那个"关"——绝不静默宣称已经应用。

    没有任何面板/实例时是纯空操作（no-chat 打包变体里这条链也不会被 import 到坏东西）。
    """
    failed = 0
    for inst in tuple(instances or ()):
        identity = str(getattr(inst, "instance_id", "") or "")
        reload_config = getattr(getattr(inst, "config", None), "reload", None)
        if not callable(reload_config):
            continue
        try:
            ok = reload_config()
        except Exception:  # noqa: BLE001 - 单个实例重读失败不许拖累发布
            log.exception("实例配置外部重读失败（实例 %s）", identity or "主身份")
            failed += 1
            continue
        if ok is False:
            log.warning(
                "实例配置外部重读没拿到可信快照，本次发布按未生效处理、运行态授权已撤销"
                "（实例 %s）", identity or "主身份")
            failed += 1
    if failed:
        log.warning("本次发布有 %d 个实例没拿到可信快照（这些实例的运行态授权已按撤销处理）",
                    failed)
    return refresh_all()
