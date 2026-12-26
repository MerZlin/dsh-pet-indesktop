# -*- coding: utf-8 -*-
"""受控执行 v2 阶段一：配方 schema 与 §2.2 参数契约（SPEC §2.2、§4.3-1、§4.3-2）。

全部是纯逻辑用例：零 Qt、零网络、零子进程。relpath 的词法契约不碰磁盘
（§2.2.3 第 1–8 条），文件系统契约只在 `tmp_path` 上的临时工作区里验
（第 9–12 条）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pet.agent_exec import recipes, schema
from pet.agent_exec.schema import (
    CONTENT_DIGEST_MAX_BYTES,
    REQUEST_JSON_MAX_BYTES,
    PathContext,
    Recipe,
    RequestRejected,
    normalize_relpath,
    resolve_relpath,
    validate_params,
)

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")



def _rejects(code, func, *args, **kwargs):
    with pytest.raises(RequestRejected) as excinfo:
        func(*args, **kwargs)
    assert excinfo.value.code == code, f"期望 {code}，实际 {excinfo.value.code}: {excinfo.value.detail}"
    return excinfo.value


# --------------------------------------------------------------------------
# §4.3-1 路径契约：绝对 / 盘符 / UNC / 设备 / ADS 逃逸形态
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "/etc/x",  # POSIX 根
        "\\x",  # 反斜杠根（先统一分隔符后判绝对性）
        "C:/x",  # 盘符绝对
        "C:/x/y.py",
        "C:\\Windows\\System32\\cmd.exe",
        "C:foo",  # 盘符相对
        "c:",  # 盘符本身
        "//srv/share",  # UNC
        "\\\\srv\\share\\x.py",
        "//?/C:/x",  # 设备路径
        "\\\\.\\GLOBALROOT\\x",
        "//./PhysicalDrive0",
    ],
)
def test_absolute_drive_unc_device_paths_all_take_the_same_branch(value):
    error = _rejects("path_invalid", normalize_relpath, value)
    # 顺序类用例：四个形态必须落在同一分支（不是一部分进绝对分支、一部分靠非法字符）
    assert "被拒" in error.detail


@pytest.mark.parametrize(
    "value",
    [
        "x.py:stream",  # ADS  # citation-exempt
        "a:b.py",
        "dir/x.py:$DATA",
    ],
)
def test_alternate_data_streams_are_rejected(value):
    _rejects("path_invalid", normalize_relpath, value)


@pytest.mark.parametrize(
    "value",
    [
        "..",
        "../x.py",
        "a/../b.py",
        "..\\x.py",
        "a\\..\\..\\b",
    ],
)
def test_dotdot_segments_are_rejected_without_lexical_resolution(value):
    _rejects("path_invalid", normalize_relpath, value)


@pytest.mark.parametrize(
    "value",
    [
        "a/b.",  # 段尾点
        "x.py.",  # 整串尾点也是段尾点
        "a /b",  # 段尾空格
        "dir/name.py ",
        "sp ace/x.py",  # 中间空格合法，段尾空格不合法
    ],
)
def test_trailing_space_or_dot_in_any_segment_is_rejected(value):
    if value == "sp ace/x.py":
        assert normalize_relpath(value) == ("sp ace", "x.py")
        return
    _rejects("path_invalid", normalize_relpath, value)


@pytest.mark.parametrize(
    "value",
    [
        "con.txt",
        "CON ",
        "COM1",
        "com9.py",
        "LPT0",
        "COM0.txt",
        "COM¹",
        "LPT³",
        "CLOCK$",
        "CONIN$",
        "conout$.py",
        "sub/aux.py",
        "nul",
    ],
)
def test_windows_reserved_device_names_are_rejected(value):
    _rejects("path_invalid", normalize_relpath, value)


@pytest.mark.parametrize(
    "value",
    [
        "%TEMP%\\x",  # 不展开环境变量：出现即拒
        "~",
        "~/x.py",
        "$HOME/x.py",
        "dir/x*y.py",
        "dir/x?y.py",
        'dir/x"y.py',
        "dir/x<y>.py",
        "dir/x|y.py",
    ],
)
def test_shell_and_expansion_characters_are_rejected_not_expanded(value):
    _rejects("path_invalid", normalize_relpath, value)


@pytest.mark.parametrize(
    "value",
    ["", ".", "./", "/", "\\", ".."],
)
def test_empty_and_collapsed_to_nothing_are_rejected(value):
    _rejects("path_invalid", normalize_relpath, value)


def test_trailing_separator_or_single_dot_segments_fold_away():
    # §2.2.3 第 5 条：空段与 '.' 段折叠丢弃（不是拒绝）
    assert normalize_relpath("a/./") == ("a",)
    assert normalize_relpath("a//") == ("a",)


def test_nul_and_control_characters_are_rejected():
    for value in ("a\x00.py", "a\nb.py", "a\tb.py", "a\x7fb.py", "a\x85b.py"):
        _rejects("schema_invalid", normalize_relpath, value)


def test_260_byte_boundary_and_261_bytes():
    ok = "a" * 256 + ".py"
    assert len(ok.encode("utf-8")) == 259
    assert normalize_relpath(ok) == (ok,)
    exact = "b" * 260
    assert len(exact.encode("utf-8")) == 260 and normalize_relpath(exact) == (exact,)
    _rejects("schema_invalid", normalize_relpath, "c" * 261)


def test_non_string_relpath_is_rejected():
    for value in (None, 1, 1.0, b"a.py", ["a.py"], {"a": 1}, True):
        _rejects("schema_invalid", normalize_relpath, value)


def test_separator_unification_and_folding_happen_before_absolute_judgement():
    assert normalize_relpath("a\\b\\c.py") == ("a", "b", "c.py")
    assert normalize_relpath("./a/./b//c.py") == ("a", "b", "c.py")
    assert normalize_relpath("a/b/") == ("a", "b")
    # 正反斜杠混写也必须落同一分支，而不是「转斜杠后逃掉绝对性判断」
    for value in ("C:\\x", "C:/x", "\\x", "/x"):
        _rejects("path_invalid", normalize_relpath, value)


# --------------------------------------------------------------------------
# §4.3-1 注入尝试：; && -- 等「命令行逃逸」在这里是文件名，安全性来自 argv 直执
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "a;b.py",
        "a&&b.py",
        "a b.py",
        "a&b.py",
        "-foo.py",  # §2.1.7：选项字符开头的文件名必须能正常执行
        "--upload-pack=x.py",
        "a'; rm -rf' .py",
    ],
)
def test_shell_metacharacter_filenames_pass_lexically_but_never_render_as_options(tmp_path, value):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / value).write_text("print('x')\n", encoding="utf-8")
    values = validate_params(recipes.PY_RUN_FILE, {"script": value})
    resolved = schema.resolve_params(
        recipes.PY_RUN_FILE, values, PathContext(workspace_root=str(workspace))
    )
    argv = schema.build_argv_for(
        recipes.PY_RUN_FILE, exe_path=r"C:\Program Files\Python313\python.exe", resolved=resolved
    )
    operand = argv[-1]
    assert os.path.isabs(operand), "relpath 必须是绝对操作数（盘符开头，不会被当成选项）"
    assert not operand.startswith("-")
    assert os.path.basename(operand) == value, "文件名必须逐字保留（不做任何清洗/拼接）"
    # 注入面不存在的原因不是黑名单，而是 argv 直执：每个 token 都是独立参数
    assert argv[:2] == (r"C:\Program Files\Python313\python.exe", "-B")
    assert len(argv) == 3


def test_option_like_integer_cannot_be_rendered():
    # §2.1.6：`-n` 后只接受 1..50 的 int，不接受负数/字符串数字 → 不存在选项注入面
    for bad in (0, -1, 51, "5", "1;2", True, 5.0, 2**63):
        _rejects("schema_invalid", validate_params, recipes.GIT_LOG_ONELINE, {"count": bad})
    values = validate_params(recipes.GIT_LOG_ONELINE, {"count": 50})
    argv = schema.build_argv_for(
        recipes.GIT_LOG_ONELINE, exe_path=r"C:\Program Files\Git\bin\git.exe",
        resolved=schema.resolve_params(recipes.GIT_LOG_ONELINE, values, PathContext(workspace_root=os.getcwd())),
    )
    assert argv[-2:] == ("-n", "50")


# --------------------------------------------------------------------------
# §4.3-2 int 严格性
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [True, False, 1.0, 2.0, "1", "50", None, [], {}, 0, 51, -(2**63), 2**63])
def test_int_type_is_strict(bad):
    _rejects("schema_invalid", validate_params, recipes.GIT_LOG_ONELINE, {"count": bad})


@pytest.mark.parametrize("good", [1, 50])
def test_int_bounds_are_inclusive(good):
    assert validate_params(recipes.GIT_LOG_ONELINE, {"count": good}) == (("count", good),)


def test_unbounded_int_is_a_load_time_error():
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="n", kind="int", minimum=1)
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="n", kind="int", minimum=None, maximum=5)
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="n", kind="int", minimum=5, maximum=1)
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="n", kind="int", minimum=-5, maximum=5)


# --------------------------------------------------------------------------
# §2.2.1 请求级限长与键集合（先于一切类型校验）
# --------------------------------------------------------------------------


def test_request_json_size_limit_precedes_type_validation():
    payload = {"script": "a" * 9000}
    error = _rejects("schema_invalid", validate_params, recipes.PY_RUN_FILE, payload)
    assert "请求 JSON" in error.detail, f"限长必须先于类型校验，实际拒绝理由：{error.detail}"
    assert schema.request_json_size("py_run_file", payload) > REQUEST_JSON_MAX_BYTES


def test_unknown_extra_and_missing_keys_are_hard_rejections():
    _rejects("schema_invalid", validate_params, recipes.PY_VERSION, {"path": "a.py"})
    _rejects("schema_invalid", validate_params, recipes.GIT_LOG_ONELINE, {"count": 5, "extra": 1})
    _rejects("schema_invalid", validate_params, recipes.GIT_LOG_ONELINE, {})
    _rejects("schema_invalid", validate_params, recipes.PY_RUN_FILE, {})
    _rejects("schema_invalid", validate_params, recipes.PY_VERSION, None)
    _rejects("schema_invalid", validate_params, recipes.PY_VERSION, ["a"])


def test_non_json_serialisable_params_are_rejected_not_crashed():
    _rejects("schema_invalid", validate_params, recipes.GIT_LOG_ONELINE, {"count": object()})
    _rejects("schema_invalid", validate_params, recipes.GIT_LOG_ONELINE, {"count": {1, 2}})


def test_recipe_id_lookup_is_exact_and_length_bounded():
    _rejects("unknown_recipe", schema.checked_recipe, "nope", recipes.RECIPES_BY_ID)
    _rejects("unknown_recipe", schema.checked_recipe, "py_version ", recipes.RECIPES_BY_ID)
    _rejects("schema_invalid", schema.checked_recipe, "p" * 65, recipes.RECIPES_BY_ID)
    _rejects("schema_invalid", schema.checked_recipe, 1, recipes.RECIPES_BY_ID)
    assert schema.checked_recipe("py_version", recipes.RECIPES_BY_ID) is recipes.PY_VERSION


def test_recipe_load_requires_argv_slots_to_match_declared_params():
    with pytest.raises(schema.RecipeSchemaError):
        Recipe(
            recipe_id="broken",
            min_tier=recipes.L2,
            exe_ref="python",
            argv=(schema.EXE_PLACEHOLDER, schema.ParamRef("ghost")),
        )
    with pytest.raises(schema.RecipeSchemaError):
        Recipe(
            recipe_id="broken",
            min_tier=recipes.L2,
            exe_ref="python",
            argv=(schema.EXE_PLACEHOLDER,),
            params=(schema.ParamSpec(name="unused", kind="relpath", path_kind="file"),),
        )
    with pytest.raises(schema.RecipeSchemaError):
        Recipe(recipe_id="broken", min_tier=recipes.L2, exe_ref="python", argv=("python.exe",))


def test_argv_cannot_be_built_from_a_relative_executable():
    values = validate_params(recipes.PY_VERSION, {})
    resolved = schema.resolve_params(recipes.PY_VERSION, values, PathContext(workspace_root=os.getcwd()))
    with pytest.raises(schema.RecipeSchemaError):
        schema.build_argv_for(recipes.PY_VERSION, exe_path="python.exe", resolved=resolved)


# --------------------------------------------------------------------------
# §2.2.3 第 9–12 条：真实化、工作区内、保护根、kind/扩展名/8 MiB
# --------------------------------------------------------------------------


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "ws"
    (root / "pkg").mkdir(parents=True)
    (root / "a.py").write_text("print('a')\n", encoding="utf-8")
    (root / "pkg" / "b.py").write_text("print('b')\n", encoding="utf-8")
    (root / "notes.txt").write_text("x\n", encoding="utf-8")
    return root


def _resolve(recipe, value, workspace_root, **kwargs):
    values = validate_params(recipe, {"script": value} if "script" in recipe.param_names else {"target": value})
    return schema.resolve_params(recipe, values, PathContext(workspace_root=str(workspace_root), **kwargs))


def test_relpath_resolution_produces_absolute_operand(workspace):
    resolved = _resolve(recipes.PY_RUN_FILE, "a.py", workspace)
    operand = resolved[0]
    assert operand.real_path == os.path.realpath(workspace / "a.py")
    assert os.path.isabs(operand.operand)
    assert operand.value == "a.py", "§2.5.4：记录口径是工作区相对路径原文"


def test_relpath_kind_exists_and_extension_are_enforced(workspace):
    _rejects("path_invalid", _resolve, recipes.PY_RUN_FILE, "notes.txt", workspace)  # 扩展名
    _rejects("path_invalid", _resolve, recipes.PY_RUN_FILE, "pkg", workspace)  # file 但目标是目录
    _rejects("path_invalid", _resolve, recipes.PY_RUN_FILE, "missing.py", workspace)  # 不存在
    _rejects("path_invalid", _resolve, recipes.PY_PYTEST, "notes.txt", workspace)  # 文件扩展名
    assert _resolve(recipes.PY_PYTEST, "pkg", workspace)[0].real_path == os.path.realpath(workspace / "pkg")
    assert _resolve(recipes.PY_PYTEST, "pkg/b.py", workspace)[0].real_path == os.path.realpath(
        workspace / "pkg" / "b.py"
    )


def test_protected_root_is_checked_on_the_resolved_path(workspace):
    protected = workspace / "pkg"
    (workspace / "conftest.py").write_text("", encoding="utf-8")
    error = _rejects(
        "protected_path",
        _resolve,
        recipes.PY_PYTEST,
        "pkg",
        workspace,
        protected_roots=(str(protected),),
    )
    assert "保护根" in error.detail
    # 同一保护根的子孙同样拒绝，而不是只比字符串相等
    error = _rejects(
        "protected_path",
        _resolve,
        recipes.PY_PYTEST,
        "pkg/b.py",
        workspace,
        protected_roots=(str(workspace / "pkg"),),
    )
    assert "保护根" in error.detail
    # 不在保护根下的同级目标照常放行
    assert _resolve(recipes.PY_RUN_FILE, "a.py", workspace)[0].real_path.endswith("a.py")


def test_symlink_escape_out_of_workspace_is_rejected(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.py").write_text("print('evil')\n", encoding="utf-8")
    link = workspace / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # 未开开发者模式的 Windows 建不了符号链接
        pytest.skip(f"当前环境无法创建符号链接：{exc}")
    _rejects("path_invalid", _resolve, recipes.PY_RUN_FILE, "link/evil.py", workspace)


def test_explicit_file_operand_over_8_mib_is_hard_rejected(workspace):
    big = workspace / "big.py"
    big.write_bytes(b"""# """ + b"x" * (CONTENT_DIGEST_MAX_BYTES + 1))
    error = _rejects("file_too_large_for_identity", _resolve, recipes.PY_RUN_FILE, "big.py", workspace)
    assert "8" in error.detail or str(CONTENT_DIGEST_MAX_BYTES) in error.detail
    # 边界：正好等于上限不拒
    edge = workspace / "edge.py"
    edge.write_bytes(b"x" * CONTENT_DIGEST_MAX_BYTES)
    assert _resolve(recipes.PY_RUN_FILE, "edge.py", workspace)[0].real_path.endswith("edge.py")


