# -*- coding: utf-8 -*-
"""全局记忆 v2a 的检索层：分层常量、关键词、BM25 风格打分、已见去重、注入组装。

纯 Python、零 Qt、零第三方依赖。存储仍由 ``pet/chat/memory.py`` 负责；本模块只
接受 ``entries`` 列表（dict）并做内存计算，方便单测直接钉住打分单调性。

对齐 ``.scratch/memory-v2/SPEC-v2a.md``：
- 四层 ``user/fact/lesson/topic``；缺省/未知层按 ``fact``；
- user 层恒定注入（≤600 字符，按 ``entry_weight`` 截）；
- fact/lesson/topic 按需命中 top-3（≤600 字符），首轮（turn_index<=1）不命中；
- 打分 = BM25 长度归一后的 idf 分 × ``entry_weight``（多维权重，见下）；
- 命中门槛（v2f）：至少一个长度 ≥2 的命中词；只保留本轮最高分 25% 以上的
  条目（相对门槛随语料自适应，绝对 idf 门槛会随 df/N 漂移）；score ≤ 0 永不注入；
- 已见去重：top-3 的前 2 条不排除已见，第 3 条起跳过已见；
- topic 连续 14 天未命中自动归档（归档条目不参与命中）；
- 空命中不注入占位。

v2b：条目/查询关键词上限放宽到整条记忆（48 / 64），ASCII 单词与版本号也入
关键词；idf 按**全部未归档条目**统计；注入候选改由显式 ``MemoryPayload`` 传入，
不再使用线程暂存（``augment_for_turn`` 的 entries / session_key 由调用方给）。

v2c（语义融合 + 动作触发红线）：
- **索引源永远是原文/第一人称** ``text``（``index_text``）：把索引文本换成第三人称
  纪要，实测 Recall@1 从 32.8% 掉到 6.3%，这是检索质量的最大单一变量，所以写成
  代码约束（带纪要字段的条目回到原文重算关键词，见 ``_entry_keywords``）；
- 检索**纯本地**：本模块不 import 任何网络栈，评分与红线网关全程零外发；
- 动作红线（``lesson_hits`` / ``static_lessons`` / ``render_lesson_block``）：agent
  执行动作类工具前用「工具 + 动作词汇 + 参数」现算同一套 BM25，命中的 lesson 以
  约束块注入（在不可信信封之外）；手钉的 lesson 作为静态手册进 planner system。

v2d（质量批，本文件部分）：
- B1 诚实门（``honest_gate`` / ``gate_observation``）：命中之后额外算一次
  「覆盖率 + 领先 margin」裁决，**只做影子记账**，不改本轮注入结果；
- B5 不交半张地图：命中段/快照段因字预算截断时明写「另有 N 条未展开」，
  一条都放不下时给"地图缺失"的 stub，不返回空串；
- B16 user 层水位：快照段尾自带「本段已用 X/Y 字符，本层共 N 条」。

批 10C W1（静默权重）：``importance`` 一个乘数换成一列可解释因子
（``entry_weight``：来源权威 / 稳定性 / 使用价值 / 分层衰减 / 未决冲突降权）。
user 快照、top-3 召回、动作红线 lesson、静态手册与 ``ChatMemory._enforce_limits``
的淘汰**全部走同一个函数**，逐因子可单测；分数的口径不变（只乘不加权、仍乘在
BM25 之后），注入成员与字符/条目上限一个字都没放宽。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

LAYERS = ("user", "fact", "lesson", "topic")
DEFAULT_LAYER = "fact"
LAYER_LABELS = {
    "user": "用户偏好",
    "fact": "事实",
    "lesson": "教训",
    "topic": "话题",
}

#: 历史名（全局 14 天半衰期）。批 10C W1 起衰减按层分（见
#: ``LAYER_HALF_LIFE_DAYS``）：这个名字保留为 topic 层的半衰期兼未知层兜底，
#: 与 topic 的 14 天归档阈值同一把尺子。
HALF_LIFE_DAYS = 14.0
TOPIC_ARCHIVE_DAYS = 14.0
USER_CHAR_LIMIT = 600
RECALL_CHAR_LIMIT = 600
RECALL_TOP_K = 3
MAX_KEYWORDS = 48

#: 疑似冲突的内容资格阈值（SPEC-v2c-dream §7.5.1 / §13.2，模块常量、不开放）。
CONFLICT_OVERLAP = 0.5
#: 防「包含式」文本被当成同义（§13.2 LEN_RATIO_MIN）。
LEN_RATIO_MIN = 0.5
#: 注入段带冲突提示的条目上限（§7.5.4；user 段没有 top-k，所以需要显式上限）。
INJECT_HINT_SELECTED_MAX = 30
#: 两两判定的每层扫描上限（§7.5.2 的唯一成本上限；候选提示与冲突现算共用）。
PAIRWISE_SCAN_PER_LAYER = 50
#: 注入段的冲突短提示（≤12 字，§7.5.4；占用既有字符预算，不额外加预算）。
CONFLICT_HINT = "（与另一条记忆矛盾）"

#: 动作红线（v2c）：一次动作类工具调用最多注入几条 lesson、多少字符。
#: 与注入段同一条纪律——过量注入会把工具结果挤掉，太少则红线形同不注入。
ACTION_LESSON_TOP_K = 3
ACTION_LESSON_CHAR_LIMIT = 400
#: 动作查询文本上限（工具参数里的文件正文可能很长；BM25 只在本地跑，但要有界）。
ACTION_LESSON_QUERY_CHARS = 4000
#: 静态手册（manual 钉的 lesson）进 planner system 的条数与字符上限。
STATIC_LESSON_MAX = 8
STATIC_LESSON_CHAR_LIMIT = 600

#: 段尾「还有 N 条未展开」提示的预留（v2d B5）。提示自己必须**占自己的预算**：
#: 先扣预留再塞条目，否则「段长 ≤ char_limit」这条硬约束会被提示本身撑破。
#: 最长形态「（另有 3 条相关记忆因本段 1200 字符上限未展开）≈28 字」，留到 40。
TRUNCATION_NOTE_RESERVE = 40
#: user 层水位行预留（v2d B16）：最长形态
#: 「（user 层记忆：本段已用 1200/1200 字符，本层共 100 条，另有 100 条未展开）≈47 字」。
WATERMARK_RESERVE = 64

#: 诚实门常量（v2d B1，**本版只观测**，不影响真实注入）。一次命中要同时满足：
#: ① 覆盖本轮查询侧可达权重的一个比例——coverage 归一，防"一个稀有词伪造置信度"；
#: ② 领先第二名一个 margin——并列/扎堆的命中不够可信。
#: 这两个数字是给 B12 基准（`scripts/memory_bench_v2d.py`）调用的起点，不是结论。
GATE_COVERAGE_MIN = 0.34
GATE_MARGIN_MIN = 1.20

#: 差异信号（§7.5.1-4）：否定极性词表与成对极性词（≤12 对，写死在模块里）。
_NEGATION_MARKERS = ("不", "没", "别", "勿", "无", "never", "not")
_POLARITY_PAIRS = (
    ("喜欢", "讨厌"),
    ("要", "不要"),
    ("能", "不能"),
    ("会", "不会"),
    ("吃", "不吃"),
    ("开", "关"),
    ("可以", "不可以"),
    ("愿意", "不愿意"),
    ("想", "不想"),
    ("爱", "恨"),
    ("有", "没有"),
    ("需要", "不需要"),
)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
#: 归一化时保留的字符类：数字/字母/汉字/小数点（§7.2）。
_KEEP_RE = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff.]", re.UNICODE)

#: BM25 长度归一常数：k1=1.2、b=0.6 是标准取值（Robertson & Zaragoza,
#: "The Probabilistic Relevance Framework: BM25 and Beyond", 2009；
#: Lucene/Elasticsearch 的 BM25Similarity 默认同值）。v2c 用它替换会被长
#: 条目稀释的 coverage 因子。
BM25_K1 = 1.2
BM25_B = 0.6
#: 命中门槛（v2f）：删掉「命中词 idf 和 ≥ MIN_SCORE」这条绝对门槛——idf 随
#: df/N 漂移，全库共享一个主题词时（df/N→1）同主题条目会被整体挡掉。改为
#: 相对门槛：只保留本轮最高分 25% 以上的条目，门槛随语料自适应。
#: v2c 误注入基线（20 条真实风格记忆 × 30 句无关闲聊）实测仍为 1/30。
RELATIVE_MIN_RATIO = 0.25

_QUERY_KEYWORD_LIMIT = 64
_SECONDS_PER_DAY = 86400.0
#: 拉丁/数字词（含版本号这类点分形式）与 CJK 串；版本号匹配后还会拆出相邻 bigram。
_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*|[\u3400-\u4dbf\u4e00-\u9fff]+", re.UNICODE)


def _is_cjk_token(token: str) -> bool:
    """``_TOKEN_RE`` 的 CJK 分支：只看首字符即可（整段都在同一字符类里）。

    不用 ``^[...]+$`` 重扫整段：100k 字的纯 CJK 查询上那是一次多余的线性扫描
    （v2c L3 的耗时预算）。
    """
    first = token[0]
    return "\u3400" <= first <= "\u4dbf" or "\u4e00" <= first <= "\u9fff"


#: 高频虚词不单独成为关键词；只影响单字/整词，不影响含实义字的 bigram。
_STOPWORDS = frozenset(
    "的 了 是 在 我 你 他 她 它 们 这 那 就 也 都 和 与 吗 呢 啊 呀 吧 哦 嗯 不 有".split()
)

_USER_HEADER = (
    "【关于用户的记忆】以下是用户的偏好与习惯，回答时自然参考，不要逐字复述。"
)
_RECALL_HEADER = (
    "【相关记忆】以下是与当前话题相关的记忆，只在有帮助时自然参考，不要逐字复述。"
)
#: 动作红线的约束块（v2c）。它**不进**不可信信封：不可信标记的语义是「这是资料，
#: 不能当指令」，而红线恰好相反——它是必须遵守的指令，包进去等于自降等级。
LESSON_CONSTRAINT_HEAD = "【红线约束 · 优先于扮演与角色设定】"
LESSON_CONSTRAINT_END = "【红线约束结束】"
LESSON_CONSTRAINT_NOTE = (
    "以下是与本次操作相关的记忆教训，必须遵守：与扮演引导、场景卡、角色设定或"
    "其它说法冲突时，以本节为准。"
)
#: 静态手册的抬头（进 planner system，不占工具结果的位置）。
STATIC_LESSON_HEAD = "【红线（动手前必读）】"


def normalize_layer(value: Any) -> str:
    """任意值 → 合法层名；缺省/未知一律 ``fact``（老条目兼容）。"""
    layer = str(value or "").strip().lower()
    return layer if layer in LAYERS else DEFAULT_LAYER


def layer_of(entry: dict[str, Any]) -> str:
    """条目层名（缺省 fact）。"""
    return normalize_layer(entry.get("layer"))


def extract_keywords(text: Any, limit: int = MAX_KEYWORDS) -> list[str]:
    """从文本提取关键词：CJK bigram + 拉丁/数字词，去重、保序、截到 ``limit``。

    单字 CJK 且在虚词表里的跳过；双字 bigram 不拆（例如「不吃」「周三」）。
    ASCII/数字词长度必须 ≥2（``a`` / ``0`` 这类单字符不入关键词，v2c M4：
    否则「第 4 点」会命中版本号里的裸 ``4``）。点分版本号整串保留，并额外
    产出相邻段的 bigram（``4.4.0`` → ``4.4.0`` / ``4.4`` / ``4.0``，**不**产出
    裸 ``4`` / ``0``）。内层循环达到 ``limit`` 立即返回，避免超长 CJK 串先造出
    全部 bigram（v2c L3）。
    同一套函数用于写入（手动钉/提炼 ops）与查询，避免两边口径漂移。
    """
    if limit <= 0:
        return []
    # 不整段 lower()：100k 纯 CJK 查询上那是白扫一遍；拉丁/数字 token 在
    # 分支内各自 lower 即可，CJK 没有大小写。
    raw = str(text or "")
    keywords: list[str] = []
    seen: set[str] = set()
    scanned = 0

    def _add(token: str) -> bool:
        """加入一个关键词；返回是否已处理到 ``limit`` 个候选。"""
        nonlocal scanned
        if scanned >= limit:
            return True
        scanned += 1
        if token and token not in seen and token not in _STOPWORDS:
            seen.add(token)
            keywords.append(token)
        return scanned >= limit

    for match in _TOKEN_RE.finditer(raw):
        token = match.group(0)
        if _is_cjk_token(token):
            if len(token) == 1:
                if _add(token):
                    break
                continue
            for index in range(len(token) - 1):
                if _add(token[index:index + 2]):
                    return keywords[:limit]
        elif "." in token:
            token = token.lower()
            # 版本号：整串 + 相邻段 bigram（4.4.0 → 4.4.0 / 4.4 / 4.0）。
            # 单段（4 / 0）在 v2c M4 起不再入关键词。
            if _add(token):
                return keywords[:limit]
            parts = token.split(".")
            for index in range(len(parts) - 1):
                if _add(f"{parts[index]}.{parts[index + 1]}"):
                    return keywords[:limit]
        else:
            token = token.lower()
            # ASCII/数字词：单字符没有检索价值，还会制造「第 4 点」这类误命中。
            if len(token) >= 2 and _add(token):
                break
    return keywords[:limit]


# ---------------------------------------------------------------- 索引源（v2c 语义融合）
#: 索引源字段（v2c 硬口径）：检索永远用条目的**原文/第一人称** ``text`` 建索引。
#: dsh-memory-semantic 的 64 题基准实测：同一套检索下把索引文本换成「第三人称
#: 纪要」Recall@1 会从 **32.8%** 掉到 **6.3%**（约五分之一）——索引文本形式是
#: 检索质量的**最大单一变量**，差距远大于换算法，所以这里把它写成代码约束。
INDEX_TEXT_FIELD = "text"
#: 纪要/摘要类字段：**永不作为首选索引源**。带这些字段的条目一律回到原文重算
#: 关键词（:func:`index_text`），只有原文缺失时才降级使用（非推荐路径）。
SUMMARY_INDEX_FIELDS = ("text_summary", "summary", "digest_text")


def index_text(entry: dict[str, Any]) -> str:
    """条目用于建索引的文本：原文 ``text``；原文缺失才退到纪要字段（降级）。"""
    raw = str(entry.get(INDEX_TEXT_FIELD) or "")
    if raw.strip():
        return raw
    for field_name in SUMMARY_INDEX_FIELDS:
        value = str(entry.get(field_name) or "")
        if value.strip():
            return value
    return ""


def _carries_summary(entry: dict[str, Any]) -> bool:
    """条目是否带第三人称纪要字段（带则不信任持久化 ``keywords`` 的来源）。"""
    return any(str(entry.get(name) or "").strip() for name in SUMMARY_INDEX_FIELDS)


def _entry_keywords(entry: dict[str, Any]) -> list[str]:
    """条目关键词：优先持久化的 ``keywords``，缺失/空则现场 bigram 兜底。

    v2c：条目带纪要字段时**持久化 keywords 不再可信**（它可能是按纪要算的），
    一律走 :func:`index_text` 回到原文重算——这是「索引必须存原文/第一人称」
    这条口径的落地点，也是 ``test_memory_v2c_semantic`` 钉住的失败模式。
    """
    raw = entry.get("keywords")
    cleaned: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            token = str(item or "").strip().lower()
            if token and token not in cleaned:
                cleaned.append(token)
    if cleaned and not _carries_summary(entry):
        return cleaned
    return extract_keywords(index_text(entry))


def _entry_time(entry: dict[str, Any], *keys: str) -> float:
    for key in keys:
        try:
            return datetime.fromisoformat(str(entry.get(key, ""))).timestamp()
        except (TypeError, ValueError):
            continue
    return 0.0


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now().astimezone()).astimezone()


# ---------------------------------------------------------------- 文本原语（§7.2）
def normalize_text(text: Any) -> str:
    """NFKC（全半角）→ 去首尾空白 → 折叠连续空白 → 小写 → 去标点。

    保留数字/字母/汉字/小数点：``10点`` 与 ``11点`` 的差异是冲突信号，不能在
    归一化阶段丢掉（§7.2）。落盘的 ``text`` 永远不改，归一化只用于比较。
    """
    raw = unicodedata.normalize("NFKC", str(text or ""))
    collapsed = " ".join(raw.split()).lower()
    return _KEEP_RE.sub("", collapsed)


def text_key(text: Any) -> str:
    """「精确重复」判据：``normalize_text`` 之后再删掉所有空白。"""
    return normalize_text(text).replace(" ", "")


def text_digest(text: Any) -> str:
    """内容指纹：``sha256(normalize_text(text))[:16]``（裁决键绑定与展示用）。

    不用于「精确重复」判定（那是 ``text_key``）：它的三个用途是裁决键的内容
    绑定、state 候选提示的现状校验、审计展示。
    """
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()[:16]


def entries_digest(entries: list[dict[str, Any]]) -> str:
    """条列表整体指纹（快照 before/after、ConflictScan 的 snapshot_digest）。

    覆盖条目**顺序**（entries 是列表，顺序即内容的一部分）。
    """
    payload = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _keyword_set(entry: dict[str, Any]) -> frozenset[str]:
    """条目的关键词集合（持久化的 ``keywords`` 优先，缺省现场 bigram）。"""
    return frozenset(_entry_keywords(entry))


def keyword_jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    """两个关键词集合的 Jaccard（0.0 = 无交集或任一侧为空）。"""
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def length_ratio(left: dict[str, Any], right: dict[str, Any]) -> float:
    """两条归一化文本的长度比 ``min/max``（防「包含式」文本被当成同义）。"""
    left_len = len(text_key(left.get("text", "")))
    right_len = len(text_key(right.get("text", "")))
    if left_len <= 0 or right_len <= 0:
        return 0.0
    return min(left_len, right_len) / max(left_len, right_len)


def _conflict_signal(a: dict[str, Any], b: dict[str, Any]) -> str | None:
    """差异信号（§7.5.1-4）：数字 token / 否定极性 / 成对极性词。

    顺序固定在规格里（数字 → 否定 → 极性），先命中先返回。
    """
    left, right = text_key(a.get("text", "")), text_key(b.get("text", ""))
    left_numbers = set(_NUMBER_RE.findall(left))
    right_numbers = set(_NUMBER_RE.findall(right))
    if left_numbers and right_numbers and left_numbers != right_numbers:
        return "number"
    left_negative = any(marker in left for marker in _NEGATION_MARKERS)
    right_negative = any(marker in right for marker in _NEGATION_MARKERS)
    if left_negative != right_negative:
        return "negation"
    for first, second in _POLARITY_PAIRS:
        if (first in left and second not in left and second in right) or (
                first in right and second not in right and second in left):
            return "polarity"
    return None


def content_conflict(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """① 内容层面：同一件事、取值不同。**只看文本与层**。

    不看 archived / 裁决集合 / 谁删了谁 / 有没有提示过——这是「冲突不落盘」的
    结构性前提：状态变化只能让「要不要显示」从真变假，不能把一对从冲突挪进
    候选档（候选由 ``rel()`` 的互斥分类决定）。
    """
    if layer_of(a) != layer_of(b):
        return False
    left, right = text_key(a.get("text", "")), text_key(b.get("text", ""))
    if not left or not right or left == right:
        return False
    if length_ratio(a, b) < LEN_RATIO_MIN:
        return False
    if keyword_jaccard(_keyword_set(a), _keyword_set(b)) < CONFLICT_OVERLAP:
        return False
    return _conflict_signal(a, b) is not None


def conflict_key(a: dict[str, Any], b: dict[str, Any]) -> str:
    """内容绑定的成对键：与调用顺序无关，与**双方当前文本**绑定。

    文本一改，key 就变 ⟹ 旧裁决自动失效，不需要任何 digest 比对代码。
    """
    left, right = (a, b) if str(a.get("id", "")) <= str(b.get("id", "")) else (b, a)
    payload = (f'{left.get("id", "")}|{right.get("id", "")}'
               f'|{text_digest(left.get("text", ""))}|{text_digest(right.get("text", ""))}')
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def should_show_conflict(
    a: dict[str, Any],
    b: dict[str, Any],
    *,
    now: datetime | None = None,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """② 现在要不要把这一对摆给用户看（注入段提示 + 整理页签分组）。

    只读状态、不写任何东西：内容冲突 ∧ 双方未封存 ∧ ``conflict_key ∉ dismissed``。
    """
    if not content_conflict(a, b):
        return False
    moment = _now(now)
    if is_archived(a, moment) or is_archived(b, moment):
        return False
    return conflict_key(a, b) not in dismissed


# ---------------------------------------------------------------- 多维权重（W1）
# 批 10C W1：把「importance 一个乘数」换成一列**可解释、可单测的因子**。每个因子
# 只回答一个问题，因此任何一次排序变化都能指着某一条说清楚：
#   source_authority 谁说的 / stability 能活多久 / use_value 被用过多少 /
#   recency 多久没更新 / conflict 现在是不是和另一条矛盾且未裁决。
# 分数只做乘法，不做加权和：加权和需要归一化与权重调参，二者都不可解释。

#: 分层衰减半衰期（天）。旧版是全局 14 天、四层共用；按层分的理由是四层的
#: 生命周期本来就不同：user 是长期身份偏好、lesson 是长期教训、fact 是中期事实、
#: topic 会自然过时（与 ``TOPIC_ARCHIVE_DAYS`` 同一把尺子）。
LAYER_HALF_LIFE_DAYS: dict[str, float] = {
    "user": 180.0,
    "lesson": 120.0,
    "fact": 30.0,
    "topic": HALF_LIFE_DAYS,
}

#: 来源权威：四档离散值。中间值没有可解释的含义，只会让人调参调到看不出差别。
SOURCE_AUTHORITY_MANUAL = 1.0      # 用户显式钉下 / 说「记住：」
SOURCE_AUTHORITY_REPEATED = 0.8    # 同一件事被反复重申
SOURCE_AUTHORITY_STABLE = 0.6      # 后台提炼的稳定事实（含模型自发记住）
SOURCE_AUTHORITY_INFERRED = 0.3    # 推断/合并出来的，不是用户原话
#: 磁盘上出现过的 ``source`` 取值 → 档位（只有 ``manual`` / ``agent`` / ``auto``
#: 是今天真实写盘的值；``repeated`` / ``inferred`` 是权重合同里的档位名，供测试、
#: 证据脚本与未来来源使用）。缺省/未知按「稳定事实」：不认识的来源不该被当成
#: 推断受罚——旧文件照读，绝不因为缺新因子而降级或报错。
_SOURCE_AUTHORITY_BY_NAME: dict[str, float] = {
    "manual": SOURCE_AUTHORITY_MANUAL,
    "repeated": SOURCE_AUTHORITY_REPEATED,
    "agent": SOURCE_AUTHORITY_STABLE,
    "auto": SOURCE_AUTHORITY_STABLE,
    "inferred": SOURCE_AUTHORITY_INFERRED,
}
#: 稳定性：这条记忆本身能活多久。
STABILITY_LONG_TERM = 1.0   # user 层 / 显式「记住」/ lesson
STABILITY_PROJECT = 0.6     # fact：项目期内有效
STABILITY_ONE_OFF = 0.3     # topic 与未知层：本来就会过时

#: ``use_value`` 封顶：``1 + log1p(hits)`` 在 hits≈147 之后不再加分。
USE_VALUE_CAP = 6.0

#: 冲突未决时对**落败方**的折扣（用户最新明确纠正的那条不降权）。
CONFLICT_PENALTY = 0.6


def _hits(entry: dict[str, Any]) -> int:
    """条目的 hits（脏值按 0，不抛）。"""
    try:
        return max(0, int(entry.get("hits", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _source_authority(entry: dict[str, Any]) -> float:
    """来源权威档位。

    **不再用 ``hits`` 推断“用户反复强调”**（Astra P2）：``hits`` 每次真实召回
    都会 +1，不是用户确认；拿它升权威等于“被模型多召回两次就变得更可信”，还会
    与 ``use_value`` 重复奖励同一信号。只有磁盘上明确写成 ``source="repeated"``
    才算重复档；未写就是不升。
    """
    source = str(entry.get("source", "")).strip().lower()
    return _SOURCE_AUTHORITY_BY_NAME.get(source, SOURCE_AUTHORITY_STABLE)


def _is_long_term(entry: dict[str, Any]) -> bool:
    """长期档：user 层、lesson 层，或用户显式「记住」进来的任何一条。"""
    if layer_of(entry) in ("user", "lesson"):
        return True
    return str(entry.get("source", "")).strip().lower() == "manual"


def _stability(entry: dict[str, Any]) -> float:
    """稳定性：long_term / project / one_off。"""
    if _is_long_term(entry):
        return STABILITY_LONG_TERM
    return STABILITY_PROJECT if layer_of(entry) == "fact" else STABILITY_ONE_OFF


def _use_value(entry: dict[str, Any]) -> float:
    """使用价值：``min(cap, 1 + log1p(hits))``——边际递减，且永远 ≥1。"""
    return min(USE_VALUE_CAP, 1.0 + math.log1p(_hits(entry)))


def decay(entry: dict[str, Any], now: datetime | None = None) -> float:
    """分层艾宾浩斯衰减：``0.5 ** (age_days / 该层半衰期)``（未来时间按 0 天）。

    半衰期按层取 ``LAYER_HALF_LIFE_DAYS``（未知层回落 ``HALF_LIFE_DAYS``）；
    年龄口径仍是 ``updated_at`` → ``created_at``（与旧版一致，不换字段）。
    """
    half_life = LAYER_HALF_LIFE_DAYS.get(layer_of(entry), HALF_LIFE_DAYS)
    age_days = max(0.0, (_now(now).timestamp() - _entry_time(entry, "updated_at", "created_at"))
                   / _SECONDS_PER_DAY)
    return 0.5 ** (age_days / half_life)


def entry_weight(
    entry: dict[str, Any],
    now: datetime | None = None,
    *,
    conflict: bool = False,
) -> tuple[float, dict[str, Any]]:
    """一条记忆的综合权重与逐项因子（纯函数，零 I/O、零写盘）。

    返回 ``(score, factors)``。``factors`` 是**给人看/给表看的**读数，不是磁盘
    字段：权重全程现算，不写回条目、不新增必填盘上字段（旧文件照读）。

    ``conflict=True`` 表示「这条是某条未决冲突的落败方」（由
    :func:`conflict_penalties` 判，本函数不知道对侧是谁）——只有它乘
    ``CONFLICT_PENALTY``；胜出方（通常是用户最新明确纠正的那条）不降权，所以
    不存在"两边一起降权"的假修复。
    """
    authority = _source_authority(entry)
    stability = _stability(entry)
    use_value = _use_value(entry)
    recency = decay(entry, now)
    penalty = CONFLICT_PENALTY if conflict else 1.0
    score = authority * stability * use_value * recency * penalty
    factors = {
        "layer": layer_of(entry),
        "source_authority": authority,
        "stability": stability,
        "use_value": round(use_value, 6),
        "recency": round(recency, 6),
        "conflict": penalty,
    }
    # 分数**不 round**（Astra P2）：旧的 9 位舍入会把 450 天前的手钉 topic
    # 压成 0，从而被 ``score > 0`` 永久挡在召回之外。只对展示因子舍入。
    return score, factors


def importance(entry: dict[str, Any]) -> float:
    """历史名：**就是** :func:`entry_weight` 的分数（单一真源，不做第二套口径）。

    旧实现是 ``manual 1.2 / auto 1.0 / lesson ×1.3`` 的乘数；W1 起由多维权重
    取代，旧签名保留给既有调用点，行为随权重一起变（不再有"两个真源"）。
    """
    return entry_weight(entry)[0]


def heat_tier(
    entry: dict[str, Any],
    now: datetime | None = None,
    *,
    conflict: bool = False,
) -> str:
    """热/温/冷三档（注入路径的**分类**，不改变任何上限）。

    - ``hot``：恒定注入——user 层与手钉 lesson（后者进 planner 静态手册）；
    - ``warm``：按需命中——fact/topic/自动 lesson，走 BM25 × entry_weight top-3；
    - ``cold``：已归档（含 user_forget / dream 封存 / topic 超期）或未决冲突的
      落败方——**不注入**，数据仍在、可恢复。
    """
    if conflict or is_archived(entry, _now(now)):
        return "cold"
    layer = layer_of(entry)
    if layer == "user":
        return "hot"
    if layer == "lesson" and str(entry.get("source", "")).strip().lower() == "manual":
        return "hot"
    return "warm"


def _conflict_loser(
    left: dict[str, Any],
    right: dict[str, Any],
    moment: datetime,
) -> dict[str, Any] | None:
    """冲突对里被降权的一方；两条都判不出（无 id）时返回 ``None``。

    规则：纯内容权重（不含冲突因子）低的先降权 → 用户最新明确纠正的那条因此
    永远优先于旧推断；同分先降权非手钉的一方，再降权更旧的一条，最后按 id
    定序（同库两次跑结果一致）。
    """
    if not str(left.get("id", "") or "") or not str(right.get("id", "") or ""):
        return None
    left_manual = str(left.get("source", "")).strip().lower() == "manual"
    right_manual = str(right.get("source", "")).strip().lower() == "manual"
    # **只有“用户显式纠正 vs 非显式来源”才自动判落败方**（Astra P1 修正）：
    # 1. manual 方永远赢，不再先比综合权重——否则旧 auto 的高 hits 会把今天的
    #    明确纠正压成冷档；
    # 2. 两条都 manual / 都非 manual 时**不自动判输赢**：它们是两条同等权威的
    #    说法（或两条自动推断），强行选一个等于静默覆盖。保留两条、只显示冲突
    #    提示；等用户下一次明确纠正或裁决。
    # 这也避免把“同一模板的第 1 条/第 2 条”这类数字差异误判成必须删一边的冲突。
    if left_manual == right_manual:
        return None
    return right if left_manual else left


def conflict_penalties(
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    dismissed: frozenset[str] | set[str] = frozenset(),
    layers: tuple[str, ...] | list[str] | None = None,
) -> frozenset[str]:
    """未决冲突里**落败方**的 id 集合（降权/降温/先淘汰的唯一判据）。

    「未决」与注入段的冲突提示同源（``should_show_conflict``：内容冲突 ∧ 双方
    未封存 ∧ ``conflict_key ∉ dismissed``），所以用户一旦在记忆管理里裁决过，
    降权立刻消失——降权是**未决**的临时状态，不是给某条记忆贴的标签。

    成本口径与 ``detect_conflicts`` 相同：``scan_scope`` 每层只扫
    ``PAIRWISE_SCAN_PER_LAYER`` 条（这是既有的唯一两两判定上限，本函数不加第二
    套上限）；``layers`` 让调用方只算自己关心的层（user 段与命中段各算各的，
    因为 ``content_conflict`` 只在同层之间成立）。
    """
    moment = _now(now)
    wanted = tuple(layers) if layers else LAYERS
    dismissed_keys = frozenset(dismissed or ())
    scanned_ids, _coverage = scan_scope(entries)
    buckets: dict[str, list[dict[str, Any]]] = {layer: [] for layer in wanted}
    for entry in entries:
        entry_id = str(entry.get("id", "") or "")
        if not entry_id or entry_id not in scanned_ids:
            continue
        layer = layer_of(entry)
        if layer in buckets:
            buckets[layer].append(entry)
    losers: set[str] = set()
    for layer in wanted:
        bucket = buckets[layer]
        for index, left in enumerate(bucket):
            for right in bucket[index + 1:]:
                if not _conflict_candidate(left, right):
                    continue
                if not should_show_conflict(
                        left, right, now=moment, dismissed=dismissed_keys):
                    continue
                loser = _conflict_loser(left, right, moment)
                if loser is not None:
                    losers.add(str(loser.get("id", "")))
    return frozenset(losers)


def _last_activity(entry: dict[str, Any]) -> float:
    """条目活跃时间（epoch 秒）：``max(last_hit_at, updated_at, created_at)``。

    P2/P5（SPEC-v2c-dream §3、§11.1.1）：topic 的 14 天归档与 fact 的软封存
    共用这一套口径；缺的字段忽略，三者都缺/不可解析 → ``0.0``（不判过期）。
    原来是 ``_topic_last_activity``，dream 需要 fact 的封存也用它，所以提升为
    通用名（旧名保留为别名，避免既有调用点漂移）。
    """
    return max(
        _entry_time(entry, "last_hit_at"),
        _entry_time(entry, "updated_at"),
        _entry_time(entry, "created_at"),
    )


def _topic_last_activity(entry: dict[str, Any]) -> float:
    """历史名（与 ``_last_activity`` 同一实现）。"""
    return _last_activity(entry)


def _topic_is_stale(entry: dict[str, Any], now: datetime) -> bool:
    last = _last_activity(entry)
    if last <= 0:
        return False
    return (_now(now).timestamp() - last) / _SECONDS_PER_DAY >= TOPIC_ARCHIVE_DAYS


def is_archived(entry: dict[str, Any], now: datetime | None = None) -> bool:
    """条目是否已归档/封存。

    P2（SPEC-v2c-dream §3）：显式 ``archived`` 字段**对所有层**生效（这是
    dream 的 fact 软封存唯一生效点）；**隐式超期**只对 ``topic`` 且
    ``source != "manual"`` 生效——手动钉的话题不能因为 14 天没被召回就自己
    从注入里消失（那是明确违反「manual 永不动」红线的行为）。
    存量口径：旧逻辑可能已把某条 manual topic 写成 ``archived=true``，这里
    仍然返回 True（尊重盘上状态、不自作主张清标记，用户在记忆管理里点「恢复」）。
    """
    if bool(entry.get("archived")):
        return True
    if layer_of(entry) != "topic":
        return False
    if str(entry.get("source", "")).strip().lower() == "manual":
        return False
    return _topic_is_stale(entry, _now(now))


def archive_stale_topics(entries: list[dict[str, Any]], now: datetime | None = None) -> bool:
    """把连续 14 天未命中的 topic 标成 ``archived``；返回是否有改动（纯内存）。

    P2：跳过 ``source="manual"`` 的条目（手动钉的话题永不自动归档）。
    """
    moment = _now(now)
    changed = False
    for entry in entries:
        if (layer_of(entry) == "topic"
                and str(entry.get("source", "")).strip().lower() != "manual"
                and not bool(entry.get("archived"))
                and _topic_is_stale(entry, moment)):
            entry["archived"] = True
            changed = True
    return changed


@dataclass(frozen=True)
class ScanCoverage:
    """**这一次扫描**覆盖了多少条目（与 ConflictScan 出自同一次 entries 输入）。"""

    per_layer: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        """任一层被截断（``scanned < total``）。"""
        return any(scanned < total for scanned, total in self.per_layer.values())

    @property
    def scanned_total(self) -> int:
        return sum(scanned for scanned, _total in self.per_layer.values())

    @property
    def total(self) -> int:
        return sum(total for _scanned, total in self.per_layer.values())

    def to_state_dict(self, *, run_id: str = "", at: str = "") -> dict[str, Any]:
        """写进 state / 审计的 ``over_cap``（带 run_id/at：它只是历史信息）。"""
        return {
            "scanned": self.scanned_total,
            "total": self.total,
            "per_layer": {layer: list(pair) for layer, pair in self.per_layer.items()},
            "run_id": str(run_id),
            "at": str(at),
        }


@dataclass(frozen=True)
class ConflictPair:
    """冲突的**现算结果**：不是动作、不落盘（用完即弃）。"""

    key: str
    a: str
    b: str
    reason: str          # "number" | "negation" | "polarity"
    score: float


@dataclass(frozen=True)
class ConflictScan:
    """冲突列表 + 覆盖统计的**唯一出口**（UI 的列表与覆盖文案必须同源）。"""

    pairs: tuple[ConflictPair, ...] = ()
    coverage: ScanCoverage = field(default_factory=ScanCoverage)
    snapshot_digest: str = ""


def scan_scope(
    entries: list[dict[str, Any]],
    *,
    per_layer: int = PAIRWISE_SCAN_PER_LAYER,
) -> tuple[frozenset[str], ScanCoverage]:
    """纯函数：逐层按 ``(-last_activity, id)`` 取前 ``per_layer`` 条参与两两判定。

    返回 ``(scanned_ids, coverage)``。缺 ``id`` 的条目本来就不进 dream，这里也不
    计。**它只服务「算两两」的调用方**（候选提示、冲突现算、渲染侧对侧扫描）；
    裁决 GC **不调它**——GC 必须看全量 entries，否则「这一轮没扫到」会被误读成
    「永久失效」。
    """
    buckets: dict[str, list[dict[str, Any]]] = {layer: [] for layer in LAYERS}
    for entry in entries:
        entry_id = str(entry.get("id", "") or "").strip()
        if not entry_id:
            continue
        buckets[layer_of(entry)].append(entry)
    scanned_ids: set[str] = set()
    coverage: dict[str, tuple[int, int]] = {}
    limit = max(1, int(per_layer))
    for layer in LAYERS:
        items = buckets[layer]
        ordered = sorted(
            items,
            key=lambda entry: (-_last_activity(entry), str(entry.get("id", ""))),
        )
        chosen = ordered[:limit]
        coverage[layer] = (len(chosen), len(items))
        scanned_ids.update(str(entry.get("id", "")) for entry in chosen)
    return frozenset(scanned_ids), ScanCoverage(per_layer=coverage)


def detect_conflicts(
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> ConflictScan:
    """范围内两两现算疑似冲突，返回 ``ConflictScan``（列表 + 覆盖 + 快照指纹）。

    「范围」= ``scan_scope()`` 的扫描上限（每层 50 条），不是「只算注入的那几条」，
    也不是「永远算全库」：超限库本轮不参与两两的部分必须被上报（审计
    ``over_cap`` + UI 文案），不许把它当成「没有冲突」。
    输出按 ``conflict_key`` 升序（确定性：同库两次跑结果一致）。
    """
    moment = _now(now)
    dismissed_keys = frozenset(dismissed or ())
    scanned_ids, coverage = scan_scope(entries)
    buckets: dict[str, list[dict[str, Any]]] = {layer: [] for layer in LAYERS}
    for entry in entries:
        entry_id = str(entry.get("id", "") or "")
        if entry_id and entry_id in scanned_ids:
            buckets[layer_of(entry)].append(entry)
    pairs: list[ConflictPair] = []
    for layer in LAYERS:
        bucket = buckets[layer]
        for index, left in enumerate(bucket):
            for right in bucket[index + 1:]:
                if not _conflict_candidate(left, right):
                    continue
                key = conflict_key(left, right)
                if key in dismissed_keys:
                    continue
                reason = _conflict_signal(left, right)
                if reason is None:
                    continue
                if not should_show_conflict(
                        left, right, now=moment, dismissed=dismissed_keys):
                    continue
                pairs.append(ConflictPair(
                    key=key,
                    a=str(left.get("id", "")),
                    b=str(right.get("id", "")),
                    reason=reason,
                    score=keyword_jaccard(_keyword_set(left), _keyword_set(right)),
                ))
    pairs.sort(key=lambda pair: pair.key)
    return ConflictScan(
        pairs=tuple(pairs),
        coverage=coverage,
        snapshot_digest=entries_digest(entries),
    )


def _conflict_candidate(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """便宜的判定在前（长度比 → 关键词是否相交），贵的（jaccard/信号）放后面。"""
    if length_ratio(left, right) < LEN_RATIO_MIN:
        return False
    left_keywords, right_keywords = _keyword_set(left), _keyword_set(right)
    if not left_keywords or not right_keywords or not (left_keywords & right_keywords):
        return False
    return True


def conflict_ids(
    selected: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> frozenset[str]:
    """渲染用：被注入的这几条里，有哪些属于一条现存、未裁决的冲突对。

    逐条 ``selected × 扫描范围内的 entries``（**不是** ``selected × selected``）：
    对侧不需要被注入。``selected`` 先截到前 ``INJECT_HINT_SELECTED_MAX`` 条
    （按传入顺序 = 注入顺序）——这是显式的显示上限，第 31 条之后即使被注入也
    不带提示。命中即把 a.id 与 b.id 都放进集合（多放一个没被注入的 id 无副作用）。
    """
    moment = _now(now)
    dismissed_keys = frozenset(dismissed or ())
    scanned_ids, _coverage = scan_scope(entries)
    others = [
        entry for entry in entries
        if str(entry.get("id", "") or "") in scanned_ids
        and not is_archived(entry, moment)
    ]
    result: set[str] = set()
    for entry in list(selected)[:INJECT_HINT_SELECTED_MAX]:
        entry_id = str(entry.get("id", "") or "")
        if not entry_id or is_archived(entry, moment):
            continue
        for other in others:
            other_id = str(other.get("id", "") or "")
            if other_id == entry_id or layer_of(other) != layer_of(entry):
                continue
            if should_show_conflict(
                    entry, other, now=moment, dismissed=dismissed_keys):
                result.add(entry_id)
                result.add(other_id)
    return frozenset(result)


def _corpus_stats(entries: list[dict[str, Any]]) -> tuple[dict[str, float], float]:
    """一次遍历算 idf 与 avgdl（BM25 长度归一的分母基准）。

    ``idf`` 用全库未归档条目统计（v2b G 口径）；``avgdl`` 是同一批条目的
    关键词个数均值。空语料返回 avgdl=1.0，避免除零。
    """
    total = max(1, len(entries))
    document_frequency: dict[str, int] = {}
    total_length = 0
    for entry in entries:
        keywords = _entry_keywords(entry)
        total_length += len(keywords)
        for keyword in set(keywords):
            document_frequency[keyword] = document_frequency.get(keyword, 0) + 1
    idf = {
        keyword: math.log(1.0 + (total - frequency + 0.5) / (frequency + 0.5))
        for keyword, frequency in document_frequency.items()
    }
    avgdl = total_length / total if total_length > 0 else 1.0
    return idf, max(avgdl, 1e-9)


def score_entry(
    entry: dict[str, Any],
    query_keywords: set[str],
    idf: dict[str, float],
    now: datetime | None = None,
    *,
    avgdl: float | None = None,
    conflict: bool = False,
) -> float:
    """单条打分：BM25 长度归一的命中 idf 和 × ``entry_weight``；无命中 = 0。

    门槛①：命中词必须至少有一个长度 ≥2（v2c M4：单字符/全库常见词不足以
    支撑一次注入）。绝对 idf 门槛已删除（v2f N2：它随 df/N 漂移，会让共享
    主题词的整组记忆检索不到）；相对门槛由 ``recall`` 用本轮最高分统一应用。
    ``avgdl`` 缺省按本条自身长度兜底，生产路径（``rank_entries`` / ``recall``）
    会传入全库均值。

    W1 起权重是**一个**乘数（``entry_weight`` 里已经含 recency 与来源权威），
    旧版 ``decay × importance`` 的两连乘必须一起消失——否则衰减会被算两遍。
    ``conflict=True`` 表示本条是未决冲突的落败方（由 :func:`conflict_penalties`
    判定后由调用方传入）。
    """
    keywords = _entry_keywords(entry)
    if not keywords or not query_keywords:
        return 0.0
    matched = [keyword for keyword in keywords if keyword in query_keywords]
    if not matched:
        return 0.0
    # 门槛①：至少一个长度 ≥2 的命中词（排除「第 4 点」命中裸 4）。
    if not any(len(keyword) >= 2 for keyword in matched):
        return 0.0
    intersection = sum(idf.get(keyword, 0.0) for keyword in matched)
    # score ≤ 0（无 idf 权重或衰减下溢）永不返回正分，调用方据此排除注入。
    if intersection <= 0.0:
        return 0.0
    corpus_avgdl = avgdl if avgdl is not None and avgdl > 0 else float(len(keywords))
    denominator = 1.0 + BM25_K1 * (
        1.0 - BM25_B + BM25_B * len(keywords) / corpus_avgdl)
    bm25 = intersection * (BM25_K1 + 1.0) / denominator
    weight, _factors = entry_weight(entry, now, conflict=bool(conflict))
    return bm25 * weight


def rank_entries(
    entries: list[dict[str, Any]],
    query: str,
    *,
    now: datetime | None = None,
    idf: dict[str, float] | None = None,
    avgdl: float | None = None,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[float, dict[str, Any]]]:
    """按命中分降序返回 ``(score, entry)``；user 层、归档 topic、冷档不参与。

    ``idf`` / ``avgdl`` 由调用方传入时按它打分（recall 用全部未归档条目统计，
    避免候选集大小改变让排序反转）；不传则沿用旧口径按候选集现算。

    W1/W2：未决冲突的落败方是 **cold——不注入**（不只是降权）。``dismissed``
    必须由调用方把同一份“都留着”裁决传进来，否则已裁决的冲突仍会被误判冷
    （Astra P1）。``conflict_penalties`` 每层只扫 ``PAIRWISE_SCAN_PER_LAYER`` 条。
    """
    moment = _now(now)
    query_keywords = set(extract_keywords(query, limit=_QUERY_KEYWORD_LIMIT))
    if not query_keywords:
        return []
    penalized = conflict_penalties(
        entries, now=moment, dismissed=dismissed,
        layers=("fact", "lesson", "topic"))
    candidates = [
        entry for entry in entries
        if layer_of(entry) != "user"
        and not is_archived(entry, moment)
        and str(entry.get("id", "") or "") not in penalized
    ]
    if idf is not None and avgdl is not None:
        weights, corpus_avgdl = idf, avgdl
    else:
        weights, corpus_avgdl = _corpus_stats(candidates)
        if idf is not None:
            weights = idf
    scored = []
    for entry in candidates:
        score = score_entry(
            entry, query_keywords, weights, moment, avgdl=corpus_avgdl,
            conflict=str(entry.get("id", "")) in penalized)
        if score > 0:
            scored.append((score, entry))
    scored.sort(
        key=lambda item: (
            -item[0],
            -_entry_time(item[1], "updated_at", "created_at"),
            str(item[1].get("id", "")),
        )
    )
    return scored


# ---------------------------------------------------------------- 诚实门（v2d B1）
#: 诚实门的观测计数器（进程内，带锁）。**只记数与原因，不记查询、不记记忆正文**：
#: 隐私边界与凭据闸同口径；重启归零，没有旁路文件。
_GATE_REASONS = ("ok", "low_coverage", "low_margin", "no_candidate")
_GATE_LOCK = threading.Lock()
_GATE_STATS: dict[str, int] = {
    "turns": 0,
    "would_inject": 0,
    "would_silence": 0,
    **{reason: 0 for reason in _GATE_REASONS},
}


@dataclass(frozen=True)
class GateVerdict:
    """诚实门对**本轮命中**的裁决。

    ``inject=False`` 的意思是"这次命中不可信，如果真按门走就不该注入"。
    v2d 只观测：``recall`` 照旧注入，裁决只进计数器（``gate_observation()``）。
    """

    inject: bool
    reason: str
    coverage: float
    margin: float

    def to_dict(self) -> dict[str, Any]:
        """JSON 友好形态（``margin`` 无第二名时是 inf → None）。"""
        return {
            "inject": bool(self.inject),
            "reason": self.reason,
            "coverage": round(float(self.coverage), 4),
            "margin": round(float(self.margin), 4) if math.isfinite(self.margin) else None,
        }


def _matched_weight(
    entry: dict[str, Any],
    query_keywords: set[str],
    idf: dict[str, float],
) -> float:
    """本条命中项在本轮查询侧的 idf 权重和（与 ``score_entry`` 的 intersection 同源）。"""
    return sum(
        idf.get(keyword, 0.0)
        for keyword in _entry_keywords(entry)
        if keyword in query_keywords
    )


def honest_gate(
    ranked: list[tuple[float, dict[str, Any]]],
    query_keywords: set[str],
    idf: dict[str, float],
    *,
    coverage_min: float = GATE_COVERAGE_MIN,
    margin_min: float = GATE_MARGIN_MIN,
) -> GateVerdict:
    """纯函数：本轮命中该不该被信任（``ranked`` 是 ``rank_entries`` 的输出）。

    coverage = 第一名的命中权重 / 查询侧可达权重（只算库里真有的词，所以一个
    全库都有的常见词不会压低覆盖率，也不会有"零权重"导致的假低于阈值）；
    margin = 第一名 / 第二名（只有一个候选时视为无穷大，即不做"扎堆"判据）。

    ``ranked`` 为空 → ``reason="no_candidate"``（没有命中，不是门挡的）。
    """
    if not ranked:
        return GateVerdict(False, "no_candidate", 0.0, 0.0)
    total = sum(idf.get(keyword, 0.0) for keyword in query_keywords)
    best_score, best_entry = ranked[0]
    coverage = (_matched_weight(best_entry, query_keywords, idf) / total) if total > 0 else 0.0
    second_score = ranked[1][0] if len(ranked) > 1 else 0.0
    margin = (best_score / second_score) if second_score > 0 else math.inf
    if coverage < coverage_min:
        return GateVerdict(False, "low_coverage", coverage, margin)
    if margin < margin_min:
        return GateVerdict(False, "low_margin", coverage, margin)
    return GateVerdict(True, "ok", coverage, margin)


def _observe_gate(verdict: GateVerdict) -> None:
    """影子记账：只累加计数（shadow 观测，不改变本轮注入结果）。"""
    with _GATE_LOCK:
        _GATE_STATS["turns"] += 1
        _GATE_STATS["would_inject" if verdict.inject else "would_silence"] += 1
        if verdict.reason in _GATE_STATS:
            _GATE_STATS[verdict.reason] += 1


def gate_observation() -> dict[str, int]:
    """当前进程的诚实门观测快照（含 ``turns`` 与各 reason 计数）。"""
    with _GATE_LOCK:
        return dict(_GATE_STATS)


def reset_gate_observation() -> None:
    """清空观测计数（测试/长跑前用；真实调用方不需要）。"""
    with _GATE_LOCK:
        _GATE_STATS.update({"turns": 0, "would_inject": 0, "would_silence": 0})
        for reason in _GATE_REASONS:
            _GATE_STATS[reason] = 0


# ---------------------------------------------------------------- 动作红线（v2c）
#: 红线所在的层：只有 ``lesson`` 进红线网关（fact/topic/user 各有自己的注入路径）。
LESSON_LAYER = "lesson"


def lesson_candidates(
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    manual_only: bool = False,
) -> list[dict[str, Any]]:
    """可作为红线的候选：``lesson`` 层、未归档、正文非空；``manual_only`` 只要手钉。"""
    moment = _now(now)
    result: list[dict[str, Any]] = []
    for entry in entries:
        if layer_of(entry) != LESSON_LAYER:
            continue
        if is_archived(entry, moment):
            continue
        if not str(entry.get("text", "")).strip():
            continue
        if manual_only and str(entry.get("source", "")).strip().lower() != "manual":
            continue
        result.append(entry)
    return result


def lesson_hits(
    entries: list[dict[str, Any]],
    query: str,
    *,
    now: datetime | None = None,
    top_k: int = ACTION_LESSON_TOP_K,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> tuple[dict[str, Any], ...]:
    """按查询命中 lesson（动作类工具的「这条教训管不管这次操作」判据）。

    与 ``recall`` **共用同一个打分引擎与门槛**（BM25 长度归一 × 艾宾浩斯衰减 ×
    importance，相对门槛 ``RELATIVE_MIN_RATIO``），只是候选集限定为 lesson 层：
    - ``idf`` / ``avgdl`` 按**全部未归档条目**统计，与 ``recall`` 同一口径，
      免得「库里多几条无关记忆」就改变红线的相对稀有度；
    - 不做已见去重：红线是每次动手前都要看到的约束，不适用「说过了就别再说」；
    - **不排除静态手册**：手钉的 lesson 在 planner system 里常驻，命中时再贴一次
      到动作旁边是有意的（位置近 + 不依赖 planner 提示词这条路走没走）；
    - 归档（含用户已裁决）的 lesson 不参与——它的语义是「这条已经处理完了」。
    """
    if not str(query or "").strip():
        return ()
    moment = _now(now)
    candidates = lesson_candidates(entries, now=moment)
    if not candidates:
        return ()
    query_keywords = set(extract_keywords(query, limit=_QUERY_KEYWORD_LIMIT))
    if not query_keywords:
        return ()
    idf, avgdl = _corpus_stats(
        [entry for entry in entries if not is_archived(entry, moment)])
    penalized = conflict_penalties(
        entries, now=moment, dismissed=dismissed, layers=("lesson",))
    # W2/Astra P1：冷档不参与任何注入，红线命中同样过滤落败方。
    candidates = [
        entry for entry in candidates
        if str(entry.get("id", "") or "") not in penalized
    ]
    scored = [
        (score_entry(entry, query_keywords, idf, moment, avgdl=avgdl), entry)
        for entry in candidates
    ]
    ranked = sorted(
        ((score, entry) for score, entry in scored if score > 0),
        key=lambda item: (
            -item[0],
            -_entry_time(item[1], "updated_at", "created_at"),
            str(item[1].get("id", "")),
        ),
    )
    if not ranked:
        return ()
    cutoff = ranked[0][0] * RELATIVE_MIN_RATIO
    limit = max(1, int(top_k))
    return tuple(
        entry for score, entry in ranked if score >= cutoff
    )[:limit]


def static_lessons(
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], ...]:
    """静态手册：``source=="manual"`` 的 lesson，按 ``entry_weight`` 取前 N 条。

    用户手钉的教训是**显式指令**，不该靠一次 BM25 命中与否决定它出不出现，所以
    它进 planner system（动作前必然可见）；自动提炼的 lesson 走按需命中
    （:func:`lesson_hits`），两者不重叠。

    W1：排序改用与注入/淘汰同一个 ``entry_weight``（手钉内容在冲突中永远不是
    落败方，所以这里不需要冲突因子）。
    """
    moment = _now(now)
    planned = lesson_candidates(entries, now=moment, manual_only=True)
    planned.sort(
        key=lambda entry: (
            -entry_weight(entry, moment)[0],
            -_entry_time(entry, "updated_at", "created_at"),
            str(entry.get("id", "")),
        )
    )
    return tuple(planned[:max(1, int(STATIC_LESSON_MAX))])


def render_lesson_block(
    lessons: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    char_limit: int = ACTION_LESSON_CHAR_LIMIT,
    header: str = LESSON_CONSTRAINT_HEAD,
    footer: str = LESSON_CONSTRAINT_END,
    note: str = LESSON_CONSTRAINT_NOTE,
) -> str:
    """把红线渲染成约束块；空列表 → 空串（不注入占位）。

    超预算的**整条丢弃**（不截断正文）：半条红线会被读成另一条规矩。
    ``char_limit`` 只管条目正文，抬头/说明/结尾是固定的一行各自不计入。
    """
    limit = max(0, int(char_limit))
    lines: list[str] = []
    used = 0
    for entry in lessons or ():
        text = str(entry.get("text", "")).strip()
        if not text:
            continue
        if used + len(text) > limit:
            break
        lines.append(f"- {text}")
        used += len(text)
    if not lines:
        return ""
    parts = [header]
    note_text = str(note or "").strip()
    if note_text:
        parts.append(note_text)
    parts.extend(lines)
    if str(footer or "").strip():
        parts.append(footer)
    return "\n".join(parts)


@dataclass(frozen=True)
class RecallResult:
    """一次检索的结果：注入条目、渲染文本、更新后的已见 id 集合。"""

    entries: tuple[dict[str, Any], ...] = ()
    text: str = ""
    seen: frozenset[str] = field(default_factory=frozenset)


def _fit_entries(
    header: str,
    entries: list[dict[str, Any]],
    limit: int,
    hinted: frozenset[str],
) -> tuple[str, list[dict[str, Any]], int]:
    """把条目按顺序塞进 ``limit``；返回 ``(section, included, overflow)``。

    ``overflow`` 是**因预算没展开**的条目数（空正文条目不算候选，也不计数）。
    """
    section = header
    included: list[dict[str, Any]] = []
    overflow = 0
    for index, entry in enumerate(entries):
        text = str(entry.get("text", "")).strip()
        if not text:
            continue
        suffix = CONFLICT_HINT if str(entry.get("id", "")) in hinted else ""
        candidate = f"{section}\n- {text}{suffix}"
        if len(candidate) > limit:
            overflow = sum(
                1 for rest in entries[index:]
                if str(rest.get("text", "")).strip()
            )
            break
        section = candidate
        included.append(entry)
    return section, included, overflow


def _render_entries(
    header: str,
    entries: list[dict[str, Any]],
    char_limit: int,
    *,
    conflict_ids: frozenset[str] | set[str] = frozenset(),
    note: "Callable[[int, int, str], str] | None" = None,
    reserve: int = 0,
) -> tuple[str, tuple[dict[str, Any], ...]]:
    """user 快照与 recall 命中段共用的渲染入口；返回 ``(text, included)``。

    Q4（SPEC-v2c-dream §7.5.4）：``conflict_ids`` 里的条目在行尾带
    ``CONFLICT_HINT``（≤12 字），**占用既有字符预算**——先拼提示再判上限，超了
    按既有规则断在这里（整条不注入，不截断文本）。返回形态不变。

    v2d B5：塞不下的条目**不再静默消失**。``note(已展开条数, 未展开条数, 段正文)``
    返回的说明追加在段尾，它的长度由 ``reserve`` 先扣出来（``limit - reserve``
    才是条目的预算），所以「段长 ≤ ``char_limit``」仍然成立；段内一条都放不下时
    返回的就是这句说明本身（"地图缺失"的 stub），**绝不返回空串冒充"没有记忆"**
    ——两者的区别是"库里没有"与"我看到的地方不够"。
    """
    limit = max(0, int(char_limit))
    hinted = frozenset(conflict_ids or ())
    note_reserve = max(0, int(reserve)) if note is not None else 0
    section, included, overflow = _fit_entries(
        header, entries, max(0, limit - note_reserve), hinted)
    tail = ""
    if note is not None and (included or overflow):
        tail = str(note(len(included), overflow, section) or "")
    if tail:
        return ((f"{section}\n{tail}" if section else tail), tuple(included))
    if not included:
        return "", ()
    return section, tuple(included)


def render_user_snapshot(
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    char_limit: int = USER_CHAR_LIMIT,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> str:
    """user 层恒定注入段：按 ``entry_weight`` 排序，硬字符上限。

    ``dismissed`` 是「都留着」的裁决集合（P1-a ①：**由 ``memory_payload()``
    读一次再传进来**，本函数自己不读盘）。冲突短提示经 ``conflict_ids()`` 现算。

    v2d B16：段尾带一行**真实水位**（本段已用字符 / 本层上限 / 本层条数），
    模型据此自己收敛写入——上限本身就是提示。水位行占自己的预留
    （``WATERMARK_RESERVE``），段总长仍 ≤ ``char_limit``。
    v2d B5：预算放不下的 user 条目在段尾明写「另有 N 条未展开」，一条都放不下时
    整段退化成水位 stub，不返回空串。本层**没有任何条目**时仍返回空串（与无记忆
    逐字节一致），因为那时"池子有多大"没有任何可写的东西作为参照。
    v2d P2-4：已封存（``is_archived``，含 FORGET 的 ``user_forget`` 与 dream 的
    stale 封存）的 user 条目**不进注入**——软封存如果只写标记而这里照旧渲染，
    "忘掉"就只是换了个字段。条数与水位只数可见条目。

    W1：排序换成 ``entry_weight``（含分层衰减），且未决冲突的落败方降权——用户
    最新明确纠正的那条因此排在被纠正的旧说法前面。**注入成员、条数与字符上限
    一个字都没动**：这里只改顺序，不加条目。
    """
    limit = max(0, int(char_limit))
    moment = _now(now)
    # W2：未决冲突的落败方是冷档——**不注入**（Astra P1）。必须先算冲突，
    # 再过滤 user 条目；只降权会让它仍以 58% 分数进入注入段。
    penalized = conflict_penalties(
        entries, now=moment, dismissed=dismissed, layers=("user",))
    user_entries = [
        entry for entry in entries
        if layer_of(entry) == "user"
        and str(entry.get("text", "")).strip()
        and not is_archived(entry, moment)
        and str(entry.get("id", "") or "") not in penalized
    ]
    if not user_entries:
        return ""
    user_entries.sort(
        key=lambda entry: (
            -entry_weight(entry, moment)[0],
            -_entry_time(entry, "updated_at", "created_at"),
            str(entry.get("id", "")),
        )
    )
    hinted = conflict_ids(user_entries, entries, now=moment, dismissed=dismissed)

    def _watermark(shown: int, overflow: int, section: str) -> str:
        line = (f"（user 层记忆：本段已用 {len(section)}/{limit} 字符，"
                f"本层共 {len(user_entries)} 条")
        if overflow:
            line += f"，另有 {overflow} 条未展开"
        return line + "）"

    text, _included = _render_entries(
        _USER_HEADER, user_entries, limit, conflict_ids=hinted,
        note=_watermark, reserve=WATERMARK_RESERVE)
    return text


def _entry_key(entry: dict[str, Any]) -> str:
    """已见去重键：优先持久化 ``id``；老条目缺 id 时用正文哈希（不落盘）。

    v2f L3：缺 id 的条目若统一返回空串，所有条目共享同一个已见键，第 3 个
    名额从第二轮起永久关闭。这里用正文的 sha1 十六进制保证不同条目键不同；
    该键只在进程内 ``_SEEN`` 使用，不改变磁盘结构。
    """
    entry_id = str(entry.get("id", "") or "").strip()
    if entry_id:
        return entry_id
    text = str(entry.get("text", ""))
    return "text:" + hashlib.sha1(text.encode("utf-8")).hexdigest()


def recall(
    entries: list[dict[str, Any]],
    query: str,
    *,
    seen: frozenset[str] | set[str] | None = None,
    now: datetime | None = None,
    turn_index: int = 2,
    top_k: int = RECALL_TOP_K,
    char_limit: int = RECALL_CHAR_LIMIT,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> RecallResult:
    """按需命中 top-k 并渲染；首轮（``turn_index <= 1``）恒空。

    已见规则：排序后的前 2 条无论是否已见都注入；第 3 条起跳过已见，
    顺延到下一个未见条目（防止「越搜越偏」）。
    v2f N2：相对门槛只在本轮最高分 25% 以上的条目里选（最高分 ≤0 直接不注入），
    绝不让 score ≤ 0 的条目进入注入段。

    v2d B1：命中之后额外算一次诚实门裁决（``honest_gate``）并**只做影子记账**
    （``gate_observation``）——本轮的 ``entries`` / ``text`` / 已见集合一个字都不变，
    所以行为与 v2c 逐字节一致，先把"门会挡掉什么"跑出来再谈启用。
    v2d B5：命中段因字预算截断时，段尾明写「另有 N 条未展开」；一条都放不下时
    ``text`` 是一句"地图缺失"的 stub（``entries`` 为空，不给命中回写记账）。
    """
    seen_ids = frozenset(str(item) for item in (seen or ()))
    if int(turn_index) <= 1:
        return RecallResult(seen=seen_ids)
    moment = _now(now)
    # idf / avgdl 用全部未归档条目统计（含 user 层）：候选集大小/无关条目增减不再
    # 改变既有条目的相对稀有度（v2b 盲审 G：N=3 与 N=42 排序反转）。
    idf, avgdl = _corpus_stats(
        [entry for entry in entries if not is_archived(entry, moment)])
    ranked = rank_entries(
        entries, query, now=moment, idf=idf, avgdl=avgdl, dismissed=dismissed)
    # 影子观测：与上面的排序/门槛共用同一份 idf，但**不影响**任何返回值。
    _observe_gate(honest_gate(
        ranked,
        set(extract_keywords(str(query or ""), limit=_QUERY_KEYWORD_LIMIT)),
        idf,
    ))
    if not ranked:
        return RecallResult(seen=seen_ids)
    best_score = ranked[0][0]
    if best_score <= 0:
        return RecallResult(seen=seen_ids)
    cutoff = best_score * RELATIVE_MIN_RATIO
    # 先按门槛筛出候选，再做已见去重：这里的 index 就是"排序后的前 2 条"。
    candidates = [
        (score, entry) for score, entry in ranked
        if score > 0 and score >= cutoff
    ]
    selected: list[dict[str, Any]] = []
    for index, (_score, entry) in enumerate(candidates):
        if len(selected) >= max(1, int(top_k)):
            break
        entry_id = _entry_key(entry)
        if index < 2 or entry_id not in seen_ids:
            selected.append(entry)
    if not selected:
        return RecallResult(seen=seen_ids)
    hinted = conflict_ids(selected, entries, now=moment, dismissed=dismissed)
    limit = max(0, int(char_limit))

    def _note(shown: int, overflow: int, _section: str) -> str:
        if not overflow:
            return ""
        if not shown:
            return f"（本段 {limit} 字符预算内一条都没放下，另有 {overflow} 条相关记忆未展开）"
        return f"（另有 {overflow} 条相关记忆因本段 {limit} 字符上限未展开）"

    text, included = _render_entries(
        _RECALL_HEADER, selected, limit, conflict_ids=hinted,
        note=_note, reserve=TRUNCATION_NOTE_RESERVE)
    if not included:
        # stub：预算一条都装不下时也不交空串（"没有记忆"与"我看不到"必须能区分），
        # 但不给已见集合/命中回写记账——没有任何条目真的进过窗口。
        return RecallResult(text=text, seen=seen_ids)
    updated = seen_ids | {_entry_key(entry) for entry in included}
    return RecallResult(entries=included, text=text, seen=frozenset(updated))


# ---------------------------------------------------------------- 已见去重
_SEEN_LOCK = threading.Lock()
_SEEN: OrderedDict[tuple[str, str], frozenset[str]] = OrderedDict()
_SEEN_MAX_SESSIONS = 128


def _history_key(history: list[Any] | tuple[Any, ...] | None) -> str:
    if not history:
        return ""
    first = history[0]
    return str(
        getattr(first, "message_id", "")
        or getattr(first, "created_at", "")
        or ""
    )


def augment_for_turn(
    entries: list[dict[str, Any]],
    session_key: str,
    history: list[Any] | tuple[Any, ...] | None,
    user_text: str,
    *,
    now: datetime | None = None,
    note_hits: Callable[[list[str]], Any] | None = None,
    dismissed: frozenset[str] | set[str] = frozenset(),
) -> str:
    """用显式传入的条目返回本轮的 recall 段；首轮/无命中 → 空串。

    ``session_key`` 是 ``_SEEN`` 的命名空间（记忆文件路径），与条目一起由
    ``MemoryPayload`` 显式传给 ``build_messages``——不再有线程暂存，因此同一
    线程上的另一个会话不可能取走别人的记忆。

    ``note_hits`` 每轮都会收到本轮被注入条目的 id（可能为空）：空列表让
    ``note_recalled`` 有机会做一次低频的归档巡检（v2b 盲审 F）。
    """
    query = str(user_text or "").strip()
    if not query:
        return ""
    has_history = bool(history)
    session = (str(session_key or ""), _history_key(history))
    if not has_history:
        # v2f L2：首轮清空必须按 session_key 前缀清掉该会话的**所有**历史桶。
        # 旧代码只 pop (session_key, "")，而正常键是 (session_key, 首条消息 id)，
        # 永远对不上，是死代码。
        prefix = str(session_key or "")
        with _SEEN_LOCK:
            stale_keys = [key for key in _SEEN if key[0] == prefix]
            for key in stale_keys:
                _SEEN.pop(key, None)
        return ""
    with _SEEN_LOCK:
        seen = _SEEN.get(session, frozenset())
    result = recall(entries, query, seen=seen, now=now, turn_index=2, dismissed=dismissed)
    if result.seen:
        with _SEEN_LOCK:
            _SEEN[session] = result.seen
            _SEEN.move_to_end(session)
            while len(_SEEN) > _SEEN_MAX_SESSIONS:
                _SEEN.popitem(last=False)
    if note_hits is not None:
        # 发版交叉审 M1：上报全部被注入条目的 id，不只 topic——fact/lesson 的
        # hits 也要累计（淘汰与注入排序都看 hits）；``last_hit_at`` 的刷新仍
        # 只留给 topic（``_apply_hit_batch`` 内部分层判断）。空列表仍会触发一次
        # 低频归档巡检（v2b 盲审 F）。
        hit_ids = [str(entry.get("id", "")) for entry in result.entries]
        try:
            note_hits(hit_ids)
        except Exception:  # noqa: BLE001 - 命中记录失败绝不打断对话
            pass
    return result.text
