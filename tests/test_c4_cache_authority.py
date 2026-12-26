import contextlib
import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace

import pytest

from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import (
    child_env, drain_until, harness_binary, isolated, make_identity, wait_until, write_script,
)
from tests.test_harness_digest_wire_history import provider  # noqa: F401


@pytest.fixture
def native(tmp_path):
    fixture = os.environ.get('C4_BACKSCAN_FIXTURE')
    if not fixture or not harness_binary():
        pytest.skip('requires native 100-source fixture and fixed Harness')
    root = tmp_path / 'store'
    copytree(Path(fixture), root)
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(root), env=child_env(tmp_path), script=str(write_script(tmp_path, [{'text': 'ok'}] * 2)),
            approval='allow', extra_args=['--workspace-id', 'workspace:c4', '--test-tools',
                                          '--test-retention-seconds', '5184000']) as client:
        yield client, make_identity('session:c4-benchmark'), root


def test_cold_key_beyond_head_uses_authorized_original(native, caplog):
    client, identity, root = native
    head, cursor, _ = harness_digest._references(client, identity, paged=True)
    older, _, _ = harness_digest._references(client, identity, before=cursor, paged=True)
    ref = older[-1]
    assert ref not in head
    assert not harness_digest._tier_store(client, identity).path.exists()
    original = client.read_blob_bytes(ref.digest).decode('utf-8')
    assert harness_digest.read_original(client, identity, ref.key) == original
    assert harness_digest.read_original(client, make_identity('session:other'), ref.key) is None
    assert harness_digest.read_original(client, identity, 'event:no-such-key') is None
    digest = ref.digest.split(':')[1]
    (root / 'blobs' / 'sha256' / digest[:2] / digest).write_bytes(b'x' * ref.size)
    assert harness_digest.read_original(client, identity, ref.key) is None
    assert 'C4 original unavailable' in caplog.text


def test_current_attachment_suffix_is_not_original(native):
    client, identity, _ = native
    client.attach(identity)
    raw = '  半𐐀🙂\n全角引号「测试」  '
    ctx = harness_context.build({}, user_text=raw, original_user_text=raw,
                                files_text='ATTACHED_ONLY_食')
    assert 'ATTACHED_ONLY_食' in ctx.user
    client.submit(Submission(identity, 'submission:c4-native-unicode', harness_context.payload_for(ctx)))
    client.wait_for_terminal(identity, timeout=40)
    refs, _, _ = harness_digest._references(client, identity, paged=True)
    assert harness_digest.read_original(client, identity, refs[0].key) == raw
    assert 'ATTACHED_ONLY_食' not in harness_digest.render(client, identity)


@pytest.mark.parametrize('damage', ['text', 'key', 'digest', 'syntax'])
def test_cache_damage_never_reaches_assembled_payload(native, caplog, damage):
    client, identity, _ = native

    class Adapter:
        def client(self):
            return client

        def identity(self, _):
            return identity

    context = harness_context.build({}, user_text='检查🙂', files_text='本轮附件')
    initial = harness_digest.render(client, identity)
    assert initial
    store = harness_digest._tier_store(client, identity)
    saved = json.loads(store.path.read_bytes())
    key, row = max(saved['rows'].items(), key=lambda item: item[1]['sequence'])
    if damage == 'text':
        row['text'] = 'FABRICATED_中🙂'
    elif damage == 'key':
        saved['rows']['event:forged-row'] = saved['rows'].pop(key)
    elif damage == 'digest':
        row['digest'] = 'sha256:' + '0' * 64
    store.path.write_text('{invalid' if damage == 'syntax' else json.dumps(saved), encoding='utf-8')
    caplog.clear()
    updated = harness_context.with_history_memory(context, {}, Adapter(), identity.session_id)
    payload = harness_context.payload_for(updated)
    history = payload['context']['history']
    assert '近期纪要' in history
    assert 'FABRICATED_中🙂' not in history and 'event:forged-row' not in history
    assert 'C4 derived cache rejected' in caplog.text
    assert '本轮附件' in payload['context']['user']
    assert '本轮附件' not in history


def test_dense_day_updates_preserve_seen_older_scales_and_finish_scan(native, monkeypatch):
    client, identity, _ = native
    head, _, authority = harness_digest._references(client, identity, paged=True)
    oldest = head[-3:]
    week = replace(oldest[1], sequence=2, at=head[0].at - timedelta(days=9))
    month = replace(oldest[2], sequence=1, at=head[0].at - timedelta(days=35))
    days = [replace(head[0], key=f'event:day-{i}', sequence=i,
                    at=head[0].at + timedelta(microseconds=i)) for i in range(3, 137)]
    records = [month, week]
    reads = []
    rpc = client.call

    def reference_rpc(method, params, **kwargs):
        if method != 'history.memorySources':
            return rpc(method, params, **kwargs)
        if params.get('eventId') is not None:
            found = next((ref for ref in records if ref.key == params['eventId']), None)
            sources = [] if found is None else [{
                'eventId': found.key, 'sequence': found.sequence,
                'sourceBranch': found.source_branch, 'recordedAt': found.at.isoformat(),
                'userTextRef': {'digest': found.digest, 'totalBytes': found.size}}]
            return {'kind': 'historyMemorySources', 'authority': authority,
                    'nextBeforeSequence': None, 'maxSources': harness_digest.PAGE_REQUEST,
                    'sources': sources}
        upper = params.get('beforeSequence', float('inf'))
        found = [ref for ref in reversed(records) if ref.sequence < upper]
        page = found[:params['maxSources']]
        return {'kind': 'historyMemorySources', 'authority': authority,
                'nextBeforeSequence': page[-1].sequence if len(page) < len(found) else None,
                'sources': [{'eventId': ref.key, 'sequence': ref.sequence, 'sourceBranch': ref.source_branch,
                             'recordedAt': ref.at.isoformat(),
                             'userTextRef': {'digest': ref.digest, 'totalBytes': ref.size}} for ref in page]}

    def original(_client, ref, **_kwargs):
        reads.append(ref.key)
        # Day records share one authoritative digest and the same body.
        return {month.key: '月度🙂', week.key: '每周𐐀'}.get(ref.key, '当天')

    monkeypatch.setattr(client, 'call', reference_rpc)
    monkeypatch.setattr(harness_digest, '_original', original)
    first = harness_digest.render(client, identity)
    assert week.key in first and month.key in first
    for day in days:
        records.append(day)
        result = harness_digest.render(client, identity)
    assert week.key in result and month.key in result
    _, state = harness_digest._tier_store(client, identity).load(harness_digest._cache_boundary(authority))
    assert len(state['rows']) <= harness_digest.MAX_RECORDED
    assert state['next'] == 1
    reads.clear()
    for _ in range(3):
        assert harness_digest.render(client, identity) == result
    assert reads == [days[-1].key, week.key, month.key] * 3


def test_retained_excerpt_survives_reopen_but_cannot_read_original(tmp_path):
    root = tmp_path / 'store'
    identity = make_identity('session:c4-signed-retention')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 2)
    raw = '过留存只剩摘录🙂'

    def open_store():
        return HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script), approval='allow',
                                        extra_args=['--workspace-id', 'workspace:c4', '--retention-events', '8'])

    with isolated(tmp_path):
        with open_store() as client:
            client.attach(identity)
            after = 0
            for index, text in enumerate((raw, '近期原文𐐀')):
                ctx = harness_context.build({}, user_text=text, original_user_text=text)
                client.submit(Submission(identity, f'submission:c4-signed-retention-{index}',
                                         harness_context.payload_for(ctx)))
                events = drain_until(client, lambda e: getattr(e, 'category', '') == 'turn_terminal'
                                     and e.envelope['sequence'] > after, timeout=40)
                after = events[-1].envelope['sequence']
                if index == 0:
                    ref = next(e for e in events if getattr(e, 'category', '') == 'user_intent')
                    key = ref.envelope['eventId']
                    assert raw in harness_digest.render(client, identity)
            wait_until(lambda: harness_digest.read_original(client, identity, key) is None, timeout=15)
        with open_store() as client:
            block = harness_digest.render(client, identity)
            assert raw in block and '"sourceState":"past-retention"' in block
            assert harness_digest.read_original(client, identity, key) is None
            store = harness_digest._tier_store(client, identity)
            saved = json.loads(store.path.read_bytes())
            saved['rows'][key]['text'] = '伪造过留存原文'
            store.path.write_text(json.dumps(saved), encoding='utf-8')
            fresh = harness_digest.render(client, identity)
            assert '近期原文' in fresh
            assert raw not in fresh and '伪造过留存原文' not in fresh


