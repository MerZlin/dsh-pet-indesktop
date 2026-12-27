from __future__ import annotations

import json
import logging
import os
import threading
import time
import weakref

import shiboken6
from PySide6.QtCore import QTimer

from .. import feature_activation as feature_activation_mod
from ..persona_phrases import PhrasePicker
from .background_result import BackgroundResult


_persona_pickers = weakref.WeakKeyDictionary()


def _presentation_available(host) -> bool:
    """这个宿主现在还能不能承载一次**呈现**（迟到的服务结果用）。

    ``_SpriteServicePresenter``（overlay 菜单的手动余额/天气落点）自带"发起的那一只
    还在吗"的判据；普通宿主（PetWindow / 壳 / 测试替身）没有这一面，一律按可用——
    它们本来就是"这一份就是唯一落点"的形态。判据是对象身份（同一槽重建出来的是另一只
    宠），比槽号 + 代次更强：旧结果绝不投给新住客（规范 §一「关闭后的迟到结果」）。
    """
    check = getattr(host, "presentation_available", None)
    if not callable(check):
        return True
    try:
        return bool(check())
    except RuntimeError:
        # 已销毁的原生窗口/壳：按不可用处理（不冒险触碰）
        return False


class _BalanceBridge(BackgroundResult):
    def __init__(self, win, owner=None):
        super().__init__()
        self.win = win
        self.owner = owner
        self.done.connect(self._show)

    def _show(self, ok: bool, payload) -> None:
        # 异步回调可能晚于窗口销毁（切角色/退出），先探活再触碰 Qt 对象
        if self.win is None or not shiboken6.isValid(self.win):
            return
        if not _presentation_available(self.win):
            # 发起的那一只已经不在了（或换成了另一只）：**只取消这次呈现**。
            # 数据侧不受影响——内存/文件缓存由 worker 落好，岛卡片是全局面，
            # 用户问的余额信息仍然到位（规范 §一「只取消宠物呈现」）。
            logging.info("余额结果到达时发起桌宠已不在，取消本次呈现（缓存仍更新）")
            if ok and self.owner is not None and hasattr(self.owner, "_update_island_balance"):
                self.owner._update_island_balance(payload)
            return
        if not ok:
            self.win.show_bubble(str(payload), duration_ms=6000)
            return
        _show_balance_payload(self.win, payload)
        if self.owner is not None and hasattr(self.owner, "_update_island_balance"):
            self.owner._update_island_balance(payload)


class _QuietBalanceBridge(BackgroundResult):
    """灵动岛卡片展开时的静默余额查询：只更新岛卡片，不冒泡、不播余额动画。"""

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.done.connect(self._apply)

    def _apply(self, ok: bool, payload) -> None:
        owner = self.owner
        island = getattr(owner, "island", None) if owner is not None else None
        if island is None or not shiboken6.isValid(island):
            return
        if ok:
            owner._update_island_balance(payload, animate=False)
        else:
            island.set_balance_info(owner._island_tier_hint(), "余额查询失败")


def _persona_picker(win):
    """Return an application-owned picker without extending PetWindow state."""
    try:
        picker = _persona_pickers.get(win)
    except (TypeError, RuntimeError):
        picker = None
    if picker is None:
        picker = PhrasePicker()
        try:
            _persona_pickers[win] = picker
        except (TypeError, RuntimeError):
            pass
    return picker


def _persona_text(win, key: str, fallback: str, **values) -> str:
    """Render a configured persona phrase for application-level messages."""
    cfg = getattr(win, "cfg", None)
    if cfg is None:
        return fallback.format(**values)
    mode = str(cfg.get("dialogue_mode", "legacy") or "legacy")
    picker = _persona_picker(win)
    if mode == "custom":
        text = picker.custom(cfg.get("dialogue_phrases", {}), key, fallback, **values)
        # 与内置模式同语义：未命中自定义文案时回退并填充占位符（含 {text} 等）。
        # 此前直接 return 会把未格式化的 fallback 露出字面量 {…}。
        return fallback.format(**values) if text is fallback else text
    # legacy / whale_maid：命中内置 JSON 预设即渲染，未命中回退调用方原文案
    text = picker.get(mode, key, fallback, **values)
    return fallback.format(**values) if text is fallback else text


