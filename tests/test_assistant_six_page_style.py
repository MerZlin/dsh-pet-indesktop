# -*- coding: utf-8 -*-
"""「AI 与助手」六页窗口 + 两个弹层的**样式与选中态**守卫（W61）。

H0-W60 的 UI 审查（`evidence/45/H0-W60-UI-REVIEW-2026-11-17.md`）把三件事量在了屏幕上：

1. 三份 qss 对 `ai-settings*` / `assistant-mode-chip` / `assistant-mode-menu` /
   `assistantGoal*` **命中 0 处**，而 `open_window` 又不给 parent ⇒ 六页窗口没有继承面板
   样式表，它和同产品的抽屉是两套视觉语言（裸 Qt 原生控件 vs 卡片/开关/风险条）。
2. 模式位弹层里**当前那一档**实测 1.11 : 1（未选中 15.68 : 1）——用户看不出现在停在哪一档。
3. 入口文案写「五页」而窗口已经是六页；点回同一档既不写盘也不说话。

第 4 条是最关键的：这些 objectName 在 `tests/` 里 **0 命中**，所以上面三条过门禁不会红。
本文件就是那条缺失的守卫，按"规则存在 → 真的落到控件上 → 真的够读"三层钉住：

- 静态：每个 surface 有自己的规则（反向：样式表里也不许出现没有控件在用的孤规则）。
- 运行时：六页窗口拿到的样式表**与面板逐字同一份**（不是第二套皮）。
- 对比度：选中行的字色/底色按 WCAG 相对亮度实算 ≥ 4.5（正文档），并且从**控件重绘出来的
  像素**上复核一次——只 grep 样式表文本等于把"规则存在"当成"控件真的用了它"。
"""

from __future__ import annotations

import os
import re
from collections import Counter
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from pet.assistant import mode_chip  # noqa: E402
from pet.assistant import settings_visual, theme  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = ROOT / "pet" / "assistant" / "settings.py"

#: 六页窗口的**壳**（窗口 / 页签 / 状态行 / 两个自建页的滚动区）：这四层都没有样式，
#: 用户看到的就是一块裸 Qt 面板——所以它们逐个点名，不许靠"某个祖先规则"蒙对。
#: 页名按 `ai_settings.py::_page()` 的真实结果写：模型与连接那页的 namespace 是
#: `harness.connections`，滚动区叫 `ai-settings-page-connections`。
WINDOW_SURFACES = (
    "ai-settings-window",
    "ai-settings-tabs",
    "ai-settings-status",
    "ai-settings-page-connections",
    "ai-settings-page-execution",
    "ai-settings-memory-page",
    # B5：`ai-settings-memory-table` 整条删掉（记忆页不再有表格）。行结构的样式住在
    # `memory_list` 的局部表里（与 `model_list` 同一做法），B7 再收进 qss。
    "ai-settings-goal-page",
    "ai-settings-goal-cards",
)

WINDOW_CONTROLS = ("ai-settings-save-key",)

#: 字段控件不逐个写规则（页会继续加），所以守卫查两件事：这些控件**真的在**窗口里，
#: 而且窗口这一层有按类型的字段规则（`QDialog#ai-settings-window QLineEdit` 之类）。
WINDOW_FIELDS = (
    "ai-settings-connection",
    "ai-settings-provider",
    # B4：`ai-settings-model`（那个可编辑单下拉）已按规格 §2.1 第 3 条删除，字段守卫
    # 换成同页仍在的两个输入与模型组的手填入口——这一份仍然守"字段控件真的在窗口里"。
    "ai-settings-baseurl",
    "ai-settings-api-key",
    "ai-settings-add-model-input",
    "ai-settings-fetch-models",
    "assistantWebSearchEnabled",
    "assistantWebSearchEngine",
)

