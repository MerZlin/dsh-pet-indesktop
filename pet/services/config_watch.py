from __future__ import annotations

import logging
import threading
from pathlib import Path

from . import assistant_panels


#: 外部配置重读失败（撞锁/内容损坏）后的重试上限：复用 300ms 去抖定时器，最多再试这么
#: 多次就停（不建轮询源、不刷屏）；期间运行态授权已按撤销处理，下一次外部变更照常触发。
_CONFIG_RELOAD_RETRY_LIMIT = 2


class ConfigWatchAssembly:
    def assemble_config_watch(self) -> None:
        self._config_watcher = None
        self._config_reload_timer = None
        self._last_config_signature = None
        # 外部重读连续失败次数（见 `_on_config_change_debounced` 的有界重试）。
        self._config_reload_attempts = 0

    def _apply_external_config_change(self) -> None:
        """把「配置已在别处落盘」同步到运行期（独立设置进程 / watcher 路径）。

        全局快捷键也在这里重注册：关掉进程隔离时设置页就在本进程里保存、**没有**
        watcher，改键要立刻生效就只能挂在这条共用入口上（watcher 路径同样走这里）。

        与进程内对话框 finished 的应用链同源（PetInstance._modern_settings_finished
        在真实壳上委托到这里）；多实例时扇出到每个 PetInstance 的窗口，而不是
        只看主窗——外部改配置的那个实例不一定是主窗。
        """
        self._apply_global_hotkeys()
        for inst in getattr(self, "_instances", []):
            win = getattr(inst, "win", None)
            if win is not None:
                win.refresh_pet_settings()
        overlay_shell = getattr(self, "_overlay_shell", None)
        if overlay_shell is not None:
            refresh = getattr(overlay_shell, "refresh_settings", None)
            if callable(refresh):
                refresh()  # overlay 拓扑的窗口能力重应用（4.1b）
            # 进程级共享子系统（联动读方 / 主动识屏）必须在这里补一次应用：
            # sprite 世界没有 PetWindow，上面的逐窗 refresh_pet_settings 链
            # （终点 sync_optional_services → manager.apply_config）一次都不会
            # 执行，而 OverlayShell.refresh_settings 不含 agent_link/proactive。
            # 不补的话外部改 agent_link.dsh 只落磁盘、读方照旧运行（overlay 下
            # 设置页/独立设置进程保存也不生效）。legacy 走窗链，这里不执行。
            self._sync_shared_optional_services()
        self._sync_dynamic_island()
        self._apply_balance_timer()
        # Phase 1/2：设置保存后按配置同步可选服务（todo 懒启停）与动画预热
        self._sync_todo_service()
        self._sync_scheduler_service()
        self._sync_chime_service()
        self._sync_festival_service()
        # 抽签的预合成也随配置收敛：音色/语速一变，缓存键就变了，必须重合。
        self._sync_divination_service()
        # 台词语音预缓存同样在这里收敛：设置页默认跑在独立进程
        # （settings_process_isolation），进程内对话框那条保存链根本不会执行——
        # 少了这一行，用户打开开关并保存后本次运行一个文件都不生成（issue #305）。
        # 开关判定在入口内部，关着时是 no-op；重复触发是单飞的，已补齐时立刻返回。
        self.precache_self_talk_voice("外部保存设置后")
        # 外部配置变更也可能改了 agent_link.dsh（右键菜单开关落盘后同样收敛到
        # 这里）→ 各窗 refresh_pet_settings 链里的 manager.apply_config 会按
        # 同一功能门启停 DshMonitor（桥目录唯一读方）；overlay 拓扑由上面的
        # _sync_shared_optional_services 走同一条 apply_config。
        # 联动被关掉 → 桌宠自拉起的 dsh web 立即收口：它唯一的消费者就是这条
        # 联动管线，关掉后留着只是常驻内存。顺序放在跟踪器停表之后（先停探测再
        # 停服务，免得跟踪器在服务消失的那一刻又报一轮 offline）；只动自拉起
        # 登记表里的 pid，用户手动起的实例不受影响。
        # 进程反查（PowerShell ~10s 超时）与 taskkill（~15s 超时）是秒级阻塞：
        # 本方法跑在配置去抖回调（GUI 线程）上，收口与后续设置同步没有依赖，
        # 放 daemon 线程做，不许卡死所有桌宠共用的 GUI 线程（审查缺口 G2）。
        if not self._dsh_tracker_wanted():
            threading.Thread(target=self._stop_harness_if_still_unwanted,
                             daemon=True, name="pet-harness-stop").start()
        for inst in getattr(self, "_instances", []):
            prewarm = getattr(inst, "_sync_animation_prewarm", None)
            if callable(prewarm):
                prewarm()
        for inst in getattr(self, "_instances", []):
            refresh = getattr(inst, "_refresh_chat_windows", None)
            if callable(refresh):
                refresh()
        self._apply_dock_icon_visible(bool(self.config.get("show_dock_icon", True)))
        # 配置发布之后，已存在的助手面板只刷状态（复审 P1-2；细节见该函数）。
        # 构建门控在 `services.assistant_panels`：no-chat 产物不带助手包（别在这里 import）。
        assistant_panels.notify_open_panels(getattr(self, "_instances", ()))

    def _sync_shared_optional_services(self) -> None:
        """按配置重应用进程级共享子系统（联动读方 / 主动识屏）。

        内容与 legacy 窗内 ``sync_optional_services``（window_optional_services.py
        :353）逐条对齐——同一份共享实例、同一套门判定，只是调用点从窗挪到应用级：
        overlay 拓扑下 ``instances[].win`` 恒为 None，那条链没有执行者。

        只在 overlay 分支调用一次；legacy 由窗链负责，绝不重复（apply_config
        本身幂等，重复调用不会重启监视器，但共享管理器按「窗口/壳」扇出，
        这里仍以"一次"为准）。
        """
        shared = getattr(self, "_shared", None)
        if shared is None:
            return
        # 主动识屏/Agent 联动模块停用：共享容器里没有对应对象（构造前挡），跳过。
        if shared.proactive is not None:
            shared.proactive.apply_config()
        if shared.agent_link is not None:
            shared.agent_link.apply_config()

    def _install_config_watcher(self) -> None:
        """盯 config.json 所在目录 + 文件，把外部写盘合并进运行期（幂等）。

        盯目录而不是只盯文件：config.save() 用 os.replace 落盘会换 inode，
        QFileSystemWatcher 对消失的路径会停止监视，只盯文件必丢后续事件。
        目录信号不带文件名，故 basename 过滤交给 fileChanged（带路径），
        目录信号负责换 inode 后重新 addPath、以及 settings.lock 出现/消失。
        300ms 去抖：一次保存可能伴随目录多次变动。进程内保存同样触发——
        去抖窗口内合并即可；finished 路径不改成走 watcher，保持原时序语义。
        """
        if getattr(self, "_config_watcher", None) is not None:
            return
        if not bool(self.config.get("settings_process_isolation", True)):
            return
        from PySide6.QtCore import QFileSystemWatcher, QTimer

        try:
            self.config.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            logging.warning("配置目录不可创建，跳过 config 变更监视：%s", self.config.dir)
            return
        watcher = QFileSystemWatcher()
        watcher.directoryChanged.connect(self._on_config_dir_changed)
        watcher.fileChanged.connect(self._on_config_file_changed)
        if not watcher.addPath(str(self.config.dir)):
            logging.warning("无法监视配置目录：%s", self.config.dir)
            return
        self._config_watcher = watcher
        self._last_config_signature = self._config_signature()
        self._config_reload_timer = QTimer()
        self._config_reload_timer.setSingleShot(True)
        self._config_reload_timer.setInterval(300)
        self._config_reload_timer.timeout.connect(self._on_config_change_debounced)
        self._install_settings_poll_timer()
        self._watch_config_file()

    def _watch_config_file(self) -> None:
        """确保 config.json 在监视列表里（os.replace 换 inode 后被 Qt 自动移除）。"""
        watcher = getattr(self, "_config_watcher", None)
        if watcher is None:
            return
        try:
            path = str(self.config.path)
            if self.config.path.exists() and path not in watcher.files():
                watcher.addPath(path)
        except OSError:
            pass

    def _config_signature(self):
        """(st_ino, mtime_ns, size) 签名：判断 config 是否真的变了（目录信号不带文件名）。

        ``st_ino`` 让原子 ``os.replace`` 落盘换到的新 inode 与上一份区分开——同字节
        数、同时间戳刻度（FAT/exFAT 2s）的改动不再被判重。**非绝对保证**：原位改写、
        inode 号复用、或取不到 inode（部分网络/FUSE 挂载返回 0）时退化为
        ``(mtime_ns, size)``（与改造前同口径，不会更严），故去重门只许偏保守
        （宁可多应用一次，见 ``_on_config_change_debounced``）。
        """
        try:
            stat = self.config.path.stat()
        except OSError:
            return None
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _arm_config_reload(self) -> None:
        """重启去抖窗口：窗口内的多次变动合并成一次 reload+应用。"""
        timer = getattr(self, "_config_reload_timer", None)
        if timer is not None:
            timer.start()

    def _on_config_file_changed(self, path: str) -> None:
        if Path(path).name != self.config.path.name:
            return  # 只认本配置文件的 basename（同目录还有 settings.lock 等）
        self._watch_config_file()
        # 盘上内容没变就不重启去抖窗口：同一次 os.replace 的重复通知可能迟到于
        # 首轮应用之后（mac 实测一次保存两次应用链），无门就会再应用一次。
        # 签名口径与目录侧（_on_config_dir_changed）同源；新内容照常进窗口。
        if self._config_signature() != getattr(self, "_last_config_signature", None):
            self._config_reload_attempts = 0   # 新的外部变更 = 新的重试预算
            self._arm_config_reload()

    def _on_config_dir_changed(self, path: str) -> None:
        self._watch_config_file()
        self._refresh_legacy_profile_if_changed()
        # 4.4a：D12 指令通道的目录侧消费（原子 os.replace 会在目录里产生事件）。
        self._consume_settings_command()
        if self._config_signature() != getattr(self, "_last_config_signature", None):
            self._config_reload_attempts = 0
            self._arm_config_reload()
        self._sync_settings_lock_state()

    def _on_config_change_debounced(self) -> None:
        # 先采样再 reload，最后记**采样值**：应用期间外部落盘的第二次保存不能
        # 被算成"已应用"（那会让它随后的通知全被去重门吞掉）。采样只会偏旧 →
        # 失效方向只可能是多应用一次，不可能是漏。
        sampled = self._config_signature()
        ok = self.config.reload()
        try:
            self._apply_external_config_change()
        except Exception:
            logging.exception("应用外部配置变更失败")
        if ok is False:
            # **读不出来 ≠ 已经应用**（复审三审 P0-1）：签名停在旧值，下一次通知照旧
            # 触发应用；再补一次**有界**重试（复用同一个去抖定时器，不新增轮询源，
            # 也不在失败时刷屏）。运行态授权在这一刻已经被 `Config` 撤成逐条确认。
            attempts = int(getattr(self, "_config_reload_attempts", 0)) + 1
            self._config_reload_attempts = attempts
            if attempts <= _CONFIG_RELOAD_RETRY_LIMIT:
                logging.warning("外部配置重读没拿到可信快照，第 %d 次重试: %s",
                                attempts, self.config.path)
                self._arm_config_reload()
            else:
                logging.warning("外部配置重读连续 %d 次没拿到可信快照，停止重试；"
                                "运行态授权已按撤销处理，等下一次外部变更: %s",
                                attempts, self.config.path)
            return
        self._config_reload_attempts = 0
        self._last_config_signature = sampled

    def _teardown_config_watcher(self) -> None:
        """释放 watcher 与两个定时器（退出/测试收口共用）。"""
        watcher = getattr(self, "_config_watcher", None)
        if watcher is not None:
            for signal, slot in (
                (watcher.directoryChanged, self._on_config_dir_changed),
                (watcher.fileChanged, self._on_config_file_changed),
            ):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            self._config_watcher = None
        self._stop_watch_timer(getattr(self, "_config_reload_timer", None))
        self._stop_settings_poll_timer()

    @staticmethod
    def _stop_watch_timer(timer) -> None:
        if timer is not None:
            try:
                timer.stop()
            except RuntimeError:
                pass