def _show_balance_payload(win, payload) -> None:
    """展示余额气泡（含峰谷副标题）并按余额档位触发余额动画。

    网络查询、内存缓存、文件缓存三条路径统一走这里，避免缓存命中时
    没有副标题/不播动画导致的行为不一致。

    pet.island.balance 按需导入（内存瘦身第二刀）：该模块自带整套档位文案/价格提示
    表，实测独占 4.75MB Python 堆（tools/import_cost.py），而余额查询在
    默认配置下从不发生（balance_refresh_minutes=0 且用户没点"看余额"）——
    启动就不该为它付这份常驻。函数内 import 只在真正要显示余额时才付。
    """
    from ..island import balance as balance_mod

    if win is None or not shiboken6.isValid(win):
        return
    if isinstance(payload, dict):
        text = str(payload.get("text") or "余额信息为空")
        info = payload.get("info") or {}
    else:
        text = str(payload)
        info = {}
    cfg = getattr(win, "cfg", None)
    if cfg is not None:
        text = _persona_text(win, "balance.result", "余额情况：{text}", text=text)
    cfg = getattr(win, "cfg", None)
    mode = str(cfg.get("balance_tier_labels_mode", "default") or "default") if cfg is not None else "default"
    custom_peak = str(cfg.get("balance_tier_label_peak", "") or "") if cfg is not None else ""
    custom_idle = str(cfg.get("balance_tier_label_idle", "") or "") if cfg is not None else ""
    peak_label, idle_label = balance_mod.resolve_tier_labels(mode, custom_peak, custom_idle)
    color_enabled = bool(cfg.get("balance_tier_color_enabled", True)) if cfg is not None else True
    if color_enabled:
        subtitle = balance_mod.deepseek_pricing_hint_html(
            peak_label=peak_label, idle_label=idle_label,
        )
    else:
        subtitle = balance_mod.deepseek_pricing_hint(
            peak_label=peak_label, idle_label=idle_label,
        )
    # 只保护这一次上屏的字符串。缓存、format_balance 和接口原文仍是明文。
    text = balance_mod.format_balance_display(text)
    win.show_bubble(
        text, duration_ms=6000,
        subtitle=subtitle,
    )
    # 按余额档位播放上游余额动画（仅当素材存在时静默跳过）
    p = balance_mod.balance_percent(info.get("total"))
    if p is not None:
        idx = balance_mod.balance_event_index(p)
        name = balance_mod.BALANCE_EVENT_NAMES[idx]
        if name and hasattr(win, "request_link_anim"):
            win.request_link_anim(name)


