# -*- coding: utf-8 -*-
"""页内子任务视图的三条行为：读在工作线程、读失败可重试、展开状态跨更新留住。

三条都是 FEIYU §16.7 的判据，且都落在同一个文件（`pet/assistant/task_tree_view.py`）
的公开面上：

* **R5** 展开时读 child 不许冻住界面 ← `test_the_child_read_runs_off_the_gui_thread`
  / `test_the_detail_says_it_is_reading_while_the_answer_is_in_flight`；
* **R4** 读失败之后重新展开要能再试一次 ←
  `test_a_read_that_failed_is_asked_again_when_the_row_is_reopened`；
* **R7** 一次普通的状态更新不许把用户展开的那一行收起来 ←
  `test_an_expanded_row_keeps_its_detail_across_a_fact_update`。

另外三条钉住异步本身必须守住的性质（不带这三条，异步就是新的骗人面）：

* 迟到的旧答案不许覆盖新答案（控件代次）←
  `test_a_superseded_answer_never_reaches_the_row`；
* **同一个 child 只许一条在飞**：读在飞时连续收起/展开 10 次仍然只有一次 RPC ←
  `test_a_read_in_flight_is_not_duplicated_by_repeated_expand_and_collapse`，而那次
  展开的意图不许被吃掉 ← `test_a_failure_that_lands_after_another_expand_is_retried_once`；
* 收起 / 销毁之后迟到的回音不许往**已经不画的控件**上写 ←
  `test_an_answer_that_lands_while_collapsed_is_cached_not_drawn` /
  `test_a_late_answer_for_a_removed_row_does_not_touch_it`。

同步手段全部是**真事件屏障**（先挂信号再动手、`QEventLoop` 等回音、`Thread.join` 等
收口）。这里没有一处"睡一会儿应该就好了"的固定 sleep。
"""

from __future__ import annotations

import os
import threading
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

_APP: list = []

#: 读口被挡住时最多等多久（宽预算：CI runner 比本机慢数倍；超时即判红，不放行）。
ANSWER_TIMEOUT_S = 20.0


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


# --------------------------------------------------------------- 事实与替身
def _spawn_row(task_id: str = "task:7-0001", *, turn_id: str = "turn:t1") -> dict:
    """父回合里那条 `task.spawn` 投影行（`pet-tools` 自己的产出格式）。"""
    return {
        "tool_name": "task.spawn",
        "summary": ("child %s is spawned (2 request(s) reserved, "
                    "600000 ms wall clock, 300000 ms tool time)" % task_id),
        "outcome": "succeeded",
        "operation_id": "op-spawn-" + task_id.rsplit("-", 1)[-1],
        "turn_id": turn_id,
    }


def _read_row(task_id: str = "task:7-0001", *, status: str = "committed",
              turn_id: str = "turn:t1") -> dict:
    return {
        "tool_name": "task.read",
        "summary": "task %s: %s" % (task_id, status),
        "outcome": "succeeded",
        "operation_id": "op-read-" + task_id.rsplit("-", 1)[-1],
        "turn_id": turn_id,
    }


def _rows(*extra):
    from pet.assistant import task_tree

    return task_tree.fold([_spawn_row(), *extra])


def _call(tool: str = "fs.read", target: str = "notes.txt"):
    """一条 child 自己的工具调用（`ChildToolCall` 的同形状替身）。"""
    return types.SimpleNamespace(tool=tool, target_kind="file", target=target,
                                 outcome="succeeded", error_class="", duration_ms=30)


def _view(*calls):
    return types.SimpleNamespace(tool_calls=tuple(calls), tool_calls_known=True,
                                 tool_time_spent_ms=0, tool_calls_truncated=False)


