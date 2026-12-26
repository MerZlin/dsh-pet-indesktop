# -*- coding: utf-8 -*-
"""导入束 `manifest.json` 的**形状**校验（契约是 Rust 生成的 schema，产品侧只读它）。

**为什么要这一层。** 写束的是 `harness_migration.build`，收束的是 `pet-harness import`，
后者拿编译进二进制的 `contracts/import-bundle.schema.json` 校验清单、拒收码
`manifest_schema_invalid`；而 `harness_migration.verify` 过去只核对字节（记录摘要 / blob /
`bundleId`）。两侧的差在 2026-11 变成真缺陷：`layout.knownNotMigrated` /
`unknownEntries` 在 Python 侧写成对象、契约里是字符串数组 ⇒ `verify()` 全绿，用户点
「导入」才在 Rust 侧被拒。本模块把同一份契约搬到产品侧前置：`verify()` 先形状、再字节。

**契约只有一份，且是生成资产。**
`pet/assistant/harness_contracts/import-bundle.schema.json` 是 Harness 仓库
`contracts/import-bundle.schema.json` 的逐字节副本（那份由 `cargo run -p xtask --
generate` 从 `crates/pet-types/src/contracts/import_bundle.rs` 生成）。
`scripts/build_harness_bundle.py contracts --write` 负责复制并写指纹，`--check` 在三端构建
的 `stage` 里跑（源码树在时逐字节比对，不在时只验指纹自洽）。本模块因此**不手写字段表、
不抄第二份形状**：改形状只能改 Rust 声明再重新生成。

**方言子集，越界即失败。** 只实现契约实际用到的关键字（`SUPPORTED_KEYWORDS`），遇到别的
一律报 `schema_keyword_unsupported`，绝不静默忽略——「读不懂就当合规」正是本模块要消灭的
失效方式。`format` 只当注解：Rust 侧 `jsonschema::validator_for` 默认不校验 format，这里若
校验，就会出现「产品拒了、导入方本来会收」的反向分歧。

**问题串的形状**（进 `BundleVerification.problems`，用户能看见）：
`manifest_schema_invalid:<json-pointer>:<关键字>`，指针按 RFC 6901（`/` 表示根，
`/layout/knownNotMigrated/0` 表示数组元素，`/surprise` 表示多出来的成员）；契约本身不可用时
是 `schema_missing` / `schema_unreadable` / `schema_unparsable` /
`schema_keyword_unsupported` / `schema_type_unsupported` 一族——它们同样让 `ok=False`
（fail-closed：宁可挡住导入，也不拿一份读不懂的契约放行）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

#: 契约 id（与 Harness `contracts/schema-manifest.json` 的 `id` 同一个词）。
CONTRACT_ID = "import-bundle"
#: 生成资产目录：随 `pet/assistant/` 走（`--add-data` 的落点与这里逐字一致）。
ASSET_DIR = Path(__file__).resolve().parent / "harness_contracts"
SCHEMA_NAME = "import-bundle.schema.json"
PROVENANCE_NAME = "_provenance.json"
SCHEMA_PATH = ASSET_DIR / SCHEMA_NAME
PROVENANCE_PATH = ASSET_DIR / PROVENANCE_NAME

#: 问题串前缀：与 Rust 的拒收码同词，读日志的人不必在两套词表之间翻译。
PROBLEM_PREFIX = "manifest_schema_invalid"

#: 实现的关键字闭集。注解类（`$schema`/`$id`/`title`/`description`/`format`）不参与判定，
#: 其余逐个在 `_validate` 里实现。契约新增一个关键字时这里必须同步——否则
#: `schema_keyword_unsupported` 会把构建/导入一起挡住（刻意如此：静默忽略等于假绿）。
SUPPORTED_KEYWORDS = frozenset({
    "$schema", "$id", "title", "description", "format",
    "$defs", "$ref",
    "type", "const",
    "required", "properties", "additionalProperties",
    "items", "anyOf",
    "minLength", "maxLength", "pattern", "minimum",
})

#: 子 schema 挂在哪个关键字下面（走查与校验共用这一张表，避免两处各写一遍形状）。
_CHILD_OBJECT_KEYWORDS = ("properties", "$defs")
_CHILD_SINGLE_KEYWORDS = ("items", "additionalProperties")
_CHILD_LIST_KEYWORDS = ("anyOf",)


# ---------------------------------------------------------------- 公开入口
def problems(manifest, *, schema_path=None) -> tuple:
    """`manifest` 与契约不符时返回问题串；空元组 = 一致。

    契约本身不可用时返回 `schema_*` 一族问题（**不是**空元组）：调用方拿它当"不通过"，
    这份束就不该被导入。
    """
    schema, contract_problems = load(schema_path)
    if schema is None:
        return contract_problems
    found: list[str] = []
    try:
        _validate(manifest, schema, schema, "", found, ())
    except RecursionError:
        # 深到递归的实例同样 fail-closed：宁可挡住导入，也不拿半份校验结论放行。
        return ("schema_invalid:recursion",)
    # 去重 + 排序：同一处根因可能被多条路径摸到，问题清单要可复现、可断言。
    return tuple(sorted(dict.fromkeys(found)))


def load(schema_path=None) -> tuple:
    """读契约资产 → ``(schema | None, problems)``；不可用时不抛，交回问题串。"""
    path = Path(schema_path) if schema_path is not None else SCHEMA_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, (f"schema_missing:{path}",)
    except OSError:
        return None, (f"schema_unreadable:{path}",)
    try:
        schema = json.loads(text)
    except ValueError:
        return None, (f"schema_unparsable:{path}",)
    except RecursionError:
        # 契约自己深到 json 解不动：读不懂的契约一律不放行（顶层 schema 不可信）。
        return None, ("schema_invalid:recursion",)
    if not isinstance(schema, dict):
        return None, (f"schema_unparsable:{path}",)
    try:
        unsupported_found = _keywords(schema)
    except RecursionError:
        return None, ("schema_invalid:recursion",)
    unsupported = sorted(unsupported_found - SUPPORTED_KEYWORDS)
    if unsupported:
        return None, tuple(f"schema_keyword_unsupported:{name}" for name in unsupported)
    return schema, ()


# ---------------------------------------------------------------- 契约走查（关键字闭集）
def _keywords(node) -> set:
    """契约里出现的全部关键字（只看 schema 节点，不把属性名当关键字）。"""
    found: set = set()

    def walk(current) -> None:
        if not isinstance(current, dict):
            return
        for keyword, value in current.items():
            found.add(keyword)
            for child in _child_schemas(keyword, value):
                walk(child)

    walk(node)
    return found


def _child_schemas(keyword: str, value):
    if keyword in _CHILD_OBJECT_KEYWORDS and isinstance(value, dict):
        yield from value.values()
    elif keyword in _CHILD_SINGLE_KEYWORDS and isinstance(value, dict):
        yield value
    elif keyword in _CHILD_LIST_KEYWORDS and isinstance(value, list):
        yield from value


# ---------------------------------------------------------------- 校验
def _validate(value, schema, root, pointer: str, found: list, refs: tuple) -> None:
    if schema is True:
        return
    if schema is False or not isinstance(schema, dict):
        found.append(_problem(pointer, "false" if schema is False else "schema_node"))
        return

    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = _resolve(ref, root)
        if target is None:
            found.append(_problem(pointer, "ref"))
            return
        if ref in refs:
            found.append(_problem(pointer, "ref_cycle"))
            return
        # 2020-12 允许 `$ref` 有兄弟关键字（本契约只有 `description`），所以校验完目标后继续。
        _validate(value, target, root, pointer, found, refs + (ref,))

    declared = schema.get("type")
    if declared is not None and not _type_ok(value, declared, pointer, found):
        # 类型都不对就不再往下挑刺：一条根因胜过一串连带错误。
        return

    if "const" in schema and not _json_equal(value, schema["const"]):
        found.append(_problem(pointer, "const"))

    if isinstance(value, dict):
        _validate_object(value, schema, root, pointer, found, refs)
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _validate(item, schema["items"], root, _join(pointer, str(index)), found, refs)
    if isinstance(value, str):
        _validate_string(value, schema, pointer, found)
    if _is_number(value):
        minimum = _number_keyword(schema, "minimum", pointer, found)
        if minimum is not None and value < minimum:
            found.append(_problem(pointer, "minimum"))
    if "anyOf" in schema:
        _validate_any_of(value, schema["anyOf"], root, pointer, found, refs)


def _validate_object(value: dict, schema: dict, root, pointer: str, found: list,
                     refs: tuple) -> None:
    properties = schema.get("properties")
    if properties is not None and not isinstance(properties, dict):
        found.append(_problem(pointer, "schema_node"))
        properties = {}
    properties = properties or {}
    required = schema.get("required")
    if required is not None and not isinstance(required, list):
        found.append(_problem(pointer, "schema_node"))
        required = None
    for name in required or ():
        if name not in value:
            # 指针指向**缺的那个成员**：读日志的人一眼知道补什么。
            found.append(_problem(_join(pointer, str(name)), "required"))
    for name, subschema in properties.items():
        if name in value:
            _validate(value[name], subschema, root, _join(pointer, name), found, refs)
    extras = [name for name in value if name not in properties]
    if not extras:
        return
    additional = schema.get("additionalProperties", True)
    if additional is False:
        for name in extras:
            found.append(_problem(_join(pointer, name), "additionalProperties"))
    elif isinstance(additional, dict):
        for name in extras:
            _validate(value[name], additional, root, _join(pointer, name), found, refs)


def _validate_string(value: str, schema: dict, pointer: str, found: list) -> None:
    # JSON Schema 的长度按**码点**数，Python 的 len(str) 正好是它（不是字节数）。
    minimum = _number_keyword(schema, "minLength", pointer, found)
    if minimum is not None and len(value) < minimum:
        found.append(_problem(pointer, "minLength"))
    maximum = _number_keyword(schema, "maxLength", pointer, found)
    if maximum is not None and len(value) > maximum:
        found.append(_problem(pointer, "maxLength"))
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            compiled = re.compile(pattern)
        except re.error:
            found.append(_problem(pointer, "pattern_invalid"))
            return
        if compiled.search(value) is None:   # 契约里的 pattern 不带锚点语义，按 contains 判
            found.append(_problem(pointer, "pattern"))
    elif pattern is not None:
        found.append(_problem(pointer, "schema_node"))


def _number_keyword(schema: dict, keyword: str, pointer: str, found: list):
    """契约里的数值关键字；写坏了就记一条 `schema_node`（契约缺陷，不是实例问题）。"""
    raw = schema.get(keyword)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        found.append(_problem(pointer, "schema_node"))
        return None
    return raw


def _validate_any_of(value, branches, root, pointer: str, found: list, refs: tuple) -> None:
    if not isinstance(branches, list):
        found.append(_problem(pointer, "anyOf"))
        return
    for branch in branches:
        branch_problems: list = []
        _validate(value, branch, root, pointer, branch_problems, refs)
        if not branch_problems:
            return
    found.append(_problem(pointer, "anyOf"))


# ---------------------------------------------------------------- 类型与指针小工具
_TYPE_CHECKS = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    # JSON 里 true/false 不是整数：Python 的 bool 是 int 的子类，必须显式排除。
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}


def _type_ok(value, declared, pointer: str, found: list) -> bool:
    names = declared if isinstance(declared, list) else [declared]
    matched = False
    for name in names:
        check = _TYPE_CHECKS.get(name) if isinstance(name, str) else None
        if check is None:
            found.append(_problem(pointer, f"type_unsupported:{name}"))
            return False
        matched = matched or check(value)
    if not matched:
        found.append(_problem(pointer, "type"))
    return matched


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _json_equal(left, right) -> bool:
    """JSON 语义的相等：`true` 不等于 `1`，`{"a":1}` 与 `{"a":1}` 相等。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if _is_number(left) and _is_number(right):
        return left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(one, other) for one, other in zip(left, right))
    if type(left) is not type(right):
        return False
    return left == right


def _resolve(ref: str, root):
    """只解析文档内部的 `#/$defs/<name>`；别的形态（远程/相对）一律不认。"""
    if not ref.startswith("#/"):
        return None
    node = root
    for raw in ref[2:].split("/"):
        name = raw.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or name not in node:
            return None
        node = node[name]
    return node


def _join(pointer: str, token: str) -> str:
    escaped = str(token).replace("~", "~0").replace("/", "~1")
    return f"{pointer}/{escaped}"


def _problem(pointer: str, keyword: str) -> str:
    return f"{PROBLEM_PREFIX}:{pointer or '/'}:{keyword}"


__all__ = [
    "ASSET_DIR",
    "CONTRACT_ID",
    "PROBLEM_PREFIX",
    "PROVENANCE_NAME",
    "PROVENANCE_PATH",
    "SCHEMA_NAME",
    "SCHEMA_PATH",
    "SUPPORTED_KEYWORDS",
    "load",
    "problems",
]
