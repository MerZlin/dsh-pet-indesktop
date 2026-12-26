# -*- coding: utf-8 -*-
"""K4D-FIX / F4：写入提交面的**版本条件**（真实并发窗口 + 冲突保全）。

这个文件只测一件事：`agent_write` 的统一提交面（`_write_file` → `os_transaction`）
在"备份 / staging / fsync 之后、真正把新内容挂到名字上之前"这段时间里，**别人写不进来**，
而且任何冲突都不会覆盖别人的内容。

四条口径：

1. **窗口是真的**：补丁钩在 `os_transaction.stage_bytes`（OS 边界的临时文件写入）之后，
   用 `threading.Event` 把工具卡在窗口里；外部写入由**独立进程**发起（不是同进程线程，
   也不是 mock）。
2. **挡住别人的写**靠平台：Windows 上守卫句柄的 share 模式不含 WRITE，别的进程
   `open(w)` 会直接失败；守卫一放，同样的写入就能成功（证明失败来自守卫而不是"能力缺失"）。
3. **冲突不吞数据**：提交瞬间被别人抢先创建 → 我们让路，对方文件一个字节不动，
   我们的期望版本留成"冲突副本"并在消息里给出路径。
4. **取不到版本就停手**：`lstat` 失败不再等于"不设防"（旧实现就是这么漏的）。
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from pet.chat import agent_tools as at
from pet.chat import agent_write
from pet.chat import ooxml_edit as ox
from pet.chat import os_transaction

SSML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WML = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_EXTERNAL_WRITE = """
import sys, pathlib
target = pathlib.Path(sys.argv[1])
payload = sys.argv[2].encode("utf-8")
try:
    with open(target, "wb") as handle:
        handle.write(payload)
except OSError as exc:
    print("blocked", type(exc).__name__)
    raise SystemExit(3)
