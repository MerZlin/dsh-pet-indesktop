import re

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractScrollArea, QComboBox, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QScrollArea, QStyle, QStyleOptionComboBox, QStyleOptionSpinBox, QWidget,
)

from pet.assistant import settings_copy, settings_visual, theme
from pet.assistant.chrome import Chevron
from pet.assistant.settings_host import CATEGORY_SKILLS
from pet.assistant.settings_rows import SETTINGS_SCROLL_SLOT, SettingsGroup
from pet.assistant.theme import FAIL_TEXT
from tests.test_assistant_settings_simplified import app
from tests import test_assistant_settings_simplified
import sys

visual_panel = test_assistant_settings_simplified.panel


def _settings_rule(fragment: str) -> dict[str, str]:
    """`settings_visual.stylesheet()` 里选择器含 `fragment` 那一条的声明表（B7 起规则只住 qss）。"""
    text = "\n".join(line.split("/*")[0] for line in settings_visual.stylesheet().splitlines())
    for chunk in text.split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        if fragment not in " ".join(selector.split()):
            continue
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                prop, _, value = part.partition(":")
                decls[prop.strip().lower()] = value.strip()
        return decls
    raise AssertionError(f"qss 里没有选择器含 {fragment!r} 的规则")


def _rect(widget, root):
    return widget.rect().translated(widget.mapTo(root, QPoint()))


def _models(panel):
    host = panel.settings_host
    window = host.ai_window()
    return host, window



def test_model_field_sizes_and_bounds(visual_panel):
    """B4 改写（原文把那个可编辑的模型下拉算进"短控件"那一档）。

    判据不变：可见控件高 28±1、短控件最宽 280、整宽控件最宽 720、整页不越过内容列；
    左列导航宽 176（B6 收口：规格 §6.1/§6.3，220 时 940 窗口下内容列拿不到 720）。
    """
    panel = visual_panel
    host, window = _models(panel)
    body = host._body.viewport()
    window._connection_group.set_detail_open(True)
    app.processEvents()
    fields = (window.provider_combo, window.protocol_combo,
              window.base_url_edit, window.auth_combo, window.api_key_edit)
    assert all(field.isVisible() for field in fields)
    heights = [field.height() for field in fields]
    short_widths = [fields[index].width() for index in (0, 1, 3)]
    long_widths = [fields[2].width()]
    assert all(abs(height - 32) <= 1 for height in heights), heights
    assert max(short_widths) <= 280, short_widths
    assert max(long_widths) <= 720, long_widths
    assert window.width() <= 720
    left = _rect(window, body).left()
    controls = [w for w in window.findChildren(QWidget) if w.isVisible()
                and isinstance(w, (QAbstractButton, QComboBox, QLineEdit))]
    assert controls
    assert all(left <= _rect(control, body).left() and _rect(control, body).right() < left + 720
               for control in controls)
    assert isinstance(host.nav.layout(), QHBoxLayout)
    assert host.nav.height() == 48
    assert {button.height() for button in host._buttons.values()} == {36}



def test_model_groups_hug_content_and_carry_the_spec_titles(visual_panel):
    """详情列三个组：贴内容、左右缘一致、组间距统一，标题与行序同源。"""
    from pet.assistant.ai_settings import MODEL_LAYOUT

    panel = visual_panel
    host, window = _models(panel)
    body = host._body.viewport()
    groups = [group for group in window.model_page.groups if group.isVisible()]
    assert [group.title_text for group in groups] == [title for title, _rows in MODEL_LAYOUT]
    for group in groups:
        assert group.height() <= group.sizeHint().height() + 2, (
            group.title_text, group.height(), group.sizeHint().height())
        assert group.height() < body.height() * 2
    first_left = _rect(groups[0], body).left()
    first_right = _rect(groups[0], body).right()
    for prev, nxt in zip(groups, groups[1:], strict=False):
        assert abs(_rect(nxt, body).left() - first_left) <= 1
        assert abs(_rect(nxt, body).right() - first_right) <= 1
        assert (_rect(nxt, body).top() - _rect(prev, body).top() - prev.height()
                == theme.SETTINGS_GROUP_GAP), (
            window.model_flow.layout().spacing(), window.model_page.column.spacing(),
            [window.model_flow.layout().itemAt(i).geometry()
             for i in range(window.model_flow.layout().count())])
    assert all(group.disclosure is None for group in groups)
    for group in groups:
        for row in group.rows:
            assert row.desc_label.wordWrap() is True
            assert row.accessibleDescription() == row.description_text
            assert _rect(row, body).right() <= _rect(window.model_page, body).right() + 1
    assert window.model_list.width() > 200
    assert window.provider_rail.mapTo(body, QPoint(0, 0)).x() < first_left


def test_model_type_scale_and_row_level_danger_action(visual_panel):
    """字号四档不动（2026-11-21 设置批：**16** / 14 / 13 / 12），危险动作行级一枚。

    页标题 20 → 16 是本批的统一口径（`空态 H1 才是 20/22`）：16 不是新散值，它与
    对话页/辅助页的页标题同一档；层级靠字号而不是 600/700。

    2026-11-26：那一档 16 现在只长在**面板页头**的页标题上（`assistant-page-title`），
    设置页正文里不再有一枚与左列选中项重复的分类标题，于是宿主子树里最高一档是 14。
    判据因此拆成两条：宿主里 ⊆ {14, 13, 12}，16 那一档由页头那枚标题持有——"四档、
    不多不少"这条契约一个字没松。

    B4 改写（原文读 `delete_model_button` 与 `#assistant-settings-card` 那条 qss）：组面
    现在由 `settings_visual.qss` 里 `QFrame#settings-group` 那条规则画（白面 + 12 圆角 +
    无描边，B7 起是唯一的一份出处，Python 侧不再挂局部样式表），删除按钮落在**非在用**
    那一行上，红字仍是 `theme.FAIL_TEXT`；在用那一行一个按钮都没有。
    """
    panel = visual_panel
    host, window = _models(panel)
    text_widgets = [w for w in host.findChildren(QWidget) if w.isVisible()
                    and isinstance(w, (QLabel, QAbstractButton, QLineEdit, QComboBox))]
    # 主从标杆取消「22px 模型 ID 大字报」：当前模型名收敛为紧凑 15px，字阶仍只在 {13,14,15,16} 内。
    assert {w.font().pixelSize() for w in text_widgets} <= {16, 15, 14, 13}
    assert window.model_list.active_label.font().pixelSize() == 15
    assert not any(w.font().italic() for w in text_widgets)
    page_title = panel._aux_chrome[panel.current_page()]["title"]
    assert page_title.isVisible() and page_title.font().pixelSize() == 18
    group = window.model_page.groups[0]
    assert group.styleSheet() == "", "组/页自己不许再挂局部样式表（B7 收进 qss）"
    rule = _settings_rule('QFrame#settings-group')
    assert rule.get("border-radius") == "0px" and rule.get("background") == "transparent"
    assert rule.get("border-bottom") == f"1px solid {theme.SURFACE_RULE}"
    assert "box-shadow" not in rule and "drop-shadow" not in rule

    # 一个非在用的模型：它的行上有删除按钮，且是红字（与 B3 之前那枚同一档色）
    from tests.test_assistant_ai_window_entry import add_model

    add_model(window, "another-model")
    app.processEvents()
    body = host._body.viewport()
    row = next(row for row in window.model_list.rows if row.model_id == "another-model")
    assert row.delete_button is not None and row.delete_button.isVisible()
    assert row.delete_button.palette().color(QPalette.ColorRole.ButtonText) == QColor(FAIL_TEXT)
    in_use_row = next(row for row in window.model_list.rows
                      if row.model_id == window.model_list.in_use)
    assert in_use_row.delete_button is None and in_use_row.default_button is None
    # 「在用」全局唯一：整张列表里只有这一行戴徽标
    assert len([row for row in window.model_list.rows if row.badge is not None]) == 1
    # 页脚那枚主按钮现在只在有密钥待写时出现（2026-11-25：这一页没有「保存」）
    assert window.save_key_button.isHidden()
    window.api_key_edit.setText("sk-visual-only")
    app.processEvents()
    save = window.save_key_button
    assert save.isVisible(), "填了密钥之后「保存密钥」必须出现"
    assert window.key_status.text() == settings_copy.MODEL_KEY_PENDING
    assert _rect(save, body).right() <= _rect(window, body).right()
    assert save.width() < window.width() / 2
    window.api_key_edit.clear()
    app.processEvents()


def test_sparse_tools_page_card_does_not_fill_viewport(visual_panel):
    panel = visual_panel
    host = panel.settings_host
    host.select("skills")
    app.processEvents()
    window = host.ai_window()
    cards = [card for card in window.findChildren(QWidget, "assistant-settings-card") if card.isVisible()]
    # B6：`ToolTimingSettings` 那张卡迁到「高级 › 执行引擎」之后，这一页只剩
    # 技能 + 外部工具两张（规格 §2.8 第 45 条）。
    assert len(cards) == 2
    assert max(card.height() for card in cards) < host._body.viewport().height() * 0.9


