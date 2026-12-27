# -*- coding: utf-8 -*-
"""受控执行 v2 阶段一：深不可变执行请求与授权摘要（SPEC §1.4、§1.5、§2.3.5）。

纯逻辑：零 Qt、零网络、零子进程。

本文件要守住的两条：

1. **「frozen dataclass 里塞 list/dict 不算不可变」**（§1.5 末句）：构造之后再没有
   一条可达的可变容器——用例既枚举字段类型，也对每一处做真实写入尝试。
2. **两个摘要不混用**：`request_digest` 用真实值（进一次性授权），
   `fingerprint` 用占位值（进去重）；`fingerprint` 不在 `request_digest` 的字段表里。
"""

from __future__ import annotations

import dataclasses
import os
from types import MappingProxyType

import pytest

from pet.agent_exec import recipes
from pet.agent_exec.policy import L2, L3, TierReason, decide_effective_tier
from pet.agent_exec.request import ExecutionRequest
from pet.agent_exec.schema import CWD_ROLE_SANDBOX, CWD_ROLE_WORKSPACE, OutputBudget

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


SANDBOX = r"C:\Users\me\AppData\Roaming\feiyu\exec-sandbox\req-1234"


def _env() -> dict[str, str]:
    return {
        "SystemRoot": r"C:\Windows",
        "PATH": r"C:\Windows\System32",
        "HOME": f"{SANDBOX}\\home",
        "TEMP": f"{SANDBOX}\\temp",
    }


def _request(**overrides) -> ExecutionRequest:
    payload = {
        "request_id": "req-1234",
        "session_id": "session-1",
        "turn_uid": "turn-1",
        "character": "feiyu",
        "recipe_id": "py_version",
        "recipe_version": 1,
        "policy_version": recipes.POLICY_VERSION,
        "effective_tier": L2,
        "tier_reasons": (TierReason("recipe_min_tier", "配方最低分级 L2"),),
        "params": (),
        "final_argv": (r"C:\Program Files\Python313\python.exe", "--version"),
        "cwd": f"{SANDBOX}\\cwd",
        "cwd_role": CWD_ROLE_SANDBOX,
        "exe_identity": (
            ("real_path", r"C:\Program Files\Python313\python.exe"),
            ("volume_serial", 0x1234ABCD),
            ("file_index_high", 0),
            ("file_index_low", 42),
            ("size", 103_000),
            ("mtime_ns", 1700000000000000000),
            ("sha256", "a" * 64),
        ),
        "workspace_fingerprint": "fingerprint",
        "workspace_gen": 7,
        "env_map": _env(),
        "env_fingerprint": "env-real",
        "env_semantic_fingerprint": "env-semantic",
        "content_digests": (),
        "dir_identity": None,
        "timeout_s": 10,
        "output_budget": OutputBudget(),
        "fingerprint": "dedupe",
    }
    payload.update(overrides)
    return ExecutionRequest(**payload)


# --------------------------------------------------------------------------
# 深不可变
# --------------------------------------------------------------------------


def test_request_fields_hold_no_mutable_containers():
    request = _request(params=(("script", "a.py"),), content_digests=(("a.py", "d" * 64),))
    assert type(request.final_argv) is tuple
    assert type(request.tier_reasons) is tuple
    assert type(request.params) is tuple
    assert all(type(item) is tuple for item in request.params)
    assert type(request.content_digests) is tuple
    assert all(type(item) is tuple for item in request.content_digests)
    assert type(request.exe_identity) is tuple
    assert all(type(item) is tuple for item in request.exe_identity)
    assert isinstance(request.env_map, MappingProxyType), "环境映射必须是 MappingProxyType（§1.5）"


def test_request_cannot_be_mutated_after_construction():
    request = _request()
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.request_id = "other"
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.effective_tier = L3
    with pytest.raises(TypeError):
        request.env_map["HOME"] = r"C:\Users\me"
    with pytest.raises((TypeError, AttributeError)):
        request.env_map.clear()
    with pytest.raises(AttributeError):
        request.final_argv.append("--evil")
    with pytest.raises((TypeError, dataclasses.FrozenInstanceError)):
        request.params += (("script", "a.py"),)


