# -*- coding: utf-8 -*-
"""ActivityDock visual structure: flat running ledger, real counts and bounded evidence.

标题在上、列表在标题下；每行只有统一状态图形 + 正文；真实数量/运行数不写成长句；
命令在屏上只出现一次。正文消息流与活动账簿都不套企业后台卡片。

这份文件钉的是**能机器判**的那几条，不评价好看不好看：

1. 活动账簿用分隔线；composer 与决策面保留各自圆角；展开明细使用次级软底；
2. 卡与 composer 同轴同宽、卡在输入框上方；
3. 标题在上、计数真实；行内**没有**文字状态列（`✓ 完成 ·` 那种）；
4. 子任务标题不枚举名字、行内不重复「子任务(...)」、动作只有一个词「停止」；
5. 后台服务的命令在屏上只出现一次；
6. 展开的明细是**次级软底**表面（`ActivitySection`），日志仍有界；
7. 屏上不出现任何自绘替代掉的字符（`▸▾✓✕●○⌄⌃`）——它们在 offscreen 字体里是豆腐块；
8. 860×580 窄窗不裁切、不撑破窗口。
"""

from __future__ import annotations

import os
import re
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QLabel,
    QPlainTextEdit,
    QWidget,
)

from pet.assistant import theme  # noqa: E402
from pet.assistant.activity_dock import (  # noqa: E402
    ActivityHeader,
    ActivitySection,
    StatusGlyph,
)
from pet.harness_client import SessionIdentity  # noqa: E402
from tests.test_assistant_background_view import _FakeClient, _service_wire  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_until  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 自绘图形取代掉的那些字符：屏上出现任何一个，就说明"用字符画图标"又回来了。
PAINTED_AWAY = "▸▾✓✕●○◐⌃⌄→"
THREE = (
    {"text": "读一遍项目笔记里的三条待办", "status": "done"},
    {"text": "补齐验收清单", "status": "in_progress"},
    {"text": "约一次复盘", "status": "pending"},
)


def _identity():
    return SessionIdentity(profile_id="profile:p", backend_id="backend:b",
                           session_id="session:s", branch_id="branch:main")


def _lane(panel, client=None):
    from pet.assistant import harness_lane as lane_mod

    lane = lane_mod.HarnessLane(panel)
    identity = _identity()
    lane.assistant = (lambda: None) if client is None else (
        lambda: SimpleNamespace(client=lambda: client, identity=lambda _s: identity))
    return lane


def _subtask_rows(lane, panel, count=2):
    """用真实 lane 的 `_sync_task_tree` 把 child 挂进坞（与产品同一条路径）。"""
    turn_id = "turn:visual"
    lane.turn = SimpleNamespace(identity=_identity(), turn_id=turn_id)
    tools = [
        dict(tool_name="task.spawn", outcome="succeeded", turn_id=turn_id,
             operation_id=f"op-spawn-{index}",
             target=("整理三条待办", "检查待办截止时间")[(index - 1) % 2],
             summary=f"child task:7-000{index} is spawned (3 request(s) reserved, "
                     "600000 ms wall clock, 300000 ms tool time)")
        for index in range(1, count + 1)
    ]
    lane._sync_task_tree(SimpleNamespace(tools=tools, turn_id=turn_id))
    lane.turn = None
    return lane._task_tree


def _background_rows(panel):
    lane = _lane(panel, _FakeClient(services=[_service_wire()]))
    lane.refresh_background_services()
    assert _pump_until(lambda: lane._background_panel is not None, 5), "没有后台服务一栏"
    return lane, lane._background_panel


def _visible_text(root):
    """(控件, 文字) 列表：只取**可见**的 QLabel / QPlainTextEdit，空串一并滤掉。"""
    found = []
    for widget in root.findChildren(QWidget):
        if not widget.isVisible():
            continue
        if isinstance(widget, QLabel):
            text = widget.text()
        elif isinstance(widget, QPlainTextEdit):
            text = widget.toPlainText()
        else:
            continue
        if text:
            found.append((widget, text))
    return found


def _sheet_blocks():
    """渲染后的样式表 → {选择器: {属性: 值}}（与 `test_assistant_visual_tokens` 同一口径）。"""
    from tests.test_assistant_visual_tokens import _blocks, _rendered_sheet

    table: dict[str, dict[str, str]] = {}
    for selector, decls in _blocks(_rendered_sheet()):
        table.setdefault(selector, {}).update(decls)
    return table


# ------------------------------------------------------- 1. 表面与圆角令牌
def test_activity_is_a_flat_ledger_while_composer_and_decisions_keep_their_shapes():
    assert theme.RADIUS_ACTIVITY == 14
    assert theme.RADIUS_COMPOSER == 18
    assert theme.RADIUS_SECTION == 8
    for name in ("RADIUS_ACTIVITY", "RADIUS_COMPOSER", "RADIUS_SECTION"):
        assert theme.TOKENS[name] == str(getattr(theme, name)), f"{name} 没进 TOKENS"
    blocks = _sheet_blocks()
    dock = blocks["QFrame#assistant-activity-dock"]
    assert dock["border-radius"] == "0px", dock
    assert dock["background"] == "transparent", dock
    assert dock["border-top"] == f"1px solid {theme.LINE_STRONG}", dock
    assert dock["border-bottom"] == f"1px solid {theme.LINE_STRONG}", dock
    composer = blocks["QFrame#assistant-composer"]
    assert composer["border-radius"] == "18px", composer
    approval = blocks["QFrame#assistant-approval-card"]
    assert approval["border-radius"] == "14px", approval
    section = blocks["QFrame#assistant-activity-section"]
    assert section["border-radius"] == "8px" and section["background"].upper() == theme.SINK.upper()