#: 第六页那两件用户真的会读/按的东西（审查里它们连 enabled/disabled 都区分得出来，
#: 但那只是原生渲染；这里要的是它们自己有一份规则）。
#: 开关本身（`assistantGoalScheduleToggle` 是 QCheckBox）由窗口那层按类型规则覆盖，
#: 所以不在这里点名字——它按数据长出来，改名/换控件的代价不该落在这份守卫上。
GOAL_CONTROLS = (
    "assistantGoalScheduleCaption",
    "assistantGoalAttestBtn",
)

#: 输入区那枚模式位与它的弹层（defect ②：选中行 1.11 : 1）。
MODE_SURFACES = (
    "assistant-mode-chip",
    "assistant-mode-chip-label",
    "assistant-mode-menu",
    "assistant-mode-menu-item",
    "assistant-mode-menu-hint",
)

#: 六页窗口里**一定会被建出来**的那些 surface（另加生存守卫用）：规则存在还不够——
#: 控件改名字之后规则会变成"死规则"，屏上照样是裸控件。所以这一份必须能在真窗口里
#: 找到，改名即红。（第六页的开关/核对按钮是按数据长出来的，不在此列。）
WINDOW_LIVE = WINDOW_SURFACES + WINDOW_CONTROLS + WINDOW_FIELDS

#: **页内宿主**（W63）：六页不再是一扇窗，而是设置页左列的分类（`settings_host.py`）。
#: 这几层是用户进门看到的第一屏——导航栏、分类行、当前项、组标题、以及第 7 类正文的容器。
#: 和上面那条同一条纪律：规则存在 + 控件真的在 + 选中态够读，三层都要。
HOST_SURFACES = (
    "assistant-settings-host",
    "assistant-settings-nav",
    "assistant-settings-nav-item",
    "assistant-settings-nav-group",
    "assistant-settings-page-drawer",
)

REQUIRED = WINDOW_SURFACES + WINDOW_CONTROLS + GOAL_CONTROLS + MODE_SURFACES + HOST_SURFACES

#: WCAG AA 的正文准入线（12–13px 的中文不属于"大字号"，不吃 3.0 那一档）。
AA_NORMAL = 4.5

_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _rendered() -> str:
    """上屏那一份（模板 + 令牌替换），与面板 `load_stylesheet` 同一条路。"""
    return theme.stylesheet(None)


def _blocks(text: str) -> list[tuple[str, dict[str, str]]]:
    """(选择器, {属性: 值})。QSS 没有嵌套块，按 `}` 逐条切即可。"""
    out: list[tuple[str, dict[str, str]]] = []
    for chunk in _COMMENT.sub("", text).split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls: dict[str, str] = {}
        for part in body.split(";"):
            if ":" not in part:
                continue
            prop, _, value = part.partition(":")
            decls[prop.strip().lower()] = value.strip()
        out.append((" ".join(selector.split()), decls))
    return out


def _rules_for(name: str) -> list[tuple[str, dict[str, str]]]:
    """选择器里点名了 `#name` 的全部规则（`#a` 不许被 `#ab` 蒙中）。"""
    hits = []
    for selector, decls in _blocks(_rendered()):
        for token in re.findall(r"#([A-Za-z0-9_-]+)", selector):
            if token == name:
                hits.append((selector, decls))
                break
    return hits


def _decl(name: str, state: str = "") -> dict[str, str]:
    """某个 objectName（可带伪类）那一条规则的声明表（多条取第一条）。"""
    pattern = f"#{name}{state}"
    for selector, decls in _blocks(_rendered()):
        if pattern in selector:
            return decls
    return {}


def _decl_for_selector(selector: str) -> dict[str, str]:
    """**整条**选择器里含这一段的规则（按类型写的规则用这个查）。"""
    for name, decls in _blocks(_rendered()):
        if selector in name:
            return decls
    return {}


def _ratio(foreground: str, background: str) -> float:
    return theme.contrast_ratio(foreground, background)


# ---------------------------------------------------------------------------
# 1. 规则存在（defect ①：三份 qss 对这几族 objectName 命中 0）
# ---------------------------------------------------------------------------


