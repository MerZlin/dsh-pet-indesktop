# -*- coding: utf-8 -*-
"""
应用入口 —— QApplication + 桌宠窗口 + 系统托盘。

支持运行时切换角色：
- 右键桌宠 →「切换角色」
- 托盘菜单 →「切换角色」
切换后会热加载对应形象的 webm，并保留位置/朝向等配置。

批5.1（纯重构）把原 PetApp 按「进程级 / 每窗」拆成两块，行为逐位不变；
批5.2 spike 扩成多窗集合（AppShell 持有 ``_instances`` 列表，``self.instance``
指主窗 = 列表头，兼容既有调用面）：
- ``AppShell``：进程级服务（托盘、灵动岛、dock 菜单、更新、余额、系统通知、
  broker、aboutToQuit 收口），持有 ``PetInstance`` 集合。
- ``PetInstance``：每窗容器（config/lib/win/聊天窗/设置窗/气泡），持 backref
  到 ``AppShell``，窗口级操作都从这里路由，``self.win`` 主窗单窗假设据此收敛。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import weakref
from logging.handlers import RotatingFileHandler
from pathlib import Path

import shiboken6
from PySide6.QtCore import QPoint, QRect, QTimer, Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon, QWidget

from .platform_mac import _mac_set_dock_icon_visible

from . import autostart as autostart_mod
from . import catalog
from . import click_sound
from . import feature_activation as feature_activation_mod
from .gil_switch import apply_gil_switch_interval
from . import no_console  # noqa: F401 —— 导入即生效：本进程拉起的子进程一律不弹控制台窗口
from . import overlay_instance_gate as overlay_gate_mod
from . import pack_runtime
from . import platform_facts
from . import slot_manager as slot_manager_mod
from . import updater
from . import webm_clip as webm_clip_mod
from .config import APP_DIR_NAME, Config, _default_base
from .desktop_notify import DesktopNotification, position_stack
from .library import MovieLibrary
from .window import PetWindow
from .fun_image_popup import restore_ojingjing_windows
from .runtime_cleanup import cleanup_stale_runtime_dirs
from .session_watcher import install_session_watcher
from .decode_fanout import DecodeFanoutHub
from .services import app_exit, look_session_sync
from .services.background_result import BackgroundResult
from .services.balance import BalanceAssembly
from .services.config_watch import ConfigWatchAssembly
from .services.divination import DivinationAssembly
from .services.dream import DreamAssembly
from .services.festival import FestivalAssembly
from .services.hotkeys import HotkeyAssembly
from .services.island import IslandAssembly
from .services.scheduler import SchedulerAssembly
from .services.settings_process import SettingsProcessAssembly
from .services.spawn import SpawnAssembly
from .services.todo import TodoAssembly
from .services.voice import VoiceAssembly
from .tray import TrayAssembly


# 存活 AppShell 注册表（测试收口用，与 agent_link._LIVE_AGENT_LINK_MANAGERS
# 同一纪律）。多窗共享子系统与待办服务
# 持有无主 QTimer（`QTimer()` + timeout.connect），其连接从 Qt C++ 侧强引用
# 住整个 shell 对象图，Python 的 gc.collect() 回收不掉；解释器退出时的 GC
# 才最终化这些 Qt 对象 → 原生访问违规（Windows 0xC0000005，崩溃点落在
# "Garbage-collecting / <no Python frame>"）。WeakSet 只弱引用 shell 本身，
# 测试收口时逐对象停表并释放反向引用。
_LIVE_SHELLS: "weakref.WeakSet" = weakref.WeakSet()


class _OverlayChatHost:
    """完整聊天窗的 pet 形宿主：overlay 拓扑没有 PetWindow，用壳拼出它真正读到的面。

    只做转发，不新增机制（``overlay_shell`` 的 ``visible_content_rect`` /
    ``icon_pixmap`` 已是 PetWindow 同契约的 sprite 等价物）：

    - 定位 ``visible_content_rect``（``position_near_pet`` 的正路）；
    - ``frameGeometry`` 兜底（身体框为空时才被读，拿合成窗几何顶替，避免
      AttributeError）；
    - 头像 ``icon_pixmap``（聊天窗标题栏取角色图）；
    - ``add/remove_position_listener``（``chat_follow_pet`` 勾选时聊天窗跟随桌宠，
      转发到合成窗的 sprite 位置监听）。
    """

    __slots__ = ("_shell",)

    def __init__(self, shell) -> None:
        self._shell = shell

    def visible_content_rect(self) -> QRect:
        fn = getattr(self._shell, "visible_content_rect", None)
        return fn() if callable(fn) else QRect()

    def frameGeometry(self) -> QRect:  # noqa: N802 (Qt 命名)
        overlay = getattr(self._shell, "overlay", None)
        return overlay.geometry() if overlay is not None else QRect()

    def icon_pixmap(self, size: int = 64):
        fn = getattr(self._shell, "icon_pixmap", None)
        return fn(size) if callable(fn) else None

    def add_position_listener(self, listener) -> None:
        overlay = getattr(self._shell, "overlay", None)
        sprite = getattr(self._shell, "sprite", None)
        if overlay is not None and sprite is not None and callable(listener):
            overlay.add_position_listener(sprite, listener)

    def remove_position_listener(self, listener) -> None:
        overlay = getattr(self._shell, "overlay", None)
        sprite = getattr(self._shell, "sprite", None)
        if overlay is not None and sprite is not None:
            overlay.remove_position_listener(sprite, listener)


class _EmptyPetHost:
    def __init__(self, shell):
        self.cfg = shell.config
        self.scale = 1.0
        self._speech_bubble = None
        self._bubble_suppressed = False
        self._alert_current = None
        self._sticky_bubble_active = False
        self._physics_mode = None
        self._dragging = False

    def isVisible(self):  # noqa: N802
        return False

    def visible_content_rect(self):
        return QRect()

    def show_bubble(self, *args, **kwargs):
        return False

    def show_alert(self, *args, **kwargs):
        return False

    def resolve_alert(self, *args, **kwargs):
        return None

    def hold_bubble(self, *args):
        return None

    def set_bubble_suppressed(self, suppressed):
        self._bubble_suppressed = bool(suppressed)


class _UpdateBridge(BackgroundResult):
    def __init__(self, parent, owner=None):
        super().__init__()
        self.parent = parent
        self.owner = owner
        self.done.connect(self._show)

    def _show(self, ok: bool, payload) -> None:
        # 异步回调可能晚于窗口销毁，先探活再触碰 Qt 对象
        alive = self.parent is not None and shiboken6.isValid(self.parent)
        if not ok:
            if alive:
                self.parent.show_bubble(f"检查更新失败：{payload}", duration_ms=7000)
            return
        release = payload
        tag = str(release.get("version", ""))
        if not updater.is_newer(tag):
            if alive:
                self.parent.show_bubble(f"已经是最新版本（{updater.APP_VERSION}）啦")
            return
        if alive:
            self.parent.show_bubble(
                f"发现新版本 v{tag}（当前 {updater.APP_VERSION}）。"
                "正在打开“更新”页，可直接下载并安装。",
                duration_ms=9000,
            )
            owner = self.owner
            instance = getattr(owner, "instance", None) if owner is not None else None
            open_settings = getattr(instance, "open_modern_settings", None)
            if callable(open_settings):
                QTimer.singleShot(0, lambda: open_settings(initial_page="更新"))


# 批5.2 §③.7：多窗日志用 [slot-N] 前缀区分。单进程多窗共享一份日志文件，
# 故用线程本地记录「当前执行的窗」由日志 Filter 加前缀；flag 关（单进程单窗）
# 时前缀为 None，日志格式与现状逐位一致。
_pet_log_slot = threading.local()


class _SlotLogFilter(logging.Filter):
    """按线程本地槽位给日志记录加 [slot-N] 前缀（flag 开/多窗时）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        slot = getattr(_pet_log_slot, "slot", None)
        if slot:
            record.msg = f"[{slot}] {record.msg}"
        return True


def _setup_logging(config: Config) -> None:
    config.dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        str(config.dir / f'pet-{os.getpid()}.log'),  # 多开实例日志按 PID 隔离，避免互相覆盖
        maxBytes=1_000_000, backupCount=2, encoding='utf-8',
    )  # 滚动日志：1MB×2，不再无限增长
    handler.addFilter(_SlotLogFilter())
    logging.basicConfig(
        handlers=[handler],
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        encoding='utf-8',
    )
    _cleanup_old_pet_logs(config.dir)


def _cleanup_old_pet_logs(log_dir, *, max_age_days: float = 7.0) -> int:
    """启动时清理过期的 pet-<pid>.log（含滚动备份 .log.1/.2）。

    每实例每次启动都产生新文件，不清理会无界累积（审查 GLM-M2）。
    只删本变体命名空间下超龄文件；失败静默（清理不影响启动）。
    """
    removed = 0
    try:
        cutoff = time.time() - max_age_days * 86400
        for path in Path(log_dir).glob('pet-*.log*'):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def _show_startup_error(title: str, message: str) -> None:
    QMessageBox.critical(None, title, message)


def _cleanup_stale_runtime_dirs() -> None:
    """清理 PyInstaller onefile 遗留的 ``_MEI*`` 临时目录。

    只扫描系统临时目录中超过 24 小时的目录，并始终跳过当前进程的
    ``sys._MEIPASS``。删除失败只记录日志，不接管 ACL，也不影响启动。
    """
    if not getattr(sys, "frozen", False):
        return
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return

    current = Path(meipass).resolve(strict=False)
    result = cleanup_stale_runtime_dirs(current_dir=current)
    for directory in result.removed:
        logging.info("已清理遗留 PyInstaller 缓存目录: %s", directory)
    for directory, error in result.failed.items():
        logging.warning("清理 PyInstaller 缓存目录失败: %s (%s)", directory, error)


def _cleanup_requested_pack_deletions() -> list[str]:
    """主程序启动：落实上次安排的"下次启动删除"（返回删掉的 ``<id>/<版本>``）。

    必须在**任何素材库/角色枚举之前**跑（接线在 :func:`main` 里，紧跟日志就绪、
    早于 ``AppShell`` 构造）：主进程里第一处读角色包的是
    ``MovieLibrary.__init__``（``catalog.character_pack_pending_dirs`` →
    ``recover_installs`` → ``resolve_character_video_dir`` →
    ``load_character_manifest``），等它读过一个马上要被删掉的目录再删，就会出现
    "本次启动用了一套已经不存在的素材"。失败只记日志、保留标记（下次再试），
    绝不让清理挡住起库。
    """
    try:
        removed = pack_runtime.cleanup_requested()
    except Exception:      # noqa: BLE001 - 清理失败绝不能挡住起库
        logging.getLogger(__name__).warning("清理已安排删除的角色包失败", exc_info=True)
        return []
    if removed:
        logging.info("已删除 %d 个安排删除的角色包: %s", len(removed), ", ".join(removed))
    return removed


def _read_spawn_offset_env() -> int:
    """P0-1：读取 spawn 子进程路径写入的 DSH_PET_SPAWN_OFFSET_INDEX，显式传给
    主窗 PetInstance.spawn_offset（进程 spawn 路径依赖它错开落位）。

    该 env 是历史多进程 spawn 的落点错峰通道，4.4b 后不再有进程 spawn，但
    **兼容解析保留**（T5）：存量快捷方式/外壳脚本仍可能带它，读到就照旧接到
    主窗的 spawn_offset 构造参数。
    """
    try:
        return max(0, int(os.environ.get('DSH_PET_SPAWN_OFFSET_INDEX', '0') or '0'))
    except (TypeError, ValueError):
        return 0


# 播放器路径预热的错峰延迟：排在动画预热之后，避开多开启动期的 IO 洪峰。
_MUSIC_PLAYER_WARM_DELAY_MS = 2500

def _warm_music_player_paths() -> None:
    """后台线程暖音乐播放器路径缓存（幂等，可重复调用）。

    右键菜单「打开某播放器给主人放歌」的 builder 在 GUI 线程只读缓存（冷缓存
    时乐观启用）：真正的目录浅扫在这里的 daemon 线程里做，否则冷缓存下首次开
    菜单要在 MainThread 上扫 6s+。

    **启动只预热下面这两键**（``netease`` / ``qqmusic``）：注册表后补的酷狗、
    汽水不在启动预热点里，它们的缓存由首次构建音乐子菜单时的幂等预热（或设置页
    「自动检测」）补齐——菜单条目不因此置灰（冷缓存一样乐观启用），只是那一次
    扫描发生在打开菜单之后。四条串行浅扫在本机要二十多秒，压在启动路径上会拖慢
    首屏。这条口径由 ``tests/test_music_player_cache.py`` 的
    ``test_ui_ready_prewarm_schedules_music_player_cache_warm`` 钉住。
    """
    from .music import players as music_players

    for player_key in ("netease", "qqmusic"):
        music_players.warm_cache_async(player_key)


def _schedule_music_player_warm() -> None:
    """UI 就绪后统一预热点的一环：延迟几秒再后台暖播放器路径缓存。

    用单次 QTimer 错峰，**不阻塞任何线程**（这里只是登记一个延迟任务）。

    音乐模块未激活：连延迟任务都不登记——播放器路径只服务「打开播放器」与
    「自动检测」，模块停用后这条浅扫链（启动期两条 daemon 线程 + 全局串行
    锁）没有任何消费者。
    """
    if not feature_activation_mod.is_active("music"):
        return
    QTimer.singleShot(_MUSIC_PLAYER_WARM_DELAY_MS, _warm_music_player_paths)


