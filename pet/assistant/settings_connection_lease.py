# -*- coding: utf-8 -*-
"""模型设置写盘用的独立连接持有者。

设置窗/面板关闭时，真实 `_config_link` 走的 `HarnessLane` 会对助手调用 `close()`。
控制器在最后一笔模型写落定前，把助手已经握着的真实连接（租约 / 客户端 / supervisor）
摘出来自己持有：lane 自己的关闭路径仍然照常执行，但碰不到这份所有权；写盘队列收口后
由控制器在后台线程释放，不 join GUI 线程，也不让连接永久常驻。
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class HeldConnection:
    """一次从 `HarnessAssistant` 摘出的真实连接的收口所有权。"""

    def __init__(self, *, lease=None, client=None, supervisor=None, scope: str = "",
                 memory_provider=None):
        self._lease = lease
        self._client = client
        self._supervisor = supervisor
        self._scope = str(scope or "")
        self._memory_provider = memory_provider
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._memory_provider is not None:
            try:
                from ..chat import memory_binding

                memory_binding.release_provider(self._memory_provider)
            except Exception:  # noqa: BLE001 - 收口失败不拖垮释放
                log.warning("释放设置连接的记忆提供者失败（已忽略）", exc_info=True)
        try:
            if self._lease is not None:
                self._lease.close()
            elif self._client is not None:
                self._client.close()
        except Exception:  # noqa: BLE001
            log.warning("释放设置连接租约失败（已忽略）", exc_info=True)
        supervisor = self._supervisor
        self._supervisor = None
        if supervisor is None:
            return
        try:
            if self._scope == "shared":
                from ..harness_client import release_shared_supervisor

                release_shared_supervisor(supervisor)
            elif self._scope == "own":
                from ..harness_client import supervisor as supervisor_mod

                supervisor_mod.untrack_owned_supervisor(supervisor)
                supervisor.close()
        except Exception:  # noqa: BLE001
            log.warning("释放设置连接的 supervisor 失败（已忽略）", exc_info=True)


def detach_lane_connection(lane):
    """把 lane 助手当前握着的真实连接从助手上摘下来，返回 `HeldConnection`（没有则 `None`）。"""
    assistant = getattr(lane, "_assistant", None)
    if assistant is None:
        return None
    lock = getattr(assistant, "_lock", None)
    if lock is None:
        return _detach(assistant)
    with lock:
        return _detach(assistant)


def _detach(assistant):
    lease = getattr(assistant, "_lease", None)
    client = getattr(assistant, "_client", None)
    supervisor = getattr(assistant, "_supervisor", None)
    scope = getattr(assistant, "_supervisor_scope", "")
    if lease is None and client is None and supervisor is None:
        return None
    held = HeldConnection(
        lease=lease,
        client=client,
        supervisor=supervisor,
        scope=scope,
        memory_provider=getattr(assistant, "_memory_service", None),
    )
    try:
        assistant._lease = None
        assistant._client = None
        assistant._supervisor = None
        assistant._supervisor_scope = ""
    except Exception:  # noqa: BLE001 - 替身对象可能不允许写，摘不下来就如实放弃持有
        log.warning("摘出设置连接失败（继续按常规关闭）", exc_info=True)
        return None
    return held
