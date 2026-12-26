# -*- coding: utf-8 -*-
"""写文件确认面的界面判据（2026-10-31，P7 第三批：开面；2026-11 换成页内确认条）。

`tests/test_write_trust_end_to_end.py` 钉的是"授权判定对不对"，这个文件钉的是"这个面
本身是否诚实、是否会把人卡住"：

1. **默认方向是不许**：初始焦点 / Esc / 直接回车全部落在"不允许"上；只有**真实鼠标
   按下**过的「只允许这一次」才算同意（程序化 `click()` 不产生授权）。
2. **跨线程纪律**：工具线程调 `ask()` 只投递信号（不建任何 Qt 对象），确认条由 GUI
   线程的槽摆出来；桥不是在 GUI 线程构造的 → `surface_available()` 为假、`ask()` 直接
   回答"不允许"（fail-closed，而不是等一个永远不会到的点击）。
3. **有界等待**：超时 / 被摘掉 / `cancel()` 三种收口都让等待方立刻拿到 `False`，
   不会挂死。
4. **纯文本 + 说清是哪个文件**：四段（小类目 / 问句 / 目标路径 / 提示一句），没有
   Markdown 记号、没有工具名这类开发者读数；问句与审批卡同一句式、文件名直角引号，
   提示那句把**两颗按钮的原话**各做哪一件事讲清（默认方向明确落在「不允许」那一侧）。
5. **面板接线**：`AssistantPanel._make_write_bridge()` 产出的桥能一路交到 `write_tools`
   （`turn.prepare_turn(write_confirmer=...)` → `AgentRuntime.write_confirmer` →
   `build_registry` → `write_authorization`），停止 / 关窗会取消还在等的那一次。
6. **设置页唯一入口**：三态选择在「授权（即时生效）」组里，只有它一处入口，点击即时
   写盘（不等页脚的「保存」），且不进草稿。
7. **页内形态**（用户口径：一切都在「肥鱼助手」这一页里完成）：确认面是挂在
   `panel.conversation_layout` 里的一条**页内确认条**，不开第二扇窗；点完（允许 /
   不允许 / Esc / 超时 / 撤权）之后必须从会话区里移除，不许留在屏幕上；拿不到宿主
   面板就按 `no_surface` 拒绝写，**不许**退回弹窗。

Qt 线程纪律照仓库惯例：真实事件循环 + Event 同步 + 宽预算，不用固定 sleep 赌时序。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import write_confirm as wc  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.assistant import settings as asettings  # noqa: E402
from pet.chat import agent_tools as at  # noqa: E402
from pet.chat import agent_write as aw  # noqa: E402
from pet.chat import exec_trust as et  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 等一次"条子摆出来"的预算（CI 慢 runner 是本地数倍；这里只是上限，不是 sleep）。
SHOW_BUDGET_S = 5.0
#: 等一次"回答回来了"的预算。
ANSWER_BUDGET_S = 5.0


def _pump_until(predicate, *, budget: float = SHOW_BUDGET_S, interval: float = 0.005):
    """跑事件循环直到 `predicate()` 为真（真实事件循环 + 有界预算，不用固定 sleep）。"""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval)
    app.processEvents()
    return bool(predicate())


def _run_in_thread(fn):
    """在一条短命 worker 线程上跑 `fn`，返回 `(thread, result_holder)`。"""
    holder: dict = {}

    def target():
        try:
            holder["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 用例自己断言
            holder["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, holder


def _panel_config(tmp_path) -> Config:
    workspace = Path(tmp_path) / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    cfg = Config(base=Path(tmp_path) / "cfg")
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace))
    cfg.set("chat_agent_write_trust_mode", "confirm")
    assert cfg.save() is True
    return cfg


def _host(tmp_path):
    """一台**真面板**：确认条必须长在它的会话区里（没有面板 = 没有确认面）。

    面板是显示的：确认条的"允许"要一次真实鼠标按下、而且这条得真的在页上
    （`WriteConfirmStrip._on_page`）——这与改前"对话框必须是当前模态窗"同一个方向。
    """
    from pet.assistant.panel import AssistantPanel

    panel = AssistantPanel(_panel_config(tmp_path))
    panel.show()
    assert _pump_until(panel.isVisible), "面板没有显示出来"
    return panel


def _hosted_bridge(tmp_path, **kwargs):
    """一台真面板 + 一个写确认桥（`_make_write_bridge` 就是每回合的那一次装配）。"""
    panel = _host(tmp_path)
    bridge = (panel._make_write_bridge() if not kwargs
              else wc.WriteConfirmBridge(panel, parent_provider=lambda: panel, **kwargs))
    return panel, bridge


# ---------------------------------------------------------------- 1. 默认方向是不许


def _labels(surface) -> list[str]:
    """确认面上所有 QLabel 的文字（按创建顺序）。"""
    return [child.text() for child in surface.findChildren(object)
            if child.metaObject().className() == "QLabel"]


def test_the_card_names_the_target_file_and_never_the_tool_name():
    """四段：小类目 / 问句（做哪个文件、做什么）/ 目标路径（等宽）/ 提示一句。

    工具名是开发者读数（`fs_write`），**不上屏**：用户在不知道写哪个文件的时候点
    「只允许这一次」，等于闭着眼睛授权。改前它只是"不上屏"（对象内部还带着），改成页内
    条之后它连一条通到屏幕上的路都没有——条子只拿得到 `write_confirm_copy` 那三段话，
    工具名留在 `WriteConfirmBridge` 的 `_Pending` 里（见下面 §2 的桥用例）。
    """
    path = "笔记/归档清单.md"
    title, path_text, why = wc.write_confirm_copy("create", tier="confirm", path=path)
    # 问句与审批卡同一句式（`允许肥鱼写入「项目笔记.md」吗？`），文件名直角引号：
    # 改前是「要让肥鱼新建 归档清单.md 吗？」，没有引号的文件名夹在句子里读成一个词。
    assert title == "允许肥鱼新建「归档清单.md」吗？", title
    assert path_text == path, path_text
    # 提示那一句点名两颗按钮的**原话**：卡面说"允许"而按钮写"只允许这一次"时，用户
    # 点完才发现自己同意的范围比读到的更大。
    assert "每次写都问" in why, why
    assert f"「{wc.DENY_TEXT}」" in why and f"「{wc.ALLOW_TEXT}」" in why, why
    for text in (title, path_text, why):
        assert "**" not in text and "`" not in text, f"用户可见文案里出现了 Markdown 记号：{text}"

    strip = wc.WriteConfirmStrip((title, path_text, why))
    try:
        labels = _labels(strip)
        joined = "\n".join(labels)
        assert path in joined, joined
        assert "归档清单.md" in joined, joined
        assert "fs_write" not in joined, f"工具名上了屏：{joined}"
        assert "工具：" not in joined, f"条子上还有开发者读数行：{joined}"
        # 四段：小类目 + 问句 + 路径 + 档位一句（2026-11-21 起与审批卡同一骨架）
        assert len(labels) == 4, f"条子应当正好四段：{joined}"
        kicker = strip.findChild(QLabel, wc.KICKER_OBJECT)
        assert kicker is not None and kicker.text() == wc.KICKER_TEXT == "需要确认"
        # 版面次序（**布局序**，不是创建序）= 小类目行 → 问句 → 路径。
        # 小类目那一格现在是"图形 + 类目词"的一行（三张决策卡同列），所以第一项是那个
        # 行容器，词在它的标签里——次序判据跟着走，判的还是"小类目在最上面"。
        first = strip.layout().itemAt(0).widget()
        assert first is not None and first.objectName() == wc.KICKER_ROW_OBJECT, (
            first.objectName() if first is not None else None)
        assert first.findChild(QLabel, wc.KICKER_OBJECT) is kicker
        assert first.findChild(type(strip.kicker_glyph), wc.KICKER_GLYPH_OBJECT) is not None
        order = []
        for index in range(1, strip.layout().count()):
            widget = strip.layout().itemAt(index).widget()
            if isinstance(widget, QLabel):
                order.append(widget.text())
        assert order[:2] == [title, path], order
        assert kicker.font().pixelSize() == theme.AUX_PX, kicker.font().pixelSize()
        assert strip.title_label.font().pixelSize() == 16, strip.title_label.font().pixelSize()
        # 路径行：独立控件 + 等宽字体（与面板代码块同一支），长路径换行不裁字
        path_label = strip.findChild(QLabel, wc.PATH_OBJECT)
        assert path_label is not None, "没有独立的路径行"
        assert path_label.text() == path, path_label.text()
        assert path_label.font().family() == theme.mono_family(), path_label.font().family()
        assert path_label.wordWrap() is True
        # 默认方向仍是不许：焦点在「不允许」上，允许键不是默认按钮
        assert strip.focusWidget() is strip.cancel_button, "焦点不在「不允许」上"
        assert strip.cancel_button.isDefault() is False
        assert strip.confirm_button.isDefault() is False
        assert strip.confirm_button.autoDefault() is False
        assert strip.cancel_button.text() == wc.DENY_TEXT == "不允许"
        assert strip.confirm_button.text() == wc.ALLOW_TEXT == "只允许这一次"
        # 卡面那句与按钮词逐字一致（按钮上印什么、提示里就写什么）
        assert f"「{strip.cancel_button.text()}」" in why, why
        assert f"「{strip.confirm_button.text()}」" in why, why
    finally:
        strip.take_down()


def test_a_card_without_a_single_target_stays_honest():
    """`fs_patch` / `fs_batch` 没有单一目标：不编一个路径，也不留一行空壳。"""
    title, path_text, why = wc.write_confirm_copy("overwrite", tier="workspace")
    assert title == "允许肥鱼覆盖文件吗？", title
    assert path_text == "", path_text
    assert "覆盖、移动才问" in why, why

    strip = wc.WriteConfirmStrip((title, path_text, why))
    try:
        labels = _labels(strip)
        assert len(labels) == 3, f"没有目标就不该有路径行（小类目 + 问句 + 档位）：{labels}"
        assert strip.findChild(QLabel, wc.PATH_OBJECT) is None
        assert "fs_patch" not in "\n".join(labels)
    finally:
        strip.take_down()


def test_escape_and_enter_deny_and_never_allow():
    """`Esc` / 回车 / 空格：一个都不构成允许（默认方向永远是"不写盘"）。

    改前那张对话框上"直接回车"什么都不做（它没有默认按钮），页内条这一族的口径是
    "回车 = 最安全的那一边"，所以这里落到的答案是**不允许**——判据没有变松：任何情况
    下这三个键都不会给出"允许"。
    """
    for key, reason in ((Qt.Key.Key_Escape, "escape"),
                        (Qt.Key.Key_Return, "enter"),
                        (Qt.Key.Key_Enter, "enter")):
        strip = wc.WriteConfirmStrip(wc.write_confirm_copy("create", tier="confirm"))
        decisions: list[tuple[bool, str]] = []
        try:
            strip.settled.connect(
                lambda allow, why: decisions.append((bool(allow), str(why))))
            QTest.keyClick(strip, key)
            app.processEvents()
            assert decisions == [(False, reason)], f"{key} 的答案不是「不允许」：{decisions}"
            assert not strip.is_open(), f"{key} 之后这条还在页上"
        finally:
            strip.take_down()

    strip = wc.WriteConfirmStrip(wc.write_confirm_copy("create", tier="confirm"))
    decisions = []
    try:
        strip.settled.connect(lambda allow, why: decisions.append((bool(allow), str(why))))
        QTest.keyClick(strip, Qt.Key.Key_Space)
        app.processEvents()
        assert decisions == [], f"空格竟产生了决定：{decisions}"
        assert strip.is_open(), "空格把这条收掉了"
    finally:
        strip.take_down()


def test_a_programmatic_click_cannot_allow(tmp_path):
    """`confirm_button.click()` 没有真实按下 → **不产生授权**（条子继续等着）。"""
    panel, bridge = _hosted_bridge(tmp_path)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))
    try:
        assert _pump_until(lambda: bridge.dialog() is not None), "确认条没有摆出来"
        strip = bridge.dialog()

        strip.confirm_button.click()
        app.processEvents()
        assert holder.get("result") is None, "程序化 click() 竟然被当成用户同意"
        assert strip.is_open(), "程序化 click() 把条子收掉了"
        assert thread.is_alive(), "工具线程应该还在等回答"

        # 真实鼠标点击才算
        QTest.mouseClick(strip.confirm_button, Qt.MouseButton.LeftButton)
        thread.join(ANSWER_BUDGET_S)
        assert holder.get("result") is True, holder
        assert bridge.last_reason() == "allowed"
    finally:
        bridge.cancel("用例收尾")


# ---------------------------------------------------------------- 2. 跨线程纪律


def test_the_bridge_builds_the_strip_on_the_gui_thread_and_the_worker_waits(tmp_path):
    """工具线程 `ask()` → GUI 线程摆条 → 用户点允许 → 工具线程拿到 True。"""
    panel, bridge = _hosted_bridge(tmp_path)
    before = set(QApplication.topLevelWidgets())
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))

    assert _pump_until(lambda: bridge.dialog() is not None), "确认条没有摆出来"
    strip = bridge.dialog()
    assert isinstance(strip, wc.WriteConfirmStrip), type(strip).__name__
    assert app.thread() is strip.thread(), "条子不是在 GUI 线程摆的"
    assert thread.is_alive(), "工具线程应该在等回答（不是自己先返回了）"
    # 它真的在页里：站在输入框上方的**决策宿主**里（2026-11-21 起不再冒充消息）
    assert strip.parent() is panel.decision_dock.holder("write-confirm"), strip.parent()
    assert not panel.conversation_body.isAncestorOf(strip), "写确认条不许再进消息流"
    assert (panel.decision_dock.mapTo(panel, QPoint()).y()
            < panel.composer.mapTo(panel, QPoint()).y()), "条子要在输入框上方"
    assert panel.isAncestorOf(strip), "条子必须长在这页里"
    assert set(QApplication.topLevelWidgets()) - before == set(), "写确认不许再开窗口"

    QTest.mouseClick(strip.confirm_button, Qt.MouseButton.LeftButton)
    thread.join(ANSWER_BUDGET_S)
    assert not thread.is_alive(), "点了允许之后等待方还没醒"
    assert holder.get("result") is True
    assert bridge.last_reason() == "allowed"
    assert bridge.pending_count() == 0
    # 点完之后这条必须离开屏幕（留在屏上的确认条是个"点了不算"的陷阱）
    assert panel.decision_dock.cards("write-confirm") == (), "条子还留在决策宿主里"
    assert bridge.dialog() is None


def test_the_bridge_puts_the_real_target_on_the_strip(tmp_path):
    """工具线程带进来的目标路径真的出现在条子上（不是只躺在参数里）。"""
    path = "笔记/归档清单.md"
    panel, bridge = _hosted_bridge(tmp_path)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create", path))

    assert _pump_until(lambda: bridge.dialog() is not None), "确认条没有摆出来"
    strip = bridge.dialog()
    joined = "\n".join(_labels(strip))
    assert path in joined, joined
    assert "fs_write" not in joined, f"工具名上了屏：{joined}"

    QTest.mouseClick(strip.confirm_button, Qt.MouseButton.LeftButton)
    thread.join(ANSWER_BUDGET_S)
    assert holder.get("result") is True


def test_a_denied_click_returns_false(tmp_path):
    """点「不允许」→ 工具线程拿到 False。"""
    panel, bridge = _hosted_bridge(tmp_path)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_delete", "move"))
    assert _pump_until(lambda: bridge.dialog() is not None)

    strip = bridge.dialog()
    strip.cancel_button.click()
    thread.join(ANSWER_BUDGET_S)
    assert not thread.is_alive()
    assert holder.get("result") is False
    assert bridge.last_reason() == "denied"
    assert panel.conversation_layout.indexOf(strip) == -1, "「不允许」之后条子还留在页里"


def test_escape_removes_the_strip_from_the_page(tmp_path):
    """`Esc` = 不允许，而且这条必须当场离开会话区。

    留在屏上的确认条是个"还能点、但点了不算"的陷阱；改前那一版是"点 × 关掉对话框"，
    现在没有 × 了，`Esc` 就是那次关闭。
    """
    panel, bridge = _hosted_bridge(tmp_path)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))
    assert _pump_until(lambda: bridge.dialog() is not None)

    strip = bridge.dialog()
    QTest.keyClick(strip, Qt.Key.Key_Escape)
    thread.join(ANSWER_BUDGET_S)
    assert not thread.is_alive()
    assert holder.get("result") is False
    assert bridge.last_reason() == "escape", bridge.last_reason()
    assert panel.conversation_layout.indexOf(strip) == -1, "Esc 之后条子还留在会话区里"
    assert _pump_until(lambda: not panel.has_write_confirm())


def test_taking_the_strip_away_without_an_answer_returns_false(tmp_path):
    """条子在没有回答的情况下被摘掉（换页/关窗的收尾）= 不允许。

    改前这一条是"点 × 关掉对话框"：关窗永远不等于同意。
    """
    panel, bridge = _hosted_bridge(tmp_path)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_move", "move"))
    assert _pump_until(lambda: bridge.dialog() is not None)

    strip = bridge.dialog()
    strip.take_down("closed")
    thread.join(ANSWER_BUDGET_S)
    assert not thread.is_alive(), "条子摘掉之后等待方仍挂着"
    assert holder.get("result") is False
    assert bridge.dialog() is None
    assert panel.conversation_layout.indexOf(strip) == -1


def test_a_bridge_built_off_the_gui_thread_refuses_without_hanging():
    """在 worker 线程构造的桥不摆条、不挂死，直接回答"不允许"（fail-closed）。"""
    holder: dict = {}

    def build_and_ask():
        local = wc.WriteConfirmBridge()
        holder["surface"] = local.surface_available()
        started = time.monotonic()
        holder["answer"] = local.ask("fs_write", "create")
        holder["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=build_and_ask, daemon=True)
    thread.start()
    thread.join(ANSWER_BUDGET_S)

    assert not thread.is_alive(), "非 GUI 线程上的桥把调用方挂住了"
    assert holder["surface"] is False
    assert holder["answer"] is False
    assert holder["elapsed"] < 1.0, "它应该立刻拒绝，而不是等满超时"


def test_no_host_panel_means_no_surface_instead_of_a_window():
    """拿不到宿主面板：按 `no_surface` 拒绝写，**不许**退回一扇弹窗。"""
    bridge = wc.WriteConfirmBridge()               # 没有 parent_provider = 没有宿主
    before = set(QApplication.topLevelWidgets())
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))

    assert _pump_until(lambda: not thread.is_alive(), budget=2.0), "工具线程没有被放回来"
    assert holder.get("result") is False
    assert bridge.last_reason() == "no_surface", bridge.last_reason()
    assert bridge.dialog() is None
    assert set(QApplication.topLevelWidgets()) - before == set(), (
        "没有宿主时开了一扇窗——那正是这次要去掉的东西")


def test_a_host_that_cannot_build_the_strip_also_refuses(tmp_path):
    """宿主摆不出条子（会话区没了）= 没有确认面：拒绝写，同样不许退回弹窗。"""
    panel = _host(tmp_path)
    bridge = wc.WriteConfirmBridge(panel, parent_provider=lambda: panel)

    def boom(*_args, **_kwargs):
        raise RuntimeError("会话区没了")

    panel.show_inline_write_confirm = boom
    before = set(QApplication.topLevelWidgets())
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))

    assert _pump_until(lambda: not thread.is_alive(), budget=2.0), "工具线程没有被放回来"
    assert holder.get("result") is False
    assert bridge.last_reason() == "no_surface", bridge.last_reason()
    assert set(QApplication.topLevelWidgets()) - before == set()


def test_a_timeout_answers_false(tmp_path):
    """超时 = 不允许（有界等待，界面不会被一条无限期的"等你点一下"挂住）。"""
    panel, bridge = _hosted_bridge(tmp_path, timeout_s=0.2)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))
    thread.join(ANSWER_BUDGET_S)

    assert not thread.is_alive(), "超时之后等待方没有醒"
    assert holder.get("result") is False
    assert bridge.last_reason() == "timeout"
    assert bridge.pending_count() == 0
    assert _pump_until(lambda: bridge.dialog() is None), "超时之后条子还留在页里"
    assert panel.has_write_confirm() is False, "超时之后会话区里还挂着这条"


def test_the_confirm_window_is_the_shared_user_confirm_budget():
    """写确认条与定时任务确认卡共用**同一份** 120 s，不各写一个 120 字面量。

    两处都是"等人点一下才允许一次写入"，窗口长短不同会让同一件事在两处难度不同。
    这个窗口还必须**一个 RPC 等得起**：默认读超时 125 s = 这个窗口 + 5 s 传输余量，
    否则用户点下「只允许这一次」时那条 RPC 已经先死了。
    """
    from pet.harness_client import client as client_module
    from pet.scheduler import model as scheduler_model

    assert wc.WRITE_CONFIRM_TIMEOUT_S == scheduler_model.USER_CONFIRM_TIMEOUT_S == 120.0
    assert scheduler_model.SCHEDULE_CONFIRM_TIMEOUT_S == scheduler_model.USER_CONFIRM_TIMEOUT_S
    assert client_module.DEFAULT_REQUEST_TIMEOUT_S - wc.WRITE_CONFIRM_TIMEOUT_S == 5.0
    # 桥不传 `timeout_s` 时就是这个数：窗口长度只有一处定义。
    assert wc.WriteConfirmBridge()._timeout_s == wc.WRITE_CONFIRM_TIMEOUT_S


def test_cancel_wakes_the_waiting_worker_immediately(tmp_path):
    """停止/关窗走 `cancel()`：等待方立刻拿到 False（不用等满超时）。"""
    panel, bridge = _hosted_bridge(tmp_path, timeout_s=30.0)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))
    assert _pump_until(lambda: bridge.dialog() is not None)

    started = time.monotonic()
    cancelled = bridge.cancel("用户按了停止")
    thread.join(ANSWER_BUDGET_S)
    elapsed = time.monotonic() - started

    assert cancelled == 1
    assert not thread.is_alive()
    assert holder.get("result") is False
    assert elapsed < 2.0, f"cancel 之后等了 {elapsed:.2f}s（应当立刻返回）"
    assert _pump_until(lambda: not panel.has_write_confirm()), "取消之后条子还留在页里"
    # 取消之后的每一次提问都不许再冒充"用户同意"
    assert bridge.ask("fs_write", "create") is False


# ---------------------------------------------------------------- 3. 授权层把真实目标交出去


def test_the_authorizer_hands_over_a_workspace_relative_path(tmp_path):
    """确认面拿到的是**相对执行工作区**的路径（绝对路径对用户是噪音、还露家目录）。"""
    workspace = Path(tmp_path) / "ws"
    (workspace / "笔记").mkdir(parents=True)
    (workspace / "笔记" / "归档清单.md").write_text("旧\n", encoding="utf-8")
    seen: list[tuple[str, str, str]] = []

    def confirmer(tool, kind, path=""):
        seen.append((str(tool), str(kind), str(path)))
        return True

    registry = at.ToolRegistry(
        aw.write_tools(workspace, (), trust="confirm", confirmer=confirmer))
    assert registry.run("fs_write", {"path": "笔记/归档清单.md", "content": "新\n"}).ok is True
    assert seen == [("fs_write", "overwrite", "笔记/归档清单.md")], seen


def test_a_write_that_needs_confirmation_without_a_surface_is_still_refused(tmp_path):
    """没有确认面（定时任务 / headless）仍然 fail-closed：一个字节都不写、理由不回显路径。"""
    workspace = Path(tmp_path) / "ws"
    (workspace / "笔记").mkdir(parents=True)
    target = workspace / "笔记" / "归档清单.md"

    registry = at.ToolRegistry(aw.write_tools(workspace, (), trust="confirm"))
    outcome = registry.run("fs_write", {"path": "笔记/归档清单.md", "content": "新\n"})

    assert outcome.ok is False
    assert outcome.code == "no_surface", outcome.code
    assert not target.exists(), "没有确认面却把文件写了"
    assert "归档清单" not in outcome.text and "笔记" not in outcome.text, outcome.text


# ---------------------------------------------------------------- 4. 面板接线


def test_the_panel_injects_a_write_confirmer_into_the_turn(tmp_path):
    """每回合的一个桥经 `prepare_turn` 一路到 `write_tools`（只钉路由，不跑整轮对话）。

    链路：`prepare_turn(write_confirmer=...)` → `AgentRuntime.write_confirmer` →
    `build_registry` → `write_authorization` → 五族写工具。
    """
    from pet.assistant import turn as turn_mod

    cfg = _panel_config(tmp_path)
    bridge = wc.WriteConfirmBridge()
    plan = turn_mod.prepare_turn(
        cfg, user_text="写一个文件", session=None, write_confirmer=bridge)

    runtime = plan.runtime
    assert runtime is not None, "回合没有装配出运行环境"
    assert runtime.write_confirmer is bridge, "确认面没有一路带到运行环境"
    assert callable(runtime.write_trust_provider), "档位来源没有跟着运行环境走"

    # 再往下走一步：`build_registry` 交给 `write_authorization` 的就是同一个对象
    provider_config = plan.provider_config
    provider_config.agent = runtime
    registry = at.build_registry(provider_config)
    assert registry is not None
    tool = {spec.name: spec for spec in registry.tools}["fs_write"]
    assert tool is not None
    auth = at.write_authorization(
        cfg, confirmer=runtime.write_confirmer,
        tier_provider=runtime.write_trust_provider)
    assert auth["confirmer"] is bridge
    assert auth["trust"]() == "confirm"


def test_the_panel_creates_and_cancels_its_write_bridge(tmp_path):
    """面板侧：`_make_write_bridge()` 造桥；`_close_write_surface()` 取消并收口。"""
    panel = _host(tmp_path)
    try:
        bridge = panel._make_write_bridge()
        assert isinstance(bridge, wc.WriteConfirmBridge)
        assert bridge.surface_available() is True
        panel._write_bridge = bridge
        assert panel.write_confirmer() is bridge
        # 没有等待中的请求时取消是幂等的
        assert panel._close_write_surface("窗口关掉了") is False
        assert panel.write_confirmer() is bridge
        # 真的挂着一问时：取消让等待方立刻拿到"不允许"
        bridge2 = panel._make_write_bridge()
        panel._write_bridge = bridge2
        thread, holder = _run_in_thread(lambda: bridge2.ask("fs_write", "create"))
        assert _pump_until(lambda: bridge2.dialog() is not None)
        assert panel._close_write_surface("用户按了停止") == 1
        thread.join(ANSWER_BUDGET_S)
        assert not thread.is_alive()
        assert holder.get("result") is False
    finally:
        panel.deleteLater()


# ---------------------------------------------------------------- 5. 设置页唯一入口


def test_the_settings_page_has_exactly_one_write_tier_entry(tmp_path):
    """写文件档位只有**一处**入口：三态分段，在「高级 › 执行引擎」组里。

    B3 改写（原文钉「高风险」红盾组 + `hint_for` 里的三档后果）：红盾组与那句组头说明
    随权限行一起删除（规格 §2.5 #27），写文件档位这一行搬进「执行引擎」组；三档后果仍
    逐档说得出来，落点是分段按钮自己的 tooltip / 可访问描述（`exec_trust.write_tier_copy`
    一个出处），行说明里保留那句代价（定时任务没有确认窗 ⇒ 逐条确认档拒绝写）。
    """
    from pet.assistant.settings_copy import ADVANCED_WRITE_TRUST_DESC
    from pet.assistant.settings_rows import SettingsRow

    drawer = asettings.AssistantSettingsDrawer(Config(base=Path(tmp_path) / "cfg"))
    try:
        rows = [row.objectName()[len("settingRow_"):]
                for row in drawer.findChildren(SettingsRow)]
        assert rows.count(asettings.WRITE_TRUST_ROW_KEY) == 1, f"入口不止一处：{rows}"
        assert "高风险" not in drawer.section_titles(), "红盾组已删除（§2.5 #27）"
        picker = drawer.rows[asettings.WRITE_TRUST_ROW_KEY]
        assert isinstance(picker, asettings.WriteTrustPicker)
        assert set(picker.buttons()) == {"confirm", "workspace", "always"}
        for tier, button in picker.buttons().items():
            assert button.text(), tier
            assert et.write_tier_copy(tier) in button.accessibleDescription(), tier
            assert et.write_tier_copy(tier) in button.toolTip(), tier
        # 三档的后果都要在用户看得到的地方说清，并且明说定时任务在逐条确认档会拒绝写
        row = drawer.findChild(SettingsRow, f"settingRow_{asettings.WRITE_TRUST_ROW_KEY}")
        assert ADVANCED_WRITE_TRUST_DESC in row.desc_label.text()
        assert "定时任务没有确认窗" in row.desc_label.text()
        assert "拒绝写" in row.desc_label.text()
        assert "定时任务没有确认窗" in picker.buttons()["confirm"].toolTip()
        assert row in drawer.groups[0].rows, "它在「执行引擎」组里（位置按内容判，不按序号）"
    finally:
        drawer.deleteLater()


def test_the_write_tier_choice_saves_immediately_and_is_not_a_draft(tmp_path):
    """点一下档位就落盘（不等「保存」），并且不算"有未保存的改动"。"""
    base = Path(tmp_path) / "cfg"
    drawer = asettings.AssistantSettingsDrawer(Config(base=base))
    try:
        picker = drawer.rows[asettings.WRITE_TRUST_ROW_KEY]
        assert drawer.is_dirty() is False
        picker.buttons()["workspace"].click()
        app.processEvents()

        assert drawer.is_dirty() is False, "即时写盘的档位不该进草稿"
        reloaded = Config(base=base)
        assert reloaded.get(asettings.WRITE_TRUST_ROW_KEY) == "workspace"
        assert drawer.write_trust_mode() == "workspace"
        # B3：回显交给分段按钮自己的选中态（「已生效：…」那枚标签随它一起删除）
        assert not hasattr(drawer, "write_trust_state_label")
        assert picker.value() == "workspace"
        assert picker.buttons()["workspace"].isChecked() is True
        assert picker.buttons()["always"].isChecked() is False
    finally:
        drawer.deleteLater()


def test_a_failed_write_tier_save_keeps_the_state_line_honest(tmp_path):
    """落盘失败：控件退回**真实**档位，状态行说清"现在仍是…"（不许说成已经改好）。"""
    cfg = Config(base=Path(tmp_path) / "cfg")
    assert cfg.save() is True
    drawer = asettings.AssistantSettingsDrawer(cfg)
    try:
        cfg.save = lambda: False  # 落盘失败的确定注入面
        drawer.rows[asettings.WRITE_TRUST_ROW_KEY].buttons()["confirm"].click()
        app.processEvents()

        assert drawer.write_trust_mode() == "always", "失败之后运行态不该变"
        assert drawer.rows[asettings.WRITE_TRUST_ROW_KEY].value() == "always"
        # B3：失败说明落在页脚那一行（`save_status` 随页脚操作条一起删除）
        assert "未保存" in drawer.note.text()
        assert "现在仍是" in drawer.note.text()
        assert "都不问" in drawer.note.text()
    finally:
        drawer.deleteLater()


def test_the_write_tier_is_not_read_from_a_draft(tmp_path):
    """设置页回的显读**已落盘**那一份（草稿改了但没保存时不许提前说"已生效"）。"""
    cfg = Config(base=Path(tmp_path) / "cfg")
    assert cfg.save() is True
    drawer = asettings.AssistantSettingsDrawer(cfg)
    try:
        cfg.set(asettings.WRITE_TRUST_ROW_KEY, "workspace")  # 只改内存
        drawer.refresh_write_trust()
        assert drawer.write_trust_mode() == "always"
        picker = drawer.rows[asettings.WRITE_TRUST_ROW_KEY]
        assert picker.value() == "always", "回显读的是已落盘那一份，不是内存草稿"
        assert picker.buttons()["always"].isChecked() is True
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------- 6. 一处对账


def test_the_write_tier_vocabulary_is_the_same_everywhere():
    """设置页 / 授权层 / 配置层三处的档位名与默认值必须逐字相同。"""
    assert tuple(tier for tier, _label in asettings.WRITE_TRUST_CHOICES) == (
        "confirm", "workspace", "always")
    assert {tier for tier, _label in asettings.WRITE_TRUST_CHOICES} == et.WRITE_TRUST_MODES
    # B3：`WRITE_STATE_TEXT`（"已生效：…"那几句）随标签一起删除，档位措辞只剩工具层那一处
    assert not hasattr(asettings, "WRITE_STATE_TEXT")
    assert not hasattr(asettings, "WRITE_STATE_PREFIX")
    for tier in et.WRITE_TRUST_MODES:
        assert et.write_tier_copy(tier)
    assert aw.WRITE_TOOL_KINDS


# ---------------------------------------------------------------- 7. 条子摆着时撤权


def test_revoking_the_write_capability_while_the_strip_is_open_denies(tmp_path):
    """条子摆着的时候用户把写能力关掉：这一次点击**不许**再放行（零写）。

    确认面在返回 allow 之前复查一遍"写能力还在不在"：条子是几秒前摆的，而这期间
    设置页可以把它关掉。失效时按 `policy_changed` 收口，条子同时收掉。
    """
    state = {"allowed": True}
    panel, bridge = _hosted_bridge(tmp_path, policy_provider=lambda: state["allowed"])
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))

    assert _pump_until(lambda: bridge.dialog() is not None), "确认条没有摆出来"
    state["allowed"] = False                      # 撤权（设置页把写能力关掉）
    QTest.mouseClick(bridge.dialog().confirm_button, Qt.MouseButton.LeftButton)
    thread.join(ANSWER_BUDGET_S)

    assert not thread.is_alive()
    assert holder.get("result") is False, "撤权之后点击仍然放行 = 零写承诺被打破"
    assert bridge.last_reason() == "policy_changed", bridge.last_reason()
    assert _pump_until(lambda: bridge.dialog() is None), "失效的那一条要收掉"
    assert _pump_until(lambda: not panel.has_write_confirm()), "撤权之后条子还留在页里"


def test_a_stricter_tier_does_not_cancel_the_click(tmp_path):
    """写能力还在（只是档位更严）：用户点的「只允许这一次」照旧有效。"""
    state = {"allowed": True}
    panel, bridge = _hosted_bridge(
        tmp_path, policy_provider=lambda: state["allowed"], tier_provider=lambda: "confirm")
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))

    assert _pump_until(lambda: bridge.dialog() is not None)
    QTest.mouseClick(bridge.dialog().confirm_button, Qt.MouseButton.LeftButton)
    thread.join(ANSWER_BUDGET_S)

    assert holder.get("result") is True, "档位更严不等于撤权"
    assert bridge.last_reason() == "allowed"


def test_a_policy_provider_that_blows_up_denies(tmp_path):
    """复查本身坏掉 = 读不到写能力 = 不许写（fail-closed）。"""
    from PySide6.QtCore import QTimer

    def boom():
        raise RuntimeError("读设置失败")

    panel, bridge = _hosted_bridge(tmp_path, policy_provider=boom)
    thread, holder = _run_in_thread(lambda: bridge.ask("fs_write", "create"))
    assert _pump_until(lambda: bridge.dialog() is not None)
    QTest.mouseClick(bridge.dialog().confirm_button, Qt.MouseButton.LeftButton)
    QTimer.singleShot(0, app.quit)
    thread.join(ANSWER_BUDGET_S)

    assert holder.get("result") is False
    assert bridge.last_reason() == "policy_changed"


# ---------------------------------------------------------------- 键盘可达（2026-11-23）
def test_tab_reaches_allow_and_enter_on_it_allows_once():
    """Tab 能走到「允许」；在它上面按回车 = 一次真实授权（且只结算一次）。

    改前这颗按钮是 `NoFocus`：只用键盘的人在这一档（最小心的一档）永远无法允许写入。
    判据没有变松：程序化 `click()` 仍然不算（见上一条用例），默认方向仍是"不允许"。
    """
    strip = wc.WriteConfirmStrip(wc.write_confirm_copy("create", tier="confirm"))
    decisions: list[tuple[bool, str]] = []
    try:
        strip.settled.connect(lambda allow, why: decisions.append((bool(allow), str(why))))
        assert strip.confirm_button.focusPolicy() != Qt.FocusPolicy.NoFocus, "允许键键盘够不到"
        strip.confirm_button.setFocus(Qt.FocusReason.TabFocusReason)
        app.processEvents()
        assert strip.confirm_button.hasFocus(), "焦点没有落到允许键上"
        QTest.keyClick(strip.confirm_button, Qt.Key.Key_Return)
        app.processEvents()
        assert decisions == [(True, "allowed")], decisions
        assert not strip.is_open(), "允许之后这条还留在页上"
        # 再按一次不会结算第二次
        QTest.keyClick(strip.confirm_button, Qt.Key.Key_Return)
        app.processEvents()
        assert len(decisions) == 1, decisions
    finally:
        strip.take_down()


def test_the_primary_action_has_a_visible_focus_ring_rule():
    """能按到 ≠ 看得见：主作用按钮的焦点环必须在样式表里有一条自己的规则。

    它自己的描边就是 `PRIMARY`，再画 `1px PRIMARY` 等于看不见（键盘用户走到这里不知道
    自己在哪儿）。所以这条规则用 `FIELD`（白）画一圈。
    """
    from pathlib import Path

    from pet.assistant import theme

    path = Path(theme.__file__).resolve().parent / theme.QSS_NAME
    sheet = path.read_text(encoding="utf-8")
    assert 'QPushButton[decisionAction="true"][primary="true"]:focus {' in sheet, (
        "主作用按钮没有焦点环规则：键盘走到「允许」看不出焦点")