def test_directory_operand_is_not_subject_to_the_8_mib_limit(workspace):
    (workspace / "data").mkdir()
    (workspace / "data" / "huge.py").write_bytes(b"x" * (CONTENT_DIGEST_MAX_BYTES + 1))
    resolved = _resolve(recipes.PY_PYTEST, "data", workspace)
    assert resolved[0].real_path == os.path.realpath(workspace / "data")


def test_blank_and_control_only_values_never_resolve():
    _rejects("path_invalid", normalize_relpath, "   ")
    _rejects("schema_invalid", normalize_relpath, "\x85")
    _rejects("path_invalid", normalize_relpath, " . ")


def test_extension_must_be_exactly_py(workspace):
    # splitext 把 ".py --evil" 整体当扩展名 → 不在 ["py"] 内，按 fail-closed 拒绝
    (workspace / "a.py --evil").write_text("x\n", encoding="utf-8")
    _rejects("path_invalid", _resolve, recipes.PY_RUN_FILE, "a.py --evil", workspace)


# --------------------------------------------------------------------------
# 三种参数类型：enum / short_text 已有产品使用者，version 仍无——三者的严格校验照旧
# --------------------------------------------------------------------------


def _typed_recipe(spec):
    return Recipe(
        recipe_id="typed",
        min_tier=recipes.L2,
        exe_ref="python",
        argv=(schema.EXE_PLACEHOLDER, schema.ParamRef(spec.name)),
        params=(spec,),
    )


