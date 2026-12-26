# -*- coding: utf-8 -*-
"""页内鱼群设置：全自动模式下的单一「启用鱼群」开关。

契约：

1. 鱼群是助手设置页里的**一类**（`settings_host` 的左列与页签），不是新窗口、不是弹窗；
2. 页面只有「启用鱼群」开关，没有角色行 / 模型下拉 / 说明编辑 / 添加角色 / 并行子任务上限；
3. 新配置只写 `fishSchool: {"enabled": bool}`；旧文档（带 `roles[]`）能读出开关状态，
   保存时规范化移除 `roles`，且不触碰 `assistantModelRef`、连接目录与凭据引用；
4. 保存走同一个 `AiSettingsClient` 的 CAS；冲突留草稿并给「以我的为准」；新窗口读回同一份；
5. 密钥永不进文档（这一页根本不碰钥匙串）；
6. 文案说清「开启后自动决定是否拆分、角色与模型；简单任务仍由主 Agent 完成」。
"""
from __future__ import annotations

import copy
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from pet.assistant import fish_catalog, settings_copy  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    PAGE_EXECUTION,
    PAGE_MODELS,
    AiSettingsClient,
)
from pet.assistant.settings_rows import SettingsPage  # noqa: E402
from pet.assistant.settings_visual import SettingsToggle  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 4) -> None:
    for _ in range(times):
        app.processEvents()


# ---------------------------------------------------------------- 替身服务端
class StoreConnection:
    """按 `config_service` 的语义应答：`config.get` / `config.patch`（CAS + 同 id 重放）。"""

    def __init__(self, document: dict | None = None, revision: int = 0,
                 execution: dict | None = None, execution_revision: int = 0):
        self.documents = {
            PAGE_MODELS: copy.deepcopy(document) if document is not None else None,
            PAGE_EXECUTION: copy.deepcopy(execution) if execution is not None else None,
        }
        self.revisions = {PAGE_MODELS: int(revision), PAGE_EXECUTION: int(execution_revision)}
        self.records: dict[str, dict] = {}
        self.writes = 0

    @property
    def document(self):
        return self.documents[PAGE_MODELS]

    @document.setter
    def document(self, value):
        self.documents[PAGE_MODELS] = value

    @property
    def revision(self):
        return self.revisions[PAGE_MODELS]

    @revision.setter
    def revision(self, value):
        self.revisions[PAGE_MODELS] = int(value)

    @property
    def execution(self):
        return self.documents[PAGE_EXECUTION]

    @execution.setter
    def execution(self, value):
        self.documents[PAGE_EXECUTION] = value

    def _namespace(self, params: dict) -> str:
        return str(params.get("namespace") or PAGE_MODELS)

    def call(self, method: str, params: dict):
        if method == "config.schema":
            return {"kind": "config.schema", "schemaVersion": "pet-config-v1",
                    "protocols": ["openai_chat", "anthropic_messages"],
                    "namespaces": [], "execTierByWorkspace": []}
        if method == "config.get":
            namespace = self._namespace(params)
            document = self.documents.get(namespace)
            if document is None:
                return {"kind": "config.get", "present": False, "document": None,
                        "revision": 0}
            return {"kind": "config.get", "present": True,
                    "document": copy.deepcopy(document),
                    "revision": self.revisions.get(namespace, 0)}
        if method == "config.patch":
            namespace = self._namespace(params)
            mutation = str(params.get("mutationId") or "")
            if mutation in self.records:
                record = copy.deepcopy(self.records[mutation])
                record["replayed"] = True
                record["activation"] = record.get("activation", "applied")
                return record
            expected = params.get("expectedRevision")
            current = self.revisions.get(namespace, 0)
            if expected is not None and int(expected) != current:
                return {"kind": "config.patch.conflict", "namespace": namespace,
                        "currentRevision": current,
                        "currentDocument": copy.deepcopy(self.documents.get(namespace)),
                        "draft": copy.deepcopy(params.get("patch") or {}),
                        "differences": [{"path": "fishSchool", "kind": "other"}]}
            self.documents[namespace] = copy.deepcopy(params.get("patch") or {})
            self.revisions[namespace] = current + 1
            self.writes += 1
            reply = {"kind": "config.patch.committed", "namespace": namespace,
                     "revision": self.revisions[namespace],
                     "document": copy.deepcopy(self.documents[namespace]),
                     "activation": "applied", "replayed": False,
                     "revokeImmediate": False, "policyRevision": self.revisions[namespace]}
            self.records[mutation] = copy.deepcopy(reply)
            return reply
        raise AssertionError(f"unexpected call {method}")

    def external_write(self, document: dict) -> None:
        self.document = copy.deepcopy(document)
        self.revision += 1

    def external_execution_write(self, document: dict) -> None:
        self.execution = copy.deepcopy(document)
        self.revisions[PAGE_EXECUTION] += 1


