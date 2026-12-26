# -*- coding: utf-8 -*-
"""附件的五类边角：目录 / 压缩包 / 大文件 / 编码 / 路径。

用户原话：「agent 的文件处理这一块一定要好要全」。B3 批把表格 / 幻灯片 / PDF 接进来
之后，真正会用到的边角还没兜住——拖一个文件夹进来是**完全静默**的（既不加也不说），
压缩包直接回"暂不支持"，一份 30MB 的日志被**拒收**（而不是"只带前 20 万字并说清楚"），
没有 BOM 的 UTF-16 被当成二进制，路径拼写（NFC/NFD）不一致的文件也是静默消失。

本文件按五类各给**会痛的真实样本**，并钉住两条不变量：

1. **添加阶段零解析**：把解析器换成"被调用即 AssertionError"的炸弹，
   `validate_attachment_additions` 走完仍然是零调用（文件夹只 scandir，压缩包只 stat）；
2. **绝不静默丢弃**：任何被拒/被截断/被跳过的东西都必须有一条用户能读的说明。
"""

from __future__ import annotations

import os
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from pet.chat.attachments import (
    MAX_ATTACHMENTS,
    MAX_TEXT_TOTAL_CHARS,
    AttachmentContentError,
    extract_archive_text,
    read_text_attachment,
    validate_attachment_additions,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.chat.attachment_archive import (  # noqa: E402
    MAX_ARCHIVE_MEMBER_BYTES,
    MAX_ARCHIVE_MEMBERS,
    MAX_ARCHIVE_TOTAL_BYTES,
    ArchiveError,
)
from pet.chat.attachment_sources import (  # noqa: E402
    MAX_FOLDER_DEPTH,
    MAX_FOLDER_FILES,
    MAX_FOLDER_TOTAL_BYTES,
)
from pet.chat.attachment_tray import AttachmentTray  # noqa: E402
from pet.chat.fs_structured import StructuredError, decode_bytes  # noqa: E402


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _text(tmp_path: Path, name: str, chars: int) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * chars, encoding="utf-8")
    return path


def _tree_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def _tray(paths) -> AttachmentTray:
    _app()
    tray = AttachmentTray()
    tray.add_attachments([str(p) for p in paths])
    return tray


# =========================================================== 1 目录与批量

