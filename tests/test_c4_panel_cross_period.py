"""跨期纪要面板：原文真的不在普通历史窗口里时，C4 行必须到达 provider。

这个文件以前拿 fixture 的 10 条来源"全重放"当跨期证据：原文就在帧里的普通历史里，
所以三个 marker 各出现一次只证明历史原话在，不证明日／周／月纪要生效。这里改成
**产品自己的两段能力**造出真正的跨期窗口，仍然只有一个 loopback endpoint：

1. **第一次打开**（留存窗口十年，什么也不退留存）：P 自己 `render` 把来源与凭证写进
   缓存；然后**真的发一条 >96 字的原话**（真实 POST，带 `with_history_memory`）。
   这条 POST 同时钉住两件事：伪造的缓存正文一个字节都不出站，真实行照常重新派生
   到场。发送前把缓存文件原样保存，发送后写回——第二次打开面对一份一致的缓存。
2. **第二次打开**（留存窗口取 fixture 里第 2、3 条来源之间的那一刻）：产品开库时的
   留存清理把 `event:fixture-0/1`（月／周）的 event 行删掉、floor 越过它们，**原文
   真的离开了普通历史窗口**，凭证是第一次打开时权威自己签的。于是：

   * enabled：块里的 MONTH/WEEK 行是全帧唯一携带这两句原文的地方（`past-retention`
     行，凭证与 key 齐全）；同一帧里 day 行与那条长原话被普通历史重放，它们的行必须
     **留在候选里、不出现在块里**——长短文同一条规则，marker 各只出现一次。
   * disabled：没有块，MONTH/WEEK 的原文在帧里**完全不出现**（它已不在窗口里），
     day 与长原话仍各出现一次。

成本：两个 harness 进程（两次开库）、每轮一到两次真实 POST（answer，必要时再加
finalization），外加一次直接提交的种子回合。相比旧用例多一个进程和一次开库，换来的是
"跨期"不再是当前 10 条全重放的别名。第二次开库时留存清理在历史前留下一段洞，产品会为这段洞
写一次纪要请求（`compaction`，冻结区间、没有本轮活槽）——它属于同一回合但不携带派生块，断言
按 requestKind 把 answer/finalization 与它分开计数。

那条长原话是**上一轮的 UI 消息**：它按真实 wire 文本重放成
`背景 + [current request] + 原话`，而 C4 行的摘录是从那段原话（请求尾）切的。去重按
"这条消息最终请求的那段文字"判定（pet-loop `message_carries` 读请求标记之后的尾巴），
所以长行的摘录只出现一次：在历史里，不在块里。短来源（fixture 的日条目）走同一条规则。
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from shutil import copytree

import pytest

from pet.assistant import harness_context, harness_digest, harness_session
from pet.config import Config
from pet.harness_client import Submission
from tests.test_harness_client_support import drain_until, harness_binary, isolated
from tests.test_harness_digest_delivery import _open, _send, _wait
from tests.test_harness_digest_wire_history import provider  # noqa: F401

C4_TAG = '[c4-excerpts-v1]'
MONTH_MARK = 'MONTH_RARE_FERN_613'
WEEK_MARK = 'WEEK_RARE_BRASS_704'
DAY_MARK = '9：同机真实内容寻址样本'
LONG_HEAD = 'LONG_HEAD_611'
LONG_TAIL = 'LONG_TAIL_907'
FORGED = 'FORGED_WEEK_中🙂'
NEVER = 'NEVER_PRESENT_000'
#: 十年：第一次打开时任何一条 fixture 来源都不该被退留存。
NO_PRUNING_SECONDS = 10 * 365 * 24 * 3600


def _block_rows(text):
    """一段文本里派生块的行；只认 `[c4-excerpts-v1]` 后面的 JSON 数组。"""
    marker = str(text).find(C4_TAG)
    if marker < 0:
        return []
    try:
        rows, _ = json.JSONDecoder().raw_decode(str(text)[marker + len(C4_TAG):])
    except ValueError:
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _frame_rows(messages):
    """最终真实帧里到达的派生行。

    历史原话会被 Harness 当作普通 user 消息重放，它们的正文里也有同样的 marker；所以"某一
    段文本里出现过 marker"不能证明纪要生效，只有 C4 块 JSON 里的行才算。
    """
    return [row for message in messages for row in _block_rows(message.get('content', ''))]


class _Adapter:
    """`with_history_memory` 只问两件事：哪个 client、这个会话的 identity。"""

    def __init__(self, client, identity):
        self._client = client
        self._identity = identity

    def client(self):
        return self._client

    def identity(self, _session_id):
        return self._identity


@pytest.mark.parametrize('enabled', [False, True])
def test_c4_actual_panel_frames_use_bounded_cross_period_background(
        tmp_path, provider, monkeypatch, enabled):  # noqa: F811
    fixture = os.getenv('C4_TIER_FIXTURE')
    if not fixture or not harness_binary():
        pytest.skip('requires the native retained cross-period fixture and isolated Harness')
    url, observed = provider
    root = tmp_path / 'store'
    copytree(Path(fixture), root)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    # 每次开库的留存窗口；留存的真实清理发生在产品开库时，不是测试手改数据库。
    window = {'seconds': NO_PRUNING_SECONDS}
    with isolated(tmp_path):
        config = Config(base=tmp_path / 'config-root')
        config.set('assistant_harness_engine', harness_session.ENGINE_STDIO)
        config.set('assistant_harness_root', str(root))
        config.set('chat_agent_write_root', str(workspace))
        if not enabled:
            monkeypatch.setattr(harness_context, 'with_history_memory', lambda context, *_: context)
        launch = harness_session.HarnessAssistant

        def launch_fixture(cfg, *args, **kwargs):
            return launch(cfg, engine=harness_session.ENGINE_STDIO,
                workspace=str(workspace), approval='allow',
                args=('--workspace-id', 'workspace:c4', '--test-tools',
                    '--test-retention-seconds', str(window['seconds']),
                    '--provider', 'openai', '--base-url', url, '--model', 'fixture',
                    '--auth-mode', 'none', '--context-window', '131072',
                    '--max-output-tokens', '4096'))
        monkeypatch.setattr(harness_session, 'HarnessAssistant', launch_fixture)

        # ---- 第一次打开：缓存凭证 + 一条真实的长原话 ---------------------------
        # 纯 ASCII 让摘录（前 96 字）只占 97 字节，块预算留足 5 行；正文 116 字 > 96。
        long_text = LONG_HEAD + ' ' + 'lorem ipsum dolor ' * 5 + LONG_TAIL
        assert len(long_text) > 96, 'the seed has to be cut by the authority to be a long excerpt'
        cache = tmp_path / 'cache.signed'
        long_key = None
        with _open(config) as (panel, lane):
            assert lane.open_session('session:c4-benchmark')
            client = lane._assistant.client()
            identity = lane._assistant.identity('session:c4-benchmark')
            before, _, authority = harness_digest._references(client, identity, paged=True)
            assert authority['available'] and len(before) == 10
            refs = {ref.key: ref for ref in before}
            assert refs['event:fixture-0'].at < refs['event:fixture-2'].at
            assert refs['event:fixture-1'].at < refs['event:fixture-2'].at
            if enabled:
                # P 自己把来源与凭证写进缓存（同一份缓存第二次打开要用）。
                assert harness_digest.render(client, identity)
                store = harness_digest._tier_store(client, identity)
                signed = store.path.read_bytes()
                cached = json.loads(signed)
                assert {'event:fixture-0', 'event:fixture-1'} <= set(cached['rows'])
                assert all(cached['rows'][key]['sourceProof']
                           for key in ('event:fixture-0', 'event:fixture-1'))
                cache.write_bytes(signed)
                # 伪造一行缓存正文：它不许出站，真实行必须照常重新派生。
                document = json.loads(signed)
                document['rows']['event:fixture-1']['text'] = FORGED
                store.path.write_text(json.dumps(document), encoding='utf-8')
            seen = len(observed)
            client.attach(identity)
            context = harness_context.build({}, user_text=long_text, original_user_text=long_text)
            context = harness_context.with_history_memory(
                context, {'chat_memory_enabled': True}, _Adapter(client, identity),
                identity.session_id)
            client.submit(Submission(identity, 'submission:c4-panel-cross-period-seed',
                                     harness_context.payload_for(context)))
            seeded = drain_until(client, lambda row: getattr(row, 'category', None) == 'turn_terminal',
                                 timeout=40)
            # attach 会重放 fixture 里已发布的 10 条 intent；这一回合的是队列里最后一条。
            long_key = [event for event in seeded if getattr(event, 'category', '') == 'user_intent'][-1].envelope['eventId']
            body = '\n'.join(json.dumps(row, ensure_ascii=False) for row in observed[seen:])
            assert FORGED not in body, 'forged cache text reached the provider'
            if enabled:
                assert MONTH_MARK in body and WEEK_MARK in body, (
                    'a poisoned cache must still deliver the rows the authority re-derived')
                store.path.write_bytes(cache.read_bytes())  # 第二次打开面对一致缓存
        assert long_key, 'the seed turn wrote no user intent'

        # ---- 第二次打开：产品留存清理把月／周来源移出普通历史窗口 ----------------
        cutoff = refs['event:fixture-1'].at + (refs['event:fixture-2'].at - refs['event:fixture-1'].at) / 2
        window['seconds'] = max(1, int((datetime.now(timezone.utc) - cutoff).total_seconds()))
        with _open(config) as (panel, lane):
            assert lane.open_session('session:c4-benchmark')
            client = lane._assistant.client()
            identity = lane._assistant.identity('session:c4-benchmark')
            head, _, authority = harness_digest._references(client, identity, paged=True)
            floor = dict(authority.get('retention') or []).get(identity.branch_id, 0)
            listed = {ref.key for ref in head}
            # 跨期是真的：月／周来源的 event 行已经不在，floor 越过它们。
            assert floor >= refs['event:fixture-1'].sequence, (floor, authority)
            assert 'event:fixture-0' not in listed and 'event:fixture-1' not in listed
            assert 'event:fixture-2' in listed, 'the retention window cut more than the two old ones'
            assert harness_digest.read_original(client, identity, 'event:fixture-0') is None
            offered = []
            if enabled:
                offered = _block_rows(harness_digest.render(client, identity))
                by_key = {row.get('key'): row for row in offered}
                assert {'event:fixture-0', 'event:fixture-1'} <= set(by_key), sorted(by_key)
                assert all(by_key[key]['sourceState'] == 'past-retention'
                           for key in ('event:fixture-0', 'event:fixture-1'))
                assert by_key['event:fixture-0']['text'] == MONTH_MARK
                assert by_key['event:fixture-1']['text'] == WEEK_MARK
                # 长原文这一轮才被派生：excerpt 是前 96 字 + '…'，尾巴不在里面。
                assert long_key in by_key, (long_key, sorted(by_key))
                assert by_key[long_key]['text'].startswith(LONG_HEAD)
                assert by_key[long_key]['text'].endswith('…') and LONG_TAIL not in by_key[long_key]['text']
                # 至少还有一条 fixture 的日来源在提议里——它被块丢掉的原因只能是
                # "普通历史已经重放了它"，否则这条断言什么也没证明。
                day_offered = {key for key in by_key
                               if key.startswith('event:fixture-')} - {'event:fixture-0', 'event:fixture-1'}
                assert day_offered, ('no day source was offered; the frame assertion would prove nothing',
                                     sorted(by_key))
            raw = '  这轮逐字保留🙂\n只回答有出处的事实。  '
            seen = len(observed)
            _send(panel, raw)
            client, identity, events = _wait(lane, 2)
            messages = observed[-1]['messages']
            as_text = '\n'.join(str(row.get('content', '')) for row in messages)
            rows = _frame_rows(messages)
            holders = {marker: [position for position, row in enumerate(messages)
                                if marker in str(row.get('content', ''))]
                       for marker in (MONTH_MARK, WEEK_MARK, DAY_MARK, LONG_HEAD)}
            # 每条原文在整帧里只出现一次，且永不在 system 层。
            for marker in (MONTH_MARK, WEEK_MARK, DAY_MARK, LONG_HEAD):
                expected = 1 if (enabled or marker not in (MONTH_MARK, WEEK_MARK)) else 0
                assert as_text.count(marker) == expected, (enabled, marker, as_text.count(marker), holders)
                assert all(marker not in str(row.get('content', ''))
                           for row in messages if row['role'] == 'system')
            if enabled:
                # 真实 C4 行必须到达：月／周两句原文只可能来自块行（历史里已经没有它们）。
                assert rows, ('no derived row reached the frame',
                              {'offered': len(offered), 'holders': holders})
                assert all(row.get('key') and row.get('text') and row.get('sourceState')
                           and row.get('sourceProof') for row in rows), rows
                keys = {row.get('key') for row in rows}
                assert keys == {'event:fixture-0', 'event:fixture-1'}, (
                    'the cross-period rows are the only ones the history does not carry',
                    {'offered': [row.get('key') for row in offered], 'frame': sorted(keys),
                     'holders': holders})
                assert MONTH_MARK in str(rows) and WEEK_MARK in str(rows)
                # 长短文同一条去重规则：被历史重放的 day 行与那条长行留在候选里，不进块。
                assert not (day_offered & keys) and long_key not in keys
                assert DAY_MARK not in str(rows) and LONG_HEAD not in str(rows)
            else:
                assert C4_TAG not in as_text and rows == []
                # 关掉纪要时这两句跨期原文无处可来：它们已不在普通历史窗口里。
                assert MONTH_MARK not in as_text and WEEK_MARK not in as_text
                assert DAY_MARK in as_text and LONG_HEAD in as_text
            # answer / finalization 用同一条去重规则装配：凡是携带本轮活槽的 POST，块都必须
            # 相同；开库时的留存缺口会先让产品写一次纪要请求（`compaction`，冻结区间、没有
            # 本轮活槽）。纪要不得因为派生块再多出一次，也不该出现计划轮。
            event = events[-1]
            kinds = [row['requestKind'] for row in
                     client.usage(identity, turn_id=event.identity.turn_id).requests]
            assert 'planner' not in kinds, kinds
            assert kinds.count('answer') == 1, kinds
            assert kinds.count('compaction') <= 1, ('the digest must not cost a second summary', kinds)
            frames = observed[seen:]
            assert len(frames) == len(kinds), (len(frames), kinds)
            carrying = [(kind, frame) for kind, frame in zip(kinds, frames)
                        if _frame_rows(frame['messages'])]
            if enabled:
                expected = {'event:fixture-0', 'event:fixture-1'}
                asks = [kind for kind in kinds if kind in ('answer', 'finalization')]
                assert [kind for kind, _ in carrying] == asks, (
                    'every answer/finalization POST carries this turn’s block', kinds)
                for _, frame in carrying:
                    assert {row.get('key') for row in _frame_rows(frame['messages'])} == expected, (
                        'the POSTs disagreed about the block', kinds)
            else:
                assert carrying == [], ('a disabled digest still sent derived rows', kinds)
            assert NEVER not in as_text and NEVER not in lane.last_view.body
            assert FORGED not in as_text and FORGED not in lane.last_view.body
            assert harness_digest.read_original(client, identity, event.envelope['eventId']) == raw
            assert raw.strip() in as_text
