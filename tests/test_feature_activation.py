# -*- coding: utf-8 -*-
"""功能模块激活层（pet/feature_activation.py）回归。

钉住的语义（SPEC §4）：
- 一次性迁移判定：新装 vs 升级（有任一数据痕迹即升级，继承全模块）；
- 合法空列表是明确选择，绝不回退成全激活；
- 损坏/版本不认识/元素级损坏：保留原数据 + 保守全激活，不覆盖用户数据；
- 未知 ID 留在盘上但不进快照；
- 快照未冻结（测试/工具/独立设置进程）is_active 恒 True（旧行为默认不变）；
- write_enabled 只写盘（下次启动生效），不动本次快照。
"""
from __future__ import annotations

import json

import pytest

from pet import feature_activation as fa
from pet.config import Config
from pet.features import FEATURES, MIGRATION_BASELINE


@pytest.fixture(autouse=True)
def _reset_snapshot():
    fa.reset_snapshot_for_tests()
    yield
    fa.reset_snapshot_for_tests()


def _config(tmp_path) -> Config:
    return Config(tmp_path)


def _disk_payload(config: Config):
    return json.loads(config.path.read_text(encoding="utf-8")).get("feature_activation")


def test_new_install_gets_pure_core_and_persists(tmp_path):
    """期 5：新装默认纯核心（enabled=[]）；升级才继承全集。"""
    cfg = _config(tmp_path)
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset()  # PURE_CORE_FOR_NEW_INSTALL=True（期 5 落地）
    # 判定只进内存草稿（启动链不许有配置副作用），随下一次自然保存落盘
    assert not cfg.path.is_file()
    assert cfg.data["feature_activation"] == {"version": fa.CURRENT_VERSION, "enabled": []}
    assert cfg.save()
    assert _disk_payload(cfg) == {"version": fa.CURRENT_VERSION, "enabled": []}
    # 幂等：二次判定不重判（合法空列表绝不回退成全激活）
    fa.reset_snapshot_for_tests()
    frozen2 = fa.decide_and_freeze(cfg)
    assert frozen2 == frozenset()


def test_upgrade_with_existing_config_gets_baseline(tmp_path):
    cfg = _config(tmp_path)
    cfg.dir.mkdir(parents=True, exist_ok=True)
    cfg.path.write_text("{}", encoding="utf-8")  # 有 config.json 但无激活键 = 老用户
    cfg.reload()
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset(MIGRATION_BASELINE)


def test_upgrade_detected_by_slot_profile_without_main_config(tmp_path):
    cfg = _config(tmp_path)
    assert not cfg.path.is_file()
    cfg.dir.mkdir(parents=True, exist_ok=True)
    (cfg.dir / "config-slot-1.json").write_text("{}", encoding="utf-8")
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset(MIGRATION_BASELINE)


