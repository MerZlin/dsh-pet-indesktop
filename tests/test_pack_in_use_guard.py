# -*- coding: utf-8 -*-
"""运行中角色包不许被删除（4.5.0 终审）。

**缺陷**：主进程正在播放外部角色包时，用户在设置里点「停用」（只删 active.json
指针）后立刻删除旧包，指针已不再保护它，而播放器仍持有那个目录逐帧读取——帧是
``QImage(str(path))`` 一次性读入、不是独占句柄，Windows 的文件占用挡不住，于是
正在播放的素材被删掉。

**判据必须是进程实况**：``active.json`` 只说明"下次启动用哪套"。这里锁三条：
1. 主进程实际加载的版本被登记成运行标记（跨进程可见），设置进程据标记 + pid
   存活校验拒绝删除；
2. 标记回答不了时（缺失/损坏/条目全死）用现有实例锁做粗判据：主程序活着就
   拒删，要求先退出主程序（宁可拒删也不误删）；
3. 停用仍不删素材、活动指针仍优先保护、主程序真的退出之后照样能删。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import pet
from pet import character_packs_page as page
from pet import pack_runtime

REPO_ROOT = Path(pet.__file__).resolve().parent.parent


# ------------------------------------------------------------------ 造包/夹具
def _clip(pack: Path, name: str, category: str) -> dict:
    d = pack / "anim" / category / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "f_0001.webp").write_bytes(b"x")
    from pet import frameseq_provision

    (d / "meta.json").write_text(json.dumps(
        {"fps": 24.0, "frames": 1, "content_sha": "a" * 64,
         "encoder": frameseq_provision.ENCODER_DESC}), encoding="utf-8")
    return {"name": name, "category": category, "dir": f"anim/{category}/{name}",
            "frames": 1, "key_every": 12, "part": "core",
            "content_sha": "a" * 64, "bytes": 1}


def _make_pack(root: Path, cid: str, folder: str) -> Path:
    """一个 core 闭包齐全、可激活的角色包版本目录。"""
    pack = root / cid / folder
    pack.mkdir(parents=True, exist_ok=True)
    clips = [_clip(pack, name, cat) for name, cat in (
        ("待机", "idle"), ("走路", "move"), ("转身", "turn"),
        ("点击", "click"), ("拖拽", "drag"))]
    (pack / "character.json").write_text(json.dumps({
        "schema": 1, "id": cid, "name": "深深", "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": ["core"], "clips": clips}, ensure_ascii=False), encoding="utf-8")
    return pack


@pytest.fixture(autouse=True)
def _isolated_runtime_registry():
    """进程内登记表跨测试清零：否则上一个用例的"本进程持有某包"会改变粗判据。"""
    saved_loaded = set(pack_runtime._loaded)
    saved_registered = set(pack_runtime._registered)
    pack_runtime._loaded.clear()
    pack_runtime._registered.clear()
    try:
        yield
    finally:
        pack_runtime._loaded.clear()
        pack_runtime._registered.clear()
        pack_runtime._loaded.update(saved_loaded)
        pack_runtime._registered.update(saved_registered)


def _marker(data_dir: Path) -> dict:
    return json.loads((data_dir / pack_runtime.MARKER_NAME).read_text(encoding="utf-8"))


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


# ------------------------------------------------------- 主进程侧：加载即登记
def test_library_marks_the_pack_it_loads_and_clears_on_exit(tmp_path, monkeypatch):
    """主进程加载角色包 → 运行标记写上「本进程 + 这个版本目录」；退出即清。"""
    from PySide6.QtWidgets import QApplication

    from pet.library import MovieLibrary

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    app = QApplication.instance() or QApplication([])

    lib = MovieLibrary(character_id="shenshen", asset_dir=pack, prewarm_enabled=False)
    try:
        app.processEvents()
        entries = _marker(root)["processes"]
        ours = [e for e in entries if e["pid"] == os.getpid()]
        assert ours, entries
        assert _norm(pack) in ours[0]["packs"], ours[0]
    finally:
        lib.shutdown()
        lib.deleteLater()
        app.processEvents()

    # 退出/切换后：这套不再被登记 → 可以删
    remaining = [e for e in _marker(root)["processes"]
                 if e["pid"] == os.getpid() and _norm(pack) in e["packs"]]
    assert remaining == [], "退出后必须摘掉运行标记"
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_library_without_pack_dir_still_registers_the_process(tmp_path, monkeypatch):
    """内置素材树不是角色包：写入的条目 packs 为空（但仍证明"标记体系活着"）。"""
    from PySide6.QtWidgets import QApplication

    from pet.library import MovieLibrary

    root = tmp_path / "chars"
    videos = root / "shenshen" / "videos"
    videos.mkdir(parents=True)
    (videos / "idle").mkdir()
    (videos / "idle" / "x.webm").write_bytes(b"placeholder")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    app = QApplication.instance() or QApplication([])

    lib = MovieLibrary(character_id="shenshen", asset_dir=videos, prewarm_enabled=False)
    try:
        app.processEvents()
        ours = [e for e in _marker(root)["processes"] if e["pid"] == os.getpid()]
        assert ours and ours[0]["packs"] == [], ours
    finally:
        lib.shutdown()
        lib.deleteLater()
        app.processEvents()


# ------------------------------------------------- 设置进程侧：活进程持有即拒删
def test_delete_refuses_pack_held_by_live_process(tmp_path, monkeypatch):
    """标记里有一个活着的进程正在用这套 → 拒删，并说清「先退出主程序」。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.mark_in_use(pack)

    assert page._is_active(pack) is False, "前提：指针早已删掉（停用之后）"
    ok, text = page.delete_pack(pack)
    assert ok is False
    assert "退出主程序" in text, text
    assert pack.is_dir(), "正在播放的素材绝不许被删"

    pack_runtime.release(pack)
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_live_marker_for_other_pack_does_not_block_this_one(tmp_path, monkeypatch):
    """精确判据：登记的是别的那套 → 照删（不许借"有进程在跑"一刀切全拒）。"""
    root = tmp_path / "chars"
    held = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.mark_in_use(held)

    ok, _text = page.delete_pack(other)
    assert ok is True and not other.exists()
    assert page.delete_pack(held)[0] is False and held.is_dir()


