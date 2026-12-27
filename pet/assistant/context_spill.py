# -*- coding: utf-8 -*-
"""9A2a：确定性 microcompact —— 超大工具结果溢出为**可回查记录**。

**要解决的问题**：一次 `fs_read`/`fs_grep`/`exec_shell` 就能返回两万字。老路径只有
"截断/整条省略"两种结果：前者丢掉中段，后者整条消失，模型既拿不到全貌，也没法回查
具体某一段——它只能重跑工具（再来一次同样的耗时与副作用）。

本模块给助手一条确定性的替代路径：超过 :data:`SPILL_THRESHOLD_CHARS` 的工具结果**在首次
进入 planner 之前**变成「有界预览 + 稳定 `result_id` + 回查方法 + 原始/保存/截断/清洗
事实」，原文（**清洗后**）按 `result_id` 落盘；模型需要精确内容时调用助手专属只读工具
:data:`LOOKUP_TOOL_NAME`（`context_lookup`）按 `offset/limit` 取回。

九条硬约束（全部有测试钉住）：

1. **单一助手缝**：核心 chat 不 import 助手。本模块只由 `turn.prepare_turn` 在
   "助手 + 工具开启"时装配；普通 AI / 角色扮演 / 工具关闭连目录都不会出现。
2. **只在大结果上动手**：严格大于阈值才溢出，小结果（含空结果）原文逐字节不变。
3. **不改执行计划**：溢出只替换**已进入 planner 历史的 tool 消息正文**；待执行调用的
   `arguments`、`tool_call_id`、调用顺序、结果 `ok/code`、失败事实一律不动。
4. **预览可证伪**：预览有界（含事实行与头尾片段）、保留头尾、写明省略量；planner 预算
   再压缩时只变短不变长，`result_id` 必须留下。回查工具**自己**的输出永不二次溢出
   （按工具名豁免、与长度无关）：否则模型照抄预览里给出的命令，拿回来的永远是预览。
5. **回查不是任意文件读取**：只认本会话已发放的 opaque id + `offset/limit`；不接受路径、
   `..`、分隔符、大小写变体。跨会话/跨实例/不存在一律失败，且**文案完全同形**
   （不泄露"存在但无权"）；跨工作区给独立原因码（记录的权限语义变了，见
   `K9A2-DS-REPORT.md` 里那条对合同的显式偏离与理由）。
6. **存储隔离与有界**：`sessions[-<inst>]/assistant/context/<session>/<turn>/<id>.json`，
   原子替换；每结果/每回合/每会话都有硬上限，上限一律按**最终序列化字节**判（控制字符在
   JSON 里转义成 `\\uXXXX`，按 UTF-8 长度量会写出读不回来的文件），达到就**拒绝新溢出**
   （退回既有有界截断），不做无界的"最近 N 条"滚动删除。
7. **清洗闸**：复用 `work_record` 的绝对路径与高置信凭据清洗（不复制弱正则）。落盘的是
   **清洗后的内容**，预览/回查同源，文案因此说"保存内容"而不是"完整原文"。
8. **fail-soft**：写盘失败/超限只让这一次退回旧路径，绝不阻断工具回合；回查失败给稳定
   原因码，绝不返回空正文冒充成功。
9. **零新增依赖**：没有线程、网络、模型调用、设置项；只有进程内一把 IO 锁与一次小文件写。

为什么不是"把全文塞进 journal/会话"：会话是正文真源、journal 是事实真源（K6B1 明确
只记 id/状态/计数），把两万字的工具正文塞进去会让它们既慢又难裁剪。这里是一个**按需
可读**的旁路存储，读侧只按 id 取一段。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from . import work_record
from .namespace import ASSISTANT_NAMESPACE

if TYPE_CHECKING:  # 仅为注解：运行期不 import（工具面在打开助手的同步路径之外）
    from ..chat.agent_tools import ToolSpec

log = logging.getLogger(__name__)

#: 记录格式版本。未知版本按"读不懂"处理（明确失败，不猜字段）。
VERSION = 1

#: 溢出阈值（字符）：**严格大于**它才溢出。4000 字 ≈ 一屏正文，足够让模型判断要不要细读。
SPILL_THRESHOLD_CHARS = 4000
#: 预览正文（信封内）的硬上限（字符），含事实行、回查说明与头尾片段。
PREVIEW_MAX_CHARS = 1200
#: 单条结果**保存**的字符上限（超出即"已截断"，文案必须这么说）。
MAX_SAVED_CHARS = 120000
#: 单个记录文件字节上限（**落盘字节**：序列化后的文件大小；读侧超限直接判 oversize）。
MAX_FILE_BYTES = 512 * 1024
#: 每回合最多保存多少条记录（到顶就拒绝新溢出，不退化成滚动删除）。
MAX_RECORDS_PER_TURN = 12
#: 每回合目录的总字节上限（与 `MAX_FILE_BYTES` **同口径**：落盘字节）。
MAX_TURN_BYTES = 2 * 1024 * 1024
#: 每会话保留多少个回合计录目录（写新回合时按 mtime 清最旧的，当前回合永不删）。
MAX_SESSION_TURNS = 24

#: 回查工具（助手专属只读工具）。
LOOKUP_TOOL_NAME = "context_lookup"
#: 回查默认 / 最大返回字符数（上限是硬门，防止一次回查把 planner 撑爆）。
#: 三个数必须自洽：预览文案里给出的就是 :data:`DEFAULT_LOOKUP_CHARS`（模型会**逐字照抄**），
#: 它 ≤ :data:`MAX_LOOKUP_CHARS`，而回查输出（头部 + 标记 + 正文，比默认值多几十字）
#: 之所以还能整段进 planner，靠的是"回查工具自己的输出永不二次溢出"——**不是**把默认值
#: 压到阈值以下（那样上限 12000 依然会越界，机制又会自我失效）。
DEFAULT_LOOKUP_CHARS = 4000
MAX_LOOKUP_CHARS = 12000
#: offset 的硬上限（再大就不是回查，是滥用）。
MAX_LOOKUP_OFFSET = 10 ** 9

#: 预览头（纯文本标记，供模型与守卫识别"这是一条溢出记录"）。
SPILL_HEAD = "【工具结果过大，已存为可回查记录】"
#: 再压缩后的单行标记（仍带 `result_id`，否则回查就断了）。
SPILL_COMPACT_HEAD = "【工具结果已省略（可回查）】"
#: 落盘/回查的状态标记。
LOOKUP_BODY_START = "--- 内容开始 ---"
LOOKUP_BODY_END = "--- 内容结束 ---"

#: 原因码（稳定字符串：界面、测试、报告都按它检索）。
CODE_BAD_ID = "context_bad_result_id"
CODE_BAD_RANGE = "context_bad_range"
CODE_NOT_FOUND = "context_not_found"
CODE_CORRUPT = "context_corrupt"
CODE_UNSUPPORTED = "context_unsupported"
CODE_OVERSIZE = "context_oversize"
CODE_WORKSPACE_CHANGED = "context_workspace_changed"
CODE_READ_FAILED = "context_read_failed"
CODE_WRITE_FAILED = "context_write_failed"

#: 严格整串匹配用 `\Z`：Python 的 `$` 允许结尾多一个换行，那样带换行的 id 会被当成
#: 合法（并进一步拼进文件名）。会话/回合 id 同理。
_RESULT_ID_RE = re.compile(r"^ctx-[0-9a-f]{12}\Z")
_RESULT_ID_SEARCH = re.compile(r"ctx-[0-9a-f]{12}")
#: 会话/回合 id 是路径组件：只允许安全字符集（与 journal/work_record 同一条口径）。
_PART_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
#: 预览里"原文多少字"的事实行（再压缩时要把它原样带过去）。
_ORIGINAL_CHARS_RE = re.compile(r"原始\s*(\d+)\s*字")

#: 进程内 IO 锁：同一进程里两个工具结果同时溢出时，"查上限 → 写 → 清旧回合"必须串行。
_IO_LOCK = threading.Lock()


class SpillError(RuntimeError):
    """回查失败：带稳定原因码，文案里**不含**任何路径/内容/别的记录是否存在。"""

    def __init__(self, message, code=CODE_READ_FAILED):
        self.code = str(code or CODE_READ_FAILED)
        super().__init__(str(message or ""))


# ---------------------------------------------------------------- 路径
def _sessions_root(config) -> Path:
    identity = str(getattr(config, "instance_id", "") or "").strip()
    suffix = f"-{identity}" if identity and identity != "slot-0" else ""
    return Path(str(getattr(config, "dir", ""))) / f"sessions{suffix}"


def context_root(config, session_id=None, *, character_id=ASSISTANT_NAMESPACE) -> Path | None:
    """→ ``<sessions>/assistant/context[/<session_id>]``；不适用时 ``None``。

    身份判据只有一条：**助手命名空间** + 合法 session id + 有配置目录。非助手会话
    （普通 AI / 角色扮演）连目录都不存在，因此"没有新工具、没有新目录"是结构上的事实。
    """
    if str(character_id or "") != ASSISTANT_NAMESPACE:
        return None
    if not str(getattr(config, "dir", "") or "").strip():
        return None
    root = _sessions_root(config) / ASSISTANT_NAMESPACE / "context"
    if session_id is None:
        return root
    text = str(session_id or "")
    if not _PART_RE.match(text):
        return None
    return root / text


def _turn_dir(config, session_id: str, turn_id: str, *,
              character_id: str = ASSISTANT_NAMESPACE) -> Path | None:
    root = context_root(config, session_id, character_id=character_id)
    if root is None or not _PART_RE.match(str(turn_id or "")):
        return None
    return root / str(turn_id)


def _record_id(session_id: str, turn_id: str, saved_text: str) -> str:
    """稳定 `result_id`：同一 (会话, 回合, **清洗后内容**) → 同一个 id。

    用内容做种子（而不是调用 id）是为了让"同一结果重复预览"天然幂等：两次拿到同一份
    正文时只会有一条记录、一个 id，模型也不会因为换了个调用序号就失去回查入口。
    """
    digest = hashlib.sha256(
        b"spill\0"
        + str(session_id).encode("utf-8", "surrogatepass")
        + b"\0"
        + str(turn_id).encode("utf-8", "surrogatepass")
        + b"\0"
        + str(saved_text).encode("utf-8", "surrogatepass")
    ).hexdigest()
    return f"ctx-{digest[:12]}"


def result_id_of(text) -> str:
    """从一段文本里取第一个 `result_id`（没有就是空串）。"""
    match = _RESULT_ID_SEARCH.search(str(text or ""))
    return match.group(0) if match else ""


def result_ids_in(text) -> tuple:
    """一段文本里出现的全部 `result_id`（去重、保持顺序）。"""
    seen: dict = {}
    for match in _RESULT_ID_SEARCH.finditer(str(text or "")):
        seen.setdefault(match.group(0), None)
    return tuple(seen)


def is_result_id(value) -> bool:
    """这个值是不是本模块发放的 id 形态（**只判形态，不判存在**）。"""
    return isinstance(value, str) and bool(_RESULT_ID_RE.match(value))


# ---------------------------------------------------------------- 内容闸
def _inner_body(content) -> str:
    """取出信封**里面**的真实结果（没有信封就是原文，去首尾空白）。"""
    return work_record._strip_untrusted(content)


def _compose(original, preview_inner: str) -> str:
    """把预览放回**同一条不可信信封**里（信封外的红线约束块原样保留）。"""
    # 启动第二刀：工具面（`pet.chat.agent_tools`，连带 docx / exec / urllib）不在
    # 打开助手的同步路径上——信封常量与包装函数都是极小的一次属性查找。
    from ..chat.agent_tools import UNTRUSTED_HEAD, wrap_untrusted

    text = str(original or "")
    index = text.find(UNTRUSTED_HEAD)
    prefix = text[:index] if index >= 0 else ""
    return f"{prefix}{wrap_untrusted(preview_inner)}"


def _serialize(payload: dict) -> tuple:
    """→ ``(落盘文本, 落盘字节数)``；编不出来（孤立代理等）返回 ``(None, 0)``。

    上限判据必须是**这一份字节**：`json.dumps` 会把控制字符转义成 ``\\uXXXX``（6 字节/字），
    按 ``len(text.encode())`` 量"原文"会让写成功的文件超过读侧上限，永远读不回来。
    """
    try:
        text = json.dumps(payload, ensure_ascii=False)
        return text, len(text.encode("utf-8"))
    except (TypeError, ValueError):
        # ValueError 覆盖"正文里有孤立代理字符，utf-8 编不出来"：落盘一定失败，如实判。
        return None, 0


def _build_payload(*, session_id, turn_id, tool, workspace, original_chars,
                   saved, truncated, redacted) -> dict:
    return {
        "version": VERSION,
        "result_id": _record_id(session_id, turn_id, saved),
        "session": session_id,
        "turn": turn_id,
        "tool": str(tool or ""),
        "workspace": workspace,
        "original_chars": int(original_chars),
        "saved_chars": len(saved),
        "truncated": bool(truncated),
        "redacted": bool(redacted),
        "text": saved,
    }


def _fit_record(*, session_id, turn_id, tool, workspace, original_chars,
                body, redacted) -> tuple:
    """→ ``(payload, 落盘文本, 落盘字节数)``；放不下/编不出来 → ``(None, None, 0)``。

    先按**字符**上限裁，再**序列化后量字节**：超了就二分缩正文（保留前缀），直到真的放得下。
    缩不下来就让调用方 fail-soft 退回旧路径——**绝不写出读不回来的文件**。
    """
    full = str(body or "")
    saved = full[:MAX_SAVED_CHARS]

    def build(chunk):
        payload = _build_payload(
            session_id=session_id, turn_id=turn_id, tool=tool, workspace=workspace,
            original_chars=original_chars, saved=chunk,
            truncated=len(chunk) < len(full), redacted=redacted)
        return (payload, *_serialize(payload))

    payload, text, size = build(saved)
    if text is None:
        return None, None, 0
    if size <= MAX_FILE_BYTES:
        return payload, text, size

    # 落盘字节随正文前缀单调不减（每个字符转义后的字节数各自相加），可以二分。
    low, high = 0, len(saved) - 1
    best = (None, None, 0)
    while low <= high:
        mid = (low + high) // 2
        probe, probe_text, probe_size = build(saved[:mid])
        if probe_text is None or probe_size > MAX_FILE_BYTES:
            high = mid - 1
            continue
        best = (probe, probe_text, probe_size)
        low = mid + 1
    return best


def _sanitize(text: str, roots) -> tuple:
    """绝对路径 + 高置信凭据过闸（复用 work_record 的同一条实现）。"""
    return work_record._sanitize(str(text or ""), roots)


# ---------------------------------------------------------------- 记录读写
def _read_payload(path: Path) -> tuple:
    """读一条记录：``(payload, 原因码)``；原因是 ``""`` / 稳定 code。"""
    try:
        size = path.stat().st_size
    except OSError:
        return None, CODE_NOT_FOUND
    if size > MAX_FILE_BYTES:
        return None, CODE_OVERSIZE
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None, CODE_READ_FAILED
    except UnicodeDecodeError:
        # 文件被手改/截断成非 UTF-8：按"损坏"如实报，不让解码异常穿透到界面
        return None, CODE_CORRUPT
    try:
        data = json.loads(raw)
    except ValueError:
        return None, CODE_CORRUPT
    if not isinstance(data, dict):
        return None, CODE_CORRUPT
    if data.get("version") != VERSION:
        return None, CODE_UNSUPPORTED
    if not isinstance(data.get("text"), str):
        return None, CODE_CORRUPT
    return data, ""


def _write_record(path: Path, text: str) -> bool:
    """原子写一条**已序列化**的记录；失败 **不抛**，返回 False。

    临时文件在 ``finally`` 里删干净：写失败/替换失败留下的半截 ``.tmp`` 既不计容量，
    又会让 ``rmdir`` 失败（删会话删不掉），所以它必须由写出方自己收拾。删不掉也不能抛。
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return True
    except (OSError, ValueError) as exc:
        # ValueError 覆盖"正文里有孤立代理字符 → utf-8 编不出来"这类情况。
        log.warning("工具结果溢出写入失败（%s）：%s", type(exc).__name__, path.name)
        return False
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _turn_records(folder: Path) -> list:
    """回合目录里的记录文件（``<id>.json``）。"""
    try:
        return [item for item in folder.iterdir()
                if item.is_file() and item.suffix == ".json"
                and not item.name.startswith(".")]
    except OSError:
        return []


