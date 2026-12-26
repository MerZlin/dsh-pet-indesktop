# -*- coding: utf-8 -*-
"""D4：桌宠进程单实例门（PHASE4_DESIGN §4 / §5 4.2c）。

问题（评审 GLM 发现）：overlay 拓扑裸退役 slot 锁后，「双击桌面宠物」的二次
启动语义没了——两个 overlay 进程各自恢复全部 sprite、位置回写互踩。本模块用
QLockFile（与 ``pet/__main__.py`` 的 ``settings.lock``、frameseq 的
``.converting.lock`` 同一套语义）做进程级互斥：第二个实例在**任何配置目录副作用
之前**（不抢 slot-1、不落种 config-slot-N.json）拒绝启动。

作用域（T4 Phase A 扩到两个拓扑）：**不再按拓扑分流**——默认 overlay 拓扑与
捕获模式的 legacy 单窗拓扑都抢同一把门。捕获模式下的桌宠也是完整实例（建
PetWindow、恢复位置、落盘配置），双开同样互踩，且第二条启动在用户看来就是"又
起了一只完整桌宠"，与「重启时多只桌宠先收拢为主宠物」的单窗口径直接冲突。锁名
仍叫 ``overlay-instance.lock``（历史名，跨版本稳定，改名只会留下孤儿锁文件），
语义已是"桌宠进程单实例门"。拓扑判定入口仍是 ``overlay_shell.is_overlay_topology``，
本模块不再消费它（见 ``tests/test_overlay_instance_gate.py`` 的双拓扑用例）。

**崩溃残留（stale lock）与接管（issue #411，2026-10-31）**。旧口径是「完全交给
QLockFile 既有判定，不自己猜」。issue #411（强杀后 ``overlay-instance.lock`` 残留，
之后每次启动都静默退出、需手动删锁）实测出三个缺口，本模块按「证据 → 接管」补齐：

1. **pid 被复用**：残锁里的 pid 已被系统分给另一个**活着的同名进程**。Qt 只看
   「pid 活着 + 锁还新鲜」，于是要拒到锁龄 30 秒才自愈（本机实测 30.11 s），这段
   时间双击就是"无反应"。判据改用 ``pack_runtime`` 的**唯一真源**：pid 已死，或
   那个进程在锁写入之后才创建（⇒ 它不可能是当初的持有者）就是残锁。为什么不自己
   再判一遍：那边的 ``in_use_reason`` 已经在给用户算"主程序是否在跑"，两个判据
   并存必然出现「诊断说没人在跑、启动门却拒绝启动」的自相矛盾。
2. **残锁删不掉**：Windows 上带 ``FILE_ATTRIBUTE_READONLY`` 的残锁让 Qt 的陈旧
   清理（``QFile::remove``）永远失败，于是**永久拒绝启动**——这才是 #411 里"必须
   手动删锁才能恢复"的机制。接管时清掉只读位再删；仍删不掉就如实记下失败原因。
3. **拒绝没有可诊断的落盘证据**：门跑在 ``_setup_logging`` **之前**，打包产物是
   pythonw 的 GUI 进程（stderr 不存在、``logging`` 没人收），"双击没反应、无日志"
   由此而来。所以接管/拒绝/放弃都要在 ``<config_dir>/pet-overlay-gate.log`` 留下
   一行带证据的记录：谁在拒绝、记录里的持有者是谁、判据结论、锁龄、接管结论、
   失败原因，以及该手动删哪个文件。

接管的安全边界（每一条都是"绝不抢活着的持有者"）：

- **只在 Windows 上接管**。QLockFile 在两平台的锁语义不同：POSIX 是
  ``O_CREAT|O_EXCL`` 的「文件存在即锁」，进程不持有任何句柄——删掉活持有者的锁
  文件不会被内核挡住，判据一旦判断错就直接变成双实例；Windows 的锁是独占句柄，
  删一个活锁必然 ``WinError 32`` 失败。所以替 Qt 删锁这件事只在**有内核兜底**的
  平台上做，POSIX 保持 Qt 原语义（只补诊断留痕，不改判定）。
- 只有判据 ``none``（持有者已被证明不在）才动手；``alive`` / ``unknown`` 一律拒绝
  且**不动锁文件**。
- 诊断与删除之间锁内容必须一字不差——期间有人重新抢到锁（内容变了）就放手。
- 删除由 ``<lock>.recover`` 串行化：两个进程同时判定残锁时只有一个动手（与 Qt
  内部清陈旧锁的 ``.rmlock`` 同一手法）。
- 只读位在**第一次删除失败之后**才清：绝不对一把可能活着的锁动元数据。
- 活持有者即使锁龄很老也不抢：``test_live_holder_lock_is_never_taken_over_even_when_old``
  是反向护栏——即使判据被时钟/时间戳异常骗成 ``none``，Windows 的独占句柄也会让
  删除失败，结果仍是"拒绝 + 留痕"，不会出现两个实例。

**边界**：实例锁状态只用于"要不要接管这把锁"和诊断文案，**绝不是任何删除凭据**
——角色包删除只认包外标记 + "下次启动清理"（见 ``pack_runtime`` 模块 docstring）。

锁文件根本不存在（配置目录不可写之类的环境错误）→ 放行启动并留痕，口径同
``services/settings_process.py::_settings_process_running`` 的「拿不到锁但锁文件不存在 = 环境错误」
——坏环境下桌宠必须还能起来，宁可少一层保护。

留痕：接管/拒绝/放行都写一行 logging（开发运行可见 stderr），并追加到
``<config_dir>/pet-overlay-gate.log``。打包产物是 pythonw 无控制台的 GUI 进程，
stderr 不存在，「双击了但没反应」必须留有落盘证据；该文件名落在既有
``pet-*.log*`` 清理命名空间内，随 ``_cleanup_old_pet_logs`` 的 7 天保留策略回收。
"""
from __future__ import annotations