def test_every_surface_of_the_six_page_window_has_its_own_rule():
    """六页窗口、两个弹层、第六页那三枚控件：逐个点名要有自己的规则。"""
    missing = [name for name in REQUIRED if not _rules_for(name)]
    assert not missing, f"这些 objectName 一条样式规则都没有（裸控件）：{missing}"


def test_field_controls_are_covered_by_scoped_type_rules():
    """字段控件靠"窗口这一层的按类型规则"覆盖（页会继续加，不逐个写名字）。"""
    for kind in ("QLineEdit", "QComboBox"):
        decls = _decl_for_selector(f"QDialog#ai-settings-window {kind}")
        assert decls, f"窗口里没有一条 `{kind}` 的字段规则（新加的字段会退回裸控件）"
        assert decls.get("background") and decls.get("border"), (kind, decls)
    # 勾选框自己由样式画方块，不能再给它一层 background/border（那会画出第二个框）；
    # 但它必须有自己的文字色与禁用色——"暂时不可用"要看得出来。
    assert _decl_for_selector("QDialog#ai-settings-window QCheckBox"), "勾选框没有文字规则"
    assert _decl_for_selector("QDialog#ai-settings-window QCheckBox:disabled"), (
        "勾选框没有禁用态（禁用与可点会长得一样）")
    assert _decl_for_selector("QDialog#ai-settings-window QLineEdit:focus"), "字段没有焦点态"
    assert _decl_for_selector("QDialog#ai-settings-window QLineEdit:disabled"), "字段没有禁用态"


def test_the_mode_menu_styles_every_state_the_user_can_be_in():
    """弹层行：常态 / hover / 选中 / 焦点 / 禁用 五态各有规则，不许只写一条常态。"""
    states = ("", ":hover", ":checked", ":focus", ":disabled")
    missing = [state or "(normal)" for state in states
               if not _decl("assistant-mode-menu-item", state)]
    assert not missing, f"弹层行缺这些态的规则：{missing}"


def test_the_mode_chip_styles_the_wide_and_custom_variants():
    """宽档要更醒目、自定义档要说得出口：两种变体各有一条独立规则（属性选择器）。"""
    sheet = _rendered()
    assert '[wide="true"]' in sheet, "模式位没有为宽档写规则"
    assert '[custom="true"]' in sheet, "模式位没有为「自定义」写规则"
    # 宽档走的是既有语义色（琥珀），不是新造一套配色。
    wide = [decls for selector, decls in _blocks(sheet)
            if '#assistant-mode-chip[wide="true"]' in selector]
    assert any(decls.get("color", "").upper() == theme.WARN_TEXT.upper() for decls in wide), (
        f"宽档没有用语义色 WARN_TEXT（{theme.WARN_TEXT}）：{wide}")


def test_the_mode_chip_text_sits_inside_a_28px_chip():
    """chip 里的字必须真的落在 chip 里、并且竖直居中（H0-W60 §2.3 的那条实测缺陷）。

    这一条与样式是同一件事：给 chip 描边之后，"字贴在左上角"从"不显眼"变成"一眼能看出"。
    """
    from PySide6.QtCore import QPoint

    from pet.assistant.mode_chip import ModeChip

    chip = ModeChip()
    try:
        chip.set_mode("workspace")
        chip.resize(chip.sizeHint())
        chip.show()
        app.processEvents()
        label = chip.label
        assert label.width() > 0 and label.height() > 0, label.geometry()
        origin = label.mapTo(chip, QPoint(0, 0))
        assert origin.x() >= 0 and origin.y() >= 0, (
            f"字跑到 chip 外面去了：{origin} / {chip.rect()}")
        assert origin.x() + label.width() <= chip.width(), (
            f"字右侧溢出 chip：{origin.x() + label.width()} > {chip.width()}")
        assert origin.y() + label.height() <= chip.height(), (
            f"字下方溢出 chip：{origin.y() + label.height()} > {chip.height()}")
        # 竖直居中：上下留白相差不超过 2px（不居中就是原来那条 (0,0) 的缺陷）。
        top = origin.y()
        bottom = chip.height() - (origin.y() + label.height())
        assert abs(top - bottom) <= 2, (
            f"字没有竖直居中：上 {top}px / 下 {bottom}px（chip 高 {chip.height()}）")
    finally:
        chip.deleteLater()


