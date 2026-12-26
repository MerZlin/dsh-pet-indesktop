# -*- coding: utf-8 -*-
"""受控执行 v2 阶段一：首版配方清单的正/反例（SPEC §1.13、§2.1、§4.3）。

纯逻辑：零 Qt、零网络、零子进程。`recipes.py` 的固定 argv、tier、cwd 规则、
timeout 用逐条冻结的快照守住——改任何一项都必须同时 `recipe_version += 1`
并同步本快照（§2.1 通用约定）。
"""

from __future__ import annotations

import os

import pytest

from pet.agent_exec import recipes, schema
from pet.agent_exec.schema import (
    CONTENT_DIGEST_MAX_BYTES,
    CWD_ROLE_SANDBOX,
    CWD_ROLE_WORKSPACE,
    EXE_PLACEHOLDER,
    MODULE_PLACEHOLDER,
    RequestRejected,
    validate_params,
)

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


PY_EXE = r"C:\Program Files\Python313\python.exe"
NODE_EXE = r"C:\Program Files\nodejs\node.exe"
UV_EXE = r"C:\Users\me\.local\bin\uv.exe"
GIT_EXE = r"C:\Program Files\Git\bin\git.exe"

#: §2.1 的逐条冻结快照：argv 模板、min_tier、cwd_role、timeout、exe_ref、recipe_version。
#: 分模块配方（`py_module`）另有一份逐模块快照 `EXPECTED_MODULES`。
EXPECTED_RECIPES = {
    "py_version": {
        "argv": (EXE_PLACEHOLDER, "--version"),
        "tier": "L2",
        "cwd_role": CWD_ROLE_SANDBOX,
        "timeout": 10,
        "exe_ref": recipes.EXE_PYTHON,
        "version": 1,
    },
    "node_version": {
        "argv": (EXE_PLACEHOLDER, "--version"),
        "tier": "L2",
        "cwd_role": CWD_ROLE_SANDBOX,
        "timeout": 10,
        "exe_ref": recipes.EXE_NODE,
        "version": 1,
    },
    "uv_version": {
        "argv": (EXE_PLACEHOLDER, "--version"),
        "tier": "L2",
        "cwd_role": CWD_ROLE_SANDBOX,
        "timeout": 10,
        "exe_ref": recipes.EXE_UV,
        "version": 1,
    },
    "git_status": {
        "argv": (
            EXE_PLACEHOLDER,
            "--no-pager",
            "-c",
            "core.pager=cat",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=",
            "status",
            "--porcelain=v1",
            "--untracked-files=normal",
        ),
        "tier": "L3",
        "cwd_role": CWD_ROLE_WORKSPACE,
        "timeout": 30,
        "exe_ref": recipes.EXE_GIT,
        "version": 1,
    },
    "git_diff_stat": {
        "argv": (
            EXE_PLACEHOLDER,
            "--no-pager",
            "-c",
            "core.pager=cat",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "diff.external=",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--stat",
        ),
        "tier": "L3",
        "cwd_role": CWD_ROLE_WORKSPACE,
        "timeout": 30,
        "exe_ref": recipes.EXE_GIT,
        "version": 1,
    },
    "git_log_oneline": {
        "argv": (
            EXE_PLACEHOLDER,
            "--no-pager",
            "-c",
            "core.pager=cat",
            "log",
            "--oneline",
            "-n",
            schema.ParamRef("count"),
        ),
        "tier": "L3",
        "cwd_role": CWD_ROLE_WORKSPACE,
        "timeout": 30,
        "exe_ref": recipes.EXE_GIT,
        "version": 1,
    },
    "py_run_file": {
        "argv": (EXE_PLACEHOLDER, "-B", schema.ParamRef("script")),
        "tier": "L3",
        "cwd_role": CWD_ROLE_WORKSPACE,
        "timeout": 60,
        "exe_ref": recipes.EXE_PYTHON,
        "version": 1,
    },
    "py_pytest": {
        # Harness P0：-k 的受控槽位（可选）+ 600 秒单次预算 ⇒ recipe_version 2。
        "argv": (
            EXE_PLACEHOLDER,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            schema.ParamRef("select", flag="-k"),
            schema.ParamRef("target"),
        ),
        "tier": "L3",
        "cwd_role": CWD_ROLE_WORKSPACE,
        "timeout": 600,
        "exe_ref": recipes.EXE_PYTHON,
        "version": 2,
    },
    "py_module": {
        # 分模块配方：配方级 argv 留空，argv 逐模块声明（见 EXPECTED_MODULES）。
        "argv": (),
        "tier": "L3",
        "cwd_role": CWD_ROLE_WORKSPACE,
        "timeout": 600,
        "exe_ref": recipes.EXE_PYTHON,
        "version": 1,
    },
}

