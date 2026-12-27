from threading import Event
from time import monotonic

import pytest

from pet.harness_client import transport as native
from pet.harness_client.errors import HarnessTimeout, HarnessTransportClosed
from tests.test_harness_client_schedule import _consumable, _reply_client, _run_in_worker
from tests.test_harness_transport_ownership import _handle_open, _join, native_pipe as native_pipe


def _reject_cancel(*_):
    native.ctypes.set_last_error(5)
    return False


def _observe_pending(monkeypatch, winapi, after_issue=None):
    issued = Event()
    calls = []
    original = native._WriteFile

    def issue(handle, buffer, size, count, overlap):
        ok = original(handle, buffer, size, count, overlap)
        error = native.ctypes.get_last_error()
        assert not ok and error == winapi.ERROR_IO_PENDING
        calls.append((handle, native.ctypes.addressof(overlap._obj)))
        issued.set()
        if after_issue is not None:
            after_issue()
        native.ctypes.set_last_error(error)
        return ok

    monkeypatch.setattr(native, '_WriteFile', issue)
    return issued, calls


def test_real_pipe_schedule_reply_releases_write_lock_before_peer_disconnect_when_cancel_fails(
        native_pipe, monkeypatch):
    transport, winapi, server = native_pipe
    transport.start()
    client = _reply_client(transport=transport, local_budget=0.5)
    request = _consumable(client, remaining=30)
    issued, calls = _observe_pending(monkeypatch, winapi)
    monkeypatch.setattr(native, '_CancelIoEx', _reject_cancel)
    started = monotonic()
    worker, returned, exit_thread, outcomes = _hold_issuing_thread(lambda: client.respond_schedule_host(
        request, {'status': 'listed', 'padding': 'x' * (256 * 1024)}))
    try:
        assert issued.wait(2), 'the real Win32 write did not pend'
        ping, ping_outcome = _run_in_worker(client.ping)
        assert returned.wait(max(0, started + 3 - monotonic())), (
            'schedule reply still blocked while the peer is open and cancellation fails'
        )
        outcome, = outcomes
        assert isinstance(outcome, HarnessTimeout)
        assert not hasattr(outcome, 'written')
        assert client._write_lock.acquire(timeout=1)
        client._write_lock.release()
        _join(ping)
        assert isinstance(ping_outcome.get_nowait(), HarnessTransportClosed | HarnessTimeout)
        assert client.failure is outcome and client._schedule_stop.is_set()
        assert not client._pending and len(calls) == 1
        assert _handle_open(transport._handle)
        print(f'reply returned in {monotonic() - started:.3f}s with the peer open')
    finally:
        disconnected = native._kernel32.DisconnectNamedPipe(native.wintypes.HANDLE(server))
        exit_thread.set()
        _join(worker)
        assert disconnected


@pytest.fixture
def retirement():
    pytest.importorskip("_winapi")
    from pet.harness_client import pipe_schedule_retirement as module

    bank = module._RETIREMENT
    with bank.changed:
        assert bank.changed.wait_for(lambda: not bank.records, timeout=5)
    yield module
    with bank.changed:
        assert bank.changed.wait_for(lambda: not bank.records, timeout=5)
        worker = bank.worker
    if worker is not None:
        _join(worker)


def _hold_issuing_thread(target, *, exit_timeout=15):
    returned, exit_thread = Event(), Event()
    outcomes = []

    def run():
        try:
            outcomes.append(target())
        except BaseException as error:  # noqa: BLE001 - the test asserts the original outcome
            outcomes.append(error)
        finally:
            returned.set()
            assert exit_thread.wait(exit_timeout)

    worker, _ = _run_in_worker(run)
    return worker, returned, exit_thread, outcomes


def _wait_reclaimed(module, pipe):
    bank = module._RETIREMENT
    with bank.changed:
        assert bank.changed.wait_for(
            lambda: not any(record.pipe is pipe for record in bank.records), timeout=5,
        )


@pytest.mark.parametrize('fault', ['timeout', 'interrupt', 'wait-fails'])
def test_retired_schedule_write_preserves_native_pages_and_shared_handles(
        retirement, native_pipe, monkeypatch, fault):
    pipe, winapi, server = native_pipe
    pipe.start()
    handles = (pipe._handle, pipe._read_event, pipe._write_event)
    reading, reader_return = Event(), Event()
    original_read = native._ReadFile
    original_result = native._GetOverlappedResult
    result_failed, cancel_called, write_freed = Event(), Event(), Event()
    closed = []
    original_close = native._CloseHandle
    original_free = retirement._virtual_free
    original_wait = native._WaitForSingleObject
    writer_returns, close_entered = Event(), Event()

    def close(handle):
        ok = original_close(handle)
        if handle in handles:
            assert ok
            closed.append(handle)
        return ok

    def read(*args):
        ok = original_read(*args)
        error = native.ctypes.get_last_error()
        assert not ok and error == winapi.ERROR_IO_PENDING
        reading.set()
        native.ctypes.set_last_error(error)
        return ok

    def result(handle, ov, count, block):
        if ov._obj.hEvent == handles[2] and not result_failed.is_set():
            assert not block
            result_failed.set()
            native.ctypes.set_last_error(6)
            return False
        ok = original_result(handle, ov, count, block)
        error = 0 if ok else native.ctypes.get_last_error()
        if ov._obj.hEvent == handles[1]:
            assert reader_return.wait(5)
        native.ctypes.set_last_error(error)
        return ok

    def free(*args):
        overlap = native._OVERLAPPED.from_address(args[0])
        assert overlap.Internal != native._STATUS_PENDING
        assert original_wait(handles[2], 0) == native._WAIT_OBJECT_0
        ok = original_free(*args)
        assert ok
        write_freed.set()
        return ok

    def cancel(*args):
        cancel_called.set()
        return _reject_cancel(*args)

    def interrupt():
        assert close_entered.wait(5)
        assert writer_returns.wait(5)
        raise KeyboardInterrupt('native return interrupted')

    def wait(handle, ms):
        if fault == 'wait-fails' and handle == handles[2] and ms:
            native.ctypes.set_last_error(6)
            return 0xFFFFFFFF
        return original_wait(handle, ms)

    monkeypatch.setattr(native, '_CloseHandle', close)
    monkeypatch.setattr(native, '_ReadFile', read)
    monkeypatch.setattr(native, '_GetOverlappedResult', result)
    monkeypatch.setattr(native, '_WaitForSingleObject', wait)
    monkeypatch.setattr(native, '_CancelIoEx', cancel)
    monkeypatch.setattr(retirement, '_virtual_free', free)
    issued, calls = _observe_pending(monkeypatch, winapi, interrupt if fault == 'interrupt' else None)
    reader, reads = _run_in_worker(lambda: pipe.read_available(64))
    worker, returned, exit_thread, outcomes = _hold_issuing_thread(
        lambda: pipe.write_schedule(bytes(256 * 1024), monotonic() + 0.4, Event()),
    )
    try:
        assert reading.wait(5) and issued.wait(5)
        if fault == 'interrupt':
            def concurrent_close():
                close_entered.set()
                pipe.close()

            closer, close_result = _run_in_worker(concurrent_close)
            assert close_entered.wait(5)
            writer_returns.set()
            _join(closer)
            assert close_result.get_nowait() is None
        assert returned.wait(5)
        error, = outcomes
        assert isinstance(error, {'timeout': HarnessTimeout, 'interrupt': KeyboardInterrupt,
                                  'wait-fails': HarnessTransportClosed}[fault])
        assert cancel_called.wait(5)
        pipe.close()
        assert all(_handle_open(handle) for handle in handles)
        address = calls[0][1]
        assert not write_freed.is_set()
        assert native._OVERLAPPED.from_address(address).Internal == native._STATUS_PENDING
        assert pipe._io_users == {'read', 'write'}
        assert native._kernel32.DisconnectNamedPipe(native.wintypes.HANDLE(server))
        assert result_failed.wait(5) and write_freed.wait(5)
        assert all(_handle_open(handle) for handle in handles)
        assert not closed
        reader_return.set()
        _join(reader)
        assert reads.get_nowait() == b''
        _wait_reclaimed(retirement, pipe)
        assert sorted(closed) == sorted(handles)
        assert not pipe._io_users and not any(_handle_open(handle) for handle in handles)
        print(f'{fault}: address={address:#x}, exactly {len(closed)} handles closed after read+write')
    finally:
        writer_returns.set()
        exit_thread.set()
        reader_return.set()
        native._kernel32.DisconnectNamedPipe(native.wintypes.HANDLE(server))
        _join(worker)
        _join(reader)