def test_mutating_the_source_containers_does_not_leak_into_the_request():
    env = _env()
    argv = [r"C:\Program Files\Python313\python.exe", "--version"]
    params = [("script", "a.py")]
    request = _request(env_map=env, final_argv=argv, params=params)
    env["PATH"] = r"C:\evil"
    env["INJECTED"] = "1"
    argv.append("--evil")
    params.append(("extra", "x"))
    assert request.env_map["PATH"] == r"C:\Windows\System32"
    assert "INJECTED" not in request.env_map
    assert request.final_argv == (r"C:\Program Files\Python313\python.exe", "--version")
    assert request.params == (("script", "a.py"),)
    assert dict(request.param_map) == {"script": "a.py"}
    with pytest.raises(TypeError):
        request.param_map["script"] = "b.py"


def test_request_rejects_mutable_or_wrongly_typed_field_values():
    with pytest.raises(TypeError):
        _request(workspace_gen=True)  # strict int
    with pytest.raises(TypeError):
        _request(timeout_s=10.0)
    with pytest.raises(TypeError):
        _request(effective_tier=2)  # 必须是 CapabilityTier
    with pytest.raises(TypeError):
        _request(cwd_role="workspace")  # 只接受两个 cwd_role
    with pytest.raises(TypeError):
        _request(final_argv=())
    with pytest.raises(TypeError):
        _request(final_argv=("python.exe", 1))
    with pytest.raises(TypeError):
        _request(tier_reasons=("not-a-reason",))
    with pytest.raises(TypeError):
        _request(output_budget={"stdout_limit_bytes": 1})
    with pytest.raises(TypeError):
        _request(dir_identity=1)


def test_nested_mutable_values_are_refused_not_copied():
    """嵌套容器一律拒（§1.5「构造即深冻结」）：复制顶层挡不住 tuple 里的 list / dict 的值。"""
    with pytest.raises(TypeError):
        _request(params=(("script", ["a.py"]),))
    with pytest.raises(TypeError):
        _request(params=(("limit", {"n": 1}),))
    with pytest.raises(TypeError):
        _request(exe_identity=(("real_path", [r"C:\python.exe"]),))
    with pytest.raises(TypeError):
        _request(content_digests=(("a.py", ["d" * 64]),))
    with pytest.raises(TypeError):
        _request(env_map={"HOME": ["x"]})
    with pytest.raises(TypeError):
        _request(env_map={1: "x"})
    with pytest.raises(TypeError):
        _request(params=(("script", "a.py", "extra"),))


def test_nested_values_are_scalars_only():
    """正向对照：标量值照常收下，并且源容器的后续改动不会漏进来。"""
    nested = [("script", "a.py"), ("count", 3)]
    identity = [("real_path", r"C:\python.exe")]
    env = {"HOME": "C:\\home"}
    request = _request(params=nested, exe_identity=tuple(identity), content_digests=(), env_map=env)
    nested.append(("later", "x"))
    identity.append(("sha256", "b" * 64))
    env["HOME"] = "C:\\evil"
    assert request.params == (("script", "a.py"), ("count", 3))
    assert request.exe_identity == (("real_path", r"C:\python.exe"),)
    assert request.env_map["HOME"] == "C:\\home"


# --------------------------------------------------------------------------
# 授权摘要 request_digest
# --------------------------------------------------------------------------


def test_request_digest_is_deterministic_and_recomputed():
    first = _request()
    second = _request()
    assert first.request_digest() == second.request_digest()
    assert first.request_digest() == first.request_digest(), "每次调用重算，必须稳定"
    assert len(first.request_digest()) == 64


def test_request_digest_ignores_env_insertion_order():
    forward = _request(env_map=dict(_env()))
    reversed_env = dict(reversed(list(_env().items())))
    assert _request(env_map=reversed_env).request_digest() == forward.request_digest()


