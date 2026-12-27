"""Bounded disconnect delivery and the per-connection subscriber fence."""
from __future__ import annotations

import logging
import threading
from functools import partial
from weakref import WeakValueDictionary

LOGGER = logging.getLogger(__name__)
# Allow several concurrent disconnects with an observer, a subscriber and
# joined waiters on each, without sizing threads to the number of profiles.
# A hung hook or frame barrier holds a daemon seat until it returns. Full
# seats or failed starts degrade without retries or inline fallback.
SCHEDULE_NOTIFY_CAPACITY = 16


class _Dispatcher:
    def __init__(self):
        self._lock = threading.Lock()
        self._threads = {}
        self._counts = dict(pending=0, active=0, delivered=0, degraded=0)

    def _reap(self):
        for worker, seat in tuple(self._threads.items()):
            if not worker.is_alive():
                if seat.state in ('pending', 'active'):
                    self._transition(seat, 'degraded')
                del self._threads[worker]

    def _transition(self, seat, state):
        if seat.state is not None:
            self._counts[seat.state] -= 1
        self._counts[state] += 1
        seat.state = state if state in ('pending', 'active') else None

    def stats(self):
        with self._lock:
            self._reap()
            return self._counts.copy()

    def submit(self, callback, *, barriers=()):
        seat = _Seat()

        def run():
            with self._lock:
                if seat.state != 'pending':
                    return
            delivered = False
            try:
                for barrier in barriers:
                    barrier()
                with self._lock:
                    self._transition(seat, 'active')
                callback()
                delivered = True
            except BaseException:  # noqa: BLE001 - settle even a system-level callback failure
                LOGGER.exception('Harness schedule notification failed')
            finally:
                with self._lock:
                    self._transition(seat, 'delivered' if delivered else 'degraded')

        with self._lock:
            self._reap()
            if len(self._threads) >= SCHEDULE_NOTIFY_CAPACITY:
                self._counts['degraded'] += 1
                return
            worker = None
            admitted = False
            try:
                worker = threading.Thread(target=run, name='harness-schedule-disconnect', daemon=True)
                worker.start()
                # Thread bootstrap is acknowledged before start() returns. The
                # target takes this same lock, so a failed start cannot deliver.
                admitted = worker.is_alive()
            except BaseException as error:
                if not isinstance(error, Exception):
                    raise
            finally:
                if worker is not None and worker.is_alive():
                    self._threads[worker] = seat
                self._transition(seat, 'pending' if admitted else 'degraded')


class _Seat:
    state: str | None = None


_dispatcher = _Dispatcher()


def schedule_notification_stats() -> dict[str, int]:
    """Snapshot of bounded asynchronous work and cumulative terminal counts."""
    return _dispatcher.stats()


class _Subscriber:
    # Frame admission and the idle transition share the connection's state lock.
    # Callbacks keep their publisher thread; terminal waits outside that lock.
    def __init__(self, callback):
        self.callback = callback
        self.frame_threads = {}
        self.idle = threading.Event()
        self.idle.set()
        self.terminal_reserved = False

    def enter_frame(self, thread_id):
        self.frame_threads[thread_id] = self.frame_threads.get(thread_id, 0) + 1
        self.idle.clear()

    def leave_frame(self, thread_id):
        depth = self.frame_threads[thread_id] - 1
        if depth:
            self.frame_threads[thread_id] = depth
        else:
            del self.frame_threads[thread_id]
        if not self.frame_threads:
            self.idle.set()

    def invoke(self, item):
        self.callback(item)

    def deliver(self, item):
        try:
            self.invoke(item)
        except Exception:  # noqa: BLE001 - a subscriber must not kill the ordinary reader
            LOGGER.exception('harness client subscriber raised')


class DisconnectNotifications:
    def __init__(self, writer_barrier, failure_lock):
        self._writer_barrier = writer_barrier
        self._failure_lock = failure_lock
        self._lock = threading.Lock()
        self._subscribers = {}
        self._subscriber_gates = WeakValueDictionary()
        self._observers = {}
        self._sealed = False
        self._deferred = False
        self._terminal = None

    def observe(self, callback, client):
        with self._failure_lock, self._lock:
            if not self._sealed:
                self._observers[id(callback)] = callback
                return
            deferred = self._deferred
        self._deliver(partial(callback, client), deferred=deferred)

    def subscribe(self, callback):
        with self._failure_lock, self._lock:
            key = id(callback)
            subscriber = self._subscriber_gates.get(key)
            if subscriber is None:
                subscriber = self._subscriber_gates[key] = _Subscriber(callback)
            if not self._sealed:
                self._subscribers[key] = subscriber
            terminal, deferred = self._terminal, self._deferred
            deliver = terminal is not None and not subscriber.terminal_reserved
            if deliver:
                subscriber.terminal_reserved = True
        if deliver:
            self._terminal_to(subscriber, terminal, deferred)

        def unsubscribe():
            with self._lock:
                if self._subscribers.get(key) is subscriber:
                    del self._subscribers[key]

        return unsubscribe

    def frame(self, item):
        with self._lock:
            subscribers = tuple(self._subscribers.values())
        thread_id = threading.get_ident()
        for subscriber in subscribers:
            with self._lock:
                if self._sealed:
                    return
                subscriber.enter_frame(thread_id)
            try:
                subscriber.deliver(item)
            finally:
                with self._lock:
                    subscriber.leave_frame(thread_id)

    def seal(self, client, terminal, hooks, *, deferred):
        """Detach recipients once while publishing connection state. Return unlocked dispatch."""
        with self._lock:
            if self._sealed:
                return None
            self._sealed, self._deferred, self._terminal = True, deferred, terminal
            observers, self._observers = self._observers, {}
            subscribers, self._subscribers = self._subscribers, {}
            if terminal is not None:
                for subscriber in subscribers.values():
                    subscriber.terminal_reserved = True
        dispatched = False

        def notify(final_notice=None):
            nonlocal dispatched
            with self._lock:
                if dispatched:
                    return
                dispatched = True
            try:
                self._withdraw(hooks, deferred=deferred)
                for callback in observers.values():
                    self._deliver(partial(callback, client), deferred=deferred)
            finally:
                if terminal is not None or final_notice is not None:
                    for subscriber in subscribers.values():
                        self._terminal_to(subscriber, terminal, deferred, final_notice=final_notice)

        return notify

    def _terminal_to(self, subscriber, item, deferred, *, final_notice=None):
        def deliver(terminal_callback):
            try:
                if final_notice is not None:
                    subscriber.deliver(final_notice)
            finally:
                if item is not None:
                    terminal_callback(item)

        if not deferred:
            with self._lock:
                reentrant = threading.get_ident() in subscriber.frame_threads
            if not reentrant:
                subscriber.idle.wait()
                deliver(subscriber.deliver)
                return
        _dispatcher.submit(partial(deliver, subscriber.invoke),
                           barriers=(subscriber.idle.wait, self._writer_barrier))

    def _deliver(self, callback, *, deferred):
        if deferred:
            _dispatcher.submit(callback, barriers=(self._writer_barrier,))
        else:
            callback()

    @staticmethod
    def _withdraw(hooks, *, deferred):
        for hook in hooks:
            if deferred:
                # Qt's queued ticket signal must be able to run even while a
                # writer or a connection observer is parked.
                _dispatcher.submit(hook)
            else:
                hook()
