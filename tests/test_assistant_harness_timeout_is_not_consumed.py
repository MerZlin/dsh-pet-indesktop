# -*- coding: utf-8 -*-
"""`assistant_harness_timeout` 是 legacy 零读点：谁把它读回来，这里就变红（A24）。

单回合等待的产品侧只认显式墙钟（`terminal_timeout`）与传输/心跳失联，
`pet/assistant/turn_watchdog.py`；这个键不参与任何判定，键与出厂默认值保留只为
**不丢旧用户盘上的值**（`features.get("assistant").legacy_config_keys`）。

两条断言，各挡一种"接回去"的方式：

1. 静态：`pet/` 里没人把它当参数或下标读走（`config.get(key)` / `_get(cfg, key)` /
   `cfg[key]` 三种形态都被 AST 判到）；字符串字面量只允许出现在两个记账文件里。
2. 行为：同一份配置只改这个值，助手系统提示逐字相同——它到不了任何判定面。
"""
from __future__ import annotations

import ast
from pathlib import Path

from pet import features
from pet.assistant import harness_context
from pet.config import Config

KEY = "assistant_harness_timeout"
ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"
#: 只允许"记账"的文件：出厂默认表 + reload 读回白名单（config.py）与静态声明（features.py）。
ALLOWED_LITERAL_FILES = frozenset({"pet/config.py", "pet/features.py"})


def test_no_module_reads_the_legacy_key():
    offenders = []
    for path in sorted(p for p in PET.rglob("*.py") if "__pycache__" not in p.parts):
        relative = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        literals = set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and node.value == KEY):
                continue
            literals.add(node)
            if isinstance(node, ast.Call) and any(arg is node for arg in node.args):
                offenders.append(f"{relative}:{node.lineno} 把它当调用参数")
            if isinstance(node, ast.Subscript) and node.slice is node:
                offenders.append(f"{relative}:{node.lineno} 把它当下标")
        if literals and relative not in ALLOWED_LITERAL_FILES:
            offenders.append(f"{relative} 出现了它的字符串字面量（只许记账层出现）")
    assert not offenders, (
        "`assistant_harness_timeout` 已被接回生产路径；单回合上限请走看门狗，"
        "要恢复这个旋钮先改本条守卫并写清理由：\n" + "\n".join(offenders))


def test_the_key_is_bookkeeping_only_and_keeps_its_default():
    spec = features.get("assistant")
    assert spec is not None
    assert KEY in spec.legacy_config_keys
    assert KEY not in spec.config_keys
    # 键与默认值一起保留才叫"不丢旧值"：只有键没有默认值，reload 会当未知键丢掉。
    assert KEY in Config._initial_data()


def test_the_value_changes_no_decision_surface(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = Config(base=tmp_path / "config-root")
    cfg.set("chat_agent_write_root", str(workspace))
    systems = []
    for value in (1.0, 999999.0):
        cfg.set(KEY, value)
        assert cfg.save() is True
        systems.append(
            harness_context.build(cfg, session=None, user_text="整理一下桌面").system)
    assert systems[0] == systems[1], (
        "改 `assistant_harness_timeout` 改变了助手系统提示：它又参与判定了")
