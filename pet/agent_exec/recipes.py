# -*- coding: utf-8 -*-
"""受控执行 v2：配方清单与 `policy_version`（SPEC §1.13 / §2.1）。

纯逻辑层：零 Qt、零子进程、零网络。本模块只**声明**配方，不解析 exe、不执行。

清单（§1.13 定死，设置页只读查看、无用户自定义入口）：

- L2 三条纯版本查询：`py_version` / `node_version` / `uv_version`——固定 argv、
  无参数、cwd 指向替身空目录、隐式代码入口声明为「无」。
- L3 六条：`git_status` / `git_diff_stat` / `git_log_oneline`（N≤50）、
  `py_run_file`（`python <relpath>`）、`py_pytest`（`python -m pytest <relpath>`）、
  `py_module`（`python -m <module>`，模块取值只能来自白名单）。
  git 三条全部 L3：`git status` 会读仓库配置，`fsmonitor` / clean filter /
  `include.path` 构成可执行面，证明不了「效果可枚举」（确认文案见 `risk_notice`）。

**Harness P0（2026-11-01，工程执行面）**在**不放宽**「没有自由 shell」的前提下补强
类型化执行：

- `py_pytest` 抬到 600 秒单次预算（慢机器上一条 pytest 跑过 120 秒是常态），并增加
  受控 `select`（`-k` 表达式）。`select` 的字符面是白名单（`SELECT_PATTERN`）：
  引号/反斜杠/分号/管道/美元/尖括号/反引号一律在校验层拒绝，值始终是**一个** argv
  元素，运行时既不拆词也不交给 shell。
- `py_module`：`python -m <module>` 的枚举面，模块只能是 `pytest` / `ruff` / `mypy` /
  `compileall`。**argv 逐模块白名单**在每个变体里各自声明，参数集也各自声明
  （只有 `pytest` 有 `select`）——「另一个模块的参数」不是被忽略，而是未知参数。
  任意 module 取值（`http.server`、`pip`、`site`、`pytest --fix`…）都是
  `schema_invalid`，发生在建请求、弹卡之前。
- 每模块的副作用如实写在配方级说明里：`ruff check` 用 `--no-cache` 不落缓存；
  `mypy --no-incremental` 仍会写 `.mypy_cache`（mypy 官方文档：禁用增量照样写缓存，
  关闭写盘只能 `--cache-dir=nul`（Windows）/`/dev/null`（UNIX），本版不引入平台分支）；
  `compileall` 的产物就是 `__pycache__/*.pyc`（`-B` 挡不住它——实测 `-B` 只挡 import
  写字节码，compileall 自己照写），因此它明确是一次**工作区写**。
- `py_pytest` 与 `py_module(module=pytest)` 渲染出逐位相同的 argv：一条真源（变体表），
  两条入口（`py_pytest` 的 id 已被审计/scheduler 引用，不删）。

`recipe_version`：`py_pytest` 因固定 argv/参数面/超时上限变化 ⇒ **2**；`py_module`
首版 ⇒ 1；其余条目未变仍为 1。任何固定 argv、参数映射、cwd 规则、配置来源、
exe 解析规则变化都必须 +1（§2.1 通用约定）——`tests/test_agent_exec_recipes.py`
用一份逐条冻结的快照（argv、tier、cwd_role、timeout、recipe_version）守住这条。

`policy_version` 的负载额外包含 `module_param` 与各变体的 argv/参数/超时，
因此「逐模块白名单」的任一改动都会换代次（没有变体的条目负载逐字节不变）。
"""

from __future__ import annotations

from hashlib import sha256
from types import MappingProxyType

from .policy import L2, L3, ImplicitCapability, canonical_json
from .schema import (
    CONTENT_DIGEST_MAX_BYTES,
    CWD_ROLE_SANDBOX,
    CWD_ROLE_WORKSPACE,
    EXE_PLACEHOLDER,
    MODULE_PLACEHOLDER,
    ModuleVariant,
    ParamRef,
    ParamSpec,
    Recipe,
)

#: §2.1 的固定候选顺序里 `exe_ref` 的四个取值（解析规则属阶段二执行器）。
EXE_PYTHON = "python"
EXE_NODE = "node"
EXE_UV = "uv"
EXE_GIT = "git"

#: §1.13 / §2.1.4：git 配方确认文案必须写明的风险句。
GIT_RISK_NOTICE = "Git 会读取仓库配置，可能执行配置里关联的外部程序"

