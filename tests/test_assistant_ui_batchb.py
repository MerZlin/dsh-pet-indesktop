# -*- coding: utf-8 -*-
"""C3 UI 评审批 B 的机器判据（`evidence/45/c3-ui-review/REVIEW-opus55.md` P1/P2/P3/P6/P7）。

评审给了"改哪里、怎么改"，本文件给的是**上屏事实**，不是截图：五种状态各自的
用户可见结果都必须能在离屏环境里量出来。

覆盖五条（编号沿用评审 §1）：

1. **P1 步骤行回写状态行**：长任务进行中，底部状态行跟着最后一条播报走（真实溢出
   40+ 步，不是 mock 时序），并且**用户上翻之后状态行照常刷新**——状态行在滚动区
   之外，这条断言就是防"下一批把它挪进滚动区"的钉子；
2. **P2 `pendingItems` 中文可操作句**：问题行的 `detail` 第一行必须是中文（点明缺
   哪条判据、怎么补），Harness 的英文原文退到它后面只作排查；
3. **P3 `inconclusive` 不再走 `fail()`**：节点说「未判定」而不是「失败」/「没做成」，
   结论行只写一次；四值仍是 `failed`（没有第五个终态）；
4. **P6 取消态去重**：同一个气泡里"停下"这件事只说一次（结论行不再复述），而落盘
   判据（正文末标记）照旧成立；
5. **P7 空态上留白**（2026-11-18 台账 C 落地）：细头下沿到第一行内容的留白收到
   一条内容轴（实测 60px = 上边距 28 + 轴 32；改前 163px，评审真字体下 176px），
   且 `panel` 的 `conversation_stack` / `empty_page` 结构不动。

所有面板用例都用 `Config(base=tmp_path)` 的隔离根（`_panel_at` 里显式断言），
真实用户配置目录一个字节都不碰。
"""

from __future__ import annotations

import dataclasses
import os
import re
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import plan as plan_mod  # noqa: E402
from pet.assistant import problem_notice  # noqa: E402
from pet.assistant import terminal_report as report_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 视口尺寸取评审截图那一档：40 条步骤行 + 正文在这里**真的**溢出（`maximum > 0`）。
VIEW = (940, 680)

#: Harness 终态自己点名的那条待办（真实原文，与
#: `tests/test_assistant_harness_verification_inconclusive.py::PENDING` 同一句）。
PENDING = ("no independent criterion judged this turn: pass `verification` in the "
           "submission (a command that checks the result, run as a separate process) so "
           "that completion is decided by evidence")

INCONCLUSIVE_STATE = "无法判定是否做成 · 缺少独立判据"

_CJK = re.compile(r"[\u3400-\u9fff]")


# ------------------------------------------------------------------ 公共小工具
def _cjk_len(text: str) -> int:
    return len(_CJK.findall(str(text or "")))


def _panel_at(tmp_path, width: int = VIEW[0], height: int = VIEW[1]):
    """隔离根上的真面板 + 固定视口（有几何才有"真实溢出"）。"""
    config = Config(base=tmp_path)
    # 隔离根是硬前提：这些用例一次都不许读到用户真实配置目录。
    assert Path(config.dir).resolve().parent == Path(tmp_path).resolve(), config.dir
    service = _FakeService()
    panel = asst_panel.AssistantPanel(config, service=service)
    panel.resize(width, height)
    panel.show()
    panel.resize(width, height)
    _pump_deferred()
    return panel, service


def _start(panel, service, text: str = "跑一批任务") -> str:
    panel.set_input_text(text)
    panel.send_message()
    request_id = service.sent[-1][2]
    service.started.emit(request_id)
    _pump_deferred()
    return request_id