print("ok")
"""


def _external_write(path: Path, payload: str) -> tuple[int, str]:
    """用**独立进程**写文件：`(退出码, 输出)`；3 = 被挡住。"""
    result = subprocess.run(
        [sys.executable, "-c", _EXTERNAL_WRITE, str(path), payload],
        capture_output=True, text=True)
    return result.returncode, (result.stdout + result.stderr).strip()


def _registry(workspace: Path) -> at.ToolRegistry:
    runtime = at.AgentRuntime(fs_roots=(workspace,), write_root=workspace)
    return at.agent_registry(runtime)


def _docx_bytes(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{WML}"><w:body><w:p><w:r><w:t>{text}</w:t></w:r>'
            '</w:p></w:body></w:document>')
    return buffer.getvalue()


def _pptx_bytes() -> bytes:
    pml = "http://schemas.openxmlformats.org/presentationml/2006/main"
    dml = "http://schemas.openxmlformats.org/drawingml/2006/main"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/ppt/presentation.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slides/slide1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            '</Types>')
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="ppt/presentation.xml"/></Relationships>')
        archive.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<p:presentation xmlns:p="{pml}" xmlns:r="{REL}"><p:sldIdLst>'
            '<p:sldId id="256" r:id="rId2"/></p:sldIdLst></p:presentation>')
        archive.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            'Target="slides/slide1.xml"/></Relationships>')
        archive.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<p:sld xmlns:p="{pml}" xmlns:a="{dml}"><p:cSld><p:spTree><p:sp><p:txBody>'
            '<a:p><a:r><a:t>第一页标题</a:t></a:r></a:p>'
            '</p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
    return buffer.getvalue()


def _xlsx_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Types xmlns="{CT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>')
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>')
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{SSML}" xmlns:r="{REL}"><sheets>'
            '<sheet name="数据" sheetId="1" r:id="rId1"/></sheets></workbook>')
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>')
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<worksheet xmlns="{SSML}"><sheetData>'
            '<row r="1"><c r="A1"><v>1</v></c></row></sheetData></worksheet>')
    return buffer.getvalue()


# ---------------------------------------------------------------- 1. 窗口

def _window_probe(monkeypatch):
    """把工具的临时文件写入卡住：staging 真写完之后发信号并等放行。

    钩的是 **OS 批次写入**的两条入口（`stage_bytes` 写字节、`stage_from` 从文件流式
    复制，撤销恢复走后者）——两条都在"备份之后、发布之前"这同一个窗口里。
    """
    inside = threading.Event()
    proceed = threading.Event()

    def wrap(real):
        def staged(*args, **kwargs):
            path = real(*args, **kwargs)   # 真实 write + flush + fsync 已经完成
            inside.set()
            assert proceed.wait(30), "测试装置失效：窗口没有被放行"
            return path
        return staged

    monkeypatch.setattr(os_transaction, "stage_bytes",
                        wrap(os_transaction.stage_bytes))
    monkeypatch.setattr(os_transaction, "stage_from",
                        wrap(os_transaction.stage_from))
    return inside, proceed


def _run_tool_in_thread(fn):
    box: dict = {}

    def go():
        try:
            box["outcome"] = fn()
        except BaseException as exc:                      # noqa: BLE001 - 线程里要带回异常
            box["error"] = exc

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread, box


@pytest.mark.parametrize("family", ["text", "docx", "xlsx", "pptx"])
@pytest.mark.skipif(sys.platform != "win32", reason="守卫句柄的 Win32 共享模式锁仅 Windows")
def test_an_external_write_in_the_commit_window_is_blocked(tmp_path, monkeypatch, family):
    """备份/staging/fsync 之后、挂上新内容之前：**别的进程写不进来**（四条写链都验）。

    这不是"再 stat 一次"——守卫句柄在整个窗口里握着目标，Windows 的共享模式让别的
    进程连 `open(w)` 都打不开。窗口放开之后同样的写入必须成功（否则就是能力缺失）。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    registry = _registry(workspace)
    if family == "docx":
        target = workspace / "目标.docx"
        target.write_bytes(_docx_bytes("原文"))
        call = ("fs_edit", {"path": str(target), "old_text": "原文", "new_text": "改后"})
    elif family == "xlsx":
        target = workspace / "目标.xlsx"
        target.write_bytes(_xlsx_bytes())
        call = ("fs_office_edit", {"path": str(target), "cell": "A1", "value": 9})
    elif family == "pptx":
        target = workspace / "目标.pptx"
        target.write_bytes(_pptx_bytes())
        call = ("fs_office_edit", {"path": str(target), "slide": 1,
                                   "old_text": "第一页标题", "new_text": "改过的标题"})
    else:
        target = workspace / "目标.txt"
        target.write_text("原始内容\n", encoding="utf-8")
        call = ("fs_edit", {"path": str(target), "old_text": "原始内容",
                            "new_text": "改后内容"})

    inside, proceed = _window_probe(monkeypatch)
    thread, box = _run_tool_in_thread(lambda: registry.run(call[0], call[1]))
    try:
        assert inside.wait(30), "工具没有进入提交窗口"
        blocked_code, blocked_out = _external_write(target, "别人写的内容\n")
        assert blocked_code == 3, f"窗口里别人居然写成功了：{blocked_out}"
        assert "blocked" in blocked_out
    finally:
        proceed.set()
        thread.join(60)
    assert "error" not in box, box.get("error")
    assert box["outcome"].ok is True, box["outcome"].text[:300]

    # 守卫放开之后，同一个外部写入必须能成功（证明刚才的失败来自守卫）
    later_code, later_out = _external_write(target, "后来的内容\n")
    assert later_code == 0, f"守卫没放：{later_out}"
    assert target.read_text(encoding="utf-8") == "后来的内容\n"


@pytest.mark.skipif(sys.platform != "win32", reason="守卫句柄的 Win32 共享模式锁仅 Windows")
def test_an_external_write_between_backup_and_staging_is_blocked(tmp_path, monkeypatch):
    """备份那一步之后（`fsync` 期间）也一样：窗口从备份之前就关上了。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "账单.txt"
    target.write_text("原始\n", encoding="utf-8")
    registry = _registry(workspace)

    real_fsync = os.fsync
    inside = threading.Event()
    proceed = threading.Event()
    seen: dict = {}

    def fsync_then_probe(fd):
        real_fsync(fd)
        if seen.get("done"):
            return
        seen["done"] = True
        inside.set()
        assert proceed.wait(30), "测试装置失效"
        seen["external"] = _external_write(target, "外部保存\n")

    monkeypatch.setattr(os, "fsync", fsync_then_probe)
    thread, box = _run_tool_in_thread(
        lambda: registry.run("fs_edit",
                             {"path": str(target), "old_text": "原始", "new_text": "改后"}))
    try:
        assert inside.wait(30), "工具没有走到 fsync"
    finally:
        proceed.set()
        thread.join(60)
    assert "error" not in box, box.get("error")
    assert seen["external"][0] == 3, f"fsync 窗口里别人写成功了：{seen['external']}"
    assert box["outcome"].ok is True
    assert target.read_text(encoding="utf-8") == "改后\n"


def test_version_unavailable_aborts_before_writing(tmp_path, monkeypatch):
    """取不到版本 = 停手（旧实现返回 None 就等于"不设防"）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "合同.txt"
    target.write_text("合同原件\n", encoding="utf-8")
    before = target.read_bytes()
    registry = _registry(workspace)

    real_lstat = os.lstat

    def refuse(path, *args, **kwargs):
        if Path(str(path)) == target:
            raise PermissionError("模拟：读不到版本信息")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", refuse)
    outcome = registry.run(
        "fs_edit", {"path": str(target), "old_text": "合同原件", "new_text": "合同改后"})
    assert outcome.ok is False, "取不到版本还写入成功"
    assert outcome.code == "fs_version_unavailable", outcome.code
    assert "版本" in outcome.text
    monkeypatch.setattr(os, "lstat", real_lstat)
    assert target.read_bytes() == before


