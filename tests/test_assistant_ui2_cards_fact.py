# -*- coding: utf-8 -*-
"""第二轮 UI 复审（claude-opus-5-5）落在助手消息卡上的三条缺陷的机器判据。

**P0-1（信任级）**：失败卡上「文件有没有被动过」那一句曾经按**图标**判——`📁` 同时是
`fs_list`（读）和 `fs_mkdir`/`fs_copy`（写），`📄` 同时是 `web_fetch`（读）和
`fs_pdf_create`（写）。于是真的复制/新建/生成了文件的那一轮，卡上写的是「只做了查看和
读取，文件没有被改动」（复审用真实进度图标逐个测：`fs_copy`/`fs_mkdir`/`fs_pdf_create`
→ 「只做了查看和读取」；`fs_delete`/`fs_office_edit`/`todo_write` → 「还没有调用任何
工具」）。判据现在改成**按工具种类**（`agent_progress.TOOL_SPECS` 的 `kind`），图标表
只剩"这个 glyph 配哪个图标"一件事，不再进判据。

**P1-4**：`⏰`/`🗑️`/`🗑`/`📝`/`📋` 五个播报 glyph 没进图标表——提醒步骤落到通用工具箱
图标（读起来像"被禁止"），删除/改文档/更新任务账本把 emoji 原样显示在步骤文字里
（截图：「⊘ 🗑 已移入删除区」）。

**P1-5**：没有正文的失败卡里 `self.body` 是空 QLabel 但仍可见，在「技术详情」与
「复制/重试」之间留约 32px 空白（探针 `body '' hidden False (0,79,518,18)`）。

判据只读*上屏事实*与公开函数：`file_fact` 是公开入口，播报行一律由**真实播报器**
（`agent_progress.ProgressNarrator`）渲染，不手写假行——手写的话测的是我对行格式的
想象，不是用户真会看到的那一行。
"""

from __future__ import annotations

import os

import json
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.chat import agent_progress as ap  # noqa: E402
from pet.chat import agent_tools as at  # noqa: E402
from pet.chat import providers as pv  # noqa: E402
from pet.chat import tool_execution as tx  # noqa: E402
from pet.chat.models import ProviderConfig  # noqa: E402

app = QApplication.instance() or QApplication([])

NO_STEP_FACT = "还没有调用任何工具，文件没有被改动。"
READ_ONLY_FACT = "只做了查看和读取，文件没有被改动。"

#: 判据只认这两档（读类工具：`KIND_READ` / `KIND_SEARCH`）；其余一律"不确定"。
READ_KINDS = (ap.KIND_READ, ap.KIND_SEARCH)

TOOLS = sorted(ap.TOOL_SPECS)
WRITE_TOOLS = [tool for tool in TOOLS if ap.TOOL_SPECS[tool].kind not in READ_KINDS]
READ_TOOLS = [tool for tool in TOOLS if ap.TOOL_SPECS[tool].kind in READ_KINDS]


def _narrated(tool: str) -> list[str]:
    """让真实播报器渲染一次"开始 + 成功"：返回用户真会在步骤条上看到的那两行。"""
    narrator = ap.ProgressNarrator()
    args: dict = {}
    lines = list(narrator.narrate(ap.start_progress(tool, args)))
    lines += list(narrator.narrate(ap.result_progress(tool, args, ok=True)))
    return lines


def _pump() -> None:
    from tests.test_assistant_panel import _pump_deferred

    _pump_deferred()


# ---------------------------------------------------------------- P0-1 判据按工具种类
def test_both_groups_are_real_samples_not_empty():
    """样本量守卫：两张表都不许是空的（否则下面两个参数化用例会"零条全绿"）。"""
    assert len(WRITE_TOOLS) >= 10, WRITE_TOOLS
    assert len(READ_TOOLS) >= 6, READ_TOOLS


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_write_or_run_step_never_claims_the_files_were_untouched(tool):
    """写类/执行类工具播报过之后，「文件没被改动」一个字都不许说。

    这一条就是复审的复现：`📁`（复制/新建目录）与 `📄`（生成 PDF）在旧代码里落在
    "只读"那一组，`🗑️`/`📝`/`📋` 旧代码根本不认识 glyph——三种情形都会让卡上出现
    假话。判据改成工具种类之后，`file_fact` 对它们一律返回空串（不确定就不说）。
    """
    lines = _narrated(tool)
    assert lines, tool
    assert asst_cards.file_fact(lines) == "", (tool, lines)


