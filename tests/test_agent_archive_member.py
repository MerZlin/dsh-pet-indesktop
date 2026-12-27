# -*- coding: utf-8 -*-
"""P5：文件处理剩下的两个洞——「按名字抽包内成员」的工具入口 + `fs_read` 认无 BOM UTF-16。

上一批（`docs/PR-REPORT-FILE-HANDLING-2026-10-31.md`「本批没做」）留了两条口子：

* **#5**：`extract_member_text(path, name)` 是公开 API 且有用例，但**没有 agent 工具
  入口**——模型拿不到「只抽压缩包里那一个成员」的能力，只能让用户先解压；
* **#8**：`fs_structured.read_text_page` 走 `_candidate_ladder`（另一套候选表），附件链
  与 `fs_document` 已经认无 BOM UTF-16，工具侧的 `fs_read` 还不认（含 0x00 直接按
  二进制拒掉）。

本文件**只钉用户可见的结果**：工具真的挂在注册表上（模型摸得到）、越界路径真的被拒、
成员不存在说的是一句人话、超限真的被截断且**标出来**、读无 BOM UTF-16 的文件不报
「这不是文本文件」。内部实现（走哪个工厂、`_candidate_ladder` 长什么样）不在断言里。
"""

from __future__ import annotations

import gzip
import os
import tarfile
import zipfile
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.chat import agent_tools as at  # noqa: E402
from pet.chat.fs_structured import FS_READ_MAX_BYTES, FS_READ_MAX_CHARS  # noqa: E402

TOOL = "fs_archive_member"


# ---------------------------------------------------------------- 夹具

def _zip(root: Path, name: str, entries: dict) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for member, payload in entries.items():
            archive.writestr(member, payload)
    return path


def _registry(workspace: Path):
    return at.agent_registry(at.AgentRuntime(fs_roots=(workspace,)))


def _run(workspace: Path, **args):
    return _registry(workspace).run(TOOL, args)


def _files(root: Path) -> list:
    return sorted(p for p in root.rglob("*") if p.is_file())


# =========================================================== 1 挂载与声明

def test_the_tool_is_mounted_where_the_model_can_reach_it(tmp_path):
    """没有挂载就没有能力：模型看不到的工具等于没做。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    registry = _registry(workspace)
    assert TOOL in registry.names, f"注册表里没有 {TOOL}：{registry.names}"


def test_the_tool_declares_itself_read_only_and_concurrent_safe(tmp_path):
    """只读三件套：`read_only=True` / `destructive=False` / 并发安全。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = {spec.name: spec for spec in _registry(workspace).tools}[TOOL]
    assert (tool.read_only, tool.destructive, tool.concurrent_safe) == (True, False, True)
    assert tool.timeout_s is not None and tool.timeout_s > 0, "读压缩包必须有墙钟预算"
    assert tool.result_budget is not None, "证据型工具必须有每工具结果预算"


def test_the_parameter_contract_is_path_plus_member(tmp_path):
    """参数契约：`path` + `member` 必填（模型读 schema，不能靠猜参数名）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = {spec.name: spec for spec in _registry(workspace).tools}[TOOL]
    schema = tool.parameters
    assert schema["type"] == "object"
    assert {"path", "member"} <= set(schema["properties"])
    assert list(schema["required"]) == ["path", "member"]


# =========================================================== 2 抽成员

def test_a_named_member_is_extracted_without_touching_the_others(tmp_path):
    """只抽点名的那一个：另一个成员的正文一个字都不许出现（否则等于整包展开）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {
        "文档/说明.txt": "这是压缩包里的说明",
        "文档/别处.txt": "这一份不该被抽出来",
    })
    outcome = _run(workspace, path=str(archive), member="文档/说明.txt")
    assert outcome.ok is True, outcome.text
    assert "这是压缩包里的说明" in outcome.text
    assert "这一份不该被抽出来" not in outcome.text
    assert "文档/说明.txt" in outcome.text, "结果里要说清抽的是哪个成员"


