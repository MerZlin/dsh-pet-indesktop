# -*- coding: utf-8 -*-
"""记忆 v2d 质量批（`.scratch/memory-v2/SPEC-v2d-quality.md`）：五条行为验收。

覆盖的条目与它们**唯一的判定点**：

- B7 凭据闸：``credential_kind`` 的形态表 + 两个收口（``add`` / ``apply_ops``）。
  验收口径是「盘上零字节改动 + 日志不含原文 + 旧数据不被误删 + FORGET 仍可用」，
  不是"看起来拒绝了"。
- B6 时间块：``build_messages`` 的 system 末段必须是 ``【时间信息】``；无记忆时
  输出与改动前逐字节一致（这一条由 test_chat_memory 的 byte-identical 用例守着，
  这里补"有记忆时它排在最后"）。
- B5 预算截断不静默：``_render_entries`` 的段尾提示与硬限 stub。
- B16 user 层水位：段尾数字必须与真实段长/上限/条数一致（不是写死的占位）。
- B1 诚实门：``honest_gate`` 是纯函数，``recall`` 里只观测——把裁决强制翻成
  "不注入"后，注入结果必须**逐字节相同**。

这些用例全部是确定性纯本地断言：无网络、无 LLM、无 Qt 事件循环。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest

from pet.chat import memory_recall as memory_recall_mod
from pet.chat.memory import (
    REJECT_CREDENTIAL,
    ChatMemory,
    credential_kind,
)
from pet.chat.memory_recall import (
    GATE_COVERAGE_MIN,
    GATE_MARGIN_MIN,
    RECALL_CHAR_LIMIT,
    USER_CHAR_LIMIT,
    GateVerdict,
    gate_observation,
    honest_gate,
    recall,
    render_user_snapshot,
    reset_gate_observation,
)
from pet.chat.models import ChatMessage
from pet.chat.prompt import PromptBuilder

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
#: 断言日志"没有回显原文"时用的高置信样本（值是假的，形状是真的）。
SECRET = "sk-proj-QAqwertyuiop1234567890"


def _entry(entry_id, text, *, layer="fact", hits=1, days=0, **extra):
    stamp = (NOW - timedelta(days=days)).isoformat()
    entry = {"id": entry_id, "text": text, "source": extra.pop("source", "manual"),
             "layer": layer, "hits": hits, "created_at": stamp, "updated_at": stamp}
    entry.update(extra)
    return entry


def _seed(mem, entries):
    mem.path.parent.mkdir(parents=True, exist_ok=True)
    mem.path.write_text(json.dumps({"version": 1, "entries": entries},
                                   ensure_ascii=False), encoding="utf-8")


def _settings():
    from pet.chat.models import ChatSettings

    settings = ChatSettings()
    settings.history_message_limit = 50
    settings.history_char_limit = 100_000
    return settings


def _history():
    return [
        ChatMessage("user", "早上好", created_at="2026-10-24T10:00:00+00:00",
                    message_id="h1"),
        ChatMessage("assistant", "早上好呀", created_at="2026-10-24T10:01:00+00:00",
                    message_id="h2"),
    ]


# ---------------------------------------------------------------- B7 凭据闸
@pytest.mark.parametrize("text,kind", [
    (f"我的 API key 是 {SECRET}", "openai_key"),
    ("AWS 的 AKIAIOSFODNN7EXAMPLE 别外传", "aws_access_key_id"),
    ("github 上那个 ghp_abcdefghijklmnopqrstuvwxyz0123456789", "github_token"),
    ("slack 令牌 xoxb-1234567890-abcdefghijkl", "slack_token"),
    ("-----BEGIN RSA PRIVATE KEY-----", "private_key_block"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz12", "bearer_token"),
    ("数据库 password=hunter2hunter2 记一下", "password_assignment"),
    ("我家 wifi 密码是 abc12345", "password_cn"),
])
def test_credential_kind_recognises_high_confidence_shapes(text, kind):
    """B7 形态表：认得出**高置信**凭据，并回模式名（从不回值）。"""
    assert credential_kind(text) == kind


@pytest.mark.parametrize("text", [
    "我不吃辣",
    "那个鉴权 bug 用 token 才能复现",
    "记住教训：改密码之后一定要重启服务",
    "password 不要写在代码里",
    "sk- 开头的是 OpenAI 的密钥前缀",
    "我住在杭州",
])
def test_credential_kind_does_not_reject_ordinary_memory(text):
    """B7 反证：正常记忆与"提到密码/密钥这件事本身"不许被误拒。"""
    assert credential_kind(text) is None


def test_add_rejects_credential_without_touching_disk_or_echoing_it(tmp_path, caplog):
    """B7 收口①：``add`` 拒写，盘上零字节改动，日志只留模式名。"""
    mem = ChatMemory(tmp_path / "memory.json")
    assert mem.add("我不吃辣", layer="user") is not None
    before = mem.path.read_bytes()

    with caplog.at_level(logging.WARNING, logger="pet.chat.memory"):
        assert mem.add(f"记住：我的 API key 是 {SECRET}") is None

    assert mem.path.read_bytes() == before, "被闸拒的写入不许改动盘上任何字节"
    assert mem.last_reject == REJECT_CREDENTIAL
    assert [entry["text"] for entry in mem.load()] == ["我不吃辣"]
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "openai_key" in logged            # 模式名在
    assert SECRET not in logged              # 原文不在
    assert "QAqwertyuiop" not in logged      # 连片段都不在


def test_add_allows_the_same_memory_again_after_a_clean_rewrite(tmp_path):
    """B7：闸是 fail-closed 但不锁死——换个不含凭据的说法同一条事实能落。"""
    mem = ChatMemory(tmp_path / "memory.json")
    assert mem.add(f"我的 API key 是 {SECRET}") is None
    assert mem.add("我有一把 OpenAI 的 API key（值不记）") is not None
    assert mem.last_reject == ""


def test_apply_ops_drops_credential_ops_but_keeps_the_clean_ones(tmp_path, caplog):
    """B7 收口②：自动提炼/整理（dream 的 apply_ops）同样逐条过闸。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("old", "我住在杭州", layer="user")])

    with caplog.at_level(logging.WARNING, logger="pet.chat.memory"):
        assert mem.apply_ops([
            {"op": "ADD", "text": "他的 github 令牌是 ghp_abcdefghijklmnopqrstuvwxyz01"},
            {"op": "ADD", "text": "我下周三去杭州", "layer": "fact"},
        ], source="auto") is True

    texts = [entry["text"] for entry in mem.load()]
    assert "我下周三去杭州" in texts
    assert not any("ghp_" in text for text in texts)
    assert mem.last_reject == REJECT_CREDENTIAL
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "github_token" in logged
    assert "ghp_abcdefghijklmnopqrstuvwxyz01" not in logged


