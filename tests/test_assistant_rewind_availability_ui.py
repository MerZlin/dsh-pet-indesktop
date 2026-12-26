# -*- coding: utf-8 -*-
"""六态文案**真的上屏**（L2 §2 的面板那一半）。

`tests/test_assistant_rewind_availability.py` 守的是映射本身（纯函数）。这一层守的是
用户真能看到：真 `AssistantPanel` + 真 `ExecutionRewind`，只把传输换成一个假 client，
于是 `rewind_precheck` 返回的那句话就是按撤回时屏幕上会出现的那句。

守两条，因为它们在界面上**必须不同**：

* `no_effect`（账本证明什么都没发布）→ "不用撤回"，用户什么都不用做；
* `uncertain`（写越过了屏障但没留凭据）→ "文件可能已经改动、无法安全撤回"，用户得
  自己去看文件。

把后者说成前者，就是替用户下了个服务端没下的结论——这正是本轮修掉的那个缺口。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace  # noqa: E402

from pet.assistant.harness_rewind import ExecutionRewind  # noqa: E402
from tests.test_assistant_panel import _panel  # noqa: E402


class _Client:
    """只提供撤回这一层用得到的那一次读。"""

    def __init__(self, read):
        self._read = read

    def read_rewind(self, identity, turn_id):
        return self._read


def _read(availability, entries=None):
    return {
        "kind": "rewindRead",
        "owner": "rust",
        "turnId": "turn:ui",
        "availability": availability,
        "entries": entries or [],
        "revision": "sha256:revision",
    }


def _panel_with(tmp_path, read):
    panel, _service, _cfg = _panel(tmp_path)
    sink = ExecutionRewind(_Client(read), SimpleNamespace(), "turn:ui", lambda *args: None)
    # 只换"这一回合的回退装配"，其余（文案生成、问题行、忙碌判定）都走真实现。
    panel._rewind_for = lambda turn: sink
    return panel


def test_a_write_that_changed_nothing_tells_the_user_not_to_bother(tmp_path):
    panel = _panel_with(tmp_path, _read("no_effect", [{"target": {"normalized": "a.txt"}}]))

    text = panel.rewind_precheck("turn:ui")

    assert text, "must say something; an empty string means 'go ahead and show the confirm card'"
    assert "不用撤回" in text, f"no_effect means there is nothing to undo here: {text}"
    assert "没有可恢复的快照" not in text, (
        f"that is the sentence for 'I could not find anything to restore', not for "
        f"'nothing needed restoring': {text}"
    )


def test_an_interrupted_write_does_not_claim_the_file_is_untouched(tmp_path):
    panel = _panel_with(tmp_path, _read("uncertain"))

    text = panel.rewind_precheck("turn:ui")

    assert "可能已经改动" in text, f"uncertain must let the user know the file may differ: {text}"
    assert "无法安全撤回" in text, f"and that we will not overwrite it blindly: {text}"
    assert "不用撤回" not in text, (
        f"the file may have changed; telling the user to do nothing is the lie this "
        f"whole batch exists to remove: {text}"
    )


def test_the_two_verdicts_are_different_sentences_on_screen(tmp_path):
    nothing = _panel_with(tmp_path / "a", _read("no_effect")).rewind_precheck("turn:ui")
    unsure = _panel_with(tmp_path / "b", _read("uncertain")).rewind_precheck("turn:ui")

    assert nothing and unsure
    assert nothing != unsure, (
        "two verdicts a user acts on differently must not share one sentence: "
        f"{nothing!r} vs {unsure!r}"
    )


def test_a_restorable_turn_still_returns_nothing_so_the_card_can_show(tmp_path):
    panel = _panel_with(tmp_path, _read("ready", [
        {"target": {"normalized": "a.txt"}, "after": {"state": "file", "digest": "sha256:a"}},
    ]))

    assert panel.rewind_precheck("turn:ui") == "", (
        "a turn with something to restore returns the empty string: that is how the "
        "confirmation card is allowed to appear"
    )
