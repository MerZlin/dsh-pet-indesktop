from __future__ import annotations

from dataclasses import replace
from threading import Event, Thread

import pytest
from PySide6.QtWidgets import QApplication
from pet.scheduler.create_confirm import ScheduleConfirmDialog

from pet.scheduler import model
from pet.scheduler.host_operations import AdmissionTicket, Receipt, _parse, _record
from pet.scheduler.receipt_outbox import cancellation_version
from pet.scheduler.store import SchedulerStore
from tests.test_scheduler_host_operations import _card, _click, _create, _result
from tests.test_scheduler_host_operations import host as host
from tests.test_scheduler_host_operations import qtbot as qtbot


def _ticket_context(context):
    ticket = AdmissionTicket()
    return replace(context, admission_ticket=ticket, still_current=lambda: ticket.current()), ticket


def _submit_from_worker(host, ctx, verb, args):
    started = Event()
    values = []

    def submit():
        values.append(host.ops.submit(ctx, verb, args))
        started.set()

    thread = Thread(target=submit)
    thread.start()
    assert started.wait(5)
    thread.join(5)
    return values[0]


def test_revoked_transport_during_task_read_is_not_admitted(host, qtbot, monkeypatch):
    from pet.scheduler.store import SchedulerStore

    entered, release = Event(), Event()
    current = Event()
    current.set()
    original = SchedulerStore.load_tasks

    def blocked(store):
        entered.set()
        assert release.wait(10)
        return original(store)

    monkeypatch.setattr(SchedulerStore, "load_tasks", blocked)
    context, ticket = _ticket_context(host.ctx)
    context = replace(context, still_current=lambda: ticket.current() and current.is_set())
    future = host.ops.submit_transport(context, "create", _create())

    def revoke_after_read_starts():
        assert entered.wait(10)
        current.clear()
        ticket.revoke()
        release.set()

    revoker = Thread(target=revoke_after_read_starts)
    revoker.start()
    qtbot.waitUntil(future.done)
    revoker.join(10)
    assert not revoker.is_alive()
    assert future.result().status == "withdrawn"
    assert host.disk.load_tasks().value == []
    assert QApplication.activeModalWidget() is None


def test_a_joined_local_waiter_with_dynamic_validity_is_withdrawn_independently(host, qtbot):
    current_a, current_b = Event(), Event()
    current_a.set()
    current_b.set()
    first_context = replace(host.ctx, still_current=current_a.is_set)
    second_context = replace(host.ctx, operation_id="op:local-join", still_current=current_b.is_set)
    first = host.ops.submit_local(first_context, "create", _create())
    card = _card(qtbot)
    second = host.ops.submit_local(second_context, "create", _create())
    current_b.clear()
    _click(card)
    assert _result(qtbot, first).status == "created"
    assert _result(qtbot, second).status == "withdrawn"
    assert len(host.disk.load_tasks().value) == 1


def test_a_valid_confirmation_never_commits_or_answers_a_revoked_joiner(host, qtbot):
    current_a, current_b = Event(), Event()
    current_a.set()
    current_b.set()
    first_ctx, ticket_a = _ticket_context(host.ctx)
    first_ctx = replace(first_ctx, still_current=lambda: ticket_a.current() and current_a.is_set())
    second_ctx, ticket_b = _ticket_context(replace(host.ctx, operation_id="op:second"))
    second_ctx = replace(second_ctx, still_current=lambda: ticket_b.current() and current_b.is_set())
    first = host.ops.submit_local(first_ctx, "create", _create())
    card = _card(qtbot)
    second = host.ops.submit_transport(second_ctx, "create", _create())
    assert not second.done()
    current_b.clear()
    ticket_b.revoke()
    _click(card)
    assert _result(qtbot, first).status == "created"
    assert _result(qtbot, second).status == "withdrawn"
    assert len(host.disk.load_tasks().value) == 1
    assert QApplication.activeModalWidget() is None


