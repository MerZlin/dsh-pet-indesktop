# -*- coding: utf-8 -*-
"""运行中角色包的删除契约（4.5.0 终审第二/三轮）。

**缺陷起点**：主进程正在播放外部角色包时，用户在设置里点「停用」（只删 active.json
指针）后立刻删除旧包，指针已不再保护它，而播放器仍持有那个目录逐帧读取——帧是
``QImage(str(path))`` 一次性读入、不是独占句柄，Windows 的文件占用挡不住。

**第二轮**把判据换成"桌宠主程序是否还活着"（每包运行标记不可靠，见
``pet/pack_runtime.py``）。**第三轮**补上它的死结：设置页只能由主程序拉起，如果
主程序活着就一律拒删，用户永远没有"可删"的时刻。于是删除分两条路：

- 主程序不在 → **立即删**（形状/活动指针的保护不变）；
- 主程序活着 → **安排删除**：包目录写 ``.delete-requested.json``，主程序
  **下次启动、任何素材库/角色枚举之前**把它整个删掉；期间可取消，且这套不能再
  被启用或安装更新。

本文件锁的就是这两条路 + 它们的失败面（标记写失败必须报失败、清理失败必须保留
标记），以及"清理只在主进程启动链里发生"这条结构约束。
"""
from __future__ import annotations

import ast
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
from pet import pack_download as pd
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


# ------------------------------------------------ 主程序不在：立即删（今天的行为）
def test_no_main_process_deletes_immediately_and_leaves_no_request(
        tmp_path, monkeypatch, lock_dir):
    """普通（非活动、主程序不在）的包立刻删掉，且不留安排删除标记。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_NONE
    assert pack_runtime.in_use_reason(pack) == ""

    ok, text = page.delete_pack(pack)
    assert ok is True and not pack.exists()
    assert "已删除" in text, text
    assert not pack_runtime.is_delete_requested(pack)


def test_no_main_process_allows_delete_after_disable(tmp_path, monkeypatch, lock_dir):
    """停用只删指针（素材留着）；主程序不在时随后立即删除。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    assert page.enable_pack(pack) is True
    ok, text = page.delete_pack(pack)
    assert ok is False and "停用" in text, "活动指针必须仍然优先保护"
    assert pack.is_dir() and not pack_runtime.is_delete_requested(pack)

    ok, _text = page.disable_pack("shenshen")
    assert ok is True and pack.is_dir(), "停用不许删素材"

    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists(), "主程序不在时应当删得掉"


def test_dead_lock_holder_allows_immediate_delete(tmp_path, monkeypatch, lock_dir):
    """锁里的持有者已经退出（pid 死了）→ 陈旧锁，立即删。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, _dead_pid(), age_s=5.0)

    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_NONE
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_reused_pid_does_not_block_delete(tmp_path, monkeypatch, lock_dir):
    """锁里那个 pid 被别的进程复用了（创建时刻晚于锁写入）→ 视为陈旧，立即删。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, os.getpid(), age_s=3600.0)

    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_NONE
    ok, _text = page.delete_pack(pack)
    assert ok is True and not pack.exists()


def test_unreadable_lock_refuses_and_writes_no_request(tmp_path, monkeypatch, lock_dir):
    """锁文件在、但读不出持有者 → 保守拒删并明说；连"安排"也不做（不猜）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    (lock_dir / "overlay-instance.lock").write_bytes(b"\x00\xff garbage \x00")

    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_UNKNOWN
    reason = pack_runtime.in_use_reason(pack)
    assert reason and "无法确认" in reason, reason
    ok, text = page.delete_pack(pack)
    assert ok is False and "无法确认" in text, text
    assert pack.is_dir() and not pack_runtime.is_delete_requested(pack)


# ------------------------------------------ 主程序活着：安排删除（下次启动生效）
def test_live_main_process_arranges_deletion_and_keeps_dir(tmp_path, monkeypatch,
                                                           main_process):
    """主程序活着 → 不删目录，写「下次启动删除」标记；文案说清生效时机。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page._is_active(pack) is False, "前提：指针不指向这套"

    ok, text = page.delete_pack(pack)
    assert ok is True, text
    assert "已安排删除" in text and "下次启动" in text, text
    assert pack.is_dir(), "运行期间绝不许当场删"
    assert pack_runtime.is_delete_requested(pack)
    doc = json.loads(pack_runtime.request_path(pack).read_text(encoding="utf-8"))
    assert doc["version"] == pack_runtime.REQUEST_VERSION
    assert doc["folder"] == pack.name
    assert doc["pid"] == os.getpid()
    assert abs(doc["requested_at"] - time.time()) < 300


