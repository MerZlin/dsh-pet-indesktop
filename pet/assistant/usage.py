# -*- coding: utf-8 -*-
"""K7 计量：助手 token 用量的**归属**、**本轮/会话累计**与只读展示文案。

三条硬约束（总账批 9）：

1. **不伪造 0**：provider 没给 usage 就是"未提供"（``None``）。`0` 是"确实用了 0 个
   token"的意思，两者在数据与文案上都必须分开。
2. **归属严格**：一个 :class:`UsageMeter` 绑定 ``(namespace=assistant, instance,
   session, turn)``。角色扮演/普通 AI 的 provider_config 上没有 ``usage_sink``，
   所以那些消耗一个 token 都进不了这本账。
3. **累计不在内存里**：本轮结束时把差额并进**会话侧车**
   ``sessions[-<inst>]/assistant/usage/<session_id>.json``（原子替换、有界、只含
   id 与计数）。重启或审计轮转之后照样读得回来——审计是执行细节真源，不承担计量。

侧车路径与 Turn Journal 同根（:func:`turn_journal.journal_dir` 的 assistant 根目录），
不新开第二套目录约定；非法 session id / 没有配置目录 → ``None``（调用错误，不猜位置）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import turn_journal
from .namespace import ASSISTANT_NAMESPACE
from ..token_scale import compact_tokens

log = logging.getLogger(__name__)

#: 侧车文件格式版本（未知版本按"读不到"处理，不猜）。
VERSION = 1
#: 目录名（与 `journal/` / `plan/` / `work/` 同级，同一命名空间）。
USAGE_DIR_NAME = "usage"
#: 单文件字节上限：只放 id 与几个计数，正常一两百字节。
MAX_SIDECAR_BYTES = 64 * 1024
#: 单个计数上限（与 providers 的口径一致；超界的值不写进侧车）。
MAX_TOKENS = 1_000_000_000

PHASE_PLANNER = "planner"
PHASE_ANSWER = "answer"

#: 用户可见的"没有这个读数"三个字（全仓统一，测试按它检索）。
MISSING_TEXT = "未提供"

_IO_LOCK = threading.Lock()


# ---------------------------------------------------------------- 计数
@dataclass(frozen=True)
class TokenTotals:
    """一组用量读数。分项各自独立：``None`` = 这一项**未提供**。"""

    prompt: int | None = None
    completion: int | None = None
    total: int | None = None
    #: 真的拿到 usage 的请求数
    requests: int = 0
    #: 请求过、但服务端没给 usage 的次数（这些不是 0 个 token）
    missing: int = 0
    #: 给了 usage、但**没有完整总量**（`total_tokens` 缺失且分项也凑不出）的次数。
    #: > 0 时合计只是"已知部分的下界"，界面必须标成 `≥N`，不能当完整总量。
    partial_total: int = 0

    @property
    def provided(self) -> bool:
        """有没有**任何**一项真实读数（全 None = 一次都没给过）。"""
        return self.total is not None or self.prompt is not None or self.completion is not None

    @property
    def complete(self) -> bool:
        """合计是**完整总量**吗（有读数、且没有任何一次请求缺总量）。"""
        return self.total is not None and self.partial_total == 0

    def plus(self, usage) -> "TokenTotals":
        """并入一次请求的读数；``None`` 只加"未提供"计数，不加数字。"""
        if not usage:
            return TokenTotals(self.prompt, self.completion, self.total,
                               self.requests, self.missing + 1, self.partial_total)
        total_value = usage.get("total_tokens")
        return TokenTotals(
            _add(self.prompt, usage.get("prompt_tokens")),
            _add(self.completion, usage.get("completion_tokens")),
            _add(self.total, total_value),
            self.requests + 1,
            self.missing,
            self.partial_total + (0 if total_value is not None else 1),
        )

    def merged(self, other: "TokenTotals | None") -> "TokenTotals":
        if other is None:
            return self
        return TokenTotals(
            _add(self.prompt, other.prompt),
            _add(self.completion, other.completion),
            _add(self.total, other.total),
            self.requests + other.requests,
            self.missing + other.missing,
            self.partial_total + other.partial_total,
        )

    def minus(self, delta: "TokenTotals") -> "TokenTotals":
        """扣掉已经提交成功的差额（P1：**只扣这次真的入账的那一份**）。

        收口期间可能又进来新的读数（迟到的旁路请求），所以成功之后不能用"清零"，
        必须按差额扣减——否则新进来的那些会被一起抹掉，或者重复入账。
        """
        return TokenTotals(
            _sub(self.prompt, delta.prompt),
            _sub(self.completion, delta.completion),
            _sub(self.total, delta.total),
            max(0, self.requests - delta.requests),
            max(0, self.missing - delta.missing),
            max(0, self.partial_total - delta.partial_total),
        )

    @property
    def empty(self) -> bool:
        """一个读数都没记过（注意：``requests=0`` 但数值全 0 的情况也算空——
        ``minus`` 扣到 0 之后留下的就是这种"确实没有待提交差额"的形态）。"""
        return (not self.requests and not self.missing and not self.partial_total
                and not (self.prompt or self.completion or self.total))

    def to_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt,
            "completion_tokens": self.completion,
            "total_tokens": self.total,
            "requests": self.requests,
            "missing": self.missing,
            "partial_total": self.partial_total,
        }


@dataclass(frozen=True)
class UsageSnapshot:
    """一个回合结束（或进行中）时的读数：本轮 + 会话累计 + 还没入账的差额。

    ``cumulative is None`` = 还没有任何记录 / 侧车读不到——**不是**"累计 0"。
    ``unflushed`` 只在"确实有应该入账却没写进侧车的差额"时非空（P1：写失败不许
    静默——界面上要能看到"旧累计之外还有一笔没保存"）。
    """

    turn: TokenTotals
    cumulative: TokenTotals | None
    unflushed: TokenTotals | None = None
    flush_failed: bool = False


def _add(left: int | None, right) -> int | None:
    """两个可缺读数相加：都在 → 和；只有一个 → 那个；都没有 → ``None``。

    缺的是 ``None`` 而不是 0，所以"未提供的分项"不会被算成 0 再悄悄抬高总数。
    """
    if right is None:
        return left
    return int(right) if left is None else int(left) + int(right)


def _sub(left: int | None, right: int | None) -> int | None:
    """扣减：只扣真的有数的部分，结果不落到负数（差额是被减数的子集）。"""
    if left is None:
        return None
    if right is None:
        return left
    return max(0, int(left) - int(right))


def _bounded(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number < 0 or number > MAX_TOKENS:
        return None
    return number


# ---------------------------------------------------------------- 侧车
def _sessions_root(config, instance_id="") -> Path | None:
    """`sessions[-<inst>]` 根目录（与 `turn_journal._sessions_root` 同一条规则）。

    ``instance_id`` 显式给出时以它为准（计量器带着自己的实例身份）；否则读配置。
    """
    root = str(getattr(config, "dir", "") or "").strip()
    if not root:
        return None
    identity = str(instance_id or getattr(config, "instance_id", "") or "").strip()
    suffix = f"-{identity}" if identity and identity != "slot-0" else ""
    return Path(root) / f"sessions{suffix}"


def usage_dir(config, session_id, *, instance_id="",
              character_id=ASSISTANT_NAMESPACE) -> Path | None:
    """该会话的计量目录；非助手命名空间 / 非法 id / 没有配置目录 → ``None``。

    身份判据（命名空间 + session id 形状）直接问 Turn Journal——那套校验只有一处；
    目录本身与 journal 同根（``<root>/assistant/usage``），不新开第二套约定。
    """
    if turn_journal.journal_dir(config, session_id, character_id=character_id) is None:
        return None
    root = _sessions_root(config, instance_id)
    if root is None:
        return None
    return root / ASSISTANT_NAMESPACE / USAGE_DIR_NAME


def usage_path(config, session_id, *, instance_id="",
               character_id=ASSISTANT_NAMESPACE) -> Path | None:
    folder = usage_dir(config, session_id, instance_id=instance_id,
                       character_id=character_id)
    if folder is None:
        return None
    return folder / f"{session_id}.json"


def _read_payload(path: Path) -> dict | None:
    try:
        if path.stat().st_size > MAX_SIDECAR_BYTES:
            log.warning("助手用量侧车超过上限，按读不到处理：%s", path)
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _totals_from_payload(data: dict) -> TokenTotals | None:
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return None
    if str(data.get("character") or "") != ASSISTANT_NAMESPACE:
        return None
    return TokenTotals(
        _bounded(data.get("prompt_tokens")),
        _bounded(data.get("completion_tokens")),
        _bounded(data.get("total_tokens")),
        _bounded(data.get("requests")) or 0,
        _bounded(data.get("missing")) or 0,
        # 老侧车（本批返工前写的）没有这个计数：按 0 读，与它们当时的口径一致。
        _bounded(data.get("partial_total")) or 0,
    )


def read_session_usage(config, session_id, *, instance_id="",
                       character_id=ASSISTANT_NAMESPACE) -> TokenTotals | None:
    """读一个助手会话的累计；没有记录/读不到/版本不认识 → ``None``（不是 0）。"""
    path = usage_path(config, session_id, instance_id=instance_id,
                      character_id=character_id)
    if path is None:
        return None
    return _totals_from_payload(_read_payload(path))


def delete_session_usage(config, session_id, *, instance_id="",
                         character_id=ASSISTANT_NAMESPACE) -> bool:
    """删除该会话自己的计量侧车；共享目录与其他会话记录保持不动。"""
    path = usage_path(config, session_id, instance_id=instance_id,
                      character_id=character_id)
    if path is None:
        return False
    with _IO_LOCK:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("助手用量侧车删除失败：%s (%s)", path, type(exc).__name__)
            return False
    return True


def _payload(session_id: str, totals: TokenTotals) -> dict:
    return {
        "version": VERSION,
        "character": ASSISTANT_NAMESPACE,
        "session_id": str(session_id),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        **totals.to_dict(),
    }


def _write_payload(path: Path, payload: dict) -> bool:
    """临时文件 + ``os.replace``：读侧永远看到一份完整文件，不会读到半截 JSON。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        log.warning("助手用量侧车写入失败：%s (%s)", path, exc)
        return False


