# -*- coding: utf-8 -*-
"""旧数据一次性迁移的**入口**：dry-run → build → verify → import（Harness 离线导入）。

分工（本模块只做接线，不重写任何一侧）：

* 束的生成与校验在 `pet/assistant/harness_migration.py`（另一 lane 的 Python 迁移器）：
  `plan()` / `build()` / `verify()`；
* 落库在 Harness 自己的离线命令 `pet-harness import --root <store> --bundle <dir>
  [--profile <id>] [--dry-run]`（Rust，报告见 harness 仓库 `evidence/g2/r2-import-report.md`：
  单写者 lease、束/记录/blob 摘要、契约 schema、事务内分配身份与序号、同 `bundleId`
  幂等、`exit 3` 表示拒绝且 0 事件落库）。

四条纪律（对应任务要求）：

1. **先看再动**：默认只跑 dry-run（一个字节都不写）；`apply=True` 才建束并导入。
   两段之间必须 `verify()` 通过，否则不调用导入。
2. **安全停止 / 单写者**：导入前检查这条 profile 上没有正在服务的 Harness（有连接就
   拒绝——导入会去取同一个 `Store` 写锁，与其让 Rust 侧报 `lease_held`，不如在这里就
   说清楚"先把正在跑的会话停掉"）。**不替用户杀进程**。
3. **旧目录只读**：源目录只被 `harness_migration` 读；本模块只写束目录与 Harness store。
4. **幂等与可回滚**：同一份源 → 同一 `bundleId`；重复导入由 Harness 判
   `alreadyImported=true` 写 0 条。失败时 store 里一个事件都不该有（Rust 单事务），
   束目录保留以便重试；「回滚」因此等于"不放行这次导入 + 旧数据原样保留"。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import harness_migration
from .. import platform_facts
from .namespace import ASSISTANT_NAMESPACE
from ..harness_client import HarnessBinaryMissing, locate_pet_harness

log = logging.getLogger(__name__)

STEP_PLAN = "plan"
STEP_BUILD = "build"
STEP_VERIFY = "verify"
STEP_IMPORT = "import"
STEPS = (STEP_PLAN, STEP_BUILD, STEP_VERIFY, STEP_IMPORT)

#: 旧数据树的名字（助手命名空间在 `SessionStore` 根下）。只用它做**默认来源**，
#: 调用方永远可以显式给 `source`。**经常量取**，不写字面量（助手包内这条字符串
#: 只有 `namespace.py` 一处，AST 守卫见 `tests/test_assistant_guards.py`）。
LEGACY_NS_DIR = ASSISTANT_NAMESPACE
IMPORT_TIMEOUT = 300.0


@dataclass
class MigrationReport:
    """一次迁移的完整事实（每一步的结果都留着，失败也看得见走到哪一步）。"""

    ok: bool
    applied: bool
    source_root: str = ""
    bundle_dir: str = ""
    steps: list = field(default_factory=list)
    plan: dict = field(default_factory=dict)
    verification: dict = field(default_factory=dict)
    import_report: dict = field(default_factory=dict)
    rejects: tuple = ()
    errors: tuple = ()
    elapsed_ms: int = 0

    @property
    def bundle_id(self) -> str:
        return str((self.plan or {}).get("bundleId") or "")

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "sourceRoot": self.source_root,
            "bundleDir": self.bundle_dir,
            "bundleId": self.bundle_id,
            "steps": list(self.steps),
            "plan": dict(self.plan),
            "verification": dict(self.verification),
            "import": dict(self.import_report),
            "rejects": [dict(item) for item in self.rejects],
            "rejectCount": len(self.rejects),
            "errors": list(self.errors),
            "elapsedMs": self.elapsed_ms,
        }


def default_source(config) -> Path:
    """旧会话库的助手命名空间目录（**只读**；不存在就是没有旧数据）。"""
    from ..chat.session_store import SessionStore

    root = SessionStore(str(getattr(config, "dir", "") or ""),
                        getattr(config, "instance_id", "") or "").root
    return root / LEGACY_NS_DIR


def default_bundle(config) -> Path:
    base = str(getattr(config, "dir", "") or "").strip()
    root = Path(base) / "harness" if base else Path.cwd() / "harness"
    return root / "migration-bundle"


def harness_store(config) -> Path:
    base = str(getattr(config, "dir", "") or "").strip()
    root = Path(base) / "harness" if base else Path.cwd() / "harness"
    return root / "store"


def _configured_store_root(config) -> Path:
    """这条配置上执行引擎实际使用的 store 根（显式覆盖优先，否则产品默认）。"""
    try:
        raw = str(config.get("assistant_harness_root", "") or "").strip()
    except Exception:  # noqa: BLE001 - 配置替身读不出这一键时退回默认
        raw = ""
    return Path(raw).expanduser() if raw else harness_store(config)


def service_running(config) -> str:
    """这条 profile 上是不是执行引擎正在运行（有的话返回原因，空串 = 干净）。

    判据只有一条：**端点连得上**（`NamedPipeTransport` 探测，`wait_for_server=False`，
    端点名按 (profile, store 根) 派生）。不去读别人的 pid 文件、不杀进程——
    "先停掉再迁移"是用户/界面该做的决定。
    """
    from ..harness_client.transport import NamedPipeTransport

    profile = _profile(config)
    transport = NamedPipeTransport(
        profile, store_root=_configured_store_root(config),
        connect_timeout=0.4, wait_for_server=False,
    )
    try:
        transport.start()
    except Exception:  # noqa: BLE001 - 连不上就是没有服务
        return ""
    transport.close()
    return (f"这个 profile（{profile}）上执行引擎正在运行：请先停掉正在跑的会话"
            "（导入需要同一个 store 的单写者）")


def _profile(config) -> str:
    from . import harness_session

    return str(getattr(harness_session, "PROFILE_DEFAULT", "profile:local"))


def _binary() -> Path:
    return locate_pet_harness()


def _creation_flags() -> int:
    """子进程不弹控制台窗口的 flags（非 Windows 为 0）。

    与 `pet/no_console.py` 同一套理由，但这里是**逐个 spawn 点**显式给：护栏是
    进程级补丁，只在该进程 import 过 `pet.no_console` 时生效；迁移入口既可能从
    桌宠（有护栏）跑，也可能从设置进程/headless/其它宿主（没有护栏）跑。
    """
    if not platform_facts.is_windows():
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _env() -> dict:
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def run_import_cli(store, bundle, *, profile: str, dry_run: bool,
                   binary=None, timeout: float = IMPORT_TIMEOUT) -> tuple[dict, int, str]:
    """调 `pet-harness import`（离线命令）。返回 `(报告, 退出码, stderr)`。"""
    exe = Path(binary) if binary is not None else _binary()
    argv = [str(exe), "import", "--root", str(store), "--bundle", str(bundle),
            "--profile", str(profile)]
    if dry_run:
        argv.append("--dry-run")
    completed = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=_env(),
        cwd=str(Path(store).parent if Path(store).parent.exists() else Path.cwd()),
        # `pet-harness` 是控制台程序：从 windowed 宿主（桌宠）拉起时，没有这个
        # flag 就会弹一个 Windows Terminal 窗口（R2-Final 取证：pid/hwnd 见
        # `evidence/45/r2-final/windows-A-guard-off-stdio.ndjson`）。`pet/app.py`
        # 的 `no_console` 总闸只罩住**装了闸的那个进程**——面板这一条路径不许靠
        # "宿主碰巧先 import 过 app"来保证不弹窗，所以在这里显式给。
        creationflags=_creation_flags(),
    )

    # `pet-harness import` 打印的是**缩进过的 JSON 对象**（不是一行一条），所以先整体
    # 解析；解析不了再退回"最后一行是 JSON 对象"的容错（老/未来形态都不至于读成空）。
    text = (completed.stdout or "").strip()
    report: dict = {}
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        report = parsed
    else:
        for line in reversed(text.splitlines()):
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                report = candidate
                break
    if report.get("ok") is True and isinstance(report.get("report"), dict):
        # 成功形态：`{"ok": true, "report": {...}}` —— 把里面那份摊平并保留外层 ok。
        inner = dict(report["report"])
        inner.setdefault("ok", True)
        report = inner
    return report, int(completed.returncode), (completed.stderr or "").strip()


def run(config, *, source=None, bundle=None, apply: bool = False, store=None,
        allow_running: bool = False, assistant=None,
        timeout: float = IMPORT_TIMEOUT,
        progress=None) -> MigrationReport:
    """一次性迁移：dry-run → (apply 时) build → verify → import。

    `assistant`：可选的 `HarnessAssistant`（给了就用它的 root 作为 store，
    并先关闭它自己的连接，避免自己占着写锁）。
    `progress`：可选的 `callable(step: str)`，四步走到哪就调一次（`plan`/`build`/
    `verify`/`import`）。**只是进度通知**：它不改变判定、不产生第二套迁移逻辑，
    界面因此不必自己把四个阶段重跑一遍来画进度条。
    """
    started = time.monotonic()
    steps: list = []

    def _step(name: str) -> None:
        steps.append(name)
        if progress is not None:
            try:
                progress(name)
            except Exception:  # noqa: BLE001 - 进度回调坏掉不许影响迁移
                log.warning("迁移进度回调抛错（不影响迁移本身）", exc_info=True)
    errors: list = []
    source_root = Path(source) if source is not None else default_source(config)
    bundle_dir = Path(bundle) if bundle is not None else default_bundle(config)
    store_root = Path(store) if store is not None else (
        Path(assistant.root) if assistant is not None else harness_store(config))

    if not source_root.exists():
        return MigrationReport(
            ok=False, applied=False, source_root=str(source_root),
            bundle_dir=str(bundle_dir), steps=(STEP_PLAN,),
            errors=(f"旧数据目录不存在：{source_root}",),
            elapsed_ms=int((time.monotonic() - started) * 1000))

    plan = harness_migration.plan(source_root, bundle_dir, profile_id=_profile(config))
    _step(STEP_PLAN)
    summary = dict(plan.summary())
    rejects = tuple(summary.get("rejects") or ())
    if not apply:
        return MigrationReport(
            ok=True, applied=False, source_root=str(source_root),
            bundle_dir=str(bundle_dir), steps=tuple(steps), plan=summary,
            rejects=rejects, elapsed_ms=int((time.monotonic() - started) * 1000))

    if assistant is not None:
        assistant.close()   # 先放开自己的连接：导入要取写锁
    reason = "" if allow_running else service_running(config)
    if reason:
        return MigrationReport(
            ok=False, applied=False, source_root=str(source_root),
            bundle_dir=str(bundle_dir), steps=tuple(steps), plan=summary,
            rejects=rejects, errors=(reason,),
            elapsed_ms=int((time.monotonic() - started) * 1000))

    built = harness_migration.build(source_root, bundle_dir, profile_id=_profile(config))
    _step(STEP_BUILD)
    summary = dict(built.summary())
    rejects = tuple(summary.get("rejects") or ())
    verification = harness_migration.verify(bundle_dir)
    _step(STEP_VERIFY)
    verification_summary = {
        "ok": bool(verification.ok),
        "bundleId": verification.bundle_id,
        "problems": list(verification.problems),
        "counts": dict(verification.counts),
    }
    if not verification.ok:
        return MigrationReport(
            ok=False, applied=False, source_root=str(source_root),
            bundle_dir=str(bundle_dir), steps=tuple(steps), plan=summary,
            verification=verification_summary, rejects=rejects,
            errors=("束校验没通过：" + "、".join(verification.problems),),
            elapsed_ms=int((time.monotonic() - started) * 1000))

    try:
        report, code, stderr = run_import_cli(
            store_root, bundle_dir, profile=_profile(config), dry_run=False,
            timeout=timeout)
    except HarnessBinaryMissing:
        return MigrationReport(
            ok=False, applied=False, source_root=str(source_root),
            bundle_dir=str(bundle_dir), steps=tuple(steps), plan=summary,
            verification=verification_summary, rejects=rejects,
            errors=("找不到执行引擎，无法导入。",),
            elapsed_ms=int((time.monotonic() - started) * 1000))
    except (OSError, subprocess.SubprocessError) as exc:
        return MigrationReport(
            ok=False, applied=False, source_root=str(source_root),
            bundle_dir=str(bundle_dir), steps=tuple(steps), plan=summary,
            verification=verification_summary, rejects=rejects,
            errors=(f"导入命令没跑起来：{exc}",),
            elapsed_ms=int((time.monotonic() - started) * 1000))

    _step(STEP_IMPORT)
    ok = bool(code == 0 and report.get("ok", True))
    if not report:
        ok = False
        errors.append(f"导入命令没有给出可解析的报告（exit {code}）："
                      f"{(stderr or '').strip()[:200] or 'stdout 为空'}")
    elif not ok:
        errors.append(str(report.get("message") or stderr or f"导入被拒（exit {code}）"))
    # 导入成功之后把会话登记进侧栏索引（**只登记 id 与显示名**，不复制任何正文）。
    if ok and verification.bundle_id:
        try:
            from . import harness_sessions

            for row in _sessions_from_bundle(bundle_dir):
                harness_sessions.note_session(
                    config, row["sessionId"], title=row.get("title") or "",
                    source="import", turns=int(row.get("turns") or 0))
        except Exception:  # noqa: BLE001 - 索引是旁路
            log.warning("导入后的会话索引登记失败（侧栏会缺这几条）", exc_info=True)
    return MigrationReport(
        ok=ok, applied=ok, source_root=str(source_root), bundle_dir=str(bundle_dir),
        steps=tuple(steps), plan=summary, verification=verification_summary,
        import_report=dict(report), rejects=rejects, errors=tuple(errors),
        elapsed_ms=int((time.monotonic() - started) * 1000))


_SESSION_ID_RE = re.compile(r"^session:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")


def _sessions_from_bundle(bundle_dir: Path) -> list[dict]:
    """从束的 records 里收集**会话 id**（只读 id 与计数，不碰正文）。

    束的 manifest 没有单独的会话清单（`harness_migration` 那边的 bundle 形状），所以
    这里只做一件事：逐条记录扫出 `session:<opaque>` 形式的 id 并计数。扫不到就是没有
    可登记的（侧栏暂时列不出来，正文仍在 Harness 的 store 里）——不编造、不猜名字。
    """
    path = Path(bundle_dir) / harness_migration.RECORDS_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    counts: dict[str, int] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        for session_id in _scan_session_ids(row):
            counts[session_id] = counts.get(session_id, 0) + 1
    return [{"sessionId": session_id, "title": "", "turns": count}
            for session_id, count in sorted(counts.items())]


def _scan_session_ids(value, depth: int = 0):
    """在一条记录里找 `session:` id（只认名字形状，不解释结构）。"""
    if depth > 6:
        return
    if isinstance(value, str):
        if _SESSION_ID_RE.match(value):
            yield value
        return
    if isinstance(value, dict):
        for item in value.values():
            yield from _scan_session_ids(item, depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _scan_session_ids(item, depth + 1)
