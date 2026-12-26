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

**结论**：跨进程能可靠回答的只有"桌宠主程序还活着吗"，而它**不可靠到能决定删除**
（主程序允许在实例锁没真正持有时启动，设置进程就会把"锁文件缺失"当"没人用"）。
所以删除不再依赖任何运行时判定：

- **所有**合法且非活动的删除都写成"下次启动生效"的待删请求（见下），当场绝不
  ``rmtree``；实例锁只剩诊断/提示用途（``in_use_reason``），不参与删除安全；
- 唯一的 ``rmtree`` 路径是**主程序启动时的清理**（那时它自己就是唯一进程）。

用户目标"绝不误删运行中的素材"优先于"点完立刻消失"，所以这里刻意不赌锁。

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

**下次启动删除（本模块的第二半职责）**：删除一律是**用户请求 + 启动清理**：

- ``request_delete`` 写 ``<角色根>/<id>/.delete-requested/<版本目录名>.json``
  （请求时间 + pid），幂等；``cancel_delete`` 撤回（并回收空掉的标记目录）；
- ``cleanup_requested`` 在**下一次主程序启动时、任何素材库或角色枚举之前**把它们
  删掉——那是进程生命周期里唯一"没有别人在用素材"的时刻；
- ``list_requested`` 给设置页用：待删列表**独立于** ``installed_packs``，
  所以部分删除后只剩残包（没有 ``character.json``）也还能看见并取消。

标记是"用户意图"，不是"运行时事实"——不需要跨进程推断，也不会像运行标记那样被
别的库关闭动作改写；写失败一律如实报错（绝不谎报已安排）。

标记**必须在包目录之外**：``shutil.rmtree`` 删到一半失败时（Windows 上文件被占用
很常见）包里的内容已经少了一部分，标记若在包内可能已被那个失败的动作删掉，
"保留标记下次重试"就成了空话。放在同级隐藏目录里，删包碰不到标记，重试语义才成立。
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

# 目录口径复用 config 的既有解析（``app.main`` 的
# ``config_dir = _default_base() / APP_DIR_NAME`` 同源）。模块级导入是有意的：
# 测试要把这条解析钉到临时目录，函数内 ``from .config import ...`` 会绕开注入。
from . import platform_facts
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
#: 最后一道保险：标记写完之后标记的目录又被启用（手改文件等），不许在启动时删掉；
#: 指针**读不懂**时按"未知"处理并跳过（见 :func:`active_state`）。
_ACTIVE_POINTER = "active.json"

#: 旧版（未发布）把待删标记写在**包内**用的文件名：只用来识别并请人手动处理，
#: 不参与任何自动删除——包里出现它说明有人手改过，不许猜。
LEGACY_MARKER_NAME = ".delete-requested.json"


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
    if not platform_facts.is_windows():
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
    """给用户看的**诊断提示**：主程序是不是正在跑、锁读不读得出来。

    它**不参与删除安全**：删除一律走"下次启动生效"的包外标记，锁只影响这句提示
    文案。三种结论——活着 → 说明删除会安排在下次启动；读不出 → 说明只影响诊断；
    没有主程序 → 没有可说的（空字符串）。
    """
    if not str(pack_dir or "").strip():
        return ""
    verdict, pid = _verdict(config_dir)
    if verdict == VERDICT_ALIVE:
        return f"主程序（进程 {pid}）正在运行：删除会在下次启动生效。"
    if verdict == VERDICT_UNKNOWN:
        return "实例锁读不出来（只影响这句提示，不影响删除）：删除会在下次启动生效。"
    return ""


# --------------------------------------------------------------- 角色根（安装目录）
#: 安装根落在哪里（设置页据此如实写"装到哪"，而不是一律说"用户数据目录"）。
ROOT_SOURCE_ENV = "env"
ROOT_SOURCE_PROGRAM = "program"
ROOT_SOURCE_FALLBACK = "fallback"

#: 角色根目录名（与 ``catalog.external_character_dirs`` 的 ``<基>/characters`` 同形）。
CHARS_DIRNAME = "characters"

#: 探测写入用的临时文件名前缀（名里带 pid + 自增序号，见 ``_writable_dir``）。
_PROBE_PREFIX = ".write-probe-"
_PROBE_ATTEMPTS = 3
_PROBE_SEQ = itertools.count()