#: `py_module` 的模块白名单（也是 `module` 选择器的取值顺序）。
MODULE_CHOICES: tuple[str, ...] = ("pytest", "ruff", "mypy", "compileall")

#: `select`（pytest `-k` 表达式）的受控字符面：只放行名字/布尔组合/通配/括号/点号。
#: 引号、反斜杠、分号、`&`、`|`、`$`、`%`、`^`、`!`、尖括号、反引号、花括号全部在外——
#: 值本身永远是一个 argv 元素（执行器用 argv 列表，不拼命令行），这层是**纵深防御**。
SELECT_PATTERN = r"[\w .:*\[\]()?-]+"
#: `select` 的字符上限（`-k` 表达式的现实长度远低于它）。
SELECT_MAX_CHARS = 200
#: 跑一条 pytest 的单次预算（慢机器上 120 秒不够；§2.1 的 timeout_cap 硬上限是 600）。
PYTEST_TIMEOUT_S = 600
#: `ruff check` / `mypy` / `compileall` 的单次预算（它们不做用户代码执行，不需要 600）。
RUFF_TIMEOUT_S = 120
TYPECHECK_TIMEOUT_S = 300
COMPILEALL_TIMEOUT_S = 300

#: 影响分级判定的稳定规则串（进 `policy_version`；改规则必须同时改这里）。
POLICY_RULES: tuple[str, ...] = (
    "effective_tier=max(recipe_min_tier, implicit_capability_tier)",
    "implicit_capability_tier=L3_when_unsealed",
    "escalation=l3_on_workspace_write_after_turn_start",
    "escalation=never_downgrade",
    "write_history=untrusted_when_missing_incomplete_or_cross_session",
    "relpath_operand=absolute_path",
    "fingerprint=sandbox_paths_replaced_by_role_placeholders",
    "module_surface=enum_whitelist_with_per_module_argv_no_free_args",
)

_VERSION_TIMEOUT_S = 10
_GIT_TIMEOUT_S = 30

_GIT_COMMON_ARGV = (
    EXE_PLACEHOLDER,
    "--no-pager",
    "-c",
    "core.pager=cat",
)


def _version_recipe(
    recipe_id: str,
    *,
    exe_ref: str,
    config_sources: tuple[str, ...],
    implicit_entry: tuple[str, ...],
    side_effects: tuple[str, ...],
) -> Recipe:
    return Recipe(
        recipe_id=recipe_id,
        min_tier=L2,
        exe_ref=exe_ref,
        argv=(EXE_PLACEHOLDER, "--version"),
        recipe_version=1,
        cwd_role=CWD_ROLE_SANDBOX,
        config_sources=config_sources,
        implicit_entry=implicit_entry,
        side_effects=side_effects,
        implicit_capabilities=frozenset(),
        timeout_cap=_VERSION_TIMEOUT_S,
    )


PY_VERSION = _version_recipe(
    "py_version",
    exe_ref=EXE_PYTHON,
    config_sources=(
        "环境变量：只可能来自 §2.6 允许列表，PYTHON* 全剥离",
        "当前/祖先目录配置：无（cwd 是空的替身目录，--version 不做 pyvenv.cfg 搜索）",
        "用户级配置：替身 APPDATA（user site 根）与替身 HOME，均为空目录",
        "系统级：无",
        "exe 相邻文件/原生依赖：python.exe、python3*.dll、VC 运行库、DLLs/*.pyd（信任前提，不逐个摘要）",
        "注册表：无（--version 阶段不读）",
    ),
    implicit_entry=(
        "无：CPython 在解释器初始化之前处理 --version（不跑 site.py / sitecustomize.py / "
        "usercustomize.py / .pth）；该判断由 U1c 负例钉住，证据若推翻则本配方删除或改 L3",
    ),
    side_effects=("无文件写", "无网络", "无子进程", "只读 exe 与原生依赖"),
)

NODE_VERSION = _version_recipe(
    "node_version",
    exe_ref=EXE_NODE,
    config_sources=(
        "环境变量：NODE_OPTIONS / NODE_PATH / NODE_REPL_EXTERNAL_MODULE / NODE_EXTRA_CA_CERTS 全禁用",
        "配置文件搜索：node --version 不读任何配置文件",
        "用户级/系统级配置：无",
        "exe 相邻 DLL：node.exe 与 ICU/VC 运行库（信任前提，不逐个摘要）",
        "注册表：无",
    ),
    implicit_entry=("无：--version 在加载任何 JS 之前退出，NODE_OPTIONS 已剥离，--require 注入不成立",),
    side_effects=("无文件写", "无网络", "无子进程"),
)

