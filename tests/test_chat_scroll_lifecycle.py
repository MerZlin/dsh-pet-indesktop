# -*- coding: utf-8 -*-
"""聊天窗贴底计时器的生命周期守卫（Astra P1-04）。

缺陷：贴底排成 ``QTimer.singleShot(0/80, self, _apply_bottom)``——没有句柄、无法取消。
用户在这拍还没到点时上翻阅读，迟到的回调照旧执行，把他刚要读的位置夺回底部；
``_apply_bottom`` 的早退判据 ``self._scroll_pin and not self._stream_follow_output``
只在两个标记「不一致」时才拦，用户上翻恰好把它们都置 False ⇒ 反而放行。
经典窗（``legacy_widgets``）更直接：迟到的回调无条件 ``bar.setValue(maximum)``。

两个方向都要钉：用户上翻时迟到的一拍**不许**改视口；用户没上翻时贴底照常生效
（只测一边，等于允许「干脆不贴底」蒙过去）。
"""
from __future__ import annotations

import random
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

#: 两个窗口的尺寸（经典窗自带 380×620 ~ 560×980 的尺寸上下限）
_SIZES = {"modern": (900, 700), "legacy": (540, 780)}
#: 补偿拍正常在一个事件循环拍内到点；给足余量再断言，避免赌时序
_LATE_CALLBACK_BUDGET_S = 0.5


def _app():
    return QApplication.instance() or QApplication([])


def _pump(app, seconds):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def _window(kind: str, tmp_path: Path):
    """带长历史的聊天窗：足够长才有可上翻的位置。"""
    from pet.chat.models import ChatMessage
    from pet.chat.session_store import SessionStore
    from pet.config import Config

    cfg = Config(tmp_path)
    store = SessionStore(cfg.dir)
    session = store.create("shenshen", "openai-main", "sys")
    rng = random.Random(7)
    for i in range(20):
        session.messages.append(
            ChatMessage("user", f"问题 {i} " + "这是一个问题。" * rng.randint(1, 30))
        )
        body = ("这是一段比较长的回答内容，用来撑开气泡高度。" * rng.randint(2, 60) + "\n")
        session.messages.append(ChatMessage("assistant", f"回答 {i}\n" + body * rng.randint(1, 4)))
    store.save(session)
    if hasattr(store, "flush"):
        store.flush()
    if kind == "modern":
        from pet.chat.widgets import ChatWindow
    else:
        from pet.chat.legacy_widgets import ChatWindow
    return ChatWindow(cfg, "shenshen")


def _follow_flag(win) -> bool:
    """窗口「继续跟随输出」标记（两窗字段名不同，语义同一个）。"""
    return bool(getattr(win, "_stream_follow_output", getattr(win, "_scroll_following", True)))


def _seed_long_session(win, rounds: int, tag: str):
    """在当前窗口的 store 里新建一条长会话，返回它的 session_id。"""
    from pet.chat.models import ChatMessage

    rng = random.Random(hash(tag) & 0xFFFF)
    session = win.store.create(win.character_id, "openai-main", "sys")
    for i in range(rounds):
        session.messages.append(
            ChatMessage("user", f"{tag} 问题 {i} " + "这是一个问题。" * rng.randint(1, 30))
        )
        body = "这是一段比较长的回答内容，用来撑开气泡高度。" * rng.randint(2, 60) + "\n"
        session.messages.append(
            ChatMessage("assistant", f"{tag} 回答 {i}\n" + body * rng.randint(1, 4))
        )
    win.store.save(session)
    if hasattr(win.store, "flush"):
        win.store.flush()
    return session.session_id


def _open_at_bottom(kind: str, tmp_path: Path):
    app = _app()
    win = _window(kind, tmp_path)
    win.resize(*_SIZES[kind])
    win.show()
    bar = win.scroll.verticalScrollBar()
    deadline = time.time() + 5
    while time.time() < deadline and not (bar.maximum() > 0 and bar.value() == bar.maximum()):
        _pump(app, 0.05)
    assert bar.maximum() > 0, "长历史没有产生可滚动内容，本用例前提不成立"
    assert bar.value() == bar.maximum(), "打开后没有落在最新一条回复上"
    return app, win, bar


