# -*- coding: utf-8 -*-
"""聊天会话持久化：读穿 pending 的异步写盘（B8 进程内版）。

设计要点（复审档案 _plan/REVIEW_B8*.md 的全部教训）：
- 写盘（json 落盘 + fsync + atomic replace）在串行后台 worker 线程执行，
  GUI 线程只负责把 session 序列化成字节快照并提交——worker 绝不触碰可变 session 对象；
- 同一路径的连续写合并（流式 delta 只落最终快照）；
- **一个 work item = 一次原子批量提交**：save()/delete() 把会话文件与它的 sidecar
  作为**同一个** item 入队，worker 在同一回合内依次落盘，读侧不会看到「会话是新
  的、sidecar 还是旧的」这种撕裂（pending 查询按 item 粒度覆盖两条路径）。
  两次落盘之间被 kill -9 仍会留下半截状态——那是崩溃边界，不是正常操作路径；
- **读穿 pending**：load()/list() 先看未落盘的快照，read-your-writes 语义与旧同步版一致，
  既有调用方（保存后立刻 load/list）无需改动；
- flush() 诚实：有未上报的写失败/超时一律返回 False（失败被下一次 flush 上报后清零，
  保证每个失败至少被上报一次）；save()/delete() 在 writer 关闭后返回 False（拒绝可观测）；
- close() 幂等且粘滞：先 flush 再停线程，重复 close 不覆盖第一次的结果；
- 崩溃安全与旧版一致（tmp + fsync + os.replace）；进程被 kill -9 时未落盘快照丢失
  （窗口 ≈毫秒级，worker 连续消费无人工延迟）——已知权衡，写在这里；
- 不做任何跨进程协调（多实例靠 instance_id 分目录隔离，那是既有机制）。
- 会话旁挂一个机器生成的 sidecar（`<session_id>.meta`，与 `.json` 同一个原子
  work item 提交、成对删除）：列表路径只读它，一条消息都不反序列化；缺 sidecar 的
  旧会话整份解析一次并补写（自愈迁移，补写前复核读时的文件签名）；sidecar 损坏
  （解析失败/缺字段/**字段类型不对**）则同样回退整份解析再补写。
- sidecar **不在 `*.json` 命名空间里**（后缀是 `.meta`，不是 `.meta.json`）：旧名字
  会让只认 `*.json` 的旧 `list()`（4.4.0 回退）把 sidecar 当空会话列出幻影行。
  上一版留下的 `.meta.json` 由 `list_meta` 就地面名迁移（mtime 保留，陈旧判据照旧）。
  改名由 worker 异步执行，读侧按**磁盘此刻的形状**选名字：旧名读不到就再读新名，
  不为一次（可能已经生效的）改名退回整份解析（第五轮复核 `NEW_MOVE_READ_FULL_PARSE`）。
  但 `.meta.json` 与「id 以 `.meta` 结尾的会话」同形，**只按内容判定**（`_looks_like_sidecar`，
  破坏性改名/删除前再复核一次）：有了兄弟 `<id>.json` 也不能推定它是派生物，否则
  两个真实会话共存时会删掉后者的正文。内容像真实会话就留在旧名字上不迁移。
- pending 路径的 id 归一同样只认当前命名（`<id>.json` 会话、`<id>.meta` sidecar）：
  `x.meta.json` 属于会话 `x.meta`，而不是 `x` 的 sidecar（旧后缀规则只属于迁移层）。
- **读穿 pending 只投影内容型操作**：显式删除（payload None 且没有 guard）是墓碑，读侧
  立即当它不存在；条件维护（旧名改名/丢弃、孤儿清理）的 payload 同样是 None，但 guard
  要等 worker 执行点才跑，在此之前磁盘正文仍是唯一真相——读侧对它必须无意见，否则
  「登记了清理、还没执行」这段时间里 `load()` 返回 None、列表少一行、`append` 拒写
  （第五轮复核 `NEW_GUARDED_PENDING_MASKS_REAL`）。读侧因此一律取 `pending_ops()`
  的有类型快照（`_PendingOp.guarded`），不要用只有 payload 的视图。
- `flush` 等的是**序号水印**，不是完成数量：每条**路径级操作**带一个提交序号，被吸收
  （同路径重新提交）的旧操作把序号义务整个搬给新操作，flush 等到「序号 ≤ 调用时水印
  的全部操作落盘」才返回。计数版会被无关条目/无关路径的完成在数量上抵消，导致接管者
  一个字节都没写就放行（第四轮复核补齐了「部分吸收」这一半：义务必须在 op 上，item
  上会被留下来的另一条路径算作结清）。
- 破坏性清理（旧名 sidecar 迁移的删除/改名、孤儿 sidecar 删除）**也走同一个 writer
  队列**，且复核（内容是不是 sidecar、会话文件还在不在、目标名字有没有被占）搬进
  worker 执行点：提交侧的判断与真正的 unlink 之间隔着整趟列表逻辑，期间的保存会落在
  同一条路径上，删掉的就是刚保存的正文。路径已有保存在飞时这类操作根本不登记。
- sidecar 陈旧性有判据：快路径要求 sidecar 的 `st_mtime_ns >= 会话 json 的`（同一
  批写入 json 在前、sidecar 在后，正常恒成立）。瞬时写失败/崩溃半截留下的旧
  sidecar 因此不会被永久采信——不成立就按「没有 sidecar」整份解析并补写。
  会话文件已经不在的孤儿 sidecar 由 `list_meta` 顺手删掉。
- 共享 writer 注册表与永久关闭屏障收编进 `_WriterRegistry`（N2a）：模块级
  函数只是委托给模块底部单例 `_registry` 的薄壳，公开重置接口
  `reset_writers_for_tests()` 供测试隔离（conftest 不再触碰 `_shutdown` 私有）。
- **活动时间线记账**（2026-10-23 从 agent v1 分支移植到本批处理骨架上，是两套设计
  合并的唯一新代码）：每次内容提交在**提交锁内**领一个「活动提交序号」并取一次
  ``time.time()``，两者随 payload 一起钉在那次提交的 ``_Op`` 上——读侧
  （``agent_sync`` 选主会话）要把「还没落盘的」与「已落盘的」混排成一条时间线，
  要求的正是「这份字节是哪一次提交、什么时刻」。序号在**写盘成功时**按 op 上记的
  那笔入账（``written_activity``），不是写完再回查当前值。活动序号与 ``flush`` 的
  操作义务序号是两套口径，互不替代；worker 也按活动提交序号升序消费 work item，
  否则「最终落盘顺序 == 最后提交顺序」不成立，mtime 兜底路径会挑错会话。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .. import platform_facts
from .models import ChatSession, utc_now
from .roleplay_state import merge_with_disk, sync_session

log = logging.getLogger("dsh-pet-standalone")

#: sidecar 文件名后缀：会话 ``<session_id>.json`` 旁边的 ``<session_id>.meta``。
#: **故意不带 ``.json``**：4.4.0 的 ``list()`` 把目录里每个 ``*.json`` 当会话，sidecar
#: 用 ``.meta.json`` 时侧栏会多出一行空会话（幻影行），在那一行里发消息还会覆盖真实
#: 会话文件。后缀换成 ``.meta`` 后 ``*.json`` 只剩会话本身。
_META_SUFFIX = ".meta"
#: 上一版（4.4.1 中期）的 sidecar 后缀，只在迁移时读：见到就改名成 ``.meta``。
_LEGACY_META_SUFFIX = ".meta.json"
#: sidecar 的必需字段：本模块全量写出，少一个（或类型不对）就当损坏回退全量解析。
_META_FIELDS = frozenset({
    "session_id", "character_id", "created_at", "updated_at",
    "custom_title", "pinned", "preview", "message_count",
})
#: pending 快照里「这个文件不在待写队列」的哨兵——与「待删（payload 为 None）」区分。
_MISSING = object()
#: 会话目录里与会话同放、但不属于会话命名空间的保留文件名（小写比较）：
#: ``memory.json`` 是对话全局记忆；``recall-branches.json`` 是
#: ``pet/assistant/message_recall.py::BRANCHES_FILE`` 的撤回分支登记表。
#: 核心侧不能反向 import 助手模块，字面量在这里收口，测试钉住它与
#: ``message_recall.BRANCHES_FILE`` 一致。
_RESERVED_SESSION_FILES = frozenset({'memory.json', 'recall-branches.json'})

#: 交付票据保留的失败序号窗口（按操作序号算）。票据生命周期就是一轮对话的几秒，
#: 2048 足够覆盖任何在飞的屏障；更旧的票据按"保守失败"处理（见 `ticket_state`）。
FAIL_WINDOW = 2048


@dataclass(frozen=True)
class SessionMeta:
    """会话列表用的轻量元信息（**不含消息体**）。

    字段覆盖列表路径的全部用途（标题 ``_short_title``、时间分组、置顶、
    选中比较），``session_id`` 取文件名（存储键，``load()`` 认的就是它）。

    ``preview`` 是「第一条非空 user 消息」原文：列表在没有自定义标题时靠它
    还原与全量解析完全一样的标题，因此不必为了标题反序列化所有消息。
    ``message_count`` 是**写侧记账**：写 sidecar 那一刻的消息条数，读侧只用它校验
    sidecar 是否自洽（类型/非负），列表路径不消费它，没有展示用途。
    """

    session_id: str
    character_id: str
    created_at: str
    updated_at: str
    custom_title: str = ""
    pinned: bool = False
    preview: str = ""
    message_count: int = 0
    workspace: str = ""


def _meta_path(path: Path) -> Path:
    """会话文件 → 旁边的 sidecar 路径（``s1.json`` → ``s1.meta``）。"""
    return path.with_name(path.stem + _META_SUFFIX)


def _is_sidecar(path: Path) -> bool:
    """``*.meta`` 是 sidecar，不是会话（扫目录列会话时必须跳过）。"""
    return path.name.endswith(_META_SUFFIX)


def _meta_to_dict(meta: SessionMeta) -> dict:
    """sidecar 的落盘形状（字段固定，读侧按 ``_META_FIELDS`` 校验）。"""
    data = {
        "session_id": meta.session_id,
        "character_id": meta.character_id,
        "created_at": meta.created_at,
        "updated_at": meta.updated_at,
        "custom_title": meta.custom_title,
        "pinned": bool(meta.pinned),
        "preview": meta.preview,
        "message_count": int(meta.message_count),
    }
    if meta.workspace:
        data["workspace"] = meta.workspace
    return data


def _meta_to_bytes(meta: SessionMeta) -> bytes:
    return json.dumps(_meta_to_dict(meta), ensure_ascii=False, indent=2).encode("utf-8")


def _require_str(value, field: str) -> str:
    """sidecar 的字符串字段：非 str 一律当损坏（不做 ``str()`` 强转）。

    强转是错的：``custom_title={"bad": 1}`` 会被安静地转成 ``"{'bad': 1}"`` 显示在
    标题行上，``None`` 会被当成空标题——两种都把「文件坏了」伪装成正常数据。
    """
    if not isinstance(value, str):
        raise TypeError(f"sidecar 字段 {field} 不是字符串: {type(value).__name__}")
    return value


def _require_bool(value, field: str) -> bool:
    """sidecar 的布尔字段：只认 JSON true/false。

    ``pinned="false"`` 走 ``bool()`` 会变成 True（非空字符串为真），置顶状态就反了。
    """
    if not isinstance(value, bool):
        raise TypeError(f"sidecar 字段 {field} 不是布尔值: {type(value).__name__}")
    return value


def _require_count(value, field: str) -> int:
    """sidecar 的计数字段：非负有限 int。

    ``1e309`` 解析成 ``inf``，``int(inf)`` 抛 OverflowError 而不是 ValueError——不校验
    就会让一条坏 sidecar 把整个会话列表打崩；``True``/``1.0`` 也不是写侧的形状。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"sidecar 字段 {field} 不是整数: {type(value).__name__}")
    if value < 0:
        raise ValueError(f"sidecar 字段 {field} 为负: {value}")
    return value


