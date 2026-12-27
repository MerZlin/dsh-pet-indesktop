from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pet.assistant import harness_session, harness_sessions
from pet.assistant import session_search as ss
from pet.config import Config
from pet.harness_client.history import content_ref_digest, content_ref_preview
from pet.harness_client.projection import durable_from_envelope


@pytest.fixture
def store(tmp_path):
    cfg = Config(base=tmp_path)
    cfg.set('assistant_harness_engine', harness_session.ENGINE_STDIO)
    root = harness_session.harness_root(cfg)
    root.mkdir(parents=True)
    with closing(sqlite3.connect(root / 'harness.sqlite3')) as db:
        db.execute('''CREATE TABLE events (
            row_id INTEGER PRIMARY KEY, session_id TEXT, branch_id TEXT, sequence INTEGER,
            event_id TEXT UNIQUE, category TEXT, turn_id TEXT, recorded_at TEXT, envelope TEXT,
            UNIQUE(session_id, branch_id, sequence))''')
        db.execute('CREATE VIEW visible_history_events AS SELECT * FROM events')
        yield cfg, root, db


def _event(db, seq, category, payload, *, sid='session:fixture', branch='branch:main', turn='turn:1'):
    event_id = f'{sid}/{branch}/{seq}'
    at = f'2026-12-01T00:00:{seq % 60:02d}Z'
    envelope = dict(category=category, payload=payload, sequence=seq, eventId=event_id,
                    recordedAt=at, identity=dict(profileId='profile', backendId='backend',
                    sessionId=sid, branchId=branch, turnId=turn))
    db.execute('INSERT INTO events VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)',
               (sid, branch, seq, event_id, category, turn, at, json.dumps(envelope)))
    return durable_from_envelope(envelope)


def _searcher(cfg):
    from pet.assistant import harness_search

    # Exercise the same Harness provider as the panel.
    factory = getattr(harness_search, 'SearchSource', None)
    provider = (factory(cfg) if factory is not None else
                lambda: harness_search.sessions_for_config(cfg))
    return ss.SessionSearcher.for_config(cfg, extra_provider=provider)


def _blob(root, body):
    digest = hashlib.sha256(body.encode()).hexdigest()
    path = root / 'blobs' / 'sha256' / digest[:2] / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body.encode())
    return path, {'contentRef': {'digest': 'sha256:' + digest, 'preview': 'preview only'}}


def test_sharded_blob_and_only_the_original_request_are_searchable(store):
    from pet.assistant.harness_context import HEAD_REQUEST

    cfg, root, db = store
    _, payload = _blob(root, f'InternalPromptNeedle\n\n{HEAD_REQUEST}\n\nOriginalRequestNeedle')
    event = _event(db, 1, 'user_intent', payload)
    db.commit()
    searcher = _searcher(cfg)
    assert [(hit.message_id, hit.snippet, hit.clipped)
            for hit in searcher.search('OriginalRequestNeedle').hits] == [
                (event.envelope['eventId'], 'OriginalRequestNeedle', False)]
    assert not searcher.search('InternalPromptNeedle').hits
    assert not searcher.search('preview').hits


def test_missing_blob_is_reported_instead_of_indexing_preview(store):
    cfg, root, db = store
    path, payload = _blob(root, 'OriginalRequestNeedle')
    _event(db, 1, 'user_intent', payload)
    db.commit()
    path.unlink()
    with pytest.raises(OSError):
        _searcher(cfg).search('preview')


def test_search_matches_the_history_fold_and_sidebar_title(store):
    cfg, _, db = store

    def message(seq, *texts, **identity):
        return _event(db, seq, 'model_message', {
            'blocks': [{'kind': 'text', 'text': text} for text in texts]}, **identity)

    sid = 'session:fixture'
    events = [message(1, 'anchor superseded'), message(2, 'anchor ', 'final'),
              message(3, '', ''), message(4, 'anchor another', turn='turn:2')]
    message(1, 'anchor hidden branch', branch='branch:other')
    db.commit()
    harness_sessions.note_session(cfg, sid, title='自定义标题')
    history = harness_sessions._transcript_turns(None, events)
    expected = sorted(turn.assistant_text for turn in history)
    assert expected == ['anchor another', 'anchor final']
    report = _searcher(cfg).search('anchor')
    assert report.total_matches == len(expected)
    assert sorted(hit.snippet for hit in report.hits) == expected
    assert {hit.session_title for hit in report.hits} == {'自定义标题'}
    assert {hit.message_id for hit in report.hits} == {
        events[1].envelope['eventId'], events[-1].envelope['eventId']}
    print(f'fold: {len(expected)} assistant messages, {expected!r}')


