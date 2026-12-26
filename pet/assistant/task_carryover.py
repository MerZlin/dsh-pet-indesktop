"""跨回合留在坞里的后台（`detached`）子任务：谁还要读、读谁、按什么身份读。

## 为什么需要这一层

`task.list` 是按**父回合**核对所有权的（`pet/harness_client/client.py::list_tasks`：服务端
拿 `parentTurnId` + `parentSessionId` 判，跨会话一律 `-32042 not_your_child`）。所以一条
`detached` 子任务（用户开着鱼群授权派出去的后台活）在父回合结束之后只剩一条路能读到它的
真实结局：用**它出生时那个父回合的身份**再问一次。

坞里的行是帧驱动的（没有轮询器）：帧里只读**缓存**，读取本身是一次后台 `task.list`
（同一时刻至多一条，不阻塞界面），答案回来按回合合并——老回合的 child 不在当前回合那份
列表里，行留在缓存里等它那一回合的答案。这一层只回答纯函数式的问题，RPC 仍由
`harness_lane` 用现成的通道在后台发：

* :func:`carried` —— 哪些行还该留在坞里、并且还要按原父身份继续读（`detached` 且还在跑
  或排队）；
* :func:`parents` —— 还要替哪几个**已经结束**的父回合再问一次（回合 → 身份）；
* :func:`merge` —— 当前回合那份列表与续读到的行并成一份（同一 `taskId` 以当前回合为准）；
* :class:`Snapshot` —— 一份列表答案 + 它派发那一刻的**帧事实代次**：读它之后又来过新事实
  的那几条 child，列表对它们不再有发言权（当前帧优先），其余照旧采用；
* :func:`apply_facts` —— 被新帧事实作废的那几条，状态取事实、身份与预算沿用已知行。

另外两条规则也住这里，因为它们与"后台活不许被回合边界抹掉"是同一件事：

* :func:`parent_of` —— 一条 child 的读身份：原父回合不随新回合变。这一帧没有它的
  `task.spawn`（换回合之后就是这样）时，`parent_turn` 只是**当前帧**的回合，不许拿它覆盖
  已经记下的原父回合；
* :func:`collapse_allowed` —— 「终态空视图整块收起」必须放行这些行：终端视图里确实一个
  子任务都没有时才收，缓存里还有后台活时不收。

一行都读不懂时这些函数只回答"没有"，不猜。零 Qt、零 RPC。
"""

from __future__ import annotations

from dataclasses import replace


def carried(rows) -> tuple:
    """还要留在坞里、并且还要按原父身份继续读的行。

    只认 `detached` 且仍在跑/排队的行：这就是"父回合结束既不等它也不取消它"的那一批。
    一旦它自己收尾（`committed`/`failed`/…），它的结局已经由上一帧读回来、留在缓存里，
    再问一次也没有新事实——所以不无限期地替它读下去。
    """
    out = []
    for row in rows or ():
        if not getattr(row, "detached", False):
            continue
        if not str(getattr(row, "task_id", "") or ""):
            continue
        if getattr(row, "is_live", False) or getattr(row, "is_queued", False):
            out.append(row)
    return tuple(out)


def parents(carried_rows, known, *, live_turn: str = "") -> dict:
    """`turn_id -> identity`：还要替哪些**已经结束**的父回合再问一次 `task.list`。

    `known` 是坞自己记的原父映射（`taskId -> (identity, turnId)`，见
    `harness_lane._child_parents`）。当前回合已经问过的那一份不重复：`live_turn` 相等就跳过。
    没有身份（老服务端 / 从没读到过结构化行）的回合问不出口，这里也不编一个。
    """
    wanted: dict = {}
    for row in carried_rows or ():
        identity, turn_id = known.get(getattr(row, "task_id", ""), (None, ""))
        if identity is None or not str(turn_id or ""):
            continue
        turn_id = str(turn_id)
        if turn_id == str(live_turn or ""):
            continue
        wanted.setdefault(turn_id, identity)
    return wanted


def merge(primary, extra) -> list:
    """当前回合那份列表 + 老回合续读到的行（同一个 `taskId` 以**当前回合**那份为准）。"""
    rows: list = []
    seen = set()
    for row in tuple(primary or ()) + tuple(extra or ()):
        task_id = str(getattr(row, "task_id", "") or "")
        if task_id:
            if task_id in seen:
                continue
            seen.add(task_id)
        rows.append(row)
    return rows