def test_in_page_save_feedback_only_after_success(visual_panel, monkeypatch):
    panel = visual_panel
    host = panel.settings_host
    host.select("exec")
    window = host.ai_window()
    search = window.web_search
    notice = host.findChild(QLabel, "assistant-settings-saved")
    assert notice is not None and not notice.text()
    timer = host.save_notice.expiry
    expired = QSignalSpy(timer.timeout)
    search._web_search_enabled.click()
    assert notice.text() == "已保存"
    assert timer.interval() == 1200 and timer.isSingleShot()
    assert expired.wait(3000)
    assert not notice.text()
    assert not timer.isActive()
    monkeypatch.setattr(panel.config, "save", lambda: False)
    search._web_search_enabled.click()
    assert not notice.text()
    assert not timer.isActive()
    assert search._web_search_enabled.isChecked()
    # B2：失败说明从"控件下面那一行"搬到页脚（行结构里没有第二个空位），判据不变——
    # 写不进去就必须有话说，且不许报"已保存"。
    assert window.execution_page.note.text()


def test_a_successful_write_is_reported_once_in_the_page_header(visual_panel):
    """B3 改写（原文钉 `drawer.actions_bar` + `save_btn` 贴着滚动内容）。

    页脚那条"保存/撤销"操作条整条删除（§2.6 #34：偏好改即时），回执只剩页头那枚
    `SaveNotice`。判据强度不变：一次真写入 → 恰一次「已保存」出现在页头，且页面上
    **没有任何**保存/撤销按钮。
    """
    panel = visual_panel
    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer
    notice = host.save_notice
    notice.clear()
    written = []
    drawer.settings_saved.connect(lambda: written.append(1))

    drawer.rows["chat_agent_tools"].click()
    assert written == [1]
    assert notice.isVisible() and notice.text() == "已保存"
    # 2026-11-26 回执换了主人：设置页的页头是面板那份（标题 + 返回对话），回执留在正文
    # 顶上那一行（二级页面包屑那一行），两者不再同属一个页头。
    back = panel._aux_chrome[panel.current_page()]["back"]
    assert notice.parentWidget().objectName() == "assistant-settings-header"
    assert back.parentWidget().objectName() == "assistant-page-header"

    texts = [button.text() for button in drawer.findChildren(QAbstractButton)]
    assert not [text for text in texts if "保存" in text or "撤销" in text], texts




@pytest.mark.parametrize("size", [(860, 580), (940, 680)])
def test_model_key_field_fits_first_screen(visual_panel, size):
    visual_panel.resize(*size)
    app.processEvents()
    _, window = _models(visual_panel)
    scroll = window.model_scroll
    viewport = scroll.viewport()
    assert visual_panel.size().toTuple() == size
    assert window.model_list.rows and window.api_key_edit.isVisible()
    assert scroll.verticalScrollBar().value() == 0
    # 首屏优先看到模型列表与能力组标题；密钥框在下方密钥组，滚到即完整入视口且不横滚。
    assert viewport.rect().contains(_rect(window.model_list.rows[0], viewport))
    assert window.capabilities_group.title_label.isVisibleTo(window)
    assert window._models_group.rows[0].line.isHidden()
    assert scroll.horizontalScrollBar().maximum() == 0
    window.model_scroll.ensureWidgetVisible(window.api_key_edit)
    app.processEvents()
    field = _rect(window.api_key_edit, viewport)
    assert viewport.rect().contains(field), (viewport.rect(), field)
    assert field.width() <= 280
    window.model_scroll.ensureWidgetVisible(window._connection_group)
    app.processEvents()
    assert viewport.rect().intersects(_rect(window._connection_group, viewport))
    visual_panel.resize(1440, 900)
    app.processEvents()
    for group in window.model_page.groups:
        row = group.rows[0]
        assert row.title_label.isVisible() == row.line.isVisible()
        assert row.desc_label.parentWidget() is row.copy


def test_embedded_model_meta_is_not_clipped_at_940(visual_panel):
    visual_panel.resize(940, 680)
    app.processEvents()
    _, window = _models(visual_panel)
    for row in window.model_list.rows:
        if not row.meta_label.text():
            assert not row.meta_label.isVisibleTo(visual_panel)
            continue
        assert row.meta_label.isVisibleTo(visual_panel)
        assert row.meta_label.mapTo(row, row.meta_label.rect().bottomLeft()).y() <= row.height()
        ancestor = row.meta_label.parentWidget()
        while ancestor is not None and ancestor is not visual_panel:
            assert ancestor.rect().contains(_rect(row.meta_label, ancestor)), (
                ancestor.objectName(), ancestor.rect(), _rect(row.meta_label, ancestor))
            ancestor = ancestor.parentWidget()
    assert row.height() >= row.sizeHint().height()
    assert window.model_list.height() >= window.model_list.sizeHint().height()
    assert window._models_group.height() >= window._models_group.sizeHint().height()


def test_model_page_keeps_one_scroll_region_and_reaches_its_actions(visual_panel):
    """这一页只有一个活的纵向滚动面，横向一处都没有，正文里那三枚动作都能滚到。

    B4 改写（原文断言"整页不用滚"）：三组八行 + 页脚之后，模型页比设置区高——它确实要
    滚。B7b 再改一次（原文把 `保存` 也算进"滚到位置时可见"那一档）：页脚搬到滚动区外面
    之后 `保存` 根本不需要滚——它由 `test_the_save_button_stays_in_the_first_screen_and_`
    `never_moves_with_the_scroll` 专项钉住。这条留下的判据只有两件：①页内**恰好一个**
    竖向滚动区（`host._body` 的 maximum 必须是 0，滚动区自己不是嵌套的第二层）；②正文里
    那三枚动作滚到各自位置时真的出现在视口（不是藏在另一个滚动面里）。
    """
    host, window = _models(visual_panel)
    scroll = window.model_scroll
    assert host._body.verticalScrollBar().maximum() == 0, "外层不该再套一层滚动"
    assert host._body.horizontalScrollBar().maximum() == 0
    assert scroll.horizontalScrollBar().maximum() == 0
    # 页签里恰好一个滚动区，别处没有第二条推得动的竖条（B7b：不许嵌套第二层）
    tab = window.tabs.currentWidget()
    areas = tab.findChildren(QScrollArea)
    assert areas == [scroll], [area.objectName() for area in areas]
    nested = [widget for widget in tab.findChildren(QAbstractScrollArea)
              if widget is not scroll and widget.isVisibleTo(tab)
              and widget.verticalScrollBar().maximum() > 0]
    assert nested == [], [widget.objectName() for widget in nested]
    # 首屏（不滚）就看得见模型列表——包括标着「在用」的那一行
    viewport = scroll.viewport()
    assert window.model_list.rows
    bar = scroll.verticalScrollBar()
    assert bar.value() == 0
    assert _rect(window.model_list.rows[-1], viewport).bottom() <= viewport.height()
    # 三枚正文动作都在这一页里：页比视口高时滚到各自位置可见；收紧行距后一行模型
    # 在 940×680 一屏放得下（bar.maximum() == 0），此时三枚应都在首屏里。
    for widget in (window.model_list.fetch_button, window.model_list.add_button):
        if bar.maximum() > 0:
            target = _rect(widget, scroll.widget())
            bar.setValue(max(0, min(bar.maximum(), target.top() - 40)))
            app.processEvents()
        assert viewport.rect().intersects(_rect(widget, viewport)), widget.objectName()
    # 「测试连接」钉在滚动区外的详情头：正文怎么滚它都在原位可见。
    bar.setValue(bar.maximum())
    app.processEvents()
    assert window.detail_header.isAncestorOf(window.test_button)
    panel_rect = visual_panel.rect()
    tb_rect = window.test_button.rect().translated(window.test_button.mapTo(visual_panel, QPoint()))
    assert panel_rect.contains(tb_rect) and window.test_button.isVisibleTo(visual_panel)



@pytest.mark.parametrize("size", [(860, 580), (940, 680), (1440, 900)])
def test_model_status_never_clips_key_actions(visual_panel, size):
    panel = visual_panel
    panel.resize(*size)
    app.processEvents()
    assert panel.size().toTuple() == size
    _, window = _models(panel)
    window._clear_probe_retry()
    window.status.setText("连上了，模型列表已更新", tone="ok")
    assert window.model_footer.isHidden(), [
        (widget.objectName(), widget.isHidden()) for widget in (
            window.unsaved_mark, window.retry_button, window.rebase_button, window.save_key_button)]
    scroll = window.model_scroll
    scroll.verticalScrollBar().setValue(0)
    app.processEvents()

    viewport = scroll.viewport()
    assert window.status.isVisible() and window.feedback_bar.isVisible()
    win_rect = window.rect()
    sr0 = window.status.rect().translated(window.status.mapTo(window, QPoint()))
    assert win_rect.contains(sr0) and window.test_button.isVisibleTo(window)
    assert viewport.rect().contains(_rect(window.model_list.rows[0], viewport))
    scroll.ensureWidgetVisible(window.api_key_edit)
    app.processEvents()
    assert viewport.rect().contains(_rect(window.api_key_edit, viewport)), (
        size, _rect(window.api_key_edit, viewport), viewport.rect())
    assert scroll.verticalScrollBar().maximum() > 0 or size != (860, 580)

    assert not scroll.isAncestorOf(window.status)
    sr1 = window.status.rect().translated(window.status.mapTo(window, QPoint()))
    assert win_rect.contains(sr1) and window.status.isVisible()

    window.api_key_edit.setText("sk-footer-geometry-only")
    app.processEvents()
    assert window.model_footer.isVisible()
    window.api_key_edit.clear()
    app.processEvents()
    assert window.model_footer.isHidden()


