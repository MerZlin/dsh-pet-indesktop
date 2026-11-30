from __future__ import annotations

import logging

from .. import feature_activation as feature_activation_mod


#: 归「手动视觉 vision」模块的全局快捷键动作（注册与回调双守的共用清单）。
#: ``hotkey_open_chat`` 不在此列：chat 的闸在 enable_chat 单源上。
_VISION_HOTKEY_ACTIONS = frozenset({"look_screen", "screen_capture"})


class HotkeyAssembly:
    def _install_global_hotkeys(self) -> None:
        """装系统级热键服务（幂等；非 Windows 或装不上时只保留引用供诊断）。"""
        service = getattr(self, "_hotkeys", None)
        if service is None:
            try:
                from ..hotkeys import GlobalHotkeyService

                service = GlobalHotkeyService(self.app)
                self._hotkeys = service  # 先保活：装原生过滤器要求对象常驻
                service.install()
            except Exception:
                logging.exception("安装全局快捷键失败（右键菜单仍可用）")
                return
        self._apply_global_hotkeys()

    def _apply_global_hotkeys(self) -> None:
        """按当前配置重新注册全部热键（改键/启动/外部配置变更后调用）。

        手动视觉（看看屏幕 / 截图提问）模块停用：这两个动作**不注册**——``apply``
        是全量重设，从 bindings 里拿掉即顺带注销旧绑定，留着空转的键只会让用户
        按下去毫无反应。回调落点另有早退兜底（残留绑定/老菜单直达时不再采集）。
        """
        service = getattr(self, "_hotkeys", None)
        if service is None or not getattr(service, "installed", False):
            return
        from ..hotkeys import ACTIONS

        vision_active = feature_activation_mod.is_active("vision")
        bindings = {
            action: self.config.get(key) for action, key in ACTIONS.items()
            if vision_active or action not in _VISION_HOTKEY_ACTIONS
        }
        callbacks = {
            "open_chat": self._hotkey_open_chat,
            "look_screen": self._hotkey_look_screen,
            "screen_capture": self._hotkey_screen_capture,
        }
        if not vision_active:
            callbacks = {a: cb for a, cb in callbacks.items()
                         if a not in _VISION_HOTKEY_ACTIONS}
        try:
            failures = service.apply(bindings, callbacks)
        except Exception:
            logging.exception("注册全局快捷键失败（右键菜单仍可用）")
            return
        for action, text, reason in failures:
            logging.warning("全局快捷键未生效：%s（%s）%s", action, text, reason)

    def _hotkey_overlay(self):
        return getattr(self, "_overlay_shell", None)

    def _hotkey_open_chat(self) -> None:
        """AI 对话：与右键「AI 对话」同一条入口（内部已处理 overlay 拓扑的回退）。"""
        opener = getattr(self.instance, "open_chat", None)
        if callable(opener):
            opener()
            return
        quick = getattr(self._hotkey_overlay(), "open_quick_chat", None)
        if callable(quick):
            quick()

    def _hotkey_look_screen(self) -> None:
        """看看屏幕：与右键「看看屏幕」同一条入口（不传 sprite = 主宠）。

        手动视觉模块停用：早退（热键本身不注册，本条防残留绑定/直连回调兜底）。
        """
        if not feature_activation_mod.is_active("vision"):
            return
        look = getattr(self._hotkey_overlay(), "look_at_screen", None)
        if callable(look):
            look()
            return
        legacy = getattr(getattr(self.instance, "win", None), "look_at_screen", None)
        if callable(legacy):
            legacy()

    def _hotkey_screen_capture(self) -> None:
        """截图提问：与右键「截图提问」同一条入口。

        手动视觉模块停用：早退（同 ``_hotkey_look_screen``）。
        """
        if not feature_activation_mod.is_active("vision"):
            return
        capture = getattr(self._hotkey_overlay(), "on_screen_capture", None)
        if callable(capture):
            capture()
            return
        legacy = getattr(getattr(self.instance, "win", None), "on_screen_capture", None)
        if callable(legacy):
            legacy()
