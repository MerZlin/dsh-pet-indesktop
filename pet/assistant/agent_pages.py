# -*- coding: utf-8 -*-
"""「AI 与助手」窗口里那两页产品面：技能目录页与 MCP 页。

`docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.1 把「AI 与助手」定成**独立的一扇窗、六页**：
模型与连接、工作区与执行、记忆、技能、MCP、后台目标（第六页 2026-11-30 已撤，见
`goal_page.py` 的模块文档；现在是五页）。本模块交付其中两页，并且**不往
`panel.py` 里塞一行**（那个文件余量 0；它这次一个字节都没动）。

三件事分开放，是因为它们错的方式不同：

* **判据在 `skill_catalog` / `mcp_settings` 两个纯逻辑模块里**（无 Qt、有单测）：扫描三个来源、
  解析 front matter、启停持久、声明形状、状态行。页面拿不到"只有窗口才知道"的事实，
  所以每一条判据都能在没有窗口系统的进程里跑。
* **本模块只做装配**：把 `config` 变成一个 `SkillsPage` / `McpPage`，把它们包成能被任何
  `QTabWidget` 接住的控件，再接上几个按钮。按钮调的都是两个纯逻辑模块**已有**的接口
  （`skill_catalog.set_enabled` / `import_skill`、`McpSettings.add_servers` / `update_server` / `remove` /
  `set_enabled` / `test_connection`），本模块不判"该不该"，只说"结果是什么"。
* **入口在哪**：`AiSettingsWindow(extra_pages=...)`——窗口已经有两页，这两页从同一条缝进来。
  产品入口（2026-11-17 W63 起）：六页住在面板 `PAGE_SETTINGS` 的**页内宿主**里
  （`pet/assistant/settings_host.py` 的左列分类），装配由 `ai_settings_entry.assemble()`
  给；设置页抽屉那一行只发 `ai_pages_requested`，面板把同一页切到「模型与连接」分类。
  `ai_settings_entry.open_window()` 仍在，但**不再有生产入口**（只剩工具与自测），所以
  "接一个入口"照样不需要动本模块。

一条纪律：**页面打开不需要 Harness 在跑**。技能目录是本地文件，MCP 清单是本地记录；只有
「测试连接」会真的去连一次（`pet-harness mcp status --json`），连不上就如实写在那一行上，
不是空白、不是"就绪"。

第二条纪律（2026-11-17，P0 走查）：**每一页都要能用，不只是能看**。技能页四枚动作
（导入文件 / 导入目录 / 打开技能目录 / 重新扫描）＋每行一枚启停；MCP 页一枚「添加服务器」
＋每行启停、测试连接、编辑、删除，超时无效时可恢复默认。点击之后的结果一律写回页面（状态行或那一行本身），
失败不吞。

第三条纪律（2026-11-18，用户口径原话「不要额外弹出什么弹窗处理东西，一切都应该在
「肥鱼助手」这个页面里显示、完成」）：**这一页里没有窗口**。加服务器是同一页里**展开的
表单**（再点一次收起），删服务器是同一页里的**确认条**，两者的 `Esc` 都只取消这一次
页内输入（不关页、不关窗），失败都写在页面上。只有**选文件**还用操作系统的
`QFileDialog`——那是系统窗口，不是我们的弹窗，理由写在
`tests/test_assistant_no_modal_surfaces.py` 的模块文档里。
"""

from __future__ import annotations

from pathlib import Path

from . import harness_session, human_error, mcp_settings, skill_catalog

SKILLS_TAB_TITLE = "技能"
MCP_TAB_TITLE = "MCP"
CAPABILITIES_TITLE = "能力与工具"

#: 传输方式的中文标签。`stdio` / `http` 是声明里的字段值（Rust 侧按它选传输），
#: 而这一行要说的是"这台服务器在哪儿跑"——字段名不上屏，读的人不用先学协议。
TRANSPORT_TEXT = {"stdio": "本机命令", "http": "网址"}


def state_dir(config) -> Path:
    """产品旁注目录（与 `harness_session.assistant_state_dir` 同一个地方）。"""
    return harness_session.assistant_state_dir(config)


def workspace_of(config) -> Path | None:
    """这一轮的工作区：与 Harness 启动时用的是同一个函数，不自己拼第二份。

    `None` 表示"读不出来"——页面只显示随包与用户两个来源，工作区那一份由 Rust 侧按
    真正的工作区自己算（它也是唯一会做路径规范化的那一侧）。
    """
    try:
        return Path(harness_session._default_workspace(config))
    except Exception:  # noqa: BLE001 - 读不出来就是没有工作区，页面照常开
        return None


def user_skills_dir(config) -> Path:
    """「你自己装的」技能目录：导入落在这一层，「打开技能目录」打开的也是它。

    随包那份（`<程序>/assets/skills`）与当前工作区那份都在别处，页面把三个位置都写出来；
    但用户能写进去的只有这一层，所以可操作的那个按钮指向这里，而不是一个只读的程序目录。
    """
    return state_dir(config) / "skills"


def catalog_for(config) -> skill_catalog.SkillCatalog:
    """三个来源 + 启停记录。工作区那一份由页面也显示（模型侧同样会扫它）。"""
    package_root = Path(__file__).resolve().parent.parent.parent
    roots = []
    bundled = package_root / "assets" / "skills"
    roots.append(("bundled", bundled))
    roots.append(("user", user_skills_dir(config)))
    workspace = workspace_of(config)
    if workspace is not None:
        roots.append(("workspace", workspace / ".agents" / "skills"))
    return skill_catalog.SkillCatalog(state_dir(config) / "skills.json", roots)


def settings_for(config) -> mcp_settings.McpSettings:
    return mcp_settings.McpSettings(state_dir(config) / "mcp.json")


def page_for_skills(config):
    return skill_catalog.SkillsPage(catalog_for(config))


def page_for_mcp(config, probe=None):
    return mcp_settings.McpPage(settings_for(config), probe=probe)


def extra_pages(config, *, probe=None, opener=None, compact=False) -> list:
    """`AiSettingsWindow` 的 `extra_pages`：[(页名, 控件)]。

    控件是 `SkillsWidget` / `McpWidget`（两页的 Qt 外壳）。列表只读 `visible_rows()` 并把
    `describe()` 的一行字放进次行；按钮调的是两个纯逻辑模块**已有**的接口——判据一个字都不
    在这里。`opener` 只是"打开系统文件管理器"这条系统边界的注入缝（测试用）。
    """
    return [
        (
            SKILLS_TAB_TITLE,
            SkillsWidget(
                page_for_skills(config),
                user_root=user_skills_dir(config),
                opener=opener, compact=compact,
            ),
        ),
        (MCP_TAB_TITLE, McpWidget(page_for_mcp(config, probe=probe), compact=compact)),
    ]


# ---------------------------------------------------------------------------
# Qt 外壳（无判据）
# ---------------------------------------------------------------------------


def _separator(parent):
    """行与行之间的发丝线：1px `theme.LINE`，左右内缩与组内行同一个数。

    **为什么这条颜色留在 Python 侧**（B7b 审计补的第三处；前两处是 `model_list._LIST_QSS`
    与 `memory_list._LIST_QSS`）：这一条要同时出现在**两个表面**上——①页内宿主
    （`SettingsHost` 挂 `settings_visual.qss`）；②`ai_settings_entry.assemble()` 装配给
    工具／自测用的那条窗口路（它挂的是 `theme.stylesheet`，`settings_visual.qss` 根本不
    在那条链上）。收进 qss 就只管得住①，②那三张列表会静悄悄丢掉行间线——而且不会有判据
    变红，因为规则只是不生效。要两处都在就得写两份（`settings_visual.qss` 一份 + `theme`
    那份 qss 一份），正是"同一份颜色两个出处"。留在这里只有一份，`theme.LINE` 仍是唯一真值。
    """
    from PySide6.QtWidgets import QHBoxLayout, QWidget

    from . import theme
    from .settings_rows import ROW_SEPARATOR_INSET

    holder = QWidget(parent)
    holder.setObjectName("assistant-capability-row-separator-holder")
    holder.setFixedHeight(1)
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(ROW_SEPARATOR_INSET, 0, ROW_SEPARATOR_INSET, 0)
    layout.setSpacing(0)
    line = QWidget(holder)
    line.setObjectName("assistant-capability-row-separator")
    line.setFixedHeight(1)
    line.setStyleSheet(
        "QWidget#assistant-capability-row-separator {"
        f" background: {theme.LINE}; border: none; }}")
    layout.addWidget(line)
    return holder


