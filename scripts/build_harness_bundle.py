# -*- coding: utf-8 -*-
"""把 Rust ``pet-harness`` 真正打进产品包：构建、门禁、清单、许可、落点与产物校验。

**为什么需要这个文件（R6, 2026-11-11）**：``pet/harness_client/locate.py`` 会按
「打包形态 → 开发树 → PATH」的顺序找 ``pet-harness``。开发机上 ``target/release``
永远在，于是**没有随包的包**在开发机上也"能用"——直到用户在干净机器上打开助手。
本脚本把这件事变成构建期可判的：产物里必须有一份**带清单、带许可、只依赖系统库**
的可执行文件，并且它自己的 ``version`` 自述必须与清单一致。

四个出口（三端构建脚本都调它，参数不各写一份）：

* ``stage``：解析/构建 release 二进制 → 过二进制门 → 写暂存目录（二进制 + 清单 +
  许可 + 源清单）→ 给了 ``--app-dir`` 就落进产物并立刻校验。构建脚本用它，
  ``--add-data`` 的源目录就是它的 ``--staging``。**同时跑一遍生成契约资产的漂移门**（见下）。
* ``verify``：只校验**产物里**的那一份（落点 / 清单 / 哈希 / 自述 / 动态依赖 /
  隔离环境冒烟）。``-SkipBuild`` 复用旧 payload 时靠它兜住。
* ``gate``：只对一个二进制跑门禁（不落盘）。CI 与测试用。
* ``contracts``：生成契约资产（``contracts --write``）或只核对它（默认 ``--check``）。

**落点只有一份真相**：目标目录与清单/许可文件名从
``pet.harness_client.locate`` 取（产品侧定位接口），构建脚本不再写第二份字面量。

**生成的契约资产（2026-11-27 A12 尾）**：``pet/assistant/harness_migration.verify``
要按 ``contracts/import-bundle.schema.json`` 校验束清单，而那份 schema 的唯一真源在
Harness 仓库（``cargo run -p xtask -- generate`` 从
``crates/pet-types/src/contracts/import_bundle.rs`` 生成）。产品侧因此持有一份**逐字节
副本** ``pet/assistant/harness_contracts/import-bundle.schema.json`` + 指纹
``_provenance.json``（同一次生成的两个产物，路径从
``pet.assistant.import_bundle_schema`` 取）。``contracts --write`` 是唯一写入面；
``contracts --check``（``stage`` 每次都会跑）做三件事：指纹与资产自洽、Rust 生成物与
``contracts/schema-manifest.json`` 登记一致、两边逐字节相同。漂移就是构建失败——
一份过期契约会让产品侧放行导入方会拒的束（或反过来），那正是不该随包发的东西。

**源清单（2026-11-29，B2 改判）**：随包的第五份文件是
``pet-harness.source-manifest.json``（``scripts/source_manifest.py`` 生成）——逐文件
相对路径 + sha256、树摘要 ``treeSha256``、``Cargo.lock`` 摘要与工具链版本。这棵源码树
没有可用 git 提交，所以清单**不声称提交，也不声称工作树干净**；``source`` 只记源清单的
落点与树摘要，版本清单不再抄一份 Cargo.lock/rustc（一处真相）。``verify`` 在产物侧
核对三件事：源清单带着、自洽（树摘要＝自算）、与版本清单指着同一棵树。

**「不依赖系统 Rust/Cargo」是被证明的，不是被假设的**：``verify`` 会把 PATH 里
所有含 ``cargo``/``rustc`` 的目录剔掉、删掉 ``CARGO_HOME``/``RUSTUP_HOME`` 等变量，
再用这个环境跑 ``version`` 与 ``doctor``；同时静态检查二进制导入表里没有任何
非系统库（Windows 上特别拒绝 ``VCRUNTIME*``/``MSVCP*``/``UCRT``/``api-ms-win-crt-*``，
即动态 CRT——本脚本用 ``+crt-static`` 构建，产物只认 ``kernel32`` 一类的系统 DLL）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pet.assistant import import_bundle_schema as bundle_schema  # noqa: E402 —— 契约资产落点
from pet.harness_client import locate as locate_mod  # noqa: E402 —— 落点接口的唯一真相源
from scripts import source_manifest  # noqa: E402 —— 源清单的唯一实现

BINARY_NAME = locate_mod.binary_name()
PACKAGE_BIN_DIR = locate_mod.PACKAGE_BIN_DIR
MANIFEST_NAME = locate_mod.MANIFEST_NAME
NOTICE_NAME = locate_mod.NOTICE_NAME
LICENSES_NAME = locate_mod.LICENSES_NAME
VERIFY_NAME = locate_mod.VERIFY_RECEIPT_NAME
SOURCE_MANIFEST_NAME = locate_mod.SOURCE_MANIFEST_NAME
MANIFEST_SCHEMA_VERSION = 1

#: 生成契约资产（产品侧那份）与它在 Harness 仓库里的真源。
CONTRACT_SCHEMA = bundle_schema.SCHEMA_PATH
CONTRACT_PROVENANCE = bundle_schema.PROVENANCE_PATH
CONTRACT_SOURCE = Path("contracts") / bundle_schema.SCHEMA_NAME
CONTRACT_MANIFEST = Path("contracts") / "schema-manifest.json"

#: 打包用构建目录（与开发构建分开：``+crt-static`` 的 RUSTFLAGS 会让开发机的
#: 增量缓存来回失效，两个目标目录互不干扰）。
PACKAGE_TARGET_SUBDIR = Path("target") / "package"

#: 本仓库的 harness 工作树默认位置（与 ``locate.dev_candidates`` 的搜索形状一致，
#: 只是这里在**构建期**用它当源码根；CI/别的机器用 ``PET_HARNESS_SOURCE`` 覆盖）。
HARNESS_SEARCH = (
    Path("dsh-pet-4.5") / "worktrees" / "harness-4.5",
    Path("harness-4.5"),
    Path("harness"),
    Path("dsh-pet-harness"),
)

#: Windows 允许的导入库：只有系统 DLL 与 API set 转发。
WINDOWS_SYSTEM_IMPORTS = frozenset(
    """
    kernel32 advapi32 user32 shell32 ole32 oleaut32 ws2_32 wsock32 ntdll bcrypt
    bcryptprimitives crypt32 secur32 userenv iphlpapi psapi dbghelp powrprof
    normaliz version shlwapi comctl32 comdlg32 gdi32 winmm setupapi cfgmgr32
    mpr netapi32 rpcrt4 shcore ucrtbase
    """.split()
)

#: 本脚本**拒绝**的动态 CRT（``+crt-static`` 构建的产物一个都不该有）。命中即失败：
#: 用户机器上不一定装了 VC++ 运行库，``_internal/bin/`` 也不是 DLL 搜索目录。
WINDOWS_REJECTED_IMPORTS = re.compile(r"^(vcruntime\d+|msvcp\d+|concrt\d+|ucrtbase|api-ms-win-crt-)", re.I)

#: Linux 允许的动态依赖（glibc 家族 + 动态装载器；Rust 静态链接其余全部）。
LINUX_ALLOWED_PREFIXES = (
    "libc.so", "libm.so", "libdl.so", "librt.so", "libpthread.so", "libgcc_s.so",
    "ld-linux", "libresolv.so", "libutil.so",
)

#: macOS 允许的动态依赖（系统库）。
MACOS_ALLOWED_PREFIXES = (
    "/usr/lib/libSystem", "/usr/lib/libc++", "/usr/lib/libobjc", "/usr/lib/libresolv",
    "/usr/lib/libiconv",
)


class GateFailure(RuntimeError):
    """门禁失败：构建必须中止，不产出一个"看起来有"的包。"""


# ---------------------------------------------------------------- 小工具


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(command: list[str], *, env: dict | None = None, cwd: Path | None = None,
        timeout: int = 1800, expect: int | None = 0, capture: bool = True) -> subprocess.CompletedProcess:
    """跑一个子进程；``expect`` 为 None 时不判退出码（调用方自己判）。"""
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as error:
        raise GateFailure(f"命令不存在：{command[0]}（{error}）") from error
    except subprocess.TimeoutExpired as error:
        raise GateFailure(f"命令超时 {timeout}s：{' '.join(command)}") from error
    if expect is not None and result.returncode != expect:
        detail = (result.stderr or result.stdout or "").strip()
        raise GateFailure(f"命令失败（退出码 {result.returncode}）：{' '.join(command)}\n{detail}")
    return result


def which_without_rust(path_value: str) -> tuple[str, list[str]]:
    """把 PATH 里含 ``cargo``/``rustc`` 的目录剔掉，返回 (新 PATH, 剔掉的目录)。"""
    keep: list[str] = []
    removed: list[str] = []
    rust_tools = ("cargo", "cargo.exe", "rustc", "rustc.exe", "rustup", "rustup.exe")
    for entry in path_value.split(os.pathsep):
        if not entry:
            continue
        if any((Path(entry) / tool).is_file() for tool in rust_tools):
            removed.append(entry)
            continue
        keep.append(entry)
    return os.pathsep.join(keep), removed


def isolated_env() -> tuple[dict, dict]:
    """构造"没有 Rust 工具链"的环境，返回 (env, 证据)。"""
    env = {
        key: os.environ[key]
        for key in ("SystemRoot", "SystemDrive", "windir", "TEMP", "TMP", "TMPDIR",
                    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOME", "LANG", "LC_ALL",
                    "PATHEXT", "NUMBER_OF_PROCESSORS", "COMSPEC", "PWD")
        if key in os.environ
    }
    scrubbed_path, removed = which_without_rust(os.environ.get("PATH", ""))
    env["PATH"] = scrubbed_path
    dropped = sorted(
        key for key in os.environ
        if re.match(r"^(CARGO|RUST|RUSTUP|RUSTFLAGS|CARGO_HOME|CARGO_TARGET_DIR)", key)
    )
    evidence = {
        "pathEntriesRemoved": removed,
        "variablesDropped": dropped,
        "pathKeptEntries": len([item for item in scrubbed_path.split(os.pathsep) if item]),
    }
    return env, evidence


# ---------------------------------------------------------------- 动态依赖门


def pe_imports(path: Path) -> list[str]:
    """纯 stdlib 读 PE 导入表（DLL 名列表，去重排序）。"""
    data = path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise GateFailure(f"{path.name} 不是 PE 文件（缺 MZ 头）")
    pe_offset = int.from_bytes(data[0x3C:0x40], "little")
    if data[pe_offset:pe_offset + 4] != b"PE\0\0":
        raise GateFailure(f"{path.name} 缺 PE 签名")
    coff = pe_offset + 4
    number_of_sections = int.from_bytes(data[coff + 2:coff + 4], "little")
    size_of_optional_header = int.from_bytes(data[coff + 16:coff + 18], "little")
    optional = coff + 20
    magic = int.from_bytes(data[optional:optional + 2], "little")
    directories = optional + (0x60 if magic == 0x10B else 0x70)
    import_rva = int.from_bytes(data[directories + 8:directories + 12], "little")
    sections_at = optional + size_of_optional_header
    sections = []
    for index in range(number_of_sections):
        raw = sections_at + index * 40
        virtual_size = int.from_bytes(data[raw + 8:raw + 12], "little")
        virtual_address = int.from_bytes(data[raw + 12:raw + 16], "little")
        raw_size = int.from_bytes(data[raw + 16:raw + 20], "little")
        raw_pointer = int.from_bytes(data[raw + 20:raw + 24], "little")
        sections.append((virtual_address, max(virtual_size, raw_size), raw_pointer))

    def to_offset(rva: int) -> int | None:
        if rva == 0:
            return None
        for virtual_address, size, raw_pointer in sections:
            if virtual_address <= rva < virtual_address + size:
                return rva - virtual_address + raw_pointer
        return None

    names: set[str] = set()
    descriptor = to_offset(import_rva)
    if descriptor is None:
        return []
    while True:
        raw = descriptor
        if raw + 20 > len(data):
            break
        name_rva = int.from_bytes(data[raw + 12:raw + 16], "little")
        if name_rva == 0:
            break
        name_offset = to_offset(name_rva)
        if name_offset is None:
            break
        end = data.index(b"\0", name_offset)
        names.add(data[name_offset:end].decode("ascii", "replace"))
        descriptor += 20
    return sorted(names)


def elf_needed(path: Path) -> list[str]:
    """ELF 的 DT_NEEDED（优先 readelf，缺失时用纯 stdlib 解析）。"""
    readelf = shutil.which("readelf")
    if readelf:
        result = run([readelf, "-d", str(path)], expect=None)
        return sorted(set(re.findall(r"\(NEEDED\)\s+Shared library: \[(.+?)\]", result.stdout)))
    data = path.read_bytes()
    if data[:4] != b"\x7fELF":
        raise GateFailure(f"{path.name} 不是 ELF 文件")
    is64 = data[4] == 2
    little = data[5] == 1
    order = "little" if little else "big"

    def u32(offset: int) -> int:
        return int.from_bytes(data[offset:offset + 4], order)

    def u64(offset: int) -> int:
        return int.from_bytes(data[offset:offset + 8], order)

    if is64:
        shoff, shentsize, shnum = u64(0x28), int.from_bytes(data[0x3A:0x3C], order), int.from_bytes(data[0x3C:0x3E], order)
    else:
        shoff, shentsize, shnum = u32(0x20), int.from_bytes(data[0x2E:0x30], order), int.from_bytes(data[0x30:0x32], order)
    dynamic = None
    sections = []
    for index in range(shnum):
        raw = shoff + index * shentsize
        s_type = u32(raw + 4)
        s_offset = u64(raw + 24) if is64 else u32(raw + 16)
        s_size = u64(raw + 32) if is64 else u32(raw + 20)
        s_link = u32(raw + 40) if is64 else u32(raw + 24)
        sections.append((s_offset, s_size, s_link))
        if s_type == 6:  # SHT_DYNAMIC
            dynamic = (s_offset, s_size, s_link)
    if dynamic is None:
        return []
    offset, size, strtab_index = dynamic
    strtab_offset = sections[strtab_index][0]
    entry_size = 16 if is64 else 8
    names: set[str] = set()
    for position in range(offset, offset + size, entry_size):
        tag = u64(position) if is64 else u32(position)
        value = u64(position + 8) if is64 else u32(position + 4)
        if tag == 0:
            break
        if tag == 1:  # DT_NEEDED
            end = data.index(b"\0", strtab_offset + value)
            names.add(data[strtab_offset + value:end].decode("utf-8", "replace"))
    return sorted(names)


def macho_dylibs(path: Path) -> list[str]:
    """Mach-O 的 LC_LOAD_DYLIB 列表（需要 otool；没有就明确失败，不猜）。"""
    otool = shutil.which("otool")
    if not otool:
        raise GateFailure("macOS 门禁需要 otool（Xcode Command Line Tools）：未安装，拒绝假装通过")
    result = run([otool, "-L", str(path)], expect=None)
    if result.returncode != 0:
        raise GateFailure(f"otool -L 失败：{result.stderr.strip()}")
    lines = [line.strip() for line in result.stdout.splitlines()[1:] if line.strip()]
    return sorted({line.split(" (")[0] for line in lines})


def dynamic_imports(path: Path) -> list[str]:
    """按当前平台读二进制的动态依赖。"""
    if sys.platform.startswith("win"):
        return pe_imports(path)
    if sys.platform == "darwin":
        return macho_dylibs(path)
    return elf_needed(path)


def dynamic_gate(path: Path) -> dict:
    """动态依赖门：只允许系统库；Windows 上额外拒绝动态 CRT。"""
    imports = dynamic_imports(path)
    violations: list[str] = []
    if sys.platform.startswith("win"):
        for name in imports:
            lowered = name.lower()
            stem = lowered[:-4] if lowered.endswith(".dll") else lowered
            if WINDOWS_REJECTED_IMPORTS.match(stem):
                violations.append(
                    f"{name}：动态 CRT（本产物按 +crt-static 构建，出现它说明构建参数丢了，"
                    "用户机器上未必有 VC++ 运行库）"
                )
                continue
            if stem in WINDOWS_SYSTEM_IMPORTS:
                continue
            if stem.startswith("api-ms-win-"):
                continue
            violations.append(f"{name}：不是 Windows 系统 DLL，必须随包分发或改成静态链接")
    elif sys.platform == "darwin":
        for name in imports:
            if name.startswith(MACOS_ALLOWED_PREFIXES):
                continue
            violations.append(f"{name}：不是 macOS 系统库")
    else:
        for name in imports:
            if name.startswith(LINUX_ALLOWED_PREFIXES) or "/" in name:
                continue
            violations.append(f"{name}：不是 glibc 家族库")
    if violations:
        raise GateFailure(
            "动态依赖门失败（产物依赖了不该依赖的东西）：\n  " + "\n  ".join(violations)
        )
    # Windows 的影子检查：导入表本身就证明"没有 Rust/Cargo 运行时"。
    for name in imports:
        lowered = name.lower()
        if any(token in lowered for token in ("rustc", "cargo", "libstd", "rust_")):
            raise GateFailure(f"导入表里出现 Rust 工具链/DLL：{name}")
    return {"imports": imports, "gate": f"{sys.platform}-system-only", "crtStatic": sys.platform.startswith("win")}


# ---------------------------------------------------------------- 二进制自述门


def binary_self_report(binary: Path, *, env: dict | None = None) -> dict:
    """跑 ``pet-harness version``，解析 JSON 自述（name/version/target）。"""
    result = run([str(binary), "version"], env=env, timeout=120)
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise GateFailure(
            f"pet-harness version 的输出不是 JSON（{error}）：{result.stdout[:400]!r}"
        ) from error
    for field in ("name", "version", "target"):
        if not isinstance(report.get(field), str) or not report[field]:
            raise GateFailure(f"pet-harness version 缺字段 {field}：{report}")
    return report


def binary_doctor_smoke(binary: Path, *, env: dict | None = None, label: str = "doctor") -> dict:
    """在隔离数据根里跑一次 ``doctor``（开库 + 恢复检查），返回 JSON。"""
    root = Path(tempfile.mkdtemp(prefix="pet-harness-gate-")) / "store"
    workspace = root.parent / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    try:
        result = run(
            [str(binary), "doctor", "--root", str(root), "--workspace", str(workspace)],
            env=env,
            timeout=180,
            expect=None,
        )
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise GateFailure(
                f"{label} 的输出不是 JSON（退出码 {result.returncode}）：{result.stdout[:400]!r}"
                f"{(' stderr=' + result.stderr[:400]) if result.stderr else ''}"
            ) from error
        if result.returncode != 0 or report.get("ok") is not True:
            raise GateFailure(f"{label} 未通过（退出码 {result.returncode}）：{report}")
        return report
    finally:
        shutil.rmtree(root.parent, ignore_errors=True)


def gate_binary(binary: Path, *, manifest: dict | None = None) -> dict:
    """对一个二进制跑全部门禁，返回证据字典。"""
    if not binary.is_file():
        raise GateFailure(f"二进制不存在：{binary}")
    if binary.stat().st_size < 1024 * 1024:
        raise GateFailure(f"{binary} 只有 {binary.stat().st_size} 字节：不是 release 产物")
    if sys.platform != "win" and not os.access(binary, os.X_OK):
        raise GateFailure(f"{binary} 没有执行位")
    dynamic = dynamic_gate(binary)
    env, isolated = isolated_env()
    self_report = binary_self_report(binary, env=env)
    if manifest is not None:
        if manifest.get("version") != self_report["version"]:
            raise GateFailure(
                f"版本不一致：清单写 {manifest.get('version')!r}，二进制自述 "
                f"{self_report['version']!r}——多半是复用了旧的 target 产物，重新构建"
            )
        if manifest.get("target") != self_report["target"]:
            raise GateFailure(
                f"目标平台不一致：清单 {manifest.get('target')!r}，二进制 {self_report['target']!r}"
            )
    doctor = binary_doctor_smoke(binary, env=env, label="隔离环境 doctor")
    if doctor.get("harnessVersion") != self_report["version"]:
        raise GateFailure(f"doctor 自述版本 {doctor.get('harnessVersion')!r} 与 version 不一致")
    return {
        "binary": str(binary),
        "sha256": sha256_file(binary),
        "size": binary.stat().st_size,
        "selfReport": self_report,
        "dynamicImports": dynamic["imports"],
        "dynamicGate": dynamic["gate"],
        "crtStatic": dynamic["crtStatic"],
        "isolatedEnvironment": isolated,
        "doctor": {
            "ok": doctor.get("ok"),
            "harnessVersion": doctor.get("harnessVersion"),
            "target": doctor.get("target"),
            "journalMode": doctor.get("journalMode"),
            "quickCheck": doctor.get("quickCheck"),
        },
    }


# ---------------------------------------------------------------- 源码与构建


def resolve_harness_root(explicit: str | None) -> Path:
    """定位 harness 源码工作树：``--harness-root`` > ``PET_HARNESS_SOURCE`` > 祖先搜索。"""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_value = str(os.environ.get("PET_HARNESS_SOURCE") or "").strip()
    if env_value:
        candidates.append(Path(env_value))
    for ancestor in [ROOT, *ROOT.parents]:
        for relative in HARNESS_SEARCH:
            candidates.append(ancestor / relative)
    for candidate in candidates:
        if (candidate / "Cargo.toml").is_file() and (candidate / "crates" / "pet-harness").is_dir():
            return candidate.resolve()
    searched = "\n  ".join(str(item) for item in candidates)
    raise GateFailure(
        "找不到 harness 源码工作树（需要 Cargo.toml + crates/pet-harness）：\n  "
        f"{searched}\n用 --harness-root 或 PET_HARNESS_SOURCE 指定"
    )


# ---------------------------------------------------------------- 生成契约资产


def contract_manifest_entry(harness_root: Path) -> dict:
    """Harness 仓库 ``contracts/schema-manifest.json`` 里本契约那一条（生成器的自述）。"""
    path = Path(harness_root) / CONTRACT_MANIFEST
    if not path.is_file():
        raise GateFailure(
            f"harness 仓库里没有 {path}——契约生成链（`cargo run -p xtask -- generate`）没跑过？")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GateFailure(f"{path} 读不懂：{error}") from error
    for entry in manifest.get("contracts") or ():
        if isinstance(entry, dict) and entry.get("id") == bundle_schema.CONTRACT_ID:
            return entry
    raise GateFailure(
        f"{path} 里没有 id={bundle_schema.CONTRACT_ID!r} 的条目：契约还没进生成链")


def read_contract_provenance() -> dict:
    """产品侧资产的指纹；缺失/读不懂/不是对象都当场失败（指纹是漂移门的一半）。"""
    path = CONTRACT_PROVENANCE
    if not path.is_file():
        raise GateFailure(f"生成契约资产缺指纹：{path}（跑 contracts --write）")
    try:
        provenance = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GateFailure(f"{path} 读不懂：{error}") from error
    if not isinstance(provenance, dict):
        raise GateFailure(f"{path} 不是 JSON 对象")
    return provenance


def contract_asset_facts(harness_root: Path | None) -> dict:
    """核对生成契约资产：指纹自洽 +（源码树在时）与 Rust 生成物逐字节相同。

    ``harness_root`` 为 ``None`` 时只做前半段（``-SkipBuild`` 复用旧 payload 的场合没有
    源码树），事实里 ``drift`` 记 ``unverified``——不假装验过。
    """
    if not CONTRACT_SCHEMA.is_file():
        raise GateFailure(
            f"产品里没有生成契约资产：{CONTRACT_SCHEMA}（跑 contracts --write）——"
            "缺了它，迁移束的形状就只剩导入方那一份检查")
    data = CONTRACT_SCHEMA.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    provenance = read_contract_provenance()
    if provenance.get("sha256") != actual:
        raise GateFailure(
            f"{CONTRACT_SCHEMA} 与指纹不符（手改过？）：指纹 {provenance.get('sha256')}，"
            f"实际 {actual}——改形状只能改 Rust 声明再 contracts --write")
    facts = {
        "contractId": bundle_schema.CONTRACT_ID,
        "asset": str(CONTRACT_SCHEMA),
        "sha256": actual,
        "sourceFile": provenance.get("sourceFile"),
        "drift": "unverified",
    }
    if harness_root is None:
        return facts
    entry = contract_manifest_entry(harness_root)
    source = Path(harness_root) / CONTRACT_SOURCE
    if not source.is_file():
        raise GateFailure(f"harness 仓库里没有 {source}：契约生成链没跑过？")
    source_bytes = source.read_bytes()
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    if entry.get("schemaSha256") != source_sha:
        raise GateFailure(
            f"{source} 与 {CONTRACT_MANIFEST} 登记的不一致：登记 {entry.get('schemaSha256')}，"
            f"实物 {source_sha}——生成物与声明不同步（重跑 xtask generate）")
    if source_bytes != data:
        raise GateFailure(
            f"产品侧生成契约资产与 Rust 契约不一致：{CONTRACT_SCHEMA} != {source}。"
            "契约变了而产品副本没跟上（跑 contracts --write 并提交那份 diff）")
    if provenance.get("canonicalSha256") != entry.get("canonicalSha256"):
        raise GateFailure(
            f"{CONTRACT_PROVENANCE} 的 canonicalSha256 与 {CONTRACT_MANIFEST} 登记的不一致")
    facts["drift"] = "identical"
    facts["source"] = str(source)
    return facts


def write_contract_asset(harness_root: Path) -> dict:
    """把 Rust 生成物逐字节复制成产品资产，并重写指纹（唯一允许的写入面）。"""
    entry = contract_manifest_entry(harness_root)
    source = Path(harness_root) / CONTRACT_SOURCE
    if not source.is_file():
        raise GateFailure(f"harness 仓库里没有 {source}：先跑 `cargo run -p xtask -- generate`")
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if entry.get("schemaSha256") != digest:
        raise GateFailure(
            f"{source} 与 {CONTRACT_MANIFEST} 登记的不一致：登记 {entry.get('schemaSha256')}，"
            f"实物 {digest}——拒绝把一份未登记的生成物搬进产品（重跑 xtask generate）")
    CONTRACT_SCHEMA.parent.mkdir(parents=True, exist_ok=True)
    CONTRACT_SCHEMA.write_bytes(data)
    provenance = {
        "contractId": bundle_schema.CONTRACT_ID,
        "schemaFile": bundle_schema.SCHEMA_NAME,
        "sourceFile": entry.get("sourceFile"),
        "generator": "cargo run -p xtask -- generate",
        "canonicalSha256": entry.get("canonicalSha256"),
        "schemaSha256": entry.get("schemaSha256"),
        "sha256": digest,
        "syncedBy": "scripts/build_harness_bundle.py contracts --write",
    }
    CONTRACT_PROVENANCE.write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "contractId": bundle_schema.CONTRACT_ID,
        "asset": str(CONTRACT_SCHEMA),
        "sha256": digest,
        "written": True,
    }


def check_contract_asset(harness_root: Path | None) -> dict:
    """``stage`` 里的漂移门：核对失败即构建失败（``GateFailure``）。"""
    facts = contract_asset_facts(harness_root)
    note = ("逐字节与 Rust 契约相同" if facts["drift"] == "identical"
            else "源码树不在，只验了指纹自洽（漂移未核实）")
    print(f"[harness] 契约资产 {bundle_schema.CONTRACT_ID}: {note} "
          f"sha256={str(facts['sha256'])[:16]}…", file=sys.stderr)
    return facts


def package_rust_flags() -> str:
    """打包构建的 RUSTFLAGS：Windows 上静态 CRT（去掉 VCRUNTIME/UCRT 依赖）。"""
    existing = str(os.environ.get("RUSTFLAGS") or "").strip()
    if not sys.platform.startswith("win"):
        return existing
    if "-crt-static" in existing:
        raise GateFailure(f"RUSTFLAGS 已经显式关掉/改过 crt-static，拒绝在这个配置下打包：{existing!r}")
    flags = f"{existing} -C target-feature=+crt-static".strip()
    return flags


def cargo_build(harness_root: Path) -> tuple[Path, list[dict]]:
    """``cargo build --release --locked -p pet-harness``，返回 (二进制, 编译包清单)。"""
    target_dir = harness_root / PACKAGE_TARGET_SUBDIR
    env = os.environ.copy()
    env["RUSTFLAGS"] = package_rust_flags()
    env["CARGO_TARGET_DIR"] = str(target_dir)
    cargo = os.environ.get("CARGO") or "cargo"
    command = [
        cargo, "build", "--release", "--locked", "-p", "pet-harness",
        "--bin", "pet-harness", "--message-format", "json-render-diagnostics",
    ]
    print(f"[harness] {' '.join(command)}", file=sys.stderr)
    print(f"[harness] RUSTFLAGS={env['RUSTFLAGS']!r} CARGO_TARGET_DIR={env['CARGO_TARGET_DIR']}", file=sys.stderr)
    started = time.time()
    result = subprocess.run(
        command,
        cwd=str(harness_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise GateFailure(f"cargo build 失败（退出码 {result.returncode}）")
    print(f"[harness] cargo build 完成：{time.time() - started:.1f}s", file=sys.stderr)
    artifacts = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    binary = target_dir / "release" / BINARY_NAME
    if not binary.is_file():
        raise GateFailure(f"cargo 说成功了，但 {binary} 不存在")
    return binary, artifacts


def split_package_id(package_id: str) -> tuple[str, str, str]:
    """把 cargo 的 package_id 拆成 (名字, 版本, 来源)。

    两种格式都认：``registry+https://…/index#serde@1.0.229``（当前）与
    ``path+file:///D:/…/crates/pet-kernel#0.1.0``（本仓库成员）；更老的
    ``serde 1.0.229 (registry+…)`` 也兜住。
    """
    base, _, spec = package_id.partition("#")
    if not spec:
        parts = package_id.split(" ")
        if len(parts) >= 2:
            return parts[0], parts[1], parts[2].strip("()") if len(parts) > 2 else ""
        return package_id, "", base
    if "@" in spec:
        name, version = spec.rsplit("@", 1)
        return name, version, base
    stem = base.split("+", 1)[-1] if "+" in base else base
    return Path(stem.replace("file:///", "")).name, spec, base


def linked_packages(artifacts: list[dict], harness_root: Path) -> tuple[list[dict], list[dict]]:
    """从 cargo 的 JSON 构建记录里取出参与链接的包，分 (本仓库, 第三方)。

    排除 ``custom-build``（build script 自身不进二进制）——许可与清单只记真正被
    链接进去的东西。
    """
    own: dict[str, dict] = {}
    third: dict[str, dict] = {}
    root = str(harness_root).replace("\\", "/").lower()
    for entry in artifacts:
        if entry.get("reason") != "compiler-artifact":
            continue
        target = entry.get("target") or {}
        if "custom-build" in (target.get("kind") or []):
            continue
        package_id = str(entry.get("package_id") or "")
        if not package_id:
            continue
        name, version, source = split_package_id(package_id)
        if not name:
            continue
        record = {"name": name, "version": version, "source": source}
        is_own = (
            source.startswith("path+")
            or source == ""
            or root in source.replace("\\", "/").lower()
        )
        bucket = own if is_own else third
        bucket.setdefault(f"{name}@{version}", record)
    return (
        sorted(own.values(), key=lambda item: (item["name"], item["version"])),
        sorted(third.values(), key=lambda item: (item["name"], item["version"])),
    )



def registry_source_dir(package: dict) -> Path | None:
    """在 cargo 的本地 registry 缓存里找这个包的源码目录（用于读许可）。"""
    cargo_home = Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo"))
    registry = cargo_home / "registry" / "src"
    if not registry.is_dir():
        return None
    needle = f"{package['name']}-{package['version']}"
    for index in registry.iterdir():
        candidate = index / needle
        if candidate.is_dir():
            return candidate
    return None


LICENSE_FIELD = re.compile(r'^\s*license\s*=\s*"([^"]*)"', re.M)
LICENSE_FILE_FIELD = re.compile(r'^\s*license-file\s*=\s*"([^"]*)"', re.M)


def package_license(package: dict) -> dict:
    """读包的 ``license`` 字段与许可文本（拿不到就如实标 missing，不编造）。"""
    source_dir = registry_source_dir(package)
    record = {
        "name": package["name"],
        "version": package["version"],
        "license": "UNKNOWN",
        "texts": [],
    }
    if source_dir is None:
        record["note"] = "本地 registry 缓存里没有该包的源码目录，许可文本未取到"
        return record
    manifest_text = ""
    for candidate in ("Cargo.toml", "Cargo.toml.orig"):
        path = source_dir / candidate
        if path.is_file():
            manifest_text = path.read_text(encoding="utf-8", errors="replace")
            break
    match = LICENSE_FIELD.search(manifest_text)
    if match:
        record["license"] = match.group(1)
    license_file = LICENSE_FILE_FIELD.search(manifest_text)
    patterns = ["LICENSE*", "LICENCE*", "COPYING*", "NOTICE*", "UNLICENSE*"]
    texts: list[str] = []
    if license_file:
        explicit = source_dir / license_file.group(1)
        if explicit.is_file():
            texts.append(explicit.read_text(encoding="utf-8", errors="replace"))
    for pattern in patterns:
        for path in sorted(source_dir.glob(pattern)):
            if not path.is_file() or path.stat().st_size < 20:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if text not in texts:
                texts.append(text)
    record["texts"] = texts
    if record["license"] == "UNKNOWN" and not texts:
        record["note"] = "既没有 license 字段也没有许可文件"
    return record


def build_notices(harness_root: Path, own: list[dict], third_party: list[dict]) -> tuple[str, str, dict]:
    """生成 NOTICE 与许可全文，返回 (notice 文本, 许可文本, 汇总)。

    本仓库自己的 crate 按产品 ``LICENSE``（MIT）分发，不计入第三方表；第三方 crate
    必须**每个都有许可声明**，否则构建失败（无法随包分发许可的产物不许出包）。
    """
    records = [package_license(package) for package in third_party]
    missing_text = [f"{item['name']}@{item['version']}" for item in records if not item["texts"]]
    unknown = [f"{item['name']}@{item['version']}" for item in records if item["license"] == "UNKNOWN"]
    if unknown:
        raise GateFailure(
            "许可门失败：以下链接进产物的 crate 没有许可声明，无法随包分发许可：\n  "
            + "\n  ".join(unknown)
        )
    license_ids: dict[str, list[str]] = {}
    for item in records:
        license_ids.setdefault(item["license"], []).append(f"{item['name']} {item['version']}")
    lines = [
        "# Third-party notices — bundled Rust harness (`pet-harness`)",
        "",
        "This file is generated at package time by `scripts/build_harness_bundle.py` from the",
        "cargo build transcript of the release binary that ships in this directory. It lists",
        "every crate that the release build compiled (build-time helper crates are included",
        "conservatively, so the list can only be wider than the linked set, never narrower),",
        "with its license expression; the license texts travel in `" + LICENSES_NAME + "`",
        "next to this file.",
        "",
        f"- Executable: `{PACKAGE_BIN_DIR}/{BINARY_NAME}`",
        f"- Workspace: `{harness_root.name}` (unversioned worktree unless `source.commit` is set)",
        f"- Compiled crates: {len(records)}",
        "- SQLite: `rusqlite` is built with the `bundled` feature, so the SQLite amalgamation",
        "  is compiled into the binary. SQLite is in the public domain; see",
        "  https://sqlite.org/copyright.html",
        "",
        "## License expressions in use",
        "",
        "| license | crates |",
        "| --- | --- |",
    ]
    for license_id in sorted(license_ids):
        crates = ", ".join(sorted(license_ids[license_id]))
        lines.append(f"| {license_id} | {crates} |")
    lines += ["", "## Crates", "", "| crate | version | license |", "| --- | --- | --- |"]
    for item in sorted(records, key=lambda entry: entry["name"]):
        lines.append(f"| {item['name']} | {item['version']} | {item['license']} |")
    lines += [
        "",
        "Our own crates (workspace members compiled into the executable) are distributed under",
        "the project LICENSE (MIT) that ships as ``LICENSE`` in the bundle's data root:",
        "",
    ]
    lines += [f"- {item['name']} {item['version']}" for item in own] or ["- (none)"]
    if missing_text:
        lines += [
            "",
            "## License texts not shipped by the crate archive",
            "",
            "The following crates declare a license but ship no license file in their archive;",
            "their license texts are the standard texts for the expression in the table above:",
            "",
        ]
        lines += [f"- {name}" for name in sorted(missing_text)]
    notice = "\n".join(lines) + "\n"

    text_blocks: list[str] = [
        "THIRD-PARTY LICENSE TEXTS — bundled Rust harness (pet-harness)",
        "=" * 72,
        "Generated at package time from the crates compiled for the shipped executable.",
        "",
    ]
    seen: dict[str, str] = {}
    for item in sorted(records, key=lambda entry: entry["name"]):
        for text in item["texts"]:
            digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            if digest in seen:
                continue
            seen[digest] = item["name"]
            text_blocks.append("-" * 72)
            text_blocks.append(f"crate: {item['name']} {item['version']} ({item['license']})")
            text_blocks.append("-" * 72)
            text_blocks.append(text.rstrip())
            text_blocks.append("")
    summary = {
        "crates": len(records),
        "ownCrates": len(own),
        "ownLicense": "MIT (product LICENSE)",
        "licenseExpressions": sorted(license_ids),
        "byCrate": {item["name"]: item["license"] for item in records},
        "distinctLicenseTexts": len(seen),
        "textsMissingFor": sorted(missing_text),
    }
    return notice, "\n".join(text_blocks) + "\n", summary


def write_source_manifest(harness_root: Path, staging: Path) -> dict:
    """把 harness 源码树的源清单写进暂存目录，返回清单字典。

    落点与版本清单/许可同一目录（``PACKAGE_BIN_DIR``），文件名来自 ``locate``——构建
    脚本不写第二份。写完立刻按磁盘上那一份重算（``verify``），落盘无损才算数。
    """
    destination = staging / SOURCE_MANIFEST_NAME
    try:
        return source_manifest.write_manifest(harness_root, destination,
                                              name="pet-harness", verify=True)
    except source_manifest.SourceManifestError as error:
        raise GateFailure(f"源清单生成失败：{error}") from error


def source_facts(harness_root: Path, source_document: dict) -> dict:
    """源码侧事实：源清单的落点与树摘要（逐文件 sha256、Cargo.lock、工具链都在清单里）。

    **不写 git 提交，也不写「工作树干净」**：这棵树没有可用提交（``git log`` 无输出、
    ``git rev-parse HEAD`` 解析不出来），声称 commit 或干净都是伪称。追溯改用
    ``scripts/source_manifest.py`` 生成的清单——Cargo.lock 摘要与 rustc/cargo 版本也在里面，
    这里只指过去，不抄第二份。
    """
    return {
        "root": str(harness_root),
        "sourceManifest": {
            "path": f"{PACKAGE_BIN_DIR}/{SOURCE_MANIFEST_NAME}",
            "schemaVersion": source_document["schemaVersion"],
            "treeSha256": source_document["treeSha256"],
            "fileCount": source_document["fileCount"],
            "lockfiles": source_document["lockfiles"],
        },
    }


def product_version() -> str:
    """产品版本（``pet/__init__.py`` 的唯一真相源）。"""
    match = re.search(r"__version__\s*=\s*'([^']+)'", (ROOT / "pet" / "__init__.py").read_text(encoding="utf-8"))
    return match.group(1) if match else "unknown"


# ---------------------------------------------------------------- 产物落点


def meipass_dir(app_dir: Path) -> Path:
    """产物的数据根：onedir 的 ``_internal``；macOS ``.app`` 的 ``Contents/Frameworks``。"""
    app_dir = Path(app_dir)
    if not app_dir.is_dir():
        raise GateFailure(f"产物目录不存在：{app_dir}")
    if (app_dir / "_internal").is_dir():
        return app_dir / "_internal"
    frameworks = app_dir / "Contents" / "Frameworks"
    if frameworks.is_dir():
        return frameworks
    if (app_dir / "Contents" / "MacOS").is_dir():
        # 还没生成 Frameworks 的 .app：PyInstaller 的 --add-data 落点就是 Frameworks
        return frameworks
    raise GateFailure(
        f"{app_dir} 不像 onedir/.app 产物（既没有 _internal 也没有 Contents/Frameworks）"
    )


def place(app_dir: Path, staging: Path) -> Path:
    """把暂存目录里的二进制 + 清单 + 许可放进产物的 ``bin/``，返回目标目录。"""
    destination = meipass_dir(app_dir) / PACKAGE_BIN_DIR
    destination.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for source in sorted(staging.iterdir()):
        if not source.is_file():
            continue
        target = destination / source.name
        shutil.copy2(source, target)
        copied.append(target.name)
    for required in (BINARY_NAME, MANIFEST_NAME, NOTICE_NAME, LICENSES_NAME, SOURCE_MANIFEST_NAME):
        if required not in copied:
            raise GateFailure(
                f"暂存目录缺 {required}：{copied}（旧暂存目录请重跑 stage：随包的五份文件"
                "缺一不可，没有源清单就说不清这个包出自哪份源码）"
            )
    if sys.platform != "win":
        os.chmod(destination / BINARY_NAME, 0o755)
    return destination


def verify_packaged_source_manifest(destination: Path, manifest: dict) -> dict:
    """产物里的源清单：必须带着、自洽、且与版本清单指着同一棵树。

    不给源码树也能判：源清单的 ``treeSha256`` 由它自己的 ``files`` 重算（自洽），
    再与版本清单 ``source.sourceManifest.treeSha256`` 比（两份清单同源）。
    真正的「和源码树一致」在 ``write_source_manifest`` 生成时已按树验过；用户机器上
    没有源码树，能在产物内判的就是这两条。
    """
    path = destination / SOURCE_MANIFEST_NAME
    if not path.is_file():
        raise GateFailure(
            f"产物里没有源清单：{path}——这个包无法追溯到具体源文件（"
            f"{MANIFEST_NAME} 里的 source.sourceManifest 也就无从核对）"
        )
    try:
        document = source_manifest.verify_manifest(path)
    except source_manifest.SourceManifestError as error:
        raise GateFailure(str(error)) from error
    declared = (manifest.get("source") or {}).get("sourceManifest") or {}
    expected_path = f"{PACKAGE_BIN_DIR}/{SOURCE_MANIFEST_NAME}"
    if declared.get("path") != expected_path:
        raise GateFailure(
            f"{MANIFEST_NAME} 里的源清单落点 {declared.get('path')!r} 不是 {expected_path}"
        )
    if declared.get("treeSha256") != document["treeSha256"]:
        raise GateFailure(
            f"源清单树摘要 {document['treeSha256']} 与 {MANIFEST_NAME} 声称的 "
            f"{declared.get('treeSha256')} 不一致——两份清单不是同一次构建的"
        )
    return document


def verify_app_dir(app_dir: Path, *, write_receipt: bool = True) -> dict:
    """校验产物里的那一份：落点、清单、哈希、自述、动态依赖、隔离冒烟。"""
    destination = meipass_dir(app_dir) / PACKAGE_BIN_DIR
    binary = destination / BINARY_NAME
    manifest_path = destination / MANIFEST_NAME
    if not binary.is_file():
        raise GateFailure(
            f"产物里没有 {binary}——这个包没有随带 harness（locate 会退到开发树或 PATH，"
            "用户机器上就是'引擎不可用'）"
        )
    if not manifest_path.is_file():
        raise GateFailure(f"产物里没有版本清单：{manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise GateFailure(f"{manifest_path} 不是合法 JSON：{error}") from error
    if manifest.get("schemaVersion") != MANIFEST_SCHEMA_VERSION:
        raise GateFailure(f"清单 schemaVersion={manifest.get('schemaVersion')!r}，本构建器只认 {MANIFEST_SCHEMA_VERSION}")
    actual = sha256_file(binary)
    if actual != manifest.get("sha256"):
        raise GateFailure(
            f"哈希不一致：清单 {manifest.get('sha256')}，实物 {actual}——产物里的二进制被换过"
        )
    if binary.stat().st_size != manifest.get("size"):
        raise GateFailure(f"大小不一致：清单 {manifest.get('size')}，实物 {binary.stat().st_size}")
    for field, name in (("notice", NOTICE_NAME), ("licenses", LICENSES_NAME)):
        reference = manifest.get("files", {}).get(field)
        if reference != f"{PACKAGE_BIN_DIR}/{name}":
            raise GateFailure(f"清单里的 {field} 落点 {reference!r} 不是 {PACKAGE_BIN_DIR}/{name}")
        target = destination / name
        if not target.is_file() or target.stat().st_size < 200:
            raise GateFailure(f"许可/声明文件缺失或过小：{target}")
    # 源清单：随包带着，并且必须与版本清单说的是同一棵树同一份源码。
    source_document = verify_packaged_source_manifest(destination, manifest)
    evidence = gate_binary(binary, manifest=manifest)
    receipt = {
        "verifiedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "appDir": str(Path(app_dir).resolve()),
        "harnessDir": str(destination.resolve()),
        "manifest": str(manifest_path.resolve()),
        "manifestVersion": manifest.get("version"),
        "manifestTarget": manifest.get("target"),
        "sha256": actual,
        "size": binary.stat().st_size,
        "sourceManifest": {
            "path": f"{PACKAGE_BIN_DIR}/{SOURCE_MANIFEST_NAME}",
            "treeSha256": source_document["treeSha256"],
            "fileCount": source_document["fileCount"],
        },
        **evidence,
    }
    if write_receipt:
        (destination / VERIFY_NAME).write_text(
            json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return receipt


# ---------------------------------------------------------------- 子命令


def command_stage(args: argparse.Namespace) -> int:
    staging = Path(args.staging).resolve()
    staging.mkdir(parents=True, exist_ok=True)
    if args.no_build:
        # 复用本批次已经构建/校验过的暂存目录（PyInstaller 之后的落点步骤用）。
        if not (staging / BINARY_NAME).is_file() or not (staging / MANIFEST_NAME).is_file():
            raise GateFailure(f"--no-build 需要暂存目录里已有的二进制与清单：{staging}")
        if not args.app_dir:
            raise GateFailure("--no-build 只用于把已经暂存好的那一份落进产物，需要 --app-dir")
        # 这一步没有源码树可比，只验指纹自洽（`drift` 记 unverified，不假装验过）。
        check_contract_asset(None)
        destination = place(Path(args.app_dir), staging)
        print(f"[harness] 已落进产物（复用暂存）：{destination}", file=sys.stderr)
        receipt = verify_app_dir(Path(args.app_dir))
        print(f"[harness] 产物校验通过：version={receipt['manifestVersion']} "
              f"sha256={receipt['sha256'][:16]}… imports={','.join(receipt['dynamicImports'])}",
              file=sys.stderr)
        return 0
    if args.binary:
        binary = Path(args.binary).resolve()
        artifacts = []
        if args.packages_json:
            artifacts = json.loads(Path(args.packages_json).read_text(encoding="utf-8"))
        elif not args.skip_notices:
            raise GateFailure(
                "--binary 需要同时给 --packages-json（cargo 的 JSON 构建记录）才能生成许可；"
                "或者不加 --binary 让本脚本自己构建"
            )
        harness_root = Path(args.harness_root).resolve() if args.harness_root else resolve_harness_root(None)
    else:
        harness_root = resolve_harness_root(args.harness_root)
    # 生成的契约资产在**构建之前**过漂移门（构建要几分钟，别等它跑完才发现契约过期）：
    # 一份过期 schema 会让产品侧放行导入方会拒的束，而那种不一致在产物里看不出来。
    check_contract_asset(harness_root)
    if not args.binary:
        binary, artifacts = cargo_build(harness_root)
    print(f"[harness] 二进制：{binary}（{binary.stat().st_size} bytes）", file=sys.stderr)

    own_crates, third_party = linked_packages(artifacts, harness_root) if artifacts else ([], [])
    if not third_party and not args.skip_notices:
        raise GateFailure(
            "构建记录里没有解析出任何第三方 crate：无法生成许可清单（cargo 输出格式变了？拒绝空许可）"
        )
    notice, licenses, license_summary = ("", "", {})
    if third_party or own_crates:
        notice, licenses, license_summary = build_notices(harness_root, own_crates, third_party)
    elif args.skip_notices:
        notice = "# Third-party notices — bundled Rust harness\n\n(--skip-notices: not generated)\n"
        licenses = "(--skip-notices: license texts not generated)\n"
        license_summary = {"skipped": True}

    # 落盘前先跑一次二进制门（还没清单，先要自述与动态依赖）
    self_check = gate_binary(binary)
    # 源清单先落进暂存目录：它是「这个包出自哪份源码」的唯一载体，版本清单只指过去。
    source_document = write_source_manifest(harness_root, staging)
    facts = source_facts(harness_root, source_document)
    manifest = {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "name": "pet-harness",
        "version": self_check["selfReport"]["version"],
        "target": self_check["selfReport"]["target"],
        "binary": f"{PACKAGE_BIN_DIR}/{BINARY_NAME}",
        "sha256": self_check["sha256"],
        "size": self_check["size"],
        "builtAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "builtBy": {
            "script": "scripts/build_harness_bundle.py",
            "product": product_version(),
            "platform": sys.platform,
            "python": sys.version.split()[0],
        },
        "source": facts,
        "build": {
            "profile": "release",
            "crate": "pet-harness",
            "locked": True,
            "crtStatic": self_check["crtStatic"],
            "targetDir": str(harness_root / PACKAGE_TARGET_SUBDIR),
        },
        "dynamicImports": self_check["dynamicImports"],
        "dynamicGate": self_check["dynamicGate"],
        "packages": [
            {"name": item["name"], "version": item["version"], "origin": "own"}
            for item in own_crates
        ] + [
            {"name": item["name"], "version": item["version"],
             "license": (license_summary.get("byCrate") or {}).get(item["name"], None),
             "origin": "third-party"}
            for item in third_party
        ],
        "licenses": license_summary,
        "files": {
            "notice": f"{PACKAGE_BIN_DIR}/{NOTICE_NAME}",
            "licenses": f"{PACKAGE_BIN_DIR}/{LICENSES_NAME}",
        },
    }
    (staging / BINARY_NAME).write_bytes(binary.read_bytes())
    (staging / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (staging / NOTICE_NAME).write_text(notice, encoding="utf-8")
    (staging / LICENSES_NAME).write_text(licenses, encoding="utf-8")
    print(f"[harness] 暂存目录：{staging}", file=sys.stderr)
    print(f"[harness] version={manifest['version']} target={manifest['target']} "
          f"own={len(own_crates)} third_party={len(third_party)} "
          f"licenses={len(license_summary.get('licenseExpressions', []))}", file=sys.stderr)
    print(f"[harness] 源清单：files={source_document['fileCount']} "
          f"treeSha256={source_document['treeSha256'][:16]}… "
          f"cargoLock={str((source_document['lockfiles'] or {}).get('Cargo.lock'))[:16]}…",
          file=sys.stderr)

    if args.app_dir:
        destination = place(Path(args.app_dir), staging)
        print(f"[harness] 已落进产物：{destination}", file=sys.stderr)
        receipt = verify_app_dir(Path(args.app_dir))
        print(f"[harness] 产物校验通过：sha256={receipt['sha256'][:16]}… "
              f"imports={','.join(receipt['dynamicImports'])}", file=sys.stderr)
    return 0


def command_verify(args: argparse.Namespace) -> int:
    receipt = verify_app_dir(Path(args.app_dir), write_receipt=not args.no_receipt)
    print(json.dumps({
        "ok": True,
        "appDir": receipt["appDir"],
        "harnessDir": receipt["harnessDir"],
        "version": receipt["manifestVersion"],
        "target": receipt["manifestTarget"],
        "sha256": receipt["sha256"],
        "sourceManifest": receipt["sourceManifest"],
        "dynamicImports": receipt["dynamicImports"],
        "isolatedEnvironment": receipt["isolatedEnvironment"],
        "doctor": receipt["doctor"],
    }, indent=2, ensure_ascii=False))
    return 0


def command_gate(args: argparse.Namespace) -> int:
    evidence = gate_binary(Path(args.binary))
    print(json.dumps({"ok": True, **evidence}, indent=2, ensure_ascii=False))
    return 0


def command_contracts(args: argparse.Namespace) -> int:
    harness_root = Path(args.harness_root).resolve() if args.harness_root else None
    if harness_root is None:
        try:
            harness_root = resolve_harness_root(None)
        except GateFailure:
            harness_root = None
    if args.write:
        if harness_root is None:
            raise GateFailure("contracts --write 需要 harness 源码树（--harness-root 或 PET_HARNESS_SOURCE）")
        facts = write_contract_asset(harness_root)
    else:
        facts = contract_asset_facts(harness_root)
    print(json.dumps({"ok": True, **facts}, indent=2, ensure_ascii=False))
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="build_harness_bundle.py",
        description="把 Rust pet-harness 打进产品包：构建、门禁、清单、许可、落点与产物校验。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    stage = subparsers.add_parser("stage", help="构建/接通二进制并写暂存目录（可选落进产物）")
    stage.add_argument("--harness-root", help="harness 源码工作树（默认 PET_HARNESS_SOURCE 或祖先搜索）")
    stage.add_argument("--binary", help="复用已构建好的 release 二进制（跳过 cargo build）")
    stage.add_argument("--packages-json", help="cargo --message-format json 的输出（生成许可用）")
    stage.add_argument("--staging", default=str(ROOT / "build" / "harness-bundle"),
                       help="暂存目录（--add-data 的源目录）")
    stage.add_argument("--app-dir", help="产物目录：给了就直接落进去并校验")
    stage.add_argument("--no-build", action="store_true",
                       help="复用暂存目录里已构建/已校验的那一份（PyInstaller 之后的落点步骤用）")
    stage.add_argument("--skip-notices", action="store_true", help="不生成第三方许可（仅限本地实验）")
    stage.set_defaults(func=command_stage)

    verify = subparsers.add_parser("verify", help="校验产物里的那一份（-SkipBuild 复用旧 payload 时用）")
    verify.add_argument("--app-dir", required=True)
    verify.add_argument("--no-receipt", action="store_true", help="不写 pet-harness.verify.json")
    verify.set_defaults(func=command_verify)

    gate = subparsers.add_parser("gate", help="只对一个二进制跑门禁（CI/测试用）")
    gate.add_argument("--binary", required=True)
    gate.set_defaults(func=command_gate)

    contracts = subparsers.add_parser(
        "contracts", help="生成契约资产（--write）或核对它（默认只核对）")
    contracts.add_argument("--harness-root", help="harness 源码工作树（默认 PET_HARNESS_SOURCE 或祖先搜索）")
    contracts.add_argument("--write", action="store_true",
                           help="把 Rust 生成物逐字节复制成产品资产并重写指纹")
    contracts.set_defaults(func=command_contracts)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return args.func(args)
    except GateFailure as error:
        print(f"[harness] FAIL: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