def test_selected_beyond_head_checks_original_bytes_even_with_valid_cache(native, monkeypatch, caplog):
    client, identity, root = native
    head, cursor, _ = harness_digest._references(client, identity, paged=True)
    older, _, _ = harness_digest._references(client, identity, before=cursor, paged=True)
    old = older[0]
    background = '\n'.join(client.read_blob_bytes(ref.digest).decode() for ref in head)
    assert harness_digest.render(client, identity)
    for _ in range(6):
        block = harness_digest.render(client, identity, background=background)
        if old.key in block:
            break
    assert old.key in block
    store = harness_digest._tier_store(client, identity)
    before = json.loads(store.path.read_bytes())
    assert before['next'] > 1, 'the fixture must still have older sources to scan'
    digest = old.digest.split(':')[1]
    (root / 'blobs' / 'sha256' / digest[:2] / digest).write_bytes(b'X' * old.size)
    rpc = client.call
    reviewed = []

    def trace(method, params, **kwargs):
        if method == 'history.memorySources' and params.get('eventId') is not None:
            reviewed.append(params['eventId'])
        return rpc(method, params, **kwargs)

    monkeypatch.setattr(client, 'call', trace)
    caplog.clear()
    block = harness_digest.render(client, identity, background=background)
    assert old.key not in {row.get('key') for row in _block_rows(block)}
    assert old.key in reviewed  # 权威点查真的跑过
    # 原文被改坏后，权威自己读出字节不符，并在 `authority.rejectedSources` 里永久点名这一来源。
    # 18j 起 P 的处置是：删掉这条缓存行、同轮重新发布其余候选——不再断言缓存逐字节不变。
    # `next` 是回扫更早来源的 beforeSequence：69→45 是继续向前扫，不是把游标倒退。
    stored = json.loads(store.path.read_bytes())
    assert old.key not in stored['rows'], 'the refused candidate leaves the durable cache'
    remaining = {key: row for key, row in before['rows'].items() if key != old.key}
    assert {key: stored['rows'].get(key) for key in remaining} == remaining, 'other rows stay as they were'
    assert 1 <= stored['next'] <= before['next'], 'the cursor never moves to a later page'
    assert stored['next'] < before['next'], 'no outstanding row sits at the old cursor, so the scan advances'
    assert 'permanently refused by the authority' in caplog.text
    assert 'selected source is not listed by the authority' not in caplog.text
    assert 'selected original has no current source proof' not in caplog.text
    assert harness_digest._source(client, identity, old.key)[0] is None
    assert old.key not in {ref.key for ref in harness_digest._references(
        client, identity, before=cursor, paged=True)[0]}
    reviewed.clear()
    for _ in range(2):
        harness_digest.render(client, identity, background=background)
    assert old.key not in reviewed, 'a dropped candidate is never point-checked again'
    assert old.key not in json.loads(store.path.read_bytes())['rows']


# ------------------------------------------- 缓存完整性 / 旧缓存升级（18d，A 方案）

OLD_MARK = 'OLD_MARK_过留存摘录🙂'
FRESH_MARK = 'FRESH_MARK_在册摘录𐐀'
# 真实 user_intent 会被 H 作为普通对话消息重放；派生块的摘录若与它逐字相同，H 会按"相同用户消息"
# 去重（pet-loop/src/runner/application.rs::review）。原文超过 96 字时摘录带省略号，天然不同于原文。
# 18i 之后，仍在普通历史里的来源即使摘录与原文不同也会被扣下（Allow→Unavailable）；要看真实
# POST 的用例必须让来源真的过留存（`through='fresh'` / `retired=True`），块里才会有 past-retention 行。
OLD_TEXT = OLD_MARK + '｜原文比摘录长，服务端才不会把它与派生块里的同一行去重。' * 4
FRESH_TEXT = FRESH_MARK + '｜在册原文同样比摘录长，避免按相同用户消息去重。' * 4
LEGACY_A = 'LEGACY_MARK_A_旧缓存正文🙂'
LEGACY_B = 'LEGACY_MARK_B_旧缓存正文𐐀'
MONTH_KEY = 'event:fixture-0'
WEEK_KEY = 'event:fixture-1'
MONTH_MARK = 'MONTH_RARE_FERN_613'
WEEK_MARK = 'WEEK_RARE_BRASS_704'
PROVIDER_ARGS = ('--provider', 'openai', '--model', 'fixture', '--auth-mode', 'none',
                 '--context-window', '131072', '--max-output-tokens', '4096')


class _Adapter:
    """`harness_context` 需要的最小宿主：一个 client 加一条身份。"""

    def __init__(self, client, identity):
        self._client = client
        self._identity = identity

    def client(self):
        return self._client

    def identity(self, _session_id):
        return self._identity


def _client_args(*, provider_url=None, retention=None, events=None):
    args = ['--workspace-id', 'workspace:c4']
    if provider_url is not None:
        args += ['--base-url', provider_url, *PROVIDER_ARGS]
    if retention is not None:
        args += ['--test-tools', '--test-retention-seconds', str(retention)]
    if events is not None:
        args += ['--retention-events', str(events)]
    return args


def _open(tmp_path, *, provider_url=None, events=None, turns=1):
    """Open the same store for one window; no window may outlive its `with`."""
    script = None if provider_url is not None else str(
        write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * max(1, turns)))
    return HarnessClient.open_stdio(
        str(tmp_path / 'store'), env=child_env(tmp_path), script=script, approval='allow',
        extra_args=_client_args(provider_url=provider_url, events=events))


def _keep_from(root, identity, sequence):
    """`--retention-events` 的计数口径：`sequence` 及其后还该留下几条已发布事件。"""
    uri = (Path(root) / 'harness.sqlite3').as_uri() + '?mode=ro'
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        count = db.execute(
            'SELECT COUNT(*) FROM events WHERE session_id=? AND branch_id=? AND sequence>=? '
            'AND published_at IS NOT NULL',
            (identity.session_id, identity.branch_id, sequence)).fetchone()[0]
    assert count >= 1, (sequence, count)
    return count


def _authority(client, identity):
    return harness_digest._references(client, identity, paged=True)[2]


def _head(client, identity):
    return {ref.key: ref for ref in harness_digest._references(client, identity, paged=True)[0]}


def _store(client, identity):
    store = harness_digest._tier_store(client, identity)
    assert store is not None
    return store


def _saved(client, identity):
    """盘上已发布的候选文档（副本，测试可以改）。"""
    _, saved = _store(client, identity).load(harness_digest._cache_boundary(_authority(client, identity)))
    return json.loads(json.dumps(saved))


def _rows(client, identity):
    return _saved(client, identity).get('rows', {})


def _publish(client, identity, rows, next_sequence):
    """用 store 自己的签名入口写一份缓存文档（不伪造本地完整性凭证）。"""
    authority = _authority(client, identity)
    store = _store(client, identity)
    boundary = harness_digest._cache_boundary(authority)
    document = {'next': next_sequence, 'rows': rows, 'retention': authority.get('retention')}
    generation, _ = store.load(boundary)
    assert store.publish(generation, boundary, document)
    return store


def _floor(client, identity):
    return dict(_authority(client, identity).get('retention') or []).get(identity.branch_id, 0)


def _send(client, identity, label, index, text, after, *, with_block=False):
    """跑一个真实回合；`with_block` 时载荷里带本轮派生块。返回 (user_intent 键, 终止序号)。"""
    context = harness_context.build({}, user_text=text, original_user_text=text)
    if with_block:
        context = harness_context.with_history_memory(
            context, {'chat_memory_enabled': True}, _Adapter(client, identity), identity.session_id)
    client.submit(Submission(identity, f'submission:c4-cache-{label}-{index}',
                             harness_context.payload_for(context)))
    events = drain_until(client, lambda e: getattr(e, 'category', '') == 'turn_terminal'
                         and e.envelope['sequence'] > after, timeout=40)
    key = next(e for e in events if getattr(e, 'category', '') == 'user_intent').envelope['eventId']
    return key, events[-1].envelope['sequence']


C4_TAG = '[c4-excerpts-v1]'


def _block_rows(block):
    """派生块里的实际行；普通对话消息不算——它们可能带着同一段正文。"""
    text = str(block)
    marker = text.find(C4_TAG)
    if marker < 0:
        return []
    try:
        rows, _ = json.JSONDecoder().raw_decode(text[marker + len(C4_TAG):])
    except ValueError:
        return []
    return rows if isinstance(rows, list) else []


def _sent_block_rows(requests, count=3):
    """最近几帧真实 provider 请求里派生块的实际行（key / text / sourceState）。"""
    return [row for frame in requests[-count:] for message in frame['messages']
            for row in _block_rows(message.get('content', ''))]


def _frame_text(frame):
    return '\n'.join(str(message.get('content', '')) for message in frame['messages'])


