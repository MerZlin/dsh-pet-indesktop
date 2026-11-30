# -*- coding: utf-8 -*-
"""D11：`fs_patch` —— 一份统一 diff 应用到多个文件（要么全成，要么全不改）。

本文件钉住的七条口径（对应任务里的六项 + 一条"格式坏不炸对话"）：

1. 单文件多 hunk 全部应用，其它行逐字节不变（含 CRLF 与 GB18030 的原形态保留）；
2. 上下文对不上 → **整份拒绝**，指出第几个文件 / 第几个 hunk / 哪一行，磁盘零改动；
3. 多文件里任一个失败 → 一个文件都不写（前置校验全过才动手，写失败要回滚）；
4. `dry_run=true` 只校验不写盘，如实报"将改哪些文件、几处、有没有冲突"；
5. 路径穿越（`..` / 工作区外绝对路径）被既有围栏拒绝，围栏外零字节；
6. patch 文本长度 / hunk 数 / 影响文件数都有硬上限，超限给可读原因；
7. 坏 patch 形状（缺头、乱 hunk 头、二进制文件、新建文件……）一律是**可读的拒绝**，
   不许抛异常炸掉对话。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pet.chat import agent_patch
from pet.chat import agent_write
from pet.chat.agent_tools import AgentRuntime, ToolRegistry, agent_registry

BACKUP_DIR = ".feiyu-backup"

BASE = "line one\nline two\nline three\nline four\nline five\nline six\nline seven\n"

#: 一个真实 patch 的形状：3 个 hunk 改一个文件（第一个、第五个、末尾）。
NOTES_PATCH = """\
--- a/notes.txt
+++ b/notes.txt
@@ -1,2 +1,2 @@
 line one
-line two
+line TWO
@@ -4,2 +4,2 @@
 line four
-line five
+line FIVE
@@ -6,2 +6,3 @@
 line six
