# -*- coding: utf-8 -*-
"""会话全文检索**内核 + 数据层**（D12）：跨历史会话搜「我以前问过什么」。

缺口（`HARNESS-GAP-2026-10-31.md` §P2-6）：助手只能按会话列表翻。用户记得的是一句
话，不是它落在哪一条会话里——今天他只能一条一条点开。

本模块只做内核 + 数据层，**不接界面**（下一批接 UI 要改哪三处，见
`docs/PR-REPORT-SESSION-SEARCH-2026-10-31.md` §五）。零 Qt、零线程、零轮询、零新依赖。

## 一、索引策略：**内存缓存 + 增量**，不落盘、不造第二份会话数据

三个候选，选第三个，理由逐条给：

1. **每次查询线性扫盘**：最省事，但每次都要把全部会话 JSON 反序列化一遍。实测
   （§性能）1000 条消息冷扫 **≈ 19 ms**、4000 条 ≈ 76 ms——一次还可以，但搜索框
   是**逐键触发**的（每敲一个字一次查询），线性扫盘会把它变成线性累积的卡顿。
2. **持久化倒排/词表索引**：冷启动最快，但代价是本模块不该付的：
   - 它必须在磁盘上留一份**会话正文的副本或摘要**。这份副本要跟着
     `SessionStore.save()` 的**异步 writer** 走（写盘在后台线程、`os.replace`
     换文件），于是索引要么读旧档、要么得再补一套"写后失效"协议——那正是
     `session_store` 里已经用 pending 层解决过一次的问题，重做一遍必然漂移；
   - 本批的硬约束是**只读**（用例 `test_search_never_writes_anything_not_even_a_sidecar`
     逐字节钉住）。一个持久化索引天然是一次写。
3. **内存缓存 + 增量（本模块）**：以会话文件的 `(mtime_ns, size, inode)` 签名做键，
   命中就直接用上一次解析出来的索引形态；签名变了才重读重解析。查询之间只多一次
   `scandir`（枚举时 `DirEntry.stat()` 已带 mtime，见 `session_store._mtime_ns` 的
   同一条理由）+ 一次 `stat` 比对。
   - 冷态一次解析 = 与 `SessionStore.list()` 同一份成本；热态**只有正则扫描**；
   - 磁盘上零字节新增（没有 sidecar、没有索引文件），因此**不存在**"索引与正文
     不一致"这一类缺陷；
   - 代价是进程重启后要重新解析一次（实测 1000 条 ≈ 19 ms，一次性）。这个代价
     与本模块要回答的问题（用户临时想起来搜一下）相比可以接受，而"永久陈旧索引"
     或"索引写盘失败"是不可接受的。

索引形态本身就是**有界**的（第一条纪律见下）：只留 `content`（空白折叠 + 脱敏 +
截断到 `INDEX_CHARS_PER_MESSAGE`），不留 `system_prompt` / `reasoning` / `activity`。

## 二、召回模型：CJK bigram + 拉丁词，**不假设空格分词**

查询词由 `pet.chat.memory_recall.extract_keywords` 切——**复用既有那一份**，不新造
第二套分词口径：中文出 bigram（「番茄钟」→ 番茄 / 茄钟），拉丁/数字出整词，点分
版本号整串保留。匹配是**大小写不敏感的子串**（`re.escape` + `IGNORECASE`），因此：

- 中文没有空格也能搜（bigram 是子串）；
- `session` 能命中 `sessions`（不做词边界，召回优先）；
- 代价是 `cat` 也会命中 `concatenate`——这是**有意选择**，由排序的密度与次数两档
  削弱，写成用例（`test_ascii_matching_is_case_insensitive_and_substring`）而不是
  假装不存在；
- 查询切不出词（纯标点、单字符拉丁）时**退化成整句一个字面量**去搜，不报错也不
  拒绝（`test_punctuation_only_query_degrades_to_a_literal_substring`）。

## 三、排序：7 级字典序，每级一条判据，**不用 BM25/idf**

`(整句命中, 覆盖率, 命中次数, 密度, 角色档, 会话更新时刻, 消息时刻)`，末级并列按
`(命名空间, 会话 id, 消息序号)` 升序——全序、可复现（重复查询顺序不变）。

1. **整句命中**：原文包含整条查询（忽略大小写）。用户贴原话时最想要的那条在这里。
2. **覆盖率** = 命中的查询词数 / 查询词总数。它用**查询自身长度**归一，所以长短
   查询可比；这也正是**不用 BM25/idf** 的原因：idf 要统计整库词频（df），而本模块
   的语料是**部分加载的有界缓存**，拿不完整语料的 df 排序会让排名随缓存热度漂移、
   同一份磁盘两次查询给出两种顺序。覆盖率不依赖语料统计。
3. **命中次数**：同一句话里反复提到更相关。
4. **密度** = 次数 / (1 + log2(1 + 正文字数/100))：同样次数，短消息更聚焦。
5. **角色档**（**注入面，缺省关闭**）：同分时用户那一句先出（用户问的是"**我**问过
   什么"）。这一级不写死在核心里——角色字符串的唯一来源是 `pet.assistant.cards`
   （界面模块，会拉 Qt），而本模块必须 import 零 Qt，且助手包里写这个字面量的文件
   是闭集（`tests/test_assistant_guards.py`）。界面接线时传
   `role_priority={ROLE_USER: 3, ROLE_ASSISTANT: 2}` 即生效；不传则所有角色同分，
   顺位交给下一级。**判据少一级，但一条都不是抄的**。
6. **会话更新时刻**、7. **消息时刻**：新的在前。

## 四、有界（全部写死常量 + 实测，见报告 §性能）

结果条数 / 片段长度 / 扫描会话数 / 扫描消息数 / 单会话消息数 / 单条索引字数 /
单文件字节数 / 缓存字符数 / 缓存会话数 / 缓存消息数，各有上限，超限时**报告里
自述**（`truncated_*`）而不是静默截断。缓存超预算只影响成本：淘汰之后下一次查询
重读那一份，**结果一条都不会少**（`test_cache_never_exceeds_its_char_budget`）。

## 五、不阻塞：可取消接口

`search(..., cancel=event)`——`cancel` 只要求有 `is_set()`（`threading.Event` 的形状，
不绑 Qt）。取消**不发布部分结果**：要么拿到完整 `SearchReport`，要么抛
`SearchCancelled`（半张结果表比没有结果更容易误导人）。调用方把它放进 worker
线程即可；本模块自己不建线程、不起定时器、不做轮询。

## 六、只读与凭据

- 只读：本模块不 `open(..., "w")`、不 `unlink`、不 `rename`。**坏会话文件也不改名
  隔离**——那是 `SessionStore.load()` 的职责，检索不该替它做一次写。
- 凭据：索引形态在入缓存**之前**过一遍 `pet.chat.credential_shapes.CREDENTIAL_PATTERNS`
  （唯一那张高置信形态表），命中即替换成 `MASK`。因此密钥既不进索引、也不进片段，
  而且**搜它本身也搜不到**（原文已经不在索引里）。
"""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from ..chat.credential_shapes import CREDENTIAL_PATTERNS
from ..chat.memory_recall import extract_keywords
from ..chat.models import ChatSession
from . import session_branches as branch_mod
from .namespace import ASSISTANT_NAMESPACE

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 上限（全部写死）
#: 查询字符上限：超出的部分截掉，报告里 `truncated_query=True` 自述（不静默）。
MAX_QUERY_CHARS = 200
#: 一次查询最多切几个词（`extract_keywords` 的 limit）：查询越长越像在贴一段话，
#: 12 个词已经够表达意图，再多只会让覆盖率被长尾稀释。
MAX_TERMS = 12
#: 返回条数上限。
MAX_RESULTS = 50
#: 单条片段字符上限（省略号也算在里面：片段长度恒 ≤ 这个数）。
MAX_SNIPPET_CHARS = 160
#: 片段里命中点之前保留的上下文字符数。
SNIPPET_LEAD_CHARS = 24
#: 一次查询最多解析几个会话文件。
MAX_SCAN_SESSIONS = 300
#: 一次查询最多看几条消息。
MAX_SCAN_MESSAGES = 20_000
#: 单个会话文件字节上限（超过就不读：一份 4 MB 的会话 JSON 不是检索对象）。
MAX_FILE_BYTES = 4 * 1024 * 1024
#: 单个会话最多索引几条消息。
MAX_MESSAGES_PER_SESSION = 2_000
#: 单条消息最多索引多少正文（超出的部分不建索引）。
INDEX_CHARS_PER_MESSAGE = 4_000
#: `session_preview`（会话标题原料）最多带多少字符：命中项是有界载荷。
PREVIEW_MAX_CHARS = 200
#: 缓存正文总字符预算。
CACHE_MAX_CHARS = 2_000_000
#: 缓存会话条数上限。
CACHE_MAX_SESSIONS = 300
#: 缓存消息条数上限。
CACHE_MAX_MESSAGES = 20_000
#: 每看这么多条消息查一次取消标记（`threading.Event.is_set()` 不免费）。
CANCEL_CHECK_EVERY = 64
#: 凭据命中后的替换串（定长，不含原值任何片段）。
MASK = "••••"

