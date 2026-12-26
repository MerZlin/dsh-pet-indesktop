# -*- coding: utf-8 -*-
"""残留进程的观察与终止验证（SPEC §2.4.4 / §2.5.5 规则 0.5）。

这张表只有一个职责：**回答「观察到了什么」**。留不删记录由 §2.5.5 规则 1 的三步
判定回答，不是这里——把「观察到什么」和「该不该删」写在同一个函数里，就是 v0.7
那处「结果 3 一律保留」与「`job_*` 类可覆盖」互相挡死的成因。

五类观察结论（**判定顺序写死**，见 :func:`observe_process`）：

=====  ==============================================================
``1``  已确认进程不存在（`OpenProcess` 返回 NULL 且 `ERROR_INVALID_PARAMETER`）
``2``  **先判**：任一身份项读到且**不一致** → 确定 pid 已被复用（不杀）
``3``  **后判**：没有任何不一致项、且至少一项读不出 → 身份无法确认（保守）
``4a`` 身份一致 + `TerminateProcess` 非 0 + `WaitForSingleObject == WAIT_OBJECT_0`
``4b`` 身份一致但终止/等待失败（身份已确认、退出未被证明）
=====  ==============================================================

`SYNCHRONIZE` 不能省：后面要 `WaitForSingleObject`，少了它等待直接失败（§2.4.4 第 1 条）。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass

from .. import platform_facts

__all__ = [
    "OBSERVATION_MISSING",
    "OBSERVATION_REUSED",
    "OBSERVATION_TERMINATED",
    "OBSERVATION_TERMINATION_UNPROVEN",
    "OBSERVATION_UNKNOWN",
    "OBSERVATIONS",
    "Observation",
    "ProcessIdentity",
    "observe_process",
    "process_identity",
]

PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
ERROR_INVALID_PARAMETER = 87
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

#: J4b / 恢复期终止后的有界等待上限（§2.4.3 J4b 第 2 步：5000）。
TERMINATE_WAIT_MS = 5000

OBSERVATION_MISSING = "1"
OBSERVATION_REUSED = "2"
OBSERVATION_UNKNOWN = "3"
OBSERVATION_TERMINATED = "4a"
OBSERVATION_TERMINATION_UNPROVEN = "4b"
OBSERVATIONS = (
    OBSERVATION_MISSING,
    OBSERVATION_REUSED,
    OBSERVATION_UNKNOWN,
    OBSERVATION_TERMINATED,
    OBSERVATION_TERMINATION_UNPROVEN,
)

_api_cache = None


def _api():
    """惰性取 kernel32 并声明签名（测试按属性赋值注入失败，与 `job._api()` 同一手法）。"""
    global _api_cache
    if _api_cache is not None:
        return _api_cache
    if not platform_facts.is_windows():
        raise OSError("本平台没有 Win32 进程观察能力（只有 Windows 有）")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _api_cache = kernel32
    return kernel32


def _filetime_to_int(value: wintypes.FILETIME) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _handle_value(handle) -> int | None:
    value = int(handle or 0)
    return value or None


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    """进程身份三元组（J5 落盘、恢复期比对用的就是这三项）。"""

    pid: int
    creation_time: int | None
    image_path: str | None


@dataclass(frozen=True, slots=True)
class Observation:
    """一次观察的结论（`result` ∈ {1, 2, 3, 4a, 4b}）。"""

    result: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.result not in OBSERVATIONS:
            raise ValueError(f"观察结论只能是 {list(OBSERVATIONS)} 之一：{self.result!r}")

    @property
    def disposed(self) -> bool:
        """**只是「观察自带结论」的那三种**；`3` 能否可删由规则 1 第 2 步的覆盖决定。"""
        return self.result in (OBSERVATION_MISSING, OBSERVATION_REUSED, OBSERVATION_TERMINATED)


def _read_creation_time(api, handle) -> int | None:
    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    try:
        ok = api.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
    except BaseException:  # noqa: BLE001 - 观测不许把异常当结论
        return None
    if not ok:
        return None
    return _filetime_to_int(created)


def _read_image_path(api, handle) -> str | None:
    buffer = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(buffer))
    try:
        ok = api.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
    except BaseException:  # noqa: BLE001
        return None
    if not ok or not size.value:
        return None
    text = str(buffer.value)
    return text or None


def _same_path(left: str | None, right: str | None) -> bool:
    """映像路径的规范化比较（§6.3 的实现期决策点：`realpath` + `normcase`）。"""
    if not left or not right:
        return False
    try:
        return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))
    except OSError:
        return os.path.normcase(left) == os.path.normcase(right)


def _close(api, handle) -> None:
    try:
        api.CloseHandle(handle)
    except BaseException:  # noqa: BLE001 - 关句柄失败不改观察结论（无从补偿）
        pass


def _last_error(api) -> int:
    """内核调用失败后的 `GetLastError`。

    真实 `WinDLL` 上取线程局部的 `ctypes.get_last_error()`；测试注入的 fake 可以带一个
    `last_error` 属性，这样「`OpenProcess` 报什么错」是测试能确定性构造的输入，
    不必去碰 ctypes 的线程局部状态。
    """
    value = getattr(api, "last_error", None)
    if callable(value):
        return int(value())
    if isinstance(value, int):
        return value
    return int(ctypes.get_last_error())


def process_identity(pid: int, *, api=None) -> ProcessIdentity:
    """J5：把 pid + 创建时间 + 映像路径读出来（读不出就记 None，不猜）。"""
    api = _api() if api is None else api
    handle = _handle_value(api.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid)))
    if not handle:
        return ProcessIdentity(int(pid), None, None)
    try:
        return ProcessIdentity(int(pid), _read_creation_time(api, handle), _read_image_path(api, handle))
    finally:
        _close(api, handle)


def observe_process(
    pid: int,
    *,
    creation_time: int | None,
    image_path: str | None,
    wait_ms: int = TERMINATE_WAIT_MS,
    api=None,
) -> Observation:
    """按 §2.4.4 的判定顺序观察一次；**只看记录里的 pid + 创建时间 + 映像路径**。

    不接受 `code` / `phase` 作输入（§2.5.5 约束 3：它们既推不出入组身份，也选不了结论）。
    """
    api = _api() if api is None else api
    handle = _handle_value(
        api.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE | SYNCHRONIZE,
            False,
            int(pid),
        )
    )
    if not handle:
        error = _last_error(api)
        if error == ERROR_INVALID_PARAMETER:
            return Observation(OBSERVATION_MISSING, f"pid {pid} 已不存在")
        return Observation(OBSERVATION_UNKNOWN, f"OpenProcess 失败（GetLastError={error}）")
    try:
        # 每项先自成一个三值判定：一致 / 不一致 / 不可读。
        observed_creation = _read_creation_time(api, handle)
        observed_image = _read_image_path(api, handle)
        creation_state = _compare(observed_creation, creation_time, equal=lambda a, b: a == b)
        image_state = _compare(observed_image, image_path, equal=_same_path)
        # 第 3 条：先比对已读到的项——任一「不一致」即结果 2，另一项是否可读不影响。
        if "different" in (creation_state, image_state):
            return Observation(OBSERVATION_REUSED, f"pid {pid} 的身份与记录不一致（可能已被复用）")
        # 第 4 条：再判不可读——没有任何不一致、且至少一项读不出 → 结果 3。
        if "unreadable" in (creation_state, image_state):
            return Observation(OBSERVATION_UNKNOWN, f"pid {pid} 的身份读不出（不当作不存在）")
        # 第 5 条：两项都一致 → 结果 4，再按终止验证分 4a / 4b。
        try:
            terminated = bool(api.TerminateProcess(handle, 1))
        except BaseException:  # noqa: BLE001 - 抛异常与返回 0 同为「终止失败」
            terminated = False
        waited = int(api.WaitForSingleObject(handle, int(wait_ms))) if terminated else None
        if terminated and waited == WAIT_OBJECT_0:
            return Observation(OBSERVATION_TERMINATED, f"pid {pid} 已终止并确认退出")
        if terminated:
            return Observation(
                OBSERVATION_TERMINATION_UNPROVEN,
                f"pid {pid} 已终止但退未被证明（WaitForSingleObject={waited:#x}）",
            )
        return Observation(OBSERVATION_TERMINATION_UNPROVEN, f"pid {pid} 的 TerminateProcess 返回 0")
    finally:
        _close(api, handle)


def _compare(observed, recorded, *, equal) -> str:
    """三值判定：`same` / `different` / `unreadable`。

    `recorded is None` 时无从比对 → `unreadable`（记录里本来就没读到身份，不能因为
    「这次读到了」就宣布一致或复用）。
    """
    if observed is None or recorded is None:
        return "unreadable"
    try:
        return "same" if equal(observed, recorded) else "different"
    except BaseException:  # noqa: BLE001
        return "unreadable"
