"""Benchmark projection replay and ready-to-scroll session open without model calls."""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import sys
import tempfile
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


def open_once(app, home, root, size, *, counters=None):
    from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer
    from PySide6.QtWidgets import QAbstractSlider

    from pet.assistant import harness_sessions
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config

    session_id = f'session:bench-{size}'
    config = Config(base=home / 'product')
    config.set('assistant_harness_engine', 'stdio')
    config.set('assistant_harness_root', str(root))
    config.set('chat_agent_write_root', str(home))
    config.set('assistant_harness_script', str(home / 'provider.json'))
    config.set('assistant_harness_args', ['--retention-events', str(max(100_000, size))])
    harness_sessions.note_session(config, session_id, title='bench')
    initial = time.perf_counter_ns() if counters is None else 0
    panel = AssistantPanel(config)
    client = None
    try:
        panel.resize(1100, 800)
        panel.show()
        app.processEvents()
        lane = panel._harness_lane
        client = lane.assistant().client()
        projection = client.projection(lane.assistant().identity(session_id))
        require(projection.high_watermark == 0, 'L2 opened before start')
        original_bubbles = len(panel._bubbles)
        loop = QEventLoop()
        pin = panel._scroll_pin_timer._timer
        expired = QTimer()
        expired.setSingleShot(True)
        expired.timeout.connect(loop.quit)
        pin.timeout.connect(loop.quit)
        require(client.hello.limits['retentionEvents'] >= size, 'retention would prune the fixture')
        if counters is None:
            sync_start = time.perf_counter_ns()
        else:
            methods, wire = counters
            before = methods.copy(), wire['received']
        panel.select_session(session_id)
        if pin.isActive():
            expired.start(2_000)
            loop.exec()
            require(expired.isActive(), 'L2 did not complete the queued scroll/layout turn')
            expired.stop()
        app.processEvents()
        if counters is None:
            stop = time.perf_counter_ns()
        else:
            during = dict(methods - before[0]), wire['received'] - before[1]
            whole = dict(methods), wire['received']
        require(projection.high_watermark == size and not projection.needs_resync,
                f'L2 read sequence {projection.high_watermark}/{size}: {panel.state_text()}')
        require(len(lane.history) == 1 and lane.history[-1].user_text == body(size // 4, '提问')
                and lane.history[-1].assistant_text == body(size // 4, '回答'), 'L2 transcript mismatch')
        require(len(panel._bubbles) == original_bubbles + 2 and panel._bubbles[-1].isVisible()
                and panel.input_enabled(), 'L2 history/composer is not visible and enabled')
        bar = panel.conversation.verticalScrollBar()
        previous = bar.value()
        require(bar.maximum() > bar.minimum(), 'L2 history has no scroll range')
        action = (QAbstractSlider.SliderAction.SliderSingleStepSub if previous > bar.minimum()
                  else QAbstractSlider.SliderAction.SliderSingleStepAdd)
        bar.triggerAction(action)
        require(bar.value() != previous, 'L2 history did not respond to scroll')
        if counters is None:
            return (sync_start - initial) / 1e6, (stop - sync_start) / 1e6
        require(during[0].get('session.attach', 0) > 0 and during[0].get('blob.read', 0) > 0,
                'L2 count missed session history or the user blob')
        return {'open_rpc': during[0], 'open_wire_B': during[1],
                'whole_rpc': whole[0], 'whole_wire_B': whole[1]}
    finally:
        panel._harness_lane.close()
        if client is not None:
            client.close()
            require(client.transport.returncode is not None, 'benchmark child process did not exit')
        panel.hide()
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def measure(binary, sizes, repeats):
    from PySide6 import __version__ as qt_version
    from PySide6.QtWidgets import QApplication

    from pet.harness_client import HarnessClient

    app = QApplication([])
    home = Path(os.environ['HOME'])
    (home / 'provider.json').write_bytes(encoded({
        'providerId': 'provider:scripted', 'modelId': 'model:bench', 'turns': [],
        'limits': {'contextWindow': 131072, 'maxOutputTokens': 8192},
    }))
    print(json.dumps({'platform': platform.platform(), 'python': sys.version.split()[0],
                      'qt': qt_version, 'sqlite': sqlite3.sqlite_version, 'binary': str(binary),
                      'samples': repeats}, ensure_ascii=False), flush=True)
    for size in sizes:
        frames = list(events(size))
        next_event = next(events(size, next_turn=True))
        l1 = projection_bench(frames, next_event, repeats)
        print(json.dumps({'N': size, 'L1': l1}), flush=True)
        root = home / f'store-{size}'
        with HarnessClient.open_stdio(str(root), binary=str(binary), workspace=str(home)):
            pass
        seed_store(root, frames)
        del frames
        starts, opens = [], []
        for _ in range(repeats):
            gc.collect()
            setup_ms, open_ms = open_once(app, home, root, size)
            starts.append(setup_ms)
            opens.append(open_ms)
        methods, wire, patch_stdio = count_stdio()
        with patch_stdio:
            counts = open_once(app, home, root, size, counters=(methods, wire))
        print(json.dumps({'N': size, 'L2': {'setup_ms': stats(starts), 'open_ms': stats(opens),
                                            'whole_ms': stats([a + b for a, b in zip(starts, opens, strict=True)]),
                                            **counts}}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path)
    parser.add_argument('--sizes', nargs='+', type=int, default=SIZES)
    parser.add_argument('--repeats', type=int, default=7)
    args = parser.parse_args()
    if args.repeats < 5 or any(n < 4 or n % 4 for n in args.sizes):
        parser.error('need at least five repeats and positive sizes divisible by four')
    binary = args.binary or next((p for kind in ('debug', 'release')
                                  if (p := TARGET / kind / 'pet-harness.exe').is_file()), None)
    if not binary or not binary.is_file():
        parser.error('missing prebuilt pet-harness; provide --binary')
    binary = binary.resolve()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO))
    keep = ('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATH', 'PATHEXT', 'SYSTEMDRIVE', 'NUMBER_OF_PROCESSORS')
    env = {key: os.environ[key] for key in keep if key in os.environ}
    with tempfile.TemporaryDirectory(prefix='pet-open-') as folder:
        env.update(dict.fromkeys(('APPDATA', 'LOCALAPPDATA', 'HOME', 'USERPROFILE', 'TEMP', 'TMP'), folder))
        env.update(PET_HARNESS_BIN=str(binary), QT_QPA_PLATFORM='offscreen', PYTHONDONTWRITEBYTECODE='1')
        previous = os.getcwd()
        os.chdir(folder)
        try:
            with patch.dict(os.environ, env, clear=True):
                measure(binary, args.sizes, args.repeats)
        finally:
            gc.collect()
            os.chdir(previous)


if __name__ == '__main__':
    main()
