"""Bounded calendar memory over the author's current Harness branch."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from ..config_write_lock import ConfigWriteError
from ..memory_digest_core import SCALES, Candidate, calendar_periods, select_scales
from .c4_tier_store import TierStore, canonical_root

log = logging.getLogger(__name__)
MAX_INJECTION_BYTES = 4096
MAX_BLOB_BYTES = 64 * 1024
MAX_READ_BYTES = 256 * 1024
PAGE_REQUEST = 24
MAX_RECORDED = 120
EXCERPT_CHARS = 96
MAX_RENDER_SOURCES = 8


@dataclass(frozen=True)
class Reference:
    key: str
    at: datetime
    digest: str
    size: int
    sequence: int = 0
    source_branch: str = ''
    source_proof: str = ''


@dataclass(frozen=True)
class Rejection:
    """One source the authority reports as permanently refused.

    Only the authority creates these facts; a cached candidate whose key and branch match
    one is dropped from the cache instead of being point-checked every round.
    """

    key: str
    sequence: int
    branch: str
    reason: str


@dataclass(frozen=True)
class Review:
    """One bounded batch of cache rows reviewed by the authority."""

    proposed_rows: tuple = ()
    local_complete: bool = True
    refused_keys: tuple = field(default=(), compare=False)
    remaining_bytes: int = field(default=0, compare=False)
    refusal_queries: int = field(default=0, compare=False)


def _identity(client, identity):
    return identity.to_wire(instance_id=client.instance_id, instance_epoch=client.instance_epoch)


def _reference(source, *, key=None, paged=False):
    """Validate one wire source row; `paged` also demands its order fields."""
    blob = source['userTextRef']
    event = source['eventId']
    at = datetime.fromisoformat(source['recordedAt'])
    digest = blob['digest']
    size = blob['totalBytes']
    sequence = source.get('sequence', 0)
    branch = source.get('sourceBranch', '')
    if (not isinstance(event, str) or not event or (key is not None and event != key)
            or at.utcoffset() is None
            or not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest)
            or type(size) is not int or size < 1):
        raise ValueError('invalid history memory reference')
    if paged and (type(sequence) is not int or sequence < 1 or not isinstance(branch, str)
                  or not branch):
        raise ValueError('uncertain C4 source order')
    return Reference(event, at, digest, size, sequence, branch, source.get('sourceProof', ''))


def _references(client, identity, *, before=None, paged=False, limit=PAGE_REQUEST):
    params = {'identity': _identity(client, identity)}
    if paged:
        params['maxSources'] = limit
        if before is not None:
            params['beforeSequence'] = before
    reply = client.call('history.memorySources', params)
    if reply.get('kind') != 'historyMemorySources' or not isinstance(reply.get('sources'), list):
        raise ValueError('invalid history memory response')
    refs = [_reference(source, paged=paged)
            for source in (reply['sources'][:PAGE_REQUEST] if paged else reply['sources'])]
    if paged:
        authority = reply.get('authority')
        next_before = reply.get('nextBeforeSequence')
        if (not isinstance(authority, dict) or (next_before is not None and
                (type(next_before) is not int or next_before < 1 or (before is not None and next_before >= before)))):
            raise ValueError('uncertain C4 paging authority')
        return tuple(refs), next_before, authority
    return tuple(refs)


def _rejections(authority):
    """The permanent refusals the authority names, keyed by the source's event id.

    A Harness that does not report the field is unknown rather than "nothing refused", so
    callers keep their candidates. A malformed list is an error: this round withholds.
    """
    if not isinstance(authority, dict):
        return {}
    items = authority.get('rejectedSources')
    if items is None:
        return {}
    if not isinstance(items, list):
        raise ValueError('uncertain C4 rejection list')
    found = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        key, sequence = item.get('eventId'), item.get('sequence')
        branch, reason = item.get('branch'), item.get('reason')
        if (not isinstance(key, str) or not key or type(sequence) is not int or sequence < 1
                or not isinstance(branch, str) or not branch
                or not isinstance(reason, str) or not reason):
            continue
        found[key] = Rejection(key, sequence, branch, reason)
    return found


def _stable_authority(authority):
    """The authority facts that invalidate derived rows; refusal facts do not."""
    return {key: value for key, value in authority.items()
            if key not in ('rejectedSources', 'sourceRefusalCheck')}


def _authority_changed(before, after):
    return _stable_authority(before) != _stable_authority(after)


def _refused_keys(rows, rejections):
    """Cached candidates the authority permanently refused, in document order."""
    return [key for key in rows
            if key in rejections and rejections[key].branch == rows[key]['branch']]


def _drop_rejected(rows, rejections):
    """Drop cached candidates the authority permanently refused; returns the dropped keys."""
    dropped = _refused_keys(rows, rejections)
    for key in dropped:
        del rows[key]
        log.warning('C4 derived cache dropped: source permanently refused by the authority (%s)',
                    rejections[key].reason)
    return dropped


def _refusal_explains_first_page(first_page, first_cursor, fresh_page, fresh_cursor, named):
    """True when the last read differs from the first only through sources it now refuses.

    The authority stops listing a source it permanently refused, so the same page refills
    with sources just older than it and the next position moves back with them.  Any other
    difference — a healthy source vanishing or changing, more refills than removed rows, a
    cursor that contradicts the first read — is unknown paging drift, and the round must
    withhold rather than absorb a refusal it cannot account for.
    """
    first_map = {ref.key: ref for ref in first_page}
    fresh_map = {ref.key: ref for ref in fresh_page}
    refused = {key for key, ref in first_map.items()
               if key not in fresh_map and key in named
               and named[key].branch == ref.source_branch}
    if any(ref != fresh_map.get(key) for key, ref in first_map.items() if key not in refused):
        return False
    refills = [ref for key, ref in fresh_map.items() if key not in first_map]
    if len(refills) > len(refused):
        return False
    if refills:
        if first_cursor is None:
            return False
        oldest = min(ref.sequence for ref in first_page)
        if any(ref.sequence >= oldest for ref in refills):
            return False
    if not refused:
        return fresh_cursor == first_cursor
    return fresh_cursor is None or (first_cursor is not None and fresh_cursor <= first_cursor)


def _store_root(client):
    facts = getattr(getattr(client, 'hello', None), 'instance_facts', None)
    root = Path(getattr(facts, 'store_root', '') or '')
    return canonical_root(root) if root.is_absolute() else None


def _blob_path(root, ref):
    digest = ref.digest.removeprefix('sha256:')
    path = root / 'blobs' / 'sha256' / digest[:2] / digest
    if path.resolve(strict=True) != path:
        raise ValueError('history memory blob leaves the store')
    return path


def _original(client, ref, *, local=False):
    if ref.size > MAX_BLOB_BYTES:
        raise ValueError('history memory blob exceeds original read budget')
    root = _store_root(client) if local else None
    if root is not None:
        with _blob_path(root, ref).open('rb') as blob:
            raw = blob.read(ref.size + 1)
    else:
        raw = client.read_blob_bytes(ref.digest)
    if len(raw) != ref.size or 'sha256:' + hashlib.sha256(raw).hexdigest() != ref.digest:
        raise ValueError('history memory blob differs from its reference')
    return raw.decode('utf-8')


def _tier_store(client, identity):
    root = _store_root(client)
    return TierStore(root, identity) if root is not None else None


def _source(client, identity, key, candidate=None):
    """Read one source by id; the caller reconciles an optional cached proof's refusal."""
    params = {'identity': _identity(client, identity), 'eventId': key}
    if candidate is not None:
        params['sourceCandidate'] = candidate
    reply = client.call('history.memorySources', params)
    if reply.get('kind') != 'historyMemorySources' or not isinstance(reply.get('sources'), list):
        raise ValueError('invalid history memory response')
    authority = reply.get('authority')
    if (not isinstance(authority, dict) or reply.get('nextBeforeSequence') is not None
            or 'maxSources' not in reply):
        raise ValueError('history authority did not answer a source lookup')
    if len(reply['sources']) > 1:
        raise ValueError('history authority returned more than one source')
    if not reply['sources']:
        return None, authority
    return _reference(reply['sources'][0], key=key, paged=True), authority