#: 会话文件被 `SessionStore` 隔离后的名字片段（`<id>.corrupt-<ts>.json`）：
#: 那不是会话，是坏文件的墓碑，不参与检索。
_CORRUPT_MARK = ".corrupt-"
#: 分支记录的后缀（`session_branches.SIDECAR_SUFFIX`）：签名要把它一起看，因为它才是
#: "这条会话的可见历史变了"的凭据（撤回不动会话文件）。
_BRANCH_SUFFIX = branch_mod.SIDECAR_SUFFIX
#: ASCII 词字符集（片段回退到词首用；CJK 没有词边界，不需要）。
_WORD_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
#: 片段回退最多再往左多吃几个字符（避免为凑词首把上下文吃光）。
_WORD_LOOKBACK = 16
#: 角色档（排序第 5 级）的缺省值：**默认所有角色同分**。
#:
#: 为什么不在这里写死 user/assistant 的档位：那两个字符串的唯一来源是
#: `pet.assistant.cards`（`ROLE_USER` / `ROLE_ASSISTANT`），而 `cards.py` 是界面模块
#: （import PySide6），把它拖进来会破坏本模块"import 零 Qt"的承诺；同时
#: `tests/test_assistant_guards.py::test_only_the_three_assistant_sources_carry_the_literal`
#: 规定助手包里写这个字面量的文件是**闭集**（namespace / cards / entry / panel），
#: 不许再有第五个。
#:
#: 所以角色档做成**注入面**：界面接线时传
#: ``SessionSearcher(dirs, role_priority={ROLE_USER: 3, ROLE_ASSISTANT: 2})``
#: （直接复用 `cards.py` 已有的两个常量），那一级判据立刻生效；不传时退化成
#: "所有角色同分"，此时顺序由前四级与后两级决定——**判据少一级，但没有一条是抄的**。
DEFAULT_ROLE_PRIORITY = 0


