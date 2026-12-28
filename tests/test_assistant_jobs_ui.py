# -*- coding: utf-8 -*-
"""D3 接线：任务中心（`pet/assistant/jobs.py`）真正接到用户入口。

内核上一批已经交付（注册表 / 属主隔离 / 终态不可变 / 侧车持久化），但它对界面**零引用**
——用户看不到"这一轮在跑什么"，也没有一个能停的入口。本文件盯的是**接线**：

1. **真登记**：助手回合在 `JobRegistry` 里注册、推进、结算；注册发生在**真正派发之前**，
   终态只结算一次；
2. **看得见**：「任务记录」页的活动任务区块给出状态、开始时间、进度、停止入口；
   没有活动任务时整块**完全隐藏**（不是空占位）；
3. **停得住**：区块里的停止走**既有** `stop_message`（不绕过执行器、不开第二套取消）；
4. **关窗可回看**：关窗继续跑的回合重开之后读得回来；载入的孤儿 running 显示成
   「已中断 / 已取消」，绝不永远转圈；
5. **属主隔离**：只显示、只允许取消当前会话当前属主的任务；
6. **不重复通知**：B4 的后台交付通知仍然是这一轮唯一的一条（jobs 侧不许补第二条）；
7. **不加线程、不加轮询**：活动区是事件驱动的（`on_change` + 面板自有信号），没有
   常驻 QTimer，也没有第二个 worker。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import jobs as job_mod  # noqa: E402
from pet.assistant import jobs_ui  # noqa: E402
from pet.assistant import notify as notify_mod  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import task_log as task_log_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _FakeService,
    _pump_deferred,
    _pump_until,
    _seed_sessions,
)

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 夹具
class _HookService(_FakeService):
    """`send()` 时钩一次（"派发这一刻，注册表里已经有没有这一条"只能在这里读）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.on_send = None

    def send(self, messages, config, request_id=None):
        if callable(self.on_send):
            self.on_send()
        return super().send(messages, config, request_id)


def _start_turn(panel, service, text="把这 20 个文件里的日期都改一下"):
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    # 真实 provider 在生成线程的 finally 里写下生成终态；假 service 不会。
    # 交付判定（`journal.derive_delivery`）要读这一笔，没有它的一轮不能算做成。
    if panel._journal is not None:
        panel._journal.note_generation_terminal(journal_mod.OUTCOME_COMPLETED)
    app.processEvents()
    return rid


def _rows(strip) -> list[str]:
    return [row["text"] for row in strip.rows()]


def _settle_barrier(panel, budget: float = 20.0) -> None:
    """等交付屏障结算：任务终态在**写盘确认之后**才落地（`_busy` 比它早一步）。"""
    assert _pump_until(lambda: not panel._delivery_barriers, budget), (
        f"写盘屏障没有走完：{panel.state_text()}")


# ---------------------------------------------------------------- 2. 看得见
def _open_task_log(panel):
    panel.open_task_log()
    app.processEvents()
    drawer = panel.task_log_drawer
    assert drawer is not None
    return drawer, drawer.job_strip


def test_the_armed_stop_confirm_does_not_follow_the_row_to_another_job():
    """行被另一条任务复用时确认态必须清掉——否则「确认停止」停的是别人。"""
    from types import SimpleNamespace

    stopped: list[str] = []
    strip = jobs_ui.JobsStrip(stop=lambda job_id: stopped.append(job_id) or True)
    try:
        def job(job_id, note=""):
            return SimpleNamespace(job_id=job_id, title=f"任务 {job_id}",
                                   status=job_mod.STATUS_RUNNING, started_at=0.0, note=note)

        strip.apply((job("a"),))
        button = strip._rows[0].stop_button
        button.click()
        assert button.text() == f"确认{jobs_ui.STOP_TEXT}"

        strip.apply((job("b"),))
        assert strip._rows[0].job_id() == "b"
        assert button.text() == jobs_ui.STOP_TEXT, "换了任务，确认态不许跟着走"
        button.click()
        assert stopped == [], "B 的第一下只进确认态"
        button.click()
        assert stopped == ["b"]
    finally:
        strip.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 6. 静态钉子
def test_the_jobs_view_adds_no_thread_no_timer_and_no_preference_key():
    import ast

    path = Path(__file__).resolve().parents[1] / "pet" / "assistant" / "jobs_ui.py"
    text = path.read_text(encoding="utf-8")
    assert "QTimer" not in text, "活动区是事件驱动的，不许有常驻轮询"
    assert "threading.Thread" not in text, "任务中心不许自带 worker"
    assert "config.set(" not in text, "不许新增偏好键"
    tree = ast.parse(text)
    assert tree is not None



def test_the_strip_uses_only_pinned_visual_tokens():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    qss = (root / "pet" / "assistant" / "assistant_styles.qss").read_text(encoding="utf-8")
    module = (root / "pet" / "assistant" / "jobs_ui.py").read_text(encoding="utf-8")
    for name in jobs_ui.QSS_OBJECTS:
        assert f"#{name}" in qss, f"QSS 里缺 `#{name}`"
    import re

    assert not re.search(r"#[0-9A-Fa-f]{6}\b", module), "Python 侧不许新造色值"
