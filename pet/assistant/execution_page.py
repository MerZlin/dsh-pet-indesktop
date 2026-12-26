# -*- coding: utf-8 -*-
"""「对话偏好」整页（设置页重构 B2）：三组、六行、改完即写。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §1.3（逐字文案）、
§2.1 第 13 条（删「保存偏好」）、§2.2 第 15/16 条（搜索设置处置）、§5 B2。

四条口径：

1. **行结构只有一套**：三组都用 `settings_rows.SettingsPage/SettingsGroup/SettingsRow` 造，
   本页不 `card()`、不自己摆 QVBoxLayout、不画分隔线。文案一个中文字符都不写在这里，全部
   取自 `settings_copy`（那是四页逐字文案的唯一出处）。
2. **没有保存按钮**（§1.0 第 4 条）：每改一个控件就当场写。成功由 `saved` 信号交给宿主的
   `SaveNotice` 给回执，失败写进页脚那一行（`note`），且**不发**成功信号。
3. **写盘路径都是既有的，不新造写者**：联网两行走 `WebSearchSettings` →
   `search_enable.save_web_search`；关窗行为与人设走 `settings_sections.save_local_values`
   （`config.set` + 落盘，失败时回滚写意图）。两个入口写的是同一份 `Config`，本页不碰
   任何存储细节。
4. **人设是文本框，落盘落在"停下来"那一刻**：每敲一个键写一次配置文件是拿磁盘换即时感。
   所以 `textChanged` 只重启一枚单发定时器（`PERSONA_COMMIT_MS`），失焦立刻提交，
   `commit_persona()` 是唯一出口（用户停手 / 离开触发；测试直接调它，不靠 sleep）。

2026-11-30（设置瘦身第一批）：「工具步骤显示几行」那一行**删掉**了——三档与设置项都不
再是产品面：折叠行数固定 4 行（`ui_prefs.STEP_LINES`），卡片也不再读那个键。同批删掉相邻
的「这一轮还在跑时按回车」（Enter 恒排队、`Ctrl+Enter` 恒插话是口径不是选项）。

只读事实那一行（`EXEC_SCHEDULER_DESC`）没有行标题：规格 §1.3 的表格里它那一格写的是
「（同组只读事实一行）」，逐字文案只有说明那一句。于是这一行的标题留空、标题标签收起，
整句话按说明那一档字号显示（`INK_3` 12px），读屏名取这一句本身——不为了凑一个标题去编
第二句中文。

2026-12-16（UI 专项 S 批次）：人设输入框 Tab 离开输入框（不写入制表符）；中文候选组合
期间不启动落盘计时器、`commit_persona()` 也不写预编辑文本，候选上屏/失焦后按既有路径落盘。

2026-12-15（UI 专项 S2）：本页只做两件事——`settings_copy` 里的说明按“结果在前”改写，
行状态按真实依赖先列不可用条件（`_sync_copy`）：联网依赖「允许助手动手」、来源依赖
联网搜索开关、旧执行方式下关闭窗口的「继续跑完」不生效且目标续作开关锁住、没有宿主时
定时任务入口禁用并说明条件。行结构、控件对象名、配置键和默认值一个都不变；写盘仍走
`WebSearchSettings` / `save_local_values` 两个既有入口。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFocusEvent
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
)

from .goal_switch import KEY as GOAL_AUTOCONTINUE_KEY
from .goal_switch import enabled as goal_autocontinue_enabled
from . import harness_session
from . import turn as turn_mod
from .persona import PERSONA_MAX_CHARS
from .search_enable import web_search_config
from .settings_copy import (
    EXEC_AUTO_GOAL_DESC,
    EXEC_AUTO_GOAL_TITLE,
    EXEC_AUTO_GOAL_UNSUPPORTED,
    EXEC_CLOSE_DESC,
    EXEC_CLOSE_ITEMS,
    EXEC_CLOSE_LEGACY_UNAVAILABLE,
    EXEC_CLOSE_TITLE,
    EXEC_GROUP_PERSONA,
    EXEC_GROUP_WEB,
    EXEC_GROUP_WINDOW,
    EXEC_PERSONA_DESC,
    EXEC_PERSONA_TITLE,
    EXEC_SCHEDULER_DESC,
    EXEC_SCHEDULER_OPEN,
    EXEC_SCHEDULER_UNAVAILABLE,
    EXEC_SEARCH_SOURCE_DESC,
    EXEC_SEARCH_SOURCE_DISABLED,
    EXEC_WEB_DESC,
    EXEC_WEB_UNAVAILABLE,
)
from . import theme
from .settings_rows import SettingsGroup, SettingsPage, SettingsRow
from .settings_sections import WebSearchSettings, save_local_values
from .settings_visual import SettingsCombo, SettingsToggle

#: 人设输入框的高度（规格 §1.3 组 3：多行文本 92px）。
PERSONA_HEIGHT = 92
#: 停手多久之后把人设落盘。600ms 是"打字节奏里的一次换行"级别：连续打字期间不写盘，
#: 停一下就写；失焦不等它（见 `_PersonaEdit.focusOutEvent`）。
PERSONA_COMMIT_MS = 600


def _normalized_persona(text) -> str:
    """与抽屉同一条归一化：`strip()` 再截到 `PERSONA_MAX_CHARS`。

    先截一次是为了"写下去的就是画面上那份"：`Config.set` 自己也会截，但那是第二道，
    知道这件事的人不该只有它。
    """
    return str(text or "").strip()[:PERSONA_MAX_CHARS]


class _PersonaEdit(QPlainTextEdit):
    """人设输入框：失焦就提交；中文候选组合期间不把预编辑当正文。"""

    commit_requested = Signal()
    composition_ended = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._ime_composing = False
        # Tab 离开输入框（键盘优先），不把制表符写进人设正文。
        self.setTabChangesFocus(True)

    def composing(self) -> bool:
        return bool(self._ime_composing)

    def inputMethodEvent(self, event) -> None:  # noqa: N802 - Qt API
        was = self._ime_composing
        super().inputMethodEvent(event)
        self._ime_composing = bool(str(event.preeditString() or ""))
        if was and not self._ime_composing:
            self.composition_ended.emit()

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        super().focusOutEvent(event)
        self._ime_composing = False
        self.commit_requested.emit()


class _GrowWithText(QObject):
    """让行跟着**自己的宽度**长高：说明折行时不许裁字。

    `SettingsRow` 出厂是 `Preferred × Fixed` 纵向策略——高度取 `sizeHint()`，而换行
    QLabel 的 `sizeHint()` 是在它自己偏好的宽度（约 240px）下算出来的。列一窄，说明从
    两行折成四行，行高却还是按两三行给，文字就被下一行和组底裁掉（实测：列宽 120px 时
    说明需要 73px，实际只给了 43px）。行原语本批冻结，所以补在页面这一层：宽度一变就把
    "这个宽度下真正需要的高度"写回 `minimumHeight`，布局因此不许把它压回去。
    """

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Resize:
            needed = watched.heightForWidth(watched.width())
            # 行原语自己的地板（48）不能被这里压下去：这一层只会把它往上抬
            needed = max(theme.SETTINGS_ROW_MIN_H, needed)
            if watched.minimumHeight() != needed:
                watched.setMinimumHeight(needed)
        return False


class ExecutionPage(SettingsPage):
    """「对话偏好」页：`联网` / `窗口与任务` / `人设` 三组。

    `web_search` 是本页那一节的控制器：宿主与 `problem_notice` 都按这个名字读它（换页时
    重读配置、自动打开联网搜索之后刷新开关），所以它是本页的公开部件，不是内部细节。
    """

    #: 有一行写成功了（宿主接 `SaveNotice`，与「模型」页那条 `saved` 同一条回执）。
    saved = Signal()
    #: 自动续作开关 off→on（写盘成功之后）：宿主据此让目标控制器按引擎当前事实
    #: 重读等着的目标。只是事件，不在这里发起任何回合。
    goal_autocontinue_resumed = Signal()

    def __init__(self, config, parent=None, *, on_open_scheduler=None) -> None:
        web_search = WebSearchSettings(config)
        close = SettingsCombo()
        close.setObjectName("assistantKeepRunningOnClose")
        close.setAccessibleName(EXEC_CLOSE_TITLE)
        # 同 `WebSearchSettings`：`Ignored` 横向策略在行布局里会被压成 0 宽，这一列要的是
        # "按最长项算出的固定宽"。
        close.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        for index, label in enumerate(EXEC_CLOSE_ITEMS):
            # data = 这个键的真实取值（`assistant_keep_running_on_close` 是布尔），
            # 于是"选中的项"与"存着的值"是同一个东西，不需要第二层状态机。
            close.addItem(label, bool(index))
        persona = _PersonaEdit()
        # 复用抽屉那枚输入框的 objectName：`assistant_styles.qss` 已经有一条它的样式
        # （白底、1px 边、12px 字）。B7 收口前不在这里写第二份样式表。
        persona.setObjectName("assistantPersona")
        persona.setFixedHeight(PERSONA_HEIGHT)
        persona.setFrameShape(QFrame.Shape.NoFrame)
        persona.setAccessibleName(EXEC_PERSONA_TITLE)

        web_rows = web_search.rows()
        close_row = SettingsRow(EXEC_CLOSE_TITLE, EXEC_CLOSE_DESC, control=close)
        automatic = SettingsToggle()
        automatic.setAccessibleName(EXEC_AUTO_GOAL_TITLE)
        automatic_row = SettingsRow(EXEC_AUTO_GOAL_TITLE, EXEC_AUTO_GOAL_DESC, control=automatic)
        # P2 附项 A-①：这一行右端一枚真入口（不再只写"去右键菜单里找"）。
        open_scheduler = QPushButton(EXEC_SCHEDULER_OPEN)
        open_scheduler.setObjectName("assistantOpenScheduler")
        open_scheduler.setAutoDefault(False)
        open_scheduler.setCursor(Qt.CursorShape.PointingHandCursor)
        if callable(on_open_scheduler):
            open_scheduler.clicked.connect(lambda _checked=False: on_open_scheduler())
        else:
            open_scheduler.setEnabled(False)
            open_scheduler.setToolTip(EXEC_SCHEDULER_UNAVAILABLE)
            open_scheduler.setAccessibleDescription(EXEC_SCHEDULER_UNAVAILABLE)
        fact_row = SettingsRow("", EXEC_SCHEDULER_DESC, action=open_scheduler)
        fact_row.title_label.hide()          # 见模块文档最后一段：这一行没有行标题
        fact_row.setAccessibleName(EXEC_SCHEDULER_DESC)
        persona_row = SettingsRow(EXEC_PERSONA_TITLE, EXEC_PERSONA_DESC, control=persona)

        groups = (
            SettingsGroup(EXEC_GROUP_WEB, web_rows),
            # 这一行偏好在只读事实那一行**之后**：那一条讲的是定时任务（与关窗无关的事），
            # 用户改完关窗行为顺手看到的那条选择排在同一个组的尾巴上。
            # 2026-11-30：「工具步骤显示几行」那一行删除——折叠行数是产品固定值
            # （`ui_prefs.STEP_LINES`）。
            SettingsGroup(EXEC_GROUP_WINDOW, (close_row, fact_row, automatic_row)),
            SettingsGroup(EXEC_GROUP_PERSONA, (persona_row,)),
        )
        note = QLabel("")
        note.setObjectName("assistant-settings-help")
        note.setWordWrap(True)
        note.hide()

        super().__init__(groups, footer=note, parent=parent)

        self.config = config
        self.web_search = web_search
        self.web_row, self.search_source_row = web_rows
        self.close_combo = close
        self.close_row = close_row
        self.goal_autocontinue_toggle = automatic
        # 这一行的说明会在旧执行方式下改口（见 `refresh`）：留住行本身才换得掉。
        self.automatic_row = automatic_row
        self.scheduler_row = fact_row
        self.persona_row = persona_row
        automatic.clicked.connect(self._on_autocontinue_clicked)
        self.persona_edit = persona
        self.note = note
        self.web_search.setParent(self)

        self._persona_timer = QTimer(self, singleShot=True, interval=PERSONA_COMMIT_MS)
        self._persona_timer.timeout.connect(self.commit_persona)
        self._grow = _GrowWithText(self)
        for group in self.groups:
            for row in group.rows:
                row.installEventFilter(self._grow)
        persona.textChanged.connect(self._restart_persona_timer)
        persona.composition_ended.connect(self._restart_persona_timer)
        persona.commit_requested.connect(self.commit_persona)
        close.activated.connect(self._on_close_activated)
        web_search.save_succeeded.connect(self._on_written)
        web_search.save_failed.connect(self._on_failed)
        web_search._web_search_enabled.toggled.connect(lambda _checked: self._sync_copy())
        if config is None:
            close.setEnabled(False)
            automatic.setEnabled(False)
            persona.setEnabled(False)
        self.refresh()

    # ------------------------------------------------------------------ 读
    def refresh(self) -> None:
        """按配置重读三个控件（进页、以及写完之后）。

        正在编辑的人设控件**不覆盖**：光标在里面或定时器还等着落盘时，配置里那一份本来就
        是旧值，回填等于把用户刚打的字吞掉。
        """
        self.web_search.refresh_web_search()
        if self.config is None:
            return
        self._sync_copy()
        self._sync_autocontinue()
        keep = bool(self.config.get("assistant_keep_running_on_close", False))
        index = self.close_combo.findData(keep)
        if index >= 0:
            self.close_combo.setCurrentIndex(index)
        if self.persona_edit.hasFocus() or self._persona_timer.isActive():
            return
        stored = _normalized_persona(self.config.get("assistant_persona", ""))
        if stored != self.persona_edit.toPlainText():
            blocking = self.persona_edit.blockSignals(True)
            self.persona_edit.setPlainText(stored)
            self.persona_edit.blockSignals(blocking)

    def _set_row_copy(self, row, text: str) -> None:
        """只换一行的说明文字与读屏描述，并按新文案高度当场重算行几何。"""
        if row.description_text == text:
            return
        row.description_text = text
        row.desc_label.setText(text)
        row.setAccessibleDescription(text)
        for widget in (row.control, row.action):
            if widget is not None:
                widget.setAccessibleDescription(text)
        row.sync_height()

    def _sync_copy(self) -> None:
        """按当前配置刷新本页说明：结果在前，不可用时条件句排在效果说明之前。"""
        if self.config is None:
            return
        tools_on = turn_mod.capability_facts(self.config).tools
        self._set_row_copy(
            self.web_row,
            EXEC_WEB_DESC if tools_on else EXEC_WEB_UNAVAILABLE + "\n" + EXEC_WEB_DESC,
        )
        enabled = bool(web_search_config(self.config).get("enabled", False))
        self._set_row_copy(
            self.search_source_row,
            EXEC_SEARCH_SOURCE_DESC if enabled
            else EXEC_SEARCH_SOURCE_DISABLED + "\n" + EXEC_SEARCH_SOURCE_DESC,
        )
        self._set_row_copy(
            self.close_row,
            EXEC_CLOSE_DESC if self.autocontinue_supported()
            else EXEC_CLOSE_LEGACY_UNAVAILABLE + "\n" + EXEC_CLOSE_DESC,
        )

    def autocontinue_supported(self) -> bool:
        """这一轮的引擎**有没有**自动续作那条执行链（只有内置引擎有）。"""
        if self.config is None:
            return False
        return harness_session.engine_mode(self.config) != harness_session.ENGINE_OFF

    def _sync_autocontinue(self) -> None:
        """开关只在**真能续作**的执行方式下可拨；否则锁住，并把原因写在那一行上。

        改前（审计榜第 7 条）：旧引擎下这一行照常可拨，拨完状态行报「已保存」，而它背后
        没有任何执行链——用户反复调也调不出一次续作。锁住 + 写明条件，是这一行唯一诚实的
        样子；不隐藏是因为"为什么没有"也该看得见。
        """
        supported = self.autocontinue_supported()
        base = EXEC_AUTO_GOAL_DESC
        self.goal_autocontinue_toggle.setChecked(goal_autocontinue_enabled(self.config))
        self.goal_autocontinue_toggle.setEnabled(supported)
        if supported:
            self.goal_autocontinue_toggle.setToolTip("")
            self.goal_autocontinue_toggle.setAccessibleDescription(base)
            self._set_row_copy(self.automatic_row, base)
            return
        # 不可用先列条件：旧执行方式的条件句在前，预算与续作说明在后（审计 P2-03）。
        note = EXEC_AUTO_GOAL_UNSUPPORTED + "\n" + base
        self.goal_autocontinue_toggle.setToolTip(EXEC_AUTO_GOAL_UNSUPPORTED)
        self.goal_autocontinue_toggle.setAccessibleDescription(EXEC_AUTO_GOAL_UNSUPPORTED)
        self._set_row_copy(self.automatic_row, note)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        """切回本页时重读一次（别的入口可能在这期间改过配置）。"""
        super().showEvent(event)
        self.refresh()

    # ------------------------------------------------------------------ 写
    def _restart_persona_timer(self) -> None:
        """打了一个字：把落盘再往后推一个 `PERSONA_COMMIT_MS`（停手才写）。

        中文候选组合中不启动落盘计时器：预编辑还不是正文，停手落盘会把半句拼音
        或上一段文字提前写盘。
        """
        if self.persona_edit.composing():
            self._persona_timer.stop()
            return
        self._persona_timer.start()

    def _on_autocontinue_clicked(self, value: bool) -> None:
        was = goal_autocontinue_enabled(self.config)
        if not self._finish(save_local_values(self.config, {GOAL_AUTOCONTINUE_KEY: value})):
            self.refresh()
            return
        if value and not was:
            # off→on 是一次既有事件：控制器按引擎当前事实重读等着的目标（见宿主接线）。
            self.goal_autocontinue_resumed.emit()

    def _on_close_activated(self, index: int) -> None:
        if self.config is None or index < 0:
            return
        value = bool(self.close_combo.itemData(index))
        if value == bool(self.config.get("assistant_keep_running_on_close", False)):
            return                                    # 没变：不写盘、不报"已保存"
        self._finish(save_local_values(self.config, {"assistant_keep_running_on_close": value}))

    def commit_persona(self) -> bool:
        """把人设当场落盘（失焦 / 停手 / 测试显式调）。返回是否写成功。"""
        if self.persona_edit.composing():
            self._persona_timer.stop()
            return False
        self._persona_timer.stop()
        if self.config is None:
            return False
        text = _normalized_persona(self.persona_edit.toPlainText())
        if text == _normalized_persona(self.config.get("assistant_persona", "")):
            return True                               # 没变：同上，不写盘不报成功
        return self._finish(save_local_values(self.config, {"assistant_persona": text}))

    def _finish(self, error: str) -> bool:
        """写盘收口：失败写在页脚并**不发**成功信号；成功发 `saved`。"""
        if error:
            self._on_failed(error)
            return False
        self._on_written()
        return True

    def _on_written(self) -> None:
        """一次写成功：收起失败说明、发 `saved`（宿主那一枚 `SaveNotice` 就是它点亮）。

        联网那两行的 `save_succeeded` 另有一条老线直连宿主的 `save_notice`
        （`settings_host.ai_window()`，B2 之前就有的）。两条线落在同一个 `QLabel` 上、
        同一次事件循环里，回执因此仍然只出现一次；这里不去拆那条老线：它是"这一节自己
        能报成功"的唯一入口，拆掉要改一个本批冻结的宿主。
        """
        self._sync_copy()
        self.note.clear()
        self.note.hide()
        self.saved.emit()

    def _on_failed(self, error: str) -> None:
        self._sync_copy()
        self.note.setText(str(error))
        self.note.show()
