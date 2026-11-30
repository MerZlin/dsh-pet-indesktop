# -*- coding: utf-8 -*-
"""页内鱼群设置：开关、四类角色、每角色模型、自定义角色、价格/实测摘要（F1 Task 3）。

设计权威：`D:/dsh-pet-4.5/docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md`
§4.1（角色目录）、§4.2（事实/价格/评测）、§7.2（只呈现真实数量）、§13.1（历史存快照）。
计划：`D:/dsh-pet-4.5/docs/plans/FISH-SCHOOL-F1-ROLE-CONFIG-2026-11-22.md` Task 3。

这一份钉的是**配置偏好页**的合同，不是执行链（F2/F3 才接 provider 与批量 spawn）：

1. 鱼群是助手设置页里的**一类**（`settings_host` 的左列与页签），不是新窗口、不是弹窗；
2. 默认关；开关、四类内置角色、每角色模型、自定义角色（添加/停用/说明）都能存能读回；
3. 主脑那一格**就是** `assistantModelRef`（保存时两处一起写）；其它角色只写自己的
   `modelRef`，互不串；
4. 保存走同一个 `AiSettingsClient` 的 CAS；冲突留草稿并给"以我的为准"；新窗口读回同一份；
5. 密钥永不进文档（这一页根本不碰钥匙串）；
6. 文案不许暗示"开启后已开始调度"，也不许留下"只保存配置/下一阶段接入"这类过期话
   （F3 起批量派发与排队都真的存在，见 `test_assistant_fish_runtime.py`）。

数据层（`fish_catalog`）的判据在 `tests/test_assistant_fish_catalog.py`；这里只在真正
需要"页面上读到的那句话"时引用它。
"""
from __future__ import annotations

import copy
import json
import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QAbstractScrollArea,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from pet.assistant import fish_catalog  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    PAGE_EXECUTION,
    PAGE_MODELS,
    AiSettingsClient,
)
from pet.assistant.settings_rows import SettingsPage  # noqa: E402
from pet.assistant.settings_visual import SettingsCombo, SettingsToggle  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 4) -> None:
    for _ in range(times):
        app.processEvents()


# ---------------------------------------------------------------- 替身服务端
class StoreConnection:
    """按 `config_service` 的语义应答：`config.get` / `config.patch`（CAS + 同 id 重放）。

    真实的 CAS 判断仍由 `AiSettingsClient` 做——这里只模拟服务端那一侧：revision 落后就
    conflict、同一个 mutationId 再发就回放原结果、合法文档才写盘。

    **按 namespace 分开存**（F3 Task 3）：鱼群与主脑模型引用住在 `harness.connections`，
    并行子任务上限住在 `harness.execution`——它们各有 revision，一次保存是两次 CAS。
    `.document` / `.revision` 仍旧指 connections 那一份（既有用例一字未改）；
    `.execution` 是第二份。
    """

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

    # 外部写者（模拟"另一个窗口先存了"）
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
                        # 成对声明：Harness 的角色工厂要求窗口 + 输出都在
                        # （`UndeclaredLimits`），只有窗口的模型派不出去。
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


def _page(document=None, *, revision=0, execution=None, execution_revision=0):
    """一份页面 + 它背后的替身服务端（真 `AiSettingsClient`，真 CAS，两份文档）。"""
    from pet.assistant import fish_settings

    connection = StoreConnection(
        document if document is not None else _document(), revision,
        execution=execution, execution_revision=execution_revision)
    client = AiSettingsClient(connection)
    page = fish_settings.FishSettingsWidget(client)
    return page, connection


def _rows(page):
    return {row.role_id: row for row in page.role_rows}


def _choose(combo: QComboBox, model_id: str) -> None:
    for index in range(combo.count()):
        data = combo.itemData(index)
        if data and data[1] == model_id:
            combo.setCurrentIndex(index)
            return
    raise AssertionError(f"下拉里没有 {model_id}：{[combo.itemText(i) for i in range(combo.count())]}")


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
        # 页内嵌，不是弹出窗：它住在窗口的页签里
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


# ---------------------------------------------------------------- 2. 开关与四类角色
def test_the_school_switch_is_off_by_default_and_is_written_as_a_boolean():
    page, connection = _page()
    try:
        assert isinstance(page.school_switch, SettingsToggle)
        assert page.school_switch.isChecked() is False, "默认关"
        page.save()
        document = connection.document
        assert document["fishSchool"]["enabled"] is False
    finally:
        page.deleteLater()