def _emit_steps(panel, service, request_id: str, count: int = 40) -> list[str]:
    """40+ 条步骤行 + 一段真正文。

    只灌步骤行不够：系统的自动折叠会把它们收成「N 步 ›」一行，`conversation` 就不会
    溢出。长任务的真实形状是"正文在长 + 步骤在推进"，两者一起才有 >0 的滚动范围。

    正文条数是**实测**的，不是随手写的：F10（工具详情默认折叠）之后，同样的 40 条
    步骤行 + 8 段正文在 940×680 上量出 `maximum == 0`——内容不再溢出，于是"上翻"
    这件事没有东西可翻（红：本文件两条 P1 用例的 `bar.maximum() > 0` 断言）。这不是
    断言该放松，而是夹具要跟上新的呈现：24 段正文实测 `maximum == 520`，留出与视口
    尺寸无关的余量。加内容而不是放宽判据。
    """
    lines = []
    for index in range(count):
        line = f"📄 正在读取：第 {index + 1} 份文件-{index * 7}.docx"
        lines.append(line)
        service.activity.emit(request_id, "status", line)
    for _ in range(24):
        service.delta.emit(request_id, "这一行是长任务的正文，用来把内容撑到需要滚动的高度。" * 3)
    _pump_deferred()
    return lines


def _shown_texts(widget) -> list[str]:
    """这一格气泡里**屏幕上看得到**的文字（隐藏控件不算）。"""
    return [label.text() for label in widget.findChildren(QLabel)
            if not label.isHidden() and label.text().strip()]


# ------------------------------------------------------------------ P1 状态行
def test_the_state_row_follows_the_current_step(tmp_path):
    """P1：长任务进行中，状态行说的是**卡在哪一步**，不是一句固定的「正在处理…」。

    先造真实溢出（40 条步骤行）：评审 §2.1 已证明"用户上翻"只在真溢出时才有意义，
    所以这里不 mock 时序。随后**逐条**推进，中间那条也要跟上（不是只有最后一条写对）。
    """
    panel, service = _panel_at(tmp_path)
    try:
        request_id = _start(panel, service)
        lines = _emit_steps(panel, service, request_id)
        bar = panel.conversation.verticalScrollBar()
        assert bar.maximum() > 0, "没有真实溢出，这条用例就测不到长任务"

        last = lines[-1]
        expected_step = asst_cards.step_display_text(last)
        assert len(expected_step) <= plan_mod.MAX_DETAIL_ITEM_CHARS, "这条样本不该被截断"
        assert panel.state_text() == f"正在处理… · {expected_step}", (
            f"状态行没跟着最后一条播报走：{panel.state_text()!r}")
        service.activity.emit(request_id, "status", "📄 正在写入：out/中间那一份.md")
        _pump_deferred()
        assert panel.state_text().endswith("正在写入：out/中间那一份.md"), panel.state_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_a_long_step_is_clipped_in_the_state_row_and_kept_in_the_tooltip(tmp_path):
    """P1：状态行只有一行，超长步骤按 `plan.MAX_DETAIL_ITEM_CHARS` 同口径截断，
    全文进 tooltip（"卡的是哪一步"必须能查全，不是被截掉就没了）。"""
    panel, service = _panel_at(tmp_path)
    try:
        request_id = _start(panel, service)
        long_step = "📄 正在读取：一份特别长的文件名-华东区-第四季度-复盘-最终版-真的最终-2.docx"
        service.activity.emit(request_id, "status", long_step)
        _pump_deferred()

        shown_step = asst_cards.step_display_text(long_step)
        assert len(shown_step) > plan_mod.MAX_DETAIL_ITEM_CHARS, "样本必须真的超长"
        assert panel.state_text().startswith("正在处理… · "), panel.state_text()
        assert len(panel.state_text()) <= len("正在处理… · ") + plan_mod.MAX_DETAIL_ITEM_CHARS, (
            f"状态行没按同一口径截断：{panel.state_text()!r}")
        assert panel.state_label.toolTip() == shown_step, (
            f"截断之后全文必须留在 tooltip 里：{panel.state_label.toolTip()!r}")
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_state_row_keeps_updating_after_the_user_scrolls_up(tmp_path):
    """P1 + 评审 §2.1：状态行在滚动区**之外**，所以用户上翻读历史时它照常刷新。

    两个方向一起钉：① 上翻之后来的步骤行仍然改状态行；② 视口不被拽回底部
    （滚动跟随的判据本批一行都没改，这条断言是它的回归钉子）。
    """
    panel, service = _panel_at(tmp_path)
    try:
        request_id = _start(panel, service)
        _emit_steps(panel, service, request_id)
        bar = panel.conversation.verticalScrollBar()
        assert bar.maximum() > 0, "没有真实溢出就测不到上翻"

        bar.setValue(0)
        _pump_deferred()
        assert panel._stick_to_bottom is False, "上翻之后跟随必须解除（A3 的判据）"
        assert bar.value() == 0

        service.activity.emit(request_id, "status", "📄 正在读取：上翻之后到达的那一份.docx")
        _pump_deferred()
        assert panel.state_text().endswith("正在读取：上翻之后到达的那一份.docx"), (
            f"用户上翻之后状态行也必须刷新：{panel.state_text()!r}")
        assert bar.value() == 0, "状态行刷新不许把视口拽回底部"

        # 结构钉子：状态行**不在**滚动区里。下一批任何人把它挪进 `conversation`
        # （或空态滚动区）都会让这条断言立刻变红，而不是让"上翻时状态行被卷走"复活。
        assert panel.conversation.isAncestorOf(panel.state_label) is False, (
            "状态行被挪进了消息滚动区：上翻时它会被卷走")
        assert panel.empty_page.isAncestorOf(panel.state_label) is False
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ P2 pendingItems
class _ProblemRecorder:
    """只记下问题行登记了什么（`_note_pending_items` 的全部副作用就这一处）。"""

    def __init__(self) -> None:
        self.problems: dict = {}

    def _set_problem(self, key: str, text: str, *, detail: str = "") -> None:
        self.problems[str(key)] = (str(text), str(detail))

    def _clear_problem(self, key: str) -> bool:
        return self.problems.pop(str(key), None) is not None


