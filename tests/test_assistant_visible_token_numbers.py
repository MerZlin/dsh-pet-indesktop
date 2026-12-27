# -*- coding: utf-8 -*-
"""屏上的 token 数字：**一把紧凑尺**（2026-11-23 终审 P1，用户二次纠正的收口）。

终审给出的三条原文反例，这里逐条钉成用例（产品都已改成紧凑写法）：

1. 鱼群角色披露区：``上下文 1000000 · 输出 200000 · 图片 支持 · …``
2. 模型页自动识别：``窗口 1000000 · 自动识别（内置目录）``
3. 额度裁剪诊断：``输出上限 200000→100000``（气泡悬停里还抄了一遍 ``200000`` / ``100000``）

同批还扫出**同类**漏项（同一个"漏接一把尺"的缺陷，不是三个孤立 bug）：

* 模型列表次行 ``上下文 1000k``（自己按千手算，不走紧凑尺）；
* **旧引擎**那条用量行/悬停 ``本轮 1,300 · 累计 34,567``（紧凑尺当时只接到了 Harness 那条路）；
* 引擎侧的用户可见报错 ``（当前 8192）``。

所以本文件守的不是"三处改对了"，而是**一类规矩**：凡是把 token 数、上下文窗口、输出上限、
额度裁剪弄上屏的地方，只许出现紧凑写法（``1M`` / ``200k`` / ``8.2k``），不许出现四位以上
的完整整数或千分位。两条例外都写在用例里：**可编辑的精确输入框**（用户必须能敲 ``131072``）
与它的示例文案（``比如 131072``）。
"""
from __future__ import annotations

import ast
import os
import pathlib
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import (  # noqa: E402
    context_ring as ring,
    fish_catalog,
    harness_usage,
    model_list,
    terminal_report,
    usage as legacy_usage,
)
from pet.assistant.settings_sections import ModelFactsEditor  # noqa: E402
from pet.token_scale import compact_tokens  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 四位以上的完整整数（`1000000` / `8192`）——屏上不许有。
_LONG_INT = re.compile(r"\d{4,}")
#: 千分位长整数（`104,807`）——屏上同样不许有。
_THOUSANDS = re.compile(r"\d{1,3}(?:,\d{3})+")


def _pump(times: int = 6) -> None:
    for _ in range(times):
        app.processEvents()


class _Composition:
    """圆环那一份组成（真类只要这几个属性；用例不碰它的算法）。"""

    window = 131_072
    estimated = False
    measured = {"inputTokens": 1200}
    system = 1247
    tools = 10035
    history = 16
    tail = 30
    reserved = 8192
    remaining = None
    estimator_version = "pet-context-bytes-v1"
    tool_basis = "attached"

    def used(self):
        return 1200

    def used_partial(self):
        return False


def _totals(**over):
    base = dict(input=104_807, output=1_092, cached=99_999, requests=4, measured=4,
                cache_reported=4, cache_unreported=0, complete=True)
    base.update(over)
    return harness_usage.TurnTotals(**base)


# ---------------------------------------------------------------- 1. 审查原文反例
def test_the_fish_disclosure_prints_compact_windows_not_raw_integers():
    """反例 1：鱼群角色披露区。它以前把窗口与输出上限原样插进去。"""
    view = fish_catalog.ModelFactsView(
        context_window=1_000_000, max_output_tokens=200_000,
        image_input=True, tool_calling=None, thinking=None)
    text = view.text()
    assert text == "上下文 1M · 输出 200k · 图片 支持 · 工具 未知 · 思考 未知", text
    # 审查贴的那句原文，一个字都不许再出现
    assert "上下文 1000000 · 输出 200000" not in text, text
    assert _LONG_INT.search(text) is None, text


