# -*- coding: utf-8 -*-
"""用户主题覆盖层（`theme.json`）与热重载。

2026-11-25 用户裁定：改配色不该重打包。这一条钉三件事：

1. **覆盖层的优先级与白名单**。用户写的赢过出厂令牌；但只认颜色，而且只认两种写法
   ——令牌最终被拼进 QSS 文本，一个自由的字符串就是一个注入点（`red; } QWidget {…`
   能把任意规则塞进样式表）。所以"能写什么"必须有测试守着，不是靠注释。
2. **写错了要说，不许静默**。拼错的令牌名、非法的色值都进日志并点名——一条永远不生效
   的设置比报错更难查。
3. **改文件就重套**（热重载），且 watch 自愈：编辑器是"写临时文件 → rename"，只盯文件
   的 watch 会在第一次改动后失效，那是"时好时坏"里最难查的一类。

这一组不截图、不量像素：它测的是"值真的进了样式表字符串"和"文件变了真的会重套"。
"""
from __future__ import annotations

import json
import logging

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import theme  # noqa: E402

app = QApplication.instance() or QApplication([])


def _write(tmp_path, payload) -> str:
    path = tmp_path / theme.USER_THEME_NAME
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


@pytest.fixture()
def theme_path(tmp_path, monkeypatch):
    """把覆盖层指到 tmp：不碰用户真实数据目录。"""
    path = tmp_path / theme.USER_THEME_NAME
    monkeypatch.setattr(theme, "user_theme_path", lambda config=None: path)
    return path


def test_a_user_token_wins_over_the_shipped_one(theme_path):
    """写的赢：`INK` 改掉之后，真样式表里出现的就是新值。

    为什么挑 `INK` 而不是 `PAPER`：**白名单是"QSS 里真有占位符"的那些名字**
    （`theme.writable_tokens`）。`PAPER` 在两份 QSS 里 0 个占位符，改它屏幕上一个像素都
    不会变——拿它当范例的测试会绿着骗人（这正是一轮复审抓到的）。
    """
    theme_path.write_text(json.dumps({"ink": "#101010"}), encoding="utf-8")
    values = theme.stylesheet_values(None)
    assert values["INK"] == "#101010"
    sheet = theme.stylesheet(None)
    assert "#101010" in sheet, "覆盖层没有进真样式表"
    assert theme.TOKENS["INK"] != "#101010", "出厂值不许被就地改掉（那是全局状态）"


