# -*- coding: utf-8 -*-
"""设置页行/组/页三件套（B1）与「对话偏好」页（B2）的机器判据。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §5 B1/B2、§1.3、§6。
B1 是**零行为变化**的一批：只造三件套与文案表本身；B2 把「对话偏好」页按 §1.3 重建成
三组五行，并删掉那一页的保存按钮（改完即写）。本文件因此分两段：前六节是原语的判据，
末节是那一页的判据。
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QWidget,
)

from pet.assistant import settings_copy, theme  # noqa: E402
from pet.assistant.settings_rows import (  # noqa: E402
    DETAIL_GAP,
    GROUP_PAD_X,
    GROUP_PAD_Y,
    ROW_SEPARATOR_INSET,
    SettingsGroup,
    SettingsPage,
    SettingsRow,
)
from pet.assistant.settings_visual import CONTENT_WIDTH  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 规格 §6.1 点名的几何令牌（`INK_4` 是颜色，见下一个用例）
GEOMETRY_TOKENS = {
    "SETTINGS_PAGE_PAD": 24,
    "SETTINGS_GROUP_GAP": 16,
    "SETTINGS_ROW_MIN_H": 56,
    "SETTINGS_ROW_PAD_Y": 8,
}


def _row(title="已保存连接", desc="这个助手用哪一套连接；每个连接各自存模型和密钥。", control=None,
         action=None, detail=None):
    return SettingsRow(title, desc, control=QComboBox() if control is None else control,
                       action=action, detail=detail)


def _owning_group(widget):
    parent = widget.parentWidget()
    while parent is not None:
        if isinstance(parent, SettingsGroup):
            return parent
        parent = parent.parentWidget()
    return None


def _font_sizes(root):
    """整棵子树里的字号集合（像素号优先，退回点数；负数 = 未设，跳过）。"""
    sizes = set()
    for widget in [root, *root.findChildren(QWidget)]:
        font = widget.font()
        size = font.pixelSize() if font.pixelSize() > 0 else font.pointSize()
        if size > 0:
            sizes.add(size)
    return sizes


# ------------------------------------------------------------- 1. 令牌与几何
def test_the_six_new_tokens_hold_the_spec_values_and_sit_on_the_four_px_grid():
    """§6.1 的六个新令牌：值与规格逐条相等，几何量各自 `% 4 == 0`。"""
    assert GEOMETRY_TOKENS == {
        name: getattr(theme, name) for name in GEOMETRY_TOKENS
    }, "几何令牌的值与规格 §6.1 不相等"
    for name, value in GEOMETRY_TOKENS.items():
        assert value % 4 == 0, f"{name} = {value} 不在 4px 栅格上（说明没走令牌）"
    # 发丝线的左右缩进同样落在栅格上
    assert ROW_SEPARATOR_INSET % 4 == 0
    assert GROUP_PAD_X % 4 == 0 and GROUP_PAD_Y % 4 == 0
    # INK_4 是颜色：既要能在 theme 上按名取到，也要进 QSS 占位符表（QSS 只能通过占位符用它）
    assert theme.INK_4 == "#6B7280"
    assert theme.TOKENS.get("INK_4") == theme.INK_4


def test_row_separator_inset_has_exactly_one_definition_in_settings_rows():
    """F9：发丝线缩进只有**一份定义**，`settings.py` 是取用方，不是第二份。

    身份比较只能证明两边此刻指向同一个对象——`settings.py` 里再写一句
    `ROW_SEPARATOR_INSET = settings_rows.ROW_SEPARATOR_INSET` 也照样 `is` 相等，
    而"改一处、另一处不知情"的分叉就是从这种复制开始的。所以同时 AST 扫两个模块的
    顶层赋值：定义数必须恰好 1，且落在 `settings_rows.py`。
    """
    from pet.assistant import settings as settings_mod
    from pet.assistant import settings_rows as rows_mod

    assert settings_mod.ROW_SEPARATOR_INSET is rows_mod.ROW_SEPARATOR_INSET

    def _top_level_definitions(module) -> list[int]:
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        found = []
        for node in tree.body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(
                isinstance(target, ast.Name) and target.id == "ROW_SEPARATOR_INSET"
                for target in targets
            ):
                found.append(node.lineno)
        return found

    assert _top_level_definitions(rows_mod), "settings_rows.py 里没有定义（判据自己坏了）"
    assert _top_level_definitions(settings_mod) == [], (
        "settings.py 又造了第二份 ROW_SEPARATOR_INSET——它必须 import 这一份"
    )


def test_row_group_and_page_take_their_geometry_from_theme():
    """行高 / 行内距 / 组内距 / 组间距 / 页边距 / 内容列宽全部来自令牌，不写死。"""
    group = SettingsGroup("连接", [_row(), _row(), _row()])
    page = SettingsPage([group])
    row = group.rows[0]

    assert row.minimumHeight() == theme.SETTINGS_ROW_MIN_H
    row_margins = row.root.contentsMargins()
    assert (row_margins.top(), row_margins.bottom()) == (
        theme.SETTINGS_ROW_PAD_Y, theme.SETTINGS_ROW_PAD_Y)
    assert (row_margins.left(), row_margins.right()) == (0, 0)

    assert group.column.contentsMargins().left() == GROUP_PAD_X
    assert group.column.contentsMargins().top() == GROUP_PAD_Y

    page_margins = page.outer.contentsMargins()
    assert (page_margins.left(), page_margins.right()) == (
        theme.SETTINGS_PAGE_PAD,) * 2
    assert (page_margins.top(), page_margins.bottom()) == (
        theme.SETTINGS_PAGE_TOP_PAD,) * 2
    assert page.column.spacing() == theme.SETTINGS_GROUP_GAP
    assert page.column_widget.maximumWidth() == CONTENT_WIDTH == 720

    # 内容列封顶 720：940 宽的页里，多出来的部分平均进左右留白，列因此拿到正好 720
    page.resize(940, 680)
    page.show()
    app.processEvents()
    assert page.column_widget.width() == CONTENT_WIDTH
    side = theme.SETTINGS_PAGE_PAD + (940 - 2 * theme.SETTINGS_PAGE_PAD - CONTENT_WIDTH) // 2
    assert (page.outer.contentsMargins().left(), page.outer.contentsMargins().right()) == (side, side)
    assert page.outer.contentsMargins().top() == theme.SETTINGS_PAGE_TOP_PAD
    # 整页所有组都在这一列里（不自己定宽）
    assert all(group.width() == CONTENT_WIDTH for group in page.groups)
    page.close()


# ------------------------------------------------------------- 2. 发丝线
def test_a_group_draws_n_minus_one_hairlines_and_two_groups_share_none():
    """组内 3 行 → 2 条 1px 线；组与组之间 → 0 条（分组只靠留白）。"""
    first = SettingsGroup("连接", [_row(), _row(), _row()])
    second = SettingsGroup("模型", [_row(), _row()])
    page = SettingsPage([first, second])

    for group, expected in ((first, 2), (second, 1)):
        lines = group.findChildren(QFrame, "settings-row-separator")
        assert len(lines) == expected, f"{group.title_text} 组内的线数不是 N-1"
        assert [line.height() for line in lines] == [1] * expected
        for line in lines:
            holder = line.parentWidget()
            assert holder.height() == 1
            holder_margins = holder.layout().contentsMargins()
            assert (holder_margins.left(), holder_margins.right()) == (
                ROW_SEPARATOR_INSET, ROW_SEPARATOR_INSET)

    everything = page.findChildren(QFrame, "settings-row-separator")
    assert len(everything) == 3
    between_groups = [line for line in everything if _owning_group(line) is None]
    assert between_groups == [], "组与组之间不许画线"


def test_a_single_row_group_has_no_hairline():
    group = SettingsGroup("人设", [_row()])
    assert group.findChildren(QFrame, "settings-row-separator") == []
    assert group.separators == []


# ------------------------------------------------------------- 3. 说明文字与读屏
def test_every_row_wraps_its_description_and_hands_it_to_screen_readers():
    """说明必须换行（不裁字），且原文就是这一行的可访问描述。"""
    cases = [
        _row(),
        # 整宽控件行（多行文本框自己占一行）
        _row("助手人设", "留空 = 内置简版大肥鱼助手。只改它说话的方式，不改它能做什么。",
             control=QTextEdit()),
        # 没有控件的只读事实行
        # 只读事实行（P2 附项 A-①：不再把用户送去右键菜单）
        _row("只读事实", "开关、增删与暂停都在「定时任务」面板里；"
                         "关不关这个窗口都照跑，也不受上一行影响。", control=None),
    ]
    page = SettingsPage([SettingsGroup("连接", cases)])
    for row in cases:
        assert row.desc_label.wordWrap() is True
        assert row.desc_label.text() == row.description_text
        assert row.accessibleDescription() == row.description_text
        assert row.accessibleName() == row.title_text
        if row.control is not None:
            assert row.control.accessibleDescription() == row.description_text
            assert row.control.accessibleName() == row.title_text
    # 整宽控件行：控件在文案下面，不在右侧同一行
    stacked = page.findChildren(QTextEdit)[0]
    assert stacked.parentWidget() is cases[1]


# ------------------------------------------------------------- 4. 字号
def test_group_title_is_the_brand_size_and_the_page_never_shows_a_fifth_size():
    """组标题 14/600；整页字号集合只能是 §6.1 的那四档（本页用其中三档）。"""
    group = SettingsGroup("连接", [_row(), _row()])
    footer = QLabel("已保存 · 已生效")
    page = SettingsPage([group], footer=footer)

    assert group.title_label.font().pixelSize() == theme.BRAND_PX == 16
    assert group.title_label.font().weight() >= 600

    sizes = _font_sizes(page)
    assert sizes <= {20, 18, 16, 14, 13}, f"整页出现了第五种字号：{sorted(sizes)}"
    assert sizes == {13, 14, 16}

    row = group.rows[0]
    assert row.title_label.font().pixelSize() == 14
    assert row.desc_label.font().pixelSize() == theme.AUX_PX == 13


# ------------------------------------------------------------- 5. 折叠
def test_group_and_row_disclosures_start_collapsed_and_reveal_their_detail():
    group_detail = QLabel("能力声明正文")
    group = SettingsGroup("模型", [_row()], detail=group_detail)
    assert group.disclosure is not None
    assert group.detail_open() is False
    assert group_detail.isVisibleTo(group) is False

    group.set_detail_open(True)
    assert group_detail.isVisibleTo(group) is True
    assert group.disclosure.chevron.angle() == 270

    group.set_detail_open(False)
    assert group_detail.isVisibleTo(group) is False
    assert group.disclosure.chevron.angle() == 90

    row_detail = QLabel("类型与范围正文")
    row = _row("记一条", "让肥鱼记住一件事（最多 N 字）。", control=QLineEdit(), detail=row_detail)
    assert row.disclosure is not None and row.detail_open() is False
    assert row_detail.isVisibleTo(row) is False
    row.set_detail_open(True)
    assert row_detail.isVisibleTo(row) is True
    # 没有折叠区的行不该长箭头
    assert _row().disclosure is None


def test_a_collapsed_detail_leaves_no_dead_space():
    """收起时连折叠区那 8px 上间距一起消失：末行底下只剩组的下内距。"""
    detail = QLabel("能力声明正文")
    group = SettingsGroup("模型", [_row(), _row()], detail=detail)
    page = SettingsPage([group])
    page.resize(940, 680)
    page.show()
    app.processEvents()

    last_row_bottom = group.rows[-1].geometry().bottom()
    assert group.height() - (last_row_bottom + 1) == GROUP_PAD_Y
    collapsed = group.height()

    group.set_detail_open(True)
    app.processEvents()
    assert group.height() == collapsed + DETAIL_GAP + detail.height()
    page.close()


# ------------------------------------------------------------- 6. 文案字面量
def test_copy_never_mentions_engine_internals_or_markdown():
    """§5 B1 判据：字面量层就不出现内部名词（把显示层的口径前移到这里）。"""
    for text in settings_copy.ALL_COPY:
        for word in ("**", "Harness", "pet-harness", "进程内引擎"):
            assert word not in text, f"{word!r} 出现在文案里：{text!r}"


def test_model_page_subtitles_are_short_and_billing_notice_stays_explicit():
    descriptions = (
        settings_copy.MODEL_CONNECTION_DESC,
        settings_copy.MODEL_PROVIDER_DESC,
        settings_copy.MODEL_BASE_URL_DESC,
        settings_copy.MODEL_PROTOCOL_DESC,
        settings_copy.MODEL_AUTH_DESC,
        settings_copy.MODEL_KEY_DESC,
        settings_copy.MODEL_MODELS_DESC,
        settings_copy.MODEL_FACTS_DESC,
        settings_copy.MODEL_VERIFY_DESC,
        settings_copy.MODEL_TEST_DESC,
    )
    assert all(len(text) <= 15 for text in descriptions), descriptions
    assert "可能计费" in settings_copy.MODEL_VERIFY_DESC
    for stale in ("一般不用管", "不会显示出来", "很小的请求", "很小的提问"):
        assert all(stale not in text for text in settings_copy.ALL_COPY), stale


def test_copy_has_no_pricing_pitch_outside_the_single_billing_disclosure():
    """「按次 / 计费 / 需 API Key」不许出现在常规页文案里。

    唯一豁免是模型页真实请求的收费告知（`MODEL_VERIFY_DESC`，含「可能计费」）。
    守卫同时断言豁免表恒等于该项。
    """
    assert settings_copy.BILLING_WORD_EXEMPT == (settings_copy.MODEL_VERIFY_DESC,)
    exempt = set(settings_copy.BILLING_WORD_EXEMPT)
    for text in settings_copy.ALL_COPY:
        if text in exempt:
            continue
        for word in ("按次", "计费", "需 API Key"):
            assert word not in text, f"{word!r} 出现在文案里：{text!r}"
    assert all("计费" in text for text in exempt)


def test_every_copy_constant_is_registered_in_all_copy():
    """新增文案必须登记进 `ALL_COPY`，否则上面两条守卫会漏检它。"""
    registered = set(settings_copy.ALL_COPY)
    unregistered = []
    for name in dir(settings_copy):
        if not name.isupper() or name == "ALL_COPY":
            continue
        value = getattr(settings_copy, name)
        if isinstance(value, str):
            values = (value,)
        elif isinstance(value, dict):
            # 按键成对写的那几张表（档位 → 标签）：值才是文案，键是产品取值。
            values = tuple(value.values())
        elif isinstance(value, tuple):
            values = value
        else:
            continue
        unregistered.extend(f"{name}: {text!r}" for text in values if text not in registered)
    assert unregistered == [], f"这些文案没登记进 ALL_COPY：{unregistered}"


def test_the_spec_sentences_are_reachable_by_name_and_stay_verbatim():
    """规格关键句按名可取，且逐字（改一个字就是缺陷）。"""
    # 记忆页那句：两个关键词有既有测试按词断言，必须留住。2026-11-25：作用域词**照用**
    # `memory_page.SCOPE_LABELS` 那一套（四档词要一起搬才自洽，单改这一句就是同屏两套叫法），
    # 这里逐字钉住的是**当前**这一句（再改就得连那条一起改，别再悄悄润色）。
    assert settings_copy.MEMORY_SCOPE_NOTE == (
        "这里的记忆和普通 AI 对话是同一份：「个人（跨项目）」跨项目共用，「这个工作区」只在"
        "当前工作区，「这个角色的私事」只给那个角色，「这一次会话」只在这一次对话里。"
    )
    assert "普通 AI 对话" in settings_copy.MEMORY_SCOPE_NOTE
    for word in ("个人（跨项目）", "这个工作区", "这个角色的私事", "这一次会话"):
        assert word in settings_copy.MEMORY_SCOPE_NOTE, word

    assert settings_copy.MODEL_CONNECTION_DESC == ""
    assert settings_copy.MODEL_MODELS_DESC == ""
    assert settings_copy.MODEL_TEST_DESC == ""
    assert settings_copy.MODEL_KEY_DESC == "新密钥会替换旧密钥"
    assert settings_copy.MODEL_VERIFY_DESC == "可能计费"
    assert settings_copy.EXEC_CLOSE_DESC == (
        "停止当前任务：关窗就停，重新打开要再说一遍。"
        "继续跑完：关窗只收起窗口，这一轮跑完会通知你。"
    )
    # B3 把这一句改成模板：事实要随配置里的值变（`{N}` 与 `ADVANCED_DIAG_EXTRA_DIRS` 同一条
    # 规矩），逐字强度不变——`N=10` 时渲染出来必须与规格那一句一模一样。
    assert settings_copy.ADVANCED_DIAG_ROUNDS.format(N=10) == (
        "工具轮数上限：10（内置上限 16；这一版不提供修改）")
    assert settings_copy.MEMORY_TRASH_STATUS == "已删除（保留到 {date}，期间可恢复）"
    # 占位符句子按规格保留原样的 `{N}` / `{M}` / `{K}`，填值由页面做
    assert settings_copy.ADVANCED_MANAGE_DESC.format(N=3, M=2) == "技能 3 个已启用、外部工具 2 台。进去逐条开关。"
    assert settings_copy.ADVANCED_RECIPES_DESC.format(K=5) == "只读：5 条内置配方，以及它们现在是否被禁用。"
    assert settings_copy.ADVANCED_DIAG_EXTRA_DIRS.format(N=0) == "额外可读目录：0 个（在下面「添加文件夹…」里加/删；只读，不改写入范围）"


def test_the_memory_note_keeps_the_verbatim_keyword_and_never_the_run_together_one():
    """记忆页那句按**逐字**写法含「角色的私事」，连写词「角色私事」不许出现。

    这条冲突原本是记在 `settings_copy.py` 里的待裁项：规格要求留住关键词「角色私事」，
    而逐字句写的是「角色的私事」。2026-11-25 已按**测试口径**收敛——
    `tests/test_assistant_product_reset.py::test_memory_explains_sharing_and_hides_secondary_choices_until_needed`
    secondary_choices_until_needed` 早已按「角色的私事」断言，两个关键词各自成立，
    没有第二解释。这条用例留下的是那条界线：谁把连写词塞回来，这里先红。
    """
    note = settings_copy.MEMORY_SCOPE_NOTE
    assert "普通 AI 对话" in note
    assert "角色的私事" in note
    assert "角色私事" not in note


def test_all_four_pages_have_their_copy():
    """四页都要有文案（本批只收字面量，页面在 B2–B6 接）。"""
    anchors = {
        "模型": ("MODEL_KEY_DESC", "MODEL_FACTS_DESC", "MODEL_VERIFY_DESC"),
        "对话偏好": ("EXEC_WEB_DESC", "EXEC_SEARCH_SOURCE_DESC", "EXEC_CLOSE_DESC",
                     "EXEC_SCHEDULER_DESC", "EXEC_PERSONA_DESC"),
        "记忆": ("MEMORY_SCOPE_NOTE", "MEMORY_ADD_PLACEHOLDER", "MEMORY_TRASH_STATUS",
                 "MEMORY_PROBLEM", "MEMORY_FALLBACK_NOTE"),
        "高级": ("ADVANCED_TOOLS_GATE_DESC", "ADVANCED_WRITE_TRUST_DESC",
                 "ADVANCED_MCP_TIMEOUT_DESC", "ADVANCED_MANAGE_DESC",
                 "ADVANCED_RECIPES_DESC", "ADVANCED_DIAG_ROUNDS", "ADVANCED_MIGRATION_DESC"),
    }
    registered = set(settings_copy.ALL_COPY)
    for page, names in anchors.items():
        for name in names:
            text = getattr(settings_copy, name)
            assert text and text in registered, f"{page}页的 {name} 没进 ALL_COPY"


# =============================================================== 7. 对话偏好页（B2）
#: 规格 §1.3 的组标题 / 行标题与顺序（逐字）。只读事实那一行**没有行标题**（规格表格里
#: 那一格写的是「（同组只读事实一行）」），所以它的标题是空串，整句话在说明里。
#: 2026-11-30（设置瘦身第一批）：「工具步骤显示几行」那一行也删了——折叠行数是产品固定值
#: （`ui_prefs.STEP_LINES`），卡片不再读配置。同一批 A5 删掉过「这一轮还在跑时按回车」
#: （Enter 恒排队、`Ctrl+Enter` 恒插话是口径不是选项）。
EXEC_LAYOUT = (
    ("联网", ("联网搜索", "搜索来源")),
    ("窗口与任务", ("关闭助手窗口后", "", "让助手自己把目标做完")),
    ("人设", ("助手人设",)),
)

#: §1.3 组 3 的行标题与 §2.2 第 16 条的 4 个搜索来源（逐字）。
#: 「自动」那一项按 B3 的诚实化改成「自动（默认用百度）」：运行时 `auto` 归一成 `baidu`，
#: 旧文案「跟随服务商」是假话（`ChatSettings.from_dict` 的 `_choice(..., "baidu")`）。
SEARCH_SOURCE_LABELS = ["自动（默认用百度）", "百度", "DuckDuckGo", "Bing"]


def _fresh(tmp_path):
    """按磁盘那一份新造一个 Config（`__init__` 里就会 `reload()`）。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    config.reload()
    return config


def _web_search_on_disk(tmp_path):
    from pet.assistant.search_enable import web_search_config

    return web_search_config(_fresh(tmp_path))


def _page_texts(root):
    """整页可见文字：标签、按钮、下拉每一项、多行文本框里的字。"""
    for widget in [root, *root.findChildren(QWidget)]:
        if isinstance(widget, (QLabel, QAbstractButton)):
            yield widget.text()
        if isinstance(widget, QComboBox):
            yield from (widget.itemText(index) for index in range(widget.count()))
            yield widget.currentText()
        if isinstance(widget, QPlainTextEdit):
            yield widget.toPlainText()


def _pick(combo, index):
    """模拟用户在下拉里选了第 `index` 项。

    页面接的是 `activated`（用户选择）而不是 `currentIndexChanged`（程序回填也发）：
    否则每次按配置回填都会触发一次写盘。这里照同一条路径走。
    """
    combo.setCurrentIndex(index)
    combo.activated.emit(index)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    """真实面板 + 页内设置宿主：宿主那条 `saved → SaveNotice` 的线也要一起验。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import PAGE_SETTINGS, AssistantPanel
    from pet.config import Config
    from tests.test_assistant_ai_window_entry import FakeConnection
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    config = Config(base=tmp_path)
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    connection = FakeConnection()
    monkeypatch.setattr(panel, "_config_link", lambda: HarnessConfigLink(lambda: connection))
    panel.resize(1440, 900)
    panel.show()
    panel.open_settings()
    app.processEvents()
    assert panel.current_page() == PAGE_SETTINGS
    try:
        yield panel
    finally:
        panel.close()
        _pump_deferred()


def test_the_preferences_page_is_three_groups_in_the_spec_order(panel):
    """§1.3：`联网` / `窗口与任务` / `人设` 三组，组内行序逐条相等。"""
    host = panel.settings_host
    host.select("exec")
    app.processEvents()
    page = host.ai_window().execution_page

    assert len(page.groups) == 3
    assert [group.title_text for group in page.groups] == [title for title, _ in EXEC_LAYOUT]
    for group, (title, expected_rows) in zip(page.groups, EXEC_LAYOUT, strict=True):
        assert [row.title_text for row in group.rows] == list(expected_rows), title
        # 组内 N 行 → N-1 条发丝线；组与组之间没有线（这一页只有组内那几条）
        assert len(group.findChildren(QFrame, "settings-row-separator")) == len(group.rows) - 1

    fact = page.groups[1].rows[1]
    assert fact.title_label.isVisible() is False, "只读事实那一行没有行标题"
    assert fact.desc_label.text().startswith("开关、增删与暂停都在「定时任务」面板里")
    assert fact.accessibleName() == fact.desc_label.text()


def test_the_preferences_page_has_no_save_button_and_reports_each_write_once(panel):
    """§2.1 第 13 条：没有「保存偏好」；每改一个控件都由宿主 `SaveNotice` 给一次回执。"""
    host = panel.settings_host
    host.select("exec")
    app.processEvents()
    window = host.ai_window()
    page = window.execution_page

    assert not hasattr(window, "save_execution_button")
    texts = [button.text() for button in page.findChildren(QAbstractButton)]
    assert not [text for text in texts if "保存" in text], f"这一页还有保存按钮：{texts}"

    notice = host.save_notice
    written = []
    page.saved.connect(lambda: written.append(1))

    page.web_search._web_search_enabled.click()
    assert written == [1] and notice.text() == "已保存"

    written.clear()
    notice.clear()
    _pick(page.close_combo, 1)
    assert written == [1] and notice.text() == "已保存"

    written.clear()
    notice.clear()
    page.persona_edit.setPlainText("说话简短一点，别用列表")
    assert page.commit_persona() is True
    assert written == [1] and notice.text() == "已保存"


def test_each_control_writes_its_key_to_disk_immediately(tmp_path):
    """§1.0 第 4 条：改完即写——三个控件各自把对应的键落到磁盘上，没有"先攒着"。"""
    from pet.assistant.execution_page import ExecutionPage
    from pet.config import Config

    config = Config(base=tmp_path)
    page = ExecutionPage(config)
    page.resize(720, 680)
    page.show()
    app.processEvents()

    assert _web_search_on_disk(tmp_path)["enabled"] is False
    page.web_search._web_search_enabled.click()
    assert _web_search_on_disk(tmp_path)["enabled"] is True

    _pick(page.close_combo, 1)
    assert _fresh(tmp_path).get("assistant_keep_running_on_close") is True

    page.persona_edit.setPlainText("  说话简短一点  ")
    assert page.commit_persona() is True
    # 归一化与抽屉同一条：首尾空白不进配置
    assert _fresh(tmp_path).get("assistant_persona") == "说话简短一点"

    # 回读：控件跟着磁盘那一份，不是只改过内存
    page.refresh()
    assert page.close_combo.currentData() is True
    assert page.persona_edit.toPlainText() == "说话简短一点"
    page.close()


def test_the_search_source_dropdown_keeps_four_items_and_echoes_a_stored_engine(tmp_path):
    """§2.2 第 16 条：常规面 4 项；配置残留 `deepseek` 用合成项回显，且**写回原值**。"""
    from pet.assistant.execution_page import ExecutionPage
    from pet.assistant.search_enable import web_search_config
    from pet.config import Config

    # 1) 出厂：恰 4 项（博查 / Tavily / DeepSeek 搜索不在常规面上）
    plain = ExecutionPage(Config(base=tmp_path / "plain"))
    combo = plain.web_search._web_search_engine
    assert [combo.itemText(index) for index in range(combo.count())] == SEARCH_SOURCE_LABELS

    # 2) 配置里残留被移除的引擎：合成项出现并选中，data 就是原值
    residual = tmp_path / "residual"
    config = Config(base=residual)
    chat = dict(config.get("chat") or {})
    chat["web_search"] = {**dict(chat.get("web_search") or {}),
                          "enabled": True, "engine": "deepseek"}
    config.set("chat", chat)
    assert config.save() is True

    page = ExecutionPage(Config(base=residual))
    combo = page.web_search._web_search_engine
    assert combo.count() == 5
    assert combo.currentIndex() == 4
    assert combo.currentText() == f"{settings_copy.EXEC_SEARCH_SOURCE_CONFIGURED}DeepSeek 搜索"
    assert combo.currentData() == "deepseek"
    # 合成项比常规四项都长，下拉要跟着变宽：`QComboBox` 出厂把宽冻在首次显示那一刻，
    # 不改成 `AdjustToContents` 就会把末字裁掉（实测 advance 180 / 宽 150）
    assert combo.sizeHint().width() >= combo.fontMetrics().horizontalAdvance(combo.currentText())

    # 用户不动下拉（只是把开关开/关）→ 引擎原样写回，绝不被覆写成 auto
    page.web_search._web_search_enabled.click()
    assert web_search_config(_fresh(residual))["engine"] == "deepseek"
    # 用户在原值上再"选一次"（同一下标，不发 currentIndexChanged）→ 仍是原值
    _pick(combo, 4)
    assert web_search_config(_fresh(residual))["engine"] == "deepseek"

    # 换成常规项之后，合成项摘掉、下拉回到 4 项
    _pick(combo, SEARCH_SOURCE_LABELS.index("自动（默认用百度）"))
    assert web_search_config(_fresh(residual))["engine"] == "auto"
    assert combo.count() == 4
    page.close()
    plain.close()


def test_the_preferences_page_carries_no_pricing_copy(tmp_path):
    """§2.2 第 16 条：`按次` / `计费` / `需 API Key` 从常规面消失。

    `settings_copy.MODEL_VERIFY_DESC`（「可能计费」）是模型页的逐字告知，不在这条扫法
    的范围内——本用例只扫「对话偏好」这一页自己的控件。
    """
    from pet.assistant.execution_page import ExecutionPage
    from pet.config import Config

    page = ExecutionPage(Config(base=tmp_path))
    page.resize(720, 680)
    page.show()
    app.processEvents()
    texts = list(_page_texts(page))
    assert texts, "扫到的文字是空的，用例没意义"
    for word in ("按次", "计费", "需 API Key"):
        assert not [text for text in texts if word in text], word
    page.close()


def test_collapsing_a_detail_again_gives_the_group_height_back():
    """折叠区**再收起来**时，本组的高必须在同一轮内回到收起态的基准（组原语）。

    上一节只量了"收起 → 展开"（`test_a_collapsed_detail_leaves_no_dead_space`），反方向
    一直没人量。缺陷现场（940×680 实测）：`_sync_detail` 里那句 `setVisible(False)` 之后
    组高停在展开态的 136 上（基准 60），要再跑 2 轮 `processEvents`
    （`[136, 136, 60]`）才收回去——那一截死白就画在组底，组标题下面。

    这一处不能靠"行原语"：折叠区不是行，`SettingsGroup` 自己就是那个被父布局缓存了
    `sizeHint` 的那一格。所以组也有一个同口径的 `SettingsGroup.sync_height`。
    """
    detail = QLabel("能力声明正文")
    group = SettingsGroup("模型", [_row(), _row()], detail=detail)
    page = SettingsPage([group])
    page.resize(940, 680)
    page.show()
    app.processEvents()
    try:
        collapsed = group.height()
        group.set_detail_open(True)
        app.processEvents()
        opened = group.height()
        assert opened > collapsed, ("展开折叠区应当让本组长高", collapsed, opened)

        group.set_detail_open(False)
        app.processEvents()
        assert group.height() == collapsed, (
            "折叠区收起来之后本组高必须精确回到基准，不许留着那一截死白"
            f"（基准 {collapsed}，实测 {group.height()}）")

        # 反方向再来一遍：不是"第一次碰巧对了"
        group.set_detail_open(True)
        app.processEvents()
        assert group.height() == opened, (group.height(), opened)
        group.set_detail_open(False)
        app.processEvents()
        assert group.height() == collapsed, (collapsed, group.height())
    finally:
        page.close()


def test_a_group_title_stays_single_line_when_the_group_is_temporarily_too_tall():
    """标题行不该吃掉父布局多给的高度：标题是单行语义，heightForWidth 只算一行。

    记忆页异步 pending 收起那一轮，组曾短暂拿到比 `sizeHint` 多 26px 的旧高，
    组内标题 QLabel 被 QBoxLayout 当成可伸展项拉成 40px（约两行），标题基线随之
    下移 21px。这里直接把组撑高 26px 钉住原语层：标题高度必须仍是它自己的
    单行 `heightForWidth`，不是被分到剩余空间后的高度。
    """
    group = SettingsGroup("已有记忆", [_row()])
    group.resize(664, group.sizeHint().height() + 26)
    group.show()
    app.processEvents()
    try:
        title = group.title_label
        single = title.heightForWidth(title.width())
        assert title.wordWrap() is False
        assert single == title.sizeHint().height()
        assert title.height() == single, (
            "标题被父布局多给的高度拉成了多行", title.height(), single)
        assert group.header.height() == single, (
            group.header.height(), single)
    finally:
        group.close()


def test_the_autocontinue_switch_is_locked_when_the_engine_cannot_run_it(tmp_path):
    """审计榜第 7 条：旧执行方式下这枚开关**锁住**，并写明为什么。

    改前它照常可拨：点一下状态行报「已保存」，磁盘上也真的写进去了，而它背后没有自动续作
    那条执行链——一个存得下、永远不会发生的承诺。判据三条：控件不可用、原因写在那一行上、
    点了既不写盘也不报"已保存"。
    """
    from pet.assistant import settings_copy
    from pet.assistant.execution_page import ExecutionPage
    from pet.config import Config

    legacy_root = tmp_path / "legacy"
    legacy = Config(base=legacy_root)
    legacy.set("assistant_harness_engine", "off")
    assert legacy.save() is True
    page = ExecutionPage(legacy)
    try:
        assert page.autocontinue_supported() is False
        assert page.goal_autocontinue_toggle.isEnabled() is False
        desc = page.automatic_row.desc_label.text()
        assert settings_copy.EXEC_AUTO_GOAL_UNSUPPORTED in desc, desc
        assert "旧执行方式" in desc and "锁住" in desc, desc
        assert page.goal_autocontinue_toggle.toolTip() == settings_copy.EXEC_AUTO_GOAL_UNSUPPORTED

        saved = []
        page.saved.connect(lambda: saved.append(1))
        before = _fresh(legacy_root).get("assistant_goal_autocontinue")
        page.goal_autocontinue_toggle.click()
        assert saved == [], "锁住的开关居然报了「已保存」"
        assert _fresh(legacy_root).get("assistant_goal_autocontinue") == before
    finally:
        page.deleteLater()

    fresh = Config(base=tmp_path / "default")
    # conftest 给每个用例设了 `DSH_PET_ASSISTANT_ENGINE=off`（既有用例按进程内引擎写），
    # 显式配置优先于那条覆盖：这里要的是"默认内置引擎"这一档。
    fresh.set("assistant_harness_engine", "pipe")
    page = ExecutionPage(fresh)
    try:
        assert page.autocontinue_supported() is True
        assert page.goal_autocontinue_toggle.isEnabled() is True
        desc = page.automatic_row.desc_label.text()
        assert settings_copy.EXEC_AUTO_GOAL_UNSUPPORTED not in desc, desc
        assert desc == settings_copy.EXEC_AUTO_GOAL_DESC, desc
        assert "最多 20 次" not in desc
    finally:
        page.deleteLater()


# ------------------------------------------------------------------ height_batch 契约
def _batch_fixture_window():
    w = QWidget()
    lay = w.layout() if w.layout() is not None else None
    if lay is None:
        from PySide6.QtWidgets import QVBoxLayout
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
    holder = QWidget()
    hl = QVBoxLayout(holder)
    hl.setContentsMargins(0, 0, 0, 0)
    c = QLabel("内容行")
    c.setFixedHeight(40)
    hl.addWidget(c)
    holder.setSizePolicy(holder.sizePolicy().Policy.Preferred, holder.sizePolicy().Policy.Fixed)
    lay.addWidget(holder)
    from PySide6.QtWidgets import QVBoxLayout as _VB
    lay.addStretch(1)
    w.resize(320, 220)
    w.show()
    app.processEvents()
    return w, holder, c


def _spy_sync_height(monkeypatch):
    import pet.assistant.settings_rows as sr
    real = sr._sync_height_now
    calls = []
    def wrapped(widget):
        calls.append(widget)
        return real(widget)
    monkeypatch.setattr(sr, "_sync_height_now", wrapped)
    return sr, calls


def test_height_batch_settles_each_top_level_window_once(monkeypatch):
    sr, calls = _spy_sync_height(monkeypatch)
    w1, h1, c1 = _batch_fixture_window()
    w2, h2, c2 = _batch_fixture_window()
    try:
        before1 = h1.height()
        with sr.height_batch():
            c1.setVisible(False)
            sr.sync_height(c1)
            c2.setVisible(False)
            sr.sync_height(c2)
            assert calls == [], "批内 sync_height 必须推迟到批尾结算"
        assert len(calls) == 2, f"两顶层窗口应各结算一次，实际 {len(calls)} 次"
        assert calls[0].window() is w1 or c1.window() is calls[0].window()
        windows_settled = {c.window() for c in calls}
        assert w1 in windows_settled and w2 in windows_settled, windows_settled
        assert all((t is c1 or t.isAncestorOf(c1) or t is c2 or t.isAncestorOf(c2)) for t in calls)
        assert h1.height() < before1 and h2.height() < before1, "返回即收高契约必须在批尾成立"
        assert sr._HEIGHT_BATCH_DEPTH == 0 and sr._HEIGHT_BATCH_WIDGETS == []
    finally:
        w1.close(); w2.close(); w1.deleteLater(); w2.deleteLater()
        app.processEvents()


def test_height_batch_nested_only_outer_flushes(monkeypatch):
    sr, calls = _spy_sync_height(monkeypatch)
    w1, _h1, c1 = _batch_fixture_window()
    try:
        with sr.height_batch():
            sr.sync_height(c1)
            with sr.height_batch():
                sr.sync_height(c1)
            assert len(calls) == 0, "内层批退出不得提前结算"
        assert len(calls) == 1, "外层批退出结算一次"
        assert sr._HEIGHT_BATCH_DEPTH == 0 and sr._HEIGHT_BATCH_WIDGETS == []
    finally:
        w1.close(); w1.deleteLater()
        app.processEvents()


def test_height_batch_exception_restores_depth_and_next_call_normal(monkeypatch):
    sr, calls = _spy_sync_height(monkeypatch)
    w1, _h1, c1 = _batch_fixture_window()
    try:
        with pytest.raises(RuntimeError):
            with sr.height_batch():
                sr.sync_height(c1)
                assert sr._HEIGHT_BATCH_DEPTH == 1
                raise RuntimeError("boom in batch")
        assert sr._HEIGHT_BATCH_DEPTH == 0 and sr._HEIGHT_BATCH_WIDGETS == []
        calls.clear()
        sr.sync_height(c1)  # 直接调用（不在批内）必须立即同步结算
        assert len(calls) == 1 and (calls[0] is c1 or calls[0].isAncestorOf(c1))
    finally:
        w1.close(); w1.deleteLater()
        app.processEvents()


def test_height_batch_detached_first_item_does_not_drop_window_peers(monkeypatch):
    sr, calls = _spy_sync_height(monkeypatch)
    w1, _h1, c1 = _batch_fixture_window()
    w2, _h2, c2 = _batch_fixture_window()
    try:
        with sr.height_batch():
            sr.sync_height(c1)
            # c1 在批内被拆父：不再是可见窗口树成员，绝不能作为结算根吞掉 w2
            c1.setParent(None)
            sr.sync_height(c2)
        assert any(t.window() is w2 for t in calls), f"w2 链被漏结算：{calls}"
        assert any(t is c2 or t.isAncestorOf(c2) for t in calls)
        # 每个顶层窗口组各自只结算一次（不会因拆父的 c1 抢走根或吞掉 w2）
        assert len({id(t.window()) for t in calls}) == len(calls), calls
        assert sr._HEIGHT_BATCH_DEPTH == 0 and sr._HEIGHT_BATCH_WIDGETS == []
    finally:
        c1.close(); c1.deleteLater()
        w1.close(); w2.close(); w1.deleteLater(); w2.deleteLater()
        app.processEvents()


def test_height_batch_handles_deleted_widget_and_thread_local_state(monkeypatch):
    import threading
    import shiboken6
    sr, calls = _spy_sync_height(monkeypatch)
    w1, _h1, c1 = _batch_fixture_window()
    peer = QLabel("同伴行")
    w1.layout().addWidget(peer)
    app.processEvents()
    try:
        peer_state = []
        def worker():
            # 非 GUI 线程只验证线程局部深度/列表互不污染，不碰任何 Qt 控件
            with sr.height_batch():
                peer_state.append(sr._HEIGHT_BATCH_DEPTH)
            peer_state.append(sr._HEIGHT_BATCH_DEPTH)
        with sr.height_batch():
            sr.sync_height(c1)
            t = threading.Thread(target=worker)
            t.start()
            t.join(5)
            # 主 GUI 线程批仍在进行，未被 worker 线程退出提前结算或清零
            assert sr._HEIGHT_BATCH_DEPTH == 1
            calls.clear()
            shiboken6.delete(peer)  # 立即销毁一个脏控件模拟析构
            sr.sync_height(c1)
        assert peer_state == [1, 0], peer_state
        assert sr._HEIGHT_BATCH_DEPTH == 0 and sr._HEIGHT_BATCH_WIDGETS == []
        assert any(t is c1 or t.isAncestorOf(c1) for t in calls), "同窗口同伴结算未被已删控件干扰"
    finally:
        w1.close(); w1.deleteLater()
        app.processEvents()


def test_axis_pinned_bar_listener_disconnected_on_destroy_no_strong_cycle():
    import shiboken6
    from pet.assistant.provider_flow import AxisPinnedBar, ModelFlowPage

    page = ModelFlowPage()
    page.show()
    bar = AxisPinnedBar(QWidget(), page, page)
    bar.show()
    app.processEvents()
    assert page._resize_listeners, "监听器已注册"
    shiboken6.delete(bar)  # 立即析构 C++ 控件，触发 destroyed 断开
    assert page._resize_listeners == [], f"销毁后监听器未移除：{page._resize_listeners}"
    page.resize(700, 400)
    app.processEvents()
    page.close()
    page.deleteLater()
    app.processEvents()
