# -*- coding: utf-8 -*-
"""TTS compatibility facade delegates to the single SecretStore."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from pet import tts_secrets  # noqa: E402
from pet.secret_store import SecretStore as SharedSecretStore  # noqa: E402


class _WorkingBackend:
    def __init__(self):
        self.store = {}

    def get_password(self, service, ref):
        return self.store.get((service, ref))

    def set_password(self, service, ref, value):
        self.store[(service, ref)] = value

    def delete_password(self, service, ref):
        self.store.pop((service, ref), None)


FailKeyring = type(
    "Keyring",
    (),
    {
        "__module__": "keyring.backends.fail",
        "get_password": lambda self, service, ref: (_ for _ in ()).throw(
            RuntimeError("backend unavailable")
        ),
        "set_password": lambda self, service, ref, value: (_ for _ in ()).throw(
            RuntimeError("backend unavailable")
        ),
        "delete_password": lambda self, service, ref: (_ for _ in ()).throw(
            RuntimeError("backend unavailable")
        ),
    },
)


class _FailBackend(FailKeyring):
    pass


NullKeyring = type(
    "Keyring",
    (),
    {
        "__module__": "keyring.backends.null",
        "get_password": lambda self, service, ref: None,
        "set_password": lambda self, service, ref, value: None,
        "delete_password": lambda self, service, ref: None,
    },
)


class _NullBackend(NullKeyring):
    pass


class _FakeKeyring:
    def __init__(self, backend):
        self.backend = backend

    def get_keyring(self):
        if isinstance(self.backend, FailKeyring):
            return FailKeyring()
        if isinstance(self.backend, NullKeyring):
            return NullKeyring()
        return self.backend

    def get_password(self, service, ref):
        return self.backend.get_password(service, ref)

    def set_password(self, service, ref, value):
        return self.backend.set_password(service, ref, value)

    def delete_password(self, service, ref):
        return self.backend.delete_password(service, ref)


@pytest.mark.parametrize(
    "backend,available,written,persisted,state",
    [
        (_WorkingBackend(), True, True, True, "working"),
        (_FailBackend(), False, False, False, "fail"),
        (_NullBackend(), False, False, False, "null"),
        (None, False, False, False, "absent"),
    ],
    ids=("ok", "fail", "null", "absent"),
)
def test_chat_and_tts_facades_share_backend_verdict(
    monkeypatch, backend, available, written, persisted, state
):
    fake = _FakeKeyring(backend) if backend is not None else None
    if fake is None:
        monkeypatch.setitem(sys.modules, "keyring", None)
    else:
        monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = state
        self._memory = {} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    store = SharedSecretStore()
    assert store.available is available
    assert store.state == state
    assert store.set("tts/mimo", "test-secret") is written
    assert store.clear("tts/mimo") is (state == "working")
    assert tts_secrets.set("tts/mimo", "test-secret") is written
    assert tts_secrets.persisted("tts/mimo") is persisted
    assert tts_secrets.status("tts/mimo") == (
        "working" if written else "memory-only"
    )
    if not written:
        assert tts_secrets.get("tts/mimo") == "test-secret"
    if written:
        assert tts_secrets.get("tts/mimo") == "test-secret"
        assert fake.backend.store == {
            ("dsh-pet-standalone", "tts/mimo"): "test-secret"
        }


class _ReadErrorBackend(_WorkingBackend):
    def get_password(self, service, ref):
        raise RuntimeError("read failed: do-not-log-this-secret")


class _ReadErrorKeyring(_FakeKeyring):
    def get_password(self, service, ref):
        raise RuntimeError("backend unavailable")


def test_read_error_is_not_missing_or_memory_fallback(monkeypatch, caplog):
    fake = _ReadErrorKeyring(_ReadErrorBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {"tts/mimo": "sentinel-not-a-real-key"} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    store = SharedSecretStore(memory_fallback=True)
    with caplog.at_level("WARNING"):
        assert store.get("tts/mimo") == ""
    assert "do-not-log-this-secret" not in " ".join(
        record.getMessage() for record in caplog.records
    )
    assert store.status("tts/mimo") == "read-error"
    assert store.persisted("tts/mimo") is False
    assert tts_secrets.status("tts/mimo") == "read-error"


def test_write_readback_error_keeps_memory_only_truth(monkeypatch):
    fake = _ReadErrorKeyring(_WorkingBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    assert tts_secrets.set("tts/mimo", "sentinel-not-a-real-key") is False
    assert tts_secrets.get("tts/mimo") == ""
    assert tts_secrets.status("tts/mimo") == "read-error"
    assert tts_secrets.persisted("tts/mimo") is False
    tts_secrets.clear("tts/mimo")
    assert tts_secrets.status("tts/mimo") == "read-error"


def test_clear_failure_preserves_memory_only_value(monkeypatch):
    class _DeleteErrorBackend(_WorkingBackend):
        def delete_password(self, service, ref):
            raise RuntimeError("backend unavailable")

    fake = _FakeKeyring(_DeleteErrorBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {"tts/mimo": "sentinel-not-a-real-key"}

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()

    assert tts_secrets.clear("tts/mimo") is False

    assert tts_secrets.get("tts/mimo") == "sentinel-not-a-real-key"
    assert tts_secrets.status("tts/mimo") == "memory-only"
    assert fake.backend.store == {}


def test_clear_ignores_silent_delete_and_preserves_memory(monkeypatch):
    class _SilentDeleteBackend(_WorkingBackend):
        def delete_password(self, service, ref):
            pass

    backend = _SilentDeleteBackend()
    backend.store[("dsh-pet-standalone", "tts/mimo")] = "old-secret"
    fake = _FakeKeyring(backend)
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {"tts/mimo": "memory-copy"} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    store = SharedSecretStore(memory_fallback=True)

    assert store.clear("tts/mimo") is False
    assert store.get("tts/mimo") == "old-secret"
    assert store._memory["tts/mimo"] == "memory-copy"
    assert backend.store[("dsh-pet-standalone", "tts/mimo")] == "old-secret"


def test_clear_readback_error_is_failure_and_preserves_memory(monkeypatch):
    backend = _WorkingBackend()
    backend.store[("dsh-pet-standalone", "tts/mimo")] = "old-secret"
    fake = _ReadErrorKeyring(backend)
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {"tts/mimo": "memory-copy"} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    store = SharedSecretStore(memory_fallback=True)

    assert store.clear("tts/mimo") is False
    assert store._memory["tts/mimo"] == "memory-copy"
    assert ("dsh-pet-standalone", "tts/mimo") not in backend.store


def test_clear_confirmed_missing_returns_true_and_clears_instance_memory(monkeypatch):
    backend = _WorkingBackend()
    backend.store[("dsh-pet-standalone", "tts/mimo")] = "old-secret"
    fake = _FakeKeyring(backend)
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {"tts/mimo": "memory-copy"} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    store = SharedSecretStore(memory_fallback=True)

    assert store.clear("tts/mimo") is True
    assert store.get("tts/mimo") == ""
    assert store._memory == {}
    assert backend.store == {}


def test_memory_fallback_is_isolated_per_store_instance(monkeypatch):
    fake = _FakeKeyring(_FailBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)
    first = SharedSecretStore(memory_fallback=True)
    second = SharedSecretStore(memory_fallback=True)

    assert first.set("tts/mimo", "instance-secret") is False
    assert first.get("tts/mimo") == "instance-secret"
    assert second.get("tts/mimo") == ""
    assert second.status("tts/mimo") == "fail"


def test_tts_facade_shares_its_own_store_instance_memory(monkeypatch):
    fake = _FakeKeyring(_FailBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)

    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "fail"
        self._memory = {} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()

    assert tts_secrets.set("tts/mimo", "facade-secret") is False
    assert tts_secrets.get("tts/mimo") == "facade-secret"
    assert tts_secrets.status("tts/mimo") == "memory-only"
    assert tts_secrets.clear("tts/mimo") is False
    assert tts_secrets.get("tts/mimo") == "facade-secret"
    assert tts_secrets.status("tts/mimo") == "memory-only"


def test_secret_store_logs_backend_failure_without_secret(monkeypatch, caplog):
    fake = _FakeKeyring(_FailBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)
    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = fake
        self._usable = "working"
        self._memory = {} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    secret = "do-not-log-this-secret"

    with caplog.at_level("WARNING"):
        assert tts_secrets.set("tts/mimo", secret) is False

    messages = " ".join(record.getMessage() for record in caplog.records)
    formatted = " ".join(
        record.getMessage() + (record.exc_text or "") for record in caplog.records
    )
    assert "保存凭据失败" in messages
    assert secret not in messages
    assert secret not in formatted
    assert all(record.exc_info is None for record in caplog.records)


def test_clear_failure_does_not_log_secret(monkeypatch, caplog):
    class _DeleteErrorBackend(_WorkingBackend):
        def delete_password(self, service, ref):
            raise RuntimeError("delete failed: do-not-log-this-secret")

    fake = _FakeKeyring(_DeleteErrorBackend())
    monkeypatch.setitem(sys.modules, "keyring", fake)
    store = SharedSecretStore()

    with caplog.at_level("WARNING"):
        assert store.clear("tts/mimo") is False

    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "清除凭据失败" in messages
    assert "do-not-log-this-secret" not in messages
    assert all(record.exc_info is None for record in caplog.records)


def test_tts_facade_calls_shared_store_when_chat_is_blocked():
    script = """
