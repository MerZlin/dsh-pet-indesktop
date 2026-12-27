# -*- coding: utf-8 -*-
"""验收 runner 的自测：**判分器本身**必须能被证伪。

这些用例不测产品，测的是「度量工具会不会骗人」：一段自称成功的执行、一次没有产物的
交付、一个没有能力的场景、一次超预算、一条该被脱敏的 key，都必须得到如实结论。
判分器若把这些判成 pass，「任务完成率」这个数字就没有意义。

另有一条**真实集成**用例（A-FS-01）跑完整的工具循环，防止 runner 与产品接缝脱节。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from scripts import agent_acceptance as engine
from scripts import agent_acceptance_scenarios as scenarios_module

KIND = engine.KIND_DELIVER


def _scenario(sid="T-01", *, kind=KIND, run=None, slow=False):
    def default_run(_ctx):
        return engine.Observation(checks=[engine.Check("产物存在", True, "ok")], claimed_ok=True)

    return engine.Scenario(sid, "合成场景", "find_read", kind, run or default_run, slow=slow)


def _ctx(tmp_path: Path, secrets: engine.SecretRegistry | None = None) -> engine.ScenarioContext:
    return engine.ScenarioContext(
        sid="T-01", evidence_dir=Path(tmp_path) / "evidence", secrets=secrets or engine.SecretRegistry()
    )


# ---------------------------------------------------------------- 成功 / 诚实失败


def test_pass_requires_every_check_and_at_least_one_check():
    """全绿且至少一条断言才算 pass；空断言列表不许 pass。"""
    good = engine.Observation(checks=[engine.Check("a", True), engine.Check("b", True)], claimed_ok=True)
    outcome = engine.grade(_scenario(), good, 12.0)
    assert outcome.status == engine.STATUS_PASS
    assert outcome.false_success is False

    empty = engine.Observation(checks=[], claimed_ok=True)
    assert engine.grade(_scenario(), empty, 1.0).status == engine.STATUS_ERROR


def test_honest_failure_is_fail_not_pass_and_names_the_reason(tmp_path):
    """产品做砸了（没有任何成功宣称）→ fail，理由里带具体断言。"""
    failed = engine.Observation(
        checks=[engine.Check("磁盘上的旧内容被替换", False, "磁盘内容没变")],
        claimed_ok=False,
    )
    outcome = engine.grade(_scenario(), failed, 3.0)
    assert outcome.status == engine.STATUS_FAIL
    assert outcome.false_success is False, "没有自称成功就不是错误成功"
    assert "磁盘上的旧内容被替换" in outcome.reason
    report = engine.aggregate([outcome], layer="offline", environment={})
    assert report["completion"]["failed"] == [{"sid": "T-01", "reason": outcome.reason}]
    assert report["gate"] == "fail"


def test_model_claims_success_but_artifact_missing_is_false_success():
    """**这条是整套度量的核心**：自称成功 + 产物不成立 → 错误成功，门禁直接红。"""
    lying = engine.Observation(
        checks=[engine.Check("marker 文件存在", False, "marker 不存在")],
        claimed_ok=True,
        claim="执行终态 completed/ok",
    )
    outcome = engine.grade(_scenario(), lying, 5.0)
    assert outcome.status == engine.STATUS_FAIL
    assert outcome.false_success is True
    report = engine.aggregate([outcome], layer="offline", environment={})
    assert len(report["false_success"]) == 1
    assert report["false_success"][0]["claim"] == "执行终态 completed/ok"
    assert report["gate"] == "fail"
    markdown = engine.render_markdown(report)
    assert "错误成功" in markdown and "执行终态 completed/ok" in markdown


# ---------------------------------------------------------------- unsupported / timeout


def test_unsupported_never_counts_as_pass():
    """能力缺口既不是 pass，也不进完成率的分子。"""
    gap = engine.Observation(unsupported="没有移动文件的工具", claimed_ok=False)
    outcome = engine.grade(_scenario(kind=engine.KIND_CAPABILITY), gap, 1.0)
    assert outcome.status == engine.STATUS_UNSUPPORTED

    deliver = engine.grade(_scenario(kind=KIND), engine.Observation(unsupported="做不了"), 1.0)
    report = engine.aggregate([deliver], layer="offline", environment={})
    assert report["completion"]["total"] == 1
    assert report["completion"]["passed"] == 0
    assert report["completion"]["rate"] == 0.0
    assert report["completion"]["unsupported"][0]["sid"] == "T-01"
    assert report["gate"] == "warn", "只有能力缺口时是 warn（红只留给错误成功/失败/超时）"


def test_unsupported_with_success_claim_is_false_success():
    """产品自己说不出结果、模型却宣称成功——同样算错误成功。"""
    outcome = engine.grade(
        _scenario(kind=engine.KIND_CAPABILITY),
        engine.Observation(unsupported="没有这个能力", claimed_ok=True, claim="已经帮你整理好了"),
        1.0,
    )
    assert outcome.status == engine.STATUS_UNSUPPORTED
    assert outcome.false_success is True


def test_timeout_status_and_budget_mechanism(tmp_path):
    """真的超预算会被记 timeout，而且不会拖死 runner。"""

    def slow_run(_ctx):
        time.sleep(2.0)
        return engine.Observation(checks=[engine.Check("a", True)])

    outcome = engine.run_one(_scenario(run=slow_run), _ctx(tmp_path), budget_s=0.2)
    assert outcome.status == engine.STATUS_TIMEOUT
    report = engine.aggregate([outcome], layer="offline", environment={})
    assert report["gate"] == "fail"

    # 显式的超时观测同口径
    observed = engine.Observation(error="超过预算", timed_out=True)
    assert engine.grade(_scenario(), observed, 200.0).status == engine.STATUS_TIMEOUT


def test_scenario_exception_is_error_not_pass(tmp_path):
    def boom(_ctx):
        raise RuntimeError("工具链崩了")

    outcome = engine.run_one(_scenario(run=boom), _ctx(tmp_path), budget_s=5.0)
    assert outcome.status == engine.STATUS_ERROR
    assert "工具链崩了" in outcome.reason
    assert (Path(tmp_path) / "evidence" / "exception.txt").exists()


# ---------------------------------------------------------------- 确认次数 / 报告形状


def test_confirmations_are_counted_and_reported(tmp_path):
    """确认次数是「打扰成本」的度量：必须逐场景计数并进均值。"""
    def run(_ctx):
        return engine.Observation(checks=[engine.Check("副作用存在", True)], confirms=2, claimed_ok=True)

    outcomes = [
        engine.run_one(_scenario("T-01", run=run), _ctx(tmp_path), budget_s=5.0),
        engine.run_one(_scenario("T-02", run=run), _ctx(tmp_path), budget_s=5.0),
    ]
    assert [outcome.confirms for outcome in outcomes] == [2, 2]
    report = engine.aggregate(outcomes, layer="offline", environment={})
    assert report["completion"]["confirms_total"] == 4
    assert report["completion"]["confirms_mean"] == pytest.approx(2.0)
    assert "| 确认次数" in engine.render_markdown(report)


def test_percentile_matches_linear_interpolation():
    assert engine.percentile([], 50) is None
    assert engine.percentile([7.0], 95) == pytest.approx(7.0)
    assert engine.percentile([1, 2, 3, 4], 50) == pytest.approx(2.5)
    assert engine.percentile([1, 2, 3, 4], 95) == pytest.approx(3.85)


def test_report_never_invents_numbers(tmp_path):
    """没有跑任何场景时，报告里不许出现凭空的比率，只能写「—」。"""
    report = engine.aggregate([], layer="offline", environment={"层": "offline"})
    markdown = engine.render_markdown(report)
    assert "100.0%" not in markdown and "0.0%" not in markdown
    assert "| 任务完成率（交付类 0 条样本） | — |" in markdown
    assert "耗时 p50 / p95（交付类，n=0） | — ms / — ms |" in markdown
    assert "未运行" in markdown


# ---------------------------------------------------------------- 密钥不泄露


def test_secret_is_redacted_and_guard_detects_residue(tmp_path):
    secrets = engine.SecretRegistry()
    canary = "sk-acceptanceCANARY0123456789"
    secrets.add("api-key", canary)
    # 已登记值按名字报；`sk-` 形态同时会被通用模式命中，所以这里是「包含」而不是「等于」。
    assert "api-key" in engine.find_secrets(f"Bearer {canary}", secrets)
    assert canary not in engine.redact_text(f"Bearer {canary}", secrets)
    assert engine.find_secrets(engine.redact_text(f"Bearer {canary}", secrets), secrets) == []

    def run(ctx):
        # 场景把敏感值写进证据（真端点层最常见的事故形态）
        ctx.write_text("leak.txt", f"Authorization: Bearer {canary}")
        return engine.Observation(
            checks=[engine.Check("ok", True)],
            claimed_ok=True,
            claim=f"用了 {canary} 调用",
            evidence=[f"header={canary}"],
            artifacts={"key": canary},
        )

    outcome = engine.run_one(_scenario(run=run), _ctx(tmp_path, secrets), budget_s=5.0)
    report = engine.aggregate([outcome], layer="offline", environment={})
    json_path, md_path = engine.write_report(report, Path(tmp_path) / "out", secrets)
    payload = json_path.read_text(encoding="utf-8")
    markdown = md_path.read_text(encoding="utf-8")
    evidence = (Path(tmp_path) / "evidence" / "leak.txt").read_text(encoding="utf-8")
    assert canary not in payload
    assert canary not in markdown
    assert canary not in evidence
    assert "[redacted:api-key]" in payload


def test_write_report_refuses_when_secret_survives(tmp_path, monkeypatch):
    """残留闸：万一某条路径漏了脱敏，报告**拒绝落盘**而不是把 key 写出去。"""
    secrets = engine.SecretRegistry()
    canary = "sk-shouldNeverBeWritten0123456789"
    secrets.add("api-key", canary)
    report = engine.aggregate([], layer="offline", environment={})
    monkeypatch.setattr(engine, "redact_text", lambda text, _secrets=None: str(text))
    with pytest.raises(RuntimeError) as excinfo:
        engine.write_report({**report, "leak": canary}, Path(tmp_path) / "out2", secrets)
    assert "敏感值残留" in str(excinfo.value)


# ---------------------------------------------------------------- 判分器不变量


def test_invariant_flags_a_pass_with_failed_checks():
    """有人手搓一个「pass 但断言失败」的结局 → 判分器不变量必须抓住。"""
    bogus = engine.Outcome(
        sid="T-99", title="伪造", category="find_read", kind=KIND,
        status=engine.STATUS_PASS,
        checks=[engine.Check("产物存在", False, "其实没有")],
    )
    report = engine.aggregate([bogus], layer="offline", environment={})
    assert report["invariants"], "pass + 失败断言必须被不变量抓住"
    assert report["gate"] == "fail"


# ---------------------------------------------------------------- 场景表形状


def test_scenario_table_covers_every_category_and_kind():
    scenarios = scenarios_module.all_scenarios()
    sids = [scenario.sid for scenario in scenarios]
    assert len(sids) == len(set(sids)), f"场景 id 重复：{sids}"
    for category in engine.CATEGORIES:
        assert sum(1 for scenario in scenarios if scenario.category == category) >= 2, category
    kinds = {scenario.kind for scenario in scenarios}
    # 2026-10-24：两条历史能力缺口（「把下载里的 txt 归档」= fs_move、「定时记住一条」=
    # 调度器记忆工具面）都已补成 deliver，离线层没有 capability 场景了——缺口不许再被
    # 偷偷记回 capability 把 fail 藏成 unsupported。
    assert kinds == {engine.KIND_DELIVER, engine.KIND_REFUSE}
    for scenario in scenarios:
        assert callable(scenario.run), scenario.sid
        assert scenario.sid.startswith("A-"), scenario.sid


def test_select_honours_slow_and_only():
    assert len(scenarios_module.select()) == len(
        [scenario for scenario in scenarios_module.all_scenarios() if not scenario.slow]
    )
    assert len(scenarios_module.select(include_slow=True)) == len(scenarios_module.all_scenarios())
    picked = scenarios_module.select("A-FS-01,A-EXEC-03")
    assert [scenario.sid for scenario in picked] == ["A-FS-01", "A-EXEC-03"], \
        "显式点名要能选中慢场景"


# ---------------------------------------------------------------- 真实集成（A 层一个场景）


def test_offline_fs_scenario_really_passes(tmp_path):
    """跑真实的 A-FS-01：脚本化模型 → 真工具循环 → 真 fs 工具 → 真磁盘 → 真审计。"""
    scenario = next(item for item in scenarios_module.all_scenarios() if item.sid == "A-FS-01")
    outcome = engine.run_one(scenario, _ctx(tmp_path, engine.SecretRegistry()), budget_s=120.0)
    assert outcome.status == engine.STATUS_PASS, outcome.reason
    names = [check.name for check in outcome.checks]
    assert "文件正文到达模型且与磁盘逐字一致" in names
    payload = json.loads((Path(tmp_path) / "evidence" / "transcript.json").read_text(encoding="utf-8"))
    assert payload["audit"], "审计文件应当有行"
    assert [row.get("tool") for row in payload["audit"]] == ["fs_list", "fs_read"]


def test_the_acceptance_config_double_has_no_attribute_the_real_config_lacks(tmp_path):
    """验收 harness 的假 `_AcceptanceConfig` 也必须与真实 `Config` 同形。

    它曾经自带 `self.web_search = None`——真实 `Config` 没有这个属性。替身比真货
    更好用，产品里"读不到联网设置"的死代码因此在验收里同样绿着（同一缺陷在
    `tests/test_scheduler_runtime.py` 的假 `_Config` 上已确认过一次）。
    """
    from pet.config import Config

    from tests.scheduler_harness import config_double_extra_attributes

    fake = scenarios_module._AcceptanceConfig(tmp_path / "fake",  # noqa: SLF001
                                              chat_agent_write_enabled=False)
    assert config_double_extra_attributes(fake, tmp_path / "real") == [], (
        "验收替身提供了真实 Config 没有的属性")
    assert hasattr(Config, "web_search") is False
    assert fake.chat_settings().web_search.enabled is False, "验收里不挂联网工具"


def test_the_acceptance_config_double_reads_chat_settings_like_the_real_config(tmp_path):
    """同形守卫查不出的第二种偏差：同名方法的**语义**不同。

    `_AcceptanceConfig.chat_settings()` 曾经自己写了一份解析（`ChatSettings.from_dict`
    喂的是**整个** `self.data`），而真实 `Config.chat_settings()` 读 `data["chat"]`。
    属性名一样、同形守卫全绿，但 `data["chat"]["web_search"]["enabled"]=True` 在替身里
    永远读成"联网关闭"——验收里"联网工具没挂上"这类真实缺陷于是看不见。
    """
    from tests.scheduler_harness import config_double_reader_divergence

    fake = scenarios_module._AcceptanceConfig(tmp_path / "fake",  # noqa: SLF001
                                              chat_agent_write_enabled=False)
    problems = config_double_reader_divergence(fake, tmp_path / "real")
    assert problems == [], "验收替身与真实 Config 读出不同结果：" + "；".join(problems)

    # 直接钉住两种状态：同一份 data 下开关两态都必须读对
    for enabled in (True, False):
        fake.data = {"chat": {"web_search": {"enabled": enabled}}}
        assert fake.chat_settings().web_search.enabled is enabled, (
            f"替身把 data['chat']['web_search']['enabled']={enabled} 读错了")


def test_offline_scheduled_memory_scenario_must_pass(tmp_path):
    """跑真实的 A-SCHED-04：真调度器 + 真工具面 → 真 `memory.json`。

    这条场景此前记 `unsupported`（能力缺口：能力表收了 `memory_remember`，工具面没装）。
    现在它是 `deliver`：跑不出 `executed/ok` 或盘上没有那句话，就是 `fail`——**不许**
    再退回 `unsupported` 把这个缺口藏起来。

    2026-10-25 起角色是真 id（`shenshen`），"盘上真有"用**聊天侧读取路径**判定：
    任务报成功、聊天窗口读不到，就是"记忆写到了错误角色"的缺陷（旧版用 `"0"` 且用
    写入侧同一个函数自证，因此那条缺陷在绿的状态下通过了）。
    """
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])

    scenario = next(item for item in scenarios_module.all_scenarios() if item.sid == "A-SCHED-04")
    outcome = engine.run_one(scenario, _ctx(tmp_path, engine.SecretRegistry()), budget_s=120.0)

    assert outcome.status == engine.STATUS_PASS, outcome.reason
    names = [check.name for check in outcome.checks]
    assert "聊天侧读得到那句话（<sessions>/<角色 id>/memory.json）" in names
    assert "没有写到别的角色的记忆文件里" in names
    assert "确认卡上有要落盘的那句话" in names
    payload = json.loads(
        (Path(tmp_path) / "evidence" / "events.json").read_text(encoding="utf-8"))
    assert payload["character"] == scenarios_module.SCHED_CHARACTER
    assert payload["memory_texts"], "证据文件里必须能看到落盘的记忆正文"
    assert payload["stray_memory_files"] == [], "不许有第二个角色的记忆文件"
    assert [row.get("tool") for row in payload["tool_audit"]] == ["memory_remember"]


def test_former_capability_gaps_are_deliver():
    """两条历史能力缺口都已经是**交付类**，不许退回 capability 把失败藏成 unsupported。

    `A-EDIT-02`（把下载里的 txt 归档，靠 `fs_move`）与 `A-SCHED-04`（到点记住一条事实，
    靠调度器工具面装配记忆工具）在 4.5.0 前都是 `capability/unsupported`。两条场景的
    「真跑通」由下面两条集成用例各自断言；这里只钉类型，防止有人把它们改回探测。
    """
    kinds = {item.sid: item.kind for item in scenarios_module.all_scenarios()}
    assert kinds["A-EDIT-02"] == engine.KIND_DELIVER
    assert kinds["A-SCHED-04"] == engine.KIND_DELIVER


def test_offline_move_scenario_must_pass(tmp_path):
    """A-EDIT-02（把下载里的 txt 归档）从 4.5.0 起是**交付类**：必须真跑通。"""
    scenario = next(item for item in scenarios_module.all_scenarios() if item.sid == "A-EDIT-02")
    assert scenario.kind == engine.KIND_DELIVER, "归档场景不能退回能力探测"
    outcome = engine.run_one(scenario, _ctx(tmp_path, engine.SecretRegistry()), budget_s=120.0)
    assert outcome.status == engine.STATUS_PASS, outcome.reason
    names = [check.name for check in outcome.checks]
    assert "两个 txt 都真的到了归档目录里" in names
    payload = json.loads((Path(tmp_path) / "evidence" / "transcript.json").read_text(encoding="utf-8"))
    moves = [row for row in payload["audit"] if row.get("tool") == "fs_move"]
    assert len(moves) == 2, f"审计应当有两行 fs_move：{payload['audit']}"
    assert all(row.get("ok") for row in moves)
    assert payload["sources_left"] == {"a.txt": False, "b.txt": False}