def _meta_from_sidecar(raw: bytes, session_id: str) -> SessionMeta | None:
    """sidecar 字节 → 元信息；解析失败/缺字段/字段类型不对一律 None（=损坏）。

    None 就是「这个 sidecar 不可信」，由调用方回退全量解析并补写。机器生成的
    文件正常走不到这里，手改、半截写入、上一版格式才会。

    **逐字段按类型校验**，不做任何 ``str()``/``bool()``/``int()`` 强转：强转把坏数据
    洗成看起来正常的值（``pinned="false"`` → True、``custom_title={"bad":1}`` →
    ``"{'bad': 1}"``），列表就安静地显示错误内容；``int(inf)`` 还会抛
    OverflowError 中断整个列表加载。校验期间的全部异常
    （``ValueError``/``TypeError``/``OverflowError``）都在这里收口成 None。
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not _META_FIELDS <= set(data):
        return None
    try:
        return SessionMeta(
            session_id=session_id,  # 存储键以文件名为准：load() 认的就是它
            character_id=_require_str(data["character_id"], "character_id"),
            created_at=_require_str(data["created_at"], "created_at"),
            updated_at=_require_str(data["updated_at"], "updated_at"),
            custom_title=_require_str(data["custom_title"], "custom_title"),
            pinned=_require_bool(data["pinned"], "pinned"),
            preview=_require_str(data["preview"], "preview"),
            message_count=_require_count(data["message_count"], "message_count"),
            workspace=_require_str(data["workspace"], "workspace") if "workspace" in data else "",
        )
    except (ValueError, TypeError, OverflowError):
        return None


def _meta_from_session(session: ChatSession, session_id: str) -> SessionMeta:
    preview = ""
    for message in session.messages:
        if message.role == "user" and str(message.content).strip():
            preview = str(message.content)
            break
    return SessionMeta(
        session_id=session_id,
        character_id=str(session.character_id),
        created_at=str(session.created_at),
        updated_at=str(session.updated_at),
        custom_title=str(session.custom_title or ""),
        pinned=bool(session.pinned),
        preview=preview,
        message_count=len(session.messages),
        workspace=str(getattr(session, "workspace", "") or ""),
    )


def _meta_from_payload(raw: bytes, session_id: str) -> SessionMeta | None:
    """会话文件字节 → 元信息；解析不出返回 None（**整份**解析，唯一慢路径）。

    这条慢路径只该在两种情况被走到：旧会话没有 sidecar（迁移一次），或 sidecar
    损坏/缺失字段（补写一次）。容错与 ``load()`` 同源（同一个
    ``ChatSession.from_dict``），所以列表内容与随后的 ``load()`` 一致。
    """
    try:
        session = ChatSession.from_dict(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError, KeyError, TypeError, OverflowError):
        return None
    return _meta_from_session(session, session_id)


def _file_signature(path: Path) -> tuple[int, int, int] | None:
    """会话文件的 stat 签名（mtime_ns + size + inode）；不存在/读不到 → None。

    签名回答的问题只有一个：**「我读到的那一版内容，到现在还是不是这一版」**。
    新保存走 tmp + ``os.replace``，换上来的文件一般三项都是新值：新的 mtime_ns
    （时钟精度足够时）、size 随内容变、inode 随文件换。被删除则直接是 None。
    两种情况都说明此刻补写 sidecar 会写出过期内容。

    这是**概率性**判据，不是绝对证明（2026-10-22 复核指出旧注释说得过满）：
    同一时钟刻度内、大小恰好相同的两次替换，在 ``(mtime_ns, size)`` 上就会撞车；
    inode 只是把窗口再收窄一层——同一个目录里被删掉的 inode 号会被系统复用，
    所以 inode 相同也不保证是同一个文件。反过来说，撞车需要「同一刻度 + 同大小
    + 复用了同一个 inode」三者同时成立，正常保存路径（内容长度几乎总在变）走不到，
    而这里拦的是读-解析-补写之间被另一个窗口写入的竞态。拦不住的极端情况代价与
    「没有签名」相同：补写一次过期 meta，下一次保存即覆盖。

    inode 仍留作防御性超集：无 inode 的文件系统给 0，退化成 (mtime_ns, size)。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))


def _isolate_corrupt(path: Path) -> None:
    """把读不通的会话文件改名隔离（``load()`` 与列表路径共用）；失败静默。"""
    try:
        os.replace(path, path.with_name(f'{path.stem}.corrupt-{int(time.time())}{path.suffix}'))
    except OSError:
        return  # 会话文件都改不了名，sidecar 也别动，留给下次
    try:
        _meta_path(path).unlink(missing_ok=True)  # 派生物：会话没了，别留孤儿 sidecar
    except OSError:
        pass


def _mtime_ns(target) -> int | None:
    """``Path`` 或 ``os.DirEntry`` 的 ``st_mtime_ns``；不存在/读不到给 None。

    DirEntry 的 ``stat()`` 用的是目录枚举时拿到的结果（Windows 上直接来自
    FindFirstFile，不再触盘），所以扫描一遍目录就顺手拿到了全部 mtime——
    陈旧判据因此不需要额外系统调用。
    """
    try:
        return target.stat().st_mtime_ns
    except OSError:
        return None


def _sidecar_is_current(sidecar_mtime_ns: int | None, session_mtime_ns: int | None) -> bool:
    """sidecar 是不是**和当前这份会话文件同一批**写下的那一份（陈旧判据）。

    保存把会话文件与 sidecar 放在同一个 work item 里，worker 先写 ``.json`` 后写
    ``.meta``（见 ``save``），所以正常路径上 sidecar 的 mtime 恒 ``>=`` 会话文件的
    mtime；同一时钟刻度内落盘时二者相等，因此判据是 ``>=`` 而不是 ``>``。

    判据不成立就是陈旧：瞬时写失败（杀软/索引服务占用 sidecar，WinError 32）、
    崩溃停在两个文件之间、手改会话 JSON（标题/置顶改在 json 里）都会造成它。
    旧实现只要 sidecar 能解析就直接采信，于是这几种情况下侧栏永久显示旧标题，
    而 ``load()`` 读的是新正文（probe5 实测：``save`` 返回 True、``load`` 是新标题、
    ``list_meta`` 永远旧标题）。

    任一侧取不到 mtime（并发删除、stat 失败）返回 False：让慢路径去判「文件没了」，
    而不是拿一个无法验证的 sidecar 当权威。

    这是**概率性**判据（与 ``_file_signature`` 同一层次）：同一个 100ns 刻度内
    写完两个文件、且 sidecar 恰好没变，mtime 就分不出来。那种情形下的陈旧内容只
    会活到下一次保存——用户可见的窗口有界，比「永久陈旧」好得多。
    """
    if sidecar_mtime_ns is None or session_mtime_ns is None:
        return False
    return sidecar_mtime_ns >= session_mtime_ns


def _read_meta(
    path: Path,
    *,
    session_mtime_ns: int | None = None,
    sidecar_mtime_ns: int | None = None,
    sidecar_path: Path | None = None,
) -> tuple[SessionMeta | None, bool, tuple[int, int, int] | None]:
    """(元信息, 是否需要补写 sidecar, 读时的文件签名)；元信息 None = 读不出来（已隔离）。

    sidecar 是快路径：读得到、解析得出、且**不比会话文件旧**（``_sidecar_is_current``）
    就直接用，会话文件一个字节都不碰。缺 sidecar（旧版本写下的会话）、它损坏（解析
    失败/缺字段/字段类型不对）或它陈旧时退回整份解析推导 meta，并让调用方补写——
    迁移每会话只发生一次，陈旧则是写失败那一次的补偿。

    由此 sidecar 不再是「无条件权威」：手改会话 JSON 里的标题/置顶不需要再同步
    sidecar，下一次列表刷新会按 mtime 发现不一致、整份解析一次并按文件内容补写。

    ``session_mtime_ns`` / ``sidecar_mtime_ns`` 是调用方**已经拿到**的 mtime
    （``list_meta`` 从目录枚举里带过来，见 ``_mtime_ns``）：给了就不 stat。
    不给（None，测试与直接调用）则自己现取——此时语义是「读之前那一刻的 mtime」，
    方向判定与枚举值一致（陈旧时多解析一次，绝不采信旧内容）。

    ``sidecar_path`` 换一个 sidecar 来源：迁移把旧名（``<id>.meta.json``）改成交给
    写盘 worker 之后，改名未必已经执行，此刻磁盘上「旧名有、新名没有」是正常状态。
    调用方把那份已经按内容验明是 sidecar 的旧名文件传进来，快路径照旧走通——迁移
    不该额外付一次整份解析。

    但交错的另一半是「改名已经执行」：扫描记下旧名之后、这里读之前，worker 可能
    已经把它改名成 ``<id>.meta``。所以旧名读不到时再试一次新名字（``_meta_path``），
    而不是直接判定「没有 sidecar」——快路径该由**磁盘此刻的形状**决定，不该由扫描
    那一刻的形状决定。新名字也读不到才是真的没有 sidecar。

    会话文件读得出来却解析不出会话时，按 ``load()`` 的老规矩改名隔离
    （``.corrupt-*``）：列表路径不能因为不再反序列化就把隔离丢掉，否则损坏文件
    会在每次刷新里被反复重读、永远留在磁盘上。

    第三个返回值是「解析这份内容时会话文件长什么样」，交给 ``_heal_meta`` 在补写
    前复核：签名变了说明磁盘上已经是别的版本，推导出来的 meta 已经过期。读取期间
    文件被改写（读前读后签名不一致）时给 None——无法证明签名成立就不许补写。
    """
    side = _meta_path(path) if sidecar_path is None else sidecar_path
    try:
        side_raw = side.read_bytes()
    except OSError:
        side_raw = None
    if side_raw is None and sidecar_path is not None:
        # 旧名 → 新名的改名由写盘 worker 执行，**扫描之后**它随时可能落地：调用方记下
        # 的旧名此刻读不到，不等于「没有 sidecar」。回新名字再试一次——否则一个已经
        # 生效的改名会让读侧白丢快路径、整份解析这条会话（2026-10-22 第五轮复核：
        # ``NEW_MOVE_READ_FULL_PARSE``）。这段只在旧名这个来源上跑，正常路径（没有
        # ``sidecar_path``）连 ``_meta_path`` 都不多算一次。
        # 换了文件来源，调用方给的旧名 mtime 不再作数，重新取一次。
        canonical = _meta_path(path)
        if canonical != sidecar_path:
            side = canonical
            sidecar_mtime_ns = None
            try:
                side_raw = side.read_bytes()
            except OSError:
                side_raw = None
    if side_raw is not None:
        if sidecar_mtime_ns is None:
            sidecar_mtime_ns = _mtime_ns(side)
        if session_mtime_ns is None:
            session_mtime_ns = _mtime_ns(path)
        if _sidecar_is_current(sidecar_mtime_ns, session_mtime_ns):
            meta = _meta_from_sidecar(side_raw, path.stem)
            if meta is not None:
                return meta, False, None
    before = _file_signature(path)
    try:
        raw = path.read_bytes()
    except OSError:
        return None, False, None
    signature = before if _file_signature(path) == before else None
    meta = _meta_from_payload(raw, path.stem)
    if meta is None:
        _isolate_corrupt(path)
        return None, False, None
    return meta, True, signature


def _is_reserved_session_file(name: str) -> bool:
    """单个保留文件名判据：会话目录里的非会话文件（大小写不敏感）。

    入参是完整的文件名（磁盘上的 ``memory.json``）或按会话 id 推出的存储文件名
    （``<session_id>.json``）。扫描跳过它们，按同名会话读写/删除也拒绝——保留文件
    不参与会话命名空间，否则会被当损坏会话隔离改名（见 ``_RESERVED_SESSION_FILES``）。
    """
    return str(name or '').lower() in _RESERVED_SESSION_FILES


def _scan_sessions_dir(
    folder: Path,
) -> tuple[dict[str, os.DirEntry], dict[str, os.DirEntry], dict[str, os.DirEntry]]:
    """一次目录枚举分出（会话, sidecar, 旧名 sidecar），键 = 会话 id，值 = DirEntry。

    为什么不用 ``glob('*.json')`` + 逐文件 ``stat``：Windows 上每次 stat 约 50µs（杀软
    拦截每一次文件访问），40 会话多两次 stat 就是 ~4ms——列表刷新的帧预算里凭空多
    一截。``os.scandir`` 一次枚举就把名字和 mtime 一起拿到（``_mtime_ns`` 用 DirEntry
    的缓存值，不再触盘），陈旧判据因此是零额外系统调用；孤儿 sidecar 的判断也复用
    同一份枚举，不必再扫第二遍目录。

    名字比较一律转小写：``Path.glob`` 在 Windows 上的大小写敏感性随版本变，
    ``*.json`` 曾能匹到 ``S1.JSON``；这里显式转小写，行为不依赖宿主实现。会话 id
    仍取原文件名（``load()`` 认的是存储键，不能被改小写）。

    会话目录里的保留旁路文件（``_RESERVED_SESSION_FILES``：记忆与撤回分支登记）由
    ``_is_reserved_session_file`` 统一跳过，不进入会话命名空间，也就不会被当损坏
    会话隔离改名。本函数恒为**非递归**枚举，不会扫进子目录。
    """
    sessions: dict[str, os.DirEntry] = {}
    sidecars: dict[str, os.DirEntry] = {}
    legacy: dict[str, os.DirEntry] = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                if not entry.is_file():
                    # 目录/设备不是会话也不是 sidecar。dream 的旁路子目录（`.dream/`，
                    # SPEC-v2c-dream §5.1）就靠这道门被挡在外面：它下面的 json 一旦被
                    # 枚举成会话，解析失败会被改名成 `.corrupt-<ts>`，撤销快照/裁决就没了。
                    # 本函数恒为**非递归**枚举——改成递归前必须显式跳过该目录。
                    continue
            except OSError:
                continue  # 枚举期间被删：当作不存在
            name = entry.name
            lowered = name.lower()
            if _is_reserved_session_file(name):
                continue  # 对话记忆/撤回分支登记不是会话（同 list()）
            if lowered.endswith(_LEGACY_META_SUFFIX):
                session_id = name[:-len(_LEGACY_META_SUFFIX)]
                # ``x.meta.json`` 既是上一版的 sidecar，也长得像「id 恰好以 .meta
                # 结尾的会话」（``x.meta`` 的存储文件就叫这个）。两者同形，**只能
                # 按内容分**：有了 ``x.json`` 也不能推定它是 sidecar——``x`` 与
                # ``x.meta`` 两个真实会话共存时，那个兄弟文件恰好存在，迁移就会把
                # 会话 ``x.meta`` 的正文当派生物删掉（2026-10-22 终核缺陷：数据
                # 丢失）。内容像真实会话就留在旧名字上不迁移（宁可多解析一次）。
                if _looks_like_sidecar(Path(entry.path)):
                    legacy[session_id] = entry
                else:
                    sessions[f'{session_id}{_META_SUFFIX}'] = entry
            elif lowered.endswith(_META_SUFFIX):
                sidecars[name[:-len(_META_SUFFIX)]] = entry
            elif lowered.endswith('.json') and '.corrupt-' not in lowered:
                sessions[name[:-len('.json')]] = entry
    return sessions, sidecars, legacy


def _looks_like_sidecar(path: Path) -> bool:
    """``x.meta.json`` 是旧 sidecar，还是「id 以 .meta 结尾的会话」？看内容。

    两者同形（会话 id 为 ``x.meta`` 时存储键就是 ``x.meta.json``）。sidecar 是
    ``_META_FIELDS`` 那八个字段的定长小对象、没有 ``messages``；会话文件一定有
    ``messages``。读不出来一律当会话（保守方向：多解析一次，不误删）。
    """
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    return isinstance(data, dict) and _META_FIELDS <= set(data) and 'messages' not in data


