# -*- coding: utf-8 -*-
"""产品流程清单守卫：真环境用例的数量与组成不许无声变化。

清单本身在 `tests/product_e2e_manifest.py` 里（自动扫描），基线在
`tests/product_e2e_baseline.json`。这个文件守它三件事：

1. **组成一致**：当前扫描结果与基线逐文件、逐用例相等。差异就是红——想让差异合法，
   必须显式重算基线并 review 那份 diff。这是上游那个"数量守卫"的用例级版本。
2. **判据没被改窄或放宽**：正例要识别面板或 stdio 接线调用；反例不能靠字符串、
   环境键的设置或透传、空壳、同文件的别的用例入表。扫描与基线一致不等于判据正确。
3. **清单不是空的**：基线规模低于阈值就是扫描规则坏了，而不是"恰好没有 e2e"。
4. **工具与守卫同一个结论**：`--update` 写盘后自检的就是 `manifest.problems()`，
   所以"工具说已更新"与"这里会绿"不许分叉。
"""

import json
from pathlib import Path

from tests import product_e2e_manifest as manifest

#: 现行规模：314 个文件 / 2226 个用例（2026-12-26），逐用例 AST + 有界本地解析，仅凭调用入表。
#: 这句话的数字由 `--update` 改写、由下面第一条读回，两边同一个格式（`scale_sentence`）；
#: 下限 `MINIMUM_FILES` / `MINIMUM_CASES` 归清单模块所有，`--update` 用同一对常数自检。
#: 保留 40 / 600 作为大批漏扫的粗略下限，不随解析口径放宽而抬高，也不是覆盖率目标；
#: 远低于现行规模——下限只是「扫描面塌了」的粗信号，不跟着基线长。退回直证也可能过
#: 下限，须由基线逐条比对和帮手、夹具正反例抓住。不同扫描口径之间的差额不代表运行时
#: 覆盖的增减。


def test_the_scale_written_above_matches_the_baseline():
    """阈值理由里那句「现行规模：N 个文件 / M 个用例」不许与基线漂开。

    改基线就同时改这句话，否则红在这一条上 —— 而不是等某天有人发现注释在说谎。
    `--update` 会自动改它，所以工具成功 == 这条绿。
    """
    baseline = manifest.load_baseline()
    text = Path(__file__).read_text(encoding="utf-8")
    assert manifest.scale_sentence(baseline) in text, (
        f"上面的「现行规模」与基线不一致：基线是 {manifest.scale_sentence(baseline)}，"
        "改基线时请同步那一句")


def test_the_manifest_matches_the_suite():
    current = manifest.scan()
    baseline = manifest.load_baseline()

    diff = manifest.differences(current, baseline)
    assert not diff, (
        "产品真环境用例的组成与基线不一致。若这是预期的，跑 "
        "`python -B -m tests.product_e2e_manifest --update` 并逐条 review 那份 diff：\n"
        + "\n".join(diff)
    )


