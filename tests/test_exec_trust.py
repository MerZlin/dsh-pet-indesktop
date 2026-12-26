# -*- coding: utf-8 -*-
"""受控执行：授权档位（`confirm` / `always`）与免确认记录（2026-10-25）。

本文件验的是**档位这一层**：它只决定「执行前要不要问一句」，不碰任何一道别的闸。
四个方向都必须钉住：

1. **只有精确的 always 才开门**：`True` / `1` / `"true"` / `"on"` / `["always"]` / `{}`
   / `""` / `None` 一律回落 `confirm`——"看起来像真值"不是授权；
2. **`confirm` 档与今天逐位相同**：`TrustConfirmBroker` 在未授权时只是原样转发给内层
   broker（deny / cancel / expired 三条分支的返回值与直接调内层完全一致）；
3. **`always` 档绕过的只是那张卡片**：免确认记录写成功才批准（写不出去 = 回落弹卡），
   预算、单槽、指纹账本、围栏、latch、审计链一个字都不变；
4. **记录只放关联键**：`request_id` / `recipe_id` / 档位 / 摘要，**没有 argv 正文**。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pet import config as config_mod
from pet.agent_exec import confirm as confirm_module
from pet.agent_exec.audit import AUDIT_FILENAME
from pet.chat import agent_exec_tool as tool_module
from pet.chat import exec_runtime as exec_runtime_module
from pet.chat import exec_trust as trust_module

# ---------------------------------------------------------------- 替身与夹具


class _Config:
    """最小配置替身：与 `Config` 的读口一致（`get` / `dir` / `instance_id`）。"""

    def __init__(self, config_dir, workspace, **overrides):
        self.dir = str(config_dir)
        self.instance_id = "slot-0"
        self._values = {
            "chat_agent_tools": True,
            "chat_agent_exec": True,
            "chat_agent_write_enabled": False,
            "chat_agent_write_root": str(workspace),
        }
        self._values.update(overrides)

    def get(self, key, default=None):
        return self._values.get(key, default)


def _presentation(request_id="req-1", *, argv=("python", "--version"), tier=2):
    return confirm_module.ConfirmPresentation(
        request_id=request_id,
        recipe_id="py_version",
        effective_tier=tier,
        argv_display=argv,
        cwd_role="workspace_root",
        timeout_s=60,
        title="确认执行",
    )


def _ask(broker, presentation=None, *, digest="digest-1", window=None, on_shown=None):
    presentation = presentation or _presentation()
    window = window if window is not None else confirm_module.ConfirmDeadline(60)
    shown = on_shown if on_shown is not None else (lambda: None)
    return broker.ask(presentation, request_digest=digest, window=window, on_shown=shown)


def _records(config_dir) -> list[dict]:
    path = trust_module.trust_log_path(config_dir)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _auto_records(config_dir) -> list[dict]:
    return [record for record in _records(config_dir) if record.get("kind") == "auto"]


# ---------------------------------------------------------------- 1. 两档与默认值


def test_the_default_mode_is_confirm():
    assert trust_module.DEFAULT_TRUST_MODE == "confirm"
    assert trust_module.TRUST_MODES == frozenset({"confirm", "always"})
    assert trust_module.trust_mode(None) == "confirm"
    assert trust_module.trust_mode("") == "confirm"
    assert trust_module.trust_mode("always") == "always"


@pytest.mark.parametrize("dirty", [
    True, 1, 1.0, "true", "True", "on", "ON", "yes", "1", ["always"],
    {"mode": "always"}, ("always",), "", "   ", None, object(),
])
def test_only_the_exact_always_value_opens_the_gate(dirty):
    """「看起来像真值」不是授权：这些形态必须全部落在 confirm。"""
    assert trust_module.trust_mode(dirty) == "confirm", f"{dirty!r} 竟被当成授权"


@pytest.mark.parametrize("text", ["always", "ALWAYS", " Always ", "\talways\n"])
def test_always_tolerates_case_and_padding(text):
    assert trust_module.trust_mode(text) == "always"


def test_trust_active_is_always_only_and_ignores_the_enable_switch():
    """`trust_active` 只回答「免不免确认」，不看执行能力开关（那是另一件事）。"""
    assert trust_module.trust_active(_Config(".", ".", chat_agent_exec_trust_mode="always")) is True
    assert trust_module.trust_active(
        _Config(".", ".", chat_agent_exec_trust_mode="always", chat_agent_exec=False)) is True
    assert trust_module.trust_active(_Config(".", ".", chat_agent_exec_trust_mode="confirm")) is False
    assert trust_module.trust_active(None) is False


def test_the_config_vocabulary_and_the_chat_vocabulary_agree():
    """`config.py` 不许 import `pet.chat`（no-chat 变体），两份字面量靠这里钉住。"""
    assert frozenset(config_mod.EXEC_TRUST_MODES) == trust_module.TRUST_MODES
    assert config_mod.DEFAULT_EXEC_TRUST_MODE == trust_module.DEFAULT_TRUST_MODE
    for value in (None, "", "always", "ALWAYS", " always ", True, 1, "on", ["always"]):
        assert config_mod._clean_exec_trust_mode(value) == trust_module.trust_mode(value), value


def test_trust_mode_for_reads_the_config_key():
    cfg = _Config(".", ".", chat_agent_exec_trust_mode="always")
    assert trust_module.trust_mode_for(cfg) == "always"
    assert trust_module.trust_mode_for(_Config(".", ".")) == "confirm"


def test_trust_mode_for_survives_a_broken_config():
    class _Boom:
        dir = "."

        def get(self, key, default=None):
            raise RuntimeError("boom")

    assert trust_module.trust_mode_for(_Boom()) == "confirm"


# ---------------------------------------------------------------- 2. 完全授权：不弹卡


def test_always_answers_allow_without_touching_the_card(tmp_path):
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: True, config_dir=str(tmp_path))
    window = confirm_module.ConfirmDeadline(60)
    shown: list[int] = []

    decision = _ask(broker, window=window, on_shown=lambda: shown.append(1))

    assert decision.decision == confirm_module.DECISION_ALLOW
    assert decision.request_id == "req-1"
    assert decision.request_digest == "digest-1", "digest 必须是 ask() 收到的那个，不许重算"
    assert inner.ask_count == 0, "完全授权下内层 broker 一次都不许被调用"
    assert shown == [1], "on_shown 必须调且只调一次（T5 记账的入口）"
    assert window.deadline_mono is None, "没有展示就没有 deadline，批准不能被误判成迟到"


def test_a_record_is_written_before_the_decision(tmp_path):
    broker = trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: True,
        config_dir=str(tmp_path),
    )
    _ask(broker)
    records = _auto_records(tmp_path)
    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "auto"
    assert record["request_id"] == "req-1"
    assert record["recipe_id"] == "py_version"
    assert record["effective_tier"] == 2
    assert record["request_digest"] == "digest-1"
    assert record["mode"] == "always"
    assert isinstance(record["ts"], (int, float))


def test_the_record_carries_no_argv_or_parameter_text(tmp_path):
    """记录只放关联键：命令行与参数正文一个字节都不许进这个文件。"""
    broker = trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: True,
        config_dir=str(tmp_path),
    )
    secret = "sk-TOPSECRET-0123456789"
    _ask(broker, _presentation(argv=("python", "run.py", secret)))
    text = trust_module.trust_log_path(tmp_path).read_text(encoding="utf-8")
    assert secret not in text
    assert "run.py" not in text
    assert "argv" not in text


# ---------------------------------------------------------------- 3. fail-closed


def test_an_unwritable_record_falls_back_to_the_card(tmp_path):
    """证明不了是免确认执行，就不许免确认执行：写失败 → 弹卡（零自动批准）。"""
    missing = tmp_path / "does-not-exist"
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: True, config_dir=str(missing))
    result: dict = {}
    thread = threading.Thread(target=lambda: result.update(decision=_ask(broker)), daemon=True)
    thread.start()
    inner.wait_until_asked(15.0)
    inner.answer(inner.presentations()[0].request_id, confirm_module.DECISION_DENY)
    thread.join(15)
    assert result["decision"].decision == confirm_module.DECISION_DENY
    assert inner.ask_count == 1


def test_an_empty_config_dir_also_falls_back_to_the_card():
    inner = confirm_module.ManualConfirmBroker()
    inner.surface_available = False  # 免打扰：卡片给 no_surface，但绝不给 allow
    broker = trust_module.TrustConfirmBroker(inner, trust_provider=lambda: True, config_dir="")
    decision = _ask(broker)
    assert decision.decision == confirm_module.DECISION_NO_SURFACE
    assert inner.ask_count == 1


def test_a_raising_provider_falls_back_to_the_card(tmp_path):
    def _boom():
        raise RuntimeError("boom")

    inner = confirm_module.ManualConfirmBroker()
    inner.surface_available = False
    broker = trust_module.TrustConfirmBroker(inner, trust_provider=_boom, config_dir=str(tmp_path))
    decision = _ask(broker)
    assert decision.decision == confirm_module.DECISION_NO_SURFACE
    assert inner.ask_count == 1
    assert _auto_records(tmp_path) == []


# ---------------------------------------------------------------- 4. confirm 档逐位一致


@pytest.mark.parametrize("reason,expected", [
    ("deny", confirm_module.DECISION_DENY),
    ("cancelled", confirm_module.DECISION_CANCELLED),
    ("expired", confirm_module.DECISION_EXPIRED),
])
def test_confirm_mode_is_bit_identical_to_the_inner_broker(tmp_path, reason, expected):
    """未授权时只是转发：deny / cancel / expired 三条分支与直接调内层完全一致。"""
    direct_inner = confirm_module.ManualConfirmBroker()
    direct_inner.close("req-1", reason)
    direct = _ask(direct_inner)

    wrapped_inner = confirm_module.ManualConfirmBroker()
    wrapped_inner.close("req-1", reason)
    wrapped_broker = trust_module.TrustConfirmBroker(
        wrapped_inner, trust_provider=lambda: False, config_dir=str(tmp_path))
    wrapped = _ask(wrapped_broker)

    assert wrapped == direct
    assert wrapped.decision == expected
    assert wrapped_inner.ask_count == direct_inner.ask_count == 1
    assert _records(tmp_path) == []


def test_confirm_mode_still_shows_the_card_after_the_provider_flips(tmp_path):
    """provider 每次 ask 现读：从 True 改 False 之后的下一次立刻恢复弹卡。"""
    state = {"trusted": True}
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: state["trusted"], config_dir=str(tmp_path))

    assert _ask(broker).decision == confirm_module.DECISION_ALLOW
    assert inner.ask_count == 0

    state["trusted"] = False
    result: dict = {}
    thread = threading.Thread(
        target=lambda: result.update(decision=_ask(broker)), daemon=True)
    thread.start()
    inner.wait_until_asked(15.0)
    inner.answer(inner.presentations()[0].request_id, confirm_module.DECISION_DENY)
    thread.join(15)
    assert result["decision"].decision == confirm_module.DECISION_DENY
    assert inner.ask_count == 1


# ---------------------------------------------------------------- 5. 委托与观测口


def test_close_is_delegated_to_the_inner_broker(tmp_path):
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: True, config_dir=str(tmp_path))
    broker.close("req-9", "superseded")
    # 早到的 close 之后，即便档位是 always 也不许被自动批准（T9b）
    decision = _ask(broker, _presentation("req-9"))
    assert decision.decision == confirm_module.DECISION_SUPERSEDED
    assert inner.ask_count == 1, "被取消的请求走内层（委托照旧生效）"


def test_observation_ports_are_passed_through(tmp_path):
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: True, config_dir=str(tmp_path))
    assert broker.ask_count == 0
    assert broker.surface_available is True
    assert broker.presentations() == ()
    assert broker.shown == ()


def test_close_on_a_qt_like_broker_reaches_the_inner_object(tmp_path):
    """`close()` 原样委托：不吞参数、不改原因（Qt 适配器的 superseded 语义照旧）。"""
    seen: list[tuple[str, str]] = []

    class _Inner(confirm_module.ManualConfirmBroker):
        def close(self, request_id, reason):
            seen.append((request_id, reason))
            super().close(request_id, reason)

    broker = trust_module.TrustConfirmBroker(
        _Inner(), trust_provider=lambda: False, config_dir=str(tmp_path))
    broker.close("req-3", "app_exit")
    assert seen == [("req-3", "app_exit")]


# ---------------------------------------------------------------- 6. 记录文件本身


def test_a_mode_switch_is_recorded_once(tmp_path):
    state = {"mode": "confirm"}
    inner = confirm_module.ManualConfirmBroker()
    inner.surface_available = False
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: state["mode"] == "always", config_dir=str(tmp_path))

    _ask(broker, _presentation("req-c1"))  # confirm：只观测，不写 mode 记录
    state["mode"] = "always"
    _ask(broker, _presentation("req-a1"))
    _ask(broker, _presentation("req-a2"))  # 同一档位不重复记

    modes = [record for record in _records(tmp_path) if record.get("kind") == "mode"]
    assert len(modes) == 1, modes
    assert modes[0]["to"] == "always"
    assert set(modes[0]) == {"kind", "ts", "to"}
    assert len(_auto_records(tmp_path)) == 2


def test_read_recent_returns_the_newest_first_and_skips_broken_lines(tmp_path):
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"kind": "auto", "request_id": "r1", "recipe_id": "py_version",
                    "effective_tier": 2, "request_digest": "d1", "mode": "always", "ts": 1},
                   ensure_ascii=False) + "\n"
        + "{ not json\n"
        + json.dumps({"kind": "mode", "ts": 2, "to": "always"}, ensure_ascii=False) + "\n"
        + json.dumps({"kind": "auto", "request_id": "r2", "recipe_id": "git_status",
                      "effective_tier": 3, "request_digest": "d2", "mode": "always", "ts": 3},
                     ensure_ascii=False) + "\n"
        + '{"kind": "auto", "request_id": "r3"',  # 半行（进程被杀）
        encoding="utf-8",
    )
    recent = trust_module.read_recent(tmp_path, limit=5)
    assert [item["request_id"] for item in recent] == ["r2", "r1"]


def test_read_recent_is_bounded_by_the_limit(tmp_path):
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for index in range(400):
            handle.write(json.dumps(
                {"kind": "auto", "request_id": f"r{index}", "recipe_id": "py_version",
                 "effective_tier": 2, "request_digest": "d", "mode": "always", "ts": index},
                ensure_ascii=False) + "\n")
    assert [item["request_id"] for item in trust_module.read_recent(tmp_path, limit=5)] == \
        ["r399", "r398", "r397", "r396", "r395"]
    # **只读文件尾**（≤8 KiB）：要 400 条也不会去解析整份 40 KB 的文件
    assert len(trust_module.read_recent(tmp_path, limit=400)) < 400


def test_read_recent_on_a_missing_file_is_empty(tmp_path):
    assert trust_module.read_recent(tmp_path / "nope") == []


def test_the_record_file_rotates_when_it_grows_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr(trust_module, "RECORD_ROTATE_BYTES", 64)
    broker = trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: True,
        config_dir=str(tmp_path),
    )
    for index in range(6):
        _ask(broker, _presentation(f"req-{index}"))
    path = trust_module.trust_log_path(tmp_path)
    assert path.exists()
    assert path.with_name(path.name + ".1").exists(), "超过上限要尽力轮转成 .1"


# ---------------------------------------------------------------- 7. 协调器级（真跑）


def _dirs(tmp_path):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    return config_dir, workspace


@pytest.fixture(autouse=True)
def _clean_singleton():
    exec_runtime_module.reset_exec_runtime()
    yield
    exec_runtime_module.reset_exec_runtime()


def _runtime(config_dir, workspace, *, trust="always", mode="confirm", inner=None):
    config = _Config(config_dir, workspace, chat_agent_exec_trust_mode=mode)
    broker = trust_module.TrustConfirmBroker(
        inner or confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: trust == "always",
        config_dir=str(config_dir),
    )
    runtime = exec_runtime_module.exec_runtime_for(
        config, broker=broker,
        enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
    )
    runtime.bind_turn("turn-1")
    return config, runtime


def _exec_events(config_dir) -> list[dict]:
    path = Path(config_dir) / AUDIT_FILENAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.skipif(sys.platform != "win32", reason="受控执行器依赖 Windows Job Object")
def test_always_mode_really_runs_a_recipe_and_keeps_the_audit_chain(tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    _config, runtime = _runtime(config_dir, workspace)
    tool = tool_module.exec_tool(runtime.coordinator, turn_uid="turn-1")
    outcome = tool.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.code == "ok"
    assert "completed/ok" in outcome.text
    assert runtime.coordinator.broker.ask_count == 0, "完全授权下弹卡零次"

    events = [event["event"] for event in _exec_events(config_dir)]
    assert events == [
        "exec_request",    # pending
        "exec_request",    # shown（on_shown 的 T5 记账照旧发生）
        "exec_approved",   # allow
        "exec_approved",   # consumed
        "exec_launch",
        "exec_stop",
        "exec_end",
    ]
    assert [record["request_id"] for record in _auto_records(config_dir)] == \
        [_exec_events(config_dir)[0]["request_id"]]


@pytest.mark.skipif(sys.platform != "win32", reason="受控执行器依赖 Windows Job Object")
def test_the_confirm_budget_still_counts_one_and_the_ledger_still_blocks_replays(tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    _config, runtime = _runtime(config_dir, workspace)
    coordinator = runtime.coordinator
    tool = tool_module.exec_tool(coordinator, turn_uid="turn-1")
    assert tool.handler({"recipe_id": "py_version", "params": {}}).ok is True
    confirm_used, _exec_used = coordinator.budget_snapshot()
    assert confirm_used == 1, "免确认执行同样是**一次授权**：确认预算照记 1 次"

    replay = tool.handler({"recipe_id": "py_version", "params": {}})
    assert replay.ok is False
    assert replay.code == "duplicate_request"


def test_a_latched_coordinator_stays_disabled_under_always_mode(tmp_path):
    config_dir, workspace = _dirs(tmp_path)
    config = _Config(config_dir, workspace, chat_agent_exec_trust_mode="always")
    inner = confirm_module.ManualConfirmBroker()
    runtime = exec_runtime_module.exec_runtime_for(
        config,
        broker=trust_module.TrustConfirmBroker(
            inner, trust_provider=lambda: True, config_dir=str(config_dir)),
        enablement=lambda: SimpleNamespace(enabled=False, code="platform_unsupported", detail="no job"),
    )
    assert runtime.coordinator.latch is not None
    tool = tool_module.exec_tool(runtime.coordinator, turn_uid="turn-1")
    outcome = tool.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.code == "denied_exec_disabled"
    assert inner.ask_count == 0
    assert _auto_records(config_dir) == [], "被 latch 的请求连记录都不该有"


@pytest.mark.parametrize("payload,expected", [
    ({"recipe_id": "no-such-recipe", "params": {}}, "unknown_recipe"),
    ({"recipe_id": "py_run_file", "params": {"script": "..\\escape.py"}}, "path_invalid"),
    ({"recipe_id": "py_run_file", "params": {"script": 123}}, "schema_invalid"),
])
def test_policy_denials_are_untouched_by_the_trust_mode(tmp_path, payload, expected):
    config_dir, workspace = _dirs(tmp_path)
    _config, runtime = _runtime(config_dir, workspace)
    tool = tool_module.exec_tool(runtime.coordinator, turn_uid="turn-1")
    outcome = tool.handler(payload)
    assert outcome.ok is False
    assert outcome.code == expected
    assert runtime.coordinator.broker.ask_count == 0
    assert _auto_records(config_dir) == []


@pytest.mark.skipif(sys.platform != "win32", reason="受控执行器依赖 Windows Job Object")
def test_quiet_mode_runs_anyway_under_always_but_still_denies_under_confirm(tmp_path, monkeypatch):
    """免打扰只管「要不要弹卡」，不管「能不能干活」——两档分别验一遍。"""
    monkeypatch.setattr(exec_runtime_module, "_surface_available", lambda _config: False)

    config_dir, workspace = _dirs(tmp_path)
    _config, runtime = _runtime(config_dir, workspace)
    tool = tool_module.exec_tool(runtime.coordinator, turn_uid="turn-1")
    assert tool.handler({"recipe_id": "py_version", "params": {}}).code == "ok"

    exec_runtime_module.reset_exec_runtime()
    quiet_dir = tmp_path / "cfg-confirm"
    quiet_dir.mkdir()
    config2 = _Config(quiet_dir, workspace, chat_agent_exec_trust_mode="confirm")
    runtime2 = exec_runtime_module.exec_runtime_for(
        config2,
        broker=exec_runtime_module._default_broker(config2),
        enablement=lambda: SimpleNamespace(enabled=True, code=None, detail=""),
    )
    runtime2.bind_turn("turn-1")
    tool2 = tool_module.exec_tool(runtime2.coordinator, turn_uid="turn-1")
    outcome = tool2.handler({"recipe_id": "py_version", "params": {}})
    assert outcome.code == "denied_no_surface", "confirm 档 + 免打扰仍然是零执行"

# ---------------------------------------------------------------- 8. 只读可见面（状态对话框）


def test_status_text_names_the_trust_mode(tmp_path):
    """「执行授权档位」必须出现在只读状态里，且两档说法不同（不许含糊）。"""
    from pet.chat import exec_status_dialog

    confirm_cfg = _Config(tmp_path, tmp_path)
    assert "执行授权档位：每次确认" in exec_status_dialog.status_text(confirm_cfg)

    always_cfg = _Config(tmp_path, tmp_path, chat_agent_exec_trust_mode="always")
    text = exec_status_dialog.status_text(always_cfg)
    assert "执行授权档位：完全授权（免确认，重启后仍生效）" in text


def test_status_text_lists_the_recent_auto_records_and_the_file_path(tmp_path):
    from pet.chat import exec_status_dialog

    config_dir, workspace = _dirs(tmp_path)
    cfg = _Config(config_dir, workspace, chat_agent_exec_trust_mode="always")
    broker = trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: True,
        config_dir=str(config_dir),
    )
    _ask(broker, _presentation("req-1", tier=2))
    _ask(broker, _presentation("req-2", tier=3))

    text = exec_status_dialog.status_text(cfg)
    assert "最近的免确认执行（最多 5 条）" in text
    assert "py_version" in text
    # 时间是本机时间（`YYYY-MM-DD HH:MM:SS`），风险档是配方分级
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} · py_version · 风险档 L[23]", text)
    assert "记录文件：" in text
    assert str(trust_module.trust_log_path(config_dir)) in text


def test_status_text_says_so_when_the_record_file_is_unreadable(tmp_path):
    """读不到就明说——不许把"读不出来"显示成"没有记录"。"""
    from pet.chat import exec_status_dialog

    cfg = _Config(tmp_path / "cfg-missing", tmp_path, chat_agent_exec_trust_mode="always")
    text = exec_status_dialog.status_text(cfg)
    assert "读不到" in text or "还没有记录" in text


# ---------------------------------------------------------------- P2-1：读记录的边界
# `read_recent` 以前是 `path.stat()` 拿长度、再单独 `open()` 无限读：并发追加时会把
# stat 之后才出现的记录一起读进来（越界），轮转后 stat 到的是旧代、open 到的是新代，
# 于是"读空"或者读错一代。修法：同一句柄 fstat 之后**有界**读取。


def _record_line(request_id: str, ts: int = 1) -> str:
    return json.dumps(
        {"kind": "auto", "request_id": request_id, "recipe_id": "py_version",
         "effective_tier": 2, "request_digest": "d-" + request_id, "mode": "always",
         "ts": ts},
        ensure_ascii=False,
    ) + "\n"


def test_p2_1_an_append_after_the_size_snapshot_is_not_read(tmp_path, monkeypatch):
    """越界读取的确定性注入面：fstat 之后文件继续长大，那一段不属于这次快照。"""
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_record_line(f"r{index}") for index in range(3)),
                    encoding="utf-8")

    real_fstat = os.fstat
    appended: list[int] = []

    def _fstat_then_append(fd):
        info = real_fstat(fd)
        if not appended:
            appended.append(1)
            with path.open("a", encoding="utf-8") as extra:
                for index in range(100, 110):
                    extra.write(_record_line(f"late{index}"))
        return info

    monkeypatch.setattr(trust_module.os, "fstat", _fstat_then_append)
    ids = [item["request_id"] for item in trust_module.read_recent(tmp_path, limit=20)]

    assert appended, "读取必须走同一句柄的 fstat（不是先 stat 路径再另开）"
    assert "late100" not in ids, f"把 fstat 之后才追加的记录也读了进来（越界）：{ids}"
    assert ids == ["r2", "r1", "r0"], ids


def test_p2_1_a_concurrent_appender_never_makes_the_read_crash_or_overflow(tmp_path):
    """并发追加下不越界、不炸：结果要么是完整记录，要么少一条，绝不给半条/异常。"""
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    stop = threading.Event()

    def _append() -> None:
        with path.open("a", encoding="utf-8") as handle:
            index = 0
            while not stop.is_set():
                handle.write(_record_line(f"c{index}", ts=index))
                handle.flush()
                if index % 7 == 0:
                    handle.write('{"kind": "auto", "request_id": "half')  # 半行
                    handle.flush()
                    handle.write('"\n')
                index += 1

    thread = threading.Thread(target=_append, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            recent = trust_module.read_recent(tmp_path, limit=5)
            assert isinstance(recent, list)
            assert len(recent) <= 5, f"limit 没生效：{len(recent)}"
            for item in recent:
                assert isinstance(item, dict) and item.get("kind") == "auto", item
                assert str(item.get("request_id", "")).startswith(("c", "half")), item
    finally:
        stop.set()
        thread.join(15)


def test_p2_1_a_rotation_reads_only_the_current_generation(tmp_path):
    """轮转之后只读当前文件（不回看 `.1`）：最近记录可能不足 5 条，但不是读错一代。"""
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_record_line(f"old{index}") for index in range(5)),
                    encoding="utf-8")
    os.replace(path, path.with_name(path.name + ".1"))
    path.write_text(_record_line("fresh"), encoding="utf-8")

    ids = [item["request_id"] for item in trust_module.read_recent(tmp_path, limit=5)]
    assert ids == ["fresh"], f"轮转之后读到的是旧一代：{ids}"


def test_p2_1_a_garbage_or_null_tail_is_skipped_without_raising(tmp_path):
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        _record_line("ok").encode("utf-8") + b"\x00\x00garbage\n" + b'{"kind": "auto"\n')
    assert [item["request_id"] for item in trust_module.read_recent(tmp_path, limit=5)] == ["ok"]


def test_p2_1_an_empty_current_file_after_rotation_is_empty_not_stale(tmp_path):
    path = trust_module.trust_log_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_record_line(f"old{index}") for index in range(3)),
                    encoding="utf-8")
    os.replace(path, path.with_name(path.name + ".1"))
    assert trust_module.read_recent(tmp_path, limit=5) == []


# ---------------------------------------------------------------- P2-2：关闭记忆的收尾
# `ask()` 开始之后到达的 `close()` 以前不会撤回已经返回的 `allow`（协调器会挡执行，但
# 那条标记一直留着）。契约：授权返回前**复核**一次 close；请求收尾时清掉该 request_id
# 的标记（不泄漏）。


def _unsettled(broker) -> tuple[str, ...]:
    port = getattr(broker, "unsettled_closes", None)
    assert callable(port), "包装器要有一个可读的「还没收尾的关闭标记」端口"
    return tuple(port())


def test_p2_2_a_close_during_ask_is_rechecked_before_the_allow(tmp_path):
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: True, config_dir=str(tmp_path))

    def _cancel_while_granting() -> None:
        broker.close("req-1", "cancelled")

    decision = _ask(broker, on_shown=_cancel_while_granting)

    assert decision.decision == confirm_module.DECISION_CANCELLED, (
        "ask() 期间被取消，却仍然返回了 allow")
    assert inner.ask_count == 1, "被取消的请求交给内层收口（与早到的 close 同一条路径）"
    assert _unsettled(broker) == (), f"关闭标记泄漏：{_unsettled(broker)}"


def test_p2_2_the_close_marker_is_consumed_by_the_ask(tmp_path):
    inner = confirm_module.ManualConfirmBroker()
    broker = trust_module.TrustConfirmBroker(
        inner, trust_provider=lambda: True, config_dir=str(tmp_path))
    broker.close("req-1", "superseded")
    assert _unsettled(broker) == ("req-1",)

    decision = _ask(broker)
    assert decision.decision == confirm_module.DECISION_SUPERSEDED
    assert _unsettled(broker) == (), "被消费的标记必须清掉（否则字典只增不减）"


def test_p2_2_a_plain_allow_leaves_no_marker_behind(tmp_path):
    broker = trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: True,
        config_dir=str(tmp_path),
    )
    for index in range(5):
        assert _ask(broker, _presentation(f"req-{index}")).decision == \
            confirm_module.DECISION_ALLOW
    assert _unsettled(broker) == ()


def test_p2_2_a_late_close_after_the_allow_is_still_recorded_once(tmp_path):
    """allow 之后再来的 close 属于协调器那一层的事：包装器只留一条、下次 ask 就用掉。"""
    broker = trust_module.TrustConfirmBroker(
        confirm_module.ManualConfirmBroker(),
        trust_provider=lambda: True,
        config_dir=str(tmp_path),
    )
    assert _ask(broker, _presentation("req-1")).decision == confirm_module.DECISION_ALLOW
    broker.close("req-1", "cancelled")
    assert _unsettled(broker) == ("req-1",)
    assert _ask(broker, _presentation("req-1")).decision != confirm_module.DECISION_ALLOW
    assert _unsettled(broker) == ()
