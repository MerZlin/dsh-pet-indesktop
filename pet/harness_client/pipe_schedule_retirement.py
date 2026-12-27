"""Windows schedule writes whose native lifetime may outlast the replying thread."""
from __future__ import annotations

import atexit
import logging
import threading
from enum import Enum, auto
from time import monotonic

from . import transport as native
from .errors import HarnessTimeout, HarnessTransportClosed

ctypes = native.ctypes
wintypes = native.wintypes

_LOG = logging.getLogger(__name__)
_MAX_WRITES = 8
_MAX_BYTES = 32 * 1024 * 1024
_POLL_MS = 20
_MEM_COMMIT_RESERVE = 0x3000
_MEM_RELEASE = 0x8000
_PAGE_READWRITE = 4

_virtual_alloc = native._kernel32.VirtualAlloc
_virtual_alloc.argtypes = (wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD)
_virtual_alloc.restype = wintypes.LPVOID
_virtual_free = native._kernel32.VirtualFree
_virtual_free.argtypes = (wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD)
_virtual_free.restype = wintypes.BOOL

_COUNT_OFFSET = ctypes.sizeof(native._OVERLAPPED)
_BUFFER_OFFSET = _COUNT_OFFSET + ctypes.sizeof(wintypes.DWORD)
_HANDLE_FIELDS = ("_handle", "_read_event", "_write_event")


class _State(Enum):
    READY = auto()
    SUBMITTED = auto()
    RETIRED = auto()
    COMPLETED = auto()
    WAITING_READ = auto()
    RELEASE_FAILED = auto()


class _Release(Enum):
    UNATTEMPTED = auto()
    RELEASED = auto()
    FAILED = auto()
    UNKNOWN = auto()


class _Resource:
    def __init__(self, value=None):
        self.value = value
        self.release = _Release.UNATTEMPTED

    def dispose(self, name, release):
        if self.release is not _Release.UNATTEMPTED:
            return
        value = self.value
        if value is None:
            self.release = _Release.RELEASED  # no allocation was acquired
            return
        # Invalidate the live value before the call; a lost receipt never licenses
        # a second use of the address/handle, even if Windows recycles its value.
        self.release = _Release.UNKNOWN
        self.value = None
        try:
            ok = release(value)
        except Exception as error:  # noqa: BLE001 - quarantine this item and continue with its siblings
            _LOG.error("Release outcome unknown for named pipe schedule %s (%s): %s",
                       name, value, type(error).__name__)
        else:
            self.release = _Release.RELEASED if ok else _Release.FAILED
            if not ok:
                _LOG.error("Cannot release named pipe schedule %s (%s): win32 error %s",
                           name, value, ctypes.get_last_error())


def _release_pipe_handles(values, resources):
    interrupted = None
    for field, value, item in zip(_HANDLE_FIELDS, values, resources, strict=True):
        item.value = value
        try:
            item.dispose(field, native._CloseHandle)
        except BaseException as error:
            if interrupted is None:
                interrupted = error
    if interrupted is not None:
        raise interrupted