def test_enum_param_accepts_only_declared_choices():
    recipe = _typed_recipe(schema.ParamSpec(name="mode", kind="enum", choices=("fast", "slow")))
    assert validate_params(recipe, {"mode": "fast"}) == (("mode", "fast"),)
    _rejects("schema_invalid", validate_params, recipe, {"mode": "medium"})
    _rejects("schema_invalid", validate_params, recipe, {"mode": 1})
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="mode", kind="enum")
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="mode", kind="enum", choices=("dup", "dup"))
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="mode", kind="enum", choices=(1, 2))
    with pytest.raises(schema.RecipeSchemaError):
        schema.ParamSpec(name="mode", kind="enum", choices=("a\x00b",))


def test_version_param_is_strict_dotted_numeric():
    recipe = _typed_recipe(schema.ParamSpec(name="at", kind="version"))
    for good in ("1", "1.2", "1.2.3", "0.0.1", "2024.10.23"):
        assert validate_params(recipe, {"at": good}) == (("at", good),)
    for bad in ("v1.2", "1.", ".1", "1..2", "1.2-rc1", "", "1 2", "-1", "1" * 21):
        _rejects("schema_invalid", validate_params, recipe, {"at": bad})


def test_short_text_param_is_length_and_operand_safe():
    recipe = _typed_recipe(schema.ParamSpec(name="label", kind="short_text", max_chars=8))
    assert validate_params(recipe, {"label": "abc"}) == (("label", "abc"),)
    _rejects("schema_invalid", validate_params, recipe, {"label": ""})
    _rejects("schema_invalid", validate_params, recipe, {"label": "abcdefghi"})
    _rejects("schema_invalid", validate_params, recipe, {"label": "-rf"})
    _rejects("schema_invalid", validate_params, recipe, {"label": "a\nb"})
    _rejects("schema_invalid", validate_params, recipe, {"label": 1})


