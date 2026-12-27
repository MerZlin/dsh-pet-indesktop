from __future__ import annotations

import json

import pytest

from pet import agent_headless
from pet.assistant import turn_journal as tj
from pet.chat import providers
from tests.test_agent_headless import _make_config
from tests.test_harness_p1_headless_status import _CallsProvider


def run_calls(tmp_path, batches):
    workspace = tmp_path / 'ws'
    workspace.mkdir()
    config = _make_config(tmp_path, workspace)
    config.data['chat_agent_tool_rounds'] = 20
    result = agent_headless.run_agent(
        'complete these operations', config=config, workspace=workspace,
        provider=_CallsProvider(workspace, batches), exec_enabled=False)
    folded = tj.load_turn(config, result.session_id, result.turn_id)
    return result, folded, config


def test_different_path_success_cannot_resolve_read_failure(tmp_path):
    result, folded, _ = run_calls(tmp_path, [
        [('fs_read', {'path': 'missing.txt'})],
        [('fs_write', {'path': 'other.txt', 'content': 'ok'})],
        [('fs_read', {'path': 'other.txt'})],
    ])
    assert folded.failed_tools == 1
    assert result.exit_code == 1


def test_two_failed_paths_one_recovery_leaves_other_failure(tmp_path):
    result, _, _ = run_calls(tmp_path, [
        [('fs_read', {'path': 'a.txt'}), ('fs_read', {'path': 'b.txt'})],
        [('fs_write', {'path': 'a.txt', 'content': 'ok'})],
        [('fs_read', {'path': 'a.txt'})],
    ])
    assert result.exit_code == 1


def test_normalized_same_path_retry_survives_checkpoint(tmp_path):
    batches = [[('fs_read', {'path': './retry.txt'})]]
    batches += [[('fs_write', {'path': f'{i}.txt', 'content': 'ok'})] for i in range(12)]
    batches += [[('fs_write', {'path': 'retry.txt', 'content': 'ok'})],
                [('fs_read', {'path': 'retry.txt'})]]
    result, folded, config = run_calls(tmp_path, batches)
    assert result.exit_code == 0
    assert folded.compacted_events > 0
    calls = folded.tool_calls
    assert calls[0]['operation_id'] == calls[-1]['operation_id']
    payload = tj.journal_path(config, result.session_id, result.turn_id).read_text('utf-8')
    assert 'retry.txt' not in payload
    assert all(len(call['operation_id']) == 64 for call in calls)


@pytest.mark.parametrize('count', [25, 60])
def test_long_all_success_uses_exact_total_not_detail_limit(tmp_path, count):
    calls = [('fs_write', {'path': f'{i}.txt', 'content': 'ok'}) for i in range(count)]
    result, folded, _ = run_calls(tmp_path, [calls[i:i + 4] for i in range(0, count, 4)])
    assert folded.completed_tools == count
    assert folded.failed_tools == 0
    assert folded.omitted_calls == count - tj.MAX_TRACKED_CALLS
    assert result.exit_code == 0


def test_failure_in_omitted_details_is_conservative(tmp_path):
    calls = [('fs_write', {'path': f'{i}.txt', 'content': 'ok'}) for i in range(24)]
    calls += [('fs_read', {'path': 'missing.txt'})]
    result, folded, _ = run_calls(tmp_path, [calls[i:i + 4] for i in range(0, len(calls), 4)])
    assert folded.failed_tools == 1
    assert result.exit_code == 1