-line seven
+line seven
+line eight
"""


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return workspace


def _registry(workspace: Path) -> ToolRegistry:
    return agent_registry(AgentRuntime(write_root=workspace))


def _run(workspace: Path, patch: str, **extra):
    args = {"patch": patch}
    args.update(extra)
    return _registry(workspace).run("fs_patch", args)


def _snapshot(root: Path) -> dict:
    """目录里每个文件 → 字节内容（证明"零改动"不靠猜）。"""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# ---------------------------------------------------------------- 1. 单文件多 hunk

def test_one_file_three_hunks_all_apply_and_every_other_line_is_untouched(tmp_path):
    workspace = _workspace(tmp_path)
    target = workspace / "notes.txt"
    target.write_text(BASE, encoding="utf-8")

    outcome = _run(workspace, NOTES_PATCH)

    assert outcome.ok is True, outcome.text
    assert target.read_text(encoding="utf-8") == (
        "line one\nline TWO\nline three\nline four\nline FIVE\nline six\n"
        "line seven\nline eight\n"
    )
    # 三处改动都要在结果里说清（模型据此核对，不必再 fs_read 一遍凑证据）
    assert "3 处" in outcome.text and "1 个文件" in outcome.text
    assert "notes.txt" in outcome.text
    # 备份链是既有的：同一个文件被改过就该有一份 .feiyu-backup 副本
    backups = list((workspace / BACKUP_DIR).rglob("notes.txt.*.bak"))
    assert backups, "改了文件却没有留下备份，fs_undo 就撤不回来"


def test_patch_keeps_the_file_encoding_and_line_endings(tmp_path):
    """CRLF + GB18030 的文件改完还是 CRLF + GB18030（不许悄悄换形态）。"""
    workspace = _workspace(tmp_path)
    target = workspace / "gbk.txt"
    original = "第一行\r\n第二行\r\n第三行\r\n".encode("gb18030")
    target.write_bytes(original)
    patch = (
        "--- a/gbk.txt\n"
        "+++ b/gbk.txt\n"
        "@@ -2,2 +2,2 @@\n"
        " 第二行\r\n"
        "-第三行\r\n"
        "+第三行改\r\n"
    )

    outcome = _run(workspace, patch)

    assert outcome.ok is True, outcome.text
    assert target.read_bytes() == "第一行\r\n第二行\r\n第三行改\r\n".encode("gb18030")


def test_a_file_without_a_final_newline_round_trips(tmp_path):
    """`\\ No newline at end of file` 标记按统一 diff 的语义处理，不把换行凭空补上。"""
    workspace = _workspace(tmp_path)
    target = workspace / "noeol.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    patch = (
        "--- a/noeol.json\n"
        "+++ b/noeol.json\n"
        "@@ -1 +1 @@\n"
        '-{"a": 1}\n'
        "\\ No newline at end of file\n"
        '+{"a": 2}\n'
        "\\ No newline at end of file\n"
    )

    outcome = _run(workspace, patch)

    assert outcome.ok is True, outcome.text
    assert target.read_text(encoding="utf-8") == '{"a": 2}'


# ---------------------------------------------------------------- 2. 上下文不符

def test_a_context_mismatch_rejects_the_whole_patch_and_names_hunk_and_line(tmp_path):
    workspace = _workspace(tmp_path)
    target = workspace / "notes.txt"
    # 第 5 行被磁盘上的内容改掉了：第二个 hunk 的上下文对不上
    target.write_text(BASE.replace("line five", "LINE five"), encoding="utf-8")
    before = _snapshot(workspace)

    outcome = _run(workspace, NOTES_PATCH)

    assert outcome.ok is False
    assert outcome.code == agent_patch.PATCH_CONTEXT_MISMATCH
    text = outcome.text
    # 第几个文件、第几个 hunk、哪一行不符，三者都要说清
    assert "第 1 个文件" in text, text
    assert "第 2 个 hunk" in text, text
    # 对不上的是这个 hunk 的第 2 行（第 1 行上下文 line four 是对上的）
    assert "hunk 内第 2 行" in text and "文件第 5 行" in text, text
    assert "line five" in text or "LINE five" in text, text
    assert _snapshot(workspace) == before, "被拒绝的补丁动了盘"
    assert not (workspace / BACKUP_DIR).exists(), "拒绝路径不该建备份目录"


def test_a_patch_that_no_longer_matches_after_the_first_hunk_is_not_half_applied(tmp_path):
    """第一个 hunk 能对上、第二个对不上：也不许先写第一处（不许部分应用）。"""
    workspace = _workspace(tmp_path)
    target = workspace / "notes.txt"
    original = BASE.replace("line six", "line SIX")
    target.write_text(original, encoding="utf-8")

    outcome = _run(workspace, NOTES_PATCH)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_CONTEXT_MISMATCH
    assert "第 3 个 hunk" in outcome.text, outcome.text
    assert target.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------- 3. 多文件

MULTI_PATCH = """\
--- a/a.txt
+++ b/a.txt
@@ -1,2 +1,2 @@
 alpha
-beta
+BETA
--- a/b.txt
+++ b/b.txt
@@ -1,2 +1,2 @@
 gamma