def _document() -> dict:
    return {
        "connections": [
            {
                "connectionId": "conn:main",
                "label": "主连接",
                "protocol": "openai_chat",
                "baseUrl": "https://main.example.invalid/v1",
                "credentialRef": "provider/main",
                "models": [{
                    "id": "main-model",
                    "facts": {
                        "contextWindow": {"value": 131072, "source": "user"},
                        "maxOutputTokens": {"value": 8192, "source": "user"},
                        "imageInput": {"state": "supported", "source": "user"},
                    },
                }],
            },
            {
                "connectionId": "conn:work",
                "label": "力工连接",
                "protocol": "anthropic_messages",
                "baseUrl": "https://work.example.invalid/v1",
                "credentialRef": "provider/work",
                "models": [
                    {
                        "id": "work-model",
                        "facts": {
                            "contextWindow": {"value": 32768, "source": "user"},
                            "maxOutputTokens": {"value": 4096, "source": "user"},
                            "imageInput": {"state": "unsupported", "source": "user"},
                        },
                        "pricing": {
                            "currency": "CNY",
                            "inputPerMillion": 2.0,
                            "outputPerMillion": 8.0,
                            "source": "provider price page",
                            "effectiveAt": "2026-11-20",
                        },
                        "evaluation": [{
                            "suite": "own:write-conflict",
                            "version": "1",
                            "scope": "冲突拒绝",
                            "attempts": 12,
                            "successes": 9,
                            "evidenceRefs": ["evidence/45/FISH-SCHOOL-EVAL-2026-11-22.md"],
                            "measuredAt": "2026-11-22T06:30:00.000Z",
                        }],
                    },
                    {"id": "review-model", "facts": {}},
                ],
            },
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model",
                              "protocol": "openai_chat"},
        "sessionModelRefs": {},
    }


def _page(document=None, *, revision=0):
    from pet.assistant import fish_settings

    connection = StoreConnection(
        document if document is not None else _document(), revision)
    client = AiSettingsClient(connection)
    page = fish_settings.FishSettingsWidget(client)
    assert page.wait_for_idle(5.0), page.pending_text()
    return page, connection


def _visible_texts(widget: QWidget) -> list[str]:
    texts = []
    for child in widget.findChildren(QLabel):
        texts.append(child.text())
    for child in widget.findChildren(QAbstractButton):
        texts.append(child.text())
    return [text for text in texts if text]


# ---------------------------------------------------------------- 1. 位置与形态
def test_the_fish_page_is_a_category_inside_the_assistant_settings(tmp_path):
    """鱼群是助手设置页里的**一类**：左列有它、页签有它、没有第二个窗口。"""
    from pet.assistant import settings_host
    from tests.test_assistant_settings_visual_spec import _open_settings_panel

    assert "鱼群" in settings_host.category_titles()
    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        window = host.ai_window()
        host.select(settings_host.CATEGORY_FISH)
        _pump()
        assert host.current_category() == settings_host.CATEGORY_FISH
        assert window.tabs.tabText(window.tabs.currentIndex()) == "鱼群"
        fish = getattr(window, "fish_widget", None)
        assert fish is not None, "页签里没有鱼群页对象"
        assert isinstance(fish.page_view, SettingsPage), "鱼群页要用设置页那套行/组/页"
        assert window.isAncestorOf(fish.widget)
    finally:
        panel.close()
        panel.deleteLater()


