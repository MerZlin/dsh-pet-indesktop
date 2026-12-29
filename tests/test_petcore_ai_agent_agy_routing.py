"""ai.agent v1.2.0：Antigravity (AGY) 原生事件源与多宠按来源独立路由测试。

全部离线：事件文件、brain transcript 目录与 Qt 控件都在 ``tmp_path`` 与替身中完成，
不碰真实用户目录，不使用固定 sleep。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from petcore.config import Config
from petcore.contracts.host import AnimationState, HostPorts

app = QApplication.instance() or QApplication([])

MOD_DIR = Path(__file__).resolve().parents[1] / "examples" / "petcore-mods" / "ai.agent"
HOST_PKG = "petcore_agent_agy_routing_test_host"

if HOST_PKG not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        HOST_PKG,
        MOD_DIR / "host" / "__init__.py",
        submodule_search_locations=[str(MOD_DIR / "host")],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[HOST_PKG] = module
    spec.loader.exec_module(module)

native = importlib.import_module(f"{HOST_PKG}.native")
native_sources = importlib.import_module(f"{HOST_PKG}.native_sources")
protocol = importlib.import_module(f"{HOST_PKG}.protocol")
routing = importlib.import_module(f"{HOST_PKG}.routing")
runtime_mod = importlib.import_module(f"{HOST_PKG}.runtime")
settings_mod = importlib.import_module(f"{HOST_PKG}.settings_page")


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ AGY 解析器


def test_parse_agy_line_maps_hooks_explicit_and_transcript() -> None:
    assert native.parse_agy_line({"state": "thinking", "tool": "read"}) == (
        "thinking",
        "read",
    )
    assert native.parse_agy_line({"event": "PreToolUse", "tool_name": "run_command"}) == (
        "working",
        "run_command",
    )
    assert native.parse_agy_line({"hook_event_name": "waiting_approval"}) == (
        "attention",
        "",
    )
    assert native.parse_agy_line({"event": "PostToolUseFailure", "tool": "bash"}) == (
        "error",
        "bash",
    )
    assert native.parse_agy_line({"event": "Stop", "tool": "ignored"}) == ("idle", "")
    assert native.parse_agy_line({"role": "user", "content": "hi"}) == ("thinking", "")
    assert native.parse_agy_line(
        {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "read_file"}}],
        }
    ) == ("working", "read_file")
    assert native.parse_agy_line(
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "edit_file"}],
        }
    ) == ("working", "edit_file")
    assert native.parse_agy_line({"role": "assistant", "content": "done"}) == ("idle", "")
    assert native.parse_agy_line({"role": "tool", "toolName": "grep"}) == (
        "working",
        "grep",
    )
    assert native.parse_agy_line({"unrelated": 1}) == ("", "")
    assert native.parse_agy_line("bad") == ("", "")  # type: ignore[arg-type]


# ------------------------------------------------------------------ AGY 事件源


def test_default_agy_event_paths_env_override_and_dedup(tmp_path: Path) -> None:
    custom = tmp_path / "custom-agy.jsonl"
    assert native_sources.default_agy_event_paths(
        tmp_path, env={native_sources.ENV_AGY_EVENTS: str(custom)}
    ) == [custom]
    paths = native_sources.default_agy_event_paths(tmp_path, env={})
    assert paths[0] == tmp_path / "agy-events.jsonl"
    assert len(paths) == len({os.path.normcase(str(p)) for p in paths})


def test_agy_event_source_primes_existing_tails_new_and_brain_transcript(
    tmp_path: Path,
) -> None:
    events_file = tmp_path / "agy-events.jsonl"
    _write_jsonl(events_file, [{"event": "PreToolUse", "tool": "old_tool"}])
    new_events_file = tmp_path / "late-agy.jsonl"
    brain_dir = tmp_path / "brain"
    transcript = brain_dir / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(transcript, [{"role": "user"}])

    source = native_sources.AgyEventSource(
        [events_file, new_events_file],
        brain_dir=brain_dir,
        scan_interval=0.0,
    )
    assert source.read_lines() == [], "已有事件文件与已有 transcript 都应跳到末尾"
    assert events_file in source.paths()
    assert transcript in source.paths()

    _write_jsonl(events_file, [{"event": "PreToolUse", "tool": "edit_file"}])
    _write_jsonl(new_events_file, [{"event": "waiting_approval"}])
    _write_jsonl(
        transcript,
        [{"role": "assistant", "tool_calls": [{"function": {"name": "read_file"}}]}],
    )
    lines = source.read_lines()
    payloads = [json.loads(raw) for _p, raw in lines]
    assert {"agent": "agy", "state": "working", "tool": "edit_file"} in payloads
    assert {"agent": "agy", "state": "attention"} in payloads
    assert {"agent": "agy", "state": "working", "tool": "read_file"} in payloads


# ------------------------------------------------------------------ 路由纯逻辑


def test_normalize_pet_routes_cleans_invalid_and_defaults() -> None:
    assert routing.normalize_pet_routes(None) == {}
    assert routing.normalize_pet_routes({"0": "all", "1": "*", "bad": "dsh", "-1": "agy"}) == {}
    assert routing.normalize_pet_routes(
        {"1": " AGY ", "0": "DSH, claude, dsh", "2": "off"}
    ) == {"0": "claude,dsh", "1": "agy", "2": "none"}


def test_resolve_target_slots_routing_matrix() -> None:
    # 空路由：100% 沿用默认主宠行为
    assert routing.resolve_target_slots("dsh", [0, 1], {}) == routing.RouteDecision(
        use_default=True, slots=()
    )
    # 双宠分绑：dsh -> slot 0, agy -> slot 1；未绑定源（cursor）无兜底时静默跳过
    routes = {"0": "dsh", "1": "agy"}
    assert routing.resolve_target_slots("dsh", [0, 1], routes) == routing.RouteDecision(
        use_default=False, slots=(0,)
    )
    assert routing.resolve_target_slots("agy", [0, 1], routes) == routing.RouteDecision(
        use_default=False, slots=(1,)
    )
    assert routing.resolve_target_slots("cursor", [0, 1], routes) == routing.RouteDecision(
        use_default=False, slots=()
    )
    # 有兜底槽（slot 0 为 all，slot 1 独占 agy）：agy 给 slot 1，其他给 slot 0
    partial = {"1": "agy"}
    assert routing.resolve_target_slots("agy", [0, 1], partial) == routing.RouteDecision(
        use_default=False, slots=(1,)
    )
    assert routing.resolve_target_slots("dsh", [0, 1], partial) == routing.RouteDecision(
        use_default=False, slots=(0,)
    )
    # 设为 none 的宠不接兜底
    disabled = {"0": "none", "1": "agy"}
    assert routing.resolve_target_slots("dsh", [0, 1], disabled) == routing.RouteDecision(
        use_default=False, slots=()
    )


# ------------------------------------------------------------------ Runtime 端到端


class _SlotPresentation:
    def __init__(self, slot: int | None = None) -> None:
        self.slot = slot
        self.said: list[tuple[str, bool]] = []
        self.played: list[str] = []
        self.visible_flag = True
        self.state = AnimationState(name="", loop=False, locked=False)
        self.children: dict[int, _SlotPresentation] = {}

    def for_slot(self, slot: int) -> "_SlotPresentation":
        child = self.children.get(slot)
        if child is None:
            child = _SlotPresentation(slot=slot)
            self.children[slot] = child
        return child

    def visible(self) -> bool:
        return self.visible_flag

    def say(self, text: str, *, duration_ms: int = 4000, force: bool = False, **_kw) -> bool:
        self.said.append((text, force))
        return True

    def play_animation(self, name: str, *, loop: bool = False) -> bool:
        self.played.append(name)
        self.state = AnimationState(name=name, loop=loop, locked=False)
        return True

    def animation_state(self) -> AnimationState:
        return self.state

    def release_loop(self) -> bool:
        self.state = AnimationState(name=self.state.name, loop=False, locked=False)
        return True


class _PetHandle:
    def __init__(self, slot: int, animations: tuple[str, ...], character: str = "") -> None:
        self.slot = slot
        self.is_primary = slot == 0
        self._animations = animations
        self.config = SimpleNamespace(get=lambda key, default=None: character if key == "character" else default)

    def animations(self) -> tuple[str, ...]:
        return self._animations


class _PetsRegistry:
    def __init__(self, handles: list[_PetHandle]) -> None:
        self._handles = handles

    def pets(self) -> tuple[_PetHandle, ...]:
        return tuple(self._handles)

    def each(self) -> list[_PetHandle]:
        return list(self._handles)

    def primary(self) -> _PetHandle | None:
        return self._handles[0] if self._handles else None


def _build_runtime(tmp_path: Path, config_data: dict, handles: list[_PetHandle]):
    cfg = Config(tmp_path)
    for key, value in config_data.items():
        cfg.set(key, value)
    presentation = _SlotPresentation()
    scheduled: list[tuple[int, object]] = []

    class _Scheduler:
        def call_later(self, delay_ms: int, cb):
            scheduled.append((delay_ms, cb))
            return f"h{len(scheduled)}"

        def cancel(self, _handle) -> None:
            pass

    ports = HostPorts(
        config=cfg,
        presentation=presentation,
        pets=_PetsRegistry(handles),
        scheduler=_Scheduler(),
        storage=SimpleNamespace(data_root=lambda: tmp_path),
    )
    context = SimpleNamespace(owner="ai.agent", ports=ports, log=lambda *_a, **_k: None)
    rt = runtime_mod.AgentLinkRuntime(context)
    return rt, presentation, cfg, scheduled


def test_runtime_routes_dsh_and_agy_to_separate_pets_without_blocking_each_other(
    tmp_path: Path,
) -> None:
    handles = [
        _PetHandle(0, ("写代码", "吃Token", "开心"), character="shenshen"),
        _PetHandle(1, ("思考", "写代码", "欢呼"), character="gemini"),
    ]
    rt, pres, _cfg, _scheduled = _build_runtime(
        tmp_path,
        {
            "ai_agent_enabled": True,
            "ai_agent_pet_routes": {"0": "dsh", "1": "agy"},
        },
        handles,
    )
    rt._apply(
        [
            (protocol.AgentEvent(agent="dsh", state="working", tool="bash"), "w1"),
            (protocol.AgentEvent(agent="agy", state="thinking", tool="read"), "w2"),
        ]
    )
    slot0 = pres.for_slot(0)
    slot1 = pres.for_slot(1)
    assert slot0.played == ["写代码"]
    assert slot1.played == ["思考"], "slot 1 的动作不该被 slot 0 的 8 秒动作地板挡住"
    assert [text for text, _ in slot0.said] == ["正在跑命令"]
    assert [text for text, _ in slot1.said] == ["正在读文件"]
    assert pres.played == [] and pres.said == [], "已配置分流后不应再写入未绑定默认呈现"

    # pet/command 也按源精准分流
    rt._apply_command(protocol.PetCommand(cmd="say", text="来自AGY", agent="agy"))
    assert ("来自AGY", True) in slot1.said
    assert ("来自AGY", True) not in slot0.said

    rt.stop()
    assert rt._slot_engines == {}


def test_runtime_empty_routes_preserves_default_single_pet_behavior(
    tmp_path: Path,
) -> None:
    handles = [_PetHandle(0, ("写代码",), character="shenshen")]
    rt, pres, _cfg, _scheduled = _build_runtime(
        tmp_path, {"ai_agent_enabled": True}, handles
    )
    rt._apply([(protocol.AgentEvent(agent="agy", state="working", tool="grep"), "w1")])
    assert pres.played == ["写代码"]
    assert [text for text, _ in pres.said] == ["正在搜索"]


def test_runtime_builds_agy_source_only_when_enabled(tmp_path: Path) -> None:
    handles = [_PetHandle(0, ("写代码",))]
    rt, _pres, cfg, _scheduled = _build_runtime(
        tmp_path, {"ai_agent_enabled": True, "ai_agent_agy_enabled": False}, handles
    )
    assert all(src.key != "agy" for src in rt._current_sources())
    cfg.set("ai_agent_agy_enabled", True)
    assert any(src.key == "agy" for src in rt._current_sources())


# ------------------------------------------------------------------ 设置页 UI


def test_settings_page_agy_toggle_pet_routes_save_and_discard(tmp_path: Path) -> None:
    cfg = Config(tmp_path)
    cfg.set("ai_agent_agy_enabled", False)
    cfg.set("ai_agent_pet_routes", {"0": "dsh", "2": "cursor"})
    handles = [
        _PetHandle(0, ("写代码",), character="shenshen"),
        _PetHandle(1, ("思考",), character="gemini"),
    ]
    host = SimpleNamespace(config=cfg, root=tmp_path, pets=_PetsRegistry(handles))
    page = settings_mod.AgentLinkPage(host)
    try:
        assert page.agy.isChecked() is False
        assert sorted(page.pet_route_combos) == [0, 1]
        assert page.pet_route_combos[0].currentData() == "dsh"
        assert page.pet_route_combos[1].currentData() == "all"
        assert page.dirty() is False

        page.agy.setChecked(True)
        idx = page.pet_route_combos[1].findData("agy")
        assert idx >= 0
        page.pet_route_combos[1].setCurrentIndex(idx)
        assert page.dirty() is True
        assert cfg.get("ai_agent_agy_enabled") is True
        # 修改在线槽位时，不在线的 slot 2 历史路由必须保留
        assert cfg.get("ai_agent_pet_routes") == {"0": "dsh", "1": "agy", "2": "cursor"}

        page.refresh_diagnostics()
        diag_text = page.diagnostics.toPlainText()
        assert "Antigravity (AGY)" in diag_text
        assert "slot 1→agy" in diag_text

        page.discard_changes()
        assert page.dirty() is False
        assert page.agy.isChecked() is False
        assert page.pet_route_combos[1].currentData() == "all"
        assert cfg.get("ai_agent_agy_enabled") is False
        assert cfg.get("ai_agent_pet_routes") == {"0": "dsh", "2": "cursor"}

        page.agy.setChecked(True)
        page.pet_route_combos[1].setCurrentIndex(idx)
        page.confirm_save()
        assert page.dirty() is False
        assert cfg.get("ai_agent_agy_enabled") is True
        assert cfg.get("ai_agent_pet_routes") == {"0": "dsh", "1": "agy", "2": "cursor"}
    finally:
        page.dispose()
        page.close()
