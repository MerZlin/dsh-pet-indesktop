# -*- coding: utf-8 -*-
"""帧序列 worker 退役确认的进程级守卫（fail-fast：0xC0000409 / 0xC0000005）。

**缺陷形态**：``_PrefetchWorker.retire`` 先 ``retired.emit()``，紧接着
``deleteLater()``——销毁交给它自己所在线程的事件循环。那条 ``retired`` 是
queued 到 clip（GUI 线程）的，等它真的被派发时，**发信人可能已经被销毁**。
旧实现在 ``_on_worker_retired`` 里用 ``self.sender()`` 回读发信人身份，于是
PySide6 的 ``QObject::sender()`` 绑定要把那个指针包成 Python 对象
（``PySide::getWrapperForQObject`` → ``Shiboken::Object::newObjectForType`` →
``qobject_cast`` → MSVC ``_RTDynamicCast``），而它读的是已经释放的内存：

    0xC0000005 (read)  pc = VCRUNTIME140!RTDynamicCast+0x60
    ← QtCore.pyd  ← shiboken6!Object::newObjectForType
    ← pyside6!getWrapperForQObject      （由 frameseq_clip.py 的 self.sender() 进入）

进程随即被 Windows 以 **0xC0000409 fail-fast** 结束，pytest 只看到「子进程提前
退出」或整跑偶发红。它出现在「建库 → processEvents → shutdown 其一 →
processEvents」这条真实序列里（见 ``tests/test_pack_in_use_guard.py`` 的跨进程
用例），既不是退出阶段，也不是收尾阶段。

**本文件的判据**（三条互补，任何一条都能单独钉住回归）：

1. ``test_retire_confirmation_never_reads_sender``：静态守卫——退役确认槽里
   不许出现 ``self.sender()``。这是确定性的，与运行负载无关。
2. ``test_stale_worker_confirmation_is_ignored``：行为守卫——身份判据必须还在
   （换了 worker 之后，旧 worker 的确认不许把 ``_drained`` 置位，否则钉表会在
   新 worker 仍可能交付时摘掉 clip）。
3. ``test_child_process_library_teardown_does_not_fail_fast``：**进程级的账**。
   子进程按真实序列跑 32 轮「两个库同一个包 → processEvents → 关掉其一 →
   processEvents」，断言 **returncode == 0**。这是唯一能看见 fail-fast 的口径：
   bash 会把没有对应 POSIX 信号的 Windows 异常码重编码（0xC0000409→127、
   0xC0000005→139），所以判定必须用 ``subprocess`` 的 returncode。
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import pet

REPO_ROOT = Path(pet.__file__).resolve().parent.parent
FRAMESEQ_SRC = REPO_ROOT / "pet" / "frameseq_clip.py"

#: 子进程压缩轮数。为什么是 32：拿修复前的代码实测，一轮「两个库 + 关掉其一 +
#: processEvents」撞上 fail-fast 的概率只有个位数百分比，单轮几乎测不出来；32 轮
#: 一个进程能把概率推到必现（修复前 20/20 崩，修复后 40/40 干净，见
#: evidence/45/d4c2-library-failfast.md §验证）。整轮成本 ≈0.8s。
_CHILD_ROUNDS = 32

_CHILD = """
import json, os, sys
from pathlib import Path

root, pack_dir, rounds = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
sys.path.insert(0, str(Path(sys.argv[4])))

from PySide6.QtWidgets import QApplication

from pet import frameseq_provision
from pet.library import MovieLibrary

_clips = []
for name, cat in (("待机", "idle"), ("走路", "move"), ("转身", "turn"),
                  ("点击", "click"), ("拖拽", "drag")):
    d = pack_dir / "anim" / cat / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "f_0001.webp").write_bytes(b"x")
    (d / "meta.json").write_text(json.dumps(
        {"fps": 24.0, "frames": 1, "content_sha": "a" * 64,
         "encoder": frameseq_provision.ENCODER_DESC}), encoding="utf-8")
    _clips.append({"name": name, "category": cat, "dir": f"anim/{cat}/{name}",
                   "frames": 1, "key_every": 12, "part": "core",
                   "content_sha": "a" * 64, "bytes": 1})
(pack_dir / "character.json").write_text(json.dumps({
    "schema": 1, "id": pack_dir.parent.name, "name": "深深",
    "canvas": [640, 360], "fps": 24.0, "pipeline": "unblend-white-v6",
    "format": "lossless-frame-v1", "parts": ["core"], "clips": _clips},
    ensure_ascii=False), encoding="utf-8")