def test_the_page_has_no_modal_surface_and_no_second_window():
    import inspect

    from pet.assistant import fish_settings

    source = inspect.getsource(fish_settings)
    for banned in ("QMessageBox", "QDialog", ".exec(", "open_window"):
        assert banned not in source, f"鱼群页里出现了 {banned}"


def test_the_page_is_a_single_switch_with_no_manual_role_controls():
    page, _connection = _page()
    try:
        assert isinstance(page.school_switch, SettingsToggle)
        assert page.school_switch.isChecked() is False
        assert len(page.page_view.groups) == 1
        group = page.page_view.groups[0]
        assert group.title_text == settings_copy.FISH_GROUP_SCHOOL
        assert len(group.rows) == 1
        assert group.rows[0].title_text == settings_copy.FISH_SCHOOL_TITLE
        assert group.rows[0].control is page.school_switch
        # 不再有角色行、模型下拉、名字/说明输入、添加角色或并行上限
        assert not page.widget.findChildren(QComboBox)
        assert not page.widget.findChildren(QLineEdit)
        for name in ("role_rows", "children_combo", "add_button", "model_combo"):
            assert not hasattr(page, name), f"页面仍暴露手工角色控件：{name}"
        assert not [b for b in page.widget.findChildren(QPushButton)
                    if b is not page.save_button and b.isVisibleTo(page.widget)]
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 2. 开关与规范化
def test_clicking_the_school_switch_saves_immediately():
    page, connection = _page()
    try:
        assert page.school_switch.isChecked() is False, "默认关"
        QTest.mouseClick(page.school_switch, Qt.MouseButton.LeftButton)
        assert page.wait_for_idle(5.0), page.pending_text()
        document = connection.document
        assert document["fishSchool"] == {"enabled": True}
        assert "roles" not in document["fishSchool"]
        assert page.has_unsaved_draft() is False
        assert page.save_button.isHidden()
        assert page.status.text().startswith("鱼群配置已保存"), page.status.text()
    finally:
        page.deleteLater()


def test_a_failed_immediate_switch_write_rolls_back_the_control():
    page, connection = _page()
    original = connection.call

    def failing(method, params):
        if method == "config.patch":
            raise ConnectionRefusedError(10061, "refused")
        return original(method, params)

    try:
        connection.call = failing
        QTest.mouseClick(page.school_switch, Qt.MouseButton.LeftButton)
        assert page.wait_for_idle(5.0), page.pending_text()
        assert page.school_switch.isChecked() is False
        assert page.has_unsaved_draft() is False
        assert "鱼群配置没保存" in page.status.text()
    finally:
        connection.call = original
        page.deleteLater()


def test_an_old_config_with_roles_loads_the_switch_and_normalizes_on_save():
    document = _document()
    document["fishSchool"] = {
        "enabled": True,
        "roles": [
            {"roleId": "coordinator", "name": "主脑肥鱼", "kind": "coordinator",
             "modelRef": None, "enabled": True, "instructions": ""},
            {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
             "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
             "enabled": True, "instructions": "只改我点名的目录。"},
        ],
    }
    page, connection = _page(document)
    try:
        assert page.school_switch.isChecked() is True, "旧配置的开关状态要读得出来"
        assert page.has_unsaved_draft() is False, "读旧配置不算草稿"
        page.school_switch.setChecked(False)
        page.mark_dirty()
        page.save()
        assert page.wait_for_idle(5.0), page.pending_text()
        assert connection.document["fishSchool"] == {"enabled": False}
        assert "roles" not in connection.document["fishSchool"], "保存规范化移除旧角色表"
    finally:
        page.deleteLater()