#: 本进程的根判定缓存：``(覆盖值, 是否冻结, 程序目录) -> (根, 来源)``。
#:
#: **缓存是契约的一部分**，不是省开销的小聪明：判定若在运行中漂移（先写程序目录、
#: 后写用户目录），同一个角色就会分裂到两个根，清点/删除/发现各看一边。所以一个
#: 进程只判一次；键里带着判定用到的全部输入，换了环境自然重判（测试据此隔离）。
_ROOT_CACHE: dict[tuple, tuple[Path, str]] = {}
_ROOT_CACHE_MAX = 16


def _root_key() -> tuple:
    """判定缓存键：只读**便宜**的输入（不做 ``resolve()``，那是 syscall）。

    键必须覆盖判定的全部输入，否则缓存会答旧答案；但键的读取本身要在稳态路径上
    尽量便宜——冻结态读 ``sys.executable`` 原串（同串必然解析到同一目录），开发态
    读 ``os.getcwd()``（一次 syscall，比 ``resolve()`` 的两三次便宜）。
    """
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        place = str(getattr(sys, "executable", "") or "")
    else:
        try:
            place = os.getcwd()
        except OSError:
            place = ""
    return (os.environ.get("PET_PACK_DIR", "").strip(), frozen, place)


def _program_dir() -> Path | None:
    """程序所在目录：冻结态 = exe 所在目录，开发态 = 当前工作目录。

    解析不了（cwd 被删、exe 路径不可解析）返回 ``None``，由调用方回落。
    """
    if getattr(sys, "frozen", False):
        try:
            return Path(sys.executable).resolve().parent
        except (OSError, RuntimeError, ValueError):
            return None
    try:
        return Path.cwd()
    except (OSError, RuntimeError):
        return None


def _open_exclusive(path: Path):
    """OS 边界：独占创建探针文件（撞名抛 ``FileExistsError``，无权限抛 ``OSError``）。

    单独成函数是为了让测试能在**这一个操作系统边界**上注入 ``PermissionError``
    （"目录能建、文件写不进去"这种 ACL 形态在自动测试里造不出来）。
    """
    return open(path, "xb")


