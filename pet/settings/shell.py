# -*- coding: utf-8 -*-
"""声明式行 / 卡片 / 分组 / 页内标签与侧栏：设置页的装配骨架。

``SettingRow`` 一行 = 标签 + 说明 + 一个控件；``SettingsCard`` 把行连成卡并管分隔线；
``SettingsSection`` / ``CollapsibleGroup`` 管分组与折叠；``SettingsTabContainer`` 管同一
域内的页内标签；``SettingsSidebarPane`` 管侧栏宽度。这里只做呈现与装配，不读配置。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..context_menus.icons import THEMED_ICON_REQUEST, vector_widget_icon


SETTINGS_DOMAIN_NAV = (
    ("常规", "settings"),
    ("桌宠", "pet"),
    ("互动", "interaction"),
    ("菜单", "application"),
    ("桌面组件", "island"),
    ("功能", "template"),
    ("AI 与对话", "chat"),
    ("自动化与联动", "automation"),
    ("语音", "sound"),
    ("文件识别", "file"),
    ("更新", "update"),
)

class SettingRow(QFrame):
    """A label and hint on the left, with one control aligned to the right."""

    def __init__(self, key: str, title: str, hint: str, control: QWidget, parent=None, *, stacked: bool = False):
        super().__init__(parent)
        self.setObjectName(f"settingRow_{key}")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setProperty("stackedControl", stacked)
        label = QLabel(title, self)
        label.setObjectName("settingLabel")
        label.setWordWrap(True)
        hint_label = QLabel(hint, self)
        hint_label.setObjectName("settingHint")
        hint_label.setWordWrap(True)
        label.setBuddy(control)
        if not control.accessibleName():
            control.setAccessibleName(title)
        if hint and not control.accessibleDescription():
            control.setAccessibleDescription(hint)
        # 「已修改」标记 + 单项「改回默认」入口（设置页第三刀）。默认态两者都收起，行的
        # 呈现与改动前逐位一致；样式全部复用既有令牌（标记走 settingHint 的小字、按钮走
        # 通用 QPushButton），不新增 QSS 面。谁点亮由对话框判定，本类只负责呈现。
        self.modified_mark = QLabel("· 已修改", self)
        self.modified_mark.setObjectName("settingHint")
        self.modified_mark.hide()
        # 作用域标注（「影响所有桌宠」这类）：从灰说明的末尾拆出来，**挂在标签这一行的右边**。
        # 它与说明那句是两回事——说明讲"这一项做什么"，标注讲"改了谁受影响"，粘在一句话的
        # 末尾读起来像说明的一部分（见 ``set_scope_note``）。为什么在同一行而不是独占一行：
        # 它只值几个字，独占一行会让每一行的行高多出一整行——常规域带标注的那一行，800 宽下
        # 页面就从"装得下"变成"要滚"，页头重新长出跳转条（短页不摆的判据被自己顶翻了）。
        # **不换行（``setWordWrap(False)``）是必须的**，不是省事：同一行里有两个可换行标签时
        # Qt 的 ``QLayout.heightForWidth`` 会退化成按当前几何求和（实测标签行量出 96px，而
        # 标签自己只要 13px）——页内标签容器取各页的最大值，那份虚高会算进"内容超不超视口"，
        # 于是从未显示过的隐藏标签页也能把整域的页高抬起来（实测 +103px）。只留标签一个
        # 可换行项后判据回到标签自己。样式复用 settingHint 的小字，不新增 QSS 面；
        # 前面那枚间隔点只是为了不让「随桌宠启动 dsh 服务」和整句「此设置影响所有桌宠。」连成一串。
        self.scope_note = QLabel("", self)
        self.scope_note.setObjectName("settingHint")
        self.scope_note.setWordWrap(False)
        self.scope_note.hide()
        self.scope_separator = QLabel("·", self)
        self.scope_separator.setObjectName("settingHint")
        self.scope_separator.hide()
        self.default_reset_button = QPushButton("改回默认", self)
        self.default_reset_button.setObjectName("settingDefaultReset")
        self.default_reset_button.setAutoDefault(False)
        self.default_reset_button.setDefault(False)
        self.default_reset_button.setToolTip(
            "把这一项改回默认值。保存时机跟这一项自己的语义一致：即时生效的开关会立刻"
            "写入配置，其余项随设置窗关闭保存。"
        )
        # 一页里有几十个同名按钮，读屏必须能说清是改哪一项（Tab 到才听得懂）
        self.default_reset_button.setAccessibleName(f"把「{title}」改回默认值")
        self.default_reset_button.hide()
        title_line = QHBoxLayout()
        title_line.setContentsMargins(0, 0, 0, 0)
        title_line.setSpacing(6)
        title_line.addWidget(label)
        title_line.addWidget(self.scope_separator)
        title_line.addWidget(self.scope_note)
        title_line.addStretch(1)
        mark_line = QHBoxLayout()
        mark_line.setContentsMargins(0, 0, 0, 0)
        mark_line.setSpacing(8)
        mark_line.addWidget(self.modified_mark)
        mark_line.addWidget(self.default_reset_button)
        mark_line.addStretch(1)
        if stacked:
            row = QVBoxLayout(self)
            row.setContentsMargins(16, 10, 16, 10)
            row.setSpacing(0)
            row.addLayout(title_line)
            row.addWidget(hint_label)
            row.addLayout(mark_line)
            row.addSpacing(7)
            row.addWidget(control)
            self._responsive_layout = None
            self.setProperty("responsiveStacked", True)
        else:
            row = QHBoxLayout(self)
            row.setContentsMargins(16, 10, 16, 10)
            row.setSpacing(18)
            copy = QVBoxLayout()
            copy.setContentsMargins(0, 0, 0, 0)
            copy.setSpacing(2)
            copy.addLayout(title_line)
            copy.addWidget(hint_label)
            copy.addLayout(mark_line)
            copy.addStretch(1)
            row.addLayout(copy, 1)
            row.addWidget(control, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self._responsive_layout = row
            self.setProperty("responsiveStacked", False)
        self.label = label
        self.hint_label = hint_label
        self.control = control

    def set_scope_note(self, note: str) -> None:
        """给本行挂上/摘掉作用域标注（「（影响所有桌宠）」这类）。

        **为什么要从灰说明里拆出来**：这句原本拼在说明的末尾
        （「登录系统后自动启动桌宠。（影响所有桌宠）」），读起来仍像在讲"这一项做什么"，
        而它讲的是**改了谁受影响**——两件事该分开。拆法：

        - 说明里**已经带着这句**时（文案表里逐字写着，如 ``STREAM_CAPTURE_RESTART_HINT``、
          ``HARNESS_TARGET_HINT_*``）：从说明末尾削掉，挪到标注里。文案表因此仍是唯一
          来源，不必在别处再抄一份。
        - 说明里没有这句时（overlay 窗口级键是运行期按拓扑补的）：只挂标注。

        **呈现位置是标签那一行的右边**（构造期就摆好，这里只切显隐；标注本身不换行，
        理由见构造期那段注释）：独占一行会让每个带标注的行多占一整行——常规域 800 宽下
        页面因此从"装得下"变"要滚"，页头重新长出跳转条。

        **可访问性与搜索不许丢**：``accessibleDescription`` 保持"说明 + 标注"的全文
        （它在构造期就从 hint 取过一次，删说明末尾时不能跟着丢），搜索索引读的也是
        这一份（见 ``settings_search._row_text``）。``accessibleName`` 不动。

        ``note`` 传空串等于摘掉标注（说明不动，摘不到原文就不还原——调用方只在
        "本行本来就没有这句"时才该传空）。
        """
        note = str(note or "")
        text = self.hint_label.text()
        if note and text.rstrip().endswith(note):
            self.hint_label.setText(text.rstrip()[: -len(note)].rstrip())
        self.scope_note.setText(note)
        self.scope_note.setVisible(bool(note))
        self.scope_separator.setVisible(bool(note))
        control = self.control
        if control is None:
            return
        description = control.accessibleDescription()
        if not note or note in description:
            return
        control.setAccessibleDescription(f"{description}{note}" if description else note)

    def set_default_state(self, default_text: str | None, *, can_reset: bool) -> None:
        """切换本行的「已修改」呈现；``default_text=None`` 表示当前值就是默认值。

        基线 hint 取「当前文本去掉上一次追加的默认值行」，而不是构造时那份原文：
        别的入口会往 hint 尾部追加说明（子宠页的范围说明见
        ``settings_pet_controls._apply_window_scope_rows``），写死原文会把它们抹掉。
        每次刷新都重取基线，外部改写与这里的增删就不会互相踩。
        依赖隐藏不做可见性记账：标记与按钮各自 ``setVisible``，父行不可见时它们自然
        不呈现，父行重新显示后标记跟着回来（依赖行"改过没有"这件事一直记着）。
        """
        modified = default_text is not None
        base_hint = self.hint_label.text().split("默认：", 1)[0].rstrip("\n")
        self.hint_label.setText(
            base_hint if not modified else f"{base_hint}\n默认：{default_text}"
        )
        self.modified_mark.setVisible(modified)
        self.default_reset_button.setVisible(modified and can_reset)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        layout = self._responsive_layout
        if layout is None:
            return
        copy_minimum = min(320, max(180, self.label.sizeHint().width()))
        control_width = max(
            self.control.minimumWidth(), self.control.sizeHint().width()
        )
        preferred_inline_width = getattr(
            self.control, "preferred_inline_width", None
        )
        if callable(preferred_inline_width):
            control_width = max(control_width, preferred_inline_width())
        required_width = 32 + copy_minimum + 18 + control_width
        stacked = self.width() < required_width
        if self.property("responsiveStacked") is stacked:
            return
        self.setProperty("responsiveStacked", stacked)
        layout.setDirection(
            QBoxLayout.Direction.TopToBottom
            if stacked
            else QBoxLayout.Direction.LeftToRight
        )
        layout.setSpacing(7 if stacked else 18)
        layout.setAlignment(
            self.control,
            Qt.AlignmentFlag(0)
            if stacked
            else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        self.updateGeometry()

class ResponsiveActionRow(QWidget):
    """Keep a primary control and adjacent actions usable under localization."""

    def __init__(self, primary: QWidget, actions: list[QWidget], parent=None):
        super().__init__(parent)
        self.primary = primary
        self.actions = list(actions)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(6)
        self.grid.setVerticalSpacing(6)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._mode = None
        self._reflow("compact")

    def _effective_width(self, widget: QWidget) -> int:
        return max(
            widget.minimumWidth() or widget.minimumSizeHint().width(),
            widget.sizeHint().width(),
        )

    def preferred_inline_width(self) -> int:
        widths = [self._effective_width(self.primary), *(
            self._effective_width(action) for action in self.actions
        )]
        return sum(widths) + self.grid.horizontalSpacing() * (len(widths) - 1)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        widgets = [self.primary, *self.actions]
        width = max(
            (widget.minimumWidth() or widget.minimumSizeHint().width() for widget in widgets),
            default=0,
        )
        heights = [
            widget.minimumHeight() or widget.minimumSizeHint().height()
            for widget in widgets
        ]
        if self._mode == "inline":
            height = max(heights, default=0)
        elif self._mode == "stacked":
            action_height = max(heights[1:], default=0)
            height = heights[0] + (
                self.grid.verticalSpacing() + action_height if self.actions else 0
            )
        else:
            height = sum(heights) + self.grid.verticalSpacing() * max(0, len(heights) - 1)
        return QSize(width, height)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        action_row_width = sum(
            max(action.minimumWidth(), action.sizeHint().width())
            for action in self.actions
        ) + self.grid.horizontalSpacing() * max(0, len(self.actions) - 1)
        if self.width() >= self.preferred_inline_width():
            mode = "inline"
        elif self.width() >= action_row_width:
            mode = "stacked"
        else:
            mode = "compact"
        self._reflow(mode)

    def _reflow(self, mode: str) -> None:
        if self._mode == mode:
            return
        self._mode = mode
        self.setProperty("responsiveMode", mode)
        self.setProperty("responsiveStacked", mode != "inline")
        while self.grid.count():
            self.grid.takeAt(0)
        for column in range(len(self.actions) + 1):
            self.grid.setColumnStretch(column, 0)
        if mode == "compact":
            self.grid.addWidget(self.primary, 0, 0)
            for row, action in enumerate(self.actions, start=1):
                self.grid.addWidget(action, row, 0)
        elif mode == "stacked":
            self.grid.addWidget(self.primary, 0, 0, 1, max(1, len(self.actions)))
            for index, action in enumerate(self.actions):
                self.grid.addWidget(action, 1, index)
        else:
            self.grid.addWidget(self.primary, 0, 0)
            for index, action in enumerate(self.actions, start=1):
                self.grid.addWidget(action, 0, index)
        self.grid.setColumnStretch(0, 1)
        self.updateGeometry()

class ResponsiveToggleActionRow(QWidget):
    """Reflow a toggle, an expanding detail editor, and one trailing action."""

    def __init__(self, toggle: QWidget, detail: QWidget, action: QWidget, parent=None):
        super().__init__(parent)
        self.toggle = toggle
        self.detail = detail
        self.action = action
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(6)
        self.grid.setVerticalSpacing(6)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._stacked = None
        self._reflow(True)

    def preferred_inline_width(self) -> int:
        return (
            self.toggle.sizeHint().width()
            + self.detail.sizeHint().width()
            + self.action.sizeHint().width()
            + self.grid.horizontalSpacing() * 2
        )

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Localized controls need breathing room; reflow before they touch the
        # card edge rather than waiting for literal minimum-size overflow.
        self._reflow(self.width() < self.preferred_inline_width() + 48)

    def _reflow(self, stacked: bool) -> None:
        if self._stacked is stacked:
            return
        self._stacked = stacked
        self.setProperty("responsiveStacked", stacked)
        while self.grid.count():
            self.grid.takeAt(0)
        if stacked:
            self.grid.addWidget(self.toggle, 0, 0)
            self.grid.addWidget(self.action, 0, 1, Qt.AlignmentFlag.AlignRight)
            self.grid.addWidget(self.detail, 1, 0, 1, 2)
            self.grid.setColumnStretch(0, 1)
            self.grid.setColumnStretch(1, 0)
        else:
            self.grid.addWidget(self.toggle, 0, 0)
            self.grid.addWidget(self.detail, 0, 1)
            self.grid.addWidget(self.action, 0, 2)
            self.grid.setColumnStretch(0, 0)
            self.grid.setColumnStretch(1, 1)
            self.grid.setColumnStretch(2, 0)
        self.updateGeometry()

class SettingsCard(QFrame):
    def __init__(self, rows: list[QWidget], parent=None):
        super().__init__(parent)
        self.setObjectName("settingsCard")
        self.rows = list(rows)
        self.separators: list[QFrame] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        for index, row in enumerate(rows):
            if index:
                separator = QFrame(self)
                separator.setObjectName("cardSeparator")
                separator.setFixedHeight(1)
                self.separators.append(separator)
                layout.addWidget(separator)
            layout.addWidget(row)
        self.refresh_separators()

    def refresh_separators(self) -> None:
        """Keep dividers attached to visible rows during progressive disclosure."""
        visible_before = False
        for index, row in enumerate(self.rows):
            if index:
                self.separators[index - 1].setVisible(not row.isHidden() and visible_before)
            visible_before = visible_before or not row.isHidden()

class SettingsDisclosureHeader(QPushButton):
    """QSS-owned one-level disclosure without platform-native tool chrome."""

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("advancedSectionToggle")
        self.setText(title)
        self.setCheckable(True)
        self.setChecked(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(f"展开{title}")
        self.chevron = QLabel("›", self)
        self.chevron.setObjectName("disclosureChevron")
        self.chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chevron.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.toggled.connect(self._sync_chevron)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(240, 42)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self.chevron.setGeometry(max(0, self.width() - 36), 0, 28, self.height())

    def _sync_chevron(self, expanded: bool) -> None:
        self.chevron.setText("⌄" if expanded else "›")

def _section_description_label(text: str, parent: QWidget) -> QLabel:
    """组标题下的一句人话（``sectionDescription``）：文案在调用方，这里只管呈现。"""
    label = QLabel(str(text), parent)
    label.setObjectName("sectionDescription")
    label.setWordWrap(True)
    label.setVisible(bool(text))
    return label

class SettingsSection(QWidget):
    def __init__(self, title: str, rows: list[QWidget], parent=None, *, advanced: bool = False,
                 description: str = ""):
        super().__init__(parent)
        self.advanced = advanced
        self.rows = list(rows)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        if advanced:
            self.toggle = SettingsDisclosureHeader(title, self)
            layout.addWidget(self.toggle)
        else:
            self.toggle = None
            label = QLabel(title, self)
            label.setObjectName("sectionTitle")
            layout.addWidget(label)
        # 描述是标题的兄弟而不是卡片的一部分：高级组收起时它照常看得见（否则
        # 「这里是什么」要先展开才知道）。空串＝整条收起，与改动前逐位一致。
        self.description_label = _section_description_label(description, self)
        layout.addWidget(self.description_label)
        self.card = SettingsCard(rows, self)
        layout.addWidget(self.card)
        if self.toggle is not None:
            self.card.setVisible(False)
            self.toggle.toggled.connect(self._set_expanded)

    def set_description(self, text: str) -> None:
        self.description_label.setText(str(text))
        self.description_label.setVisible(bool(text))

    def refresh_dependency_visibility(self) -> None:
        """Hide a section when every row is suppressed by a parent setting."""
        self.setVisible(any(
            all(getattr(row, "_visibility_dependencies", {}).values())
            for row in self.rows
        ))

    def _set_expanded(self, expanded: bool) -> None:
        self.card.setVisible(expanded)
        if self.toggle is not None:
            self.toggle.setAccessibleName(
                f"{'收起' if expanded else '展开'}{self.toggle.text()}"
            )
            self.toggle.update()

class CollapsibleGroup(QWidget):
    """可折叠分组容器：一个折叠头 + 若干「小标题 + 设置卡」子分组。

    用于把同类设置收进一个可折叠框（例如按事件聚合类别划分的汇报概率门，
    每类里滑块与该类气泡文案行同组），子分组复用 ``SettingsSection`` 以保持
    既有视觉令牌与分隔线行为。
    """

    def __init__(self, title: str, parent=None, *, expanded: bool = False, description: str = ""):
        super().__init__(parent)
        self.setObjectName("collapsibleGroup")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        self.toggle = SettingsDisclosureHeader(title, self)
        layout.addWidget(self.toggle)
        # 与 SettingsSection 同口径：描述常驻在折叠头下面，收起时也看得见。
        self.description_label = _section_description_label(description, self)
        layout.addWidget(self.description_label)
        self.body = QWidget(self)
        self.body.setObjectName("collapsibleGroupBody")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(14)
        layout.addWidget(self.body)
        self.groups: list[SettingsSection] = []
        self.body.setVisible(expanded)
        self.toggle.setChecked(expanded)
        self.toggle.toggled.connect(self._set_expanded)
        self._sync_accessible_name()

    def add_group(self, title: str, rows: list) -> SettingsSection:
        """追加一个「小标题 + 设置卡」子分组，返回该分组以便后续操作。"""
        section = SettingsSection(title, [row for row in rows if row is not None], self.body)
        self.groups.append(section)
        self.body_layout.addWidget(section)
        return section

    def set_description(self, text: str) -> None:
        self.description_label.setText(str(text))
        self.description_label.setVisible(bool(text))

    def set_expanded(self, expanded: bool) -> None:
        self.toggle.setChecked(bool(expanded))

    def is_expanded(self) -> bool:
        return self.toggle.isChecked()

    def _set_expanded(self, expanded: bool) -> None:
        self.body.setVisible(expanded)
        self._sync_accessible_name()

    def _sync_accessible_name(self) -> None:
        state = "收起" if self.toggle.isChecked() else "展开"
        self.toggle.setAccessibleName(f"{state}{self.toggle.text()}")

def reveal_settings_row(row: SettingRow, page: QWidget) -> None:
    """把搜索命中的行露出来：展开它所在的折叠框，并切到它所在的页内标签。

    两种折叠形态都要管：``CollapsibleGroup`` 是 QWidget 嵌套（判祖先即可）；
    语音报时的后端参数行由 ``chime_tts_panel.TtsBackendPanel`` 折叠——那批行会被
    「语音」域搬进一张平卡，容器活不下来，所以它只在行上挂一个 ``_reveal_fold`` 回调。
    """
    reveal = getattr(row, "_reveal_fold", None)
    if callable(reveal):
        reveal()
    ancestor = row.parentWidget()
    while ancestor is not None and ancestor is not page:
        if isinstance(ancestor, CollapsibleGroup):
            # 命中折叠框内的行：先自动展开，否则搜索结果存在但看不见。
            ancestor.set_expanded(True)
        elif isinstance(ancestor, SettingsSection) and ancestor.advanced:
            # 高级折叠组同理：不展开等于折了搜不到（新老全部 advanced 组一体生效）。
            ancestor.toggle.setChecked(True)
        if isinstance(ancestor, SettingsTabContainer):
            ancestor.activate_for_descendant(row)
            break
        ancestor = ancestor.parentWidget()

class _CurrentPageStack(QStackedWidget):
    """Do not let a hidden tab impose its minimum width on the active task."""

    def sizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        return current.sizeHint() if current is not None else QSize()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        current = self.currentWidget()
        if current is None:
            return QSize()
        hint = current.minimumSizeHint()
        return QSize(0, hint.height())

class SettingsTabContainer(QWidget):
    """Keyboard-accessible in-page tabs for peer tasks within one domain."""

    #: 当前标签变了（键，不是下标）：页内跳转条按当前标签重建自己要列的区。
    currentKeyChanged = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsTaskTabs")
        self._keys: list[str] = []
        self._labels: list[str] = []
        self._buttons: list[QPushButton] = []
        self.tab_bar = QWidget(self)
        self.tab_bar.setObjectName("settingsTaskTabBar")
        self.tab_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.tab_layout = QHBoxLayout(self.tab_bar)
        self.tab_layout.setContentsMargins(3, 3, 3, 3)
        self.tab_layout.setSpacing(2)
        self.tab_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.stack = _CurrentPageStack(self)
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self.tab_bar)
        layout.addWidget(self.stack)

    def addTab(self, key: str, label: str, page: QWidget) -> None:  # noqa: N802
        key = str(key)
        button = QPushButton(str(label), self.tab_bar)
        button.setObjectName("settingsTaskTab")
        button.setProperty("navigationStyle", "plugin")
        button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        button.setCheckable(True)
        button.setAutoExclusive(True)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setAccessibleName(f"切换到{label}")
        index = len(self._keys)
        button.clicked.connect(lambda _checked=False, index=index: self.setCurrentIndex(index))
        self._keys.append(key)
        self._labels.append(str(label))
        self._buttons.append(button)
        self.tab_layout.addWidget(button)
        self.stack.addWidget(page)
        if index == 0:
            button.setChecked(True)
            self.stack.setCurrentIndex(0)

    def keys(self) -> tuple[str, ...]:
        return tuple(self._keys)

    def labels(self) -> tuple[str, ...]:
        return tuple(self._labels)

    def currentKey(self) -> str:  # noqa: N802
        index = self.stack.currentIndex()
        return self._keys[index] if 0 <= index < len(self._keys) else ""

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if not 0 <= index < self.stack.count():
            return
        self.stack.setCurrentIndex(index)
        self._buttons[index].setChecked(True)
        self.stack.updateGeometry()
        self.stack.currentWidget().updateGeometry()
        self.updateGeometry()
        self.currentKeyChanged.emit(self.currentKey())

    def setCurrentKey(self, key: str) -> None:  # noqa: N802
        if key in self._keys:
            self.setCurrentIndex(self._keys.index(key))

    def key_for_descendant(self, widget: QWidget) -> str:
        for index, key in enumerate(self._keys):
            if self.stack.widget(index).isAncestorOf(widget) or self.stack.widget(index) is widget:
                return key
        return ""

    def activate_for_descendant(self, widget: QWidget) -> bool:
        key = self.key_for_descendant(widget)
        if not key:
            return False
        self.setCurrentKey(key)
        return True

class _SettingsPageShell(QWidget):
    """Keep the fixed page header aligned with the centered scroll content."""

    def __init__(self, content_max_width: int, parent=None):
        super().__init__(parent)
        self.content_max_width = int(content_max_width)
        self.heading_host: QWidget | None = None
        self._scroll: QScrollArea | None = None

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._scroll is None:
            self._scroll = self.findChild(QScrollArea, "settingsScroll")
            if self._scroll is not None:
                # 视口尺寸才是"内容能有多宽"的真值，而页刚装好时视口还没落定——只在
                # 自己的 resizeEvent 里算会量到一个未布局的视口（实测页头塌成 34px）。
                # 盯视口的 Resize：那一刻量到的就是内容当前能用的宽。
                self._scroll.viewport().installEventFilter(self)
        self._sync_heading_width()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        if (event.type() == QEvent.Type.Resize and self._scroll is not None
                and watched is self._scroll.viewport()):
            self._sync_heading_width()
        return super().eventFilter(watched, event)

    def _sync_heading_width(self) -> None:
        """页头宽 = min(内容宽上限, 滚动视口宽)。

        取**视口**宽（不是"页宽 − 页边距"）：竖滚动条占掉的那一条不在视口里，内容也就在
        那以外的宽度里居中；页头若按页宽算，在有滚动条的页上会比内容宽出一条。宽度只是
        上限（内容封顶见 CONTENT_READING_MAX_WIDTH），页头跟着同一个数走才是一条契约。
        """
        if self.heading_host is None:
            return
        viewport = self._scroll.viewport().width() if self._scroll is not None else 0
        available = viewport if viewport > 0 else max(0, self.width() - 30 - 28)
        self.heading_host.setFixedWidth(min(self.content_max_width, available))

#: 表单内容的最大阅读宽度（页头标题与滚动内容共用这一个宽度契约）。
#:
#: **只管宽窗**：默认窗口 800×560 下内容宽只有 542px（用不到它），窄窗更用不到
#: （``maximumWidth`` 只封顶、不撑宽，所以窄窗不会被它裁）。它约束的是超宽窗口——
#: 表单是一列"标签 + 右侧控件"，拉到上千像素后一行里的标签与控件隔着一整屏，眼睛
#: 读一行要横跨过去，控件也不再看得出属于哪一行。
#:
#: 取值实测过：把内容宽从 960 一路收到 700，「被迫改成竖排」的行数在十个域里**一个
#: 都没变**（``.scratch/settings-polish2/probe_width.py``）——800 只是让行变短，不会
#: 代价是换布局。例外是「菜单」域：布局编辑器要"编辑区 + 预览"两栏并排，自己在内容
#: 上声明 ``contentMaxWidth=1240``（本常量只做默认值）。
CONTENT_READING_MAX_WIDTH = 800

#: 侧栏宽度令牌（见 references/visual-system.md 的 Layout 表）：默认字体下的固定宽度。
#: 放大字体下按**内容**加宽（见 :class:`SettingsSidebarPane`），不缩字号、不裁文案。
SIDEBAR_MIN_WIDTH = 200

#: 侧栏导航图标与行高：图标按当前主题渲染一次、切主题时重画（见 :func:`refresh_settings_icons`）。
#: 行高 31：能力域 10→11（2026-10-21 新增「功能」域）后，34 在默认 800×560 窗口里装不下
#: 11 行（实测余量 −16px）；31 装得下且余量（17px）与 10 域 × 34 时（19px）相当——
#: 间距与行距一个都没动，只按新预算校准行高。
SIDEBAR_ICON_SIZE = 16

SIDEBAR_ROW_HEIGHT = 31

#: 项里的矢量图标请求：``(名字, 尺寸)``。侧栏导航行与快捷启动行都存这一格——列表项不是
#: 控件，没法走 ``themedIconRequest`` 动态属性，只能记在数据角色上。取 ``UserRole`` 之后的
#: 第一格：侧栏项此前不存任何数据，快捷启动项用 ``UserRole`` 存应用字典，都不碰这里。
THEMED_ICON_ROLE = int(Qt.ItemDataRole.UserRole) + 1

def settings_sidebar_item(host, label: str, icon_name: str) -> QListWidgetItem:
    """建一个侧栏导航项：图标按 ``host`` 当前的主题渲染，并把请求记在项上。

    记账是**为换主题准备的**：图标是画出来的位图，``ModernSettingsDialog`` 换主题只换
    QSS，位图不会自己变色。``refresh_settings_icons`` 按这一格重画，所以侧栏行不需要
    各自接线，新增一行也不会漏（见 ``context_menus.icons.THEMED_ICON_REQUEST``）。
    """
    item = QListWidgetItem(vector_widget_icon(host, icon_name, SIDEBAR_ICON_SIZE), label)
    item.setData(THEMED_ICON_ROLE, (str(icon_name), SIDEBAR_ICON_SIZE))
    item.setSizeHint(QSize(0, SIDEBAR_ROW_HEIGHT))
    return item

#: 「保存并退出」的保存时机说明（按钮 tooltip）。写的是**真的会发生的事**：
#: 直接关窗（X / Esc）走的是同一条保存闸门；两个音效开关改一下立刻写盘；写入失败时
#: 对话框会问「继续编辑 / 放弃未保存的改动并关闭」。
#:
#: 为什么是 tooltip 而不是「未保存」标记：表单控件自己持有草稿，全仓库没有「表单里的值
#: 与磁盘不一样」的可靠信号（``Config.has_local_changes`` 比的是 Config 内存与最后一次
#: 成功保存的基线，而编辑期间控件值根本不写进 Config；现有的「· 已修改」标记比的是
#: **出厂默认**，不是盘上现值）。没有真信号就不许伪造一个，于是把保存时机说明白。
SAVE_EXIT_TOOLTIP = (
    "写入设置并关闭窗口。直接关窗（X 或 Esc）同样会保存；"
    "「音效总开关」「点击音效」这类开关改一下就会立刻写盘；"
    "写入失败时会问你是继续编辑，还是放弃未保存的改动并关闭。"
)

def settings_save_exit_button(pane, on_click) -> QPushButton:
    """侧栏底部的「保存并退出」：软盘图标 + 保存时机说明 + 非默认钮。

    外观（图标名字、tooltip、焦点旗标）与接线集中在这里，对话框只留一行——设置窗的行数
    预算按文件约定校准（见 ``tests/test_architecture.py``），控件 chrome 归本模块。
    回车不触发本钮：它是命令而非「默认动作」，误触等于提前落盘并关窗。
    """
    button = QPushButton("保存并退出", pane)
    button.setObjectName("saveAndExit")
    button.setIcon(vector_widget_icon(button, "save", 16))
    button.setToolTip(SAVE_EXIT_TOOLTIP)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.clicked.connect(on_click)
    return button

def refresh_settings_icons(root) -> int:
    """按 ``root``（设置窗）当前的主题重画它里面已渲染过的矢量图标，返回重画枚数。

    **为什么需要这一步**：设置窗的图标是位图，描边色在渲染那一刻烘进像素；换主题时
    QSS 立刻重排、图标不会自己换色。渲染入口把请求记在**消费者**上（``context_menus.icons``），
    这里按同一个名字与尺寸重画一次——因此新增图标不用各自接线，也不会漏掉旧图标。

    三种消费者各自的重画方式：

    - **控件**（按钮、``SettingsMenuButton``…）：``setIcon`` 写回同一个控件（记录就挂在
      消费者自己身上，见 ``_remember_themed_icon``）；
    - **``QLineEdit``**：它没有 ``setIcon``，图标挂在左上角那个 action 上（设置窗里只有
      搜索框这一处，图标是它唯一的 action）；
    - **列表项**（侧栏导航行、快捷启动行）：项不是控件，请求记在 ``THEMED_ICON_ROLE`` 上。

    成本实测（本机，7 次中位，见 ``.scratch/settings-navfix/VERIFICATION.md`` §6）：一次
    调用约 16 ms = 全窗扫 3174 个控件的属性 5 ms + 重画 17 枚 8.5 ms + 侧栏/列表项约 3 ms；
    开窗因此 +24 ms（595 → 619 ms），切一次主题 +21 ms（349 → 370 ms）。不新增系统调用/
    网络/磁盘/线程。
    """
    redrawn = 0
    for host in [root, *root.findChildren(QWidget)]:
        request = host.property(THEMED_ICON_REQUEST)
        if not request:
            continue
        name, size = request
        icon = vector_widget_icon(host, str(name), int(size))
        setter = getattr(host, "setIcon", None)
        if callable(setter):
            setter(icon)
            redrawn += 1
        elif isinstance(host, QLineEdit) and host.actions():
            host.actions()[0].setIcon(icon)
            redrawn += 1
    for view in root.findChildren(QListWidget):
        for index in range(view.count()):
            item = view.item(index)
            request = item.data(THEMED_ICON_ROLE)
            if not request:
                continue
            name, size = request
            item.setIcon(vector_widget_icon(view, str(name), int(size)))
            redrawn += 1
    return redrawn

def sidebar_content_width(layout) -> int:
    """侧栏内容需要的净宽度（不含容器自己的外边距与边框）。

    为什么不能用 ``layout.minimumSize()``：搜索框与导航列表都是撑满列的控件，它们的
    ``sizeHint`` 是 Qt 默认的「十七个字符宽」（实测 269px），拿它当依据会把侧栏顶到
    290px——一条与内容无关的宽度。判据只看**不撑满**的控件（按钮 / 版本号这类按文案
    取宽的），它们才是放大字体下真正会被压到裁字的那几个。
    """
    needed = 0
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if widget is None or widget.isHidden():
            continue
        # 撑满列的控件（导航列表、搜索框）宽度由列决定，不参与"需要多宽"。
        if widget.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Expanding:
            continue
        needed = max(needed, widget.sizeHint().width())
    return needed

class SettingsSidebarPane(QFrame):
    """设置窗侧栏容器：宽度 = ``max(200, 内容所需)``，且**跟着字体走**。

    200px 是设计令牌（``SIDEBAR_MIN_WIDTH``），但按钮文案在放大字体下会长过它：实测
    1.5 倍字体（20px）时侧栏按钮（「重置本宠设置…」）的 ``sizeHint`` 要 186px，而
    200px 的侧栏内宽只有 175px——文字被省略号吃掉。宽度因此按内容算，默认字体下恒为
    200（逐像素不变）。

    **为什么盯事件而不是只算一次**：字号可能在构造之后才变大（系统/无障碍放大字体、
    截图脚本的 ``--font-scale``）。逐控件 ``setFont`` 不会给本容器发 FontChange，但会让
    父布局收到 ``LayoutRequest``；子控件换了样式表同理（``StyleChange``）。这几类事件任一
    到达就重排一次重算——重算是幂等的，宽度没变时什么都不做，不会自激。

    **重算必须推到下一拍事件循环**：``QDialog.setStyleSheet`` 会在样式重算过程中把
    ``StyleChange`` 派发给每个子控件，在那一刻改自己的固定宽度会重入 Qt 的样式/布局失效
    流程——本机实测直接 **access violation**（``_apply_selected_theme`` → ``setStyleSheet``，
    ``tests/test_settings_reset_defaults.py`` 与 ``test_settings_sidebar_and_chrome.py``
    都能复现）。推到下一拍既避开重入，语义也够用：宽度只在字号与布局落定之后才需要跟着变。
    定时器挂在容器自己身上（child timer），容器销毁时一并销毁，不会回调到已析构的对象。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sidebarPane")
        self.setFixedWidth(SIDEBAR_MIN_WIDTH)
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(0)
        self._sync_timer.timeout.connect(self._sync_width)

    def event(self, event) -> bool:  # noqa: N802 - Qt API
        if event.type() in (
            QEvent.Type.LayoutRequest,
            QEvent.Type.StyleChange,
            QEvent.Type.FontChange,
            QEvent.Type.Show,
        ):
            self._schedule_sync()
        return super().event(event)

    def _schedule_sync(self) -> None:
        if not self._sync_timer.isActive():
            self._sync_timer.start()

    def _sync_width(self) -> None:
        layout = self.layout()
        if layout is None:
            return
        margins = layout.contentsMargins()
        # 内容之外还有两笔固定开销：布局的左右外边距（不进 ``contentsRect``），以及容器
        # 自己的边框（QSS 里 ``QFrame#sidebarPane`` 有一条 1px 右边框，实测 200px 的侧栏
        # 内容区只有 175px）。边框按「宽度 − 内容区宽度」量出来，不把 1px 写成字面量。
        border = max(0, self.width() - self.contentsRect().width())
        width = max(
            SIDEBAR_MIN_WIDTH,
            sidebar_content_width(layout) + margins.left() + margins.right() + border,
        )
        if width != self.maximumWidth():
            self.setFixedWidth(width)
