# -*- coding: utf-8 -*-
"""环境允许列表与替身目录的契约（SPEC §2.6）。

纯逻辑：不建进程、不碰内核 API。真实子进程侧的环境观测在
`tests/test_agent_exec_executor.py`（U1a 的机器化版本）。
"""

from __future__ import annotations

import os

import pytest

from pet.agent_exec import env

from pet import platform_facts

pytestmark = pytest.mark.skipif(not platform_facts.is_windows(), reason="执行器依赖 Windows Job Object")


SYSTEM_ROOT = r"C:\\WINDOWS"


@pytest.fixture()
def layout(tmp_path):
    return env.sandbox_layout(str(tmp_path / "config"), "req-0001")


def _build(layout, **kwargs):
    return env.build_environment(layout, system_root=SYSTEM_ROOT, **kwargs)


# --------------------------------------------------------------------------
# §2.6.1 空环境 + 平台必需项
# --------------------------------------------------------------------------


def test_environment_is_exactly_the_platform_allowlist(layout):
    """子进程环境 = §2.6.2 的平台必需项，一条不多（哨兵漏不进来靠的就是这条）。"""
    built = _build(layout)
    assert set(built) == set(env.PLATFORM_ENV_KEYS)


def test_no_forbidden_key_survives_construction(layout):
    built = _build(layout)
    offenders = [key for key in built if env.is_forbidden_name(key)]
    assert not offenders, f"平台必需项里混进了禁止项：{offenders}"


@pytest.mark.parametrize(
    "key",
    [
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "NODE_PATH",
        "HTTP_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "no_Proxy",
        "MY_CUSTOM_PROXY",
        "AWS_SECRET_ACCESS_KEY",
        "AZURE_CLIENT_SECRET",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "KUBECONFIG",
        "DOCKER_AUTH_CONFIG",
        "GH_TOKEN",
        "SSH_AUTH_SOCK",
        "OPENAI_API_KEY",
        "SOME_TOKEN",
        "DB_PASSWORD",
        "SIGNING_KEY",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "BASH_ENV",
        "SHELL",
        "PROMPT_COMMAND",
        "GIT_DIR",
        "UV_INDEX_URL",
        "GIT_ASKPASS",
    ],
)
def test_forbidden_families(key):
    assert env.is_forbidden_name(key) is True


@pytest.mark.parametrize(
    "key",
    ["SystemRoot", "COMSPEC", "PATH", "PATHEXT", "HOME", "TEMP", "PYTHONIOENCODING"],
)
def test_platform_keys_are_not_forbidden(key):
    """平台必需项自己不能落在禁止集合里（否则构造器第一步就自相矛盾）。"""
    assert env.is_forbidden_name(key) is False


def test_executor_owned_git_and_uv_keys_are_the_only_exceptions():
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_TERMINAL_PROMPT", "UV_NO_CONFIG"):
        assert env.is_forbidden_name(key) is False, f"{key} 是执行器自设项，不应被禁止"
        assert env.is_reserved_name(key) is True, f"{key} 是平台保留名，配方不可声明"


# --------------------------------------------------------------------------
# §2.6.1 配方声明项的硬错误
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "declared",
    [
        {"PYTHONPATH": "C:\\evil"},
        {"HTTP_PROXY": "http://127.0.0.1:8080"},
        {"AWS_SECRET_ACCESS_KEY": "x"},
        {"SSH_AUTH_SOCK": "x"},
        {"NODE_OPTIONS": "--require ./x.js"},
    ],
)
def test_recipe_cannot_declare_forbidden_names(layout, declared):
    with pytest.raises(env.EnvContractError) as info:
        _build(layout, declared=declared)
    assert info.value.code == "env_forbidden"


@pytest.mark.parametrize("key", ["SystemRoot", "PATH", "HOME", "TEMP", "COMSPEC"])
def test_recipe_cannot_declare_reserved_names(layout, key):
    with pytest.raises(env.EnvContractError) as info:
        _build(layout, declared={key: "x"})
    assert info.value.code == "env_reserved"


def test_recipe_keys_differing_only_in_case_collide(layout):
    with pytest.raises(env.EnvContractError) as info:
        _build(layout, declared=[("pet_flag", "1"), ("PET_FLAG", "2")])
    assert info.value.code == "env_conflict"


def test_declared_extra_key_is_applied(layout):
    built = _build(layout, declared={"PET_RECIPE_FLAG": "1"})
    assert built["PET_RECIPE_FLAG"] == "1"
    assert set(built) == set(env.PLATFORM_ENV_KEYS) | {"PET_RECIPE_FLAG"}


@pytest.mark.parametrize("declared", [{"K": 1}, {"K": None}, {"K": "a\x00b"}, {"": "x"}, {"A=B": "x"}])
def test_illegal_declared_entries_are_hard_errors(layout, declared):
    with pytest.raises(env.EnvContractError) as info:
        _build(layout, declared=declared)
    assert info.value.code == "invalid_env"


# --------------------------------------------------------------------------
# §2.6.2 平台必需项的取值
# --------------------------------------------------------------------------