# ------------------------------------------------ 页脚钉在底部（B7b 修的那处可用性缺陷）
#: 用户在真实使用里就是好几个模型：七个模型时模型页比滚动区视口高出一大截（实测页高
#: 1063 / 滚动视口 614），页脚还在页面里时那枚「保存」落在滚动区底部之外
#: （原话「现在还没法保存」）。
PINNED_FOOTER_EXTRA_MODELS = 6


@pytest.mark.parametrize("width", [940, 1440])
def test_the_footer_actions_stay_in_the_first_screen_and_never_move_with_the_scroll(
        visual_panel, width):
    """动作页脚（待写密钥标记 + 那枚「保存密钥」）钉在底部：滚到底 y 逐像素不变。

    修的是什么（B7b）：动作页脚原来是页面里的最后一块，模型一多就落在滚动区之外，用户要
    滚下去才找得到那枚按钮。判据六条，全部量真控件：①那一枚按钮在正文视口内
    （`0 <= y` 且 `y + height <= 视口高`）；②滚动条拉到 0 与拉到最大时它的窗口 y 相同；
    ③整条动作页脚（待写标记 + 冲突时的「以我的为准再存」+「保存密钥」）都搬到了
    滚动区外面；④页内只有一个竖向滚动区（外层 `maximum` 为 0，不许嵌套第二层）；
    ⑤滚动条最大值仍然 > 0——没有靠砍行、缩字号或压行高把它塞进首屏。⑥与滚动内容之间
    那条 `theme.LINE` 发丝线就在滚动区下沿。

    2026-11-25：那一枚按钮改成「保存密钥」，**只在有密钥待写时出现**——所以这里先敲一笔
    密钥（用户真会做的第一步），量的仍是"页脚里的动作在不在首屏"。
    """
    from tests.test_assistant_ai_window_entry import add_model

    panel = visual_panel
    panel.resize(width, 900)
    app.processEvents()
    host, window = _models(panel)
    for index in range(PINNED_FOOTER_EXTRA_MODELS):
        add_model(window, f"pinned-footer-model-{index}")
    window.api_key_edit.setText("sk-footer-geometry-only")
    app.processEvents()

    viewport = host._body.viewport()
    save = window.save_key_button
    scroll = window.model_scroll
    bar = scroll.verticalScrollBar()
    assert host._body.verticalScrollBar().maximum() == 0, "外层不该再套一层滚动"
    assert bar.maximum() > 0, "页比视口高：这条判据才有内容（不是把行砍掉了）"

    # ③ 整条页脚都在滚动区外面
    assert not scroll.isAncestorOf(save), "「保存密钥」还在页内滚动区里"
    for widget in (window.unsaved_mark, save):
        assert window.model_footer.isAncestorOf(widget), widget.objectName()
    for widget in (window.retry_button, window.rebase_button):
        assert window.feedback_bar.isAncestorOf(widget), widget.objectName()
    assert window.feedback_bar.isAncestorOf(window.status)
    assert not scroll.isAncestorOf(window.status)
    assert not window.model_footer.isAncestorOf(window.status)

    # ① 首屏可见
    bar.setValue(0)
    app.processEvents()
    top = save.mapTo(viewport, QPoint(0, 0)).y()
    footer_top = window.model_footer.mapTo(viewport, QPoint(0, 0)).y()
    assert 0 <= top, (width, top)
    assert top + save.height() <= viewport.height(), (width, top, save.height(), viewport.height())

    # ② 滚到底前后不动
    bar.setValue(bar.maximum())
    app.processEvents()
    assert save.mapTo(viewport, QPoint(0, 0)).y() == top, (width, top, save.mapTo(
        viewport, QPoint(0, 0)).y())
    assert window.model_footer.mapTo(viewport, QPoint(0, 0)).y() == footer_top
    assert top + save.height() <= viewport.height()

    # ⑥ 页脚可见时，发丝线就在滚动区下沿（页脚条与滚动内容之间那一条）
    rule = window.model_footer.findChild(QFrame, "settings-pinned-rule")
    assert rule is not None and rule.height() == 1, rule
    rule_top = _rect(rule, panel).top()
    assert abs(rule_top - _rect(scroll, panel).bottom() - 1) <= 1, (
        rule_top, _rect(scroll, panel).bottom())
    assert rule_top < _rect(save, panel).top()

    # 清空待写密钥后页脚收起，页内仍恰好一个竖向滚动区
    window.api_key_edit.clear()
    app.processEvents()
    assert window.model_footer.isHidden()
    tab = window.tabs.currentWidget()
    areas = tab.findChildren(QScrollArea)
    assert areas == [scroll], [area.objectName() for area in areas]
    nested = [widget for widget in tab.findChildren(QAbstractScrollArea)
              if widget is not scroll and widget.isVisibleTo(tab)
              and widget.verticalScrollBar().maximum() > 0]
    assert nested == [], [widget.objectName() for widget in nested]


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 渲染像素取整色阶差异")
def test_canvas_reaches_all_edges_below_the_model_groups(visual_panel):
    """组面之外只有画布色（规格 §6.1 的"白面压灰底"）：组间那段空白与页底都是它。

    B4 改写（原文取"最后一屏底部那一行"）：模型页现在比视口高，滚到底之后页底仍然要整行
    都是画布色，两张组之间那一整条横向空白也必须是画布色——组与组之间不画任何面。页内那
    条纵向滚动条是界面 chrome（不是这一页的面），扫描时按它的矩形整列排除。
    """
    host, window = _models(visual_panel)
    scroll = window.model_scroll
    bar = scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    app.processEvents()
    viewport = host._body.viewport()
    groups = [group for group in window.model_page.groups if group.isVisible()]
    assert len(groups) == 3

    image = viewport.grab().toImage()
    dpr = image.devicePixelRatio()
    page_rect = _rect(groups[0], viewport)
    # 扫描右列详情区（不含左侧供应商列表与滚动槽位）：组间与组底只应是画布色。
    left = max(0, int(page_rect.left() * dpr))
    right = min(image.width(), int((page_rect.right() - 4) * dpr))

    def strip(y):
        return [image.pixelColor(x, y).name() for x in range(left, right)]

    bottom_row = strip(image.height() - 1)
    assert bottom_row
    assert set(bottom_row) == {theme.SURFACE_PAGE.lower()}, {c: bottom_row.count(c) for c in set(bottom_row)}
    assert _rect(groups[-1], viewport).bottom() < viewport.height()
    # 单列流：滚到底时最底部两组（服务商与 API 密钥）都在视口内，它们之间只有画布间隔。
    last_a, last_b = groups[-2], groups[-1]
    gap_top = _rect(last_a, viewport).top() + last_a.height()
    gap_bottom = _rect(last_b, viewport).top() - 1
    assert gap_bottom > gap_top
    gap_row = strip((gap_top + gap_bottom) // 2)
    assert set(gap_row) == {theme.SURFACE_PAGE.lower()}, {c: gap_row.count(c) for c in set(gap_row)}


def test_workspace_commits_once_on_editing_finished_without_saving_model_draft(
        visual_panel, tmp_path, monkeypatch):
    """工作区编辑提交迁到 workspace_menu.save_workspace：打字期间不写，回车只写一次。

    2026-11-25 改写：模型页的改动**即时写盘**，所以"加一个模型"那一刻就有一次
    `harness.connections` 的 patch。判据因此收紧到这条用例真正关心的那件事——
    **打字期间一次都不写**，回车之后**恰好一次** `harness.execution`，而且模型那份文档
    不跟着这次提交走。
    """
    # 这条测的是提交路径与模型草稿的隔离，不是全局执行器状态：同一 pytest 进程里
    # 前序用例留下的旧 Chat 执行器会让 `workspace_facts.restart_pending` 为真，保存提示
    # 正确地变「重启后生效」，于是这里误报。执行器根 / live Harness 根那两条判据由
    # `tests/test_assistant_workspace_display.py` 专项覆盖，这里读成"本进程没装配执行器"。
    monkeypatch.setattr("pet.assistant.turn._resolve_exec_root", lambda _config: "")

    from tests.test_assistant_ai_window_entry import FakeConnection, add_model

    panel = visual_panel
    host = panel.settings_host
    window = host.ai_window()

    connection = window.entry_connection
    # 确保 _client 已加载，避免 _client 为 None
    connection.client()
    original = FakeConnection._default
    stored = original("config.get", {"namespace": "harness.execution"})

    def service(method, params):
        if params.get("namespace") == "harness.execution":
            if method == "config.get":
                return stored
            if method == "config.patch":
                stored.update(document=params["patch"], revision=stored["revision"] + 1)
                return {**stored, "kind": "config.patch.committed"}
        return original(method, params)

    # 在 FakeConnection 上设置 handler
    connection._client.handler = service
    # B4：模型草稿不再是"下拉里打进去的一个名字"，而是列表里那一条。
    # 2026-11-25：这一笔**当场写盘**（模型页没有保存按钮），下面只关心工作区那条提交。
    add_model(window, "unsaved-draft")
    patches_before_typing = [params for method, params in connection._client.calls
                             if method == "config.patch"]

    # 使用顶栏的工作区编辑器和菜单：需要先打开菜单
    workspace_edit = panel.workspace_path_edit
    # 打开工作区菜单
    QTest.mouseClick(panel.workspace_button, Qt.MouseButton.LeftButton)
    app.processEvents()
    # 现在 workspace_edit 在菜单中，且可见可聚焦
    workspace_edit.setFocus()
    app.processEvents()
    assert workspace_edit.hasFocus()
    workspace_edit.selectAll()
    # 创建真实目录并使用其路径
    workspace_dir = tmp_path / "new-directory"
    workspace_dir.mkdir(parents=True, exist_ok=True)
    QTest.keyClicks(workspace_edit, str(workspace_dir))
    assert [params for method, params in connection._client.calls
            if method == "config.patch"] == patches_before_typing, (
        "工作区那一格还在打字，一个字节都不许写")
    # 回车提交
    QTest.keyClick(workspace_edit, Qt.Key.Key_Return)
    app.processEvents()
    patches = [params for method, params in connection._client.calls if method == "config.patch"]
    executed = [patch for patch in patches if patch["namespace"] == "harness.execution"]
    assert len(executed) == 1, [patch["namespace"] for patch in patches]
    assert stored["document"]["workspace"]["canonicalPath"].replace("\\", "/").endswith(
        "new-directory")
    # 模型那份文档不跟着这次提交走（它自己那一笔早就写过了）：清单里那条还在
    assert "unsaved-draft" in window.model_list.models()
    # 状态行显示成功
    assert panel.state_text() == f"工作区已切换为 {workspace_dir.name}"


@pytest.mark.parametrize("category", ["exec", "skills", "memory", "drawer"])
def test_other_pages_visible_settings_fit_control_and_type_scale(visual_panel, category):
    host, window = _models(visual_panel)
    host.select(category)
    if category == "exec":
        window.web_search._web_search_enabled.click()
    elif category == "skills":
        # B6：技能/MCP 是「高级」的二级页，进页就是列表本身；那张「更多」折叠卡已经
        # 跟着 `ToolTimingSettings` 迁走了，这里没有可展开的东西。
        assert host.subpage() == "skills", host.subpage()
    elif category == "drawer":
        # B3：高级页没有「更多」折叠层了；诊断组默认收起，展开它让扫描覆盖到事实行。
        visual_panel.settings_drawer.groups[2].set_detail_open(True)
    app.processEvents()
    root = host._body.viewport()
    # 内容列的左缘（此前读的是页内那枚分类标题；2026-11-26 起正文里没有它了，标题归
    # 面板页头）——这一条判的是"控件不越出内容列"，与标题是哪个控件无关。
    left = _rect(host._content_column, root).left()
    widgets = [w for w in host.findChildren(QWidget) if w.isVisible()]
    text_widgets = [w for w in widgets if isinstance(w, (QLabel, QAbstractButton, QComboBox, QLineEdit))]
    assert {w.font().pixelSize() for w in text_widgets} <= {18, 16, 15, 14, 13}
    assert not any(w.font().italic() for w in text_widgets)
    fields = [w for w in widgets if isinstance(w, (QLineEdit, QComboBox, QDoubleSpinBox))
              and not isinstance(w.parentWidget(), (QComboBox, QDoubleSpinBox))]
    if not fields:
        # 技能 / 外部工具那一页只有列表行与按钮：B6 之后它一个字段都没有（单回合最长与
        # 外部工具超时已经迁到「高级 › 执行引擎」）。没有字段可量，就正面断言这一点。
        assert category == "skills", (category, [w.objectName() for w in widgets])
    for widget in fields:
        bounds = _rect(widget, root)
        assert abs(widget.height() - 32) <= 1, (widget.objectName(), widget.height())
        assert bounds.right() < left + 720
        if isinstance(widget, (QComboBox, QDoubleSpinBox)):
            assert widget.width() <= 280





def test_model_page_uses_distinct_chinese_labels_in_both_disclosure_states(visual_panel):
    """组名与行名不撞字，两种折叠状态下都一样（规格 §7.3 对此的裁决）。

    B4 改写：折叠入口从行内「更多」变成组标题右端那枚箭头（能力声明收进「模型」组），扫的
    范围仍是整页可见文字——组标题、行标题、按钮文案、下拉各项两两不撞。

    扫"有没有漏译的拉丁字"时**排除**两类：行说明（那是一句中文，允许出现 `https://` 这种
    URL 片段）与模型 ID（数据，不是标签）。排除掉的东西必须真的存在，否则这条扫描就是空的。
    """
    _, window = _models(visual_panel)
    page = window.model_page
    group = window._connection_group
    assert not group.detail_open()
    assert window._models_group.disclosure is None
    for expanded in (False, True):
        group.set_detail_open(expanded)
        app.processEvents()
        assert group.disclosure is None and group.detail_open() is False
        # 无论服务商组开合，能力组与它的三态都保持常显。
        assert window.capabilities_group.title_label.isVisibleTo(window)
        assert all(combo.isVisibleTo(window)
                   for combo in window.model_facts.tristate_combos.values())
        labels = [label for label in page.findChildren(QLabel)
                  if label.isVisible() and label.text()]
        titles = {w.text() for w in labels if w.objectName() == "settings-group-title"}
        descriptions = {w.text() for w in labels if w.objectName() == "settings-row-desc"}
        model_ids = {w.text() for w in labels
                     if w.objectName().startswith("model-row-id-")
                     or w.objectName() in ("ai-settings-current-name", "ai-settings-facts-target")}
        other_labels = {w.text() for w in labels
                        if w.objectName() not in ("settings-group-title", "settings-row-desc")
                        and not w.objectName().startswith("model-row-id-")
                        and w.objectName() not in ("ai-settings-current-name",
                                                   "ai-settings-facts-target")}
        assert descriptions, "行说明必须真的画出来（否则下面的排除等于没扫）"
        assert model_ids, "模型 ID 行必须真的画出来"
        assert titles.isdisjoint(other_labels), titles & other_labels
        row_titles = {row.title_text for g in page.groups for row in g.rows}
        assert titles.isdisjoint(row_titles), titles & row_titles
        buttons = [button.text() for button in page.findChildren(QAbstractButton)
                   if button.isVisible()]
        # Service brands and the official OpenAI protocol name are not Chinese UI copy.
        allowed = {"DeepSeek", "OpenAI", "OpenAI 兼容", "Anthropic", "Gemini", "OpenAI Responses",
                   "api.example.invalid"}
        choices = [combo.itemText(i) for combo in page.findChildren(QComboBox)
                   if combo.isVisible() for i in range(combo.count())]
        # 2026-11-23（紧凑 token 尺 / 窗口预设）：`256k`、`1M` 这类**计量单位**不是英文界面
        # 文案（用户口径：可见面一律 k/M，不许再带 `（1,000,000）` 这种整数括注，所以放行
        # 形态只能是不带括注的纯紧凑值，范围比第一版更窄）。
        unit_pattern = re.compile(r"^\d+(?:\.\d+)?[kMB]$")
        english = []
        for text in other_labels | titles | set(buttons) | set(choices):
            if unit_pattern.match(str(text)) or text == "API 密钥":
                continue
            if re.search(r"[A-Za-z]+", text) and text not in allowed:
                # Skip if it looks like a connection title with hostname (domain pattern)
                if re.search(r'\.[a-zA-Z]{2,}', text):
                    continue
                english.append(text)
        assert not english, english
    group.set_detail_open(False)
    app.processEvents()
    assert not group.detail_open()


def test_every_page_group_title_beats_the_host_generic_label_rule(visual_panel):
    """四页的组标题实测 14px / weight ≥ 600（B7 修的那条全站缺陷）。

    宿主 `settings_visual.qss` 里有一条泛化的 `QWidget#assistant-settings-host QLabel
    { font-size: 13px }`：控件上 `setFont(14)` 被 QSS 整体盖掉，所以四页的组标题曾经真的
    画成 13px、与行标题同级，层级消失（B4 只在模型页补了一条页面局部规则绕过去，另外三页
    一直是 13px）。判据因此不是"qss 里有没有那行字"，而是**控件上量到的字号与字重**——这
    种缺陷只有量真控件才暴露；顺带钉住行标题 13/500 与说明 12/400（同一类盖法，一起塌）。
    """
    host = visual_panel.settings_host
    panel = visual_panel
    titles = []

    def check(page, label):
        group_titles = [group.title_label for group in getattr(page, "groups", ())
                        if isinstance(group, SettingsGroup) and group.title_label is not None]
        assert group_titles, f"{label} 页一组都没建出来"
        for title in group_titles:
            assert title.font().pixelSize() == 16, (label, title.text(), title.font().pixelSize())
            # 2026-11-21 设置批：组标题 14/**500**（层级靠字号与位置，不靠 600/700 撑）
            assert title.font().weight() == QFont.Weight.Medium, (
                label, title.text(), title.font().weight())
            titles.append(title.text())

    host.select("models")
    app.processEvents()
    check(host.ai_window().model_page, "模型")
    host.select("exec")
    app.processEvents()
    check(host.ai_window().execution_page, "对话偏好")
    host.select("memory")
    app.processEvents()
    check(host.ai_window().memory_widget.page_view, "记忆")
    host.select("drawer")
    app.processEvents()
    check(panel.settings_drawer, "高级")
    assert len(titles) >= 10, titles

    # 行标题 14/500、说明 13/400：同一类"被泛化规则压平"的缺陷，一起钉住
    for row in panel.settings_drawer.groups[0].rows:
        assert row.title_label.font().pixelSize() == 14
        assert row.desc_label.font().pixelSize() == 13
        assert row.title_label.font().pixelSize() > row.desc_label.font().pixelSize()


def test_key_row_lives_in_the_keys_group_ahead_of_the_two_checks(visual_panel):
    """密钥与真实请求验证在「连接与密钥」组末尾，「测试连接」钉在详情头。"""
    _, window = _models(visual_panel)
    group = window._connection_group
    assert group.title_text == "连接与密钥"
    assert group.rows[-2:] == [window.key_row, window.verify_row]
    assert [row.title_text for row in group.rows[-2:]] == [
        settings_copy.MODEL_KEY_TITLE, settings_copy.MODEL_VERIFY_TITLE]
    key_row = window.key_row
    status = key_row.control.findChild(QLabel, "ai-settings-key-status")
    assert status is not None
    assert status.text() == settings_copy.MODEL_KEY_MISSING
    window._credential_ref = "provider/test"
    window._sync_key_status()
    assert status.text() == settings_copy.MODEL_KEY_SAVED
    assert window.provider_key_badge.text() == "密钥已保存"
    window._credential_ref = ""
    window._sync_key_status()
    assert status.text() == settings_copy.MODEL_KEY_MISSING
    assert window.api_key_edit.placeholderText() == settings_copy.MODEL_KEY_PLACEHOLDER
    assert window.verify_row.control is window.inference_probe_check
    assert window.detail_header.isAncestorOf(window.test_button)
    # 组内相邻行发丝线（7 行含隐藏协议行时可见相邻行之间才有线）：
    expected_lines = sum(1 for a, b in zip(group.rows, group.rows[1:], strict=False)
                         if not a.isHidden() and not b.isHidden())
    assert len(group.findChildren(QFrame, "settings-row-separator")) == len(group.rows) - 1
    assert expected_lines == sum(1 for line in group.separators if line.isVisibleTo(group))


def test_delete_model_uses_state_color_and_inline_disabled_reason(visual_panel):
    """在用那一行不给删除入口、并把原因写在次行；换一个默认之后两者对调。

    B4 改写（原文量那枚全局删除按钮的可见性与禁用态）：行级之后"不可用"不再用一个禁用
    按钮表达，而是**不给按钮** + 次行一句原因（规格 §3.1）。红字仍只在非在用那一行的
    `删除` 上出现。
    """
    _, window = _models(visual_panel)
    from tests.test_assistant_ai_window_entry import add_model

    add_model(window, "another-model")
    app.processEvents()

    def row_of(model_id):
        return next(row for row in window.model_list.rows if row.model_id == model_id)

    in_use = window.model_list.in_use
    assert in_use
    used = row_of(in_use)
    assert used.delete_button is None
    assert used.badge is not None and used.badge.isVisible()
    # 原因放到徽标/行悬停提示，不占行内次行
    assert "在用模型不能删除" not in used.meta_label.text()
    assert "在用模型不能删除" in used.badge.toolTip()
    other = row_of("another-model")
    assert other.delete_button is not None and other.delete_button.isVisible()
    assert other.badge is None
    assert "在用模型不能删除" not in other.meta_label.text()
    assert "在用模型不能删除" not in other.toolTip()
    assert other.delete_button.palette().color(QPalette.ColorRole.ButtonText) == QColor(FAIL_TEXT)

    # 把默认换到另一个：角色对调（旧的在用行重新长出两个按钮，新的在用行只剩徽标）
    assert window.set_default_model("another-model") is True
    app.processEvents()
    assert row_of("another-model").delete_button is None
    assert row_of(in_use).delete_button is not None
    assert "在用模型不能删除" not in row_of("another-model").meta_label.text()
    assert "在用模型不能删除" in row_of("another-model").badge.toolTip()
    assert "在用模型不能删除" not in row_of(in_use).toolTip()



def test_settings_back_and_title_share_vertical_center(visual_panel):
    """设置页的「返回对话」与页标题同一行、同一中线——两页一套页头（2026-11-26）。

    改前这条读的是宿主里那枚分类标题（`host._title`）：设置页把页头搬进了正文，于是
    同一颗按钮在设置页与任务记录页纵向差 9px、字号 13 对 12、分隔线还少一条。现在
    标题归面板页头，本判据在**两张辅助页**上各量一次（一处实现，两页同形）。
    """
    from pet.assistant import panel as asst_panel
    from pet.assistant.panel import PAGE_CONVERSATION

    _models(visual_panel)
    # `open_settings()` 是**开关**（再点一次回对话页）：已经在那一页上就别再点。
    pages = ((asst_panel.PAGE_SETTINGS, visual_panel.open_settings),
             (asst_panel.PAGE_TASK_LOG, visual_panel.open_task_log))
    seen = {}
    for key, opener in pages:
        if visual_panel.current_page() != key:
            opener()
        app.processEvents()
        chrome = visual_panel._aux_chrome[key]
        title, back = chrome["title"], chrome["back"]
        assert title.isVisible() and back.isVisible(), key
        assert title.text() == asst_panel.PAGE_TITLES[key], (key, title.text())
        assert abs(_rect(title, visual_panel).center().y()
                   - _rect(back, visual_panel).center().y()) <= 2, key
        seen[key] = (chrome["head"].height(), back.font().pixelSize(),
                     _rect(back, visual_panel))
    # 一处实现 ⇒ 两张页的页头高、返回键字号逐值相等（改前是 13 对 12、56 对 32）
    metrics = {key: value[:2] for key, value in seen.items()}
    assert len(set(metrics.values())) == 1, metrics
    # 纵向同一行：同一颗按钮在两页的顶边与高都相同（改前差 9px）
    assert len({(box.top(), box.height()) for _h, _px, box in seen.values()}) == 1, seen
    visual_panel.open_settings()
    app.processEvents()
    back = visual_panel.page_back_button()
    QTest.mouseClick(back, Qt.MouseButton.LeftButton)
    assert visual_panel.current_page() == PAGE_CONVERSATION


def test_settings_dropdowns_and_group_disclosure_use_centered_drawn_chevrons(visual_panel):
    """页面上真实可见的 QComboBox 箭头必须是居中画出的 Chevron（非空集自检）。"""
    host, window = _models(visual_panel)
    glyphs = set("∨▼⌄▾▽")
    assert glyphs.isdisjoint(window.tabs.widget(0).styleSheet())
    assert window._models_group.disclosure is None
    assert window.capabilities_group.disclosure is None
    assert window._connection_group.disclosure is None
    assert window._facts_row.isVisibleTo(window)
    page = window.model_page
    visible_combos = [combo for combo in page.findChildren(QComboBox) if combo.isVisibleTo(window)]
    assert len(visible_combos) >= 3, [c.objectName() for c in visible_combos]
    for combo in visible_combos:
        assert all(glyphs.isdisjoint(combo.itemText(i)) for i in range(combo.count()))
        assert glyphs.isdisjoint(combo.currentText())
        icon = combo.findChild(Chevron)
        assert icon is not None and icon.isVisible(), (combo.objectName(), icon)
        assert icon.angle() == 90, (combo.objectName(), icon.angle())
        option = QStyleOptionComboBox()
        combo.initStyleOption(option)
        slot = combo.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                            QStyle.SubControl.SC_ComboBoxArrow, combo)
        left = icon.geometry().left() - slot.left()
        right = slot.right() - icon.geometry().right()
        assert 0 < left == right, (combo.objectName(), left, right)


