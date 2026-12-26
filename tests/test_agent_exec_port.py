# -*- coding: utf-8 -*-
"""受控执行 v2：产品侧 `RequestPort` + 身份计算 + exe 身份（阶段三b）。

本文件只用**真的**文件系统与真的解释器（不 mock 身份计算）：这些契约的全部内容就是
「确认那一刻的快照」与「提交前重算」，mock 掉就等于把被测行为拿走了。唯一被注入的是
`ExeRegistry`（把 python 指到当前解释器，机器上没装 uv 也不影响这些用例）。

覆盖 spec 落点：§2.1（exe 解析/身份/布局）、§2.2.2（int 严格）、§2.2.3（relpath 契约
与保护根）、§2.2.4（三种身份）、§2.3.5（候选指纹与 `request_digest` 的分工）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from pet.agent_exec import exe as exe_module
from pet.agent_exec import identity, recipes
from pet.agent_exec.coordinator import Submission
from pet.agent_exec.policy import WriteHistory
from pet.agent_exec.port import ExecCandidate, RecipeRequestPort
from pet.agent_exec.request import ExecutionRequest
from pet.agent_exec.schema import RequestRejected

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")



def _python_registry() -> exe_module.ExeRegistry:
    """把 python 钉到当前解释器（其余 ref 走真实解析；缺失的照旧记 recipe_not_found）。"""
    registry = exe_module.ExeRegistry()
    path = os.path.realpath(sys.executable)
    registry.items["python"] = exe_module.ResolvedExe(
        exe_ref="python",
        path=path,
        quad=identity.file_quad(path),
        digest=identity.content_digest(path),
    )
    return registry


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    suite = root / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    return root


def _port(workspace: Path, *, registry=None, protected=(), history=None) -> RecipeRequestPort:
    registry = registry if registry is not None else _python_registry()
    return RecipeRequestPort(
        config_dir=str(workspace.parent / "cfg"),
        workspace_root=str(workspace),
        registry=registry,
        protected_roots=tuple(protected),
        history_provider=history if history is not None else (lambda: _empty_history()),
        generation_provider=lambda: 7,
    )


def _empty_history():
    return WriteHistory(
        session_id="s1",
        turn_uid="t1",
        workspace_gen_at_turn_start=7,
        workspace_gen_now=7,
        entries=(),
        complete=True,
    )


def _submission(payload, *, turn_uid: str = "t1") -> Submission:
    return Submission(turn_uid=turn_uid, session_id="s1", character="c1", payload=payload)


# ---------------------------------------------------------------- 分级


def test_py_version_stays_l2_with_a_complete_history(workspace):
    """§1.13：三条版本查询必须是 L2——写入历史完整且没写过时不许被升档。"""
    port = _port(workspace)
    candidate = port.evaluate(_submission({"recipe_id": "py_version", "params": {}}))
    payload = candidate.payload
    assert isinstance(payload, ExecCandidate)
    assert int(payload.effective_tier) == 2
    assert payload.recipe_id == "py_version"
    assert payload.final_argv[1:] == ("--version",)
    assert os.path.isfile(payload.final_argv[0])


def test_untrusted_write_history_escalates_even_without_params(workspace):
    """§1.3：历史不可信一律按「本回合被改写过」→ 升 L3（只升不降）。"""
    port = _port(workspace, history=lambda: None)
    candidate = port.evaluate(_submission({"recipe_id": "py_version", "params": {}}))
    assert int(candidate.payload.effective_tier) == 3
    assert "write_history_untrusted" in candidate.payload.tier_reasons[1].code


def test_py_run_file_is_l3_with_an_absolute_operand(workspace):
    """§2.1.7：`-B` 固定、操作数是工作区内的绝对路径、cwd 是工作区根。"""
    port = _port(workspace)
    candidate = port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}}))
    payload = candidate.payload
    assert int(payload.effective_tier) == 3
    assert payload.final_argv[1] == "-B"
    assert os.path.isabs(payload.final_argv[2])
    assert os.path.normcase(os.path.realpath(payload.final_argv[2])) == os.path.normcase(
        str((workspace / "hello.py").resolve())
    )
    request = port.build(candidate, "req-1")
    assert os.path.normcase(request.cwd) == os.path.normcase(str(workspace.resolve()))


# ---------------------------------------------------------------- 拒绝


@pytest.mark.parametrize(
    "script, code",
    [
        ("../evil.py", "path_invalid"),
        ("hello.txt", "path_invalid"),
        ("C:\\Windows\\notepad.exe", "path_invalid"),
        ("con.py", "path_invalid"),
        ("hello.py.", "path_invalid"),
    ],
)
def test_relpath_violations_are_hard_rejections(workspace, script, code):
    port = _port(workspace)
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": script}}))
    assert info.value.code == code


def test_protected_root_inside_the_workspace_still_rejects(workspace):
    """§2.6.6：保护根按规范化路径排除，不靠「配置目录在工作区外」的位置假设。"""
    cfg = workspace / "cfg"
    cfg.mkdir()
    (cfg / "inside.py").write_text("print(1)\n", encoding="utf-8")
    port = _port(workspace, protected=(str(cfg),))
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "cfg/inside.py"}}))
    assert info.value.code == "protected_path"


def test_request_level_limits_reject_before_any_file_content_is_read(workspace, monkeypatch):
    """§2.2.1「请求级限长先于一切类型校验」+ §2.2.4 的 8 MiB 硬拒，都发生在读文件之前。

    这条钉的是**顺序**，不是某个分支：把限长挪到类型校验/身份计算之后、或让
    `content_digest` 在大小检查之前跑，本用例立刻变红（`reads` 会多出一条）。
    调用链（当前实现）：`port.evaluate`（port.py:209）→ `checked_recipe`（:218）→
    `validate_params`（schema.py::validate_params：8192 bytes 限长与类型校验都在它里面）→
    `resolve_params` → `resolve_relpath`（schema.py::resolve_relpath，8 MiB 硬拒也在它里面）→
    `_content_digests`（port.py:234 → identity.content_digest，读内容的唯一入口）。
    """
    port = _port(workspace)  # 先建 registry：它在启用期就算 exe 摘要，与本用例无关
    reads: list[str] = []
    real = identity.content_digest

    def spy(path, **kwargs):
        reads.append(str(path))
        return real(path, **kwargs)

    monkeypatch.setattr(identity, "content_digest", spy)

    # ① 请求 JSON 超过 8192 bytes：连参数类型校验都还没开始
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "x" * 9000}}))
    assert info.value.code == "schema_invalid"
    assert "请求 JSON" in info.value.detail and "超过上限" in info.value.detail

    # ② 目标文件超过 8 MiB：按大小硬拒，不读内容（不采样、不降级）
    oversized = workspace / "big.py"
    oversized.write_bytes(b"#" * (8 * 1024 * 1024 + 1))
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "big.py"}}))
    assert info.value.code == "file_too_large_for_identity"
    assert reads == [], f"硬拒之前不许读过文件内容：{reads}"

    # 对照：合法的同一请求会读到一次（证明上面为空不是因为 spy 没接上）
    port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}}))
    assert len(reads) == 1


def test_unknown_recipe_and_extra_params_are_rejected(workspace):
    port = _port(workspace)
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "shell_run", "params": {}}))
    assert info.value.code == "unknown_recipe"
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py", "extra": 1}}))
    assert info.value.code == "schema_invalid"
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_run_file", "params": {}}))
    assert info.value.code == "schema_invalid"


def test_unavailable_exe_refuses_before_any_side_effect(workspace):
    """§2.3.5 闸门第 5 步：配方不可用 → `denied/recipe_unavailable` 族，不建替身。"""
    registry = _python_registry()
    port = _port(workspace, registry=registry)
    for exe_ref in exe_module.EXE_REFS:
        if exe_ref in registry.items:
            continue
        recipe_id = {
            "python": "py_version",
            "node": "node_version",
            "uv": "uv_version",
            "git": "git_status",
        }[exe_ref]
        with pytest.raises(RequestRejected) as info:
            port.evaluate(_submission({"recipe_id": recipe_id, "params": {}}))
        assert info.value.code in {"recipe_not_found", "layout_unsupported"}
    assert not (workspace.parent / "cfg" / "exec-sandbox").exists()


# ---------------------------------------------------------------- 指纹与摘要


def test_candidate_fingerprint_equals_the_built_request(workspace):
    """§2.3.5：候选指纹在建替身之前算出、与 build 之后逐字节相同（否则去重永远不命中）。"""
    port = _port(workspace)
    first = port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}}))
    second = port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}}))
    assert first.fingerprint == second.fingerprint
    request = port.build(first, "req-a")
    assert request.fingerprint == first.fingerprint
    assert request.request_digest() == request.request_digest()


def test_fingerprint_ignores_executor_generated_paths_but_not_semantics(workspace):
    """§2.3.5：替身路径换占位符 → 同请求同指纹；有语义的参数变化必须改变指纹。"""
    port = _port(workspace)
    a = port.evaluate(_submission({"recipe_id": "py_version", "params": {}}))
    b = port.evaluate(_submission({"recipe_id": "py_version", "params": {}}))
    assert a.fingerprint == b.fingerprint
    c = port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}}))
    assert c.fingerprint != a.fingerprint
    request_a = port.build(a, "req-a")
    request_b = port.build(b, "req-b")
    assert request_a.request_digest() != request_b.request_digest()  # request_id 进去了
    assert request_a.env_map["HOME"] != request_b.env_map["HOME"]  # 每请求独立替身


def test_build_creates_an_isolated_sandbox(workspace):
    """§2.6.4：每个请求一份替身，cwd 存在且为空；L2 的 cwd 指向替身 cwd。"""
    port = _port(workspace)
    candidate = port.evaluate(_submission({"recipe_id": "py_version", "params": {}}))
    request = port.build(candidate, "req-x")
    sandbox = Path(port.config_dir) / "exec-sandbox" / "req-x"
    assert (sandbox / "cwd").is_dir()
    assert os.listdir(sandbox / "cwd") == []
    assert os.path.normcase(os.path.realpath(request.cwd)) == os.path.normcase(str(sandbox / "cwd"))
    assert request.cwd_role == "sandbox_cwd"
    assert request.workspace_gen == 7  # gate 代次注入生效


# ---------------------------------------------------------------- T9/9b 重算


def test_verify_is_clean_right_after_build(workspace):
    port = _port(workspace)
    request = port.build(port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}})), "r1")
    assert port.verify(request) is None


def test_verify_detects_a_content_change(workspace):
    port = _port(workspace)
    request = port.build(port.evaluate(_submission({"recipe_id": "py_run_file", "params": {"script": "hello.py"}})), "r1")
    (workspace / "hello.py").write_text("print('changed')\n", encoding="utf-8")
    assert port.verify(request) == "identity_changed"


def test_verify_detects_a_missing_sandbox_cwd(workspace):
    port = _port(workspace)
    request = port.build(port.evaluate(_submission({"recipe_id": "py_version", "params": {}})), "r1")
    os.rmdir(request.cwd)
    assert port.verify(request) == "cwd_missing"


def test_verify_detects_a_directory_identity_change(workspace):
    port = _port(workspace, registry=_full_registry_or_skip("python"))
    candidate = port.evaluate(_submission({"recipe_id": "py_pytest", "params": {"target": "suite"}}))
    request = port.build(candidate, "r1")
    assert request.dir_identity
    (workspace / "suite" / "test_b.py").write_text("def test_b():\n    assert True\n", encoding="utf-8")
    assert port.verify(request) == "identity_changed"


def test_verify_reports_a_policy_change(workspace):
    """策略代次变化（T10b）：`policy_version` 对不上 → `policy_changed`。"""
    port = _port(workspace)
    request = port.build(port.evaluate(_submission({"recipe_id": "py_version", "params": {}})), "r1")
    tampered = ExecutionRequest(
        **{**{field: getattr(request, field) for field in request.__dataclass_fields__},
           "policy_version": "deadbeefdeadbeef"}
    )
    assert port.verify(tampered) == "policy_changed"


def _full_registry_or_skip(exe_ref: str):
    registry = _python_registry()
    if exe_ref not in registry.items:  # pragma: no cover - 机器缺解释器时跳过
        pytest.skip(f"{exe_ref} 在本机不可用")
    return registry


# ---------------------------------------------------------------- 身份


def test_directory_identity_is_deterministic_and_marks_truncation(workspace, monkeypatch):
    """§2.2.4：枚举顺序确定、截取位置唯一；超上限标 `truncated`（不硬拒）。"""
    suite = workspace / "suite"
    for index in range(6):
        (suite / f"f{index}.py").write_text("x = 1\n", encoding="utf-8")
    first = identity.dir_identity(str(workspace), str(suite))
    second = identity.dir_identity(str(workspace), str(suite))
    assert first.digest == second.digest
    assert first.entries == 7  # 6 个新文件 + test_a.py
    assert first.truncated is False
    monkeypatch.setattr(identity, "DIR_ENTRY_LIMIT", 3)
    limited = identity.dir_identity(str(workspace), str(suite))
    assert limited.entries == 3
    assert limited.truncated is True
    assert "只绑定前" in limited.note


def test_workspace_fingerprint_tracks_the_directory_entity(workspace):
    first = identity.workspace_fingerprint(str(workspace))
    again = identity.workspace_fingerprint(str(workspace))
    assert first == again
    other = workspace.parent / "ws-copy"
    other.mkdir()
    assert identity.workspace_fingerprint(str(other)) != first


def test_exe_identity_change_blocks_the_recipe(workspace):
    """§2.1：四元组任何一项变化 → `exe_changed`（不自动重算、不自动信任）。"""
    path = os.path.realpath(sys.executable)
    stale = identity.FileIdentity(
        real_path=path,
        file_id=identity.file_quad(path).file_id,
        size=identity.file_quad(path).size + 1,
        mtime_ns=identity.file_quad(path).mtime_ns,
    )
    registry = exe_module.ExeRegistry()
    registry.items["python"] = exe_module.ResolvedExe(
        exe_ref="python", path=path, quad=stale, digest=identity.content_digest(path)
    )
    port = _port(workspace, registry=registry)
    with pytest.raises(RequestRejected) as info:
        port.evaluate(_submission({"recipe_id": "py_version", "params": {}}))
    assert info.value.code == "exe_changed"


def test_recipes_table_is_the_only_source_of_truth(workspace):
    """产品配方表仍是**内置闭集**（没有任何用户自定义入口，也没有自由命令）。"""
    assert tuple(recipe.recipe_id for recipe in recipes.RECIPES) == (
        "py_version",
        "node_version",
        "uv_version",
        "git_status",
        "git_diff_stat",
        "git_log_oneline",
        "py_run_file",
        "py_pytest",
        "py_module",
    )
