from __future__ import annotations

import os
import site
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
from threading import Thread

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget

from pet.config import Config
from pet.scheduler.create_confirm import ScheduleConfirmDialog
from pet.scheduler.host_operations import HostContext, HostOperations
from pet.scheduler.store import SchedulerStore
from pet.services.scheduler import SchedulerAssembly
from tests.test_harness_client_support import child_env
from tests.test_scheduler_host_operations import _click, _create


@pytest.mark.parametrize("point", ["before-confirm", "before-publish", "before-response"])
def test_product_scheduler_crash_and_restart_at_confirmation_boundaries(tmp_path, point):
    project = Path(__file__).resolve().parents[1]
    base = tmp_path / "config"
    env = child_env(tmp_path) | {"QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(project),
                                 "PYTHONUSERBASE": site.getuserbase()}
    if binary := os.environ.get("PET_HARNESS_BIN"):
        env["PET_HARNESS_BIN"] = binary
    command = [sys.executable, "-u", "-m", "tests.test_scheduler_host_crash", str(base)]
    with subprocess.Popen([*command, point], cwd=project, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as product:
        arrived = Queue()
        reader = Thread(target=lambda: arrived.put(product.stdout.readline()), daemon=True)
        reader.start()
        try:
            checkpoint = arrived.get(timeout=25).strip()
            assert checkpoint == f"checkpoint:{point}", (checkpoint, product.poll())
            product.kill()
        finally:
            if product.poll() is None:
                product.kill()
            exit_code = product.wait(timeout=10)
            reader.join(timeout=10)
        assert exit_code != 0
        print(f"CRASH {point} pid={product.pid} exit={exit_code}")
    restart = subprocess.run([*command, "verify"], cwd=project, env=env, capture_output=True, text=True,
                             timeout=25, check=False)
    assert restart.returncode == 0, (restart.stdout, restart.stderr)
    expected = "created 1 True" if point == "before-response" else "outcome_unknown 0 False"
    assert restart.stdout.strip() == expected
    print(f"RESTART {point} {restart.stdout.strip()}")


def _child(base, point):
    qt = QApplication([])
    qt.setQuitOnLastWindowClosed(False)
    window = QWidget()
    window.show()
    assembly = SchedulerAssembly()
    assembly.config = Config(base=base)
    assembly.win = window
    assembly.assemble_scheduler()
    ops = HostOperations.for_app(assembly)
    disk = SchedulerStore(assembly.config.dir)
    ctx = HostContext("fish", "profile:local", "backend:local", "product:local", "store:local",
                      "workspace:local", "session:local", "branch:main", "turn:one", "operation:one",
                      datetime.now(timezone.utc) + timedelta(minutes=2))

    def barrier():
        print(f"checkpoint:{point}", flush=True)
        sys.stdin.read(1)
        qt.exit(95)

    if point == "verify":
        request = ops.verify(ctx, "create", _create())

        def verified(future):
            result = future.result()
            tasks = disk.load_tasks().value
            print(result.status, len(tasks), bool(tasks and tasks[0]["task_id"] == result.task_id))
            qt.exit(0)

        request.add_done_callback(verified)
    else:
        original = SchedulerStore.commit_create

        def commit(store, *args, **kwargs):
            if point == "before-publish":
                barrier()
                return False
            result = original(store, *args, **kwargs)
            if point == "before-response" and result:
                barrier()
            return result

        SchedulerStore.commit_create = commit
        ops.submit(ctx, "create", _create())
        card_watch = QTimer()

        def at_card():
            card = QApplication.activeModalWidget()
            if not isinstance(card, ScheduleConfirmDialog):
                return
            card_watch.stop()
            if point == "before-confirm":
                barrier()
            else:
                _click(card)

        card_watch.timeout.connect(at_card)
        card_watch.start(0)
    QTimer.singleShot(15000, lambda: qt.exit(96))
    return qt.exec()


if __name__ == "__main__":
    sys.exit(_child(Path(sys.argv[1]), sys.argv[2]))