class Snapshot:
    """一份 `task.list` 的答案，与它**派发那一刻**已经记到第几条帧事实。

    列表是某一刻的答案，而父回合的帧里还会继续来 `task.spawn` / `task.read` /
    `task.cancel` 事实。`clock` 记的是派发这一刻的全局事实代次：某条 child 在那之后又
    来过新事实（它的代次大于 `clock`），这一份列表对它就**不再有发言权**——当前帧说得算。

    逐条判而不是整份作废：一条 child 的新事实不该把同一次读取里别条 child 的结局一起丢掉
    （那正是"非连续 turn 合并不丢 result"要保住的东西）。
    """

    __slots__ = ("rows", "clock", "identity")

    def __init__(self, rows=(), *, clock: int = 0, identity=None) -> None:
        self.rows = tuple(rows or ())
        self.clock = int(clock or 0)
        #: 问这一份列表时用的身份（原父回合自己的那份）。只从列表里认识的 child 靠它
        #: 记下自己出生那一回合的读身份，不拿当前回合去顶。
        self.identity = identity

    def fresh(self, seq) -> tuple:
        """读它之后没有新帧事实的行：还能当权威的那几条。"""
        return tuple(row for row in self.rows
                     if int(seq.get(_task_id(row), 0)) <= self.clock)

    def stale(self, seq) -> tuple:
        """读它之后又来过新帧事实的 child id：列表对它们不再有发言权。"""
        out = []
        for row in self.rows:
            task_id = _task_id(row)
            if task_id and int(seq.get(task_id, 0)) > self.clock:
                out.append(task_id)
        return tuple(dict.fromkeys(out))


def _task_id(row) -> str:
    return str(getattr(row, "task_id", "") or "")


def apply_facts(rows, facts, *, task_ids=()) -> tuple:
    """把这一帧的事实行盖到同名行上：**状态取事实**，身份/预算/后台标记沿用已知行。

    `rows` 是这一帧已经算好的树（列表答案 + 已知行），`facts` 是 `fold` 出来的行，只盖
    `task_ids` 里那几条（读过列表之后又来过新事实的 child）。为什么不能把事实行直接塞进
    `task.list` 那一份：两边的行形状不同（前者只有摘要里的几格，后者带原父回合/预算/
    `detached`），而且 `reconcile` 的状态判据只认服务端那一份。这里只换"会变"的那几格，
    其余字段原样留着——`detached` 丢了，后台 child 就会被下一帧当成"没人回报"。
    """
    wanted = set(task_ids or ())
    if not wanted:
        return tuple(rows or ())
    fact_by_id = {}
    for row in facts or ():
        task_id = _task_id(row)
        if task_id and task_id in wanted:
            fact_by_id[task_id] = row
    if not fact_by_id:
        return tuple(rows or ())
    out: list = []
    seen = set()
    for row in rows or ():
        task_id = _task_id(row)
        fact = fact_by_id.get(task_id)
        if fact is None:
            out.append(row)
            continue
        seen.add(task_id)
        operations = tuple(dict.fromkeys(tuple(row.operations) + tuple(fact.operations)))
        out.append(replace(
            row,
            status=fact.status,
            note=fact.note or row.note,
            cancel_requested=row.cancel_requested or fact.cancel_requested,
            operations=operations,
            detail_key=fact.detail_key or row.detail_key,
            result_revision=max(int(row.result_revision or 0),
                                int(fact.result_revision or 0)),
            progress_note=fact.progress_note or row.progress_note,
            progress_at=fact.progress_at or row.progress_at,
        ))
    for task_id, fact in fact_by_id.items():
        if task_id not in seen:
            out.append(fact)
    out.sort(key=lambda item: getattr(item, "order", 0))
    return tuple(out)


def parent_of(previous, inferred, identity, identity_turn: str):
    """一条 child 的读身份：原父回合不随新回合变，已记下的身份不被覆盖。

    `inferred` 是这一帧推出来的出生回合（`task.spawn` 所在回合，或列表答案所属回合）；
    `identity` 是**那个回合自己的**读身份，`identity_turn` 是它对应的回合 id。调用方
    不许拿当前活回合的身份去顶别的回合（服务端按 `parentTurnId + session + branch` 核对
    所有权，顶错了就是 `-32042`）。

    四种情形：

    * 已经记过好几条原父回合，而这一帧推出来的 `inferred` 是另一个回合 —— 这一帧没有它的
      `task.spawn`（换回合之后就是这样），推断值只是"这一帧的回合"，不许覆盖原父回合；
    * 已经记下身份、而且就是这一回合 —— 记下的那一份说了算（换连线/换引擎也不换出生身份）；
    * 这一回合的身份现在知道了（活回合自己的 / 列表答案带回来的 / 历史视图推出来的）——
      补上它；
    * 其余情形沿用记下的那一份；一份都没有时只留回合 id，身份等下一次有答案再补。
    """
    previous_turn = str(previous[1] or "") if previous is not None else ""
    inferred = str(inferred or "")
    if previous is not None and previous_turn and previous_turn != inferred:
        return previous
    if previous is not None and previous[0] is not None and previous_turn == inferred:
        return previous
    if identity is not None and str(identity_turn or "") == inferred:
        return (identity, inferred)
    if previous is not None and previous_turn == inferred:
        return previous
    return (None, inferred)


def collapse_allowed(rows, *, parent_terminal: bool, folded, canonical) -> bool:
    """「终态空视图整块收起」能不能收：只有真的一个子任务都没有时才收。

    三个条件缺一不可：这是终态视图、这一帧没有摘要事实、也没有结构化缓存。
    **另外还要 `rows` 里一条后台活都没有**——那是已经知道存在、只是父回合结束了的 child，
    收起就是把用户唯一能看见它的地方摘掉。
    """
    if not parent_terminal:
        return False
    if folded or canonical:
        return False
    return not carried(rows)
