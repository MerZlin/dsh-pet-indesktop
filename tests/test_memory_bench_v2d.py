# -*- coding: utf-8 -*-
"""记忆 v2d 最小基准（B12）的守卫：场景库形态、确定性、指标自洽、离线。

基准本身是 ``scripts/memory_bench_v2d.py`` + 同名 ``.scenarios.json``。这里**不**
断言任何"分数应该有多高"——分数是测量结果，不是规格；一旦把某天的数字钉成断言，
调参就会被这条测试挡住，秤就废了。钉的是"秤本身还准"：

- 场景库结构可读、探针的 ``expect`` 指向真实存在的记忆 key；
- 同一份数据跑两次，结果逐字节相同（确定性）；
- 指标自洽：比率都在 [0,1]，门臂只可能**减少**注入，探针数守恒；
- 敏感度表单调（阈值升高 → 静音数不减、召回不增）；
- 脚本不联网、不写文件（基准不许有副作用，否则 CI 上就不是同一台秤）。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "memory_bench_v2d.py"
LIBRARY = REPO / "scripts" / "memory_bench_v2d_scenarios.json"


def _load_bench():
    """按文件路径加载基准脚本（``scripts/`` 不是包，import 不进来）。"""
    spec = importlib.util.spec_from_file_location("memory_bench_v2d", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["memory_bench_v2d"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bench():
    return _load_bench()


@pytest.fixture(scope="module")
def result(bench):
    return bench.measure(bench.load_library())


# ---------------------------------------------------------------- 场景库形态
def test_scenario_library_is_readable_and_probes_point_at_real_memories(bench):
    library = bench.load_library()
    shared = {str(memory["key"]) for memory in library["memories"]}
    assert len(shared) >= 20, "共享库要像一个真实用户的记忆量级，否则测不出噪声"
    scenarios = bench.build_scenarios(library)
    assert len(scenarios) >= 5

    probes = [probe for scenario in scenarios for probe in scenario.probes]
    assert len(probes) >= 20, "探针太少，指标没有分辨力"
    kinds = {probe.kind for probe in probes}
    assert kinds == {"ask", "chitchat", "trap"}, kinds
    for probe in probes:
        if probe.kind == "ask":
            assert probe.expect, f"ask 探针必须声明期望记忆：{probe.query}"
        else:
            assert not probe.expect, f"{probe.kind} 探针不该期望任何记忆：{probe.query}"
        for key in probe.expect:
            assert key in shared, f"expect 指向不存在的记忆 key：{key}"
    # 每条记忆至少被一条探针指望过（否则这条记忆只是干扰项，别装成样本）
    expected = {key for probe in probes for key in probe.expect}
    assert len(expected) >= 10


def test_scenario_library_keeps_the_hard_cases(bench):
    """基准必须保留词法天花板（改述问句）与已归档钩子，否则分数会假性好看。"""
    library = bench.load_library()
    probes = [probe for scenario in bench.build_scenarios(library)
              for probe in scenario.probes]
    assert any(probe.kind == "trap" for probe in probes)
    archived = [memory for memory in library["memories"] if memory.get("archived")]
    assert archived, "库里必须有已归档条目，trap 才有意义"
    assert any("住哪儿" in probe.query for probe in probes), "改述探针不见了"


# ---------------------------------------------------------------- 确定性
def test_bench_is_deterministic(bench):
    """同一份数据跑两次逐字节相同（无随机、无时间依赖、无网络）。"""
    first = json.dumps(bench.measure(), ensure_ascii=False, sort_keys=True)
    second = json.dumps(bench.measure(), ensure_ascii=False, sort_keys=True)
    assert first == second


# ---------------------------------------------------------------- 指标自洽
def test_metrics_are_well_formed(result):
    assert result["probes"] == sum(result["kinds"].values())
    for arm in ("current", "gate"):
        row = result["arms"][arm]
        assert row["probes"] == result["probes"]
        assert row["asks"] == result["kinds"]["ask"]
        for field in ("recall_at_k", "precision", "noise_rate", "silence_rate"):
            assert 0.0 <= row[field] <= 1.0, (arm, field, row[field])
        assert row["avg_injected_chars"] >= 0.0
    current, gate = result["arms"]["current"], result["arms"]["gate"]
    # 门只会减少注入：召回不升、噪声不升、沉默率不降
    assert gate["recall_at_k"] <= current["recall_at_k"]
    assert gate["noise_rate"] <= current["noise_rate"]
    assert gate["silence_rate"] >= current["silence_rate"]


def test_gate_arm_never_adds_an_injection(result):
    for row in result["details"]["gate"]:
        assert set(row["injected"]) <= set(row["recall_injected"]), row
    for row in result["details"]["current"]:
        assert row["injected"] == row["recall_injected"], row


def test_gate_readings_are_counted_consistently(result):
    """影子读数（现状臂）与门臂的静音数必须同源：两者算的是同一批探针。"""
    current, gate = result["arms"]["current"], result["arms"]["gate"]
    for field in ("gate_silenced_hits", "gate_silenced_noise", "gate_silenced_misses"):
        assert current[field] == gate[field], field
    silenced_hits = sum(
        1 for row in result["details"]["current"]
        if row["gate"]["inject"] is False and row["recall_injected"]
        and set(row["recall_injected"]) & set(row["expect"]))
    assert current["gate_silenced_hits"] == silenced_hits


def test_noise_metric_only_counts_non_ask_probes(result):
    """噪声分母 = chitchat + trap；ask 探针的错注入进"精度"，不进"空转注入率"。"""
    details = result["details"]["current"]
    counted = {kind: 0 for kind in result["kinds"]}
    noisy = 0
    for row in details:
        counted[row["kind"]] += 1
        if row["kind"] != "ask" and row["injected"]:
            noisy += 1
    assert counted == result["kinds"]
    noise_probes = result["kinds"]["chitchat"] + result["kinds"]["trap"]
    assert result["arms"]["current"]["noise_rate"] == pytest.approx(
        noisy / noise_probes, abs=1e-4)


# ---------------------------------------------------------------- 敏感度表
def test_sweep_is_monotonic_in_coverage(bench):
    """阈值升高只会更保守：静音数不减、召回不增（否则说明刻度坏了）。"""
    scenarios = bench.build_scenarios(bench.load_library())
    now = bench.library_now(bench.load_library())
    rows = bench.sweep_gate(scenarios, now, coverage_grid=(0.0, 0.2, 0.5, 0.7),
                            margin_grid=(1.2,))
    assert len(rows) == 4
    silenced = [row["gate_silenced_hits"] for row in rows]
    assert silenced == sorted(silenced)
    recall = [row["recall_at_k"] for row in rows]
    assert recall == sorted(recall, reverse=True)
    # 门臂的静音不计入"错注入省下的"重复项：省下噪声随阈值同样不减
    saved = [row["gate_silenced_noise"] + row["gate_silenced_misses"] for row in rows]
    assert saved == sorted(saved)


# ---------------------------------------------------------------- 无副作用
@pytest.mark.parametrize("token", [
    "import socket", "import urllib", "import requests", "import http.client",
    "write_text", "open(", "urlopen", "QApplication",
])
def test_bench_script_stays_offline_and_read_only(token):
    """基准不许联网、不许写盘、不许起 Qt——否则它就不是同一台秤。"""
    source = SCRIPT.read_text(encoding="utf-8")
    assert token not in source, f"基准脚本里出现了 {token!r}"


def test_bench_library_is_versioned_json():
    raw = json.loads(LIBRARY.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert isinstance(raw["now"], str) and "T" in raw["now"]
    assert raw["scenarios"] and raw["memories"]