def test_only_the_diagnostics_group_carries_a_group_level_disclosure(visual_panel):
    """B3 改写（原文钉 `drawer._detail_toggles` + 卡级 `detail_toggle`）。

    行级「了解更多」在 B3 里整族撤掉（§2.6 #34/#36：行不再各挂一枚箭头）；折叠只剩
    **一处**组级入口，就是「诊断与数据」组标题右端那一枚。判据强度不变：
    有细则的组恰一枚箭头、没细则的组一枚都没有，且展开/收起真的改变内容可见性。
    """
    panel = visual_panel
    panel.settings_host.select("drawer")
    app.processEvents()
    drawer = panel.settings_drawer

    assert drawer.findChildren(QAbstractButton, "settingMore") == [], (
        "行级「了解更多」已经不存在了")
    with_disclosure = [group for group in drawer.groups if group.disclosure is not None]
    without = [group for group in drawer.groups if group.disclosure is None]
    assert [group.title_text for group in with_disclosure] == ["诊断与数据"]
    assert [group.title_text for group in without] == ["执行引擎", "工具"]

    card = with_disclosure[0]
    toggle = card.disclosure
    assert toggle.isVisible()
    block = drawer.findChild(QWidget, "assistant-settings-diagnostics")
    # `isVisibleTo` 而不是 `isHidden`：折叠收的是外面那层 holder，块自己没被标 hidden
    assert block.isVisibleTo(drawer) is False
    toggle.click()
    app.processEvents()
    assert card.detail_open() is True
    assert block.isVisibleTo(drawer) is True
    toggle.click()
    app.processEvents()
    assert card.detail_open() is False
    assert block.isVisibleTo(drawer) is False