@contextlib.contextmanager
def _live_store(tmp_path, texts=(LEGACY_A, LEGACY_B), *, provider_url=None, retired=False):
    """两条都在册的普通 store：缓存里两条都是 original，且都带真实凭证。

    `retired=True` 在缓存落盘后用产品自己的留存清理把这批来源送出普通历史；块里的行
    因此是真实的 `past-retention`，不再被 18i 的"来源已在普通历史"去重扣下。
    """
    root = tmp_path / 'store'
    identity = make_identity('session:c4-cache-live')
    with isolated(tmp_path):
        with HarnessClient.open_stdio(
                str(root), env=child_env(tmp_path),
                script=None if provider_url is not None else str(
                    write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * len(texts))),
                approval='allow', extra_args=_client_args(provider_url=provider_url)) as client:
            client.attach(identity)
            keys = []
            after = 0
            for index, text in enumerate(texts):
                key, after = _send(client, identity, 'live', index, text, after)
                keys.append(key)
            assert harness_digest.render(client, identity)
            if not retired:
                yield client, identity, keys
                return
            newest = max(_rows(client, identity)[key]['sequence'] for key in keys)
        count = _keep_from(root, identity, newest + 1)
        with _open(tmp_path, provider_url=provider_url, events=count):
            pass  # the product's own retention pass runs on open; no new source is added
        with _open(tmp_path, provider_url=provider_url, turns=2) as client:
            client.attach_recent(identity, limit_events=8)
            assert _floor(client, identity) >= newest
            assert all(harness_digest.read_original(client, identity, key) is None for key in keys)
            yield client, identity, keys


@contextlib.contextmanager
def _retired_excerpt(tmp_path, *, provider_url=None, through='old'):
    """两轮：先把今日原文缓存在册，再让权威把较早那条退回留存。

    退留存（retention floor 越过它）是"合法 retained 候选"唯一的合法来源：凭证是当年
    原文还可读时权威自己签的，之后原文被回收。`through='fresh'` 用同一条产品留存清理
    把健康同伴也送出去：18i 之后仍留在普通历史里的来源会被去重扣下，只有真正过留存的
    行才能证明"坏行被拒、健康行照发"。
    """
    root = tmp_path / 'store'
    identity = make_identity('session:c4-cache-retired')
    with isolated(tmp_path):
        with HarnessClient.open_stdio(
                str(root), env=child_env(tmp_path),
                script=None if provider_url is not None else str(
                    write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 2)),
                approval='allow', extra_args=_client_args(provider_url=provider_url, events=8)) as client:
            client.attach(identity)
            old, after = _send(client, identity, 'retired', 0, OLD_TEXT, 0)
            assert OLD_MARK in harness_digest.render(client, identity)  # cached while still an original
            old_sequence = _head(client, identity)[old].sequence
            fresh, after = _send(client, identity, 'retired', 1, FRESH_TEXT, after)
            wait_until(lambda: _floor(client, identity) >= old_sequence, timeout=25)
            assert FRESH_MARK in harness_digest.render(client, identity)
            rows = _rows(client, identity)
            floor = _floor(client, identity)
            assert rows[old]['sourceProof'] and rows[fresh]['sourceProof']
            assert rows[old]['sequence'] <= floor < rows[fresh]['sequence']
            if through != 'fresh':
                yield client, identity, old, fresh, after
                return
            fresh_sequence = rows[fresh]['sequence']
        count = _keep_from(root, identity, fresh_sequence + 1)
        with _open(tmp_path, provider_url=provider_url, events=count):
            pass  # retire the healthy companion through the same real retention pass
        with _open(tmp_path, provider_url=provider_url, turns=2) as client:
            client.attach_recent(identity, limit_events=8)
            assert _floor(client, identity) >= fresh_sequence
            assert harness_digest.read_original(client, identity, old) is None
            assert harness_digest.read_original(client, identity, fresh) is None
            yield client, identity, old, fresh, after


def test_a_mixed_round_writes_the_retained_candidate_and_the_new_original(tmp_path):
    """合法 retained 不挡住同轮新 original 落盘，也不挡住游标推进。"""
    with _retired_excerpt(tmp_path) as (client, identity, old, fresh, after):
        rows = _rows(client, identity)
        store = _publish(client, identity, {old: rows[old]}, next_sequence=3)
        block = harness_digest.render(client, identity)
        assert OLD_MARK in block and FRESH_MARK in block
        stored = json.loads(store.path.read_bytes())
        assert stored['rows'][old]['sourceProof'] == rows[old]['sourceProof']  # retained, unchanged
        assert stored['rows'][fresh]['sourceProof'] == _head(client, identity)[fresh].source_proof
        assert stored['retention'] == _authority(client, identity)['retention']  # the real vector
        assert stored['next'] != 3  # the cursor moved in the same atomic write
        floor = _floor(client, identity)
        assert floor >= stored['rows'][old]['sequence']
        assert stored['rows'][fresh]['sequence'] > floor


def test_a_failed_local_check_keeps_the_cache_and_still_sends_the_healthy_row(
        tmp_path, provider):  # noqa: F811 - the fixture is imported from the wire test family
    """本地剔一行：缓存与游标不动，健康同伴照样到 provider。

    同伴也真的过了留存：18i 会扣下"来源仍在普通历史"的行，只有 past-retention 行才能
    在真实 POST 里证明坏行被拒的同时健康行没有被连坐。
    """
    base, requests = provider
    with _retired_excerpt(tmp_path, provider_url=base, through='fresh') as (client, identity, old, fresh, after):
        rows = _rows(client, identity)
        damaged = {key: dict(row) for key, row in rows.items()}
        damaged[old].pop('sourceProof')  # a row from a cache written before excerpts carried one
        store = _publish(client, identity, damaged, next_sequence=1)
        signed = store.path.read_bytes()
        _send(client, identity, 'failed', 0, '把这段纪要核对一下', after, with_block=True)
        rows_in_frame = _sent_block_rows(requests)
        keys = {row.get('key') for row in rows_in_frame}
        assert fresh in keys  # the row this round could re-derive reaches the provider
        assert [row.get('sourceState') for row in rows_in_frame if row.get('key') == fresh] == ['past-retention']
        assert old not in keys  # the one it could not check does not
        assert OLD_MARK not in json.dumps(rows_in_frame, ensure_ascii=False)
        assert store.path.read_bytes() == signed  # rows and cursor untouched


def test_a_foreign_proof_on_a_retained_row_never_reaches_the_provider(
        tmp_path, provider):  # noqa: F811 - the fixture is imported from the wire test family
    """真实签发但属于另一来源的同形凭证：缓存留候选，POST 只含健康行。

    健康同伴同样先真实过留存，这样"它到底有没有到 provider"才不是被 18i 的去重替它回答。
    """
    base, requests = provider
    with _retired_excerpt(tmp_path, provider_url=base, through='fresh') as (client, identity, old, fresh, after):
        rows = _rows(client, identity)
        foreign = dict(rows[old])
        foreign['sourceProof'] = rows[fresh]['sourceProof']  # real proof, wrong source
        store = _publish(client, identity, {old: foreign, fresh: rows[fresh]}, next_sequence=1)
        signed = store.path.read_bytes()
        proposed = harness_digest.render(client, identity)
        proposed_keys = {row.get('key') for row in _block_rows(proposed)}
        assert old not in proposed_keys  # Harness could not verify its proof during preflight
        assert fresh in proposed_keys
        _send(client, identity, 'foreign', 0, '我们再核对一次', after, with_block=True)
        rows_in_frame = _sent_block_rows(requests)
        keys = {row.get('key') for row in rows_in_frame}
        assert fresh in keys  # the healthy companion survives
        assert [row.get('sourceState') for row in rows_in_frame if row.get('key') == fresh] == ['past-retention']
        assert old not in keys  # the foreign proof is refused by the authority itself
        assert store.path.read_bytes() == signed  # the candidate stays in the cache


def test_a_retained_excerpt_without_a_proof_is_not_re_signed_or_proposed(tmp_path, caplog):
    """过留存缺凭证：不补签、不出站；健康同伴仍被提议。"""
    with _retired_excerpt(tmp_path) as (client, identity, old, fresh, after):
        rows = _rows(client, identity)
        legacy = {old: {key: value for key, value in rows[old].items() if key != 'sourceProof'}}
        store = _publish(client, identity, legacy, next_sequence=1)
        signed = store.path.read_bytes()
        caplog.clear()
        block = harness_digest.render(client, identity)
        assert OLD_MARK not in block
        assert FRESH_MARK in block
        assert 'retained excerpt without a source proof' in caplog.text
        assert 'selected source reference differs' not in caplog.text
        assert store.path.read_bytes() == signed


def test_an_old_cache_original_without_a_proof_is_upgraded_from_the_head_page(tmp_path, caplog):
    """旧 original 缺 proof：按首页当前引用重建，落盘的是这次签发的凭证。"""
    with _live_store(tmp_path) as (client, identity, keys):
        references = _head(client, identity)
        rows = _rows(client, identity)
        assert all(rows[key]['sourceProof'] == references[key].source_proof for key in keys)
        legacy = json.loads(json.dumps(rows))
        for row in legacy.values():
            row.pop('sourceProof')
        store = _publish(client, identity, legacy, next_sequence=3)
        caplog.clear()
        block = harness_digest.render(client, identity)
        stored = json.loads(store.path.read_bytes())
        for key, text in zip(keys, (LEGACY_A, LEGACY_B), strict=True):
            assert text in block
            assert stored['rows'][key]['sourceProof'] == references[key].source_proof
        assert stored['next'] != 3
        assert 'C4 derived cache rejected' not in caplog.text