class _ScriptedReader:
    """一个按调用次序给答案的 `task.read` 读口。

    每一档答案可以：`view`（正常返回）、`error`（抛出来）、`gate`（先被 Event 挡住，
    用来把"回音迟到"这件事造成真的）。它还记下**在哪根线程上**跑的——R5 的全部证据。
    """

    def __init__(self, *answers) -> None:
        self.answers = list(answers) or [{"view": _view()}]
        self.calls: list = []
        self.threads: list = []
        self.handles: list = []
        self.on_gui_thread: list = []
        self.entered = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, task_id):
        with self._lock:
            index = len(self.calls)
            self.calls.append(str(task_id))
            self.threads.append(threading.current_thread().name)
            self.handles.append(threading.current_thread())
            self.on_gui_thread.append(threading.current_thread() is threading.main_thread())
            answer = self.answers[min(index, len(self.answers) - 1)]
        self.entered.set()
        gate = answer.get("gate")
        if gate is not None and not gate.wait(ANSWER_TIMEOUT_S):
            raise RuntimeError("这根屏障没有被放行")
        error = answer.get("error")
        if error is not None:
            raise error
        return answer.get("view")


def _panel(child_reader=None):
    from pet.assistant import task_tree_view

    _qapp()
    host = QWidget()
    panel = task_tree_view.SubtaskPanel(host, child_reader=child_reader)
    panel.show_rows(_rows())
    return host, panel


# --------------------------------------------------------------- 事件屏障
class _SignalBarrier:
    """**先挂屏障再动手**：收满 `count` 次回音（或超时）才返回（真事件循环，不猜时序）。

    先连后动手是这条帮手的全部意义：读是工作线程起的，回音可能比断言还早到，
    "事后再 pump" 就会漏掉那一次派发。
    """

    def __init__(self, signal, *, count: int = 1, timeout_ms: int = 20_000) -> None:
        self._signal = signal
        self._count = int(count)
        self._received: list = []
        self._loop = QEventLoop()
        self._timer = QTimer()
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._loop.quit)
        self._signal.connect(self._on_signal)
        self._timer.start(timeout_ms)

    def _on_signal(self, payload=None) -> None:
        self._received.append(payload)
        if len(self._received) >= self._count:
            self._loop.quit()

    def wait(self) -> list:
        try:
            if len(self._received) < self._count:   # 万一同线程当场就到：别再等一次
                self._loop.exec()
        finally:
            self._timer.stop()
            self._signal.disconnect(self._on_signal)
        assert self._received, "等不到那根信号（超时）：工作线程没有回音"
        return self._received


def _await_signal(signal, action, *, count: int = 1):
    """先挂屏障再动手；返回收到的回音（`count > 1` 时返回全部）。"""
    barrier = _SignalBarrier(signal, count=count)
    action()
    received = barrier.wait()
    return received[0] if count == 1 else received


def _expand(row):
    """展开这一行，并真等到 `task.read` 的回音落地。"""
    return _await_signal(row.childReadResolved, row.toggle)


# --------------------------------------------------------------- R5：不在 GUI 线程
def test_the_child_read_runs_off_the_gui_thread():
    """R5：`task.read` 在**工作线程**里跑，不在点开这一行的那根线程上。"""
    reader = _ScriptedReader({"view": _view(_call())})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    _expand(row)

    assert reader.calls == ["task:7-0001"], reader.calls
    assert reader.on_gui_thread == [False], (
        "`task.read` 在 GUI 线程上同步跑了：展开这一行期间界面不处理任何事件"
        f"（线程={reader.threads!r}，客户端超时 45 s）")
    assert reader.threads[0].startswith("assistant-subtask-read"), reader.threads