#: `py_module` 的逐模块冻结快照（模块名 → 该模块的 argv 白名单、参数、单次上限）。
EXPECTED_MODULES = {
    "pytest": {
        "argv": (
            EXE_PLACEHOLDER,
            "-B",
            "-m",
            MODULE_PLACEHOLDER,
            "-p",
            "no:cacheprovider",
            schema.ParamRef("select", flag="-k"),
            schema.ParamRef("target"),
        ),
        "params": ("target", "select"),
        "timeout": 600,
    },
    "ruff": {
        "argv": (EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, "check", "--no-cache", schema.ParamRef("target")),
        "params": ("target",),
        "timeout": 120,
    },
    "mypy": {
        "argv": (EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, "--no-incremental", schema.ParamRef("target")),
        "params": ("target",),
        "timeout": 300,
    },
    "compileall": {
        "argv": (EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, "-q", schema.ParamRef("target")),
        "params": ("target",),
        "timeout": 300,
    },
}


def test_recipe_inventory_matches_spec_1_13():
    assert [recipe.recipe_id for recipe in recipes.RECIPES] == list(EXPECTED_RECIPES)
    tiers = [recipe.min_tier.label for recipe in recipes.RECIPES]
    assert tiers == ["L2", "L2", "L2", "L3", "L3", "L3", "L3", "L3", "L3"], "3 条 L2 + 6 条 L3"
    assert len(recipes.RECIPES_BY_ID) == 9


@pytest.mark.parametrize("recipe_id", sorted(EXPECTED_RECIPES))
def test_each_recipe_is_frozen_to_its_spec_row(recipe_id):
    expected = EXPECTED_RECIPES[recipe_id]
    recipe = recipes.recipe_for(recipe_id)
    assert recipe.argv == expected["argv"]
    assert recipe.min_tier.label == expected["tier"]
    assert recipe.cwd_role == expected["cwd_role"]
    assert recipe.timeout_cap == expected["timeout"]
    assert recipe.exe_ref == expected["exe_ref"]
    assert recipe.recipe_version == expected["version"], "§2.1：argv/参数面/上限变了就必须 +1，且同步本快照"
    assert recipe.output_budget.as_tuple() == (256 * 1024, 256 * 1024, 8 * 1024)
    assert recipe.config_sources and recipe.side_effects, "配置来源与副作用说明不得为空"


@pytest.mark.parametrize("module", sorted(EXPECTED_MODULES))
def test_each_module_variant_is_frozen_to_its_whitelist(module):
    expected = EXPECTED_MODULES[module]
    variant = recipes.recipe_for("py_module").variant_for(module)
    assert variant.argv == expected["argv"]
    assert tuple(spec.name for spec in variant.params) == expected["params"]
    assert variant.timeout_cap == expected["timeout"]



def test_git_recipes_carry_the_mandatory_risk_notice():
    notice = "Git 会读取仓库配置，可能执行配置里关联的外部程序"
    for recipe in recipes.RECIPES:
        if recipe.exe_ref == recipes.EXE_GIT:
            assert recipe.risk_notice == notice, "§1.13：git 配方确认文案必须写明该句"
        else:
            assert recipe.risk_notice == ""


def test_all_git_recipes_stay_l3_regardless_of_their_implicit_surface():
    for recipe in recipes.RECIPES:
        if recipe.exe_ref == recipes.EXE_GIT:
            assert recipe.min_tier.label == "L3", "仓库配置读取封不住，不因执行面更小而降级"
            assert recipes.ImplicitCapability.CONFIG_READS in recipe.implicit_capabilities