class TestDroppedFolder:
    """拖进来一个文件夹：递归列文件、有上限、超限与跳过都有一条说明。"""

    def test_a_folder_is_expanded_recursively_instead_of_disappearing(self, tmp_path):
        """真实样本：把「下载/项目资料」整个文件夹拖进输入框。"""
        folder = tmp_path / "项目资料"
        (folder / "里层").mkdir(parents=True)
        a = _text(folder, "说明.txt", 20)
        b = _text(folder, "数据.csv", 20)
        c = _text(folder / "里层", "结论.md", 20)

        accepted, warnings = validate_attachment_additions([], [folder])

        assert set(accepted) == {a.resolve(), b.resolve(), c.resolve()}
        assert warnings == [], "正常文件夹不该有告警"
        assert folder.resolve() not in accepted, "文件夹本身不是附件"

    def test_an_empty_folder_says_it_is_empty_not_that_nothing_supported(self, tmp_path):
        """空文件夹与"只有不支持的文件"必须说成两句话（第一版把后者说成"是空的"）。"""
        empty = tmp_path / "空文件夹"
        empty.mkdir()
        accepted, warnings = validate_attachment_additions([], [empty])
        assert accepted == []
        assert "是空的" in warnings[0], warnings

        only_exe = tmp_path / "只有安装包"
        only_exe.mkdir()
        for index in range(3):
            (only_exe / f"setup{index}.exe").write_bytes(b"MZ\x90\x00" + b"\x00" * 16)
        accepted, warnings = validate_attachment_additions([], [only_exe])
        assert accepted == []
        assert "是空的" not in warnings[0], warnings
        assert "3 个文件" in warnings[0], warnings

    def test_a_folder_dropped_on_a_full_tray_says_the_slots_are_gone(self, tmp_path):
        """名额已满时不许说"文件夹里没有文件"——那时根本没展开。"""
        existing = [_text(tmp_path, f"e{index}.txt", 4) for index in range(MAX_ATTACHMENTS)]
        folder = tmp_path / "满员之后"
        folder.mkdir()
        _text(folder, "有一个.txt", 4)

        accepted, warnings = validate_attachment_additions(existing, [folder])

        assert accepted == []
        assert len(warnings) == 1
        assert "名额已经用完" in warnings[0], warnings
        assert "是空的" not in warnings[0]

    def test_a_folder_with_only_unsupported_files_says_why(self, tmp_path):
        """真实样本：拖了一个只有安装包/图片的文件夹——必须说一句话，不能什么都不发生。"""
        folder = tmp_path / "安装包"
        folder.mkdir()
        (folder / "setup.exe").write_bytes(b"MZ\x90\x00" + b"\x00" * 32)
        (folder / "readme.doc").write_bytes(b"legacy")

        accepted, warnings = validate_attachment_additions([], [folder])

        assert accepted == []
        assert len(warnings) == 1, warnings
        assert "没有可发送的文件" in warnings[0]

    def test_folder_expansion_is_capped_and_the_cap_is_announced(self, tmp_path):
        """上限写死并说出来：40 个文件的上限，多出来的不许静默消失。"""
        folder = tmp_path / "一大堆"
        folder.mkdir()
        for index in range(MAX_FOLDER_FILES + 15):
            _text(folder, f"f{index:03d}.txt", 4)

        accepted, warnings = validate_attachment_additions([], [folder])

        assert len(accepted) <= MAX_FOLDER_FILES
        joined = "；".join(warnings)
        assert f"{MAX_FOLDER_FILES}" in joined and "文件夹" in joined, joined
        # 一次拖放只给一条汇总说明，不是每个文件一条刷屏
        assert len(warnings) == 1, warnings

    def test_folder_total_size_cap_is_enforced_and_reported(self, tmp_path, monkeypatch):
        """总大小上限：用小常量把逻辑钉住（真实常量 200MB，见报告实测）。"""
        import pet.chat.attachment_sources as sources

        monkeypatch.setattr(sources, "MAX_FOLDER_TOTAL_BYTES", 1024)
        folder = tmp_path / "大文件堆"
        folder.mkdir()
        for index in range(4):
            _text(folder, f"big{index}.txt", 600)

        accepted, warnings = validate_attachment_additions([], [folder])

        assert len(accepted) == 1, "只放得下第一份"
        assert "总大小" in "；".join(warnings)

    def test_folder_depth_is_capped_and_reported(self, tmp_path, monkeypatch):
        import pet.chat.attachment_sources as sources

        monkeypatch.setattr(sources, "MAX_FOLDER_DEPTH", 1)
        folder = tmp_path / "深"
        deep = folder / "a" / "b" / "c"
        deep.mkdir(parents=True)
        top = _text(folder, "top.txt", 4)
        buried = _text(deep, "buried.txt", 4)

        accepted, warnings = validate_attachment_additions([], [folder])

        assert top.resolve() in accepted
        assert buried.resolve() not in accepted
        assert "层" in "；".join(warnings), warnings

    @pytest.mark.skipif(os.name != "nt", reason="junction 是 Windows 语义")
    def test_folder_expansion_does_not_descend_into_junctions(self, tmp_path):
        """真实样本：Windows 上 `mklink /J` 造的目录联接会造成环路与重复。"""
        outside = tmp_path / "外面"
        outside.mkdir()
        _text(outside, "外面的文件.txt", 4)
        folder = tmp_path / "有联接的文件夹"
        folder.mkdir()
        real = _text(folder, "真的.txt", 4)
        link = folder / "联接"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True, text=True)
        if result.returncode != 0 or not link.exists():
            pytest.skip(f"本机不能创建 junction：{result.stderr or result.stdout}")

        accepted, warnings = validate_attachment_additions([], [folder])

        assert real.resolve() in accepted
        assert (outside / "外面的文件.txt").resolve() not in accepted, "联接不该被走进去"
        assert "链接" in "；".join(warnings) or "联接" in "；".join(warnings), warnings

    def test_a_folder_does_not_swallow_the_remaining_slots(self, tmp_path):
        """已经有 9 个附件时再拖一个文件夹：只补剩下的名额，并说清楚。"""
        existing = [_text(tmp_path, f"e{index}.txt", 4) for index in range(MAX_ATTACHMENTS - 1)]
        folder = tmp_path / "文件夹"
        folder.mkdir()
        for index in range(5):
            _text(folder, f"n{index}.txt", 4)

        accepted, warnings = validate_attachment_additions(existing, [folder])

        assert len(existing) + len(accepted) <= MAX_ATTACHMENTS
        assert len(accepted) == 1
        assert "文件夹" in "；".join(warnings)

    def test_folder_scan_is_breadth_first_so_the_top_level_comes_first(self, tmp_path):
        """顺序可预测：根目录里的文件先于深处（用户拖一个项目目录时最想要的就是它们）。"""
        folder = tmp_path / "proj"
        (folder / "deep").mkdir(parents=True)
        shallow = _text(folder, "a_top.txt", 4)
        deep = _text(folder / "deep", "z_deep.txt", 4)

        accepted, _warnings = validate_attachment_additions([], [folder])

        assert accepted.index(shallow.resolve()) < accepted.index(deep.resolve())