class PetInstance:
    """每窗容器 —— config/lib/win/聊天窗/设置窗/气泡与全部窗口级操作。

    批5.1（纯重构）拆自原 PetApp 的「每窗」半边，行为逐位不变，运行时仍
    一进程一窗。持 backref 到所属 ``AppShell``；窗口级逻辑集中于本类后，
    ``self.win`` 单窗假设只有一个归属点，便于批5.2 扩成多窗集合。
    """

    def __init__(self, shell: "AppShell", config: Config, enable_chat: bool = True,
                 slot_id: int | None = None,
                 spawn_offset: int = 0) -> None:
        self.shell: AppShell = shell
        self.config = config
        self.slot_id = slot_id
        self._spawn_offset = max(0, int(spawn_offset if spawn_offset is not None else 0))
        self.win: PetWindow | None = None
        self.chat_window = None
        self.legacy_chat_window = None
        self.modern_chat_window = None
        self.chat_settings_dialog = None
        self.modern_settings_dialog = None
        self.quick_chat = None
        self._pending_dialog_opens: set[str] = set()
        # E2（REVIEW_batch51）：enable_chat 单源在 AppShell（进程级），本类只读转发。
        self.enable_chat = bool(enable_chat)
        # 4.4a 停用多进程多宠退役层：本窗不再自持碰撞 IPC 会话——多宠碰撞由
        # overlay 拓扑的 SpriteCollisionWorld（进程内统一世界）承载；legacy
        # 拓扑退化为单宠/进程内多窗渲染面，不再跨进程交换冲量。
        # 批5.3：进程级共享解码 hub（AppShell 持有，各窗共用同一份）。此前
        # broker 是每窗一个 shm facade；现换成进程级 DecodeFanoutHub（fan-out
        # 与碰撞角色解耦，不骑 QLocal），窗口调用点/参数名零改。
        self.broker_facade = getattr(self.shell, '_decode_hub', None)

    @property
    def enable_chat(self) -> bool:
        """单源：转发到 AppShell（进程级），批5.2 消除双源漂移（REVIEW_batch51 E2）。

        无 shell（__new__ 测试桩/最小替代）时回退到本地 _enable_chat 兜底。
        """
        shell = getattr(self, "shell", None)
        if shell is not None:
            return shell.enable_chat
        return bool(getattr(self, "_enable_chat", True))

    @enable_chat.setter
    def enable_chat(self, value):
        # P2-4：setter 仅缓存构造值作无 shell 兜底，**从不改写进程级 shell**
        #（只读转发——读取走 getter 的 shell.enable_chat 权威源）。
        self._enable_chat = bool(value)

    @property
    def chat_build_capable(self) -> bool:
        """构建变体能力（不含模块闸）：转发 shell，兜底回本地构造值。"""
        shell = getattr(self, "shell", None)
        if shell is not None:
            return shell.chat_build_capable
        return bool(getattr(self, "_enable_chat", True))

    # ------------------------------------------------------------ 窗口构建
    def _create_library(self, character_id: str) -> MovieLibrary:
        # 预热策略：默认 balanced（瞬时交互核 pinned 预热首帧，随机动作池
        # 按需解码）。预热开关已并入省电模式：省电开启 = 闲置降帧 + 关闭
        # 后台预热（此处经 prewarm_enabled 传入，设置保存后由
        # _sync_animation_prewarm 同步）。media_prewarm 键保留给高级用户。
        prewarm = str(self.config.get("media_prewarm", "balanced") or "balanced")
        # 首帧缓存全局预算（高级用户可在 config.json 调小，省电/低配机用）；
        # 进程级设置，幂等，切角色重复调用无害。
        webm_clip_mod.set_first_frame_budget(
            int(self.config.get("first_frame_cache_max_mb", 8)) * 1024 * 1024
        )
        lib = MovieLibrary(
            character_id=character_id,
            prewarm_policy=prewarm,
            prewarm_enabled=not bool(self.config.get("idle_low_fps_enabled", False)),
        )
        # UI 就绪后统一调度预热：高优先级立即后台跑（带 0~0.05s 错峰），
        # 随机动作池延迟 2s 补全，避免多开启动时 ffmpeg 进程洪峰。
        lib.schedule_high_priority_warm()
        lib.schedule_low_priority_warm()
        # 首跑帧序列自动供给（B 档）：延迟 5s 后台低优转热集，静默 no-op 兜底
        getattr(lib, 'maybe_provision_frameseq', lambda: None)()
        # 同批低优先级预热：播放器路径缓存（右键菜单只读缓存，冷缓存时后台先扫）。
        _schedule_music_player_warm()
        logging.info('素材加载完成：%s %d 段动画', character_id, len(lib.names()))
        return lib

    def _slot_wrap(self, fn):
        """包一层：多窗时把线程本地日志槽位设为本窗 slot（批5.2 §③.7）。

        4.4b：进程内多窗常开化后不再有 flag 快照——按**活窗数**判定：单窗
        （含 legacy 默认形态）槽位为 None，日志格式与历史逐位一致；≥2 窗时
        槽位为 'slot-N'，由 _SlotLogFilter 加 [slot-N] 前缀。
        """
        if fn is None:
            return None
        slot = f"slot-{self.slot_id}" if self.slot_id is not None else "slot-0"

        def wrapper(*args, **kwargs):
            prev = getattr(_pet_log_slot, "slot", None)
            if len(getattr(self.shell, "_instances", ())) > 1:
                _pet_log_slot.slot = slot
            else:
                _pet_log_slot.slot = None
            try:
                return fn(*args, **kwargs)
            finally:
                _pet_log_slot.slot = prev

        wrapper.__name__ = getattr(fn, "__name__", "wrapper")
        wrapper.__doc__ = getattr(fn, "__doc__", None)
        return wrapper

    def _wire_window(self, win: PetWindow) -> None:
        """绑定新窗口的回调接线；实现见 `pet/services/window_wiring.py`（骨架减负）。"""
        from .services.window_wiring import wire_window
        wire_window(self, win, restore_fun_windows=restore_ojingjing_windows)
    def _build_window(self, character_id: str, lib: MovieLibrary | None = None,
                      build_tray: bool = True) -> PetWindow:
        """创建新窗口并完成接线、音效预热与旧对象延迟销毁（创建与切换共用）。

        从 _create_ui 与 switch_character 两处历史逐行重复的公共序列（约 25 行）
        抽出：步骤顺序与 deleteLater / QTimer.singleShot 时序与原实现完全一致。
        lib 可预传入（switch_character 先预创建、失败则保留当前角色），
        缺省时按 character_id 创建（_create_ui 启动路径）。
        托盘为进程级（AppShell 持有），经 ``self.shell`` 路由。
        build_tray=False 供批5.2 进程内多窗使用：非主窗不再新建/替换托盘
        （复用 `shell._refresh_tray_menu` 聚合各窗菜单）。
        """
        if lib is None:
            lib = self._create_library(character_id)
        # 4.4b：进程级共享子系统（agent_link / proactive / 全屏 watcher）常建，
        # 各窗引用同一份；窗口全屏监视交由共享 watcher（本窗不再自建线程）。
        shared = getattr(self.shell, "_shared", None)
        # 批5.2a §③.5：**子窗**构造期日志加 [slot-N] 前缀（主窗 slot 0 保持
        # 历史格式不变）；运行时动画/物理等 GUI 线程日志不动 window.py。
        _prev_slot = getattr(_pet_log_slot, "slot", None)
        if self.slot_id:
            _pet_log_slot.slot = f"slot-{self.slot_id}"
        try:
            win = PetWindow(lib, self.config,
                            broker_facade=self.broker_facade,
                            agent_link_manager=shared.agent_link if shared else None,
                            proactive_watcher=shared.proactive if shared else None)
        finally:
            _pet_log_slot.slot = _prev_slot
        token = getattr(self.config, "profile_generation", None)
        win.set_profile_identity(character_id, token() if callable(token) else None)
        win.shared_fullscreen_watcher_active = shared is not None
        self._wire_window(win)
        # 文件投喂（拖文件模拟吃掉）：PR73 引入的接线在批5.2 重构时被丢，
        # 必须随每只窗的创建（启动/切角色/多窗）挂载，缺失则拖放无效。
        win.install_file_eater()
        # 拖文件解读（确认 → 新会话请求 → 进度冒泡 → 摘要），与投喂共用接缝。
        win.install_file_interpreter()
        # 预热点击音效：首次创建 QSoundEffect/QMediaPlayer 池并等待加载完成，
        # 在显示窗口前完成，避免窗口出现后主线程被音频初始化阻塞、
        # 首次点击 Q 弹卡顿。音效关闭时不预热，避免无谓拉起 QtMultimedia 池。
        if self.config.get("click_sound_enabled", True) or self.config.get("collision_sound_enabled", True):
            click_sound.warm_click_sound_effects(
                self.config.get("click_sound_pack"),
                data_dir=self.config.dir,
            )
        win.show()

        tray = self.shell._build_tray(win) if build_tray else None

        # 清理旧对象（热切换时使用）
        old_win = self.win
        old_tray = self.shell.tray
        self.win = win
        if build_tray:
            self.shell.tray = tray
        # 批5.2a（复审 P1-1）：接入共享联动链必须在 self.win = win 之后——
        # 扇出按 instances[].win 动态遍历，早了会让新窗永远拿不到 provider。
        if shared is not None:
            self.shell._wire_shared_subsystems()

        if old_win is not None:
            old_win.hide(notify=False)
            QTimer.singleShot(0, old_win.deleteLater)
            # 仅主窗（build_tray=True）换托盘；非主窗绝不 hide/deleteLater 共享托盘。

            if build_tray and old_tray is not None:
                old_tray.hide()
                QTimer.singleShot(0, old_tray.deleteLater)
        return win

    def _create_ui(self, character_id: str) -> None:
        self._build_window(character_id)

    # ------------------------------------------------------------ 角色切换
    def switch_character(self, character_id: str) -> None:
        # 保留命名空间（助手）不是角色：切过去会把助手自己的会话/记忆当成角色数据读，
        # 而且下一次保存会写进 `character` 键。四道防线的切换期这一道（设计稿 §4.6）。
        if not catalog.is_selectable_character_id(character_id):
            logging.getLogger(__name__).warning(
                '拒绝切换到非角色 id（保留命名空间或空值）: %r', character_id)
            return
        if self.win is None:
            return
        current = str(self.config.get('character', catalog.DEFAULT_CHARACTER))
        if character_id == current:
            return

        # 先保存配置，即使后续加载失败也记住用户选择
        self.config.set('character', character_id)
        self.config.save()

        try:
            # 预创建新库，失败则保留当前角色（在动旧窗口之前完成）
            lib = self._create_library(character_id)
        except Exception as exc:
            logging.exception('切换角色失败: %s', character_id)
            _show_startup_error('切换角色失败', str(exc))
            return

        logging.info('切换角色: %s -> %s', current, character_id)

        # 批5.2 P1-1：碰撞会话由**本窗**自持（每窗一个）——热切换
        # 只重建本窗的 session（detach 旧窗 client → 停/重建本窗会话 →
        # 新窗 attach 到新会话）。C2 前向地雷（多窗下任一窗热切换拆共享进程级
        # IPC）随「不再共享」自然消解。
        # 4.4a：碰撞 IPC 会话随多进程多宠退役层停用；热切换只做解码侧收尾。
        # 批5.3 起共享解码为进程级 hub（DecodeFanoutHub），不随热切换停；
        # 窗侧只经 _broker_unregister 逐素材收尾。
        old_win = self.win
        old_win.detach_decode_sessions()
        old_win.agent_link_manager = None
        old_win.proactive_watcher = None
        # 主窗热切换才换托盘（进程级单托盘）；非主窗热切换不动共享托盘。
        self._build_window(character_id, lib=lib, build_tray=(self is self.shell.instance))
        if self.enable_chat:
            for chat_window in (self.legacy_chat_window, self.modern_chat_window):
                if chat_window is not None:
                    chat_window.set_pet_window(self.win)
            # R03：完整聊天窗 + 岛对话气泡走 B07 收敛出的同一条公开 seam（角色
            # 上下文是各自的构造期快照，换角色后不重指就还是旧角色）；快速对话
            # 气泡是本实例自己持有的那一只（overlay 拓扑下挂在 sprite 壳上），
            # 另有自己的公开 seam，一并同步——否则切完角色在这两处开口仍是旧
            # 角色的会话与系统提示。
            self.sync_chat_character(character_id)
            quick_bubble = getattr(self, "quick_chat", None)
            quick_sync = getattr(quick_bubble, "switch_character", None)
            if callable(quick_sync):
                quick_sync(character_id)
        if getattr(self.shell, "island", None) is not None:
            self.shell.island.refresh_from_config()
        # P1-4：任一窗切换后刷新托盘菜单（per-window 区闭包指向新窗，防陈旧窗）
        self.shell._refresh_tray_menu()

    def sync_chat_character(self, character_id: str) -> None:
        """把新角色同步到本窗的聊天面（B07：overlay 主宠切角色后由 sprite 壳调用）。

        本窗的聊天面（完整聊天窗 + 进程级岛对话气泡）各自持一份角色快照，只换
        素材库不会更新它们——切完角色再开口仍是旧角色的会话/头像/系统提示。这里
        收敛成一条公开 seam，overlay 路径（``OverlayShell.switch_character``）
        与捕获模式（``PetInstance.switch_character``）的对齐口径就是它。

        快速对话气泡不在此列：它随渲染拓扑挂在各自宿主上（overlay 是 sprite 壳的
        ``_quick_chat``，legacy 是本实例的 ``quick_chat``），由持有点自己同步。

        **先刷新 slot0 读视图，再同步已建面**（F01）：本实例的 ``config`` 是那条
        slot0 路由视图（``SlotRoutedConfig(..., 0)``），它读一次就把档案快照缓存住
        ——而"完整聊天窗构造"读的就是它（``ChatWindow(self.config, self.config.get(
        'character'))``）。只同步**已存在**的聊天面并不够：尚未构造的岛对话气泡在
        首次点岛时按 ``AppShell._chat_identity_config()`` 取角色，缓存里的旧角色
        没人作废，那条路径就会进旧角色的会话/人设（2026-10-10 终审 F01，冷启动
        直读磁盘的用例覆盖不到这条暖缓存路径）。刷新只作废只读快照，表单草稿与
        钉住的编辑代次都不受影响（见 ``SlotRoutedConfig.refresh_profile_view``）。
        """
        if not self.enable_chat:
            return
        refresh = getattr(self.config, "refresh_profile_view", None)
        if callable(refresh):
            refresh()
        for chat_window in (self.legacy_chat_window, self.modern_chat_window):
            if chat_window is not None:
                chat_window.switch_character(character_id)
        island_chat = getattr(self.shell, "island_chat", None)
        if island_chat is not None:
            island_chat.switch_character(character_id)

    def _apply_spawn_offset(self) -> None:
        """让新孵化的桌宠与母桌宠错开，避免两个窗口完全重叠。

        批5.2：偏移量改为实例属性（显式传递），不再读进程级
        DSH_PET_SPAWN_OFFSET_INDEX 环境变量——单进程多窗下环境变量是
        进程级的，无法区分各窗（§1.2）。
        """
        if self.win is None:
            return
        index = self._spawn_offset
        if index <= 0:
            return
        scr = self.win.screen_available()
        if scr is None:
            return
        available = scr.availableGeometry()
        horizontal = -1 if self.win.geometry().center().x() > available.center().x() else 1
        vertical = -1 if self.win.geometry().center().y() > available.center().y() else 1
        # 虚拟窗口坐标：贴边状态下实际窗口位置不含绘制偏移，错开要按
        # 角色自然位置算；未支持统一出口的窗口回退实际位置（= 改造前）。
        vp_fn = getattr(self.win, '_virtual_pos', None)
        base = vp_fn() if callable(vp_fn) else QPoint(self.win.x(), self.win.y())
        x = base.x() + horizontal * 48 * index
        y = base.y() + vertical * 32 * index
        mover = getattr(self.win, '_move_window_towards', None)
        if callable(mover):
            mover(x, y)  # 统一出口自带工作区钳位（含小屏兜底）
            return
        # 小屏（可用区比窗口还窄/矮）时上界 < 下界，min/max 会互相打架把
        # 窗口推出屏幕外；先判边界再钳制。
        max_x = available.right() - self.win.width() + 1
        max_y = available.bottom() - self.win.height() + 1
        x = available.left() if max_x < available.left() else min(max(x, available.left()), max_x)
        y = available.top() if max_y < available.top() else min(max(y, available.top()), max_y)
        self.win.move(x, y)

    # ------------------------------------------------------------ 聊天窗
    def _chat_host(self):
        """完整聊天窗的宿主：主窗优先；overlay 拓扑退回 sprite 壳的 pet 形适配。

        overlay 拓扑 ``self.win`` 恒为 None（不建 PetWindow），不退回宿主则
        ``open_chat*`` 直接 return → 菜单「AI 对话」与快速气泡「全文见聊天窗」都
        点了没反应（完整聊天窗完全不可达）。
        """
        if self.win is not None:
            return self.win
        shell = getattr(self.shell, "_overlay_shell", None)
        if shell is None:
            return None
        return _OverlayChatHost(shell)

    def open_chat(self) -> None:
        """Open the configured chat UI; menus only need this stable dispatcher."""
        if str(self.config.get("chat_ui_style", "modern")) == "classic":
            self.open_legacy_chat()
        else:
            self.open_modern_chat()

    def open_quick_chat(self) -> None:
        """打开快速对话气泡；与完整聊天窗共用会话历史。"""
        if not self.enable_chat:
            return
        # 桌宠全部隐藏：气泡锚不到桌宠，改弹到灵动岛上（岛是对话代理）。
        # singleShot 与下方同口径：Cocoa 菜单跟踪期间延迟到菜单关闭再弹。
        shell = getattr(self, "shell", None)
        if shell is not None and not shell._aggregate_pet_visible() \
                and shell._island_chat_available():
            QTimer.singleShot(0, lambda: shell._show_island_chat(activate=True))
            return
        if self.win is None:
            # overlay 拓扑（恒不建 PetWindow）：气泡锚不到老窗口——改走 overlay 壳
            # 的 sprite 锚定路径（与 sprite 右键菜单同一条），否则岛卡片「聊天」/
            # 托盘「快速对话（气泡）」点了没反应。无壳 = 异常中间态，安静不炸。
            overlay = getattr(shell, "_overlay_shell", None) if shell is not None else None
            if overlay is not None:
                QTimer.singleShot(0, overlay.open_quick_chat)
            return
        # Cocoa 原生 QMenu 跟踪期间 activePopupWidget() 可能为 None，且其
        # 嵌套事件循环会把这个 singleShot 留到菜单关闭后再派发。若是 Qt
        # 自绘 popup，下一层仍通过 _defer_while_popup_active 等待其关闭。
        QTimer.singleShot(0, self._show_quick_chat)

    def _show_quick_chat(self) -> None:
        if not self.enable_chat or self.win is None:
            return
        if self._defer_while_popup_active("quick-chat", self._show_quick_chat):
            return
        from .quick_chat import QuickChatBubble

        if self.quick_chat is None:
            # 缓存单例（关闭只 hide）**有意保留**，与完整聊天窗的「关闭即销毁」
            # 不同：气泡只有 18 个控件、构造后驻留约 33 KiB pet 源码分配，探针
            # （.scratch/chat-window-close/probe_window_lifetime.py）实测第二轮
            # 开关的增量是 0.0 KiB / 0 控件——一次性驻留，不随开关增长，不是泄漏。
            # 换成每次重建反而要给这个高频动作付会话/prompt 重建成本。
            self.quick_chat = QuickChatBubble(self.config, pet_window=self.win)
            self.quick_chat.open_chat_callback = self.open_chat
        else:
            self.quick_chat.pet_window = self.win
            self.quick_chat.settings = self.config.chat_settings()
            self.quick_chat.refresh_session()
        if hasattr(self.win, "set_quick_chat_capture_widget"):
            self.win.set_quick_chat_capture_widget(self.quick_chat)
        self.quick_chat.show_for_pet(self.win)

    def open_legacy_chat(self) -> None:
        host = self._chat_host()
        if not self.enable_chat or host is None:
            return
        if self._defer_while_popup_active("legacy-chat", self.open_chat):
            return
        from .chat.legacy_widgets import ChatWindow
        if not self._chat_window_usable(self.legacy_chat_window):
            self.legacy_chat_window = ChatWindow(
                self.config,
                str(self.config.get('character', catalog.DEFAULT_CHARACTER)),
                pet_window=host,
                notifier=self.shell.system_notify,
                auth_callback=self.open_chat_settings,
            )
            self._own_chat_window(self.legacy_chat_window)
        else:
            self.legacy_chat_window.set_pet_window(host)
        self.chat_window = self.legacy_chat_window
        window = self.legacy_chat_window
        self._present_dialog(window, lambda: window.position_near_pet(host))

    def open_modern_chat(self) -> None:
        host = self._chat_host()
        if not self.enable_chat or host is None:
            return
        if self._defer_while_popup_active("modern-chat", self.open_modern_chat):
            return
        from .chat.widgets import ChatWindow
        if not self._chat_window_usable(self.modern_chat_window):
            self.modern_chat_window = ChatWindow(
                self.config,
                str(self.config.get('character', catalog.DEFAULT_CHARACTER)),
                pet_window=host,
                notifier=self.shell.system_notify,
                auth_callback=self.open_chat_settings,
            )
            self._own_chat_window(self.modern_chat_window)
        else:
            self.modern_chat_window.set_pet_window(host)
        self.chat_window = self.modern_chat_window
        window = self.modern_chat_window
        self._present_dialog(window, lambda: window.position_near_pet(host))

    @staticmethod
    def _chat_window_usable(window) -> bool:
        """缓存槽里那只聊天窗还能用吗（关闭即销毁后槽位会被清空/变悬挂）。

        聊天窗不再是「关闭只隐藏」的常驻单例：关窗即销毁，槽位在 ``finished``
        里被清成 None。这里再判一次 C++ 对象存活是防御——对象可能已被父级
        收走而信号还没到（同 ``open_network_info`` 的收口方式）。
        """
        return window is not None and shiboken6.isValid(window)

    def open_assistant(self) -> None:
        from .assistant.entry import open_panel
        open_panel(self)

    def _own_chat_window(self, window) -> None:
        """把新造的聊天窗挂进本实例的收口链：窗口一收起就清掉缓存槽。

        关窗即销毁（``pet/chat/lifecycle.py``）之后，槽位必须跟着窗口走——
        否则下次打开会去 show 一个已排队删除的对象，而 ``self.chat_window``
        这类裸引用会在死对象上抛 "Internal C++ object already deleted"
        （``sync_look_to_chat`` / 设置页刷新都读它）。
        """
        window.finished.connect(lambda _result=0, window=window: self._forget_chat_window(window))

    def _forget_chat_window(self, window) -> None:
        for attr in ("modern_chat_window", "legacy_chat_window", "chat_window"):
            if getattr(self, attr, None) is window:
                setattr(self, attr, None)

    def _defer_while_popup_active(self, key: str, callback) -> bool:
        """Avoid constructing a heavy dialog inside QMenu.exec()."""
        if QApplication.activePopupWidget() is None:
            self._pending_dialog_opens.discard(key)
            return False
        if key in self._pending_dialog_opens:
            return True
        self._pending_dialog_opens.add(key)

        def retry() -> None:
            if QApplication.activePopupWidget() is not None:
                QTimer.singleShot(50, retry)
                return
            self._pending_dialog_opens.discard(key)
            callback()

        QTimer.singleShot(50, retry)
        return True

    def _present_dialog(self, dialog, before_present=None, attempt: int = 0) -> None:
        """延迟呈现非模态窗口，直到任何弹出菜单关闭。

        macOS 的右键/托盘菜单是原生 NSMenu 跟踪会话（menu.exec 阻塞期间），
        菜单项动作触发时会话尚未结束，此时新建窗口的 show/raise/activate
        会被 AppKit 抑制——表现为首次点击「AI 设置 / 桌宠设置」无反应，
        需要再点一次（此时窗口实例已存在，直接 show 成功）。
        延迟到菜单关闭后再呈现即可稳定弹出；Qt 自绘菜单（Windows）同样
        覆盖：弹窗仍显示时重试等待。重试 60 次（约 3.6 秒）后放弃，
        防止弹窗长期不消失时无限空转。
        """
        if attempt > 60:
            return
        if not shiboken6.isValid(dialog):
            # 缓存窗口已销毁（聊天窗/待办面板的「关闭即销毁」）：没必要再呈现。
            return
        if QApplication.activePopupWidget() is not None:
            QTimer.singleShot(60, lambda: self._present_dialog(dialog, before_present, attempt + 1))
            return
        if before_present is not None:
            before_present()
        if dialog.isMinimized():
            dialog.showNormal()
        else:
            dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    # ------------------------------------------------------------ 设置
    def open_chat_settings(self) -> None:
        """Open settings without blocking the desktop pet window.

        QDialog.exec() makes the dialog application-modal, which prevents the
        user from dragging or interacting with the pet while editing settings.
        Keep one modeless dialog alive instead, and refresh the chat window
        after the dialog reports an accepted save.
        """
        if not self.enable_chat:
            return
        from .chat.settings_dialog import ChatSettingsDialog
        if self.chat_settings_dialog is None:
            dialog = ChatSettingsDialog(self.config, self.chat_window)
            dialog.setModal(False)
            dialog.setWindowModality(Qt.WindowModality.NonModal)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dialog.finished.connect(self._chat_settings_finished)
            self.chat_settings_dialog = dialog
        self._update_bubble_suppression_for_settings()
        self._present_dialog(self.chat_settings_dialog)

    def _chat_settings_finished(self, result: int) -> None:
        dialog = self.chat_settings_dialog
        self.chat_settings_dialog = None
        self._update_bubble_suppression_for_settings()
        if result:
            self._refresh_chat_windows()

    def _refresh_chat_windows(self) -> None:
        """Refresh both chat windows after a shared config change (settings / rename)."""
        for chat_window in (self.legacy_chat_window, self.modern_chat_window):
            if chat_window is not None:
                chat_window.refresh_settings()

    def _update_bubble_suppression_for_settings(self) -> None:
        """任一设置窗口打开/独立设置进程存活时暂停桌宠气泡，避免气泡盖住设置界面。"""
        if getattr(self, "win", None) is None:
            return
        shell = getattr(self, "shell", None)
        # 独立设置进程在跑时主进程没有对话框对象，只能看 shell 上的存活标记：
        # 锁文件存在期由 AppShell 维护（watcher 立即 + 3s 轮询兜底清除）。
        external_settings = bool(getattr(shell, "_settings_child_active", False)) if shell is not None else False
        any_open = (
            getattr(self, "modern_settings_dialog", None) is not None
            or getattr(self, "chat_settings_dialog", None) is not None
            or external_settings
        )
        self.win.set_bubble_suppressed(any_open)

    def open_modern_settings(self, initial_page: str | None = None) -> None:
        # 默认路径：设置页拉到独立进程（关窗即进程退出，OS 回收首开留下的
        # 字体/样式/模块高水位）。只有开关关闭或 startDetached 失败时才回退
        # 下面的进程内路径——功能绝不丢。
        if self._try_open_settings_process(initial_page):
            return
        from .modern_settings_dialog import ModernSettingsDialog
        if self.modern_settings_dialog is None:
            self._dock_icon_before_settings = bool(self.config.get("show_dock_icon", True))
            dialog = ModernSettingsDialog(
                self.config,
                self.win,
                include_ai=self.enable_chat,
                initial_page=initial_page,
                chat_build_capable=self.chat_build_capable,
            )
            dialog.finished.connect(self._modern_settings_finished)
            self.modern_settings_dialog = dialog
        elif initial_page:
            selector = getattr(self.modern_settings_dialog, "select_page", None)
            if callable(selector):
                selector(initial_page)
        self._update_bubble_suppression_for_settings()
        # 在 show 之前定位，避免 Windows 上窗口先显示默认位置再跳走（闪现小窗）
        self._present_dialog(
            self.modern_settings_dialog,
            before_present=self.modern_settings_dialog.move_away_from_pet,
        )

    def _try_open_settings_process(self, initial_page: str | None = None) -> bool:
        """尝试走独立设置进程；True = 已交给独立进程（不要再开进程内对话框）。"""
        shell = getattr(self, "shell", None)
        opener = getattr(shell, "open_settings_process", None)
        if not callable(opener):
            return False
        try:
            try:
                return bool(opener(self, page=initial_page))
            except TypeError:
                # 兼容旧测试桩/宿主：老 opener 只接受 instance。
                return bool(opener(self))
        except Exception:
            logging.exception("独立设置进程链路异常，回退进程内设置页")
            return False

    def _modern_settings_finished(self, result: int) -> None:
        self.modern_settings_dialog = None
        self._update_bubble_suppression_for_settings()
        # 新版设置在关闭时一律落盘（closeEvent 自动保存，「保存并退出」同样走
        # _write_config），因此无论 Accepted/Rejected 都把改动应用到桌宠。
        # 此前只有 Accepted 才刷新：直接 X 关闭时保存生效但桌宠不更新。
        #
        # 表单用独立编辑视图（SlotRoutedConfig.new_form_view），但它每次**成功落盘**都会
        # 作废运行期这份视图的只读快照（SlotRoutedConfig._refresh_runtime_view），所以
        # 这里不必再补一次刷新。
        #
        # 应用链与 watcher 路径共用 AppShell._apply_external_config_change；但
        # 旧测试桩（AppShell.__new__ + 只打桩原内联 seam，没有 _instances）仍走
        # 原内联序列，保证进程内路径的既有测试/时序逐位不变。
        shell = self.shell
        apply_change = getattr(shell, "_apply_external_config_change", None)
        if callable(apply_change) and getattr(shell, "_instances", None) is not None:
            apply_change()
        else:
            if self.win is not None:
                self.win.refresh_pet_settings()
            shell._sync_dynamic_island()
            shell._apply_balance_timer()
            # Phase 1/2：设置保存后按配置同步可选服务（todo 懒启停）与动画预热
            shell._sync_todo_service()
            shell._sync_chime_service()
            shell._sync_festival_service()
            shell._sync_divination_service()
            self._sync_animation_prewarm()
            self._refresh_chat_windows()
            _mac_set_dock_icon_visible(bool(self.config.get("show_dock_icon", True)))
        # 台词可能刚被改动：把还没有本地音频的句子交给后台补齐（开关默认关闭，
        # 关着时这里是 no-op；点了「编辑点击动画绑定」后直接 Esc 关设置也能一起收）
        self.shell.precache_self_talk_voice("设置保存后")
        if (
            getattr(self, "_dock_icon_before_settings", None) is True
            and not bool(self.config.get("show_dock_icon", True))
        ):
            self._hint_dock_hidden_recovery()


    def _dock_hidden_recovery_message(self) -> str:
        return (
            "已隐藏 Dock 图标，桌宠仍会常驻。需要恢复时：点菜单栏托盘图标 → "
            "「桌宠设置」→ 重新勾选「显示 Dock 图标」；找不到桌宠也从托盘菜单「显示 / 隐藏」恢复。"
        )

    def _hint_dock_hidden_recovery(self) -> None:
        if not platform_facts.is_macos():
            return
        win = self.win
        if win is not None and callable(getattr(win, "show_bubble", None)) and win.isVisible():
            win.show_bubble(self._dock_hidden_recovery_message(), duration_ms=7000)
            return
        tray = getattr(self.shell, "tray", None)
        if tray is not None and callable(getattr(tray, "showMessage", None)):
            tray.showMessage(
                "桌宠设置",
                self._dock_hidden_recovery_message(),
                QSystemTrayIcon.MessageIcon.Information,
                7000,
            )

    def _sync_animation_prewarm(self) -> None:
        """设置保存后把预热状态同步到当前素材库（幂等）。

        预热开关已并入省电模式（省电 = 闲置降帧 + 不预热）：省电模式开启时
        关闭后台预热，关闭时恢复。上游 PR73 的独立 animation_prewarm_enabled
        键已移除（8MB 首帧预算下其省内存的价值主张不成立）。

        overlay 拓扑没有 PetWindow（``self.win`` 恒 None），素材库挂在 sprite 壳上
        ——漏掉这条回退，设置页保存省电模式后要等下次启动/切角色才生效。
        """
        win = self.win
        if win is not None:
            libs = [getattr(win, "lib", None)]
            visible = None
            is_visible = getattr(win, "isVisible", None)
            if callable(is_visible):
                visible = bool(is_visible())
        else:
            shell = getattr(self.shell, "_overlay_shell", None)
            if shell is None:
                return
            # 主宠 + 已生子宠各自的库（口径同 overlay_shell 的退出收口遍历）
            libs = [getattr(shell, "lib", None)]
            libs.extend(lib for lib in getattr(shell, "_spawned_libs", {}).values())
            visible = None
            is_visible = getattr(shell, "isVisible", None)
            if callable(is_visible):
                visible = bool(is_visible())
        enabled = not bool(self.config.get("idle_low_fps_enabled", False))
        for lib in libs:
            setter = getattr(lib, "set_prewarm_enabled", None)
            if callable(setter):
                setter(enabled, visible=visible)

    # ------------------------------------------------------------ 其它窗口级
    def sync_look_to_chat(self, user_text: str, reply: str) -> bool:
        """把「看看屏幕/主动识屏」的问答同步进 AI 对话记录（issue #24）。

        聊天窗口已创建 → 走窗口内同步（含界面即时刷新）；
        聊天窗口从未打开 → 直接写入当前角色最新会话（无则新建），之后再打开
        聊天窗口即可在历史里回看全文——气泡里被省略/分页的内容不再无处可查。

        兜底写盘是**服务层职责**（角色取源 + 会话存储 + 可定位的失败日志，见
        ``services.look_session_sync``）：本方法只判窗口对象在不在，`app.py` 有
        结构行预算。
        """
        if not self.enable_chat or not str(reply or "").strip():
            return False
        if self.chat_window is not None and hasattr(self.chat_window, "append_look_sync"):
            if self.chat_window.append_look_sync(user_text, reply):
                return True
            logging.warning("识屏问答未能同步到当前会话（可能正在生成或会话已删除）")
            return False
        if not look_session_sync.append_look_turn(self.config, user_text, reply):
            logging.warning("识屏问答未写入会话（目标会话不可用）")
            return False
        return True

    def sync_file_digest_to_chat(self, marker: str, digest: str) -> None:
        """把文件识别的「文件名 + 摘要」写进主对话会话（v1-beta V1B-1）。

        聊天窗开着 → 走窗口内同步（含界面即时刷新）；窗口正在生成回答时会拒绝插入，
        此时**退回写会话文件**（聊天窗下次加载即可见，绝不静默丢失）。否则写当前身份
        的主会话（只选非文件解读会话，没有就新建）。失败只落日志，绝不影响解读结果冒泡。

        摘要正文带一行转述标记：它是模型转述不可信文件内容的产物，不能以普通
        assistant 消息的形态混进有 fs/web/memory 工具能力的主会话。
        """
        if not self.enable_chat or not str(digest or "").strip():
            return
        try:
            from .chat.agent_sync import (
                FILE_INTERPRET_TITLE_PREFIX,
                append_to_main_session,
                mark_untrusted_digest,
            )

            text = mark_untrusted_digest(str(digest))
            if self.chat_window is not None and hasattr(self.chat_window, "append_look_sync"):
                if self.chat_window.append_look_sync(str(marker), text):
                    return
                logging.warning("对话生成中：文件摘要改写入会话文件（下次打开聊天可见）")
            # 身份取自本窗的配置视图（slot≠0 时是那只宠的路由视图）：``character``
            # 是每宠键，读全局面会稳定拿到出厂默认角色，摘要就写串到别的角色的会话里。
            character_id = str(self.config.get("character", catalog.DEFAULT_CHARACTER))
            if not append_to_main_session(
                self.config.dir, getattr(self.config, "instance_id", ""), character_id,
                str(marker), text, skip_title_prefix=FILE_INTERPRET_TITLE_PREFIX,
            ):
                logging.warning("文件摘要未写入会话（目标会话或存储不可用）")
        except Exception:
            logging.exception("同步文件识别摘要到会话记录失败")

    def _set_autostart(self, enabled: bool, win=None) -> bool:
        ok = autostart_mod.set_enabled(bool(enabled))
        self.config.set("autostart_wanted", bool(enabled))
        self.config.save()
        target = win or self.win
        if target is not None and not ok:
            target.show_bubble("开机自启写入失败，请检查系统登录项或安全软件设置。", duration_ms=6000)
        return ok

    def _check_autostart_wanted(self) -> None:
        if self.config.get("autostart_wanted", False) and not autostart_mod.is_enabled() and self.win is not None:
            self.win.show_bubble("检测到开机自启已被系统或安全软件关闭，可在设置中重新启用。", duration_ms=7000)

    def _notify_pet_hidden(self) -> None:
        """用户主动隐藏桌宠后弹托盘提示，指明恢复入口。

        批5.2a：灵动岛按聚合可见态同步；非主窗（多窗）的提示文案指向
        托盘菜单里的「显示 / 隐藏 [slot-N]」（P2-5 消除误导）。
        """
        if getattr(self.shell, "island", None) is not None:
            self.shell.island.set_pet_visible(self.shell._aggregate_pet_visible())
        if self.shell.tray is None:
            return
        if self is not self.shell.instance:
            message = "点击托盘菜单中该窗口的「显示 / 隐藏」即可恢复。"
        else:
            if platform_facts.is_macos() and not bool(self.config.get("show_dock_icon", True)):
                message = "点击托盘菜单「显示 / 隐藏」即可恢复。"
            else:
                message = "点击托盘图标或 Dock 图标即可恢复。"
        self.shell.tray.showMessage(
            "桌宠已隐藏",
            message,
            QSystemTrayIcon.MessageIcon.Information,
            4000,
        )

    def _request_exit_window(self) -> None:
        """窗级「退出这只」：委托 AppShell 收口本窗资源（批5.2）。"""
        if self.win is None:
            return
        self.shell._on_window_exit_requested(self)


