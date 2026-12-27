from pet.assistant import harness_context, harness_digest
from pet.harness_client import HarnessClient, Submission
from tests.test_harness_client_support import child_env, harness_binary, isolated, make_identity, write_script


def test_cache_write_failure_does_not_veto_authoritatively_reviewed_excerpt(tmp_path, caplog, monkeypatch):
    identity = make_identity('session:c4-cache-fault')
    marker = 'CACHE_FAULT_REVIEWED_RESULT'
    script = write_script(tmp_path, [{'text': 'ok', 'finishReason': 'stop'}])
    with isolated(tmp_path), HarnessClient.open_stdio(str(tmp_path / 'store'), binary=str(harness_binary()),
            env=child_env(tmp_path), script=str(script), approval='allow',
            extra_args=['--workspace-id', 'workspace:c4']) as client:
        client.attach(identity)
        context = harness_context.build({}, user_text=marker, original_user_text=marker)
        client.submit(Submission(identity, 'submission:c4-cache-fault', harness_context.payload_for(context)))
        client.wait_for_terminal(identity, timeout=40)

        def fail(*args):
            raise OSError('injected cache publication failure')

        monkeypatch.setattr(harness_digest.TierStore, 'publish', fail)
        assert marker in harness_digest.render(client, identity)
        assert 'cache publication failed' in caplog.text
        assert 'digest unavailable' not in caplog.text


def test_cache_uses_store_version_and_isolated_branch_scope(tmp_path):
    from dataclasses import replace

    identity = make_identity('session:c4-cache-scope')
    main = harness_digest.TierStore(tmp_path, identity)
    child = harness_digest.TierStore(tmp_path / '..' / tmp_path.name, replace(identity, branch_id='branch:new'))
    old = {'available': True, 'historyFloor': 1, 'forgetRevision': 1}
    new = dict(old, forgetRevision=2)
    old_generation, _ = main.load(old)
    assert main.publish(old_generation, old, {'rows': {'old': {}}})
    child_generation, _ = child.load(new)
    assert child.publish(child_generation, new, {'rows': {'new': {}}})
    fresh_generation, _ = main.load(new)
    assert main.publish(fresh_generation, new, {'rows': {'fresh': {}}})
    # 同一份盘上文档、旧边界：CAS token 是当前的，仍被 watermark 拒绝。
    stale_generation, _ = main.load(old)
    assert not main.publish(stale_generation, old, {'rows': {'old': {}}})
    assert main.load(old)[1] == {}
    assert main.load(new)[1]['rows'] == {'fresh': {}}
    assert child.load(new)[1]['rows'] == {'new': {}}