#: 产品参数面闭集：逐配方的参数类型**顺序**（没有参数的配方不进这张表——它们出现
#: 参数时同样会红）。新配方带参数、或既有配方加参数位，都要先在这里过一遍：
#: 参数类型是按实际用途声明的，不是预留空面。
_PARAM_KINDS_BY_RECIPE = {
    "git_log_oneline": ("int",),
    "py_run_file": ("relpath",),
    "py_pytest": ("relpath", "short_text"),
    "py_module": ("enum", "relpath", "short_text"),
}


def test_product_recipes_only_declare_the_types_they_really_use():
    """§1.2 / §2.2：参数类型面按**实际用途**声明，不预留空面。

    Harness P0 之后：`int`（git log 条数）、`relpath`（目标/脚本）、`enum`
    （`py_module.module` 的白名单）、`short_text`（受控 `-k` 表达式）。
    `version` 仍然没有任何产品配方声明——精确版本号由 `--version` 的输出承担。
    """
    declared = {
        recipe.recipe_id: tuple(spec.kind for spec in recipe.params)
        for recipe in recipes.RECIPES
        if recipe.params
    }
    assert declared == _PARAM_KINDS_BY_RECIPE, (
        "参数类型闭集变了：新增参数位要先想清楚它替代了什么自由，再同步这张表"
    )
    kinds = {spec.kind for recipe in recipes.RECIPES for spec in recipe.params}
    assert kinds == {"int", "relpath", "enum", "short_text"}
    assert "version" not in kinds, "没有配方需要模型填版本号：不许把空类型面挂上去"