@pytest.mark.parametrize("tool", READ_TOOLS)
def test_a_read_only_turn_still_says_the_files_were_not_touched(tool):
    """反向守卫：只读类工具的那一句**不能一起消失**（否则等于把真话也删了）。

    判据收紧不等于把文案收掉：一轮全是读/搜的时候，那句话仍然要出来。
    """
    lines = _narrated(tool)
    assert lines, tool
    assert asst_cards.file_fact(lines) == READ_ONLY_FACT, (tool, lines)


def test_the_reviewed_scenario_delete_then_copy_then_timeout_says_nothing():
    """复审真机复现：先移入删除区一张照片、再复制一个文件夹、然后网络超时。"""
    narrator = ap.ProgressNarrator()
    lines: list[str] = []
    for tool, args in (("fs_delete", {"path": "照片.jpg"}), ("fs_copy", {"path": "相册"})):
        lines += list(narrator.narrate(ap.start_progress(tool, args)))
        lines += list(narrator.narrate(ap.result_progress(tool, args, ok=True)))
    assert any("移入删除区" in line for line in lines), lines
    assert any("复制" in line for line in lines), lines
    assert asst_cards.file_fact(lines) == "", lines


@pytest.mark.parametrize("line", [
    "⏹ 已停下，这一轮没做完",
    "…后面还有步骤，先不逐条报了",
    "已按用户要求停下（未完成）",
])
def test_a_step_that_cannot_be_identified_says_nothing(line):
    """认不出的步骤一律"不说"：停下/截断这些行背后可能正是一次被中断的写操作。"""
    assert asst_cards.file_fact([line]) == ""


def test_the_no_tool_line_only_appears_when_there_are_no_steps_at_all():
    """「还没有调用任何工具」只在**完全没有步骤**时出现，不用它替"认不出"顶包。"""
    assert asst_cards.file_fact([]) == NO_STEP_FACT
    assert asst_cards.file_fact(["失败：这一轮没做成。"]) == NO_STEP_FACT
    # 一轮里既有读也有认不出的行：既不能说"没调工具"，也不能说"没改文件"
    assert asst_cards.file_fact(["📁 正在查看目录：相册", "🗑 已移入删除区 照片.jpg"]) == ""


def test_the_verb_table_has_no_cross_kind_ambiguity():
    """(glyph, 动作名) → 种类必须是函数：同一个键落在两个种类上就说明反查表要重做。"""
    seen: dict = {}
    for tool, spec in ap.TOOL_SPECS.items():
        for verb in (spec.label, spec.done):
            if not verb:
                continue
            kinds = seen.setdefault((spec.glyph, verb), set())
            kinds.add(spec.kind)
    bad = {key: kinds for key, kinds in seen.items() if len(kinds) > 1}
    assert bad == {}, bad


def test_the_glyph_groups_are_not_the_criterion_any_more():
    """图标分组不再有判据权：`📁` 在"只读"组里，但复制必须仍然说得清楚。"""
    assert "📁" in asst_cards._READ_ONLY_GLYPHS
    assert asst_cards.file_fact(["📁 正在复制：相册"]) == ""


# ---------------------------------------------------------------- P1-4 步骤图标
@pytest.mark.parametrize("line,name", [
    ("⏰ 查看定时任务：整理照片", "todo"),
    ("⏰ 已建一条定时任务：每天九点", "todo"),
    ("🗑️ 已移入删除区 照片.jpg", "clear"),
    ("🗑 已移入删除区 照片.jpg", "clear"),
    ("📝 正在改文档：季度总结.docx", "edit"),
    ("📋 账本更新完", "todo"),
])
def test_new_step_glyphs_have_a_real_icon(line, name):
    """提醒/删除/改文档/任务账本四个 glyph 都要有语义图标，不许落到通用工具箱。"""
    assert asst_cards.step_icon_name(line) == name


