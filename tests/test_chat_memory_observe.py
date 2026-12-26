# -*- coding: utf-8 -*-
"""M3：来源文件只有一个摘要实现、观察集只来自**已记录**的路径（不扫盘、不装监听）。

现场（§16.2 的 M3，Sol 裁决）：`memory.observeFiles` 在产品里从来没有生产者，所以
`review=stale`（待复核）永远不会出现——"这条事实记的文件变了"这件事没人核。本组用例钉住
六件事，每一条都是一个"不许假装"：

1. **摘要只算一遍、算整份文件**：`source_digest` 流式读整份字节算 sha256；截断摘要会让
   尾部变化检不出来，所以正文那条路（`prompt.read_workspace_instructions` 只读 `MAX+1`）
   **不能**拿来当摘要来源。
2. **观察集是结构性的**：没有一条带 `sourcePath` 的行 ⇒ **一个帧都不发**（这正是今天产品
   的状态，所以接线本身不改任何既有行为）。
3. **`observedAt` 是 UTC 毫秒 `Z`**：服务端按**字符串**比较（`observed_at >` 字典序），
   带 `+08:00` 或秒级精度会静默不标记。
4. **`workspaceId` 用行自己的 `scope_id`**：换过工作区之后它和 `describe.workspaceId`
   不一致，用全局 id 会把旧工作区的行永远核不到（或者拿新根核旧路径，把对的标错）。
5. **迁移行与别的工作区的行都不核**：迁移导入的 `sourcePath` 是**命名空间**
   （`chat-memory:memory.json`），不是路径；拿它算摘要就是编事实。
6. **文件不见了也要发**（缺失哨兵），但**页面不许**把这句说成"文件改过了"：服务端今天把
   两种情形写进同一个 `source-changed`，所以措辞只说"与记录时不同"。
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from pet.chat import memory_observe as observe

FIXED_NOW = datetime(2026, 11, 18, 12, 0, 0, 123000, tzinfo=timezone.utc)


class _Row:
    """够用的鸭子行（`MemoryRecord` 与 `MemoryRow` 都是这个形状）。"""

    def __init__(self, entry_id="mem:1", *, scope="workspace", scope_id="ws:one",
                 source_path="AGENTS.md", source_digest="sha256:" + "a" * 64):
        self.id = entry_id
        self.scope = scope
        self.scope_id = scope_id
        self.source_path = source_path
        self.source_digest = source_digest


class _Service:
    def __init__(self, marked=0):
        self.calls: list[list[dict]] = []
        self.marked = marked
        self.offline = False

    def observe_files(self, observations):
        if self.offline:
            raise ConnectionError("transport closed")
        self.calls.append([dict(item) for item in observations])
        return {"kind": "memoryObserve", "marked": self.marked, "entries": []}


# ---------------------------------------------------------------------------
# 1. 摘要：整份文件、同一个实现
# ---------------------------------------------------------------------------


def test_the_digest_is_a_streaming_sha256_of_the_whole_file(tmp_path):
    target = tmp_path / "docs" / "notes.md"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"alpha\n")

    digest = observe.source_digest(tmp_path, "docs/notes.md")
    assert digest.startswith("sha256:") and len(digest) == len("sha256:") + 64, digest
    assert observe.source_digest(tmp_path, "./docs/notes.md") == digest, "同一个文件两种拼写"


def test_a_change_past_any_read_limit_still_changes_the_digest(tmp_path):
    """截断摘要检不出尾部变化——所以摘要这条路必须读整份文件。"""
    target = tmp_path / "big.md"
    target.write_bytes(b"a" * 100_000)
    first = observe.source_digest(tmp_path, "big.md")
    with target.open("ab") as handle:
        handle.write(b"tail-changed")
    second = observe.source_digest(tmp_path, "big.md")
    assert first != second, "尾部变了摘要没变（那是截断摘要）"


def test_a_missing_file_is_a_sentinel_not_an_error(tmp_path):
    assert observe.source_digest(tmp_path, "nope.md") == observe.MISSING_DIGEST
    assert observe.MISSING_DIGEST != ""


# ---------------------------------------------------------------------------
# 2. 路径形状：只认工作区相对路径
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "",
    "   ",
    "/etc/passwd",
    "D:/elsewhere.md",
    "C:\\elsewhere.md",
    "../outside.md",
    "docs/../../outside.md",
    "chat-memory:memory.json",
])
def test_paths_that_are_not_workspace_relative_are_refused(text):
    assert observe.relative_source_path(text) == "", text


def test_a_relative_path_is_normalised_to_forward_slashes():
    assert observe.relative_source_path("docs\\notes.md") == "docs/notes.md"
    assert observe.relative_source_path("./docs/notes.md") == "docs/notes.md"
    assert observe.relative_source_path("docs//notes.md") == "docs/notes.md"


def test_a_junction_or_absolute_resolution_cannot_escape_the_workspace(tmp_path):
    assert observe.resolve_source(tmp_path, "../outside-secret.md") is None
    assert observe.resolve_source(tmp_path, "C:/elsewhere.md") is None


# ---------------------------------------------------------------------------
# 3. 观察帧：形状与零帧
# ---------------------------------------------------------------------------


def test_no_recorded_path_means_no_frame_at_all(tmp_path):
    service = _Service()
    rows = [_Row(source_path="", source_digest=""), _Row(scope="user")]
    report = observe.observe_recorded_sources(
        service, rows, workspace_root=str(tmp_path), workspace_id="ws:one")
    assert service.calls == [], "没有可核的行却发了帧"
    assert report.observed is False


def test_one_recorded_path_produces_one_observation_with_utc_millis(tmp_path):
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    service = _Service()
    report = observe.observe_recorded_sources(
        service, [_Row()], workspace_root=str(tmp_path), workspace_id="ws:one", now=FIXED_NOW)

    assert len(service.calls) == 1, service.calls
    (observation,) = service.calls[0]
    assert observation["workspaceId"] == "ws:one", observation
    assert observation["path"] == "AGENTS.md", observation
    assert observation["digest"] == observe.source_digest(tmp_path, "AGENTS.md")
    assert observation["observedAt"] == "2026-11-18T12:00:00.123Z", observation
    assert report.sent == 1 and report.marked == 0


def test_the_utc_millis_shape_matches_the_store_format():
    # `pet_kernel::time::format_rfc3339_millis`：秒级 + 三位毫秒 + Z，永远 UTC。
    assert observe.utc_millis(FIXED_NOW) == "2026-11-18T12:00:00.123Z"
    with pytest.raises(TypeError):
        observe.utc_millis("2026-11-18T12:00:00Z")


def test_a_missing_file_is_still_observed_as_missing(tmp_path):
    service = _Service()
    report = observe.observe_recorded_sources(
        service, [_Row(source_path="gone.md")], workspace_root=str(tmp_path),
        workspace_id="ws:one", now=FIXED_NOW)
    assert len(service.calls) == 1, "文件不见了就不发 = 这条记忆永远停在 fresh"
    assert service.calls[0][0]["digest"] == observe.MISSING_DIGEST
    assert report.missing == 1


def test_a_migration_namespace_row_is_never_observed(tmp_path):
    service = _Service()
    report = observe.observe_recorded_sources(
        service, [_Row(source_path="chat-memory:memory.json")],
        workspace_root=str(tmp_path), workspace_id="ws:one")
    assert service.calls == [], "拿命名空间当路径去核 = 编事实"
    assert report.skipped == 1
    assert "命名空间" in report.summary(), report.summary()


def test_a_row_from_another_workspace_is_not_checked_against_this_root(tmp_path):
    service = _Service()
    observe.observe_recorded_sources(
        service, [_Row(scope_id="ws:other")], workspace_root=str(tmp_path), workspace_id="ws:one")
    assert service.calls == [], "别的工作区的行被拿这一次的根核了（会核错）"


def test_no_workspace_root_means_no_frame_and_no_fake_missing(tmp_path):
    """"我没法读"不是"文件没了"：没有根就一条都不发。"""
    service = _Service()
    report = observe.observe_recorded_sources(
        service, [_Row()], workspace_root="", workspace_id="ws:one")
    assert service.calls == []
    assert "拿不到工作区根" in report.summary(), report.summary()


def test_unchanged_files_are_reported_as_unchanged_not_as_a_write(tmp_path):
    """"核过、没变"要说得出来，但它是一次零写入（服务端 `source_digest <> ?` 一条不命中）。"""
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    service = _Service(marked=0)
    report = observe.observe_recorded_sources(
        service, [_Row()], workspace_root=str(tmp_path), workspace_id="ws:one", now=FIXED_NOW)
    assert report.sent == 1 and report.marked == 0
    assert "都与记录时一致" in report.summary(), report.summary()


def test_a_failed_observe_says_so_instead_of_pretending(tmp_path):
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    service = _Service()
    service.offline = True
    report = observe.observe_recorded_sources(
        service, [_Row()], workspace_root=str(tmp_path), workspace_id="ws:one", now=FIXED_NOW)
    assert report.sent == 1
    assert "没有核对成功" in report.summary(), report.summary()
    assert "transport closed" in report.summary(), report.summary()


def test_the_summary_never_claims_which_kind_of_change_happened(tmp_path):
    (tmp_path / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    service = _Service(marked=1)
    report = observe.observe_recorded_sources(
        service, [_Row(source_path="gone.md")], workspace_root=str(tmp_path),
        workspace_id="ws:one", now=FIXED_NOW)
    text = report.summary()
    assert "待复核" in text, text
    assert "分不清是改过还是不见了" in text, text
    assert "文件改过了" not in text, text
