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
LANE_PATH = PET_DIR / "assistant" / "harness_lane.py"
OWNER = "HarnessLane"
METHOD = "send_text"


def _definition(path: Path = LANE_PATH) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """The one `HarnessLane.send_text` definition in the product source."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    owners = [
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == OWNER
    ]
    assert len(owners) == 1, f"{path} 里应恰有一个 class {OWNER}，实际 {len(owners)} 个"
    methods = [
        node for node in owners[0].body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == METHOD
    ]
    assert len(methods) == 1, (
        f"{path} 的 {OWNER} 里应恰有一个 {METHOD} 方法，实际 {len(methods)} 个")
    return methods[0]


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


def keyword_problems(root: Path = PET_DIR, lane: Path = LANE_PATH) -> list[str]:
    """Human-readable drift, one line per offending keyword, with `path:line`."""
    definitions = _send_text_definitions(root)
    assert len(definitions) == 1, (
        f"pet/ 里应恰有一个 {METHOD} 定义，实际 {len(definitions)} 个：{definitions}；"
        "守卫无法把调用点归给唯一的 HarnessLane，请先收口定义")
    accepted = _accepted(_definition(lane))
    problems = []
    for path, call in send_text_calls(root):
        where = f"{path.relative_to(root.parent).as_posix()}:{call.lineno}"
        for keyword in call.keywords:
            if keyword.arg is None:
                problems.append(
                    f"{where}: {METHOD} 调用用 ** 展开关键字，静态无法核对；"
                    f"签名接受 {sorted(accepted)}")
                continue
            if keyword.arg not in accepted:
                problems.append(
                    f"{where}: {METHOD} 收到未声明关键字 {keyword.arg!r}；"
                    f"签名接受 {sorted(accepted)}")
    return problems


def test_every_send_text_call_uses_a_keyword_the_signature_accepts():
    problems = keyword_problems()
    assert not problems, "HarnessLane.send_text 调用与现行签名不一致：\n" + "\n".join(problems)


def test_the_scan_sees_the_real_call_sites():
    """守卫不是空转：三条已知接线必须仍在扫描结果里（新增调用点也照常被检查）。"""
    names = {path.name for path, _ in send_text_calls()}
    assert {"panel.py", "plan_approval.py", "goal_continue.py"} <= names, names


def test_a_renamed_keyword_is_reported_at_its_call_site(tmp_path):
    pet = tmp_path / "pet"
    (pet / "assistant").mkdir(parents=True)
    (pet / "assistant/harness_lane.py").write_text(
        "class HarnessLane:\n"
        "    def send_text(self, text: str, *, display_text: str = \"\") -> bool:\n"
        "        return True\n",
        encoding="utf-8")
    (pet / "assistant/caller.py").write_text(
        "def go(lane, snapshot):\n"
        "    return lane.send_text(\"继续\", display_text=\"继续\", approved_plan=snapshot)\n",
        encoding="utf-8")
    problems = keyword_problems(pet, pet / "assistant/harness_lane.py")
    assert len(problems) == 1, problems
    # 引用的是上面 tmp_path 造出来的合成调用点，不是仓库里的文件。
    assert "pet/assistant/caller.py:2" in problems[0]  # citation-exempt
    assert "approved_plan" in problems[0]


def test_unknown_keywords_and_kwargs_calls_are_both_refused(tmp_path):
    pet = tmp_path / "pet"
    (pet / "assistant").mkdir(parents=True)
    lane = pet / "assistant/harness_lane.py"
    lane.write_text(
        "class HarnessLane:\n"
        "    def send_text(self, text: str, *, display_text: str = \"\") -> bool:\n"
        "        return True\n",
        encoding="utf-8")
    (pet / "assistant/good.py").write_text(
        "def go(lane):\n"
        "    lane.send_text(\"x\", display_text=\"y\")\n"
        "    lane.send_text(\"x\")\n",
        encoding="utf-8")
    assert keyword_problems(pet, lane) == []
    (pet / "assistant/bad.py").write_text(
        "def go(lane, options):\n"
        "    lane.send_text(\"x\", **options)\n",
        encoding="utf-8")
    problems = keyword_problems(pet, lane)
    assert len(problems) == 1 and "**" in problems[0], problems


def test_a_second_send_text_definition_is_refused_rather_than_attributed(tmp_path):
    pet = tmp_path / "pet"
    (pet / "assistant").mkdir(parents=True)
    lane = pet / "assistant/harness_lane.py"
    lane.write_text(
        "class HarnessLane:\n"
        "    def send_text(self, text: str) -> bool:\n"
        "        return True\n",
        encoding="utf-8")
    (pet / "other.py").write_text(
        "class Other:\n"
        "    def send_text(self, text: str, *, mode: str = \"\") -> bool:\n"
        "        return True\n",
        encoding="utf-8")
    try:
        keyword_problems(pet, lane)
    except AssertionError as error:
        assert "恰有一个" in str(error) and "other.py" in str(error)
    else:  # pragma: no cover - the guard must not silently pick one definition
        raise AssertionError("第二个 send_text 定义没有被拒绝")