def test_dead_marker_does_not_block_delete(tmp_path, monkeypatch):
    """持有者已经退出（pid 已死）→ 标记失效，不许把删除永久锁死。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    (root / pack_runtime.MARKER_NAME).write_text(json.dumps({
        "version": 1,
        "processes": [{"pid": _dead_pid(), "create_time": None,
                       "packs": [_norm(pack)]}]}), encoding="utf-8")

    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def _dead_pid() -> int:
    """一个真实存在过、现在肯定不在的 pid（本进程拉起的子进程，已退出）。"""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=60)
    return proc.pid


# --------------------------------------------------------- 粗判据（实例锁兜底）
def test_delete_refuses_while_main_process_holds_instance_lock(tmp_path, monkeypatch):
    """没有可读标记、但实例锁被活着的进程持有 → 拒删并请用户先退出主程序。"""
    from pet.overlay_instance_gate import OverlayInstanceGate

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert not (root / pack_runtime.MARKER_NAME).exists()

    gate = OverlayInstanceGate(root)      # 与主进程同一把门、同一个目录
    assert gate.acquire() is True
    try:
        ok, text = page.delete_pack(pack)
        assert ok is False
        assert "退出主程序" in text, text
        assert pack.is_dir()
    finally:
        gate.release()

    # 主程序退出（锁释放）→ 没有标记也能删
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


# ---------------------------------------------------- 跨进程：真实子进程 + 真 pid
_CHILD_MARKER = """
import sys
from pet import pack_runtime
pack_runtime.mark_in_use(sys.argv[1])
print("marked", flush=True)
sys.stdin.readline()          # 等父进程放行；EOF 也正常退出（走 atexit 清除）
"""


def _spawn_child(pack: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"]
                                         if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen([sys.executable, "-c", _CHILD_MARKER, str(pack)],
                            cwd=str(REPO_ROOT), env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()
    assert "marked" in line, (line, proc.stderr.read() if proc.poll() is not None else "")
    return proc


def _wait_marker_names(data_dir: Path, pack: Path) -> None:
    """等标记落地（宽预算轮询，不赌固定 sleep）。"""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            entries = _marker(data_dir)["processes"]
        except (OSError, ValueError):
            entries = []
        if any(_norm(pack) in e["packs"] for e in entries):
            return
        time.sleep(0.05)
    raise AssertionError(f"子进程没有登记运行标记: {data_dir}")


def test_cross_process_live_child_blocks_then_exit_allows(tmp_path, monkeypatch):
    """真实跨进程：活着的主进程持有这套 → 拒删；它退出后 → 立刻可删。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(pack)
    try:
        _wait_marker_names(root, pack)
        assert pack_runtime.in_use_reason(pack), "另一个进程持有，必须报在用"
        ok, text = page.delete_pack(pack)
        assert ok is False and "退出主程序" in text, text
        assert pack.is_dir()
    finally:
        # 正常退出（atexit 清除自己的登记）
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=120)

    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_cross_process_killed_child_leaves_stale_marker_that_does_not_block(
        tmp_path, monkeypatch):
    """硬杀（atexit 没跑到）留下的死 pid 标记必须失效，不许永久锁死删除。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(pack)
    try:
        _wait_marker_names(root, pack)
        assert page.delete_pack(pack)[0] is False
        proc.terminate()
        proc.wait(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
    # 死 pid 的条目被忽略（标记文件可能还在）
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


# -------------------------------------------------------------- 停用/指针仍保护
def test_disable_keeps_material_and_active_pointer_still_wins(tmp_path, monkeypatch):
    """停用只删指针（素材留着）；活动指针与运行标记各自拒删的文案不混淆。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.enable_pack(pack) is True
    pack_runtime.mark_in_use(pack)

    ok, text = page.delete_pack(pack)
    assert ok is False and "停用" in text, "活动指针必须仍然优先保护"
    assert pack.is_dir()

    ok, text = page.disable_pack("shenshen")
    assert ok is True and pack.is_dir(), "停用不许删素材"
    ok, text = page.delete_pack(pack)
    assert ok is False and "退出主程序" in text, text
    assert pack.is_dir()

    pack_runtime.release(pack)
    assert page.delete_pack(pack)[0] is True


