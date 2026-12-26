# -*- coding: utf-8 -*-
"""授权范围的**一套词**：执行档、审批档、写文件授权各说各的，且互不撞名（2026-11-23）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` §3 P1）：
同一个"授权范围"在四处叫四个名字——顶栏 chip 叫「逐条确认」，设置页叫「工作区协作」，
写文件授权三档里也有一档叫「逐条确认」（另一件事），"动手范围"那块只有两档、没有只读。
用户必须自己建立"chip 名 ↔ 设置名 ↔ 哪一个是写文件"的映射，而这个映射只存在于代码里。

这一份钉：

1. chip / 设置页 / 诊断 / 能力清单共用 `harness_session.EXEC_TIER_LABELS` 一张表；
2. 四个轴（执行档 / 写文件授权 / 审批档 / 动手范围）的**任意两个词不相等**；
3. 「动手范围」覆盖全部执行档（含只读），文案仍取同一张表；
4. 写文件授权那三档不再借用「逐条确认」。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import mode_chip  # noqa: E402
from pet.assistant import settings as settings_mod  # noqa: E402
from pet.assistant import settings_copy  # noqa: E402
from pet.assistant import settings_sections  # noqa: E402
from pet.config import Config  # noqa: E402

app = QApplication.instance() or QApplication([])


def _scope(config):
    return settings_sections.ActionScope(config, client=None)


def test_the_chip_and_the_settings_page_use_one_table():
    """顶栏 chip 与设置页/诊断/能力清单读的是同一张表，不是两张长得像的表。"""
    assert mode_chip.MODE_LABELS == session_mod.EXEC_TIER_LABELS


def test_chip_says_the_same_word_as_the_settings_page():
    chip = mode_chip.ModeChip()
    try:
        for tier in session_mod.EXEC_TIERS:
            chip.set_mode(tier)
            assert chip.text().startswith(session_mod.EXEC_TIER_LABELS[tier]), (
                tier, chip.text(), session_mod.EXEC_TIER_LABELS[tier])
    finally:
        chip.deleteLater()


def test_no_word_is_used_by_two_different_axes():
    """四个轴里任意两个词不相等（尤其「逐条确认」不许同时是执行档与写授权）。"""
    exec_words = set(session_mod.EXEC_TIER_LABELS.values())
    write_words = {name for _key, name in settings_mod.WRITE_TRUST_CHOICES}
    approval_words = {name for _key, name in settings_mod.APPROVAL_CHOICES}
    scope = _scope(Config(base=None))
    try:
        scope_words = {scope.combo.itemText(i) for i in range(scope.combo.count())}
    finally:
        scope.deleteLater()
    # 「动手范围」写的就是执行档（同一个轴、同一份持久化），所以它的词必须**属于**执行档；
    # 另两个轴（写文件 / 审批）与执行档是不同的事，词一个都不许重。
    assert scope_words <= exec_words, (scope_words - exec_words)
    axes = {"执行档": exec_words, "写文件": write_words, "审批": approval_words}
    seen: dict[str, str] = {}
    for axis, words in axes.items():
        for word in words:
            assert word not in seen, f"「{word}」同时属于 {seen[word]} 与 {axis}"
            seen[word] = axis
    assert "逐条确认" not in exec_words
    assert "逐条确认" not in write_words


def test_write_trust_words_say_what_they_do_without_borrowing_tier_names():
    names = [name for _key, name in settings_mod.WRITE_TRUST_CHOICES]
    assert names == list(settings_mod.WRITE_TRUST_LABELS)
    assert len(set(names)) == 3, names
    assert "逐条确认" not in names


def test_action_scope_offers_every_tier_including_read_only():
    scope = _scope(Config(base=None))
    try:
        values = [scope.combo.itemData(i) for i in range(scope.combo.count())]
        assert set(values) == set(session_mod.EXEC_TIERS), values
        texts = [scope.combo.itemText(i) for i in range(scope.combo.count())]
        assert texts == [session_mod.EXEC_TIER_LABELS[tier] for tier in values], texts
    finally:
        scope.deleteLater()


def test_the_diagnostics_row_keeps_the_approval_words():
    """诊断组那行"审批：…"仍与设置页三档同词（本次只统一执行档，不动审批档的语义）。"""
    assert settings_copy.ADVANCED_DIAG_APPROVAL_LABELS == tuple(
        name for _key, name in settings_mod.APPROVAL_CHOICES)


def test_choosing_read_only_in_the_scope_combo_really_writes_the_strict_tier(tmp_path):
    """补上的「只读」不是一个摆着好看的选项：选了它真的写到两个既有键上。"""
    cfg = Config(base=tmp_path / "cfg")
    scope = _scope(cfg)
    try:
        values = [scope.combo.itemData(i) for i in range(scope.combo.count())]
        scope._save(values.index("read-only"))
        scope._save(values.index("read-only"))     # 幂等：再选一次不炸
        assert cfg.get("assistant_harness_exec_tier") == "read-only"
        assert cfg.get("assistant_harness_approval") == "ask", "只读档的审批是 ask（最严）"
        assert scope.combo.currentData() == "read-only"
    finally:
        scope.deleteLater()


# ---------------------------------------------------------------- 唯一词表（审查 #2）
#: 已退役的词：它们要么是执行档的旧名，要么是写授权/审批的旧名。用户可见文案里**一个都
#: 不该再出现**（注释、历史说明不算；这里扫的是会上屏的字符串常量）。
RETIRED_WORDS = ("逐条确认", "工作区内免确认", "完全免确认", "免确认执行")


def _user_facing_strings():
    """所有会上屏的档位/授权文案（一处一处点名，避免"扫整个模块把注释也算进去"）。"""
    from pet.assistant import write_confirm as wc
    from pet.chat import exec_trust as et

    strings = list(settings_copy.ALL_COPY)
    strings += list(mode_chip.MODE_COPY.values()) + list(mode_chip.MODE_ROW_COPY.values())
    strings += list(session_mod.EXEC_TIER_LABELS.values())
    strings += [session_mod.exec_tier_copy(tier) for tier in session_mod.EXEC_TIERS]
    strings += list(settings_mod.APPROVAL_USER_COPY.values())
    strings += [name for _key, name in settings_mod.WRITE_TRUST_CHOICES]
    strings += [name for _key, name in settings_mod.APPROVAL_CHOICES]
    strings += list(et.WRITE_TIER_COPY.values())
    strings += [wc._TIER_WHY[key] for key in ("confirm", "workspace", "always")]
    strings += [settings_copy.ADVANCED_WRITE_TRUST_DESC,
                settings_copy.ADVANCED_WRITE_TRUST_TITLE]
    # 设置页那条**页内授权确认条**（`trust_confirm`）：它的正文、两个出口、悬停与读屏名
    # 都是用户会读到的字，必须一起吃这份守卫（复审第三轮 #2 点名的漏网处）。
    from pet.assistant import trust_confirm as tc

    strings += [tc.TEXT, tc.CONFIRM_TEXT, tc.CANCEL_TEXT]
    strip = tc.TrustConfirmStrip()
    try:
        strings += [strip.confirm_button.text(), strip.cancel_button.text(),
                    strip.confirm_button.toolTip(), strip.cancel_button.toolTip(),
                    strip.accessibleName()]
    finally:
        strip.deleteLater()
    return [str(text) for text in strings]


def test_no_retired_tier_word_survives_in_user_facing_copy():
    hits = [(word, text) for text in _user_facing_strings()
            for word in RETIRED_WORDS if word in text]
    assert hits == [], hits


def test_the_write_trust_row_describes_the_new_words():
    """设置页那行说明必须用当前词（改前它还写着「逐条确认」档）。"""
    desc = settings_copy.ADVANCED_WRITE_TRUST_DESC
    assert settings_mod.WRITE_TRUST_LABELS[0] in desc, desc
    assert "逐条确认" not in desc, desc


def test_host_auto_tells_one_story_about_sensitive_targets():
    """同一档在三处（chip/设置/能力清单）对"敏感与私网目标"必须是同一句话：拒绝。

    改前三处两种说法：`mode_chip` 说"仍会问（没人可答就是不跑）"，`harness_session`
    与审批说明说"直接拒绝"。产品口径以"硬边界、直接拒绝"为准。
    """
    from pet.assistant import mode_chip

    host_auto = session_mod.EXEC_TIER_HOST_AUTO
    copies = {
        "mode_chip.MODE_COPY": mode_chip.MODE_COPY[host_auto],
        "exec_tier_copy": session_mod.exec_tier_copy(host_auto),
        "settings.APPROVAL_USER_COPY[allow]": settings_mod.APPROVAL_USER_COPY["allow"],
    }
    for name, text in copies.items():
        assert "拒绝" in text, (name, text)
        assert "仍会问" not in text, (name, text)
        # 三处都要说清"这条线是硬拒绝"（措辞可以不同，意思必须一致）
        assert ("不再" in text or "不会被" in text or "仍然会被拒绝" in text), (name, text)


def test_the_in_page_trust_confirmation_strip_speaks_the_current_words():
    """页内授权确认条：用当前执行档的词，不借写授权的词，也不留退役叫法。"""
    from pet.assistant import trust_confirm as tc

    strip = tc.TrustConfirmStrip()
    try:
        strip.ask(tc.TEXT)
        texts = [strip.confirm_button.text(), strip.cancel_button.text(),
                 strip.confirm_button.toolTip(), strip.cancel_button.toolTip(),
                 strip.accessibleName(), tc.TEXT]
        blob = " | ".join(texts)

        assert session_mod.EXEC_TIER_LABELS[session_mod.EXEC_TIER_HOST_AUTO] in blob, blob
        assert session_mod.EXEC_TIER_LABELS[session_mod.EXEC_TIER_WORKSPACE] in blob, blob
        for word in RETIRED_WORDS:
            assert word not in blob, (word, blob)
        for word in settings_mod.WRITE_TRUST_LABELS:
            assert word not in blob, ("写授权词混进执行授权确认条", word, blob)
        assert strip.confirm_button.text().startswith("开启"), strip.confirm_button.text()
    finally:
        strip.deleteLater()


def test_action_scope_save_is_off_gui_shows_pending_and_keeps_its_semantics(tmp_path):
    """慢 RPC 下 `ActionScope._save` 不挡 GUI；进行中有可见提示，回来后照旧写两处。"""
    import threading
    import time
    from types import SimpleNamespace

    from PySide6.QtCore import QThread

    from tests.test_assistant_harness_config_wire import (
        FakeConfigService,
        FakeConnection,
        _connection,
        _execution_document,
    )

    service = FakeConfigService(document=_execution_document("read-only", "ask"), revision=1)
    upstream = _connection(service)
    gui_thread = app.thread()
    calls: list[tuple[str, bool]] = []
    release = threading.Event()

    def slow(method, params):
        calls.append((method, QThread.currentThread() is gui_thread))
        if method in ("runtime.describe", "config.get", "config.patch"):
            release.wait(2.0)
        return upstream.call(method, params)

    connection = FakeConnection(slow)
    cfg = Config(base=tmp_path / "scope")
    cfg.set("assistant_harness_engine", "pipe")
    cfg.set("assistant_harness_exec_tier", "read-only")
    cfg.set("assistant_harness_approval", "ask")
    assert cfg.save() is True
    scope = settings_sections.ActionScope(cfg, client=SimpleNamespace(connection=connection))
    try:
        values = [scope.combo.itemData(i) for i in range(scope.combo.count())]
        started = time.perf_counter()
        scope._save(values.index("host-auto"))
        elapsed = time.perf_counter() - started
        assert elapsed < 0.15, f"ActionScope._save 在 GUI 线程等了慢 RPC：{elapsed:.3f}s"
        assert scope.is_saving(), "慢 RPC 还在飞，却没有 pending 状态"
        assert "正在" in scope.pending_text(), scope.pending_text()
        assert "正在" in scope.note.text(), scope.note.text()
        deadline = time.monotonic() + 1.0
        while not calls and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert calls and all(not is_gui for _method, is_gui in calls), calls
        release.set()
        assert scope.wait_for_save(5.0), scope.note.text()
        assert cfg.get("assistant_harness_exec_tier") == "host-auto"
        assert cfg.get("assistant_harness_approval") == "allow"
        assert not scope.is_saving()
        assert scope.combo.currentData() == "host-auto"
    finally:
        release.set()
        scope.deleteLater()


def test_action_scope_slow_failure_is_visible_and_does_not_claim_success(tmp_path):
    from types import SimpleNamespace

    from tests.test_assistant_harness_config_wire import (
        FakeConfigService,
        FakeConnection,
        _connection,
        _execution_document,
    )

    service = FakeConfigService(document=_execution_document("read-only", "ask"), revision=1)
    upstream = _connection(service)

    def disconnect_on_patch(method, params):
        if method == "config.patch":
            raise ConnectionResetError("no commit receipt")
        return upstream.call(method, params)

    connection = FakeConnection(disconnect_on_patch)
    cfg = Config(base=tmp_path / "scope-fail")
    cfg.set("assistant_harness_engine", "pipe")
    cfg.set("assistant_harness_exec_tier", "read-only")
    cfg.set("assistant_harness_approval", "ask")
    assert cfg.save() is True
    scope = settings_sections.ActionScope(cfg, client=SimpleNamespace(connection=connection))
    succeeded: list[bool] = []
    scope.save_succeeded.connect(lambda: succeeded.append(True))
    try:
        values = [scope.combo.itemData(i) for i in range(scope.combo.count())]
        scope._save(values.index("host-auto"))
        assert scope.wait_for_save(10.0), scope.note.text()
        assert not succeeded, "没有按工作区记住时不能发 save_succeeded"
        assert not scope.note.isHidden()
        assert "没能按工作目录记住" in scope.note.text(), scope.note.text()
        assert cfg.get("assistant_harness_exec_tier") == "host-auto", "降级仍只落本机默认档"
    finally:
        scope.deleteLater()
