from __future__ import annotations

import time

from PySide6.QtCore import QTimer

WRITE_TIMEOUT_S = 10.0
_POLL_MS = 15


class ReplyDelivery:
    def __init__(self, store, ticket, session, reply_id):
        self._store = store
        self._ticket = ticket
        self._session = session
        self._reply_id = reply_id
        self._deadline = time.monotonic() + WRITE_TIMEOUT_S
        self._completed = None

    def start(self, context, completed, *, closing=False):
        self._completed = completed
        if closing:
            self.finish_before_close()
        else:
            self._poll(context)

    def _poll(self, context):
        if self._completed is None:
            return
        state = self._state()
        if state == "pending" and time.monotonic() < self._deadline:
            QTimer.singleShot(_POLL_MS, context, lambda: self._poll(context))
        else:
            self._finish(state)

    def finish_before_close(self):
        if self._completed is None:
            return
        self._store.wait_for_ticket(self._ticket, timeout=max(0.0, self._deadline - time.monotonic()))
        self._finish(self._state())

    def cancel(self):
        self._completed = None

    def _state(self):
        return self._store.reply_state(self._ticket, self._session, self._reply_id)

    def _finish(self, state):
        completed, self._completed = self._completed, None
        if completed is not None:
            completed(state)