def _capability_qss(widget):
    """工具管理页的局部样式：只用 `theme` 令牌（按当前配置现取，用户主题覆盖也生效）。

    行与行内动作原本吃平台默认 `QPushButton`/`QWidget` 底色：整行灰底、每行动作四枚方块，
    在 860 宽的列里把名称挤成两行。这里把行底收回透明（卡片白底连成一片）、行内动作做成
    与模型列表同一种紧凑文字动作，页首定位改成同级的文字锚点。
    """
    from . import chrome, theme

    tokens = chrome.theme_tokens(chrome.widget_config(widget))

    def c(name):
        return tokens.get(name) or getattr(theme, name, "#000000")

    return (
        "QScrollArea#assistant-capability-scroll { background: transparent; border: none; }"
        "QScrollArea#assistant-capability-scroll > QWidget { background: transparent; }"
        "QWidget#assistant-capability-list { background: transparent; border: none; }"
        "QWidget#assistant-capability-row { background: transparent; border: none; }"
        "QWidget#assistant-capability-row QWidget { background: transparent; }"
        "QWidget#assistant-capability-row QLabel#assistant-capability-row-name {"
        f" color: {c('INK')}; }}"
        "QWidget#assistant-capability-row QLabel#assistant-capability-row-meta {"
        f" color: {c('INK_3')}; }}"
        "QPushButton[capabilityAction=\"true\"] {"
        " background: transparent; border: 1px solid transparent;"
        f" border-radius: {theme.RADIUS_FIELD}px; color: {c('WATER')};"
        " padding: 0 6px; min-height: 26px; }"
        "QPushButton[capabilityAction=\"true\"]:hover {"
        f" background: {c('SURFACE_HOVER')}; }}"
        "QPushButton[capabilityAction=\"true\"]:pressed {"
        f" background: {c('SURFACE_SELECTED')}; }}"
        "QPushButton[capabilityAction=\"true\"]:focus {"
        f" border: 1px solid {c('WATER')}; padding: 0 5px; }}"
        "QPushButton[capabilityAction=\"true\"]:disabled {"
        f" color: {c('INK_3')}; }}"
        "QPushButton[capabilityAction=\"true\"][capabilityDanger=\"true\"] {"
        f" color: {c('FAIL_TEXT')}; }}"
        "QPushButton[capabilityAnchor=\"true\"] {"
        " background: transparent; border: 1px solid transparent;"
        f" border-radius: {theme.RADIUS_FIELD}px; color: {c('WATER')};"
        " padding: 0 10px; min-height: 26px; font-size: 14px; font-weight: 500; }"
        "QPushButton[capabilityAnchor=\"true\"]:hover {"
        f" background: {c('SURFACE_HOVER')}; }}"
        "QPushButton[capabilityAnchor=\"true\"]:pressed {"
        f" background: {c('SURFACE_SELECTED')}; }}"
        "QPushButton[capabilityAnchor=\"true\"]:focus {"
        f" border: 1px solid {c('WATER')}; padding: 0 9px; }}"
        "QLabel#assistant-capability-status {"
        f" font-size: {theme.AUX_PX}px; color: {c('INK_3')}; }}"
        "QLabel#assistant-capability-status[tone=\"fail\"] {"
        f" color: {c('FAIL_TEXT')}; }}"
        "QLabel#assistant-capability-status[tone=\"ok\"] {"
        f" color: {c('INLINE_SUCCESS')}; }}"
        "QLabel#assistant-capability-status[tone=\"warn\"] {"
        f" color: {c('INLINE_WARNING')}; }}"
    )


def _apply_capability_style(widget):
    widget.setStyleSheet(_capability_qss(widget))


def _row_button(text, parent, *, danger=False):
    """行内动作 / 页内次要动作：透明底、文字动作，焦点有 1px 水色描边。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QPushButton

    from . import theme

    button = QPushButton(str(text), parent)
    button.setProperty("capabilityAction", True)
    if danger:
        button.setProperty("capabilityDanger", True)
    button.setFlat(True)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setMinimumHeight(theme.CONTROL_HEIGHT)
    return button


def _action_gap(parent, width=10):
    """动作组之间的留白（放进 FlowLayout 里会随按钮一起换行）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    gap = QWidget(parent)
    gap.setFixedSize(int(width), 1)
    gap.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    return gap


def _set_status_tone(label, tone):
    label.setProperty("tone", str(tone or ""))
    style = label.style()
    style.unpolish(label)
    style.polish(label)


def _verdict_tone(text):
    """一句测试结果该挂哪种语气：真失败用 fail，部分可用用 warn，通了用 ok。"""
    value = str(text or "")
    if any(word in value for word in ("鉴权失败", "地址不通", "超时", "没连上",
                                      "没有拿到", "没有完成")):
        return "fail"
    if "不可用" in value:
        return "warn"
    return "ok"