import logging
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QLockFile
from . import platform_facts

logger = logging.getLogger(__name__)

# 锁文件名：进程级唯一，落在 config 目录（与 settings.lock 平级）。名字里的
# "overlay" 是历史（门最早只在 overlay 拓扑生效），语义已是"桌宠进程单实例"。
LOCK_NAME = "overlay-instance.lock"
# 留痕文件：pet-* 命名空间内，随既有 7 天日志清理回收。
TRACE_NAME = "pet-overlay-gate.log"
# QLockFile 的陈旧判定窗口（与 settings.lock 同值；判定还叠加持有者存活/复用判据）。
STALE_LOCK_MS = 30_000
# 接管残锁时的串行化门后缀（见模块 docstring 的安全边界第 4 条）。
RECOVER_SUFFIX = ".recover"

# 抢门失败（= 已有桌宠实例在运行）时的退出码：0 = 静默退出，对齐
# pet/__main__.py 的 settings.lock 惯例（「已有设置进程持有 settings.lock，
# 本次退出」→ return 0）。双击桌面宠物场景下第二实例不该让外壳/父进程把它当
# 启动失败报错；留痕由日志与 pet-overlay-gate.log 承担。
DUPLICATE_EXIT_CODE = 0

#: ``pack_runtime`` 存活判据里"没有主程序"那一档：残锁（持有者已被证明不在）。
_VERDICT_GONE = "none"

#: 拒绝时写给用户看的唯一动作（留痕里带路径，不用猜是哪个文件）。
_RECOVERY_HINT = "确认没有桌宠在运行后手动删除 {lock} 再启动"


def acquire_overlay_instance_gate(config_dir: Path | str) -> "OverlayInstanceGate":
    """启动链入口（``app.main``）：无条件建门（两个拓扑都抢，见模块 docstring）。

    返回门对象：``gate.acquired`` 为假即「已有实例在运行」，调用方留痕后按
    ``DUPLICATE_EXIT_CODE`` 退出；为真则须在退出路径（正常退出 / 会话结束）
    调 ``gate.release()``。
    """
    gate = OverlayInstanceGate(config_dir)
    gate.acquire()
    return gate


