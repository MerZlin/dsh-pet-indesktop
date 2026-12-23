"""Process-wide admission for non-overlapping mod background workers.

Ownership outlives a runtime instance: unloading a mod does not make a blocked
worker disappear. Cancellation remains cooperative and belongs to the caller.
"""
from __future__ import annotations

import threading
from collections.abc import Callable

_lock = threading.Lock()
_workers: dict[str, set[threading.Thread]] = {}


def try_start_worker(
    owner: str, target: Callable[[], None], *, name: str, max_live: int = 1,
) -> threading.Thread | None:
    """Bound live workers per owner, including cancelled runtime generations."""
    with _lock:
        for key, workers in tuple(_workers.items()):
            workers.intersection_update(worker for worker in workers if worker.is_alive())
            if not workers:
                del _workers[key]
        workers = _workers.setdefault(owner, set())
        if len(workers) >= max(1, int(max_live)):
            return None
        worker = threading.Thread(target=target, name=name, daemon=True)
        workers.add(worker)
        try:
            worker.start()
        except BaseException:
            workers.discard(worker)
            if not workers:
                del _workers[owner]
            raise
        # Keep the reference until a later admission sees actual thread exit.
        return worker