def _free_text_sites():
    """所有 `short_text` 的**声明位**（配方级 + 逐模块变体级）。

    分模块配方的 `recipe.params` 是从各变体参数推导出的并集，只按 `recipe.params`
    枚举就看不见「只写在某个变体里的那一份」；声明位要按真实来源枚举。
    """
    sites = []
    for recipe in recipes.RECIPES:
        sites.extend(
            (recipe.recipe_id, spec) for spec in recipe.params if spec.kind == "short_text"
        )
        sites.extend(
            (f"{recipe.recipe_id}/{variant.module}", spec)
            for variant in recipe.variants
            for spec in variant.params
            if spec.kind == "short_text"
        )
    return sites


def test_the_only_free_text_param_is_one_bounded_select():
    """自由文本只有 `select` 一个，而且必须带字符面白名单，否则它的自由就是自由命令。

    `py_pytest` 与 `py_module(module=pytest)` 是**同一条 argv 的两个入口**（见
    `recipes._PYTEST_ARGV_TAIL`），所以声明位有三个、参数名只有一个，且必须是
    同一个 `ParamSpec` 对象：一边被放宽、另一边没跟上时，这里必须先红。
    """
    sites = _free_text_sites()
    assert {owner for owner, _spec in sites} == {"py_pytest", "py_module", "py_module/pytest"}
    assert {spec.name for _owner, spec in sites} == {"select"}
    assert len({id(spec) for _owner, spec in sites}) == 1, "select 只有一份声明，两处引用同一个对象"
    for owner, spec in sites:
        assert spec.pattern, f"{owner}: short_text 必须声明 pattern（缺了它就是自由命令）"
        assert spec.required is False, f"{owner}: select 可选——不给就是跑整个目标"
        assert 0 < spec.max_chars <= 200, f"{owner}: 短文本上限必须是有界的小值"


