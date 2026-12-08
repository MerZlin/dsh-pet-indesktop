"""``petcore/dlc/model.py`` 统一 DLC 清单模型、旧索引兼容与状态徽标测试。"""

from __future__ import annotations

import json

import pytest

from petcore.dlc import model

SHA_A = "a" * 64
SHA_B = "b" * 64


def test_parse_unified_schema_and_all_kinds() -> None:
    payload = {
        "schema": 1,
        "generated_at": "2026-12-01T12:00:00Z",
        "items": [
            {
                "id": "shenshen",
                "kind": "character_pack",
                "name": "咲恋",
                "version": "1.0.0",
                "filename": "shenshen-1.zip",
                "size": 100,
                "sha256": SHA_A,
                "urls": ["https://github.com/MerZlin/Animations/releases/download/packs-v1/shenshen-1.zip"],
            },
            {
                "id": "llama-cpp",
                "kind": "local_llm_runtime",
                "name": "llama.cpp",
                "version": "b12397",
                "filename": "llama.zip",
                "size": 200,
                "sha256": SHA_A,
                "platforms": ["windows"],
                "urls": ["https://github.com/ggml-org/llama.cpp/releases/download/b12397/llama.zip"],
            },
            {
                "id": "qwen35",
                "kind": "local_llm_model",
                "name": "Qwen3.5 Flash",
                "version": "1.0.0",
                "files": [
                    {
                        "filename": "qwen.gguf",
                        "size": 300,
                        "sha256": SHA_A,
                        "urls": ["https://modelscope.cn/models/x/y/resolve/master/qwen.gguf"],
                    },
                    {
                        "filename": "mmproj.gguf",
                        "size": 50,
                        "sha256": SHA_B,
                        "urls": ["https://hf-mirror.com/x/y/resolve/main/mmproj.gguf"],
                    },
                ],
            },
            {
                "id": "future-dlc",
                "kind": "future_vr_mode",
                "name": "未来模式",
                "version": "0.1.0",
                "filename": "future.zip",
                "size": 10,
                "sha256": SHA_A,
                "urls": ["https://github.com/x/y/releases/download/v1/future.zip"],
            },
        ],
    }
    index = model.parse_dlc_index(payload)
    assert index.schema == 1
    assert index.from_legacy_packs is False
    assert [item.id for item in index.items] == ["shenshen", "llama-cpp", "qwen35", "future-dlc"]
    assert index.by_id("shenshen").meta["character"] == "shenshen"
    assert index.by_id("llama-cpp").platforms == ("win32",)
    assert index.by_id("qwen35").total_size == 350
    assert index.by_id("qwen35").category_group == "local_llm"
    assert index.by_id("future-dlc").known_kind is False


def test_adapt_legacy_packs_index() -> None:
    legacy = {
        "schema": 1,
        "packs": [
            {
                "id": "blue-fish",
                "name": "蓝胖鱼",
                "version": "2",
                "filename": "blue-fish-2.zip",
                "size": 1234,
                "sha256": SHA_A,
                "character": "big_fish",
                "urls": ["https://github.com/x/y/releases/download/v2/blue-fish-2.zip"],
                "notes": "旧格式兼容",
            }
        ],
    }
    index = model.parse_dlc_index(json.dumps(legacy))
    assert index.from_legacy_packs is True
    assert len(index.items) == 1
    item = index.items[0]
    assert item.kind == model.KIND_CHARACTER_PACK
    assert item.meta["character"] == "big_fish"
    assert item.summary == "旧格式兼容"


def test_version_comparison_handles_semver_ints_and_builds() -> None:
    assert model.compare_versions("1", "2") == -1
    assert model.compare_versions("1.0.0", "1.1.0") == -1
    assert model.compare_versions("1.2.0", "1.2") == 0
    assert model.compare_versions("b12397", "b12500") == -1
    assert model.compare_versions("b12500", "b12397") == 1
    assert model.compare_versions("", "1.0.0") == -1


def test_evaluate_state_and_count_badge() -> None:
    payload = {
        "schema": 1,
        "items": [
            {
                "id": "new-item",
                "kind": "character_pack",
                "name": "新角色",
                "version": "1.0.0",
                "filename": "n.zip",
                "size": 10,
                "sha256": SHA_A,
                "urls": ["https://github.com/x/y/n.zip"],
            },
            {
                "id": "seen-item",
                "kind": "content_mod",
                "name": "已浏览内容包",
                "version": "1.0.0",
                "filename": "s.zip",
                "size": 10,
                "sha256": SHA_A,
                "urls": ["https://github.com/x/y/s.zip"],
            },
            {
                "id": "upd-item",
                "kind": "standalone_dlc",
                "name": "待更新游戏",
                "version": "2.0.0",
                "filename": "u.zip",
                "size": 10,
                "sha256": SHA_A,
                "urls": ["https://github.com/x/y/u.zip"],
            },
            {
                "id": "win-only",
                "kind": "local_llm_runtime",
                "name": "Windows 运行时",
                "version": "b1",
                "filename": "r.zip",
                "size": 10,
                "sha256": SHA_A,
                "platforms": ["win32"],
                "urls": ["https://github.com/x/y/r.zip"],
            },
            {
                "id": "future-core",
                "kind": "feature_mod",
                "name": "高版本扩展",
                "version": "1.0.0",
                "min_core_version": ">=99.0.0",
                "filename": "f.zip",
                "size": 10,
                "sha256": SHA_A,
                "urls": ["https://github.com/x/y/f.zip"],
            },
            {
                "id": "future-kind",
                "kind": "unknown_kind_v9",
                "name": "未知类型",
                "version": "1.0.0",
                "filename": "k.zip",
                "size": 10,
                "sha256": SHA_A,
                "urls": ["https://github.com/x/y/k.zip"],
            },
        ],
    }
    index = model.parse_dlc_index(payload)
    installed = {"upd-item": {"version": "1.0.0"}}
    seen = {"seen-item"}

    assert (
        model.evaluate_item_state(index.by_id("new-item"), None, seen_ids=seen, platform="win32").state
        == model.STATE_NEW
    )
    assert (
        model.evaluate_item_state(index.by_id("seen-item"), None, seen_ids=seen, platform="win32").state
        == model.STATE_AVAILABLE
    )
    assert (
        model.evaluate_item_state(index.by_id("upd-item"), installed["upd-item"], seen_ids=seen, platform="win32").state
        == model.STATE_UPDATE
    )
    assert (
        model.evaluate_item_state(index.by_id("win-only"), None, seen_ids=seen, platform="linux").state
        == model.STATE_UNSUPPORTED
    )
    assert (
        model.evaluate_item_state(index.by_id("future-core"), None, seen_ids=seen, core_version="0.5.0").state
        == model.STATE_INCOMPATIBLE
    )
    assert (
        model.evaluate_item_state(index.by_id("future-kind"), None, seen_ids=seen, core_version="0.5.0").state
        == model.STATE_INCOMPATIBLE
    )

    # new-item(1) + win-only(1, unseen on win32) + upd-item(1); future-* 不算进角标
    new_cnt, upd_cnt = model.count_badge(index, installed, seen, core_version="0.5.0", platform="win32")
    assert (new_cnt, upd_cnt) == (2, 1)


def test_all_bad_entries_raise() -> None:
    with pytest.raises(ValueError):
        model.parse_dlc_index({"schema": 1, "items": [{"id": "Bad ID!", "kind": "character_pack"}]})