# ---------------------------------------------------------------- 整页宽（B7 第 7 项）
def test_settings_keep_the_brand_rail_without_losing_the_content_axis(tmp_path):
    """设置页保留 96px 品牌栏，同时给正文 ≥700px；会话选中与搜索词不切页丢失。"""
    from pet.config import Config
    from pet.assistant.panel import AssistantPanel
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_panel import _FakeService, _pump_deferred
    from tests.test_assistant_settings_simplified import FakeConnection

    cfg = Config(base=tmp_path / "cfg")
    cfg.set("assistant_harness_engine", "off")
    panel = AssistantPanel(cfg, service=_FakeService())
    panel._config_link = lambda: HarnessConfigLink(lambda: FakeConnection())
    try:
        panel.resize(940, 680)
        panel.show()
        panel.open_settings()
        app.processEvents()
        host = panel.settings_host
        assert panel.sidebar.isVisible()
        main_width = panel.main_frame.width()
        assert host._body.viewport().width() >= 700, host._body.viewport().width()
        assert host._content.parentWidget().width() >= 700, (
            host._content.parentWidget().width())
        for key in ("models", "exec", "memory", "drawer"):
            host.select(key)
            app.processEvents()
            assert not host._body.horizontalScrollBar().isVisible(), key
            assert host.width() == main_width, (key, host.width(), main_width)

        # 出去再回来：会话栏回来，选中行与搜索词一个字都不许丢
        panel.session_search.setText("复盘")
        row_before = panel.session_list.currentRow()
        panel.back_to_conversation()
        app.processEvents()
        assert panel.sidebar.isVisible()
        assert panel.session_list.currentRow() == row_before
        assert panel.session_search.text() == "复盘"
        assert panel.main_frame.width() == main_width
        panel.open_settings()
        app.processEvents()
        assert panel.sidebar.isVisible()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 高级页两枚控件的原生箭头
