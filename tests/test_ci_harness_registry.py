# -*- coding: utf-8 -*-
"""`scripts/ci_harness_registry.py`：三端同一条 reason-code 注册表路径的判据。

这个脚本是 CI 的供给面：有 Harness 源码树就用源码导出，否则用本平台
`pet-harness reason-codes`；两者都没有时读随仓库提交的机器生成快照
（`tests/fixtures/harness_reason_codes.json`）——仍不跳过。只要有活源，就必须与快照
一致，漂移判红，快照因此不会变成无人维护的第二真源。

本文件钉住"怎么算对"与"失败不是跳过"，不联网、不构建、不碰 Qt。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import ci_harness_registry as registry

EVENT_RS = '''\
pub const REASON_STREAM_IDLE_TIMEOUT: &str = "stream_idle_timeout";

pub const REASON_CODES_COMPLETED: &[&str] = &["completed_verified"];
pub const REASON_CODES_DELIVERED_UNVERIFIED: &[&str] = &["delivered_without_criteria"];
pub const REASON_CODES_FAILED: &[&str] = &[
    "provider_error",
    REASON_STREAM_IDLE_TIMEOUT,
];
pub const REASON_CODES_CANCELLED: &[&str] = &["user_cancelled"];
pub const REASON_CODES_BUDGET: &[&str] = &["budget_wall_clock"];
'''


def _event_rs(tmp_path: Path, body: str = EVENT_RS) -> Path:
    path = tmp_path / registry.REGISTRY_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _tree(event_rs: Path) -> str:
    return str(event_rs.parents[3])


def _no_engine(monkeypatch):
    monkeypatch.delenv(registry.ENV_SRC, raising=False)
    monkeypatch.delenv(registry.ENV_BIN, raising=False)
    monkeypatch.setattr(registry, "find_binary", lambda hint=None: None)
    monkeypatch.setattr(registry, "find_source", lambda hint=None, binary=None: None)


def _snapshot(tmp_path: Path, event_rs: Path) -> Path:
    """从一棵临时源码树生成快照（走脚本自己的 --snapshot）。"""
    target = tmp_path / "snapshot.json"
    assert registry.main(["--src", _tree(event_rs), "--snapshot", str(target)]) == 0
    return target


def test_source_export_resolves_constants_in_place(tmp_path):
    """常量引用要按源码里的位置展开，不是抄一份字符串。"""
    payload = registry.registry_from_source(_event_rs(tmp_path))
    assert payload["schema"] == registry.SCHEMA
    assert payload["terminals"]["failed"] == ["provider_error", "stream_idle_timeout"]
    assert payload["terminals"]["budget"] == ["budget_wall_clock"]


def test_a_missing_group_is_refused(tmp_path):
    body = EVENT_RS.replace(
        'pub const REASON_CODES_BUDGET: &[&str] = &["budget_wall_clock"];', "")
    with pytest.raises(registry.RegistryError, match="REASON_CODES_BUDGET"):
        registry.registry_from_source(_event_rs(tmp_path, body))


def test_an_empty_group_is_refused(tmp_path):
    body = EVENT_RS.replace('&["budget_wall_clock"];', "&[];")
    with pytest.raises(registry.RegistryError, match="空表"):
        registry.registry_from_source(_event_rs(tmp_path, body))


@pytest.mark.parametrize("payload, fragment", [
    ({"schema": "v0", "terminals": {"failed": ["x"]}}, "schema"),
    ({"schema": registry.SCHEMA}, "terminals"),
    ({"schema": registry.SCHEMA, "terminals": {"failed": []}}, "非空数组"),
    ({"schema": registry.SCHEMA, "terminals": {"failed": [1]}}, "非字符串码"),
])
def test_a_malformed_binary_export_is_refused(payload, fragment):
    """导出的形状不对就判红：空表会让"一个都不许漏"恒真。"""
    with pytest.raises(registry.RegistryError, match=fragment):
        registry.validate(payload, "test")


def test_nothing_available_at_all_still_fails_instead_of_skipping(monkeypatch, capsys, tmp_path):
    """源码、二进制、快照都不在时退出码 2——兜底不是"随便放行"。"""
    _no_engine(monkeypatch)
    assert registry.main(["--fixture", str(tmp_path / "missing.json")]) == 2
    stderr = capsys.readouterr().err
    assert "既没有 Harness 源码树" in stderr and registry.ENV_BIN in stderr


def test_the_snapshot_is_the_fallback_when_no_engine_exists(tmp_path, monkeypatch, capsys):
    """没有源码也没有二进制：读随仓库提交的机器生成快照，三端因此默认能过。"""
    snapshot = _snapshot(tmp_path, _event_rs(tmp_path))
    _no_engine(monkeypatch)
    out = tmp_path / "registry.json"
    env_file = tmp_path / "github-env"
    assert registry.main(["--fixture", str(snapshot), "--out", str(out),
                          "--env-file", str(env_file)]) == 0
    assert "registry source: snapshot:" in capsys.readouterr().out
    assert f"{registry.ENV_REGISTRY}={out.resolve()}" in env_file.read_text(encoding="utf-8")
    assert json.loads(out.read_text(encoding="utf-8"))["terminals"]["failed"] == [
        "provider_error", "stream_idle_timeout"]


def test_a_live_export_that_disagrees_with_the_snapshot_is_red(tmp_path, monkeypatch, capsys):
    """有活源就实时导出并核对快照：漂移判红，别让快照腐烂。"""
    monkeypatch.delenv(registry.ENV_BIN, raising=False)
    event_rs = _event_rs(tmp_path / "src")
    snapshot = _snapshot(tmp_path, event_rs)
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    payload["terminals"]["budget"].append("budget_new")
    snapshot.write_text(json.dumps(payload), encoding="utf-8")
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(snapshot)]) == 1
    assert "注册表漂移" in capsys.readouterr().err


def test_a_live_export_that_matches_the_snapshot_passes(tmp_path, monkeypatch):
    monkeypatch.delenv(registry.ENV_BIN, raising=False)
    event_rs = _event_rs(tmp_path)
    snapshot = _snapshot(tmp_path, event_rs)
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(snapshot),
                          "--out", str(tmp_path / "out.json")]) == 0
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(snapshot),
                          "--check", str(snapshot)]) == 0


def test_a_live_source_without_a_snapshot_is_red(tmp_path, monkeypatch, capsys):
    """活源在、快照不在 → 判红：兜底必须随仓库走，不能只活在某台机器上。"""
    monkeypatch.delenv(registry.ENV_BIN, raising=False)
    event_rs = _event_rs(tmp_path)
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(tmp_path / "nope.json")]) == 1
    assert "没有兜底快照" in capsys.readouterr().err


def test_the_snapshot_carries_provenance_with_the_engine_identity(tmp_path):
    """快照要自证来源：生成命令、时间、源码文件；引擎在时还要产物 SHA-256。"""
    snapshot = _snapshot(tmp_path, _event_rs(tmp_path))
    provenance = json.loads(snapshot.read_text(encoding="utf-8"))["provenance"]
    assert provenance["command"] == "pet-harness reason-codes"
    assert provenance["generator"].startswith("python scripts/ci_harness_registry.py --snapshot")
    assert provenance["generatedAt"].endswith("Z")
    assert provenance["source"] == registry.REGISTRY_REL.as_posix()
    assert provenance["engine"] is None or set(provenance["engine"]) == {
        "name", "version", "target", "sha256"}


def test_the_export_lands_on_disk_and_in_the_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv(registry.ENV_SRC, raising=False)
    monkeypatch.delenv(registry.ENV_BIN, raising=False)
    event_rs = _event_rs(tmp_path)
    snapshot = _snapshot(tmp_path, event_rs)
    out = tmp_path / "reason-codes.json"
    env_file = tmp_path / "github-env"
    env_file.write_text("EXISTING=1\n", encoding="utf-8")
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(snapshot),
                          "--out", str(out), "--env-file", str(env_file)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["schema"] == registry.SCHEMA
    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "EXISTING=1"
    assert f"{registry.ENV_REGISTRY}={out.resolve()}" in lines


def test_check_mode_passes_on_the_same_registry_and_fails_on_drift(tmp_path, monkeypatch):
    """快照门：同一份过；拿一份多了一个码的副本比就是漂移。"""
    monkeypatch.delenv(registry.ENV_SRC, raising=False)
    monkeypatch.delenv(registry.ENV_BIN, raising=False)
    event_rs = _event_rs(tmp_path)
    snapshot = _snapshot(tmp_path, event_rs)
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(snapshot),
                          "--check", str(snapshot)]) == 0
    tampered = tmp_path / "tampered.json"
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    payload["terminals"]["budget"].append("budget_new")
    tampered.write_text(json.dumps(payload), encoding="utf-8")
    assert registry.main(["--src", _tree(event_rs), "--fixture", str(snapshot),
                          "--check", str(tampered)]) == 1
