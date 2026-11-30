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

#: 规格 §6.1 点名的五个几何令牌（`INK_4` 是颜色，见下一个用例）
GEOMETRY_TOKENS = {
    "SETTINGS_PAGE_PAD": 24,
    "SETTINGS_NAV_WIDTH": 176,
    "SETTINGS_GROUP_GAP": 24,
    "SETTINGS_ROW_MIN_H": 48,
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
    assert theme.INK_4 == "#8A9099"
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
    assert (page_margins.left(), page_margins.top(), page_margins.right(), page_margins.bottom()) == (
        theme.SETTINGS_PAGE_PAD,) * 4
    assert page.column.spacing() == theme.SETTINGS_GROUP_GAP
    assert page.column_widget.maximumWidth() == CONTENT_WIDTH == 720

    # 内容列封顶 720：940 宽的页里，多出来的部分平均进左右留白，列因此拿到正好 720
    page.resize(940, 680)
    page.show()
    app.processEvents()
    assert page.column_widget.width() == CONTENT_WIDTH
    side = theme.SETTINGS_PAGE_PAD + (940 - 2 * theme.SETTINGS_PAGE_PAD - CONTENT_WIDTH) // 2
    assert (page.outer.contentsMargins().left(), page.outer.contentsMargins().right()) == (side, side)
    assert page.outer.contentsMargins().top() == theme.SETTINGS_PAGE_PAD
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

    assert group.title_label.font().pixelSize() == theme.BRAND_PX == 14
    assert group.title_label.font().weight() >= 600

    sizes = _font_sizes(page)
    assert sizes <= {20, 14, 13, 12}, f"整页出现了第五种字号：{sorted(sizes)}"
    assert sizes == {12, 13, 14}

    row = group.rows[0]
    assert row.title_label.font().pixelSize() == 13
    assert row.desc_label.font().pixelSize() == theme.AUX_PX == 12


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


def test_copy_has_no_pricing_pitch_outside_the_single_billing_disclosure():
    """「按次 / 计费 / 需 API Key」不许出现在常规页文案里。

    唯一豁免是规格 §1.2 组 3 对收费行为的如实告知（`MODEL_VERIFY_DESC`：「会真的发
    一次极小请求，可能计费；只影响这一次测试。」）——那是逐字文案，不能为了过 lint
    改写。豁免表恒等于这一项，不会悄悄变长。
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

    # 2026-11-24：说明书只说"换一家会怎样"。原来那句把组名当锚点（"点「服务商」右边的
    # 箭头"），用户得先认组头才看得懂。
    assert settings_copy.MODEL_CONNECTION_DESC == "换一家，下面的模型和密钥就跟着换。"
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
        "模型": ("MODEL_CONNECTION_DESC", "MODEL_MODELS_DESC", "MODEL_FACTS_DESC",
                 "MODEL_VERIFY_DESC", "MODEL_TEST_DESC"),
        "对话偏好": ("EXEC_WEB_DESC", "EXEC_SEARCH_SOURCE_DESC", "EXEC_CLOSE_DESC",
                     "EXEC_SCHEDULER_DESC", "EXEC_PERSONA_DESC"),
        "记忆": ("MEMORY_SCOPE_NOTE", "MEMORY_ADD_PLACEHOLDER", "MEMORY_TRASH_STATUS",
                 "MEMORY_PROBLEM", "MEMORY_FALLBACK_NOTE"),
        "高级": ("ADVANCED_ENGINE_DESC", "ADVANCED_TOOLS_GATE_DESC", "ADVANCED_WRITE_TRUST_DESC",
                 "ADVANCED_TURN_TIMEOUT_DESC", "ADVANCED_MCP_TIMEOUT_DESC", "ADVANCED_MANAGE_DESC",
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
#: 2026-11-26：`窗口与任务` 组尾追加两行界面偏好（「工具步骤显示几行」/「这一轮还在跑时
#: 按回车」）——组数与组内既有行序一个字都没动，只把新增的两行按屏上顺序补在事实行之后。
EXEC_LAYOUT = (
    ("联网", ("联网搜索", "搜索来源")),
    ("窗口与任务", ("关闭助手窗口后", "", "工具步骤显示几行", "这一轮还在跑时按回车")),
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