def test_marker_is_written_outside_the_pack_directory(tmp_path, monkeypatch,
                                                      main_process):
    """标记在包**外**（``<id>/.delete-requested/<版本>.json``），包内一个都不留。

    位置是契约：``rmtree`` 删到一半失败会先吃掉包内的东西，标记在包里就可能跟着
    消失，"保留标记下次重试"就不成立了。
    """
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True

    marker = pack_runtime.request_path(pack)
    assert marker.is_file()
    assert marker == pack.parent / pack_runtime.REQUEST_DIR / (
        f"{pack.name}{pack_runtime.REQUEST_SUFFIX}")
    assert marker.parent.parent == pack.parent, "标记目录必须是 <角色根>/<id>/ 的直接子目录"
    inside = {child.name for child in pack.iterdir()}
    assert pack_runtime.REQUEST_DIR not in inside, inside
    assert ".delete-requested.json" not in inside, inside


def test_arrangement_applies_to_every_pack_not_just_the_loaded_one(
        tmp_path, monkeypatch, main_process):
    """"主程序在读哪一套"跨进程答不准：任何包都只能安排，不能当场删。"""
    root = tmp_path / "chars"
    newest = _make_pack(root, "shenshen", "3.0.0-base-640x360")
    older = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    for pack in (newest, older):
        ok, text = page.delete_pack(pack)
        assert ok is True and "已安排删除" in text, (pack, text)
        assert pack.is_dir() and pack_runtime.is_delete_requested(pack)


def test_active_pack_refused_and_writes_no_request(tmp_path, monkeypatch, main_process):
    """活动包仍然先拒（先停用）；拒的时候不许偷偷写安排标记。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.enable_pack(pack) is True

    ok, text = page.delete_pack(pack)
    assert ok is False and "停用" in text, text
    assert pack.is_dir() and not pack_runtime.is_delete_requested(pack)


def test_request_write_failure_reports_failure(tmp_path, monkeypatch, main_process):
    """标记写不进去（同名目录占位）→ 返回失败，绝不谎报"已安排"。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    marker = pack_runtime.request_path(pack)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.mkdir()                    # 真实 FS 错误：文件位置被目录占了

    ok, text = page.delete_pack(pack)
    assert ok is False, "写失败必须报失败"
    assert "安排删除失败" in text, text
    assert "已安排删除" not in text
    assert pack.is_dir()


def test_cancel_delete_keeps_pack_and_clears_marker(tmp_path, monkeypatch, main_process):
    """取消删除：标记消失、素材原样留着；再取消一次如实说"本来没安排"。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True

    ok, text = page.cancel_delete_pack(pack)
    assert ok is True and "已取消删除" in text, text
    assert not pack_runtime.is_delete_requested(pack)
    assert pack.is_dir() and page._is_active(pack) is False

    ok, text = page.cancel_delete_pack(pack)
    assert ok is False and "没有安排删除" in text, text


def test_lock_is_looked_up_in_config_dir_not_pack_root(tmp_path, monkeypatch, lock_dir):
    """``PET_PACK_DIR`` 覆盖角色根时锁仍在配置目录（第一版跟着角色根漂 → 假阴性）。"""
    root = tmp_path / "somewhere-else" / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, os.getpid())        # 活着的持有者，就在配置目录里

    assert pack_runtime.main_process_pid() == os.getpid()
    ok, text = page.delete_pack(pack)
    assert ok is True and "已安排删除" in text, text
    assert pack.is_dir() and pack_runtime.is_delete_requested(pack)


# --------------------------------------------------- 下次启动：主进程清理接线
def test_startup_cleanup_deletes_requested_pack(tmp_path, monkeypatch, lock_dir):
    """主进程下次启动：清掉安排删除的包（目录与标记一起消失）。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)

    removed = app_mod._cleanup_requested_pack_deletions()

    assert removed == ["shenshen/2.0.0-base-640x360"], removed
    assert not pack.exists()
    assert other.is_dir(), "没安排删除的包一个都不许碰"
    assert app_mod._cleanup_requested_pack_deletions() == [], "幂等：第二次无事可做"


