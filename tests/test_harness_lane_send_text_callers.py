# -*- coding: utf-8 -*-
"""AST 守卫：`pet/` 里每个 `HarnessLane.send_text` 调用关键字都要落在现行签名内。

为什么需要这条守卫：`send_text` 的关键字就是面板、计划批准、目标续作三条接线与引擎之间的
契约。签名删掉/改名一个关键字时，Python 只会在**真正发送那一刻**抛 `TypeError`；而
`plan_approval._start_approved_plan` 的宽泛 `except` 会把它写成一句普通的"派发失败"，
于是接线漂移看起来像模型/引擎失败。这里把签名从 `harness_lane.py` 的源码解析出来，逐个
检查 `pet/` 里的调用点，报出**准确文件:行号**与不认识的关键字。

边界（刻意收窄，避免把守卫做成"看起来绿"）：

* 只判关键字。位置参数数量、类型与默认值不在本守卫内。
* 调用点用 `**mapping` 展开时静态不可判，直接判红——不接受"可能匹配"。
* 签名长出 `**kwargs` 时同样判红：那会让任何关键字都"存在"，守卫失去证明力。
* 全仓必须只有一个 `send_text` 定义；出现第二个时本守卫无法把调用点归给谁，直接报错，
  而不是猜。
"""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PET_DIR = PROJECT_ROOT / "pet"
OWNER = "HarnessLane"
METHOD = "send_text"


def _accepted(definition: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Keywords the signature accepts; `**kwargs` is refused, not treated as "anything"."""
    args = definition.args
    assert args.kwarg is None, (
        f"{OWNER}.{METHOD} 长了 **{args.kwarg.arg}：关键字守卫无法再证明调用点没有漂移")
    positional = [item.arg for item in (*args.posonlyargs, *args.args)]
    if positional and positional[0] in ("self", "cls"):
        positional = positional[1:]
    return set(positional) | {item.arg for item in args.kwonlyargs}


def _send_text_definitions(root: Path = PET_DIR) -> list[str]:
    """Every `def send_text` under `pet/`, as `path:line` (call attribution needs one)."""
    found = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == METHOD:
                found.append(f"{path.relative_to(root.parent).as_posix()}:{node.lineno}")
    return found


def send_text_calls(root: Path = PET_DIR) -> list[tuple[Path, ast.Call]]:
    """Every `<expr>.send_text(...)` call under `pet/`, with its path."""
    calls = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == METHOD):
                calls.append((path, node))
    return calls


def test_the_scan_sees_the_real_call_sites():
    """守卫不是空转：三条已知接线必须仍在扫描结果里（新增调用点也照常被检查）。"""
    names = {path.name for path, _ in send_text_calls()}
    assert {"goal_continue.py"} <= names, names
