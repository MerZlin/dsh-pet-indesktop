# -*- coding: utf-8 -*-
"""记忆服务绑定：当前连接可撤销，已切到 Harness 的配置根不再回退到旧文件。"""
from __future__ import annotations

import logging
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Optional

from .memory_migration import legacy_config_dir, legacy_stopped_for

log = logging.getLogger(__name__)

_Provider = Callable[[], Optional[Any]]
_provider: Optional[_Provider] = None
_harness_roots: set[Path] = set()
_lock = Lock()


def use_provider(provider: Optional[_Provider], *, config_dir: Path | str | None = None) -> None:
    """登记或撤销连接；撤销不会抹掉旧文件已经失去写权限的事实。"""
    global _provider
    with _lock:
        if provider is not None and config_dir:
            _harness_roots.add(Path(config_dir).resolve())
        _provider = provider


def release_provider(provider: _Provider) -> None:
    """只撤销自己登记的提供者，避免旧连接收尾时撤销新的提供者。"""
    global _provider
    with _lock:
        if _provider == provider:
            _provider = None


def legacy_blocked(memory_path: Path) -> bool:
    """已绑定的配置根或已有迁移回执，均不再把旧文件当权威。"""
    root = legacy_config_dir(memory_path)
    if root is None:
        return False
    with _lock:
        if root in _harness_roots:
            return True
    return legacy_stopped_for(memory_path)


def current() -> Optional[Any]:
    """每次重新询问连接，不缓存服务或记忆内容；不可用时返回 None。"""
    provider = _provider
    if provider is None:
        return None
    try:
        return provider()
    except Exception as exc:  # noqa: BLE001 - 不让连接异常冒泡到聊天窗
        log.warning("memory service provider failed: %s", exc)
        return None


def persona_scope(character_id: Any) -> str:
    """空角色保持为空，不编造一个一定查不到记忆的占位身份。"""
    return str(character_id or "").strip()