def test_the_four_built_in_roles_are_listed_before_anything_is_saved():
    page, _connection = _page()
    try:
        ids = [row.role_id for row in page.role_rows]
        assert ids == ["coordinator", "executor", "planner", "reviewer"], ids
        kinds = [row.kind for row in page.role_rows]
        assert kinds == ["coordinator", "executor", "planner", "reviewer"]
        assert [row.name for row in page.role_rows] == [
            "主脑肥鱼", "力工肥鱼", "策划肥鱼", "审核肥鱼"]
        for row in page.role_rows:
            assert isinstance(row.model_combo, SettingsCombo)
        # 主脑那一格读的就是 `assistantModelRef`（设计 §4.1）；其余三张一个都不许预填
        assert _rows(page)["coordinator"].selected_pair() == ("conn:main", "main-model")
        for role_id in ("executor", "planner", "reviewer"):
            assert _rows(page)[role_id].selected_pair() is None, (
                f"{role_id} 没有选模型时不许替用户选一个")
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 3. 每角色模型
def test_each_role_writes_only_its_own_model_reference():
    page, connection = _page()
    try:
        rows = _rows(page)
        _choose(rows["executor"].model_combo, "work-model")
        _choose(rows["planner"].model_combo, "review-model")
        page.save()
        roles = {role["roleId"]: role for role in connection.document["fishSchool"]["roles"]}
        assert roles["executor"]["modelRef"] == {
            "connectionId": "conn:work", "modelId": "work-model",
            "protocol": "anthropic_messages"}
        assert roles["planner"]["modelRef"] == {
            "connectionId": "conn:work", "modelId": "review-model",
            "protocol": "anthropic_messages"}
        assert roles["reviewer"]["modelRef"] is None, "没选的角色不许被顺带写上"
        # 主脑没动 → 主模型引用原样
        assert connection.document["assistantModelRef"]["modelId"] == "main-model"
    finally:
        page.deleteLater()


def test_the_coordinator_row_is_the_main_model_and_stays_in_sync():
    page, connection = _page()
    try:
        rows = _rows(page)
        assert rows["coordinator"].selected_pair() == ("conn:main", "main-model"), (
            "主脑那一格读的就是 assistantModelRef"
        )
        _choose(rows["coordinator"].model_combo, "work-model")
        page.save()
        written = connection.document
        main_ref = written["assistantModelRef"]
        assert (main_ref["connectionId"], main_ref["modelId"]) == ("conn:work", "work-model")
        coordinator = next(role for role in written["fishSchool"]["roles"]
                           if role["roleId"] == "coordinator")
        assert coordinator["modelRef"] == main_ref, "两处必须逐字段相同（一份真值）"

        # 换一个非主脑角色不会动主模型
        page.reload()
        _choose(_rows(page)["reviewer"].model_combo, "review-model")
        page.save()
        assert connection.document["assistantModelRef"]["modelId"] == "work-model"
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 4. 自定义角色 / 停用 / 说明
def test_a_custom_role_can_be_added_disabled_and_carries_instructions():
    page, connection = _page()
    try:
        page.add_button.click()
        _pump()
        assert len(page.role_rows) == 5
        custom = page.role_rows[-1]
        assert custom.kind == "custom"
        assert custom.role_id.startswith("custom"), custom.role_id
        assert custom.role_id not in {"coordinator", "executor", "planner", "reviewer"}
        custom.name_edit.setText("中文润色")
        custom.instructions_edit.setText("只改措辞，不改事实。")
        _choose(custom.model_combo, "work-model")
        _rows(page)["executor"].enabled_switch.setChecked(False)
        page.save()

        written = {role["roleId"]: role for role in connection.document["fishSchool"]["roles"]}
        assert written[custom.role_id]["name"] == "中文润色"
        assert written[custom.role_id]["kind"] == "custom"
        assert written[custom.role_id]["instructions"] == "只改措辞，不改事实。"
        assert written[custom.role_id]["modelRef"]["modelId"] == "work-model"
        assert written["executor"]["enabled"] is False
        assert written["executor"]["instructions"] == ""
        assert written["planner"]["enabled"] is True

        # 读回：新窗口（新 client、同一份服务端文档）看到的是同一份
        page.reload()
        again = {row.role_id: row for row in page.role_rows}
        assert again[custom.role_id].name_edit.text() == "中文润色"
        assert again["executor"].enabled_switch.isChecked() is False
    finally:
        page.deleteLater()