-delta
+DELTA
"""


def test_two_files_are_both_written_when_the_patch_is_clean(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (workspace / "b.txt").write_text("gamma\ndelta\n", encoding="utf-8")

    outcome = _run(workspace, MULTI_PATCH)

    assert outcome.ok is True, outcome.text
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha\nBETA\n"
    assert (workspace / "b.txt").read_text(encoding="utf-8") == "gamma\nDELTA\n"
    assert "2 个文件" in outcome.text


def test_one_failing_file_leaves_every_file_untouched(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (workspace / "b.txt").write_text("gamma\nWRONG\n", encoding="utf-8")
    before = _snapshot(workspace)

    outcome = _run(workspace, MULTI_PATCH)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_CONTEXT_MISMATCH
    assert "第 2 个文件" in outcome.text, outcome.text
    assert _snapshot(workspace) == before, "一个文件失败却写了另一个"


def test_a_write_failure_after_the_first_file_rolls_the_earlier_files_back(
        tmp_path, monkeypatch):
    """前置校验全过、写到第二个文件才失败：第一个文件必须回到原样。"""
    workspace = _workspace(tmp_path)
    first = workspace / "a.txt"
    second = workspace / "b.txt"
    first.write_text("alpha\nbeta\n", encoding="utf-8")
    second.write_text("gamma\ndelta\n", encoding="utf-8")

    real_write = agent_patch._write_file
    calls = {"n": 0}

    def flaky(target, data, root, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise agent_write.ToolError("写入失败：文件正被别的程序占用", code="fs_write_failed")
        return real_write(target, data, root, **kwargs)

    monkeypatch.setattr(agent_patch, "_write_file", flaky)

    outcome = _run(workspace, MULTI_PATCH)

    assert outcome.ok is False and outcome.code == "fs_write_failed"
    assert first.read_text(encoding="utf-8") == "alpha\nbeta\n", "第一个文件没有回滚"
    assert second.read_text(encoding="utf-8") == "gamma\ndelta\n"
    assert "回滚" in outcome.text or "已经退回去" in outcome.text, outcome.text


def test_the_same_file_twice_in_one_patch_is_refused(tmp_path):
    """同一个文件出现两段，等于把同一处改两遍：拒绝，别让"第二个 hunk 该对上
    第一个 hunk 的结果"这种猜测决定结果。"""
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    twice = (
        "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n"
        "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n alpha\n-BETA\n+Beta\n"
    )

    outcome = _run(workspace, twice)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_DUPLICATE_FILE
    assert "a.txt" in outcome.text
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha\nbeta\n"


# ---------------------------------------------------------------- 4. 干跑

