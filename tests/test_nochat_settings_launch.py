# -*- coding: utf-8 -*-
"""no-chat 变体的设置进程（`pet --settings`）：必须开得起来，且给出可用界面。

**为什么必须有这条（2026-12-11 打包冒烟 P，真崩溃）**：no-chat 变体在三个构建脚本里
``--exclude-module pet.chat pet.assistant``，而当天设置进程那条链路上的两个模块在
**模块层** import 了 ``pet.assistant``（现改为用到时再取）：

- ``pet/agent_link/channel_dialog.py``（``from ..assistant import offthread``）
- ``pet/character_packs_page.py``（同一个 import）

于是 ``packaging/pet_entry_no_chat.py --settings`` 直接
``ModuleNotFoundError: No module named 'pet.assistant'``（当天的冻结 traceback，
链路按符号记：``--settings`` 分流 → ``pet/__main__.py::_run_settings`` →
``pet/__main__.py::_exec_settings`` → ``pet/modern_settings_dialog.py::ModernSettingsDialog.__init__``
→ 上面那两个模块的模块层 import）。
主窗冒烟是绿的——只检查"能不能起窗"看不见它；22,009 条测试也是绿的，因为**开发树里
``pet.assistant`` 永远可导入**。所以判据必须是真实形态：在子进程里把这两个包从
``meta_path`` 挡死，再走真正的入口函数。

做法照 ``tests/test_app_exit_order.py`` 的 ``find_spec`` 那一手（同一个 ``MetaPathFinder``
形状），但走的是**设置进程**这条路，而不是主窗退出：``_run_settings`` 是
``packaging/pet_entry_no_chat.py`` 唯一调用的那个函数，它内部构造
``ModernSettingsDialog`` 并把每个能力域装配起来——崩溃点就在装配里。

两条用例：no-chat 形态不崩且给出可用的降级界面；助手可用时行为一位不变（AI 设置页
照旧建出来、投递落点照旧能投）。**同步不猜时序**：探针挂在 ``QTimer.singleShot(0)``
上（``_exec_settings`` 先同步建窗、再进 ``app.exec()``，所以第一拍必然在窗建好之后），
没有 sleep。
"""
from __future__ import annotations

import importlib.abc
import json
import os
import site
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: no-chat 变体在构建脚本里被 ``--exclude-module`` 掉的两个包（与
#: ``scripts/dynamic_hidden_imports.EXCLUDED_IN_NO_CHAT`` 同一组前缀）。
BLOCKED_PACKAGES = ("pet.chat", "pet.assistant")


class _BlockedPackages(importlib.abc.MetaPathFinder):
    """把整包从模块表里挡死——与冻结产物里 ``--exclude-module`` 的可见后果一致。

    ``ModuleNotFoundError`` 必须带 ``name``：产品侧按 ``exc.name`` 精确比对
    ``pet.assistant`` 才降级，不带 name 的异常是"别的模块炸了"，测试不许替它圆场。
    """

    def __init__(self, prefixes: tuple[str, ...]) -> None:
        self._prefixes = prefixes

    def find_spec(self, fullname, path=None, target=None):
        for prefix in self._prefixes:
            if fullname == prefix or fullname.startswith(prefix + "."):
                raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


def _run(mode: str, tmp_path: Path) -> dict:
    """在**新鲜子进程**里跑一次真实入口，返回探针记下的界面事实。"""
    result = subprocess.run(
        [sys.executable, "-m", "tests.test_nochat_settings_launch", str(tmp_path), mode],
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            "PYTHONUTF8": "1",
            "APPDATA": str(tmp_path),
            "LOCALAPPDATA": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path),
            "PYTHONPATH": os.pathsep.join([str(ROOT), site.getusersitepackages()]),
        },
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180,
    )
    assert result.returncode == 0, (
        f"设置进程（mode={mode}）没起来，退出码 {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}")
    for line in result.stdout.splitlines():
        if line.startswith("PROBE "):
            return json.loads(line[len("PROBE "):])
    raise AssertionError(f"探针没有回报界面事实（mode={mode}）：\n{result.stdout}")


# ---------------------------------------------------------------- 子进程侧


def _exercise(root: Path, mode: str) -> int:
    if mode == "nochat":
        sys.meta_path.insert(0, _BlockedPackages(BLOCKED_PACKAGES))

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from pet import __main__ as entry
    from pet.config import Config

    app = QApplication([])
    config = Config(root)
    if mode == "full":
        # 盘上「下次启动」集合：设置进程按它冻结快照（`freeze_for_settings_process`），
        # chat 在集合里才会走 `include_ai=True` 那条分支。全新配置目录默认是纯核心集。
        config.set("feature_activation", {"version": 2, "enabled": ["chat", "assistant"]})
        assert config.save() is True, "临时配置写不进去"
    facts: dict = {"mode": mode}

    def _probe() -> None:
        """第一拍：`_exec_settings` 已经同步建好窗并 show 过了。

        异常要**当场记下来并退出事件循环**：槽里抛出去的异常 PySide 只打印一句，`exec()`
        会一直跑下去——那样它是个 180 秒超时，而不是一条红的用例。
        """
        try:
            _collect(app, facts, root)
        except BaseException:
            facts["error"] = traceback.format_exc()
        finally:
            print("PROBE " + json.dumps(facts, ensure_ascii=False))
            app.quit()

    # 同步建窗发生在 app.exec() 之前 ⇒ 第一拍必然在窗建好之后（不是猜时序）。
    QTimer.singleShot(0, _probe)
    code = entry._run_settings(config=config)
    return 0 if code == 0 else code


