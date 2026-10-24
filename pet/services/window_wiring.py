# -*- coding: utf-8 -*-
"""每窗回调接线（S5 从 `pet/app.py` 拆出，骨架减负）。

**为什么拆**：`pet/app.py` 是 4.5.0 C 线的结构行预算骨架（预算 4988，拆分前实测
4988——零余量）。肥鱼助手要在窗口上多挂一个 `on_open_assistant`，按 `AGENTS.md`
的纪律「新职责先拆进对应职责模块」，先把这段**纯赋值**接线（创建与角色切换共用，
`PetInstance._wire_window` 的两个入口逐行一致）搬出来，`app.py` 只留一行转发。

**零行为变化**：方法体逐字节搬出，`self` 改名为 `instance`（仍是同一个宿主），
赋值顺序与注释原样保留。`RestoreFunWindows` 由调用方显式传入——它是 app 层的
模块级函数（`pet/fun_image_popup.restore_ojingjing_windows`），不在本模块 import，
免得 `services` 与 `app` 之间多一条反向依赖。
"""

from __future__ import annotations


def wire_window(instance, win, *, restore_fun_windows) -> None:
    """把新窗口的回调接线（创建与角色切换共用）。

    进程级操作（余额/更新/生小肥鱼/系统通知）经 ``instance.shell`` 路由，
    其余均为本窗操作；``instance._slot_wrap`` 给每窗回调加日志槽位。
    """
    win.on_switch_character = instance._slot_wrap(instance.switch_character)
    # 构建变体能力（不含 chat 模块闸）：harness 菜单可用性按它判（registry）
    win.chat_build_capable = instance.chat_build_capable
    win.on_open_chat = instance._slot_wrap(instance.open_chat) if instance.enable_chat else None
    win.on_open_quick_chat = instance._slot_wrap(instance.open_quick_chat) if instance.enable_chat else None
    win.on_open_chat_settings = instance._slot_wrap(instance.open_chat_settings) if instance.enable_chat else None
    # 肥鱼助手（4.5.0）：独立面板，与 chat 同一道能力闸（复用它的 provider/工具内核）。
    win.on_open_assistant = instance._slot_wrap(instance.open_assistant) if instance.enable_chat else None
    win.on_show_balance = instance._slot_wrap(instance.shell.show_balance) if instance.enable_chat else None
    # 天气：进程级服务（AppShell.show_weather），与聊天能力无关（独立外部数据源）
    win.on_show_weather = instance._slot_wrap(instance.shell.show_weather)
    win.on_check_update = instance._slot_wrap(instance.shell.check_update)
    win.on_look_synced = instance._slot_wrap(instance.sync_look_to_chat) if instance.enable_chat else None
    # v1-beta：文件识别摘要回写主会话（与主动识屏回写并列的独立回调）。
    win.on_file_digest = instance._slot_wrap(instance.sync_file_digest_to_chat) if instance.enable_chat else None
    win.on_look_screen = win.look_at_screen if instance.enable_chat and hasattr(win, "look_at_screen") else None
    # 截图（快速识屏 P0）：状态与短结果上灵动岛——岛归 AppShell 所有，窗口侧
    # 没有别的路径，这里显式注入取岛回调（岛会被重建，所以传可调用者而非实例）。
    win.screen_capture_island = lambda: getattr(instance.shell, "island", None)
    win.on_open_modern_settings = instance._slot_wrap(instance.open_modern_settings)
    # 桌宠隐藏时的气泡改道面（DSH 联动等非交互反馈气泡 → 灵动岛，见
    # window_alerts.redirect_hidden_bubble）；岛对话不可用时注入方返回 False。
    win.hidden_bubble_redirect = instance.shell._island_feedback_bubble
    # 反馈面可用性探针：隐藏期联动监视器是否跳过低功耗暂停（mixin 消费）。
    win.island_feedback_available = instance.shell._island_feedback_available
    win.on_spawn_pet = instance._slot_wrap(instance.shell.spawn_pet)
    # 「退出子肥鱼」只挂给主肥鱼（instance_id 为空）：子肥鱼进程里该入口的
    # pid==os.getpid() 自我保护会跳过子鱼自己、把主鱼当子鱼 taskkill 掉
    #（实机事故：从子鱼触发清除 → 主鱼被杀、触发的那只子鱼存活）。
    win.on_clear_spawned_pets = (
        instance._slot_wrap(instance.shell.clear_spawned_pets)
        if instance.slot_id in (None, 0) else None)
    # 「恢复默认设置」后的重置级运行态对齐：进程内设置页直接调这里（独立设置
    # 进程没有窗可依附，走 D12 指令通道 → AppShell._consume_settings_command）。
    win.on_settings_reset = instance._slot_wrap(
        lambda: instance.shell.apply_settings_reset(instance))
    win.on_open_todo_panel = instance._slot_wrap(instance.shell.open_todo_panel)
    win.on_open_scheduler_panel = instance._slot_wrap(instance.shell.open_scheduler_panel)
    # 网络信息（issue #172）：右键菜单入口 → 进程级弹窗（overlay 侧由
    # SpriteMenuFacade.on_network_info 走同一方法）。
    win.on_network_info = instance._slot_wrap(instance.shell.open_network_info)
    win.on_voice_chime_now = instance._slot_wrap(instance.shell.trigger_voice_chime_now)
    win.on_toggle_voice_chime = instance._slot_wrap(instance.shell.toggle_voice_chime)
    # 点击自言自语的朗读走同一条音频通道（AppShell 持有，进程内唯一）。
    win.on_self_talk_speak = instance._slot_wrap(instance.shell.speak_self_talk)
    win.on_festival_now = instance._slot_wrap(instance.shell.trigger_festival_now)
    win.on_toggle_festival = instance._slot_wrap(instance.shell.toggle_festival_reminder)
    # 每日一签：菜单「抽支签」→ 出当天的签；on_user_interaction 供
    # 窗口在"用户点了桌宠"时回调（当天没看才提示一行）。
    win.on_divination_draw = instance._slot_wrap(instance.shell.trigger_divination_draw)
    win.on_user_interaction = instance._slot_wrap(instance.shell.divination_hint_on_interaction)
    win.on_restore_fun_windows = restore_fun_windows
    win.on_hidden = instance._slot_wrap(instance._notify_pet_hidden)
    # 4.4b：窗级「退出这只」恒注入（多窗常开化；最后一窗退出即全进程退出，
    # 与旧 flag 关时的 app.quit 分支语义等价）。
    win.on_exit_window = instance._slot_wrap(instance._request_exit_window)