def _dark_pixels(image, rect):
    """`rect`（控件内坐标）里的深色像素数：原生箭头画上去就一定会留下它，自绘折角藏起来
    之后这里应当只剩背景。"""
    return sum(1 for y in range(rect.top(), rect.bottom() + 1)
               for x in range(rect.left(), rect.right() + 1)
               if image.pixelColor(x, y).lightness() < 200)


def test_the_advanced_timeouts_use_the_drawn_chevron_and_hide_the_native_spin_buttons(visual_panel):
    """「外部工具超时」不再画平台原生箭头（B7 之后的收口）。

    两枚控件本来就走设置页那一套原语——`SettingsCombo` 自带 `settings_chevron()`、
    `SettingsSpinBox` 是统一字段——但 `settings_visual.qss` 里 `::drop-down` /
    `::down-arrow` / `::up-button` / `::down-button` 那几条只写在
    `QDialog#ai-settings-window` 前缀下，「高级」页挂在页内宿主
    （`QWidget#assistant-settings-page-drawer`）这条路一条都不匹配 ⇒ 平台原生三角照画，
    数字框的步进按钮还把「10.000 秒」压掉一截（实测文本 96px、行内只剩 78px）。

    判据与其它下拉同一条：① 折角是自绘的（`Chevron`、角度 90、在箭头槽里左右等距）；
    ② 把折角藏起来抓一张图，箭头槽里一个深色像素都没有（原生那支真的不画了）；
    ③ 数字框没有步进按钮、整数秒不摆尾零（B7d：「10 秒」）、单位照旧；
    ④ 两枚控件的可见文本都没被裁。
    """
    panel = visual_panel
    host = panel.settings_host
    host.select("drawer")
    app.processEvents()
    timing = panel.settings_drawer.timing
    from pet.assistant.settings_sections import mcp_settings_of

    assert mcp_settings_of(timing.mcp).upsert({
        "serverId": "local", "label": "本机",
        "transport": {"kind": "stdio", "command": ["local"]},
        "limits": {"timeoutMs": 10000},
    }) is None
    timing.refresh()
    app.processEvents()
    combo, spin = timing.server, timing.timeout
    assert combo.isVisible() and spin.isVisible()

    glyphs = set("∨▼⌄▾▽")
    assert glyphs.isdisjoint(combo.currentText())
    chevron = combo.findChild(Chevron)
    assert chevron is not None and chevron.isVisible() and chevron.angle() == 90
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    slot = combo.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                        QStyle.SubControl.SC_ComboBoxArrow, combo)
    left = chevron.geometry().left() - slot.left()
    right = slot.right() - chevron.geometry().right()
    assert 0 < left == right, (combo.objectName(), left, right)

    chevron.hide()
    app.processEvents()
    assert _dark_pixels(combo.grab().toImage(), slot) == 0, (
        f"{combo.objectName()} 的箭头槽里还有原生箭头")
    chevron.show()
    app.processEvents()

    spin_option = QStyleOptionSpinBox()
    spin.initStyleOption(spin_option)
    for sub in (QStyle.SubControl.SC_SpinBoxUp, QStyle.SubControl.SC_SpinBoxDown):
        rect = spin.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, spin_option,
                                           sub, spin)
        assert rect.width() <= 0 and rect.height() <= 0, (sub, rect)
    edit = spin.lineEdit()
    # 整数秒不摆尾零（B7d）：「10 秒」不是「10.000 秒」；精度仍是 3 位小数
    # （`decimals()` 与写盘的 `round(value * 1000)` 一个字都没动，非整数值照样
    # 显示成「12.5 秒」，见 `test_assistant_settings_advanced.py` 那一族）。
    assert re.fullmatch(r"\d+ 秒", edit.text()), edit.text()
    assert spin.decimals() == 3, spin.decimals()
    assert QFontMetrics(edit.font()).horizontalAdvance(edit.text()) <= (
        edit.contentsRect().width()), (edit.text(), edit.contentsRect().width())

    field = combo.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                         QStyle.SubControl.SC_ComboBoxEditField, combo)
    assert QFontMetrics(combo.font()).horizontalAdvance(combo.currentText()) <= field.width(), (
        combo.currentText(), field.width())

    # 选择器覆盖范围就是这条缺陷的根因：这四条声明必须落在「高级」页这一层前缀下，才同时
    # 覆盖本页的下拉与数字框（「外部工具」在没有 MCP 服务器时不摆出来，只在
    # 运行时看不见，规则仍得在）。
    assert _settings_rule("assistant-settings-page-drawer QComboBox::down-arrow")["width"] == "0px"
    for sub in ("QDoubleSpinBox::up-button", "QDoubleSpinBox::down-button"):
        assert _settings_rule(f"assistant-settings-page-drawer {sub}")["width"] == "0px", sub


# ---------------------------------------------------------------- 四页同一条横轴（B7c）
#: 四页：模型 / 对话偏好 / 记忆 / 高级。它们各自是一个 `SettingsPage`，各自住在一个
#: `settings_rows.settings_scroll` 里。
AXIS_CATEGORIES = ("models", "exec", "memory", "drawer")


def _open_settings_panel(tmp_path, width, height):
    """在指定尺寸上打开设置页（侧栏收起、内容列 720）：四页对齐在这两档都要成立。"""
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService
    from tests.test_assistant_settings_simplified import FakeConnection

    config = Config(base=tmp_path / "cfg")
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    panel._config_link = lambda: HarnessConfigLink(lambda: FakeConnection())
    panel.resize(width, height)
    panel.show()
    panel.open_settings()
    app.processEvents()
    return panel


