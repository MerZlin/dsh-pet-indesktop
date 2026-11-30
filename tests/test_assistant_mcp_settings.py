# -*- coding: utf-8 -*-
"""W15-D4 · MCP 页：默认一个服务器都不启用，来源/版本/启停/失败原因都能看见。

`docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.3 / §16.1 的口径：**只做接口，不做商店**。产品这一
侧只做四件事——把用户写的服务器声明交给 Harness、把它们的样子显示出来、测试连接、记住启停。

四条守卫：

1. **默认不启用任何第三方 server。** 没有配置时 `servers() == []`、`declaration()` 返回
   `None`，子进程环境与接线之前逐字节一致。
2. **声明里只有名字，没有密钥。** header 的凭据写成 `credentialRef`（本进程环境变量名），
   值不落盘、不进声明；落盘文件里出现一个像密钥的字段就写不进去。
3. **失败原因看得见。** 一行的状态来自一次真连接（或注入的探针）：`ready` / `error` /
   `disabled`，`error` 必须带原因，且不把"没连上"说成"没有工具"。
4. **一个 server 坏了不抹掉别人。** 行是逐 server 的，坏的那行红、好的那行照旧。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from pet.assistant import mcp_settings


def _settings(tmp_path: Path) -> mcp_settings.McpSettings:
    return mcp_settings.McpSettings(tmp_path / "mcp.json")


def _stdio_record(server_id: str = "fix") -> dict:
    return {
        "serverId": server_id,
        "label": server_id.upper(),
        "enabled": True,
        "transport": {"kind": "stdio", "command": ["python", "-m", "some_server"]},
        "limits": {"timeoutMs": 10_000},
    }


def _http_record(server_id: str = "web") -> dict:
    return {
        "serverId": server_id,
        "label": "Web",
        "enabled": False,
        "transport": {
            "kind": "http",
            "url": "https://example.test/mcp",
            "headers": [{"name": "Authorization", "credentialRef": "PET_MCP_TOKEN"}],
        },
    }


# --------------------------------------------------------------- 默认
def test_nothing_declared_declares_nothing(tmp_path):
    settings = _settings(tmp_path)
    assert settings.servers() == []
    assert settings.declaration() is None, "默认必须一个字节都不加"
    assert not (tmp_path / "mcp.json").exists() or json.loads(
        (tmp_path / "mcp.json").read_text(encoding="utf-8")
    )["servers"] == []


# --------------------------------------------------------------- 增删改与启停
def test_a_server_is_added_disabled_and_switched_on_by_the_user(tmp_path):
    settings = _settings(tmp_path)
    assert settings.upsert(_http_record()) is None
    row = settings.servers()[0]
    assert row["enabled"] is False, "新加进来的 server 默认是关的：用户自己打开它"
    assert settings.set_enabled("web", True) is None
    assert _settings(tmp_path).servers()[0]["enabled"] is True


def test_switching_a_server_off_survives_a_restart(tmp_path):
    settings = _settings(tmp_path)
    settings.upsert(_stdio_record())
    settings.set_enabled("fix", True)
    settings.set_enabled("fix", False)
    assert _settings(tmp_path).servers()[0]["enabled"] is False


def test_removing_a_server_removes_its_row(tmp_path):
    settings = _settings(tmp_path)
    settings.upsert(_stdio_record())
    assert settings.remove("fix") is None
    assert settings.servers() == []
    assert settings.remove("fix") is not None, "删一个不存在的 server 要如实说"


def test_a_second_entry_with_one_id_updates_it_instead_of_splitting_it(tmp_path):
    settings = _settings(tmp_path)
    assert settings.upsert(_stdio_record()) is None
    changed = _stdio_record()
    changed["label"] = "renamed"
    assert settings.upsert(changed) is None
    servers = settings.servers()
    assert len(servers) == 1, servers
    assert servers[0]["label"] == "renamed"


# --------------------------------------------------------------- 密钥
def test_a_secret_value_in_the_record_is_refused(tmp_path):
    settings = _settings(tmp_path)
    record = _http_record()
    record["transport"]["headers"] = [{"name": "Authorization", "value": "Bearer sk-live"}]
    reason = settings.upsert(record)
    assert reason and "credentialRef" in reason
    assert settings.servers() == []
    stored = (tmp_path / "mcp.json")
    if stored.exists():
        assert "sk-live" not in stored.read_text(encoding="utf-8")


def test_the_declaration_carries_names_never_values(tmp_path):
    settings = _settings(tmp_path)
    settings.upsert(_http_record())
    settings.set_enabled("web", True)
    declaration = settings.declaration()
    text = json.dumps(declaration, ensure_ascii=False)
    assert "credentialRef" in text and "PET_MCP_TOKEN" in text
    assert "Bearer" not in text and "sk-" not in text


# --------------------------------------------------------------- 状态行
def test_rows_show_the_state_a_probe_returned(tmp_path):
    settings = _settings(tmp_path)
    settings.upsert(_stdio_record("good"))
    settings.upsert(_stdio_record("bad"))
    settings.set_enabled("good", True)
    settings.set_enabled("bad", True)

    def probe(declaration):
        return {
            "servers": [
                {
                    "serverId": "good",
                    "status": "ready",
                    "toolCount": 3,
                    "protocolVersion": "2025-06-18",
                    "observedAt": 1,
                    "serverInfo": {"name": "fixture", "version": "1.4.0"},
                    "target": "python",
                    "transport": "stdio",
                },
                {
                    "serverId": "bad",
                    "status": "error",
                    "reason": "the command could not be started",
                    "observedAt": 2,
                    "target": "python",
                    "transport": "stdio",
                },
            ]
        }

    rows = {row["serverId"]: row for row in settings.rows(probe=probe)}
    assert rows["good"]["status"] == "ready"
    assert rows["good"]["serverVersion"] == "1.4.0"
    assert rows["good"]["toolCount"] == 3
    assert rows["bad"]["status"] == "error"
    assert "could not be started" in rows["bad"]["reasonText"]


def test_a_server_that_was_never_connected_is_not_called_ready(tmp_path):
    settings = _settings(tmp_path)
    settings.upsert(_stdio_record())
    rows = settings.rows(probe=lambda declaration: {"servers": []})
    assert rows[0]["status"] == "unknown", rows
    assert rows[0]["reasonText"], "没说过的状态要有一句人话，不能空着"


def test_a_disabled_server_is_not_probed_at_all(tmp_path):
    settings = _settings(tmp_path)
    record = _stdio_record()
    record["enabled"] = False
    settings.upsert(record)
    seen = []

    def probe(declaration):
        seen.append(declaration)
        return {"servers": []}

    rows = settings.rows(probe=probe)
    assert rows[0]["status"] == "disabled"
    assert seen == [], "关着的 server 不该被连一次"


def test_a_broken_probe_is_reported_per_row_and_does_not_lie(tmp_path):
    settings = _settings(tmp_path)
    settings.upsert(_stdio_record())
    settings.set_enabled("fix", True)

    def probe(declaration):
        raise RuntimeError("the binary is not there")

    rows = settings.rows(probe=probe)
    assert rows[0]["status"] == "unknown"
    # 2026-11-23（附项 A-6）：屏上是人话，技术原文进 `reasonDetail`（tooltip/日志），不吞诊断
    said = rows[0]["reasonText"]
    for token in ("RuntimeError", "binary is not there", "Error"):
        assert token not in said, (token, said)
    assert said.strip(), "探针失败也要说一句"
    assert "binary is not there" in rows[0]["reasonDetail"], rows[0]


# --------------------------------------------------------------- 真连接
def test_the_default_probe_really_runs_the_binary(tmp_path, monkeypatch):
    """一次**真**连接：跑 `pet-harness mcp status --json`，不是注入的探针。

    找不到二进制就跳过（开发机上可能没有构建产物），但一旦有二进制，这条就是
    "页面上的「测试连接」真的连了一次"的机器判据——注入的探针只能证明页面搬字段搬对了。
    """
    binary = os.environ.get("PET_HARNESS_BIN")
    if not binary or not Path(binary).is_file():
        pytest.skip("PET_HARNESS_BIN 没有指向一个构建产物")
    monkeypatch.setenv("PET_HARNESS_BIN", binary)
    state = tmp_path / "state"
    state.mkdir()
    fixture = (
        Path(__file__).resolve().parent.parent
        / ".." / "dsh-pet-4.5" / "worktrees" / "harness-4.5"
        / "crates" / "pet-tools" / "tests" / "fixtures" / "mcp_stdio_server.py"
    )
    if not fixture.is_file():
        pytest.skip(f"fixture 不在 {fixture}")
    settings = _settings(tmp_path)
    record = {
        "serverId": "fix",
        "label": "Fix",
        "enabled": True,
        "transport": {
            "kind": "stdio",
            "command": [sys.executable, str(fixture), "--state", str(state)],
        },
        "limits": {"timeoutMs": 20_000},
    }
    assert settings.upsert(record) is None
    rows = settings.rows()
    assert rows[0]["status"] in ("ready", "degraded"), rows
    assert rows[0]["serverName"] == "fixture", rows
    assert rows[0]["serverVersion"] == "1.4.0", rows
    assert rows[0]["toolCount"] >= 4, rows


# --------------------------------------------------------------- 页面
def test_the_page_shows_source_version_state_and_reason(tmp_path, qapp):
    settings = _settings(tmp_path)
    settings.upsert(_http_record())
    settings.upsert(_stdio_record("second"))
    settings.set_enabled("web", True)
    settings.set_enabled("second", True)

    def probe(declaration):
        return {
            "servers": [
                {
                    "serverId": "web",
                    "status": "error",
                    "reason": "HTTP 401",
                    "serverInfo": {"name": "remote", "version": "9.9"},
                },
                {
                    "serverId": "second",
                    "status": "ready",
                    "toolCount": 2,
                    "serverInfo": {"name": "local", "version": "1.0"},
                },
            ]
        }

    page = mcp_settings.McpPage(settings, probe=probe)
    text = page.describe(server_id="web")
    assert "https://example.test/mcp" in text
    assert "9.9" in text
    assert "HTTP 401" in text
    assert "启用" in text
    other = page.describe(server_id="second")
    assert "ready" in other or "就绪" in other


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
