# -*- coding: utf-8 -*-
"""no-chat 打包变体下的定时任务确认面（缺陷 B：模块级 `import ..chat.exec_confirm`）。

产品缺陷：`pet/scheduler/create_confirm.py` 在**模块顶层**从 `..chat.exec_confirm` 拿
`widget_parent` / `_GuardedButton` / `sanitize_display`。no-chat 变体
（PyInstaller `--exclude-module pet.chat`）里 `pet.chat` 根本不存在，于是
`runtime.build_service()` 里那次 `from .create_confirm import QtScheduleConfirm` 抛
`ModuleNotFoundError`，被 `except` 吞成 `confirmer = None`——定时任务的创建/取消**永远**
返回 `no_surface`（用户看到的是"没有可显示的窗口，跳过了"）。测试环境里 `pet.chat` 齐全，
所以这条只在打包变体上出现，属于**打包专属回归**。

本文件钉住三条：

1. `pet.chat` 不可导入时，`pet.scheduler.create_confirm` 仍能导入，并在 `QObject` /
   `QWidget` 父窗下把卡建出来；
2. 同一进程里 `runtime.build_service()` 的确认面**真的装配成功**（不是 `None`）；
3. chat 变体现有行为不变：`exec_confirm` 继续 re-export 旧名，且与
   `pet.confirm_ui` 是**同一份实现**（"这扇门拦了、那扇门忘了"的反面）。

第 1、2 条跑在子进程里（`sys.meta_path` 屏蔽 `pet.chat`）：同进程改 `sys.modules`
会影响其它用例，而 "这个包不存在" 只能在导入期模拟一次。
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from pet import confirm_ui
from pet.chat import exec_confirm
from pet.scheduler import create_confirm

ROOT = Path(__file__).resolve().parents[1]

#: 子进程脚本：屏蔽 `pet.chat`，然后走产品真实的两条装配路径。
_NO_CHAT_SCRIPT = textwrap.dedent(
    '''
    import os
    import sys

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


    class _NoChatBuild:
        """模拟 --exclude-module pet.chat：这个包在产物里根本不存在。"""

        def find_spec(self, name, path=None, target=None):
            if name == "pet.chat" or name.startswith("pet.chat."):
                raise ImportError("no-chat build: %s is excluded" % name)
            return None


    sys.meta_path.insert(0, _NoChatBuild())

    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import QApplication, QWidget

    app = QApplication.instance() or QApplication([])

    # ---- 1. 模块能导入，卡能建出来（QWidget 父窗 / QObject 父窗各一次）
    from pet.scheduler import create_confirm

    card = {
        "title": "开会",
        "human_schedule": "一次性：周五 12:10",
        "next": [],
        "action": "提醒：该开会了",
        "tier": "纯提醒",
        "absent_policy": "暂存",
        "timeout_s": 40,
    }
    parent = QWidget()
    dialog = create_confirm.ScheduleConfirmDialog(card, parent=parent)
    assert dialog.windowTitle() == "创建定时任务", dialog.windowTitle()
    assert "开会" in dialog.body.toPlainText()
    assert dialog.parent() is parent
    dialog.close()

    loose = create_confirm.ScheduleConfirmDialog(
        card, parent=create_confirm.widget_parent(QObject())
    )
    assert loose.parent() is None, "QObject 父窗要被归一成无父窗，而不是构造期 TypeError"
    loose.close()

    # ---- 2. 装配路径：确认面必须是真对象（confirmer=None 时创建永远 no_surface）
    from pet.scheduler import runtime

    class _Config:
        instance_id = ""

        def __init__(self, directory):
            self.dir = directory

        def get(self, key, default=None):
            return default

        def chat_settings(self):
            return None

    class _App:
        win = None

        def __init__(self, directory):
            self.config = _Config(directory)

    service = runtime.build_service(_App(sys.argv[1]))
    assert service is not None, "调度器服务没建出来"
    assert getattr(service, "_confirmed_by", None) is not None, (
        "确认面装配失败（confirmer=None → 创建/取消永远 no_surface）"
    )

    leaked = sorted(
        name for name in sys.modules
        if name == "pet.chat" or name.startswith("pet.chat.")
    )
    assert not leaked, leaked
    print("NO_CHAT_OK")
    '''
)


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_scheduler_confirm_surface_works_without_pet_chat(tmp_path):
    """`pet.chat` 被排除的产物里，定时任务确认面必须照样能导入、建卡、装配。"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", _NO_CHAT_SCRIPT, str(tmp_path)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, (
        "no-chat 变体下定时任务确认面不可用（缺陷 B 回潮）\n"
        f"---- stdout ----\n{completed.stdout}\n---- stderr ----\n{completed.stderr}"
    )
    assert "NO_CHAT_OK" in completed.stdout


def test_create_confirm_has_no_top_level_chat_import():
    """静态守卫：`create_confirm.py` 顶层不许 import `pet.chat*`（函数内延迟 import 合法）。"""
    offenders = []
    source = (ROOT / "pet" / "scheduler" / "create_confirm.py").read_text(encoding="utf-8")
    for lineno, line in enumerate(source.splitlines(), 1):
        if line[:1].isspace():
            continue  # 只看模块顶层（无缩进）import
        stripped = line.strip()
        if stripped.startswith(("from ..chat", "from pet.chat", "import pet.chat")):
            offenders.append(f"create_confirm.py:{lineno}: {stripped}")
    assert not offenders, (
        "create_confirm.py 顶层 import pet.chat 回潮：no-chat 打包变体里定时任务的"
        "创建/取消会永远 no_surface。确认面的通用 UI 依赖放 pet/confirm_ui.py。\n"
        + "\n".join(offenders)
    )


def test_confirm_ui_is_the_single_implementation(qt_app):
    """chat 变体不变：`exec_confirm` 仍 re-export 旧名，且与确认面共用同一份实现。"""
    assert exec_confirm.widget_parent is confirm_ui.widget_parent
    assert exec_confirm.sanitize_display is confirm_ui.sanitize_display
    assert exec_confirm._GuardedButton is confirm_ui._GuardedButton  # noqa: SLF001
    assert create_confirm.widget_parent is confirm_ui.widget_parent
    # 行为也照旧：双向控制符剥掉、换行统一；程序化 click 不算真实按下。
    assert exec_confirm.sanitize_display("a\u202eb\nc") == "ab\nc"
    assert confirm_ui.sanitize_display("\x01x") == "\\x01x"
    assert create_confirm.sanitize_display("a\x07b") == "a\\x07b"
    button = confirm_ui._GuardedButton("创建")  # noqa: SLF001
    assert button.had_real_press is False
    button.deleteLater()