def test_cleanup_failure_keeps_marker_so_it_retries(tmp_path, monkeypatch, lock_dir):
    """删到一半失败 → 标记与目录都留着，下次启动重试并真的删掉（标记在包外）。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)
    real_rmtree = pack_runtime.shutil.rmtree

    def wipe_contents_then_boom(path, *a, **k):
        # 最坏情况：包内的东西全被删掉（含曾经放在包内的标记），然后失败
        for child in Path(path).iterdir():
            if child.is_dir():
                real_rmtree(child)
            else:
                child.unlink()
        raise OSError("文件被占用")

    monkeypatch.setattr(pack_runtime.shutil, "rmtree", wipe_contents_then_boom)
    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack.is_dir(), "失败时不谎报清理完成"
    assert pack_runtime.is_delete_requested(pack), "标记必须留着（包内已被清空也不影响）"

    monkeypatch.setattr(pack_runtime.shutil, "rmtree", real_rmtree)
    assert app_mod._cleanup_requested_pack_deletions() == ["shenshen/2.0.0-base-640x360"]
    assert not pack.exists()
    assert not pack_runtime.request_path(pack).exists(), "成功后标记必须消失"


def test_cancel_prunes_the_marker_directory(tmp_path, monkeypatch, main_process):
    """取消后标记目录也要收掉：角色目录里不许留空壳隐藏目录。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True
    marker_dir = pack.parent / pack_runtime.REQUEST_DIR
    assert marker_dir.is_dir()

    assert page.cancel_delete_pack(pack)[0] is True
    assert not marker_dir.exists(), "最后一个标记撤掉后目录要收掉"
    assert pack.is_dir()


def test_orphan_marker_is_cleaned_when_pack_is_already_gone(tmp_path, monkeypatch,
                                                            lock_dir):
    """包已经不在了、标记还在 → 启动清理把孤儿标记收掉（不是留着占位）。"""
    import shutil as _shutil

    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)
    _shutil.rmtree(pack)                       # 包被别处删掉，标记成了孤儿
    assert pack_runtime.is_delete_requested(pack)

    assert app_mod._cleanup_requested_pack_deletions() == []
    assert not pack_runtime.request_path(pack).exists()
    assert not (pack.parent / pack_runtime.REQUEST_DIR).exists()


def test_cleanup_skips_pack_that_became_active(tmp_path, monkeypatch, lock_dir):
    """标记写完之后这套又被设成活动包 → 启动时不许删（保留标记 + 目录）。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)
    (pack.parent / "active.json").write_text(
        json.dumps({"use": pack.name}), encoding="utf-8")

    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack.is_dir() and pack_runtime.is_delete_requested(pack)


def test_cleanup_is_not_run_by_the_settings_process():
    """清理只被主进程启动链调用：设置独立进程绝不替主进程删包（结构守卫）。"""
    callers = set()
    for path in sorted((REPO_ROOT / "pet").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr == "cleanup_requested"):
                callers.add(path.relative_to(REPO_ROOT).as_posix())
    assert callers == {"pet/app.py"}, callers
    # 设置进程连 pet.app 都不该 import（它自己就是"不跑清理"的前提）
    settings_entry = (REPO_ROOT / "pet/__main__.py").read_text(encoding="utf-8")
    assert "from .app import main as app_main" in settings_entry
    assert settings_entry.index('"--settings" in sys.argv') < settings_entry.index(
        "from .app import main as app_main"), "设置分流必须早于导入 pet.app"


def test_startup_cleanup_runs_before_any_library_is_built():
    """接线顺序：清理调用在 ``main`` 里早于 ``AppShell``（也就早于任何素材库）。"""
    tree = ast.parse((REPO_ROOT / "pet/app.py").read_text(encoding="utf-8"))
    main_fn = next(n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "main")
    calls = sorted((n for n in ast.walk(main_fn) if isinstance(n, ast.Call)),
                   key=lambda n: (n.lineno, n.col_offset))
    names = [ast.unparse(call.func) for call in calls]
    assert "_cleanup_requested_pack_deletions" in names
    assert names.index("_cleanup_requested_pack_deletions") < names.index("AppShell")


# ---------------------------------------- 安排删除期间：启用/安装都必须被挡住
def test_use_pack_refuses_arranged_pack(tmp_path, monkeypatch, main_process):
    """已安排删除的包不能被"使用这套"：否则下次启动会把正在用的那套删掉。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True

    assert page.use_pack(pack) is False
    assert page.enable_pack(pack) is False
    assert page._is_active(pack) is False, "指针不许被写出来"
    assert pack.is_dir()