def test_the_model_page_auto_window_label_is_compact():
    """反例 2：模型页「窗口 … · 自动识别（内置目录）」那一行。"""
    editor = ModelFactsEditor(self_disclosure=False)
    try:
        editor.reset([{"id": "m-1", "facts": {}}], "m-1", connection="conn:one",
                     known={"m-1": {"contextWindow": {
                         "state": "supported", "value": 1_000_000, "source": "catalog"}}})
        editor.auto_window() == 1_000_000  # 事实仍是精确整数
        label = editor.auto_label.text()
        assert label == "窗口 1M · 自动识别（内置目录）", label
        assert "窗口 1000000" not in label, label
        assert _LONG_INT.search(label) is None, label
    finally:
        editor.deleteLater()


def test_the_clipped_output_limit_is_compact_on_both_surfaces(tmp_path):
    """反例 3：额度裁剪。状态行与气泡悬停都只许紧凑写法，事实仍是精确整数。"""
    facts = {"preferenceClippedFrom": 200_000, "effectiveMaxTokens": 100_000,
             "effectiveOutput": 200_000,
             "notes": (terminal_report_note(),)}
    state = terminal_report.model_limit_state(facts)
    detail = terminal_report.model_limit_detail(facts)
    assert state == "输出上限 200k→100k", state
    assert "200000" not in state and "100000" not in state, state
    assert _LONG_INT.search(state) is None, state
    assert _LONG_INT.search(detail) is None, detail
    assert _THOUSANDS.search(detail) is None, detail


def terminal_report_note() -> str:
    """真话一句（产事实那一层写的那种），用来看"原文照抄"有没有带上长整数。"""
    from pet.assistant import harness_session

    class _Provider:
        context_window = 100_000
        max_output_tokens = None
        max_tokens = 200_000
        max_tokens_explicit = True

    facts = harness_session.model_limit_facts(_Provider)
    return str((facts.get("notes") or ("",))[0])


# ---------------------------------------------------------------- 2. 同类漏项
def test_the_model_list_meta_uses_the_compact_ruler():
    """同一类：模型列表次行以前自己按千手算（`1000k`），和用量行不是一把尺。"""
    meta = model_list.meta_text({"contextWindow": 1_000_000}, in_use=False)
    assert meta.startswith("上下文 1M"), meta
    assert "1000k" not in meta, meta
    assert _LONG_INT.search(meta) is None, meta


def test_both_usage_paths_speak_the_same_ruler():
    """同一类：旧引擎（`pet.assistant.usage`）与 Harness（`harness_usage`）两条路。"""
    legacy_line = legacy_usage.usage_line(
        legacy_usage.TokenTotals(104_807, 1_092, 105_899, 1, 1, 0),
        legacy_usage.TokenTotals(513_000, 1_092, 514_092, 4, 4, 0))
    legacy_detail = legacy_usage.usage_detail(
        legacy_usage.TokenTotals(104_807, 1_092, 105_899, 1, 1, 0), None)
    harness_line = harness_usage.conversation_line(totals=_totals(), turns=4)
    harness_detail = harness_usage.conversation_detail(totals=_totals())
    for name, text in (("旧引擎行", legacy_line), ("旧引擎详情", legacy_detail),
                       ("Harness 行", harness_line), ("Harness 详情", harness_detail)):
        assert _LONG_INT.search(text) is None, (name, text)
        assert _THOUSANDS.search(text) is None, (name, text)


def test_the_engine_side_visible_error_is_compact():
    """同一类：引擎层直接抛给用户的那句报错（它也是屏上的 token 数字）。"""
    source = pathlib.Path("pet/chat/providers.py").read_text(encoding="utf-8")
    assert "当前 {config.max_tokens}" not in source, "provider 那句报错又摆完整整数了"
    assert "当前 {compact_tokens(config.max_tokens)}" in source, source[:0]