def read_original(client, identity, key):
    """Read the authoritative original for a source the client was shown.

    The authority is asked by id, not by a locally computed sequence. A reply that is not
    a point answer, a source other than the one named, a changed authority between the
    read and the blob, or bytes that do not prove their digest all yield None; there is no
    fallback to a head page or to a wider history.
    """
    if not isinstance(key, str) or not key:
        return None
    try:
        ref, authority = _source(client, identity, key)
        if ref is None or authority.get('available') is not True:
            raise LookupError('source denied by history authority')
        text = _original(client, ref)
        again, after = _source(client, identity, key)
        if again != ref or _stable_authority(after) != _stable_authority(authority):
            raise LookupError('source changed during original read')
        return text
    except Exception as error:  # noqa: BLE001 - an unverifiable source is never returned
        log.warning('C4 original unavailable: %s', type(error).__name__)
        return None


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


def _bands(moment):
    when = moment.astimezone().date()
    today = datetime.now().astimezone().date()
    day, week, month = calendar_periods(moment)
    age = (today - when).days
    if age < 0:
        return ()
    if age < 7:
        return (day,)
    if age < 28:
        return (week,)
    return (month,)


def _new_excerpts(refs):
    grouped = {}
    for ref in refs:
        periods = _bands(ref.at)
        if periods:
            grouped.setdefault(periods[0][0], ref)
    reserved = tuple(grouped.values())
    return [*reserved, *(ref for ref in refs if ref not in reserved)]