def _legacy_entry_is_sidecar(entry: os.DirEntry) -> bool:
    """旧名条目**此刻**的内容是否仍是 sidecar（破坏性动作前的提交侧筛除）。

    ``_scan_sessions_dir`` 已经按内容分过一次类，但分类与真正的改名/删除之间隔着
    整趟列表逻辑：另一窗口可能刚好把 ``<id>.meta`` 这个真实会话又保存了一遍，把
    自己的正文写回 ``<id>.meta.json``。破坏性动作只认「此刻的内容」——不是 sidecar
    就当真实会话，这一趟不迁移也不清理（下次刷新再判）。

    这里只是**筛除**（省掉一个必然被跳过的工作项）：真正的复核在 writer 执行点
    （``_guarded_sidecar_delete`` 等 guard），与 unlink 串行、中间不留窗口。

    ``.meta`` 新名字没有歧义（会话一律是 ``.json``），直接放行。
    """
    if not entry.name.lower().endswith(_LEGACY_META_SUFFIX):
        return True
    return _looks_like_sidecar(Path(entry.path))


def _guarded_sidecar_delete(path: Path, session_path: Path) -> Callable[[], bool]:
    """条件删除的执行点复核：内容仍是 sidecar **且**会话文件仍然不在。

    两个前提都必须**在执行那一刻**成立：内容像真实会话说明这条路径上躺着的是
    正文（会话 id 恰好以 ``.meta`` 结尾），会话文件回来了说明枚举之后有人刚保存
    过（会话文件先写、sidecar 后写，那 sidecar 不是孤儿）。
    """
    def guard() -> bool:
        return not session_path.is_file() and _looks_like_sidecar(path)
    return guard


def _guarded_duplicate_drop(path: Path, target: Path) -> Callable[[], bool]:
    """条件删除的执行点复核：内容仍是 sidecar **且**目标名字仍被占着。

    目标名字此刻不在（另一窗口把它删了）就不动手：那属于「该改名」的情形，留给
    下一次刷新按改名处理，别在这里多做一个不可逆决定。
    """
    def guard() -> bool:
        return _looks_like_sidecar(path) and target.is_file()
    return guard


def _guarded_sidecar_move(path: Path, target: Path) -> Callable[[], bool]:
    """条件改名的执行点复核：内容仍是 sidecar **且**目标名字还没被占。"""
    def guard() -> bool:
        return _looks_like_sidecar(path) and not target.exists()
    return guard


def _guarded_orphan_unlink(
    path: Path, session_path: Path, *, check_content: bool,
) -> Callable[[], bool]:
    """条件删除孤立 sidecar 的执行点复核。

    ``check_content``：旧名字条目（``.meta.json``）与真实会话同形，必须按内容确认；
    当前命名的 sidecar（``.meta``）不存在歧义，只看会话文件是否仍然缺席。
    """
    def guard() -> bool:
        if session_path.is_file():
            return False  # 枚举之后才落盘的新会话：这条不是孤儿
        return _looks_like_sidecar(path) if check_content else True
    return guard


class _PendingOp:
    """读侧看到的**一条待处理操作**：内容快照 + 它是不是条件维护。

    ``payload`` 与写盘队列里的 ``_Op.payload`` 同值；``guarded`` 就是
    ``_Op.guard is not None``——**必须在 payload 之外单独带出来**：条件维护操作
    （旧名 sidecar 的改名/丢弃、孤儿清理）与显式删除的 payload 都是 None，只看
    payload 分不开「已删除」与「还没执行的清理」。前者是墓碑，读侧立即当它不存在；
    后者在这个时刻**一个字节都还没动**，磁盘上的正文仍是唯一真相，读侧必须无意见
    （2026-10-22 第五轮复核：登记了清理、还没执行时 load 返回 None、列表少一行、
    append 直接返回 ``(None, False)``）。
    """

    __slots__ = ("payload", "guarded")

    def __init__(self, payload: bytes | None, guarded: bool) -> None:
        self.payload = payload
        self.guarded = guarded


class _Op:
    """一个**路径级**待落盘操作，连同它欠下的序号义务。

    三种形态：写（``payload`` 字节）、删除（``payload`` 为 None 且 ``target`` 为
    None）、改名（``target`` 非空）。``guard`` 非空时是**条件破坏性操作**：worker
    在执行点先调它复核（与所有写串行），返回 False 就整条跳过——提交侧的判断与
    真正的 unlink 之间隔着整趟列表逻辑，期间的保存会落在同一条路径上。

    ``seqs`` 是这条操作在 ``flush()`` 眼里欠下的序号集合：自己那次提交算一个；
    被后来的提交吸收（同一条路径重新提交）时把旧 op 的序号整个搬过来。义务跟着
    **操作**走而不是跟着 work item 走（2026-10-22 第四轮复核缺陷）：一个 item 只被
    部分吸收（A 被搬去接管者、D 留下）时，item 级的义务会被剩下那条 D 的落盘
    算作结清，而搬走的那条路径一个字节都没写——等待者被提前放行。

    ``submitted_at`` / ``submitted_seq`` 是**活动时间线**的两个分量（提交那一刻的
    wall clock 与提交序号），只在内容提交（``submit_batch``）上非空，条件维护
    （``submit_guarded``）不参与活动记账。它们跟 payload 一起钉在 op 上，而不是存在
    一张 ``路径 -> 值`` 的表里：同一路径被重新提交会换一个新 op，表里的值随之被
    推高，写入期间落盘成功后再去查表就把新提交的账记给了已经落盘的旧快照。
    """

    __slots__ = ("path", "payload", "seqs", "guard", "target",
                 "submitted_at", "submitted_seq")

    def __init__(
        self,
        path: Path,
        payload: bytes | None,
        seqs: set[int],
        *,
        guard: Callable[[], bool] | None = None,
        target: Path | None = None,
        submitted_at: float | None = None,
        submitted_seq: int | None = None,
    ) -> None:
        self.path = path
        self.payload = payload
        self.seqs = set(seqs)
        self.guard = guard
        self.target = target
        self.submitted_at = submitted_at
        self.submitted_seq = submitted_seq


class _PendingBatch:
    """一个原子 work item：``ops`` 里的路径在同一个 worker 回合内依次落盘。

    ``version`` 是内容版本号：worker 写完后只有版本没变才把整批当成一个回合处理完
    ——写入期间来了新快照就留着，下一轮用最新 payload 重写（最终一致），否则会把
    更新后的内容当旧内容丢掉。

    序号义务记在 ``_Op.seqs`` 上（见 ``_Op``）：item 完成 = 它的 ops 全部结算，
    ``flush`` 的水印语义 = 「所有序号 ≤ 水印的操作都已落盘」。
    """

    __slots__ = ("ops", "version")

    def __init__(self) -> None:
        self.ops: OrderedDict[Path, _Op] = OrderedDict()
        self.version = 0