@pytest.mark.parametrize("line,text", [
    ("🗑 已移入删除区 照片.jpg", "已移入删除区 照片.jpg"),
    ("🗑️ 已移入删除区 照片.jpg", "已移入删除区 照片.jpg"),
    ("📝 正在改文档：季度总结.docx", "正在改文档：季度总结.docx"),
    ("📋 账本更新完", "账本更新完"),
])
def test_new_step_glyphs_do_not_leak_the_emoji_into_the_step_text(line, text):
    """emoji 只做分类，不许出现在步骤文字里（复审截图「⊘ 🗑 已移入删除区」）。"""
    assert asst_cards.step_display_text(line) == text


def test_a_delete_step_renders_the_status_symbol_and_no_emoji_on_screen():
    """删除行用统一状态符号，不再创建类型图标，也不把 emoji 带上屏。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "改完了。")
    try:
        bubble.add_step("🗑️ 已移入删除区 照片.jpg")
        bubble.resize(700, 200)
        bubble.show()
        _pump()
        row = bubble.steps._rows[0]
        assert row.findChild(QLabel, "assistant-step-icon") is None
        # 状态是自绘图形（2026-11-21 清账），不是 ✓/✕/●/○ 字体字符
        from pet.assistant.status_glyph import StatusGlyph

        glyph = row.findChild(StatusGlyph)
        assert glyph is not None and glyph.state() in {
            "done", "running", "failed", "stopped", "pending"}
        assert not [label.text() for label in row.findChildren(QLabel)
                    if set(label.text()) & set("✓✕●○")]
        for label in bubble.findChildren(QLabel):
            for glyph in set(asst_cards._STEP_GLYPHS) - {"✓", "✕", "●", "○", "·", "…", "→"}:
                assert glyph not in label.text(), (label.objectName(), label.text())
    finally:
        bubble.hide()
        bubble.deleteLater()


# ---------------------------------------------------------------- P1-5 空正文留白
#: 失败卡上「技术详情」与动作行之间允许的最大空白：布局自身的 8px 间距 + 取整余量。
GAP_LIMIT = 12


def _failed_card_without_text() -> asst_cards.AssistantBubble:
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    bubble.setStyleSheet(theme.stylesheet(None))
    bubble.fail("连不上模型服务（超时），这一轮没做成。")
    bubble.resize(700, 260)
    bubble.show()
    _pump()
    return bubble


def test_a_failed_card_without_text_hides_the_empty_body_line():
    """没有正文的失败卡不许留一条空正文行（探针 `body '' hidden False (0,79,518,18)`）。"""
    bubble = _failed_card_without_text()
    try:
        assert bubble.body.text() == ""
        assert bubble.body.isHidden()
        visible = [widget for widget in bubble._body_widgets if not widget.isHidden()]
        assert visible == [], "正文盒里还有可见控件"
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_a_failed_card_without_text_has_no_dead_gap_before_the_action_row():
    """失败卡默认折叠原始错误、展开钮可见、动作行常驻；相邻空隙都不超过布局间距。"""
    bubble = _failed_card_without_text()
    try:
        from PySide6.QtWidgets import QApplication
        bubble.set_hovered(False)
        if QApplication.focusWidget() is not None:
            QApplication.focusWidget().clearFocus()
        bubble._sync_action_row()
        assert not bubble.detail_toggle.isHidden()
        assert bubble.details_expanded() is False
        assert not bubble.action_row.isHidden()
        assert bubble.copy_button.graphicsEffect().opacity() == 0.0
        assert bubble.copy_button.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        bottom = bubble.runtime_row.mapTo(bubble.surface, bubble.runtime_row.rect().bottomLeft()).y()
        toggle_top = bubble.detail_toggle.mapTo(
            bubble.surface, bubble.detail_toggle.rect().topLeft()).y()
        gap = toggle_top - bottom - 1
        assert 0 <= gap <= GAP_LIMIT, (gap, bubble.body.isHidden())
        bubble.detail_toggle.click()
        _pump()
        assert bubble.details_expanded() is True
        toggle_bottom = bubble.detail_toggle.mapTo(
            bubble.surface, bubble.detail_toggle.rect().bottomLeft()).y()
        detail_top = bubble.detail_label.mapTo(
            bubble.surface, bubble.detail_label.rect().topLeft()).y()
        assert 0 <= detail_top - toggle_bottom - 1 <= GAP_LIMIT
    finally:
        bubble.hide()
        bubble.deleteLater()


def test_a_card_with_text_still_shows_its_body():
    """反向守卫：有正文时正文照旧可见（不许把它一并藏掉）。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    bubble.setStyleSheet(theme.stylesheet(None))
    try:
        bubble.finish("归档完了。")
        bubble.resize(700, 220)
        bubble.show()
        _pump()
        assert not bubble.body.isHidden()
        assert bubble.body.text()
        # 追加正文与清空正文两个方向都要跟上
        bubble.set_content("")
        assert bubble.body.isHidden()
        bubble.append_text("又补一句。")
        assert not bubble.body.isHidden()
    finally:
        bubble.hide()
        bubble.deleteLater()


