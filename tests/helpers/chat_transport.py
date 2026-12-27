"""Offline provider port for UI tests that inspect request assembly."""

from PySide6.QtCore import QEventLoop, QTimer


def wait_until(predicate, timeout_ms=10_000):
    if predicate():
        return True
    loop = QEventLoop()
    poll = QTimer()
    poll.setInterval(5)
    poll.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline = QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(loop.quit)
    poll.start()
    deadline.start(timeout_ms)
    try:
        loop.exec()
    finally:
        poll.stop()
        deadline.stop()
    return bool(predicate())


class _RecordingProvider:
    def __init__(self, capture):
        self.capture = capture

    def stream(self, messages, config, cancel):
        self.capture(messages, config)
        # These tests inspect outgoing data, not replies. Terminate without
        # appending a turn to history through the real worker's stopped path.
        cancel.set()
        return iter(())


def record_requests(monkeypatch, surface, capture):
    monkeypatch.setattr(surface.service, "provider", _RecordingProvider(capture))


def send_and_wait(surface, send):
    send()
    assert wait_until(lambda: surface._active_request_id is None and not surface.service.busy), (
        "chat request did not settle")