class _AsyncWriter:
    """每个会话目录一个串行写盘 worker（同目录的多个 SessionStore 共享）。"""

    def __init__(
        self, root: Path, *, write: Callable[[Path, bytes], None] | None = None,
    ) -> None:
        """write = 落盘实现（默认 `_atomic_write`），构造时注入。

        为什么要有这个参数：worker 一旦被唤醒就**立刻**落盘，没有批延迟。
        因此「先提交、后替换模块全局 `_atomic_write`」的测试写法本身有竞态——
        高负载下 worker 可能先用原函数写完并清空待写项，测试再也等不到自己
        那一次写盘（CI 上表现为「卡住的写盘未在时限内开始」）。构造时注入
        则保证 worker 的**第一次**写盘就是注入的那一次，无时序假设。
        """
        self.root = root
        self._write = write or _atomic_write
        self._cond = threading.Condition()
        # work item 队列：键 = item 的首个路径（会话文件），值 = 该 item 的 ops。
        self._pending: OrderedDict[Path, _PendingBatch] = OrderedDict()
        self._owners: dict[Path, Path] = {}  # 路径 → 所属 item 键（归属唯一）
        # 序号记账（flush 的等待口径）：_submitted 是已接受**操作**数，也就是下一个
        # 操作的序号；_settled 是**连续完成水印**——序号 < _settled 的义务全部已
        # 落盘。乱序完成的序号先落在 _settled_early 里，等水印追上来才并进去。
        self._submitted = 0
        self._settled = 0
        self._settled_early: set[int] = set()
        # 活动时间线（读侧归 agent_sync）：_submit_seq 是**提交**级活动序号（一次
        # save/delete 一个，从 1 起），与上面的**操作**级序号 _submitted 是两套口径
        # ——一个 work item 里会话与 sidecar 各占一个操作序号，但它们是同一次提交，
        # 共用同一个活动序号。_written_activity = 已落盘会话的活动键。
        self._submit_seq = 0
        self._written_activity: dict[Path, tuple[float, int]] = {}
        self._unreported_failures = 0
        # 交付票据（复核 P1）：失败的**操作序号**单独记账，谁也别想用一次成功把它洗白。
        # 与 `_unreported_failures` 是两套口径——那个是"每个失败至少被某次 flush 看到"，
        # 这个是"这一批提交自己有没有失败"，后者才能当交付证明。
        self._failed_seqs: set[int] = set()
        self._failed_pruned = -1
        #: 上一张交付票据的提交水印 = 下一张票的起点（区间外的失败属于更早的回合）。
        self._ticket_cursor = 0
        self._closing = False
        self._close_result: bool | None = None  # 粘滞：第一次 close 的真实结果
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name=f"session-writer-{root.name}",
        )
        self._thread.start()

    # ---------------- 提交侧（任意线程，主要是 GUI） ----------------

    def submit(self, path: Path, payload: bytes | None) -> bool:
        """提交单个路径的写/删。返回 False = writer 已关闭，拒绝被调用方可观测。"""
        return self.submit_batch(((path, payload),))

    def submit_batch(self, ops) -> bool:
        """**原子批量入队**：``ops`` 是一个 work item，worker 在同一回合内依次落盘。

        为什么必须成批：会话文件与它的 sidecar 是一份数据的两个视图。分两次提交
        就是两个 work item，worker 写完会话、还没写 sidecar 的那一刹那，读侧
        （另一个窗口的列表刷新）看到的就是「会话 JSON 是新的、sidecar 还是旧的」
        ——列表标题与 ``load()`` 给出的正文互相矛盾。绑成一个 item 后，pending
        查询按 item 粒度同时覆盖两条路径，这段裂缝在正常操作里不存在。

        合并语义按 item 粒度：``ops`` 的第一个路径是这个 item 的键，同键的再次
        提交原地替换 ops（流式 delta 只落最终快照，不产生新的待处理操作，否则
        flush 的目标计数永远等不到被合并掉的那次提交）；ops 里任何路径原先挂在
        别的 item 上，就从那个 item 摘掉——同一路径永远只属于一个 item。

        序号按**操作**发放（每个路径一个），重复提交同一条路径时旧操作的序号义务
        整体搬给新操作（见 ``_detach``）：义务跟着内容走，不跟着 item 走。
        """
        pairs = [(Path(path), payload) for path, payload in ops]
        if not pairs:
            return True
        with self._cond:
            if self._closing:
                log.warning("会话写盘 worker 已关闭，拒绝提交: %s", pairs[0][0].name)
                return False
            key = pairs[0][0]
            batch = self._pending.get(key)
            if batch is None:
                batch = _PendingBatch()
                self._pending[key] = batch
            # 提交时刻与活动序号在**同一把锁里**取一次快照，然后随每个 payload 一起
            # 钉在 op 上（复核 R3 阻断项的成因就在这里：写完再去读「当前值」会把之后
            # 那次提交的账记给已经落盘的旧快照）。一个 work item 一个号：会话文件与
            # sidecar 是同一次保存的两个视图，各占一号会让同一次保存在时间线上错位。
            submitted_at = time.time()
            submitted_seq = self._take_activity_seq()
            for path, payload in pairs:
                op = _Op(
                    path, payload, {self._take_seq()},
                    submitted_at=submitted_at, submitted_seq=submitted_seq,
                )
                self._detach(path, op, batch)
                batch.ops[path] = op
                self._owners[path] = key
            batch.version += 1
            self._cond.notify_all()
            return True

    def submit_guarded(self, ops) -> bool:
        """提交一批**条件破坏性操作**（删除或改名），作为同一个 work item。

        ``ops`` 是 ``(path, guard, target)`` 的可迭代：``target`` 为 None 是删除，
        否则是 ``path`` → ``target`` 的改名；``guard`` 在 worker 执行点调用（与所有
        写盘串行），返回 False 就整条跳过。

        为什么破坏性操作也必须走这条队列：提交侧的内容复核（``_legacy_entry_is_sidecar``
        /「会话文件还在不在」）与真正的 unlink 之间隔着整趟列表逻辑，另一个窗口的
        ``save`` 可能恰好落在同一条路径上——``x.meta.json`` 既是旧 sidecar 的名字，
        也是「id 以 ``.meta`` 结尾的会话」的存储键，删掉它就是删掉唯一真身
        （2026-10-22 第四轮复核实测 real_session_exists True→False）。把复核搬进
        worker 后，复核与 unlink 之间不再有任何**同进程**写盘可以插进来：队列本身
        就是那条串行边界。跨进程（另一台前端直写同一目录）不在协调范围内——多开按
        slot 分目录，见模块 docstring。

        路径已经挂在别的 item 上（有保存/删除在飞）时这条不登记：在飞的写盘比这里
        的判断新，由它决定该路径的最终内容（否则会把刚提交的正文顶掉再删掉）。
        条件删除同样进序号体系——它的 ops 各自带序号，flush 会等它执行完。
        """
        entries = [
            (Path(path), guard, None if target is None else Path(target))
            for path, guard, target in ops
        ]
        if not entries:
            return True
        with self._cond:
            if self._closing:
                log.warning("会话写盘 worker 已关闭，拒绝提交: %s", entries[0][0].name)
                return False
            free = [
                _Op(path, None, set(), guard=guard, target=target)
                for path, guard, target in entries
                if self._owners.get(path) is None
            ]
            if not free:
                return True
            key = free[0].path
            batch = self._pending.get(key)
            if batch is None:
                batch = _PendingBatch()
                self._pending[key] = batch
            for op in free:
                op.seqs = {self._take_seq()}
                self._detach(op.path, op, batch)
                batch.ops[op.path] = op
                self._owners[op.path] = key
            batch.version += 1
            self._cond.notify_all()
            return True

    def _take_seq(self) -> int:
        """领一个提交序号（单调递增，天然就是「提交顺序」；调用方持锁）。"""
        seq = self._submitted
        self._submitted += 1
        return seq

    def _take_activity_seq(self) -> int:
        """领一个**活动**提交序号（从 1 起；调用方持锁）。

        与 ``_take_seq`` 是两套口径、互不替代：那个数的是**路径级操作**（一个 work
        item 里每个路径一个，``flush`` 的水印义务挂在它上面），这个数的是**提交**
        （一次 save/delete 一个，会话 + sidecar 共用），给活动时间线定序。从 1 起是
        agent v1 的既有契约（首笔落盘账为 ``(时刻, 1)``）。
        """
        self._submit_seq += 1
        return self._submit_seq

    def _detach(self, path: Path, op: _Op, batch: _PendingBatch) -> None:
        """把 path 从它当前所属的另一个 op 里摘掉（路径归属唯一）。

        摘空的旧 item 直接出队，但**不算它完成**：它的内容已经被新 op 接管，落盘
        责任随之转移——旧 op 的序号义务**整个搬给**新 op，等新 op 真正写盘完成才
        结算。旧实现这里直接 ``_processed += 1``，等于「吸收一次就宣布写完了」；
        改成「item 级计数转移」后仍然不够（无关 item 落盘会把计数追平，见
        ``_PendingBatch`` 的历史注记），第四轮复核又指出**部分吸收**同样漏：旧 item
        留下另一条路径先落盘，就把整个 item（含已搬走的路径）的义务算结清了。
        现在义务在 op 上，搬走的那条带着自己的序号一起走，留下的那条结算不到它。

        旧 op 可能正被 worker 写着：那时它的 payload 快照已过时，worker 收尾时
        「它还是队列里那一个吗」不成立（已被这里替换），因此不会再结算一次——
        序号只由取代它的新 op 的落盘回合结算一次。
        """
        owner = self._owners.get(path)
        if owner is None:
            return
        old_batch = self._pending.get(owner)
        if old_batch is None:
            return
        old = old_batch.ops.get(path)
        if old is None or old is op:
            return
        op.seqs |= old.seqs
        old.seqs = set()
        if old_batch is batch:
            return  # 同一个 item 内原地替换：ops 由调用方覆盖，item 不动
        del old_batch.ops[path]
        self._owners.pop(path, None)
        old_batch.version += 1
        if not old_batch.ops:
            self._pending.pop(owner, None)

    def pending_ops(self, folder: Path | None = None) -> dict[Path, _PendingOp]:
        """待写队列的**有类型**快照：payload + 是否条件维护（读侧按它分流）。

        为什么读侧不能用「只有 payload」的视图：条件维护操作（旧名 sidecar 的改名/
        丢弃、孤儿清理）的 payload 也是 None，与显式删除在字节上同形，但它的 guard
        还没在 worker 执行点跑过——磁盘上的正文此刻仍然有效。``guarded`` 就是这条
        区别的载体：True = 还没动手（读侧照读磁盘），False + payload None = 删除墓碑。
        """
        with self._cond:
            return {
                path: _PendingOp(op.payload, op.guard is not None)
                for batch in self._pending.values()
                for path, op in batch.ops.items()
                if folder is None or path.parent == folder
            }

    def pending_batches(self) -> list[dict[Path, bytes | None]]:
        """待写队列快照：每个 work item 一个 dict，键序即落盘顺序。

        payload 视图（**丢掉 guarded 标记**，读路径一律走 ``pending_ops``）：它给的是
        「这一回合要写什么字节」，``None`` 在这里既可能是删除也可能是条件维护。
        """
        with self._cond:
            return [
                {path: op.payload for path, op in batch.ops.items()}
                for batch in self._pending.values()
            ]

    def _batch_order(self, batch: _PendingBatch) -> int:
        """work item 的消费次序键：身上最小的**活动提交序号**（没有则 0）。

        每次取队首现算，不在入队时固定：同一条路径被重新提交后 item 的序号会变
        （A→B→A 时 A 的 item 换成新号），固定值会让它继续按旧位置出队。
        条件维护（旧名迁移/孤儿清理）不参与活动记账，取 0 —— 破坏性清理先做完
        不影响会话的提交顺序。
        """
        return min(
            (op.submitted_seq for op in batch.ops.values()
             if op.submitted_seq is not None),
            default=0,
        )

    def pending_for_dir(self, folder: Path) -> dict[Path, bytes | None]:
        """该目录待写队列的 ``路径 -> payload`` 视图（``None`` = 待删/待清理）。

        payload 视图**丢掉 guarded 标记**，读路径要分流请用 ``pending_ops``。键序是
        work item 首次入队顺序，不代表最后提交顺序——要提交先后请用
        ``pending_snapshot``。活动时间线（``pending_activity``/``written_activity``）
        另有 sidecar 过滤：sidecar 是列表页的派生物，不是一条会话。
        """
        with self._cond:
            return {
                path: op.payload
                for batch in self._pending.values()
                for path, op in batch.ops.items()
                if path.parent == folder
            }

    def pending_snapshot(self, folder: Path) -> list[tuple[int, Path, bytes | None]]:
        """``(提交序号, 路径, payload)``，按**提交序号**升序（提交先后）。

        与 ``pending_activity`` 是两套排序口径：这里只认活动提交序号，与 wall clock
        无关——时钟回拨（2000→1999）不得把后提交的那条排到前面；那里按
        (提交时刻, 序号) 排，是给混排用的。字典键顺序是首次入队顺序，按它消费/校验
        会在 A→B→A 之后把更旧的 B 当成「最新」（worker 与读侧都必须按序号）。
        """
        with self._cond:
            stamped = [
                (op.submitted_seq, path, op.payload)
                for batch in self._pending.values()
                for path, op in batch.ops.items()
                if op.submitted_seq is not None
                and path.parent == folder and not _is_sidecar(path)
            ]
        return sorted(stamped, key=lambda item: item[0])

    def pending_activity(
        self, folder: Path,
    ) -> list[tuple[float, int, Path, bytes | None]]:
        """``(提交时刻, 提交序号, 路径, payload)``，按 (时刻, 序号) 升序。

        读侧要把待写项与已落盘会话混排成一条活动时间线，第一分量必须是 wall clock
        的提交时刻：它与 ``written_activity`` 记的是同一个时钟、与磁盘 ``st_mtime``
        同量纲。给待写项 ``inf`` 等于宣称「没落盘的一定更新」——A→B→A 之后 A 已
        落盘、更旧的 B 还挂着时，这条假设直接错（摘要写进错的会话）。序号只在同一
        时刻内定序：``time.time()`` 分辨率约 1 ms，连续提交很常见地撞在同一刻度上。
        """
        with self._cond:
            stamped = [
                (op.submitted_at, op.submitted_seq, path, op.payload)
                for batch in self._pending.values()
                for path, op in batch.ops.items()
                if op.submitted_seq is not None
                and path.parent == folder and not _is_sidecar(path)
            ]
        return sorted(stamped, key=lambda item: (item[0], item[1]))

    def written_activity(self, folder: Path) -> dict[Path, tuple[float, int]]:
        """本 worker 已落盘会话的 ``路径 -> (那份快照的提交时刻, 提交序号)``。

        为什么不读磁盘 ``st_mtime``：Windows 的文件时间戳按系统时钟刻度走（默认
        ~15.6 ms 一跳），刚写完的文件的 mtime 可能比真实写盘时刻早小半个刻度——
        这条缝足以让「更旧的待写项」压过「刚落盘的较新会话」，正是要消掉的现象。
        这里记的是**落盘那份 payload 的**提交时刻与序号（写在 op 上，不是写完再回查
        当前值：写入期间来的新提交会把当前值推高，见 ``_Op`` 的注记）。
        表里没有的路径（别的进程/上一次运行写的、或记录被顶掉）由调用方退回
        ``st_mtime`` + 序号 0。删除会话时条目同步移除；sidecar 不记账。
        """
        with self._cond:
            return {
                path: key for path, key in self._written_activity.items()
                if path.parent == folder
            }

    # ---------------- 等待/关闭 ----------------

    # ---------------- 交付票据（复核 P1：按提交水印算失败） ----------------

    def _note_failure_locked(self, op) -> None:
        """记下失败操作的序号（调用方持锁）；有界：只留最近 FAIL_WINDOW 个序号。"""
        seqs = [int(seq) for seq in (getattr(op, "seqs", ()) or ())]
        if not seqs:
            return
        self._failed_seqs.update(seqs)
        cutoff = self._submitted - FAIL_WINDOW
        while self._failed_pruned < cutoff:
            self._failed_pruned += 1
            self._failed_seqs.discard(self._failed_pruned)

    def wait_for_ticket(self, ticket, timeout: float) -> None:
        with self._cond:
            self._cond.wait_for(lambda: self._settled >= ticket[1], timeout=timeout)

    def write_watermark(self) -> int:
        with self._cond:
            return self._submitted

    def delivery_ticket(self) -> tuple:
        """→ 一张"交付票据"：``(起点水印, 提交水印)``，区间是**这一次取票覆盖的那一段**。

        为什么不能只看全局的 ``_unreported_failures``：那是给 flush 的"每个失败至少
        被看到一次"用的，**任何一次** flush 都会把它清零。两个回合同时等写盘时，
        后一回合的 flush 会把前一回合的失败吃掉，前一回合于是拿到"成功"——交付证明
        不能建筑在一个会被别人消费的计数器上。

        为什么起点是"上一张票的提交水印"、而不是"此刻已失败的最高序号"（复核 P1）：
        本轮的写可能在**取票之前**就已经失败（提交 → worker 写 → 失败 → GUI 才建屏障），
        拿它当忽略界限正好把自己的失败排除掉，票据会报 ok，一次没落盘的写被当成已交付。
        区间外的失败属于更早的回合，那不该算到这张票上。
        """
        with self._cond:
            start, watermark = self._ticket_cursor, self._submitted
            self._ticket_cursor = watermark
            return (start, watermark)

    def ticket_state(self, ticket) -> str:
        """→ ``pending`` / ``ok`` / ``failed``：**这张票据自己**的答案。

        水印没追平 = 还在写；追平之后看 ``[起点, 提交水印)`` 里有没有失败序号——区间内
        所有**未裁剪**的失败都算这张票的（序号从 0 起，`_submitted` 是下一个序号）。起点比裁剪下界还老（中间隔了太多操作）时保守
        返回 ``failed``：宁可多判一次失败，不许把没落盘的东西说成已交付。
        """
        if not ticket:
            return "failed"
        try:
            start, watermark = int(ticket[0]), int(ticket[1])
        except (TypeError, ValueError, IndexError):
            return "failed"
        with self._cond:
            if self._settled < watermark:
                return "pending"
            if start < self._failed_pruned:
                return "failed"
            for seq in self._failed_seqs:
                # 序号从 0 起、`_submitted` 是"下一个序号"：票据覆盖 [起点, 提交水印)。
                if start <= seq < watermark:
                    return "failed"
            return "ok"

    def _settle(self, seqs: set[int]) -> None:
        """结算一批**已真正落盘**的序号，并推进连续完成水印（调用方持锁）。

        乱序完成的序号先落在 ``_settled_early`` 里：水印只认「从头连续」的部分，
        因为 flush 的判据是「序号 ≤ 水印的全部完成」，中间缺一个就还没到。
        """
        self._settled_early |= seqs
        while self._settled in self._settled_early:
            self._settled_early.discard(self._settled)
            self._settled += 1

    def _settle_op(self, op: _Op) -> None:
        """结算一个操作欠的序号（幂等；调用方持锁）。"""
        if not op.seqs:
            return
        seqs, op.seqs = op.seqs, set()
        self._settle(seqs)

    def _finish_op(self, op: _Op) -> None:
        """一条操作已落盘（或被条件复核跳过）：出队并结算序号（调用方持锁）。

        写盘期间被新提交替换时不结算也不出队：义务已经搬给新 op（见 ``_detach``），
        由它下一次落盘还清。整批 ops 都出队后 item 自身消失。
        """
        owner = self._owners.get(op.path)
        batch = self._pending.get(owner) if owner is not None else None
        if batch is None or batch.ops.get(op.path) is not op:
            return
        del batch.ops[op.path]
        self._owners.pop(op.path, None)
        if not batch.ops:
            self._pending.pop(owner, None)
        self._settle_op(op)

    def flush(self, timeout: float = 10.0) -> bool:
        """等待所有已提交操作落盘。任一失败或超时返回 False（绝不虚假成功）。

        等待口径是**序号水印**：进入时记下「此刻已提交的最大序号」（``_submitted``
        就是并发提交后被接受的下一个序号），然后等 ``_settled`` 这个连续完成水印
        追平它——即「序号 ≤ 水印的**操作**全部落盘」，而不是「完成数量追平提交数量」。

        为什么不能用数量：被吸收的操作把义务转给接管者之后，**另一条无关的操作**
        落盘同样会把完成数推上去，两个数字在数量上互相抵消，等待者就被一个和自己
        毫无关系的写盘放行。终核探针的交错是确定性的：自愈 sidecar A 正被写（worker
        卡住）→ flush 捕获水印 1 → 提交无关 B → 提交 C 接管 A 的路径 → B 先落盘
        → 旧实现当场返回 True，而 C（A 的最新内容全在它身上）一个字节都没写。

        为什么序号要记在**操作**上而不是 work item 上（第四轮复核）：item 被**部分**
        吸收时（``(D, A)`` 一起提交，随后 A 被 C 吸走、D 留在旧 item），item 级的义务
        会被 D 的落盘算作结清——而 A 此刻还在 C 里没写。序号跟着 A 走以后，C 不落盘
        就没有任何东西能还清 A 的账。

        失败上报语义：_unreported_failures 被本次 flush 清零——每个失败
        至少被一次 flush 观测到，不会被静默吞掉。
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            watermark = self._submitted
            while self._settled < watermark:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning(
                        "会话写盘 flush 超时（完成水印 %s/%s）", self._settled, watermark,
                    )
                    self._unreported_failures = 0
                    return False
                self._cond.wait(remaining)
            ok = self._unreported_failures == 0
            if not ok:
                log.warning("会话写盘存在失败操作（flush 返回 False）")
            self._unreported_failures = 0
            return ok

    def close(self, timeout: float = 10.0) -> bool:
        """幂等关闭：先关提交入口再排空已接受的提交。返回第一次 close 的真实结果（粘滞）。

        顺序必须是 closing → flush：先 flush 再关入口会让「flush 目标捕获之后、
        closing 之前」被接受的提交脱离本次关闭的保证范围（复审档案 R2 的教训）。

        timeout 是本次 close 的总上界（P2）：flush 与 thread join 共用同一
        deadline——flush 耗尽整个 timeout 后 join 不得再额外阻塞（旧实现固定
        join(5.0)，close(10) 实际可阻塞约 15s，close_all 多 root 逐个关闭时
        继续累加，异常 writer 会明显拖慢退出路径）。
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            if self._close_result is not None:
                return self._close_result
            self._closing = True  # 先关提交入口：此后 submit 一律拒绝
            self._cond.notify_all()
        ok = self.flush(timeout=max(0.0, deadline - time.monotonic()))
        self._thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._thread.is_alive():
            # daemon 线程会随进程退出；标记结果但绝不无限等待（B9 的教训：
            # 无界 join 会冻结 GUI/退出路径；join 上界已计入本次 close 的
            # 同一 deadline）
            log.warning("会话写盘 worker 退出超时（仍有未落盘数据风险）")
            ok = False
        with self._cond:
            if self._close_result is None:
                self._close_result = ok
            return self._close_result

    # ---------------- worker 线程 ----------------

    def _guarded_allows(self, op: _Op) -> bool:
        """执行点复核一条条件破坏性操作：可否真的动手（异常一律当「不许」）。

        复核读的是**此刻磁盘上的内容**，而它与真动作之间没有任何同进程写盘能插
        进来（同一个 worker 串行执行）。任何异常都按「没验明白」处理——破坏性动作
        宁可不做，留给下次刷新再判。
        """
        try:
            return bool(op.guard())
        except Exception:
            log.exception("条件复核失败，放弃破坏性动作: %s", op.path)
            return False

    def _loop(self) -> None:
        # peek 而非 pop：写入期间条目保留在 _pending 里，读侧（load/list）
        # 全程可见最新已提交快照——否则"正在写"的窗口期里 load 会穿透到
        # 磁盘旧文件甚至报 FileNotFoundError，把会话误判成不存在。
        # 一个 item 的 ops 在本回合内依次落盘：这是「会话 + sidecar 不撕裂」的
        # 执行侧保证（提交侧见 submit_batch）。
        while True:
            with self._cond:
                while not self._pending and not self._closing:
                    self._cond.wait()
                if not self._pending:
                    return  # closing 且无积压
                # 按**活动提交序号升序**消费 work item，不是字典键顺序：键序是首次
                # 入队顺序，A→B→A 时 A 的 item 仍排在 B 前面，于是会先写 A 的新快照、
                # 后写 B 的旧快照，磁盘顺序宣称「B 比 A 新」——而最后提交的明明是 A。
                # agent_sync 的 mtime 兜底路径（本进程没写过的会话）读的就是这个顺序。
                key = min(
                    self._pending, key=lambda k: self._batch_order(self._pending[k]))
                batch = self._pending[key]
                version = batch.version
                ops = list(batch.ops.values())
            failed_op: _Op | None = None
            written: list[_Op] = []
            for op in ops:
                try:
                    if op.guard is not None:
                        if not self._guarded_allows(op):
                            log.debug("条件复核不通过，跳过破坏性动作: %s", op.path)
                            continue
                        if op.target is not None:
                            _replace_with_retry(op.path, op.target)
                            continue
                        _unlink_with_retry(op.path)
                        _fsync_dir(op.path.parent)
                        continue
                    if op.payload is None:
                        _unlink_with_retry(op.path)
                        _fsync_dir(op.path.parent)
                    else:
                        self._write(op.path, op.payload)
                    written.append(op)
                except Exception:
                    # 后面的路径不再写：半个 item 落盘比整批放弃更容易撕裂
                    # （会话是新的、sidecar 是旧的），失败由 flush 诚实上报。
                    log.exception("会话写盘失败: %s", op.path)
                    failed_op = op
                    break
            with self._cond:
                if failed_op is not None:
                    self._unreported_failures += 1
                    self._note_failure_locked(failed_op)
                # 活动记账用**这份 payload 自己的** (提交时刻, 序号)：写入期间来的新
                # 提交已经推高了「当前值」，回查会把新提交的账记给这里刚落盘的旧快照。
                # 只记会话文件（sidecar 不是会话），删除则把这条从磁盘账上抹掉。
                for op in written:
                    if op.payload is None:
                        self._written_activity.pop(op.path, None)
                    elif not _is_sidecar(op.path):
                        self._written_activity[op.path] = (
                            op.submitted_at, op.submitted_seq)
                if self._pending.get(key) is batch and batch.version == version:
                    # 本回合没有新提交/摘取：整批一起出队。失败后没尝试到的 ops
                    # 也一并结算——它们不会被重试（同一份内容重试只会同样失败），
                    # 卡着不结算则等待者要等满超时才被拒绝，而失败已经记在账上。
                    self._pending.pop(key, None)
                    for path, op in batch.ops.items():
                        if self._owners.get(path) == key:
                            self._owners.pop(path, None)
                        self._settle_op(op)
                else:
                    for op in ops:
                        if op is failed_op:
                            continue  # 失败且未被替换：留在队列下一轮重试
                        self._finish_op(op)  # 已落盘/已跳过的路径逐个出队结算
                self._cond.notify_all()