def _inconclusive_view(pending=(PENDING,)):
    """真投影（同一份 `turn_terminal` 事件流）→ 一份终态视图（`pendingItems` 可替换）。"""
    from tests.test_assistant_harness_verification_inconclusive import (
        _inconclusive_projection,
    )

    view = _inconclusive_projection()
    assert view.pending_items == (PENDING,), view.pending_items
    return dataclasses.replace(view, pending_items=tuple(pending))


def _problem_after_pending_items(view):
    host = types.SimpleNamespace(panel=_ProblemRecorder())
    lane_mod.HarnessLane._note_pending_items(host, view)
    assert problem_notice.PROBLEM_VERIFICATION in host.panel.problems, (
        f"`pendingItems` 没上屏：{host.panel.problems}")
    return host.panel.problems[problem_notice.PROBLEM_VERIFICATION]


def test_pending_items_reach_the_problem_row_as_a_chinese_action():
    """P2：问题行那条 `detail` 的第一行是**中文可操作句**，英文原文只排在后面排查用。

    修前这条 `detail` 就是 Harness 的英文原话——"要补什么"只存在于 tooltip，
    而 tooltip 在触屏/触控板上基本不出现（评审 P2 的原话）。
    """
    title, detail = _problem_after_pending_items(_inconclusive_view())
    # 标题（那条事实的"结论面"）本批不动，钉住它免得被顺手改掉。
    assert title == lane_mod.INCONCLUSIVE_NOTICE, title

    lines = [line for line in detail.splitlines() if line.strip()]
    assert lines, "detail 不能是空串：那就等于什么都没说"
    first = lines[0]
    assert _cjk_len(first) >= 8, f"第一行不是中文可操作句：{first!r}"
    assert "判据" in first, f"第一行没点明缺的是哪条判据：{first!r}"
    # 2026-11-21「完全开放不阻塞」：这一行**不给用户布置作业**。改前它写"补法：在提交里
    # 声明一条 verification 命令"——用户根本没有那个入口（提交载荷由产品拼）。现在只说
    # 事实与后果，不指向任何设置项；其余 `pendingItems` 照旧各占一行（见下一条用例）。
    chinese_block = detail.split(report_mod.PENDING_RAW_TITLE)[0]
    assert "不会被判成完成" in chinese_block, (
        f"中文块里没说这条事实的后果：{chinese_block!r}")
    assert "没有独立核验" in chinese_block, (
        f"中文块里没说清它只是没有独立核验：{chinese_block!r}")
    for homework in ("在提交里声明", "verification 命令", "设置 → 高级", "补法："):
        assert homework not in chinese_block, (
            f"又把「补判据」当成了用户的作业（{homework}）：{chinese_block!r}")
    # 英文原文退到后面，而且没丢（排查要能查到原话）。
    assert PENDING not in chinese_block, f"英文原文还在中文块里：{chinese_block!r}"
    assert PENDING in detail, "英文原文必须保留（排查用），不许直接吞掉"
    assert detail.index(chinese_block) < detail.index(PENDING), "中文必须在英文原文之前"


