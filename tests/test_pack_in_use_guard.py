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
import contextlib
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


@contextlib.contextmanager
def _live_pid():
    """一个**现在才创建**、还活着的 pid（退出时收掉）。

    「pid 被复用」的判据是"该进程的创建时刻晚于锁写入"。拿 `os.getpid()` 当被测
    pid 时，那个创建时刻其实是**整个 pytest 进程启动**的时刻：在长套件里跑到这条
    用例往往早就过了锁的 age 窗口，判据于是按"还是原持有者"处理——红的不是产品，
    是把墙钟写进了前提。真正的复用要一个创建于锁写入之后的进程，这里现拉一个。
    """
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=60)


# ------------------------------ 删除一律延迟：锁的四种状态都**不影响**"安排"
def _arrange(pack) -> tuple[bool, str]:
    ok, text = page.delete_pack(pack)
    assert ok is True, text
    assert "已安排删除" in text and "下次启动" in text, text
    assert pack.is_dir(), "当场绝不删素材"
    assert pack_runtime.is_delete_requested(pack)
    return ok, text


def test_lock_missing_still_only_arranges(tmp_path, monkeypatch, lock_dir):
    """没有锁文件（没有主程序）也不当场删：唯一 rmtree 路径是启动清理。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_NONE
    assert pack_runtime.in_use_reason(pack) == ""
    _arrange(pack)


def test_dead_lock_holder_still_only_arranges(tmp_path, monkeypatch, lock_dir):
    """锁里的持有者已退出（陈旧锁）→ 仍然只安排，不当场删。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    _write_lock(lock_dir, _dead_pid(), age_s=5.0)
    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_NONE
    _arrange(pack)


def test_reused_pid_still_only_arranges(tmp_path, monkeypatch, lock_dir):
    """锁里那个 pid 被别的进程复用（创建时刻晚于锁写入）→ 仍然只安排。

    被复用的 pid 用**现拉的、还活着的子进程**：它确实活着（判据不能靠"死了"过关），
    但创建时刻晚于锁写入，所以仍然只安排。拿 `os.getpid()` + 固定 age 会把前提压在
    "本 pytest 进程启动不到 age 那么久"上，长套件里迟早翻转。
    """
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    with _live_pid() as pid:
        _write_lock(lock_dir, pid, age_s=60.0)
        assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_NONE
        _arrange(pack)


def test_unreadable_lock_still_only_arranges(tmp_path, monkeypatch, lock_dir):
    """锁文件读不出持有者 → 只影响提示文案，不影响"安排"（不再当拒删理由）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    (lock_dir / "overlay-instance.lock").write_bytes(b"\x00\xff garbage \x00")

    assert pack_runtime.main_process_verdict() == pack_runtime.VERDICT_UNKNOWN
    hint = pack_runtime.in_use_reason(pack)
    assert hint and "只影响这句提示" in hint, hint
    assert page.delete_refusal(pack) == "", "锁状态不再是拒绝理由"
    _arrange(pack)


def test_disable_then_arrange(tmp_path, monkeypatch, lock_dir):
    """停用只删指针（素材留着）；停用后可安排删除。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    assert page.enable_pack(pack) is True
    ok, text = page.delete_pack(pack)
    assert ok is False and "停用" in text, "活动指针必须仍然优先保护"
    assert pack.is_dir() and not pack_runtime.is_delete_requested(pack)

    ok, _text = page.disable_pack("shenshen")
    assert ok is True and pack.is_dir(), "停用不许删素材"

    _arrange(pack)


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


