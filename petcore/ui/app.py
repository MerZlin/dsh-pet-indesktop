"""petcore 桌面应用宿主与 GUI 主循环入口。

本文件包含两个核心职责（类比 C++ 应用的 Composition Root 与消息循环入口）：
1. `CoreHost`：应用级总装配中枢，持有调度器、音频、记忆、API/钥匙串、语音、
   聊天、菜单模型、多宠管理器与扩展管理器等全局单例服务。
2. `run()`：负责创建 `QApplication`、加单实例锁 `QLockFile`、展示主宠首帧，
   再通过 `QTimer.singleShot(120, ...)` 分三拍懒加载扩展与灵动岛，最后进入
   `app.exec()` 事件循环并在 `aboutToQuit` 时有序释放资源。
"""

from __future__ import annotations

from .menu_dispatch import connect_action

import inspect
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QLockFile, QRect, QThread, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPalette
from PySide6.QtWidgets import QApplication

from .. import paths
from ..dlc import model as dlc_model
from ..dlc import state as dlc_state
from ..dlc.llm_service import LocalLlmService
from ..net import dlc as net_dlc
from ..net.local_llm import pick_free_port, probe_health
from ..platform.llm_hardware import probe_hardware
from ..storage import roots as storage_roots
from .external_links import DLC_INDEX_FALLBACKS, DLC_INDEX_URL
from ..api.credentials import KeyringCredentials
from ..api.store import ApiStore
from ..account.presenter import BalancePresenter
from ..account import pricing
from ..account.service import AccountService
from ..config import Config
from ..content.collect import collect_characters as _collect
from ..contracts.host import AnimationState
from ..log import setup_logging
from ..media.audio_output import AudioOutputRouter
from .memory_service import MemoryService
from ..net.errors import describe as describe_net_error
from ..net.github_mirrors import read_mirror_config
from ..platform import hotkey_spec
from ..platform.hotkeys import GlobalHotkeyService
from ..platform.session import SessionWatcher
from ..platform.worker import WorkerHost
from ..update import UpdateResult, UpdateService, describe_state
from .. import __version__
from ..mods.feature import CORE_FEATURE_IDS, FeatureManager
from . import presentation_gate
from .market_jobs import MarketJobRegistry
from .menu import install_core_menu
from .menu_layout import (
    DEFAULT_LAYOUT_ID,
    merge_user_layout,
    migrate_default_size_visibility,
    migrate_legacy,
    migrate_p8_menu,
    migrate_p9_menu,
    migrate_p10_menu,
    migrate_p11_menu,
    migrate_p12_menu,
    resolve,
)
from .chat import ChatController, QuickChatController
from .menu_model import MenuItem, MenuModel, add_submenu
from .pet_manager import PetManager, SHARED_KEYS
from .pet_window import PetWindow
from .ports import QtScheduler
from .settings.credits_job import cancel_all as cancel_community_jobs
from .tray import TrayIcon

logger = logging.getLogger("petcore.ui.app")

#: 全局快捷键：配置键 + 动作（AI 三条都走 ai.chat 的 feature command）。
HOTKEY_CONFIGS = {
    "toggle_pet": "hotkey_toggle_pet",
    "keyboard_move": "hotkey_keyboard_move",
    "open_chat": "hotkey_open_chat",
    "look_screen": "hotkey_look_screen",
    "screen_capture": "hotkey_screen_capture",
}
HOTKEY_COMMANDS = {
    "open_chat": ("ai.chat", "open"),
    "look_screen": ("ai.chat", "look_screen"),
    "screen_capture": ("ai.chat", "screen_capture"),
}


def _mod_diagnostics(result) -> list[str]:
    diagnostics = getattr(result, "diagnostics", None) or []
    return [str(item) for item in diagnostics]


def _invoke_feature_command(command, slot: int | None) -> object:
    """调用扩展命令；命令声明了 ``slot`` 参数就带上发起者。"""
    if slot is None:
        return command()
    try:
        parameters = inspect.signature(command).parameters
    except (TypeError, ValueError):
        return command()
    if "slot" in parameters:
        return command(slot=int(slot))
    return command()


class _PresentationAdapter:
    def __init__(self, host, target_window=None):
        self._host = host
        self._target_window = target_window

    # ---------------------------------------------------------------- 线程
    def _on_gui_thread(self) -> bool:
        app = QCoreApplication.instance()
        return app is None or QThread.currentThread() == app.thread()

    def _defer(self, callback) -> bool:
        """把后台线程的展示调用排队到 GUI 线程（mod 不该自己碰控件）。

        第三方 mod 常在自己的 SSE/worker 线程里直接 ``presentation.say()``
        （旧 ``dsh.channel`` 就是这样）：Qt 控件跨线程操作会与 GUI 线程互锁，
        现场表现就是审批卡弹出时整个桌宠 AppHang。调度器本身是线程安全的
        （``QtScheduler`` 用信号排队）；没有调度器（测试替身）时丢弃并记 debug。
        """
        scheduler = getattr(self._host, "scheduler", None)
        call_later = getattr(scheduler, "call_later", None)
        if not callable(call_later):
            logger.debug("presentation call from worker thread dropped (no scheduler)")
            return False
        try:
            call_later(0, callback)
            return True
        except Exception:  # noqa: BLE001 - 展示失败不能影响调用方状态机
            logger.debug("presentation defer failed", exc_info=True)
            return False

    def _window(self):
        if self._target_window is not None:
            if not hasattr(self._target_window, "isVisible"):
                return None
            pets = getattr(self._host, "pets", None)
            if pets is not None and self._target_window not in pets.each():
                return None
            return self._target_window
        active = getattr(self._host, "_active_window", None) or getattr(
            self._host, "window", None
        )
        pets = getattr(self._host, "pets", None)
        if pets is not None and callable(getattr(pets, "each", None)):
            visible = [window for window in pets.each() if window.isVisible()]
            if active is not None and active.isVisible():
                return active
            if visible:
                return visible[0]
            return active
        return active

    def for_slot(self, slot):
        pets = getattr(self._host, "pets", None)
        windows = pets.each() if pets is not None else [getattr(self._host, "window", None)]
        window = next((w for w in windows if w is not None and w.slot == slot), None)
        # A missing identity stays missing; never route to the active pet.
        return _PresentationAdapter(self._host, window if window is not None else object())

    def for_window(self, window):
        """Return a presentation port bound to one pet window."""
        return _PresentationAdapter(self._host, window)

    def say(self, text: str, *, duration_ms: int = 4000, force: bool = False,
            subtitle: str = "", owner: str = "") -> bool:
        if not self._on_gui_thread():
            self._defer(
                lambda: self.say(
                    text,
                    duration_ms=duration_ms,
                    force=force,
                    subtitle=subtitle,
                    owner=owner,
                )
            )
            return False
        quiet = getattr(self._host, "quiet", None)
        if not force and quiet is not None and quiet.quiet_active():
            return False
        if not force and not presentation_gate.allows(owner):
            # 别人正占着气泡（歌词这类连续展示）：不弹、不报错，调用方按「没显示」处理。
            return False
        window = self._window()
        settings = getattr(self._host, "settings_dialog", None)
        hidden = window is None or not window.isVisible()
        settings_open = bool(settings is not None and settings.isVisible())
        if hidden or settings_open:
            logger.debug(
                "presentation dropped: hidden=%s settings=%s owner=%s",
                hidden,
                settings_open,
                owner,
            )
            return False
        kwargs = {"subtitle": subtitle} if subtitle else {}
        shown = window.say(text, duration_ms, **kwargs) is not False
        island = getattr(self._host, "island", None)
        if shown and island is not None:
            island.add_message(text)
        return shown

    def say_sequence(self, items, *, force: bool = False, on_show=None,
                     owner: str = "") -> bool:
        if not self._on_gui_thread():
            # 生成器一旦排队就会被别的线程消费：先固化成列表。
            frozen = list(items or ())
            self._defer(
                lambda: self.say_sequence(
                    frozen, force=force, on_show=on_show, owner=owner
                )
            )
            return False
        quiet = getattr(self._host, "quiet", None)
        if not force and quiet is not None and quiet.quiet_active():
            return False
        if not force and not presentation_gate.allows(owner):
            return False
        window = self._window()
        settings = getattr(self._host, "settings_dialog", None)
        if window is None or not window.isVisible() or (settings and settings.isVisible()):
            return False
        lines = []
        for item in items or ():
            if not item:
                continue
            text = str(item[0] or "").strip()
            if not text:
                continue
            subtitle = str(item[1] or "").strip() if len(item) > 1 else ""
            duration = int(item[2]) if len(item) > 2 else 4000
            lines.append((text, subtitle, max(800, duration)))
        if not lines:
            return False
        island = getattr(self._host, "island", None)

        def notify(text: str) -> None:
            if island is not None:
                island.add_message(text)
            if on_show is not None:
                try:
                    on_show(text)
                except Exception:  # noqa: BLE001 - 回调失败不影响后续气泡
                    logger.debug("say_sequence on_show failed", exc_info=True)

        runner = getattr(window, "say_sequence", None)
        if not callable(runner):
            first = lines[0]
            return self.say(
                first[0], duration_ms=first[2], force=force, subtitle=first[1],
                owner=owner,
            )
        shown = runner(lines, on_show=notify) is not False
        return shown

    # -- 展示会话闸门（歌词这类连续展示占着气泡时，别人的自动气泡让路） ------

    def begin_scene(self, owner: str) -> bool:
        return presentation_gate.begin_scene(owner)

    def end_scene(self, owner: str) -> None:
        presentation_gate.end_scene(owner)

    def refresh_scene(self, owner: str) -> bool:
        return presentation_gate.refresh_scene(owner)

    def hide(self, owner: str = "") -> None:
        """收起气泡；给了 ``owner`` 就只在它仍持有展示会话时收（别人的不动）。"""
        if not self._on_gui_thread():
            self._defer(lambda: self.hide(owner))
            return
        name = str(owner or "").strip()
        if name and presentation_gate.owner() != name:
            return
        window = self._window()
        hider = getattr(window, "hide_bubble", None)
        if not callable(hider):
            return
        try:
            hider()
        except Exception:  # noqa: BLE001 - 收气泡失败不该影响调用方状态机
            logger.debug("hide bubble failed", exc_info=True)

    def animation_state(self):
        """当前动画名 + 循环标志 + 接管态；读不到（窗口没有动画状态）返回 None。"""
        window = self._window()
        if window is None or not hasattr(window, "_loop_active"):
            return None
        try:
            current = getattr(getattr(window, "state", None), "current", None)
            motion = getattr(window, "motion", None)
            effects = getattr(window, "effects", None)
            locked = bool(
                getattr(window, "probe_active", False)
                or getattr(effects, "throw_egg_active", False)
                or getattr(window, "dragging", False)
                or getattr(motion, "thrown", False)
            )
            return AnimationState(
                name=str(getattr(current, "name", "") or ""),
                loop=bool(getattr(window, "_loop_active", False)),
                locked=locked,
            )
        except Exception:  # noqa: BLE001 - 极老/替身窗口读不到就当未知
            return None

    def play_animation(self, name: str, *, loop: bool = False) -> bool:
        if not self._on_gui_thread():
            self._defer(lambda: self.play_animation(name, loop=loop))
            return False
        window = self._window()
        return bool(window is not None and window.play_animation(name, loop=loop))

    def release_loop(self) -> bool:
        if not self._on_gui_thread():
            self._defer(self.release_loop)
            return False
        window = self._window()
        return bool(window is not None and window.release_loop())

    def squash(
        self,
        duration_ms: int = 0,
        bounces: int = 0,
        strength: float = 0.0,
    ) -> bool:
        if not self._on_gui_thread():
            self._defer(lambda: self.squash(duration_ms, bounces, strength))
            return False
        window = self._window()
        method = getattr(window, "squash", None)
        if not callable(method):
            return False
        try:
            return bool(method(duration_ms, bounces, strength))
        except Exception:  # noqa: BLE001 - 视觉反馈失败不影响调用方
            logger.debug("presentation squash failed", exc_info=True)
            return False

    def show_image(
        self,
        path,
        caption: str = "",
        *,
        duration_ms: int = 4000,
        scale: float = 1.0,
        force: bool = False,
        owner: str = "",
    ) -> bool:
        if not self._on_gui_thread():
            self._defer(
                lambda: self.show_image(
                    path,
                    caption,
                    duration_ms=duration_ms,
                    scale=scale,
                    force=force,
                    owner=owner,
                )
            )
            return False
        if not force and not presentation_gate.allows(owner):
            # 与 say() 同一条闸门：别人占着气泡时，图片气泡也要让路。
            return False
        window = self._window()
        return bool(
            window is not None
            and window.show_image(path, caption, duration_ms, image_scale=scale)
        )

    def play_event(self, group: str, variant: str | int | None = None) -> bool:
        if not self._on_gui_thread():
            self._defer(lambda: self.play_event(group, variant))
            return False
        window = self._window()
        return bool(window is not None and window.play_event(group, variant))

    def notify(self, title: str, message: str, *, force: bool = False, on_click=None) -> bool:
        if not self._on_gui_thread():
            # 托盘气泡（Shell_NotifyIcon）也不能从 worker 线程发：会等 GUI 线程
            # 处理消息，而对方可能正等 GIL——现场表现同样是整个应用卡死。
            self._defer(
                lambda: self.notify(
                    title, message, force=force, on_click=on_click
                )
            )
            return True
        # Preserve explicit command feedback; automatic reminders never force.
        text = f"{title}：{message}" if title else message
        if self.say(text, force=force):
            return True
        from PySide6.QtWidgets import QSystemTrayIcon
        quiet = getattr(self._host, "quiet", None)
        window = self._window()
        tray = getattr(self._host, "tray", None)
        if window is None or (quiet and quiet.quiet_active()):
            return False
        if tray is None or not QSystemTrayIcon.supportsMessages() or not tray.isVisible():
            logger.warning("system notification unavailable")
            return False
        previous = getattr(self._host, "_notification_click", None)
        if previous:
            try:
                tray.messageClicked.disconnect(previous)
            except (RuntimeError, TypeError):
                pass
        def clicked():
            if self._window() is not None and callable(on_click):
                on_click()
        self._host._notification_click = clicked
        tray.messageClicked.connect(clicked)
        tray.showMessage(title, message)
        return True

    def visible(self) -> bool:
        """桌宠是否可见：隐藏态下不要切联动动画（同主分支的零功耗语义）。"""
        window = self._window()
        return bool(window is not None and window.isVisible())

    def current_character(self) -> str:
        window = self._window()
        return str(getattr(window, "character_id", "") if window is not None else "")