# ---------------------------------------------------------------- 2. 冲突保全

def test_a_file_created_during_the_publish_instant_is_never_overwritten(
        tmp_path, monkeypatch):
    """提交瞬间被别人抢先创建同名文件：我们让路，对方文件一个字节不动。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "报表.txt"
    target.write_text("助手读到的版本\n", encoding="utf-8")
    registry = _registry(workspace)

    real_link = os.link
    intruder = "别人抢先创建的新文件\n".encode("utf-8")
    fired: list = []

    def link_then_intrude(src, dst, *args, **kwargs):
        if not fired and Path(str(dst)) == target:
            fired.append(True)
            target.write_bytes(intruder)          # 名字腾空的那一瞬被抢
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "link", link_then_intrude)
    outcome = registry.run(
        "fs_edit", {"path": str(target), "old_text": "助手读到的版本", "new_text": "助手的新版本"})
    assert fired, "注入点没有命中（提交不是排他创建）"
    assert outcome.ok is False, "被别人抢先创建了还报成功"
    assert outcome.code == "fs_write_conflict", outcome.code
    assert target.read_bytes() == intruder, "对方的文件必须一个字节不动"
    parked = [item for item in workspace.iterdir() if "冲突副本" in item.name]
    assert parked, "期望版本必须留一份冲突副本"
    assert "冲突副本" in outcome.text and parked[0].name in outcome.text
    assert parked[0].read_text(encoding="utf-8") == "助手读到的版本\n"


def test_a_file_deleted_and_recreated_while_guarded_is_put_back_and_not_written(
        tmp_path, monkeypatch):
    """守卫挡得住"原地写"和"rename 覆盖"；**删除+重建**能被检测到并中止。

    Windows 上我们的守卫句柄共享了 DELETE（提交时要自己改名），所以别人可以删掉名字
    再建一个新文件。这一瞬发生在"核对之后、改名挪开之前"，提交面必须发现"挪开的这份
    不是我们核对过的那一份"，把它**原样搬回原名**并中止——本次不写任何字节。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "说明.txt"
    target.write_text("助手读到的版本\n", encoding="utf-8")
    registry = _registry(workspace)

    real_replace = os.replace
    intruder = "别人换进来的版本\n".encode("utf-8")
    fired: list = []

    def replace_then_intrude(src, dst, *args, **kwargs):
        if not fired and Path(str(src)) == target:
            fired.append(True)
            os.unlink(str(target))                 # 我们共享了 DELETE，这一步做得成
            target.write_bytes(intruder)           # 名字上换成别人的一份
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_then_intrude)
    outcome = registry.run(
        "fs_edit", {"path": str(target), "old_text": "助手读到的版本", "new_text": "助手的新版本"})
    assert fired, "注入点没有命中"
    assert outcome.ok is False, "文件被换掉了还写入成功"
    assert outcome.code == "fs_file_changed_on_disk", outcome.code
    assert target.read_bytes() == intruder, "别人那版必须还留在原名上"


