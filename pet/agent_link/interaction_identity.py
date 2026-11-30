# -*- coding: utf-8 -*-
"""桥接交互的身份（唯一实现）：一条阻塞交互是什么 kind、哪个会话、ID 是什么。

两个消费方必须得到同一份答案：

- 摄入/消费侧的 ``AgentLinkManager``：登记 pending、按「来源 + 会话 + 身份」收尾；
- ``dsh_state`` 的锁存收敛器：审批/问题锁存超时后要说清「到期的是哪一条」。

字段表或 kind 判定一旦分叉，超时事实就点名不到台账里的那条交互（kind 差一个词
就永远匹配不上），所以这里只有一份。

纯函数 + 纯常量：无 Qt、无线程、无 I/O（``dsh_state`` 的纯逻辑约束同样适用）。
"""

from __future__ import annotations

#: 交互稳定身份的字段（与源 ID 同序）：同一条交互的重投递必须落回同一个键，收尾帧
#: 只看这几个字段——``rpcId`` 只与 ``rpcId`` 比，不同命名空间的同值字符串不算同一条。
INTERACTION_ID_FIELDS = ("request_id", "rpc_id", "approval_id", "call_id")

#: 身份字段的两种写法（新桥/旧桥、记录/收尾帧）。按 ``INTERACTION_ID_FIELDS``
#: 的字段名归一，值取第一个非空。
_FIELD_ALIASES = {
    "request_id": ("requestId", "request_id"),
    "rpc_id": ("rpcId", "rpc_id"),
    "approval_id": ("approvalId", "approval_id"),
    "call_id": ("callId", "call_id"),
}

#: 请求类事件 → 交互 kind（**与 pending 台账里存的 kind 同词**）。裸
#: ``approval/asked`` 不在表里：它是审计信号，普通工具调用也会被宿主打上。
_REQUEST_KINDS = {
    "approval/request": "approval",
    "approval/requested": "approval",
    "question/requested": "question",
    "cordis/request-run": "cordis",
}


def interaction_kind(record: dict) -> str:
    """这条记录若是阻塞交互请求，返回它的 kind；不是请求记录返回 ""。"""
    if not isinstance(record, dict):
        return ""
    return _REQUEST_KINDS.get(str(record.get("event") or ""), "")


def interaction_identity(record: dict) -> dict[str, str]:
    """记录 → 交互身份（字段名归一，缺失取 ""，值统一成字符串）。"""
    if not isinstance(record, dict):
        return {name: "" for name in INTERACTION_ID_FIELDS}
    identity: dict[str, str] = {}
    for name in INTERACTION_ID_FIELDS:
        value = ""
        for alias in _FIELD_ALIASES[name]:
            candidate = record.get(alias)
            if candidate not in (None, ""):
                value = str(candidate)
                break
        identity[name] = value
    return identity


def interaction_session(record: dict, kind: str) -> str:
    """这次交互归属的会话。

    cordis 用 ``agentId``：桥接把 ``cordis/request`` 的 ``agentId`` 同时写成
    ``sessionId``（``integrations/dsh-pet-bridge/index.js`` 的 request-run 落盘），
    登记与收尾两侧都以 ``agentId`` 优先——超时事实若按 ``sessionId`` 取名，两份
    字段一旦不同就匹配不上。
    """
    if not isinstance(record, dict):
        return ""
    if kind == "cordis":
        return str(record.get("agentId") or record.get("sessionId")
                   or record.get("session_id") or "")
    return str(record.get("sessionId") or record.get("session_id") or "")
