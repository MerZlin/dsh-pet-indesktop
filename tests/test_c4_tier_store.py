import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from pet.assistant import harness_digest
from pet.assistant.c4_tier_store import TierStore


def _identity():
    return SimpleNamespace(profile_id='p', backend_id='b', session_id='s', branch_id='main')


def test_clear_prevents_delayed_initial_publication_from_becoming_current(tmp_path):
    store = TierStore(tmp_path, _identity())
    old_authority = {'available': True, 'historyFloor': 0}
    new_authority = dict(old_authority, historyFloor=10)
    generation, saved = store.load(old_authority)
    assert saved == {}
    assert store.publish(generation, old_authority, {'rows': {'stale': 'body'}})
    assert store.load(new_authority)[1] == {}
    generation, _ = store.load(new_authority)
    assert store.publish(generation, new_authority, {'rows': {'fresh': 'body'}})
    # 同一份盘上文档、旧边界：CAS 通过（token 是新的），但仍被 watermark 拒绝。
    generation, _ = store.load(old_authority)
    assert not store.publish(generation, old_authority, {'rows': {'stale': 'body'}})
    assert store.load(old_authority)[1] == {}
    assert store.load(new_authority)[1]['rows'] == {'fresh': 'body'}


def test_a_stale_snapshot_cannot_replace_a_newer_publication(tmp_path):
    """同一 boundary 上 A 读到旧文档、B 先发布：A 的写必须被锁内 CAS 拒绝。"""
    store = TierStore(tmp_path, _identity())
    authority = {'available': True, 'historyFloor': 0, 'historyRevision': 7}
    older, _ = store.load(authority)
    newer, _ = store.load(authority)
    assert older == newer, '两个 worker 在 B 写之前看到的是同一份文档'
    assert store.publish(newer, authority, {'next': 9, 'rows': {'event:new': {'text': '新摘录'}}})
    assert not store.publish(older, authority, {'next': 4, 'rows': {'event:old': {'text': '旧读取'}}})
    saved = store.load(authority)[1]
    assert saved['next'] == 9 and list(saved['rows']) == ['event:new']
    # 下一轮重新 load 拿到的 token 可以正常发布，不会永久卡死。
    retry, _ = store.load(authority)
    assert store.publish(retry, authority, {'next': 10, 'rows': {'event:new': {'text': '重算'}}})


def test_a_damaged_document_is_replaced_once_per_loaded_generation(tmp_path):
    store = TierStore(tmp_path, _identity())
    authority = {'available': True, 'historyFloor': 0}
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text('{invalid', encoding='utf-8')
    first, saved = store.load(authority)
    second, _ = store.load(authority)
    assert saved == {} and first == second
    assert store.publish(first, authority, {'rows': {'event:a': {}}})
    assert not store.publish(second, authority, {'rows': {'event:b': {}}})
    assert list(store.load(authority)[1]['rows']) == ['event:a']


def test_a_transient_key_read_never_republishes_an_older_boundary(tmp_path, monkeypatch, caplog):
    """验签读暂态失败 ≠ 确定损坏：publish 不写、不换 key，旧边界不能覆盖新文档。"""
    store = TierStore(tmp_path, _identity())
    old = {'available': True, 'historyFloor': 0}
    new = {'available': True, 'historyFloor': 10}
    generation, _ = store.load(old)
    assert store.publish(generation, old, {'rows': {'stale': 'body'}})
    generation, _ = store.load(new)
    assert store.publish(generation, new, {'next': 9, 'rows': {'fresh': 'body'}})
    signed, key = store.path.read_bytes(), store._secret()

    stale_generation, _ = store.load(old)  # A 在新文档上按旧边界读到当前 token
    assert store.load(old)[1] == {}

    real_secret = TierStore._secret
    failures = []

    def flaky(self):
        if not failures:
            failures.append(True)
            raise OSError('transient proof key read failure')
        return real_secret(self)

    monkeypatch.setattr(TierStore, '_secret', flaky)
    caplog.clear()
    assert not store.publish(stale_generation, old, {'rows': {'stale': 'body'}})
    assert store.path.read_bytes() == signed, '验证未完成时不得改写文档'
    assert store._secret() == key, '验证未完成时不得重建 key'
    assert 'cannot verify' in caplog.text

    # 一次性故障恢复后：旧边界仍被 watermark 拒绝，新文档原样保留，新 token 能继续写。
    recovered, _ = store.load(new)
    assert not store.publish(recovered, old, {'rows': {'stale': 'body'}})
    assert store.path.read_bytes() == signed
    assert store.load(new)[1]['rows'] == {'fresh': 'body'}
    recovered, _ = store.load(new)
    assert store.publish(recovered, new, {'next': 10, 'rows': {'fresh': 'body'}})


def test_a_document_unreadable_at_load_cannot_be_republished_in_the_same_round(tmp_path, monkeypatch):
    store = TierStore(tmp_path, _identity())
    authority = {'available': True, 'historyFloor': 0}
    generation, _ = store.load(authority)
    assert store.publish(generation, authority, {'rows': {'event:a': {}}})
    real_secret = TierStore._secret

    def unavailable(self):
        raise OSError('document verification unavailable')

    monkeypatch.setattr(TierStore, '_secret', unavailable)
    generation, saved = store.load(authority)
    assert saved == {}, '读不到的文档不提供任何候选'
    monkeypatch.setattr(TierStore, '_secret', real_secret)  # 读恢复了，但本轮没有已验证的起点
    assert not store.publish(generation, authority, {'rows': {'event:b': {}}})
    assert list(store.load(authority)[1]['rows']) == ['event:a']


def test_day_week_month_are_exclusive_age_bands():
    now = datetime.now().astimezone()
    for age, scale in ((0, 'day'), (8, 'week'), (35, 'month')):
        period, = harness_digest._bands(now - timedelta(days=age))
        assert period[0] == scale


def test_native_fixture_selects_today_week_and_month(tmp_path):
    import os
    import shutil
    import pytest
    from pet.harness_client import HarnessClient
    from tests.test_harness_client_support import child_env, harness_binary, isolated, make_identity, write_script

    source = os.getenv('C4_TIER_FIXTURE')
    if not source or not harness_binary():
        pytest.skip('requires native fixture and isolated Harness')
    root = tmp_path / 'store'
    shutil.copytree(Path(source), root)
    script = write_script(tmp_path, [])
    identity = make_identity('session:c4-benchmark')
    with isolated(tmp_path), HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script),
            approval='allow', extra_args=['--workspace-id', 'workspace:c4', '--test-tools',
                                          '--test-retention-seconds', '5184000']) as client:
        refs, _, metadata = harness_digest._references(client, identity, paged=True)
        rendered = harness_digest.render(client, identity)
        assert any(period[0] == 'week' for ref in refs for period in harness_digest._bands(ref.at)), (refs, metadata)
        assert 'WEEK_RARE_BRASS_704' in rendered and 'MONTH_RARE_FERN_613' in rendered
        assert all(f'"{name}"' in rendered for name in ('day', 'week', 'month'))
        assert 'NEVER_PRESENT_000' not in rendered
        store = harness_digest._tier_store(client, identity)
        saved = json.loads(store.path.read_text(encoding='utf-8'))
        assert saved['rows'] and saved['boundary']['available']