def _merge_into_sidecar(config, session_id, delta: TokenTotals, *, instance_id="") -> bool:
    """把一份差额并进侧车（读-改-写在同一把进程锁里，跨进程靠原子替换）。"""
    path = usage_path(config, session_id, instance_id=instance_id)
    if path is None or delta.empty:
        return False
    with _IO_LOCK:
        stored = _totals_from_payload(_read_payload(path))
        merged = stored.merged(delta) if stored is not None else delta
        return _write_payload(path, _payload(session_id, merged))


# ---------------------------------------------------------------- 计量 sink
class UsageMeter:
    """一个助手回合的计量 sink（挂在 ``provider_config.usage_sink`` 上）。

    * ``record(phase, usage)`` 在**生成线程**里被 provider 调用（planner 每轮 + 最终
      回答各一次）；同一回合的多次请求逐次累加成本轮读数。
    * ``finish()`` 也在生成线程（provider 的 ``finally``）里调用，把这一轮的差额并进
      会话侧车。幂等：重复收口不会重复记账。
    * 收口之后仍有旁路请求（迟到的压缩/记忆提炼）→ 只并进累计、不算本轮。
    """

    def __init__(self, config, *, session_id, turn_id, instance_id="",
                 character_id=ASSISTANT_NAMESPACE):
        self.config = config
        self.session_id = str(session_id or "")
        self.turn_id = str(turn_id or "")
        self.character_id = str(character_id or "")
        self.instance_id = str(instance_id or getattr(config, "instance_id", "") or "")
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._turn = TokenTotals()
        self._pending = TokenTotals()
        self._closed = False
        #: 收口时侧车写失败（只影响"能不能宣称累计已落盘"，不影响本轮读数）
        self.flush_failed = False
        self._flush_attempts = 0

    # ---- sink 协议（providers.report_usage 只认 record）
    def record(self, phase, usage) -> None:
        # 启动第二刀：`pet.chat.providers` 是引擎侧最重的一段，`parse_usage` 只是个
        # 计数归一化函数——函数级 import，让打开助手不必为它 import 整个 provider 栈。
        from ..chat.providers import parse_usage

        cleaned = parse_usage(usage) if usage is not None else None
        with self._lock:
            if not self._closed:
                self._turn = self._turn.plus(cleaned)
            self._pending = self._pending.plus(cleaned)
            retry = self._closed
        if retry:
            # 收口之后的旁路请求：只进累计，不算本轮；顺带把上次没写成的差额
            # 一起重试（P1：失败保留 + 恰好一次，不丢也不重）。
            self._flush_pending()

    def finish(self) -> bool:
        """收口：把待提交差额并进侧车。返回"这一次是否真的入账"。

        P1 返工：**先不清空** pending——写盘失败时差额必须留着，下一次 ``finish()``
        （或迟到的旁路 ``record``）会带上它一起重试；成功之后只扣掉这次提交的那一份
        （``minus``），所以并发进来的新读数既不会被抹掉、也不会被记两次。
        """
        with self._lock:
            self._closed = True
        return self._flush_pending()

    def _flush_pending(self) -> bool:
        """把 ``_pending`` 提交进侧车：成功扣减（恰好一次），失败原样保留。

        整个快照→写盘→扣减必须串行：否则两个 finish 会拿到同一份差额，各自合并
        一次，随后 ``minus`` 又把重复入账掩盖成全零 pending。
        """
        with self._flush_lock:
            with self._lock:
                delta = self._pending
                self._flush_attempts += 1
            if delta.empty:
                with self._lock:
                    self.flush_failed = False
                return True
            ok = _merge_into_sidecar(self.config, self.session_id, delta,
                                     instance_id=self.instance_id)
            with self._lock:
                if ok:
                    self._pending = self._pending.minus(delta)
                    self.flush_failed = False
                else:
                    self.flush_failed = True
            return bool(ok)

    @property
    def pending(self) -> TokenTotals:
        """还没写进侧车的差额（写失败时非空，界面据此说"未保存"）。"""
        with self._lock:
            return self._pending

    def take_pending(self) -> TokenTotals:
        """把待提交差额**整份交出**（旧 meter 交棒给下一回合的 meter，不重复记账）。"""
        with self._flush_lock:
            with self._lock:
                delta, self._pending = self._pending, TokenTotals()
            return delta

    def adopt(self, delta: TokenTotals | None) -> None:
        """接手上一个 meter 没写成的差额；已收口就立刻再试一次（恢复后恰好一次）。"""
        if delta is None or delta.empty:
            return
        with self._lock:
            self._pending = self._pending.merged(delta)
            self.flush_failed = True
            retry = self._closed
        if retry:
            self._flush_pending()

    @property
    def flush_attempts(self) -> int:
        """已经尝试过几次提交（界面用它给重试定界，不无限重试）。"""
        return self._flush_attempts

    def snapshot(self) -> UsageSnapshot:
        with self._lock:
            turn = self._turn
            pending = self._pending
            closed = self._closed
            failed = self.flush_failed
        stored = read_session_usage(self.config, self.session_id,
                                    instance_id=self.instance_id,
                                    character_id=self.character_id)
        cumulative = stored.merged(pending) if stored is not None else (
            None if pending.empty else pending)
        # 只有"本该入账却没写进去"才算未保存：进行中的回合 pending 天然非空，
        # 那不是"没保存"，是把这一轮画出来用的在途读数。
        unflushed = pending if (failed or (closed and not pending.empty)) else None
        return UsageSnapshot(turn=turn, cumulative=cumulative,
                             unflushed=unflushed, flush_failed=failed)