def test_an_old_cache_original_without_a_proof_is_upgraded_from_a_point_lookup(tmp_path, monkeypatch, caplog):
    """同一个升级，但这条已不在首页：只能靠点查拿当前引用。"""
    monkeypatch.setattr(harness_digest, 'PAGE_REQUEST', 1)
    root = tmp_path / 'store'
    identity = make_identity('session:c4-cache-point')
    script = write_script(tmp_path, [{'text': 'ack', 'finishReason': 'stop'}] * 2)
    with isolated(tmp_path), HarnessClient.open_stdio(
            str(root), env=child_env(tmp_path), script=str(script), approval='allow',
            extra_args=_client_args()) as client:
        client.attach(identity)
        first, after = _send(client, identity, 'point', 0, LEGACY_A, 0)
        assert harness_digest.render(client, identity)  # one page of one: only the newest is cached
        second, after = _send(client, identity, 'point', 1, LEGACY_B, after)
        rows = _rows(client, identity)
        assert list(rows) == [first]
        legacy = {first: {key: value for key, value in rows[first].items() if key != 'sourceProof'}}
        store = _publish(client, identity, legacy, next_sequence=1)
        references = _head(client, identity)
        assert first not in references and second in references
        point_ref, _ = harness_digest._source(client, identity, first)
        caplog.clear()
        block = harness_digest.render(client, identity)
        stored = json.loads(store.path.read_bytes())
        assert LEGACY_A in block and LEGACY_B in block
        assert stored['rows'][first]['sourceProof'] == point_ref.source_proof
        assert stored['rows'][second]['sourceProof'] == references[second].source_proof
        assert 'C4 derived cache rejected' not in caplog.text


def test_an_upgrade_that_grows_the_block_keeps_the_rows_that_still_fit(tmp_path, caplog):
    """补签让编码变长：按实际块重选，不能把整块清空，也不能让候选白升级。"""
    with _live_store(tmp_path) as (client, identity, keys):
        rows = _rows(client, identity)
        legacy = json.loads(json.dumps(rows))
        for row in legacy.values():
            row.pop('sourceProof')
        store = _publish(client, identity, legacy, next_sequence=3)
        upgraded = harness_digest.render(client, identity)  # upgrades, then publishes
        budget = 2 * len(harness_digest._json('\n\n' + upgraded).encode('utf-8')) - 1
        store = _publish(client, identity, legacy, next_sequence=3)  # put the legacy document back
        caplog.clear()
        block = harness_digest.render(client, identity, budget=budget)  # one unit short after re-signing
        assert block  # the round is trimmed, not blanked
        assert 2 * len(harness_digest._json('\n\n' + block).encode('utf-8')) <= budget
        assert LEGACY_A in block or LEGACY_B in block
        assert 'C4 derived cache rejected' not in caplog.text  # trimming is not a local failure
        stored = json.loads(store.path.read_bytes())
        references = _head(client, identity)
        assert all(stored['rows'][key]['sourceProof'] == references[key].source_proof for key in keys)


def test_a_retained_candidate_and_a_continuation_page_excerpt_share_one_round(
        tmp_path, monkeypatch, provider):  # noqa: F811 - reuses the wire test provider
    """原生跨期 fixture：续页首见的周／月摘录，与合法 retained 同轮落盘；其后真实 POST 仍带它。"""
    fixture = os.getenv('C4_TIER_FIXTURE')
    if not fixture or harness_binary() is None:
        pytest.skip('requires the native cross-period fixture and a built pet-harness; '
                    'a skip here is not a pass')
    base, requests = provider
    root = tmp_path / 'store'
    copytree(Path(fixture), root)
    identity = make_identity('session:c4-benchmark')
    # 四行一页：这个真实 store 的周／月摘录只在续页上出现，头部页永远见不到它们。
    # `_references` 的 `limit` 是**定义时绑定**的默认参数，只改常量 H 仍按 24 行回答"没有续页"，
    # 所以这里把页大小显式传下去，让 P 与 H 都真的按四行一页走。
    monkeypatch.setattr(harness_digest, 'PAGE_REQUEST', 4)
    real_references = harness_digest._references

    def per_page(client, identity, **kwargs):
        kwargs.setdefault('limit', harness_digest.PAGE_REQUEST)
        return real_references(client, identity, **kwargs)

    monkeypatch.setattr(harness_digest, '_references', per_page)

    def open_store(window):
        return HarnessClient.open_stdio(str(root), env=child_env(tmp_path), approval='allow',
                                        extra_args=_client_args(provider_url=base, retention=window))

    with isolated(tmp_path):
        with open_store(5184000) as client:  # 60 天：谁都没被回收
            # render / read_original 都是普通 RPC，不需要先 attach；读了被回收的前缀的库再
            # 从 cursor 0 attach 会被 H 判 cursor_expired（那是 attach 协议的事，不是本批）。
            for _ in range(4):
                harness_digest.render(client, identity)
            head = _head(client, identity)
            rows = _rows(client, identity)
            assert len(head) == 4, 'the four-row page must really reach the harness'
            assert MONTH_KEY in rows and WEEK_KEY in rows
            assert rows[MONTH_KEY]['sourceProof'] and rows[WEEK_KEY]['sourceProof']
            head_oldest = min(ref.sequence for ref in head.values())
            assert rows[MONTH_KEY]['sequence'] < head_oldest
            assert rows[WEEK_KEY]['sequence'] < head_oldest
            bands = {key: harness_digest._bands(datetime.fromisoformat(rows[key]['at']))[0][0]
                     for key in (MONTH_KEY, WEEK_KEY)}
            assert bands == {MONTH_KEY: 'month', WEEK_KEY: 'week'}, bands
            now = datetime.now().astimezone()
            month_age = (now - datetime.fromisoformat(rows[MONTH_KEY]['at'])).total_seconds()
            week_age = (now - datetime.fromisoformat(rows[WEEK_KEY]['at'])).total_seconds()
            assert month_age > week_age
            between = int((month_age + week_age) / 2)
            week_window = max(1, int(week_age / 2))

        with open_store(between) as client:  # 只让月摘录过留存
            block = harness_digest.render(client, identity)
            authority = _authority(client, identity)
            stored = _saved(client, identity)
            floor = dict(authority.get('retention') or []).get(identity.branch_id, 0)
            assert floor >= stored['rows'][MONTH_KEY]['sequence']  # month: retained candidate
            assert floor < stored['rows'][WEEK_KEY]['sequence']  # week: still an original
            assert MONTH_MARK in block and WEEK_MARK in block
            assert stored['rows'][MONTH_KEY]['sourceProof'] and stored['rows'][WEEK_KEY]['sourceProof']
            assert stored['retention'] == authority['retention']
            assert stored['next'] == 1

        with open_store(week_window) as client:  # 周摘录也自然过留存
            client.attach_recent(identity, limit_events=32)  # 前缀已被回收，只接一段有界后缀
            block = harness_digest.render(client, identity)
            assert WEEK_MARK in block
            assert harness_digest.read_original(client, identity, WEEK_KEY) is None
            _send(client, identity, 'aged', 0, '把近期纪要核对一遍',
                  client.projection(identity).applied_sequence, with_block=True)
            rows_in_frame = _sent_block_rows(requests)
            assert WEEK_KEY in {row.get('key') for row in rows_in_frame}  # the real POST still carries it
            assert harness_digest.read_original(client, identity, WEEK_KEY) is None


# ------------------------------------------- 预算只许整行取舍（18g）

LONG_SUFFIX = '｜原文比九十六字的摘录长，服务端才不会把摘录当成普通消息去重。'


def _long_texts(count, tag):
    return tuple(f'{tag}_{index:02d}' + LONG_SUFFIX * 6 for index in range(count))


def test_the_sent_block_only_carries_complete_signed_rows(tmp_path, provider):  # noqa: F811
    """五条长正文真的过留存：块里只出现完整且被权威签过的行，健康行不连坐。

    来源退出普通历史后不再是 original，18i 的去重不再替产品回答"发没发"；这里看的是
    真实 POST 的行集与逐字内容。前沿的记账折叠会多一次 compaction 请求，它不得携带块。
    """
    base, requests = provider
    texts = _long_texts(5, 'BUDGET_ROW')
    with _live_store(tmp_path, texts, provider_url=base, retired=True) as (client, identity, keys):
        rows = _rows(client, identity)
        assert all(rows[key]['sourceProof'] for key in keys)
        proposed = _block_rows(harness_digest.render(client, identity))
        assert proposed and all(row['text'] == rows[row['key']]['text'] for row in proposed)
        before = len(requests)
        round_text = '把近期纪要核对一下'
        _send(client, identity, 'budget', 0, round_text,
              client.projection(identity).applied_sequence, with_block=True)
        frames = requests[before:]
        assert frames, 'the round must reach the provider'
        carrying = [frame for frame in frames if round_text in _frame_text(frame)]
        assert len(carrying) == 1  # 一个真实回合并只发一次本轮正文
        block_frames = [frame for frame in frames if C4_TAG in _frame_text(frame)]
        assert len(block_frames) == 1  # 只有本轮正文那次真实 POST 带块，compaction 不带
        assert block_frames[0] in carrying
        sent_rows = _sent_block_rows(requests, count=len(frames))
        assert sent_rows and all(row.get('sourceState') == 'past-retention' for row in sent_rows)
        sent = {row['key']: row['text'] for row in sent_rows}
        assert set(sent) <= set(keys)
        assert all(text == rows[key]['text'] for key, text in sent.items())  # 只许完整、签名覆盖的行
        assert set(keys[-2:]) <= set(sent)  # 被裁短的同伴会在权威那一关整行消失


