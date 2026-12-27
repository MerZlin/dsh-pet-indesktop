# -*- coding: utf-8 -*-
"""设置页「功能」域：卡片页 + staged 写回的测试。

seam 是真实的 ``ModernSettingsDialog`` + 真实 ``Config``（tmp_path 落盘），
与本仓库设置测试同口径（QT_QPA_PLATFORM=offscreen）。

覆盖（对应 docs/SETTINGS-CHANGE-GATES.md 准出）：

- 页面装配：17 张功能卡、按 features 分组的 5 个分组、侧栏「功能」在「桌面组件」之后；
- staged 语义：开关只改内存 pending 集，**不落盘**；
- ``write_to_config``：有改动才 ``config.set``、未改动不碰配置（不触发无谓写盘）；
- 「全部关闭」→ 保存后盘上 ``enabled=[]``（合法空集，不回退成全激活）；
- 硬依赖提示：只勾 file_interpret 不勾 chat 时，chat 卡下出现「××需要它才能用」；
- 快捷按钮：推荐套件 / 全部开启 / 全部关闭改的是 pending 集。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

import pet.modern_settings_dialog as settings_mod  # noqa: E402
from pet.config import Config  # noqa: E402
from pet.feature_activation import CURRENT_VERSION, pending_enabled  # noqa: E402
from pet.features import CATEGORY_ORDER, FEATURES, all_features  # noqa: E402
from pet.settings_features import RECOMMENDED_SUITE, FeaturesPage  # noqa: E402
from pet.settings_widgets import SettingsSection  # noqa: E402

app = QApplication.instance() or QApplication([])


def _dialog(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def _page(dialog) -> FeaturesPage:
    page = dialog._features_page
    assert isinstance(page, FeaturesPage), "「功能」页没有接线（_features_page）"
    return page


def _read_disk(config: Config) -> dict:
    """读全局 ``config.json``（``feature_activation`` 是进程级键，设置进程的配置
    路由会把它写进主配置而不是 slot 文件——见 pet/settings_slot_config.py）。"""
    path = Path(config.dir) / "config.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


@pytest.fixture
def dialog(tmp_path, monkeypatch):
    dlg = _dialog(tmp_path, monkeypatch)
    try:
        yield dlg
    finally:
        dlg.close()


# ------------------------------------------------------------------ 页面装配
def test_page_builds_all_feature_cards_grouped_by_category(dialog):
    page = _page(dialog)
    specs = all_features()
    assert len(specs) == 17, "清单变了（本用例按 17 模块钉住，变了请同步）"
    for spec in specs:
        card = page.findChild(settings_mod.QFrame, f"featureCard_{spec.id}")
        assert card is not None, f"缺卡片：{spec.id}"
        assert card.label.text() == spec.name
        assert card.hint_label.text() == spec.desc
        assert card.toggle.isChecked() is True, "老用户首次打开 pending 即全激活"
    sections = [s for s in page.findChildren(SettingsSection)]
    titles = [s.findChild(settings_mod.QLabel, "sectionTitle").text() for s in sections]
    assert titles == list(CATEGORY_ORDER), f"分组不齐或顺序不对：{titles}"
    # 组内卡片顺序 = all_features() 声明顺序
    for section, (category, group_specs) in zip(
            sections, _grouped_specs().items(), strict=True):
        assert section.rows == [page._cards[s.id] for s in group_specs], category


def _grouped_specs() -> dict[str, list]:
    grouped: dict[str, list] = {}
    for spec in all_features():
        grouped.setdefault(spec.category, []).append(spec)
    return grouped


def test_features_domain_sits_after_desktop_components_in_sidebar(dialog):
    labels = [dialog.sidebar.item(i).text() for i in range(dialog.sidebar.count())]
    assert labels.index("功能") == labels.index("桌面组件") + 1
    assert dialog.select_page("功能") is True
    assert dialog.sidebar.currentItem().text() == "功能"


def test_badges_follow_build_constraints(dialog):
    page = _page(dialog)
    chat = page._cards["chat"]
    badges = [lb.text() for lb in chat.findChildren(settings_mod.QLabel, "settingHint")]
    assert any("联网" in text for text in badges)
    assert any("可能要花钱/凭据" in text for text in badges)
    weather = page._cards["weather"]
    weather_text = " ".join(
        lb.text() for lb in weather.findChildren(settings_mod.QLabel, "settingHint"))
    assert "联网" in weather_text
    assert "会拉起外部程序" not in weather_text
    quick = page._cards["quick_launch"]
    quick_text = " ".join(
        lb.text() for lb in quick.findChildren(settings_mod.QLabel, "settingHint"))
    assert "会拉起外部程序" in quick_text


def test_info_bar_states_restart_semantics(dialog):
    page = _page(dialog)
    texts = " ".join(lb.text() for lb in page.findChildren(settings_mod.QLabel))
    assert "勾选的功能重启桌宠后生效" in texts
    assert "重启后生效" in texts


# ------------------------------------------------------------------ staged 语义
def test_toggles_only_change_pending_set_and_never_touch_disk(dialog):
    page = _page(dialog)
    before = _read_disk(dialog.config)
    page._cards["weather"].toggle.setChecked(False)
    app.processEvents()
    assert "weather" not in page.pending()
    assert _read_disk(dialog.config) == before, "开关切换落盘了（staged 语义被破坏）"
    page._cards["weather"].toggle.setChecked(True)
    app.processEvents()
    assert "weather" in page.pending()
    assert _read_disk(dialog.config) == before


def test_write_to_config_sets_only_when_pending_differs(dialog, monkeypatch):
    page = _page(dialog)
    calls: list[tuple[str, object]] = []
    real_set = dialog.config.set
    monkeypatch.setattr(
        dialog.config, "set",
        lambda key, value: (calls.append((key, value)), real_set(key, value))[1])
    # 未改动：一个字都不写（避免无谓写盘触发主进程 watcher）
    page.write_to_config(dialog.config)
    assert not [key for key, _ in calls if key == "feature_activation"]
    # 有改动：整值提交一次，版本号与内容正确
    page._cards["weather"].toggle.setChecked(False)
    page.write_to_config(dialog.config)
    writes = [value for key, value in calls if key == "feature_activation"]
    assert len(writes) == 1
    assert writes[0]["version"] == CURRENT_VERSION
    assert set(writes[0]["enabled"]) == {s.id for s in all_features()} - {"weather"}
    # 再写一次（状态未再变）：不重复 set
    page.write_to_config(dialog.config)
    assert len([key for key, _ in calls if key == "feature_activation"]) == 1


def test_write_to_config_preserves_unknown_ids(dialog, tmp_path, monkeypatch):
    raw = {"version": CURRENT_VERSION, "enabled": ["weather", "future_module_x"]}
    dialog.config.set("feature_activation", raw)
    dialog.config.save()
    # 同目录重开一个对话框：pending 来自盘上值（unknown 不进展示集）
    dialog2 = _dialog(tmp_path, monkeypatch)
    try:
        page2 = _page(dialog2)
        assert set(page2.pending()) == {"weather"}
        page2._cards["todo"].toggle.setChecked(True)
        page2.write_to_config(dialog2.config)
        saved = dialog2.config.data["feature_activation"]
        assert saved["enabled"] == ["weather", "todo", "future_module_x"], (
            "未知模块 ID 必须原样保留（降级/再升级恢复）")
    finally:
        dialog2.close()


def test_write_to_config_carries_v1_migration_to_disk(tmp_path, monkeypatch):
    """v1 盘上配置 + 设置页改一项 → 写回的是迁移后的集合（4.5.0 新模块不丢）。

    半修会更糟：预览没迁移时设置页把 assistant 当未启用，用户存盘就把它从老
    用户的盘上抹掉；所以预览与写回必须同源（``pending_enabled``）。
    """
    from pet.features import INTRODUCED_AFTER_V1, MIGRATION_BASELINE

    v1_enabled = [fid for fid in MIGRATION_BASELINE
                  if fid not in INTRODUCED_AFTER_V1 and fid != "music"]
    cfg = Config(base=tmp_path)
    cfg.set("feature_activation", {"version": 1, "enabled": v1_enabled})
    assert cfg.save()
    dlg = _dialog(tmp_path, monkeypatch)
    try:
        page = _page(dlg)
        assert "assistant" in page.pending()
        assert "music" not in page.pending()
        page._cards["weather"].toggle.setChecked(False)
        assert dlg._write_config() is True
        saved = _read_disk(dlg.config)["feature_activation"]
        assert saved["version"] == CURRENT_VERSION
        assert "assistant" in saved["enabled"], "存盘把 4.5.0 新模块丢了"
        assert "music" not in saved["enabled"], "迁移顺手重开了用户关掉的模块"
        assert "weather" not in saved["enabled"]
    finally:
        dlg.close()


# ------------------------------------------------------------------ 全部关闭 = 合法空集
def test_disable_all_then_save_persists_empty_enabled_list(dialog):
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    app.processEvents()
    assert page.pending() == []
    assert dialog._write_config() is True
    saved = _read_disk(dialog.config)["feature_activation"]
    assert saved["enabled"] == [], "合法空集被回退成了全激活"
    assert saved["version"] == CURRENT_VERSION
    # 重读：pending_enabled 把空集当明确选择，不给迁移基线
    dialog.config.reload()
    assert pending_enabled(dialog.config) == []


def test_enable_all_and_recommended_suite_only_touch_pending(dialog):
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    page.findChild(QPushButton, "featurePresetRecommended").click()
    app.processEvents()
    assert page.pending() == list(RECOMMENDED_SUITE)
    # 推荐套件的口径（2026-11-30 用户裁定）：**智能整块**（对话/助手/文件解读/
    # 看看屏幕/主动识屏）+ 灵动岛 / 快捷启动 / 待办提醒。语音、天气、节日、抽签
    # 这类是可选小玩意，不在推荐里。
    assert set(page.pending()) == {
        "todo", "chat", "assistant", "file_interpret", "vision", "proactive",
        "dynamic_island", "quick_launch",
    }
    assert set(page.pending()).isdisjoint({"weather", "divination", "festival", "voice"})
    page.findChild(QPushButton, "featureEnableAll").click()
    app.processEvents()
    assert page.pending() == [spec.id for spec in all_features()]
    assert all(card.toggle.isChecked() for card in page._cards.values())


# ------------------------------------------------------------------ 硬依赖提示
def test_dependency_hint_names_checked_dependents(dialog):
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    page._cards["file_interpret"].toggle.setChecked(True)
    app.processEvents()
    chat_hint = page._cards["chat"].dep_hint
    assert chat_hint.isVisible() or chat_hint.text(), "chat 卡下应有依赖提示行"
    assert chat_hint.text() == "「文件解读」需要它才能用"
    # 勾回 chat：提示消失
    page._cards["chat"].toggle.setChecked(True)
    app.processEvents()
    assert page._cards["chat"].dep_hint.text() == ""
    assert page._cards["chat"].dep_hint.isVisible() is False
    # 多个依赖者：vision 也硬依赖 chat
    page._cards["chat"].toggle.setChecked(False)
    page._cards["vision"].toggle.setChecked(True)
    app.processEvents()
    assert "「文件解读」" in page._cards["chat"].dep_hint.text()
    assert "「看看屏幕」" in page._cards["chat"].dep_hint.text()


def test_dependency_hint_does_not_block_saving(dialog):
    """blocked 不强制拦保存：UI 如实显示，运行时自然不可用（任务口径）。"""
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    page._cards["file_interpret"].toggle.setChecked(True)
    page.write_to_config(dialog.config)
    dialog.config.save()
    saved = _read_disk(dialog.config)["feature_activation"]
    assert saved["enabled"] == ["file_interpret"], "依赖提示不许变成保存拦截"


# --------------------------------------------------- 被阻断的行：说清缺什么 + 一并开启
def test_blocked_card_states_what_must_be_enabled(dialog):
    """被阻断的模块自己的卡上写明「需要同时开启：××」，不是只在依赖者卡下留一行。"""
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    page._cards["file_interpret"].toggle.setChecked(True)
    app.processEvents()
    card = page._cards["file_interpret"]
    assert card.blocked_hint.text() == "需要同时开启：「AI 对话」"
    assert card.blocked_hint.isHidden() is False
    assert card.enable_deps_button.isHidden() is False
    # 依赖满足的模块不显示这行；按钮也收起
    page._cards["chat"].toggle.setChecked(True)
    app.processEvents()
    assert card.blocked_hint.text() == ""
    assert card.blocked_hint.isHidden() is True
    assert card.enable_deps_button.isHidden() is True


def test_enable_deps_button_checks_every_missing_dependency(dialog):
    """点「一并开启」= 直接把缺失的硬依赖勾上（pending 集里两项都在），保存不拦。"""
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    page._cards["file_interpret"].toggle.setChecked(True)
    page._cards["vision"].toggle.setChecked(True)
    app.processEvents()
    assert page._cards["chat"].toggle.isChecked() is False
    page._cards["file_interpret"].enable_deps_button.click()
    app.processEvents()
    assert page._cards["chat"].toggle.isChecked() is True
    assert set(page.pending()) == {"file_interpret", "vision", "chat"}
    # 两个依赖者都解除阻断，chat 卡下的「××需要它才能用」也跟着空
    for fid in ("file_interpret", "vision"):
        assert page._cards[fid].blocked_hint.text() == "", fid
    assert page._cards["chat"].dep_hint.text() == ""


def test_unblocked_cards_never_show_the_dependency_row(dialog):
    page = _page(dialog)
    for fid, card in page._cards.items():
        assert card.blocked_hint.text() == "", fid
        assert card.enable_deps_button.isHidden() is True, fid


def test_blocked_hint_language_has_no_jargon(dialog):
    """用户向文案：说的是模块名（用户词汇），不出现 id / 依赖/硬依赖这类实现词。"""
    page = _page(dialog)
    page.findChild(QPushButton, "featureDisableAll").click()
    page._cards["vision"].toggle.setChecked(True)
    app.processEvents()
    text = page._cards["vision"].blocked_hint.text()
    assert "chat" not in text and "依赖" not in text
    assert "「AI 对话」" in text


# ------------------------------------------------------- 模块级「重置此项」（回默认）
def _row(dialog, key):
    from pet.modern_settings_dialog import SettingRow

    row = dialog.findChild(SettingRow, f"settingRow_{key}")
    assert row is not None, f"缺少设置行 {key}"
    return row


def test_every_card_offers_a_module_reset_button(dialog):
    """每张**有可重置行**的卡都露出「重置此项设置」，按钮名带模块名（读屏可辨）。

    例外只剩三个模块，原因都在默认值系统的既有覆盖边界内（不新造第二套）：
    快捷启动的行是自绘的列表编辑器——不在四类控件里，既没有「已修改」标记也没有
    逐行「改回默认」；肥鱼助手的行**整套搬到了助手自己的设置抽屉**（4.5.0 助手分离），
    不在设置页的行集合里；视觉的两行是快捷键控件（不在四类控件里）。没有行可重置
    就不给按钮，比给一个点了没反应的按钮诚实。

    ``vision`` 2026-11-18 回到例外集：A7 那行「截图来源（高级）」
    （``vision_capture_command``）已随外部命令截图后端撤出，视觉又只剩两行快捷键控件。
    """
    page = _page(dialog)
    assert len(page._cards) == 17, "清单变了（本用例按 17 模块钉住，变了请同步）"
    no_resettable_rows = {"quick_launch", "assistant", "vision"}
    if sys.platform != "win32":
        no_resettable_rows.update({"proactive", "stream_capture"})
    for fid, card in page._cards.items():
        assert card.reset_button.objectName() == f"featureReset_{fid}"
        assert FEATURES[fid].name in card.reset_button.toolTip(), fid
        if fid in no_resettable_rows:
            assert card.reset_button.isHidden() is True, fid
            continue
        assert card.reset_button.isHidden() is False, fid


def test_row_feature_owner_map_is_the_reset_scope(dialog):
    """行 → 归属模块的那张表就是模块级重置的范围，逐条钉住（防映射静默漂移）。

    这张表不是新造的：它由 ``settings_default_marks._ROW_DEFAULT_PATHS``（行键 →
    配置键，逐行标记与逐行「改回默认」用的同一份）乘 ``features.FEATURES`` 的
    ``config_keys`` 得出，默认值仍只有 ``Config._initial_data`` 一个来源。
    """
    from pet import settings_default_marks as sdm

    expected = {
        "agent_sound_volume": "agent_link",   # 行键与配置键不同名
        "proactive_dwell": "proactive",       # 嵌套 dict
        "web_search_enabled": "chat",         # 整棵 chat 字典覆盖的子路径
        "hotkey_look_screen": "vision",       # 与 chat 的整棵字典交叉：取最具体的
        "dynamic_island_style": "dynamic_island",
        "balance_refresh": "dynamic_island",  # 余额是岛的子能力
        "harness_autostart": "system_tools",
        "stream_capture": "stream_capture",   # 行键与配置键同名
        "click_self_talk": "voice",           # 朗读半边归语音
        "weather_city_list": "weather",
        "todo_reminder_speak": "todo",
    }
    for row_key, feature_id in expected.items():
        assert sdm.row_feature_owner(row_key) == feature_id, row_key
    # 不属于任何模块的行：任何模块的重置都不许碰到它们
    for row_key in ("scale", "dialogue_mode", "self_talk"):
        assert sdm.row_feature_owner(row_key) is None, row_key


def test_module_reset_restores_only_that_modules_rows(dialog):
    """只把「天气」拥有的行改回默认：别的模块的行一个都不许动（两个方向都验）。"""
    page = _page(dialog)
    weather_row = _row(dialog, "weather_enabled")      # 默认开
    music_row = _row(dialog, "music_sing")             # 默认关
    weather_row.control.setChecked(False)
    music_row.control.setChecked(True)
    app.processEvents()
    assert weather_row.default_reset_button.isHidden() is False
    assert music_row.default_reset_button.isHidden() is False

    page._cards["weather"].reset_button.click()
    app.processEvents()
    assert weather_row.control.isChecked() is True, "本模块的行没有回到默认值"
    assert weather_row.default_reset_button.isHidden() is True, "回到默认后不该再挂着「改回默认」"
    assert music_row.control.isChecked() is True, "重置误伤了别的模块的行"
    assert music_row.default_reset_button.isHidden() is False

    # 反方向：默认关的行也能被推回默认关
    page._cards["music"].reset_button.click()
    app.processEvents()
    assert music_row.control.isChecked() is False
    assert music_row.default_reset_button.isHidden() is True


def test_module_reset_touches_controls_only_not_disk(dialog):
    """与单项「改回默认」同一条语义：只改控件值，落盘跟该行自己的保存时机走。"""
    page = _page(dialog)
    music_row = _row(dialog, "music_sing")
    before = _read_disk(dialog.config)
    music_row.control.setChecked(True)
    dialog.config.set("music_sing_enabled", True)
    page._cards["music"].reset_button.click()
    app.processEvents()
    assert music_row.control.isChecked() is False
    assert dialog.config.get("music_sing_enabled") is True, "重置自己写了配置（应随保存链）"
    assert _read_disk(dialog.config) == before, "重置自己落了盘"


def test_module_reset_survives_save_round_trip(dialog):
    """重置后保存并退出：盘上是默认值（不绕开既有写回）。"""
    page = _page(dialog)
    music_row = _row(dialog, "music_sing")
    music_row.control.setChecked(True)
    app.processEvents()
    page._cards["music"].reset_button.click()
    app.processEvents()
    assert dialog._write_config() is True
    dialog.config.reload()
    assert dialog.config.get("music_sing_enabled") is False


def test_module_reset_hidden_when_the_module_has_no_rows(tmp_path, monkeypatch):
    """no-chat 构建变体里 chat 域的行根本不构造：那张卡的「重置此项设置」不出现。"""
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dlg = settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=False)
    try:
        page = dlg._features_page
        assert page is not None
        assert page._cards["chat"].reset_button.isHidden() is True
        # 有行的模块照常给入口（离线变体不影响别的模块）
        assert page._cards["weather"].reset_button.isHidden() is False
    finally:
        dlg.close()
        app.processEvents()


# ------------------------------------------------------------------ 取消不保存
def test_discard_on_close_without_save_keeps_disk(dialog):
    page = _page(dialog)
    before = _read_disk(dialog.config)
    page._cards["music"].toggle.setChecked(False)
    page._cards["chat"].toggle.setChecked(False)
    app.processEvents()
    assert set(page.pending()) == {s.id for s in all_features()} - {"music", "chat"}
    assert _read_disk(dialog.config) == before, "未走保存链就落盘（取消丢弃语义被破坏）"


def test_card_shows_entry_names_and_core_note(tmp_path, monkeypatch):
    """「对应：」行告诉用户关掉卡片会消失什么；底部说明区列出不可关的核心能力。"""
    from PySide6.QtWidgets import QLabel

    dlg = _dialog(tmp_path, monkeypatch)
    try:
        page = _page(dlg)
        weather_card = page._cards["weather"]
        texts = [lb.text() for lb in weather_card.findChildren(QLabel)]
        assert any(t.startswith("对应：") and "查看天气" in t for t in texts)
        page_texts = [lb.text() for lb in page.findChildren(QLabel)]
        assert any("始终开启的核心能力" in t and "动画播放" in t for t in page_texts)
    finally:
        dlg.close()
        app.processEvents()
