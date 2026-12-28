"""扩展重载与卸载的卫生（审计 AUD-14 / AUD-21 / AUD-22）。"""

from __future__ import annotations

import json
import sys
import types
import zipfile
from pathlib import Path

import pytest

from petcore.mods.feature import FeatureManager, import_entrypoint
from tests import petcore_mod_entries as mod_entries


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication

    instance = QApplication.instance()
    if instance is None:
        instance = QApplication([])
    return instance


def _write_mod(root: Path, owner: str = "demo.owner") -> Path:
    pack = root / owner
    (pack / "host").mkdir(parents=True)
    (pack / "mod.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "id": owner,
                "kind": "feature",
                "name": owner,
                "version": "1.0.0",
                "entrypoint": mod_entries.PACKAGE_CREATE_HOST,
            }
        ),
        encoding="utf-8",
    )
    return pack


def test_reimport_reads_new_submodule_code(tmp_path: Path) -> None:
    pack = _write_mod(tmp_path)
    (pack / "host" / "__init__.py").write_text(
        "from .runtime import VERSION\n\ndef create_host(ctx=None):\n    return VERSION\n",
        encoding="utf-8",
    )
    (pack / "host" / "runtime.py").write_text("VERSION = 'v1'\n", encoding="utf-8")
    assert import_entrypoint(pack, mod_entries.PACKAGE_CREATE_HOST, "demo.owner")() == "v1"

    # 换成不同长度的内容：同秒同长度的重写会命中 `.pyc` 的 mtime+size 校验。
    (pack / "host" / "runtime.py").write_text("VERSION = 'v2-updated'\n", encoding="utf-8")
    # 没有清 sys.modules 时这里仍是 v1——正是 AUD-14 的现场。
    assert import_entrypoint(pack, mod_entries.PACKAGE_CREATE_HOST, "demo.owner")() == "v1"

    from petcore.ui.app import CoreHost

    CoreHost._drop_modules_under(pack)  # noqa: SLF001 - 卸载/重载复用的清理入口
    assert import_entrypoint(pack, mod_entries.PACKAGE_CREATE_HOST, "demo.owner")() == "v2-updated"


def test_drop_modules_only_touches_the_given_tree(tmp_path: Path) -> None:
    from petcore.ui.app import CoreHost

    pack = tmp_path / "mods" / "demo"
    pack.mkdir(parents=True)
    inside = types.ModuleType("demo_inside")
    inside.__file__ = str(pack / "host" / "runtime.py")
    outside = types.ModuleType("demo_outside")
    outside.__file__ = str(tmp_path / "other" / "runtime.py")
    sys.modules["demo_inside"] = inside
    sys.modules["demo_outside"] = outside
    try:
        CoreHost._drop_modules_under(pack)  # noqa: SLF001
        assert "demo_inside" not in sys.modules
        assert "demo_outside" in sys.modules
    finally:
        sys.modules.pop("demo_inside", None)
        sys.modules.pop("demo_outside", None)


def test_system_exit_in_a_mod_becomes_a_diagnostic(tmp_path: Path) -> None:
    pack = _write_mod(tmp_path, "evil.exit")
    (pack / "host" / "__init__.py").write_text(
        "import sys\n\nsys.exit(3)\n", encoding="utf-8"
    )
    manager = FeatureManager(object())
    diagnostics = manager.load(
        pack=pack, owner="evil.exit", entrypoint=mod_entries.PACKAGE_CREATE_HOST, config={}
    )
    assert diagnostics and "SystemExit" in diagnostics[0]
    assert manager.features == {}


def test_keyboard_interrupt_still_propagates(tmp_path: Path) -> None:
    pack = _write_mod(tmp_path, "intr")
    (pack / "host" / "__init__.py").write_text(
        "raise KeyboardInterrupt()\n", encoding="utf-8"
    )
    manager = FeatureManager(object())
    with pytest.raises(KeyboardInterrupt):
        manager.load(pack=pack, owner="intr", entrypoint=mod_entries.PACKAGE_CREATE_HOST, config={})


