# -*- coding: utf-8 -*-
"""模块级 assert 的编译行为与节日 id 完整性校验。

``python -O`` / ``PYTHONOPTIMIZE=1`` 会把模块级 ``assert`` 整句删除；节日 id
重复会让后一个节日在 ``FESTIVALS_BY_ID`` 里被静默覆盖，因此校验必须用显式异常。
本文件用真 ``-O`` 子进程验证该异常，并用 AST 静态门钉住相关模块不得出现模块级 assert。
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WAIT = 60.0

#: 子进程探针前缀：显式口径的自检（**不能**用 assert——-O 下它自己就被删了）。
_PREFIX = """import sys
if sys.flags.optimize != 1:
    print('OPT-OFF', sys.flags.optimize)
    sys.exit(2)
sys.path.insert(0, {root!r})
"""

_FESTIVAL_PROBE = """
import pet.festival.data as fd
try:
    fd._index_festivals(fd.FESTIVALS + (fd.FESTIVALS[0],))
except ValueError as exc:
    print('RAISED', exc)
else:
    print('NO-RAISE')
"""


def _run_optimized(probe: str) -> str:
    """在 ``python -O`` 子进程里跑探针，返回 stdout。"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-O", "-c", _PREFIX.format(root=str(ROOT)) + probe],
        capture_output=True, text=True, timeout=WAIT, env=env,
    )
    assert proc.returncode == 0, \
        f"探针异常退出 {proc.returncode}（2 = -O 未生效）: {proc.stderr[:800]}"
    return proc.stdout


# ---------------------------------------------------------------- festival_data
def test_festival_id_guard_survives_optimize():
    """-O 下节日 id 重复必须照样抛异常（旧实现：assert 被整句删除）。"""
    stdout = _run_optimized(_FESTIVAL_PROBE)
    assert "RAISED" in stdout, f"-O 下节日 id 唯一性校验消失：{stdout!r}"
    assert "重复" in stdout, f"异常必须指出重复原因：{stdout!r}"


def test_festival_index_keeps_every_entry_when_ids_are_unique():
    """正例：全量节日表建索引后条数不变（校验不得把正常数据判成重复）。"""
    import pet.festival.data as fd

    index = fd._index_festivals(fd.FESTIVALS)
    assert len(index) == len(fd.FESTIVALS)
    assert index is not fd.FESTIVALS_BY_ID
    assert set(fd.FESTIVALS_BY_ID) == set(index)


# ------------------------------------------------------------------ 静态门
@pytest.mark.parametrize("rel_path", ["pet/catalog.py", "pet/festival/data.py"])
def test_no_module_level_assert_remains(rel_path):
    """这两个模块不得再出现模块级 assert——`-O` 会把它整句删除。"""
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))
    offenders = [node.lineno for node in tree.body if isinstance(node, ast.Assert)]
    assert offenders == [], f"{rel_path} 仍有模块级 assert（-O 下静默消失）：行 {offenders}"