def test_the_detail_says_it_is_reading_while_the_answer_is_in_flight():
    """读还在路上时明细如实说"正在读"，回音到了它自己刷新（界面这期间没被冻住）。"""
    gate = threading.Event()
    reader = _ScriptedReader({"gate": gate, "view": _view(_call("fs.read", "notes.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    row.toggle()
    assert reader.entered.wait(ANSWER_TIMEOUT_S), "工作线程根本没进读口"
    assert row.child_view() is None
    assert "正在读" in row.detail_text(), row.detail_text()

    # GUI 线程一直活着：放行之后回音照样被派发（这一步本身就是"没被冻住"的证据）
    _await_signal(row.childReadResolved, gate.set)

    # 动作与目标之间是主区那一套分隔符（`读取 · 项目笔记.md`）：展开区跟着主区改了写法，
    # 断言因此从 `读取文件(notes.txt)` 更新成这一句（括号紧贴的调用式读起来像调试输出）。
    assert "读取文件 · notes.txt" in row.detail_text(), row.detail_text()
    assert "notes.txt" in row.detail_text(), row.detail_text()
    assert row.child_view() is not None


# --------------------------------------------------------------- R4：失败可重试
def test_a_read_that_failed_is_asked_again_when_the_row_is_reopened():
    """R4：断链一次不许把这一行钉死；收起再展开就是重试。"""
    reader = _ScriptedReader({"error": RuntimeError("链路断了一次")},
                             {"view": _view(_call("fs.read", "notes.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    _expand(row)
    detail = row.detail_text()
    assert "没能读取子任务调用记录" in detail, detail
    assert "链路断了一次" in row.tool_log.toolTip()
    assert "链路断了一次" not in detail
    assert row.child_view() is None

    row.toggle()                      # 收起
    assert not row.is_expanded()
    _expand(row)                      # 再展开 = 重试

    assert reader.calls == ["task:7-0001", "task:7-0001"], reader.calls
    assert row.child_view() is not None, "重试成功了却仍然显示读不出来：" + row.detail_text()
    assert "读取文件 · notes.txt" in row.detail_text(), row.detail_text()


def test_a_read_that_already_succeeded_is_not_asked_again():
    """读到过就不再问：重试只补失败的，不是每次展开都打一次 RPC。"""
    reader = _ScriptedReader({"view": _view(_call())})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    _expand(row)
    row.toggle()
    row.toggle()                      # 又一次展开（答案已经在行上）
    assert row.is_expanded()
    assert reader.calls == ["task:7-0001"], reader.calls


# --------------------------------------------------------------- 单飞：在飞不重复起线程
def _read_threads_alive() -> set:
    return {thread for thread in threading.enumerate()
            if thread.name.startswith("assistant-subtask-read") and thread.is_alive()}


def test_a_read_in_flight_is_not_duplicated_by_repeated_expand_and_collapse():
    """读还在飞时连续收起/展开 10 次：只许**一次** RPC、最多**一条**在飞。

    `threading.Thread.start()` 当场把线程登记进 `threading.enumerate()`，而这条读被
    Event 挡住不会退出 ⇒ "这 10 次又起了几根线程"是可数的**确定事实**，不是概率。
    """
    gate = threading.Event()
    reader = _ScriptedReader({"gate": gate, "view": _view(_call("fs.read", "notes.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    before = _read_threads_alive()
    row.toggle()                                  # 展开 → 起**一条**读
    assert reader.entered.wait(ANSWER_TIMEOUT_S), "工作线程根本没进读口"
    assert len(_read_threads_alive() - before) == 1, "第一条读没有停在读口里"

    for _ in range(10):                           # 收起 / 再展开，来回 10 次
        row.toggle()
        row.toggle()

    started = _read_threads_alive() - before
    assert row.is_expanded()
    assert len(started) == 1, (
        "读还在飞的时候连续收起/展开，给同一个 child 又起了 "
        f"{len(started) - 1} 根新线程（无界重复 RPC）：{sorted(t.name for t in started)}")
    assert reader.calls == ["task:7-0001"], (
        "这些展开真的打到了服务端：" + str(reader.calls))

    _await_signal(row.childReadResolved, gate.set)   # 放行那唯一的一条
    assert "读取文件 · notes.txt" in row.detail_text(), row.detail_text()
    assert row.child_view() is not None
    assert reader.calls == ["task:7-0001"], "成功之后又补问了一次：" + str(reader.calls)


def test_a_failure_that_lands_after_another_expand_is_retried_once():
    """在飞时那次展开的意图不许被吃掉：旧读失败落地后**补一次**重试（仍只一条在飞）。"""
    gate = threading.Event()
    reader = _ScriptedReader({"gate": gate, "error": RuntimeError("链路断了一次")},
                             {"view": _view(_call("fs.read", "notes.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    row.toggle()                                  # 展开 → 读在飞（被 gate 挡住）
    assert reader.entered.wait(ANSWER_TIMEOUT_S), "工作线程根本没进读口"
    row.toggle()                                  # 收起

    # 屏障先挂上（要收两次回音：失败那次 + 补发的那次），再展开并放行旧的读
    barrier = _SignalBarrier(row.childReadResolved, count=2)
    row.toggle()                                  # 再展开：这一刻第一次读还在飞
    assert reader.calls == ["task:7-0001"], (
        "在飞的读还没落地就又发了一次请求：" + str(reader.calls))
    gate.set()                                    # 旧的读现在失败落地
    results = barrier.wait()

    assert len(results) == 2, f"只收到 {len(results)} 次回音，重试没有被补发"
    assert reader.calls == ["task:7-0001", "task:7-0001"], (
        "失败落地后没有补发重试：" + str(reader.calls))
    assert row.child_view() is not None, "重试的答案没有落到这一行：" + row.detail_text()
    assert "读取文件 · notes.txt" in row.detail_text(), row.detail_text()


# --------------------------------------------------------------- 代次：旧答案作废
def test_a_superseded_answer_never_reaches_the_row():
    """状态换代时还在飞的那次读：它的答案**不许**上屏；落地后才补发一次新读。

    单飞之后"旧答案盖住新答案"在同一个 child 上已经不可能（同一时刻只有一条在飞），
    所以这一条钉的是换代策略本身：旧代的回音只用来**收口**（腾出"在飞"名额），
    既不改事实、也不重画；新的那次读在它落地后才发出去。
    """
    gate = threading.Event()
    reader = _ScriptedReader({"gate": gate, "view": _view(_call("fs.read", "old.txt"))},
                             {"view": _view(_call("fs.write", "new.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    row.toggle()                      # 展开 → 第一次读在飞（被 gate 挡住）
    assert reader.entered.wait(ANSWER_TIMEOUT_S), "工作线程根本没进读口"

    # 这条 child 的状态词变了（新事实）：旧的读作废，但**不另起线程**（单飞）
    barrier = _SignalBarrier(row.childReadResolved, count=2)   # 旧答案落地 + 补发的那次
    panel.show_rows(_rows(_read_row(status="committed")))
    assert reader.calls == ["task:7-0001"], (
        "旧的还在飞就又发了一次请求：" + str(reader.calls))

    gate.set()                        # 旧的答案现在才回来
    barrier.wait()

    assert reader.calls == ["task:7-0001", "task:7-0001"], (
        "换代之后没有补发恰好一次新读：" + str(reader.calls))
    assert "old.txt" not in row.detail_text(), (
        "换代之后旧答案上屏了：" + row.detail_text())
    assert "new.txt" in row.detail_text(), row.detail_text()


# --------------------------------------------------------------- 收起 / 销毁
def test_an_answer_that_lands_while_collapsed_is_cached_not_drawn():
    """收起之后迟到的回音只回到行上，不往已经收起的明细里写。"""
    gate = threading.Event()
    reader = _ScriptedReader({"gate": gate, "view": _view(_call("fs.read", "notes.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    row.toggle()
    assert reader.entered.wait(ANSWER_TIMEOUT_S), "工作线程根本没进读口"
    row.toggle()                      # 用户先收起了
    before = row.detail_text()

    _await_signal(row.childReadResolved, gate.set)

    assert row.detail_text() == before, "收起状态下迟到的答案不许往明细里写"
    assert row.child_view() is not None, "答案要留在行上（再展开直接用）"
    row.toggle()
    assert "读取文件 · notes.txt" in row.detail_text(), row.detail_text()
    assert reader.calls == ["task:7-0001"], reader.calls


def test_a_late_answer_for_a_removed_row_does_not_touch_it():
    """行已经销毁（这一批 child 没了）时，还在飞的那次读回来只许写纯 Python 事实。

    两侧一起钉：
    1. `threading.excepthook` 抓工作线程里的一切异常——任何一次 Qt 调用落到死掉的
       C++ 对象上，PySide 会抛 `RuntimeError`，这里立刻看见；
    2. 反过来证明"事实确实写进去了"：死对象的 Python 侧 `child_view()` 拿得到答案
       （纯属性读，不碰 Qt）。两半合起来才是"写了纯 Python 事实、没碰 Qt"。
    """
    import shiboken6

    gate = threading.Event()
    reader = _ScriptedReader({"gate": gate, "view": _view(_call())})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    row.toggle()
    assert reader.entered.wait(ANSWER_TIMEOUT_S), "工作线程根本没进读口"
    stale = reader.handles[0]

    caught: list = []
    previous_hook = threading.excepthook
    threading.excepthook = caught.append
    try:
        panel.show_rows(())           # 这一批 child 没了：行摘掉并 deleteLater
        QCoreApplication.sendPostedEvents(row, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(row), "前置：这一行的 C++ 对象应当已经销毁"
        gate.set()
        stale.join(ANSWER_TIMEOUT_S)
    finally:
        threading.excepthook = previous_hook

    assert not stale.is_alive(), "读线程没有收口"
    assert caught == [], f"迟到的答案在已销毁的控件上碰了 Qt：{caught}"
    assert row.child_view() is not None, (
        "答案没有被写成纯 Python 事实（`child_view()` 是纯属性读，不许碰 Qt）")


# --------------------------------------------------------------- R7：展开留住
def test_an_expanded_row_keeps_its_detail_across_a_fact_update():
    """R7：同一条 child 的状态更新落在同一个控件上，展开状态与明细都留着。"""
    reader = _ScriptedReader({"view": _view(_call("fs.read", "notes.txt"))},
                             {"view": _view(_call("fs.write", "notes.txt"))})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    _expand(row)
    assert row.is_expanded() is True, "前置：这一行展开不了"
    assert "读取文件 · notes.txt" in row.detail_text(), row.detail_text()

    # 下一帧：同一条 child 多了一条 `task.read` 状态行（spawned → committed）
    _await_signal(row.childReadResolved,
                  lambda: panel.show_rows(_rows(_read_row(status="committed"))))

    assert panel.row_widgets()[0] is row, "同一 child 的普通状态更新不该重建控件"
    assert row.is_expanded() is True, (
        "视图更新把用户展开的那一行收回去了："
        f"status={row.row().status!r}")
    assert row.row().status == "committed"
    assert "写文件 · notes.txt" in row.detail_text(), (
        "状态词变了却没重读：展开着的那一行还摆着上一次的工具行：" + row.detail_text())
    assert reader.calls == ["task:7-0001", "task:7-0001"], (
        "状态词变了要重读一次（上一次读到的是旧事实），也不许多问：" + str(reader.calls))


def test_a_fact_update_that_changes_nothing_does_not_read_again():
    """额度/正文同样的那一帧不重读：复用控件不是每次都打一次 `task.read`。"""
    reader = _ScriptedReader({"view": _view(_call())})
    host, panel = _panel(reader)
    row = panel.row_widgets()[0]

    _expand(row)
    # 同一批事实再喂一遍（签名相同）→ 幂等，不重建也不重读
    panel.show_rows(_rows())
    assert panel.row_widgets()[0] is row
    assert reader.calls == ["task:7-0001"], reader.calls


if __name__ == "__main__":  # pragma: no cover - 手动跑时看得清是哪一条
    raise SystemExit(pytest.main([__file__, "-v"]))
