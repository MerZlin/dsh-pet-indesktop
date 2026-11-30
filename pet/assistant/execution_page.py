# -*- coding: utf-8 -*-
"""「对话偏好」整页（设置页重构 B2）：三组、七行、改完即写。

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

2026-11-26（两个界面偏好）：`窗口与任务` 组尾部新增两行——「工具步骤显示几行」（三档密度，
`ui_prefs.STEP_DENSITY_*`）与「这一轮还在跑时按回车」（排队 / 立即插话，`ui_prefs.BUSY_SEND_*`）。
两行都是下拉，都走 `save_local_values` 这条既有写盘路径，**出厂值不变**（标准 8 行、排队）；
下拉项的标签与档位表逐位对齐，行数只从 `STEP_DENSITY_LINES` 拼，不在这里写第二份数字。
   所以 `textChanged` 只重启一枚单发定时器（`PERSONA_COMMIT_MS`），失焦立刻提交，
   `commit_persona()` 是唯一出口（用户停手 / 离开触发；测试直接调它，不靠 sleep）。

只读事实那一行（`EXEC_SCHEDULER_DESC`）没有行标题：规格 §1.3 的表格里它那一格写的是
「（同组只读事实一行）」，逐字文案只有说明那一句，而 `settings_copy` 本批冻结、不许新增
字面量。于是这一行的标题留空、标题标签收起，整句话按说明那一档字号显示（`INK_3` 12px），
读屏名取这一句本身——不为了凑一个标题去编第二句中文。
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

from .persona import PERSONA_MAX_CHARS
from .settings_copy import (
    EXEC_BUSY_SEND_DESC,
    EXEC_BUSY_SEND_ITEMS,
    EXEC_BUSY_SEND_TITLE,
    EXEC_CLOSE_DESC,
    EXEC_CLOSE_ITEMS,
    EXEC_CLOSE_TITLE,
    EXEC_GROUP_PERSONA,
    EXEC_GROUP_WEB,
    EXEC_GROUP_WINDOW,
    EXEC_PERSONA_DESC,
    EXEC_PERSONA_TITLE,
    EXEC_SCHEDULER_DESC,
    EXEC_SCHEDULER_OPEN,
    EXEC_STEP_DENSITY_DESC,
    EXEC_STEP_DENSITY_ITEM,
    EXEC_STEP_DENSITY_ITEMS,
    EXEC_STEP_DENSITY_TITLE,
)
from . import theme
from . import ui_prefs
from .settings_rows import SettingsGroup, SettingsPage, SettingsRow
from .settings_sections import WebSearchSettings, save_local_values
from .settings_visual import SettingsCombo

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
    """人设输入框：失焦就提交（不等那枚 600ms 定时器）。"""

    commit_requested = Signal()

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        super().focusOutEvent(event)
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

        close_row = SettingsRow(EXEC_CLOSE_TITLE, EXEC_CLOSE_DESC, control=close)
        # P2 附项 A-①：这一行右端一枚真入口（不再只写"去右键菜单里找"）。
        open_scheduler = QPushButton(EXEC_SCHEDULER_OPEN)
        open_scheduler.setObjectName("assistantOpenScheduler")
        open_scheduler.setAutoDefault(False)
        open_scheduler.setCursor(Qt.CursorShape.PointingHandCursor)
        if callable(on_open_scheduler):
            open_scheduler.clicked.connect(lambda _checked=False: on_open_scheduler())
        else:
            open_scheduler.setEnabled(False)
            open_scheduler.setToolTip("这个窗口没有接上定时任务面板")
        fact_row = SettingsRow("", EXEC_SCHEDULER_DESC, action=open_scheduler)
        fact_row.title_label.hide()          # 见模块文档最后一段：这一行没有行标题
        fact_row.setAccessibleName(EXEC_SCHEDULER_DESC)
        persona_row = SettingsRow(EXEC_PERSONA_TITLE, EXEC_PERSONA_DESC, control=persona)

        # 两枚界面偏好下拉（`ui_prefs`）。`data` = 这一项的真实取值，于是"选中的项"与"存着
        # 的值"是同一个东西——不需要第二层状态机（与上面那个关窗下拉同一条做法）。
        density = SettingsCombo()
        density.setObjectName("assistantStepDensity")
        density.setAccessibleName(EXEC_STEP_DENSITY_TITLE)
        density.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        for mode in ui_prefs.STEP_DENSITY_MODES:
            # 档位 → 标签**按键查表**（`EXEC_STEP_DENSITY_ITEMS`），不按位置 zip：漏一条
            # 标签会在这里 KeyError（构造期就炸），重排档位也不会让标签错位。行数从档位表
            # 拼（`EXEC_STEP_DENSITY_ITEM`）：标签里那"8 行"与卡片真正留的几行是同一个数字。
            density.addItem(
                EXEC_STEP_DENSITY_ITEM.format(
                    EXEC_STEP_DENSITY_ITEMS[mode], ui_prefs.STEP_DENSITY_LINES[mode]), mode)
        density_row = SettingsRow(EXEC_STEP_DENSITY_TITLE, EXEC_STEP_DENSITY_DESC,
                                  control=density)

        busy = SettingsCombo()
        busy.setObjectName("assistantBusySend")
        busy.setAccessibleName(EXEC_BUSY_SEND_TITLE)
        busy.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        for mode in ui_prefs.BUSY_SEND_MODES:
            busy.addItem(EXEC_BUSY_SEND_ITEMS[mode], mode)
        busy_row = SettingsRow(EXEC_BUSY_SEND_TITLE, EXEC_BUSY_SEND_DESC, control=busy)

        groups = (
            SettingsGroup(EXEC_GROUP_WEB, web_search.rows()),
            # 两行偏好在只读事实那一行**之后**：那一条讲的是定时任务（与关窗无关的事），
            # 用户改完关窗行为顺手看到的两条选择排在同一组尾巴上。
            SettingsGroup(EXEC_GROUP_WINDOW, (close_row, fact_row, density_row, busy_row)),
            SettingsGroup(EXEC_GROUP_PERSONA, (persona_row,)),
        )
        note = QLabel("")
        note.setObjectName("assistant-settings-help")
        note.setWordWrap(True)
        note.hide()

        super().__init__(groups, footer=note, parent=parent)

        self.config = config
        self.web_search = web_search
        self.close_combo = close
        self.density_combo = density
        self.busy_combo = busy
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
        persona.commit_requested.connect(self.commit_persona)
        close.activated.connect(self._on_close_activated)
        density.activated.connect(lambda _index: self._on_pref_activated(
            density, ui_prefs.STEP_DENSITY_KEY, ui_prefs.step_density))
        busy.activated.connect(lambda _index: self._on_pref_activated(
            busy, ui_prefs.BUSY_SEND_KEY, ui_prefs.busy_send_mode))
        web_search.save_succeeded.connect(self._on_written)
        web_search.save_failed.connect(self._on_failed)
        if config is None:
            close.setEnabled(False)
            density.setEnabled(False)
            busy.setEnabled(False)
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
        keep = bool(self.config.get("assistant_keep_running_on_close", False))
        index = self.close_combo.findData(keep)
        if index >= 0:
            self.close_combo.setCurrentIndex(index)
        # 两个界面偏好：回显的是**读函数**给出的那一档（脏值 / 未设置都会落到出厂档），
        # 所以下拉里选中项与卡片/输入区真正用的那一档永远是同一档。
        for combo, current in ((self.density_combo, ui_prefs.step_density(self.config)),
                               (self.busy_combo, ui_prefs.busy_send_mode(self.config))):
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)
        if self.persona_edit.hasFocus() or self._persona_timer.isActive():
            return
        stored = _normalized_persona(self.config.get("assistant_persona", ""))
        if stored != self.persona_edit.toPlainText():
            blocking = self.persona_edit.blockSignals(True)
            self.persona_edit.setPlainText(stored)
            self.persona_edit.blockSignals(blocking)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        """切回本页时重读一次（别的入口可能在这期间改过配置）。"""
        super().showEvent(event)
        self.refresh()

    # ------------------------------------------------------------------ 写
    def _restart_persona_timer(self) -> None:
        """打了一个字：把落盘再往后推一个 `PERSONA_COMMIT_MS`（停手才写）。"""
        self._persona_timer.start()

    def _on_pref_activated(self, combo, key: str, read) -> None:
        """两枚界面偏好下拉的共同写入口：换项即写，值没变就什么都不做。

        `read(config)` 是"这个键现在的真实取值"（`ui_prefs` 的读函数）。拿它比对是为了
        "没变不写盘、不报已保存"——与「关闭助手窗口后」那一行同一条口径；也正因为读的是
        读函数而不是 `config.get`，脏值（手改成未知档）在一次"选回标准"之后会被真正写成
        标准，而不是被当成"没变"卡住。
        """
        if self.config is None:
            return
        value = str(combo.currentData() or "")
        if not value or value == read(self.config):
            return
        self._finish(save_local_values(self.config, {key: value}))

    def _on_close_activated(self, index: int) -> None:
        if self.config is None or index < 0:
            return
        value = bool(self.close_combo.itemData(index))
        if value == bool(self.config.get("assistant_keep_running_on_close", False)):
            return                                    # 没变：不写盘、不报"已保存"
        self._finish(save_local_values(self.config, {"assistant_keep_running_on_close": value}))

    def commit_persona(self) -> bool:
        """把人设当场落盘（失焦 / 停手 / 测试显式调）。返回是否写成功。"""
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
        self.note.clear()
        self.note.hide()
        self.saved.emit()

    def _on_failed(self, error: str) -> None:
        self.note.setText(str(error))
        self.note.show()
