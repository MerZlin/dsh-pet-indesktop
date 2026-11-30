# -*- coding: utf-8 -*-
"""「模型」页的模型列表（设置页重构 B4）。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §3.1（列表怎么列、
怎么标「在用」、怎么切、怎么删）、§3.2（自动发现的触发条件与失败人话）、§5 B4。

这一批把"模型"从**可编辑单下拉**换成列表，于是产品面上第一次真的能看见 `models[]` 里
的多个模型。本文件钉住六件事，每一条都是"用户会做的那一步"：

1. 两条连接各两个模型时，列表列的是**这一条连接**的那两个；「在用」全局唯一；「设为默认」
   只出现在非在用行；
2. 在用那一行**没有**删除按钮，次行写清为什么（不是"禁用了"，是"不给"）；
3. 行级删除：确认条是页内的，确认后只改草稿（磁盘不动），取消 / `Esc` 什么都不动；
4. 空表给一句灰字；手填一个 ID 回车就进草稿，点保存之后文档里真的多一个；
5. `获取模型` 的合并语义：只加不减、已存 facts 不被覆盖；
6. 自动发现的触发条件：空模型表进页发**一次**，第二次进页不再发。

另有两节是这一批的横切判据：`probe_copy` 的每个类目都有且只有一句人话；模型页全页只有
一枚按钮文案含「保存」（规格 §1.0 第 4 条 / §3.3）。
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QAbstractButton, QApplication  # noqa: E402

from pet.assistant import probe_copy, settings_copy  # noqa: E402
from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from pet.assistant.ai_settings_client import (  # noqa: E402
    PAGE_MODELS,
    AiSettingsClient,
    ProbeResult,
)

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------------------
# 替身：可变的配置文档 + 可数的探测
# ---------------------------------------------------------------------------


class CatalogConnection:
    """`config.get` / `config.patch` 的替身；文档可变，patch 之后读得到。"""

    def __init__(self, document: dict):
        self.document = document
        self.revision = 3
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params=None):
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "config.schema":
            return {"schemaVersion": "pet-config-v1",
                    "protocols": ["openai_chat", "anthropic_messages"],
                    "namespaces": [{"id": PAGE_MODELS, "title": "模型与连接", "fields": []}]}
        if method == "config.get":
            if payload.get("namespace") == PAGE_MODELS:
                return {"kind": "config.get", "revision": self.revision,
                        "document": self.document, "present": True}
            return {"kind": "config.get", "revision": 1, "present": True, "document": {
                "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/ws"},
                "execTier": "workspace", "approvalMode": "ask"}}
        if method == "config.patch":
            self.document = dict(payload.get("patch") or {})
            self.revision += 1
            return {"kind": "config.patch.committed", "namespace": payload["namespace"],
                    "revision": self.revision, "document": self.document,
                    "activation": "next_turn"}
        if method == "runtime.describe":
            return {"workspaceRoot": "D:/fake/ws", "workspaceId": "ws:one"}
        raise AssertionError(method)

    def patches(self) -> list[dict]:
        return [payload for method, payload in self.calls if method == "config.patch"]


def two_connections() -> dict:
    """两条连接、各两个模型；默认（在用）是 conn:one / ds-a。"""
    return {
        "connections": [
            {"connectionId": "conn:one", "protocol": "openai_chat",
             "baseUrl": "https://api.deepseek.com/v1", "credentialRef": "provider/one",
             "models": [
                 {"id": "ds-a", "facts": {"imageInput": {"state": "supported", "source": "user"},
                                          "contextWindow": 64000}},
                 {"id": "ds-b", "facts": {}},
             ]},
            {"connectionId": "conn:two", "protocol": "anthropic_messages",
             "baseUrl": "https://api.anthropic.com/v1", "credentialRef": "provider/two",
             "models": [{"id": "claude-a", "facts": {}}, {"id": "claude-b", "facts": {}}]},
        ],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "ds-a",
                              "protocol": "openai_chat"},
    }


def empty_connection() -> dict:
    return {
        "connections": [{"connectionId": "conn:new", "protocol": "openai_chat",
                         "baseUrl": "https://api.example.invalid/v1", "models": []}],
        "assistantModelRef": {},
    }


def pump_until(predicate, timeout: float = 5.0) -> bool:
    """跑到条件成立（探测在 `_ProbeThread` 里跑，结果要经排队信号回来）。"""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.001)
    return predicate()


def build(document: dict, *, probe=None) -> tuple[AiSettingsWindow, CatalogConnection]:
    connection = CatalogConnection(document)
    window = AiSettingsWindow(AiSettingsClient(connection), probe=probe)
    return window, connection


def teardown(window) -> None:
    window._shutdown_live_for_tests()
    window.close()
    window.deleteLater()
    app.processEvents()


def row_of(window, model_id: str):
    return next(row for row in window.model_list.rows if row.model_id == model_id)


# ---------------------------------------------------------------- 1. 列表与在用
def test_two_connections_list_each_own_models_and_mark_exactly_one_in_use():
    """列表列的是**这一条连接**的模型；「在用」全局唯一；「设为默认」只在非在用行。"""
    window, _ = build(two_connections())
    try:
        assert window.model_list.models() == ["ds-a", "ds-b"]
        assert [row.badge is not None for row in window.model_list.rows] == [True, False]
        assert row_of(window, "ds-a").badge.text() == settings_copy.MODEL_MODELS_IN_USE
        assert row_of(window, "ds-b").badge is None
        # 设为默认：非在用行才有；在用行一个按钮都没有
        assert row_of(window, "ds-a").default_button is None
        assert row_of(window, "ds-b").default_button is not None
        # 切到另一条连接：列的是它自己的两个模型
        index = window.connection_combo.findData("conn:two")
        window.connection_combo.setCurrentIndex(index)
        window.connection_combo.activated.emit(index)
        assert window.model_list.models() == ["claude-a", "claude-b"]
        # 这条连接里没有任何模型在用（默认在 conn:one），所以四行里没有徽标
        assert [row.badge for row in window.model_list.rows] == [None, None]
        assert all(row.default_button is not None for row in window.model_list.rows)
        # 点一次「设为默认」：徽标跟着搬家，且仍然只有一个
        row_of(window, "claude-b").default_button.click()
        app.processEvents()
        assert window.model_list.in_use == "claude-b"
        assert [row.badge is not None for row in window.model_list.rows] == [False, True]
        assert window.model_list.models() == ["claude-a", "claude-b"]
    finally:
        teardown(window)


# ---------------------------------------------------------------- 2. 在用不能删
def test_the_in_use_row_offers_no_delete_and_says_why():
    """在用那一行：没有删除按钮，次行写着"为什么不能删"（不是沉默、不是禁用）。"""
    window, _ = build(two_connections())
    try:
        row = row_of(window, "ds-a")
        assert row.delete_button is None
        assert settings_copy.MODEL_MODELS_CANNOT_DELETE in row.meta_label.text()
        # 次行前半段还是那份事实摘要：上下文 64k · 能看图
        meta = row.meta_label.text()
        assert settings_copy.MODEL_MODELS_CONTEXT.format(n="64") in meta
        assert settings_copy.MODEL_MODELS_CAP_IMAGE[0] in meta
        # 非在用行反过来：有删除按钮，次行不提"不能删"
        other = row_of(window, "ds-b")
        assert other.delete_button is not None
        assert settings_copy.MODEL_MODELS_CANNOT_DELETE not in other.meta_label.text()
        # 未声明的能力**不出现**（这一页不猜能力）
        assert settings_copy.MODEL_MODELS_CAP_TOOL[0] not in other.meta_label.text()
        assert settings_copy.MODEL_MODELS_CAP_TOOL[1] not in other.meta_label.text()
    finally:
        teardown(window)


# ---------------------------------------------------------------- 3. 行级删除
def test_deleting_a_row_writes_it_out_right_away():
    """删除 → 页内确认条 → 确认即写盘（这一页没有「保存」可以等）。

    摆确认条那一步一个字节都不写：危险动作的两步语义没变，变的只是"第二步就是写盘"。
    """
    window, connection = build(two_connections())
    try:
        assert window.model_list.confirm.isHidden()
        row_of(window, "ds-b").delete_button.click()
        app.processEvents()
        assert not window.model_list.confirm.isHidden(), "确认条必须是页内控件"
        assert "ds-b" in window.model_list.confirm_text.text()
        assert window.model_list.pending == "ds-b"
        assert connection.patches() == [], "摆确认条不许写盘"

        window.model_list.confirm_button.click()
        app.processEvents()
        assert window.model_list.confirm.isHidden()
        assert window.model_list.models() == ["ds-a"]
        assert window.model_list.pending is None
        assert len(connection.patches()) == 1, "确认之后必须当场写盘"
        assert [row["id"] for row in connection.document["connections"][0]["models"]] == ["ds-a"]
        assert window.status.text() == settings_copy.MODEL_DELETE_DONE.format(model="ds-b")
        # 另一条连接一个字节都没动
        assert connection.document["connections"][1]["models"] == [
            {"id": "claude-a", "facts": {}}, {"id": "claude-b", "facts": {}}]
    finally:
        teardown(window)


def test_cancelling_or_escaping_the_delete_changes_nothing():
    """取消 / `Esc`：什么都不动（草稿、磁盘、确认条状态）。"""
    window, connection = build(two_connections())
    try:
        window._ask_delete_model("ds-b")
        app.processEvents()
        assert window.model_list.pending == "ds-b"
        window.model_list.cancel_button.click()
        app.processEvents()
        assert window.model_list.confirm.isHidden()
        assert window.model_list.pending is None
        assert window.model_list.models() == ["ds-a", "ds-b"]
        assert window.status.text() == settings_copy.MODEL_DELETE_CANCELLED

        # Esc 走同一条路
        window._ask_delete_model("ds-b")
        app.processEvents()
        QTest.keyClick(window.model_list.cancel_button, Qt.Key.Key_Escape)
        app.processEvents()
        assert window.model_list.confirm.isHidden()
        assert window.model_list.pending is None
        assert window.model_list.models() == ["ds-a", "ds-b"]
        assert connection.patches() == []
    finally:
        teardown(window)


# ---------------------------------------------------------------- 4. 空态与手填
def test_an_empty_catalog_says_one_line_and_typing_a_model_lands_in_the_document():
    """空表：一句灰字；`添加模型` 回车即进文档（并当场写盘）。"""
    window, connection = build(empty_connection())
    try:
        assert window.model_list.models() == []
        assert window.model_list.empty_label.isVisibleTo(window)
        assert window.model_list.empty_label.text() == settings_copy.MODEL_MODELS_EMPTY
        # 空态是一句灰字，不放按钮阵：这一组里能按的只有底部那两枚动作
        texts = {button.text() for button in window._models_group.findChildren(QAbstractButton)
                 if button.isVisibleTo(window) and button.text()}
        assert texts == {settings_copy.MODEL_MODELS_FETCH, settings_copy.MODEL_MODELS_ADD}, texts
        # 手填：点「添加模型」→ 输入 → 回车
        window.model_list.add_button.click()
        app.processEvents()
        assert window.model_list.add_edit.isVisibleTo(window)
        window.model_list.add_edit.setText("brand-new")
        window.model_list.add_edit.returnPressed.emit()
        app.processEvents()
        assert window.model_list.models() == ["brand-new"]
        assert window.model_list.empty_label.isHidden()
        assert window.status.text() == settings_copy.MODEL_NEW_MODEL.format(model="brand-new")
        # 改前这里还要点一次保存；现在回车那一刻就是写入
        assert len(connection.patches()) == 1
        models = connection.document["connections"][0]["models"]
        assert [row["id"] for row in models] == ["brand-new"]
        # 新模型的声明是"未声明"，不是猜出来的支持/不支持
        assert models[0]["facts"]["imageInput"] == {"state": "unknown", "source": "absent"}
        # 首次接入：这份文档原本没有可用的默认模型，写入之后它落到这条连接的第一个模型
        assert connection.document["assistantModelRef"]["modelId"] == "brand-new"
    finally:
        teardown(window)


# ---------------------------------------------------------------- 5. 发现只加不减
def test_discovery_only_adds_and_never_overwrites_saved_facts():
    """远端回来两个已有 + 一个新：只新增那一个，已存的 facts 一个字节都不变。"""
    window, _ = build(two_connections())
    try:
        before = window.model_list.models()
        window.merge_discovered_models(["ds-a", "ds-b", "ds-c"])
        after = window.model_list.models()
        assert after == ["ds-a", "ds-b", "ds-c"]
        assert set(before) < set(after)
        assert window.model_list.models().count("ds-a") == 1, "已有的不许被加第二遍"
        # facts：ds-a 那条用户声明还在（发现不许覆盖）
        assert window.model_facts._facts["ds-a"]["imageInput"] == {
            "state": "supported", "source": "user"}
        assert window.model_facts._facts["ds-a"]["contextWindow"] == 64000
        # 新增那个是"未声明"
        assert window.model_facts._facts["ds-c"]["imageInput"] == {
            "state": "unknown", "source": "absent"}
        # 再发现一次同一批：什么都不变（只加不减）
        window.merge_discovered_models(["ds-a", "ds-b", "ds-c"])
        assert window.model_list.models() == after
    finally:
        teardown(window)


# ---------------------------------------------------------------- 6. 自动发现
def test_the_page_discovers_once_on_entry_without_requiring_a_model_name():
    """空模型表进页 → 发**一次**探测；第二次进页不再发；`_probe is None` 时不发也不抛。"""
    calls: list[dict] = []

    def probe(target):
        calls.append(dict(target))
        return ProbeResult(True, "list_only", "连上了，模型列表已更新（还没真发过一次提问）。",
                           ["only-model"])

    window, connection = build(empty_connection(), probe=probe)
    try:
        window.show()
        assert pump_until(lambda: bool(calls)), "空模型表进页必须自动发现一次"
        assert pump_until(lambda: window.model_list.models() == ["only-model"])
        assert len(calls) == 1
        assert calls[0]["inferenceProbe"] is False, "取模型不许顺手推理（不计费）"
        # 真的新增了一个 ⇒ 它已经写进文档了（没有待写的改动可标记）
        assert pump_until(lambda: bool(connection.patches()))
        assert [row["id"] for row in connection.document["connections"][0]["models"]] == [
            "only-model"]
        assert window.unsaved_mark.isHidden(), "文档改动是即时写盘的，页脚不该自称有未保存改动"

        window.hide()
        app.processEvents()
        window.show()
        assert not pump_until(lambda: len(calls) > 1, timeout=0.5), "同一次进页只自动一次"
        assert len(calls) == 1

        # 用户再点「获取模型」照常发；远端清单与本地一样时不写盘、也不亮标记
        written = len(connection.patches())
        window.model_list.fetch_button.click()
        assert pump_until(lambda: len(calls) == 2)
        # 这个假探测的 kind 是 `list_only`：句子 = 三态 + 那句"只验了列表和鉴权"
        list_only_text = (f"{probe_copy.PROBE_NO_NEW} · "
                          f"{probe_copy.PROBE_FAILURES['list_only']}")
        assert pump_until(lambda: window.status.text() == list_only_text)
        assert window.unsaved_mark.isHidden()
        assert len(connection.patches()) == written, "远端没有新增时不该写盘"
    finally:
        teardown(window)


def test_without_a_probe_entry_the_page_neither_fetches_nor_raises():
    """`_probe is None`（自测面）：不发请求、不抛，状态行也不编一句话。"""
    window, connection = build(empty_connection(), probe=None)
    try:
        window.show()
        app.processEvents()
        app.processEvents()
        assert connection.patches() == []
        assert window._probe_thread is None
        window.model_list.fetch_button.click()
        app.processEvents()
        assert window.status.text() == settings_copy.MODEL_PROBE_UNAVAILABLE
    finally:
        teardown(window)


# ---------------------------------------------------------------- 7. probe_copy
def _probe_kinds() -> tuple[str, ...]:
    """`probe_connection` 真的会 return 的 kind（从源码里读，不靠手抄）。"""
    import re
    from pathlib import Path

    source = Path(__file__).resolve().parent.parent / "pet" / "assistant" / "ai_settings_client.py"
    text = source.read_text(encoding="utf-8")
    pattern = re.compile(r'(?:kind=|ProbeResult\((?:ok=)?(?:True|False),\s*)"([a-z_]+)"')
    kinds = sorted(set(pattern.findall(text)))
    assert len(kinds) >= 12, kinds
    return tuple(kinds)


def test_every_probe_kind_has_its_own_human_sentence():
    """每个真实存在的 kind 都有一句非空、互不相同的人话；未知 kind 落到那句兜底。"""
    sentences = {}
    for kind in _probe_kinds():
        text = probe_copy.text_for(kind)
        assert text and text.strip() == text, kind
        for word in ("Harness", "pet-harness", "_"):
            assert word not in text, (kind, text)
        sentences[kind] = text
    assert len(set(sentences.values())) == len(sentences), {
        text: [kind for kind, value in sentences.items() if value == text]
        for text in set(sentences.values())}
    # 规格 §3.2 那张表逐字
    assert probe_copy.text_for("unauthorized") == "密钥被拒绝：检查密钥，或者换一个。"
    assert probe_copy.text_for("not_found") == "这个地址没有 /models：看看是不是多了或少了 /v1。"
    assert probe_copy.text_for("unreachable") == "连不上这个地址：检查地址和网络。"
    assert probe_copy.text_for("timeout") == "请求超时：稍后重试。"
    assert probe_copy.text_for("server_error", code="503") == "服务端回了 503：稍后重试。"
    assert probe_copy.text_for("unsupported_protocol") == "这一版不支持这种连接方式。"
    assert probe_copy.text_for("model_unavailable", code="404") == (
        "列表通了，但这个名字不能用（404）：检查模型名和权限。")
    assert probe_copy.text_for("list_only") == "连上了，模型列表已更新（还没真发过一次提问）。"
    # 未知 kind：既不是裸类目名，也不是编出来的专业句子
    unknown = probe_copy.text_for("some_future_kind")
    assert unknown == probe_copy.PROBE_UNKNOWN
    assert "未知错误" in unknown
    assert unknown not in sentences.values()
    # 探测层自己说了什么就转述什么（既有兜底口径）
    assert probe_copy.text_for("some_future_kind", message="这是一句探测层自己的话") == (
        "这是一句探测层自己的话")
    # 取不到状态码时不拼空括号
    for kind in ("server_error", "model_unavailable"):
        assert "（）" not in probe_copy.text_for(kind)
        assert "{code}" not in probe_copy.text_for(kind)
    # 成功三态（`model_ok`：列表通、推理也验过，句子才说"都在列表里了"）
    assert probe_copy.fetch_text(ProbeResult(True, "model_ok", ""), added=2, returned=5) == (
        "已更新：新增 2 个模型")
    assert probe_copy.fetch_text(ProbeResult(True, "model_ok", ""), added=0, returned=3) == (
        "远端模型都在列表里了")
    assert probe_copy.fetch_text(ProbeResult(True, "model_ok", ""), added=0, returned=0) == (
        "这个地址没有返回任何模型")
    # 只验了列表的那一次：三态句 + 同一张表里那句诚实的补充（2026-11-22）
    # 改前它不看 kind，同步成功就回一句"都在列表里了"，再配上警告色——文案与颜色说的
    # 是两件事。现在句尾说清"还没真发过一次提问"，与 `tone_for` 的 warn 一致。
    only = probe_copy.fetch_text(ProbeResult(True, "list_only", ""), added=0, returned=3)
    assert only == ("远端模型都在列表里了 · 连上了，模型列表已更新（还没真发过一次提问）。"), only
    assert probe_copy.tone_for("list_only") == "warn"
    assert probe_copy.tone_for("model_ok") == "ok"


# ---------------------------------------------------------------- 8. 没有保存按钮
def test_the_model_page_has_no_save_button_until_a_key_is_typed():
    """页面上没有「保存」这两个字可用：整页唯一的显式动作是「保存密钥」。

    2026-11-25 改写（原文断言"整页只有一枚按钮文案含『保存』"）：上游口径是设置页**没有
    保存按钮**，每一次改动都是一次写入。所以这里的判据反过来——空密钥时整页一枚含「保存」
    的按钮都没有；填了密钥之后出现**恰好一枚**「保存密钥」，写完它就跟着消失（不是灰着）。
    """
    window, _ = build(two_connections())
    try:
        tab = window.tabs.currentWidget()

        def save_buttons() -> list[str]:
            return [button.text() for button in tab.findChildren(QAbstractButton)
                    if button.isVisibleTo(tab) and "保存" in button.text()]

        assert save_buttons() == [], save_buttons()
        assert window.save_key_button.isHidden()
        # 冲突时才出现的那一枚「以我的为准再存」不含「保存」，且默认藏着
        assert "保存" not in settings_copy.MODEL_SAVE_REBASE
        assert window.rebase_button.isHidden()
        assert window._conflict is None

        window.show()
        app.processEvents()
        window.api_key_edit.setText("sk-only-when-typing")
        app.processEvents()
        shown = save_buttons()
        assert shown == [settings_copy.MODEL_KEY_SAVE], shown
        assert window.save_key_button.isVisible()

        # 清空那一格：按钮跟着消失（不是禁用）
        window.api_key_edit.clear()
        app.processEvents()
        assert save_buttons() == []
        assert window.save_key_button.isHidden()
    finally:
        teardown(window)


def test_a_cas_conflict_offers_the_rebase_button_and_retries_with_a_fresh_identity():
    """CAS 冲突：草稿留着 + 说清别人改了什么 + 一枚「以我的为准再存」（重发是新请求）。"""
    window, connection = build(two_connections())
    try:
        original_call = connection.call

        def conflicting(method, params=None):
            if method == "config.patch":
                connection.calls.append((method, dict(params or {})))
                return {"kind": "config.patch.conflict", "namespace": PAGE_MODELS,
                        "currentRevision": 9,
                        "currentDocument": connection.document,
                        "draft": params["patch"],
                        "differences": [{"path": "connections[0].baseUrl",
                                         "draft": "https://mine.invalid", "current": "https://theirs"}]}
            return original_call(method, params)

        connection.call = conflicting
        window.model_list.add_button.click()
        window.model_list.add_edit.setText("mine-model")
        window.model_list.add_edit.returnPressed.emit()
        app.processEvents()
        assert not window.rebase_button.isHidden(), "冲突之后必须给出「以我的为准再存」"
        assert "别人的修改已经生效" in window.status.text()
        first = connection.patches()[-1]["mutationId"]
        assert window._conflict is not None

        # 「以我的为准再存」：基线挪到胜出的 revision，并换一个新的 mutationId
        connection.call = original_call
        window.rebase_button.click()
        app.processEvents()
        assert window.rebase_button.isHidden()
        patches = connection.patches()
        assert len(patches) == 2
        assert patches[-1]["mutationId"] != first, "这是新请求，不是同一个 id 的重发"
        assert patches[-1]["expectedRevision"] == 9
        assert "mine-model" in [row["id"] for row in
                                connection.document["connections"][0]["models"]]
    finally:
        teardown(window)


def test_two_quick_changes_are_written_one_after_the_other_and_land_on_the_last_value():
    """连续两次改动：后一笔排在前一笔之后（不并发、不丢），盘上是**最后一次**的值。

    重入是照真事构造的：第一笔 `config.patch` 还在路上时用户又改了一次（真实链上那一段
    会转事件循环）。没有那条串行队列时，第二笔会带着**同一个** `expectedRevision` 发出去
    ——服务端会把它判成冲突，而它其实是用户自己刚改的。
    """
    window, connection = build(two_connections())
    try:
        depths: list[int] = []
        depth = {"now": 0}
        original_call = connection.call
        injected: list[int] = []

        def reentrant(method, params=None):
            if method != "config.patch":
                return original_call(method, params)
            depth["now"] += 1
            depths.append(depth["now"])
            try:
                if not injected:
                    injected.append(1)
                    # 这一笔还没回来，用户又改了一次（重入到 `_persist_document`）
                    window.base_url_edit.setText("https://second.example/v1")
                    window.base_url_edit.editingFinished.emit()
                return original_call(method, params)
            finally:
                depth["now"] -= 1

        connection.call = reentrant
        window.base_url_edit.setText("https://first.example/v1")
        window.base_url_edit.editingFinished.emit()
        app.processEvents()

        patches = connection.patches()
        assert len(patches) == 2, [p["patch"]["connections"][0]["baseUrl"] for p in patches]
        assert depths == [1, 1], "两笔写盘不许并发压在同一个 expectedRevision 上"
        assert patches[0]["expectedRevision"] != patches[1]["expectedRevision"], (
            "后一笔必须排在前一笔的回执之后（基线已经前进）")
        assert connection.document["connections"][0]["baseUrl"] == "https://second.example/v1", (
            "最后落在盘上的必须是最新那次改动的值")
        assert "已保存" in window.status.text()
    finally:
        teardown(window)


# ---------------------------------------------------------------------------
# 7. 显隐之后的高度：行/组、钉底页脚都要在**同一轮内**回到基准
# ---------------------------------------------------------------------------


def _shown_window(document: dict):
    """真的要上屏：隐藏的控件量不出高（`height()` 停在旧值）。"""
    window, connection = build(document)
    window.resize(940, 680)
    window.show()
    window.tabs.setCurrentIndex(0)
    app.processEvents()
    return window, connection


def _pick(combo, index: int) -> None:
    """模拟用户在下拉里选了第 `index` 项（走 `activated`：程序回填不发它）。"""
    combo.setCurrentIndex(index)
    combo.activated.emit(index)


def test_hiding_the_protocol_row_gives_the_connection_group_height_back():
    """「协议」整行只在自己定义服务商时出现；藏回去之后**本组高必须回到基准**。

    缺陷现场（`QT_QPA_PLATFORM=offscreen`，940×680 实测）：`_sync_protocol_row` 里那句
    `setVisible(False)` 只让行自己重排，`SettingsGroup` 是 `Fixed` 纵向策略、父布局把上一
    次算出的 `sizeHint` 当成这一格的缓存 ⇒ 组高停在"带协议行"的 287 上（基准 238），
    要再跑 2 轮 `processEvents`（`[287, 287, 238]`）才收回去。界面上就是「连接」组底部
    多出来的那一截死白（组面与页同色，读作「连接」与「模型」之间空了一大块）。

    口径收在行原语（`settings_rows.SettingsRow.sync_height`）：页里只负责"改完显隐叫一次"。
    """
    window, _connection = _shown_window(two_connections())
    try:
        group = window._connection_group
        preset = 0                                    # DeepSeek：协议由预设决定，这一行不出现
        custom = window.provider_combo.count() - 1    # 自定义：协议要自己选，这一行出现
        assert window.provider_combo.itemData(custom)[0] == ""
        assert not window._protocol_row.isVisible(), "预设服务商下不该有「协议」这一行"
        base = group.height()

        _pick(window.provider_combo, custom)
        app.processEvents()
        assert window._protocol_row.isVisible()
        shown = group.height()
        assert shown > base, ("自定义服务商应当多出一整行", base, shown)

        _pick(window.provider_combo, preset)
        app.processEvents()
        assert not window._protocol_row.isVisible()
        assert group.height() == base, (
            "协议行藏回去之后组高必须精确回到基准，不许在组底留着那一截死白"
            f"（基准 {base}，实测 {group.height()}）")

        # 反方向再来一遍：不是"第一次碰巧对了"
        _pick(window.provider_combo, custom)
        app.processEvents()
        assert group.height() == shown, (group.height(), shown)
        _pick(window.provider_combo, preset)
        app.processEvents()
        assert group.height() == base, (base, group.height())
    finally:
        teardown(window)


def test_the_status_line_gives_the_pinned_footer_height_back():
    """状态行收起来之后，钉底页脚条的高必须回到基准（它下面是滚动区，多高一截就少一截）。

    缺陷现场（940×680 实测）：`_SettingsStatus.setText` 里那句 `setVisible(False)` 之后，
    页脚条停在"带状态行"的 81 上（基准 61），要再跑 3 轮 `processEvents`
    （`[(40, 81), (40, 81), (40, 81), (20, 61)]`）才收回去；那 20px 是页脚条里的死白，
    同时滚动区少了 20px。
    """
    window, _connection = _shown_window(two_connections())
    try:
        bar = window.model_footer
        base = bar.height()
        window.status.setText("已保存", tone="ok")
        app.processEvents()
        assert window.status.isVisible()
        shown = bar.height()
        assert shown > base, ("状态行在的时候页脚条应当更高", base, shown)
        window.status.setText("", tone="")
        app.processEvents()
        assert not window.status.isVisible()
        assert bar.height() == base, (
            "状态行收起来之后页脚条高必须精确回到基准，不许留着那一截空白"
            f"（基准 {base}，实测 {bar.height()}）")

        window.status.setText("没有保存：读不到连接", tone="error")
        app.processEvents()
        assert bar.height() > base
        window.status.setText("", tone="")
        app.processEvents()
        assert bar.height() == base, (base, bar.height())
    finally:
        teardown(window)


def test_the_unsaved_mark_gives_the_pinned_footer_height_back():
    """页脚那条待写标记：出现/收起之后页脚条高必须回到基准（同一处口径）。

    2026-11-25：这条标记只说**密钥**（文档改动是即时写盘的），所以它的显隐由密钥框驱动。
    """
    window, _connection = _shown_window(two_connections())
    try:
        bar = window.model_footer
        assert not window.unsaved_mark.isVisible()
        base = bar.height()
        window.api_key_edit.setText("sk-pending")
        app.processEvents()
        assert window.unsaved_mark.isVisible()
        assert window.unsaved_mark.text() == settings_copy.MODEL_KEY_UNSAVED
        assert bar.height() > base, (base, bar.height())
        window.api_key_edit.clear()
        app.processEvents()
        assert not window.unsaved_mark.isVisible()
        assert bar.height() == base, (
            f"待写标记收起来之后页脚条高必须回到基准（基准 {base}，实测 {bar.height()}）")
    finally:
        teardown(window)
