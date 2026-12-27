# -*- coding: utf-8 -*-
"""B4：后台交付通知（助手在窗口隐藏/最小化时把活干完了，给一次轻通知）。

三条用户可见的纪律，本文件逐条钉住：

1. **只报已确认的事**：通知只在 `journal.confirm_delivery` 真的写成功之后才发。
   写盘没确认（还有待写 / flush 失败 / 交付确认写失败）一律**不通知**，那一轮
   照旧标成「保存失败 · 窗口已保留」——不许在没人看得见的地方谎报成功。
2. **前台不打扰**：窗口可见且没最小化时完成不弹（用户就在窗口前）；用户关了
   系统通知、或者正在免打扰期间也不弹（通知属于"打扰"这一侧，静默失败更安全）。
3. **点得回去**：通知点击 = 打开/聚焦**这个实例**的助手面板并切到那一轮所在的
   会话。面板忙（`select_session` 早退）或会话已不在时不许崩，也不许谎称切过去了
   ——所以 `reveal_session` 自己核对 `current_session_id()`；A 实例的通知永远
   点不到 B 实例去。

前 9 条是纯逻辑（`should_notify` / `build_notice` / `OncePerTurn`，零窗口），
其余走假 service 驱动**真面板**与真实的写盘屏障（`tests/test_assistant_panel.py`
的 `_FakeService`），通知通道用的是 `entry` 自己的取法
（`notifier_for(instance)` = `AppShell.system_notify`）与它自己的偏函数
（`functools.partial(reveal_session, instance)`）——不是测试另写一套。
"""

from __future__ import annotations

import functools
import itertools
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

import shiboken6  # noqa: E402

from pet.agent_link.assistant_mirror import STATE_DONE, STATE_FAILED  # noqa: E402
from pet.assistant import entry as asst_entry  # noqa: E402
from pet.assistant import jobs as job_mod  # noqa: E402
from pet.assistant import notify as notify_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import terminal_report  # noqa: E402
from pet.chat import terminal_reason as terminal_reason  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _panel,
    _pump_deferred,
    _seed_sessions,
    _send,
)

app = QApplication.instance() or QApplication([])

OUTCOMES = (
    journal_mod.OUTCOME_COMPLETED,
    journal_mod.OUTCOME_FAILED,
    journal_mod.OUTCOME_STOPPED,
    journal_mod.OUTCOME_ABANDONED,
)
CODES = ("", *sorted(journal_mod.REASONS))


# ---------------------------------------------------------------- 小工具