def test_a_member_of_a_tar_gz_can_be_extracted_too(tmp_path):
    """同一份入口要认 `.tar.gz`（压缩格式不是只有 zip）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = workspace / "日志.tar.gz"
    payload = "压缩日志正文".encode("utf-8")
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("logs/app.log")
        info.size = len(payload)
        import io

        tar.addfile(info, io.BytesIO(payload))

    outcome = _run(workspace, path=str(archive), member="logs/app.log")
    assert outcome.ok is True, outcome.text
    assert "压缩日志正文" in outcome.text


def test_a_gz_file_exposes_its_single_member(tmp_path):
    """单文件 `.gz` 只有一个成员（名字是去掉 `.gz` 的那一段）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = workspace / "app.log.gz"
    archive.write_bytes(gzip.compress("压缩过的一份日志".encode("utf-8")))

    outcome = _run(workspace, path=str(archive), member="app.log")
    assert outcome.ok is True, outcome.text
    assert "压缩过的一份日志" in outcome.text


def test_extracting_a_member_never_writes_anything_to_disk(tmp_path):
    """只读不落地：成员名里带 `../` 也一样，一个字节都不许写到磁盘。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "坏名字.zip", {"../../evil.txt": "逃逸"})
    before = _files(tmp_path)

    outcome = _run(workspace, path=str(archive), member="../../evil.txt")

    assert outcome.ok is True, outcome.text
    assert "逃逸" in outcome.text
    assert _files(tmp_path) == before, "读压缩包不许产生任何文件"


# =========================================================== 3 失败的三种说法

def test_a_missing_member_gives_a_readable_error(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {"a.txt": "甲"})

    outcome = _run(workspace, path=str(archive), member="没有这个.txt")

    assert outcome.ok is False
    assert outcome.code == "archive_no_member", outcome.code
    assert "没有这个.txt" in outcome.text, "错误里必须带模型给的那个名字，它才好改"


def test_a_member_name_is_required(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {"a.txt": "甲"})

    outcome = _run(workspace, path=str(archive))

    assert outcome.ok is False
    assert outcome.code == "archive_no_member_name", outcome.code
    assert "成员" in outcome.text


def test_a_plain_file_says_it_is_not_an_archive(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    plain = workspace / "note.txt"
    plain.write_text("不是压缩包", encoding="utf-8")

    outcome = _run(workspace, path=str(plain), member="a.txt")

    assert outcome.ok is False
    assert outcome.code == "archive_unsupported", outcome.code
    assert "压缩包" in outcome.text


def test_a_missing_archive_says_it_does_not_exist(tmp_path):
    """文件不存在 ≠ 压缩包损坏：`fs_read` 说 `fs_not_found`，这里同一口径。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    outcome = _run(workspace, path=str(workspace / "没有.zip"), member="a.txt")

    assert outcome.ok is False
    assert outcome.code == "fs_not_found", outcome.code
    assert "不存在" in outcome.text


def test_a_directory_path_points_at_fs_list(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    outcome = _run(workspace, path=str(workspace), member="a.txt")

    assert outcome.ok is False
    assert outcome.code == "fs_is_directory", outcome.code
    assert "目录" in outcome.text


def test_an_offset_beyond_the_total_cap_says_to_extract_first(tmp_path):
    """`offset` 到单次读取上限时给下一步（不是原地空转的"下一页"）。"""
    from pet.chat.agent_tools import FS_ARCHIVE_MEMBER_TOTAL_CHARS

    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {"a.txt": "甲"})

    outcome = _run(workspace, path=str(archive), member="a.txt",
                   offset=FS_ARCHIVE_MEMBER_TOTAL_CHARS)

    assert outcome.ok is False
    assert outcome.code == "fs_bad_offset", outcome.code
    assert "fs_read" in outcome.text, "要给出下一步"


@pytest.mark.parametrize("name", ["x.7z", "x.rar", "x.bz2"])
def test_an_unsupported_format_gives_the_next_step(tmp_path, name):
    """读不了的格式不许含糊成「暂不支持」：要说清为什么、下一步做什么。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    path = workspace / name
    path.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)

    outcome = _run(workspace, path=str(path), member="a.txt")

    assert outcome.ok is False
    assert outcome.code == "archive_unsupported", outcome.code
    assert "解压" in outcome.text, outcome.text


def test_a_binary_member_says_it_is_not_text(tmp_path):
    """图片成员不是文本：说明白，不要吐一屏替换字符。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {
        "图.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
    })

    outcome = _run(workspace, path=str(archive), member="图.png")

    assert outcome.ok is False
    assert outcome.code == "archive_member_not_text", outcome.code
    assert "\ufffd" not in outcome.text, "不许用替换字符顶上"


# =========================================================== 4 越界与上限

