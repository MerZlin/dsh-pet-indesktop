from __future__ import annotations

import logging

import shiboken6

from .. import feature_activation as feature_activation_mod


class IslandAssembly:
    def assemble_island(self) -> None:
        self.island = None
        self.island_collision = None  # 果冻墙：岛的静态碰撞体（pet/island/collision.py）
        self.island_chat = None  # 岛对话气泡：桌宠隐藏时的交互面（pet/island/chat.py）

    def _on_dsh_state_changed(self, from_state: str, to_state: str) -> None:
        """订阅 DSH 统一状态变化（共享 Agent 联动管理器转发；收敛器是纯逻辑，
        读方是 DshMonitor 自身）。AppShell 侧只剩灵动岛的状态点——
        thinking/attention 注入联动管线与 offline 收口常驻气泡都在管理器内部完成。

        转发的是**收敛态原文**（八态），不再压成活跃布尔：状态点五态体系（空闲/
        工作/待确认/完成/错误）与优先级判定在岛内解析（``set_dsh_state``），
        这里不做第二套映射。
        """
        island = getattr(self, "island", None)
        if island is not None and shiboken6.isValid(island):
            island.set_dsh_state(to_state)

    def _sync_dynamic_island(self) -> None:
        """按配置创建/隐藏灵动岛；桌宠隐藏后灵动岛仍可常驻。"""
        island_cfg = self.config.get("dynamic_island", {})
        enabled = bool(island_cfg["enabled"]) if isinstance(island_cfg, dict) else False
        if not feature_activation_mod.is_active("dynamic_island"):
            # 功能模块未激活 = 岛**不创建**（下面的 hide 分支只停定时器，岛对象、
            # 四路采样槽与 FPS 订阅都还留着，那条路径不算停用）。岛自己的
            # ``dynamic_island.enabled`` 是行为开关（新配置默认开启），绝不拿它判模块激活。
            enabled = False
        if not enabled:
            if getattr(self, "island", None) is not None:
                self.island.hide()
            # 4.3：overlay 拓扑摘岛桥（岛停用即撤墙）
            overlay_shell = getattr(self, "_overlay_shell", None)
            if overlay_shell is not None:
                overlay_shell.attach_island(None)
            body = getattr(self, "island_collision", None)
            if body is not None and body.has_local_island:
                body.stop()
            # 仍走统一的碰撞同步入口；overlay 的桥在上面摘掉，legacy 本体
            # 按配置和本地岛对象收敛，不再依赖跨进程几何。
            self._sync_island_collision(island_cfg)
            return
        if getattr(self, "island", None) is None:
            from ..island.dynamic_island import DynamicIsland

            self.island = DynamicIsland(self.config)
            # 纯桌宠版（无聊天模块）：hidden_chat 的岛单击路由回退为展开卡片，
            # 防"桌宠隐藏 → 岛点了没反应 → 无法恢复"的死锁。getattr 兼容
            # __new__ 测试桩（property 内 AttributeError 时取默认 True）
            self.island.set_chat_available(bool(getattr(self, "enable_chat", True)))
            # 岛图标默认取鱼本体头像（图片路径不碰 emoji 字体栈，见 dynamic_island
            # 的 _icon_pixmap 注释）；帧未就绪时岛侧只画底圈并稍后重试
            self.island.set_icon_provider(self._island_icon_pixmap)
            # 岛名是**当前身份**的名字：角色身份走每宠视图，不是进程级配置
            # （换完角色岛名还停在默认那只，见 _identity_config）
            self.island.set_identity_provider(self._identity_config)
            self.island.clicked.connect(self._toggle_pet_from_island)
            self.island.toggle_pet_requested.connect(self._toggle_pet_from_island)
            self.island.open_chat_requested.connect(self._open_chat_from_island)
            self.island.open_settings_requested.connect(self._open_settings_from_island)
            # 桌宠隐藏时单击岛：弹/收锚定岛的对话气泡（hidden_chat 开启时）
            self.island.chat_requested.connect(self._chat_from_island)
            # 卡片展开 → 静默刷新余额（不冒泡、不播动画，只更新岛卡片）
            self.island.card_expanded.connect(self._quiet_balance_refresh)
            # 进程级聊天完成订阅：AI 回复到达 → 岛播事件动效并记录最近消息。
            # 订阅面是全局的，播不播是各 service 实例的策略：助手面板关掉了自己那份
            # （`ChatService.set_broadcast_finished`），任务正文不会进这里。
            # 无聊天功能的打包变体会排除 pet.chat（参照 config.py 的同款守卫），
            # 那里跳过订阅即可，灵动岛本体照常可用。
            try:
                from ..chat.service import ChatService
            except ImportError as exc:
                if str(getattr(exc, "name", "") or "").startswith("pet.chat"):
                    ChatService = None  # 无聊天打包变体：跳过订阅，岛本体照常
                else:
                    raise
            if ChatService is not None:
                ChatService.register_global_finished(self._on_global_chat_finished)
        self.island.refresh_from_config()
        # 批5.2a：灵动岛按**聚合**可见态同步（任一窗可见 = 可见），替代只看主窗。
        self.island.set_pet_visible(self._aggregate_pet_visible())
        self.island.show()
        # 4.3：overlay 拓扑下岛墙由 sprite 碰撞世界的岛桥接管（attach 幂等）。
        # 岛自己的 collision_enabled 门只能在这里判：旧 body 路径
        # （_sync_island_collision）读到该键后走 overlay 分支直接 return，键值被
        # 丢弃，到达桥的唯一通道是本调用点。关着时按岛桥的文档化口径传 None
        # （attach_island(None) = 摘桥）——不建桥，岛 hide/show 也不会复活墙；
        # 键缺失/非 dict 一律按 True（与 _sync_island_collision 的清洗口径一致）。
        overlay_shell = getattr(self, "_overlay_shell", None)
        if overlay_shell is not None:
            wall_enabled = bool(island_cfg.get("collision_enabled", True)) \
                if isinstance(island_cfg, dict) else True
            overlay_shell.attach_island(self.island if wall_enabled else None)
        self._sync_island_collision(island_cfg)

    def _sync_island_collision(self, island_cfg) -> None:
        """果冻墙：按配置创建/启停岛的碰撞体（island_collision.py）。

        本进程直连硬墙：岛作为屏幕边界式位置墙，在统一位置出口
        move_window_towwards 里逐次钳制——身体框任何移动都进不了岛区，
        杜绝采样间隙导致的穿透抽搐；岛被拖到桌宠身上由 on_geometry_changed
        事件驱动推出。
        4.4a：跨进程几何发布/远端复制（attach_publisher / on_remote_snapshot）
        随多进程多宠退役层停用——岛上桌宠的碰撞反馈只在本进程结算。
        """
        enabled = bool(island_cfg.get("collision_enabled", True)) \
            if isinstance(island_cfg, dict) else True
        # 4.3：overlay 拓扑下旧果冻墙整体让路——墙已由 sprite 碰撞世界的
        # 岛桥（pet/island/bridge.py，attach_island 接线）接管；旧 body 的
        # pets_provider 只认 PetWindow（overlay 无窗），且 on_geometry_changed
        # 是单槽，被它抢占后岛桥几何断更
        if getattr(self, "_overlay_shell", None) is not None:
            return
        body = getattr(self, "island_collision", None)
        if not enabled:
            if body is not None:
                body.stop()
            return
        # 岛本身没启用（``self.island is None``）时不该建碰撞体：墙的每一个判据
        # 都要问岛（可见性/几何/模式），没有岛就只有"永远不生效"这一种结果，
        # 却会给每只宠挂上 ``_island_clamp_body`` 钩子——历史上那条钩子里的
        # 判空缺失曾让移动整体静默失效（issue #311）。
        if getattr(self, "island", None) is None:
            body = getattr(self, "island_collision", None)
            if body is not None:
                body.stop()
            return
        if body is None:
            from ..island.collision import IslandCollisionBody

            body = IslandCollisionBody(
                self.island, self.config,
                pets_provider=lambda: [
                    inst.win for inst in self._instances if inst.win is not None
                ])
            self.island_collision = body
            if self.island is not None:
                self.island.on_geometry_changed = body.submit
                self.island.on_pet_visibility_changed = body.set_own_pet_visible
        # 4.4a：岛几何的跨进程发布通道（attach_publisher / detach_publisher）
        # 随多进程多宠退役层停用——本进程直连硬墙不再向碰撞世界注册静态成员。
        try:
            body.start()
        except Exception:
            # 岛对象异常（如测试桩无 geometry）时碰撞体降级为不启用，
            # 不影响灵动岛本体功能。
            logging.exception("启动灵动岛碰撞体失败")

    def _open_chat_from_island(self) -> None:
        if not getattr(self, "enable_chat", True):
            # no-chat 打包变体：给可见反馈（岛弹跳），不静默 no-op
            island = getattr(self, "island", None)
            if island is not None and shiboken6.isValid(island):
                island.bump(1.5, 0.0, -1.0)
            return
        # 桌宠全部隐藏：快速气泡锚不到桌宠，改弹到岛上（岛是对话代理）
        if not self._aggregate_pet_visible() and self._island_chat_available():
            self._show_island_chat(activate=True)
            return
        inst = self.instance
        if inst is not None and callable(getattr(inst, "open_quick_chat", None)):
            inst.open_quick_chat()

    def _island_hidden_chat_enabled(self) -> bool:
        island_cfg = self.config.get("dynamic_island", {})
        if not isinstance(island_cfg, dict):
            return False
        return bool(island_cfg.get("hidden_chat", True))

    def _island_interactive(self) -> bool:
        """岛当前是不是**启用且可见**的交互面。

        ``_sync_dynamic_island`` 关岛走的是 ``hide()`` + 摘桥，**不销毁对象**——
        「对象保留 ≠ 交互面可用」。判据读宿主这一侧的运行态（模块激活快照 +
        本进程内存里的岛启用真值 + 岛窗自己的显隐），不读磁盘：岛开关可能是
        运行中改的（托盘菜单 / 设置子进程落盘后由 config watcher 收口），磁盘上
        那份随时可能滞后一拍。
        """
        if not feature_activation_mod.is_active("dynamic_island"):
            # 功能模块未激活：岛对象根本不该存在（见 _sync_dynamic_island），这里
            # 是同一口径的兜底——判据只读「模块激活 ∧ 岛开关 ∧ 岛窗可见」三件
            # 事，绝不因为「岛对象非空」就当成交互面可用。
            return False
        island = getattr(self, "island", None)
        if island is None or not shiboken6.isValid(island):
            return False
        island_cfg = self.config.get("dynamic_island", {})
        if not isinstance(island_cfg, dict) or not island_cfg["enabled"]:
            return False
        try:
            return bool(island.isVisible())
        except (AttributeError, RuntimeError):
            # 测试替身/已销毁的原生窗口：宁可判成不可用（不弹孤窗），也不赌
            return False

    def _island_chat_available(self) -> bool:
        """岛对话气泡可用：聊天功能在 + 岛是启用可见的交互面 + hidden_chat 开。

        关岛之后（运行中改的也算）这里的三个"岛还在"的门都必须同时成立，否则隐藏
        桌宠时的反馈改道/后台回复会锚着岛旧位置弹气泡——一个用户关掉的岛还在屏幕
        上冒泡（2026-10-09 审查 R07）。
        """
        if not getattr(self, "enable_chat", True):
            return False
        if not self._island_interactive():
            return False
        return self._island_hidden_chat_enabled()

    def _chat_identity_config(self):
        """岛对话面的**身份配置视图**（角色与会话的真值 = slot0 档案，规范 §二）。

        共享会话的角色由 **slot0 自己的档案**决定：`slot0` 关闭（留槽）不改变它，
        子宠切自己的角色也不改变它。`AppShell.instance` 的配置面就是那条路由视图
        （``SlotRoutedConfig(..., 0)``）：每宠键（含 ``character``）从 `config-slot-0.json`
        读、缺键取同源默认，全局键（``chat_settings`` / 密钥 / 会话目录身份）仍取主配置。
        这正是"一份会话、一个角色、会话归共享"的落点。

        为什么不能直接用 ``self.config``（全局面）：迁移已经把 slot0 的每宠键从
        ``config.json`` 抽走，全局面上那个 ``character`` 只是**出厂默认的残留**。用它
        构造岛气泡 = 第一次点岛就进默认角色的会话/人设，而完整聊天窗与宠物快速对话走
        的是 slot0 档案——同一个应用里两套角色。（``sync_chat_character`` 只修已存在的
        岛气泡，修不了首次构造；2026-10-10 终审 A02。）

        拿不到实例（精简装配 / 测试替身）时回退全局面。
        """
        config = getattr(getattr(self, "instance", None), "config", None)
        return config if config is not None else self.config

    def _identity_config(self):
        """进程级服务的**角色身份**取源：当前呈现身份的每宠视图。

        ``character`` 属 ``PER_PET_KEYS``，真值在 ``config-slot-N.json``；全局面那个
        ``character`` 是出厂默认的残留（slot0 迁移与 ``Config.save`` 都会把每宠键从
        ``config.json`` 清掉）。所以灵动岛名、托盘「切换角色」勾选、主动识屏的
        ``pet_name`` 三条进程级读点一律经这里取当前身份——不是「没有值」，是**稳定
        读到错的默认值**（2026-10-19 用户反馈：换完角色，灵动岛名还是默认那只）。

        两条拓扑各自的"该宠此刻真正在用的那份视图"，不另造读取口径：

        - overlay：主宠是 sprite，取壳的 ``_sprite_config(主 sprite)``（配置同步边界
          会作废它的快照，换角色后立刻是新值）；
        - legacy：``PetInstance.config`` 那条 slot0 路由视图。

        overlay 壳还没有主 sprite（启动期、slot0 档案被降级、退出收口后）时退回同一条
        slot0 视图：两者读的都是 slot0 档案，不会给出第二个真值。
        """
        overlay = getattr(self, "_overlay_shell", None)
        sprite = getattr(overlay, "sprite", None)
        sprite_config = getattr(overlay, "_sprite_config", None)
        if sprite is not None and callable(sprite_config):
            return sprite_config(sprite)
        return self._chat_identity_config()

    def _show_island_chat(self, *, activate: bool = True,
                          reply_text: str | None = None) -> None:
        """弹出锚定灵动岛的对话气泡（activate=False 为不抢焦点的预览弹出）。"""
        if not self._island_chat_available():
            return
        from ..island.chat import IslandChatBubble

        chat_config = self._chat_identity_config()
        if getattr(self, "island_chat", None) is None:
            self.island_chat = IslandChatBubble(chat_config)
            self.island_chat.show_pet_requested.connect(self._show_pets_from_island_chat)
        bubble = self.island_chat
        bubble.open_chat_callback = self._open_full_chat_from_island_chat
        bubble.settings = chat_config.chat_settings()
        bubble.refresh_session()
        bubble.show_for_island(self.island, activate=activate, reply_text=reply_text)

    def _chat_from_island(self) -> None:
        """桌宠隐藏时单击岛：气泡已开则收起，否则弹出（交互式）。

        **没有对话能力的变体（纯桌宠版，打包时排除 `pet.chat`）**走不到气泡：
        岛是桌宠隐藏后唯一的常驻交互面，此时单击直接**把桌宠叫回来**。
        旧行为是发完 `chat_requested` 后被 `_show_island_chat` 的可用性闸门
        静默挡掉，用户点了完全没反应（2026-09-23 修复）。
        """
        if not self._island_chat_available():
            self._show_pets_from_island_chat()
            return
        bubble = getattr(self, "island_chat", None)
        if bubble is not None and shiboken6.isValid(bubble) and bubble.isVisible():
            bubble.close()
            return
        self._show_island_chat(activate=True)

    def _open_full_chat_from_island_chat(self) -> None:
        inst = getattr(self, "instance", None)
        if inst is not None and callable(getattr(inst, "open_chat", None)):
            inst.open_chat()

    def _island_feedback_available(self) -> bool:
        """桌宠隐藏期间灵动岛反馈面是否可用（window 的联动暂停决策探针）。

        可用时隐藏不暂停联动监视器：DSH 事件继续驱动岛反馈气泡；
        不可用（无聊天模块 / 岛未启用 / hidden_chat 关）时照旧暂停省电。"""
        return self._island_chat_available()

    def _island_feedback_bubble(self, text: str, subtitle: str = "",
                                duration_ms: int = 3200) -> bool:
        """桌宠隐藏时的反馈气泡改道面（window_alerts.redirect_hidden_bubble 注入调用）。

        DSH 联动状态/提醒等非交互气泡在桌宠隐藏期间改弹到岛对话气泡
        （预览式，不抢焦点，超时自动收回，后到覆盖）。岛对话不可用
        （无聊天模块 / 岛未启用 / hidden_chat 关 / 桌宠其实可见）时返回
        False，调用方维持原丢弃行为。

        岛聊天**有在途请求**时同样返回 False（丢弃本轮反馈）：气泡是同一个，
        预览式改写会把在途请求的 request_id 清掉，真实回答随后被完成回调按
        request_id 静默丢掉（既不显示也不落库）——聊天明显比一条状态气泡重要。
        不排队：这类反馈是"正在想办法/开始干活"的瞬时状态，压到回答之后才送
        等于送达一条过期消息（与 :meth:`_on_global_chat_finished` 的"气泡在场
        则跳过"同一取舍）。"""
        if self._aggregate_pet_visible() or not self._island_chat_available():
            return False
        island = getattr(self, "island", None)
        if island is None or not shiboken6.isValid(island):
            return False
        from ..island.chat import IslandChatBubble

        if getattr(self, "island_chat", None) is None:
            self.island_chat = IslandChatBubble(self._chat_identity_config())
            self.island_chat.show_pet_requested.connect(self._show_pets_from_island_chat)
        bubble = self.island_chat
        asker = getattr(bubble, "request_in_flight", None)
        if callable(asker) and asker():
            return False
        bubble.open_chat_callback = self._open_full_chat_from_island_chat
        bubble.show_feedback(island, text, subtitle=subtitle, duration_ms=duration_ms)
        return True

    def _show_pets_from_island_chat(self) -> None:
        """岛对话气泡里的「显示桌宠」：恢复全部窗并同步岛状态。

        overlay 拓扑下 ``instances[].win`` 恒为 None（PetWindow 不构造），旧的全窗
        ``show()`` 循环一只都命不中——宠物实际没恢复，岛却被直接标成可见。恢复面是
        唯一合成窗，那里走壳自己的 ``set_pet_visible(True)``（``overlay.show()`` +
        共享子系统 resume + 岛状态同步，与岛单击 toggle 同一条路，见
        ``overlay_shell.py`` 的 ``set_pet_visible``）。

        整窗恢复之后还要补一手**逐只恢复**（见 :meth:`_restore_overlay_sprites`）：
        壳的逐只隐藏是用户显式决定（托盘「显示这只」），``set_pet_visible(True)``
        按设计保留它——只走整窗恢复的话，逐只全藏过的桌宠"窗在、宠不在"，岛却被
        标成可见。
        """
        overlay = getattr(self, "_overlay_shell", None)
        if overlay is not None:
            overlay.set_pet_visible(True)
            self._restore_overlay_sprites(overlay)
        else:
            for inst in getattr(self, "_instances", []):
                win = getattr(inst, "win", None)
                if win is not None:
                    win.show()
        island = getattr(self, "island", None)
        if island is not None and shiboken6.isValid(island):
            island.set_pet_visible(True)
        bubble = getattr(self, "island_chat", None)
        if bubble is not None and shiboken6.isValid(bubble):
            bubble.close()

    def _restore_overlay_sprites(self, shell) -> None:
        """整窗恢复后仍无可见 sprite 时，把逐只被藏的 sprite 全部恢复可见。

        ``OverlayShell.set_pet_visible`` 的语义是「整窗显隐保留逐只选择」（壳的
        ``_set_all_clips_paused`` 恢复侧显式跳过 ``visible`` 为假的 sprite，托盘
        「显示这只」的隐藏不会被整窗显示悄悄解除）——那条语义是对的，问题在于岛
        气泡「显示桌宠」是**唯一**能把隐藏的桌宠叫回来的手柄（桌宠不可见时用户够
        不着托盘逐只菜单），它不能只恢复窗。

        只在**一只可见的都没有**时才补这一步：有可见 sprite 就一根逐只标志都不碰，
        用户的逐只选择原样保留；没有 sprite 清单的精简装配/测试替身按「窗口可见即
        可见」处理（与 :meth:`_overlay_sprite_visible` 同一口径），什么都不做。

        遍历**全部宿主**：混合缩放下每块屏一张窗，只恢复主窗的话副屏那几只藏着的
        宠永远叫不回来（用户点了「显示桌宠」却仍有屏是空的）。
        """
        if self._overlay_sprite_visible(shell):
            return
        setter = getattr(shell, "set_sprite_visible", None)
        if not callable(setter):
            return
        for host in self._overlay_hosts(shell):
            sprites = getattr(getattr(host, "overlay", None), "sprites", None)
            if sprites is None:
                continue  # 该宿主没有 sprite 清单接口（精简装配）
            for sprite in list(sprites):
                setter(sprite, True)

    def _open_settings_from_island(self) -> None:
        inst = self.instance
        if inst is not None and callable(getattr(inst, "open_modern_settings", None)):
            inst.open_modern_settings()

    def _on_global_chat_finished(self, text: str) -> None:
        """ChatService 全局完成回调（GUI 线程）：驱动灵动岛事件动效。"""
        island = getattr(self, "island", None)
        if island is None or not shiboken6.isValid(island):
            return
        island.set_last_message(text)
        island.notify_event("reply")
        # 桌宠隐藏时岛是唯一常驻交互面：回复到达在岛上弹预览气泡（不抢焦点，
        # 超时自动收回）。岛气泡在场时跳过——多半是气泡自己刚回完话，别再弹。
        if not self._aggregate_pet_visible() and self._island_chat_available():
            bubble = getattr(self, "island_chat", None)
            if bubble is not None and shiboken6.isValid(bubble) and bubble.isVisible():
                return
            # 完整聊天窗已打开：回复已有去处，不再弹岛预览
            for inst in getattr(self, "_instances", []):
                for _attr in ("legacy_chat_window", "modern_chat_window"):
                    _w = getattr(inst, _attr, None)
                    if _w is not None and shiboken6.isValid(_w) and _w.isVisible():
                        return
            self._show_island_chat(activate=False, reply_text=text)

    def _aggregate_pet_visible(self) -> bool:
        """是否有任一窗可见（聚合可见态——灵动岛按它同步 set_pet_visible）。"""
        overlay = getattr(self, "_overlay_shell", None)
        if overlay is not None:
            # overlay 拓扑：instances[].win 恒为 None（PetWindow 不构造），
            # 聚合可见态由合成窗承担。但合成窗是**常驻**透明全屏窗——逐只显隐
            # （OverlayShell.set_sprite_visible）只翻 sprite.visible、不关它，故
            # 窗口可见只是必要条件：还要至少剩一只可见 sprite（见下）。混合缩放
            # 下一块屏一张窗（多宿主）：任一张窗可见 + 任一宿主上有一只可见即成立，
            # 只看主窗会把"主窗空着、副屏还有宠"判成隐藏。
            windows = [getattr(host, "overlay", None)
                       for host in self._overlay_hosts(overlay)]
            if not any(self._window_visible(window)
                       for window in windows if window is not None):
                return False
            return self._overlay_sprite_visible(overlay)
        return any(
            inst.win is not None and getattr(inst.win, "isVisible", lambda: True)()
            for inst in self._instances
        )

    @staticmethod
    def _overlay_hosts(shell) -> list:
        """壳的全部宿主（混合缩放下每块屏一个）；没有 ``hosts()`` 的精简装配按单宿主算。"""
        getter = getattr(shell, "hosts", None)
        return list(getter()) if callable(getter) else [shell]

    @staticmethod
    def _window_visible(window) -> bool:
        """该窗口是否在屏上；原生窗口已销毁（RuntimeError）算不可见。"""
        try:
            return bool(window.isVisible())
        except RuntimeError:
            return False

    @staticmethod
    def _overlay_sprite_visible(shell) -> bool:
        """是否至少有一只可见 sprite（主宠与子宠、**每块屏的窗**同等计入）。

        逐只藏光全部 sprite 后窗口仍 ``isVisible()``，此时桌宠在屏幕上其实一只
        都没有——聚合若判可见，岛会把快速对话锚到不可见的 sprite，隐藏期该弹的
        岛气泡也不再弹。可见性读壳自己的 ``_sprite_visible``（同一判据，含鸭式
        sprite 的兜底）。

        遍历全部宿主：混合缩放下每块屏一张窗，只看主窗（``shell.overlay``）会把
        "全迁到副屏"判成一只都没有、把"主窗藏光但副屏有宠"判成隐藏。两种兜底要
        分开：**没有** sprite 清单这个接口（精简装配/测试替身）→ 按「窗口可见即
        可见」；清单**存在**但一只都没有 → 真的没有可见宠。
        """
        probe = getattr(shell, "_sprite_visible", None)
        has_list = False
        for host in IslandAssembly._overlay_hosts(shell):
            sprites = getattr(getattr(host, "overlay", None), "sprites", None)
            if sprites is None:
                continue  # 这个宿主没有 sprite 清单接口
            has_list = True
            for sprite in list(sprites):
                visible = (probe(sprite) if callable(probe)
                           else getattr(sprite, "visible", True))
                if visible:
                    return True
        return not has_list

    def _toggle_pet_from_island(self) -> None:
        # overlay 拓扑：inst.win 全为 None，旧循环拿不到任何窗——路由到
        # OverlayShell（其 set_pet_visible 自带岛状态同步与共享子系统
        # pause/resume，语义 = 下方 legacy 全窗 toggle 的单窗形态）。
        overlay = getattr(self, "_overlay_shell", None)
        if overlay is not None:
            overlay._toggle_pet_visible()
            return
        # 批5.2a §③.4：灵动岛单击 toggle **全部**窗（任一可见 → 全部隐藏；否则全部显示），
        # 并按聚合可见态同步 set_pet_visible（替代 spike 只 toggle 主窗的 P2-5 缺口）。
        wins = [inst.win for inst in self._instances if inst.win is not None]
        if not wins:
            return
        any_visible = any(getattr(w, "isVisible", lambda: True)() for w in wins)
        if any_visible:
            for w in wins:
                w.hide(notify=False)
        else:
            for w in wins:
                w.show()
        if getattr(self, "island", None) is not None:
            self.island.set_pet_visible(not any_visible)

    def _island_icon_pixmap(self):
        """灵动岛"鱼本体头像"：取首个桌宠窗的当前帧图标；无窗/无帧返回 None（岛侧会重试）。

        4.4a overlay 拓扑：``instances[].win`` 恒为 None（单合成窗，桌宠在
        OverlayShell 里），图标改从壳的主 sprite 当前帧取（``OverlayShell.icon_pixmap``
        与旧 ``PetWindow.icon_pixmap`` 同款裁剪/缩放）；两处都取不到才返回 None，
        岛侧按 provider 契约（dynamic_island._icon_pixmap 不缓存 None）稍后重试。
        """
        for inst in getattr(self, "_instances", []):
            win = getattr(inst, "win", None)
            if win is not None:
                pm = win.icon_pixmap(64)
                if pm is not None and not pm.isNull():
                    return pm
        overlay_shell = getattr(self, "_overlay_shell", None)
        if overlay_shell is not None:
            pm = overlay_shell.icon_pixmap(64)
            if pm is not None and not pm.isNull():
                return pm
        return None
