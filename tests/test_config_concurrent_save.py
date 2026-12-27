from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pet import config as config_mod
from pet import config_write_lock as cwl
from pet.config import Config


_CHILD = """
import json, sys
from pet.config import Config
cfg = Config(base=sys.argv[1])
print('ready', flush=True)
for line in sys.stdin:
    action = json.loads(line)
    if action['op'] == 'reset':
        ok = cfg.reset_to_defaults()
    else:
        for path, value in action.get('set', []):
            node = cfg.data
            for key in path[:-1]:
                node = node.setdefault(key, {})
            node[path[-1]] = value
        for path in action.get('delete', []):
            node = cfg.data
            for key in path[:-1]:
                node = node[key]
            node.pop(path[-1], None)
        ok = cfg.save()
    print(json.dumps(ok), flush=True)
"""


@pytest.fixture
def writers(tmp_path):
    seed = Config(base=tmp_path)
    seed.data['character_aliases'] = {'removed': 'old', 'kept': 'keep'}
    seed.set('weather_city', 'old city')
    assert seed.save()
    processes = []

    def start():
        process = subprocess.Popen(
            [sys.executable, '-u', '-c', _CHILD, str(tmp_path)],
            cwd=Path(__file__).resolve().parents[1], env={**os.environ, 'DSH_PET_INSTANCE': ''},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8',
        )
        processes.append(process)
        assert process.stdout.readline().strip() == 'ready'
        return process

    yield seed, start
    for process in processes:
        process.stdin.close()
        process.wait(timeout=20)
        assert process.returncode == 0, process.stderr.read()


def _commit(process, **action):
    process.stdin.write(json.dumps({'op': 'save', **action}) + '\n')
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def _disk(cfg):
    return json.loads(cfg.path.read_text(encoding='utf-8'))


def test_subprocess_disjoint_and_same_key_commit_order(writers):
    cfg, start = writers
    first, second = start(), start()
    assert _commit(first, set=[(['weather_city'], 'first'), (['on_top'], False)])
    assert _commit(second, set=[(['weather_city'], 'second'), (['no_move'], True)])
    raw = _disk(cfg)
    assert raw['weather_city'] == 'second'
    assert raw['on_top'] is False
    assert raw['no_move'] is True


def test_subprocess_nested_chat_and_deletion(writers):
    cfg, start = writers
    first, second = start(), start()
    provider = ['chat', 'providers', 'openai-main']
    assert _commit(first, set=[(provider + ['model'], 'first-model'),
                               (provider + ['new_object', 'first'], 1)],
                   delete=[['character_aliases', 'removed']])
    assert _commit(second, set=[(provider + ['timeout'], 33),
                               (provider + ['new_object', 'second'], 2),
                               (['character_aliases', 'new'], 'new name')])
    raw = _disk(cfg)
    assert raw['chat']['providers']['openai-main']['model'] == 'first-model'
    assert raw['chat']['providers']['openai-main']['timeout'] == 33
    assert raw['chat']['providers']['openai-main']['new_object'] == {'first': 1, 'second': 2}
    assert raw['character_aliases'] == {'kept': 'keep', 'new': 'new name'}


def test_subprocess_reset_rejects_old_dirty_snapshot(writers):
    cfg, start = writers
    old, resetter = start(), start()
    assert _commit(resetter, op='reset')
    after = cfg.path.read_bytes()
    assert not _commit(old, set=[(['weather_city'], 'late city')])
    assert cfg.path.read_bytes() == after
    assert _disk(cfg)['weather_city'] == ''


def test_deleted_default_not_restored_by_reload_or_normalize(tmp_path):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    other = Config(base=tmp_path)
    cfg.data.pop('click_sound_volume')
    assert cfg.save()
    assert 'click_sound_volume' not in _disk(cfg)
    other.reload()
    other.set('on_top', False)
    assert other.save()
    assert 'click_sound_volume' not in _disk(cfg)