# ---------------------------------------------------------------- 展示文案
def format_tokens(value) -> str:
    """token 数 → 屏上那一段：**走同一把紧凑尺**（``1300`` → ``1.3k``）；``None`` → 「未提供」。

    2026-11-23 复审 P1：这里以前是 ``f"{int(value):,}"``（千分位完整整数），于是**旧引擎**
    那条用量行/悬停仍然在摆 ``1,300`` 这种长整数——紧凑尺当时只接到了 Harness 那条路上。
    现在两条路同一个 `pet/token_scale.compact_tokens`，真实整数仍留在账与证据里。
    """
    if value is None:
        return MISSING_TEXT
    try:
        return compact_tokens(value)
    except (TypeError, ValueError):
        return MISSING_TEXT


def format_total(value, *, partial: int = 0) -> str:
    """合计的**如实写法**：完整 → ``1.3k``；只有部分 → ``≥1.3k``；没有 → 未提供。

    ``≥`` 是这一批定的用户口径：合计只统计真的报了总量的那些请求，缺总量的请求
    （包括只给了 prompt 的）不进合计，但必须留一个记号，不能把下界写成完整总量。
    """
    if value is None:
        return MISSING_TEXT
    text = format_tokens(value)
    return f"≥{text}" if int(partial or 0) > 0 else text


