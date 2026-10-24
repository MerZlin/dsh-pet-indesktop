# -*- coding: utf-8 -*-
"""受控执行：授权档位（`confirm` / `always`）与免确认执行记录（2026-10-25）。

**这一层只跳过那张确认卡片，别的一道闸都不动。** 用户的原话是「应该给个完全授权
的模式，不然做一点自动化任务用户还要一直点授权」，产品裁决因此是两档、持久、可随时
关回：`confirm`（默认，逐条确认）与 `always`（免确认执行）。四件事必须分清：

1. **能力 ≠ 授权**：`chat_agent_exec` 决定"能不能执行"，`chat_agent_exec_trust_mode`
   只决定"执行前要不要问一句"。关掉执行开关，`always` 也一个配方都跑不了。
2. **授权 ≠ 无约束**：预算（每回合 3 次确认 / 120 秒）、单槽、指纹账本、工作区围栏、
   身份重算、禁用 latch、审计链全部照旧。被 latch 时照样 `denied_exec_disabled` 且
   不弹卡；第 4 次执行照样 `denied_budget`。
3. **免确认记录必须 fail-closed**：`always` 下先写一条免确认记录并 `flush + fsync`，
   写成功才批准；写不出去就回落弹卡（fail-closed：证明不了"这次是免确认执行"，
   就不许免确认执行）。
4. **记录只放关联键**：`request_id` / `recipe_id` / 风险档 / 请求摘要 / 档位，**没有
   argv，也没有任何参数正文**——这份文件的用途是"事后能对上号"，不是命令历史。

`confirm` 档必须与今天**逐位相同**：未授权时 `ask()` 原样转发给内层 broker，不写任何
记录、不改任何返回值、不碰 `window`。`always` 档也不 `window.start()`：没有展示就没有
deadline，批准不能被误判成「迟到点击」。

本模块零 Qt（`tests/test_architecture.py` 守卫）：它被协调器线程直接调用，跑在没有窗口
的进程里也要能完整验证。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

from ..agent_exec.confirm import (
    DECISION_ALLOW,
    ConfirmBroker,
    ConfirmDeadline,
    ConfirmDecision,
    ConfirmPresentation,
)

log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_TRUST_MODE",
    "RECENT_TAIL_BYTES",
    "RECORD_FILENAME",
    "RECORD_ROTATE_BYTES",
    "TRUST_ALWAYS",
    "TRUST_CONFIRM",
    "TRUST_MODES",
    "TrustConfirmBroker",
    "read_recent",
    "trust_active",
    "trust_log_path",
    "trust_mode",
    "trust_mode_for",
]

TRUST_CONFIRM = "confirm"
TRUST_ALWAYS = "always"
TRUST_MODES = frozenset({TRUST_CONFIRM, TRUST_ALWAYS})
DEFAULT_TRUST_MODE = TRUST_CONFIRM

#: 免确认记录文件名（在 `config.dir` 下；与执行审计共用同一个目录，不另开子目录）。
RECORD_FILENAME = "exec-trust.jsonl"
#: 超过这个大小就在追加前尽力轮转成 `.1`（记录是**旁证**而不是账本，轮转允许丢旧行）。
RECORD_ROTATE_BYTES = 512 * 1024
#: `read_recent` 只读文件尾这么多字节（状态对话框用，不需要全量）。
RECENT_TAIL_BYTES = 8 * 1024


def trust_mode(value) -> str:
    """档位归一化：**只有精确的 ``always`` 开门**，其余一切回落 ``confirm``。

    这一条是本层最重要的一行代码：任何"看起来像真值"的形态（``True`` / ``1`` /
    ``"true"`` / ``"on"`` / ``"yes"`` / ``["always"]`` / ``{...}`` / ``""`` / ``None``）
    都不构成授权——免确认执行只能来自用户显式拨那个开关。

    ``str()`` 在前（同配置层的 `_clean_exec_trust_mode`）：json 合法脏值可能是 list/dict，
    直接成员判断会抛 ``TypeError: unhashable type``。首尾空白与大小写由 ``strip().lower()``
    收敛（用户手写 `` Always `` 不该被当成脏值丢掉）。幂等。
    """
    text = str(value if value is not None else "").strip().lower()
    return text if text in TRUST_MODES else DEFAULT_TRUST_MODE


def trust_mode_for(config) -> str:
    """从配置读档位（读不到/读崩 → ``confirm``：读不出授权就不算授权）。"""
    if config is None:
        return DEFAULT_TRUST_MODE
    try:
        raw = config.get("chat_agent_exec_trust_mode", DEFAULT_TRUST_MODE)
    except Exception:  # noqa: BLE001 - 配置读崩只影响授权：按逐条确认处理
        log.warning("读取授权档位失败（按逐条确认处理）", exc_info=True)
        return DEFAULT_TRUST_MODE
    return trust_mode(raw)


def trust_active(config) -> bool:
    """当前是否**免确认执行**（只回答这一件事，不含 `chat_agent_exec` 总开关）。"""
    return trust_mode_for(config) == TRUST_ALWAYS


def trust_log_path(config_dir) -> Path:
    """免确认记录文件路径（`config.dir` 下；目录为空时只是一个相对名，不会被写）。"""
    text = str(config_dir or "").strip()
    return (Path(text) / RECORD_FILENAME) if text else Path(RECORD_FILENAME)


def read_recent(config_dir, limit: int = 5) -> list[dict]:
    """读**最近的免确认执行记录**（最新在前）。

    只读文件尾 ≤ :data:`RECENT_TAIL_BYTES`：这是一份旁证文件，不是账本，没必要为了
    显示 5 条去解析几十 KB。截断处可能留下半行（进程被杀、轮转竞态），坏行与半行
    一律跳过而不抛——读不出来由调用方如实显示"读不到"，不许假装没有记录。
    """
    text = str(config_dir or "").strip()
    if not text:
        return []
    path = trust_log_path(text)
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    start = max(0, size - RECENT_TAIL_BYTES)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read()
    except OSError:
        log.warning("读取免确认记录失败：%s", path, exc_info=True)
        return []
    lines = chunk.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # 首行可能是被截断的半行
    try:
        bound = max(0, int(limit))
    except (TypeError, ValueError):
        bound = 5
    if bound == 0:
        return []
    records: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict) or item.get("kind") != "auto":
            continue
        records.append(item)
    return list(reversed(records[-bound:]))


class TrustConfirmBroker(ConfirmBroker):
    """按档位决定「弹卡还是直接放行」的确认面包装器。

    `inner` 是真正的确认面（产品里是 `pet/chat/exec_confirm.QtConfirmBroker`）。
    它在**每次 `ask()` 时**才被问到档位（`trust_provider` 是闭包，不是构造期快照），
    所以用户在设置里改档位之后下一次执行立刻生效，不需要重启。

    观测口（`surface_available` / `presented` / `dialog_for` / 测试用的
    `ask_count` / `answer` / `wait_until_asked` …）一律透传给内层：包装器不是第二个
    真值，诊断与测试读到的必须是真确认面的读数。
    """

    def __init__(
        self,
        inner: ConfirmBroker,
        *,
        trust_provider: Callable[[], bool] | None,
        config_dir: str = "",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._inner = inner
        self._trust_provider = trust_provider
        self._config_dir = str(config_dir or "")
        self._clock = clock
        self._lock = threading.Lock()
        #: 进程内上一次**观测到**的档位（`None` = 还没观测过）。只有变了才写一条
        #: `mode` 记录——每次执行都写一条会让记录文件被同一件事刷满。
        self._last_mode: str | None = None
        #: 早到的 `close()`（回合失效 / 取消 / 收尾可能早于 `ask()`）。这一层自己留一份，
        #: 因为**被关掉的请求绝不能被免确认批准**——那会把一次取消执行成一次成功。
        self._closed: dict[str, str] = {}

    # ---- ConfirmBroker ---------------------------------------------------

    def ask(
        self,
        presentation: ConfirmPresentation,
        *,
        request_digest: str,
        window: ConfirmDeadline,
        on_shown: Callable[[], None],
    ) -> ConfirmDecision:
        mode = self._observed_mode()
        if self._take_close(presentation.request_id) is not None or mode != TRUST_ALWAYS:
            self._note_mode(mode)
            # `confirm` 档（或已被关闭的请求）：原样转发——返回值、`window`、
            # `on_shown` 的调用时机都与今天的确认面逐位相同。
            return self._inner.ask(
                presentation,
                request_digest=request_digest,
                window=window,
                on_shown=on_shown,
            )
        if not self._record_auto(presentation, request_digest):
            # fail-closed：写不出「这次是免确认执行」的证明，就不许免确认执行
            return self._inner.ask(
                presentation,
                request_digest=request_digest,
                window=window,
                on_shown=on_shown,
            )
        # T5 的记账入口照调（扣确认预算 + 账本打 shown）：免确认执行同样是**一次授权**。
        # 不调 `window.start()`：没有展示就没有 deadline，批准不会被判成迟到。
        on_shown()
        return ConfirmDecision(presentation.request_id, DECISION_ALLOW, request_digest)

    def close(self, request_id: str, reason: str) -> None:
        """原样委托（回合失效 / 取消 / 收尾都要能打断内层正在等待的 `ask()`）。"""
        with self._lock:
            self._closed[str(request_id)] = str(reason)
        self._inner.close(request_id, reason)

    def __getattr__(self, name: str):
        """观测口透传（`surface_available` / `presented` / `dialog_for` / 测试驱动口）。"""
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    # ---- 内部 ------------------------------------------------------------

    def _take_close(self, request_id: str) -> str | None:
        """取走「这个请求早到的关闭原因」（有 = 走内层，绝不自动批准）。"""
        with self._lock:
            return self._closed.pop(str(request_id), None)

    def _observed_mode(self) -> str | None:
        """现读档位；`None` = 读不出来（按未授权处理，**不**记为一次观测）。"""
        provider = self._trust_provider
        if provider is None:
            return TRUST_CONFIRM
        try:
            return TRUST_ALWAYS if bool(provider()) else TRUST_CONFIRM
        except Exception:  # noqa: BLE001 - 判定失败按未授权：宁可弹卡
            log.warning("读取执行授权档位失败（按未授权处理：仍然弹确认卡）", exc_info=True)
            return None

    def _note_mode(self, mode: str | None) -> None:
        """档位变了就写一条 `mode` 记录（首次观测只建立基线，不算切换）。"""
        if mode is None:
            return
        with self._lock:
            self._note_mode_locked(mode)

    def _note_mode_locked(self, mode: str) -> None:
        if self._last_mode is None:
            self._last_mode = mode
            return
        if self._last_mode == mode:
            return
        self._last_mode = mode
        self._append_locked({"kind": "mode", "ts": self._now(), "to": mode})

    def _record_auto(self, presentation: ConfirmPresentation, request_digest: str) -> bool:
        """先写免确认记录（flush + fsync）再批准；写失败返回 False。"""
        record = {
            "kind": "auto",
            "ts": self._now(),
            "request_id": str(presentation.request_id),
            "recipe_id": str(presentation.recipe_id),
            "effective_tier": int(presentation.effective_tier),
            "request_digest": str(request_digest),
            "mode": TRUST_ALWAYS,
        }
        with self._lock:
            self._note_mode_locked(TRUST_ALWAYS)
            return self._append_locked(record)

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001 - 时间拿不到不该变成"不记录"
            return float(time.time())

    def _append_locked(self, record: dict) -> bool:
        if not self._config_dir:
            log.warning("免确认执行记录没有可写目录（按未授权处理：仍然弹确认卡）")
            return False
        path = trust_log_path(self._config_dir)
        try:
            self._rotate_if_needed(path)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            log.warning(
                "免确认执行记录写失败（%s）：本次按未授权处理，仍然弹确认卡",
                path,
                exc_info=True,
            )
            return False
        return True

    @staticmethod
    def _rotate_if_needed(path: Path) -> None:
        """尽力轮转（记录是旁证，不是账本）：轮不动就继续往同一个文件追加。"""
        try:
            if path.stat().st_size > RECORD_ROTATE_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            log.debug("免确认记录轮转失败（继续追加）", exc_info=True)