def test_pipe_retirement_reserves_before_issue_and_reaps_b_while_a_is_pending(
        retirement, native_pipe, monkeypatch):
    from contextlib import ExitStack
    from uuid import uuid4

    first, winapi, first_server = native_pipe
    first.start()
    monkeypatch.setattr(retirement, '_MAX_WRITES', 2)
    monkeypatch.setattr(native, '_CancelIoEx', _reject_cancel)
    issued, calls = _observe_pending(monkeypatch, winapi)
    alloc = retirement._virtual_alloc
    allocations = []

    def count_alloc(*args):
        allocations.append(args[1])
        return alloc(*args)

    monkeypatch.setattr(retirement, '_virtual_alloc', count_alloc)
    bank = retirement._RETIREMENT
    with ExitStack() as stack:
        pipes = []
        for _ in range(2):
            pipe = native.NamedPipeTransport(uuid4().hex, connect_timeout=1)
            server = winapi.CreateNamedPipe(
                pipe.pipe_name, winapi.PIPE_ACCESS_DUPLEX, winapi.PIPE_WAIT, 1, 4096, 4096, 0, 0,
            )
            stack.callback(pipe.close)
            stack.callback(winapi.CloseHandle, server)
            pipe.start()
            pipes.append((pipe, server))
        (second, second_server), (fresh, _) = pipes
        paused, resume = Event(), Event()
        issue = native._WriteFile

        def hold_second(*args):
            result = issue(*args)
            if args[0] == second._handle:
                pending = native.ctypes.get_last_error()
                paused.set()
                assert resume.wait(5)
                native.ctypes.set_last_error(pending)
            return result

        monkeypatch.setattr(native, '_WriteFile', hold_second)
        first_worker, first_returned, first_exit, first_outcomes = _hold_issuing_thread(
            lambda: first.write_schedule(bytes(256 * 1024), monotonic() + 0.3, Event()),
        )
        stack.callback(_join, first_worker)
        stack.callback(first_exit.set)
        assert issued.wait(5) and first_returned.wait(5)
        assert isinstance(first_outcomes[0], HarnessTimeout)
        worker, outcomes = _run_in_worker(lambda: second.write_schedule(bytes(256 * 1024), monotonic() + 10, Event()))
        try:
            assert paused.wait(5)
            with bank.changed:
                assert len(bank.records) == 2
                reaper = bank.worker
                assert reaper.is_alive()
            with pytest.raises(HarnessTimeout, match='capacity') as rejected:
                fresh.write_schedule(b'not sent', monotonic() + 2, Event())
            assert rejected.value.written == 0
            assert len(calls) == len(allocations) == 2
        finally:
            resume.set()
        second.close()
        _join(worker)
        assert isinstance(outcomes.get_nowait(), HarnessTransportClosed)
        assert native._kernel32.DisconnectNamedPipe(native.wintypes.HANDLE(second_server))
        _wait_reclaimed(retirement, second)
        with bank.changed:
            assert len(bank.records) == 1 and bank.worker is reaper
        assert native._OVERLAPPED.from_address(calls[0][1]).Internal == native._STATUS_PENDING
        monkeypatch.setattr(native, '_WriteFile', native._kernel32.WriteFile)
        fresh.write_schedule(b'still usable', monotonic() + 2, Event())
        assert len(allocations) == 3
        assert native._kernel32.DisconnectNamedPipe(native.wintypes.HANDLE(first_server))
        _wait_reclaimed(retirement, first)
        _join(reaper)
        print(f'capacity=2, allocations={allocations}, reaper thread={reaper.native_id}')


def test_late_success_only_reclaims_old_pipe(retirement, native_pipe, monkeypatch):
    from contextlib import closing
    from uuid import uuid4

    pipe, winapi, server = native_pipe
    pipe.start()
    client = _reply_client(transport=pipe, local_budget=0.4)
    request = _consumable(client, remaining=30)
    original_result = native._GetOverlappedResult
    completed = []

    def result(*args):
        ok = original_result(*args)
        if ok:
            completed.append(args[2]._obj.value)
        return ok

    monkeypatch.setattr(native, '_GetOverlappedResult', result)
    monkeypatch.setattr(native, '_CancelIoEx', _reject_cancel)
    from contextlib import ExitStack

    with ExitStack() as stack:
        scoped = stack.enter_context(monkeypatch.context())
        issued, calls = _observe_pending(scoped, winapi)
        worker, returned, exit_thread, outcomes = _hold_issuing_thread(lambda: client.respond_schedule_host(
            request, {'status': 'listed', 'padding': 'x' * (256 * 1024)}))
        stack.callback(_join, worker)
        stack.callback(exit_thread.set)
        assert issued.wait(5) and returned.wait(5)
        failure, = outcomes
        scoped.setattr(native, "_WriteFile", native._kernel32.WriteFile)
        assert failure is client.failure and isinstance(failure, HarnessTimeout)
        with closing(native.NamedPipeTransport(uuid4().hex, connect_timeout=1)) as replacement:
            replacement_server = winapi.CreateNamedPipe(
                replacement.pipe_name, winapi.PIPE_ACCESS_DUPLEX, winapi.PIPE_WAIT, 1, 4096, 4096, 0, 0,
            )
            try:
                replacement.start()

                def read_line():
                    payload = bytearray()
                    while not payload.endswith(b'\n'):
                        chunk, error = winapi.ReadFile(server, 64 * 1024)
                        assert not error and chunk
                        payload.extend(chunk)
                    return bytes(payload)

                drain, reads = _run_in_worker(read_line)
                _join(drain)
                seen = reads.get_nowait()
                assert b'"method":"scheduleHost.respond"' in seen
                _wait_reclaimed(retirement, pipe)
                assert completed == [len(seen)] and len(calls) == 1
                replacement.write_schedule(b'next\n', monotonic() + 2, Event())
                assert winapi.ReadFile(replacement_server, 64) == (b'next\n', 0)
                assert client.failure is failure and not client._pending
                assert not client.respond_schedule_host(request, {'status': 'listed'})
                print(f'late completed={completed[0]} bytes, replacement delivers independently')
            finally:
                winapi.CloseHandle(replacement_server)


