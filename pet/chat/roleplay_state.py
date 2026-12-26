# -*- coding: utf-8 -*-
"""扮演状态（roleplay state）v1+v2 —— 纯函数层，**零 Qt、零磁盘**。

设计稿：`docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md`（4.5.0 P2-1）。
落点是 `ChatSession.roleplay`（与 `summary` 平级），注入点是
`PromptBuilder.build_messages` 的 system（场景卡之后、记忆之前）。

为什么本模块的状态块不进 `AgentRuntime`：`AgentRuntime` 是工具循环唯一可见的每回合
运行环境，状态块（`render_state` 的正文、`cast`/`threads` 的结构化字段）进去就等于
把可信端设定交给工具面。**准确口径**（2026-10-24 复核修正，原稿写成「绝不进
AgentRuntime」是不准确的）：`AgentRuntime.status_guard` /
`config.agent_status_guard_strict` **确实**持有场景卡与人物卡的原文，但只作
"不许复述"的禁播片段——不参与 planner prompt、不进工具 schema、不进工具结果，
agent 侧既不读也不返回。扮演状态本身（本模块的状态块与清单之外的字段）对 agent
同样只有这一种形态：本模块只提供要禁播的片段，不提供任何要注入的东西。

存什么 / 不存什么（设计稿 §2）：
- 存：当前场景卡是哪一版（`scene_rev` + `scene` 首行）、场景起点（`started_at`）、
  写入时的锚点消息（`anchor`，用于现算轮数）、仅诊断用的 `source`；
- 不存：已发生的事实/剧情（messages 与摘要里已有）、自创人物名单（每轮从配置派生）、
  演了多少轮（由 `anchor` 之后的用户消息现算）；
- v2 额外存（只有压缩请求能稳定产出）：`cast`（≤5 项，name≤12 / note≤20）与
  `threads`（≤3 条，每条≤40 字）。

失败方向一律是"降级为空"：畸形 / 未知版本 / 超限 / 凭据形态 → `{}`，
调用方据此逐字节回到没有状态时的旧行为（`render_state` 返回空串）。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Iterable

from .credential_shapes import credential_kind

#: 注入段的固定标题；空状态不产生任何注入文本。
STATE_HEADER = "【场景状态】"

#: 结构版本：v1 = 场景卡指纹 + 起点 + 锚点；v2 = 追加压缩产出的 cast/threads。
#: 未知版本整块丢弃（宁可没有状态，也不拿一版不认识的字段去猜）。
STATE_VERSION_V1 = 1
STATE_VERSION_V2 = 2
SUPPORTED_VERSIONS = (STATE_VERSION_V1, STATE_VERSION_V2)

#: 字段上限（设计稿 §2 的表格）。
SCENE_MAX_CHARS = 60          # 场景卡首行，仅展示/提示
REV_CHARS = 12                # sha1(...)[:12]
ANCHOR_MAX_CHARS = 32         # 写入时最后一条消息 id
CAST_MAX_ITEMS = 5
CAST_NAME_MAX_CHARS = 12
CAST_NOTE_MAX_CHARS = 20
THREADS_MAX_ITEMS = 3
THREAD_MAX_CHARS = 40
#: 线索进播报 guard（宽松档）的最短长度：宽松档的整串命中不看长度，1 个字的线索
#: （「药」）会把任何含那个字的播报一起杀成中性行，代价高于收益；2 字起才算真线索。
GUARD_THREAD_MIN_CHARS = 2

#: 整块落盘上限：超限整块拒绝写入（**不截断后假装成功**）。
V1_BLOCK_MAX_CHARS = 300
V2_BLOCK_MAX_CHARS = 600
#: 注入上限（设计稿 §6）：v1 ≤80 字/轮、v2 ≤400 字/轮。
V1_RENDER_CAP = 80
V2_RENDER_CAP = 400

#: `source` 只是诊断字段，不参与任何判定。
SOURCES = ("scene_switch", "compact", "manual")

#: 压缩请求里结构化状态段的标题与两个字段标签（`compaction.STATE_PROMPT` 与
#: `split_summary_response` 共用这一份，不许各写一个字符串）。
EXTRACT_HEADER = "【状态】"
_CAST_LABELS = ("在场人物", "人物", "在场")
_THREAD_LABELS = ("未收束线索", "线索")
#: 一行太短（连 3 个字都不到）就不值得渲染，留给前一段。
_MIN_RENDER_LINE = 6

_REV_RE = re.compile(r"[0-9a-f]{12}")
_WS_RE = re.compile(r"\s+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
#: cast/threads 的项内分隔符（模型可能用全角或半角分号，也可能用竖线）。
_ITEM_SPLIT_RE = re.compile(r"[;；|]")


# ---------------------------------------------------------------- 指纹
def scene_revision(scene, cast) -> str:
    """场景卡指纹 `sha1(scene + "\\x00" + cast)[:12]`；两张卡都空 → 空串。

    空串是"没有场景卡"的唯一信号：调用方据此既不写状态、也不注入。用 `\\x00`
    分隔两个字段，否则 `("ab", "c")` 与 `("a", "bc")` 会撞同一指纹。
    """
    scene_text = str(scene or "").strip()
    cast_text = str(cast or "").strip()
    if not scene_text and not cast_text:
        return ""
    digest = hashlib.sha1(
        (scene_text + "\x00" + cast_text).encode("utf-8")).hexdigest()
    return digest[:REV_CHARS]


def explicit_clear(scene, cast) -> bool:
    """扮演开着、两张卡都空 → 这一轮是**用户显式清空**（第二轮复核缺陷 A）。

    必须与另外两种"内存里没有状态"区分开，否则旧状态会从盘上复活：

    - **显式清空**（本函数为真）：用户把场景卡与人物卡都清空了，扮演开关仍然开着。
      这是决定，不是缺失——`next_state` 返回 `{}`，调用方必须把"清空"这件事告诉
      落盘方（`save_absorbing(..., roleplay_cleared=True)` / `save_roleplay(…, {})`），
      盘上那份旧状态要被**删掉**，不许当成"内存没有快照"补齐回来；
    - **手里没有快照**（调用方没同步过）：按盘上补齐——这是
      `merge_with_disk(..., cleared=False)` 的行为；
    - **扮演关闭**：调用方根本不调 `sync_session`，状态按设计**保留**（关掉再打开
      同一张卡，故事接着演）。

    只判"两张卡是否都空"，不看 `clean_state` 的成败：卡里有凭据形态文本时也返回
    False（那不是用户清空），宁可保留旧状态。
    """
    return not scene_revision(scene, cast)


# ---------------------------------------------------------------- 清洗
def _clean_line(value, maximum: int) -> str:
    """单行文本：非 str 一律丢弃（不做 ``str()`` 强转），压空白、去控制字符、带上限。"""
    if not isinstance(value, str):
        return ""
    text = _CONTROL_RE.sub(" ", value)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > maximum:
        text = text[:max(1, maximum - 1)] + "…"
    return text


def _clean_cast(raw) -> list[dict]:
    """cast 项清洗：最多 :data:`CAST_MAX_ITEMS` 项，每项 name/note 各自有上限。"""
    if not isinstance(raw, (list, tuple)):
        return []
    items: list[dict] = []
    for entry in raw:
        if isinstance(entry, dict):
            name = _clean_line(entry.get("name"), CAST_NAME_MAX_CHARS)
            note = _clean_line(entry.get("note"), CAST_NOTE_MAX_CHARS)
        else:
            name, note = _clean_line(entry, CAST_NAME_MAX_CHARS), ""
        if not name:
            continue
        item = {"name": name}
        if note:
            item["note"] = note
        if item not in items:
            items.append(item)
        if len(items) >= CAST_MAX_ITEMS:
            break
    return items


def _clean_threads(raw) -> list[str]:
    """threads 清洗：最多 :data:`THREADS_MAX_ITEMS` 条，每条有上限。"""
    if not isinstance(raw, (list, tuple)):
        return []
    threads: list[str] = []
    for entry in raw:
        text = _clean_line(entry, THREAD_MAX_CHARS)
        if text and text not in threads:
            threads.append(text)
        if len(threads) >= THREADS_MAX_ITEMS:
            break
    return threads


def _clean_started_at(value) -> str:
    """ISO8601 起点：只接受字符串且能解析；解析不了就丢（起点是可选的展示字段）。"""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        datetime.fromisoformat(value.strip())
    except ValueError:
        return ""
    return value.strip()


def _dump(state: dict) -> str:
    """状态块的落盘形态（决定"超限"的字符数口径）。"""
    return json.dumps(state, ensure_ascii=False, sort_keys=True)


def _raw_text(value, depth: int = 0) -> str:
    """把任意来源的字段值摊平成一段文本（凭据闸的输入，**截断之前**的那一份）。

    为什么必须在截断之前判：`sk-…` 这类形态的判据是"前缀 + 足够长的随机串"，
    先按字段上限截成 12 字再检测，`sk-a1B2c3D4…` 就再也不匹配任何一条形态了——
    凭据前半段照样进 system 与落盘（`PR-REPORT-SCHEDULER-WEB-GUARD-2026-10-24`
    登记过的同一类缺陷：闸必须判在原始值上）。
    """
    if depth > 4:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_raw_text(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_raw_text(item, depth + 1) for item in value)
    return ""


def _extraction_within_limits(payload: dict) -> bool:
    """压缩产出的原始字段是否**在声明上限之内**（超一个字都不收）。

    "超限整块拒绝写入，不截断后假装成功"（设计稿 §2）：模型被要求最多 5 个人物、
    每个名字 ≤12 字 / 特征 ≤20 字、最多 3 条线索各 ≤40 字。超了说明这一轮它没在
    按契约产出，那批字段不可信——错误的状态比没有状态更贵，宁可不更新。
    """
    cast = payload.get("cast")
    if cast is not None:
        if not isinstance(cast, (list, tuple)) or len(cast) > CAST_MAX_ITEMS:
            return False
        for entry in cast:
            if isinstance(entry, dict):
                name = entry.get("name")
                note = entry.get("note")
            else:
                name, note = entry, ""
            if name is not None and not isinstance(name, str):
                return False
            if note is not None and not isinstance(note, str):
                return False
            if len(str(name or "").strip()) > CAST_NAME_MAX_CHARS:
                return False
            if len(str(note or "").strip()) > CAST_NOTE_MAX_CHARS:
                return False
    threads = payload.get("threads")
    if threads is not None:
        if not isinstance(threads, (list, tuple)) or len(threads) > THREADS_MAX_ITEMS:
            return False
        for entry in threads:
            if not isinstance(entry, str) or len(entry.strip()) > THREAD_MAX_CHARS:
                return False
    return True


def clean_state(raw) -> dict:
    """任意来源的状态 → 归一后的合法状态；任何问题都返回 `{}`（绝不抛）。

    判据（顺序即优先级）：

    1. 不是 dict / `v` 不是 1 或 2（`True` 也不算）/ 指纹不是 12 位小写 hex → `{}`；
    2. 各字段按**自己的上限**清洗（非 str 丢弃、控制字符压平、超长截断）；
    3. 未知键**忽略**（旧版本写下的新键、新版本写下的旧键都不许炸）；
    4. 整块命中凭据形态 → `{}`：状态会进 system 并落盘进会话 JSON，闸口与记忆闸
       同源（`credential_shapes.credential_kind`）；
    5. 整块超过版本上限（v1 300 / v2 600 字符）→ `{}`，不截断后假装成功。

    v1 块里出现 v2 字段（或反之）按版本丢弃：`v` 是结构版本的唯一声明，
    版本与字段集合不一致就是畸形。
    """
    if not isinstance(raw, dict):
        return {}
    version = raw.get("v")
    if isinstance(version, bool) or version not in SUPPORTED_VERSIONS:
        return {}
    revision = raw.get("scene_rev")
    if not isinstance(revision, str) or not _REV_RE.fullmatch(revision):
        return {}
    # 凭据闸判在**原始值**上（见 ``_raw_text``）：先截断再检测等于把长前缀凭据
    # 截成认不出来的形状，那半截照样会进 system 并落盘。
    if credential_kind(_raw_text(raw)):
        return {}
    state: dict = {"v": version, "scene_rev": revision}
    scene = _clean_line(raw.get("scene"), SCENE_MAX_CHARS)
    if scene:
        state["scene"] = scene
    started_at = _clean_started_at(raw.get("started_at"))
    if started_at:
        state["started_at"] = started_at
    anchor = _clean_line(raw.get("anchor"), ANCHOR_MAX_CHARS)
    if anchor:
        state["anchor"] = anchor
    source = raw.get("source")
    if isinstance(source, str) and source in SOURCES:
        state["source"] = source
    if version == STATE_VERSION_V2:
        cast = _clean_cast(raw.get("cast"))
        if cast:
            state["cast"] = cast
        threads = _clean_threads(raw.get("threads"))
        if threads:
            state["threads"] = threads
    cap = V1_BLOCK_MAX_CHARS if version == STATE_VERSION_V1 else V2_BLOCK_MAX_CHARS
    if len(_dump(state)) > cap:
        return {}
    return state


# ---------------------------------------------------------------- 推进
def _now_text(now) -> str:
    """写进 `started_at` 的时间：给了 datetime 就用它，否则取当前 UTC 时刻。"""
    if isinstance(now, str):
        parsed = _clean_started_at(now)
        if parsed:
            return parsed
    if isinstance(now, datetime):
        moment = now if now.tzinfo is not None else now.astimezone()
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds")
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def next_state(prev, *, scene, cast, anchor="", now=None, source="scene_switch") -> dict:
    """场景卡指纹有没有变？没变原样返回，变了就地重建（v1 的唯一写入口）。

    - 没有场景卡（指纹为空）→ `{}`：扮演没开/场景卡留空时不该有状态；
    - 指纹相同 → 归一后原样返回（**不许**刷新 `started_at`/`anchor`，那是场景起点
      与轮数锚点，重写会让"本场第几轮"永远归零）；
    - 指纹不同 → 新状态只带新卡的场景首行与本次锚点，旧的 cast/threads 一并丢弃
      （换场景之后旧的在场人物与未收束线索都过期了）。
    """
    revision = scene_revision(scene, cast)
    if not revision:
        return {}
    previous = clean_state(prev)
    if previous.get("scene_rev") == revision:
        return previous
    state: dict = {
        "v": STATE_VERSION_V1,
        "scene_rev": revision,
        "started_at": _now_text(now),
    }
    scene_line = str(scene or "").strip().splitlines()[0] if str(scene or "").strip() else ""
    if scene_line:
        state["scene"] = scene_line
    if anchor:
        state["anchor"] = str(anchor)
    if source in SOURCES:
        state["source"] = source
    return clean_state(state)


def merge_extraction(base, fields, *, source="compact") -> dict:
    """压缩请求产出的结构化状态并进既有状态；任何不合格都返回 `{}`（= 保留旧状态）。

    只允许追加 v2 的 `cast`/`threads`：`scene_rev`/`scene`/`started_at`/`anchor`
    是可信端（场景卡）定下的身份，模型不许改写——否则一次摘要就能把"当前是哪一版
    场景卡"改掉，改卡的旧场景就漏回来了。

    **字段缺失 ≠ 字段为空**（2026-10-24 复核缺陷 3）：

    - 键缺失 / 值为 `None` → 这个字段"这轮没产出"，保留旧值；
    - 键存在且是空列表 → 模型明确说了"没有"，**清空**旧值（`在场人物：` 后面留空
      是设计稿 §v2 写明的合法输出；旧口径把它当"没产出"，于是旧人物永远清不掉）；
    - 两个键都缺失 → 返回 `{}`（= 保留旧状态，压缩只写摘要）。

    `base` 为空（这个会话根本没有扮演状态）时返回 `{}`：v2 不负责替 v1 起头。
    """
    previous = clean_state(base)
    if not previous:
        return {}
    payload = fields if isinstance(fields, dict) else {}
    if not _extraction_within_limits(payload):
        return {}
    has_cast = payload.get("cast") is not None
    has_threads = payload.get("threads") is not None
    if not has_cast and not has_threads:
        return {}
    state = dict(previous)
    state["v"] = STATE_VERSION_V2
    if has_cast:
        cast = _clean_cast(payload.get("cast"))
        if cast:
            state["cast"] = cast
        else:
            state.pop("cast", None)
    if has_threads:
        threads = _clean_threads(payload.get("threads"))
        if threads:
            state["threads"] = threads
        else:
            state.pop("threads", None)
    if source in SOURCES:
        state["source"] = source
    return clean_state(state)


# ---------------------------------------------------------------- 渲染
def _cast_line(cast) -> str:
    """`在场：阿澈（擦杯子）；小满（转笔）`；只有名字时也照写。"""
    parts = []
    for item in cast or ():
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        note = str(item.get("note") or "").strip()
        parts.append(f"{name}（{note}）" if note else name)
    return "在场：" + "；".join(parts) if parts else ""


def _threads_line(threads) -> str:
    parts = [str(item).strip() for item in threads or () if str(item).strip()]
    return "线索：" + "；".join(parts) if parts else ""


def render_state(state, *, turns=None) -> str:
    """状态 → system 段；空/畸形状态返回空串（调用方据此逐字节回旧行为）。

    `turns` 是"本场第几轮"，由调用方用 :func:`turns_since` 从锚点现算；
    `None` = 锚点不在当前窗口里（或没有锚点），此时**不显示轮数**——宁可少说
    一句，也不在长历史里报一个假的"第 1 轮"。

    渲染按剩余预算逐段追加：段序 场景 → 在场 → 线索 → 轮数，任何一段放不下就截断
    到预算（带省略号），连几字都放不下就整段跳过。因此 v1 ≤80 字、v2 ≤400 字是
    **硬**上限（设计稿 §6）。
    """
    current = clean_state(state)
    if not current:
        return ""
    cap = V1_RENDER_CAP if current.get("v") == STATE_VERSION_V1 else V2_RENDER_CAP
    lines = [STATE_HEADER]
    budget = cap - len(STATE_HEADER)

    def append(text: str) -> None:
        nonlocal budget
        if not text:
            return
        room = budget - 1  # 换行符本身也占预算
        if room < _MIN_RENDER_LINE:
            return
        if len(text) > room:
            text = text[: max(1, room - 1)] + "…"
        lines.append(text)
        budget -= len(text) + 1

    scene = str(current.get("scene") or "").strip()
    if scene:
        append("场景：" + scene)
    append(_cast_line(current.get("cast")))
    append(_threads_line(current.get("threads")))
    if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
        append(f"本场第 {turns} 轮")
    if len(lines) == 1:
        return ""  # 只有一个标题、没有任何内容：一个字节都不注入
    return "\n".join(lines)


def turns_since(state, messages, *, current_turn_id="") -> int | None:
    """本场第几轮：窗口里锚点**起**的用户消息数 + 1；锚点不在窗口里 → `None`。

    轮数**不落盘**（设计稿 §2）：长历史/裁剪之后仍能按 `anchor` 现算；锚点被裁掉
    就返回 `None`，调用方不显示轮数，宁可少说一句也不报假数字。

    `current_turn_id` 是本轮**待答**用户消息的 id —— 按三个装配口的真实口径，它
    还没进 `history`（`build_messages` 的 history 是它之前的历史）。2026-10-24 复核
    缺陷 4：旧口径按"锚点之后的用户消息 + 1"数，锚点那条既是第一轮、又不在窗口里，
    于是首轮（锚点就是待答消息）算不出、第二轮只报"第 1 轮"——少一轮。现在的口径：

    - 待答 id 就是锚点 → 第 1 轮；
    - 锚点在窗口里 → 从锚点（含）数用户消息，再加上还没进窗口的待答这一轮。

    不给 `current_turn_id` 时只数窗口里已有的轮次（锚点那条若本身是用户消息，算作
    第一轮）——这是纯函数层的口径，三个装配口都会把待答 id 传下来。
    """
    current = clean_state(state)
    anchor = str(current.get("anchor") or "")
    if not anchor:
        return None
    pending = str(current_turn_id or "")
    if pending and anchor == pending:
        return 1
    items = list(messages or ())
    for index, message in enumerate(items):
        if str(getattr(message, "message_id", "") or "") != anchor:
            continue
        rounds = sum(
            1 for item in items[index:]
            if str(getattr(item, "role", "") or "") == "user"
        )
        return rounds + (1 if pending else 0)
    return None


def guard_fragments(state) -> tuple[str, ...]:
    """播报**严格**档的禁播片段：v2 状态里的在场人物姓名（不做长度阈值）。

    为什么只有姓名、且走严格档：人物姓名通常 2–3 个字，走场景卡那条 4 字阈值等于把
    真名放行（`agent_progress._leaks_guard` 的 `strict` 一档就是为它开的）。场景文本仍
    走既有的宽松档（`roleplay_scene` 本来就在 `status_guard` 里，再塞进严格档会把
    「桌子」这类通用名词一并杀掉）。

    `threads` 不走这一档，走 :func:`thread_fragments`（宽松档）——理由见那里。
    """
    current = clean_state(state)
    names: list[str] = []
    for item in current.get("cast") or ():
        name = str(item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def thread_fragments(state) -> tuple[str, ...]:
    """播报**宽松**档的禁播片段：v2 状态里的未收束线索（2026-10-24 复核缺陷 6）。

    为什么线索也要进禁播：`threads` 是用户私密剧情，"播报复述一条私密线索"与
    "播报复述一个人名"是同一类泄露，不该只有人名受保护。

    为什么走宽松档而不是严格档：线索是**句子**，`agent_progress._guard_fragments`
    会按标点/空白/斜杠把它拆成片段，严格档对任何非空片段都算命中——「读 文件」
    这类线索拆出「文件」就会把「正在读文件」这种正常播报一起杀掉。宽松档的两条
    规矩正好够用：①整串永远算命中（不看长度），所以「钥匙」这种 2 字线索被原样
    复述也会被拦；②拆开的片段要 ≥`GUARD_FRAGMENT_MIN` 字才算，通用短词不误杀。
    1 个字的线索不进制（:data:`GUARD_THREAD_MIN_CHARS`）：整串命中意味着任何含那个
    字的播报都被杀，代价高于收益。已知边界（如实登记）：改写/同义化的复述仍可能
    漏过——这是既有 guard 机制的形状，本模块不新造第二套检测。
    """
    current = clean_state(state)
    threads: list[str] = []
    for item in current.get("threads") or ():
        thread = str(item or "").strip()
        if len(thread) >= GUARD_THREAD_MIN_CHARS and thread not in threads:
            threads.append(thread)
    return tuple(threads)


def _identity(cleaned: dict) -> tuple[str, str]:
    """**已清洗**状态的场景身份；调用方手上就是 `clean_state` 的产物时不重复清洗。"""
    return (str(cleaned.get("scene_rev") or ""), str(cleaned.get("anchor") or ""))


def scene_identity(state) -> tuple[str, str]:
    """场景身份 = `(scene_rev, anchor)`：同一张卡进两次是不同的两场戏。

    `scene_rev` 只说明"用的是哪一版卡"（A→B→A 会回到同一个指纹），`anchor` 说明
    "这一场从哪条消息开始"。两者合起来才够判"这次摘要/这次迟到的写回还属于当前
    这一场吗"（第二轮复核缺陷 B）。空状态 → `("", "")`。
    """
    return _identity(clean_state(state))


def merge_with_disk(memory_state, disk_state, *, cleared=False) -> dict:
    """内存快照与盘上状态对账：同一场戏以盘上为准，换了场以内存为准。

    为什么需要（2026-10-24 复核缺陷 1）：后台压缩把 v2 与 summary 一起落盘时，
    本窗手里的内存快照还是压缩前的 v1；随后一次整会话 ``save_absorbing`` 会把盘上
    更新冲掉。判据是**完整的场景身份** ``(scene_rev, anchor)``（与压缩提交判据同一
    把钥匙）：

    - 身份一致 → 这是同一场戏，盘上是**写入序最新**的那份（压缩产出的 cast/threads
      只会更全），取盘上；
    - 身份不同（`scene_rev` 变了，或同一张卡换了锚点）→ 内存里的决定还没落盘，取
      内存，下一保存即写回。**同卡换锚点也算换了场**（第三轮复核缺陷 B）：清空聊天
      记录之后本窗会把边界重绑到本场第一条消息，那时盘上那份的锚点指向已被删掉的
      消息——只比 `scene_rev` 的话盘上会赢，重绑当场被冲掉，自动压缩继续停摆。

    ``cleared=True`` 表示调用方观察到**用户显式清空**（扮演开着、两张卡都空，
    见 :func:`explicit_clear`），此时一律返回 `{}`：清空是决定而不是缺失，盘上那份
    旧状态必须被删掉，**不许**当成"内存里没有快照"补齐回来（第二轮复核缺陷 A：
    旧口径正是这样让旧场景/人物/线索复活）。扮演关闭时调用方不会传 True——那种
    情形状态按设计保留。

    两侧都先过 ``clean_state``：畸形/未知版本照旧降级为空，绝不把坏状态带进内存。
    """
    if cleared:
        return {}
    current = clean_state(memory_state)
    fresh = clean_state(disk_state)
    if not fresh:
        return current
    if not current:
        return fresh
    return fresh if _identity(fresh) == _identity(current) else current


def _anchor_present(anchor: str, messages) -> bool:
    """消息序列里还有没有这条 id（`_anchor_still_there` 与 `live_anchor` 共用一份口径）。"""
    for message in messages or ():
        if str(getattr(message, "message_id", "") or "") == anchor:
            return True
    return False


def _anchor_still_there(state, session) -> bool:
    """状态里的锚点还在这个会话的消息里吗（`False` = 那场戏的正文已经没了）。

    只在**判得清**的时候回答 `False`：

    - 状态没有锚点 → `True`（没有边界可失效；这不是本判据要处理的情形）；
    - 会话里一条消息都没有 → `True`（可能是"刚建、还没落第一条消息"，不能凭这个
      把状态清掉；下一次有消息时再判）；
    - 有消息但其中没有锚点那条 → `False`（第三轮复核缺陷 B 的确诊形态：
      `SessionStore.clear` 只清 `messages`、保留 `roleplay`，于是同一张卡继续返回
      上一场的锚点，而那条消息已经被删——`compaction._scene_boundary` 从此永远
      判不清边界，自动压缩每一轮都是空计划）。
    """
    anchor = str(state.get("anchor") or "")
    if not anchor:
        return True
    messages = getattr(session, "messages", None) or ()
    if not messages:
        return True
    return _anchor_present(anchor, messages)


def dispatch_scene(session) -> tuple[str, tuple[str, str]]:
    """派发给压缩的两件事：**可用的裁切边界**与**派发时的场景身份**。

    两者必须分开（第七轮复核缺陷 A）：边界可以是空串（锚点已不在会话里 → 无边界，
    从头挑未覆盖消息，第六轮的做法），但**身份不能因此丢**——后台要用它确认"这一批
    消息还是不是派发时那一场"。否则用户在这中间重开扮演、`sync_session` 重绑出新身份，
    后台读到的是新身份，而空边界让身份闸整条被跳过：旧批消息的摘要会被盖成**新场**的
    身份，之后开启态的压缩就会把旧内容抽进新场的 `cast`/`threads`。

    返回 `(可用边界, (scene_rev, anchor))`：没有状态（非扮演会话）→ `("", ("", ""))`，
    后台据此不新增任何检查，逐字节旧行为。
    """
    state = clean_state(getattr(session, "roleplay", None))
    anchor = str(state.get("anchor") or "")
    identity = _identity(state)
    messages = getattr(session, "messages", None) or ()
    if not anchor or not messages or not _anchor_present(anchor, messages):
        return "", identity
    return anchor, identity


def live_anchor(session) -> str:
    """交给压缩的 `scene_anchor`（**只要边界**）：锚点还在会话里才算，否则空串。

    两种失效方式，同一个方向（宁可"从头可摘要"，也不许停摆）：

    - **扮演开着**：`sync_session` 会在锚点失效时把状态重建成新的一场（第三轮复核
      缺陷 B），本函数只是再确认一次；重绑后锚点一定在消息里，因此照旧返回它；
    - **扮演关着**：按设计不调 `sync_session`（关掉再开接着演），于是**没人重绑**。
      用户这时清空聊天记录，状态里的锚点就永远找不到那条消息——把它当边界会让
      `compaction._scene_boundary` 每一轮都判"边界不可知"、计划恒空、自动压缩彻底
      停摆（第六轮复核缺陷 A）。所以这里返回空串 = 没有边界，压缩走"从窗口开头挑
      未覆盖消息"的老路（与非扮演会话同一条路径）。

    失败方向说明：边界降级只影响"从哪条消息开始摘要"。清空聊天记录之后本来就没有
    旧消息可被带进本场；手工删掉锚点消息这种极端情形下，之前的消息可能被并进本次
    摘要——这与"整段历史本来就在同一个窗口里"一致，代价远小于压缩永久停摆。

    **只有边界不够**（第七轮复核缺陷 A）：压缩还要知道"派发时是哪一场"，见
    :func:`dispatch_scene`；装配口用的是那一个，本函数是它的单值视图。
    """
    return dispatch_scene(session)[0]


def sync_session(session, *, scene, cast, anchor="", now=None) -> tuple[dict, bool]:
    """把本轮场景卡的指纹同步进 `session.roleplay`（**只改内存**）。

    返回 `(要看/注入的状态, 有没有变)`。落盘由调用方已经有的那条保存完成——
    v1 不新开写盘通道（设计稿 §4）：现代窗/经典窗随 `_begin_generation` 开头那次
    `save_absorbing` 走，快捷气泡走 `SessionStore.save_roleplay`。三个聊天面都调
    本函数，所以"边界失效"的修复在三个面上是同一份行为。

    **返回值 `{}` 有两种含义，调用方必须分开处理**（第二轮复核缺陷 A）：

    - 扮演开着但两张卡都空 → 用户显式清空：内存清空是**要落盘的决定**，调用方要把
      `explicit_clear(scene, cast)` 的结果传给落盘方（`save_absorbing(...,
      roleplay_cleared=True)`），否则盘上旧状态会在下一次整会话保存时被当"缺失"补回来；
    - 扮演关闭 → 调用方**不要调本函数**：状态按设计保留（原样不动，关掉再开接着演）。

    **同卡也要重绑边界**（第三轮复核缺陷 B）：指纹相同但状态里的锚点已不在
    `session.messages` 里时，这一场的故事正文已经不在了（清空聊天记录 / 删掉那条
    消息），旧状态里的 `cast`/`threads` 说的也是那批已删的正文。此时按"新的一场"
    重建：锚点指向本轮的 `anchor`、`started_at` 重置、旧人物与线索一并丢弃——
    与换卡同一条路径（`next_state(None, ...)`），不新造第三种状态形状。

    这里**不预清洗**内存里的旧值：`next_state` 内部已经清洗过一遍，再清洗一次只是
    在每一条消息的发送路径上多付一次凭据闸（实测 41 µs）。内存里若不是合法状态
    （只可能来自调用方手塞），比较结果自然是"变了"，于是被覆盖成清洗后的值。
    """
    previous = getattr(session, "roleplay", None)
    state = next_state(previous, scene=scene, cast=cast, anchor=anchor, now=now)
    if state and not _anchor_still_there(state, session):
        state = next_state(None, scene=scene, cast=cast, anchor=anchor, now=now)
    changed = state != previous
    if changed:
        session.roleplay = state
    return state, changed


# ---------------------------------------------------------------- v2：压缩产出
def _split_labels(line: str, labels: Iterable[str]) -> str | None:
    """`在场人物：A；B` → `A；B`；不是这几个标签的行 → None。"""
    for label in labels:
        for separator in ("：", ":"):
            prefix = label + separator
            if line.startswith(prefix):
                return line[len(prefix):].strip()
    return None


def split_summary_response(raw) -> tuple[str, dict]:
    """压缩响应 → `(摘要正文, 结构化状态字段)`。

    两个出口都必须"坏得起来"：模型没给状态段（常见，非扮演会话）→ `(整段, {})`；
    给了但一个字段标签都读不出来 → `(状态段之前的部分, {})`。调用方据此**保留旧
    状态、不写盘**，绝不拿半截数据覆盖已有状态。

    **字段缺失 ≠ 字段显式为空**（2026-10-24 复核缺陷 3）：`在场人物：` 后面留空是
    设计稿 §v2 明确允许的输出（"没有内容就把那个冒号后留空"），它必须变成
    `{"cast": []}`（= 清空旧人物），而不是"这个键不存在"（= 保留旧人物）。
    因此这里按**标签是否出现**决定键是否存在，值可能是空列表。

    摘要正文里不许留状态段：它会被注入 system，混进 `【状态】` 就是第二次出错。
    """
    text = str(raw or "")
    index = text.rfind(EXTRACT_HEADER)
    if index < 0:
        return text.strip(), {}
    summary = text[:index].strip()
    tail = text[index + len(EXTRACT_HEADER):]
    cast: list[dict] = []
    threads: list[str] = []
    cast_seen = False
    threads_seen = False
    for line in tail.splitlines():
        line = line.strip().strip("`").strip()
        if not line:
            continue
        payload = _split_labels(line, _CAST_LABELS)
        if payload is not None:
            cast_seen = True
            for item in _ITEM_SPLIT_RE.split(payload):
                item = item.strip()
                if not item:
                    continue
                name, note = item, ""
                for separator in ("：", ":"):
                    if separator in item:
                        name, note = item.split(separator, 1)
                        break
                cast.append({"name": name.strip(), "note": note.strip()})
            continue
        payload = _split_labels(line, _THREAD_LABELS)
        if payload is not None:
            threads_seen = True
            threads.extend(
                part.strip() for part in _ITEM_SPLIT_RE.split(payload) if part.strip())
    fields: dict = {}
    if cast_seen:
        fields["cast"] = cast
    if threads_seen:
        fields["threads"] = threads
    return summary, fields
