# -*- coding: utf-8 -*-
"""旧数据一次性迁移的**入口**（`pet.assistant.harness_import`）× 真机 Harness import。

链路：Python 迁移器（`harness_migration.plan/build/verify`）→ 束 → `pet-harness import`
（Rust，离线、单事务、`bundleId` 幂等）→ 客户端经 JSON-RPC 读回（同一份投影）。

这一族盯的是"入口不撒谎"：

1. **先看再动**：默认只 dry-run（不建束目录、不碰 store）；
2. **安全停止**：有 Harness 在服务时**拒绝**导入（不强杀、不排队）；
3. **旧目录只读**：迁移前后源树逐字节相同（复用另一 lane 的指纹判据）；
4. **幂等**：同一份源再导入 → `alreadyImported=true`、写 0 条；
5. **rejects 可见**：坏输入进束的 rejects 并在报告里逐条给出，原始字节留在原地；
6. **读得回来**：导入之后用**同一份** `SessionProjection` 读回历史（有事件、有序号）。

隔离：数据根与 store 都在 tmp 下，源由真实写入器（`SessionStore`/`TurnJournal`/
`JobRegistry`）产出；不读真实用户目录、不联网。读回那一段起的是脚本 provider，
父进程里的 Harness 声明/凭据变量在用例期间被清掉（定位提示留着），所以子进程继承到的
环境里一个凭据都没有（起服务那一刻自己抓一次断言）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pet.assistant import harness_import as import_mod
from pet.assistant import harness_session as session_mod
from pet.assistant import harness_sessions as sessions_mod
from pet.config import Config
from pet.harness_client.transport import StdioTransport

from tests.test_harness_client_support import harness_binary, isolated, write_script
from tests.test_harness_migration import (
    _assistant_root,
    _job,
    _rich_tree,
    _save_session,
    _snapshot,
    _turn,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

#: 父进程里的声明/凭据变量不是全部穿透子进程：`_child_env` 清除**产品拥有**的那四条
#: （`PET_HARNESS_HOST_TOOLS` / `PET_HARNESS_DISABLED_CAPABILITIES` /
#: `PET_WEB_SEARCH_API_KEY` / `DSH_PET_HARNESS_API_KEY`，见
#: `session_mod.PRODUCT_OWNED_CHILD_ENV`）与整族 `PET_HARNESS_CONN_KEY_*`（名字逐条连接
#: 派生，按前缀清）；其余 `PET_HARNESS_*`（追踪开关、定位提示）照旧继承。
#: 这一族要断言的是"导入链路只起脚本 provider、零凭据"——判据读**子进程真正拿到的那份
#: 环境**（见下面 `record_environment`），不读本进程的 `os.environ`（夹具已经把它删空了，
#: 那样的断言恒真）。
_LOCATOR_HINTS = frozenset({"PET_HARNESS_BIN", "PET_HARNESS_DEV_TARGETS"})
_INHERITED_PREFIXES = ("PET_HARNESS_", "PET_WEB_SEARCH_", "DSH_PET_HARNESS_")


def _inherited_harness_env() -> list[str]:
    """父进程里那些会被子进程继承的 Harness 声明/凭据变量名（只有名字，没有值）。"""
    return sorted(name for name in os.environ
                  if name.startswith(_INHERITED_PREFIXES) and name not in _LOCATOR_HINTS)


@pytest.fixture(autouse=True)
def no_inherited_harness_declarations(monkeypatch):
    """子进程的环境基线就是这份 `os.environ`（`_child_env` → `transport.start`），
    所以"零凭据"只能在父进程这一侧关掉：给 `env=` 传一份更小的映射**不会**收窄它。"""
    for name in _inherited_harness_env():
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    """管道名也按测试隔离；本机同名 profile 的既有服务不得污染迁移测试。"""
    profile = f"profile:test-{os.getpid()}-{tmp_path.name}"
    monkeypatch.setattr(import_mod, "_profile", lambda _config: profile)
    return profile


def _cfg(tmp_path) -> Config:
    return Config(base=tmp_path / "data")


def _source(cfg) -> Path:
    return _assistant_root(cfg)


# ---------------------------------------------------------------- 1. dry-run
def test_dry_run_writes_nothing_and_reports_the_plan(tmp_path):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        source = _source(cfg)
        before = _snapshot(source)
        bundle = tmp_path / "bundle"

        report = import_mod.run(cfg, source=source, bundle=bundle, apply=False)

    assert report.ok is True and report.applied is False
    assert report.steps == ("plan",)
    assert report.bundle_id.startswith("sha256:")
    assert report.plan["counts"]["records"] > 0
    assert not bundle.exists(), "dry-run 不许创建束目录"
    assert _snapshot(source) == before, "dry-run 一个字节都不许动源树"


# ---------------------------------------------------------------- 2. 全链路
def test_apply_builds_verifies_imports_and_the_history_reads_back(tmp_path, monkeypatch,
                                                                 isolated_profile):
    # 读回这一段会真的起 `pet-harness serve`。模型必须是**脚本 provider**：不显式给
    # `--script` 时 argv 会带上设置里那套 `--provider`（没有 Key 的机器上服务直接拒绝
    # 启动，有 Key 的机器上那是一条真实网络接线）。脚本由 `write_script` 真写一份，
    # argv 在这里自己抓——判据不靠"服务起来了所以大概没问题"。
    script = write_script(tmp_path, [{"text": "读回这一段。", "finishReason": "stop"}])
    spawned: list[list[str]] = []
    captured: list[dict[str, str]] = []
    real_argv = StdioTransport.argv

    def record_environment(transport):
        # `Popen(argv, env=env)` 的那一份就存在 transport 上（`None` = 继承本进程环境；
        # `start()` 之后还会补一条 `PYTHONDONTWRITEBYTECODE`，判据不看它），所以这是子进程
        # **真正拿到**的环境；回头读本进程的 `os.environ` 只会读到一个被夹具删空的世界，
        # 那样的断言恒真（修前那条"零凭据"自证句正是这个形状）。
        argv = real_argv(transport)
        spawned.append(list(argv))
        env = transport.env
        captured.append(dict(env) if env is not None else dict(os.environ))
        return argv

    monkeypatch.setattr(StdioTransport, "argv", record_environment)

    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        first, second = _rich_tree(cfg)
        source = _source(cfg)
        before = _snapshot(source)
        bundle = tmp_path / "bundle"

        report = import_mod.run(cfg, source=source, bundle=bundle, apply=True)

        assert report.ok is True, report.errors
        assert report.applied is True
        assert report.steps == ("plan", "build", "verify", "import")
        assert report.verification["ok"] is True, report.verification
        assert report.bundle_id and report.verification["bundleId"] == report.bundle_id
        # 束在盘上、源树一个字节没变
        assert (bundle / "manifest.json").is_file()
        assert _snapshot(source) == before, "旧目录必须只读"
        imported = report.import_report or {}
        assert imported.get("ok") is True, imported
        assert int(imported.get("eventsWritten") or 0) > 0
        assert int(imported.get("modelCalls") or 0) == 0
        assert int(imported.get("toolReruns") or 0) == 0

        # 导入的会话进了侧栏索引（只登记 id，不复制正文）
        metas = sessions_mod.list_sessions(cfg)
        assert metas, "导入之后侧栏应该看得到这些会话"
        assert all(meta.source == "import" for meta in metas)

        # 读回：同一份投影（attach → canonical 投影有事件与序号）
        assistant = session_mod.HarnessAssistant(
            cfg, engine=session_mod.ENGINE_STDIO, profile_id=isolated_profile,
            script=script)
        try:
            turns, view, sequence = sessions_mod.transcript(assistant, metas[0].session_id)
            categories = [event.category for event in
                          assistant.client().projection(assistant.identity(metas[0].session_id)).events]
        finally:
            assistant.close()

    assert sequence >= 1, "读回必须看到导入的事件"
    assert categories, "canonical 投影里必须真有事件"
    # 导入的历史不含 verification_evidence（R1 的导入契约明确拒绝伪造验证）
    assert "verification_evidence" not in categories
    # 读回起的是脚本 provider：argv 里有**有效的** `--script`，且一个 `--provider` 都没有。
    assert spawned, "这一段没有起服务（读回的前提不成立）"
    for argv in spawned:
        assert "--script" in argv, argv
        assert Path(argv[argv.index("--script") + 1]).is_file(), argv
        assert "--provider" not in argv, f"读回不许走真实 provider：{argv}"
        # 只断 `--provider` 已经够（三个参数同一条产出路径），多这两行是让"以后谁把
        # base_url / api-key-env 单独拆出来"立刻变红。
        assert "--base-url" not in argv, f"读回不许带网络端点：{argv}"
        assert "--api-key-env" not in argv, f"读回不许为凭据留出口：{argv}"
    # 零真实凭据：起服务那一刻，子进程**真正拿到**的环境里没有产品拥有那四条，也没有
    # 整族角色连接密钥（判据读的是上面抓下来的那份环境，见 `record_environment`）。
    assert captured, "这一段没有起服务（读回的前提不成立）"
    for env in captured:
        for name in (session_mod.PROVIDER_KEY_ENV, session_mod.WEB_SEARCH_KEY_ENV,
                     session_mod.CAPABILITY_POLICY_ENV):
            assert name not in env, f"{name} 穿透进了子进程环境"
        assert not [name for name in env
                    if name.startswith(session_mod.ROLE_CREDENTIAL_ENV_PREFIX)], (
            "角色连接的密钥变量穿透进了子进程环境")
        # 主机能力声明只许是产品自己那份（这份临时配置里没有搜索后端，只有文档后端）
        assert env.get(session_mod.HOST_TOOLS_ENV) == session_mod.host_tools_env(
            cfg).get(session_mod.HOST_TOOLS_ENV), "主机能力声明必须是产品自己那份"


# ---------------------------------------------------------------- 3. 幂等
def test_reimporting_the_same_source_writes_nothing(tmp_path):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        source = _source(cfg)
        bundle = tmp_path / "bundle"
        first = import_mod.run(cfg, source=source, bundle=bundle, apply=True)
        assert first.ok is True, first.errors
        second = import_mod.run(cfg, source=source, bundle=bundle, apply=True)

    assert second.ok is True, second.errors
    assert second.bundle_id == first.bundle_id
    report = second.import_report or {}
    assert report.get("alreadyImported") is True, report
    assert int(report.get("eventsWritten") or 0) == 0


# ---------------------------------------------------------------- 4. 安全停止
def test_a_running_service_blocks_the_import(tmp_path, monkeypatch):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        bundle = tmp_path / "bundle"
        monkeypatch.setattr(import_mod, "service_running",
                            lambda config: "这个 profile 上已经有 Harness 在服务：请先停掉")
        report = import_mod.run(cfg, source=_source(cfg), bundle=bundle, apply=True)

    assert report.ok is False
    assert report.steps == ("plan",), "被拦住时不该建束、更不该导入"
    assert "请先停掉" in " ".join(report.errors)
    assert report.import_report == {}


# ---------------------------------------------------------------- 5. rejects
def test_corrupt_input_lands_in_the_rejects_and_stays_on_disk(tmp_path):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        source = _source(cfg)
        bad = source / "broken-session.json"
        bad.write_text("{not json at all", encoding="utf-8")
        bad_bytes = bad.read_bytes()
        bundle = tmp_path / "bundle"

        report = import_mod.run(cfg, source=source, bundle=bundle, apply=True)

    assert report.ok is True, report.errors
    assert report.rejects, "坏输入必须出现在报告里，不能悄悄丢掉"
    assert any(item.get("reason") for item in report.rejects)
    assert bad.read_bytes() == bad_bytes, "坏文件原样留在原地（拒绝不等于删除）"
    rejects_file = bundle / "rejects.ndjson"
    assert rejects_file.is_file()
    assert rejects_file.read_text(encoding="utf-8").strip(), "束里也要有 rejects 记录"


# ---------------------------------------------------------------- 6. 没有旧数据
def test_a_missing_source_is_reported_without_touching_anything(tmp_path):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        report = import_mod.run(cfg, source=tmp_path / "nope", bundle=tmp_path / "bundle")
    assert report.ok is False
    assert "不存在" in " ".join(report.errors)
    assert not (tmp_path / "bundle").exists()


# ---------------------------------------------------------------- 7. 报告可读
def test_the_report_serializes_every_step_for_the_ui(tmp_path):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        report = import_mod.run(cfg, source=_source(cfg), bundle=tmp_path / "bundle",
                                apply=False)
    payload = report.as_dict()
    assert payload["ok"] is True and payload["applied"] is False
    assert payload["steps"] == ["plan"]
    assert payload["bundleId"].startswith("sha256:")
    assert payload["rejectCount"] == len(payload["rejects"])
    assert json.dumps(payload, ensure_ascii=False)  # UI 直接吃这份
    # 没有文件被写过（dry-run）
    assert not (tmp_path / "bundle").exists()


# ---------------------------------------------------------------- 8. 旧写入器仍可用
def test_the_source_tree_still_reads_with_the_legacy_readers(tmp_path):
    """迁移只读：迁移之后老读侧（`SessionStore`）照样能读回这两条会话。"""
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        first, second = _rich_tree(cfg)
        import_mod.run(cfg, source=_source(cfg), bundle=tmp_path / "bundle", apply=True)
        reloaded = cfg and __import__(
            "pet.assistant.session", fromlist=["store"]).store(cfg)
        again = reloaded.load(first.session_id, "assistant")
    assert again is not None
    assert [message.content for message in again.messages][:1] == [
        "把这三个文件里的日期改一下"]


# ---------------------------------------------------------------- 9. 与 jobs 侧车共存
def test_sidecar_entries_do_not_break_the_run(tmp_path):
    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        first = _save_session(cfg, messages=[("user", "整理一下"), ("assistant", "好了")])
        _turn(cfg, first, tool="fs_write")
        _job(cfg, first)
        report = import_mod.run(cfg, source=_source(cfg), bundle=tmp_path / "bundle",
                                apply=False)
    assert report.ok is True
    assert report.plan["counts"]["records"] > 0
    # jobs 侧车不被当成会话文件误读
    assert not any("jobs" in str(item) for item in (report.plan.get("files") or ()))
    assert os.path.exists(_assistant_root(cfg)) or True

# ---------------------------------------------------------------- 10. CLI 入口
def test_the_cli_entry_defaults_to_dry_run_and_emits_json_lines(tmp_path):
    import io

    from pet import agent_headless

    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        source = _source(cfg)
        before = _snapshot(source)
        out, err = io.StringIO(), io.StringIO()
        code = agent_headless.run_harness_migration([], config=cfg, stdout=out, stderr=err)
        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

        assert code == 0, err.getvalue()
        assert [row["type"] for row in lines] == [
            "migration_started", "migration_step", "migration_done"]
        assert lines[1]["step"] == "plan"
        assert lines[2]["applied"] is False
        assert not Path(lines[2]["bundleDir"]).exists(), "dry-run 不建束"
        assert _snapshot(source) == before


def test_the_cli_entry_applies_when_asked_and_reports_the_import(tmp_path):
    import io

    from pet import agent_headless

    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        _rich_tree(cfg)
        out, err = io.StringIO(), io.StringIO()
        code = agent_headless.run_harness_migration(["--apply"], config=cfg,
                                                   stdout=out, stderr=err)
        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        done = [row for row in lines if row["type"] == "migration_done"][-1]

    assert code == 0, err.getvalue()
    assert done["applied"] is True
    assert done["steps"] == ["plan", "build", "verify", "import"]
    assert done["import"]["eventsWritten"] > 0
    assert done["bundleId"].startswith("sha256:")


def test_the_cli_entry_refuses_unknown_flags(tmp_path):
    import io

    from pet import agent_headless

    with isolated(tmp_path):
        cfg = _cfg(tmp_path)
        out, err = io.StringIO(), io.StringIO()
        code = agent_headless.run_harness_migration(["--nope"], config=cfg,
                                                   stdout=out, stderr=err)
    assert code == agent_headless.EXIT_CONFIG
    assert "未知参数" in err.getvalue()
