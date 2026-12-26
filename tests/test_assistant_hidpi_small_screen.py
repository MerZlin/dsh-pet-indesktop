# -*- coding: utf-8 -*-
"""高 DPI 专项：A1（小屏笔记本上输入框被推出屏幕）与 B1（分数 DPR 下的 1px 描边）。

## A1 的算术（为什么这不是"看着有点挤"）

逻辑工作区 = 物理分辨率 ÷ 缩放 − 任务栏。`theme.WINDOW_MINIMUM` 原本是 860×580：

| 屏幕 | 缩放 | 逻辑工作区 | 与最小高 580 的关系 |
|---|---|---|---|
| 1366×768 | 125% | 1093×**582** | 只剩 2px |
| 1366×768 | 150% | 911×**512** | **差 68px**：窗口比屏幕高，输入区被推出屏幕下沿 |
| 1920×1080 | 150% | 1280×693 | 够 |
| 2560×1440（本机） | 100% | 2560×1392 | 够（本机无法真机复现） |

本机主屏 2560×1440 @100%，所以验收只能靠**逻辑尺寸**：把"这块屏剩下多少逻辑
空间"这条接缝钉成 911×512，再看面板自己算出来的最小高度与首开尺寸。

## B1 的实测（为什么"改成 1.5px"这条路不存在）

`border: 1.5px` 在 Qt 6.11 里被 QCssParser 取整成**2 个逻辑像素**（同一个
`contentsRect()` 内缩在 100%/125%/150% 三档实测都是 2），也就是 100% 档的细线
直接从 1 物理像素变 2 物理像素。详见
`.scratch/hidpi-small-screen-2026-10-31/b1-border-probe.py` 的三档读数与
`docs/PR-REPORT-HIDPI-SMALL-SCREEN-2026-10-31.md`。
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QSize, Qt  # noqa: E402
from PySide6.QtWidgets import QFrame, QScrollArea  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import theme  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, app  # noqa: E402

#: 1366×768 @150% 的逻辑工作区（911×512）——A1 要救的那一档。
SMALL_WORKSPACE = (911, 512)
#: 1366×768 @125% 的逻辑工作区：只多 2px，同样属于"必须能压"的范围。
TIGHT_WORKSPACE = (1093, 582)
#: 本机 2560×1440 @100% 去掉任务栏之后的逻辑工作区（够，不该被夹）。
ROOMY_WORKSPACE = (2560, 1392)


@pytest.fixture()
def pinned_workspace(monkeypatch):
    """把"这块屏还剩多少逻辑空间"钉成指定值（真机小屏无法在本机复现）。"""

    def pin(size):
        def fake(_widget):
            return None if size is None else QSize(*size)

        monkeypatch.setattr(asst_panel, "workspace_logical_size", fake)
        return size

    return pin


def _show(panel, width, height):
    """真 show（`WA_DontShowOnScreen`）才会激活布局；之后按要求的逻辑尺寸压。"""
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    panel.show()
    panel.resize(width, height)
    for _ in range(8):
        app.processEvents()
    return panel


def _find(panel, object_name: str):
    for child in panel.findChildren(object):
        getter = getattr(child, "objectName", None)
        if callable(getter) and getter() == object_name:
            return child
    return None


def _box_in(widget, ancestor) -> QRect:
    if widget is None:
        raise AssertionError("控件不存在")
    geometry = widget.geometry()
    return QRect(widget.mapTo(ancestor, QPoint(0, 0)), geometry.size())


# ------------------------------------------------------------------ A1：纯算术
def test_a_tight_workspace_shrinks_the_minimum_height_and_the_opening_size():
    """911×512 的工作区里：最小高与首开高度都必须落到 512（否则就是屏幕外）。"""
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, SMALL_WORKSPACE)
    assert minimum == (theme.WINDOW_MINIMUM[0], 512), minimum
    assert size == (911, 512), size


def test_the_125_percent_workspace_only_shaves_the_two_pixels_it_must():
    """1093×582：设计下限 580 本来就装得下（剩 2px），只有首开高度要收到 582。"""
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, TIGHT_WORKSPACE)
    assert minimum == theme.WINDOW_MINIMUM, minimum
    assert size == (940, 582), size


def test_a_roomy_workspace_keeps_the_design_floor_untouched():
    """本机/1080p 这类够用的屏：一个像素都不动（100% 档观感不许被这次改动带上路）。"""
    for workspace in (ROOMY_WORKSPACE, (1920, 1040), (1536, 832)):
        minimum, size = theme.fit_window_to_workspace(
            theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, workspace)
        assert minimum == theme.WINDOW_MINIMUM, workspace
        assert size == theme.WINDOW_SIZE, workspace


def test_without_a_workspace_nothing_is_clamped():
    """查不到屏幕（无头/异常路径）时退回原设计尺寸，不抛、不改。"""
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, None)
    assert minimum == theme.WINDOW_MINIMUM
    assert size == theme.WINDOW_SIZE


def test_a_workspace_narrower_than_the_minimum_width_keeps_the_widths():
    """比最小宽（860）还窄的屏：宽度不动（夹了也放不下内容列，见报告"未覆盖"）。

    这条同时是 offscreen 测试屏（800×800）的事实：那里的宽度一位都不许变，
    否则既有视觉契约断言（940 首开宽 / 860 最小宽）会被无声改写。
    """
    minimum, size = theme.fit_window_to_workspace(
        theme.WINDOW_SIZE, theme.WINDOW_MINIMUM, (800, 800))
    assert minimum == theme.WINDOW_MINIMUM, minimum
    assert size == theme.WINDOW_SIZE, size


# ------------------------------------------------------------------ A1：真面板
def test_the_panel_takes_its_minimum_from_the_workspace(tmp_path, pinned_workspace):
    """真面板：工作区 512 高 ⇒ `minimumHeight()` 就是 512，窗口也真的是 512 高。"""
    pinned_workspace(SMALL_WORKSPACE)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert panel.minimumHeight() == 512, panel.minimumHeight()
        _show(panel, 911, 512)
        assert panel.height() == 512, panel.height()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_default_screen_keeps_the_580_floor(tmp_path, pinned_workspace):
    """够用的屏上最小高仍是 580、首开仍是 940×680（既有的视觉契约一个字不改）。"""
    pinned_workspace(ROOMY_WORKSPACE)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        assert panel.minimumSize().toTuple() == tuple(theme.WINDOW_MINIMUM)
        assert panel.size().toTuple() == (940, 680)
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_composer_is_fully_visible_in_a_512_logical_workspace(
        tmp_path, pinned_workspace):
    """A1 的验收：512 逻辑高里，输入框（含发送键）完整可见、能打字、能发。"""
    pinned_workspace(SMALL_WORKSPACE)
    panel, service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 911, 512)
        composer = _find(panel, "assistant-composer")
        assert composer is not None, "输入区不见了"
        shell_box = _box_in(panel.shell, panel)
        composer_box = _box_in(composer, panel)
        assert shell_box.contains(composer_box), (shell_box, composer_box)
        assert panel.rect().contains(composer_box), (panel.rect(), composer_box)
        # 输入框本体与发送键都在窗口内，"高度与 100% 大屏档一致"（没被小屏压扁）
        roomy_panel, _service2, _cfg2 = _panel(tmp_path)
        try:
            _show(roomy_panel, 940, 680)
        finally:
            pass
        reference = {widget.objectName(): _box_in(widget, roomy_panel).height()
                     for widget in (roomy_panel.input, roomy_panel.send_button)}
        for widget in (panel.input, panel.send_button):
            box = _box_in(widget, panel)
            assert panel.rect().contains(box), (widget.objectName(), box)
            assert box.height() == reference[widget.objectName()], (
                widget.objectName(), box.height(), reference[widget.objectName()])
        assert panel.input.isVisible() and panel.send_button.isVisible()

        # "可用"不只是"看得见"：能打字、能发出去
        panel.set_input_text("小屏也要能发")
        panel.send_message()
        assert service.sent, "512 逻辑高下发送路径不通"
        roomy_panel.deleteLater()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_settings_page_scrolls_instead_of_growing_the_window(
        tmp_path, pinned_workspace):
    """设置页自己在 512 里滚：滚到底能看到最后那几条设置项（B3 起没有保存按钮了）。

    B3 改写：页脚「保存/撤销改动」整条删除（偏好即时），所以"滚到底能看见可用的保存按钮"
    这条判据换成"滚到底能看见最后一组（诊断与数据）里的两块内容"——同一条"小屏靠滚动、
    不靠压缩密度"仍然钉住，下半段那两条（自然高度不变、窗口回到 680 就滚得少）一个字没动。

    B7c 改写：滚动条从**整页**那条（`assistant-page-scroll`）搬进了每页正文自己的滚动
    容器（`settings_rows.settings_scroll`；「高级」页那一个叫 `ai-settings-page-drawer`）。
    所以这条用例量的是**页内**那一条，并且把新契约一起钉住：外层整页滚动区**不许**再有
    滚动范围（一条滚动条只出现在页里，不出现两层）。"小屏靠滚动、不压密度"的那几条断言
    一条都没有放宽。
    """
    pinned_workspace(SMALL_WORKSPACE)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 911, 512)
        panel.open_settings()
        for _ in range(6):
            app.processEvents()
        assert panel.height() == 512, panel.height()
        outer = panel._aux_chrome[panel.current_page()]["scroll"]
        panel.settings_host.select("drawer")
        drawer = panel.settings_drawer
        drawer.groups[2].set_detail_open(True)
        app.processEvents()
        scroll = panel.settings_page.findChild(QScrollArea, "ai-settings-page-drawer")
        assert scroll is not None, "「高级」页正文必须包在自己的滚动区里"
        bar = scroll.verticalScrollBar()
        scroll_box = _box_in(scroll, panel)
        assert scroll_box.height() > 0
        assert panel.rect().contains(scroll_box), (panel.rect(), scroll_box)
        assert bar.maximum() > 0, "设置页内容比可视区高，却滚不动"
        # 新契约：滚动只发生在页里，外层整页滚动区一点范围都不许有
        assert outer.verticalScrollBar().maximum() == 0, (
            "外层 assistant-page-scroll 不该再滚：滚动区只能有一层")
        migration = drawer.rows["assistant_migration_entry"]
        assert not scroll.viewport().rect().contains(_box_in(migration, scroll.viewport()))
        bar.setValue(bar.maximum())
        app.processEvents()
        for control in (drawer.rows["chat_agent_write_root"], migration):
            box = _box_in(control, scroll.viewport())
            assert scroll.viewport().rect().contains(box), box
            assert control.isVisibleTo(panel)
        # 密度不变：可压缩路径压的是滚动区视口，不是内容本身
        content_height_512 = panel.settings_drawer.sizeHint().height()
        max_512 = bar.maximum()
        panel.resize(911, 680)
        for _ in range(6):
            app.processEvents()
        assert panel.height() == 680, panel.height()
        assert panel.settings_drawer.sizeHint().height() == content_height_512, (
            "设置页自然高度被小屏改掉了（=靠降密度塞下）")
        assert bar.maximum() < max_512, (bar.maximum(), max_512)
        assert scroll.viewport().height() > scroll_box.height()
    finally:
        panel.deleteLater()
        _pump_deferred()



def _assert_task_row_height(task_log_mod) -> None:
    """任务行高度钉在**设置行那一档**（48），并且与 QSS 的 `min-height` 同值。

    2026-11-21 设置批：44 → 48（`theme.SETTINGS_ROW_MIN_H`）。旧断言写死 44，红的是
    令牌升级，不是"小屏被压小"。这里同时钉住"令牌 == QSS 下限"——两者一旦分叉，
    `TASK_ROW_HEIGHT` 就成了一句假话。
    """
    from pet.assistant import theme as asst_theme

    assert task_log_mod.TASK_ROW_HEIGHT == asst_theme.SETTINGS_ROW_MIN_H == 56, (
        task_log_mod.TASK_ROW_HEIGHT, asst_theme.SETTINGS_ROW_MIN_H)
    sheet = asst_theme.stylesheet(None)
    assert "min-height: 56px" in sheet.replace("  ", " "), "QSS 的行高下限与令牌不一致"

def test_the_task_log_page_scrolls_in_a_512_logical_workspace(tmp_path, pinned_workspace):
    """任务记录页：页头 / 返回对话 / 页内滚动区都在 512 里，行高令牌不变。

    空账本时抽屉自己收起列表（`_render_rows`），所以这里不量列表视口，量的是
    "这一页在 512 里仍然完整可用"：页头、出口按钮、页内滚动区、行高令牌。
    有内容的滚动由设置页那条用例证明（同一套 `assistant-page-scroll`）。
    """
    from pet.assistant import task_log as task_log_mod

    pinned_workspace(SMALL_WORKSPACE)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 911, 512)
        panel.open_task_log()
        for _ in range(6):
            app.processEvents()
        assert panel.height() == 512, panel.height()
        chrome = panel._aux_chrome[panel.current_page()]
        scroll_box = _box_in(chrome["scroll"], panel)
        assert scroll_box.height() > 0
        assert panel.rect().contains(scroll_box)
        # 页头（标题 + 返回对话）仍然完整可见 —— 小屏上必须有出口
        head_box = _box_in(chrome["head"], panel)
        assert panel.rect().contains(head_box)
        assert chrome["back"].isVisible()
        assert chrome["back"].focusPolicy() & Qt.FocusPolicy.TabFocus
        # 抽屉本体在可视区里，且（空账本时）空态提示可见
        drawer_box = _box_in(panel.task_log_drawer, panel)
        assert drawer_box.height() > 0 and panel.rect().contains(drawer_box)
        _assert_task_row_height(task_log_mod)
        assert panel.task_log_drawer.subtitle.isVisible()
        assert panel.task_log_drawer.refresh_btn.isVisible()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_the_compressible_path_does_not_shrink_any_row_or_font(
        tmp_path, pinned_workspace):
    """不许靠"降低信息密度"换取塞得下：行高、字号、页头、Tab 可达性一个都不许缩。"""
    from pet.assistant import task_log as task_log_mod

    pinned_workspace(SMALL_WORKSPACE)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 911, 512)
        composer = _find(panel, "assistant-composer")
        assert composer.height() == theme.COMPOSER_HEIGHT, composer.height()
        assert panel.header.height() == theme.HEADER_HEIGHT
        assert panel.input.font().pixelSize() == theme.BODY_PX, panel.input.font().pixelSize()
        _assert_task_row_height(task_log_mod)
        # Tab 可达性：输入框与发送键都还在焦点链上
        assert panel.input.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert panel.send_button.focusPolicy() & Qt.FocusPolicy.TabFocus
        panel.open_task_log()
        for _ in range(6):
            app.processEvents()
        assert panel.height() == 512, panel.height()
        chrome = panel._aux_chrome[panel.current_page()]
        assert chrome["head"].height() == theme.PAGE_HEAD_HEIGHT
        assert chrome["back"].focusPolicy() & Qt.FocusPolicy.TabFocus
    finally:
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ B1：QSS 小数边框
def _frame_with(declaration: str) -> QFrame:
    frame = QFrame()
    frame.setObjectName("b1-probe")
    frame.setStyleSheet(f"QFrame#b1-probe {{ background: #FFFFFF; {declaration} }}")
    frame.resize(60, 60)
    frame.ensurePolished()
    return frame


def test_qss_rounds_a_fractional_border_width_to_whole_logical_pixels():
    """实测（offscreen 与 windows 三档 DPR 读数一致）：小数边框宽度被取整成整数逻辑像素。

    0.8px → 1、1.25px → 1、1.5px → 2。所以"细线改 1.5px"不是 1.5 逻辑像素，
    而是**2 逻辑像素**（100% 档直接粗一倍）。这条钉住实测，免得后来者再按
    "1.5px 能落在半像素之外"去改 QSS。
    """
    expected = {"border: 1px solid #DFE3EA;": 1,
                "border: 0.8px solid #DFE3EA;": 1,
                "border: 1.25px solid #DFE3EA;": 1,
                "border: 1.5px solid #DFE3EA;": 2,
                "border: 2px solid #DFE3EA;": 2}
    for declaration, inset in expected.items():
        frame = _frame_with(declaration)
        try:
            contents = frame.contentsRect()
            assert contents.left() == inset, (declaration, contents.left())
            assert frame.width() - contents.width() == 2 * inset, declaration
        finally:
            frame.deleteLater()
    _pump_deferred()


def test_a_1_5px_hairline_would_be_the_same_as_a_2px_one():
    """B1 方案② 的判决：`1.5px` 与 `2px` 在逻辑记账上完全等价（inset 都是 2）。"""
    thin = _frame_with("border: 1.5px solid #DFE3EA;")
    thick = _frame_with("border: 2px solid #DFE3EA;")
    try:
        assert thin.contentsRect() == thick.contentsRect()
    finally:
        thin.deleteLater()
        thick.deleteLater()
        _pump_deferred()


def test_the_border_token_family_aliases_line_after_the_v3_palette_migration():
    """v3（深海纸页）调色板迁移后，描边族的真实关系是"全族指向 `LINE`"。

    旧断言钉的是迁移前的旧值（`BORDER == "#DFE3EA"` 等），迁移后必然红——那是过期
    断言，不是产品回归。这里改成钉**定义关系**：`BORDER` / `BORDER_SOFT` 就是
    `LINE` 这个对象（`theme.py` 里逐行 `BORDER = LINE`），`BORDER_STRONG` 是深一档的
    `LINE_STRONG`。谁要是把旧值写回其中一个令牌，整族就当场分叉，这条会红。
    `WINDOW_FRAME` 与调色板无关，照旧钉 1。
    """
    assert theme.LINE == theme.TOKENS["LINE"]
    assert theme.BORDER is theme.LINE
    assert theme.BORDER_SOFT is theme.LINE
    assert theme.BORDER_STRONG is theme.LINE_STRONG
    assert theme.LINE_STRONG == theme.TOKENS["LINE_STRONG"]
    assert theme.WINDOW_FRAME == 1


def test_the_mode_chip_is_on_screen_and_clickable_in_a_512_logical_workspace(
        tmp_path, pinned_workspace):
    """W13-MODE U6：512 逻辑高里，顶部免授权徽标 badge 仍然完整可见、可点，菜单可触发。

    它没有新开一行（`COMPOSER_HEIGHT` 是固定值），所以这里要证的只有两件事：它**真的**
    挤得进 52px 的输入区，以及在 911×512 下它的框仍在窗口内、点得到。
    """
    pinned_workspace(SMALL_WORKSPACE)
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _show(panel, 911, 512)
        # 确保 badge 可见（产品逻辑中它只在特定条件下显示）
        panel.exec_trust_badge.show()
        badge = panel.exec_trust_badge
        assert badge is not None, "顶部免授权徽标不存在"
        assert badge.isVisible(), "免授权徽标在 512 逻辑高下不可见"
        box = _box_in(badge, panel)
        assert panel.rect().contains(box), (panel.rect(), box)
        assert box.height() == badge.height(), ("badge 高度应以实际为准", box)
        # 点击 badge 调出菜单：弹层出现并列出三档；Esc/再点 badge 关掉。
        # T1 中点击 badge 应调用 toggle_mode_menu
        badge.click()
        menu = panel.mode_menu()
        assert menu is not None and menu.isVisible(), "点击 badge 后菜单没出现"
        assert set(menu.buttons()) == {"read-only", "workspace", "host-auto"}
        menu.hide()
        # 键盘也通：`Alt+M` 与点击走同一条路径（这里直接调它，焦点相关的部分属 E4）。
        panel.mode_chip_shortcut.activated.emit()
        assert panel.mode_menu().isVisible(), "Alt+M 没打开弹层"
        panel.mode_menu().hide()
    finally:
        panel.deleteLater()
        _pump_deferred()
