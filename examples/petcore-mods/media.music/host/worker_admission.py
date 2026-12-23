"""Pure music runtime seam; the host composition point binds process-wide admission."""
from __future__ import annotations

_admit = None


def bind(admit):
    global _admit
    _admit = admit


def try_start_worker(owner, target, *, name, max_live=1):
    if _admit is None:
        return None
    return _admit(owner, target, name=name, max_live=max_live)
