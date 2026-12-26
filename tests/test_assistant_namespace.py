# -*- coding: utf-8 -*-
"""助手命名空间的保留 id 护栏（S0）。

设计稿 `docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md` §4.6 的四道防线里，本文件
覆盖前两道（安装期拒绝 / 发现期跳过）与装配期的常量一致性：

- 唯一字符串属于 `pet/assistant/namespace.py`；
- `pet/catalog.py` 拥有**核心侧**的同名集合——核心模块不许 import 助手包（no-chat
  变体里两个包一起被排除，core 一旦反向依赖助手就会起不来），所以两边各有一份，
  由本文件钉住"逐元素一致"；
- 合法角色（`shenshen`）与任何普通 id 的行为**完全不变**：判据只有一条
  "是不是保留 id"，不做别的收紧。
"""

from __future__ import annotations

import pytest

from pet import catalog
from pet import pack_download as pd
from pet.assistant import namespace as asst_ns

SHA_OK = "a" * 64


# ------------------------------------------------------------------ 唯一常量
def test_namespace_constant_is_the_reserved_id():
    assert asst_ns.ASSISTANT_NAMESPACE == "assistant"
    assert asst_ns.RESERVED_CHARACTER_IDS == frozenset({"assistant"})
    assert asst_ns.is_reserved_character_id("assistant") is True
    assert asst_ns.is_reserved_character_id("shenshen") is False
    assert asst_ns.is_reserved_character_id("") is False


def test_core_and_assistant_reserved_sets_do_not_drift():
    """核心那份必须与助手那份逐元素相等（否则装得上、助手写不进，或反之）。"""
    assert catalog.RESERVED_CHARACTER_IDS == asst_ns.RESERVED_CHARACTER_IDS
    assert catalog.ASSISTANT_NAMESPACE == asst_ns.ASSISTANT_NAMESPACE


def test_scheduler_character_validator_still_accepts_the_reserved_id():
    """保留 id 只对"角色"这份身份关门；定时任务的 character 归属仍必须认它。

    助手发起的定时任务 `character="assistant"` 走的是 scheduler 的
    `valid_character_id`（`pet/scheduler/model.py`），那条判据**不能**被保留集连坐，
    否则助手建的定时任务全部创建失败。
    """
    from pet.scheduler.model import valid_character_id

    assert valid_character_id(asst_ns.ASSISTANT_NAMESPACE) is True
    assert valid_character_id("shenshen") is True


# ------------------------------------------------------------------ 发现期
def test_selectable_character_rejects_only_reserved_ids():
    assert catalog.is_selectable_character_id("shenshen") is True
    assert catalog.is_selectable_character_id("some_user_pack") is True
    assert catalog.is_selectable_character_id("assistant") is False
    assert catalog.is_selectable_character_id("") is False
    assert catalog.is_selectable_character_id(None) is False


def test_list_available_characters_skips_a_reserved_external_dir(tmp_path, monkeypatch):
    """外部目录里真出现 `assistant/`（老版本装过/用户手放）时不许进切换列表。"""
    reserved_dir = tmp_path / "characters" / "assistant" / "videos"
    reserved_dir.mkdir(parents=True)
    (reserved_dir / "idle.webm").write_bytes(b"x")
    normal_dir = tmp_path / "characters" / "mypack" / "videos"
    normal_dir.mkdir(parents=True)
    (normal_dir / "idle.webm").write_bytes(b"x")
    monkeypatch.setattr(catalog, "external_character_dirs", lambda: [tmp_path / "characters"])

    ids = catalog.list_available_characters()

    assert "assistant" not in ids
    assert "mypack" in ids
    assert "shenshen" in ids  # 内置角色照旧


def test_list_available_characters_unchanged_for_normal_ids(monkeypatch):
    monkeypatch.setattr(catalog, "external_character_dirs", lambda: [])
    assert catalog.list_available_characters() == list(catalog.CHARACTERS)


# ------------------------------------------------------------------ 安装期
def _registry(**over):
    base = {
        "schema": 1,
        "packs": [{
            "id": "shenshen", "name": "深深", "variant": "base", "version": "2.0.0",
            "canvas": [640, 360], "pipeline": "unblend-white-v6",
            "format": "lossless-frame-v1", "app_min": "4.4.0",
            "parts": [{
                "name": "core",
                "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
                "bytes": 100, "sha256": SHA_OK,
            }],
        }],
    }
    base.update(over)
    return base


def test_registry_accepts_a_normal_pack_id():
    packs = pd.parse_registry(_registry())
    assert packs[0].id == "shenshen"


def test_registry_rejects_the_reserved_pack_id():
    """注册表里出现 `assistant` 必须在**解析阶段**就拒（安装目录会带上它）。"""
    with pytest.raises(pd.RegistryError) as excinfo:
        pd.parse_registry(_registry(packs=[{
            "id": "assistant", "name": "助手", "variant": "base", "version": "1.0.0",
            "canvas": [640, 360], "pipeline": "unblend-white-v6",
            "format": "lossless-frame-v1", "app_min": "4.4.0",
            "parts": [{
                "name": "core",
                "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
                "bytes": 100, "sha256": SHA_OK,
            }],
        }]))
    assert "保留" in str(excinfo.value) or "reserved" in str(excinfo.value).lower()


def test_local_part_filename_rejects_the_reserved_id():
    """本地安装的 id 来自文件名，同一个保留集也必须在这里关门。"""
    from pet.character_packs_page import _parse_part_filename
    from pathlib import Path

    assert _parse_part_filename(Path("shenshen-2.0.0-base-640x360.extra3.zip")) == (
        "shenshen", "2.0.0-base-640x360")
    assert _parse_part_filename(Path("assistant-2.0.0-base-640x360.extra3.zip")) is None


# ------------------------------------------------------------------ 切换期
def test_switch_character_refuses_the_reserved_id():
    """`PetInstance.switch_character` 必须在使用保留 id 时**先退出**。

    用 `__new__` 造最小实例：本测试只关心"有没有写到配置"，不构造窗口。
    """
    from pet.app import PetInstance

    class _Cfg:
        def __init__(self):
            self.data = {"character": "shenshen"}
            self.saved = 0

        def get(self, key, default=None):
            return self.data.get(key, default)

        def set(self, key, value):
            self.data[key] = value

        def save(self):
            self.saved += 1

    inst = PetInstance.__new__(PetInstance)
    inst.win = None
    inst.config = _Cfg()

    inst.switch_character(asst_ns.ASSISTANT_NAMESPACE)

    assert inst.config.data["character"] == "shenshen"
    assert inst.config.saved == 0
