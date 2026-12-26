# -*- coding: utf-8 -*-
"""页内鱼群设置：全自动模式下的**一个开关**。

新契约只写 ``fishSchool: {"enabled": bool}``。开启后由 Harness 根据任务自动决定是否
拆分、角色与模型；设置页不再配置手工角色、模型、说明或并行子任务数量。旧文档里带
``fishSchool.roles[]`` 仍能读出开关状态，保存时规范化为 ``{"enabled": bool}``，并且
不触碰 ``assistantModelRef``、连接目录或凭据引用。

## 这一页有什么

一组一行：``启用鱼群`` 开关。拨动后立即通过现有 CAS 写入，写入期间暂时禁用开关；
失败时恢复已提交值并给出行内结果，冲突时保留草稿并提供重基线操作。

## 写盘只有一条路

``AiSettingsClient.save_with_receipt_retry``（同一个 CAS、同一个 mutationId 纪律）。
冲突不写盘、草稿留着、给「以我的为准」；重基线之后草稿要重新长在赢家那份文档上，
否则这次保存会把别人刚写进去的改动抹掉。

## 密钥

这一页**从不**碰钥匙串：不读 ``SecretStore``、不写 ``apiKey``，只改文档里的
``fishSchool``。
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from . import fish_catalog, human_error, settings_copy
from .ai_settings_client import ACTIVATION_COPY, PAGE_MODELS, AiSettingsError
from .settings_rows import (
    PinnedFooterBar,
    SettingsGroup,
    SettingsPage,
    SettingsRow,
    settings_scroll,
)
from .settings_visual import SettingsToggle, column

log = logging.getLogger(__name__)

#: 页名（页签与左列分类逐字相同；`settings_host.CATEGORY_FISH` 指到这一页）。
PAGE_TITLE = settings_copy.FISH_PAGE_TITLE

#: 这一页的 objectName（qss 与用例按它找控件）。
TAB_OBJECT = "ai-settings-tab-fish"
SCROLL_OBJECT = "ai-settings-page-fish"
SCHOOL_OBJECT = "ai-settings-fish-enabled"
SAVE_OBJECT = "ai-settings-save-fish"
#: 撤销改动（草稿的唯一丢弃入口）。
DISCARD_OBJECT = "ai-settings-discard-fish"
REBASE_OBJECT = "ai-settings-save-fish-rebase"
FOOTER_OBJECT = "ai-settings-fish-footer"

#: 「以我的为准」按钮的文案（与模型页同一句，不新编一句）。
REBASE_TEXT = settings_copy.FISH_SAVE_REBASE

#: 一次保存的结局词。
SAVED, CONFLICT, FAILED = "saved", "conflict", "failed"
#: 后台读取/保存期间的可见 pending 文案（慢 RPC 不挡 GUI，但用户要知道还在飞）。
LOAD_PENDING_TEXT = "正在读取鱼群配置…"
SAVE_PENDING_TEXT = "正在保存鱼群配置…"
#: 状态行里点名的配置名。
SCHOOL_LABEL = "鱼群配置"
#: 保存失败后可继续的动作：拨动即存，没有「保存」键，再拨一次开关就是重试。
SAVE_RETRY_HINT = "再拨一次开关重试"


def _run_fish_job(work, ticket, port, what: str) -> None:
    """鱼群页后台任务：只算数据、投回 GUI（worker 不持有任何控件）。"""
    result = None
    error = ""
    try:
        result = work()
    except Exception as failure:  # noqa: BLE001 - 失败原因必须回显，不许静默
        error = f"{type(failure).__name__}: {failure}"
        log.warning("鱼群页后台任务失败（%s）：%s", what, error)
    from . import offthread

    offthread.deliver(port, (ticket, result, error), what=what)


class FishSettingsWidget(QObject):
    """鱼群这一页（`QObject` 持有三块：滚动区 / 页脚条 / 页签容器）。"""

    def __init__(self, client: Any, *, on_saved: Callable[[], None] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self._on_saved = on_saved
        self._notice = getattr(getattr(parent, "_settings_owner", None), "save_notice", None)
        self._loading = False
        self._dirty = False

        # ---- 后台读取/保存（统一一个投递口；迟到结局按代次丢弃） ----------
        from . import offthread

        self._port_host = offthread.ResultPort(self)
        self._port_host.posted.connect(self._on_job_posted, Qt.ConnectionType.QueuedConnection)
        self._job_seq = 0
        self._inflight: set[int] = set()
        self._pending: dict[int, str] = {}
        self._job_meta: dict[int, dict[str, Any]] = {}
        self._load_generation = 0
        self._save_generation = 0
        self._saving = False
        self._loaded_once = False
        self._error_page = False
        self.error_label: QLabel | None = None
        self.error_retry: QPushButton | None = None
        self._status_before_pending: tuple[str, str, str] | None = None
        #: 冲突记在 `PAGE_MODELS` 下（唯一一份文档）。
        self._conflicts: dict[str, Any] = {}
        self._draft = None
        self._document: dict[str, Any] = {}
        #: 仍然成立的诊断：槽位 → (一句人话, 技术原文)。
        self._diagnostics: dict[str, tuple[str, str]] = {}

        # ---- 组「鱼群」：唯一一行「启用鱼群」开关
        self.school_switch = SettingsToggle()
        self.school_switch.setObjectName(SCHOOL_OBJECT)
        self.school_switch.setAccessibleName(settings_copy.FISH_SCHOOL_TITLE)
        self.school_switch.clicked.connect(self._on_switch_toggled)
        self.school_row = SettingsRow(settings_copy.FISH_SCHOOL_TITLE,
                                      settings_copy.FISH_SCHOOL_DESC,
                                      control=self.school_switch)
        self.school_group = SettingsGroup(settings_copy.FISH_GROUP_SCHOOL,
                                          (self.school_row,))

        # ---- 页脚：未保存标记 + 状态行 + 「以我的为准」 + 「撤销」 + 「保存」
        self.toolbar = QWidget()
        self.toolbar.setObjectName(FOOTER_OBJECT)
        foot = column(self.toolbar, spacing=8)
        self.unsaved_mark = QLabel(settings_copy.FISH_UNSAVED, self.toolbar)
        self.unsaved_mark.setObjectName("ai-settings-unsaved")
        self.unsaved_mark.setWordWrap(True)
        self.unsaved_mark.hide()
        self.status = QLabel("", self.toolbar)
        self.status.setObjectName("ai-settings-status")
        self.status.setWordWrap(True)
        self.status.hide()
        self.rebase_button = QPushButton(REBASE_TEXT, self.toolbar)
        self.rebase_button.setObjectName(REBASE_OBJECT)
        self.rebase_button.setAutoDefault(False)
        self.rebase_button.clicked.connect(self._on_rebase_and_save)
        self.rebase_button.hide()
        self.discard_button = QPushButton(settings_copy.FISH_DISCARD, self.toolbar)
        self.discard_button.setObjectName(DISCARD_OBJECT)
        self.discard_button.setAutoDefault(False)
        self.discard_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.discard_button.setToolTip(settings_copy.FISH_DISCARD_HINT)
        self.discard_button.clicked.connect(lambda: self.discard_draft())
        self.discard_button.hide()
        self.save_button = QPushButton(settings_copy.SAVE, self.toolbar)
        self.save_button.setObjectName(SAVE_OBJECT)
        self.save_button.setAutoDefault(False)
        self.save_button.clicked.connect(lambda: self.save())
        self.save_button.hide()
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        buttons.addWidget(self.rebase_button)
        buttons.addWidget(self.discard_button)
        buttons.addWidget(self.save_button)
        foot.addWidget(self.unsaved_mark)
        foot.addWidget(self.status)
        foot.addLayout(buttons)

        self.scroll = settings_scroll(parent, name=SCROLL_OBJECT)
        self.tab = QWidget(parent)
        self.tab.setObjectName(TAB_OBJECT)
        self._shell = column(self.tab, spacing=0)
        self._shell.addWidget(self.scroll, 1)
        self.footer: PinnedFooterBar | None = None
        self.page_view: SettingsPage | None = None
        #: 测试与宿主都读 `widget`（与记忆页同一个名字）。
        self.widget = self.scroll

        self.reload()

    # ------------------------------------------------------- 后台任务统一投递
    def is_busy(self) -> bool:
        """这一页还有后台读/写在飞。"""
        return bool(self._inflight)

    def pending_text(self) -> str:
        """当前操作进行中的那句提示（空串 = 没有 pending）。"""
        if not self._pending:
            return ""
        return list(self._pending.values())[-1]

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """推进事件循环直到后台任务落地（测试与收尾用）。"""
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if not self._inflight:
                if app is not None:
                    app.processEvents()
                if not self._inflight:
                    return True
            time.sleep(0.005)
        if app is not None:
            app.processEvents()
        return not self._inflight

    def _dispatch(self, kind: str, work, *, meta: dict[str, Any],
                  pending_text: str) -> int:
        self._job_seq += 1
        job_id = self._job_seq
        generation = int(meta.get("generation") or 0)
        self._job_meta[job_id] = dict(meta)
        self._inflight.add(job_id)
        self._pending[job_id] = pending_text
        if self._status_before_pending is None:
            self._status_before_pending = (
                self.status.text(), str(self.status.property("tone") or ""), pending_text)
        self._show_status(pending_text)
        if kind == "save":
            self.school_switch.setEnabled(False)
        port = self._port_host.port()
        if port is None:
            log.info("鱼群页后台任务（%s）没有投递口，结局会被丢弃", kind)
        ticket = (job_id, kind, generation)
        threading.Thread(
            target=_run_fish_job,
            args=(work, ticket, port, f"鱼群页 {kind}"),
            name="assistant-fish-settings",
            daemon=True,
        ).start()
        return job_id

    def _release_job(self, job_id: int) -> None:
        self._inflight.discard(job_id)
        self._pending.pop(job_id, None)
        if self._inflight:
            if self.status.text() in {LOAD_PENDING_TEXT, SAVE_PENDING_TEXT}:
                self._show_status(self.pending_text())
            return
        before = self._status_before_pending
        self._status_before_pending = None
        if before is not None and self.status.text() == before[2]:
            self._show_status(before[0], tone=before[1])

    def _on_job_posted(self, payload) -> None:
        try:
            from shiboken6 import isValid
        except Exception:  # noqa: BLE001 - 没有 shiboken 时按普通对象处理
            isValid = None
        if isValid is not None and (not isValid(self) or not isValid(self.status)):
            return
        try:
            ticket, result, error = payload
            job_id, kind, generation = ticket
        except Exception:  # noqa: BLE001 - 不认识的载荷丢掉并记录
            log.warning("鱼群页收到不认识的后台结局：%r", payload)
            return
        meta = self._job_meta.pop(job_id, {})
        self._release_job(job_id)
        if kind == "save":
            self.school_switch.setEnabled(True)
        try:
            if kind == "load":
                self._handle_load_job(meta, result, error)
            elif kind == "save":
                self._handle_save_job(meta, result, error)
            else:
                log.warning("鱼群页收到未知后台任务结局：%r", kind)
        finally:
            self._sync_pending_after_job()

    def _sync_pending_after_job(self) -> None:
        if self._inflight:
            if self.status.text() in {LOAD_PENDING_TEXT, SAVE_PENDING_TEXT}:
                self._show_status(self.pending_text())

    # ------------------------------------------------------------------ 读
    def reload(self, *, force: bool = True,
               on_loaded: Callable[[], None] | None = None) -> None:
        """从**已提交文档**重读一遍（切回这一页、外部保存之后都会走这里）。

        `force=False`：有草稿就**只刷新事实、不动控件**（草稿归控件所有是面板级规则，
        这一页不例外）。`force=True` 留给保存成功之后与用户自己按了撤销。

        RPC 全部在后台线程完成：派发后立刻返回，慢读期间状态行显示 pending；迟到结果按
        读取代次（`_load_generation`）丢弃，不覆盖后发的新读。
        """
        if self._dirty and not force:
            return
        self._load_generation += 1
        generation = self._load_generation
        self._save_generation += 1
        self._loading = True
        if self._error_page and self.error_label is not None:
            self.error_label.setText(LOAD_PENDING_TEXT)
            if self.error_retry is not None:
                self.error_retry.setEnabled(False)
        client = self.client

        def work(client=client, generation=generation):
            outcome: dict[str, Any] = {"generation": generation}
            try:
                outcome["models"] = client.load(PAGE_MODELS)
            except Exception as exc:  # noqa: BLE001 - 读不到照实说，不装成空配置
                outcome["models_error"] = exc
            return outcome

        self._dispatch(
            "load", work,
            meta={"generation": generation, "on_loaded": on_loaded},
            pending_text=LOAD_PENDING_TEXT,
        )

    def _handle_load_job(self, meta: dict[str, Any], result, error: str) -> None:
        generation = int(meta.get("generation") or 0)
        if generation != self._load_generation:
            return
        callback = meta.get("on_loaded")
        if error or not isinstance(result, dict):
            outcome: dict[str, Any] = {
                "models_error": RuntimeError(error or "后台读取失败")}
        else:
            outcome = result
        if "models_error" in outcome:
            exc = outcome["models_error"]
            log.warning("读不到鱼群配置（%s）：%s", PAGE_MODELS, exc)
            said = human_error.for_config(exc, hint="切到别的页再回来会重读")
            self._set_diagnosis("load", said, human_error.detail(exc))
            self._show_status(said, tone="fail")
            if self.page_view is None or self._error_page:
                self._show_error_page(said)
            self._loading = False
            if callable(callback):
                callback()
            return
        self._clear_diagnosis("load")
        draft = outcome.get("models")
        if draft is not None:
            self._draft = draft
            self._document = copy.deepcopy(dict(draft.document or {}))
            self.school_switch.setChecked(fish_catalog.school_enabled(self._document))
        self._rebuild_page()
        self._loaded_once = True
        self._forget_conflict()
        self._set_dirty(False)
        self._loading = False
        if self.status.property("tone") == "fail":
            self._show_status("")
        if callable(callback):
            callback()

    # ------------------------------------------------------------ 草稿归属
    def has_unsaved_draft(self) -> bool:
        """这一页此刻有没有没保存的改动（宿主与用例读它，不读私有位）。"""
        return bool(self._dirty)

    def refresh_if_clean(self) -> None:
        """切回这一页时走这里：干净就重读，有草稿就不动控件。

        宿主先选页签再显示父窗口；模型页后台通知刷新时鱼群页签仍是隐藏的。有草稿时
        保留草稿与未保存标记，标签可见时清掉上一个「已保存」提示。
        """
        dirty = bool(self._dirty)
        self.reload(force=False)
        if dirty and not self.tab.isHidden():
            self._clear_saved_notice()

    def discard_draft(self) -> None:
        """用户**自己**按的撤销：丢掉草稿、回到已提交值。这是唯一的丢弃入口。"""
        self.reload(force=True)
        self._conflicts = {}
        self.rebase_button.setVisible(False)
        self._show_status(settings_copy.FISH_DISCARDED, tone="ok")

    # ------------------------------------------------------------------ 建页
    def _present_page(self, page: SettingsPage) -> None:
        """把一页正文接进滚动区与钉底页脚条（首次读失败后的错误页也能占满正文）。"""
        self.error_label = None
        self.error_retry = None
        page.setObjectName("ai-settings-fish-page")
        self.page_view = page
        self.scroll.setWidget(page)
        old = self.footer
        bar = PinnedFooterBar(self.toolbar, page=page, parent=self.tab)
        self._shell.addWidget(bar)
        self.footer = bar
        if old is not None:
            self._shell.removeWidget(old)
            old.setParent(None)
            old.deleteLater()

    def _show_error_page(self, message: str) -> None:
        """读不到配置时不能给一张白纸：正文里说清原因，并给一枚真会重读的「重试」。"""
        self._error_page = True
        body = QWidget()
        layout = column(body, spacing=8)
        label = QLabel(message, body)
        label.setObjectName("ai-settings-fish-problem")
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        retry = QPushButton(settings_copy.MEMORY_RETRY, body)
        retry.setObjectName("ai-settings-fish-retry")
        retry.setAutoDefault(False)
        retry.setCursor(Qt.CursorShape.PointingHandCursor)
        retry.clicked.connect(self.reload)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        row.addWidget(retry)
        layout.addWidget(label)
        layout.addLayout(row)
        group = SettingsGroup(settings_copy.FISH_GROUP_SCHOOL, (body,))
        page = SettingsPage((group,))
        page.setObjectName("ai-settings-fish-page")
        self.error_label = label
        self.error_retry = retry
        self.page_view = page
        self.scroll.setWidget(page)
        self.status.setVisible(False)

    def _rebuild_page(self) -> None:
        """首次读成功或从错误页恢复时建页；正常重读只更新开关，不重建控件。"""
        if self.page_view is not None and not self._error_page:
            return
        page = SettingsPage((self.school_group,))
        self._error_page = False
        self._present_page(page)

    # ------------------------------------------------------------------ 编辑
    def _on_switch_toggled(self, _checked: bool) -> None:
        if self._loading:
            return
        self._set_dirty(True)
        self.save()

    def mark_dirty(self) -> None:
        if self._loading:
            return
        self._set_dirty(True)

    def _clear_saved_notice(self) -> None:
        if self._notice is not None and self._notice.text():
            self._notice.clear()

    def _set_dirty(self, dirty: bool) -> None:
        if dirty:
            self._clear_saved_notice()
            if self.status.property("tone") == "ok":
                self._show_status("")
        self._dirty = bool(dirty)
        self.unsaved_mark.setVisible(self._dirty)
        # 有草稿才有"撤销改动"这件事：没有草稿时它是一颗按了没意义的按钮。
        self.discard_button.setVisible(self._dirty)

    def document(self) -> dict[str, Any]:
        """这一屏背后的已提交文档（只读）。"""
        return self._document

    # ------------------------------------------------------------------ 拼文档
    def compose(self) -> dict[str, Any]:
        """这一屏要写回去的整份文档（只规范化 `fishSchool`，其余键原样搬回）。"""
        document = copy.deepcopy(self._document)
        document["fishSchool"] = {
            "enabled": bool(self.school_switch.isChecked()),
        }
        return document

    # ------------------------------------------------------------------ 写
    def save(self) -> None:
        """保存鱼群开关：规范化 `fishSchool` 为 `{"enabled": bool}`，其余文档原样保留。

        `config.patch` 在后台线程执行：派发后立刻返回并显示 pending；结局回到 GUI 线程
        再套用草稿/重读/状态行（迟到或换代的结局按代次丢弃）。
        """
        if self._draft is None or self._saving or not self._dirty:
            return
        self._clear_diagnosis("save_school")
        self._save_generation += 1
        generation = self._save_generation
        self._saving = True
        self._draft.document = self.compose()
        school_draft = copy.deepcopy(self._draft)
        client = self.client

        def work(client=client, school_draft=school_draft):
            outcome: dict[str, Any] = {}
            try:
                result = client.save_with_receipt_retry(school_draft, attempts=2)
                outcome["school"] = ("ok", result, school_draft)
            except Exception as exc:  # noqa: BLE001 - 失败要带原始原因回来
                outcome["school"] = ("error", exc, school_draft)
            return outcome

        self._dispatch(
            "save", work,
            meta={"generation": generation},
            pending_text=SAVE_PENDING_TEXT,
        )

    def _resolve_save_half(self, payload, warning_text: str, slot: str = "save_school"):
        if not isinstance(payload, tuple) or len(payload) != 3:
            exc = RuntimeError("后台保存结果丢失")
            said = human_error.for_config(exc, hint=SAVE_RETRY_HINT, saving=True)
            self._set_diagnosis(slot, said, human_error.detail(exc))
            return FAILED, said
        kind, value, _draft = payload
        if kind == "ok":
            result = value
            if getattr(result, "committed", False):
                return SAVED, result
            return CONFLICT, result
        exc = value
        if isinstance(exc, AiSettingsError):
            said = human_error.text(exc, hint="按上面的说明改一处再保存")
            self._set_diagnosis(slot, said, human_error.detail(exc))
            return FAILED, said
        log.warning("%s：%s", warning_text, exc)
        said = human_error.for_config(exc, hint=SAVE_RETRY_HINT, saving=True)
        self._set_diagnosis(slot, said, human_error.detail(exc))
        return FAILED, said

    def _handle_save_job(self, meta: dict[str, Any], result, error: str) -> None:
        generation = int(meta.get("generation") or 0)
        self._saving = False
        if generation != self._save_generation:
            return
        if error or not isinstance(result, dict):
            exc = RuntimeError(error or "后台保存结果丢失")
            said = human_error.for_config(exc, hint=SAVE_RETRY_HINT, saving=True)
            self._set_diagnosis("save_school", said, human_error.detail(exc))
            self._report_save((FAILED, said))
            return
        school_payload = result.get("school")
        school = self._resolve_save_half(
            school_payload, "鱼群配置没保存进去", "save_school")
        if (isinstance(school_payload, tuple) and len(school_payload) == 3
                and school_payload[2] is not None and self._draft is not None):
            draft = school_payload[2]
            self._draft.document = draft.document
            self._draft.revision = draft.revision
            self._draft.mutation_id = draft.mutation_id
        self._report_save(school)

    def _report_save(self, school) -> None:
        """成功就重读（让开关与已提交文档一致）；冲突/失败不重读，草稿留着。"""
        if school[0] == SAVED:
            self.reload(on_loaded=lambda school=school: self._finish_save_report(school))
            return
        self._finish_save_report(school)

    def _finish_save_report(self, school) -> None:
        school_state, school_value = school
        conflicts: dict[str, Any] = {}
        if school_state == CONFLICT:
            conflicts[PAGE_MODELS] = school_value
        self._conflicts = conflicts
        if school_state == FAILED:
            self.school_switch.blockSignals(True)
            self.school_switch.setChecked(fish_catalog.school_enabled(self._document))
            self.school_switch.blockSignals(False)
            self._set_dirty(False)
        self.rebase_button.setVisible(bool(conflicts))
        complete = school_state == SAVED
        if complete and self._notice is not None:
            if self._dirty:
                self._clear_saved_notice()
            else:
                self._notice.show_saved()
                self._show_status(self._save_summary(school, timing_only=True), tone="ok")
        else:
            self._clear_saved_notice()
            tone = "ok" if complete else "warn"
            if not conflicts and school_state == FAILED:
                tone = "fail"
            self._show_status(self._save_summary(school), tone=tone)
        if callable(self._on_saved) and school_state == SAVED:
            self._on_saved()

    def _save_summary(self, school, *, timing_only: bool = False) -> str:
        return self._half_text(SCHOOL_LABEL, *school, timing_only=timing_only)

    @staticmethod
    def _half_text(label: str, state: str, value, *, timing_only: bool = False) -> str:
        """内嵌页全部成功时，页头已有计时回执，页脚只补充延后生效的范围。"""
        if state == SAVED:
            activation = str(getattr(value, "activation", ""))
            note = ACTIVATION_COPY.get(activation, "")
            if timing_only:
                return f"{label}{note}" if note and activation != "applied" else ""
            return f"{label}{settings_copy.FISH_SAVED}" + (f" · {note}" if note else "")
        if state == CONFLICT:
            detail = ""
            difference = getattr(value, "difference_text", None)
            if callable(difference):
                detail = difference()
            return f"{label}没写进去：{detail or settings_copy.FISH_CONFLICT}"
        if state == FAILED:
            return f"{label}没保存：{value}"
        return ""

    def _on_rebase_and_save(self) -> None:
        """「以我的为准」：冲突的草稿重新长在赢家文档上，再存一次。"""
        pending = dict(self._conflicts)
        if not pending:
            return
        for _namespace, result in pending.items():
            draft = self._draft
            if draft is None:
                continue
            try:
                self.client.rebase_after_conflict(draft, result)
            except ValueError:
                continue
            self._document = copy.deepcopy(dict(result.current_document or {}))
        self._forget_conflict()
        self.save()

    def _forget_conflict(self) -> None:
        self._conflicts = {}
        self.rebase_button.hide()

    #: 诊断槽位 → tooltip 里的那一行抬头（原文仍是原文，只多一个"这是哪一路"）。
    _DIAGNOSIS_LABELS = {
        "load": "读鱼群配置",
        "save_school": "保存鱼群配置",
    }

    def _set_diagnosis(self, slot: str, human: str, raw: str) -> None:
        """登记一条**仍然成立**的诊断（同一槽位后写的覆盖自己，不动别人的）。"""
        if not str(raw or "").strip():
            self._diagnostics.pop(slot, None)
        else:
            self._diagnostics[slot] = (str(human or ""), str(raw))
        self._sync_diagnosis()

    def _clear_diagnosis(self, slot: str) -> None:
        """撤掉自己那一条（别人的继续留着）。"""
        self._diagnostics.pop(slot, None)
        self._sync_diagnosis()

    def _sync_diagnosis(self) -> None:
        """把 tooltip 对齐到**此刻**仍然成立的诊断。"""
        self.status.setToolTip(self._diagnosis_text())

    def _diagnosis_text(self) -> str:
        """tooltip 的全文：所有**此刻仍然成立**的原文，一行一条，带抬头。"""
        lines = []
        for slot, label in self._DIAGNOSIS_LABELS.items():
            entry = self._diagnostics.get(slot)
            if entry is None:
                continue
            lines.append(f"{label}：{entry[1]}")
        return "\n".join(lines)

    def _show_status(self, text: str, *, tone: str = "") -> None:
        """状态行那一句 + 悬停里的**全部仍然成立**的技术原文。"""
        self.status.setText(text)
        self._sync_diagnosis()
        self.status.setProperty("tone", tone)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        self.status.setVisible(bool(text))


def build_deferred_widget(client, *, on_saved: Callable[[], None] | None = None,
                          parent: QWidget | None = None,
                          ) -> FishSettingsWidget:
    """构造鱼群页（宿主入口；全自动模式不再需要延迟读取凭据状态）。"""
    return FishSettingsWidget(client, on_saved=on_saved, parent=parent)


__all__ = [
    "DISCARD_OBJECT",
    "FOOTER_OBJECT",
    "FishSettingsWidget",
    "build_deferred_widget",
    "PAGE_TITLE",
    "REBASE_OBJECT",
    "SAVE_OBJECT",
    "SCHOOL_LABEL",
    "SCHOOL_OBJECT",
    "SCROLL_OBJECT",
    "TAB_OBJECT",
]