#: P2-a（第三轮复审）：人设播报由模型自由写，`_start_line` 把它渲染成 `{glyph} {voice}`
#: ——与工具自己的完成行同一个形状。所以"某一档工具的播报能不能被认成读"只能按
#: **完成词是否专属**判（见 `tests/test_chat_agent_progress.py` 的同名守卫）。
SCHEDULE_WRITE_TOOLS = ("schedule_create", "schedule_cancel", "schedule_pause",
                        "schedule_resume")
#: 复审给的那三种会触发匹配的说法：`看完了` 后面是空格 / 冒号 / 直接结束
#: （全角逗号或句号不触发，因为 `step_tool_kind` 只认这三种分隔）。
NARRATIONS = ("看完了 这一桌的安排", "看完了：今天的不动它们", "看完了")


def test_a_narrated_schedule_tool_never_reads_as_read_only():
    """P2-a：可挂播报的定时任务写类工具，播报行不许被认成"读"、更不许写成只读事实。

    旧实现：`⏰` 下 `schedule_list` 的完成词是 `看完了`，而 `schedule_create/cancel/
    pause/resume` 允许挂人设播报 ⇒ 播报恰好以 `看完了` 开头、这一轮又在结果行之前失败
    （复审：682 种组合里还剩 8 种），失败卡就写下「只做了查看和读取，文件没有被改动」。
    后半句其实对（定时任务不是用户文件），前半句错：那一轮明明动了东西。
    """
    for tool in SCHEDULE_WRITE_TOOLS:
        for narration in NARRATIONS:
            assert ap.attach_voice(ap.start_progress(tool, {}), narration).voice == narration, (
                f"{tool} 这一档本来就允许挂播报", narration)
            lines = ap.ProgressNarrator().narrate(
                ap.attach_voice(ap.start_progress(tool, {}), narration))
            assert lines, (tool, narration)
            kinds = {asst_cards.step_tool_kind(line) for line in lines}
            assert not (kinds & set(READ_KINDS)), (tool, narration, lines, kinds)
            assert asst_cards.file_fact(lines) != READ_ONLY_FACT, (tool, narration, lines)


# ---------------------------------------------------------------- F1 真实回合形状
#: 真实回合的**第一条**活动行：`pet/chat/providers.py::_tool_rounds` 在规划之前直接发一条
#: `StreamEvent('status')`，所以**每个**真实回合都有它。面板把它当步骤行收进步骤条
#: （`cards.line_is_step` 为真），于是它跟着其它步骤行一起进 `file_fact`——而
#: `step_tool_kind` 认不出它（它不是工具播报），F1 就是这句编排行把整句真话顶掉了：
#: 失败卡上「只做了查看和读取，文件没有被改动」在真实路径上永远不出现。
ORCH_START = "正在判断是否需要使用工具…"

#: `providers` 自己写的其它编排/状态行（在判断 / 在回答 / 预算与轮数上限 / 无需工具）。
#: 它们与 `ORCH_START` 同类：既不代表动过文件，也不代表没动。
ORCH_SAMPLES = (
    ORCH_START,
    "正在判断是否需要联网…",
    "已获取资料，正在组织回答…",
    "工具有失败，正在按失败事实回答…",
    "已获取截图描述，正在组织回答…",
    "无需工具，直接回答",
    "无需联网，直接回答",
    "工具调用不可用（连接超时），将直接回答",
    "第 2 轮工具调用失败（连接超时），改用已有资料回答",
    "工具阶段的时间预算用完了（90 秒），不再继续规划；已经拿到的资料照常用",
    "　已达工具调用轮数上限（6 轮），先按现有资料回答",
    "上下文超出模型上限，已把 12 条早期历史压缩成摘要，重试一次",
    "主模型没响应（连接超时），已切到「deepseek-v4-flash」重试一次",
)