def _trace(config_dir: Path | str, message: str) -> None:
    """把一行事件追加到留痕文件；任何失败都静默（留痕绝不拖垮启动/拒绝路径）。"""
    try:
        path = Path(config_dir) / TRACE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {message}\n")
    except OSError:
        logger.debug("桌宠单实例进程门留痕失败: %s", message, exc_info=True)


def _lock_age(path: Path) -> float | None:
    """锁文件年龄（秒）；读不到返回 None（不猜）。"""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def _read_bytes(path: Path) -> bytes | None:
    """锁文件内容快照；读不到返回 None（读不出与「内容为空」是两件事）。"""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _holder_verdict(config_dir: Path | str) -> tuple[str, str]:
    """实例锁的存活结论：(verdict, note)。

    唯一真源是 ``pack_runtime.main_process_verdict``——同一个问题（"还有没有主程序
    在跑"）不能有两个判据，否则会出现「诊断说没人在跑、门却拒绝启动」（见模块
    docstring 缺口 1）。判据自身炸了按 ``unknown`` 处理：判不出就不许接管。

    冷路径才导入：正常启动（抢到锁）完全不碰 ``pack_runtime``。
    """
    try:
        from . import pack_runtime

        return str(pack_runtime.main_process_verdict(config_dir)), ""
    except Exception as exc:      # noqa: BLE001 - 判据故障 → 按"判断不出"处理
        return "unknown", type(exc).__name__


@dataclass(frozen=True)
class _LockEvidence:
    """拒绝/接管前的一次性证据快照（诊断行就是它的文字形式）。"""

    pid: int
    hostname: str
    appname: str
    age_s: float | None
    verdict: str
    note: str
    snapshot: bytes | None
    lock: Path

    def summary(self) -> str:
        age = "?" if self.age_s is None else f"{self.age_s:.1f}"
        verdict = f"{self.verdict}({self.note})" if self.note else self.verdict
        return (f"verdict={verdict} holder={self.pid} "
                f"holder_host={self.hostname or '-'} holder_app={self.appname or '-'} "
                f"age={age}s")