def test_apply_ops_still_forgets_a_legacy_credential_entry(tmp_path):
    """B7 反证：闸不许拿"安全"当借口拒绝清理老数据（FORGET 不受限）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [
        _entry("u1", "我住在杭州", layer="user"),
        _entry("leak", f"旧的 key 是 {SECRET}", layer="fact"),
    ])
    assert mem.apply_ops([{"op": "FORGET", "text": f"旧的 key 是 {SECRET}"}],
                         source="manual") is True
    assert [entry["text"] for entry in mem.load()] == ["我住在杭州"]


def test_apply_ops_all_rejected_writes_nothing_and_reports_false(tmp_path):
    """B7：整批都被闸挡住 = 零写 + False（不假装成功）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("old", "我住在杭州", layer="user")])
    before = mem.path.read_bytes()
    assert mem.apply_ops([{"op": "ADD", "text": f"token={SECRET}"}],
                         source="auto") is False
    assert mem.path.read_bytes() == before
    assert mem.last_reject == REJECT_CREDENTIAL


# ---------------------------------------------------------------- B6 时间块
def test_time_block_is_the_last_system_segment(tmp_path):
    """B6：人设 → 扮演 → user 快照 → 摘要 → 命中 → **时间信息（最后）**。"""
    mem = ChatMemory(tmp_path / "memory.json")
    mem.add("我住在杭州", layer="user")
    mem.add("那个 Bug 出在网关层", layer="topic")
    from pet.chat.memory import memory_payload

    system = PromptBuilder().build_messages(
        _settings(), "cat", _history(), "那个 Bug 怎么样了", now=NOW,
        memory_payload=memory_payload(mem, True),
        summary_text="【前情提要】\n早期剧情摘要",
        roleplay_enabled=True, roleplay_scene="屋里",
    )[0]["content"]

    time_index = system.index("【时间信息】")
    for earlier in ("你是一只可爱的桌面宠物", "【关于用户的记忆】", "【前情提要】",
                    "【相关记忆】"):
        assert system.index(earlier) < time_index, earlier
    # 时间块之后只剩它自己的说明文字：没有第二段内容被追加进来
    assert system.rstrip().endswith("不要在回复中复述或模仿这种时间标记。")


