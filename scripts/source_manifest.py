# -*- coding: utf-8 -*-
"""源清单（source manifest）：用「源文件相对路径 + sha256」追溯一棵源码树。

**为什么需要它（B2 改判，2026-11-29）**：本轮发布的树没有 git 提交——harness 工作树
``git log`` 无输出、``git rev-parse HEAD`` 解析不出来，产品树的 ``pet/harness_client/``
也从未 ``git add``。于是「这个包是从哪份源码构建的」既不能用 commit id 表达，也不能用
「工作树干净」表达。审计纪律给出的替代口径是**可核对的源清单**：发布件里带一份逐文件
sha256 的清单 + 一棵树的摘要；任何人拿源码树重算一遍就能回答「是不是同一份源码」。

**清单不声称 git 提交，也不声称工作树干净。** 没有 ``commit`` / ``clean`` 字段，
``traceability.gitCommit`` / ``gitClean`` 显式为 ``null``，理由写在 ``traceability.statement``；
``verify`` 把「声称了提交或干净」当成失败——伪装成 git 溯源比承认没有基线更坏。

**不读取秘密。** 凭据与用户配置在**打开之前**按文件名排除（``SECRET_BASENAMES``、
``SECRET_SUFFIXES``、``SECRET_DIRS``），清单里连哈希都不出现。``EXCLUDED_DIRS`` /
``EXCLUDED_EXTENSIONS`` 把 ``target/``、``.git/``、缓存、运行历史（``.sqlite3`` /
``.lease`` / ``.log`` 等）与二进制资产挡在外面。Cargo 目标目录（默认 ``target/``
或 ``CARGO_TARGET_DIR`` 指定的任意名字）按 Cargo 留下的标记识别，不按目录名前缀排除。
排除规则是**闭集**（写在模块里、被 ``tests/test_source_manifest.py`` 钉住），不是各调用点各写一份。

清单形状（``schemaVersion`` 1）::

    {"schemaVersion": 1, "name": "pet-harness",
     "traceability": {"basis": "source-manifest", "gitCommit": null, "gitClean": null, ...},
     "toolchain": {"python": {...}, "rust": {...}},
     "lockfiles": {"Cargo.lock": "<sha256>"},
     "treeSha256": "<树摘要>", "fileCount": N,
     "files": [{"path": "crates/pet-harness/src/lib.rs", "sha256": "..."}]}

``treeSha256`` 的定义（换语言也能重算）：``files`` 按 ``path`` 升序，每项拼成
``"<path>\\0<sha256>\\n"``，UTF-8 编码后取 sha256。路径一律 POSIX 分隔符，相对于树根。

两个出口，三端构建脚本与 CI 共用同一份实现：

* ``write``：把清单写到 ``--out``（给了 ``--verify`` 就重读一遍，确认落盘无损）。
* ``verify``：只核对（给 ``--root`` 时连源码树一起重算，逐条报多/少/改）。

退出码与 ``build_harness_bundle.py`` 同一口径：0 通过、3 失败、2 用法错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCHEMA_VERSION = 1
MANIFEST_SUFFIX = ".source-manifest.json"

#: 树摘要的拼接口径（见模块 docstring）。改它等于换口径：``schemaVersion`` 必须一起升。
DIGEST_SEPARATOR = "\0"

#: 生成物 / 版本控制 / 缓存 / 运行历史 / 凭据目录：**不下降**进去，因此也不读里面的文件。
#: 前四行是三端构建与工具链的通用约定，后两行是本仓自己的运行历史落点
#: （``.scratch/`` 见 AGENTS §17，harness 的 ``runs/``、``eval-out/`` 是评测与回合记录）。
EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn",
    "target",
    "node_modules",
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".hypothesis",
    ".venv", "venv",
    "dist", "dist-onedir", "dist-petcore", "build", "build-onedir", "out",
    ".scratch", "runs", "eval-out",
    ".cache", ".serde", ".idea", ".vscode",
})

#: Cargo 构建目录的标记（默认 ``target/`` 或 ``CARGO_TARGET_DIR`` 指定的任意目录）。
#: ``.rustc_info.json`` 在目标目录根部；``CACHEDIR.TAG`` 的签名由 Cargo 写入；
#: ``.cargo-lock`` 家族在各 profile 目录。只认这些标记，不按 ``target*`` 前缀猜，
#: 这样 ``target-src``/``targets`` 这类真实源码目录不会被误伤。
CARGO_CACHEDIR_TAG_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"
CARGO_TARGET_MARKER_FILES = frozenset({
    ".rustc_info.json", ".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock",
})

#: 凭据目录：即使里面混着源码也不读。
SECRET_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})

#: 非源文件扩展名：二进制、媒体、模型、归档、字体、数据库、冻结/临时产物。
#: 只收**判得死**的类别——文本类（``.json``/``.jsonl``/``.csv`` 等）留给源码与夹具。
EXCLUDED_EXTENSIONS = frozenset({
    # 图像
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".ico", ".icns",
    ".heic", ".avif", ".psd",
    # 音视频
    ".mp4", ".webm", ".mov", ".avi", ".mkv", ".wmv", ".m4v", ".mp3", ".wav", ".ogg",
    ".opus", ".flac", ".m4a", ".aac", ".wma",
    # 归档
    ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".whl", ".nupkg", ".tgz",
    # 可执行/库/对象
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".a", ".lib", ".o", ".obj",
    ".rlib", ".bin", ".class", ".jar",
    # 模型
    ".onnx", ".pt", ".pth", ".safetensors", ".gguf", ".tflite",
    # 字体
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    # 二进制文档/数据
    ".pdf", ".docx", ".xlsx", ".pptx", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm",
    ".db", ".mdb",
    # 运行期状态与临时产物
    ".lease", ".log", ".pyc", ".pyo", ".stackdump", ".tmp", ".bak", ".orig", ".rej",
    ".swp", ".pid", ".lck",
})

#: 凭据：按文件名/后缀在打开之前排除（**永不读取**）。
SECRET_BASENAMES = frozenset({
    ".env", ".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials", ".htpasswd",
    "credentials", "credentials.json", "secrets.json", "secret.json", "auth.json",
    "token.json", "cookies.txt", "cookie.txt", "known_hosts.old",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
})
SECRET_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".keystore", ".jks", ".ppk", ".kdbx",
                   ".asc", ".gpg", ".token", ".secret")

#: 用户配置（本机状态，不该进发布清单）：同名文件在任何位置都排除。
USER_STATE_BASENAMES = frozenset({"overlay-active-pets.json"})
USER_STATE_PATTERNS = (re.compile(r"^config-slot-\d+\.json$"),)
#: 树根的 ``config.json`` 是用户全局配置；同名夹具几乎都躺在子目录里，所以只排根这一份。
ROOT_ONLY_USER_STATE = frozenset({"config.json"})

#: 构建期生成的文件（按变体重写），不是源码：``build_onedir.ps1`` 每次构建前把
#: ``packaging/build_variant.py`` 改写成当次变体的标记。留在清单里，四份产物必然有三份
#: 与源码树差这一处——那不是漂移，是清单把一个"这次构建选了哪个变体"的产物当成了源码。
#: 按相对路径排除而不是按文件名，避免误伤同名的真正源文件。
GENERATED_FILES = frozenset({"packaging/build_variant.py"})


class SourceManifestError(RuntimeError):
    """源清单生成/校验失败：调用方必须中止，不许产出"看起来有清单"的包。"""


# ---------------------------------------------------------------- 排除规则


def _is_secret(name: str) -> bool:
    """凭据判定：命中即**不打开**（清单里连哈希都不出现）。"""
    lowered = name.lower()
    if lowered in SECRET_BASENAMES or lowered.startswith(".env"):
        return True
    return lowered.endswith(SECRET_SUFFIXES)


def _is_user_state(name: str, rel_dir: str) -> bool:
    lowered = name.lower()
    if lowered in USER_STATE_BASENAMES:
        return True
    if any(pattern.match(lowered) for pattern in USER_STATE_PATTERNS):
        return True
    return rel_dir in ("", ".") and lowered in ROOT_ONLY_USER_STATE


def _is_cargo_target_dir(path: Path) -> bool:
    """Cargo 的构建输出目录（目标根或 profile/构建子目录）——单一判据。"""
    for marker in CARGO_TARGET_MARKER_FILES:
        if (path / marker).is_file():
            return True
    tag = path / "CACHEDIR.TAG"
    if not tag.is_file():
        return False
    with tag.open("r", encoding="utf-8", errors="replace") as handle:
        return handle.readline().strip() == CARGO_CACHEDIR_TAG_SIGNATURE


def _dir_excluded(name: str, path: Path) -> bool:
    if name in EXCLUDED_DIRS or name in SECRET_DIRS:
        return True
    return _is_cargo_target_dir(path)


def _file_excluded(name: str, rel_dir: str) -> bool:
    if _is_secret(name):
        return True
    if _is_user_state(name, rel_dir):
        return True
    rel_path = f"{rel_dir}/{name}" if rel_dir not in ("", ".") else name
    if rel_path in GENERATED_FILES:
        return True
    return Path(name).suffix.lower() in EXCLUDED_EXTENSIONS


# ---------------------------------------------------------------- 摘要与工具链


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(files: list[dict]) -> str:
    """``files``（已按 path 升序）的树摘要——口径写在模块 docstring 里。"""
    payload = "".join(f"{item['path']}{DIGEST_SEPARATOR}{item['sha256']}\n" for item in files)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _python_toolchain() -> dict:
    return {
        "implementation": platform.python_implementation(),
        "version": platform.python_version(),
    }


def _version_of(tool: str) -> str | None:
    """``<tool> --version`` 的第一行；工具不在就用 ``None``（不伪装成有版本）。"""
    if shutil.which(tool) is None:
        return None
    try:
        result = subprocess.run([tool, "--version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip().splitlines()[0] if (result.stdout or "").strip() else None


def _rust_pin(root: Path) -> dict | None:
    """``rust-toolchain.toml`` 的钉法；没有这个文件就说明这棵树不认 Rust 工具链。"""
    pin = root / "rust-toolchain.toml"
    if not pin.is_file():
        return None
    text = pin.read_text(encoding="utf-8", errors="replace")
    facts: dict = {"pinnedBy": "rust-toolchain.toml"}
    channel = re.search(r'^\s*channel\s*=\s*"([^"]+)"', text, re.MULTILINE)
    facts["channel"] = channel.group(1) if channel else None
    components = re.search(r"^\s*components\s*=\s*\[([^\]]*)\]", text, re.MULTILINE)
    facts["components"] = (
        re.findall(r'"([^"]+)"', components.group(1)) if components else []
    )
    facts["rustc"] = _version_of("rustc")
    facts["cargo"] = _version_of("cargo")
    return facts


def detect_toolchain(root: Path) -> dict:
    """工具链版本：解释器 + （树里有钉法时的）Rust 工具链，其余不编造。"""
    toolchain: dict = {"python": _python_toolchain()}
    rust = _rust_pin(Path(root))
    if rust is not None:
        toolchain["rust"] = rust
    return toolchain


# ---------------------------------------------------------------- 清单生成


def _walk(root: Path) -> list[tuple[str, Path]]:
    """``root`` 下的源文件（相对 POSIX 路径, 绝对路径），按路径升序。

    读不动的目录**不静默跳过**：静默跳过等于产出一份"少了几个目录却看起来完整"的
    清单，那比没有清单更坏。
    """
    root = Path(root)
    unreadable: list[str] = []

    def on_error(error: OSError) -> None:
        unreadable.append(f"{error.filename}: {error.strerror}")

    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        base = Path(dirpath)
        rel_dir = base.relative_to(root).as_posix()
        dirnames[:] = sorted(
            name for name in dirnames if not _dir_excluded(name, base / name)
        )
        for name in sorted(filenames):
            if _file_excluded(name, rel_dir):
                continue
            path = base / name
            if not path.is_file():  # 悬空符号链接等：不是源文件
                continue
            entries.append((path.relative_to(root).as_posix(), path))
    if unreadable:
        raise SourceManifestError("有目录读不动，清单会不完整：" + "; ".join(unreadable))
    entries.sort(key=lambda item: item[0])
    return entries


def build_manifest(root: Path, *, name: str | None = None,
                   skip_paths: tuple[Path, ...] = ()) -> dict:
    """为 ``root`` 生成清单字典（不落盘）。"""
    root = Path(root).resolve()
    if not root.is_dir():
        raise SourceManifestError(f"不是源码树目录：{root}")
    skipped: set[str] = set()
    for item in skip_paths:
        try:
            skipped.add(Path(item).resolve().relative_to(root).as_posix())
        except ValueError:  # 落点在树外：本来就不在遍历范围里
            continue
    entries = [(rel, path) for rel, path in _walk(root) if rel not in skipped]
    files = [{"path": rel, "sha256": sha256_file(path)} for rel, path in entries]
    by_path = {item["path"]: item["sha256"] for item in files}
    # 只有树根那一份是本次构建的锁文件；子目录里的 ``Cargo.lock`` 多半是夹具工作区，
    # 它们照样在 ``files`` 里逐条记账，只是不冒充"这次构建用的锁"。
    lockfiles = {"Cargo.lock": by_path["Cargo.lock"]} if "Cargo.lock" in by_path else {}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "name": name or root.name,
        "traceability": {
            "basis": "source-manifest",
            "gitCommit": None,
            "gitClean": None,
            "statement": (
                "以源文件清单追溯：files 的 sha256 与 treeSha256 就是这份源码的身份；"
                "不声称 git 提交，也不声称工作树干净（本树没有可用提交）"
            ),
        },
        "toolchain": detect_toolchain(root),
        "lockfiles": lockfiles,
        "treeSha256": tree_digest(files),
        "fileCount": len(files),
        "files": files,
    }


def _dump(document: dict) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def write_manifest(root: Path, out: Path, *, name: str | None = None,
                   verify: bool = False) -> dict:
    """生成并落盘；输出文件在树内时先从遍历里剔掉（否则第二次校验会看见自己）。"""
    root = Path(root).resolve()
    out = Path(out).resolve()
    document = build_manifest(root, name=name, skip_paths=(out,))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_dump(document), encoding="utf-8")
    if verify:
        landed = load_manifest(out)
        problems = check_self_consistency(landed)
        if landed.get("treeSha256") != document.get("treeSha256"):
            problems.append(
                f"落盘后的 treeSha256 {landed.get('treeSha256')} 与生成时 "
                f"{document.get('treeSha256')} 不同"
            )
        if problems:
            raise SourceManifestError(f"{out} 落盘校验失败：" + "; ".join(problems))
    return document


# ---------------------------------------------------------------- 清单校验


def load_manifest(path: Path) -> dict:
    path = Path(path)
    if not path.is_file():
        raise SourceManifestError(f"清单不存在：{path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SourceManifestError(f"{path} 不是可读的清单：{error}") from error
    if not isinstance(document, dict):
        raise SourceManifestError(f"{path} 里不是一个 JSON 对象")
    return document


#: 这几个键一旦出现且为真，就等于声称 git 溯源——本清单的口径明确不允许。
GIT_CLAIM_KEYS = ("commit", "gitCommit", "gitHead", "clean", "gitClean")


def check_git_claims(document: dict) -> list[str]:
    problems: list[str] = []
    for key in GIT_CLAIM_KEYS:
        value = document.get(key)
        if value not in (None, False, "", [], {}):
            problems.append(
                f"清单声称了 {key}={value!r}：本清单只能用源文件摘要追溯，"
                "有 git 提交时也不许写进这里（伪称溯源比没有溯源更坏）"
            )
    traceability = document.get("traceability")
    if isinstance(traceability, dict):
        for key in ("gitCommit", "gitClean"):
            if traceability.get(key) not in (None, False):
                problems.append(f"traceability.{key}={traceability.get(key)!r}，必须是 null")
        if traceability.get("basis") != "source-manifest":
            problems.append(
                f"traceability.basis={traceability.get('basis')!r}，只认 'source-manifest'"
            )
    elif "traceability" in document:
        problems.append("traceability 不是一个对象")
    return problems


def check_self_consistency(document: dict) -> list[str]:
    """不碰源码树也能判的部分：形状、排序、树摘要与列表自洽、没有 git 声称。"""
    problems: list[str] = check_git_claims(document)
    if document.get("schemaVersion") != SCHEMA_VERSION:
        problems.append(
            f"schemaVersion={document.get('schemaVersion')!r}，本工具只认 {SCHEMA_VERSION}"
        )
    if not isinstance(document.get("name"), str) or not document.get("name"):
        problems.append("name 必须是非空字符串")
    toolchain = document.get("toolchain")
    if not isinstance(toolchain, dict) or "python" not in toolchain:
        problems.append("toolchain 必须是一个含 python 的对象")

    files = document.get("files")
    if not isinstance(files, list):
        problems.append("files 必须是数组")
        return problems
    seen: set[str] = set()
    previous = None
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            problems.append(f"files 项只允许 path+sha256：{item!r}")
            continue
        rel = item["path"]
        digest = item["sha256"]
        if not isinstance(rel, str) or not rel:
            problems.append(f"path 不合法：{rel!r}")
            continue
        if "\\" in rel or rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
            problems.append(f"path 必须是相对 POSIX 路径：{rel!r}")
        if rel in seen:
            problems.append(f"path 重复：{rel!r}")
        seen.add(rel)
        if previous is not None and rel <= previous:
            problems.append(f"files 未按 path 升序：{previous!r} 之后是 {rel!r}")
        previous = rel
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            problems.append(f"sha256 不是 64 位小写十六进制：{rel}={digest!r}")
    if document.get("fileCount") != len(files):
        problems.append(f"fileCount={document.get('fileCount')!r} 与 files 长度 {len(files)} 不符")
    recorded = document.get("treeSha256")
    try:
        recomputed = tree_digest([item for item in files if isinstance(item, dict)
                                  and "path" in item and "sha256" in item])
    except (TypeError, KeyError):
        recomputed = None
    if recorded != recomputed:
        problems.append(f"treeSha256={recorded!r} 与 files 重算的 {recomputed!r} 不符")

    lockfiles = document.get("lockfiles")
    if not isinstance(lockfiles, dict):
        problems.append("lockfiles 必须是一个对象（没有 Cargo.lock 就给空对象）")
    else:
        by_path = {item.get("path"): item.get("sha256") for item in files if isinstance(item, dict)}
        for rel, digest in lockfiles.items():
            if by_path.get(rel) != digest:
                problems.append(f"lockfiles[{rel!r}]={digest!r} 与 files 里的不符")
    return problems


def _diff_against_tree(document: dict, root: Path, skip_paths: tuple[Path, ...]) -> list[str]:
    root = Path(root).resolve()
    if not root.is_dir():
        raise SourceManifestError(f"不是源码树目录：{root}")
    recorded = {item["path"]: item["sha256"] for item in document.get("files") or []
                if isinstance(item, dict) and "path" in item}
    rebuilt = build_manifest(root, skip_paths=skip_paths)
    actual = {item["path"]: item["sha256"] for item in rebuilt["files"]}
    problems: list[str] = []
    missing = sorted(set(recorded) - set(actual))
    added = sorted(set(actual) - set(recorded))
    changed = sorted(rel for rel in set(recorded) & set(actual) if recorded[rel] != actual[rel])
    for label, items in (("清单有、树里没有", missing), ("树里有、清单没有", added),
                         ("内容变了", changed)):
        if items:
            shown = ", ".join(items[:10])
            more = f" …（共 {len(items)} 项）" if len(items) > 10 else ""
            problems.append(f"{label}：{shown}{more}")
    if not problems and rebuilt["treeSha256"] != document.get("treeSha256"):
        problems.append(
            f"逐条相同时树摘要仍不同：清单 {document.get('treeSha256')}，"
            f"重算 {rebuilt['treeSha256']}（摘要口径被改过？）"
        )
    return problems


def verify_manifest(path: Path, *, root: Path | None = None,
                    skip_paths: tuple[Path, ...] = ()) -> dict:
    """自洽 + （给了 ``root`` 时）与原树重算比对；任何不一致都抛错。"""
    document = load_manifest(path)
    problems = check_self_consistency(document)
    if root is not None:
        skip = tuple(skip_paths) + (Path(path).resolve(),)
        problems += _diff_against_tree(document, root, skip)
    if problems:
        raise SourceManifestError(f"{path} 校验失败：\n  - " + "\n  - ".join(problems))
    return document


# ---------------------------------------------------------------- 命令行


def command_write(args: argparse.Namespace) -> int:
    document = write_manifest(Path(args.root), Path(args.out), name=args.name,
                              verify=args.verify)
    print(json.dumps({
        "ok": True,
        "manifest": str(Path(args.out).resolve()),
        "name": document["name"],
        "fileCount": document["fileCount"],
        "treeSha256": document["treeSha256"],
        "lockfiles": document["lockfiles"],
    }, indent=2, ensure_ascii=False))
    print(f"[source-manifest] files={document['fileCount']} "
          f"treeSha256={document['treeSha256'][:16]}… -> {args.out}", file=sys.stderr)
    return 0


def command_verify(args: argparse.Namespace) -> int:
    document = verify_manifest(Path(args.manifest),
                               root=Path(args.root) if args.root else None)
    print(json.dumps({
        "ok": True,
        "manifest": str(Path(args.manifest).resolve()),
        "treeVerified": bool(args.root),
        "name": document["name"],
        "fileCount": document["fileCount"],
        "treeSha256": document["treeSha256"],
    }, indent=2, ensure_ascii=False))
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="source_manifest.py",
        description="源清单：源文件相对路径 + sha256、Cargo.lock 摘要、工具链版本；不声称 git 提交。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    write = subparsers.add_parser("write", help="生成清单并落盘")
    write.add_argument("--root", required=True, help="源码树根目录")
    write.add_argument("--out", required=True, help="清单落点（发布件里的路径）")
    write.add_argument("--name", help="清单里的名字（默认取树根目录名）")
    write.add_argument("--verify", action="store_true", help="落盘后重读一遍确认无损")
    write.set_defaults(func=command_write)

    verify = subparsers.add_parser("verify", help="校验清单（给 --root 时连源码树一起重算）")
    verify.add_argument("--manifest", required=True, help="清单文件")
    verify.add_argument("--root", help="源码树根目录（不给则只验自洽）")
    verify.set_defaults(func=command_verify)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return args.func(args)
    except SourceManifestError as error:
        print(f"[source-manifest] FAIL: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
