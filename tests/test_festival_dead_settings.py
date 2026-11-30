# -*- coding: utf-8 -*-
"""节日提醒里两个「死开关」的诚实收口（``festival_reminder_animation`` / ``festival_birthday``）。

背景：这两行在设置页有可见控件、有保存写回，**运行时一个读点都没有**——
``pet/features.py`` 的模块清单注释早就在承认这件事（"既有死开关：除设置页与默认值外
零读点"）。一个改了没反应的开关比没有这个开关更糟：用户以为自己放开了某个能力，
实际什么都没变，而且没有日志、没有空态能解释这件事。

本批按 ``docs/SETTINGS-CHANGE-GATES.md`` 的死开关纪律走**撤掉可见承诺**这一半
（不做节日新功能）。两条承诺各自不可低成本兑现的理由：

- 「节日动画」说"当天第一次顺带播一段节日动作"，而 ``pet/festival/`` 全包没有任何
  「节日 → 动作名」的映射，角色素材里只有 ``中秋赏月吃月饼`` 这类个别片段。要兑现
  就是新增一张映射表 + 每天一次的播放状态 + 一条新的可视化行为——那是节日新功能，
  不是接线；
- 「我的生日」要新增一条**绕过三个分类开关**的提醒路径，还要回答 2 月 29 日在平年
  怎么办这类日期口径。同样是新功能，而且日期行为不可靠。

所以两行从设置页撤除，**配置键、出厂默认与读回白名单一个都不删**（旧用户的值原样
保留：不写回、不清除），``pet/features.py`` 与 ``pet/festival/module.toml`` 的注释
改成实情（配置兼容键 / 无可见控件 / 无运行时读点）。

本文件钉四件事：

1. 设置页不再出现这两个无效控件（含「你的生日」整组随它唯一的行一起消失）；
2. 保存不再写这两个键（写回就等于按界面状态把用户关掉的值又盖回去）；
3. 历史配置（含脏值）能照常加载、保存不崩、值不被改动——**不删用户数据**；
4. 反方向守卫：设置页剩下的每一行都真的有运行时读点（撤掉的那两个正是过不了它）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

DROPPED_KEYS = ("festival_reminder_animation", "festival_birthday")

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"

#: 声明与配置层不算「运行时读点」：出厂默认 / 读回白名单 / 模块清单 / 设置页自己。
_DECLARATION_FILES = {
    Path("config.py"),
    Path("features.py"),
    Path("festival/settings.py"),
    Path("festival/settings_panel.py"),
}


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _reset_feature_snapshot():
    from pet import feature_activation as fa

    fa.reset_snapshot_for_tests()
    yield
    fa.reset_snapshot_for_tests()


def _dialog(tmp_path, monkeypatch):
    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config

    _qapp()
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(Config(tmp_path), include_ai=True)


def _voice_domain(dialog):
    labels = [dialog.sidebar.item(i).text() for i in range(dialog.sidebar.count())]
    return dialog.pages.widget(labels.index("语音"))


def _section_titles(voice_page) -> list[str]:
    from PySide6.QtWidgets import QLabel

    return [label.text() for label in voice_page.findChildren(QLabel, "sectionTitle")]


# ============================================================ 1. 设置页不再有无效控件


def test_the_two_dead_rows_are_gone_from_the_settings_page(tmp_path, monkeypatch):
    """两个无效控件必须真的不在：不是隐藏、不是置灰，是行与控件都不存在。"""
    from pet.modern_settings_dialog import SettingRow

    dialog = _dialog(tmp_path, monkeypatch)
    try:
        for key in DROPPED_KEYS:
            assert dialog.findChild(SettingRow, f"settingRow_{key}") is None, (
                f"{key} 是死开关（零运行时读点），留在设置页就是空承诺"
            )

        page = dialog.festival_page
        assert page is not None, "节日提醒设置页本身必须还在（其余行照旧可用）"
        for attr in ("animation_check", "birthday_edit"):
            assert not hasattr(page, attr), f"控件对象也该一起撤掉（{attr}）"
    finally:
        dialog.close()


def test_the_birthday_group_disappears_with_its_only_row(tmp_path, monkeypatch):
    """「你的生日」整张卡只有一行；行撤了，组标题与组描述也必须一起消失。"""
    from pet.settings_page_guide import SECTION_GUIDE

    dialog = _dialog(tmp_path, monkeypatch)
    try:
        titles = _section_titles(_voice_domain(dialog))
        assert "你的生日" not in titles, "空卡片会在设置页上留一个没有内容的组标题"
        assert "怎么提醒" in titles, "同组其余两项（语音播报 / 附带文案）不受影响"
        assert "你的生日" not in set(SECTION_GUIDE), (
            "组已不存在，描述条目要同步删除（否则 test_settings_page_guide 的防腐烂用例红）"
        )
    finally:
        dialog.close()


def test_saving_never_writes_the_dropped_keys():
    """保存白名单只剩 11 键：不再按界面状态盖回这两个值。"""
    from pet.festival.settings import FestivalSettingsPage

    class _Recorder:
        def __init__(self) -> None:
            self.writes: list[tuple[str, object]] = []

        def get(self, _key, default=None):
            return default

        def set(self, key, value) -> None:
            self.writes.append((key, value))

    _qapp()
    recorder = _Recorder()
    page = FestivalSettingsPage(recorder)
    page.apply_to_config()

    written = [key for key, _ in recorder.writes]
    for key in DROPPED_KEYS:
        assert key not in written, f"{key} 不再有控件，写回等于替用户乱改"
    assert len(written) == 11, f"其余 11 键必须照旧写回，实到 {written}"


def test_the_remaining_rows_all_have_a_runtime_reader(tmp_path):
    """反方向守卫：设置页剩下的每一行都真的有运行时读点。

    这条是撤掉那两个开关的**依据本身**：它们过不了这条判据（``pet/`` 里除配置层、
    模块清单与设置页之外零出现），所以撤掉；留下的 9 项平铺行都由 ``pet/festival``
    的纯逻辑层（``normalize_festival_config`` 一族）消费。
    """
    from pet.config import Config
    from pet.festival.settings import FestivalSettingsPage

    _qapp()
    page = FestivalSettingsPage(Config(base=tmp_path))
    config_keys = [
        row.objectName().replace("settingRow_", "")
        for _title, rows in page._rows_by_group
        for row in rows
    ]
    assert len(config_keys) == 9, f"节日提醒可见平铺行应为 9 项，实到 {config_keys}"

    sources = {
        path.relative_to(PET): path.read_text(encoding="utf-8", errors="replace")
        for path in PET.rglob("*.py")
        if path.relative_to(PET) not in _DECLARATION_FILES
    }
    for key in config_keys:
        readers = [str(name) for name, text in sources.items() if key in text]
        assert readers, f"「{key}」在 pet/ 里没有任何运行时读点（又一个死开关）"


# ============================================================ 2. 历史配置不丢、不炸


def _write_main_config(tmp_path, values: dict) -> Path:
    from pet.config import Config

    cfg = Config(base=tmp_path)
    cfg.path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 4, "festival_reminder_enabled": True}
    payload.update(values)
    cfg.path.write_text(json.dumps(payload), encoding="utf-8")
    return cfg.path


@pytest.mark.parametrize("values, in_memory", [
    # 正常历史值：原样保留
    ({"festival_reminder_animation": False, "festival_birthday": "02-29"},
     {"festival_reminder_animation": False, "festival_birthday": "02-29"}),
    # 手改出来的脏值：这两个键在 config.py 里没有清洗实现，照样原样保留
    ({"festival_reminder_animation": "yes", "festival_birthday": 12345},
     {"festival_reminder_animation": "yes", "festival_birthday": 12345}),
    # 显式 null：按既有 reload 口径「撤成默认」读进内存（非 NULL 接受键的通用规则），
    # 但盘上那份不动（本地没改这一键 ⇒ 三方合并不碰它）——不崩、也不留半套状态
    ({"festival_reminder_animation": None, "festival_birthday": ""},
     {"festival_reminder_animation": True, "festival_birthday": ""}),
])
def test_historic_values_survive_a_settings_save_untouched(tmp_path, monkeypatch, values, in_memory):
    """旧版本写下的值：读得到、设置页保存不崩、**盘上那份一个字节都不改**。

    "不删用户数据"是这一半的硬要求：撤掉控件不等于替用户清空（生日尤其如此）。
    """
    from pet.config import Config

    path = _write_main_config(tmp_path, values)
    before = json.loads(path.read_text(encoding="utf-8"))

    dialog = _dialog(tmp_path, monkeypatch)
    try:
        for key, value in in_memory.items():
            assert dialog.config.get(key) == value, (
                f"{key} 在加载阶段被改掉了：{dialog.config.get(key)!r} != {value!r}"
            )
        assert dialog._write_config() is True
    finally:
        dialog.close()

    raw = json.loads(path.read_text(encoding="utf-8"))
    for key in values:
        assert raw.get(key) == before.get(key), (
            f"{key} 被设置页保存吃掉了：{raw.get(key)!r} != {before.get(key)!r}"
        )

    reopened = Config(base=tmp_path)
    for key, value in in_memory.items():
        assert reopened.get(key) == value, "重启后再读一次仍是同一个值（配置兼容读取）"


def test_the_dropped_keys_keep_their_config_contract(tmp_path):
    """键本身保留：出厂默认 + 读回白名单（撤的只是可见入口，不是配置）。"""
    from pet.config import Config

    defaults = Config._initial_data()
    assert defaults["festival_reminder_animation"] is True
    assert defaults["festival_birthday"] == ""

    _write_main_config(tmp_path, {
        "festival_reminder_animation": False,
        "festival_birthday": "10-31",
    })
    cfg = Config(base=tmp_path)
    assert cfg.get("festival_reminder_animation") is False
    assert cfg.get("festival_birthday") == "10-31"
