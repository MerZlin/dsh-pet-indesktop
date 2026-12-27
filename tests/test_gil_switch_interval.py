# -*- coding: utf-8 -*-
"""D3.1f 回归：进程级 GIL 切换间隔（``PET_GIL_SWITCH_MS``）。

实机依据（``evidence/45/d31d-tail-fix.md`` §7.5）：8 只宠稳态帧间隔 p95 停在
17.9±0.4ms（门槛 18ms），因为默认 5ms 的 GIL 切换间隔让 GUI 线程的 16ms 拍要等
解码线程交出锁。尺子侧 ``R3_SWITCH_INTERVAL=0.001`` 三轮 p95 16.99/17.61/17.13、
p99 三轮全过；本批把同一件事落成产品默认（``pet/app.py`` 的 ``main()`` 第一行）。

本文件钉住四条纪律：
1. 默认值 = 1ms；``PET_GIL_SWITCH_MS=0`` 关闭（A/B 的"改动前"口径）；
2. 值域夹取 + 非法值回落默认（配置错误绝不阻止启动）；
3. ``main()`` 的**第一条可执行语句**就是设定调用（早于 QApplication/任何工作线程）；
4. 设定是幂等的、可重复调用，且失败不抛（只在 debug 里留痕）。
"""
from __future__ import annotations

import ast
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pet import app as app_mod
from pet import gil_switch

REPO = Path(__file__).resolve().parents[1]
TESTS = REPO / "tests"


@pytest.fixture(autouse=True)
def _restore_switch_interval():
    """用例改过全局切换间隔后必须还原，避免污染同进程的后续用例。"""
    before = sys.getswitchinterval()
    yield
    sys.setswitchinterval(before)


def test_default_is_one_millisecond(monkeypatch):
    monkeypatch.delenv("PET_GIL_SWITCH_MS", raising=False)
    assert gil_switch.DEFAULT_SWITCH_INTERVAL_SECS == 0.001
    assert gil_switch.switch_interval_secs() == 0.001


def test_env_zero_disables_and_values_are_clamped(monkeypatch):
    monkeypatch.setenv("PET_GIL_SWITCH_MS", "0")
    assert gil_switch.switch_interval_secs() is None       # 关闭 = 用解释器默认

    monkeypatch.setenv("PET_GIL_SWITCH_MS", "3")
    assert gil_switch.switch_interval_secs() == 0.003

    monkeypatch.setenv("PET_GIL_SWITCH_MS", "0.01")     # 低于下界 → 夹到 1e-4
    assert gil_switch.switch_interval_secs() == 1e-4

    monkeypatch.setenv("PET_GIL_SWITCH_MS", "1e9")      # 高于上界 → 夹到 0.05
    assert gil_switch.switch_interval_secs() == 0.05

    monkeypatch.setenv("PET_GIL_SWITCH_MS", "abc")      # 非法 → 默认值
    assert gil_switch.switch_interval_secs() == gil_switch.DEFAULT_SWITCH_INTERVAL_SECS


def test_apply_really_sets_the_interpreter_value(monkeypatch):
    monkeypatch.delenv("PET_GIL_SWITCH_MS", raising=False)
    sys.setswitchinterval(0.005)
    gil_switch.apply_gil_switch_interval()
    assert sys.getswitchinterval() == 0.001
    gil_switch.apply_gil_switch_interval()                # 幂等：再调不抛、值不变
    assert sys.getswitchinterval() == 0.001


def test_apply_is_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("PET_GIL_SWITCH_MS", "0")
    sys.setswitchinterval(0.005)
    gil_switch.apply_gil_switch_interval()
    assert sys.getswitchinterval() == 0.005             # 关闭时绝不改


