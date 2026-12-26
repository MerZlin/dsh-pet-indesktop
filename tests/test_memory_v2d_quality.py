# -*- coding: utf-8 -*-
"""记忆 v2d 质量批（`.scratch/memory-v2/SPEC-v2d-quality.md`）：六条行为验收。

覆盖的条目与它们**唯一的判定点**：

- B7 凭据闸：``credential_kind`` 的形态表 + 两个收口（``add`` / ``apply_ops``）。
  验收口径是「盘上零字节改动 + 日志不含原文 + 旧数据不被误删 + FORGET 仍可用」，
  不是"看起来拒绝了"。
- B7 旁路：模型工具 ``memory_remember``/``memory_forget`` 的进度行**不带正文**
  （它会被 ``ChatMessage.activity`` 持久化），拒写原因走 ``memory_credential_rejected``
  而不是误报成锁冲突。
- B6 时间块：``build_messages`` 的 system 末段必须是 ``【时间信息】``；无记忆时
  输出与改动前逐字节一致（这一条由 test_chat_memory 的 byte-identical 用例守着，
  这里补"有记忆时它排在最后"）。
- B5 预算截断不静默：``_render_entries`` 的段尾提示与硬限 stub。
- B16 user 层水位：段尾数字必须与真实段长/上限/条数一致（不是写死的占位）。
- B1 诚实门：``honest_gate`` 是纯函数，``recall`` 里只观测——把裁决强制翻成
  "不注入"后，注入结果必须**逐字节相同**。
- P2-4 FORGET 可逆：软封存（盘上仍在 + 默认不可见 + 可恢复 + 重复幂等）。

这些用例全部是确定性纯本地断言：无网络、无 LLM、无 Qt 事件循环。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import memory_recall as memory_recall_mod
from pet.chat.memory import (
    CREDENTIAL_REJECT_NOTICE,
    FORGET_ARCHIVE_REASON,
    REJECT_CREDENTIAL,
    ChatMemory,
    credential_kind,
    reject_notice,
    render_injection,
)
from pet.chat.memory_recall import (
    GATE_COVERAGE_MIN,
    GATE_MARGIN_MIN,
    RECALL_CHAR_LIMIT,
    USER_CHAR_LIMIT,
    GateVerdict,
    gate_observation,
    honest_gate,
    is_archived,
    recall,
    render_user_snapshot,
    reset_gate_observation,
)
from pet.chat.models import ChatMessage
from pet.chat.prompt import PromptBuilder

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
#: 断言日志"没有回显原文"时用的高置信样本（值是假的，形状是真的）。
SECRET = "sk-proj-QAqwertyuiop1234567890"
#: 仓库根（源码级守卫要用；与其它用例同款：不做子进程 grep）。
REPO = Path(__file__).resolve().parent.parent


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


@pytest.mark.parametrize("text,kind", [
    # 中文紧贴：中文用户最自然的写法是**不加空格**直接粘上去。Python 的 re 里汉字
    # 也是 \w，`\b` 在中英文之间不存在词边界——改用 ASCII 排除式断言后才认得出。
    (f"备用令牌{SECRET}", "openai_key"),
    ("我的密钥sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv别外传", "openai_key"),
    ("密钥AKIAIOSFODNN7EXAMPLE就在这", "aws_access_key_id"),
    ("令牌ghp_abcdefghijklmnopqrstuvwxyz0123456789别外传", "github_token"),
    ("令牌github_pat_abcdefghijklmnopqrstuvwxyz0123", "github_fine_pat"),
    ("令牌xoxb-1234567890-abcdefghij", "slack_token"),
    # 长度是判据的一部分：识别器要求 `AIza` 之后 35–40 个字符。假值必须仍然满足形状，
    # 否则这条用例测不到识别器（1b408c98 把它缩到 33 个字符，于是长期是红的）。
    # 它不可能有效：`FAKE` 之后全是 0，Google 那侧校验会拒；形态只为覆盖识别器。
    ("密钥AIzaSyFAKE0000000000000000000000000000000", "google_api_key"),
    ("密钥sk_live_abcdefghijklmnop1234", "stripe_secret_key"),
    ("私钥-----BEGIN RSA PRIVATE KEY-----", "private_key_block"),
    ("令牌eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop", "jwt"),
    ("头里带了bearer abcdefghijklmnopqrstuvwxyz12", "bearer_token"),
    ("数据库password=hunter2hunter2记一下", "password_assignment"),
    ("他的api_key=abcdefgh12345678", "api_key_assignment"),
    ("我的密码是abc12345", "password_cn"),
])
def test_credential_kind_recognises_shapes_touching_chinese(text, kind):
    """B7 缺口回归：汉字与密钥之间**没有空格**时也必须命中（每个模式一条）。

    这是两道闸（创建期 + ``ChatMemory.add``）共用的同一个检测器，漏一次就是
    永久落盘 + 每轮注入。
    """
    assert credential_kind(text) == kind


@pytest.mark.parametrize("text", [
    "我不吃辣",
    "那个鉴权 bug 用 token 才能复现",
    "记住教训：改密码之后一定要重启服务",
    "password 不要写在代码里",
    "sk- 开头的是 OpenAI 的密钥前缀",
    "我住在杭州",
    # 紧贴中文但不构成长串形态：前导断言放宽后不许倒向另一个极端
    "我用 sk- 开头的密钥都放在保险箱里",
    "task-manager 里有个 sk- 前缀的说明",
    "AKIA 开头的是 AWS 访问密钥 ID",
    "我在海底咖啡馆连 wifi，密码是问店员",
    "别把 token 打到日志里",
    "把 password 字段改成必填",
    "我的令牌过期了，得重新申请一个",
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
    """B7 反证：闸不许拿"安全"当借口拒绝清理老数据（FORGET 不受限）。

    v2d P2-4 起 FORGET 是软封存：这条老数据留在盘上（可恢复），但默认注入/召回
    不再包含它——凭据不会再被每轮送到模型面前。
    """
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [
        _entry("u1", "我住在杭州", layer="user"),
        _entry("leak", f"旧的 key 是 {SECRET}", layer="fact"),
    ])
    assert mem.apply_ops([{"op": "FORGET", "text": f"旧的 key 是 {SECRET}"}],
                         source="manual") is True
    stored = {entry["text"]: entry for entry in mem.load()}
    assert "我住在杭州" in stored                       # 别的条目一个字没动
    assert stored[f"旧的 key 是 {SECRET}"]["archived"] is True
    assert SECRET not in render_injection(mem.load())   # 默认注入不再包含
    assert recall(mem.load(), f"旧的 key 是 {SECRET}", now=NOW).entries == ()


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


# ---------------------------------------------------------------- B7 旁路（工具侧）
def _registry(tmp_path, memory_path=None):
    """最小 agent 注册表：只挂 fs/memory 工具需要的运行时（不联网、不执行）。"""
    runtime = at.AgentRuntime(fs_roots=(), memory_path=memory_path or tmp_path / "memory.json")
    return at.agent_registry(runtime)


def test_memory_remember_status_never_carries_the_secret(tmp_path):
    """B7 旁路：进度行不带正文——它会被 ``ChatMessage.activity`` 持久化。

    凭据被闸拒写时，secret 不许以任何形式出现在 status / activity / memory.json 里
    （拒写走 ``ToolError``，注册表不会为此产生进度行；成功/忘记路径的进度行见下两条）。
    """
    path = tmp_path / "memory.json"
    registry = _registry(tmp_path, path)
    outcome = registry.run("memory_remember", {"text": f"我的 API key 是 {SECRET}"})

    assert outcome.ok is False
    assert outcome.code == "memory_credential_rejected"
    assert SECRET not in outcome.text
    assert SECRET not in "".join(outcome.status)
    assert "QAqwertyuiop" not in "".join(outcome.status)
    assert not path.exists(), "被闸拒写时盘上不该有 memory.json"


def test_memory_tool_status_lines_never_interpolate_the_body():
    """B7 旁路：两条记忆工具的 ``status`` 行是常量文案（不许插值正文）。

    这是"activity 落盘"的根因守卫：只要 status 行里出现 ``{text}``，凭据就会经
    ``StreamEvent('status')`` → 气泡 activity → 会话文件走一遍。
    """
    source = (REPO / "pet/chat/agent_tools.py").read_text(encoding="utf-8")
    block = source.split("def _memory_tools")[1].split("return [", 1)[0]
    status_lines = [line for line in block.splitlines()
                    if line.strip().startswith("status = (")]
    assert len(status_lines) == 2, status_lines       # remember + forget
    for line in status_lines:
        assert "🧠" in line                            # 仍是"用过工具"的活动行
        assert "{" not in line, line                   # 不许插值任何变量
    assert "_clip(text" not in block


def test_memory_remember_status_has_no_body_even_on_success(tmp_path):
    """B7 旁路：正常写入也不把正文塞进进度行（模型契约仍在 ToolOutcome.text）。"""
    registry = _registry(tmp_path)
    outcome = registry.run("memory_remember", {"text": "我不吃辣"})
    assert outcome.ok is True
    assert "我不吃辣" in outcome.text              # 模型可见的结果没变
    assert "我不吃辣" not in "".join(outcome.status)  # 但活动行只说在做什么


def test_memory_forget_status_has_no_body(tmp_path):
    """B7 旁路：忘记也不能在活动行里复述要忘掉的正文。"""
    registry = _registry(tmp_path)
    registry.run("memory_remember", {"text": "我不吃辣"})
    outcome = registry.run("memory_forget", {"text": "我不吃辣"})
    assert outcome.ok is True
    assert "我不吃辣" not in "".join(outcome.status)


def test_memory_remember_lock_conflict_keeps_the_original_wording(tmp_path, monkeypatch):
    """B7：锁冲突仍走原文案——不许被"凭据"文案顶替（两种失败别混成一句）。"""
    from pet.chat import memory as memory_module

    def _locked(self, text, source="manual", *, layer=None):
        self.last_reject = ""
        return None

    monkeypatch.setattr(memory_module.ChatMemory, "add", _locked)
    registry = _registry(tmp_path)
    outcome = registry.run("memory_remember", {"text": "我不吃辣"})
    assert outcome.ok is False
    assert outcome.code == "memory_lock_conflict"
    assert "记忆文件正被占用" in outcome.text
    assert CREDENTIAL_REJECT_NOTICE not in outcome.text


def test_reject_notice_separates_credential_from_lock():
    """B7：文案分派器——凭据拒写给"含凭据"，其余原样回退到各自原文案。"""
    lock_text = "这条没钉上（记忆文件正被占用），稍后再试"
    assert reject_notice(REJECT_CREDENTIAL, fallback=lock_text) == CREDENTIAL_REJECT_NOTICE
    assert reject_notice("", fallback=lock_text) == lock_text
    assert lock_text in reject_notice("", fallback=lock_text)
    assert CREDENTIAL_REJECT_NOTICE != lock_text


@pytest.mark.parametrize("module_name", ["widgets", "legacy_widgets"])
def test_remember_and_pin_call_sites_route_through_reject_notice(tmp_path, monkeypatch, module_name):
    from importlib import import_module

    from PySide6.QtWidgets import QApplication

    from pet.chat.session_controller import SessionController
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = import_module(f"pet.chat.{module_name}").ChatWindow(Config(tmp_path), "shenshen")
    assert type(window._controller) is SessionController
    notices = []
    monkeypatch.setattr(window, "_show_memory_pin_notice", notices.append)
    try:
        for reject in (REJECT_CREDENTIAL, ""):
            def rejected(self, text, source="manual", *, layer=None):
                self.last_reject = reject
                return None

            monkeypatch.setattr(ChatMemory, "add", rejected)
            window.input.setPlainText("记住：我不吃辣")
            window.send_message()
            assert window.session.messages[-1].content == (
                CREDENTIAL_REJECT_NOTICE if reject else "这条我没存下来（记忆文件正被占用），稍后再试一次？"
            )
            window._pin_bubble(window._bubbles[-2])
            assert notices[-1] == (
                CREDENTIAL_REJECT_NOTICE if reject else "这条没钉上（记忆文件正被占用），稍后再试"
            )
    finally:
        window.close()
        app.processEvents()


# ---------------------------------------------------------------- P2-4 FORGET 可逆
def test_forget_soft_archives_instead_of_deleting(tmp_path):
    """P2-4：忘掉 = 软封存。盘上那条还在、正文一个字节没改，但默认全链路不可见。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entry, _ = mem.add("我不吃辣", layer="user")
    before = dict(entry)

    assert mem.apply_ops([{"op": "FORGET", "text": "我不吃辣"}], source="manual") is True

    stored = next(item for item in mem.load() if item["id"] == entry["id"])
    assert stored["text"] == before["text"]
    assert stored["hits"] == before["hits"]
    assert stored["created_at"] == before["created_at"]
    assert stored["archived"] is True
    assert stored["archived_reason"] == FORGET_ARCHIVE_REASON
    assert stored["archived_at"]                       # 有封存时间
    assert "我不吃辣" not in render_user_snapshot(mem.load(), now=NOW)
    assert "我不吃辣" not in render_injection(mem.load())
    assert recall(mem.load(), "我不吃辣吗", now=NOW).entries == ()