#: 认不出的**步骤**行（停下/截断/面板自己写的）：它们背后可能正是一次被中断的写操作，
#: 判据必须保持"不说"。这三条与编排行一起进来时也不许把真话放出来。
UNIDENTIFIED_STEPS = (
    "⏹ 已停下，这一轮没做完",
    "…后面还有步骤，先不逐条报了",
    "已按用户要求停下（未完成）",
)


class _ScriptedPlanner(pv.OpenAICompatibleProvider):
    """只替换网络（planner 的 JSON 是脚本），工具执行/播报/事件序列全是真的。"""

    def __init__(self, script) -> None:
        self.script = [list(batch) for batch in script]

    def _complete_json(self, payload, config, response_holder):
        if not self.script:
            return {"content": "", "tool_calls": []}
        batch = self.script.pop(0)
        return {"content": "", "tool_calls": [
            {"id": f"k{index}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            for index, (name, args) in enumerate(batch)
        ]}


def _stub_tool(name: str, *, read_only: bool = True, concurrent_safe: bool = True):
    """替身 handler，**工具名是真的**：播报口径因此走真实 `TOOL_SPECS`。"""

    def handler(args):
        return at.ToolOutcome(f"{name} 完成", True, (), "")

    return at.ToolSpec(name, f"{name} 的说明", {"type": "object", "properties": {}},
                       handler, read_only=read_only, concurrent_safe=concurrent_safe,
                       cancel=tx.CANCEL_PRECHECK, timeout_s=10.0)


def _real_turn_lines(*, read_only: bool) -> list[str]:
    """真实回合的活动行（用户会在步骤条上看到的那些，按产生顺序）。"""
    if read_only:
        registry = at.ToolRegistry([_stub_tool("fs_list"), _stub_tool("fs_read")])
        script = [[("fs_list", {"path": "相册"}), ("fs_read", {"path": "笔记.txt"})]]
    else:
        registry = at.ToolRegistry([
            _stub_tool("fs_copy", read_only=False, concurrent_safe=False)])
        script = [[("fs_copy", {"path": "相册"})]]
    provider = _ScriptedPlanner(script)
    config = ProviderConfig("turn", base_url="http://127.0.0.1:1", model="turn")
    events = provider._tool_rounds([{"role": "user", "content": "开始"}], config,
                                  threading.Event(), None, registry)
    lines: list[str] = []
    while True:
        try:
            event = next(events)
        except StopIteration:
            break
        if event.kind == "status":
            lines.append(event.text)
    return lines


def _visible_text(widget) -> str:
    """这一格里**屏幕上看得到**的全部文字（隐藏控件不算）。"""
    return "\n".join(label.text() for label in widget.findChildren(QLabel)
                     if not label.isHidden() and label.text().strip())


def test_a_real_turn_opens_with_the_orchestration_line_and_it_is_no_tool_line():
    """前提守卫：真实回合首行是编排（认不出工具种类），但它**是**一条步骤行。

    这两条事实合起来就是 F1 的成因：面板把它收进步骤条，`file_fact` 却按"认不出的
    工具"处理——整句真话被它顶掉。
    """
    lines = _real_turn_lines(read_only=True)
    assert lines[0] == ORCH_START, lines
    assert asst_cards.step_tool_kind(lines[0]) == "", lines
    assert asst_cards.line_is_step(lines[0]) is True, lines


def test_a_real_read_only_turn_still_says_the_files_were_not_touched():
    """F1：真实形状的只读回合，那句真话必须出来（旧代码这里返回空串）。"""
    lines = _real_turn_lines(read_only=True)
    kinds = [asst_cards.step_tool_kind(line) for line in lines[1:]]
    assert kinds and set(kinds) <= set(READ_KINDS), lines
    assert asst_cards.file_fact(lines) == READ_ONLY_FACT, lines


def test_a_real_write_turn_never_claims_the_files_were_untouched():
    """反方向不许松：真实形状的写类回合，这句假话一个字都不许出现。"""
    lines = _real_turn_lines(read_only=False)
    assert any(asst_cards.step_tool_kind(line) not in READ_KINDS for line in lines[1:]), lines
    assert asst_cards.file_fact(lines) == "", lines


@pytest.mark.parametrize("line", ORCH_SAMPLES)
def test_a_turn_made_only_of_orchestration_lines_says_nothing(line):
    """全是编排行（没有任何真实工具）→ 两句话都不许说。

    「还没有调用任何工具」只在**完全没有步骤**时出现；拿它替"只有编排行"顶包是新的
    欠报（这一轮可能真的动过东西，只是那一行没在这一批里）。
    """
    assert asst_cards.file_fact([line]) == "", line
    assert asst_cards.file_fact([ORCH_START, line]) == "", line


@pytest.mark.parametrize("line", ORCH_SAMPLES)
def test_an_orchestration_line_cannot_erase_the_read_only_fact(line):
    """编排行插在真实回合里（前面/后面）都不许把真话顶掉。"""
    read_only = _real_turn_lines(read_only=True)
    assert asst_cards.file_fact(read_only + [line]) == READ_ONLY_FACT, line
    assert asst_cards.file_fact([line] + read_only) == READ_ONLY_FACT, line


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_write_tool_after_the_orchestration_line_still_says_nothing(tool):
    """上轮那条守卫换到真实形状：写类/执行类工具 + 编排行，仍然一律空串。"""
    lines = [ORCH_START] + _narrated(tool)
    assert asst_cards.file_fact(lines) == "", (tool, lines)


@pytest.mark.parametrize("line", UNIDENTIFIED_STEPS)
def test_an_unidentified_step_next_to_an_orchestration_line_still_says_nothing(line):
    """认不出的**步骤**行（停下/截断）不许被编排行"豁免"——它的安全档不许放松。"""
    assert asst_cards.file_fact([ORCH_START, line]) == "", line
    read_only = _real_turn_lines(read_only=True)
    assert asst_cards.file_fact(read_only + [line]) == "", line


#: 编排行不许靠某一句硬编码认出（F1 的第一版就是这么写坏的）：整张 TOOL_SPECS 里
#: 每个工具的真实播报行都必须**不**被当编排。
def test_no_tool_broadcast_line_is_mistaken_for_an_orchestration_line():
    for tool in TOOLS:
        for line in _narrated(tool):
            assert not ap.is_orchestration_line(line), (tool, line)


# ---------------------------------------------------------------- F1 部署版形状端到端
def _failed_card(tmp_path, lines, *, request_text: str = "看看下载里有什么"):
    """走真实面板：真实回合的播报行 → 失败 → 卡上到底写了什么。"""
    from tests.test_assistant_panel import _panel as build
    from tests.test_assistant_panel import _send

    panel, service, _cfg = build(tmp_path)
    rid = _send(panel, service, request_text)
    for line in lines:
        service.activity.emit(rid, "status", line)
    app.processEvents()
    service.error.emit(rid, "网络连接失败：timed out")
    app.processEvents()
    return panel, panel._bubbles[-1]


def test_a_real_read_only_failure_card_shows_the_read_only_fact(tmp_path):
    """只读事实仍进入持久化/复制数据，但不在失败运行态下面再叠一张旧卡。"""
    panel, bubble = _failed_card(tmp_path, _real_turn_lines(read_only=True))
    try:
        assert bubble.state() == asst_cards.STATE_FAILED
        assert bubble.file_fact() == READ_ONLY_FACT
        assert bubble.file_fact_label.isHidden()
        assert bubble.file_fact_label.text() == READ_ONLY_FACT
        assert READ_ONLY_FACT in bubble.details_text()
    finally:
        panel.deleteLater()
        _pump()


def test_a_real_write_failure_card_says_nothing_about_untouched_files(tmp_path):
    """部署版形状：真实写类回合 + 失败 → 卡上**没有**任何"文件没有被改动"。"""
    panel, bubble = _failed_card(tmp_path, _real_turn_lines(read_only=False))
    try:
        assert bubble.state() == asst_cards.STATE_FAILED
        assert bubble.file_fact() == ""
        assert bubble.file_fact_label.isHidden()
        assert "文件没有被改动" not in _visible_text(bubble)
    finally:
        panel.deleteLater()
        _pump()


def test_a_real_turn_with_no_tool_at_all_says_nothing_on_the_card(tmp_path):
    """真实回合只有编排行（没调任何工具）就失败 → 两句话都不上屏（宁可不说）。"""
    lines = [ORCH_START, "无需工具，直接回答"]
    panel, bubble = _failed_card(tmp_path, lines)
    try:
        assert bubble.state() == asst_cards.STATE_FAILED
        assert bubble.file_fact() == ""
        assert bubble.file_fact_label.isHidden()
        shown = _visible_text(bubble)
        assert "文件没有被改动" not in shown
        assert "还没有调用任何工具" not in shown
    finally:
        panel.deleteLater()
        _pump()


# ------------------------------------------------- 工具行：动作与参数分层 + 图标不撒谎
def _tool_row(bubble):
    rows = list(bubble.steps._rows)
    assert rows, "没有步骤行"
    return rows[0]


def _row_texts(bubble):
    return [label.text() for label in bubble.steps.findChildren(QLabel, "assistant-step-text")]


def test_a_tool_row_reads_action_then_parameter_not_a_debug_call():
    """行文是「读取 · 项目笔记.md」——动作与参数分层，不是 `读取(项目笔记.md)` 这种调用式。

    改前那一行是 `f"{verb}({parameter})"`：括号 + 紧贴的英文句法读起来像调试输出
    （ops5.5 复核 ⑥）。缝在这一处格式化，改的也是它，不是截图。
    """
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "读完了。")
    try:
        bubble.upsert_tool({"operation_id": "op-read", "turn_id": "turn:1",
                            "tool_name": "fs.read", "state": "committed",
                            "outcome": "succeeded", "text": "读取 项目笔记.md"})
        bubble.steps.expand()
        texts = _row_texts(bubble)
        assert "读取 · 项目笔记.md" in texts, texts
        assert not [text for text in texts if "(" in text or "（" in text], texts
    finally:
        bubble.deleteLater()


