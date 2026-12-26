# -*- coding: utf-8 -*-
"""设置窗构造期不读系统钥匙串：凭据状态等窗口显示出来再补（资产来自 PR #427，按 4.5 结构重做）。

设置窗构造期读「已保存 / 还没设置」这点状态要走 ``tts_secrets.get`` →
惰性 ``import keyring``（Windows 上连带 win32ctypes）。这笔钱花在一行展示细节上，
用户感知就是「设置弹窗弹出太慢」。改成构造期只排布局、``show`` 之后用零延迟
定时器补读。

与服务端的契约（`pet/voice/chime_settings.py`）：
``build_deferred_page`` 打开构造期延迟开关 → 对话框 ``showEvent`` 调
``refresh_secrets_after_show`` → 零延迟定时器补读一次。

锁三件事：

1. 对话框构造完、还没 ``show`` 时，一次钥匙串读取都没发生；
2. ``show`` 后事件循环一转，每个凭据字段的状态都补齐；
3. 直接构造设置页（不经对话框）仍是老行为：构造完立刻读——测试与其它入口的
   语义不变；推迟期间行里显示字段自己的说明，不是空白。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import pet.modern_settings_dialog as settings_mod
from pet import tts, tts_secrets
from pet.config import Config

app = QApplication.instance() or QApplication([])


def _count_secret_reads(monkeypatch) -> list[str]:
    """把钥匙串读取换成计数器（返回读过的 ref 列表）。"""
    reads: list[str] = []
    monkeypatch.setattr(tts_secrets, "get", lambda ref: "")
    monkeypatch.setattr(tts_secrets, "status", lambda ref: reads.append(str(ref)) or "missing")
    monkeypatch.setattr(tts_secrets, "persisted", lambda ref: False)
    return reads


def _secret_field_count() -> int:
    return sum(len(tts.secret_fields(provider)) for provider in tts.providers())


def _dialog(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(Config(tmp_path), include_ai=False)


def test_dialog_construction_does_not_touch_the_keychain(tmp_path, monkeypatch):
    reads = _count_secret_reads(monkeypatch)
    assert _secret_field_count() > 0, "前提：至少有一个后端要凭据"
    dialog = _dialog(tmp_path, monkeypatch)
    try:
        assert dialog.voice_chime_page is not None, "前提：语音模块处于激活态"
        assert reads == [], f"构造期不该读钥匙串，实际读了 {len(reads)} 次"
    finally:
        dialog.hide()

    dialog.show()
    try:
        app.processEvents()  # 触发 showEvent 里排的零延迟定时器
        app.processEvents()
        assert len(reads) == _secret_field_count(), (
            f"show 之后应把 {_secret_field_count()} 个凭据字段各补读一次，实际 {len(reads)} 次")
        assert set(reads) == {
            spec.secret_ref
            for provider in tts.providers()
            for spec in tts.secret_fields(provider)
        }
    finally:
        dialog.close()


def test_page_constructed_alone_still_reads_immediately(tmp_path, monkeypatch):
    """不经对话框（测试/其它入口）：老行为不变，构造完行里就有状态。"""
    from pet.voice.chime_settings import VoiceChimeSettingsPage

    reads = _count_secret_reads(monkeypatch)
    monkeypatch.setattr(tts_secrets, "status", lambda ref: reads.append(str(ref)) or "missing")
    page = VoiceChimeSettingsPage(Config(tmp_path))
    try:
        assert reads, "单独构造设置页应当立即读凭据状态"
    finally:
        page.deleteLater()


def test_deferred_page_still_renders_the_field_hint_before_showing(tmp_path, monkeypatch):
    """推迟读取时行里不是空白：先给出字段自己的说明，别让用户看见空提示。"""
    import pet.voice.chime_settings as chime_settings

    _count_secret_reads(monkeypatch)
    page = chime_settings.build_deferred_page(Config(tmp_path))
    try:
        for provider in tts.providers():
            for spec in tts.secret_fields(provider):
                row = page._field_rows[(provider.id, spec.name)]
                assert spec.hint in row.hint_label.text()
                assert "还没设置" not in row.hint_label.text()
    finally:
        page.deleteLater()


def test_after_show_the_hint_carries_the_state_again(tmp_path, monkeypatch):
    """补读之后行提示恢复成「说明 · 状态」，不是只有说明。"""
    monkeypatch.setattr(tts_secrets, "get", lambda ref: "fake-value")
    monkeypatch.setattr(tts_secrets, "status", lambda ref: "working")
    monkeypatch.setattr(tts_secrets, "persisted", lambda ref: True)
    import pet.voice.chime_settings as chime_settings

    page = chime_settings.build_deferred_page(Config(tmp_path))
    try:
        page.refresh_secrets_after_show()
        app.processEvents()
        app.processEvents()
        for provider in tts.providers():
            for spec in tts.secret_fields(provider):
                row = page._field_rows[(provider.id, spec.name)]
                assert "已保存" in row.hint_label.text(), (
                    f"{spec.label} 的状态没补上：{row.hint_label.text()!r}")
    finally:
        page.deleteLater()


def test_config_load_skips_secret_store_without_plaintext_keys(tmp_path, monkeypatch):
    """同一份资产的另一半：盘上没有明文 Key 时，Config() 不该构造 SecretStore。

    ``SecretStore()`` 构造即 ``import keyring``（本机实测 ≈320ms），而迁移函数
    过去无条件建它——于是「打开设置慢」的真正大头落在**每一次 Config()** 上
    （主宠启动、设置进程开窗各一次），光推迟语音页那次读取等于白改。锁定：
    没有明文 key 就一次都不构造；有明文 key 时照旧迁移（构造、写入、摘明文）。
    """
    import json

    import pet.chat.models as chat_models

    built: list[int] = []

    class CountingStore(chat_models.SecretStore):
        def __init__(self, *args, **kwargs):
            built.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(chat_models, "SecretStore", CountingStore)
    monkeypatch.setattr(CountingStore, "available", True)
    from pet.config import Config

    first = Config(tmp_path)
    first.save()  # 落一份真实 config.json：fresh 目录不会走迁移
    assert built == [], "首次保存不该构造 SecretStore"

    Config(tmp_path)  # 重载：盘上没有明文 key
    assert built == [], f"盘上没有明文 Key 却构造了 {len(built)} 次 SecretStore"

    # 有明文 key 的旧盘：必须照旧迁移（构造 store、写入、摘掉明文）
    path = Config(tmp_path).path
    raw = json.loads(path.read_text(encoding="utf-8"))
    providers = raw.setdefault("chat", {}).setdefault("providers", {})
    providers.setdefault("openai-main", {})["api_key"] = "sk-plaintext-legacy"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    built.clear()
    monkeypatch.setattr(
        chat_models.SecretStore, "get", lambda self, ref: "", raising=True)
    monkeypatch.setattr(
        chat_models.SecretStore, "set", lambda self, ref, value: True, raising=True)
    migrated = Config(tmp_path)
    assert built, "盘上有明文 Key 时必须构造 SecretStore 做迁移"
    assert migrated.get("chat")["providers"]["openai-main"].get("api_key") in (None, ""), (
        "迁移成功后明文必须被摘掉")