@pytest.mark.parametrize(
    "override",
    [
        {"request_id": "req-9999"},  # 一次性授权必须逐请求区分
        {"session_id": "session-2"},
        {"turn_uid": "turn-2"},
        {"character": "other"},
        {"recipe_version": 2},
        {"policy_version": "0000000000000000"},
        {"effective_tier": L3},
        {"tier_reasons": (TierReason("workspace_written_this_turn", "工作区内容本回合被改写过"),)},
        {"final_argv": (r"C:\Program Files\Python313\python.exe", "--version", "-S")},
        {"cwd": f"{SANDBOX}\\cwd2"},
        {"workspace_fingerprint": "other"},
        {"workspace_gen": 8},
        {"env_map": {**_env(), "PATH": r"C:\other"}},
        {"content_digests": (("a.py", "b" * 64),)},
        {"dir_identity": "deadbeef"},
        {"timeout_s": 11},
        {"output_budget": OutputBudget(stderr_limit_bytes=1024)},
    ],
)
def test_request_digest_covers_the_documented_field_set(override):
    assert _request(**override).request_digest() != _request().request_digest()


def test_request_digest_payload_matches_spec_1_4_fields():
    payload = _request().digest_payload()
    assert set(payload) == {
        "request_id",
        "session_id",
        "turn_uid",
        "character",
        "recipe_id",
        "recipe_version",
        "policy_version",
        "effective_tier",
        "tier_reasons",
        "exe_identity",
        "final_argv",
        "cwd",
        "workspace_fingerprint",
        "workspace_gen",
        "env_map",
        "content_digests",
        "dir_identity",
        "timeout_s",
        "output_budget",
    }
    # 语义去重指纹与两个环境指纹各自独立：不进 request_digest 字段表
    for excluded in ("fingerprint", "env_semantic_fingerprint", "cwd_role", "params"):
        assert excluded not in payload


def test_fingerprint_is_not_part_of_request_digest():
    baseline = _request()
    different_fingerprint = _request(fingerprint="another-dedupe-hash")
    assert different_fingerprint.request_digest() == baseline.request_digest()


def test_request_digest_uses_real_sandbox_paths_not_placeholders():
    left = _request(env_map={**_env(), "HOME": r"C:\sandbox-A\home"}, cwd=r"C:\sandbox-A\cwd")
    right = _request(env_map={**_env(), "HOME": r"C:\sandbox-B\home"}, cwd=r"C:\sandbox-B\cwd")
    assert left.request_digest() != right.request_digest(), "授权摘要必须绑真实路径（与去重指纹相反）"


# --------------------------------------------------------------------------
# 与分级结果对接（阶段一不建协调器，但字段语义必须自洽）
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# 端到端装配（阶段一的缝：validate → resolve → tier → argv → 双摘要 → 请求）
# --------------------------------------------------------------------------