def test_failed_save_keeps_changes_for_retry(tmp_path, monkeypatch):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    other = Config(base=tmp_path)
    cfg.set('on_top', False)
    real = config_mod.atomic_replace_with_retry
    with monkeypatch.context() as patch:
        patch.setattr(config_mod, 'atomic_replace_with_retry',
                      lambda *args: (_ for _ in ()).throw(OSError('injected')))
        assert cfg.save() is False
    other.set('no_move', True)
    assert other.save()
    assert cfg.get('on_top') is False
    monkeypatch.setattr(config_mod, 'atomic_replace_with_retry', real)
    assert cfg.save()
    assert _disk(cfg)['on_top'] is False
    assert _disk(cfg)['no_move'] is True
    assert not list(cfg.dir.glob('*.tmp'))


@pytest.mark.parametrize('broken', [b'{bad', b'[]', b'\xff\xfe'])
def test_broken_disk_refused_and_preserved(tmp_path, broken):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    cfg.path.write_bytes(broken)
    cfg.set('on_top', False)
    assert cfg.save() is False
    assert cfg.path.read_bytes() == broken
    assert cfg.get('on_top') is False


def test_lock_failure_and_secret_redaction(tmp_path, monkeypatch):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    provider = cfg.data['chat']['providers']['openai-main']
    provider['api_key'] = 'memory-only-api'
    provider['vision_api_key'] = 'memory-only-vision'
    cfg.set('on_top', False)
    with monkeypatch.context() as patch:
        def timeout(*args, **kwargs):
            raise cwl.WriteLockTimeout('injected timeout')
        patch.setattr(cwl, 'config_write_lock', timeout)
        assert cfg.save() is False
    assert cfg.save()
    assert cfg.data['chat']['providers']['openai-main']['api_key'] == 'memory-only-api'
    assert 'memory-only' not in cfg.path.read_text(encoding='utf-8')


def test_normalization_and_repeated_deletion(tmp_path):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    cfg.data['quiet_minutes_default'] = -9
    assert cfg.save()
    assert _disk(cfg)['quiet_minutes_default'] >= 0
    cfg.data.pop('quiet_minutes_default')
    cfg.set('weather_city', 'city')
    assert cfg.save()
    assert cfg.save()
    assert 'quiet_minutes_default' not in _disk(cfg)


def test_reset_partial_failure_is_safe_and_retryable(tmp_path, monkeypatch):
    cfg = Config(base=tmp_path)
    cfg.set('weather_city', 'old city')
    assert cfg.save()
    old = Config(base=tmp_path)
    before = cfg.path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(config_mod, 'atomic_replace_with_retry',
                      lambda *args: (_ for _ in ()).throw(OSError('injected')))
        assert cfg.reset_to_defaults() is False
    assert cfg.get('weather_city') == 'old city'
    assert cfg.path.read_bytes() == before
    old.set('weather_city', 'late city')
    assert old.save() is False
    assert cfg.reset_to_defaults()
    assert _disk(cfg)['weather_city'] == ''


def test_first_save_race_only_commits_changed_keys(tmp_path):
    first, second = Config(base=tmp_path), Config(base=tmp_path)
    first.set('no_move', True)
    second.set('on_top', False)
    assert first.save()
    assert second.save()
    assert _disk(first)['no_move'] is True
    assert _disk(first)['on_top'] is False


def test_legacy_schema_migration_still_persists(tmp_path):
    cfg = Config(base=tmp_path)
    cfg.dir.mkdir(parents=True)
    cfg.path.write_text(json.dumps({'version': 1, 'scale': 999,
                                    'chat_enabled': False, 'chat_model': 'legacy-model'}),
                        encoding='utf-8')
    cfg = Config(base=tmp_path)
    assert cfg.save()
    raw = _disk(cfg)
    assert raw['version'] == 4
    from pet import pet_profiles

    assert 'scale' not in raw
    assert pet_profiles.read_slot_profile(cfg.dir, 0).value('scale') == cfg.get('scale')
    assert raw['chat']['enabled'] is False
    assert raw['chat']['providers']['openai-main']['model'] == 'legacy-model'
    assert 'chat_model' not in raw