def _pump_until(predicate, budget: float = 20.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _Notices:
    """`AppShell.system_notify` 的替身：只记面板真正用到的那三个参数。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, title, message, *, on_click=None, **_kwargs) -> None:
        self.calls.append(
            {"title": str(title), "message": str(message), "on_click": on_click})

    def __len__(self) -> int:
        return len(self.calls)


class _Shell:
    """`AppShell` 的最小替身：只提供 `system_notify` 这一个既有出口。"""

    def __init__(self) -> None:
        self.notices = _Notices()

    def system_notify(self, title, message, *, on_click=None, **kwargs) -> None:
        self.notices(title, message, on_click=on_click, **kwargs)


class _Instance:
    """`PetInstance` 的最小替身：只提供 `entry` 真正用到的那几个面。"""

    def __init__(self, cfg, shell=None) -> None:
        self.config = cfg
        self.shell = shell
        self.enable_chat = True
        self.assistant_panel = None
        self.presented: list = []

    def _chat_window_usable(self, window):
        return window is not None and shiboken6.isValid(window)

    def _present_dialog(self, window, before_present=None, attempt=0):
        self.presented.append(window)
        if window.isMinimized():
            window.showNormal()
        else:
            window.show()
        window.raise_()


class _StoreProbe:
    """只接管写盘屏障读的那两个方法，其余原样转发（面板别处还在 save/load）。"""

    def __init__(self, real, *, pending: bool, flushed: bool) -> None:
        self._real = real
        self._pending = pending
        self._flushed = flushed
        self.flushes = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def has_pending_writes(self) -> bool:
        return self._pending

    def delivery_ticket(self):
        return None   # 探针不提供票据：面板退回 pending/flush 的老口径

    def flush(self, timeout: float = 10.0) -> bool:
        self.flushes += 1
        return self._flushed


def _arm(tmp_path, *, instance=None, **kwargs):
    """装好实例 + 面板：通知与回跳用的是 `entry` 自己那一对对象。"""
    cfg = Config(base=tmp_path)
    if instance is None:
        instance = _Instance(cfg, _Shell())
    else:
        instance.config = cfg
    service = _FakeService()
    panel = asst_panel.AssistantPanel(
        cfg,
        service=service,
        notifier=asst_entry.notifier_for(instance),
        reveal_session=functools.partial(asst_entry.reveal_session, instance),
        **kwargs,
    )
    instance.assistant_panel = panel
    return panel, service, cfg, instance


def _calls(instance) -> list:
    """这个实例收到的通知（`AppShell.system_notify` 那一条出口上的记录）。"""
    return instance.shell.notices.calls


def _complete_generation(panel) -> None:
    """补上"生成侧确实答完了"这一笔（真实 provider 在生成线程 finally 里写它）。

    假 service 不会写，而交付判定（`journal.derive_delivery`）要读它：没有这笔事实
    的一轮本来就**不能**确认做成——它同时也是"交付判定参与最终裁决"那条的外部输入。
    """
    journal = getattr(panel, "_journal", None)
    if journal is not None:
        journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)


def _finish(panel, service, rid, text="答案") -> None:
    """把这一轮收到终态（completed）并等写盘屏障走完（真实 flush + 真 journal）。"""
    _complete_generation(panel)
    service.finished.emit(rid, text)
    assert _pump_until(lambda: not panel._delivery_barriers, 20.0), (
        f"写盘屏障没有走完：{panel.state_text()}")


# ================================================================ 1. 纯逻辑（零窗口）


@pytest.mark.parametrize("delivered,hidden,minimized,enabled,quiet",
                         list(itertools.product((False, True), repeat=5)))
def test_should_notify_is_the_one_place_for_every_reason(
        delivered, hidden, minimized, enabled, quiet):
    """真值表 32 条：**所有**返回 False 的理由都收敛在这一个函数里。

    判据 = 写盘已确认 ∧（隐藏 ∨ 最小化）∧ 开关开着 ∧ 不静音。
    """
    expected = bool(delivered and (hidden or minimized) and enabled and not quiet)
    assert notify_mod.should_notify(
        delivered=delivered, hidden=hidden, minimized=minimized,
        enabled=enabled, quiet=quiet) is expected


@pytest.mark.parametrize("hidden,minimized,enabled,quiet", [
    (True, False, True, False),
    (False, True, True, False),
    (True, True, True, False),
    (False, False, True, False),
    (True, False, False, False),
    (True, False, True, True),
])
def test_an_unconfirmed_write_never_notifies(hidden, minimized, enabled, quiet):
    """写盘未确认时，别的条件再齐也不许通知（"成功"只能由已落盘的事实说）。"""
    assert notify_mod.should_notify(
        delivered=False, hidden=hidden, minimized=minimized,
        enabled=enabled, quiet=quiet) is False


@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("code", CODES)
def test_notice_wording_is_plain_language(outcome, code):
    """每条通知的文案都要是**人话**：不出现内部码/字段名，并告诉用户点一下能回去。"""
    notice = notify_mod.build_notice(
        instance_id="inst", session_id="sess", turn_id="turn",
        outcome=outcome, code=code)
    assert notice.title and notice.body
    text = notice.title + notice.body
    for token in ("turn_", "journal", "outcome", "None", "{", "}", "_"):
        assert token not in text, f"文案里漏了内部术语 {token!r}：{text}"
    assert "点一下" in notice.body, f"正文要说清点一下能回到哪：{notice.body}"
    assert len(notice.body) <= 60, f"正文太长（会撑爆通知卡）：{notice.body}"


def test_a_non_normal_end_is_never_worded_as_plain_done():
    """只有「正常回复结束」才可以说「做完了」；降级/截断/停下都不许。"""
    done = notify_mod.build_notice(outcome=journal_mod.OUTCOME_COMPLETED)
    assert "做完了" in done.body
    for code in CODES:
        if not code or code == journal_mod.REASON_NORMAL_END:
            continue
        body = notify_mod.build_notice(
            outcome=journal_mod.OUTCOME_COMPLETED, code=code).body
        assert "做完了" not in body, f"{code} 不许被说成「做完了」：{body}"


def test_a_failure_never_reads_like_success():
    for code in CODES:
        body = notify_mod.build_notice(
            outcome=journal_mod.OUTCOME_FAILED, code=code).body
        # 「没做完 · 还有未完成项」里的「完成」是**否定**用法（`terminal_report` 那一句
        # 状态行原文——P1-3 之后具体码压过四值，它不再被吞掉）。摘掉这半句之后正文里
        # 还剩「完成」，才说明它真的在报成功。
        claimed = body.replace("未完成项", "")
        assert "完成" not in claimed and "做完了" not in claimed, body


def test_the_payload_carries_the_four_identifiers_and_the_wording():
    notice = notify_mod.build_notice(
        instance_id="inst-1", session_id="sess-1", turn_id="turn-1",
        outcome=journal_mod.OUTCOME_STOPPED, code=journal_mod.REASON_USER_STOPPED)
    assert (notice.instance_id, notice.session_id, notice.turn_id) == (
        "inst-1", "sess-1", "turn-1")
    assert notice.outcome == journal_mod.OUTCOME_STOPPED
    assert notice.code == journal_mod.REASON_USER_STOPPED
    assert notice.title == notify_mod.TITLE


def test_the_one_shot_claim_is_bounded_and_ignores_an_unidentified_turn():
    """同一轮只发一次；认不出回合（空 id）不发；记录有界（不随回合数无界增长）。"""
    seen = notify_mod.OncePerTurn(limit=2)
    assert seen.claim("t1") is True
    assert seen.claim("t1") is False, "同一轮第二次必须被拒"
    assert seen.claim("") is False, "认不出是哪一轮就不发"
    assert seen.claim("t2") is True
    assert seen.claim("t3") is True
    assert len(seen) <= 2, "记录必须有界"
    assert seen.claim("t2") is False
    assert seen.claim("t1") is True


def test_the_decision_module_is_qt_free():
    """判定与文案必须能脱离窗口单测：`pet/assistant/notify.py` 零 Qt。"""
    source = Path(notify_mod.__file__).read_text(encoding="utf-8")
    assert "PySide6" not in source
    assert "QtCore" not in source and "QtWidgets" not in source


# ================================================================ 2. 发射点（真面板）


def test_a_write_that_never_confirms_does_not_notify(tmp_path):
    """写盘一直没确认（`has_pending_writes()` 恒真 → 超时）：不通知，且如实报未确认。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        panel.store = _StoreProbe(panel.store, pending=True, flushed=True)
        service.finished.emit(rid, "答案")
        app.processEvents()
        turn_id = next(iter(panel._delivery_barriers))
        # 快进重试计数：真实等待是 10ms × 1000 = 10 秒，这里换成"已经等满"。
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert _calls(instance) == [], "写盘没确认就通知 = 谎报成功"
        assert "保存失败" in panel.state_text()
        assert "没有确认交付" in panel.state_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failed_flush_does_not_notify(tmp_path):
    """`flush` 返回 False（写盘明确失败）：不通知，窗口保留 + 标明未确认交付。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        panel.store = _StoreProbe(panel.store, pending=False, flushed=False)
        service.finished.emit(rid, "答案")
        assert _pump_until(lambda: not panel._delivery_barriers)

        assert _calls(instance) == []
        assert "保存失败" in panel.state_text()
        assert "没有确认交付" in panel.state_label.toolTip()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_failed_delivery_commit_does_not_notify(tmp_path):
    """`confirm_delivery` 返回 `written=False`：不通知（恢复记录里没有这一轮的交付）。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        journal = panel._journal
        assert journal is not None
        journal.confirm_delivery = lambda *a, **k: ("completed", "x", False)
        service.finished.emit(rid, "答案")
        # 写盘屏障在"写完"与"确认交付"两步之间还有一次 10ms 轮询：等它收口。
        assert _pump_until(lambda: not panel._delivery_barriers)

        assert _calls(instance) == []
        assert "保存失败" in panel.state_text(), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_foreground_completion_does_not_notify(tmp_path):
    """窗口就在前台（可见 + 未最小化）：交付照常确认，但一条通知都不弹。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        _pump_deferred()
        assert not panel.isHidden() and not panel.isMinimized()
        rid = _send(panel, service)
        _finish(panel, service, rid)

        assert _calls(instance) == [], "前台完成不该打扰"
        assert panel.state_text().startswith("完成"), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_hidden_completion_notifies_once(tmp_path):
    """窗口隐藏后完成：交付确认 → 一条通知，带可点击的回跳目标。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.hide()
        assert panel.isHidden() and not panel.isMinimized()
        rid = _send(panel, service)
        _finish(panel, service, rid)

        assert len(_calls(instance)) == 1, _calls(instance)
        call = _calls(instance)[0]
        assert call["title"] == notify_mod.TITLE
        assert "点一下" in call["message"]
        assert callable(call["on_click"]), "通知必须可点击回到那一轮"
        assert panel.state_text().startswith("完成"), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_minimized_completion_notifies_once(tmp_path):
    """窗口最小化后完成：同样只发一次（最小化不算"前台"，用户看不见结果）。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.showMinimized()
        _pump_deferred()
        assert panel.isMinimized(), "离屏下 showMinimized 必须真的被认成最小化"
        rid = _send(panel, service)
        _finish(panel, service, rid)

        assert len(_calls(instance)) == 1, _calls(instance)
        assert panel.state_text().startswith("完成"), panel.state_text()
    finally:
        panel.showNormal()
        panel.deleteLater()
        _pump_deferred()


def test_closing_while_busy_still_notifies_when_the_turn_lands(tmp_path):
    """收起来（忙时 Esc / reject）之后：这一轮照样跑完、照样通知一次。

    2026-11-18 W66-B1：可见面板上点**关闭**现在会先在页内问一句（「停并关闭」= 停 + 关，
    「不关」= 什么都不动），所以"隐藏但回合继续跑"这条手势改由 `reject()` 承载
    （`panel.done()` 忙时分支就是原来的 `_hide_while_busy()`）。本用例测的是**通知**。
    """
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        rid = _send(panel, service)
        panel.reject()
        app.processEvents()
        assert panel.isHidden(), "收起来（Esc / reject）只隐藏"

        service.finished.emit(rid, "答案")
        assert _pump_until(lambda: len(_calls(instance)) == 1, 20.0), _calls(instance)
        _pump_deferred()
        assert len(_calls(instance)) == 1
    finally:
        try:
            panel.deleteLater()
        except RuntimeError:
            pass
        _pump_deferred()


def test_disabled_system_notifications_do_not_notify(tmp_path):
    """用户关了「系统通知」：后台完成也不弹（开关就是开关，不留例外）。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        cfg.set("system_notifications_enabled", False)
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        _finish(panel, service, rid)

        assert _calls(instance) == []
        assert panel.state_text().startswith("完成"), "交付本身不受通知开关影响"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_quiet_mode_suppresses_the_notice(tmp_path):
    """免打扰命中：不弹（判据走 `window_alerts.quiet_suppressed` 那一份，不另造状态）。"""
    from pet import quiet_mode

    panel, service, cfg, instance = _arm(tmp_path)
    try:
        quiet_mode.shared_quiet_state().start(30)
        assert quiet_mode.shared_quiet_state().suppression_active() is True
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        _finish(panel, service, rid)

        assert _calls(instance) == []
        assert panel.state_text().startswith("完成")
    finally:
        quiet_mode.reset_shared_quiet_state()
        panel.deleteLater()
        _pump_deferred()


def test_the_same_turn_never_notifies_twice(tmp_path):
    """同一轮第二次"写盘确认成功"：通知只发一次（占位记录挡住，不靠屏障字典）。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        turn_id = str(panel._journal.turn_id)
        _finish(panel, service, rid)
        assert len(_calls(instance)) == 1

        class _JournalAgain:
            """同一轮第二次确认**成功**的 journal（真实 journal 会因 once 去重返回
            `written=False`，那样测到的是 journal 的幂等，不是这里的占位记录）。"""

            def __init__(self) -> None:
                self.turn_id = turn_id

            def confirm_delivery(self, *args, **kwargs):
                return ("completed", "", True)

            def settle_supplements(self, **kwargs):
                return 0

        # 回填同一条屏障再 poll 一次：真实路径里屏障已被 pop，进不来；这里直接造出
        # "重复的成功回调"这个最坏情形。
        panel._delivery_barriers[turn_id] = {
            "journal": _JournalAgain(), "outcome": "completed", "code": "",
            "reply_message_id": "", "rejected": False, "attempts": 0,
            "session_id": panel.current_session_id(),
        }
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert len(_calls(instance)) == 1, "同一轮不许补第二条通知"
        assert not panel._delivery_barriers
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_notice_is_sent_only_after_the_reply_is_on_disk(tmp_path):
    """发通知那一刻，回复必须**已经**在盘上（位置在写盘确认之后，不是 `_on_finished`）。"""
    seen: dict = {}
    panel, service, cfg, instance = _arm(tmp_path)
    store = asst_session.store(cfg)

    def _probe(title, message, *, on_click=None, **_kwargs):
        store.flush()
        session = store.load(panel.current_session_id(), asst_session.character_id())
        seen["assistant"] = [m.content for m in session.messages if m.role == "assistant"]
        seen["title"] = title

    panel._system_notifier = _probe
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        _finish(panel, service, rid)
        assert seen.get("assistant") == ["答案"], seen
        assert seen.get("title") == notify_mod.TITLE
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_notice_payload_carries_the_four_identifiers(tmp_path, monkeypatch):
    """面板交给 `build_notice` 的就是这四个 id（不新增状态、不猜）。"""
    built: list = []
    real = notify_mod.build_notice

    def _spy(**kwargs):
        notice = real(**kwargs)
        built.append(notice)
        return notice

    monkeypatch.setattr(asst_panel.notify_mod, "build_notice", _spy)
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        turn_id = str(panel._journal.turn_id)
        session_id = panel.current_session_id()
        _finish(panel, service, rid)

        assert len(built) == 1, built
        notice = built[0]
        assert notice.instance_id == str(getattr(cfg, "instance_id", "") or "")
        assert notice.session_id == session_id
        assert notice.turn_id == turn_id
        assert notice.outcome == journal_mod.OUTCOME_COMPLETED
        assert len(_calls(instance)) == 1
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_panel_without_a_notifier_degrades_quietly(tmp_path, caplog):
    """拿不到通知出口：不发、不报错、交付照常确认（不假装发出去过）。"""
    import logging

    caplog.set_level(logging.DEBUG)
    panel, service, cfg = _panel(tmp_path)          # 不传 notifier / reveal_session
    try:
        assert panel._system_notifier is None
        assert panel._reveal_session is None
        assert asst_entry.notifier_for(object()) is None, "没有 shell 就没有出口"
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        _finish(panel, service, rid)
        assert panel.state_text().startswith("完成"), panel.state_text()
        # 降级必须是**设计内的早退**，不是"抛了异常再兜住"：日志里不许有发射失败。
        failures = [r.getMessage() for r in caplog.records
                    if "后台交付通知" in r.getMessage()]
        assert failures == [], failures
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 3. 注入通道与点击回跳


def test_entry_wires_the_existing_notifier_and_a_per_instance_reveal(tmp_path):
    """`entry.open_panel` 的注入：出口是 `AppShell.system_notify`，回跳绑定**这个**实例。"""
    cfg = Config(base=tmp_path)
    shell = _Shell()
    instance = _Instance(cfg, shell)
    asst_entry.open_panel(instance)
    panel = instance.assistant_panel
    assert panel is not None, "注入通道不该拦住面板本身"
    try:
        assert panel._system_notifier == shell.system_notify, (
            "必须复用既有出口（AppShell.system_notify），不新造第二套通知实现")
        assert isinstance(panel._reveal_session, functools.partial)
        assert panel._reveal_session.func is asst_entry.reveal_session
        assert panel._reveal_session.args == (instance,), "回跳目标必须是这个实例"
    finally:
        panel._release()
        _pump_deferred()


def test_entry_degrades_when_the_instance_has_no_shell(tmp_path):
    """没有 shell（独立进程/替身）：照样能开面板，只是不发通知。"""
    cfg = Config(base=tmp_path)
    instance = _Instance(cfg, None)
    asst_entry.open_panel(instance)
    panel = instance.assistant_panel
    assert panel is not None
    try:
        assert panel._system_notifier is None
        assert asst_entry.notifier_for(instance) is None
    finally:
        panel._release()
        _pump_deferred()


def test_clicking_the_notice_reopens_the_panel_and_switches_to_that_session(tmp_path):
    """点通知 → 打开/聚焦该实例面板 + 切回那一轮所在的会话。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        (other,) = _seed_sessions(cfg, [("", "上一轮归档")])
        panel.show()
        panel.hide()
        rid = _send(panel, service, "干活")
        turn_session = panel.current_session_id()
        assert turn_session != other
        _finish(panel, service, rid)
        (call,) = _calls(instance)

        # 先切到另一条会话，再点通知：必须切回那一轮
        panel.show()
        panel.select_session(other)
        assert panel.current_session_id() == other
        panel.hide()
        instance.presented.clear()

        call["on_click"]()
        _pump_deferred()

        live = instance.assistant_panel
        assert live is not None
        assert instance.presented, "点通知要真的把面板带回前台"
        assert live.isVisible(), "点通知之后面板必须可见"
        assert live.current_session_id() == turn_session
    finally:
        try:
            instance.assistant_panel._release()
        except RuntimeError:
            pass
        _pump_deferred()


def test_clicking_while_the_panel_is_busy_does_not_crash_or_claim_a_switch(tmp_path):
    """面板正忙：`select_session` 早退 → 不崩，也**不许**谎称已经切过去了。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        (other,) = _seed_sessions(cfg, [("", "上一轮归档")])
        panel.show()
        panel.select_session(other)
        assert panel.current_session_id() == other
        panel._set_busy(True)              # 这一轮还在跑
        app.processEvents()

        assert asst_entry.reveal_session(instance, "sess-not-switched-to") is False, (
            "忙时不许报「切过去了」")
        assert panel.current_session_id() == other, "忙时不许偷偷换会话"
        assert instance.assistant_panel is panel, "面板本身不许被换掉"
    finally:
        panel._set_busy(False)
        panel.deleteLater()
        _pump_deferred()


def test_clicking_a_notice_for_a_missing_session_does_not_crash(tmp_path):
    """那一轮所在的会话已经不在了：不崩，回跳如实返回 False。"""
    panel, service, cfg, instance = _arm(tmp_path)
    try:
        before = panel.current_session_id()
        assert asst_entry.reveal_session(instance, "sess-does-not-exist") is False
        assert panel.current_session_id() == before
        assert asst_entry.reveal_session(instance, "") is False
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_two_instances_on_one_shell_each_notify_their_own_session(tmp_path):
    """多宠真实配置（共享 `AppShell.system_notify`）：两条通知各回各的会话。"""
    shell = _Shell()
    inst_a = _Instance(Config(base=tmp_path / "a"), shell)
    inst_b = _Instance(Config(base=tmp_path / "b"), shell)
    panel_a, service_a, cfg_a, _a = _arm(tmp_path / "a", instance=inst_a)
    panel_b, service_b, cfg_b, _b = _arm(tmp_path / "b", instance=inst_b)
    try:
        for panel in (panel_a, panel_b):
            panel.show()
            panel.hide()
        rid_a = _send(panel_a, service_a, "A 的活")
        rid_b = _send(panel_b, service_b, "B 的活")
        session_a = panel_a.current_session_id()
        session_b = panel_b.current_session_id()
        assert session_a != session_b
        _finish(panel_a, service_a, rid_a)
        _finish(panel_b, service_b, rid_b)

        calls = shell.notices.calls
        assert len(calls) == 2, calls
        # 各自切到本实例的另一条会话：点谁的通知就回谁的那一轮
        (other_a,) = _seed_sessions(cfg_a, [("", "A 的另一条")])
        (other_b,) = _seed_sessions(cfg_b, [("", "B 的另一条")])
        panel_a.show()
        panel_a.select_session(other_a)
        panel_b.show()
        panel_b.select_session(other_b)
        assert panel_a.current_session_id() == other_a
        assert panel_b.current_session_id() == other_b

        calls[0]["on_click"]()          # A 的那条
        _pump_deferred()
        assert panel_a.current_session_id() == session_a, "A 的通知只回 A 的那一轮"
        assert panel_b.current_session_id() == other_b, "点 A 的通知不许动 B 的面板"

        calls[1]["on_click"]()          # B 的那条
        _pump_deferred()
        assert panel_b.current_session_id() == session_b, "B 的通知只回 B 的那一轮"
        assert panel_a.current_session_id() == session_a
    finally:
        for panel in (panel_a, panel_b):
            try:
                panel._release()
            except RuntimeError:
                pass
        _pump_deferred()


def test_a_click_that_blows_up_does_not_escape(tmp_path, caplog):
    """面板/会话层抛了也不许逃出点击回调（"点通知"不是能崩的入口）。"""
    import logging

    caplog.set_level(logging.DEBUG)
    cfg = Config(base=tmp_path)
    instance = _Instance(cfg, _Shell())

    class _Broken:
        _release_committed = False

        def isMinimized(self):  # noqa: N802 - Qt 命名
            return False

        def show(self):
            return None

        def raise_(self):
            return None

        def current_session_id(self):
            return "sess"

        def select_session(self, session_id):
            raise RuntimeError("面板已释放")

    instance.assistant_panel = _Broken()
    assert asst_entry.reveal_session(instance, "sess") is False
    assert any("点通知切回会话失败" in record.getMessage()
               for record in caplog.records), "失败要留在日志里，不许静默"


@pytest.mark.parametrize("shared_shell", [True, False])
def test_one_instances_notice_never_lands_on_another_instance(tmp_path, shared_shell):
    """多实例：A 的通知只回跳到 A 的面板与会话，B 一个字节都不动。

    `shared_shell=True` 是多宠的真实配置（同一个 `AppShell`，`system_notify` 是
    **同一个方法**）——这时隔离只能来自回跳绑定的是哪个实例；
    `shared_shell=False` 覆盖"两个进程式替身"的配置（各一份出口）。
    """
    shell_a = _Shell()
    shell_b = shell_a if shared_shell else _Shell()
    inst_a = _Instance(Config(base=tmp_path / "a"), shell_a)
    inst_b = _Instance(Config(base=tmp_path / "b"), shell_b)
    panel_a, service_a, cfg_a, _a = _arm(tmp_path / "a", instance=inst_a)
    panel_b, _service_b, cfg_b = _panel(tmp_path / "b")
    inst_b.assistant_panel = panel_b
    try:
        (other_b,) = _seed_sessions(cfg_b, [("", "B 的会话")])
        panel_b.show()
        panel_b.select_session(other_b)
        panel_a.show()
        panel_a.hide()

        rid = _send(panel_a, service_a, "干 A 的活")
        turn_session_a = panel_a.current_session_id()
        _finish(panel_a, service_a, rid)

        calls = shell_a.notices.calls
        assert len(calls) == 1, calls
        if not shared_shell:
            assert shell_b.notices.calls == [], "A 的通知不许出现在 B 的出口上"
        (call,) = calls
        call["on_click"]()
        _pump_deferred()

        assert inst_a.assistant_panel.current_session_id() == turn_session_a
        assert inst_b.assistant_panel is panel_b, "B 的面板不许被换成 A 的"
        assert panel_b.current_session_id() == other_b, "B 的会话不许被 A 的通知动过"
        assert not inst_b.presented, "B 的窗口不该被 A 的通知带出来"
    finally:
        for panel in (panel_a, panel_b):
            try:
                panel._release()
            except RuntimeError:
                pass
        _pump_deferred()


# ================================================================ 6. 任务终态与镜像同源同刻


class _MirrorRecorder:
    """`AgentLinkManager.publish_assistant_state` 的替身（只记状态序列）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def publish_assistant_state(self, state) -> bool:
        self.calls.append(str(state))
        return True


class _MirrorHost:
    """桌宠宿主的最小同形替身：镜像管理器只在 `agent_link_manager` 上（legacy 形状）。"""

    def __init__(self, recorder) -> None:
        self.agent_link_manager = recorder


class _GatedStore:
    """写盘屏障的闸门：只接管屏障读的那两个方法，`pending` 由用例放行。

    真实 `SessionStore` 的写是异步的，"屏障还没确认"这个中间态在用例里只能靠闸门
    稳定造出来（`has_pending_writes` 恒真时面板不会去 flush）。
    """

    def __init__(self, real) -> None:
        self._real = real
        self.pending = True

    def __getattr__(self, name):
        return getattr(self._real, name)

    def has_pending_writes(self) -> bool:
        return self.pending

    def delivery_ticket(self):
        return None   # 同样的理由：闸门用例逼的是 pending/flush 那条老口径

    def flush(self, timeout: float = 10.0) -> bool:
        return True


def _job_of(panel, job):
    """注册表里那一条的最新快照（终态之后 `current_turn_job()` 已经返回 None）。"""
    return panel.job_registry().get(job.session_id, job.job_id, owner=job.owner)


def test_an_unresolved_tool_failure_is_not_settled_as_done(tmp_path):
    """provider 说 completed ≠ 这一轮做成了：工具失败没有后续成功，就不许报完成。

    任务中心与桌宠镜像必须从**同一份折叠事实**上派生（`terminal_report`）——旧实现
    在 `_on_finished` 里无条件 `job done` + `mirror done`，用户看到的是"完成了"，
    而这一轮里有一件事根本没做成。
    """
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        assert job is not None
        journal = panel._journal
        assert journal is not None, "助手会话必须有回合流水（本用例的前提）"
        journal.note_tool_started("inv-1", "write_file")
        journal.note_tool_result("inv-1", "write_file", False, code="tool_failed")

        service.finished.emit(rid, "改完了")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_FAILED, (
            f"工具失败没有洗白，这一轮不许报完成：{settled.status} {settled.error!r}")
        assert "工具" in settled.error or "没做成" in settled.error, settled.error
        assert rec.calls[-1] == STATE_FAILED, (
            f"桌宠最后一帧必须是失败，不是庆祝：{rec.calls!r}")
        assert STATE_DONE not in rec.calls, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_job_waits_for_the_write_barrier_before_it_is_done(tmp_path):
    """写盘还没确认时，任务不许先进终态（终态一旦落地就再也改不成失败）。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        _complete_generation(panel)
        panel.store = _GatedStore(panel.store)
        service.finished.emit(rid, "答案")
        app.processEvents()

        turn_id = next(iter(panel._delivery_barriers))
        assert _job_of(panel, job).status == job_mod.STATUS_RUNNING, (
            "写盘还没确认就报完成 = 谎报成功")
        assert STATE_DONE not in rec.calls, rec.calls

        # 放行：写盘确认（真实等待是 10ms × 1000，这里换成"已经等满"）
        panel.store.pending = False
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert _job_of(panel, job).status == job_mod.STATUS_DONE
        assert rec.calls[-1] == STATE_DONE, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_delivery_that_never_confirms_ends_the_job_as_failed_not_done(tmp_path):
    """回复没确认落盘：任务终态**只能是**失败——注册表终态不可变，晚一步就改不回来了。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        panel.store = _StoreProbe(panel.store, pending=False, flushed=False)
        service.finished.emit(rid, "答案")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_FAILED, (
            f"交付失败却报完成（终态不可变，这个谎再也改不回来）：{settled.status}")
        assert "保存失败" in settled.error, settled.error
        assert rec.calls[-1] == STATE_FAILED, rec.calls
        assert STATE_DONE not in rec.calls, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_turn_without_a_journal_never_leaves_a_running_job(tmp_path):
    """没有回合流水：终态照样要落地（**失败**，不是挂着的运行中，也不是完成）。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        panel._journal = None            # 旧路径：这一轮没有流水
        service.finished.emit(rid, "答案")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        assert _job_of(panel, job).status == job_mod.STATUS_FAILED
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_truncated_answer_is_not_settled_as_done(tmp_path):
    """输出被截断（「最大输出 Token」处断的）：这一轮没写完，不许报完成。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        journal = panel._journal
        journal.note_generation_terminal(
            journal_mod.OUTCOME_COMPLETED, code=journal_mod.REASON_OUTPUT_TRUNCATED)

        service.finished.emit(rid, "写到一半")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_FAILED, settled.error
        assert "截断" in settled.error, settled.error
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_recovered_answer_still_counts_as_done(tmp_path):
    """恢复类事实（换过备选模型才答成）**不是**没做成：它同样是完成，别一律判失败。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        journal = panel._journal
        journal.note_generation_terminal(
            journal_mod.OUTCOME_COMPLETED, code=terminal_reason.REASON_MODEL_FALLBACK)

        service.finished.emit(rid, "备选答的")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        assert _job_of(panel, job).status == job_mod.STATUS_DONE
        assert rec.calls[-1] == STATE_DONE, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 7. 复审新 P1（无流水 / 通知 / 交付判定 / 停止时序）


def test_a_turn_without_a_journal_is_not_settled_as_done(tmp_path):
    """没有回合流水 = **没有证据**：不许报做成，而且照样要等写盘屏障。

    provider 报 completed 只说明生成结束了；没有流水时连"做过什么、有没有工具失败"
    都读不到，这时说"完成"就是替用户猜。写盘屏障也不能省：回复有没有真的落盘是
    同样硬的第二个事实。
    """
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        panel._journal = None                    # 旧路径：这一轮没有流水
        panel.store = _GatedStore(panel.store)   # 写盘还没确认
        service.finished.emit(rid, "答案")
        app.processEvents()

        assert panel._delivery_barriers, "没有流水也要有写盘屏障（回复是否落盘同样要确认）"
        turn_id = next(iter(panel._delivery_barriers))
        assert _job_of(panel, job).status == job_mod.STATUS_RUNNING, (
            "写盘还没确认就落地终态 = 谎报")
        assert rec.calls[-1] != STATE_DONE, rec.calls

        panel.store.pending = False
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_FAILED, (
            f"没有流水也报完成（没有任何证据）：{settled.status}")
        assert "无法确认" in settled.error, settled.error
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_delivery_that_resolves_failed_is_not_settled_as_done(tmp_path):
    """`confirm_delivery` 回来的 `resolved` 也是裁决的一部分（不是只看面板以为的 completed）。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        journal = panel._journal
        journal.confirm_delivery = lambda *a, **k: (
            journal_mod.OUTCOME_FAILED, "journal_generation_not_completed", True)

        service.finished.emit(rid, "答案")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_FAILED, (
            f"交付判定说 failed，任务还报完成：{settled.status} {settled.error!r}")
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_hidden_truncated_turn_never_notifies_done(tmp_path):
    """隐藏窗口 + 输出被截断：通知**不许**说「做完了」（任务与桌宠同一个裁决）。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        job = panel.current_turn_job()
        panel._journal.note_generation_terminal(
            journal_mod.OUTCOME_COMPLETED, code=journal_mod.REASON_OUTPUT_TRUNCATED)

        service.finished.emit(rid, "写到一半")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)
        _pump_until(lambda: len(_calls(instance)) == 1, 5.0)

        calls = _calls(instance)
        assert len(calls) == 1, calls
        assert "做完了" not in calls[0]["message"], calls[0]["message"]
        assert "截断" in calls[0]["message"], calls[0]["message"]
        assert _job_of(panel, job).status == job_mod.STATUS_FAILED
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_hidden_tool_failure_notice_names_the_failure(tmp_path):
    """工具失败同样不许被一句「做完了」盖过去：通知正文说这件事本身。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        panel.show()
        panel.hide()
        rid = _send(panel, service)
        journal = panel._journal
        journal.note_tool_started("inv-1", "write_file")
        journal.note_tool_result("inv-1", "write_file", False, code="tool_failed")

        service.finished.emit(rid, "改完了")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)
        _pump_until(lambda: len(_calls(instance)) == 1, 5.0)

        calls = _calls(instance)
        assert len(calls) == 1, calls
        assert "做完了" not in calls[0]["message"], calls[0]["message"]
        assert "工具失败" in calls[0]["message"], calls[0]["message"]
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_recovered_operation_is_a_success_while_the_audit_count_stays(tmp_path):
    """同一个 operation 明确再成功一次 = 把那条失败洗白：GUI 也应算做成（与 headless 同一判据）。

    累计数**不许**跟着变小（`failed_tools` 仍是 1）：洗白的是"未解决"，不是"发生过"。
    """
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        journal = panel._journal
        operation = "a" * 64
        journal.note_tool_started("inv-1", "fs_read", operation_id=operation)
        journal.note_tool_result("inv-1", "fs_read", False, code="fs_not_found",
                                 operation_id=operation)
        journal.note_tool_started("inv-2", "fs_read", operation_id=operation)
        journal.note_tool_result("inv-2", "fs_read", True, operation_id=operation)
        assert journal.fold().failed_tools == 1, "累计审计数不许被洗掉"
        journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)

        service.finished.emit(rid, "读到了")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_DONE, (
            f"同 operation 已复测通过，这一轮应算做成：{settled.status} {settled.error!r}")
        assert rec.calls[-1] == STATE_DONE, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_gui_and_headless_agree_on_unresolved_tool_failures(tmp_path):
    """同一份折叠事实，GUI 任务终态与 headless 退出码**必须**同一个结论。"""
    from pet import agent_headless

    resolved = journal_mod.TurnFold(
        generation_terminal=journal_mod.OUTCOME_COMPLETED, failed_tools=1, completed_tools=1,
        tool_calls=(
            {"tool": "fs_read", "state": journal_mod.TOOL_RESULT, "ok": False,
             "code": "fs_not_found", "operation_id": "b" * 64},
            {"tool": "fs_read", "state": journal_mod.TOOL_RESULT, "ok": True,
             "code": "", "operation_id": "b" * 64},
        ))
    unresolved = journal_mod.TurnFold(
        generation_terminal=journal_mod.OUTCOME_COMPLETED, failed_tools=1, completed_tools=1,
        tool_calls=(
            {"tool": "fs_read", "state": journal_mod.TOOL_RESULT, "ok": False,
             "code": "fs_not_found", "operation_id": "b" * 64},
            {"tool": "fs_write", "state": journal_mod.TOOL_RESULT, "ok": True,
             "code": "", "operation_id": "c" * 64},
        ))

    for folded, expect_job, expect_headless in (
            (resolved, "done", "completed"),
            (unresolved, "failed", "failed")):
        rec = _MirrorRecorder()
        panel, service, _cfg, _instance = _arm(tmp_path / expect_job, pet_window=_MirrorHost(rec))
        try:
            rid = _send(panel, service)
            job = panel.current_turn_job()
            panel._journal.fold = lambda folded=folded: folded
            service.finished.emit(rid, "答案")
            assert _pump_until(lambda: not panel._delivery_barriers, 20.0)
            assert _job_of(panel, job).status == getattr(job_mod, f"STATUS_{expect_job.upper()}")
        finally:
            panel.deleteLater()
            _pump_deferred()
        status, _code = agent_headless._turn_status(
            folded, had_text=True, failed=False, cancelled=False)
        assert status == expect_headless, (folded, status)


