# -*- coding: utf-8 -*-
"""助手面板（`AssistantPanel`）真实 QPA 截图探针：三档尺寸 × 15 个界面状态存 PNG。

**已过时（stale，2026-11-21）：勿用，新脚本见 `scripts/render_assistant_ui.py`。**
设置页重构 B3–B7 之后本文件的设置部分对不上现状：① `_settings_scroll` 找到的仍是外层
整页那一条 `assistant-page-scroll`，它今天**不再滚动**，于是"滚到底再抓"会静默拍成首屏；
② `state_settings_advanced` 调的 `drawer.advanced_open()` / `set_advanced_open(True)` 已经
被删除（高级层那个折叠层整条撤掉，B3），跑到那里直接 AttributeError。
`scripts/render_assistant_ui.py` 用的是现在这一套（四页各有自己的页内滚动区、设置页一屏
一页），那 21 张才是当前的视觉基线。

用途：给 4.5.0 收口做视觉基线。只产图片与 `meta.json`，不改任何产品代码，不联网、
不跑真实模型（服务面用 `tests/test_assistant_panel._FakeService`，与测试同一套信号）。

为什么要显式设置 `QT_QPA_PLATFORM=windows`：`tests/test_assistant_panel.py` 顶部有
`os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")`。offscreen 平台拿不到系统中文字
体，截图会全是方块，**不能作为视觉证据**。所以本文件在前 30 行内、import 那个测试模块
**之前**就把平台钉成 windows（真实 QPA：真字体、真 DPI、真绘制），再用
`WA_DontShowOnScreen` 不让窗口真的落到桌面上。

为什么同一处还要把 `DSH_PET_ASSISTANT_ENGINE` 钉成 `off`：探针在 pytest 之外运行，拿不到
`tests/conftest.py` 那条 autouse 覆盖，而产品默认引擎是 Harness；引擎开着时
`send_message()` 走 `harness_lane`、`_FakeService.sent` 永远为空。**必须在这里钉**（构造
面板之前），因为面板构造期就把 lane 缓存了，建完再改配置换不回来。

为什么不全都 `WA_DontShowOnScreen`：焦点类状态（`MAPPED_STATES`）必须真映射窗口——未映射
的窗口没有焦点，两张焦点图会是同一份像素。它们会短暂地在桌面上闪一下。

每张图存盘前先过 `EXPECT`（这张图必须证明什么），跑完还有装置自检三道（`service.sent`
非空、所有 `EXPECT` verified、同一档 PNG 两两 md5 不同，判据见 `self_check`）。

用法：

    QT_QPA_PLATFORM=windows python tools/assistant_ui_shot.py [输出目录] [宽x高 ...]

默认输出目录是 `D:/dsh-pet-wt-main/.scratch/assistant-45-completion/r0-shots-2026-10-29`，
默认三档尺寸 860x580、940x680、1200x800（第一档正是 `theme.WINDOW_MINIMUM`）。
文件名 `ai-<状态>-<宽>x<高>.png`；同目录产出 `meta.json`（环境、字体、每张图的实测尺寸
与内容列宽度、`verified` 与其依据、md5，以及自检结论）。任何一张图没存下来，或任一状态
证明不了它声称的状态，或自检三条里任一不成立 → 退出码 1（不静默降级，也不许一张失败
画面顶着"完成"的文件名混进评审目录）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# 必须在 import 测试模块之前钉死平台：见模块 docstring。
os.environ["QT_QPA_PLATFORM"] = "windows"
# 同理必须在**构造面板之前**钉死引擎：探针不是 pytest，拿不到
# `tests/conftest.py::_legacy_assistant_engine` 那条 autouse 覆盖，而产品默认引擎是
# Harness（`harness_session.ENGINE_DEFAULT`）。引擎开着时 `send_message()` 走
# `harness_lane`、`_FakeService.sent` 永远为空，8 个发送态全部塌掉。晚设无效：
# `panel.refresh_sessions()` 在构造期就 `lane_for(self)` 把 lane 缓存进 `_harness_lane`，
# 建完面板再 `cfg.set()` 只会让 `engine_mode` 读到 off 而发送照旧不落假服务。
os.environ["DSH_PET_ASSISTANT_ENGINE"] = "off"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase, QFontInfo, QFontMetrics, QGuiApplication  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import PySide6  # noqa: E402

from pet.assistant import theme as asst_theme  # noqa: E402
from tests.test_assistant_panel import (  # noqa: E402
    _panel,
    _pump_deferred,
    _pump_until,
    app,
)

DEFAULT_OUT = Path(
    "D:/dsh-pet-wt-main/.scratch/assistant-45-completion/r0-shots-2026-10-29")
DEFAULT_SIZES = ((860, 580), (940, 680), (1200, 800))

STATES = (
    "empty", "new-chat-click", "new-chat-focus", "single", "running", "long",
    "fail-nosteps", "fail-steps", "stop", "history", "settings",
    "settings-advanced", "tasklog", "attach", "confirm",
)

USER_TEXT = "帮我把 voices.py 里的默认音色换掉，顺便说明为什么原先那个不合适。"
SHORT_REPLY = (
    "先看了下现状：默认音色写死在三个地方（托盘菜单、设置页、合成入口），"
    "改一处会漏两处。\n\n"
    "建议收敛到 `settings_voice.py` 一处真源，另外两处只读归一结果。"
)
LONG_REPLY = (
    "先看了下现状：默认音色写死在三个地方，改一处会漏两处。\n\n"
    "处理顺序：\n\n"
    "1. 把默认值收敛到 `settings_voice.py` 一处真源；\n"
    "2. 兼容旧配置——读盘时缺键才落默认，不回写覆盖用户选择；\n"
    "3. 通道侧只读归一结果。\n\n"
    "```python\n"
    "DEFAULT_VOICE = \"zh-CN-XiaoxiaoNeural\"\n\n"
    "def resolve_voice(config):\n"
    "    return config.get(\"voice\", DEFAULT_VOICE)\n"
    "```\n\n"
    "这是一段较长的中文正文，用来检查行宽是否落在 65–75 字之间、行高是否让长段"
    "落行时仍然好读。多余的空行和过长的行都会让读者丢行，所以这里刻意写长一点，"
    "一直写到换行为止，看看实际渲染出来的宽度与行距。段落里再夹一处行内代码 "
    "`pytest -q tests/test_voice.py`，确认等宽片段不会把行高顶开。\n\n"
    "最后一件事：改完记得跑一遍 `pytest -q tests/test_voice.py`，"
    "再手动试一次托盘菜单里的试听。"
)
FAIL_REASON = "provider 返回 429：当前额度不足（account=primary，reset 11 分钟后）"
STEP_LINES = (
    "📁 正在查看目录：下载",
    "✍️ 写完 归档清单.md",
    "📦 移动完 截图 → 图片/截图",
)
STREAM_CHUNKS = (
    "先看了下现状：",
    "默认音色写死在三个地方，",
    "改一处会漏两处。\n\n",
    "我把默认值收敛到一处真源，",
    "另外两处只读归一结果——",
)
HISTORY_TURNS = (
    ("把下载文件夹按类型归档", "归档完了：截图 42 张、文档 18 份，清单写在 归档清单.md。"),
    ("读一下这份体检报告，提炼要点", "三项指标偏离参考区间，建议两周后复查血脂与肝功。"),
    ("定个明天九点的提醒", "已记下：明天 09:00 提醒你去体检。"),
    ("把 voices.py 的默认音色换掉", "默认值已收敛到 settings_voice.py 一处真源。"),
    ("整理这周的截图到图片/截图", "移动完 36 张，日期改名完成。"),
)
AUDIT_STEPS = (
    ("fs_read", "", True, "下载/截图"),
    ("exec_shell", "", True, "python -m pytest -q tests/test_voice.py"),
    ("exec_shell", "exec_denied_by_user", False, "rm -rf 图片/截图"),
    ("fs_write", "", True, "图片/截图/2026-10-29-01.png"),
    ("fs_read", "", True, "下载/体检报告.pdf"),
    ("exec_shell", "exec_nonzero", False, "pytest -q tests/test_voice.py"),
    ("fs_write", "", True, "下载/归档清单.md"),
    ("fs_read", "", True, "voices.py"),
)
#: 任务记录页要的回合：标题由**真实会话里的用户消息**反查（见 `_Sessions.user_text`），
#: 所以这里先建真会话再写审计行，否则整页只会显示「无标题任务」。
TASKLOG_TURNS = (
    "把下载文件夹按类型归档",
    "跑一遍语音测试看看红没红",
    "读一下体检报告，提炼要点",
    "整理这周的截图到图片/截图",
)
ATTACH_FILES = (
    ("voices.py", "DEFAULT_VOICE = 'zh-CN-XiaoxiaoNeural'\n"),
    ("归档清单.md", "# 归档清单\n\n- 截图 → 图片/截图\n- 文档 → 文档/归档\n"),
    ("体检报告要点.txt", "血脂偏高。\n建议两周后复查。\n"),
)


# ---------------------------------------------------------------- 基础设施
def settle(times: int = 5, ms: int = 120) -> None:
    """跑够事件循环：气泡高度要等布局与 content-height 定时器都跑完再抓图。"""
    for _ in range(times):
        QTest.qWait(ms)
        app.processEvents()


#: 只有这两张图要证明"焦点在哪"。`WA_DontShowOnScreen` 会让 `QApplication.focusWidget()`
#: 恒为 None（窗口没上桌面就没有焦点），那时两张图字节相同、都不带焦点描边，同一份像素
#: 同时充当"焦点回输入框"与"焦点在按钮上"的证据——所以它们必须映射到桌面（真窗口会闪
#: 一下），否则就不该拍。
MAPPED_STATES = ("new-chat-click", "new-chat-focus")


def new_panel(base: Path, width: int, height: int, *, mapped: bool = False):
    """建一个真实渲染的面板；`mapped=True` 时真的上桌面（焦点才存在）。"""
    panel, service, cfg = _panel(base)
    if not mapped:
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    panel.resize(width, height)
    panel.show()
    if mapped:
        panel.activateWindow()
        panel.raise_()
        QTest.qWaitForWindowExposed(panel, 3000)
    panel.resize(width, height)  # show 之后按最小尺寸夹一次，保证三档都是它自己
    app.processEvents()
    settle(3, 100)
    # 细头的事实类状态（工作区那一格、能力事实、免确认徽标）是**首帧之后**由
    # `_on_heavy_ready` 补的（启动第二刀，见 `panel.__init__`）。截图要的是稳态观感，
    # 不能因为这一档刚好抓在预热完成之前就少一格——这里显式补一次，三档同条件。
    panel.refresh_status()
    settle(2, 100)
    return panel, service, cfg


def send_turn(panel, service, text: str) -> str:
    """走产品自己的发送路径：输入 → `send_message()` → 假 service 发 `started`。"""
    panel.set_input_text(text)
    panel.send_message()
    if not service.sent:
        from pet.assistant import harness_session as _hs

        raise RuntimeError(
            "这一句没有落到假服务上（这张图会是一屏别的东西）："
            f"engine={_hs.engine_mode(panel.config)!r} "
            f"lane={bool(getattr(panel, '_harness_lane', None))} "
            f"state={panel.state_text()!r} busy={panel._busy!r} "
            f"preparing={panel.preparing_attachments()!r}")
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    return rid


def column_facts(panel) -> dict:
    """内容列宽度的实测：视口 / 内容轴 / 每格气泡的实宽。"""
    facts: dict = {
        "panel_width_px": panel.width(),
        "panel_height_px": panel.height(),
        "device_pixel_ratio": panel.devicePixelRatioF(),
        "main_frame_width_px": panel.main_frame.width(),
        "page_stack_width_px": panel.page_stack.width(),
        "empty_state_showing": panel.empty_state_visible(),
        "current_page": panel.current_page(),
    }
    margins = panel.conversation_layout.contentsMargins()
    viewport = panel.conversation.viewport().width()
    facts["conversation_viewport_px"] = viewport
    facts["axis_margins_px"] = [margins.left(), margins.right()]
    # 与 `panel._sync_bubble_widths()` 同一个算术：视口扣掉内容轴与 8px 余量。
    conversation_column = max(0, viewport - margins.left() - margins.right() - 8)
    facts["conversation_column_px"] = conversation_column
    facts["empty_page_viewport_px"] = panel.empty_page.viewport().width()
    facts["empty_state_width_px"] = panel.empty_state.width()
    if panel.empty_state_visible():
        # 空态在另一个栈页里（消息区的视口那时没排版，宽度是个无意义的残值）。
        facts["content_column_px"] = panel.empty_page.viewport().width()
        facts["content_column_source"] = "assistant-empty-scroll 视口宽"
    else:
        facts["content_column_px"] = conversation_column
        facts["content_column_source"] = "消息视口 − 左右内容轴 − 8px"
    facts["bubbles"] = [
        {
            "role": bubble.role,
            "row_width_px": bubble.width(),
            "surface_width_px": bubble.surface.width(),
            "surface_height_px": bubble.surface.height(),
        }
        for bubble in panel._bubbles
    ]
    page = panel.page_stack.currentWidget()
    facts["page_width_px"] = page.width()
    facts["page_height_px"] = page.height()
    attachments = getattr(panel, "attachments", None)
    if attachments is not None:
        facts["attachment_count"] = len(panel.attachment_paths)
    return facts


def write_audit_rows(cfg, turns) -> str:
    """把任务记录的**审计行夹具**写进本次的临时 config 目录。

    与 `tests/test_assistant_task_log_duration.py::_write_audit` 同一形状、同一落点
    （`<config.dir>/chat-agent-audit.jsonl`），字段口径照 `read_audit_tail` 的读侧要求。
    写的行是夹具，但读侧是产品真代码：`TaskLogDrawer.refresh()` →
    `agent_timeline.load_day()`；`turn` 用**真实会话里那条用户消息的 id**，所以每行的
    标题是那条提问的原文（`_Sessions.user_text` 反查），不是"无标题任务"。
    """
    from datetime import datetime, timedelta

    now = datetime.now().astimezone()
    path = Path(str(cfg.dir)) / "chat-agent-audit.jsonl"
    # `Config(base=...)` 只在真正写盘时才建 `<base>/dsh-pet-standalone`，夹具先自己建。
    path.parent.mkdir(parents=True, exist_ok=True)
    total = max(1, len(turns) * 2)
    written = 0
    with path.open("a", encoding="utf-8") as handle:
        for index, (session_id, message_id) in enumerate(turns):
            for step in AUDIT_STEPS[index * 2:index * 2 + 2]:
                tool, code, ok, args = step
                record = {
                    "ts": (now - timedelta(minutes=(total - written) * 3)).isoformat(
                        timespec="seconds"),
                    "character": "assistant",
                    "turn": str(message_id),
                    "session": str(session_id),
                    "tool": tool,
                    "args": {"路径": args},
                    "ok": ok,
                    "code": code,
                    "result_chars": 120 + written * 7,
                    "duration_ms": 12.5 + written,
                }
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
    return str(path)


def make_attachments() -> tuple[str, list[str]]:
    directory = tempfile.mkdtemp(prefix="assistant-shot-att-")
    paths = []
    for name, body in ATTACH_FILES:
        path = Path(directory) / name
        path.write_text(body, encoding="utf-8")
        paths.append(str(path))
    return directory, paths


def confirm_dialog(panel):
    """受控执行确认卡片（`ExecConfirmDialog`）。

    这张卡**不是面板的子控件**：产品里它由 `pet/chat/exec_confirm.QtConfirmBroker`
    在协调器线程 `ask()` 时建窗。探针里不拉真实 coordinator（那会真的跑命令），
    改为按产品自带测试 `tests/test_agent_exec_confirm_ui.py:97` 的同一条构造路径直
    接建窗：`ExecConfirmDialog(ConfirmPresentation(...), digest_hint=..., parent=panel)`。
    用的是真控件、真 QSS、真文案生成规则，只有展示载荷是夹具数据。
    """
    from pet.agent_exec.confirm import ConfirmPresentation, risk_lines_for
    from pet.chat import exec_confirm as exec_confirm_ui

    presentation = ConfirmPresentation(
        request_id="req-probe-confirm",
        recipe_id="pytest_repo",
        effective_tier=2,
        argv_display=("python", "-m", "pytest", "-q", "tests/test_voice.py"),
        cwd_role="workspace_root",
        timeout_s=120,
        title="跑一遍语音测试",
        # 风险句走**生产生成器**：工装自带一份手写文案，就会把「（L2）」这种内部档位名
        # 拍进截图里，评审看到的是工装的缺陷而不是产品的（2026-10-31 UI 复审 P1）。
        risk_lines=risk_lines_for(2),
    )
    dialog = exec_confirm_ui.ExecConfirmDialog(presentation, digest_hint="d", parent=panel)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    dialog.show()
    app.processEvents()
    settle(4, 120)
    return dialog


# ---------------------------------------------------------------- 15 个状态
def state_empty(panel, service, cfg, base):
    return {"note": "空态（欢迎面 + 意图行）"}


def _focus_facts(panel, button) -> dict:
    """焦点落点的读法（截图之外的第二份证据：谁拿着键盘）。"""
    focus = QApplication.focusWidget()
    return {
        "focus_widget": type(focus).__name__ if focus is not None else None,
        "new_chat_has_focus": bool(button.hasFocus()),
        "input_has_focus": bool(panel.input.hasFocus()),
        "current_page": panel.current_page(),
        "settings_active": bool(panel.sidebar.settings_button.property("active")),
        "tasklog_active": bool(panel.sidebar.task_log_button.property("active")),
    }


def state_new_chat_click(panel, service, cfg, base):
    """鼠标**真点**「新对话」之后：焦点必须已经回到输入框，按钮不再冒充选中。

    这一张专门拍 ops5.5 终审 P1 的落点：点完按钮后输入框拿到键盘（用户接着打字），
    按钮只剩自己的样式，不带 `:focus` 的浅底。
    """
    panel.set_input_text("上一句草稿")
    panel.input.setFocus(Qt.FocusReason.OtherFocusReason)
    app.processEvents()
    button = panel.sidebar.new_session_button
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    app.processEvents()
    settle(2, 80)
    facts = _focus_facts(panel, button)
    facts["note"] = "鼠标点「新对话」之后（焦点回输入框；按钮不带选中浅底）"
    return facts


def state_new_chat_focus(panel, service, cfg, base):
    """键盘把焦点移到「新对话」上：焦点只用 2px 主蓝描边，底仍是主区白。"""
    button = panel.sidebar.new_session_button
    button.setFocus(Qt.FocusReason.TabFocusReason)
    app.processEvents()
    settle(2, 80)
    facts = _focus_facts(panel, button)
    facts["note"] = "键盘焦点在「新对话」上（白底 + 2px 主蓝描边，不借选中浅底）"
    return facts


def state_single(panel, service, cfg, base):
    rid = send_turn(panel, service, USER_TEXT)
    service.activity.emit(rid, "reasoning", "先确认默认音色写在哪几处。")
    service.activity.emit(rid, "status", STEP_LINES[0])
    service.delta.emit(rid, "先看了下现状：")
    service.finished.emit(rid, SHORT_REPLY)
    _pump_until(lambda: panel.state_text().startswith("完成"), 3.0)
    settle()
    return {"note": "单轮完成（1 步 + 思考折叠 + 正文）", "state_text": panel.state_text()}


def state_running(panel, service, cfg, base):
    rid = send_turn(panel, service, USER_TEXT)
    service.activity.emit(rid, "reasoning", "先确认默认音色写在哪几处，再看合成入口。")
    service.activity.emit(rid, "status", STEP_LINES[0])
    for chunk in STREAM_CHUNKS:
        service.delta.emit(rid, chunk)
        app.processEvents()
    _pump_until(lambda: panel.state_text().startswith("正在处理"), 3.0)
    settle()
    return {
        "note": "执行中（流式正文未结束，停止键可见）",
        "state_text": panel.state_text(),
        "request_id_open": panel._active_request_id is not None,
    }


def state_long(panel, service, cfg, base):
    rid = send_turn(panel, service, USER_TEXT)
    service.finished.emit(rid, LONG_REPLY)
    _pump_until(lambda: panel.state_text().startswith("完成"), 3.0)
    settle(6, 120)
    code_blocks = sum(
        1 for widget in panel._bubbles[-1].findChildren(object)
        if type(widget).__name__ == "CodeBlock")
    return {"note": "长文 + 代码块", "state_text": panel.state_text(),
            "code_blocks": code_blocks}


def state_fail_nosteps(panel, service, cfg, base):
    rid = send_turn(panel, service, "看一下下载文件夹并归档")
    service.error.emit(rid, FAIL_REASON)
    _pump_until(lambda: panel.state_text().startswith("上一轮失败"), 3.0)
    settle()
    return {"note": "失败且零步骤", "state_text": panel.state_text()}


def state_fail_steps(panel, service, cfg, base):
    rid = send_turn(panel, service, "把下载文件夹按类型归档")
    for line in STEP_LINES:
        service.activity.emit(rid, "status", line)
    service.error.emit(rid, FAIL_REASON)
    _pump_until(lambda: panel.state_text().startswith("上一轮失败"), 3.0)
    settle()
    steps = len(panel._bubbles[-1].steps_text().splitlines()) if panel._bubbles else 0
    return {"note": "失败但有步骤", "state_text": panel.state_text(), "step_lines": steps}


def state_stop(panel, service, cfg, base):
    rid = send_turn(panel, service, "跑一遍全量测试，跑完告诉我哪里红了")
    service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
    service.delta.emit(rid, "先跑单元测试这一层，正在收集用例…")
    app.processEvents()
    panel.stop_message()
    settle(2, 100)
    service.stopped.emit(rid)
    _pump_until(lambda: panel.state_text().startswith("已停下"), 3.0)
    settle()
    return {"note": "用户停止后的终态", "state_text": panel.state_text(),
            "stop_calls": service.stopped_calls}


def state_history(panel, service, cfg, base):
    for question, answer in HISTORY_TURNS:
        panel.new_session()
        app.processEvents()
        rid = send_turn(panel, service, question)
        service.finished.emit(rid, answer)
        _pump_until(lambda: panel.state_text().startswith("完成"), 3.0)
        settle(2, 80)
    panel.refresh_sessions()
    # 2026-11-01 结构回接：会话列表回到常驻侧栏里，不切页——这一张抓的就是"左边五条
    # 会话 + 右边当前对话"的日常形态（历史页已经不存在）。
    settle()
    return {
        "note": "常驻侧栏 + 5 条会话（分组、相对时间、当前选中）",
        "session_rows": panel.session_list.count(),
        "session_metas": len(panel._session_metas),
    }


def _settings_scroll(panel):
    """设置页正文的滚动区（**过时**：见模块 docstring——今天滚动的是各页自己的
    `ai-settings-page-*`，外层那一条的 `maximum()` 是 0）。"""
    from PySide6.QtWidgets import QScrollArea

    return panel.settings_page.findChild(QScrollArea, "assistant-page-scroll")


def state_settings(panel, service, cfg, base):
    panel.open_settings()
    settle(4, 120)
    drawer = panel.settings_drawer
    scroll = _settings_scroll(panel)
    return {"note": "设置页（整页接管主区，A1；A5 起首屏是 位置/能力/免确认/表达 + 高级层收起）",
            "current_page": panel.current_page(),
            "content_axis_px": panel.content_axis(),
            "advanced_open": drawer.advanced_open() if drawer is not None else None,
            "scroll_max_px": scroll.verticalScrollBar().maximum() if scroll else None}


def state_settings_advanced(panel, service, cfg, base):
    """A5：高级层**展开**的一张（轮数 / 额外可读目录 / 配方与执行状态）。

    展开之后正文变长，这一段在首屏之下——所以这张图**滚到底**再抓，否则拍到的
    还是同一屏、看不出展开与否（同一目录里 `ai-settings-*` 是收起态的首屏）。
    """
    panel.open_settings()
    settle(3, 120)
    drawer = panel.settings_drawer
    scroll = _settings_scroll(panel)
    collapsed_max = scroll.verticalScrollBar().maximum() if scroll else None
    drawer.set_advanced_open(True)
    settle(4, 120)
    opened_max = scroll.verticalScrollBar().maximum() if scroll else None
    if scroll is not None:
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        settle(3, 120)
    return {"note": "设置页 + 高级层展开（A5；默认收起，这一张是用户主动展开之后，滚到页底）",
            "current_page": panel.current_page(),
            "advanced_open": drawer.advanced_open(),
            "scroll_max_collapsed_px": collapsed_max,
            "scroll_max_open_px": opened_max}


def state_tasklog(panel, service, cfg, base):
    turns = []
    for question in TASKLOG_TURNS:
        panel.new_session()
        app.processEvents()
        rid = send_turn(panel, service, question)
        service.finished.emit(rid, "做完了。")
        _pump_until(lambda: panel.state_text().startswith("完成"), 3.0)
        settle(2, 80)
        session = panel.session
        user_message = next(
            (message for message in reversed(session.messages)
             if message.role == "user" and message.content.strip() == question), None)
        if user_message is None:
            raise RuntimeError(f"会话里找不到刚发出的那条用户消息：{question}")
        turns.append((session.session_id, user_message.message_id))
    audit = write_audit_rows(cfg, turns)
    panel.open_task_log()
    settle(4, 120)
    return {"note": "任务记录页（整页接管主区；真会话 + 审计行夹具，标题由会话反查）",
            "current_page": panel.current_page(), "audit_fixture": audit,
            "task_turns": len(turns)}


def state_attach(panel, service, cfg, base):
    directory, paths = make_attachments()
    accepted = panel.add_attachments(paths)
    settle(3, 100)
    return {"note": "带附件（3 个临时文件，走 AttachmentTray）",
            "attachments_accepted": [Path(path).name for path in accepted],
            "attachment_notice": panel.attachment_notice_text(),
            "attachment_dir": directory}


def state_confirm(panel, service, cfg, base):
    return {"note": "执行确认卡片（独立模态窗，非面板子控件）", "_needs_dialog": True}


def _bubble_state(panel):
    return panel._bubbles[-1].state() if panel._bubbles else None


#: 每个状态"这张图必须证明什么"。返回 (是否成立, 说明)。判据只读产品自己的只读面
#: （`state_text()` / `current_page()` / 气泡 `state()` / 布局几何），不看文件名——
#: 文件名与画面不一致正是这条要挡的事。文案断言与 `tests/test_assistant_panel.py`
#: 同源，产品改文案时这里会红，那正是期望行为。
EXPECT = {
    "empty": lambda p, s, e: (
        p.current_page() == "conversation" and p.empty_state_visible() and not p._bubbles,
        f"page={p.current_page()!r} empty={p.empty_state_visible()} bubbles={len(p._bubbles)}"),
    "new-chat-click": lambda p, s, e: (
        p.input.hasFocus() and not p.sidebar.new_session_button.hasFocus(),
        f"input_focus={p.input.hasFocus()} "
        f"button_focus={p.sidebar.new_session_button.hasFocus()}"),
    "new-chat-focus": lambda p, s, e: (
        p.sidebar.new_session_button.hasFocus() and not p.input.hasFocus(),
        f"button_focus={p.sidebar.new_session_button.hasFocus()} "
        f"input_focus={p.input.hasFocus()}"),
    "single": lambda p, s, e: (
        p.state_text().startswith("完成") and _bubble_state(p) == "done" and not p._busy,
        f"state={p.state_text()!r} 气泡={_bubble_state(p)!r} busy={p._busy}"),
    "running": lambda p, s, e: (
        p.state_text().startswith("正在处理") and p._active_request_id is not None
        and _bubble_state(p) == "streaming",
        f"state={p.state_text()!r} rid={p._active_request_id!r} "
        f"气泡={_bubble_state(p)!r}"),
    "long": lambda p, s, e: (
        p.state_text().startswith("完成") and int(e.get("code_blocks") or 0) >= 1,
        f"state={p.state_text()!r} code_blocks={e.get('code_blocks')}"),
    "fail-nosteps": lambda p, s, e: (
        p.state_text().startswith("上一轮失败") and _bubble_state(p) == "failed"
        and int(e.get("step_lines") or 0) == 0,
        f"state={p.state_text()!r} 气泡={_bubble_state(p)!r} "
        f"steps={e.get('step_lines')}"),
    "fail-steps": lambda p, s, e: (
        p.state_text().startswith("上一轮失败") and _bubble_state(p) == "failed"
        and int(e.get("step_lines") or 0) >= 3,
        f"state={p.state_text()!r} 气泡={_bubble_state(p)!r} "
        f"steps={e.get('step_lines')}"),
    "stop": lambda p, s, e: (
        p.state_text().startswith("已停下") and not p._busy,
        f"state={p.state_text()!r} busy={p._busy}"),
    "history": lambda p, s, e: (
        p.session_list.count() == len(HISTORY_TURNS),
        f"session_rows={p.session_list.count()} expected={len(HISTORY_TURNS)}"),
    "settings": lambda p, s, e: (
        p.current_page() == "settings" and e.get("advanced_open") is False,
        f"page={p.current_page()!r} advanced={e.get('advanced_open')}"),
    "settings-advanced": lambda p, s, e: (
        p.current_page() == "settings" and e.get("advanced_open") is True
        and int(e.get("scroll_max_open_px") or 0)
        >= int(e.get("scroll_max_collapsed_px") or 0),
        f"page={p.current_page()!r} advanced={e.get('advanced_open')} "
        f"collapsed={e.get('scroll_max_collapsed_px')} open={e.get('scroll_max_open_px')}"),
    "tasklog": lambda p, s, e: (
        p.current_page() == "task_log"
        and int(e.get("task_turns") or 0) == len(TASKLOG_TURNS),
        f"page={p.current_page()!r} task_turns={e.get('task_turns')}"),
    "attach": lambda p, s, e: (
        bool(e.get("attachments_accepted"))
        and len(p.attachment_paths) == len(e.get("attachments_accepted") or ()),
        f"tray={len(p.attachment_paths)} "
        f"accepted={len(e.get('attachments_accepted') or ())}"),
    "confirm": lambda p, s, e: (
        e.get("_dialog_visible") is True,
        f"dialog_visible={e.get('_dialog_visible')}"),
}

BUILDERS = {
    "empty": state_empty,
    "new-chat-click": state_new_chat_click,
    "new-chat-focus": state_new_chat_focus,
    "single": state_single,
    "running": state_running,
    "long": state_long,
    "fail-nosteps": state_fail_nosteps,
    "fail-steps": state_fail_steps,
    "stop": state_stop,
    "history": state_history,
    "settings": state_settings,
    "settings-advanced": state_settings_advanced,
    "tasklog": state_tasklog,
    "attach": state_attach,
    "confirm": state_confirm,
}


# ---------------------------------------------------------------- 环境与字体
def screen_facts() -> list[dict]:
    screens = []
    for screen in QGuiApplication.screens():
        info = {
            "name": screen.name(),
            "geometry": [screen.geometry().x(), screen.geometry().y(),
                         screen.geometry().width(), screen.geometry().height()],
            "logical_dpi": [round(screen.logicalDotsPerInchX(), 2),
                            round(screen.logicalDotsPerInchY(), 2)],
            "physical_dpi": [round(screen.physicalDotsPerInchX(), 2),
                             round(screen.physicalDotsPerInchY(), 2)],
            "device_pixel_ratio": screen.devicePixelRatio(),
        }
        screens.append(info)
    return screens


def font_facts() -> dict:
    """默认字体与中文字体的**实际解析结果**。

    `theme.sans_family()` 是产品自己的解析顺序（`_SANS_CANDIDATES` 逐项命中）；
    `QFontInfo` 是 Qt 真正拿去排版的那个族；`inFont("中")` 回答"这个族自己有汉字
    字形吗"——False 时 Qt 会走字体回退，不一定是坏事，但要写明白。
    """
    default_font = QFont()
    sans = asst_theme.sans_family()
    mono = asst_theme.mono_family()
    families = set(QFontDatabase.families())
    candidates = ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
                  "Noto Sans SC", "Segoe UI", "SimSun", "SimHei")
    metrics = QFontMetrics(QFont(sans))
    return {
        "QFont().family()": default_font.family(),
        "QFontInfo(QFont()).family()": QFontInfo(default_font).family(),
        "theme.sans_family()": sans,
        "QFontInfo(sans).family()": QFontInfo(QFont(sans)).family(),
        "theme.mono_family()": mono,
        "QFontInfo(mono).family()": QFontInfo(QFont(mono)).family(),
        "inFont_zh_on_sans": bool(metrics.inFont("中")),
        "advance_zh_px": metrics.horizontalAdvance("中文测试"),
        "candidate_presence": {name: (name in families) for name in candidates},
        "application_font": {
            "family": QApplication.font().family(),
            "pixel_size": QApplication.font().pixelSize(),
            "point_size": QApplication.font().pointSizeF(),
        },
    }


# ---------------------------------------------------------------- 装置自检
#: 只有这些状态的画面依赖"这一句真的落到假服务上"；其余状态（空态/焦点/设置/附件/
#: 确认卡）本来就不发消息。
SEND_STATES = ("single", "running", "long", "fail-nosteps", "fail-steps", "stop",
               "history", "tasklog")


def _md5_of(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def self_check(shots: list[dict], expected: int) -> tuple[dict, list[str]]:
    """装置自检：三条静默失败源，任一不成立都以非零退出码收场。

    1. `service.sent` 非空——发送没落到 `_FakeService` 就说明这一屏是别的引擎拍的
       （Harness lane 接管时 `sent` 恒空，8 个发送态曾经全部 `IndexError`，而 `IndexError`
       只说明"读不到"，不说明"拍错了东西"）。
    2. 每张图的 `EXPECT` 都 verified——谓词超时被丢弃时，没到达的状态照样存图，失败态
       冒充正常界面。
    3. 同一档里 PNG 两两 md5 不同——`new-chat-click` 与 `new-chat-focus` 曾经字节完全
       相同，同一份像素同时充当两件相反的事的证据。

    第 3 条按**档位**（`requested_size`）分组，不按 PNG 实际像素分组：`confirm` 是固定
    520x316 的独立卡片窗，两档拍出来字节相同是应该的（它不随面板尺寸变），那不是冒充；
    同一档里两个不同状态字节相同才是。跨档同像素的重复另外记进 `cross_size_identical`
    备查，不参与判定。
    """
    report: dict = {}
    failures: list[str] = []

    sent_by_state = {record["state"]: int(record.get("service_sent") or 0)
                     for record in shots}
    total_sent = sum(sent_by_state.values())
    # 只看**这一轮真的出了图**的发送态：本轮没拍的状态不该在这里判，它们塌掉会进
    # `missing`，并让 verified 数对不上（第 2 条）。
    observed = {state: sent_by_state[state] for state in SEND_STATES
                if state in sent_by_state}
    empty_states = [state for state, count in observed.items() if count <= 0]
    report["sent_nonempty"] = {
        "ok": bool(observed) and not empty_states,
        "total_sent": total_sent,
        "send_states": list(SEND_STATES),
        "observed": observed,
        "empty_states": empty_states,
    }
    if not observed:
        failures.append(
            "没有任何发送态出图：这一轮没有证明过一次发送落到 _FakeService 上"
            f"（env={os.environ.get('DSH_PET_ASSISTANT_ENGINE')!r}）")
    if empty_states:
        failures.append(f"这些发送态的 service.sent 为空：{', '.join(empty_states)}"
                        "（发送走了别的引擎，画面不是这一屏）")

    verified = [record for record in shots if record.get("verified") is True]
    not_verified = [f"{record['state']}@{record['requested_size'][0]}"
                    f"x{record['requested_size'][1]}"
                    for record in shots if record.get("verified") is not True]
    report["expect_verified"] = {
        "ok": len(verified) == expected and not not_verified,
        "verified": len(verified),
        "expected": expected,
        "not_verified": not_verified,
    }
    if not not_verified and len(verified) != expected:
        failures.append(f"verified 数与应有张数不一致：{len(verified)}/{expected}"
                        "（有状态既没出图也没进 missing）")
    if not_verified:
        failures.append("这些图的 EXPECT 判据不成立：" + ", ".join(not_verified))

    by_size: dict[tuple[int, int], dict[str, list[str]]] = {}
    by_px: dict[tuple[int, int], dict[str, list[str]]] = {}
    for record in shots:
        path = Path(record["png"])
        if not path.exists():
            failures.append(f"PNG 不见了：{path}")
            continue
        record["md5"] = _md5_of(path)
        size = record["requested_size"]
        label = f"{record['state']}@{size[0]}x{size[1]}"
        by_size.setdefault(tuple(record["requested_size"]), {}).setdefault(
            record["md5"], []).append(record["state"])
        by_px.setdefault(tuple(record["png_px"]), {}).setdefault(
            record["md5"], []).append(label)
    duplicates = {f"{size[0]}x{size[1]}:{digest}": names
                  for size, table in by_size.items()
                  for digest, names in table.items() if len(names) > 1}
    report["md5_unique"] = {
        "ok": not duplicates,
        "per_size": {f"{size[0]}x{size[1]}": {
            "pngs": sum(len(names) for names in table.values()),
            "unique": len(table),
        } for size, table in sorted(by_size.items())},
        "duplicates": duplicates,
        "cross_size_identical": {f"{size[0]}x{size[1]}:{digest}": names
                                 for size, table in by_px.items()
                                 for digest, names in table.items() if len(names) > 1},
    }
    if duplicates:
        failures.append(
            "同一档里有两张 PNG 字节相同（一张在冒充另一张）："
            + "; ".join(f"{key} -> {names}" for key, names in duplicates.items()))

    report["ok"] = not failures
    report["failures"] = failures
    return report, failures


# ---------------------------------------------------------------- 主流程
def shoot_state(out: Path, base_root: Path, width: int, height: int, state: str) -> dict:
    base = Path(tempfile.mkdtemp(prefix=f"shot-{state}-{width}x{height}-", dir=base_root))
    panel, service, cfg = new_panel(base, width, height,
                                   mapped=state in MAPPED_STATES)
    record: dict = {"state": state, "requested_size": [width, height]}
    dialog = None
    try:
        extra = BUILDERS[state](panel, service, cfg, base)
        if extra.pop("_needs_dialog", False):
            dialog = confirm_dialog(panel)
            target = dialog
            record["grab_target"] = "ExecConfirmDialog（独立模态窗）"
        else:
            target = panel
            record["grab_target"] = "AssistantPanel（含主区整页/浮层窗口按钮）"
        settle(3, 100)
        if dialog is not None:
            extra["_dialog_visible"] = bool(dialog.isVisible())
        ok, detail = EXPECT[state](panel, service, extra)
        record["verified"] = ok
        record["verified_detail"] = detail
        record["state_text"] = panel.state_text()
        record["service_sent"] = len(service.sent)
        if not ok:
            raise RuntimeError(f"这张图证明不了它声称的状态：{detail}")
        record["column_facts"] = column_facts(panel)
        pixmap = target.grab()
        path = out / f"ai-{state}-{width}x{height}.png"
        saved = pixmap.save(str(path))
        if not saved:
            raise RuntimeError(f"截图没能保存：{path}")
        from PySide6.QtGui import QImage

        image = QImage(str(path))
        record.update({
            "png": str(path),
            "png_px": [image.width(), image.height()],
            "grab_px": [pixmap.width(), pixmap.height()],
            "saved": True,
        })
        record.update(extra)
        print(f"  [ok] {state:<13} {width}x{height} -> {path.name} "
              f"({image.width()}x{image.height()})", flush=True)
    finally:
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()
        panel.close()
        _pump_deferred()
    return record


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    sizes = []
    for spec in sys.argv[2:]:
        width, _, height = spec.partition("x")
        sizes.append((int(width), int(height)))
    sizes = sizes or list(DEFAULT_SIZES)
    out.mkdir(parents=True, exist_ok=True)
    base_root = Path(tempfile.mkdtemp(prefix="assistant-shot-"))

    print(f"QPA={os.environ.get('QT_QPA_PLATFORM')} python={sys.version.split()[0]} "
          f"PySide6={PySide6.__version__}", flush=True)
    print(f"输出目录 {out}", flush=True)
    print(f"尺寸 {sizes}", flush=True)

    started = time.time()
    shots: list[dict] = []
    missing: list[str] = []
    order = list(STATES)
    for width, height in sizes:
        print(f"[{width}x{height}]", flush=True)
        for state in order:
            try:
                shots.append(shoot_state(out, base_root, width, height, state))
            except Exception as exc:  # noqa: BLE001 - 一个状态塌了要留下证据继续跑
                import traceback

                traceback.print_exc()
                missing.append(f"{state}@{width}x{height}: {exc}")
                print(f"  [FAIL] {state}@{width}x{height}: {exc}", flush=True)

    expected = len(sizes) * len(order)
    checks, failures = self_check(shots, expected)
    from pet.assistant import harness_session as _hs

    cfg_probe = _panel(Path(tempfile.mkdtemp(prefix="engine-probe-")))[2]
    hs_engine_mode = _hs.engine_mode(cfg_probe)
    meta = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_s": round(time.time() - started, 1),
        "probe": "tools/assistant_ui_shot.py",
        "target_widget": "pet.assistant.panel.AssistantPanel",
        "service": "tests.test_assistant_panel._FakeService（无网络、无真实模型）",
        "engine_env": os.environ.get("DSH_PET_ASSISTANT_ENGINE"),
        "engine_mode": hs_engine_mode,
        "mapped_states": list(MAPPED_STATES),
        "python": sys.version,
        "executable": sys.executable,
        "pyside6": PySide6.__version__,
        "qpa_platform": os.environ.get("QT_QPA_PLATFORM"),
        "qpa_platform_effective": QGuiApplication.platformName(),
        "env": {
            "QT_SCALE_FACTOR": os.environ.get("QT_SCALE_FACTOR"),
            "QT_SCREEN_SCALE_FACTORS": os.environ.get("QT_SCREEN_SCALE_FACTORS"),
            "QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM"),
        },
        "screens": screen_facts(),
        "fonts": font_facts(),
        "requested_sizes": [list(size) for size in sizes],
        "states": order,
        "shots": shots,
        "missing": missing,
        "self_check": checks,
    }
    meta_path = out / "meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"meta -> {meta_path}", flush=True)

    print(f"PNG {len(shots)}/{expected} 张，缺失 {len(missing)} 项，"
          f"耗时 {meta['elapsed_s']}s", flush=True)
    for item in missing:
        print(f"  缺：{item}", flush=True)

    # 装置自检：三条静默失败源，任一不成立都不许安静地退出 0（判据见 `self_check`）。
    sent = checks["sent_nonempty"]
    sent_detail = "、".join(f"{state}={count}" for state, count in sent["observed"].items())
    print(f"[自检] service.sent 非空 -> {'OK' if sent['ok'] else 'FAIL'} "
          f"（共 {sent['total_sent']} 次发送：{sent_detail}）", flush=True)
    verified_facts = checks["expect_verified"]
    print(f"[自检] EXPECT 全部 verified -> {'OK' if verified_facts['ok'] else 'FAIL'} "
          f"（verified {verified_facts['verified']}/{verified_facts['expected']}）", flush=True)
    md5 = checks["md5_unique"]
    md5_detail = "，".join(f"{size} {item['pngs']} 张 / {item['unique']} 个摘要"
                           for size, item in md5["per_size"].items())
    print(f"[自检] 同档 PNG md5 两两不同 -> {'OK' if md5['ok'] else 'FAIL'} "
          f"（{md5_detail}）", flush=True)
    for key, names in md5["cross_size_identical"].items():
        print(f"  [说明] 跨档同像素同字节 {key} -> {names}", flush=True)
    for problem in failures:
        print(f"  [自检失败] {problem}", flush=True)
    return 0 if not missing and not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
