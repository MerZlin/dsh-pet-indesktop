# -*- coding: utf-8 -*-
"""扮演状态（roleplay state）v1+v2 —— 纯函数层，**零 Qt、零磁盘**。

设计稿：`docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md`（4.5.0 P2-1）。
落点是 `ChatSession.roleplay`（与 `summary` 平级），注入点是
`PromptBuilder.build_messages` 的 system（场景卡之后、记忆之前）。

为什么不在 `AgentRuntime` 里：`AgentRuntime` 是工具循环唯一可见的每回合运行环境，
把扮演正文放进去等于把可信端设定交给工具面，破坏「两张皮」边界。扮演正文对 agent
的唯一形态是播报 guard 的"不许复述"（`status_guard` / `status_guard_strict`），
本模块只提供要禁播的片段，不提供任何要注入的东西。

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

    `base` 为空（这个会话根本没有扮演状态）时返回 `{}`：v2 不负责替 v1 起头。
    """
    previous = clean_state(base)
    if not previous:
        return {}
    payload = fields if isinstance(fields, dict) else {}
    if not _extraction_within_limits(payload):
        return {}
    cast = _clean_cast(payload.get("cast"))
    threads = _clean_threads(payload.get("threads"))
    if not cast and not threads:
        return {}
    state = dict(previous)
    state["v"] = STATE_VERSION_V2
    if cast:
        state["cast"] = cast
    if threads:
        state["threads"] = threads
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


def turns_since(state, messages) -> int | None:
    """本场第几轮：锚点之后（不含锚点）的用户消息数 + 1；锚点不在窗口里 → `None`。

    轮数**不落盘**（设计稿 §2）：长历史/裁剪之后仍能按 `anchor` 现算；锚点被裁掉
    就返回 `None`，调用方不显示轮数，宁可少说一句也不报假数字。
    """
    current = clean_state(state)
    anchor = str(current.get("anchor") or "")
    if not anchor:
        return None
    items = list(messages or ())
    for index, message in enumerate(items):
        if str(getattr(message, "message_id", "") or "") != anchor:
            continue
        rounds = sum(
            1 for item in items[index + 1:]
            if str(getattr(item, "role", "") or "") == "user"
        )
        return rounds + 1
    return None


def guard_fragments(state) -> tuple[str, ...]:
    """播报**严格**档的禁播片段：v2 状态里的在场人物姓名（不做长度阈值）。

    为什么只有姓名：人物姓名通常 2–3 个字，走场景卡那条 4 字阈值等于把真名放行
    （`agent_progress._leaks_guard` 的 `strict` 一档就是为它开的）。场景文本仍走
    既有的宽松档（`roleplay_scene` 本来就在 `status_guard` 里，再塞进严格档会把
    「桌子」这类通用名词一并杀掉）；`threads` 是剧情线索不是人名，不进禁播。
    """
    current = clean_state(state)
    names: list[str] = []
    for item in current.get("cast") or ():
        name = str(item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def sync_session(session, *, scene, cast, anchor="", now=None) -> tuple[dict, bool]:
    """把本轮场景卡的指纹同步进 `session.roleplay`（**只改内存**）。

    返回 `(要看/注入的状态, 有没有变)`。落盘由调用方已经有的那条保存完成——
    v1 不新开写盘通道（设计稿 §4）：现代窗/经典窗随 `_begin_generation` 开头那次
    `save_absorbing` 走，快捷气泡走 `SessionStore.save_roleplay`。

    这里**不预清洗**内存里的旧值：`next_state` 内部已经清洗过一遍，再清洗一次只是
    在每一条消息的发送路径上多付一次凭据闸（实测 41 µs）。内存里若不是合法状态
    （只可能来自调用方手塞），比较结果自然是"变了"，于是被覆盖成清洗后的值。
    """
    previous = getattr(session, "roleplay", None)
    state = next_state(previous, scene=scene, cast=cast, anchor=anchor, now=now)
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
    给了但字段读不出来 → `(状态段之前的部分, {})`。调用方据此**保留旧状态、不写盘**，
    绝不拿半截数据覆盖已有状态。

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
    for line in tail.splitlines():
        line = line.strip().strip("`").strip()
        if not line:
            continue
        payload = _split_labels(line, _CAST_LABELS)
        if payload is not None:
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
            threads.extend(
                part.strip() for part in _ITEM_SPLIT_RE.split(payload) if part.strip())
    fields: dict = {}
    if cast:
        fields["cast"] = cast
    if threads:
        fields["threads"] = threads
    return summary, fields
