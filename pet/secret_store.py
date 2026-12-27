from __future__ import annotations

import importlib
import logging

SERVICE_NAME = "dsh-pet-standalone"
_LOG = logging.getLogger(SERVICE_NAME)
_PLACEHOLDER_BACKENDS = frozenset({
    "keyring.backends.fail.Keyring",
    "keyring.backends.null.Keyring",
})


def _keyring_module():
    try:
        import keyring
    except Exception as exc:
        _LOG.warning("无法加载凭据存储：%s", type(exc).__name__)
        return None
    return keyring


def _is_placeholder_backend(backend) -> bool:
    backend_type = type(backend)
    if f"{backend_type.__module__}.{backend_type.__name__}" in _PLACEHOLDER_BACKENDS:
        return True
    for module_name in _PLACEHOLDER_BACKENDS:
        try:
            module = importlib.import_module(module_name.rsplit(".", 1)[0])
        except Exception as exc:
            _LOG.debug("无法加载凭据占位后端：%s", type(exc).__name__)
            continue
        placeholder = getattr(module, "Keyring", None)
        if isinstance(placeholder, type) and isinstance(backend, placeholder):
            return True
    return False


class SecretStore:
    def __init__(self, service_name=SERVICE_NAME, *, memory_fallback=False):
        self.service_name = service_name
        keyring = _keyring_module()
        self._keyring = keyring
        self._usable = None
        self._memory = {} if memory_fallback else None

    def _backend_state(self) -> str:
        if self._keyring is None:
            return "absent"
        try:
            backend = self._keyring.get_keyring()
        except Exception as exc:
            _LOG.warning("无法检测凭据后端：%s", type(exc).__name__)
            return "fail"
        if backend is None:
            return "absent"
        if _is_placeholder_backend(backend):
            modules = {
                f"{cls.__module__}.{cls.__name__}"
                for cls in type(backend).__mro__
            }
            return (
                "null"
                if "keyring.backends.null.Keyring" in modules
                else "fail"
            )
        return "working"

    @property
    def state(self):
        if self._usable is None:
            self._usable = self._backend_state()
            if self._usable != "working":
                _LOG.warning("凭据存储不可用（后端状态：%s）", self._usable)
        return self._usable

    @property
    def available(self):
        return self.state == "working"

    def _read_persisted(self, ref):
        if not ref:
            return "missing", ""
        if self.state != "working":
            return self.state, ""
        try:
            value = self._keyring.get_password(self.service_name, ref)
        except Exception as exc:
            _LOG.warning("读取凭据失败：%s", type(exc).__name__)
            return "read-error", ""
        if value is None or value == "":
            return "missing", ""
        return "working", str(value)

    def get(self, ref):
        state, value = self._read_persisted(ref)
        if state == "working":
            return value
        if (
            state in {"missing", "fail", "null", "absent"}
            and self._memory is not None
        ):
            return self._memory.get(ref, "")
        return ""

    def set(self, ref, value):
        if not ref:
            return False
        if not self.available:
            if self._memory is not None:
                self._memory[ref] = value
            return False
        try:
            self._keyring.set_password(self.service_name, ref, value)
        except Exception as exc:
            if self._memory is not None:
                self._memory[ref] = value
            _LOG.warning("保存凭据失败：%s", type(exc).__name__)
            return False
        state, confirmed = self._read_persisted(ref)
        if state != "working" or confirmed != str(value):
            if self._memory is not None:
                self._memory[ref] = value
            _LOG.warning("保存凭据失败：后端未确认写入（状态：%s）", state)
            return False
        if self._memory is not None:
            self._memory.pop(ref, None)
        return True

    def clear(self, ref):
        if not ref:
            return False
        if not self.available:
            return False
        try:
            self._keyring.delete_password(self.service_name, ref)
        except Exception as exc:
            _LOG.warning("清除凭据失败：%s", type(exc).__name__)
            return False
        state, _ = self._read_persisted(ref)
        if state != "missing":
            _LOG.warning("清除凭据失败：后端未确认删除（状态：%s）", state)
            return False
        if self._memory is not None:
            self._memory.pop(ref, None)
        return True

    def status(self, ref):
        state, _ = self._read_persisted(ref)
        if (
            state in {"missing", "fail", "null", "absent"}
            and self._memory is not None
            and ref in self._memory
        ):
            return "memory-only"
        return state

    def persisted(self, ref):
        state, value = self._read_persisted(ref)
        return state == "working" and bool(value)

    def reset_memory(self):
        if self._memory is not None:
            self._memory.clear()
