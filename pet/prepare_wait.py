# -*- coding: utf-8 -*-
"""发送准备的**等待策略**：完成事件是判据，墙钟只在"没有进展"时生效。

两扇窗共用这一份（助手面板的 `panel._start_worker`、普通 AI 对话窗的
`chat/attachment_prepare.AttachmentPreparer`）：同一个问题只该有一个答案。

## 为什么单独成模块

它是一条**策略**（等谁、多久算卡住、到点说什么），不是某一扇窗的骨架；而这两个宿主都有
自己的行数预算（`tests/test_architecture.py`），这条策略又有自己的物理依据要写清楚
（见 :func:`stall_window`）。宿主只留接线，判断在这里。

## 三个缺陷原状（2026-12-12）

**A. 完成信号会丢，等待只能靠一个裸墙钟把自己救出来。**

等待原先只认那条跨线程信号（跳板对象的 `finished` → 排队槽）。信号由
`pet.qt_delivery` 的排空点落成 `emit`；`emit` 是**同线程**的，Qt 因此不为它唤醒事件
循环——而这层等待经常是在**排空点自己的事件处理里**起来的（目标卡的自动续作正是：
`_on_posted` → 提交 → 装配上下文 → 这里等）。那条排队调用就一直躺在 postEventList 里，
直到下一次**跨线程**投递顺带唤醒：实测确定性坐满 30 秒，然后报"附件准备超时"，
整句话不发。负载下每次投递更容易落在排空点里，于是成片复现。

所以顺序改成：**worker 先立完成事件（`threading.Event` + 结果），再发那条信号**。信号
只是快通道；事件是判据，由一拍短定时器观察（嵌套事件循环里定时器照常触发——上面那次
实测里那个墙钟正是准时到的）。

**B. 墙钟是"整段累计"的，而且只许成功一次。**

旧口径是"这一轮取材开始后满 30 秒就判死"。一份 PDF 与十份 PPT 等一样久，机器被占着时
也不该拿同一个秒数判人死刑；更糟的是它对**已经在推进**的工作一视同仁——读完了 9 份、
正在读第 10 份，一样被砍掉整句话。

所以墙钟改成**空闲阈值**（:func:`stall_window`）：worker 每做完一步就 `Progress.step()`
一次，等待方看见记号变化就把那枚定时器**续期**。只有"连续 N 秒一点进展都没有"才算卡住。
没有整段上限——也不该有：一个还在推进的活没有"迟到"可言。

**C. 通用工作排进了附件那条等待。**

装配上下文 / 附件入工作区 / 记账 / 清理 / 重试都没有"多久算迟到"的物理依据，却被塞进
同一个等待器（`panel._prepare_attachments(..., operation=...)`），于是**纯文本回合**也要
先在"附件准备"里等一轮。这类工作现在走 `panel._run_on_worker`：`stall=None`，不设任何
墙钟，只由取消（关窗 / 停止 / 切会话）收手。
"""

from __future__ import annotations

from typing import Callable

#: 观察完成事件与进度记号的那一拍（毫秒）。定时器只回答"worker 立了事件没有 / 记号动了
#: 没有"，不是判据本身；20 ms 与一帧相当，嵌套等待期间的开销可以忽略。
POLL_MS = 20

#: **一步**的合法耗时上限（秒）：一份文档的正文解码（`.docx`/PDF/表格/幻灯片/ZIP），
#: `chat/attachment_tray` 的取材段实测几十毫秒到几秒，这里给 8 秒余量。
STEP_BUDGET = 8.0
#: 负载余量：同一台机器上跑三个测试进程时整段吞吐实测慢 3 倍以上。空闲阈值乘它，
#: 于是"一步"在负载下的合法上限是 24 秒，而不是被同样的 8 秒判卡住。
LOAD_FACTOR = 3.0


class Progress:
    """worker 侧的一枚**进度记号**：做完一步 `step()` 一次，等在那边的空闲阈值就续一期。

    只增不减、只有一个写者（worker 线程），读的是等在那边的 GUI 线程。Python 的整数自增
    在 GIL 下对这里唯一的用途（"和上一次看到的值比一比"）足够；不需要锁，也不需要
    `threading.Event` 那样一次性的语义——它表达的是"还在动"，不是"做完了"。

    它存在的**唯一**理由是把墙钟从"整段累计"变成"仅在无进展时生效"：没有它，读完了 9 份
    正在读第 10 份的那一次也会被砍掉（见模块文档 B）。
    """

    __slots__ = ("_value",)

    def __init__(self) -> None:
        self._value = 0

    def step(self) -> None:
        self._value += 1

    @property
    def value(self) -> int:
        return self._value