def test_a_late_completion_after_a_stop_is_done_on_both_surfaces(tmp_path):
    """按下停止之后才到的 completed：任务与桌宠按**同一份**裁决收口。

    旧实现按下停止就把任务写成不可变的「已取消」，随后 `_on_finished` 照旧让桌宠庆祝
    ——同一轮在两个面上一个说"取消了"、一个说"做完了"。
    """
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        panel.stop_message()
        app.processEvents()
        stopping = _job_of(panel, job)
        assert stopping.status == job_mod.STATUS_RUNNING, stopping.status
        assert "正在停止" in stopping.note, stopping.note
        assert STATE_DONE not in rec.calls, rec.calls

        _complete_generation(panel)
        service.finished.emit(rid, "其实答完了")
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)
        assert _job_of(panel, job).status == job_mod.STATUS_DONE
        assert rec.calls[-1] == STATE_DONE, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


@pytest.mark.parametrize("gated", [False, True])
def test_a_failed_delivery_verdict_also_fixes_the_state_line(tmp_path, gated):
    """交付判定回来判失败：状态行不许还挂着"完成"（同步屏障与异步屏障都一样）。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        journal = panel._journal
        journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
        journal.confirm_delivery = lambda *a, **k: (
            journal_mod.OUTCOME_FAILED, "journal_generation_not_completed", True)
        if gated:
            panel.store = _GatedStore(panel.store)

        service.finished.emit(rid, "答案")
        app.processEvents()
        if gated:
            turn_id = next(iter(panel._delivery_barriers))
            panel.store.pending = False
            panel._delivery_barriers[turn_id]["attempts"] = 1000
            panel._poll_delivery_barrier(turn_id)
        assert _pump_until(lambda: not panel._delivery_barriers, 20.0)

        assert _job_of(panel, job).status == job_mod.STATUS_FAILED
        assert not panel.state_text().startswith("完成"), panel.state_text()
        assert "不能算做成" in panel.state_text(), panel.state_text()
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_an_async_verdict_rewrites_the_master_sentence_and_keeps_the_facts(
        tmp_path, monkeypatch):
    """异步屏障回来判失败：以「完成」开头的那句要换掉，**后面的事实一条都不许丢**。

    "完成 · N 条补充未生效 · 后续回合没启动" 这种行不是一句裸的完成：只换主结论，
    附加事实原样留着（Astra 末次 P2）。
    """
    from pet.assistant import turn as turn_mod

    real_prepare = turn_mod.prepare_turn
    calls = {"n": 0}

    def flaky_prepare(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:                 # 第二次 = 迟到补充的后续回合（装配失败）
            raise RuntimeError("装配炸了")
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(turn_mod, "prepare_turn", flaky_prepare)
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        panel.set_input_text("迟到的补充")
        panel.send_message(steer=True)      # 忙时插话 = 补充（回答之后才发）
        app.processEvents()
        journal = panel._journal
        journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
        journal.confirm_delivery = lambda *a, **k: (
            journal_mod.OUTCOME_COMPLETED, journal_mod.REASON_OUTPUT_TRUNCATED, True)
        panel.store = _GatedStore(panel.store)      # 屏障异步
        service.finished.emit(rid, "答案")
        app.processEvents()

        before = panel.state_text()
        # 写盘还没回来：主结论是"回复已生成 · 正在保存"（不是"完成"）
        assert before.startswith(terminal_report.SAVING_STATE), before
        assert "未生效" in before and "后续回合没启动" in before, before

        turn_id = next(iter(panel._delivery_barriers))
        panel.store.pending = False
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        after = panel.state_text()
        assert not after.startswith("完成"), after
        assert after.startswith("输出被截断"), after
        assert after.endswith(before[len(terminal_report.SAVING_STATE):]), (
            f"附加事实被吞掉了：{after!r} vs {before!r}")
        assert panel.state_label.property("state") == "failed", after
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 8. 补充的账本与副本（复审 P1）


def _offer_supplement(panel, service, text="迟到的补充"):
    """忙时**显式插话** = 补充；返回它在队列/账本里的 message id。

    W9-UX §4 起，忙时按 Enter 的默认动作是排队；插话搬到 `Ctrl+Enter`
    （`send_message(steer=True)`）。本文件的断言讲的是补充的账本与副本，走插话那条路。
    """
    panel.set_input_text(text)
    panel.send_message(steer=True)
    app.processEvents()
    return service.sent[-1][1].steering.pending_ids[0]


def _reject_supplement_writes(panel, text="迟到的补充"):
    """让**这条补充**那条落盘被存储层拒绝（别的消息照常写）。"""
    original = panel.store.append_messages_with_status

    def reject(session, messages, **options):
        if any(text in str(getattr(message, "content", "") or "") for message in messages):
            return session, [], False
        return original(session, messages, **options)

    panel.store.append_messages_with_status = reject


def test_a_rejected_sent_supplement_keeps_its_ledger_and_copy(tmp_path):
    """「已随本轮请求发出」那条补充被 writer 拒写：账本与待取副本都不许当成已处理。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        message_id = _offer_supplement(panel, service)
        journal = panel._journal
        assert [item["message_id"] for item in journal.supplements.items()] == [message_id]

        _reject_supplement_writes(panel)
        service.activity.emit(rid, "steering", message_id)   # provider 提交成功
        app.processEvents()

        assert panel._steering_pending.get(message_id) is not None, (
            "被拒的那条被当成已处理（账本被 pop）")
        assert [item["message_id"] for item in journal.supplements.items()] == [message_id], (
            "消息还没落盘，待取副本（正文/附件）就被删了")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_supplement_copy_is_removed_only_after_the_write_barrier(tmp_path):
    """待取副本统一延后到**这一轮写盘屏障成功**才删；屏障没过，副本还在。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        message_id = _offer_supplement(panel, service)
        journal = panel._journal
        _complete_generation(panel)
        panel.store = _GatedStore(panel.store)        # 屏障异步
        service.finished.emit(rid, "答案")
        app.processEvents()

        assert [item["message_id"] for item in journal.supplements.items()] == [message_id], (
            "写盘还没确认就删了待取副本")

        turn_id = next(iter(panel._delivery_barriers))
        panel.store.pending = False
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert journal.supplements.items() == (), "交付确认之后才轮到 settle_turn"
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 9. 交付票据（复审 P1）


def test_a_failure_consumed_by_another_flush_still_fails_its_own_turn(tmp_path, monkeypatch):
    """别的消费方（别的回合/别的 flush）把失败吃掉之后，这一轮的屏障仍要判失败。"""
    from pet.chat import session_store as store_mod

    def write(path, payload):
        if "答案".encode() in payload:
            raise OSError("磁盘写失败（用例注入）")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    monkeypatch.setattr(
        store_mod, "_registry",
        store_mod._WriterRegistry(
            lambda root: store_mod._AsyncWriter(root, write=write)))
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        job = panel.current_turn_job()
        _complete_generation(panel)
        service.finished.emit(rid, "答案")
        assert panel._delivery_barriers, "写还没落定：屏障应在等"

        # 另一个消费方先把失败吃掉（旧的全局计数语义下，失败从此消失）
        assert panel.store.flush(timeout=10.0) is False, "写失败必须如实上报"

        turn_id = next(iter(panel._delivery_barriers))
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        settled = _job_of(panel, job)
        assert settled.status == job_mod.STATUS_FAILED, (
            f"写失败被别的 flush 洗白了：{settled.status}")
        assert rec.calls[-1] == STATE_FAILED, rec.calls
    finally:
        panel.deleteLater()
        _pump_deferred()


# ================================================================ 10. 交付还没回来时不许说完成


def test_a_pending_write_never_says_done(tmp_path):
    """`delivered=None`（写盘还没确认）：状态行只说"回复已生成 · 正在保存"。"""
    rec = _MirrorRecorder()
    panel, service, _cfg, _instance = _arm(tmp_path, pet_window=_MirrorHost(rec))
    try:
        rid = _send(panel, service)
        _complete_generation(panel)
        panel.store = _GatedStore(panel.store)
        service.finished.emit(rid, "答案")
        app.processEvents()

        assert not panel.state_text().startswith("完成"), panel.state_text()
        assert "正在保存" in panel.state_text(), panel.state_text()

        turn_id = next(iter(panel._delivery_barriers))
        panel.store.pending = False
        panel._delivery_barriers[turn_id]["attempts"] = 1000
        panel._poll_delivery_barrier(turn_id)
        _pump_deferred()

        assert panel.state_text().startswith("完成"), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()
