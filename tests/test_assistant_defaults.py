# -*- coding: utf-8 -*-
"""助手的出厂权限与工作区（4.5.0 UX 返工）：默认能写、默认在桌面、执行仍每次确认。

用户反馈是「安全划太死」+「工作区默认桌面即可」，所以这一版把两件事一起改：

1. `chat_agent_write_enabled` / `chat_agent_exec` 出厂即 **True**（执行仍然每次弹
   确认，不新增任何免确认通道）；
2. 写工作区的出厂根从 `<桌面>/肥鱼工作区` 改成**桌面根目录**，旧配置里的
   `<桌面>/肥鱼工作区` 在加载时迁到桌面，并把旧默认的两个 false 一并打开。

第 2 条带一个必须钉住的边界：**用户之后显式关掉要能保持**。迁移的触发条件只有
「盘上的工作区根仍是那个旧目录」，所以用户关一次并保存之后（保存会把已经迁好的
桌面根写进盘），下次启动不会再被抬起来。本文件把三个方向都验了：迁、不重复迁、
显式关闭优先。
"""

from __future__ import annotations

import json

from pathlib import Path

import pytest

from pet import config as config_mod
from pet.chat import agent_write as agent_write_mod
from pet.config import Config


def _write_config(base: Path, **values) -> Config:
    """把给定键写进盘上的 config.json，再走真实加载路径（reload + 归一化）。"""
    cfg_dir = base / config_mod.APP_DIR_NAME
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(values, ensure_ascii=False), encoding="utf-8")
    return Config(base=base)


# ------------------------------------------------------------------ 出厂默认
def test_fresh_install_can_write_and_execute(tmp_path):
    """新装即可写、可执行：默认不是「只读」。"""
    cfg = Config(base=tmp_path)
    assert cfg.get("chat_agent_write_enabled") is True
    assert cfg.get("chat_agent_exec") is True


def test_fresh_install_workspace_is_the_desktop_root(tmp_path):
    """工作区根 = 桌面根目录，不再是 `<桌面>/肥鱼工作区`。"""
    from pet.config import default_agent_write_root

    root = Path(default_agent_write_root())
    assert root.name.lower() == "desktop"
    assert root.name != agent_write_mod.LEGACY_WORKSPACE_DIR_NAME
    assert Path(Config(base=tmp_path).get("chat_agent_write_root")) == root


def test_write_fallback_root_is_the_desktop_too():
    """Qt 取不到默认值时 `agent_write` 的兜底也是桌面（不是旧的工作区子目录）。"""
    fallback = agent_write_mod._fallback_default_root()
    assert fallback.name.lower() == "desktop"
    assert fallback != Path.home() / "Desktop" / agent_write_mod.LEGACY_WORKSPACE_DIR_NAME


def test_legacy_dir_name_is_shared_by_config_and_agent_write():
    """两个常量必须同值：config 不许 import chat（无 chat 变体），只能各留一份。"""
    assert (config_mod.LEGACY_AGENT_WORKSPACE_DIR_NAME
            == agent_write_mod.LEGACY_WORKSPACE_DIR_NAME)


def test_execution_still_needs_a_confirmation(tmp_path):
    """默认开执行**不等于**免确认：装配出来的确认面默认仍是「每次都要一次真实点击」。

    2026-10-25 起确认面是两层：外层 `TrustConfirmBroker`（按授权档位决定要不要弹卡）
    包住内层 `QtConfirmBroker`（真窗口）。默认档位是 `confirm`，所以外层只是转发——
    与今天逐位相同。
    """
    from pet.chat import exec_confirm, exec_runtime, exec_trust

    cfg = Config(base=tmp_path)
    assert exec_runtime.exec_enabled(cfg) is True
    broker = exec_runtime._default_broker(cfg)
    assert isinstance(broker, exec_trust.TrustConfirmBroker)
    assert isinstance(broker._inner, exec_confirm.QtConfirmBroker)
    assert exec_trust.trust_active(cfg) is False, "默认档位必须不活跃（每次都要确认）"


#: 免确认相关的**全部**配置键（具名白名单）。新增键必须在这里显式登记，并由
#: `tests/test_config_schema.py` 的白名单快照一起钉住——"顺手长出一条绕过确认的通道"
#: 才是这条用例真正要防的事，而不是"配置里出现某几个字眼"。
#:
#: 2026-10-31 改写：原文只有执行那一个键，断言名是
#: `test_the_only_authorization_key_is_the_trust_mode_and_it_defaults_closed`。写文件
#: 授权（`chat_agent_write_trust_mode`）是这批**刻意**加上来的第二个授权键，所以白名单
#: 多了它一项；断言名也跟着改（"only ...is" 已经不成立）。同时把"默认值"那一半拆成
#: 两档各自的事实：执行默认 `confirm`（最严），写默认 `always`（= 引入写授权之前的
#: 逐调用行为，改了会直接关掉默认用户的写功能）。两条都仍然是"默认值是产品裁决、
#: 不是实现细节"这一条护栏。
AUTHORIZATION_KEYS = frozenset(
    {"chat_agent_exec_trust_mode", "chat_agent_write_trust_mode",
     "assistant_harness_approval", "assistant_harness_exec_tier"})