class _ListRow:
    """技能 / 外部工具的一行：主行名称 + 次行（来源·版本·状态·说明）+ 右侧动作。

    刻意是**组合**而不是 `QWidget` 子类：与 `AddServerForm` 同一条理由——本模块顶层 import
    时不许碰 Qt，控件只能在 `__init__` 里建。
    """

    def __init__(self, title, meta, actions, parent=None, *, compact=False):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

        from . import theme
        from .readonly_fact import WrappingFact

        self.widget = QWidget(parent)
        self.widget.setObjectName("assistant-capability-row")
        line = QHBoxLayout(self.widget)
        line.setContentsMargins(0, theme.SETTINGS_ROW_PAD_Y, 0, theme.SETTINGS_ROW_PAD_Y)
        line.setSpacing(theme.SETTINGS_GROUP_GAP // 2)

        copy = QWidget(self.widget)
        copy_layout = QVBoxLayout(copy)
        copy_layout.setContentsMargins(0, 0, 0, 0)
        copy_layout.setSpacing(4)
        self.title_label = WrappingFact(str(title), copy)
        self.title_label.setObjectName("assistant-capability-row-name")
        self.title_label.setWordWrap(True)
        self.title_label.setFont(theme.sans_font(theme.RAIL_TITLE_PX, QFont.Weight.Medium))
        copy_layout.addWidget(self.title_label)
        self.meta_label = WrappingFact("" if compact else str(meta), copy)
        self.meta_label.setObjectName("assistant-capability-row-meta")
        self.meta_label.setWordWrap(True)
        self.meta_label.setFont(theme.sans_font(theme.AUX_PX))
        # compact 版只留名称与动作：其余事实进悬停提示（一个不丢，也不占那一行）
        self.meta_label.setVisible(bool(self.meta_label.text()))
        copy_layout.addWidget(self.meta_label)
        if compact and meta:
            self.widget.setToolTip(str(meta))
        line.addWidget(copy, 1)

        self.buttons = list(actions)
        for button in self.buttons:
            button.setParent(self.widget)
            line.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.widget.setAccessibleName(str(title))


#: 技能 / MCP 列表的最高像素。它在 1440×900 的窗口里必须明显小于设置页视口（755px），
#: 否则一张卡就把视口塞满；19 个内置技能 × 约 46px 一行 ≈ 874px，正是它越界的来源。
LIST_MAX_HEIGHT = 360


def _scroll_parent(widget):
    from PySide6.QtWidgets import QScrollArea

    parent = widget.parentWidget()
    while parent is not None and not isinstance(parent, QScrollArea):
        parent = parent.parentWidget()
    return parent


def _reveal_focus(target):
    from . import theme

    if not target.hasFocus():
        return
    area = _scroll_parent(target)
    while area is not None:
        # ensureWidgetVisible 对文本框只保证光标可见，键盘走表单时要看见整格。
        point = target.mapTo(area.widget(), target.rect().center())
        area.ensureVisible(point.x(), point.y(), 0, target.height() // 2 + theme.SETTINGS_ROW_PAD_Y)
        area = _scroll_parent(area)


def _focus(target):
    from PySide6.QtCore import Qt, QTimer

    target.setFocus(Qt.FocusReason.TabFocusReason)
    QTimer.singleShot(0, target, lambda: _reveal_focus(target))


class _RowList:
    """技能 / MCP 两页共用的列表：**一行一个 widget**，没有表头、没有网格线。

    为什么不再是 `QTableWidget`：这两页真正要读的只有"这是谁"和"它现在什么状态"，表格把
    它们摊成四五个竖线切开的格子，还要靠 `ResizeToContents` 让动作列别被挤扁。规格
    §2.7 第 39 条对记忆页的同一判断在这里同样成立，B6 把两页一起换成与 `model_list` /
    `memory_list` 同一套行结构（名称 + 次行 + 右侧动作）。
    """

    def __init__(self, parent=None, *, compact=False):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

        self.compact = compact
        self.widget = QWidget(parent)
        self.widget.setObjectName("assistant-capability-list")
        self._layout = QVBoxLayout(self.widget)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.rows = []
        # **列表有自己的高度上界。** 一行一个 widget 意味着行数直接等于高度：内置技能
        # 从个位数涨到 19 个之后，这一列把整张卡撑到 927px，而 1440×900 窗口里设置页的
        # 视口只有 755px —— 一张卡塞满视口，页内滚动就失去了意义（规格 §2.8 的要害是
        # 「卡片随内容长，页面负责滚」）。所以列表在自己的滚动区里滚，卡片继续随内容长：
        # 内容少时这个区域的 sizeHint 就是内容高度，一点空白都不多。
        class BoundedList(QScrollArea):
            def sizeHint(self):  # noqa: N802
                hint = super().sizeHint()
                if self.widget() is not None:
                    content = self.widget()
                    height = content.heightForWidth(self.viewport().width())
                    hint.setHeight(min(self.maximumHeight(), max(height, content.sizeHint().height())))
                return hint

            def wheelEvent(self, event):  # noqa: N802
                delta = event.angleDelta().y() or event.pixelDelta().y()
                bar = self.verticalScrollBar()
                if ((delta > 0 and bar.value() == bar.minimum()) or
                        (delta < 0 and bar.value() == bar.maximum())):
                    outer = _scroll_parent(self)
                    if outer is not None:
                        outer.wheelEvent(event)
                        return
                super().wheelEvent(event)

        self.scroll = BoundedList(parent)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setObjectName("assistant-capability-scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setMaximumHeight(LIST_MAX_HEIGHT)
        self.scroll.setWidget(self.widget)
        self.scroll.verticalScrollBar().rangeChanged.connect(self._range_changed)

    def _range_changed(self):
        self.scroll.updateGeometry()
        target = self.widget.focusWidget()
        if target is not None:
            _reveal_focus(target)

    def clear(self):
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self.rows = []

    def add_row(self, title, meta, actions):
        if self.rows:
            self._layout.addWidget(_separator(self.widget))
        row = _ListRow(title, meta, actions, self.widget, compact=self.compact)
        self._layout.addWidget(row.widget)
        row.widget.show()
        self.rows.append(row)
        return row

    def texts(self):
        """当前画在屏上的名称（顺序 = 用户看到的顺序）。"""
        return [row.title_label.text() for row in self.rows]


class CapabilitiesWidget:
    """「能力与工具」那两页的容器（技能 + 外部工具）。

    B6 起只剩两张卡：`ToolTimingSettings`（只剩「外部工具超时」那一行）已经迁到「高级 ›
    执行引擎」（规格 §2.8 第 45 条与 B3），这里再画一遍就是同一份设置的第二个入口。

    它自己住在一层 `settings_rows.settings_scroll` 里（与另外四页同一个容器）。为什么：
    这一页是「高级」的二级页，页头那条横向轴要量**当前页的视口宽**，而另外四页各有一层
    滚动区（视口 712 = 内容列 720 减掉那条常驻槽位）。它原来直接挂在页签里、视口跟着页签
    走（720），于是切进这一页时页头横跳 8px。`widget` 仍是页签里那一块，`page_view` 是
    它视口里真正的正文（页头按后者量，`SettingsHost._axis_page`）。
    """

    def __init__(self, config, pages):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QWidget

        from . import theme
        from .settings_rows import settings_scroll
        from .settings_visual import card, column

        self.pages = pages
        self.widget = settings_scroll(name="ai-settings-page-capabilities")
        page_view = QWidget(self.widget)
        self.widget.setWidget(page_view)
        self.page_view = page_view
        # 局部样式按当前配置取令牌（`chrome.widget_config` 认控件上的 `config`）。
        page_view.config = config
        _apply_capability_style(page_view)
        # 页边距与另外四页同一档（`SettingsPage` 那 24）：这一页的"组面"就是两张卡，它们
        # 必须落在页头那条轴上，否则同一屏里页头缩进 24、卡片顶到边上。
        pad = theme.SETTINGS_PAGE_PAD
        layout = column(page_view, margins=(pad, pad, pad, pad))
        from PySide6.QtWidgets import QHBoxLayout, QPushButton

        skills, tools = (page for _, page in pages)

        def sync_order():
            back = page_view.window().findChild(QPushButton, "assistant-settings-subpage-back")
            chain = [back] if back is not None else []
            chain.extend([links.itemAt(0).widget(), links.itemAt(1).widget(),
                          skills.import_file_button, skills.import_dir_button,
                          skills.open_dir_button, skills.rescan_button])
            for row in skills.list_rows.rows:
                chain.extend(row.buttons)
            chain.append(tools.add_button)
            form = tools.add_form
            chain.extend([form.mode, form.json_text, form.server_id_edit, form.label_edit,
                          form.command_edit, form.url_edit, form.save_button, form.cancel_button,
                          tools.confirm_strip.cancel_button,
                          tools.confirm_strip.confirm_button])
            for row in tools.list_rows.rows:
                chain.extend(row.buttons)
            for first, second in zip(chain, chain[1:]):
                if first is not None and second is not None:
                    QWidget.setTabOrder(first, second)

        skills.rows_changed = sync_order
        tools.rows_changed = sync_order

        class SectionLink(QPushButton):
            def showEvent(self, event):  # noqa: N802
                super().showEvent(event)
                sync_order()

        links = QHBoxLayout()
        links.setSpacing(4)
        layout.addLayout(links)
        for title, page in pages:
            is_mcp = title == MCP_TAB_TITLE
            name = "外部工具（MCP）" if is_mcp else title
            target = page.add_button if is_mcp else page.import_file_button
            button = SectionLink(name, page_view)
            button.setObjectName(
                "assistant-capability-anchor-mcp" if is_mcp
                else "assistant-capability-anchor-skills")
            button.setProperty("capabilityAnchor", True)
            button.setFlat(True)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAccessibleDescription(f"定位到{name}，聚焦{target.text()}")
            button.clicked.connect(lambda checked=False, action=target: self._jump(action))
            links.addWidget(button)
        links.addStretch(1)
        for title, page in pages:
            _, content = card(layout, "外部工具" if title == MCP_TAB_TITLE else title)
            page.widget.layout().setContentsMargins(0, 0, 0, 0)
            content.addWidget(page.widget)
        layout.addStretch(1)
        sync_order()

    def _jump(self, target):
        from PySide6.QtCore import QPoint

        _focus(target)
        self.widget.verticalScrollBar().setValue(
            target.mapTo(self.page_view, QPoint()).y() - self.widget.viewport().height() // 4)


def open_directory(path) -> bool:
    """打开系统文件管理器到某个目录。用户显式动作；接不住就返回 False，不假装成功。"""
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices

    target = Path(path)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.resolve()))))


def delete_confirm_text(server_id: str, label: str) -> str:
    """删一台 MCP 服务器之前要说的那句话（唯一出处，测试按它断言）。

    2026-11-18：这句正文以前喂给 `QMessageBox.question`，现在喂给页内的确认条
    （`inline_surface.InlineConfirmStrip`）——文案一个字都没改，因为它承担的仍然是
    "点名目标 + 说清不可撤销"这两件解释义务；改的只是它出现在哪里。
    """
    return (
        f"删除「{label}」（{server_id}）之后，这份声明就没了："
        "它的工具、授权与启停记录一起消失。\n这一步不可撤销，确定删除吗？"
    )


def _user_root_of(page) -> Path | None:
    """从目录自身找回「你自己装的」那一层（页面没显式拿到它时的兜底）。"""
    try:
        roots = page.catalog.roots()
    except Exception:  # noqa: BLE001 - 页面形状不对就是没有，不拦着页面开
        return None
    for kind, path in roots:
        if kind == "user":
            return Path(path)
    return None