def test_real_subprocess_lock_timeout_preserves_dirty(writers):
    cfg, _start = writers
    script = """
import sys
from pet.config_write_lock import config_write_lock
with config_write_lock(sys.argv[1]):
    print('locked', flush=True)
    sys.stdin.readline()
"""
    holder = subprocess.Popen(
        [sys.executable, '-u', '-c', script, str(cfg.dir)],
        cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
    try:
        assert holder.stdout.readline().strip() == 'locked'
        before = cfg.path.read_bytes()
        cfg.set('on_top', False)
        assert cfg.save() is False
        assert cfg.get('on_top') is False
        assert cfg.path.read_bytes() == before
    finally:
        holder.stdin.close()
        holder.wait(timeout=20)
        assert holder.returncode == 0, holder.stderr.read()
    assert cfg.save()
    assert _disk(cfg)['on_top'] is False


def test_nested_directory_lock_save_is_reentrant(tmp_path):
    cfg = Config(base=tmp_path)
    with cwl.config_write_lock(cfg.dir):
        assert cfg.save()


def test_partial_reset_cannot_be_laundered_by_reload(tmp_path, monkeypatch):
    cfg = Config(base=tmp_path)
    cfg.set('weather_city', 'old city')
    assert cfg.save()
    old = Config(base=tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(config_mod, 'atomic_replace_with_retry',
                      lambda *args: (_ for _ in ()).throw(OSError('injected')))
        assert cfg.reset_to_defaults() is False
    before = cfg.path.read_bytes()
    old.reload()
    old.set('on_top', False)
    assert old.save() is False
    fresh = Config(base=tmp_path)
    assert fresh.save() is False
    assert cfg.path.read_bytes() == before
    assert fresh.reset_to_defaults()
    assert Config(base=tmp_path).get('weather_city') == ''


@pytest.mark.parametrize('phase', ['begin', 'config', 'complete'])
def test_reset_each_write_failure_is_recoverable(tmp_path, monkeypatch, phase):
    cfg = Config(base=tmp_path)
    cfg.set('weather_city', 'old city')
    assert cfg.save()
    before = cfg.path.read_bytes()
    real_write = cwl.atomic_write_json
    calls = 0
    with monkeypatch.context() as patch:
        def write(path, data):
            nonlocal calls
            calls += 1
            if (phase == 'begin' and calls == 1 or
                    phase == 'complete' and calls == 2):
                raise cwl.AtomicWriteFailed('injected sidecar failure')
            return real_write(path, data)
        patch.setattr(cwl, 'atomic_write_json', write)
        if phase == 'config':
            patch.setattr(config_mod, 'atomic_replace_with_retry',
                          lambda *args: (_ for _ in ()).throw(OSError('injected')))
        assert cfg.reset_to_defaults() is False
    assert cfg.get('weather_city') == 'old city'
    if phase != 'complete':
        assert cfg.path.read_bytes() == before
    if phase != 'begin':
        assert Config(base=tmp_path).save() is False
    assert cfg.reset_to_defaults()
    assert Config(base=tmp_path).get('weather_city') == ''


@pytest.mark.parametrize('token', [7, 'old-token'])
def test_legacy_generation_sidecar_compatible(tmp_path, token):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    sidecar = cfg.dir / '.config-reset-generations.json'
    sidecar.write_text(json.dumps({'version': 1, 'generations': {'config.json': token}}),
                       encoding='utf-8')
    fresh = Config(base=tmp_path)
    assert fresh.save()
    assert fresh.reset_to_defaults()
    assert json.loads(sidecar.read_text(encoding='utf-8'))['version'] == 2


@pytest.mark.parametrize('value', [True, -1, None, {}, {'token': 'x', 'pending': 1}])
def test_invalid_generation_sidecar_refuses_every_write(tmp_path, value):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    sidecar = cfg.dir / '.config-reset-generations.json'
    sidecar.write_text(json.dumps({'version': 2, 'generations': {'config.json': value}}),
                       encoding='utf-8')
    before = cfg.path.read_bytes(), sidecar.read_bytes()
    assert cfg.save() is False
    assert cfg.reset_to_defaults() is False
    assert (cfg.path.read_bytes(), sidecar.read_bytes()) == before


def test_dirty_config_reload_cannot_rebind_to_completed_reset(tmp_path):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    old = Config(base=tmp_path)
    old.set('weather_city', 'draft')
    assert cfg.reset_to_defaults()
    before = cfg.path.read_bytes()
    old.reload()
    assert old.save() is False
    assert old.get('weather_city') == 'draft'
    assert cfg.path.read_bytes() == before


def test_click_sound_legacy_path_save_reload_preserves_custom_pack(tmp_path):
    cfg = Config(base=tmp_path)
    cfg.dir.mkdir(parents=True)
    cfg.path.write_text(json.dumps({'version': 4, 'click_sound_path': 'custom.wav'}),
                        encoding='utf-8')
    cfg = Config(base=tmp_path)
    expected = {'kind': 'file', 'id': 'custom', 'path': 'custom.wav'}
    assert cfg.get('click_sound_pack') == expected
    assert cfg.save()
    from pet.settings_slot_config import route_settings_config

    assert route_settings_config(Config(base=tmp_path, instance_id='slot-0')).get('click_sound_pack') == expected
    assert 'click_sound_path' not in _disk(cfg)


def test_provider_ref_migration_persists_without_plaintext(tmp_path, monkeypatch):
    class Store:
        def get(self, ref):
            return ''

        def set(self, ref, value):
            return True
    monkeypatch.setattr('pet.chat.models.SecretStore', Store)
    cfg = Config(base=tmp_path)
    cfg.dir.mkdir(parents=True)
    cfg.path.write_text(json.dumps({'version': 4, 'chat': {'providers': {
        'custom': {'api_key_ref': 'provider/openai-main',
                   'vision_api_key': 'fake-test-secret'}}}}), encoding='utf-8')
    cfg = Config(base=tmp_path)
    assert cfg.save()
    provider = _disk(cfg)['chat']['providers']['custom']
    assert provider['api_key_ref'] == 'provider/custom'
    assert provider['vision_api_key_ref'] == 'provider/custom/vision'
    assert 'fake-test-secret' not in cfg.path.read_text(encoding='utf-8')


def test_reload_save_gap_keeps_other_commit(tmp_path):
    cfg = Config(base=tmp_path)
    assert cfg.save()
    other = Config(base=tmp_path)
    cfg.reload()
    other.set('no_move', True)
    assert other.save()
    cfg.set('on_top', False)
    assert cfg.save()
    assert _disk(cfg)['no_move'] is True


TRUST_KEY = 'chat_agent_exec_trust_mode'


def test_persisted_authorization_follows_the_committed_payload(tmp_path):
    """P0-1（复审第二轮）：授权键的已落盘快照必须来自**本次提交的 payload**。

    复现序列：A 的内存与基线都是 ``always``；B 已经把磁盘改成 ``confirm``；A 没有
    reload，只保存一个**无关**设置。三方合并正确地保留了磁盘那份 ``confirm``（刚写出
    的文件就是 confirm），但保存成功后基线被内存那份（``always``）覆盖——于是
    ``persisted_get`` 继续宣称"已落盘的是 always"，运行态跟着它免确认执行。

    授权键的已持久化快照因此不能复用「编辑差异基线」：基线回答的是"本地改了什么"，
    而授权要问"磁盘上现在是哪一档"。
    """
    instance_a = Config(base=tmp_path)
    instance_a.set(TRUST_KEY, 'always')
    assert instance_a.save() is True
    assert instance_a.persisted_get(TRUST_KEY) == 'always'

    # 另一个入口（独立设置进程）把免确认关掉
    instance_b = Config(base=tmp_path)
    instance_b.set(TRUST_KEY, 'confirm')
    assert instance_b.save() is True

    # A 没 reload：只保存一个无关设置（op 与授权无关）
    instance_a.set('on_top', not instance_a.get('on_top'))
    assert instance_a.save() is True

    assert _disk(instance_a)[TRUST_KEY] == 'confirm', "三方合并应保留磁盘上那份"
    assert instance_a.persisted_get(TRUST_KEY) == 'confirm', (
        "刚写出的文件是 confirm，运行态却还在说已落盘的是 always")


def test_persisted_authorization_keeps_the_committed_value_after_a_failed_save(tmp_path, monkeypatch):
    """写盘失败不许把授权快照推到内存草稿上（仍是磁盘那一档 = 未授权）。"""
    cfg = Config(base=tmp_path)
    assert cfg.save() is True
    cfg.set(TRUST_KEY, 'always')
    monkeypatch.setattr(cfg, '_write_save_payload',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('disk full')))
    assert cfg.save() is False
    assert cfg.persisted_get(TRUST_KEY) == 'confirm'
    assert cfg.get(TRUST_KEY) == 'always', "失败要保留草稿供重试"


# ------------------------------------------------------------ 复审三审 P0-1：读不到就撤权
def _hold_write_lock(monkeypatch, config_dir, *, budget=10.0):
    """让**另一个线程**真的占住目录写锁，并把被测代码的等锁上限压到 50ms。

    为什么不是替身锁：这里要验证的正是"撞上锁超时"这条真实失败路径（同进程另一个
    线程不是重入，内核锁照常冲突）。只改 timeout/poll，锁语义一个字没动。
    返回一个释放函数（用例必须调用，否则持锁线程会挂住）。
    """
    real_lock = cwl.config_write_lock
    held = threading.Event()
    release = threading.Event()

    def hold():
        with real_lock(config_dir):
            held.set()
            release.wait(budget)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(budget), "用例前置：持锁线程没起来"
    monkeypatch.setattr(
        cwl, 'config_write_lock',
        lambda directory, **kw: real_lock(directory, timeout=0.05, poll=0.01))

    def stop():
        release.set()
        thread.join(budget)

    return stop


def _auto_approved(config) -> bool:
    """跑一次生产形态的确认面，返回"这次执行**没弹卡**、被自动批准了"。

    ``TrustConfirmBroker`` 每次 ``ask()`` 现读 ``trust_active(config)``：档位是 always
    就直接返回 allow（内层卡片一次都不会被弹到），否则原样转发给内层。所以"内层卡片
    有没有被弹到"就是"有没有走确认卡"的机器判据，不靠读私有状态。弹了卡就替用户答
    allow，让后台线程收尾。
    """
    from pet.agent_exec import confirm as confirm_module
    from pet.chat import exec_trust as trust_module

    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: trust_module.trust_active(config),
        config_dir=str(config.dir))
    presentation = confirm_module.ConfirmPresentation(
        request_id='req-withdrawn', recipe_id='py_run_file', effective_tier=3,
        argv_display=('python.exe', '-B', 'slow.py'), cwd_role='workspace_root',
        timeout_s=60, title='确认执行', risk_lines=confirm_module.risk_lines_for(3))
    box: dict = {}

    def run() -> None:
        box['decision'] = broker.ask(
            presentation, request_digest='digest-withdrawn',
            window=confirm_module.ConfirmDeadline(10.0), on_shown=lambda: None)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(5.0)
    if thread.is_alive():      # 弹了卡，正等用户：答 allow 放行
        assert inner.ask_count == 1, "确认卡应当恰好弹一次"
        assert inner.answer(presentation.request_id, confirm_module.DECISION_ALLOW)
        thread.join(20.0)
    assert not thread.is_alive(), "确认面没有被放行（ask 卡住了）"
    decision = box.get('decision')
    return inner.ask_count == 0 and decision is not None and \
        decision.decision == confirm_module.DECISION_ALLOW