def _turn_leftovers(folder: Path) -> list:
    """点开头的临时文件（写失败、进程被杀留下的）。

    它们不会被读侧认成记录，但**照样占磁盘、照样挡住 `rmdir`**：容量统计与清理都要
    覆盖，否则"删会话返回 False、文件全留着"。
    """
    try:
        return [item for item in folder.iterdir()
                if item.is_file() and item.name.startswith(".")]
    except OSError:
        return []


def _turn_entries(folder: Path) -> list:
    """回合目录里**所有**由本模块写过的文件（记录 + 临时残留）。"""
    return [*_turn_records(folder), *_turn_leftovers(folder)]


def _turn_bytes(folder: Path) -> int:
    total = 0
    for item in _turn_entries(folder):
        try:
            total += item.stat().st_size
        except OSError:
            continue
    return total


def _prune_session(folder: Path, current_turn: Path) -> None:
    """会话级上界：只保留最新 ``MAX_SESSION_TURNS`` 个回合目录（当前回合永不删）。"""
    try:
        turns = [item for item in folder.iterdir() if item.is_dir()]
    except OSError:
        return
    if len(turns) <= MAX_SESSION_TURNS:
        return

    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    for path in sorted(turns, key=_mtime)[: max(0, len(turns) - MAX_SESSION_TURNS)]:
        if path == current_turn:
            continue
        for item in _turn_entries(path):
            try:
                item.unlink()
            except OSError:
                continue
        try:
            path.rmdir()
        except OSError:
            continue