class AppShell(DivinationAssembly, DreamAssembly, FestivalAssembly, SchedulerAssembly,
              TodoAssembly, VoiceAssembly,
              TrayAssembly,
              HotkeyAssembly,
              BalanceAssembly,
              ConfigWatchAssembly,
              SettingsProcessAssembly,
              SpawnAssembly,
              IslandAssembly):
    """进程级外壳 —— 托盘、灵动岛、dock 菜单、更新、余额、系统通知、碰撞会话、broker。

    批5.1（纯重构）拆自原 PetApp 的「进程级」半边，行为逐位不变；批5.2
    spike 扩成多窗集合（``self.instances``），``self.instance`` 仍是主窗
    （列表头）。aboutToQuit 收口在 ``_on_about_to_quit``，含窗级/进程级
    资源的分段释放（窗级字段与进程级 broker/碰撞/permanent writer 分开，
    见 §2.2-E2 / R5）。

    服务装配与回调各归 ``pet/services/`` 或 ``pet/tray.py``，基类列表是装配清单。
    ``start`` / ``aboutToQuit`` 保留进程级启停顺序；``PetInstance`` 保留每窗职责。
    OverlayShell 只提供呈现层退出步骤，由本壳统一编排。
    """

    #: 类级默认值：测试用 ``__new__`` 绕开 __init__ 拼壳时按「构建带聊天」处理
    #: （同 platform_passthrough 的 _applied_state 惯例）。
    _chat_build_capable: bool = True

    def __init__(self, app: QApplication, config: Config, enable_chat: bool = True,
                 slot_id: int | None = None,
                 spawn_offset: int = 0, overlay_gate=None) -> None:
        self.app = app
        self.config = config
        # 构建变体能力单独留一份真值：harness 这类「no-chat 变体不出场、但与
        # chat 模块无关」的入口按它判（不能用 enable_chat——那里面还有模块闸）。
        self._chat_build_capable = bool(enable_chat)
        # enable_chat 双闸：构建变体能力（no-chat 包）∧ 功能模块激活（chat 模块）。
        # 进程级单源不变——下游全部回调置 None/早退（:587-595/:784/:856 等）
        # 对两种「不可用」一视同仁，模块关了 AI 对话就是不存在。
        self._enable_chat = bool(enable_chat) and feature_activation_mod.is_active("chat")
        # 诊断（2026-11-24 实机验收）：新包右键菜单里没有「AI 对话」「肥鱼助手」，
        # 而静态链路（entry=pet_entry.py→main()=True、chat 模块 active、回调可 callable）
        # 全指向"应有"。这两行把运行时的实际值落到日志，用来定性是入参为假、
        # 模块闸为假，还是菜单侧另有原因。定性后按结论保留或删除。
        logging.info(
            "chat 闸门: 构建能力=%s 模块激活=%s ⇒ enable_chat=%s",
            bool(enable_chat), feature_activation_mod.is_active("chat"), self._enable_chat)
        self._slot_id = slot_id
        self.assemble_tray()
        self._notification_click_callback = None
        self._toast_windows: list[DesktopNotification] = []
        self.assemble_island()
        self.assemble_spawn_count()
        self.assemble_balance_state()
        # 天气服务（「查看天气」）：懒创建，进程级单例（多窗共用一份忙门与客户端）
        self._weather_service = None
        self._on_about_to_quit_connected = False
        # overlay 拓扑产品壳（4.1a）：仅 overlay 拓扑构造；捕获模式与显式
        # PET_RENDER_TOPOLOGY=legacy 都走 legacy 单窗，恒为 None
        self._overlay_shell = None
        # D4：桌宠单实例进程门（由 main() 抢到后传入；两个拓扑都有，只有直接
        # 构造 AppShell 的测试路径才会拿到 None）。释放挂在会话结束路径
        # （_on_session_end）与 main() 的 finally。
        self._overlay_gate = overlay_gate
        self.assemble_balance_timer()
        self._update_bridge = None
        self.assemble_balance_cache_path(config.dir)
        # 网络信息弹窗（issue #172）：进程级单例、非模态。数据只在打开时取一次
        # （后台线程），故不需要常驻服务；窗口销毁即置空。
        self.network_info_dialog = None
        # 进程级提醒/朗读/驻留服务族的装配（4.5.0 C 线第一刀）：槽声明、判据
        # 与启停全在 pet/services/<服务>.py，这里只按拆分前的顺序点名装配。
        TodoAssembly.assemble_todo(self)
        SchedulerAssembly.assemble_scheduler(self)
        VoiceAssembly.assemble_voice(self)
        FestivalAssembly.assemble_festival(self)
        # 4.4b：`experimental_single_process_spawn` 键删除——进程内多窗从
        # "实验开关"升格为**唯一**多宠形态（多进程多宠退役层已删除），
        # 原先依赖该 flag 快照的窗级逻辑（runtime 标记版本化、日志前缀、
        # 退出分派、共享子系统）一律常开/按活窗数派生。
        # D0 门控解绑（PHASE4_DESIGN T3）：overlay 拓扑下 hub 必须**常开**——
        # 多 sprite 同角色若各自建链会退化成 N 路独立 ffmpeg（硬指标③回退）。
        # 拓扑判定唯一入口收口在 overlay_shell.is_overlay_topology（T5 的 dev
        # 环境变量，不进 Config/设置页/schema）。
        # 批5.3：进程级共享解码 hub（同角色帧扇出）——使能门收敛为
        # `experimental_shared_decode` 这一个用户级总闸（flag 快照已删；
        # overlay 拓扑不再需要额外门控，legacy 多窗同样受益）。
        self._decode_hub = DecodeFanoutHub(
            enabled=bool(config.get('experimental_shared_decode', True)))
        # 4.4b（T6「multi_window_shared 不删，常开化」）：进程级共享子系统
        # （agent_link / proactive / 全屏 watcher）**恒建**，各窗经 PetWindow
        # 构造参数引用同一份，崩溃/换角色不重建。sprite 拓扑里共享子系统缺位
        # 即静默缺失（agent_link/主动识屏/全屏 watcher 无人承载）。
        #（位置在 _instances 就绪之后，共享 manager 构造期即遍历窗集合）。
        self._shared = None
        DreamAssembly.assemble_dream(self)
        # 每窗容器：批5.1 单进程单窗仅一个；批5.2 spike 扩成多窗集合
        #（self.instance 指主窗 = instances[0]，兼容既有调用面）。
        self._instances: list[PetInstance] = []
        self.assemble_spawn_teardown()
        self.assemble_settings_process()
        self.assemble_config_watch()
        from . import pet_profiles
        from .settings_slot_config import SlotRoutedConfig
        from types import SimpleNamespace

        migration = pet_profiles.migrate_slot0_profile(config.dir)
        # slot0 档案不可用（``target-corrupt``）只牵连这一份档案 → **降级该槽**，
        # 不拖死整个应用；其余非 ok 状态涉及全局面/迁移基础设施，照旧硬失败并说清楚
        # （'一份坏档案'与'全局配置坏了'是两种事故，处置也不同：前者保留原文件、
        # 把槽空着等用户显式动作，后者必须停下）。2026-10-10 ops D2。
        self._slot0_profile_unusable = False
        self._slot0_profile_diagnosis = ""
        if not migration.ok:
            if not migration.slot_only_problem:
                # 内部说法进日志，给用户的是能照做的那句（issue #455：对话框里原先只有
                # ``Slot0Migration(source-corrupt, reason=...)``，没有路径也没有出口）。
                logging.error("启动：slot0 迁移失败（%s）：%s", migration.status, migration.reason)
                raise RuntimeError(migration.user_message())
            self._mark_slot0_profile_unusable(migration)
        pet_profiles.migrate_active_set(config.dir)
        active_slots = list(pet_profiles.load_active_set(config.dir).slots)
        if self._slot0_profile_unusable:
            # 只在**内存**里摘掉 0：持久化活跃集合只由用户显式生成/关闭触发，
            # 启动期不替用户改盘（也不"自动修复"坏档案）。
            active_slots = [n for n in active_slots if n != 0]
        self._active_pet_slots = active_slots
        identity = SimpleNamespace(dir=config.dir, path=config.dir / "config-slot-0.json",
                                   instance_id="slot-0", data={})
        self.instance = PetInstance(
            self, SlotRoutedConfig(identity, config, 0), enable_chat=self.enable_chat,
            slot_id=0, spawn_offset=0,
        )
        self._instances.append(self.instance)
        from .multi_window_shared import SharedSubsystems

        self._shared = SharedSubsystems(self)  # 4.4b：常开化（T6）
        # 订阅 DSH 统一状态（单读方合并后由共享 Agent 联动管理器转发；收敛逻辑
        # 是 pet/agent_link/dsh_state.py 的纯函数，读方是 DshMonitor 自己）：
        # thinking/attention 注入与 offline 交互收口在管理器内部完成，这里只
        # 驱动灵动岛的 agent 活跃指示。
        # agent_link 模块未激活时共享容器不构造管理器（``_shared.agent_link``
        # 为 None）：没有 DshMonitor 就没有状态可订，订阅整条跳过。
        shared_link = self._shared.agent_link
        if shared_link is not None:
            shared_link.dsh_state_changed.connect(self._on_dsh_state_changed)
        self._start_dream_scheduler()
        _LIVE_SHELLS.add(self)

    def _mark_slot0_profile_unusable(self, migration) -> None:
        """slot0 档案不可用（单槽损坏）：**降级该槽**，不拖死整个应用（ops D2）。

        一份 ``config-slot-0.json`` 手改坏/断电半写，此前的处置是
        ``raise RuntimeError`` → 启动失败对话框 → 全局配置、其它槽、提醒、托盘全不可用，
        而对话框里连文件路径都没有。同一类事故在活跃集合上走的是"降级为空继续跑"，
        两条真值策略不一致。

        这里的口径（与规范"不覆盖、不自动修复"并存）：

        - **原文件一个字节不动**：损坏内容可能是用户手改的一手数据，任何"自动修复"都是猜；
        - 该槽在**内存**里退出活跃集合（不落盘），恢复正常后照常复活；
        - 其余槽、全局配置、托盘/恢复入口全部照常；
        - 诊断（**含文件路径**）进日志并留给可见提示，用户不必翻日志才知道出了什么事；
        - **恢复方式按当前拓扑如实说**（见下），不许两种拓扑共用一句"重启"。
        """
        self._slot0_profile_unusable = True
        path = getattr(migration, "profile_path", None)
        # 恢复方式两个拓扑不同，不许一锅端：
        # - overlay 壳的「生成 / 恢复 slot0」会把该槽档案**重新读一遍**，修好文件后
        #   免重启即可原地恢复（实机验证：.scratch/product-close-approved-gui-
        #   20261011/REPORT.md §4.4；同链路的失败气泡早就写着"再试一次"）；
        # - legacy 单窗形态在本进程内不再重读该档案（``spawn_pet`` 被
        #   ``_slot0_profile_unusable`` 拒掉，见 ``app.spawn_pet`` 的拒写分支），
        #   所以那条路只能是重启后按修好的档案回来。
        # 旧文案两边都写"重启即可恢复"，对 overlay 用户是错的口径（实测发现）。
        from .overlay_shell import is_overlay_topology

        recovery = ("修好后点托盘 / 恢复窗的「生成 / 恢复 slot0」即可恢复（重启同样有效）。"
                    if is_overlay_topology() else
                    "修好该文件后重启即可恢复。")
        self._slot0_profile_diagnosis = (
            f"slot0 档案不可信（{migration.status}），已跳过这只桌宠；"
            f"原文件保留未改：{path}。" + recovery)
        logging.error("启动：%s（%s）", self._slot0_profile_diagnosis, migration.reason)

    def slot0_profile_diagnosis(self) -> str:
        """slot0 降级诊断（空串 = 正常）。可见恢复入口/托盘提示用。"""
        return str(getattr(self, "_slot0_profile_diagnosis", "") or "")

    def _save_active_set(self, *, action: str) -> bool:
        """把活跃集合落盘（**用户显式动作**路径：生成 / 恢复 / 关闭）。

        坏文件在这里先备份再覆盖（``on_broken="backup-overwrite"``）：文件已经不可信，
        而"用户显式关闭/生成"是规范里唯一允许改活跃集合的动作——继续 ``refuse`` 会让
        「生成了 → 重启又没了」「关掉了 → 重启还在」永远修不好，UI 里却没有任何解释
        （2026-10-10 ops D1）。失败必须**可见**：日志 + 气泡点名路径，不许继续假成功。
        """
        from . import pet_profiles

        result = pet_profiles.save_active_set(
            self.config.dir, self._active_pet_slots, on_broken="backup-overwrite")
        if result.status != "ok":
            logging.error("%s：活跃集合落盘失败（%s）：%s → %s",
                          action, result.status, result.reason, result.path)
            self._notify_active_set_write_failed(action, result)
            return False
        if result.backup_path is not None:
            logging.warning("%s：原活跃集合文件不可信，已备份到 %s 后重建",
                            action, result.backup_path)
        return True

    def _notify_active_set_write_failed(self, action: str, result) -> None:
        """活跃集合落盘失败的可见反馈（气泡；无宠可冒泡时只剩日志，如实不撒谎）。"""
        text = (f"{action}没能记住：活跃状态文件写入失败，重启后这次改动会丢失。\n"
                f"文件：{result.path}")
        for target in (getattr(self, "_overlay_shell", None),
                       getattr(getattr(self, "instance", None), "win", None)):
            shower = getattr(target, "show_bubble", None)
            if callable(shower):
                try:
                    if shower(text, 9000):
                        return
                except Exception:
                    logging.exception("提示活跃集合落盘失败时冒泡失败")

    def _notify_slot0_profile_unusable(self, action: str) -> bool:
        """slot0 档案不可用时"恢复/生成"被拒的可见反馈（含路径）。返回是否上了屏。

        通道按"谁能真上屏"降级：overlay 壳 / 本窗气泡 → 右下角自绘通知（沿用「系统通知」
        总开关，与 ``_notify_settings_process_busy`` 同口径）。全程只有日志 = 用户点了
        没反应，正是本轮要消灭的那类失败；系统通知被关掉时如实记一条 warning，不假称
        已经提示过。
        """
        text = f"{action} 失败：{self.slot0_profile_diagnosis()}"
        for target in (getattr(self, "_overlay_shell", None),
                       getattr(getattr(self, "instance", None), "win", None)):
            shower = getattr(target, "show_bubble", None)
            if callable(shower):
                try:
                    if shower(text, 9000):
                        return True
                except Exception:
                    logging.exception("提示 slot0 档案不可用时冒泡失败")
        if not bool(self.config.get("system_notifications_enabled", True)):
            logging.warning("slot0 档案不可用，且系统通知已关闭，无法可见提示：%s", text)
            return False
        notify = getattr(self, "system_notify", None)
        if callable(notify):
            try:
                notify("无法恢复桌宠", text)
                return True
            except Exception:
                logging.exception("提示 slot0 档案不可用时发通知失败")
        logging.warning("slot0 档案不可用：%s", text)
        return False

    @property
    def enable_chat(self) -> bool:
        """进程级单源（E2/REVIEW_batch51）：窗口经 PetInstance.enable_chat 转发。"""
        return self._enable_chat and not getattr(self, "_exit_started", False)

    @property
    def chat_build_capable(self) -> bool:
        """构建变体是否带 AI 聊天（不含功能模块闸）：harness 等按它判出场。"""
        return self._chat_build_capable

    @enable_chat.setter
    def enable_chat(self, value):
        self._enable_chat = bool(value)

    @property
    def slot_id(self) -> int | None:
        """主窗 slot（E2：主窗实例 slot_id 为权威，本属性只读转发）。"""
        inst = getattr(self, 'instance', None)
        if inst is not None and getattr(inst, 'slot_id', None) is not None:
            return inst.slot_id
        return self._slot_id

    @property
    def instances(self) -> list[PetInstance]:
        return self._instances

    # --- 进程级功能（todo 提醒等）的鸭式访问器：转发到主窗实例 ---
    @property
    def win(self):
        """主窗窗口；overlay 拓扑下退回 sprite 壳（PetWindow 形的呈现宿主）。

        三个进程级提醒服务（TodoReminderService / VoiceChimeService /
        FestivalReminderService）经 ``app.win`` 取气泡锚点，只读
        ``show_bubble`` / ``isVisible`` / ``cfg`` / ``_speech_bubble`` /
        ``visible_content_rect`` / ``scale``——OverlayShell 逐条提供同契约
        （见 overlay_shell「PetWindow 形宿主面」段），故 overlay 拓扑
        （``instance.win`` 恒 None）下退回壳；不退回则三条提醒全部落到系统通知
        （报时/节日还不过 system_notifications_enabled 门）。

        legacy 拓扑 ``_overlay_shell`` 为 None → 恒返回 PetWindow，逐位不变。
        """
        inst = getattr(self, 'instance', None)
        win = inst.win if inst is not None else None
        if win is not None:
            return win
        overlay = getattr(self, '_overlay_shell', None)
        if overlay is not None:
            return overlay
        if not hasattr(self, '_empty_pet_host'):
            self._empty_pet_host = _EmptyPetHost(self)
        return self._empty_pet_host

    @win.setter
    def win(self, value) -> None:
        """Legacy compatibility setter routed to the primary instance."""
        inst = getattr(self, 'instance', None)
        if inst is not None:
            inst.win = value

    @property
    def modern_settings_dialog(self):
        """转发主窗实例的设置对话框引用（TodoReminderService 气泡抑制判定用）。"""
        inst = getattr(self, 'instance', None)
        return getattr(inst, 'modern_settings_dialog', None) if inst is not None else None

    @property
    def chat_settings_dialog(self):
        """转发主窗实例的对话设置引用（TodoReminderService 气泡抑制判定用）。"""
        inst = getattr(self, 'instance', None)
        return getattr(inst, 'chat_settings_dialog', None) if inst is not None else None

    # ------------------------------------------------------------ DSH 联动门
    def _dsh_tracker_wanted(self) -> bool:
        """DSH 联动的功能门：``agent_link`` 模块激活 ∧ ``agent_link.dsh``（默认关）。

        联动开启时桥接插件才安装（``DshMonitor.install_bridge``，关联动即卸载）、
        DshMonitor（桥目录唯一读方：信号分派 + dsh_state 收敛器共用一份解析）
        才由 ``AgentLinkManager.apply_config`` 拉起；联动没开时它 3s 探端口、
        1.5s 读桥目录全是空转。本方法是该门的单一口径，harness 自启/收口也复用它。

        模块激活是**外层**条件（2026-10-21 期 4c）：agent_link 模块停用时共享
        manager 压根不构造，DshMonitor 也就不存在——但这条单一口径还必须自己
        答 False，否则「模块停用」被下游读成「联动关掉了」，harness 自启/收口
        会各按各的理解走。
        """
        if not feature_activation_mod.is_active("agent_link"):
            return False
        agent_cfg = self.config.get("agent_link", {})
        return bool(agent_cfg.get("dsh", False)) if isinstance(agent_cfg, dict) else False

    @staticmethod
    def _apply_dock_icon_visible(visible: bool) -> None:
        _mac_set_dock_icon_visible(visible)

    # ------------------------------------------------------------ 启动
    def start(self) -> None:
        if not self._on_about_to_quit_connected:
            self.app.aboutToQuit.connect(self._on_about_to_quit)
            self._on_about_to_quit_connected = True
            self._quit_filter = app_exit.QuitFilter(self)
            self.app.installEventFilter(self._quit_filter)
            self.app.setProperty("petExitManaged", True)
        character_id = str(self.config.get('character', catalog.DEFAULT_CHARACTER))
        logging.info('当前形象: %s', character_id)
        # 拓扑分流（T5/4.1a + T4 Phase A）：唯一读取点是
        # overlay_shell.is_overlay_topology（显式 PET_RENDER_TOPOLOGY 优先，其次
        # 主配置 stream_capture_mode，启动时快照定死）。overlay → 单合成窗产品壳
        # 接管渲染，不建 PetWindow；**捕获模式（stream_capture_mode=true）→ 这里
        # 走 legacy 单窗 PetWindow 路径**（OBS 只能枚举真窗口），OverlayShell
        # 根本不构造 ⇒ 活跃宠清单里的多只桌宠不会自动复活（T4「重启时收拢为主
        # 宠物」），但清单本身不删（关掉捕获模式重启即回来）。
        from .overlay_shell import is_overlay_topology
        overlay_topology = is_overlay_topology()
        # 拓扑落一行日志：捕获模式"勾了但没重启"与"重启后确实切了"在用户侧
        # 只表现为窗口标题/任务栏，支持排查需要一行可 grep 的证据。
        logging.info('渲染拓扑: %s',
                     'overlay(单合成窗)' if overlay_topology else 'legacy(单窗 PetWindow)')
        if overlay_topology:
            from .overlay_shell import OverlayShell
            # 4.3 后半：把进程级共享子系统（agent_link / proactive）注入 sprite
            # 世界的壳——overlay 拓扑下 instances[].win 恒为 None，扇出目标就是
            # 这个壳（见 multi_window_shared.presentation_targets）。D0 已保证
            # overlay 拓扑下 _shared 常建；拿不到时传 None，壳内呈现面静默
            # 空转（绝不因注入缺失阻断启动）。legacy 分支逐行不变。
            shared = getattr(self, "_shared", None)
            self._overlay_shell = OverlayShell(
                self.app, self.instance,
                agent_link_manager=getattr(shared, "agent_link", None),
                proactive_watcher=getattr(shared, "proactive", None))
            # 点击自言自语的朗读走同一条音频通道（AppShell 持有，进程内唯一）；
            # overlay 拓扑没有 PetWindow 可注入（app.py:481 的 legacy 落点是
            # PetInstance._wire_window，那里用 self.shell），本类就是那个
            # AppShell，故直接取 self.speak_self_talk——写 self.shell 会
            # AttributeError（见 _precache 段同款注释）。
            self._overlay_shell.on_self_talk_speak = self.speak_self_talk
            # 动作音效的「语音在念就让路」判据（#344）：壳只持有 QApplication，
            # 拿不到本类持有的音频通道，所以把通道读取注入过去（同上一行的桥）。
            self._overlay_shell.on_audio_channel = self.audio_channel
            self._overlay_shell.start()
            selector = getattr(self._overlay_shell, "select_slot", None)
            if self._slot_id is not None and callable(selector):
                selector(self._slot_id)
            self._wire_overlay_file_interpret()
        else:
            if 0 in self._active_pet_slots:
                self._create_ui_with_character_fallback(str(self.instance.config.get(
                    'character', catalog.DEFAULT_CHARACTER)))
            else:
                self._build_empty_pet_tray()
            self._refresh_legacy_profile_if_changed()
        # 批5.2a：进程级共享全屏 watcher 在主窗就绪后启动（自省任一窗是否需要，
        # 无需窗——环则空转）；flag 关时 _shared 为 None，no-op。
        if self._shared is not None:
            self._shared.start()
        self._install_macos_dock_menu()
        self._sync_dynamic_island()
        self.instance._apply_spawn_offset()
        self._apply_balance_timer()
        self._sync_todo_service()
        self._sync_scheduler_service()
        # 先同步节日服务：报时服务在 start() 里会立刻 tick 一次，那一刻就需要能问到
        # "本分钟是否让位"。顺序反了会出现"报时先响、节日后响"从而两者都出声。
        self._sync_festival_service()
        self._sync_chime_service()
        # 每日一签：**启动就同步**，让「抽签中...」与今天那段签文在后台先合好。
        # 挂在点击那一刻已经晚了一拍——实测她点下去之后 1.2 秒合成才完成，
        # 那 1.2 秒就是她说的"合成还是太慢"。必须排在 _sync_chime_service 之后：
        # 预合成要用报时服务那条音频通道。
        self._sync_divination_service()
        # 设置页进程隔离：启动即装 config 目录 watcher，独立设置进程落盘后由它
        # 合并进运行期（开关关闭时不装，完全走旧路径）。
        self._install_config_watcher()
        QTimer.singleShot(3500, self.instance._check_autostart_wanted)
        QTimer.singleShot(4000, self._maybe_autostart_harness)
        # 启动时补一次：点击动画绑定对话框不走设置页保存信号，改动要等下次启动才被
        # 发现（合成一句约 20 秒，放晚一点，别和首帧/动画预热抢资源）。
        QTimer.singleShot(9000, self._precache_self_talk_voice_on_start)
        # issue #111：会话结束（Windows 关机/注销）探测器。必须在窗口就绪后安装
        # ——它要在关机窗口期到来**之前**就位，才能抢在会话拆除前关掉 ffmpeg
        # 派生（否则系统会弹 0xc0000142 阻塞关机）。
        self._install_session_watcher()
        # 全局快捷键：壳已就绪才装（分发目标是壳的三个既有入口），默认全不绑。
        self._install_global_hotkeys()
        self._announce_slot0_profile_problem()

    def _announce_slot0_profile_problem(self) -> None:
        """slot0 档案降级后的**可见**告知（含文件路径与恢复动作）。

        静默降级比硬失败更危险：用户看到的是"我的主桌宠不见了"，只会以为坏了或丢了设置。
        这里在窗口/托盘就绪之后把诊断说出来，并点名"生成 / 恢复 slot0"这条显式入口
        （托盘与无托盘恢复窗都有）——恢复动作仍然只由用户自己做，程序不代劳、不覆盖。
        """
        diagnosis = self.slot0_profile_diagnosis()
        if not diagnosis:
            return
        overlay = getattr(self, "_overlay_shell", None)
        if overlay is not None:
            teller = getattr(overlay, "announce_slot0_profile_problem", None)
        else:
            teller = None
        if callable(teller):
            try:
                if teller(diagnosis):
                    return
            except Exception:
                logging.exception("提示 slot0 档案降级失败（overlay）")
        win = getattr(getattr(self, "instance", None), "win", None)
        shower = getattr(win, "show_bubble", None)
        if callable(shower):
            try:
                shower(f"{diagnosis}\n可用托盘/恢复窗的「生成 / 恢复 slot0」再试。",
                       9000)
                return
            except Exception:
                logging.exception("提示 slot0 档案降级失败（窗口）")
        logging.warning("slot0 档案降级提示无法上屏（无可见桌宠/托盘）：%s", diagnosis)

    def _precache_self_talk_voice_on_start(self) -> None:
        """启动后补一次台词预缓存。

        单独方法而不是塞进 lambda：Qt 槽里抛的异常在 pythonw 下只进 stderr（GUI
        程序没有控制台），表现为"什么都没发生"——本功能的第一个版本写成
        ``lambda: self.shell.…``，而 ``start()`` 属于 AppShell 自己（没有
        ``self.shell``），于是每次启动都静默 AttributeError，预缓存从未运行。
        这里显式兜住并落日志，让失败一定看得见。
        """
        try:
            self.precache_self_talk_voice("启动时")
        except Exception:
            logging.exception("启动时预缓存台词语音失败")

    def _wire_overlay_file_interpret(self) -> None:
        """overlay 拓扑的拖文件解读接线（legacy 走 ``install_file_interpreter``）。

        legacy 由 ``PetWindow.install_file_interpreter`` 注入；overlay 无 PetWindow，
        由壳作宿主（``cfg``/``show_bubble``/``show_alert``/``resolve_alert`` 同名面）。
        文件解读模块停用（含硬依赖 chat 缺失）：**不构造控制器、不接缝**——控制器
        构造即持有 ``ChatService``/``SessionStore``，真跑起来还会往 ``sessions/``
        写会话；拖文件只留吃动画与统计。
        """
        if not feature_activation_mod.is_active("file_interpret"):
            return
        try:
            from .file_interpret import FileInterpretController
            self._overlay_shell.set_file_interpret_offer(
                FileInterpretController(self._overlay_shell).offer)
        except Exception:  # noqa: BLE001 - 可选服务，缺失不阻断启动
            logging.exception("overlay: 拖文件解读接线失败")

    def _install_session_watcher(self) -> None:
        """安装会话结束探测器（幂等；实例属性强引用保活，不跨实例共享）。"""
        if getattr(self, "_session_watcher", None) is not None:
            return
        try:
            self._session_watcher = install_session_watcher(
                app=self.app, on_session_end=self._on_session_end,
                on_suspend_change=self._on_suspend_changed,
            )
        except Exception:
            logging.exception("安装会话结束探测器失败")

    def _on_session_end(self) -> None:
        """会话结束（关机/注销）：冻结各窗并停止全部 ffmpeg reader（issue #111）。

        幂等：重复的会话结束信号（WM_QUERYENDSESSION 之后又有 WM_ENDSESSION、
        Qt 的 commitDataRequest）只收口一次。

        只做正常退出路径（``_on_about_to_quit``）不做、且关机场景必需的三件事：
        关 ffmpeg spawn 闸门、冻结窗口动画（``match_shutdown``）、把各窗素材库
        里**已建的全部 clip** 一起停掉（不只是各窗当前在播的那个：圈末软停驻留
        的 clip 仍持有一个存活但空闲的 ffmpeg 进程，关机时一并收口）、留一行日志。

        刻意**不**做会话保存/写盘/槽位解锁：关机时登录会话已在拆除，那些收尾
        既非必需（多开文件锁由操作系统在进程退出时释放）又会拉长清理窗口，
        与「静默、快速、不再派生任何进程」的目标相反。
        """
        if getattr(self, "_session_end_done", False) or getattr(self, "_exit_started", False):
            return
        self._session_end_done = True
        self._mark_session_ending()
        # D4：会话结束（关机/注销）路径释放桌宠单实例进程门。与下面的
        # 「不做会话保存/写盘/槽位解锁」不冲突——本模块的释放是一次 unlink +
        # 关句柄，O(1)、不派生进程、不写盘；不显式释放则只剩"进程被拆掉后由
        # OS 回收句柄 + 下次启动按 QLockFile pid 陈旧判定接管"这条兜底链。
        self._release_overlay_gate()
        stopped = 0
        for inst in self._instances:
            win = getattr(inst, "win", None)
            match_shutdown = getattr(win, "match_shutdown", None)
            if callable(match_shutdown):
                try:
                    match_shutdown()
                except Exception:
                    logging.exception("会话结束时冻结窗口失败")
            lib = getattr(win, "lib", None)
            stop_all = getattr(lib, "stop_all_clips", None)
            if callable(stop_all):
                try:
                    stop_all()
                    stopped += 1
                except Exception:
                    logging.exception("会话结束时停止素材库 clip 失败")
        logging.info(
            "会话结束：已停止全部 ffmpeg reader（%d 个素材库收口），进入静默退出", stopped,
        )
        # 游戏帧率采集同样是进程级资源（采集子进程 + 它那场独占 ETW 会话），会话结束
        # 必须一并收口——否则桌宠随注销被拆掉时，那场会话与采集进程会留在系统里。
        # ``terminate_session=False``：这条路径不派生任何进程（issue #111：关机窗口期
        # CreateProcess 出来的进程在 DLL 初始化阶段失败，弹出阻塞关机的对话框），
        # 所以只做有界硬停、不发官方终止命令。
        self._teardown_fps_capture(terminate_session=False)

    def _release_overlay_gate(self) -> None:
        """释放桌宠单实例进程门（D4；幂等，未注入门时 no-op）。"""
        gate = getattr(self, "_overlay_gate", None)
        if gate is None:
            return
        try:
            gate.release()
        except Exception:
            logging.exception("释放桌宠单实例进程门失败")

    def _teardown_fps_capture(self, *, terminate_session: bool) -> None:
        """进程级收口游戏帧率采集（有界、幂等、**只动我们自己的会话**）。

        为什么必须在 ``aboutToQuit`` / 会话结束这一层收口：岛的 ``closeEvent`` 与
        岛的 ``aboutToQuit`` 槽只做**退订**（``FpsSlot.release`` → ``unsubscribe``），
        而退出线程是 daemon、收口是**非阻塞**的——解释器可能在采集子进程的收口途中
        就退出了，于是留下"采集进程 + 它那场独占 ETW 会话"。这里补上那一步有界收口
        （``FpsHub.close``：停线程 → 停会话 → 有界 join），并且**只在进程级退出**
        调用：正常交互（隐藏岛 / 换目标 / 关一只宠）走的仍是各岛的非阻塞路径，
        不会被这里的等待吊住。

        只操作**我们自己的**那场会话：会话名进程内唯一（``game_fps.new_session_name``），
        终止走官方 ``--terminate_existing_session`` 指名停它——本模块永不使用
        ``--stop_existing_session``（那是停别人的采集会话）。多宠共用一个宿主，
        所以这里的收口对"全部退出"是恰好一次。

        ``terminate_session``：正常退出（托盘退出 / 关最后一窗）为真——那条路径允许
        派生终止命令，它是唯一能由我们保证释放 ETW 会话的方式；关机/注销为假——那条
        路径的纪律是"静默、快速、不再派生任何进程"（issue #111），只做有界硬停。
        """
        try:
            from .island import fps as island_fps_mod
        except ImportError:  # pragma: no cover - 纯桌宠变体没有岛模块
            return
        try:
            island_fps_mod.reset_shared_hub(terminate_session=terminate_session)
        except Exception:
            # 退出收口是尽力而为：任何一个子系统的失败都不许挡住后面的收尾。
            logging.exception("退出时收口游戏帧率采集失败")

    def _mark_session_ending(self) -> None:
        """置位进程级 ffmpeg spawn 闸门（webm_clip.set_session_ending）。

        覆盖「已进入退出流程、但原生 WM_QUERYENDSESSION 未被观测到」的路径
        （如托盘退出、Qt aboutToQuit、测试直接调收口）。
        """
        # 退出标记与闸门同源（R3-gemini P1）：只走 aboutToQuit 置位会漏掉
        # 会话结束观察路径（:2042），在途 autostart worker 会无视退出继续拉起。
        self._quitting = True
        try:
            webm_clip_mod.set_session_ending(True)
        except Exception:
            logging.exception("置位会话结束闸门失败")


    def _create_ui_with_character_fallback(self, character_id: str) -> None:
        """启动路径创建主窗；配置记住的角色素材目录已被删/搬走（如 DLC 卸载）
        时回退默认角色重试一次，而不是直接弹错退出。默认角色也缺素材则照常
        抛出，由上层弹启动错误。"""
        try:
            self.instance._create_ui(character_id)
        except FileNotFoundError:
            if character_id == catalog.DEFAULT_CHARACTER:
                raise
            logging.warning('角色 %s 素材缺失，回退默认角色 %s', character_id, catalog.DEFAULT_CHARACTER)
            character_id = catalog.DEFAULT_CHARACTER
            self.config.set('character', character_id)
            self.instance._create_ui(character_id)

    def _maybe_autostart_harness(self) -> None:
        """「随桌宠启动 dsh 服务」：主窗就绪后按 ``harness_launch_target`` 拉起。

        目标 auto/service 都是**只拉起 dsh 服务**：全程静默（CREATE_NO_WINDOW
        隐藏控制台 + open_browser=False，不开浏览器、不开界面、无弹窗）——自启的
        本意就是把服务准备好，要界面得用户显式选 web/desktop 目标（菜单里点哪项
        起哪项）。目标是 desktop 时直接打开桌面端应用（用户的主力应用，桌宠退出
        **不会**关它）；auto 已不再解析成 desktop（2026-10 语义收紧：否则每次
        桌宠启动都会把整个桌面端 GUI 拉起来）。

        「本机已有实例」的判定交给 ``launch_harness`` 自己做：它同时会看 web
        端口候选与桌面端单实例；在这里按 web 端口提前 return，会把用户选的
        桌面端目标一起挡掉（桌面端根本不上那个端口）。

        机器级语义：仅主窗就绪时调度一次（进程内新窗不重复触发）。

        门控见 ``_harness_autostart_wanted``（本批收紧：DSH 联动没开不拉）。
        注：``launch_harness`` 本身不带门——菜单「启动 dsh web 界面 / 启动桌面端
        界面」是用户明示动作，必须照常可用。
        """
        if not self._harness_autostart_wanted():
            return

        def _run() -> None:
            try:
                from . import harness_launcher as harness_mod
                # 拉起窗口期竞态（审查缺口 G4）：慢探测期间联动可能已被关掉，
                # 门必须在每个耗时步骤后重核，而不是只在调度时查一次。
                # 正常退出同理（R2 第五缺口）：退出标记置位后绝不再拉起。
                if getattr(self, "_quitting", False):
                    return
                if not self._harness_autostart_wanted():
                    return
                harness_mod.launch_harness(
                    open_browser=False,
                    target=str(self.config.get("harness_launch_target", "auto")),
                    # 探测期间一切「用户已经不想要了」的状态都要能中止拉起：
                    # 退出/会话结束之外，还要算上开关或联动被关——desktop 目标下
                    # 这一步的代价是弹出一个用户刚说不想要的 GUI 窗口。
                    cancel_check=lambda: (
                        getattr(self, "_quitting", False)
                        or getattr(self, "_session_end_done", False)
                        or not self._harness_autostart_wanted()
                    ),
                )
                if getattr(self, "_session_end_done", False):
                    # 关机/注销窗口：只标记不补偿——补偿收口会派生 PowerShell/
                    # taskkill，撞 issue #111「静默、快速、不再派生」纪律（ds/sol R3）
                    return
                if not self._harness_autostart_wanted() or getattr(self, "_quitting", False):
                    # 拉起刚完成联动就被关/进程在退出：立刻收口，不留「关了还在跑」
                    harness_mod.stop_self_launched_harness()
            except Exception:
                logging.exception("随桌宠自动拉起 dsh 服务失败")

        threading.Thread(target=_run, daemon=True, name="pet-harness-autostart").start()

    def _harness_autostart_wanted(self) -> bool:
        """「随桌宠启动 dsh 服务」的功能门：三个条件同时成立才自动拉起。

        1. ``system_tools`` 模块激活（2026-10-21 起替换 enable_chat 的历史误绑）；
        2. 用户显式开了 ``harness_autostart``；
        3. **DSH 联动确实启用**（``agent_link.dsh``，复用 ``_dsh_tracker_wanted``
           这个单一口径）。

        第 3 条是本批的收紧。dsh web 的真实消费者只有 DSH 联动这一条管线：
        桥接插件只在开启联动时安装（关闭时卸载）、``DshMonitor``（桥目录唯一
        读方，状态收敛也并入了它）只在联动开启时运行——联动没开时它没有任何
        消费者，只是一个常驻的 node.exe（实机 41.9MB）。旧口径只看前两条，
        于是"联动全关 + 开了自启"的用户白烧一份内存。

        复用 ``_dsh_tracker_wanted`` 而不是就地再读一遍 config：同一个功能门在两处
        各自实现，早晚会漂移（监视器跟联动走、服务不跟）。
        """
        # harness 属系统工具模块（历史误绑 enable_chat：chat 模块一关它跟着消失，
        # 但 dsh 服务管理与 AI 对话无关）。模块关了绝不自启外部服务。
        if not feature_activation_mod.is_active("system_tools"):
            return False
        if not bool(self.config.get("harness_autostart", False)):
            return False
        return self._dsh_tracker_wanted()

    def _stop_harness_if_still_unwanted(self) -> None:
        """G2 异步收口的门复核：窗口期内联动又被打开，则作废本次收口。

        联动关闭触发的收口是 daemon 线程：PowerShell 反查 + taskkill 有秒级
        延迟，期间用户可能已把联动重新打开——裸调 ``_stop_self_launched_harness``
        会把用户刚恢复的服务杀掉（ds/sol R2 发现的反向竞态）。线程入口先复核。

        **诚实残余（ds/sol R3）**：本复核只覆盖「派发 → 线程入口」一段；
        复核通过后收口慢操作（命令行反查 ~0.7s 上限 10s、taskkill 上限 15s）
        期间重开联动不在防护内——服务会被停一次，且不会自动重拉（自启只在
        主窗就绪时调度一次），用户可从菜单手动启动。把复核嵌进逐 pid 的
        收口循环属于另一次设计变更，本批不夹带。
        """
        if getattr(self, "_session_end_done", False):
            # 关机/注销窗口：纪律是静默、快速、不再派生任何进程操作
            # （与主退出收口的跳过语义一致，ds/sol R3）
            return
        if self._dsh_tracker_wanted():
            return
        self._stop_self_launched_harness()

    def _stop_self_launched_harness(self) -> list[int]:
        """收掉本进程自拉起的 dsh web，返回被终止的 pid（见 harness_launcher 归属收口）。

        只认自拉起登记表 + 终止前命令行复核：用户自己在终端跑着的实例不在表中，
        永远不受影响。这是**无确认**的收口路径（退出 / 联动关闭），宁可漏杀。
        """
        try:
            from . import harness_launcher as harness_mod
            return harness_mod.stop_self_launched_harness()
        except Exception:
            logging.exception("停止自拉起的 dsh 服务失败")
            return []

    # ------------------------------------------------------------ 退出收口
    def _on_about_to_quit(self) -> None:
        host = getattr(self, "_schedule_host_bridge", None) or getattr(self, "_schedule_host_operations", None)
        if host is not None:
            app_exit.run_step("关闭定时宿主请求", host.shutdown)
        app_exit.close_application(self)

    def _flush_chat_memory_hits(self) -> None:
        """退出前冲刷对话记忆命中队列（L2）：带总超时，失败只记日志。

        dream 调度器挂在同一处收口（SPEC-v2c-dream §6.4 / M6）：``stop(timeout)``
        是**等待上限**，不是「写必完成」的承诺——等待期内已进入事务的 run 会把那
        一次原子写做完；超时后进程照常退出，最坏结果是「本次 run 未落盘」
        （快照的 ``after_digest`` 与盘上不一致 ⟹ ``undo`` 报无需撤销，
        ``state.last_run_at`` 不推进，下一次 run 重新来过）。
        """
        scheduler = getattr(self, "_dream_scheduler", None)
        if scheduler is not None:
            try:
                scheduler.stop(timeout=2.0)
            except Exception:
                logging.exception("退出时停止记忆整理调度器失败")
        try:
            from .chat.memory import flush_pending_hits
        except ImportError:
            return  # 纯桌宠构建没有 chat 模块
        try:
            flush_pending_hits(timeout=2.0)
        except Exception:
            logging.exception("退出时冲刷对话记忆命中失败")

    @classmethod
    def _shutdown_live_for_tests(cls) -> None:
        """收口测试直接创建、未走 aboutToQuit 的 AppShell（对齐 agent_link 同族防线）。

        只做 Qt 生命周期释放，不改业务状态：
        - 停 dream 整理调度常驻线程与待办提醒服务定时器（其 ``_app`` 反向强引用 shell，且无主 QTimer 的
          timeout 连接从 Qt C++ 侧强引用住整个对象图，Python gc 回收不掉）；
        - 共享子系统经 ``SharedSubsystems._shutdown_live_for_tests`` 收口；
        - 断开 shell → app 的 aboutToQuit 连接并释放反向引用；
        - 停灵动岛碰撞体定时器并注销全局聊天订阅（同生产收口口径）；
        - 复位**游戏帧率的进程级退出闸门**：测试直接调 ``_on_about_to_quit`` /
          ``_on_session_end``（没走真实进程退出）会把它置位，而它在同一进程里是
          一次性的——不复位，后面任何一个用例都再也建不出采集宿主。

        不做 ``_on_about_to_quit`` 的退出语义（保存位置/永久关闭写盘 worker）：
        那是「全部退出」，测试收口不得触发。
        """
        try:
            from .island import fps as _island_fps

            _island_fps._clear_exit_latch_for_tests()
        except Exception:  # pragma: no cover - 纯桌宠变体没有岛模块
            logging.debug("测试收口复位帧率退出闸门失败", exc_info=True)
        for shell in tuple(_LIVE_SHELLS):
            try:
                service = getattr(shell, "todo_service", None)
                if service is not None:
                    try:
                        service.stop()
                    except Exception:
                        logging.debug("测试收口待办服务失败", exc_info=True)
                    shell.todo_service = None
                scheduler = getattr(shell, "_dream_scheduler", None)
                if scheduler is not None:
                    try:
                        scheduler.stop(timeout=1.0)
                    except Exception:
                        logging.debug("测试收口 dream 调度器失败", exc_info=True)
                if getattr(shell, "_shared", None) is not None:
                    shell._shared.stop_all()
                # 全局热键是**系统级**注册：测试里直接 start() 过的壳不摘，注册会活到
                # 进程结束（后面的用例、甚至开发机上真热键都会被它占着）。
                hotkeys = getattr(shell, "_hotkeys", None)
                if hotkeys is not None:
                    try:
                        hotkeys.uninstall()
                    except Exception:
                        logging.debug("测试收口注销全局快捷键失败", exc_info=True)
                    shell._hotkeys = None
                service = getattr(shell, "voice_chime_service", None)
                if service is not None:
                    try:
                        service.stop()
                    except Exception:
                        logging.debug("测试收口语音报时服务失败", exc_info=True)
                    shell.voice_chime_service = None
                service = getattr(shell, "festival_service", None)
                if service is not None:
                    try:
                        service.stop()
                    except Exception:
                        logging.debug("测试收口节日提醒服务失败", exc_info=True)
                    shell.festival_service = None
                if getattr(shell, "instance", None) is not None:
                    win = getattr(shell.instance, "win", None)
                    lib = getattr(win, "lib", None)
                    if lib is not None:
                        lib.pause_warm()
                if getattr(shell, "_on_about_to_quit_connected", False):
                    try:
                        shell.app.aboutToQuit.disconnect(shell._on_about_to_quit)
                    except (RuntimeError, TypeError):
                        pass
                    shell.app.removeEventFilter(shell._quit_filter)
                    shell._quit_filter.deleteLater()
                    shell.app.setProperty("petExitManaged", False)
                    shell._on_about_to_quit_connected = False
                # 灵动岛碰撞体 30Hz 定时器与全局聊天订阅（同生产收口口径，
                # 不停会在后续测试里打异常循环/阻碍 GC）
                body = getattr(shell, "island_collision", None)
                if body is not None:
                    try:
                        body.stop()
                    except Exception:
                        logging.debug("测试收口灵动岛碰撞体失败", exc_info=True)
                # 设置页进程隔离：watcher/定时器同属"无主 Qt 对象"一族，收口
                #（不停会让后续测试凭空多一条 3s 轮询，并阻碍对象图回收）。
                teardown_watcher = getattr(shell, "_teardown_config_watcher", None)
                if callable(teardown_watcher):
                    try:
                        teardown_watcher()
                    except Exception:
                        logging.debug("测试收口 config watcher 失败", exc_info=True)
                shell._settings_child_active = False
                try:
                    from .chat.service import ChatService as _ChatService
                    _ChatService.unregister_global_finished(shell._on_global_chat_finished)
                except Exception:
                    pass
                shell._instances = []
            except Exception:
                logging.debug("测试收口 AppShell 失败", exc_info=True)

    def _on_shared_fullscreen(self, hit: bool) -> None:
        """批5.2a：共享全屏 watcher 广播 → 扇出到各窗的 _on_fullscreen_changed。

        逐窗动态遍历（读 _instances 而非绑定某窗），任一窗退出/重建后自动忽略它。
        经窗的公开信号全屏状态回传（避开 window 私有面冻结，见 test_architecture 红线2）。
        """
        if getattr(self, "_shared", None) is None:
            return
        # 免打扰（issue #208）：全屏 = 等效免打扰的唯一来源（不另起探测）。
        # **入场先立闸、退场后结算**，两个落点都不能挪：
        # - 入场（hit=True）在隐藏各窗之前立闸，隐藏动作自身带出的呈现不会漏过门控；
        # - 退场（hit=False）必须等各窗**恢复显示之后**再结算——结束汇报经
        #   ``MultiWindowProxy`` 只投向可见窗，窗口还没回来就结算等于把攒下的
        #   提醒汇报给空气（交付确认兜底会让它下一拍重试，但正序才是常态路径）。
        # 也刻意不走下面那个按 auto_hide_fullscreen 的逐窗过滤：那是自动隐藏的
        # 开关，与 quiet_also_on_fullscreen 是两个独立偏好。
        from . import quiet_mode

        if hit:
            quiet_mode.note_fullscreen(True)
        for inst in self._instances:
            win = inst.win
            if win is None or not shiboken6.isValid(win):
                continue
            # 复审 P1-2：全屏广播按每窗配置过滤——关掉「全屏自动隐藏」的窗
            # 不得被无关广播隐藏/恢复（光标路径的每窗 gate 在窗内已有，
            # 该窗的 _on_cursor_visibility_changed 首行自过滤，无需重复）。
            if not getattr(win, "auto_hide_fullscreen", False):
                continue
            try:
                win.fullscreen_changed.emit(hit)
            except (AttributeError, RuntimeError):
                logging.exception("扇出全屏状态到窗口失败")
        if not hit:
            quiet_mode.note_fullscreen(False)

    def _on_shared_cursor(self, visibility: str) -> None:
        """批5.2a：共享光标可见性广播 → 扇出到各窗的 _on_cursor_visibility_changed。"""
        if getattr(self, "_shared", None) is None:
            return
        for inst in self._instances:
            win = inst.win
            if win is None or not shiboken6.isValid(win):
                continue
            try:
                win.cursor_visibility_changed.emit(visibility)
            except (AttributeError, RuntimeError):
                logging.exception("扇出光标状态到窗口失败")

    def _wire_shared_subsystems(self) -> None:
        """批5.2a：把新窗接入进程级共享子系统（agent_link 联动动作链分发）。

        共享 manager 在 AppShell.__init__ 已创建（此刻尚无窗，set_link_next_provider
        落入空集），新窗出现后经 proxy 重新分发；proactive 经构造参数引用同一份；
        全屏 watcher 经 _on_shared_fullscreen/_on_shared_cursor 动态遍历，无需单独连。
        """
        shared = self._shared
        if shared is None:
            return
        link = shared.agent_link
        if link is None:
            return  # agent_link 模块未激活：管理器不存在，无联动链可接
        try:
            shared.proxy.set_link_next_provider(link._next_busy_anim)
        except (AttributeError, RuntimeError):
            logging.exception("把窗口接入共享 Agent 联动链失败")

    def show_weather(self, parent=None) -> None:
        """「查看天气」：后台取当前城市天气并在桌宠气泡报出。

        与 ``show_balance`` 同口径：``parent`` 是气泡宿主（旧版拓扑是 PetWindow、
        overlay 拓扑是壳）；服务懒创建、进程级单例（多窗共用）。
        """
        if not feature_activation_mod.is_active("weather"):
            # 模块未激活：菜单层已投影过滤，这里是绕过菜单直达回调的兜底
            # （旧布局残留/外部触发），不建服务、不起网络线程。
            logging.info("天气模块未激活，忽略「查看天气」请求")
            return
        from .weather.service import WeatherService

        if self._weather_service is None:
            self._weather_service = WeatherService(self)
        self._weather_service.show_weather(parent)

    # ------------------------------------------------------------ 更新
    def check_update(self, parent=None) -> None:
        # 重入防护（审查 GLM-L3）：连点不应起多个检查线程/叠气泡
        if getattr(self, "_update_checking", False):
            return
        self._update_checking = True
        target = parent or (self.instance.win if self.instance is not None else None)
        if target is not None:
            target.show_bubble("正在检查更新…", duration_ms=6000)
        bridge = _UpdateBridge(target, owner=self)
        self._update_bridge = bridge
        # 完成后放行下一次检查（无论成败）
        bridge.done.connect(lambda *_: setattr(self, "_update_checking", False))

        def worker() -> None:
            try:
                release = updater.latest_release()
            except Exception as exc:
                # 后台线程异常必须收口回 GUI，否则更新提示永远停在
                # 「正在检查更新」（审查 P1-01）
                logging.debug("检查更新失败", exc_info=True)
                bridge.done.emit(False, str(exc))  # 前缀由 _UpdateBridge._show 统一加
                return
            bridge.done.emit(bool(release), release or "无法连接更新服务，请稍后重试。")

        threading.Thread(target=worker, daemon=True, name="pet-update-check").start()

    # ------------------------------------------------------------ 生小肥鱼 / 多窗
    def _create_spawned_instance(self, config, *, enable_chat, slot_id, spawn_offset) -> PetInstance:
        return PetInstance(self, config, enable_chat=enable_chat,
                           slot_id=slot_id, spawn_offset=spawn_offset)

    @staticmethod
    def _show_spawn_error(title: str, message: str) -> None:
        _show_startup_error(title, message)

    def _settings_window_releasable(self, instance: PetInstance) -> bool:
        """不可逆收口**之前**：把这张窗的进程内设置页过一遍关闭闸门。

        True = 可以继续收口（没有设置页，或它已经关掉）；False = 用户在失败框里选了
        「继续编辑」，调用方必须**整次取消**这次关闭请求，一个资源都不许动。

        为什么必须在收口之前做（ops P3-c）：设置页的关闭闸门在保存失败时会弹框，用户选
        「继续编辑」时 ``close()`` 被 ignore。等收口流程走到 ``_close_instance_subwindows``
        才发现就晚了——那时位置已存、预热已停、Agent 已关、会话写盘 worker 已关，父窗随即
        销毁，草稿窗成孤儿跟着消失（那里也**没法**在中途安全退出：留下的是半死的宠物）。

        只认 ``modern_settings_dialog``（有保存闸门的那一个）；ChatSettingsDialog 的
        closeEvent 没有闸门，仍由 ``_close_instance_subwindows`` 收。
        """
        dialog = getattr(instance, "modern_settings_dialog", None)
        if dialog is None:
            return True
        try:
            closed = dialog.close()
        except Exception:
            # C++ 对象已经没了（WA_DeleteOnClose 之后又被回收）：没有草稿可保护。
            logging.exception("退出前关闭进程内设置页失败")
            return True
        if isinstance(closed, bool):
            return closed
        # 老替身/桩：close() 没有返回值，退回可见性判据（隐藏的窗口不可能有用户草稿）。
        visible = getattr(dialog, "isVisible", None)
        return not (callable(visible) and bool(visible()))

    def _release_settings_windows(self) -> bool:
        """所有窗的进程内设置页过一遍关闭闸门；False = 调用方必须取消这次退出。"""
        for instance in list(getattr(self, "_instances", None) or ()):
            if not self._settings_window_releasable(instance):
                return False
        return True

    def request_app_quit(self) -> None:
        """托盘/恢复窗的「退出应用」：进程内设置页先过关闭闸门，用户要留在设置里就取消整次退出。

        只接**用户显式**的退出入口（托盘「退出」/「退出应用」、恢复窗按钮）。OS 强制会话
        结束与程序内其它 ``app.quit()`` 不走这里：Qt Quit 事件与 ``aboutToQuit`` 的兜底
        路径保持既有语义——**不弹任何阻塞对话框**、照旧收口（见 docs/ISSUE-111-*）。
        """
        if getattr(self, "_exit_started", False):
            return
        if not self._release_settings_windows():
            logging.info("退出应用：用户留在设置页里继续改，本次退出取消")
            return
        self.app.quit()

    def open_todo_panel(self) -> None:
        """打开待办管理面板（非模态单例；条目增删改即时落盘）。"""
        if not feature_activation_mod.is_active("todo"):
            # 模块未激活：菜单层已投影过滤，这里是绕过菜单直达回调的兜底
            # （旧布局残留 / 通知点击回跳 / 外部触发）。面板一开就会懒创建
            # 服务并把 30s tick 跑起来，所以闸必须在懒创建之前。
            logging.info("待办模块未激活，忽略「待办提醒」请求")
            return
        from .todo.panel import TodoPanelDialog

        # Phase 1：即使总开关关闭，用户主动打开面板也需要服务对象（懒创建）。
        self._ensure_todo_service()
        if self.todo_panel is None:
            # parent 必须是 QWidget：overlay 拓扑下 self.win 是 sprite 壳（QObject），
            # 直接当 parent 会在 QDialog 构造期 TypeError。
            parent = self.win
            dialog = TodoPanelDialog(
                self, parent=parent if isinstance(parent, QWidget) else None)
            # 已是「关闭即销毁」形态（不必再改）：探针实测关窗后存活控件回到 0、
            # 槽位清空、重开是新对象且不残留 pet 分配（
            # .scratch/chat-window-close/probe_window_lifetime.py）。
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dialog.finished.connect(self._todo_panel_finished)
            self.todo_panel = dialog
        # 展示走主窗实例的 _present_dialog（复用其置顶/聚焦与防重入逻辑）
        inst = self.instance
        if inst is not None:
            inst._present_dialog(self.todo_panel)
        else:
            self.todo_panel.show()

    def _todo_panel_finished(self, _result: int) -> None:
        self.todo_panel = None

    # ------------------------------------------------------------ 定时任务面板（v3）
    def open_scheduler_panel(self) -> None:
        """打开定时任务面板（非模态单例；开关/暂停/取消都在这一个面上）。

        面板打开本身**不**把调度器"跑起来"：`scheduler_enabled=False` 时它只显示空列表与
        诚实边界（"应用不在运行时不会触发"），用户勾上开关才真正启动内核。
        """
        from .scheduler.panel import SchedulerPanel

        service = self._ensure_scheduler_service()
        if service is None:
            logging.warning("定时任务面板：调度器不可用（配置目录缺失），忽略打开请求")
            return
        if self.scheduler_panel is None:
            parent = self.win
            dialog = SchedulerPanel(
                service,
                config=self.config,
                parent=parent if isinstance(parent, QWidget) else None,
            )
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dialog.finished.connect(self._scheduler_panel_finished)
            self.scheduler_panel = dialog
        elif hasattr(self.scheduler_panel, "refresh"):
            self.scheduler_panel.refresh()
        inst = self.instance
        if inst is not None:
            inst._present_dialog(self.scheduler_panel)
        else:
            self.scheduler_panel.show()

    def _scheduler_panel_finished(self, _result: int) -> None:
        self.scheduler_panel = None
        # 面板关掉后若总开关仍关着，顺手释放服务对象（零常驻 timer）。
        if not self._scheduler_wanted():
            self._sync_scheduler_service()

    def open_network_info(self) -> None:
        """打开「网络信息」弹窗（非模态单例；数据只在打开时取一次，不轮询）。"""
        from .network_info_dialog import NetworkInfoDialog

        dialog = getattr(self, "network_info_dialog", None)
        if dialog is not None and not shiboken6.isValid(dialog):
            # 已销毁但收口信号还没到（或父宠物先走一步带走子窗）：先清掉再新建，
            # 否则复用路径会在死对象上抛 "Internal C++ object already deleted"。
            dialog = None
            self.network_info_dialog = None
        if dialog is None:
            # parent 必须是 QWidget：overlay 拓扑下 self.win 是 sprite 壳（QObject），
            # 直接当 parent 会在 QDialog 构造期 TypeError（同待办面板）。
            parent = self.win
            dialog = NetworkInfoDialog(parent if isinstance(parent, QWidget) else None)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dialog.finished.connect(self._network_info_finished)
            # 父窗销毁（或任何 C++ 侧析构）不一定发 finished，但一定会发 destroyed：
            # 用带对象身份的收口兜住，避免单例长期指向失效对象。
            dialog.destroyed.connect(
                lambda *_args, owner=self, target=dialog:
                    owner._network_info_destroyed(target))
            self.network_info_dialog = dialog
        inst = self.instance
        if inst is not None:
            inst._present_dialog(dialog)
        else:
            dialog.show()

    def _network_info_finished(self, _result: int) -> None:
        """正常关闭（关窗即释放单例；必要时由 destroyed 再兜一次）。"""
        self.network_info_dialog = None

    def _network_info_destroyed(self, dialog) -> None:
        """窗口被销毁时收口单例；**只认当前持有的那一个**。

        身份核对不可省：旧窗的 destroyed 可能晚于新窗创建（先销毁、再点菜单开新窗），
        无脑清空会把新实例一起丢掉，之后每次点击都新建一个窗口。
        """
        if getattr(self, "network_info_dialog", None) is dialog:
            self.network_info_dialog = None

    def trigger_voice_chime_now(self, text: str = "") -> None:
        """手动报时：设置页试听入口与菜单编排加回的「立即报时」共用（该菜单项默认隐藏）。

        无论报时总开关是否开启都会执行（试听/手动触发语义），服务懒创建。
        """
        service = self._ensure_chime_service()
        service.say_now(text=text)

    def _toggle_flag(self, key: str, sync) -> None:
        """布尔开关的统一实现：翻转配置 → 落盘 → 同步服务启停。

        语音报时/节日提醒两个开关此前逐字同构（读旧值取反、save、调各自的
        `_sync_*_service`），这里收成一处；读旧值的口径（`bool(get(...))`
        后取反）与落盘时机逐点不变。
        """
        self.config.set(key, not bool(self.config.get(key, False)))
        self.config.save()
        sync()

    def toggle_voice_chime(self) -> None:
        """「启用/关闭语音报时」开关（默认隐藏、菜单编辑器可加回）：翻转配置并同步服务启停。"""
        self._toggle_flag("voice_chime_enabled", self._sync_chime_service)

    def trigger_festival_now(self) -> None:
        """手动提醒「今日节日」：设置页「立即试听」与菜单编排加回的「今日节日」共用（该菜单项默认隐藏）。

        与语音报时的手动触发同语义——**无视总开关**，服务懒创建；当天没有
        节日/节气时给出明确文案，不做静默无反应。
        """
        if not feature_activation_mod.is_active("festival"):
            # 本入口明确**绕过提醒总开关**（试听语义），所以模块闸必须单独在这里：
            # 否则模块停用后菜单/设置页试听/独立设置进程三条路都能把服务与整套
            # 文案表（2.95MB）拉起来。
            logging.info("节日模块未激活，忽略「今日节日」请求")
            return
        service = self._ensure_festival_service()
        service.remind_now()

    def toggle_festival_reminder(self) -> None:
        """「启用/关闭节日提醒」开关（默认隐藏、菜单编辑器可加回）：翻转配置并同步服务启停。"""
        self._toggle_flag("festival_reminder_enabled", self._sync_festival_service)

    def trigger_divination_draw(self) -> None:
        """菜单「抽支签」：出当天的签（当天再点显示同一支）。

        关掉总开关时**不做静默无反应**——明确告诉用户去哪儿打开（天气那条同口径）。
        """
        if not feature_activation_mod.is_active("divination"):
            # 模块未激活：菜单层已投影过滤，这里是绕过菜单直达回调的兜底
            # （旧布局残留 / overlay 门面 / 外部触发）。本方法会**懒创建**服务并
            # apply_config()，闸必须在这之前，否则调一次就把服务与定时器复活了。
            logging.info("抽签模块未激活，忽略「抽支签」请求")
            return
        service = self._ensure_divination_service()
        service.apply_config()
        if service.draw_now() is None:
            win = getattr(self, "win", None)
            if win is not None:
                try:
                    win.show_bubble("每日一签已关闭 · 设置 → 互动 · 趣味 里打开", duration_ms=6000)
                except Exception:
                    logging.exception("抽签关闭提示气泡失败")

    def divination_hint_on_interaction(self) -> None:
        """用户点了桌宠：当天还没看签时冒一行提示（服务内部判开关与是否已抽）。"""
        service = getattr(self, "divination_service", None)
        if service is None:
            return
        try:
            service.hint_on_interaction()
        except Exception:
            logging.exception("抽签提示失败")

    def system_notify(self, title: str, message: str, *, on_click=None, duration_ms: int = 5000) -> None:
        """Show a bottom-right desktop notification (self-drawn, tray-independent)."""
        self._prune_toasts()
        toast = DesktopNotification(
            str(title),
            str(message),
            on_click=on_click,
            duration_ms=int(duration_ms),
        )
        self._toast_windows.append(toast)
        toast.destroyed.connect(lambda _obj=None: self._prune_toasts())
        toast.show()
        position_stack(self._toast_windows)

    def _prune_toasts(self) -> None:
        self._toast_windows = [
            w for w in self._toast_windows
            if not (hasattr(w, "is_closed") and w.is_closed())
        ]
        position_stack(self._toast_windows)