@pytest.mark.parametrize("kind", ["modern", "legacy"])
def test_late_pin_callback_never_steals_position_after_user_scrolls_up(kind, tmp_path):
    """排一个贴底 → 用户上翻 → 让迟到的回调到点：视口必须留在用户手里。"""
    app, win, bar = _open_at_bottom(kind, tmp_path)
    win._bottom()  # 排一个贴底（立即一拍 + 补一拍）
    assert bar.value() == bar.maximum()
    target = bar.maximum() // 2
    assert target > 0 and target < bar.maximum()
    # 用户上翻：真实滚轮与 setValue 走同一条 valueChanged → 接管判据
    bar.setValue(target)
    assert bar.value() == target
    _pump(app, _LATE_CALLBACK_BUDGET_S)  # 迟到的回调早已到点
    assert bar.value() == target, "迟到的贴底回调把用户上翻的阅读位置夺回去了"
    # 阅读期间内容继续到达（流式排空 = 新的内容高度与新的贴底欠账）：
    # 迟到的回调与布局追平都不许动他的视口
    height_before = bar.maximum()
    win._add("assistant", "回答继续到达。" * 400)
    _pump(app, _LATE_CALLBACK_BUDGET_S)
    assert bar.maximum() > height_before, "内容没有真的长高，本用例前提不成立"
    assert bar.value() == target, "内容到达时又把正在读历史的用户拽回了底部"
    win.close()
    _pump(app, 0.1)


@pytest.mark.parametrize("kind", ["modern", "legacy"])
def test_following_still_pins_to_bottom_without_user_scroll(kind, tmp_path):
    """用户没上翻时贴底照常生效：新内容继续长高后视口仍贴在最新一条上。"""
    app, win, bar = _open_at_bottom(kind, tmp_path)
    win._bottom()
    # 补偿拍到点之后内容继续长高（流式/布局晚结算）：贴底必须跟上
    win._add("assistant", "新内容。" * 800)
    _pump(app, _LATE_CALLBACK_BUDGET_S)
    assert bar.maximum() > 0
    assert bar.value() == bar.maximum(), "用户没有上翻时贴底失效了"
    win.close()
    _pump(app, 0.1)


@pytest.mark.parametrize("kind", ["modern", "legacy"])
def test_switching_back_to_a_long_session_lands_on_the_latest_reply(kind, tmp_path):
    """切会话仍落在最新一条上（补偿拍换成可取消的实例计时器后不许丢这件事）。"""
    from pet.chat.models import ChatMessage

    app, win, bar = _open_at_bottom(kind, tmp_path)
    long_id = win.session.session_id
    short = win.store.create(win.character_id, "openai-main", "sys")
    short.messages.append(ChatMessage("user", "短会话"))
    win.store.save(short)
    if hasattr(win.store, "flush"):
        win.store.flush()
    win.select_session(short.session_id)
    _pump(app, 0.2)
    win.select_session(long_id)  # 切回长会话：布局要几拍才把 maximum 算出来
    deadline = time.time() + 5
    while time.time() < deadline and not (bar.maximum() > 0 and bar.value() == bar.maximum()):
        _pump(app, 0.05)
    assert bar.maximum() > 0, "切回长会话后内容高度没有被重算出来"
    assert bar.value() == bar.maximum(), "切回长会话没有落在最新一条回复上"
    win.close()
    _pump(app, 0.1)


@pytest.mark.parametrize("kind", ["modern", "legacy"])
def test_switching_sessions_after_reading_history_lands_on_the_latest_reply(kind, tmp_path):
    """上翻读过历史再切到另一条长会话：新会话必须落底，不许停在旧会话的像素偏移上。

    P1-1（贴底返工引入的回归）：``_clear_message_rows`` 只作废旧会话排着的那一拍，
    **没有复位跟随标记**；``_load()`` 末尾的 ``_bottom()`` 又不带 ``always``，
    于是「上翻过」跨会话残留：``_apply_bottom`` 一进门就早退，B 会话停在 A 的滚动偏移上。
    前提是 B 比 A 更长，A 的半途偏移才落在 B 的可滚动范围内（不被夹到 0 / maximum）。
    """
    app, win, bar = _open_at_bottom(kind, tmp_path)
    first_id = win.session.session_id
    other_id = _seed_long_session(win, rounds=26, tag="后续会话")
    target = bar.maximum() // 2
    assert target > 0
    bar.setValue(target)  # 真实滚轮与 setValue 走同一条 valueChanged → 接管判据
    _pump(app, _LATE_CALLBACK_BUDGET_S)
    assert bar.value() == target, "上翻后视口没有留在用户手里，本用例前提不成立"
    assert not _follow_flag(win), "上翻后跟随标记没有被置 False，本用例前提不成立"
    win.select_session(other_id)
    deadline = time.time() + 5
    while time.time() < deadline and not (bar.maximum() > 0 and bar.value() == bar.maximum()):
        _pump(app, 0.05)
    assert win.session.session_id == other_id and other_id != first_id
    assert bar.maximum() > 0, "切到长会话后内容高度没有被重算出来"
    assert bar.value() == bar.maximum(), (
        f"切会话后停在旧会话的滚动偏移上：value={bar.value()} max={bar.maximum()}"
    )
    assert _follow_flag(win), "切会话没有复位跟随标记，后续流式输出再也不会贴底"
    win.close()
    _pump(app, 0.1)