@pytest.mark.parametrize("withdraw_joiner", [False, True])
def test_revocation_during_final_archive_lookup_is_per_waiter(host, qtbot, monkeypatch, withdraw_joiner):
    entered, release, revoked = Event(), Event(), Event()
    current = Event()
    current.set()
    original = host.ops._archive_lookup

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    context, ticket = _ticket_context(host.ctx)
    context = replace(context, still_current=lambda: ticket.current() and current.is_set())
    future = host.ops.submit_transport(context, "create", _create())
    card = _card(qtbot)
    other = None
    revoked_ticket = ticket
    if withdraw_joiner:
        joined_context, revoked_ticket = _ticket_context(replace(host.ctx, operation_id="op:archive-join"))
        other = host.ops.submit_transport(joined_context, "create", _create())
        qtbot.waitUntil(lambda: len(host.ops._pending.waiters) == 2)
    monkeypatch.setattr(host.ops, "_archive_lookup", blocked)
    before = host.disk.tasks_path.read_bytes()

    def revoke():
        try:
            if entered.wait(10) and revoked_ticket.revoke():
                revoked.set()
        finally:
            release.set()

    thread = Thread(target=revoke)
    thread.start()
    _click(card)
    qtbot.waitUntil(future.done)
    thread.join(10)
    assert not thread.is_alive() and revoked.is_set()
    if other is None:
        assert future.result().status == "withdrawn"
        assert host.disk.tasks_path.read_bytes() == before
    else:
        assert other.result().status == "withdrawn"
        assert future.result().status == "created"
        doc = host.disk.load_tasks()
        assert len(doc.value) == 1
        assert doc.host_receipts[_parse(joined_context, "create", _create()).key]["status"] == "pending"


def test_revoked_original_owner_removes_confirmation_before_commit(host, qtbot):
    current = Event()
    current.set()
    context, ticket = _ticket_context(host.ctx)
    future = host.ops.submit_transport(context, "create", _create())
    card = _card(qtbot)
    current.clear()
    ticket.revoke()
    qtbot.waitUntil(lambda: not card.isVisible())
    host.ops.withdraw("withdrawn")
    assert host.ops._pending is None
    assert not card.isVisible()
    assert future.done() and future.result().status == "withdrawn"
    assert host.disk.load_tasks().value == []


def test_each_joined_waiter_is_withdrawn_when_only_that_identity_expires(host, qtbot):
    current_a, current_b = Event(), Event()
    current_a.set()
    current_b.set()
    first = host.ops.submit_local(replace(host.ctx, operation_id="op:expire-a", still_current=current_a.is_set),
                                  "create", _create())
    card = _card(qtbot)
    before_join = host.ops._pending
    second = host.ops.submit_local(replace(host.ctx, operation_id="op:expire-b", still_current=current_b.is_set),
                                   "create", _create())
    qtbot.waitUntil(lambda: host.ops._pending is before_join and len(before_join.waiters) == 2)
    assert not second.done()
    current_a.clear()
    _click(card)
    first_result = _result(qtbot, first)
    second_result = _result(qtbot, second)
    assert (first_result.status, second_result.status) == ("withdrawn", "withdrawn")
    assert not host.disk.load_tasks().value


def test_all_joined_waiters_are_completed_with_withdrawn_after_final_validity_loss(host, qtbot):
    current = Event()
    current.set()
    first = host.ops.submit_local(replace(host.ctx, operation_id="op:expire-a", still_current=current.is_set),
                                  "create", _create())
    card = _card(qtbot)
    second = host.ops.submit_local(replace(host.ctx, operation_id="op:expire-b", still_current=current.is_set),
                                   "create", _create())
    qtbot.waitUntil(lambda: len(host.ops._pending.waiters) == 2)
    current.clear()
    _click(card)
    assert _result(qtbot, first).status == "withdrawn"
    assert _result(qtbot, second).status == "withdrawn"
    assert not host.disk.load_tasks().value
    assert QApplication.activeModalWidget() is None


def test_local_entry_without_dynamic_validity_remains_admissible(host, qtbot):
    future = host.ops.submit_local(replace(host.ctx, operation_id="op:no-callback"), "create", _create())
    _click(_card(qtbot))
    assert _result(qtbot, future).status == "created"