def _assemble(workspace, *, request_id: str, sandbox: str):
    """按协调器将来的顺序装配一份请求（阶段一只做纯逻辑那几步）。"""
    from pet.agent_exec import schema
    from pet.agent_exec.policy import WriteHistory, dedupe_fingerprint, env_fingerprint, env_semantic_fingerprint

    recipe = recipes.PY_RUN_FILE
    values = schema.validate_params(recipe, {"script": "a.py"})
    resolved = schema.resolve_params(recipe, values, schema.PathContext(workspace_root=str(workspace)))
    argv = schema.build_argv_for(recipe, exe_path=r"C:\Program Files\Python313\python.exe", resolved=resolved)

    decision = decide_effective_tier(
        min_tier=recipe.min_tier,
        implicit_capabilities=recipe.implicit_capabilities,
        relpath_targets=tuple(item.real_path for item in resolved if item.real_path),
        write_history=WriteHistory(
            session_id="session-1",
            turn_uid="turn-1",
            workspace_gen_at_turn_start=3,
            workspace_gen_now=3,
        ),
    )

    env = {
        "SystemRoot": r"C:\Windows",
        "PATH": r"C:\Windows\System32;C:\Program Files\Python313",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "UV_NO_CONFIG": "1",
        "PYTHONIOENCODING": "utf-8",
        "HOME": rf"{sandbox}\home",
        "USERPROFILE": rf"{sandbox}\home",
        "APPDATA": rf"{sandbox}\appdata",
        "LOCALAPPDATA": rf"{sandbox}\localappdata",
        "TEMP": rf"{sandbox}\temp",
        "TMP": rf"{sandbox}\temp",
        "XDG_CONFIG_HOME": rf"{sandbox}\xdg_config",
        "GIT_CONFIG_GLOBAL": rf"{sandbox}\home\.gitconfig",
    }
    content_digests = (("a.py", "c" * 64),)
    return ExecutionRequest(
        request_id=request_id,
        session_id="session-1",
        turn_uid="turn-1",
        character="feiyu",
        recipe_id=recipe.recipe_id,
        recipe_version=recipe.recipe_version,
        policy_version=recipes.POLICY_VERSION,
        effective_tier=decision.tier,
        tier_reasons=decision.reasons,
        params=values,
        final_argv=argv,
        cwd=str(workspace),
        cwd_role=recipe.cwd_role,
        exe_identity=(("real_path", r"C:\Program Files\Python313\python.exe"), ("sha256", "e" * 64)),
        workspace_fingerprint="workspace-fingerprint",
        workspace_gen=3,
        env_map=env,
        env_fingerprint=env_fingerprint(env),
        env_semantic_fingerprint=env_semantic_fingerprint(env, sandbox),
        content_digests=content_digests,
        dir_identity=None,
        timeout_s=recipe.timeout_cap,
        fingerprint=dedupe_fingerprint(
            recipe_id=recipe.recipe_id,
            recipe_version=recipe.recipe_version,
            effective_tier=decision.tier,
            final_argv=argv,
            cwd_role=recipe.cwd_role,
            workspace_real_root=str(workspace),
            timeout_s=recipe.timeout_cap,
            output_budget=recipe.output_budget.as_tuple(),
            env_map=env,
            sandbox_root=sandbox,
            content_digests=content_digests,
            dir_identity=None,
        ),
        output_budget=recipe.output_budget,
    )


def test_two_assemblies_of_the_same_request_agree_on_fingerprint_not_on_digest(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.py").write_text("print('a')\n", encoding="utf-8")
    sandbox_a = str(tmp_path / "exec-sandbox" / "req-AAAA")
    sandbox_b = str(tmp_path / "exec-sandbox" / "req-BBBB")

    first = _assemble(workspace, request_id="req-AAAA", sandbox=sandbox_a)
    second = _assemble(workspace, request_id="req-BBBB", sandbox=sandbox_b)

    assert first.effective_tier is L3, "py_run_file 是 L3（隐含能力 + 配方最低分级）"
    assert first.fingerprint == second.fingerprint, "同回合同请求必须命中同一个去重指纹"
    assert first.request_digest() != second.request_digest(), "授权摘要必须逐请求不同（绑定真实路径）"
    assert first.env_fingerprint != second.env_fingerprint
    assert first.env_semantic_fingerprint == second.env_semantic_fingerprint
    assert first.request_digest() == _assemble(
        workspace, request_id="req-AAAA", sandbox=sandbox_a
    ).request_digest()


def test_request_carries_tier_decision_reasons_verbatim():
    decision = decide_effective_tier(min_tier=L3, write_history=None)
    request = _request(
        recipe_id="py_run_file",
        effective_tier=decision.tier,
        tier_reasons=decision.reasons,
        cwd_role=CWD_ROLE_WORKSPACE,
        params=(("script", "a.py"),),
        final_argv=(r"C:\Program Files\Python313\python.exe", "-B", os.path.join("ws", "a.py")),
    )
    assert request.effective_tier is L3
    assert request.param_map["script"] == "a.py", "§2.5.4：参数快照记工作区相对原文"
    assert request.tier_reasons == decision.reasons