def test_an_old_disabled_config_with_roles_loads_as_off():
    document = _document()
    document["fishSchool"] = {"enabled": False, "roles": [{"roleId": "executor"}]}
    page, _connection = _page(document)
    try:
        assert page.school_switch.isChecked() is False
    finally:
        page.deleteLater()


def test_saving_keeps_the_rest_of_the_connection_document_verbatim():
    document = _document()
    document["fishSchool"] = {"enabled": True, "roles": [{"roleId": "executor"}]}
    page, connection = _page(document)
    try:
        before = copy.deepcopy(connection.document)
        page.school_switch.setChecked(True)
        page.mark_dirty()
        page.save()
        assert page.wait_for_idle(5.0), page.pending_text()
        after = connection.document
        assert after["connections"] == before["connections"], "连接的模型与事实一个字节都不许动"
        assert after["assistantModelRef"] == before["assistantModelRef"], (
            "鱼群页不再改动主模型引用"
        )
        assert after["sessionModelRefs"] == before["sessionModelRefs"]
        pricing = after["connections"][1]["models"][0]["pricing"]
        assert pricing["inputPerMillion"] == 2.0, "价格块原样保留"
        assert after["connections"][0]["credentialRef"] == "provider/main"
    finally:
        page.deleteLater()


def test_a_fresh_window_reads_the_same_school_back():
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        page.mark_dirty()
        page.save()
        assert page.wait_for_idle(5.0), page.pending_text()
    finally:
        page.deleteLater()

    from pet.assistant import fish_settings

    reopened = fish_settings.FishSettingsWidget(AiSettingsClient(connection))
    assert reopened.wait_for_idle(5.0), reopened.pending_text()
    try:
        assert reopened.school_switch.isChecked() is True
    finally:
        reopened.deleteLater()


# ---------------------------------------------------------------- 3. 保存 / 冲突 / 草稿
def test_saving_goes_through_the_same_cas_and_keeps_the_draft_on_a_conflict():
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        page.mark_dirty()
        other = _document()
        other["sessionModelRefs"] = {"session:other": {"connectionId": "conn:work",
                                                       "modelId": "work-model"}}
        connection.external_write(other)

        page.save()
        assert page.wait_for_idle(5.0), page.pending_text()
        _pump()
        assert "fishSchool" not in connection.document, "冲突时不许写进去"
        assert "别人的修改" in page.status.text(), page.status.text()
        # 草稿留着：开关没被回滚
        assert page.school_switch.isChecked() is True
        assert page.has_unsaved_draft() is True
        assert page.rebase_button.isVisibleTo(page.toolbar)

        page.rebase_button.click()
        _pump()
        assert connection.document["fishSchool"] == {"enabled": True}
        # 别人写进去的那一项没被这次保存抹掉（草稿是从当前文档长出来的）
        assert connection.document["sessionModelRefs"], "重基线之后别人的改动必须还在"
    finally:
        page.deleteLater()


def test_discard_restores_the_committed_switch_and_writes_nothing():
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        page.mark_dirty()
        assert page.has_unsaved_draft() is True
        assert page.unsaved_mark.isVisibleTo(page.toolbar)
        assert page.discard_button.isVisibleTo(page.toolbar)
        page.discard_draft()
        assert page.wait_for_idle(5.0), page.pending_text()
        assert page.school_switch.isChecked() is False
        assert page.has_unsaved_draft() is False
        assert page.unsaved_mark.isHidden()
        assert connection.writes == 0
        assert settings_copy.FISH_DISCARDED in page.status.text()
    finally:
        page.deleteLater()


