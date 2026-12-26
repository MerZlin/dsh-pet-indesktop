# -*- coding: utf-8 -*-
"""附件生命周期的**面板侧编排**：会话/对话没了 → 逐回合副本、账本、快照一起收。

（4.5 D4.5-A11 的清理路径；本文件是在结构闸门 `ASSISTANT_PANEL_PY_LINE_BUDGET`
之下把这段编排从 `pet/assistant/panel.py` 搬出来的，行为逐字不变。）

为什么单独一个模块：这段逻辑**不认 Qt、不认面板状态**，它只做三件事——

1. 调 `attachment_store.discard_session`，并且**吞掉异常**（尽力而为：会话文件已经删掉
   了，一次辅助目录清理失败不许把"会话已删除"变成半失败）；
2. 把"没删干净"交给调用方挂成**持续可见**的问题行（自动消失的提示等于没说），
   两个入口各用自己的前缀，用户与日志读者据此区分是哪一次清理；
3. 把释放的字节说成人话（"释放了 1.2 MB"），没有可说的就**不说话**（免得状态行被
   一句空话覆盖掉真实进展）。

删除与清空对话共用 `attachment_store` 的同一个原语 `discard_session`（它内部就是
"这个会话的全部回合"，与"消息没了"等价）；本模块只负责**怎么说**，不负责怎么删。
"""

from __future__ import annotations

import logging

from . import attachment_store as attachment_store_mod

log = logging.getLogger(__name__)

#: 删会话后状态行的悬停说明（说清收走的是工作区里的副本与账本，不是聊天记录）。
DISCARD_TOOLTIP = "工作区里这一轮的副本与附件账本已清理"

_SESSION_SUBJECT = "会话已删除"
#: 清空对话那次清理的**问题前缀**（"对话已清空，但…"）——与它给用户的结论句
#: （"已清空这段对话"）是两句话，别合并成一个常量。
_CONVERSATION_SUBJECT = "对话已清空"
_CLEARED_SENTENCE = "已清空这段对话"


def discard_session(config, session_id: str, *, on_problem=None):
    """删会话后清理该会话的附件副本（异常/问题都不上抛，见模块头）。

    ``on_problem(text)`` 是"把这句话挂成持续可见的问题行"的注入缝（面板给
    ``AssistantPanel._show_attachment_problem``，测试给一个列表的 ``append``）。
    返回 ``DiscardResult``；底层失败时返回 ``None``（调用方据此不改状态行）。
    """
    return _discard(
        config,
        session_id,
        on_problem=on_problem,
        subject=_SESSION_SUBJECT,
        failure_log="附件副本清理失败（会话已删除）",
        success_label="会话删除",
    )


def discard_conversation(config, session_id: str, *, on_problem=None):
    """清空对话后清理同一批副本（与 :func:`discard_session` 只差措辞与日志）。"""
    return _discard(
        config,
        session_id,
        on_problem=on_problem,
        subject=_CONVERSATION_SUBJECT,
        failure_log="清空对话时附件副本清理失败",
        # 清空对话这条路径**不记成功日志**（原本就只有删除路径记一条）。
        success_label=None,
    )


def _discard(config, session_id: str, *, on_problem, subject: str,
             failure_log: str, success_label: str | None):
    try:
        result = attachment_store_mod.discard_session(config, session_id)
    except Exception:  # noqa: BLE001 - 辅助目录清理失败不许把"会话已删除"变成半失败
        log.warning(failure_log, exc_info=True)
        return None
    if not result.ok:
        if on_problem is not None:
            on_problem(f"{subject}，但附件副本没能全部清掉：" + "；".join(result.problems))
    elif success_label and (result.removed_count or result.freed_bytes):
        log.info(
            "%s：收走 %d 个回合目录、释放 %d 字节的附件副本",
            success_label, result.removed_count, result.freed_bytes)
    return result


def session_discard_notice(result) -> str:
    """删会话后状态行那句话；无事可说 → 空串（调用方据此不动状态行）。

    "没删干净"也算有事要说：那时即使 0 字节，也要交代清楚它的确跑过（问题行另有细节）。
    """
    if result is None:
        return ""
    freed = int(getattr(result, "freed_bytes", 0) or 0)
    if not freed and bool(getattr(result, "ok", True)):
        return ""
    return f"{_SESSION_SUBJECT} · 附件副本释放了 {attachment_store_mod._human_bytes(freed)}"


def cleared_sentence(result) -> str:
    """清空对话的结论句（这个入口本来就要有一句结论，所以"没事可说"也有话说）。"""
    if result is None:
        return _CLEARED_SENTENCE
    freed = int(getattr(result, "freed_bytes", 0) or 0)
    if not freed:
        return _CLEARED_SENTENCE
    return (
        f"{_CLEARED_SENTENCE}（附件副本释放了 "
        f"{attachment_store_mod._human_bytes(freed)}）"
    )


def provenance(config, session_id: str | None) -> list:
    """本会话的附件 provenance（源 + staged 副本各自的 digest/mime/size/引用）。

    没有会话 id 时返回空表——"没有会话"不是错误，调用方（面板/测试/诊断）读同一份。
    """
    session = str(session_id or "").strip()
    if not session:
        return []
    return list(attachment_store_mod.provenance_report(config, session) or [])
