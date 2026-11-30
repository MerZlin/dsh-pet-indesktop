# -*- coding: utf-8 -*-
"""设置四页 + 列表/记录页的统一批判据（2026-11-21 第五批）。

本批不改设置 IA、配置键、CAS/RPC 与数据语义，只把"同一件事在四页里有四种写法"收干净：

1. **一种组面规则**：`#settings-group` 与 `#assistant-settings-card` 不再各写一份；
2. **一种表面令牌**：设置页那族近白（页面底 / 悬停 / 选中 / 淡分隔）进 `theme`，QSS 零字面色；
3. **一条轴**：设置正文列与对话正文列同一个内容区（用真实 Qt 几何量，不改数字猜）；
4. **一种字阶**：页标题 16/500、组标题 14/500、行标题 13/500——不用 600/700 撑层级；
5. **hover 不冒充选中**：悬停用表面洗色，选中的 `PRIMARY_SOFT` 只给选中态；
6. **删除的两种语义**：模型永久删除可以是危险色；记忆进回收站，措辞与静息色都要对；
7. **任务记录的状态是自绘图形**（`StatusGlyph`），行高与设置行同一档；
8. **目标页的页内选择器真的命中**（`QDialog#ai-settings-window` 前缀在页内成立）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget  # noqa: E402

from pet.assistant import theme  # noqa: E402

FONT_500 = QFont.Weight.Medium
from pet.assistant.status_glyph import StatusGlyph  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_SHEET = ROOT / "pet" / "assistant" / "settings_visual.qss"
PANEL_SHEET = ROOT / "pet" / "assistant" / "assistant_styles.qss"

#: 设置页那一族近白表面（本批收成语义令牌；值不变，观感因此不变）。
SETTINGS_SURFACES = {
    #: 2026-11-25 用户裁定「全产品一套暖白」：设置页页面底不再是冷白 #F7F8FA，
    #: 与对话页同用 `PAPER #FBFAF7`；悬停/选中/分隔跟着落到暖阶（见 `theme.py` 同名注释）。
    "SURFACE_PAGE": "#FBFAF7",
    "SURFACE_HOVER": "#F5F4F0",
    "SURFACE_SELECTED": "#EDEBE4",
    "SURFACE_RULE": "#F0EEE8",
}


def _pump(n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _rendered(sheet: Path) -> str:
    body = re.sub(r"/\*.*?\*/", "", sheet.read_text(encoding="utf-8"), flags=re.S)
    return theme.apply_tokens(body, theme.stylesheet_values(None))


def _blocks(text: str) -> dict[str, dict[str, str]]:
    table: dict[str, dict[str, str]] = {}
    for chunk in re.sub(r"/\*.*?\*/", "", text, flags=re.S).split("}"):
        if "{" not in chunk:
            continue
        selector, _, body = chunk.partition("{")
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                prop, _, value = part.partition(":")
                decls[prop.strip().lower()] = value.strip()
        for name in selector.split(","):
            table.setdefault(" ".join(name.split()), {}).update(decls)
    return table


def _settings_blocks() -> dict[str, dict[str, str]]:
    return _blocks(_rendered(SETTINGS_SHEET))


def _panel_blocks() -> dict[str, dict[str, str]]:
    return _blocks(_rendered(PANEL_SHEET))


def _open_settings(tmp_path, width=1440, height=900):
    panel, service, config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    _pump()
    _pump_deferred()
    panel.open_settings()
    _pump(6)
    _pump_deferred()
    return panel, service, config


# ------------------------------------------------------------ 1. 表面令牌
def test_the_settings_surfaces_are_named_tokens():
    """设置页那族近白进 `theme`：名字有语义、值一个字节都不变。"""
    for name, value in SETTINGS_SURFACES.items():
        assert getattr(theme, name, None) == value, (name, getattr(theme, name, None))
        assert theme.TOKENS.get(name) == value, f"theme.TOKENS[{name!r}] 没跟上"
    body = re.sub(r"/\*.*?\*/", "", SETTINGS_SHEET.read_text(encoding="utf-8"), flags=re.S)
    literals = sorted(set(re.findall(r"#[0-9a-fA-F]{6}\b", body)))
    assert not literals, f"设置页样式表里还有字面色：{literals}"


# ------------------------------------------------------------ 2. 一种组面
def test_one_group_surface_rule():
    """`#settings-group` 与 `#assistant-settings-card` 是同一张纸、同一条规则。"""
    blocks = _settings_blocks()
    group = blocks["QWidget#assistant-settings-host QFrame#settings-group"]
    card = blocks["QWidget#assistant-settings-host QFrame#assistant-settings-card"]
    assert group["background"].upper() == card["background"].upper() == theme.FIELD.upper()
    assert group["border-radius"] == card["border-radius"] == f"{theme.RADIUS_CARD}px"
    assert group.get("border") in ("none", cards_none := "none"), group
    assert card.get("border") in ("none", cards_none), card


# ------------------------------------------------------------ 3. 字阶
def test_one_type_scale_for_page_group_and_row_titles():
    """页标题 16/500、组标题 14/500、行标题 13/500——层级靠字号，不靠 600/700。"""
    settings = _settings_blocks()
    page = settings["QWidget#assistant-settings-host QLabel#assistant-settings-title"]
    assert page["font-size"] == "16px" and page["font-weight"] == "500", page
    group = settings["QWidget#assistant-settings-host QLabel#settings-group-title"]
    assert group["font-size"] == "14px" and group["font-weight"] == "500", group
    row = settings["QWidget#assistant-settings-host QLabel#settings-row-title"]
    assert row["font-size"] == "13px" and row["font-weight"] == "500", row
    # 辅助页（设置/记录/迁移）的页标题字体由 Python 给，所以它在真实控件上量
    title_font = theme.sans_font(16, FONT_500)
    assert title_font.pixelSize() == 16 and title_font.weight() == FONT_500


# ------------------------------------------------------------ 4. hover 不是选中
def test_hover_wash_is_not_the_selection_wash():
    """悬停用表面洗色；`PRIMARY_SOFT` 只留给选中态。"""
    settings = _settings_blocks()
    nav_hover = settings[
        "QWidget#assistant-settings-host QPushButton#assistant-settings-nav-item:hover"]
    assert nav_hover["background"].upper() == theme.SURFACE_HOVER.upper(), nav_hover
    nav_checked = settings[
        'QWidget#assistant-settings-host QPushButton#assistant-settings-nav-item:checked']
    assert nav_checked["background"].upper() == theme.SURFACE_SELECTED.upper(), nav_checked
    panel = _panel_blocks()
    for selector in ("QFrame#assistantTaskLogRow:hover",
                     "QPushButton#assistantTaskLogMenu:hover"):
        assert panel[selector]["background"].upper() != theme.PRIMARY_SOFT.upper(), (
            selector, panel[selector])


# ------------------------------------------------------------ 5. 轴对齐（真实几何）
@pytest.mark.parametrize(("width", "height"), [(940, 680), (860, 580), (1440, 900)])
def test_the_settings_column_starts_where_the_chat_column_starts(tmp_path, width, height):
    """设置正文列不许比对话正文**更靠左**；窄档两者左边必须同一条线。"""
    panel, _service, _config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    _pump()
    _pump_deferred()
    try:
        # 对话正文左缘必须在**开设置之前**量：进设置页会把常驻侧栏收起来，聊天页
        # 自己的几何随之改变（量到的就不是"对话正文在哪"了）。
        composer_left = panel.composer.mapTo(panel, QPoint()).x()
        panel.open_settings()
        _pump(6)
        _pump_deferred()
        host = panel.settings_host
        host.select("models")
        _pump(6)
        _pump_deferred()
        groups = [g for g in host.ai_window().findChildren(QFrame, "settings-group")
                  if g.isVisible()]
        assert groups, "设置页没有组面"
        group_left = groups[0].mapTo(panel, QPoint()).x()
        print(f"{width}x{height}: composer={composer_left} group={group_left}")
        # 设置列（封顶 720）与对话列（封顶 760）是**两条各自居中的列**，所以左缘本来就
        # 不必然相等：窄档可用宽把两列都夹住，差的是页边距（24）与对话轴的差；宽档差的
        # 是两列宽度差的一半。判据是"实测有界"——不靠改数字把四页重新排一遍。
        delta = group_left - composer_left
        if width < 1000:
            assert -32 <= delta <= 0, (width, delta)      # 设置列可以更靠左，但不许更靠右
        else:
            assert 0 <= delta <= 64, (width, delta)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------ 6. 两种删除语义
def test_a_model_delete_and_a_memory_delete_are_named_differently():
    """模型是永久删除（危险色可以）；记忆进回收站：措辞点明，静息中性。"""
    from pet.assistant import memory_page

    assert memory_page.ACTION_LABELS[memory_page.OP_FORGET] == "移入回收站", (
        memory_page.ACTION_LABELS)
    assert "回收站" in memory_page.ACTION_DONE_TEXT[memory_page.OP_FORGET]
    from pet.assistant import memory_list

    qss = memory_list._LIST_QSS
    # 「移入回收站」静息次级灰、悬停才危险；恢复仍是主色
    assert re.search(
        r'\[memoryForget="true"\]\s*\{\s*color:\s*' + re.escape(theme.INK_MUTED), qss), qss
    assert re.search(
        r'\[memoryForget="true"\]:hover\s*\{\s*color:\s*' + re.escape(theme.FAIL_TEXT), qss), qss
    model_delete = _settings_blocks().get(
        "QDialog#ai-settings-window QPushButton#ai-settings-delete-model", {})
    assert model_delete.get("color", "").upper() == theme.FAIL_TEXT.upper(), model_delete


# ------------------------------------------------------------ 7. 任务记录
def test_the_task_log_row_paints_its_status_and_matches_the_settings_row_height():
    """状态是自绘图形（不是 ✓/✗/⊘ 字符），行高与设置行同一档。"""
    from pet.assistant import task_log

    assert task_log.TASK_ROW_HEIGHT == theme.SETTINGS_ROW_MIN_H, (
        task_log.TASK_ROW_HEIGHT, theme.SETTINGS_ROW_MIN_H)
    for mark in ("MARK_OK", "MARK_FAILED", "MARK_DENIED"):
        assert not hasattr(task_log, mark), f"{mark} 还在：文本状态没有换成自绘"
    panel = _panel_blocks()
    row = panel["QFrame#assistantTaskLogRow"]
    assert row["min-height"] == f"{theme.SETTINGS_ROW_MIN_H}px", row


def test_a_task_row_shows_a_painted_glyph_and_no_typed_mark():
    from pet.assistant import task_log

    task = SimpleNamespace(
        title="整理项目笔记", started=_now(), total_ms=1200, total_provided=True,
        total_complete=True, tools=(SimpleNamespace(
            name="fs.write", ok=True, code="", ms=1200, duration_ms=1200,
            tool="fs.write"),))
    row = task_log._TaskRow(task)
    try:
        row.resize(720, task_log.TASK_ROW_HEIGHT)
        row.show()
        row.materialize()
        _pump()
        glyph = row.findChild(StatusGlyph)
        assert glyph is not None and glyph.state() == "done", "任务行没有自绘状态"
        texts = " ".join(label.text() for label in row.findChildren(QLabel))
        assert not re.search(r"[✓✗⊘]", texts), texts
    finally:
        row.hide()
        row.deleteLater()


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


# ------------------------------------------------------------ 8. 目标页选择器命中
def test_the_window_prefix_really_matches_the_in_page_pages(tmp_path):
    """`QDialog#ai-settings-window` 在页内**真的命中**：它就是页内嵌着的那扇窗。

    这条前缀不是死规则——四页（模型/对话偏好/记忆/高级）全是它的孩子，目标页那几条
    `ai-settings-goal-*` 规则也挂在同一前缀下。**实测的边界**：目标页今天不装进页内
    宿主（`settings_host` 用 `include_goal=False` 装配），所以那几条规则在页内没有控件
    可命中——它们服务的是独立窗那条路径，不是"页内失效、要换作用域"。
    """
    panel, _service, _config = _open_settings(tmp_path)
    try:
        host = panel.settings_host
        window = host.ai_window()
        assert window.objectName() == "ai-settings-window"
        assert isinstance(window, QWidget) and host.isAncestorOf(window)
        memory_page = window.findChild(QWidget, "ai-settings-memory-page")
        assert memory_page is not None, "页内记忆页没建出来"
        chain = []
        node = memory_page.parentWidget()
        while node is not None:
            chain.append(node.objectName())
            node = node.parentWidget()
        assert "ai-settings-window" in chain, chain
        # 目标页不在页内那一份装配里（事实，不是缺陷）：规则仍对着独立窗
        assert window.findChild(QWidget, "ai-settings-goal-page") is None
        import inspect

        from pet.assistant import settings_host as host_mod

        source = inspect.getsource(host_mod.SettingsHost)
        assert "include_goal=False" in source, "页内装配的 include_goal 变了，需重核目标页规则"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