def test_dry_run_reports_the_plan_and_writes_nothing(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (workspace / "b.txt").write_text("gamma\ndelta\n", encoding="utf-8")
    before = _snapshot(workspace)

    outcome = _run(workspace, MULTI_PATCH, dry_run=True)

    assert outcome.ok is True, outcome.text
    assert "干跑" in outcome.text
    assert "2 个文件" in outcome.text and "2 处" in outcome.text
    assert "没有冲突" in outcome.text
    assert "a.txt" in outcome.text and "b.txt" in outcome.text
    assert _snapshot(workspace) == before, "干跑写了盘"
    assert not (workspace / BACKUP_DIR).exists(), "干跑留下了备份"


def test_dry_run_reports_a_conflict_instead_of_raising(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (workspace / "b.txt").write_text("gamma\nWRONG\n", encoding="utf-8")
    before = _snapshot(workspace)

    outcome = _run(workspace, MULTI_PATCH, dry_run=True)

    assert outcome.ok is False, "有冲突的干跑不许报成功"
    assert outcome.code == agent_patch.PATCH_CONTEXT_MISMATCH
    assert "冲突" in outcome.text and "第 2 个文件" in outcome.text
    # 干跑仍然要告诉调用方"这份补丁本来会改哪些文件"
    assert "a.txt" in outcome.text
    assert _snapshot(workspace) == before


# ---------------------------------------------------------------- 5. 围栏

@pytest.mark.parametrize("header", [
    "--- a/../escape.txt\n+++ b/../escape.txt\n",
    "--- a/sub/../../escape.txt\n+++ b/sub/../../escape.txt\n",
])
def test_a_traversing_path_is_refused_and_nothing_lands_outside(tmp_path, header):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    # 穿越目标**真的存在**且内容与补丁能对上：围栏一旦漏了，这一行就会被改掉
    escape = tmp_path / "escape.txt"
    escape.write_text("alpha\nbeta\n", encoding="utf-8")
    # 第 1 个文件是合法路径：围栏若只落在"写的那一刻"，它会先被写进去（备份目录也就出来了）
    patch = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n"
             + header + "@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n")

    outcome = _run(workspace, patch)

    assert outcome.ok is False
    assert outcome.code == "fs_outside_workspace"
    assert "第 2 个文件" in outcome.text, outcome.text
    assert escape.read_text(encoding="utf-8") == "alpha\nbeta\n", \
        "路径穿越真的写到了工作区外"
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha\nbeta\n"
    # 围栏在**校验阶段**（写之前）：连备份目录都不该被创建过
    assert not (workspace / BACKUP_DIR).exists(), "围栏晚于动手的那一刻：备份目录已经建出来了"


def test_an_absolute_path_outside_the_workspace_is_refused(tmp_path):
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("alpha\nbeta\n", encoding="utf-8")
    patch = (f"--- {outside}\n+++ {outside}\n"
             "@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n")

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == "fs_outside_workspace"
    assert outside.read_text(encoding="utf-8") == "alpha\nbeta\n"


def test_the_backup_area_is_not_writable_through_a_patch(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / BACKUP_DIR).mkdir()
    (workspace / BACKUP_DIR / "x.bak").write_text("alpha\nbeta\n", encoding="utf-8")
    patch = (f"--- a/{BACKUP_DIR}/x.bak\n+++ b/{BACKUP_DIR}/x.bak\n"
             "@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n")

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == "fs_outside_workspace"


# ---------------------------------------------------------------- 6. 硬上限

def _many_files_patch(count: int) -> tuple:
    workspace_files = {}
    chunks = []
    for index in range(count):
        name = f"f{index}.txt"
        workspace_files[name] = "alpha\nbeta\n"
        chunks.append(
            f"--- a/{name}\n+++ b/{name}\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n")
    return "".join(chunks), workspace_files


def test_too_many_files_is_refused_with_the_limit_in_the_reason(tmp_path):
    workspace = _workspace(tmp_path)
    patch, files = _many_files_patch(agent_patch.PATCH_MAX_FILES + 1)
    for name, body in files.items():
        (workspace / name).write_text(body, encoding="utf-8")

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_TOO_LARGE
    assert str(agent_patch.PATCH_MAX_FILES) in outcome.text
    assert "个文件" in outcome.text


def test_too_many_hunks_is_refused_with_the_limit_in_the_reason(tmp_path):
    workspace = _workspace(tmp_path)
    body = "\n".join(f"line{index}" for index in range(1, 200)) + "\n"
    (workspace / "big.txt").write_text(body, encoding="utf-8")
    hunks = []
    for index in range(1, agent_patch.PATCH_MAX_HUNKS + 2):
        hunks.append(
            f"@@ -{index},1 +{index},1 @@\n-line{index}\n+LINE{index}\n")
    patch = "--- a/big.txt\n+++ b/big.txt\n" + "".join(hunks)

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_TOO_LARGE
    assert str(agent_patch.PATCH_MAX_HUNKS) in outcome.text
    assert "处" in outcome.text
    assert (workspace / "big.txt").read_text(encoding="utf-8") == body


def test_an_overlong_patch_is_refused_before_anything_else(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    patch = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+"
             + "x" * (agent_patch.PATCH_MAX_CHARS + 1) + "\n")

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_TOO_LARGE
    assert f"{agent_patch.PATCH_MAX_CHARS}" in outcome.text
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha\nbeta\n"


def test_too_many_body_lines_is_refused_with_the_limit_in_the_reason(tmp_path):
    """行数上限是独立的一条：hunk 数没超、字符数也没超，但正文总行数超了。"""
    workspace = _workspace(tmp_path)
    rows = agent_patch.PATCH_MAX_LINES // 2 + 1
    body = "\n".join(f"row{index}" for index in range(rows))
    (workspace / "long.txt").write_text(body + "\n", encoding="utf-8")
    context = "".join(f" row{index}\n" for index in range(rows))
    patch = ("--- a/long.txt\n+++ b/long.txt\n"
             + f"@@ -1,{rows} +1,{rows} @@\n" + context
             + f"@@ -1,{rows} +1,{rows} @@\n" + context)

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == agent_patch.PATCH_TOO_LARGE
    assert str(agent_patch.PATCH_MAX_LINES) in outcome.text
    assert (workspace / "long.txt").read_text(encoding="utf-8") == body + "\n"


def test_a_directory_target_is_a_readable_refusal(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / "folder").mkdir()
    patch = ("--- a/folder\n+++ b/folder\n"
             "@@ -1,1 +1,1 @@\n-a\n+b\n")

    outcome = _run(workspace, patch)

    assert outcome.ok is False and outcome.code == "fs_is_directory"
    assert "folder" in outcome.text


def test_the_limits_are_the_declared_numbers():
    """上限是声明过的常数（改它们必须同时改这条用例，逼一次人看报告）。"""
    assert agent_patch.PATCH_MAX_CHARS == 200_000
    assert agent_patch.PATCH_MAX_FILES == 16
    assert agent_patch.PATCH_MAX_HUNKS == 64
    assert agent_patch.PATCH_MAX_LINES == 4_000


# ---------------------------------------------------------------- 7. 坏形状

#: 每一份都必须是"可读的拒绝"：不抛异常、有原因码、磁盘零改动。
BROKEN_PATCHES = {
    "empty": "",
    "no_header": "@@ -1,1 +1,1 @@\n-a\n+b\n",
    "header_without_hunks": "--- a/a.txt\n+++ b/a.txt\n",
    "hunk_header_only_minus": "--- a/a.txt\n+++ b/a.txt\n@@ -1,1\n-a\n+b\n",
    "bad_hunk_numbers": "--- a/a.txt\n+++ b/a.txt\n@@ -x,y +z @@\n-a\n+b\n",
    "body_shorter_than_the_counts": "--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n a\n-b\n+B\n",
    "body_longer_than_the_counts": (
        "--- a/a.txt\n+++ b/a.txt\n@@ -1,1 +1,1 @@\n a\n-b\n+B\n c\n"),
    "unknown_prefix": "--- a/a.txt\n+++ b/a.txt\n@@ -1,1 +1,1 @@\n?a\n-b\n+B\n",
    "not_a_patch_at_all": "把 notes.txt 第二行改成 TWO\n",
    "new_file": "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,1 @@\n+hello\n",
    "deleted_file": "--- a/a.txt\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-alpha\n",
    "binary": ("Binary files a/a.txt and b/a.txt differ\n"),
    "rename": ("diff --git a/a.txt b/c.txt\nsimilarity index 100%\n"
               "rename from a.txt\nrename to c.txt\n"),
    "office_target": "--- a/book.xlsx\n+++ b/book.xlsx\n@@ -1,1 +1,1 @@\n-a\n+b\n",
}


@pytest.mark.parametrize("case", sorted(BROKEN_PATCHES), ids=sorted(BROKEN_PATCHES))
def test_a_broken_patch_is_a_readable_refusal_not_an_exception(tmp_path, case):
    workspace = _workspace(tmp_path)
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (workspace / "book.xlsx").write_bytes(b"PK\x03\x04not-really")
    before = _snapshot(workspace)

    outcome = _run(workspace, BROKEN_PATCHES[case])

    assert outcome.ok is False, outcome.text
    assert outcome.code, "拒绝必须带原因码（界面据此不冒充执行失败）"
    assert outcome.code != "tool_exception", "工具边界被告警了：拒绝路径抛了异常"
    assert _snapshot(workspace) == before, f"{case}: 被拒绝的补丁改了盘"
    if outcome.code == agent_patch.PATCH_FORMAT:
        # 格式类拒绝要能定位到行：模型据此改补丁，而不是整份重写
        assert "第" in outcome.text and "行" in outcome.text, outcome.text


def test_a_missing_target_file_is_a_readable_refusal(tmp_path):
    workspace = _workspace(tmp_path)

    outcome = _run(workspace, NOTES_PATCH)

    assert outcome.ok is False and outcome.code == "fs_not_found"
    assert "notes.txt" in outcome.text
    assert not (workspace / "notes.txt").exists(), "补丁不许顺手把文件建出来"


def test_patch_is_not_null_and_not_empty(tmp_path):
    workspace = _workspace(tmp_path)

    assert _run(workspace, "").code == agent_patch.PATCH_EMPTY
    assert _run(workspace, "   \n\n").code == agent_patch.PATCH_EMPTY


# ---------------------------------------------------------------- 8. 审计口径

def test_the_patch_body_never_reaches_the_audit_log(tmp_path):
    """patch 正文里就是文件内容（可能含凭据）：审计只许留长度，不许留原文。"""
    from pet.chat.agent_tools import AgentAuditLog

    workspace = _workspace(tmp_path)
    secret = "AKIA" + "Z" * 16
    (workspace / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    patch = ("--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n alpha\n"
             f"-beta\n+{secret}\n")
    audit = AgentAuditLog(tmp_path / "audit.jsonl")
    registry = agent_registry(AgentRuntime(write_root=workspace), audit=audit)
    outcome = registry.run("fs_patch", {"patch": patch})

    assert outcome.ok is True, outcome.text
    raw = Path(audit.path).read_text(encoding="utf-8")
    assert secret not in raw, "补丁正文进了审计日志"
    assert "patch_chars" in raw


def test_fs_undo_can_put_a_patched_file_back(tmp_path):
    workspace = _workspace(tmp_path)
    target = workspace / "notes.txt"
    target.write_text(BASE, encoding="utf-8")
    registry = _registry(workspace)

    assert registry.run("fs_patch", {"patch": NOTES_PATCH}).ok is True
    undone = registry.run("fs_undo", {"path": "notes.txt"})

    assert undone.ok is True, undone.text
    assert target.read_text(encoding="utf-8") == BASE


# ---------------------------------------------------------------- 9. 装配

def test_the_tool_is_only_mounted_where_a_workspace_exists(tmp_path):
    workspace = _workspace(tmp_path)
    mounted = {tool.name: tool for tool in agent_registry(AgentRuntime(write_root=workspace)).tools}
    assert "fs_patch" in mounted
    spec = mounted["fs_patch"]
    assert spec.read_only is False and spec.destructive is True
    assert spec.concurrent_safe is False
    assert spec.result_budget is None
    assert spec.parameters["required"] == ["patch"]
    assert "dry_run" in spec.parameters["properties"]

    read_only = agent_registry(AgentRuntime(fs_roots=(workspace,)))
    assert "fs_patch" not in read_only.names

    # 写事务面（`write_tools`）一个工具都没多：调度器直接调那个工厂，定时任务因此不会
    # 静默拿到"一次改多个文件"的入口（`test_agent_directory_ops` 也钉着这一条）。
    assert "fs_patch" not in {tool.name for tool in agent_write.write_tools(workspace)}


def test_the_description_says_when_to_use_patch_and_when_to_stay_with_fs_edit(tmp_path):
    """工具描述是模型唯一能读到的说明书：分工必须写在里面。"""
    workspace = _workspace(tmp_path)
    spec = {tool.name: tool for tool in agent_registry(
        AgentRuntime(write_root=workspace)).tools}["fs_patch"]

    text = spec.description
    assert "fs_edit" in text and "fs_write" in text
    assert "dry_run" in text
    assert "要么全" in text or "整份" in text


def test_the_planner_prompt_advertises_patch_only_when_it_is_mounted(tmp_path):
    from pet.chat import agent_tools as at

    workspace = _workspace(tmp_path)
    mounted = at.planner_prompt(agent_registry(AgentRuntime(write_root=workspace)))
    assert "fs_patch" in mounted
    plain = at.planner_prompt(agent_registry(AgentRuntime(fs_roots=(workspace,))))
    assert "fs_patch" not in plain


# ---------------------------------------------------------------- 10. 性能基线

def _three_file_nine_hunk_patch() -> tuple:
    """3 个文件 × 3 个 hunk（任务里点名的那一档），返回 (patch, {名字: 原文})。"""
    chunks = []
    bodies = {}
    for index in range(3):
        name = f"perf{index}.txt"
        lines = [f"keep {index} {row}" for row in range(1, 31)]
        bodies[name] = "\n".join(lines) + "\n"
        chunks.append(f"--- a/{name}\n+++ b/{name}\n")
        for row in (3, 14, 25):
            chunks.append(
                f"@@ -{row - 1},2 +{row - 1},2 @@\n"
                f" keep {index} {row - 1}\n"
                f"-keep {index} {row}\n"
                f"+CHANGED {index} {row}\n")
    return "".join(chunks), bodies


def test_a_three_file_nine_hunk_patch_applies_in_one_call(tmp_path):
    workspace = _workspace(tmp_path)
    patch, bodies = _three_file_nine_hunk_patch()
    for name, body in bodies.items():
        (workspace / name).write_text(body, encoding="utf-8")

    outcome = _run(workspace, patch)

    assert outcome.ok is True, outcome.text
    assert "3 个文件" in outcome.text and "9 处" in outcome.text
    for index, name in enumerate(bodies):
        text = (workspace / name).read_text(encoding="utf-8")
        for row in (3, 14, 25):
            assert f"CHANGED {index} {row}" in text
        assert "keep 0 1" in text or index > 0


def test_importing_the_module_pulls_in_no_qt_and_no_threads():
    """纯逻辑层：不许 import Qt、不许起线程（与写族其它模块同一口径）。"""
    import subprocess
    import sys

    code = (
        "import sys; import pet.chat.agent_patch;"
        "assert 'PySide6' not in sys.modules, 'agent_patch 拖进了 Qt';"
        "import threading; assert threading.active_count() == 1, 'agent_patch 起了线程'"
    )
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            env=env, timeout=120)
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------- 11. 真派发链路

class _FakeEndpoint:
    """回放 JSON 响应（不访问外网）：证明 fs_patch 真的在 planner 的工具表里。"""

    def __init__(self, responses):
        import http.server
        import json
        import threading

        self.responses = list(responses)
        self.requests: list = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(
                    self.rfile.read(int(self.headers.get('Content-Length', 0))).decode('utf-8'))
                endpoint.requests.append(body)
                message = endpoint.responses.pop(0)
                out = json.dumps({'choices': [{'message': message}]}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_address[1]}'


def test_the_model_can_reach_fs_patch_through_the_real_planner_loop(tmp_path):
    """真 provider + 真注册表：planner 的工具表里有 fs_patch，结果按不可信信封回到模型。"""
    import json
    import threading

    from pet.chat import agent_tools as at
    from pet.chat.models import ProviderConfig, WebSearchSettings
    from pet.chat.providers import OpenAICompatibleProvider

    workspace = _workspace(tmp_path)
    (workspace / "notes.txt").write_text(BASE, encoding="utf-8")
    calls = [{'id': 'c1', 'type': 'function',
              'function': {'name': 'fs_patch',
                           'arguments': json.dumps({'patch': NOTES_PATCH}, ensure_ascii=False)}}]
    responses = [
        {'role': 'assistant', 'content': '', 'tool_calls': calls},
        {'role': 'assistant', 'content': '无需工具'},
        {'role': 'assistant', 'content': '改好了'},
    ]
    runtime = at.AgentRuntime(max_rounds=3, write_root=workspace, fs_roots=(workspace,))
    config = ProviderConfig('t', base_url='http://127.0.0.1:1', model='m')
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime
    with _FakeEndpoint(responses) as endpoint:
        config.base_url = endpoint.url
        list(OpenAICompatibleProvider().stream(
            [{'role': 'user', 'content': '把 notes.txt 里三处改掉'}], config,
            threading.Event()))
    planners = [body for body in endpoint.requests if 'tools' in body]
    names = [tool['function']['name'] for tool in planners[0]['tools']]
    assert 'fs_patch' in names, names
    # 结果回到模型：带不可信信封，且说清了改了几处
    tool_message = [message for message in planners[-1]['messages']
                    if message.get('role') == 'tool'][0]
    assert at.UNTRUSTED_NOTE in tool_message['content']
    assert "3 处" in tool_message['content']
    assert (workspace / "notes.txt").read_text(encoding="utf-8").count("line TWO") == 1


# ---------------------------------------------------------------- 12. 写授权

def test_the_write_authorisation_layer_asks_before_a_patch_overwrites(tmp_path):
    """`fs_patch` 与 `fs_edit` 同一个危险类（覆盖已有文件）：要确认的那一档会问。"""
    from pet.chat import exec_trust

    workspace = _workspace(tmp_path)
    kind, _target = agent_write.write_kind_and_target("fs_patch", {"patch": NOTES_PATCH},
                                                      workspace)
    assert kind == exec_trust.WRITE_KIND_OVERWRITE, 'fs_patch 被当成「新建」放过了'

    registry = ToolRegistry(agent_patch.patch_tools(
        workspace, (workspace,), trust=exec_trust.WRITE_TRUST_CONFIRM))
    outcome = registry.run("fs_patch", {"patch": NOTES_PATCH})

    assert outcome.ok is False
    assert outcome.code == "no_surface", outcome.code
    assert "没有执行" in outcome.text
    assert not (workspace / "notes.txt").exists(), "被拒的那一次动了盘"


def test_a_dry_run_does_not_ask_for_confirmation(tmp_path):
    """干跑不可能改任何东西：问"要不要确认一次校验"只会白打断用户。"""
    from pet.chat import exec_trust

    workspace = _workspace(tmp_path)
    (workspace / "notes.txt").write_text(BASE, encoding="utf-8")
    registry = ToolRegistry(agent_patch.patch_tools(
        workspace, (workspace,), trust=exec_trust.WRITE_TRUST_CONFIRM))

    outcome = registry.run("fs_patch", {"patch": NOTES_PATCH, "dry_run": True})

    assert outcome.ok is True, outcome.text
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == BASE


# ---------------------------------------------------------------- 13. 真实 git diff 形状

def test_a_git_diff_with_its_own_headers_is_accepted(tmp_path):
    """模型最可能粘的就是 `git diff` 的输出：`diff --git` / `index` 等头不该让它失败。"""
    workspace = _workspace(tmp_path)
    (workspace / "notes.txt").write_text(BASE, encoding="utf-8")
    patch = (
        "diff --git a/notes.txt b/notes.txt\n"
        "index 3f78685..1b9d4a2 100644\n"
        "--- a/notes.txt\n"
        "+++ b/notes.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " line one\n"
        "-line two\n"
        "+line TWO\n"
    )

    outcome = _run(workspace, patch)

    assert outcome.ok is True, outcome.text
    assert "line TWO" in (workspace / "notes.txt").read_text(encoding="utf-8")


def test_a_git_quoted_non_ascii_path_is_decoded(tmp_path):
    """git 默认把非 ASCII 路径写成八进制转义（`"a/\346\226\207..."`）：解得开才可用。"""
    workspace = _workspace(tmp_path)
    name = "文档.txt"
    (workspace / name).write_bytes("第一行\n第二行\n".encode("utf-8"))
    patch = (
        '--- "a/\346\226\207\346\241\243.txt"\n'
        '+++ "b/\346\226\207\346\241\243.txt"\n'
        "@@ -1,2 +1,2 @@\n 第一行\n-第二行\n+第二行（改）\n"
    )

    outcome = _run(workspace, patch)

    assert outcome.ok is True, outcome.text
    assert (workspace / name).read_text(encoding="utf-8") == "第一行\n第二行（改）\n"
    assert name in outcome.text


def test_appending_at_the_end_of_a_file_without_a_final_newline_does_not_glue_lines(tmp_path):
    """纯插入到"末行没有换行"的文件尾巴：新行不许和原来那一行粘成一行。"""
    workspace = _workspace(tmp_path)
    target = workspace / "tail.txt"
    target.write_text("alpha\nbeta", encoding="utf-8")
    patch = ("--- a/tail.txt\n+++ b/tail.txt\n"
             "@@ -2,0 +3,1 @@\n+gamma\n")

    outcome = _run(workspace, patch)

    assert outcome.ok is True, outcome.text
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\ngamma\n"
