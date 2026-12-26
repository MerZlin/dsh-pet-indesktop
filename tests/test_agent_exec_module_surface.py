# -*- coding: utf-8 -*-
"""Harness P0（工程执行面）：受控 `select` / 逐模块 argv 白名单 / 600 秒预算。

审计结论（`.scratch/assistant-45-completion/HARNESS-GAP-2026-10-31.md` 第 10 行）是
「这一层最硬，代价是只能跑 8 条内置配方」——本批的最小补强只做**类型化执行面**，
不做自由 shell：

1. `py_pytest` 增加受控 `select`（`-k` 表达式）与 600 秒单次预算；
2. 新增枚举 module 执行面 `py_module`：`python -m <module>`，模块取值只能来自
   `pytest` / `ruff` / `mypy` / `compileall`，**argv 逐模块白名单**；
3. 任意 module、危险 flag、shell 拼接一律 `schema_invalid`，且拒绝发生在建请求之前。

公开缝：`recipes.RECIPES` + `schema.validate_params` / `resolve_params` /
`build_argv_for` + `port.RecipeRequestPort.evaluate`（真工作区、真配方表、真 exe
登记）+ `coordinator.exec_timeout_for` + `chat.agent_exec_tool` 的模型可见描述。
"""

from __future__ import annotations

import os
import sys

import pytest

from pet.agent_exec import exe as exe_module
from pet.agent_exec import identity, recipes, schema
from pet.agent_exec.coordinator import Submission
from pet.agent_exec.policy import WriteHistory
from pet.agent_exec.port import RecipeRequestPort
from pet.agent_exec.schema import EXE_PLACEHOLDER, ParamRef, RequestRejected

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


PY_EXE = os.path.realpath(sys.executable)


# --------------------------------------------------------------------------
# 夹具：真工作区 + 真配方表 + 只把 python 钉到当前解释器
# --------------------------------------------------------------------------


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    suite = root / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "m.py").write_text("x = 1\n", encoding="utf-8")
    return root


def _port(workspace):
    registry = exe_module.ExeRegistry()
    registry.items["python"] = exe_module.ResolvedExe(
        exe_ref="python",
        path=PY_EXE,
        quad=identity.file_quad(PY_EXE),
        digest=identity.content_digest(PY_EXE),
    )
    return RecipeRequestPort(
        config_dir=str(workspace.parent / "cfg"),
        workspace_root=str(workspace),
        registry=registry,
        protected_roots=(),
        history_provider=lambda: WriteHistory(
            session_id="s1",
            turn_uid="t1",
            workspace_gen_at_turn_start=7,
            workspace_gen_now=7,
            entries=(),
            complete=True,
        ),
        generation_provider=lambda: 7,
    )


def _submission(payload):
    return Submission(turn_uid="t1", session_id="s1", character="c1", payload=payload)


def _candidate(port, payload):
    return port.evaluate(_submission(payload))


def _argv(port, payload):
    return tuple(_candidate(port, payload).payload.final_argv)


def _rejects(code, func, *args, **kwargs):
    with pytest.raises(RequestRejected) as info:
        func(*args, **kwargs)
    assert info.value.code == code, f"期望 {code}，实际 {info.value.code}：{info.value.detail}"
    return info.value


# --------------------------------------------------------------------------
# 1. py_pytest：受控 select + 600 秒预算
# --------------------------------------------------------------------------


def test_py_pytest_carries_a_600s_budget_and_a_flagged_select_slot():
    recipe = recipes.recipe_for("py_pytest")
    assert recipe.timeout_cap == 600, "pytest 在慢机器上会超过 120 秒：预算必须抬到 600"
    assert recipe.recipe_version == 2, "argv/参数面变了：recipe_version 必须 +1（§2.1）"

    spec = recipe.spec("select")
    assert (spec.kind, spec.required) == ("short_text", False), "select 是可选文本，不是自由参数"
    assert 0 < spec.max_chars <= 200

    slots = [(token.name, token.flag) for token in recipe.argv if isinstance(token, ParamRef)]
    assert ("select", "-k") in slots, "select 必须以固定 -k 选项形式落地，且与值分开当一个 argv 元素"
    assert ("target", "") in slots