def usage_line(turn: TokenTotals | None, cumulative: TokenTotals | None,
               unflushed: TokenTotals | None = None) -> str:
    """底部那一行：``本轮 1.3k · 累计 35k``（**没有读数的一侧整段不写**）。

    P1（ops5.5 UI 评审）：常态下 provider 根本不给 usage，旧写法于是让状态行右端长期
    顶着「本轮 未提供」——那是一句开发者读数，用户读不懂也没用。现在缺读数的一侧
    不占字，两侧都没有就返回空串（面板据此把整段收起），解释留在悬停明细
    `usage_detail` 里。真读数绝不改成 0：``本轮 0`` 仍然是"确实用了 0 个 token"。

    ``unflushed`` 非空 = 有一笔该入账却没写进会话记录（P1：不静默），末尾追加
    ``未保存 N``——用户看到的是"旧累计 + 还有一笔没保存"，不是假装都写好了。
    """
    parts = []
    if turn is not None and turn.provided:
        parts.append(f"本轮 {format_total(turn.total, partial=turn.partial_total)}")
    if cumulative is not None and cumulative.provided:
        parts.append(
            f"累计 {format_total(cumulative.total, partial=cumulative.partial_total)}")
    if unflushed is not None and not unflushed.empty:
        parts.append(
            f"未保存 {format_total(unflushed.total, partial=unflushed.partial_total)}")
    return " · ".join(parts)


