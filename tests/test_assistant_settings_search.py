# -*- coding: utf-8 -*-
"""联网搜索的**页内入口**（X2 §16.8）：助手设置里就能开/关与换引擎。

修前只有聊天窗那扇设置能改 `chat.web_search`，助手用户在这一页找不到写入口，能力清单只能
报"不可用"。这一批钉四件事：

* 开关与引擎都在这一页，且和聊天窗读的是**同一份配置**（不是第二份账）；
* 开会写 `enabled=true`，**不顺手改掉用户已选的引擎**；
* 换引擎只写引擎，不改开关；
* 写盘失败要说"未生效"并把控件恢复到已提交那份（界面不许显示一个没落盘的愿望）。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

_APP: list = []


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


def _config(tmp_path, **web):
    from pet.config import Config

    cfg = Config(tmp_path / "config.json")
    section = cfg.data.setdefault("chat", {}).setdefault("web_search", {})
    section.update({"enabled": False, "engine": "baidu", "max_results": 5, "fetch_pages": True})
    section.update(web)
    return cfg


def _search_settings(cfg):
    from pet.assistant.settings_sections import WebSearchSettings

    _qapp()
    return WebSearchSettings(cfg)


def test_the_search_row_lives_in_the_assistant_settings_page(tmp_path):
    """开关管着"能不能选来源"。

    B2 改写：原文断言 `engine_row` 在开关关掉时**整行隐藏**。行化之后那一行是组的固定
    两行之一（组的形状不跟着开关变，否则组高忽起忽落），"现在不生效"改由控件禁用表达；
    同一句话在盘上仍然成立（写 `enabled` 不碰 `engine`，见后两条用例）。
    """
    drawer = _search_settings(_config(tmp_path))
    try:
        assert not drawer._web_search_engine.isEnabled()
        drawer._web_search_enabled.click()
        assert drawer._web_search_engine.isEnabled()
        drawer._web_search_enabled.click()
        assert not drawer._web_search_engine.isEnabled()
        # 常规面：自动 / 百度 / DuckDuckGo / Bing（规格 §2.2 第 16 条）
        assert drawer._web_search_engine.count() == 4, drawer._web_search_engine.count()
    finally:
        drawer.deleteLater()


def test_enabling_search_does_not_overwrite_the_chosen_engine(tmp_path):
    """用户已经选了 DuckDuckGo：打开开关只写 enabled，引擎一个字不许动。"""
    from pet.assistant.search_enable import web_search_config

    cfg = _config(tmp_path, engine="duckduckgo")
    drawer = _search_settings(cfg)
    try:
        assert drawer._apply_web_search(enabled=True) is True
        after = web_search_config(cfg)
        assert after["enabled"] is True
        assert after["engine"] == "duckduckgo", after
        # 磁盘上那份也要是同一份事实
        assert cfg.persisted_get("chat").get("web_search", {}).get("enabled") is True
    finally:
        drawer.deleteLater()


def test_changing_the_engine_does_not_turn_search_on(tmp_path):
    cfg = _config(tmp_path, enabled=False, engine="baidu")
    drawer = _search_settings(cfg)
    try:
        assert drawer._apply_web_search(engine="bing") is True
        from pet.assistant.search_enable import web_search_config

        after = web_search_config(cfg)
        assert after["engine"] == "bing", after
        assert after["enabled"] is False, "换引擎顺手把搜索打开了"
    finally:
        drawer.deleteLater()


def test_turning_search_off_keeps_the_engine_for_next_time(tmp_path):
    from pet.assistant.search_enable import web_search_config

    cfg = _config(tmp_path, enabled=True, engine="tavily")
    drawer = _search_settings(cfg)
    try:
        assert drawer._apply_web_search(enabled=False) is True
        after = web_search_config(cfg)
        assert after["enabled"] is False
        assert after["engine"] == "tavily", after
    finally:
        drawer.deleteLater()


def test_a_failed_write_says_it_did_not_take_effect(tmp_path):
    """写盘失败：界面说「未生效」，控件回到已提交那份，不显示一个没落盘的愿望。

    B2 改写：失败说明从控件下面那一行搬到页脚（行结构里没有第二个空位），所以这里接
    `save_failed` 读同一句话——"失败必须说出来"这条判据一个字没松。
    """
    cfg = _config(tmp_path, enabled=False, engine="baidu")

    def _broken_save():
        return False

    cfg.save = _broken_save           # 磁盘写不进去
    drawer = _search_settings(cfg)
    failures = []
    drawer.save_failed.connect(failures.append)
    try:
        assert drawer._apply_web_search(enabled=True) is False
        assert failures, "写失败必须说出来"
        assert "未生效" in failures[-1]
        assert drawer._web_search_enabled.isChecked() is False, "开关停在一个没落盘的状态"
    finally:
        drawer.deleteLater()


def test_a_raising_write_says_which_error(tmp_path):
    cfg = _config(tmp_path, enabled=False, engine="baidu")

    def _boom():
        raise OSError("disk gone")

    cfg.save = _boom
    drawer = _search_settings(cfg)
    failures = []
    drawer.save_failed.connect(failures.append)
    try:
        assert drawer._apply_web_search(enabled=True) is False
        assert failures
        assert "OSError" in failures[-1]
    finally:
        drawer.deleteLater()


def test_the_row_reflects_the_config_it_was_opened_with(tmp_path):
    cfg = _config(tmp_path, enabled=True, engine="bing")
    drawer = _search_settings(cfg)
    try:
        assert drawer._web_search_enabled.isChecked() is True
        assert drawer._web_search_engine.currentData() == "bing"
    finally:
        drawer.deleteLater()


def test_programmatic_refresh_does_not_write_the_config(tmp_path):
    """`refresh()` 只是回显：它不许把配置再写一遍（少一次无意义的落盘）。"""
    cfg = _config(tmp_path, enabled=True, engine="bing")
    calls: list = []
    original = cfg.save

    def _spy():
        calls.append(1)
        return original()

    cfg.save = _spy
    drawer = _search_settings(cfg)
    try:
        drawer.refresh_web_search()
        assert calls == [], "回显触发了写盘"
    finally:
        drawer.deleteLater()