def test_a_second_custom_role_gets_its_own_id():
    page, connection = _page()
    try:
        page.add_button.click()
        page.add_button.click()
        _pump()
        ids = [row.role_id for row in page.role_rows]
        assert len(ids) == len(set(ids)), ids
        page.save()
        written = [role["roleId"] for role in connection.document["fishSchool"]["roles"]]
        assert len(written) == len(set(written))
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 5. 事实摘要如实
def test_facts_price_and_evaluation_are_shown_with_unknowns_named():
    from pet.assistant import fish_catalog

    page, _connection = _page()
    try:
        rows = _rows(page)
        _choose(rows["executor"].model_combo, "work-model")
        _pump()
        work_text = rows["executor"].facts_text()
        assert "上下文 33k" in work_text, work_text  # 复审 P1：窗口也走紧凑尺
        assert "图片 不支持" in work_text, work_text
        assert "CNY" in rows["executor"].pricing_text(), rows["executor"].pricing_text()
        assert "12 次里 9 次通过" in rows["executor"].evaluation_text()
        # 披露区那两行带前缀（"价格：…" / "实测：…"），读起来是一件事
        assert rows["executor"].evaluation_label.text().startswith("实测：")
        assert rows["executor"].price_label.text().startswith("价格：")
        # 没有价目/实测时，那一句自成一句（不加前缀，免得同一个词说两遍）
        assert rows["planner"].price_label.text() == fish_catalog.PRICING_UNKNOWN_TEXT
        assert rows["planner"].evaluation_label.text() == fish_catalog.EVALUATION_UNKNOWN_TEXT
        # 未选模型的角色：三项都说未知，不许出现 0
        planner_row = rows["planner"]
        assert planner_row.pricing_text() == fish_catalog.PRICING_UNKNOWN_TEXT
        assert planner_row.evaluation_text() == fish_catalog.EVALUATION_UNKNOWN_TEXT
        # 选了 bare-model（facts 空、无价格无实测）
        _choose(planner_row.model_combo, "review-model")
        _pump()
        assert planner_row.pricing_text() == fish_catalog.PRICING_UNKNOWN_TEXT
        assert planner_row.evaluation_text() == fish_catalog.EVALUATION_UNKNOWN_TEXT
        assert "0 元" not in planner_row.summary_text(), planner_row.summary_text()
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 6. 保存 / 冲突 / 重启
def test_saving_goes_through_the_same_cas_and_keeps_the_draft_on_a_conflict():
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        _choose(_rows(page)["executor"].model_combo, "work-model")
        # 另一个写者先存了（同一份文档、revision +1）
        other = _document()
        other["sessionModelRefs"] = {"session:other": {"connectionId": "conn:work",
                                                       "modelId": "work-model"}}
        connection.external_write(other)

        page.save()
        _pump()
        assert "fishSchool" not in connection.document, "冲突时不许写进去"
        assert "别人的修改" in page.status.text(), page.status.text()
        # 草稿留着：开关与选择都没被回滚
        assert page.school_switch.isChecked() is True
        assert _rows(page)["executor"].selected_pair() == ("conn:work", "work-model")
        assert page.rebase_button.isVisibleTo(page.toolbar)

        page.rebase_button.click()
        _pump()
        assert connection.document["fishSchool"]["enabled"] is True
        assert {role["roleId"]: role for role in connection.document["fishSchool"]["roles"]}[
            "executor"]["modelRef"]["modelId"] == "work-model"
        # 别人写进去的那一项没被这次保存抹掉（草稿是从当前文档长出来的）
        assert connection.document["sessionModelRefs"], "重基线之后别人的改动必须还在"
    finally:
        page.deleteLater()


def test_a_fresh_window_reads_the_same_school_back():
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        _choose(_rows(page)["reviewer"].model_combo, "review-model")
        _rows(page)["planner"].instructions_edit.setText("先给方案再动手")
        page.save()
    finally:
        page.deleteLater()

    from pet.assistant import fish_settings

    reopened = fish_settings.FishSettingsWidget(AiSettingsClient(connection))
    try:
        assert reopened.school_switch.isChecked() is True
        rows = _rows(reopened)
        assert rows["reviewer"].selected_pair() == ("conn:work", "review-model")
        assert rows["planner"].instructions_edit.text() == "先给方案再动手"
    finally:
        reopened.deleteLater()


def test_saving_keeps_the_rest_of_the_connection_document_verbatim():
    page, connection = _page()
    try:
        before = copy.deepcopy(connection.document)
        _choose(_rows(page)["executor"].model_combo, "work-model")
        page.save()
        after = connection.document
        assert after["connections"] == before["connections"], "连接的模型与事实一个字节都不许动"
        assert after["sessionModelRefs"] == before["sessionModelRefs"]
        pricing = after["connections"][1]["models"][0]["pricing"]
        assert pricing["inputPerMillion"] == 2.0, "价格块原样保留"
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 7. 密钥与文案
def test_the_page_never_touches_the_secret_store_or_writes_key_material(monkeypatch):
    from pet.chat import models as chat_models

    def explode(*_args, **_kwargs):
        raise AssertionError("鱼群页不许碰钥匙串")

    monkeypatch.setattr(chat_models.SecretStore, "set", explode, raising=False)
    monkeypatch.setattr(chat_models.SecretStore, "get", explode, raising=False)
    page, connection = _page()
    try:
        page.school_switch.setChecked(True)
        _choose(_rows(page)["executor"].model_combo, "work-model")
        page.save()
        serialized = json.dumps(connection.document, ensure_ascii=False)
        assert "sk-" not in serialized and "apiKey" not in serialized
        assert connection.document["connections"][0]["credentialRef"] == "provider/main", (
            "引用原样保留（它不是密钥，但也不许被这一页改写）"
        )
    finally:
        page.deleteLater()


