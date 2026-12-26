# -*- coding: utf-8 -*-
"""受控执行 v2 阶段一：能力分级、升档与语义去重指纹（SPEC §1.3、§1.4、§2.3.5、§2.6.5）。

纯逻辑：零 Qt、零网络、零子进程。这里用「测试专用配方」验升档机制
（§4.3-3 ②：产品内不再用本来就是 L3 的 `py_run_file` 验升 L3），
该配方**不进** `recipes.RECIPES`，因此产品面不受影响。
"""

from __future__ import annotations

import pytest

from pet.agent_exec.policy import (
    L1,
    L2,
    L3,
    WORKSPACE_WRITTEN_TEXT,
    WRITE_HISTORY_UNTRUSTED_TEXT,
    CapabilityTier,
    ImplicitCapability,
    TierReason,
    WriteHistory,
    WriteHistoryEntry,
    decide_effective_tier,
    dedupe_fingerprint,
    env_fingerprint,
    env_semantic_fingerprint,
    is_within,
    paths_overlap,
    semantic_env_pairs,
    substitute_sandbox_path,
)
from pet.agent_exec.recipes import GIT_STATUS, PY_RUN_FILE, PY_VERSION

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


WORKSPACE = r"C:\Users\me\Desktop\肥鱼工作区"
SANDBOX_A = r"C:\Users\me\AppData\Roaming\feiyu\exec-sandbox\req-AAAA"
SANDBOX_B = r"C:\Users\me\AppData\Roaming\feiyu\exec-sandbox\req-BBBB"


def _history(*, gen_start=7, gen_now=7, entries=(), complete=True, session="s1", turn="t1"):
    return WriteHistory(
        session_id=session,
        turn_uid=turn,
        workspace_gen_at_turn_start=gen_start,
        workspace_gen_now=gen_now,
        entries=entries,
        complete=complete,
    )


def _env(sandbox: str) -> dict[str, str]:
    return {
        "SystemRoot": r"C:\Windows",
        "PATH": r"C:\Windows\System32;C:\Program Files\Python313",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "UV_NO_CONFIG": "1",
        "PYTHONIOENCODING": "utf-8",
        "HOME": f"{sandbox}\\home",
        "USERPROFILE": f"{sandbox}\\home",
        "APPDATA": f"{sandbox}\\appdata",
        "LOCALAPPDATA": f"{sandbox}\\localappdata",
        "TEMP": f"{sandbox}\\temp",
        "TMP": f"{sandbox}\\temp",
        "XDG_CONFIG_HOME": f"{sandbox}\\xdg_config",
        "GIT_CONFIG_GLOBAL": f"{sandbox}\\home\\.gitconfig",
    }


# --------------------------------------------------------------------------
# 分级：有效 tier = max(配方 min_tier, 隐式能力 tier)
# --------------------------------------------------------------------------


def test_l2_recipe_with_clean_history_stays_l2():
    decision = decide_effective_tier(min_tier=L2, write_history=_history())
    assert decision.tier is L2
    assert decision.codes == ("recipe_min_tier",)
    assert decision.escalated is False


def test_implicit_capability_floors_the_tier_to_l3():
    decision = decide_effective_tier(
        min_tier=L2,
        implicit_capabilities={ImplicitCapability.CONFIG_READS},
        write_history=_history(),
    )
    assert decision.tier is L3, "§1.3：隐式能力封不住就必须是 L3，运行时不得降下来"
    assert "implicit_capability" in decision.codes


def test_l3_recipe_is_never_downgraded_by_history():
    decision = decide_effective_tier(min_tier=L3, write_history=_history())
    assert decision.tier is L3
    assert decision.escalated is False, "没有升档理由时不应谎报升档"
    # 真实 git 配方的隐式能力同样把它钉在 L3（历史再干净也不动）
    decision = decide_effective_tier(
        min_tier=GIT_STATUS.min_tier,
        implicit_capabilities=GIT_STATUS.implicit_capabilities,
        write_history=_history(),
    )
    assert decision.tier is L3