class _ScheduleWrite:
    def __init__(self, pipe, size):
        self.pipe = pipe
        self.size = size + _BUFFER_OFFSET
        self.state = _State.READY
        self.page = _Resource()
        self.handles = tuple(_Resource() for _ in _HANDLE_FIELDS)
        self.overlap = None
        self.count = None
        self.written = 0
        self.cancel_requested = False
        self.slot_charged = True

    def allocate(self, payload):
        # A wrapper can lose VirtualAlloc's return value too. Keep its byte charge
        # if no address/NULL receipt made it back; there is no safe address to free.
        self.page.release = _Release.UNKNOWN
        address = _virtual_alloc(None, self.size, _MEM_COMMIT_RESERVE, _PAGE_READWRITE)
        self.page.value = address
        self.page.release = _Release.UNATTEMPTED
        if not address:
            raise native._schedule_deadline_miss(
                f"cannot allocate schedule write storage (win32 error {ctypes.get_last_error()})", 0,
            )
        # ctypes views do not own these pages, including at interpreter teardown.
        self.overlap = native._OVERLAPPED.from_address(address)
        self.count = wintypes.DWORD.from_address(address + _COUNT_OFFSET)
        ctypes.memmove(address + _BUFFER_OFFSET, payload, len(payload))

    def release_storage(self):
        self.overlap = self.count = None
        self.page.dispose("storage", lambda address: _virtual_free(address, 0, _MEM_RELEASE))

    def mark_submission(self):
        self.state = _State.SUBMITTED

    def write(self, size, deadline, stop):
        while self.written < size:
            offset = self.written
            with self.pipe._io_lock:
                if self.pipe._closed or stop.is_set():
                    raise HarnessTransportClosed("schedule write cancelled")
                if monotonic() >= deadline:
                    raise native._schedule_deadline_miss("named pipe schedule write timed out", offset)
                address = self.page.value
                prepared = self.pipe._prepare_io(self.pipe._write_event)
                ctypes.memmove(address, ctypes.byref(prepared), _COUNT_OFFSET)
                self.count.value = 0
                args = (self.pipe._handle, address + _BUFFER_OFFSET + offset, size - offset,
                        ctypes.byref(self.count), ctypes.byref(self.overlap))
                # Mark at the ctypes boundary, not at entry to a Python wrapper.
                # Once marked, a lost return is not proof of any byte count.
                probe = native._write_submission
                previous = getattr(probe, "mark", None)
                try:
                    probe.mark = self.mark_submission
                    ok = native._WriteFile(*args)
                    error = 0 if ok else ctypes.get_last_error()
                finally:
                    probe.mark = previous
                if error == native._ERROR_IO_PENDING:
                    self.state = _State.SUBMITTED
            if error == native._ERROR_IO_PENDING:
                ok, written, error = self.wait(deadline, stop)
            else:
                written = self.count.value
            if not ok or not 0 < written <= size - offset:
                self.state = _State.READY
                raise HarnessTransportClosed(f"named pipe schedule write failed (win32 error {error}, count {written})")
            self.written += written
            self.state = _State.READY

    def wait(self, deadline, stop):
        while True:
            if self.pipe._closed or stop.is_set():
                raise HarnessTransportClosed("schedule write cancelled")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise HarnessTimeout("named pipe schedule write timed out")
            wait = native._WaitForSingleObject(self.overlap.hEvent, min(_POLL_MS, int(remaining * 1000) + 1))
            if wait == native._WAIT_TIMEOUT:
                continue
            if wait != native._WAIT_OBJECT_0:
                raise HarnessTransportClosed(f"named pipe wait failed (win32 error {ctypes.get_last_error()})")
            result = self.completion()
            if result is None:
                raise HarnessTransportClosed("named pipe schedule completion could not be verified")
            return result

    def completion(self):
        result = self.pipe._completion_result(self.overlap, block=False)
        if self.overlap.Internal == native._STATUS_PENDING or result[2] in (
            native._ERROR_IO_INCOMPLETE, native._ERROR_IO_PENDING, native._ERROR_INVALID_HANDLE,
        ):
            return None
        return result

    def reader_released(self):
        if self.state is _State.WAITING_READ:
            _RETIREMENT.retire(self, _State.COMPLETED)

    def reap(self):
        if not self.cancel_requested:
            self.cancel_requested = True
            # The connection is sealed and every submission window has closed.
            try:
                native._CancelIoEx(self.pipe._handle, None)
            except Exception:  # noqa: BLE001 - cancellation is not a completion receipt
                _LOG.exception("Cannot cancel retired named pipe I/O")
        if self.state is _State.RETIRED:
            if native._WaitForSingleObject(self.overlap.hEvent, 0) != native._WAIT_OBJECT_0:
                return
            if self.completion() is None:
                return
            self.state = _State.COMPLETED
        try:
            try:
                self.release_storage()
            finally:
                self.reap_handles()
        except BaseException:  # noqa: BLE001 - a release interruption must not stop other records
            _LOG.exception("Interrupted releasing retired named pipe schedule write")

    def reap_handles(self):
        pipe = self.pipe
        if not pipe._io_lock.acquire(blocking=False):
            return
        try:
            if "read" in pipe._io_users:
                _RETIREMENT.retire(self, _State.WAITING_READ)
                return
            try:
                values = tuple(getattr(pipe, field) for field in _HANDLE_FIELDS)
                for field in _HANDLE_FIELDS:
                    setattr(pipe, field, None)
                _release_pipe_handles(values, self.handles)
            finally:
                pipe._schedule_write = None
                pipe._io_users.remove("write")
                _RETIREMENT.settle(self, handles_ok=all(
                    item.release is _Release.RELEASED for item in self.handles
                ))
        finally:
            pipe._io_lock.release()