def test_a_resigned_block_drops_whole_rows_and_never_clips_text(tmp_path, caplog):
    """补签让编码变长：按实际块重新取舍，只整行让位，行文逐字不动。"""
    with _live_store(tmp_path) as (client, identity, keys):
        rows = _rows(client, identity)
        legacy = {key: {name: value for name, value in row.items() if name != 'sourceProof'}
                  for key, row in rows.items()}
        _publish(client, identity, legacy, next_sequence=3)
        upgraded = harness_digest.render(client, identity)  # 补签并落盘
        budget = 2 * len(harness_digest._json('\n\n' + upgraded).encode('utf-8')) - 1
        _publish(client, identity, legacy, next_sequence=3)  # 换回未补签的文档再跑一轮
        caplog.clear()
        block = harness_digest.render(client, identity, budget=budget)  # 补签后差一个单位
        stored = _rows(client, identity)
        parsed = _block_rows(block)
        assert block and parsed
        assert 2 * len(harness_digest._json('\n\n' + block).encode('utf-8')) <= budget
        assert all(row['text'] == stored[row['key']]['text'] for row in parsed)
        assert all(row.get('sourceProof') for row in parsed)
        assert 'C4 derived cache rejected' not in caplog.text  # 整行取舍不是本地失败


# ------------------------------------------- 永久否决的可见性（18j）

def _warm_older_row(client, identity, background):
    """把续页首条（首页看不到的旧行）真的烘进缓存和块里。"""
    _, cursor, _ = harness_digest._references(client, identity, paged=True)
    assert cursor, 'the 100-source fixture must page'
    older, _, _ = harness_digest._references(client, identity, before=cursor, paged=True)
    ref = older[0]
    store = harness_digest._tier_store(client, identity)
    block = ''
    for _ in range(6):
        block = harness_digest.render(client, identity, background=background)
        if ref.key in block and ref.key in json.loads(store.path.read_bytes())['rows']:
            break
    assert ref.key in block, 'the older fixture source must reach the block'
    assert ref.key in json.loads(store.path.read_bytes())['rows'], 'and the published cache'
    return ref


def _background_of(client, identity):
    head, _, _ = harness_digest._references(client, identity, paged=True)
    return '\n'.join(client.read_blob_bytes(ref.digest).decode() for ref in head)


def test_a_harness_without_refusal_facts_never_drops_a_candidate():
    """旧 H 不报否决来源：未知不等于“没有”，缓存行一律保留。"""
    assert harness_digest._rejections({'available': True}) == {}
    assert harness_digest._rejections({'rejectedSources': None}) == {}
    assert harness_digest._rejections({'rejectedSources': []}) == {}
    assert harness_digest._rejections({'rejectedSources': [
        {'eventId': '', 'sequence': 1, 'branch': 'branch:main', 'reason': 'x'},
        {'eventId': 'event:a', 'sequence': 0, 'branch': 'branch:main', 'reason': 'x'},
        {'eventId': 'event:a', 'sequence': 1, 'branch': '', 'reason': 'x'},
        {'eventId': 'event:a', 'sequence': 1, 'branch': 'branch:main', 'reason': ''},
        'not-a-record',
    ]}) == {}
    with pytest.raises(ValueError):
        harness_digest._rejections({'rejectedSources': 'not-a-list'})


def test_over_retention_candidate_is_exactly_checked_and_refusal_spares_peer(monkeypatch):
    from types import SimpleNamespace

    rows = {
        'event:deep': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                       'digest': 'sha256:' + 'd' * 64, 'size': 8, 'sequence': 70,
                       'text': 'DENIED', 'sourceProof': 'proof'},
        'event:healthy': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                          'digest': 'sha256:' + 'a' * 64, 'size': 8, 'sequence': 69,
                          'text': 'HEALTHY', 'sourceProof': 'proof'},
    }
    selected = [SimpleNamespace(key='event:deep'), SimpleNamespace(key='event:healthy')]
    states = {'event:deep': 'past-retention', 'event:healthy': 'past-retention'}
    lookups = []
    def exact(_client, _identity, key, candidate=None):
        lookups.append((key, candidate))
        authority = {'available': True}
        if key == 'event:deep':
            authority['rejectedSources'] = [
                {'eventId': key, 'sequence': 70, 'branch': 'branch:main',
                 'reason': 'original-mismatch'}]
            authority['sourceRefusalCheck'] = {'eventId': key, 'status': 'refused'}
        else:
            authority['rejectedSources'] = []
            authority['sourceRefusalCheck'] = {'eventId': key, 'status': 'clear'}
        return None, authority

    monkeypatch.setattr(harness_digest, '_source', exact)
    review = harness_digest._review_selected(
        None, None, {'available': True, 'rejectedSources': []}, rows, selected, (), states,
        set(), 0, {}, refusal_budget=2)
    assert [key for key, _ in lookups] == ['event:deep', 'event:healthy']
    assert lookups[0][1] == {
        'sequence': 70, 'sourceBranch': 'branch:main', 'text': 'DENIED', 'sourceProof': 'proof'}
    assert lookups[1][1]['sourceProof'] == 'proof'
    assert 'event:deep' not in rows
    assert 'event:healthy' in rows
    assert review == harness_digest.Review((selected[1],), True)


def test_an_older_authority_without_refusal_check_uses_its_rejected_sources(monkeypatch):
    """旧 H 不发 sourceRefusalCheck：只在同一点答里回到旧的 rejectedSources 事实。"""
    from types import SimpleNamespace

    rows = {
        'event:deep': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                       'digest': 'sha256:' + 'd' * 64, 'size': 8, 'sequence': 70,
                       'text': 'DENIED', 'sourceProof': 'proof'},
        'event:healthy': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                          'digest': 'sha256:' + 'a' * 64, 'size': 8, 'sequence': 69,
                          'text': 'HEALTHY', 'sourceProof': 'proof'},
    }
    selected = [SimpleNamespace(key='event:deep'), SimpleNamespace(key='event:healthy')]
    states = {'event:deep': 'past-retention', 'event:healthy': 'past-retention'}

    def old_source(_client, _identity, key, candidate=None):
        assert candidate is not None
        authority = {'available': True}
        if key == 'event:deep':
            authority['rejectedSources'] = [
                {'eventId': key, 'sequence': 70, 'branch': 'branch:main',
                 'reason': 'original-mismatch'}]
        else:
            authority['rejectedSources'] = []
        return None, authority

    monkeypatch.setattr(harness_digest, '_source', old_source)
    review = harness_digest._review_selected(
        None, None, {'available': True, 'rejectedSources': []}, rows, selected, (), states,
        set(), 0, {}, refusal_budget=2)
    assert 'event:deep' not in rows, 'the old refusal fact still removes the source'
    assert 'event:healthy' in rows
    assert review == harness_digest.Review((selected[1],), True)


def test_an_older_authority_without_any_refusal_fact_keeps_the_cached_row(monkeypatch):
    """旧 H 既无 check 也无 rejectedSources：未知是旧行为，缓存行保留。"""
    from types import SimpleNamespace

    rows = {'event:deep': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                           'digest': 'sha256:' + 'd' * 64, 'size': 8, 'sequence': 70,
                           'text': 'DENIED', 'sourceProof': 'proof'}}
    selected = [SimpleNamespace(key='event:deep')]
    monkeypatch.setattr(
        harness_digest, '_source',
        lambda *args, **kwargs: (None, {'available': True}))
    review = harness_digest._review_selected(
        None, None, {'available': True}, rows, selected, (),
        {'event:deep': 'past-retention'}, set(), 0, {}, refusal_budget=1)
    assert 'event:deep' in rows
    assert review == harness_digest.Review((selected[0],), True)