class SearchCancelled(RuntimeError):
    """查询被取消：**不发布任何部分结果**（要么完整报告，要么什么都没有）。"""


# ---------------------------------------------------------------- 结果形状
@dataclass(frozen=True)
class SearchHit:
    """一条命中：所属会话 + 该条消息 + 带上下文的片段。

    会话级字段与 `SessionStore.list_meta()` 的 `SessionMeta` **同源同义**
    （`session_title` = 自定义标题原文、`session_preview` = 第一条非空 user 消息），
    因此界面侧可以继续用既有的 `pet.chat.utils._short_title` 出标题——下面四个
    兼容属性就是为它准备的，不新造第二套标题口径。
    """

    session_id: str
    character_id: str
    session_title: str
    session_preview: str
    session_created_at: str
    session_updated_at: str
    session_pinned: bool
    message_id: str
    role: str
    message_at: str
    message_index: int
    snippet: str
    coverage: float
    occurrences: int
    exact_phrase: bool
    clipped: bool
    #: 这一条落在第几轮（1 起；0 = 这份来源没有回合概念——旧引擎会话）。回合定位用它，
    #: 不拿消息序号冒充"第几轮"。
    turn: int = 0

    # -- `_short_title` 兼容面（字段值就是上面那几个，不是第二份数据） --------
    @property
    def custom_title(self) -> str:
        return self.session_title

    @property
    def preview(self) -> str:
        return self.session_preview

    @property
    def created_at(self) -> str:
        return self.session_created_at

    @property
    def messages(self) -> tuple:
        """`_short_title` 的第三条判据要遍历它；命中项**故意**不带消息体。"""
        return ()


@dataclass(frozen=True)
class SearchReport:
    """一次查询的完整结论（含"为什么没有结果"与"哪些上限被撞到了"）。"""

    query: str
    terms: tuple[str, ...]
    hits: tuple[SearchHit, ...]
    scanned_sessions: int
    scanned_messages: int
    skipped_sessions: int
    total_matches: int
    truncated_results: bool
    truncated_scan: bool
    truncated_query: bool
    reason: str
    elapsed_ms: float
    cache_hits: int
    cache_misses: int
    #: 这一页之后还有命中（`cursor` 非空时，"继续"能拿到下一页）。
    has_more: bool = False
    #: 下一页的不透明游标（只对**同一次查询**有效；空 = 没有下一页）。
    cursor: str = ""


# ---------------------------------------------------------------- 索引形态
@dataclass(frozen=True)
class _IndexedMessage:
    """一条消息的索引形态（只有检索需要的东西，正文是**归一化之后**的那份）。"""

    message_id: str
    role: str
    at: str
    index: int
    text: str
    truncated: bool
    #: 1 起的回合序号；0 = 这份来源没有回合概念（旧引擎会话）。
    turn: int = 0


@dataclass(frozen=True)
class _IndexedSession:
    """一个会话的索引形态 + 读它时的文件签名（签名变了就整份重读）。"""

    path: str
    signature: tuple
    session_id: str
    character_id: str
    title: str
    preview: str
    created_at: str
    updated_at: str
    pinned: bool
    messages: tuple
    chars: int
    truncated_messages: int
    truncated_scan: bool = False


@dataclass(frozen=True)
class _Match:
    """一条消息的匹配事实（排序前的中转，不对外）。"""

    distinct: int
    occurrences: int
    coverage: float
    exact_phrase: bool
    position: int


class _Ranked:
    """堆元素：`heapq` 是**小顶堆**，`__lt__` 用自然顺序 ⇒ 堆顶是**最差**的那条。"""

    __slots__ = ("key", "hit")

    def __init__(self, key: tuple, hit: SearchHit) -> None:
        self.key = key
        self.hit = hit

    def __lt__(self, other: "_Ranked") -> bool:
        return self.key < other.key


# ---------------------------------------------------------------- 文本处理
def _scrub(text: str) -> tuple[str, int]:
    """凭据打码：复用 `credential_shapes` 的唯一那张形态表，返回 `(文本, 命中数)`。"""
    hits = 0
    body = text
    for _name, pattern in CREDENTIAL_PATTERNS:
        body, replacements = pattern.subn(MASK, body)
        hits += replacements
    return body, hits


def _index_text(raw: Any) -> tuple[str, bool]:
    """正文 → 索引形态：**折叠空白 → 凭据打码 → 截断**，返回 `(文本, 是否被截断)`。

    顺序不能换：先折叠再打码，避免换行把 `password = …` 这类形态切成两半；打码在
    截断之前，避免密钥正好跨在截断点上留下半个。
    """
    text = " ".join(str(raw or "").split())
    text, _hits = _scrub(text)
    truncated = len(text) > INDEX_CHARS_PER_MESSAGE
    if truncated:
        text = text[:INDEX_CHARS_PER_MESSAGE]
    return text, truncated