def test_forgotten_entry_can_be_restored_from_the_settings_channel(tmp_path):
    """P2-4：设置页既有的「恢复」（set_archived(False)）能把忘掉的条目原样救回来。"""
    mem = ChatMemory(tmp_path / "memory.json")
    entry, _ = mem.add("我不吃辣", layer="user")
    mem.apply_ops([{"op": "FORGET", "text": "我不吃辣"}], source="manual")
    assert "我不吃辣" not in render_user_snapshot(mem.load(), now=NOW)

    assert mem.set_archived(entry["id"], False) is True
    restored = mem.load()
    assert "我不吃辣" in render_user_snapshot(restored, now=NOW)
    stored = next(item for item in restored if item["id"] == entry["id"])
    assert not is_archived(stored, NOW)


def test_repeat_forget_is_idempotent_and_does_not_rewrite(tmp_path):
    """P2-4：重复忘掉同一条 = 幂等（返回 False，mtime 不变，理由不被反复覆盖）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    mem.add("我不吃辣", layer="user")
    assert mem.apply_ops([{"op": "FORGET", "text": "我不吃辣"}], source="auto") is True
    stamp = mem.path.stat().st_mtime_ns
    archived_at = next(item for item in mem.load() if item["text"] == "我不吃辣")["archived_at"]

    assert mem.apply_ops([{"op": "FORGET", "text": "我不吃辣"}], source="auto") is False
    assert mem.path.stat().st_mtime_ns == stamp
    again = next(item for item in mem.load() if item["text"] == "我不吃辣")
    assert again["archived_at"] == archived_at


def test_add_then_forget_in_one_batch_leaves_no_tombstone(tmp_path):
    """P2-4：同一批 ADD+FORGET 同一文本 = 撤回这次新增（不留盘上从没存在过的墓碑）。"""
    path = tmp_path / "memory.json"
    mem = ChatMemory(path)
    mem.add("我住在杭州", layer="user")
    before = path.read_text(encoding="utf-8")

    assert mem.apply_ops([
        {"op": "ADD", "text": "我下周三去杭州"},
        {"op": "FORGET", "text": "我下周三去杭州"},
    ], source="auto") is False                       # 净效果为零 → 不写盘
    assert path.read_text(encoding="utf-8") == before
    assert "我下周三去杭州" not in [item["text"] for item in mem.load()]


def test_forget_upgrades_a_dream_archive_reason(tmp_path):
    """P2-4：已被 dream 封存的条目被忘掉时，理由改写为 user_forget（明确要求更强）。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("f1", "我住在城东", archived=True,
                       archived_at="2026-10-20T00:00:00+00:00",
                       archived_reason="stale_fact")])
    assert mem.apply_ops([{"op": "FORGET", "text": "我住在城东"}], source="auto") is True
    stored = next(item for item in mem.load() if item["id"] == "f1")
    assert stored["archived_reason"] == FORGET_ARCHIVE_REASON