def _writable_dir(path: Path) -> bool:
    """**真的**能在 ``path`` 建目录并写文件吗？（不可写 → 调用方回落）

    为什么不用 ``os.access``：Windows 上它只看文件的只读属性，对 ``Program Files``
    这类 ACL 保护目录会谎报可写，等用户下了几个 GB 才在解包时炸。所以这里真建一次
    目录、真写一个临时文件再删掉——失败就是失败，当场换根。

    **为什么不用 ``tempfile.mkstemp``**（本机实测踩过）：``mkstemp`` 撞
    ``PermissionError`` 时会 ``continue`` 重试（它把 Windows 的"目录已存在"和
    "没权限"混在一起，用同样会谎报的 ``os.access(W_OK)`` 判），而 Windows 的
    ``os.TMP_MAX`` 是 2**31-1——在 ACL 拒绝写入的目录上它会**一直转**，桌宠启动
    就卡死在那里。这里只重试"文件名撞车"这一种，且有上限。

    探针名带 pid + 自增序号：主程序与设置进程同时启动时各写各的，谁都不会把对方
    的探针当成"写不进去"。
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    for _ in range(_PROBE_ATTEMPTS):
        probe = path / f"{_PROBE_PREFIX}{os.getpid()}-{next(_PROBE_SEQ)}"
        try:
            _open_exclusive(probe).close()
        except FileExistsError:
            continue      # 罕见：pid 复用撞上上次崩溃残留的同名探针，换个名再来
        except OSError:
            return False
        try:
            os.unlink(probe)
        except OSError:
            logging.getLogger(__name__).debug("写入探测文件删不掉（不影响判定）: %s", probe)
        return True
    return False


def _resolve_root() -> tuple[Path, str]:
    """判定安装根（每进程一次，见 ``_ROOT_CACHE``）。"""
    key = _root_key()
    cached = _ROOT_CACHE.get(key)
    if cached is not None:
        return cached

    override = key[0]
    if override:
        result = (Path(override), ROOT_SOURCE_ENV)
    else:
        program = _program_dir()
        candidate = None if program is None else program / CHARS_DIRNAME
        if candidate is not None and _writable_dir(candidate):
            result = (candidate, ROOT_SOURCE_PROGRAM)
        else:
            from .catalog import user_characters_dir
            logging.getLogger(__name__).info(
                "程序目录写不进去，角色包改装用户数据目录: %s", candidate)
            result = (user_characters_dir(), ROOT_SOURCE_FALLBACK)

    if len(_ROOT_CACHE) >= _ROOT_CACHE_MAX:
        _ROOT_CACHE.clear()      # 键里带路径，测试进程会累积；有界即可
    _ROOT_CACHE[key] = result
    return result


def characters_root() -> Path:
    """角色包安装根目录（与 ``character_packs_page.characters_root`` 同一个实现）。

    优先级：

    1. ``PET_PACK_DIR`` 环境变量（测试/自定义；**不探测**，覆盖说了算）；
    2. 程序所在目录下的 ``characters/``——冻结态 ``<exe 目录>``、开发态 ``<cwd>``，
       与 ``catalog.external_character_dirs`` 的第一项同一个算法，装好即被发现；
    3. 上面那个目录**真写不进去**（受保护/只读/位置被占）时回落用户数据目录
       （``catalog.user_characters_dir()``）。

    为什么首选程序目录：用户把桌宠装在 D 盘，素材却默默堆进 C 盘用户目录，
    既看不见也不好自己搬。为什么保留回落：装在 ``Program Files`` 下时非管理员
    确实写不进去——那时宁可落回用户目录，也不要"装到一半失败"。

    角色根可以覆盖，主程序的**锁目录**不会（见模块 docstring），两者刻意分开。
    """
    return _resolve_root()[0]


def characters_root_source() -> str:
    """安装根的来源（``env`` / ``program`` / ``fallback``）——只给文案用。"""
    return _resolve_root()[1]


def reset_characters_root_cache() -> None:
    """丢掉本进程的根判定（测试用它模拟"另一个进程/另一台机器"）。

    产品路径不需要调用：一个进程只该有一次判定（见 ``_ROOT_CACHE``）。
    """
    _ROOT_CACHE.clear()


def install_roots() -> list[Path]:
    """枚举**所有可能放着角色包的根**：写入根在前，其后是发现链里的其它根。

    为什么需要多根而不是一个：写入根从「用户数据目录」改成「程序所在目录」以后，
    **老用户那套装在用户数据目录里的包仍要被列出、被删除**——否则升级一次就等于
    素材在设置页里凭空消失（运行时靠发现链还看得见，界面却空了，用户只会以为坏了）。

    排序纪律：``[写入根] + catalog.external_character_dirs()``，按 ``resolve()`` 后的
    真实路径去重（junction/短路径/大小写只算一次）；解析不了的原样保留，由各自
    使用方去判"不可用"。

    覆盖即隔离：``PET_PACK_DIR`` 设了的时候**只返回那一个根**——它本来就是
    "测试/自定义，覆盖说了算"，这时候再去扫真实用户目录会把开发机上的素材卷进
    测试（去重是按真实路径的，测试临时目录挡不住这一条）。
    """
    if os.environ.get("PET_PACK_DIR", "").strip():
        return [characters_root()]
    from .catalog import external_character_dirs

    out: list[Path] = []
    seen: set[str] = set()
    for candidate in [characters_root(), *external_character_dirs()]:
        try:
            key = str(Path(candidate).resolve())
        except (OSError, RuntimeError, ValueError):
            key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        out.append(Path(candidate))
    return out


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

    **幂等**：已经有标记就直接返回，不重写（``requested_at`` 保持第一次的时间，
    用户连点几下删除也不会有多个请求或时间漂移）。
    """
    path = request_path(pack_dir)
    if is_delete_requested(pack_dir):
        return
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


#: 活动包指针的三态：不存在 / 明确指向别处 / 存在但读不懂。
#: 「读不懂」**绝不能**当"不活动"——那等于让损坏的指针把正在用的包送进删除流程。
ACTIVE_NO = "no"
ACTIVE_YES = "yes"
ACTIVE_UNKNOWN = "unknown"


def active_state(folder) -> str:
    """该版本目录在它所在角色里的活动状态（``ACTIVE_NO/YES/UNKNOWN``）。

    三态而不是布尔：``active.json`` 不存在 → 明确不活动；存在且 ``use`` 指向本
    目录 → 活动；指向别的目录 → 不活动；**存在但读不出/不是 dict/``use`` 不是
    字符串 → 未知**。未知的语义是"别动它"（删除、清理都要退让）。
    """
    folder = Path(folder)
    pointer = folder.parent / _ACTIVE_POINTER
    try:
        if not pointer.exists():
            return ACTIVE_NO
        text = pointer.read_text(encoding="utf-8")
    except OSError:
        return ACTIVE_UNKNOWN
    try:
        doc = json.loads(text)
    except ValueError:
        return ACTIVE_UNKNOWN
    if not isinstance(doc, dict):
        return ACTIVE_UNKNOWN
    use = doc.get("use")
    # 与 catalog.character_pack_active 同一条合法性口径：`use` 必须是单段名字
    # （带分隔符/上跳的"指针"是坏指针，不能让这种值把某一套判成"明确不活动"）。
    if (not isinstance(use, str) or not use or use in (".", "..")
            or any(ch in use for ch in ("/", "\\"))):
        return ACTIVE_UNKNOWN
    return ACTIVE_YES if use == folder.name else ACTIVE_NO