def test_transport_entry_requires_a_live_ticket_but_local_entry_is_explicit(host, qtbot):
    from pet.scheduler.host_operations import HostContext

    assert host.ops.submit_transport(host.ctx, "create", _create()).result().status == "invalid"
    context = HostContext(host.ctx.character, host.ctx.profile_id, host.ctx.backend_id, host.ctx.product_id,
                         host.ctx.store_id, host.ctx.workspace_id, host.ctx.session_id, host.ctx.branch_id,
                         host.ctx.turn_id, host.ctx.operation_id, host.ctx.deadline)
    future = host.ops.submit_local(context, "create", _create())
    _click(_card(qtbot))
    assert _result(qtbot, future).status == "created"


def test_cancel_not_found_is_bound_to_its_key_and_cannot_rebind_arguments(host, qtbot):
    from dataclasses import replace

    first = {"taskId": "a" * 32}
    other = {"taskId": "b" * 32}
    missing = host.ops.submit(replace(host.ctx, operation_id="op:missing"), "cancel", first)
    qtbot.waitUntil(missing.done)
    assert missing.result().status == "not_found"
    rebound = host.ops.submit(replace(host.ctx, operation_id="op:missing"), "cancel", other)
    qtbot.waitUntil(rebound.done)
    assert rebound.result().status == "conflict"
    assert QApplication.activeModalWidget() is None


def test_confirmed_cancel_persists_actual_cancel_source(host, qtbot):
    from dataclasses import replace

    task_id = _create_task_for_cancel(host, qtbot)
    from pet.scheduler.host_operations import HostOperations
    replacement = HostOperations(host.app, clock=host.clock)
    if host.ops._archiving is not None:
        qtbot.waitUntil(lambda: host.ops._archiving is None or host.ops._archiving.done())
    replacement._archiving = None
    host.app._schedule_host_operations = replacement
    host.ops = replacement
    source = replace(host.ctx, session_id="session:cancel-source", turn_id="turn:cancel-source",
                     operation_id="op:cancel-source")
    host.ops._volatile.clear()
    host.ops._durable.clear()
    future = host.ops.submit(source, "cancel", {"taskId": task_id})
    qtbot.waitUntil(lambda: future.done() or isinstance(QApplication.activeModalWidget(), ScheduleConfirmDialog))
    assert not future.done(), (future.result(), host.ops._pending, host.ops._archiving,
                               host.app.scheduler_service._receipt_publisher._running)
    _click(_card(qtbot))
    assert _result(qtbot, future).status == "cancelled"
    assert host.app.scheduler_service.task_by_id(task_id)["host_cancel_source"] == {
        "session_id": source.session_id, "branch_id": source.branch_id,
        "turn_id": source.turn_id, "operation_id": source.operation_id,
    }


def _create_task_for_cancel(host, qtbot):
    context = replace(host.ctx, turn_id="turn:cancel-source-create", operation_id="op:cancel-source-create")
    future = host.ops.submit_local(context, "create", _create(text="cancel source target"))
    qtbot.waitUntil(lambda: future.done() or isinstance(QApplication.activeModalWidget(), ScheduleConfirmDialog))
    assert not future.done(), future.result() if future.done() else ""
    _click(_card(qtbot))
    return _result(qtbot, future).task_id


def test_cancel_identity_ignores_ack_but_includes_definition_and_owner():
    created = {"task_id": "a" * 32, "state": model.STATE_ENABLED, "action": {"class": "notify"},
               "host_owner": {"workspace_id": "workspace:one"},
               "receipt_outbox": [{"receipt": {"phase": "created"}}]}
    acked = {**created, "receipt_outbox": []}
    paused = {**acked, "state": model.STATE_PAUSED}
    assert cancellation_version(created) == cancellation_version(acked)
    assert cancellation_version(created) != cancellation_version(paused)
    assert cancellation_version(created) != cancellation_version(
        {**created, "host_owner": {"workspace_id": "workspace:other"}})


def test_verify_keeps_historical_receipt_and_reports_current_state(host, qtbot):
    created = host.ops.submit_local(host.ctx, "create", _create())
    _click(_card(qtbot))
    historical = _result(qtbot, created)
    service = host.app.scheduler_service
    assert service.pause_task(historical.task_id)
    verified_future = host.ops.verify(host.ctx, "create", _create())
    qtbot.waitUntil(verified_future.done)
    verified = verified_future.result()
    assert verified.status == historical.status and verified.task_id == historical.task_id
    assert verified.current_state == "paused"
    assert historical.current_state == "unknown"
    assert service.task_by_id(historical.task_id)["state"] == model.STATE_PAUSED