@pytest.mark.parametrize('authority', [
    {'available': True, 'sourceRefusalCheck': 'not-a-dict', 'rejectedSources': []},
    {'available': True,
     'sourceRefusalCheck': {'eventId': 'event:other', 'status': 'refused'},
     'rejectedSources': []},
    {'available': True,
     'sourceRefusalCheck': {'eventId': 'event:deep', 'status': 'unknown'},
     'rejectedSources': []},
    {'available': True,
     'sourceRefusalCheck': {'eventId': 'event:deep', 'status': 'refused'},
     'rejectedSources': []},
    {'available': True,
     'sourceRefusalCheck': {'eventId': 'event:deep', 'status': 'clear'},
     'rejectedSources': [{'eventId': 'event:deep', 'sequence': 70,
                          'branch': 'branch:main',
                          'reason': 'original-mismatch'}]},
    {'available': True,
     'sourceRefusalCheck': {'eventId': 'event:deep', 'status': 'refused'},
     'rejectedSources': None},
    {'available': True,
     'sourceRefusalCheck': {'eventId': 'event:deep', 'status': 'refused'},
     'rejectedSources': 'not-a-list'},
])
def test_new_authority_refusal_check_anomalies_stay_failed_closed(monkeypatch, authority):
    """新 H 的明确/畸形/矛盾答复不得被兼容分支放行。"""
    from types import SimpleNamespace

    rows = {'event:deep': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                           'digest': 'sha256:' + 'd' * 64, 'size': 8, 'sequence': 70,
                           'text': 'DENIED', 'sourceProof': 'proof'}}
    selected = [SimpleNamespace(key='event:deep')]
    monkeypatch.setattr(harness_digest, '_source', lambda *args, **kwargs: (None, authority))
    review = harness_digest._review_selected(
        None, None, {'available': True}, rows, selected, (),
        {'event:deep': 'past-retention'}, set(), 0, {}, refusal_budget=1)
    assert 'event:deep' in rows
    assert review == harness_digest.Review((), False)


def test_a_point_read_transport_error_is_not_old_authority_compatibility(monkeypatch):
    """点读本身失败（含传输）仍是未知，不能退化成“旧 H 没这个字段”。"""
    from types import SimpleNamespace

    rows = {'event:deep': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                           'digest': 'sha256:' + 'd' * 64, 'size': 8, 'sequence': 70,
                           'text': 'DENIED', 'sourceProof': 'proof'}}
    selected = [SimpleNamespace(key='event:deep')]

    def broken(*_args, **_kwargs):
        raise ConnectionError('transport down')

    monkeypatch.setattr(harness_digest, '_source', broken)
    review = harness_digest._review_selected(
        None, None, {'available': True}, rows, selected, (),
        {'event:deep': 'past-retention'}, set(), 0, {}, refusal_budget=1)
    assert 'event:deep' in rows
    assert review == harness_digest.Review((), False)


def test_a_named_refusal_drops_only_its_own_source():
    rows = {'event:a': {'branch': 'branch:main'}, 'event:b': {'branch': 'branch:main'},
            'event:c': {'branch': 'branch:side'}}
    rejected = {
        'event:a': harness_digest.Rejection('event:a', 1, 'branch:main', 'original-mismatch'),
        'event:c': harness_digest.Rejection('event:c', 3, 'branch:other', 'original-mismatch'),
    }
    assert harness_digest._drop_rejected(rows, rejected) == ['event:a']
    assert list(rows) == ['event:b', 'event:c'], 'a branch mismatch is not a match'


def test_a_point_lookup_that_names_a_refusal_drops_the_selected_candidate(monkeypatch):
    """点查才拿到否决事实时：删缓存行、不算本地失败；分支不符则不删。"""
    from types import SimpleNamespace

    def candidate():
        rows = {'event:a': {'at': '2026-12-01T00:00:00+00:00', 'branch': 'branch:main',
                            'digest': 'sha256:' + '0' * 64, 'size': 1, 'sequence': 7,
                            'text': 'x', 'sourceProof': ''}}
        return rows, SimpleNamespace(key='event:a')

    rows, item = candidate()
    monkeypatch.setattr(harness_digest, '_source', lambda *args: (None, {
        'available': True,
        'rejectedSources': [{'eventId': 'event:a', 'sequence': 7, 'branch': 'branch:main',
                             'reason': 'original-mismatch'}]}))
    review = harness_digest._review_selected(
        None, None, {'available': True}, rows, [item], (), {'event:a': 'original'}, set(), 0,
        harness_digest._rejections({'available': True}))
    assert rows == {}
    assert review == harness_digest.Review((), True), 'a refusal is not a local failure'

    rows, item = candidate()
    monkeypatch.setattr(harness_digest, '_source', lambda *args: (None, {
        'available': True,
        'rejectedSources': [{'eventId': 'event:a', 'sequence': 7, 'branch': 'branch:other',
                             'reason': 'original-mismatch'}]}))
    review = harness_digest._review_selected(
        None, None, {'available': True}, rows, [item], (), {'event:a': 'original'}, set(), 0,
        harness_digest._rejections({'available': True}))
    assert 'event:a' in rows, 'a refusal of another branch is not this candidate'
    assert review == harness_digest.Review((), False)


def test_a_permanently_refused_source_leaves_the_cache_and_is_not_point_checked_again(
        native, monkeypatch, caplog):
    client, identity, root = native
    if 'rejectedSources' not in harness_digest._references(client, identity, paged=True)[2]:
        pytest.skip('requires a Harness that reports authority.rejectedSources')
    background = _background_of(client, identity)
    old = _warm_older_row(client, identity, background)
    store = harness_digest._tier_store(client, identity)
    before = json.loads(store.path.read_bytes())
    assert old.key in before['rows']
    healthy = next(key for key in before['rows'] if key != old.key)

    digest = old.digest.split(':')[1]
    (root / 'blobs' / 'sha256' / digest[:2] / digest).write_bytes(b'X' * old.size)
    reviewed = []
    rpc = client.call

    def trace(method, params, **kwargs):
        if method == 'history.memorySources' and params.get('eventId') is not None:
            reviewed.append(params['eventId'])
        return rpc(method, params, **kwargs)

    monkeypatch.setattr(client, 'call', trace)
    caplog.clear()
    block = harness_digest.render(client, identity, background=background)
    stored = json.loads(store.path.read_bytes())
    assert old.key not in stored['rows'], 'the refused candidate is gone from the durable cache'
    assert healthy in stored['rows'], 'a healthy peer is still published'
    assert 1 <= stored['next'] <= before['next'], 'the cursor is written and never moves backwards'
    block_keys = {row.get('key') for row in _block_rows(block)}
    assert block_keys and block_keys <= set(stored['rows']), 'the block only carries published rows'
    assert old.key not in block_keys
    assert 'permanently refused by the authority' in caplog.text
    # 后续每轮都不再为这条来源做点查。
    reviewed.clear()
    for _ in range(2):
        harness_digest.render(client, identity, background=background)
    assert old.key not in reviewed
    assert old.key not in json.loads(store.path.read_bytes())['rows']


def test_a_temporarily_unreadable_source_keeps_its_candidate_and_recovers(native, caplog):
    client, identity, root = native
    background = _background_of(client, identity)
    old = _warm_older_row(client, identity, background)
    store = harness_digest._tier_store(client, identity)
    path = root / 'blobs' / 'sha256' / old.digest.split(':')[1][:2] / old.digest.split(':')[1]
    away = path.with_suffix('.away')
    path.rename(away)
    caplog.clear()
    block = harness_digest.render(client, identity, background=background)
    assert old.key not in block, 'unreadable bytes cannot be re-derived'
    assert old.key in json.loads(store.path.read_bytes())['rows'], 'a temporary failure keeps the candidate'
    assert 'permanently refused by the authority' not in caplog.text
    away.rename(path)
    recovered = ''
    for _ in range(3):
        recovered = harness_digest.render(client, identity, background=background)
        if old.key in recovered:
            break
    assert old.key in recovered, 'the same source is proposable again after the read recovers'


# ------------------------------------------- 同边界的并发发布（19b B3）


