# -*- coding: utf-8 -*-
"""一次发送的**快照身份**：收件人 / 附件记账 / 输入区清理共用同一份快照。

Astra 2026-11-01 P1 的缺陷原状：发送前的附件取材跑在短命 worker 线程上，等待是嵌套
事件循环——用户在那几百毫秒里可以点侧栏另一条会话、按「新对话」、或者往托盘里再加
一个文件。旧代码三件事各读各的**当时**状态，于是：

* 派发认 `self.session`（此刻的会话）⇒ A 的正文与附件发进了 B；
* 记账读 `self.attachment_paths`（此刻的托盘）⇒ 准备期间新加、根本没进请求的文件也
  被记成"这一轮发出去的"；
* 清场无条件清空托盘 ⇒ 既清掉了 B 的草稿，也清掉了那份没发出去的新文件。

所以"这一次发送"必须是一个从头到尾**同一份快照**的概念。本模块只放这三件事的纯判断
与纯操作（不碰面板、不建 Qt 对象）：面板负责拿快照、调这里、上屏。

一条纪律：`context` 里既有会话 id 也有**输入代次**。只比会话 id 不够——A→B→A 三个
来回之后 id 又相等了，而输入区早已被替换过。
"""

from __future__ import annotations

from pathlib import Path

from ..chat.attachment_tray import discard_clipboard_cache

#: 准备期间会话被切走（新建 / 侧栏选中 / 重开）：这一句**作废**，一个字节都不许发到
#: 另一条会话去。原因串同时是状态行给人看的那句话。
PREPARE_CONTEXT_SWITCHED = "会话已经切换"
#: 等附件期间状态行上那一句（"还在等"的唯一凭据：收尾时按它判断这一行要不要还原）。
PREPARE_STATE_TEXT = "正在准备附件…"


def context_of(session_id, epoch) -> tuple:
    """这一份输入的身份：`(会话 id, 输入代次)`（代次由换会话那一处自增）。"""
    return (str(session_id or ""), int(epoch))


def context_matches(binding, current) -> bool:
    """在途任务是否仍然属于眼前这份输入——绑定判据的**唯一**实现。"""
    if binding is None or current is None:
        return False
    return tuple(binding) == tuple(current)


def release_sent(tray, snapshot) -> None:
    """发送成功后收走**这一轮真的发出去的那几份**附件（快照，不是整个托盘）。

    托盘此刻与快照逐位相同时（绝大多数情况）走既有的 `clear_attachments()`，那条路径
    一个字节都不变；只有真的多出东西时才按路径逐个收（并回收我们自己的剪贴板临时
    文件，原文件一个字节不动）——用户在这期间新加的那几份不是这一轮的内容，留在
    输入区等他自己处理。
    """
    sent = tuple(Path(path) for path in snapshot or ())
    if not sent:
        return
    current = tuple(Path(path) for path in tray.attachment_paths)
    if current == sent:
        tray.clear_attachments()
        return
    keep = [path for path in current if path not in sent]
    if keep == list(current):
        return  # 快照里那几份早就被用户自己拿掉了：没有可收的东西
    for path in sent:
        if path in current:
            discard_clipboard_cache(path)
    tray.attachment_paths = keep
    tray.refresh()
    tray.changed.emit()