def test_install_part_refuses_arranged_pack(tmp_path, monkeypatch, main_process):
    """已安排删除的包不接受安装/更新：装进去的内容下次启动会连目录一起被删。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True

    with pytest.raises(pd.DownloadError) as exc:
        pd.install_part(tmp_path / "whatever.zip", pack)
    assert "已安排删除" in str(exc.value)
    assert pack.is_dir() and pack_runtime.is_delete_requested(pack)


def test_installed_packs_flags_pending_delete(tmp_path, monkeypatch, main_process):
    """列表数据带「已安排删除」，卡片据此换取消入口。"""
    root = tmp_path / "chars"
    requested = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    plain = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(requested)[0] is True

    rows = {row["folder"]: row for row in page.installed_packs(root)}
    assert rows[requested.name]["pending_delete"] is True
    assert rows[plain.name]["pending_delete"] is False
    assert "下次启动" in rows[requested.name]["in_use"]


# ----------------------------------------- 跨进程：真实主进程 / 两个素材库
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


def test_cross_process_two_libraries_same_pack_one_closed_still_defers(
        tmp_path, monkeypatch, lock_dir):
    """真实跨进程：两个库同一个包、关掉其一 → 只能安排删除；退出后启动清理才真删。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir, pack, pack)
    try:
        ok, text = page.delete_pack(pack)
        assert ok is True and "已安排删除" in text, text
        assert pack.is_dir(), "另一个库还在播，绝不许当场删"
        assert pack_runtime.is_delete_requested(pack)
    finally:
        _stop(proc)

    # 主程序这次退出了：下次启动（＝下一次清理）才真正删除
    assert app_mod._cleanup_requested_pack_deletions() == [
        "shenshen/2.0.0-base-640x360"]
    assert not pack.exists()


def test_cross_process_exit_allows_immediate_delete(tmp_path, monkeypatch, lock_dir):
    """真实跨进程：主程序活着只能安排；它正常退出后立即删（锁随之释放）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir)
    try:
        ok, text = page.delete_pack(pack)
        assert ok is True and "已安排删除" in text, text
        assert pack.is_dir(), "主程序活着时不许当场删"
    finally:
        _stop(proc)

    assert not (lock_dir / "overlay-instance.lock").exists(), "正常退出必须解锁"
    ok, text = page.delete_pack(pack)
    assert ok is True and "已删除" in text, text
    assert not pack.exists()


def test_cross_process_hard_killed_main_leaves_stale_lock_that_does_not_block(
        tmp_path, monkeypatch, lock_dir):
    """主程序被硬杀（没走到解锁）→ 锁里的 pid 已死，删除不许被永久锁死。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir)
    assert page.delete_pack(pack)[0] is True
    proc.terminate()                 # TerminateProcess：没有清理，锁文件留在盘上
    proc.wait(timeout=120)
    assert (lock_dir / "overlay-instance.lock").exists(), "前提：残留锁文件还在"

    ok, text = page.delete_pack(pack)
    assert ok is True and "已删除" in text, text
    assert not pack.exists()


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


