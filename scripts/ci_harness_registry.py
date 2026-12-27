#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 的 Harness reason-code 注册表供应：三端同一条路径。

顺序固定，平台之间没有分叉：

1. **Rust 源码树**：`--src` / `PET_HARNESS_SRC` / `$GITHUB_WORKSPACE/.harness-src` /
   二进制所在的构建树。解析 `crates/pet-kernel/src/event.rs` 的 `REASON_CODES_*`。
2. **本平台二进制**：`--bin` / `PET_HARNESS_BIN` / 产品定位器
   （`pet.harness_client.locate`）。运行 `pet-harness reason-codes`。
3. **committed 快照**：`tests/fixtures/harness_reason_codes.json`（本脚本 `--snapshot`
   生成，带生成命令/时间/引擎 SHA 的 provenance）。托管 runner 没有源码也没有二进制
   时读它，三端因此默认都能通过，且不需要任何仓库变量。

**活源与快照必须一致**：只要有源码或二进制，就按它实时导出，并与快照比对；不一致
退出 1（"跑 `--snapshot` 刷新并提交"）。快照因此不会变成无人维护的第二真源。
没有活源时才用快照，且**不跳过**——跳过的门在 CI 上永远是绿的，等于没有。

两条活源产出同一种 JSON（schema `pet-harness.reason-codes/1`），下游（产品测试、
分片脚本、`PET_HARNESS_REASON_REGISTRY`）不需要知道它是怎么来的。

`--env-file` 追加 `PET_HARNESS_REASON_REGISTRY=<绝对路径>`；来源是二进制时再追加
`PET_HARNESS_BIN=<绝对路径>`，让同一份引擎既供给注册表又供给 `ci_shards.py` 的身份
预检。`--check FILE` 与给定文件比对；`--snapshot FILE` 生成/刷新快照（带 provenance）。

不联网、不构建、不读 Qt、不写密钥。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
#: 以 `python scripts/...` 运行时，`sys.path[0]` 是 `scripts/`；产品定位器在 `pet/` 下。
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCHEMA = "pet-harness.reason-codes/1"
REGISTRY_REL = Path("crates") / "pet-kernel" / "src" / "event.rs"
#: 随仓库提交的兜底快照：没有源码、也没有二进制时三端读它。
SNAPSHOT = REPO_ROOT / "tests" / "fixtures" / "harness_reason_codes.json"
#: 终态名 → kernel 里那组常量的名字（与 `reason-codes` 导出的键一一对应）。
TERMINALS = (
    ("completed", "REASON_CODES_COMPLETED"),
    ("delivered_unverified", "REASON_CODES_DELIVERED_UNVERIFIED"),
    ("failed", "REASON_CODES_FAILED"),
    ("cancelled", "REASON_CODES_CANCELLED"),
    ("budget", "REASON_CODES_BUDGET"),
)
ENV_REGISTRY = "PET_HARNESS_REASON_REGISTRY"
ENV_BIN = "PET_HARNESS_BIN"
ENV_SRC = "PET_HARNESS_SRC"


class RegistryError(Exception):
    """注册表不可得或形状不对：调用方据此退出 2，不降级成跳过。"""


def _source_tree_candidates(hint: str | None):
    if hint:
        yield Path(hint).expanduser()
    env_src = os.environ.get(ENV_SRC)
    if env_src:
        yield Path(env_src).expanduser()
    workspace = os.environ.get("GITHUB_WORKSPACE")
    if workspace:
        yield Path(workspace).expanduser() / ".harness-src"
    for name in ("harness-4.5", "harness", "dsh-pet-harness"):
        yield REPO_ROOT.parent / name
    yield REPO_ROOT.parent / "dsh-pet-4.5" / "worktrees" / "harness-4.5"


def find_source(hint: str | None = None, binary: Path | None = None) -> Path | None:
    """注册表源文件：显式路径 → 环境/工作区 → 本机工作树 → 二进制旁的构建树。"""
    for root in _source_tree_candidates(hint):
        candidate = root / REGISTRY_REL
        if candidate.is_file():
            return candidate
    if binary is not None:
        for parent in Path(binary).parents:
            candidate = parent / REGISTRY_REL
            if candidate.is_file():
                return candidate
    return None


def _constant_value(text: str, name: str, source: Path) -> str:
    match = re.search(rf'pub const {name}: &str = "([a-z_]+)";', text)
    if match is None:
        raise RegistryError(f"{source}: {name} 没有定义（注册表形状变了？）")
    return match.group(1)