# ---------------------------------------------------------------- 3. 全可见面守卫
def _visible_token_strings() -> dict[str, str]:
    """所有"会被用户读到的 token 数字"（一处一处点名，扫的是**渲染结果**）。"""
    comp = _Composition()
    totals = _totals()
    out = {
        "harness_line": harness_usage.conversation_line(totals=totals, turns=4),
        "harness_detail": harness_usage.conversation_detail(
            totals=totals, roles=[("力工", _totals(input=120_000, output=900))]),
        "legacy_line": legacy_usage.usage_line(
            legacy_usage.TokenTotals(104_807, 1_092, 105_899, 1, 1, 0), None),
        "legacy_detail": legacy_usage.usage_detail(
            legacy_usage.TokenTotals(104_807, 1_092, 105_899, 1, 1, 0), None),
        "ring_l1": "\n".join(ring.tooltip_lines(comp)),
        "ring_l2": ring.sheet_text(comp),
        "ring_role": ring.role_text("力工", comp, has_totals=True),
        "ring_accessible": ring.accessible_name(comp),
        "fish_facts": fish_catalog.ModelFactsView(
            context_window=1_000_000, max_output_tokens=200_000,
            image_input=True).text(),
        "model_meta": model_list.meta_text({"contextWindow": 1_000_000}, in_use=False),
        "limit_state": terminal_report.model_limit_state(
            {"preferenceClippedFrom": 200_000, "effectiveMaxTokens": 100_000}),
        "limit_detail": terminal_report.model_limit_detail(
            {"notes": ("「最大输出 Token」由 200k 调为 100k",), "effectiveOutput": 200_000}),
    }
    return out


def test_no_visible_surface_prints_a_long_integer():
    for name, text in _visible_token_strings().items():
        found = _LONG_INT.search(str(text))
        assert found is None, (name, found.group(0) if found else "", text)


def test_no_visible_surface_prints_a_thousands_separated_integer():
    for name, text in _visible_token_strings().items():
        found = _THOUSANDS.search(str(text))
        assert found is None, (name, found.group(0) if found else "", text)


def test_the_only_place_an_exact_window_may_be_typed_is_the_input_box():
    """例外面：自定义窗口输入框（以及它那句示例文案）。其它可见面一个长整数都不许有。"""
    editor = ModelFactsEditor(self_disclosure=False)
    try:
        editor.reset([{"id": "m-1", "facts": {}}], "m-1", connection="conn:one", known={})
        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        editor.window_edit.setText("131072")
        assert editor.window_edit.text() == "131072", "精确整数必须还能敲进去"
        # 示例文案里那一串是**输入示例**，不是显示读数
        hint = editor.error_label.text()
        assert hint == "" or "比如 131072" in hint, hint
        for combo_index in range(editor.window_combo.count()):
            label = editor.window_combo.itemText(combo_index)
            assert _LONG_INT.search(label) is None, label
    finally:
        editor.deleteLater()