# =========================================================== 2 压缩包

def _zip(tmp_path: Path, name: str, entries: dict, *, compression=zipfile.ZIP_DEFLATED) -> Path:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", compression) as archive:
        for member, payload in entries.items():
            archive.writestr(member, payload)
    return path


def _big_member_zip(tmp_path: Path, name: str, member: str, size: int) -> Path:
    """流式写一个解压后很大的成员（内存里只有 1 MiB 的块）。

    内容是可解码的 ASCII，这样"读得懂但太大"和"根本读不懂"两条路不会混在一起。
    """
    path = tmp_path / name
    chunk = b"x" * (1024 * 1024)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        with archive.open(member, "w") as stream:
            written = 0
            while written < size:
                piece = chunk[: min(len(chunk), size - written)]
                stream.write(piece)
                written += len(piece)
    return path


class TestArchive:
    def test_a_zip_is_accepted(self, tmp_path):
        archive = _zip(tmp_path, "资料.zip", {"a.txt": "压缩包里的字"})
        accepted, warnings = validate_attachment_additions([], [archive])
        assert accepted == [archive.resolve()]
        assert warnings == []

    def test_adding_a_zip_does_not_open_it(self, tmp_path, monkeypatch):
        """**添加阶段零解析**的硬证明：ZIP 与 TAR 的打开器被换成炸弹。"""
        archive = _zip(tmp_path, "资料.zip", {"a.txt": "x"})
        tarred = tmp_path / "包里.tar.gz"
        with tarfile.open(tarred, "w:gz") as tar:
            payload = b"y"
            info = tarfile.TarInfo("b.txt")
            info.size = len(payload)
            import io

            tar.addfile(info, io.BytesIO(payload))

        def bomb(*args, **kwargs):
            raise AssertionError("添加阶段不许打开压缩包")

        monkeypatch.setattr("zipfile.ZipFile", bomb)
        monkeypatch.setattr("tarfile.open", bomb)

        accepted, warnings = validate_attachment_additions([], [archive, tarred])

        assert warnings == []
        assert {path.name for path in accepted} == {"资料.zip", "包里.tar.gz"}

    def test_zip_members_are_listed_and_text_is_extracted(self, tmp_path):
        archive = _zip(tmp_path, "资料.zip", {
            "文档/说明.txt": "这是压缩包里的说明",
            "文档/表格.csv": "a,b\n1,2\n",
            "文档/图.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
        })
        text, truncated = extract_archive_text(archive, max_chars=20000)
        assert "文档/说明.txt" in text, "必须列出目录"
        assert "这是压缩包里的说明" in text, "必须能读到成员正文"
        assert "a,b" in text
        assert "图.png" in text, "不支持预览的成员也要列出来"
        assert truncated is False

    def test_a_member_can_be_extracted_one_at_a_time(self, tmp_path):
        """「能抽取单个成员」：公开 API 按名字取一份，不用解压整包。"""
        from pet.chat.attachment_archive import extract_member_text, list_members

        archive = _zip(tmp_path, "资料.zip", {
            "a.txt": "甲",
            "b.txt": "乙" * 100,
        })
        listing = list_members(archive)
        assert [member.name for member in listing.members] == ["a.txt", "b.txt"]
        text, truncated = extract_member_text(archive, "b.txt", max_chars=50)
        assert text == "乙" * 50 and truncated is True
        with pytest.raises(ArchiveError) as caught:
            extract_member_text(archive, "没有这个.txt", max_chars=50)
        # 附件层靠 ValueError 统一兜（`attachments.extract_archive_text` 就是这么做）
        assert isinstance(caught.value, ValueError)
        assert caught.value.code == "archive_no_member"

    def test_too_many_members_is_refused_with_a_reason(self, tmp_path):
        archive = _zip(
            tmp_path, "很多.zip",
            {f"f{index}.txt": "x" for index in range(MAX_ARCHIVE_MEMBERS + 5)})
        text, truncated = extract_archive_text(archive, max_chars=20000)
        assert truncated is True
        assert f"{MAX_ARCHIVE_MEMBERS}" in text
        assert "成员" in text

    def test_total_uncompressed_size_bomb_is_refused(self, tmp_path):
        """真实样本：1 KB 的 zip 解压出 GB 级（声明大小就先拦，不读一个字节）。"""
        archive = _big_member_zip(
            tmp_path, "炸弹.zip", "huge.txt", MAX_ARCHIVE_TOTAL_BYTES + (1024 * 1024))
        text, truncated = extract_archive_text(archive, max_chars=20000)
        assert truncated is True
        assert "压缩" in text and ("太大" in text or "超过" in text), text[:400]

    def test_a_member_read_is_bounded_even_when_the_header_lies(self, tmp_path):
        """声明大小可以撒谎：读取本身也必须封顶，不许把整份读进内存。"""
        from pet.chat.attachment_archive import extract_member_text

        archive = _big_member_zip(
            tmp_path, "大成员.zip", "big.txt", MAX_ARCHIVE_MEMBER_BYTES + (2 * 1024 * 1024))
        text, truncated = extract_member_text(archive, "big.txt", max_chars=1000)
        assert truncated is True
        assert len(text) <= 1000

    def test_a_nested_zip_is_listed_but_not_opened(self, tmp_path):
        """嵌套层数硬上限 1：里层压缩包只列出来并说明没有继续往下拆。"""
        inner = tmp_path / "inner.zip"
        with zipfile.ZipFile(inner, "w") as archive:
            archive.writestr("深层.txt", "里层的字")
        outer = tmp_path / "outer.zip"
        with zipfile.ZipFile(outer, "w") as archive:
            archive.write(inner, "inner.zip")
            archive.writestr("表层.txt", "表层的字")

        text, _truncated = extract_archive_text(outer, max_chars=20000)

        assert "inner.zip" in text
        assert "里层的字" not in text, "嵌套包不许被拆开"
        assert "嵌套" in text or "没有再往里" in text

    def test_tar_gz_is_supported(self, tmp_path):
        archive = tmp_path / "日志.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            payload = "压缩日志正文".encode("utf-8")
            info = tarfile.TarInfo("logs/app.log")
            info.size = len(payload)
            import io

            tar.addfile(info, io.BytesIO(payload))

        text, truncated = extract_archive_text(archive, max_chars=20000)
        assert "logs/app.log" in text
        assert "压缩日志正文" in text
        assert truncated is False

    def test_a_single_gz_file_is_treated_as_one_member(self, tmp_path):
        archive = tmp_path / "app.log.gz"
        archive.write_bytes(
            __import__("gzip").compress("压缩过的一份日志".encode("utf-8")))
        text, _truncated = extract_archive_text(archive, max_chars=20000)
        assert "app.log" in text
        assert "压缩过的一份日志" in text

    @pytest.mark.parametrize("name", ["x.7z", "x.rar", "x.bz2"])
    def test_unsupported_archives_say_what_is_missing(self, tmp_path, name):
        """做不动的明确不支持 + 原因（不引新依赖），不假装支持。"""
        path = tmp_path / name
        path.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)
        accepted, warnings = validate_attachment_additions([], [path])
        assert accepted == []
        assert len(warnings) == 1
        assert "压缩" in warnings[0], warnings

    def test_member_path_traversal_never_writes_anything(self, tmp_path):
        """`../../evil.txt` 这类成员名：只当名字显示，绝不落盘。"""
        archive = _zip(tmp_path, "坏名字.zip", {"../../evil.txt": "逃逸"})
        before = set(_tree_files(tmp_path))
        text, _truncated = extract_archive_text(archive, max_chars=20000)
        assert "../../evil.txt" in text
        assert set(_tree_files(tmp_path)) == before, "读压缩包不许产生任何文件"