def test_select_is_one_argv_element_and_absent_when_not_given(workspace):
    port = _port(workspace)
    target = os.path.realpath(workspace / "suite")

    plain = _argv(port, {"recipe_id": "py_pytest", "params": {"target": "suite"}})
    assert plain == (PY_EXE, "-B", "-m", "pytest", "-p", "no:cacheprovider", target)
    assert "-k" not in plain, "没给 select 就不许出现空的 -k（那会让 pytest 自己报用法错误）"

    chosen = _argv(port, {"recipe_id": "py_pytest", "params": {"target": "suite", "select": "a and b"}})
    assert chosen == (PY_EXE, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-k", "a and b", target)
    assert "a and b" in chosen, "表达式必须是一个完整的 argv 元素（不拆词、不拼 shell）"


@pytest.mark.parametrize(
    "expression",
    [
        "a; rm -rf /",
        "a && b",
        "a || b",
        "a | tee out.txt",
        "$(id)",
        "`id`",
        "a > out.txt",
        "a < in.txt",
        '"quoted"',
        "'quoted'",
        "a\\b",
        "${HOME}",
        "a&b",
        "a=b",
        "a~b",
    ],
)
def test_select_rejects_shell_metacharacters(expression):
    _rejects("schema_invalid", schema.validate_params, recipes.PY_PYTEST, {"target": "suite", "select": expression})


@pytest.mark.parametrize("expression", ["-k", "--exitfirst", "-", "-x", "--co", "-p"])
def test_select_rejects_option_shapes(expression):
    """以 '-' 开头就是另一个选项：本版不为它准备安全操作数形式（fail-closed）。"""
    _rejects("schema_invalid", schema.validate_params, recipes.PY_PYTEST, {"target": "suite", "select": expression})


@pytest.mark.parametrize("expression", ["", "a" * 201, "a\tb", "a\nb", 1, None, True, ["a"]])
def test_select_rejects_empty_control_and_non_string(expression):
    _rejects("schema_invalid", schema.validate_params, recipes.PY_PYTEST, {"target": "suite", "select": expression})


@pytest.mark.parametrize(
    "expression",
    ["test_a", "not slow", "a and (b or c)", "TestClass::test_method", "test_[12]", "case-1", "*_ui", "中文用例"],
)
def test_select_accepts_pytest_k_grammar(expression):
    """受控不等于不可用：名字、布尔组合、括号、通配、nodeid 片段与非 ASCII 名字都要放行。"""
    values = schema.validate_params(recipes.PY_PYTEST, {"target": "suite", "select": expression})
    assert ("select", expression) in values


# --------------------------------------------------------------------------
# 2. 枚举 module 执行面：逐模块 argv 白名单
# --------------------------------------------------------------------------

EXPECTED_MODULES = ("pytest", "ruff", "mypy", "compileall")


def test_py_module_whitelists_exactly_four_modules():
    recipe = recipes.recipe_for("py_module")
    assert recipe.min_tier.label == "L3", "跑工程工具就是 L3：不因「只看不改」而降级"
    selector = recipe.spec("module")
    assert (selector.kind, selector.required) == ("enum", True)
    assert selector.choices == EXPECTED_MODULES
    assert recipe.recipe_version == 1
    assert tuple(variant.module for variant in recipe.variants) == EXPECTED_MODULES


def test_each_module_has_its_own_frozen_argv(workspace):
    port = _port(workspace)
    target = os.path.realpath(workspace / "suite")
    pkg = os.path.realpath(workspace / "pkg")
    expected = {
        "pytest": (PY_EXE, "-B", "-m", "pytest", "-p", "no:cacheprovider", os.path.realpath(workspace / "suite")),
        "ruff": (PY_EXE, "-B", "-m", "ruff", "check", "--no-cache", pkg),
        "mypy": (PY_EXE, "-B", "-m", "mypy", "--no-incremental", pkg),
        "compileall": (PY_EXE, "-B", "-m", "compileall", "-q", pkg),
    }
    for module, argv in expected.items():
        params = {"module": module, "target": "pkg"}
        if module == "pytest":
            params["target"] = "suite"
        assert _argv(port, {"recipe_id": "py_module", "params": params}) == argv, module
    assert target  # 目标就是那个目录的真路径


def test_the_module_selector_is_the_same_argv_as_py_pytest(workspace):
    """两个配方 id 渲染出的 pytest 命令行必须逐位相同（一份真源，两条入口）。"""
    port = _port(workspace)
    via_module = _argv(port, {"recipe_id": "py_module", "params": {"module": "pytest", "target": "suite", "select": "x"}})
    via_py_pytest = _argv(port, {"recipe_id": "py_pytest", "params": {"target": "suite", "select": "x"}})
    assert via_module == via_py_pytest


def test_per_module_timeouts_only_pytest_needs_the_long_budget(workspace):
    port = _port(workspace)
    assert _candidate(port, {"recipe_id": "py_pytest", "params": {"target": "suite"}}).payload.timeout_s == 600
    assert _candidate(port, {"recipe_id": "py_module", "params": {"module": "pytest", "target": "suite"}}).payload.timeout_s == 600
    assert _candidate(port, {"recipe_id": "py_module", "params": {"module": "ruff", "target": "pkg"}}).payload.timeout_s == 120
    assert _candidate(port, {"recipe_id": "py_module", "params": {"module": "mypy", "target": "pkg"}}).payload.timeout_s == 300
    assert _candidate(port, {"recipe_id": "py_module", "params": {"module": "compileall", "target": "pkg"}}).payload.timeout_s == 300


@pytest.mark.parametrize(
    "module",
    [
        "http.server",
        "pip",
        "site",
        "os",
        "sys",
        "pytest ",
        " pytest",
        "PYTEST",
        "pytest --fix",
        "pytest;rm",
        "ruff check",
        "-m",
        "..",
        "",
        1,
        None,
        True,
        ["pytest"],
    ],
)
def test_arbitrary_module_values_are_rejected_before_a_request_exists(workspace, module):
    _rejects(
        "schema_invalid",
        _candidate,
        _port(workspace),
        {"recipe_id": "py_module", "params": {"module": module, "target": "pkg"}},
    )


def test_module_is_required(workspace):
    _rejects("schema_invalid", _candidate, _port(workspace), {"recipe_id": "py_module", "params": {"target": "pkg"}})


@pytest.mark.parametrize(
    "params",
    [
        {"module": "ruff", "target": "pkg", "fix": True},
        {"module": "ruff", "target": "pkg", "flags": "--fix"},
        {"module": "ruff", "target": "pkg", "args": ["--fix"]},
        {"module": "ruff", "target": "pkg", "extra_args": "-o out.txt"},
        {"module": "ruff", "target": "pkg", "select": "a"},
        {"module": "mypy", "target": "pkg", "config_file": "my.ini"},
        {"module": "compileall", "target": "pkg", "d": "x"},
        {"module": "pytest", "target": "suite", "exitfirst": True},
        {"module": "pytest", "target": "suite", "addopts": "-x"},
    ],
)
def test_dangerous_flags_and_foreign_params_have_no_slot(workspace, params):
    """危险 flag 不是「被过滤掉」，而是**根本没有参数位**：多一个键就是 schema_invalid。"""
    _rejects("schema_invalid", _candidate, _port(workspace), {"recipe_id": "py_module", "params": params})


@pytest.mark.parametrize(
    "module,target,code",
    [
        ("pytest", "pkg/helper.txt", "path_invalid"),
        ("ruff", "pkg/helper.txt", "path_invalid"),
        ("mypy", "nope", "path_invalid"),
        ("compileall", "..", "path_invalid"),
        ("ruff", "C:/Windows/System32", "path_invalid"),
    ],
)
def test_module_targets_keep_the_relpath_contract(workspace, module, target, code):
    """换模块不换路径契约：扩展名、存在性、越界与绝对路径照旧是硬拒。"""
    _rejects(code, _candidate, _port(workspace), {"recipe_id": "py_module", "params": {"module": module, "target": target}})


def test_the_select_validator_itself_rejects_not_the_key_set():
    """这条负例要能在「select 已经是合法参数」之后依然红绿分明。

    它断言的是**字符面校验**给出的理由：若回归成「未知参数」，那句「受控字符面」
    就不会出现——两种拒绝的码相同，只有理由能把它们分开。
    """
    error = _rejects("schema_invalid", schema.validate_params, recipes.PY_PYTEST, {"target": "suite", "select": "a; b"})
    assert "select" in error.detail
    assert "受控字符面" in error.detail, f"拒绝理由没有指向字符面白名单：{error.detail}"



def test_select_belongs_to_pytest_only(workspace):
    _rejects(
        "schema_invalid",
        _candidate,
        _port(workspace),
        {"recipe_id": "py_module", "params": {"module": "ruff", "target": "pkg", "select": "x"}},
    )
    allowed = _candidate(
        _port(workspace),
        {"recipe_id": "py_module", "params": {"module": "pytest", "target": "suite", "select": "x"}},
    )
    assert "-k" in allowed.payload.final_argv


def test_target_operand_is_always_absolute_so_it_cannot_become_a_flag(workspace):
    """操作数由可信侧渲染成绝对路径：即使文件名叫 `-rf` 也不会变成选项（§2.1.7）。"""
    weird = workspace / "-rf.py"
    weird.write_text("x = 1\n", encoding="utf-8")
    argv = _argv(_port(workspace), {"recipe_id": "py_module", "params": {"module": "ruff", "target": "-rf.py"}})
    assert argv[-1] == os.path.realpath(weird)
    assert argv[-1].startswith(os.path.realpath(workspace))


# --------------------------------------------------------------------------
# 3. 声明期不变量：模块占位符必须被 argv 真正消费
# --------------------------------------------------------------------------


def _variant(**overrides):
    kwargs = dict(
        module="ruff",
        argv=(EXE_PLACEHOLDER, "-B", "-m", schema.MODULE_PLACEHOLDER, "check", ParamRef("target")),
        params=(recipes.RUFF_TARGET,),
        timeout_cap=120,
    )
    kwargs.update(overrides)
    return schema.ModuleVariant(**kwargs)


def test_a_variant_must_consume_its_module_token_exactly_once():
    with pytest.raises(schema.RecipeSchemaError):
        _variant(argv=(EXE_PLACEHOLDER, "-B", "-m", "ruff", "check", ParamRef("target")))
    with pytest.raises(schema.RecipeSchemaError):
        _variant(
            argv=(
                EXE_PLACEHOLDER,
                "-B",
                "-m",
                schema.MODULE_PLACEHOLDER,
                schema.MODULE_PLACEHOLDER,
                ParamRef("target"),
            )
        )


def test_a_variant_argv_starts_with_the_trusted_exe_placeholder():
    with pytest.raises(schema.RecipeSchemaError):
        _variant(argv=("python.exe", "-B", "-m", schema.MODULE_PLACEHOLDER, ParamRef("target")))


def test_a_variant_module_name_is_a_bare_identifier():
    for bad in ("ruff check", "-m", "ruff;id", "", "Ruff", "a/b", 1):
        with pytest.raises(schema.RecipeSchemaError):
            _variant(module=bad)


def test_variant_params_must_be_consumed_by_its_own_argv():
    with pytest.raises(schema.RecipeSchemaError):
        _variant(params=(recipes.RUFF_TARGET, recipes.PYTEST_SELECT))


def test_a_module_recipe_rejects_a_static_argv_and_derives_its_union():
    with pytest.raises(schema.RecipeSchemaError):
        schema.Recipe(
            recipe_id="py_module",
            min_tier=recipes.L3,
            exe_ref=recipes.EXE_PYTHON,
            argv=(EXE_PLACEHOLDER, "-B", "-m", schema.MODULE_PLACEHOLDER),
            module_param="module",
            variants=(_variant(),),
        )
    recipe = schema.Recipe(
        recipe_id="py_module",
        min_tier=recipes.L3,
        exe_ref=recipes.EXE_PYTHON,
        argv=(),
        module_param="module",
        variants=(_variant(),),
    )
    assert tuple(spec.name for spec in recipe.params) == ("module", "target")
    assert recipe.spec("module").choices == ("ruff",)


def test_params_may_not_be_declared_next_to_variants():
    with pytest.raises(schema.RecipeSchemaError):
        schema.Recipe(
            recipe_id="py_module",
            min_tier=recipes.L3,
            exe_ref=recipes.EXE_PYTHON,
            argv=(),
            params=(recipes.RUFF_TARGET,),
            module_param="module",
            variants=(_variant(),),
        )


# --------------------------------------------------------------------------
# 4. 预算：600 秒必须真的能落到位（回合预算不再把它压回 120）
# --------------------------------------------------------------------------


def test_exec_timeout_for_gives_a_long_recipe_its_full_budget():
    assert recipes.PY_PYTEST.timeout_cap == 600
    assert recipes.recipe_for("py_module").spec("module").choices == EXPECTED_MODULES
    from pet.agent_exec import coordinator as coordinator_module

    assert coordinator_module.exec_timeout_for(600.0, 0.0) == 600.0
    assert coordinator_module.exec_timeout_for(600.0, 500.0) == 100.0
    assert coordinator_module.exec_timeout_for(600.0, 600.0) == 0.0


@pytest.mark.parametrize("used", [0.0, 10.0, 60.0, 119.0])
@pytest.mark.parametrize("cap", [10, 30, 60, 120])
def test_short_recipes_keep_the_old_clamp_bit_for_bit(used, cap):
    """既有配方（≤120 秒）的可用超时与改动前逐位相同：`min(cap, 120 - used)`。"""
    from pet.agent_exec import coordinator as coordinator_module

    assert coordinator_module.exec_timeout_for(float(cap), used) == min(float(cap), 120.0 - used)


def test_the_turn_budget_still_brakes_after_a_long_run():
    from pet.agent_exec import coordinator as coordinator_module

    assert coordinator_module.exec_timeout_for(600.0, 599.5) < 1.0
    assert coordinator_module.TURN_EXEC_BUDGET_S == 120.0, "回合预算默认值不动：只有长配方按需放宽"


# --------------------------------------------------------------------------
# 5. 模型可见描述 + 审计行
# --------------------------------------------------------------------------


def test_the_model_facing_catalog_lists_every_module_and_its_own_params():
    from pet.chat import agent_exec_tool as tool_module

    tool = tool_module.exec_tool(object())
    text = tool.description
    assert "py_module" in text
    for module in EXPECTED_MODULES:
        assert module in text
    assert "select" in text
    assert "600" in text or "py_pytest" in text


def test_the_audit_row_records_the_module_surface_and_its_budget(workspace):
    from pet.agent_exec.coordinator import _request_event_fields

    port = _port(workspace)
    candidate = _candidate(port, {"recipe_id": "py_module", "params": {"module": "ruff", "target": "pkg"}})
    request = port.build(candidate, "r-module")
    row = _request_event_fields(request, ((str(workspace), "<workspace>"),))
    assert row["recipe_id"] == "py_module"
    assert row["recipe_version"] == 1
    assert row["timeout_s"] == 120
    assert "-m" in row["argv_display"] and "ruff" in row["argv_display"]
    assert "check" in row["argv_display"] and "--no-cache" in row["argv_display"]


def test_the_policy_identity_covers_the_variant_table():
    baseline = recipes.POLICY_VERSION
    assert len(baseline) == 16
    assert recipes.compute_policy_version() == baseline
    assert any("module" in rule for rule in recipes.POLICY_RULES), "白名单规则必须进 policy_rules"

    variant = recipes.recipe_for("py_module").variant_for("ruff")
    tampered = schema.ModuleVariant(
        module=variant.module,
        argv=(EXE_PLACEHOLDER, "-B", "-m", schema.MODULE_PLACEHOLDER, "check", ParamRef("target")),
        params=variant.params,
        timeout_cap=variant.timeout_cap,
    )
    swapped = schema.Recipe(
        recipe_id=recipes.recipe_for("py_module").recipe_id,
        min_tier=recipes.L3,
        exe_ref=recipes.EXE_PYTHON,
        argv=(),
        module_param="module",
        variants=tuple(
            tampered if item.module == "ruff" else item
            for item in recipes.recipe_for("py_module").variants
        ),
    )
    tweaked = tuple(
        swapped if item.recipe_id == "py_module" else item for item in recipes.RECIPES
    )
    assert recipes.compute_policy_version(tweaked) != baseline, "逐模块 argv 变了就必须换代次"