# ---------------------------------------------------------------------------
# 2. 真的落到控件上（defect ①的另一半：窗口继承不到面板样式表）
# ---------------------------------------------------------------------------


def test_the_window_carries_the_same_stylesheet_as_the_panel(tmp_path):
    """开出来的六页窗口拿到的就是面板那一份 qss（同一份字符串，不是第二套皮）。"""
    from pet.assistant import ai_settings_entry

    cfg = Config(base=tmp_path / "cfgroot")
    owner = QWidget()
    owner.config = cfg
    window = ai_settings_entry.open_window(owner, config=cfg)
    try:
        sheet = window.styleSheet()
        assert sheet, "六页窗口的样式表是空的（裸 Qt 控件）"
        assert sheet == theme.stylesheet(cfg), "窗口挂的不是面板那一份样式表"
        assert "#ai-settings-window" in sheet
        assert "#assistant-mode-menu-item:checked" in sheet
        # 规则不许变成"死规则"：这些名字必须真的存在在窗口里（改名即红）。
        assert window.objectName() == "ai-settings-window"
        missing = [name for name in WINDOW_LIVE
                   if name != "ai-settings-window" and window.findChild(QWidget, name) is None]
        assert not missing, f"这些 objectName 在窗口里已经找不到了（规则成了死规则）：{missing}"
        # 控件真的拿到了令牌：不是"样式表里有字，屏上还是原生样"。
        save = window.findChild(QWidget, "ai-settings-save-key")
        assert save is not None
        assert save.palette().color(QPalette.ColorRole.Button).name().upper() == \
            theme.PRIMARY.upper(), (
                f"「保存」没用主色实底：{save.palette().color(QPalette.ColorRole.Button).name()}")
        status = window.findChild(QWidget, "ai-settings-status")
        assert status is not None
        assert status.palette().color(QPalette.ColorRole.WindowText).name().upper() == \
            theme.INK_MUTED.upper(), (
                f"状态行没用次级文字色："
                f"{status.palette().color(QPalette.ColorRole.WindowText).name()}")
    finally:
        ai_settings_entry.close_window(owner)
        owner.deleteLater()


# ---------------------------------------------------------------------------
# 3. 选中态够读（defect ②：1.11 : 1）
# ---------------------------------------------------------------------------