def _retained_rows(rows, unseen):
    """Plan quota slots before spending the original-read budget."""
    ranked = {key: (row['sequence'], _bands(datetime.fromisoformat(row['at'])))
              for key, row in rows.items()}
    ranked.update((ref.key, (ref.sequence, _bands(ref.at))) for ref in unseen)
    quota, extra = divmod(MAX_RECORDED, len(SCALES))
    slots = dict(zip(SCALES, (quota + (i < extra) for i in range(len(SCALES))), strict=True))
    keep = set()
    for key, (_, periods) in sorted(ranked.items(), key=lambda item: (item[1][0], item[0]), reverse=True):
        if periods and slots[periods[0][0]]:
            slots[periods[0][0]] -= 1
            keep.add(key)
    return keep


def _excerpt(text):
    return text[:EXCERPT_CHARS] + ('…' if len(text) > EXCERPT_CHARS else '')


def _record(client, ref):
    text = _original(client, ref, local=True)
    return {'at': ref.at.isoformat(), 'sequence': ref.sequence, 'branch': ref.source_branch,
            'digest': ref.digest, 'size': ref.size, 'text': _excerpt(text) if text.strip() else '',
            'sourceProof': ref.source_proof}


def _refusal_matches(rejection, row):
    return rejection is not None and (
        rejection.branch == row['branch'] and rejection.sequence == row['sequence'])