def registry_from_source(path: Path) -> dict:
    """`event.rs` → 与 `reason-codes` 同形的 JSON；每一组都按源码里的顺序读。"""
    text = Path(path).read_text(encoding="utf-8")
    terminals: dict[str, list[str]] = {}
    for terminal, constant in TERMINALS:
        match = re.search(rf"pub const {constant}: &\[&str\] = &\[(.*?)\];", text, re.S)
        if match is None:
            raise RegistryError(f"{path}: 找不到 pub const {constant}")
        listed: list[str] = []
        for token in re.finditer(r'"([a-z_]+)"|\b(REASON_[A-Z_]+)\b', match.group(1)):
            listed.append(token.group(1) or _constant_value(text, token.group(2), Path(path)))
        if not listed:
            raise RegistryError(f"{path}: {constant} 是空表")
        terminals[terminal] = listed
    return {"schema": SCHEMA, "terminals": terminals}


def validate(payload: object, source: str) -> dict:
    """二进制导出的形状检查：schema / 非空组 / 字符串码，缺一条就判红。"""
    if not isinstance(payload, dict):
        raise RegistryError(f"{source}: 应该是 JSON 对象，实际 {type(payload).__name__}")
    if payload.get("schema") != SCHEMA:
        raise RegistryError(f"{source}: schema 是 {payload.get('schema')!r}，本脚本只认 {SCHEMA!r}")
    terminals = payload.get("terminals")
    if not isinstance(terminals, dict) or not terminals:
        raise RegistryError(f"{source}: 缺 terminals 对象")
    for terminal, listed in terminals.items():
        if not isinstance(listed, list) or not listed:
            raise RegistryError(f"{source}: {terminal} 不是非空数组")
        for code in listed:
            if not isinstance(code, str) or not code:
                raise RegistryError(f"{source}: {terminal} 里有非字符串码 {code!r}")
    return payload


