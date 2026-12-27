"""附件取材的跨线程等待器（4.5.0：普通 AI 对话窗的发送路径）。

**为什么有这个模块**：助手面板在 4.5.0 P0-2 已经把"发送前的附件取材"搬出了 GUI 线程，
普通 AI 对话窗当时不在允许清单里——`pet/chat/widgets.py` 的发送路径仍然在 GUI 线程上
同步调 `attachment_prompt()` / `image_payloads()`（读文本、解 ZIP/OOXML、解析 PDF、
base64 编码图片）。拖一份大 PDF 进来按发送，对话窗、桌宠动画、重绘一起停住。

**四条纪律**（与助手面板逐条对齐，同一个取材入口 `attachment_tray` 的纯函数）：

1. **快照**：GUI 线程只拿 `send_snapshot()`（纯路径元组，不 stat、不打开文件）；
2. **worker**：校验 + 取材整段在一条短命 daemon 线程上做完，返回**纯数据**；
3. **排队信号**：worker 的结果经 `QObject.finished`（排队连接）回到 GUI 线程，
   不在 worker 上碰任何 Qt 控件；
4. **在事件循环里等**：判据是 worker 立的**完成事件**（`pet.prepare_wait`），信号只是
   快通道——同线程 `emit` 不唤醒事件循环，只认信号会一直坐到墙钟（2026-12-12 实测：
   确定性 30 秒，然后误报"附件准备超时"）。等待仍然在事件循环里睡（重绘/输入/桌宠
   心跳照常跑，CPU 不涨）。墙钟是**空闲阈值**而不是整段上限：每读完一份附件就续期
   一次，只有连续 `stall_window()` 秒毫无进展才算卡住——一份还在推进的活没有"迟到"
   可言。到点给的是**可重试**的原因。

**不要**把它写成 `while not done: processEvents(...)`：队列空时 `processEvents` 立刻
返回，那个形状是**空转**（助手面板实测：300 ms 的等待烧掉 281 ms CPU），
`tests/test_chat_attachment_async.py` 用 `process_time` 钉着这条。

单飞 / 可取消 / 迟到结果丢弃都在 `AttachmentPreparer` 里：令牌 + `_interrupt` 是唯一
判据，关窗或超时立起 `_interrupt` 之后迟到的结果**一个字都不投**。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, Qt, Signal

from .. import prepare_wait
from .. import qt_delivery
from .attachment_tray import (
    AttachmentContentError,
    AttachmentSendPayload,
    attachment_prompt_for,
    image_payloads_for,
    send_snapshot,
    validation_problems_for,
)

#: 三种**自己造成的**中断原因（用户在等附件的时候动了手：停止 / 关窗 / 超时）。
PREPARE_STOPPED = "已停止"
PREPARE_CLOSED = "窗口关掉了"
PREPARE_TIMEOUT = "附件准备超时"
#: 单飞：同一时刻只允许一个准备任务，第二次请求直接拒绝（不起第二条线程）。
PREPARE_BUSY = "上一句的附件还在读，等它读完再发这一句"
#: 短命 worker 的线程名（关窗收口与探针靠它确认"跑在 worker 上、而且退干净了"）。
PREPARE_THREAD_NAME = "chat-attach-prepare"
#: 投递口在 GUI 侧登记表里的记号（worker 只认它，不碰 hop）。
_PREPARE_SURFACE_TOKEN = 1


@dataclass(frozen=True)
class ChatAttachmentSendPayload(AttachmentSendPayload):
    """普通 AI 对话窗的取材结果：在共享载荷上多加一条 "该给用户看的提示"。

    助手面板可以按严格口径取材（读不出来就整轮不发），因为它有常驻状态行与自己的
    拒绝文案；普通 AI 对话窗的口径是**非严格**的——附件读不出来时把原因写进正文、
    图片超限时跳过并提示（"收下 + 说明"而不是"一个字都发不出去"），那是它一直以来的
    行为，本批只换执行位置，不改判据。`notices` 就是旧 `image_payloads()` 发出去的那
    几句（纯字符串，跨线程安全）。
    """

    notices: tuple = ()


def chat_send_payload(paths, *, on_progress=None) -> ChatAttachmentSendPayload:
    """普通 AI 对话窗的取材：**纯函数**（不碰 Qt、不发信号、不读托盘状态）。

    判据与顺序逐条沿用旧发送路径，一行都没换：

    1. 校验（`validation_problems_for`）：文件被删/改坏/超限——有阻断原因就整轮不发，
       原因原样上屏，输入与附件都留着；
    2. 文本/Word/表格/幻灯片/PDF/压缩包正文（`attachment_prompt_for(strict=False)`）：
       读不出来时把 `[读取失败：原因]` 写进正文、超预算时截断并说明（旧口径）；
    3. 图片 base64（`image_payloads_for(strict=False)`）：超限的跳过并返回一句提示。

    校验放在最前面的**唯一**理由是：它原本就发生在"添加附件"那一刻，只是发送前不再
    复核；现在复核在 worker 上做，代价是零 GUI 停顿。把它当"新判据"是误解——它用的
    就是同一份 `validate_attachment_additions` 与同一套上限。

    `on_progress` 是给等待方的"还在动"（`pet/prepare_wait.Progress`）：校验一次、正文每份
    一次、图片每份一次，都报。它不做判断，也不许抛。
    """
    started = time.perf_counter()
    snapshot = send_snapshot(paths)
    if on_progress is not None:
        on_progress()
    problems = validation_problems_for(snapshot)
    if problems:
        return ChatAttachmentSendPayload(
            problems=tuple(problems), paths=snapshot,
            elapsed=time.perf_counter() - started)
    try:
        prompt = attachment_prompt_for(snapshot, strict=False, on_progress=on_progress)
        images, notices = image_payloads_for(snapshot, strict=False, on_progress=on_progress)
    except AttachmentContentError as exc:
        # 非严格口径下这两条路几乎不会抛（读不出来写正文、超限跳过），但真抛了也不许
        # 把异常甩给 worker 的兜底文案：原话更有用（例如"附件已不存在：x.png"）。
        return ChatAttachmentSendPayload(
            error=str(exc), paths=snapshot, elapsed=time.perf_counter() - started)
    return ChatAttachmentSendPayload(
        prompt=prompt, images=tuple(images), notices=tuple(notices), paths=snapshot,
        elapsed=time.perf_counter() - started)


class _PrepareHop(QObject):
    """把 worker 线程上的「附件取材做完了」投到 GUI 线程。

    与助手面板的 `_PrepareHop` 同一形态：**只投递、不判断、不持有窗口**。载荷是
    `(payload, token)`，两个都写成 `object`（令牌比较归接收槽，签名里写 `int` 在跨线程
    排队时是最难查的一类错）。

    **挂在 `AttachmentPreparer` 上**（它是 `ChatWindow` 的孩子）：C++ 析构由父对象在 GUI
    线程完成，与最后一个 Python 引用落在哪根线程无关。worker 侧也不持有它——投递口是
    `qt_delivery.borrowed_channel` 的记号句柄（只认登记表里的 token），所以"宿主先销毁、
    worker 后收口"时 wrapper 的最后一次释放仍在 GUI 线程。
    """

    finished = Signal(object, object)


@dataclass(frozen=True)
class PrepareOutcome:
    """一次发送准备的结果：`payload` 为 None = 没成功，`reason` 是给用户看的那句话。

    `kind` 只回答"为什么没成功"（`busy` = 单飞闸挡住 / `failed` = 超时 /
    `stopped` = 停止或关窗），调用方据此决定提示文案，不据此改行为。`retryable` 回答
    "再按一次发送能不能重试"——超时与单飞闸都是 `True`，提示里要把这一条说出来。
    """

    payload: object = None
    reason: str = ""
    kind: str = ""
    retryable: bool = False


class AttachmentPreparer(QObject):
    """串行化「发送前取材」：一次一个、可取消、可超时、迟到结果丢弃。

    宿主（`pet/chat/widgets.ChatWindow`）只做三件事：`run(paths)` 拿结果、
    `cancel(reason)` 收手、`busy()` 回答"还有没有在跑"。窗口上的墙钟是**空闲阈值**：每读完
    一份附件就续期一次，只有连续 `pet.prepare_wait.stall_window()` 秒毫无进展才算卡住。
    """

    def __init__(self, parent=None, *, stall: float | None = None,
                 thread_name: str = PREPARE_THREAD_NAME) -> None:
        super().__init__(parent)
        #: `None` = 用 `pet.prepare_wait.stall_window()`；给一个数就是测试/探针要的固定
        #: 空闲阈值，走同一条等待路径。
        self._stall = None if stall is None else float(stall)
        self._thread_name = str(thread_name)
        self._job: dict | None = None
        self._interrupt = ""
        self._seq = 0
        #: 投递跳板挂在准备器上：C++ 析构随宿主在 GUI 线程完成（见 `_PrepareHop`）。
        self._surfaces = qt_delivery.SurfaceRegistry("chat-attach-prepare")
        self._hop = _PrepareHop(self)
        self._hop.finished.connect(
            self._on_finished, Qt.ConnectionType.QueuedConnection)
        self._surfaces.track(_PREPARE_SURFACE_TOKEN, self._hop)
        #: worker 侧只拿这个记号句柄（不持有任何 QObject）；宿主没了它返回 False。
        self._post = qt_delivery.borrowed_channel(
            self._surfaces, _PREPARE_SURFACE_TOKEN, "finished")

    # ---------------------------------------------------------------- 取材本体
    @staticmethod
    def _capture(paths, on_progress=None) -> ChatAttachmentSendPayload:
        """取材本体：模块级纯函数（在 worker 线程上调用）。

        刻意**在调用时**按模块全局取 `chat_send_payload`（不是 `__init__` 里绑一个函数
        对象）：探针/用例替换模块里的名字时要真的生效，否则它们量到的是旧实现。
        """
        return chat_send_payload(paths, on_progress=on_progress)

    # ---------------------------------------------------------------- 查询
    def busy(self) -> bool:
        """有没有一个准备任务在跑（测试/探针读它；只回答问题，不触发动作）。"""
        return self._job is not None

    # ---------------------------------------------------------------- 主路径
    def run(self, paths) -> PrepareOutcome:
        """在 GUI 线程上调用：交一份快照，等 worker 回来（或取消/超时）。

        返回 `PrepareOutcome`。**没有附件时一条线程都不起**（纯文字轮的成本就是 0），
        这与旧路径（不认识附件就不做任何事）一致。
        """
        snapshot = send_snapshot(paths)
        if not snapshot:
            return PrepareOutcome(payload=ChatAttachmentSendPayload())
        if self._job is not None:
            return PrepareOutcome(reason=PREPARE_BUSY, kind="busy", retryable=True)
        self._interrupt = ""
        self._seq += 1
        token = self._seq
        # 显式排队连接（不靠 auto 推断）：worker 线程投递一次，槽一定在 GUI 线程跑。
        job = {"token": token,
               # 完成事件的判据（`pet.prepare_wait` 纪律 A）：worker 先立它，再发信号。
               "done": threading.Event(), "result": None,
               # 进展判据（纪律 B）：每读完一份就续期那枚空闲阈值。
               "progress": prepare_wait.Progress()}
        self._job = job
        capture = self._capture
        post = self._post
        count = len(snapshot)
        stall = (self._stall if self._stall is not None
                 else prepare_wait.stall_window())
        progress = job["progress"]

        def work() -> None:
            try:
                payload = capture(snapshot, progress.step)
            except Exception as exc:  # noqa: BLE001 - worker 里任何异常都变成一句人话
                payload = ChatAttachmentSendPayload(
                    error=f"附件没能读完（{type(exc).__name__}）", paths=snapshot)
            job["result"] = payload
            job["done"].set()
            # 宿主已经销毁时投递口返回 False（登记表里没有它了），不抛、不碰 Qt。
            post(payload, token)

        threading.Thread(target=work, name=self._thread_name, daemon=True).start()
        done = prepare_wait.await_completion(
            job, interrupt=lambda: self._interrupt, stall=stall,
            owner=self, on_stall=self._on_deadline)
        self._job = None
        if self._interrupt and self._interrupt != PREPARE_TIMEOUT:
            return PrepareOutcome(reason=self._interrupt, kind="stopped", retryable=True)
        if not done:
            return PrepareOutcome(
                reason=prepare_wait.timeout_reason(count, stall),
                kind="failed", retryable=True)
        return PrepareOutcome(payload=job["result"])

    def cancel(self, reason: str = PREPARE_STOPPED) -> bool:
        """把在途的发送准备作废（关窗 / 停止）。返回是否真的取消了一个。

        令牌与任务都不动：等待方看见 `_interrupt` 立刻收手，之后由 `run` 把任务清掉；
        迟到的结果在 `_on_finished` 里按 `_interrupt` 丢掉。
        """
        job = self._job
        if job is None:
            return False
        self._interrupt = str(reason or PREPARE_STOPPED)
        self._release(job)
        return True

    # ---------------------------------------------------------------- 内部
    @staticmethod
    def _release(job) -> None:
        """把等在这一个任务上的事件循环叫醒（结果到了 / 被取消 / 超时，都走这里）。"""
        loop = job.get("loop") if isinstance(job, dict) else None
        if loop is not None:
            loop.quit()

    def _on_deadline(self) -> None:
        """**连续没有进展**到点（空闲阈值，不是整段墙钟）：这一句不发，并让等待立刻
        收手（原因由调用方如实上屏；`Progress` 一动这个阈值就续期，见 `prepare_wait`）。
        """
        self._interrupt = PREPARE_TIMEOUT
        if self._job is not None:
            self._release(self._job)

    def _on_finished(self, _payload, token) -> None:
        """worker 做完了（GUI 线程）：叫醒等在**当前那一个**任务上的事件循环。"""
        job = self._job
        if job is None or job.get("token") != token or self._interrupt:
            # 关窗/停止/超时之后迟到的结果：一个字都不投（不投进已死的回合）。
            return
        self._release(job)