import importlib.abc
import sys
class BlockChat(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'pet.chat' or fullname.startswith('pet.chat.'):
            raise ModuleNotFoundError(fullname)
sys.meta_path.insert(0, BlockChat())
from pet import tts_secrets
from pet.secret_store import SecretStore

class Backend:
    def __init__(self):
        self.values = {}
    def get_password(self, service, ref):
        return self.values.get((service, ref))
    def set_password(self, service, ref, value):
        self.values[(service, ref)] = value
    def delete_password(self, service, ref):
        self.values.pop((service, ref), None)

class Keyring:
    def __init__(self):
        self.backend = Backend()
    def get_keyring(self):
        return self.backend
    def get_password(self, service, ref):
        return self.backend.get_password(service, ref)
    def set_password(self, service, ref, value):
        return self.backend.set_password(service, ref, value)
    def delete_password(self, service, ref):
        return self.backend.delete_password(service, ref)

keyring = Keyring()
def init_store(self, *, memory_fallback=False):
    self.service_name = 'dsh-pet-standalone'
    self._keyring = keyring
    self._usable = 'working'
    self._memory = {} if memory_fallback else None
SecretStore.__init__ = init_store
tts_secrets._store.cache_clear()
assert tts_secrets.set('tts/mimo', 'sentinel-not-a-real-key') is True
assert tts_secrets.get('tts/mimo') == 'sentinel-not-a-real-key'
assert tts_secrets.persisted('tts/mimo') is True
tts_secrets.clear('tts/mimo')
assert tts_secrets.get('tts/mimo') == ''
assert tts_secrets.persisted('tts/mimo') is False
assert keyring.backend.values == {}
assert 'pet.chat' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO, capture_output=True,
        text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_no_keyring_facade_fails_without_memory_fallback(monkeypatch):
    tts_secrets.reset_memory()
    monkeypatch.setitem(sys.modules, "keyring", None)
    def _init_store(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = None
        self._usable = "absent"
        self._memory = {} if memory_fallback else None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_store)
    tts_secrets._store.cache_clear()
    def _init_without_memory(self, *, memory_fallback=False):
        self.service_name = "dsh-pet-standalone"
        self._keyring = None
        self._usable = "absent"
        self._memory = None

    monkeypatch.setattr(SharedSecretStore, "__init__", _init_without_memory)
    tts_secrets._store.cache_clear()

    assert tts_secrets.set("tts/mimo", "test-secret") is False
    assert tts_secrets.get("tts/mimo") == ""
    assert tts_secrets.persisted("tts/mimo") is False


def test_mimo_ref_is_namespaced():
    assert tts_secrets.MIMO_API_KEY_REF == "tts/mimo"
    assert tts_secrets.SERVICE_NAME == "dsh-pet-standalone"