def test_workspace_generation_advance_escalates_to_l3():
    decision = decide_effective_tier(min_tier=L2, write_history=_history(gen_start=7, gen_now=8))
    assert decision.tier is L3
    assert decision.escalated is True
    assert WORKSPACE_WRITTEN_TEXT in decision.reasons[-1].text


def test_written_relpath_target_escalates_even_without_generation_drift():
    entry = WriteHistoryEntry(
        real_path=f"{WORKSPACE}\\pkg\\b.py", workspace_gen=8, session_id="s1", turn_uid="t1"
    )
    decision = decide_effective_tier(
        min_tier=L2,
        relpath_targets=(f"{WORKSPACE}\\pkg\\b.py",),
        write_history=_history(entries=(entry,)),
    )
    assert decision.tier is L3
    assert decision.reasons[-1].code == "workspace_written_this_turn"


@pytest.mark.parametrize(
    "target",
    [
        f"{WORKSPACE}\\pkg",  # 写入点在上层目录里
        f"{WORKSPACE}\\pkg\\b.py",  # 完全相同
        f"{WORKSPACE}\\pkg\\b.py\\inner",  # 写入点在目标之下
    ],
)
def test_write_overlap_is_bidirectional(target):
    entry = WriteHistoryEntry(real_path=f"{WORKSPACE}\\pkg\\b.py", workspace_gen=9, session_id="s1", turn_uid="t1")
    assert paths_overlap(entry.real_path, target)
    decision = decide_effective_tier(
        min_tier=L2, relpath_targets=(target,), write_history=_history(entries=(entry,))
    )
    assert decision.tier is L3


def test_unrelated_path_does_not_escalate():
    entry = WriteHistoryEntry(
        real_path=f"{WORKSPACE}\\other\\x.py", workspace_gen=8, session_id="s1", turn_uid="t1"
    )
    decision = decide_effective_tier(
        min_tier=L2, relpath_targets=(f"{WORKSPACE}\\pkg\\b.py",), write_history=_history(entries=(entry,))
    )
    assert decision.tier is L2


def test_write_from_an_earlier_turn_is_not_this_turn():
    entry = WriteHistoryEntry(
        real_path=f"{WORKSPACE}\\pkg\\b.py", workspace_gen=3, session_id="s1", turn_uid="t0"
    )
    decision = decide_effective_tier(
        min_tier=L2,
        relpath_targets=(f"{WORKSPACE}\\pkg\\b.py",),
        write_history=_history(gen_start=7, gen_now=7, entries=(entry,)),
    )
    assert decision.tier is L2, "更早回合的写入不是「本回合被改写过」"


@pytest.mark.parametrize(
    "history",
    [
        None,  # 无历史
        _history(complete=False),  # 历史不完整（其他写入口/别名路径无法登记）
        _history(entries=(WriteHistoryEntry(f"{WORKSPACE}\\a.py", 8, "other-session", "t1"),)),  # 跨会话
    ],
    ids=["no-history", "incomplete", "cross-session"],
)
def test_missing_or_untrusted_history_is_treated_as_written(history):
    decision = decide_effective_tier(min_tier=L2, write_history=history)
    assert decision.tier is L3, "§1.3：缺证据一律按不可信处理"
    assert decision.codes[-1] == "write_history_untrusted"
    assert WORKSPACE_WRITTEN_TEXT in decision.reasons[-1].text
    assert decision.reasons[-1].text == WRITE_HISTORY_UNTRUSTED_TEXT