def test_arranging_twice_is_idempotent(tmp_path, monkeypatch, main_process):
    """连点几次删除：同一份标记、同一个 requested_at，不产生第二个请求。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    first = page.delete_pack(pack)
    stamp = json.loads(pack_runtime.request_path(pack).read_text(encoding="utf-8"))
    second = page.delete_pack(pack)
    again = json.loads(pack_runtime.request_path(pack).read_text(encoding="utf-8"))

    assert first[0] is True and second[0] is True
    assert second[1] == first[1], "重复安排给同样的答复"
    assert again["requested_at"] == stamp["requested_at"], "时间戳不许被重写"
    assert len(list((pack.parent / pack_runtime.REQUEST_DIR).iterdir())) == 1
    assert pack.is_dir()


# ------------------------------------- active 指针三态：读不懂既不能删也不能清
def test_active_pointer_unreadable_blocks_arranging(tmp_path, monkeypatch, main_process):
    """active.json 存在但坏掉 → 不知是否在用，先拒绝安排（不许当"不活动"）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    (pack.parent / "active.json").write_text("{ half json", encoding="utf-8")

    assert pack_runtime.active_state(pack) == pack_runtime.ACTIVE_UNKNOWN
    refusal = page.delete_refusal(pack)
    assert refusal and "active.json" in refusal, refusal
    ok, text = page.delete_pack(pack)
    assert ok is False and text == refusal
    assert pack.is_dir() and not pack_runtime.is_delete_requested(pack)


def test_active_pointer_not_a_dict_also_blocks(tmp_path, monkeypatch, main_process):
    """active.json 是合法 JSON 但不是对象 / use 不是字符串 → 同样按未知处理。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    for bad in ('["use", "x"]', '{"use": 3}', '{"use": "../escape"}'):
        (pack.parent / "active.json").write_text(bad, encoding="utf-8")
        assert pack_runtime.active_state(pack) == pack_runtime.ACTIVE_UNKNOWN, bad
        assert page.delete_pack(pack)[0] is False, bad
    assert pack.is_dir() and not pack_runtime.is_delete_requested(pack)


def test_cleanup_keeps_marker_when_active_pointer_is_unreadable(tmp_path, monkeypatch,
                                                              lock_dir):
    """清理侧同样：指针读不懂就跳过（保留标记与目录），下次修好后再说。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)
    (pack.parent / "active.json").write_text("not json", encoding="utf-8")

    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack.is_dir() and pack_runtime.is_delete_requested(pack)


