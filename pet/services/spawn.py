from __future__ import annotations

import logging
import queue
import threading
import weakref
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer, Qt

from .. import catalog
from .. import slot_manager as slot_manager_mod
from ..config import Config

if TYPE_CHECKING:
    from ..app import PetInstance


class SpawnAssembly:
    def assemble_spawn_count(self) -> None:
        self._spawned_pet_count = 0

    def assemble_spawn_teardown(self) -> None:
        # 批 E：清除子肥鱼链式关闭进行中标记（重复点击忽略，保持幂等）。
        self._clear_spawned_pending = False

    def spawn_pet(self) -> None:
        """生小肥鱼：统一走进程内新窗，不再拉起独立桌宠进程。

        4.4b：多进程多宠退役层删除后，多宠的唯一形态是进程内多窗/多 sprite。
        ``--slot`` / ``DSH_PET_SPAWN_OFFSET_INDEX`` 兼容解析保留（T5），
        落点错峰仍按 spawn 序号计算。

        T4 Phase A：捕获模式（``stream_capture_mode``）重启后走 legacy **单窗**
        形态，多宠已收拢为主宠物；此时再手工生一只，在用户看来就是"又冒出一只
        完整桌宠"，与单窗口径冲突（且 OBS 源列表会出现两个同标题窗口）。显式
        ``PET_RENDER_TOPOLOGY=legacy``（dev 逃生门）同拓扑同语义，一并拒绝。

        slot0 档案**不可用**（``target-corrupt`` 降级）时这条"恢复 slot0"也要拒绝
        （2026-10-10 ops D2-新）：旧链会 ``begin_slot_generation`` → 用**默认视图**
        建一只看着正常的宠 → 把 0 记回活跃集合，而档案层所有写都是 ``refused-corrupt``
        （坏文件确实没被覆盖）。用户拿到一只永远存不住设置的宠，且全程零提示。
        两个拓扑对同一次事故必须同源处置（overlay 侧本来就会失败），故这里改为
        **同样失败 + 说清路径**，坏文件仍一个字节不动。
        """
        if getattr(self, "_exit_started", False):
            return
        from ..overlay_shell import is_overlay_topology
        if not is_overlay_topology():
            if 0 not in self._active_pet_slots:
                if getattr(self, "_slot0_profile_unusable", False):
                    logging.warning("slot0 恢复被拒（档案不可用）：%s",
                                    self.slot0_profile_diagnosis())
                    self._notify_slot0_profile_unusable("恢复 slot0")
                    return
                from .. import pet_profiles

                generation = pet_profiles.begin_slot_generation(self.config.dir, 0)
                if not generation.ok:
                    logging.warning("slot0 恢复失败: %s", generation)
                    return
                self.instance.config.reload()
                self._create_ui_with_character_fallback(str(self.instance.config.get(
                    "character", catalog.DEFAULT_CHARACTER)))
                self._active_pet_slots.append(0)
                self._save_active_set(action="恢复 slot0")
                self._refresh_tray_menu()
                return
            logging.info("直播捕获兼容（单窗形态）下不生小肥鱼：仅主宠物")
            win = getattr(getattr(self, "instance", None), "win", None)
            if win is not None:
                win.show_bubble("直播捕获兼容模式仅主宠物", duration_ms=4000)
            return
        overlay = getattr(self, "_overlay_shell", None)
        if overlay is not None:
            overlay.spawn_pet()
            return
        try:
            self._spawned_pet_count += 1
            self.spawn_in_process_window(self._spawned_pet_count)
        except Exception as exc:
            self._spawned_pet_count = max(0, self._spawned_pet_count - 1)
            logging.exception('进程内生成小肥鱼失败')
            self._show_spawn_error('生小肥鱼失败', str(exc))

    def clear_spawned_pets(self) -> None:
        """右键菜单快捷入口：一键静默退出所有小肥鱼（设置与数据保留）。

        批 I：按用户要求去掉确认框与结果框——操作本身不删数据、子肥鱼可
        随时重新生成，无需确认；子肥鱼消失本身就是反馈，结果写日志。
        4.4a：跨进程文件级清理（``child_pet_cleanup``：runtime 标记 + taskkill）
        停用——退役层删除后不存在跨进程子宠，进程内链式关闭即全部。
        关闭走 QTimer.singleShot(0) 逐只链式执行（每只之间让出事件循环），
        每窗的重资源回收（writer 关闭/agent shutdown）挪到后台 reaper 线程
        （批 G，_on_window_exit_requested 的 defer_heavy_teardown 路径），
         UI 线程只留关窗/摘标记等毫秒级必做步骤。
        """
        if self._clear_spawned_pending:
            # 链式关闭进行中：重复点击直接忽略（同一任务会清干净，保持幂等）。
            return
        refs = [weakref.ref(inst) for inst in self._instances
                if inst is not self.instance]
        if not refs:
            return
        # 设置页闸门**整批前置**（2026-10-11 ops P3-c）：任一目标窗的设置页里用户选了
        # 「继续编辑」，就整次取消、一只都不退（中途才发现的话，前面的宠已经退出去了，
        # "取消"就名不副实）。没有被拒时所有设置页都已经过完闸门，链里再逐只关都是走
        # 既有路径。
        for target in [ref() for ref in refs]:
            if target is not None and not self._settings_window_releasable(target):
                logging.info("一键清除：用户留在设置页里继续改，本次取消")
                return
        self._clear_spawned_pending = True
        QTimer.singleShot(0, lambda: self._clear_spawned_chain(refs, 0))

    def _clear_spawned_chain(self, refs, index: int) -> None:
        """逐只异步关闭进程内子窗（每只之间让出事件循环，UI 不冻结）。

        窗口已销毁（弱引用失效）或已被关闭（不在登记表）则跳过；链尾复位
        进行中标记。异常只记录不中断，保证标记一定复位。
        """
        if getattr(self, "_exit_started", False) or index >= len(refs):
            self._clear_spawned_pending = False
            return
        inst = refs[index]()
        if inst is not None and inst in self._instances:
            try:
                # 批 G：链式路径重资源回收后台化（writer/agent 的有界 join
                # 移出 UI 线程），每窗 UI 线程单步阻塞压到毫秒级。
                self._on_window_exit_requested(inst, defer_heavy_teardown=True)
            except Exception:
                logging.exception(
                    "清除子肥鱼：关闭进程内小肥鱼失败 (slot=%s)",
                    getattr(inst, "slot_id", None))
        QTimer.singleShot(
            0, lambda: self._clear_spawned_chain(refs, index + 1))

    def spawn_in_process_window(self, offset_index: int = 1) -> PetInstance:
        """进程内创建第二个 PetInstance（不共享库/Config/SessionStore）。

        - 新 slot 身份：4.4a 起走 **D6 无锁分配器**（``overlay_spawn_state.
          allocate_slot``，与 overlay 拓扑同一套口径），不再抢 slot-N.lock
          ——多进程多宠退役层的文件锁不再被任何路径使用；
        - 独立 Config(instance_id=slot-N)，显式传 instance_id（不再依赖进程级
          DSH_PET_INSTANCE），独立 MovieLibrary / PetWindow / SessionStore 目录；
        - 碰撞不再经 QLocal 回环：多宠碰撞归 overlay 拓扑的 sprite 世界；
          legacy 的多窗是渲染面（捕获模式收窄），窗间不做跨进程冲量交换。
        """
        overlay = getattr(self, "_overlay_shell", None)
        if overlay is not None:
            overlay.spawn_pet()
            return self.instance
        from ..overlay_shell import is_overlay_topology

        if not is_overlay_topology():
            raise RuntimeError("捕获模式仅允许恢复slot0，不创建额外多宠窗口")
        config_dir = self.config.dir
        from .. import overlay_spawn_state as overlay_spawn_state_mod

        # 进程内 slot 语义 = 窗身份分配：已占用 = 目录内既有 config-slot-N.json
        # 身份 ∪ 本进程活跃窗身份；分配单调增长，永不与保留身份相撞。
        used = {inst.slot_id for inst in self._instances if inst.slot_id is not None}
        slot_id = overlay_spawn_state_mod.allocate_slot(config_dir, active_slots=used)
        instance_id = slot_manager_mod.slot_to_instance_id(slot_id)
        # 新 slot 落种：走共享落种函数。无存档 slot 按主设置落种；存在但未在该
        # 子肥鱼设置界面自定义过的 slot 按主设置刷新；已自定义（user_customized）
        # 的 slot 一个键都不碰。落种/刷新永不写位置键。
        from .. import pet_profiles
        from ..settings_slot_config import route_settings_config

        if not pet_profiles.slot_profile_exists(config_dir, slot_id):
            from ..config import normalize_pet_profile_snapshot

            source = normalize_pet_profile_snapshot(pet_profiles.read_slot_profile(config_dir, 0).data)
            seeded = pet_profiles.write_profile_settings(config_dir, slot_id,
                {key: source[key] for key in pet_profiles.PER_PET_SETTING_KEYS})
            if not seeded.ok:
                raise RuntimeError(str(seeded))
        # 复用主窗同一配置根目录（AppShell.config.dir 的父目录），使所有窗的
        # config-slot-N.json / sessions-slot-N 落在同一 APP_DIR_NAME 下，仅按
        # instance_id 区分；显式传 instance_id，不再依赖进程级 DSH_PET_INSTANCE。
        new_config = route_settings_config(Config(base=self.config.dir.parent, instance_id=instance_id))
        character_id = str(new_config.get('character', catalog.DEFAULT_CHARACTER))
        inst = self._create_spawned_instance(
            new_config, enable_chat=self.enable_chat,
            slot_id=slot_id, spawn_offset=offset_index,
        )
        # 批5.3：P1-6 移除——进程内多窗不再停用任何窗的共享解码；新窗与主窗
        # 共用同一进程级 DecodeFanoutHub（同素材首窗发布、同速窗进食）。
        # build_tray=False：非主窗不再新建/替换进程级托盘，改由 _refresh_tray_menu 聚合。
        inst._build_window(character_id, build_tray=False)
        self._instances.append(inst)
        # 硬墙钩子只在碰撞体 start 时挂过一轮：新窗补挂，否则新鱼会穿过岛。
        island_body = getattr(self, "island_collision", None)
        if island_body is not None:
            island_body.refresh_hooks()
        inst._apply_spawn_offset()
        self._refresh_tray_menu()
        # 批5.2a §③.4：_check_autostart_wanted 逐窗（读各自 config），新窗入列后补一次。
        QTimer.singleShot(3500, inst._check_autostart_wanted)
        # N-5：msg 不手写 [slot-N] 前缀——_slot_wrap/_SlotLogFilter 会加调用方
        # 槽位前缀，叠加成双前缀纯噪音；新窗身份保留在正文里。
        logging.info("进程内新窗已创建 (slot=%s, instance=%s)", slot_id, instance_id)
        return inst

    def _on_window_exit_requested(self, instance: PetInstance,
                                  *, defer_heavy_teardown: bool = False) -> None:
        """窗级「退出这只」（R5 切分）：只收口本窗，不碰其它窗的进程级资源。

        顺序：存本窗位置 → 停本窗预热/Agent → 保存本窗三聊天窗 live session
        （P0-2，对齐 aboutToQuit 安全网）→ 关闭/断开本窗从属窗（P1-5，防 writer
        复活）→ 删本窗 runtime 标记 → 关本窗 sessions writer（非 permanent，
        2s 超时）→ 释放本窗 slot 锁 → 停本窗碰撞会话（P1-1；共享解码 hub 为
        进程级，其 shutdown 是 no-op，不在此停）→ 关本窗 →
        子窗从呈现集合移除；slot0关闭只释放呈现，固定控制instance与共享会话保留。
        不提升、不quit，进程级writer仅在显式退出应用收口。

        ``defer_heavy_teardown=True``（批 G，仅「退出子肥鱼」链式路径使用）：
        把有界但秒级的重资源回收——本窗 sessions writer 关闭（最多 2s join）、
        agent_link shutdown（最多 2s 共享 join）、碰撞会话停止（最多 3s+1s
        wait）——挪到进程级后台 reaper 线程串行执行；UI 线程只保留关窗、
        摘 runtime 标记、释放 slot 锁、从登记表移除等毫秒级必做步骤，
        N 只连清时主桌宠不再冻结。默认 False = 「退出这只」单窗路径保持
        既有同步语义逐位不变。重回收只做线程 join / queued 调用 / 纯 Python
        注册表操作，不触碰 Qt 对象，后台执行安全。

        **第一步是设置页闸门**（2026-10-11 ops P3-c）：进程内设置页开着时先过一遍
        它的关闭闸门（保存/放弃/继续编辑）。用户选「继续编辑」→ **整次收口取消**，
        位置、预热、Agent、会话、引用、活跃集合一个都不动；否则才往下走。放在这里
        而不是收口中途，是因为中途 return 只会留下半死的宠物（见
        ``_settings_window_releasable``）。
        """
        if not self._settings_window_releasable(instance):
            logging.info("退出这只：用户留在设置页里继续改，本次收口取消（一个资源都没动）")
            return
        win = instance.win
        if instance is self.instance:
            if win is None:
                return
            win.save_position()
            win.agent_link_manager = None
            win.proactive_watcher = None
            win.close()
            instance.win = None
            self._active_pet_slots = [n for n in self._active_pet_slots if n != 0]
            self._save_active_set(action="关闭 slot0")
            self._build_empty_pet_tray()
            return
        heavy_jobs: list[tuple[str, object]] = []  # defer 模式的重回收任务
        if win is not None:
            try:
                win.save_position()
            except Exception:
                logging.exception("退出这只：保存位置失败")
            try:
                if getattr(win, 'lib', None) is not None:
                    win.lib.pause_warm()
            except Exception:
                logging.exception("退出这只：暂停预热失败")
            agent_mgr = getattr(win, 'agent_link_manager', None)
            if agent_mgr is not None:
                if defer_heavy_teardown:
                    # 摘下引用再关窗：closeEvent 也会调 shutdown()，不在 UI
                    # 线程重复 join（reaper 统一收口，shutdown 幂等）。
                    win.agent_link_manager = None
                    heavy_jobs.append(("关闭 Agent", agent_mgr.shutdown))
                else:
                    try:
                        agent_mgr.shutdown()
                    except Exception:
                        logging.exception("退出这只：关闭 Agent 失败")
        # 聊天窗自身经 done()/SessionController.close() 结算已完成输出并停止
        # 回调；禁止用旧内存快照整份保存，以免复活删除目标或覆盖新消息。
        # 批5.2 P1-5：关闭/隐藏本窗的聊天窗与设置窗并断开引用，防止孤儿顶层窗
        # 在 writer 关闭后经 store 提交、复活写盘 worker（常驻到进程结束）。
        self._close_instance_subwindows(instance)
        if win is not None:
            marker_remover = getattr(win, 'remove_runtime_marker', None)
            if callable(marker_remover):
                try:
                    marker_remover()
                except Exception:
                    logging.exception("退出这只：删除 runtime 标记失败")
        # 批5.2 P1-7：运行期关窗不许冻 GUI 10s——只关本窗 writer，timeout 降到 2s。
        # 批 G：defer 模式下这 2s 有界 join 也挪到 reaper 线程；子窗已通过
        # SessionController 收口，writer 关闭只负责 flush 已接受的追加。
        if defer_heavy_teardown:
            heavy_jobs.append(
                ("关闭会话写盘 worker",
                 lambda: self._close_instance_session_writer(instance)))
        else:
            self._close_instance_session_writer(instance)
        # 4.4a：本窗不再持有 slot 文件锁与碰撞 IPC 会话（退役层停用）。
        try:
            instance.broker_facade.shutdown()
        except Exception:
            logging.exception("退出这只：关闭 broker 失败")
        try:
            if win is not None:
                win.close()
        except Exception:
            logging.exception("退出这只：关闭窗口失败")
        if instance in self._instances:
            self._instances.remove(instance)
        self._refresh_tray_menu()
        if heavy_jobs:
            self._enqueue_heavy_teardown(instance, heavy_jobs)

    def _teardown_reaper_queue(self) -> "queue.Queue":
        """懒创建的进程级重资源回收队列（批 G）：单条 daemon 线程串行执行
        各窗退出时的 writer 关闭 / agent shutdown / 碰撞停止（都是有界但
        秒级的线程 join/wait），UI 线程因此不被阻塞。daemon：进程退出不强等
        （aboutToQuit 的进程级收口另有兜底），队列任务失败只记录不中断。"""
        q = getattr(self, "_teardown_queue", None)
        if q is None:
            q = queue.Queue()

            def reap() -> None:
                while True:
                    jobs = q.get()
                    for label, fn in jobs:
                        try:
                            fn()
                        except Exception:
                            logging.exception("退出子肥鱼：后台重回收失败 (%s)", label)

            threading.Thread(
                target=reap, daemon=True, name="pet-teardown-reaper").start()
            self._teardown_queue = q
        return q

    def _enqueue_heavy_teardown(self, instance: PetInstance, jobs: list) -> None:
        """把一窗的重回收任务排进 reaper（幂等：同一实例只排一次）。"""
        if getattr(instance, "_heavy_teardown_enqueued", False):
            return
        instance._heavy_teardown_enqueued = True
        self._teardown_reaper_queue().put(jobs)

    def _close_instance_subwindows(self, instance: PetInstance) -> None:
        """批5.2 P1-5：关闭本窗拥有的聊天窗/设置窗并断开引用。

        ChatWindow 自 4.4.0 起**关闭即销毁**（`pet/chat/lifecycle.py`）：done()
        先结算已完成回复并停止请求，再排队 deleteLater；`finished` 信号同时把实例上的缓存槽
        清空。这里仍显式关闭 + 清引用，是为了覆盖「程序内直接退出这只」这条
        不走用户关窗的路径（且 writer 关闭后残留顶层窗会复活写盘 worker）。

        设置页（``modern_settings_dialog``）正常情况下已经在收口**之前**由
        ``_settings_window_releasable`` 过完闸门并断开引用；这里再列一次是防御
        （那条闸门只覆盖用户显式退出入口，不覆盖程序内直接调用本方法的老路径）。
        """
        self._close_instance_chat_windows(instance)
        self._close_instance_dialogs(instance, ('chat_settings_dialog', 'modern_settings_dialog'))

    def _close_instance_chat_windows(self, instance: PetInstance, *, app_exit=False) -> None:
        self._close_instance_dialogs(
            instance, ('legacy_chat_window', 'modern_chat_window', 'quick_chat'),
            chat=True, app_exit=app_exit)
        instance.chat_window = None

    @staticmethod
    def _finish_chat_surface(dialog, *, app_exit=False) -> None:
        if app_exit:
            deliver = getattr(getattr(dialog, "service", None), "deliver_completed_for_exit", None)
            if callable(deliver):
                deliver()
            settle = getattr(dialog, "settle_reply_before_app_exit", None)
            if callable(settle):
                settle()
        finish = getattr(dialog, "done", None)
        if callable(finish):
            finish(0)
        else:
            dialog.close()

    def _close_instance_for_app_exit(self, instance: PetInstance) -> None:
        from .app_exit import run_step

        # Forced Qt exit must not enter the settings editor's modal close gate.
        settings = getattr(instance, "modern_settings_dialog", None)
        if settings is not None:
            instance.modern_settings_dialog = None
            run_step("隐藏设置窗", settings.hide)
        self._close_instance_dialogs(instance, ('chat_settings_dialog',))
        win = instance.win
        if win is not None:
            save = getattr(win, "save_position", None)
            if callable(save):
                run_step("保存窗口位置", save)
            if getattr(win, "agent_link_manager", None) is getattr(
                    getattr(self, "_shared", None), "agent_link", None):
                win.agent_link_manager = None  # shared.stop_all owns this manager
            close = getattr(win, "close", None)
            if callable(close):
                run_step("关闭桌宠窗口", close)
            else:
                lib = getattr(win, "lib", None)
                if lib is not None:
                    run_step("暂停预热", lib.pause_warm)
                    run_step("取消在飞帧序列供给", lib.cancel_frameseq_provision)
        broker = getattr(instance, "broker_facade", None)
        if broker is not None:
            run_step("关闭 broker facade", broker.shutdown)

    def _close_instance_dialogs(self, instance: PetInstance, attrs, *, chat=False, app_exit=False) -> None:
        seen = set()
        for attr in attrs:
            dialog = getattr(instance, attr, None)
            setattr(instance, attr, None)
            if dialog is None or id(dialog) in seen:
                continue
            seen.add(id(dialog))
            try:
                if chat:
                    self._finish_chat_surface(dialog, app_exit=app_exit)
                else:
                    dialog.close()
            except Exception:
                logging.exception("关闭子窗失败 (%s)", attr)
            try:
                # N-4：WA_DeleteOnClose 的对话框 close() 已调度销毁，再排
                # deleteLater 会对已删 C++ 对象抛 RuntimeError（噪音）。
                # 聊天窗的销毁由 lifecycle 接管（_release_scheduled）：它会等在飞
                # worker 退出再删，这里补一刀会赶在 worker 之前删掉宿主对象。
                if (not dialog.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
                        and not getattr(dialog, "_release_scheduled", False)):
                    QTimer.singleShot(0, dialog.deleteLater)
            except (AttributeError, RuntimeError):
                pass

    def _close_instance_session_writer(self, instance: PetInstance) -> None:
        """只关本窗（sessions-slot-N）的会话写盘 writer，不置永久屏障。

        R5/E2：多窗下绝不能 close_all_writers(permanent=True)——那会永久关掉
        其它窗的写盘 worker。此处只 flush + 关闭本窗根目录对应的 writer。
        """
        try:
            from ..chat import session_store as _session_store
            root = _session_store.SessionStore(
                instance.config.dir, instance.config.instance_id).root
            # P1-7：运行期关窗 writer 的 timeout 降到 2s（不许冻 GUI 10s）；
            # 退出路径的 close_all_writers 仍保持默认 10s 不变。
            if not _session_store.close_writer_for_root(root, timeout=2.0):
                logging.warning("退出这只：会话写盘 worker 未干净关闭 (%s)", root)
        except Exception:
            logging.exception("退出这只：关闭会话写盘 worker 失败")
