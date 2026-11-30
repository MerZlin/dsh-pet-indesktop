# -*- coding: utf-8 -*-
"""附件生命周期的**面板侧编排**（`pet/assistant/attachment_lifecycle.py`，D4.5-A11）。

为什么单独一个模块：`pet/assistant/panel.py` 有行数预算（结构闸门），而这段逻辑
——"会话/对话没了 → 逐回合 staged 副本 + 附件账本 + 剪贴板快照一起收"——本身不碰
Qt、不认面板状态：它只做三件事，**吞异常（尽力而为）**、**把失败交给调用方挂成
持续可见的问题行**、**把释放字节说成人话**。搬出来以后面板只剩"调用 + 记住结果"。

本文件钉住搬出来以后必须一模一样的四条行为：

1. 删除/清空两个入口的**问题前缀不同**（"会话已删除" vs "对话已清空"），日志措辞
   也保持原样——用户与日志读者按这两句话区分是哪一次清理；
2. 底层抛异常时**绝不上抛**（会话已经删掉了，辅助面失败不许把"已删"变成半失败），
   并且**不返回值**（调用方据此不改状态行、也不覆盖上一次的结果）；
3. 释放字节的那句话只在有事可说时才给（`freed_bytes` 为 0 且没有问题时**不说话**）；
4. `provenance`/`discard_report` 是**读数**，没有会话/没有结果时给空值而不是抛。
"""
from __future__ import annotations

import pytest

from pet.assistant import attachment_lifecycle as lifecycle
from pet.assistant import attachment_store as store_mod


class _FakeConfig:
    """这一层只把 config 交给 `attachment_store`，用不到任何键。"""


def _result(*, ok: bool = True, freed: int = 0, problems: tuple = ()) -> store_mod.DiscardResult:
    return store_mod.DiscardResult(ok=ok, freed_bytes=freed, problems=problems)


def _capture(monkeypatch, result=None, *, raises: bool = False):
    """把真正的清理换成替身，并记下每个入口送进来的参数。"""
    seen: list[dict] = []

    def fake_discard(config, session_id, *, character_id=store_mod.ASSISTANT_NAMESPACE):
        seen.append({"config": config, "session_id": session_id, "character_id": character_id})
        if raises:
            raise OSError("staged 目录被占用")
        return result

    monkeypatch.setattr(store_mod, "discard_session", fake_discard)
    return seen


# ------------------------------------------------------------ 删会话口径


def test_discard_session_returns_the_store_result(monkeypatch):
    expected = _result(freed=2048)
    seen = _capture(monkeypatch, expected)
    config = _FakeConfig()

    assert lifecycle.discard_session(config, "s-1") is expected
    assert seen == [{"config": config, "session_id": "s-1",
                     "character_id": store_mod.ASSISTANT_NAMESPACE}]


def test_discard_session_routes_problems_to_the_caller(monkeypatch):
    """"删不掉"必须挂成持续可见的问题行，且点名是**会话删除**这一次。"""
    _capture(monkeypatch, _result(ok=False, problems=("被占用", "没权限")))
    problems: list[str] = []

    lifecycle.discard_session(_FakeConfig(), "s-1", on_problem=problems.append)

    assert problems == ["会话已删除，但附件副本没能全部清掉：被占用；没权限"]


def test_discard_conversation_uses_its_own_wording(monkeypatch):
    """清空对话是另一次清理：前缀与日志措辞都不许和删会话混着说。"""
    _capture(monkeypatch, _result(ok=False, problems=("被占用",)))
    problems: list[str] = []

    lifecycle.discard_conversation(_FakeConfig(), "s-1", on_problem=problems.append)

    assert problems == ["对话已清空，但附件副本没能全部清掉：被占用"]


@pytest.mark.parametrize(
    "call, label",
    [
        (lifecycle.discard_session, "会话已删除"),
        (lifecycle.discard_conversation, "对话已清空"),
    ],
)
def test_errors_never_escape_and_report_nothing(monkeypatch, call, label):
    """底层抛异常：吞掉、返回 ``None``、**不调问题回调**（调用方不许改状态行）。"""
    _capture(monkeypatch, raises=True)
    problems: list[str] = []

    assert call(_FakeConfig(), "s-1", on_problem=problems.append) is None
    assert problems == []


def test_nothing_to_say_when_nothing_was_freed(monkeypatch):
    _capture(monkeypatch, _result(freed=0))
    problems: list[str] = []
    assert lifecycle.discard_session(_FakeConfig(), "s-1", on_problem=problems.append) is not None
    assert problems == []


# ------------------------------------------------------------ 结果的说法


def test_session_notice_names_the_freed_bytes():
    assert lifecycle.session_discard_notice(_result(freed=4096)) == (
        "会话已删除 · 附件副本释放了 " + store_mod._human_bytes(4096)
    )


def test_session_notice_is_silent_when_there_is_nothing_to_say():
    assert lifecycle.session_discard_notice(None) == ""
    assert lifecycle.session_discard_notice(_result(freed=0)) == ""


def test_session_notice_still_speaks_when_cleanup_failed():
    """没删干净也必须有话说（否则用户只看到"会话没了"，字节去了哪里没人交代）。"""
    assert lifecycle.session_discard_notice(_result(ok=False, freed=0)) == (
        "会话已删除 · 附件副本释放了 " + store_mod._human_bytes(0)
    )


def test_cleared_sentence_names_the_freed_bytes():
    assert lifecycle.cleared_sentence(_result(freed=1024)) == (
        "已清空这段对话（附件副本释放了 " + store_mod._human_bytes(1024) + "）"
    )


def test_cleared_sentence_without_a_discard_result():
    assert lifecycle.cleared_sentence(None) == "已清空这段对话"
    assert lifecycle.cleared_sentence(_result(freed=0)) == "已清空这段对话"


def test_tooltip_explains_what_was_cleaned():
    assert "副本" in lifecycle.DISCARD_TOOLTIP and "账本" in lifecycle.DISCARD_TOOLTIP


# ------------------------------------------------------------ 读数（provenance）


def test_provenance_needs_a_session():
    assert lifecycle.provenance(_FakeConfig(), "") == []
    assert lifecycle.provenance(_FakeConfig(), None) == []


def test_provenance_forwards_the_session(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(
        store_mod, "provenance_report",
        lambda config, session_id, character_id=store_mod.ASSISTANT_NAMESPACE: seen.append(
            (config, session_id)) or [{"file_id": "attachment:abc"}],
    )
    config = _FakeConfig()
    assert lifecycle.provenance(config, "s-9") == [{"file_id": "attachment:abc"}]
    assert seen == [(config, "s-9")]