# ---------------------------------------------------------------- 4. 源码守卫
#: f-string 里"这句是不是在说 token 数字"的判据：字面量出现这些词。
#:
#: 只放**只可能指 token**的说法。`上下文` 单独一个词太宽（"hunk 的上下文""前台窗口"
#: "上下文字数预算"都不是 token），用它扫全仓会淹掉真信号。
_TOKEN_WORDS = ("上下文窗口", "输出上限", "输出额度", "最大输出", "tokens", "已用 ")
#: 认得出是紧凑尺的写法。
_COMPACT_CALLS = ("compact_tokens(", "compact_pair(", "compact_text(", "format_tokens(")
#: 允许的例外：`(相对路径, 那一段的源码)` → 为什么它不是 token 的数字。
#:
#: 每一条都是**别的尺**或**非数字的词**，不是"暂时放过"：字符数走字符自己的写法，
#: 角色名/阶段词/张数本来就不是量。清单只许缩，不许拿它盖住新的 token 数字。
_ALLOWED = {
    # 圆环：`number` 这个局部量已经是 `compact_text(...)` 的结果，其余是词不是数
    ("pet/assistant/context_ring.py", "number"): "已是 compact_text 的结果",
    ("pet/assistant/context_ring.py", "prefix"): "「约」/「≥」/读屏前缀词",
    ("pet/assistant/context_ring.py", "share"): "百分比（percent_text 的结果）",
    ("pet/assistant/context_ring.py", "basis"): "「总量实测」这类性质词",
    ("pet/assistant/context_ring.py", "label"): "角色名",
    ("pet/assistant/context_ring.py", "HEAD_LABEL"): "表头词",
    ("pet/assistant/context_ring.py", "name"): "角色名",
    # K3.2 恢复版：前缀、百分比、性质词与模型名，不是 token 量
    ("pet/assistant/k32_ui/identity.py", "prefix"): "「至少 」前缀词",
    ("pet/assistant/k32_ui/identity.py", "pct"): "百分比",
    ("pet/assistant/k32_ui/identity.py", "extra"): "「（估算）」性质词",
    ("pet/assistant/k32_ui/identity.py", "state_label"): "「实测/估算」性质词",
    ("pet/assistant/k32_ui/presentation.py", "model_part"): "模型名（不是 token 量）",
    # 助手/引擎：这两处说的是张数、条数、字符数，不是 token
    ("pet/assistant/harness_context.py", "total"): "图片张数",
    ("pet/assistant/harness_usage.py", "prefix"): "「约」/「≥」前缀词",
    # 2026-11-25：子任务明细那句「已用 N 次请求」——`requests_used` 是**次数的计数**，
    # 不是 token 量级。走紧凑尺会把「2 次」写成「2」，那是另一个缺陷。
    ("pet/assistant/task_tree_view.py", "facts.requests_used"): "请求次数，不是 token 量级",
    ("pet/chat/memory_recall.py", "len(section)"): "字符数",
    ("pet/chat/memory_recall.py", "limit"): "字符预算",
    ("pet/chat/memory_recall.py", "len(user_entries)"): "条数",
    ("pet/chat/steering.py", "self._max_total_chars"): "字符数",
    ("pet/chat/steering.py", "self._total_chars"): "字符数",
}


def _raw_token_interpolations(root: pathlib.Path = pathlib.Path("pet")):
    """扫源码：字面量在说 token/窗口，而插值那一格不是紧凑尺 → 记一条。"""
    hits = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source)
        except SyntaxError:  # pragma: no cover - 语法错不是这条守卫的事
            continue
        relpath = path.as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.JoinedStr):
                continue
            literal = "".join(
                str(value.value) for value in node.values
                if isinstance(value, ast.Constant) and isinstance(value.value, str))
            if not any(word in literal for word in _TOKEN_WORDS):
                continue
            for value in node.values:
                if not isinstance(value, ast.FormattedValue):
                    continue
                segment = " ".join(
                    (ast.get_source_segment(source, value.value) or "").split())
                if any(segment.startswith(call) for call in _COMPACT_CALLS):
                    continue
                if (relpath, segment) in _ALLOWED:
                    continue
                hits.append(f"{relpath}:{value.lineno} {segment!r} ← {literal[:40]!r}")
    return hits


def test_the_source_never_interpolates_a_raw_token_number_again():
    """新增的"把 token 数字直接插进句子"会在这一条上红，而不是等用户看见 `1000000`。"""
    hits = _raw_token_interpolations()
    assert not hits, "这些句子还在把 token 数字原样插进 f-string：\n" + "\n".join(hits)