def _prepare_query(raw: Any) -> tuple[str, bool]:
    """查询 → 生效形态（截到 `MAX_QUERY_CHARS` + 折叠空白），返回 `(查询, 是否被截断)`。"""
    text = "" if raw is None else str(raw)
    truncated = len(text) > MAX_QUERY_CHARS
    if truncated:
        text = text[:MAX_QUERY_CHARS]
    return " ".join(text.split()), truncated


def _query_terms(query: str) -> tuple[str, ...]:
    """查询 → 检索词。切不出词时**退化成整句一个字面量**（纯标点也要能搜）。"""
    terms = [str(term) for term in extract_keywords(query, MAX_TERMS) if str(term).strip()]
    if terms:
        return tuple(dict.fromkeys(terms))
    return (query,) if query else ()


def _caseless(text: str) -> bool:
    """这段文本是不是**没有大小写之分**（纯 CJK / 数字 / 标点）。

    有这个判定才有下面的快路径：没有大小写的词，`str.find` / `str.count`（C 层、不
    造 match 对象）与 `re.IGNORECASE` 的子串搜索**结果完全一样**，但快一个数量级。
    判定是"小写形态与小写形态相等"——西里尔/希腊/带重音的拉丁都有大小写，因此
    它们自动走正则那条路，不会因为优化而丢召回。
    """
    return text.lower() == text.upper()


def _count_and_first(text: str, term: str, caseless: bool, pattern: Any) -> tuple[int, int]:
    """`term` 在 `text` 里出现几次、第一次出现在哪（`-1` = 没出现）。

    `caseless` 由调用方**每个词算一次**（不是每条消息算一次：那是 6 倍的
    `lower()`/`upper()`，实测占掉一次查询近一半的时间）。无大小写的词走
    `str.find` + `str.count`；有大小写的走预编译 `re.IGNORECASE` 正则（偏移量仍在
    **原文**上，所以片段不会因为大小写折叠而错位）。
    """
    if caseless:
        first = text.find(term)
        if first < 0:
            return 0, -1
        return text.count(term), first
    count = 0
    first = -1
    for found in pattern.finditer(text):
        if count == 0:
            first = found.start()
        count += 1
    return count, first


def _first_position(text: str, phrase: str, caseless: bool, pattern: Any) -> int:
    """整条查询第一次出现在哪（`-1` = 没有）；快路径同上。"""
    if caseless:
        return text.find(phrase)
    found = pattern.search(text)
    return -1 if found is None else found.start()


def _is_word_char(char: str) -> bool:
    return char in _WORD_CHARS


def _role_priority(role: str, table: dict) -> int:
    """角色档（排序第 5 级）：查调用方注入的表，查不到用 `DEFAULT_ROLE_PRIORITY`。"""
    return int(table.get(str(role or ""), DEFAULT_ROLE_PRIORITY))


def _snippet(text: str, position: int) -> tuple[str, bool]:
    """命中点附近的片段 + 是否被裁。省略号从**预算里**扣，长度恒 ≤ `MAX_SNIPPET_CHARS`。"""
    cap = max(4, int(MAX_SNIPPET_CHARS))
    lead = max(0, int(SNIPPET_LEAD_CHARS))
    total = len(text)
    if total <= cap:
        return text, False
    position = max(0, min(int(position), total - 1))
    start = max(0, position - lead)
    # 不从 ASCII 单词中间切（CJK 没有词边界，这个回退只对拉丁/数字生效，且有界）
    while (start > 0 and _is_word_char(text[start - 1]) and _is_word_char(text[start])
           and position - start <= lead + _WORD_LOOKBACK):
        start -= 1
    prefix = start > 0
    budget = cap - (1 if prefix else 0)
    end = min(total, start + budget)
    suffix = end < total
    if suffix:
        budget -= 1
        end = min(total, start + budget)
        suffix = end < total
    body = text[start:end]
    snippet = ("…" if prefix else "") + body + ("…" if suffix else "")
    return snippet, bool(prefix or suffix)