def test_scheduler_cancel_owner_stops_timers(app) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent

    from petcore.ui.ports import QtScheduler

    scheduler = QtScheduler()
    bridge = scheduler._bridge  # noqa: SLF001
    fired: list[int] = []
    scheduler.call_every(10, lambda: fired.append(1), owner="demo")
    scheduler.call_every(10, lambda: fired.append(2), owner="other")
    QCoreApplication.sendPostedEvents(bridge, QEvent.Type.MetaCall)
    assert len(bridge._timers) == 2  # noqa: SLF001
    scheduler.cancel_owner("demo")
    QCoreApplication.sendPostedEvents(bridge, QEvent.Type.MetaCall)
    assert len(bridge._timers) == 1  # noqa: SLF001
    remaining = list(bridge._timers)  # noqa: SLF001
    scheduler.cancel(remaining[0])
    QCoreApplication.sendPostedEvents(bridge, QEvent.Type.MetaCall)
    assert not bridge._timers  # noqa: SLF001


def test_on_tick_returns_a_disposer(app) -> None:
    from petcore.ui.ports import InteractionAdapter

    adapter = InteractionAdapter(object())
    ticks: list[float] = []
    dispose = adapter.on_tick("demo", lambda dt: ticks.append(dt), 10)
    assert callable(dispose)
    dispose()
    app.processEvents()
    assert adapter._timers == {}  # noqa: SLF001
    assert not adapter._scheduler._bridge._timers  # noqa: SLF001


def test_zip_install_does_not_leave_a_trust_marker(tmp_path: Path) -> None:
    from petcore.mods.install import install

    root = tmp_path / "data"
    root.mkdir()
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr(
            "mod.json",
            json.dumps(
                {
                    "schema": 1,
                    "id": "demo.feature",
                    "kind": "feature",
                    "name": "demo",
                    "version": "1.0.0",
                    "entrypoint": mod_entries.PACKAGE_CREATE_HOST,
                }
            ),
        )
        handle.writestr("host/__init__.py", "def create_host(ctx=None):\n    return None\n")
        handle.writestr(".trusted", "")
    ok, message = install(archive, root)
    assert ok, message
    assert not (root / "mods" / "demo.feature" / ".trusted").exists()


def test_partial_start_reclaims_process_webhook_and_implicit_timers(app, tmp_path):
    from PySide6.QtCore import QEventLoop, QTimer

    from petcore.contracts.host import HostPorts
    from petcore.platform.worker import WorkerHost
    from petcore.ui.ports import CoreWebhookPort, QtScheduler, WorkerNoticePort

    pack = _write_mod(tmp_path)
    (pack / "factory.py").write_text(
        """import sys
from petcore.contracts.feature import FeatureDefinition
def create_host(ctx):
    class Runtime:
        def start(self):
            ctx.host.scheduler = ctx.ports.scheduler
            ctx.host.scheduler.call_later(0, lambda: ctx.host.events.append('old'))
            ctx.host.server = ctx.ports.webhook.start(
                ctx.owner, port=0, token='test', path='/probe', handler=lambda req: {})
            ctx.host.session = ctx.ports.worker.start(
                ctx.owner, [sys.executable, '-c', 'import sys; sys.stdin.readline()'])
            raise RuntimeError('partial')
        def stop(self):
            raise RuntimeError('broken teardown')
    return FeatureDefinition(owner=ctx.owner, runtime_factory=lambda _: Runtime())
""", encoding="utf-8")
    host = types.SimpleNamespace(events=[])
    workers, webhook, scheduler = WorkerHost(), CoreWebhookPort(), QtScheduler()
    ports = HostPorts(scheduler=scheduler, webhook=webhook,
                      worker=WorkerNoticePort(workers, lambda *_: None, scheduler))
    manager = FeatureManager(ports, host)
    try:
        assert manager.load(pack=pack, owner="demo", entrypoint=mod_entries.ROOT_FACTORY_CREATE_HOST) == [
            "demo: RuntimeError: partial"
        ]
        host.scheduler.call_later(0, lambda: host.events.append("late"))
        loop = QEventLoop()

        def replacement():
            host.events.append("new")
            loop.quit()

        scheduler.call_later(0, replacement, owner="demo")
        QTimer.singleShot(5000, loop, loop.quit)
        loop.exec()
        app.processEvents()
        assert host.events == ["new"]
        assert workers.get("demo") is None and not host.session.alive
        assert host.server._server is None
    finally:
        workers.shutdown_all(timeout=1)
        webhook.close()