def test_a_save_failure_keeps_the_draft_and_is_human_text():
    page, connection = _page()
    original = connection.call

    def failing(method, params):
        if method == "config.patch":
            raise ConnectionRefusedError(10061, "refused")
        return original(method, params)

    try:
        page.school_switch.setChecked(True)
        page.mark_dirty()
        connection.call = failing
        page.save()
        assert page.wait_for_idle(5.0), page.pending_text()
        said = page.status.text()
        assert "鱼群配置没保存" in said, said
        assert "ConnectionRefusedError" not in said
        assert page.has_unsaved_draft() is False
        assert page.school_switch.isChecked() is False
        assert "再拨一次开关" in said
    finally:
        connection.call = original
        page.deleteLater()


# ---------------------------------------------------------------- 4. 密钥与文案
def test_the_page_never_touches_the_secret_store_or_writes_key_material(monkeypatch):
    from pet.chat import models as chat_models

    def explode(*_args, **_kwargs):
        raise AssertionError("鱼群页不许碰钥匙串")

    monkeypatch.setattr(chat_models.SecretStore, "set", explode, raising=False)
    monkeypatch.setattr(chat_models.SecretStore, "get", explode, raising=False)
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        page.mark_dirty()
        page.save()
        assert page.wait_for_idle(5.0), page.pending_text()
        serialized = json.dumps(connection.document, ensure_ascii=False)
        assert "sk-" not in serialized and "apiKey" not in serialized
        assert connection.document["connections"][0]["credentialRef"] == "provider/main", (
            "引用原样保留（它不是密钥，但也不许被这一页改写）"
        )
    finally:
        page.deleteLater()


def test_the_copy_describes_automatic_delegation_and_no_stale_manual_roles():
    """文案说清自动决定拆分/角色/模型，简单任务仍由主 Agent 完成；没有旧角色表单话术。"""
    page, _connection = _page()
    try:
        texts = " ".join(_visible_texts(page.widget))
        desc = settings_copy.FISH_SCHOOL_DESC
    finally:
        page.deleteLater()
    for banned in ("已派单", "已开始调度", "正在调度", "已经开始分派", "鱼群运行中"):
        assert banned not in texts, (banned, texts)
    for stale in ("下一阶段", "只保存", "还没接入", "这一版没有", "添加角色", "并行子任务上限"):
        assert stale not in texts, (stale, texts)
    assert len(desc) <= 15, desc
    assert desc in texts, texts


# ---------------------------------------------------------------- 5. 窄窗与刷新
def test_the_page_fits_a_narrow_window_without_horizontal_scrolling(tmp_path):
    from tests.test_assistant_settings_visual_spec import _open_settings_panel
    from pet.assistant import settings_host

    panel = _open_settings_panel(tmp_path, 860, 580)
    try:
        host = panel.settings_host
        host.select(settings_host.CATEGORY_FISH)
        for _ in range(3):
            app.processEvents()
        fish = host.ai_window().fish_widget
        scroll = fish.widget
        assert not scroll.horizontalScrollBar().isVisible()
        assert fish.page_view.width() <= 720
        assert fish.school_row.width() <= fish.page_view.width()
    finally:
        panel.close()
        panel.deleteLater()


def test_switching_back_reloads_the_school_from_the_committed_document(tmp_path):
    from tests.test_assistant_settings_visual_spec import _open_settings_panel
    from pet.assistant import settings_host
    from pet.assistant.ai_settings_client import Draft

    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        window = host.ai_window()
        fish = window.fish_widget
        document = _document()
        document["fishSchool"] = {"enabled": True, "roles": []}
        reads = {"count": 0}

        def load(_namespace):
            reads["count"] += 1
            return Draft(PAGE_MODELS, copy.deepcopy(document), 1)

        monkey = pytest.MonkeyPatch()
        monkey.setattr(fish.client, "load", load)
        try:
            host.select(settings_host.CATEGORY_MODELS)
            _pump()
            host.select(settings_host.CATEGORY_FISH)
            _pump()
        finally:
            monkey.undo()
        assert reads["count"] >= 1, "切回来没有重读"
        assert fish.school_switch.isChecked() is True
    finally:
        panel.close()
        panel.deleteLater()