def test_cleanup_deletes_when_active_pointer_points_elsewhere(tmp_path, monkeypatch,
                                                             lock_dir):
    """指针明确指向**别的**版本 → 这套不是活动包，照常清理。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    other = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)
    (pack.parent / "active.json").write_text(
        json.dumps({"use": other.name}), encoding="utf-8")

    assert pack_runtime.active_state(pack) == pack_runtime.ACTIVE_NO
    assert app_mod._cleanup_requested_pack_deletions() == ["shenshen/2.0.0-base-640x360"]
    assert not pack.exists() and other.is_dir()


# --------------------------- 清理边界：junction/软链越界与解析失败一律不删
def _make_junction(link: Path, target: Path) -> bool:
    """目录联接（Windows 不需要管理员；POSIX 用软链）。造不出来返回 False。"""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True)
        return proc.returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        return False
    return True


def test_cleanup_refuses_target_that_is_a_junction_to_outside(tmp_path, monkeypatch,
                                                              lock_dir):
    """``<id>/<版本>`` 被换成指向根外的 junction → 拒绝删除，标记与根外目录都留着。

    同时断言 ``rmtree`` **一次都没被调用**：光靠 rmtree 自己拒绝是不够的——
    我们要在动手之前就把它挡在门外（拒绝后保留标记，下次也不会误判成孤儿）。
    """
    import shutil as _shutil

    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)

    outside = tmp_path / "outside-pack"
    outside.mkdir()
    (outside / "character.json").write_text("{}", encoding="utf-8")
    (outside / "important.txt").write_text("别删我", encoding="utf-8")
    _shutil.rmtree(pack)
    if not _make_junction(pack, outside):
        pytest.skip("本机不支持目录联接")

    calls: list[str] = []
    real_rmtree = pack_runtime.shutil.rmtree

    def record(path, *a, **k):
        calls.append(str(path))
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(pack_runtime.shutil, "rmtree", record)
    assert app_mod._cleanup_requested_pack_deletions() == []
    assert calls == [], "越界目标不许进入 rmtree"
    assert (outside / "important.txt").is_file(), "根外的东西绝不许删"
    assert pack_runtime.is_delete_requested(pack), "越界就保留标记，别当孤儿清掉"


def test_cleanup_refuses_when_the_id_directory_is_a_junction(tmp_path, monkeypatch,
                                                             lock_dir):
    """``<角色根>/<id>`` 本身是 junction → 标记与目标都在根外，一律不碰。"""
    import shutil as _shutil

    from pet import app as app_mod

    root = tmp_path / "chars"
    root.mkdir(parents=True)
    outside_char = tmp_path / "outside-char"
    pack = _make_pack(outside_char, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    if not _make_junction(root / "shenshen", outside_char / "shenshen"):
        pytest.skip("本机不支持目录联接")
    # 标记经 junction 落到根外（这条路径在设置侧是"合法形状"）
    pack_runtime.request_delete(root / "shenshen" / pack.name)
    assert (outside_char / "shenshen" / pack_runtime.REQUEST_DIR).is_dir()

    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack.is_dir(), "根外的包不许删"
    assert (outside_char / "shenshen" / pack_runtime.REQUEST_DIR).is_dir(), "标记保留"


def test_cleanup_refuses_marker_whose_directory_escapes_the_root(tmp_path, monkeypatch,
                                                                 lock_dir):
    """标记目录本身被换成指向根外的 junction → 不认这个标记，更不删根外目录。"""
    import shutil as _shutil

    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    outside = tmp_path / "outside-markers"
    outside.mkdir()
    if not _make_junction(pack.parent / pack_runtime.REQUEST_DIR, outside):
        pytest.skip("本机不支持目录联接")
    (outside / f"{pack.name}{pack_runtime.REQUEST_SUFFIX}").write_text(
        json.dumps({"version": 1, "folder": pack.name}), encoding="utf-8")

    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack.is_dir(), "根外的标记不许驱动删除"
    assert (outside / f"{pack.name}{pack_runtime.REQUEST_SUFFIX}").is_file()


def test_cleanup_keeps_marker_for_a_dangling_link_target(tmp_path, monkeypatch, lock_dir):
    """目标是指向已消失目录的悬空联接 → "解析不了"，保留标记（不当孤儿清掉）。"""
    import shutil as _shutil

    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    pack_runtime.request_delete(pack)

    gone = tmp_path / "vanishing"
    gone.mkdir()
    _shutil.rmtree(pack)
    if not _make_junction(pack, gone):
        pytest.skip("本机不支持目录联接")
    _shutil.rmtree(gone)                       # 目标没了，联接悬空

    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack_runtime.is_delete_requested(pack), "悬空 ≠ 包已删干净，标记要留着"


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


def test_residue_pack_still_has_a_pending_entry_and_cancel_entry(tmp_path, monkeypatch,
                                                                qapp, main_process):
    """删到一半的残包（没有 character.json）也要看得见、也能取消（终审 Astra）。

    残包在 ``installed_packs`` 里整个消失（那里按索引枚举），如果待删列表也从那里
    派生，"已安排删除"的取消入口就没了——标记成了 UI 上的黑洞。
    """
    from PySide6.QtWidgets import QLabel

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.delete_pack(pack)[0] is True
    (pack / "character.json").unlink()          # 模拟上次删除删到一半

    assert page.installed_packs(root) == [], "前提：残包不在已安装列表里"
    rows = page.pending_deletions(root)
    assert len(rows) == 1 and rows[0]["residue"] is True, rows
    assert rows[0]["path"] == pack and rows[0]["pack_exists"] is True

    w = _page(tmp_path, monkeypatch)
    try:
        assert _buttons(w, "取消删除"), "残包也必须给取消入口"
        labels = [label.text() for label in w.findChildren(QLabel)]
        assert any("已安排删除（残包）" in text for text in labels), labels
        card = page._PackCard("角色包残留 · 2.0.0", "", "")
        page._on_cancel_delete_clicked(pack, card)
        assert "已取消删除" in card._info.text(), card._info.text()
        assert not pack_runtime.is_delete_requested(pack) and pack.is_dir()
    finally:
        w.deleteLater()
        qapp.processEvents()


def test_legacy_in_pack_marker_is_not_auto_handled(tmp_path, monkeypatch, lock_dir):
    """包里残留旧版（未发布）包内标记 → 不当待删，也不自动删；请人手动处理。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    legacy = pack_runtime.legacy_marker_path(pack)
    legacy.write_text(json.dumps({"version": 1}), encoding="utf-8")

    refusal = page.delete_refusal(pack)
    assert refusal and "手动" in refusal, refusal
    ok, text = page.delete_pack(pack)
    assert ok is False and text == refusal
    assert not pack_runtime.is_delete_requested(pack), "包内标记不算新协议的待删请求"
    assert app_mod._cleanup_requested_pack_deletions() == []
    assert pack.is_dir() and legacy.is_file()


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
import os as _os
from pathlib import Path as _Path
_Path(sys.argv[1], "child-ready-" + _os.environ["PET_CHILD_READY_TOKEN"]).write_text(
    "ready", encoding="utf-8")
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
    # venv 的 Scripts/python.exe 是启动器，子进程 os.getpid() != Popen.pid，
    # 所以握手用父进程生成的一次性 token，不用 pid。
    token = os.urandom(8).hex()
    env["PET_CHILD_READY_TOKEN"] = token
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_MAIN, str(lock_dir), *[str(p) for p in packs]],
        cwd=str(REPO_ROOT), env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    # 就绪判定走**文件信号**，不走 stdout 的一行。实测整跑负载下子进程偶发
    # 让 stdout 提前 EOF（进程还活着、returncode=None），用它当就绪判据会随机红。
    # 子进程在真正建好库之后写 child-ready-<pid>，这里按有界预算轮询该文件。
    marker = Path(lock_dir) / f"child-ready-{token}"
    deadline = time.monotonic() + 120.0
    while not marker.exists():
        code = proc.poll()
        if code is not None:
            proc.kill()
            raise AssertionError(
                f"子进程提前退出: returncode={code} {proc.stderr.read()}"
            )
        if time.monotonic() > deadline:
            proc.kill()
            raise AssertionError(
                f"子进程 120s 内没就绪: returncode={proc.poll()} {proc.stderr.read()}"
            )
        time.sleep(0.05)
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


def test_cross_process_exit_then_cleanup_deletes(tmp_path, monkeypatch, lock_dir):
    """真实跨进程：删除永远只是安排；主程序退出后再启动（＝清理）才真的删掉。"""
    from pet import app as app_mod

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
    assert ok is True and "已安排删除" in text, "主程序退出后也不再当场删"
    assert pack.is_dir()

    assert app_mod._cleanup_requested_pack_deletions() == ["shenshen/2.0.0-base-640x360"]
    assert not pack.exists()


def test_cross_process_hard_killed_main_then_cleanup_deletes(tmp_path, monkeypatch,
                                                             lock_dir):
    """主程序被硬杀（残留锁）也不影响：删除只排队，清理照样删得掉。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))

    proc = _spawn_child(lock_dir)
    assert page.delete_pack(pack)[0] is True
    proc.terminate()                 # TerminateProcess：没有清理，锁文件留在盘上
    proc.wait(timeout=120)
    assert (lock_dir / "overlay-instance.lock").exists(), "前提：残留锁文件还在"

    assert app_mod._cleanup_requested_pack_deletions() == ["shenshen/2.0.0-base-640x360"]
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