def test_the_copy_never_claims_dispatch_is_already_running():
    """文案说的是**能力**，不是"现在正在跑"；也不许留 F2 之前那句过期话。"""
    page, _connection = _page()
    try:
        texts = " ".join(_visible_texts(page.widget))
    finally:
        page.deleteLater()
    for banned in ("已派单", "已开始调度", "正在调度", "已经开始分派", "鱼群运行中"):
        assert banned not in texts, (banned, texts)
    for stale in ("下一阶段", "只保存", "还没接入", "这一版没有"):
        assert stale not in texts, f"这段文案已经过期（F3 起批量派发与排队都真的存在）：{stale}"
    assert "一次能派好几个" in texts and "排队" in texts, texts


# ---------------------------------------------------------------- 8. 窄窗与刷新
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
        for row in fish.role_rows:
            assert row.widget.width() <= fish.page_view.width()
    finally:
        panel.close()
        panel.deleteLater()


def test_switching_back_reloads_the_school_from_the_committed_document(tmp_path):
    from tests.test_assistant_settings_visual_spec import _open_settings_panel
    from pet.assistant import settings_host

    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        window = host.ai_window()
        fish = window.fish_widget
        document = _document()
        document["fishSchool"] = {
            "enabled": True,
            "roles": [
                {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
                 "modelRef": None, "enabled": True, "instructions": ""},
                {"roleId": "custom:9", "name": "第九个", "kind": "custom",
                 "modelRef": None, "enabled": True, "instructions": ""},
            ],
        }
        # 切回来要真的重读一次（`_RELOAD_ATTR` 那条）：把 `load` 换成读一份新文档
        from pet.assistant.ai_settings_client import Draft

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
        assert [row.role_id for row in fish.role_rows] == ["executor", "custom:9"]
        assert fish.school_switch.isChecked() is True
    finally:
        panel.close()
        panel.deleteLater()


# ------------------- 9. 凭据可用性：目录 ready ≠ 有 key（F2 Task 3 复审）
#: 复审发现的形态：页面只看目录（模型在册就画「可用」），缺 `credentialRef` 或钥匙串里
#: 没有 key 的角色照样显示可用，直到 spawn 才被 Rust 拒掉。修法不是把两件事合成一件，
#: 而是**合并显示、分开记账**：`fishSchool` 一个字节都不改（凭据状态不是配置）。

KEY_MAIN = "sk-main-fishpage-only"
KEY_WORK = "sk-work-fishpage-only"


def _role_document(*, drop_work_ref: bool = False) -> dict:
    """带 `fishSchool` 的一份文档：主脑 → conn:main，力工 → conn:work，另加一行未选模型。

    凭据状态只对"目录 ready 的行"有意义（`fish_catalog.merged_state`），所以这一组用例
    必须先让角色真的**选了模型**——没有 `fishSchool` 时页面画的是四张骨架（`modelRef` 空）。
    """
    document = _document()
    if drop_work_ref:
        document["connections"][1].pop("credentialRef")
    document["fishSchool"] = {
        "enabled": True,
        "roles": [
            {"roleId": "coordinator", "name": "主脑肥鱼", "kind": "coordinator",
             "modelRef": {"connectionId": "conn:main", "modelId": "main-model"},
             "enabled": True, "instructions": ""},
            {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
             "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
             "enabled": True, "instructions": ""},
            {"roleId": "custom:1", "name": "还没配", "kind": "custom",
             "modelRef": None, "enabled": True, "instructions": ""},
        ],
    }
    return document


@pytest.fixture
def keychain(monkeypatch):
    """把钥匙串换成可写的替身（`available` 也一起换：真后端在这台机器上可能没有）。"""
    from pet.chat import models

    keys = {"provider/main": KEY_MAIN, "provider/work": KEY_WORK}
    monkeypatch.setattr(models.SecretStore, "available", property(lambda self: True),
                        raising=True)
    monkeypatch.setattr(models.SecretStore, "get",
                        lambda self, reference: keys.get(str(reference or ""), ""),
                        raising=True)
    return keys