# --------------------------------------------------------------------- UI 文案
@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _page(_tmp_path, monkeypatch):
    monkeypatch.setenv(page.ENV_REGISTRY, "https://example.invalid/reg.json")
    monkeypatch.setattr(page, "_registry_parts", lambda urls: [])
    return page.build_content(None)


def _buttons(widget, text: str) -> list:
    from PySide6.QtWidgets import QPushButton
    return [b for b in widget.findChildren(QPushButton) if b.text() == text]


def test_delete_button_says_deferred_and_asks_before_arranging(tmp_path, monkeypatch,
                                                               qapp, main_process):
    """主程序在跑：按钮提示写明"下次启动"，点删除要确认，确认后只写标记。"""
    from PySide6.QtWidgets import QMessageBox

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a) or QMessageBox.StandardButton.Yes)

    w = _page(tmp_path, monkeypatch)
    try:
        delete_btn = _buttons(w, "删除")[0]
        assert "下次启动" in delete_btn.toolTip(), delete_btn.toolTip()
        card = page._PackCard("标清角色包 · 2.0.0", "", "")
        page._on_delete_clicked(pack, card)
        assert len(asked) == 1, "安排删除要先确认"
        assert "下次启动" in asked[0][2], asked[0][2]
        assert pack_runtime.is_delete_requested(pack) and pack.is_dir()
    finally:
        w.deleteLater()
        qapp.processEvents()


def test_delete_button_skips_confirm_for_hard_refusal(tmp_path, monkeypatch, qapp,
                                                      main_process):
    """明知会拒（活动包）就不弹确认框：直接把原因写在卡片上。"""
    from PySide6.QtWidgets import QMessageBox

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.enable_pack(pack) is True
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a) or QMessageBox.StandardButton.No)

    card = page._PackCard("标清角色包 · 2.0.0", "", "")
    page._on_delete_clicked(pack, card)
    assert asked == [], "会被拒就不该先问"
    assert "停用" in card._info.text(), card._info.text()
    assert not pack_runtime.is_delete_requested(pack)


def test_pending_pack_card_offers_only_cancel(tmp_path, monkeypatch, qapp, main_process):
    """已安排删除的包：卡片看得见状态，只剩「取消删除」，没有删除/使用入口。"""
    from PySide6.QtWidgets import QLabel

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True

    w = _page(tmp_path, monkeypatch)
    try:
        assert _buttons(w, "取消删除"), "必须给取消入口"
        assert not _buttons(w, "删除"), "安排删除后不该再给删除按钮"
        assert not _buttons(w, "使用这套"), "待删包不能再被启用"
        labels = [label.text() for label in w.findChildren(QLabel)]
        assert any("已安排删除" in text for text in labels), labels

        card = page._PackCard("标清角色包 · 2.0.0", "", "")
        page._on_cancel_delete_clicked(pack, card)
        assert "已取消删除" in card._info.text(), card._info.text()
        assert not pack_runtime.is_delete_requested(pack) and pack.is_dir()
    finally:
        w.deleteLater()
        qapp.processEvents()


def test_use_button_on_pending_pack_states_the_reason(tmp_path, monkeypatch, qapp,
                                                      main_process):
    """按钮即使被别处调用：待删包启用失败时要给出**具体**原因（不是"core 不完整"）。"""
    from PySide6.QtWidgets import QPushButton

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True

    card = page._PackCard("标清角色包 · 2.0.0", "", "")
    button = QPushButton("使用这套")
    page._on_use_clicked(pack, button, card)
    assert "已安排删除" in button.text(), button.text()
    assert "取消删除" in card._info.text(), card._info.text()
    assert page._is_active(pack) is False


# ------------------------------------------------------------ 进程存活判定本身
def test_process_alive_falls_back_when_psutil_missing(monkeypatch):
    """没有 psutil 也要能判活（Windows 用 OpenProcess，POSIX 用信号 0）。"""
    monkeypatch.setitem(sys.modules, "psutil", None)      # import psutil → ImportError
    assert pack_runtime._process_alive(os.getpid()) is True
    dead = _dead_pid()
    assert pack_runtime._process_alive(dead) is False