class _HistoryFeed:
    """`history.memorySources` 的最小替身：同形的分页帧，不启动 Harness。

    `reject_from` / `withdraw_from` 让替身从某一次调用起才在 authority 里点名否决、
    或把该来源从页里撤下，用来构造「本轮第一次读还没看到、最后一次读已经变了」的
    权威漂移（真实 H 核实 mismatch 后会同时做这两件事）。
    """

    def __init__(self, root):
        self.instance_id = 'instance:c4-feed'
        self.instance_epoch = 1
        self.hello = SimpleNamespace(instance_facts=SimpleNamespace(store_root=str(root)))
        self.records = []  # 新到旧
        self.rejected = []
        self.reject_from = None
        self.withdrawn = []
        self.withdraw_from = None
        self.calls = 0

    def add(self, key, text, *, sequence, branch='branch:main'):
        raw = text.encode('utf-8')
        digest = hashlib.sha256(raw).hexdigest()
        path = Path(self.hello.instance_facts.store_root) / 'blobs' / 'sha256' / digest[:2] / digest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        ref = {'eventId': key, 'sequence': sequence, 'sourceBranch': branch,
               'recordedAt': datetime.now().astimezone().isoformat(),
               'userTextRef': {'digest': 'sha256:' + digest, 'totalBytes': len(raw)},
               'sourceProof': ''}
        self.records = sorted([*self.records, ref], key=lambda item: item['sequence'], reverse=True)
        return ref

    def remove(self, key):
        self.records = [ref for ref in self.records if ref['eventId'] != key]

    def change_on_last_read(self, *keys):
        """只在下一轮的「最后复核」读取里撤下并点名这些来源，首页那次保持原样。

        夹具假设下一轮只有两次首页读取（首页 + 最后复核）；多一次续页读取会让这个
        序号落空，用例会在断言处直接红，而不是悄悄测成别的分支。
        """
        self.withdrawn = list(keys)
        self.rejected = [{'eventId': ref['eventId'], 'sequence': ref['sequence'],
                          'branch': ref['sourceBranch'], 'reason': 'original-mismatch'}
                         for key in keys for ref in self.records if ref['eventId'] == key]
        self.withdraw_from = self.reject_from = self.calls + 2

    def authority(self):
        value = {'available': True}
        if self.reject_from is not None and self.calls >= self.reject_from:
            value['rejectedSources'] = list(self.rejected)
        return value

    def call(self, method, params, **_kwargs):
        assert method == 'history.memorySources', method
        if params.get('eventId') is not None:
            found = [ref for ref in self.records if ref['eventId'] == params['eventId']]
            if self.withdraw_from is not None and self.calls >= self.withdraw_from:
                found = [ref for ref in found if ref['eventId'] not in self.withdrawn]
            return {'kind': 'historyMemorySources', 'authority': self.authority(),
                    'nextBeforeSequence': None, 'maxSources': 48,
                    'sources': [dict(ref) for ref in found[:1]]}
        # The fixture schedules page reads only; a point read is not a page and must
        # not shift the read that `change_on_last_read` targets.
        self.calls += 1
        before = params.get('beforeSequence')
        found = [ref for ref in self.records if before is None or ref['sequence'] < before]
        if self.withdraw_from is not None and self.calls >= self.withdraw_from:
            found = [ref for ref in found if ref['eventId'] not in self.withdrawn]
        page = found[:params['maxSources']]
        return {'kind': 'historyMemorySources', 'authority': self.authority(),
                'nextBeforeSequence': page[-1]['sequence'] if len(found) > len(page) else None,
                'sources': [dict(ref) for ref in page]}


def _feed_text(sequence):
    return f'第{sequence}条原话。' + '正文比九十六字的摘录长，避免与普通消息逐字相同。' * 4


def _blob_path(feed, ref):
    digest = ref['userTextRef']['digest'].removeprefix('sha256:')
    return Path(feed.hello.instance_facts.store_root) / 'blobs' / 'sha256' / digest[:2] / digest


def _paged(monkeypatch, limit):
    """让 P 和替身都按 `limit` 行一页走（`_references` 的默认参数在定义时已绑定）。"""
    real = harness_digest._references

    def per_page(client, identity, **kwargs):
        kwargs.setdefault('limit', limit)
        return real(client, identity, **kwargs)

    monkeypatch.setattr(harness_digest, 'PAGE_REQUEST', limit)
    monkeypatch.setattr(harness_digest, '_references', per_page)


def test_two_workers_at_one_boundary_never_let_the_older_snapshot_win(tmp_path, monkeypatch, caplog):
    """A 停在 publish 前；B 先写新摘录、更远的回扫游标与新的否决清理。A 不得覆盖。"""
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    for sequence in range(1, 26):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    identity = make_identity('session:c4-cas')
    store = harness_digest._tier_store(feed, identity)
    assert store is not None
    real_publish = harness_digest._publish
    paused = threading.Event()
    release = threading.Event()

    def gated(*args, **kwargs):
        if threading.current_thread().name == 'worker-a':
            outcome['cursor'] = args[5]
            paused.set()
            assert release.wait(20)
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(harness_digest, '_publish', gated)
    outcome = {}

    def worker_a():
        try:
            outcome['block'] = harness_digest.render(feed, identity)
        except BaseException as error:  # noqa: BLE001 - 线程里的异常必须带回主线程
            outcome['error'] = error

    worker = threading.Thread(target=worker_a, name='worker-a')
    worker.start()
    assert paused.wait(20), 'A must stop before publish'
    # B：两条新来源；B 的页不再列出 event:source-25（权威已否决），回扫因此更远一页。
    feed.remove('event:source-25')
    feed.add('event:source-26', _feed_text(26), sequence=26)
    feed.add('event:source-27', _feed_text(27), sequence=27)
    feed.rejected = [{'eventId': 'event:source-25', 'sequence': 25,
                      'branch': 'branch:main', 'reason': 'original-mismatch'}]
    feed.reject_from = feed.calls + 1
    caplog.clear()
    assert harness_digest.render(feed, identity)  # B 先发布
    published = json.loads(store.path.read_bytes())
    assert published['next'] > outcome['cursor'], 'B 的游标必须比 A 的旧快照更靠前（覆盖更老的历史）'
    release.set()
    worker.join(20)
    assert not worker.is_alive()
    assert 'error' not in outcome, outcome
    after = json.loads(store.path.read_bytes())
    assert after == published, 'A 的旧快照不得覆盖 B 的发布'
    assert after['next'] == published['next'], 'A 更短的游标不得倒退 B 的回扫'
    assert 'event:source-25' not in after['rows'], 'B 清掉的否决来源不得被 A 重新落盘'
    assert {'event:source-26', 'event:source-27'} <= set(after['rows'])
    assert 'published elsewhere' in caplog.text


def test_a_refusal_first_named_by_the_last_read_is_absorbed_in_the_same_publication(tmp_path, caplog):
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    feed.add('event:source-1', '健康来源，正文比九十六字的摘录长，避免与普通消息同形。' * 4, sequence=1)
    feed.add('event:source-2', '将被否决的来源，正文同样比摘录长，避免与普通消息同形。' * 5, sequence=2)
    identity = make_identity('session:c4-fresh-refusal')
    # 本轮第一次读：权威还没点名；最后一次读：已点名 event:source-2（另一条路径刚判死）。
    feed.rejected = [{'eventId': 'event:source-2', 'sequence': 2,
                      'branch': 'branch:main', 'reason': 'original-mismatch'}]
    feed.reject_from = 2
    caplog.clear()
    block = harness_digest.render(feed, identity)
    assert '健康来源' in block
    assert '将被否决' not in block
    stored = json.loads(harness_digest._tier_store(feed, identity).path.read_bytes())
    assert list(stored['rows']) == ['event:source-1'], '最后读到的否决必须在同一次发布里生效'
    assert 'permanently refused by the authority' in caplog.text


# ------------------------------------------- 单行读取失败不拖整页（19b N3）


@pytest.mark.parametrize('damage', ['missing', 'changed'])
def test_one_unreadable_original_does_not_hold_back_the_page_and_resumes(tmp_path, caplog, damage):
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    feed.add('event:source-1', '健康的第一条，正文比九十六字的摘录长。' * 6, sequence=1)
    broken = feed.add('event:source-2', '暂时读不到的第二条，正文比九十六字的摘录长。' * 6, sequence=2)
    feed.add('event:source-3', '健康的第三条，正文比九十六字的摘录长。' * 6, sequence=3)
    identity = make_identity('session:c4-unreadable')
    path = _blob_path(feed, broken)
    original = path.read_bytes()
    away = path.with_suffix('.away')
    if damage == 'missing':
        path.rename(away)
    else:
        path.write_bytes(b'x' * len(original))
    caplog.clear()
    block = harness_digest.render(feed, identity)
    assert '健康的第一条' in block and '健康的第三条' in block, '同一页的健康行不许被连坐'
    assert '暂时读不到' not in block
    store = harness_digest._tier_store(feed, identity)
    stored = json.loads(store.path.read_bytes())
    assert set(stored['rows']) == {'event:source-1', 'event:source-3'}
    assert stored['next'] == 3, '暂不可核行必须留下明确的 resume 点（序号 < 3）'
    assert 'temporarily unreadable' in caplog.text
    assert 'permanently refused by the authority' not in caplog.text, '读取失败不是永久否决'
    if damage == 'missing':
        away.rename(path)
    else:
        path.write_bytes(original)
    recovered = harness_digest.render(feed, identity)
    assert '暂时读不到' in recovered, '原文恢复后同一条来源必须能再发'
    assert 'event:source-2' in json.loads(store.path.read_bytes())['rows']


# ------------------------------------------- 复核返修：同帧撤行 + 点名否决（19b-2）