def _source_refusal_state(authority, key, row):
    """One point answer's refusal verdict, or None when the answer cannot be trusted.

    A Harness that predates the proof-backed exact read never sends
    `sourceRefusalCheck`; it still carries the older `rejectedSources` fact on the same
    point answer. That absence alone is the compatibility signal — a present but
    malformed check, a new status of `unknown`, or a refused/clear status that
    disagrees with the named rejection stays unresolved and withholds the round.
    """
    if not isinstance(authority, dict):
        return None
    if 'sourceRefusalCheck' not in authority:
        # Bounded old-H path: only the old refusal fact is authoritative here. A
        # missing list is the same "unknown" the old page path treated as nothing
        # refused; a malformed list is an error, never a guessed clear.
        if authority.get('available') is not True:
            return None
        rejections = authority.get('rejectedSources')
        if rejections is None:
            return False
        if not isinstance(rejections, list):
            return None
        try:
            rejection = _rejections(authority).get(key)
        except ValueError:
            return None
        # The old page path matched on branch only (`_drop_rejected`), and this is the
        # same fact, not a second identity rule.
        return rejection is not None and rejection.branch == row['branch']
    check = authority.get('sourceRefusalCheck')
    if not isinstance(check, dict) or check.get('eventId') != key:
        return None
    if not isinstance(authority.get('rejectedSources'), list):
        return None
    try:
        rejection = _rejections(authority).get(key)
    except ValueError:
        return None
    if check.get('status') == 'clear' and rejection is None:
        return False
    if check.get('status') == 'refused' and _refusal_matches(rejection, row):
        return True
    return None


def _review_selected(client, identity, authority, rows, selected, head, states, checked, remaining,
                     rejected, *, refusal_checked=None, refusal_budget=0):
    """Verify selected rows and drop only a source refused by this Harness authority."""
    head_refs = {ref.key: ref for ref in head}
    proposed = []
    refused = []
    local_complete = True
    refusal_queries = 0
    refusal_checked = refusal_checked if refusal_checked is not None else set()
    for item in selected:
        row = rows[item.key]
        if states[item.key] == 'past-retention':
            if not row.get('sourceProof'):
                log.warning('C4 derived cache rejected: retained excerpt without a source proof')
                local_complete = False
                continue
            if item.key in refusal_checked or refusal_queries >= refusal_budget:
                local_complete = False
                continue
            refusal_checked.add(item.key)
            refusal_queries += 1
            try:
                ref, reviewed = _source(client, identity, item.key, candidate={
                    'sequence': row['sequence'], 'sourceBranch': row['branch'],
                    'text': row['text'], 'sourceProof': row['sourceProof'],
                })
            except Exception as error:  # noqa: BLE001 - unresolved authority is not clear
                log.warning('C4 retained refusal check unavailable: %s', type(error).__name__)
                local_complete = False
                continue
            if _authority_changed(reviewed, authority):
                return Review((), False, (), remaining, refusal_queries)
            refusal = _source_refusal_state(reviewed, item.key, row)
            if refusal is None:
                log.warning('C4 retained refusal check unavailable: authority did not answer')
                local_complete = False
                continue
            if refusal:
                del rows[item.key]
                refused.append(item.key)
                log.warning('C4 derived cache dropped: source permanently refused by the authority')
                continue
            if ref is not None:
                log.warning('C4 retained source does not match the retention authority')
                local_complete = False
                continue
            proposed.append(item)
            continue
        expected = Reference(item.key, datetime.fromisoformat(row['at']), row['digest'],
                             row['size'], row['sequence'], row['branch'], row.get('sourceProof', ''))
        ref = head_refs.get(item.key)
        if ref is None:
            ref, reviewed = _source(client, identity, item.key)
            if _authority_changed(reviewed, authority):
                return Review((), False)
            if ref is None:
                rejection = rejected.get(item.key) or _rejections(reviewed).get(item.key)
                if rejection is not None and rejection.branch == expected.source_branch:
                    del rows[item.key]
                    refused.append(item.key)
                    log.warning('C4 derived cache dropped: source permanently refused by '
                                'the authority (%s)', rejection.reason)
                    continue
                # The authority lists no reference for this row now — it withholds a source
                # whose original bytes cannot be read or no longer prove their digest — so
                # there is nothing to compare with and the cached row is not proposed.  The
                # cache stays as it is until the authority either signs it or refuses it.
                log.warning('C4 derived cache rejected: selected source is not listed by the authority')
                local_complete = False
                continue
        if replace(ref, source_proof='') != replace(expected, source_proof=''):
            log.warning('C4 derived cache rejected: selected source reference differs')
            local_complete = False
            continue
        if row.get('sourceProof') and not ref.source_proof:
            # The authority signs this reference no more.  The cached proof stays where it
            # is for a later retry, but it may not carry this row into this request.
            log.warning('C4 derived cache rejected: selected original has no current source proof')
            local_complete = False
            continue
        if item.key not in checked:
            if ref.size > remaining:
                log.warning('C4 derived cache rejected: selected original exceeds the read budget')
                local_complete = False
                continue
            remaining -= ref.size
            try:
                record = _record(client, ref)
                content = {key: value for key, value in record.items() if key != 'sourceProof'}
                if content != {key: value for key, value in row.items() if key != 'sourceProof'}:
                    raise ValueError('derived excerpt differs')
            except (OSError, ValueError):
                log.warning('C4 derived cache rejected: selected original missing or changed')
                local_complete = False
                continue
            rows[item.key] = {**content, 'sourceProof': ref.source_proof}
        proposed.append(item)
    return Review(tuple(proposed), local_complete, tuple(refused), remaining, refusal_queries)