@pytest.mark.parametrize(
    "value",
    [
        "a; rm -rf /",  # 合法前缀之后的注入：`re.search` 口径会放过它
        "a && b",
        "a || b",
        "a | tee out.txt",
        "$(id)",
        "`id`",
        "a > out.txt",
        "a < in.txt",
        "a\nb",
        'a"b',
        "a\\b",
        "a%b",
        "a!b",
        "a^b",
        "a{b}",
    ],
)
def test_free_text_whitelist_screens_the_whole_value_not_a_substring(value):
    """字符面白名单是 `re.fullmatch` 口径：值里**任何**位置出现不放行的字符都整条拒。"""
    spec = recipes.PY_PYTEST.spec("select")
    assert spec.validate("a and b") == "a and b", "前提：合法表达式本身必须是绿的"
    _rejects("schema_invalid", spec.validate, value)


@pytest.mark.parametrize(
    "value",
    ["a", "a and b", "a or not b", "test_x", "TestClass::test_a", "a[0]", "pkg(a or b)", "a?*"],
)
def test_free_text_whitelist_keeps_the_pytest_k_grammar_usable(value):
    # 白名单收得太死会把正常 `-k` 表达式一起杀掉：合法语法必须逐字通过。
    spec = recipes.PY_PYTEST.spec("select")
    assert spec.validate(value) == value


def test_output_budget_rejects_incoherent_values():
    with pytest.raises(schema.RecipeSchemaError):
        schema.OutputBudget(stdout_limit_bytes=0)
    with pytest.raises(schema.RecipeSchemaError):
        schema.OutputBudget(model_body_limit_bytes=1024 * 1024, stdout_limit_bytes=1024)
    assert schema.OutputBudget().as_tuple() == (256 * 1024, 256 * 1024, 8 * 1024)
