# -*- coding: utf-8 -*-
"""受控执行 v2：配方声明式 schema 与参数类型校验（SPEC §2.1 / §2.2）。

纯逻辑层：零 Qt、零子进程、零网络。本模块只做**校验与操作数生成**，
不创建替身目录、不读环境、不执行任何程序（那些属阶段二之后的执行器）。

三条分层口径（对应 spec 的顺序要求）：

1. **请求级限长先于一切类型校验**（§2.2.1）：`validate_params` 的第一件事是算
   请求 JSON 字节数、第二件是键集合，最后才逐参数校验类型。
2. **relpath 的词法契约与文件系统契约分开**（§2.2.3 第 1–8 条 vs 第 9–12 条）：
   `normalize_relpath` 只做纯字符串判定（因此可脱离磁盘做完备的对抗用例），
   `resolve_relpath` 才做 realpath / 工作区内 / 保护根 / kind / 扩展名 / 8 MiB。
3. **操作数形式由可信代码决定**（§2.1.7）：relpath 参数一律渲染为**绝对路径**，
   盘符开头天然不含前导 `-`，因此 `-foo.py` 这类文件名可以正常执行而不成为选项。

关于参数类型的范围：spec §1.2 与 §2.2 写死「首版实际使用的参数类型只有 `int` 与
`relpath`…不预留空类型面」。首版因此只声明了这两种；**Harness P0（2026-11-01）**
新增的枚举 module 执行面第一次真正用到 `enum`（`py_module.module`），`py_pytest` /
`py_module` 的受控 `-k` 表达式用到 `short_text` + `pattern`（字符面白名单，见
`ParamSpec.pattern`）。`version` 仍无产品配方声明，精确的版本号由 `--version` 的
输出承担，不需要模型填。三种类型的校验规则本身与首版一致（基线取自 §2.2.1 的
字符串契约，额外收紧属 fail-closed 加严，见各函数注释）。

**分模块配方（`ModuleVariant`）**：一条配方可以有多个「同一可执行文件 + 不同
`-m <module>`」的变体，每个变体各自持有**逐模块 argv 白名单**与参数集；`module`
选择器是 `enum`，取值只能来自变体表。合法键集合由选中的变体决定——因此
「另一个模块的参数」在这条请求里就是未知参数，而不是被忽略的尾参。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from .policy import CapabilityTier, ImplicitCapability, canonical_json

#: 请求 JSON 规范化后上限（§2.2.1）。
REQUEST_JSON_MAX_BYTES = 8192
#: `recipe_id` 字符上限（§2.2.1）。
RECIPE_ID_MAX_CHARS = 64
#: 单个字符串参数值 UTF-8 上限（§2.2.1 / §2.2.3 第 1 条）。
STRING_PARAM_MAX_BYTES = 260
#: `short_text` 的默认字符上限（spec 未定义该类型，取 ≤ 260 bytes 的保守值）。
SHORT_TEXT_MAX_CHARS = 64
#: `version` 的默认字符上限（同上）。
VERSION_MAX_CHARS = 20
#: 显式文件操作数的全文摘要上限（§2.2.4）：超过即硬拒绝，不采样、不降级。
CONTENT_DIGEST_MAX_BYTES = 8 * 1024 * 1024
#: 输出限额（§2.7.1 / §2.7.2）：stdout、stderr 分别 256 KiB，回传模型每流 8 KiB。
STDOUT_LIMIT_BYTES = 256 * 1024
STDERR_LIMIT_BYTES = 256 * 1024
MODEL_BODY_LIMIT_BYTES = 8 * 1024

#: `argv` 里代表「解析出的可信绝对路径 exe」的占位符（§2.1 固定 argv 的 `PY`/`GIT`…）。
EXE_PLACEHOLDER = "<exe>"
#: 分模块配方 `argv` 里代表「本条变体的模块名」的占位符。变体 argv 必须**恰好出现一次**：
#: 选择器的取值因此一定被 argv 消费掉，不存在「收了参数却没落到命令行」的形态。
MODULE_PLACEHOLDER = "<module>"

#: `cwd_role` 的两个取值（§2.1 的 cwd 表）。
CWD_ROLE_SANDBOX = "sandbox_cwd"
CWD_ROLE_WORKSPACE = "workspace_root"
CWD_ROLES = (CWD_ROLE_SANDBOX, CWD_ROLE_WORKSPACE)

#: 请求可落到的拒绝码：§2.7.4 的 `denied_policy` 家族五个正式码 + `recipe_unavailable`
#: 家族三个码。后者也走同一条拒绝路径（闸门第 5 步的「配方不可用族」，§2.3.5），
#: 同样不弹窗、不扣预算——把它们排除在外会让「exe 被换掉」「布局不支持」掉进
#: `internal_error`，那是把明确原因糊成内部错误。
REJECTION_CODES = frozenset(
    {
        "schema_invalid",
        "path_invalid",
        "protected_path",
        "file_too_large_for_identity",
        "unknown_recipe",
        "recipe_not_found",
        "layout_unsupported",
        "exe_changed",
    }
)

PARAM_KINDS = ("int", "relpath", "enum", "version", "short_text")
PATH_KINDS = ("file", "dir", "file_or_dir")


class RecipeSchemaError(ValueError):
    """配方表加载期硬错误（fail fast，§2.6.1：不静默丢弃、不「以配方为准」）。"""


class RequestRejected(Exception):
    """请求硬拒绝（§2.7.4 的 `denied_policy` 五个码或 `recipe_unavailable` 三个码之一），
    **不弹窗、不扣确认预算**。"""

    def __init__(self, code: str, detail: str) -> None:
        if code not in REJECTION_CODES:
            raise ValueError(f"未知的拒绝码：{code}")
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# 基础字符判定
# --------------------------------------------------------------------------


def _is_control(char: str) -> bool:
    code = ord(char)
    return code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F


def check_string_value(value: object, *, field_name: str = "参数") -> str:
    """§2.2.1 的字符串契约：strict str、UTF-8 ≤ 260 bytes、无 NUL 与 C0/C1。"""
    if type(value) is not str:
        raise RequestRejected("schema_invalid", f"{field_name}必须是字符串（实际 {type(value).__name__}）")
    if any(_is_control(char) for char in value):
        raise RequestRejected("schema_invalid", f"{field_name}含 NUL 或 C0/C1 控制字符")
    if len(value.encode("utf-8")) > STRING_PARAM_MAX_BYTES:
        raise RequestRejected(
            "schema_invalid", f"{field_name}超过 {STRING_PARAM_MAX_BYTES} bytes（UTF-8 编码后）"
        )
    return value


# --------------------------------------------------------------------------
# 参数声明
# --------------------------------------------------------------------------

_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RECIPE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MODULE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")


@dataclass(frozen=True, slots=True)
class ParamRef:
    """`argv` 模板里的参数槽位（§2.1「参数→argv 映射」）。

    `flag` 非空表示这个槽位是「固定选项 + 值」两段：参数**缺省**时两段一起不出现
    （例如 `-k <表达式>`）。这是可选参数唯一被允许的落地形态——把它们塞成一个
    字符串再拆词就等于把拼命令行的手艺交给运行时，那正是受控执行要禁掉的东西。
    """

    name: str
    flag: str = ""

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _PARAM_NAME_RE.match(self.name):
            raise RecipeSchemaError(f"参数槽位名非法：{self.name!r}")
        if self.flag:
            if type(self.flag) is not str or len(self.flag) < 2 or not self.flag.startswith("-"):
                raise RecipeSchemaError(f"参数槽位 {self.name}: flag 必须是 '-x' 形式的固定选项")
            if any(_is_control(char) for char in self.flag):
                raise RecipeSchemaError(f"参数槽位 {self.name}: flag 含控制字符")


@dataclass(frozen=True, slots=True)
class OutputBudget:
    """输出预算（§2.7.1 / §2.7.2）：两流分别限额，回传模型另有每流上限。"""

    stdout_limit_bytes: int = STDOUT_LIMIT_BYTES
    stderr_limit_bytes: int = STDERR_LIMIT_BYTES
    model_body_limit_bytes: int = MODEL_BODY_LIMIT_BYTES

    def __post_init__(self) -> None:
        for name in ("stdout_limit_bytes", "stderr_limit_bytes", "model_body_limit_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise RecipeSchemaError(f"output_budget.{name} 必须是正整数")
        if self.model_body_limit_bytes > self.stdout_limit_bytes:
            raise RecipeSchemaError("output_budget 回传上限不得大于采集上限")

    def as_tuple(self) -> tuple[int, int, int]:
        return (self.stdout_limit_bytes, self.stderr_limit_bytes, self.model_body_limit_bytes)


@dataclass(frozen=True, slots=True)
class ParamSpec:
    """一个参数位的声明（§2.1 的 `参数位[{name,type,必需}]` + §2.2 的类型契约）。"""

    name: str
    kind: str
    required: bool = True
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] = ()
    path_kind: str = ""
    must_exist: bool = False
    extensions: tuple[str, ...] = ()
    max_chars: int = 0
    identity_bytes_limit: int | None = None
    #: `short_text` 的字符面白名单（`re.fullmatch` 口径）。空串 = 不额外限制。
    #: 只允许 `short_text` 声明它：`-k` 表达式这类「必须是单个 argv 元素、且只需要
    #: 一小撮字符」的值靠它封住 shell 元字符，而不是靠运行时过滤。
    pattern: str = ""

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _PARAM_NAME_RE.match(self.name):
            raise RecipeSchemaError(f"参数名非法：{self.name!r}")
        if self.kind not in PARAM_KINDS:
            raise RecipeSchemaError(f"{self.name}: 未知参数类型 {self.kind!r}")
        if type(self.required) is not bool:
            raise RecipeSchemaError(f"{self.name}: required 必须是 bool")
        if self.pattern:
            if self.kind != "short_text":
                raise RecipeSchemaError(f"{self.name}: 只有 short_text 接受 pattern（{self.kind} 不接受）")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise RecipeSchemaError(f"{self.name}: pattern 不是合法正则：{exc}") from exc
        object.__setattr__(self, "choices", tuple(self.choices))
        object.__setattr__(
            self, "extensions", tuple(str(item).lower() for item in self.extensions)
        )
        if self.kind == "int":
            self._check_int_spec()
        elif self.kind == "relpath":
            self._check_relpath_spec()
        elif self.kind == "enum":
            self._check_enum_spec()
        elif self.kind == "version":
            self._reject_unused_fields()
            self._reject_choices()
            if self.max_chars == 0:
                object.__setattr__(self, "max_chars", VERSION_MAX_CHARS)
            if not 0 < self.max_chars <= STRING_PARAM_MAX_BYTES:
                raise RecipeSchemaError(f"{self.name}: version 的 max_chars 越界")
        else:  # short_text
            self._reject_unused_fields()
            self._reject_choices()
            if self.max_chars == 0:
                object.__setattr__(self, "max_chars", SHORT_TEXT_MAX_CHARS)
            if not 0 < self.max_chars <= STRING_PARAM_MAX_BYTES:
                raise RecipeSchemaError(f"{self.name}: short_text 的 max_chars 越界")

    # ---- 逐类型的加载期检查 -------------------------------------------------

    def _reject_unused_fields(self) -> None:
        if self.minimum is not None or self.maximum is not None:
            raise RecipeSchemaError(f"{self.name}: {self.kind} 不接受 min/max 界限")
        if self.path_kind or self.must_exist or self.extensions or self.identity_bytes_limit is not None:
            raise RecipeSchemaError(f"{self.name}: {self.kind} 不接受路径字段")

    def _check_int_spec(self) -> None:
        # §2.2.2：缺任一界限 → 配方加载期报错，不允许无界 int。
        for name in ("minimum", "maximum"):
            value = getattr(self, name)
            if value is None:
                raise RecipeSchemaError(f"{self.name}: int 参数必须同时声明 min 与 max（不允许无界 int）")
            if type(value) is not int:
                raise RecipeSchemaError(f"{self.name}: {name} 必须是 int（strict）")
        if self.minimum > self.maximum:
            raise RecipeSchemaError(f"{self.name}: min > max")
        if self.minimum < 0:
            # §2.1.6：`-n <N>` 只接受正数；渲染出的操作数因此不可能以 `-` 开头。
            raise RecipeSchemaError(f"{self.name}: int 参数的下限不得为负（避免渲染出选项形态的操作数）")
        self._reject_string_fields()

    def _check_relpath_spec(self) -> None:
        if self.path_kind not in PATH_KINDS:
            raise RecipeSchemaError(f"{self.name}: relpath 必须声明 path_kind ∈ {PATH_KINDS}")
        if type(self.must_exist) is not bool:
            raise RecipeSchemaError(f"{self.name}: must_exist 必须是 bool")
        for ext in self.extensions:
            if not ext.startswith(".") or len(ext) < 2:
                raise RecipeSchemaError(f"{self.name}: 扩展名必须以 '.' 开头：{ext!r}")
        if self.minimum is not None or self.maximum is not None or self.choices or self.max_chars:
            raise RecipeSchemaError(f"{self.name}: relpath 不接受 int/choices/max_chars 字段")
        if self.identity_bytes_limit is not None:
            if type(self.identity_bytes_limit) is not int or self.identity_bytes_limit <= 0:
                raise RecipeSchemaError(f"{self.name}: identity_bytes_limit 必须是正整数")

    def _check_enum_spec(self) -> None:
        self._reject_unused_fields()
        if self.max_chars:
            raise RecipeSchemaError(f"{self.name}: enum 不接受 max_chars")
        if not self.choices:
            raise RecipeSchemaError(f"{self.name}: enum 必须声明非空 choices")
        if len(set(self.choices)) != len(self.choices):
            raise RecipeSchemaError(f"{self.name}: enum choices 有重复项")
        for choice in self.choices:
            if type(choice) is not str:
                raise RecipeSchemaError(f"{self.name}: choice 必须是 str")
            if any(_is_control(char) for char in choice):
                raise RecipeSchemaError(f"{self.name}: choice 含控制字符")
            if len(choice.encode("utf-8")) > STRING_PARAM_MAX_BYTES:
                raise RecipeSchemaError(f"{self.name}: choice 超过 {STRING_PARAM_MAX_BYTES} bytes")

    def _reject_choices(self) -> None:
        if self.choices:
            raise RecipeSchemaError(f"{self.name}: {self.kind} 不接受 choices")

    def _reject_string_fields(self) -> None:
        if self.choices or self.path_kind or self.must_exist or self.extensions or self.max_chars:
            raise RecipeSchemaError(f"{self.name}: int 不接受字符串类字段")
        if self.identity_bytes_limit is not None:
            raise RecipeSchemaError(f"{self.name}: int 不接受 identity_bytes_limit")

    # ---- 单值校验 ----------------------------------------------------------

    def validate(self, value: object) -> object:
        """返回校验后的原值（relpath 只做词法检查，真实化在 `resolve_params`）。"""
        if self.kind == "int":
            return self._validate_int(value)
        check_string_value(value, field_name=self.name)
        if self.kind == "relpath":
            normalize_relpath(value, field_name=self.name)
            return value
        if self.kind == "enum":
            if value not in self.choices:
                raise RequestRejected("schema_invalid", f"{self.name} 不在允许取值内")
            return value
        if self.kind == "version":
            return self._validate_version(value)
        return self._validate_short_text(value)

    def _validate_int(self, value: object) -> int:
        # §2.2.2 strict int：JSON `true` 在 Python 里 isinstance(True, int) 为真，必须显式排除。
        if type(value) is not int:
            raise RequestRejected(
                "schema_invalid", f"{self.name} 必须是 int（实际 {type(value).__name__}，不接受 bool/float/字符串数字）"
            )
        if not (self.minimum <= value <= self.maximum):
            raise RequestRejected(
                "schema_invalid", f"{self.name} 必须在 [{self.minimum}, {self.maximum}] 闭区间内"
            )
        return value

    def _validate_version(self, value: str) -> str:
        if len(value) > self.max_chars:
            raise RequestRejected("schema_invalid", f"{self.name} 超过 {self.max_chars} 字符")
        if not _VERSION_RE.match(value):
            raise RequestRejected("schema_invalid", f"{self.name} 必须是点分数字版本（如 1.2.3）")
        return value

    def _validate_short_text(self, value: str) -> str:
        if not value:
            raise RequestRejected("schema_invalid", f"{self.name} 不得为空")
        if len(value) > self.max_chars:
            raise RequestRejected("schema_invalid", f"{self.name} 超过 {self.max_chars} 字符")
        if value[0] == "-":
            # 与 §2.1.7 的操作数纪律一致：本版没有为短文本准备安全操作数形式，
            # 因此选项形态的输入按 fail-closed 拒绝。
            raise RequestRejected("schema_invalid", f"{self.name} 不得以 '-' 开头")
        if self.pattern and re.fullmatch(self.pattern, value) is None:
            raise RequestRejected(
                "schema_invalid",
                f"{self.name} 含不允许的字符（受控字符面：字母数字与 {self.pattern} 里的标点，"
                "不含引号/反斜杠/分号/管道/美元/尖括号/反引号）",
            )
        return value


# --------------------------------------------------------------------------
# relpath 词法契约（§2.2.3 第 1–8 条）
# --------------------------------------------------------------------------

_ABS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_DEVICE_RE = re.compile(r"^//[?.]/")
_ILLEGAL_SEGMENT_CHARS = frozenset('<>"|?*%$~')
_RESERVED_SEGMENT_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$"}
    | {f"COM{index}" for index in range(10)}
    | {f"LPT{index}" for index in range(10)}
    | {"COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
)


def _reject(code: str, field_name: str, detail: str) -> RequestRejected:
    return RequestRejected(code, f"{field_name}: {detail}")


def is_reserved_segment_name(segment: str) -> bool:
    """§2.2.3 第 8 条：去扩展名、去尾部空格/点、大小写不敏感后的保留设备名。"""
    base = segment.split(".")[0].rstrip(" .").upper()
    return base in _RESERVED_SEGMENT_NAMES


def normalize_relpath(value: object, *, field_name: str = "relpath") -> tuple[str, ...]:
    """§2.2.3 第 1–8 条：纯词法契约，返回折叠后的段序列（不做任何磁盘访问）。"""
    text = check_string_value(value, field_name=field_name)  # 1 类型与长度

    unified = text.replace("\\", "/")  # 2 先统一分隔符，后续判断全在这个形式上

    # 3 拒绝绝对 / 盘符相对 / UNC / 设备路径（顺序分支唯一，避免正反斜杠分开判）
    if _DEVICE_RE.match(unified):
        raise _reject("path_invalid", field_name, "设备路径（\\\\?\\ / \\\\.\\）被拒")
    if unified.startswith("//"):
        raise _reject("path_invalid", field_name, "UNC 路径被拒")
    if unified.startswith("/"):
        raise _reject("path_invalid", field_name, "根路径被拒（不解析绝对路径）")
    if _ABS_DRIVE_RE.match(unified):
        raise _reject("path_invalid", field_name, "盘符路径/盘符相对路径被拒（如 C:\\x、C:x）")

    raw_segments = unified.split("/")

    # 4 拒绝 ADS：统一分隔符后任一段内出现 ':' 即拒
    for raw in raw_segments:
        if ":" in raw:
            raise _reject("path_invalid", field_name, "备用数据流（ADS）形态被拒")

    segments: list[str] = []
    for raw in raw_segments:
        if raw in ("", "."):
            continue  # 5 空段与 '.' 段折叠丢弃
        if raw == "..":
            raise _reject("path_invalid", field_name, "'..' 段被拒（不做词法消解后判断）")
        segments.append(raw)

    for segment in segments:
        illegal = _ILLEGAL_SEGMENT_CHARS.intersection(segment)  # 6 逐段非法字符
        if illegal:
            raise _reject(
                "path_invalid", field_name, f"段 {segment!r} 含非法字符 {''.join(sorted(illegal))!r}"
            )
        if segment.endswith(" ") or segment.endswith("."):  # 7 逐段尾空格与尾点
            raise _reject("path_invalid", field_name, f"段 {segment!r} 以空格或 '.' 结尾")
        if is_reserved_segment_name(segment):  # 8 保留设备名
            raise _reject("path_invalid", field_name, f"段 {segment!r} 是 Windows 保留设备名")

    if not segments:
        # spec §2.2.3 未点名该情形：空串 / 单 '.' / 全是分隔符折叠后不构成任何操作数，
        # 这里按 fail-closed 拒绝，而不是把它当成工作区根自身。
        raise _reject("path_invalid", field_name, "折叠后为空路径（不以工作区根自身作为操作数）")
    return tuple(segments)


# --------------------------------------------------------------------------
# relpath 文件系统契约（§2.2.3 第 9–12 条）
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PathContext:
    """解析 relpath 需要的目录身份（§2.2.3 第 9–10 条、§2.6.6 保护根）。"""

    workspace_root: str
    protected_roots: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "protected_roots", tuple(self.protected_roots))
        if not self.workspace_root:
            raise RecipeSchemaError("PathContext 缺少 workspace_root")
        if not os.path.isabs(self.workspace_root):
            raise RecipeSchemaError(f"PathContext.workspace_root 必须是绝对路径：{self.workspace_root!r}")
        for root in self.protected_roots:
            if not os.path.isabs(root):
                raise RecipeSchemaError(f"保护根必须是绝对路径：{root!r}")


@dataclass(frozen=True, slots=True)
class ValidatedParam:
    """一个通过校验的参数：原值（记录用）+ argv 操作数 + 真实路径。"""

    name: str
    kind: str
    value: object
    operand: str
    real_path: str | None = None


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _under(child: str, parent: str) -> bool:
    if _norm(child) == _norm(parent):
        return True
    try:
        return os.path.commonpath([_norm(child), _norm(parent)]) == _norm(parent)
    except ValueError:
        return False


def resolve_relpath(
    value: object,
    spec: ParamSpec,
    context: PathContext,
) -> ValidatedParam:
    """§2.2.3 第 9–13 条：拼接 → realpath → 工作区内 → 保护根 → kind/存在/扩展名/大小。"""
    segments = normalize_relpath(value, field_name=spec.name)

    target = os.path.realpath(os.path.join(context.workspace_root, *segments))  # 9 真实化
    if not _under(target, context.workspace_root):
        raise _reject("path_invalid", spec.name, "解析后越出工作区根（符号链接/联接点逃逸）")

    for root in context.protected_roots:  # 10 保护根（规范化之后的实际排除规则）
        if _under(target, root):
            raise _reject("protected_path", spec.name, "目标命中保护根（执行策略/审计/配置/配方/替身/阶段记录）")

    exists = os.path.exists(target)
    if not exists and spec.must_exist:  # 11 kind 与存在性
        raise _reject("path_invalid", spec.name, "目标不存在（配方要求 must_exist）")
    if exists:
        if spec.path_kind == "file":
            matched = os.path.isfile(target)
        elif spec.path_kind == "dir":
            matched = os.path.isdir(target)
        else:
            matched = os.path.isfile(target) or os.path.isdir(target)
        if not matched:
            raise _reject("path_invalid", spec.name, f"目标类型不满足 {spec.path_kind}")
        if os.path.isfile(target) and spec.extensions:
            extension = os.path.splitext(target)[1].lower()
            if extension not in spec.extensions:
                raise _reject(
                    "path_invalid",
                    spec.name,
                    f"扩展名必须在 {list(spec.extensions)} 内（实际 {extension or '无'}）",
                )
        if spec.identity_bytes_limit is not None and os.path.isfile(target):
            size = os.path.getsize(target)
            if size > spec.identity_bytes_limit:  # §2.2.4：超过即硬拒绝，不采样不降级
                raise _reject(
                    "file_too_large_for_identity",
                    spec.name,
                    f"文件 {size} bytes 超过摘要上限 {spec.identity_bytes_limit} bytes",
                )

    # 12 操作数形式：绝对路径（盘符开头，天然不含前导 '-'，不会被解释成选项）
    operand = _absolute_operand(target)
    return ValidatedParam(name=spec.name, kind=spec.kind, value=value, operand=operand, real_path=target)


def _absolute_operand(target: str) -> str:
    if not os.path.isabs(target) or target.startswith("-"):
        raise RecipeSchemaError(f"relpath 操作数必须是绝对路径：{target!r}")
    return target


# --------------------------------------------------------------------------
# 配方声明
# --------------------------------------------------------------------------


def _check_argv_shape(owner: str, argv: tuple[object, ...], *, requires_module_token: bool) -> None:
    """argv 模板的公共加载期检查（静态配方与模块变体共用一套口径）。"""
    if not argv:
        raise RecipeSchemaError(f"{owner}: argv 不得为空")
    if argv[0] != EXE_PLACEHOLDER:
        raise RecipeSchemaError(f"{owner}: argv[0] 必须是 {EXE_PLACEHOLDER}（exe 由可信侧解析，绝不查 PATH）")
    for token in argv:
        if isinstance(token, ParamRef):
            continue
        if type(token) is not str:
            raise RecipeSchemaError(f"{owner}: argv 元素必须是 str 或 ParamRef")
        if any(_is_control(char) for char in token):
            raise RecipeSchemaError(f"{owner}: argv 字面量含控制字符")
    module_tokens = sum(1 for token in argv if token == MODULE_PLACEHOLDER)
    if requires_module_token and module_tokens != 1:
        raise RecipeSchemaError(f"{owner}: argv 必须恰好含一个 {MODULE_PLACEHOLDER}（模块选择器要被命令行真正消费）")
    if not requires_module_token and module_tokens:
        raise RecipeSchemaError(f"{owner}: 静态配方的 argv 不含 {MODULE_PLACEHOLDER}（它只属于模块变体）")


def _check_param_slots(owner: str, argv: tuple[object, ...], params: tuple[ParamSpec, ...]) -> None:
    """参数 ↔ argv 槽位的双向对账（声明了就必须被消费，反之亦然）。"""
    names = [spec.name for spec in params]
    if len(set(names)) != len(names):
        raise RecipeSchemaError(f"{owner}: 参数名重复")
    slots = [token for token in argv if isinstance(token, ParamRef)]
    slot_names = [token.name for token in slots]
    if len(set(slot_names)) != len(slot_names):
        raise RecipeSchemaError(f"{owner}: argv 里同一参数出现多次")
    for slot in slot_names:
        if slot not in names:
            raise RecipeSchemaError(f"{owner}: argv 引用了未声明的参数 {slot!r}")
    for spec in params:
        hits = [token for token in slots if token.name == spec.name]
        if not hits:
            raise RecipeSchemaError(f"{owner}: 声明的参数 {spec.name!r} 没有 argv 槽位")
        if spec.required:
            if any(token.flag for token in hits):
                raise RecipeSchemaError(f"{owner}: 必需参数 {spec.name!r} 必须是裸槽位")
        elif not all(token.flag for token in hits):
            # 可选参数只能以「固定选项 + 值」出现：缺省时两段一起消失，不留空元素。
            raise RecipeSchemaError(f"{owner}: 可选参数 {spec.name!r} 必须带固定选项（否则缺省时只能留空元素）")


@dataclass(frozen=True, slots=True)
class ModuleVariant:
    """`python -m <module>` 的一个白名单变体（Harness P0 的逐模块 argv 白名单）。

    每个变体自带完整 argv 与自己的参数集：`module=pytest` 有 `select`，`ruff` /
    `mypy` / `compileall` 没有——因此「把 -k 传给 ruff」在校验层就是未知参数。
    `timeout_cap=0` 表示继承配方级上限（配方级是各模块的最大值）。
    """

    module: str
    argv: tuple[object, ...]
    params: tuple[ParamSpec, ...] = ()
    timeout_cap: int = 0

    def __post_init__(self) -> None:
        if type(self.module) is not str or not _MODULE_TOKEN_RE.match(self.module):
            raise RecipeSchemaError(f"模块名非法：{self.module!r}（只能是小写字母开头的标识符）")
        object.__setattr__(self, "argv", tuple(self.argv))
        object.__setattr__(self, "params", tuple(self.params))
        owner = f"模块 {self.module}"
        _check_argv_shape(owner, self.argv, requires_module_token=True)
        _check_param_slots(owner, self.argv, self.params)
        if self.timeout_cap and (type(self.timeout_cap) is not int or not 1 <= self.timeout_cap <= 600):
            raise RecipeSchemaError(f"{owner}: timeout_cap 必须是 0 或 1..600 的 int")


@dataclass(frozen=True, slots=True)
class Recipe:
    """一条配方（§2.1 全量表字段 + schema 层的加载期校验）。

    **分模块配方**（`variants` 非空）不写 `argv` / `params`：argv 逐模块声明在变体里，
    参数表由 `module` 选择器与各变体参数**推导**（同名参数必须在各变体里定义一致），
    因此不存在「表里写了参数、命令行里没落」的形态。
    """

    recipe_id: str
    min_tier: CapabilityTier
    argv: tuple[object, ...]
    exe_ref: str
    params: tuple[ParamSpec, ...] = ()
    cwd_role: str = CWD_ROLE_WORKSPACE
    config_sources: tuple[str, ...] = ()
    implicit_entry: tuple[str, ...] = ()
    side_effects: tuple[str, ...] = ()
    implicit_capabilities: frozenset[ImplicitCapability] = frozenset()
    timeout_cap: int = 60
    recipe_version: int = 1
    output_budget: OutputBudget = field(default_factory=OutputBudget)
    risk_notice: str = ""
    #: 分模块配方的选择器参数名（`enum`，取值 = `variants` 的模块名，顺序一致）。
    module_param: str = ""
    variants: tuple[ModuleVariant, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "variants", tuple(self.variants))
        if type(self.module_param) is not str:
            raise RecipeSchemaError(f"{self.recipe_id}: module_param 必须是 str")
        self._check_identity()
        if self.variants:
            self._check_variants()
        else:
            if self.module_param:
                raise RecipeSchemaError(f"{self.recipe_id}: 声明了 module_param 就必须给 variants")
            self._check_argv()
            self._check_params()

    def _check_identity(self) -> None:
        if type(self.recipe_id) is not str or not _RECIPE_ID_RE.match(self.recipe_id):
            raise RecipeSchemaError(f"recipe_id 非法：{self.recipe_id!r}")
        if len(self.recipe_id) > RECIPE_ID_MAX_CHARS:
            raise RecipeSchemaError(f"recipe_id 超过 {RECIPE_ID_MAX_CHARS} 字符")
        if not isinstance(self.min_tier, CapabilityTier):
            raise RecipeSchemaError(f"{self.recipe_id}: min_tier 必须是 CapabilityTier")
        if type(self.recipe_version) is not int or self.recipe_version < 1:
            raise RecipeSchemaError(f"{self.recipe_id}: recipe_version 必须是 ≥1 的 int")
        if type(self.timeout_cap) is not int or not 1 <= self.timeout_cap <= 600:
            raise RecipeSchemaError(f"{self.recipe_id}: timeout_cap 必须是 1..600 的 int")
        if self.cwd_role not in CWD_ROLES:
            raise RecipeSchemaError(f"{self.recipe_id}: 未知 cwd_role {self.cwd_role!r}")
        if type(self.exe_ref) is not str or not self.exe_ref:
            raise RecipeSchemaError(f"{self.recipe_id}: exe_ref 不得为空")
        for capability in self.implicit_capabilities:
            if not isinstance(capability, ImplicitCapability):
                raise RecipeSchemaError(f"{self.recipe_id}: 未知隐式能力 {capability!r}")
        object.__setattr__(self, "implicit_capabilities", frozenset(self.implicit_capabilities))
        for name in ("config_sources", "implicit_entry", "side_effects"):
            object.__setattr__(self, name, tuple(str(item) for item in getattr(self, name)))
        if type(self.risk_notice) is not str:
            raise RecipeSchemaError(f"{self.recipe_id}: risk_notice 必须是 str")

    def _check_argv(self) -> None:
        object.__setattr__(self, "argv", tuple(self.argv))
        _check_argv_shape(self.recipe_id, self.argv, requires_module_token=False)

    def _check_params(self) -> None:
        object.__setattr__(self, "params", tuple(self.params))
        _check_param_slots(self.recipe_id, self.argv, self.params)

    def _check_variants(self) -> None:
        if self.argv:
            raise RecipeSchemaError(f"{self.recipe_id}: 分模块配方的 argv 必须留空（argv 逐模块声明在 variants 里）")
        if self.params:
            raise RecipeSchemaError(
                f"{self.recipe_id}: 分模块配方的参数由 module 选择器与各模块参数推导，不得另写 params"
            )
        if type(self.module_param) is not str or not _PARAM_NAME_RE.match(self.module_param):
            raise RecipeSchemaError(f"{self.recipe_id}: module_param 非法：{self.module_param!r}")
        modules = [variant.module for variant in self.variants]
        if len(set(modules)) != len(modules):
            raise RecipeSchemaError(f"{self.recipe_id}: 模块名重复")
        union: dict[str, ParamSpec] = {}
        for variant in self.variants:
            for spec in variant.params:
                if spec.name == self.module_param:
                    raise RecipeSchemaError(
                        f"{self.recipe_id}: 模块 {variant.module} 的参数 {spec.name!r} 与选择器同名"
                    )
                known = union.get(spec.name)
                if known is not None and known != spec:
                    raise RecipeSchemaError(
                        f"{self.recipe_id}: 参数 {spec.name!r} 在不同模块里的定义不一致"
                    )
                union[spec.name] = spec
        selector = ParamSpec(name=self.module_param, kind="enum", choices=tuple(modules))
        object.__setattr__(self, "params", (selector, *union.values()))

    # ---- 查询与渲染 --------------------------------------------------------

    def spec(self, name: str) -> ParamSpec:
        for spec in self.params:
            if spec.name == name:
                return spec
        raise KeyError(name)

    @property
    def param_names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.params)

    def variant_for(self, module: str) -> ModuleVariant:
        for variant in self.variants:
            if variant.module == module:
                return variant
        raise KeyError(module)

    def argv_template_for(self, operands: Mapping[str, str]) -> tuple[object, ...]:
        """本条请求实际要渲染的 argv 模板（分模块配方按选择器取变体）。"""
        if not self.variants:
            return self.argv
        module_value = operands.get(self.module_param)
        if type(module_value) is not str:
            raise RecipeSchemaError(f"{self.recipe_id}: 缺少模块选择器 {self.module_param!r} 的操作数")
        try:
            return self.variant_for(module_value).argv
        except KeyError:
            raise RecipeSchemaError(f"{self.recipe_id}: 未知模块 {module_value!r}") from None

    def timeout_for(self, values: Sequence[tuple[str, object]] = ()) -> int:
        """本次请求可申请的单次上限（分模块配方按模块取，缺省继承配方级）。"""
        if not self.variants:
            return int(self.timeout_cap)
        variant = self.variant_for(dict(values).get(self.module_param))
        return int(variant.timeout_cap or self.timeout_cap)

    def build_argv(self, *, exe_path: str, operands: Mapping[str, str]) -> tuple[str, ...]:
        """可信侧生成最终 argv（§2.1.7）：`exe_path` 必须是解析出的绝对路径。"""
        if not os.path.isabs(exe_path):
            raise RecipeSchemaError(f"{self.recipe_id}: exe_path 必须是绝对路径（绝不查 PATH、绝不用工作区内同名程序）")
        template = self.argv_template_for(operands)
        module_name = ""
        if self.variants:
            module_name = str(operands[self.module_param])
        rendered: list[str] = []
        for token in template:
            if isinstance(token, ParamRef):
                if token.name not in operands:
                    if token.flag:
                        continue  # 可选参数的「固定选项 + 值」两段一起消失
                    raise RecipeSchemaError(f"{self.recipe_id}: 缺少参数 {token.name!r} 的操作数")
                if token.flag:
                    rendered.append(token.flag)
                rendered.append(operands[token.name])
            elif token == EXE_PLACEHOLDER:
                rendered.append(exe_path)
            elif token == MODULE_PLACEHOLDER:
                rendered.append(module_name)
            else:
                rendered.append(token)
        return tuple(rendered)


# --------------------------------------------------------------------------
# 请求级校验入口
# --------------------------------------------------------------------------


def request_json_size(recipe_id: str, params: Mapping[str, object]) -> int:
    """§2.2.1：请求 JSON 规范化后的字节数（与摘要同一序列化口径）。"""
    return len(canonical_json({"recipe_id": recipe_id, "params": dict(params)}).encode("utf-8"))


def _request_specs(recipe: Recipe, params: Mapping[str, object]) -> tuple[ParamSpec, ...]:
    """本条请求合法的参数声明表（分模块配方按选择器取变体）。

    选择器本身先校验一次（类型 + 取值）：它决定「哪些键合法」，所以在键集合检查之前
    就必须可信——这是 §2.2.1 三层顺序在分模块配方上的唯一细化，理由写在模块文档里。
    """
    if not recipe.variants:
        return recipe.params
    selector = recipe.spec(recipe.module_param)
    if recipe.module_param not in params:
        raise RequestRejected("schema_invalid", f"缺少必需参数 ['{recipe.module_param}']")
    selector.validate(params[recipe.module_param])
    variant = recipe.variant_for(params[recipe.module_param])
    return (selector, *variant.params)


def validate_params(recipe: Recipe, params: object) -> tuple[tuple[str, object], ...]:
    """§2.2.1 + §2.2.2/§2.2.3(1–8)：限长 → 键集合 → 逐参数类型/词法。

    返回按声明顺序排列的 `(name, value)` 元组（值保持原样，供 §2.5.4 记录）；
    分模块配方的顺序是「选择器 + 该模块自己的参数」。
    """
    if not isinstance(params, Mapping):
        raise RequestRejected("schema_invalid", "params 必须是 JSON 对象")
    try:
        size = request_json_size(recipe.recipe_id, params)
    except (TypeError, ValueError) as exc:
        raise RequestRejected("schema_invalid", f"params 不可序列化为 JSON：{exc}") from exc
    if size > REQUEST_JSON_MAX_BYTES:
        raise RequestRejected(
            "schema_invalid", f"请求 JSON {size} bytes 超过上限 {REQUEST_JSON_MAX_BYTES} bytes"
        )

    specs = _request_specs(recipe, params)
    declared = {spec.name: spec for spec in specs}
    keys = list(params.keys())
    for key in keys:
        if type(key) is not str or key not in declared:
            detail = "不接受额外参数/尾参透传"
            if recipe.variants:
                # 让模型能自我纠正：这条请求的模块到底收哪几个参数。
                detail = (
                    f"module={params.get(recipe.module_param)!r} 只接受 "
                    f"{sorted(declared)}；{detail}"
                )
            raise RequestRejected("schema_invalid", f"未知参数 {key!r}（{detail}）")
    if len(keys) != len(set(keys)):
        raise RequestRejected("schema_invalid", "参数键重复")
    if len(keys) > len(specs):
        raise RequestRejected("schema_invalid", "参数个数多于配方声明")
    missing = [spec.name for spec in specs if spec.required and spec.name not in params]
    if missing:
        raise RequestRejected("schema_invalid", f"缺少必需参数 {missing}")

    validated: list[tuple[str, object]] = []
    for spec in specs:
        if spec.name not in params:
            continue
        validated.append((spec.name, spec.validate(params[spec.name])))
    return tuple(validated)


def resolve_params(
    recipe: Recipe,
    values: Sequence[tuple[str, object]],
    context: PathContext,
) -> tuple[ValidatedParam, ...]:
    """§2.2.3 第 9–13 条：把已通过词法校验的参数真实化并生成操作数。"""
    resolved: list[ValidatedParam] = []
    for name, value in values:
        spec = recipe.spec(name)
        if spec.kind == "relpath":
            resolved.append(resolve_relpath(value, spec, context))
        else:
            resolved.append(
                ValidatedParam(name=name, kind=spec.kind, value=value, operand=str(value), real_path=None)
            )
    return tuple(resolved)


def build_argv_for(
    recipe: Recipe,
    *,
    exe_path: str,
    resolved: Iterable[ValidatedParam],
) -> tuple[str, ...]:
    """把 `resolve_params` 的结果交给配方渲染成最终 argv。"""
    return recipe.build_argv(exe_path=exe_path, operands={item.name: item.operand for item in resolved})


def checked_recipe(recipe_id: object, recipes: Mapping[str, Recipe]) -> Recipe:
    """`recipe_id` 的类型/长度 + 精确命中（§2.2.1、§2.3.5 闸门第 5 步）。"""
    if type(recipe_id) is not str:
        raise RequestRejected("schema_invalid", "recipe_id 必须是字符串")
    if len(recipe_id) > RECIPE_ID_MAX_CHARS:
        raise RequestRejected("schema_invalid", f"recipe_id 超过 {RECIPE_ID_MAX_CHARS} 字符")
    recipe = recipes.get(recipe_id)
    if recipe is None:
        raise RequestRejected("unknown_recipe", f"未知配方 {recipe_id!r}")
    return recipe