def test_operation_hash_keeps_body_in_the_digest_only(tmp_path):
    """正文**进身份、只进哈希**：同文件不同改法必须是两个身份。

    Astra 全量主审 P1（旧行为反例）：旧实现把 `content`/`old_text`/`new_text`/`patch`
    整段**排除**在身份之外，于是「a.txt 改 A→B 失败」与「a.txt 改 C→D 成功」算同一个
    操作，后者成功就把前者的失败洗掉了。正文不许落明文（身份只是 64 位十六进制），
    但必须参与摘要，否则"完全同一操作"这个前提不成立。
    """
    fingerprint = providers._operation_id
    first = fingerprint('fs_write', {'path': './a.txt', 'content': 'private-body'}, tmp_path)
    assert first and len(first) == 64
    assert first != fingerprint('fs_write', {'content': 'new-body', 'path': 'a.txt'}, tmp_path)
    # 同一份正文重新提交（真正的重试）仍是同一个身份 —— 只有"完全同一操作"才能清账。
    assert first == fingerprint('fs_write', {'content': 'private-body', 'path': 'a.txt'}, tmp_path)
    assert first != fingerprint('fs_write', {'path': 'b.txt', 'content': 'private-body'}, tmp_path)
    assert fingerprint('exec_run', {'recipe_id': 'pytest', 'params': {'args': ['a.py']}}, tmp_path) != fingerprint(
        'exec_run', {'recipe_id': 'pytest', 'params': {'args': ['b.py']}}, tmp_path)
    assert fingerprint('exec_run', {'command': 'pytest a.py'}, tmp_path) != fingerprint(
        'exec_run', {'command': 'pytest b.py'}, tmp_path)
    assert fingerprint('exec_run', {'recipe_id': 'pytest', 'params': {'target': './a.py', 'select': 'first'}}, tmp_path) != fingerprint(
        'exec_run', {'recipe_id': 'pytest', 'params': {'target': './a.py', 'select': 'second'}}, tmp_path)
    assert fingerprint('exec_run', {'recipe_id': 'pytest', 'params': {'target': './a.py'}}, tmp_path) == fingerprint(
        'exec_run', {'recipe_id': 'pytest', 'params': {'target': 'a.py'}}, tmp_path)
    # 旧行为反例的另一半：超长正文不能塌成"和短正文同一个操作"。
    huge = fingerprint('fs_write', {'path': 'a.txt', 'content': 'x' * 100000}, tmp_path)
    assert huge != first, '超长正文不许和短正文共用一个身份'
    # 无法识别（没有路径/命令这类身份锚点）→ 放弃自动清账（fail-closed）。
    assert fingerprint('fs_read', {'path': 'x' * 20000}, tmp_path) == ''
    assert fingerprint('fs_write', {'content': 'only content'}, tmp_path) == ''
    assert 'private-body' not in first
    # 正文摘要必须带类型前缀：字符串正文 `["a"]` 与列表正文 `["a"]` 不能撞成同一个身份。
    assert fingerprint('fs_write', {'path': 'a.txt', 'content': '["a"]'}, tmp_path) != fingerprint(
        'fs_write', {'path': 'a.txt', 'content': ['a']}, tmp_path)


def test_same_file_different_edit_cannot_clear_the_failure(tmp_path):
    """Astra P1 端到端：同一文件不同改法成功，不许把另一次失败的账洗掉。"""
    result, folded, _ = run_calls(tmp_path, [
        [('fs_write', {'path': 'a.txt', 'content': 'A'})],
        [('fs_edit', {'path': 'a.txt', 'old_text': 'NO-SUCH-TEXT', 'new_text': 'X'})],
        [('fs_edit', {'path': 'a.txt', 'old_text': 'A', 'new_text': 'B'})],
        [('fs_edit', {'path': 'a.txt', 'old_text': 'B', 'new_text': 'C'})],
    ])
    assert [call['ok'] for call in folded.tool_calls] == [True, False, True, True]
    assert folded.failed_tools == 1, folded.tool_calls
    assert result.exit_code == 1, '另一次成功不许当成"失败已复测通过"'


def test_identical_edit_retry_clears_the_failure_and_keeps_body_off_disk(tmp_path):
    """完全同一操作再成功一次才算复测通过；正文只进哈希、不落明文。"""
    result, folded, config = run_calls(tmp_path, [
        [('fs_edit', {'path': 'a.txt', 'old_text': 'A', 'new_text': 'B-SECRET-BODY'})],
        [('fs_write', {'path': 'a.txt', 'content': 'A'})],
        [('fs_edit', {'path': 'a.txt', 'old_text': 'A', 'new_text': 'B-SECRET-BODY'})],
    ])
    assert [call['ok'] for call in folded.tool_calls] == [False, True, True]
    assert result.exit_code == 0, (result.status, result.code)
    payload = tj.journal_path(config, result.session_id, result.turn_id).read_text('utf-8')
    assert 'B-SECRET-BODY' not in payload, '正文不许落明文'


