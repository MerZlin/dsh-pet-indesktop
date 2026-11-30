# -*- coding: utf-8 -*-
"""D12：会话全文检索**内核 + 数据层**（`pet/assistant/session_search.py`）的守门用例。

缺口（`HARNESS-GAP-2026-10-31.md` §P2-6）：助手只能按会话列表翻，**不能搜「我以前
问过什么」**。用户记得的是一句话，不是它落在哪一条会话里。

本批只做内核 + 数据层（**不接界面**），八个面各有一组用例：

1. **中文召回**：不许假设空格分词——中文长串查询靠 CJK bigram 命中，且整句命中排在
   只命中零星 bigram 的前面；
2. **跨会话**：命中的每一条都带会话标识（会话 id / 命名空间 / 标题原料 / 会话时间），
   而不只是一个片段；
3. **不炸**：空查询 / 纯空白 / 纯标点 / 正则元字符 / 超长查询都有明确结论（不抛）；
4. **有界**：结果条数、片段长度、扫描会话数、扫描消息数、单条索引字数逐个撞上限；
5. **索引/缓存有硬上限且超限有行为**：超预算就淘汰、单条超预算就不缓存，但**结果
   一条都不许因此消失**（淘汰只影响成本，不影响正确性）；
6. **坏会话跳过而不中断整体**：坏 JSON / 非对象根 / 缺字段 / 非 UTF-8 / 目录冒充
   `.json` 都只丢那一份；
7. **只读**：搜索前后整棵目录逐字节 + 逐 stat 相同，连一份 sidecar 都不许多出来，
   更不许把坏文件改名隔离（那是 `SessionStore.load` 的职责，不是检索的）；
8. **凭据不进索引也不进结果**：复用 `credential_shapes` 那唯一一张形态表，命中即打码。

另有三条静态钉子：内核 import 不拉起 Qt、不新增线程/定时器、不枚举 sessions 根
（`tests/test_assistant_guards.py::test_sessions_root_is_not_enumerated_globally` 的
机器守卫——本模块只 scandir 调用方点名给的命名空间目录）。

**零 Qt**：本文件不 import PySide6。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pet.assistant import session_search as ss
from pet.assistant.namespace import ASSISTANT_NAMESPACE

ROOT = Path(__file__).resolve().parents[1]

#: 固定的落盘时间戳：排序判据里"会话新旧"与"消息先后"都要确定性。
BASE_TIME = "2026-10-01T00:00:00.000000+00:00"


def _at(hour: int, minute: int = 0) -> str:
    """固定某天某点的 ISO 时间戳（与 `models.utc_now()` 同格式、同时区）。"""
    return f"2026-10-01T{hour:02d}:{minute:02d}:00.000000+00:00"


def _messages(*pairs, start_hour: int = 0) -> list[dict]:
    """`(role, content)` → 落盘形状的消息列表（message_id/created_at 递增且确定）。"""
    out = []
    for index, (role, content) in enumerate(pairs):
        out.append({
            "role": role,
            "content": content,
            "created_at": _at(start_hour, index),
            "message_id": f"mid-{start_hour:02d}-{index:03d}",
        })
    return out


def _write_session(
    folder,
    session_id: str,
    messages: list[dict],
    *,
    title: str = "",
    created_at: str = BASE_TIME,
    updated_at: str = BASE_TIME,
    pinned: bool = False,
    character_id: str = ASSISTANT_NAMESPACE,
    system_prompt: str = "sys",
) -> Path:
    """按 `SessionStore.save()` 的落盘形状写一份会话（同一份 `to_dict()` 结构）。"""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": session_id,
        "character_id": character_id,
        "provider_id": "p",
        "system_prompt": system_prompt,
        "created_at": created_at,
        "updated_at": updated_at,
        "title": title,
        "pinned": pinned,
        "messages": list(messages),
    }
    path = folder / f"{session_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _snapshot(root: Path) -> dict:
    """整棵目录的快照（每个文件 mtime_ns + size + 内容 digest，目录也记一笔）。"""
    snap = {}
    for path in sorted(Path(root).rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_dir():
            snap[key] = ("dir",)
        else:
            stat = path.stat()
            snap[key] = (stat.st_mtime_ns, stat.st_size,
                         hashlib.sha256(path.read_bytes()).hexdigest())
    return snap


@pytest.fixture()
def ns_dir(tmp_path):
    """助手命名空间目录（`<sessions>/assistant/`）。"""
    folder = tmp_path / "sessions" / ASSISTANT_NAMESPACE
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@pytest.fixture()
def searcher(ns_dir):
    return ss.SessionSearcher([ns_dir])


# ---------------------------------------------------------------- 1. 中文召回
def test_chinese_query_hits_a_session_without_any_whitespace(ns_dir, searcher):
    """中文长串查询命中：语料和查询都没有空格，`extract_keywords` 出的是 CJK bigram。"""
    _write_session(ns_dir, "s-cn", _messages(
        ("user", "我想问一下番茄钟怎么设置成二十五分钟"),
        ("assistant", "可以这样设置：先打开设置页，再把专注时长改成 25 分钟。"),
    ))

    report = searcher.search("番茄钟怎么设置")

    assert report.hits[0].role == "user"
    assert "番茄钟" in report.hits[0].snippet
    assert report.terms, "中文查询必须切出查询词（不许假设空格分词）"
    assert len(report.hits) == 2, "助理那句只命中「设置」，仍然算命中"


def test_the_whole_phrase_outranks_a_single_shared_bigram(ns_dir, searcher):
    """整句命中优先于只命中零星 bigram——这是排序第一判据。"""
    _write_session(ns_dir, "s-part", _messages(("user", "问过番茄钟的事")))
    _write_session(ns_dir, "s-full", _messages(("user", "我以前问过番茄钟的事")))

    report = searcher.search("我以前问过")

    assert [hit.session_id for hit in report.hits] == ["s-full", "s-part"]
    assert report.hits[0].exact_phrase is True
    assert report.hits[0].coverage == pytest.approx(1.0)
    assert report.hits[1].exact_phrase is False
    assert report.hits[1].coverage < 1.0


def test_ascii_matching_is_case_insensitive_and_substring(ns_dir, searcher):
    """拉丁查询大小写不敏感，且是**子串**匹配（`session` 命中 `sessions`）。"""
    _write_session(ns_dir, "s-en", _messages(("user", "Check the Sessions list please")))

    assert searcher.search("session").hits
    assert searcher.search("SESSIONS").hits
    assert not searcher.search("sessoin").hits


# ---------------------------------------------------------------- 2. 跨会话 + 字段
def test_hits_come_from_every_session_and_carry_session_identity(ns_dir, searcher):
    """跨会话命中：每一条都带会话标识、标题原料、会话时间与消息级事实。"""
    _write_session(ns_dir, "s-one", _messages(("user", "那个预算表到底放到哪里去了呢")),
                   updated_at=_at(9), created_at=_at(8))
    _write_session(ns_dir, "s-two", _messages(
        ("assistant", "预算表已经生成好了"),
        ("user", "把预算表发我"),
    ), title="预算相关", updated_at=_at(10))

    report = searcher.search("预算表")

    assert report.scanned_sessions == 2
    assert {hit.session_id for hit in report.hits} == {"s-one", "s-two"}
    newest = report.hits[0]
    assert newest.session_id == "s-two"
    assert newest.character_id == ASSISTANT_NAMESPACE
    assert newest.session_title == "预算相关"
    # 无自定义标题的会话给出「第一条非空 user 消息」——与列表 sidecar 的 preview 同源
    others = [hit for hit in report.hits if hit.session_id == "s-one"]
    assert others[0].session_title == ""
    assert others[0].session_preview == "那个预算表到底放到哪里去了呢"
    assert others[0].message_at == _at(0, 0)
    assert others[0].message_id == "mid-00-000"
    assert others[0].message_index == 0
    assert others[0].session_updated_at == _at(9)
    assert isinstance(others[0].coverage, float)


def test_only_the_named_directories_are_searched(tmp_path):
    """搜索域由调用方点名（默认只有助手命名空间），别的角色目录一条都不扫。"""
    root = tmp_path / "sessions"
    assistant_dir = root / ASSISTANT_NAMESPACE
    other_dir = root / "shenshen"
    _write_session(assistant_dir, "s-a", _messages(("user", "同一个词在这里")))
    _write_session(other_dir, "s-b", _messages(("user", "同一个词在那里")))

    only_assistant = ss.SessionSearcher([assistant_dir]).search("同一个词")
    both = ss.SessionSearcher([assistant_dir, other_dir]).search("同一个词")

    assert [hit.session_id for hit in only_assistant.hits] == ["s-a"]
    assert {hit.session_id for hit in both.hits} == {"s-a", "s-b"}


def test_hit_title_helpers_agree_with_the_existing_short_title(ns_dir, searcher):
    """命中项能被既有的 `_short_title` 直接吃下（字段就是 `SessionMeta` 那一对）。"""
    from pet.chat.utils import _short_title

    _write_session(ns_dir, "s-title", _messages(("user", "标题原料在这里")),
                   title="自定义标题")
    _write_session(ns_dir, "s-preview", _messages(("user", "预览原料在这里")))

    hits = {hit.session_id: hit for hit in searcher.search("原料").hits}

    assert _short_title(hits["s-title"]) == "自定义标题"
    assert _short_title(hits["s-preview"]) == "预览原料在这里"


def test_rank_key_is_documented_and_fully_deterministic(ns_dir, searcher):
    """排序判据：整句 > 覆盖率 > 命中次数 > 密度 > 角色档 > 会话新旧 > 消息时间 > id。"""
    # 同样是 user、同样命中一次 —— 会话更新的排前面
    _write_session(ns_dir, "s-old", _messages(("user", "alpha")), updated_at=_at(1))
    _write_session(ns_dir, "s-new", _messages(("user", "alpha")), updated_at=_at(2))
    report = searcher.search("alpha")
    assert [hit.session_id for hit in report.hits] == ["s-new", "s-old"]

    # 文本、次数、密度、会话时间全同 —— 角色档决定（user 在 assistant 前，哪怕它更早）
    _write_session(ns_dir, "s-roles", _messages(("user", "beta"), ("assistant", "beta")),
                   updated_at=_at(3))
    roles = [hit.role for hit in searcher.search("beta").hits]
    assert roles == ["assistant", "user"], "角色档缺省是关闭的：同分时由消息时间决定"
    ranked = ss.SessionSearcher(
        [ns_dir], role_priority={"user": 3, "assistant": 2}).search("beta")
    assert [hit.role for hit in ranked.hits] == ["user", "assistant"]

    # 完全并列时按 (session_id, 消息序号) 升序，重复查询顺序不变
    twice = [searcher.search("alpha").hits for _ in range(3)]
    assert [tuple(hit.session_id for hit in hits) for hits in twice] == [
        ("s-new", "s-old")] * 3


def test_repeated_occurrences_rank_above_a_single_mention(ns_dir, searcher):
    """覆盖率相同看命中次数：同一句里反复提到更相关。"""
    _write_session(ns_dir, "s-once", _messages(("user", "gamma")),
                   updated_at=_at(5))
    _write_session(ns_dir, "s-thrice", _messages(("user", "gamma gamma gamma")),
                   updated_at=_at(1))

    report = searcher.search("gamma")

    assert [hit.session_id for hit in report.hits] == ["s-thrice", "s-once"]


# ---------------------------------------------------------------- 3. 边界不炸
def test_empty_query_is_an_empty_report_not_an_error(ns_dir, searcher):
    _write_session(ns_dir, "s-empty", _messages(("user", "随便什么内容")))

    for query in ("", "   ", "\n\t "):
        report = searcher.search(query)
        assert report.hits == ()
        assert report.reason == "empty_query"
        assert report.scanned_sessions == 0
        assert report.scanned_messages == 0


def test_punctuation_only_query_degrades_to_a_literal_substring(ns_dir, searcher):
    """纯标点查询既不是错误也不是空查询：它退化成**一个字面量整句**去搜。

    这条同时钉住"不假设空格分词"的另一半：没有可切词的查询不该被拒绝，
    否则用户搜 `？` 或 `*` 只会得到一句莫名其妙的空结果。
    """
    _write_session(ns_dir, "s-punct", _messages(("user", "这里有个问号 ？ 和星号 *")))

    assert [hit.session_id for hit in searcher.search("？").hits] == ["s-punct"]
    assert [hit.session_id for hit in searcher.search("*").hits] == ["s-punct"]
    assert searcher.search("？？").hits == ()
    assert searcher.search("？！…… *** ").hits == ()


def test_regex_metacharacters_are_matched_literally(ns_dir, searcher):
    """查询里的正则元字符必须当字面量（`re.escape`），不许当模式炸掉。"""
    _write_session(ns_dir, "s-meta", _messages(
        ("user", "正则长这样 a.*b(c) 你可以看下"),
        ("assistant", "收到"),
    ))

    for query in ("a.*b(c)", ".*", "(", "[", "\\", "$^", "{2,}"):
        report = searcher.search(query)
        assert isinstance(report.hits, tuple)

    assert searcher.search("a.*b(c)").hits
    assert [hit.session_id for hit in searcher.search("[") .hits] == []


def test_overlong_query_is_truncated_loudly(ns_dir, searcher):
    """超长查询不炸也不静默：按上限截断，并在报告里自述被截断过。"""
    _write_session(ns_dir, "s-long", _messages(("user", "开头那段话")), updated_at=_at(1))

    query = "开头那段话" + "填充" * (ss.MAX_QUERY_CHARS * 2)
    report = searcher.search(query)

    assert report.truncated_query is True
    assert len(report.query) == ss.MAX_QUERY_CHARS
    assert [hit.session_id for hit in report.hits] == ["s-long"]

    short = searcher.search("开头那段话")
    assert short.truncated_query is False
    assert short.query == "开头那段话"


# ---------------------------------------------------------------- 4. 有界
def test_result_count_is_capped_and_the_cap_is_reported(ns_dir, searcher):
    """结果条数上限：命中总数如实报出，返回的只留前 `MAX_RESULTS` 条。"""
    pairs = [("user", f"苹果第 {index} 次") for index in range(ss.MAX_RESULTS + 12)]
    _write_session(ns_dir, "s-many", _messages(*pairs))

    report = searcher.search("苹果")

    assert report.total_matches == ss.MAX_RESULTS + 12
    assert len(report.hits) == ss.MAX_RESULTS
    assert report.truncated_results is True

    fewer = searcher.search("苹果", limit=3)
    assert len(fewer.hits) == 3
    assert fewer.truncated_results is True


def test_snippet_length_is_capped_and_clipping_is_visible(ns_dir, searcher):
    """片段长度上限：长消息只给窗口，省略号由预算内支付，`clipped` 自述被裁。"""
    body = "前" * 400 + "关键词在这里" + "后" * 400
    _write_session(ns_dir, "s-long-msg", _messages(("user", body)))

    hit = searcher.search("关键词").hits[0]

    assert len(hit.snippet) <= ss.MAX_SNIPPET_CHARS
    assert "关键词" in hit.snippet
    assert hit.clipped is True
    assert hit.snippet.startswith("…") and hit.snippet.endswith("…")

    short_hit = searcher.search("前").hits[0]
    assert len(short_hit.snippet) <= ss.MAX_SNIPPET_CHARS


def test_snippet_caps_hold_for_every_hit_across_many_sessions(ns_dir, searcher):
    for index in range(6):
        _write_session(ns_dir, f"s-cap-{index}",
                       _messages(("user", "关键词" + "垫" * (index * 90))),
                       updated_at=_at(index))

    report = searcher.search("关键词")

    assert len(report.hits) == 6
    assert all(len(hit.snippet) <= ss.MAX_SNIPPET_CHARS for hit in report.hits)


def test_scan_session_cap_stops_the_scan_and_says_so(ns_dir, searcher, monkeypatch):
    for index in range(6):
        _write_session(ns_dir, f"s-scan-{index}", _messages(("user", "扫描我")),
                       updated_at=_at(index))
    monkeypatch.setattr(ss, "MAX_SCAN_SESSIONS", 3)

    report = searcher.search("扫描我")

    assert report.scanned_sessions == 3
    assert report.truncated_scan is True
    assert len(report.hits) == 3


def test_scan_message_cap_stops_the_scan_and_says_so(ns_dir, searcher, monkeypatch):
    for index in range(4):
        _write_session(ns_dir, f"s-msg-{index}",
                       _messages(("user", "消息上限"), ("user", "消息上限")),
                       updated_at=_at(index))
    monkeypatch.setattr(ss, "MAX_SCAN_MESSAGES", 3)

    report = searcher.search("消息上限")

    assert report.scanned_messages == 3
    assert report.truncated_scan is True
    assert report.total_matches == 3


def test_per_session_message_cap_is_applied(ns_dir, searcher, monkeypatch):
    monkeypatch.setattr(ss, "MAX_MESSAGES_PER_SESSION", 2)
    _write_session(ns_dir, "s-deep", _messages(
        ("user", "第一层"), ("user", "第二层"), ("user", "第三层")))

    report = searcher.search("第")

    assert report.scanned_messages == 2
    assert {hit.message_index for hit in report.hits} == {0, 1}


def test_oversized_message_content_is_truncated_at_index_time(ns_dir, searcher, monkeypatch):
    """单条索引字数上限：超出的部分不建索引（省内存的代价，写成用例而不是暗坑）。"""
    monkeypatch.setattr(ss, "INDEX_CHARS_PER_MESSAGE", 50)
    _write_session(ns_dir, "s-tail", _messages(("user", "垫" * 200 + "藏在尾巴里")))
    _write_session(ns_dir, "s-head", _messages(("user", "藏在开头里" + "垫" * 200)))

    assert [hit.session_id for hit in searcher.search("藏在开头").hits] == ["s-head"]
    assert searcher.search("尾巴里").hits == ()
    assert searcher.stats()["messages_truncated"] == 2


# ---------------------------------------------------------------- 5. 索引/缓存上限
def test_cache_reuses_unchanged_files_and_reloads_changed_ones(ns_dir, searcher):
    path = _write_session(ns_dir, "s-cache", _messages(("user", "第一版内容")))

    first = searcher.search("第一版")
    second = searcher.search("第一版")

    assert (first.cache_misses, first.cache_hits) == (1, 0)
    assert (second.cache_misses, second.cache_hits) == (0, 1)
    assert searcher.stats()["sessions"] == 1

    _write_session(ns_dir, "s-cache", _messages(("user", "第二版内容长一点")))
    import os
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))

    third = searcher.search("第二版")

    assert (third.cache_misses, third.cache_hits) == (1, 0)
    assert [hit.session_id for hit in third.hits] == ["s-cache"]
    assert searcher.search("第一版").hits == ()


def test_cache_never_exceeds_its_char_budget(ns_dir, searcher, monkeypatch):
    """字符预算：撞上限就淘汰最久没用的，占用**永远**不越界，结果一条不少。"""
    monkeypatch.setattr(ss, "CACHE_MAX_CHARS", 300)
    for index in range(6):
        _write_session(ns_dir, f"s-budget-{index}",
                       _messages(("user", "预算" + "肉" * 100)),
                       updated_at=_at(index))

    report = searcher.search("预算")
    stats = searcher.stats()

    assert len(report.hits) == 6
    assert stats["chars"] <= ss.CACHE_MAX_CHARS
    assert stats["sessions"] <= 6

    for _ in range(3):
        assert len(searcher.search("预算").hits) == 6
        assert searcher.stats()["chars"] <= ss.CACHE_MAX_CHARS


def test_cache_session_and_message_counts_are_capped(ns_dir, searcher, monkeypatch):
    monkeypatch.setattr(ss, "CACHE_MAX_SESSIONS", 2)
    monkeypatch.setattr(ss, "CACHE_MAX_MESSAGES", 3)
    for index in range(5):
        _write_session(ns_dir, f"s-cap2-{index}", _messages(
            ("user", "条目"), ("user", "条目")), updated_at=_at(index))

    searcher.search("条目")
    stats = searcher.stats()

    assert stats["sessions"] <= 2
    assert stats["messages"] <= 3
    assert len(searcher.search("条目").hits) == 10


def test_a_single_session_over_the_char_budget_is_simply_not_cached(
        ns_dir, searcher, monkeypatch):
    """单条超预算：不缓存（内存不炸），但查询照样能查到它。"""
    monkeypatch.setattr(ss, "CACHE_MAX_CHARS", 40)
    _write_session(ns_dir, "s-fat", _messages(("user", "肥" * 200)))

    first = searcher.search("肥")

    assert len(first.hits) == 1
    assert searcher.stats()["sessions"] == 0
    assert searcher.search("肥").cache_misses == 1


def test_warm_parses_without_matching_so_the_first_search_is_already_hot(ns_dir, searcher):
    """预热：只解析不匹配，之后的查询零 miss（把冷态成本挪到 worker 线程里付）。"""
    _write_session(ns_dir, "s-warm-a", _messages(("user", "预热甲")), updated_at=_at(1))
    _write_session(ns_dir, "s-warm-b", _messages(("user", "预热乙")), updated_at=_at(2))

    assert searcher.warm() == 2
    assert searcher.stats()["sessions"] == 2

    report = searcher.search("预热")
    assert report.cache_misses == 0
    assert report.cache_hits == 2
    assert len(report.hits) == 2


def test_warm_honours_the_session_cap_and_the_cancel_flag(ns_dir, searcher):
    for index in range(4):
        _write_session(ns_dir, f"s-warm-{index}", _messages(("user", "预热")),
                       updated_at=_at(index))

    assert searcher.warm(sessions=2) == 2
    assert searcher.stats()["sessions"] == 2

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ss.SearchCancelled):
        searcher.warm(cancel=cancel)


def test_clear_cache_forgets_everything_without_touching_disk(ns_dir, searcher):
    _write_session(ns_dir, "s-clear", _messages(("user", "清缓存")))
    before = _snapshot(ns_dir.parent)
    searcher.search("清缓存")
    assert searcher.stats()["sessions"] == 1

    searcher.clear_cache()

    assert searcher.stats()["sessions"] == 0
    assert searcher.stats()["chars"] == 0
    assert _snapshot(ns_dir.parent) == before
    assert searcher.search("清缓存").hits


# ---------------------------------------------------------------- 6. 坏数据
def test_broken_session_files_are_skipped_without_aborting(ns_dir, searcher):
    _write_session(ns_dir, "s-good", _messages(("user", "好文件里的关键词")))
    (ns_dir / "s-broken-json.json").write_text("{ not json", encoding="utf-8")
    (ns_dir / "s-list-root.json").write_text("[1, 2, 3]", encoding="utf-8")
    (ns_dir / "s-string-root.json").write_text('"just a string"', encoding="utf-8")
    (ns_dir / "s-no-messages.json").write_text(
        json.dumps({"session_id": "s-no-messages", "character_id": ASSISTANT_NAMESPACE}),
        encoding="utf-8")
    (ns_dir / "s-bad-bytes.json").write_bytes(b"\xff\xfe\x00\x01not utf-8")
    (ns_dir / "s-dir-as-json.json").mkdir()

    report = searcher.search("关键词")

    assert [hit.session_id for hit in report.hits] == ["s-good"]
    assert report.skipped_sessions == 4
    assert report.scanned_sessions == 6


def test_broken_files_do_not_corrupt_the_cache(ns_dir, searcher):
    (ns_dir / "s-bad.json").write_text("{", encoding="utf-8")
    _write_session(ns_dir, "s-good", _messages(("user", "缓存别被坏文件带歪")))

    assert searcher.search("缓存").hits
    assert searcher.search("缓存").hits
    assert searcher.stats()["sessions"] == 1


def test_oversized_session_file_is_skipped(ns_dir, searcher, monkeypatch):
    """单文件字节上限：一份过大（或正在被写大）的会话不读进内存，只丢那一份。

    上限用"两份真实文件的中间值"钉住，不靠猜字节数——这样断言的是**判据**而不是
    某个尺寸的实现细节。
    """
    small = _write_session(ns_dir, "s-small", _messages(("user", "关键词")))
    huge = _write_session(ns_dir, "s-huge", _messages(("user", "关键词" + "垫" * 4000)))
    monkeypatch.setattr(
        ss, "MAX_FILE_BYTES", (small.stat().st_size + huge.stat().st_size) // 2)

    report = searcher.search("关键词")

    assert [hit.session_id for hit in report.hits] == ["s-small"]
    assert report.skipped_sessions == 1
    assert report.scanned_sessions == 2


def test_a_file_that_grew_between_enumeration_and_read_is_skipped(ns_dir, searcher, monkeypatch):
    """枚举之后被写大的文件：读的时候按字节数兜底，既不读进内存也不改名隔离。

    这是 `len(raw) > MAX_FILE_BYTES` 那条防御分支唯一能确定性命中的姿势——把枚举
    结果钉成"当时还很小"的签名，磁盘上却已经很大（另一个窗口正在写）。
    """
    _write_session(ns_dir, "s-grow", _messages(("user", "关键词" + "垫" * 4000)))
    stale = [(path, (sig[0], 10, sig[2]), cid, name)
             for path, sig, cid, name in searcher._candidates()]
    monkeypatch.setattr(searcher, "_candidates", lambda: stale)
    monkeypatch.setattr(ss, "MAX_FILE_BYTES", 100)
    before = _snapshot(ns_dir.parent)

    report = searcher.search("关键词")

    assert report.hits == ()
    assert report.skipped_sessions == 1
    assert _snapshot(ns_dir.parent) == before


def test_a_disappearing_directory_is_not_an_error(tmp_path):
    missing = tmp_path / "sessions" / "nowhere"
    report = ss.SessionSearcher([missing]).search("任何东西")
    assert report.hits == ()
    assert report.scanned_sessions == 0


# ---------------------------------------------------------------- 7. 只读
def test_search_never_writes_anything_not_even_a_sidecar(ns_dir, searcher, monkeypatch):
    """只读证明：整棵目录快照前后逐字节相同，且没有多出 `.meta` / `.corrupt-`。

    语料里刻意放一份**超上限**的大文件与一份坏 JSON：这两条是最容易被写成"顺手
    整理/隔离一下"的路径，而检索不许替存储层做任何一次写。
    """
    small = _write_session(ns_dir, "s-ro", _messages(("user", "只读关键词")))
    huge = _write_session(ns_dir, "s-ro-huge", _messages(("user", "只读关键词" + "垫" * 4000)))
    monkeypatch.setattr(
        ss, "MAX_FILE_BYTES", (small.stat().st_size + huge.stat().st_size) // 2)
    (ns_dir / "s-ro-broken.json").write_text("{", encoding="utf-8")
    before = _snapshot(ns_dir.parent)

    for _ in range(3):
        searcher.search("只读关键词")
        searcher.search("坏文件")
        searcher.search("")

    assert _snapshot(ns_dir.parent) == before
    assert not list(ns_dir.parent.rglob("*.meta"))
    assert not list(ns_dir.parent.rglob("*.corrupt-*"))


def test_search_does_not_quarantine_a_corrupt_file(ns_dir, searcher):
    """坏文件由 `SessionStore.load` 负责隔离；检索**不**替它改名（那是一次写）。"""
    broken = ns_dir / "s-broken.json"
    broken.write_text("{", encoding="utf-8")

    searcher.search("任何东西")

    assert broken.is_file()
    assert broken.read_text(encoding="utf-8") == "{"


def test_searching_a_real_store_written_session_is_read_only(tmp_path):
    """真实 `SessionStore.save()` 写出的文件：只检索，不碰 writer 也不改盘。"""
    from pet.chat import session_store as store_mod
    from pet.chat.models import ChatMessage, ChatSession

    root = tmp_path / "sessions"
    store = store_mod.SessionStore(tmp_path, "")
    session = ChatSession.create(ASSISTANT_NAMESPACE, "p", "sys")
    session.messages = [ChatMessage("user", "真实写盘通道里的关键词")]
    assert store.save(session) is True
    assert store.flush(timeout=10.0) is True

    folder = root / ASSISTANT_NAMESPACE
    before = _snapshot(root)
    report = ss.SessionSearcher([folder]).search("真实写盘")

    assert [hit.session_id for hit in report.hits] == [session.session_id]
    assert _snapshot(root) == before


# ---------------------------------------------------------------- 8. 凭据
def test_credentials_are_masked_before_they_reach_the_index_or_a_snippet(ns_dir, searcher):
    secret = "sk-proj-AbCdEf0123456789AbCdEf0123456789"
    _write_session(ns_dir, "s-secret", _messages(
        ("user", f"我的备用令牌 {secret} 你帮我看看"),
        ("assistant", "不要把密钥贴在对话里。"),
    ))

    report = searcher.search("备用令牌")

    assert len(report.hits) == 1
    snippet = report.hits[0].snippet
    assert secret not in snippet
    assert "备用令牌" in snippet
    assert ss.MASK in snippet
    assert secret not in json.dumps(searcher.stats(), ensure_ascii=False)
    # 密钥本身也不再是检索入口：搜它搜不到，搜周围的话照样搜得到
    assert searcher.search(secret).hits == ()


def test_password_assignment_shapes_are_masked_too(ns_dir, searcher):
    _write_session(ns_dir, "s-pw", _messages(("user", "数据库密码是 hunter2hunter2")))

    snippet = searcher.search("数据库").hits[0].snippet

    assert "hunter2hunter2" not in snippet
    assert ss.MASK in snippet


def test_system_prompt_and_reasoning_channels_are_not_indexed(ns_dir, searcher):
    """只索引 `content`：system 提示词、思考过程、活动流都不进索引（第二条凭据出口）。"""
    _write_session(
        ns_dir, "s-side", _messages(("user", "正文里没有那个词")),
        system_prompt="系统提示里有一个独特词 甲甲甲")
    payload = json.loads((ns_dir / "s-side.json").read_text(encoding="utf-8"))
    payload["messages"][0]["reasoning"] = "思考里也有一个独特词 乙乙乙"
    payload["messages"][0]["activity"] = ["活动里还有一个独特词 丙丙丙"]
    (ns_dir / "s-side.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    assert searcher.search("甲甲甲").hits == ()
    assert searcher.search("乙乙乙").hits == ()
    assert searcher.search("丙丙丙").hits == ()
    assert searcher.search("正文里").hits


# ---------------------------------------------------------------- 9. 可取消
def test_cancel_before_the_scan_raises_immediately(ns_dir, searcher):
    _write_session(ns_dir, "s-cancel", _messages(("user", "取消关键词")))
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(ss.SearchCancelled):
        searcher.search("取消关键词", cancel=cancel)
    assert searcher.stats()["sessions"] == 0


def test_cancel_midway_stops_without_publishing_partial_results(ns_dir, searcher, monkeypatch):
    monkeypatch.setattr(ss, "CANCEL_CHECK_EVERY", 1)
    for index in range(8):
        _write_session(ns_dir, f"s-c{index}", _messages(("user", "取消中途")),
                       updated_at=_at(index))
    cancel = threading.Event()
    seen = {"n": 0}

    def _on_scan(_message):
        seen["n"] += 1
        if seen["n"] == 3:
            cancel.set()

    with pytest.raises(ss.SearchCancelled):
        searcher.search("取消中途", cancel=cancel, on_message=_on_scan)

    assert 0 < seen["n"] < 8


def test_an_object_with_is_set_is_enough(tmp_path):
    """取消协议只要求 `is_set()`（`threading.Event` 的形状），不绑定 Qt。"""
    class _Flag:
        def is_set(self):
            return True

    with pytest.raises(ss.SearchCancelled):
        ss.SessionSearcher([tmp_path]).search("随便", cancel=_Flag())


# ---------------------------------------------------------------- 10. 静态钉子
def test_the_documented_bounds_are_pinned():
    """报告里写死的每个上限都在这里钉住：改数值必须同时改报告与用例。"""
    assert ss.MAX_QUERY_CHARS == 200
    assert ss.MAX_TERMS == 12
    assert ss.MAX_RESULTS == 50
    assert ss.MAX_SNIPPET_CHARS == 160
    assert ss.MAX_SCAN_SESSIONS == 300
    assert ss.MAX_SCAN_MESSAGES == 20_000
    assert ss.MAX_FILE_BYTES == 4 * 1024 * 1024
    assert ss.MAX_MESSAGES_PER_SESSION == 2_000
    assert ss.INDEX_CHARS_PER_MESSAGE == 4_000
    assert ss.CACHE_MAX_CHARS == 2_000_000
    assert ss.CACHE_MAX_SESSIONS == 300
    assert ss.CACHE_MAX_MESSAGES == 20_000
    assert ss.CANCEL_CHECK_EVERY == 64
    assert ss.MASK


def test_the_kernel_imports_without_qt():
    """脱离 Qt 的证据：新解释器里 import 完不许有 PySide6，也不许起线程。"""
    code = (
        "import sys, threading;"
        "import pet.assistant.session_search;"
        "qt = any(m == 'PySide6' or m.startswith('PySide6.') for m in sys.modules);"
        "print('QT=%s THREADS=%d' % (qt, threading.active_count()))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr
    assert "QT=False THREADS=1" in out.stdout, out.stdout


def test_the_kernel_starts_no_threads_and_no_timers(ns_dir, searcher):
    source = inspect.getsource(ss)
    for forbidden in ("threading.Thread(", "QTimer", ".after(", "while True"):
        assert forbidden not in source, forbidden

    before = threading.active_count()
    _write_session(ns_dir, "s-thread", _messages(("user", "线程")))
    searcher.search("线程")
    searcher.search("线程")
    searcher.clear_cache()
    assert threading.active_count() == before


def test_the_kernel_never_enumerates_the_sessions_root():
    """守卫自证：不许出现 `<x>.root` 上的目录枚举（会把 assistant 目录当角色）。"""
    source = inspect.getsource(ss)
    for forbidden in (".root.iterdir(", ".root.glob(", ".root.walk("):
        assert forbidden not in source, forbidden
    assert "os.scandir(self.root" not in source
    assert "_sessions_root_enumeration" not in source


def test_searcher_for_config_uses_the_assistant_namespace(tmp_path):
    """`for_config` 走既有 `session.store()` 的根公式（不另写一份 sessions 路径）。"""
    class _Config:
        dir = str(tmp_path)
        instance_id = ""

    s = ss.SessionSearcher.for_config(_Config())

    assert [Path(d).parts[-1] for d in s.directories] == [ASSISTANT_NAMESPACE]
    assert Path(s.directories[0]).parent == tmp_path / "sessions"


def test_missing_directories_are_tolerated_by_the_module_entry_point(tmp_path):
    report = ss.search_sessions(tmp_path / "nope", "关键词")
    assert report.hits == ()
