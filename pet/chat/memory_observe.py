# -*- coding: utf-8 -*-
"""来源文件的**摘要**与**一次 observe**——M3 的唯一实现（零 Qt、只读文件、不装监听）。

## 这一层回答的问题

工作区事实记下来时带着"我是从哪个文件看到的"（`sourcePath` + `sourceDigest`）。文件是
实况权威，所以过一段时间要问一句"它还是那样吗"。答案只有三种，而且三种都要分得开：

1. **一样**（摘要相等）⇒ 什么都不写。**不许为"核过了"写一行假事实**：`pet-store` 的
   判据是 `source_digest <> ?`，相等就一条都不命中，这里也不额外记账。
2. **不一样**（摘要不等）⇒ 服务端标 `review=stale`（待复核），正文一个字不改。
3. **不见了**（读不到那个文件）⇒ **也要发**，不能不发。不发的话这条记忆永远停在
   `fresh`，看起来"核对过、没问题"，而它记的那个文件早就没了。

## 三条硬口径

① **观察集只来自已记录的路径。** 这里不 walk 工作区、不装 `QFileSystemWatcher`、
   不轮询目录——"不常驻监听"因此是**结构性**的，不靠谁记得别乱扫。没有一条带
   `sourcePath` 的行 ⇒ 连一个 RPC 都不发（今天的产品就是这个状态，所以接线本身不改
   任何既有行为）。

② **摘要只算一遍、只算整份文件。** `assistant/prompt.py::read_workspace_instructions` 读的是
   `MAX+1` 字节的**截断**正文，拿那段字节算摘要就是"尾部改了也看不出来"。所以这里
   流式读**整份文件**算 sha256（分块，不整份读进内存）。同一个函数也是写入侧算
   `sourceDigest` 的唯一来源——**摘要不由模型自报**，也不由页面另算一份。

③ **`observedAt` 是 UTC 毫秒 `Z`。** 服务端的判据是
   `entry.observed_at > observation.observed_at` 的**字符串**比较
   （`crates/pet-store/src/memory.rs::observe_files`），所以格式必须与
   `pet_kernel::time::now_rfc3339_millis`（`YYYY-MM-DDTHH:MM:SS.mmmZ`）逐位同形：
   带 `+08:00` 或秒级精度会静默不标记。

## 已知的半句真话（如实标着，不假装精确）

服务端今天把"文件变了"和"文件不见了"写进**同一个** `review_reason`
（`source-changed`）。所以本模块把缺失发成一个明确不是摘要的哨兵
（`MISSING_DIGEST = "missing"`），而页面**只说**「来源文件与记录时不同」，不替服务端
断言"改过"还是"没了"。要精确到那一步需要 Rust 侧 `memory.observeFiles` 接受一个可选
`reason` 并写进 `review_reason`（约 8 行，本批未改 Rust，见交付报告"缺口"一节）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

#: 记下的来源文件**现在读不到**时发的哨兵。它不是一个摘要，服务端仍然按"不相等"标记
#: （这是如实的：记录时看到的那一份确实不再可读），但页面的措辞不许借它宣称"文件改过"。
MISSING_DIGEST = "missing"

#: 摘要的形状（与 `pet/chat/memory_client.source_digest_of_bytes` 同一形态）。
DIGEST_PREFIX = "sha256:"

#: 流式读的块大小（1 MiB）。整份文件算摘要，但不是整份读进内存。
CHUNK_BYTES = 1 << 20

#: 服务端给"来源与记录不同"的那一个原因码（`memory.rs::observe_files` 写死的字面量）。
REVIEW_REASON_SOURCE_CHANGED = "source-changed"

#: 观察只针对这一个作用域（服务端的 WHERE 里写死 `scope = 'workspace'`）。
OBSERVED_SCOPE = "workspace"


def utc_millis(moment: Any = None) -> str:
    """`YYYY-MM-DDTHH:MM:SS.mmmZ`——与 `pet_kernel::time::format_rfc3339_millis` 同形。

    服务端按**字符串**比较这个值，所以这里只产出一种形状：UTC、毫秒三位、结尾 `Z`。
    传入的 `moment` 可以是不带时区的 `datetime`（按本机时区解释）——最终一定换算到 UTC。
    """
    if moment is None:
        moment = datetime.now(timezone.utc)
    if not isinstance(moment, datetime):
        raise TypeError(f"utc_millis 要一个 datetime，拿到 {type(moment).__name__}")
    if moment.tzinfo is None:
        moment = moment.astimezone()
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def relative_source_path(text: Any) -> str:
    """一条记下的来源路径 → 工作区**相对**路径（正斜杠）；不合规返回空串。

    合规只有一种：相对、`/` 分隔、没有 `..`、没有盘符、没有前导分隔符、**没有冒号**。
    不合规的那些一律跳过：迁移导入写下的**命名空间**（`chat-memory:memory.json`）、
    绝对路径、盘符路径、上穿路径都是"核不到的文件"，拿它们去算摘要是编事实。
    冒号那一条同时挡住 Windows 上非法的文件名与命名空间的形状——两者都不是路径。
    这条判据不需要工作区根，所以它在拿到摘要之前就能把"迁移行"排除掉。
    """
    raw = str(text or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/"):
        return ""
    if ":" in raw:
        return ""
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return ""
        parts.append(part)
    return "/".join(parts)


def resolve_source(workspace_root: Any, relative: Any) -> Path | None:
    """工作区相对路径 → 真正要读的那个文件；不允许跑到根外（`None` = 不读）。

    判据与 `pet/assistant/prompt.py::read_workspace_instructions` 同一套：根先
    `resolve(strict=True)`，候选再 resolve 一次并必须在根内；符号链接/junction 解析后
    跑出根的一律不读。这里**不**要求文件存在——不存在是"缺失"这一种观察结论，由
    :func:`digest_of_file` 表达。
    """
    rel = relative_source_path(relative)
    if not rel:
        return None
    root_text = str(workspace_root or "").strip()
    if not root_text:
        return None
    try:
        root = Path(root_text).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    candidate = root.joinpath(*rel.split("/"))
    try:
        if candidate.is_symlink():
            return None
        real = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        # 不存在也算"没有可读的文件"：调用方据此发缺失哨兵，但这里拿不到真实路径。
        return None
    try:
        if not real.is_relative_to(root):
            return None
    except (OSError, ValueError):
        return None
    return real


def digest_of_file(path: Any) -> str:
    """整份文件 → `sha256:<hex>`；读不到 → :data:`MISSING_DIGEST`。

    流式算（分块），所以大文件不会整份进内存，也**不是**截断摘要：尾部变了摘要就变。
    """
    if path is None:
        return MISSING_DIGEST
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            while True:
                chunk = handle.read(CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except (OSError, ValueError):
        return MISSING_DIGEST
    return DIGEST_PREFIX + digest.hexdigest()


def source_digest(workspace_root: Any, relative: Any) -> str:
    """工作区相对路径 → 摘要（读不到/不合规都是 :data:`MISSING_DIGEST`）。

    写入侧与观察侧**共用这一个函数**：同一份字节只有一个摘要算法，因此"记录时"与
    "核对时"不可能因为两套实现而对不上。
    """
    return digest_of_file(resolve_source(workspace_root, relative))


@dataclass(frozen=True)
class ObserveReport:
    """一次 observe 的结果（页面/回合据此说人话，**不据此改写记忆正文**）。"""

    #: 真的发出去几条观察（0 = 一个字都没发）。
    sent: int = 0
    #: 服务端标记为"待复核"的条数（服务端说的，不是本地算的）。
    marked: int = 0
    #: 其中观察时文件已经读不到的条数（服务端不知道这件事，只有本层知道）。
    missing: int = 0
    #: 有路径但这一趟没有核的条数（不合规路径 / 别的工作区 / 缺工作区根）。
    skipped: int = 0
    #: 读失败或不合规那一段的人话（空 = 没有要说的）。
    note: str = ""
    #: 服务端回了但认不出的部分（保持原样，供排查）。
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def observed(self) -> bool:
        """这一趟真的核过文件（`False` = 一个字都没发，行为与接线前逐位相同）。"""
        return self.sent > 0

    def summary(self) -> str:
        """一条给用户看的短句（没有要说的就返回空串）。"""
        if self.note:
            return self.note
        if not self.sent:
            return ""
        if not self.marked:
            return f"核对来源文件：这一趟核了 {self.sent} 条，都与记录时一致。"
        text = (f"核对来源文件：这一趟核了 {self.sent} 条，其中 {self.marked} 条与记录时"
                "不一致，已标「待复核」（正文没有改）")
        if self.missing:
            text += (f"；其中 {self.missing} 条的文件现在读不到"
                     "（服务端只记了「来源变了」，分不清是改过还是不见了）")
        return text + "。"


def observations_of(
    rows: Iterable[Any],
    *,
    workspace_root: Any,
    workspace_id: Any = "",
    observed_at: str,
) -> tuple[list[dict[str, Any]], int, int]:
    """把一批已读到的行变成观察帧；返回 `(观察列表, 跳过条数, 缺失条数)`。

    只认**有真实文件路径的 workspace 行**：`scope` 不是 `workspace` 的行即使记了路径也
    不被服务端标记（WHERE 写死了），所以这里也不为它们发帧。`workspaceId` 用**行自己的**
    `scope_id`——不是全局 `describe.workspaceId`：换过工作区之后两者会不一致，用全局 id
    会把旧工作区的行永远核不到（或者更糟：拿新根去核旧路径，把对的记忆标错）。

    **没有工作区根就一条都不发**：读一个相对路径必须有根，没有根时"读到 MISSING"是
    "我没法读"，不是"文件没了"。把这两件事混起来就会把好端端的记忆标成待复核。
    """
    live_id = str(workspace_id or "").strip()
    candidates = [
        row for row in (rows or ())
        if str(getattr(row, "scope", "") or "") == OBSERVED_SCOPE
        and str(getattr(row, "source_path", "") or "").strip()
    ]
    if not str(workspace_root or "").strip():
        return [], len(candidates), 0
    observations: list[dict[str, Any]] = []
    skipped = 0
    missing = 0
    for row in candidates:
        recorded = str(getattr(row, "source_path", "") or "").strip()
        relative = relative_source_path(recorded)
        if not relative:
            # 记了路径但不是一个工作区相对路径（迁移导入的命名空间就是这一类）。
            skipped += 1
            continue
        if not str(getattr(row, "source_digest", "") or "").strip():
            skipped += 1
            continue
        row_scope = str(getattr(row, "scope_id", "") or "").strip()
        if live_id and row_scope != live_id:
            # 别的工作区：这一层没有那个工作区的根，用现在的根去核会核错。
            skipped += 1
            continue
        digest = source_digest(workspace_root, relative)
        if digest == MISSING_DIGEST:
            missing += 1
        observations.append({
            "workspaceId": row_scope,
            "path": relative,
            "digest": digest,
            "observedAt": observed_at,
        })
    return observations, skipped, missing


def observe_recorded_sources(
    service: Any,
    rows: Iterable[Any],
    *,
    workspace_root: Any,
    workspace_id: Any = "",
    now: Any = None,
) -> ObserveReport:
    """核一遍**已记录**的来源文件；最多发一次 `memory.observeFiles`。

    没有一条可核的行 ⇒ **零帧**（返回 `sent=0`），这是"不常驻监听"的结构性保证。
    写失败不是致命错误：记忆读侧照旧可用，这一句只说明"这一趟没核成"。
    """
    if service is None:
        return ObserveReport()
    root_text = str(workspace_root or "").strip()
    observations, skipped, missing = observations_of(
        rows,
        workspace_root=root_text,
        workspace_id=workspace_id,
        observed_at=utc_millis(now),
    )
    if not observations:
        note = ""
        if skipped and not root_text:
            note = (f"这一趟没有核对来源文件：{skipped} 条记了来源，"
                    "但拿不到工作区根，读不了它们（这不等于「文件没了」）。")
        elif skipped:
            note = (f"这一趟没有核对来源文件：{skipped} 条记了来源，但它们的路径要么不是"
                    "工作区相对路径（迁移导入的命名空间就是这样），要么属于别的工作区"
                    "（这一页的根对不上）。")
        return ObserveReport(skipped=skipped, note=note)
    try:
        reply = service.observe_files(observations)
    except Exception as error:  # noqa: BLE001 - 传输层怎么炸都要变成一句人话
        return ObserveReport(
            sent=len(observations),
            missing=missing,
            skipped=skipped,
            note=(f"来源文件这一趟没有核对成功：{type(error).__name__}: {error}。"
                  "记忆照旧按记录时的样子显示（没有一条被改动）。"),
        )
    payload: Mapping[str, Any] = reply if isinstance(reply, Mapping) else {}
    try:
        marked = int(payload.get("marked") or 0)
    except (TypeError, ValueError):
        marked = 0
    return ObserveReport(
        sent=len(observations),
        marked=marked,
        missing=missing,
        skipped=skipped,
        raw=payload,
    )
