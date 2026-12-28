# -*- coding: utf-8 -*-
"""把构建产物按「无 webm、带版本号」规则暂存为对外发布的附件文件名。"""
from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

SOURCE_TO_RELEASE = {
    "dsh-pet-standalone-webm-chat-setup.exe": "dsh-pet-{version}-windows-x64-setup.exe",
    "dsh-pet-standalone-webm-chat-portable.zip": "dsh-pet-{version}-windows-x64-portable.zip",
    "dsh-pet-standalone-webm-setup.exe": "dsh-pet-{version}-windows-x64-pet-only-setup.exe",
    "dsh-pet-standalone-webm-portable.zip": "dsh-pet-{version}-windows-x64-pet-only-portable.zip",
    "dsh-pet-standalone-webm-chat-macos-arm64.zip": "dsh-pet-{version}-macos-arm64.zip",
    "dsh-pet-standalone-webm-macos-arm64.zip": "dsh-pet-{version}-macos-arm64-pet-only.zip",
    "dsh-pet-standalone-webm-chat-linux-x86_64.zip": "dsh-pet-{version}-linux-x86_64.zip",
    "dsh-pet-standalone-webm-linux-x86_64.zip": "dsh-pet-{version}-linux-x86_64-pet-only.zip",
}


def project_version(repo_root: Path) -> str:
    text = (repo_root / "pet" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
    if not match:
        raise SystemExit("无法从 pet/__init__.py 读取 __version__")
    return match.group(1)


def stage(source_dir: Path, out_dir: Path, version: str) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    staged: list[Path] = []
    for src_name, template in SOURCE_TO_RELEASE.items():
        src = source_dir / src_name
        if not src.is_file():
            continue
        dst = out_dir / template.format(version=version)
        shutil.copy2(src, dst)
        staged.append(dst)
    if not staged:
        raise SystemExit(f"{source_dir} 下没有找到任何可暂存的发布产物")
    return staged


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--version", default=None)
    args = parser.parse_args()
    version = args.version or project_version(Path(__file__).resolve().parents[1])
    for path in stage(args.source_dir, args.out_dir, version):
        print(path.as_posix())


if __name__ == "__main__":
    main()