def legacy_marker_path(pack_dir) -> Path:
    """旧版（未发布）放在**包内**的待删标记路径：只用来识别 + 提示，不参与删除。"""
    return Path(pack_dir) / LEGACY_MARKER_NAME


def has_legacy_marker(pack_dir) -> bool:
    """包里是否残留旧版包内标记（这种包要先让人手动处理，别自动当成待删）。"""
    try:
        return legacy_marker_path(pack_dir).exists()
    except OSError:
        return False


def _resolve_inside(path: Path, base: Path) -> Path | None:
    """``path`` 解析成真实路径后必须仍在 ``base`` 之内；否则/解析不了 → None。"""
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        real.relative_to(base)
    except ValueError:
        return None
    return real


def _lexists(path: Path) -> bool:
    """路径本身在不在（含悬空 junction/软链），与"能不能解析成真实路径"分开判。

    这个区分是必要的：**真不存在**才算孤儿（可以清标记）；**在但解析不了**
    （悬空链接、越界的 junction）一律保留标记——那不是"包已删掉"，是"有人动过
    文件系统"，不许当成可以顺手清掉的垃圾。
    """
    try:
        return os.path.lexists(path)
    except OSError:
        return False


def cleanup_requested(root=None) -> list[str]:
    """主程序启动早期调用：删掉上次安排的包，返回被删目录（``<id>/<版本>``）。

    只在素材库/角色枚举**之前**跑一次（接线点见 ``pet/app.py::main``）。**目标由
    标记的路径反推**（``<角色根>/<id>/.delete-requested/<版本>.json`` →
    ``<角色根>/<id>/<版本>``），标记文件里的字段只作诊断，不参与决定删哪个目录。

    **边界用解析后的真实路径判**（终审 Astra）：角色根、标记、目标都先
    ``resolve(strict=True)``，要求解析后仍在解析后的根之内，且目标恰好是
    ``<根>/<id>/<版本>`` 两层。这样 `<id>` 或 `<版本>` 被换成 junction/软链指到
    根外时，删的是"根外的东西"这件事根本不会发生——遇到这种形态一律**拒绝并保留
    标记**（也不当孤儿清掉：那会把"有人动过手脚"当成"包已不存在"）。

    失败语义只有四条，全都是"下次还能重试"：

    - ``rmtree`` 抛错（含删到一半失败）→ **保留标记** + warning，下次启动再来；
      标记在包外，删包的动作碰不到它；
    - 标记之后这套又被设成了活动包，或活动指针读不懂 → 跳过删除并保留标记；
    - 目标/标记解析不了或越界 → 跳过并保留标记（不动根外任何东西）；
    - 包已经不在了（明确解析不到、且不是坏链接）→ 清掉孤儿标记。

    ``root`` 给了就只清那一个根（测试与显式调用）；没给就**逐个**清
    :func:`install_roots` 里的每个根——写入根换到程序目录以后，老用户留在用户
    数据目录里的待删标记否则永远不会被清（设置页能安排、启动时没人管，标记成了
    黑洞）。每个根各自跑同一套边界检查，**没有跨根的目标推导**：删的永远是
    "某个根内部的 ``<id>/<版本>``"。
    """
    if root is not None:
        return _cleanup_root(Path(root))
    removed: list[str] = []
    for candidate in install_roots():
        removed.extend(_cleanup_root(candidate))
    return removed


