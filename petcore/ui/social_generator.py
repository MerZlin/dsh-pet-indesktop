"""后台调用已配置 API 批量生成双宠互聊预制气泡词库。

严格走 core ``ApiPort.stream_chat`` 出口，不直接 import 网络库、不接触明文密钥，
在独立 ``QThread`` 运行以免阻塞 GUI，支持随时取消。
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from ..storage.social_scripts import (
    append_custom_scripts,
    build_llm_batch_prompt,
    parse_llm_scripts_response,
)

logger = logging.getLogger("petcore.ui.social_gen")


def resolve_ai_target(host) -> tuple[str, str, str]:
    """解析用于批量生成词库的 ``(service_id, model, error_message)``。"""
    ports = getattr(host, "ports", None)
    api = getattr(ports, "api", None)
    if api is None or not callable(getattr(api, "stream_chat", None)):
        return "", "", "API 端口不可用，内置预制词库仍可离线正常使用。"

    config = getattr(host, "config", None)
    configured_service = str(config.get("ai_service") or "").strip() if config else ""
    configured_model = str(config.get("ai_model") or "").strip() if config else ""

    services = tuple(api.services()) if callable(getattr(api, "services", None)) else ()
    service_id = configured_service
    if not service_id and services:
        service_id = str(services[0].id)
    if not service_id:
        return "", "", "尚未配置 API 服务，请先在「API 与账户」中保存服务后再试。"
    return service_id, configured_model, ""


class SocialScriptGenerateJob(QThread):
    finished_result = Signal(bool, int, int, str)

    def __init__(
        self,
        host,
        root: Path,
        *,
        count: int = 12,
        theme_hint: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self._root = Path(root)
        self._count = max(4, min(24, int(count)))
        self._theme_hint = str(theme_hint or "").strip()
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        service_id, model, err = resolve_ai_target(self._host)
        if err:
            self.finished_result.emit(False, 0, 0, err)
            return
        api = self._host.ports.api
        messages = build_llm_batch_prompt(count=self._count, theme_hint=self._theme_hint)
        chunks: list[str] = []
        try:
            result = api.stream_chat(
                service_id,
                messages,
                model=model,
                temperature=0.85,
                on_delta=chunks.append,
                thinking="off",
                cancel=self._cancel_event,
            )
        except Exception as exc:  # noqa: BLE001 - 网络/鉴权错误转成可读提示，绝不崩溃
            if self._cancel_event.is_set():
                self.finished_result.emit(False, 0, 0, "已取消生成。")
                return
            logger.warning("social script batch generation failed: %s", type(exc).__name__)
            self.finished_result.emit(
                False, 0, 0, f"生成失败（{type(exc).__name__}）：请检查 API 配置或网络连接。"
            )
            return

        if self._cancel_event.is_set():
            self.finished_result.emit(False, 0, 0, "已取消生成。")
            return

        raw_text = "".join(chunks) or str(getattr(result, "text", "") or "")
        scripts, skipped = parse_llm_scripts_response(raw_text)
        if not scripts:
            self.finished_result.emit(
                False, 0, 0, "模型返回内容未解析出有效双宠对话脚本，请稍后重试。"
            )
            return
        try:
            added, total_custom = append_custom_scripts(self._root, scripts)
        except OSError:
            self.finished_result.emit(False, 0, 0, "写入自定义词库文件失败，请检查数据目录权限。")
            return
        suffix = f"（忽略 {skipped} 条不合规项）" if skipped else ""
        self.finished_result.emit(
            True,
            added,
            total_custom,
            f"已新增 {added} 组预制对话{suffix}，当前自定义词库共 {total_custom} 组。",
        )