def test_sandbox_roles_point_into_the_sandbox(layout):
    built = _build(layout)
    root = os.path.normcase(layout.root)
    for key in (
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
        "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    ):
        value = os.path.normcase(built[key])
        assert value == root or value.startswith(root + os.sep), f"{key}={built[key]} 不在替身根之下"
    assert built["HOME"] == layout.home
    assert built["TEMP"] == layout.temp
    assert built["TMP"] == layout.temp


def test_real_user_home_never_leaks(layout):
    built = _build(layout)
    real_home = os.environ.get("USERPROFILE")
    real_appdata = os.environ.get("APPDATA")
    if real_home:
        assert os.path.normcase(built["USERPROFILE"]) != os.path.normcase(real_home)
        assert os.path.normcase(built["HOME"]) != os.path.normcase(real_home)
    if real_appdata:
        assert os.path.normcase(built["APPDATA"]) != os.path.normcase(real_appdata)


def test_path_has_only_system_dirs_and_trusted_exe_dirs(layout, tmp_path):
    trusted = str(tmp_path / "tools")
    built = _build(layout, trusted_exe_dirs=[trusted])
    parts = built["PATH"].split(";")
    assert parts == [
        os.path.join(SYSTEM_ROOT, "System32"),
        SYSTEM_ROOT,
        os.path.join(SYSTEM_ROOT, "System32", "Wbem"),
        trusted,
    ]
    assert "" not in parts, "PATH 里的空段在 Windows 上等于 cwd，绝不能出现"
    for part in parts:
        assert os.path.isabs(part)


def test_path_never_contains_the_workspace_or_user_profile(layout, tmp_path):
    workspace = str(tmp_path / "workspace")
    built = _build(layout)
    for part in built["PATH"].split(";"):
        normalised = os.path.normcase(part)
        assert not normalised.startswith(os.path.normcase(workspace))
        for key in ("USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            real = os.environ.get(key)
            if real:
                assert not normalised.startswith(os.path.normcase(real))


def test_trusted_exe_dir_must_be_absolute_and_quote_free(layout, tmp_path):
    with pytest.raises(env.EnvContractError):
        _build(layout, trusted_exe_dirs=["tools"])
    with pytest.raises(env.EnvContractError):
        _build(layout, trusted_exe_dirs=[str(tmp_path / "a;b")])


def test_identity_and_deliberately_omitted_keys(layout):
    built = _build(layout)
    for key in ("PYTHONNOUSERSITE", "USERNAME", "USERDOMAIN", "COMPUTERNAME"):
        assert key not in built, f"{key} 按 §2.6.2 不应设置"
    assert built["PATHEXT"] == ".COM;.EXE;.BAT;.CMD"
    assert built["GIT_TERMINAL_PROMPT"] == "0"
    assert built["UV_NO_CONFIG"] == "1"
    assert built["PYTHONIOENCODING"] == "utf-8"
    assert built["COMSPEC"] == os.path.join(SYSTEM_ROOT, "System32", "cmd.exe")


def test_system_root_must_be_absolute(layout):
    with pytest.raises(env.EnvContractError):
        env.build_environment(layout, system_root="Windows")


# --------------------------------------------------------------------------
# 环境块编码
# --------------------------------------------------------------------------


def test_environment_block_is_sorted_and_double_nul_terminated(layout):
    block = env.environment_block(_build(layout))
    assert block.endswith("\x00\x00")
    entries = [item for item in block.split("\x00") if item]
    keys = [entry.split("=", 1)[0] for entry in entries]
    assert keys == sorted(keys, key=str.upper)
    assert len(keys) == len(env.PLATFORM_ENV_KEYS)


def test_environment_block_rejects_oversized(layout):
    huge = "x" * env.ENV_BLOCK_MAX_CHARS
    with pytest.raises(env.EnvContractError) as info:
        env.environment_block({"HOME": huge})
    assert info.value.code == "env_too_large"


# --------------------------------------------------------------------------
# §2.6.4 替身目录
# --------------------------------------------------------------------------


@pytest.mark.parametrize("request_id", ["", "..", ".", "a/b", "a\\b", "x\x00y", "-" * 200])
def test_bad_request_ids_are_refused(tmp_path, request_id):
    with pytest.raises(env.EnvContractError):
        env.sandbox_layout(str(tmp_path), request_id)


def test_sandbox_layout_shape(tmp_path):
    layout = env.sandbox_layout(str(tmp_path), "req-2")
    assert layout.root == os.path.join(str(tmp_path), "exec-sandbox", "req-2")
    for name in env.SANDBOX_SUBDIRS:
        assert getattr(layout, name) == os.path.join(layout.root, name)
    for name in ("xdg_config", "xdg_cache", "xdg_data"):
        assert getattr(layout, name).startswith(layout.root + os.sep)
    assert os.path.dirname(layout.gitconfig_global) == layout.home


def test_create_and_dispose_sandbox(layout):
    env.create_sandbox(layout)
    for directory in layout.all_dirs():
        assert os.path.isdir(directory), f"{directory} 没建出来"
    for path in (layout.gitconfig_global, layout.gitconfig_system):
        assert os.path.isfile(path)
        assert os.path.getsize(path) == 0, "替身里不预置任何配置内容（§2.6.4）"
    assert layout.xdg_config.startswith(layout.root)
    assert env.dispose_sandbox(layout) is True
    assert not os.path.exists(layout.root)
    assert env.dispose_sandbox(layout) is True  # 幂等：已经没了也算成功


def test_sandbox_cwd_must_be_empty(layout):
    env.create_sandbox(layout)
    (open(os.path.join(layout.cwd, "leftover.txt"), "w", encoding="utf-8")).close()
    with pytest.raises(env.SandboxError) as info:
        env.create_sandbox(layout)
    assert info.value.code == "cwd_missing"
