from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from PySide6.QtCore import QTimer

from .. import catalog
from .. import feature_activation as feature_activation_mod


def _instance_config_identity(instance) -> str:
    """实例的配置身份（"" = 主身份，``slot-N`` = 子宠；slot_manager 同口径）。

    独立设置进程按这个身份选 ``config.json`` / ``config-slot-N.json``，进程内多窗
    下也是"这个设置页属于哪只宠"的判据（``_launch_settings_process`` 与设置页占用
    提示共用一处实现）。
    """
    return str(getattr(getattr(instance, "config", None), "instance_id", "") or "")


class SettingsProcessAssembly:
    def assemble_settings_process(self) -> None:
        # 独立设置进程存活标记；轮询表由配置 watcher 安装时一并装配。
        self._settings_child_active = False
        self._settings_launch_at = 0.0
        # 本进程最近一次拉起的设置页归属实例身份（"" = 主身份 / "slot-N"）：
        # 设置页已开着时据此说清"是哪只宠的设置"，None = 归属未知（外部拉起）。
        self._settings_owner_instance_id = None
        self._settings_watch_timer = None

    def _install_settings_poll_timer(self) -> None:
        self._settings_watch_timer = QTimer()
        self._settings_watch_timer.setInterval(3000)
        self._settings_watch_timer.timeout.connect(self._poll_settings_process)

    def _stop_settings_poll_timer(self) -> None:
        self._stop_watch_timer(getattr(self, "_settings_watch_timer", None))

    def _sync_settings_lock_state(self) -> None:
        # 锁出现 = 启动窗口结束；锁消失 = 设置进程退出，解除气泡抑制。
        lock_path = self.config.dir / "settings.lock"
        if lock_path.exists():
            self._settings_launch_at = 0.0
        elif (bool(getattr(self, "_settings_child_active", False))
                and not self._settings_launch_pending()):
            self._mark_settings_child(False)

    def open_settings_process(self, instance=None, page: str | None = None) -> bool:
        """拉起独立设置进程；True = 已交给独立进程（不得再开进程内对话框）。

        False = 开关关闭或 startDetached 失败，由调用方回退进程内设置页。
        """
        if not bool(self.config.get("settings_process_isolation", True)):
            return False
        self._install_config_watcher()
        if self._settings_process_running():
            # 单实例：已有设置进程在跑（可能不是本主进程拉起的）→ 不再拉起，
            # 但仍按"设置开着"抑制气泡并盯住它的锁文件。
            logging.info("独立设置进程已在运行，不重复拉起")
            self._mark_settings_child(True)
            if not self._settings_launch_pending():
                # 拉起窗口之外 = 用户再次点了「桌宠设置」（可能是另一只宠的）：
                # 静默 return True 会让这次点击表现为"什么都没发生"。
                self._notify_settings_already_open(instance)
            return True
        if self._settings_launch_pending():
            # 刚拉起、子进程还没来得及建锁：连点场景视为已在启动，避免双开。
            self._mark_settings_child(True)
            return True
        if not self._launch_settings_process(instance, page=page):
            return False
        self._settings_launch_at = time.monotonic()
        self._settings_owner_instance_id = _instance_config_identity(instance)
        self._mark_settings_child(True)
        return True

    def _notify_settings_already_open(self, instance) -> None:
        """设置页已开着时的可见反馈（此前是静默 no-op，右击另一只宠像没反应）。

        独立设置进程是**单实例**：进程内多窗共用同一份 Config，所有宠的设置页
        走的都是那一个设置进程，无法再开第二扇窗，也无法从主进程把它前置——
        能做的只有说清现状。文案按归属分三种：同一只（"已经打开"）、另一只
        （"先关闭"）、归属未知（外部拉起的设置进程）。

        走 self-drawn 右下角通知而不是桌宠气泡：设置页开着时气泡本来就被抑制
        （_update_bubble_suppression_for_settings），冒泡必被丢弃；通知沿用
        「系统通知」总开关（与待办提醒的 notify 分支同口径）。
        """
        if not bool(self.config.get("system_notifications_enabled", True)):
            return
        owner = getattr(self, "_settings_owner_instance_id", None)
        requested = _instance_config_identity(instance)
        if owner is not None and owner == requested:
            message = "桌宠设置已经打开（独立设置窗口不会重复打开）：请切换到已打开的窗口。"
        elif owner is not None:
            message = "已有一只桌宠的设置窗口开着：请先关闭它，再打开这只的设置。"
        else:
            message = "桌宠设置已经打开：请先关闭已打开的设置窗口再试。"
        logging.info("设置页已在运行，提示用户：%s", message)
        notify = getattr(self, "system_notify", None)
        if callable(notify):
            try:
                notify("桌宠设置", message)
            except Exception:
                logging.exception("设置页占用提示失败")

    def _settings_process_running(self) -> bool:
        """settings.lock 是否被活着的设置进程持有。

        QLockFile 会把「pid 已死」的残留锁判为陈旧并接管，因此设置进程崩溃
        残留的锁文件不会永久堵住设置入口。
        """
        from PySide6.QtCore import QLockFile

        lock_path = self.config.dir / "settings.lock"
        lock = QLockFile(str(lock_path))
        lock.setStaleLockTime(30000)
        try:
            if lock.tryLock(0):
                lock.unlock()
                return False
        except Exception:
            logging.exception("探测设置进程锁失败")
            return True  # 探测异常按"已在运行"保守处理，宁可不开第二份
        if not lock_path.exists():
            # 拿不到锁但锁文件并不存在 = 目录不可写之类的环境错误，不是"已有设置
            # 进程"；否则用户会彻底打不开设置页。
            logging.warning("设置进程锁探测失败且锁文件不存在：%s", lock_path)
            return False
        return True

    def _settings_launch_pending(self) -> bool:
        """刚拉起独立设置进程的启动窗口（子进程建锁前的连点保护）。"""
        started = float(getattr(self, "_settings_launch_at", 0.0) or 0.0)
        return bool(started) and (time.monotonic() - started) <= 5.0

    @staticmethod
    def _spawn_settings_process(program, arguments, working_dir, environment) -> bool:
        """startDetached 独立设置进程，带着**只给子进程**的那份环境。

        单独一层是为了让"注入的环境到底有没有交给子进程"能被点到（Qt 的实例方法
        在测试侧替换不掉，真起一个设置窗又不合适），实现本身是 Qt 的标准 detach
        路径：实例 ``QProcess`` + ``startDetached()``，与静态重载同语义（子进程与
        父进程生命周期解耦；父进程的环境一个字节都不改）。
        """
        from PySide6.QtCore import QProcess

        process = QProcess()
        process.setProgram(program)
        process.setArguments(list(arguments))
        process.setWorkingDirectory(working_dir)
        process.setProcessEnvironment(environment)
        return bool(process.startDetached())

    def _launch_settings_process(self, instance=None, *, page: str | None = None) -> bool:
        """startDetached 独立设置进程；冻结包与源码运行分流。

        源码运行要走 `-m pet`（工作目录取仓库根），冻结包直接复用 exe 的参数
        分流入口（--settings）——与 --uninstall-cleanup 同一范式。

        子进程还带着一条 ``DSH_PET_PARENT_TOPOLOGY``：**本进程运行中的拓扑**
        （``overlay`` / ``legacy``）。设置页要按拓扑分流（子宠页的非 per-slot 键该
        写主配置还是 slot 文件），而它自己只能看到磁盘——磁盘上的捕获开关是**重启级**
        输入，用户勾了没重启时那个值描述的是"下一次启动"，不是那个正在跑的主进程。
        传运行中拓扑 = 让"保存成功、实际无效"重新变回"保存即生效"（见
        ``overlay_settings_command`` 的 ``ENV_PARENT_TOPOLOGY``）。
        """
        from PySide6.QtCore import QProcessEnvironment

        from .. import overlay_settings_command as settings_command_mod

        if getattr(sys, "frozen", False):
            program = sys.executable
            arguments = ["--settings"]
            workdir = str(Path(sys.executable).parent)
        else:
            program = sys.executable
            arguments = ["-m", "pet", "--settings"]
            workdir = str(Path(__file__).resolve().parents[2])
        if not program:
            logging.warning("sys.executable 为空，无法拉起独立设置进程")
            return False
        instance_id = _instance_config_identity(instance)
        if page:
            arguments += ["--settings-page", str(page)]
        if instance_id:
            arguments += ["--instance", instance_id]
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("DSH_PET_INSTANCE", "")
        environment.insert(settings_command_mod.ENV_PARENT_TOPOLOGY,
                           settings_command_mod.runtime_topology_env_value())
        # 本次冻结的功能快照透传给设置进程：盘上未判定时以它为准——新装用户
        # 在首次自然保存前打开设置不会拿到全激活基线（盲审存疑 B）。
        feature_snapshot = feature_activation_mod.snapshot_env_value()
        if feature_snapshot is not None:
            environment.insert(feature_activation_mod.ENV_FEATURE_SNAPSHOT,
                               feature_snapshot)
        try:
            started = self._spawn_settings_process(program, arguments, workdir,
                                                  environment)
        except Exception:
            logging.exception("拉起独立设置进程异常")
            return False
        if not started:
            logging.warning("startDetached 未启动独立设置进程，回退进程内设置页")
        return bool(started)

    def _mark_settings_child(self, active: bool) -> None:
        """记录独立设置进程存活态，并同步各窗气泡抑制与存活轮询。"""
        self._settings_child_active = bool(active)
        timer = getattr(self, "_settings_watch_timer", None)
        if timer is not None:
            if active:
                if not timer.isActive():
                    timer.start()
            else:
                self._settings_launch_at = 0.0
                # 设置页已关闭：归属身份作废（下次占用提示按"外部拉起"口径说）
                self._settings_owner_instance_id = None
                timer.stop()
        for inst in getattr(self, "_instances", []):
            update = getattr(inst, "_update_bubble_suppression_for_settings", None)
            if not callable(update):
                continue
            try:
                update()
            except Exception:
                logging.exception("同步设置期气泡抑制状态失败")

    def _poll_settings_process(self) -> None:
        """设置进程存活轮询：崩溃/漏事件时兜底解除气泡抑制；顺带消费指令。"""
        # 4.4a：D12 指令消费的轮询兜底（目录 watcher 漏事件/网络盘等场景）。
        self._consume_settings_command()
        self._refresh_legacy_profile_if_changed()
        if not bool(getattr(self, "_settings_child_active", False)):
            return
        if self._settings_process_running():
            # 子进程已建锁 = 启动窗口结束：此后锁一消失就可立即解除抑制。
            self._settings_launch_at = 0.0
            return
        if self._settings_launch_pending():
            return
        self._mark_settings_child(False)

    def _consume_settings_command(self) -> None:
        """消费独立设置进程写下的指令（D12；4.4a 起 legacy 拓扑也走这条通道）。

        退役前 legacy 的「一键退出子肥鱼」由设置进程直接 ``child_pet_cleanup``
        （runtime 标记 + taskkill）杀子进程；多进程多宠退役层停用后不存在跨进程
        子宠，统一改「写指令文件 → 主进程消费」。target 为空 = 退出全部子肥鱼；
        否则只退那个 slot 身份（身份已不在登记表 = 空操作，只留日志）。

        **overlay 拓扑下让路**：壳（``OverlayShell._consume_settings_command``）
        独占这条通道。两份消费者盯同一个配置目录、都走 ``consume_command``
        （消费即删），谁先跑谁把指令摘走——而本类的 ``clear_spawned_pets`` /
        slot 身份在 overlay 下都没有目标（子宠是 sprite，不在 ``_instances``
        里），抢到就是静默丢一次用户点击。
        """
        if getattr(self, "_overlay_shell", None) is not None:
            return
        config_dir = getattr(self.config, "dir", None)
        if config_dir is None:
            return
        from .. import overlay_settings_command

        command = overlay_settings_command.consume_command(config_dir)
        if command is None:
            return
        if command.get("command") == overlay_settings_command.CMD_PROFILE_RESET:
            if command.get("target") == 0:
                self._apply_legacy_profile(0)
            return
        if command.get("command") == overlay_settings_command.CMD_APPLY_SETTINGS_RESET:
            target = command.get("target")
            if target is None:
                logging.info("收到设置进程指令 → 按默认值对齐主桌宠运行态")
                self.apply_settings_reset(self.instance)
                return
            for inst in list(self._instances):
                slot = overlay_settings_command.slot_from_instance_id(
                    str(getattr(inst.config, "instance_id", "") or ""))
                if slot == int(target):
                    logging.info("收到设置进程指令 → 按默认值对齐 slot-%s 运行态", target)
                    self.apply_settings_reset(inst)
                    return
            logging.info("收到设置进程指令 → slot-%s 已不在活跃清单，跳过", target)
            return
        if command.get("command") != overlay_settings_command.CMD_EXIT_SPAWNED_PETS:
            return  # consume 已按白名单过滤，这里只是防御
        target = command.get("target")
        if target is None:
            logging.info("收到设置进程指令 → 退出全部子肥鱼")
            self.clear_spawned_pets()
            return
        for inst in list(self._instances):
            if inst is self.instance:
                continue
            slot = overlay_settings_command.slot_from_instance_id(
                str(getattr(inst.config, "instance_id", "") or ""))
            if slot == int(target):
                logging.info("收到设置进程指令 → 退出子肥鱼 slot-%s", target)
                self._on_window_exit_requested(inst, defer_heavy_teardown=True)
                return
        logging.info("收到设置进程指令 → slot-%s 已不在活跃清单，跳过", target)

    def _refresh_legacy_profile_if_changed(self):
        if getattr(self, "_overlay_shell", None) is not None:
            return
        signatures = []
        for name in ("config-slot-0.json", "overlay-slot-generations.json"):
            try:
                stat = (self.config.dir / name).stat()
                signatures.append((stat.st_mtime_ns, stat.st_size))
            except OSError:
                signatures.append(None)
        signature = tuple(signatures)
        previous = getattr(self, "_legacy_profile_signature", signature)
        self._legacy_profile_signature = signature
        if signature != previous and not self._apply_legacy_profile(0):
            self._legacy_profile_signature = previous

    def _apply_legacy_profile(self, slot=0) -> bool:
        if slot != 0:
            return True
        from .. import window_placement, pet_profiles

        snapshot = pet_profiles.read_slot_snapshot(self.config.dir, 0)
        if snapshot.status != "ok" or pet_profiles._slot_reset_pending(self.config.dir, 0):
            return False
        inst = self.instance
        win = inst.win
        center = None
        if win is not None:
            center = window_placement.virtual_pos(win) + win.stable_body_local_rect().center()
        inst.config.reload()
        character = str(inst.config.get("character", catalog.DEFAULT_CHARACTER))
        if win is not None:
            if character != (win.profile_character or character):
                try:
                    lib = inst._create_library(character)
                    old = win
                    old.agent_link_manager = None
                    old.proactive_watcher = None
                    old.close()
                    inst._build_window(character, lib=lib)
                    win = inst.win
                except Exception:
                    logging.exception("slot0 档案角色资源应用失败")
                    return False
            else:
                win.refresh_pet_settings()
            if center is not None:
                new_center = window_placement.virtual_pos(win) + win.stable_body_local_rect().center()
                win.move(win.pos() + center - new_center)
            win.set_profile_identity(character, inst.config.profile_generation())
        inst.sync_chat_character(character)
        return True

    def apply_settings_reset(self, instance=None) -> None:
        """刷新全局reset结果；宠物档案、位置与active不属于此动作。"""
        self.config.reload()
        self._apply_external_config_change()
