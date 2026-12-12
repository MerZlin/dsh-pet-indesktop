import json

from eval import cli


def ledger(tmp_path, entries):
    path = tmp_path / 'improvements.json'
    path.write_text(json.dumps({'improvements': entries}), encoding='utf-8')
    return str(path)


def entry(cell='CAP/a@attempt-1', before='fail', after='pass'):
    return {'cellId': cell, 'from': before, 'to': after,
            'reason': 'confirmed fix', 'evidence': __file__}


def diff(before='fail', after='pass'):
    return {'differences': [{'cellId': 'CAP/a@attempt-1', 'left': before, 'right': after}]}


def test_exact_improvement(tmp_path):
    assert cli._expected_improvement_check(ledger(tmp_path, [entry()]), diff())['ok']


def test_regression_cannot_be_registered_as_improvement(tmp_path):
    assert not cli._expected_improvement_check(
        ledger(tmp_path, [entry(before='pass', after='fail')]), diff('pass', 'fail'))['ok']


def test_duplicate_ledger_entries_are_invalid(tmp_path):
    assert not cli._expected_improvement_check(ledger(tmp_path, [entry(), entry()]), diff())['ok']


def test_unknown_difference_is_not_ignored(tmp_path):
    assert not cli._expected_improvement_check(
        ledger(tmp_path, [entry(cell='CAP/b@attempt-1')]), diff())['ok']


def test_unused_ledger_entry_is_not_ignored(tmp_path):
    assert not cli._expected_improvement_check(ledger(tmp_path, [entry()]), {'differences': []})['ok']


def test_reason_and_evidence_are_required(tmp_path):
    raw = entry()
    raw['evidence'] = ''
    assert not cli._expected_improvement_check(ledger(tmp_path, [raw]), diff())['ok']


def compare_case(tmp_path, *, change=None, expected_change=None, baseline_sha=True):
    import argparse
    import hashlib

    cells = [{'scenario': 'CAP', 'sample': 'a', 'attempt': 'attempt-1', 'status': 'fail'},
             {'scenario': 'CAP', 'sample': 'b', 'attempt': 'attempt-1', 'status': 'pass'}]
    left = tmp_path / 'left.json'
    right = tmp_path / 'right.json'
    left.write_text(json.dumps({'cells': cells}), encoding='utf-8')
    candidate = [dict(cell) for cell in cells]
    candidate[0]['status'] = 'pass'
    if change:
        change(candidate)
    right.write_text(json.dumps({'cells': candidate}), encoding='utf-8')
    record = entry(cell='CAP/a@attempt-1')
    if expected_change:
        expected_change(record)
    book = tmp_path / 'ledger.json'
    book.write_text(json.dumps({'leftSha256': hashlib.sha256(left.read_bytes()).hexdigest()
                               if baseline_sha else '0' * 64, 'improvements': [record]}),
                    encoding='utf-8')
    out = tmp_path / 'comparison.json'
    code = cli.cmd_compare(argparse.Namespace(left=str(left), right=str(right), out=str(out),
                                              expected_improvements=str(book)))
    return code, json.loads(out.read_text(encoding='utf-8'))


def test_real_compare_accepts_exact_accounted_improvement(tmp_path):
    code, result = compare_case(tmp_path)
    assert code == 0
    assert result['verdict']['verdict'] == 'improved'
    assert result['statisticalVerdict']['verdict'] == 'inconclusive'


def test_real_compare_rejects_wrong_baseline(tmp_path):
    code, result = compare_case(tmp_path, baseline_sha=False)
    assert code == 1
    assert not result['expectedImprovements']['ok']


def test_real_compare_rejects_unregistered_regression(tmp_path):
    code, _ = compare_case(tmp_path, change=lambda cells: cells[1].update(status='fail'))
    assert code == 1


def test_real_compare_rejects_missing_cell(tmp_path):
    code, _ = compare_case(tmp_path, change=lambda cells: cells.pop())
    assert code == 1
