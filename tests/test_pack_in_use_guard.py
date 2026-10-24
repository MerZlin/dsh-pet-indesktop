# -*- coding: utf-8 -*-
"""运行中角色包不许被删除（4.5.0 终审第二轮）。

**缺陷**：主进程正在播放外部角色包时，用户在设置里点「停用」（只删 active.json
指针）后立刻删除旧包，指针已不再保护它，而播放器仍持有那个目录逐帧读取——帧是
``QImage(str(path))`` 一次性读入、不是独占句柄，Windows 的文件占用挡不住，于是
正在播放的素材被删掉。

**第一版的每包运行标记被终审判定不可靠**，本文件锁的是替换后的判据：

1. 同一套包被同一个进程里的两个 ``MovieLibrary`` 加载、关掉其中一个——另一个
   还在播，删除必须仍然被拒（第一版把两库共享的路径集合当成"谁在用"，一关就
   把保护摘光）；
2. 主程序活着 → **任何**角色包都拒删（未启用、别的版本也一样），理由里必须写明
   「先退出主程序」；主程序不在 → 删除放行，``active.json`` 指针保护照旧；
3. 锁里的持有者已退出（pid 死了、或 pid 被别的进程复用）→ 视为陈旧，允许删除；
4. 锁文件在但读不出持有者 → **保守拒删并说明白**，绝不假装安全；
5. 主程序的锁在**配置目录**里，不跟着 ``PET_PACK_DIR``（角色根）跑——覆盖角色根
   之后不许出现"找不到锁 ⇒ 没人在跑"的假阴性；
6. ``installed_packs`` 的 ``in_use`` 字段与设置页文案照旧可用。
"""
from __future__ import annotations

import json
import os
import socket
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


@pytest.fixture()
def lock_dir(tmp_path, monkeypatch):
    """实例锁所在目录（= 配置目录）：钉到临时目录，用例自己决定要不要摆锁。

    与 conftest 的 ``_isolate_main_process_lock`` 同一个 seam，这里显式再钉一次：
    本文件断言的就是这条路径解析，不能依赖别处的夹具。
    """
    monkeypatch.setattr(pack_runtime, "_default_base", lambda: tmp_path)
    path = tmp_path / pack_runtime.APP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture()
def main_process(lock_dir):
    """一个**活着的桌宠主程序**：本进程抢同一把实例锁（真实 QLockFile）。

    进程内抢门就是真实接缝：判据问的是"锁里那个 pid 还活着吗"，本进程恰好活着，
    与主程序在跑时的状态完全同形。
    """
    from pet.overlay_instance_gate import OverlayInstanceGate

    gate = OverlayInstanceGate(lock_dir)
    assert gate.acquire() is True
    try:
        yield gate
    finally:
        gate.release()


def _write_lock(lock_dir: Path, pid: int, *, age_s: float = 0.0) -> Path:
    """摆一个锁文件（QLockFile 的文件格式：pid / 程序名 / 主机名 / 机器码）。"""
    path = lock_dir / "overlay-instance.lock"
    path.write_text(f"{pid}\nlocktest\n{socket.gethostname()}\nmachine\n\n",
                    encoding="utf-8")
    if age_s:
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
    return path


def _dead_pid() -> int:
    """一个真实存在过、现在肯定不在的 pid（本进程拉起的子进程，已退出）。"""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=60)
    return proc.pid


# ---------------------------------------------------- 主程序活着：一律拒删（①）
def test_live_main_process_refuses_even_inactive_pack(tmp_path, monkeypatch, main_process):
    """未启用（指针不指向它）的包，只要主程序活着就拒删，并说清下一步。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page._is_active(pack) is False, "前提：指针不指向这套"

    ok, text = page.delete_pack(pack)
    assert ok is False
    assert "退出主程序" in text, text
    assert pack.is_dir(), "运行期间绝不许删掉任何角色包"


def test_live_main_process_refuses_packs_it_never_loaded(tmp_path, monkeypatch,
                                                        main_process):
    """主程序活着但没加载过这套：仍然拒删（"哪套在被读"跨进程答不准）。"""
    root = tmp_path / "chars"
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert pack_runtime.in_use_reason(other), "必须保守报在用"
    assert page.delete_pack(other)[0] is False and other.is_dir()


def test_other_version_pack_also_refused_while_main_runs(tmp_path, monkeypatch,
                                                         main_process):
    """同一角色的另一套（从没被加载过）一样拒删——判据是进程，不是包。"""
    root = tmp_path / "chars"
    newest = _make_pack(root, "shenshen", "3.0.0-base-640x360")
    older = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(newest)[0] is False
    assert page.delete_pack(older)[0] is False
    assert newest.is_dir() and older.is_dir()


# ------------------------------- 主程序不在：指针保护后放行（②③④⑤ 的正面侧）
def test_no_main_process_allows_delete_after_disable(tmp_path, monkeypatch, lock_dir):
    """停用只删指针（素材留着）；主程序不在时随后可以删除。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    assert page.enable_pack(pack) is True
    ok, text = page.delete_pack(pack)
    assert ok is False and "停用" in text, "活动指针必须仍然优先保护"
    assert pack.is_dir()

    ok, _text = page.disable_pack("shenshen")
    assert ok is True and pack.is_dir(), "停用不许删素材"

    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists(), "主程序不在时应当删得掉"