def _page_with_checker(document=None, checker=None):
    from pet.assistant import fish_settings

    connection = StoreConnection(document if document is not None else _role_document())
    page = fish_settings.FishSettingsWidget(AiSettingsClient(connection),
                                            credential_checker=checker)
    return page, connection


def _state_of(page, role_id: str) -> str:
    """这一行**屏上**的状态词（描述**第一行**的第二段）。

    2026-11-23（P2 #7）起默认行只说"职责 · 状态"：能力事实搬进披露区，所以第二行可能是
    "去「模型」页…"这类下一步。这里因此按**第一行**取，不把第二行算进状态词。

    2026-11-25（状态色批）起状态词那一格包着带色的 `<span>`（上屏形态），所以先剥标签
    再比词——比的是**屏上那句话**，不是控件里存的原文。
    """
    description = re.sub(r"<[^>]+>", "", _rows(page)[role_id].row.desc_label.text())
    first = description.splitlines()[0] if description else ""
    return first.split(" · ")[1] if " · " in first else first


def test_a_role_whose_connection_has_a_key_is_available(keychain):
    """有 key：状态是「可用」，没有任何补密钥提示。"""
    page, _connection = _page(_role_document())
    try:
        _pump()
        for role_id in ("coordinator", "executor"):
            assert _state_of(page, role_id) == "可用", _rows(page)[role_id].summary_text()
            assert "模型」页" not in _rows(page)[role_id].row.desc_label.text()
    finally:
        page.deleteLater()


def test_the_state_word_carries_its_own_colour(keychain):
    """状态词那一格按四类语义上色：绿=好、红=真的坏了、墨=不适用（2026-11-25 状态色批）。

    改前整行都是 `INK_3` 灰字："可用"与"缺密钥"在屏上只有词不一样、颜色一模一样，用户
    那句"混成一团、没有明确区分"就是这一行。现在**只染状态词**，而且成功那支是
    `theme.SUCCESS`（自己的一支绿），不是主色。
    """
    from pet.assistant import theme

    keychain.pop("provider/work")
    page, _connection = _page(_role_document())
    try:
        _pump()
        ready = _rows(page)["coordinator"].row.desc_label.text()
        assert f"color:{theme.SUCCESS}" in ready, ready
        assert f"color:{theme.WATER}" not in ready, "成功不许再退回主色（这就是本批要修的病根）"

        missing = _rows(page)["executor"].row.desc_label.text()
        assert f"color:{theme.INLINE_FAILURE}" in missing, missing
        # 只染状态词那一格：行动指令那句是纯文本，整句染色会把"去哪儿补"也读成报警。
        assert missing.count("<span") == 1, missing

        unconfigured = _rows(page)["custom:1"].row.desc_label.text()
        assert f"color:{theme.INK}" in unconfigured, unconfigured
        assert f"color:{theme.INLINE_FAILURE}" not in unconfigured, (
            "「还没有选模型」是还没配，不是坏了：它说墨色")
    finally:
        page.deleteLater()


def test_a_role_without_a_key_says_so_and_points_at_the_model_page(keychain):
    """钥匙串里没有这把 key：状态是「缺密钥」，并明说去哪儿补——只给连接身份，不给值。"""
    keychain.pop("provider/work")
    page, _connection = _page(_role_document())
    try:
        _pump()
        row = _rows(page)["executor"]           # 力工 → conn:work
        assert _state_of(page, "executor") == "缺密钥", row.summary_text()
        hint = row.row.desc_label.text()
        assert "「模型」页" in hint, hint
        assert "力工连接" in hint, hint          # 连接身份（label），不是凭据条目
        assert "provider/work" not in hint, hint
        assert KEY_MAIN not in hint and KEY_WORK not in hint, hint
        # 有 key 的那一行不受影响
        assert _state_of(page, "coordinator") == "可用"
    finally:
        page.deleteLater()


def test_a_connection_without_a_credential_reference_is_a_missing_key(keychain):
    """连接连 `credentialRef` 都没有：同样是「缺密钥」，不是「可用」。"""
    page, _connection = _page(_role_document(drop_work_ref=True))
    try:
        _pump()
        assert _state_of(page, "executor") == "缺密钥", _rows(page)["executor"].summary_text()
        assert "力工连接" in _rows(page)["executor"].row.desc_label.text()
    finally:
        page.deleteLater()