def test_the_in_page_nav_marks_the_current_category_and_it_is_readable(tmp_path):
    """页内导航（W63）：当前分类**同时**有 checked / active / 可访问名，而且够读。

    这是"用户在设置页里怎么知道自己停在哪一类"的唯一线索（窗顶那排页签已经藏掉），所以
    三样一起钉：样式表与上屏选中态的对比度均 ≥ 4.5、控件实际取得选中色、
    可访问名写着「（当前）」；并且点击一类之后**只有那一类**是当前。
    """
    from PySide6.QtWidgets import QPushButton

    from pet.assistant import panel as panel_mod
    from tests.test_assistant_panel import _FakeService

    checked = next(decls for selector, decls in _blocks(settings_visual.stylesheet())
                   if "#assistant-settings-nav-item:checked" in selector)
    assert checked.get("background") and checked.get("color"), checked
    ratio = _ratio(checked["color"], checked["background"])
    assert ratio + 1e-9 >= AA_NORMAL, (
        f"当前分类 {checked['color']} on {checked['background']} = {ratio:.2f} < {AA_NORMAL}")
    assert checked.get("font-weight") == "500", checked
    assert '#assistant-settings-nav-item[active="true"]' in settings_visual.stylesheet()

    panel = panel_mod.AssistantPanel(
        Config(base=tmp_path / "cfg"), service=_FakeService())
    try:
        panel.show()
        panel.open_settings()
        app.processEvents()
        host = panel.settings_host
        assert host.nav.width() == theme.SETTINGS_NAV_WIDTH
        next(button for button in host.nav.findChildren(QPushButton)
             if button.text() == "记忆").click()
        app.processEvents()
        assert host.current_category() == "memory"
        current = [button for button in host.nav.findChildren(QPushButton, "assistant-settings-nav-item")
                   if button.isChecked()]
        assert [button.category_key for button in current] == ["memory"], current
        button = current[0]
        assert button.property("active") is True
        assert button.accessibleName() == "记忆（当前）", button.accessibleName()
        palette = button.palette()
        background = palette.color(QPalette.ColorRole.Button).name()
        foreground = palette.color(QPalette.ColorRole.ButtonText).name()
        assert background.lower() == checked["background"].lower()
        assert foreground.lower() == checked["color"].lower()
        assert _ratio(foreground, background) >= AA_NORMAL
        assert host.ai_window().tabs.currentWidget().isVisibleTo(panel)
        # B3：页脚「保存/撤销改动」整条删除（偏好即时），页面上不再有那枚按钮
        assert not hasattr(panel.settings_drawer, "save_btn")
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_the_selected_mode_row_meets_wcag_aa_and_is_not_the_plain_row():
    """选中行有自己的底色 + 字色，两者对比度 ≥ 4.5，且底色与常态行不同。"""
    checked = _decl("assistant-mode-menu-item", ":checked")
    normal = _decl("assistant-mode-menu-item")
    assert checked.get("background"), f"选中行没有自己的底色：{checked}"
    assert checked.get("color"), f"选中行没有自己的字色：{checked}"
    ratio = _ratio(checked["color"], checked["background"])
    assert ratio + 1e-9 >= AA_NORMAL, (
        f"选中行 {checked['color']} on {checked['background']} = {ratio:.2f} < {AA_NORMAL}")
    assert checked["background"].upper() != (normal.get("background") or "").upper(), (
        f"选中行的底色与常态行一样，选中态看不出来：{checked['background']}")
    # 粗体是第二重线索：白底/浅底被换成浅蓝之后，仅靠颜色还不够"一眼"。
    assert checked.get("font-weight") == "600", checked


def _composite_rows(menu) -> dict[str, dict]:
    """把弹层整块渲染一次，再按每行的位置切出**合成后**的像素。

    为什么不直接 `button.grab()`：未选中的行底色是 `transparent`，单独抓那一块拿到的
    是透明像素（`.name()` 一律回 `#000000`），量出来的对比度是假的。整块抓 + 按位置
    裁，量到的才是用户眼睛看到的那一层（菜单底 + 行底 + 字）。
    """
    from PySide6.QtCore import QPoint

    image = menu.grab().toImage()
    rows: dict[str, dict] = {}
    for mode, button in menu.buttons().items():
        origin = button.mapTo(menu, QPoint(0, 0))
        counts = Counter(
            image.pixelColor(origin.x() + x, origin.y() + y).name()
            for x in range(max(1, button.width()))
            for y in range(max(1, button.height()))
        )
        background = counts.most_common(1)[0][0]
        ink = min(counts, key=lambda name: sum(int(name[i:i + 2], 16) for i in (1, 3, 5)))
        rows[mode] = {
            "checked": button.isChecked(),
            "background": background,
            "ink": ink,
            "ratio": _ratio(ink, background),
            "palette_text": button.palette().color(
                QPalette.ColorRole.ButtonText).name().upper(),
        }
    return rows