def test_plain_non_active_pack_deletes_when_no_main_process(tmp_path, monkeypatch):
    """普通（非活动、主程序不在）的包照旧删得掉——判据不许把删除永久锁死。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert pack_runtime.in_use_reason(pack) == ""
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_dead_lock_holder_allows_delete(tmp_path, monkeypatch, lock_dir):
    """锁里的持有者已经退出（pid 死了）→ 陈旧锁，删得掉。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, _dead_pid(), age_s=5.0)

    assert pack_runtime.in_use_reason(pack) == ""
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_reused_pid_does_not_block_delete(tmp_path, monkeypatch, lock_dir):
    """锁里那个 pid 被别的进程复用了（创建时刻晚于锁写入）→ 视为陈旧，删得掉。

    锁写在一小时前，而 pid 指向的进程是刚创建的：它不可能是当初的持有者。
    """
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, os.getpid(), age_s=3600.0)

    assert pack_runtime.in_use_reason(pack) == ""
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_unreadable_lock_refuses_and_says_so(tmp_path, monkeypatch, lock_dir):
    """锁文件在、但读不出持有者 → 保守拒删并明说，绝不假装安全。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    (lock_dir / "overlay-instance.lock").write_bytes(b"\x00\xff garbage \x00")

    reason = pack_runtime.in_use_reason(pack)
    assert reason, "读不出持有者时不许说'可以删'"
    assert "无法确认" in reason, reason
    ok, text = page.delete_pack(pack)
    assert ok is False and "无法确认" in text, text
    assert pack.is_dir()


def test_lock_is_looked_up_in_config_dir_not_pack_root(tmp_path, monkeypatch, lock_dir):
    """``PET_PACK_DIR`` 覆盖角色根时锁仍在配置目录（第一版跟着角色根漂 → 假阴性）。"""
    root = tmp_path / "somewhere-else" / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, os.getpid())        # 活着的持有者，就在配置目录里

    assert pack_runtime.main_process_pid() == os.getpid()
    assert page.delete_pack(pack)[0] is False
    assert pack.is_dir()


# ------------------------------------------- 跨进程：真实主进程 / 两个素材库（①B1）
_CHILD_MAIN = """
import sys
from PySide6.QtWidgets import QApplication
from pet.overlay_instance_gate import OverlayInstanceGate

gate = OverlayInstanceGate(sys.argv[1])
assert gate.acquire(), "抢门失败：临时目录被占用"
packs = sys.argv[2:]
app = QApplication.instance() or QApplication([])
libs = []
if packs:
    from pet.library import MovieLibrary
    for pack in packs:
        libs.append(MovieLibrary(character_id="shenshen", asset_dir=pack,
                                 prewarm_enabled=False))
    app.processEvents()
    if len(libs) > 1:
        libs[0].shutdown()          # 关掉其中一个库，另一个仍在播
        app.processEvents()
print("ready", flush=True)
sys.stdin.readline()
for lib in libs:
    lib.shutdown()
