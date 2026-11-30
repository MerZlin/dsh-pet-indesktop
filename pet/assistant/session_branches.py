# -*- coding: utf-8 -*-
"""旧引擎会话的 **canonical 分支**（消息撤回 R2b 的数据层）：append-only fork + 活动分支指针。

## 为什么需要它

Harness 引擎的撤回是真分支（R1a/R1B：追加 `branch` 记录 + 唯一读取器按 parent cut 重建前缀）。
旧引擎的会话只有一条 `messages[]` 列表，"撤回"若只是把正文复制回输入框、或者把旧消息标记成
隐藏，都不是撤回——旧消息仍会被下一次 `PromptBuilder` 发出去，或者用户以为它消失了。

所以这一层做**同一件事**，只是落在旧引擎自己的存储上：**同一个会话文件、同一个逻辑会话**，
旁边加一份 append-only 的分支记录（`<session_id>.branches`）：

```
<sessions>/assistant/<session_id>.json          ← 旧引擎原文件，一个字节都不动
<sessions>/assistant/<session_id>.branches     ← 分支记录（append-only，**不在 `*.json` 命名空间**）
{"version": 1, "active": "branch:<hex16>",
 "forks": [{"branchId": ..., "parentBranchId": ..., "parentCut": 12, "createdAt": ...}]}
```

**后缀故意不是 `.branches.json`**：会话目录里凡以 `*.json` 结尾的文件都被
`SessionStore.list_meta` 当成会话（见 `pet/chat/session_store.py` 的 `_scan_sessions_dir`），
分支记录一旦叫 `<id>.branches.json` 就会被读成"一条读不通的会话"并被
`_isolate_corrupt` 改名隔离（实测：面板每次刷新列表都把分支记录搬走，投影立刻退回"看到全部"）。
`.branches` 与 `.meta` 一样待在 `*.json` 命名空间外，列表路径因此一次都不碰它。

* `parentCut` = 父分支上**被撤回那条消息的位置**（0 基）：新分支只看得到父分支 `[:cut]`；
* 只追加、不删：旧分支的记录一条不动，审计面就在原文件里；
* **旧数据零迁移**：没有这份 sidecar 的会话照旧读（活动分支 = 默认分支，可见 = 全部消息）；
* 不建第二套用户可见会话、不建第二本用量账：会话仍是那一个 `<session_id>.json`。

## 读取规则

`visible_messages()` 是唯一读取器：沿 `parentBranchId` 链把"每个分支自己的 cut"依次切开，
再拼上该分支自己的消息。任何 UI / 发送侧都只读它的结果，不自己拼第二份历史。

## 写路径的身份（B1）

每条消息都可能带一个 `branch_id`（`ChatMessage.branch_id`，落盘键 `branch_id`）。规则：

* **缺键 = 默认分支**（`branch:main`）。旧会话因此零迁移：它们没有这份 sidecar，读出来就是
  全部消息，且**一个字节都不会多出键**（默认分支的写入不盖章）；
* 一个回合在开跑那一刻**取一个 runId 并绑定当时的活动分支**（`bind_run`）。之后这一回合的
  消息无论多晚落盘，盖的都还是那条分支（`stamp_for_write`）——所以"撤回之后旧回合的迟到
  回答"仍属原分支，新分支的读取器一条都看不到它；
* 不属于某一轮的写入（本地指令、迁移导入）没有 runId，盖**现在的活动分支**；
* 分支名读不懂/记录被删 ⇒ 退回活动分支，再退就按默认分支写，**绝不猜着造一条不存在的分支**。

## 写盘失败：内存先赢（与 R2a 同一语义）

分支记录写不进盘（磁盘满、ACL、被占用）时，"已经切到新分支"不能只是一句话——否则下一次
`active_branch()` 又会从盘上读出旧分支，下一轮就写回旧历史了。所以：

* `fork_session` / `set_active` **先**把记录设成进程内的权威副本（`_RECORDS`），**再**写盘；
* `load()` / `active_branch()` / `forks()` / `visible_messages()` / 写路径的盖章全部读这一份
  ⇒ 写盘失败之后，下一轮仍然只写新分支，读侧（提示词 / 面板 / 搜索 / 列表）也只看新分支；
* 写失败的记录进**待写盘队列**（`_PENDING`），`flush_pending()` 在下一次提问、刷新会话列表
  或撤回入口重试；`branch_record_state()` 三态（`saved` / `memory_only` / `absent`）告诉
  调用方该怎么如实说这件事；
* `record_token()` 是这条记录的内存代次，读侧缓存（搜索索引、列表 preview）必须把它算进
  签名——**写盘失败时文件没变**，只看文件签名会让缓存一直给出旧分支的投影；
* 重启（`reset_memory()`）之后内存没了，盘上有什么就是什么：没写进盘的那一步**如实未知**
  （活动分支退回默认分支，可见面退回"全部"这个旧行为）。

## 这一层**不**做的事（见 `evidence/45/RECALL-R2B-B1B2.md`、`RECALL-R2B-B3B4.md`）

* **不做嵌套 fork 的验收**：`parentCut` 仍是在父分支可见面上数的，多层 fork 本批没有反例；
* 不自己取消/等待静止（旧引擎的"运行中撤回 = 先 stop、等真实终态、再 fork"本批没接）；
* 不写草稿、不动文件（那是 R0/R2a 与 `/undo` 的职责）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SIDECAR_SUFFIX = ".branches"
VERSION = 1
#: 没有 fork 过的会话 = 这条分支（不落盘，读到它就是"默认"）。
DEFAULT_BRANCH = "branch:main"
#: 进程内记住多少个回合的"这一轮到哪条分支"（远超一条会话同时可能在飞的回合数）。
MAX_RUN_ENTRIES = 256


def sidecar_path(session_path) -> Path:
    """`<session_id>.json` → `<session_id>.branches`（同一目录，不另立目录）。"""
    path = Path(str(session_path))
    return path.with_name(path.name[: -len(".json")] + SIDECAR_SUFFIX)


@dataclass(frozen=True)
class Fork:
    branch_id: str
    parent_branch_id: str
    #: 父分支上看得到几条（撤回那条消息的位置）。
    parent_cut: int
    #: fork 那一刻 flat 列表有多长：`[parent_cut, branch_start)` 这一段就是"被撤回的消息
    #: 与被撤回那一轮的回答"，它们留在旧分支上、不出现在新分支里。
    branch_start: int = 0
    created_at: str = ""


def branch_id_for(session_id, parent_branch_id, parent_cut) -> str:
    """**确定性**分支 id：同一 (会话, 父分支, 切点) 永远同一个名字（重复点击不会开第二个）。"""
    seed = f"{session_id}\u241f{parent_branch_id}\u241f{int(parent_cut)}".encode("utf-8")
    return "branch:" + hashlib.sha256(seed).hexdigest()[:16]


def load(session_path) -> dict:
    """→ 分支记录（读不到/读坏 ⇒ 空记录 = 默认分支，**不猜**也不抛）。

    **内存先赢**：写盘失败过的那一份记录就住在进程里（`_RECORDS`），它比盘上的旧文件新，
    所以读到的是内存里那一份。逐位相同的返回形状，调用方不必知道差别。
    """
    key = _path_key(session_path)
    remembered = _RECORDS.get(key)
    if remembered is not None:
        forks = [dict(item) for item in remembered.get("forks") or () if isinstance(item, dict)]
        return {"version": VERSION, "active": str(remembered.get("active") or ""),
                "forks": forks}
    path = sidecar_path(session_path)
    # 快路径：绝大多数会话从来没有 fork 过，这条记录根本不存在。先 stat 一次比让
    # `read_text` 抛 `FileNotFoundError` 便宜一个量级（构造带栈的异常约 80 µs，
    # 实测见 `evidence/45/RECALL-R2B-B1B2.md` §性能）。
    if not path.is_file():
        return {"version": VERSION, "active": "", "forks": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": VERSION, "active": "", "forks": []}
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        log.warning("分支记录版本读不懂（按默认分支处理）：%s", path)
        return {"version": VERSION, "active": "", "forks": []}
    forks = [item for item in (raw.get("forks") or []) if isinstance(item, dict)]
    return {"version": VERSION, "active": str(raw.get("active") or ""), "forks": forks}


def _save(session_path, record: dict) -> bool:
    """原子替换（临时文件 + `replace`）；失败只报不改调用方状态。"""
    path = sidecar_path(session_path)
    body = json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(body, encoding="utf-8")
        temporary.replace(path)
    except OSError:
        log.warning("分支记录写不进去（这一轮仍按原分支处理）：%s", path, exc_info=True)
        return False
    return True


def _active_of(record) -> str:
    return str((record or {}).get("active") or "") or DEFAULT_BRANCH


def _forks_of(record) -> tuple[Fork, ...]:
    out = []
    for item in (record or {}).get("forks") or ():
        branch = str(item.get("branchId") or "")
        parent = str(item.get("parentBranchId") or DEFAULT_BRANCH)
        cut = item.get("parentCut")
        if not branch or not isinstance(cut, int) or cut < 0:
            continue
        start = item.get("branchStart")
        out.append(Fork(branch, parent, int(cut),
                        int(start) if isinstance(start, int) and start >= int(cut) else int(cut),
                        str(item.get("createdAt") or "")))
    return tuple(out)


def active_branch(session_path) -> str:
    """这条会话**现在接着往哪儿写**（没 fork 过就是 `DEFAULT_BRANCH`）。"""
    return _active_of(load(session_path))


def forks(session_path) -> tuple[Fork, ...]:
    """→ 全部 fork（按写入顺序；append-only，旧的先）。"""
    return _forks_of(load(session_path))


# ---------------------------------------------------------------- 回合身份（B1）
#: `(会话文件, runId) → 这一回合开跑那一刻的活动分支`。进程内、不落盘：重启之后
#: 那一轮本来就不在了，落盘只会留下一份"以后没有人认领"的映射。
_RUN_BRANCH: dict[tuple[str, str], str] = {}


def _run_key(session_path, run_id) -> tuple[str, str]:
    return str(Path(str(session_path))), str(run_id or "")


def bind_run(session_path, run_id, branch_id) -> str:
    """这一回合开跑：把 `runId` 绑到**此刻**的活动分支，返回绑上去的那条。"""
    key = _run_key(session_path, run_id)
    if not key[1]:
        return ""
    branch = str(branch_id or "") or DEFAULT_BRANCH
    _RUN_BRANCH[key] = branch
    while len(_RUN_BRANCH) > MAX_RUN_ENTRIES:
        _RUN_BRANCH.pop(next(iter(_RUN_BRANCH)))
    return branch


def branch_for_run(session_path, run_id) -> str:
    """这一回合开跑时绑的分支；没登记过（重启/不是助手回合）返回空串。"""
    return _RUN_BRANCH.get(_run_key(session_path, run_id), "")


def forget_runs() -> None:
    """测试用：清空回合绑定（模拟重启）。"""
    _RUN_BRANCH.clear()


# ---------------------------------------------------------------- 逐消息归属（B1）
def message_branch(message) -> str:
    """一条消息属于哪条分支：`ChatMessage.branch_id` / 原始字典的 `branch_id`；缺键 = 默认。"""
    if isinstance(message, dict):
        value = message.get("branch_id") or message.get("branchId") or ""
    else:
        value = getattr(message, "branch_id", "")
    return str(value or "") or DEFAULT_BRANCH


def _stamp(message, branch_id) -> bool:
    """把分支写在消息上（对象 → 属性；字典 → 键）。写不进去只报不改语义。"""
    try:
        if isinstance(message, dict):
            message["branch_id"] = str(branch_id)
        else:
            message.branch_id = str(branch_id)
    except (AttributeError, TypeError):
        log.warning("这条消息盖不上分支（按默认分支处理）：%r", type(message))
        return False
    return True


def stamp_for_write(session_path, messages, *, run_id="") -> str:
    """给即将落盘的这一批消息盖上它们所属的分支，返回用的是哪条。

    * 分支 = 该 `runId` 开跑时绑定的那条 —— **迟到回答因此仍属原分支**；
    * 没有 runId（本地指令/迁移导入这类"不属于某一轮"的写入）⇒ 现在的活动分支；
    * 分支名不认识（记录被删/换成别的会话）⇒ 退回活动分支，再不行按默认分支；
    * **默认分支不写键**：没 fork 过的会话字节逐位不变，旧消息缺键本来就等于默认分支。
    """
    path = Path(str(session_path))
    record = load(path)                       # 一次读：活动指针与 fork 表来自同一份快照
    known = {item.branch_id for item in _forks_of(record)}
    branch = branch_for_run(path, run_id) or _active_of(record)
    if branch != DEFAULT_BRANCH and branch not in known:
        branch = _active_of(record)
        if branch != DEFAULT_BRANCH and branch not in known:
            log.warning("这条消息的分支记录已经不存在（按默认分支写入）：%s", branch)
            branch = DEFAULT_BRANCH
    if branch == DEFAULT_BRANCH:
        return DEFAULT_BRANCH
    for message in messages or ():
        _stamp(message, branch)
    return branch


# ---------------------------------------------------------------- 内存先赢（与 R2a 同语义）
#: 进程内的**权威副本**：`会话路径 → 记录`。写盘失败时它就是真相——否则"已切到新分支"
#: 只是一句话（下一次 `active_branch()` 又会从盘上读出旧分支，下一轮就写回旧历史了）。
_RECORDS: dict[str, dict] = {}
#: 记住了但**没写进盘**的那些（下一次提问 / 刷新列表 / 撤回时补写）。
_PENDING: set[str] = set()
#: 每条会话的记录代次：读侧缓存（搜索索引、列表 preview）必须把它算进签名，否则
#: "写盘失败 ⇒ 文件没变"会让缓存一直给出旧分支的投影。
_TOKENS: dict[str, int] = {}
#: 内存里最多留多少条记录（只在**不待写盘**的里面淘汰，待写盘的一条都不丢）。
MAX_MEMORY_RECORDS = 256


def _path_key(session_path) -> str:
    return str(Path(str(session_path)))


def record_token(session_path) -> int:
    """这条会话的记录代次（内存或磁盘的记录每变一次就 +1）。"""
    return _TOKENS.get(_path_key(session_path), 0)


def _bump(session_path) -> None:
    key = _path_key(session_path)
    _TOKENS[key] = _TOKENS.get(key, 0) + 1


def _remember(session_path, record: dict) -> None:
    """把这份记录设成进程内的权威副本（不落盘；落盘由 `_save_or_queue` 决定）。"""
    key = _path_key(session_path)
    _RECORDS[key] = {"version": VERSION,
                     "active": str(record.get("active") or ""),
                     "forks": [dict(item) for item in record.get("forks") or ()]}
    _bump(session_path)
    while len(_RECORDS) > MAX_MEMORY_RECORDS:
        victim = next((item for item in _RECORDS if item not in _PENDING), None)
        if victim is None:
            return                       # 全是待写盘的：宁可超限也不丢
        _RECORDS.pop(victim, None)


def _save_or_queue(session_path, record: dict) -> bool:
    """先记住再写盘；写不进去就留在待写盘队列里（**内存仍然算数**）。"""
    key = _path_key(session_path)
    _remember(session_path, record)
    if _save(session_path, record):
        _PENDING.discard(key)
        return True
    _PENDING.add(key)
    return False


def branch_record_state(session_path) -> str:
    """这条会话的分支记录在哪：``saved`` / ``memory_only`` / ``absent``（与 R2a 同三态）。"""
    key = _path_key(session_path)
    if key in _PENDING:
        return "memory_only"
    if key in _RECORDS or sidecar_path(session_path).is_file():
        return "saved"
    return "absent"


def flush_pending(session_path=None) -> int:
    """把"只在内存里"的记录补写进盘（下一次提问 / 刷新列表 / 撤回时顺手重试）。

    返回这次补写成功了几条。写不进去就原样留着——**绝不**因此把内存里的新分支丢掉。
    """
    keys = [_path_key(session_path)] if session_path is not None else list(_PENDING)
    written = 0
    for key in keys:
        if key not in _PENDING:
            continue
        record = _RECORDS.get(key)
        if record is None:
            _PENDING.discard(key)
            continue
        if not Path(key).is_file():
            # 会话本身已经被删了（`SessionStore.delete` 连 sidecar 一起删）：这条待写记录
            # 没有意义，别把它写回去——否则"删掉的会话"会在下一次刷新时多出一个孤儿 sidecar。
            log.info("会话已经不在，丢掉这条待写分支记录：%s", key)
            _PENDING.discard(key)
            _RECORDS.pop(key, None)
            continue
        if _save(key, record):
            _PENDING.discard(key)
            written += 1
    return written


def sessions_with_records() -> set:
    """进程内已经记住（含**只在内存里**）的会话 id 集合。

    读侧（列表 preview）用磁盘枚举找"哪些会话有分支记录"，但写盘失败时那条记录只住在内存
    里——只看磁盘就会漏掉它，把被撤回那句继续当标题显示。
    """
    return {Path(key).stem for key in (*_RECORDS, *_PENDING)}


def reset_memory() -> None:
    """测试/排障用：丢掉进程内的权威副本（**模拟重启**——盘上的才是真相）。"""
    for key in list(_TOKENS):
        _TOKENS[key] += 1                # 代次也前进：读侧缓存不会因"回到 0"而撞上旧键
    _RECORDS.clear()
    _PENDING.clear()


def fork_session(session_path, session_id, parent_cut, *, flat_length=0) -> tuple[str, bool]:
    """在**当前活动分支**的 `parent_cut` 处开一个新分支，并把它设成活动分支。

    返回 ``(branchId, 是否新写了一条记录)``：重复调用（同一个切点）命名同一个分支、
    不追加第二条记录——和 Harness 侧 `turn.recall` 的幂等同一条规矩。

    **写盘失败不改变"已经切过去了"这件事**：记录进内存 + 待写盘队列（`_save_or_queue`），
    `active_branch()` / `visible_messages()` / 写路径的盖章都按内存那一份走；`_save` 的
    返回值不在这里吞掉——调用方用 `branch_record_state()` 决定怎么说这件事。
    """
    cut = max(0, int(parent_cut))
    parent = active_branch(session_path)
    branch = branch_id_for(session_id, parent, cut)
    record = load(session_path)
    existing = {str(item.get("branchId") or "") for item in record.get("forks") or ()}
    # 幂等按**同一父分支 + 同一切点**判：重复点击不许在同一条分支上再开一条。
    same = next((item for item in record.get("forks") or ()
                 if str(item.get("parentBranchId") or "") == parent
                 and int(item.get("parentCut") or 0) == cut), None)
    if same is not None:
        record["active"] = str(same.get("branchId") or "")
        _save_or_queue(session_path, record)
        return str(same.get("branchId") or ""), False
    record["active"] = branch
    if branch in existing:
        _save_or_queue(session_path, record)
        return branch, False
    record.setdefault("forks", []).append({
        "branchId": branch,
        "parentBranchId": parent,
        "parentCut": cut,
        "branchStart": max(cut, int(flat_length or 0)),
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    _save_or_queue(session_path, record)
    return branch, True


def set_active(session_path, branch_id) -> bool:
    """切回某条已有分支（用户在多条分支之间走）。不存在的分支名一律拒绝。"""
    branch = str(branch_id or "")
    if not branch:
        return False
    known = {item.branch_id for item in forks(session_path)} | {DEFAULT_BRANCH}
    if branch not in known:
        return False
    record = load(session_path)
    record["active"] = "" if branch == DEFAULT_BRANCH else branch
    return _save_or_queue(session_path, record)


def _cut_of(session_path, branch_id, table) -> int | None:
    if branch_id == DEFAULT_BRANCH:
        return None
    item = table.get(branch_id)
    return None if item is None else item.parent_cut


def visible_messages(session_path, messages, *, branch_id: str = "") -> list:
    """**唯一读取器**：这条分支看得到的消息（沿父链依次切 + 只看自己这一段）。

    归属按消息自己的 `branch_id` 判（缺键 = 默认分支）：所以撤回之后才落盘的**旧分支**
    迟到消息不会混进新分支。没有分支记录（旧会话）⇒ 原样全部消息，一条不差。
    """
    record = load(session_path)               # 一次读：活动指针与 fork 表同一份快照
    table = {item.branch_id: item for item in _forks_of(record)}
    branch = str(branch_id or "") or _active_of(record)
    if branch == DEFAULT_BRANCH:
        return [m for m in messages if message_branch(m) == DEFAULT_BRANCH]
    if branch not in table:
        return list(messages)          # 不认识的分支名：退回"看得到全部"这个旧行为
    chain = []
    seen = set()
    cursor = branch
    while cursor != DEFAULT_BRANCH and cursor in table and cursor not in seen:
        seen.add(cursor)
        chain.append(table[cursor])
        cursor = table[cursor].parent_branch_id
    if not chain:                      # 记录坏了：按"看得到全部"这个旧行为处理，不猜着删
        return list(messages)

    # 递归投影：`visible(branch) = visible(parent)[:parentCut] + 自己的尾巴`。
    # 切点是在**父分支的可见面**上数的，不是 flat 的下标；尾巴按 `branch_id` 归属过滤
    # ——父分支的迟到消息即使排在 `branchStart` 之后也不进来。
    def project(name, seen_branches=None):
        seen_branches = set() if seen_branches is None else seen_branches
        if name == DEFAULT_BRANCH:
            return [m for m in messages if message_branch(m) == DEFAULT_BRANCH]
        if name not in table or name in seen_branches:
            return list(messages)
        seen_branches.add(name)
        item = table[name]
        head = project(item.parent_branch_id, seen_branches)[: item.parent_cut]
        head.extend(m for m in list(messages)[max(item.parent_cut, item.branch_start):]
                    if message_branch(m) == name)
        return head

    return project(branch)


__all__ = [
    "DEFAULT_BRANCH",
    "Fork",
    "MAX_MEMORY_RECORDS",
    "MAX_RUN_ENTRIES",
    "SIDECAR_SUFFIX",
    "active_branch",
    "bind_run",
    "branch_for_run",
    "branch_id_for",
    "branch_record_state",
    "flush_pending",
    "forget_runs",
    "fork_session",
    "forks",
    "load",
    "message_branch",
    "record_token",
    "reset_memory",
    "sessions_with_records",
    "set_active",
    "sidecar_path",
    "stamp_for_write",
    "visible_messages",
]
