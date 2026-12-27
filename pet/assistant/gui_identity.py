# -*- coding: utf-8 -*-
"""GUI 线程可用的**本地身份解析**（共享 helper）。

在线 ``assistant.identity()`` 在默认分支上会同步查 ``history.memorySources``；GUI 线程
的删除/清空、后台服务检查等路径不能等它。这里只读本地已知事实，绝不调用
``assistant.identity()``，也绝不发 ``history.memorySources``。

解析顺序（目标会话始终由调用方给出，**不会被当前选中的 owner 替换**）：

1. 显式 ``branch_id``（包括 ``branch:main``）——只认它，不再查分支登记；
2. 同一连接上已知的当前回合 / 历史页身份（必须属于目标会话）；
3. 助手自己的离线分支登记：``_history_identity(..., client=None)`` 或
   ``message_recall.current_branch``（没有登记即 ``branch:main``）。

身份四格必须完整且都是 namespaced id；任何一格核不出来都返回 ``None``，由调用方
fail-closed，不拿默认分支或别的会话顶上。
"""
from __future__ import annotations

import hashlib
import logging

log = logging.getLogger(__name__)

_MISSING = object()


def normalize_branch(branch_id: str) -> str:
    """把分支值归一成 namespaced id（空白保持空串 = 未指定）。

    本函数是唯一实现：``HarnessAssistant._history_identity`` 与 GUI 本地身份
    共用它。已带命名空间原样，其余按 sha256 前 24 位生成 ``branch:…``；
    空值/空白由调用方决定是否回落到 ``BRANCH_DEFAULT``。
    """
    raw = str(branch_id or "").strip()
    if not raw:
        return ""
    from ..harness_client.identity import is_namespaced_id

    if is_namespaced_id(raw):
        return raw
    return "branch:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def existing_client(assistant, connection=None):
    """只用已经握上的连接；不在这里懒建进程/连接，也不返回已失效的连接。"""
    if assistant is None:
        return None
    client = getattr(assistant, "_client", _MISSING)
    if client is _MISSING:
        finder = getattr(connection, "client", None)
        if not callable(finder):
            return None
        try:
            client = finder()
        except Exception:  # noqa: BLE001 - 拿不到连接就是没有
            return None
    if client is None or getattr(client, "failure", None) is not None:
        return None
    usable = getattr(client, "connection_usable", True)
    if callable(usable):
        try:
            usable = usable()
        except Exception:  # noqa: BLE001 - 判不出可用性按不可用
            return None
    return client if usable else None


def _ready(identity) -> bool:
    if identity is None:
        return False
    from ..harness_client.identity import is_namespaced_id

    fields = (
        getattr(identity, "profile_id", ""),
        getattr(identity, "backend_id", ""),
        getattr(identity, "session_id", ""),
        getattr(identity, "branch_id", ""),
    )
    return all(isinstance(value, str) and value and is_namespaced_id(value)
               for value in fields)


def _part(assistant, client, name: str, default: str) -> str:
    for source in (assistant, client):
        if source is None:
            continue
        value = getattr(source, name, None)
        if isinstance(value, str) and value:
            return value
    return default


def _construct(assistant, client, target: str, branch: str):
    from .harness_session import BACKEND_DEFAULT, PROFILE_DEFAULT
    from ..harness_client import SessionIdentity

    profile = _part(assistant, client, "profile_id", PROFILE_DEFAULT)
    backend = _part(assistant, client, "backend_id", BACKEND_DEFAULT)
    try:
        identity = SessionIdentity(profile, backend, target, branch)
    except Exception:  # noqa: BLE001 - 四格不合法就是核不出身份
        return None
    return identity if _ready(identity) else None


def lane_known_identity(lane, session_id: str, *, client=None):
    """同一连接上已知的当前回合 / 历史页身份（必须属于目标会话）。

    当前回合身份只在分支仍与该会话的界面归属一致时采信；历史页身份只在没有在途
    刷新（``_refresh`` 为空）时采信。绝不把当前选中会话的身份借给另一个目标会话。
    """
    if lane is None:
        return None
    from .harness_session import session_token

    target = session_token(session_id)
    if not target:
        return None
    turn = getattr(lane, "turn", None)
    pager = getattr(lane, "_history_pager", None)
    for kind, source in (("turn", turn), ("pager", pager)):
        if source is None:
            continue
        if client is not None and getattr(source, "client", None) is not client:
            continue
        if getattr(source, "_refresh", None) is not None:
            continue
        identity = getattr(source, "identity", None)
        if not _ready(identity) or str(identity.session_id) != target:
            continue
        if kind == "turn":
            verifier = getattr(lane, "_selected_branch", None)
            if callable(verifier):
                try:
                    selected = verifier(target)
                except Exception:  # noqa: BLE001 - 分支核不准就不采信旧回合
                    continue
                if selected != identity.branch_id:
                    continue
        else:
            verifier = getattr(lane, "_selected_branch", None)
            if callable(verifier):
                try:
                    selected = verifier(target)
                except Exception:  # noqa: BLE001 - 分支核不准就不采信旧历史页
                    continue
                if selected and selected != identity.branch_id:
                    continue
        return identity
    return None


def local_identity(assistant, session_id: str, *, branch_id: str = "", lane=None,
                   client=None, config=None):
    """解析目标会话的本地 ``SessionIdentity``；核不出来返回 ``None``。

    ``branch_id`` 是显式分支（如历史视图自己的 branch），只要给了就优先采用——即使
    它是 ``branch:main``，也不会被撤回分支登记覆盖。没有显式分支时依次尝试同一
    连接上已知的 turn/历史页身份与助手的离线登记。全程不同步查询在线身份。
    """
    raw = str(session_id or "").strip()
    if not raw:
        return None
    from .harness_session import BRANCH_DEFAULT, session_token

    try:
        target = session_token(raw)
    except Exception:  # noqa: BLE001 - 会话 id 无法归一就是核不出
        return None
    if not target:
        return None
    explicit = normalize_branch(branch_id)
    if explicit:
        return _construct(assistant, client, target, explicit)
    if lane is not None:
        known = lane_known_identity(lane, target, client=client)
        if known is not None:
            return known
    if assistant is not None:
        resolver = getattr(assistant, "_history_identity", None)
        if callable(resolver):
            try:
                identity = resolver(raw, client=None)
            except Exception as error:  # noqa: BLE001 - 本地登记损坏就不猜分支
                log.warning("本地身份解析失败：%s", type(error).__name__)
                return None
            if _ready(identity) and str(identity.session_id) == target:
                return identity
            return None
    cfg = config if config is not None else getattr(assistant, "config", None)
    branch = ""
    if cfg is not None:
        try:
            from . import message_recall

            branch = message_recall.current_branch(cfg, raw)
        except Exception as error:  # noqa: BLE001 - 登记不可读就不拿默认分支顶替
            log.warning("本地分支登记不可读：%s", type(error).__name__)
            return None
    branch = normalize_branch(branch) or BRANCH_DEFAULT
    return _construct(assistant, client, target, branch)


__all__ = [
    "existing_client",
    "lane_known_identity",
    "local_identity",
    "normalize_branch",
]