def registry_from_binary(binary: Path, *, timeout: int = 60) -> dict:
    completed = subprocess.run(
        [str(binary), "reason-codes"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    if completed.returncode != 0:
        raise RegistryError(
            f"{binary} reason-codes 退出码 {completed.returncode}："
            f"{completed.stderr.strip()!r}；旧构建没有这个导出，重建 pet-harness")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RegistryError(f"{binary} reason-codes 输出不是 JSON：{error}") from error
    return validate(payload, f"{binary} reason-codes")


def find_binary(hint: str | None = None) -> Path | None:
    """二进制：显式路径 → 环境覆盖 → 产品定位器（Qt-free，唯一一份定位规则）。"""
    for value in (hint, os.environ.get(ENV_BIN)):
        if not value:
            continue
        path = Path(value).expanduser()
        if path.is_dir():
            path = path / ("pet-harness.exe" if os.name == "nt" else "pet-harness")
        if not path.is_file():
            raise RegistryError(f"{ENV_BIN}={value!r} 不是可执行文件")
        return path
    try:
        from pet.harness_client.locate import HarnessBinaryMissing, locate_pet_harness
    except ImportError:  # 纯 stdlib 环境（例如构建前置步骤）没有产品定位器
        return None
    try:
        return locate_pet_harness()
    except HarnessBinaryMissing:
        return None


def registry_only(payload: dict) -> dict:
    """比对只看 schema 与码表：provenance（生成时间等）不参与相等判定。"""
    return {"schema": payload.get("schema"), "terminals": payload.get("terminals")}


def load_snapshot(path: Path) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RegistryError(f"快照 {path} 读不出来：{error}") from error
    return validate(payload, str(path))


def engine_facts(binary: Path) -> dict:
    """引擎自述 + 产物 SHA-256；只进快照的 provenance，不进任何密钥。"""
    facts: dict = {}
    completed = subprocess.run(
        [str(binary), "version"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60)
    if completed.returncode == 0:
        try:
            parsed = json.loads(completed.stdout)
            facts = {key: parsed.get(key) for key in ("name", "version", "target")}
        except json.JSONDecodeError:
            facts = {}
    facts["sha256"] = hashlib.sha256(Path(binary).read_bytes()).hexdigest()
    return facts


def resolve(*, src: str | None = None, binary: str | None = None,
            snapshot: Path = SNAPSHOT) -> tuple[dict, str]:
    """按「源码 → 二进制 → committed 快照」解析；返回 (payload, 来源说明)。"""
    engine = find_binary(binary)
    source = find_source(src, engine)
    if source is not None:
        return registry_from_source(source), f"source:{source}"
    if engine is not None:
        return registry_from_binary(engine), f"binary:{engine}"
    if Path(snapshot).is_file():
        return load_snapshot(snapshot), f"snapshot:{snapshot}"
    raise RegistryError(
        "既没有 Harness 源码树（crates/pet-kernel/src/event.rs），也没有可用的 pet-harness "
        f"二进制，连兜底快照 {snapshot} 也不在；给其一：{ENV_SRC}=<源码树>、{ENV_BIN}=<二进制>，"
        "或用本脚本 --snapshot 生成快照并提交")


def _canonical(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _digest(payload: dict) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _default_out() -> Path:
    runner_temp = os.environ.get("RUNNER_TEMP")
    base = Path(runner_temp) if runner_temp else Path(tempfile.gettempdir())
    return base / "pet-harness-reason-codes.json"


def snapshot_payload(payload: dict, origin: str, *, engine: dict | None) -> dict:
    """快照 = 码表 + 可核对的 provenance（命令/时间/引擎 SHA 或源码文件）。"""
    provenance = {
        "command": "pet-harness reason-codes",
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "generator": "python scripts/ci_harness_registry.py --snapshot "
                     "tests/fixtures/harness_reason_codes.json",
        "origin": "source" if origin.startswith("source:") else "binary",
        "source": REGISTRY_REL.as_posix() if origin.startswith("source:") else None,
        "engine": engine,
    }
    return {"schema": payload["schema"], "terminals": payload["terminals"],
            "provenance": provenance}


def _drift_report(live: dict, origin: str, fixture: Path) -> str | None:
    """活源与快照不一致时给出可操作的一段话；一致返回 None。"""
    if not Path(fixture).is_file():
        return f"没有兜底快照 {fixture}：跑 --snapshot {fixture} 生成并提交"
    existing = load_snapshot(Path(fixture))
    if registry_only(existing) == registry_only(live):
        return None
    return (
        f"注册表漂移：快照 {fixture}（{_digest(registry_only(existing))}）"
        f" ≠ {origin}（{_digest(registry_only(live))}）；"
        "跑 --snapshot 刷新并提交，别让快照变成无人维护的第二真源")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", help="Harness 源码树（含 crates/pet-kernel/src/event.rs）")
    parser.add_argument("--bin", help="pet-harness 可执行文件")
    parser.add_argument("--out", help="注册表 JSON 落点（默认 $RUNNER_TEMP/pet-harness-reason-codes.json）")
    parser.add_argument("--env-file", help="追加 KEY=value 的文件（GitHub Actions 用 $GITHUB_ENV）")
    parser.add_argument("--fixture", default=str(SNAPSHOT),
                        help="兜底快照位置（默认 tests/fixtures/harness_reason_codes.json）")
    parser.add_argument("--snapshot", help="生成/刷新快照到这个文件（带 provenance）")
    parser.add_argument("--check", help="与给定文件比对，不一致退出 1")
    args = parser.parse_args(argv)
    fixture = Path(args.fixture)

    if args.snapshot:
        target = Path(args.snapshot)
        try:
            engine = find_binary(args.bin)
            payload, origin = resolve(src=args.src, binary=args.bin, snapshot=target)
        except RegistryError as error:
            print(f"pet-harness reason-code 注册表不可得：{error}", file=sys.stderr)
            return 2
        facts = engine_facts(engine) if engine is not None else None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_canonical(snapshot_payload(payload, origin, engine=facts)),
                          encoding="utf-8")
        print(f"snapshot: {target.resolve()}")
        print(f"registry source: {origin}")
        print(f"codes: {len(_codes(payload))} sha256={_digest(registry_only(payload))}")
        return 0

    try:
        payload, origin = resolve(src=args.src, binary=args.bin, snapshot=fixture)
    except RegistryError as error:
        print(f"pet-harness reason-code 注册表不可得：{error}", file=sys.stderr)
        return 2

    if origin.startswith(("source:", "binary:")):
        try:
            drift = _drift_report(payload, origin, fixture)
        except RegistryError as error:
            print(f"兜底快照不可用：{error}", file=sys.stderr)
            return 2
        if drift is not None:
            print(drift, file=sys.stderr)
            return 1
    codes = _codes(payload)
    digest = _digest(registry_only(payload))

    if args.check:
        existing = Path(args.check)
        if not existing.is_file():
            print(f"{existing} 不存在：先用本脚本生成一份", file=sys.stderr)
            return 2
        try:
            current = json.loads(existing.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            print(f"{existing} 不是 JSON：{error}", file=sys.stderr)
            return 2
        if registry_only(current) != registry_only(payload):
            print(
                f"注册表漂移：{existing}（{_digest(registry_only(current))}）≠ {origin}（{digest}）；"
                "用本脚本重新生成并提交", file=sys.stderr)
            return 1
        print(f"注册表一致：{origin} = {existing}（{digest}）")
        return 0

    out = Path(args.out) if args.out else _default_out()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_canonical(payload), encoding="utf-8")
    print(f"registry source: {origin}")
    print(f"codes: {len(codes)} sha256={digest}")
    print(f"registry: {out.resolve()}")
    if args.env_file:
        lines = [f"{ENV_REGISTRY}={out.resolve()}"]
        if origin.startswith("binary:"):
            lines.append(f"{ENV_BIN}={Path(origin.split(':', 1)[1]).resolve()}")
        with Path(args.env_file).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


def _codes(payload: dict) -> set[str]:
    return {code for listed in payload["terminals"].values() for code in listed}


if __name__ == "__main__":
    sys.exit(main())