class OverlayInstanceGate:
    """桌宠单实例进程门（QLockFile 语义，跨进程独占；两个拓扑共用）。

    生命周期：``acquire()`` → 进程存活期间持有 → ``release()``（幂等）。
    未持有时 ``release()`` 是 no-op——绝不动别人的锁文件。
    """

    def __init__(self, config_dir: Path | str, *, lock_name: str = LOCK_NAME,
                 stale_lock_ms: int = STALE_LOCK_MS) -> None:
        self.config_dir = Path(config_dir)
        self.path = self.config_dir / lock_name
        self.stale_lock_ms = int(stale_lock_ms)
        self._lock = QLockFile(str(self.path))
        self._lock.setStaleLockTime(self.stale_lock_ms)
        self._held = False
        self._acquired = False

    # ------------------------------------------------------------ 状态
    @property
    def held(self) -> bool:
        """是否真正持有锁（决定 release 是否有事可做）。"""
        return self._held

    @property
    def acquired(self) -> bool:
        """True = 允许本进程继续启动（抢到门，或环境错误下放行）。"""
        return self._acquired

    def holder_pid(self) -> int:
        """锁文件记录的持有者 pid（0 = 读不到）。"""
        return self.holder_info()[0]

    def holder_info(self) -> tuple[int, str, str]:
        """锁文件记录的 (pid, hostname, appname)；异常一律归一为 (0, '', '')。"""
        try:
            pid, hostname, appname = self._lock.getLockInfo()
            return int(pid or 0), str(hostname or ""), str(appname or "")
        except Exception:
            return 0, "", ""

    # ------------------------------------------------------------ 诊断证据
    def _try_lock_once(self) -> bool:
        """非阻塞抢一次锁；异常也要留痕（绝不静默吞掉）。"""
        try:
            return bool(self._lock.tryLock(0))
        except Exception as exc:      # noqa: BLE001 - 异常必须落盘，不许无声失败
            logger.exception("桌宠单实例进程门抢锁异常: %s", self.path)
            _trace(self.config_dir,
                   f"lock-error pid={os.getpid()} lock={self.path} error={type(exc).__name__}")
            return False

    def _evidence(self) -> _LockEvidence:
        """把"为什么抢不到"攒成一份可落盘的证据。"""
        pid, hostname, appname = self.holder_info()
        verdict, note = _holder_verdict(self.config_dir)
        return _LockEvidence(
            pid=pid, hostname=hostname, appname=appname,
            age_s=_lock_age(self.path), verdict=verdict, note=note,
            snapshot=_read_bytes(self.path), lock=self.path,
        )

    def _unlink_stale_lock(self) -> bool:
        """删掉残锁文件；True = 真的删掉了。

        顺序是有意的：**先直接删**——活锁在 Windows 上会在这里就以
        ``WinError 32`` 失败，于是绝不会对一把可能活着的锁动元数据；只在"删不动"
        之后才清只读位（``FILE_ATTRIBUTE_READONLY`` 让 ``unlink`` 永久失败，正是
        issue #411「必须手动删锁」的机制），再删一次。两次都失败就如实留痕。
        """
        try:
            self.path.unlink()
            return True
        except OSError:
            pass
        try:
            os.chmod(self.path, stat.S_IWRITE | stat.S_IREAD)
        except OSError as exc:
            _trace(self.config_dir,
                   f"chmod-failed pid={os.getpid()} lock={self.path} "
                   f"error={type(exc).__name__}")
        try:
            self.path.unlink()
            return True
        except OSError as exc:
            logger.warning("疑似残留锁清不掉（可能另一个实例正持有）: %s (%s)",
                           self.path, exc)
            _trace(self.config_dir,
                   f"unlink-failed pid={os.getpid()} lock={self.path} "
                   f"error={type(exc).__name__}")
            return False

    def _take_over_stale_lock(self, evidence: _LockEvidence) -> bool:
        """清掉一把**已被证明没有持有者**的残锁。True = 文件真的没了。

        安全边界见模块 docstring：只认 ``verdict == none``、内容必须一字不差、
        删除由 ``.recover`` 串行化、只读位在删不动之后才清。任何失败都留痕并返回
        False（交回调用方走"拒绝"这条正路，绝不因为接管失败就放行）。
        """
        guard = QLockFile(str(self.path) + RECOVER_SUFFIX)
        guard.setStaleLockTime(self.stale_lock_ms)
        try:
            if not guard.tryLock(0):
                _trace(self.config_dir,
                       f"recover-skipped pid={os.getpid()} lock={self.path} "
                       f"reason=recover-lock-busy")
                return False
            try:
                if _read_bytes(self.path) != evidence.snapshot:
                    _trace(self.config_dir,
                           f"recover-aborted pid={os.getpid()} lock={self.path} "
                           f"reason=lock-changed")
                    return False
                # 进了小门再看一眼判据：诊断到现在可能已经有实例起来了。
                verdict, note = _holder_verdict(self.config_dir)
                if verdict != _VERDICT_GONE:
                    _trace(self.config_dir,
                           f"recover-aborted pid={os.getpid()} lock={self.path} "
                           f"reason=verdict-changed verdict={verdict} note={note or '-'}")
                    return False
                if not self._unlink_stale_lock():
                    return False
                age = "?" if evidence.age_s is None else f"{evidence.age_s:.1f}"
                logger.info("已接管陈旧实例残留锁（原持有者 %s）: %s", evidence.pid, self.path)
                _trace(self.config_dir,
                       f"recovered pid={os.getpid()} old_holder={evidence.pid} "
                       f"age={age}s lock={self.path}")
                return True
            finally:
                guard.unlock()
        except Exception as exc:      # noqa: BLE001 - 接管失败不许影响"拒绝/放行"判断
            logger.exception("接管陈旧实例残留锁失败: %s", self.path)
            _trace(self.config_dir,
                   f"recover-error pid={os.getpid()} lock={self.path} "
                   f"error={type(exc).__name__}")
            return False

    # ------------------------------------------------------------ 抢门 / 释放
    def acquire(self) -> bool:
        """尝试抢门（非阻塞）。返回 True = 允许启动。

        - 抢到锁 → ``held``/``acquired`` 均真；
        - 残锁且持有者已被证明不在（pid 已死 / pid 被复用）→ 清掉残锁再抢一次
          （仅 Windows，见模块 docstring 安全边界第 1 条）；
        - 活着的持有者 / 判据不明 → ``acquired`` 假（调用方留痕退出），
          **不动锁文件**；
        - 锁文件不存在 → 环境错误，放行启动（``acquired`` 真、``held`` 假）。
        """
        if self._acquired:
            return True
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:      # 下面"锁文件不存在"分支会按环境错误放行，但先留痕
            _trace(self.config_dir,
                   f"mkdir-failed pid={os.getpid()} dir={self.config_dir} "
                   f"error={type(exc).__name__}")
        if self._try_lock_once():
            self._held = True
            self._acquired = True
            logger.info("桌宠单实例进程门已获取: %s", self.path)
            _trace(self.config_dir, f"acquired pid={os.getpid()} lock={self.path}")
            return True
        if not self.path.exists():
            # 环境错误（配置目录不可写等）：锁文件根本没建起来，不是"已有实例"。
            # 放行启动，否则坏环境下桌宠会永久静默起不来。
            self._acquired = True
            logger.warning(
                "桌宠单实例进程门不可用（锁文件不存在，按环境错误放行）: %s", self.path)
            _trace(self.config_dir, f"gate-unavailable pid={os.getpid()} lock={self.path}")
            return True
        # 拒绝之前先攒证据：这里在 _setup_logging 之前，窗口化产物没有 stderr，
        # 落盘留痕是唯一能查的地方（issue #411「双击无反应、无日志」）。
        evidence = self._evidence()
        takeover = "not-stale"
        if evidence.verdict == _VERDICT_GONE:
            # 接管残锁只在操作系统能兜底时做（见模块 docstring 安全边界第 1 条）：
            # 只有 Windows 的独占句柄能保证"删活锁必然失败"，POSIX 上删锁文件不会被
            # 内核挡住，所以不接管。判据来自 platform_facts，本模块不再存平台快照。
            os_guarded = platform_facts.is_windows()
            takeover = "skipped-platform" if not os_guarded else "failed"
            if os_guarded and self._take_over_stale_lock(evidence):
                takeover = "deleted"
                if self._try_lock_once():
                    self._held = True
                    self._acquired = True
                    logger.info("桌宠单实例进程门已接管残锁并获取: %s", self.path)
                    _trace(self.config_dir,
                           f"acquired pid={os.getpid()} after-recover lock={self.path}")
                    return True
        self._acquired = False
        logger.warning(
            "已有实例持有进程门，拒绝启动: %s (holder pid=%s, %s)",
            self.path, evidence.pid, evidence.summary())
        _trace(self.config_dir,
               f"refused pid={os.getpid()} holder={evidence.pid} lock={self.path}")
        _trace(self.config_dir,
               f"refused-detail {evidence.summary()} takeover={takeover} "
               f"lock={self.path} hint={_RECOVERY_HINT.format(lock=self.path)}")
        return False

    def release(self) -> None:
        """释放门（幂等）。未持有时为 no-op（不触碰持有者的锁文件）。"""
        self._acquired = False
        if not self._held:
            return
        self._held = False
        try:
            self._lock.unlock()
        except Exception:
            logger.exception("桌宠单实例进程门释放失败: %s", self.path)