app = QApplication.instance() or QApplication([])
libs = []
for _round in range(rounds):
    # 真实序列：两个库同一个包（第二个走同角色媒体共享）→ 泵一轮事件 →
    # 关掉其中一个（帧序列 clip 逐个 close 退役）→ 再泵一轮，正是崩溃发生的窗口。
    pair = [MovieLibrary(character_id=pack_dir.parent.name, asset_dir=pack_dir,
                         prewarm_enabled=False) for _ in range(2)]
    libs.extend(pair)
    app.processEvents()
    pair[0].shutdown()
    app.processEvents()

for lib in libs:
    lib.shutdown()
print("child ok", flush=True)
"""


@pytest.fixture()
def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _function_body(module_src: str, class_name: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(module_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == func_name:
                    return item
    raise AssertionError(f"没找到 {class_name}.{func_name}")


# ------------------------------------------------------------ 1) 静态：不许回读发信人
def test_retire_confirmation_never_reads_sender():
    """退役确认槽不许用 ``self.sender()``：那时发信人可能已经销毁。

    ``sender()`` 回读的是连接上那条对象指针；``retire`` 发完确认就
    ``deleteLater()``，PySide6 为了把这个指针包成 Python 对象会做
    ``qobject_cast``（``_RTDynamicCast``），读到已释放内存就是进程级
    fail-fast。身份必须随信号以**值**传过来（``retired`` 的 int 令牌）。
    """
    src = FRAMESEQ_SRC.read_text(encoding="utf-8")
    func = _function_body(src, "FrameSeqClip", "_on_worker_retired")
    offenders = [
        node.lineno for node in ast.walk(func)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "sender"
    ]
    assert not offenders, (
        "退役确认又回读发信人了（frameseq_clip.py 行 %s）：retire 会先销毁发信人，"
        "sender() 的包装路径会读到已释放内存 → 进程 0xC0000409 fail-fast"
        % offenders
    )


# ------------------------------------------------------------ 2) 行为：身份判据仍在
def test_stale_worker_confirmation_is_ignored(tmp_path):
    """换过 worker 之后，旧 worker 的确认不许置 ``_drained``。

    这是 ``sender()`` 那条判据真正保护的东西：``_drained`` 是钉表摘除的凭据，
    被过期的确认置位就会在**新 worker 仍可能交付**时摘掉 clip（UAF）。去掉
    ``sender()`` 只为去掉悬垂读取，这条语义一点都不能松。
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from pet.frameseq_clip import FrameSeqClip

    QApplication.instance() or QApplication([])
    frames = tmp_path / "turn" / "hop"
    frames.mkdir(parents=True)
    (frames / "f_0001.webp").write_bytes(b"x")
    (frames / "meta.json").write_text(json.dumps({"fps": 24.0, "frames": 1}),
                                     encoding="utf-8")

    clip = FrameSeqClip(frames)
    try:
        old = clip._worker
        clip._revive_prefetch_worker()
        assert clip._worker is not old, "前提：确实换了 worker"

        clip._on_worker_retired(old._itoken)          # 过期确认
        assert clip._drained is False, "旧 worker 的确认不许把交付判成已排空"

        clip._on_worker_retired(clip._worker._itoken)  # 当前 worker 的确认
        assert clip._drained is True, "当前 worker 的确认必须照旧生效"
    finally:
        clip.close()


# ------------------------------------------------------------ 3) 进程级：真退出码
def test_child_process_library_teardown_does_not_fail_fast(tmp_path, _child_env):
    """子进程跑真实的建库/关库序列，必须干净退出（``returncode == 0``）。

    这是进程级的账：崩溃发生在事件派发里，Windows 用 0xC0000409 结束进程，
    本进程内的任何断言都看不见它——只有子进程的 returncode 能。
    """
    pack_dir = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    pack_dir.mkdir(parents=True)
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(tmp_path), str(pack_dir),
         str(_CHILD_ROUNDS), str(REPO_ROOT)],
        cwd=str(REPO_ROOT), env=_child_env, capture_output=True, text=True,
        timeout=300,
    )
    assert proc.returncode == 0, (
        "子进程没有干净退出：returncode=%d（0xC0000409/0xC0000005 一类的 "
        "fail-fast 会以 3221226505/3221225477 出现在这里）\nstdout:\n%s\nstderr:\n%s"
        % (proc.returncode, proc.stdout[-4000:], proc.stderr[-4000:])
    )
    assert "child ok" in proc.stdout
