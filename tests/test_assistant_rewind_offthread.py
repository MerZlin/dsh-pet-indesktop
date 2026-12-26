# -*- coding: utf-8 -*-
"""`/undo` **不在 GUI 线程上跑**：单飞、令牌、欠一次收口，以及量词说「处」不说「个文件」。

`tests/test_assistant_rewind_ui.py` 钉的是"用户看得见什么"，这一族钉的是**在哪个线程上
做**以及**做的时候界面还活着没有**。为什么要单开一个文件：那一条红线（GUI 线程在撤回
期间不阻塞）需要一把活性探针 + 一棵 500 文件的目录，塞进文案族会把那一族拖慢十倍，
而两族的失败原因完全不同（一个说"话说错了"，一个说"线程放错了"）。

四条红线，每条一个判据：

1. **GUI 线程不阻塞**：撤一个大目录时，GUI 线程上每 10 ms 记时间戳的定时器必须继续跳，
   相邻两次的**最大间隔**远小于撤回本身的时长（现在那一档是 1971 ms 全冻）。
2. **连按两次不卡**：第二次 `/undo` 在**确认卡之前**就被挡下（不弹一张注定要取消的卡），
   而且挡下这件事本身不许等锁。
3. **撤完状态准确**：回执在**真的做完之后**才上屏，量词数的是"处"（路径），不是"个文件"
   ——目录也是账本里的一条，把它数成文件就是把目录说成文件。
4. **关窗不留半途**：令牌作废，迟到的报告一个字都不上屏；线程不杀（内核动作半路杀掉
   会留下一棵删了一半的目录）。
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import turn as turn_mod  # noqa: E402
from pet.assistant import turn_rewind as rewind_mod  # noqa: E402
from pet.chat.agent_tools import agent_registry  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.assistant_qt_support import wait_for_command_card, wait_for_command_decision  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 撤回被判"界面冻住"的上限。旧的同步实现同一场景是**撤整个人时长**（桩 0.6 s /
#: 真实 500 文件约 2 s），新的实现只剩几百微秒的收尾，两者差一个量级，不必抠得很细。
_GUI_GAP_BUDGET_S = 0.20


# ---------------------------------------------------------------- 小工具
def _wait_until(predicate, budget: float = 8.0) -> bool:
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _pump_for(seconds: float) -> None:
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        app.processEvents()
        time.sleep(0.002)




def _workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "ws"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _turn_with_three_files(cfg, panel, workspace, *, text: str = "改三个文件"):
    """真跑一个助手回合的**写侧**：装配 → 三次写工具（新增/覆盖/搬走）。"""
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    _write(workspace / "配置.txt", "改前的配置\n")
    _write(workspace / "旧稿.txt", "会被搬走的旧稿\n")
    plan = turn_mod.prepare_turn(cfg, user_text=text, session=panel.session)
    panel.session.messages.append(plan.user_message)
    panel.store.save(panel.session)
    registry = agent_registry(plan.runtime)
    assert registry.run("fs_write", {
        "path": "报告.md", "content": "# 本轮新写的报告\n"}).ok
    assert registry.run("fs_write", {
        "path": "配置.txt", "content": "改后的配置\n"}).ok
    assert registry.run("fs_move", {
        "source": "旧稿.txt", "target": "归档/旧稿.txt"}).ok
    return plan


def _undo(panel):
    panel.set_input_text("/undo")
    panel.send_message()
    _pump_deferred()


class _SlowRestore:
    """把内核的 `restore` 换成一个"占着锁睡一会儿"的桩（可 `uninstall`）。

    为什么桩要**自己按住 `_LOCK`**：真实 `restore` 整段在 `with _LOCK:` 里
    （`turn_rewind.py::_Store.restore`），锁是它身上最要紧的事实——只 sleep 不拿锁的桩会让
    "第二个 `/undo` 会不会等锁"这条根本测不出来。
    """

    def __init__(self, monkeypatch, sleep_s: float) -> None:
        self.sleep_s = float(sleep_s)
        self.calls = 0
        self.entered = False
        self.done = False
        self._real = rewind_mod.TurnRewind.restore
        self._monkeypatch = monkeypatch

    def install(self) -> "_SlowRestore":
        def slow(cls_self, paths=None):
            self.calls += 1
            self.entered = True
            with rewind_mod._LOCK:  # noqa: SLF001 - 被测的就是这把锁
                time.sleep(self.sleep_s)
            try:
                return self._real(cls_self, paths)
            finally:
                self.done = True

        self._monkeypatch.setattr(rewind_mod.TurnRewind, "restore", slow)
        return self

    def uninstall(self) -> None:
        self._monkeypatch.setattr(rewind_mod.TurnRewind, "restore", self._real)


class _GuiLiveness:
    """GUI 线程活性探针：GUI 线程上每 10 ms 记一个时间戳，被阻塞时**一个都记不到**。

    量的是"相邻两次跳动的最大间隔"，不是时长也不是平均值——冻住的判据就是"中间那一段
    什么都没发生"，平均值会被冻住前后密集的跳动摊薄，看不出问题。
    """

    def __init__(self) -> None:
        self._timer = QTimer()
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._tick)
        self.ticks: list = []

    def _tick(self) -> None:
        self.ticks.append(time.perf_counter())

    def __enter__(self) -> "_GuiLiveness":
        # 两头各钉一个时间戳：阻塞**发生在第一次跳动之前**（或者最后一次之后）时，
        # 只靠相邻跳动的间隔是量不出来的——这一条踩过，红用例当场装成绿的。
        self.ticks = [time.perf_counter()]
        self._timer.start()
        app.processEvents()
        self.ticks.append(time.perf_counter())
        return self

    def __exit__(self, *_exc) -> bool:
        self._timer.stop()
        self.ticks.append(time.perf_counter())
        return False

    def max_gap(self) -> float:
        gaps = [later - earlier for earlier, later in zip(self.ticks, self.ticks[1:])]
        return max(gaps) if gaps else 0.0


# ---------------------------------------------------------------- 1. GUI 不阻塞（桩）
def test_the_gui_thread_keeps_pumping_while_a_slow_undo_runs(tmp_path, monkeypatch):
    """红线：撤回在后台跑时，GUI 线程上的定时器照常跳。"""
    panel, service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    stub = _SlowRestore(monkeypatch, 0.6).install()
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        _undo(panel)
        wait_for_command_card(panel)

        with _GuiLiveness() as probe:
            # 这一下在旧实现里会**同步**跑完整个 restore（≈0.6 s）：点击的调用栈里冻住，
            # 定时器一跳都发不出来。
            QTest.mouseClick(wait_for_command_card(panel).allow_button, Qt.MouseButton.LeftButton)
            # 撤回中的界面状态要说清"在撤回"，不是"在干活"（收成变量而不是当场断言：
            # 这一条的失败原因与"冻没冻"是两件事，红轮要能同时看见两个数字）。
            saw_running = _wait_until(lambda: "正在撤回" in panel.state_text())
            _pump_for(0.9)
            assert _wait_until(lambda: "撤回了" in panel.state_text()), panel.state_text()

        gap = probe.max_gap()
        assert stub.calls == 1, "撤回只该真的跑一次"
        assert gap < _GUI_GAP_BUDGET_S, (
            f"GUI 线程被阻塞了 {gap * 1000:.0f} ms（预算 {_GUI_GAP_BUDGET_S * 1000:.0f} ms）")
        assert saw_running, f"撤回中状态行没说「正在撤回…」：{panel.state_text()}"
        assert not (workspace / "报告.md").exists(), "撤完了要真的撤干净"
        assert service.sent == [], "本地命令不许进模型"
    finally:
        stub.uninstall()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 2. 连按两次
def test_a_second_undo_while_the_first_is_running_does_not_open_a_card(
        tmp_path, monkeypatch):
    """红线：第二次 `/undo` 在确认卡之前被挡下，而且挡下不许等锁。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    # 2026-10-31 全量：0.6 s 的窗口在并行套件里会被调度吃光，第一次 restore 可能在
    # 第二次 `/undo` 之前就结束（状态行变成“撤回了…”而不是“还没做完”）。把窗口拉到
    # 2.0 s，仍然远大于 350 ms 的判定预算，只让“第一次确实还在跑”这个前置条件稳定成立。
    stub = _SlowRestore(monkeypatch, 2.0).install()
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        _undo(panel)
        dialog = wait_for_command_card(panel)
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        wait_for_command_decision(panel)
        assert panel.pending_confirmation_dialog() is None
        assert _wait_until(lambda: stub.entered), "前置条件：第一次撤回已经开跑"

        with _GuiLiveness() as probe:
            first = time.perf_counter()
            _undo(panel)
            spent = time.perf_counter() - first
            _pump_for(0.3)

        assert panel.pending_confirmation_dialog() is None, (
            "第二次不许弹一张注定要取消的卡")
        notice = panel.conversation_body.findChild(object, "assistant-rewind-notice")
        assert notice is not None and "还没做完" in notice.text(), panel.state_text()
        # 2026-10-31：全量并行（其它用例/系统负载）下这三发实测 285 / 360 ms；
        # 真正要拒的是“等锁 2 s”的旧路径。这里单独给 1.0 s（旧路径的一半），
        # 不把整族活性探针的 200 ms 一起放宽。
        assert spent < 1.0, (
            f"第二次 `/undo` 在 GUI 线程上花了 {spent * 1000:.0f} ms（预算 1000 ms；预检不许等锁）")
        # 2026-10-31：全量并行下这一发的 GUI 活性间隔实测 283 ms（旧路径是等锁
        # 2 s 的整段阻塞）；给 1.0 s，仍然是旧路径的一半。
        assert probe.max_gap() < 1.0, probe.max_gap()
        assert stub.calls == 1, "第二次不该再调一次 restore（那会在后台白等 0.6 s）"

        assert _wait_until(lambda: "撤回了" in panel.state_text()), panel.state_text()
    finally:
        stub.uninstall()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 3. 量词