def test_l2_version_queries_declare_no_implicit_entry_and_no_parameters():
    for recipe_id in ("py_version", "node_version", "uv_version"):
        recipe = recipes.recipe_for(recipe_id)
        assert recipe.params == ()
        assert recipe.implicit_capabilities == frozenset()
        assert recipe.cwd_role == CWD_ROLE_SANDBOX, "§2.1 cwd 表：L2 的 cwd 是空的替身 cwd"
        assert recipe.implicit_entry and "无" in recipe.implicit_entry[0]


def test_py_run_file_parameters():
    spec = recipes.PY_RUN_FILE.spec("script")
    assert (spec.kind, spec.path_kind, spec.must_exist, spec.extensions) == ("relpath", "file", True, (".py",))
    assert spec.identity_bytes_limit == CONTENT_DIGEST_MAX_BYTES, "§2.2.4：显式文件操作数上限 8 MiB"
    assert recipes.PY_RUN_FILE.argv[1] == "-B", "§2.1.7：-B 禁止写 .pyc；且不得使用 -I"
    assert "-I" not in recipes.PY_RUN_FILE.argv


def test_py_pytest_parameters_and_cache_suppression():
    spec = recipes.PY_PYTEST.spec("target")
    assert (spec.kind, spec.path_kind, spec.must_exist, spec.extensions) == (
        "relpath",
        "file_or_dir",
        True,
        (".py",),
    )
    assert spec.identity_bytes_limit is None, "§2.2.4：8 MiB 上限只适用于显式文件操作数"
    argv = recipes.PY_PYTEST.argv
    assert argv[3:6] == ("pytest", "-p", "no:cacheprovider"), "§2.1.8：-p no:cacheprovider 禁止写 .pytest_cache"


def test_git_log_count_bounds_are_1_to_50():
    spec = recipes.GIT_LOG_ONELINE.spec("count")
    assert (spec.kind, spec.minimum, spec.maximum) == ("int", 1, 50)


# --------------------------------------------------------------------------
# 每条配方的正/反例（参数面）
# --------------------------------------------------------------------------


@pytest.mark.parametrize("recipe_id", ["py_version", "node_version", "uv_version"])
def test_l2_version_query_positive_and_negative(recipe_id):
    recipe = recipes.recipe_for(recipe_id)
    exe = {"py_version": PY_EXE, "node_version": NODE_EXE, "uv_version": UV_EXE}[recipe_id]
    assert validate_params(recipe, {}) == ()
    argv = schema.build_argv_for(
        recipe,
        exe_path=exe,
        resolved=schema.resolve_params(recipe, (), schema.PathContext(workspace_root=os.getcwd())),
    )
    assert argv == (exe, "--version")
    with pytest.raises(RequestRejected) as excinfo:
        validate_params(recipe, {"path": "a.py"})
    assert excinfo.value.code == "schema_invalid", "无参数配方不接受任何额外参数"


@pytest.mark.parametrize("recipe_id", ["git_status", "git_diff_stat"])
def test_git_argument_free_recipes(recipe_id):
    recipe = recipes.recipe_for(recipe_id)
    assert validate_params(recipe, {}) == ()
    for bad in ({"count": 1}, {"path": "a.py"}, {"arg": "-x"}):
        with pytest.raises(RequestRejected):
            validate_params(recipe, bad)


def test_git_log_positive_and_negative():
    assert validate_params(recipes.GIT_LOG_ONELINE, {"count": 1}) == (("count", 1),)
    assert validate_params(recipes.GIT_LOG_ONELINE, {"count": 50}) == (("count", 50),)
    for bad in ({"count": 0}, {"count": 51}, {"count": -1}, {"count": "10"}, {"count": True}, {"count": 10.0}):
        with pytest.raises(RequestRejected):
            validate_params(recipes.GIT_LOG_ONELINE, bad)


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    (root / "pkg").mkdir(parents=True)
    (root / "a.py").write_text("print('a')\n", encoding="utf-8")
    (root / "pkg" / "b.py").write_text("print('b')\n", encoding="utf-8")
    (root / "pkg" / "helper.txt").write_text("x\n", encoding="utf-8")
    return root


