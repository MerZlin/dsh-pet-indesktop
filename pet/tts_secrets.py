"""TTS 凭据的兼容门面。"""

from __future__ import annotations

from functools import cache

from .secret_store import SERVICE_NAME as SERVICE_NAME
from .secret_store import SecretStore

MIMO_API_KEY_REF = "tts/mimo"


@cache
def _store() -> SecretStore:
    return SecretStore(memory_fallback=True)


def get(ref: str) -> str:
    return _store().get(ref)


def persisted(ref: str) -> bool:
    return _store().persisted(ref)


def status(ref: str) -> str:
    return _store().status(ref)


def set(ref: str, value: str) -> bool:  # noqa: A001
    text = str(value or "")
    if not text:
        clear(ref)
        return False
    return _store().set(ref, text)


def clear(ref: str) -> bool:
    return _store().clear(ref)


def reset_memory() -> None:
    if _store.cache_info().currsize:
        _store().reset_memory()
    _store.cache_clear()