def test_escalation_only_ever_raises():
    # 只升不降：代次越靠后、历史越不可信，tier 只可能更高，绝不下降。
    ladder = []
    for gen_now in (7, 8, 9):
        decision = decide_effective_tier(
            min_tier=L2,
            relpath_targets=(f"{WORKSPACE}\\a.py",),
            write_history=_history(gen_start=7, gen_now=gen_now),
        )
        ladder.append(int(decision.tier))
    assert ladder == sorted(ladder)
    assert ladder[0] == int(L2) and ladder[-1] == int(L3)
    untrusted = decide_effective_tier(
        min_tier=L2,
        relpath_targets=(f"{WORKSPACE}\\a.py",),
        write_history=_history(gen_start=7, gen_now=7, complete=False),
    )
    assert int(untrusted.tier) >= ladder[0]
    # 已经是 L3 的配方在任何历史下都不动（含不可信历史）
    for history in (None, _history(), _history(complete=False), _history(gen_now=99)):
        assert decide_effective_tier(min_tier=L3, write_history=history).tier is L3


def test_tier_decisions_are_immutable():
    decision = decide_effective_tier(min_tier=L2, write_history=_history())
    with pytest.raises(Exception):
        decision.tier = L3
    with pytest.raises(Exception):
        decision.reasons[0] = TierReason("x", "y")


def test_write_history_rejects_non_strict_generations():
    with pytest.raises(TypeError):
        WriteHistory(session_id="s", turn_uid="t", workspace_gen_at_turn_start=True, workspace_gen_now=1)
    with pytest.raises(TypeError):
        WriteHistory(session_id="s", turn_uid="t", workspace_gen_at_turn_start=1.0, workspace_gen_now=1)


# --------------------------------------------------------------------------
# 语义去重指纹：对「每请求生成的路径」免疫，对语义差异敏感
# --------------------------------------------------------------------------


def _fingerprint(sandbox: str, **overrides):
    params = {
        "recipe_id": PY_VERSION.recipe_id,
        "recipe_version": 1,
        "effective_tier": L2,
        "final_argv": (r"C:\Program Files\Python313\python.exe", "--version"),
        "cwd_role": "sandbox_cwd",
        "workspace_real_root": WORKSPACE,
        "timeout_s": 10,
        "output_budget": (256 * 1024, 256 * 1024, 8 * 1024),
        "env_map": _env(sandbox),
        "sandbox_root": sandbox,
    }
    params.update(overrides)
    return dedupe_fingerprint(**params)


def test_same_request_twice_yields_the_same_fingerprint_despite_different_request_ids():
    first = _fingerprint(SANDBOX_A)
    second = _fingerprint(SANDBOX_B)
    assert first == second, "替身目录（含 request_id）必须被角色占位符吃掉，否则去重永远不命中"
    assert first == _fingerprint(SANDBOX_A)


def test_request_id_is_not_part_of_the_fingerprint_input():
    import inspect

    signature = inspect.signature(dedupe_fingerprint)
    assert "request_id" not in signature.parameters
    assert "workspace_gen" not in signature.parameters, "代次是时序防护，不是请求语义"


@pytest.mark.parametrize(
    "override",
    [
        {"final_argv": (r"C:\Program Files\Python313\python.exe", "--version", "-S")},
        {"effective_tier": L3},
        {"cwd_role": "workspace_root"},
        {"recipe_version": 2},
        {"timeout_s": 11},
        {"output_budget": (256 * 1024, 128 * 1024, 8 * 1024)},
        {"content_digests": (("a.py", "deadbeef"),)},
        {"dir_identity": "cafebabe"},
        {"workspace_real_root": r"C:\Users\me\Desktop\另一个工作区"},
    ],
)
def test_semantic_differences_change_the_fingerprint(override):
    baseline = _fingerprint(SANDBOX_A)
    assert _fingerprint(SANDBOX_A, **override) != baseline


@pytest.mark.parametrize(
    "key,value",
    [
        ("PATH", r"C:\Windows\System32;C:\Program Files\Python312"),
        ("UV_NO_CONFIG", "0"),
        ("PYTHONIOENCODING", "gbk"),
        ("PATHEXT", ".COM;.EXE"),
    ],
)
def test_semantic_env_differences_change_the_fingerprint(key, value):
    baseline = _fingerprint(SANDBOX_A)
    env = _env(SANDBOX_A)
    env[key] = value
    assert _fingerprint(SANDBOX_A, env_map=env) != baseline, "有语义影响的环境差异必须保留进指纹"