def test_py_run_file_positive_and_negative(workspace):
    recipe = recipes.PY_RUN_FILE
    values = validate_params(recipe, {"script": "a.py"})
    resolved = schema.resolve_params(recipe, values, schema.PathContext(workspace_root=str(workspace)))
    argv = schema.build_argv_for(recipe, exe_path=PY_EXE, resolved=resolved)
    assert argv == (PY_EXE, "-B", os.path.realpath(workspace / "a.py"))

    for bad in (
        {"script": "missing.py"},  # 不存在
        {"script": "pkg"},  # 目录
        {"script": "pkg/helper.txt"},  # 扩展名
        {"script": "../a.py"},  # 越界形态（词法拒绝）
        {"script": "C:/Windows/System32/calc.py"},  # 绝对路径
        {"script": ""},
        {"script": 1},
        {},
    ):
        with pytest.raises(RequestRejected):
            values = validate_params(recipe, bad)
            schema.resolve_params(recipe, values, schema.PathContext(workspace_root=str(workspace)))


def test_py_pytest_positive_and_negative(workspace):
    recipe = recipes.PY_PYTEST
    for good in ("pkg", "pkg/b.py", "a.py"):
        values = validate_params(recipe, {"target": good})
        resolved = schema.resolve_params(recipe, values, schema.PathContext(workspace_root=str(workspace)))
        argv = schema.build_argv_for(recipe, exe_path=PY_EXE, resolved=resolved)
        assert argv == (PY_EXE, "-B", "-m", "pytest", "-p", "no:cacheprovider", os.path.realpath(workspace / good))
    for bad in ({"target": "pkg/helper.txt"}, {"target": "nope"}, {"target": ".."}, {"target": None}):
        with pytest.raises(RequestRejected):
            values = validate_params(recipe, bad)
            schema.resolve_params(recipe, values, schema.PathContext(workspace_root=str(workspace)))


# --------------------------------------------------------------------------
# policy_version（§2.1：sha256(canonical_json(recipes + policy_rules))[:16]）
# --------------------------------------------------------------------------


def test_policy_version_shape_and_stability():
    assert len(recipes.POLICY_VERSION) == 16
    assert all(char in "0123456789abcdef" for char in recipes.POLICY_VERSION)
    assert recipes.compute_policy_version() == recipes.POLICY_VERSION, "同一份配方表必须算出同一代次"


def test_policy_version_changes_when_a_recipe_changes():
    tweaked = (
        schema.Recipe(
            recipe_id=recipes.PY_VERSION.recipe_id,
            min_tier=recipes.L2,
            exe_ref=recipes.EXE_PYTHON,
            argv=(EXE_PLACEHOLDER, "--version", "--short"),
            cwd_role=CWD_ROLE_SANDBOX,
            timeout_cap=10,
        ),
        *recipes.RECIPES[1:],
    )
    assert recipes.compute_policy_version(tweaked) != recipes.POLICY_VERSION, "argv 变化必须换政策代次"
    assert recipes.compute_policy_version(recipes.RECIPES, ()) != recipes.POLICY_VERSION, "规则串变化同样换代次"


def test_policy_version_changes_when_recipe_version_bumps():
    bumped = (
        schema.Recipe(
            recipe_id=recipes.GIT_LOG_ONELINE.recipe_id,
            min_tier=recipes.L3,
            exe_ref=recipes.EXE_GIT,
            argv=recipes.GIT_LOG_ONELINE.argv,
            params=recipes.GIT_LOG_ONELINE.params,
            cwd_role=CWD_ROLE_WORKSPACE,
            timeout_cap=30,
            recipe_version=2,
        ),
        *[recipe for recipe in recipes.RECIPES if recipe.recipe_id != recipes.GIT_LOG_ONELINE.recipe_id],
    )
    assert recipes.compute_policy_version(bumped) != recipes.POLICY_VERSION


def test_recipes_by_id_is_read_only():
    with pytest.raises(TypeError):
        recipes.RECIPES_BY_ID["hack"] = recipes.PY_VERSION
