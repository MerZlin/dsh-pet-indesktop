# -*- coding: utf-8 -*-
"""角色包运行标记：主进程**实际在播**的版本 → 设置进程的删除判据（4.5.0 终审）。

**为什么需要它**：``active.json`` 只是"下次启动用哪套"的指针。用户点「停用」
（只删指针）之后立刻删旧包，指针已经不保护它，而主进程的播放器仍持有那个目录
逐帧读取——于是删掉正在播放的素材。判据必须是**进程实况**，不是下一次启动的
意图。

**为什么不能靠 Windows 文件占用**：帧是 ``QImage(str(path))`` 一次性读入（见
``frameseq_clip`` 的逐帧加载），不是独占句柄；``shutil.rmtree`` 照样删得掉。

**机制**（终审要求的四条落地）：

1. 主进程加载角色包时把「本进程 + 实际加载的版本目录」写进配置目录下的小 JSON
   （``pack-in-use.json``：``{"version": 1, "processes": [{"pid", "create_time",
   "packs": [绝对路径…]}]}``），退出/切换时清；设置进程读它、用 psutil 校验 pid
   仍存活（含进程创建时刻，防 pid 复用）。
2. 同一份标记里可能有多个进程（``--instance`` 多开共享同一角色根）：每个进程一条，
   各自的 packs 精确到目录。
3. 标记无法回答时退回**现有实例锁**（``overlay-instance.lock``，主进程全程持有）
   做粗判据：锁被一个活着的进程持有、而标记里又没有可用的进程条目 → 拒绝删除并
   要求先退出主程序。宁可拒删（用户重试一次即可）也不误删正在播放的素材。
4. 读不到标记（不存在/损坏/条目全死）不等于"没人用"，见第 3 条；写标记失败只留
   一行日志，绝不影响起库。

标记文件位置与 ``characters_root()`` 同级（默认就是配置目录：用户数据目录下的
``characters/`` 的上一级；``PET_PACK_DIR`` 覆盖时落在它同级），主进程与设置进程
用同一个解析口径，测试因此天然隔离在临时目录里。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

MARKER_NAME = "pack-in-use.json"
MARKER_VERSION = 1
#: 角色包索引文件名（与 ``character_pack.INDEX_NAME`` 同值；本模块保持纯 stdlib，
#: 不在顶层 import 角色包链）。
INDEX_NAME = "character.json"

#: 本进程实际加载的角色包版本目录（``_norm`` 后的字符串）。
_loaded: set[str] = set()
#: 本进程已经写过"我还活着"的标记文件（``_norm`` 后的路径）。
_registered: set[str] = set()
_create_time: float | None = None
_atexit_hooked = False


# --------------------------------------------------------------------- 路径口径
def _norm(path) -> str:
    """跨进程比较用的路径身份：绝对路径 + 大小写归一（Windows 大小写不敏感）。"""
    return os.path.normcase(os.path.abspath(str(path)))


def default_data_dir() -> Path:
    """标记文件所在目录：角色根同级（默认 = 配置目录）。

    与 ``character_packs_page.characters_root`` 同一优先级（``PET_PACK_DIR`` 覆盖
    → 用户数据目录下的 ``characters/``），再取"同级"：名字是 ``characters`` 就用
    它的父目录，否则就用它自己（测试把角色根放在任意命名的临时目录里时，标记
    仍然落在那个临时目录内，不会写到真实配置目录）。
    """
    override = os.environ.get("PET_PACK_DIR", "").strip()
    if override:
        root = Path(override)
    else:
        from .catalog import user_characters_dir
        root = user_characters_dir()
    return root.parent if root.name == "characters" else root


def marker_path(data_dir=None) -> Path:
    base = Path(data_dir) if data_dir is not None else default_data_dir()
    return base / MARKER_NAME


def _version_dir(pack_dir) -> Path | None:
    """``<角色根>/<id>/<版本>`` 且带 ``character.json`` 才算角色包版本目录。

    内置素材树（``assets/characters/<id>/videos``）与老布局没有索引文件，直接
    跳过：它们不是「可停用/可删除的角色包」，写标记只会制造噪声。
    """
    pack = Path(pack_dir)
    try:
        if not (pack / INDEX_NAME).is_file():
            return None
    except OSError:
        return None
    if pack.parent.parent == pack.parent:
        return None
    return pack


# ------------------------------------------------------------------- 存活判定
def _process_alive(pid, create_time=None) -> bool:
    """pid 是否仍活着；给了 ``create_time`` 时还必须对得上（防 pid 复用）。

    查不到进程 → 假；进程在但查不到细节（权限）→ 按活着处理（保守）。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        import psutil
    except Exception:      # noqa: BLE001 - 环境缺 psutil：走 stdlib 兜底
        return _pid_alive_stdlib(pid)
    try:
        proc = psutil.Process(pid)
    except Exception:      # noqa: BLE001 - NoSuchProcess 等：进程不在
        return False
    try:
        if create_time and abs(float(proc.create_time()) - float(create_time)) > 1.0:
            return False      # pid 已被复用：当初那个进程早退出了
        return True
    except Exception:         # noqa: BLE001 - AccessDenied：存在但细节读不到
        return True
    # 刻意**不查** proc.status()（Windows 上一次 10.5ms，实测 200 次中位数）：
    # Process() 构造本身就会对不存在的 pid 抛 NoSuchProcess（0.007ms），足够了。
    # 僵尸进程（只在 POSIX 有、且已经不能读帧）在回收前会被判"活着"——偏保守的
    # 方向：多拒删一次，而不是冒删掉正在播放素材的风险。