def _collect(app, facts: dict, root) -> None:
    """探针主体：把每一块界面的事实记进 ``facts``（断言在父进程那一侧）。"""
    from pet.agent_link.channel_dialog import DshChannelDialog, build_channel_row
    from pet.character_packs_page import _BatchDownloader, _Downloader
    from pet.pack_download import Pack, Part

    from pet import __main__ as entry
    from pet.modern_settings_dialog import ModernSettingsDialog

    facts["chat_available"] = entry._chat_available()
    facts["assistant_available"] = entry._assistant_available()

    dialogs = [w for w in app.topLevelWidgets() if isinstance(w, ModernSettingsDialog)]
    facts["dialogs"] = len(dialogs)
    if not dialogs:
        return
    settings = dialogs[0]
    facts["visible"] = bool(settings.isVisible())
    facts["ai_page"] = settings.ai_page is not None

    # ① 设置页那一行「外部对话」的宿主：装配没崩就已经证明了模块层 import 干净，
    #    打开弹窗再验一次"可用的降级界面"。
    row = build_channel_row(settings)
    facts["channel_row"] = type(row).__name__
    channel = DshChannelDialog(settings)
    facts["channel_port"] = channel._port is not None
    facts["channel_state"] = getattr(channel, "_stream_state", "")
    facts["channel_hint"] = channel.transcript_label.text()
    if channel._port is not None:
        # 助手可用时行为不变：投递口仍然能把一种结局投回 GUI 线程。
        facts["deliver_ok"] = bool(channel._port.port()(("state", "idle")))
        facts["delivered_state"] = getattr(channel, "_stream_state", "")
    channel.close()

    # ② 角色与素材页的分件下载器：它们在清单拉回来之后才构造，所以这一半是
    #    "窗开起来几秒后才崩"的形态，必须单独压一次（不拉网络，直接构造那两个控件）。
    part = Part(name="core", urls=("https://example.invalid/core.zip",), bytes=1024,
                sha256="0" * 64)
    pack = Pack(id="probe-pack", name="probe", variant="webm", version="9.9.9",
                canvas=(320, 320), pipeline="frames", format="zip", app_min="0.0.1",
                parts=(part,))
    target = root / "characters" / pack.id / pack.folder_name()
    batch = _BatchDownloader(pack, [part], target)
    facts["download_enabled"] = bool(batch.button().isEnabled())
    facts["download_hint"] = batch.button().toolTip() or batch.status().text()
    single = _Downloader(part, target)
    facts["part_download_enabled"] = bool(single.button().isEnabled())
    facts["part_download_hint"] = single.button().toolTip() or single.status().text()
    batch.deleteLater()
    single.deleteLater()


# ---------------------------------------------------------------- 用例


def test_settings_process_starts_when_the_assistant_is_not_in_the_build(tmp_path):
    """no-chat 形态：`--settings` 不崩，且每一块界面都给出可用的降级结果。

    红过的形状：`ModuleNotFoundError: No module named 'pet.assistant'`（冻结产物
    `--settings` 冒烟即崩，构建中止）。绿的条件不是"没抛异常"，而是：窗建出来了、
    AI 设置页按变体不建、外部对话那一行与弹窗都能打开（只是没有实时投影）、
    角色包下载器置灰并说明原因（手动安装不受影响）。
    """
    facts = _run("nochat", tmp_path)

    assert facts["chat_available"] is False
    assert facts["assistant_available"] is False
    assert facts["dialogs"] == 1, facts
    assert facts["visible"] is True, facts
    # 变体没有 chat：AI 设置页照既有分支不建（不是被这次改动影响的）
    assert facts["ai_page"] is False, facts

    # ① 外部对话：行照旧、弹窗能开；没有投递落点 → 不订阅，并如实说明
    assert facts["channel_row"] == "SettingRow", facts
    assert facts["channel_port"] is False, facts
    assert facts["channel_state"] == "no_projection", facts
    assert "实时投影不可用" in facts["channel_hint"], facts

    # ② 角色与素材：下载器照旧构造出来，按钮置灰并给出原因（不是点了没反应）
    assert facts["download_enabled"] is False, facts
    assert "不可用" in facts["download_hint"], facts
    assert facts["part_download_enabled"] is False, facts
    assert "不可用" in facts["part_download_hint"], facts


def test_settings_process_keeps_the_assistant_surfaces_when_available(tmp_path):
    """正向：助手在的时候一位不变——AI 设置页照旧建，投递落点照旧能投。"""
    facts = _run("full", tmp_path)

    assert facts["chat_available"] is True, facts
    assert facts["assistant_available"] is True, facts
    assert facts["dialogs"] == 1, facts
    assert facts["visible"] is True, facts
    assert facts["ai_page"] is True, facts

    assert facts["channel_port"] is True, facts
    assert facts["deliver_ok"] is True, facts
    assert facts["delivered_state"] == "idle", facts

    assert facts["download_enabled"] is True, facts
    assert facts["part_download_enabled"] is True, facts


if __name__ == "__main__":
    sys.exit(_exercise(Path(sys.argv[1]), sys.argv[2]))
