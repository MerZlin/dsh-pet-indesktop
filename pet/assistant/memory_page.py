# -*- coding: utf-8 -*-
"""「AI 与助手」窗口里的**记忆页**（§15.1 六页里的第三页）。

设计把记忆定成"一份有作用域的知识库、单写者、三个消费者"（`FEIYU-T0-AGENT-DESIGN.md`
§15.2/§16.2）。服务与权威早已在 Rust 侧（`pet-store` 的三张表 + `memory.query/read/mutate`），
产品侧也有唯一客户端（`pet/chat/memory_client.py`）。缺的是**用户看得见的那一页**——
没有它，用户只能相信"记忆在某个地方存在"，看不见来源、状态与观察时间，**记错了也没法改**。

## 这一页能做什么、不能做什么

**能**：看见每条的正文、作用域、来源、状态、版本与观察时间；把记错的那条**改掉**
（`revise`，行内双击「记忆」那一格，不弹窗）；把记错的那条**删除**
（服务端动作 `forget`：写归档 + 30 天 `retainUntil`，**可恢复**，不是真删）；把删掉的那条
**恢复**（`restore`）；**新增一条**（顶部那一行：正文 + 种类 + 作用域 + 可选的来源文件，
按「记住」）。回收站不是另一页，而是同一次查询里的那一段
（`includeArchived: true`）加一条筛选——删除之后那条**还在表里**，状态写着"已删除、期间
可恢复"，动作从「删除」变成「恢复」。

删除之后还有 **10 秒的页内反悔**（`pet/assistant/memory_undo.py` 判据 + 这一页控件壳里
那一条）：删完立刻在页面里出现「已删除 1 条（还有 N 秒）· 撤销」，按下去走的是**同一个**
写口（`memory.mutate` 的 `restore`）并照常回读；10 秒过去、或者页面被切走，那条反悔行换成
「撤销时间已过：它在回收站（…点那一行的「恢复」也能找回）」。**同一时刻只留最近一次删除**
的撤销——连删两条时上一条当场落成"只能在回收站找回"，两条并行倒计时会抢同一行「撤销」。
不许假装撤销成功：写失败或超时都说清是哪一种。

**新增/编辑走的是同一个写口**（`memory.mutate` 的 `add` / `revise`），不是旧 `ChatMemory`
文件——`pet/assistant/notes.py` 的「记住：…」写的是那个**读取侧已不再注入**的文件，把它当成
现成写口接进来就是"页面说记住了、下一回合用不上"。写侧的判据、措辞与 CAS 全在
`pet/assistant/memory_authoring.py`（`MemoryAuthoringMixin`，这一页以 mixin 拿到**同一份
方法名**），这里只留读侧与壳。四条边界：

* **作用域只有两档可选**：「个人（跨项目）」与「这个工作区」。`persona` / `session` 两档
  这一页**不提供**：前者要一个角色身份、后者要一次活会话，这一页两样都没有，编一个出来
  就是替它们写事实（服务端也会因为 `scopeId` 对不上而拒绝）。
* **`scopeId` 由持有身份的一方给**：`user` 档**不发**（`memory.mutate` 的服务端在写事务里
  用 store 自己的 profile id 覆写它，`bind_user_scope`）；`workspace` 档必须是服务端自己
  报的那个 `workspaceId`——报不出来就不给这一档，写明原因。
* **`sourceDigest` 不由人填、不由模型自报**：用户只给一个**工作区相对路径**，摘要由
  `pet/chat/memory_observe.source_digest`（整份文件流式 sha256）算出来。来源文件不在
  工作区内 / 读不到 ⇒ **拒绝这一次写入并说明**，不存一个将来永远核不到的路径。
* **CAS 与失败时输入不丢**：`revise` 带 `expectedRevision`；服务端回 `conflict` 时把
  "你改的那一版"留在那一行上（`draft_text`）并说清现在是第几版，下次保存用的是回读到的
  新版本；传输失败时连 `mutationId` 一起留着，重试是**同一次修改**（服务端按 id 复读），
  不会写第二条。

也**不给 `purge` 的常规入口**：它清空正文只留墓碑、不可逆，而 `forget` 本来就能反悔；
不可逆的那一下要单独设计二次确认，不在这一批里。

纪律（与 §16.2 的口径逐条对应）：

1. **读不到 ≠ 没有。** 服务不可用/后端不服务记忆时抛的是说明原因的一行字，不是空表。
2. **不重新推导机器事实。** `status` / `review` / `revision` 原样搬；只在展示层翻成人话。
3. **来源可回查。** 每条都带 `sourceRefs`（引擎/会话/回合/文件）、观察时间与 `sourceDigest`；
   文件变动后 `review=stale` 如实写成「待复核」，正文一个字不改（当前文件才是实况权威）。

## 两件"当轮事实"也挂在同一页（M2/M3）

* **来源文件的核对**（`pet/chat/memory_observe.py`）：开页时拿**已记录**的路径核一遍摘要，
  变了就由服务端标待复核。观察集只来自已记录路径 ⇒ 不扫盘、不装监听；摘要变了才写，
  一样就一条都不写（`pet-store` 的判据是 `source_digest <> ?`）。
* **这一轮给了模型哪几条**（`pet/assistant/memory_turn_refs.py`）：只读
  `storeRoot/harness.sqlite3` 里 `kind='memory_injected'` 的那一**行**，按
  `sessionId` + `turnId` **精确匹配**。查不到只说「暂无可核验记录」——空注入本来就不写
  审计，所以那不是"零注入"。**降级只有一条路**：说清为什么读不到（缺库/旧库缺表/被锁/
  不是有效库/bad JSON），绝不拿"最近一条"顶替这一轮。
* 会话/回合身份**不在这一页手上**（面板发送时才产生），所以它是一个显式的薄接口
  `set_turn_context(session_id, turn_id)`：没接上就是「还没有可核对的位置」，
  页面不猜、也不退化成最近一条。

第四条是 2026-11-16 用**真后端**量出来的（现场见 `evidence/45/H0-W16-ENTRY-2026-11-16.md`）：
**`memory.query` 不带 scope 时只回跨项目（user）那一段**——真写过一条工作区事实之后，不带
scope 的查询里看不到它。所以这一页读两段（跨项目 + 这个工作区），工作区那段要**点名服务端
自己报的 workspaceId**；报不出来就明说"这一段没有列"，绝不拿一次查询冒充全库。

## 写侧（用户纠错）的三条边界

① **改完必须回读。** 删除/恢复之后**重新 `query` 一次**再画：接口回执只说明"服务端收下了"，
   真正的状态是库里那一行。乐观涂改 = 页面替服务端编一份记忆。
② **失败必须可见，而且不许改口。** 服务端 `refused`（带 `reason`/`detail`，它们是模式名，
   不是原文）或传输失败，都要把原因写在页面上；那一行**照旧是原状态**——把失败画成已删除，
   用户会以为记忆没了，而它下一回合还在上下文里。
③ **只纠错本机自己记下的东西。** `origin` 不在本机来源闭集（`LOCAL_ORIGINS`）里的行一律
   只读：说不清来历的东西不该由这一页替用户删或恢复。`purge`（不可逆）这一页**没有入口**。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .memory_authoring import (
    KIND_LABELS,
    MAX_TEXT_CHARS,
    WRITE_SCOPES,
    MemoryAuthoringMixin,
    describe_connection,
    execute_add,
    execute_revise,
    infer_kind,
    refusal_text,
    safe_read_page,
    send_mutation,
)
from .memory_turn_refs import (
    InjectedRefs,
    TurnContext,
    read_injected,
    store_root_of,
)
from .memory_undo import (
    DEFAULT_UNDO_SECONDS,
    REASON_HIDDEN,
    REASON_TIMEOUT,
    UndoTray,
)
from .memory_revise_queue import (
    STOP_IDENTITY,
    STOP_MISSING,
    STOP_PREDECESSOR,
    STOP_REVISION,
    STOP_SCOPE,
    STOP_UNKNOWN_REVISION,
    PersistedDraft,
    ReviseDraftStore,
    ReviseQueue,
    draft_store_path,
)

from . import settings_copy

log = logging.getLogger(__name__)

_UNSET = object()


@dataclass(frozen=True)
class LoadMoreOutcome:
    """`load_more` 在工作线程里算完的纯数据结局。"""

    read_any: bool = False
    problem: str = ""
    extra_rows: list[MemoryRow] = field(default_factory=list)
    feeds: list[_Feed] = field(default_factory=list)


@dataclass(frozen=True)
class ApplyOutcome:
    """一次 `forget` / `restore`（含回读）的纯数据结局。"""

    accepted: bool
    action: str
    undo_action: str = ""
    applied_at: float | None = None
    row_id: str = ""
    row_text: str = ""
    reading: Any = None
    injected: Any = None
    injected_set: bool = False


@dataclass(frozen=True)
class UndoOutcome:
    """撤销最近一次删除的纯数据结局。"""

    accepted: bool = False
    action: str = ""
    action_set: bool = False
    undo_action: str = ""
    detail: str = ""
    note: str = ""
    reading: Any = None
    injected: Any = None
    injected_set: bool = False


#: 作用域 → 一句话（与 Rust `MemoryScope` 逐字对应的四个值，闭集）。
SCOPE_LABELS = {
    "user": "个人（跨项目）",
    "workspace": "这个工作区",
    "persona": "这个角色的私事",
    "session": "这一次会话",
}

#: 来源 → 一句话（与 Rust `MemoryOrigin` 逐字对应）。
ORIGIN_LABELS = {
    "explicit_user": "你说过",
    "observed_tool": "工具观察到的",
    "extracted": "自动提炼的",
    "legacy_import": "从旧版导入的",
}

#: 来源里那几个 `sourceRefs[].engine` 的中文名。**不是 `MemoryOrigin` 的第五档**：定时任务
#: 写进来的那条事实在库里仍是 `extracted`（Rust 的 origin 是闭集，`harness_memory_action`
#: 的草稿就是 `origin=extracted`），区别只在来源那一串里的引擎名。所以中文名挂在引擎名上，
#: 而 `ORIGIN_LABELS` / `LOCAL_ORIGINS` 仍只回答"这条是谁记下的"——把引擎名塞进
#: `ORIGIN_LABELS` 会让 `LOCAL_ORIGINS` 凭空多出一个 origin 值，可改性判定跟着漂。
ENGINE_LABELS = {
    "schedule-user-confirmed": "定时任务写入的",
}

#: 状态 → 一句话（`active` 之外都是"不再算作当前事实"，但仍在库里）。
STATUS_LABELS = {
    "active": "有效",
    "superseded": "已被新的一条取代",
    "archived": "已归档（可以恢复）",
    "conflicted": "与另一条冲突（两条都留着）",
    "deleted": "已彻底删除（只留墓碑）",
}

#: 在回收站里的那一个状态（`forget` 与 `archive` 都写它；查询要带 `includeArchived` 才看得见）。
STATUS_ARCHIVED = "archived"

#: 只剩墓碑的状态（`purge` 之后：正文是空的，没有可恢复的东西）。
STATUS_DELETED = "deleted"

#: 这一页能发的两种修改（与 `pet/chat/memory_client.py` 的 `OP_FORGET` / `OP_RESTORE` 逐字
#: 相同）。这里写死字面量而不是 import 客户端模块：无 chat 的构建里 `pet.chat` 整个不在，
#: 这一页属于助手，不在它之上再加一条 import 依赖。
OP_FORGET = "forget"
OP_RESTORE = "restore"

#: 修改 → 按钮上的字（**行内动作**只有这两档；新增/编辑是另外的表，见下）。
#: 行尾动作的措辞。`forget` 在这套存储里**不是永久删除**——它把这一条移进回收站
#: （查询带 `includeArchived` 才看得见，行上写着"保留到 …、期间可恢复"，动作变成「恢复」）。
#: 所以按钮说「移入回收站」而不是「删除」：同一句"删除"在模型页是真的永久删，两页共用
#: 一个词就会让人以为这里也删干净了。**行为一个字都没改，只改措辞。**
ACTION_LABELS = {
    OP_FORGET: settings_copy.MEMORY_ROW_DELETE,
    OP_RESTORE: settings_copy.MEMORY_ROW_RESTORE,
}

#: 修改成功之后那句人话（状态仍然是回读出来的，这句只负责把结果说清楚）。
ACTION_DONE_TEXT = {
    OP_FORGET: "已移入回收站：想反悔可以点「恢复」。",
    OP_RESTORE: "已恢复这条记忆：它重新算作当前事实。",
}

#: 本机自己记下的来源（与 Rust `MemoryOrigin` 逐个对应，闭集）。
#: **这一页只纠错本机自己记下的东西**：不在这张表里的来源（将来的外部写者、别的进程塞进来
#: 的行）说不清来历，一律只读——显示它是什么，不给删除/恢复动作。
LOCAL_ORIGINS = frozenset(ORIGIN_LABELS)

#: 复核状态（文件被动过之后）。
REVIEW_STALE = "stale"

#: 一次读多少条（页面上是"最近的一百条"，不是全库）。
DEFAULT_LIMIT = 100

#: 「加载更多」每按一次读多少条：**每一段作用域各往前一页**，用的是服务端在上一份答复里
#: 给出的游标（`memory.query` 的 `nextCursor` → 请求参数 `cursor`）。它不是"把窗口涨一档
#: 再重查"的一档——那样第一页的请求会再发一遍，而服务端本来就给了继续往下走的位置。
LIMIT_STEP = DEFAULT_LIMIT

#: 一次开页最多读多少条（所有段加起来）。到顶之后页面不再假装还能加载：这是"别让一次设置页
#: 的打开变成整库扫描"的刹车，不是"服务端没有分页"的边界。
LIMIT_CEILING = 1000


@dataclass
class _Feed:
    """**一段**作用域的读数位置（这一页同时读 user / workspace，各段各走各的）。

    `cursor` 是服务端在上一份答复里给的 `nextCursor`：它绑定的是铸造它的那套筛选集合
    （scope / workspaceId / text / includeArchived），所以拿 user 那段的游标去问
    workspace 会被服务端如实拒绝——"一段一个前进位置"是契约，不是实现细节。
    `truncated` 是**这一段**这一页之后还剩多少条（服务端报的，不是本地算的）。
    """

    scope: str
    scope_id: str = ""
    cursor: str = ""
    truncated: int = 0


@dataclass(frozen=True)
class MemoryRow:
    """一条记忆的**展示视图**：字段与服务端逐字对应，不做二次解释。"""

    id: str
    text: str
    scope: str
    scope_id: str
    kind: str
    origin: str
    status: str
    review: str
    revision: int
    observed_at: str = ""
    pinned: bool = False
    conflict_group_id: str = ""
    #: 保留到什么时候（只有 `forget` 会写它：服务端给 30 天）。空串 = 没有期限。
    retain_until: str = ""
    #: 这条事实记的来源文件（**工作区相对路径**）与它的摘要。两格都是机器事实：
    #: 路径是"从哪儿看到的"，摘要是"当时那一份字节"。空 = 没有来源文件。
    source_path: str = ""
    source_digest: str = ""
    #: 复核原因码（服务端 `reviewReason`）。空串 = 没有原因，**不推断**"原因不明"以外的
    #: 任何结论：旧服务端根本不发这个键。
    review_reason: str = ""
    source_refs: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @property
    def needs_review(self) -> bool:
        """"文件变了，这条事实该复核一下"——它是标记，不是删除。"""
        return self.review == REVIEW_STALE

    def review_text(self) -> str:
        """「待复核」那一句人话（空串 = 不需要复核）。

        服务端今天把"文件改过"和"文件不见了"写进**同一个**原因码（`source-changed`），
        所以这里只说"与记录时不同"，**不**替它断言是改过还是没了——那需要 Rust 侧多一个
        可选 `reason`（见 `pet/chat/memory_observe.py` 模块文档）。
        """
        if not self.needs_review:
            return ""
        from .memory_turn_refs import review_reason_text

        reason = review_reason_text(self.review_reason)
        return f"待复核：{reason}" if reason else "待复核（服务端没有给原因码）"

    @property
    def in_recycle(self) -> bool:
        """"在回收站里"（服务端 `archived`）：已经不算当前事实，但还在库里、可以恢复。"""
        return self.status == STATUS_ARCHIVED

    @property
    def retained_date(self) -> str:
        """保留期限的那一天（`retainUntil` 是机器事实，这里只截到日期给人看）。"""
        return self.retain_until[:10]

    def scope_text(self) -> str:
        # scopeId 是联查与审计用的内部身份，不当作一列用户文案展示。
        return SCOPE_LABELS.get(self.scope, self.scope or "未知作用域")

    def engine_label(self) -> str:
        """来源那一串里第一个认识的引擎名（中文）；空串 = 没有。

        定时任务写进来的事实是 `origin=extracted`，只有来源里的引擎名能把它与"自动提炼"
        分开——所以来源词先问这里，再退回 `ORIGIN_LABELS`。
        """
        for ref in self.source_refs:
            label = ENGINE_LABELS.get(str(ref.get("engine") or "").strip())
            if label:
                return label
        return ""

    def origin_text(self) -> str:
        return self.engine_label() or ORIGIN_LABELS.get(self.origin, self.origin or "来源不明")

    def status_text(self) -> str:
        if self.in_recycle:
            # `forget` 与 `archive` 都落在 `archived`，区别就在 `retainUntil`：有期限的是
            # 用户自己删的那条（30 天后服务端可以清理），没期限的是被归档的。有期限那一句
            # 的唯一出处是 `settings_copy.MEMORY_TRASH_STATUS`（回收站行直接读它）。
            text = (settings_copy.MEMORY_TRASH_STATUS.format(date=self.retained_date)
                    if self.retain_until else "已归档（可以恢复）")
        else:
            text = STATUS_LABELS.get(self.status, self.status or "状态不明")
        if self.pinned:
            text = f"{text} · 已固定"
        if self.conflict_group_id:
            text = f"{text} · 冲突组 {self.conflict_group_id}"
        return text

    def source_text(self) -> str:
        """来源：谁说的 + 从哪儿看到的（可回查的那一串）。

        认识的引擎名（`ENGINE_LABELS`）只说中文名，不把引擎名/会话/轮次原文摆出来：定时
        写入这条事实的来源是"用户确认过的那个定时任务"，回执在任务记录的定时任务里，行与
        悬停都不该出现 `schedule-user-confirmed sessionId=… turnId=…` 这种机器串。
        """
        engines = []
        for ref in self.source_refs:
            engine = str(ref.get("engine") or "").strip()
            if not engine:
                continue
            label = ENGINE_LABELS.get(engine)
            if label:
                engines.append(label)
                continue
            where = [engine]
            for key in ("sessionId", "turnId", "fileId"):
                value = str(ref.get(key) or "").strip()
                if value:
                    where.append(f"{key}={value}")
            digest = str(ref.get("sourceDigest") or "").strip()
            if digest:
                where.append(f"摘要={digest[:19]}")
            engines.append(" ".join(where))
        text = self.origin_text() + (" · " + "；".join(engines) if engines else "")
        if self.source_path:
            # 记了来源文件就说出来（这是"这条事实凭什么成立"的那一格；摘要截短给人看）。
            short = self.source_digest[:19] if self.source_digest else "没有摘要"
            text += f" · 文件 {self.source_path}（{short}）"
        return text

    def observed_text(self) -> str:
        try:
            local = datetime.fromisoformat(self.observed_at).astimezone()
            text = f"{local.month}月{local.day}日 {local:%H:%M}"
        except (TypeError, ValueError, OverflowError):
            text = "没有观察时间"
        review = self.review_text()
        return f"{text} · {review}" if review else text


def execute_load_more(connection: Any, feeds: list[_Feed], row_count: int) -> LoadMoreOutcome:
    """跟着各段游标各往前读一页（工作线程可跑：不碰页面状态）。"""
    from ..chat.memory_client import HarnessMemoryService, MemoryServiceError

    service = HarnessMemoryService(connection)
    new_feeds = [
        _Feed(scope=feed.scope, scope_id=feed.scope_id,
              cursor=feed.cursor, truncated=int(feed.truncated or 0))
        for feed in feeds
    ]
    extra_rows: list[MemoryRow] = []
    problem = ""
    read_any = False
    for feed in new_feeds:
        if not feed.cursor:
            continue
        budget = LIMIT_CEILING - (int(row_count) + len(extra_rows))
        if budget <= 0:
            break
        try:
            page = service.query(
                scope=feed.scope,
                workspace_id=feed.scope_id or None,
                cursor=feed.cursor,
                limit=min(LIMIT_STEP, budget),
                include_archived=True,
            )
        except MemoryServiceError as error:
            problem = (
                f"再读一批没有成功：{error}。已经读到的 "
                f"{int(row_count) + len(extra_rows)} 条还在，"
                "可以再点一次「加载更多」。"
            )
            continue
        except Exception as error:  # noqa: BLE001 - 传输层怎么炸都要变成一句人话
            problem = (
                f"再读一批没有成功：{type(error).__name__}: {error}。已经读到的 "
                f"{int(row_count) + len(extra_rows)} 条还在，可以再点一次「加载更多」。"
            )
            continue
        read_any = True
        extra_rows.extend(MemoryPage._rows_of(page, scope=feed.scope))
        feed.cursor = page.next_cursor
        feed.truncated = int(page.truncated or 0)
    return LoadMoreOutcome(read_any=read_any, problem=problem,
                           extra_rows=extra_rows, feeds=new_feeds)


def execute_apply(page: Any, row: Any, operation: str, *, clock: Any = None) -> ApplyOutcome:
    """发一次 `forget` / `restore` 并回读（工作线程可跑：不碰页面状态）。"""
    from ..chat.memory_client import new_mutation_id

    reply, error = send_mutation(
        page._connection, operation, entry_id=row.id,
        expected_revision=row.revision, mutation_id=new_mutation_id())
    accepted = False
    undo_action = ""
    applied_at = None
    if reply is None:
        action = f"{ACTION_LABELS[operation]}没有成功：{error}。这条记忆原样留着。"
    elif reply.outcome in ("applied", "merged", "replayed"):
        accepted = True
        action = ACTION_DONE_TEXT[operation]
        if operation == OP_FORGET:
            undo_action = "arm"
            if callable(clock):
                try:
                    applied_at = float(clock())
                except Exception:  # noqa: BLE001 - 墙钟取不到时按回执落地时刻算
                    applied_at = None
        else:
            undo_action = "clear_if_same"
    else:
        action = (f"{ACTION_LABELS[operation]}没有成功：{refusal_text(reply)}。"
                  "这条记忆原样留着。")
    return ApplyOutcome(
        accepted=accepted,
        action=action,
        undo_action=undo_action,
        applied_at=applied_at,
        row_id=row.id,
        row_text=row.text,
        reading=safe_read_page(page),
    )


def execute_undo(page: Any, entry_id: str, row: Any, *, clock: Any = None) -> UndoOutcome:
    """撤销最近一次删除：必要时先回读定位，再走同一个 `restore` 写口并回读。"""
    reading = None
    if row is None:
        reading = safe_read_page(page)
        snapshot = reading[1] if reading and len(reading) > 1 else None
        rows = snapshot[0] if snapshot else ()
        row = next((item for item in rows if item.id == entry_id), None)
        if row is None:
            return UndoOutcome(
                accepted=False,
                undo_action="note",
                note=("撤销没有成功：这一页的读数里已经没有这条记忆"
                      "（可能被别处删掉了），没有可以恢复的东西。"),
                reading=reading,
            )
    if not row.in_recycle:
        return UndoOutcome(
            accepted=False,
            undo_action="note",
            note="这次撤销不用了：那条记忆现在已经是有效状态（可能别处已经恢复过）。",
            reading=reading,
        )
    blocked = page.readonly_reason(row)
    if blocked:
        action = f"没有改动：{blocked}。"
        return UndoOutcome(
            accepted=False, action=action, action_set=True,
            undo_action="settle", detail=action, reading=reading)
    outcome = execute_apply(page, row, OP_RESTORE, clock=None)
    return UndoOutcome(
        accepted=outcome.accepted,
        action=outcome.action,
        action_set=True,
        undo_action="settle",
        detail=outcome.action,
        reading=outcome.reading,
    )


class MemoryPage(MemoryAuthoringMixin):
    """记忆页的判据层：读一次、翻成人话、读不到就说原因；**能不能改也在这里判**。

    写侧只做两件事：`action_for`/`readonly_reason` 决定这一行给不给动作（外部来源与墓碑
    一律只读），`apply` 发一次 `memory.mutate` 然后**回读**。控件壳一行判据都没有。

    依赖的是一个带 ``call(method, params)`` 的连接（`HarnessMemoryService` 要的正是它），
    所以这一层不需要窗口系统，也不需要 Harness 在写。

    **读哪几段作用域，是这一页最要紧的一个判断**（2026-11-16 用真后端量出来的）：

    * `memory.query` **不带 scope** 时只回「跨项目（user）」那一段——真后端上写过一条
      工作区事实之后，不带 scope 的查询里**一行都看不到它**（现场见报告 §①②b）。所以
      "只查一次、把它当全库"就是一句假话：页面会显示"还没有记过什么"，而库里明明有。
    * 工作区那一段要**点名工作区 id**才看得见（§15.2：不点名工作区就等于不看任何工作区）。
      这个 id 只能来自服务端自己报的那一个（`runtime.describe.workspaceId`，M1 之后它由
      执行文档里的登记表投影而来）；它仍可能为空——那时这一页**明说自己没有列工作区那一段**，
      而不是假装看过了。
    * `persona` / `session` 两段属于"那个角色 / 那一次会话"，天生不进总表（§15.2 把
      人设与剧情定成 persona 私有，禁止被当成用户真实经历），所以不查也不显示，只在说明里
      写清它们在哪儿。

    **够到更早的那一半（2026-11-17 接上服务端游标）**：每个作用域一页只读 `limit` 条，
    更早的靠**服务端自己给的游标**继续——`memory.query` 的答复里有 `nextCursor`
    （keyset 位置：绑定铸造它的那套筛选集合，不是条数偏移；换条件会被如实拒绝），请求参数
    `cursor` 从那个位置往后切。所以这一页每读一段就留着**那一段自己的**游标，user 与
    workspace 各一份（两段的筛选集合不同，游标不能互借）；「加载更多」是把还有余量的每一段
    各往前走一页然后**追加**，绝不把已经读过的第一页再发一遍。老服务端不返回 `nextCursor`
    时按"没有更多"处理：不留一个按了没用的钮，也不假装读完了。

    两件事仍然不许假装能力：

    * **搜索只在已加载的这批里做**（本地按正文过滤）。`memory.query` 的 `text` 参数在产品
      侧没有一个可验证的语义（Rust 侧不在这棵树里，也没有契约文档说明它是子串还是全文），
      拿它冒充"全库搜"就是一句假话；所以页面明写「这批已加载的 N 条里命中 M 条，不是
      全库搜索」，有更早的没加载时再把用户指到「加载更多」。
    * **「加载更多」有顶**（一次开页所有段加起来最多读 `LIMIT_CEILING` 条）：到顶之后页面
      照旧说"还有更早的"，但按钮收起来——这是"别让一次开页变成整库扫描"的刹车，不是假装
      没有更早的。

    **两件当轮事实**（M2/M3）也由这一层持有，控件壳只画：

    * `_observe`：开页时核过一遍**已记录**的来源文件（`memory_observe`）。这条路径零帧
      当且仅当没有一条带 `sourcePath` 的 workspace 行——所以"不扫盘、不监听"是结构性的。
    * `_injected`：这一轮（`sessionId`+`turnId` 精确匹配）的注入快照（`memory_turn_refs`）。
      **没有上下文就没有这一格**：`turn_source` 没接上（或它这一刻报不出回合）时读出来是
      `STATE_UNBOUND`，页面照实说"还没有可核对的位置"，不拿最近一条顶替。

    **回合上下文归"这一页归属于哪一侧"**（`turn_source`：生产是同一面板的 lane）：
    页面每次画之前 `_sync_turn()` 去问一次（只读内存），变了只失效**本页**的快照。
    进程里没有第二个"当前回合"，也没有广播——所以同一 store 的另一个窗口、另一个
    store 的另一个面板都碰不到这一页。终态时属于那一轮的 lane 会对自己那一页发一次
    可见通知（`MemoryWidget.refresh_if_visible`），页面关着就什么都不做。
    """

    def __init__(self, connection: Any, *, limit: int = DEFAULT_LIMIT,
                 workspace_id: str | None = None, undo_seconds: float | None = None,
                 clock: Any = None, workspace_root: str | None = None,
                 store_root: str | None = None, now: Any = None,
                 turn_source: Any = None):
        self._connection = connection
        self._limit = max(1, int(limit))
        #: 显式给的工作区 id（测试与将来的登记表会用）；None = 问服务端要。
        self._workspace_id = str(workspace_id or "")
        #: 显式给的工作区根（只有测试与将来的登记表会传）；None = 问服务端要。
        self._workspace_root = str(workspace_root or "")
        #: 显式给的 store 根（注入审计就在它下面）；None = 问连接报的那一份。
        self._store_root = str(store_root or "")
        #: 墙钟（记 `observedAt` 用）。注入给用例，产品里就是 `datetime.now`。
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._rows: list[MemoryRow] = []
        self._problem = ""
        self._loaded = False
        self._read_generation = 0
        #: 每一段作用域自己的前进位置（空 = 这一趟还没读、或这一段没有下一页）。
        self._feeds: list[_Feed] = []
        #: 「加载更多」失败的那一句（读不到 ≠ 没有更多；空 = 这一趟没失败过）。
        self._more_problem = ""
        self._scopes: tuple[str, ...] = ()
        #: 工作区那一段的覆盖说明（空 = 真的列了；非空 = 为什么没列）。
        self._workspace_note = ""
        #: 上一次删除/恢复的结果（**成功与失败都写在这里**，界面上是一条可见的说明）。
        self._action = ""
        #: 搜索词（空 = 不过滤）。它只在**已加载的这批行**里按正文匹配，不发第二次查询：
        #: 服务端 `text` 参数的语义在产品侧没有可验证的契约，拿它冒充"全库搜"就是假话。
        self._query = ""
        #: 删除之后那 10 秒的反悔（判据与措辞在 `memory_undo.py`；这里只持有它）。
        #: `clock` 注入给用例，产品里就是 `time.monotonic`。
        self._undo = UndoTray(
            DEFAULT_UNDO_SECONDS if undo_seconds is None else undo_seconds, clock=clock)
        #: 用户改了但服务端还没接受的正文（entry id → 那一版正文）。**失败时不清**：
        #: 清掉就是把用户刚敲的一段话丢了，而它明明还在。
        self._drafts: dict[str, str] = {}
        #: 还没写成的那几次编辑（entry id → `{text, kind, source_path, mutationId}`）：
        #: 同内容重试用**同一个** `mutationId`，服务端按 id 复读，不会写第二条。
        self._revise_pending: dict[str, dict[str, Any]] = {}
        #: 顶部「记住」那一行还没写成的输入（正文/种类/作用域/来源文件/mutationId）。
        #: 留着是为了两件事：输入不丢、重试复用**同一个** `mutationId`（服务端按 id 复读）。
        self._pending_new: dict[str, Any] = {}
        #: 这一轮（会话 + 回合）的身份；空 = 面板还没接上（这一页不猜、不取最近一条）。
        self._turn = TurnContext()
        #: 这一轮的注入快照（`None` = 这一趟还没读）。
        self._injected: InjectedRefs | None = None
        #: 这一串的来源文件核对结果（`None` = 这一趟没核过；对象由
        #: `pet/chat/memory_observe.py` 给，这里不 import 它的类型：无 chat 的构建里
        #: `pet.chat` 整个不在，而这一页属于助手）。
        self._observe: Any = None
        #: 服务端自己报的 `(workspaceId, workspaceRoot)`（一次开页只问一遍）。
        self._described: tuple[str, str] | None = None
        #: 这一页**归属于哪一侧**的回合（面板的 lane，或一个每次问才取的 callable）。
        #: 页面不订阅任何全局事件：需要时自己问（`_sync_turn`），问一次只读内存。
        self._turn_source = turn_source

    # ---------------------------------------------------------------- 搜（只在已加载的行里）
    def set_query(self, text: str) -> None:
        """设置正文过滤词（只影响这一页怎么显示，**不重新读服务**）。"""
        self._query = str(text or "").strip()

    def query(self) -> str:
        return self._query

    def matches(self, row: MemoryRow) -> bool:
        """这一行是否命中当前搜索词（大小写不敏感；空搜索词 = 都命中）。"""
        if not self._query:
            return True
        return self._query.casefold() in row.text.casefold()

    def filtered_rows(self) -> list[MemoryRow]:
        """按搜索词筛过的行（不做回收站筛选——那是同一页上的另一个开关，归控件壳）。"""
        return [row for row in self._rows if self.matches(row)]

    # ---------------------------------------------------------------- 加载更多（跟着游标走）
    def limit(self) -> int:
        """第一页每段读多少条（条）。

        它**不再**随「加载更多」变大：往后走靠的是服务端给的游标，不是把窗口撑大。
        """
        return self._limit

    def has_cursor(self) -> bool:
        """还有哪一段拿着可以继续的位置（`False` = 没有下一页可翻）。"""
        return any(feed.cursor for feed in self._feeds)

    def can_load_more(self) -> bool:
        """还有一段能往后走、而且总条数还没到顶。"""
        if len(self._rows) >= LIMIT_CEILING:
            return False
        return self.has_cursor()

    def load_more(self) -> bool:
        """跟着每段自己的游标各往前读一页，**追加**在已有的行后面（返回是否真读到了）。

        没有下一页、或已经到顶时返回 False 且**什么都不改**——按钮那一步由控件壳按这个方法
        的返回值决定显不显示，所以"按了没反应"不会发生。读失败的那一段保留它原来的游标
        （重试仍然有意义），并把原因写成一句看得见的话。
        """
        if not self.can_load_more():
            return False
        self._read_generation += 1
        outcome = execute_load_more(self._connection, self._feeds, len(self._rows))
        self._commit_load_more(outcome)
        return outcome.read_any

    def _commit_load_more(self, outcome: LoadMoreOutcome) -> None:
        self._more_problem = outcome.problem
        self._rows.extend(outcome.extra_rows)
        self._feeds = outcome.feeds

    # ---------------------------------------------------------------- 读
    def load(self) -> "MemoryPage":
        """同步读一次（跨项目 + 这个工作区两段），再核一遍已记录的来源文件。

        `includeArchived: true` 是**故意**的：回收站不是另一页，而是同一次查询里的
        `archived` 那一段（服务端不带它时，`forget` 之后那条会从列表里凭空消失，用户
        既看不到"我删过什么"，也没地方点「恢复」）。删掉的行留在原位、状态写清、动作
        换成「恢复」——这就是"回收站视图"在同页筛选下的形态。

        三件额外的事，顺序不能换：

        1. **注入快照重读一次**（`self._injected = None`）：它绑定的是"这一轮"，而这一趟
           就是一次新的读数，缓存上一次的会让页面显示上一轮的引用。
        2. **先读、后核来源文件**：观察集只能来自刚读到的行（没有行就没有可核的东西，
           于是零帧）。
        3. **核完若真标记了，再读一次**：`review`/`revision` 是服务端写的，页面不自算。
           只重读一次（不在这一趟里再核），所以不会来回震荡。

        这半页是**同步**版（GUI 线程上开页、点重试用）。要在工作线程读的调用方用
        :meth:`read` 拿那份读数、再回 GUI 线程 :meth:`apply_reading`——两半是同一次读，
        拆开只为了"读"不在 GUI 线程上跑（`on_schedule_receipt` 就是那么用的）。
        """
        self._sync_turn()
        self.apply_reading(self.read())
        return self

    def read(self):
        """读一趟，**什么都不改**：两段 query + 来源文件核对（必要时再读一次）。

        返回值可以直接搬去另一个线程，交给 :meth:`apply_reading`。所以这里只许读：
        行、游标、说明、`described` 全在返回值里，页面自己的状态一个字节都不动。
        """
        problem, snapshot = self._read_facts(None)
        if problem or snapshot is None:
            return (problem, None, None)
        observed = self._observe_recorded(snapshot)
        if int(getattr(observed, "marked", 0) or 0) > 0:
            *_, described = snapshot
            problem, snapshot = self._read_facts(described)
            if problem or snapshot is None:
                return (problem, None, observed)
        return (problem, snapshot, observed)

    def apply_reading(self, reading, *, injected=_UNSET) -> None:
        """把一份 :meth:`read` 的读数落到页面上（GUI 线程：换行、换游标、失效注入快照）。

        `_read_generation` 在**落地**时加一：它判的是"页面上的读数已经换了一份"，
        在飞的事实刷新据此丢掉自己的旧读数。`injected` 显式给出后台一并读到的
        注入快照时直接落缓存，避免 GUI 线程再同步读一次 SQLite。
        """
        self._read_generation += 1
        self._injected = None if injected is _UNSET else injected
        problem, snapshot, observed = reading
        self._observe = observed
        self._apply_facts((problem, snapshot))

    def _read_facts(self, described):
        from ..chat.memory_client import HarnessMemoryService, MemoryServiceError

        service = HarnessMemoryService(self._connection)
        rows: list[MemoryRow] = []
        feeds: list[_Feed] = []
        try:
            user_page = service.query(scope="user", limit=self._limit, include_archived=True)
        except MemoryServiceError as error:
            return settings_copy.MEMORY_PROBLEM.format(原因=error), None
        except Exception as error:  # noqa: BLE001 - transport failures are not empty results
            return settings_copy.MEMORY_PROBLEM.format(原因=f"{type(error).__name__}: {error}"), None
        workspace_note = ""
        rows.extend(self._rows_of(user_page, scope="user"))
        scopes = set(user_page.scopes or ())
        feeds.append(_Feed(scope="user", cursor=user_page.next_cursor,
                           truncated=int(user_page.truncated or 0)))

        described = described if described is not None else self._describe_workspace()
        workspace_id = self._workspace_id or described[0]
        if workspace_id:
            try:
                workspace_page = service.query(
                    scope="workspace", workspace_id=workspace_id, limit=self._limit,
                    include_archived=True)
            except MemoryServiceError as error:
                workspace_note = f"这个工作区里的记忆读不到：{error}"
            else:
                rows.extend(self._rows_of(workspace_page, scope="workspace"))
                scopes.update(workspace_page.scopes or ())
                feeds.append(_Feed(scope="workspace", scope_id=workspace_id,
                                   cursor=workspace_page.next_cursor,
                                   truncated=int(workspace_page.truncated or 0)))
                workspace_note = ""
        else:
            workspace_note = (
                "这个工作区里的记忆没有列出来：这条连接还没有报出它注册的工作区 id"
                "（`runtime.describe.workspaceId` 没报出来；报出来之后这一段就会列在这里）。"
            )

        return "", (rows, feeds, scopes, workspace_note, described)

    def _apply_facts(self, reading):
        self._problem, snapshot = reading
        self._loaded = True
        if snapshot is None:
            return
        rows, feeds, scopes, self._workspace_note, self._described = snapshot
        self._more_problem = ""
        self._rows = rows
        self._feeds = feeds
        self._scopes = tuple(scope for scope in ("user", "workspace") if scope in scopes)
        self._loaded = True
        # 回读到服务端那一份已经等于用户改的那一版：那一版不再是"还没写成"（别让它
        # 永远盖住库里的真话）。
        for row in rows:
            if self._drafts.get(row.id) == row.text:
                self._drafts.pop(row.id, None)

    # ---------------------------------------------------------------- 来源文件核对（M3）
    def _observe_recorded(self, reading):
        """核一遍**已记录**的来源文件（零帧当且仅当没有一条带 `sourcePath` 的行）。

        观察集与工作区 id 都取自**这一趟读数**（`reading`），不读页面状态——所以它能在
        工作线程里跑，和 `read()` 是同一半页。「加载更多」读到的更早那几页不在**这一趟**
        的核对范围里（它们是下一页的事，下一次开页会一起核）——这样一次开页最多一次写，
        而且核的是"这一屏真的看得到的东西"。
        """
        from ..chat.memory_client import HarnessMemoryService
        from ..chat.memory_observe import observe_recorded_sources

        rows, _feeds, _scopes, _note, described = reading
        workspace_id, described_root = described
        root = self._workspace_root or described_root
        candidates = [
            row for row in rows
            if row.scope == "workspace" and str(row.source_path or "").strip()
        ]
        if not candidates:
            return None
        return observe_recorded_sources(
            HarnessMemoryService(self._connection),
            candidates,
            workspace_root=root,
            workspace_id=self._workspace_id or workspace_id,
            now=self._now(),
        )

    def observe_report(self):
        """这一趟的来源核对结果（`None` = 没有可核的行，一个字都没发）。"""
        return self._observe

    def observe_summary(self) -> str:
        """来源核对那一句人话（空串 = 没有要说的）。"""
        report = self._observe
        return report.summary() if report is not None else ""

    # ---------------------------------------------------------------- 这一轮注入了哪几条（M2）
    def set_turn_context(self, session_id: Any = "", turn_id: Any = "") -> None:
        """**没有归属来源时**的显式入口（自测面、headless）。

        产品里这一页的回合来自 `turn_source`（同一面板的 lane），所以有 source 时这里
        设的值会在下一次画时被 source 的真话覆盖——那是刻意的：页面只认自己那一侧的
        事实，不认谁塞进来的一个 id。
        """
        self._turn = TurnContext.of(session_id, turn_id)
        self._injected = None

    def turn_context(self) -> TurnContext:
        """这一页**自己那一侧**的当前回合（每次画都同步一次；只读内存，不查库）。"""
        return self._sync_turn()

    def _sync_turn(self) -> TurnContext:
        """把本页的回合上下文对齐到归属方；**只失效本页**的注入快照。

        三件事，缺一件就会回到"串窗口"那三个 bug：

        * 只有**本页**（`self._turn_source` 那一侧）能改本页的上下文——同一个 store 的
          另一个窗口碰不到这里；
        * 上下文没变（含 `finished`）⇒ 一个字节都不动（`_injected` 保留，不白读库）；
        * 变了 ⇒ 只清 `_injected`（下一次 `describe()` 才读），身份在这里换掉。
        """
        if self._turn_source is None:
            return self._turn
        context = _resolve_turn_source(self._turn_source)
        if context != self._turn:
            self._turn = context
            self._injected = None
        return self._turn

    def store_root(self) -> str:
        """store 根：显式给的 → 连接自己报的（`hello.instance_facts.storeRoot`）→ 空。"""
        return self._store_root or store_root_of(self._connection)

    def page_identity(self, context: TurnContext | None = None) -> tuple:
        """这一页此刻的**角色/作用域身份**（代次校验的另一半）。

        迟到的后台结果只有身份与当前页一致才允许落地：会话/回合换人（角色/会话上下文）、
        工作区身份或显式 scope、store 根、当前作用域集合、连接上的角色标识任一不同，
        旧回音都丢掉。这里只读内存，不查库、不发 RPC。
        """
        if context is None:
            context = self._sync_turn()
        described = self._described
        workspace_id = self._workspace_id or (described[0] if described else "")
        workspace_root = self._workspace_root or (described[1] if described else "")
        role_bits = []
        connection = self._connection
        for attr in ("character_id", "character", "role_id", "persona_id", "profile_id"):
            value = getattr(connection, attr, "")
            if isinstance(value, (str, int)) and str(value):
                role_bits.append(f"{attr}={value}")
        return (
            str(context.session_id),
            str(context.turn_id),
            bool(context.finished),
            workspace_id,
            workspace_root,
            self._workspace_id,
            self._store_root,
            tuple(self._scopes),
            tuple(role_bits),
        )

    def cached_injected(self) -> InjectedRefs | None:
        """已缓存的注入快照（不读库；上下文变了缓存会被 `_sync_turn` 清掉）。"""
        self._sync_turn()
        return self._injected

    def injected(self) -> InjectedRefs:
        """这一轮的注入快照（一次开页读一遍；上下文变了或终态到了才重读）。"""
        self._sync_turn()
        if self._injected is None:
            self._injected = read_injected(
                self.store_root(),
                session_id=self._turn.session_id,
                turn_id=self._turn.turn_id,
            )
        return self._injected

    def injection_text(self) -> str:
        """「本轮注入了哪几条」那一句（读不到时就是降级的原因）。"""
        return self.injected().describe()

    def turn_note(self, row: MemoryRow) -> str:
        """某一行在"本轮注入"这件事上的说明（空串 = 本轮没给它）。"""
        return self.injected().row_note(row.id, row.revision)

    def unlisted_text(self) -> str:
        """本轮用过、但不在这一页读数里的那些引用（只给引用，不冒充正文）。"""
        injected = self.injected()
        if not injected.found:
            return ""
        missing = injected.unlisted(row.id for row in self._rows)
        if not missing:
            return ""
        shown = "、".join(ref.raw or f"{ref.entry_id}@{ref.revision}" for ref in missing[:8])
        more = "" if len(missing) <= 8 else f" 等 {len(missing)} 条"
        return (f"本轮还用过 {len(missing)} 条不在这一页读数里的记忆：{shown}{more}。"
                "这里只给当时的版本引用——审计里没有正文，不拿现在的正文冒充那一版。")

    def _described_workspace(self) -> tuple[str, str]:
        """服务端自己报的 `(workspaceId, workspaceRoot)`；报不出就是两个空串（不猜）。"""
        if self._described is None:
            self._described = self._describe_workspace()
        return self._described

    def _describe_workspace(self) -> tuple[str, str]:
        return describe_connection(self._connection)

    @staticmethod
    def _rows_of(page, scope: str | None = None) -> list[MemoryRow]:
        """把服务端一行翻成展示行；只认这一页读的 user / workspace 两段。

        服务端（或替身）若把 persona / session 行混进同一条答复，这一层不展示：
        角色私事与单次会话事实不进总表，跨角色数据不混。
        """
        rows: list[MemoryRow] = []
        for entry in page.entries:
            entry_scope = str(getattr(entry, "scope", "") or "")
            if entry_scope not in ("user", "workspace"):
                continue
            if scope is not None and entry_scope != scope:
                continue
            rows.append(MemoryRow(
                id=entry.id,
                text=entry.text,
                scope=entry.scope,
                scope_id=entry.scope_id,
                kind=entry.kind,
                origin=entry.origin,
                status=entry.status,
                review=entry.review,
                revision=entry.revision,
                observed_at=entry.observed_at,
                pinned=entry.pinned,
                conflict_group_id=entry.conflict_group_id,
                retain_until=entry.retain_until,
                source_path=getattr(entry, "source_path", ""),
                source_digest=getattr(entry, "source_digest", ""),
                review_reason=getattr(entry, "review_reason", ""),
                source_refs=tuple(entry.source_refs),
            ))
        return rows

    # ---------------------------------------------------------------- 写（用户纠错）
    @staticmethod
    def readonly_reason(row: MemoryRow) -> str:
        """为什么这一行只读（`""` = 可以改）。两条判据，都是**判不准就只读**。"""
        if row.status == STATUS_DELETED:
            return "这条记忆已经彻底删除，正文没了（只剩一条墓碑），没有可恢复的东西"
        if row.origin not in LOCAL_ORIGINS:
            return (f"这条记忆来自外部来源（{row.origin or '来源不明'}），"
                    "这一页只读：不替外部写进来的行做删除或恢复")
        return ""

    @classmethod
    def action_for(cls, row: MemoryRow) -> str:
        """这一行该给哪个动作（`""` = 不给动作，只读）。"""
        if cls.readonly_reason(row):
            return ""
        return OP_RESTORE if row.in_recycle else OP_FORGET

    def apply(self, row: MemoryRow, operation: str) -> bool:
        """发一次修改，然后**重新读一遍真实状态**（不乐观涂改；失败也照实读）。

        回执只说明"服务端收下了"，真正的状态是库里那一行——所以成功和失败都走一次回读。
        """
        if operation not in ACTION_LABELS:
            raise ValueError(f"记忆页不发 {operation!r} 这种修改")
        reason = self.readonly_reason(row)
        if reason:
            self._action = f"没有改动：{reason}。"
            return False
        outcome = execute_apply(self, row, operation, clock=self._undo.now)
        return self._commit_apply(outcome)

    def _commit_apply(self, outcome: ApplyOutcome) -> bool:
        """把一次修改的结局落到页面状态（GUI/同步共用）。"""
        self._action = outcome.action
        if outcome.undo_action == "arm":
            # 10 秒的反悔从**服务端答复 applied 的那一刻**起算（中间那次往返不算用户头上）。
            self._undo.arm(outcome.row_id, text=outcome.row_text, now=outcome.applied_at)
        elif outcome.undo_action == "clear_if_same":
            pending = self._undo.pending()
            if pending is not None and pending.entry_id == outcome.row_id:
                # 用户在那一行自己点了「恢复」：反悔行没有存在的理由了。
                self._undo.clear()
        if outcome.reading is not None:
            if outcome.injected_set:
                self.apply_reading(outcome.reading, injected=outcome.injected)
            else:
                self.apply_reading(outcome.reading)
        return outcome.accepted

    # ---------------------------------------------------------------- 撤销（删掉之后 10 秒）
    def pending_undo(self):
        """还撤得回来的那一次删除（`None` = 没有，或 10 秒已经过去）。"""
        return self._undo.pending()

    def undo_message(self) -> str:
        """反悔那一行现在该显示的**说明**（不含右边那枚按钮的字；空串 = 不显示反悔行）。"""
        return self._undo.message()

    def tick_undo(self) -> bool:
        """过一拍：时间到就把反悔行换成"去哪儿找回"（返回**是否还撤得回来**）。"""
        if self._undo.armed():
            return True
        self._undo.expire()
        return False

    def expire_undo(self, reason: str = REASON_TIMEOUT) -> str:
        """撤销机会收掉（页面被切走时由控件壳叫这一下），并把去处写成一句人话。"""
        return self._undo.expire(reason=reason)

    def undo_delete(self) -> bool:
        """撤销最近那次删除：走 `restore`（**同一个写口**，不是第二套）并照常回读。

        三条"不许假装"：没有待撤销项（超时了）→ 说清已经过期、一条帧都不发；那一行已经
        不在这一页的读数里（被别处删了）→ 说清读不到；`restore` 没写成 → 用 `apply` 那句
        带原因的失败说明，绝不写成"已撤销"。
        """
        pending = self._undo.pending()
        if pending is None:
            self._undo.expire()
            return False
        row = next((item for item in self._rows if item.id == pending.entry_id), None)
        outcome = execute_undo(self, pending.entry_id, row, clock=self._undo.now)
        return self._commit_undo(outcome)

    def _commit_undo(self, outcome: UndoOutcome) -> bool:
        """把一次撤销的结局落到页面状态（GUI/同步共用）。"""
        if outcome.action_set:
            self._action = outcome.action
        if outcome.reading is not None:
            if outcome.injected_set:
                self.apply_reading(outcome.reading, injected=outcome.injected)
            else:
                self.apply_reading(outcome.reading)
        if outcome.undo_action == "settle":
            self._undo.settle(ok=outcome.accepted, detail=outcome.detail)
        elif outcome.undo_action == "note":
            self._undo.note(outcome.note)
        return outcome.accepted

    @staticmethod
    def _refusal_text(reply) -> str:
        """服务端没写成时的那一句：原因照实说，不降级成一句"没成功"。"""
        return refusal_text(reply)

    def action_message(self) -> str:
        """上一次删除/恢复的结果（空串 = 这一趟还没动过）。失败的原因也在这里。"""
        return self._action

    # ---------------------------------------------------------------- 视图
    def rows(self) -> list[MemoryRow]:
        return list(self._rows)

    def problem(self) -> str:
        return self._problem

    def load_more_problem(self) -> str:
        return self._more_problem

    def workspace_note(self) -> str:
        return self._workspace_note

    def loaded(self) -> bool:
        return self._loaded

    def truncated(self) -> int:
        """还有多少条更早的**没有显示**（服务端各段自己报的被裁条数，加起来）。"""
        return sum(feed.truncated for feed in self._feeds)

    def scopes(self) -> tuple[str, ...]:
        return self._scopes

    def describe(self) -> str:
        """这一页顶上那一行字：有记忆说清楚它是谁的、在哪儿；读不到就只说实话。"""
        if self._problem:
            return self._problem
        if not self._rows:
            text = (
                "跨项目（个人）的记忆还没有；记忆由你自己说出口的话、工具观察产生，"
                "或者用上面那一行「记住」写进来。这一页让你看见记过什么、改掉与删掉记错的。"
            )
        else:
            covered = "跨项目" if self._workspace_note else "跨项目 + 这个工作区"
            recycled = sum(1 for row in self._rows if row.in_recycle)
            parts = [f"这里列出 {len(self._rows)} 条记忆（{covered}）"]
            if self._scopes:
                parts.append("作用域：" + "、".join(
                    SCOPE_LABELS.get(scope, scope) for scope in self._scopes))
            if recycled:
                parts.append(f"其中 {recycled} 条在回收站（已删除，可以恢复）")
            stale = sum(1 for row in self._rows if row.needs_review)
            if stale:
                parts.append(f"其中 {stale} 条待复核（它记的来源文件与记录时不同，正文没有改）")
            left = self.truncated()
            if left:
                parts.append(f"另有 {left} 条更早的没有显示（{self._more_hint()}）")
            parts.append("来源与观察时间逐条列着；记忆不能当授权用；"
                         "双击「记忆」那一格能就地改")
            text = "；".join(parts) + "。"
        if self._query:
            text = f"{text}{self._search_sentence()}"
        if self._workspace_note:
            text = f"{text}{self._workspace_note}"
        if self._more_problem:
            text = f"{text}{self._more_problem}"
        observed = self.observe_summary()
        if observed:
            text = f"{text}{observed}"
        text = f"{text}{self.injection_text()}"
        unlisted = self.unlisted_text()
        if unlisted:
            text = f"{text}{unlisted}"
        return text

    def _more_hint(self) -> str:
        """还剩下的那些怎么才看得到——三种情形各说各的，不留一句按了没用的指引。"""
        if self.can_load_more():
            return "点「加载更多」再读一批"
        if self.has_cursor():
            return f"一次开页最多读 {LIMIT_CEILING} 条，已经到顶"
        return "这一份服务端没有给出继续往下读的位置"

    def _search_sentence(self) -> str:
        """搜索那一段说明：**搜了多大范围**、命中几条、更早的要不要加载。

        这一句是这一页"不许假装全库搜"的落点：命中的是本地这批行，所以范围必须写出来，
        并且把"还有更早的没加载"讲成一句用户能照着做的话（点「加载更多」）。
        """
        matched = len(self.filtered_rows())
        sentence = (f"按正文过滤「{self._query}」：这批已加载的 {len(self._rows)} 条里命中 "
                    f"{matched} 条（只在已加载的这批里搜，不是全库搜索")
        left = self.truncated()
        if left:
            sentence += (f"；还有 {left} 条更早的没有加载，它们不在这 "
                         f"{len(self._rows)} 条里——点「加载更多」再读一批才搜得到")
        return sentence + "）。"


# ---------------------------------------------------------------------------
# 回合上下文：**按页归属拉取**（没有进程级那一格，也没有广播）
# ---------------------------------------------------------------------------


def _resolve_turn_source(source: Any) -> TurnContext:
    """`turn_source` → 这一刻的回合上下文（取不到就是空上下文，**不猜**）。

    `source` 有两种合法形状（与 `ai_settings_entry.attest_identity_source` 同一手法）：

    * 有 `turn_context()` 的对象（测试替身；或装配时 lane 已经在了）；
    * 一个 callable，**每次问才取**——面板的 `_harness_lane` 是懒建的槽，装配那一刻它
      可能还是 `None`，读一次存下来就等于把"还没接线"记成事实。

    抛异常 / 返回 None / 返回的不是 `TurnContext`，一律按"没有上下文"处理：页面照实说
    "还没有可核对的位置"，绝不拿最近一条审计或别的窗口的回合顶替。
    """
    if source is None:
        return TurnContext()
    try:
        target = source() if callable(source) and not hasattr(source, "turn_context") else source
        getter = getattr(target, "turn_context", None)
        value = getter() if callable(getter) else None
    except Exception:  # noqa: BLE001 - 拿不到就是没有；异常不许变成"猜到的回合"
        return TurnContext()
    return value if isinstance(value, TurnContext) else TurnContext()


# ---------------------------------------------------------------------------
# Qt 外壳（无判据）
# ---------------------------------------------------------------------------


def _qtimer():
    """反悔行那一拍用的定时器（只在有待撤销项时跑）。"""
    from PySide6.QtCore import QTimer

    return QTimer


def _reveal_in_scroll_areas(widget):
    """把获得焦点的控件滚进它所在的每一个可见滚动视口（含嵌套滚动区）。"""
    from PySide6.QtCore import QPoint, QRect, QTimer
    from PySide6.QtWidgets import QScrollArea

    def reveal():
        try:
            node = widget.parentWidget()
            while node is not None:
                if isinstance(node, QScrollArea) and node.isVisible():
                    viewport = node.viewport()
                    bounds = QRect(widget.mapTo(viewport, QPoint(0, 0)), widget.size())
                    if not viewport.rect().contains(bounds):
                        node.ensureWidgetVisible(widget, 0, 8)
                node = node.parentWidget()
        except RuntimeError:
            return

    reveal()
    QTimer.singleShot(0, widget, reveal)


def _search_escape_filter():
    """搜索框里按 Esc：有筛选词就清空并留在搜索框（无结果时一键返回列表）。"""
    from PySide6.QtCore import QEvent, QObject, Qt

    class SearchEscapeFilter(QObject):
        def eventFilter(self, watched, event):  # noqa: N802 - Qt API
            if (event.type() == QEvent.Type.KeyPress
                    and event.key() == Qt.Key.Key_Escape
                    and getattr(watched, "text", lambda: "")()):
                watched.clear()
                return True
            return False

    return SearchEscapeFilter()


#: 反悔行多久看一次表（毫秒）。它不是"还剩几秒"的粒度（那个数由判据层按 deadline 算），
#: 只是"页面被切走"与"时间到了"被发现得有多快——250ms 里用户看不出延迟。
UNDO_TICK_MS = 250


def _receipt_bridge(parent, callback):
    """调度器信号在这一页的接收端：挂在页面控件上，页面销毁时随父对象一起断。

    记忆页的控件壳不是 `QObject`（判据与画法分开），所以不能把服务端的信号直接 `connect`
    到它的方法上——信号会比页面活得久（服务端住在 AppShell 里），那样一页关掉了还在被叫。
    """
    from PySide6.QtCore import QObject, Signal

    class ReceiptRelay(QObject):
        arrived = Signal()

        def __init__(self, host):
            super().__init__(host)
            self._callback = callback
            self.arrived.connect(self.deliver)

        def deliver(self):
            self._callback()

    return ReceiptRelay(parent)


def _read_audit_for(page: "MemoryPage", context: TurnContext):
    """后台读这一轮的注入快照（GUI 线程不碰 SQLite）。"""
    return read_injected(
        page.store_root(), session_id=context.session_id, turn_id=context.turn_id)


def _run_memory_job(work, ticket, port, what: str) -> None:
    """记忆页后台任务：只算数据、投回 GUI（不持有任何控件）。"""
    result = None
    error = ""
    try:
        result = work()
    except Exception as failure:  # noqa: BLE001 - 失败原因必须回显，不许静默
        error = f"{type(failure).__name__}: {failure}"
        log.warning("记忆页后台任务失败（%s）：%s", what, error)
    from . import offthread

    offthread.deliver(port, (ticket, result, error), what=what)


def observe_schedule_receipts(widget, config) -> None:
    """把调度器那一个**已经存在**的「回执已变更」接到这一页（幂等；没有调度器就什么都不做）。

    调度器默认是关的（开关在任务面板里），所以"页面先建好、调度器后起来"是常态：
    页面每次重读之前都再对一次源（`MemoryWidget.reload` → `_observe_receipts`），晚起的
    调度器也能补接。这里不新增事件源、也不新增轮询器。
    """
    if config is None:
        return
    from ..services.scheduler import assembly_for

    assembly = assembly_for(config)
    service = getattr(assembly, "scheduler_service", None) if assembly is not None else None
    if service is not None:
        widget.bind_schedule_receipts(service)


class MemoryWidget:
    """记忆页的控件壳：三组（`记忆` / `记一条` / `已删除 N 条`）。

    判据一个字都不在这里：能不能改、该给哪个动作、失败说什么、**搜索搜了多大范围**、
    **撤销还剩几秒**全在 `MemoryPage`（措辞与 10 秒窗口在 `memory_undo.py`）。这一层只把
    按钮画出来、按下时转给判据层，然后把**判据层回读到的状态**重画一遍。

    规格 §1.4 / §4.3 定的三件事在这里落地：

    * 页首那句跨组说明（`MEMORY_SCOPE_NOTE`）不占组——它是"这一页与对话框读的是同一份"的
      唯一说明，放进任何一组都会变成"记忆组的一条规则"；
    * 读不到时组 1 顶上多一行 `记忆这会儿读不到：{原因}` + 一枚 `重试`（接 `reload()`），
      并补一句"这里不读旧版 memory.json"；**列表保留上一批行**、空态闭嘴：读不到 ≠ 没有；
    * `本轮记忆` 收进一行折叠里（审计不该占首屏）：行上是那一句摘要，折叠区里是全文。

    定时任务写进来的那条事实（`pet/scheduler/harness_memory_action.py`）是**真的写进了库**，
    缺的只是这一页什么时候再读一次：调度器早就有 `receipt_status_changed`，这里把它接上
    （`bind_schedule_receipts`）——**看得见才重读，而且那次读跑在工作线程上**
    （`on_schedule_receipt` → `MemoryPage.read()` → 投递回 GUI 线程 `apply_reading()`），
    看不见什么都不做（切回来时 `settings_host` 本来就会读一次）。没有第二个事件源，
    也没有轮询器。

    开页 / 重读 / 加载更多 / 新增 / 修改 / 删除 / 恢复 / 撤销都走同一个后台投递
    （`offthread.ResultPort` + `_dispatch`）：GUI 线程只做本地判据与重画；worker 只拿纯
    数据与投递句柄，迟到结果按**页面代次 + 角色/作用域身份**（`MemoryPage.page_identity`）
    丢弃；操作进行中在 `note` 上给出可见 pending，失败原因照旧显式落到页面上。
    """

    def __init__(self, page: MemoryPage, parent=None, *, config=None):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

        from .memory_list import MemoryList
        from .settings_rows import SettingsGroup, SettingsPage, SettingsRow, settings_scroll
        from .settings_sections import disclosure
        from .settings_visual import SettingsCombo, SettingsLineEdit, column, field

        self.page = page
        #: 选中的记忆行（按 entry id 跟着行走：重画、换列表、移入/恢复都不丢）。
        self._selected_entry_id = ""
        #: 撤销后要把焦点还到那条恢复的行上（按钮收起后不留一个悬空焦点）。
        self._focus_after_undo = ""
        #: 重画期间旧行销毁会触发一次瞬时焦点迁移，那不是用户选行，不参与选中。
        self._refreshing = False
        #: 找调度器用的配置（`observe_schedule_receipts` 只读它）；None = 这一页不接信号
        #: （没有调度器的构建、以及只测列表的用例）。
        self._receipt_config = config
        #: 已经接上的那个调度器服务（幂等：同一个源只接一次）。
        self._receipts_source = None
        self._receipt_relay = None
        #: 一次「定时回执 → 重读这一页」在飞 / 又攒了一次（回执不讲频率：连来两次只读一趟，
        #: 但**不丢**第二次——它可能带着一条新写的行）。
        self._receipt_read_busy = False
        self._receipt_read_pending = False
        #: 这一页的滚动容器：与另外三页同一个（`settings_rows.settings_scroll`）。
        #: `widget` 是**页签里那一块**（`ai_settings` 的 extra_pages 循环按这个属性取名），
        #: 所以它是滚动区本身；正文 `page_view` 直接当它的页面控件（视口宽 = 页面宽）。
        self.widget = settings_scroll(parent, name="ai-settings-page-memory")

        # ---- 后台任务（统一一个投递口；worker 只拿纯数据 + 投递句柄） ----------
        from . import offthread

        self._port_host = offthread.ResultPort(self.widget)
        self._port_host.posted.connect(self._on_job_posted, Qt.ConnectionType.QueuedConnection)
        self._job_seq = 0
        self._generation = 0
        self._write_serial = 0
        self._write_busy = False
        #: 写忙期间提交的行内编辑：捕获作用域/基线版本/同行前驱票据后排队；只有本队列
        #: 同一行前驱 committed 才推进版本，之后仍走 `_start_write` 同一个写口提交。
        self._revise_queue = ReviseQueue()
        #: 写忙窗口里其他写控件被拒绝时的可见原因（随本次写结束清掉）。
        self._write_notice = ""
        #: 排队项因外部改版/前驱失败停下时的可见说明（下一次用户行内修改时清掉）。
        self._queue_notice = ""
        #: 重开恢复草稿的可见说明：已恢复几条 / 哪些因作用域或只读暂未恢复但仍留在磁盘。
        self._recovery_notice = ""
        #: 本地草稿版本（按 entry 递增）：旧回执的草稿快照不许覆盖更新的本地编辑。
        self._draft_token_seq = 0
        self._draft_tokens: dict[str, int] = {}
        self._active_draft_tokens: dict[str, int] = {}
        self._draft_store = ReviseDraftStore(
            draft_store_path(config, page.store_root()))
        self._recovered_drafts: dict[str, PersistedDraft] = self._draft_store.load()
        self._load_more_busy = False
        self._inflight: set[int] = set()
        self._pending: dict[int, str] = {}
        self._read_jobs: set[int] = set()
        self._audit_job = None
        self._fact_read_busy = False
        self._fact_read_pending = False

        # ---- 范围说明：**并入「记住范围」那一行**（2026-11-22 设计 §2） ----------
        # 改前它是页首一段独立的长句（不属于任何组、也没有控件）：读者看完才知道它说的
        # 是哪一件事。现在它是「记住范围」那一行的说明——同一个位置问"记住的这条会留在
        # 哪"，答案就在控件旁边。两个关键词（「普通 AI 对话」「角色的私事」）有既有用例
        # 按词断言，所以这句话的正文一个字都没改。

        # ---- 组 1「记忆」 ----------------------------------------------------
        self.problem_label = QLabel()
        self.problem_label.setObjectName("ai-settings-memory-problem")
        self.problem_label.setWordWrap(True)
        self.retry_button = QPushButton(settings_copy.MEMORY_RETRY)
        self.retry_button.setObjectName("ai-settings-memory-retry")
        self.retry_button.setAutoDefault(False)
        self.retry_button.clicked.connect(self._on_retry)
        self.problem_row = QWidget()
        problem_layout = QHBoxLayout(self.problem_row)
        problem_layout.setContentsMargins(0, 0, 0, 0)
        problem_layout.setSpacing(8)
        problem_layout.addWidget(self.problem_label, 1)
        problem_layout.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignTop)
        self.problem_row.hide()

        #: 搜索框：**只在已加载的这批行里**按正文过滤（判据层那一句说明写清了范围）。
        self.search = SettingsLineEdit()
        self.search.setObjectName("ai-settings-memory-search")
        self.search.setPlaceholderText(settings_copy.MEMORY_SEARCH)
        self.search.setToolTip("在当前已加载的记忆里按正文筛选；更早的内容可先点「加载更多」")
        self.search.setClearButtonEnabled(True)
        self._search_escape = _search_escape_filter()
        self.search.installEventFilter(self._search_escape)
        self.search.textChanged.connect(self._on_search)

        #: 列表：一行一个 widget（`memory_list`），没有表头、没有网格线。
        self.rows_list = MemoryList(page, name="ai-settings-memory-list")
        self.rows_list.action_requested.connect(self._act)
        self.rows_list.revise_requested.connect(self._revise)
        self.rows_list.selection_changed.connect(self._on_live_selection)

        #: 空态一句灰字（**只在读得到、又真的一条都没有时**出现）。
        self.empty_label = QLabel(
            f"{settings_copy.MEMORY_EMPTY}。{settings_copy.MEMORY_EMPTY_HINT}")
        self.empty_label.setObjectName("assistant-settings-help")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()

        #: 加载更多：跟着每段作用域**自己的**游标（服务端 `nextCursor`）各往前一页并追加。
        #: 没有下一页 / 到顶时整枚按钮收起来，不留一个按了没用的钮。
        self.more = QPushButton(settings_copy.MEMORY_LOAD_MORE)
        self.more.setObjectName("ai-settings-memory-more")
        self.more.setAutoDefault(False)
        self.more.clicked.connect(self._on_load_more)

        #: 删除之后那 10 秒的反悔行：**页内一条**（不是弹窗），右边跟着那枚「撤销」。
        undo_row = QHBoxLayout()
        undo_row.setContentsMargins(0, 0, 0, 0)
        undo_row.setSpacing(8)
        self.undo_bar = QLabel()
        self.undo_bar.setObjectName("ai-settings-memory-undo")
        self.undo_bar.setWordWrap(True)
        undo_row.addWidget(self.undo_bar, 1)
        self.undo_button = QPushButton("撤销")
        self.undo_button.setObjectName("ai-settings-memory-undo-button")
        self.undo_button.setAutoDefault(False)
        self.undo_button.clicked.connect(self._on_undo)
        undo_row.addWidget(self.undo_button)

        #: 上一次删除/恢复（或再读一批）的结果：成功要说，**失败的原因更要看得见**。
        #: 读不到服务那一句在组 1 顶上另一行（`problem_label`），这里不重复。
        self.note = QLabel()
        self.note.setObjectName("ai-settings-memory-action-note")
        self.note.setWordWrap(True)
        self.note.hide()

        #: 「本轮记忆」：行上是摘要（`turn_audit` 就是那一行自己的说明 label，既有用例按
        #: 这个属性名读 text/toolTip/可见性），折叠区里是全文与"不在读数里"的那几条。
        self.turn_detail = QLabel()
        self.turn_detail.setObjectName("ai-settings-memory-turn-detail")
        self.turn_detail.setWordWrap(True)
        self.turn_row = SettingsRow(
            settings_copy.MEMORY_TURN_NOTES, "", detail=self.turn_detail)
        self.turn_row.setObjectName("ai-settings-memory-turn-row")
        self.turn_audit = self.turn_row.desc_label
        self.turn_row.hide()

        list_body = QWidget()
        list_layout = column(list_body, spacing=8)
        list_layout.addWidget(self.problem_row)
        list_layout.addWidget(self.search)
        list_layout.addWidget(self.rows_list)
        list_layout.addWidget(self.empty_label)
        list_layout.addWidget(self.more)
        list_layout.addLayout(undo_row)
        list_layout.addWidget(self.note)
        list_layout.addWidget(self.turn_row)
        self.list_group = SettingsGroup(settings_copy.MEMORY_GROUP_LIST, (list_body,))

        # ---- 组 2「记一条」 --------------------------------------------------
        self.new_text = SettingsLineEdit()
        self.new_text.setObjectName("ai-settings-memory-new-text")
        self.new_text.setPlaceholderText(
            settings_copy.MEMORY_ADD_PLACEHOLDER.replace("N", str(MAX_TEXT_CHARS)))
        self.new_text.setClearButtonEnabled(True)
        self.new_text.returnPressed.connect(self._on_remember)
        self.new_kind = SettingsCombo()
        self.new_kind.setObjectName("ai-settings-memory-new-kind")
        #: 用户有没有**亲手**选过类型（P2 附项 A-3）：没选过就按正文自动归类，
        #: 选过之后再不插手——自动归类只是省事，不是抢方向盘。判据是"下拉真的变了"，
        #: 而页面自己的自动回填走 `blockSignals`，所以不会把自己当成用户选择。
        self._kind_touched = False
        for name, label in KIND_LABELS.items():
            self.new_kind.addItem(label, name)
        self.new_kind.activated.connect(lambda _index: self._mark_kind_touched())
        self.new_kind.currentIndexChanged.connect(lambda _index: self._mark_kind_touched())
        self.new_text.textChanged.connect(self._sync_inferred_kind)
        self.new_scope = SettingsCombo()
        self.new_scope.setObjectName("ai-settings-memory-new-scope")
        self.remember = QPushButton(settings_copy.MEMORY_ADD_SUBMIT)
        self.remember.setObjectName("ai-settings-memory-remember")
        self.remember.setAutoDefault(False)
        self.remember.clicked.connect(self._on_remember)
        write_row = QWidget()
        write_layout = QHBoxLayout(write_row)
        write_layout.setContentsMargins(0, 0, 0, 0)
        write_layout.setSpacing(8)
        write_layout.addWidget(self.new_text, 1)
        write_layout.addWidget(self.remember)
        add_body = QWidget()
        add_layout = column(add_body, spacing=8)
        field(add_layout, "新记忆", write_row, buddy=self.new_text)
        option_content = QWidget()
        option_layout = column(option_content)
        # 两个字段都走标准 `SettingsRow`（标题 + 一句说明 + 右侧控件）：改前它们是
        # 老式 `field()`（标题左、控件右、没有说明），与四页其它行不是一套几何。
        self.kind_row = SettingsRow(
            settings_copy.MEMORY_KIND_TITLE, settings_copy.MEMORY_KIND_DESC,
            control=self.new_kind)
        self.scope_row = SettingsRow(
            settings_copy.MEMORY_SCOPE_TITLE, settings_copy.MEMORY_SCOPE_NOTE,
            control=self.new_scope)
        #: 范围那句仍是这一页的**读侧入口**（既有用例按词读它）：现在它是行内说明。
        self.scope_note = self.scope_row.desc_label
        option_layout.addWidget(self.kind_row)
        option_layout.addWidget(self.scope_row)
        self.options_button = disclosure(
            settings_copy.MEMORY_ADD_DETAIL, option_content, self.widget)
        self.options_button.setObjectName("ai-settings-memory-options")
        add_layout.addWidget(self.options_button)
        add_layout.addWidget(option_content)
        self.add_group = SettingsGroup(settings_copy.MEMORY_GROUP_ADD, (add_body,))

        # ---- 组 3「已删除 N 条」（N=0 时整组不出现） ------------------------
        self.trash_list = MemoryList(page, name="ai-settings-memory-trash-list")
        self.trash_list.action_requested.connect(self._act)
        self.trash_list.revise_requested.connect(self._revise)
        self.trash_list.selection_changed.connect(self._on_trash_selection)
        self.trash_group = SettingsGroup(
            settings_copy.MEMORY_GROUP_TRASH.replace("N", "0"), (),
            detail=self.trash_list)
        self.trash_group.setObjectName("ai-settings-memory-trash-group")
        if self.trash_group.disclosure is not None:
            from . import theme

            self.trash_group.disclosure.setStyleSheet(
                "QPushButton:focus {"
                f" border: 1px solid {theme.PRIMARY};"
                " border-radius: 4px;"
                " }")
        self.trash_group.hide()

        self.page_view = SettingsPage(
            (self.list_group, self.add_group, self.trash_group))
        # 历史名字 `ai-settings-memory-page` 落在**页面**这一层（qss 与六页样式基准都按它
        # 认这一页；`settings_scroll` 给的 `ai-settings-page-memory` 是外面那只容器）。
        self.page_view.setObjectName("ai-settings-memory-page")
        self.widget.setWidget(self.page_view)

        #: 反悔行的拍子：只在有待撤销项时跑（10 秒后自己停），窗口切走靠它察觉。
        self._undo_timer = _qtimer()(self.widget)
        self._undo_timer.setInterval(UNDO_TICK_MS)
        self._undo_timer.timeout.connect(self.tick_undo)
        #: 上膛那一刻页面是不是看得见（看不见就不该由"切页"来收掉它）。
        self._undo_visible = False
        self._observe_receipts()
        self.reload()

    # ------------------------------------------------------- 后台任务统一投递
    def pending_text(self) -> str:
        """当前操作进行中的那句提示（空串 = 没有 pending）。"""
        queued = len(self._revise_queue)
        if self._pending:
            text = list(self._pending.values())[-1]
        elif queued:
            text = "正在准备保存修改…"
        else:
            return ""
        if queued:
            text = f"{text}（另有 {queued} 条行内修改排队，稍后按顺序保存）"
        return text

    def is_busy(self) -> bool:
        """这一页还有后台任务在飞（读/写/加载更多/定时回执/事实刷新）。"""
        return bool(self._inflight)

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """推进事件循环直到所有后台任务落地（测试与收尾用）。"""
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if not self._inflight:
                if app is not None:
                    app.processEvents()
                if not self._inflight:
                    return True
            time.sleep(0.005)
        if app is not None:
            app.processEvents()
        return not self._inflight

    def _dispatch(self, kind: str, work, *, identity, meta=(), pending_text: str = "") -> int:
        self._job_seq += 1
        job_id = self._job_seq
        ticket = (job_id, kind, identity, tuple(meta))
        self._inflight.add(job_id)
        if pending_text:
            self._pending[job_id] = pending_text
        port = self._port_host.port()
        if port is None:
            log.info("记忆页后台任务（%s）没有投递口，结局会被丢弃", kind)
        threading.Thread(
            target=_run_memory_job,
            args=(work, ticket, port, f"记忆页 {kind}"),
            name="assistant-memory-page",
            daemon=True,
        ).start()
        return job_id

    def _identity_current(self, identity) -> bool:
        try:
            return self.page.page_identity() == identity
        except Exception:  # noqa: BLE001 - 身份核不准就按旧回音丢掉
            return False

    def _on_job_posted(self, payload) -> None:
        try:
            ticket, result, error = payload
            job_id, kind, identity, meta = ticket
        except Exception:  # noqa: BLE001 - 不认识的载荷丢掉并记录
            log.warning("记忆页收到不认识的后台结局：%r", payload)
            return
        self._inflight.discard(job_id)
        self._pending.pop(job_id, None)
        try:
            if kind == "reload":
                self._read_jobs.discard(job_id)
                self._handle_reload_job(result, error, identity, meta)
            elif kind == "receipt":
                self._handle_receipt_job(result, error, identity, meta)
            elif kind == "facts":
                self._handle_facts_job(result, error, identity, meta)
            elif kind == "audit":
                self._handle_audit_job(job_id, result, error, identity, meta)
            elif kind == "load_more":
                self._handle_load_more_job(result, error, identity, meta)
            elif kind == "apply":
                self._handle_apply_job(result, error, identity, meta)
            elif kind == "add":
                self._handle_add_job(result, error, identity, meta)
            elif kind == "revise":
                self._handle_revise_job(result, error, identity, meta)
            elif kind == "undo":
                self._handle_undo_job(result, error, identity, meta)
            else:
                log.warning("记忆页收到未知后台任务结局：%r", kind)
        finally:
            # 写收口后先把排队中的行内编辑按顺序接着提交，再同步提示显隐。
            self._drain_queued_revises()
            # 旧回音被代次/身份丢弃时不会走 refresh；任务退出仍要同步收掉 pending
            # 提示与空库提示显隐（行、选中与焦点一概不动）。
            self._sync_pending_visibility()

    def _sync_pending_visibility(self) -> None:
        """按当前 pending 与页面读数同步提示/空库显隐（不换行、不动焦点）。"""
        problem = self.page.problem()
        rows = self.page.filtered_rows()
        live = [row for row in rows if not row.in_recycle]
        deleted = [row for row in rows if row.in_recycle]
        before = (self.empty_label.isHidden(), self.note.isHidden(), self.note.text())
        self.empty_label.setVisible(
            not problem and not live and not deleted and not self._pending)
        message = (self.pending_text() or self.page.action_message()
                   or self.page.load_more_problem())
        parts = [message] if message else []
        if self._write_notice:
            parts.append(self._write_notice)
        if self._queue_notice:
            parts.append(self._queue_notice)
        if self._recovery_notice:
            parts.append(self._recovery_notice)
        message = " ".join(parts)
        self.note.setText(message)
        self.note.setVisible(bool(message))
        after = (self.empty_label.isHidden(), self.note.isHidden(), self.note.text())
        if after != before:
            from .settings_rows import sync_height

            if before[0] != after[0]:
                sync_height(self.empty_label)
            if before[1:] != after[1:]:
                sync_height(self.note)

    # ------------------------------------------------------- 读 / 定时回执 / 事实刷新
    def _start_read_job(self, kind: str, *, pending_text: str = "") -> int:
        page = self.page
        context = page.turn_context()
        identity = page.page_identity(context)
        self._generation += 1
        generation = self._generation

        def work():
            reading = page.read()
            audit = read_injected(
                page.store_root(), session_id=context.session_id, turn_id=context.turn_id)
            return reading, audit

        job_id = self._dispatch(
            kind, work, identity=identity, meta=(generation,), pending_text=pending_text)
        if kind == "reload":
            self._read_jobs.add(job_id)
        return job_id

    def _handle_reload_job(self, result, error: str, identity, meta) -> None:
        generation = meta[0]
        if generation != self._generation:
            return
        if not self._identity_current(identity):
            self.refresh()
            return
        if error or result is None:
            problem = settings_copy.MEMORY_PROBLEM.format(
                原因=error or "后台读记忆没有返回结果")
            self.page._apply_facts((problem, None))
            self.refresh()
            return
        reading, audit = result
        self.page.apply_reading(reading, injected=audit)
        self._recover_persisted_drafts()
        self.refresh()

    def bind_schedule_receipts(self, service) -> None:
        """把调度器的「回执已变更」接上（同一个源只接一次，重复调用是幂等的）。"""
        if service is None or service is self._receipts_source:
            return
        signal = getattr(service, "receipt_status_changed", None)
        if signal is None:
            return
        if self._receipt_relay is None:
            self._receipt_relay = _receipt_bridge(self.widget, self.on_schedule_receipt)
        signal.connect(self._receipt_relay.arrived)
        self._receipts_source = service

    def on_schedule_receipt(self) -> None:
        """定时任务真的写了一条记忆：这一页**看得见**才重读，看不见什么都不做。"""
        try:
            if not self.widget.isVisible():
                return
        except RuntimeError:  # 底层控件已经销毁（关窗/切页途中）
            return
        if self._receipt_read_busy:
            # 上一趟还在飞：记下来，等它落地再读一趟（不丢这次回执，也不并发读两趟）。
            self._receipt_read_pending = True
            return
        self._receipt_read_busy = True
        self._start_read_job("receipt")

    def _handle_receipt_job(self, result, error: str, identity, meta) -> None:
        self._receipt_read_busy = False
        pending, self._receipt_read_pending = self._receipt_read_pending, False
        try:
            if not self.widget.isVisible():
                return
        except RuntimeError:
            return
        if pending:
            self.on_schedule_receipt()
            return
        generation = meta[0]
        if generation != self._generation or not self._identity_current(identity):
            return
        if error or result is None:
            self.page._apply_facts((
                settings_copy.MEMORY_PROBLEM.format(
                    原因=error or "后台读记忆没有返回结果"), None))
            self.refresh(refresh_audit=False)
            return
        reading, audit = result
        self.page.apply_reading(reading, injected=audit)
        self.refresh()

    def _observe_receipts(self) -> None:
        observe_schedule_receipts(self, self._receipt_config)

    def refresh_if_visible(self) -> None:
        """Refresh the visible per-turn audit without reloading the fact list."""
        try:
            if self.widget.isVisible():
                self.refresh()
        except RuntimeError:  # 底层控件已经销毁（关窗/切页途中）
            pass

    def refresh_facts_if_visible(self) -> None:
        if not self.widget.isVisible():
            return
        page = self.page
        if self._fact_read_busy:
            self._fact_read_pending = True
            return
        self._fact_read_busy = True
        page._read_generation += 1
        page_generation = page._read_generation
        context = page.turn_context()
        identity = page.page_identity(context)
        described = page._described
        self._generation += 1
        generation = self._generation

        def work():
            facts = page._read_facts(described)
            audit = read_injected(
                page.store_root(), session_id=context.session_id, turn_id=context.turn_id)
            return facts, audit

        self._dispatch(
            "facts", work, identity=identity,
            meta=(generation, page_generation, context))

    def _handle_facts_job(self, result, error: str, identity, meta) -> None:
        self._fact_read_busy = False
        pending, self._fact_read_pending = self._fact_read_pending, False
        try:
            if not self.widget.isVisible():
                return
        except RuntimeError:
            return
        if pending:
            self.refresh_facts_if_visible()
            return
        generation, page_generation, context = meta
        if (generation != self._generation
                or page_generation != self.page._read_generation):
            return
        if not self._identity_current(identity) or context != self.page.turn_context():
            return
        if error or result is None:
            self.page._apply_facts((
                settings_copy.MEMORY_PROBLEM.format(
                    原因=error or "后台读记忆没有返回结果"), None))
            self.refresh(refresh_audit=False)
            return
        facts, audit = result
        self.page._injected = audit
        self.page._apply_facts(facts)
        self.refresh()

    # ------------------------------------------------------- 注入快照（不阻塞 GUI）
    def _schedule_audit_read(self, context, identity) -> None:
        if self._audit_job is not None:
            job_id, old_context, old_identity, old_generation = self._audit_job
            if (job_id in self._inflight and old_context == context
                    and old_identity == identity
                    and old_generation == self._generation):
                return
        page = self.page
        generation = self._generation

        def work():
            return read_injected(
                page.store_root(), session_id=context.session_id, turn_id=context.turn_id)

        job_id = self._dispatch(
            "audit", work, identity=identity, meta=(generation, context))
        self._audit_job = (job_id, context, identity, generation)

    def _handle_audit_job(self, job_id, result, error: str, identity, meta) -> None:
        if self._audit_job is not None and self._audit_job[0] == job_id:
            self._audit_job = None
        generation, context = meta
        if generation != self._generation:
            return
        if not self._identity_current(identity) or context != self.page.turn_context():
            return
        if error or result is None:
            audit = InjectedRefs(
                state="unavailable",
                note=f"读不到本轮记忆使用记录：{error or '后台任务没有返回结果'}。",
                session_id=context.session_id,
                turn_id=context.turn_id,
            )
        else:
            audit = result
        self.page._injected = audit
        self.refresh()

    def _on_retry(self) -> None:
        """组 1 顶上那枚「重试」：真的再读一次（不是把上一句说明重画一遍）。"""
        self.reload()

    def _on_search(self, text: str) -> None:
        """搜索框变了：交给判据层设过滤词，然后只重画列表（**不重读服务**）。"""
        self.page.set_query(text)
        self.refresh()

    # ------------------------------------------------------- 加载更多
    def _on_load_more(self) -> None:
        """「加载更多」：跟着各段游标再读一页并追加（off-GUI，按代次防旧回音）。"""
        if self._load_more_busy:
            return
        page = self.page
        if not page.can_load_more():
            self.refresh()
            return
        page._read_generation += 1
        feeds = [
            _Feed(scope=feed.scope, scope_id=feed.scope_id,
                  cursor=feed.cursor, truncated=int(feed.truncated or 0))
            for feed in page._feeds
        ]
        row_count = len(page._rows)
        context = page.turn_context()
        identity = page.page_identity(context)
        self._generation += 1
        generation = self._generation
        self._load_more_busy = True
        connection = page._connection

        def work():
            return execute_load_more(connection, feeds, row_count)

        self._dispatch(
            "load_more", work, identity=identity, meta=(generation,),
            pending_text="正在加载更多…",
        )
        self.refresh()

    def _handle_load_more_job(self, result, error: str, identity, meta) -> None:
        self._load_more_busy = False
        generation = meta[0]
        if generation != self._generation or not self._identity_current(identity):
            return
        if error or result is None:
            self.page._more_problem = (
                f"再读一批没有成功：{error or '后台任务没有返回结果'}。"
                f"已经读到的 {len(self.page._rows)} 条还在，可以再点一次「加载更多」。"
            )
            self.refresh()
            return
        self.page._commit_load_more(result)
        self._recover_persisted_drafts()
        self.refresh()

    # ------------------------------------------------------- 写（新增/修改/删除/恢复/撤销）
    def _end_write(self) -> None:
        """当前写入收口：放开忙位，并清掉这次写忙窗口里的拒绝提示。"""
        self._write_busy = False
        self._write_notice = ""

    def _refuse_during_write(self, what: str) -> None:
        """写忙时其他写控件被点的可见原因（不静默吞掉）。"""
        self._write_notice = f"{what}没有执行：上一项写入还没结束，等它完成后再试。"
        self._sync_pending_visibility()

    def _bump_draft_token(self, entry_id: str) -> None:
        self._draft_token_seq += 1
        self._draft_tokens[entry_id] = self._draft_token_seq

    def _draft_records(self) -> dict[str, PersistedDraft]:
        """当前页面上所有未接受草稿（连同作用域身份）的持久化快照。"""
        records = dict(self._recovered_drafts)
        rows = {row.id: row for row in self.page.rows()}
        for entry_id, text in self.page._drafts.items():
            row = rows.get(entry_id)
            if row is not None:
                records[entry_id] = PersistedDraft(
                    entry_id=entry_id, text=text,
                    scope=row.scope, scope_id=row.scope_id)
            elif entry_id in records:
                previous = records[entry_id]
                records[entry_id] = PersistedDraft(
                    entry_id=entry_id, text=text,
                    scope=previous.scope, scope_id=previous.scope_id)
            else:
                records[entry_id] = PersistedDraft(
                    entry_id=entry_id, text=text, scope="", scope_id="")
        return records

    def _persist_drafts(self) -> None:
        """把尚未被服务端接受的草稿镜像到磁盘（关窗后重开可恢复）。"""
        if self._draft_store.path is None:
            return
        self._draft_store.save(self._draft_records())

    def _recover_persisted_drafts(self) -> None:
        """把上次关窗留下的草稿明确恢复到对应行上（不自动提交）。

        作用域/身份不匹配或行只读的记录保留在 `_recovered_drafts`（并继续写回磁盘）并给出
        可见原因，绝不静默删除；尚未出现在当前分页读数里的记录留待加载更多后再匹配。
        """
        if not self._recovered_drafts:
            return
        rows = {row.id: row for row in self.page.rows()}
        remaining: dict[str, PersistedDraft] = {}
        restored = 0
        blocked_scope = 0
        blocked_readonly = 0
        for entry_id, record in self._recovered_drafts.items():
            row = rows.get(entry_id)
            if row is None:
                remaining[entry_id] = record
                continue
            if row.scope != record.scope or row.scope_id != record.scope_id:
                remaining[entry_id] = record
                blocked_scope += 1
                continue
            if self.page.editable_reason(row):
                remaining[entry_id] = record
                blocked_readonly += 1
                continue
            if row.text == record.text:
                continue
            self.page._drafts[entry_id] = record.text
            self._bump_draft_token(entry_id)
            restored += 1
        self._recovered_drafts = remaining
        parts = []
        if restored:
            parts.append(
                f"已恢复上次关闭前还没保存的 {restored} 条草稿修改："
                "仍留在对应记忆行上，请检查后再提交（双击对应行后直接按回车即可原样确认）。")
        if blocked_scope:
            parts.append(
                f"有 {blocked_scope} 条上次草稿未恢复：对应记忆的作用域或身份已经变了，"
                "草稿仍保留在磁盘上。")
        if blocked_readonly:
            parts.append(
                f"有 {blocked_readonly} 条上次草稿未恢复：对应记忆行现在是只读状态，"
                "草稿仍保留在磁盘上。")
        if parts:
            self._recovery_notice = " ".join(parts)
        self._persist_drafts()

    def _record_local_draft(self, entry_id: str, text: str) -> None:
        """把排队中的行内改立刻记成草稿，并给它一个新的本地版本。"""
        self.page._drafts[entry_id] = text
        self._bump_draft_token(entry_id)
        self._persist_drafts()

    def _add_queue_notice(self, message: str) -> None:
        message = str(message or "").strip()
        if not message or message in self._queue_notice:
            return
        self._queue_notice = (f"{self._queue_notice} {message}"
                              if self._queue_notice else message)

    def _merge_outcome_drafts(self, drafts: dict[str, str]) -> dict[str, str]:
        """合并回执里的草稿快照：这期间更新的本地编辑/排队编辑优先。"""
        merged = dict(drafts)
        queued_ids = self._revise_queue.entry_ids()
        current = dict(self.page._drafts)
        for entry_id, text in current.items():
            newer = self._draft_tokens.get(entry_id, 0) > self._active_draft_tokens.get(
                entry_id, 0)
            if entry_id in queued_ids or newer:
                merged[entry_id] = text
        return merged

    def _commit_write_outcome(self, outcome):
        """提交写侧结局；不让旧回执的草稿快照覆盖新编辑。"""
        if outcome.drafts is not None:
            outcome.drafts = self._merge_outcome_drafts(outcome.drafts)
        accepted = self.page._commit_write_outcome(outcome)
        self._persist_drafts()
        return accepted

    def _gate_queued_revise(self, item):
        """排队项能否提交：身份/作用域/基线版本与前驱票据逐项核对。"""
        page = self.page
        context = page.turn_context()
        if page.page_identity(context) != item.identity:
            return STOP_IDENTITY, 0
        row = next((candidate for candidate in page.rows()
                    if candidate.id == item.entry_id), None)
        if row is None:
            return STOP_MISSING, 0
        if row.scope != item.scope or row.scope_id != item.scope_id:
            return STOP_SCOPE, int(row.revision or 0)
        if item.predecessor is not None:
            predecessor_revision = self._revise_queue.committed_revision(
                item.predecessor)
            if predecessor_revision is None:
                return STOP_PREDECESSOR, int(row.revision or 0)
            if predecessor_revision <= 0:
                return STOP_UNKNOWN_REVISION, int(row.revision or 0)
        if int(row.revision or 0) != int(item.base_revision or 0):
            return STOP_REVISION, int(row.revision or 0)
        return "", int(row.revision or 0)

    def _queued_stop_message(self, reason: str, item, current_revision: int = 0) -> str:
        if reason == STOP_REVISION:
            return (f"这条记忆在你看到之后已经被改过（现在是第 {current_revision} 版）："
                    f"排队中基于第 {item.base_revision} 版的修改没有自动提交，"
                    "草稿留在这一行上。")
        if reason == STOP_PREDECESSOR:
            return ("同一行的上一笔修改没有成功：排队中的修改没有自动重试，"
                    "最新草稿留在这一行上。")
        if reason == STOP_UNKNOWN_REVISION:
            return ("同一行的上一笔修改已经提交，但服务端回执没有带回新的版本号："
                    "为避免用旧版本覆盖，排队中的修改没有自动提交，最新草稿留在这一行上。"
                    "请打开这一行确认最新版本后重新提交。")
        if reason == STOP_SCOPE:
            return ("这一行所属的作用域/身份变了：排队中的修改没有自动提交，"
                    "草稿留在这一行上。")
        if reason == STOP_IDENTITY:
            return ("页面的身份已经变了：排队中的修改没有自动提交，"
                    "草稿留在这一行上。")
        return ("这一行已经不在当前读数里了：排队中的修改没有自动提交，"
                "草稿留在这一行上。")

    def _note_stopped(self, stopped, reason: str, current_revision: int = 0) -> None:
        if not stopped:
            return
        item = stopped[0]
        revision = current_revision or int(item.base_revision or 0)
        self._add_queue_notice(self._queued_stop_message(reason, item, revision))

    def _drain_queued_revises(self) -> None:
        """当前写入收口后，按提交顺序把通过票据核对的等待项交给同一个 `_start_write`。"""
        queue = self._revise_queue
        while not self._write_busy and queue.active is None and len(queue):
            item = queue.peek()
            reason, current_revision = self._gate_queued_revise(item)
            if reason:
                stopped = queue.drop_row(item.entry_id)
                self._note_stopped(stopped, reason, current_revision)
                self._persist_drafts()
                continue
            item = queue.pop_next()
            if not self._submit_revise_item(item):
                return

    def _start_write(self, kind: str, build_work, *, pending_text: str,
                     meta=()) -> bool:
        if self._write_busy:
            return False
        self._write_busy = True
        self._write_notice = ""
        self._active_draft_tokens = dict(self._draft_tokens)
        self._write_serial += 1
        serial = self._write_serial
        self._generation += 1
        context = self.page.turn_context()
        identity = self.page.page_identity(context)
        work = build_work(context)
        self._dispatch(
            kind, work, identity=identity, meta=(serial, *meta),
            pending_text=pending_text,
        )
        self.refresh()
        return True

    def _handle_apply_job(self, result, error: str, identity, meta) -> None:
        serial = meta[0]
        if serial != self._write_serial:
            return
        self._end_write()
        if not self._identity_current(identity):
            self.refresh()
            return
        self._generation += 1
        if error or result is None:
            self.page._action = f"操作没有成功：{error or '后台任务没有返回结果'}。"
            self.refresh()
            return
        self.page._commit_apply(result)
        self.refresh()

    def _handle_add_job(self, result, error: str, identity, meta) -> None:
        serial, submitted_text = meta[0], meta[1]
        if serial != self._write_serial:
            return
        self._end_write()
        if not self._identity_current(identity):
            self.refresh()
            return
        self._generation += 1
        if error or result is None:
            self.page._action = (
                f"没有记下：{error or '后台任务没有返回结果'}。"
                "你写的那一条还在上面，可以再按一次。")
            self.refresh()
            return
        accepted = self._commit_write_outcome(result)
        if accepted and self.new_text.text() == submitted_text:
            self.new_text.clear()
        self.refresh()

    def _handle_revise_job(self, result, error: str, identity, meta) -> None:
        serial = meta[0]
        if serial != self._write_serial:
            return
        self._end_write()
        if not self._identity_current(identity):
            active, stopped = self._revise_queue.finish_active(committed=False)
            self._note_stopped(stopped, STOP_IDENTITY)
            self._persist_drafts()
            self.refresh()
            return
        self._generation += 1
        if error or result is None:
            self.page._action = f"没有改成：{error or '后台任务没有返回结果'}。"
            active, stopped = self._revise_queue.finish_active(committed=False)
            self._note_stopped(stopped, STOP_PREDECESSOR)
            self._persist_drafts()
            self.refresh()
            return
        accepted = self._commit_write_outcome(result)
        revision = int(getattr(result, "accepted_revision", 0) or 0) if accepted else 0
        active, stopped = self._revise_queue.finish_active(
            committed=bool(accepted), revision=revision)
        if stopped:
            self._note_stopped(stopped, STOP_PREDECESSOR)
            self._persist_drafts()
        self.refresh()

    def _handle_undo_job(self, result, error: str, identity, meta) -> None:
        serial = meta[0]
        if serial != self._write_serial:
            return
        self._end_write()
        if not self._identity_current(identity):
            self._focus_after_undo = ""
            self.refresh()
            return
        self._generation += 1
        if error or result is None:
            self.page._action = f"撤销没有成功：{error or '后台任务没有返回结果'}。"
            self.page._undo.settle(ok=False, detail=self.page._action)
            self.refresh()
            self._focus_after_undo = ""
            return
        self.page._commit_undo(result)
        self.refresh()
        self._focus_after_undo = ""

    def _on_undo(self) -> None:
        """按下页内那枚「撤销」：判据层走 `restore` 并回读（off-GUI）。"""
        page = self.page
        if self._write_busy:
            self._refuse_during_write("撤销")
            return
        pending = page.pending_undo()
        if pending is None:
            self._focus_after_undo = ""
            try:
                page.undo_delete()
                self.refresh()
            finally:
                self._focus_after_undo = ""
            return
        self._focus_after_undo = pending.entry_id
        row = next((item for item in page._rows if item.id == pending.entry_id), None)
        clock = page._undo.now
        entry_id = pending.entry_id

        def build(_context):
            def work():
                outcome = execute_undo(page, entry_id, row, clock=clock)
                if outcome.reading is not None:
                    outcome = UndoOutcome(
                        accepted=outcome.accepted,
                        action=outcome.action,
                        action_set=outcome.action_set,
                        undo_action=outcome.undo_action,
                        detail=outcome.detail,
                        note=outcome.note,
                        reading=outcome.reading,
                        injected=_read_audit_for(page, _context),
                        injected_set=True,
                    )
                return outcome
            return work

        if not self._start_write(
                "undo", build, pending_text="正在撤销…",
                meta=(entry_id,)):
            self._focus_after_undo = ""

    def tick_undo(self) -> None:
        """时间里的一拍：时间到、或者页面已经被切走，就把反悔行换成"去哪儿找回"。"""
        if (self.page.pending_undo() is not None and self._undo_visible
                and not self.widget.isVisible()):
            self.page.expire_undo(REASON_HIDDEN)
        else:
            self.page.tick_undo()
            self._undo_visible = self.widget.isVisible()
        self._sync_undo()

    def _sync_undo(self) -> None:
        """按判据层现在的读数画那条反悔行，并让拍子跟着它开/停。"""
        armed = self.page.pending_undo() is not None
        if not armed:
            # 时间已经过去却没轮到定时器那一拍（页面被别的事重画了）：把"去哪儿找回"
            # 补上——那条说明不许无声消失，用户得知道东西还在回收站里。
            self.page.tick_undo()
        text = self.page.undo_message()
        self.undo_bar.setText(text)
        before = (self.undo_bar.isHidden(), self.undo_button.isHidden())
        self.undo_bar.setVisible(bool(text))
        self.undo_button.setVisible(bool(text) and armed)
        if (self.undo_bar.isHidden(), self.undo_button.isHidden()) != before:
            # 反悔行（或它右边那枚「撤销」）显隐会改变本组的高：这两块住在
            # `list_body` 的列里、`Fixed` 的是外面那个组，光靠 `setVisible` 收不回去
            # （实测两组态都要 3 轮 `processEvents` 才收）。见 `settings_rows.sync_height`。
            from .settings_rows import sync_height

            sync_height(self.undo_bar)
        if not armed:
            self._undo_timer.stop()
        elif not self._undo_timer.isActive():
            self._undo_visible = self.widget.isVisible()
            self._undo_timer.start()

    def selected_entry_id(self) -> str:
        """当前选中的记忆行 id（空串 = 还没有选过；选中按 entry id 跨列表跟随）。"""
        return self._selected_entry_id

    def _select_entry(self, entry_id: str) -> None:
        self._selected_entry_id = str(entry_id or "")
        self.rows_list.set_selected_entry(self._selected_entry_id)
        self.trash_list.set_selected_entry(self._selected_entry_id)

    def _on_live_selection(self, entry_id: str) -> None:
        if self._refreshing:
            return
        self._selected_entry_id = str(entry_id or "")
        self.trash_list.set_selected_entry(self._selected_entry_id)

    def _on_trash_selection(self, entry_id: str) -> None:
        if self._refreshing:
            return
        self._selected_entry_id = str(entry_id or "")
        self.rows_list.set_selected_entry(self._selected_entry_id)

    def _focus_snapshot(self):
        """记下刷新前焦点在哪儿（只认本页内的焦点，别的页面碰不到）。"""
        from PySide6.QtWidgets import QApplication

        focused = QApplication.focusWidget()
        if focused is None:
            return None
        try:
            if not (focused is self.widget or self.widget.isAncestorOf(focused)):
                return None
        except RuntimeError:
            return None
        for attr in ("search", "new_text", "new_kind", "new_scope", "remember",
                     "more", "undo_button", "retry_button", "options_button"):
            if getattr(self, attr, None) is focused:
                return ("widget", attr)
        disclosure = getattr(self.trash_group, "disclosure", None)
        if disclosure is not None and focused is disclosure:
            return ("trash_disclosure", "")
        for attr in ("rows_list", "trash_list"):
            snapshot = getattr(self, attr).focus_snapshot()
            if snapshot is not None:
                return ("row", attr, snapshot)
        return None

    @staticmethod
    def _focus_if_visible(target) -> bool:
        if target is None:
            return False
        try:
            if not target.isVisible() or not target.isEnabled():
                return False
            target.setFocus()
            _reveal_in_scroll_areas(target)
        except RuntimeError:
            return False
        return True

    def _focus_results(self, *, from_end: bool) -> bool:
        rows = list(self.rows_list.rows)
        if from_end:
            rows.reverse()
        for row in rows:
            target = row.focus_target("action")
            if self._focus_if_visible(target):
                return True
        return self._focus_if_visible(self.search)

    def _restore_focus(self, snapshot) -> None:
        """刷新后把焦点接回同一对象；对象不在了就落到可达的下一个位置。"""
        if snapshot is None:
            return
        kind = snapshot[0]
        if kind == "widget":
            attr = snapshot[1]
            target = getattr(self, attr, None)
            if self._focus_if_visible(target):
                return
            if attr == "more":
                self._focus_results(from_end=True)
                return
            if attr == "undo_button" and self._focus_after_undo:
                for owner in (self.rows_list, self.trash_list):
                    if self._focus_if_visible(
                            owner.focus_target(self._focus_after_undo, "action")):
                        return
                if self._focus_if_visible(
                        getattr(self.trash_group, "disclosure", None)):
                    return
            if attr == "retry_button":
                self._focus_results(from_end=False)
                return
            if attr == "search":
                self._focus_if_visible(self.search)
            return
        if kind == "trash_disclosure":
            if not self._focus_if_visible(getattr(self.trash_group, "disclosure", None)):
                self._focus_if_visible(self.search)
            return
        if kind == "row":
            list_attr, detail = snapshot[1], snapshot[2]
            same = getattr(self, list_attr)
            other = self.trash_list if same is self.rows_list else self.rows_list
            entry_id = detail.get("entry_id", "")
            role = detail.get("role", "action")
            if role == "editor" and detail.get("editor") is not None:
                row = same.row_for(entry_id)
                if row is not None and row.editor is None and row.editable():
                    if row.restore_editor(detail["editor"]):
                        return
                elif row is not None and row.editor is not None:
                    if self._focus_if_visible(row.editor):
                        return
            for owner in (same, other):
                if self._focus_if_visible(owner.focus_target(entry_id, "action")):
                    return
            if self.trash_list.row_for(entry_id) is not None:
                if self._focus_if_visible(getattr(self.trash_group, "disclosure", None)):
                    return
            self._focus_if_visible(self.search)

    def refresh(self, *, refresh_audit=True) -> None:
        """按 `page` 当前读数重画（不重新读服务；要重读走 `reload()`）。"""
        focus_snapshot = self._focus_snapshot()
        self._refreshing = True
        # 列表组内这些块显隐/换字都会改变本组要占的高；异步 pending 从有到无
        # （`note` 收起、`empty_label` 出现）由 `_sync_pending_visibility` 当场结算。
        # 不在这里结算的话，父布局会把旧高缓存给组，多出的那截被组内标题行吃掉（标题
        # QLabel 被拉到 40px 约两行，而不是按 heightForWidth 的单行高）。
        list_state_before = (
            self.problem_row.isHidden(), self.problem_label.text(),
            self.more.isHidden(),
        )
        trash_hidden_before = self.trash_group.isHidden()
        try:
            if refresh_audit:
                self._sync_turn_audit()
            problem = self.page.problem()
            rows = self.page.filtered_rows()
            deleted = [row for row in rows if row.in_recycle]
            live = [row for row in rows if not row.in_recycle]
            self.rows_list.set_rows(live)
            self.trash_list.set_rows(deleted)
            self._select_entry(self._selected_entry_id)
            deleted_count = sum(row.in_recycle for row in self.page.rows())
            # 空回收站不抢首屏：没有可显示的回收行（本来就没有，或当前搜索把它们筛掉）时整组收起。
            self.trash_group.setVisible(bool(deleted))
            if self.trash_group.title_label is not None:
                trash_title = settings_copy.MEMORY_GROUP_TRASH.replace(
                    "N", str(deleted_count))
                self.trash_group.title_label.setText(trash_title)
                if self.trash_group.disclosure is not None:
                    self.trash_group.disclosure.setAccessibleName(
                        f"{trash_title}：展开或收起")
            # 读不到：组 1 顶上一行 + 重试；**列表保留上一批行**，空态闭嘴（读不到 ≠ 没有）。
            # 那一句的模板是 `settings_copy.MEMORY_PROBLEM`，判据层已经用它拼好了（`problem()`），
            # 这里只补上"这里不读旧版 memory.json"——它**只**在读不到时出现在同一行。
            self.problem_row.setVisible(bool(problem))
            self.problem_label.setText(
                f"{problem} {settings_copy.MEMORY_FALLBACK_NOTE}" if problem else "")
            if not self.page.rows():
                # 空库：还没有任何记忆。
                self.empty_label.setText(
                    f"{settings_copy.MEMORY_EMPTY}。{settings_copy.MEMORY_EMPTY_HINT}")
            elif self.page.query() and not live and not deleted:
                # 无匹配与空库分开说：命中的是已加载这批，不冒充全库搜索。
                loaded = len(self.page.rows())
                hint = f"只在已加载的 {loaded} 条里按正文过滤，不是全库搜索"
                if self.page.truncated():
                    hint += "；更早的内容可先点「加载更多」再搜"
                self.empty_label.setText(
                    f"没有匹配「{self.page.query()}」的记忆：{hint}。")
            else:
                self.empty_label.setText(
                    f"{settings_copy.MEMORY_EMPTY}。{settings_copy.MEMORY_EMPTY_HINT}")
            more_wanted = self.page.can_load_more()
            self.more.setVisible(more_wanted)
            self._sync_scope_choices()
            self._sync_pending_visibility()
            self._sync_undo()
            list_state_after = (
                self.problem_row.isHidden(), self.problem_label.text(),
                self.more.isHidden(),
            )
            if list_state_after != list_state_before:
                from .settings_rows import sync_height

                for widget, old, new in (
                    (self.problem_row, list_state_before[0], list_state_after[0]),
                    (self.problem_label, list_state_before[1], list_state_after[1]),
                    (self.more, list_state_before[2], list_state_after[2]),
                ):
                    if old != new:
                        sync_height(widget)
            if self.trash_group.isHidden() != trash_hidden_before:
                self.trash_group.sync_height()
        finally:
            self._refreshing = False
        self._restore_focus(focus_snapshot)

    def _sync_turn_audit(self) -> None:
        """「本轮记忆」那一行：没有可核对的回合时**整行不出现**（不占位、不猜）。

        注入快照只在后台读（开页/事实刷新一起读，或上下文变了单独补读一次）；
        GUI 线程只用缓存，绝不同步读 SQLite。
        """
        row = self.turn_row
        context = self.page.turn_context()
        if not context.bound:
            flipped = not row.isHidden()
            row.hide()
            self.turn_audit.setText("")
            self.turn_audit.setVisible(False)
            self.turn_audit.setToolTip("")
            self.turn_detail.setText("")
            if flipped:
                # 行藏起来要顺手结算组高：行是 Fixed 策略，父布局（「记忆」组）缓存了
                # 带这一行的高（实测 208 而不是 152，要 3 轮 `processEvents` 才收），
                # 组底就留一截死白。见 `settings_rows.sync_height`。
                row.sync_height()
            return
        audit = self.page.cached_injected()
        if audit is None or getattr(audit, "state", "") == "loading":
            if audit is None:
                audit = InjectedRefs(
                    state="loading",
                    note="正在读取本轮记忆使用记录…",
                    session_id=context.session_id,
                    turn_id=context.turn_id,
                )
                self.page._injected = audit
            if not self._read_jobs:
                identity = self.page.page_identity(context)
                self._schedule_audit_read(context, identity)
            summary = audit.note or "正在读取本轮记忆使用记录…"
            detail = ""
            self.turn_audit.setText(summary)
            self.turn_audit.setVisible(bool(summary))
            self.turn_audit.setToolTip(detail)
            self.turn_detail.setText(detail)
            flipped = row.isHidden()
            row.show()
            if flipped:
                row.sync_height()
            return
        if audit.found:
            summary = settings_copy.MEMORY_TURN_INJECTED.format(n=len(audit.refs))
        elif audit.state == "absent":
            summary = settings_copy.MEMORY_TURN_ABSENT
        else:
            summary = settings_copy.MEMORY_TURN_UNREADABLE
        detail = "\n".join(filter(None, (audit.describe(), self.page.unlisted_text())))
        self.turn_audit.setText(summary)
        self.turn_audit.setVisible(bool(summary))
        self.turn_audit.setToolTip(detail)
        self.turn_detail.setText(detail)
        flipped = row.isHidden()
        row.show()
        if flipped:
            row.sync_height()

    def _sync_scope_choices(self) -> None:
        """作用域下拉只列**现在真的能写**的那几档（报不出工作区 id 就只有「个人」）。

        默认选「这个工作区」（项目事实最常落的那一档）；报不出工作区 id 时退回「个人」。
        """
        wanted = list(self.page.available_scopes())
        current = [self.new_scope.itemData(index) for index in range(self.new_scope.count())]
        if current == wanted:
            return
        chosen = self.new_scope.currentData()
        self.new_scope.clear()
        for name in wanted:
            self.new_scope.addItem(WRITE_SCOPES[name], name)
        if chosen in wanted:
            self.new_scope.setCurrentIndex(wanted.index(chosen))
        elif "workspace" in wanted:
            self.new_scope.setCurrentIndex(wanted.index("workspace"))

    def _mark_kind_touched(self) -> None:
        self._kind_touched = True

    def _sync_inferred_kind(self, _text: str = "") -> None:
        """没被用户改过时，让「类型」跟着正文走（看得见，不是偷偷归类）。"""
        if self._kind_touched:
            return
        wanted = infer_kind(self.new_text.text())
        index = self.new_kind.findData(wanted)
        if index >= 0 and index != self.new_kind.currentIndex():
            blocked = self.new_kind.blockSignals(True)
            try:
                self.new_kind.setCurrentIndex(index)
            finally:
                self.new_kind.blockSignals(blocked)

    def _on_remember(self) -> None:
        """按下「记住」：判据层发 `add`（off-GUI），成功才清输入，失败一个字都不清。"""
        if self._write_busy:
            self._refuse_during_write("记住")
            return
        page = self.page
        text = self.new_text.text()
        kind = (self.new_kind.currentData() if self._kind_touched
                else infer_kind(text)) or "fact"
        scope = self.new_scope.currentData() or "user"

        def build(context):
            described = page._described
            pending_new = dict(page._pending_new)
            turn_session = context.session_id

            def work():
                outcome = execute_add(
                    page, described=described, pending_new=pending_new,
                    turn_session=turn_session, text=text, kind=kind, scope=scope,
                    source_path="")
                if outcome.reading is not None:
                    outcome.injected = _read_audit_for(page, context)
                    outcome.injected_set = True
                return outcome

            return work

        self._start_write("add", build, pending_text="正在记下…", meta=(text,))

    def _revise(self, entry_id: str, text: str) -> None:
        """某一行的正文就地改过：判据层发 `revise`（CAS 与失败留稿都在它那一侧）。

        如果此刻有别的写入在飞：先把这一版立刻记成草稿（行上马上显示、带可见 pending），
        并为它捕获作用域/基线版本/同行前驱票据后排队；当前写入收口后只有通过票据核对
        的项才仍走 `_start_write` 按顺序提交。
        """
        page = self.page
        self._queue_notice = ""
        body = " ".join(str(text or "").split())
        if not body:
            page._action = "没有改成：正文是空的。"
            self.refresh()
            return
        row = next((item for item in page.rows() if item.id == entry_id), None)
        if row is None:
            page._action = "没有改成：这一页的读数里已经没有这条记忆了。"
            self.refresh()
            return
        identity = page.page_identity(page.turn_context())
        if self._write_busy:
            self._revise_queue.enqueue(
                entry_id=entry_id, text=text, scope=row.scope,
                scope_id=row.scope_id, base_revision=row.revision,
                identity=identity)
            self._record_local_draft(entry_id, text)
            self._select_entry(entry_id)
            self.refresh()
            return
        self._revise_queue.enqueue(
            entry_id=entry_id, text=text, scope=row.scope,
            scope_id=row.scope_id, base_revision=row.revision,
            identity=identity)
        self._drain_queued_revises()

    def _submit_revise_item(self, item) -> bool:
        """真正发起一次 `revise`（复用既有 `_start_write` 串行写口）。"""
        page = self.page
        row = next((candidate for candidate in page.rows()
                    if candidate.id == item.entry_id), None)
        if row is None:
            self._revise_queue.finish_active(committed=False)
            self._add_queue_notice(self._queued_stop_message(STOP_MISSING, item))
            self._persist_drafts()
            return True
        self._select_entry(item.entry_id)
        row_snapshot = row

        def build(context):
            described = page._described
            drafts = dict(page._drafts)
            revise_pending = {
                key: dict(value) for key, value in page._revise_pending.items()}

            def work():
                outcome = execute_revise(
                    page, described=described, drafts=drafts,
                    revise_pending=revise_pending, row=row_snapshot,
                    text=item.text, kind=None, source_path=None)
                if outcome.reading is not None:
                    outcome.injected = _read_audit_for(page, context)
                    outcome.injected_set = True
                return outcome

            return work

        return self._start_write(
            "revise", build, pending_text="正在保存修改…",
            meta=(item.entry_id, item.ticket))

    def _act(self, entry_id: str) -> None:
        """按下某一行的动作：判据层发修改并回读（off-GUI），这里只画真实结果。"""
        if self._write_busy:
            self._refuse_during_write("这一行的操作")
            return
        row = next((item for item in self.page.rows() if item.id == entry_id), None)
        if row is None:
            return
        operation = self.page.action_for(row)
        if not operation:
            return
        self._select_entry(entry_id)
        page = self.page
        row_snapshot = row
        clock = page._undo.now

        def build(context):
            def work():
                outcome = execute_apply(
                    page, row_snapshot, operation, clock=clock)
                if outcome.reading is not None:
                    return ApplyOutcome(
                        accepted=outcome.accepted,
                        action=outcome.action,
                        undo_action=outcome.undo_action,
                        applied_at=outcome.applied_at,
                        row_id=outcome.row_id,
                        row_text=outcome.row_text,
                        reading=outcome.reading,
                        injected=_read_audit_for(page, context),
                        injected_set=True,
                    )
                return outcome

            return work

        self._start_write(
            "apply", build,
            pending_text=f"正在{ACTION_LABELS[operation]}…",
            meta=(entry_id,),
        )

    def reload(self) -> None:
        self._observe_receipts()
        self._start_read_job("reload", pending_text="正在读取记忆…")
        self.refresh(refresh_audit=False)
