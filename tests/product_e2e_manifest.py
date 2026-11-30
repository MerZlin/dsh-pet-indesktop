# -*- coding: utf-8 -*-
"""产品流程清单：哪些测试文件真的跑过面板/真 stdio，以及它们的用例名。

**要解决的问题**（dim 上游 `docs/architecture/tui-e2e.md` 那一层的对应物）：真面板与真
stdio 的用例散在 `tests/` 的 862 个文件里，我们**说不清"哪些产品行为有 e2e、哪些只靠
单测"**。没有清单，就没有人能回答"这个功能到底被真环境验过没有"，而每次回答都要重新
grep 一遍——那种答案不能进交付记录。

**做法是自动扫描 + 基线 + 守卫**，不是人工列举（列举会腐化，而且 682 个用例列不全）：

* **扫描**：一个 `tests/test_*.py` 只要真的构造过 `AssistantPanel(` 或 `_panel(`（真 Qt 面板）或真的
  接过 `HarnessClient(` / 设过 `PET_HARNESS_BIN`（真 stdio 子进程），就算"真 e2e 文件"。
  判据只看源码里的构造与接线，不看文件名——文件名是愿望，构造是实现。
* **基线**：扫描结果存进 `product_e2e_baseline.json`，逐文件、逐用例。
* **守卫**：`test_product_e2e_manifest.py` 比对"当前扫描"与"基线"，任何差异都红，并指出
  是哪个文件的哪个用例。想让差异合法，就得显式重算基线并 review 那份 diff——这一步就是
  上游的"数量守卫"，只是粒度到了用例名。

**这不是"全部 e2e"的清单**，而是"真环境用例"的清单：一个用例即使逻辑很关键，只要它
没有真的构造面板或真的起过子进程，它就不在这里——那正是本清单的用处，它把"验过"和
"只跑过逻辑"分开了。

更新基线（改动后必须 review diff 再提交）::

    python -B -m tests.product_e2e_manifest --update
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
BASELINE_PATH = TESTS_DIR / "product_e2e_baseline.json"

#: 真 Qt 面板：构造了它，才有"用户看到的东西"可断言。
PANEL_MARKERS = ("AssistantPanel(", "_panel(", "AiSettingsWindow(")
#: 真 stdio：接了客户端或直接指定二进制，才有"真进程"可断言。
STDIO_MARKERS = ("HarnessClient(", "PET_HARNESS_BIN", "harness_client.Client(")

#: 清单机制自身。它引用上面那些标记**只是为了自检判据**（见
#: `test_the_detection_rule_still_sees_both_kinds`），并没有真的构造面板或起过子进程。
#: 不排除它就会把守卫自己算成一条 e2e 覆盖——那正是"用字符串判据冒充覆盖面"的现成反例，
#: 所以这里显式排除而不是把判据放宽（放宽会让真正的纯逻辑用例也混进来）。
SELF_FILE = "test_product_e2e_manifest.py"


def _test_functions(source: str) -> list[str]:
    """模块里所有顶层 `def test_*`，按出现顺序。"""
    names: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:  # pragma: no cover - 语法坏掉由别的测试抓
        return names
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            names.append(node.name)
    return names


def is_real_e2e(source: str) -> bool:
    """这段源码是否真的构造过面板、或真的接过 stdio 客户端。

    抽成函数是为了让守卫能自检：判据被改窄（比如把一个标记写成不存在的字符串）时，
    "扫描结果与基线一致"依然会绿，只有对判据本身做正反例才抓得住。
    """
    if any(marker in source for marker in PANEL_MARKERS):
        return True
    return any(marker in source for marker in STDIO_MARKERS)


def scan() -> dict[str, list[str]]:
    """`{文件名: [用例名...]}`，只含真有面板或真 stdio 的文件。"""
    found: dict[str, list[str]] = {}
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.name == SELF_FILE:
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover
            continue
        if not is_real_e2e(source):
            continue
        names = _test_functions(source)
        if names:
            found[path.name] = names
    return found


def load_baseline() -> dict[str, list[str]]:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def write_baseline(manifest: dict[str, list[str]]) -> None:
    BASELINE_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def differences(
    current: dict[str, list[str]], baseline: dict[str, list[str]]
) -> list[str]:
    """人类可读的差异行；空列表表示一致。"""
    out: list[str] = []
    for name in sorted(set(current) - set(baseline)):
        out.append(f"+ 新文件（未登记）：{name}（{len(current[name])} 个用例）")
    for name in sorted(set(baseline) - set(current)):
        out.append(f"- 文件不再有真环境用例：{name}")
    for name in sorted(set(current) & set(baseline)):
        added = [item for item in current[name] if item not in baseline[name]]
        removed = [item for item in baseline[name] if item not in current[name]]
        for item in added:
            out.append(f"+ {name}::{item}")
        for item in removed:
            out.append(f"- {name}::{item}")
    return out


def main(argv: list[str]) -> int:
    manifest = scan()
    total = sum(len(names) for names in manifest.values())
    if "--update" in argv:
        write_baseline(manifest)
        print(f"基线已更新：{len(manifest)} 个文件 / {total} 个用例")
        return 0
    if BASELINE_PATH.is_file():
        diff = differences(manifest, load_baseline())
        if diff:
            print("与基线不一致：")
            print("\n".join(diff))
            return 1
    print(f"一致：{len(manifest)} 个文件 / {total} 个用例")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