def test_a_refusal_that_withdraws_its_reference_is_absorbed_in_one_publication(tmp_path, caplog):
    """最后一次读同时撤下 R 并点名否决：同轮删 R、健康同行照发、游标保守。"""
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    feed.add('event:source-1', '健康的第一条，正文比九十六字的摘录长。' * 6, sequence=1)
    feed.add('event:source-2', '健康的第二条，正文比九十六字的摘录长。' * 6, sequence=2)
    feed.add('event:source-3', '被否决的第三条，正文比九十六字的摘录长。' * 6, sequence=3)
    identity = make_identity('session:c4-withdraw')
    assert harness_digest.render(feed, identity)
    store = harness_digest._tier_store(feed, identity)
    assert set(json.loads(store.path.read_bytes())['rows']) == {
        'event:source-1', 'event:source-2', 'event:source-3'}
    feed.change_on_last_read('event:source-3')
    caplog.clear()
    block = harness_digest.render(feed, identity)
    assert '健康的第一条' in block and '健康的第二条' in block, '健康同行仍进块'
    assert '被否决的第三条' not in block
    stored = json.loads(store.path.read_bytes())
    assert 'event:source-3' not in stored['rows'], '撤下 + 点名的否决在同一次发布里生效'
    assert {'event:source-1', 'event:source-2'} <= set(stored['rows'])
    assert stored['next'] == 1
    assert 'permanently refused by the authority' in caplog.text


def test_a_withdrawn_page_boundary_keeps_the_first_read_cursor(tmp_path, monkeypatch, caplog):
    """首读有续页、末读撤下页尾 R：保留首读游标，被顶进来的较老来源下一轮仍可到达。"""
    _paged(monkeypatch, 3)
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    for sequence in range(1, 6):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    identity = make_identity('session:c4-withdraw-boundary')
    feed.change_on_last_read('event:source-3')
    caplog.clear()
    block = harness_digest.render(feed, identity)
    assert '第5条原话' in block and '第4条原话' in block
    assert '第3条原话' not in block
    store = harness_digest._tier_store(feed, identity)
    stored = json.loads(store.path.read_bytes())
    assert 'event:source-3' not in stored['rows']
    assert {'event:source-4', 'event:source-5'} <= set(stored['rows'])
    assert stored['next'] == 3, '取首读游标，顶进首页的 seq 2 下一轮仍可重新到达'
    assert 'permanently refused by the authority' in caplog.text
    assert harness_digest.render(feed, identity)
    assert 'event:source-2' in json.loads(store.path.read_bytes())['rows'], '被顶进来的较老来源没有被跳过'


def test_unknown_paging_drift_without_a_refusal_still_withholds_the_round(tmp_path, caplog):
    """健康来源从页里消失却没有任何点名否决：未知漂移，照旧 fail closed。"""
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    for sequence in range(1, 4):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    identity = make_identity('session:c4-drift')
    assert harness_digest.render(feed, identity)
    store = harness_digest._tier_store(feed, identity)
    signed = store.path.read_bytes()
    feed.withdrawn = ['event:source-3']
    feed.withdraw_from = feed.calls + 2
    assert harness_digest.render(feed, identity) == ''
    assert store.path.read_bytes() == signed


# ------------------------------------------- 复核返修：跨页 resume（19b-3）


def test_a_failed_head_source_is_found_again_after_it_leaves_the_head_window(tmp_path, caplog):
    """已扫完（next=1）后首页新行读取失败：游标必须停在它上面，移出首页后恢复仍可找回。"""
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    for sequence in (1, 2, 3):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    identity = make_identity('session:c4-resume-window')
    assert harness_digest.render(feed, identity)
    store = harness_digest._tier_store(feed, identity)
    assert json.loads(store.path.read_bytes())['next'] == 1, '先让回扫真的扫完'

    broken = feed.add('event:source-4', _feed_text(4), sequence=4)
    path = _blob_path(feed, broken)
    original = path.read_bytes()
    away = path.with_suffix('.away')
    path.rename(away)
    caplog.clear()
    block = harness_digest.render(feed, identity)
    assert '第3条原话' in block, '同页健康行照发'
    stored = json.loads(store.path.read_bytes())
    assert 'event:source-4' not in stored['rows']
    assert stored['next'] == 5, '失败行不能被记成“已扫完”，游标停在它上面'
    assert 'temporarily unreadable' in caplog.text
    assert 'permanently refused by the authority' not in caplog.text

    # 24 条更新的来源把它挤出首页；恢复前它只能靠游标重新到达。
    for sequence in range(5, 29):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    for _ in range(5):
        harness_digest.render(feed, identity)
        assert json.loads(store.path.read_bytes())['next'] > 4, '失败来源永远不会被写成完成'

    away.rename(path)
    for _ in range(6):
        harness_digest.render(feed, identity)
        if 'event:source-4' in json.loads(store.path.read_bytes())['rows']:
            break
    assert 'event:source-4' in json.loads(store.path.read_bytes())['rows'], '恢复后必须还能找回它'


def test_a_failed_head_source_next_to_a_continuation_keeps_its_resume_point(tmp_path, caplog):
    """首轮首页已有续页、首页读取失败：游标要盖过失败行，而不是停在首页边界。"""
    root = tmp_path / 'store'
    root.mkdir()
    feed = _HistoryFeed(root)
    for sequence in range(1, 26):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    identity = make_identity('session:c4-resume-continuation')
    broken = next(ref for ref in feed.records if ref['sequence'] == 18)
    path = _blob_path(feed, broken)
    original = path.read_bytes()
    away = path.with_suffix('.away')
    path.rename(away)
    caplog.clear()
    assert harness_digest.render(feed, identity)
    store = harness_digest._tier_store(feed, identity)
    stored = json.loads(store.path.read_bytes())
    assert 'event:source-18' not in stored['rows']
    assert stored['next'] == 19, '游标必须在失败行之上，旧实现会停在首页边界 2'
    assert 'temporarily unreadable' in caplog.text

    for sequence in range(26, 50):
        feed.add(f'event:source-{sequence}', _feed_text(sequence), sequence=sequence)
    for _ in range(2):
        harness_digest.render(feed, identity)
    assert json.loads(store.path.read_bytes())['next'] > 18, '失败行始终留在未处理区'

    away.rename(path)
    for _ in range(10):
        harness_digest.render(feed, identity)
        if 'event:source-18' in json.loads(store.path.read_bytes())['rows']:
            break
    assert 'event:source-18' in json.loads(store.path.read_bytes())['rows']


# ------------------------------------------- 精确 eventId 读取的边界

def _source_client(reply):
    class Client:
        instance_id = 'instance:c4'
        instance_epoch = 1

        def __init__(self):
            self.params = None

        def call(self, method, params, **_kwargs):
            assert method == 'history.memorySources'
            self.params = params
            return reply

    return Client()


def test_a_point_read_accepts_an_older_authority_without_refusal_check():
    """旧 H 的合法点答不被新 P 的检查字段直接判成畸形。"""
    identity = make_identity('session:c4-old-point')
    authority = {'available': True}
    client = _source_client({'kind': 'historyMemorySources', 'sources': [],
                             'authority': authority, 'nextBeforeSequence': None,
                             'maxSources': 48})
    candidate = {'sequence': 70, 'sourceBranch': 'branch:main',
                 'text': 'DENIED', 'sourceProof': 'proof'}
    ref, seen = harness_digest._source(
        client, identity, 'event:x', candidate=candidate)
    assert ref is None
    assert seen == authority
    assert client.params['sourceCandidate'] == candidate


def test_a_point_read_refuses_a_head_page_answer_from_an_older_authority():
    identity = make_identity('session:c4-point')
    payload = {'eventId': 'event:x', 'recordedAt': '2026-12-01T00:00:00+00:00',
               'userTextRef': {'digest': 'sha256:' + '0' * 64, 'totalBytes': 1}}
    client = _source_client({'kind': 'historyMemorySources', 'sources': [payload]})
    with pytest.raises(ValueError, match='source lookup'):
        harness_digest._source(client, identity, 'event:x')


def test_a_point_read_refuses_more_than_the_one_source_it_named():
    identity = make_identity('session:c4-point')
    payload = {'eventId': 'event:x', 'recordedAt': '2026-12-01T00:00:00+00:00', 'sequence': 1,
               'sourceBranch': 'branch:main',
               'userTextRef': {'digest': 'sha256:' + '0' * 64, 'totalBytes': 1}}
    client = _source_client({'kind': 'historyMemorySources', 'sources': [payload, payload],
                             'authority': {'available': True}, 'nextBeforeSequence': None,
                             'maxSources': 48})
    with pytest.raises(ValueError, match='more than one source'):
        harness_digest._source(client, identity, 'event:x')


def test_a_point_read_refuses_a_source_that_names_another_event():
    identity = make_identity('session:c4-point')
    payload = {'eventId': 'event:other', 'recordedAt': '2026-12-01T00:00:00+00:00', 'sequence': 1,
               'sourceBranch': 'branch:main',
               'userTextRef': {'digest': 'sha256:' + '0' * 64, 'totalBytes': 1}}
    client = _source_client({'kind': 'historyMemorySources', 'sources': [payload],
                             'authority': {'available': True}, 'nextBeforeSequence': None,
                             'maxSources': 48})
    with pytest.raises(ValueError, match='history memory reference'):
        harness_digest._source(client, identity, 'event:x')
