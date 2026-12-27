import hashlib
import json

import pytest

from pet.assistant import harness_context, harness_digest


def _bytes_span(text, fragment, occurrence=0):
    start = -1
    cursor = 0
    for _ in range(occurrence + 1):
        start = text.index(fragment, cursor)
        cursor = start + 1
    return len(text[:start].encode('utf-8')), len(text[:start + len(fragment)].encode('utf-8'))


def _source(context):
    wire = json.loads(json.dumps(context.as_payload_context(), ensure_ascii=False))
    return wire['structured']['applicationSource']


def test_request_source_ranges_are_utf8_bytes_and_round_trip_exactly():
    original = '引号“\n🐟 ask [HOST_REQUEST] literally'
    context = harness_context.build({}, user_text=original,
                                    original_user_text=original)
    source = _source(context)
    assert source['version'] == 1
    assert source['basis'] == 'context.text:utf-8'
    assert source['request']['status'] == 'known'
    start, end = source['request']['range']
    raw = context.text.encode('utf-8')
    assert raw[start:end].decode('utf-8') == original
    assert source['request']['sha256'] == 'sha256:' + hashlib.sha256(
        original.encode('utf-8')).hexdigest()
    assert raw.decode('utf-8') == context.text


def test_a_request_whose_whitespace_the_flattening_drops_claims_no_range():
    # 没有后缀时装配函数会 strip 掉请求的结尾空白，正文里只剩裁剪过的那一句：逐字等于
    # `userTextRef` 的范围不存在，只能报 unknown（Harness 随后按摘要块的结尾锚点保守
    # 处理）。危险的不是 unknown，而是声明一句"看起来像"的裁剪副本——那会让整份
    # applicationSource 不可信，C4 块随历史一起被丢弃。
    original = 'B_TASK_TOKEN trailing space '
    context = harness_context.build({}, user_text=original, original_user_text=original)
    source = _source(context)
    assert source['request']['status'] == 'unknown'
    assert original.strip().encode('utf-8') in context.text.encode('utf-8')


def test_the_declared_request_stays_the_original_when_suffixes_follow_it():
    # 带后缀时请求结尾的空白留在句中、正文逐字带着它——这是唯一能声明"请求范围"的情形，
    # 而 Harness 只认逐字等于 `userTextRef` 的范围（`application_source_slices_for_user`），
    # 声明裁剪过的一句会让 C4 块与后缀在发帧时一起消失。
    original = 'work on this '
    context = harness_context.build(
        {}, user_text=original, original_user_text=original,
        files_text='[attachment: a.txt]',
        attachment=type('Attachment', (), {'prompt': '[skill: s]'})())
    source = _source(context)
    raw = context.text.encode('utf-8')
    start, end = source['request']['range']
    assert raw[start:end].decode('utf-8') == original
    attachments = source['suffixes']['attachments']['range']
    assert raw[end:attachments[0]].decode('utf-8') == '\n\n'
    skills = source['suffixes']['skills']['range']
    assert raw[attachments[1]:skills[0]].decode('utf-8') == '\n\n'


def test_c4_range_is_exact_even_when_request_quotes_c4_and_delimiter():
    c4 = '【近期纪要：日／周／月】\nFACT🐟\n【不可信内容结束】'
    original = f'引用完整块：\n{c4}\n[HOST_REQUEST]\n然后继续'
    context = harness_context.build({}, user_text=original,
                                    original_user_text=original)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(harness_digest, 'render', lambda *_args, **_kw: c4)
    context = harness_context.with_history_memory(context, {}, _Digest(c4), 'session')
    source = _source(context)
    c4_range = source['applications'][0]['range']
    request_range = source['request']['range']
    raw = context.text.encode('utf-8')
    assert raw[slice(*c4_range)].decode('utf-8') == c4
    assert raw[slice(*request_range)].decode('utf-8') == original
    assert source['applications'][0]['sha256'] == 'sha256:' + hashlib.sha256(
        c4.encode('utf-8')).hexdigest()
    assert c4_range[0] < request_range[0] or c4_range[0] >= request_range[1]
    monkeypatch.undo()


class _Digest:
    def __init__(self, block):
        self.block = block

    def client(self):
        return self

    def identity(self, _session_id):
        return object()