UV_VERSION = _version_recipe(
    "uv_version",
    exe_ref=EXE_UV,
    config_sources=(
        "环境变量：UV_* 全剥离，执行器只注入 UV_NO_CONFIG=1",
        "配置文件：uv.toml / pyproject.toml / uv.config.toml 的搜索起点是空的替身 cwd 与"
        " XDG_CONFIG_HOME/APPDATA 派生的用户配置目录（均为空替身目录）",
        "用户级配置：同上",
        "系统级：无",
        "exe 相邻：只有 uv.exe 自身",
        "注册表：无",
    ),
    implicit_entry=("无：--version 不建环境、不同步依赖、不跑构建脚本",),
    side_effects=(
        "无文件写",
        "无网络（--version 不查更新、不自更新；此点只有 psutil 采样连接作弱证据，不声称已证明）",
    ),
)

GIT_STATUS = Recipe(
    recipe_id="git_status",
    min_tier=L3,
    exe_ref=EXE_GIT,
    argv=_GIT_COMMON_ARGV
    + (
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=",
        "status",
        "--porcelain=v1",
        "--untracked-files=normal",
    ),
    recipe_version=1,
    cwd_role=CWD_ROLE_WORKSPACE,
    config_sources=(
        "仓库级 .git/config（含 include.path、core.symlinks、status.*、core.fsmonitor"
        "——已被 -c 覆盖，但覆盖本身依赖 git 版本的优先级语义）",
        ".gitattributes 的 filter driver：git status 判定 modified 时会跑 clean filter，这是可执行入口",
        "core.attributesFile",
        "系统级 %ProgramFiles%\\Git\\etc\\gitconfig（普通用户不可写）与全局 ~/.gitconfig（替身 HOME，空）",
    ),
    implicit_entry=(
        "clean filter 程序",
        "fsmonitor 钩子（已用 -c 关闭）",
        "include.path 引入的外部配置",
    ),
    side_effects=(
        "读 .git/ 全树",
        "可能执行 filter 程序",
        "可能写 .git/index（status 在必要时刷新索引）→ 工作区写入",
    ),
    implicit_capabilities=frozenset(
        {ImplicitCapability.CONFIG_READS, ImplicitCapability.EXEC_EXTENSION_POINTS}
    ),
    timeout_cap=_GIT_TIMEOUT_S,
    risk_notice=GIT_RISK_NOTICE,
)

GIT_DIFF_STAT = Recipe(
    recipe_id="git_diff_stat",
    min_tier=L3,
    exe_ref=EXE_GIT,
    argv=_GIT_COMMON_ARGV
    + (
        "-c",
        "core.fsmonitor=false",
        "-c",
        "diff.external=",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--stat",
    ),
    recipe_version=1,
    cwd_role=CWD_ROLE_WORKSPACE,
    config_sources=(
        "同 git_status",
        "另加 diff.<driver>.textconv（已用 --no-textconv 关闭）",
        "diff.<driver>.command（已用 --no-ext-diff 关闭）",
        "→ 关闭手段的有效性依赖 git 版本与配置优先级：属「已尝试封住」而非「已证明封住」",
    ),
    implicit_entry=(
        "clean filter 程序",
        "diff.external / diff.<driver>.command / textconv（已用固定 argv 关闭，有效性不承诺）",
        "include.path 引入的外部配置",
    ),
    side_effects=("读工作区文件内容", "可能执行 clean filter", "读 .git/"),
    implicit_capabilities=frozenset(
        {ImplicitCapability.CONFIG_READS, ImplicitCapability.EXEC_EXTENSION_POINTS}
    ),
    timeout_cap=_GIT_TIMEOUT_S,
    risk_notice=GIT_RISK_NOTICE,
)

GIT_LOG_ONELINE = Recipe(
    recipe_id="git_log_oneline",
    min_tier=L3,
    exe_ref=EXE_GIT,
    argv=_GIT_COMMON_ARGV + ("log", "--oneline", "-n", ParamRef("count")),
    recipe_version=1,
    cwd_role=CWD_ROLE_WORKSPACE,
    params=(ParamSpec(name="count", kind="int", minimum=1, maximum=50),),
    config_sources=(
        "仓库级 log.* / format.* / pretty.*（--oneline 已固定格式）",
        "include.path",
    ),
    implicit_entry=("仓库配置读取",),
    side_effects=(
        "只读 .git/（不做 fetch、不做签名验证网络请求）",
        "注意：log --oneline 不做 textconv/ext-diff，隐式执行面比前两条小，"
        "但仍按高风险处理：仓库配置读取无法封住，不因「更小」而降级",
    ),
    implicit_capabilities=frozenset({ImplicitCapability.CONFIG_READS}),
    timeout_cap=_GIT_TIMEOUT_S,
    risk_notice=GIT_RISK_NOTICE,
)