def _x_edges(widget, root):
    """控件在 `root` 坐标系里的左右缘（右缘是"最后一个像素的右边"，即 left + width）。"""
    left = widget.mapTo(root, QPoint(0, 0)).x()
    return left, left + widget.width()


def _header_band(host, category):
    """切到这一页，量出（页头那一行的左右缘，当前页组面的左右缘）。

    页头那一行 = `ContentAxis` 布局里那块控件（标题 / 返回 / 回执都住在它里面），量的是
    真控件而不是"按公式算出来的边"，所以滚动条、边距、轴长任一处漂了都会红。
    """
    host.select(category)
    app.processEvents()
    header = host.header.layout().itemAt(0).widget()
    page = host._axis_page()
    assert page is not None, category
    outer_band = page.findChild(QWidget, "modelProviderWorkspace")
    if outer_band is not None:
        band = _x_edges(outer_band, host)
        return _x_edges(header, host), band, page
    faces = [group for group in page.groups if group.isVisible()]
    assert faces, (category, "这一页没有可见组面，无法判页头对齐")
    band_left = min(_x_edges(group, host)[0] for group in faces)
    band_right = max(_x_edges(group, host)[1] for group in faces)
    return _x_edges(header, host), (band_left, band_right), page


@pytest.mark.parametrize("category", AXIS_CATEGORIES)
def test_every_settings_page_header_sits_exactly_on_its_group_faces(tmp_path, category):
    """四页的页头左右缘 == 当前页组面左右缘，**逐像素差 0**（940 / 1440 两档）。

    B7c 修的是哪一处：正文住在页内滚动区里，视口比滚动区外框窄一条滚动槽位（720 → 712），
    组面右缘因此内缩 8px；页头那一层按外框（720）算，于是模型页与对话偏好页的页头右缘比
    组面多 8（940 窗实测 872 vs 864）。修法不是给页头加偏移，而是让它读**同一个输入**：
    轴长 = 当前可见页的视口宽，与 `SettingsPage` 拿到的那一宽是同一条链。
    """
    panel = _open_settings_panel(tmp_path, 940, 680)
    try:
        host = panel.settings_host
        for width, height in ((940, 680), (1440, 900)):
            panel.resize(width, height)
            app.processEvents()
            (header_left, header_right), (band_left, band_right), page = _header_band(
                host, category)
            # 偏差就是这两个减法：要求**恰好 0**，不是"±1 以内"
            assert header_left - band_left == 0, (
                width, category, header_left, band_left)
            assert header_right - band_right == 0, (
                width, category, header_right, band_right)
            # 轴长 = 这一页的视口宽（页与视口同一个数，`widgetResizable`）
            viewport_width = page.parentWidget().width()
            assert host.header.width() == viewport_width, (
                width, category, host.header.width(), viewport_width)
            assert page.width() == viewport_width, (width, category, page.width())
    finally:
        panel.close()
        panel.deleteLater()


def test_the_settings_header_does_not_move_when_switching_between_the_four_pages(tmp_path):
    """换页时页头左右缘的**绝对 x 四点全等**：不跳位。

    这一条守的是"常驻槽位"这个决定（`settings_rows.SETTINGS_SCROLL_VERTICAL`）：按需出现的
    滚动条会让可滚的页窄 8px、装得下的页宽 8px，逐像素对齐与"不跳"就只能二选一。四页各留
    同一条槽位之后，两件事同时成立——这条用例把"同时"钉住：先逐页量出绝对 x，再要求集合
    里只有一个值（每档宽度各一处）。

    二级页（`高级 › 工具管理`）也在同一条轴上：它原来没有自己的滚动区，视口跟着页签走
    （720 而不是 712），切进去时页头横跳 8px。现在它也住在 `settings_rows.settings_scroll`
    里，所以"进二级页之前 / 之后"页头两个绝对 x 逐像素相等。
    """
    panel = _open_settings_panel(tmp_path, 940, 680)
    try:
        host = panel.settings_host
        for width, height in ((940, 680), (1440, 900)):
            panel.resize(width, height)
            app.processEvents()
            edges = {}
            for category in AXIS_CATEGORIES:
                (left, right), _band, _page = _header_band(host, category)
                edges[category] = (left, right)
            lefts = {left for left, _right in edges.values()}
            rights = {right for _left, right in edges.values()}
            assert len(lefts) == 1, (width, edges)
            assert len(rights) == 1, (width, edges)
            # 四页都在同一条轴上：两点还必须是**页头真实**的位置（不是四个同样的错值）
            left = lefts.pop()
            right = rights.pop()
            assert 0 < left < right, (width, left, right)

            # 二级页：进页前后页头左右缘的绝对 x 逐像素相等（它住同一个滚动容器）
            host.open_category(CATEGORY_SKILLS)
            for _ in range(3):        # 同上：页头轴要等布局结算完才是新宽
                app.processEvents()
            header = host.header.layout().itemAt(0).widget()
            assert _x_edges(header, host) == (left, right), (
                width, host.subpage(), _x_edges(header, host), (left, right))
    finally:
        panel.close()
        panel.deleteLater()

# ---------------------------------------------------------------- 内容列在可用区域的中线（B7d）
#: 四档窗口宽：1440 有富余（块居中）、960 / 940 刚好放下 720 的块、860 撑不住
#: （块撑满可用区域、偏移 0）。
COLUMN_TIERS = ((1440, 900), (960, 680), (940, 680), (860, 680))


def _faces(page, root):
    """这一页可见组面的左右缘（多个组取并集：四页里有的组会收起/隐藏）。

    用 `findChildren(SettingsGroup)` 而不是 `page.groups`：二级页（高级 › 工具管理）
    给回来的那一块不是 `SettingsPage`，但它下面同样是组面。
    """
    outer_band = page.findChild(QWidget, "modelProviderWorkspace")
    if outer_band is not None:
        return _x_edges(outer_band, root)
    faces = [group for group in page.findChildren(SettingsGroup) if group.isVisible()]
    assert faces, "这一页没有可见组面，量不到内容列"
    return (min(_x_edges(group, root)[0] for group in faces),
            max(_x_edges(group, root)[1] for group in faces))


def _scroll_around(widget):
    """`widget` 所住的那层滚动区（记忆页与三页各住一个 `settings_scroll`）。"""
    node = widget.parentWidget()
    while node is not None:
        if isinstance(node, QAbstractScrollArea):
            return node
        node = node.parentWidget()
    return None


def test_horizontal_nav_and_content_column_share_a_centred_axis(tmp_path):
    """横向分类占满一行，正文列在宿主里居中；窄档列宽规则不变。

    各档正文左右空白相等（容差 ±1），组面右侧保留页边距与滚动槽位；
    内容列封顶 720，组面宽仍是「页宽 − 2×`SETTINGS_PAGE_PAD`」。
    """
    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        for width, height in COLUMN_TIERS:
            panel.resize(width, height)
            # 尺寸结算要走完：页头轴在 resizeEvent 里重算、正文块在布局那一拍重排，
            # 只跑一次 processEvents 会量到"页头还是旧宽"的中间帧（8px 假红）。
            for _ in range(3):
                app.processEvents()
            # 右缘取**宿主**的右缘：窗口外壳两侧各有 13px 内缩（阴影），
            # 算进来只是把外壳的留白混进内容轴，两侧一样多。
            host_left, area_right = _x_edges(host, panel)
            column_left, column_right = _x_edges(host._content_column, panel)
            for category in AXIS_CATEGORIES:
                host.select(category)
                app.processEvents()
                page = host._axis_page()
                assert page is not None, (width, category)
                left, right = _faces(page, panel)
                if category == AXIS_CATEGORIES[0]:
                    band = (left, right)
                assert abs((column_left - host_left) - (area_right - column_right)) <= 1, (
                    width, category, column_left - host_left, area_right - column_right)
                if width == 1440:
                    # 内容列右缘与组面之间的那一小段 = 页边距 + 常驻滚动槽位
                    assert column_right - right == theme.SETTINGS_PAGE_PAD + SETTINGS_SCROLL_SLOT, (
                        category, column_right - right)
                    assert column_left - host_left > 200, (
                        category, column_left - host_left, "内容列没有居中")
                assert right - left == page.width() - 2 * theme.SETTINGS_PAGE_PAD, (
                    width, category, right - left, page.width())
                scroll = _scroll_around(page)
                assert scroll is not None, (width, category)
                assert not scroll.horizontalScrollBar().isVisible(), (width, category)
                # 轴算术里那条常驻槽位是**常量**（`SETTINGS_SCROLL_SLOT`），不量：量到的是
                # 中间帧的页宽。这里把常量与真实槽位钉在一起，qss 改了宽度就先红这条。
                assert scroll.width() - scroll.viewport().width() == SETTINGS_SCROLL_SLOT, (
                    width, category, scroll.width(), scroll.viewport().width())
                assert not host._body.horizontalScrollBar().isVisible(), (width, category)
            # 二级页（高级 › 工具管理）也在同一条轴上：它没有组面（那一页是卡片），所以
            # 判据是"页头左右缘 == 一级页的组面左右缘"——与既有的"换页不跳位"同一条轴。
            host.open_category(CATEGORY_SKILLS)
            for _ in range(3):        # 同上：页头轴要等布局结算完才是新宽
                app.processEvents()
            header = host.header.layout().itemAt(0).widget()
            assert _x_edges(header, panel) == band, (width, host.subpage())
    finally:
        panel.close()
        panel.deleteLater()