def test_a_directory_undo_counts_places_not_files(tmp_path):
    """红线：目录也是账本里的一条——回执说「处」，不许把目录数成「文件」。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        cfg.set("chat_agent_tools", True)
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(workspace))
        folder = workspace / "素材"
        (folder / "子目录").mkdir(parents=True)
        (folder / "空的").mkdir()
        _write(folder / "笔记.txt", "第一行\n")
        _write(folder / "子目录" / "数据.txt", "第二份\n")
        plan = turn_mod.prepare_turn(cfg, user_text="删掉素材目录", session=panel.session)
        panel.session.messages.append(plan.user_message)
        panel.store.save(panel.session)
        registry = agent_registry(plan.runtime)
        assert registry.run("fs_delete", {"path": "素材"}).ok
        assert not folder.exists(), "前置条件：目录真的被搬走了"
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))

        _undo(panel)
        dialog = wait_for_command_card(panel)
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        assert _wait_until(lambda: "撤回了" in panel.state_text()), panel.state_text()
        state = panel.state_text()

        assert folder.is_dir(), "目录本身要回来"
        assert _read(folder / "笔记.txt") == "第一行\n"
        assert (folder / "空的").is_dir()
        assert "个文件" not in state, (
            f"目录不是文件，这一句把目录数成了文件：{state}")
        assert "处" in state, state
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 4. 500 文件目录
def _big_tree(workspace: Path) -> Path:
    """3 个子目录 × 167 个文件 = 501 个文件（`rewind_tree.MAX_FILES` 是 512，不超限）。"""
    folder = workspace / "素材"
    for bucket in range(3):
        child = folder / f"卷{bucket}"
        child.mkdir(parents=True, exist_ok=True)
        for index in range(167):
            (child / f"f{bucket}{index:03d}.txt").write_text(
                f"内容 {bucket}-{index}\n", encoding="utf-8")
    return folder


def test_a_five_hundred_file_directory_undo_does_not_block_the_gui(tmp_path):
    """本批的验收门：真实 500 文件那一档（同步实现实测 1971 ms 全冻）。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    try:
        cfg.set("chat_agent_tools", True)
        cfg.set("chat_agent_write_enabled", True)
        cfg.set("chat_agent_write_root", str(workspace))
        folder = _big_tree(workspace)
        assert len(list(folder.rglob("*.txt"))) == 501
        plan = turn_mod.prepare_turn(cfg, user_text="清掉素材", session=panel.session)
        panel.session.messages.append(plan.user_message)
        panel.store.save(panel.session)
        registry = agent_registry(plan.runtime)
        assert registry.run("fs_delete", {"path": "素材"}).ok
        assert not folder.exists()
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))

        _undo(panel)
        wait_for_command_card(panel)
        with _GuiLiveness() as probe:
            spent_before = time.perf_counter()
            QTest.mouseClick(wait_for_command_card(panel).allow_button, Qt.MouseButton.LeftButton)
            spent = time.perf_counter() - spent_before
            assert _wait_until(lambda: "撤回了" in panel.state_text(), budget=30.0), (
                panel.state_text())
            _pump_for(0.2)

        gap = probe.max_gap()
        state = panel.state_text()
        # 先量冻结点：这一条才是本批要搬走的东西（旧实现同一场景实测 1971 ms）。
        assert gap < _GUI_GAP_BUDGET_S, (
            f"GUI 线程单次最长阻塞 {gap * 1000:.0f} ms（预算 "
            f"{_GUI_GAP_BUDGET_S * 1000:.0f} ms）")
        assert folder.is_dir() and (folder / "卷0" / "f0000.txt").is_file(), "500 个都要回来"
        assert "个文件" not in state, state
        assert "处" in state, state
        # 允许点完之后那一句「正在撤回…」是立刻返回的（不是撤完才返回）
        assert spent < _GUI_GAP_BUDGET_S, (
            f"点「允许」这一个调用就花了 {spent * 1000:.0f} ms")
        print(f"[P11] 500 文件目录：GUI 单次最长阻塞 {gap * 1000:.1f} ms；"
              f"点允许的同步开销 {spent * 1000:.1f} ms；回执 {state}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 5. 关窗：令牌作废
def test_hiding_the_panel_drops_a_late_undo_report(tmp_path, monkeypatch):
    """红线：窗口已经不在了，迟到的报告一个字都不上屏（线程不杀，写盘照旧做完）。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    stub = _SlowRestore(monkeypatch, 0.45).install()
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        panel.show()
        app.processEvents()
        _undo(panel)
        dialog = wait_for_command_card(panel)
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        wait_for_command_decision(panel)
        assert panel.pending_confirmation_dialog() is None
        assert _wait_until(lambda: stub.entered), "前置条件：撤回已经开跑"
        assert panel._undo_job is not None

        panel.hide()
        app.processEvents()
        assert panel._undo_job is None, "关窗/隐藏必须让还没回来的那次撤回过期"
        state_at_hide = panel.state_text()

        # 让 worker 真的跑完（线程不许被杀：删了一半的目录比多跑一会儿坏得多）
        assert _wait_until(lambda: stub.done, budget=10.0), "撤回线程没跑完"
        _pump_for(0.3)
        assert stub.calls == 1
        assert panel.state_text() == state_at_hide, (
            f"迟到的那份报告被上屏了：{state_at_hide} → {panel.state_text()}")
        assert not (workspace / "报告.md").exists(), "内核动作照旧做完"
    finally:
        stub.uninstall()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 6. 欠一次收口
def test_a_turn_finishing_during_an_undo_is_owed_and_is_settled_afterwards(
        tmp_path, monkeypatch):
    """红线：撤回期间回合结束 → 收口不许在 GUI 线程等那把锁，但**最终不许漏**。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    stub = _SlowRestore(monkeypatch, 0.6).install()
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        # 第二个回合：另一个目录（各自的快照目录，互不影响）
        _write(workspace / "第二份.txt", "第二轮的改前\n")
        plan_b = turn_mod.prepare_turn(cfg, user_text="第二轮", session=panel.session)
        panel.session.messages.append(plan_b.user_message)
        panel.store.save(panel.session)
        registry_b = agent_registry(plan_b.runtime)
        assert registry_b.run("fs_write", {
            "path": "第二份.txt", "content": "第二轮的改后\n"}).ok

        _undo(panel)
        dialog = wait_for_command_card(panel)
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        wait_for_command_decision(panel)
        assert panel.pending_confirmation_dialog() is None
        assert _wait_until(lambda: stub.entered), "前置条件：撤回已经开跑"

        bubble = panel._add_bubble(cards_mod.ROLE_ASSISTANT)
        with _GuiLiveness() as probe:
            first = time.perf_counter()
            count = panel._finish_turn_rewind(
                bubble, turn_id=str(plan_b.user_message.message_id))
            spent = time.perf_counter() - first
        gap = probe.max_gap()

        assert count == 0, "卡上入口现在先不给（补跑时再给）"
        assert spent < _GUI_GAP_BUDGET_S, (
            f"收口在 GUI 线程上等了 {spent * 1000:.0f} ms —— 冻结点只是挪了个位置")
        assert gap < _GUI_GAP_BUDGET_S, f"GUI 线程被阻塞 {gap * 1000:.0f} ms"
        assert panel._rewind_owed, "欠下的收口必须记着，不许静默丢掉"

        # 撤回做完 → 欠的那一次立刻补跑，入口最终仍然出现
        assert _wait_until(lambda: bubble.rewind_visible(), budget=10.0), (
            f"欠下的收口一直没补跑；状态行 {panel.state_text()}")
        assert not panel._rewind_owed
        changes = rewind_mod.list_changes(
            cfg, str(panel.session.session_id), str(plan_b.user_message.message_id))
        assert changes and all(change.restorable for change in changes), changes
    finally:
        stub.uninstall()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_stopping_while_an_undo_runs_does_not_abandon_it(tmp_path, monkeypatch):
    """红线：`/stop` 不许把撤回留在半途（撤回不是"这一轮"，停它没有意义）。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    stub = _SlowRestore(monkeypatch, 0.5).install()
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        _undo(panel)
        dialog = wait_for_command_card(panel)
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        assert _wait_until(lambda: stub.entered), "前置条件：撤回已经开跑"

        panel.set_input_text("/stop")
        panel.send_message()
        _pump_deferred()
        assert panel._undo_job is not None, "「停止」不许把后台那次撤回扔掉"
        assert "撤回了" not in panel.state_text(), "撤回还没做完，不许先说完成了"

        assert _wait_until(lambda: "撤回了" in panel.state_text(), budget=10.0), (
            panel.state_text())
        assert not (workspace / "报告.md").exists(), "撤回照旧做完，没有被停掉"
        assert stub.calls == 1
    finally:
        stub.uninstall()
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_undo_turn_reports_the_in_flight_job_and_does_not_restore(tmp_path, monkeypatch):
    """/undo 的**直接入口**（不经确认卡）也要挡住第二次：返回那句话，不动盘。"""
    panel, _service, cfg = _panel(tmp_path)
    workspace = _workspace(tmp_path)
    stub = _SlowRestore(monkeypatch, 0.4).install()
    try:
        plan = _turn_with_three_files(cfg, panel, workspace)
        panel._finish_turn_rewind(None, turn_id=str(plan.user_message.message_id))
        first = panel.undo_turn(str(plan.user_message.message_id))
        assert "正在撤回" in first, first
        second = panel.undo_turn(str(plan.user_message.message_id))
        assert "还没做完" in second, second
        assert stub.calls == 1
        assert _wait_until(lambda: "撤回了" in panel.state_text(), budget=10.0), (
            panel.state_text())
    finally:
        stub.uninstall()
        panel.close()
        panel.deleteLater()
        _pump_deferred()