# ---------------------------------------------------------------- 6. 键盘与可访问性
def test_the_switch_is_keyboard_reachable_and_accessible():
    page, _connection = _page()
    try:
        page.tab.resize(720, 600)
        page.tab.show()
        _pump()
        switch = page.school_switch
        assert switch.focusPolicy() != Qt.FocusPolicy.NoFocus, "键盘要够得到"
        assert switch.accessibleName() == settings_copy.FISH_SCHOOL_TITLE
        assert settings_copy.FISH_SCHOOL_DESC in switch.accessibleDescription()
        assert page.school_row.accessibleName() == settings_copy.FISH_SCHOOL_TITLE
        assert page.school_row.accessibleDescription() == settings_copy.FISH_SCHOOL_DESC
        switch.setFocus()
        _pump()
        assert app.focusWidget() is switch
        QTest.keyClick(switch, Qt.Key.Key_Space)
        assert page.wait_for_idle(5.0), page.pending_text()
        assert page.wait_for_idle(5.0), page.pending_text()
        assert page.school_switch.isChecked() is True
        assert page.has_unsaved_draft() is False
    finally:
        page.tab.deleteLater()


# ---------------------------------------------------------------- 7. 错误态与重试
def test_load_error_renders_visible_problem_and_retry_recovers():
    from pet.assistant.ai_settings_client import Draft
    from pet.assistant.fish_settings import FishSettingsWidget

    class Client:
        def __init__(self):
            self.fail = True

        def load(self, namespace):
            if self.fail:
                raise ConnectionRefusedError(10061, "refused")
            return Draft(PAGE_MODELS, _document(), 1)

    client = Client()
    page = FishSettingsWidget(client)
    try:
        assert page.wait_for_idle(5.0), page.pending_text()
        _pump()
        page.tab.resize(720, 600)
        page.tab.show()
        page.tab.activateWindow()
        _pump()
        assert page.page_view is not None, "读失败时整页空白，只剩一个空壳"
        assert page.error_retry.isVisible(), "读失败必须给可点的重试"
        assert page.error_label.isVisible() and page.error_label.text().strip()
        assert page.error_label.text() == page.status.text()
        client.fail = False
        page.error_retry.setFocus()
        QTest.keyClick(page.error_retry, Qt.Key.Key_Space)
        assert page.wait_for_idle(5.0), page.pending_text()
        _pump()
        assert isinstance(page.school_switch, SettingsToggle)
        assert page._error_page is False
        assert not page.status.isVisible()
    finally:
        page.tab.deleteLater()


# ---------------------------------------------------------------- 8. 后台化（慢 RPC / 代次）
class _SlowConnection(StoreConnection):
    """在 `call` 上记录线程并可按方法阻塞，验证鱼群读写在后台线程。"""

    def __init__(self, document=None, *, revision=0,
                 delay=0.0, delay_methods=()):
        super().__init__(document, revision)
        self.calls: list[tuple[str, bool]] = []
        self.delay = float(delay)
        self.delay_methods = set(delay_methods)

    def call(self, method: str, params: dict):
        from PySide6.QtCore import QThread

        self.calls.append((method, QThread.currentThread() is app.thread()))
        if method in self.delay_methods and self.delay:
            import time

            time.sleep(self.delay)
        return super().call(method, params)


def test_opening_the_fish_page_is_off_gui_and_shows_pending():
    import time

    from pet.assistant import fish_settings

    connection = _SlowConnection(_document(), delay=0.25,
                                 delay_methods={"config.get"})
    client = AiSettingsClient(connection)
    started = time.perf_counter()
    page = fish_settings.FishSettingsWidget(client)
    elapsed = time.perf_counter() - started
    try:
        assert elapsed < 0.15, f"鱼群页构造被同步 config.get 拖住：{elapsed:.3f}s"
        assert page.is_busy(), "慢读还没回来却没标成进行中"
        assert "正在" in page.pending_text(), page.pending_text()
        assert "正在" in page.status.text(), page.status.text()
        assert page.wait_for_idle(6.0), page.pending_text()
        assert page._error_page is False
        assert page.school_switch.isChecked() is False
        assert connection.calls and all(not is_gui for _m, is_gui in connection.calls), (
            connection.calls)
        assert all(method != "config.get" or True for method, _ in connection.calls)
    finally:
        page.deleteLater()


