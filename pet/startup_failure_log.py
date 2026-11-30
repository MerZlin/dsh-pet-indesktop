# -*- coding: utf-8 -*-
"""启动早期异常的落盘留痕（issue #411 第 ① 项：``_setup_logging`` 之前的静默窗口）。

问题不是"异常没抛"，而是**抛了没人接**：``pet/app.py::main`` 里的单实例门、
``migrate_legacy_spawns``、``Config()``、``_cleanup_requested_pack_deletions``、
``feature_activation.decide_and_freeze`` 全部跑在 ``_setup_logging`` **之前**。打包
产物是 pythonw 的 GUI 进程——没有 stderr，``logging`` 也还没有 handler，于是任何
未捕获异常既不上屏也不落盘。用户视角只有"双击了，没反应"（#411 的原话），事后
没有任何可查的东西。门自己的留痕（``pet/overlay_instance_gate.py::_trace``）只覆盖
"门拒绝/接管"这一类，管不到非门步骤。

本模块补的就是这一段：进程最早期装一个**顶层异常钩子**（``sys.excepthook`` +
``threading.excepthook``），把早期异常按 ``_trace`` 的行格式追加写到
``<config dir>/pet-startup-failure.log``。

设计边界（每条都是行为约定，``tests/test_startup_failure_log.py`` 盯着）：

- **纯加法**：只在真出异常时落盘。正常启动不创建文件、不改既有日志、
  ``pet-<pid>.log`` 的内容与安装钩子前逐字节一致。配置目录因此**延迟解析**
  （异常发生时才 ``import pet.config``），正常启动路径不 import 它、也不算目录。
- **不改退出语义**：留痕之后一律链到安装前的原钩子（``sys.__excepthook__`` /
  ``threading.__excepthook__``），未捕获异常依然按解释器原语义打印到 stderr
  （开发运行）并以退出码 1 结束；线程异常依然是"打完 traceback 进程继续"。
- **钩子自身永不成为故障源**：写盘全部包在 ``BaseException`` 里；钩子内再次失败
  只放弃这一条记录，绝不递归（``_in_hook`` 重入闸）、绝不吞掉原异常。
- **不记凭据**：只写异常类型、消息与栈帧的 ``文件:行:函数``，不写 argv、不写
  环境变量、不写栈帧源码行；消息里形如 ``scheme://user:pass@host`` 与
  ``token=/password:`` 的值先打码（与 ``AGENTS.md`` 里"不许落盘代理地址/凭据"
  同一条纪律）。
- **与既有约定同处**：文件名落在配置目录、且在 ``pet-*.log*`` 命名空间内——随
  ``app._cleanup_old_pet_logs`` 的 7 天保留策略回收，和 ``pet-overlay-gate.log``
  一个口径，不新造第二套清理规则。

安装点（必须早于任何可能抛异常的启动步骤）：

- ``pet/__main__.py`` 的 ``if __name__ == "__main__"`` 分支（``python -m pet`` 路径，
  含 ``--settings`` / ``--ocr-worker`` / ``--uninstall-cleanup`` 的路由）。**不**装在
  ``_main()`` 函数体里，也不装在模块级：``_main()`` 被测试与 in-process 调用方直接
  调用，模块则被设置进程与大量测试 import——那两处安装等于把宿主进程的解释器级
  异常上报整个换掉（测试里换掉的是别人的钩子）；
- ``packaging/pet_entry.py`` / ``packaging/pet_entry_no_chat.py`` 顶部（冻结产物
  真正的 ``__main__``，``pet/__main__.py`` 在那条路径上不参与启动）。
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time

#: 留痕文件名：配置目录下，``pet-*.log*`` 命名空间内（随 7 天清理回收）。
LOG_NAME = "pet-startup-failure.log"

#: 每条记录行的固定前缀（grep 用）。
PREFIX = "startup-failure"

#: 一个异常最多写多少帧：``RecursionError`` 这类可以堆到上千帧，留痕不能无限膨胀。
MAX_FRAMES = 32

#: ``scheme://user:pass@host`` 里的 userinfo：整段打码，保留 host 以便定位。
_URL_USERINFO = re.compile(r"(?<=://)[^/\s@]+@")
#: 不带 scheme 的 ``user:pass@host``（代理串里就长这样）。必须带冒号才算凭据——
#: 普通邮箱不在此列；前面紧跟 ``/`` 的（已经由上面那条处理）不重复匹配。
_CREDENTIAL_AT = re.compile(r"(?<![\w:/])[\w.+-]+:[^\s/@]+@")
#: ``token=…`` / ``"api_key": …`` / ``secret_token=…`` / ``Authorization: …``
#: 这类"名字 + 值"：键名以敏感词结尾就整值打码（键名保留，便于看清是哪个字段）。
_SECRET_FIELD = re.compile(
    r"(?i)\b([\w-]*(?:token|api[_-]?key|apikey|secret|password|passwd|authorization))"
    r"\b\s*[=:]\s*\S+")
#: ``Bearer <令牌>`` / ``Basic <base64>`` 这种"方案 + 值"（Authorization 头的值本身
#: 不带 ``=``，单靠上面那条只会打掉方案名、把令牌留在后面）。
_AUTH_SCHEME = re.compile(r"(?i)\b((?:bearer|basic)\s+)\S+")

_installed = False
_in_hook = False
_prev_excepthook = None
_prev_thread_hook = None


def log_path():
    """``<config dir>/pet-startup-failure.log``；判不出配置目录返回 ``None``。

    只在异常发生时调用（正常启动一次也不走这里）。``pet.config`` 是配置目录的
    唯一真源（``_default_base() / APP_DIR_NAME``，与 ``app.main`` 的门同源），
    所以这里不复制一份路径推导；**它自己 import 不了时就不写**——那不是"猜一个
    目录"能修好的场景，硬猜只会把记录写到用户找不到的地方。
    """
    try:
        from pathlib import Path

        from .config import APP_DIR_NAME, _default_base

        return Path(_default_base()) / APP_DIR_NAME / LOG_NAME
    except Exception:      # noqa: BLE001 - 判不出目录 = 不写，绝不因此再抛一次
        return None


def install() -> bool:
    """装上顶层异常钩子；已装过返回 ``False``（幂等，重复调用不叠加链）。"""
    global _installed, _prev_excepthook, _prev_thread_hook
    if _installed:
        return False
    _prev_excepthook = sys.excepthook
    _prev_thread_hook = getattr(threading, "excepthook", None)
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    _installed = True
    return True


def _scrub(text: str) -> str:
    """打码：URL userinfo、无 scheme 的 ``user:pass@``、``名字=值``、``Bearer <令牌>``。"""
    text = _URL_USERINFO.sub("***@", text)
    text = _CREDENTIAL_AT.sub("***@", text)
    text = _AUTH_SCHEME.sub(r"\1***", text)
    return _SECRET_FIELD.sub(r"\1=***", text)


def _oneline(value, *, limit: int = 400) -> str:
    """消息压成一行（留痕一行一条，与 ``_trace`` 同格式），超长截断。"""
    text = "" if value is None else str(value)
    text = re.sub(r"\s+", " ", _scrub(text)).strip()
    if not text:
        return "-"
    return text[:limit]


def _logging_ready() -> str:
    """``logging`` 是否已经有 handler（= ``_setup_logging`` 跑过），描述性字段。"""
    try:
        import logging

        return "ready" if logging.getLogger().handlers else "pending"
    except Exception:      # noqa: BLE001 - 只是描述字段，判不出就如实写 unknown
        return "unknown"


def _frames(tb) -> list[str]:
    """栈帧的 ``文件:行:函数``（不取源码行：源码里可能有字面量凭据）。"""
    lines: list[str] = []
    try:
        for frame, lineno in _walk_tb(tb):
            if len(lines) >= MAX_FRAMES:
                lines.append("frames-truncated")
                break
            code = frame.f_code
            lines.append(f"file={code.co_filename} line={lineno} func={code.co_name}")
    except Exception:      # noqa: BLE001 - 帧链断了就少写几行，不影响头行
        lines.append("frames-unavailable")
    return lines


def _walk_tb(tb):
    while tb is not None:
        yield tb.tb_frame, tb.tb_lineno
        tb = tb.tb_next


def format_record(kind: str, exc_type, exc_value, tb, thread_name: str = "") -> str:
    """把一次未捕获异常格式化成若干行（每行一个时间戳，与 ``_trace`` 同格式）。"""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    name = getattr(exc_type, "__name__", None) or type(exc_value).__name__
    header = (
        f"{stamp} {PREFIX} kind={kind} logging={_logging_ready()} "
        f"pid={os.getpid()} thread={_oneline(thread_name, limit=80)} "
        f"type={name} msg=\"{_oneline(exc_value)}\""
    )
    lines = [header]
    lines.extend(
        f"{stamp} {PREFIX}-frame {frame}" for frame in _frames(tb))
    return "\n".join(lines) + "\n"


def _append(text: str) -> None:
    """追加一次记录（整块一次写入，多行不与他进程交错）。"""
    path = log_path()
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)


def _safe_record(kind: str, exc_type, exc_value, tb, thread_name: str = "") -> None:
    """写一条记录；自身任何失败都吞掉（钩子绝不成为新的故障源、绝不递归）。"""
    global _in_hook
    if _in_hook:
        return
    _in_hook = True
    try:
        _append(format_record(kind, exc_type, exc_value, tb, thread_name))
    except BaseException:  # noqa: BLE001 - 留痕失败只丢这一条，原异常照常上抛
        pass
    finally:
        _in_hook = False


def _excepthook(exc_type, exc_value, tb) -> None:
    """``sys.excepthook`` 替换实现：先落盘，再原样链给安装前的钩子。"""
    _safe_record(
        "excepthook", exc_type, exc_value, tb,
        getattr(threading.current_thread(), "name", ""))
    previous = _prev_excepthook or sys.__excepthook__
    previous(exc_type, exc_value, tb)


def _thread_excepthook(args) -> None:
    """``threading.excepthook`` 替换实现：先落盘，再链给安装前的钩子。

    链的对象一定是 ``threading.__excepthook__`` 兜底：默认实现负责把 traceback
    打到 stderr 并让进程继续——留痕不能把"线程炸了但进程还在"改成静默。
    """
    thread = getattr(args, "thread", None)
    _safe_record(
        "thread",
        getattr(args, "exc_type", None),
        getattr(args, "exc_value", None),
        getattr(args, "exc_traceback", None),
        getattr(thread, "name", "") or "",
    )
    previous = _prev_thread_hook or getattr(threading, "__excepthook__", None)
    if previous is not None:
        previous(args)