def test_process_exit_is_bounded_with_uncompleted_pipe_schedule_retirements(native_pipe, tmp_path):
    import subprocess
    import sys

    from tests.test_harness_client_support import REPO_ROOT, child_env

    pipe, _, server = native_pipe
    script = '''
import sys
from threading import Event
from time import monotonic
from pet.harness_client import transport as native
from pet.harness_client.errors import HarnessTimeout

pipe = native.NamedPipeTransport(sys.argv[1]).start()
original = native._WriteFile
def issue(*args):
    ok = original(*args)
    error = native.ctypes.get_last_error()
    assert not ok and error == native._ERROR_IO_PENDING
    native.ctypes.set_last_error(error)
    return ok

def reject(*args):
    native.ctypes.set_last_error(5)
    return False

native._WriteFile = issue
native._CancelIoEx = reject
try:
    pipe.write_schedule(bytes(256 * 1024), monotonic() + 0.4, Event())
except HarnessTimeout as error:
    assert not hasattr(error, 'written')
else:
    raise AssertionError('missing schedule deadline')

from pet.harness_client.pipe_schedule_retirement import _RETIREMENT
with _RETIREMENT.changed:
    record, = _RETIREMENT.records
    assert record.overlap.Internal == native._STATUS_PENDING
    assert _RETIREMENT.worker.is_alive()
print('normal exit with a genuinely pending overlapped write', flush=True)
assert sys.stdin.readline() == 'exit\\n'
assert record.overlap.Internal == native._STATUS_PENDING
'''
    with subprocess.Popen(
        [sys.executable, '-c', script, pipe.profile_id], cwd=REPO_ROOT, env=child_env(tmp_path),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child:
        worker, outcomes = _run_in_worker(child.stdout.readline)
        try:
            marker = outcomes.get(timeout=10)
            assert marker.strip() == 'normal exit with a genuinely pending overlapped write'
            started = monotonic()
            child.stdin.write('exit\n')
            child.stdin.flush()
            assert child.wait(timeout=5) == 0, child.stderr.read()
            assert _handle_open(server)
            print(f'normal process exit in {monotonic() - started:.3f}s, peer held open')
        finally:
            if child.poll() is None:
                child.kill()
            _join(worker)


@pytest.mark.parametrize('fault', ['start', 'allocation', 'bytes', 'sealed'])
def test_schedule_admission_failure_does_not_issue_or_break_healthy_pipe(
        retirement, native_pipe, monkeypatch, fault):
    pipe, winapi, server = native_pipe
    pipe.start()
    bank = retirement._RETIREMENT
    with bank.changed:
        assert bank.changed.wait_for(lambda: not bank.records and bank.worker is None, timeout=5)

    def unexpected_issue(*_):
        pytest.fail('WriteFile called after schedule admission failed')

    def start_failure(_):
        raise RuntimeError('injected start failure')

    def alloc_failure(*_):
        native.ctypes.set_last_error(8)
        return None

    with monkeypatch.context() as scoped:
        scoped.setattr(native, '_WriteFile', unexpected_issue)
        if fault == 'start':
            scoped.setattr(retirement.threading.Thread, 'start', start_failure)
        elif fault == 'allocation':
            scoped.setattr(retirement, '_virtual_alloc', alloc_failure)
        elif fault == 'bytes':
            scoped.setattr(retirement, '_MAX_BYTES', 1)
        else:
            scoped.setattr(retirement, '_RETIREMENT', bank := retirement._Retirement())
            bank.seal()
            bank.seal()
        with pytest.raises(HarnessTimeout) as rejected:
            pipe.write_schedule(b'not sent', monotonic() + 2, Event())
        assert rejected.value.written == 0
        assert not bank.records and not pipe._io_users
    pipe.write_schedule(b'yes\n', monotonic() + 2, Event())
    assert winapi.ReadFile(server, 64) == (b'yes\n', 0)



def _pipe_in_child(tmp_path, exercise, *args):
    import os
    import site
    import subprocess
    import sys
    from pathlib import Path

    from tests.test_harness_client_support import REPO_ROOT, child_env

    pytest.importorskip('_winapi')
    env = child_env(tmp_path)
    env['TMPDIR'] = env['TEMP']
    if 'PET_HARNESS_BIN' in os.environ:
        env['PET_HARNESS_BIN'] = os.environ['PET_HARNESS_BIN']
    for key in ('APPDATA', 'LOCALAPPDATA', 'TEMP', 'USERPROFILE'):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    env.update(QT_QPA_PLATFORM='offscreen', PYTHON_KEYRING_BACKEND='keyring.backends.null.Keyring',
               PET_RENDER_TOPOLOGY='legacy', PYTHONPATH=site.getusersitepackages())
    try:
        result = subprocess.run(
            [sys.executable, '-X', 'faulthandler', '-c',
             'import sys; from tests import test_harness_schedule_pipe_retirement as cases; '
             'getattr(cases, sys.argv[1])(*sys.argv[2:])', exercise, *map(str, args)],
            cwd=REPO_ROOT, env=env, capture_output=True, timeout=40, text=True, errors='replace',
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(f'{exercise}{args}: child did not exit naturally\n{error.stdout!r}\n{error.stderr!r}')
    assert result.returncode == 0, (
        f'{exercise}{args}: child exit {result.returncode}\n{result.stdout}\n{result.stderr}'
    )
    assert f'PASS {exercise}' in result.stdout, result.stdout + result.stderr


def _new_native_pipe():
    import _winapi
    from uuid import uuid4

    pipe = native.NamedPipeTransport(uuid4().hex, connect_timeout=1)
    server = _winapi.CreateNamedPipe(
        pipe.pipe_name, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, 1, 4096, 4096, 0, 0,
    )
    return pipe.start(), _winapi, server


def _disconnect(server):
    assert native._kernel32.DisconnectNamedPipe(native.wintypes.HANDLE(server))


@pytest.mark.parametrize('which', [1, 2, 3])
@pytest.mark.parametrize('fault', ['before', 'after', 'false'])
def test_retired_close_fault_does_not_skip_other_handles(tmp_path, which, fault):
    _pipe_in_child(tmp_path, '_exercise_release_fault', 'handle', which, fault)


@pytest.mark.parametrize('fault', ['before', 'after', 'false'])
def test_retired_page_release_fault_does_not_revisit_completed_io(tmp_path, fault):
    _pipe_in_child(tmp_path, '_exercise_release_fault', 'page', 0, fault)


def _exercise_release_fault(resource, which, fault):
    """A wrapper-level fault must be decided by call receipts + object identity, not by
    re-asking whether some recyclable HANDLE *number* still looks open.

    Before the product touches anything each shared handle is duplicated into a witness
    the test owns. `CompareObjectHandles(original_value, witness)` answers "does that
    number still name the original object?" at the moment of the attempted close, so a
    recycled value can never be mistaken for the old object (or vice versa). The ledger
    records, per item: wrapper entry, whether the real API was entered, its BOOL/error,
    and the release state the product published.
    """
    from pet.harness_client import pipe_schedule_retirement as retirement

    ctypes, wintypes = native.ctypes, native.wintypes

    def bind_compare_object_handles():
        """kernel32 does not forward this export on every Windows build; bind the real
        export with explicit argtypes, falling back to kernelbase (its home module)."""
        for library in ("kernel32", "kernelbase"):
            try:
                exported = ctypes.WinDLL(library, use_last_error=True)
            except OSError:
                continue
            try:
                proc = getattr(exported, "CompareObjectHandles")
            except AttributeError:
                continue
            proc.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            proc.restype = wintypes.BOOL
            return proc, library
        raise AssertionError(
            "CompareObjectHandles is exported by neither kernel32 nor kernelbase"
        )

    same_object, provider = bind_compare_object_handles()
    duplicate = native._kernel32.DuplicateHandle
    duplicate.argtypes = (wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                          ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    duplicate.restype = wintypes.BOOL
    current_process = native._kernel32.GetCurrentProcess
    current_process.argtypes = ()
    current_process.restype = wintypes.HANDLE
    close_real = native._CloseHandle

    def prove_identity_export(process):
        first_event = native._CreateEventW(None, True, False, None)
        second_event = native._CreateEventW(None, True, False, None)
        duplicated_event = wintypes.HANDLE()
        assert first_event and second_event and duplicate(
            process, wintypes.HANDLE(first_event), process, ctypes.byref(duplicated_event),
            0, False, 0x00000002,
        ), ctypes.get_last_error()
        try:
            assert bool(same_object(wintypes.HANDLE(first_event), duplicated_event)), (
                'the identity witness cannot see a duplicate of the same event')
            assert not bool(same_object(wintypes.HANDLE(first_event), wintypes.HANDLE(second_event))), (
                'the identity witness confused two different events')
        finally:
            for value in (duplicated_event.value, first_event, second_event):
                close_real(value)
        print(f'IDENTITY EXPORT provider={provider} same=True different=False', flush=True)

    process = current_process()
    prove_identity_export(process)

    pipe, winapi, server = _new_native_pipe()
    handles = (pipe._handle, pipe._read_event, pipe._write_event)
    fields = ("_handle", "_read_event", "_write_event")
    by_value = dict(zip(handles, fields, strict=True))
    target = handles[int(which) - 1] if resource == 'handle' else None
    target_index = int(which) - 1 if resource == 'handle' else None

    def witness(value):
        duplicated = wintypes.HANDLE()
        assert duplicate(process, wintypes.HANDLE(value), process, ctypes.byref(duplicated), 0,
                         False, 0x00000002), ctypes.get_last_error()
        return duplicated.value

    witnesses = {field: witness(value) for field, value in zip(fields, handles, strict=True)}
    extra_handles = []

    def names_the_witness(value, field):
        return bool(same_object(wintypes.HANDLE(value), wintypes.HANDLE(witnesses[field])))

    def recycle_value(value):
        """Keep every non-matching allocation open so the allocator walks up to `value`."""
        for _ in range(4096):
            handle = native._CreateEventW(None, True, False, None)
            assert handle, 'CreateEventW failed while manufacturing handle reuse'
            if handle == value:
                return handle
            extra_handles.append(handle)
        return None

    free_real = retirement._virtual_free
    result_real = native._GetOverlappedResult
    cancellation_seen, completed, other_handles_closed = Event(), Event(), Event()
    closed, attempts, page_calls, stale = [], [], [], []
    fault_seen, page_released = Event(), Event()
    ledger = []

    def cancel(*args):
        cancellation_seen.set()
        return _reject_cancel(*args)

    def result(handle, overlap, count, block):
        ok = result_real(handle, overlap, count, block)
        error = 0 if ok else native.ctypes.get_last_error()
        if handle == handles[0] and overlap._obj.hEvent == handles[2]:
            if page_released.is_set():
                stale.append('GetOverlappedResult after VirtualFree')
            assert not ok and error in (native._ERROR_BROKEN_PIPE, native._ERROR_PIPE_NOT_CONNECTED)
            assert overlap._obj.Internal != native._STATUS_PENDING
            completed.set()
        native.ctypes.set_last_error(error)
        return ok

    def close(handle):
        if handle not in by_value:
            return close_real(handle)
        field = by_value[handle]
        assert completed.is_set(), 'shared handle released before real write completion'
        attempts.append(handle)
        entry = {'field': field, 'entered': False, 'ok': None, 'error': None,
                 'same_object': names_the_witness(handle, field)}
        ledger.append(entry)
        if handle == target:
            assert attempts.count(handle) == 1, 'retried an uncertain raw handle value'
            fault_seen.set()
        if not entry['same_object']:
            # The product would be closing a number that now names some other object.
            # Never simulate that close here; the failed ledger entry is the verdict.
            raise AssertionError(
                f'{resource}/{which}/{fault}: {field} no longer names the witnessed object'
            )
        if handle == target and fault == 'before':
            raise OSError('injected exception before native release')
        if handle == target and fault == 'false':
            native.ctypes.set_last_error(5)
            entry.update(ok=False, error=5)
            return False
        entered = close_real(handle)
        entry.update(entered=True, ok=bool(entered), error=0 if entered else native.ctypes.get_last_error())
        assert entered
        closed.append(handle)
        if handle != target and set(closed) - {target} == set(handles) - {target}:
            other_handles_closed.set()
        if handle == target and fault == 'after':
            raise OSError('injected exception after verified native release')
        return True

    def free(address, *args):
        assert completed.is_set(), 'original page released before real write completion'
        page_calls.append(address)
        if len(page_calls) > 1:
            stale.append('second VirtualFree')
            raise AssertionError(stale)

        def release():
            ok = free_real(address, *args)
            if ok:
                page_released.set()
            return ok

        if resource == 'page':
            fault_seen.set()
        if resource == 'page' and fault == 'before':
            raise OSError('injected exception before native release')
        if resource == 'page' and fault == 'false':
            native.ctypes.set_last_error(5)
            return False
        ok = release()
        if resource == 'page' and fault == 'after':
            raise OSError('injected exception after verified native release')
        return ok

    with pytest.MonkeyPatch.context() as patch:
        issued, _ = _observe_pending(patch, winapi)
        patch.setattr(native, '_CancelIoEx', cancel)
        patch.setattr(native, '_GetOverlappedResult', result)
        patch.setattr(native, '_CloseHandle', close)
        patch.setattr(retirement, '_virtual_free', free)
        worker, returned, exit_thread, outcomes = _hold_issuing_thread(
            lambda: pipe.write_schedule(bytes(256 * 1024), monotonic() + 1, Event()),
        )
        disconnected = False
        try:
            assert issued.wait(5) and returned.wait(5)
            assert isinstance(outcomes[0], HarnessTimeout)
            assert cancellation_seen.wait(5)
            _disconnect(server)
            disconnected = True
            assert completed.wait(5) and fault_seen.wait(5)
            assert other_handles_closed.wait(5), (f'{resource}/{which}/{fault}: skipped other handles', attempts)
            pipe.close()
            assert not stale
            if resource == 'handle' and fault == 'false':
                sibling = next(handle for handle in closed if handle != target)
                reused_sibling = recycle_value(sibling)
                assert reused_sibling == sibling, 'could not reuse a closed sibling value'
                extra_handles.append(reused_sibling)
                assert not names_the_witness(reused_sibling, by_value[sibling])
                assert native._kernel32.SetEvent(wintypes.HANDLE(reused_sibling))
                assert native._kernel32.WaitForSingleObject(
                    wintypes.HANDLE(reused_sibling), 0) == native._WAIT_OBJECT_0
            with retirement._RETIREMENT.changed:
                record = next((item for item in retirement._RETIREMENT.records if item.pipe is pipe), None)
            assert record is not None, 'the lost receipt freed the item (no charge was kept)'
            entries = {entry['field']: entry for entry in ledger}
            assert set(entries) == set(fields), ledger
            assert len(ledger) == 3 and all(entry['same_object'] for entry in ledger), ledger
            for index, (handle, field) in enumerate(zip(handles, fields, strict=True)):
                if handle == target:
                    continue
                entry = entries[field]
                assert attempts.count(handle) == 1
                assert entry['entered'] is True and entry['ok'] is True and entry['error'] == 0
                assert record.handles[index].release is retirement._Release.RELEASED
                assert not names_the_witness(handle, field), f'{field} still names the closed object'
            assert len(page_calls) == 1
            if target is not None:
                entry = entries[by_value[target]]
                assert attempts.count(target) == 1
                resource_state = record.handles[target_index].release
                assert resource_state is not retirement._Release.RELEASED
                assert record.handles[target_index].value is None
                if fault == 'before':
                    assert entry['entered'] is False and entry['ok'] is None
                    assert resource_state is retirement._Release.UNKNOWN
                    assert names_the_witness(target, by_value[target]), (
                        'before: a real close reached the original object')
                    assert record.slot_charged is True
                elif fault == 'false':
                    assert entry['entered'] is False and entry['ok'] is False and entry['error'] == 5
                    assert resource_state is retirement._Release.FAILED
                    assert names_the_witness(target, by_value[target]), (
                        'false: a real close reached the original object')
                    assert record.slot_charged is True
                else:
                    assert entry['entered'] is True and entry['ok'] is True and entry['error'] == 0
                    assert resource_state is retirement._Release.UNKNOWN
                    assert record.slot_charged is True
                    assert not names_the_witness(target, by_value[target]), (
                        'after: the first real close did not release the original handle')
                    recycled = recycle_value(target)
                    assert recycled is not None, 'could not manufacture handle-value reuse'
                    extra_handles.append(recycled)
                    assert native._kernel32.SetEvent(wintypes.HANDLE(recycled))
                    assert native._kernel32.WaitForSingleObject(
                        wintypes.HANDLE(recycled), 0) == native._WAIT_OBJECT_0
                    assert not names_the_witness(recycled, by_value[target])
                    assert attempts.count(target) == 1, 'the product re-closed a recycled value'
        finally:
            if not disconnected:
                _disconnect(server)
            exit_thread.set()
            _join(worker)
            for value in (*witnesses.values(), *extra_handles):
                close_real(value)
            winapi.CloseHandle(server)
    print('PASS _exercise_release_fault', flush=True)


def test_native_started_then_interrupted_has_one_retirement_owner(tmp_path):
    _pipe_in_child(tmp_path, '_exercise_interrupted_start')


def _exercise_interrupted_start():
    from threading import Thread

    from pet.harness_client import pipe_schedule_retirement as retirement

    first, winapi, first_server = _new_native_pipe()
    second, _, server = _new_native_pipe()
    real_start, real_run = Thread.start, Thread.run
    real_free = retirement._virtual_free
    w1_parked, let_w1_enter, let_free_finish = Event(), Event(), Event()
    freeing, repeated, second_closed = Event(), Event(), Event()
    first_worker, attempts = [], []
    close_real = native._CloseHandle
    last_handle = second._write_event

    def start(thread):
        if thread.name != 'harness-pipe-retirement' or first_worker:
            return real_start(thread)
        first_worker.append(thread)
        real_start(thread)
        assert w1_parked.wait(5)
        raise RuntimeError('injected after native Thread.start succeeded')

    def run(thread):
        if first_worker and thread is first_worker[0]:
            w1_parked.set()
            assert let_w1_enter.wait(12)
        return real_run(thread)

    def free(address, *args):
        attempts.append(address)
        if len(attempts) != 1:
            repeated.set()
            # Never execute two frees in the test. The attempted double claim is the failure.
            raise AssertionError('duplicate ownership of completed native storage')
        freeing.set()
        assert let_free_finish.wait(8)
        return real_free(address, *args)

    def close(handle):
        ok = close_real(handle)
        if handle == last_handle:
            assert ok
            second_closed.set()
        return ok

    with pytest.MonkeyPatch.context() as patch:
        issued, calls = _observe_pending(patch, winapi)
        patch.setattr(Thread, 'start', start)
        patch.setattr(Thread, 'run', run)
        patch.setattr(native, '_CancelIoEx', _reject_cancel)
        patch.setattr(native, '_CloseHandle', close)
        patch.setattr(retirement, '_virtual_free', free)
        worker, exit_thread = None, Event()
        disconnected = False
        try:
            with pytest.raises((HarnessTimeout, RuntimeError)):
                first.write_schedule(b'not issued', monotonic() + 2, Event())
            assert not calls
            worker, returned, exit_thread, outcomes = _hold_issuing_thread(
                lambda: second.write_schedule(bytes(256 * 1024), monotonic() + 1, Event()),
            )
            assert issued.wait(5) and returned.wait(5)
            assert isinstance(outcomes[0], HarnessTimeout)
            _disconnect(server)
            disconnected = True
            # Let any replacement reach the release boundary before the first worker
            # enters the target. A design that recovers W1 may instead wait for W1.
            freeing.wait(1)
            let_w1_enter.set()
            assert freeing.wait(5)
            twice = repeated.wait(2)
            let_free_finish.set()
            assert second_closed.wait(5), 'no retirement owner closed the old pipe'
            assert not twice and attempts == [calls[0][1]], attempts
        finally:
            let_w1_enter.set()
            let_free_finish.set()
            if not disconnected:
                _disconnect(server)
            exit_thread.set()
            if worker is not None:
                _join(worker)
            first.close()
            winapi.CloseHandle(first_server)
            winapi.CloseHandle(server)
    print('PASS _exercise_interrupted_start', flush=True)


@pytest.mark.parametrize('point', ['before-add', 'after-add', 'before-pointer'])
@pytest.mark.parametrize('close_first', [True, False], ids=['close-first', 'unwind-first'])
def test_interrupted_write_lease_publication_keeps_close_responsible(tmp_path, point, close_first):
    _pipe_in_child(tmp_path, '_exercise_half_publication', point, int(close_first))


def _exercise_half_publication(point, close_first):
    from threading import current_thread

    from pet.harness_client import pipe_schedule_retirement as retirement

    pipe, winapi, server = _new_native_pipe()
    fresh, _, fresh_server = _new_native_pipe()
    handles = {pipe._handle, pipe._read_event, pipe._write_event}
    faulted, outside_lock, resume, closed_all = Event(), Event(), Event(), Event()
    issues, closed, initiators = [], [], []
    close_first = bool(int(close_first))
    true_issue, true_close = native._WriteFile, native._CloseHandle
    old_lock = pipe._io_lock

    class InterruptedPipe(native.NamedPipeTransport):
        def __setattr__(self, name, value):
            if point == 'before-pointer' and name == '_schedule_write' and value is not None:
                faulted.set()
                raise RuntimeError('injected before publishing the schedule pointer')
            super().__setattr__(name, value)

    class InterruptedLease(set):
        def add(self, direction):
            if point != 'before-pointer' and direction == 'write' and not faulted.is_set():
                if point == 'after-add':
                    super().add(direction)
                faulted.set()
                raise RuntimeError('injected during write lease publication')
            super().add(direction)

    class ExitGate:
        def __enter__(self):
            old_lock.acquire()

        def __exit__(self, *_):
            old_lock.release()
            if (close_first and faulted.is_set() and not outside_lock.is_set()
                    and current_thread() in initiators):
                outside_lock.set()
                assert resume.wait(8)

        def acquire(self, *args, **kwargs):
            return old_lock.acquire(*args, **kwargs)

        def release(self):
            old_lock.release()

    def issue(*args):
        issues.append(args[0])
        return true_issue(*args)

    def close(handle):
        ok = true_close(handle)
        if handle in handles:
            assert ok and handle not in closed
            closed.append(handle)
            if set(closed) == handles:
                closed_all.set()
        return ok

    def write():
        initiators.append(current_thread())
        pipe.write_schedule(b'not issued', monotonic() + 2, Event())

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pipe, '__class__', InterruptedPipe)
        patch.setattr(pipe, '_io_users', InterruptedLease())
        patch.setattr(pipe, '_io_lock', ExitGate())
        patch.setattr(retirement, '_MAX_WRITES', 1)
        patch.setattr(native, '_WriteFile', issue)
        patch.setattr(native, '_CloseHandle', close)
        worker, outcomes = _run_in_worker(write)
        try:
            assert faulted.wait(5)
            if close_first:
                assert outside_lock.wait(5)
                pipe.close()
                resume.set()
            _join(worker)
            assert isinstance(outcomes.get_nowait(), (RuntimeError, HarnessTransportClosed, HarnessTimeout))
            assert not issues
            if not close_first:
                pipe.close()
            assert closed_all.wait(5), 'unsubmitted lease stranded the original handles'
            assert all(not _handle_open(handle) for handle in handles)
            # Admission is the externally relevant check; do not require a particular ledger state.
            with retirement._RETIREMENT.changed:
                assert retirement._RETIREMENT.changed.wait_for(
                    lambda: not retirement._RETIREMENT.records, timeout=5,
                ), 'unsubmitted lease stranded retirement capacity'
            fresh.write_schedule(b'ok\n', monotonic() + 2, Event())
            assert winapi.ReadFile(fresh_server, 16) == (b'ok\n', 0)
        finally:
            resume.set()
            _join(worker)
            fresh.close()
            winapi.CloseHandle(server)
            winapi.CloseHandle(fresh_server)
    print('PASS _exercise_half_publication', flush=True)


@pytest.mark.parametrize('notification', ['observer', 'subscriber'])
def test_pending_schedule_reply_does_not_wait_for_disconnect_notification(native_pipe, monkeypatch, notification):
    pipe, winapi, server = native_pipe
    pipe.start()
    client = _reply_client(transport=pipe, local_budget=0.5)
    request = _consumable(client, remaining=30)
    notifying, release, notified, queued = Event(), Event(), Event(), Event()
    from threading import current_thread

    real_lock = client._write_lock
    reply_thread = []

    class ObserveWriteLock:
        def acquire(self, *args, **kwargs):
            if current_thread() not in reply_thread:
                queued.set()
            return real_lock.acquire(*args, **kwargs)

        def release(self):
            real_lock.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *_):
            self.release()

    def block_notification(_):
        notifying.set()
        try:
            assert release.wait(10)
        finally:
            notified.set()

    if notification == 'observer':
        client.observe_schedule_disconnect(block_notification)
    else:
        client.subscribe(block_notification)
    monkeypatch.setattr(client, '_write_lock', ObserveWriteLock())
    monkeypatch.setattr(native, '_CancelIoEx', _reject_cancel)
    issued, _ = _observe_pending(monkeypatch, winapi)
    pending_issue = native._WriteFile
    attempts = []

    def issue(*args):
        attempts.append(args[0])
        return pending_issue(*args)

    monkeypatch.setattr(native, '_WriteFile', issue)

    def respond():
        reply_thread.append(current_thread())
        client.respond_schedule_host(request, {'status': 'listed', 'padding': 'x' * (256 * 1024)})

    started = monotonic()
    worker, returned, exit_thread, outcomes = _hold_issuing_thread(respond)
    ping = None
    try:
        assert issued.wait(2)
        ping, ping_outcome = _run_in_worker(client.ping)
        assert queued.wait(2), 'ping must be queued before disconnect is published'
        assert notifying.wait(3)
        assert returned.wait(max(0, started + 3 - monotonic())), 'reply waited for disconnect notification'
        assert real_lock.acquire(timeout=0.5), 'notification kept the writer locked'
        real_lock.release()
        ping.join(1)
        assert not ping.is_alive(), 'queued ping waited for disconnect notification'
        outcome, = outcomes
        assert isinstance(outcome, HarnessTimeout) and not hasattr(outcome, 'written')
        assert isinstance(ping_outcome.get_nowait(), (HarnessTimeout, HarnessTransportClosed))
        assert client.failure is not None and client._schedule_stop.is_set()
        assert not release.is_set() and not notified.is_set()
        assert len(attempts) == 1, 'a second frame tried to enter WriteFile'
    finally:
        release.set()
        _disconnect(server)
        exit_thread.set()
        _join(worker)
        if notifying.is_set():
            assert notified.wait(5)
        if ping is not None:
            _join(ping)


@pytest.mark.parametrize('when', ['before', 'after-pending'])
def test_writefile_exception_preserves_the_correct_submission_boundary(tmp_path, when):
    _pipe_in_child(tmp_path, '_exercise_issue_fault', when, tmp_path)


def _exercise_issue_fault(when, root):
    from pathlib import Path

    from pet.harness_client import pipe_schedule_retirement as retirement
    from pet.harness_client.errors import HarnessClientError
    from pet.harness_client.supervisor import HarnessSupervisor

    pipe, winapi, server = _new_native_pipe()
    next_pipe, _, next_server = _new_native_pipe()
    client = _reply_client(transport=pipe, local_budget=2)
    request = _consumable(client, remaining=30)
    supervisor = HarnessSupervisor(Path(root) / 'schedule-fault-supervisor')
    supervisor._register(pipe.profile_id, client, announce=False)
    true_issue, true_free = native._WriteFile, retirement._virtual_free
    handles = (pipe._handle, pipe._read_event, pipe._write_event)
    true_close = native._CloseHandle
    written, freed, closed = [], Event(), Event()
    fault = RuntimeError(f'injected WriteFile fault {when}')

    def issue(handle, buffer, size, count, overlap):
        if handle != handles[0]:
            return true_issue(handle, buffer, size, count, overlap)
        if when == 'after-pending':
            assert not true_issue(handle, buffer, size, count, overlap)
            assert native.ctypes.get_last_error() == winapi.ERROR_IO_PENDING
            written.append(overlap._obj)
        raise fault

    def free(*args):
        if written:
            assert written[0].Internal != native._STATUS_PENDING
            assert native._WaitForSingleObject(handles[2], 0) == native._WAIT_OBJECT_0
        ok = true_free(*args)
        assert ok
        if written:
            freed.set()
        return ok

    def close(handle):
        ok = true_close(handle)
        if handle == handles[2]:
            assert ok
            closed.set()
        return ok

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(native, '_WriteFile', issue)
        patch.setattr(native, '_CancelIoEx', _reject_cancel)
        patch.setattr(native, '_CloseHandle', close)
        patch.setattr(retirement, '_virtual_free', free)
        patch.setattr(retirement, '_MAX_WRITES', 1)
        worker, returned, exit_thread, outcomes = _hold_issuing_thread(lambda: client.respond_schedule_host(
            request, {'status': 'listed', 'padding': 'x' * (256 * 1024)},
        ))
        disconnected = False
        try:
            assert returned.wait(5)
            error, = outcomes
            if when == 'before':
                assert not written and isinstance(error, Exception)
                next_pipe.write_schedule(b'capacity returned\n', monotonic() + 2, Event())
                assert winapi.ReadFile(next_server, 64) == (b'capacity returned\n', 0)
            else:
                assert written and written[0].Internal == native._STATUS_PENDING
                assert not freed.is_set() and all(_handle_open(handle) for handle in handles)
                failure, stopped = client.failure, client._schedule_stop.is_set()
                reused = supervisor._shared_lease(pipe.profile_id)
                if reused is not None:
                    reused.close()
                assert not client.respond_schedule_host(request, {'status': 'listed'})
                _disconnect(server)
                disconnected = True
                assert freed.wait(5) and closed.wait(5)
                assert isinstance(error, HarnessClientError), repr(error)
                assert failure is not None and stopped
                assert reused is None, 'supervisor reused a pipe sealed by an uncertain write'
        finally:
            if not disconnected:
                _disconnect(server)
            exit_thread.set()
            _join(worker)
            next_pipe.close()
            winapi.CloseHandle(server)
            winapi.CloseHandle(next_server)
    print('PASS _exercise_issue_fault', flush=True)


def test_qt_quit_does_not_wait_for_pending_schedule_disconnect_observer(tmp_path):
    _pipe_in_child(tmp_path, '_exercise_qt_quit', tmp_path)


def _exercise_qt_quit(root):
    from pathlib import Path

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from pet import feature_activation
    from pet.app import AppShell
    from pet.assistant.harness_schedule_host import _Bridge
    from pet.config import Config

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    config = Config(Path(root))
    config.set('feature_activation', {'version': 2, 'enabled': []})
    feature_activation.decide_and_freeze(config)
    shell = AppShell(app, config, enable_chat=False)
    shell._install_global_hotkeys = lambda: None
    shell._stop_self_launched_harness = lambda: None
    shell.start()
    bridge = shell._schedule_host_bridge = _Bridge(shell)
    pipe, winapi, server = _new_native_pipe()
    client = _reply_client(transport=pipe, local_budget=30)
    request = _consumable(client, remaining=30)
    observer_called, hold = Event(), Event()
    allow_reply_exit = Event()

    def observer(_):
        print('QT DISCONNECT OBSERVER ENTERED', flush=True)
        observer_called.set()
        hold.wait()  # Never opened; the Qt quit path must not execute this observer inline.

    def reply(_seat):
        try:
            client.respond_schedule_host(request, {'status': 'listed', 'padding': 'x' * (256 * 1024)})
        except (HarnessTimeout, HarnessTransportClosed):
            pass
        finally:
            allow_reply_exit.wait()  # Keep the issuing OS thread alive through quit.

    client.observe_schedule_disconnect(observer)
    with pytest.MonkeyPatch.context() as patch:
        issued, _ = _observe_pending(patch, winapi)
        patch.setattr(native, '_CancelIoEx', _reject_cancel)
        assert bridge._start('assistant-schedule-reply', reply, client=client)
        assert issued.wait(5), 'schedule write never reached the kernel'
        print('QT QUIT WITH REAL PENDING WRITE', flush=True)
        QTimer.singleShot(0, app.quit)
        assert app.exec() == 0
        assert shell._exit_started and client._schedule_stop.is_set()
        assert observer_called.wait(5), 'disconnect notification was lost rather than decoupled'
        assert _handle_open(server)
        # Do not disconnect/close the peer, release the observer, or force process exit.
        print('PASS _exercise_qt_quit', flush=True)


def test_submitted_write_fault_schedules_one_read_only_receipt_reconciliation(tmp_path):
    _pipe_in_child(tmp_path, '_exercise_receipt_reconciliation', tmp_path)


def _exercise_receipt_reconciliation(root):
    from concurrent.futures import Future
    from dataclasses import replace
    from types import SimpleNamespace

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from pet.assistant.harness_schedule_host import _Bridge
    from pet.scheduler.host_operations import HostContext, Receipt

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    # Exercise the real bridge's queued handoff and generation gate; observe verify at
    # its boundary instead of creating a durable user task to manufacture the receipt.
    bridge = _Bridge(SimpleNamespace(config=SimpleNamespace()))
    pipe, winapi, server = _new_native_pipe()
    next_pipe, _, next_server = _new_native_pipe()
    client = _reply_client(transport=pipe, local_budget=2)
    replacement = _reply_client(transport=next_pipe, local_budget=2)
    request = _consumable(client, remaining=30)
    request = replace(request, verb='create')
    client._schedule_host._active[request.request_id] = request
    identity = request.identity
    facts = SimpleNamespace(profile_id=identity.profile_id, backend_id=identity.backend_id,
                            store_root=root, workspace_id=request.workspace_id)
    client.hello.instance_facts = replacement.hello.instance_facts = facts
    context = HostContext('fish', identity.profile_id, identity.backend_id, bridge._product_id, root,
                          request.workspace_id, identity.session_id, identity.branch_id, request.turn_id,
                          request.operation_id, request.deadline, still_current=lambda: True,
                          admission_ticket=request.admission_ticket, receipt_token='a' * 64)
    args = {'action': 'notify', 'text': 'not replayed', 'when': 300}
    verified = []
    completed = Future()
    allow_reply_thread_exit = Event()
    real_start = bridge._start

    def keep_reply_thread_alive(name, work, **kwargs):
        def run(seat):
            try:
                work(seat)
            finally:
                assert allow_reply_thread_exit.wait(12)

        return real_start(name, run, **kwargs)

    def verify(*values):
        verified.append(values)
        QTimer.singleShot(0, app.quit)
        return completed

    def interrupt():
        raise RuntimeError('injected after true WriteFile pending')

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bridge._ops, 'verify', verify)
        patch.setattr(bridge, '_start', keep_reply_thread_alive)
        patch.setattr(native, '_CancelIoEx', _reject_cancel)
        issued, calls = _observe_pending(patch, winapi, interrupt)
        bridge._ready(client)
        bridge._ready(replacement)
        lease = bridge._capacity.grant()
        assert lease is not None
        try:
            bridge._respond((client, request, context, args, lease), Receipt('created', code='x' * (256 * 1024)))
            assert issued.wait(5)
            watchdog = QTimer()
            watchdog.setSingleShot(True)
            watchdog.timeout.connect(lambda: app.exit(97))
            watchdog.start(5_000)
            assert app.exec() == 0, 'submitted create did not reach read-only receipt verification'
            watchdog.stop()
            assert len(verified) == len(calls) == 1
            checked, verb, checked_args = verified[0]
            assert verb == 'create' and checked_args == args
            assert checked.still_current is checked.admission_ticket is None and not checked.receipt_token
            assert checked.operation_id == context.operation_id and checked.turn_id == context.turn_id
        finally:
            _disconnect(server)
            allow_reply_thread_exit.set()
            bridge.shutdown()
            next_pipe.close()
            winapi.CloseHandle(server)
            winapi.CloseHandle(next_server)
    print('PASS _exercise_receipt_reconciliation', flush=True)