def test_a_path_outside_the_roots_is_refused(tmp_path):
    """读根围栏：白名单之外的压缩包一个字节都不许读。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = _zip(tmp_path, "外面的.zip", {"a.txt": "外面的字"})

    outcome = _run(workspace, path=str(outside), member="a.txt")

    assert outcome.ok is False
    assert outcome.code == "fs_outside_whitelist", outcome.code
    assert "外面的字" not in outcome.text


def test_an_oversized_member_is_capped_and_the_truncation_is_marked(tmp_path):
    """超限必须是**被标出来的**截断，不是悄悄少给一半。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    body = "".join(f"第{index:05d}行\n" for index in range(3000))   # 30000 字
    archive = _zip(workspace, "长.zip", {"长.txt": body})

    first = _run(workspace, path=str(archive), member="长.txt")

    assert first.ok is True, first.text
    assert "truncated=true" in first.text, first.text[-300:]
    assert "has_more=true" in first.text, first.text[-300:]
    assert "第00000行" in first.text
    assert "第02999行" not in first.text, "默认一页只给 20000 字"
    assert len(first.text) < len(body), "正文没有截断的迹象"

    next_offset = int(first.text.split("next_offset=")[1].split("，")[0].split(")")[0])
    second = _run(workspace, path=str(archive), member="长.txt", offset=next_offset)

    assert second.ok is True, second.text
    assert "第02999行" in second.text
    assert "has_more=false" in second.text, second.text[-300:]
    assert "truncated=false" in second.text, second.text[-300:]


def test_a_member_within_the_page_limit_is_not_marked_as_truncated(tmp_path):
    """反向用例：装得下就不许乱标截断（标了模型会以为还有下一页）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "短.zip", {"短.txt": "一小段正文"})

    outcome = _run(workspace, path=str(archive), member="短.txt")

    assert outcome.ok is True, outcome.text
    assert "has_more=false" in outcome.text
    assert "truncated=false" in outcome.text


def test_an_empty_member_says_it_is_empty_not_end_of_file(tmp_path):
    """空成员 ≠ 读到末尾：两句话说反了，模型会以为内容在下一页。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "空.zip", {"空.txt": ""})

    outcome = _run(workspace, path=str(archive), member="空.txt")

    assert outcome.ok is True, outcome.text
    assert "has_more=false" in outcome.text
    assert "空文件" in outcome.text, outcome.text


def test_an_offset_past_the_member_end_returns_an_empty_page(tmp_path):
    """offset 翻过头不是错误（与 `fs_read` 同一条契约：成功 + 空页 + 说明）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "短.zip", {"短.txt": "一小段正文"})

    outcome = _run(workspace, path=str(archive), member="短.txt", offset=500)

    assert outcome.ok is True, outcome.text
    assert "has_more=false" in outcome.text
    assert "已到或超过" in outcome.text, outcome.text


def test_the_page_limit_is_honoured_when_the_model_asks_for_one(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {"a.txt": "甲" * 500})

    outcome = _run(workspace, path=str(archive), member="a.txt", limit=100)

    assert outcome.ok is True, outcome.text
    assert outcome.text.count("甲") == 100, "limit 就是本页最多多少字"
    assert "limit=100" in outcome.text
    assert "has_more=true" in outcome.text


@pytest.mark.parametrize("args, code", [
    ({"limit": 0}, "fs_bad_limit"),
    ({"limit": -5}, "fs_bad_limit"),
    ({"limit": 999999}, "fs_limit_too_large"),
    ({"offset": -1}, "fs_bad_offset"),
    ({"offset": 1.5}, "fs_bad_offset"),
    ({"limit": "abc"}, "fs_bad_limit"),
])
def test_paging_arguments_are_validated_like_fs_read(tmp_path, args, code):
    """分页参数与 `fs_read` 同一口径（静默取整与超上限都拒绝，码也一样）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    archive = _zip(workspace, "资料.zip", {"a.txt": "甲"})

    outcome = _run(workspace, path=str(archive), member="a.txt", **args)

    assert outcome.ok is False
    assert outcome.code == code, (outcome.code, outcome.text)


# =========================================================== 5 fs_read 认无 BOM UTF-16

def _utf16_lines(repeat: int) -> str:
    return "".join(f"第{index:06d}行 abcdefghij\n" for index in range(repeat))