def _pid_alive_stdlib(pid: int) -> bool:
    """没有 psutil 时的存活判定（不新增依赖，也不误杀：Windows 用 OpenProcess）。"""
    if os.name != "nt":
        import errno

        try:
            os.kill(int(pid), 0)
        except OSError as exc:
            return exc.errno == errno.EPERM      # 存在但没权限
        return True
    import ctypes

    SYNCHRONIZE = 0x00100000
    ERROR_ACCESS_DENIED = 5
    WAIT_TIMEOUT = 0x102
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # 句柄必须按 64 位指针取，否则 c_int 截断会让 WaitForSingleObject 判错进程
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def _own_create_time() -> float | None:
    """本进程的创建时刻（写进标记，供对方做过期判定）；取不到就留空。"""
    global _create_time
    if _create_time is not None:
        return _create_time
    try:
        import psutil
        _create_time = float(psutil.Process(os.getpid()).create_time())
    except Exception:      # noqa: BLE001 - 缺 psutil/查不到：留空（只按 pid 判活）
        _create_time = 0.0
    return _create_time or None


# --------------------------------------------------------------------- 标记读写
def _read_entries(path: Path) -> list[dict]:
    """读标记里的进程条目；坏文件/坏条目一律丢弃（读不懂 ≠ 有人用）。"""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict):
        return []
    raw = doc.get("processes")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("pid"))
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        packs = item.get("packs")
        out.append({
            "pid": pid,
            "create_time": item.get("create_time") or None,
            "packs": [str(p) for p in packs if isinstance(p, str)] if isinstance(packs, list) else [],
        })
    return out


def _write_entries(path: Path, entries) -> None:
    """原子写标记；失败只留日志（运行标记绝不挡住起库/退出）。

    Windows 上 ``os.replace`` 遇到"另一进程正打开目标文件读"会失败（Python 的
    ``open`` 不带 delete 共享），所以碰撞时立刻重试一次：读侧只读几微秒，第二次
    必定落得下去。
    """
    payload = {"version": MARKER_VERSION, "processes": list(entries)}
    text = json.dumps(payload, ensure_ascii=False)
    for attempt in (1, 2):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError:
            if attempt == 2:
                logger.debug("角色包运行标记写入失败: %s", path, exc_info=True)


def _live_entries(path: Path) -> list[dict]:
    """标记里**当前仍活着**的进程条目（死进程/pid 复用一律剔除）。"""
    return [entry for entry in _read_entries(path)
            if _process_alive(entry["pid"], entry.get("create_time"))]


def _own_entry() -> dict:
    return {"pid": os.getpid(), "create_time": _own_create_time(),
            "packs": sorted(_loaded)}