def test_decided_subset_is_frozen_verbatim(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("feature_activation", {"version": fa.CURRENT_VERSION, "enabled": ["weather"]})
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset({"weather"})
    assert fa.is_active("weather") is True
    assert fa.is_active("todo") is False


def test_legal_empty_list_never_falls_back_to_all(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("feature_activation", {"version": fa.CURRENT_VERSION, "enabled": []})
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset()
    assert all(fa.is_active(fid) is False for fid in FEATURES)


def test_unknown_ids_stay_on_disk_but_not_in_snapshot(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("feature_activation",
            {"version": fa.CURRENT_VERSION, "enabled": ["weather", "future-dlc"]})
    cfg.save()
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset({"weather"})
    # 未知 ID 保留在盘上（降级/再升级恢复用）
    assert "future-dlc" in _disk_payload(cfg)["enabled"]


@pytest.mark.parametrize("bad", ["garbage", 42, ["weather"], {"version": 99, "enabled": []},
                                 {"version": 1, "enabled": "weather"}])
def test_corrupt_value_preserves_disk_and_freezes_baseline(tmp_path, bad):
    cfg = _config(tmp_path)
    cfg.set("feature_activation", bad)
    cfg.save()
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset(MIGRATION_BASELINE)
    assert _disk_payload(cfg) == bad  # 原数据未被覆盖


def test_element_level_corruption_preserves_disk_and_freezes_baseline(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("feature_activation", {"version": 1, "enabled": ["weather", 3]})
    cfg.save()
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset(MIGRATION_BASELINE)
    assert _disk_payload(cfg)["enabled"] == ["weather", 3]


def test_unfrozen_snapshot_defaults_to_active():
    assert fa.snapshot() is None
    assert all(fa.is_active(fid) is True for fid in FEATURES)


def test_write_enabled_roundtrip_and_rejects_unknown(tmp_path):
    cfg = _config(tmp_path)
    assert fa.write_enabled(cfg, ["todo", "weather", "todo"]) is True
    assert _disk_payload(cfg) == {"version": fa.CURRENT_VERSION, "enabled": ["todo", "weather"]}
    # 写盘不动本次快照（重启才生效）
    assert fa.snapshot() is None
    assert fa.write_enabled(cfg, ["not-a-feature"]) is False
    assert _disk_payload(cfg)["enabled"] == ["todo", "weather"]


def test_write_enabled_allows_legal_empty_list(tmp_path):
    cfg = _config(tmp_path)
    assert fa.write_enabled(cfg, []) is True
    assert _disk_payload(cfg) == {"version": fa.CURRENT_VERSION, "enabled": []}


def test_pending_enabled_previews_disk_or_baseline(tmp_path):
    cfg = _config(tmp_path)
    assert fa.pending_enabled(cfg) == list(MIGRATION_BASELINE)  # 未判定 → 基线预览
    cfg.set("feature_activation", {"version": fa.CURRENT_VERSION, "enabled": ["todo"]})
    assert fa.pending_enabled(cfg) == ["todo"]
    cfg.set("feature_activation", {"version": 1, "enabled": ["todo", 3]})
    assert fa.pending_enabled(cfg) == list(MIGRATION_BASELINE)  # 损坏 → 基线预览


def test_reload_picks_up_disk_value_and_null_means_undecided(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("feature_activation", {"version": fa.CURRENT_VERSION, "enabled": ["weather"]})
    cfg.save()
    cfg2 = _config(tmp_path)
    assert cfg2.data["feature_activation"] == {"version": fa.CURRENT_VERSION,
                                               "enabled": ["weather"]}
    # 显式 null（NULL 接受键）= 撤成未判定
    raw = json.loads(cfg2.path.read_text(encoding="utf-8"))
    raw["feature_activation"] = None
    cfg2.path.write_text(json.dumps(raw), encoding="utf-8")
    cfg2.reload()
    assert cfg2.data["feature_activation"] is None


def test_initial_data_has_undecided_default(tmp_path):
    assert _config(tmp_path).data["feature_activation"] is None


def test_settings_process_prefers_main_process_snapshot_env(tmp_path, monkeypatch):
    """独立设置进程：盘上未判定时吃主进程透传的快照环境变量（盲审存疑 B）——
    空串 = 纯核心（与未设置可区分）；有值按其冻结；未设置才走自己的判定。"""
    cfg = _config(tmp_path)
    cfg.dir.mkdir(parents=True, exist_ok=True)
    # ① 主进程判了纯核心（空串）：设置进程同样纯核心
    monkeypatch.setenv(fa.ENV_FEATURE_SNAPSHOT, "")
    fa.freeze_for_settings_process(cfg)
    assert fa.snapshot() == frozenset()
    # ② 主进程快照子集：按子集冻结
    fa.reset_snapshot_for_tests()
    monkeypatch.setenv(fa.ENV_FEATURE_SNAPSHOT, "weather,todo")
    fa.freeze_for_settings_process(cfg)
    assert fa.snapshot() == frozenset({"weather", "todo"})
    # ③ 无透传 + 全新空目录：自己的判定 = 新装纯核心
    fa.reset_snapshot_for_tests()
    monkeypatch.delenv(fa.ENV_FEATURE_SNAPSHOT, raising=False)
    fa.freeze_for_settings_process(cfg)
    assert fa.snapshot() == frozenset()
    # ④ 无透传 + 老用户痕迹（slot 档案）：自己的判定 = 迁移基线
    fa.reset_snapshot_for_tests()
    (cfg.dir / "config-slot-1.json").write_text("{}", encoding="utf-8")
    fa.freeze_for_settings_process(cfg)
    assert fa.snapshot() == frozenset(MIGRATION_BASELINE)


def test_snapshot_env_value_roundtrip():
    """主进程侧透传串：未冻结 None；冻结后序列化可被设置进程解析。"""
    assert fa.snapshot_env_value() is None
    fa.freeze_snapshot_for_tests([])
    assert fa.snapshot_env_value() == ""
    fa.freeze_snapshot_for_tests(["weather", "todo"])
    assert fa.snapshot_env_value() == "todo,weather"


def test_pending_preview_follows_effective_decision_not_baseline(tmp_path):
    """功能页预览与有效判定同源：新装（冻结纯核心）预览必须是空——否则
    功能页显示全模块勾选，一次保存就把全激活写进盘（复审补漏）。"""
    cfg = _config(tmp_path)
    cfg.dir.mkdir(parents=True, exist_ok=True)
    # 新装：主进程判定并冻结纯核心 → 预览纯核心（修复前：预览=迁移基线全开）
    fa.decide_and_freeze(cfg)
    assert fa.pending_enabled(cfg) == []
    # 升级：冻结迁移基线 → 预览全模块
    fa.reset_snapshot_for_tests()
    cfg2 = _config(tmp_path / "upg")
    cfg2.dir.mkdir(parents=True, exist_ok=True)
    cfg2.path.write_text("{}", encoding="utf-8")
    cfg2.reload()
    fa.decide_and_freeze(cfg2)
    assert fa.pending_enabled(cfg2) == list(MIGRATION_BASELINE)
    # 未冻结（工具/测试上下文）：沿用迁移基线预览（旧行为不变）
    fa.reset_snapshot_for_tests()
    assert fa.pending_enabled(_config(tmp_path / "raw")) == list(MIGRATION_BASELINE)


# ---------------------------------------------------------- v1 → v2 迁移（4.5.0）
#: 实机回归的真实用户数据：升级到 4.5.0 之前盘上那份 ``feature_activation``
#: （``%APPDATA%/dsh-pet-standalone/config.json``，version 1，16 个模块）。
#: 它里面**没有** assistant——那是 4.5.0 才出现的模块，v1 时代的配置不可能有。
V1_ENABLED: tuple[str, ...] = (
    "weather", "divination", "todo", "festival", "voice", "music", "chat",
    "file_interpret", "vision", "proactive", "agent_link", "dynamic_island",
    "quick_launch", "stream_capture", "cross_screen", "system_tools",
)


def _v1_config(tmp_path, enabled=None) -> Config:
    """盘上落一份真实的 v1 已判定配置（老用户升级前的样子）。"""
    cfg = _config(tmp_path)
    picked = V1_ENABLED if enabled is None else enabled
    cfg.set("feature_activation", {"version": 1, "enabled": list(picked)})
    assert cfg.save()
    return cfg


def _disk_enabled(config: Config) -> list[str]:
    return list(_disk_payload(config)["enabled"])


def test_v1_config_gains_modules_introduced_after_v1(tmp_path):
    """实机回归：老用户升级到 4.5.0 后右键菜单里没有「肥鱼助手」。

    根因是「版本一致就原样采信」——v1 列表永远不会有 assistant，菜单投影就把它
    过滤掉。迁移只补 4.5.0 新增的模块，其余一项不动。
    """
    cfg = _v1_config(tmp_path)
    frozen = fa.decide_and_freeze(cfg)
    assert "assistant" in frozen, "老用户 v1 配置迁移后仍没有肥鱼助手"
    assert frozen == frozenset([*V1_ENABLED, "assistant"])
    assert fa.is_active("assistant") is True  # chat 也开着 → 硬依赖满足


def test_v1_migration_does_not_reopen_modules_the_user_turned_off(tmp_path):
    """用户 v1 里主动关掉的模块（这里删掉 music）保持关闭——迁移不做「顺手补齐」。"""
    user_enabled = tuple(fid for fid in V1_ENABLED if fid != "music")
    cfg = _v1_config(tmp_path, user_enabled)
    frozen = fa.decide_and_freeze(cfg)
    assert "music" not in frozen
    assert frozen == frozenset([*user_enabled, "assistant"])
    assert fa.is_active("music") is False


def test_v1_migration_is_idempotent_when_module_already_listed(tmp_path):
    """v1 列表里已经有 assistant（手改/灰度写过）：不重复追加。"""
    cfg = _v1_config(tmp_path, [*V1_ENABLED, "assistant"])
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset([*V1_ENABLED, "assistant"])
    assert list(cfg.data["feature_activation"]["enabled"]).count("assistant") == 1
    assert fa.pending_enabled(cfg).count("assistant") == 1


def test_v1_migration_draft_is_not_written_to_disk(tmp_path):
    """迁移只进内存草稿（随下一次自然保存落盘）：启动链零配置副作用。"""
    cfg = _v1_config(tmp_path)
    fa.decide_and_freeze(cfg)
    assert _disk_payload(cfg) == {"version": 1, "enabled": list(V1_ENABLED)}
    assert cfg.data["feature_activation"]["version"] == fa.CURRENT_VERSION
    assert cfg.save()
    assert _disk_payload(cfg) == {"version": fa.CURRENT_VERSION,
                                  "enabled": [*V1_ENABLED, "assistant"]}


def test_unknown_future_version_is_not_migrated_and_not_overwritten(tmp_path):
    """version 3（未来版本）：仍走「不认识 → 保守全模块、不覆盖用户数据」，且不迁移。"""
    cfg = _config(tmp_path)
    payload = {"version": 3, "enabled": list(V1_ENABLED)}
    cfg.set("feature_activation", payload)
    assert cfg.save()
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset(MIGRATION_BASELINE)
    assert _disk_payload(cfg) == payload              # 盘上一个字节不动
    assert cfg.data["feature_activation"] == payload  # 内存草稿也不覆盖


def test_v1_pure_core_gets_new_module_listed_but_still_inactive(tmp_path):
    """v1 里用户明确关掉了全部模块：迁移照旧只补新模块，但它在运行期仍是不可用。

    这是刻意的取舍（不按「空列表就跳过迁移」开特例）：老模块一个都不许被重开，
    而新模块只是**出现在启用集合里**——assistant 硬依赖 chat，chat 没开它就无法
    激活，菜单/服务/执行层都看不到它，所以纯核心用户的实际行为不变。
    """
    cfg = _v1_config(tmp_path, [])
    frozen = fa.decide_and_freeze(cfg)
    assert frozen == frozenset({"assistant"})
    assert fa.is_active("assistant") is False
    assert all(fa.is_active(fid) is False for fid in FEATURES)


def test_introduced_after_v1_is_registered_for_every_post_v1_module():
    """机器守卫：以后新增模块必须同时登记，否则老用户永远看不到它。

    三张表必须对齐：
    - 登记的 id 真实存在（``INTRODUCED_AFTER_V1 ⊆ FEATURES``）；
    - 它们确实属于「升级用户继承」的那一半（``⊆ MIGRATION_BASELINE``）——只在迁移
      里补、不在基线里补，会让「盘上未判定的升级用户」（走基线）和「v1 已判定的
      升级用户」（走迁移）拿到两套不同的集合；
    - 基线减去新增 == v1 时代的 16 个 id：新模块被塞进基线却忘了登记，这里必红。
    """
    from pet.features import INTRODUCED_AFTER_V1

    assert set(INTRODUCED_AFTER_V1) <= set(FEATURES)
    assert set(INTRODUCED_AFTER_V1) <= set(MIGRATION_BASELINE), (
        "INTRODUCED_AFTER_V1 里有模块不在 MIGRATION_BASELINE：未判定的升级用户"
        "（走基线）拿不到它，v1 已判定的用户却拿到了")
    assert set(MIGRATION_BASELINE) - set(INTRODUCED_AFTER_V1) == set(V1_ENABLED), (
        "MIGRATION_BASELINE 里出现了既不属于 v1 时代、也没登记进 "
        "INTRODUCED_AFTER_V1 的模块：v1 已判定的老用户迁移后永远看不到它")


def test_v1_migration_keeps_hard_dependency_semantics(tmp_path):
    """迁移只把 assistant 放进启用集合；chat 关着时它照样不可用（硬依赖口径不变）。"""
    no_chat = tuple(fid for fid in V1_ENABLED if fid != "chat")
    cfg = _v1_config(tmp_path / "nochat", no_chat)
    frozen = fa.decide_and_freeze(cfg)
    assert "assistant" in frozen
    assert fa.is_active("assistant") is False, "chat 关着时 assistant 不许可用"


def test_pending_enabled_previews_migrated_v1_set(tmp_path):
    """功能页「下次启动」预览与迁移结果同源：含 assistant、不含用户关掉的 music。"""
    user_enabled = tuple(fid for fid in V1_ENABLED if fid != "music")
    cfg = _v1_config(tmp_path, user_enabled)
    pending = fa.pending_enabled(cfg)
    assert "assistant" in pending
    assert "music" not in pending
    assert set(pending) == {*user_enabled, "assistant"}
    assert _disk_payload(cfg) == {"version": 1, "enabled": list(user_enabled)}


def test_settings_process_freezes_migrated_v1_set(tmp_path):
    """独立设置进程读盘那一路也要迁移——否则设置页把 assistant 当未启用，
    用户一存盘反而把它从盘上抹掉。"""
    user_enabled = tuple(fid for fid in V1_ENABLED if fid != "music")
    cfg = _v1_config(tmp_path, user_enabled)
    fa.freeze_for_settings_process(cfg)
    snap = fa.snapshot()
    assert snap is not None
    assert "assistant" in snap
    assert "music" not in snap
    assert snap == frozenset([*user_enabled, "assistant"])
    # 设置进程不写盘（落盘是主进程启动判定的职责）
    assert _disk_enabled(cfg) == list(user_enabled)
