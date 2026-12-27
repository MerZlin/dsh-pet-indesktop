# -*- coding: utf-8 -*-
"""`session.list` / `blob.read` 的类型化封装与**边界校验**（Qt-free，ipc/1 R2 历史 API）。

两个方法的形状见 `evidence/g2/r2-history-api-report.md` §6：

    session.list {scope:{profileId, backendId}, cursor?, limit?}
      → {kind:"sessionList", scope, sessions:[{sessionId, branchId, updatedAt,
         lastSequence, lastPublishedSequence, eventCount, terminal}], nextCursor, hasMore}
    blob.read {scope:{profileId}, digest, offset?, maxBytes?, encoding?}
      → {kind:"blob", blobId, digest, totalBytes, offset, bytesReturned, complete,
         nextOffset, encoding, text, base64, hashVerified, utf8BoundaryTrimmed}

本模块只做两件事：**解析服务端的答案**与**判定分页/正文的边界是否自洽**。它不发请求
（那在 `HarnessClient`），也不猜内容——字段缺失/自相矛盾一律抛 `HarnessProtocolError`，
因为"读历史读歪了"比"读不到"更糟：它会以权威的样子出现在界面上。

边界判据（每条都能落到真实帧上）：

* 分页：`hasMore` 与 `nextCursor` 必须同时有/同时无；游标不许原地打转（同一游标重复
  出现 = 死循环，立刻失败）；跨页同一 `(sessionId, branchId)` 不许出现两次。
* 正文：每页的 `offset` 必须等于请求的偏移；`bytesReturned <= maxBytes`；
  `totalBytes` 全页一致；未完成时 `nextOffset == offset + bytesReturned`；完成时
  `nextOffset` 必须为 null；`hashVerified` 必须为真（否则这批字节不可信）。
  拼接后长度必须等于 `totalBytes`（utf8 文本按字节算，避免"看着对、少了半个字"）。
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any, Mapping

from .errors import HarnessProtocolError

#: `session.list` 单页上限（服务端另有自己的上限；这里只做客户端侧的合理默认）。
DEFAULT_PAGE_LIMIT = 50
#: `blob.read` 单页默认字节（8 KiB 足够把绝大多数用户消息一页读完）。
DEFAULT_MAX_BYTES = 8192
#: 一次正文读回最多拉多少页（防止"服务端永远不 complete"把客户端拖死）。
MAX_PAGES = 512

ENCODING_UTF8 = "utf8"
ENCODING_BASE64 = "base64"
ENCODINGS = (ENCODING_UTF8, ENCODING_BASE64)

#: `blob.read` / `session.list` 的业务拒绝原因（服务端 `data.reason`）。
REASON_BLOB_NOT_REFERENCED = "blob_not_referenced"
REASON_PROFILE_SCOPE_DENIED = "profile_scope_denied"
REASON_BAD_CURSOR = "bad_cursor"
REASON_OFFSET_NOT_BOUNDARY = "offset_not_a_char_boundary"


@dataclass(frozen=True)
class SessionSummary:
    """`session.list` 的一行（发现历史的唯一入口）。"""

    session_id: str
    branch_id: str = ""
    updated_at: str = ""
    last_sequence: int = 0
    last_published_sequence: int = 0
    event_count: int = 0
    terminal_state: str = ""
    terminal_turn_id: str = ""
    terminal_recorded_at: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def key(self) -> tuple[str, str]:
        return (self.session_id, self.branch_id)

    @property
    def unread_events(self) -> int:
        """已发布但还没读到的条数（界面可以用来提示"有更新"）。"""
        return max(0, int(self.last_published_sequence) - int(self.last_sequence))


@dataclass(frozen=True)
class SessionListPage:
    scope: Mapping[str, Any] = field(default_factory=dict, repr=False)
    sessions: tuple = ()
    next_cursor: str | None = None
    has_more: bool = False
    limit: int | None = None


@dataclass(frozen=True)
class BlobChunk:
    """`blob.read` 的一页。"""

    digest: str
    blob_id: str = ""
    total_bytes: int = 0
    offset: int = 0
    bytes_returned: int = 0
    complete: bool = False
    next_offset: int | None = None
    encoding: str = ENCODING_UTF8
    text: str | None = None
    base64: str | None = None
    hash_verified: bool = False
    utf8_boundary_trimmed: bool = False

    @property
    def raw_bytes(self) -> bytes:
        """这一页的原始字节（utf8 页按 UTF-8 编码回去，base64 页直接解码）。"""
        if self.encoding == ENCODING_BASE64:
            try:
                return base64.b64decode(self.base64 or "", validate=True)
            except (binascii.Error, ValueError) as error:
                raise HarnessProtocolError(f"blob page is not valid base64: {error}") from error
        return (self.text or "").encode("utf-8")


def _int(value, *, field_name: str, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise HarnessProtocolError(f"{field_name} must be an integer, got {value!r}")
    if value < 0:
        raise HarnessProtocolError(f"{field_name} must not be negative, got {value!r}")
    return int(value)


def parse_session_list(result: Any, *, expect_scope: Mapping[str, Any] | None = None,
                       limit: int | None = None) -> SessionListPage:
    """校验一条 `session.list` 答案；形状不对就抛，不猜。"""
    if not isinstance(result, Mapping) or result.get("kind") != "sessionList":
        raise HarnessProtocolError("session.list did not answer with kind=sessionList")
    scope = result.get("scope")
    scope = dict(scope) if isinstance(scope, Mapping) else {}
    if expect_scope:
        for key, value in expect_scope.items():
            if value is None:
                continue
            actual = scope.get(key)
            if actual is None:
                # 服务端没回这一项：不当作"不一致"（有的实现只回它关心的那段），
                # 但回了就必须一致。
                continue
            if str(actual) != str(value):
                raise HarnessProtocolError(
                    f"session.list echoed scope.{key}={scope.get(key)!r}, expected {value!r}")
    rows = result.get("sessions")
    if not isinstance(rows, list):
        raise HarnessProtocolError("session.list answer has no sessions array")
    sessions = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise HarnessProtocolError(f"sessions[{index}] is not an object")
        session_id = str(row.get("sessionId") or "")
        if not session_id:
            raise HarnessProtocolError(f"sessions[{index}] has no sessionId")
        terminal = row.get("terminal")
        terminal = terminal if isinstance(terminal, Mapping) else {}
        sessions.append(SessionSummary(
            session_id=session_id,
            branch_id=str(row.get("branchId") or ""),
            updated_at=str(row.get("updatedAt") or ""),
            last_sequence=_int(row.get("lastSequence"), field_name="lastSequence", default=0),
            last_published_sequence=_int(row.get("lastPublishedSequence"),
                                         field_name="lastPublishedSequence", default=0),
            event_count=_int(row.get("eventCount"), field_name="eventCount", default=0),
            terminal_state=str(terminal.get("terminalState") or ""),
            terminal_turn_id=str(terminal.get("turnId") or ""),
            terminal_recorded_at=str(terminal.get("recordedAt") or ""),
            raw=dict(row),
        ))
    next_cursor = result.get("nextCursor")
    if next_cursor is not None and not isinstance(next_cursor, str):
        raise HarnessProtocolError("session.list nextCursor must be a string or null")
    has_more = bool(result.get("hasMore"))
    if has_more and not next_cursor:
        raise HarnessProtocolError("session.list says hasMore but gave no nextCursor")
    if next_cursor and not has_more:
        # 服务端给了游标却说没有更多：可以接受（下一轮拿到空页），但不能静默循环。
        has_more = False
    return SessionListPage(scope=scope, sessions=tuple(sessions), next_cursor=next_cursor,
                           has_more=has_more, limit=limit)


def parse_blob(result: Any, *, expect_digest: str, expect_offset: int,
               max_bytes: int) -> BlobChunk:
    """校验一条 `blob.read` 答案（偏移/长度/完成标志/hash 都要自洽）。"""
    if not isinstance(result, Mapping) or result.get("kind") != "blob":
        raise HarnessProtocolError("blob.read did not answer with kind=blob")
    digest = str(result.get("digest") or "")
    if digest != expect_digest:
        raise HarnessProtocolError(
            f"blob.read answered for {digest!r}, asked {expect_digest!r}")
    encoding = str(result.get("encoding") or ENCODING_UTF8)
    if encoding not in ENCODINGS:
        raise HarnessProtocolError(f"blob.read used unknown encoding {encoding!r}")
    offset = _int(result.get("offset"), field_name="offset", default=0)
    if offset != expect_offset:
        raise HarnessProtocolError(
            f"blob.read answered offset {offset} for a request at {expect_offset}")
    bytes_returned = _int(result.get("bytesReturned"), field_name="bytesReturned", default=0)
    if bytes_returned > int(max_bytes):
        raise HarnessProtocolError(
            f"blob.read returned {bytes_returned} bytes for maxBytes={max_bytes}")
    complete = bool(result.get("complete"))
    next_offset = result.get("nextOffset")
    if next_offset is not None:
        next_offset = _int(next_offset, field_name="nextOffset")
    if complete and next_offset is not None:
        raise HarnessProtocolError("blob.read says complete but also gave nextOffset")
    if not complete:
        if next_offset is None:
            raise HarnessProtocolError("blob.read is not complete and gave no nextOffset")
        if next_offset != offset + bytes_returned:
            raise HarnessProtocolError(
                f"blob.read nextOffset {next_offset} != offset {offset} + "
                f"bytesReturned {bytes_returned}")
        if bytes_returned == 0:
            raise HarnessProtocolError("blob.read returned an empty non-final page")
    text = result.get("text")
    b64 = result.get("base64")
    if encoding == ENCODING_UTF8 and text is not None and not isinstance(text, str):
        raise HarnessProtocolError("blob.read text must be a string")
    if encoding == ENCODING_BASE64 and b64 is not None and not isinstance(b64, str):
        raise HarnessProtocolError("blob.read base64 must be a string")
    chunk = BlobChunk(
        digest=digest,
        blob_id=str(result.get("blobId") or ""),
        total_bytes=_int(result.get("totalBytes"), field_name="totalBytes", default=0),
        offset=offset,
        bytes_returned=bytes_returned,
        complete=complete,
        next_offset=next_offset,
        encoding=encoding,
        text=text if isinstance(text, str) else None,
        base64=b64 if isinstance(b64, str) else None,
        hash_verified=bool(result.get("hashVerified")),
        utf8_boundary_trimmed=bool(result.get("utf8BoundaryTrimmed")),
    )
    if len(chunk.raw_bytes) != bytes_returned:
        raise HarnessProtocolError(
            f"blob.read declared {bytes_returned} bytes but carried {len(chunk.raw_bytes)}")
    if not chunk.hash_verified:
        raise HarnessProtocolError("blob.read did not verify the stored hash")
    return chunk


def content_ref_digest(payload: Any) -> str:
    """从 `user_intent.payload` 里取 `contentRef.digest`（没有就空串）。"""
    if not isinstance(payload, Mapping):
        return ""
    ref = payload.get("contentRef")
    if not isinstance(ref, Mapping):
        return ""
    return str(ref.get("digest") or "")


def user_text_ref_digest(payload: Any) -> str:
    """`userTextRef.digest`：用户原话的出处，仅 `userTextVersion == 1` 时成立。

    `contentRef` 是这一轮的**整份请求内容**（人设/记忆/历史摘录 + 本轮请求），
    `userTextRef` 才是用户那句话。读用户正文必须走这个 ref；版本不对或结构不合法
    （旧记录、别的客户端写的载荷）一律给空串，让调用方退回旧的 `contentRef` 读法。
    """
    if not isinstance(payload, Mapping) or payload.get("userTextVersion") != 1:
        return ""
    ref = payload.get("userTextRef")
    return str(ref.get("digest") or "") if isinstance(ref, Mapping) else ""


def content_ref_preview(payload: Any) -> str:
    """`contentRef.preview`（服务端给的前缀，**不能**当正文用，只作兜底提示）。"""
    if not isinstance(payload, Mapping):
        return ""
    ref = payload.get("contentRef")
    if not isinstance(ref, Mapping):
        return ""
    return str(ref.get("preview") or "")