def test_archive_worker_exception_releases_reservation_and_binds_retry(host, qtbot, monkeypatch):
    context = replace(host.ctx, turn_id="turn:archive-worker", operation_id="op:archive-worker")
    op = _parse(context, "create", _create())
    row = _record(op, Receipt("denied"))
    receipts = {f"history:{index}": {**row, "status": "denied", "digest": f"{index:064x}"}
                for index in range(256)}
    service_store = host.disk
    assert host.ops._store().tasks_path == service_store.tasks_path
    assert host.ops._archiving is None
    assert service_store.save_tasks([], host_receipts=receipts)
    archive_document = service_store.load_tasks()
    assert len(archive_document.host_receipts) == 256
    assert service_store.receipts_to_archive(archive_document)
    entered, release = Event(), Event()

    def fail(_store, document, rows):
        entered.set()
        assert release.wait(10)
        raise ValueError("injected archive decoder failure")

    monkeypatch.setattr(SchedulerStore, "stage_receipt_archive", fail)
    original = host.ops.submit(replace(host.ctx, turn_id="turn:archive", operation_id="op:archive"),
                               "create", _create())
    qtbot.waitUntil(lambda: entered.is_set() or original.done())
    assert entered.is_set(), (original.result() if original.done() else None,
                              host.ops._store().load_tasks().status,
                              len(host.ops._store().load_tasks().host_receipts),
                              bool(host.ops._store().receipts_to_archive(host.ops._store().load_tasks())))
    release.set()
    qtbot.waitUntil(original.done)
    assert original.result().status == "task_failed"
    assert host.ops._archiving is None
    changed = _create(61)
    replay = host.ops.submit(replace(host.ctx, turn_id="turn:archive", operation_id="op:archive"),
                             "create", changed)
    qtbot.waitUntil(replay.done)
    assert replay.result().status == "conflict"
    assert not host.disk.load_tasks().value
    assert QApplication.activeModalWidget() is None


def test_ticket_revocation_before_final_claim_prevents_commit(host, qtbot, monkeypatch):
    current = Event()
    current.set()
    context, ticket = _ticket_context(host.ctx)
    context = replace(context, still_current=lambda: ticket.current() and current.is_set())
    future = host.ops.submit_transport(context, "create", _create())
    card = _card(qtbot)
    current.clear()
    assert ticket.revoke() is True
    qtbot.waitUntil(future.done)
    assert future.result().status == "withdrawn"
    assert not host.disk.load_tasks().value
    assert not card.isVisible()


def test_ticket_revocation_after_final_claim_cannot_report_not_committed(host, qtbot, monkeypatch):
    current = Event()
    current.set()
    context, ticket = _ticket_context(host.ctx)
    context = replace(context, still_current=lambda: ticket.current() and current.is_set())
    future = host.ops.submit_transport(context, "create", _create())
    card = _card(qtbot)
    original = SchedulerStore.commit_create
    before_commit, release_commit = Event(), Event()
    after_replace, revoke_attempted = Event(), Event()

    def held(store, *args, **kwargs):
        before_commit.set()
        assert release_commit.wait(10)
        result = original(store, *args, **kwargs)
        after_replace.set()
        return result

    monkeypatch.setattr(SchedulerStore, "commit_create", held)
    revoke_result = []

    def revoke_during_claim():
        assert before_commit.wait(10)
        current.clear()
        revoke_attempted.set()
        revoke_result.append(ticket.revoke())

    def release_claim():
        assert revoke_attempted.wait(10)
        release_commit.set()

    revoker = Thread(target=revoke_during_claim)
    releaser = Thread(target=release_claim)
    revoker.start()
    releaser.start()
    _click(card)
    qtbot.waitUntil(future.done)
    revoker.join(10)
    releaser.join(10)
    assert before_commit.is_set() and after_replace.is_set() and revoke_attempted.is_set()
    assert not revoker.is_alive() and not releaser.is_alive()
    assert revoke_result == [False]
    assert future.result().status == "created"
    assert len(host.disk.load_tasks().value) == 1