def test_an_authorization_refresh_failure_withdraws_the_old_always(tmp_path, monkeypatch):
    """刷新撞锁失败 = 授权**不可确认** → 运行态回落到确认卡，不许借用旧 always。

    复现：磁盘已经被外部改成 ``confirm``，本进程刷新撞上锁超时。旧实现返回 False 却
    把 ``always`` 快照留着，于是 broker 继续自动批准；等锁放开也没有下一次机会——下一次
    读到的值与"已提交"相同，没人会再动它。
    """
    from pet.chat.exec_trust import trust_active

    cfg = Config(base=tmp_path)
    cfg.set(TRUST_KEY, 'always')
    assert cfg.save() is True
    assert trust_active(cfg) is True
    assert _auto_approved(cfg) is True, "用例对照：always 档下这次执行不弹卡"

    other = Config(base=tmp_path)
    other.set(TRUST_KEY, 'confirm')
    assert other.save() is True

    stop = _hold_write_lock(monkeypatch, cfg.dir)
    try:
        assert cfg.refresh_persisted_authorization() is False, "撞锁必须如实返回失败"
    finally:
        stop()

    assert cfg.persisted_get(TRUST_KEY) == 'confirm', "读不出来就不算授权（不许留用旧 always）"
    assert trust_active(cfg) is False, "运行态必须回落到逐条确认（下一次 ask 走确认卡）"
    assert _auto_approved(cfg) is False, "撤权之后下一次 ask 仍然被自动批准了（等于没撤）"
    # 锁放开后再读一次：撤销是"读不到"的后果，不是永久降级
    assert cfg.refresh_persisted_authorization() is True
    assert cfg.persisted_get(TRUST_KEY) == 'confirm'
    assert trust_active(cfg) is False


