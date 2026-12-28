"""Benchmark projection replay and ready-to-scroll session open without model calls."""
from __future__ import annotations

import gc
import hashlib
import json
import math
import sqlite3
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
TARGET = Path('D:/dsh-pet-4.5/worktrees/harness-4.5/target')
SIZES = (2_000, 10_000, 50_000)
PROFILE = 'profile:local'
BACKEND = 'backend:local-harness'
BRANCH = 'branch:main'
STAMP = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
CATEGORIES = ('user_intent', 'model_message', 'delivery', 'turn_terminal')
READ_METHODS = {'hello', 'ping', 'session.list', 'session.attach', 'event.fetch', 'blob.read',
                'background.list', 'session.detach', 'config.get', 'runtime.describe'}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def sha(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def body(index, role):
    return (f'合成历史 {index:06d} · {role}\n' + '这是固定大小的历史正文，用来测量会话读回。\n' * 12).strip()


def blob_ref(text):
    data = text.encode()
    digest = sha(data)
    return {'blobId': 'blob:' + digest, 'digest': digest, 'totalBytes': len(data),
            'preview': text[:80], 'durability': 'fsynced', 'reachable': True}


def events(size, *, next_turn=False):
    session = f'session:bench-{size}'
    first = size // 4 + 1 if next_turn else 1
    last = size // 4 + int(next_turn)
    for i in range(first, last + 1):
        key = f'{size}-{i:06d}'
        turn, request = f'turn:{key}', f'request:{key}'
        question, answer = body(i, '提问'), body(i, '回答')
        qref, aref = blob_ref(question), blob_ref(answer)
        payloads = (
            {'submissionId': f'submission:{key}', 'acceptanceReceiptRef': f'receipt:{key}',
             'intentKind': 'user_message', 'sourceKind': 'ui', 'payloadDigest': sha(encoded({'text': question})),
             'canonicalizationVersion': 'g1-cjson-v1', 'contentRef': qref},
            {'requestId': request, 'providerId': 'provider:scripted', 'modelId': 'model:bench',
             'finishReason': 'stop', 'blocks': [{'kind': 'text', 'text': answer}]},
            {'deliveryId': f'delivery:{key}', 'contentRef': aref, 'contentDigest': aref['digest'],
             'partial': False, 'verificationId': None},
            {'turnId': turn, 'terminalState': 'delivered_unverified', 'verificationId': None,
             'reasonCodes': [{'code': 'delivered_without_criteria'}],
             'quiescence': {'cancelRequested': False, 'logicalResultSettled': True,
                            'executionQuiescent': True, 'sideEffectUnknown': False}},
        )
        for j, (category, payload) in enumerate(zip(CATEGORIES, payloads, strict=True), start=1):
            seq = (i - 1) * 4 + j
            identity = {'profileId': PROFILE, 'backendId': BACKEND, 'sessionId': session,
                        'branchId': BRANCH, 'instanceId': 'instance:bench-seed',
                        'instanceEpoch': 1, 'turnId': turn}
            if category == 'model_message':
                identity['requestId'] = request
            yield {'eventId': f'event:{key}-{j}', 'schemaVersion': 'g1-events-v1',
                   'category': category, 'identity': identity, 'sequence': seq, 'recordedAt': STAMP,
                   'watermark': {'stage': 'durable', 'durableAt': STAMP, 'publishedAt': None,
                                 'durableCommit': {'transactionId': f'tx:{key}-{j}',
                                                   'storeKind': 'sqlite-wal', 'synchronous': 'FULL',
                                                   'fsyncScope': 'process_kill'}}, 'payload': payload}


def deep_size(*roots):
    seen, stack, size = set(), list(roots), 0
    while stack:
        obj = stack.pop()
        key = id(obj)
        if key in seen:
            continue
        seen.add(key)
        size += sys.getsizeof(obj)
        if isinstance(obj, dict):
            stack.extend(obj.keys())
            stack.extend(obj.values())
        elif isinstance(obj, (tuple, list, set, frozenset)):
            stack.extend(obj)
        elif hasattr(obj, '__dict__'):
            stack.append(vars(obj))
        elif hasattr(obj, '__self__'):
            stack.append(obj.__self__)
    return size


def stats(samples):
    ordered = sorted(samples)
    return {'p50': statistics.median(samples), 'p95': ordered[math.ceil(.95 * len(ordered)) - 1],
            'samples': samples}


def projection_bench(frames, next_event, repeats):
    from pet.assistant.harness_projection import HarnessProjection

    full, append, appended_view = [], [], []
    for _ in range(repeats):
        gc.collect()
        start = time.perf_counter_ns()
        view = HarnessProjection()
        for frame in frames:
            view.apply(frame)
        snapshot = view.snapshot()
        full.append((time.perf_counter_ns() - start) / 1e6)
        require(snapshot.body == body(len(frames) // 4, '回答') and snapshot.is_terminal
                and view.projection.applied_sequence == len(frames), 'L1 replay lost history')
        start = time.perf_counter_ns()
        view.apply(next_event)
        middle = time.perf_counter_ns()
        after = view.snapshot()
        stop = time.perf_counter_ns()
        append.append((middle - start) / 1e3)
        appended_view.append((stop - start) / 1e3)
        require(view.projection.applied_sequence == len(frames) + 1 and not after.is_terminal,
                'L1 append not applied')
    retained = HarnessProjection()
    for frame in frames:
        retained.apply(frame)
    return {'rebuild_ms': stats(full), 'append_us': stats(append),
            'append_and_snapshot_us': stats(appended_view),
            'retained_B': deep_size(retained, retained.snapshot()),
            'retained_events': len(retained.projection.events)}


def seed_store(root, frames):
    def rows():
        for frame in frames:
            identity, payload = frame['identity'], frame['payload']
            category, seq = frame['category'], frame['sequence']
            if category in ('user_intent', 'delivery'):
                ref = payload['contentRef']
                hex_digest = ref['digest'][7:]
                path = root / 'blobs' / 'sha256' / hex_digest[:2] / hex_digest
                path.parent.mkdir(exist_ok=True, parents=True)
                text = body((seq - 1) // 4 + 1, '提问' if category == 'user_intent' else '回答')
                if not path.exists():
                    path.write_bytes(text.encode())
            raw = encoded(frame)
            yield (identity['sessionId'], identity['branchId'], seq, frame['eventId'], category,
                   identity['turnId'], STAMP, STAMP, STAMP,
                   frame['watermark']['durableCommit']['transactionId'], raw.decode(), sha(raw))

    from contextlib import closing

    with closing(sqlite3.connect(root / 'harness.sqlite3')) as db, db:
        db.execute('PRAGMA synchronous=FULL')
        db.executemany('INSERT INTO events (session_id,branch_id,sequence,event_id,category,turn_id,'
                       'recorded_at,durable_at,published_at,transaction_id,envelope,row_digest) '
                       'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', rows())
        db.executemany('INSERT INTO turns (turn_id,session_id,branch_id,started_at,terminal_state,'
                       'terminal_event_id,terminal_at) VALUES (?,?,?,?,?,?,?)',
                       ((f['identity']['turnId'], f['identity']['sessionId'], f['identity']['branchId'], STAMP,
                         f['payload']['terminalState'], f['eventId'], STAMP) for f in frames
                        if f['category'] == 'turn_terminal'))
        require(db.execute('SELECT COUNT(*) FROM events').fetchone()[0] == len(frames), 'seed miscount')


def count_stdio():
    from pet.harness_client.transport import StdioTransport

    methods, wire = Counter(), Counter()
    raw_read, raw_write = StdioTransport.read_available, StdioTransport.write

    def read(self, size):
        data = raw_read(self, size)
        wire['received'] += len(data)
        return data

    def write(self, data):
        method = json.loads(data)['method']
        require(method in READ_METHODS, f'Unexpected RPC during count run: {method}')
        methods[method] += 1
        return raw_write(self, data)

    return methods, wire, patch.multiple(StdioTransport, read_available=read, write=write)