def test_auto_reaffirm_cannot_revive_a_forgotten_fact(tmp_path):
    """P2-4：后台提炼逐字重申也不许把 user_forget 的条目静默复活。"""
    mem = ChatMemory(tmp_path / "memory.json")
    mem.add("我住在城东", layer="fact")
    mem.apply_ops([{"op": "FORGET", "text": "我住在城东"}], source="manual")

    mem.apply_ops([{"op": "ADD", "text": "我住在城东"}], source="auto")
    stored = next(item for item in mem.load() if item["text"] == "我住在城东")
    assert stored["archived"] is True
    assert stored["archived_reason"] == FORGET_ARCHIVE_REASON
    assert recall(mem.load(), "我住在城东的哪里", now=NOW).entries == ()


@pytest.mark.parametrize("source", ["manual", "auto"])
def test_forget_applies_to_manual_and_auto_entries_alike(tmp_path, source):
    """P2-4：普通来源与手动来源一视同仁——FORGET 表达的是"别再用"，与来源无关。"""
    mem = ChatMemory(tmp_path / "memory.json")
    _seed(mem, [_entry("e1", "我住在城东", source=source, layer="fact")])
    assert mem.apply_ops([{"op": "FORGET", "text": "我住在城东"}], source=source) is True
    stored = next(item for item in mem.load() if item["id"] == "e1")
    assert stored["archived"] is True and stored["archived_reason"] == FORGET_ARCHIVE_REASON
    assert recall(mem.load(), "城东的事", now=NOW).entries == ()