gate.release()
"""


def _spawn_child(lock_dir: Path, *packs: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"]
                                         if env.get("PYTHONPATH") else "")
    # 子进程只抢锁/建库，不建窗：无头环境（CI）下用 offscreen 平台，
    # 父进程若已指定平台则尊重它（setdefault）。
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_MAIN, str(lock_dir), *[str(p) for p in packs]],
        cwd=str(REPO_ROOT), env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()
    if "ready" not in line:
        proc.kill()
        raise AssertionError(f"子进程没起来: {line!r} {proc.stderr.read()}")
    return proc


def _stop(proc: subprocess.Popen) -> None:
    """放行子进程让它正常退出（走 gate.release()）；超时就硬杀。"""
    try:
        if proc.poll() is None:
            proc.stdin.write("\n")
            proc.stdin.flush()
        proc.wait(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=60)


def test_cross_process_two_libraries_same_pack_one_closed_still_refused(
        tmp_path, monkeypatch, lock_dir):
    """真实跨进程：同一套包两个库、关掉其中一个，删除必须仍被拒（B1 回归）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir, pack, pack)
    try:
        ok, text = page.delete_pack(pack)
        assert ok is False, "另一个库还在播，绝不许删"
        assert "退出主程序" in text, text
        assert pack.is_dir()
    finally:
        _stop(proc)

    # 主程序正常退出（解锁）后放行
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_cross_process_exit_allows_delete(tmp_path, monkeypatch, lock_dir):
    """真实跨进程：主程序正常退出（锁随之释放）→ 立刻可删（③）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir)
    try:
        assert page.delete_pack(pack)[0] is False
        assert pack.is_dir()
    finally:
        _stop(proc)

    assert not (lock_dir / "overlay-instance.lock").exists(), "正常退出必须解锁"
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_cross_process_hard_killed_main_leaves_stale_lock_that_does_not_block(
        tmp_path, monkeypatch, lock_dir):
    """主程序被硬杀（没走到解锁）→ 锁里的 pid 已死，删除不许被永久锁死。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir)
    assert page.delete_pack(pack)[0] is False
    proc.terminate()                 # TerminateProcess：没有清理，锁文件留在盘上
    proc.wait(timeout=120)
    assert (lock_dir / "overlay-instance.lock").exists(), "前提：残留锁文件还在"

    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


# --------------------------------------------------- 第一版的标记机制必须已移除
def test_library_no_longer_writes_a_runtime_marker(tmp_path, monkeypatch):
    """``MovieLibrary`` 不再写 ``pack-in-use.json``：删除判据不靠自报清单。"""
    from PySide6.QtWidgets import QApplication

    from pet.library import MovieLibrary

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    app = QApplication.instance() or QApplication([])

    lib = MovieLibrary(character_id="shenshen", asset_dir=pack, prewarm_enabled=False)
    try:
        app.processEvents()
        assert not (root / "pack-in-use.json").exists()
        assert not (pack.parent / "pack-in-use.json").exists()
    finally:
        lib.shutdown()
        lib.deleteLater()
        app.processEvents()
    assert not hasattr(pack_runtime, "mark_in_use")
    assert not hasattr(pack_runtime, "release")


# ------------------------------------------------------------ 列表数据 / UI 文案
def test_installed_packs_reports_in_use_while_main_runs(tmp_path, monkeypatch,
                                                       main_process):
    """列表数据里带"运行中"的原因，页面据此写文案（未启用的套也一样）。"""
    root = tmp_path / "chars"
    held = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    rows = {row["folder"]: row for row in page.installed_packs(root)}
    assert "退出主程序" in rows[held.name]["in_use"]
    assert "退出主程序" in rows[other.name]["in_use"]


def test_installed_packs_has_no_in_use_reason_without_main_process(tmp_path, monkeypatch,
                                                                  lock_dir):
    root = tmp_path / "chars"
    held = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    rows = {row["folder"]: row for row in page.installed_packs(root)}
    assert rows[held.name]["in_use"] == ""
    assert rows[other.name]["in_use"] == ""


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _page(_tmp_path, monkeypatch):
    monkeypatch.setenv(page.ENV_REGISTRY, "https://example.invalid/reg.json")
    monkeypatch.setattr(page, "_registry_parts", lambda urls: [])
    return page.build_content(None)


def test_delete_button_says_why_and_skips_pointless_confirm(tmp_path, monkeypatch, qapp,
                                                           main_process):
    """主程序在跑：按钮提示 + 点删除直接给出原因（不弹"确定删除吗"）。"""
    from PySide6.QtWidgets import QMessageBox, QPushButton

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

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


# ------------------------------------------------------------ 进程存活判定本身
def test_process_alive_falls_back_when_psutil_missing(monkeypatch):
    """没有 psutil 也要能判活（Windows 用 OpenProcess，POSIX 用信号 0）。"""
    monkeypatch.setitem(sys.modules, "psutil", None)      # import psutil → ImportError
    assert pack_runtime._process_alive(os.getpid()) is True
    dead = _dead_pid()
    assert pack_runtime._process_alive(dead) is False