def gui_dispatch(scheduler):
    """把工作线程的结果送回 GUI 线程的唯一通道。

    ``QtScheduler`` 用信号跨线程排队；不能用无接收者的 ``QTimer.singleShot``
    两参重载——定时器会挂在没有事件循环的工作线程上，回调永不触发。
    """
    return lambda callback: scheduler.call_later(0, callback)


class CoreHost:
    """应用级总装配宿主：统一创建并串联 Core 的所有共享服务、窗口与扩展。"""

    def __init__(self, app: QApplication, config: Config, root: Path, mod_dirs):
        # 1) 基础上下文、跨线程主循环调度器、音频路由、长期记忆与本地 Webhook
        self.app = app
        self.config = config
        self.root = root
        self.mod_dirs = mod_dirs
        self.scheduler = QtScheduler()
        self.audio_output = AudioOutputRouter(self.config)
        self.audio_output.subscribe(self._on_audio_route_changed)
        self.memory = MemoryService(self, self.root)
        from .ports import CoreWebhookPort

        self.webhook = CoreWebhookPort()
        # 2) API 服务规格、系统钥匙串凭据、余额查询与更新线程池
        self.api_store = ApiStore(self.root)
        if not self.api_store.path.exists():
            try:
                from ..api.presets import seed_services

                for preset_service in seed_services():
                    self.api_store.upsert(preset_service)
            except Exception:  # noqa: BLE001 - 播种失败不阻塞启动
                logger.warning("api service seed failed", exc_info=True)
        self.api_credentials = KeyringCredentials()
        self.account = AccountService(self.api_store, self.api_credentials)
        self.balance_presenter = BalancePresenter(
            self.account,
            service_id_provider=self._balance_service_id,
            on_result=self._on_balance_result,
            dispatch=gui_dispatch(self.scheduler),
        )
        self.update_service: UpdateService | None = None
        self._update_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="petcore-update")
        self._update_future = None
        self._update_generation = 0
        self._reload_generation = 0
        self._closing = False
        # 3) 语音合成/识别、DSH 联动、社区致谢、对话窗与截图问答控制器
        from ..speech import SpeechService

        self.speech = SpeechService(
            self.root, config=self.config, credentials=self.api_credentials
        )
        from ..speech.asr import AsrService
        from .asr_channel import AsrChannel

        self.asr_service = AsrService(self.config)
        self.asr = AsrChannel(self.asr_service, self.config)
        from ..net.dsh import DshClient

        self.dsh = DshClient()
        from ..community import CommunityService

        self.community = CommunityService(self.root, credentials=self.api_credentials)
        self.chat = ChatController(self, self.root)
        self.quick_chat = QuickChatController(self)
        from .screen import ScreenAskController

        self.screen_ask = ScreenAskController(self, self.root)
        # 4) 菜单模型与界面组件占位（主宠窗、多宠管理器、托盘、灵动岛与设置窗）
        self.menu_model = MenuModel()
        self.load_result = None
        self._characters: list = []
        self.window: PetWindow | None = None
        self.pets: PetManager | None = None
        self._active_window: PetWindow | None = None
        self.tray: TrayIcon | None = None
        self.island = None
        self.island_field = None
        self.fullscreen_hide = None
        #: 当前是否在全屏（宿主侧只读副本，用于岛的全屏显隐判断）。
        self._fullscreen_hit = False
        #: 岛是不是被全屏自动藏起来的（只有我们自己藏的才在离开时恢复）。
        self._island_hidden_by_fullscreen = False
        self.probe_hub = None
        self.settings_dialog = None
        self.hotkeys: GlobalHotkeyService | None = None
        self.diagnostics: list[str] = []
        self.menu_diagnostics: list[str] = []
        self.features: FeatureManager | None = None
        self.quiet = None
        self.worker_host = WorkerHost()
        self.market_jobs = MarketJobRegistry()
        self.ports = None
        # 5) 免打扰、DLC 角标/本地模型托管，并扫描随包及扩展角色目录
        from .ports import QuietMode

        self.quiet = QuietMode()
        self.dlc_badge_count: int = 0
        self._dlc_check_cancel = threading.Event()
        self.local_llm = LocalLlmService(
            self.root,
            config=self.config,
            port_picker=pick_free_port,
            health_probe=probe_health,
            hardware_probe=probe_hardware,
            api_upsert=self._upsert_managed_llm_api,
        )
        self.load_content()

    def _upsert_managed_llm_api(self, service, select_as_chat: bool) -> None:
        try:
            from ..api.spec import ApiService

            if isinstance(service, ApiService):
                entry = service
            elif isinstance(service, dict):
                service_id = str(service.get("service_id") or "local-llm-managed")
                entry = ApiService.from_dict(service_id, service)
            else:
                raise TypeError(f"unsupported api service payload: {type(service).__name__}")
            self.api_store.upsert(entry)
            if select_as_chat:
                self.config.set("ai_service", entry.service_id)
                self.config.save()
        except Exception:  # noqa: BLE001 - API 写入失败不能让已启动的本地模型崩溃
            logger.warning("upsert managed local llm api failed", exc_info=True)

    def refresh_dlc_badge_from_index(self, index) -> int:
        state = dlc_state.sync_with_disk(self.root)
        installed = dlc_state.effective_installed_map(
            self.root, state, index_items=getattr(index, "items", ())
        )
        new_cnt, upd_cnt = dlc_model.count_badge(
            index,
            installed,
            state.seen_set(),
            core_version=dlc_model.CORE_VERSION,
            platform=sys.platform,
        )
        total = max(0, int(new_cnt) + int(upd_cnt))
        self.dlc_badge_count = total
        dialog = getattr(self, "settings_dialog", None)
        setter = getattr(dialog, "set_dlc_badge", None)
        if callable(setter):
            try:
                setter(total)
            except Exception:  # noqa: BLE001
                logger.debug("updating settings dlc badge failed", exc_info=True)
        return total

    def schedule_dlc_check(self) -> None:
        if self._closing:
            return
        root = self.root
        custom_url = str(self.config.get("dlc_index_url") or "")
        cancel = self._dlc_check_cancel
        dispatch = gui_dispatch(self.scheduler)

        def _worker() -> None:
            try:
                result = net_dlc.fetch_dlc_index(
                    (DLC_INDEX_URL, *DLC_INDEX_FALLBACKS),
                    root,
                    custom_url=custom_url,
                    force=False,
                    cancel=cancel.is_set,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("silent dlc check skipped/failed: %s", exc)
                return
            if self._closing or cancel.is_set():
                return
            dispatch(lambda: None if self._closing else self.refresh_dlc_badge_from_index(result.index))

        threading.Thread(
            target=_worker, name="petcore-dlc-check", daemon=True
        ).start()

    def schedule_local_llm_autostart(self) -> None:
        if self._closing or not bool(self.config.get("local_llm_autostart")):
            return
        model_id = str(self.config.get("local_llm_active_model_id") or "").strip()
        if not model_id:
            return

        def _worker() -> None:
            if self._closing:
                return
            try:
                self.local_llm.start(
                    model_id, auto_configure_api=True, select_as_chat=False
                )
            except Exception:  # noqa: BLE001
                logger.warning("local llm autostart failed", exc_info=True)

        threading.Thread(
            target=_worker, name="petcore-local-llm-autostart", daemon=True
        ).start()

    def _balance_service_id(self, slot: int) -> str | None:
        window = self.pets.window_for_slot(int(slot)) if self.pets is not None else None
        config = getattr(window, "config", None) or self.config
        preferred = str(config.get("api_service_id") or "").strip()
        if preferred and self.api_store.get(preferred) is not None:
            return preferred
        for service in self.api_store.services():
            if getattr(service, "balance_protocol", "none") != "none":
                return service.service_id
        return None

    def _on_balance_result(self, slot: int, result, error) -> None:
        window = self.pets.window_for_slot(int(slot)) if self.pets is not None else self.window
        if window is None or getattr(window, "host", self) is not self:
            return
        island = getattr(self, "island", None)
        if result is not None:
            message = result.format_text()
            if island is not None:
                island.show_balance(result=result)
            self._notify(slot, message, subtitle=self._balance_subtitle(window))
            self._click_balance_presented(window)
            return
        reason = str(getattr(error, "reason", "network") or "network")
        detail = str(error) if str(error) and str(error) != reason else ""
        message = f"余额查询失败：{describe_net_error(reason)}"
        if detail and reason != detail:
            message = f"{message}（{detail}）"
        if island is not None:
            island.show_balance(error=message)
        self._notify(slot, message)
        self._click_balance_presented(window)

    @staticmethod
    def _click_balance_presented(window) -> None:
        """余额气泡已经冒出来：告诉窗口可以接续排队的点击台词了。"""
        hook = getattr(window, "notify_click_balance_presented", None)
        if not callable(hook):
            return
        try:
            hook()
        except Exception:  # noqa: BLE001 - 点击台词接续坏了不许影响余额展示
            logger.debug("click balance presented hook failed", exc_info=True)

    def _balance_subtitle(self, window=None) -> str:
        """余额气泡副标题：DeepSeek 峰谷提示（高峰红/空闲绿，文案可自定义）。

        峰谷是服务商计价事实，键在全局配置里；`window.config` 是 ScopedConfig，
        读全局键会直通主配置，所以这里用窗口配置也能读到。
        """
        config = getattr(window, "config", None) or self.config
        try:
            return pricing.subtitle_for(config)
        except Exception:  # noqa: BLE001 - 副标题坏了不许吞掉余额本体
            logger.debug("balance tier subtitle failed", exc_info=True)
            return ""

    def _ensure_update_service(self) -> UpdateService:
        if self.update_service is None:
            self.update_service = UpdateService(
                self.root,
                current_version=__version__,
                frozen=bool(getattr(sys, "frozen", False)),
            )
        return self.update_service

    def request_balance(self, slot: int | None = None, *, force: bool = True) -> None:
        target = self._active_window or self.window
        resolved = int(slot if slot is not None else getattr(target, "slot", 0) or 0)
        cached = self.balance_presenter.cached(resolved)
        if cached is not None and self.island is not None:
            self.island.show_balance(result=cached)
        self.balance_presenter.request(resolved, force=force)

    def check_for_updates(self) -> None:
        if self._closing:
            return
        if self._update_future is not None and not self._update_future.done():
            self._notify(None, "正在检查更新，请稍候")
            return
        service = self._ensure_update_service()
        self._update_generation += 1
        generation = self._update_generation
        self._notify(None, "正在检查更新…")
        service.reset_cancel()
        self._update_future = self._update_executor.submit(service.check, force=True)
        self._update_future.add_done_callback(
            lambda future, token=generation: QTimer.singleShot(
                0, self.app, lambda: self._finish_update_check(token, future)
            )
        )
        self.open_settings("about")

    def _finish_update_check(self, generation: int, future) -> None:
        if self._closing or generation != self._update_generation:
            return
        try:
            result = future.result()
        except Exception as exc:  # noqa: BLE001 - worker boundary
            result = UpdateResult(False, "check_failed", f"更新检查失败：{type(exc).__name__}")
        if not isinstance(result, UpdateResult):
            result = UpdateResult(False, "check_failed", "更新检查返回了无效结果")
        self._publish_update_result(result)

    def _publish_update_result(self, result: UpdateResult) -> None:
        dialog = getattr(self, "settings_dialog", None)
        page = getattr(dialog, "page_for_key", lambda _key: None)("about") if dialog else None
        setter = getattr(page, "set_update_status", None)
        if callable(setter):
            setter(result)
        # 岛的消息队列由 _notify 统一写入，这里再写一次会让每条状态出现两遍。
        self._notify(None, result.message or describe_state(result.state))

    def _install_available(self) -> bool:
        """只有冻结的 Windows 进程才能原地更新，源码运行不给装。"""
        service = self.update_service
        return bool(service is not None and service.can_auto_install())

    def update_status(self) -> UpdateResult:
        return self._ensure_update_service().status()

    def download_update(self) -> None:
        service = self._ensure_update_service()
        asset = service.select_asset()
        if asset is None:
            self._notify(None, "没有可用的更新安装包")
            return
        if self._update_future is not None and not self._update_future.done():
            self._notify(None, "已有更新任务正在进行")
            return
        self._update_generation += 1
        generation = self._update_generation
        manifest = service.manifest
        self._publish_update_result(
            UpdateResult(
                False,
                "downloading",
                "正在下载更新…",
                version=manifest.version if manifest is not None else "",
                manifest=manifest,
            )
        )
        service.reset_cancel()
        policy, custom_prefix = read_mirror_config(getattr(self, "config", None))
        self._update_future = self._update_executor.submit(
            service.download,
            asset,
            mirror_policy=policy,
            custom_mirror_prefix=custom_prefix,
        )
        self._update_future.add_done_callback(
            lambda future, token=generation: QTimer.singleShot(
                0, self.app, lambda: self._finish_update_download(token, future)
            )
        )

    def _finish_update_download(self, generation: int, future) -> None:
        if self._closing or generation != self._update_generation:
            return
        try:
            path = future.result()
            result = self._ensure_update_service().status()
            if result.state != "downloaded" or result.path is None:
                result = UpdateResult(
                    True,
                    "downloaded",
                    "更新包下载完成",
                    path=path,
                    manifest=self._ensure_update_service().manifest,
                )
        except Exception as exc:  # noqa: BLE001 - worker boundary
            result = UpdateResult(False, "download_failed", f"更新下载失败：{type(exc).__name__}")
        self._publish_update_result(result)

    def install_update(self, package_path=None) -> None:
        service = self._ensure_update_service()
        if not service.can_auto_install():
            self._publish_update_result(
                UpdateResult(
                    False,
                    "unsupported_runtime",
                    "源码运行或非 Windows 环境不支持自动更新，请用安装包覆盖安装",
                    manifest=service.manifest,
                )
            )
            return
        path = package_path or service.status().path
        if path is None:
            self._notify(None, "请先下载更新包")
            return
        result = service.install(Path(path))
        self._publish_update_result(result)
        if result.ok:
            self.quit_app()

    def cancel_update(self) -> None:
        service = self.update_service
        if service is None:
            return
        service.cancel()
        self._update_generation += 1
        manifest = service.manifest
        self._publish_update_result(
            UpdateResult(
                False,
                "cancelled",
                "已取消更新下载",
                version=manifest.version if manifest is not None else "",
                manifest=manifest,
            )
        )

    def presentation_port(self):
        return _PresentationAdapter(self)

    def attach_window(self, window: PetWindow) -> None:
        """完整接线：轻量挂窗 + 同步加载扩展/灵动岛（测试、脚本与重载走这里）。"""
        self.attach_window_shell(window)
        self.load_features()

    def attach_window_shell(self, window: PetWindow) -> None:
        """只做首帧前必须的接线：窗口引用与 HostPorts（重活在 load_features）。"""
        self.window = window
        self._active_window = window
        from .ports import build_ports

        ports = build_ports(self, window)
        self.ports = ports

    def load_features(self) -> None:
        """导入内置/用户扩展、注册扩展菜单、按配置建灵动岛（同步完整版）。

        这些是 ``attach`` 段的主要开销（实机 24 次启动：attach 中位 1177ms、最慢
        4140ms，窗口在 381ms 已 show）：``run()`` 用 :meth:`feature_load_steps`
        把它们拆成三拍放到首帧之后，直接调用本方法的测试/脚本行为不变。
        """
        for step in self.feature_load_steps():
            step()

    def feature_load_steps(self):
        """扩展加载的可分批步骤：内置 feature → 用户 mod → 菜单/灵动岛。

        每一拍之间由 ``run()`` 插一次事件循环，让桌宠在加载期间仍能响应点击/
        继续绘制（单拍阻塞从「整个 attach 段」降到最大的一批导入）。
        """
        ports = self.ports
        if ports is None or self.window is None:
            return ()
        self.features = FeatureManager(ports, host=self)
        features = self.features

        def load_builtins() -> None:
            self.diagnostics.extend(features.load_builtin_features())
            self.diagnostics.extend(features.load_builtin_demo())

        def load_user_mods() -> None:
            # 是否允许加载已由 loader 判定（全局开关、安装器授信的 `.trusted` 包，
            # 或已登记在 `dlc-state.json` 自定义目录里的官方扩展），这里与 loader 同口径。
            user_mods_roots = tuple(
                path.resolve() for path in paths.user_mods_dirs(self.root)
            )
            registered_dlc_paths = dlc_state.registered_feature_mod_paths(self.root)
            for mod in getattr(self.load_result, "mods", ()) or ():
                if mod.kind != "feature" or not mod.enabled:
                    continue
                mod_path = mod.path.resolve()
                in_user_mods = any(
                    mod_path == base or base in mod_path.parents for base in user_mods_roots
                )
                in_registered_dlc = mod_path in registered_dlc_paths
                if not (in_user_mods or in_registered_dlc):
                    continue
                if mod.manifest.execution != "host-only":
                    self.diagnostics.append(f"{mod.id}: worker feature is not supported yet")
                    continue
                if not mod.manifest.entrypoint:
                    self.diagnostics.append(f"{mod.id}: missing entrypoint")
                    continue
                self.diagnostics.extend(
                    features.load(
                        pack=mod.path,
                        owner=mod.id,
                        entrypoint=mod.manifest.entrypoint,
                        config={},
                    )
                )

        def publish() -> None:
            for message in self.diagnostics:
                logger.warning("feature/mod diagnostic: %s", message)
            self._register_feature_menus()
            self.apply_island_settings()

        return (load_builtins, load_user_mods, publish)

    def _register_feature_menus(self) -> None:
        if self.features is None:
            return
        labels: dict[str, str] = {}
        for mod in getattr(self.load_result, "mods", ()) or ():
            manifest = getattr(mod, "manifest", None)
            name = str(getattr(manifest, "name_zh", "") or getattr(manifest, "name", "") or "")
            labels[str(getattr(mod, "id", "") or "")] = name or str(getattr(mod, "id", ""))
        # 内置接缝包（core.feature-demo 等）不在 loader 结果里，单独从包内 manifest 取名字。
        from ..mods.manifest import load_manifest

        for feature in getattr(self.features, "features", {}).values():
            owner = str(getattr(feature, "owner", "") or "")
            if not owner or owner in labels:
                continue
            try:
                manifest, _problems = load_manifest(feature.path)
            except Exception:
                continue
            if manifest is None:
                continue
            labels[owner] = (
                str(getattr(manifest, "name_zh", "") or getattr(manifest, "name", "") or owner)
            )
        self.menu_model.set_owner_labels(labels)
        self.menu_model.set_extension_skip_owners(CORE_FEATURE_IDS)
        for feature, contribution in self.features.menu_contributions():
            label = str(contribution.data.get("label") or contribution.id)
            command_id = str(contribution.data.get("command") or contribution.id)
            order = int(contribution.data.get("order") or 500)
            icon_name = str(contribution.data.get("icon") or "")
            checked = contribution.data.get("checked")
            self.menu_model.register(
                MenuItem(
                    id=f"{feature.owner}:{contribution.id}",
                    label=label,
                    owner=feature.owner,
                    order=order,
                    icon=icon_name,
                    checked=checked if callable(checked) else None,
                    callback=(
                        lambda owner=feature.owner, command=command_id: self._run_feature_command(
                            owner, command, self._menu_slot()
                        )
                    ),
                )
            )

    def _menu_slot(self) -> int | None:
        """当前右键菜单属于哪只桌宠（子宠菜单的命令要落在它自己身上）。"""
        window = self._active_window or self.window
        return getattr(window, "slot", None)

    def active_topmost(self) -> bool:
        """当前桌宠是否置顶：扩展弹出的菜单要跟它同层（见 ``ui.menu``）。"""
        window = self._active_window or self.window
        return bool(getattr(window, "always_on_top", False))

    def show_context_menu(self, menu, pos) -> None:
        """扩展也能弹「和桌宠同层」的菜单（扩展不许 import ``petcore.ui``）。"""
        from .menu import show_context_menu as _show_context_menu

        _show_context_menu(menu, pos, topmost=self.active_topmost())

    def _run_feature_command(
        self, owner: str, command_id: str, slot: int | None = None
    ) -> None:
        if self.features is None:
            return
        command = self.features.command(owner, command_id)
        if command is None:
            logger.warning("feature command missing: %s/%s", owner, command_id)
            return
        try:
            _invoke_feature_command(command, slot)
        except Exception:
            logger.exception("feature command failed: %s/%s", owner, command_id)

    def run_feature_command(
        self, owner: str, command_id: str, *, slot: int | None = None
    ) -> bool:
        """菜单/热键的统一入口：扩展缺失时明确提示，不静默失败。

        ``slot`` 是发起命令的桌宠；扩展命令若声明了 ``slot`` 参数就带上它，
        子宠菜单里的 AI 对话/截图提问才会落在子宠自己的窗口与会话上。
        """
        command = None
        if self.features is not None:
            command = self.features.command(owner, command_id)
        if command is None:
            self._notify_missing_feature(owner)
            return False
        try:
            _invoke_feature_command(command, slot)
        except Exception:
            logger.exception("feature command failed: %s/%s", owner, command_id)
            self._notify(slot, "扩展执行失败，详情见日志")
            return False
        return True

    def open_quick_chat(self, slot: int = 0) -> bool:
        """点桌宠气泡：打开该宠的快速对话；没有 handler 时明确提示。"""
        owner = "ai.chat"
        controller = getattr(self, "quick_chat", None)
        if controller is None:
            return False
        if not controller.has_handler(owner):
            self._notify_missing_feature(owner)
            return False
        return bool(controller.open(owner, pet_slot=int(slot)))

    def _notify_missing_feature(self, owner: str) -> None:
        label = "AI 扩展" if owner == "ai.chat" else f"扩展 {owner}"
        self._notify(None, f"{label}未安装：可在「资源与 DLC」下载安装")

    def _notify(self, slot: int | None, message: str, *, subtitle: str = "") -> None:
        window = self.window
        if slot is not None and self.pets is not None:
            window = self.pets.window_for_slot(int(slot)) or window
        window = window or self._active_window
        say = getattr(window, "say", None)
        if callable(say):
            try:
                say(message, 6000, subtitle=subtitle)
            except TypeError:
                # 老签名（无 subtitle）：副标题丢失也不该让提示消失。
                try:
                    say(message, 6000)
                except Exception:  # noqa: BLE001
                    logger.debug("notify failed", exc_info=True)
            except Exception:  # noqa: BLE001
                logger.debug("notify failed", exc_info=True)
        island = getattr(self, "island", None)
        if island is not None:
            island.add_message(message)

    def settings_pages(self):
        return self.features.settings_pages() if self.features is not None else []

    def _content_options(self) -> dict:
        return dict(
            root=self.root,
            mod_dirs=tuple(self.mod_dirs),
            frameseq_mode=str(self.config.get("frameseq") or "auto"),
            allow_feature_mods=bool(self.config.get("allow_feature_mods")),
        )

    def load_content(self) -> None:
        self._apply_content(_collect(**self._content_options()))

    def _apply_content(self, snapshot) -> None:
        self._characters, result = snapshot
        self.load_result = result
        self.diagnostics = _mod_diagnostics(result)

    def _display_spec(self, spec):
        """角色显示名统一走这里：有别名用别名，没有就是目录显示名。

        ``CharacterSpec`` 是 frozen 的，别名只能换一个新的对象出去；目录层那份
        ``self._characters`` 保持原样，别名的撤销/切换才不需要重新扫盘。
        """
        alias = self.config.character_alias(spec.id)
        if not alias or alias == spec.name:
            return spec
        try:
            return replace(spec, name=alias)
        except TypeError:  # 非 dataclass 的替身（测试注入）就原样返回
            return spec

    def characters(self) -> list:
        return [self._display_spec(spec) for spec in self._characters]

    def character_for(self, character_id: str):
        for character in self._characters:
            if character.id == character_id:
                return self._display_spec(character)
        return self._display_spec(self._characters[0])

    # ------------------------------------------------------------ 角色别名
    def character_alias(self, character_id: str) -> str:
        return self.config.character_alias(character_id)

    def set_character_alias(
        self, character_id: str, name: str, *, persist: bool = True
    ) -> None:
        """写角色别名（菜单命令这类显式用户动作立即落盘）。"""
        self.config.set_character_alias(character_id, name)
        if not persist:
            return
        try:
            self.config.save()
        except OSError:
            # 落盘失败不该让内存里的名字失效：气泡已经报了新名字。
            logger.warning("failed to persist character alias", exc_info=True)

    def character_default_name(self, character_id: str) -> str:
        """目录里的原始显示名（别名撤掉后回落到它）。"""
        for spec in self._characters:
            if spec.id == character_id:
                return str(spec.name or spec.id)
        return str(character_id or "")

    def character_display_name(self, character_id: str) -> str:
        return self.character_alias(character_id) or self.character_default_name(
            character_id
        )

    def refresh_character_names(
        self,
        selected: str | None = None,
        *,
        advance_baseline: bool = False,
    ) -> None:
        """角色列表或别名变化后同步刷设置页里的消费点（菜单每次弹出重建）。"""
        dialog = getattr(self, "settings_dialog", None)
        if dialog is None or getattr(dialog, "_disposed", False):
            return
        if advance_baseline and selected:
            commit_key = getattr(dialog, "commit_external_key", None)
            if callable(commit_key):
                commit_key("character", selected)
        page_for = getattr(dialog, "page_for_key", None)
        if not callable(page_for):
            return
        page = page_for("general")
        refresh = getattr(page, "refresh_characters", None)
        if callable(refresh):
            try:
                refresh(selected=selected, advance_baseline=advance_baseline)
            except TypeError:
                refresh()
            except RuntimeError:
                logger.debug("settings page is already gone", exc_info=True)
        self._refresh_open_settings_mods(rebuild_features=False)

    def _refresh_open_settings_mods(self, *, rebuild_features=True) -> None:
        """热重载后同步已打开设置窗里的「扩展管理」（含加装子页）与「资源与 DLC」。"""
        dialog = getattr(self, "settings_dialog", None)
        if dialog is None or getattr(dialog, "_disposed", False):
            return
        pages = getattr(dialog, "_pages", None)
        if not isinstance(pages, (list, tuple)):
            return
        by_key = {getattr(entry, "key", None): getattr(entry, "page", None) for entry in pages}
        dlc_page = by_key.get("dlc")
        if dlc_page is not None:
            for attr in ("_refresh_list", "_refresh_aboutme_ui"):
                cb = getattr(dlc_page, attr, None)
                if callable(cb):
                    try:
                        cb()
                    except RuntimeError:
                        pass
        ext_page = by_key.get("mods")
        if ext_page is not None:
            sync_fn = getattr(ext_page, "sync_contributions", None)
            if rebuild_features and callable(sync_fn):
                try:
                    sync_fn()
                except RuntimeError:
                    pass
                return
            entries = getattr(ext_page, "_entries", None)
            mods_entry = entries.get("mods") if isinstance(entries, dict) else None
            mods_sub = mods_entry[1] if isinstance(mods_entry, tuple) and len(mods_entry) > 1 else ext_page
            refresh_mods = getattr(mods_sub, "_refresh", None)
            if callable(refresh_mods):
                try:
                    refresh_mods()
                except RuntimeError:
                    pass

    def activate_installed_character(self, character_id: str) -> bool:
        """热加载并立即切换桌宠到新装好的角色，确保切换角色菜单和常规页即时可见。"""
        target_id = str(character_id or "").strip()
        if not target_id:
            return False
        self.reload_mods()
        return self.select_loaded_character(target_id)

    def select_loaded_character(self, target_id: str) -> bool:
        available = {str(spec.id) for spec in self._characters}
        if target_id not in available:
            self.refresh_character_names()
            return False
        target = self._active_window or self.window
        if target is not None:
            target.set_character(target_id, persist=True)
        else:
            self.config.set("character", target_id)
            try:
                self.config.save()
            except OSError:
                logger.warning("failed to persist active character", exc_info=True)
        self.refresh_character_names(selected=target_id, advance_baseline=True)
        return True

    def build_menu(self, parent=None):
        if isinstance(parent, PetWindow):
            self._active_window = parent
        self.reload_menu(parent if isinstance(parent, PetWindow) else None)
        return self.menu_model.build(parent)

    def reload_menu(self, window: PetWindow | None = None) -> None:
        target = window or self._active_window or self.window
        if target is None:
            return
        install_core_menu(self.menu_model, target)
        self.menu_model.set_font_size(int(self.config.get("ui_font_size") or 13))
        raw = self.config.get("menu_layout")
        if isinstance(raw, dict):
            changed = migrate_p8_menu(raw)
            changed = migrate_p9_menu(raw) or changed
            changed = migrate_p10_menu(raw) or changed
            changed = migrate_p11_menu(raw) or changed
            changed = migrate_p12_menu(raw) or changed
            if changed:
                self.config.set("menu_layout", raw)
                self.config.save()
        if not isinstance(raw, dict):
            hidden = self.config.get("menu_hidden") or []
            order = self.config.get("menu_order") or []
            if hidden or order:
                raw = migrate_legacy(hidden, order)
                self.config.set("menu_layout", raw)
                self.config.save()
            else:
                raw = None
        elif migrate_default_size_visibility(raw):
            self.config.set("menu_layout", raw)
            self.config.save()
        resolved = resolve(
            raw,
            registered=self.menu_model.registered_ids(),
            available=self.menu_model.available_ids(),
        )
        if resolved.source == "user" and any(
            item.startswith(("default-action-added:", "mod-action-added:"))
            for item in resolved.diagnostics
        ):
            self._persist_merged_menu_layout(raw)
        self.menu_model.apply_layout(resolved.nodes)
        self.menu_diagnostics = list(resolved.diagnostics)
        self._export_menu_catalog_snapshot()

    def _export_menu_catalog_snapshot(self) -> None:
        """已注册菜单目录变化时原子写出 ``menu-catalog.json``，供无头 CLI 发现扩展项。"""
        try:
            from ..storage.menu_catalog import write_menu_catalog_snapshot

            available = self.menu_model.available_ids()
            owner_labels = getattr(self.menu_model, "_owner_labels", {}) or {}
            entries = []
            for item in getattr(self.menu_model, "_items", {}).values():
                entries.append(
                    {
                        "id": item.id,
                        "label": item.label,
                        "owner": item.owner,
                        "owner_label": owner_labels.get(
                            item.owner, "核心" if item.owner == "core" else item.owner
                        ),
                        "icon": item.icon,
                        "order": item.order,
                        "checkable": item.checkable,
                        "has_submenu": bool(item.populate is not None or item.children),
                        "available": item.id in available,
                    }
                )
            write_menu_catalog_snapshot(self.root, entries)
        except Exception:
            logger.debug("exporting menu catalog snapshot failed", exc_info=True)

    def _persist_merged_menu_layout(self, raw: dict) -> bool:
        """Write merged defaults back so the fix survives the next reload.

        Only ``nodes`` changes: ``layout_id``/``schema_version`` and every node
        the user ordered or hid stay as they are.
        """
        merged, notes = merge_user_layout(raw, registered=self.menu_model.registered_ids())
        if not any(
            note.startswith(("default-action-added:", "mod-action-added:")) for note in notes
        ):
            return False
        merged["layout_id"] = str(raw.get("layout_id") or DEFAULT_LAYOUT_ID)
        merged["schema_version"] = raw.get("schema_version", 1)
        try:
            self.config.set("menu_layout", merged)
            self.config.save()
        except OSError:
            logger.warning("failed to persist the merged menu layout", exc_info=True)
            return False
        return True

    def apply_live_settings(self) -> None:
        pets = getattr(self, "pets", None)
        targets = pets.each() if pets is not None else ([self.window] if getattr(self, "window", None) else [])
        for window in targets:
            self._apply_live_to(window)
        router = getattr(self, "audio_output", None)
        if router is not None:
            try:
                router.refresh()
            except Exception:
                logger.debug("audio route refresh failed", exc_info=True)
        self._apply_live_fonts()
        self.apply_island_settings()
        chat = getattr(self, "chat", None)
        apply_appearance = getattr(chat, "apply_appearance", None)
        if callable(apply_appearance):
            try:
                apply_appearance()
            except Exception:
                logger.exception("failed to refresh chat appearance")

    def _on_audio_route_changed(self, route) -> None:
        windows = []
        pets = getattr(self, "pets", None)
        if pets is not None:
            try:
                windows = list(pets.each())
            except Exception:
                windows = []
        if not windows:
            window = getattr(self, "window", None)
            if window is not None:
                windows = [window]
        for window in windows:
            apply_route = getattr(getattr(window, "sound", None), "apply_route", None)
            if callable(apply_route):
                try:
                    apply_route(route)
                except Exception:
                    logger.debug("sound route apply failed", exc_info=True)
        ports = getattr(self, "ports", None)
        apply_route = getattr(getattr(ports, "audio", None), "apply_route", None)
        if callable(apply_route):
            try:
                apply_route(route)
            except Exception:
                logger.debug("audio port route apply failed", exc_info=True)

    def _apply_live_fonts(self) -> None:
        """界面字号实时生效：菜单下次构建生效，打开中的设置页立即重排。"""
        size = int(self.config.get("ui_font_size") or 13)
        model = getattr(self, "menu_model", None)
        if model is not None:
            model.set_font_size(size)
        dialog = getattr(self, "settings_dialog", None)
        if dialog is None or getattr(dialog, "_disposed", False):
            return
        refresh = getattr(dialog, "refresh_style", None)
        if callable(refresh):
            try:
                refresh()
            except RuntimeError:
                logger.debug("settings dialog is already gone", exc_info=True)
            return
        from .settings.style import is_dark, stylesheet

        try:
            dialog.setStyleSheet(stylesheet(is_dark(), size))
        except RuntimeError:
            logger.debug("settings dialog is already gone", exc_info=True)

    # ------------------------------------------------------------ 全屏自动隐藏

    # ------------------------------------------------------------ 外部配置
    def _config_signature(self) -> dict[str, tuple[int, int]]:
        root = Path(self.root)
        files = [root / "config.json", *sorted(root.glob("config-pet-*.json"))]
        result: dict[str, tuple[int, int]] = {}
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                continue
            result[str(path)] = (int(stat.st_mtime_ns), int(stat.st_size))
        return result

    def start_config_watch(self) -> None:
        """2s 检查外部改配置；设置窗打开时延后，避免冲掉用户正在编辑的值。"""
        if getattr(self, "_config_watch_timer", None) is not None:
            return
        timer = QTimer(self.app)
        timer.setInterval(2000)
        timer.timeout.connect(self._check_external_config)
        timer.start()
        self._config_watch_timer = timer
        self._config_watch_sig = self._config_signature()

    def _check_external_config(self) -> None:
        if getattr(self, "settings_dialog", None) is not None:
            return
        api_store = getattr(self, "api_store", None)
        reload_api = getattr(api_store, "reload_if_changed", None)
        if callable(reload_api):
            try:
                if reload_api():
                    account = getattr(self, "account", None)
                    invalidate = getattr(account, "invalidate", None)
                    if callable(invalidate):
                        invalidate()
                    logger.info("external api.json reload")
            except Exception:  # noqa: BLE001 - api.json 异常不阻断主配置重载
                logger.warning("external api.json reload failed", exc_info=True)
        current = self._config_signature()
        previous = getattr(self, "_config_watch_sig", None)
        if previous is None:
            self._config_watch_sig = current
            return
        changed = [
            path
            for path in set(current) | set(previous)
            if previous.get(path) != current.get(path)
        ]
        if not changed:
            return
        ok = True
        try:
            ok = self.config.reload() is not False
        except Exception:  # noqa: BLE001 - 坏文件保留内存值
            ok = False
            logger.warning("external config reload failed", exc_info=True)
        pets = getattr(self, "pets", None)
        windows = pets.each() if pets is not None else [getattr(self, "window", None)]
        for window in windows:
            config = getattr(window, "config", None)
            reloader = getattr(config, "reload", None)
            if callable(reloader):
                try:
                    if reloader() is False:
                        ok = False
                except Exception:  # noqa: BLE001
                    ok = False
                    logger.debug("pet config reload failed", exc_info=True)
        self.apply_live_settings()
        reload_menu = getattr(self, "reload_menu", None)
        if callable(reload_menu):
            try:
                reload_menu()
            except Exception:  # noqa: BLE001
                logger.debug("external menu reload failed", exc_info=True)
        tray = getattr(self, "tray", None)
        refresh_tray = getattr(tray, "refresh", None)
        if callable(refresh_tray):
            try:
                refresh_tray()
            except Exception:  # noqa: BLE001
                logger.debug("external tray refresh failed", exc_info=True)
        if ok:
            self._config_watch_sig = current
            logger.info("external config reload: %d file(s)", len(changed))
        else:
            # 失败不推进签名：编辑器非原子写入的半截 JSON 下一拍还会重试。
            logger.warning("external config reload incomplete; will retry")

    def start_fullscreen_hide(self) -> None:
        """创建进程内唯一的全屏监视器并按配置门启停（多宠共用一个）。

        只在这里 new，重复调用只做一次「按当前配置重放」——``attach_window`` 在
        重载扩展时会被再次调用，重复建影子实例等于每只宠一个探测表。
        """
        if self.fullscreen_hide is None:
            from .fullscreen_hide import FullscreenHideController

            self.fullscreen_hide = FullscreenHideController(
                self._windows, parent=self.app
            )
            self.fullscreen_hide.fullscreen_changed.connect(
                self._on_fullscreen_changed
            )
        self.apply_fullscreen_hide()

    def apply_fullscreen_hide(self, enabled: bool | None = None) -> None:
        """把「开关 + 当前配置」作用到监视器（设置页实时预览与取消回滚共用）。

        探测器由**两个**用途共用：桌宠隐藏（``auto_hide_fullscreen``）与灵动岛
        隐藏（``island_hide_fullscreen``）。只要任一开着就起表；宠物那一半由
        ``set_hide_pets`` 单独门控，关掉桌宠开关不会连带关掉岛的探测。
        """
        controller = getattr(self, "fullscreen_hide", None)
        if controller is None:
            return
        if enabled is None:
            enabled = bool(self.config.get("auto_hide_fullscreen", True))
        island = bool(self.config.get("island_hide_fullscreen", False))
        controller.set_hide_pets(bool(enabled))
        controller.set_enabled(bool(enabled) or island)

    def _on_fullscreen_changed(self, hit: bool) -> None:
        """全屏翻转：按配置把灵动岛一起藏/恢复（只动我们自己藏的那次）。"""
        self._fullscreen_hit = bool(hit)
        island = getattr(self, "island", None)
        if hit:
            if not bool(self.config.get("island_hide_fullscreen", False)):
                return
            if island is None or not island.isVisible():
                return
            island.set_visible(False)
            self._island_hidden_by_fullscreen = True
            return
        if not self._island_hidden_by_fullscreen:
            return
        self._island_hidden_by_fullscreen = False
        if island is None or not bool(self.config.get("island_enabled", False)):
            return
        try:
            self.apply_island_settings()
        except Exception:  # noqa: BLE001 - 岛恢复失败不许影响桌宠
            logger.exception("failed to restore the island after fullscreen")

    def set_auto_hide_fullscreen(self, enabled: bool, *, persist: bool = True) -> None:
        """全屏自动隐藏开关（菜单/设置/命令共用入口）。"""
        enabled = bool(enabled)
        self.config.set("auto_hide_fullscreen", enabled)
        if persist:
            try:
                self.config.save()
            except Exception:  # noqa: BLE001 - 落盘失败不该让开关失效
                logger.debug("auto hide config save failed", exc_info=True)
        self.apply_fullscreen_hide(enabled)

    def stop_fullscreen_hide(self) -> None:
        controller = getattr(self, "fullscreen_hide", None)
        if controller is not None:
            controller.stop()

    # ------------------------------------------------------------ 灵动岛

    def _island_character_name(self) -> str:
        character_id = str(
            getattr(self.window, "character_id", "") or self.config.get("character") or ""
        )
        spec = self.character_for(character_id) if character_id else None
        return str(getattr(spec, "name", "") or character_id)

    def ensure_island(self):
        if self.island is not None:
            return self.island
        from .island import DynamicIsland

        self.island = DynamicIsland(
            self.config, character_name=self._island_character_name()
        )
        self.island.balance_requested.connect(self.request_balance)
        self.island.settings_requested.connect(lambda: self.open_settings("api"))
        # 卡片按钮与「点胶囊 = 显隐桌宠」共用同一个入口（顺带修掉
        # island_click_action=toggle_pet 只发信号、宿主没接线的死开关）。
        self.island.toggle_pet_requested.connect(self._toggle_pet_visible)
        self.island.clicked.connect(self._toggle_pet_visible)
        self.island.set_avoidance_callback(self._avoid_island_overlap)
        self.island.set_pet_visible(self._any_pet_visible())
        self.island_field = self._build_island_field(self.island)
        self.probe_hub = self._build_probe_hub(self.island)
        if self.probe_hub is not None:
            self.island.set_probe_sync_callback(self.probe_hub.sync)
        return self.island

    def _island_pets(self):
        """碰撞侧要的「所有桌宠」：宠物表可能比岛晚建（懒加载），用回调现取。"""
        manager = getattr(self, "pets", None)
        if manager is not None:
            return manager.each()
        window = getattr(self, "window", None)
        return [window] if window is not None else []

    def _build_island_field(self, island):
        """岛 × 桌宠碰撞：唯一 Qt 协调器，事件驱动、不建定时器。"""
        from .island_collision import IslandField

        try:
            field = IslandField(island, self.config, self._island_pets, parent=self.app)
        except Exception:  # noqa: BLE001 - 碰撞接线失败只影响撞岛手感
            logger.debug("island collision unavailable", exc_info=True)
            return None
        island.set_geometry_changed_callback(field.on_geometry_changed)
        return field

    def _build_probe_hub(self, island):
        """GPU/FPS 探针只在这里创建：采样器零 Qt，宿主负责启停与推送。"""
        from .probes import IslandProbeHub

        def gpu_factory():
            from ..platform.gpu_monitor import GpuMonitor

            return GpuMonitor()

        def fps_factory():
            from ..platform.fps import FpsProbe

            return FpsProbe()

        try:
            return IslandProbeHub(
                island, gpu_factory=gpu_factory, fps_factory=fps_factory, parent=self.app
            )
        except Exception:  # noqa: BLE001 - 探针接线失败只影响 gpu/fps 两段
            logger.debug("island probe hub unavailable", exc_info=True)
            return None

    def _avoid_island_overlap(self, island) -> None:
        """避开当前可见桌宠**身体框**；避让失败时保持桌宠位置不变。

        不能用 ``frameGeometry()``：桌宠窗口四周是大片透明画布，按整窗判重叠
        会让胶囊被远处走位的桌宠反复推开。
        """
        field = getattr(self, "island_field", None)
        if field is not None and field.enabled():
            # 碰撞开启时宠物进不了岛区，避让只会在用户拖着宠物压过来时把胶囊弹到
            # 屏幕角落（主分支没有这个行为）。关掉碰撞则保留旧的「岛让位」语义。
            return
        manager = self.pets
        windows = manager.each() if manager is not None else [self.window]
        obstacles = [
            QRect(*window.body_rect())
            for window in windows
            if window is not None and window.isVisible()
        ]
        island.avoid_overlaps(obstacles)

    def apply_island_settings(self) -> None:
        """按配置显示/刷新/隐藏灵动岛（设置页实时预览与菜单开关共用）。"""
        enabled = bool(self.config.get("island_enabled"))
        island = getattr(self, "island", None)
        if not enabled:
            if island is not None:
                island.stop()
                island.hide()
            field = getattr(self, "island_field", None)
            if field is not None:
                field.reset()
            return
        island = self.ensure_island()
        logger.debug(
            "island apply: metrics=%s style=%s character=%s",
            self.config.get("island_metrics"),
            self.config.get("island_style"),
            self._island_character_name(),
        )
        try:
            island.settings = island.settings.__class__.from_config(
                self.config, character_name=self._island_character_name()
            )
            island.refresh_from_config()
            # 全屏隐藏生效期间不要因为一次「应用设置」把岛拉回全屏画面上；
            # 退出全屏由 _on_fullscreen_changed 统一恢复。
            if self._fullscreen_hit and bool(
                self.config.get("island_hide_fullscreen", False)
            ):
                self._island_hidden_by_fullscreen = True
                island.set_visible(False)
            else:
                island.set_visible(True)
            # 岛可能在后来的某一轮才被启用：启用时按当前可见性补一次，否则状态点
            # 会停在「隐藏」直到下一次显隐变化。
            self._sync_island_pet_visible()
        except Exception:  # noqa: BLE001 - 灵动岛坏了不许拖垮桌宠
            logger.exception("failed to apply island settings")

    def toggle_dynamic_island(self) -> None:
        value = not bool(self.config.get("island_enabled"))
        self.config.set("island_enabled", value)
        try:
            self.config.save()
        except Exception:  # noqa: BLE001
            logger.debug("island config save failed", exc_info=True)
        self.apply_island_settings()
        self._notify(
            None,
            "灵动岛已开启（点胶囊展开，拖动能换位置）" if value else "灵动岛已关闭",
        )

    def _apply_live_to(self, window) -> None:
        window_config = getattr(window, "config", None)
        # Global values are read from the process config; pet-local values are
        # read from the window's own profile.  The old implementation copied
        # every key from the primary profile, which made a child settings
        # window silently edit the wrong pet.
        global_config = self.config
        pet_config = window_config or self.config
        if window_config is not None:
            for key in SHARED_KEYS:
                if key in global_config.data:
                    window_config.set(key, global_config.get(key))
        character = str(pet_config.get("character") or "")
        if character and character != getattr(window, "character_id", ""):
            window.set_character(character, persist=False)
        scale = float(pet_config.get("scale") or 0.72)
        state = getattr(window, "state", None)
        current_scale = float(getattr(state, "scale", scale))
        if abs(scale - current_scale) > 1e-9:
            window.set_scale(scale, persist=False)
        speed_setter = getattr(window, "apply_playback_speed", None)
        if callable(speed_setter):
            speed_setter(float(pet_config.get("playback_speed") or 1.0))
        on_top = bool(pet_config.get("always_on_top"))
        if on_top != bool(getattr(window, "always_on_top", on_top)):
            window.set_always_on_top(on_top, persist=False)
        click_through = bool(global_config.get("click_through"))
        if click_through != bool(getattr(window, "click_through", click_through)):
            window.set_click_through(click_through, persist=False)
        edge_probe = bool(pet_config.get("edge_probe_enabled"))
        if hasattr(window, "set_edge_probe_enabled"):
            window.set_edge_probe_enabled(edge_probe, persist=False)
        stream = bool(global_config.get("stream_capture_mode"))
        keycolor = bool(global_config.get("stream_capture_keycolor"))
        key_color = str(global_config.get("stream_key_color") or "#00FF00")
        mode_changed = stream != bool(
            getattr(window, "stream_capture_mode", stream)
        ) or keycolor != bool(getattr(window, "stream_capture_keycolor", keycolor))
        if mode_changed:
            window.set_stream_capture_mode(
                stream, keycolor=keycolor, persist=False
            )
        else:
            color_setter = getattr(window, "set_stream_key_color", None)
            current_color = getattr(window, "stream_key_color", None)
            current_name = (
                current_color.name()
                if hasattr(current_color, "name")
                else str(current_color or "")
            )
            if callable(color_setter) and key_color.upper() != current_name.upper():
                color_setter(key_color, persist=False)

    def install_hotkeys(self) -> None:
        from ..platform.desktop import capabilities
        if not capabilities()["global_hotkeys"].supported:
            return
        if self.hotkeys is None:
            self.hotkeys = GlobalHotkeyService(self.app)
            self.hotkeys.install()
        for kind, key in HOTKEY_CONFIGS.items():
            self.set_hotkey(str(self.config.get(key) or ""), persist=False, kind=kind)

    def set_hotkey(
        self, text: str, *, persist: bool = True, kind: str = "toggle_pet"
    ) -> tuple[bool, str]:
        key = HOTKEY_CONFIGS.get(str(kind))
        if key is None:
            return False, "未知的快捷键类型"
        normalized = hotkey_spec.normalize(text)
        if persist:
            self.config.set(key, normalized)
            self.config.save()
        if self.hotkeys is None:
            return True, ""
        ok, message = self.hotkeys.apply(
            normalized, self._hotkey_callback(kind), name=str(kind)
        )
        if not ok:
            logger.warning("无法注册全局快捷键 %s(%s)：%s", normalized, kind, message)
        return ok, message

    @property
    def keyboard_drive_target(self):
        controller = getattr(self, "_keyboard_drive", None)
        return getattr(controller, "target", None)

    def toggle_keyboard_drive(self, window=None) -> None:
        """开启/关闭键盘控制移动；同一时刻只控制一只宠。"""
        from .keyboard_drive import KeyboardDriveController
        from ..platform import keyboard_state

        target = (
            window
            or getattr(self, "_active_window", None)
            or getattr(self, "window", None)
        )
        if target is None:
            return

        def notify(text: str) -> None:
            say = getattr(target, "say", None)
            if not callable(say):
                return
            try:
                say(text, 3600)
            except Exception:  # noqa: BLE001 - 提示失败不影响模式切换
                pass

        if not keyboard_state.supported():
            notify("键盘控制目前只支持 Windows")
            return
        controller = getattr(self, "_keyboard_drive", None)
        if controller is None:
            parent = getattr(self, "app", None)
            controller = KeyboardDriveController(parent)
            self._keyboard_drive = controller
        if controller.target is target:
            controller.stop()
            notify("键盘控制已关闭")
            return
        controller.set_target(target)
        notify(
            "键盘控制已开启：W/A/S/D 或方向键移动，松手播放收尾；"
            "再按快捷键或右键「控制移动」关闭"
        )

    def _hotkey_callback(self, kind: str):
        if kind == "toggle_pet":
            return self._toggle_pet_visible
        if kind == "keyboard_move":
            return self.toggle_keyboard_drive
        command = HOTKEY_COMMANDS.get(str(kind))
        if command is None:
            return lambda: None
        owner, command_id = command
        return lambda: self.run_feature_command(owner, command_id)

    def _toggle_pet_visible(self) -> None:
        if self.pets is not None:
            visible = not self.pets.primary.isVisible() if self.pets.primary is not None else True
            self.pets.set_visible_all(visible)
            self._sync_island_pet_visible()
            return
        if self.window is not None:
            self.window.set_visible(not self.window.isVisible())
            self._sync_island_pet_visible()

    def open_settings(self, initial_page: str | None = None, *, window=None) -> bool:
        from .settings.dialog import SettingsDialog

        dialog = self.settings_dialog
        target = window or self._active_window or self.window
        if dialog is not None and getattr(dialog, "target_window", None) is not target:
            # One non-modal dialog remains the single source of truth.  Commit
            # the old target before rebuilding it for the pet that was clicked.
            dialog.close()
            if self.settings_dialog is dialog:
                self.settings_dialog = None
            dialog.deleteLater()
            dialog = None
        selected = True
        if dialog is None:
            dialog = SettingsDialog(self, initial_page=initial_page, target_window=target)
            dialog.finished.connect(lambda _result, d=dialog: self._settings_closed(d))
            self.settings_dialog = dialog
            if initial_page:
                selected = bool(dialog.select_page(initial_page))
        elif initial_page:
            selected = bool(dialog.select_page(initial_page))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return selected

    def navigate_settings(self, page_key: str) -> bool:
        return bool(self.open_settings(page_key))

    def _settings_closed(self, dialog) -> None:
        if self.settings_dialog is dialog:
            self.settings_dialog = None
        dialog.deleteLater()

    def uninstall_mod(self, mod_id: str) -> tuple[bool, str]:
        """卸载一个扩展：先撤运行时与菜单贡献，再删受管文件，最后重扫。

        个人数据（``feature-data/<id>``、配置键、钥匙串）一律保留；安装器投放的
        ``.trusted`` 包同样可以卸载（只删 ``{app}\\mods\\<id>``）。
        """
        from ..mods import install as mod_install

        target = next(
            (
                mod
                for mod in (getattr(self.load_result, "mods", ()) or ())
                if str(getattr(mod, "id", "")) == str(mod_id)
            ),
            None,
        )
        if target is None:
            return False, f"扩展未安装：{mod_id}"
        path = Path(getattr(target, "path", "") or "")
        if paths.is_read_only_bundle_path(path):
            return False, "随包扩展不可卸载，请在扩展管理中停用。"
        if self.features is not None:
            self.features.stop_owner(str(mod_id))
        self.menu_model.unregister_owner(str(mod_id))
        self._drop_modules_under(path)
        ok, message = mod_install.remove_at(path, root=self.root)
        if ok:
            self.reload_mods()
        return ok, message

    @staticmethod
    def _drop_modules_under(*paths_to_clear: Path) -> None:
        """丢掉 ``__file__`` 落在该扩展目录下的模块，避免重装后复用旧模块对象。"""
        roots = set()
        for path in paths_to_clear:
            try:
                roots.add(Path(path).resolve())
            except OSError:
                continue
        # Entry points are imported from resolved paths. Only resolve candidates
        # inside a pack, never reopen every system module for every directory.
        for name, module in list(sys.modules.items()):
            location = getattr(module, "__file__", None)
            if not location:
                continue
            try:
                file_path = Path(location).absolute()
                if file_path not in roots and roots.isdisjoint(file_path.parents):
                    continue
                file_path = file_path.resolve()
            except OSError:
                continue
            if file_path in roots or not roots.isdisjoint(file_path.parents):
                sys.modules.pop(name, None)

    def reload_mods_async(self, done, *, content_only=False, feature_id="") -> None:
        """Scan while the old scene keeps running. Publish only the latest snapshot."""
        self._reload_generation += 1
        generation = self._reload_generation
        options = self._content_options()

        def publish(future):
            if self._closing:
                return
            if generation != self._reload_generation or options != self._content_options():
                done("配置已变化，请重新加载")
                return
            try:
                snapshot = future.result()
                self._apply_reload(snapshot, content_only=content_only, feature_id=feature_id)
            except Exception as exc:  # noqa: BLE001
                logger.exception("DLC reload failed")
                done(str(exc) or type(exc).__name__)
                return
            done(None)

        future = self._update_executor.submit(_collect, **options)
        future.add_done_callback(lambda f: QTimer.singleShot(0, self.app, lambda: publish(f)))

    def reload_mods(self) -> None:
        self._reload_generation += 1
        self._apply_reload(_collect(**self._content_options()))

    def _apply_reload(self, snapshot, *, content_only=False, feature_id="") -> None:
        # A brand new feature needs only its own factory. Replacements and
        # permission changes still use the complete listener teardown path.
        added = None
        if feature_id and self.features is not None and self.load_result is not None:
            old = [m for m in self.load_result.mods if m.kind == "feature"]
            new = [m for m in snapshot[1].mods if m.kind == "feature"]
            if (
                feature_id not in self.features.features
                and [m for m in new if m.id != feature_id] == old
            ):
                added = next((
                    m for m in new if m.id == feature_id and m.enabled
                    and m.manifest.execution == "host-only" and m.manifest.entrypoint
                ), None)
        rebuild = not content_only and added is None
        if rebuild:
            self._stop_mods_for_reload()
        self._apply_content(snapshot)
        if added is not None:
            self._drop_modules_under(added.path)
            self.diagnostics.extend(self.features.load(
                pack=added.path, owner=added.id, entrypoint=added.manifest.entrypoint, config={},
            ))
            self._register_feature_menus()
            self.apply_island_settings()
        targets = self.pets.each() if self.pets is not None else ([self.window] if self.window else [])
        for window in targets:
            target = window.config.get("character") or self.config.get("character")
            character = self.character_for(target)
            if rebuild or character != getattr(window, "character", None):
                window.reload_characters(character)
                window.config.set("character", target)
        if self.window is not None:
            if rebuild:
                self.attach_window(self.window)
            self.reload_menu()
        if self.tray is not None:
            self.tray.refresh()
        self._refresh_open_settings_mods(rebuild_features=not content_only)
        if feature_id and self.window is not None and feature_id not in self.features.features:
            reason = next(
                (s for s in self.diagnostics if s.startswith(feature_id + ":")),
                f"扩展 {feature_id} 未能启动",
            )
            raise RuntimeError(reason)

    def _stop_mods_for_reload(self) -> None:
        if self.features is not None:
            # 换 adapter 前先摘掉旧监听：否则一次点击会同时打到新旧两个运行时。
            ports = getattr(self.features, "ports", None)
            detach_all = getattr(getattr(ports, "interaction", None), "detach_all", None)
            if callable(detach_all):
                try:
                    detach_all()
                except Exception:  # noqa: BLE001 - 摘监听失败不该阻止重载
                    logger.warning("interaction detach failed", exc_info=True)
            for owner in list(self.features.features):
                self.menu_model.unregister_owner(owner)
            self.features.stop()
            self.features = None
        # 丢掉扩展目录下的模块：不丢的话 `from .runtime import X` 仍命中旧对象，
        # 「已重新加载」实际跑的还是旧代码（审计 AUD-14）。
        packs = []
        for base in (
            *paths.user_mods_dirs(self.root),
            *dlc_state.registered_mod_dirs(self.root),
            paths.builtin_features_dir(),
        ):
            try:
                children = sorted(Path(base).iterdir())
            except OSError:
                continue
            for child in children:
                if child.is_dir():
                    packs.append(child)
        self._drop_modules_under(*packs)

    def open_data_dir(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    def set_all_visible(self, visible: bool) -> None:
        pets = getattr(self, "pets", None)
        if pets is not None:
            pets.set_visible_all(bool(visible))
        elif getattr(self, "window", None) is not None:
            self.window.set_visible(bool(visible))
        # 状态点五态里的「隐藏」由宠物可见性派生（托盘隐藏 → 空心中性色）。
        self._sync_island_pet_visible()
        if getattr(self, "tray", None) is not None:
            QTimer.singleShot(0, self.tray.refresh)

    def _sync_island_pet_visible(self) -> None:
        """把「还有没有桌宠露着」推给灵动岛（隐藏态的派生来源）。

        可见性有四条改法：托盘「显示/隐藏桌宠」、全局快捷键、托盘逐宠开关、桌宠右键
        隐藏。全部收口到本方法，否则状态点的「隐藏」态只在其中一条路上成立。
        """
        island = getattr(self, "island", None)
        setter = getattr(island, "set_pet_visible", None)
        if not callable(setter):
            return
        try:
            setter(self._any_pet_visible())
        except Exception:  # noqa: BLE001 - 状态点坏了不许挡住显隐
            logger.debug("island pet visibility failed", exc_info=True)

    def _any_pet_visible(self) -> bool:
        pets = getattr(self, "pets", None)
        windows = pets.each() if pets is not None else [getattr(self, "window", None)]
        return any(window is not None and window.isVisible() for window in windows)

    def notify_agent_state(self, state: str, *, source: str = "core") -> None:
        """把「AI 工作中/完成/出错」推给灵动岛状态点（未启用灵动岛时静默）。

        ``source`` 是来源名（chat / screen / ...）：岛按来源归并（错误 > 待确认 > 工作），
        所以截图收尾发 idle 不会把仍在流式回答的对话一起关掉。
        """
        pets = getattr(self, "pets", None)
        windows = (
            pets.each()
            if pets is not None
            else [getattr(self, "window", None)]
        )
        for window in windows:
            work_setter = getattr(window, "set_work_state", None)
            if not callable(work_setter):
                continue
            try:
                work_setter(state)
            except Exception:  # noqa: BLE001 - 动画锁坏了不许影响岛/主流程
                logger.debug("work animation state failed", exc_info=True)

        island = getattr(self, "island", None)
        setter = getattr(island, "set_agent_state", None)
        if not callable(setter):
            return
        try:
            setter(state, source=source)
        except TypeError:
            try:
                setter(state)
            except Exception:  # noqa: BLE001
                logger.debug("island agent state failed", exc_info=True)
        except Exception:  # noqa: BLE001 - 状态点坏了不许影响主流程
            logger.debug("island agent state failed", exc_info=True)

    def toggle_all_visible(self) -> None:
        pets = getattr(self, "pets", None)
        windows = pets.each() if pets is not None else ([self.window] if self.window else [])
        visible = any(window.isVisible() for window in windows if window is not None)
        self.set_all_visible(not visible)

    def recenter_primary(self) -> None:
        """Immediate command, including when settings are editing a secondary pet."""
        window = getattr(self.pets, "primary", None) or self.window
        if window is None or not window.recenter():
            return
        from ..storage.config_lock import config_write_lock

        config = window.config
        fields = ("screen_name", "rx", "ry", "body_rx", "body_ry", "pos_x", "pos_y", "positions")
        updated = {name: config.get(name) for name in fields}
        dialog = self.settings_dialog
        if dialog is not None and dialog.target_window is window:
            dialog.commit_pet_recovery(updated)
        # A settings window may still have unrelated live preview changes.
        # Persist only geometry and merge it with the most recent disk values.
        try:
            with config_write_lock(config.root):
                disk = Config.load(config.root, filename=config.path.name, persist=False)
                if any(r.status == "skipped_invalid" for r in disk.migration_records):
                    raise ValueError("invalid on-disk profile")
                disk.data.update(updated)
                disk.save()
        except (OSError, ValueError):
            logger.warning("Cannot save primary pet position", exc_info=True)
            window.say("已复位，但无法保存位置。请检查配置目录。")

    def build_tray_menu(self, _parent=None):
        """托盘右键菜单：隐藏后只靠鼠标也能把桌宠叫回来。"""
        from PySide6.QtWidgets import QMenu

        from .menu_style import install_check_layer, menu_stylesheet

        menu = QMenu(_parent)
        menu.setStyleSheet(menu_stylesheet())
        self.populate_tray_menu(menu)
        # 每次弹出前原地重建动作（不替换 QMenu 对象，避免 Qt 正要显示时菜单被销毁）。
        menu._petcore_refresh = lambda: self.populate_tray_menu(menu)
        menu.aboutToShow.connect(menu._petcore_refresh)
        # 勾选标记由行尾层画（QSS 的 indicator 只剩 1px）：必须装在重建钩子**之后**，
        # 这样每次重建出来的新 QAction 才会在下一次 aboutToShow 里补接 `toggled`。
        # 托盘是「开启鼠标穿透后唯一能关回来的入口」，勾选丢了等于状态不可见。
        install_check_layer(menu)
        return menu

    def populate_tray_menu(self, menu) -> None:
        # clear() removes actions, not the QMenus explicitly parented to this
        # persistent tray menu. Retire only its previous submenu generation.
        retired = [action.menu() for action in menu.actions() if action.menu() is not None]
        menu.clear()
        for submenu in retired:
            if submenu.parent() is menu:
                submenu.deleteLater()
        pets = getattr(self, "pets", None)
        windows = pets.each() if pets is not None else ([self.window] if self.window else [])
        visible = any(window.isVisible() for window in windows if window is not None)
        toggle = menu.addAction("隐藏桌宠" if visible else "显示桌宠")
        connect_action(toggle, lambda _checked=False: self.toggle_all_visible())
        center = menu.addAction("桌宠复位")
        center.setToolTip("显示主桌宠并移到主屏幕正中央")
        center.setEnabled(self.window is not None)
        connect_action(center, lambda _checked=False: self.recenter_primary())
        click_through = menu.addAction("鼠标穿透")
        click_through.setCheckable(True)
        click_through.setChecked(self.all_click_through())
        click_through.setToolTip("鼠标点击穿过桌宠；关闭也要从这里操作")
        connect_action(click_through,
            lambda checked=False: self.set_all_click_through(bool(checked))
        )
        if len(windows) > 1:
            all_visible = menu.addAction("显示全部")
            connect_action(all_visible, lambda _checked=False: self.set_all_visible(True))
            all_hidden = menu.addAction("隐藏全部")
            connect_action(all_hidden, lambda _checked=False: self.set_all_visible(False))

        menu.addSeparator()
        balance = menu.addAction("显示余额")
        connect_action(balance, lambda _checked=False: self.request_balance(force=True))
        update = menu.addAction("检查更新")
        connect_action(update, lambda _checked=False: self.check_for_updates())
        settings = menu.addAction("桌宠设置")
        connect_action(settings, lambda _checked=False: self.open_settings())
        data = menu.addAction("打开数据目录")
        connect_action(data, lambda _checked=False: self.open_data_dir())
        reload_action = menu.addAction("重新加载扩展")
        connect_action(reload_action, lambda _checked=False: self.reload_mods())

        if pets is not None and len(windows) > 1:
            menu.addSeparator()
            for slot, window in sorted(pets.windows.items()):
                label = "主桌宠" if slot == 0 else f"桌宠 {slot}"
                submenu = add_submenu(menu, label)
                state = submenu.addAction(
                    "隐藏" if window.isVisible() else "显示"
                )
                connect_action(state,
                    lambda _checked=False, w=window: self._toggle_one(w)
                )
                corner = submenu.addAction("回到右下角")
                connect_action(corner, lambda _checked=False, w=window: w.return_corner())
                if slot != 0:
                    quit_one = submenu.addAction("退出这只")
                    connect_action(quit_one,
                        lambda _checked=False, w=window: w.quit_from_menu()
                    )

        menu.addSeparator()
        quit_action = menu.addAction("退出")
        connect_action(quit_action, lambda _checked=False: self.quit_app())

    def _toggle_one(self, window) -> None:
        window.set_visible(not window.isVisible())
        self._sync_island_pet_visible()
        tray = getattr(self, "tray", None)
        if tray is not None:
            QTimer.singleShot(0, tray.refresh)

    def _windows(self):
        pets = getattr(self, "pets", None)
        if pets is not None:
            try:
                return [window for window in pets.each() if window is not None]
            except Exception:
                logger.debug("listing pets failed", exc_info=True)
        return [self.window] if self.window is not None else []

    def all_click_through(self) -> bool:
        """全部桌宠都开了鼠标穿透才算勾选（部分开启按未勾选处理）。"""
        windows = self._windows()
        if not windows:
            return False
        return all(bool(getattr(window, "click_through", False)) for window in windows)

    def set_all_click_through(self, value: bool) -> None:
        """托盘菜单唯一的「鼠标穿透」开关：一次作用到所有桌宠。"""
        windows = self._windows()
        for window in windows:
            setter = getattr(window, "set_click_through", None)
            if not callable(setter):
                continue
            try:
                setter(bool(value))
            except Exception:
                logger.exception("failed to set click-through on %r", window)
        target = getattr(self, "_active_window", None) or self.window
        say = getattr(target, "say", None)
        if callable(say):
            message = (
                "已开启鼠标穿透，可从托盘菜单关闭"
                if value
                else "已关闭鼠标穿透，恢复桌宠鼠标交互"
            )
            try:
                say(message, 5000)
            except Exception:
                logger.debug("click-through notice failed", exc_info=True)
        # 不在托盘动作里 refresh：菜单弹出期间 clear() 会删掉正在发信号的 QAction。
        # 勾选状态由下一次 aboutToShow 的原地重建刷新。

    def close_dialogs(self) -> None:
        for attribute in ("settings_dialog",):
            dialog = getattr(self, attribute, None)
            if dialog is None:
                continue
            try:
                dialog.close()
            except Exception:
                logger.debug("failed to close dialog", exc_info=True)
            if getattr(self, attribute, None) is dialog:
                setattr(self, attribute, None)

    def pause_for_session(self) -> None:
        """锁屏/睡眠：停播放与碰撞（窗口不隐藏，解锁后原地续播）。"""
        asr = getattr(self, "asr", None)
        if asr is not None:
            try:
                asr.cancel()
            except Exception:  # noqa: BLE001
                logger.debug("pause asr failed", exc_info=True)
        manager = getattr(self, "pets", None)
        if manager is not None:
            try:
                manager.pause_for_session()
            except Exception:  # noqa: BLE001 - 挂起路径不许被单只宠拖垮
                logger.debug("pause for session failed", exc_info=True)

    def resume_after_session(self) -> None:
        manager = getattr(self, "pets", None)
        if manager is not None:
            try:
                manager.resume_after_session()
            except Exception:  # noqa: BLE001
                logger.debug("resume after session failed", exc_info=True)

    def quit_app(self) -> None:
        self._closing = True
        self._dlc_check_cancel.set()
        self.cancel_update()
        try:
            self.local_llm.shutdown()
        except Exception:  # noqa: BLE001
            logger.debug("local llm shutdown failed", exc_info=True)
        self.close_dialogs()
        self.chat.close_windows()
        self.stop_fullscreen_hide()
        try:
            cancel_community_jobs(0.5)
        except Exception:  # noqa: BLE001 - 退出路径不能被刷新线程拖住
            logger.debug("community refresh cancel failed", exc_info=True)
        hub = getattr(self, "probe_hub", None)
        if hub is not None:
            try:
                hub.shutdown()
            except Exception:  # noqa: BLE001
                logger.debug("probe hub shutdown failed", exc_info=True)
        if self.island is not None:
            try:
                self.island.stop()
                self.island.hide()
            except Exception:  # noqa: BLE001
                logger.debug("island shutdown failed", exc_info=True)
        if self.island_field is not None:
            self.island_field.reset()
        self.balance_presenter.shutdown()
        asr = getattr(self, "asr", None)
        if asr is not None:
            try:
                asr.shutdown()
            except Exception:  # noqa: BLE001
                logger.debug("asr shutdown failed", exc_info=True)
        self._update_executor.shutdown(wait=False, cancel_futures=True)
        self.worker_host.shutdown_all()
        report = self.market_jobs.shutdown_all(2000)
        if report.timed_out:
            logger.warning("market jobs still running during quit: %s", report)
        if self.features is not None:
            self.features.stop()
            self.features = None
        ports = self.ports
        if ports is not None:
            for service in (ports.reminders, ports.speech, ports.audio):
                close = getattr(service, "close", None)
                if callable(close):
                    close()
        memory = getattr(self, "memory", None)
        if memory is not None:
            try:
                memory.stop()
            except Exception:
                logger.debug("memory stop failed", exc_info=True)
        webhook = getattr(self, "webhook", None)
        if webhook is not None:
            try:
                webhook.close()
            except Exception:
                logger.debug("webhook close failed", exc_info=True)
        router = getattr(self, "audio_output", None)
        if router is not None:
            try:
                router.close()
            except Exception:
                logger.debug("audio router close failed", exc_info=True)
        self.app.quit()


def _install_tray(host: CoreHost) -> TrayIcon:
    icon = paths.legacy_asset_root() / "icon.ico"
    tray = TrayIcon(
        host.build_tray_menu,
        icon,
        host.toggle_all_visible,
        None,
    )
    tray.show()
    from PySide6.QtWidgets import QSystemTrayIcon
    if not QSystemTrayIcon.isSystemTrayAvailable() and QApplication.platformName() not in ("offscreen", "minimal"):
        from .recovery import RecoveryWindow
        host.recovery_window = RecoveryWindow(host)
        host.recovery_window.show()
    return tray


def _wire_screens(app: QApplication, manager) -> None:
    def refresh(*_args) -> None:
        QTimer.singleShot(0, manager.handle_screens_changed)

    def watch(screen):
        screen.geometryChanged.connect(refresh)
        screen.availableGeometryChanged.connect(refresh)
        screen.logicalDotsPerInchChanged.connect(refresh)
    for screen in app.screens():
        watch(screen)
    app.screenAdded.connect(lambda screen: (watch(screen), refresh()))
    app.screenRemoved.connect(refresh)
    app.primaryScreenChanged.connect(refresh)


def run(
    config: Config,
    *,
    root: Path,
    mod_dirs,
    instance: str | None = None,
    cache_root: Path | None = None,
    boot_t0: float | None = None,
    config_ms: float | None = None,
) -> int:
    """GUI 主启动流程：按 7 个里程碑完成初始化并进入 `app.exec()` 事件循环。"""
    # ① 日志与缓存根绑定 + 启动分段耗时埋点工具 `mark()`
    setup_logging(paths.logs_dir(root))
    if cache_root is not None:
        paths.set_cache_root(cache_root, data_root=root)
    elif paths.cache_root() is None:
        paths.set_cache_root(root, data_root=root)
    started = time.perf_counter()
    stages: list[tuple[str, float]] = []

    def mark(name: str, since: float | None = None) -> None:
        origin = started if since is None else since
        stages.append((name, (time.perf_counter() - origin) * 1000.0))

    if boot_t0 is not None:
        # 解释器引导 + 全部导入 + Config.load 之前的那段：以前完全没有埋点。
        mark("bootstrap", boot_t0)
    if config_ms is not None:
        # Config.load 自身（不含之后 import ui.app 的时间；后者算在 bootstrap 里）。
        stages.append(("config", float(config_ms)))

    # ② 创建 QApplication、统一主题高亮色与图标；关掉最后一个普通窗口时不退出进程
    from ..platform import autostart, macos, window_policy
    from ..platform.desktop import prepare_environment
    prepare_environment()
    window_policy.configure_application()
    if sys.platform in ("linux", "darwin") and QApplication.instance() is None:
        # Qt WebEngine needs a sharing-compatible graphics context before app creation.
        try:
            from PySide6.QtWebView import QtWebView
            QtWebView.initialize()
        except (ImportError, RuntimeError, OSError):
            logger.warning("QtWebView initialization unavailable")
    app = QApplication.instance() or QApplication(sys.argv)
    macos.configure_application()
    autostart.configure(root=root, instance=instance, working_directory=paths.repo_root())
    app.setApplicationName(f"dsh-pet-core-{instance}" if instance else "dsh-pet-core")
    app.setQuitOnLastWindowClosed(False)
    palette = app.palette()
    accent = QColor("#0a84ff")
    palette.setColor(QPalette.ColorRole.Highlight, accent)
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    accent_role = getattr(QPalette.ColorRole, "Accent", None)
    if accent_role is not None:
        palette.setColor(accent_role, accent)
    app.setPalette(palette)
    icon_path = paths.legacy_asset_root() / "icon.ico"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    mark("qapp")

    # ③ 单实例文件锁：同一数据目录只允许一个桌宠进程运行
    lock = QLockFile(str(root / "petcore.lock"))
    lock.setStaleLockTime(0)
    root.mkdir(parents=True, exist_ok=True)
    if not lock.tryLock(100):
        logger.warning("another petcore instance is already running")
        return 0
    mark("lock")

    # 上次搬迁留下的旧目录：启动已经成功，后台删掉即可（失败只记日志、下次再试）。
    if storage_roots.read_journal(root) is not None:
        threading.Thread(
            target=storage_roots.cleanup_moved_source,
            args=(root,),
            name="petcore-root-cleanup",
            daemon=True,
        ).start()

    # ④ 装配 CoreHost + PetManager，创建主宠窗口并只接最小壳（确保首帧立刻可画）
    host = CoreHost(app, config, root, mod_dirs)
    mark("host")
    manager = PetManager(host, root, config)
    host.pets = manager
    character = host.character_for(str(config.get("character") or ""))
    window = manager.create_primary(character)
    mark("character")
    host.window = window
    host.attach_window_shell(window)
    mark("attach")
    # ⑤ 启动记忆服务、恢复上次保存的子宠、加载核心菜单、安装系统托盘与全局快捷键
    host.memory.start()
    manager.restore()
    host.reload_menu()
    host.tray = _install_tray(host)
    host.install_hotkeys()
    mark("restore")

    # ⑥ 首帧绘制后 120ms 启动三拍异步扩展加载（内置 → 用户 Mod → 菜单/灵动岛），
    #    并挂起全屏检测、2s 配置热监听、后台帧序列供给、DLC 检查与会话休眠监听
    def load_features_after_start() -> None:
        features_t0 = time.perf_counter()
        steps = tuple(host.feature_load_steps())

        def run_step(index: int = 0) -> None:
            if index < len(steps):
                try:
                    steps[index]()
                except Exception:  # noqa: BLE001 - 扩展加载失败不许拖垮启动
                    logger.warning("feature load step failed", exc_info=True)
                QTimer.singleShot(0, lambda: run_step(index + 1))
                return
            host.reload_menu()
            elapsed = (time.perf_counter() - features_t0) * 1000.0
            stages.append(("features", elapsed))
            logger.info("扩展加载耗时 features=%.0fms", elapsed)

        run_step()

    # 首帧之后再做扩展导入与灵动岛构造：窗口已经能响应点击，菜单/岛稍后补齐。
    # 120ms 是给事件循环先处理首帧绘制（0ms 定时器可能排在 paint 之前）。
    QTimer.singleShot(120, load_features_after_start)
    # 全屏自动隐藏：单实例监视器，1 Hz 探测；配置门关闭时不建定时器。
    host.start_fullscreen_hide()
    host.start_config_watch()
    if str(config.get("frameseq") or "auto") != "off":
        from ..media.provision import start_background_provision

        start_background_provision(host)
    if QApplication.platformName() not in ("offscreen", "minimal") or str(
        config.get("dlc_index_url") or ""
    ).strip():
        QTimer.singleShot(5000, host.schedule_dlc_check)
    QTimer.singleShot(2000, host.schedule_local_llm_autostart)

    watcher = SessionWatcher(
        manager.shutdown,
        app,
        on_lock=host.pause_for_session,
        on_unlock=host.resume_after_session,
        hwnd_provider=(
            lambda: int(manager.primary.winId())
            if manager.primary is not None
            else 0
        ),
    )
    watcher.install()
    _wire_screens(app, manager)
    logger.info(
        "启动耗时 %s",
        " ".join(f"{name}={milliseconds:.0f}ms" for name, milliseconds in stages),
    )

    # ⑦ 注册退场清理钩子（关子进程/停线程/停扩展/藏托盘），正式进入 Qt 主事件循环
    def finish() -> None:
        host._closing = True
        host._dlc_check_cancel.set()
        host.cancel_update()
        try:
            host.local_llm.shutdown()
        except Exception:  # noqa: BLE001
            logger.debug("local llm shutdown during aboutToQuit failed", exc_info=True)
        host.stop_fullscreen_hide()
        if host.hotkeys is not None:
            host.hotkeys.uninstall()
        host.close_dialogs()
        try:
            cancel_community_jobs(0.5)
        except Exception:  # noqa: BLE001
            logger.debug("community refresh cancel failed", exc_info=True)
        manager.shutdown()
        host.worker_host.shutdown_all()
        host.balance_presenter.shutdown()
        host._update_executor.shutdown(wait=False, cancel_futures=True)
        report = host.market_jobs.shutdown_all(2000)
        if report.timed_out:
            logger.warning("market jobs still running during aboutToQuit: %s", report)
        if host.features is not None:
            host.features.stop()
        if host.tray is not None:
            host.tray.hide()
        watcher.remove()

    app.aboutToQuit.connect(finish)
    return app.exec()