def test_env_semantic_uses_role_placeholders_and_keeps_semantic_values():
    pairs = dict(semantic_env_pairs(_env(SANDBOX_A), SANDBOX_A))
    assert pairs["HOME"] == "<sandbox:home>"
    assert pairs["USERPROFILE"] == "<sandbox:home>"
    assert pairs["APPDATA"] == "<sandbox:appdata>"
    assert pairs["LOCALAPPDATA"] == "<sandbox:localappdata>"
    assert pairs["TEMP"] == "<sandbox:temp>"
    assert pairs["TMP"] == "<sandbox:temp>"
    assert pairs["XDG_CONFIG_HOME"] == "<sandbox:xdg_config>"
    assert pairs["GIT_CONFIG_GLOBAL"] == "<sandbox:git_config>"
    assert pairs["PATH"] == r"C:\Windows\System32;C:\Program Files\Python313"
    assert pairs["SYSTEMROOT"] == r"C:\Windows"
    assert pairs["UV_NO_CONFIG"] == "1"


def test_env_semantic_pairs_are_sorted_and_case_folded():
    pairs = semantic_env_pairs({"Zeta": "1", "alpha": "2", "PATH": r"C:\x"}, SANDBOX_A)
    assert [key for key, _ in pairs] == ["ALPHA", "PATH", "ZETA"]


def test_case_colliding_env_keys_are_a_hard_error():
    with pytest.raises(ValueError):
        semantic_env_pairs({"Path": r"C:\x", "PATH": r"C:\x"}, SANDBOX_A)
    with pytest.raises(ValueError):
        env_fingerprint({"Path": r"C:\x", "PATH": r"C:\x"})


def test_env_fingerprint_uses_real_values():
    real = env_fingerprint(_env(SANDBOX_A))
    assert real != env_semantic_fingerprint(_env(SANDBOX_A), SANDBOX_A)
    assert env_fingerprint(_env(SANDBOX_A)) != env_fingerprint(_env(SANDBOX_B))
    assert env_semantic_fingerprint(_env(SANDBOX_A), SANDBOX_A) == env_semantic_fingerprint(
        _env(SANDBOX_B), SANDBOX_B
    )


def test_sandbox_paths_inside_argv_are_also_placeholder_substituted():
    argv = (r"C:\Program Files\Python313\python.exe", f"{SANDBOX_A}\\cwd\\x.py")
    baseline = _fingerprint(SANDBOX_A, final_argv=argv)
    moved = (r"C:\Program Files\Python313\python.exe", f"{SANDBOX_B}\\cwd\\x.py")
    assert _fingerprint(SANDBOX_B, final_argv=moved) == baseline
    assert substitute_sandbox_path(f"{SANDBOX_A}\\cwd\\x.py", SANDBOX_A) == "<sandbox:cwd>"
    assert substitute_sandbox_path(f"{SANDBOX_A}\\home\\x", SANDBOX_A) == "<sandbox:home>"
    assert substitute_sandbox_path(r"C:\Windows\notepad.exe", SANDBOX_A) == r"C:\Windows\notepad.exe"


def test_containment_uses_path_boundaries_not_string_prefixes():
    assert is_within(f"{SANDBOX_A}\\home", SANDBOX_A)
    assert not is_within(SANDBOX_A + "-evil", SANDBOX_A), "裸字符串 startswith 会把同名前缀目录判成子孙"
    assert substitute_sandbox_path(SANDBOX_A + "-evil\\home", SANDBOX_A) == SANDBOX_A + "-evil\\home"


def test_policy_tier_module_constants():
    assert (int(L1), int(L2), int(L3)) == (1, 2, 3)
    assert (L1.label, L3.label) == ("L1", "L3")
    assert PY_RUN_FILE.min_tier is L3
