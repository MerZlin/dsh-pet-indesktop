# -*- coding: utf-8 -*-
"""助手整线接线（S5）：模块声明、菜单动作、门面、窗口回调、no-chat 探测与构建脚本。

这组用例覆盖「助手能不能被用户点到」这条链——缺一环就等于功能没上线：

    module.toml → features.FeatureSpec（逐字段一致）→ menu_action_ids
    → MENU_ACTIONS 注册 + 默认布局叶子 → 窗口回调 on_open_assistant
    → sprite 门面（overlay 拓扑）→ 构建变体探测（no-chat 早退）
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from tests.test_module_manifest import handwritten_add_data, load_packaging_datas

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"


# ------------------------------------------------------------------ 声明层
def test_module_manifest_declares_the_assistant():
    raw = tomllib.loads((PET / "assistant" / "module.toml").read_text(encoding="utf-8"))
    module = raw["module"]
    assert module["id"] == "assistant"
    assert module["name"] == "肥鱼助手"
    assert module["entry"] == "pet.assistant"
    assert module["requires"] == ["chat"]           # 引擎在 chat 里，硬依赖
    assert module["menu_action_ids"] == ["assistant"]
    assert module["config_keys"] == [
        "assistant_persona",
        "assistant_harness_engine",
        "assistant_harness_approval",
        "assistant_harness_root",
        "assistant_harness_args",
        "assistant_harness_script",
        "assistant_harness_verify",
        "assistant_reasoning_expanded",
        "assistant_keep_running_on_close",
        "assistant_goal_autocontinue",
    ]
    # `assistant_step_density` 2026-11-30 进这个桶（折叠行数固定 4 行，零读点；键与出厂值
    # 只为不丢旧用户的值而保留），见 `docs/SETTINGS-CHANGE-GATES.md`。
    assert module["legacy_config_keys"] == [
        "assistant_harness_timeout",
        "assistant_step_density",
    ]
    # R2-Wiring：默认引擎是 Harness 子进程，声明层必须如实说"会起外部进程"。
    assert module["needs_external_process"] is True
    assert raw["schema_version"] == 1


def test_feature_spec_exists_and_is_field_identical_to_the_manifest():
    from pet import features

    spec = features.get("assistant")
    assert spec is not None, "assistant 必须进 features 表（静态层 + 声明层）"
    assert spec.name == "肥鱼助手"
    assert spec.requires == ("chat",)
    assert spec.menu_action_ids == ("assistant",)
    assert spec.config_keys == (
        "assistant_persona",
        "assistant_harness_engine",
        "assistant_harness_approval",
        "assistant_harness_root",
        "assistant_harness_args",
        "assistant_harness_script",
        "assistant_harness_verify",
        "assistant_reasoning_expanded",
        "assistant_keep_running_on_close",
        "assistant_goal_autocontinue",
    )
    assert spec.legacy_config_keys == (
        "assistant_harness_timeout",
        "assistant_step_density",
    )
    assert spec.needs_external_process is True
    assert spec.category == features.CATEGORY_INTELLIGENCE
    assert spec.batch == features.BATCH_THIRD


# ------------------------------------------------------------------ 菜单动作
def test_menu_action_is_registered_and_laid_out():
    from pet.context_menus import registry
    from pet.menu_layout import DEFAULT_LAYOUT_ID, load_default_menu_layout

    assert "assistant" in registry.MENU_ACTIONS.ids
    assert registry.ACTION_LABELS["assistant"] == "肥鱼助手"
    assert registry.ACTION_ICONS["assistant"]          # 图标名必须有（不能空）
    layout = load_default_menu_layout(DEFAULT_LAYOUT_ID)
    leaves = set()

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "action":
                leaves.add(node.get("id"))
            for child in node.get("children") or ():
                walk(child)
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child)

    walk(layout.get("nodes") or ())
    assert "assistant" in leaves, "默认布局里必须有一个 assistant 动作叶子"

    def find(nodes):
        for node in nodes if isinstance(nodes, list) else ():
            if isinstance(node, dict):
                if node.get("id") == "assistant":
                    return node
                found = find(node.get("children") or ())
                if found is not None:
                    return found
        return None

    node = find(layout.get("nodes") or ())
    assert node is not None and node.get("type") == "action"
    assert node.get("section") == "interaction", node


def test_menu_action_is_gated_by_the_feature_module(tmp_path, monkeypatch):
    """模块停用时菜单项必须消失（同一份 gate 判据，不在菜单里另写一套）。"""
    import pet.feature_activation as fa
    from pet.config import Config

    class _Pet:
        on_open_assistant = lambda self: None      # noqa: E731
        on_open_chat = lambda self: None           # noqa: E731
        cfg = Config(base=tmp_path)

    from pet.context_menus import registry

    monkeypatch.setattr(fa, "_snapshot", frozenset({"chat"}))
    available = registry.MENU_ACTIONS.available_ids(_Pet())
    assert "assistant" not in available, "assistant 模块未激活时菜单项必须消失"
    assert "chat" in available

    monkeypatch.setattr(fa, "_snapshot", frozenset({"chat", "assistant"}))
    assert "assistant" in registry.MENU_ACTIONS.available_ids(_Pet())


def test_builder_resolves_the_window_callback():
    from pet.context_menus import registry

    class _Pet:
        on_open_assistant = lambda self: None  # noqa: E731

    spec = registry.MENU_ACTIONS.get("assistant")
    assert spec is not None
    assert spec.available(_Pet()) is True

    class _NoCallback:
        on_open_assistant = None

    assert spec.available(_NoCallback()) is False


# ------------------------------------------------------------------ 窗口回调与门面
def _instance(tmp_path):
    import types

    from pet.app import PetInstance
    from pet.config import Config

    class _Shell:
        """宽松外壳替身：`_wire_window` 只读 `shell.<name>`，取到可调用者即可。"""

        enable_chat = True
        chat_build_capable = True
        island = None
        island_chat = None
        _settings_child_active = False
        _decode_hub = None
        _instances: list = []

        def __getattr__(self, name):
            if name == "_chat_enabled":
                # 壳上的聊天可用性探针：真的没有就是 None，
                # 不许被下面那个"万能可调用"糊成真
                return None
            return lambda *a, **k: None

    shell = _Shell()
    shell.instance = None
    inst = PetInstance(shell, Config(base=tmp_path))
    shell.instance = inst
    return inst


class _Win:
    """接受任意属性赋值的窗口替身（`_wire_window` 是纯赋值接线）。"""


def test_wire_window_injects_the_assistant_callback(tmp_path):
    inst = _instance(tmp_path)
    win = _Win()
    inst._wire_window(win)
    assert callable(win.on_open_assistant)
    assert win.on_open_assistant is not None


def test_wire_window_skips_the_callback_without_chat(tmp_path):
    inst = _instance(tmp_path)
    inst.shell.enable_chat = False          # enable_chat 的真源在 shell（进程级单源）
    win = _Win()
    inst._wire_window(win)
    assert win.on_open_assistant is None


def test_sprite_facade_exposes_on_open_assistant(tmp_path):
    """overlay 拓扑的菜单门面：回调由 `PetInstance.open_assistant` 提供，同一道聊天闸。"""
    from pet.sprite_menu_facade import SpriteMenuFacade

    inst = _instance(tmp_path)

    class _OverlayShell:
        """overlay 壳的最小面：`_instance` + `_chat_enabled()` + `sprite`。"""

        def __init__(self, enabled: bool) -> None:
            self._instance = inst
            self.sprite = None
            self._chat_enabled = lambda: enabled

    on = SpriteMenuFacade(_OverlayShell(True))
    assert on.on_open_assistant is not None
    assert callable(on.on_open_assistant)

    off = SpriteMenuFacade(_OverlayShell(False))
    assert off.on_open_assistant is None, "chat 不可用时整条不显示"


# ------------------------------------------------------------------ 构建变体探测
def test_assistant_available_uses_module_present(monkeypatch):
    from pet import __main__ as entry_mod
    from pet import module_manifest

    monkeypatch.setattr(module_manifest, "module_present", lambda name: True)
    assert entry_mod._assistant_available() is True

    monkeypatch.setattr(module_manifest, "module_present", lambda name: name == "pet.assistant")
    assert entry_mod._assistant_available() is False, "chat 缺席时助手也不可用（硬依赖）"

    monkeypatch.setattr(module_manifest, "module_present", lambda name: False)
    assert entry_mod._assistant_available() is False

    # chat 缺失时助手也不可用（硬依赖在构建期的对账）
    monkeypatch.setattr(module_manifest, "module_present", lambda name: name == "pet.chat")
    assert entry_mod._assistant_available() is False


def test_open_assistant_early_returns_without_the_assistant_module(tmp_path, monkeypatch):
    from pet import module_manifest

    inst = _instance(tmp_path)
    monkeypatch.setattr(module_manifest, "module_present", lambda name: name == "pet.chat")
    inst.open_assistant()
    assert getattr(inst, "assistant_panel", None) is None


# ------------------------------------------------------------------ 构建脚本
BUILD_SCRIPTS = (
    ROOT / "scripts" / "build_onedir.ps1",
    ROOT / "scripts" / "build_macos.sh",
    ROOT / "scripts" / "build_linux.sh",
)


@pytest.mark.parametrize("script", BUILD_SCRIPTS, ids=lambda p: p.name)
def test_no_chat_variants_exclude_the_assistant(script):
    text = script.read_text(encoding="utf-8")
    assert "pet.chat" in text and "pet.assistant" in text, f"{script.name} 必须同时处理两个模块"
    # 排除项与 chat 同一条分支（no-chat 变体里两个包一起排）
    if script.suffix == ".ps1":
        line = next(l for l in text.splitlines() if "exclude-module" in l and "pet.chat" in l)
        assert "pet.assistant" in line, f"{script.name}: 排除行必须同时含两个模块：{line.strip()}"
    else:
        lines = [l for l in text.splitlines() if 'excludes="pet.chat' in l]
        assert lines, f"{script.name}: 找不到 no-chat 的 excludes 表"
        assert all("pet.assistant" in l for l in lines), f"{script.name}: {lines}"


def test_assistant_manifest_and_qss_only_ship_with_chat():
    """助手的声明与样式表只随 chat 变体走（否则 no-chat 产物里是命名空间包）。

    这三份数据不再写在构建脚本里：``scripts/packaging_datas.py`` 从模块目录派生条目
    （``pet/assistant/`` 里除 ``.py`` 之外的一切），闸门来自
    ``dynamic_hidden_imports.EXCLUDED_IN_NO_CHAT``——助手在那个集合里，于是 no-chat
    变体自动不拿它的声明与载荷。三端脚本里手写行归零（守卫：
    ``tests/test_module_manifest.py``）。
    """
    datas = load_packaging_datas()
    chat_sources = {entry.source for entry in datas.entries_for("webm-chat")}
    for expected in ("pet/assistant/module.toml", "pet/assistant/assistant_styles.qss"):
        assert expected in chat_sources, f"chat 变体缺少 {expected}"
    for variant in ("webm", "gif"):
        leaked = sorted(
            entry.source for entry in datas.entries_for(variant)
            if entry.source.startswith("pet/assistant/"))
        assert not leaked, f"{variant} 会带上助手的声明/载荷：{leaked}"
    # 脚本里不许再手写这些行（手写 = 第二份真相，改了不报错）
    for script in BUILD_SCRIPTS:
        handwritten = handwritten_add_data(script, "assistant")
        assert not handwritten, (
            f"{script.name} 里仍有手写的助手数据行（{handwritten}）——"
            "只能从 scripts/packaging_datas.py 取")