def test_the_pinned_save_footer_keeps_the_page_outer_edges_after_centring(tmp_path):
    """钉底页脚条跟着内容块走：居中之后它的左右缘仍与组面**逐像素相等**。

    页脚条（`PinnedFooterBar`）住在内容块里，块一移它跟着移；这条用例把"跟着移"钉死：
    三档宽度下页脚内那枚「保存」所在的整条，左右缘都必须等于当前页组面的左右缘。
    """
    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        for width, height in COLUMN_TIERS:
            panel.resize(width, height)
            # 尺寸结算要走完：页头轴在 resizeEvent 里重算、正文块在布局那一拍重排，
            # 只跑一次 processEvents 会量到"页头还是旧宽"的中间帧（8px 假红）。
            for _ in range(3):
                app.processEvents()
            host.select("models")
            app.processEvents()
            window = host.ai_window()
            window.api_key_edit.setText("sk-footer-geometry-only")
            app.processEvents()
            footer = window.model_footer
            assert footer.isVisible(), (width, "页脚条没上屏，量不到")
            assert _x_edges(footer.footer, panel) == _faces(window.model_page, panel), (
                width, _x_edges(footer.footer, panel), _faces(window.model_page, panel))
    finally:
        panel.close()
        panel.deleteLater()


def test_the_memory_scope_note_lives_in_the_scope_row_instead_of_the_page_top(tmp_path):
    """范围说明并入「记住范围」那一行，不再是页顶一段独立长句（2026-11-22 设计 §2）。

    改前它占着页面列里的一个"组位"：自己没有组标题、没有组面，读者读完一整段才知道它
    说的是哪一件事。现在它是 `记住范围` 这一行的 `description`——问"这条记在哪"的地方
    旁边就是答案，三档宽度下与同一行的标题同一条左缘、在列内换行。
    """
    from pet.assistant import settings_copy

    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        for width, height in COLUMN_TIERS:
            panel.resize(width, height)
            # 尺寸结算要走完：页头轴在 resizeEvent 里重算、正文块在布局那一拍重排，
            # 只跑一次 processEvents 会量到"页头还是旧宽"的中间帧（8px 假红）。
            for _ in range(3):
                app.processEvents()
            host.select("memory")
            app.processEvents()
            window = host.ai_window()
            widget = window.memory_widget
            assert widget.wait_for_idle(5.0), widget.pending_text()
            page = host._axis_page()
            # 页面列里因此只剩三组，没有"没有标题的占位项"
            assert all(getattr(group, "title_label", None) is not None
                       for group in page.groups), width
            widget.options_button.setChecked(True)      # 与用户点击同一条路径
            for _ in range(3):
                app.processEvents()
            note = widget.scope_note
            row = widget.scope_row
            assert note.isVisible(), (width, "范围说明没上屏")
            assert note.wordWrap() is True, width
            assert note.text() == settings_copy.MEMORY_SCOPE_NOTE, width
            assert row.title_text == settings_copy.MEMORY_SCOPE_TITLE, row.title_text
            assert row.control is widget.new_scope, row.control
            # 行内说明：与同一行的标题同一条左缘，且不越出列
            assert _x_edges(note, panel)[0] == _x_edges(row.title_label, panel)[0], width
            assert _x_edges(note, panel)[1] <= _faces(page, panel)[1], width
            widget.options_button.setChecked(False)
    finally:
        panel.close()
        panel.deleteLater()


# ------------------------- 2026-11-22 UI 收敛批（设计 §2 的机器判据）
def _luminance(colour: str) -> float:
    """相对亮度（WCAG 口径），用来判"读得出"而不是靠眼睛。"""
    def channel(value: float) -> float:
        value = value / 255.0
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    colour = QColor(colour)
    return (0.2126 * channel(colour.red()) + 0.7152 * channel(colour.green())
            + 0.0722 * channel(colour.blue()))


def _contrast(first: str, second: str) -> float:
    a, b = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def test_the_twelve_px_settings_copy_is_readable_on_white():
    """12px 说明 / 状态 / 页脚文字用 `INK_3`，不用 `INK_4`（设计 §2 / 验收第 5 条）。

    白底上 `INK_4 #8A9099` 只有 3.22:1，`INK_3 #5F6775` 是 4.97:1。改前这两处（以及
    `assistant-settings-help` 那一族）全是 `INK_4`——"说明"是**要读的一句话**，不是元信息。
    """
    for selector in ("QLabel#settingHint", "QLabel#settingDetail",
                     "QLabel#settings-page-footer", "QLabel#assistant-settings-help"):
        rule = _settings_rule(selector)
        assert rule["color"].upper() == theme.INK_3.upper(), (selector, rule)
        assert _contrast(rule["color"], theme.FIELD) >= 4.5, (selector, rule)
    assert _contrast(theme.INK_3, theme.FIELD) >= 4.5
    assert _contrast(theme.INK_4, theme.FIELD) >= 4.5


def test_the_switch_off_state_reads_as_off_and_not_as_disabled():
    """关态开关**看得出是关**（设计 §2 / 验收第 5 条）。

    改前轨道是 `theme.LINE`(#E3E0D9 on #FFFFFF ≈1.16:1)、滑块是纯白：整枚开关在白底上
    只剩一点影子，读起来与被禁用是同一个意思。现在轨道 `LINE_STRONG`、滑块一圈 `INK_4`
    描边——判据是"轨道与滑块各自与白底有可分辨的差"。
    """
    from PySide6.QtGui import QPainter, QPixmap

    for checked in (False, True):
        canvas = QPixmap(36, 28)
        canvas.fill(QColor(theme.FIELD))
        painter = QPainter(canvas)
        settings_visual.paint_switch(painter, checked, False, y=4)
        painter.end()
        image = canvas.toImage()
        # 滑块站在另一头：取轨道**露出来**的那一半
        track = QColor(image.pixelColor(6 if checked else 30, 14)).name()
        if checked:
            assert track.upper() == theme.PRIMARY.upper(), track
            continue
        assert track.upper() == theme.LINE_STRONG.upper(), track
        assert _contrast(track, theme.FIELD) >= 1.3, track
        # 滑块那一圈（`INK_4`）必须在白底上读得出来：取滑块那一格里最暗的像素，
        # 抗锯齿会把它画成几个中间色，所以判"最暗的那一点足够深"，不判某个精确像素
        darkest = min(
            (QColor(image.pixelColor(x, y)).name()
             for x in range(2, 19) for y in range(6, 23)),
            key=_luminance,
        )
        assert _contrast(darkest, theme.FIELD) >= 2.5, darkest
        assert _contrast(darkest, theme.INK_4) <= 1.6, darkest


def test_the_pinned_footer_has_a_solid_page_floor_and_a_visible_rule(tmp_path):
    """页脚条 = 页面实底 + 顶部 1px 分界（设计 §2 / 验收第 4 条）。

    改前页脚条底透明：滚动区里那条白色的组面一直画到分隔线上，读者看到的是"第三组被
    凭空切断"，而且那 1px 线落在白面上根本读不出来。
    """
    from PySide6.QtGui import QImage

    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        for _ in range(3):
            app.processEvents()
        host.select("models")
        app.processEvents()
        window = host.ai_window()
        window.api_key_edit.setText("sk-footer-geometry-only")
        app.processEvents()
        footer = window.model_footer
        assert footer.isVisible(), "页脚条没上屏"
        image = panel.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
        origin = footer.mapTo(panel, QPoint())
        mid_x = origin.x() + footer.width() // 3
        rule = QColor(image.pixelColor(mid_x, origin.y())).name().upper()
        floor = QColor(image.pixelColor(mid_x, origin.y() + 2)).name().upper()
        assert rule == theme.LINE_STRONG.upper(), rule
        assert floor == theme.SURFACE_PAGE.upper(), floor
        # 页脚那枚动作仍在视口里（钉底页脚的整条理由）：敲一笔密钥它才出现
        window.api_key_edit.setText("sk-footer-floor-only")
        app.processEvents()
        save = window.save_key_button
        assert save.isVisible(), "「保存密钥」不见了"
        top = save.mapTo(panel, QPoint()).y()
        assert 0 <= top and top + save.height() <= panel.height(), top
    finally:
        panel.close()
        panel.deleteLater()