def _cleanup_root(base_raw: Path) -> list[str]:
    """在**一个**根里执行待删清理（``cleanup_requested`` 的实体）。"""
    removed: list[str] = []
    orphans = 0
    # 根**根本不存在**是最常见的情况（发现链里带着"旧变体目录""用户数据目录"这类
    # 候选，绝大多数机器上它们从未被创建过）：没有目录就没有标记可清，静默跳过。
    # 只有"路径在、但解析不出来"才是真异常，那种仍要留一条 warning。
    if not _lexists(base_raw):
        return removed
    try:
        base = base_raw.resolve(strict=True)
    except (OSError, RuntimeError):
        logger.warning("角色根解析失败，跳过待删清理（保留全部标记）: %s", base_raw)
        return removed
    try:
        markers = sorted(base.glob(f"*/{REQUEST_DIR}/*{REQUEST_SUFFIX}"))
    except OSError:
        logger.warning("枚举待删角色包失败（保留全部标记）: %s", base, exc_info=True)
        return removed
    for marker in markers:
        # 标记自身必须在根内：标记目录被换成指向根外的 junction/软链时，解析会落
        # 到根外 —— 这种标记不认、更不删（否则等于替别人的目录做删除）。
        real_marker = _resolve_inside(marker, base)
        if real_marker is None:
            logger.warning("待删标记解析不到角色根内，保留不动: %s", marker)
            continue
        rel = real_marker.relative_to(base)
        if len(rel.parts) != 3 or rel.parts[1] != REQUEST_DIR:
            continue                      # 只认 <角色根>/<id>/<标记目录>/<版本>.json
        cid = rel.parts[0]
        version = rel.parts[2][: -len(REQUEST_SUFFIX)]
        if not cid or not version or version in (".", ".."):
            continue
        id_dir = _resolve_inside(base / cid, base)
        if id_dir is None:
            logger.warning("角色目录解析不到角色根内，保留标记不动: %s", base / cid)
            continue
        target_raw = id_dir / version
        if not _lexists(target_raw):
            # 路径本身都不存在（不是悬空链接）：孤儿标记，清掉它别一直占位置
            if _drop_marker(real_marker):
                orphans += 1
            continue
        target = _resolve_inside(target_raw, base)
        if target is None:
            logger.warning("待删目标解析不到角色根内（junction/软链越界？），保留标记: %s",
                           target_raw)
            continue
        if target.parent != id_dir or target.name != version:
            logger.warning("待删目标不是 <角色根>/<id>/<版本> 的实体目录，保留标记: %s",
                           target_raw)
            continue
        state = active_state(target)
        if state == ACTIVE_YES:
            logger.warning("已安排删除的包又是当前启用包：跳过清理并保留标记 %s", target)
            continue
        if state == ACTIVE_UNKNOWN:
            logger.warning("活动指针读不懂，不确定这套是否在用：跳过清理并保留标记 %s",
                           target)
            continue
        try:
            shutil.rmtree(target)
        except OSError as exc:
            logger.warning("清理已安排删除的角色包失败（保留标记，下次启动重试）: %s (%s)",
                           target, exc)
            continue
        _drop_marker(real_marker)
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


def list_requested(root=None) -> list[dict]:
    """所有待删标记（含**残包**：只剩残留目录、已经没有可用索引的那种）。

    设置页要能看见"已安排删除"并给出取消入口，而残包在 ``installed_packs`` 里
    根本不存在（没有 ``character.json``）——所以待删列表必须独立枚举标记，不能
    只靠已安装卡片。返回项按 ``<id>/<版本>`` 排序：

    ``{"id", "folder", "path", "requested_at", "pid", "pack_exists"}``

    ``root`` 给了就只列那一个根；没给就列 :func:`install_roots` 里的每个根——
    与 :func:`cleanup_requested` 同一个根集合，否则"能安排但列表里看不见"或
    反过来（列表里有、启动时没人清）。
    """
    if root is not None:
        return _list_requested_in(Path(root))
    out: list[dict] = []
    for candidate in install_roots():
        out.extend(_list_requested_in(candidate))
    out.sort(key=lambda row: (row["id"], row["folder"]))
    return out


def _list_requested_in(base_raw: Path) -> list[dict]:
    out: list[dict] = []
    try:
        markers = sorted(base_raw.glob(f"*/{REQUEST_DIR}/*{REQUEST_SUFFIX}"))
    except OSError:
        return out
    for marker in markers:
        try:
            rel = marker.relative_to(base_raw)
        except ValueError:
            continue
        if len(rel.parts) != 3 or rel.parts[1] != REQUEST_DIR:
            continue
        cid = rel.parts[0]
        version = rel.parts[2][: -len(REQUEST_SUFFIX)]
        if not cid or not version or version in (".", ".."):
            continue
        requested_at = 0.0
        pid = 0
        try:
            doc = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, dict):
            try:
                requested_at = float(doc.get("requested_at") or 0.0)
            except (TypeError, ValueError):
                requested_at = 0.0
            try:
                pid = int(doc.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
        pack = base_raw / cid / version
        out.append({"id": cid, "folder": version, "path": pack,
                    "requested_at": requested_at, "pid": pid,
                    "pack_exists": pack.is_dir()})
    out.sort(key=lambda row: (row["id"], row["folder"]))
    return out
