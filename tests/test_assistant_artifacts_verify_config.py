# -*- coding: utf-8 -*-
"""W58：`VerifySpec {mode: "artifacts"}` 的**配置落点**。

缺陷原文（T13 实机结论）：产品侧 `verification_spec()` 只产 `command` spec，
`artifacts` 一档**没有配置落点**——用户在设置页/`config.json` 里无论怎么写，
都造不出"按产物校验"这一档，所以「产物已核对」那句话本批根本出不来。

这里钉五条：

1. **同一个配置面**：还是那一项 `assistant_harness_verify`，没有第二个键；
2. **同一套序列化**：命令档认"JSON 数组 / 一行命令"，产物档认"`artifacts` 这个词 /
   `{"mode": "artifacts"}` 这个 JSON 对象"——都由 `verification_spec` 一处解析；
3. **产物清单不由用户填**：Harness 从这一回合自己的写入里取判据，所以提交里带
   `artifacts`（或 `command`/`cwd`/`expectExitCode`）是**具名拒绝**，不是静默忽略；
4. **命令档一字未改**（回归：旧写法行为不动）；
5. 读数（`settings.verify_mode_facts`）认得这一档，界面照实说"没做功能检查"。
"""

from __future__ import annotations

import json

import pytest

from pet.assistant import harness_session as session_mod
from pet.assistant import settings as settings_mod
from pet.config import Config


def _cfg(tmp_path, value):
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_verify", value)
    return config


def _workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


# ---------------------------------------------------------------- 落点存在
@pytest.mark.parametrize("written", ["artifacts", " ARTIFACTS ", '{"mode": "artifacts"}',
                                     '{"mode":"artifacts","expectExitCode":null}'])
def test_the_config_surface_can_declare_the_artifacts_tier(tmp_path, written):
    """写 `artifacts`（或那个 JSON 对象）⇒ 提交的那一份就是产物档 spec。

    `expectExitCode: null` 是**没有那个字段**（Rust 侧 `map(|f| !f.is_null())` 同一口径），
    所以它与最小写法等价。
    """
    workspace = _workspace(tmp_path)
    config = _cfg(tmp_path, written)
    assert session_mod.verification_default(config, workspace) == {
        "mode": session_mod.VERIFY_MODE_ARTIFACTS}, written


def test_the_tier_survives_a_config_file_round_trip(tmp_path):
    """写进 `config.json` 再读回来，那一档还是那一档（不是只在内存里成立）。"""
    workspace = _workspace(tmp_path)
    config = _cfg(tmp_path, "artifacts")
    assert config.save() is True
    reopened = Config(base=tmp_path / "config-root")
    assert session_mod.verification_default(reopened, workspace) == {
        "mode": session_mod.VERIFY_MODE_ARTIFACTS}


def test_the_reading_names_the_artifacts_tier_and_what_it_does_not_check(tmp_path):
    """界面读数：档位名是 `artifacts`，而且必须说"没做功能验证"。"""
    config = _cfg(tmp_path, "artifacts")
    mode, detail = settings_mod.verify_mode_facts(config)
    assert mode == "artifacts", (mode, detail)
    assert "产物" in detail, detail
    assert "没有做功能验证" in detail, detail
    # 只说"没做功能验证"还不够：那句话必须把"不是测试通过"也说出来（否定的形态，
    # 不是把「测试通过」当成结论去声称）。
    assert "不是「测试通过」" in detail, detail


# ---------------------------------------------------------------- 同一套序列化
def test_the_command_tier_is_unchanged(tmp_path):
    """回归：命令写法一位没变（JSON 数组 → command spec，一行命令照旧 shlex）。"""
    workspace = _workspace(tmp_path)
    listed = _cfg(tmp_path / "listed", json.dumps(["cmd", "/c", "exit", "0"]))
    assert session_mod.verification_default(listed, workspace) == {
        "command": ["cmd", "/c", "exit", "0"],
        "cwd": str(workspace),
        "expectExitCode": 0,
    }
    line = _cfg(tmp_path / "line", "cmd /c exit 0")
    spec = session_mod.verification_default(line, workspace)
    assert spec is not None and spec["command"][0] == "cmd", spec


def test_a_user_supplied_artifact_list_is_refused_by_name(tmp_path):
    """产物清单**不由用户填**：Harness 从这一回合自己的写入里取那份期望。

    所以写了就被**具名拒绝**（不是忽略）：那一档的判据是 Harness 的记录，用户塞一份
    清单进去只会得到"看起来声明了、其实没被用"——Harness 自己对 `command`/`cwd` 也是
    这么拒的（`parse_verify_spec`）。
    """
    workspace = _workspace(tmp_path)
    config = _cfg(tmp_path, '{"mode": "artifacts", "artifacts": ["stub-note.txt"]}')
    with pytest.raises(session_mod.VerifyConfigError) as caught:
        session_mod.verification_default(config, workspace)
    assert "artifacts" in str(caught.value), str(caught.value)


@pytest.mark.parametrize("field", ["command", "cwd", "expectExitCode"])
def test_the_other_tiers_fields_are_refused_in_the_artifacts_tier(tmp_path, field):
    """产物档不收命令档的字段（写了就是写了，不许静默丢掉）。"""
    workspace = _workspace(tmp_path)
    payload = {"mode": "artifacts", field: ["x"] if field == "command" else "x"}
    config = _cfg(tmp_path, json.dumps(payload))
    with pytest.raises(session_mod.VerifyConfigError) as caught:
        session_mod.verification_default(config, workspace)
    assert field in str(caught.value), str(caught.value)


def test_an_unknown_mode_is_refused_by_name(tmp_path):
    """认不出的 `mode` 具名拒绝（不许猜成命令档）。"""
    workspace = _workspace(tmp_path)
    config = _cfg(tmp_path, '{"mode": "artefacts"}')
    with pytest.raises(session_mod.VerifyConfigError) as caught:
        session_mod.verification_default(config, workspace)
    assert "artefacts" in str(caught.value), str(caught.value)


def test_blank_and_off_still_declare_no_spec(tmp_path):
    """缺省 / 空白 / off 仍是"不声明判据"（W30-N07 §4 不动：产品不替用户补产物档）。"""
    workspace = _workspace(tmp_path)
    assert session_mod.verification_default(_cfg(tmp_path / "blank", ""), workspace) is None
    for off in ("off", "none", "false", "0", "no"):
        assert session_mod.verification_default(
            _cfg(tmp_path / f"off-{off}", off), workspace) is None, off