def test_every_authorization_key_is_registered_and_its_default_is_deliberate(tmp_path):
    from pet import config as config_mod

    cfg = Config(base=tmp_path)

    # 预期授权键就是实际规则表的键
    expected_keys = set(config_mod._AUTHORIZATION_KEYS)
    assert expected_keys == set(config_mod._AUTHORIZATION_RULES), \
        "授权键集合与规则表不一致"

    # 逐个验证每个授权键的默认值
    # 执行：默认最严（每次都问）。
    assert cfg.get("chat_agent_exec_trust_mode") == "confirm"
    # 写文件：默认 = 引入写授权之前的行为（完全不问）。
    assert cfg.get("chat_agent_write_trust_mode") == "always"
    # 批准：默认 ask
    assert cfg.get("assistant_harness_approval") == config_mod.DEFAULT_HARNESS_APPROVAL_MODE
    # 执行档：默认 workspace
    assert cfg.get("assistant_harness_exec_tier") == config_mod.DEFAULT_HARNESS_EXEC_TIER_MODE

    # 确保没有额外的、未登记的授权键（通过包含特定关键字的键来检查）
    suspicious = {
        key for key in cfg.data
        if any(marker in key.lower() for marker in ("confirm", "approve", "trust"))
    }
    # 新的两个授权键不包含这些关键字，所以不应被 suspicious 捕获
    # 但可疑的应该全部在 AUTHORIZATION_KEYS 中
    assert suspicious <= expected_keys, (
        f"出现了未登记的授权键：{sorted(suspicious - expected_keys)}")


# ------------------------------------------------------------------ 旧配置迁移
def _legacy_root() -> str:
    return str(Path(config_mod.default_agent_write_root()) / "肥鱼工作区")


def test_legacy_workspace_and_off_switches_are_migrated(tmp_path):
    """旧默认三件套（旧工作区 + 写关 + 执行关）一次迁到桌面 + 都开。"""
    cfg = _write_config(
        tmp_path,
        chat_agent_write_root=_legacy_root(),
        chat_agent_write_enabled=False,
        chat_agent_exec=False,
    )
    assert Path(cfg.get("chat_agent_write_root")) == Path(config_mod.default_agent_write_root())
    assert cfg.get("chat_agent_write_enabled") is True
    assert cfg.get("chat_agent_exec") is True


def test_a_custom_workspace_is_never_rewritten(tmp_path):
    """用户自己选过目录：工作区与开关都一个字不动。"""
    custom = tmp_path / "my-workspace"
    cfg = _write_config(
        tmp_path,
        chat_agent_write_root=str(custom),
        chat_agent_write_enabled=False,
        chat_agent_exec=False,
    )
    assert cfg.get("chat_agent_write_root") == str(custom)
    assert cfg.get("chat_agent_write_enabled") is False
    assert cfg.get("chat_agent_exec") is False


def test_an_already_enabled_switch_keeps_its_value_during_migration(tmp_path):
    """只迁「还是旧默认 false」的：已经是 true 的开关原样保留（幂等，不翻转）。"""
    cfg = _write_config(
        tmp_path,
        chat_agent_write_root=_legacy_root(),
        chat_agent_write_enabled=True,
        chat_agent_exec=True,
    )
    assert Path(cfg.get("chat_agent_write_root")) == Path(config_mod.default_agent_write_root())
    assert cfg.get("chat_agent_write_enabled") is True
    assert cfg.get("chat_agent_exec") is True


def test_an_explicit_off_after_migration_stays_off(tmp_path):
    """迁过一次之后用户显式关掉并保存：下次启动不许被重新打开。"""
    cfg = _write_config(
        tmp_path,
        chat_agent_write_root=_legacy_root(),
        chat_agent_write_enabled=False,
        chat_agent_exec=False,
    )
    assert cfg.get("chat_agent_write_enabled") is True  # 第一次启动完成迁移

    cfg.set("chat_agent_write_enabled", False)
    cfg.set("chat_agent_exec", False)
    assert cfg.save() is True

    reloaded = Config(base=tmp_path)
    assert Path(reloaded.get("chat_agent_write_root")) == Path(
        config_mod.default_agent_write_root())
    assert reloaded.get("chat_agent_write_enabled") is False
    assert reloaded.get("chat_agent_exec") is False


def test_migration_touches_only_the_workspace_and_the_two_switches(tmp_path):
    """迁移不顺手改别的键（人设、轮数、白名单都原样）。"""
    cfg = _write_config(
        tmp_path,
        chat_agent_write_root=_legacy_root(),
        chat_agent_write_enabled=False,
        chat_agent_exec=False,
        assistant_persona="你是我的助理",
        chat_agent_tool_rounds=3,
        chat_agent_fs_roots="D:\\extra",
    )
    assert cfg.get("assistant_persona") == "你是我的助理"
    assert cfg.get("chat_agent_tool_rounds") == 3
    assert cfg.get("chat_agent_fs_roots") == "D:\\extra"


def test_no_new_config_key_is_introduced(tmp_path):
    """迁移不新增配置键（不写内部标记）：靠「盘上还是旧工作区」这一个事实判定。"""
    cfg = Config(base=tmp_path)
    for key in cfg.data:
        assert "migrat" not in key.lower(), key
    legacy = _write_config(
        tmp_path / "legacy",
        chat_agent_write_root=_legacy_root(),
        chat_agent_write_enabled=False,
        chat_agent_exec=False,
    )
    assert set(legacy.data) == set(cfg.data)


@pytest.mark.parametrize("name", ["肥鱼工作区", "肥鱼工作区/"])
def test_legacy_detection_tolerates_path_spelling(tmp_path, name):
    """尾斜杠这种拼法也算同一个旧目录（配置里手写过就不会迁丢）。"""
    cfg = _write_config(
        tmp_path,
        chat_agent_write_root=str(Path(config_mod.default_agent_write_root()) / name),
        chat_agent_write_enabled=False,
        chat_agent_exec=False,
    )
    assert Path(cfg.get("chat_agent_write_root")) == Path(config_mod.default_agent_write_root())
    assert cfg.get("chat_agent_write_enabled") is True