def test_apply_swallows_interpreter_errors(monkeypatch):
    """解释器拒绝该值时只留 debug 日志，绝不把异常抛出启动路径。

    这里替换 ``app_mod.sys`` 本身（而不是真 ``sys.setswitchinterval``），
    否则用例收尾要把全局值还原时反而被假实现挡住。
    """
    from types import SimpleNamespace

    monkeypatch.delenv("PET_GIL_SWITCH_MS", raising=False)

    def boom(_seconds):
        raise ValueError("bad interval")

    fake = SimpleNamespace(getswitchinterval=lambda: 0.005, setswitchinterval=boom)
    monkeypatch.setattr(gil_switch, "sys", fake)
    gil_switch.apply_gil_switch_interval()                # 绝不抛：启动不能因此失败


def test_main_applies_it_as_the_first_statement():
    """``main()`` 第一条可执行语句必须是设定调用（早于 QApplication/工作线程）。

    用 AST 判而不是文本 grep：注释/文档字符串怎么改都不影响这条纪律，
    但只要有人把这一行挪到 ``QApplication(...)`` 之后，本用例立刻红。
    """
    source = inspect.getsource(app_mod.main)
    module = ast.parse(source.lstrip())
    func = module.body[0]
    assert isinstance(func, ast.FunctionDef)
    first = func.body[0]
    assert isinstance(first, ast.Expr), f"第一条语句不是表达式：{ast.dump(first)[:80]}"
    call = first.value
    assert isinstance(call, ast.Call)
    assert isinstance(call.func, ast.Name)
    assert call.func.id == "apply_gil_switch_interval"


def test_module_import_has_no_side_effect():
    """import ``pet.gil_switch``（以及 ``pet.app``）不得改全局切换间隔。

    设置进程与测试都会 import 这两个模块：import 期若有副作用，A/B 开关就失效了，
    还会把测试进程的调度节奏改掉。

    必须在**独立解释器**里验，不能同进程 ``importlib.reload``：重载会把
    ``pet.app.PetInstance``/``AppShell`` 换成新的类对象，而别的测试模块在收集期
    已经 ``from pet.app import ...`` 拿到了旧类；此后
    ``monkeypatch.setattr(app_mod.PetInstance, ...)`` 打在实例所属类之外的新类上，
    实例照旧走真产品代码（D4G 归因：本用例曾是整跑里 ``test_overlay_app_hosts``
    2 条 + ``test_single_process_spawn`` 2 条失败的唯一污染源）。子进程跑的是真正
    的 import，比 reload 更强，且零污染。
    """
    probe = (
        "import sys; "
        "sys.setswitchinterval(0.005); "
        "import pet.app; "
        "print('PROBE', sys.getswitchinterval())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    marks = [ln for ln in proc.stdout.splitlines() if ln.startswith("PROBE ")]
    assert len(marks) == 1, f"子进程没有给出唯一读数：{proc.stdout!r} / {proc.stderr!r}"
    assert marks[0].split()[1] == "0.005", "import pet.app 改掉了全局切换间隔"


def test_no_test_reloads_pet_app_in_process():
    """``tests/`` 里禁止同进程重载 ``pet.app``：那会换掉别人握着的类对象。

    ``from pet.app import AppShell, PetInstance`` 在收集期只绑定一次；重载后
    ``pet.app`` 的同名属性指向新类，类级 ``monkeypatch.setattr`` 从此打不中实例，
    用例会以"产品代码真的跑了一遍"的形态红（判据与处置见上一条用例的说明）。
    要验 import 副作用，就开子进程。
    """
    offenders = []
    for path in sorted(TESTS.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name != "reload":
                continue
            arg = node.args[0]
            target = getattr(arg, "id", None) or getattr(arg, "attr", None)
            if target in {"app_mod", "pet_app", "app"}:
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], f"tests/ 里不许同进程重载 pet.app：{offenders}"



def test_no_other_place_sets_the_switch_interval():
    """全仓只允许 ``pet/app.py`` 这一处设定（单点纪律，别处出现即红）。"""
    root = Path(app_mod.__file__).resolve().parent
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "gil_switch.py" and path.parent.name == "pet":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "setswitchinterval" in text:
            offenders.append(str(path.relative_to(root)))
    assert offenders == [], f"GIL 切换间隔只能在 pet/gil_switch.py 设定，发现：{offenders}"