def test_fs_read_reads_a_small_utf16_file_without_bom(tmp_path):
    """小文件走整份解码这条路（`decode_bytes` 上一批已经认了，这里钉住工具侧）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "无bom-小.txt"
    target.write_bytes(_utf16_lines(20).encode("utf-16-le"))

    outcome = _registry(workspace).run("fs_read", {"path": str(target)})

    assert outcome.ok is True, outcome.text
    assert "第000000行" in outcome.text
    assert "\ufffd" not in outcome.text


def test_fs_read_streams_a_large_utf16_file_without_bom(tmp_path):
    """真实形态：> 200 KB 的无 BOM UTF-16LE 日志（走 `read_text_page` 的流式分支）。

    #8 的洞就在这条路上：`_candidate_ladder` 看到 0x00 就按二进制拒掉，
    用户拿到的是「这不是文本文件（含 NUL 字节）」——而同一份文件按附件发进来
    （`decode_bytes`）是能读的。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "无bom-大.txt"
    payload = _utf16_lines(8000).encode("utf-16-le")
    assert len(payload) > FS_READ_MAX_BYTES, "这条用例必须走流式分支才有效"
    target.write_bytes(payload)

    outcome = _registry(workspace).run("fs_read", {"path": str(target)})

    assert outcome.ok is True, outcome.text
    assert "第000000行" in outcome.text
    assert "streaming=true" in outcome.text, outcome.text[-300:]
    assert "UTF-16-LE" in outcome.text, "编码要如实播报（不能悄悄当成 UTF-8）"
    assert "\ufffd" not in outcome.text


def test_fs_read_streams_a_large_utf16be_file_without_bom(tmp_path):
    """字节序反过来同样成立（探针按字节奇偶判方向，不是写死小端）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "无bom-大be.txt"
    payload = _utf16_lines(8000).encode("utf-16-be")
    assert len(payload) > FS_READ_MAX_BYTES
    target.write_bytes(payload)

    outcome = _registry(workspace).run("fs_read", {"path": str(target)})

    assert outcome.ok is True, outcome.text
    assert "第000000行" in outcome.text
    assert "UTF-16-BE" in outcome.text, outcome.text[-300:]


def test_fs_read_pages_through_a_large_utf16_file(tmp_path):
    """流式分支要能续读：`next_offset` 给的是**字符**偏移，第二页接着往下。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "无bom-续读.txt"
    target.write_bytes(_utf16_lines(8000).encode("utf-16-le"))

    first = _registry(workspace).run("fs_read", {"path": str(target)})
    assert first.ok is True, first.text
    assert "has_more=true" in first.text
    next_offset = int(first.text.split("next_offset=")[1].split("，")[0].split(")")[0])

    second = _registry(workspace).run(
        "fs_read", {"path": str(target), "offset": next_offset})

    assert second.ok is True, second.text
    assert f"offset={next_offset}" in second.text
    assert "第000000行" not in second.text, "第二页不该回到开头"


def test_fs_document_shares_the_same_ladder(tmp_path):
    """`fs_document` 的文本分支走的是**同一个** `read_text_page`：一起吃到探针。

    两个入口各说一套编码判定是这条链上最容易分裂的地方（附件链与工具链就是这么分家的），
    所以顺手钉一次「同一个大文件、两个工具都能读」。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "无bom-大.txt"
    target.write_bytes(_utf16_lines(8000).encode("utf-16-le"))

    outcome = _registry(workspace).run("fs_document", {"path": str(target)})

    assert outcome.ok is True, outcome.text
    assert "第000000行" in outcome.text
    assert "\ufffd" not in outcome.text


def test_a_real_binary_with_nuls_is_still_refused_by_fs_read(tmp_path):
    """探针只认「有奇偶规律 + 解得开 + 控制字符极少」的那一类，真二进制照样拒。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "真二进制.bin"
    target.write_bytes(bytes(range(256)) * 2000)

    outcome = _registry(workspace).run("fs_read", {"path": str(target)})

    assert outcome.ok is False
    assert outcome.code == "fs_binary", outcome.code


def test_a_leading_zero_low_byte_is_still_not_guessed_as_utf16(tmp_path):
    """已知边界（上一批写进 docstring 的两颗例外之一）：首字符低字节为 0 不猜。

    样本来自 `tests/file_corpus.py` 的 `utf16/no_bom.txt`：前面四个垃圾字节能被
    "解出来"，但它们是二进制文件的常见形态——宁可不猜。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "垃圾头.txt"
    body = b"\x00\x01\x02\x03" + ("无 BOM 的 16 位内容" * 40000).encode("utf-16-le")
    assert len(body) > FS_READ_MAX_BYTES
    target.write_bytes(body)

    outcome = _registry(workspace).run("fs_read", {"path": str(target)})

    assert outcome.ok is False
    assert outcome.code == "fs_binary", outcome.code