class SkillsWidget:
    """技能页：名称 / 来源 / 版本 / 状态 / 说明 ＋ 每行一枚启停，顶上一排四个动作。

    启停必须**立即生效**，而且必须是**唯一的一份**：按钮点下去调的是
    `skill_catalog.SkillCatalog.set_enabled`，写的是 `skills.json`；这份文件同时就是交给
    Harness 的 `declaration()["stateFile"]`——Rust 侧 `skill.list` / `skill.read` 读它，
    `skill.update` 也写它。所以"页面关掉的技能，模型下一轮也不能用"与"模型关掉的技能，
    页面下一次扫描显示已关闭"是同一件事，不是两份状态各自为政（W45-SKILLS-LANE；
    `FEIYU-T0-AGENT-DESIGN.md` §15.6 #11 要求技能启停只有一处真源）。
    """

    def __init__(self, page, parent=None, *, user_root=None, opener=None, compact=False):
        from PySide6.QtWidgets import (
            QPushButton,
            QVBoxLayout,
            QWidget,
        )

        from ..speech_bubble import FlowLayout
        from .readonly_fact import ElidedFact, WrappingFact

        self.page = page
        self.compact = compact
        self.rows_changed = None
        self.user_root = Path(user_root) if user_root is not None else _user_root_of(page)
        self.opener = opener or open_directory
        self.row_actions: list[dict] = []
        #: 此刻开着的系统选择器（同一时刻只许一张；`None` = 没开）。
        self._picker = None
        self._picker_trigger = None
        self.widget = QWidget(parent)
        _apply_capability_style(self.widget)
        layout = QVBoxLayout(self.widget)

        # 四颗按钮放不下就换行（W69）：横向 QHBoxLayout 的最小宽 = 四颗按钮之和（实测
        # 452px），在最小窗（860）的 394px 正文列里就是一条横向滚动条。`FlowLayout` 的最小
        # 宽只有最宽的那一颗，换行由宽度自己决定——复用的是气泡按钮行那一份实现。
        actions = FlowLayout()
        self.import_file_button = QPushButton("导入技能文件…")
        self.import_file_button.setToolTip(
            "挑一个 SKILL.md（或任意 .md），复制进你自己装的技能目录"
        )
        self.import_dir_button = QPushButton("导入技能目录…")
        self.import_dir_button.setToolTip(
            "挑一个含 SKILL.md 的目录，把里面那一份复制进来"
        )
        self.open_dir_button = _row_button("打开技能目录", self.widget)
        self.open_dir_button.setToolTip("在系统文件管理器里打开你自己装的技能目录")
        self.rescan_button = _row_button("重新扫描", self.widget)
        self.rescan_button.setToolTip("把三个来源重新读一遍（重启执行引擎之前它读到的就是这份）")
        # 动作按「导入 / 打开目录 / 重扫」分成三组：组间留一个会随流式布局换行的空隙。
        actions.addWidget(self.import_file_button)
        actions.addWidget(self.import_dir_button)
        actions.addWidget(_action_gap(self.widget))
        actions.addWidget(self.open_dir_button)
        actions.addWidget(_action_gap(self.widget))
        actions.addWidget(self.rescan_button)
        layout.addLayout(actions)

        self.import_file_button.clicked.connect(
            lambda: self.import_from_picker(pick_directory=False)
        )
        self.import_dir_button.clicked.connect(
            lambda: self.import_from_picker(pick_directory=True)
        )
        self.open_dir_button.clicked.connect(self.open_directory)
        self.rescan_button.clicked.connect(self.rescan)

        # 三个来源的**路径**单独一行一条（W69）：路径属于"省略 + tooltip 给全文"那一类，
        # 不塞进下面那句成句的事实里——它们原来在同一条 QLabel 里，一条 110 字符的 Windows
        # 路径就把整列最小宽顶到 694px，页内右列于是只能横着拖。
        self.root_facts: list[ElidedFact] = []
        roots_holder = QWidget(self.widget)
        roots_holder.setObjectName("ai-settings-skills-roots")
        roots_layout = QVBoxLayout(roots_holder)
        roots_layout.setContentsMargins(0, 0, 0, 0)
        roots_layout.setSpacing(2)
        for kind, path in self.page.catalog.roots():
            text = f"{kind}  {path}" if "harness" not in str(path).casefold() else f"{kind}  技能目录"
            fact = ElidedFact(text)
            fact.setObjectName("ai-settings-skills-root")
            self.root_facts.append(fact)
            roots_layout.addWidget(fact)
        roots_holder.setVisible(bool(self.root_facts) and not compact)
        self.roots_holder = roots_holder
        layout.addWidget(roots_holder)

        self.summary = WrappingFact()
        self.summary.setObjectName("ai-settings-skills-summary")
        layout.addWidget(self.summary)
        # 状态行放在列表**前面**：导入冲突 / 失败这类回执要落在动作旁边，不能让长列表把它
        # 顶到屏外（940×680 实测原来整句在可见区以下）。
        self.status_label = WrappingFact()
        self.status_label.setObjectName("assistant-capability-status")
        layout.addWidget(self.status_label)
        if compact:
            from .inline_surface import InlineConfirmStrip

            self._remove_strip = InlineConfirmStrip(self.widget, confirm_text="移到回收站")
            self._remove_strip.confirmed.connect(self._confirm_remove)
            self._remove_strip.cancelled.connect(self._cancel_remove)
            self._remove_row = None
            layout.addWidget(self._remove_strip)
        self.list_rows = _RowList(self.widget, compact=compact)
        layout.addWidget(self.list_rows.scroll, 1)
        self.refresh()

    # -- 动作 -------------------------------------------------------------

    def _say(self, text: str, tone: str = "") -> None:
        self.status_label.setText(text)
        self.status_label.setVisible(bool(str(text)))
        _set_status_tone(self.status_label, tone)

    def _skills_root(self) -> Path | None:
        return self.user_root or _user_root_of(self.page)

    def _prepare_remove(self, row):
        self._remove_row = row
        self._remove_strip.ask(f"把「{row.name}」移到系统回收站？")

    def _cancel_remove(self):
        self._remove_row = None
        self._remove_strip.dismiss()

    def _confirm_remove(self):
        from PySide6.QtCore import QFile

        row = self._remove_row
        self._cancel_remove()
        root = self._skills_root()
        if root is None or row is None:
            return
        try:
            target = skill_catalog.user_skill_trash_target(root, row)
        except (OSError, ValueError) as exc:
            self._say(human_error.text(exc, hint="再点一次删除"), tone="fail")
            return
        index = next((i for i, item in enumerate(self.row_actions)
                      if item["row"] is row), None)
        file = QFile(str(target))
        if not file.moveToTrash():
            self._say(f"没能移到系统回收站：{file.errorString()}", tone="fail")
            return
        self.refresh()
        target_button = None
        if index is not None and self.row_actions:
            target_button = self.row_actions[
                min(index, len(self.row_actions) - 1)].get("toggle")
        _focus(target_button or self.import_file_button)
        self._say(f"已将「{row.name}」移到系统回收站", tone="ok")

    def rescan(self) -> None:
        """重新读一遍三个来源（`SkillCatalog.rows()` 每次读都是重扫，没有缓存要清）。"""
        self.refresh()

    def open_directory(self) -> bool:
        root = self._skills_root()
        if root is None:
            self._say("没有可打开的技能目录")
            return False
        opened = bool(self.opener(root))
        if not opened:
            self._say(f"没能打开 {root}：文件管理器没有接住这个路径", tone="fail")
        return opened

    def import_skill(self, source) -> str | None:
        """把一份本地技能复制进「你自己装的」目录；`None` 表示导入成功。"""
        root = self._skills_root()
        if root is None:
            reason = "找不到「你自己装的」那个技能目录"
            self._say(reason, tone="fail")
            return reason
        path, reason = skill_catalog.import_skill(source, root)
        if path is None:
            self._say(f"没导入：{reason}", tone="fail")
            return reason
        self.refresh()
        self._say(f"已导入：{path}", tone="ok")
        return None

    def picker_for(self, *, pick_directory: bool):
        """建一个**系统的**选文件/选目录窗口（唯一一处 `QFileDialog`）。

        为什么它不算我们要消灭的那种弹窗：用户要的是"从别处挑一份文件进来"，这件事只有
        操作系统的选择器能做——它不属于「肥鱼助手」这一页的内容，也不是我们替用户决定
        什么。所以这一枚按钮**保留**系统窗口，理由写在
        `tests/test_assistant_no_modal_surfaces.py`。

        为什么不阻碍页面：这里给的是**实例**，配 `open()`（`QDialog.open()`：显示完立刻
        返回，选完由 `fileSelected` 信号把人叫回来），不是静态的 `getOpenFileName` /
        `getExistingDirectory`——那两个会**再进一层事件循环**，于是"点完之后那半截代码"
        要等用户选完才继续，重入就是这类卡顿的老来源。
        """
        from PySide6.QtWidgets import QFileDialog

        start = str(self._skills_root() or "")
        if pick_directory:
            dialog = QFileDialog(self.widget, "选择含 SKILL.md 的技能目录", start)
            dialog.setFileMode(QFileDialog.FileMode.Directory)
            dialog.setOption(QFileDialog.Option.ShowDirsOnly, True)
        else:
            dialog = QFileDialog(
                self.widget,
                "选择技能文件（SKILL.md）",
                start,
                "技能文件 (SKILL.md *.md);;所有文件 (*)",
            )
            dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        return dialog

    def import_from_picker(self, *, pick_directory: bool) -> None:
        """按钮的入口：打开系统选择器，**立刻返回**；选完才导入（`_on_picked`）。"""
        if self._picker is not None:
            # 已经有一张在选择器上：抬起来，不叠第二张（同一时刻只有一个在等用户）。
            self._picker.raise_()
            self._picker.activateWindow()
            return
        dialog = self.picker_for(pick_directory=pick_directory)
        self._picker = dialog
        self._picker_trigger = self.import_dir_button if pick_directory else self.import_file_button
        dialog.fileSelected.connect(self._on_picked)
        dialog.rejected.connect(self._on_picker_rejected)
        dialog.open()

    def _release_picker(self) -> None:
        self._picker = None

    def _focus_picker_trigger(self) -> None:
        trigger = self._picker_trigger
        self._picker_trigger = None
        if trigger is not None and trigger.isVisible() and trigger.isEnabled():
            _focus(trigger)

    def _on_picker_rejected(self) -> None:
        self._release_picker()
        self._focus_picker_trigger()

    def _on_picked(self, selected: str) -> None:
        self._release_picker()
        if selected:
            self.import_skill(Path(selected))
        # 系统选择器关掉之后焦点可能落在窗口上：无论导入成功还是冲突，都把焦点还给触发
        # 那枚按钮（冲突原因已经写在同一屏的动作下方，可以直接再试）。
        self._focus_picker_trigger()

    def toggle(self, row) -> str | None:
        """点一枚启停：调 `skill_catalog` 的接口，失败如实写回页面。"""
        wanted = not row.enabled
        reason = self.page.set_enabled(row.name, wanted)
        if reason:
            self._say(f"没改成：{reason}", tone="fail")
            return reason
        self.refresh()
        self._say(f"{row.name} 现在{'启用' if wanted else '停用'}（下一次扫描与模型侧都按这个）",
                  tone="ok")
        return None

    # -- 列表 -------------------------------------------------------------

    def refresh(self) -> None:
        restore = None
        for item in self.row_actions:
            for key, button in item.items():
                if key != "row" and button.hasFocus():
                    restore = (str(item["row"].name), key)
                    break
            if restore:
                break
        rows = self.page.visible_rows()
        self.list_rows.clear()
        self.row_actions = []
        target = None
        for row in rows:
            meta = " · ".join(str(value) for value in (
                row.source_kind,
                row.version or "—",
                skill_catalog._status_text(row.status),
                self.page.describe(row),
            ))
            toggle = _row_button("状态未知" if row.status == "state_unknown"
                                 else "停用" if row.enabled else "启用", self.list_rows.widget)
            if row.status == "state_unknown":
                toggle.setEnabled(False)
                toggle.setToolTip("读不到启停记录，无法更改")
            if row.status == "unreadable":
                # 读不出来的那一行，"打开它"没有意义：原因已经写在说明里，按钮置灰。
                toggle.setEnabled(False)
                toggle.setToolTip(row.reason or "这一份读不出来，启停没有意义")
            toggle.clicked.connect(lambda _checked=False, item=row: self.toggle(item))
            actions = {"row": row, "toggle": toggle}
            if self.compact and row.source_kind == "user":
                remove = _row_button("删除", self.list_rows.widget, danger=True)
                remove.clicked.connect(lambda _checked=False, item=row: self._prepare_remove(item))
                actions["delete"] = remove
            self.list_rows.add_row(
                row.name, meta,
                [button for key, button in actions.items() if key != "row"])
            self.row_actions.append(actions)
            if restore and restore[0] == str(row.name) and restore[1] in actions:
                target = actions[restore[1]]
        summary = self._summary_text(rows)
        # 这一句里可能要引用路径（"看过的位置是…"）：折行时它是硬折的，所以全文再进
        # tooltip 一次——悬停能完整读一遍，不必靠拖窗口去凑那一行的宽度。
        self.summary.setText(summary)
        self.summary.setToolTip(summary)
        self.summary.setVisible(bool(summary))
        if self.rows_changed is not None:
            self.rows_changed()
        if target is not None:
            _focus(target)
        elif restore is not None and self.import_file_button.isVisible():
            _focus(self.import_file_button)

    def _summary_text(self, rows) -> str:
        lines: list[str] = []
        problems = self.page.catalog.problems()
        if problems:
            lines.append("；".join(
                problem.partition("：看过的位置是")[0] for problem in problems))
        if self.compact:
            if not rows:
                lines.append("没有已安装的技能")
            return "\n".join(lines)
        if self.root_facts:
            lines.append("技能从本机这几个地方扫描（每条路径悬停可看全文）：")
        else:
            lines.append("技能从本机三个地方扫描：随包、你自己装的、当前工作区。")
        lines.append(
            "「导入」把选中的一份复制进你自己装的目录（原文件留在原处）；"
            "技能开头那段说明只描述它自己——名字、说明、版本；"
            "用不用它、给不给它授权都由你定。"
        )
        return "\n".join(lines)


