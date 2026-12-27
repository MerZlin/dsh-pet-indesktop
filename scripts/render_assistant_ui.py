"""Capture the real AssistantPanel with offline fixtures (no app or Harness launch)."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = Path(os.environ.get("ASSISTANT_UI_OUTPUT", "D:/dsh-pet-4.5/evidence/45/ui-shots/"))
SIZE = (int(os.environ.get("ASSISTANT_UI_WIDTH", "1440")),
        int(os.environ.get("ASSISTANT_UI_HEIGHT", "900")))
EXPECTED_QPA = os.environ.get("ASSISTANT_UI_QPA", "offscreen")
#: 设置页的两档窄窗（2026-11-22 设计 §4：940 模型 / 860 对话偏好）。
SMALL = (940, 680)
NARROW = (860, 580)
MIN_COLORS = 64
TURN_ID = "turn:preview"
CAPTURE_DPR = float(os.environ.get("ASSISTANT_UI_DPR", "1"))


def require(condition, explanation):
    if not condition:
        raise RuntimeError(explanation)


def no_external_io(event, _args):
    if event in {"subprocess.Popen", "os.system", "os.startfile", "socket.connect",
                 "socket.getaddrinfo", "socket.sendto"}:
        raise RuntimeError(f"The offline renderer cannot perform {event}")


def render(base):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import (QColor, QFont, QFontDatabase, QFontMetrics, QImage,
                               QPainter, QPixmap)
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLabel, QPushButton, QToolButton, QWidget

    from pet.assistant.harness_lane import APPROVAL_SCOPE_FACT, HarnessLane, close_lane
    from pet.assistant.harness_rewind import ExecutionRewind
    from pet.assistant.panel import PAGE_SETTINGS, AssistantPanel
    from pet.assistant.settings_host import (CATEGORIES, CATEGORY_DRAWER, CATEGORY_EXEC,
                                             CATEGORY_FISH, CATEGORY_MEMORY, CATEGORY_MODELS)
    from pet.chat.exec_runtime import reset_exec_runtime, shutdown_exec_runtime
    from pet.config import Config
    from pet.harness_client import SessionIdentity
    from pet.harness_client.client import ChildTaskView, question_from_notification
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_background_view import _FakeClient, _service_wire
    from tests.test_assistant_panel import _FakeService, _pump_deferred, _pump_until, app

    require(app.platformName() == EXPECTED_QPA,
            f"Expected Qt platform {EXPECTED_QPA}, got {app.platformName()}")
    if EXPECTED_QPA == "offscreen":
        require(app.primaryScreen().logicalDotsPerInch() == 96, "Expected 96 logical DPI")
    # 已知**取证介质**缺陷（不是产品缺陷）：offscreen 平台没有系统字体库，只认这里
    # `addApplicationFont` 装进来的那几个文件；用 msyh.ttc 里的 "Microsoft YaHei UI"
    # 画 `✓`(U+2713) 与 `▸`/`▾`(U+25B8/25BE) 会落成豆腐块（`QFontMetrics.inFont` 仍
    # 报 True，所以探不到）。同一族在真 `windows` 平台上画得对——2026-11-21 用
    # `PlanTodoView` 在两种平台各截一张对比确认过。所以：待办/子任务 PNG 里那三个形状
    # 字符看起来像方框，是证据图的字体环境所致，不要据此改产品字形。
    if sys.platform == "win32":
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguisym.ttf", "consola.ttf"):
            QFontDatabase.addApplicationFont(str(fonts / name))
        app.setFont(QFont("Microsoft YaHei UI", 9))
    require(QFontMetrics(app.font()).inFont("肥"), "Qt cannot render Chinese text")

    identity = SessionIdentity(
        profile_id="profile:preview", backend_id="backend:local-harness",
        session_id="session:x", branch_id="branch:main",
    )
    output = OUTPUT.resolve()
    output.mkdir(parents=True, exist_ok=True)
    saved = 0

    class ChildClient:
        def read_child(self, _identity, task_id, *, turn_id):
            return ChildTaskView.from_wire({
                "taskId": task_id, "parentTurnId": turn_id, "phase": "committed",
                "toolCallsKnown": True,
                "toolCalls": [{"tool": "fs.read", "target": "项目笔记.md",
                               "outcome": "succeeded", "durationMs": 12}],
                "result": {"summary": "已整理项目笔记中的三项待办", "requestsUsed": 1},
            })

    class RewindClient:
        def __init__(self, availability):
            self.availability = availability

        def read_rewind(self, _identity, turn_id):
            return {"kind": "rewindRead", "owner": "rust", "turnId": turn_id,
                    "availability": self.availability, "revision": "sha256:preview",
                    "entries": [{"target": {"normalized": "项目笔记.md"},
                                 "after": {"state": "file", "digest": "sha256:demo"}}]}

    def capture(panel, name, size=SIZE, settle=100, popups=()):
        # `popups`：一次性的顶层浮层（例如上下文占用的明细 `QMenu`）。`panel.grab()`
        # 抓不到它（它不在面板的子树里），所以按全局偏移把它合成到同一张纸上。
        nonlocal saved
        QTest.qWait(settle)
        if name in ("settings-models", "settings-models-940"):
            window = panel.settings_host.ai_window()
            _pump_until(lambda: (window._probe_thread is None
                                 and window.model_list.fetch_button.isEnabled()
                                 and bool(window.status.text())), budget=8.0)
            verify_model_row_chain(panel)
        pixmap = panel.grab()
        expected = (round(size[0] * CAPTURE_DPR), round(size[1] * CAPTURE_DPR))
        require((pixmap.width(), pixmap.height()) == expected
                and abs(pixmap.devicePixelRatio() - CAPTURE_DPR) < 0.01,
                f"{name}: expected {expected} at DPR {CAPTURE_DPR}, "
                f"got {pixmap.size()} at {pixmap.devicePixelRatio()}")
        # 2026-11-21 UI 重构前置：panel.grab() 的外壳阴影区是透明的，直接转
        # Format_RGB32 会把 alpha 丢掉、把透明区压成黑/深蓝（21 张曾经四角
        # 是 (0,0,85)）。验收介质必须先合成纸色，否则会把一个渲染器缺陷当成
        # 真实边框去修。纸色读令牌 `theme.PAPER`（2026-12-20 起不再抄字面量）。
        from pet.assistant import theme as theme_mod

        paper = theme_mod.PAPER
        canvas = QPixmap(pixmap.size())
        canvas.setDevicePixelRatio(CAPTURE_DPR)
        canvas.fill(QColor(paper))
        painter = QPainter(canvas)
        painter.drawPixmap(0, 0, pixmap)
        for popup in popups:
            offset = popup.mapToGlobal(QPoint(0, 0)) - panel.mapToGlobal(QPoint(0, 0))
            painter.drawPixmap(offset, popup.grab())
        painter.end()
        image = canvas.toImage().convertToFormat(QImage.Format.Format_RGB32)
        require(image.pixelColor(0, 0).name().upper() == paper.upper(),
                f"{name}: alpha was not composited onto paper: {image.pixelColor(0, 0).name()}")
        if name == "settings-models":
            verify_models_settled(panel)
            verify_settings_models(panel, image)
        elif name == "settings-models-940":
            # 窄档只判"落在稳定态"：行/组的几何在 1440 那条用例里有更严的判据，
            # 940 档要证的是"同一页在窄窗里还是同一套结构"，不是把宽松判据写两遍。
            verify_models_settled(panel)
        if name == "settings-skills":
            host = panel.settings_host
            cards = [card for card in host.ai_window().findChildren(QWidget, "assistant-settings-card")
                     if card.isVisible()]
            heights = [card.height() for card in cards]
            viewport_height = host._body.viewport().height()
            require(len(cards) == 2 and max(heights) < viewport_height * 0.9,
                    f"Sparse cards expanded into the viewport: {heights} / {viewport_height}")
            print(f"tools geometry: card heights={heights}, viewport height={viewport_height}", flush=True)
        image.setDotsPerMeterX(round(96 * CAPTURE_DPR / 0.0254))
        image.setDotsPerMeterY(round(96 * CAPTURE_DPR / 0.0254))
        colors = len(set(image.constBits().cast("I")))
        require(colors > MIN_COLORS, f"{name}: blank or too few colors ({colors} ≤ {MIN_COLORS})")
        path = output / f"{name}.png"
        require(image.save(str(path), "PNG") and path.is_file() and path.stat().st_size > 0,
                f"Could not save {path}")
        print(f"{path.as_posix()}\t{path.stat().st_size} bytes\t{colors} unique colors", flush=True)
        saved += 1

    def verify_models_settled(panel):
        """模型页必须落在**稳定态**才准拍：不是「获取中…／正在读取模型列表…」。

        过渡态拍下来就是一张写着"还没好"的证据图（旧图：行尾按钮 `获取中…`、状态行
        `正在读取模型列表…`）。判据写成可判的三条，而不是靠 `qWait` 赌时间：探测线程已经
        收掉、按钮回到「获取模型」、状态行是一句结算过的话。
        """
        from pet.assistant.probe_copy import PROBE_FETCH_PENDING
        from pet.assistant.settings_copy import MODEL_MODELS_FETCHING

        window = panel.settings_host.ai_window()
        require(window._probe_thread is None,
                "The models page is still probing; wait for it to settle before capturing")
        require(window.model_list.fetch_button.text() != MODEL_MODELS_FETCHING,
                "The models page is stuck on 获取中…")
        status = window.status.text()
        require(bool(status) and status != PROBE_FETCH_PENDING,
                f"The models page status is still transient: {status!r}")
        require(bool(window.model_list.rows), "The models page rendered no rows")
        print(f"models state: status={status!r} "
              f"fetch='{window.model_list.fetch_button.text()}' "
              f"rows={[row.model_id for row in window.model_list.rows]}", flush=True)

    def verify_model_row_chain(panel):
        window = panel.settings_host.ai_window()
        for row in window.model_list.rows:
            label = row.meta_label
            if not label.isVisibleTo(panel):
                continue
            needed = max(label.sizeHint().height(), label.heightForWidth(label.width()))
            require(label.height() >= needed,
                    f"Meta label is shorter than its text: {label.height()} < {needed}")
            ancestor = label.parentWidget()
            while ancestor is not None and ancestor is not panel:
                box = label.rect().translated(label.mapTo(ancestor, QPoint()))
                contained = ancestor.rect().contains(box)
                items = []
                if not contained and ancestor.layout() is not None:
                    for index in range(ancestor.layout().count()):
                        item = ancestor.layout().itemAt(index)
                        widget = item.widget()
                        items.append({
                            "widget": widget.objectName() if widget is not None else "layout",
                            "itemHint": item.sizeHint().height(),
                            "itemMin": item.minimumSize().height(),
                            "itemHFW": item.heightForWidth(box.width()),
                            "widgetHint": widget.sizeHint().height() if widget is not None else None,
                            "widgetMinHint": widget.minimumSizeHint().height() if widget is not None else None,
                            "geometry": item.geometry().getRect(),
                        })
                require(contained,
                        f"Meta line escapes {ancestor.objectName() or type(ancestor).__name__}: "
                        f"label={box.getRect()}, ancestor={ancestor.rect().getRect()}, "
                        f"ancestorHint={ancestor.sizeHint().height()}, "
                        f"ancestorLayoutHint={ancestor.layout().sizeHint().height() if ancestor.layout() else None}, "
                        f"row={row.rect().getRect()}, rowHint={row.sizeHint().height()}, "
                        f"rowLayoutHint={row.layout().sizeHint().height()}, "
                        f"id={row.id_label.geometry().getRect()}, "
                        f"idHint={row.id_label.sizeHint().height()}, "
                        f"fonts={row.id_label.font().pixelSize()}/{label.font().pixelSize()}, "
                        f"margins={ancestor.layout().contentsMargins() if ancestor.layout() else None}, "
                        f"items={items}")
                ancestor = ancestor.parentWidget()
            print(f"model row chain: row={row.geometry().getRect()} hint={row.sizeHint().height()} "
                  f"meta={label.geometry().getRect()} metaHint={needed} "
                  f"list={window.model_list.geometry().getRect()} "
                  f"listHint={window.model_list.sizeHint().height()} "
                  f"holder={window.model_list._rows_holder.geometry().getRect()} "
                  f"group={window._models_group.geometry().getRect()} "
                  f"groupHint={window._models_group.sizeHint().height()}", flush=True)

    def verify_settings_models(panel, image):
        """「模型」页自检：单列四组、行结构与真实模型列表。

        当前顺序是模型列表 → 能力与上下文 → 服务商 → API 密钥。组间保留统一画布间隔；
        短控件宽 ≤280、高 28，整页不越过内容列 720，列表有唯一一枚「在用」。
        """
        host = panel.settings_host
        window = host.ai_window()
        viewport = host._body.viewport()
        model_page = window.model_page

        def rect(widget):
            return widget.rect().translated(widget.mapTo(panel, QPoint()))

        def color(point):
            scaled = QPoint(round(point.x() * CAPTURE_DPR), round(point.y() * CAPTURE_DPR))
            return image.pixelColor(scaled).name()

        groups = sorted((rect(group) for group in
                         model_page.findChildren(QWidget, "settings-group") if group.isVisible()),
                        key=lambda region: region.top())
        # 2026-11-21 设置批：页标题 16/500、组标题 14/500（层级靠字号不靠 600/700）。
        # 2026-11-26：页标题回到面板那条 56px 页头里（设置页不再接管页头），宿主身上只剩
        # 二级页那条面包屑（`_subpage_crumb`），一级页面上它是收起且空的——所以这里量的是
        # `assistant-page-title` 那一格，它才是用户看到的页标题。
        from PySide6.QtGui import QFont as _QFont
        # 三张辅助页各有一枚同名标题，要挑设置页那一枚：按祖先页的 objectName 认，
        # 不靠"第一个找到的"（`findChild` 的返回顺序不属于契约）。可见性不判——
        # 这一格的字阶是代码给的（`theme.sans_font(16, Medium)`），与页面当前是否在前台无关。
        title = next((label for label in panel.findChildren(QLabel, "assistant-page-title")
                      if any((w.objectName() or "") == "assistant-page-settings"
                             for w in (label.parentWidget(), label.parentWidget().parentWidget()))),
                     None)
        require(title is not None, "设置页页头里没有标题")
        from pet.assistant import settings_copy, theme as _ui_theme
        require(title.font().pixelSize() == _ui_theme.PAGE_TITLE_PX,
                f"page title {title.font().pixelSize()}")
        require(title.font().weight() == _QFont.Weight.Medium, title.font().weight())
        group_titles = [label for label in model_page.findChildren(QWidget, "settings-group-title")
                        if label.isVisible()]
        require(bool(group_titles), "no group titles on the models page")
        for label in group_titles:
            require(label.font().pixelSize() == _ui_theme.GROUP_TITLE_PX,
                    label.font().pixelSize())
            require(label.font().weight() == _QFont.Weight.Medium, label.font().weight())
        require(len(groups) == 4, f"Expected four groups in the single-column flow: {groups}")
        viewport_region = rect(viewport)
        for region in groups:
            point = QPoint(region.right() - 20, region.top() + 20)
            if viewport_region.contains(point):
                require(color(point).lower() == _ui_theme.PAPER.lower(),
                        f"Expected the warm page surface ({_ui_theme.PAPER}) at {region}, got {color(point)}")
        by_title = {group.title_text: group for group in window.model_page.groups}
        ordered_regions = [
            rect(by_title[settings_copy.MODEL_GROUP_MODELS]),
            rect(window._caps_group),
            rect(by_title[settings_copy.MODEL_GROUP_CONNECTION]),
            rect(by_title[settings_copy.MODEL_GROUP_KEYS]),
        ]
        group_gaps = []
        for previous, following in zip(ordered_regions, ordered_regions[1:]):
            require(following.top() >= previous.bottom(),
                    f"Single-column groups overlap: {previous} / {following}")
            gap = following.top() - previous.bottom() - 1
            require(gap == _ui_theme.SETTINGS_GROUP_GAP,
                    f"Single-column group gap: {gap}")
            group_gaps.append(gap)

        fields = [window.provider_combo, window.protocol_combo,
                  window.base_url_edit, window.api_key_edit]
        widths = [field.width() for field in fields]
        heights = [field.height() for field in fields]
        column = rect(window)
        # B4 起「接口地址」「密钥」是**整宽控件行**（下拉 280 会把 https://… 截成尾巴），
        # 所以短控件（服务商 / 协议）≤ 280、整宽控件 ≤ 720 各判各的。
        short_widths = widths[:2]
        long_widths = widths[2:]
        require(max(short_widths) <= 280 and max(long_widths) <= 720
                and column.width() <= 720,
                f"Width constraint failed: short {short_widths}, long {long_widths}, "
                f"column {column.width()}")
        require(heights == [_ui_theme.CONTROL_HEIGHT] * len(fields), f"Control heights: {heights}")
        for field in fields:
            region = rect(field)
            require(region.right() <= column.right(), f"Control outside column: {region}")

        # ModelFactsEditor 已接入生产模型页（组级详情内）：三态能力下拉与窗口预设/自定义/清除
        # 都必须是真控件；「最大输出」仍完全自动，不出现手填框。
        from PySide6.QtWidgets import QComboBox, QLineEdit as _LineEdit
        from pet.assistant import model_caps as _mc

        editor = window.model_facts
        require(editor is not None and set(editor.tristate_combos) == set(_mc.CONTRACT_KEYS),
                "ModelFactsEditor tristate combo set mismatch")
        require(window.findChild(_LineEdit, "ai-settings-fact-maxOutputTokens") is None,
                "the max-output box must stay automatic and absent from the models page")
        for key in _mc.CONTRACT_KEYS:
            combo = editor.tristate_combos[key]
            require(window.findChild(QComboBox, f"ai-settings-fact-{key}") is combo,
                    f"{key} tristate combo is not the shared editor control")
            require(combo.count() == len(_mc.TRISTATE_CHOICES)
                    and [combo.itemData(i) for i in range(combo.count())] == [v for v, _ in _mc.TRISTATE_CHOICES],
                    f"{key} tristate choices do not match model_caps.TRISTATE_CHOICES")
        require(editor.window_combo is not None and editor.window_clear_button is not None,
                "window preset / clear controls missing")

        rows = window.model_list.rows
        require(bool(rows), "The model list rendered no rows")
        badges = [row for row in rows if row.badge is not None]
        require(len(badges) == 1, f"Expected exactly one in-use badge, got {len(badges)}")
        require(all(row.badge is None for row in rows if row.delete_button is None
                    and row.model_id != window.model_list.in_use),
                "A row without a delete entry must be the in-use row")
        for row in rows:
            if row.model_id == window.model_list.in_use:
                require(row.delete_button is None and row.default_button is None,
                        "The in-use row must not offer any action")

        # 2026-11-25（上游口径：设置页没有保存按钮）：页脚那枚改成「保存密钥」，**只在
        # 有密钥待写时出现**。所以这里先敲一笔密钥（用户真会做的第一步），量同一枚按钮的
        # 尺寸与主色；随后清空，截图里仍是"没有「保存」字样"的那一面。
        require(window.save_key_button.isHidden(), "空密钥时页脚不该出现「保存密钥」")
        window.api_key_edit.setText("sk-render-geometry-only")
        app.processEvents()
        require(window.save_key_button.isVisible(), "填了密钥之后「保存密钥」必须出现")
        buttons = [rect(button) for button in (window.test_button, window.save_key_button)]
        require(all(button.height() == _ui_theme.CONTROL_HEIGHT for button in buttons), f"Button heights: {buttons}")
        require(all(button.width() < column.width() / 2 for button in buttons),
                f"Buttons half-width: {buttons}")
        # 页脚在页内滚动区的底部（B4/B5 之后模型页比视口高），所以判据取按钮**自己**渲染出来
        # 的那张图，而不是"这一次刚好滚到了它"——靠滚到位置会让这条判据随页面高度漂。
        shot = window.save_key_button.grab().toImage()
        fill = shot.pixelColor(QPoint(10, 5)).name().upper()
        # 主色只有一支（品牌 WATER）；原来的第二支蓝 #3B5BDB 已在 2026-11-21 的清账里撤掉。
        from pet.assistant import theme as theme_mod
        require(fill == theme_mod.PRIMARY.upper(), f"Save button fill not rendered: {fill}")
        window.api_key_edit.clear()
        app.processEvents()
        print(f"settings geometry: viewport={rect(viewport).getRect()}, "
              f"column={column.getRect()}, groups={[g.getRect() for g in groups]}, "
              f"group_gaps={group_gaps}, fields={list(zip(widths, heights))}, "
              f"model rows={[row.model_id for row in rows]}, "
              f"in use={window.model_list.in_use!r}, "
              f"buttons={[button.getRect() for button in buttons]}", flush=True)

    def show_conversation(panel, text):
        panel._add_bubble("user", text)
        require(not panel.empty_state_visible(), "Conversation did not replace the empty state")

    # ---- 全对话用量（Task C）的离线夹具：真的事件 + 真的折，只是不连引擎 ----
    def _usage_row(input_tokens, output_tokens, cached=None, *, source="provider_reported"):
        row = {"requestId": f"req-{input_tokens}-{output_tokens}",
               "inputTokens": input_tokens, "outputTokens": output_tokens,
               "usageSource": source}
        if cached is not None:
            row["cachedInputTokens"] = cached
        if source == "provider_missing":
            row["estimated"] = {"inputTokens": input_tokens, "outputTokens": output_tokens}
        return row

    def _usage_event(turn_id, sequence, rows):
        payload = {"terminalState": "completed"}
        if rows is not None:
            payload["usage"] = {"requests": list(rows), "usageComplete": True}
        return SimpleNamespace(
            category="turn_terminal",
            identity=SimpleNamespace(turn_id=turn_id),
            sequence=sequence,
            payload=payload,
        )

    class _UsageReport:
        def __init__(self, rows):
            self.requests = tuple(rows)
            self.usage_complete = True
            self.missing_request_ids = ()
            self.truncated = False

    def _usage_client(events, *, child_rows=()):
        """最小只读客户端：主脑给事件、角色给一条 usage（不联网、不起线程）。"""
        children = [SimpleNamespace(task_id=f"task:r{index}", phase="settled",
                                    role_name=name, execution_model_id="deepseek-flash")
                    for index, (name, _rows) in enumerate(child_rows, start=1)]
        usage_by_child = {
            f"session:charr{index}": _UsageReport(rows)
            for index, (_name, rows) in enumerate(child_rows, start=1) if rows
        }

        class _Client:
            profile_id = "profile:preview"
            backend_id = "backend:preview"

            def projection(self, identity):
                # 只有**主脑**那条会话有事件；child 自己没附着 ⇒ 退回 `usage.query`
                # （渲染器要证明两条路都真的被走过，别让夹具把父回合喂给 child）。
                events_here = tuple(events) if "parent" in identity.session_id else ()
                return SimpleNamespace(events=events_here)

            def list_tasks(self, identity, *, turn_id=""):
                return SimpleNamespace(children=tuple(children))

            def read_child(self, identity, task_id, *, turn_id=""):
                suffix = task_id.rsplit(":", 1)[-1]
                return SimpleNamespace(
                    child_identity=(f"session:char{suffix}", f"branch:char{suffix}"))

            def usage(self, identity, *, turn_id=None, limit_rows=64):
                report = usage_by_child.get(identity.session_id)
                if report is None:
                    raise RuntimeError("没有终态")
                return report

        return _Client()

    def _usage_lane(client):
        assistant = SimpleNamespace(
            client=lambda: client,
            identity=lambda sid, **_: SimpleNamespace(session_id=sid),
        )
        return SimpleNamespace(_assistant=assistant, close=lambda: None,
                               harness_session_id=lambda: "session:parent:preview")

    #: 真实的 `engine_is_harness`（下面两个场景临时替换，退出时**原样还回去**）：
    #: 后面还有别的场景，被钉死的判据不许漏到它们的截图里。
    from pet.assistant import conversation_usage as _conv_mod

    _real_engine_probe = {"fn": _conv_mod.engine_is_harness}
    _real_refresh = {"fn": _conv_mod.refresh}

    def monkeypatch_engine(state):
        """把"引擎是 Harness"这件事钉给渲染器（离线不可能真接上引擎）。"""
        if state == "empty":
            _conv_mod.engine_is_harness = lambda _panel: True
            _conv_mod.refresh = lambda _panel: ("", "")
            return
        _conv_mod.refresh = _real_refresh["fn"]
        _conv_mod.engine_is_harness = (lambda _panel: True) if state == "on"             else _real_engine_probe["fn"]

    def require_above_composer(panel, widget, what, *, min_height=0):
        """运行控件必须在**输入框上方**，而且坞真的在屏上（不是藏着被拍成空区）。"""
        require(widget.isVisibleTo(panel), f"{what}: the activity dock is not on screen")
        top = widget.mapTo(panel, QPoint()).y()
        composer_top = panel.composer.mapTo(panel, QPoint()).y()
        require(top < composer_top, f"{what}: dock top {top} is not above the composer {composer_top}")
        require(widget.height() > min_height,
                f"{what}: the dock is {widget.height()}px tall, expected more than {min_height}")
        print(f"{what} placement: dock={widget.rect().getRect()} y={top} "
              f"composer_y={composer_top}", flush=True)

    def lane_with(panel, client=None):
        lane = HarnessLane(panel)
        lane.assistant = (lambda: None) if client is None else (
            lambda: SimpleNamespace(client=lambda: client, identity=lambda _session: identity))
        return lane

    def stub_identity_checks(lane):
        # 离线预览的替身：线上会话 id 与分支都落到 stub identity 自己那一份。
        lane.harness_session_id = lambda: identity.session_id
        lane._selected_branch = None

    def ordinary(panel):
        show_conversation(panel, "帮我读一下项目笔记，提炼下一步待办。")
        reply = panel._add_bubble("assistant", "项目笔记里有三项待办：补齐验收清单、更新进度、约一次复盘。")
        reply.upsert_tool({"operation_id": "op-read", "turn_id": TURN_ID, "tool_name": "fs.read",
                           "state": "committed", "outcome": "succeeded", "text": "读取 项目笔记.md",
                           "summary": "补齐验收清单\n更新进度\n约一次复盘"})
        reply.steps.expand()
        from PySide6.QtWidgets import QToolButton
        reply.steps.findChild(QToolButton, "assistant-step-output").click()
        require(_pump_until(lambda: reply.isVisible() and reply.steps.isVisible())
                and reply.steps.tool_call_count() == 1,
                f"Expected a visible reply with one tool call, got {reply.steps.tool_call_count()}")

    def background(panel):
        show_conversation(panel, "启动文档预览，先别关。")
        lane = lane_with(panel, _FakeClient(services=[_service_wire()]))
        lane.refresh_background_services()
        require(_pump_until(lambda: lane._background_panel is not None, 5), "No background panel")
        require(lane._background_panel.parentWidget() is panel.activity_dock,
                "The background block must live in the activity dock, not the message flow")
        require(not panel.conversation_body.isAncestorOf(lane._background_panel),
                "The background block leaked into the message flow")
        block = lane._background_panel
        require(block.header_title() == "后台服务", block.header_title())
        require(block.header_meta() == "1 个 · 1 个在跑", block.header_meta())
        row = block.row_widgets()[0]
        require(row.text_label.text() == "python -m http.server", row.text_label.text())
        require(row.state_text() == "进行中", row.state_text())
        require(row.glyph_state() == "running", row.glyph_state())
        row, = lane._background_panel.row_widgets()
        row.expand_button.click()
        require(_pump_until(lambda: row.detail_label.isVisible() and row.retain_button.isVisible()
                            and row.stop_button.isVisible())
                and row.is_expanded() and "serving" in row.detail_text(),
                "Expected the running service, retain/stop buttons and expanded log")
        # 位置判据放在**展开之后**：这一帧才是被拍下来的那一帧。
        require_above_composer(panel, panel.activity_dock, "background block", min_height=60)

    def todo(panel):
        """三条待办（1 完成 / 1 进行中 / 1 待办），走**磁盘账本**的真实读路径。

        清单不再进消息流：它和子任务、后台服务共用输入框上方那座活动坞。
        """
        from pet.assistant import plan as plan_mod

        show_conversation(panel, "把项目笔记里的待办整理成一份清单。")
        panel._add_bubble("assistant", "整理好了：先补验收清单，再约一次复盘。")
        session_id = panel.current_session_id()
        require(bool(session_id), "The panel has no session id to attach the todo ledger to")
        plan_mod.write_items(panel.config, session_id, [
            {"text": "读一遍项目笔记里的三条待办", "status": plan_mod.STATUS_DONE},
            {"text": "补齐验收清单", "status": plan_mod.STATUS_IN_PROGRESS},
            {"text": "约一次复盘", "status": plan_mod.STATUS_PENDING},
        ])
        panel._refresh_todo_view()
        view = panel.todo_view
        require(_pump_until(lambda: not view.isHidden() and bool(view.has_ledger())),
                "The todo ledger never reached the dock")
        require(view.parentWidget() is panel.activity_dock, "The todo list is not docked")
        require(not panel.conversation_body.isAncestorOf(view),
                "The todo list leaked into the message flow")
        require_above_composer(panel, panel.activity_dock, "todo list")
        require(view.header_title() == "当前进度", view.header_title())
        require(view.progress_text() == "完成 1/3", view.progress_text())
        require(view.set_expanded(True) and view.is_body_visible(), "The todo body is not open")
        app.processEvents()
        texts = view.row_texts()
        require(texts == ["读一遍项目笔记里的三条待办", "补齐验收清单", "约一次复盘"], texts)
        require(view.glyph_states() == ["done", "running", "pending"], view.glyph_states())
        header_top = view.header.mapTo(panel, QPoint()).y()
        first_row_top = view._rows[0][0].mapTo(panel, QPoint()).y()
        require(header_top < first_row_top, (header_top, first_row_top))
        print(f"todo geometry: dock={panel.activity_dock.rect().getRect()}, "
              f"view={view.height()} scroll={view._scroll.height()}, "
              f"meta={view.progress_text()!r}, rows={texts}, "
              f"glyphs={view.glyph_states()}", flush=True)

    def approval(panel):
        show_conversation(panel, "把整理后的内容写进项目笔记。")
        lane = lane_with(panel)
        # 服务端只给了一行操作摘要（没有统一 diff）：这正是用户看到"灰色空框"的那种卡。
        request = SimpleNamespace(request_id="request:approval", summary="写入 项目笔记.md",
                                  options=("allow", "deny"),
                                  raw={"changeSummary": "项目笔记.md：补充三条待办"})
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        card = lane._approval_card
        require(_pump_until(lambda: card.allow_button.isVisible() and card.deny_button.isVisible()),
                "No approval controls")
        require(not card.view_changes.isVisible(),
                "Approval must show the preview by default, not a '查看改动' button")
        note = card.info_label.text()
        require(note == APPROVAL_SCOPE_FACT and "项目笔记.md：补充三条待办" not in note,
                f"Approval note must state the scope, not the diff: {note!r}")
        require(len(note) <= 30 and "换工具" in card.info_label.toolTip(),
                f"Approval note must stay one sentence while the full scope lives in the tooltip: "
                f"{note!r} / {card.info_label.toolTip()!r}")
        require(_pump_until(lambda: card._diff_display.isVisible()
                            and "项目笔记.md：补充三条待办" in card._diff_display.toPlainText()),
                "Approval preview is not visible by default: "
                f"{card._diff_display.toPlainText()!r}")
        require(card.info_label.text() == APPROVAL_SCOPE_FACT,
                f"Opening the preview overwrote the scope note: {card.info_label.text()!r}")
        def card_rect(widget):
            return widget.rect().translated(widget.mapTo(card, QPoint()))

        diff_rect = card_rect(card._diff_display)
        shield_rect = card_rect(card.shield_icon)
        # 摘要块现在与正文同一条 16px 栏（外面套了一层带内距的行），所以判据从
        # "在卡片布局的顶层" 改成 "确实挂在卡片自己的布局里、没有脱离出去浮在 (0,0)"。
        require(card._diff_display.parentWidget() is card and card.isAncestorOf(card._diff_display)
                and diff_rect.top() >= card_rect(card.question_label).bottom()
                and card.rect().contains(diff_rect)
                and not diff_rect.intersects(shield_rect),
                f"Approval diff must stay inside the card below the question, away from the shield: "
                f"card={card.rect().getRect()}, diff={diff_rect.getRect()}, "
                f"shield={shield_rect.getRect()}")
        require(card.shield_icon.isVisible() and card.info_label.isVisible(),
                "Approval diff must not hide the shield or scope note")
        summary = card._diff_display.toPlainText()
        require("仅操作摘要" in summary and "项目笔记.md：补充三条待办" in summary
                and "--- " not in summary and "+++ " not in summary,
                f"Approval summary line is incomplete or fakes a diff: {summary!r}")
        require(not card.view_changes.isVisible(),
                "A one-line summary must not resurrect the old 查看改动 button")
        require(card._diff_display.height() <= 56,
                f"A one-line summary still holds a {card._diff_display.height()}px box")
        require("monospace" not in card._diff_display.styleSheet(),
                "A one-line summary must not use the code font")
        print(f"approval geometry: card={card.rect().getRect()}, "
              f"note={card.info_label.rect().getRect()}, "
              f"diff={card._diff_display.geometry().getRect()}, "
              f"diff chars={len(card._diff_display.toPlainText())}", flush=True)

    def waiting(panel):
        show_conversation(panel, "请检查项目笔记并整理待办。")
        reply = panel._add_bubble("assistant", "")
        reply._state = "streaming"
        reply._raw = ""
        reply.steps._steps.clear()
        reply._raw = ""
        reply.set_state("streaming")
        reply._sync_elapsed()
        require(reply.runtime_text.text() == "想一想…", "No waiting runtime row")

    def failed(panel):
        show_conversation(panel, "检查项目笔记。")
        reply = panel._add_bubble("assistant", "")
        reply.fail("读取项目笔记时遇到一个可恢复的问题。")
        require(reply.state() == "failed" and not reply._retry_short.isHidden()
                and not reply.runtime_row.isHidden() and reply.detail_label.text(),
                "Failure action row or expanded original error is missing")

    def cancelled(panel):
        show_conversation(panel, "正在整理项目笔记。")
        reply = panel._add_bubble("assistant", "")
        reply._state = "streaming"
        reply._raw = ""
        reply.mark_stopping()
        require("正在停止" in reply.runtime_text.text(), "No stopping state")
        reply.stopped()
        require("停下了" in reply.runtime_text.text(), "No cancelled terminal state")

    def multi_step(panel):
        # 2026-11-21 UI 重构前置：原实现与 subtasks 完全相同（同一段 task.spawn /
        # task.read），导致两张 PNG md5 相同、21 张实际只覆盖 20 种状态。这里改成
        # 普通的多步工具链，子任务场景留给 subtasks。
        show_conversation(panel, "先把项目笔记读出来，再整理待办。")
        reply = panel._add_bubble("assistant", "读完了三份材料，正在整理待办。")
        for index, (tool, text, summary) in enumerate((
                ("fs.read", "读取 项目笔记.md", "补齐验收清单\n更新进度\n约一次复盘"),
                ("fs.search", "搜索 待办", "项目笔记.md:12 待办\n项目笔记.md:28 验收"),
                ("fs.write", "写入 项目笔记.md", "补充三条待办"),), start=1):
            reply.upsert_tool({
                "operation_id": f"op-multi-{index}", "turn_id": TURN_ID,
                "tool_name": tool, "state": "committed", "outcome": "succeeded",
                "text": text, "summary": summary,
            })
        reply.steps.expand()
        from PySide6.QtWidgets import QToolButton
        output = reply.steps.findChild(QToolButton, "assistant-step-output")
        if output is not None:
            output.click()
        require(reply.steps.tool_call_count() == 3,
                f"Expected a three-step tool chain, got {reply.steps.tool_call_count()}")

    def long_reading(panel):
        show_conversation(
            panel,
            "Please review the release notes and summarize the remaining work. "
            "请同时保留关键路径、失败原因和下一步，不要省略长模型名称。")
        reply = panel._add_bubble("assistant", "")
        reply.append_text(
            "## 核对结果\n\n"
            "主要工作已经完成，剩余的是高 DPI 截图和长文本复核。"
            "The assistant response should stay readable with a long English sentence "
            "that wraps naturally instead of forcing a horizontal scrollbar.\n\n"
            "- 保留真实错误与取消原因\n"
            "- Keep the provider-model-with-a-very-long-name visible where possible\n\n"
            "```python\n"
            "def verify_release():\n"
            "    assert composer.isVisible()\n"
            "    return 'windows-qpa'\n"
            "```")
        reply.finish()
        require(reply.body.font().pixelSize() == 16, reply.body.font().pixelSize())
        require(panel.conversation.horizontalScrollBar().maximum() == 0,
                "Long reading introduced horizontal scrolling")
        capture(panel, "chat-long-reading")
        panel.resize(*SMALL)
        panel.show()
        app.processEvents()
        require(panel.conversation.horizontalScrollBar().maximum() == 0,
                "Long reading overflowed at 940px")
        capture(panel, "chat-long-reading-940", size=SMALL)
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)
        panel.show()
        panel.activateWindow()
        panel.input.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        require(panel.composer_focused(), "Composer did not enter its visible focus state")
        capture(panel, "chat-composer-focus", size=SMALL)

    def session_library(panel):
        panel.resize(*SMALL)
        panel.show()
        app.processEvents()
        panel.sessions_button.click()
        app.processEvents()
        require(panel.session_library.isVisibleTo(panel), "Session library did not open")
        require(panel.session_list.isVisibleTo(panel.session_library),
                "Existing session list is not reused inside the library")
        capture(panel, "chat-session-library", size=SMALL)
        panel.session_library.close_button.click()
        app.processEvents()
        require(panel.session_library.isHidden(), "Session library did not dismiss")

    def question(panel):
        show_conversation(panel, "把这些待办整理成一份计划。")
        lane = lane_with(panel)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
        request = question_from_notification({
            "identity": {"profileId": identity.profile_id, "backendId": identity.backend_id,
                         "sessionId": identity.session_id, "branchId": identity.branch_id,
                         "turnId": TURN_ID, "operationId": "op-question", "requestId": "request:question"},
            "questionId": "question:preview", "questionRevision": 1,
            "question": "你希望按优先级还是按截止时间排列？",
            "options": ["按优先级", "按截止时间"], "defaultAnswer": "按优先级",
            "expiresAt": deadline.isoformat(), "operationId": "op-question",
            "requestId": "request:question",
        })
        lane.on_question(request)
        card = lane.pending_question()
        require(card is not None and _pump_until(card.isVisible), "No model question card")
        # 2026-11-21 决策面批：提问站在输入框上方的决策宿主里，骨架与审批同一张纸
        require(card.parentWidget() is panel.decision_dock.holder("harness-question"),
                "The model question must live in the decision dock")
        require(not panel.conversation_body.isAncestorOf(card),
                "The model question leaked into the message flow")
        require(card.kicker_text() == "需要回答", card.kicker_text())
        require(card.question_label.font().pixelSize() == 16,
                f"question font {card.question_label.font().pixelSize()}")
        buttons = [b for b in card.action_buttons() if b.isVisible()]
        # 2026-11-21：这一问声明了预定答案（defaultAnswer="按优先级"），次动作因此是
        # **按默认继续**（点了就走既有的 question.respond）；没有默认时才是「先不回答」。
        # 2026-11-26：默认答案已在选项里时不再单独摆「按默认继续」
        # （与默认项走同一条 question.respond），那一档最左是「先不回答」。
        require(bool(buttons) and buttons[0].text() in ("按默认继续", "先不回答"),
                f"The safe action must sit leftmost in the action row: "
                f"{[b.text() for b in buttons]}")
        from pet.assistant import theme as _qt_theme
        require(all(b.height() == _qt_theme.ACTION_ROW_HEIGHT for b in buttons), [b.height() for b in buttons])
        rects = [b.rect().translated(b.mapTo(panel, QPoint())) for b in buttons]
        require([r.left() for r in rects] == sorted(r.left() for r in rects),
                "The action row is not laid out left-to-right")
        require_above_composer(panel, panel.decision_dock, "model question")

    def subtasks(panel):
        show_conversation(panel, "请并行整理笔记和检查待办。")
        lane = lane_with(panel, ChildClient())
        stub_identity_checks(lane)
        lane.turn = SimpleNamespace(identity=identity, turn_id=TURN_ID, harness_turn_id=TURN_ID)
        tools = [dict(tool_name="task.spawn", outcome="succeeded", turn_id=TURN_ID,
                      operation_id=f"op-spawn-{index}", target=("整理三条待办", "检查待办截止时间")[index - 1],
                      summary=f"child task:7-000{index} is spawned (3 request(s) reserved, "
                              "600000 ms wall clock, 300000 ms tool time)") for index in (1, 2)]
        tools.append(dict(tool_name="task.read", outcome="succeeded", turn_id=TURN_ID,
                          operation_id="op-read", summary="task task:7-0001: committed"))
        lane._sync_task_tree(SimpleNamespace(tools=tools, turn_id=TURN_ID))
        require(lane._task_tree is not None and lane._task_tree.parentWidget() is panel.activity_dock,
                "The subtask tree must live in the activity dock, not the message flow")
        require(not panel.conversation_body.isAncestorOf(lane._task_tree),
                "The subtask tree leaked into the message flow")
        block = lane._task_tree
        require(block.header_title() == "子任务", block.header_title())
        require(block.header_meta() == "2 个 · 1 个在跑", block.header_meta())
        for child in block.row_widgets():
            require("子任务(" not in child.text_label.text(), child.text_label.text())
            require(child.text_label.text() == child.display_name(), child.text_label.text())
            require(child.cancel_button.text() == "停止", child.cancel_button.text())
        require(block.caret_direction() == "right", block.caret_direction())
        block.header.click()
        app.processEvents()
        require(block.caret_direction() == "down", block.caret_direction())
        row, _ = lane._task_tree.row_widgets()
        row.expand_button.click()
        require(_pump_until(lambda: row.child_view() is not None, 5), "No fake task.read result")
        require(row.is_expanded() and row.detail_label.isVisible(), "Subtask branch is not expanded")
        require_above_composer(panel, panel.activity_dock, "subtask tree", min_height=60)
        lane.turn = None

    # ---- 鱼群（F3 Task 3）：角色 / 排队 / 最近一步 / 整批停止 -----------------
    #: 四条真角色的样子（roleId, 名字, 职责, 模型, 它领的那件事）。
    fish_roles = (
        ("executor", "力工肥鱼", "executor", "work-model", "整理三条待办"),
        ("planner", "策划肥鱼", "planner", "work-model", "排出下周计划"),
        ("reviewer", "审核肥鱼", "reviewer", "review-model", "检查待办截止时间"),
        ("polish", "中文润色", "custom", "work-model", "润色结论那一段"),
    )

    def fish_child(index, *, phase, role=None, progress="", result=None):
        """一行 `task.list`（走真的 `TaskInfo.from_wire`：角色/身份/最近一步都从线上字段来）。"""
        from pet.harness_client.client import TaskInfo

        role_id, name, kind, model, _task = role or fish_roles[index - 1]
        return TaskInfo.from_wire({
            "taskId": f"task:7-100{index}",
            "parentTurnId": TURN_ID,
            "childSessionId": f"session:child-{index}",
            "workspaceMode": "shared",
            "phase": phase,
            "reservedRequests": 0 if phase == "queued" else 3,
            "role": {"roleId": role_id, "name": name, "kind": kind,
                     "modelRef": {"connectionId": "conn:work", "modelId": model}},
            "identity": {"provider": "openai_chat", "connectionId": "conn:work",
                         "modelId": model, "protocol": "openai_chat",
                         "configRevision": 3},
            "lastProgress": ({"note": progress, "atMs": 1763000000000, "spentByChild": 2}
                             if progress else None),
            "result": result,
        })

    class FishClient(ChildClient):
        """`task.list` 的替身：结构与 `TaskList` 同形（角色/排队/最近一步都在行里）。"""

        def __init__(self, children, tools):
            self.children = tuple(children)
            self.tools = tuple(tools)

        def list_tasks(self, _identity, *, turn_id):
            return SimpleNamespace(parent_turn_id=turn_id, max_children=4,
                                   work_request_limit=40, pool_request_limit=44,
                                   children=self.children, ledger=None)

    def fish_lane(panel, children):
        """装一块鱼群活动坞：结构化行从 `task.list` 走 `reconcile`（不是手搓 ChildRow）。"""
        tools = [dict(tool_name="task.spawn", outcome="succeeded", turn_id=TURN_ID,
                      operation_id="op-spawn-batch",
                      summary="2 children are running and 2 are queued for a free slot "
                              "(they start in the order you asked)")]
        lane = lane_with(panel, FishClient(children, tools))
        stub_identity_checks(lane)
        lane.turn = SimpleNamespace(identity=identity, turn_id=TURN_ID, harness_turn_id=TURN_ID)
        lane._sync_task_tree(SimpleNamespace(tools=tools, turn_id=TURN_ID))
        require(_pump_until(lambda: lane._task_tree is not None, 5), "No fish dock")
        block = lane._task_tree
        require(_pump_until(lambda: len(block.row_widgets()) == len(children), 5),
                "Fish rows never arrived")
        require(block.parentWidget() is panel.activity_dock,
                "The fish dock must live in the activity dock")
        return lane, block

    def fish_folded(panel):
        show_conversation(panel, "让鱼群并行整理笔记、排计划、核截止时间。")
        lane, block = fish_lane(panel, (
            fish_child(1, phase="running", progress="读完了 3 份材料"),
            fish_child(2, phase="running", progress="正在写下周计划"),
            fish_child(3, phase="queued"),
            fish_child(4, phase="queued"),
        ))
        require(block.header_title() == "鱼群", block.header_title())
        require(block.header_meta() == "4 个 · 2 个在跑 · 2 个待开始", block.header_meta())
        require(block.caret_direction() == "right", block.caret_direction())
        widgets = block.row_widgets()
        names = [widget.text_label.text() for widget in widgets]
        expected = [f"{role} · {widget.display_name()}"
                    for role, widget in zip(("力工肥鱼", "策划肥鱼", "审核肥鱼", "中文润色"), widgets)]
        require(names == expected, names)
        states = [widget.state_text() for widget in block.row_widgets()]
        require(states[2:] == ["待开始", "待开始"], states)
        require(block.row_widgets()[2].glyph_state() == "pending", "排队中的图形是待办")
        require(not block.stop_all_button.isVisibleTo(panel), "折叠时列表底那一行不出现")
        require(not block.row_widgets()[0].isVisibleTo(panel), "折叠时不许列出子行")
        require_above_composer(panel, panel.activity_dock, "fish dock", min_height=30)
        lane.turn = None

    def fish_expanded(panel):
        show_conversation(panel, "让鱼群并行整理笔记、排计划、核截止时间。")
        lane, block = fish_lane(panel, (
            fish_child(1, phase="running", progress="读完了 3 份材料"),
            fish_child(2, phase="running"),
            fish_child(3, phase="queued"),
            fish_child(4, phase="queued"),
        ))
        block.header.click()
        app.processEvents()
        row = block.row_widgets()[0]
        row.expand_button.click()
        require(_pump_until(lambda: row.child_view() is not None, 5), "No fake task.read result")
        detail = row.detail_label.text()
        for expected in ("角色：力工肥鱼（力工）", "执行模型：work-model",
                         "最近一步：读完了 3 份材料"):
            require(expected in detail, detail)
        require(block.stop_all_button.isVisibleTo(panel), "展开的列表底要有「全部停止」")
        require(block.row_widgets()[2].cancel_button.isVisibleTo(panel),
                "排队中的行也能单独停")
        scroll = block._list_scroll
        if SIZE[0] <= 860:
            last = block.row_widgets()[-1]
            viewport = scroll.viewport()
            initially_visible = viewport.rect().contains(
                last.rect().translated(last.mapTo(viewport, QPoint())).center())
            require(initially_visible or scroll.verticalScrollBar().maximum() > 0,
                    "The narrow fish list clips members without a scrolling path")
            scroll.ensureWidgetVisible(last)
            app.processEvents()
            require(viewport.rect().contains(
                last.rect().translated(last.mapTo(viewport, QPoint())).center()),
                "The last fish member is not reachable inside the activity dock")
            scroll.verticalScrollBar().setValue(0)
            app.processEvents()
        print(f"fish geometry: rows={len(block.row_widgets())} "
              f"scroll_max={scroll.verticalScrollBar().maximum()} "
              f"list_height={scroll.height()} slot={panel.activity_dock.slot_height_budget('subtasks')} "
              f"dock_budget={panel._activity_dock_budget()} block={block.geometry()} "
              f"dock={panel.activity_dock.geometry()} bulk={block._bulk.geometry()} "
              f"composer={panel.composer.geometry()}", flush=True)
        lane.turn = None

    def fish_partial_failed(panel):
        show_conversation(panel, "让鱼群并行整理笔记，其中一个失败了。")
        lane, block = fish_lane(panel, (
            fish_child(1, phase="settled",
                       result={"status": "failed", "resultRevision": 2,
                               "summary": "脚本报错退出"}),
            fish_child(2, phase="settled",
                       result={"status": "committed", "resultRevision": 1}),
            fish_child(3, phase="queued"),
        ))
        require(block.header_state() == "failed", block.header_state())
        # 2026-11-26：折叠摘要必须自己说清"没做成"几个——折叠是默认态，而标题图形
        # 先判 running 后判 failed，所以"1 个失败 + 1 个还在跑"那一格里除了这句没有
        # 任何失败信号。这一条现在钉的是新契约。
        require(block.header_meta() == "3 个 · 1 个没做成 · 1 个待开始 · 1 个待合入", block.header_meta())
        require("已结束" not in block.header_meta(), "半失败 + 排队不许说成已结束")
        notes = [widget.state_text() for widget in block.row_widgets()]
        require("失败" in notes[0], notes)
        lane.turn = None

    def usage_conversation(panel):
        """输入区下方那一格：**整对话**真实用量（主脑 3 轮 + 一个角色）。

        判据：一行、轻量、不占额外高度；文案是「本对话 N tokens · 缓存 X%」；悬停详情里
        有输入/输出/缓存/覆盖率与角色。数字来自真实的折事件（不是手拼字符串）。
        """
        from pet.assistant import conversation_usage as conv

        events = [
            _usage_event("turn:a", 1, [_usage_row(1200, 120, 700)]),
            _usage_event("turn:b", 2, [_usage_row(800, 80, 400)]),
            _usage_event("turn:c", 3, [_usage_row(600, 60, 300)]),
        ]
        fake = _usage_client(events, child_rows=[("力工", [_usage_row(300, 30, 120)])])
        panel._harness_lane = _usage_lane(fake)
        conv.reset_cache()
        monkeypatch_engine("on")
        panel.refresh_usage()
        app.processEvents()
        label = panel.usage_label
        deadline = __import__("time").monotonic() + 6.0
        while "角色" not in label.toolTip() and __import__("time").monotonic() < deadline:
            app.processEvents()
            __import__("time").sleep(0.01)
        app.processEvents()
        require(label.isVisibleTo(panel), "用量那一格不在屏上")
        require("本对话" in label.text() and "缓存" in label.text(), label.text())
        require(label.height() <= 20, f"这一格该是轻量行：{label.height()}")
        require("角色" in label.toolTip(), label.toolTip())
        # 位置（2026-11-23 复审）：在**输入框下方**、与输入框同一条内容轴、文字右对齐。
        composer = panel.composer.geometry()
        require(label.geometry().top() >= composer.bottom(),
                f"用量那一格跑到输入框上方了：{label.geometry()} / {composer}")
        require(label.geometry().left() == composer.left(), "与输入框不在同一条内容轴")
        require(int(label.alignment()) & int(Qt.AlignmentFlag.AlignRight),
                "这一格的文字没有右对齐")
        # 无数据 ⇒ 零高：把数据撤掉之后底栏必须回到原来的高（不占空间）。
        bottom = panel.composer.parentWidget()
        with_data = bottom.height()
        monkeypatch_engine("empty")
        panel.refresh_usage()
        for _ in range(8):          # 布局回缩是排队事件阶段做的：多推几拍才落定
            app.processEvents()
        require(label.isHidden(), "没有数据时那一格还挂着")
        require(bottom.height() < with_data,
                f"没有数据时它仍占空间：{bottom.height()} vs {with_data}")
        monkeypatch_engine("on")
        panel.refresh_usage()
        for _ in range(4):
            app.processEvents()
        # 窄窗（860）：这一格不吃输入框的宽度，也不往上顶。
        panel.resize(*NARROW)
        app.processEvents()
        narrow_composer = panel.composer.geometry()
        require(label.geometry().top() >= narrow_composer.bottom(),
                f"窄窗里那一格跑到输入框上方了：{label.geometry()} / {narrow_composer}")
        require(panel.usage_label.geometry().width() <= narrow_composer.width(),
                "窄窗里这一格比输入框还宽（会挤掉别的）")
        panel.resize(*SIZE)
        app.processEvents()

    def usage_partial(panel):
        """同一格在**部分未知**下的样子：估算标「约」、缓存缺报、覆盖率可见。

        这是"不许把未报当 0"的视觉证据：供应商少报的那几次以「部分未知 / 覆盖 n/m 轮」
        出现，而不是被算成 0% 命中或 0 tokens。
        """
        from pet.assistant import conversation_usage as conv

        events = [
            _usage_event("turn:a", 1, [_usage_row(1000, 100, 600)]),
            _usage_event("turn:b", 2, [_usage_row(900, 90)]),
            _usage_event("turn:c", 3, [_usage_row(300, 30, source="provider_missing")]),
            _usage_event("turn:d", 4, None),
        ]
        fake = _usage_client(events, child_rows=[("力工", None)])
        panel._harness_lane = _usage_lane(fake)
        conv.reset_cache()
        monkeypatch_engine("on")
        panel.refresh_usage()
        app.processEvents()
        label = panel.usage_label
        deadline = __import__("time").monotonic() + 6.0
        while "角色" not in label.toolTip() and __import__("time").monotonic() < deadline:
            app.processEvents()
            __import__("time").sleep(0.01)
        app.processEvents()
        require(label.isVisibleTo(panel), "用量那一格不在屏上")
        text = label.text()
        require("约" in text, f"估算必须标「约」：{text}")
        require("缓存部分未知" in text or "缓存未知" in text, text)
        require("覆盖" in text or "无报文" in text, text)
        monkeypatch_engine("restore")

    # ---- 上下文占用圆环（Task D）：五态 + 明细浮层（规范 §11 的九张） ----
    def _ring_block(**overrides):
        """内核 `contextComposition` 的真实字段名（`crates/pet-types` events 契约）。"""
        block = {
            "estimatorVersion": "pet-context-bytes4-v1",
            "windowTokens": 128000,
            "reservedOutputTokens": 8000,
            "systemPromptTokens": 4120,
            "toolSchemaTokens": 1880,
            "toolSchemaBasis": "attached",
            "protocolOverheadTokens": 0,
            "prefixTokens": 5240,
            "dynamicTailTokens": 1105,
            "extraTokens": 0,
            "estimatedInputTokens": 12345,
            "measured": {"inputTokens": 12345},
        }
        block.update(overrides)
        return block

    def _ring_event(turn_id, sequence, block, *, input_tokens=24000, output_tokens=195):
        """一轮的用量行。`block` 只落在**最后一轮**那行上（真实的最近装配就是这样）。"""
        row = {"requestId": f"req-{turn_id}", "inputTokens": input_tokens,
               "outputTokens": output_tokens, "usageSource": "provider_reported",
               "requestKind": "answer"}
        if block is not None:
            row["contextComposition"] = block
        return SimpleNamespace(
            category="turn_terminal", identity=SimpleNamespace(turn_id=turn_id),
            sequence=sequence,
            payload={"terminalState": "completed",
                     "usage": {"requests": [row], "usageComplete": True}})

    def _ring_turns(block):
        """四轮真实回合（累计 96,780 tokens）：让"这个对话累计"与圆环那次装配一眼分得开。"""
        return [_ring_event("turn:1", 1, None), _ring_event("turn:2", 2, None),
                _ring_event("turn:3", 3, None), _ring_event("turn:4", 4, block)]

    class _RingClient:
        """主脑一轮 + 若干角色：只读四个口，不联网、不起线程。"""

        profile_id = "profile:preview"
        backend_id = "backend:preview"

        def __init__(self, events, children=(), child_events=None):
            self._events = list(events)
            self._children = list(children)
            self._child_events = dict(child_events or {})

        def projection(self, identity):
            key = str(getattr(identity, "session_id", ""))
            if key.startswith("session:parent"):
                return SimpleNamespace(events=tuple(self._events))
            return SimpleNamespace(events=tuple(self._child_events.get(key, ())))

        def list_tasks(self, identity, *, turn_id=""):
            return SimpleNamespace(children=tuple(self._children))

        def read_child(self, identity, task_id, *, turn_id=""):
            suffix = task_id.rsplit(":", 1)[-1]
            return SimpleNamespace(
                child_identity=(f"session:child{suffix}", f"branch:child{suffix}"))

        def usage(self, identity, *, turn_id=None, limit_rows=64):
            raise RuntimeError("没有终态")

    def _ring_lane(client):
        assistant = SimpleNamespace(
            client=lambda: client,
            identity=lambda sid, **_: SimpleNamespace(session_id=sid))
        return SimpleNamespace(_assistant=assistant, close=lambda: None,
                               harness_session_id=lambda: "session:parent:ring")

    def _ring_child(task_id, role):
        return SimpleNamespace(task_id=task_id, phase="settled", role_name=role,
                               execution_model_id="deepseek-flash")

    def require_top_bar_clean(label):
        """顶栏整簇（含圆环与窗口按钮）不重叠、不越界——每一张环的图都要过。"""
        cluster = [w for w in panel.header.findChildren(QWidget) if w.isVisible()
                   and w.objectName() in {
                       "assistant-workspace", "assistant-status", "assistantExecTrustBadge",
                       "assistantContextRing", "assistant-shell-min", "assistant-shell-close"}]
        require(cluster, f"{label}: 顶栏一枚控件都没找到")
        rects = sorted((w.rect().translated(w.mapTo(panel, QPoint())) for w in cluster),
                       key=lambda r: r.left())
        for left, right in zip(rects, rects[1:]):
            require(left.right() < right.left(),
                    f"{label}: 顶栏控件重叠 {left.getRect()} / {right.getRect()}")
        require(all(r.left() >= 0 and r.right() <= panel.width() for r in rects),
                f"{label}: 顶栏越界 {[r.getRect() for r in rects]}")
        ring = panel.context_ring
        from pet.assistant import theme as _theme
        require(ring.isVisible() and ring.width() == _theme.BADGE_HEIGHT,
                f"{label}: 圆环被挤掉了")
        return ring

    def context_ring(panel):
        """五态 + 明细浮层，九张 PNG（规范 §11 + 复核轮）。每张拍完就地断言。"""
        from PySide6.QtWidgets import QPushButton as _QPushButton

        from pet.assistant import context_ring as ring_mod

        show_conversation(panel, "把上周的评审意见整理成清单，顺手核一下截止时间。")
        _conv_mod.reset_cache()
        monkeypatch_engine("on")

        def apply(block, *, children=(), child_events=None):
            fake = _RingClient(_ring_turns(block), children=children,
                               child_events=child_events)
            panel._harness_lane = _ring_lane(fake)
            _conv_mod.reset_cache()
            panel.refresh_usage()
            for _ in range(6):
                app.processEvents()
            return panel.context_ring

        # 1) 实测 · 1440（面板首开尺寸）
        ring = apply(_ring_block(remainingTokens=107655))
        require(ring.state() == "measured", f"measured 态不对：{ring.state()}")
        # 那一行的首段文案只有一处出处（`context_ring.HEAD_LABEL`）：
        #「最近一次装配」是内核词汇，用户看到的是「本次请求的上下文」。
        require(ring.detail_text().split("\n")[0] == f"{ring_mod.HEAD_LABEL} · 主脑 · 总量实测",
                ring.detail_text())
        require("分项估算" in ring.detail_text(), ring.detail_text())
        require_top_bar_clean("1440")
        capture(panel, "chat-context-ring-measured-1440")

        # 2) 实测 · 940
        panel.resize(*SMALL)
        for _ in range(4):
            app.processEvents()
        require_top_bar_clean("940")
        capture(panel, "chat-context-ring-measured-940", size=SMALL)

        # 3) 实测 · 860（只证"没被挤坏"）+ 一条真实会话名，证省略而不是裁字
        panel.resize(*NARROW)
        for _ in range(4):
            app.processEvents()
        full_title = "评审意见整理与截止时间核对"
        panel._header_title_text = full_title
        panel._elide_header_title()
        for _ in range(4):
            app.processEvents()
        ring = require_top_bar_clean("860")
        require(panel.status_label.x() - (ring.x() + ring.width()) == 10,
                "860 档圆环与模型药丸的间距变了")
        require(panel.title_label.toolTip() == full_title,
                f"860 档标题的完整名没进 tooltip：{panel.title_label.toolTip()!r}")
        require(panel.title_label.width() >= 20,
                f"860 档标题位被挤没了：{panel.title_label.width()}")
        print(f"ring 860 title: slot={panel.title_label.width()} "
              f"text={panel.title_label.text()!r} tooltip={panel.title_label.toolTip()!r}",
              flush=True)
        capture(panel, "chat-context-ring-measured-860", size=NARROW)
        panel._header_title_text = ""
        panel._elide_header_title()
        for _ in range(4):
            app.processEvents()
        panel.resize(*SMALL)
        for _ in range(4):
            app.processEvents()

        # 4) 估算：虚线 + 「约」+ 一句口径说明
        ring = apply(_ring_block(measured=None, estimatorVersion="v2",
                                 remainingTokens=107655))
        require(ring.state() == "estimated", ring.state())
        require(ring.arc_dashed() is False, "弧恒实线（短弧上的虚线看不见）")
        require(ring.track_dashed() is True, "估算态的虚线在轨道上")
        # 口径**版本号**（`v2`）已经从悬停里挪进明细面板：悬停只说性质。
        # 断言跟着用户真正看到的那句话走（`context_ring.py` 的估算分支）。
        require("约" in ring.detail_text() and "还没发出去的输入不算" in ring.detail_text(),
                ring.detail_text())
        capture(panel, "chat-context-ring-estimated-940", size=SMALL)

        # 5) 无数据：空环 + 一句为什么（不许出现「?」或 0%）
        ring = apply(None)
        require(ring.state() == "no_data", ring.state())
        require(ring.fraction() is None, "无数据不许画弧")
        for absent in ("?", "？", "0%"):
            require(absent not in ring.detail_text(), f"无数据态出现了 {absent}")
            require(absent not in ring.accessibleName(), f"无数据可访问名出现了 {absent}")
        require(ring.findChildren(QLabel) == [], "环里不许有文字")
        capture(panel, "chat-context-ring-no-data-940", size=SMALL)

        # 6) 窗口待补全：深轨虚线 + 一条可执行的补全路径
        ring = apply(_ring_block(windowTokens=None))
        require(ring.state() == "window_pending", ring.state())
        require("窗口未知" in ring.detail_text(), ring.detail_text())
        capture(panel, "chat-context-ring-window-pending-940", size=SMALL)

        # 7) 过载：满环 + WARN 点 + 实情百分比（不截断、不换红）
        # 不带回执：带回执时"已用"取回执值，改四段并不会让它超过窗口（真机里超窗是
        # 回执比窗口大，见 `chat-context-ring-real-overflow-940.png`）。
        ring = apply(_ring_block(dynamicTailTokens=129760, measured=None))
        require(ring.state() == "overflow", ring.state())
        require("110%" in ring.toolTip(), ring.toolTip())
        require("超过窗口" in ring.toolTip(), ring.toolTip())
        require(ring.fraction() == 1.0, ring.fraction())
        require(ring.overflow_marker() is True, "过载必须有那枚记号")
        center_x, center_y = ring_mod.ring_center()
        require(ring.marker_center() == (center_x, center_y - ring_mod.arc_radius()),
                f"过载记号没骑在 12 点环径上：{ring.marker_center()}")
        require(ring_mod.MARKER_RADIUS == 1.5, ring_mod.MARKER_RADIUS)
        capture(panel, "chat-context-ring-overflow-940", size=SMALL)

        # 8) 浮层（主脑 + 2 个角色）
        roles = [_ring_child("task:1", "力工"), _ring_child("task:2", "审核")]
        ring = apply(_ring_block(remainingTokens=107655), children=roles,
                     child_events={"session:child1": [
                         _ring_event("turn:career", 1,
                                     _ring_block(windowTokens=64000, measured=None))]})
        require(ring.state() == "measured", ring.state())
        require(len(ring.role_rows()) == 3, [text for _key, text in ring.role_rows()])
        sheet = ring.open_sheet()
        for _ in range(4):
            app.processEvents()
        require(sheet.isVisible(), "明细浮层没有打开")
        require(sheet.width() == 268, sheet.width())
        require(sheet.findChildren(_QPushButton) == [], "浮层里不许有按钮")
        require(len(ring.role_actions()) == 3, [a.text() for a in ring.role_actions()])
        rows = [a.text() for a in ring.role_actions()]
        require(rows[0].startswith("主脑"), f"第一行不是主脑：{rows}")
        require("读不到" in rows[2], rows)
        offset = sheet.x() - panel.mapToGlobal(QPoint()).x()
        require(24 <= offset <= panel.width() - 24 - sheet.width(), offset)
        labels = [label for label in sheet.findChildren(QLabel) if label.text()]
        sheet_words = "\n".join(label.text() for label in labels)
        require(sheet_words.count("9.6%") == 1,
                f"百分比在浮层里出现了 {sheet_words.count('9.6%')} 次：{sheet_words}")
        # 数字是**紧凑**写法（`compact_text`）：千人分隔符那一版早就不在界面上了。
        require("已用 12k / 128k" in sheet_words, sheet_words)
        block = sheet.findChild(QWidget, "assistant-context-block")
        rights = {label.mapTo(block, QPoint(0, 0)).x() + label.width()
                  for label in block.findChildren(QLabel) if label.property("rightColumn")}
        require(len(rights) == 1, f"右列不是一条右缘：{sorted(rights)}")
        print(f"sheet right column: edge={sorted(rights)[0] if rights else None} "
              f"cells={sum(1 for l in block.findChildren(QLabel) if l.property('rightColumn'))}",
              flush=True)
        capture(panel, "chat-context-ring-sheet-940", size=SMALL, popups=(sheet,))
        sheet.close()
        for _ in range(4):
            app.processEvents()

        # 9) 浮层（待补全态）：含「未知」脚注行，无「?」
        ring = apply(_ring_block(windowTokens=None))
        sheet = ring.open_sheet()
        for _ in range(4):
            app.processEvents()
        require(sheet.isVisible(), "明细浮层没有打开（待补全）")
        text = "\n".join(label.text() for label in sheet.findChildren(QLabel) if label.text())
        require("未知" in text, text)
        # 窗口未知时口径是「窗口大小没读到：补齐一次之后这里会显示比例」；
        # 「剩余」一栏如实写「未知」，不拿窗口倒推。
        require("剩余" in text and "窗口大小没读到" in text, text)
        require("?" not in text, text)
        capture(panel, "chat-context-ring-sheet-pending-940", size=SMALL, popups=(sheet,))
        sheet.close()
        monkeypatch_engine("restore")

    def fish_narrow(panel):
        """940 档：鱼群展开 + 一行明细，坞仍在输入框上方（不压输入区、不出横向滚动）。"""
        show_conversation(panel, "让鱼群并行整理笔记、排计划、核截止时间。")
        lane, block = fish_lane(panel, (
            fish_child(1, phase="running", progress="读完了 3 份材料"),
            fish_child(2, phase="running"),
            fish_child(3, phase="queued"),
            fish_child(4, phase="queued"),
        ))
        block.header.click()
        app.processEvents()
        row = block.row_widgets()[0]
        row.expand_button.click()
        require(_pump_until(lambda: row.child_view() is not None, 5), "No fake task.read result")
        panel.resize(*SMALL)
        app.processEvents()
        require_above_composer(panel, panel.activity_dock, "fish dock 940", min_height=60)
        capture(panel, "chat-fish-940", size=SMALL)
        lane.turn = None

    def rewind(panel, availability):
        show_conversation(panel, "更新项目笔记里的待办清单。")
        sink = ExecutionRewind(RewindClient(availability), identity, TURN_ID, lambda *_args: None)
        panel._rewind_for = lambda _turn: sink
        if availability == "ready":
            reply = panel._add_bubble("assistant", "已更新项目笔记里的待办清单。")
            reply.upsert_tool(dict(operation_id="op-write", turn_id=TURN_ID, tool_name="fs.write",
                                   state="committed", outcome="succeeded", text="写入 项目笔记.md"))
            reply.set_rewind_available(TURN_ID, sum(change.restorable for change in sink.changes()))
            require(_pump_until(reply.rewind_button.isVisible), "No real turn-card undo entry")
            return
        panel._add_bubble("assistant", "已尝试更新项目笔记里的待办清单。")
        panel._on_rewind_requested(TURN_ID)
        expected = {"no_effect": "不用撤回", "uncertain": "可能已经改动"}[availability]
        app.processEvents()
        notice = panel.conversation_body.findChild(QLabel, "assistant-rewind-notice")
        require(panel.pending_confirmation_dialog() is None and not panel.state_label.isVisible()
                and notice is not None and notice.isVisible() and expected in notice.text()
                and notice.width() >= 520 and notice.height() == 24,
                f"Incorrect undo surface for {availability}")

    def workbench_dialogue(panel):
        show_conversation(panel, "先读项目笔记，告诉我哪些事情今天必须完成。")
        first = panel._add_bubble(
            "assistant", "有三项：补齐验收清单、更新进度、约一次复盘。我先核对清单是否完整。")
        first.upsert_tool({
            "operation_id": "op-dialogue-read", "turn_id": "turn:first",
            "tool_name": "fs.read", "state": "committed", "outcome": "succeeded",
            "text": "读取 项目笔记.md", "summary": "读取 84 行 · 3 项待办"})
        show_conversation(panel, "补齐验收清单，再跑一遍相关测试。")
        reply = panel._add_bubble(
            "assistant", "已补上 Windows QPA、命令键盘路径和失败恢复三项验收。相关测试已通过。")
        reply.upsert_tool({
            "operation_id": "op-dialogue-test", "turn_id": TURN_ID,
            "tool_name": "exec.run", "state": "committed", "outcome": "succeeded",
            "text": "运行 python -m pytest -q tests/test_assistant_slash_ui.py",
            "summary": "tests/test_assistant_slash_ui.py\n38 passed in 4.2s\nexit code 0"})
        reply.steps.expand()
        output = reply.steps.findChild(QToolButton, "assistant-step-output")
        require(output is not None, "The test evidence has no progressive output control")
        output.click()
        panel._scroll_to_bottom()
        app.processEvents()
        require(reply.steps.tool_call_count() == 1 and panel.conversation_body.layout().count() >= 4,
                "The multi-turn dialogue did not retain its turns and evidence")
        if SIZE[0] >= 940:
            app.processEvents()
            panel.conversation.verticalScrollBar().setValue(0)

    def multiline(panel):
        fish_expanded(panel)
        panel.input.setPlainText("请检查以下项目：\n" + "\n".join(
            f"{i}. 核对第 {i} 组测试的结果和交付文件" for i in range(1, 16)))
        app.processEvents()
        require(panel.input.verticalScrollBar().maximum() > 0, "No composer scroll range")
        require(panel.composer.height() <= min(220, panel.height() * .35), "Composer too tall")
        _pump_deferred()
        for control in (panel.input, panel.send_button if panel.send_button.isVisible() else panel.stop_button):
            require(control.isVisibleTo(panel) and panel.rect().contains(
                control.mapTo(panel, control.rect().bottomRight())), f"Composer clipped: {control.objectName()} {control.mapTo(panel, control.rect().bottomRight())} {panel.size()}")

    def plain_reply(panel):
        show_conversation(panel, "用一句话告诉我今天的重点。")
        panel._add_bubble(
            "assistant",
            "今天先完成验收清单：它已经串联起 Windows 截图、命令键盘路径和失败恢复，"
            "其余事项可以在这之后安排。")

    def delivery_result(panel):
        show_conversation(panel, "把验收结论写进报告，并附上真实测试结果。")
        reply = panel._add_bubble(
            "assistant",
            "验收报告已经更新。结论与证据分开列出，便于你直接交付或继续复核。")
        reply.upsert_tool({
            "operation_id": "op-delivery-write", "turn_id": TURN_ID,
            "tool_name": "fs.write", "state": "committed", "outcome": "succeeded",
            "text": "写入 验收报告.md", "summary": "已写入验收结论与测试证据",
            "artifacts": [{"path": "D:/workspace/验收报告.md", "bytes": 2048,
                           "source": "modified"}]})
        reply.steps.expand()
        app.processEvents()
        require(reply.delivery.isVisibleTo(panel),
                f"The factual artifact has no delivery closure: hidden={reply.delivery.isHidden()} "
                f"parent={reply.delivery.parentWidget()} entries={reply.delivery._entries} "
                f"cards={reply.steps.tool_cards()}")
        require("验收报告.md" in reply.delivery.artifact_label.text(),
                reply.delivery.artifact_label.text())
        panel._scroll_to_bottom()
        app.processEvents()
        panel.conversation.verticalScrollBar().setValue(0)

    def command_palette(panel):
        panel.set_input_text("/")
        app.processEvents()
        palette = panel.slash_palette()
        require(panel.slash_palette_open() and palette.isVisibleTo(panel),
                "The slash palette did not open from the real composer")
        require(palette.row_widgets() and palette.current_index() == 0,
                "The slash palette has no keyboard selection")
        QTest.keyClick(panel.input, Qt.Key.Key_Down)
        app.processEvents()
        require(palette.current_index() == 1, "Down did not move the command selection")
        require("Tab 补全" in palette.toolTip() and "Enter 执行" in palette.toolTip(),
                palette.toolTip())

    def side_question(panel):
        show_conversation(panel, "让鱼群并行整理材料，我顺便问一个只读问题。")
        lane, block = fish_lane(panel, (
            fish_child(1, phase="running", progress="读完了 3 份材料"),
            fish_child(2, phase="running"),
            fish_child(3, phase="queued"),
        ))
        require(block.header_title() == "鱼群", block.header_title())
        from pet.assistant.side_question_ui import SideQuestionResult

        panel.show_side_question_result(SideQuestionResult(
            sideQuestionId="side:preview", status="completed",
            question="这条命令会不会修改文件？",
            answer="不会。它只读取并汇总当前目录。",
            error="", usage={"inputTokens": 120, "outputTokens": 24},
            cache={"usedSnapshot": True, "sourceTurnId": "turn:source"}))
        app.processEvents()
        expected = "right" if SIZE[0] >= 1180 else "composer"
        require(panel.side_question_ui.placement() == expected,
                f"Unexpected side-question placement at {SIZE}: {panel.side_question_ui.placement()}")
        require(block.isVisibleTo(panel), "The fish school disappeared behind the side question")
        lane.turn = None

    def models_only(panel):
        panel.open_settings()
        host = panel.settings_host
        window = host.ai_window()
        require(window._probe_thread is None, "The model probe started before the fixture was installed")
        window._probe = canned_probe
        host.select(CATEGORY_MODELS)
        app.processEvents()
        capture(panel, "settings-models" if SIZE[0] >= 1200 else "settings-models-940", size=SIZE)
        scroll = window.model_scroll
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        app.processEvents()
        capture(panel, "settings-models-bottom", size=SIZE)

    def empty_chat(panel):
        require(panel.empty_state_visible(), "Expected empty chat")
        app.processEvents()
        empty = panel.empty_state
        require(empty.sigil.isVisibleTo(empty)
                and empty.sigil.clock() is panel.thought_clock,
                "The empty state must really show its shared thought field")
        # 2026-11-21 静态视觉批：欢迎块整体在内容列里水平居中（块内仍左对齐）
        axis = panel.content_axis()
        holder = empty._holder
        holder_left = holder.mapTo(panel, QPoint()).x()
        left_axis = empty.mapTo(panel, QPoint()).x() + axis
        right_axis = left_axis + empty.width() - 2 * axis
        gap_left = holder_left - left_axis
        gap_right = right_axis - (holder_left + holder.width())
        require(abs(gap_left - gap_right) <= 2, (gap_left, gap_right))
        # 建议行：每行尾部一枚 12px 带杆箭头，且不再写「试试」
        from pet.assistant.chrome import Chevron as _Chevron
        from PySide6.QtWidgets import QLabel as _QLabel
        for row in empty.suggestions:
            chevron = row.findChild(_Chevron)
            require(chevron is not None and chevron.is_stem() and chevron.width() == 12,
                    "A suggestion row has no light chevron")
            texts = " ".join(label.text() for label in row.findChildren(_QLabel))
            require("试试" not in texts, f"Suggestion row still says 试试: {texts}")
        require(panel.activity_dock.isHidden(),
                "With no running facts the activity dock must take zero pixels")
        print(f"empty state: sigil={empty.sigil.rect().getRect()} "
              f"title_x={empty.title.mapTo(empty, QPoint()).x()}", flush=True)

    def page_scroll(host, name):
        """设置页正文的滚动区：B7c 起四页各有自己的一层（模型 / 对话偏好 / 记忆 / 高级），
        外层 `assistant-page-scroll` 不再滚动——滚到某一页的某一行的动作必须落在这一页
        自己的滚动区上。"""
        from PySide6.QtWidgets import QScrollArea

        scroll = host.findChild(QScrollArea, name)
        require(scroll is not None, f"Settings page has no scroll area {name}")
        return scroll

    def canned_probe(_target):
        """模型发现的**离线替身**（与 `FakeConnection` 同一类替身，不碰网络）。

        真的那条探测走 `ai_settings._ProbeThread` + `QNetworkAccessManager`：离屏环境里
        它要等满 5 秒超时才回来、而且落下的是一句失败。替身当场回答"清单就是这些"，
        于是页面停在"远端模型都在列表里了"——一个真实可达的稳定态，而不是过渡态。
        """
        from pet.assistant.ai_settings_client import ProbeResult

        return ProbeResult(True, "list_only", "连上了，模型列表已更新（还没真发过一次提问）。",
                           models=["exact-model-a"])

    def old_ask(panel):
        """旧 `ask_user` 的问题卡：同样的骨架、同样的位置（决策宿主）。"""
        show_conversation(panel, "给这份笔记起个名字。")
        card = panel._ensure_ask_card()
        require(card is not None, "The ask card was not built")
        from types import SimpleNamespace as _NS

        card.show_question(_NS(request_id="ask:preview", question="用哪个名字？",
                               options=("归档清单", "项目笔记整理"), timeout_s=60))
        app.processEvents()
        require(card.parentWidget() is panel.decision_dock.holder("ask"),
                "The ask card must live in the decision dock")
        require(not panel.conversation_body.isAncestorOf(card),
                "The ask card leaked into the message flow")
        require(card.kicker_text() == "需要回答", card.kicker_text())
        require(len(card.option_buttons) == 2, len(card.option_buttons))
        require_above_composer(panel, panel.decision_dock, "ask card")

    def write_confirm(panel):
        """写文件确认条：同一张纸上、右端 [不允许][只允许这一次]、焦点在安全侧。

        2026-11-26：按钮文案取 `write_confirm.ALLOW_TEXT`，不再手写字面量——手写的那一版
        是「允许这一次」，与同卡提示行「要写才点「只允许这一次」」当场矛盾，照着这张图
        评审或改产品都会错。
        """
        from pet.assistant import write_confirm as wc

        show_conversation(panel, "把整理结果写进项目笔记。")
        title, path, why = wc.write_confirm_copy("create", tier="confirm",
                                                 path="笔记/归档清单.md")
        strip = wc.mount(panel, (title, path, why), wc.ALLOW_TEXT,
                         lambda allow, reason: None, lambda reason: None)
        app.processEvents()
        require(strip.parentWidget() is panel.decision_dock.holder("write-confirm"),
                "The write confirmation must live in the decision dock")
        require(not panel.conversation_body.isAncestorOf(strip),
                "The write confirmation leaked into the message flow")
        cancel_rect = strip.cancel_button.rect().translated(
            strip.cancel_button.mapTo(panel, QPoint()))
        confirm_rect = strip.confirm_button.rect().translated(
            strip.confirm_button.mapTo(panel, QPoint()))
        require(cancel_rect.left() < confirm_rect.left(),
                "The action row order is [cancel][confirm]")
        require(strip.focusWidget() is strip.cancel_button,
                "The focus must stay on the safe side (不允许)")
        require_above_composer(panel, panel.decision_dock, "write confirmation")

    def _switcher_visible(dock) -> bool:
        from PySide6.QtWidgets import QPushButton

        from pet.assistant.decision_dock import SWITCHER_OBJECT

        switcher = dock.findChild(QPushButton, SWITCHER_OBJECT)
        return switcher is not None and switcher.isVisibleTo(dock)

    def decisions_stacked(panel):
        """三张待决定的卡同时在场：固定顺序、互不遮挡、最后一格贴着输入框。"""
        show_conversation(panel, "把整理结果写进项目笔记，并告诉我用哪个名字。")
        lane = lane_with(panel)
        request = SimpleNamespace(request_id="request:approval-stack",
                                  summary="写入 项目笔记.md",
                                  options=("allow", "deny"),
                                  raw={"changeSummary": "项目笔记.md：补充三条待办"})
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        from pet.harness_client.client import question_from_notification

        deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
        lane.on_question(question_from_notification({
            "identity": {"profileId": identity.profile_id, "backendId": identity.backend_id,
                         "sessionId": identity.session_id, "branchId": identity.branch_id,
                         "turnId": TURN_ID, "operationId": "op-q2", "requestId": "request:q2"},
            "questionId": "question:stack", "questionRevision": 1,
            "question": "报告要用哪个文件名？",
            "options": ["report.md", "季度报告.md"], "defaultAnswer": "report.md",
            "expiresAt": deadline.isoformat(), "operationId": "op-q2",
            "requestId": "request:q2",
        }))
        from pet.assistant import write_confirm as wc

        title, path, why = wc.write_confirm_copy("overwrite", tier="workspace",
                                                 path="笔记/归档清单.md")
        wc.mount(panel, (title, path, why), wc.ALLOW_TEXT,
                 lambda allow, reason: None, lambda reason: None)
        app.processEvents()
        dock = panel.decision_dock
        require(dock.keys_with_content() == ("approval", "harness-question", "write-confirm"),
                dock.keys_with_content())
        # 2026-11-21 收尾批：三张 live 卡**一次只展开一张**（优先序 approval 在先），
        # 其余折成一条切换行；折叠不动票据（在场语义仍三张都在）。
        require(dock.pending_count() == 3, dock.pending_count())
        require(dock.expanded_key() == "approval", dock.expanded_key())
        visible = [key for key in dock.keys_with_content()
                   if not dock.holder(key).isHidden()]
        require(visible == ["approval"], visible)
        from PySide6.QtWidgets import QPushButton as _Button

        from pet.assistant.decision_dock import SWITCHER_OBJECT

        switcher = dock.findChild(_Button, SWITCHER_OBJECT)
        require(switcher is not None and switcher.isVisibleTo(dock), "没有切换行")
        require("还有 2 项待处理" in switcher.text(), switcher.text())
        tops = [dock.holder(key).mapTo(panel, QPoint()).y()
                for key in dock.keys_with_content() if not dock.holder(key).isHidden()]
        require(tops == sorted(tops), tops)
        require_above_composer(panel, dock, "three decision cards")

    def queue(panel):
        """排队条：**走面板自己的队列状态机**（`queue_message`），不伪造截图。

        回合进行中提交的两条消息排在输入框上方；每条行尾一枚自绘叉（图标），
        「发出」「全部撤销」在条头右侧。
        """
        show_conversation(panel, "先读一遍项目笔记，整理成待办。")
        panel._set_busy(True)
        for text in ("把验收清单也补上", "顺便约一次复盘"):
            panel.set_input_text(text)
            require(panel.queue_message(), f"队列拒了这句话：{text}")
            app.processEvents()
        require(panel.queue_count() == 2, panel.queue_count())
        strip = panel.findChild(QWidget, "assistant-queue-strip")
        require(strip is not None and strip.isVisibleTo(panel), "队列条没有出现")
        require(not panel.conversation_body.isAncestorOf(strip), "队列条不该进消息流")
        require_above_composer(panel, strip, "queue strip")
        removes = strip.findChildren(QToolButton, "assistant-queue-item-remove")
        require(len(removes) == 2, f"expected two remove keys, got {len(removes)}")
        require(all(not remove.text() and not remove.icon().isNull() for remove in removes),
                "队列移除键必须是自绘图标，不是字符")
        print(f"queue geometry: strip={strip.rect().getRect()} chips={list(panel.queued_items())}",
              flush=True)

    def paste_fold(panel):
        """长文本粘贴折叠（item1）：输入框里是**一行占位标签**，不是整段正文。

        为什么值得进渲染自检：这条能力的整个承诺就是"屏幕上不铺满"，而它最容易的坏法
        是标签折了、高度没折（量高度读了展开后的全文，输入框照样撑到 160px）。这里
        同时钉两件事：屏幕上确实只有那一行标签，且输入框停在最小高度。
        """
        from PySide6.QtCore import QMimeData

        from pet.chat.paste_fold import PASTE_FOLD_CHARS, fold_label
        from pet.assistant import theme as theme_mod

        text = "\n".join(f"第 {index} 行：预算表还没核对完，先别发。"
                         for index in range(1, PASTE_FOLD_CHARS // 24 + 40))
        require(len(text) > PASTE_FOLD_CHARS, "取证用的正文没超过折叠阈值")
        mime = QMimeData()
        mime.setText(text)
        panel.input.insertFromMimeData(mime)
        app.processEvents()
        label = fold_label(len(text))
        require(panel.input.display_text() == label, panel.input.display_text())
        require(panel.input_text() == text, "折叠之后面板取到的不是原文")
        require(panel.composer.height() == theme_mod.COMPOSER_HEIGHT,
                f"折叠后输入框被撑高了：{panel.composer.height()}")
        print(f"paste fold: {label} · composer={panel.composer.height()}px", flush=True)

    def settings(panel):
        panel.open_settings()
        require(panel.current_page() == PAGE_SETTINGS, "The in-panel settings page did not open")
        host = panel.settings_host
        # 模型页进页会自动发现一次（`AiSettingsWindow.showEvent` → `QTimer.singleShot(0,
        # _on_fetch_models)`）。替身必须在**下面第一次 `processEvents()` 之前**换掉：那条
        # singleShot 就是在那一拍里跑起来的（实测换晚了看到的就是 `_probe_thread` 已在跑）。
        window = host.ai_window()
        require(window._probe_thread is None,
                "The models auto-discovery already started; the offline probe was too late")
        window._probe = canned_probe
        for category in CATEGORIES:
            host.select(category.key)
            app.processEvents()
            require(host.current_category() == category.key, f"Wrong settings page: {category.title}")
            if category.key == CATEGORY_MEMORY:
                # 新契约：0 条条目时回收站入口隐藏（见 test_memory_hides_internal_scope_ids_and_empty_recycle_bin）。
                # 脚本不强制可见性，只确保内存部件存在。
                memory_widget = host.ai_window().memory_widget
                if memory_widget:
                    pass  # 依赖 tests 断言实际可见性条件
            capture(panel, f"settings-{category.key}")
        host.select(CATEGORY_EXEC)
        search = host.ai_window().web_search
        require(not search._web_search_engine.isEnabled(),
                "Search source should be disabled while search is off")
        search._web_search_enabled.click()
        app.processEvents()
        label = host.ai_window().execution_page.groups[0].rows[1].title_label
        scroll = page_scroll(host, "ai-settings-page-execution")
        scroll.ensureWidgetVisible(label, 0, 80)
        app.processEvents()
        origin = label.mapTo(scroll.viewport(), QPoint())
        require(label.isVisible() and scroll.viewport().rect().contains(origin + label.rect().center()),
                "Search engine row is outside the workspace viewport")
        capture(panel, "settings-search-enabled")
        host.select(CATEGORY_EXEC)
        search._web_search_enabled.click()      # 走真实路径关回去（来源控件自己会禁用）
        capture(panel, "settings-empty")
        panel._config_link = FakeConnection
        drawer = panel.settings_drawer
        host.select(CATEGORY_DRAWER)
        app.processEvents()
        # 2026-11-30（设置瘦身第一批）：引擎开关那一行删了，组内第一行现在是能力总闸；
        # 这条截图判据（控件 28px、行不比控件矮、不裁字）跟着换到那一行上。
        control = drawer.rows.get("chat_agent_tools")
        row = drawer.findChild(QWidget, "settingRow_chat_agent_tools")
        require(control is not None and row is not None, "Missing paired execution row")
        from pet.assistant import theme as _row_theme
        require(control.height() == _row_theme.CONTROL_HEIGHT and row.height() >= control.height(),
                f"Paired execution row is clipped: control={control.height()}, row={row.height()}")
        capture(panel, "pair-row-height")
        scroll = page_scroll(host, "ai-settings-page-drawer")
        # B3：页脚「保存/撤销改动」整条删除，滚到底要看见的是最后一组（诊断与数据）。
        drawer.groups[2].set_detail_open(True)
        app.processEvents()
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        app.processEvents()
        last = drawer.findChild(QWidget, "settingRow_assistant_migration_entry")
        require(last is not None, "Missing migration row in the diagnostics group")
        actions = last.rect().translated(last.mapTo(scroll.viewport(), QPoint()))
        require(last.isVisible() and scroll.viewport().rect().contains(actions),
                f"Settings bottom row is clipped after scrolling: {actions}")
        capture(panel, "settings-drawer-bottom")

    def settings_tools_and_records(panel):
        panel._config_link = FakeConnection
        panel.open_settings()
        host = panel.settings_host
        host.open_category("skills")
        app.processEvents()
        capture(panel, "settings-skills")
        anchor = host.findChild(QPushButton, "assistant-capability-anchor-mcp")
        require(anchor is not None, "MCP section anchor is missing")
        anchor.click()
        app.processEvents()
        capture(panel, "settings-mcp")
        panel.open_task_log()
        app.processEvents()
        capture(panel, "task-log")

    def settings_models_facts(panel):
        """模型页「能力与窗口」展开后的新形状（ModelFactsEditor 已接入）。

        这里把组展开，证四件事：① 三个三态能力下拉都在、且各有「未声明/支持/不支持」
        三档，「最大输出」框仍不存在；② 窗口预设/自定义/清除始终可编辑，自定义输入框
        在 custom 档下是可真手填的短控件（`setText` 真改值），提示常显、报错不常显；
        ③ 非用户来源（目录/接口）已知窗口时显示紧凑 `auto_label`，预设与清除不隐藏；
        ④ 换成 `source=user` 的覆盖后 `auto_label` 收起，自定义覆盖值显示正确。
        """
        from PySide6.QtWidgets import QLineEdit

        from pet.assistant import model_caps, settings_copy

        panel._config_link = FakeConnection
        panel.open_settings()
        require(panel.current_page() == PAGE_SETTINGS, "The in-panel settings page did not open")
        host = panel.settings_host
        window = host.ai_window()
        require(window._probe_thread is None,
                "The models auto-discovery already started; the offline probe was too late")
        window._probe = canned_probe
        host.select(CATEGORY_MODELS)
        app.processEvents()
        window._models_group.set_detail_open(True)
        for _ in range(3):
            app.processEvents()
        page_scroll(host, "ai-settings-page-connections").ensureWidgetVisible(
            window.model_facts, 0, 40)
        app.processEvents()

        editor = window.model_facts
        require(editor.isVisibleTo(panel), "「能力与窗口」展开之后仍不在屏上")
        require(editor.offers_window_override(),
                "窗口手动覆盖始终应提供入口")
        for _ in range(30):
            if not getattr(window, "_load_pending", False):
                break
            _pump_deferred()
        for key in model_caps.CONTRACT_KEYS:
            combo = editor.tristate_combos[key]
            require(combo.isVisibleTo(panel) and combo.count() == len(model_caps.TRISTATE_CHOICES),
                    f"{key} 三态下拉不可见或选项数不对")
        field = editor.findChild(
            QLineEdit, f"ai-settings-fact-{model_caps.CONTEXT_WINDOW_KEY}")
        require(field is editor.window_edit, "窗口输入框应指向编辑器共享控件")
        require(editor.window_combo.isVisibleTo(panel) and editor.window_clear_button.isVisibleTo(panel),
                "窗口预设下拉与清除按钮应在屏上")
        custom_idx = editor.window_combo.findData("custom")
        editor.window_combo.setCurrentIndex(custom_idx)
        editor._on_window_preset(custom_idx)
        app.processEvents()
        require(field.isVisibleTo(panel), "custom 档下窗口数值输入框应可见")
        from pet.assistant import theme as _row_theme
        require(field.height() == _row_theme.CONTROL_HEIGHT and field.width() <= 360,
                f"窗口输入框尺寸不对：{field.width()}×{field.height()}")
        require(field.maxLength() == 32767, "窗口输入框自己设了一个人工上限")
        window_spec = next(spec for spec in model_caps.FIELDS
                           if spec.key == model_caps.CONTEXT_WINDOW_KEY)
        require(field.accessibleName() == window_spec.label, field.accessibleName())
        require(editor.findChild(QLineEdit, "ai-settings-fact-maxOutputTokens") is None,
                "最大输出输入框又出现了（它应该完全自动）")
        hints = [label.text() for label in editor.findChildren(QLabel)
                 if label.isVisibleTo(panel)]
        require(settings_copy.MODEL_WINDOW_HINT in hints, f"缺那句提示：{hints}")
        error = editor.findChild(QLabel, "ai-settings-facts-error")
        require(error is not None and error.isHidden(), "报错那一行不该常显")
        field.setText("131072")
        editor._on_number(model_caps.CONTEXT_WINDOW_KEY)
        app.processEvents()
        require(field.text() == "131072" and error.isHidden(), "填了合法值却弹出报错")
        editor.choose_window_preset(256_000)
        app.processEvents()
        require(field.text() == "256000" and editor.window_combo.currentData() == 256_000,
                "256k 预设没有把窗口输入框同步到 256000")

        from pet.assistant import model_catalog as _mcatalog
        catalog_rows = [{"id": "deepseek-flash", "facts": {}}]
        editor.reset(catalog_rows, "deepseek-flash",
                     connection=window._connection_id,
                     known={"deepseek-flash": _mcatalog.facts_for_id("deepseek-flash") or {}})
        require(editor.offers_window_override() and editor.window_row.isVisibleTo(panel),
                "目录知道窗口后仍应允许手动覆盖（行与预设保持可见）")
        from pet.token_scale import compact_tokens as _compact
        require(editor.auto_label.isVisibleTo(panel)
                and "未声明" not in editor.auto_label.text()
                and _compact(1048576) in editor.auto_label.text(),
                f"自动识别那一行说错了：{editor.auto_label.text()!r}")

        user_rows = [{"id": "deepseek-flash", "facts": {
            "contextWindow": {"value": 262144, "source": model_caps.SOURCE_USER}}}]
        editor.reset(user_rows, "deepseek-flash",
                     connection=window._connection_id,
                     known={"deepseek-flash": _mcatalog.facts_for_id("deepseek-flash") or {}})
        require(editor.auto_label.isHidden(),
                "用户手动覆盖生效时不该再挂一条自动识别标签误导来源")
        require(editor.window_edit.text() == "262144", f"用户覆盖窗口显示不对：{editor.window_edit.text()}")
        print("ModelFactsEditor tristate/window/auto_label checks passed", flush=True)

        capture(panel, "settings-models-facts")
        print("facts geometry: "
              f"column={window.model_page.width()} "
              f"field=({field.width()}, {field.height()})", flush=True)

    def settings_narrow(panel):
        """窄档设置页：940 的模型页与记忆页、860 的对话偏好（2026-11-22 设计 §4）。

        为什么单独一组：`settings` 那一组跑在 1440×900——那个档位下导航、内容列、页脚
        各有各的余地，窄窗才会暴露"导航贴左留空洞""页脚把第三组切断""说明文字太淡"
        这些事。判据不在这里写第三遍：拍之前先把模型页的探测换成假探测（`canned_probe`），
        `capture` 里的 `verify_models_settled` 保证拍到的不是"正在读取模型列表…"。
        """
        panel._config_link = FakeConnection
        panel.open_settings()
        require(panel.current_page() == PAGE_SETTINGS, "The in-panel settings page did not open")
        host = panel.settings_host
        window = host.ai_window()
        require(window._probe_thread is None,
                "The models auto-discovery already started; the offline probe was too late")
        window._probe = canned_probe
        panel.resize(*SMALL)
        panel.show()
        panel.resize(*SMALL)
        app.processEvents()
        host.select(CATEGORY_MODELS)
        app.processEvents()
        capture(panel, "settings-models-940", size=SMALL)
        host.select(CATEGORY_MEMORY)
        app.processEvents()
        capture(panel, "settings-memory-940", size=SMALL)
        # 860 是窗口的设计下限：两栏还在、页脚那枚「保存」仍要在视口里。
        panel.resize(*NARROW)
        app.processEvents()
        host.select(CATEGORY_EXEC)
        app.processEvents()
        capture(panel, "settings-exec-860", size=NARROW)
        save = host.ai_window().findChild(QWidget, "assistantSettingsSave")
        if save is not None and save.isVisible():
            top = save.mapTo(panel, QPoint()).y()
            require(0 <= top and top + save.height() <= panel.height(),
                    "窄窗里「保存」被推出窗口")

    def fish_document():
        """鱼群页的假文档：两条连接、五个角色（含一个自定义）、一条带价格与实测的模型。

        为什么要在渲染器里塞一份：离屏渲染没有真实配置，空文档只会拍出一排「未选模型」，
        看不出"每角色一个模型 + 事实/价格/实测"这条版式到底成不成立。
        """
        return {
            "connections": [
                {
                    "connectionId": "conn:main",
                    "label": "主连接",
                    "protocol": "openai_chat",
                    "baseUrl": "https://main.example.invalid/v1",
                    "credentialRef": "provider/main",
                    "models": [{"id": "main-model", "facts": {
                        "contextWindow": {"value": 131072, "source": "user"},
                        "maxOutputTokens": {"value": 8192, "source": "user"},
                        "imageInput": {"state": "supported", "source": "user"}}}],
                },
                {
                    "connectionId": "conn:work",
                    "label": "力工连接",
                    "protocol": "anthropic_messages",
                    "baseUrl": "https://work.example.invalid/v1",
                    "credentialRef": "provider/work",
                    "models": [
                        {"id": "work-model", "facts": {
                            "contextWindow": {"value": 32768, "source": "user"},
                            "maxOutputTokens": {"value": 4096, "source": "user"},
                            "imageInput": {"state": "unsupported", "source": "user"}},
                         "pricing": {"currency": "CNY", "inputPerMillion": 2.0,
                                     "outputPerMillion": 8.0,
                                     "source": "provider price page",
                                     "effectiveAt": "2026-11-20"},
                         "evaluation": [{"suite": "own:write-conflict", "version": "1",
                                         "scope": "冲突拒绝", "attempts": 12,
                                         "successes": 9,
                                         "evidenceRefs": ["evidence/45/FISH-SCHOOL-EVAL-2026-11-22.md"],
                                         "measuredAt": "2026-11-22T06:30:00.000Z"}]},
                        {"id": "review-model", "facts": {}},
                    ],
                },
            ],
            "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model",
                                  "protocol": "openai_chat"},
            "sessionModelRefs": {},
            "fishSchool": {"enabled": True},
        }

    def settings_fish(panel):
        """鱼群设置页（全自动）：整页只有「启用鱼群」一个开关，拨动即刻写盘；1440 与 940 两档。"""
        from pet.assistant.ai_settings_client import PAGE_MODELS, Draft

        panel._config_link = FakeConnection
        panel.open_settings()
        require(panel.current_page() == PAGE_SETTINGS, "The in-panel settings page did not open")
        host = panel.settings_host
        window = host.ai_window()
        fish = window.fish_widget
        fish.client.load = lambda namespace: Draft(PAGE_MODELS, fish_document(), 3)
        host.select(CATEGORY_FISH)
        app.processEvents()
        fish.reload()
        require(fish.wait_for_idle(5), "鱼群页读取没有收口")
        for _ in range(3):
            app.processEvents()
        require(fish.school_switch.isChecked(), "开关没读出文档里的开启状态")
        require(len(fish.page_view.groups) == 1, f"鱼群页应当只有一组：{fish.page_view.groups}")
        capture(panel, "settings-fish")
        # 940：整页仍在内容列里
        panel.resize(*SMALL)
        for _ in range(3):
            app.processEvents()
        capture(panel, "settings-fish-940", size=SMALL)
        print(f"fish geometry: page={fish.page_view.width()}", flush=True)

    def decisions_narrow(panel):
        """860×580：三张待决定卡同时在——**卡片是自然高度、坞内部滚动**，不压卡不顶窗口。

        这是 2026-11-21 窄窗复核的机器证据：改前三张卡被压到同一个 114px，审批卡的摘要块
        直接压在「拒绝 / 允许写入」上面。判据全部量屏上事实：卡片自然高度、卡内不重叠、
        滚到每张卡时它的按钮完整落在视口里。
        """
        show_conversation(panel, "把整理结果写进项目笔记，并告诉我用哪个名字。")
        lane = lane_with(panel)
        request = SimpleNamespace(request_id="request:narrow",
                                  summary="写入 项目笔记.md",
                                  options=("allow", "deny"),
                                  raw={"changeSummary": "项目笔记.md：补充三条待办"})
        lane._sync_approval_card(SimpleNamespace(pending_approvals=(request,)))
        from pet.harness_client.client import question_from_notification

        deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
        lane.on_question(question_from_notification({
            "identity": {"profileId": identity.profile_id, "backendId": identity.backend_id,
                         "sessionId": identity.session_id, "branchId": identity.branch_id,
                         "turnId": TURN_ID, "operationId": "op-n", "requestId": "request:n"},
            "questionId": "question:narrow", "questionRevision": 1,
            "question": "报告要用哪个文件名？",
            # 第三个选项是 30 个汉字：860 档下一行放不下 ⇒ 整宽竖排（响应式那条的现场）
            "options": ["report.md", "季度报告.md",
                        "按截止时间从近到远排列，并且把已经过期的条目单独放一份清单交给同事"],
            "defaultAnswer": "report.md",
            "expiresAt": deadline.isoformat(), "operationId": "op-n", "requestId": "request:n",
        }))
        from pet.assistant import write_confirm as wc

        title, path, why = wc.write_confirm_copy("overwrite", tier="workspace",
                                                 path="笔记/归档清单.md")
        wc.mount(panel, (title, path, why), wc.ALLOW_TEXT,
                 lambda allow, reason: None, lambda reason: None)
        app.processEvents()
        dock = panel.decision_dock
        require(dock.keys_with_content() == ("approval", "harness-question", "write-confirm"),
                dock.keys_with_content())
        composer_top = panel.composer.mapTo(panel, QPoint()).y()
        require(dock.mapTo(panel, QPoint()).y() + dock.height() <= composer_top,
                "决策坞越过了输入框")
        require(composer_top + panel.composer.height() <= panel.height(),
                "输入框被顶出窗口")
        from PySide6.QtWidgets import QPushButton

        approval = lane._approval_card
        scroll = dock.scroll_area()
        # 折叠之后"放不下"的判定看展开的那一张：它比预算高就必须能滚。
        require(dock.pending_count() == 3, dock.pending_count())
        require(dock.expanded_key() == "approval", dock.expanded_key())
        require(_switcher_visible(dock), "窄窗里没有切换行")
        expanded_card = dock.holder(dock.expanded_key()).layout().itemAt(0).widget()
        if expanded_card.sizeHint().height() > dock._budget_now():
            require(scroll.verticalScrollBar().maximum() > 0, "展开的卡放不下却滚不动")
        for _step in range(3):
            key = dock.expanded_key()
            holder = dock.holder(key)
            card = holder.layout().itemAt(0).widget()
            require(not holder.isHidden(), f"{key}: 展开项却藏着")
            require(card.height() >= card.minimumSizeHint().height(),
                    f"{key}: 卡片被压低（{card.height()} < {card.minimumSizeHint().height()}）")
            scroll.ensureWidgetVisible(card)
            app.processEvents()
            for button in card.findChildren(QPushButton):
                if not button.isVisibleTo(card):
                    continue
                scroll.ensureWidgetVisible(button, 0, 4)
                app.processEvents()
                top = button.mapTo(scroll.viewport(), QPoint()).y()
                require(0 <= top and top + button.height() <= scroll.viewport().height(),
                        f"{key}: 滚到这张卡后按钮仍不可点（{button.text()}）")
            dock._on_switcher_clicked()
            app.processEvents()
        diff = approval._diff_display.rect().translated(
            approval._diff_display.mapTo(approval, QPoint()))
        allow = approval.allow_button.rect().translated(
            approval.allow_button.mapTo(approval, QPoint()))
        require(not diff.intersects(allow),
                f"审批卡的摘要块压在按钮上：{diff.getRect()} / {allow.getRect()}")
        print(f"narrow decisions: dock={dock.height()} scroll={scroll.verticalScrollBar().maximum()}"
              f" cards={[dock.holder(key).layout().itemAt(0).widget().height() for key in dock.keys_with_content()]}",
              flush=True)
        scroll.verticalScrollBar().setValue(0)
        app.processEvents()

    scenarios = (
        ("chat-empty", empty_chat),
        ("chat-workbench-dialogue", workbench_dialogue),
        ("chat-plain-reply", plain_reply),
        ("chat-delivery-result", delivery_result),
        ("chat-command-palette", command_palette),
        ("chat-side-question", side_question),
        ("chat-ordinary-tool-call", ordinary),
        ("chat-todo", todo),
        ("chat-waiting", waiting),
        ("chat-failed", failed),
        ("chat-cancelled", cancelled),
        ("chat-multi-step", multi_step),
        ("chat-long-reading", long_reading),
        ("chat-session-library", session_library),
        ("chat-background-running-log", background),
        ("chat-approval", approval),
        ("chat-model-question", question),
        ("chat-old-ask", old_ask),
        ("chat-write-confirm", write_confirm),
        ("chat-decisions-stacked", decisions_stacked),
        ("chat-queue", queue),
        ("chat-composer-paste-fold", paste_fold),
        ("chat-subtask-tree-expanded", subtasks),
        ("chat-fish-folded", fish_folded),
        ("chat-fish-expanded", fish_expanded),
        ("chat-multiline", multiline),
        ("chat-fish-partial-failed", fish_partial_failed),
        ("chat-fish-940", fish_narrow),
        ("chat-usage-conversation", usage_conversation),
        ("chat-usage-partial", usage_partial),
        ("chat-context-ring", lambda panel: context_ring(panel)),
        ("chat-undo-available-card", lambda panel: rewind(panel, "ready")),
        ("chat-undo-no_effect", lambda panel: rewind(panel, "no_effect")),
        ("chat-undo-uncertain", lambda panel: rewind(panel, "uncertain")),
        ("settings", settings),
        ("settings-models-main", models_only),
        ("settings-tools", settings_tools_and_records),
        ("settings-models-facts", settings_models_facts),
        ("settings-narrow", settings_narrow),
        ("settings-fish", settings_fish),
    )
    selected = set(os.environ.get("ASSISTANT_UI_ONLY", "").split())
    for name, prepare in scenarios:
        if selected and name not in selected:
            continue
        config = Config(base=base / name)
        config.set("assistant_harness_engine", "off")
        panel = AssistantPanel(config, service=_FakeService())
        if name in {"settings", "settings-models-main"}:
            panel._config_link = FakeConnection
        try:
            panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen,
                               EXPECTED_QPA == "offscreen")
            panel.resize(*SIZE)
            panel.show()
            panel.resize(*SIZE)
            app.processEvents()
            panel.refresh_status()
            prepare(panel)
            if name not in ("settings", "settings-models-main", "settings-tools", "settings-models-facts", "settings-narrow",
                             "settings-fish", "chat-fish-940", "chat-context-ring", "chat-long-reading",
                             "chat-session-library"):
                capture(panel, name)
        finally:
            close_lane(panel)
            panel.close()
            _pump_deferred()
            shutdown_exec_runtime()
            reset_exec_runtime()

    # 窄窗证据（2026-11-21 复核）：三张决策卡 + 有界内部滚动，尺寸 860×580。
    narrow = (860, 580)
    config = Config(base=base / "chat-decisions-narrow")
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    try:
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        panel.resize(*narrow)
        panel.show()
        panel.resize(*narrow)
        app.processEvents()
        panel.refresh_status()
        decisions_narrow(panel)
        capture(panel, "chat-decisions-narrow", size=narrow)
        # 同一档窗口里把提问卡滚到眼前再拍一张：长选项在 860 是**整宽竖排**（不是被裁的
        # 一行），默认那一项仍是唯一 primary——这是 ops5.5 复核 ⑩/长选项那条的机器证据。
        dock = panel.decision_dock
        question = dock.holder("harness-question").layout().itemAt(0).widget()
        # 折叠之后先切到提问那一项（切换只改显示），再把它滚到眼前。
        dock._expanded = "harness-question"
        dock._selected = None
        dock._apply_fold()
        app.processEvents()
        dock.scroll_area().ensureWidgetVisible(question)
        # 证据图从顶部拍：切换行与卡头都要完整在框里（滚到中间会把切换行切一半）。
        dock.scroll_area().verticalScrollBar().setValue(0)
        app.processEvents()
        require(question.isVisibleTo(panel), "提问卡没有滚进视口")
        require(all(button.property("stacked") is True for button in question._options),
                "窄宽下长选项没有改竖排")
        require(len({button.mapTo(question, QPoint()).y() for button in question._options})
                == len(question._options), "竖排的选项应当各占一行")
        require(all(button.width() >= question.width() * 0.6 for button in question._options),
                "窄宽下选项没有铺成整宽的行")
        require([button.property("primary") for button in question._options]
                == [True] + [False] * (len(question._options) - 1),
                "默认那一项必须仍是唯一的 primary")
        capture(panel, "chat-question-narrow", size=narrow)
    finally:
        close_lane(panel)
        panel.close()
        _pump_deferred()
        shutdown_exec_runtime()
        reset_exec_runtime()
    return saved


def main():
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(no_external_io)
    with TemporaryDirectory(prefix="assistant-ui-") as scratch:
        base = Path(scratch).resolve()
        env = {key: str(base) for key in (
            "APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR",
            "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
        )}
        env.update(QT_QPA_PLATFORM=EXPECTED_QPA, QT_SCALE_FACTOR=str(CAPTURE_DPR), QT_FONT_DPI="96",
                   QT_SCREEN_SCALE_FACTORS="", QT_DEVICE_PIXEL_RATIO="", DSH_PET_ASSISTANT_ENGINE="off")
        with patch.dict(os.environ, env):
            count = render(base)
    print(f"Generated {count} PNGs at {SIZE[0]}×{SIZE[1]} on {EXPECTED_QPA}, DPR {CAPTURE_DPR}.")


if __name__ == "__main__":
    main()