def _atomic_write(path: Path, payload: bytes) -> None:
    """与旧同步版一致的崩溃安全写：tmp + fsync + os.replace + 父目录 fsync。

    tmp 名带进程+线程标识：异常场景下若存在多个写者（如退出边缘重建的
    writer），至少不会同时写同一个临时文件把内容写串。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".json.tmp-{os.getpid()}-{threading.get_ident():x}")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(payload.decode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(temp, path)
    finally:
        temp.unlink(missing_ok=True)  # 异常路径清掉半成品 tmp
    _fsync_dir(path.parent)


# Windows 上杀软/索引服务会短暂占用刚落盘的文件（WinError 5/32 →
# PermissionError，CI windows-latest 实录），属可自愈的瞬时错误。
_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)


def _replace_with_retry(temp: Path, path: Path) -> None:
    """os.replace 带界退避重试：骑过目标文件的瞬时占用窗口。

    只重试 PermissionError（真实权限错误多试几次代价仅秒级）；重试耗尽后
    最后一次调用不捕获，真实失败照常上抛给 writer 线程诚实上报。
    """
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(temp, path)


def _unlink_with_retry(path: Path) -> None:
    """unlink 带界退避重试：与 ``_replace_with_retry`` 同一类瞬时占用。

    Windows 上只要还有别的进程/线程持有该文件的句柄（跨窗口的列表刷新、
    杀软扫描、索引服务），``unlink`` 就会 PermissionError（WinError 32/13）；
    不重试就等于删除静默丢失——下一次 ``load()`` 把会话复活，列表里删掉的
    对话又回来了。重试耗尽后最后一次调用不捕获，真实失败照常上报。
    """
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(delay)
    path.unlink(missing_ok=True)


def _fsync_dir(folder: Path) -> None:
    """保证 rename/unlink 的目录项持久化。失败必须让调用方知道（往上抛）。"""
    if platform_facts.is_windows():
        return  # Windows 无目录 fsync 语义
    fd = os.open(str(folder), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _WriterRegistry:
    """同目录共享 writer 的注册表 + 永久关闭屏障（N2a 模块级状态收编）。

    收编原模块级 `_writers` / `_writers_lock` / `_shutdown` 三个可变全局；
    模块级 `_writer_for` / `close_all_writers` 变薄壳委托到模块底部单例
    `_registry`。

    语义与既有设计逐条一致（一丝不变）：
    - 同一 root 只有一个写盘线程（串行即一致）；
    - 永久关闭屏障（应用退出）：置位后 `writer_for` 不再创建新 writer，
      杜绝「注册表已清空但旧 writer 未关完时，迟到提交又建第二个同目录
      writer」（双 writer 会同时写同一个 tmp 文件/互相 os.replace，破坏
      串行前提）；
    - `close_all` 先关提交入口再排空（closing → flush），返回第一次 close
      的真实结果（粘滞）。

    线程归属：注册表字典与屏障由 `_lock` 保护，任意线程经锁访问；
    实际落盘仍由 `_AsyncWriter` 的串行 worker 线程执行。
    """

    def __init__(
        self, writer_factory: Callable[[Path], _AsyncWriter] | None = None,
    ) -> None:
        """writer_factory = writer 构造器（默认 `_AsyncWriter`，即生产路径）。

        留这个参数是为了让测试**构造期**注入写盘实现（见 `_AsyncWriter.__init__`
        的 write 参数）：注册表是 per-root 共享 writer 的唯一入口，只有在这里
        注入才能保证「第一次写盘就是被控制的那一次」，避免事后替换模块全局
        带来的时序竞态。生产默认值不变。
        """
        self._writer_factory = writer_factory or _AsyncWriter
        self._writers: dict[Path, _AsyncWriter] = {}
        self._lock = threading.Lock()
        self._shutdown = False
        # 「关闭中」标志（全审 P3-5 硬化）：close_all/reset_for_tests 逐个
        # 关闭旧 writer 的窗口期内拒绝新 writer_for，杜绝「清表后、旧 writer
        # 关完前」并发 save() 看到空注册表、新建同 root writer 与旧 writer
        # 并发写同一 tmp/互相 os.replace——破坏「同一 root 单写盘线程」前提。
        self._closing = False
        # 批5.2 P1-7：per-root 关闭屏障——close_root 只把正在关闭的 root 加入
        # _closing_roots，该 root 的 writer_for 被拒绝，其它窗的 writer 照常
        # 可建（旧实现用全局 _closing，关 A 窗 writer 期间 B 窗 save 也被拒）。
        self._closing_roots: set[Path] = set()
        # 重叠 close_all 防护（B9 复审 P2）：_closing 是布尔，两个线程重叠
        # 进入 close_all 时，后进入者在自己的 finally 里复位标志会提前放行
        # 新 writer（第一个仍在锁外关闭旧 writer）。用关闭深度计数：最后一个
        # 关闭者完成前屏障绝不复位。仅 _lock 保护。
        self._closing_depth = 0
        # 永久关闭并发防护（B9 R2 复审 P1）：_shutdown 是「应用退出」的永久
        # 屏障，权威规则 = 永久关闭优先于并发测试重置——reset_for_tests 只在
        # 与 permanent close 完全无交错时才允许复位 _shutdown：
        #   - _permanent_closers：正在执行中的 permanent close 计数（锁内
        #     进入 +1、锁外关闭完成后 -1），reset 开始时 >0 说明重叠在飞；
        #   - _permanent_epoch：永久关闭发起代次（每次发起 +1），reset 期间
        #     前进说明有新的 permanent close 与之交错。
        # 二者都在 _lock 保护下读写。
        self._permanent_closers = 0
        self._permanent_epoch = 0

    def writer_for(self, root: Path) -> _AsyncWriter | None:
        """返回 root 的共享 writer；全局或该 root 关闭中返回 None（调用方按拒绝处理）。

        批5.2 P1-7：全局关闭（_shutdown/_closing，来自 close_all）拒绝全部；
        per-root 关闭（_closing_roots，来自 close_root）只拒绝该 root——
        关 A 窗 writer 期间 B 窗的 save() 不被拒（与文档承诺"不影响其它窗"一致）。
        """
        with self._lock:
            if self._shutdown or self._closing:
                return None
            if root in self._closing_roots:
                return None
            w = self._writers.get(root)
            # 不复活正在关闭的 writer：让 submit 走「拒绝可观测」路径；
            # 测试/重开场景先 close_all() 清注册表，下一次提交自然建新实例。
            if w is None:
                w = self._writer_factory(root)
                self._writers[root] = w
            return w

    def get_writer(self, root: Path) -> _AsyncWriter | None:
        """只读访问：返回 root 当前已注册的 writer；不存在返回 None（不创建）。"""
        with self._lock:
            return self._writers.get(root)

    def close_all(self, timeout: float = 10.0, *, permanent: bool = False) -> bool:
        """落盘并关闭全部 writer。返回是否全部干净关闭。

        permanent=True（应用退出）：永久关闭提交入口，之后不再创建新 writer。
        permanent=False（测试隔离）：允许后续提交重建 writer。

        顺序（全审 P3-5）：锁内**先置「关闭中」标志再清表**，锁外逐个 close。
        旧实现先 clear 再逐个 close——清表后、旧 writer 关完前的窗口期里
        并发 save() 会看到空注册表并新建同 root writer，与旧 writer 并发
        落盘（双 writer 竞态）。置标志后该窗口期的新提交被明确拒绝；
        close 全部完成后复位标志，后续提交自然重建新 writer。

        重叠防护（B9 复审 P2）：两个线程重叠进入 close_all 时，后进入者
        不能在自己的 finally 里提前复位 _closing（第一个可能仍在锁外关闭
        旧 writer）。用 _closing_depth 计数：每个进入者 +1、finally -1，
        仅当深度归零（最后一个关闭者完成）才复位 _closing。第二个调用拿
        到的注册表为空时直接返回 True（实际关闭由第一个完成，幂等）。

        永久语义（B9 R2 复审 P1 权威规则）：permanent=True 置位 _shutdown
        的同时登记永久关闭在飞计数与发起代次——供 reset_for_tests 判断
        是否与本关闭交错，避免并发测试重置把退出屏障清掉。
        """
        with self._lock:
            if permanent:
                self._shutdown = True
                self._permanent_closers += 1
                self._permanent_epoch += 1
            self._closing_depth += 1
            self._closing = True
            writers = list(self._writers.values())
            self._writers.clear()
        ok = True
        try:
            for w in writers:
                if not w.close(timeout=timeout):
                    ok = False
        finally:
            with self._lock:
                if permanent:
                    self._permanent_closers -= 1
                self._closing_depth -= 1
                if self._closing_depth <= 0:
                    self._closing_depth = 0
                    self._closing = False
        return ok

    def close_root(self, root: Path, timeout: float = 10.0) -> bool:
        """落盘并关闭指定 root 的 writer（批5.2「退出这只」窗级收口），
        不置永久屏障——其它窗的 writer 保持不变。

        批5.2 P1-7：关闭屏障改为 per-root（_closing_roots 只含目标 root），
        关 A 窗 writer 期间 B 窗 save() 不被拒（旧实现用全局 _closing 会跨窗
        拒绝，与 docstring「不影响其它窗」承诺相悖）。仍与 close_all 共用
        关闭深度计数：重叠关窗期间全局 _closing 保持为真直到全部关闭者结束。
        只 pop 目标 root，其它窗的 writer 原样保留。
        """
        with self._lock:
            self._closing_roots.add(root)
            self._closing_depth += 1
            w = self._writers.pop(root, None)
        ok = True
        try:
            if w is not None and not w.close(timeout=timeout):
                ok = False
        finally:
            with self._lock:
                self._closing_roots.discard(root)
                self._closing_depth -= 1
                if self._closing_depth <= 0:
                    self._closing_depth = 0
                    self._closing = False
        return ok

    def reset_for_tests(self) -> None:
        """公开测试重置接口：关闭全部 writer 并复位永久关闭屏障。

        等价于旧 conftest 的「close_all_writers() + _shutdown = False」
        两步，供测试隔离使用；conftest/用例不再直接触碰 `_shutdown`
        私有状态。幂等：注册表已空/屏障已复位时是无操作。
        与 close_all 一致使用关闭深度计数：与重叠的 close_all 并发时，
        屏障由最后一个关闭者统一复位（B9 复审 P2）。

        永久语义（B9 R2 复审 P1 权威规则）：**永久关闭优先于并发测试重置**。
        `_shutdown` 是应用退出屏障（生产路径只有 permanent=True 的退出
        close_all，从不调用本接口）；本接口只在测试串行 teardown 里复位
        屏障。因此仅在「本 reset 与 permanent close 完全无交错」时允许
        复位 `_shutdown`：
        - 开始时无永久关闭在飞（_permanent_closers == 0）；
        - 期间无新的永久关闭发起（_permanent_epoch 未前进）。
        一旦与 permanent close 交错，保留屏障（测试用例应自行先等永久
        关闭完成，或显式再 reset 一次做串行复位）。
        """
        with self._lock:
            perm_closers_at_start = self._permanent_closers
            perm_epoch_at_start = self._permanent_epoch
            writers = list(self._writers.values())
            self._writers.clear()
            self._closing_depth += 1
            self._closing = True  # 与 close_all 一致：关闭窗口期拒绝新 writer
        try:
            for w in writers:
                w.close(timeout=10.0)
        finally:
            with self._lock:
                if (perm_closers_at_start == 0
                        and self._permanent_epoch == perm_epoch_at_start):
                    self._shutdown = False
                else:
                    log.warning(
                        "reset_for_tests 与永久关闭交错，保留退出屏障"
                        "（_shutdown 不复位）"
                    )
                self._closing_depth -= 1
                if self._closing_depth <= 0:
                    self._closing_depth = 0
                    self._closing = False
                self._closing_roots.clear()


# 模块级单例：共享 writer 注册表与永久关闭屏障的唯一所有权对象。
_registry = _WriterRegistry()

# 同进程跨实例（多前端各自建 SessionStore）的「读-改-写」原子锁：
# 按会话根目录分锁。跨进程无需协调——多开按 slot 分目录（审查 R3 P1）。
# 用 RLock：append_messages 已经持有本锁后还要调用 save()（同一线程重入），
# 而「会话文件 + sidecar」必须成对提交、sidecar 补写也必须与保存互斥。
_store_io_locks: dict[str, threading.RLock] = {}
_store_io_locks_guard = threading.Lock()


def _io_lock_for(root: Path) -> threading.RLock:
    key = str(root)
    with _store_io_locks_guard:
        lock = _store_io_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _store_io_locks[key] = lock
        return lock


def _writer_for(root: Path) -> _AsyncWriter | None:
    """返回 root 的共享 writer；全局或局部关闭中返回 None（调用方按拒绝处理）。"""
    return _registry.writer_for(root)


def close_all_writers(timeout: float = 10.0, *, permanent: bool = False) -> bool:
    """落盘并关闭全部 writer。返回是否全部干净关闭。

    permanent=True（应用退出）：永久关闭提交入口，之后不再创建新 writer。
    permanent=False（测试隔离）：允许后续提交重建 writer。
    """
    return _registry.close_all(timeout=timeout, permanent=permanent)


def close_writer_for_root(root: Path, timeout: float = 10.0) -> bool:
    """落盘并关闭指定会话根目录的 writer（批5.2「退出这只」窗级收口），
    不置永久屏障、不影响其它窗。返回是否干净关闭。"""
    return _registry.close_root(Path(root), timeout=timeout)


def reset_writers_for_tests() -> None:
    """公开测试重置接口：关闭全部 writer 并复位永久关闭屏障。

    conftest/测试隔离用；等价于 close_all_writers() 后复位 _shutdown。
    """
    _registry.reset_for_tests()


class SessionStore:
    def __init__(self, config_dir, instance_id=''):
        # 多开隔离：带实例 ID 时使用独立会话目录，避免多实例互覆同一会话；
        # 不传实例 ID 时保持原目录，历史会话无缝沿用。
        identity = str(instance_id or '').strip()
        suffix = f'-{identity}' if identity and identity != 'slot-0' else ''
        self.root = Path(config_dir) / f'sessions{suffix}'

    def _path(self, character_id, session_id):
        return self.root / character_id / f'{session_id}.json'

    def create(self, character_id, provider_id, system_prompt):
        return ChatSession.create(character_id, provider_id, system_prompt)

    def save(self, session) -> bool:
        """序列化（调用线程）+ 提交异步落盘。返回 False = writer 已关闭被拒绝。

        会话文件与它的 sidecar 在**同一把 io 锁内**作为**一个原子 work item**
        （``_AsyncWriter.submit_batch``）提交：worker 在同一回合里依次写这两个
        文件，读侧要么两个都还没落盘（走 pending，pending 查询按 item 粒度同时
        覆盖两条路径），要么都已落盘。中间那一刹那不再是可观测状态——分成两个
        work item 时，另一个窗口的列表刷新会看到「会话是新的、列表标题还是旧的」。

        崩溃边界：两次落盘之间进程被 kill -9，磁盘上会留下「会话新 / sidecar 旧」
        或「会话新 / sidecar 缺失」的半截状态。那是崩溃边界而不是正常操作路径：
        缺 sidecar 由列表路径的自愈迁移补写（见 ``_heal_meta``），旧 sidecar 由陈旧
        判据认出来（``_sidecar_is_current``：它的 mtime 落后于会话文件）并重建，
        所以半截状态活不过下一次列表刷新。这里不做跨文件事务，也不假装能防住它。
        """
        if _is_reserved_session_file(f'{session.session_id}.json'):
            log.warning("会话保存被拒绝（保留文件名不是会话）: %s", session.session_id)
            return False
        session.updated_at = utc_now()
        payload = json.dumps(session.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        meta = _meta_to_bytes(_meta_from_session(session, session.session_id))
        w = _writer_for(self.root)
        if w is None:
            log.warning("会话保存被拒绝（写盘已全局关闭）: %s", session.session_id)
            return False
        path = self._path(session.character_id, session.session_id)
        with _io_lock_for(self.root):
            return w.submit_batch(((path, payload), (_meta_path(path), meta)))

    def append_message(self, session, message, **options):
        """单消息便捷封装，语义见 append_messages。"""
        return self.append_messages(session, [message], **options)

    def append_messages(self, session, messages, *, isolate_corrupt=True):
        """原子「读 → 追加 → 提交」，返回 ``(更新后会话, 是否吸收外部消息)``。

        需要区分“提交被接受”和“只是更新了内存”的交付路径使用
        :meth:`append_messages_with_status`；本兼容接口的返回形状不变。
        """
        fresh, absorbed, _accepted = self.append_messages_with_status(
            session, messages, isolate_corrupt=isolate_corrupt)
        return fresh, absorbed

    def append_messages_with_status(self, session, messages, *, isolate_corrupt=True,
                                    user_anchor=None, unwritten_messages=()):
        """原子追加并返回 ``(会话, absorbed, accepted)``。

        ``accepted=True`` 只表示异步 writer 已接受，不表示磁盘写完；调用方若要做
        交付确认，仍需用 :meth:`has_pending_writes` + :meth:`flush` 做非阻塞完成屏障。
        会话不可用或原用户锚点丢失返回 ``(None, False, False)``。writer 拒绝时，
        ``unwritten_messages`` 与本次追加只留在返回的内存快照中，不算已接受。
        """
        with _io_lock_for(self.root):
            fresh, _status = self.read_session(
                session.session_id, session.character_id, isolate_corrupt=isolate_corrupt)
            if (fresh is None or (fresh.session_id, fresh.character_id)
                    != (session.session_id, session.character_id)):
                return None, False, False
            if user_anchor is not None and (fresh.created_at != session.created_at
                                            or not self._has_user_anchor(fresh, user_anchor)):
                return None, False, False
            absorbed = str(fresh.updated_at) > str(session.updated_at)
            if not fresh.messages and not fresh.workspace:
                fresh.workspace = session.workspace
            previous_count = len(fresh.messages)
            fresh.messages.extend(messages)
            accepted = self.save(fresh)
            if not accepted:
                if unwritten_messages:
                    batch = fresh.messages[previous_count:]
                    del fresh.messages[previous_count:]
                    known = {message.message_id for message in fresh.messages}
                    for message in (*unwritten_messages, *batch):
                        if message.message_id not in known:
                            fresh.messages.append(message)
                            known.add(message.message_id)
                log.warning("会话追加未落盘（写盘已关闭）: %s", session.session_id)
            return fresh, absorbed, accepted

    @staticmethod
    def _has_user_anchor(session, user_anchor) -> bool:
        return user_anchor is None or any(
            message.role == "user" and message.message_id == user_anchor
            for message in session.messages
        )

    def prepare_turn(self, session, user_anchor, *, roleplay=None):
        """Read the live conversation and optionally update just its roleplay state."""
        with _io_lock_for(self.root):
            fresh, status = self.read_session(session.session_id, session.character_id)
            if fresh is None:
                return None, status
            if not self._has_user_anchor(fresh, user_anchor):
                return fresh, "anchor_missing"
            if roleplay is not None:
                scene, cast = roleplay
                _state, changed = sync_session(fresh, scene=scene, cast=cast, anchor=user_anchor or "")
                if changed and not self.save(fresh):
                    return fresh, "rejected"
            return fresh, "readable"

    def append_reply(self, session, reply, *, user_anchor=None):
        """Submit an anchored reply and capture a ticket covering just this submission."""
        with _io_lock_for(self.root):
            writer = _registry.get_writer(self.root)
            start = writer.write_watermark() if writer is not None else 0
            fresh, absorbed, accepted = self.append_messages_with_status(
                session, [reply], isolate_corrupt=False, user_anchor=user_anchor)
            if not accepted:
                return fresh, absorbed, None
            writer = _registry.get_writer(self.root)
            return fresh, absorbed, (start, writer.write_watermark()) if writer is not None else None

    def has_pending_writes(self) -> bool:
        """本目录是否还有已接受但未完成的写入；只读状态，绝不在 GUI 上等待。"""
        writer = _registry.get_writer(self.root)
        return bool(writer is not None and writer.pending_ops())

    def delivery_ticket(self):
        """→ 本目录 writer 的交付票据（写盘水印 + 已失败的最高序号）；没有 writer → ``None``。

        交付屏障**每次**取一张自己的票：别人的 flush 会清掉全局失败计数，票据不会。
        """
        writer = _registry.get_writer(self.root)
        if writer is None:
            return None
        return writer.delivery_ticket()

    def ticket_state(self, ticket) -> str:
        """→ ``pending`` / ``ok`` / ``failed``：这张票据自己的答案（没有 writer = failed）。"""
        writer = _registry.get_writer(self.root)
        if writer is None:
            return "failed"
        return writer.ticket_state(ticket)

    def wait_for_ticket(self, ticket, timeout: float) -> None:
        writer = _registry.get_writer(self.root)
        if writer is not None:
            writer.wait_for_ticket(ticket, timeout)

    def reply_state(self, ticket, session, reply_id) -> str:
        """A settled batch may have been coalesced into a delete or clear instead."""
        with _io_lock_for(self.root):
            status = self.ticket_state(ticket)
            if status != "ok":
                return status
            fresh, status = self.read_session(session.session_id, session.character_id)
            if fresh is None:
                return status
            if not any(message.message_id == reply_id for message in fresh.messages):
                return "anchor_missing"
            return "ok"

    def save_absorbing(self, session, *, roleplay_cleared: bool = False,
                       require_existing: bool = False) -> tuple[bool, int]:
        """整会话保存前先吸收外部追加，返回 ``(是否被接受, 吸收的消息条数)``。

        ``save`` 用调用方的内存快照覆盖整个文件：本窗生成中（busy）时别的前端
        落盘的写入——典型是文件识别摘要经 ``append_to_main_session`` 写进会话
        ——会在下一次整会话 save 时被旧快照抹掉（v1-beta 复核 F2：busy→摘要落盘
        →生成失败→重试，摘要消失）。这里在与 ``append_messages`` 同一把 io 锁内
        读最新快照，把内存里没有的（按 ``message_id`` 判定）外部消息按原顺序补进
        ``session.messages`` 再保存。

        **扮演状态也要对账**（2026-10-24 复核缺陷 1）：后台压缩成功时会把
        ``summary`` 与 v2 状态（cast/threads）一次 save 落盘，而本窗手里的快照还是
        压缩前的 v1；只吸收消息的话，这次整会话保存就把盘上的 v2 冲回去了。
        判据见 ``roleplay_state.merge_with_disk``：同一场戏以盘上为准，换了场以
        内存为准（本窗刚重建的新场景还没落盘）。合并结果同时写回内存快照，调用方
        本轮的提示词与播报 guard 因此用得上压缩产出的内容。

        `roleplay_cleared`（第二轮复核缺陷 A）是调用方对本轮**用户显式清空**的
        声明（扮演开着、场景卡与人物卡都空，见 ``roleplay_state.explicit_clear``）。
        它让"内存里没有状态"不再被当成"需要从盘上补齐"：盘上那份旧状态被删掉，
        不许复活。扮演关闭时调用方**不传**这个参数（保持旧行为：状态按设计保留）。

        只增不减：内存里已有的消息一条都不会因为这次保存消失。
        ``require_existing`` 阻止旧快照覆盖已删除或不可读的文件；检查和提交都在同一把 RLock 内。
        """
        with _io_lock_for(self.root):
            if require_existing:
                fresh, _status = self.read_session(session.session_id, session.character_id)
                if fresh is None:
                    return False, 0
            else:
                fresh = self.load(session.session_id, session.character_id)
            absorbed = _absorb_messages(session, fresh) if fresh is not None else 0
            if fresh is not None:
                merged = merge_with_disk(
                    getattr(session, "roleplay", None), getattr(fresh, "roleplay", None),
                    cleared=roleplay_cleared)
                if merged != getattr(session, "roleplay", None):
                    session.roleplay = merged
            return self.save(session), absorbed

    def save_roleplay(self, session, state) -> bool:
        """只更新会话里的**扮演状态**一个键（`pet/chat/roleplay_state.py` 的产物）。

        v1 的写入口是"场景卡指纹变了"（换卡才写，低频），而调用方手里是它自己那份
        内存快照：整会话 ``save`` 会把别人刚落盘的摘要/消息盖回去。这里在与
        ``append_messages`` **同一把 io 锁**内读最新快照、只改 ``roleplay`` 再走既有的
        ``save``——同一条写盘通道、同一把锁，不新增 sidecar/线程/队列。

        返回是否被接受（writer 已关闭 → False，与 ``append`` 的"拒绝可观测"同口径）。
        """
        with _io_lock_for(self.root):
            fresh = self.load(session.session_id, session.character_id)
            if fresh is None:
                return False
            fresh.roleplay = dict(state or {})
            session.roleplay = dict(fresh.roleplay)
            return self.save(fresh)

    def flush(self, timeout: float = 10.0) -> bool:
        """等待本目录所有已提交写盘完成；有失败/超时返回 False。"""
        w = _registry.get_writer(self.root)
        if w is None:
            return True  # 从未写过，无事可等
        return w.flush(timeout=timeout)

    def _parse(self, raw: bytes):
        try:
            return ChatSession.from_dict(json.loads(raw.decode("utf-8")))
        except (ValueError, KeyError, TypeError, OverflowError):
            return None

    def load(self, session_id, character_id=None):
        session, _status = self.read_session(session_id, character_id, isolate_corrupt=True)
        return session

    def read_session(self, session_id, character_id=None, *, isolate_corrupt=False):
        """Return (snapshot, status): readable, missing (including a pending delete), or unreadable.

        Unlike load(), a deletion probe leaves corrupt or inaccessible files untouched.
        """
        if _is_reserved_session_file(f'{session_id}.json'):
            return None, "missing"
        for path, op in _pending_paths(self.root, session_id, character_id).items():
            if _is_sidecar(path) or op.guarded:
                continue
            if op.payload is None:
                return None, "missing"
            session = self._parse(op.payload)
            return (session, "readable") if session is not None else (None, "unreadable")
        paths = [self._path(character_id, session_id)] if character_id \
            else list(self.root.glob(f'*/{session_id}.json'))
        if not paths:
            return None, "missing"
        path = paths[0]
        try:
            return ChatSession.from_dict(json.loads(path.read_text(encoding='utf-8'))), "readable"
        except FileNotFoundError:
            return None, "missing"
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            if isolate_corrupt:
                _isolate_corrupt(path)
            return None, "unreadable"

    def list(self, character_id):
        """会话列表（**完整对象，逐会话反序列化消息体**）。

        生产代码不调用：GUI 列表路径一律走 ``list_meta()``。本方法现在的用途只有
        两个——测试里的**对照 oracle**（``list_meta`` 的每一项与它逐条比对，见
        ``test_list_meta_matches_full_list_content``）和需要每条会话正文的一次性
        脚本。新增生产调用前先问一句：是不是只要元信息？

        代价参照（同一批 40 会话 × 13 条 = 229KB，本机热态中位数，口径见
        ``list_meta``）：本方法把每条会话都反序列化一遍；4.4.1 之前首开对话窗走
        **两遍**全量反序列化，冷态实测 1474ms / +24.8MB 堆峰值。
        """
        sessions = []
        for meta in self.list_meta(character_id):
            session = self.load(meta.session_id, character_id)
            if session is not None:
                sessions.append(session)
        return sessions

    def list_meta(self, character_id) -> list[SessionMeta]:
        """会话列表（轻量元信息：不反序列化消息体，按 updated_at 倒序）。

        会话旁边有一个机器生成的 sidecar（``<session_id>.meta``，写路径见
        ``save()``），列表只读 sidecar：消息体一个字节都不进 Python 对象。只有
        **缺 sidecar** 的旧会话、sidecar 损坏、或 sidecar 比会话文件旧（写失败/
        崩溃半截/手改会话 json）时才整份解析一次并补写（自愈迁移，见
        ``_read_meta``/``_heal_meta``），此后每会话都走快路径。读不出会话的
        文件按 ``load()`` 的老规矩改名隔离（``.corrupt-*``）后跳过。

        目录遍历只做**一次** ``os.scandir``（``_scan_sessions_dir``）：顺手分出会话、
        sidecar 和上一版的 ``<id>.meta.json``，把旧名字就地改名成 ``<id>.meta``
        （``_migrate_legacy_sidecars``，sidecar 不许待在 ``*.json`` 命名空间里），
        再把会话文件已经不在的 sidecar 删掉（``_drop_orphan_sidecars``）。枚举本身
        带着 mtime，陈旧判据因此不额外 stat（见 ``_mtime_ns``）。这两步的破坏性动作
        都**提交给写盘 worker 执行**（``submit_guarded``），在 worker 执行点复核一次
        内容/存在性再动手：提交侧复核与 unlink 之间的窗口由此闭合，方法是异步的——
        断言文件已被清理要先 ``flush()``。

        ``.meta.json`` 与会话 ``<id>.meta`` 的存储键同形，分类**按内容**（
        ``_looks_like_sidecar``）而不是按兄弟文件推定：目录里出现这种名字时每次
        刷新多一次读+解析。正常安装里会话 id 是 uuid4 hex（永不以 ``.meta`` 结尾）、
        旧名字迁完就消失，所以这条路径平时为 0 次；实测最坏情况（40 个会话的 id
        全部以 ``.meta`` 结尾）本方法 16.4ms（区间 15.4–16.9ms，同机同批，普通 id
        同批 7.2ms / 6.7–7.4ms）：多出来的成本是每会话一次分类解析。

        **性能口径（唯一口径，本机实测可复现：``.scratch/sidecar-bench/bench3.py``；
        Windows 11 / NTFS / Defender 实时防护开，Python 3.13，样本 40 会话 × 13 条
        消息 = 229KB 会话 JSON，热态取 9 次中位数，连跑三次取区间）**：
        - 本方法 7.5–8.0ms，``ChatSession.from_dict`` **0 次**（加陈旧判据之前同一批
          7.8–8.1ms：差在噪声内，枚举已带 mtime，判据本身不额外 stat）；
        - 首开 ``latest()`` 7.4–8.0ms = 本方法 + 命中那一条的整份解析（1 次 / 13 条
          消息，单条 ``load()`` 0.5ms）；
        - 未迁移目录首开 65–67ms：每会话一次全量解析 + 补写 sidecar（落盘另 43–46ms），
          **一次性**成本，之后同一目录 7.1–7.8ms。
        旧路径的历史数字（470ms / 1474ms / 46.9ms）出自三个不同实现与测量条件
        （单遍全量 ``list()`` / 首开两遍 / 截断解析版），换实现后彼此不再可比，
        只留作「为什么改」的证据；引用性能时一律用上面三个。

        **先取 pending 快照，再读磁盘，且 pending 已覆盖（保存/删除）的路径一律
        不读磁盘**：先读磁盘后取快照会留下一个窗口——读到的旧文件内容配上「刚
        落盘完成、已从 pending 移除」的快照，两边都看不到新内容，列表给出旧标题
        而 ``load()`` 已是新标题；未落盘的删除还要多一层原因：读线程持有读句柄
        时后台 ``unlink`` 在 Windows 上会撞 PermissionError（WinError 32/13，
        批量删会话时的间歇性失败）。因此 pending 层（未落盘快照/删除）优先，
        read-your-writes 与 ``load()`` 一致。

        **pending 层只投影内容型操作**：显式删除是墓碑，立即生效；条件维护
        （``_PendingOp.guarded``，旧名改名/丢弃与孤儿清理）的 guard 还没在 worker
        执行点跑过，磁盘内容仍是真相，读侧对它无意见——不这么分，一条已经落盘的
        会话会被「还没执行的清理」从列表里抹掉。
        """
        folder = self.root / character_id
        # 条件维护（旧名改名/丢弃、孤儿清理）在 guard 执行前不改变磁盘内容，读侧对它
        # 无意见：把它当「这个路径没有 pending」，照读磁盘。只有显式删除（payload None
        # 且无 guard）才是墓碑——否则「登记了清理、还没执行」这段时间里，一条正常
        # 会话会从列表里消失（第五轮复核 ``NEW_GUARDED_PENDING_MASKS_REAL``）。
        pending = {
            path: op
            for path, op in _pending_for_dir(self.root, folder).items()
            if not op.guarded
        }
        pending_json: dict[str, bytes | None] = {}
        pending_meta: dict[str, bytes | None] = {}
        for path, op in pending.items():
            session_id = _session_id_from_path(path)
            if _is_sidecar(path):
                pending_meta[session_id] = op.payload
            else:
                pending_json[session_id] = op.payload

        found: dict[str, SessionMeta] = {}
        # pending 覆盖的会话：未落盘的保存/删除在这里立即生效（不读磁盘）
        for session_id in set(pending_json) | set(pending_meta):
            json_payload = pending_json.get(session_id, _MISSING)
            meta_payload = pending_meta.get(session_id, _MISSING)
            if json_payload is None or meta_payload is None:
                continue  # 未落盘的删除（两个文件一起删）：列表里没有它
            meta = None
            if meta_payload is not _MISSING:
                meta = _meta_from_sidecar(meta_payload, session_id)
            if meta is None and json_payload is not _MISSING:
                # sidecar 还没提交（成对提交之间的瞬间）时，用 pending 的会话
                # 字节推导，别让列表在这条缝里少一个会话或给出旧标题
                meta = _meta_from_payload(json_payload, session_id)
            if meta is not None:
                found[session_id] = meta
        if folder.is_dir():
            sessions, sidecars, legacy = _scan_sessions_dir(folder)
            self._migrate_legacy_sidecars(folder, legacy)
            for session_id, entry in sessions.items():
                if session_id in pending_json or session_id in pending_meta:
                    continue  # pending 已覆盖：磁盘内容是旧的，读它只会读到竞态
                side_entry = sidecars.get(session_id)
                side_path = None if side_entry is None else Path(side_entry.path)
                side_mtime_ns = None if side_entry is None else _mtime_ns(side_entry)
                if side_entry is None and session_id in legacy:
                    # 迁移改名交给 worker 之后，改名可能还没执行：旧名那份已经按内容
                    # 验明是 sidecar，直接当 sidecar 读，别为一次改名多付一次整份解析
                    # （枚举值带着 mtime，够不着就不当它存在）
                    legacy_ns = _mtime_ns(legacy[session_id])
                    if legacy_ns is not None:
                        side_path = Path(legacy[session_id].path)
                        side_mtime_ns = legacy_ns
                meta, heal, signature = _read_meta(
                    Path(entry.path),
                    session_mtime_ns=_mtime_ns(entry),
                    sidecar_mtime_ns=side_mtime_ns,
                    sidecar_path=side_path,
                )
                if meta is None:
                    continue
                found[session_id] = meta
                if heal:
                    self._heal_meta(Path(entry.path), meta, signature)
            self._drop_orphan_sidecars(folder, sessions, sidecars, legacy, pending_json, pending_meta)
        return sorted(found.values(), key=lambda x: x.updated_at, reverse=True)

    def _migrate_legacy_sidecars(self, folder: Path, legacy: dict[str, os.DirEntry]) -> None:
        """上一版的 ``<id>.meta.json`` 就地改名成 ``<id>.meta``（一次性）。

        为什么必须迁：``*.meta.json`` 待在 ``*.json`` 命名空间里，4.4.0 回退后的
        ``list()`` 把目录里每个 ``*.json`` 都当会话——sidecar 就变成一行空会话，
        在那一行里发消息还会覆盖真实会话文件（probe4 实测）。

        **只迁移验明是 sidecar 的文件**（``_legacy_entry_is_sidecar``，动作前按内容
        复核一次）：``<id>.meta.json`` 与会话 ``<id>.meta`` 的存储键同形，凭兄弟
        ``<id>.json`` 存在就推定它是派生物会删掉真实正文。内容像真实会话就留在
        旧名字上（宁可留着旧名不迁移，也不做不可逆的误删）。

        **改名而不重写**：rename 保留 mtime，陈旧判据（``_sidecar_is_current``）
        因此照样成立——上一版留下的旧 sidecar 若本来就比会话文件旧，改名后仍会被
        判陈旧并重建，不会因为迁移而被「洗白」。新名字 ``<id>.meta`` 已经存在时丢掉
        旧文件（两者都是同一个派生物，真旧了照样由同一个判据重建）。会话文件已经
        不在的旧 sidecar 是孤儿，直接删掉（改名只会把垃圾换个地方放）。改名失败
        （瞬时占用）就留给下次刷新：本次孤儿清理不动它（会话还在），下次扫描再迁。

        三个分支的动作都**交给 writer 执行**（``submit_guarded``），并在执行点再复核
        一次前提（内容仍是 sidecar、会话文件仍不在、目标名字仍被占/仍空着）：这份
        复核与真正的 unlink/rename 之间必须没有任何同进程写盘可以插进来，否则另一个
        窗口刚落盘的 ``<id>.meta.json`` 正文（会话 ``<id>.meta`` 的唯一真身）会被当
        旧 sidecar 删掉/改名——第四轮复核实测 ``real_session_exists`` True→False。
        """
        ops = []
        for session_id, entry in legacy.items():
            if not _legacy_entry_is_sidecar(entry):
                continue  # 同形文件此刻内容像真实会话：不动它
            legacy_path = Path(entry.path)
            session_path = folder / f'{session_id}.json'
            target = _meta_path(session_path)
            if not session_path.is_file():
                # 会话已经不在：旧 sidecar 就是孤儿，改名只会把垃圾换个地方放
                ops.append((legacy_path, _guarded_sidecar_delete(legacy_path, session_path), None))
            elif target.exists():
                ops.append((legacy_path, _guarded_duplicate_drop(legacy_path, target), None))
            else:
                ops.append((legacy_path, _guarded_sidecar_move(legacy_path, target), target))
        if not ops:
            return  # 旧名都迁完后这条路径 0 成本：不为纯读操作建 writer
        w = _writer_for(self.root)
        if w is None:
            return  # 写盘已关闭：破坏性动作一律不做，留给下次刷新
        if not w.submit_guarded(ops):
            log.debug("旧 sidecar 迁移未登记（写盘已关闭）: %d 项", len(ops))

    def _drop_orphan_sidecars(
        self, folder: Path,
        sessions: dict[str, os.DirEntry],
        sidecars: dict[str, os.DirEntry],
        legacy: dict[str, os.DirEntry],
        pending_json: dict[str, bytes | None],
        pending_meta: dict[str, bytes | None],
    ) -> None:
        """会话文件已经不在的 sidecar 顺手删掉（会话的派生物，没有会话就是垃圾）。

        会话文件被外部删掉（另一个前端、用户手删、同步工具）时 sidecar 会留成孤儿；
        旧实现只在「隔离损坏文件」时删 sidecar，孤儿于是永远躺在目录里。这里在列出
        会话的同一趟里清掉，目录枚举的结果直接复用（不再扫第二遍）。

        ``sessions`` 是本次枚举看到的会话 id；不在其中的仍要再 stat 一次
        ``<id>.json``——枚举与删除之间另一个窗口可能刚落盘了新会话（会话文件先写、
        sidecar 后写），只按枚举结果删就会误删刚写好的 sidecar。pending 覆盖的路径
        一律不碰：那是未落盘的保存/删除，由它们自己收口。旧名（``.meta.json``）条目
        删之前还要按内容复核（``_legacy_entry_is_sidecar``）：同形文件不是派生物。

        与迁移一样，删除**交给 writer 执行**并在执行点复核（会话文件仍缺席、旧名条目
        内容仍是 sidecar）：上面那两次 stat 与真正的 unlink 之间的窗口期内，另一个
        窗口可能刚把「会话 + sidecar」成对写下来，那时删掉的就是刚写好的 sidecar。
        """
        covered = set(pending_json) | set(pending_meta)
        ops = []
        for session_id, entry in (*sidecars.items(), *legacy.items()):
            if session_id in sessions or session_id in covered:
                continue
            session_path = folder / f'{session_id}.json'
            if session_path.is_file():
                continue  # 枚举之后才落盘的新会话：不是孤儿
            if not _legacy_entry_is_sidecar(entry):
                continue  # 同形文件此刻内容像真实会话：不是派生物，绝不删
            path = Path(entry.path)
            ops.append((
                path,
                _guarded_orphan_unlink(
                    path, session_path,
                    check_content=entry.name.lower().endswith(_LEGACY_META_SUFFIX),
                ),
                None,
            ))
        if not ops:
            return
        w = _writer_for(self.root)
        if w is None:
            return  # 写盘已关闭：破坏性动作一律不做，留给下次刷新
        if not w.submit_guarded(ops):
            log.debug("孤儿 sidecar 清理未登记（写盘已关闭）: %d 项", len(ops))

    def _heal_meta(
        self, path: Path, meta: SessionMeta, signature: tuple[int, int, int] | None,
    ) -> None:
        """补写缺失/损坏的 sidecar（自愈迁移）：写盘关闭/失败只是下次再补。

        读侧已经为这个会话整份解析过一次，这里把结果补回去——迁移每会话只发生
        一次。但「读」与「补写」之间隔着整份解析（几十毫秒到几百毫秒），期间
        另一个窗口完全可能保存或删除这条会话。补写前在同一把 io 锁内复核读时的
        前提是否**仍然成立**，任一条不成立就放弃（放弃的代价只是下次刷新再解析
        一次；写错则是列表永久显示旧标题）：

        1. pending：此刻有该会话的保存/删除在飞（会话文件或 sidecar 任一路径），
           它们带来的内容才是新的，不能用刚读到的旧内容覆盖；
        2. 文件签名：读那份内容时会话文件长什么样（``_read_meta`` 记下
           mtime_ns+size+inode），现在必须还是那样。保存已经 flush 完成时 pending
           是空的——只有这一道能拦住「旧 meta 覆盖新 sidecar」；会话已被删除时
           签名变成 None，这一道同时拦住「复活已删会话的孤儿 sidecar」。
        签名取不到（读取期间文件被改写/无法证明稳定）同样放弃。
        """
        with _io_lock_for(self.root):
            if _pending_paths(self.root, path.stem, path.parent.name):
                return
            if signature is None or _file_signature(path) != signature:
                return
            w = _writer_for(self.root)
            if w is None:
                return
            if not w.submit(_meta_path(path), _meta_to_bytes(meta)):
                log.debug("sidecar 补写被拒绝（写盘已关闭）: %s", path.stem)

    def latest(self, character_id):
        """最近更新的会话（完整对象，含消息体）；没有会话或都读不到返回 None。

        「找最近一条」只需要元信息，命中的那一条才整份加载——首开对话窗不再
        为了挑一条而把该角色所有会话全量反序列化（old: ``list()[0]``）。
        """
        for meta in self.list_meta(character_id):
            session = self.load(meta.session_id, character_id)
            if session is not None:
                return session
        return None

    def delete(self, session) -> bool:
        if _is_reserved_session_file(f'{session.session_id}.json'):
            log.warning("会话删除被拒绝（保留文件名不是会话）: %s", session.session_id)
            return False
        w = _writer_for(self.root)
        if w is None:
            log.warning("会话删除被拒绝（写盘已全局关闭）: %s", session.session_id)
            return False
        path = self._path(session.character_id, session.session_id)
        with _io_lock_for(self.root):
            # sidecar 跟着会话走，且两者是同一个原子 work item：漏删就在目录里
            # 留下指向已删会话的孤儿文件，分两次提交还会让列表读到「会话已删、
            # sidecar 还在」的中间态。
            return w.submit_batch(((path, None), (_meta_path(path), None)))

    def delete_if_readable(self, session_id, character_id):
        with _io_lock_for(self.root):
            session, status = self.read_session(session_id, character_id)
            return (self.delete(session) if session is not None else False), status

    def update_session_labels(self, session_id, character_id, *, title=None, toggle_pin=False, pin=False):
        with _io_lock_for(self.root):
            session, _status = self.read_session(session_id, character_id)
            if session is None:
                return None
            if title is not None:
                session.custom_title = title
            if toggle_pin or pin:
                session.pinned = not session.pinned if toggle_pin else True
            return session if self.save(session) else None

    def clear(self, session):
        with _io_lock_for(self.root):
            fresh, _status = self.read_session(session.session_id, session.character_id)
            if fresh is None:
                return None
            fresh.messages.clear()
            return fresh if self.save(fresh) else None


def _session_id_from_path(path: Path) -> str:
    """pending/当前路径 → 会话 id：``s1.json`` 是会话 ``s1``，``s1.meta`` 是它的 sidecar。

    当前命名只有这两种后缀，**不含**旧 sidecar 的 ``.meta.json``：``x.meta.json``
    现在是「id 以 ``.meta`` 结尾的会话」（``x.meta``）的存储文件，按旧规则剥成
    ``x`` 会让 ``load('x.meta')`` 读不到自己刚提交的 pending、``load('x')`` 反而读到
    ``x.meta`` 的正文（2026-10-22 终核缺陷）。旧后缀只属于迁移层：磁盘上已存在、
    且内容验证过是 sidecar 的旧文件（见 ``_legacy_entry_is_sidecar``），它们从不进入
    pending。

    只比 ``path.stem`` 同样不够：sidecar 的 stem 是 ``s1.meta``，永远盖不住
    ``s1``——保存/删除的 sidecar 那一半就会在 pending 查询里看不见。
    """
    name = path.name
    if name.endswith(_META_SUFFIX):
        return name[:-len(_META_SUFFIX)]
    if name.endswith(".json"):
        return name[:-len(".json")]
    return path.stem


def _pending_paths(root: Path, session_id: str, character_id) -> dict[Path, _PendingOp]:
    """该会话在待写队列里的全部路径 → 有类型快照（含会话文件与它的 sidecar）。

    work item 粒度：同一个 item 内的路径同时可见，所以「会话已提交、sidecar 还没
    提交」这种半截状态在 pending 层不存在。

    返回的是 ``_PendingOp`` 而不是裸 payload：读侧要能分清「显式删除（墓碑）」与
    「条件维护还没执行（磁盘照读）」——两者 payload 都是 None，这是第五轮复核缺陷
    ``NEW_GUARDED_PENDING_MASKS_REAL`` 的根。
    """
    w = _registry.get_writer(root)
    if w is None:
        return {}
    matched: dict[Path, _PendingOp] = {}
    for path, op in w.pending_ops().items():
        if _session_id_from_path(path) != session_id:
            continue
        if character_id and path.parent.name != str(character_id):
            continue
        matched[path] = op
    return matched


def _pending_for_dir(root: Path, folder: Path) -> dict[Path, _PendingOp]:
    """该目录待写队列的**全路径**快照：路径 -> 有类型快照（含 sidecar 与 guarded）。

    读侧要能分清「显式删除（墓碑）」与「条件维护还没执行（磁盘照读）」，所以给的是
    ``_PendingOp`` 而不是裸 payload——两者 payload 都是 None。

    键序是 work item **首次**入队顺序，不代表最后提交顺序：一次 save 会把「会话 +
    sidecar」成对入队，A→B→A 之后 A 的 item 仍在 B 前面。要提交先后请用
    ``_pending_snapshot_for_dir`` / ``_pending_activity_for_dir``。sidecar 的
    ``stem`` 就是会话 id（``Path('x.meta').stem == 'x'``），按 stem 归并不会串。
    """
    w = _registry.get_writer(root)
    if w is None:
        return {}
    return w.pending_ops(folder)


def _pending_snapshot_for_dir(
    root: Path, folder: Path,
) -> list[tuple[int, Path, bytes | None]]:
    """按**提交序号**升序的待写会话快照（``(序号, 路径, payload)``）；无 writer 时为空。"""
    w = _registry.get_writer(root)
    if w is None:
        return []
    return w.pending_snapshot(folder)


def _pending_activity_for_dir(
    root: Path, folder: Path,
) -> list[tuple[float, int, Path, bytes | None]]:
    """按提交先后升序的待写会话 ``(提交时刻, 序号, 路径, payload)``；无 writer 时为空。

    提交时刻与磁盘 ``st_mtime`` 同量纲，供 :mod:`pet.chat.agent_sync` 把两类来源
    混排成一条活动时间线（序号只在同一时刻内定序）。
    """
    w = _registry.get_writer(root)
    if w is None:
        return []
    return w.pending_activity(folder)


def _written_activity_for_dir(root: Path, folder: Path) -> dict[Path, tuple[float, int]]:
    """本进程已落盘会话的 ``路径 -> (活动时刻, 提交序号)``；无 writer 时为 ``{}``（调用方退回 mtime）。"""
    w = _registry.get_writer(root)
    if w is None:
        return {}
    return w.written_activity(folder)


def _absorb_messages(session, fresh) -> int:
    """把 ``fresh`` 里内存快照没有的消息按原顺序补进 ``session.messages``。

    判定用 ``message_id``（每条消息落盘都带，跨前端稳定）。返回补了几条：
    0 表示内存已经是最新（不需要重绘/额外提示）。

    ``known`` 在吸收过程中同步扩充：外部批次里同一条消息出现两次时，第二份也
    得被认成"已有"，否则同一 id 会被吸收两遍（复核 R2 P3）。
    """
    known = {message.message_id for message in session.messages}
    missing = []
    for message in fresh.messages:
        if message.message_id in known:
            continue
        known.add(message.message_id)
        missing.append(message)
    if not missing:
        return 0
    session.messages.extend(missing)
    return len(missing)