def test_the_selected_row_is_readable_on_screen_in_the_real_panel(tmp_path):
    """真面板 + 真弹层：当前那一档在屏上真的够读，而且真的换成了选中那一档的样子。

    量的是重绘像素（菜单底 + 行底 + 字合成之后的样子），不是样式表文本。这条同时钉住
    两件事：① `Qt.Popup` 的弹层**真的继承到了**面板那份样式表（`palette_text` 是令牌里
    的 `INK`，而弹层自己的 `styleSheet()` 是空的）；② 选中那一行真的换了底色。
    """
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert panel.mode_chip() is not None, "面板没有造出模式位"
        panel.open_mode_menu()
        _pump_deferred()
        menu = panel.mode_menu()
        assert menu.styleSheet() == "", "弹层自己挂了样式表——这条要验的是继承"
        rows = menu.buttons()
        current = menu.mode()
        assert current in rows, (current, list(rows))
        for button in rows.values():
            button.style().unpolish(button)
            button.style().polish(button)
        _pump_deferred()
        measured = _composite_rows(menu)
        selected = measured[current]
        assert selected["checked"], "当前这一档在弹层里没有打勾"
        # ① 样式真的到了弹层里的控件上（不是原生渲染碰巧够读）。
        assert selected["palette_text"] == theme.INK.upper(), (
            f"弹层里的行没继承到面板的字体色：{selected['palette_text']}")
        # ② 选中行真的换成了 `:checked` 那条规则的底色。
        checked_rule = _decl("assistant-mode-menu-item", ":checked")
        assert selected["background"].upper() == checked_rule["background"].upper(), (
            f"选中行底色 {selected['background']} ≠ 规则里的 {checked_rule['background']}")
        # ③ 上屏对比度够读（改前这一格在真 windows 平台实测 1.00–1.11）。
        assert selected["ratio"] + 1e-9 >= AA_NORMAL, (
            f"选中行上屏对比度 {selected['ratio']:.2f}"
            f"（{selected['ink']} on {selected['background']}）< {AA_NORMAL}")
        # ④ 未选中的行也必须够读，且与选中行不同底色——否则"哪一档"仍然没有线索。
        other = next(mode for mode in rows if mode != current)
        assert measured[other]["ratio"] + 1e-9 >= AA_NORMAL, measured[other]
        assert measured[other]["background"].upper() != selected["background"].upper(), (
            f"选中行与未选中行同底色（{selected['background']}），选中态看不出来")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------------------
# 4. 「五页」文案（defect ③）
# ---------------------------------------------------------------------------

#: 窗口里真的有的六页（`ai_settings_entry` 装出来的顺序；第六页是「后台目标」）。
SIX_PAGES = ("模型与连接", "工作区与执行", "记忆", "技能", "MCP", "后台目标")


def test_redundant_advanced_explanations_are_gone(tmp_path):
    """B3 改写：冗余的"这是什么"说明墙不许回来。

    原文钉三件：入口按钮没有 tooltip、「高级」展开钮没有 tooltip、那一行没有说明文字。
    B3 之后第三件反过来了——规格 §1.5 给「工具管理」配了一句**有信息**的计数说明
    （`技能 N 个已启用、外部工具 M 台。进去逐条开关。`），所以判据改成"说明只允许是那一句、
    且按钮仍然没有 tooltip 与额外解释"。
    """
    from pet.assistant.settings import AssistantSettingsDrawer
    from pet.assistant.settings_copy import ADVANCED_MANAGE_DESC
    from pet.assistant.settings_rows import SettingsRow

    drawer = AssistantSettingsDrawer(Config(base=tmp_path / "cfgroot"))
    try:
        button = drawer.findChild(QWidget, "assistantAiSettingsBtn")
        assert button is not None
        assert not button.toolTip()
        assert not hasattr(drawer, "advanced_toggle")
        row = drawer.findChild(SettingsRow, "settingRow_assistant_ai_settings")
        assert row is not None
        assert row.desc_label.text() == ADVANCED_MANAGE_DESC.format(**{"N": 0, "M": 0}) or (
            row.desc_label.text().startswith(ADVANCED_MANAGE_DESC.split("{")[0]))
        assert len(row.desc_label.text()) <= 40, "这一行只允许一句计数说明"
    finally:
        drawer.deleteLater()


