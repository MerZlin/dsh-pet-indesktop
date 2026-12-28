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
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import terminal_report  # noqa: E402
from pet.chat import terminal_reason as terminal_reason  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred, _seed_sessions, _send  # noqa: E402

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


# ================================================================ 7. 复审新 P1（无流水 / 通知 / 交付判定 / 停止时序）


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


# ================================================================ 9. 交付票据（复审 P1）


# ================================================================ 10. 交付还没回来时不许说完成