def delete_session_context(config, session_id, *,
                          character_id: str = ASSISTANT_NAMESPACE) -> bool:
    """删除**本会话本实例**的溢出目录；其他会话/实例一个字节都不动。

    非法 session id（``..``/分隔符/盘符）直接 ``False``：那是调用错误，不是"换个位置删"。
    """
    folder = context_root(config, session_id, character_id=character_id)
    if folder is None:
        return False
    root = context_root(config, character_id=character_id)
    try:
        if root is None or os.path.commonpath(
                [str(folder.resolve()), str(root.resolve())]) != str(root.resolve()):
            return False
    except (OSError, ValueError):
        return False
    removed = True
    with _IO_LOCK:
        try:
            turns = [item for item in folder.iterdir() if item.is_dir()]
        except FileNotFoundError:
            return True
        except OSError:
            return False
        for path in turns:
            # 记录与临时残留一起删：残留挡住的 `rmdir` 会让"删会话"半途而废。
            for item in _turn_entries(path):
                try:
                    item.unlink()
                except OSError:
                    removed = False
            try:
                path.rmdir()
            except OSError:
                removed = False
        try:
            folder.rmdir()
        except OSError:
            removed = False
    return removed


# ---------------------------------------------------------------- 溢出器
class Spiller:
    """一个助手回合的溢出器（`provider_config.spill` 与 `context_lookup` 共用同一实例）。

    ``provider_config`` 上的钩子只被 `providers._tool_rounds` 读两处：
    ``spill_for_planner``（工具结果进 planner 之前）与 ``compact_marker``（预算再压缩时），
    两者都必须 fail-soft（任何异常都退化成旧行为）。
    """

    def __init__(self, config, *, session_id, turn_id,
                 character_id=ASSISTANT_NAMESPACE):
        self.config = config
        self.session_id = str(session_id or "")
        self.turn_id = str(turn_id or "")
        self.character_id = str(character_id or "")
        self.workspace_id = ""
        self._write_root = None
        self._fs_roots: tuple = ()
        self._roots: list = []
        self._lock = threading.Lock()
        self._stats = {
            "previews": 0, "written": 0, "reused": 0,
            "failed": 0, "dropped": 0, "lookups": 0,
        }

    # ---- 装配
    def bind_workspace(self, workspace_id, *, write_root=None, fs_roots=()) -> None:
        """绑定工作区身份（决定"还能不能按旧权限解释这条记录"）与清洗用的根。"""
        self.workspace_id = str(workspace_id or "")
        self._write_root = write_root
        self._fs_roots = tuple(fs_roots or ())
        self._roots = work_record._roots(write_root, self._fs_roots)

    @property
    def enabled(self) -> bool:
        return bool(self.session_id and self.turn_id
                    and context_root(self.config, self.session_id,
                                     character_id=self.character_id) is not None)

    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    # ---- 结果进 planner 之前：溢出成预览
    def spill_for_planner(self, tool_name, call_id, content, *, roots=None):
        """大结果 → 预览正文（含信封与 constraint 前缀）；不溢出返回 ``None``。

        返回 ``None`` 的几种情况都必须让调用方**原样**沿用旧路径：小结果、回查工具自己的
        输出、写盘失败、本回合记录已到上限。

        **回查工具按工具名豁免**（与长度无关）：`context_lookup` 的输出天生比阈值长
        （头部 + 标记 + 正文），把它再换成预览就等于让机制自我失效——模型照抄预览里给
        的命令，永远拿不到精确内容，还每回多写一条记录。空名/未知工具照旧受阈值约束。
        """
        if not self.enabled:
            return None
        if str(tool_name or "").strip().casefold() == LOOKUP_TOOL_NAME:
            return None
        body = _inner_body(content)
        if len(body) <= SPILL_THRESHOLD_CHARS:
            return None
        return self._spill(tool_name, body, content, roots=roots)

    def _spill(self, tool_name, body, content, *, roots=None):
        gate_roots = self._roots if roots is None else roots
        saved_full, redacted = _sanitize(body, gate_roots)
        payload, text, size = _fit_record(
            session_id=self.session_id, turn_id=self.turn_id, tool=tool_name,
            workspace=self.workspace_id, original_chars=len(body),
            body=saved_full, redacted=redacted)
        folder = _turn_dir(self.config, self.session_id, self.turn_id,
                           character_id=self.character_id)
        if folder is None or payload is None:
            # 放不下/编不出来（孤立代理等）：如实记一笔失败，让调用方退回旧路径。
            with self._lock:
                self._stats["failed"] += 1
            return None
        result_id = str(payload["result_id"])
        saved = str(payload["text"])
        truncated = bool(payload["truncated"])
        path = folder / f"{result_id}.json"
        with _IO_LOCK:
            existing, _code = _read_payload(path)
            if isinstance(existing, dict) and existing.get("result_id") == result_id \
                    and existing.get("saved_chars") == len(saved):
                reused = True
            else:
                if len(_turn_records(folder)) >= MAX_RECORDS_PER_TURN:
                    with self._lock:
                        self._stats["dropped"] += 1
                    return None
                # 与 `_turn_bytes` **同口径**：这里加的是这份记录真实占用的落盘字节
                # （旧实现加 `len(saved)` 字符数，回合会写到名义上限之外）。
                if _turn_bytes(folder) + size > MAX_TURN_BYTES:
                    with self._lock:
                        self._stats["dropped"] += 1
                    return None
                if not _write_record(path, text):
                    with self._lock:
                        self._stats["failed"] += 1
                    return None
                reused = False
            try:
                _prune_session(folder.parent, folder)
            except OSError:  # noqa: BLE001 - 清理是旁路，绝不阻断本次溢出
                log.warning("溢出目录清理失败（已跳过）")
        with self._lock:
            self._stats["reused" if reused else "written"] += 1
            self._stats["previews"] += 1
        preview_inner = _preview_text(
            result_id=result_id,
            tool=str(tool_name or ""),
            original_chars=len(body),
            saved_chars=len(saved),
            truncated=bool(truncated),
            redacted=bool(redacted),
            saved=saved,
        )
        return _compose(content, preview_inner)

    def compact_marker(self, content):
        """planner 预算再压缩时用的**单行**标记（保留 `result_id`）；不是预览返回 ``None``。

        幂等：对已经是单行标记的正文返回同一份内容（再压一次不会变长）。
        """
        inner = _inner_body(content)
        result_id = result_id_of(inner)
        if not result_id:
            return None
        if inner.startswith(SPILL_COMPACT_HEAD):
            return content
        match = _ORIGINAL_CHARS_RE.search(inner)
        original = match.group(1) if match else "?"
        compact = (
            f"{SPILL_COMPACT_HEAD}\n"
            f"result_id={result_id}｜原始 {original} 字｜需要精确内容时用 "
            f"{LOOKUP_TOOL_NAME}(result_id=\"{result_id}\", offset=0, limit={DEFAULT_LOOKUP_CHARS})"
        )
        return _compose(content, compact)

    # ---- 回查
    def lookup(self, result_id, offset=0, limit=DEFAULT_LOOKUP_CHARS):
        """按 id + ``offset/limit`` 取一段；返回 ``(正文, "")``，失败抛 :class:`SpillError`。"""
        if not is_result_id(result_id):
            raise SpillError("result_id 形态不合法（只接受预览里给出的一串 id）", CODE_BAD_ID)
        start = _bounded_int(offset, minimum=0, maximum=MAX_LOOKUP_OFFSET)
        if start is None:
            raise SpillError("offset 必须是 0 或正整数（不超过上限）", CODE_BAD_RANGE)
        count = _bounded_int(limit, minimum=1, maximum=MAX_LOOKUP_CHARS)
        if count is None:
            raise SpillError(
                f"limit 必须是 1..{MAX_LOOKUP_CHARS} 的整数", CODE_BAD_RANGE)
        payload = self._find_record(result_id)
        with self._lock:
            self._stats["lookups"] += 1
        text = str(payload.get("text") or "")
        total = len(text)
        piece = text[start:start + count]
        if start >= total:
            header = (f"【结果回查】result_id={result_id}｜offset={start} 超过内容长度 "
                      f"{total} 字｜已到末尾")
            return f"{header}\n{LOOKUP_BODY_START}\n{LOOKUP_BODY_END}", ""
        remaining = max(0, total - (start + len(piece)))
        state = "已到末尾" if remaining == 0 else f"还有 {remaining} 字未读"
        header = (f"【结果回查】result_id={result_id}｜offset={start}｜返回 {len(piece)} 字"
                  f"（{start}..{start + len(piece)} / 共 {total} 字）｜{state}")
        hint = ""
        if remaining:
            hint = f"\n…（继续读用 offset={start + len(piece)}）"
        return f"{header}\n{LOOKUP_BODY_START}\n{piece}\n{LOOKUP_BODY_END}{hint}", ""

    def _find_record(self, result_id: str) -> dict:
        root = context_root(self.config, self.session_id, character_id=self.character_id)
        if root is None:
            raise SpillError("本回合没有可回查的记录", CODE_NOT_FOUND)
        try:
            turns = [item for item in root.iterdir() if item.is_dir()]
        except OSError:
            raise SpillError("本回合没有可回查的记录", CODE_NOT_FOUND) from None
        # 只在本会话目录里找：跨会话/跨实例的 id 在这里必然找不到，文案与"不存在"同形。
        for folder in sorted(turns, key=lambda path: path.name, reverse=True):
            path = folder / f"{result_id}.json"
            if not path.is_file():
                continue
            payload, code = _read_payload(path)
            if payload is None:
                raise SpillError(_code_message(code), code)
            if str(payload.get("result_id") or "") != result_id:
                raise SpillError("记录与 id 不一致（内容已被改动）", CODE_CORRUPT)
            if str(payload.get("session") or "") != self.session_id:
                raise SpillError("记录与 id 不一致（内容已被改动）", CODE_CORRUPT)
            stored_workspace = str(payload.get("workspace") or "")
            if stored_workspace != self.workspace_id:
                raise SpillError(
                    "工作区/权限已变化，这条记录不能按当前身份重新解释", CODE_WORKSPACE_CHANGED)
            return payload
        raise SpillError("没有这条记录（id 不属于本会话）", CODE_NOT_FOUND)