@pytest.mark.parametrize('fault', ['record', 'owner'])
def test_an_interrupted_reaper_relays_without_a_third_write(tmp_path, fault):
    _pipe_in_child(tmp_path, '_exercise_reaper_interrupt', fault)


def _exercise_reaper_interrupt(fault):
    """A loses its close receipt while both slots are charged. Interrupt either
    the record's release or the owner between batches. B then completes natively
    and must be settled without another admission."""
    from threading import Thread, current_thread
    from uuid import uuid4

    from pet.harness_client import pipe_schedule_retirement as retirement

    first, winapi, first_server = _new_native_pipe()
    second, _, second_server = _new_native_pipe()
    third = native.NamedPipeTransport(uuid4().hex, connect_timeout=1)
    third_server = winapi.CreateNamedPipe(
        third.pipe_name, winapi.PIPE_ACCESS_DUPLEX, winapi.PIPE_WAIT, 1, 4096, 4096, 0, 0,
    )
    third.start()
    payload = bytes(256 * 1024)
    handles_a = (first._handle, first._read_event, first._write_event)
    handles_b = (second._handle, second._read_event, second._write_event)
    interrupted = [handles_a[0]]
    close_receipt_lost, interrupt_raised = Event(), Event()
    allow_a_reap, allow_b_reap = Event(), Event()
    closes, freed, starts, stale = [], [], [], []
    bank = retirement._RETIREMENT
    condition_wait = bank.changed.wait
    page_a_freed = Event()
    close_real, free_real, start_real = native._CloseHandle, retirement._virtual_free, Thread.start
    wait_real, result_real = native._WaitForSingleObject, native._GetOverlappedResult

    def close(handle):
        if handle in handles_a or handle in handles_b:
            closes.append(handle)
        if handle == interrupted[0] and not close_receipt_lost.is_set():
            ok = close_real(handle)
            assert ok
            close_receipt_lost.set()
            if fault == 'record':
                interrupt_raised.set()
                raise KeyboardInterrupt('injected at the named-pipe close boundary')
            raise OSError('injected lost close receipt')
        ok = close_real(handle)
        if handle in handles_a or handle in handles_b:
            assert ok, (handle, native.ctypes.get_last_error())
        return ok

    def wait_between_batches(timeout=None):
        if (fault == 'owner' and close_receipt_lost.is_set()
                and not interrupt_raised.is_set() and current_thread() is starts[0]):
            interrupt_raised.set()
            raise KeyboardInterrupt('injected between reaper batches')
        return condition_wait(timeout)

    def free(address, *args):
        freed.append(address)
        ok = free_real(address, *args)
        if ok and calls and address == calls[0][1]:
            page_a_freed.set()
        return ok

    def wait(handle, milliseconds):
        # Hold each record's zero-time probe until the test has decided its order:
        # A is allowed to interrupt the owner first, B may only be settled after that
        # interrupt. This is the barrier the ordering assertions rest on. The write's
        # own wait uses a non-zero slice, so submission/completion is untouched.
        if milliseconds == 0:
            if handle == handles_a[2] and not allow_a_reap.is_set():
                return native._WAIT_TIMEOUT
            if handle == handles_b[2] and not allow_b_reap.is_set():
                return native._WAIT_TIMEOUT
        if handle == handles_a[2] and page_a_freed.is_set():
            stale.append('WaitForSingleObject after the A page was freed')
        return wait_real(handle, milliseconds)

    def result(handle, overlapped, count, block):
        if page_a_freed.is_set() and native.ctypes.addressof(overlapped._obj) == calls[0][1]:
            stale.append('GetOverlappedResult after the A page was freed')
        return result_real(handle, overlapped, count, block)

    def start(thread):
        if thread.name == 'harness-pipe-retirement':
            starts.append(thread)
        return start_real(thread)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(retirement, '_MAX_WRITES', 2)
        patch.setattr(native, '_CancelIoEx', _reject_cancel)
        patch.setattr(native, '_CloseHandle', close)
        patch.setattr(retirement, '_virtual_free', free)
        patch.setattr(native, '_WaitForSingleObject', wait)
        patch.setattr(native, '_GetOverlappedResult', result)
        patch.setattr(Thread, 'start', start)
        patch.setattr(bank.changed, 'wait', wait_between_batches)
        issued, calls = _observe_pending(patch, winapi)
        issuers = []

        def read_exactly(server):
            received = bytearray()
            while len(received) < len(payload):
                chunk, error = winapi.ReadFile(server, min(64 * 1024, len(payload) - len(received)))
                assert not error and chunk, (error, len(received))
                received.extend(chunk)
            return bytes(received)

        def complete(label, server, handles, record):
            worker, _ = issuers[0 if label == 'A' else 1]
            assert worker.is_alive(), f'{label} issuing thread exited before native completion'
            reader, received = _run_in_worker(lambda: read_exactly(server))
            _join(reader)
            assert received.get_nowait() == payload, f'{label} peer did not receive the write'
            assert wait_real(handles[2], 5000) == native._WAIT_OBJECT_0, f'{label} did not signal'
            transferred = native.wintypes.DWORD()
            assert result_real(handles[0], native.ctypes.byref(record.overlap),
                               native.ctypes.byref(transferred), False), (
                f'{label} completion was not a success (win32 error {native.ctypes.get_last_error()})')
            assert transferred.value == len(payload), (label, transferred.value)
            print(f'REAPER {label} native completion: {transferred.value} bytes', flush=True)

        try:
            for pipe in (first, second):
                issued.clear()
                worker, returned, exit_thread, outcomes = _hold_issuing_thread(
                    lambda pipe=pipe: pipe.write_schedule(payload, monotonic() + 0.4, Event()),
                    exit_timeout=40,  # Child watchdog bounds the test, not the native issuing lifetime.
                )
                issuers.append((worker, exit_thread))
                assert issued.wait(5) and returned.wait(5), 'the schedule write never retired'
                assert isinstance(outcomes[0], HarnessTimeout)
            with bank.changed:
                assert bank.changed.wait_for(
                    lambda: sum(record.state is retirement._State.RETIRED
                                for record in bank.records if record.pipe in (first, second)) == 2,
                    timeout=5,
                ), 'both writes did not retire (state RETIRED)'
                records = {record.pipe: record for record in bank.records
                           if record.pipe in (first, second)}
                for record in records.values():
                    assert record.state is retirement._State.RETIRED
                    assert record.page.value is not None
                    assert record.page.release is retirement._Release.UNATTEMPTED
                    assert record.pipe._schedule_write is record
                    assert record.slot_charged is True
                reaper = bank.worker
            assert reaper is not None and reaper.is_alive()
            print('REAPER BARRIER retired=2 kernel_events=', {
                'A': wait_real(handles_a[2], 0), 'B': wait_real(handles_b[2], 0)}, flush=True)
            assert [handle for handle, _ in calls] == [handles_a[0], handles_b[0]]
            assert all(wait_real(handles[2], 0) == native._WAIT_TIMEOUT
                       for handles in (handles_a, handles_b)), 'both writes must still be pending'
            with pytest.raises(HarnessTimeout, match='capacity') as refused:
                third.write_schedule(b'not sent', monotonic() + 2, Event())
            assert refused.value.written == 0
            assert len(calls) == 2, 'the capacity refusal reached the kernel'
            # Order is explicit now: A interrupts the owner first; B's zero-time probe
            # stays gated until that interrupt has happened, so the single owner cannot
            # settle B before the defect is exercised.
            complete('A', first_server, handles_a, records[first])
            allow_a_reap.set()
            assert interrupt_raised.wait(5), 'the injected interruption did not run'
            if fault == 'owner':
                _join(reaper)
            complete('B', second_server, handles_b, records[second])
            allow_b_reap.set()
            with bank.changed:
                assert bank.changed.wait_for(
                    lambda: not any(record.pipe is second for record in bank.records), timeout=10,
                ), 'the completed record was abandoned when the only reaper was interrupted'
                record_a = next(record for record in bank.records if record.pipe is first)
                assert record_a.slot_charged is True
                assert record_a.state is retirement._State.RELEASE_FAILED
                assert record_a.page.release is retirement._Release.RELEASED
                assert sum(item.release is retirement._Release.UNKNOWN
                           for item in record_a.handles) == 1
            assert sorted(closes) == sorted(handles_a + handles_b), (
                f'each handle must be closed exactly once: {closes}')
            assert not stale, stale
            assert freed.count(calls[0][1]) == 1 and freed.count(calls[1][1]) == 1
            assert 1 <= len(starts) <= 2, f'reaper restarted without bound: {len(starts)}'
            print(f'PASS _exercise_reaper_interrupt: starts={len(starts)}, closes={len(closes)}',
                  flush=True)
        finally:
            try:
                for pipe in (first, second, third):
                    pipe.close()
                for server in (first_server, second_server, third_server):
                    winapi.CloseHandle(server)
            finally:
                for _, exit_thread in issuers:
                    exit_thread.set()
                for worker, _ in issuers:
                    _join(worker)