def test_every_pending_item_gets_its_own_chinese_line():
    """P2：多条待办各自一行中文（不是把几条英文糊成一段）。"""
    second = "verification did not pass; the answer is a draft"
    _title, detail = _problem_after_pending_items(_inconclusive_view((PENDING, second)))
    chinese = [line for line in detail.splitlines()
               if line.strip() and _cjk_len(line) >= 8 and line.strip() != PENDING]
    assert len(chinese) == 2, detail
    assert second in detail, "第二条的英文原文同样要留着"


def test_an_unknown_pending_item_still_says_what_to_supply():
    """P2：认不出的待办也必须给一句中文可操作句（**不**许把英文直接顶到第一行）。

    Harness 侧的 `pendingItems` 是自由文本，产品不能只对"本版本认识的那一句"负责：
    认不出时说的仍然是"缺一条能判定结果的判据、怎么补"，原话附在后面。
    """
    strange = "some future harness hint nobody mapped yet: check the widget"
    _title, detail = _problem_after_pending_items(_inconclusive_view((strange,)))
    lines = [line for line in detail.splitlines() if line.strip()]
    first = lines[0]
    assert _cjk_len(first) >= 8, first
    assert "判据" in first, first
    assert strange not in first
    assert strange in detail


# ------------------------------------------------------------------ P3 inconclusive
def test_the_inconclusive_bubble_says_unjudged_not_failed():
    """P3：气泡节点按档取「未判定：」，结论行写终态自己那句（不是"这一轮没做成"）。"""
    bubble = asst_cards.AssistantBubble(
        asst_cards.ROLE_ASSISTANT, "写完了，但没有任何判据。")
    try:
        bubble.inconclusive(INCONCLUSIVE_STATE,
                            "为什么：no verification spec was supplied")
        assert "未判定：" in bubble.runtime_row.accessibleDescription()
        assert bubble.runtime_text.text() == INCONCLUSIVE_STATE
        assert "没做成" not in bubble.runtime_text.text()
        assert not bubble.steps_text(), "没有真实步骤时不伪造一条终态步骤"
        assert bubble.conclusion() == INCONCLUSIVE_STATE, bubble.conclusion()
    finally:
        bubble.deleteLater()
        _pump_deferred()


def test_the_inconclusive_terminal_in_the_panel_writes_the_conclusion_once(tmp_path):
    """P3：面板这条路径**单写**——结论行只落一次，节点说「未判定」。

    修前是 `fail()` 写一次（"这一轮没做成。"）面板再写一次，前一句被覆盖；屏上留下的
    节点与结论彼此相反。四值仍是 `failed`：没有第五个终态、没有新 outcome。
    """
    panel, service = _panel_at(tmp_path)
    try:
        _start(panel, service)
        bubble = panel._bubbles[-1]
        writes: list = []
        original = bubble.set_conclusion

        def _record(*args, **kwargs):
            writes.append(args)
            return original(*args, **kwargs)

        bubble.set_conclusion = _record
        report = report_mod.TerminalReport(
            code=reason.REASON_VERIFICATION_INCONCLUSIVE, outcome="failed",
            state_text=INCONCLUSIVE_STATE, kind="failed",
            headline=report_mod.headline_for(reason.REASON_VERIFICATION_INCONCLUSIVE),
            detail="")
        settle = types.SimpleNamespace(report=report, known=True)
        panel._show_terminal(bubble, settle, outcome="failed", count=0, delivered=True,
                             journal=None)
        _pump_deferred()

        assert len(writes) == 1, f"结论行被写了 {len(writes)} 次（必须只写一次）"
        assert writes[0][0] == report.headline, writes[0]
        assert "未判定：" in bubble.runtime_row.accessibleDescription()
        assert bubble.runtime_text.text() == report.headline
        assert not bubble.steps_text(), "零真实步骤时不补一条终态步骤"
        # 四值没变：状态行照旧是"无法判定"这一档，配色仍是 failed。
        assert panel.state_text() == INCONCLUSIVE_STATE, panel.state_text()
        assert report.outcome == "failed", "没有第五个终态：inconclusive 仍是 failed"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_harness_terminal_routing_keeps_the_four_verdicts_apart():
    """P3：Harness 那条路（评审截图 03 的真实来源）同源判据，且四值分流不串档。"""
    view = _inconclusive_view()
    assert lane_mod.bubble_terminal_verb(view) == "inconclusive", (
        f"Harness 终态的落地方式认错了：{lane_mod.bubble_terminal_verb(view)!r}")
    failed = types.SimpleNamespace(
        terminal_state="failed", reason_codes=(reason.REASON_FAILED,),
        job_view=lambda: {"status": jobs_mod.STATUS_FAILED})
    assert lane_mod.bubble_terminal_verb(failed) == "fail"
    cancelled = types.SimpleNamespace(
        terminal_state="cancelled", reason_codes=(),
        job_view=lambda: {"status": jobs_mod.STATUS_CANCELLED})
    assert lane_mod.bubble_terminal_verb(cancelled) == "stopped"
    done = types.SimpleNamespace(
        terminal_state="completed", reason_codes=(reason.REASON_NORMAL_END,),
        job_view=lambda: {"status": jobs_mod.STATUS_DONE})
    assert lane_mod.bubble_terminal_verb(done) == "finish"