def _default_xcb_platform_on_wayland() -> None:
    """Linux Wayland 会话下把 Qt 平台插件默认设为 xcb（XWayland）。

    Wayland 协议不允许客户端自行移动顶层窗口，桌宠拖动依赖的
    QWidget.move() 会被合成器静默忽略（表现为无法拖动）；透明无边框
    窗口在原生 wayland 插件下还存在重绘残留（拖影）。须在创建
    QApplication 之前调用。用户显式设置 QT_QPA_PLATFORM 时尊重其选择。
    """
    if not platform_facts.is_linux():
        return
    if "QT_QPA_PLATFORM" in os.environ:
        return
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
        os.environ["QT_QPA_PLATFORM"] = "xcb"


def _configure_linux_fcitx_input_method() -> None:
    """为 PySide6 冻结版选择与内置 Qt ABI 兼容的 Fcitx 输入法前端。"""
    # Linux 成品随包携带按 PySide6 Qt ABI 编译的 Fcitx 插件；未指定时默认选中 fcitx 上下文。
    if not platform_facts.is_linux():
        return
    if os.environ.get("XMODIFIERS", "").strip() != "@im=fcitx":
        return
    if not os.environ.get("QT_IM_MODULE", "").strip():
        os.environ["QT_IM_MODULE"] = "fcitx"