# ---------------------------------------------------------------- B5 预算截断
def test_recall_truncation_says_how_many_are_left():
    """B5：命中段被预算截断时，段尾明写还有几条——不是悄悄少给。

    两条候选的**命中权重相同**（关键词个数一致），第一条凭 hits 排在前面且短、
    第二条长到塞不下：截断只可能来自预算，不是相对门槛或排序。
    """
    entries = [
        _entry("f1", "网关层要加超时", keywords=["网关", "网关层", "超时"], hits=9),
        _entry("f2", "网关层" + "很长" * 60, keywords=["网关", "网关层", "日志"], hits=1),
    ]
    result = recall(entries, "网关层", now=NOW, char_limit=120)
    assert [entry["id"] for entry in result.entries] == ["f1"]
    assert "另有 1 条相关记忆" in result.text
    assert len(result.text) <= 120


def test_recall_hard_limit_gives_an_honest_stub_not_an_empty_string():
    """B5：预算连一条都放不下 → 交"地图缺失"的 stub，绝不返回空串。"""
    entries = [_entry("f1", "网关层要加超时", keywords=["网关", "网关层"])]
    result = recall(entries, "网关层", now=NOW, char_limit=30)
    assert result.entries == ()
    assert result.text, "预算耗尽时不能假装库里没有这条记忆"
    assert "一条都没放下" in result.text and "1 条" in result.text


def test_user_snapshot_truncation_reports_remaining_entries():
    """B5：user 快照同理，且提示不许把段长顶破上限。"""
    entries = [
        _entry(f"u{index}", "我" + "很在意这件事" * 8 + f"第{index}条", layer="user",
               hits=100 - index)
        for index in range(12)
    ]
    text = render_user_snapshot(entries, now=NOW)
    assert len(text) <= USER_CHAR_LIMIT
    match = re.search(r"另有 (\d+) 条未展开", text)
    assert match is not None, text[-80:]
    assert int(match.group(1)) > 0
    # 报的数必须与"真没展开的条数"一致：段里出现的条目各占一行
    shown = text.count("\n- ")
    assert shown + int(match.group(1)) == len(entries)


# ---------------------------------------------------------------- B16 水位
def test_user_snapshot_reports_real_watermark_numbers():
    """B16：水位行里的三个数必须是实测值（本段长度 / 上限 / 本层条数）。"""
    entries = [_entry("u1", "我喜欢乌龙茶", layer="user"),
               _entry("u2", "我住在杭州", layer="user", days=1)]
    text = render_user_snapshot(entries, now=NOW)
    head, _, tail = text.partition("\n（user 层记忆：")
    assert tail, text
    match = re.fullmatch(r"本段已用 (\d+)/(\d+) 字符，本层共 (\d+) 条）", tail)
    assert match is not None, tail
    assert int(match.group(1)) == len(head)          # 报的就是真实段长
    assert int(match.group(2)) == USER_CHAR_LIMIT    # 报的就是这一层的硬上限
    assert int(match.group(3)) == len(entries)


def test_user_snapshot_watermark_follows_a_custom_limit():
    """B16：上限变了，水位行跟着变（不是写死 600）。"""
    entries = [_entry("u1", "我喜欢乌龙茶", layer="user")]
    text = render_user_snapshot(entries, now=NOW, char_limit=200)
    assert "/200 字符" in text
    assert len(text) <= 200


def test_user_snapshot_stays_empty_without_user_entries():
    """B16 反证：本层一条都没有时仍是空串（与"无记忆逐字节一致"的口径对齐）。"""
    assert render_user_snapshot([], now=NOW) == ""
    assert render_user_snapshot(
        [_entry("f1", "我在城东上班", layer="fact")], now=NOW) == ""


# ---------------------------------------------------------------- B1 诚实门
def _ranked(*scores):
    """``(score, entry)`` 列表；entry 的关键词就是 ``kw{i}``。"""
    return [(score, _entry(f"e{index}", f"记忆{index}", keywords=[f"kw{index}"]))
            for index, score in enumerate(scores)]