class McpWidget:
    """MCP 页：服务器 / 传输 / 状态 / 版本 / 说明 ＋ 行内启停、测试、编辑、删除和超时恢复，顶上「添加服务器」。

    **加一台服务器与删一台服务器都不再开窗口**（用户口径：一切都在「肥鱼助手」这一页里
    完成）：顶上那枚按钮把页内的表单**展开**在同一页里（再点一次收起），删除的第一步是
    页内的确认条。同一时刻只开一张面——打开表单会收起确认条，反之亦然（`_only_one`）。

    **连接测试不在 GUI 线程上跑**（2026-12-05，审计榜第 1 条：慢服务器把整窗按住 3.08 /
    4.09 秒，期间 20ms 定时器 0 次触发）。`toggle` / `test_connection` 起的是
    `offthread.OffThreadCall` 上的一次探测，界面当场写「正在测试…」并把那一行的按钮换成
    「取消」；结果经排队信号回到 GUI 线程才落行。一次操作只连**一遍**：worker 结果带着
    发起时的声明键与代次回来，`McpPage.observe()` 只给此刻仍是同一份声明的结果记账，
    `refresh()` 只重放（见 `McpPage.rows_without_probing`）。落定之后状态行必须
    换掉那句「正在测试…」——按了哪一行就点名哪一行，进页 / 启停 / 增删触发的整体探测则
    写上这一次各台的结局（2026-12-14：整体探测原来一个字都不改，屏幕上一直挂着"还在测"）。
    """

    #: 探测在路上时，状态行与那一行次行上说的一句话。
    PROBING_TEXT = "正在测试…（可以取消）"
    #: 用户按了「取消」：这句话说的是"界面不再等这一次结果"，不是"连接没发生"。
    CANCELLED_TEXT = "已取消测试：这一次的结果不再等它，服务器那边会自己收场"
    TEST_BUTTON = "测试连接"
    CANCEL_BUTTON = "取消"
    CANCEL_TIP = "不再等这一次连接测试（界面立刻可用，结果回来也不再改这一行）"

    def __init__(self, page, parent=None, *, compact=False):
        from PySide6.QtWidgets import (
            QHBoxLayout,
            QPushButton,
            QVBoxLayout,
            QWidget,
        )

        from . import offthread
        from .inline_surface import InlineConfirmStrip
        from .readonly_fact import WrappingFact

        self.page = page
        self.compact = compact
        self.rows_changed = None
        self.row_actions: list[dict] = []
        self.test_texts: dict[str, str] = {}
        self.pending_delete: str | None = None
        #: 这一次探测是"哪一行按的"（空 = 进页/启停触发的整体探测）：回来时状态行点名。
        self._probe_target = ""
        #: 这一次探测发起时捕获的请求（声明键 + 代次）：结算时据此记账，旧结果不覆盖新声明。
        self._probe_request: dict | None = None
        self.widget = QWidget(parent)
        _apply_capability_style(self.widget)
        self._probe_call = offthread.OffThreadCall(self.widget)
        self._probe_call.settled.connect(self._on_probe_settled)
        layout = QVBoxLayout(self.widget)

        actions = QHBoxLayout()
        self.add_button = QPushButton("添加服务器…")
        self.add_button.setToolTip(
            "在这一页里展开表单：粘贴一份配置，或者填启动命令 / 地址")
        actions.addWidget(self.add_button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.add_button.clicked.connect(self.toggle_add_form)

        # 页内两张面：加服务器的表单与删除确认条。默认都收着，同一时刻只开一张。
        self.add_form = AddServerForm(self.widget, sink=self.add_servers, update=self._update)
        self.add_form.form.cancelled.connect(self._on_add_form_cancelled)
        layout.addWidget(self.add_form.form)
        self.confirm_strip = InlineConfirmStrip(self.widget, confirm_text="确认删除")
        self.confirm_strip.confirmed.connect(self.confirm_delete)
        self.confirm_strip.cancelled.connect(self._on_delete_cancelled)
        layout.addWidget(self.confirm_strip)

        # 成句的事实（含失败原因，里面会引用路径）：换行读全，单个超长 token 不许顶宽。
        self.summary = WrappingFact()
        layout.addWidget(self.summary)
        # 状态行放在列表前面：测试失败 / 取消 / 回执在长列表之上也看得见。
        self.status_label = WrappingFact()
        self.status_label.setObjectName("assistant-capability-status")
        layout.addWidget(self.status_label)
        self.list_rows = _RowList(self.widget)
        layout.addWidget(self.list_rows.scroll, 1)
        self.refresh()
        # 进页先连一次（异步）：界面立刻可读，状态随结果补上。
        self.start_probe()

    # -- 动作 -------------------------------------------------------------

    def _say(self, text: str, tone: str = "") -> None:
        self.status_label.setText(text)
        self.status_label.setVisible(bool(str(text)))
        _set_status_tone(self.status_label, tone)

    def _only_one(self, keep: str) -> None:
        """页内**同一时刻只开一张面**（两张同时开着，用户不知道该回到哪一步）。"""
        if keep != "form" and self.add_form.form.is_open():
            self.add_form.form.dismiss()
        if keep != "strip" and self.confirm_strip.is_open():
            self.confirm_strip.dismiss()
            self.pending_delete = None

    def add_servers(self, records) -> str | None:
        reason = self.page.settings.add_servers(records)
        if reason:
            return reason
        self.refresh()
        self._say(f"已添加 {len(records)} 台（默认关着，打开「启用」它才会被连）", tone="ok")
        self._focus_row(str(records[0]["serverId"]).strip())
        return None

    def _focus_row(self, server_id, action="edit"):
        for item in self.row_actions:
            if item["row"]["serverId"] == server_id:
                _focus(item.get(action, item["edit"]))
                return
        _focus(self.add_button)

    def edit_server(self, server_id):
        record = self.page.settings.server(server_id)
        if record is None:
            self._say("找不到这台服务器，请刷新后重试。", tone="fail")
            return
        self._only_one("form")
        self.add_form.open_edit(record)

    def _update(self, original, **changes):
        reason = self.page.settings.update_server(original, **changes)
        if reason:
            self._say(reason, tone="fail")
            return reason
        sid = original["serverId"]
        self.test_texts.pop(sid, None)
        if original.get("enabled"):
            self.cancel_probe()
            self.page.forget_observation()
        self.refresh()
        self._say(f"已更新 {sid}", tone="ok")
        self._focus_row(sid)
        return None

    def _reset_timeout(self, server_id):
        record = self.page.settings.server(server_id)
        if record:
            self._update(record, reset=True)

    def toggle_add_form(self) -> None:
        """顶上那枚按钮：展开/收起页内表单（再点一次 = 收起，等于取消这次输入）。"""
        if self.add_form.form.is_open():
            self.add_form.form.cancel()
            return
        self.open_add_form()

    def _on_add_form_cancelled(self) -> None:
        original = self.add_form.original
        if original:
            self._say("已取消编辑")
            self._focus_row(original["serverId"])
        else:
            self._say("没有添加任何服务器")
            _focus(self.add_button)

    def open_add_form(self) -> None:
        """把表单展开在页内（`toggle_add_form` 的同一条路；按钮之外没有第二种开法）。"""
        self._only_one("form")
        self.add_form.open_add()

    def toggle(self, row) -> str | None:
        wanted = not bool(row["enabled"])
        reason = self.page.toggle(row["serverId"], wanted)
        if reason:
            self._say(f"没改成：{reason}", tone="fail")
            return reason
        self.refresh()
        self._say(f"{row['serverId']} 现在{'启用' if wanted else '停用'}", tone="ok")
        # 启停改了声明，当前状态就作废了：重新连一次（异步，界面不等它）。
        self.start_probe(prefix=f"{row['serverId']} 现在{'启用' if wanted else '停用'}")
        return None

    # -- 连接测试（工作线程；界面只收结果）--------------------------------
    def start_probe(self, server_id: str = "", *, prefix: str = "") -> bool:
        """连一次（在 worker 上）。界面当场变成「正在测试…」，一个字节都不等它。

        返回是否真的起了一次连接：没有启用中的服务器时不连（也没有可连的东西）。
        `prefix` 是状态行上先说的那半句（"srv 现在启用"这种），后面接当前状态。
        """
        request = self.page.begin_probe()
        if request is None:
            self._probe_request = None
            self.page.forget_observation()
            self.refresh()
            if server_id:
                self._say(f"{server_id}：这台现在没有启用，没有可连的东西", tone="warn")
            return False
        self._probe_request = request
        self._probe_target = server_id
        line = f"{server_id}：{self.PROBING_TEXT}" if server_id else self.PROBING_TEXT
        self._say(f"{prefix} · {line}" if prefix else line)
        self._probe_call.start(lambda: self.page.run_probe(request))
        self.refresh()
        return True

    def cancel_probe(self) -> None:
        """不再等这一次的结果（界面立刻自由；结果回来也不再改这一页）。"""
        if not self._probe_call.cancel():
            return
        self._probe_request = None
        self._probe_target = ""
        self.page.invalidate_probe()
        self._say(self.CANCELLED_TEXT, tone="warn")
        self.refresh()

    def wait_for_probe(self, timeout_ms: int = 15_000) -> bool:
        """等到这一次探测真的落定（GUI 线程泵事件；测试与探针脚本用）。

        生产路径不需要它：结果是排队信号送回来的，事件循环自己会把它们送进 GUI。
        """
        from PySide6.QtCore import QEventLoop, QTimer

        if not self._probe_call.is_running():
            return True
        loop = QEventLoop()
        timer = QTimer(self.widget)
        timer.setSingleShot(True)
        timer.setInterval(int(timeout_ms))
        timer.timeout.connect(loop.quit)
        self._probe_call.settled.connect(loop.quit)
        try:
            timer.start()
            loop.exec()
        finally:
            timer.stop()
            self._probe_call.settled.disconnect(loop.quit)
        return not self._probe_call.is_running()

    def test_connection(self, server_id: str) -> dict:
        """连一次：首句就说清结果，并写回这一行（不是"失败"两个字）。

        启用的那一台走**工作线程**（真实握手可能几秒）：立刻返回 `pending`，结果回来时由
        `_on_probe_settled` 落行。停用 / 不存在的那一台不发探针，答案当场给——与
        `McpPage.test_connection` 同一句话（那里只有"不发连接"这两条早退路径会被用到）。
        """
        record = self.page.settings.server(server_id)
        if record is None or not record.get("enabled"):
            result = self.page.test_connection(server_id)
            text = str(result.get("text") or result.get("reason") or "")
            if record is not None:
                self.test_texts[server_id] = text
            self.refresh()
            self._say(f"{server_id}：{text}",
                      tone="ok" if result.get("ok") else "warn")
            return result
        self.start_probe(server_id)
        return {
            "ok": False,
            "pending": True,
            "reason": self.PROBING_TEXT,
            "verdict": "",
            "text": self.PROBING_TEXT,
        }

    def _on_probe_settled(self, result, error, _token) -> None:
        """一次探测落定（GUI 线程）：先记住结果，再按它重画这一页。

        `target` 为空的是进页 / 启停 / 增删触发的**整体探测**：它同样有结局，状态行不能
        一直挂着「正在测试…」——那正是"结果已经回来了，界面还在说在测"的那一屏。
        """
        target, self._probe_target = self._probe_target, ""
        request, self._probe_request = self._probe_request or {}, None
        #: worker 的结果携带着发起时的声明键与代次；对不上就不采用这一次的结局。
        declaration_key = str(request.get("declarationKey") or "")
        generation = int(request.get("generation") or 0)
        if isinstance(result, dict) and "payload" in result:
            declaration_key = str(result.get("declarationKey") or declaration_key)
            generation = int(result.get("generation") or generation)
            payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
        else:
            payload = result if isinstance(result, dict) else {}
        #: 这一次探测点了名的那些台。不拿 `test_texts` 直接拼：它还留着别的服务器
        #: （停用 / 已删的）上一次的结局，那些不是这一次说的话。
        lines: list[str] = []
        if error:
            accepted = self.page.observe(
                error=error, declaration_key=declaration_key, generation=generation)
            if not accepted:
                self.refresh()
                self._say("测试结果已过期：声明已经变了，这一次的结果没有采用", tone="fail")
                return
            verdict = mcp_settings.verdict_for(error=error)
            text = mcp_settings.verdict_text(verdict, error)
            # 一次探测覆盖所有启用中的服务器：异常（例如握手超时）对每一台都成立，
            # 都给它们写上这一句，不能让别的行留着上一次的旧结论或泛泛的兜底句。
            for item in self.page.settings.servers():
                if item.get("enabled"):
                    self.test_texts[str(item.get("serverId") or "")] = text
        else:
            accepted = self.page.observe(
                payload, declaration_key=declaration_key, generation=generation)
            if not accepted:
                self.refresh()
                self._say("测试结果已过期：声明已经变了，这一次的结果没有采用", tone="fail")
                return
            for state in payload.get("servers") or []:
                if not isinstance(state, dict):
                    continue
                server_id = str(state.get("serverId") or "")
                if server_id:
                    self.test_texts[server_id] = mcp_settings.verdict_text_for_state(state)
                    lines.append(f"{server_id}：{self.test_texts[server_id]}")
            text = self.test_texts.get(target, "")
        self.refresh()
        if error:
            self._say(f"{target}：{text}" if target else f"测试没有完成：{text}", tone="fail")
        elif target and text:
            self._say(f"{target}：{text}", tone=_verdict_tone(text))
        elif target:
            self._say(f"{target}：测试结束了，但没有拿到它的状态", tone="fail")
        else:
            if len(lines) > 3:
                shown = "；".join(lines[:3])
                lines_text = f"{shown}；另有 {len(lines) - 3} 台的结果见各行"
            else:
                lines_text = "；".join(lines) or "测试结束了，但没有拿到状态"
            tone = "ok"
            for state in payload.get("servers") or []:
                if not isinstance(state, dict):
                    continue
                item_tone = _verdict_tone(self.test_texts.get(
                    str(state.get("serverId") or ""), ""))
                if item_tone == "fail":
                    tone = "fail"
                    break
                if item_tone == "warn":
                    tone = "warn"
            self._say(lines_text, tone=tone if lines else "")

    def delete_server(self, server_id: str) -> bool:
        """删一台的第一步：把**页内确认条**摆出来（这一步一个字节都不动）。

        返回 False 是常态（"还没删"）：真正的删除在 `confirm_delete` 里，由用户在页内
        点「确认删除」或按 Tab 走完才发生。取消 / Esc / 直接回车都停在原地。
        """
        row = next(
            (item for item in self.page.rows_without_probing() if item["serverId"] == server_id),
            None,
        )
        label = row["label"] if row else server_id
        self._only_one("strip")
        self.pending_delete = server_id
        self.confirm_strip.ask(delete_confirm_text(server_id, label))
        self._say(f"要删除 {server_id} 的话点这一页里的「确认删除」；Esc 取消")
        return False

    def confirm_delete(self) -> bool:
        """页内确认之后的真删除（返回是否真的删了）。"""
        server_id = self.pending_delete
        self.pending_delete = None
        if not server_id:
            return False
        reason = self.page.settings.remove(server_id)
        if reason:
            self._say(f"没删掉：{reason}", tone="fail")
            return False
        self.test_texts.pop(server_id, None)
        self.refresh()
        self._say(f"已删除 {server_id}", tone="ok")
        self.start_probe(prefix=f"已删除 {server_id}")
        _focus(self.add_button)
        return True

    def _on_delete_cancelled(self) -> None:
        server_id = self.pending_delete
        self.pending_delete = None
        if server_id:
            self._say(f"没有删除 {server_id}（这一步不可撤销，要先点「确认删除」）")

    # -- 列表 -------------------------------------------------------------

    def refresh(self) -> None:
        # **只重放**已经拿到的探测结果：刷新这一页不再连第二次（见类文档）。
        rows = self.page.rows_without_probing()
        restore = next(((item['row']['serverId'], action) for item in self.row_actions
                        for action, button in item.items() if action != 'row' and button.hasFocus()), None)
        probing = self._probe_call.is_running()
        self.list_rows.clear()
        self.row_actions = []
        for row in rows:
            probing_here = probing and bool(row["enabled"])
            # 次行只写中文事实：传输字段值（stdio / http）换成它在哪儿跑，`describe()` 那条
            # 完整原文（带原始状态词与字段名）只进悬停提示——它原来也在这行里，于是同一句话
            # 被读了两遍，还带着两个不该上屏的词。
            transport = TRANSPORT_TEXT.get(row["transport"], row["transport"])
            facts = [transport, mcp_settings.status_text(row["status"])]
            if not self.compact:
                facts.insert(1, row["target"])
                facts.append(row["serverVersion"] or "—")
            if row["toolCount"]:
                facts.append(f"{row['toolCount']} 个工具")
            if probing_here:
                facts.append(self.PROBING_TEXT)
            note = self.test_texts.get(row["serverId"])
            # 停用的那一行上留着的是**过去**的测试结果：它不描述现在（现在连都没连），
            # 所以加上「上次」两个字——同一行里两个状态要分得清谁先谁后。
            if note:
                facts.append(f"{'上次测试' if not row['enabled'] else '测试'}：{note}")
            reason = str(row["reasonText"] or "")
            # 测试那一句里已经带着原文（"它说的是：HTTP 401"）时就不再重复一遍原文；
            # 未知状态且已有测试结论（例如探针抛异常）时兜底 reason 只是「连不上本机
            # 执行引擎」这类泛泛的话，与结论重复且误导，也不上屏。
            if reason and reason not in (note or "") and not (note and row["status"] == "unknown"):
                facts.append(reason)
            meta = " · ".join(str(fact) for fact in facts)
            toggle = _row_button("停用" if row["enabled"] else "启用", self.list_rows.widget)
            test = _row_button(self.CANCEL_BUTTON if probing_here else self.TEST_BUTTON,
                               self.list_rows.widget)
            test.setEnabled(bool(probing_here or row["enabled"]))
            if probing_here:
                test.setToolTip(self.CANCEL_TIP)
                test.setAccessibleDescription(self.CANCEL_TIP)
                test.clicked.connect(lambda _checked=False: self.cancel_probe())
            elif not row["enabled"]:
                test.setToolTip(mcp_settings.TEST_DISABLED_REASON)
                test.setAccessibleDescription(mcp_settings.TEST_DISABLED_REASON)
            remove = _row_button("删除", self.list_rows.widget, danger=True)
            toggle.clicked.connect(lambda _checked=False, item=row: self.toggle(item))
            if not probing_here:
                test.clicked.connect(
                    lambda _checked=False, item=row: self.test_connection(item["serverId"])
                )
            remove.clicked.connect(
                lambda _checked=False, item=row: self.delete_server(item["serverId"])
            )
            edit = _row_button("编辑", self.list_rows.widget)
            edit.clicked.connect(lambda checked=False, sid=row["serverId"]: self.edit_server(sid))
            actions = {"toggle": toggle, "test": test, "edit": edit}
            if row["timeoutWarning"]:
                reset = _row_button("回到默认", self.list_rows.widget)
                reset.clicked.connect(lambda checked=False, sid=row["serverId"]: self._reset_timeout(sid))
                reset.setAccessibleDescription(row["timeoutWarning"])
                actions["reset"] = reset
            actions["delete"] = remove
            if row["timeoutWarning"]:
                meta += "\n" + row["timeoutWarning"]
            drawn = self.list_rows.add_row(
                f"{row['label']}（{row['serverId']}）", meta, list(actions.values()))
            tip = self.page.describe(row["serverId"], probe=False)
            drawn.widget.setToolTip(
                f"{tip} · {'上次测试' if not row['enabled'] else '测试'}：{note}" if note else tip)
            self.row_actions.append({"row": row, **actions})
        if self.rows_changed is not None:
            self.rows_changed()
        if restore:
            self._focus_row(*restore)
        problem = self.page.settings.problems()
        summary = (
            problem
            if problem
            else ("" if rows else "没有已添加的外部工具") if self.compact
            else "MCP 服务器由你自己声明：填一条启动命令或一个网址，它就成了下面的一行；"
            "那一行写着它在哪儿跑、版本和工具数，点「启用」它才会被连。"
        )
        self.summary.setText(summary)
        self.summary.setVisible(bool(summary))


class AddServerForm:
    """「添加服务器」的输入区：粘贴 JSON、填命令行、填网址——三条路进同一份记录。

    **它是一块页内控件，不是窗口**（用户口径：一切都在「肥鱼助手」这一页里完成）。外壳
    `form`（`inline_surface.InlineForm`）给的是键盘语义：`Esc`/「取消」= 收起，一个字节都
    不写；字段里直接回车 = 保存；保存失败**不收起**，原因写在 `problem_label` 上。

    刻意是**组合**而不是 `QWidget` 子类，理由与改动前同一条：本模块顶层 import 时不许碰 Qt
    （`import pet.assistant.agent_pages` 之后连 PySide6 都不加载），控件在 `__init__` 里才建。
    `sink` 是"保存"落到哪儿（页面的 `add_servers`）；它返回原因就写在这一面上、面不收起。
    """

    MODE_JSON = "json"
    MODE_COMMAND = "command"
    MODE_URL = "url"

    #: 下拉里那一行说的是用户动作（粘一份配置 / 填命令 / 填网址），传输方式与配置形状
    #: 这些实现词只进悬停提示——它们不决定用户怎么填，只决定我们怎么读。
    _MODE_LABELS = (
        (MODE_JSON, "粘贴一份配置"),
        (MODE_COMMAND, "填启动命令"),
        (MODE_URL, "填地址"),
    )
    _MODE_TIPS = {
        MODE_JSON: "整份配置贴进来，形状是 {\"mcpServers\": {...}} 或 {\"servers\": [...]}",
        MODE_COMMAND: "在本机执行的命令，传输方式是 stdio",
        MODE_URL: "远端服务的网址，传输方式是 http",
    }

    def __init__(self, parent=None, *, sink=None, update=None):
        from PySide6.QtWidgets import (
            QLineEdit,
            QPlainTextEdit,
            QWidget,
        )

        from .inline_surface import InlineForm
        from .settings_visual import SettingsCombo, column, field

        self.sink = sink
        self.update = update
        self.original = None
        self.form = InlineForm(parent, title="添加 MCP 服务器", save_text="保存")
        self.mode = SettingsCombo(self.form)
        for value, text in self._MODE_LABELS:
            self.mode.addItem(text, value)
        self.mode.setToolTip("\n".join(
            f"{text}：{self._MODE_TIPS[value]}" for value, text in self._MODE_LABELS))
        self.form.add_row("添加方式", self.mode)

        class ConfigInput(QPlainTextEdit):
            def focusInEvent(self, event):  # noqa: N802
                super().focusInEvent(event)
                _reveal_focus(self)

        self.json_text = ConfigInput(self.form)
        self.json_text.setPlaceholderText(
            '{"mcpServers": {"filesystem": {"command": "npx", '
            '"args": ["-y", "@modelcontextprotocol/server-filesystem", "."]}}}'
        )
        self.mode.setAccessibleName("添加方式")
        self.json_text.setAccessibleName("服务器配置 JSON")
        self.json_text.setTabChangesFocus(True)
        self.json_text.setMinimumHeight(96)
        self.form.add_widget(self.json_text, 1)

        self.fields = QWidget(self.form)
        fields_form = column(self.fields)
        self.server_id_edit = QLineEdit(self.fields)
        self.server_id_edit.setPlaceholderText("只能字母、数字、- 和 _（工具名要靠它解析）")
        # 字段名（serverId）只进悬停提示：页面上要读的是"这是它以后在工具名里的那一节"，
        # 不是契约里那一栏叫什么。技术原文仍然查得到，只是不在第一遍读的地方。
        self.server_id_edit.setToolTip(
            "serverId：模型侧按 mcp:<serverId>:<工具名> 认这台服务器，"
            "所以只能用字母、数字、- 和 _")
        self.label_edit = QLineEdit(self.fields)
        self.label_edit.setPlaceholderText("给自己看的名字，可以留空")
        self.command_edit = QLineEdit(self.fields)
        self.url_edit = QLineEdit(self.fields)
        field(fields_form, "标识", self.server_id_edit)
        field(fields_form, "标签", self.label_edit)
        field(fields_form, "启动命令", self.command_edit)
        field(fields_form, "地址", self.url_edit)
        self.form.add_widget(self.fields)

        # 读数面：外壳把这三件东西按同一套语义做出来，这里只把名字摆到页面的位置。
        self.problem_label = self.form.problem_label
        self.save_button = self.form.save_button
        self.cancel_button = self.form.cancel_button

        self.mode.currentIndexChanged.connect(lambda _index: self._apply_mode())
        self.form.save_requested.connect(self._on_save)
        self._apply_mode()
        self._set_tab_order()

    def _set_tab_order(self) -> None:
        """`Tab` 走一条**说得清**的链：添加方式 → JSON → 四个字段 → 保存 → 取消。

        为什么必须显式钉：Qt 的焦点链按控件被 show 的先后拼接，而这块表单天生是
        "先藏着、后展开"的，实测 Tab 从最后一个字段直接跳到下面那张表——用户以为自己
        表填完了，其实"保存"根本没轮到。隐藏的字段（JSON 框 / 地址框）在真链上只是被
        `Tab` 跳过，所以一条链覆盖两种形态。
        """
        from PySide6.QtWidgets import QWidget

        chain = (self.mode, self.json_text, self.server_id_edit, self.label_edit,
                 self.command_edit, self.url_edit, self.form.save_button,
                 self.form.cancel_button)
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    # -- 形状 -------------------------------------------------------------

    def current_mode(self) -> str:
        return str(self.mode.currentData())

    def set_mode(self, mode: str) -> None:
        for index, (value, _text) in enumerate(self._MODE_LABELS):
            if value == mode:
                self.mode.setCurrentIndex(index)
                self._apply_mode()
                return
        raise ValueError(f"不认识的添加方式：{mode!r}")

    def _apply_mode(self) -> None:
        mode = self.current_mode()
        self.json_text.setVisible(mode == self.MODE_JSON)
        self.fields.setVisible(mode != self.MODE_JSON)
        self.command_edit.parentWidget().setVisible(mode == self.MODE_COMMAND)
        self.url_edit.parentWidget().setVisible(mode == self.MODE_URL)
        # 显式钉住键盘 Tab 链：Qt 6.12 起默认 Tab 顺序会随布局顺序而非创建顺序变化。
        fields = ([self.json_text] if mode == self.MODE_JSON else
                  [self.server_id_edit, self.label_edit,
                   self.command_edit if mode == self.MODE_COMMAND else self.url_edit])
        chain = [self.mode, *fields, self.save_button, self.cancel_button]
        for first, second in zip(chain, chain[1:]):
            self.form.setTabOrder(first, second)

    def open_add(self):
        self.original = None
        self._clear()
        self.form.title_label.setText("添加 MCP 服务器")
        self.mode.setEnabled(True)
        self.server_id_edit.setReadOnly(False)
        self.command_edit.setPlaceholderText("python -m some_server --flag 1")
        self.url_edit.setPlaceholderText("https://example.com/mcp")
        self.form.open_surface()
        self.focus_first()

    def open_edit(self, record):
        self._clear()
        self.original = record
        self.form.title_label.setText("编辑 MCP 服务器")
        self.server_id_edit.setText(record["serverId"])
        self.server_id_edit.setReadOnly(True)
        self.label_edit.setText(record.get("label", ""))
        transport = record["transport"]
        self.set_mode(self.MODE_URL if transport["kind"] == "http" else self.MODE_COMMAND)
        self.mode.setEnabled(False)
        # 原命令可能含复杂引号，URL 也可能含敏感参数。留空时直接保留原值。
        hint = f"留空保留原值（{mcp_settings._target_text(transport)}）"
        self.command_edit.setPlaceholderText(hint)
        self.url_edit.setPlaceholderText(hint)
        self.form.open_surface()
        _focus(self.label_edit)

    def is_open(self) -> bool:
        return self.form.is_open()

    def focus_first(self) -> None:
        """展开之后焦点落在「添加方式」上：键盘用户接下来 Tab 就行。"""
        _focus(self.mode)

    def records(self) -> tuple[list[dict], str]:
        """当前填的东西 → （记录列表, 原因）。形状校验仍交给 `normalize_record`。"""
        mode = self.current_mode()
        if mode == self.MODE_JSON:
            return mcp_settings.parse_pasted(self.json_text.toPlainText())
        if mode == self.MODE_COMMAND:
            record, reason = mcp_settings.record_from_command(
                self.server_id_edit.text(),
                self.label_edit.text(),
                self.command_edit.text(),
            )
        else:
            record, reason = mcp_settings.record_from_url(
                self.server_id_edit.text(),
                self.label_edit.text(),
                self.url_edit.text(),
            )
        if record is None:
            return [], reason
        return [record], ""

    # -- 保存 -------------------------------------------------------------

    def _clear(self) -> None:
        self.json_text.clear()
        for edit in (self.server_id_edit, self.label_edit,
                     self.command_edit, self.url_edit):
            edit.clear()

    def _on_save(self) -> None:
        """保存：形状不对 / 写不进去都把原因留在这一面上，**不收起**。"""
        if self.original:
            target = None
            if self.url_edit.text().strip() or self.command_edit.text().strip():
                records, reason = self.records()
                if reason:
                    self.form.say_problem(f"没保存：{reason}")
                    return
                target = records[0]["transport"]
            reason = self.update(self.original, label=self.label_edit.text().strip(), target=target)
        else:
            records, reason = self.records()
            if not reason and self.sink is not None:
                reason = self.sink(records)
        if reason:
            self.form.say_problem(f"没保存：{reason}")
            return
        self.form.dismiss()
        self._clear()