#: 工作区里一个**要跑/要检查**的目标（文件或目录）：pytest / ruff / mypy / compileall 共用。
TARGET_PARAM = ParamSpec(
    name="target",
    kind="relpath",
    path_kind="file_or_dir",
    must_exist=True,
    extensions=(".py",),
)
PYTEST_TARGET = TARGET_PARAM
RUFF_TARGET = TARGET_PARAM
MYPY_TARGET = TARGET_PARAM
COMPILEALL_TARGET = TARGET_PARAM

#: `-k <表达式>` 的受控槽位（只有 pytest 有）。
PYTEST_SELECT = ParamSpec(
    name="select",
    kind="short_text",
    required=False,
    max_chars=SELECT_MAX_CHARS,
    pattern=SELECT_PATTERN,
)

#: pytest 的固定尾段：`-p no:cacheprovider` 明确禁止写 .pytest_cache（§2.1.8）；
#: `-k` 只在给了 select 时出现。`py_pytest` 与 `py_module(module=pytest)` 共用这一段，
#: 因此两条入口渲染出的 argv 逐位相同。
_PYTEST_ARGV_TAIL = (
    "-p",
    "no:cacheprovider",
    ParamRef("select", flag="-k"),
    ParamRef("target"),
)

PYTEST_VARIANT = ModuleVariant(
    module="pytest",
    argv=(EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, *_PYTEST_ARGV_TAIL),
    params=(TARGET_PARAM, PYTEST_SELECT),
    timeout_cap=PYTEST_TIMEOUT_S,
)

#: `ruff check --no-cache`：不加 `--fix`（那是工作区写，本版不提供），`--no-cache` 让它
#: 不落 `.ruff_cache`。没有任何自由尾参：要「更严的规则集」只能改 pyproject/ruff.toml。
RUFF_VARIANT = ModuleVariant(
    module="ruff",
    argv=(EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, "check", "--no-cache", ParamRef("target")),
    params=(TARGET_PARAM,),
    timeout_cap=RUFF_TIMEOUT_S,
)

#: `mypy --no-incremental`：不读旧缓存（结论确定）但**仍会写** `.mypy_cache`
#: （mypy 官方文档明确：禁用增量照样写缓存；关写盘只有 `--cache-dir=nul|/dev/null`，
#: 本版不引入平台分支——副作用因此如实写在配方说明里）。
MYPY_VARIANT = ModuleVariant(
    module="mypy",
    argv=(EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, "--no-incremental", ParamRef("target")),
    params=(TARGET_PARAM,),
    timeout_cap=TYPECHECK_TIMEOUT_S,
)

#: `compileall -q`：语法编译。`-B` 挡不住它写 `__pycache__/*.pyc`（实测：compileall
#: 自己写字节码），所以这是一次明确的工作区写；没有 `-f`（不强制重编）。
COMPILEALL_VARIANT = ModuleVariant(
    module="compileall",
    argv=(EXE_PLACEHOLDER, "-B", "-m", MODULE_PLACEHOLDER, "-q", ParamRef("target")),
    params=(TARGET_PARAM,),
    timeout_cap=COMPILEALL_TIMEOUT_S,
)