def stall_window() -> float:
    """**连续多久没有任何进展**才算卡住（秒）。

    一个数就能说清：`STEP_BUDGET × LOAD_FACTOR` = 8 × 3 = 24 秒。它回答的是"一步最长
    可能多久"，不是"整批最多多久"——每做完一步，`Progress` 记号一变，这个窗口就重新
    起算（见 :func:`await_completion`）。

    刻意**没有**整段上限：一份还在推进的活没有"迟到"可言，砍掉它只会把"机器慢"说成
    "附件准备超时"，再把整句话吞掉。真卡死的活由这个阈值在 24 秒内认出来；用户还可以
    随时按停止/关窗（`interrupt`）立刻收手。
    """
    return STEP_BUDGET * LOAD_FACTOR


def timeout_reason(count: int, seconds: float) -> str:
    """到点那一刻给用户看的那句话：**说清卡在哪、怎么再来一次**。

    不许只说"超时"——那句话既没交代等的是什么，也没给出下一步，而这一句本身已经没发
    出去了（输入与附件都还在，理由必须让人能照着做）。
    """
    count = max(0, int(count))
    what = "1 个附件" if count <= 1 else f"{count} 个附件"
    return (f"附件读取连续 {seconds:.0f} 秒没有任何进展（{what}）；"
            "可以再按一次发送重试，或者先删掉最大的那个附件")


def await_completion(job: dict, *, interrupt: Callable[[], str], stall: float | None,
                     owner, on_stall: Callable[[], None]) -> bool:
    """在事件循环里等 `job["done"]`；→ 等到了吗。

    `job` 是调用方的任务字典，本函数只碰四个键：`done`（`threading.Event`，**完成判据**）、
    `progress`（:class:`Progress` 或 None，**进展判据**）、`loop`（在等的那个 `QEventLoop`，
    供取消方叫醒）、以及调用方自己的载荷。

    等待是**真的在事件循环里睡**，不是空转：`QEventLoop.exec()` 把控制权交给 Qt（重绘 /
    输入 / 桌宠心跳照常跑，CPU 不涨）。叫醒有四条路，先到先算：

    1. 完成事件：短定时器每 `POLL_MS` 看一次（唯一不依赖 Qt 投递语义的那条路）；
    2. 进展：`progress.value` 变了 → 那枚空闲阈值定时器**续期**（这是 A/B 两条纪律的落点）；
    3. 取消：`interrupt()` 非空（关窗 / 停止 / 切会话）；
    4. 空闲阈值到点：整整 `stall` 秒没有任何进展，由 `on_stall` 立原因再叫醒。

    `stall=None` = 不设任何墙钟（通用工作，见模块文档 C）。`owner` 只用来挂那两个定时器，
    随窗口一起消失。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    if job["done"].is_set():
        return True
    if interrupt():
        return False
    loop = QEventLoop()
    job["loop"] = loop
    progress = job.get("progress")
    seen = progress.value if progress is not None else 0

    guard = None
    if stall is not None:
        guard = QTimer(owner)
        guard.setSingleShot(True)
        guard.setInterval(max(1, int(float(stall) * 1000)))
        guard.timeout.connect(on_stall)
        guard.start()

    def tick() -> None:
        nonlocal seen
        if job["done"].is_set() or interrupt():
            loop.quit()
            return
        if progress is None or guard is None:
            return
        current = progress.value
        if current != seen:
            # 还在动：把空闲阈值重新起算（不是"总共还能等多久"）。
            seen = current
            guard.start()

    poll = QTimer(owner)
    poll.setSingleShot(False)
    poll.setInterval(POLL_MS)
    poll.timeout.connect(tick)
    poll.start()
    try:
        loop.exec()
    finally:
        for timer in (poll, guard):
            if timer is None:
                continue
            try:
                timer.stop()
                timer.deleteLater()
            except RuntimeError:
                # 关窗时窗口连同它的子对象一起销毁：这两个定时器跟着没了，不需要（也不
                # 能）再停一个已删对象。这里只保证等待方一定往下走完。
                pass
        job.pop("loop", None)
    return job["done"].is_set()


__all__ = [
    "LOAD_FACTOR",
    "POLL_MS",
    "STEP_BUDGET",
    "Progress",
    "await_completion",
    "stall_window",
    "timeout_reason",
]
