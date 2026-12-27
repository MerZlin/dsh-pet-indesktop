"""Exercise a real queued acknowledgement after its worker's C++ object is gone."""

from threading import Event

from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, Qt


def check_retired_worker_identity(clip):
    """Delay GUI dispatch until Qt destroys the old worker, then close the current one."""
    old = clip._worker
    destroyed = Event()
    old.destroyed.connect(destroyed.set, Qt.ConnectionType.DirectConnection)
    try:
        clip._revive_prefetch_worker()
        assert QMetaObject.invokeMethod(old, "retire", Qt.ConnectionType.QueuedConnection)
        assert destroyed.wait(15), "old worker did not retire"
        QCoreApplication.sendPostedEvents(clip, QEvent.Type.MetaCall)
        assert not clip._drained, "a stale acknowledgement released a live clip"
    finally:
        clip.close()