def test_a_failed_reload_withdraws_the_authorization_as_well(tmp_path, monkeypatch):
    """普通 ``reload()`` 的失败出口同一条规则：不撤权就等于"读不出来=仍有授权"。"""
    from pet.chat.exec_trust import trust_active

    cfg = Config(base=tmp_path)
    cfg.set(TRUST_KEY, 'always')
    assert cfg.save() is True
    assert trust_active(cfg) is True

    stop = _hold_write_lock(monkeypatch, cfg.dir)
    try:
        assert cfg.reload() is False
    finally:
        stop()

    assert cfg.persisted_get(TRUST_KEY) == 'confirm'
    assert trust_active(cfg) is False

    assert cfg.reload() is True
    assert cfg.persisted_get(TRUST_KEY) == 'always', (
        '撤销只跟「这次读不到」走：锁放开读到 always，运行态照实恢复')


# ------------------------------------------------------------ 复审三审 P0-2：reset 部分成功
def test_a_partial_reset_still_records_the_default_authorization(tmp_path, monkeypatch):
    """reset 的授权快照必须跟着**主配置原子替换**更新，不能等代次侧车收尾。

    侧车（``pending=False``）写在主配置之后：它失败时磁盘上已经是默认 ``confirm``，
    而 ``reset_to_defaults`` 会把内存回滚成旧的 ``always``。旧实现把授权快照也拖在
    侧车后面，于是这次失败留下"盘上撤权、运行态仍免确认"。侧车失败照样如实报告
    reset 未完全完成。
    """
    from pet.chat.exec_trust import trust_active

    cfg = Config(base=tmp_path)
    cfg.set(TRUST_KEY, 'always')
    assert cfg.save() is True
    assert trust_active(cfg) is True

    real_write = cwl.atomic_write_json
    sidecar_failures = []

    def failing_sidecar(path, data):
        pending = [g.get('pending') for g in data['generations'].values()] \
            if isinstance(data, dict) and isinstance(data.get('generations'), dict) else []
        if pending and not any(pending):
            sidecar_failures.append(str(path))
            raise OSError('测试：代次侧车写失败')
        return real_write(path, data)

    monkeypatch.setattr(cwl, 'atomic_write_json', failing_sidecar)

    assert cfg.reset_to_defaults() is False, "侧车失败必须如实报告 reset 未完全完成"
    assert len(sidecar_failures) == 1, "用例前提：失败点是 reset 的收尾那次侧车写"
    assert _disk(cfg)[TRUST_KEY] == 'confirm', "主配置已经原子替换成默认"
    assert cfg.persisted_get(TRUST_KEY) == 'confirm', (
        "磁盘上已是默认 confirm，授权快照却还停在 reset 前的 always")
    assert trust_active(cfg) is False
