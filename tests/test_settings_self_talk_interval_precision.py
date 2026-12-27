# -*- coding: utf-8 -*-
"""两个「自说自话间隔」设置行的精度契约（D4 升级门实测缺陷）。

4.4 把 `self_talk_min_interval` / `self_talk_max_interval` 写成**浮点**（实测 4.4 运行时
写出的键类型就是 float）。4.5 的设置页用 0 位小数的 `QDoubleSpinBox` 承载它们：
`setValue(33.5)` 当场变成 34，`_write_config` 再把 `spin.value()` 写回磁盘——用户只是
"打开设置看一眼再关掉"，值就被改了。D4 的 4.4→4.5 升级门就是这样实测红的
（33.5→34.0、77.5→78.0）。

本文件钉四件事，全部在设置窗的公开 seam（真对话框 + 磁盘上的 `config-slot-0.json`）上
断言，每条都跑在干净子进程里（`tests/settings_interval_precision_driver.py`，
理由见该文件首段：`_write_config` 会预热点击音效，套件进程里碰真实音频设备是既有崩溃源）：

1. 旧浮点值经"打开 + 保存"不变；
2. 超过控件显示精度的历史值（33.25）在用户没动那一行时同样原样保留；
3. 默认整数值不变、显示也不因为修精度而多出 ".0"；
4. 用户真的动了控件，写下去的就是他选的值（"保留原值"不能吃掉编辑）。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DRIVER = REPO_ROOT / "tests" / "settings_interval_precision_driver.py"


def _run(tmp_path: Path, minimum: float, maximum: float, *,
         edit_min: float | None = None, edit_max: float | None = None) -> dict:
    argv = [sys.executable, str(DRIVER), str(tmp_path), repr(float(minimum)),
            repr(float(maximum))]
    if edit_min is not None:
        argv += ["--edit-min", repr(float(edit_min))]
    if edit_max is not None:
        argv += ["--edit-max", repr(float(edit_max))]
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300)
    marker = [line for line in (proc.stdout or "").splitlines() if line.startswith("RESULT ")]
    assert marker, (
        "驱动器没有给出结果：exit=%s stdout=%r stderr=%r"
        % (proc.returncode, proc.stdout, proc.stderr)
    )
    return json.loads(marker[0][len("RESULT "):])


def _persisted(result: dict) -> tuple[float, float]:
    return (float(result["persisted"]["min"]), float(result["persisted"]["max"]))


def test_legacy_float_intervals_survive_an_open_and_save(tmp_path):
    """4.4 的浮点间隔值：打开设置窗 + 保存，一个字节都不许变。"""
    result = _run(tmp_path, 33.5, 77.5)
    assert result["wrote"] is True, result
    assert _persisted(result) == (33.5, 77.5), (
        "打开设置窗并保存把 4.4 的浮点间隔改成了整数：%r" % (result,)
    )


def test_untouched_value_beyond_the_display_precision_is_preserved(tmp_path):
    """控件显示不了的历史精度（33.25）：没动那一行就写回原值，不许被四舍五入。"""
    result = _run(tmp_path, 33.25, 77.75)
    assert result["wrote"] is True, result
    assert _persisted(result) == (33.25, 77.75), result


def test_defaults_round_trip_without_gaining_decimals(tmp_path):
    """默认 20/60 秒：保存后仍是 20.0/60.0，且行里显示的是「20」不是「20.0」。"""
    result = _run(tmp_path, 20.0, 60.0)
    assert result["wrote"] is True, result
    assert _persisted(result) == (20.0, 60.0), result
    text = result["textAtOpen"]
    assert text["min"].strip().startswith("20"), text
    assert not text["min"].strip().startswith("20.0"), (
        "修精度不该让默认整数显示成 20.0：%r" % (text,)
    )
    assert not text["max"].strip().startswith("60.0"), text


def test_a_real_edit_is_written_back(tmp_path):
    """用户真的改了控件：写下去的就是他选的值（"保留原值"不能吃掉编辑）。"""
    result = _run(tmp_path, 33.5, 77.5, edit_min=45.0)
    assert result["wrote"] is True, result
    assert _persisted(result) == (45.0, 77.5), result


def test_the_two_rows_keep_their_order_when_only_one_is_edited(tmp_path):
    """只把最小值拖到最大值之上：写回仍按 min≤max 归一（既有行为不变）。"""
    result = _run(tmp_path, 33.5, 77.5, edit_min=90.0)
    assert result["wrote"] is True, result
    assert _persisted(result) == (77.5, 90.0), result