def test_many_harness_sessions_share_the_lru_and_cancel_before_later_reads(store, monkeypatch):
    cfg, root, db = store
    count, per_session = 8, 4
    for i in range(count):
        for seq in range(1, per_session + 1):
            _, payload = _blob(root, 'Needle ' + 'x' * 600 + f' {i}/{seq}')
            _event(db, seq, 'user_intent', payload, sid=f'session:{i}', turn=f'turn:{seq}')
    db.commit()
    monkeypatch.setattr(ss, 'CACHE_MAX_CHARS', 5000)
    monkeypatch.setattr(ss, 'CACHE_MAX_SESSIONS', 3)
    monkeypatch.setattr(ss, 'CACHE_MAX_MESSAGES', 12)
    monkeypatch.setattr(ss, 'CANCEL_CHECK_EVERY', 1)
    read_count = 0
    original = Path.open

    def count_blob(path, *args, **kwargs):
        nonlocal read_count
        if path.parent.parent.name == 'sha256':
            read_count += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', count_blob)
    searcher = _searcher(cfg)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ss.SearchCancelled):
        searcher.search('Needle', cancel=cancel)
    assert read_count == 0
    cancel.clear()
    with pytest.raises(ss.SearchCancelled):
        searcher.search('Needle', cancel=cancel, on_message=lambda _: cancel.set())
    assert 0 < read_count <= per_session
    print(f'cancel: 0 reads before scan, {read_count} reads at first match callback')
    report = searcher.search('Needle')
    stats = searcher.stats()
    assert (report.total_matches, report.scanned_sessions, report.scanned_messages) == (32, 8, 32)
    assert 0 < stats['sessions'] <= stats['limit_sessions']
    assert 0 < stats['messages'] <= stats['limit_messages']
    assert 0 < stats['chars'] <= stats['limit_chars']
    print('cache:', {k: stats[k] for k in ('sessions', 'messages', 'chars')})


def test_search_reads_body_from_a_real_store_copy(tmp_path):
    source = Path(__file__).resolve().parents[1] / (
        '.scratch/goal-fullchain/20261202-091507/runtime/harness-store')
    if not (source / 'harness.sqlite3').is_file():
        pytest.skip('local review store is not present on this machine')
    cfg = Config(base=tmp_path)
    cfg.set('assistant_harness_engine', harness_session.ENGINE_STDIO)
    root = harness_session.harness_root(cfg)
    root.mkdir(parents=True)
    for name in ('harness.sqlite3', 'harness.sqlite3-wal'):
        path = source / name
        if path.is_file():
            shutil.copy2(path, root / name)
    shutil.copytree(source / 'blobs', root / 'blobs')
    from pet.harness_client import HarnessClient
    from tests.test_harness_client_support import child_env, write_script

    # 这份夹具是 2026-12-02 的真实抓取；harness 默认只保留 7 天事件，按今天的日期
    # 打开会在启动时把整份历史清掉（事件行连同正文一起消失）。用例显式声明一个
    # 覆盖夹具年龄的窗口：产品的 7 天口径不动，只是这次打开要读一份更老的真实库。
    with closing(sqlite3.connect(root / 'harness.sqlite3')) as db:
        oldest = db.execute('SELECT MIN(recorded_at) FROM events').fetchone()[0]
    retention_seconds = 7 * 24 * 3600
    if oldest:
        recorded = datetime.fromisoformat(str(oldest).replace('Z', '+00:00'))
        age = int((datetime.now(timezone.utc) - recorded).total_seconds())
        retention_seconds = max(retention_seconds, age + 24 * 3600)
    with HarnessClient.open_stdio(
            str(root), env=child_env(tmp_path), script=str(write_script(tmp_path, [])),
            extra_args=['--test-tools', '--test-retention-seconds', str(retention_seconds)]):
        pass
    with closing(sqlite3.connect(root / 'harness.sqlite3')) as db:
        events = [json.loads(raw) for (raw,) in db.execute(
            "SELECT envelope FROM events WHERE category='user_intent'")]
    for event in events:
        payload = event['payload']
        digest = content_ref_digest(payload).removeprefix('sha256:')
        body = (root / 'blobs' / 'sha256' / digest[:2] / digest).read_bytes().decode()
        original = harness_sessions._split_request(body)
        preview = content_ref_preview(payload)
        probes = re.findall(r'[A-Za-z][A-Za-z0-9_-]{5,}', original[:1000])
        probe = next((part for part in probes if part.lower() not in preview.lower()), '')
        if probe:
            report = _searcher(cfg).search(probe)
            assert any(hit.message_id == event['eventId'] and hit.role == 'user'
                       and hit.exact_phrase for hit in report.hits)
            print(f'real store: {len(events)} user intents, blob-only match verified')
            break
    else:
        pytest.fail('review store contains no searchable probe beyond its preview')