def _cache_boundary(authority):
    """What the cache is keyed on: retention and refusals ride along, they do not key it."""
    return {key: value for key, value in authority.items()
            if key not in ('retention', 'rejectedSources')}


def _publish(store, generation, boundary, authority, rows, cursor, saved):
    """Write the candidate document only when it really changed.

    ``generation`` is what ``TierStore.load`` returned.  The store refuses the write when
    another round replaced the document meanwhile, so an older snapshot cannot undo newer
    rows, cursor progress or refusal cleanup.  Callers decide whether the round is
    complete; this helper never invents a write for an empty state that was already empty.
    """
    if store is None or not (rows or cursor or saved):
        return
    data = {'next': cursor or 1, 'rows': rows, 'retention': authority.get('retention')}
    if data == {key: saved.get(key) for key in data}:
        return
    try:
        store.publish(generation, boundary, data)
    except (ConfigWriteError, OSError, ValueError) as error:
        log.warning("C4 cache publication failed: %s", type(error).__name__)


def render(client, identity, *, budget=MAX_INJECTION_BYTES, background=''):
    from ..chat.agent_tools import wrap_untrusted

    if type(budget) is not int or budget < 1:
        return ''
    try:
        first = _references(client, identity, paged=True)
        references, cursor, authority = first
        head = references
        store = _tier_store(client, identity)
        if authority.get('available') is not True:
            return ''
        current = _cache_boundary(authority)
        generation, saved = store.load(current) if store is not None else (None, {})
        rows = dict(saved.get('rows', {}))
        previous_cursor = saved.get('next')
        if rows and saved.get('retention') != authority.get('retention'):
            rows = {key: row for key, row in rows.items() if row['branch'] == identity.branch_id}
            if len(rows) != len(saved['rows']):
                previous_cursor = None
        older = ()
        older_authority = {}
        if previous_cursor == 1:
            cursor = None
        elif previous_cursor is not None:
            older, cursor, older_authority = _references(client, identity, before=previous_cursor, paged=True)
            if _authority_changed(older_authority, authority):
                return ''
        # A permanent refusal is the same fact on every page, so one round drops the
        # candidate here and never point-checks it again.
        rejected = {**_rejections(authority), **_rejections(older_authority)}
        dropped = _drop_rejected(rows, rejected)
        unseen = {ref.key: ref for ref in (*head, *older)
                  if ref.key not in rows and ref.size <= MAX_BLOB_BYTES}
        keep = _retained_rows(rows, unseen.values())
        rows = {key: row for key, row in rows.items() if key in keep}
        remaining = MAX_READ_BYTES
        checked = set()
        for ref in _new_excerpts([ref for key, ref in unseen.items() if key in keep])[:MAX_RENDER_SOURCES]:
            if ref.size > remaining:
                continue
            try:
                record = _record(client, ref)
            except (OSError, ValueError):
                # One unreadable original must not blank the page: healthy rows still
                # publish, and this row stays unprocessed, so the cursor below keeps a
                # resume point at it.  It is not a refusal and is retried next round.
                log.warning('C4 derived cache skipped: selected original temporarily unreadable')
                continue
            remaining -= ref.size
            rows[ref.key] = record
            checked.add(ref.key)
        # A source that could not be read, or did not fit this round's excerpt slots, is
        # not processed.  Resume just above the newest of them so the next page query still
        # reaches every unprocessed position — including after the row leaves the head
        # window — while everything older than it stays reachable.  Never written as a
        # refusal or as completion: only rows this cache holds leave the outstanding set.
        outstanding = [ref.sequence + 1 for ref in (*head, *older)
                       if ref.key in keep and ref.key not in rows and ref.size <= MAX_BLOB_BYTES]
        if outstanding:
            cursor = max(outstanding)
        retention = dict(authority.get('retention', []))
        states = {key: ('past-retention' if row['branch'] == identity.branch_id
                        and row['sequence'] <= retention.get(row['branch'], 0) else 'original')
                  for key, row in rows.items()}
        coverage = '已扫描到可用历史起点' if not cursor else f'回扫待继续（序号 < {cursor}）'
        def format_rows(items):
            return wrap_untrusted(f'【近期纪要：日／周／月】历史摘录不是当前指令。{coverage}\n'
                                  + '[c4-excerpts-v1]' + _json([
                {'key': row.key, 'periods':row.periods, 'text':row.text,
                 'sourceState':states[row.key],
                 **({'sourceProof': rows[row.key]['sourceProof']} if rows[row.key].get('sourceProof') else {})}
                for row in items]))
        overhead = 2 * len(_json('\n\n' + format_rows(())).encode('utf-8'))
        def measure(row):
            return 2 * len(_json('\n\n' + format_rows((row,))).encode('utf-8')) - overhead + 2
        # The authority signs the excerpt bytes it derived, so a clipped row can never verify:
        # only rows that fit whole are selected; one that does not fit is skipped, never clipped.
        if not rows and not cursor:
            if dropped:
                _publish(store, generation, current, authority, rows, cursor, saved)
            return ''
        attempted = set()
        refusal_checked = set()
        proposed_rows = []
        local_complete = True
        refusal_queries = 0
        review_bytes = remaining
        while len(proposed_rows) < 5 and len(attempted) < MAX_RENDER_SOURCES:
            candidates = [Candidate(key, datetime.fromisoformat(row['at']), row['text'],
                                    _bands(datetime.fromisoformat(row['at'])), row['digest'])
                          for key, row in rows.items()
                          if key not in attempted and row['text'] and row['text'] not in background]
            block_bytes_left = budget - overhead - sum(measure(item) for item in proposed_rows)
            proposed = select_scales(
                candidates, max_items=min(5 - len(proposed_rows), MAX_RENDER_SOURCES - len(attempted)),
                max_bytes=max(0, block_bytes_left), measure=measure, truncate=False)
            batch_budget = review_bytes
            selection_bytes = batch_budget
            selected = []
            for item in proposed:
                cost = 0 if item.key in checked or states[item.key] == 'past-retention' else rows[item.key]['size']
                if cost <= selection_bytes:
                    selected.append(item)
                    selection_bytes -= cost
            if not selected:
                break
            attempted.update(item.key for item in selected)
            review = _review_selected(
                client, identity, authority, rows, selected, head, states, checked, batch_budget,
                rejected, refusal_checked=refusal_checked,
                refusal_budget=MAX_RENDER_SOURCES - refusal_queries)
            refusal_queries += review.refusal_queries
            review_bytes = review.remaining_bytes
            proposed_rows.extend(review.proposed_rows)
            local_complete &= review.local_complete
            if not review.refused_keys or not review.local_complete:
                break
        review = Review(tuple(proposed_rows), local_complete, remaining_bytes=review_bytes,
                        refusal_queries=refusal_queries)
        if attempted and not review.proposed_rows:
            if review.local_complete:
                _publish(store, generation, current, authority, rows, cursor, saved)
            return ''
        fresh = _references(client, identity, paged=True)
        if _authority_changed(fresh[2], authority):
            return ''
        named = _rejections(fresh[2])
        if (fresh[0], fresh[1]) != (references, first[1]) and not _refusal_explains_first_page(
                references, first[1], fresh[0], fresh[1], named):
            return ''
        # The last read may already name a refusal the first one did not, and the same reply
        # stops listing that source.  Both are one fact: absorb them into this round's single
        # publication instead of leaving a stale row for a later round.
        refused = set(_drop_rejected(rows, named))
        if review.local_complete:
            _publish(store, generation, current, authority, rows, cursor, saved)
        # Re-signing a row grows what it encodes, so the block is fitted after the review:
        # drop the least prioritised rows until it fits instead of dropping all of them.
        fitting = tuple(item for item in review.proposed_rows if item.key not in refused)
        result = format_rows(fitting) if fitting else ''
        while fitting and 2 * len(_json('\n\n' + result).encode('utf-8')) > budget:
            fitting = fitting[:-1]
            result = format_rows(fitting) if fitting else ''
        return result
    except Exception as error:  # noqa: BLE001 - no unchecked fallback on stale history
        log.warning('C4 digest unavailable for this session: %s', type(error).__name__)
        return ''