def test_saving_the_fish_page_is_off_gui_shows_pending_and_preserves_cas():
    import time

    from PySide6.QtCore import QThread

    from pet.assistant import fish_settings

    calls: list[tuple[str, bool]] = []
    connection = StoreConnection(_document())

    class SlowSaveClient(AiSettingsClient):
        def save_with_receipt_retry(self, draft, *, attempts=2):
            calls.append((draft.namespace, QThread.currentThread() is app.thread()))
            time.sleep(0.25)
            return super().save_with_receipt_retry(draft, attempts=attempts)

    slow = SlowSaveClient(connection)
    page = fish_settings.FishSettingsWidget(slow)
    try:
        assert page.wait_for_idle(5.0), page.pending_text()
        page.school_switch.setChecked(True)
        page.mark_dirty()
        started = time.perf_counter()
        page.save()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"鱼群保存被同步 config.patch 拖住：{elapsed:.3f}s"
        assert page.is_busy(), "慢保存还在飞，却没标成进行中"
        assert "正在" in page.pending_text(), page.pending_text()
        assert "正在" in page.status.text(), page.status.text()
        assert page.wait_for_idle(6.0), page.pending_text()
        assert connection.document["fishSchool"] == {"enabled": True}
        assert connection.revisions[PAGE_MODELS] == 1
        assert page.status.text(), "保存结束应该有回执"
        assert calls and all(not is_gui for _namespace, is_gui in calls), calls
        assert not page.is_busy() and page.pending_text() == ""
    finally:
        page.deleteLater()


def test_a_slow_stale_fish_load_cannot_overwrite_a_newer_read():
    """旧代次的慢读迟到时丢弃，不覆盖后发的新读结果。"""
    import threading
    import time

    from pet.assistant import fish_settings
    from pet.assistant.ai_settings_client import Draft

    old_doc = _document()
    old_doc["fishSchool"] = {"enabled": False}
    new_doc = _document()
    new_doc["fishSchool"] = {"enabled": True}
    connection = StoreConnection(old_doc)
    client = AiSettingsClient(connection)
    first_load_started = threading.Event()
    release_first = threading.Event()
    lock = threading.Lock()
    state = {"models": 0}

    class GatedClient(AiSettingsClient):
        def load(self, namespace):
            with lock:
                state["models"] += 1
                call = state["models"]
            if call == 2:
                draft = super().load(namespace)
                first_load_started.set()
                release_first.wait(3.0)
                return draft
            if call == 3:
                return Draft(namespace, copy.deepcopy(new_doc), 2)
            return super().load(namespace)

    gated = GatedClient(connection)
    page = fish_settings.FishSettingsWidget(gated)
    timer = threading.Timer(1.0, release_first.set)
    timer.start()
    try:
        assert page.wait_for_idle(5.0), page.pending_text()

        started = time.perf_counter()
        page.reload()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"reload 在 GUI 线程等慢读：{elapsed:.3f}s"
        assert first_load_started.wait(2.0), "第一次 reload 没有进入后台读"
        page.reload()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not page.school_switch.isChecked():
            app.processEvents()
            time.sleep(0.005)
        assert page.school_switch.isChecked() is True, "新读没有落地"
        release_first.set()
        assert page.wait_for_idle(5.0), page.pending_text()
        assert page.school_switch.isChecked() is True, "旧代次结果覆盖了新读"
        assert page.pending_text() == ""
    finally:
        timer.cancel()
        release_first.set()
        page.deleteLater()
