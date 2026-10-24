# -*- coding: utf-8 -*-
"""角色包删除判据：桌宠主程序活着，就不删任何角色包（4.5.0 终审第二轮）。

**为什么需要它**：``active.json`` 只是"下次启动用哪套"。用户点「停用」（只删指针）
之后立刻删旧包，指针已经不再保护它，而主进程的播放器仍持有那个目录逐帧读取——
帧是 ``QImage(str(path))`` 一次性读入，不是独占句柄，Windows 的文件占用挡不住。

**为什么不再用每包运行标记**：第一版让主进程自报"我加载了哪些版本目录"
（``pack-in-use.json``），设置进程据此判删。终审证明它答不准：

1. 同一套包被同一个进程里的两个 ``MovieLibrary`` 加载时，两边共享一个进程内
   路径集合，任一库关闭就把这套从集合里摘掉——另一个库还在播，保护已经没了；
2. 标记是跨进程共享的 JSON，读改写没有锁；写失败（占用/权限）只留日志，于是
   "清单里没有它"与"清单写丢了"在设置进程看来完全一样，删除照旧放行；
3. 路径是字符串比较（``normcase`` + ``abspath``），junction / 软链 / 不同写法
   的别名认不出同一目录；
4. 兜底用的实例锁目录跟着 ``PET_PACK_DIR`` 漂：覆盖了角色根之后，设置进程去错
   目录找锁，"主程序还在跑"变成假阴性。

**结论**：跨进程能可靠回答的只有一件事——**桌宠主程序还活着吗**。判据降到这一条：

- 主程序活着 → 所有角色包一律拒删（没法确认它正在读哪一套，保守到底）；
- 主程序不在（锁文件缺失、持有者已退出、或那个 pid 已被别的进程复用）→ 允许
  删除，``active.json`` 的指针保护照旧（启用中的那套另有一条拒绝理由）；
- 锁文件在、但读不出持有者（内容损坏、权限读不到）→ **保守拒删并说明白**：
  宁可让用户重试一次，也不假装"没人用"。

用户目标"绝不误删运行中的素材"优先于"少拒几次"，所以这里刻意不看包、只看进程。

**锁在哪里**：``_default_base() / APP_DIR_NAME / overlay-instance.lock``
（= ``app.main`` 的 ``config_dir``，主进程启动时全程持有），与 ``PET_PACK_DIR``
（角色根）无关——角色根可以被覆盖，主程序的锁目录不会。``_default_base`` 与
``APP_DIR_NAME`` 在模块顶层 import：测试据此把目录钉到临时目录（见
``tests/conftest.py`` 的 ``_isolate_main_process_lock``），与
``overlay_settings_command`` 同一手法。

**诚实边界**：配置文件目录若被重定向到跨机共享位置，pid 存活判定只对本机有意义
（``QLockFile`` 本身也只有单机语义）；本模块不做跨机推断——不假装安全，也不
假装不安全。进程创建时刻只用来识别 pid 复用（锁写入时刻早于该进程启动 ⇒ 它不
可能是当初的持有者）。

**下次启动删除（本模块的第二半职责）**：主程序活着时设置页删不掉包，而设置页只能
由主程序拉起——如果只能拒删，用户永远走不到"可删"的状态。所以主程序活着时的删除
改成**用户请求**：``request_delete`` 写
``<角色根>/<id>/.delete-requested/<版本目录名>.json``（请求时间 + pid），
``cleanup_requested`` 在**下一次主程序启动时、任何素材库或角色枚举之前**把对应目录
整个删掉。标记是"用户意图"，不是"运行时事实"——它不需要跨进程推断，也不会像运行
标记那样被别的库关闭动作改写；写失败一律如实报错（绝不谎报已安排）。

标记**必须在包目录之外**：``shutil.rmtree`` 删到一半失败时（Windows 上文件被占用
很常见）包里的内容已经少了一部分，标记若在包内可能已被那个失败的动作删掉，
"保留标记下次重试"就成了空话。放在同级隐藏目录里，删包碰不到标记，重试语义才成立。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path

# 目录口径复用 config 的既有解析（``app.main`` 的
# ``config_dir = _default_base() / APP_DIR_NAME`` 同源）。模块级导入是有意的：
# 测试要把这条解析钉到临时目录，函数内 ``from .config import ...`` 会绕开注入。
from .config import APP_DIR_NAME, _default_base

logger = logging.getLogger(__name__)

#: pid 复用判定的容差：锁文件写入与该进程启动之间夹着启动链的几十毫秒。
_PID_REUSE_SLACK_S = 1.0

#: 判据结论：没有主程序 / 主程序活着 / 判断不出（锁读不出来）。
VERDICT_NONE = "none"
VERDICT_ALIVE = "alive"
VERDICT_UNKNOWN = "unknown"

#: 「下次启动删除」标记：**放在包目录之外**（``<角色根>/<id>/.delete-requested/
#: <版本目录名>.json``）。每包一份、没有跨进程共享文件的读改写；放在包外是因为
#: ``rmtree`` 删到一半失败时包内的东西可能已经少了一半——标记在包里就可能被顺手
#: 删掉，"保留标记下次重试"就不成立了。主程序启动早期按它清理。
REQUEST_DIR = ".delete-requested"
REQUEST_SUFFIX = ".json"
REQUEST_VERSION = 1

#: 角色包的活动指针（与 ``character_packs_page._is_active`` 同义）。清理时用它做
#: 最后一道保险：标记写完之后标记的目录又被启用（手改文件等），不许在启动时删掉。
_ACTIVE_POINTER = "active.json"


# --------------------------------------------------------------------- 锁的位置
def instance_lock_path(config_dir=None) -> Path:
    """桌宠单实例门（= 主进程存活凭据）在配置目录里的路径。"""
    base = Path(config_dir) if config_dir is not None else Path(_default_base()) / APP_DIR_NAME
    from .overlay_instance_gate import LOCK_NAME
    return base / LOCK_NAME


def _holder_info(config_dir=None) -> tuple[int, str, str]:
    """锁文件里记录的 (pid, hostname, appname)；读不出/异常一律 (0, '', '')。"""
    base = Path(config_dir) if config_dir is not None else Path(_default_base()) / APP_DIR_NAME
    try:
        from .overlay_instance_gate import OverlayInstanceGate
        return OverlayInstanceGate(base).holder_info()
    except Exception:      # noqa: BLE001 - 锁读不出来由调用方按"判断不出"处理
        return 0, "", ""


# ------------------------------------------------------------------- 存活判定
def _process_alive(pid) -> bool:
    """pid 现在是否活着（查不到进程 → 假；进程在但细节读不到 → 真，保守）。"""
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
    # 刻意**不查** status()（Windows 上一次 10.5ms，实测 200 次中位数）：构造
    # Process 本身就会对不存在的 pid 抛 NoSuchProcess（0.007ms），足够了。僵尸
    # 进程（只在 POSIX 有、且已经不能读帧）在回收前被判"活着"——偏保守的方向：
    # 多拒删一次，而不是冒删掉正在播放素材的风险。
    try:
        psutil.Process(pid)
    except psutil.NoSuchProcess:
        return False
    except Exception:      # noqa: BLE001 - 权限/未知异常：按活着处理（保守）
        return True
    return True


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


def _started_after(pid: int, stamp: float) -> bool:
    """pid 对应的进程是否在 ``stamp`` 之后才创建（= 它不可能是当时的持锁进程）。

    拿不到创建时刻就返回假：无法断定是复用，就按"还活着"处理（保守方向）。
    """
    try:
        import psutil
        created = float(psutil.Process(int(pid)).create_time())
    except Exception:      # noqa: BLE001 - 缺 psutil / 权限 / 进程刚没了
        return False
    return created > float(stamp) + _PID_REUSE_SLACK_S


# ------------------------------------------------------------------- 判据本体
def _verdict(config_dir=None) -> tuple[str, int]:
    """（结论, 活着的持有者 pid）。结论见 ``VERDICT_NONE/ALIVE/UNKNOWN``。"""
    path = instance_lock_path(config_dir)
    try:
        if not path.exists():
            return VERDICT_NONE, 0   # 根本没锁文件：没有主进程（环境错误也归这里）
        written = path.stat().st_mtime
    except OSError:
        return VERDICT_UNKNOWN, 0    # 连文件状态都读不到：不猜
    pid, _host, _app = _holder_info(config_dir)
    if pid <= 0:
        return VERDICT_UNKNOWN, 0    # 文件在但读不出持有者：不猜
    if not _process_alive(pid):
        return VERDICT_NONE, 0       # 崩溃残留的陈旧锁：持有者早就没了
    if _started_after(pid, written):
        return VERDICT_NONE, 0       # pid 被复用：原持有者已退出
    return VERDICT_ALIVE, pid


def main_process_verdict(config_dir=None) -> str:
    """主程序存活结论：``VERDICT_NONE`` / ``VERDICT_ALIVE`` / ``VERDICT_UNKNOWN``。"""
    return _verdict(config_dir)[0]


def main_process_pid(config_dir=None) -> int:
    """活着的桌宠主程序 pid（0 = 没有 / 判断不出）。

    只读锁文件里的持有者信息（``QLockFile.getLockInfo``），不抢锁、不改锁。
    """
    verdict, pid = _verdict(config_dir)
    return pid if verdict == VERDICT_ALIVE else 0


def in_use_reason(pack_dir, *, config_dir=None) -> str:
    """该包为什么**不能现在就删**；返回用户能读的原因（空字符串 = 没有这层原因）。

    判据与 ``pack_dir`` 无关（参数保留给调用点表达意图）：主程序活着时它正在读
    哪一套跨进程答不准。三种结论对应三条文案——活着 → 删除安排到下次启动；
    判断不出 → 保守拒删（连安排也不做）；没有主程序 → 立即删。
    """
    if not str(pack_dir or "").strip():
        return ""
    verdict, pid = _verdict(config_dir)
    if verdict == VERDICT_ALIVE:
        return f"主程序（进程 {pid}）正在运行：删除会安排在下次启动生效。"
    if verdict == VERDICT_UNKNOWN:
        logger.debug("实例锁读不出持有者，按保守口径拒删: %s",
                     instance_lock_path(config_dir))
        return ("无法确认主程序是否在运行（实例锁读不出来）：不做猜测，"
                "先关闭桌宠主程序再删除。")
    return ""


# --------------------------------------------------------------- 角色根（安装目录）
def characters_root() -> Path:
    """角色包安装根目录（与 ``character_packs_page.characters_root`` 同一优先级）。

    优先级：``PET_PACK_DIR`` 环境变量（测试/自定义）→ 用户数据目录下的
    ``characters/``（``catalog.user_characters_dir()``）。角色根可以覆盖，
    主程序的**锁目录**不会（见模块 docstring），两者刻意分开。
    """
    override = os.environ.get("PET_PACK_DIR", "").strip()
    if override:
        return Path(override)
    from .catalog import user_characters_dir
    return user_characters_dir()


# ------------------------------------------------------- 「下次启动删除」标记
def request_dir(pack_dir) -> Path:
    """该角色放待删标记的目录：``<角色根>/<id>/.delete-requested/``。"""
    return Path(pack_dir).parent / REQUEST_DIR


def request_path(pack_dir) -> Path:
    """该版本目录的「下次启动删除」标记路径（**在包目录之外**）。

    ``characters_root()/<id>/.delete-requested/<版本目录名>.json``——每包一份、与
    被删目录同级而非其内。**这个位置是必须的**：``shutil.rmtree`` 删到一半失败时
    （Windows 上某个文件被占用很常见）目录里的东西已经少了一部分，标记若在包内，
    它可能正好已经被删掉，"保留标记供下次重试"就成了空话。放到同级的隐藏目录后，
    删包的动作碰不到标记，重试语义天然成立。
    """
    pack = Path(pack_dir)
    return pack.parent / REQUEST_DIR / f"{pack.name}{REQUEST_SUFFIX}"


def is_delete_requested(pack_dir) -> bool:
    """这套素材是否已被用户安排删除（下次启动生效）。"""
    try:
        return request_path(pack_dir).is_file()
    except OSError:
        return False


def request_delete(pack_dir) -> None:
    """写「下次启动删除」标记（原子写；写不进去就抛 ``OSError``）。

    绝不吞异常：调用方必须能把"没安排成功"如实告诉用户（谎报比拒删更糟）。
    每包一份文件，没有跨进程共享内容的读改写，所以不需要锁；标记在包外，所以
    包目录只读/被占用也不影响"安排"这一步。
    """
    path = request_path(pack_dir)
    doc = {"version": REQUEST_VERSION, "folder": Path(pack_dir).name,
           "requested_at": time.time(), "pid": os.getpid(), "app": "dsh-pet"}
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def cancel_delete(pack_dir) -> bool:
    """撤销「下次启动删除」（幂等）。返回是否真的撤掉了一个已有请求。"""
    path = request_path(pack_dir)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("撤销安排删除失败: %s (%s)", pack_dir, exc)
        return False
    _prune_request_dir(path.parent)
    return True


def _prune_request_dir(marker_dir: Path) -> None:
    """标记目录空掉就删掉它（别在角色目录里留一个空壳隐藏目录）。"""
    try:
        marker_dir.rmdir()
    except OSError:
        pass          # 还有别的待删包 / 已经被别人删掉：都不是问题


def _is_active_folder(folder: Path) -> bool:
    """该版本目录是否是所在角色的活动包（坏指针一律 False）。"""
    try:
        doc = json.loads((folder.parent / _ACTIVE_POINTER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("use") == folder.name


def cleanup_requested(root=None) -> list[str]:
    """主程序启动早期调用：删掉上次安排的包，返回被删目录（``<id>/<版本>``）。

    只在素材库/角色枚举**之前**跑一次（接线点见 ``pet/app.py::main``）。**目标由
    标记的路径反推**（``<角色根>/<id>/.delete-requested/<版本>.json`` →
    ``<角色根>/<id>/<版本>``），标记文件里的字段只作诊断，不参与决定删哪个目录。

    失败语义只有三条，都是为了"下次还能重试"：

    - ``rmtree`` 抛错（含删到一半失败）→ **保留标记** + 一条 warning，下次启动再来；
      标记在包外，删包的动作碰不到它，所以这条真的成立；
    - 标记目录在标记之后又被设成了活动包（手改文件等）→ 跳过删除并保留标记：
      启动时删掉正在用的那套，比多留一个包糟得多；
    - 包已经不在了（外部删除/上次删完没来得及清标记）→ 清掉孤儿标记。
    """
    base = Path(root) if root is not None else characters_root()
    removed: list[str] = []
    orphans = 0
    try:
        markers = sorted(base.glob(f"*/{REQUEST_DIR}/*{REQUEST_SUFFIX}"))
    except OSError:
        logger.warning("枚举待删角色包失败（保留全部标记）: %s", base, exc_info=True)
        return removed
    for marker in markers:
        try:
            rel = marker.relative_to(base)
        except ValueError:
            continue                      # 越界（符号链接等）：不碰
        if len(rel.parts) != 3 or rel.parts[1] != REQUEST_DIR:
            continue                      # 只认 <角色根>/<id>/<标记目录>/<版本>.json
        cid = rel.parts[0]
        version = rel.parts[2][: -len(REQUEST_SUFFIX)]
        if not cid or not version or version in (".", ".."):
            continue
        folder = base / cid / version
        if not folder.is_dir():
            # 包已不在：把孤儿标记清掉，别让它一直占着位置
            if _drop_marker(marker):
                orphans += 1
            continue
        if _is_active_folder(folder):
            logger.warning("已安排删除的包又是当前启用包：跳过清理并保留标记 %s", folder)
            continue
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            logger.warning("清理已安排删除的角色包失败（保留标记，下次启动重试）: %s (%s)",
                           folder, exc)
            continue
        _drop_marker(marker)
        removed.append(f"{cid}/{version}")
    if orphans:
        logger.info("已清理 %d 个失效的待删标记（包已不存在）", orphans)
    return removed


def _drop_marker(marker: Path) -> bool:
    """删掉一个标记文件（连带空掉的标记目录）；失败只记日志。"""
    try:
        marker.unlink()
    except OSError as exc:
        logger.warning("删除待删标记失败（保持原样，下次再试）: %s (%s)", marker, exc)
        return False
    _prune_request_dir(marker.parent)
    return True