def test_a_token_without_a_placeholder_is_refused_by_name(theme_path, caplog):
    """改了没反应的名字要挡住：`PAPER`/`ACCENT` 不在两份 QSS 的占位符里。"""
    writable = theme.writable_tokens()
    for absent in ("PAPER", "WATER", "ACCENT"):
        assert absent not in writable, f"{absent} 不该出现在可写名单里"
    theme_path.write_text(json.dumps({"PAPER": "#101010"}), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert theme.stylesheet_values(None)["PAPER"] == theme.TOKENS["PAPER"]
    assert any("PAPER" in record.getMessage() for record in caplog.records), caplog.text


def test_an_unknown_token_is_named_and_ignored(theme_path, caplog):
    """拼错的令牌名要被点名：它是一条永远不生效的设置。"""
    theme_path.write_text(json.dumps({"PAPER_": "#101010"}), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        values = theme.stylesheet_values(None)
    assert values["PAPER"] == theme.TOKENS["PAPER"]
    assert any("PAPER_" in record.getMessage() for record in caplog.records), caplog.text


@pytest.mark.parametrize("bad", [
    "red",
    "#GGGGGG",
    "#12345",
    "red; } QWidget { background: black",
    "url(http://example.invalid/x.png)",
    # 三位缩写不收：省一位就换颜色，肉眼看不出来（写全六位更省事）
    "#abc",
    # 8 位在 Qt 里是 `#AARRGGBB`，照网页习惯写 `#RRGGBBAA` 会变成另一个颜色且不报错
    "#3D5192FF",
    # 三参 `rgba()` 是合法 CSS 但不是合法 Qt 值
    "rgba(1, 2, 3)",
])
def test_only_hex_and_rgb_are_accepted_because_the_value_lands_in_qss(theme_path, bad):
    """**白名单是安全边界**：一个自由字符串就能往样式表里注入规则。"""
    theme_path.write_text(json.dumps({"PAPER": bad}), encoding="utf-8")
    assert theme.stylesheet_values(None)["PAPER"] == theme.TOKENS["PAPER"]


@pytest.mark.parametrize("good", ["#AABBCC", "rgba(1, 2, 3, 0.5)", "rgb(10, 20, 30)"])
def test_the_two_accepted_spellings_reach_the_stylesheet(theme_path, good):
    theme_path.write_text(json.dumps({"INK": good}), encoding="utf-8")
    assert theme.stylesheet_values(None)["INK"] == good


def test_a_missing_file_means_the_shipped_palette(theme_path):
    assert not theme_path.exists()
    assert theme.stylesheet_values(None)["PAPER"] == theme.TOKENS["PAPER"]


@pytest.mark.parametrize("payload", ["{ 这不是 json", "[1, 2, 3]"])
def test_a_broken_file_falls_back_loudly(theme_path, payload, caplog):
    """坏文件退回出厂配色，但**说一声**：静默降级会让人怀疑自己改错了还是没生效。"""
    theme_path.write_text(payload, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        values = theme.stylesheet_values(None)
    assert values["PAPER"] == theme.TOKENS["PAPER"]
    assert caplog.records, "坏文件必须留一条日志"


def test_editing_the_file_reapplies_the_style(theme_path):
    """热重载：文件一变，回调就被叫到（防抖 150ms 之后）。"""
    calls = []
    holder = {"watcher": theme.watch_user_theme(None, lambda: calls.append(1))}
    theme_path.write_text(json.dumps({"PAPER": "#123456"}), encoding="utf-8")
    for _ in range(60):                      # 最多等 3 秒，不赌一次 sleep 就够
        app.processEvents()
        if calls:
            break
        QApplication.instance().thread().msleep(50)
    assert calls, "改了文件却没有重套样式"
    del holder


def test_watch_survives_the_write_then_rename_editors_do(theme_path):
    """自愈：rename 覆盖之后 watch 还得在（否则第一次能生效、第二次静默失效）。"""
    calls = []
    holder = {"watcher": theme.watch_user_theme(None, lambda: calls.append(1))}
    for value in ("#111111", "#222222"):
        scratch = theme_path.with_suffix(".tmp")
        scratch.write_text(json.dumps({"PAPER": value}), encoding="utf-8")
        for attempt in range(40):
            try:
                scratch.replace(theme_path)          # 编辑器那套：写临时文件再替换
                break
            except PermissionError:
                if attempt == 39:
                    raise
                QApplication.instance().thread().msleep(50)
        for _ in range(60):
            app.processEvents()
            if calls:
                break
            QApplication.instance().thread().msleep(50)
        assert calls, f"rename 之后 watch 失效了（value={value}）"
        calls.clear()
    del holder


def test_resetting_the_cache_is_callable_and_does_not_raise():
    """热重载回调用它清缓存：它自己抛异常等于热重载静默失效（真踩过一次）。"""
    theme.reset_cached_stylesheets()
    assert theme.stylesheet(None)


def test_attach_is_idempotent_and_needs_a_real_apply():
    """`attach_hot_reload` 只装一次；没有 `_style` 的面板它什么都不做（不抛）。"""

    class _Panel:
        config = None

        def __init__(self):
            self.applied = 0

        def _style(self):
            self.applied += 1

    panel = _Panel()
    theme.attach_hot_reload(panel)
    first = panel._theme_watcher
    theme.attach_hot_reload(panel)
    assert panel._theme_watcher is first, "第二次装出了第二只 watcher"

    bare = object()                          # 没有 `_style`：不许抛
    theme.attach_hot_reload(bare)
    assert getattr(bare, "_theme_watcher", None) is None
