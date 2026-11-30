# -*- coding: utf-8 -*-
"""`rewind.read` 的六态在产品侧必须说成六句不同的话（L2 §2 的界面半边）。

Rust 侧把"能不能撤"做成了六个各有正当证据的答案，契约也发布了；但产品侧原先**只读
`entries`**，`availability` 从头到尾被丢掉——于是用户界面上"这次写入没改动目标文件，
不用撤回"（`no_effect`）和"写入中断，文件可能已经改动，无法安全撤回"（`uncertain`）
是同一句"这一轮没有可撤回的文件改动"。前者是本该做的，后者是要用户自己去看文件的，
讲成一句就是替服务端下了它没下的结论。

这里守四条：
* 每一态各有自己的句子，且 `no_effect` 与 `uncertain` 必须不同；
* `ready` 与**不认识**的判决都返回空串——不认识时编一句"无法撤回"是同一类谎；
* 判决不是 `ready` 时不许把 `entries` 逐条摆成"可撤"（`no_effect` 的条目其实都在，
  状态是 `not_applied`，摆出来会让人以为只是核对不上）；
* 判决不是 `ready` 时一次恢复请求都不许发。
"""

from pet.assistant import harness_rewind


class _Client:
    """只提供这一层真正用到的那一次读；恢复被调用即视为测试失败。"""

    def __init__(self, read):
        self._read = read
        self.restored = 0

    def read_rewind(self, identity, turn_id):
        return self._read

    def restore_rewind(self, *args, **kwargs):
        self.restored += 1
        raise AssertionError("a verdict that is not `ready` must not ask the server to restore")


def _read(availability, entries=None):
    return {
        "kind": "rewindRead",
        "owner": "rust",
        "turnId": "turn:t1",
        "availability": availability,
        "entries": entries or [],
        "revision": "sha256:revision",
    }


def _rewind(read):
    return harness_rewind.ExecutionRewind(_Client(read), object(), "turn:t1", lambda *args: None)


def test_every_verdict_has_its_own_sentence():
    names = ("no_effect", "uncertain", "expired", "no_record", "in_progress")
    reasons = {name: harness_rewind.availability_reason(name) for name in names}

    assert all(reasons.values()), f"每一态都要有话说：{reasons}"
    assert len(set(reasons.values())) == len(reasons), f"六态不许共用句子：{reasons}"
    assert reasons["no_effect"] != reasons["uncertain"], (
        "「没改动、不用撤」与「可能改了、撤不了」是用户会做不同决定的两件事"
    )


def test_ready_and_unknown_verdicts_say_nothing():
    assert harness_rewind.availability_reason("ready") == ""
    assert harness_rewind.availability_reason("") == ""
    assert harness_rewind.availability_reason("something_new") == "", (
        "不认识的判决不许编一句话：编「无法撤回」就是替服务端下结论"
    )


def test_no_effect_does_not_offer_the_entries_as_restorable():
    decided = harness_rewind.ExecutionRewind(
        _Client(_read("no_effect", [{"target": {"normalized": "a.txt"}, "status": "not_applied"}])),
        object(),
        "turn:t1",
        lambda *args: None,
    )

    changes = decided.changes()

    assert len(changes) == 1, f"判决本身一句就够，不必逐条摆：{changes}"
    assert changes[0].restorable is False
    assert changes[0].reason == harness_rewind.availability_reason("no_effect")
    assert changes[0].path == "", "这次写入根本没落地，没有文件可点名"


def test_uncertain_does_not_claim_the_files_are_unchanged():
    (change,) = _rewind(_read("uncertain")).changes()

    assert "可能已经改动" in change.reason
    assert "不用撤回" not in change.reason


def test_a_verdict_that_is_not_ready_never_asks_to_restore():
    client = _Client(_read("no_effect"))
    decided = harness_rewind.ExecutionRewind(client, object(), "turn:t1", lambda *args: None)

    report = decided.restore()

    assert report.reason == harness_rewind.availability_reason("no_effect")
    assert client.restored == 0, "判决不是 ready 就不许发恢复请求"


def test_ready_still_lists_each_entry():
    decided = _rewind(_read("ready", [
        {"target": {"normalized": "a.txt"}, "after": {"state": "file", "digest": "sha256:a"}},
        {"target": {"normalized": "b.txt"}},
    ]))

    changes = decided.changes()

    assert [item.path for item in changes] == ["a.txt", "b.txt"]
    assert [item.restorable for item in changes] == [True, False]