def _signature(path: str) -> tuple | None:
    """会话文件的 `(mtime_ns, size, inode)`；读不到 → `None`。

    判据是**概率性**的（与 `session_store._file_signature` 同一层次）：同一时钟刻度
    内、大小恰好相同、inode 又被复用的两次替换会在签名上撞车。正常保存走
    `os.replace`（三个值一起变），这条路走不到；撞车时最坏结果是这一次查询用上
    上一版内容，下一次保存即自愈。
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, getattr(stat, "st_ino", 0))


def _visible_messages(path: str, session) -> list:
    """这条会话**活动分支**上的消息（唯一读取器，见 `session_branches`）。

    读不通就是**原样全部**（旧行为）：索引是旁路，不许因为一条坏记录把整条会话吞掉。
    """
    messages = list(getattr(session, "messages", ()) or ())
    try:
        return list(branch_mod.visible_messages(path, messages))
    except Exception:  # noqa: BLE001 - 坏了就按旧行为（看得到全部）
        return messages


# ---------------------------------------------------------------- 检索器
class SessionSearcher:
    """一批**会话目录**上的全文检索器（目录由调用方点名，绝不枚举 sessions 根）。

    `directories` 是"要搜哪些命名空间目录"（`<sessions[-<inst>]>/<命名空间>/`）。
    点名而不是枚举，是 `tests/test_assistant_guards.py::test_sessions_root_is_not_enumerated_globally
    enumerated_globally` 那条机器守卫的要求（把每个子目录都当角色会把保留命名空间
    当成角色），也是本模块**不碰**与检索无关目录的保证。

    一个实例 = 一份内存缓存。缓存只读磁盘、只读签名，**不写任何东西**；线程内可
    直接复用（`search()` 的锁从不覆盖读文件与解析）。跨线程共享也安全，但查询本身
    建议放 worker 线程——本模块不做这件事。
    """

    def __init__(
        self,
        directories: Iterable[Any] | Any,
        *,
        role_priority: dict | None = None,
        extra_provider=None,
    ) -> None:
        self.directories = _normalize_directories(directories)
        self.extra_provider = extra_provider
        #: 角色档表（排序第 5 级）：缺省空表 = 所有角色同分，见 `DEFAULT_ROLE_PRIORITY`。
        self.role_priority = dict(role_priority or {})
        self._lock = threading.RLock()
        self._cache: "OrderedDict[str, _IndexedSession]" = OrderedDict()
        self._chars = 0
        self._messages = 0
        self._hits = 0
        self._misses = 0
        self._messages_truncated = 0
        self._files_skipped = 0

    # ------------------------------------------------------------ 构造
    @classmethod
    def for_config(
        cls, config, *, namespaces: Iterable[str] | None = None,
        role_priority: dict | None = None,
        extra_provider=None,
    ) -> "SessionSearcher":
        """从 `Config` 派生搜索域：走 `pet.assistant.session.store()` 的**同一份根公式**。

        默认只搜助手自己的命名空间。要加别的命名空间就在 `namespaces` 里点名——
        这里没有"全部角色"这个选项，理由与类文档同一句。

        `role_priority` 原样透传给构造器（界面侧传 `cards.py` 那两个角色常量即可）。

        `session` 是唯一知道"助手 = 哪个 character_id"的模块，这里**晚导入**它：
        它连带 `pet.chat.memory`（会拉 Qt 与配置层），而本模块的 import 必须零 Qt
        （`test_the_kernel_imports_without_qt` 用新解释器钉住）。
        """
        from . import session as session_mod

        base = session_mod.store(config).root
        names = (ASSISTANT_NAMESPACE,) if namespaces is None else tuple(namespaces)
        return cls(
            (base / str(name) for name in names), role_priority=role_priority,
            extra_provider=extra_provider)

    # ------------------------------------------------------------ 诊断
    def stats(self) -> dict:
        """当前缓存占用与命中情况（**不含任何正文**，可以安全地进日志）。"""
        with self._lock:
            return {
                "sessions": len(self._cache),
                "messages": self._messages,
                "chars": self._chars,
                "limit_chars": CACHE_MAX_CHARS,
                "limit_sessions": CACHE_MAX_SESSIONS,
                "limit_messages": CACHE_MAX_MESSAGES,
                "messages_truncated": self._messages_truncated,
                "files_skipped": self._files_skipped,
                "hits": self._hits,
                "misses": self._misses,
            }

    def clear_cache(self) -> None:
        """丢掉全部索引（只影响内存；磁盘一个字节都不动）。"""
        with self._lock:
            self._cache.clear()
            self._chars = 0
            self._messages = 0

    def warm(self, *, sessions: int | None = None, cancel: Any = None) -> int:
        """把搜索域**预热**进缓存：只解析、不匹配、不出结果；返回真正进了缓存的会话数。

        为什么要有它：冷态一次查询要付"把会话文件全解析一遍"的钱（实测 1000 条
        **93 ms**，撞 300 会话上限时 **692 ms**）——那笔钱付在用户敲第一个字的那一刻
        就是一次可感知的卡顿。界面侧可以在面板打开后把这个调用丢进 worker 线程，
        之后的每次搜索都只剩热态成本（1000 条 **2.5 ms**）。

        与 `search()` 同一条取消语义、同一条上限（`sessions` 缺省 `MAX_SCAN_SESSIONS`）。
        """
        limit_sessions = MAX_SCAN_SESSIONS if sessions is None else max(0, int(sessions))
        _check_cancel(cancel)
        indexed = 0
        seen = 0
        for path, signature, character_id, name in self._all_candidates(cancel):
            if seen >= limit_sessions:
                break
            _check_cancel(cancel)
            seen += 1
            if self._load(path, signature, character_id, name, cancel) is not None:
                indexed += 1
        return indexed

    # ------------------------------------------------------------ 查询
    def search(
        self,
        query: Any,
        *,
        limit: int | None = None,
        cancel: Any = None,
        on_message: Callable[[int], None] | None = None,
        cursor: str | None = None,
    ) -> SearchReport:
        """在搜索域里找 `query`；返回 :class:`SearchReport`，取消时抛 :class:`SearchCancelled`。

        `limit` 缺省 `MAX_RESULTS`（`None` 而不是默认参数，好让上限可被测试替换）。
        `cancel` 只要求有 `is_set()`；**没有** `is_set()` 一律 `TypeError`（拒绝静默
        不生效的取消）。`on_message` 是扫描进度钩子（每看一条消息调一次，带已看
        条数），供调用方做进度显示或注入取消——它不改变任何结果。

        `cursor` 是上一页报告给的**续读游标**（同一次查询才有意义）：排序是全序且
        可复现的，所以下一页就是"排好序的命中里跳过前 N 条"。拿别的查询的游标来续
        会抛 :class:`ValueError`——宁可让调用方重查，也不把两张表的行拼在一起。
        翻页之间会话文件若被写了，排序会随之移动，页与页之间可能重一条或漏一条：
        这是"不落盘快照"的代价，报告里不假装没有（用户点「继续显示」时才付一次重扫）。
        """
        started = time.perf_counter()
        if cancel is not None and not callable(getattr(cancel, "is_set", None)):
            raise TypeError("cancel 需要有 is_set()（threading.Event 的形状）")
        page = MAX_RESULTS if limit is None else max(0, int(limit))
        prepared, truncated_query = _prepare_query(query)
        if not prepared:
            return _make_report(
                "", (), [], 0, 0, 0, 0, False, False, truncated_query, "empty_query", started,
                cache_hits=0, cache_misses=0)
        skip = _cursor_skip(cursor, prepared)
        # 堆要装下"这一页之前的所有命中"，才能稳定地跳过它们；容量 = skip + page。
        top_n = skip + page
        _check_cancel(cancel)
        terms = _query_terms(prepared)
        # 每个词只算一次 "有没有大小写"：放在消息循环里算就是 6 倍的 lower/upper，
        # 实测占掉一次热态查询近一半的时间（见报告 §性能 的第一版数字）。
        patterns = tuple(
            (term, re.compile(re.escape(term), re.IGNORECASE), _caseless(term))
            for term in terms)
        phrase = re.compile(re.escape(prepared), re.IGNORECASE)
        phrase_caseless = _caseless(prepared)
        cancel_every = max(1, int(CANCEL_CHECK_EVERY))

        hits_before = self._hits
        misses_before = self._misses
        heap: list[_Ranked] = []
        scanned_sessions = 0
        scanned_messages = 0
        skipped = 0
        total = 0
        truncated_scan = False

        for path, signature, character_id, name in self._all_candidates(cancel):
            if scanned_sessions >= MAX_SCAN_SESSIONS:
                truncated_scan = True
                break
            _check_cancel(cancel)
            scanned_sessions += 1
            entry = self._load(path, signature, character_id, name, cancel)
            if entry is None:
                skipped += 1
                continue
            truncated_scan |= entry.truncated_scan
            exhausted = False
            for message in entry.messages:
                if scanned_messages >= MAX_SCAN_MESSAGES:
                    truncated_scan = True
                    exhausted = True
                    break
                scanned_messages += 1
                if on_message is not None:
                    on_message(scanned_messages)
                if scanned_messages % cancel_every == 0:
                    _check_cancel(cancel)
                match = _match_message(
                    message, patterns, prepared, phrase, phrase_caseless)
                if match is None:
                    continue
                total += 1
                if top_n <= 0:
                    continue
                ranked = _Ranked(
                    _rank_key(match, message, entry, self.role_priority),
                    _to_hit(match, message, entry))
                if len(heap) < top_n:
                    heapq.heappush(heap, ranked)
                elif ranked.key > heap[0].key:
                    heapq.heapreplace(heap, ranked)
            if exhausted:
                break

        _check_cancel(cancel)
        survivors = [(item.key, item.hit) for item in heap]
        # 两趟稳定排序：先按 (命名空间, 会话 id, 消息序号) 升序，再按 7 级判据降序。
        # 于是"完全并列"的结局是全序且可复现——重复查询顺序不变。
        survivors.sort(key=lambda pair: (
            pair[1].character_id, pair[1].session_id, pair[1].message_index))
        survivors.sort(key=lambda pair: pair[0], reverse=True)

        shown = survivors[skip: skip + page] if page > 0 else []
        has_more = page > 0 and total > skip + len(shown)
        return _make_report(
            prepared, terms, [hit for _key, hit in shown],
            scanned_sessions, scanned_messages, skipped, total,
            truncated_results=has_more,
            truncated_scan=truncated_scan,
            truncated_query=truncated_query,
            reason="",
            started=started,
            cache_hits=self._hits - hits_before,
            cache_misses=self._misses - misses_before,
            has_more=has_more,
            cursor=_cursor_text(prepared, skip + len(shown)) if has_more else "",
        )

    # ------------------------------------------------------------ 枚举
    def _candidates(self) -> list[tuple[str, tuple, str, str]]:
        """待扫的会话文件：只 scandir 点名的目录，按文件 mtime **降序**（新的先看）。

        返回 `(路径字符串, 签名, 命名空间, 文件名)`。**用 `str` 而不是 `Path`**：这条
        路径每次查询都走一遍，`pathlib` 的哈希/解析实测是热路径上可见的一项开销
        （`Path.__hash__` + `_parse_path` + `name`），而这里只需要一个能 `open` 的
        键和一个能排序的名字。

        `DirEntry.stat()` 用的是目录枚举那一刻拿到的结果（Windows 上直接来自
        FindFirstFile，不再触盘），所以一遍枚举就拿到了排序与签名需要的全部数字。
        排序并列时按 `(命名空间, 文件名)` 升序——扫描顺序因此也是确定的。

        **签名含分支记录**（`<id>.branches` 的 `(mtime_ns, size)`）：撤回只动那条记录、
        不动会话文件，只看会话文件的话缓存会一直给出被撤回的那一版（`fork` 之后搜索结果
        里还挂着撤回的话）。没有记录的会话签名里是 `(0, 0)`，旧会话的缓存判据逐位不变。
        """
        found: list[tuple[str, tuple, str, str]] = []
        for directory in self.directories:
            try:
                with os.scandir(directory) as entries:
                    records: dict[str, tuple] = {}
                    sessions: list[tuple[str, str, os.stat_result]] = []
                    for entry in entries:
                        name = entry.name
                        if name.endswith(_BRANCH_SUFFIX):
                            # 分支记录与会话文件在**同一趟枚举**里拿到（不多一次 stat）
                            try:
                                if not entry.is_file():
                                    continue
                                info = entry.stat()
                            except OSError:
                                continue
                            records[name[: -len(_BRANCH_SUFFIX)]] = (
                                info.st_mtime_ns, info.st_size)
                            continue
                        if not name.endswith(".json") or _CORRUPT_MARK in name:
                            continue
                        if name.startswith("."):
                            continue
                        try:
                            if not entry.is_file():
                                continue
                            stat = entry.stat()
                        except OSError:
                            continue
                        sessions.append((entry.path, name, stat))
                    for path, name, stat in sessions:
                        found.append((
                            path,
                            (stat.st_mtime_ns, stat.st_size, getattr(stat, "st_ino", 0),
                             *records.get(name[: -len(".json")], (0, 0)),
                             branch_mod.record_token(path)),
                            directory.name,
                            name,
                        ))
            except OSError:
                continue  # 目录不存在/没权限：这一路没有候选，不是错误
        found.sort(key=lambda item: (-item[1][0], item[2], item[3]))
        return found

    def _all_candidates(self, cancel):
        found = self._candidates()
        if self.extra_provider is None:
            return found
        from .harness_session import session_token

        _check_cancel(cancel)
        provided = self.extra_provider.candidates(cancel)
        harness_ids = {item[3] for item in provided}
        return [*provided, *(item for item in found
                             if session_token(Path(item[0]).stem) not in harness_ids)]

    # ------------------------------------------------------------ 缓存
    def _load(self, path: str, signature: tuple, character_id: str, name: str, cancel) -> _IndexedSession | None:
        """取索引形态：签名没变就用缓存，变了才重读重解析；读不出来 → `None`。"""
        with self._lock:
            cached = self._cache.get(path)
            if cached is not None and cached.signature == signature:
                self._cache.move_to_end(path)  # LRU：刚用过
                self._hits += 1
                return cached
            self._misses += 1
        if path.startswith("harness:") and self.extra_provider is not None:
            entry = self.extra_provider.load(path, signature, character_id, name, cancel)
        else:
            entry = self._read_index(path, signature, character_id)
        if entry is None:
            with self._lock:
                self._files_skipped += 1
            return None
        with self._lock:
            self._store_locked(entry)
        return entry

    def _read_index(
        self, path: str, signature: tuple, character_id: str,
    ) -> _IndexedSession | None:
        """读一份会话并转成索引形态；任何读不通都返回 `None`（不抛、不改名）。"""
        if signature[1] > MAX_FILE_BYTES:
            return None
        try:
            with open(path, "rb") as handle:
                # 多读一个字节：枚举之后文件若被写大，这里能识别出来
                raw = handle.read(MAX_FILE_BYTES + 1)
        except OSError:
            return None
        if len(raw) > MAX_FILE_BYTES:
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            session = ChatSession.from_dict(payload)
        except (KeyError, TypeError, ValueError, OverflowError):
            return None

        messages: list[_IndexedMessage] = []
        chars = 0
        truncated_messages = 0
        visible = _visible_messages(path, session)
        for index, message in enumerate(visible):
            if index >= MAX_MESSAGES_PER_SESSION:
                break
            text, was_truncated = _index_text(message.content)
            if was_truncated:
                truncated_messages += 1
            chars += len(text)
            messages.append(_IndexedMessage(
                message_id=str(message.message_id),
                role=str(message.role),
                at=str(message.created_at),
                index=index,
                text=text,
                truncated=was_truncated,
            ))
        preview = ""
        for message in visible:
            body = str(message.content or "")
            if message.role == "user" and body.strip():
                # 与列表 sidecar 的 `preview` 同义（第一条非空 user 消息），但**有界**：
                # 命中项是有界载荷，标题最终只用到前 24 字符（`_short_title`）。
                preview, _hits = _scrub(" ".join(body.split())[:PREVIEW_MAX_CHARS])
                break
        return _IndexedSession(
            path=path,
            signature=signature,
            session_id=str(session.session_id),
            character_id=character_id,
            title=str(session.custom_title or ""),
            preview=preview,
            created_at=str(session.created_at),
            updated_at=str(session.updated_at),
            pinned=bool(session.pinned),
            messages=tuple(messages),
            chars=chars,
            truncated_messages=truncated_messages,
        )

    def _store_locked(self, entry: _IndexedSession) -> None:
        """入缓存：先摘掉同路径旧版本，再按三个预算淘汰 LRU，最后插入。

        单条就超预算（字符或消息数）**不入缓存**——内存不炸，代价是那一份每次查询
        重读一遍；结果不受影响（`test_a_single_session_over_the_char_budget_is_
        simply_not_cached`）。
        """
        if entry.chars > CACHE_MAX_CHARS or len(entry.messages) > CACHE_MAX_MESSAGES:
            return
        previous = self._cache.pop(entry.path, None)
        if previous is not None:
            self._chars -= previous.chars
            self._messages -= len(previous.messages)
        while self._cache:
            over = (self._chars + entry.chars > CACHE_MAX_CHARS
                    or len(self._cache) + 1 > CACHE_MAX_SESSIONS
                    or self._messages + len(entry.messages) > CACHE_MAX_MESSAGES)
            if not over:
                break
            _old_path, dropped = self._cache.popitem(last=False)
            self._chars -= dropped.chars
            self._messages -= len(dropped.messages)
        self._cache[entry.path] = entry
        self._chars += entry.chars
        self._messages += len(entry.messages)
        self._messages_truncated += entry.truncated_messages


# ---------------------------------------------------------------- 匹配与排序
def _match_message(
    message: _IndexedMessage, patterns: tuple, phrase_text: str, phrase: Any,
    phrase_caseless: bool,
) -> _Match | None:
    """一条消息是否命中；命中时给出排序与片段需要的全部事实。

    `patterns` 是 `(term, pattern, caseless)` 三元组——`caseless` 每个词只算一次。
    """
    text = message.text
    if not text:
        return None
    distinct = 0
    occurrences = 0
    first_pos = -1
    for term, pattern, caseless in patterns:
        count, first = _count_and_first(text, term, caseless, pattern)
        if count:
            distinct += 1
            occurrences += count
            if first_pos < 0 or first < first_pos:
                first_pos = first
    if not occurrences:
        return None
    phrase_pos = _first_position(text, phrase_text, phrase_caseless, phrase)
    exact = phrase_pos >= 0
    return _Match(
        distinct=distinct,
        occurrences=occurrences,
        coverage=distinct / len(patterns),
        exact_phrase=exact,
        position=phrase_pos if exact else first_pos,
    )


def _rank_key(
    match: _Match, message: _IndexedMessage, entry: _IndexedSession, role_table: dict,
) -> tuple:
    """7 级判据（**越前面越大越好**，末级的 id 顺序由调用方两趟排序补齐）。"""
    density = match.occurrences / (1.0 + math.log2(1.0 + len(message.text) / 100.0))
    return (
        match.exact_phrase,
        match.coverage,
        match.occurrences,
        density,
        _role_priority(message.role, role_table),
        entry.updated_at,
        message.at,
    )


def _to_hit(match: _Match, message: _IndexedMessage, entry: _IndexedSession) -> SearchHit:
    snippet, clipped = _snippet(message.text, match.position)
    return SearchHit(
        session_id=entry.session_id,
        character_id=entry.character_id,
        session_title=entry.title,
        session_preview=entry.preview,
        session_created_at=entry.created_at,
        session_updated_at=entry.updated_at,
        session_pinned=entry.pinned,
        message_id=message.message_id,
        role=message.role,
        message_at=message.at,
        message_index=message.index,
        snippet=snippet,
        coverage=match.coverage,
        occurrences=match.occurrences,
        exact_phrase=match.exact_phrase,
        clipped=clipped or message.truncated,
        turn=message.turn,
    )


# ---------------------------------------------------------------- 续读游标
def _cursor_text(prepared: str, skip: int) -> str:
    """下一页的游标：查询指纹 + 已看条数（`skip` 只在同一次查询里有意义）。"""
    return f"{_query_fingerprint(prepared)}:{max(0, int(skip))}"


def _query_fingerprint(prepared: str) -> str:
    return hashlib.sha256(prepared.encode("utf-8")).hexdigest()[:12]


def _cursor_skip(cursor: Any, prepared: str) -> int:
    """游标里的跳过条数；不是本查询给的游标就抛 `ValueError`（不拼两张表）。"""
    text = str(cursor or "").strip()
    if not text:
        return 0
    fingerprint, _, skip = text.partition(":")
    if fingerprint != _query_fingerprint(prepared) or not skip.isdigit():
        raise ValueError("搜索游标不属于这次查询，请重新搜索")
    return int(skip)


# ---------------------------------------------------------------- 杂项
def _check_cancel(cancel: Any) -> None:
    if cancel is not None and cancel.is_set():
        raise SearchCancelled("查询已被取消")


def _normalize_directories(directories: Any) -> tuple[Path, ...]:
    """接受单个路径或一组路径（str / `Path` / 可迭代），统一成去重的 `Path` 元组。"""
    if directories is None:
        return ()
    if isinstance(directories, (str, bytes, os.PathLike)):
        items: Iterable[Any] = (directories,)
    else:
        items = directories
    seen: list[Path] = []
    for item in items:
        path = Path(item)
        if path not in seen:
            seen.append(path)
    return tuple(seen)


def _make_report(
    query: str,
    terms: Iterable[str],
    hits: Iterable[SearchHit],
    scanned_sessions: int,
    scanned_messages: int,
    skipped_sessions: int,
    total_matches: int,
    truncated_results: bool,
    truncated_scan: bool,
    truncated_query: bool,
    reason: str,
    started: float,
    *,
    cache_hits: int,
    cache_misses: int,
    has_more: bool = False,
    cursor: str = "",
) -> SearchReport:
    return SearchReport(
        query=query,
        terms=tuple(terms),
        hits=tuple(hits),
        scanned_sessions=scanned_sessions,
        scanned_messages=scanned_messages,
        skipped_sessions=skipped_sessions,
        total_matches=total_matches,
        truncated_results=bool(truncated_results),
        truncated_scan=bool(truncated_scan),
        truncated_query=bool(truncated_query),
        reason=reason,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        has_more=bool(has_more),
        cursor=str(cursor or ""),
    )


def search_sessions(directories: Any, query: Any, **kwargs) -> SearchReport:
    """一次性检索（每次都新建缓存）：给脚本/测试用；界面侧请持有一个 `SessionSearcher`。"""
    return SessionSearcher(directories).search(query, **kwargs)