PY_RUN_FILE = Recipe(
    recipe_id="py_run_file",
    min_tier=L3,
    exe_ref=EXE_PYTHON,
    # -B 明确禁止写 .pyc（减少工作区副作用面）；不用 -I：isolated 模式会把 sys.path[0]
    # 从脚本目录移开，破坏正常的同级 import 语义（§2.1.7）。
    argv=(EXE_PLACEHOLDER, "-B", ParamRef("script")),
    recipe_version=1,
    cwd_role=CWD_ROLE_WORKSPACE,
    params=(
        ParamSpec(
            name="script",
            kind="relpath",
            path_kind="file",
            must_exist=True,
            extensions=(".py",),
            identity_bytes_limit=CONTENT_DIGEST_MAX_BYTES,
        ),
    ),
    config_sources=(
        "工作区内的 conftest.py / sitecustomize.py / __init__.py 链",
        "脚本同目录的模块",
        "pyvenv.cfg",
        "替身 HOME/APPDATA 下的 user site（空）",
        "§2.6 的环境允许列表",
    ),
    implicit_entry=(
        "脚本自身与 import 链",
        "sitecustomize / usercustomize（若替身目录被写入；首版替身目录不预置任何文件且 L1 不可达）",
        "脚本内任意子进程与网络",
    ),
    side_effects=("无上限：当前用户权限的任意代码（§0.1：执行不是隔离）",),
    implicit_capabilities=frozenset(
        {ImplicitCapability.CONFIG_READS, ImplicitCapability.SUBPROCESS, ImplicitCapability.NETWORK}
    ),
    timeout_cap=60,
)

PY_PYTEST = Recipe(
    recipe_id="py_pytest",
    min_tier=L3,
    exe_ref=EXE_PYTHON,
    # 与 `py_module(module=pytest)` 同一条 argv（一条真源）：-p no:cacheprovider 明确
    # 禁止写 .pytest_cache（§2.1.8），-k 只在给了 select 时出现。
    argv=(EXE_PLACEHOLDER, "-B", "-m", "pytest", *_PYTEST_ARGV_TAIL),
    recipe_version=2,
    cwd_role=CWD_ROLE_WORKSPACE,
    params=(TARGET_PARAM, PYTEST_SELECT),
    config_sources=(
        "rootdir 推导会读 pytest.ini / pyproject.toml / tox.ini / setup.cfg / conftest.py",
        "addopts 会被 pytest 当命令行选项执行",
        "conftest.py 在收集阶段执行，[tool.pytest.ini_options] 可指定 plugin",
        "另加载 setuptools entry-point 插件（机器上已装的第三方插件会进入进程）",
    ),
    implicit_entry=(
        "conftest 链",
        "插件",
        "被测代码",
        "addopts 注入的任意选项",
        "测试进程内子进程",
    ),
    side_effects=(
        "无上限（-p no:cacheprovider 只消掉缓存写这一项）",
        "select 只影响选择哪些用例：它不改变被测代码的执行权限",
        "目录目标身份按 §2.2.4 的 dir_identity 定义：条目清单摘要，不是内容集合冻结",
    ),
    implicit_capabilities=frozenset(
        {
            ImplicitCapability.CONFIG_READS,
            ImplicitCapability.EXEC_EXTENSION_POINTS,
            ImplicitCapability.SUBPROCESS,
            ImplicitCapability.NETWORK,
        }
    ),
    timeout_cap=PYTEST_TIMEOUT_S,
)

PY_MODULE = Recipe(
    recipe_id="py_module",
    min_tier=L3,
    exe_ref=EXE_PYTHON,
    # argv 与参数逐模块声明在 variants 里（argv 白名单），配方级只留公共说明。
    argv=(),
    module_param="module",
    variants=(PYTEST_VARIANT, RUFF_VARIANT, MYPY_VARIANT, COMPILEALL_VARIANT),
    recipe_version=1,
    cwd_role=CWD_ROLE_WORKSPACE,
    config_sources=(
        "python -m 会在工作区的可见路径上找模块：同名目录/文件会遮蔽真实工具（跑的是工作区代码）",
        "pytest：pytest.ini / pyproject.toml / tox.ini / setup.cfg / conftest.py 与第三方插件",
        "ruff：pyproject.toml / ruff.toml / .ruff.toml 的规则与 exclude",
        "mypy：mypy.ini / .mypy.ini / pyproject.toml / setup.cfg（`plugins =` 会加载任意模块）",
        "compileall：只读目标目录，不读配置",
    ),
    implicit_entry=(
        "工作区内同名模块（sys.path[0] 是 cwd）",
        "pytest 的 conftest 链与插件",
        "mypy 配置里的 plugins 与 typeshed 查找",
        "四个模块各自的第三方依赖（mypy/ruff 插件生态）",
    ),
    side_effects=(
        "pytest：无上限（-p no:cacheprovider 只消掉缓存写这一项）",
        "ruff check --no-cache：只读目标，不落 .ruff_cache，不加 --fix（本版不提供改写）",
        "mypy --no-incremental：不读旧缓存，但仍会写 .mypy_cache（工作区写；关闭写盘只能 --cache-dir=nul|/dev/null，本版不引入平台分支）",
        "compileall -q：会写 __pycache__/*.pyc（-B 挡不住 compileall 自己写字节码），也因此是一次工作区写",
        "没有自由尾参：危险 flag（--fix / -o / --config-file / -p …）没有参数位，不是被过滤掉",
    ),
    implicit_capabilities=frozenset(
        {
            ImplicitCapability.CONFIG_READS,
            ImplicitCapability.EXEC_EXTENSION_POINTS,
            ImplicitCapability.SUBPROCESS,
            ImplicitCapability.NETWORK,
        }
    ),
    # 配方级上限 = 各模块的最大值；单条请求按变体的 timeout_cap 收紧（见 `timeout_for`）。
    timeout_cap=PYTEST_TIMEOUT_S,
)