def test_a_failed_credential_read_shows_unknown_not_available(keychain, monkeypatch):
    """读钥匙串失败：显示「密钥未知」——既不装成可用，也不说成缺密钥。"""
    from pet.chat import models

    def broken(_self, _reference):
        raise RuntimeError("keychain backend is down")

    monkeypatch.setattr(models.SecretStore, "get", broken, raising=True)
    page, _connection = _page(_role_document())
    try:
        _pump()
        row = _rows(page)["executor"]
        assert _state_of(page, "executor") == "密钥未知", row.summary_text()
        assert "模型」页" not in row.row.desc_label.text(), "未知不该给补密钥的行动指令"
        assert "可用" not in _state_of(page, "executor")
    finally:
        page.deleteLater()


def test_the_host_path_defers_the_keychain_read_until_the_page_is_shown():
    """宿主那条路（`settings_host` 用 `build_deferred_widget`）构造期**不读**钥匙串。"""
    from pet.assistant import fish_settings

    calls: list[int] = []

    def checker(_document):
        calls.append(1)
        return {"conn:main": fish_catalog.CREDENTIAL_PRESENT,
                "conn:work": fish_catalog.CREDENTIAL_PRESENT}

    connection = StoreConnection(_role_document())
    page = fish_settings.build_deferred_widget(AiSettingsClient(connection),
                                               credential_checker=checker)
    try:
        assert calls == [], "构造这一页就扫了一遍钥匙串（开窗要先等那段导入）"
        page.refresh_credentials_after_show()
        _pump()
        assert len(calls) == 1, calls
        assert _state_of(page, "executor") == "可用"
        # 同一次显示只补一拍：再排一次不会重读
        page.refresh_credentials_after_show()
        _pump()
        assert len(calls) == 1, calls
    finally:
        page.deleteLater()


def test_a_directly_built_page_reads_once_right_away():
    """直接构造（测试/其它入口）与改动前一致：构造完就有一份真实状态。"""
    calls: list[int] = []

    def checker(_document):
        calls.append(1)
        return {"conn:main": fish_catalog.CREDENTIAL_PRESENT,
                "conn:work": fish_catalog.CREDENTIAL_MISSING_KEY}

    page, _connection = _page_with_checker(checker=checker)
    try:
        assert len(calls) == 1, calls
        assert _state_of(page, "executor") == "缺密钥"
    finally:
        page.deleteLater()


def test_an_injected_checker_is_used_instead_of_the_real_keychain(monkeypatch):
    """可注入 checker（测试/渲染用）；注入时**不碰**真实 `SecretStore`。"""
    from pet.chat import models

    def refuse(*_args, **_kwargs):
        raise AssertionError("注入了 checker 却还在读真实钥匙串")

    monkeypatch.setattr(models.SecretStore, "get", refuse, raising=True)
    page, _connection = _page_with_checker(
        checker=lambda _document: {"conn:main": fish_catalog.CREDENTIAL_PRESENT,
                                   "conn:work": fish_catalog.CREDENTIAL_MISSING_KEY})
    try:
        assert _state_of(page, "coordinator") == "可用"
        assert _state_of(page, "executor") == "缺密钥"
    finally:
        page.deleteLater()


def test_the_production_default_checker_goes_through_the_real_secret_store(keychain):
    """不注入时走真实那条路（`SecretStore` → 状态词），不是另一套凭据存储。"""
    from pet.assistant import fish_settings, harness_session

    document = _role_document()
    states = fish_settings._default_credential_checker(document)
    assert states["conn:main"] == fish_catalog.CREDENTIAL_PRESENT
    assert states["conn:work"] == fish_catalog.CREDENTIAL_PRESENT
    # 与 Harness 起进程时那一次读是同一份判断（不是两套"什么算有 key"）
    assert states == harness_session.connection_credential_states(document)
    # 拿掉凭据条目：同一条路给出 missing_ref，而不是"没有这把 key 就算可用"
    without_ref = _role_document(drop_work_ref=True)
    assert (fish_settings._default_credential_checker(without_ref)["conn:work"]
            == fish_catalog.CREDENTIAL_MISSING_REF)


def test_saving_refreshes_the_credential_state(keychain):
    """保存后刷新：补上 key 之后（模型页那一侧的动作），这一行从「缺密钥」变「可用」。"""
    keychain.pop("provider/work")
    page, connection = _page(_role_document())
    try:
        _pump()
        assert _state_of(page, "executor") == "缺密钥"
        keychain["provider/work"] = "sk-work-补上了"
        page.school_switch.setChecked(True)      # 一次真实保存
        page.save()
        _pump()
        assert connection.writes >= 1, "这次保存没有写盘"
        assert _state_of(page, "executor") == "可用", _rows(page)["executor"].summary_text()
    finally:
        page.deleteLater()