# Historical public name retained for integrations and older tests.
PetApp = AppShell


def main(argv: list[str] | None = None, enable_chat: bool = True) -> int:
    # 进程级纪律，必须是第一条：GIL 切换间隔要在任何工作线程起来之前设好一次
    # （落点理由与实测见 pet/gil_switch.py 的模块 docstring；PET_GIL_SWITCH_MS=0 可关）。
    apply_gil_switch_interval()
    _default_xcb_platform_on_wayland()
    # 必须在 QApplication 构造前设置，Qt 才会按随包 Fcitx 插件创建输入法上下文。
    _configure_linux_fcitx_input_method()
    argv = list(argv if argv is not None else sys.argv)
    preferred_slot = None

    if "--slot" in argv:
        index = argv.index("--slot")
        if index + 1 < len(argv):
            try:
                preferred_slot = int(argv[index + 1])
                if preferred_slot < 0 or preferred_slot > 128:
                    logging.error("无效的 --slot 参数 (必须在 0~128 范围内): %s", argv[index + 1])
                    return 1
            except ValueError:
                logging.error("无效的 --slot 参数: %s", argv[index + 1])
                return 1
        else:
            logging.error("缺少 --slot 参数值")
            return 1

    app = QApplication(argv)
    # 子菜单交互参数（sloppy close / 展开等待 / 滚动）在 QMenu 构造时缓存，
    # 建完菜单再 setStyle 无效 —— 必须在建任何菜单之前装到 QApplication 上。
    from .context_menus.menu_styles.common import install_responsive_menu_style

    install_responsive_menu_style(app)
    app.setApplicationName(APP_DIR_NAME)
    app.setQuitOnLastWindowClosed(False)
    # 图片解码上限（像素级别的一处设定）：Qt 默认 256 MB/张（本机 Qt 6.11.2 实测），
    # 用户给的超大图会**直接读不出来**而不是慢一点——聊天附件预览、设置页头像、
    # 趣味图片弹窗都吃这条上限。踩点放在这里而不是各调用点：它是静态设置，
    # 一处设定覆盖全进程（与本文件里其它 Qt 全局设定同一位置纪律）。
    from .qt_image_limits import apply_image_allocation_limit
    apply_image_allocation_limit()

    # 确定配置根目录
    config_dir = _default_base() / APP_DIR_NAME

    # D4（PHASE4_DESIGN §4）桌宠单实例进程门：**先于** slot 竞争。两个拓扑都抢
    # （T4 Phase A）：overlay 双开 = 两个进程各自恢复全部 sprite、位置回写互踩；
    # 捕获模式的 legacy 单窗拓扑同样是完整实例（建窗、存位置、落盘配置），双开
    # 与「重启时多只桌宠先收拢为主宠物」的单窗口径冲突。第二实例必须在产生任何
    # 配置目录副作用（抢 slot-1、落种 config-slot-N.json）之前退场。
    overlay_gate = overlay_gate_mod.acquire_overlay_instance_gate(config_dir)
    if not overlay_gate.acquired:
        # 双击桌面宠物场景：不弹窗、不阻塞，只留痕 + 退出。退出码对齐
        # pet/__main__.py 的 settings.lock 惯例（「已有实例，本次退出」= 0），
        # 免得外壳把"第二实例"当启动失败报错。
        logging.warning(
            "已有实例在运行（门 %s，持有者 pid=%s）：本次启动退出",
            overlay_gate.path, overlay_gate.holder_pid(),
        )
        return overlay_gate_mod.DUPLICATE_EXIT_CODE

    # 4.4a 停用多进程多宠退役层的**槽位文件锁**：main() 不再抢 slot-N.lock
    #（原语义 = 跨进程竞争「我是第几只」，退役层删除后不复存在）。`--slot`
    # 兼容解析保留（T5）：旧快捷方式/自启项仍按它选择 config-slot-N.json
    # 身份；缺省或 D4 门保证的单实例即主身份（slot 0）。
    slot_id = preferred_slot if preferred_slot is not None else 0

    try:
        instance_id = ""
        os.environ["DSH_PET_INSTANCE"] = ""
        slot_manager_mod.migrate_legacy_spawns(config_dir)
        config = Config(instance_id="")
        _mac_set_dock_icon_visible(bool(config.get("show_dock_icon", True)))
        _setup_logging(config)
        # 上次安排的「下次启动删除」在这里落实：**早于 AppShell 构造**，也就是早于
        # 任何素材库/角色枚举（第一处读角色包在 MovieLibrary.__init__）。只在这个
        # 位置做——设置独立进程根本不 import pet.app，天然不会替主程序删包。
        _cleanup_requested_pack_deletions()
        # 功能模块激活：在创建任何可选服务（AppShell 及其服务树）之前完成
        # 一次性迁移判定并冻结本次运行快照；功能页写盘只影响下次启动。
        feature_activation_mod.decide_and_freeze(config)

        logging.info("dsh-pet-standalone 启动 (slot: %s, instance: %s)", slot_id, instance_id)
        _cleanup_stale_runtime_dirs()
        stale_removed = autostart_mod.cleanup_stale_entries()
        if stale_removed:
            logging.info("已清理 %d 个指向不存在路径的开机自启项", stale_removed)

        controller = AppShell(app, config, enable_chat=enable_chat, slot_id=slot_id,
                              spawn_offset=_read_spawn_offset_env(), overlay_gate=overlay_gate)
        try:
            controller.start()
        except Exception as exc:
            logging.exception("启动失败")
            _show_startup_error("dsh-pet-standalone", str(exc))
            return 1

        logging.info("进入事件循环")
        return app.exec()
    finally:
        # D4：正常退出（app.exec() 返回前 aboutToQuit 已跑完，各窗位置已落盘）
        # 才释放进程门——比 _on_about_to_quit 内更晚，避免"本地还在收尾、第二
        # 实例已能起来"的位置回写竞态。会话结束路径另见 _on_session_end。
        if overlay_gate is not None:
            try:
                overlay_gate.release()
            except Exception:
                logging.exception("释放桌宠单实例进程门失败")


if __name__ == '__main__':
    sys.exit(main())