# ---------------------------------------------------------------------------
# 5. 点回同一档不许静默（defect ②的另一半）
# ---------------------------------------------------------------------------


class _QuietHost(QWidget):
    """最小宿主：**没有**任何提示钩子（既没有状态行也没有提示行）。"""

    def __init__(self, config) -> None:
        super().__init__()
        self.config = config
        self.chip = self._build_mode_chip(self)

    def refresh_status(self) -> None:
        return None


class _LoudHost(_QuietHost):
    """只有提示行的宿主：同一句话必须落到那条行上（退路）。"""

    def __init__(self, config) -> None:
        self.flashed: list[str] = []
        super().__init__(config)

    def _flash_attachment_notice(self, message: str) -> None:
        self.flashed.append(str(message))


class _StatusHost(_QuietHost):
    """带状态行的宿主（真面板就有这一条）：回执优先走状态行。"""

    def __init__(self, config) -> None:
        self.states: list[str] = []
        self.flashed: list[str] = []
        super().__init__(config)

    def _set_state(self, text: str, **kwargs) -> None:
        self.states.append(str(text))
        self.flashed.append(str(text))

    def _flash_attachment_notice(self, message: str) -> None:
        self.flashed.append(str(message))


def _mode_host(tmp_path, kind, **extra):
    from pet.assistant.mode_chip import ModeChipMixin

    cfg = Config(base=tmp_path / kind.__name__)
    cfg.set("assistant_harness_engine", "pipe")
    for key, value in extra.items():
        cfg.set(key, value)
    cfg.save()  # 持久化 extra keys，保持 Harness pipe 语义
    return cfg, type(f"Host_{kind.__name__}", (ModeChipMixin, kind), {})(cfg)


def test_clicking_the_current_mode_says_already_that_tier_instead_of_nothing(tmp_path):
    """点回同一档：不写盘（既有口径），但**必须说话**——静默等于控件坏了。"""
    for kind in (_QuietHost, _LoudHost, _StatusHost):
        cfg, host = _mode_host(tmp_path, kind)
        try:
            before = (cfg.get("assistant_harness_exec_tier"),
                      cfg.get("assistant_harness_approval"))
            assert host.choose_mode("workspace") is False, "同一档不该被算成一次修改"
            assert (cfg.get("assistant_harness_exec_tier"),
                    cfg.get("assistant_harness_approval")) == before, "同一档不许写盘"
            notice = host.mode_notice()
            assert "已经是这一档" in notice, f"点回同一档什么都没说：{notice!r}"
            # 这一档的标签从 `mode_chip.MODE_LABELS` 取，不写死中文字面量：那一栏
            # 2026-11 已经改过一次名（「工作区协作」→「逐条确认」），写死的断言把一次
            # 正常的改名报成了产品缺陷。
            assert mode_chip.MODE_LABELS["workspace"] in notice, notice
            if isinstance(host, _StatusHost):
                assert host.states and host.states[-1] == notice, (
                    f"回执没走状态行：{host.states}")
            elif isinstance(host, _LoudHost):
                assert host.flashed and host.flashed[-1] == notice, (
                    f"提示没有落到屏上那条行：{host.flashed}")
        finally:
            host.deleteLater()


def test_changing_the_mode_clears_the_already_notice(tmp_path):
    """真的改了档之后，上一条「已经是这一档」不许还挂着（它已经不成立了）。"""
    _cfg, host = _mode_host(tmp_path, _QuietHost, assistant_harness_exec_tier="workspace")
    try:
        assert host.choose_mode("workspace") is False
        assert "已经是这一档" in host.mode_notice()
        assert host.choose_mode("read-only") is True
        assert host.mode_notice() == "", f"改完档还留着旧提示：{host.mode_notice()!r}"
    finally:
        host.deleteLater()