def test_the_source_guard_actually_fires_on_a_regression(tmp_path):
    """守卫自己要被验证一次：造一份"又摆完整整数"的模块，扫出来的必须是它。

    没有这一条，`_raw_token_interpolations` 哪天被改成永远返回空表也没人发现。
    """
    bad = tmp_path / "bad_module.py"
    bad.write_text(
        'def line(window):\n'
        '    return f"上下文窗口 {window} · 自动识别"\n', encoding="utf-8")
    good = tmp_path / "good_module.py"
    good.write_text(
        'from pet.token_scale import compact_tokens\n'
        'def line(window):\n'
        '    return f"上下文窗口 {compact_tokens(window)} · 自动识别"\n', encoding="utf-8")
    hits = _raw_token_interpolations(tmp_path)
    assert len(hits) == 1, hits
    assert "bad_module.py" in hits[0] and "上下文窗口" in hits[0], hits
    assert "good_module.py" not in hits[0], hits


def test_the_compact_ruler_is_the_one_definition():
    """一把尺只有一处定义：助手层与引擎层拿到的是**同一个函数对象**。"""
    from pet import token_scale
    from pet.chat import providers
    from pet.assistant.k32_ui import identity as k32_identity

    assert harness_usage.compact_tokens is token_scale.compact_tokens
    assert providers.compact_tokens is token_scale.compact_tokens
    assert k32_identity.compact_tokens is token_scale.compact_tokens
    assert compact_tokens(1_000_000) == "1M"
    assert compact_tokens(104_807) == "105k"
    assert compact_tokens(8_192) == "8.2k"


# ---------------------------------------------------------------- 5. K3.2 工作台组合控件
def test_the_k32_context_usage_button_prints_compact_numbers():
    """K3.2 主外壳的上下文按钮：悬停提示与展开菜单都只许紧凑写法。"""
    from pet.assistant.k32_chrome import ContextUsageButton

    btn = ContextUsageButton()
    try:
        btn.set_composition(_Composition())
        tip = btn.toolTip()
        assert tip == "已用 1.2k / 窗口 131k tokens（实测）", tip
        btn.open_details()
        rows = [
            action.text() for action in btn._menu.actions()
            if not action.isEnabled() and not action.isSeparator()
        ]
        assert rows == [
            "上下文窗口：131k", "系统提示：1.2k", "工具定义：10k",
            "历史消息：16", "动态尾部：30", "预留输出：8.2k",
            "剩余窗口：未报",
        ], rows
        for text in (tip, *rows):
            assert _LONG_INT.search(text) is None, text
            assert _THOUSANDS.search(text) is None, text
    finally:
        btn._menu.close()
        btn.deleteLater()


def test_the_k32_identity_popover_prints_compact_numbers():
    """K3.2 恢复版的上下文弹层：分项、已用/窗口与累计都用同一把紧凑尺。"""
    from PySide6.QtWidgets import QWidget

    from pet.assistant.k32_ui import identity as k32_identity

    host = QWidget()
    host.body_host = QWidget(host)
    host.composer = QWidget(host)
    snap = k32_identity.ContextSnapshot(
        window=131_072, system=1_247, tools=10_035, history=16, tail=30,
        estimated=False, remaining=65_536, cumulative_tokens=104_807)
    btn = k32_identity.WhaleContextButton(parent=host)
    try:
        btn.set_snapshot(snap, animate=False)
        btn._build_popover()
        btn._fill_popover()
        used = btn._sheet_used.text()
        assert used == "11k / 131k", used
        labels = []
        for i in range(btn._rows_lay.count()):
            row = btn._rows_lay.itemAt(i).layout()
            for j in range(row.count()):
                widget = row.itemAt(j).widget()
                if isinstance(widget, QLabel):
                    labels.append(" ".join(widget.text().split()))
        assert labels == ["系统 1.2k", "工具 10k", "历史 16", "动态尾 30"], labels
        foot = btn._sheet_foot.text()
        assert "剩余约 66k · 不含预留输出" in foot, foot
        assert "累计消耗 105k tokens（单独记账）" in foot, foot
        for text in (used, *labels, foot, btn.toolTip()):
            assert _LONG_INT.search(text) is None, text
            assert _THOUSANDS.search(text) is None, text
    finally:
        btn.close_popover()
        btn.deleteLater()
        host.deleteLater()