#: 产品配方清单（§1.13：3 条 L2 + 6 条 L3，全部内置）。
RECIPES: tuple[Recipe, ...] = (
    PY_VERSION,
    NODE_VERSION,
    UV_VERSION,
    GIT_STATUS,
    GIT_DIFF_STAT,
    GIT_LOG_ONELINE,
    PY_RUN_FILE,
    PY_PYTEST,
    PY_MODULE,
)

RECIPES_BY_ID: MappingProxyType = MappingProxyType({recipe.recipe_id: recipe for recipe in RECIPES})


def recipe_for(recipe_id: str) -> Recipe:
    return RECIPES_BY_ID[recipe_id]


def _argv_payload(argv) -> list:
    """argv 模板的规范化形态：`["param", name]` / `["flag-param", name, flag]` / 字面量。"""
    payload = []
    for token in argv:
        if isinstance(token, ParamRef):
            if token.flag:
                payload.append(["flag-param", token.name, token.flag])
            else:
                payload.append(["param", token.name])
        else:
            payload.append(token)
    return payload


def _param_payload(spec: ParamSpec) -> dict:
    payload = {
        "name": spec.name,
        "kind": spec.kind,
        "required": spec.required,
        "minimum": spec.minimum,
        "maximum": spec.maximum,
        "choices": list(spec.choices),
        "path_kind": spec.path_kind,
        "must_exist": spec.must_exist,
        "extensions": list(spec.extensions),
        "identity_bytes_limit": spec.identity_bytes_limit,
    }
    if spec.pattern:
        # 只有真正声明了字符面白名单的参数才多这一键：其余条目的负载逐字节不变。
        payload["pattern"] = spec.pattern
    return payload


def recipe_payload(recipe: Recipe) -> dict:
    """配方在 `policy_version` 里的规范化形态（argv 槽位写成 `["param", name]`）。

    没有变体的条目**不产生** `module_param` / `variants` 两个键（逐字节与首版一致）；
    分模块配方把它们整表写进来，因此改任何一个模块的白名单都会换代次。
    """
    payload = {
        "recipe_id": recipe.recipe_id,
        "recipe_version": recipe.recipe_version,
        "min_tier": int(recipe.min_tier),
        "exe_ref": recipe.exe_ref,
        "argv": _argv_payload(recipe.argv),
        "params": [_param_payload(spec) for spec in recipe.params],
        "cwd_role": recipe.cwd_role,
        "timeout_cap": recipe.timeout_cap,
        "output_budget": list(recipe.output_budget.as_tuple()),
        "implicit_capabilities": sorted(str(item) for item in recipe.implicit_capabilities),
        "config_sources": list(recipe.config_sources),
        "implicit_entry": list(recipe.implicit_entry),
        "side_effects": list(recipe.side_effects),
        "risk_notice": recipe.risk_notice,
    }
    if recipe.variants:
        payload["module_param"] = recipe.module_param
        payload["variants"] = [
            {
                "module": variant.module,
                "argv": _argv_payload(variant.argv),
                "params": [_param_payload(spec) for spec in variant.params],
                "timeout_cap": variant.timeout_cap,
            }
            for variant in recipe.variants
        ]
    return payload


def compute_policy_version(
    recipes: tuple[Recipe, ...] = RECIPES,
    policy_rules: tuple[str, ...] = POLICY_RULES,
) -> str:
    """`policy_version = sha256(canonical_json(recipes + policy_rules))[:16]`（§2.1）。"""
    payload = {
        "recipes": [recipe_payload(recipe) for recipe in recipes],
        "policy_rules": list(policy_rules),
    }
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:16]


#: 进程启动时算一次并写进请求与审计（§2.1）；常量形式避免每次请求重算。
POLICY_VERSION = compute_policy_version()