def usage_detail(turn: TokenTotals | None, cumulative: TokenTotals | None,
                 unflushed: TokenTotals | None = None) -> str:
    """悬停明细：分项 + 没给用量的次数 / 没给完整总量的次数 / 还没保存的差额。"""
    lines = []
    for label, totals in (("本轮", turn), ("累计", cumulative)):
        if totals is None:
            continue
        lines.append(
            f"{label}：输入 {format_tokens(totals.prompt)} · "
            f"输出 {format_tokens(totals.completion)} · "
            f"合计 {format_total(totals.total, partial=totals.partial_total)}")
        if totals.missing:
            lines.append(f"{label}有 {totals.missing} 次请求没有返回用量（{MISSING_TEXT}）")
        if totals.partial_total:
            lines.append(
                f"{label}有 {totals.partial_total} 次请求只给了部分字段（没有完整总量），"
                "合计只是已知部分的下界")
    if unflushed is not None and not unflushed.empty:
        lines.append(
            f"还有 {format_total(unflushed.total, partial=unflushed.partial_total)} 个 token "
            "没写进会话记录（写盘失败或正在写），下次收口会重试；上面的累计包含这笔在途读数")
    return "\n".join(lines)


def usage_for_panel(config, session_id, meter=None):
    """面板用的读数：``(本轮, 累计, 未保存)``。

    有在途/刚结束的 meter 就用它的本轮；没有 meter（面板刚打开）就没有"本轮"，
    累计仍然从侧车读——重启之后用户照样看得见总量。第三项只在**该入账却没写进去**
    时非空（P1），其余一律 ``None``。
    """
    session_id = str(session_id or "")
    if not session_id:
        return None, None, None
    if meter is not None and session_id == getattr(meter, "session_id", ""):
        snapshot = meter.snapshot()
        return snapshot.turn, snapshot.cumulative, snapshot.unflushed
    return None, read_session_usage(config, session_id), None