def test_installed_packs_reports_in_use_marker(tmp_path, monkeypatch):
    """列表数据里带"运行中"的原因，页面据此写文案。"""
    root = tmp_path / "chars"
    held = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.mark_in_use(held)
    rows = {row["folder"]: row for row in page.installed_packs(root)}
    assert "退出主程序" in rows[held.name]["in_use"]
    assert rows[other.name]["in_use"] == ""


# ------------------------------------------------------------ 运行标记自身的健壮性
def test_process_alive_falls_back_when_psutil_missing(monkeypatch):
    """没有 psutil 也要能判活（Windows 用 OpenProcess，POSIX 用信号 0）。"""
    import sys as _sys

    monkeypatch.setitem(_sys.modules, "psutil", None)      # import psutil → ImportError
    assert pack_runtime._process_alive(os.getpid()) is True
    dead = _dead_pid()
    assert pack_runtime._process_alive(dead) is False


def test_marker_write_failure_never_breaks_loading(tmp_path, monkeypatch):
    """标记写不进去（权限/占用）只留日志：起库与删除都不受影响。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    def boom(*_a, **_k):
        raise OSError("占用中")

    monkeypatch.setattr(pack_runtime.os, "replace", boom)
    pack_runtime.mark_in_use(pack)         # 不抛
    assert page.delete_pack(pack)[0] is True


# --------------------------------------------------------------------- UI 文案
@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _page(tmp_path, monkeypatch):
    monkeypatch.setenv(page.ENV_REGISTRY, "https://example.invalid/reg.json")
    monkeypatch.setattr(page, "_registry_parts", lambda urls: [])
    return page.build_content(None)


def test_delete_button_says_why_and_skips_pointless_confirm(tmp_path, monkeypatch, qapp):
    """运行中的包：按钮提示 + 点删除直接给出原因（不弹"确定删除吗"）。"""
    from PySide6.QtWidgets import QMessageBox, QPushButton

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.mark_in_use(pack)

    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a) or QMessageBox.StandardButton.No)

    w = _page(tmp_path, monkeypatch)
    try:
        delete_btn = next(b for b in w.findChildren(QPushButton) if b.text() == "删除")
        assert "退出主程序" in delete_btn.toolTip(), delete_btn.toolTip()
        card = page._PackCard("标清角色包 · 2.0.0", "", "")
        page._on_delete_clicked(pack, card)
        assert asked == [], "明知会拒删就不该先弹确认"
        assert "退出主程序" in card._info.text(), card._info.text()
        assert pack.is_dir()
    finally:
        w.deleteLater()
        qapp.processEvents()
