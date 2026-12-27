# -*- coding: utf-8 -*-
"""B 层 runner 读「既有配置」的接缝：产品把密钥存在系统钥匙串里。

`config.json` 的 provider 段只留 ``api_key_ref``（指向系统钥匙串的引用），明文
``api_key`` 是空串——这是产品的存储形状（``pet/secret_store.py::SecretStore``，
写入点在 `pet/chat/settings_dialog.py` 与 `pet/chat/ai_settings_page.py`）。
runner 若只读 ``api_key``，一份**完整可用**的真实配置会被报成「缺少配置」，
于是「真实 provider 不可用」这个结论建立在读错字段上。

这些用例不碰真钥匙串：密钥读取被替换成内存里的假存储。
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts import agent_acceptance_live as live


class _FakeSecretStore:
    """替身：只回答 ``ref -> value``，不触碰任何真实凭据存储。"""

    entries: dict[str, str] = {}

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def get(self, ref):
        return self.entries.get(str(ref), "")


def _write_config(root: Path, provider: dict, *, active: str = "api-2") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text(
        json.dumps({"chat": {"active_provider": active, "providers": {active: provider}}},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return root


def test_config_dir_resolves_key_from_secret_store_reference(tmp_path, monkeypatch):
    """只有 ``api_key_ref``（无明文 key）的配置必须被认成可用 provider。"""
    _FakeSecretStore.entries = {"provider/api-2": "sk-test-only-not-a-real-key"}
    monkeypatch.setattr(live, "_SECRET_STORE_FACTORY", _FakeSecretStore, raising=True)
    root = _write_config(
        tmp_path / "cfg",
        {"name": "合成", "base_url": "https://api.example.invalid",
         "api_key_ref": "provider/api-2", "model": "demo-model"},
    )
    provider = live._from_config_dir(str(root))
    assert provider.error == "", provider.error
    assert provider.api_key == "sk-test-only-not-a-real-key"
    assert provider.model == "demo-model"
    assert provider.host == "api.example.invalid"


def test_config_dir_plaintext_key_still_wins(tmp_path, monkeypatch):
    """明文 ``api_key`` 仍在时不被钥匙串覆盖（老配置与测试夹具都能用）。"""
    _FakeSecretStore.entries = {"provider/api-2": "from-keyring"}
    monkeypatch.setattr(live, "_SECRET_STORE_FACTORY", _FakeSecretStore, raising=True)
    root = _write_config(
        tmp_path / "cfg",
        {"base_url": "https://api.example.invalid", "api_key": "plain", "model": "m"},
    )
    provider = live._from_config_dir(str(root))
    assert provider.api_key == "plain"


def test_missing_key_error_names_the_config_field(tmp_path, monkeypatch):
    """缺 key 的诊断必须说清楚「配置里哪个字段空」，不能只说缺环境变量。

    ``--config-dir`` 路径下根本没有环境变量这回事，旧文案会把人引到错误的方向
    （以为设个环境变量就好，其实配置里 **引用** 与 **明文** 两处都空）。
    """
    _FakeSecretStore.entries = {}
    monkeypatch.setattr(live, "_SECRET_STORE_FACTORY", _FakeSecretStore, raising=True)
    root = _write_config(
        tmp_path / "cfg",
        {"base_url": "https://api.example.invalid", "api_key_ref": "provider/api-2", "model": "m"},
    )
    provider = live._normalize(live._from_config_dir(str(root)))
    assert provider.error, "缺 key 必须报错，不能当成可用 provider"
    assert "api_key" in provider.error, provider.error


def test_env_source_never_touches_secret_store(monkeypatch):
    """环境变量路径不读钥匙串：显式给定的配置不该被本机凭据存储影响。"""
    def _boom(*_a, **_k):  # pragma: no cover - 被调用即失败
        raise AssertionError("env 来源不应访问系统钥匙串")

    monkeypatch.setattr(live, "_SECRET_STORE_FACTORY", _boom, raising=True)
    monkeypatch.setenv(live.ENV_BASE_URL, "https://api.example.invalid")
    monkeypatch.setenv(live.ENV_API_KEY, "env-key")
    monkeypatch.setenv(live.ENV_MODEL, "m")
    provider = live.resolve_provider(live.SecretRegistry())
    assert provider.error == "", provider.error
    assert provider.api_key == "env-key"
    assert provider.source == "env"
