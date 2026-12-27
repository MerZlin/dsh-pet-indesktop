# -*- coding: utf-8 -*-
"""真 e2e 清单守卫：判据、组成与规模都不许无声漂走。

判据正文在 `tests/real_e2e_manifest.py`（真起进程 + 真走调度 + 不 mock 生命周期），
基线在 `tests/real_e2e_baseline.json`。这个文件守四件事：

1. **组成一致**：当前扫描与基线逐文件、逐用例相等；差异必须显式重算并 review。
2. **判据正反例**：正例（真进程 + 真调度 + 无生命周期 mock）必须入表；反例（只定位
   二进制、只起进程不提交、ENGINE_OFF、替身 assistant/turn、非观测包装的 monkeypatch）
   必须出表——否则"判据被改宽"也能让基线守卫继续绿。
3. **清单不是空的**：低于下限说明扫描面塌了，而不是恰好没有真 e2e。
4. **工具与守卫同结论**：`--update` 写盘后自检的就是 `manifest.problems()`。

现行规模：71 个文件 / 262 个用例（2026-12-22），逐用例可达调用图静态扫描。
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from tests import real_e2e_manifest as manifest


@pytest.fixture(scope="module")
def current() -> dict[str, list[str]]:
    return manifest.scan()


def test_the_scale_written_above_matches_the_baseline():
    baseline = manifest.load_baseline()
    text = Path(__file__).read_text(encoding="utf-8")
    assert manifest.scale_sentence(baseline) in text, (
        f"上面的「现行规模」与基线不一致：基线是 {manifest.scale_sentence(baseline)}，"
        "改基线时请同步那一句"
    )


def test_the_manifest_matches_the_suite(current):
    baseline = manifest.load_baseline()
    diff = manifest.differences(current, baseline)
    assert not diff, (
        "真 e2e 用例的组成与基线不一致。若这是预期的，跑 "
        "`python -B -m tests.real_e2e_manifest --update` 并逐条 review 那份 diff：\n"
        + "\n".join(diff)
    )


def _scan_sources(tmp_path: Path, files: dict[str, str]) -> set[str]:
    for name, body in files.items():
        (tmp_path / name).write_text(textwrap.dedent(body).strip() + "\n", encoding="utf-8")
    found = manifest.scan(tmp_path)
    return {case for names in found.values() for case in names}


def test_the_rule_accepts_real_process_dispatch_without_lifecycle_mocks(tmp_path):
    found = _scan_sources(tmp_path, {
        "test_open_stdio.py": """
            from pet.harness_client import HarnessClient, Submission
            def test_real_turn(tmp_path):
                client = HarnessClient.open_stdio(str(tmp_path))
                client.submit(Submission(identity, "submission:x", {"text": "hi"}))
                client.wait_for_terminal(identity, timeout=30)
        """,
        "test_panel_engine.py": """
            def test_panel_turn(tmp_path):
                cfg.set("assistant_harness_engine", ENGINE_STDIO)
                panel = AssistantPanel(cfg)
                panel.send_message()
                assert _pump(lambda: not panel._busy)
        """,
        "test_assistant_direct.py": """
            def test_direct_turn(tmp_path):
                assistant = HarnessAssistant(cfg, engine=ENGINE_STDIO)
                turn = assistant.submit_turn("hi")
                turn.submit()
                view = turn.wait(timeout=30)
        """,
        "test_observation_wrapper.py": """
            def test_wrapped_submit(tmp_path, monkeypatch):
                client = HarnessClient.open_stdio(str(tmp_path))
                original = client.submit
                def spy(*args, **kwargs):
                    return original(*args, **kwargs)
                monkeypatch.setattr(client, "submit", spy)
                client.submit(Submission(identity, "submission:x", {"text": "hi"}))
                client.wait_for_terminal(identity, timeout=30)
        """,
    })
    assert found == {
        "test_real_turn", "test_panel_turn", "test_direct_turn", "test_wrapped_submit",
    }


def test_the_rule_accepts_cross_file_fixtures_and_context_manager_classes(tmp_path):
    found = _scan_sources(tmp_path, {
        "helper_support.py": """
            import pytest
            @pytest.fixture
            def panel(tmp_path):
                cfg = Config(base=tmp_path)
                cfg.set("assistant_harness_engine", "stdio")
                return AssistantPanel(cfg)
        """,
        "test_cross_file_fixture.py": """
            from tests.helper_support import panel
            def test_uses_imported_fixture(panel):
                panel.send_message()
                assert _pump(lambda: not panel._busy)
        """,
        "test_class_context.py": """
            class Harness:
                def __enter__(self):
                    self.client = HarnessClient.open_stdio(str(self.tmp))
                    return self
                def run(self):
                    self.client.submit(Submission(identity, "s", {"text": "hi"}))
                    self.client.wait_for_terminal(identity, timeout=30)
            def test_context_manager(tmp_path):
                with Harness(tmp_path) as harness:
                    harness.run()
        """,
    })
    assert found == {"test_uses_imported_fixture", "test_context_manager"}


def test_the_rule_rejects_non_e2e_and_lifecycle_mocks(tmp_path):
    found = _scan_sources(tmp_path, {
        "test_binary_only.py": """
            def test_binary_only():
                assert harness_binary() is not None
        """,
        "test_hello_only.py": """
            def test_hello_only(tmp_path):
                client = HarnessClient.open_stdio(str(tmp_path))
                assert client.hello
        """,
        "test_engine_off.py": """
            def test_engine_off(tmp_path, monkeypatch):
                monkeypatch.setenv("DSH_PET_ASSISTANT_ENGINE", "off")
                panel = AssistantPanel(cfg)
                panel.send_message()
                assert _pump(lambda: not panel._busy)
        """,
        "test_fake_assistant.py": """
            def test_fake_assistant(tmp_path):
                cfg.set("assistant_harness_engine", ENGINE_STDIO)
                panel = AssistantPanel(cfg)
                lane = HarnessLane(panel)
                lane._assistant = FakeAssistant()
                panel.send_message()
                assert _pump(lambda: not panel._busy)
        """,
        "test_mock_dispatch.py": """
            def test_mock_dispatch(tmp_path, monkeypatch):
                client = HarnessClient.open_stdio(str(tmp_path))
                monkeypatch.setattr(client, "_dispatch", lambda frame: None)
                client.submit(Submission(identity, "s", {"text": "hi"}))
                client.wait_for_terminal(identity, timeout=30)
        """,
        "test_strings.py": '''
            """HarnessClient.open_stdio and AssistantPanel()"""
            def test_strings():
                value = "client.submit"
                assert 1 == 1
        ''',
    })
    assert found == set()


def test_the_baseline_is_not_empty():
    baseline = manifest.load_baseline()
    files = len(baseline)
    cases = sum(len(names) for names in baseline.values())
    assert files >= manifest.MINIMUM_FILES, (
        f"只有 {files} 个文件有真 e2e 用例，扫描规则可能被改窄了")
    assert cases >= manifest.MINIMUM_CASES, (
        f"只有 {cases} 个真 e2e 用例，扫描规则可能被改窄了")


def test_the_update_tool_and_this_guard_reach_the_same_verdict(current):
    assert manifest.problems(current) == [], (
        "清单模块的自检说守卫会红——`--update` 与守卫分叉了")


def test_every_manifest_entry_names_a_real_function(current):
    baseline = manifest.load_baseline()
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