def test_a_model_without_both_limits_says_so_and_points_at_the_facts_editor(keychain):
    """额度没成对声明：页面也不许说「可用」——那一派出 Harness 就拒（`UndeclaredLimits`）。"""
    document = _role_document()
    document["connections"][0]["models"][0]["facts"].pop("maxOutputTokens")
    page, _connection = _page(document)
    try:
        _pump()
        row = _rows(page)["coordinator"]
        assert _state_of(page, "coordinator") == "没声明上下文/输出", row.summary_text()
        hint = row.row.desc_label.text()
        # AUTO-MODEL Task B：模型页那一块改成「能力与窗口」，而且**只**让用户补窗口
        # （那一页已经没有「最大输出」输入了）。指向必须跟着改，否则用户按这句话过去
        # 找不到那个入口；同时**不许**承诺"最大输出自动决定"——那条派生在 Task A。
        assert "「模型」页" in hint and "上下文窗口" in hint, hint
        assert "最大输出自动" not in hint, hint
        assert "main-model" in hint, hint
    finally:
        page.deleteLater()


def test_the_credential_state_never_rewrites_the_fish_school_document(keychain):
    """合并显示**不改写**文档：角色行与连接上的 `credentialRef` 一个字节都不动。"""
    keychain.pop("provider/work")
    document = _role_document()
    page, connection = _page(document)
    try:
        _pump()
        composed = page.compose()
        assert composed["fishSchool"]["roles"] == page._entries_from_rows()
        assert composed["fishSchool"]["enabled"] is True
        for connection_row in composed["connections"]:
            assert "credentialState" not in connection_row
            assert "hasKey" not in connection_row
        assert composed["connections"][1]["credentialRef"] == "provider/work"
        assert "缺密钥" not in json.dumps(composed, ensure_ascii=False), (
            "展示用的状态词被写进了文档")
        page.save()
        _pump()
        assert "缺密钥" not in json.dumps(connection.document, ensure_ascii=False)
    finally:
        page.deleteLater()


# ---------------------------------------------------------------- 9. 并行子任务上限（第二份文档、第二次 CAS）
def _choose_children(page, value) -> None:
    combo = page.children_combo
    for index in range(combo.count()):
        if combo.itemData(index) == value:
            combo.setCurrentIndex(index)
            return
    raise AssertionError(
        f"下拉里没有 {value!r}：{[combo.itemData(i) for i in range(combo.count())]}")


def test_the_children_cap_is_a_second_document_and_is_left_unwritten_when_unset():
    """文档里没有 `taskChildren` ⇒ 这一页不写这个键（服务端用它自己的启动值）。"""
    page, connection = _page()
    try:
        assert page.stated_children() is None
        assert page.children_combo.currentData() is None, "默认是「跟随默认（没设）」"
        page.school_switch.setChecked(True)
        page.save()
        _pump()
        assert connection.document["fishSchool"]["enabled"] is True, "鱼群那一半照常写"
        assert connection.execution is None, "没设过就不许写执行文档"
        assert connection.revisions[PAGE_EXECUTION] == 0
    finally:
        page.deleteLater()


def test_choosing_a_cap_writes_the_execution_document_and_nothing_else():
    page, connection = _page()
    try:
        before = copy.deepcopy(connection.document)
        _choose_children(page, 3)
        page.save()
        _pump()
        assert connection.execution["taskChildren"] == 3, connection.execution
        assert connection.revisions[PAGE_EXECUTION] == 1
        assert connection.document["connections"] == before["connections"], "连接一个字节都不动"
        assert "taskChildren" not in connection.document, "上限不许写进鱼群那份文档"
        assert "fishSchool" not in connection.execution
        page.reload()
        _pump()
        assert page.children_combo.currentData() == 3, "读回来还是那一个数"
        assert "并行子任务上限已保存" in page.status.text(), page.status.text()
    finally:
        page.deleteLater()


def test_a_stored_zero_is_shown_as_zero_and_left_alone():
    """0 是"不给子任务"这个选择，不是"没设"：照实显示，也不替用户改回 1。"""
    page, connection = _page(execution={"workspace": {"workspaceId": "ws:1"},
                                        "taskChildren": 0}, execution_revision=2)
    try:
        assert page.stated_children() == 0
        assert page.children_combo.currentData() == 0
        texts = [page.children_combo.itemText(index)
                 for index in range(page.children_combo.count())]
        assert "不给子任务（0）" in texts, texts
        page.save()
        _pump()
        assert connection.execution["taskChildren"] == 0
        assert connection.revisions[PAGE_EXECUTION] == 2, "没动它就不许写"
        assert connection.execution["workspace"] == {"workspaceId": "ws:1"}, (
            "执行文档的其余键原样搬回")
    finally:
        page.deleteLater()


