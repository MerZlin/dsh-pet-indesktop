# -*- coding: utf-8 -*-
"""周期气泡朗读（``self_talk_periodic_speak``）设置闭环的聚焦回归（4.5.0 收口）。

背景：issue #347 的运行时接线只做了一半——周期那一拍确实会把显示的同一句送进
音频通道（``pet/voice/self_talk.py`` 的 ``on_periodic_self_talk``），但那个开关
**只有这段运行时代码读它**：

- 不在 ``Config._initial_data()`` 的出厂默认里；
- 不在 ``Config.reload()`` 的读回白名单里；
- 不在 ``pet_profiles.PER_PET_SETTING_KEYS``（每宠键集）里；
- 设置页没有任何一行能碰到它。

后果不是"少一个设置项"，而是三件更糟的事：① 用户无法打开它（只能手改
配置文件）；② 手改生效一次，下一次 ``Config.reload()`` 读不回内存（键不在
白名单），跨重启彻底回落到关闭；③ 没人钉住"关着时真的一声不响"。

本文件钉四件事（全部在公开 seam 上，不断言私有调用顺序）：

1. **默认与作用域**：出厂默认关闭；键在每宠键集里（与点击台词朗读
   ``self_talk_speak_enabled`` 同族同作用域——周期气泡说的是这只宠自己的台词，
   音量与通道是进程级，台词内容是每宠的，所以开关也必须是每宠的）；
2. **持久化**：设置页那条写盘路径（``SlotRoutedConfig``）保存 → **全新的**
   ``Config``（等价于重启）读回同一个值；``reload()`` 不把它丢回关闭；
3. **设置面**：只在「互动 · 自言自语」标签里**加一行**——voice 模块未激活时
   整行不出现（与既有「点击台词朗读」同一条规则）；「气泡自言自语」关着时这一行
   跟着收起（没有气泡就没有"念这一拍"）；保存真的写回这个键；
4. **运行时闸**：开关关着时周期那一拍零朗读，开着时念的仍是屏幕上那句
   （正向对照，证明负向断言不是空过的）。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from pet import pet_profiles
from pet.config import Config
from pet.voice import self_talk as self_talk_voice

KEY = "self_talk_periodic_speak"


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _clean_process_state():
    """免打扰是进程级状态：本文件不碰它，但也不许被别的用例的残留拖红。"""
    from pet import feature_activation as fa
    from pet import quiet_mode

    fa.reset_snapshot_for_tests()
    quiet_mode.reset_shared_quiet_state()
    yield
    fa.reset_snapshot_for_tests()
    quiet_mode.reset_shared_quiet_state()


# ============================================================ 1. 默认值 / 作用域


def test_the_switch_ships_off_and_the_key_exists_at_all(tmp_path):
    """出厂默认关闭，且键真的在 ``_initial_data()`` 里（否则 reload 读不回来）。"""
    defaults = Config._initial_data()

    assert defaults[KEY] is False, "周期气泡 20–60 秒一拍，默认开等于持续打扰（issue #347 的取舍）"

    cfg = Config(base=tmp_path)
    assert cfg.get(KEY) is False
    assert cfg.get(KEY, "缺省探针") is False, "读到的必须是真值 False，不是回落参数"


def test_the_key_is_per_pet_like_the_click_speak_switch(tmp_path):
    """每宠作用域：与 ``self_talk_speak_enabled`` 同族同口径（台词本身是每宠的）。

    同时钉住 overlay 拓扑的逐宠取源集：``PER_SLOT_SETTING_KEYS`` 是
    ``PER_PET_SETTING_KEYS`` 派生出来的，所以两个集合必须一起包含它——只登记其中
    一个，overlay 下的子宠就会读到主配置的缺省值（开关看起来"没反应"）。
    """
    from pet import overlay_spawn_state

    assert "self_talk_speak_enabled" in pet_profiles.PER_PET_SETTING_KEYS
    assert KEY in pet_profiles.PER_PET_SETTING_KEYS
    assert KEY in overlay_spawn_state.PER_SLOT_SETTING_KEYS

    # 每宠键的唯一真值是档案：全局身份保存时不许把它写进 config.json（双真值）。
    cfg = Config(base=tmp_path)
    cfg.set(KEY, True)
    assert cfg.save() is True
    raw = json.loads(cfg.path.read_text(encoding="utf-8"))
    assert KEY not in raw, "每宠键落进主配置 = 第二份真值（与 PER_PET_KEYS 的既有契约相反）"


# ============================================================ 2. 持久化往返


def test_saving_a_slot_profile_survives_a_restart(tmp_path):
    """设置页那条写盘路径（``SlotRoutedConfig``）→ 全新 ``Config`` 读回同一个值。

    "全新 Config" 等价于重启：磁盘上没有的值就是没有，内存残留不会帮忙。
    """
    from pet.settings_slot_config import SlotRoutedConfig

    def route(slot: int) -> SlotRoutedConfig:
        return SlotRoutedConfig(
            Config(base=tmp_path, instance_id=f"slot-{slot}"),
            Config(base=tmp_path),
            slot,
        )

    writer = route(1)
    writer.set(KEY, True)
    assert writer.save() is True

    fresh = route(1)
    assert fresh.get(KEY) is True, "重启后读不回 = 这个开关只在本次进程里活"


def test_reload_reads_the_value_back_from_the_profile(tmp_path):
    """重启（新 ``Config``）与 ``reload()`` 都必须读到档案里那个值。

    这正是缺陷的原始形状：键不在出厂默认与读回白名单里，新的 ``Config`` 从
    ``_initial_data()`` 起步、reload 又不复制它，于是用户刚打开的开关在下次启动
    时**静默变回关闭**。反向那一半同样要钉住：``reload()`` 要跟上磁盘，不许把上一次
    的内存值当成"磁盘还是这样"。
    """
    config_dir = Config(base=tmp_path).dir
    assert pet_profiles.write_profile_settings(config_dir, 5, {KEY: True}).ok

    cfg = Config(base=tmp_path, instance_id="slot-5")
    assert cfg.get(KEY) is True, "重启（新 Config）读不回磁盘上的值 = 开关只在本次进程里活"

    assert pet_profiles.write_profile_settings(config_dir, 5, {KEY: False}).ok
    assert cfg.reload() is True
    assert cfg.get(KEY) is False, "reload 要跟上磁盘，不许留着上一次的值"


@pytest.mark.parametrize("dirty, expected", [
    ("false", False),
    ("0", False),
    ("off", False),
    ("yes", True),
    # 数字 1 **不算开**：``_bool_or_default`` 只认 bool 与 true 类字符串（全仓库同一个
    # 口径，见 config.py 的同名函数）——手改配置时把 true 写成 1 不会意外打开功能。
    (1, False),
])
def test_hand_written_values_normalize_to_a_real_bool(tmp_path, dirty, expected):
    """手改的脏值按 ``_bool_or_default`` 归一：字符串 ``"false"`` 不许被当成开。"""
    profile = pet_profiles.slot_profile_path(Config(base=tmp_path).dir, 4)
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(json.dumps({"version": 4, KEY: dirty}), encoding="utf-8")

    cfg = Config(base=tmp_path, instance_id="slot-4")
    assert cfg.get(KEY) is expected


# ============================================================ 3. 设置面


@pytest.fixture
def dialog(tmp_path, monkeypatch):
    import pet.modern_settings_dialog as settings_mod

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dlg = settings_mod.ModernSettingsDialog(Config(tmp_path), include_ai=True)
    yield dlg
    dlg.close()


def _row(dialog, key: str):
    from pet.modern_settings_dialog import SettingRow

    return dialog.findChild(SettingRow, f"settingRow_{key}")


def _self_talk_tabs(dialog):
    from pet.settings_widgets import SettingsTabContainer

    for index in range(dialog.sidebar.count()):
        if dialog.sidebar.item(index).text() != "互动":
            continue
        return dialog.pages.widget(index).findChild(SettingsTabContainer, "settingsTaskTabs")
    return None


def test_the_row_is_one_switch_inside_the_periodic_tab(dialog):
    """只加一行：位于「互动 · 自言自语」标签，控件就是那颗开关，默认未勾选。"""
    row = _row(dialog, KEY)

    assert row is not None, "设置页没有这一行 ⇒ 用户永远打不开这个功能"
    assert row.control is dialog.self_talk_periodic_speak_check
    assert dialog.self_talk_periodic_speak_check.isChecked() is False
    tabs = _self_talk_tabs(dialog)
    assert tabs is not None
    assert tabs.key_for_descendant(row) == "self_talk", "周期气泡的朗读属于「自言自语」这一拍"
    assert row.label.text().strip(), "行标题不能是空的"

    # 一行就是一个开关：没有第二个旋钮（语速/音色/音量都归音频通道，不另立真值）
    from pet.modern_settings_dialog import ToggleSwitch

    assert isinstance(row.control, ToggleSwitch)


def test_the_row_follows_the_bubble_switch_it_belongs_to(dialog):
    """「气泡自言自语」关着 → 这一行收起；打开 → 与其它细项一起出现。

    与「最短间隔 / 最长间隔 / 配图大小」同一条既有显隐规则（``self_talk`` 依赖）：
    没有周期气泡就没有"念这一拍"，留着开关等于给一个改不出效果的入口。
    """
    row = _row(dialog, KEY)
    tabs = _self_talk_tabs(dialog)
    tabs.setCurrentKey("self_talk")

    dialog.self_talk_check.setChecked(False)
    assert row.isVisibleTo(tabs) is False

    dialog.self_talk_check.setChecked(True)
    assert row.isVisibleTo(tabs) is True


def test_the_row_is_not_built_while_the_voice_module_is_inactive(tmp_path, monkeypatch):
    """voice 未激活：这一行不出现（与「点击台词朗读」同一条既有规则）。

    语音模块关着时 ``on_self_talk_speak`` 这条桥根本没接进来，开关只能出气泡不出声。
    控件对象照旧保留、配置一个字节不丢——重新激活后原样回来。
    """
    import pet.modern_settings_dialog as settings_mod
    from pet import feature_activation as fa
    from pet.features import MIGRATION_BASELINE

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    fa.freeze_snapshot_for_tests([fid for fid in MIGRATION_BASELINE if fid != "voice"])
    dlg = settings_mod.ModernSettingsDialog(Config(tmp_path), include_ai=True)
    try:
        assert _row(dlg, KEY) is None
        assert _row(dlg, "click_self_talk_speak") is None, "既有规则：同类朗读行一起不出现"
    finally:
        dlg.close()


def test_saving_the_row_writes_the_key_back(dialog):
    """勾上 → 保存写回这个键；不勾 → 写回 False（两个方向都要）。"""
    dialog.self_talk_check.setChecked(True)
    dialog.self_talk_periodic_speak_check.setChecked(True)
    assert dialog._write_config() is True
    assert dialog.config.get(KEY) is True

    dialog.self_talk_periodic_speak_check.setChecked(False)
    assert dialog._write_config() is True
    assert dialog.config.get(KEY) is False


# ============================================================ 4. 运行时闸


class _Host:
    """周期那一拍的宿主最小形状（与真壳同名的两处读点 + 朗读注入桥）。

    ``cfg`` 是配置面（开关与静音两道闸读它），``_config`` 是 ``action_sound_wiring``
    的 ``_main_config`` **优先**读的那份主配置（免打扰判据 ``quiet_active`` 走它；
    读不到才回落 ``cfg``——legacy 的 ``PetWindow`` 只有 ``cfg``），
    ``on_self_talk_speak`` 是点击朗读与周期朗读共用的同一条桥。三个都以真壳为准，
    不自造语义。
    """

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._config = cfg
        self._shell = None
        self.spoken: list[str] = []

    def on_self_talk_speak(self, text):
        self.spoken.append(text)
        return True


def test_switch_off_means_zero_speech(tmp_path):
    """默认关 = 一句都不念，且通道根本不被动到。"""
    host = _Host(Config(base=tmp_path))

    assert self_talk_voice.periodic_speak_enabled(host) is False
    assert self_talk_voice.periodic_yield_reason(host) == "开关关闭"
    assert self_talk_voice.speak_periodic_self_talk(host, "今天也要认真工作呀。") is False
    assert host.spoken == []


def test_switch_on_speaks_exactly_the_displayed_sentence(tmp_path):
    """正向对照：开着时念的就是传进来的那一句，且只念一次（负向断言不是空过）。"""
    cfg = Config(base=tmp_path)
    cfg.set(KEY, True)
    host = _Host(cfg)

    assert self_talk_voice.periodic_yield_reason(host) == ""
    assert self_talk_voice.speak_periodic_self_talk(host, "今天也要认真工作呀。") is True
    assert host.spoken == ["今天也要认真工作呀。"]