def test_a_tool_row_keeps_its_parameter_when_the_line_has_parens():
    """参数自己带括号时也不再加一层：`读取 · 笔记(备份).md`（括号是内容，不是句法）。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
    try:
        bubble.upsert_tool({"operation_id": "op-read2", "turn_id": "turn:1",
                            "tool_name": "fs.read", "state": "committed",
                            "outcome": "succeeded", "text": "读取 笔记(备份).md"})
        bubble.steps.expand()
        texts = _row_texts(bubble)
        assert "读取 · 笔记(备份).md" in texts, texts
    finally:
        bubble.deleteLater()


def test_the_tool_kind_icon_is_drawn_only_for_known_kinds():
    """认得出工具种类才画图标；认不出**不画**兜底方块（状态已由 StatusGlyph 表达）。"""
    # 名称映射本身（纯函数，不建控件）
    assert asst_cards.tool_icon_name("fs.read", "读取 项目笔记.md") != ""
    assert asst_cards.tool_icon_name("fs.search", "搜索 待办") != ""
    assert asst_cards.tool_icon_name("fs.write", "写入 项目笔记.md") != ""
    names = {asst_cards.tool_icon_name(tool, "")
             for tool in ("fs.read", "fs.search", "fs.write")}
    assert len(names) == 3, ("三种工具必须是三枚不同的图标", names)
    assert asst_cards.tool_icon_name("fs.date", "看看时间") == "", (
        "认不出的工具返回空串——过去一律落到同一个 `tools` 方块")

    def icon_of(tool_name):
        bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "")
        try:
            bubble.upsert_tool({"operation_id": f"op-{tool_name}", "turn_id": "turn:1",
                                "tool_name": tool_name, "state": "committed",
                                "outcome": "succeeded", "text": "读取 项目笔记.md"})
            bubble.steps.expand()
            row = _tool_row(bubble)
            return row.findChild(QLabel, "assistant-step-tool-icon")
        finally:
            bubble.deleteLater()

    known = icon_of("fs.read")
    assert known is not None and not known.pixmap().isNull(), "读文件那一行没有图标"
    assert icon_of("fs.date") is None, "认不出的工具仍画了一个兜底方块"
