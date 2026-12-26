"""Single-flight cold connection acquisition for a Harness lane."""
from threading import Event, Lock, Thread

from PySide6.QtCore import QObject, Qt, Signal

from . import harness_session, harness_sessions


class _Acquisition:
    def __init__(self):
        self.done = Event()
        self.retired = False
        self.assistant = None
        self.notice = ''
        self.error = None

    def get(self, cancel):
        while not cancel.is_set():
            if self.done.wait(0.1):
                if self.retired:
                    break
                if self.error is not None:
                    raise self.error
                return self.assistant
        raise InterruptedError('task records connection cancelled')


class LaneConnection(QObject):
    ready = Signal(object)

    def __init__(self, parent, on_ready):
        super().__init__(parent)
        self._lock = Lock()
        self._pending = None
        self._on_ready = on_ready
        self.ready.connect(self._publish, Qt.ConnectionType.QueuedConnection)
        parent.destroyed.connect(lambda *_: self.retire_pending())

    def pending(self):
        return self._pending is not None

    def retire_pending(self):
        with self._lock:
            ticket, self._pending = self._pending, None
            if ticket is None:
                return
            ticket.retired = True
            assistant = ticket.assistant
            ticket.done.set()
        if assistant is not None:
            Thread(target=harness_sessions._close_quietly, args=(assistant,),
                   name='assistant-cold-release', daemon=True).start()

    def acquire(self, config, sid):
        if self._pending is None:
            ticket = self._pending = _Acquisition()
            Thread(target=self._connect, args=(ticket, config, sid),
                   name='assistant-cold-connection', daemon=True).start()
        return self._pending.get

    def _connect(self, ticket, config, sid):
        assistant = None
        try:
            kept = harness_sessions.take(config, sid)
            ticket.notice = kept.notice
            assistant = kept.assistant if kept else harness_session.HarnessAssistant(config)
        except Exception as error:  # noqa: BLE001 - delivered to the reader
            ticket.error = error.with_traceback(None)
        with self._lock:
            accepted = not ticket.retired
            if accepted:
                ticket.assistant = assistant
        if not accepted:
            if assistant is not None:
                harness_sessions._close_quietly(assistant)
            return
        try:
            self.ready.emit(ticket)
        except RuntimeError:
            pass  # The lane's QObject owner is already destroyed.

    def _publish(self, ticket):
        if self._pending is ticket:
            self._pending = None
            ticket.done.set()
            self._on_ready(ticket)
