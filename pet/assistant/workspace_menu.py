# -*- coding: utf-8 -*-
"""顶栏工作区选择器：一个输入框（回车生效）+ 一个「选择…」（选完立即生效）。

2026-11-24 用户口径（原话）：「什么选择目录、使用这个目录意思太相近了，目录好像也
不能手动来选」。原来两个按钮分段做了同一件事——「选择目录…」只把路径回填进输入框，
用户还得再点「使用这个目录」才真的换成——一次切换要两步、而且两句都像"确定"。

现在只有**一个**提交路径：输入框里回车，或点「选择…」选完立刻生效。
手输本来就支持（`returnPressed` → `_apply`），保留并在占位文案里说出来。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton,
    QVBoxLayout, QWidget, QWidgetAction,
)

from . import human_error, theme
from .ai_settings_client import AiSettingsClient, Draft, PAGE_EXECUTION
from .harness_config import workspace_display_path
from .workspace_registry import workspace_after_path_edit


def model_pill_display(panel, fallback=""):
    """模型药丸的（是否已配置, 显示文案, 悬停/朗读文案）。"""
    configured = str(getattr(panel, "_model_name", "") or "")
    model = configured or fallback or "选择模型"
    effort = getattr(panel, "_reasoning_effort_label", "")
    summary = getattr(panel, "_model_status_text", "") or ""
    rest = summary[len(model):] if summary.startswith(model) else ""
    base = f"{model} · {effort}" if effort else model
    display = f"{base}{rest}" if rest else base
    accessible = (f"模型：{model} · {effort}（点击切换）" if effort
                  else f"模型：{model}（点击切换）")
    return bool(configured), display, accessible


def set_model_pill_tooltip(button, configured, accessible):
    """空模型时保留 `status_facts` 的「尚未配置模型」诊断，不让 fit 覆盖掉。"""
    if configured:
        button.setToolTip(accessible)
        return
    button.setToolTip(str(button.toolTip() or "").strip() or "尚未配置模型")


def model_pill_suffix(text):
    head = str(text or "").split(" · ", 1)[0]
    if "-" not in head:
        return ""
    return "-".join(head.split("-")[-2:])


class _HeaderFit(QObject):
    """Keep the original readings across resizes. The title gets all spare space."""

    def __init__(self, panel, header):
        super().__init__(header)
        self.panel = panel
        self.title = panel.title_label
        self.workspace = panel.workspace_button
        self.names = None
        header.installEventFilter(self)

    @property
    def model(self):
        return self.panel.status_label

    def refresh(self, workspace):
        configured, display, accessible = model_pill_display(self.panel, self.model.text())
        self.model.setText(display)
        set_model_pill_tooltip(self.model, configured, accessible)
        self.model.setAccessibleName(accessible)
        self.names = (workspace, display)
        self.fit()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            self.fit()
        return False

    @staticmethod
    def _padding(button):
        return button.sizeHint().width() - button.fontMetrics().horizontalAdvance(button.text())

    def fit(self):
        if self.names is None or not self.parent().isVisible():
            return
        row = self.parent().layout()
        left, _, right, _ = row.getContentsMargins()
        available = self.parent().width() - left - right
        for index in range(row.count()):
            item = row.itemAt(index)
            if item.isEmpty() or item.widget() is self.title:
                continue
            available -= row.spacing()
            if item.widget() not in (self.workspace, self.model):
                available -= item.sizeHint().width()
        workspace, model = self.names
        wp = self._padding(self.workspace) if workspace else 0
        mp = self._padding(self.model)
        wf = self.workspace.fontMetrics()
        mf = self.model.fontMetrics()
        # chrome.fit_header_title 在槽内留 2px，Qt 截断时也要给字形取整留余量。
        tf = self.title.fontMetrics()
        title_min = tf.horizontalAdvance('会话…') + 2
        budget = available - title_min
        from .model_switcher import MODEL_PILL_MAX_WIDTH
        model_width = min(MODEL_PILL_MAX_WIDTH, mp + mf.horizontalAdvance(model) + 2)
        raster_slack = 2 if self.workspace.devicePixelRatioF() > 1.0 else 0
        workspace_width = max(0, min(wp + wf.horizontalAdvance(workspace) + raster_slack,
                                     budget, 240))
        for button, text, width, padding in (
                (self.workspace, workspace, workspace_width, wp),
                (self.model, model, model_width, mp)):
            if not text:
                continue
            metrics = button.fontMetrics()
            limit = max(0, width - padding)
            shown = metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, limit)
            if shown != text:
                # 等字符数的中段省略在等宽字体下容易丢掉型号后缀。
                if button is self.model and model_pill_suffix(text):
                    suffix = model_pill_suffix(text)
                    head_text, _, tail_text = text.rpartition(suffix)
                    remaining = limit - metrics.horizontalAdvance(suffix + tail_text)
                    if head_text and remaining >= metrics.horizontalAdvance(head_text[:3] + '…'):
                        shown = (metrics.elidedText(head_text, Qt.TextElideMode.ElideRight,
                                                    remaining) + suffix + tail_text)
                elif button is self.workspace and text.startswith('工作区 '):
                    shown = metrics.elidedText(text, Qt.TextElideMode.ElideLeft, limit)
                    if limit >= metrics.horizontalAdvance('工作区…目录'):
                        shown = '工作区' + metrics.elidedText(
                            text[4:], Qt.TextElideMode.ElideLeft, limit - metrics.horizontalAdvance('工作区'))
            # 瞬态窄预算会把 limit 压到 0：保留上一版文案，否则下一次 _padding 会把
            # 空串的最小宽度当成内边距，按钮从此一直画不出字。
            if shown or not text:
                if button.text() != shown:
                    button.setText(shown)
            if button.maximumWidth() != width:
                button.setFixedWidth(width)


class WorkspaceMenu(QMenu):
    save_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("assistant-workspace-menu")
        holder = QWidget(self)
        holder.setObjectName("assistant-more-workspace")
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(8)
        caption = QLabel("工作目录", holder)
        caption.setObjectName("assistant-more-caption")
        caption.setFont(theme.sans_font(theme.AUX_PX))
        layout.addWidget(caption)

        self.path_edit = QLineEdit(holder)
        self.path_edit.setObjectName("assistant-more-path")
        # 手输是**第一公民**：回车即生效，不用再去按第二颗按钮。
        self.path_edit.setPlaceholderText("输入路径后回车，或点「选择…」")
        self.path_edit.setClearButtonEnabled(True)
        self.path_edit.setAccessibleName("工作目录（可直接输入路径，回车生效）")
        self.path_edit.returnPressed.connect(self._apply)
        layout.addWidget(self.path_edit)

        self.fact_label = QLabel("", holder)
        self.fact_label.setObjectName("assistant-more-fact")
        self.fact_label.setFont(theme.sans_font(theme.AUX_PX))
        self.fact_label.setWordWrap(True)
        self.fact_label.hide()
        layout.addWidget(self.fact_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.browse_button = QPushButton("选择…", holder)
        self.browse_button.setObjectName("assistant-workspace-browse")
        self.browse_button.setAutoDefault(False)
        self.browse_button.setToolTip("直接从磁盘挑一个目录；选完立刻切换")
        actions.addWidget(self.browse_button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.holder = holder
        action = QWidgetAction(self)
        action.setDefaultWidget(holder)
        self.addAction(action)
        self.browse_button.clicked.connect(self._browse)

    def _browse(self):
        # Native Windows dialogs must be owned by the top-level window.  A QMenu
        # popup as owner is hidden as soon as the dialog opens, so the dialog can
        # be dismissed or never appear.  Close the popup first and parent the
        # dialog to the owning window instead.
        owner = self.parentWidget().window() if self.parentWidget() is not None else None
        self.hide()
        selected = QFileDialog.getExistingDirectory(
            owner, "选择工作目录", self.path_edit.text().strip(),
            QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks,
        )
        if selected:
            self.path_edit.setText(workspace_display_path(selected))
            # 选完就切：不再要求用户为了同一件事按第二次。
            self._apply()

    def _apply(self):
        path = self.path_edit.text().strip()
        if path:
            self.save_requested.emit(path)


def build(panel, parent) -> WorkspaceMenu:
    menu = WorkspaceMenu(parent)
    menu.setAccessibleName("切换工作区")
    menu.aboutToShow.connect(menu.path_edit.setFocus)
    if hasattr(panel, "workspace_button"):
        menu.header_fit = _HeaderFit(panel, parent)
    panel.workspace_path_edit = menu.path_edit
    panel.workspace_fact_label = menu.fact_label
    panel.workspace_holder = menu.holder
    menu.save_requested.connect(lambda path: save_workspace(panel, path))
    return menu


def attach_rail(panel) -> None:
    """把侧栏那排工作区组头接到工作区切换上（面板只留一行调用）。

    为什么这件事住在这里：`save_workspace` 是工作区唯一的提交口（一次 `config.patch`
    + CAS 回执 + 失败保留输入），组头点击只是它的第二个入口。把接线也放在同一模块里，
    面板骨架既不用为自己的行数预算背一段转发方法，也不会有人在这里再写一条写入路径。

    信号参数是**路径**（`chrome.GROUP_PATH_ROLE`），不是组名：组名为了同名消歧会被改写成
    「父目录/名」、空工作区还会并成「其他对话」，拿它反查路径必然错。
    """
    sidebar = getattr(panel, "sidebar", None)
    signal = getattr(sidebar, "workspace_group_activated", None)
    if signal is None:                      # 没有侧栏的形态（无头/测试替身）：不接
        return
    signal.connect(lambda path: _activate(panel, path))


def _activate(panel, path: str) -> None:
    target = str(path or "").strip()
    if not target:                          # 老数据/空工作区那一组没有路径：什么都不做
        return
    save_workspace(panel, target)


def save_workspace(panel, path: str) -> bool:
    """用同一配置服务提交工作区；失败保留用户输入，不改写第二份存储。"""
    from .ai_settings_entry import connection_for

    canonical = workspace_display_path(path)
    if not canonical or not Path(canonical).is_dir():
        panel._set_state("这个目录不存在，工作区没有切换")
        return False
    try:
        client = AiSettingsClient(connection_for(panel), config=panel.config)
        draft = client.load(PAGE_EXECUTION)
        projection, registry_patch = workspace_after_path_edit(draft.document, canonical)
        candidate = dict(draft.document)
        candidate["workspace"] = projection
        candidate.update(registry_patch)
        candidate_draft = Draft(
            PAGE_EXECUTION, candidate, draft.revision, mutation_id=draft.mutation_id)
        result = client.save_with_receipt_retry(candidate_draft, attempts=2)
        if not result.committed:
            panel._set_state("另一个窗口刚改过工作区；你的路径还留着，请重试")
            return False
    except Exception as exc:  # noqa: BLE001 - 页内显示真实失败，不清空输入
        panel._set_state(human_error.text(exc, hint="再选一次工作区"))
        return False
    panel.refresh_status()
    host = getattr(panel, "settings_host", None)
    window = getattr(host, "_ai_window", None)
    if window is not None:
        window._drafts[PAGE_EXECUTION] = candidate_draft
        window._render_execution()

    # 保存后检查是否需要重启：既有 Harness 实例仍固定在旧根上时（实例工作区 ≠ 写根），
    # 这次保存只是「下一次启动用哪儿」。判据与顶栏同一份（`panel.workspace_facts_now`），
    # 不在这里再写一遍路径比较。
    facts = panel.workspace_facts_now()
    if facts.restart_pending:
        panel._set_state("工作区已保存，重启后生效（当前执行仍在旧根）")
    else:
        panel._set_state(f"工作区已切换为 {Path(canonical).name or canonical}")
    panel.workspace_menu.hide()
    return True