def test_legacy_calls_without_identity_cannot_clear_failures():
    folded = tj.TurnFold(generation_terminal='completed', failed_tools=1, completed_tools=1,
        tool_calls=({'tool': 'fs_read', 'state': 'result', 'ok': False, 'code': 'missing'},
                    {'tool': 'fs_read', 'state': 'result', 'ok': True, 'code': 'ok'}))
    assert agent_headless._turn_status(folded, had_text=True, failed=False, cancelled=False)[0] == 'failed'


def test_identity_is_validated_and_checkpointed(tmp_path):
    from pet.config import Config

    journal = tj.TurnJournal(Config(base=tmp_path), session_id='identity', turn_id='turn')
    operation = 'a' * 64
    journal.note_tool_started('one', 'fs_read', operation_id=operation)
    journal.note_tool_result('one', 'fs_read', False, code='missing', operation_id=operation)
    for i in range(35):
        journal.note_model('planner', 'completed')
    loaded = tj.load_turn(journal.config, 'identity', 'turn')
    assert loaded.tool_calls[0]['operation_id'] == operation
    journal.note_tool_started('two', 'fs_read', operation_id='not-a-digest')
    journal.note_tool_result('two', 'fs_read', True, operation_id='not-a-digest')
    assert journal.fold().tool_calls[-1].get('operation_id', '') == ''
    assert 'not-a-digest' not in json.dumps(journal._payload)


def test_patch_targets_cannot_collide_into_a_shared_recovery_identity(tmp_path):
    first = providers._operation_id(
        'fs_patch', {'patch': '--- a/first.txt\n+++ b/first.txt', 'dry_run': False}, tmp_path)
    second = providers._operation_id(
        'fs_patch', {'patch': '--- a/second.txt\n+++ b/second.txt', 'dry_run': False}, tmp_path)
    assert first == second == '', '无法可靠提取目标时必须放弃自动恢复，不能按 dry_run 清账'
    folded = tj.TurnFold(generation_terminal='completed', failed_tools=1, completed_tools=1,
        tool_calls=({'tool': 'fs_patch', 'state': 'result', 'ok': False,
                     'code': 'failed', 'operation_id': first},
                    {'tool': 'fs_patch', 'state': 'result', 'ok': True,
                     'code': 'ok', 'operation_id': second}))
    assert agent_headless._turn_status(folded, had_text=True, failed=False, cancelled=False)[0] == 'failed'


def test_document_title_is_content_not_operation_identity(tmp_path):
    base = {'path': 'out.pdf', 'content': 'same'}
    first = providers._operation_id('fs_pdf_create', {**base, 'title': '标题甲'}, tmp_path)
    second = providers._operation_id('fs_pdf_create', {**base, 'title': '标题乙'}, tmp_path)
    assert first == second
    assert first != providers._operation_id(
        'fs_pdf_create', {**base, 'title': '标题甲', 'path': 'other.pdf'}, tmp_path)


def test_identity_mismatch_beyond_display_limit_marks_incomplete(tmp_path):
    from pet.config import Config

    writer = tj.TurnJournal(Config(base=tmp_path), session_id='overflow-id', turn_id='turn')
    for index in range(tj.MAX_TRACKED_CALLS):
        writer.note_tool_started(f'call-{index}', 'fs_read')
        writer.note_tool_result(f'call-{index}', 'fs_read', True)
    writer.note_tool_started('overflow', 'fs_read', operation_id='a' * 64)
    writer.note_tool_result('overflow', 'fs_read', True, operation_id='b' * 64)
    folded = writer.fold()
    assert folded.omitted_calls == 1
    assert folded.incomplete is True, '展示清单外的 started/result 身份不一致也不能漏掉'
