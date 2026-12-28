# -*- coding: utf-8 -*-
"""R2 客户端测试的公共件（二进制定位、隔离环境、脚本 provider、测试身份）。

本文件不含测试，只被 `tests/test_harness_client_*.py` 导入。

隔离纪律（本模块就是它的实现）：
- 子进程只拿到 `--root` 指向的临时目录，`APPDATA`/`LOCALAPPDATA`/`TEMP`/`TMP`/
  `USERPROFILE`/`HOME` 全部改指向 tmp，测试进程自己也用同一套；
- `PYTHONDONTWRITEBYTECODE=1`，不读真实用户目录里的任何配置、会话或凭据；
- 不设任何 API key 环境变量，客户端也从不传 `--provider`：整条链路没有真实
  provider 调用。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import psutil
import pytest

from pet.harness_client import HarnessBinaryMissing, SessionIdentity, locate_pet_harness
from pet.harness_client.errors import HarnessTimeout

REPO_ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"

ISOLATED_KEYS = (
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
)


def harness_binary() -> Path | None:
    """真实 `pet-harness` 可执行文件；没构建就返回 None，由模块级 skipif 报"跳过"。

    不在 import 期直接 `pytest.skip`：那会把整份文件报成收集错误，而不是"这台机器
    没构建 Harness"。跳过与失败必须能区分。
    """
    try:
        return locate_pet_harness()
    except HarnessBinaryMissing:  # pragma: no cover - 只在未构建机器上走
        return None


def child_env(tmp_path: Path) -> dict[str, str]:
    """给子进程的最小环境：隔离目录 + 系统必需项，不带任何密钥。"""
    root = Path(tmp_path)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "APPDATA": str(root / "appdata"),
        "LOCALAPPDATA": str(root / "localappdata"),
        "TEMP": str(root / "temp"),
        "TMP": str(root / "temp"),
        "USERPROFILE": str(root / "profile"),
        "HOME": str(root / "profile"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
        "XDG_DATA_HOME": str(root / "xdg-data"),
    }
    for key in ("SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT", "WINDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _forget_home_derived_caches() -> None:
    """丢掉「按进程缓存」的 home/env 派生默认值——环境一换，这些缓存就是旧事实。

    `pet.config.default_agent_write_root` 把首次调用时的桌面路径钉在
    `lru_cache` 里，`pet.settings_default_marks._config_default_data` 又把
    `Config._initial_data()`（含那条路径）钉成模块级快照。只改环境不重置缓存时，
    隔离窗口里算出的 tmp 路径会活到窗口之后：`test_config_schema` 的旧工作区迁移
    判据、`test_settings_default_marks` 的“默认值只有一份”判据都会拿两套路径比。
    所以进窗口前与出窗口后各清一次，两处快照必须同时失效，否则它们会互相矛盾
    （一个真桌面、一个 tmp）。
    """
    from pet.chat.agent_tools import default_fs_roots
    from pet.config import _default_agent_write_root_cached

    default_fs_roots.cache_clear()
    _default_agent_write_root_cached.cache_clear()
    marks = sys.modules.get("pet.settings_default_marks")
    if marks is not None:
        # 只重置**已经加载**的那一份：本模块要保持可导入且不主动拉 Qt。
        marks._DEFAULT_CONFIG_DATA = None


@contextlib.contextmanager
def isolated(tmp_path: Path):
    """把测试进程自己的重定向变量也锁进 tmp，退出时原样恢复。

    环境变量中途变过，任何“按进程缓存”的派生值都必须跟着失效（进、出各一次）：
    否则窗口内算出的 tmp 路径会漏给窗口之后的用例，制造跨用例的红。
    """
    _forget_home_derived_caches()
    saved = {key: os.environ.get(key) for key in ISOLATED_KEYS}
    env = child_env(tmp_path)
    for key in ISOLATED_KEYS:
        os.environ[key] = env[key]
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    for key in ISOLATED_KEYS:
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    try:
        yield env
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        _forget_home_derived_caches()


#: 脚本模型自己声明的窗口与最大输出（与 Rust 侧 `ScriptedProvider::TEST_LIMITS` 同值）。
#: 窗口是模型的事实，不是默认值：脚本没声明，`pet-harness` 会拒绝为它猜一个
#: （`crates/pet-providers/src/limits.rs`）。所以声明的落点就是脚本本身。
SCRIPT_LIMITS = {"contextWindow": 131072, "maxOutputTokens": 8192}


def write_script(tmp_path: Path, turns: Iterable[Mapping[str, Any]], name: str = "script.json") -> Path:
    path = Path(tmp_path) / name
    script = {
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": dict(SCRIPT_LIMITS),
        "turns": [dict(turn) for turn in turns],
    }
    path.write_text(json.dumps(script), encoding="utf-8")
    return path


def make_identity(
    session: str = "session:r2-client",
    *,
    branch: str = "branch:main",
    profile: str = "profile:local",
    backend: str = "backend:local-harness",
) -> SessionIdentity:
    return SessionIdentity(
        profile_id=profile, backend_id=backend, session_id=session, branch_id=branch
    )


def native_path(path: Path | str) -> str:
    text = str(path).replace("\\", "/")
    return text if not WINDOWS else text.replace("/", "\\")


def verification_exit_zero(cwd: Path) -> dict:
    """独立验证：真的执行一个进程并核对退出码（不是"我说我完成了"）。"""
    command = ["cmd", "/c", "exit", "0"] if WINDOWS else ["true"]
    return {"command": command, "cwd": native_path(cwd), "expectExitCode": 0}


def verification_file(path: Path, content: str, *, cwd: Path) -> dict:
    digest = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
    command = ["cmd", "/c", "type", native_path(path)] if WINDOWS else ["cat", native_path(path)]
    return {
        "command": command,
        "cwd": native_path(cwd),
        "expectExitCode": 0,
        "expectFile": native_path(path),
        "expectDigest": digest,
    }


def wait_until(predicate: Callable[[], bool], *, timeout: float = 20.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("condition was not met before the deadline")


def drain_until(client, predicate: Callable[[Any], bool], *, timeout: float = 30.0) -> list:
    """消费事件直到 predicate 命中；超时即失败（不靠 sleep 猜时序）。

    单次轮询上限 1s 只是切片，空切片超时要继续等到总 deadline，连接故障才立即抛。
    """
    seen: list = []
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        remaining = max(0.01, deadline - time.monotonic())
        try:
            item = client.next_event(timeout=min(remaining, 1.0))
        except HarnessTimeout:
            if getattr(client, "failure", None) is not None:
                raise
            continue
        seen.append(item)
        if predicate(item):
            return seen
    raise AssertionError("no matching event before the deadline")


def categories(projection) -> list[str]:
    return [event.category for event in projection.events]


def payloads(projection, category: str) -> list[dict]:
    return [dict(event.payload) for event in projection.events if event.category == category]


def closes_port(profile: str, *, store_root=None, timeout: float = 0.4) -> bool:
    """端点是否还能连（用来判断进程是不是真的停了）。"""
    from pet.harness_client.transport import NamedPipeTransport

    transport = NamedPipeTransport(profile, store_root=store_root, connect_timeout=timeout)
    try:
        transport.start()
    except Exception:  # noqa: BLE001 - 连不上就是"停了"
        return False
    transport.close()
    return True


def python_for_child() -> str:
    return sys.executable


# ------------------------------------------------- 真实 `pet-harness` 进程
#: 可执行文件名前缀：只认进程自己报的名字，不按路径猜。
HARNESS_NAME_PREFIX = "pet-harness"
#: `serve` 子命令（argv[1]）：与 `--profile <id>` 一起构成"这是我这一次的进程"。
SERVE_COMMAND = "serve"


def harness_processes(marker: str) -> dict[int, list[str]]:
    """命令行里含 ``marker`` 的 `pet-harness` 进程 → 从**进程本身**读回的 argv。

    只认本机真进程（不按名字瞎杀），argv 也从进程本身读回来：这一族要的是"起的那个
    进程拿的是什么"，不是我们对参数的意图。``marker`` 是定位标记（临时根或 profile），
    必须在 argv 里唯一，否则同一个标记下的两次 spawn 会互相串。
    """
    wanted = str(marker).replace("\\", "/").lower()
    found: dict[int, list[str]] = {}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = str(proc.info.get("name") or "").lower()
            if not name.startswith(HARNESS_NAME_PREFIX):
                continue
            argv = [str(item) for item in (proc.info.get("cmdline") or [])]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if wanted and wanted in " ".join(argv).replace("\\", "/").lower():
            found[int(proc.info["pid"])] = argv
    return found


def harness_pids(marker: str) -> set[int]:
    """命令行里含 ``marker`` 的 `pet-harness` 进程号（只认本机真进程，不按名字瞎杀）。"""
    return set(harness_processes(marker))


def assert_scripted(cmdlines: Mapping[int, Iterable[str]]) -> None:
    """这些进程只跑脚本 provider：argv 里有**有效的** `--script`，且一个 `--provider` 都没有。

    `--base-url` / `--api-key-env` 单独再断一次：`provider_cli_detail` 现在把这三个一起
    产出，只断 `--provider` 已经足够；多这两行是为了让"以后谁把 base_url 单独拆出来"
    立刻变红，而不是等到某台机器真的连出去。
    """
    for pid, argv in cmdlines.items():
        argv = [str(item) for item in argv]
        assert "--script" in argv, (pid, argv)
        assert Path(argv[argv.index("--script") + 1]).is_file(), (pid, argv)
        assert "--provider" not in argv, f"{pid} 走了真实 provider：{argv}"
        assert "--base-url" not in argv, f"{pid} 带了网络端点：{argv}"
        assert "--api-key-env" not in argv, f"{pid} 为凭据留了出口：{argv}"


def wait_gone(marker: str, timeout: float = 20.0) -> set[int]:
    """带截止时间的轮询：``marker`` 那些进程消失了才返回空集。

    不是固定 sleep（AGENTS §11）：睡够再读是把时序赌成事实。"进程还在"是**失败**，
    不是跳过——收尾泄漏过一次的东西不该再悄悄留在绿色里。
    """
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        remaining = harness_pids(marker)
        if not remaining:
            return remaining
        time.sleep(0.05)
    return harness_pids(marker)


def serve_process(profile_id: str) -> tuple[psutil.Process, list[str], dict[str, str]]:
    """这一次 profile 上的**真** serve 进程 → ``(进程, argv, 它真正拿到的那份环境)``。

    为什么主证读 `environ()` 而不是拦 `Popen(env=)`：环境块是该进程 PEB 里
    ``ProcessParameters->Environment``，也就是 `CreateProcess` 交接的那块内存 ——
    它在所有 Python 包装（`_child_env` → `Popen(env=)` → `transport`）之下，也在子进程
    自身任何 `set_var` 之上，Rust 侧 `std::env::var` 读的就是同一块字节。于是它回答的是
    "`serve` 到底看见了什么"，而不是"我们以为它看见了什么"。

    三条硬纪律（写进代码，不是注释）：

    * 认进程靠"本进程的孩子 + argv 里点名这一次的 profile"，不按名字瞎认（同机可能还有
      别的 root 上的服务），也不读 supervisor 的状态文件（那是旁注）；
    * `client()` 返回即握手完成，所以这里**不需要任何等待/睡眠**；
    * 读不到进程或环境块一律**硬失败**：`psutil` 是声明依赖（`requirements.txt`），
      "没起服务"是回归，"读不到环境块"是这台机器换了形态 —— 两种都不许用 skip 掩盖。
    """
    matches: list[tuple[psutil.Process, list[str]]] = []
    for proc in psutil.Process().children(recursive=True):
        try:
            argv = [str(item) for item in proc.cmdline()]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if SERVE_COMMAND in argv and "--profile" in argv:
            index = argv.index("--profile")
            if index + 1 < len(argv) and argv[index + 1] == str(profile_id):
                matches.append((proc, argv))
    assert len(matches) == 1, (
        f"这一次 profile 上必须正好有一个真 serve 进程；实际 {len(matches)} 个"
        f"（profile={profile_id}，本进程 {os.getpid()}）")
    proc, argv = matches[0]
    try:
        observed = proc.environ()
    except (psutil.NoSuchProcess, psutil.AccessDenied) as error:
        raise AssertionError(
            f"读不到 pid {proc.pid} 的环境块（{type(error).__name__}）：这条判据没有降级路径，"
            f"不许退化成「读父进程 os.environ」") from error
    assert observed, (
        f"pid {proc.pid} 的环境块是空的：后面的「不在场」断言会退化成恒真，必须失败而不是跳过")
    return proc, argv, {str(name): str(value) for name, value in observed.items()}