# ------------------------------------------------------------------ P6 取消态去重
def test_the_cancelled_bubble_says_it_once():
    """P6：同一个气泡里"停下"只说一次——结论行不再复述（正文末那处标记保留）。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "写到一半。")
    try:
        bubble.stopped()
        assert bubble.conclusion() == "", f"结论行还在复述取消：{bubble.conclusion()!r}"
        assert "停下了" in bubble.runtime_text.text(), bubble.runtime_text.text()
        assert asst_cards.STOPPED_STEP not in bubble.steps_text(), "运行态已有终态，不再补一条步骤"
        said = [text for text in _shown_texts(bubble) if "停下" in text]
        assert len(said) == 1, f"气泡里「停下」说了 {len(said)} 遍：{said}"
    finally:
        bubble.deleteLater()
        _pump_deferred()


def test_the_cancelled_turn_still_lands_on_disk_as_stopped(tmp_path):
    """P6：去掉结论行之后，"这一轮被停下"仍然**落盘可判**（正文末标记还在）。"""
    panel, service = _panel_at(tmp_path)
    try:
        request_id = _start(panel, service, "把下载文件夹归档")
        service.delta.emit(request_id, "我先看看有哪些文件……")
        service.stopped.emit(request_id)
        _pump_deferred()
        assert panel.state_text() == report_mod.STOPPED_STATE, panel.state_text()
        messages = list(getattr(panel.session, "messages", ()) or ())
        assert messages, "停下的一轮也必须落盘（否则重开会以为回复丢了）"
        last = messages[-1]
        content = str(getattr(last, "content", ""))
        assert report_mod.TERMINAL_STOPPED_MARK in content, (
            f"正文末标记丢了，重开就判不出停止态：{content!r}")
        assert report_mod.terminal_state_of(content) == "stopped"
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_empty_state_is_centered_below_the_header(tmp_path):
    panel, _service = _panel_at(tmp_path)
    try:
        assert panel.empty_state_visible()
        empty = panel.empty_state
        holder = empty._holder
        viewport = panel.empty_page.viewport()
        top = holder.mapTo(viewport, QPoint()).y()
        bottom = top + holder.height()
        assert top >= empty.layout().contentsMargins().top()
        assert bottom <= viewport.height() - 48
        assert empty.layout().contentsMargins().bottom() == 48
        assert abs(top + bottom - viewport.height()) <= 48
    finally:
        panel.deleteLater()
        _pump_deferred()


# --------------------------------- W66 B4 状态行：重试紧跟文字（2026-11-18 台账 §B ④）
#: 一条**真的会长到换行**的失败原因：中文 + 长 URL + 三段无空格的长串（`wordWrap`
#: 对没有空格的串只能在字符间断开，这正是旧实现里"要么整行铺开、要么被裁"的样本）。
STATE_ROW_LONG_REASON = (
    "上一轮失败 · 连不上 https://api.example.com/v1/chat/completions（timed out after 60s）；"
    "另外一个同样长的原因：LOCALAPPDATA/dsh-pet/assistant/turns/2026-11-18/"
    "turn-0123456789abcdef0123456789abcdefABCDEF0123456789abcdef0123456789.jsonl"
)


def _state_row_geometry(panel):
    """（文字右边缘, 重试左边缘, 状态行宽）——同一份量法给下面两条用例。

    量的是**文字的右边缘**而不是 label 的右边缘：改前 label 吃着 stretch 撑满整行，
    控件右边紧挨着重试，看起来像"紧跟"，屏上文字与重试之间其实空了 400 多像素。
    """
    from PySide6.QtGui import QFontMetrics

    label = panel.state_label
    action = panel.state_action
    row = label.parentWidget()
    left = label.mapTo(row, QPoint(0, 0)).x()
    text_right = left + QFontMetrics(label.font()).horizontalAdvance(label.text())
    return text_right, action.mapTo(row, QPoint(0, 0)).x(), row.width()


def test_the_retry_button_trails_the_state_text_instead_of_the_row_edge(tmp_path):
    """B4：失败态那枚「重试」**紧跟在状态文字后面**，不再被推到状态行最右端。

    改前实测（940×680 / 1200×800，`evidence/45/H0-W66-state-row-gap-2026-11-18.md`）：
    文字右边缘 → 重试左边缘 = **461px / 555px**（用户说的"中间约 400px 空白"）。
    改后判据：这一档间隙 ≤ 16px（一个字符的视觉间距），且重试在行的左半部分。
    """
    for width in (940, 1200):
        panel, service = _panel_at(tmp_path, width=width, height=800)
        try:
            request_id = _start(panel, service)
            service.error.emit(request_id, "timed out after 60s")
            _pump_deferred()
            assert panel.state_action.isVisible(), "失败态要有重试"
            assert panel.state_text(), panel.state_text()
            text_right, action_left, row_width = _state_row_geometry(panel)
            gap = action_left - text_right
            assert 0 <= gap <= 16, (
                f"{width} 档：文字右边缘 {text_right} → 重试 {action_left} 差了 {gap}px")
            assert action_left < row_width / 2, (
                f"{width} 档：重试还贴在行右端（{action_left} / {row_width}）")
        finally:
            panel.deleteLater()
            _pump_deferred()


def test_a_long_failure_reason_still_wraps_across_the_whole_row(tmp_path):
    """B4 回归：给状态文字**宽度上限**之后，长失败原因**仍然整行换行**、一个字都不丢。

    这条与上一条是同一条验收的两半：只收紧宽度（要求重试紧跟文字）会把长原因挤成
    一小截窄条；只保证换行（要求整行铺开）就回到"重试在行右端"。两半同时成立才是修好。
    """
    from PySide6.QtGui import QFontMetrics

    panel, service = _panel_at(tmp_path)
    try:
        request_id = _start(panel, service)
        service.error.emit(request_id, "timed out after 60s")
        _pump_deferred()
        panel._set_state(STATE_ROW_LONG_REASON, kind=asst_panel.STATE_FAILED)
        _pump_deferred()

        label = panel.state_label
        row = label.parentWidget()
        assert panel.state_text() == STATE_ROW_LONG_REASON, "状态行不许把原因截成半句"
        assert label.width() >= row.width() * 0.8, (
            f"长原因没有整行铺开（{label.width()} / {row.width()}）")
        lines = max(1, round(label.height() / QFontMetrics(label.font()).lineSpacing()))
        assert lines >= 2, f"长原因没有换成多行（{label.height()}px = {lines} 行）"
        # 换行之后文字不是一个矩形，"右边缘"就是这一格自己的右边缘：重试不许压在上面。
        label_right = label.mapTo(row, QPoint(0, 0)).x() + label.width()
        _text_right, action_left, _row_width = _state_row_geometry(panel)
        assert action_left >= label_right, (action_left, label_right)
    finally:
        panel.deleteLater()
        _pump_deferred()