# =========================================================== 3 大文件

class TestLargeFile:
    def test_a_single_huge_text_file_is_accepted_and_reported_as_truncated(self, tmp_path):
        """真实样本：30MB 的日志。旧行为是**拒收**（"文本总长超过 20 万字符"）。"""
        big = _text(tmp_path, "app.log", 300_000)
        accepted, warnings = validate_attachment_additions([], [big])
        assert accepted == [big.resolve()], "大文件不该被拒收"
        assert len(warnings) == 1
        assert "只带前" in warnings[0] and "截断" in warnings[0], warnings[0]
        assert big.name in warnings[0]

    def test_the_prompt_says_the_file_was_truncated_and_how_big_it_is(self, tmp_path):
        big = _text(tmp_path, "app.log", 300_000)
        tray = _tray([big])
        prompt = tray.attachment_prompt()
        assert "已截断" in prompt
        assert "300,000" in prompt or "300000" in prompt or "293.0 KB" in prompt, prompt[-300:]
        assert "app.log" in prompt
        for chip_path in list(tray.attachment_paths):
            tray.remove_attachment(chip_path)

    def test_an_oversized_file_is_not_read_past_the_cap_at_add_time(self, tmp_path, monkeypatch):
        """添加阶段读盘有界：读的字节数不超过 cap+4（不是把 30MB 全读一遍）。"""
        big = _text(tmp_path, "app.log", 1_500_000)
        read_bytes = []

        real_open = open

        def counting_open(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if "b" in str(mode) and str(path) == str(big):
                real_read = handle.read

                def read(size=-1):
                    data = real_read(size)
                    read_bytes.append(len(data))
                    return data

                handle.read = read
            return handle

        monkeypatch.setattr("builtins.open", counting_open)
        read_text_attachment(big, MAX_TEXT_TOTAL_CHARS + 1)
        assert sum(read_bytes) <= 4 * (MAX_TEXT_TOTAL_CHARS + 1) + 8, read_bytes

    def test_an_accepted_oversized_file_is_not_blocked_at_send_time(self, tmp_path):
        """陷阱：`validation_problems()` 是**发送闸**。

        第一版把重新校验拿到的告警整个当问题返回，于是"收下 + 说明会截断"的大文件在
        发送口被同一句话再拒一次——用户根本发不出去。判据改成"有没有附件这次过不了"。
        """
        big = _text(tmp_path, "app.log", 300_000)
        tray = _tray([big])
        assert tray.attachment_paths == [big.resolve()]
        assert tray.validation_problems() == []
        prompt = tray.attachment_prompt()
        assert "已截断" in prompt
        for chip_path in list(tray.attachment_paths):
            tray.remove_attachment(chip_path)

    def test_a_file_that_became_unusable_between_add_and_send_is_blocked(self, tmp_path):
        """反向：添加之后文件没了 / 变成不支持的格式，发送口必须拦下并说原因。"""
        path = _text(tmp_path, "会被改掉.txt", 40)
        tray = _tray([path])
        path.unlink()
        problems = tray.validation_problems()
        assert problems and "附件已不存在" in problems[0]
        for chip_path in list(tray.attachment_paths):
            tray.remove_attachment(chip_path)

    def test_two_huge_files_do_not_silently_crowd_each_other_out(self, tmp_path):
        """两份都超预算的大文件：都收下，但发送时要**逐份**说清哪份没带进来。

        2026-10-31 实测发现的第一版缺陷：一份 1.1 MB 的日志因为前面几个小文件已
        占用 90 字符而被拒收（"文本总长超过 20 万字符"）。判据改成"这份文件**自己**
        就超过整份预算"就收下；真正带不进上下文时，由发送侧说明白。
        """
        first = _text(tmp_path, "一.log", 300_000)
        second = _text(tmp_path, "二.log", 300_000)
        accepted, warnings = validate_attachment_additions([], [first, second])
        assert len(accepted) == 2
        assert len(warnings) == 2, warnings
        assert all("只带前" in w and "截断" in w for w in warnings), warnings

        tray = _tray([first, second])
        prompt = tray.attachment_prompt()
        assert "一.log" in prompt and "二.log" in prompt
        assert "已截断" in prompt
        assert "预算已经用尽" in prompt, "第二份要明说它的正文没进来"
        for chip_path in list(tray.attachment_paths):
            tray.remove_attachment(chip_path)


# =========================================================== 4 编码探测

class TestEncoding:
    def test_utf16le_without_bom_is_text(self):
        """真实样本：很多工具导出的「Unicode 文本」没有 BOM（旧的判成二进制）。"""
        payload = "第一行\r\n第二行 abc\r\n".encode("utf-16-le")
        text, meta = decode_bytes(payload)
        assert text.replace("\r\n", "\n") == "第一行\n第二行 abc\n"
        assert meta.encoding == "utf-16-le"
        assert meta.bom == b""

    def test_utf16be_without_bom_is_text(self):
        payload = "第一行\r\n第二行 abc\r\n".encode("utf-16-be")
        text, meta = decode_bytes(payload)
        assert text.startswith("第一行")
        assert meta.encoding == "utf-16-be"

    def test_the_utf16_probe_costs_nothing_when_there_is_no_nul_byte(self, monkeypatch):
        """新探针的稳态开销必须是**零**：没有 NUL 的分支根本不该走到它。"""
        calls = []
        monkeypatch.setattr(
            "pet.chat.fs_structured._utf16_without_bom",
            lambda payload: calls.append(len(payload)))
        decode_bytes("普通 UTF-8 正文 abc".encode("utf-8"))
        decode_bytes(b"\xef\xbb\xbf" + "带 BOM".encode("utf-8"))
        assert calls == [], "普通文本/带 BOM 的分支不许跑 UTF-16 探针"

    def test_a_leading_zero_low_byte_is_not_guessed_as_utf16(self):
        """保守边界：首字符码位是 256 的整数倍时不猜（`Ā`=U+0100 → `00 01`）。

        `tests/file_corpus.py` 的 `utf16/no_bom.txt` 就是这种形态（垃圾前缀 + 正常
        正文）。它能被"解出来"，但前面是垃圾——宁可回到"请另存为 UTF-8"那句实话，
        也不要拿一屏乱码冒充成功。
        """
        payload = b"\x00\x01\x02\x03" + "无 BOM 的 16 位内容".encode("utf-16-le")
        with pytest.raises(StructuredError) as caught:
            decode_bytes(payload)
        assert caught.value.code == "fs_binary"

    def test_a_real_binary_with_nuls_is_still_binary(self):
        """新探针不许把二进制吞成文本（反向用例）。"""
        for payload in (bytes(range(256)) * 8, b"\x00\x01\x02\x03" * 64,
                        b"MZ\x90\x00" + b"\x00" * 64):
            with pytest.raises(StructuredError) as caught:
                decode_bytes(payload)
            assert caught.value.code == "fs_binary"

    def test_existing_encodings_do_not_change(self):
        """回归：UTF-8 / UTF-8 BOM / GB18030 / 纯 ASCII 的结论逐字不变。"""
        assert decode_bytes("中文 abc".encode("utf-8"))[1].encoding == "utf-8"
        bom_text, bom_meta = decode_bytes(b"\xef\xbb\xbf" + "带 BOM".encode("utf-8"))
        assert bom_text == "带 BOM" and bom_meta.encoding == "utf-8-sig"
        gb_text, gb_meta = decode_bytes("中文".encode("gb18030"))
        assert gb_text == "中文" and gb_meta.encoding == "gb18030"
        ascii_text, ascii_meta = decode_bytes(b"plain ascii\n")
        assert ascii_text == "plain ascii\n" and ascii_meta.encoding == "utf-8"

    def test_a_binary_renamed_to_txt_gives_a_readable_reason(self, tmp_path):
        """把 PNG 改名成 .txt 拖进来：说"这不是文本文件"，不是吐一屏乱码。"""
        fake = tmp_path / "其实是图.txt"
        fake.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        accepted, warnings = validate_attachment_additions([], [fake])
        assert accepted == [fake.resolve()], "文本附件按后缀收下，读不懂在发送时说"
        tray = _tray([fake])
        prompt = tray.attachment_prompt()
        assert "读取失败" in prompt
        assert "不是文本文件" in prompt
        assert "\ufffd" not in prompt, "绝不用替换字符顶上"
        for chip_path in list(tray.attachment_paths):
            tray.remove_attachment(chip_path)

    def test_a_utf8_file_cut_mid_character_is_not_decoded_as_gb18030(self, tmp_path):
        """实机发现：1.1 MB UTF-8 日志按字节上限截断时切在多字节字符中间。

        旧路径下 UTF-8 严格解码失败 → GB18030「几乎什么都收」→ 整份变成乱码
        （「服务器日志行」→「鏈嶅姟鍣ㄦ棩蹇」），而且**不报错**。修法见
        `attachments.decode_text_prefix`：截断时优先在 trim 0..3 里找能按 UTF-8
        解的那一份。
        """
        line = "2026-10-31 服务器日志行\n"
        path = tmp_path / "服务器.log"
        path.write_text(line * 40000, encoding="utf-8")
        text, truncated = read_text_attachment(path, MAX_TEXT_TOTAL_CHARS + 1)
        assert truncated is True
        assert "服务器日志行" in text[:400]
        assert "\ufffd" not in text
        assert "鏈嶅姟" not in text, "不许按 GB18030 解出乱码"
        assert "锟" not in text

    def test_a_real_gb18030_prefix_still_decodes_as_gb18030(self, tmp_path):
        """反向：真的 GB18030 文件（也被截断）不许因为上面的优先序被当成 UTF-8。"""
        path = tmp_path / "国标.log"
        path.write_text("中文日志行\n" * 40000, encoding="gb18030")
        text, truncated = read_text_attachment(path, MAX_TEXT_TOTAL_CHARS + 1)
        assert truncated is True
        assert text.startswith("中文日志行")

    def test_a_utf16_without_bom_file_reads_end_to_end(self, tmp_path):
        path = tmp_path / "导出.txt"
        path.write_bytes("姓名,备注\r\n盛一峰,测试\r\n".encode("utf-16-le"))
        text, truncated = read_text_attachment(path, 1000)
        assert "盛一峰" in text and truncated is False


# =========================================================== 5 路径与特殊字符

class TestPaths:
    def test_a_missing_file_is_reported_instead_of_silently_dropped(self, tmp_path):
        accepted, warnings = validate_attachment_additions([], [tmp_path / "没有这个.txt"])
        assert accepted == []
        assert len(warnings) == 1
        assert "找不到" in warnings[0]

    def test_a_file_whose_name_is_nfd_spelled_still_resolves(self, tmp_path):
        """真实样本：macOS 解压出来的文件名是 NFD，用户粘贴/拖的是 NFC 拼写。"""
        import unicodedata

        nfc = tmp_path / unicodedata.normalize("NFC", "café.txt")
        nfc.write_text("unicode", encoding="utf-8")
        nfd_form = unicodedata.normalize("NFD", "café.txt")
        assert nfd_form != "café.txt", "样本必须真的不同"
        spelling = tmp_path / nfd_form
        if spelling.exists():  # 某些文件系统上两者等价，那条路就不用测了
            pytest.skip("本机文件系统把 NFC/NFD 视作同一个名字")

        accepted, warnings = validate_attachment_additions([], [spelling])

        assert accepted == [nfc.resolve()], warnings
        assert warnings == []

    def test_a_read_only_file_is_readable_and_left_untouched(self, tmp_path):
        path = _text(tmp_path, "只读.txt", 100)
        os.chmod(path, 0o444)
        try:
            before = path.read_bytes()
            accepted, warnings = validate_attachment_additions([], [path])
            assert accepted == [path.resolve()] and warnings == []
            text, _truncated = read_text_attachment(path)
            assert text == "x" * 100
            assert path.read_bytes() == before
        finally:
            os.chmod(path, 0o666)

    @pytest.mark.skipif(os.name != "nt", reason="独占句柄是 Windows 语义")
    def test_a_locked_file_says_it_is_locked_not_permission_denied(self, tmp_path):
        """真实样本：Excel 正开着这份表格。旧提示是「读不了：Permission denied」。"""
        import ctypes
        import ctypes.wintypes as wintypes

        path = _text(tmp_path, "被占用.csv", 200)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        ]
        handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
        assert handle not in (None, ctypes.c_void_p(-1).value), "本机拿不到独占句柄"
        try:
            with pytest.raises(AttachmentContentError) as caught:
                read_text_attachment(path)
            message = str(caught.value)
            assert "占用" in message, message
            assert "Permission denied" not in message, message
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))

    def test_a_path_longer_than_260_chars_works(self, tmp_path):
        deep = tmp_path
        for index in range(24):
            deep = deep / f"一层很长的目录名字{index:02d}"
        path = _text(deep, "长路径文件.txt", 40)
        assert len(str(path)) > 260
        accepted, warnings = validate_attachment_additions([], [path])
        assert accepted == [path.resolve()] and warnings == []

    def test_spaces_and_chinese_and_latin1_accents_all_work(self, tmp_path):
        names = ["带 空格 的文件.txt", "中文名字 2026.csv", "café-résumé.md"]
        paths = [_text(tmp_path, name, 10) for name in names]
        accepted, warnings = validate_attachment_additions([], paths)
        assert set(accepted) == {path.resolve() for path in paths}
        assert warnings == []

    def test_a_file_under_a_junction_resolves_to_the_real_path(self, tmp_path):
        if os.name != "nt":
            pytest.skip("junction 是 Windows 语义")
        real = tmp_path / "真的目录"
        real.mkdir()
        target = _text(real, "在联接后面.txt", 10)
        link = tmp_path / "联接"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(real)],
            capture_output=True, text=True)
        if result.returncode != 0 or not link.exists():
            pytest.skip(f"本机不能创建 junction：{result.stderr or result.stdout}")

        accepted, warnings = validate_attachment_additions([], [link / "在联接后面.txt"])

        assert accepted == [target.resolve()] and warnings == []
        assert read_text_attachment(accepted[0])[0] == "x" * 10


# =========================================================== 常量自洽

def test_the_caps_are_hard_constants_not_unbounded():
    """所有上限必须是写死的常量（报告里的实测都是对着这些数做的）。"""
    from pet.chat import attachment_archive, attachment_sources

    for module in (attachment_archive, attachment_sources):
        for name in dir(module):
            if name.startswith("MAX_"):
                value = getattr(module, name)
                assert isinstance(value, int) and value > 0, name
    assert attachment_archive.MAX_ARCHIVE_DEPTH == 1
    assert 0 < MAX_ARCHIVE_MEMBERS and 0 < MAX_ARCHIVE_TOTAL_BYTES
    assert 0 < MAX_FOLDER_FILES and 0 < MAX_FOLDER_TOTAL_BYTES
    assert 0 < MAX_ARCHIVE_MEMBER_BYTES < MAX_ARCHIVE_TOTAL_BYTES
    assert 0 < MAX_FOLDER_DEPTH <= 8, "递归深度必须有界"