def _code_message(code: str) -> str:
    return {
        CODE_OVERSIZE: "记录超过单文件上限，已拒绝读取",
        CODE_UNSUPPORTED: "记录的格式版本不认识（可能来自更新/更旧的版本）",
        CODE_CORRUPT: "记录内容损坏（不是合法记录）",
        CODE_READ_FAILED: "记录读取失败",
    }.get(str(code or ""), "记录不可用")


def _bounded_int(value, *, minimum: int, maximum: int):
    """严格整数（bool/浮点/字符串/NaN/Infinity 一律 ``None``）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < minimum or value > maximum:
        return None
    return int(value)


def _preview_text(*, result_id, tool, original_chars, saved_chars, truncated,
                  redacted, saved) -> str:
    """预览正文（信封内）：事实行 + 回查说明 + 头尾片段，总长 ≤ ``PREVIEW_MAX_CHARS``。"""
    facts = "\n".join((
        SPILL_HEAD,
        f"result_id={result_id}",
        f"工具：{work_label(tool)}（{tool or '未知工具'}）",
        f"原始 {int(original_chars)} 字｜保存 {int(saved_chars)} 字"
        f"（{'已截断' if truncated else '未截断'}）"
        f"｜{'已清洗（凭据/绝对路径按占位符替换）' if redacted else '已清洗（绝对路径按占位符替换）'}",
        f"回查：{LOOKUP_TOOL_NAME}(result_id=\"{result_id}\", offset=0, "
        f"limit={DEFAULT_LOOKUP_CHARS}) 可按需读取精确内容；本预览只是头尾。",
        # R6：只承诺"可回查"而不说保留上限，模型会当成永久有效；这句是有界保留的事实。
        f"记录只保留本会话最近 {MAX_SESSION_TURNS} 个回合，更早的 result_id 会失效。",
    ))
    reserved = len(facts) + len("\n\n--- 预览 ---\n") + len("\n") + 32
    budget = max(160, PREVIEW_MAX_CHARS - reserved)
    body = str(saved or "")
    if len(body) <= budget:
        excerpt = body
        omitted = 0
    else:
        excerpt = work_record._head_tail(body, budget)
        omitted = max(0, len(body) - len(excerpt) + len(work_record._EXCERPT_TRUNCATION))
    tail = ""
    if omitted:
        tail = f"\n\n（预览省略 {int(omitted)} 字：用 offset 分段回查可读全）"
    text = f"{facts}\n\n--- 预览 ---\n{excerpt}{tail}"
    if len(text) > PREVIEW_MAX_CHARS:
        text = text[:PREVIEW_MAX_CHARS]
    return text


#: 工具名 → 人话（只用于预览里的一句说明；未知工具原样显示）。
_TOOL_LABELS = {
    "fs_read": "读文件",
    "fs_read_many": "批量读文件",
    "fs_grep": "检索内容",
    "fs_find": "查找文件",
    "fs_list": "列目录",
    "fs_document": "读文档",
    "exec_shell": "执行命令",
    "web_fetch": "读网页",
    "web_search": "联网搜索",
    "screen_ocr": "识别屏幕",
}


def work_label(tool) -> str:
    key = str(tool or "")
    return _TOOL_LABELS.get(key, key or "工具")


# ---------------------------------------------------------------- 回查工具
_DESCRIPTION = (
    "按 result_id 读取一段**早前被截断展示**的工具结果正文。只有在工具结果预览里看到"
    "result_id（形如 ctx-xxxxxxxxxxxx）时才用它；offset 是从 0 开始的字符位置，limit 是"
    "本次最多取多少字。不要把文件路径当 result_id：它不是文件读取工具。"
)


def _parameters() -> dict:
    return {
        "type": "object",
        "properties": {
            "result_id": {
                "type": "string",
                "description": "预览里给出的 result_id（例如 ctx-0123456789ab）",
            },
            "offset": {
                "type": "integer",
                "description": f"从第几个字符开始（0 起，默认 0，最大 {MAX_LOOKUP_OFFSET}）",
            },
            "limit": {
                "type": "integer",
                "description": f"本次最多返回多少字（默认 {DEFAULT_LOOKUP_CHARS}，"
                               f"最大 {MAX_LOOKUP_CHARS}）",
            },
        },
        "required": ["result_id"],
    }


def _make_lookup_tool(spiller: Spiller) -> "ToolSpec":
    # 启动第二刀：只在**装配回合**（`prepare_turn`）才会走到这里，函数级 import。
    from ..chat.agent_tools import ToolOutcome, ToolSpec

    def handler(args: dict) -> ToolOutcome:
        payload = args if isinstance(args, dict) else {}
        offset = payload.get("offset", 0)
        limit = payload.get("limit", DEFAULT_LOOKUP_CHARS)
        try:
            text, _code = spiller.lookup(payload.get("result_id"), offset, limit)
        except SpillError as exc:
            return ToolOutcome(str(exc), False, code=exc.code)
        except Exception as exc:  # noqa: BLE001 - 回查边界：任何异常都不许炸对话
            log.warning("结果回查异常：%s", type(exc).__name__)
            return ToolOutcome(
                f"回查失败（{type(exc).__name__}）", False, code=CODE_READ_FAILED)
        return ToolOutcome(text, True, code="", detail=f"回查 {len(text)} 字")

    return ToolSpec(
        name=LOOKUP_TOOL_NAME,
        description=_DESCRIPTION,
        parameters=_parameters(),
        handler=handler,
        timeout_s=10.0,
        idempotent=True,
        # 只读回查；**刻意没有 result_budget**：limit 参数本身就是它的上限
        # （`MAX_LOOKUP_CHARS`），再套一层预算只会把回查到的正文裁掉。
        read_only=True, concurrent_safe=True,
    )


def lookup_tools(spiller) -> tuple:
    """→ 回查工具元组；spiller 不可用（非助手/无路径）时 ``()``。"""
    if spiller is None or not getattr(spiller, "enabled", False):
        return ()
    return (_make_lookup_tool(spiller),)


def make_spiller(config, *, session_id, turn_id,
                 character_id=ASSISTANT_NAMESPACE):
    """→ 本回合的 :class:`Spiller`；非助手命名空间/非法 id/无配置目录 → ``None``。"""
    if not str(character_id or "") or str(character_id) != ASSISTANT_NAMESPACE:
        return None
    if context_root(config, session_id, character_id=character_id) is None:
        return None
    if not _PART_RE.match(str(turn_id or "")):
        return None
    return Spiller(config, session_id=session_id, turn_id=turn_id,
                   character_id=character_id)


__all__ = [
    "CODE_BAD_ID",
    "CODE_BAD_RANGE",
    "CODE_CORRUPT",
    "CODE_NOT_FOUND",
    "CODE_OVERSIZE",
    "CODE_READ_FAILED",
    "CODE_UNSUPPORTED",
    "CODE_WORKSPACE_CHANGED",
    "CODE_WRITE_FAILED",
    "DEFAULT_LOOKUP_CHARS",
    "LOOKUP_TOOL_NAME",
    "MAX_FILE_BYTES",
    "MAX_LOOKUP_CHARS",
    "MAX_RECORDS_PER_TURN",
    "MAX_SAVED_CHARS",
    "MAX_SESSION_TURNS",
    "PREVIEW_MAX_CHARS",
    "SPILL_COMPACT_HEAD",
    "SPILL_HEAD",
    "SPILL_THRESHOLD_CHARS",
    "SpillError",
    "Spiller",
    "context_root",
    "delete_session_context",
    "is_result_id",
    "lookup_tools",
    "make_spiller",
    "result_id_of",
    "result_ids_in",
    "work_label",
]