def test_honest_gate_is_a_pure_function_with_four_verdicts():
    """B1：裁决是纯函数——空榜 / 覆盖不足 / 领先不足 / 通过，四种都钉住。"""
    idf = {"kw0": 2.0, "kw1": 2.0, "kw2": 2.0}
    empty = honest_gate([], {"kw0"}, idf)
    assert (empty.inject, empty.reason) == (False, "no_candidate")

    # 查询侧权重 6.0，第一名只覆盖 2.0 → 覆盖率 1/3 不到 0.34，按门要沉默
    narrow = honest_gate(_ranked(1.0, 0.1), {"kw0", "kw1", "kw2"}, idf)
    assert (narrow.inject, narrow.reason) == (False, "low_coverage")
    low = honest_gate(_ranked(1.0), {"kw0", "kw1", "kw2", "kw3"}, {**idf, "kw3": 8.0})
    assert (low.inject, low.reason) == (False, "low_coverage")
    assert low.coverage == pytest.approx(2.0 / 14.0)

    # 覆盖率够、但第一名与第二名几乎并列 → 领先不足
    tie = honest_gate(_ranked(1.0, 0.98), {"kw0"}, idf)
    assert (tie.inject, tie.reason) == (False, "low_margin")
    assert tie.margin == pytest.approx(1.0 / 0.98)

    ok = honest_gate(_ranked(2.0, 0.5), {"kw0"}, idf)
    assert (ok.inject, ok.reason) == (True, "ok")
    # 只有一个候选：没有第二名可比，margin 视为无穷（不做"扎堆"判据）
    single = honest_gate(_ranked(2.0), {"kw0"}, idf)
    assert single.inject is True and single.margin == float("inf")
    assert GATE_COVERAGE_MIN == 0.34 and GATE_MARGIN_MIN == 1.20


def test_honest_gate_constants_are_the_only_tuning_knobs():
    """B1：门的行为只由两个常量决定（换常量能改裁决，证明不是死代码）。"""
    ranked = _ranked(1.0, 0.9)
    assert honest_gate(ranked, {"kw0"}, {"kw0": 1.0}).inject is False
    assert honest_gate(ranked, {"kw0"}, {"kw0": 1.0}, margin_min=1.0).inject is True


def test_recall_output_is_byte_identical_when_the_gate_says_no(monkeypatch):
    """B1 硬约束：观测不改变本轮真实注入——门判"不注入"时输出一个字都不许变。"""
    entries = [
        _entry("f1", "网关层要加超时", keywords=["网关", "网关层", "超时"], hits=3),
        _entry("f2", "网关层的日志级别", keywords=["网关", "日志"], hits=1),
        _entry("u1", "我喜欢乌龙茶", layer="user"),
    ]
    reset_gate_observation()
    baseline = recall(entries, "网关层", now=NOW)
    assert baseline.entries, "样本必须真命中，否则这条用例是假绿"

    monkeypatch.setattr(
        memory_recall_mod, "honest_gate",
        lambda *args, **kwargs: GateVerdict(False, "low_coverage", 0.0, 1.0))
    gated = recall(entries, "网关层", now=NOW)
    assert gated.text == baseline.text
    assert [entry["id"] for entry in gated.entries] == [
        entry["id"] for entry in baseline.entries]
    assert gated.seen == baseline.seen
    assert gate_observation()["would_silence"] >= 1


def test_gate_observation_counts_turns_without_storing_any_text():
    """B1：观测只累计计数——查询与记忆正文都不进快照（隐私边界同凭据闸）。"""
    reset_gate_observation()
    entries = [_entry("f1", "网关层要加超时", keywords=["网关", "网关层"])]
    recall(entries, "网关层要加超时吗", now=NOW)
    snapshot = gate_observation()
    assert snapshot["turns"] == 1
    assert sum(snapshot[reason] for reason in ("ok", "low_coverage", "low_margin",
                                             "no_candidate")) == 1
    assert all(isinstance(value, int) for value in snapshot.values())
    assert "网关层" not in json.dumps(snapshot, ensure_ascii=False)


def test_gate_observation_is_not_written_to_disk(tmp_path):
    """B1：影子记账不落盘（没有旁路文件，也不碰记忆文件）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    mem.add("我在城东上班", layer="fact", )
    before = sorted(path.name for path in tmp_path.iterdir())
    reset_gate_observation()
    recall(mem.load(), "城东上班怎么走", now=NOW)
    assert sorted(path.name for path in tmp_path.iterdir()) == before
    assert not mem.dream_dir.exists()
