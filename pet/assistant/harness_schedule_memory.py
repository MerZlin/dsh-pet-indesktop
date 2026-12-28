from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .. import platform_facts
from ..harness_client.errors import HarnessConnectError
from ..harness_client.instance_facts import canonical_path, same_path
from ..harness_client.supervisor import HarnessSupervisor, release_shared_supervisor, shared_supervisor


def product_identity(config):
    return "product:" + (str(getattr(config, "instance_id", "") or "local"))


def _isolated_child_env(state_dir: Path) -> dict[str, str]:
    """无密钥的最小系统环境：保留 SystemRoot/PATH，用户与临时目录隔离到 state_dir 下。

    不能把字面 `{}` 交给 `Popen(env=...)`：Windows 子进程没有 SystemRoot/TEMP/APPDATA 时，
    自解压与临时文件会退回 cwd 或系统兜底路径，高负载下握手和 RPC 超时。
    """
    base = state_dir / "child-env"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "APPDATA": str(base / "appdata"),
        "LOCALAPPDATA": str(base / "localappdata"),
        "TEMP": str(base / "temp"),
        "TMP": str(base / "temp"),
        "USERPROFILE": str(base / "profile"),
        "HOME": str(base / "profile"),
        "XDG_CONFIG_HOME": str(base / "xdg-config"),
        "XDG_CACHE_HOME": str(base / "xdg-cache"),
        "XDG_DATA_HOME": str(base / "xdg-data"),
    }
    for key in ("SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT", "WINDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    for key in ("APPDATA", "LOCALAPPDATA", "TEMP", "USERPROFILE",
                "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    return env


def memory_lease(config, *, receipt_only=False):
    @contextmanager
    def acquire(task):
        from .harness_session import harness_root
        from .schedule_host_wiring import supervisor_options
        from .workspace_registry import entries_of, read_execution_document

        owner = task["host_owner"]
        root = Path(harness_root(config)).resolve(strict=True)
        db = root / "harness.sqlite3"
        if (owner["product_id"] != product_identity(config) or not same_path(owner["store_id"], str(root))
                or not db.is_file()):
            raise HarnessConnectError("scheduled memory store no longer matches")
        profile = owner["profile_id"]
        workspace_id = owner["workspace_id"]
        for attempt in range(2):
            try:
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as connection:
                    persisted = connection.execute("SELECT value FROM meta WHERE key='profile_id'").fetchone()
                break
            except sqlite3.Error as exc:
                if attempt == 1:
                    raise HarnessConnectError("scheduled memory store identity is unreadable") from exc
                time.sleep(0.05)
        if persisted != (profile,):
            raise HarnessConnectError("scheduled memory profile no longer matches")

        def workspace_path():
            for attempt in range(2):
                registered = [entry.canonical_path for entry in entries_of(read_execution_document(root))
                              if entry.workspace_id == workspace_id]
                if len(registered) == 1 and Path(registered[0]).is_dir():
                    return canonical_path(registered[0])
                if attempt == 0:
                    time.sleep(0.05)
            raise HarnessConnectError("scheduled memory workspace is unavailable")

        try:
            workspace = workspace_path()
        except HarnessConnectError:
            if not receipt_only:
                raise
            workspace = str(root)
        state_dir = root.parent / "supervisor"
        options = supervisor_options(config)
        pipe = HarnessSupervisor(state_dir, **options) if platform_facts.is_windows() else None
        shared = None
        lease = None
        params = dict(root=root, workspace=workspace, backend_id=owner["backend_id"],
                      extra_args=("--workspace-id", workspace_id), approval="deny")
        try:
            if pipe is not None:
                pipe_params = params | {"workspace": None, "extra_args": ()}
                lease = pipe.attach_control(profile, **pipe_params)
            if lease is None:
                shared = shared_supervisor(state_dir, **options)
                lease = shared.acquire_existing_control(profile, root=root, workspace=None,
                                                        backend_id=owner["backend_id"], extra_args=())
                if lease is None:
                    lease = shared.acquire(profile, transport="stdio", **(params | {
                        "extra_args": (*params["extra_args"], "--schedule-control-only"),
                        "env": _isolated_child_env(state_dir),
                    }))
            if not receipt_only and not same_path(workspace_path(), workspace):
                raise HarnessConnectError("scheduled memory workspace moved during acquisition")
            yield lease.client
        finally:
            if lease is not None:
                lease.close()
            if shared is not None:
                release_shared_supervisor(shared)
            if pipe is not None:
                pipe.close()

    return acquire