class BalanceAssembly:
    def assemble_balance_state(self) -> None:
        self._balance_busy = False
        # 静默余额查询（岛卡片展开）独立忙标志与节流时间戳；
        # None = 从未查询过（不用 monotonic 绝对值做回拨算术）
        self._quiet_balance_busy = False
        self._quiet_balance_last: float | None = None
        self._balance_cache = None
        self._balance_bridge = None

    def assemble_balance_timer(self) -> None:
        self._balance_timer = QTimer()
        self._balance_timer.timeout.connect(self.show_balance)

    def assemble_balance_cache_path(self, config_dir) -> None:
        self._balance_cache_path = config_dir / 'balance_cache.json'  # 跨实例共享余额缓存（按 provider 绑定）

    def _apply_balance_timer(self) -> None:
        self._balance_timer.stop()
        if not feature_activation_mod.is_active("dynamic_island"):
            # 余额是灵动岛模块的子能力（清单 §余额：自动刷新/峰谷文案/岛信息槽
            # 同属一模块）：模块停用后本进程一次都不许自己发余额请求。
            return
        minutes = max(0, int(self.config.get("balance_refresh_minutes", 0) or 0))
        if minutes:
            self._balance_timer.start(minutes * 60000)

    def _island_tier_hint(self) -> str:
        """灵动岛余额峰谷提示文案（与 _update_island_balance / 静默查询共用）。

        pet.island.balance 按需导入：本函数只在"岛卡片展开 / 余额查询返回"时才被调用，
        启动路径（_sync_dynamic_island）不碰它（见 _show_balance_payload）。
        """
        from ..island import balance as balance_mod

        peak_label, idle_label = balance_mod.resolve_tier_labels(
            str(self.config.get("balance_tier_labels_mode", "default") or "default"),
            str(self.config.get("balance_tier_label_peak", "") or ""),
            str(self.config.get("balance_tier_label_idle", "") or ""),
        )
        return balance_mod.deepseek_pricing_hint(
            peak_label=peak_label, idle_label=idle_label,
        )

    def _update_island_balance(self, payload, *, animate: bool = True) -> None:
        """把余额文本/峰谷提示同步给灵动岛（若有）。

        animate=False 用于静默刷新路径（卡片展开后的缓存命中/后台查询）：
        只更新文本不播余额弹跳动画——弹跳会把展开卡片顶出窗口截边。
        """
        if getattr(self, "island", None) is None:
            return
        text = "余额 --"
        if isinstance(payload, dict):
            text = str(payload.get("text") or "余额 --")
        self.island.set_balance_info(self._island_tier_hint(), text)
        if animate:
            self.island.notify_event("balance")

    def _quiet_balance_refresh(self, *, force: bool = False) -> None:
        """灵动岛卡片展开时的静默余额刷新：不冒泡、不播动画，只更新岛卡片。

        30s 内存/文件缓存命中直接用；否则后台查询（60s 节流，查询忙时跳过）。
        未配置 API Key 时明确提示，不再停留 "余额 --"。
        """
        island = getattr(self, "island", None)
        if island is None or getattr(self, "_quiet_balance_busy", False):
            return
        if not feature_activation_mod.is_active("dynamic_island"):
            # 余额属灵动岛模块：模块停用后卡片不可能展开（岛根本不存在），
            # 这条直达回调也不许绕过模块闸去发网络请求。
            return
        if not getattr(self, "enable_chat", True):
            island.set_balance_info(self._island_tier_hint(), "此版本无余额查询")
            return
        now = time.monotonic()
        import hashlib
        from ..chat.models import resolve_provider_key_soft

        settings = self.config.chat_settings()
        provider = settings.active_config
        problem = resolve_provider_key_soft(self.config, provider)
        if problem:
            island.set_balance_info(self._island_tier_hint(), problem)
            return
        if not provider.api_key:
            island.set_balance_info(
                self._island_tier_hint(), "未配置 API Key（设置 → 聊天）")
            return
        key_digest = hashlib.sha256(str(provider.api_key or '').encode()).hexdigest()[:12]
        provider_key = '|'.join([
            str(getattr(provider, 'id', '') or ''),
            str(provider.base_url or ''),
            key_digest,
        ])
        if self._balance_cache is not None and now - self._balance_cache[0] < 30.0 \
                and self._balance_cache[2] == provider_key:
            self._update_island_balance(self._balance_cache[1], animate=False)
            return
        file_payload = self._read_balance_file_cache(provider_key)
        if file_payload is not None:
            self._balance_cache = (now, file_payload, provider_key)
            self._update_island_balance(file_payload, animate=False)
            return
        last = getattr(self, "_quiet_balance_last", None)
        if not force and last is not None and now - last < 60.0:
            # 节流命中且缓存已过期：明示状态，不停留在旧值上装死
            island.set_balance_info(self._island_tier_hint(), "刚刚查询过，稍后自动更新")
            return
        self._quiet_balance_last = now
        island.set_balance_info(self._island_tier_hint(), "查询中…")
        bridge = _QuietBalanceBridge(owner=self)
        self._quiet_balance_bridge = bridge
        self._quiet_balance_busy = True  # 独立忙标志：不占显式查询的闸门
        try:
            threading.Thread(
                target=self._balance_worker,
                args=(bridge, provider.base_url, provider.api_key, provider.verify_ssl, provider_key),
                kwargs={"quiet": True},
                daemon=True, name='pet-balance-quiet',
            ).start()
        except Exception as exc:  # noqa: BLE001 - 启动失败也必须释放忙状态
            self._quiet_balance_busy = False
            QTimer.singleShot(0, lambda message=str(exc): bridge.done.emit(False, message))

    def show_balance(self, parent=None) -> None:
        if not feature_activation_mod.is_active("dynamic_island"):
            # 余额归属灵动岛模块（features.py 的 config_keys）：模块未激活时
            # 托盘/右键/点击三条入口都不该走到这里，这是绕过菜单投影的兜底——
            # 不查余额、不起 pet-balance 线程、不碰余额缓存文件。
            logging.info("灵动岛模块未激活，忽略「DeepSeek 余额」请求")
            return
        # 宿主判定：必须是能冒泡的 pet 形宿主。overlay 菜单把合成窗
        # （OverlayWindow，无 show_bubble）当 parent 传下来，直接用它会在
        # _show_balance_payload 里 AttributeError；overlay 拓扑下 ``instance.win``
        # 又恒为 None——两条都收敛到 ``self.win``（原生 Win 或 sprite 壳）。
        win = parent
        if win is None or not callable(getattr(win, "show_bubble", None)):
            win = self.win
        if win is None or self._balance_busy or not win.isVisible():
            return
        now = time.monotonic()
        # 余额缓存绑定 provider 身份（id + base_url + key 摘要）：同地址不同账号也不串号；
        # 摘要不可逆推原 key，不落敏感信息。
        import hashlib
        from ..chat.models import resolve_provider_key_soft

        settings = self.config.chat_settings()
        provider = settings.active_config
        problem = resolve_provider_key_soft(self.config, provider)
        if problem:
            win.show_bubble(problem, duration_ms=6000)
            return
        key_digest = hashlib.sha256(str(provider.api_key or '').encode()).hexdigest()[:12]
        provider_key = '|'.join([
            str(getattr(provider, 'id', '') or ''),
            str(provider.base_url or ''),
            key_digest,
        ])
        if self._balance_cache is not None and now - self._balance_cache[0] < 30.0 \
                and self._balance_cache[2] == provider_key:
            self._update_island_balance(self._balance_cache[1])
            _show_balance_payload(win, self._balance_cache[1])
            return
        file_payload = self._read_balance_file_cache(provider_key)
        if file_payload is not None:
            self._balance_cache = (now, file_payload, provider_key)
            self._update_island_balance(file_payload)
            _show_balance_payload(win, file_payload)
            return
        self._balance_busy = True
        # 延迟到事件循环空闲再冒泡：macOS 菜单跟踪会话内新建/显示窗口会被
        # AppKit 抑制（与设置对话框首次点击无反应同源），singleShot 在 macOS
        # 上要等菜单关闭后才派发，Windows 上立即派发也无害。
        QTimer.singleShot(0, lambda: win.show_bubble('让我看看余额…', duration_ms=6000))
        bridge = _BalanceBridge(win, owner=self)
        self._balance_bridge = bridge
        try:
            threading.Thread(
                target=self._balance_worker,
                args=(bridge, provider.base_url, provider.api_key, provider.verify_ssl, provider_key),
                daemon=True, name='pet-balance',
            ).start()
        except Exception as exc:  # noqa: BLE001 - 启动失败也必须释放忙状态
            self._balance_busy = False
            error_message = f'余额查询失败：{exc}'
            QTimer.singleShot(0, lambda message=error_message: bridge.done.emit(False, message))

    def _balance_worker(self, bridge, base_url: str, api_key: str, verify_ssl: bool, provider_key: str = '', *, quiet: bool = False) -> None:
        from ..island import balance as balance_mod  # 按需导入（见 _show_balance_payload）
        try:
            info = balance_mod.fetch_balance(base_url, api_key, verify_ssl=verify_ssl)
            text = balance_mod.format_balance(info)
            payload = {"text": text, "info": info}
            self._balance_cache = (time.monotonic(), payload, provider_key)
            self._write_balance_file_cache(payload, provider_key)
            bridge.done.emit(True, payload)
        except Exception as exc:  # noqa: BLE001 - 任何失败走气泡提示
            bridge.done.emit(False, f'余额查询失败：{exc}')
        finally:
            if quiet:
                self._quiet_balance_busy = False
            else:
                self._balance_busy = False

    def _read_balance_file_cache(self, provider_key: str = '') -> dict | None:
        """读取跨实例共享的余额缓存（30s 内有效，且必须是同一 provider 的缓存）。

        返回 {"text": ..., "info": {...}}；兼容旧版只存 text 字符串的缓存。
        """
        try:
            data = json.loads(self._balance_cache_path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                return None
            if str(data.get('provider', '') or '') != provider_key:
                return None
            if time.time() - float(data.get('ts', 0) or 0) >= 30.0:
                return None
            text = str(data.get('text', '') or '')
            if not text:
                return None
            info = data.get('info')
            return {
                'text': text,
                'info': info if isinstance(info, dict) else {},
            }
        except (OSError, ValueError, TypeError):
            pass
        return None

    def _write_balance_file_cache(self, payload: dict, provider_key: str = '') -> None:
        """写入跨实例共享的余额缓存（原子替换，绑定 provider）。

        同时保存 text 和 info，使缓存命中时也能显示峰谷副标题并播放余额动画。
        """
        try:
            self._balance_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._balance_cache_path.with_suffix(f'.{os.getpid()}.tmp')
            tmp.write_text(
                json.dumps({
                    'ts': time.time(),
                    'text': str(payload.get('text') or ''),
                    'info': payload.get('info') or {},
                    'provider': provider_key,
                }, ensure_ascii=False),
                encoding='utf-8',
            )
            tmp.replace(self._balance_cache_path)
        except OSError:
            pass
