# -*- coding: utf-8 -*-
"""ipc/1 的线格式：JSON-RPC 2.0 NDJSON 与增量分帧（Qt-free）。

分帧规则按 `contracts/ipc-v1.md` §4 执行，重点是三条"别自欺"：
`maxFrameBytes` 在解析**之前**按累计字节执行；空行忽略并计数而不是当错帧；
EOF 上剩下的半帧是 `framing_incomplete`，不当成"没有新东西"。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .errors import HarnessFrameTooLarge, HarnessProtocolError

PROTOCOL_VERSION = "ipc/1"
MIN_PROTOCOL_VERSION = "ipc/1"
JSONRPC_VERSION = "2.0"
DEFAULT_MAX_FRAME_BYTES = 16 * 1024 * 1024
DEFAULT_READ_SIZE = 64 * 1024


def encode_request(request_id: int | str, method: str, params: dict) -> bytes:
    """一帧 = 一行 JSON。`params` 必须是对象（R6 禁止位置参数数组）。"""
    if not isinstance(params, dict):
        raise HarnessProtocolError("params must be an object")
    frame = {"jsonrpc": JSONRPC_VERSION, "id": request_id, "method": method, "params": params}
    return (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def decode_frame(line: bytes) -> dict:
    """把一帧的字节变成对象；错误一律是分帧级失败（F1/F6/F9）。"""
    if line.startswith(b"\xef\xbb\xbf"):
        raise HarnessProtocolError("a BOM is not a frame prefix")
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HarnessProtocolError(f"frame is not valid UTF-8: {error}") from error
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise HarnessProtocolError(f"frame is not JSON: {error}") from error
    if not isinstance(value, dict):
        raise HarnessProtocolError("frame must be a JSON object")
    return value


class NdjsonReader:
    """把字节流切成帧。

    `read` 是"读一些可用字节"的可调用对象（阻塞式，返回 b"" 表示 EOF）。
    """

    def __init__(
        self,
        read: Callable[[int], bytes],
        *,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        read_size: int = DEFAULT_READ_SIZE,
    ):
        self._read = read
        self._buffer = bytearray()
        self._max_frame_bytes = int(max_frame_bytes)
        self._read_size = int(read_size)
        self.skipped_blank_lines = 0
        self.frames_read = 0

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def read_frame(self) -> dict | None:
        """返回下一个对象；流正常结束返回 None。"""
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                if newline > self._max_frame_bytes:
                    raise HarnessFrameTooLarge(
                        f"frame exceeded maxFrameBytes={self._max_frame_bytes} before parsing"
                    )
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                if not line.strip():
                    self.skipped_blank_lines += 1
                    continue
                self.frames_read += 1
                return decode_frame(line)
            if len(self._buffer) > self._max_frame_bytes:
                raise HarnessFrameTooLarge(
                    f"frame exceeded maxFrameBytes={self._max_frame_bytes} before a newline"
                )
            chunk = self._read(self._read_size)
            if not chunk:
                if self._buffer.strip():
                    raise HarnessProtocolError("framing_incomplete: the stream ended mid-frame")
                self._buffer.clear()
                return None
            self._buffer.extend(chunk)


def read_available(stream: Any, size: int) -> bytes:
    """从文件对象读"当前可用"的字节。

    对 buffered 流必须用 `read1`：`read(n)` 会等满 n 字节，管道上就是永久阻塞。
    对 unbuffered 的 named pipe 句柄（`open(..., buffering=0)`）`read` 本身就是
    "有多少给多少"。
    """
    reader = getattr(stream, "read1", None)
    if reader is not None:
        return reader(size)
    return stream.read(size)