class _Retirement:
    def __init__(self):
        self.changed = threading.Condition()
        self.records = set()
        self.worker = None
        self._generation = None
        self.sealed = False

    def reserve(self, record):
        with self.changed:
            slots = sum(item.slot_charged for item in self.records)
            pages = sum(item.size for item in self.records if item.page.release is not _Release.RELEASED)
            if self.sealed or slots >= _MAX_WRITES or pages + record.size > _MAX_BYTES:
                raise native._schedule_deadline_miss("named pipe schedule retirement capacity unavailable", 0)
            if self.worker is None:
                try:
                    self._start_worker_locked(can_relay=True)
                except (RuntimeError, OSError) as error:
                    raise native._schedule_deadline_miss("cannot start named pipe schedule reaper", 0) from error
            self.records.add(record)

    def _start_worker_locked(self, *, can_relay):
        generation = object()
        worker = threading.Thread(target=self.run, args=(generation, can_relay),
                                  name="harness-pipe-retirement", daemon=True)
        self._generation, self.worker = generation, worker
        try:
            worker.start()
        except BaseException:
            # Even a genuinely started thread cannot enter with a revoked token.
            self._generation = self.worker = None
            raise

    def finish(self, record):
        with self.changed:
            self.records.discard(record)
            self.changed.notify_all()

    def settle(self, record, *, handles_ok):
        with self.changed:
            record.slot_charged = not handles_ok
            if handles_ok and record.page.release is _Release.RELEASED:
                self.records.remove(record)
            else:
                record.state = _State.RELEASE_FAILED
            self.changed.notify_all()

    def retire(self, record, state):
        with self.changed:
            record.state = state
            self.changed.notify_all()

    def seal(self):
        with self.changed:
            self.sealed = True

    def _has_work_locked(self):
        return any(record.state is not _State.RELEASE_FAILED for record in self.records)

    def run(self, generation, can_relay):
        def ready():
            return [record for record in self.records
                    if record.state in (_State.RETIRED, _State.COMPLETED)]

        try:
            with self.changed:
                if self._generation is not generation:
                    return
            while True:
                with self.changed:
                    if not self._has_work_locked():
                        self._generation = self.worker = None
                        self.changed.notify_all()
                        return
                    batch = ready()
                    if not batch:
                        self.changed.wait()
                        continue
                for record in batch:
                    try:
                        record.reap()
                    except Exception:  # noqa: BLE001 - a failed probe must never drop its owner
                        _LOG.exception("Failed to reap named pipe schedule write")
                with self.changed:
                    if ready():
                        self.changed.wait(_POLL_MS / 1000)
        except BaseException:  # noqa: BLE001 - contain an unexpected exit at the worker boundary
            _LOG.exception("Named pipe schedule reaper exited unexpectedly")
        finally:
            with self.changed:
                if self._generation is generation:
                    self._generation = self.worker = None
                    self.changed.notify_all()
                    if not self.sealed and self._has_work_locked():
                        # One successor per chain, even if it dies before doing any work.
                        if can_relay:
                            try:
                                self._start_worker_locked(can_relay=False)
                            except BaseException:  # noqa: BLE001 - keep unresolved charges on start failure
                                _LOG.exception("Cannot start replacement named pipe schedule reaper")
                        else:
                            _LOG.error("Named pipe schedule reaper relay exhausted with work remaining")


_RETIREMENT = _Retirement()
atexit.register(_RETIREMENT.seal)


def write_schedule(pipe, data, deadline, stop):
    payload = bytes(data)
    record = _ScheduleWrite(pipe, len(payload))
    published = False
    try:
        with pipe._io_lock:
            if pipe._closed or not pipe.started or stop.is_set():
                raise HarnessTransportClosed("named pipe schedule write cancelled")
            if "write" in pipe._io_users:
                raise HarnessTransportClosed("named pipe already has a write operation")
            if monotonic() >= deadline:
                raise native._schedule_deadline_miss("named pipe schedule write timed out", 0)
            if not payload:
                return
            try:
                _RETIREMENT.reserve(record)
                pipe._schedule_write = record
                pipe._io_users.add("write")
                published = True
            except BaseException:
                published = False
                pipe._schedule_write = None
                pipe._io_users.discard("write")
                _RETIREMENT.finish(record)
                raise
        record.allocate(payload)
        record.write(len(payload), deadline, stop)
    finally:
        if published:
            with pipe._io_lock:
                if 0 < record.written < len(payload):
                    pipe._closed = True
                _finish_write(pipe, record)


def _finish_write(pipe, record):
    if record.state is _State.SUBMITTED:
        pipe._closed = True
        _RETIREMENT.retire(record, _State.RETIRED)
        return
    if pipe._closed:
        _RETIREMENT.retire(record, _State.COMPLETED)
        return
    try:
        record.release_storage()
    finally:
        pipe._schedule_write = None
        pipe._io_users.discard("write")
        _RETIREMENT.settle(record, handles_ok=True)