def test_the_detection_rule_still_sees_both_kinds(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    calls = {
        "panel": "AssistantPanel\n        (config, store)",
        "todo": "ui.TodoPanel()",
        "make": "_make_panel(tmp_path)",
        "helper": "_panel(tmp_path)",
        "window": "AiSettingsWindow()",
        "open": "open_todo_panel()",
        "client": "HarnessClient(pipe)",
        "dotted_client": "harness_client.Client(pipe)",
        "serve": "serve_process(profile)",
        "env": "child_env(tmp_path)",
        "binary": "harness_binary()",
    }
    for name, call in calls.items():
        (tmp_path / f"test_{name}.py").write_text(
            f"def test_{name}():\n    value = ({call})\n", encoding="utf-8"
        )
    assert manifest.scan() == {f"test_{name}.py": [f"test_{name}"] for name in calls}


def test_only_forwarding_the_harness_environment_does_not_enter_the_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    (tmp_path / "test_engine.py").write_text(
        'def test_forwarded():\n    _run(env={"PET_HARNESS_BIN": binary})\n'
        'def test_set():\n    monkeypatch.setenv("PET_HARNESS_BIN", binary)\n'
        'def test_read():\n    return os.environ["PET_HARNESS_BIN"]\n'
        'def test_spawn():\n    process, _, _ = serve_process(profile)\n',
        encoding="utf-8",
    )
    assert manifest.scan() == {"test_engine.py": ["test_spawn"]}


def test_only_cases_with_evidence_enter_the_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    (tmp_path / "test_mixed.py").write_text(
        "def test_panel():\n    AssistantPanel()\n"
        "def test_logic():\n    assert 1 == 1\n"
        "def test_empty():\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "test_empty.py").write_text(
        "def AssistantPanel():\n    pass\n"
        "def test_x():\n    pass\n",
        encoding="utf-8",
    )
    assert manifest.scan() == {"test_mixed.py": ["test_panel"]}


def test_a_called_local_helper_can_supply_panel_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    (tmp_path / "test_local.py").write_text(
        "def _build():\n    return AssistantPanel()\n"
        "async def _open():\n    return _build()\n"
        "def _too_far():\n    return _open()\n"
        "def test_one_hop():\n    _build()\n"
        "async def test_two_hops():\n    await _open()\n"
        "def test_three_hops():\n    _too_far()\n"
        "def test_bare_reference():\n    return _build\n"
        "def test_attribute_call():\n    obj._build()\n",
        encoding="utf-8",
    )
    assert manifest.scan() == {"test_local.py": ["test_one_hop", "test_two_hops"]}


def test_a_binary_reached_only_through_a_default_parameter_is_not_evidence(tmp_path, monkeypatch):
    """默认参数里的 `harness_binary` 是签名上的绑定，不是用例正文里的调用。"""
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    (tmp_path / "test_default.py").write_text(
        "def harness_binary():\n    return '/nowhere'\n"
        "def _codes(*, lookup=harness_binary):\n    return lookup()\n"
        "def test_bound_as_default():\n    assert _codes()\n"
        "def test_passed_explicitly():\n    binary = harness_binary()\n"
        "    assert _codes(lookup=lambda: binary)\n",
        encoding="utf-8",
    )
    assert manifest.scan() == {"test_default.py": ["test_passed_explicitly"]}


def test_the_reason_registry_case_calls_the_binary_from_its_own_body():
    """问真码表那条必须在取证清单里：它的调用一度被收进默认参数，清单静默漏掉它。

    守卫对默认参数不认账是对的（绑定不是调用），所以修法在用例这边：正文里取一次
    `harness_binary()` 再传进去。这条用例把那个位置钉死，掉出去就是红；钉子登记在
    `manifest.PINNED_CASES`，`--update` 掉不动它。
    """
    tracked = set(manifest.scan().get("test_harness_projection.py", []))
    pinned = manifest.PINNED_CASES["test_harness_projection.py"]
    assert pinned, "钉子不能是空集，否则这条守卫等于永真"
    assert pinned <= tracked, (
        f"这条用例要从自己的正文里调用 `harness_binary()`；现在清单里只有 {sorted(tracked)}")


def test_a_requested_local_pytest_fixture_can_supply_stdio_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    (tmp_path / "test_fixtures.py").write_text(
        "@pytest.fixture(scope='module')\ndef engine():\n    yield HarnessClient.open_stdio(root)\n"
        "@pytest.fixture\ndef simple_engine():\n    yield HarnessClient(root)\n"
        "@pytest.fixture\ndef relay(engine):\n    return engine\n"
        "@pytest.fixture\ndef delegated():\n    return _open()\n"
        "def _open():\n    return HarnessClient(root)\n"
        "def unmarked():\n    return HarnessClient(root)\n"
        "def test_requested(engine):\n    assert engine\n"
        "def test_keyword_only(*, simple_engine):\n    assert simple_engine\n"
        "def test_transitive(relay):\n    assert relay\n"
        "def test_fixture_helper(delegated):\n    assert delegated\n"
        "def test_unmarked(unmarked):\n    assert unmarked\n"
        "def test_logic():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    assert manifest.scan() == {"test_fixtures.py": ["test_requested", "test_keyword_only"]}


def test_a_local_helper_cycle_does_not_pass_without_evidence():
    cycle = (
        "def _a():\n    _b()\n"
        "def _b():\n    _a()\n"
        "def test_x():\n    _a()\n"
    )
    assert not manifest.is_real_e2e(cycle)
    assert manifest.is_real_e2e(cycle.replace("    _a()\n", "    _a()\n    AssistantPanel()\n", 1))


def test_strings_and_obviously_dead_calls_are_not_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "TESTS_DIR", tmp_path)
    bodies = (
        'value = "AssistantPanel("',
        'pass\n    "AssistantPanel("',
        'value = "prefix PET_HARNESS_BIN suffix"',
        'value = "PET_HARNESS_BIN"',
        'value = "HarnessClient"',
        "getattr(client, 'open_stdio')(root)",
        "if False:\n        AssistantPanel()",
        "if True:\n        pass\n    else:\n        _panel()",
        "return\n    harness_binary()",
        'def never_called():\n        bin = os.environ["PET_HARNESS_BIN"]',
    )
    for index, body in enumerate(bodies):
        (tmp_path / f"test_{index}.py").write_text(
            f"def test_x():\n    {body}\n", encoding="utf-8"
        )
    assert manifest.scan() == {}


def test_prose_is_not_evidence():
    """模块级调用、文档字符串与注释里提到标记，都不属于用例正文。"""
    prose_only = (
        '"""模块文档：这里提到 AssistantPanel( 和 PET_HARNESS_BIN，但都不执行。"""\n'
        "panel = AssistantPanel(config)\n"
        "def test_x():\n"
        '    """PET_HARNESS_BIN"""\n'
        "    # 注释里提到 harness_binary( 也一样不算\n"
        "    assert 1 == 1\n"
    )
    assert not manifest.is_real_e2e(prose_only)
    assert manifest.is_real_e2e(prose_only + '    panel = AssistantPanel(config)\n')


def test_the_baseline_is_not_empty():
    baseline = manifest.load_baseline()
    files = len(baseline)
    cases = sum(len(names) for names in baseline.values())
    assert files >= manifest.MINIMUM_FILES, (
        f"只有 {files} 个文件有真环境用例，扫描规则可能被改窄了")
    assert cases >= manifest.MINIMUM_CASES, (
        f"只有 {cases} 个真环境用例，扫描规则可能被改窄了")


def test_the_update_tool_and_this_guard_reach_the_same_verdict():
    """`--update` 写盘后自检的就是这个函数；它非空，工具就不许说"已更新"。"""
    assert manifest.problems(manifest.scan()) == [], (
        "清单模块的自检说守卫会红——`--update` 与守卫又分叉了")


def test_every_manifest_entry_names_a_real_function():
    """基线与扫描的一致性由第 1 条保证；这条只确认基线里的名字不是手写的幻觉。"""
    baseline = manifest.load_baseline()
    current = manifest.scan()
    for name, cases in baseline.items():
        assert name in current, f"基线里有 {name}，但扫描不到它"
        for case in cases:
            assert case.startswith("test_"), f"{name}::{case} 不像一个用例名"
            assert case in current[name], f"{name}::{case} 在文件里找不到"


def test_the_baseline_file_is_valid_json_with_one_entry_per_file():
    raw = json.loads(manifest.BASELINE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict) and raw, "基线必须是一个非空对象"
    for name, cases in raw.items():
        assert name.endswith(".py"), f"{name} 不是 Python 文件名"
        assert isinstance(cases, list) and cases, f"{name} 没有用例"
        assert len(set(cases)) == len(cases), f"{name} 里有重复用例名"