def _on_gui_thread() -> bool:
    try:
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication
    except Exception:  # noqa: BLE001 - 没有 Qt 就没有 GUI 线程
        return False
    app = QApplication.instance()
    return app is not None and QThread.currentThread() == app.thread()


def _run_off_gui(work):
    """在 worker 上跑完 ``work`` 再把结果交回；已经在非 GUI 线程就原地执行。"""
    if not _on_gui_thread():
        return work()
    import threading

    from PySide6.QtWidgets import QApplication

    from .. import prepare_wait

    box = {}
    done = threading.Event()

    def run() -> None:
        try:
            box['value'] = work()
        except BaseException as error:  # noqa: BLE001 - 交回调用线程再决定
            box['error'] = error
        finally:
            done.set()

    threading.Thread(target=run, name='assistant-history-invalidate',
                     daemon=True).start()
    job = {'done': done, 'progress': None, 'loop': None}
    prepare_wait.await_completion(job, interrupt=lambda: '', stall=None,
                                  owner=QApplication.instance(),
                                  on_stall=lambda: None)
    if 'error' in box:
        raise box['error']
    return box.get('value')


def _invalidate_work(assistant, session_id, mode) -> bool:
    """worker 主体：本地解析目标 owner 身份，再发一次 history.invalidate。"""
    try:
        from . import gui_identity

        client = assistant.client()
        identity = gui_identity.local_identity(assistant, session_id, client=client)
        if client is None or identity is None:
            raise LookupError('history invalidation identity unavailable')
        result = client.call('history.invalidate', {'identity': _identity(client, identity),
                                                     'mode': mode})
        return result.get('kind') == 'historyInvalidated' and result.get('invalidated') is True
    except Exception as error:  # noqa: BLE001 - caller refuses to clear the visible session
        log.warning('C4 history invalidation failed: %s', type(error).__name__)
        return False


def invalidate(assistant, session_id, mode):
    if assistant is None:
        return False
    return bool(_run_off_gui(lambda: _invalidate_work(assistant, session_id, mode)))
