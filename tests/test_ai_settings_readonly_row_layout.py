# -*- coding: utf-8 -*-
"""W61：「工作区与执行」页的只读行在「窄宽 + 大字号」下必须读得全、且不许横向滚动。

缺陷现场（150% 字体，`QT_QPA_PLATFORM=offscreen` 实测）：这两行是**单行 `QPushButton`**，
它既不换行也不省略，`sizeHint().width()` 直接把整页的最小宽度顶到 1082px——compact(720)
下横向滚动条 range 390、standard(900) 下 210，用户要横向拖着才能读完一句只读事实。

修法口径（`.agents/skills/qt-ui-review/SKILL.md` 的 Shared UX Contract）：**这两行是
只读的成句事实**（不是路径/ID 这类标识符），所以选**换行**——整句始终完整可见，不需要
先 hover 才能读到。判据因此有三条：①三档宽度都不出现横向滚动条；②控件自己的宽度容得下
换行后的全文（`heightForWidth` 不被裁）；③`text()` 仍是那一整句（语义没变：只读回显，
点一下只给"去哪儿改"的提示、不改任何值）。
"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    APPROVAL_COPY,
    EXEC_TIER_COPY,
    PAGE_EXECUTION,
    PAGE_MODELS,
    AiSettingsClient,
)

#: compact / standard / wide 三档（与 `tests/test_settings_default_marks.py` 同口径）。
WIDTH_TIERS = (("compact", 720), ("standard", 900), ("wide", 1200))

#: 150% 字体（系统字体放大 1.5 倍；150% DPI 下逻辑像素里的字号正是这个量级）。
FONT_SCALE = 1.5


class FakeConnection:
    """只会 `call(method, params)` 的最小替身：执行页要的两份文档 + 一条运行时快照。"""

    def __init__(self, live_approval: str = "allow"):
        self.execution = {
            "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake"},
            "execTier": "workspace",
            "approvalMode": "ask",
        }
        #: 这条连接**此刻真的在跑**的审批档（与文档不同，构成最长的那一句）。
        self.live_approval = live_approval

    def call(self, method: str, params: dict):
        if method == "config.schema":
            return {
                "schemaVersion": "pet-config-v1",
                "protocols": ["openai_chat"],
                "namespaces": [
                    {"id": PAGE_MODELS, "title": "模型与连接", "fields": []},
                    {"id": PAGE_EXECUTION, "title": "工作区与执行", "fields": []},
                ],
            }
        if method == "config.get":
            if params["namespace"] == PAGE_MODELS:
                return {"revision": 1, "present": True, "document": {
                    "connections": [{
                        "connectionId": "conn:one",
                        "protocol": "openai_chat",
                        "baseUrl": "https://api.example.invalid/v1",
                        "models": [{"id": "exact-model-a", "facts": {}}],
                    }],
                    "assistantModelRef": {"connectionId": "conn:one",
                                          "modelId": "exact-model-a"},
                }}
            return {"revision": 1, "present": True, "document": dict(self.execution)}
        if method == "runtime.describe":
            return {
                "modelId": "exact-model-a",
                "modelAgreesWithConfiguration": True,
                "workspaceRoot": "D:/fake",
                "workspaceId": "ws:one",
                "approvalMode": self.live_approval,
            }
        raise AssertionError(method)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture
def enlarged_font(app):
    """把应用字号放大到 150%，**用完还原**（别把 1.5 倍字号漏给同进程的其它用例）。"""
    original = QFont(app.font())
    big = QFont(original)
    big.setPointSizeF((original.pointSizeF() or float(original.pointSize())) * FONT_SCALE)
    app.setFont(big)
    try:
        yield big
    finally:
        app.setFont(original)


def _window(app, **kwargs) -> AiSettingsWindow:
    window = AiSettingsWindow(
        AiSettingsClient(FakeConnection(**kwargs)), session_id="session:slot0"
    )
    window.show()
    window.tabs.setCurrentIndex(1)
    app.processEvents()
    return window


def _execution_page(window: AiSettingsWindow) -> QScrollArea:
    page = window.tabs.widget(1)
    assert isinstance(page, QScrollArea), type(page).__name__
    return page


def _settle(app, window: AiSettingsWindow, width: int) -> None:
    window.resize(width, 520)
    app.processEvents()
    window.tabs.setCurrentIndex(1)
    app.processEvents()


def test_the_read_only_rows_never_force_a_horizontal_scrollbar_at_150_percent_font(
    app, enlarged_font
):
    """① 三档宽度都不许出现横向滚动条（150% 字体下逐档实测）。"""
    window = _window(app)
    try:
        page = _execution_page(window)
        for name, width in WIDTH_TIERS:
            _settle(app, window, width)
            body_min = page.widget().minimumSizeHint().width()
            viewport = page.viewport().width()
            assert not page.horizontalScrollBar().isVisible(), (
                f"{name}({width}px)@150%: 出现横向滚动条 "
                f"(range={page.horizontalScrollBar().maximum()}, "
                f"body_min={body_min}, viewport={viewport})")
            assert body_min <= viewport, (
                f"{name}({width}px)@150%: 整页最小宽度 {body_min} 超过视口 {viewport}")
    finally:
        window.deleteLater()


def test_removed_mode_rows_do_not_return_at_any_width(app, enlarged_font):
    window = _window(app)
    try:
        for _, width in WIDTH_TIERS:
            _settle(app, window, width)
            assert not hasattr(window, "tier_label")
            assert not hasattr(window, "approval_label")
    finally:
        window.deleteLater()



#: 一条真的长到会把列顶宽的配置路径（就是现场那一类：临时目录 + 产品目录 + 文件名）。
LONG_PATH = (
    r"C:\Users\me\AppData\Local\Temp\tmp_y1az1dr\config-root"
    r"\dsh-pet-standalone\skills\some-skill\SKILL.md"
)


def test_a_sentence_that_quotes_a_long_path_caps_its_own_minimum_width(app):
    """成句的只读事实：整句换行，而且**最小宽封顶**。

    缺陷现场（W69）：`QLabel` 开了换行之后 `minimumSizeHint().width()` 仍是"最长那个
    不可断的 token"——一句带 110 字符 Windows 路径的说明实测 624px，把整页顶宽、页内右列
    只能横着拖。封顶之后同一句话照样读得全，只是那个 token 会在自己内部折行。
    """
    from pet.assistant import readonly_fact

    fact = readonly_fact.WrappingFact(f"技能目录一个都不存在：看过的位置是 {LONG_PATH}")
    try:
        capped = fact.minimumSizeHint().width()
        cap = fact.fontMetrics().averageCharWidth() * readonly_fact.MAX_MIN_WIDTH_EM
        assert capped <= cap, f"最小宽 {capped} 没封顶（上限 {cap}）"
        assert capped < fact.fontMetrics().horizontalAdvance(LONG_PATH), (
            "这条路径本来就没超过上限，用例证明不了封顶生效")
        # 封顶不是裁字：给到那个宽度时它排成多行（`heightForWidth` 变大），字一个都没少。
        assert fact.heightForWidth(capped) > fact.fontMetrics().height(), (
            "封顶之后没有折行——那就是把字裁了")
    finally:
        fact.deleteLater()


def test_an_identifier_is_elided_with_the_full_text_one_hover_away(app):
    """路径 / ID 类：单行中间省略，全文进 tooltip 与无障碍名，且**不向列要宽**。"""
    from pet.assistant import readonly_fact

    # 按真实用法摆进一条 160px 宽的列里（`resize` 一个没 show 的控件不会派发 resize 事件，
    # 那样量到的还是默认几何，量不出"放不下时怎么画"）。
    host = QWidget()
    column = QVBoxLayout(host)
    column.setContentsMargins(0, 0, 0, 0)
    fact = readonly_fact.ElidedFact(LONG_PATH)
    column.addWidget(fact)
    try:
        host.resize(160, 40)
        host.show()
        app.processEvents()
        assert fact.minimumSizeHint().width() == 0, (
            f"一条路径向列要了 {fact.minimumSizeHint().width()}px 的最小宽")
        shown = fact.text()
        assert shown != LONG_PATH, "没省略（说明它按内容撑开了）"
        assert "…" in shown, shown
        # 省略的是**画法**，不是信息：全文两个出口（悬停 / 读屏与测试）。
        assert fact.full_text() == LONG_PATH
        assert fact.toolTip() == LONG_PATH
        assert fact.accessibleName() == LONG_PATH
        # 中间省略：两头的名字都还在（右省略会把文件名整段吃掉，路径就没法读了）。
        head, _, tail = shown.partition("…")
        assert LONG_PATH.startswith(head) and LONG_PATH.endswith(tail), shown
    finally:
        host.deleteLater()