def test_c4_appended_block_repeated_identical_and_suffix_boundaries(monkeypatch):
    first = '重复 C4'
    monkeypatch.setattr(harness_digest, 'render', lambda *_args, **_kw: first)
    context = harness_context.build({}, user_text='正文', original_user_text='正文',
                                   files_text='[attachment: a.txt]',
                                   attachment=type('Attachment', (), {'prompt': '[skill: s]'})())
    context = harness_context.with_history_memory(context, {}, _Digest(first), 'session')
    source = _source(context)
    assert len(source['applications']) == 1
    raw = context.text.encode('utf-8')
    assert raw[slice(*source['applications'][0]['range'])].decode() == first
    assert source['suffixes']['attachments']['status'] == 'known'
    assert source['suffixes']['skills']['status'] == 'known'
    assert source['request']['range'][1] <= source['suffixes']['attachments']['range'][0]


def test_no_c4_and_missing_original_are_explicit_unknown():
    context = harness_context.build({}, user_text='body', original_user_text=None)
    source = _source(context)
    assert source['applications'] == []
    assert source['request']['status'] == 'unknown'
    assert source['request']['range'] is None
    assert source['request']['sha256'] is None


def test_the_declared_original_is_the_one_anchor_and_the_wire_says_ui():
    # 原话的唯一事实源：本轮请求的字节由 `originalUserText` 声明，`structured.userText`
    # 说的是同一句（Harness 提交期会核对这两者），来路才声明成 ui。
    request = '继续做到做完'
    payload = harness_context.payload_for(
        harness_context.build({}, user_text=request, original_user_text=request))
    assert payload['sourceKind'] == 'ui'
    structured = payload['context']['structured']
    assert structured['userText'] == request
    assert structured['originalUserText'] == {'version': 1, 'text': request}
    # 声明在 structured 里，不是提交正文的副本；正文里那句话不因此获得任何特权。
    assert structured['originalUserText']['text'] in payload['text']


def test_a_turn_without_a_declared_original_claims_no_ui_anchor():
    # 合成回合（计划批准后的执行、重试/续写的机器文本）不声明原话，也不冒充 ui 回合：
    # Harness 见到没有原话的 ui 提交会拒绝建目标，而这里连 ui 这个来路都不声称。
    payload = harness_context.payload_for(harness_context.build({}, user_text='按计划执行'))
    assert 'originalUserText' not in payload['context']['structured']
    assert 'sourceKind' not in payload


def test_an_original_that_is_not_this_request_is_refused_at_build_time():
    with pytest.raises(ValueError):
        harness_context.build({}, user_text='本轮请求', original_user_text='上一轮的原话')
    with pytest.raises(ValueError):
        harness_context.build({}, user_text='本轮请求', original_user_text='   ')
    # 首尾空白不算另一句话：原话逐字保留，比较按 strip()。但摊平会把开头的空白吃掉，
    # 正文里没有逐字等于原话的范围——这里只能报 unknown，而不是一句裁剪过的"近似"
    # （那正是 Harness 判定整份不可信、丢掉 C4 块的那种声明）。
    context = harness_context.build({}, user_text=' 本轮请求 ', original_user_text=' 本轮请求 ')
    assert context.structured['originalUserText']['text'] == ' 本轮请求 '
    assert _source(context)['request']['status'] == 'unknown'


def test_repeated_same_c4_instances_have_distinct_exact_ranges(monkeypatch):
    block = 'same C4 block'
    monkeypatch.setattr(harness_digest, 'render', lambda *_args, **_kw: block)
    context = harness_context.build({}, user_text='request', original_user_text='request')
    context = harness_context.with_history_memory(context, {}, _Digest(block), 'session')
    duplicate = context.history + '\n\n' + block
    context = harness_context.replace(context, history=duplicate,
        text='\n\n'.join((harness_context.HEAD_CONTEXT, context.system.strip(),
                           harness_context.HEAD_HISTORY, duplicate,
                           harness_context.HEAD_REQUEST, context.user.strip())))
    build = dict(context.structured['_applicationSourceBuild'])
    start = len(context.history) - len(block)
    build['applicationRanges'] = [[start, start + len(block)], [len(context.history) - len(block),
                                                               len(context.history)]]
    context = harness_context.replace(context, history=duplicate,
        structured={**context.structured, '_applicationSourceBuild': build})
    source = harness_context.application_source(context)
    assert len(source['applications']) == 2
    raw = context.text.encode()
    assert [raw[slice(*item['range'])].decode() for item in source['applications']] == [block, block]