def _rewrite(data_dir: Path, *, drop_self: bool = False) -> None:
    """重写标记：保留其它活着的进程条目，本进程条目换成最新的事实。"""
    path = marker_path(data_dir)
    others = [entry for entry in _live_entries(path) if entry["pid"] != os.getpid()]
    entries = others if drop_self else others + [_own_entry()]
    if not entries:
        try:
            path.unlink()
        except OSError:
            pass
        _registered.discard(_norm(data_dir))
        return
    _write_entries(path, entries)
    _registered.add(_norm(data_dir))


def _hook_atexit() -> None:
    global _atexit_hooked
    if _atexit_hooked:
        return
    _atexit_hooked = True
    import atexit
    atexit.register(release_all)


# ------------------------------------------------------------------ 主进程侧 API
def mark_in_use(pack_dir) -> None:
    """主进程加载角色包时调用：登记「本进程正持有这个版本目录」。

    非角色包目录（内置素材树/老布局）只做一次"本进程还活着"的登记——那一条让
    设置进程能区分「标记体系里的进程没在用这套」与「根本没有标记可看」，从而
    不必在每次删除前都要求用户退出主程序。
    """
    data_dir = default_data_dir()
    pack = _version_dir(pack_dir)
    if pack is not None:
        _loaded.add(_norm(pack))
    elif _norm(data_dir) in _registered:
        return          # 已经登记过，且这次也没有新包：零 I/O
    _hook_atexit()
    _rewrite(data_dir)


def release(pack_dir) -> None:
    """主进程退出/切换角色时调用：把这套从"正在使用"里摘掉（幂等）。"""
    if not pack_dir:
        return
    key = _norm(pack_dir)
    if key not in _loaded:
        return
    _loaded.discard(key)
    _rewrite(default_data_dir())


def release_all() -> None:
    """进程退出：连同"我还活着"的登记一起摘掉（幂等；atexit 也走这里）。"""
    try:
        data_dir = default_data_dir()
        if _norm(data_dir) not in _registered and not _loaded:
            return
        _loaded.clear()
        _rewrite(data_dir, drop_self=True)
    except Exception:      # noqa: BLE001 - 解释器退出阶段失败绝不冒泡
        logger.debug("角色包运行标记收尾失败", exc_info=True)


# ------------------------------------------------------------------ 设置进程侧 API
def main_process_pid(data_dir=None) -> int:
    """实例锁持有者的 pid（0 = 没有活着的桌宠主进程）。

    只读锁文件里的持有者信息（``QLockFile.getLockInfo``），不抢锁、不改锁。
    """
    base = Path(data_dir) if data_dir is not None else default_data_dir()
    try:
        from .overlay_instance_gate import OverlayInstanceGate
        pid = OverlayInstanceGate(base).holder_pid()
    except Exception:      # noqa: BLE001 - 锁读不出来就当没有主进程（精确判据仍在）
        return 0
    return pid if _process_alive(pid) else 0


def in_use_reason(pack_dir, *, data_dir=None) -> str:
    """这套素材是否正被一个活着的进程播放/持有；是则返回**用户能读的原因**。

    空字符串 = 可以安全删除。判定顺序（精确 → 粗）：
    1. 标记里有活着的进程条目，且它登记了这套 → 拒删（指名进程）；
    2. 标记里有活着的进程条目、但没登记这套 → 放行（那条进程是标记体系里的，
       它的清单就是权威答案）；
    3. 标记缺失/损坏/条目全死 → 看实例锁：持有者活着就拒删并请用户退出主程序。
    """
    pack = Path(pack_dir)
    if not pack.name:
        return ""
    base = Path(data_dir) if data_dir is not None else default_data_dir()
    key = _norm(pack)
    live = _live_entries(marker_path(base))
    for entry in live:
        if key in entry["packs"]:
            return (f"这套素材正在主程序（进程 {entry['pid']}）里播放："
                    "先退出主程序，再删除。")
    if live:
        return ""
    pid = main_process_pid(base)
    if pid:
        return (f"主程序（进程 {pid}）正在运行，暂时无法确认这套素材是否正在播放："
                "先退出主程序，再删除。")
    return ""
