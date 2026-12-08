"""``scripts/build_dlc_index.py`` 清单发布工具链与旧索引同步导出测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts import build_dlc_index


def test_build_dlc_index_subcommands_validate_and_legacy_export(tmp_path: Path) -> None:
    char_zip = tmp_path / "demo-1.0.0.zip"
    char_zip.write_bytes(b"PK\x03\x04char-content")
    game_zip = tmp_path / "game-1.0.0.zip"
    game_zip.write_bytes(b"PK\x03\x04game-content")

    index_path = tmp_path / "dlc-index.json"
    legacy_path = tmp_path / "packs-index.json"

    rc1 = build_dlc_index.main(
        [
            "add-character",
            "--index",
            str(index_path),
            "--id",
            "demo",
            "--name",
            "演示角色",
            "--version",
            "1.0.0",
            "--file",
            str(char_zip),
            "--base-url",
            "https://github.com/MerZlin/Animations/releases/download/packs-v1/",
            "--export-legacy-packs",
            str(legacy_path),
        ]
    )
    assert rc1 == 0

    rc2 = build_dlc_index.main(
        [
            "add-standalone",
            "--index",
            str(index_path),
            "--id",
            "demo-game",
            "--name",
            "小游戏",
            "--version",
            "1.0.0",
            "--file",
            str(game_zip),
            "--base-url",
            "https://github.com/MerZlin/Animations/releases/download/packs-v1/",
            "--preserve-path",
            "save.json",
            "--export-legacy-packs",
            str(legacy_path),
        ]
    )
    assert rc2 == 0

    rc3 = build_dlc_index.main(["validate", "--index", str(index_path)])
    assert rc3 == 0

    dlc_data = json.loads(index_path.read_text(encoding="utf-8"))
    assert len(dlc_data["items"]) == 2
    legacy_data = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert [p["id"] for p in legacy_data["packs"]] == ["demo"]