def test_a_half_saved_fish_school_is_visible_when_the_cap_conflicts():
    """两半不是一次事务：鱼群成了、上限冲突 ⇒ 状态行必须两边都说到。"""
    page, connection = _page()
    try:
        _choose_children(page, 2)
        # 另一个窗口先写了执行文档（revision 前进），这次上限必然冲突。
        connection.external_execution_write({"workspace": {"workspaceId": "ws:panel"},
                                            "taskChildren": 4})
        page.save()
        _pump()
        assert connection.document["fishSchool"] is not None, "鱼群那一半照常提交"
        text = page.status.text()
        assert "鱼群配置已保存" in text, text
        assert "并行子任务上限没写进去" in text, text
        assert connection.execution["taskChildren"] == 4, "冲突不写盘"
        assert page.rebase_button.isVisibleTo(page.toolbar)
        # 「以我的为准」只重基线执行那一份，再存一次就写进去
        page.rebase_button.click()
        _pump()
        assert connection.execution["taskChildren"] == 2, connection.execution
        assert connection.execution["workspace"] == {"workspaceId": "ws:panel"}, (
            "重基线之后别人写进去的键必须还在")
    finally:
        page.deleteLater()


def test_a_half_saved_cap_is_visible_when_the_fish_school_conflicts():
    page, connection = _page()
    try:
        _choose_children(page, 3)
        other = _document()
        other["sessionModelRefs"] = {"session:other": {"connectionId": "conn:work",
                                                       "modelId": "work-model"}}
        connection.external_write(other)
        page.save()
        _pump()
        text = page.status.text()
        assert "并行子任务上限已保存" in text, text
        assert "鱼群配置没写进去" in text, text
        assert "fishSchool" not in connection.document, "冲突的那一半不写盘"
        assert connection.execution["taskChildren"] == 3, "另一份文档照常写入"
        assert page.rebase_button.isVisibleTo(page.toolbar)
        page.rebase_button.click()
        _pump()
        assert connection.document["fishSchool"]["enabled"] is False
        assert connection.document["sessionModelRefs"], "别人写进去的那一项没被抹掉"
    finally:
        page.deleteLater()


def test_the_children_row_really_draws_its_control(tmp_path):
    """行内下拉必须是"看得见的一格"：`Ignored` 横向策略在行结构里会被压成 0 宽。"""
    from tests.test_assistant_settings_visual_spec import _open_settings_panel
    from pet.assistant import settings_host

    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        host = panel.settings_host
        host.select(settings_host.CATEGORY_FISH)
        for _ in range(4):
            app.processEvents()
        fish = host.ai_window().fish_widget
        combo = fish.children_combo
        assert combo.isVisibleTo(fish.widget), "并行子任务上限那一格没上屏"
        assert combo.width() >= 120, f"那一格只有 {combo.width()}px，等于没画"
    finally:
        panel.close()
        panel.deleteLater()


def test_a_saved_school_keeps_the_cap_choice_when_the_execution_write_fails():
    """鱼群成了、上限**普通失败**（不是 CAS 冲突）：只重读鱼群那一份，上限的草稿留着。

    整页重读会把用户刚选的上限按旧的已提交值填回去（"我选了 3，一保存变回没设"）——
    这一条钉住"失败的那一半草稿不许被重读抹掉"。
    """
    page, connection = _page()
    original = connection.call

    def failing(method, params):
        if method == "config.patch" and params.get("namespace") == PAGE_EXECUTION:
            raise RuntimeError("回执丢了（模拟传输失败）")
        return original(method, params)

    try:
        _choose_children(page, 3)
        connection.call = failing
        page.save()
        _pump()
        text = page.status.text()
        assert "鱼群配置已保存" in text, text
        assert "并行子任务上限没保存" in text, text
        # 上限那一半真的没写盘，而且**用户选的那个 3 还在**
        assert connection.execution is None, "失败的那一半不许有半份文档落盘"
        assert page.children_combo.currentData() == 3, "用户选的上限被整页重读抹掉了"
        assert page.stated_children() is None, "已提交文档里本来就没有这个键"
        assert page.unsaved_mark.isVisibleTo(page.toolbar), (
            "还有没写进去的改动，未保存标记要留着")
        # 成功那一半与已提交文档一致
        assert connection.document["fishSchool"]["enabled"] is False
        assert page._draft.revision == connection.revisions[PAGE_MODELS]
        # 通道恢复后重试一次就写进去（草稿从来没被丢掉）
        connection.call = original
        page.save()
        _pump()
        assert connection.execution["taskChildren"] == 3, connection.execution
        assert "并行子任务上限已保存" in page.status.text(), page.status.text()
    finally:
        connection.call = original
        page.deleteLater()