def test_no_keeper_or_temp_files_are_left_behind(tmp_path):
    """提交成功后不留 keeper / 临时文件（唯一会出现在用户目录里的是 `.feiyu-backup`）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "干净.txt"
    target.write_text("第一版" + chr(10), encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run(
        "fs_edit", {"path": str(target), "old_text": "第一版", "new_text": "第二版"}).ok is True
    assert registry.run("fs_undo", {"path": str(target)}).ok is True
    leftovers = [item.name for item in workspace.iterdir()
                 if item.name not in ("干净.txt", ".feiyu-backup")]
    assert leftovers == [], f"提交面留下了文件：{leftovers}"


def test_a_publish_failure_puts_the_verified_version_back_at_its_name(tmp_path, monkeypatch):
    """发布这一步以**别的**原因失败（空间/权限/句柄）：名字绝不许空着。

    提交协议是"把核对过的那一份挪开 → 排他创建新的"。如果第二步以非冲突原因失败，
    必须把挪开的那一份搬回原名——否则用户看到的是"文件不见了"，而它其实躺在
    keeper 里（那是最坏的失败形态：数据还在，但用户找不到）。
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "合同.txt"
    target.write_text("合同原件" + chr(10), encoding="utf-8")
    before = target.read_bytes()
    registry = _registry(workspace)

    real_link = os.link
    real_open = os.open
    fired: list = []

    def no_link(src, dst, *args, **kwargs):
        fired.append(("link", str(dst)))
        raise OSError(1, "不支持硬链接")

    def no_open(path, flags, *args, **kwargs):
        if flags & os.O_CREAT and Path(str(path)) == target:
            fired.append(("open", str(path)))
            raise OSError(28, "没空间了")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "open", no_open)
    outcome = registry.run(
        "fs_edit", {"path": str(target), "old_text": "合同原件", "new_text": "合同改后"})
    monkeypatch.undo()
    assert fired, "注入点没有命中"
    assert outcome.ok is False, "发布失败还报成功"
    assert target.exists(), "发布失败时名字不许空着"
    assert target.read_bytes() == before, "原件必须一个字节不差地回到原名"
    assert not [item for item in workspace.iterdir()
                if item.name.endswith(".keeper") or item.name.endswith(".tmp")], (
        "失败后不许留下 keeper/临时文件")


def test_the_backup_matches_the_version_that_was_replaced(tmp_path, monkeypatch):
    """备份是在守卫里做的：它记的就是**被替换掉的那一版**，不是更早的。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "流水.txt"
    target.write_text("第一版\n", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run(
        "fs_edit", {"path": str(target), "old_text": "第一版", "new_text": "第二版"}).ok is True
    backups = sorted((workspace / ".feiyu-backup").rglob("*.bak"))
    assert backups and backups[-1].read_text(encoding="utf-8") == "第一版\n"
    assert registry.run(
        "fs_edit", {"path": str(target), "old_text": "第二版", "new_text": "第三版"}).ok is True
    backups = sorted((workspace / ".feiyu-backup").rglob("*.bak"))
    assert backups[-1].read_text(encoding="utf-8") == "第二版\n", "备份必须是被替换的那一版"


@pytest.mark.skipif(sys.platform != "win32", reason="守卫句柄的 Win32 共享模式锁仅 Windows")
def test_undo_also_respects_the_version_condition(tmp_path, monkeypatch):
    """撤销同样是"覆盖写"，也要过版本条件：撤销期间别人改了文件就不动它。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "记录.txt"
    target.write_text("甲\n", encoding="utf-8")
    registry = _registry(workspace)
    assert registry.run(
        "fs_edit", {"path": str(target), "old_text": "甲", "new_text": "乙"}).ok is True

    inside, proceed = _window_probe(monkeypatch)
    thread, box = _run_tool_in_thread(lambda: registry.run("fs_undo", {"path": str(target)}))
    try:
        assert inside.wait(30), "撤销没有进入提交窗口"
        code, out = _external_write(target, "别人写的内容\n")
        assert code == 3, f"撤销窗口里别人写成功了：{out}"
    finally:
        proceed.set()
        thread.join(60)
    assert "error" not in box, box.get("error")
    assert box["outcome"].ok is True
    assert target.read_text(encoding="utf-8") == "甲\n"


# ---------------------------------------------------------------- 3. 其它写链

@pytest.mark.skipif(sys.platform != "win32", reason="守卫句柄的 Win32 共享模式锁仅 Windows")
def test_office_edit_does_not_overwrite_a_target_changed_during_the_window(
        tmp_path, monkeypatch):
    """表格：窗口里别人写不进来，最终落盘的是助手那一版（不是混血）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "台账.xlsx"
    target.write_bytes(_xlsx_bytes())
    registry = _registry(workspace)

    inside, proceed = _window_probe(monkeypatch)
    thread, box = _run_tool_in_thread(
        lambda: registry.run("fs_office_edit", {"path": str(target), "cell": "A1", "value": 42}))
    try:
        assert inside.wait(30)
        code, out = _external_write(target, "别人写的内容\n")
        assert code == 3, f"表格窗口里别人写成功了：{out}"
    finally:
        proceed.set()
        thread.join(60)
    assert "error" not in box, box.get("error")
    assert box["outcome"].ok is True
    view = ox.read_sheet(target.read_bytes(), sheet="数据", cell_range="A1")
    assert view.cells[0].kind == "number" and view.cells[0].text == "42"
