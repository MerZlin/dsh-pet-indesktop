# -*- coding: utf-8 -*-
"""肥鱼助手 ↔ Rust Harness 的**唯一接线**：提交 / 取消 / 转向 / 审批 / 恢复。

这一层回答的是"助手怎么用 Harness"，而不是"事件该怎么折"：

* 折叠与投影在 `pet.harness_client.projection.SessionProjection`（唯一真相）；
* 界面视图在 `pet.assistant.harness_projection`（唯一说法）；
* **本模块**把两者接到产品动作上：每次发送是一次 `session.submit`，停止是
  `turn.cancel`，忙时插话是带 `intentKind=steering` 的提交，审批是
  `approval.respond` 的第二跳，断线/重启是带游标的 `session.attach`。
  连接的**拓扑按传输形态分两种**：pipe（默认）每个助手一条自己的连接；stdio 一个
  store 根只有一个 `serve`，所以进程内共享一条连接，且这条连接上同时只许一个回合
  消费事件队列（第二个提交明确被拒，见 :func:`shared_connection_busy_text`）。

三条不变量（R2-Wiring 的验收口径，见 `evidence/45/r2-wiring-report.md`）：

1. **一条连接、一份投影。** 面板、气泡、任务中心、headless 读的都是
   `HarnessTurn.view()` —— 同一个 `(session, branch)` 的 canonical 投影算出来的同一个
   `projectionDigest`。这里不另跑 provider，也不写第二份会话/journal。
2. **失败不静默。** Harness 起不来 / 二进制不在 / 连接掉了，抛 `HarnessUnavailable`
   或原样透出 `HarnessClientError`；**不**回落到"本进程自己起个 provider 再跑一遍"——
   那会让同一回合有两个执行者、两份真相。
3. **用户偏好只存界面状态。** 思考展开与否记在配置里（`assistant_reasoning_expanded`），
   默认收起；它不影响正文、不影响原因码，也不是会话事实。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .. import document_worker, platform_facts, qt_delivery
from ..chat.models import HARNESS_PROTOCOLS, CredentialStoreUnavailable, resolve_api_key_value
from ..harness_client import (
    ApprovalRequest,
    HarnessBackpressure,
    HarnessBinaryMissing,
    HarnessClient,
    HarnessClientError,
    HarnessConnectError,
    HarnessInstanceMismatch,
    HarnessRpcError,
    HarnessSupervisor,
    HarnessTimeout,
    HarnessTransportClosed,
    SequenceGapNotice,
    SessionIdentity,
    SideQuestionResult,
    Submission,
    derive_submission_id,
    is_namespaced_id,
    locate_pet_harness,
    release_shared_supervisor,
    shared_supervisor,
)
from ..harness_client import supervisor as supervisor_mod
from ..token_scale import compact_tokens
from . import budget_top_up as top_up_mod
from . import gui_identity, harness_context, host_services, off_gui, ui_prefs
from . import harness_projection as view_mod
from . import jobs as jobs_mod
from .turn_watchdog import TurnWatchdog

log = logging.getLogger(__name__)

#: `assistant_harness_engine` 的取值。**默认值是 `pipe`**（见下面的 `ENGINE_DEFAULT`），
#: `off` 不是默认——它只是显式回退档：旧会话数据仍只读封存在既有 store 里，迁移是
#: 另一条 lane 的事（`evidence/45/r2-wiring-report.md` §未完成项）。
#:
#: H0-F16（2026-11-15）：这一段过去把 `off` 说成"当前默认"，与下面那个常量相反。
#: 读注释设计 fixture 的人因此会把"没配这一键"当成旧引擎——而 `engine_mode()` 的实际
#: 答案是 `pipe`。守卫：`tests/test_assistant_settings_engine.py::
#: test_the_engine_default_comment_matches_the_code`（同批断言常量与真实读数）。
ENGINE_OFF = "off"
ENGINE_STDIO = "stdio"
ENGINE_PIPE = "pipe"
ENGINES = (ENGINE_OFF, ENGINE_STDIO, ENGINE_PIPE)
#: 默认引擎：**新助手任务默认走 Harness**（R2-Wiring 第 1 条）。命名管道是产品形态
#: （一个 profile 一个服务，面板与 headless 共用）；`off` 是显式回退开关，只给
#: "迁移/排障时想用旧引擎"用，默认路径上不存在"悄悄回落"。
ENGINE_DEFAULT = ENGINE_PIPE
#: 测试/排障用的引擎覆盖（**显式配置优先于它**）：`DSH_PET_ASSISTANT_ENGINE=off`
#: 让整条助手链路回到进程内引擎。产品默认不设它。
ENGINE_ENV = "DSH_PET_ASSISTANT_ENGINE"
#: 交给 Harness 子进程的 provider 凭据**只经环境变量**（不进 argv，不进 argv 的
#: `/proc/<pid>/cmdline`，也不进进程列表）。
PROVIDER_KEY_ENV = "DSH_PET_HARNESS_API_KEY"

PROFILE_DEFAULT = "profile:local"
BACKEND_DEFAULT = "backend:local-harness"
BRANCH_DEFAULT = "branch:main"
APPROVAL_DEFAULT = "ask"

#: 产物档的 mode 字面值（取值与 Rust 的 `VerifyMode` 逐字相同，
#: `crates/pet-kernel/src/ports.rs`）。它**不再**是"缺省就补"的那一档：产品侧只有
#: 用户**显式**声明 artifacts 时才进这条验证路径（W30-N07 裁决 §4）。
VERIFY_MODE_ARTIFACTS = "artifacts"
#: 显式"不要独立证据"的写法（不分大小写）。只有写这些才是**有意的**无 spec；
#: 缺省 / 空白同样不声明 VerifySpec，但那是"没设过"，两件事在收口上现在合成同一条路
#: （Harness 的第五态），区别只在用户意图，由设置页的读数说。
VERIFY_OFF_VALUES = frozenset({"off", "none", "false", "0", "no"})

#: 消费循环里单次取事件的等待（秒）。只影响"多久看一眼投影"，不影响判定。
POLL_INTERVAL = 0.1


def shared_connection_busy_text() -> str:
    """共享连接已被另一个回合占用时的说明（面板会原样显示给用户）。

    为什么是"拒绝"而不是"排队等"：stdio 形态一个服务只有一条连接，一条连接只有一个
    事件队列。排队中的回合既不能用这条队列消费，也没法回答自己的审批（审批要靠消费
    才能看到），于是"等待"会变成无声卡住；而 `submit` 又在 GUI 线程上，任何阻塞式等
    待都是界面假死。所以这里明确拒绝、把原因说清楚，用户等前一轮结束后再发即可。
    """
    return (
        "执行引擎已经有一个回合在跑（此连接一次只处理一轮，"
        "事件队列也只允许一个消费者）。这一句没有发出去，也没有排队——等那个回合"
        "结束后再发一次即可")


#: supervisor 的归属：进程内共享的那一份（stdio）/ 本助手自己的那一份（pipe）。
SUPERVISOR_SHARED = "shared"
SUPERVISOR_OWN = "own"

#: 消费线程/连接的故障类别（H0-F06）。它们**不是** Harness 终态：断链之后
#: "这一轮到底做成了没有"是未知，产品不许替它编一个 `failed`。
FAULT_TRANSPORT = "transport"
FAULT_TERMINAL_TIMEOUT = "terminal_timeout"
FAULT_KINDS = (FAULT_TRANSPORT, FAULT_TERMINAL_TIMEOUT)

#: 故障那一句在**所有**出口只有这一份措辞（状态行、问题行、headless 事件）。
FAULT_TEXT_TRANSPORT = "连接中断，执行结果尚未确认"
FAULT_TEXT_TERMINAL_TIMEOUT = "等不到这一轮的终态，执行结果尚未确认"


@dataclass(frozen=True)
class TurnFault:
    """一次"跟丢这一轮"的事实（按回合送 GUI，不冒充终态）。

    `terminal_confirmed` 恒为 ``False``：本对象存在的理由就是"终态没到"。它不给
    重发入口——未知副作用自动重发正是 D4.5-A1 明令禁止的那件事；能给的只有
    「重新连接 / 去核对」。
    """

    kind: str
    error: BaseException | None = None

    @property
    def text(self) -> str:
        """用户可见的唯一一句（断链与等不到终态分开说）。"""
        return (FAULT_TEXT_TERMINAL_TIMEOUT if self.kind == FAULT_TERMINAL_TIMEOUT
                else FAULT_TEXT_TRANSPORT)

    @property
    def terminal_confirmed(self) -> bool:
        return False

    @property
    def detail(self) -> str:
        return str(self.error or "")


def fault_for(error: BaseException) -> TurnFault:
    """一个异常 → 故障事实（等不到终态与真断链分开验收）。"""
    kind = FAULT_TERMINAL_TIMEOUT if isinstance(error, HarnessTimeout) else FAULT_TRANSPORT
    return TurnFault(kind, error)


#: 审批应答的回执档（H0-F11）。修前 `answer()` 把所有异常合成 `False`，面板随后
#: **无条件**把卡写成"已允许/已拒绝"——服务端根本没受理也照样说批完了。
APPROVAL_ACK_CONFIRMED = "confirmed"
APPROVAL_ACK_EXPIRED = "expired"
APPROVAL_ACK_IDENTITY = "identity_mismatch"
APPROVAL_ACK_DISCONNECTED = "disconnected"
APPROVAL_ACK_UNCONFIRMED = "unconfirmed"
APPROVAL_ACK_STATES = (APPROVAL_ACK_CONFIRMED, APPROVAL_ACK_EXPIRED,
                       APPROVAL_ACK_IDENTITY, APPROVAL_ACK_DISCONNECTED,
                       APPROVAL_ACK_UNCONFIRMED)


@dataclass(frozen=True)
class ApprovalAck:
    """一次审批应答的**真实回执**（决定卡面上写什么，不许先写结论再问服务端）。"""

    state: str
    detail: str = ""

    @property
    def confirmed(self) -> bool:
        return self.state == APPROVAL_ACK_CONFIRMED

    def note(self, decision: str) -> str:
        """卡上那一句：只有 `confirmed` 允许出现"已允许/已拒绝"。

        `confirmed` 那句必须说清**这次答复覆盖多大范围**：允许会在本会话内对同一工具的同一条
        目标在 30 分钟内不再询问（`pet_permission::SESSION_GRANT_TTL_MS`，归属按会话比较）。
        写成"这一次调用"是假的——下一句同样的话就会被自动放行，而用户以为自己每次都点了。
        """
        allowed = str(decision or "") == "allow"
        if self.state == APPROVAL_ACK_CONFIRMED:
            return ("已允许：本次会话内 30 分钟，同一工具、同一条目标不再询问"
                    if allowed else "已拒绝这一次调用（这个工具已给过的允许也一并撤掉）")
        if self.state == APPROVAL_ACK_EXPIRED:
            return "这条审批已经失效（过期或已被处理），服务端没有受理这次答复"
        if self.state == APPROVAL_ACK_IDENTITY:
            return "服务端没受理：这次答复的审批身份对不上（不是你在等的这一条）"
        if self.state == APPROVAL_ACK_DISCONNECTED:
            return "连接断了，这次答复未确认是否受理（重新连上之后以服务端的审批状态为准）"
        return "这一条回执认不出来，未确认是否受理（以服务端的审批状态为准）"


def approval_ack(error: BaseException | None) -> ApprovalAck:
    """`approval.respond` 的异常 → 回执档（**按契约错误码分流**，不猜字符串）。

    五档分开的理由：用户最需要知道的是"我这一下算不算数"。

    * ``expired``：服务端明确说这条审批已经没了（`-32044` / `-32043`）；
    * ``identity_mismatch``：五维身份对不上（`-32042` / `-32041`），答复打到了别的
      作用域上，**不能**当作"批完了"；
    * ``disconnected``：传输断了/超时——这一下可能到了也可能没到；
    * ``unconfirmed``：任何别的异常（本版本不认识的回执），一样不能说受理了。
    """
    from ..harness_client.errors import RpcCode

    if error is None:
        return ApprovalAck(APPROVAL_ACK_CONFIRMED)
    if isinstance(error, HarnessRpcError):
        code = error.rpc_code
        if code in (RpcCode.APPROVAL_EXPIRED, RpcCode.APPROVAL_ALREADY_RESOLVED):
            return ApprovalAck(APPROVAL_ACK_EXPIRED, str(error))
        # `-32041` 是 `unauthorized`，跨 profile 的审批应答按 `data.reason =
        # profile_scope_denied` 也走这个码（ipc-v1 §12），所以两者同归"身份对不上"。
        if code in (RpcCode.NOT_ATTACHED, RpcCode.UNAUTHORIZED):
            return ApprovalAck(APPROVAL_ACK_IDENTITY, str(error))
    if isinstance(error, (HarnessTimeout, HarnessTransportClosed, HarnessConnectError,
                          HarnessBackpressure)):
        return ApprovalAck(APPROVAL_ACK_DISCONNECTED, str(error))
    return ApprovalAck(APPROVAL_ACK_UNCONFIRMED, str(error))


def approval_result_ack(result) -> ApprovalAck:
    """`approval.respond` 的成功回包 → 回执档（服务端说没受理就不许画成已允许）。"""
    if result is None:
        return ApprovalAck(APPROVAL_ACK_CONFIRMED)
    resolved = getattr(result, "resolved", None)
    late = bool(getattr(result, "late", False))
    audit_only = bool(getattr(result, "audit_only", False))
    if resolved is False or late or audit_only:
        if late or audit_only:
            return ApprovalAck(APPROVAL_ACK_EXPIRED, "服务端只记了迟到审计，没有受理这次答复")
        return ApprovalAck(APPROVAL_ACK_UNCONFIRMED, "服务端没有受理这次答复")
    return ApprovalAck(APPROVAL_ACK_CONFIRMED)


class HarnessUnavailable(RuntimeError):
    """助手这一侧用不上 Harness（没开引擎 / 二进制不在 / 起不来）。

    调用方必须把它当成**可见失败**：不许悄悄回落到进程内 provider。
    """


# ---------------------------------------------------------------- 配置面
def engine_mode(config) -> str:
    """这一轮用哪条引擎：显式配置 → `DSH_PET_ASSISTANT_ENGINE` → 默认 ``pipe``。

    默认**走 Harness**（R2-Wiring）：新任务不再落回进程内引擎；`off` 必须显式写出来
    （设置页的开关，或测试的 env 覆盖）。取值不认识时按默认处理——但日志会留一条，
    不静默假装用户的选择生效了。
    """
    raw = _get(config, "assistant_harness_engine", None)
    mode = _normalize_engine(raw)
    if mode is not None:
        return mode
    mode = _normalize_engine(os.environ.get(ENGINE_ENV))
    if mode is not None:
        return mode
    if raw not in (None, ""):
        log.warning("assistant_harness_engine=%r 不认识，按默认 %s 处理", raw, ENGINE_DEFAULT)
    return ENGINE_DEFAULT


def _ensure_child_process_guard() -> bool:
    """确保本进程拉起子进程时**不弹控制台窗口**（返回护栏是否生效）。

    `pet/no_console.py` 是进程级补丁（给 `subprocess.Popen` 打默认 ``CREATE_NO_WINDOW``），
    导入即生效；产品主进程靠 `pet/app.py` 的那一句 import 装上它。但**助手这一条 lane
    会在别的宿主里跑**（headless、测试、以及任何自己建 `HarnessAssistant` 的地方），
    而 stdio 形态的子进程是本 lane 自己 spawn 的——不装护栏，windowed 宿主就会看到
    Windows Terminal 弹出的小窗口（2026-11-10 取证，见模块 §约束）。

    这里显式安装而不是靠"宿主碰巧 import 过 app"：`install()` 是幂等的，非 Windows
    返回 False，重复调用零副作用。
    """
    try:
        from .. import no_console
    except Exception:  # noqa: BLE001 - 护栏装不上不该让回合起不来
        log.warning("子进程护栏导入失败（窗口可能弹出）", exc_info=True)
        return False
    try:
        return bool(no_console.install())
    except Exception:  # noqa: BLE001
        log.warning("子进程护栏安装失败（窗口可能弹出）", exc_info=True)
        return False


def _normalize_engine(raw) -> str | None:
    """一个取值 → 引擎名；`None` 表示"没有有意义的取值"（交给下一层）。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return ENGINE_PIPE if raw else ENGINE_OFF
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return ENGINE_PIPE
    if text in ("0", "false", "no", "off", "none"):
        return ENGINE_OFF
    if text in ENGINES:
        return text
    return None


#: 思考面板的展开偏好。与会话事实无关（不改正文、不改原因码、不进 journal），所以它和
#: `ui_prefs` 那三个界面键是一族；键留在本模块，因为读写两侧都只服务 Harness 回合的
#: 重建（`HarnessTurn(reasoning_expanded=…)`），写盘机关则共用 `ui_prefs.persist_bool`。
REASONING_EXPANDED_KEY = "assistant_reasoning_expanded"


def reasoning_preference(config) -> bool:
    """思考是否展开（默认**收起**；用户动手之后这一键被记住）。"""
    return bool(_get(config, REASONING_EXPANDED_KEY, False))


def set_reasoning_preference(config, expanded) -> None:
    """记住用户的思考展开偏好。只写界面状态，**不**碰会话事实。"""
    ui_prefs.persist_bool(config, REASONING_EXPANDED_KEY, expanded, "思考展开偏好")


def approval_mode(config) -> str:
    raw = str(_get_persisted_or_get(config, "assistant_harness_approval", APPROVAL_DEFAULT) or "").strip()
    return raw if raw in ("ask", "allow", "deny") else APPROVAL_DEFAULT


# ---------------------------------------------------------------------------
# 执行档（W9-EXEC-TIER）
# ---------------------------------------------------------------------------

#: 三档执行档，逐字等于 Rust `pet_permission::ExecTier` 的 `as_str`。两边是同一串字面量：
#: 命令行、记录、设置页说的必须是同一个词（守卫 `tests/test_assistant_harness_exec_tier.py`）。
EXEC_TIER_READ_ONLY = "read-only"
EXEC_TIER_WORKSPACE = "workspace"
EXEC_TIER_HOST_AUTO = "host-auto"
EXEC_TIERS = (EXEC_TIER_READ_ONLY, EXEC_TIER_WORKSPACE, EXEC_TIER_HOST_AUTO)
#: 出厂默认：**工作区协作**。Astra 的裁决（`HARNESS-V2-CAPABILITY-PLAN` F 节第 3 行）说
#: 解释器是"做代码/表格/测试时的基本工具，不该像隐藏危险开关"；旧默认是"每条命令都问、
#: 无人可答就拒"，真任务已经因此量化付过代价（`H0-D-REAL-BOUNDARY` §F、
#: `H0-D-REPEAT-RELIABILITY` §6.5：T12 三次里两次 python 被 `HG-EXEC-INTERPRETER` 拒掉，
#: 产物做完了也交不出终态）。所以默认这一档是**可见的**、写进设置页、可以立刻改回只读，
#: 而不是继续藏在 argv 里。
EXEC_TIER_DEFAULT = EXEC_TIER_WORKSPACE
#: 配置键（`pet/config.py` 出厂表与 reload 白名单里都有它）。
EXEC_TIER_CONFIG_KEY = "assistant_harness_exec_tier"
#: 交给 `pet-harness` 的 flag（`crates/pet-harness/src/main.rs`）。
EXEC_TIER_FLAG = "--exec-tier"
#: 旧写法（保留作兼容入口）。它与档位**同源**：Rust 侧
#: `PolicyConfig::exec_tier_now` 把它折成 `workspace`，两者矛盾时启动即拒绝。
LEGACY_INTERPRETER_FLAG = "--allow-interpreters"
EXEC_TIER_FROM_LEGACY_FLAG = EXEC_TIER_WORKSPACE
#: 用户可见的三个名字（设置页、能力清单、顶栏 chip/badge、诊断行共用这一份，不许各写一个）。
#:
#: 三个词按**范围**排成一条梯子：只读 → 工作区内 → 完全开放（审批的差别写在每档的
#: `mode_chip.MODE_COPY` 与设置行说明里，不再挤进名字）。2026-11-23 统一词表：此前同一个
#: 事实在顶栏叫「逐条确认」、在设置页叫「工作区协作」；而「逐条确认」同时又是写文件授权
#: 的一档（另一件事）。长度也钉住：顶栏徽标多一个字就会挤掉用户自己起的会话标题
#: （`tests/test_assistant_panel.py` 的两条省略用例在 940 档只差 10px）。
EXEC_TIER_LABELS = {
    EXEC_TIER_READ_ONLY: "只读",
    EXEC_TIER_WORKSPACE: "工作区内",
    EXEC_TIER_HOST_AUTO: "完全开放",
}


def exec_tier_copy(tier) -> str:
    """一档的后果（**用户话**）。三档都说清同一件事：这是本机进程，不是 OS 沙箱。

    `host-auto` 这一段的**范围**说法在 `docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md`
    §3.3 落地后改过一次：这一档真的放开了工作区外的读写，所以"工作区外的路径照样被拒"
    那句在它下面就成了假话。现在的写法把**放开的**（工作区外的路径）与**仍然拒的**
    （凭据目录、敏感目录、日志目录）分开说，并且留住"不是 OS 沙箱"——那是这一档唯一不能
    省的一句。用户本来就该在读到这里时知道自己换到了什么。
    """
    if tier == EXEC_TIER_READ_ONLY:
        return ("助手只能读：不写文件、不启动任何进程。你明确关掉的执行永远生效，"
                "任何审批、任何模式都不会把它打开。")
    if tier == EXEC_TIER_HOST_AUTO:
        return ("完全开放：授权范围内的读写与执行不逐项询问——能写当前工作区，也能读写工作区"
                "外的路径，并在无人值守时运行 Python / Node / 测试，连执行引擎无法拆分的写法"
                "（管道、&&、重定向）也直接执行。仍是你这台机器上的普通进程，不是 OS 沙箱："
                "用你的用户权限跑；凭据目录与系统敏感目录是硬边界，直接拒绝（不再问你一次）。")
    return ("可以写当前工作区，并运行 Python / Node / 测试（不必每条命令都问你）。"
            "仍是你这台机器上的普通进程，不是 OS 沙箱：用你的用户权限跑，工作区外的路径、"
            "敏感目录、凭据目录、私网地址照样被拒；执行引擎无法拆分的命令写法仍会问你一次。")


def launch_tier_mismatch(assistant, config) -> bool:
    """这条接线**启动时**用的执行档，与配置里现在写的还不一样吗。

    `--exec-tier` 是 `serve` 的启动参数：改了配置不会改已在跑的子进程，所以"改完要重启"
    这句话在档位上一直成立。这里只读启动 argv（`assistant.args`），不新建连接、不探针；

    判据保守：argv 里没有这个 flag（旧构建 / 手写 argv）就说"没有不一致"，不替它下结论。
    """
    args = tuple(getattr(assistant, "args", ()) or ())
    if EXEC_TIER_FLAG not in args:
        return False
    index = args.index(EXEC_TIER_FLAG) + 1
    if index >= len(args):
        return False
    started = str(args[index] or "").strip()
    try:
        wanted = exec_tier(config)
    except Exception:  # noqa: BLE001 - 读不出配置就不下结论
        return False
    return bool(started) and started != wanted


def exec_tier(config) -> str:
    """这份配置的执行档。

    **缺键 = 出厂默认**（工作区协作）；**认不出来的取值 = 只读**——和两个授权键同一口径
    （`pet/config.py` 的 `_clean_*_trust_mode`：缺键取出厂默认、脏值取最严）。把
    `"Workspace"` 这种手改值收敛成"能跑解释器"就是替用户下了一个他没说过的授权。
    """
    raw = _get_persisted_or_get(config, EXEC_TIER_CONFIG_KEY, EXEC_TIER_DEFAULT)
    text = str(raw if raw is not None else "").strip().lower()
    return text if text in EXEC_TIERS else EXEC_TIER_READ_ONLY


def exec_tier_problem(config) -> str:
    """档位这一键的**配置问题**（空串 = 没问题）。脏值不许静默变成最严档。"""
    raw = _get_persisted_or_get(config, EXEC_TIER_CONFIG_KEY, EXEC_TIER_DEFAULT)
    text = str(raw if raw is not None else "").strip().lower()
    if text in EXEC_TIERS:
        return ""
    return (f"{EXEC_TIER_CONFIG_KEY} 的取值 {raw!r} 不是三档之一，本回合按「只读」执行；"
            f"可选值是 {' / '.join(EXEC_TIERS)}。")


def exec_tier_conflict(config) -> str:
    """档位与旧写法互相矛盾时的说明（空串 = 两者一致或只有一处）。

    只读档 + `--allow-interpreters` 是**真矛盾**：一个说永远不启动进程，一个说解释器
    可以不问就跑。Rust 侧 `PolicyConfig::declare_exec_tier` 会拒绝这样的启动，所以这里
    必须提前说清，而不是让用户看到一个起不来的子进程。
    """
    if LEGACY_INTERPRETER_FLAG not in extra_args(config):
        return ""
    if exec_tier(config) != EXEC_TIER_READ_ONLY:
        return ""
    return (f"执行档是「{EXEC_TIER_LABELS[EXEC_TIER_READ_ONLY]}」，但 "
            f"{LEGACY_INTERPRETER_FLAG} 写在同一份配置里：只读档永远不启动进程，这条旧写法"
            f"无法生效，执行引擎无法启动。请检查启动参数与输入区的运行模式。")


def exec_tier_args(config, explicit=()) -> tuple[str, ...]:
    """把档位翻译成交给 `pet-harness` 的 argv（**唯一**一处翻译）。

    显式 argv 里已经写了 `--exec-tier` 就以它为准（调用方比配置更具体，和
    `HarnessAssistant` 里"显式 argv > 脚本 provider > 设置里的真实 provider"同一取向）。
    """
    stated = tuple(str(item) for item in (explicit or ()))
    if EXEC_TIER_FLAG in stated:
        return ()
    return (EXEC_TIER_FLAG, exec_tier(config))


#: 产物档**不收**的字段，与 Rust `parse_verify_spec` 的拒绝清单同源
#: （`crates/pet-harness/src/lib.rs`：`command` / `expectExitCode` / `expectFile` /
#: `expectDigest` / `cwd`）。多出来的一条是 `artifacts`：那一档的期望来自 Harness
#: 自己记的"这一回合写了什么"，用户塞一份清单进去只会得到"声明了、其实没被用"。
VERIFY_ARTIFACT_FORBIDDEN = ("command", "cwd", "expectExitCode", "expectFile",
                             "expectDigest", "artifacts")


def _artifacts_spec(raw):
    """产物档写法 → `{"mode": "artifacts"}`（JSON 对象一种形态，只有这里解析）。"""
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ValueError(
            "verification 的 JSON 对象写法解不开（产物档请写 {\"mode\": \"artifacts\"}）"
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError('verification 的产物档要写成 JSON 对象：{"mode": "artifacts"}')
    mode = payload.get("mode")
    mode_text = "" if mode is None else str(mode).strip().lower()
    if not mode_text:
        raise ValueError(
            'verification.mode 不能省：JSON 对象写法只用于产物档，请写 {"mode": "artifacts"}；'
            '命令档请直接写 JSON 数组（["cmd","/c","pytest"]）或一行命令')
    if mode_text != VERIFY_MODE_ARTIFACTS:
        raise ValueError(
            f'verification.mode 只认 "{VERIFY_MODE_ARTIFACTS}"，收到 {str(mode)!r}；'
            '命令档请直接写 JSON 数组（["cmd","/c","pytest"]）或一行命令')
    for field in VERIFY_ARTIFACT_FORBIDDEN:
        # `null` 等于没写（与 Rust 侧 `map(|f| !f.is_null())` 同一口径）。
        if payload.get(field) is not None:
            raise ValueError(
                f"verification.{field} 不能和 mode \"{VERIFY_MODE_ARTIFACTS}\" 一起写："
                f"那一档的判据是执行引擎自己记的这一回合写下的文件，提交里给不出期望"
                f"（给了也不会被用），所以这里**具名拒绝**而不是静默丢掉")
    return {"mode": VERIFY_MODE_ARTIFACTS}


def verification_spec(text, workspace):
    """一条验证声明 → Harness 的 `verifySpec`（**两种档位、一处解析**）。

    命令档（真的去跑一次进程，不是自述）：JSON 数组（`["cmd","/c","type","a.txt"]`，
    路径带空格也安全）或普通命令行 → ``{"command": [...], "cwd": ..., "expectExitCode": 0}``。

    产物档（W58：这一档原来没有配置落点）：写 ``artifacts`` 这个词，或写
    ``{"mode": "artifacts"}`` → ``{"mode": "artifacts"}``。两者都是那一项
    `assistant_harness_verify`，序列化也还是这一个函数——**没有第二套配置面**。
    提交里带 `command`/`cwd`/`expectExitCode`/`expectFile`/`expectDigest`/`artifacts`
    一律具名拒绝（见 `VERIFY_ARTIFACT_FORBIDDEN`）。

    没有验证就没有"完成"——`completed` 的合同要求 `verificationId`（L2/V5），
    所以这里返回 ``None`` 时调用方必须接受"这一轮不会被判完成"。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        return _artifacts_spec(raw)
    if raw.lower() == VERIFY_MODE_ARTIFACTS:
        return {"mode": VERIFY_MODE_ARTIFACTS}
    if raw.startswith("["):
        try:
            command = json.loads(raw)
        except ValueError as exc:
            raise ValueError("verification must be a JSON array or a command line") from exc
        if not isinstance(command, list) or not command:
            raise ValueError("verification JSON must be a non-empty array")
    else:
        command = shlex.split(raw, posix=(not platform_facts.is_windows()))
    return {
        "command": [str(item) for item in command],
        "cwd": str(workspace),
        "expectExitCode": 0,
    }


class VerifyConfigError(ValueError):
    """`assistant_harness_verify` 写坏了：**提交必须被拒**，不许退化成"没有判据"。

    为什么单独一类（W30-N07 裁决 §4/§6）：这一档与"没有判据"在收口上是两件事——
    *没有判据*是合法的（Harness 走第五态 `delivered_unverified`），*写坏了*是一条配置
    错误。让写坏的那一份落到 ``None``，等于让那个中性终态替用户吞掉一个错，而且表面上
    所有"没有判据"的用例都会通过。所以它抛出：调用方（`harness_lane._dispatch`）当场
    说清哪里写坏了、这一轮**不提交**。
    """


def verification_default(config, workspace):
    """这一轮"怎么算做成"（`assistant_harness_verify` 的四态，**只有一处判据**）。

    1. **显式命令**（`["cmd","/c","pytest"]` 或一行命令）→ 那个 spec，原样保留：
       用户写下的判据就是判据。
    2. **显式产物档**（`artifacts` 或 `{"mode": "artifacts"}`）→
       ``{"mode": "artifacts"}``：Harness 核对这一回合**自己记下的**那些产物还在、
       字节还是那一刻读回的那份、结构完整，并在收口时带着「产物已核对（未做功能检查）」
       这句话（那一档没有跑任何功能检查）。
    3. **缺省 / 空白 / 显式 off**（`off`/`none`/`false`/`0`/`no`，不分大小写）→
       ``None``：**这一轮不声明 VerifySpec**。这不是"失败"，也不是"没有验证"——
       Harness 按"提交里没有判据"收口成第五态 `delivered_unverified`（已答复、未独立
       核验），界面照那个口径说。
    4. **畸形声明**（JSON 写坏了、引号没闭合、`mode` 认不出、产物档带了别的档的字段）
       → 抛 :class:`VerifyConfigError`：**不许**返回 ``None`` 后继续。

    口径变更（2026-11-17，W30-N07 裁决 §4）：删掉"缺省就补 ``{"mode":"artifacts"}``"
    这条规则。理由有两条，都不是风格问题：

    * **产品最清楚判据是谁给的**。补成默认 spec 之后，"用户显式声明的 artifacts"
      与"产品替用户猜的 artifacts"在提交里长得一模一样，这个区别就再也找不回来了；
    * **Harness 收到显式 artifacts 就必须把它当约束**。若入口看见零产物就跳过验证，
      恰好会放过那些**应当失败**的情况。

    所以只有**显式声明** artifacts 或命令判据才进相应验证路径，产品侧**不**新增
    第二套"自动猜需要 artifacts"的策略（裁决 §4 末句）。
    """
    try:
        raw = _get(config, "assistant_harness_verify", "")
    except Exception:  # noqa: BLE001 - 配置替身读不出这一键时按"没配"处理
        raw = ""
    text = str(raw or "").strip()
    if not text or text.lower() in VERIFY_OFF_VALUES:
        return None
    try:
        return verification_spec(text, workspace)
    except (ValueError, TypeError) as exc:
        log.warning("assistant_harness_verify 写坏了（这一轮不提交）", exc_info=True)
        raise VerifyConfigError(
            f"assistant_harness_verify 写坏了：{exc}。这一轮**没有提交**——"
            f"把这一项改成一行命令或 JSON 数组（例如 [\"cmd\",\"/c\",\"exit\",\"0\"]）、"
            f"请检查配置文件中的验证判据。"
            f"原值：{text[:200]!r}"
        ) from exc


def provider_cli(config) -> tuple[tuple[str, ...], dict[str, str]]:
    """现行 provider 设置 → Harness 的 provider 参数与子进程环境（**凭据只走 env**）。

    助手一直与 AI 对话共用同一份服务商配置（`chat_settings().active_config`）；Harness
    要成为新任务的默认引擎，就必须由这里把"用哪个模型、连哪个端点"交过去。它**没有**
    可回落的后备：A11 之后"既没点名 `--provider`、也没点名 `--script`"的启动会被直接
    拒绝（`main.rs` 的 `no model backend`），不再有一段占位脚本替谁跑一轮。所以这一层
    把后端说完是必须的，不是"省一句也行"。

    返回 ``(args, env)``：`args` 只含端点与模型名，密钥放进 `env[PROVIDER_KEY_ENV]`。
    没有配置 provider 时返回 ``((), {})``——调用方据此**可见地失败**，不猜、不回落。
    模型能力声明不自洽时这一段**不带能力参数**返回，拒绝理由见 :func:`provider_cli_detail`
    （提交侧必须把它说出来，见 `HarnessAssistant.submit_refusal`）。
    """
    args, env, _refusal = provider_cli_detail(config)
    return args, env


#: 模型能力事实在 `pet-harness` 上的三个参数名（与 Rust 侧 `--help` 逐字一致）。
CONTEXT_WINDOW_FLAG = "--context-window"
MAX_OUTPUT_TOKENS_FLAG = "--max-output-tokens"
MAX_TOKENS_FLAG = "--max-tokens"
CAPABILITIES_FLAG = "--capabilities"

#: 工作区身份在 `pet-harness` 上的参数名（与 Rust 侧 `--help` / `build_config` 逐字一致）。
WORKSPACE_ID_FLAG = "--workspace-id"

#: 思考档位在 `pet-harness` 上的参数名（`crates/pet-harness/src/main.rs`：
#: ``--reasoning-effort none|low|medium|high``）。**不传这个参数 = `Unspecified`**，
#: 那条请求体与接线之前逐字节相同。
REASONING_EFFORT_FLAG = "--reasoning-effort"
#: 这一档存在**扁平配置键**里（同一层的既有例子是 `chat_auto_compact`）；空串 =
#: 自动（不表态，命令行不带这个参数）。
REASONING_EFFORT_CONFIG_KEY = "chat_reasoning_effort"
#: 允许的取值（与 `model_caps.EFFORT_LEVELS` 是同一组字，两者都对着 Rust 侧那份拼写）。
REASONING_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

#: 认证方式在 `pet-harness` 上的参数名（`crates/pet-harness/src/main.rs` 的
#: ``--auth-mode bearer|none``）。**不带这个参数 = `bearer`**，所以带密钥的旧连接 argv
#: 与接线之前逐字节相同。
AUTH_MODE_FLAG = "--auth-mode"
#: 连接文档里 ``connections[].authMode`` 的两个拼写（与 Rust 侧 `AuthMode::ALL` 同一组）。
AUTH_MODES = ("bearer", "none")
#: 缺省那一种：文档里没有这一格就是它（不写进文档、不写进 argv）。
AUTH_MODE_BEARER = "bearer"
#: 本机引擎那一档：不读钥匙串、不传 `--api-key-env`、子进程环境里没有 key，于是请求
#: （列表与每一轮）都不带任何凭据头。只有 OpenAI 兼容那一种适配器兑现得了它，另外三种
#: 由 Rust 侧在构造提供者时拒绝（`FactoryError::UnsupportedAuthMode`）。
AUTH_MODE_NONE = "none"

#: 记忆注入开关在 `pet-harness` 上的参数名（`crates/pet-harness/src/main.rs` 的
#: ``--memory on|off``）。**不带这个参数 = 开**：所有在这条接线之前起的连接 argv 与
#: 行为都逐字节不变，旧连接不会因为升级而突然失去记忆。
MEMORY_FLAG = "--memory"
#: 关掉时唯一要带的值。
MEMORY_OFF = "off"


def memory_args(config) -> tuple[str, ...]:
    """把用户既有的「对话记忆」开关翻译成交给 `pet-harness` 的 argv（**唯一**一处）。

    这个开关不是新设置行：它就是 `chat_memory_enabled`。产品侧一直只用它门控
    `harness_context` 里那几段（角色命中 / 纪要），而引擎侧的记忆注入是**另一条路**
    （`pet-harness` 从同一个 store 读 user/workspace/persona），所以只关产品侧那几段
    会留下引擎那一份继续进 system。这里把同一个值声明给引擎：关 = 不带记忆源，
    system 里也就没有记忆段；开 = 什么都不带，argv 与旧连接一致。

    值只有「关」才写：缺省即开，这是旧连接兼容的落点。显式 argv 是否已经点名
    `--memory` 由调用方判（`HarnessAssistant` 在追加前查一次），这一层只做翻译。
    """
    if config is None:
        return ()
    return () if harness_context.history_memory_enabled(config) else (MEMORY_FLAG, MEMORY_OFF)


def auth_mode_of(stated) -> tuple[str, str]:
    """连接文档里的 ``authMode`` → ``(模式, 拒绝理由)``；理由空串 = 可以用。

    没有这一格 = ``bearer``（旧文档一字不变）。**不四舍五入**：读成 `bearer` 是把用户刚
    说"别发"的凭据照发，读成 `none` 是把要用的凭据停掉（`contracts/config.md` §6.1）。
    服务端保存时就拒过别的拼写，走到这里说明文档被手改过——那就把理由说出来，别让这一轮
    带着一个谁都读不懂的开关起进程。
    """
    raw = str(stated or "").strip().lower()
    if not raw:
        return AUTH_MODE_BEARER, ""
    if raw in AUTH_MODES:
        return raw, ""
    return "", (
        f"这条连接的认证方式写着「{raw}」，只认 {' / '.join(AUTH_MODES)} 两种。"
        "回「模型与连接」页重选一次；或者把这一格删掉（删掉就是带密钥）")


#: Rust 当前真正发送思考档位的协议（线协议与产品配置短名同列）。
REASONING_EFFORT_PROTOCOLS = ("openai_chat", "openai_responses", "openai", "responses")
#: 旧 ``ProviderConfig.reasoning_effort`` 的合法取值（旧引擎只写这三档）。
LEGACY_REASONING_EFFORT_LEVELS = ("low", "high", "max")


def reasoning_effort_protocol_supported(protocol) -> bool:
    """这条协议在 Rust 侧会不会真的发送 ``reasoning_effort``（UI 可复用的唯一判断）。

    空串 = 调用方没有给协议（老调用/未知），保持兼容放行；非空只认 OpenAI 两种协议
    （线协议 ``openai_chat`` / ``openai_responses`` 与配置短名 ``openai`` / ``responses``）。
    Anthropic / Gemini 适配器当前明确丢弃 effort，返回 ``False``。
    """
    text = str(protocol or "").strip().lower()
    return not text or text in REASONING_EFFORT_PROTOCOLS


def _active_provider_config(config):
    try:
        return getattr(config.chat_settings(), "active_config", None)
    except Exception:  # noqa: BLE001 - 读不到设置 = 没有旧兼容字段
        return None


def _reasoning_effort_protocol(config, protocol) -> str:
    text = str(protocol or "").strip().lower()
    if text:
        return text
    provider = _active_provider_config(config)
    return str(getattr(provider, "protocol", "") or "").strip().lower()


def _flat_reasoning_effort_value(config) -> tuple[bool, str]:
    """扁平键 → (键是否取到了非 ``None`` 值, 归一后的值)。"""
    raw = _get(config, REASONING_EFFORT_CONFIG_KEY, None)
    if raw is None:
        return False, ""
    return True, str(raw).strip().lower()


def _flat_empty_is_explicit(config) -> bool:
    """“自动”空串是用户写下的还是默认填充：只在有旧 thinking 兼容位需要裁决时调用。"""
    explicit = getattr(config, "_explicit_keys", None)
    if isinstance(explicit, set) and REASONING_EFFORT_CONFIG_KEY in explicit:
        return True
    path = getattr(config, "path", None)
    if path is None:
        return True  # 最小配置替身：get(..., None) 取到 "" 说明键本身在场
    try:
        raw_disk = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(raw_disk, dict) and REASONING_EFFORT_CONFIG_KEY in raw_disk


def _legacy_reasoning_effort(config) -> str | None:
    """旧 ``chat.providers.*.thinking`` / ``reasoning_effort`` 的只读兼容解析。

    * ``disabled`` → ``"none"``（老用户关掉的思考不能在 Harness 下被重新打开）；
    * ``enabled`` → 旧 ``reasoning_effort`` 里合法的显式值（``low/high/max``）；
    * ``auto`` / 缺失 → ``None``（沿用新“自动=不传”语义）。
    """
    provider = _active_provider_config(config)
    if provider is None:
        return None
    thinking = str(getattr(provider, "thinking", "auto") or "auto").strip().lower()
    if thinking == "disabled":
        return "none"
    if thinking == "enabled":
        effort = str(getattr(provider, "reasoning_effort", "") or "").strip().lower()
        return effort if effort in LEGACY_REASONING_EFFORT_LEVELS else None
    return None


def _configured_reasoning_effort(config) -> str:
    """扁平键优先；用户从未显式设置时才读旧 provider 兼容位（只读，不写盘）。"""
    present, flat = _flat_reasoning_effort_value(config)
    if flat:
        return flat
    legacy = _legacy_reasoning_effort(config)
    if legacy is None:
        return ""
    if not present:
        return legacy
    return "" if _flat_empty_is_explicit(config) else legacy


def reasoning_effort_level(config, declaration=None, model_id="", *, provider="",
                           base_url="", protocol="") -> str | None:
    """Return the configured level when supported, or ``None`` for no flag.

    ``None`` = 不带 ``--reasoning-effort``（端点默认思考行为）；``"none"`` = 明确关闭思考。
    ``protocol`` 是本次真实启动协议（线协议或短名）：Anthropic / Gemini 当前不发 effort，
    直接返回 ``None``，目录档位声明不改变这一事实。
    """
    from . import model_caps, model_catalog

    if not reasoning_effort_protocol_supported(
            _reasoning_effort_protocol(config, protocol)):
        return None
    model_id = str(model_id or "")
    if declaration is None:
        declaration, saved_model, saved_base_url = _saved_launch_identity(config)
        model_id = model_id or saved_model
        base_url = base_url or saved_base_url
    if not base_url:
        active = _active_provider_config(config)
        base_url = str(getattr(active, "base_url", "") or "")
    provider_key = str(provider or "").strip().casefold()
    if not provider_key:
        provider_key = model_catalog.provider_for_base_url(base_url)
    resolved = resolve_launch_facts(
        declaration, model=model_id, base_url=base_url, provider_id=provider_key)
    configured = _configured_reasoning_effort(config)
    # 精确 (provider, model) 的目录档位已经并进 resolved；不再把裸 model_id 交给
    # `model_caps` 的跨 provider 目录兜底（自定义网关同名模型不套官方档位）。
    return model_caps.reasoning_effort_for(resolved, configured, "", provider="")


def reasoning_effort_arg(config, declaration=None, model_id="", *, provider="",
                         base_url="", protocol="") -> tuple[str, ...]:
    """Return the model's selected/default effort startup argument."""
    level = reasoning_effort_level(
        config, declaration, model_id, provider=provider, base_url=base_url,
        protocol=protocol)
    if level is None:
        return ()
    return (REASONING_EFFORT_FLAG, level)


def workspace_identity_args(config, workspace=None, root=None) -> tuple[str, ...]:
    """工作区身份 → `--workspace-id` 的那一段；**取不到就不传**。

    为什么必须有这一段：`memory.remember` 的缺省 scope 是 `workspace`，而 Harness 在
    `HarnessConfig.workspace_id` 为空时直接回 `Refused{scope_not_owned}`
    （`crates/pet-harness/src/lib.rs` 的 `HarnessMemoryPropose`）——模型唯一还能写的
    session scope 又永不被注入。于是不传这个参数，对模型来说"记住这个项目"是一条死路：
    它调一次、被拒一次，永远学不会这个项目的事。

    值只有**一个**来源，而且**先查登记表**：`:func:`pet.assistant.workspace_registry.
    launch_workspace_id`` 以 `mode=ro` 只读打开**这条连接自己要用的那个 store**（先例
    `_connection_launch_facts`，同一个库、同一种打开方式；`root` 不给时才退回配置默认库），
    命中工作区登记表就用**登记的身份**；没有登记表可读、或者这个目录还没登记，才用
    `pet.assistant.harness_config._derived_workspace_id` 的派生——那是"首次登记可兼容采纳"
    的那一个值，出厂状态也就是它。**登记过以后不再回退到派生**：回退就是同一个目录两个
    id、记忆写进去读不回来。

    为什么可以读 store 而不是回读文档：执行文档确实只能从**活连接**上读（`config.get`），
    而拼 argv 时还没有连接；但登记表就躺在 store 的 `config_documents` 里，只读打开不需要
    活进程（`_connection_launch_facts` 早就这么读连接目录了）。Rust 侧
    `pet_kernel::paths::display_path` 对 `--workspace` 做的就是"能 canonicalize 就用
    canonicalize 的结果，否则原样"，:func:`_canonical_workspace_path` 与它同一口径，
    所以两条路的输入是同一串字符。

    取不到工作区根、或取不出身份时返回空元组：**保持接线之前的行为**，宁可让模型收到
    `scope_not_owned`（那是一条诚实的拒绝），也不编一个 id 把记忆写进别人的工作区。
    """
    raw = workspace if workspace is not None else _default_workspace(config)
    workspace_root = str(raw or "").strip()
    if not workspace_root:
        return ()
    # 查哪一个库：调用方（`provider_cli_detail` / `HarnessAssistant`）显式给了 store 就用它。
    # 用配置默认库去查一条指向别的库的连接，会把另一个工作区的身份塞进这条连接——模型于是
    # 在那个库里用别人的记忆分区写行。
    store = Path(str(root)) if root is not None else harness_root(config)
    try:
        # 延迟导入：`harness_config` 在函数内部才 import 本模块（`mirror_launch_keys`），
        # 两个模块在模块级互相 import 会成环。
        from .workspace_registry import launch_workspace_id

        workspace_id, _source = launch_workspace_id(
            store, _canonical_workspace_path(workspace_root)
        )
        workspace_id = str(workspace_id or "").strip()
    except Exception:  # noqa: BLE001 - 取不出身份 = 没有身份（不猜）
        return ()
    if not workspace_id:
        return ()
    return (WORKSPACE_ID_FLAG, workspace_id)


def _canonical_workspace_path(root: str) -> str:
    """工作区根的规范拼写，与 Rust `pet_kernel::paths::display_path` 同一口径。

    即 `crates/pet-kernel/src/paths.rs`：能 canonicalize 就用 canonicalize 的结果、
    否则原样；然后去掉 verbatim 前缀并把分隔符统一成**正斜杠**。只做"同一串字符"这件事，
    不做新的身份计算。

    这一段必须存在，而且必须逐字对齐：`describe.workspaceRoot`（也就是执行文档里的
    `canonicalPath`，`_derived_workspace_id` 的输入）就是正斜杠形态。实测（2026-11-16，
    `pet-harness serve --workspace C:\\…\\sub\\..\\workspace` →
    `runtime.describe.workspaceRoot`）返回的是 `C:/…/workspace`：拿 `str(Path(...))` 的
    反斜杠形态去哈希，得到的是**另一个**工作区身份。
    """
    path = Path(str(root)).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        resolved = path
    return str(resolved).replace("\\", "/")



#: 输出上限**由 Harness 派生**（AUTO-MODEL Task A）：产品只声明它真的知道的事实，缺哪一项
#: 就交给 `pet_providers::limits`——那边是唯一一处派生（`derived_output`：窗口的四分之一，
#: 封顶 8192，并记 `outputDerived`）。产品侧不再自己算一遍：两份算法早晚会漂，而用户看到的
#: 数字必须和真的发出去的那个一致。


def _catalog_provider_key(base_url="", provider_id="") -> str:
    """(base_url, 可选显式 provider) → 目录 provider id；认不出就是空串（不猜）。"""
    explicit = str(provider_id or "").strip().casefold()
    if explicit:
        return explicit
    from . import model_catalog

    try:
        return model_catalog.provider_for_base_url(str(base_url or ""))
    except Exception:  # noqa: BLE001 - 目录读不出来 = 没有目录默认
        return ""


def _catalog_launch_facts(model="", *, base_url="", provider_id="") -> dict[str, Any]:
    """精确目录默认；未知 provider 只保留已确认 DeepSeek 型号的适配器默认。

    自定义网关不让裸 id 继承官方目录；只有已确认的三个 DeepSeek 精确 id 可以使用
    适配器默认。其它模型在 provider 未知时保持未声明。
    """
    from . import model_catalog

    provider_key = _catalog_provider_key(base_url, provider_id)
    model_id = str(model or "").strip()
    if not model_id:
        return {}
    try:
        facts = (model_catalog.facts_for(provider_key, model_id) if provider_key
                 else model_catalog.adapter_facts_for_id(model_id))
    except Exception:  # noqa: BLE001 - 目录缺失/读坏 = 没有声明
        return {}
    return dict(facts) if isinstance(facts, Mapping) else {}


def resolve_launch_facts(
    declaration=None,
    *,
    model="",
    base_url="",
    provider=None,
    provider_id="",
    legacy_limits=False,
) -> dict[str, Any]:
    """统一启动模型事实解析：**用户覆盖 > 已保存连接/provider 事实 > 精确目录默认**。

    * ``user`` / ``user-config`` 来源的既有事实永远不被更软的来源覆盖（硬度由
      :func:`_saved_fact_rank` 给出：user-config/user 3 > provider/显式值 2 > catalog 1）；
    * 已保存连接上的 ``provider`` 事实（以及可选的旧 ``provider.context_window`` /
      ``provider.max_output_tokens``）压过目录；
    * 目录只按精确 ``(provider, model)`` 补空缺（provider 由 ``base_url`` 或显式
      ``provider_id`` 决定；认不出就什么都不补）。

    ``legacy_limits`` 由调用方按“这条旧配置还属于同一个模型”判断后才打开：换模型时
    上一只模型的窗口/输出不许跟过来。保留未知与显式不支持——这里只做事实合并，
    不把 ``unknown`` 改写成 ``false``。
    """
    from . import model_caps

    saved: dict[str, Any] = dict(declaration) if isinstance(declaration, Mapping) else {}
    for key in (model_caps.CONTEXT_WINDOW_KEY, model_caps.MAX_OUTPUT_TOKENS_KEY):
        if key in saved and model_caps.limit_value(saved, key) is None:
            saved.pop(key, None)
    if legacy_limits and provider is not None:
        for key, attr in (
            (model_caps.CONTEXT_WINDOW_KEY, "context_window"),
            (model_caps.MAX_OUTPUT_TOKENS_KEY, "max_output_tokens"),
        ):
            if key in saved:
                continue
            value = model_caps.declared_limit(getattr(provider, attr, None))
            if value is not None:
                saved[key] = {"value": value, "source": model_caps.SOURCE_PROVIDER}
    model_id = str(model or getattr(provider, "model", "") or "").strip()
    url = str(base_url or getattr(provider, "base_url", "") or "").strip()
    catalog = _catalog_launch_facts(model_id, base_url=url, provider_id=provider_id)
    if not catalog:
        return saved
    merged = dict(saved)
    for key, fact in catalog.items():
        if key not in merged or _saved_fact_rank(merged.get(key)) < 1:
            merged[key] = dict(fact)
    return merged


def _saved_fact_rank(entry) -> int:
    """既有事实在启动解析里的硬度：user/user-config > provider/显式值 > catalog 默认。

    ``source=absent`` / 未声明型的 ``unknown``（新加模型那三格）是最软的 0：
    精确目录默认可以补上；裸布尔 / 裸列表 / 裸数值（老文档里常见的写法）是显式
    保存过的值，按 provider 事实处理（2），不能被目录默认盖掉。
    """
    from . import model_caps

    if entry is None:
        return 0
    if not isinstance(entry, Mapping):
        return 2
    source = str(entry.get("source") or "").strip().lower()
    if source in (model_caps.SOURCE_USER, model_caps.SOURCE_USER_CONFIG):
        return 3
    if source == model_caps.SOURCE_PROVIDER:
        return 2
    if source == model_caps.SOURCE_CATALOG:
        return 1
    state = str(entry.get("state") or "").strip().lower()
    if source == model_caps.SOURCE_ABSENT:
        if state in ("", model_caps.STATE_UNKNOWN):
            return 2 if entry.get("value") is not None else 0
        return 2
    if state == model_caps.STATE_UNKNOWN:
        return 0
    if entry.get("value") is not None or state in (
        model_caps.STATE_SUPPORTED, model_caps.STATE_UNSUPPORTED,
    ):
        return 2
    return 0


def _model_limits(provider, declaration=None, *, selected=None, model=None,
                  base_url=None) -> tuple[
    tuple[str, ...], str, dict[str, Any]
]:
    """声明的模型能力 → ``(argv 片段, 拒绝理由, 事实)``；理由空串 = 可以照此提交。

    契约（AUTO-MODEL Task A 之后，与 `pet-harness` 的 `Declarations` 同一套）：

    * **窗口是模型事实**。来源包括用户声明、服务商接口（``GET /models``）和内置目录；
      优先级统一由 :func:`resolve_launch_facts` 解析（用户/连接事实 > 精确目录默认，
      老 ``provider.context_window`` / ``provider.max_output_tokens`` 即使 facts 只有
      档位也继续生效）。Python 只传已知值，缺窗口时交给 Harness 解析。
    * **输出上限不必填**。文档里有就带上（``--max-output-tokens``），没有就**不带这个参数**：
      Harness 按 ``derived_output(窗口)`` 派生并记 ``outputDerived``。产品不再自己补一个数字
      ——同一个规则只能有一处实现，否则"界面说 8192、实际发出去 4096"这种漂移没人挡得住。
    * **连窗口都没有** → 不拒绝：窗口可能只是文档还没跟上，Harness 启动时会现场向接口要
      一次（``GET /models``），要不到由它拒绝并点名窗口（不猜）。文档里声明的输出上限照样
      传下去（Harness 接受"只有上限"的部分声明，窗口可以来自接口）。
    * **输出上限必须严格小于上下文窗口**（`declared >= window` 都拒绝，含相等；与
      Rust `config_service` 同口径）→ 拒绝：那是模型事实写错了，不是能裁的东西。
    * **用户偏好只在用户真的设过时生效**。``max_tokens`` 的默认值（2048）是**旧引擎**的
      出厂值，不是用户偏好；把它当 ``--max-tokens`` 传下去就等于给 Harness 装了一个用户
      看不见的输出上限。只有 ``max_tokens_explicit`` 为真时才算偏好，且超过可用额度时按额度
      裁小、把"由 X 调为 Y"写进 ``notes``（可见记录，不是只在日志里）。
    """
    from ..chat.models import _declared_limit
    from . import model_caps

    saved = selected if isinstance(selected, Mapping) and selected else None
    if declaration is None and saved is not None:
        selected_facts = saved.get("facts")
        if isinstance(selected_facts, Mapping):
            declaration = selected_facts
    provider_model = str(getattr(provider, "model", "") or "").strip()
    saved_model = str(saved.get("model") or "").strip() if saved else ""
    model_id = str(
        model if model is not None else (saved_model or provider_model)
    ).strip()
    url = str(
        base_url if base_url is not None
        else ((saved.get("base_url") if saved else "") or getattr(provider, "base_url", "") or "")
    ).strip()
    # 旧聊天配置的窗口/输出仍是 provider 层的模型事实：同一模型（且不是带内联密钥的
    # 临时设置）继续生效；换了模型就不能继承上一只模型的数。
    same_model = bool(saved_model) and provider_model == saved_model
    use_legacy = saved is None or (same_model and not getattr(provider, "api_key", ""))
    resolved = resolve_launch_facts(
        declaration, model=model_id, base_url=url, provider=provider,
        legacy_limits=use_legacy)
    window = model_caps.limit_value(resolved, model_caps.CONTEXT_WINDOW_KEY)
    declared = model_caps.limit_value(resolved, model_caps.MAX_OUTPUT_TOKENS_KEY)
    preference = None
    if bool(getattr(provider, "max_tokens_explicit", False)):
        preference = _declared_limit(getattr(provider, "max_tokens", None))
    facts: dict[str, Any] = {
        "contextWindow": window,
        "maxOutputTokens": declared,
        "effectiveOutput": declared,
        "effectiveMaxTokens": None,
        "outputDerived": declared is None,
        "preferenceClippedFrom": None,
        "notes": (),
    }
    if window is None:
        # 文档里没有窗口：**不是**产品的拒绝点。窗口可能只是文档还没跟上（保存时探测失败、
        # 模型是新加的），而 Harness 启动时会现场向接口要一次（GET /models）；要不到它自己
        # 拒绝，并且说的就是"缺窗口"（不猜）。产品唯一能确定错的，是下面那条输出上限
        # 不小于窗口的拒绝。
        facts["effectiveOutput"] = None
        args: tuple[str, ...] = ()
        if declared is not None:
            args += (MAX_OUTPUT_TOKENS_FLAG, str(declared))
            # 只在这一个"以前会被拒"的形态下说一句：用户声明过上限、窗口还没到。什么都没
            # 声明的出厂形态一个字都不说（那一轮由 Harness 自己回话，不需要产品旁白）。
            facts["notes"] = (
                "上下文窗口还没有：这一轮由 Harness 现场向服务商接口要（GET /models）；要不到会"
                "拒绝这一轮并说明缺的是窗口——产品不替你猜一个。输出上限不需要你填，它会按窗口"
                "自动派生",
            )
        return args, "", facts
    if declared is not None and declared >= window:
        facts["effectiveOutput"] = None
        # Astra P1-3：普通模型页**已经没有**「最大输出」输入框（Task B），所以不许再把
        # "改小模型最大输出"当成用户可执行的一步。这里只说清是**哪一份来源**的事实冲突
        # + 用户真的做得到的动作（重新识别/刷新模型事实，或只覆盖上下文窗口）。
        # 与 Rust `config_service` 同口径：输出上限必须严格小于窗口（相等也拒）。
        if declared > window:
            return (), (
                f"这个模型的事实自相矛盾：输出上限必须小于上下文窗口；来源报告的输出上限"
                f"（{compact_tokens(declared)}）比上下文窗口（{compact_tokens(window)}）还大，"
                "一次回答装不进一个窗口。请到「模型」页点「获取模型」重新识别一次；"
                "产品不会替你改这两项，也不会假装已自动修正"), facts
        return (), (
            f"这个模型的事实自相矛盾：输出上限必须小于上下文窗口；来源报告的输出上限"
            f"（{compact_tokens(declared)}）与上下文窗口（{compact_tokens(window)}）相同，"
            "一次回答装不下这么多输出。请到「模型」页点「获取模型」重新识别一次；"
            "产品不会替你改这两项，也不会假装已自动修正"), facts
    notes: list[str] = []
    if declared is None:
        notes.append(
            f"这次请求的输出上限由 Harness 按窗口 {compact_tokens(window)} 自动派生"
            "（窗口的四分之一，封顶 8.2k），不是你声明的模型事实")
    usable = min(window, declared) if declared is not None else window
    effective_preference = preference
    if preference is not None and preference > usable:
        effective_preference = usable
        facts["preferenceClippedFrom"] = preference
        # 复审 P1：这段原文会上气泡悬停，所以里面的数字也走屏上那把紧凑尺；
        # `preferenceClippedFrom` / `effectiveMaxTokens` 存的仍是精确整数。
        notes.append(
            f"「最大输出 Token」由 {compact_tokens(preference)} 调为 {compact_tokens(usable)}："
            f"这一轮能用的输出额度是 {compact_tokens(usable)}"
            f"（声明的窗口 {compact_tokens(window)} 取小），一次回答装不下更多")
    args: tuple[str, ...] = (CONTEXT_WINDOW_FLAG, str(window))
    if declared is not None:
        args += (MAX_OUTPUT_TOKENS_FLAG, str(declared))
    if effective_preference is not None:
        args += (MAX_TOKENS_FLAG, str(effective_preference))
    facts["effectiveMaxTokens"] = effective_preference
    facts["notes"] = tuple(notes)
    return args, "", facts


def model_limit_facts(provider) -> dict[str, Any]:
    """给界面和诊断解释传入的旧聊天配置，不读取连接目录。

    走与启动相同的 :func:`resolve_launch_facts`：旧 ``provider.context_window`` /
    ``max_output_tokens`` 与精确 ``(provider, model)`` 内置目录默认都算进来。

    ``effectiveOutput`` 记录已知窗口下声明的输出上限，
    ``notes`` 说明由 Harness 派生输出或裁小用户偏好的情况。
    """
    _args, _refusal, facts = _model_limits(provider)
    return facts


def _connections_document(root):
    """已提交的 `harness.connections` 文档（**一次**只读）。

    三种回答必须分得开，否则"还没有目录"会被当成"目录里什么都没有"：

    * ``None`` —— 还没有库文件、或者库里还没有这一行（全新安装 / 从没保存过）；
    * ``dict`` —— 读到的那份文档；
    * 其它（JSON 能解但不是对象）**原样返回**，由调用方按自己的口径拒绝——这一层不替
      调用方猜"它不是对象算不算没有"。

    这份文档是"角色引用哪条连接、那条连接用哪个凭据条目"的唯一来源。今天有两个读者：
    主模型自己要起的那个模型（`_connection_launch_facts`）与**每个已配置角色**的连接
    （`role_credential_env`）。两者读同一份、同一次读——多一个读点就多一个"设置页说的"
    与"真正拿到的"分叉的机会（H0-F04 的教训）。

    sqlite / JSON 的错误**照常抛**：调用方要么把它变成一句可见的拒绝
    （`_connection_launch_facts`），要么明确地"这一代不注入角色密钥"（角色那条路）。
    """
    import sqlite3

    database = Path(root) / "harness.sqlite3"
    if not database.is_file():
        return None
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT document FROM config_documents WHERE namespace = ?",
            ("harness.connections",),
        ).fetchone()
    if row is None:
        return None
    return json.loads(row[0])


def _connection_launch_facts(root) -> dict[str, object]:
    import sqlite3

    if not (Path(root) / "harness.sqlite3").is_file():
        return {}
    try:
        document = _connections_document(root)
        if document is None:
            return {}
        reference = document.get("assistantModelRef") or {}
        for entry in document.get("connections") or []:
            if entry.get("connectionId") == reference.get("connectionId"):
                # 能力声明（H0-W63）：同一次读里带出来。`models[i].facts` 是 Rust 侧
                # `validate_connections` 定义过的合法形状（`{"state": 三态, ...}`），
                # 也就是"这一轮要起的那个模型自己那条事实"。**不再查一遍库**：多一次读
                # 就多一个"设置页说的"与"真正声明的"分叉的机会（H0-F04 的教训）。
                entry_facts = next(
                    (dict(model.get("facts") or {})
                     for model in entry.get("models") or []
                     if isinstance(model, dict)
                     and str(model.get("id")) == str(reference.get("modelId"))),
                    {},
                )
                return {
                    "connection_id": str(entry["connectionId"]),
                    "model": str(reference["modelId"]),
                    "protocol": str(entry["protocol"]),
                    "base_url": str(entry["baseUrl"]),
                    "credential_ref": str(entry.get("credentialRef") or ""),
                    # 认证方式（同一份文档、同一条连接，H0-F04 的教训）：原样带出用户写下的
                    # 那个拼写，归一 / 拒绝由 `auth_mode_of` 一处做。没有这一格就是空串
                    # （= `bearer` 默认，不写进 argv）。
                    "auth_mode": str(entry.get("authMode") or ""),
                    "facts": entry_facts,
                }
        raise ValueError("assistantModelRef does not name a registered connection")
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise HarnessUnavailable("读不到已保存的模型连接目录，不能确认下一回合使用的模型") from exc


def _saved_launch_identity(config) -> tuple[dict | None, str, str]:
    """已保存连接里当前模型的身份与**原始** facts（读不到 → ``(None, "", "")``）。

    图片/视频附件判断与通知都需要和启动同一份 ``(model, base_url, facts)``：只读一次
    文档，再交给 :func:`resolve_launch_facts`；读失败不猜（返回空身份，由调用方按
    “没有声明”处理）。
    """
    try:
        saved = _connection_launch_facts(harness_root(config))
    except Exception:  # noqa: BLE001 - 读不到就是没有声明，不为一句通知让这一轮失败
        return None, "", ""
    if not isinstance(saved, Mapping) or not saved:
        return None, "", ""
    facts = saved.get("facts")
    declaration = dict(facts) if isinstance(facts, Mapping) else None
    return declaration, str(saved.get("model") or ""), str(saved.get("base_url") or "")


def model_capability_declaration(config) -> dict | None:
    """这条连接**现在**那个模型的能力事实（读不到 = ``None``，不猜）。

    走与启动相同的 :func:`resolve_launch_facts`：已保存 facts + 精确
    ``(provider, model)`` 目录默认（用户/连接事实优先），所以目录更新不必等设置页保存。
    图片通知通过 `_connection_launch_facts` 按启动时相同的规则选择模型，但独立读取
    已提交的连接目录；两次读取之间若保存了设置，通知读到的声明可能与启动时不同。
    """
    declaration, model, base_url = _saved_launch_identity(config)
    if declaration is None:
        return None
    return resolve_launch_facts(declaration, model=model, base_url=base_url)


def provider_cli_detail(config, *, workspace=None, root=None) -> tuple[tuple[str, ...], dict[str, str], str]:
    """``provider_cli`` 的完整形态：``(args, env, refusal)``。

    ``refusal`` 非空 = 这一份服务商设置**不能用**（模型能力声明不自洽，或者连接文档里的
    认证方式读不懂）。调用方必须把它当成可见失败（提交被拒 + 说明原因），不许静默退回
    "让服务商自己发现窗口"。

    认证方式（`contracts/config.md` §6）：已保存的那条连接写着 ``authMode: none`` 时，argv
    带 ``--auth-mode none``、**不带** ``--api-key-env``、env 里也没有 key——本机引擎既不读
    环境变量也收不到凭据头。没有这一格（旧文档）或写着 ``bearer`` 时，argv 与接线之前
    逐字节相同：`--api-key-env` 照旧点名变量，key 只走 env。

    ``workspace`` 是这条连接**要用的**工作区根（`HarnessAssistant.workspace`，也就是
    `--workspace` 那个目录）：工作区身份由它派生（见 :func:`workspace_identity_args`）。
    不传则按配置的写根取（与 :func:`_default_workspace` 同一条来源），这样单独调这个函数的
    调用方拿到的身份与真正起的进程一致。
    """
    args, env, refusal, _limits = _provider_launch_detail(config, workspace=workspace, root=root)
    return args, env, refusal


def _provider_launch_detail(config, *, workspace=None, root=None) -> tuple[
    tuple[str, ...], dict[str, str], str, dict[str, Any]
]:
    """从同一份启动快照产出 argv、环境、拒绝理由和界面额度事实。"""
    try:
        settings = config.chat_settings()
    except Exception:  # noqa: BLE001 - 读不出设置 = 没有 provider
        return (), {}, "", {}
    provider = getattr(settings, "active_config", None)
    if provider is None:
        return (), {}, "", {}
    base_url = str(getattr(provider, "base_url", "") or "").strip()
    model = str(getattr(provider, "model", "") or "").strip()
    if not base_url or not model:
        return (), {}, "", {}
    # N05：协议不再是 `openai`。以前这里写死 `--provider openai`，于是用户在设置里接
    # Anthropic / Gemini / Responses 端点时，harness 仍按 OpenAI chat 的线格式发请求——
    # 请求打到一个不认这套协议的端点上，失败原因还看不出是配置错了。缺省仍是 `openai`
    # （旧配置一字不变），非法值也按 `openai`（`ProviderConfig.from_dict` 已归一化）。
    protocol = str(getattr(provider, "protocol", "openai") or "openai").strip().lower()
    if protocol not in HARNESS_PROTOCOLS:
        protocol = "openai"
    saved = _connection_launch_facts(root if root is not None else harness_root(config))
    auth_mode = AUTH_MODE_BEARER
    auth_refusal = ""
    credential_refusal = ""
    if saved:
        protocol = str(saved["protocol"])
        model = str(saved["model"])
        base_url = str(saved["base_url"])
        connection_args = ("--connection-id", saved["connection_id"])
        # 认证方式与协议/地址/凭据引用是**同一次文档读**——多一个读点就多一个"设置页说的"
        # 与"真正发出去的"分叉的机会（H0-F04）。
        auth_mode, auth_refusal = auth_mode_of(saved.get("auth_mode"))
        credential_ref = str(saved.get("credential_ref") or "")
        if auth_mode == AUTH_MODE_NONE or auth_refusal:
            # `none` 的整句话就是"这条连接没有凭据"：不读钥匙串（读出来也没人会发出去，
            # 而多读一次多一次明文进进程的机会），于是下面既不带 `--api-key-env`、env 也空。
            key = ""
        elif credential_ref:
            try:
                key = str(resolve_api_key_value(credential_ref) or "").strip()
            except CredentialStoreUnavailable as exc:
                key = ""
                credential_refusal = str(exc)
        else:
            key = ""
    else:
        protocol = str(getattr(provider, "protocol", "openai") or "openai").strip().lower()
        model = str(getattr(provider, "model", "") or "").strip()
        base_url = str(getattr(provider, "base_url", "") or "").strip()
        key = str(getattr(provider, "api_key", "") or "").strip()
        if not key:
            try:
                key = str(config.resolve_api_key(provider) or "").strip()
            except CredentialStoreUnavailable as exc:
                key = ""
                credential_refusal = str(exc)
            except Exception:  # noqa: BLE001 - 钥匙串读不出来 = 这一轮没有 key
                key = ""
        connection_args = ()
    # `bearer`（= 文档里没有这一格）一个参数都不多：`--api-key-env` 照旧点名那个变量，
    # argv 与接线之前逐字节相同。`none` 反过来——连"变量名"都不告诉子进程（`--auth-mode`
    # 已经把那句话说完），本机引擎于是连一个空的凭据头都收不到。
    auth_args = () if (auth_refusal or auth_mode == AUTH_MODE_BEARER) else (
        AUTH_MODE_FLAG, auth_mode)
    key_env_args = () if (auth_refusal or auth_mode == AUTH_MODE_NONE) else (
        "--api-key-env", PROVIDER_KEY_ENV)
    declaration = saved.get("facts")
    limit_args, refusal, limits = _model_limits(
        provider, declaration, selected=saved or None, model=model, base_url=base_url)
    from . import model_catalog

    catalogue_provider = model_catalog.provider_for_base_url(base_url)
    args = ("--provider", protocol, "--model", model, "--base-url", base_url) + key_env_args \
        + auth_args + connection_args + limit_args \
        + capability_args(provider, declaration, model=model, base_url=base_url) \
        + workspace_identity_args(config, workspace, root) \
        + reasoning_effort_arg(config, declaration, model,
                               provider=catalogue_provider, base_url=base_url,
                               protocol=protocol)
    env = {PROVIDER_KEY_ENV: key} if key else {}
    return args, env, refusal or auth_refusal or credential_refusal, limits


def _legacy_image_input(provider) -> bool | None:
    """旧视觉路由对 ``imageInput`` 的回退声明（``True`` / ``False`` / 未声明）。"""
    try:
        from ..chat.agent_screen import vision_route

        route = vision_route(provider)
    except Exception:  # noqa: BLE001 - 推导不出来 = 没有声明（不猜）
        return None
    if route == "chat_inline":
        return True
    if route == "vision_endpoint":
        if bool(getattr(provider, "vision_same_as_chat", True)):
            # 勾选还在：用户说的是"聊天模型自己看图"，模型名是产品替他换的 ⇒ 声明 true。
            return True
        return False
    return None


def capability_args(provider, declaration=None, *, model=None, base_url=None) -> tuple[str, ...]:
    """模型**能力**声明 → `--capabilities` 的一个 JSON 参数（D4.5-A9；W8-P2；H0-W63）。

    事实来源与优先级统一走 :func:`resolve_launch_facts`：**用户（`user` / `user-config`）
    > 已保存连接/provider 事实 > 精确 `(provider, model)` 目录默认**。`declaration` 通常是
    `harness.connections` 里 ``models[i].facts``（调用方从同一次文档读带出来）；目录默认
    按启动身份 ``model`` / ``base_url`` 精确补空缺，所以不必等设置页保存，自定义网关也
    不会被套上同名官方模型的能力。三态 → 三种请求（`capabilities.rs:172-188`）：

    * 「支持」⇒ ``true``；
    * 「不支持」⇒ ``false``（Harness 因此收窄）；
    * 「未声明」/ 没有任何声明 ⇒ 不写这个键；一个键都没有就不传 `--capabilities`。

    **不猜名字**：大模型名不进入任何推断，``None`` 就是 ``None``。

    旧视觉路由（``chat.agent_screen.vision_route``）只在**解析后的事实里没有显式
    ``imageInput`` 键**时回退（老配置 ``facts: {}`` / 目录也没给这个键）：

    * `chat_inline` 或仍勾着 `vision_same_as_chat` 的 `vision_endpoint` ⇒ `true`；
    * 另配了独立视觉模型/端点的 `vision_endpoint` ⇒ `false`；
    * `none` ⇒ 不声明。

    回退结果与 ``reasoningEfforts`` **合并进同一份 JSON**：只有档位（facts 或目录补的）
    也不会把 ``imageInput: true`` 丢掉。显式 ``unknown`` / ``unsupported`` 键存在时
    覆盖旧回退——未知保持未知（键不出现），不自动写成 ``false``。

    `toolCalling` / `thinking` 只有在解析后事实里声明过状态时才写；`videoInput` 永远
    不写（未知键会让 Harness 起不来），视频事实只由 :func:`video_input_declared` 读。
    档位键 ``reasoningEfforts`` 不是三态：键不存在 = 别声明 / 空 = 声明为空 / 元组 =
    声明过的档位，只有末一种才并入 JSON。
    """
    from . import model_caps

    model_id = str(
        model if model is not None else getattr(provider, "model", "") or ""
    ).strip()
    url = str(
        base_url if base_url is not None else getattr(provider, "base_url", "") or ""
    ).strip()
    resolved = resolve_launch_facts(
        declaration, model=model_id, base_url=url, provider=provider,
        legacy_limits=False)
    payload = model_caps.capability_payload(resolved)
    booleans: dict[str, Any] = dict(payload or {})
    # 旧视觉路由是已保存 provider 配置里的用户选择，优先级高于目录默认；只有原始
    # facts 里显式写了 `imageInput`（支持/不支持/unknown）才覆盖这条旧回退。
    saved_has_image = (
        isinstance(declaration, Mapping) and model_caps.IMAGE_KEY in declaration)
    if not saved_has_image:
        fallback = _legacy_image_input(provider)
        if fallback is not None:
            booleans[model_caps.IMAGE_KEY] = fallback
    merged = {
        key: booleans[key] for key in model_caps.CONTRACT_KEYS if key in booleans
    }
    efforts = model_caps.efforts_of(resolved)
    if efforts:
        merged[model_caps.EFFORTS_KEY] = list(efforts)
    if not merged:
        return ()
    return (CAPABILITIES_FLAG, json.dumps(merged))


def image_input_declared(provider, declaration=None, *, config=None) -> bool | None:
    """产品这一侧声明了什么：``True`` / ``False`` / ``None``（没声明）。

    判据是 `capability_args` 那份 JSON 的**真值**，不是"参数里有没有
    `--capabilities`"（H0-F04）。修前面板那条链用的是后者，于是「另配视觉端点」这条
    路由返回的 `{"imageInput": false}`（**明确不支持**）被读成支持，随后那句通知说
    "已按你的设置作为图片随请求发送"——用户以为模型看过图，实际一个字节都没发。

    有 `declaration` 时直接使用该声明。未传声明但给了 `config` 时，从**同一次**连接
    文档读带出模型身份（`model` / `base_url`）与原始 facts，再走与启动相同的
    :func:`resolve_launch_facts`——附件判断与 `--capabilities` 因此读同一套解析，
    目录默认不必等保存即可生效。

    三个结果，一个都不许合并：

    * 用户声明/勾选了"聊天模型自己看图" → ``True``；
    * 用户声明"不支持"，或取消勾选、另配了独立视觉模型/端点 → ``False``；
    * 未声明 / 读不出设置 / 没有服务商 → ``None``（没配好 ≠ 不支持）。
    """
    saved_model = ""
    saved_base_url = ""
    if declaration is None and config is not None:
        declaration, saved_model, saved_base_url = _saved_launch_identity(config)
    try:
        kwargs: dict[str, Any] = {}
        if saved_model:
            kwargs["model"] = saved_model
        if saved_base_url:
            kwargs["base_url"] = saved_base_url
        args = capability_args(provider, declaration, **kwargs)
    except Exception:  # noqa: BLE001 - 推导失败 = 没有声明（不猜）
        return None
    if not args:
        return None
    try:
        payload = json.loads(args[-1])
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or "imageInput" not in payload:
        return None
    value = payload.get("imageInput")
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "supported")


def video_input_declared(provider, declaration=None, *, config=None) -> bool | None:
    """这条模型对**视频输入**声明过什么：``True`` / ``False`` / ``None``（没声明）。

    与 :func:`image_input_declared` 的差别只有一处，而且是有意的：图片那条走
    `capability_args`（也就是 `--capabilities` 的真值），因为图片**真的会**进请求；
    视频那条**不能**走那里——`videoInput` 不在契约里（未知键会让 Harness 起不来），
    而本版 Harness 也没有视频面（见 `pet/video_input.py`）。这里通过 `model_caps.state_of`
    读取同一条模型已有的 `facts.inputVideo`，既供设置页只读回显，也供附件入口解释拒收原因。

    `declaration` 不给时按 ``config`` 读同一份连接文档与模型身份，再走统一解析
    :func:`resolve_launch_facts`。
    """
    from . import model_caps

    saved_model = ""
    saved_base_url = ""
    if declaration is None and config is not None:
        declaration, saved_model, saved_base_url = _saved_launch_identity(config)
    resolved = resolve_launch_facts(
        declaration,
        model=saved_model or str(getattr(provider, "model", "") or ""),
        base_url=saved_base_url or str(getattr(provider, "base_url", "") or ""),
        provider=provider,
        legacy_limits=False)
    try:
        return model_caps.state_of(resolved, model_caps.VIDEO_KEY)
    except Exception:  # noqa: BLE001 - 读坏了 = 没声明（不猜）
        return None


def extra_args(config) -> tuple[str, ...]:
    """交给 `pet-harness serve` 的额外参数（provider/model 就落在这里）。

    为什么不在这里拼 `--provider openai ...`：凭据与模型名属于 R4 的 provider 接线，
    本层只负责"把配置里的参数原样传下去"，凭据仍然只从环境变量读（不落我们的盘）。
    """
    raw = _get(config, "assistant_harness_args", ())
    if isinstance(raw, str):
        return tuple(shlex.split(raw))
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw)
    return ()


TURN_CHECKPOINTS_FLAG = "--turn-checkpoints"


def _flag_stated(tokens, flag: str) -> bool:
    """`--flag v` 与 `--flag=v` 两种写法都算"调用方自己写明了"。"""
    return any(token == flag or token.startswith(flag + "=") for token in tokens)


def budget_args(existing=(), *, checkpoints=True) -> tuple[str, ...]:
    """启用轮内检查点；不注入默认请求数或墙钟上限。

    长任务（真实可跑几十分钟到几小时、几百次请求）不该被产品固定上限截停。
    Harness 默认无请求数/墙钟上限，停手由模型结束、用户停止、无进展/重复/连续失败、
    token 预算与上下文窗口决定。调用方或配置显式写了 `--max-requests` /
    `--max-wall-clock-ms`（`--flag v` 或 `--flag=v`）时原样保留，这里只补模式开关。
    """
    stated = {str(item) for item in existing or ()}
    if stated & {TURN_CHECKPOINTS_FLAG, "--resource-budget"}:
        return ()
    return (TURN_CHECKPOINTS_FLAG if checkpoints else "--resource-budget",)


def with_budget_args(args, config, *, scripted=False) -> tuple[str, ...]:
    """一段 argv + 回合预算（**唯一**一处叠加：`__init__` 与换代重算都走这里）。

    两处各叠一遍就会分叉——`apply_capability_policy` 有一条"什么都没改就不换代"的判据
    是拿重算出来的 argv 和快照比；重算漏掉预算，它就每一轮都判"变了"，把一次白换连接
    当成用户改了设置。
    """
    from .goal_switch import enabled

    return (*tuple(args or ()), *budget_args(args, checkpoints=enabled(config) and not scripted))


#: 交给 Harness 进程的**执行策略**声明。逐字等于 Rust 侧
#: `pet_permission::DISABLED_CAPABILITIES_ENV`：一边写一边读，同一个名字。
CAPABILITY_POLICY_ENV = "PET_HARNESS_DISABLED_CAPABILITIES"


def capability_policy(config) -> dict:
    """这一份配置**关掉了**什么（`{}` = 三个开关都开着，什么都不用收窄）。

    形状就是子进程读的那三个键（`{"tools": bool, "write": bool, "exec": bool}`，
    缺键按 false 读）。不在这里再判一次配置：唯一快照是
    `turn.capability_facts`（展示、空态建议、执行策略同一份）。
    """
    if config is None:
        return {}
    from . import turn as turn_mod

    facts = turn_mod.capability_facts(config)
    if not facts.disabled():
        return {}
    return {"tools": not facts.tools, "write": not facts.write, "exec": not facts.exec}


def capability_policy_env(config) -> dict[str, str]:
    """`capability_policy` 的子进程环境形态（空 dict = 不下任何声明）。

    空 dict 是有意的：三个开关都开着时不**加**这个变量，不会因为多一个声明而在任何既有
    部署上改变行为。但"不加"不等于"产品没有意见"：父进程里的同名值仍会被
    `HarnessAssistant._child_env` 清除（`PRODUCT_OWNED_CHILD_ENV`），否则一份用户没做过
    的收窄声明会替产品生效。
    """
    policy = capability_policy(config)
    if not policy:
        return {}
    return {CAPABILITY_POLICY_ENV: json.dumps(policy, sort_keys=True)}


#: 交给 Harness 进程的**主机能力声明**（B10/B11）。逐字等于 Rust 侧
#: `pet_tools::HOST_TOOLS_ENV`：一边写一边读，同一个名字。
#:
#: 为什么是一条环境变量而不是若干条：这些是"宿主有、Harness 自己没法知道"的同一种事实
#: （联网搜索后端 / 技能根），一条声明一起过去，少一个要记得搬的东西。它与
#: `CAPABILITY_POLICY_ENV` 走同一条通道：启动时读一次、读不懂就**不提供该能力**（绝不
#: 退化成"什么都没关"），并且产品这一代没声明时，继承来的同名值同样被清除（它在
#: `PRODUCT_OWNED_CHILD_ENV` 里）。清除的理由比那一条更硬：这份 JSON 能装 `hostCommand`
#: （会被 spawn）与**任意名字**的 `apiKeyEnv`（按名取继承来的 key 送到声明里的
#: endpoint），所以父进程里的一份声明足以把 provider key 指成搜索 key。
HOST_TOOLS_ENV = "PET_HARNESS_HOST_TOOLS"

#: 搜索后端密钥在子进程环境里的变量**名**。声明里只写名字，值由这里放进去——
#: 声明文本可能进诊断/日志，绝不能是密文本身（与 `--api-key-env` 同一口径）。
WEB_SEARCH_KEY_ENV = "PET_WEB_SEARCH_API_KEY"

#: 这一代产品**没有给出值时必须从子进程环境里清除**的变量名（不是"不写"）。
#:
#: 为什么必须清除：Rust 侧对这四条一律"在场即生效"，没有"只在产品设过时才用"的判据
#: （`pet-permission` 的 `PolicyConfig::for_workspace` 无条件读 `CAPABILITY_POLICY_ENV`、
#: `pet-harness` 的 `--api-key-env` 照名字取 `PROVIDER_KEY_ENV`、`pet-tools` 的 `web.rs`
#: 按声明里的 `apiKeyEnv` 取 `WEB_SEARCH_KEY_ENV`、`pet-harness` 的 `main.rs` 读到
#: `HOST_TOOLS_ENV` 就照它声明 `hostCommand` 与 `apiKeyEnv`）。所以"这一代没有意见"只有
#: 一种诚实写法：那一条**不在**子进程环境里。不写等于原样继承父进程的同名值（父 shell、
#: CI secret、排障残留），而那正是产品没做过的声明或授权——`_child_env` 是唯一出口。
#:
#: 角色连接的密钥名（`PET_HARNESS_CONN_KEY_<digest>`）**进不了这张静态表**：名字逐条
#: 连接派生，枚举不出来。它由 `_child_env` 按 `ROLE_CREDENTIAL_ENV_PREFIX` 前缀清除，再由
#: 这一代 `_role_credential_env()` 逐名精确放回。
#:
#: 唯一例外是调用方**显式**给的 `env=`，而且只对调用方**自己带进来的**那份（父进程没有
#: 这个名字，或者值不是父进程那份）生效：`env=dict(os.environ)` 里没有一句是它新说的，
#: 所以整份环境照传时这些名字照旧被清除（见 `_child_env`）。
PRODUCT_OWNED_CHILD_ENV: tuple[str, ...] = (
    CAPABILITY_POLICY_ENV, HOST_TOOLS_ENV, WEB_SEARCH_KEY_ENV, PROVIDER_KEY_ENV)

#: 产品已经支持的搜索引擎里，Harness **自带**能说的只有 JSON API 型后端。
#:
#: 抓取式引擎（`baidu` / `bing` / `duckduckgo`）不在这张表里：它们的实现是"读结果页"，
#: Rust 侧没有那套解析器，也不该有第二份（页面改版后两份会各自静默返回零结果）。
#: **但它们不再被拒**（W11-WEBBRIDGE，`H0-SOL-RULING-2026-11-16.md` ③）：这类引擎经
#: **宿主协助进程**（`pet/assistant/host_services.py`，声明里的 `via:"host"`）回到产品里
#: 同一份 `pet/chat/web_search.py`，与聊天窗那条路径完全一致。
#:
#: 两张表的区别是"谁执行这次检索"，不是"能不能用"：
#:   * 本表（JSON API 型）→ Rust 原生实现，声明带 `endpoint` 与 `apiKeyEnv`；
#:   * `HARNESS_WEB_SEARCH_HOST_ENGINES`（抓取式）→ 宿主协助进程，声明带 `via:"host"`
#:     与 `hostCommand`，**没有** `apiKeyEnv`（免 Key）。
#:
#: 两张表都不含"Rust 认、而这一代产品给不出配置"的后端：那类名字在
#: `HARNESS_WEB_SEARCH_UNAVAILABLE`（现在只有 `searxng`），理由写在那边。
HARNESS_WEB_SEARCH_BACKENDS = {
    "tavily": "https://api.tavily.com/search",
    "bocha": "https://api.bochaai.com/v1/web-search",
    # W10：DeepSeek 的搜索接口。**追加**在既有两个后面，不替换任何一个；用户选了这个引擎
    # 才会声明。响应带 rerank_score，Rust 侧用分数下限判「没有相关结果」（实测随机串查询
    # 也回 10 条、分数 0.05–0.11）。
    "deepseek": "https://api.deepseek.com/v1/tools/search",
}

#: 宿主协助进程能服务的抓取式引擎（W11-WEBBRIDGE）。**同一个元组对象**，不是第二份名单：
#: 名单住在 `host_services`，这里只是让"声明表旁边能查到它"，别处再抄一遍就会漂移。
HARNESS_WEB_SEARCH_HOST_ENGINES = host_services.HARNESS_WEB_SEARCH_HOST_ENGINES

#: Rust 的 `SearchBackendKind::parse` **认**、而这一代产品**不提供**的后端 → 不提供的理由。
#:
#: 为什么需要这张表而不是一句注释：Rust 认的后端名与产品声明得出的后端名是两份清单，
#: 差集只能靠人眼守。`A10` 之前 `searxng`（含别名 `searx`）就住在这条缝里——Rust 认，
#: 产品一个字节都不声明，而**没有任何地方**说明这是裁决还是漏接。这里把裁决写成产品
#: 读得到的常量：`tests/test_harness_search_backend_parity.py` 从 `web.rs` 的
#: `SearchBackendKind::parse` 取出接受的字符串集合，逐个要求"在产品表里，或者在这张
#: 理由表里"，差集不再可能有第四种形态。`web_tool_facts` 也读它：用户把引擎手改成
#: `searxng` 时，那句"不可用"会把**为什么**说出来，而不是把 `searxng` 当成一个没人
#: 听说过的取值。
#:
#: 键是后端名（Rust `as_str` 的拼写），不是别名：别名与正名是同一个裁决，理由只写一份。
HARNESS_WEB_SEARCH_UNAVAILABLE: dict[str, str] = {
    "searxng": (
        "`searxng`（含别名 `searx`）Rust 侧是真能说的后端（不需要 Key，"
        "`contracts/permission.md` 的 P10a 正是按自托管 SearXNG 写的），但产品这一代"
        "给不出地址：SearXNG 是**自托管**服务，每个用户的实例 URL 都不一样，而设置里的"
        "引擎只有名字（`WebSearchSettings` 没有一个能填地址的字段），声明表里每个后端都是"
        "产品写死的常量端点。编一个公共实例就是把用户的检索词送给一个没人负责的域名，"
        "所以这一代选「不提供」——不是漏接，也不是「等以后」。"),
}

#: 需要 API Key 的引擎（与 `pet/chat/models.WEB_SEARCH_KEYED_ENGINES` 同一事实）。
HARNESS_WEB_SEARCH_KEYED = ("tavily", "bocha", "deepseek")

#: 可选的**抓取备选后端**：本机抓不到（JS 重渲染站、反爬、上游 404）时，把 URL 交给这个
#: 服务去抓。默认关（`assistant_web_fetch_fallback=False`），关着时声明里一个字节都不加。
#: PDF 一票否决：实测该服务对 PDF 回 404（与「死域名」同一句话，无法细分），所以 Rust 侧
#: 不发 PDF，改由文档 worker / OCR 读。
HARNESS_FETCH_FALLBACK = {
    "deepseek": "https://api.deepseek.com/v1/tools/fetch",
}

#: 开关：是否把抓取备选后端声明给 Harness（默认 False = 与接线前逐字节一致）。
FETCH_FALLBACK_SWITCH = "assistant_web_fetch_fallback"


@dataclass(frozen=True)
class WebToolFacts:
    """产品**能诚实说**的联网能力：谁提供、什么状态、为什么。

    `fetch` 恒可用（`web.fetch` 不需要任何后端配置）；`search` 取决于用户的引擎选择
    是否落在 Harness 说得出的那几个上，以及 Key 是否真的在手上。设置页那一行直接读
    这一份，模型工具表也由同一份配置生成——展示与声明一个来源。
    """

    fetch_available: bool
    search_state: str
    search_detail: str
    search_source: str
    declaration: dict | None
    key: str


def web_tool_facts(config, *, read_secret: bool = True) -> WebToolFacts:
    """当前配置下联网搜索**实际**能不能用，以及给 Harness 的那份声明。

    **零请求**：不联网、不探测后端，只读配置；`read_secret=True` 时额外读一次钥匙串
    （子进程声明必须知道 Key 在不在手上）。设置页那一侧用 `read_secret=False`：
    开窗第一屏读钥匙串是既有的红线（`cards.model_configured` 同一条），所以那一页只说
    "配置长什么样、Key 有没有在配置文件里"，并明写"本页不核对钥匙串"。
    """
    settings = None
    try:
        settings = config.chat_settings()
    except Exception:  # noqa: BLE001 - 读不出设置 = 没有可声明的后端
        settings = None
    web = getattr(settings, "web_search", None) if settings is not None else None
    if web is None:
        return WebToolFacts(
            True, "未配置",
            "设置里还没有联网搜索这一项（chat.web_search 缺失），所以没有可声明的搜索后端。",
            "chat.web_search", None, "")
    engine = str(getattr(web, "engine", "") or "").strip().lower()
    source = f"chat.web_search（引擎 {engine or '未设置'}）"
    if not bool(getattr(web, "enabled", False)):
        return WebToolFacts(
            True, "已关闭",
            "联网搜索关着（chat.web_search.enabled=false），Harness 不会拿到搜索工具；"
            "网页读取（web.fetch）不受这一项影响。",
            source, None, "")
    endpoint = HARNESS_WEB_SEARCH_BACKENDS.get(engine)
    if endpoint is None:
        host_engines = _host_search_engines()
        if engine not in host_engines:
            # 这一代**认**这个后端名但不提供它（裁决在
            # `HARNESS_WEB_SEARCH_UNAVAILABLE`）：把"为什么"说出来。只把它当成一个
            # 没人听说过的取值，用户会以为自己拼错了名字，而真相是产品给不出地址。
            reason = HARNESS_WEB_SEARCH_UNAVAILABLE.get(engine, "")
            return WebToolFacts(
                True, "不可用",
                f"引擎「{engine}」既不是 Harness 能直接说的 JSON 后端"
                f"（{' / '.join(sorted(HARNESS_WEB_SEARCH_BACKENDS))}），"
                f"也不是宿主协助进程能服务的抓取式引擎（{' / '.join(host_engines)}）。"
                + (f" {reason}" if reason else "")
                + "网页读取（web.fetch）不受这一项影响。",
                source, None, "")
        return _host_search_facts(engine, web, source)
    key = str(getattr(web, "api_key", "") or "").strip()
    if read_secret:
        try:
            key = str(web.resolve_api_key() or "").strip() or key
        except Exception:  # noqa: BLE001 - 钥匙串读不出来 = 这一轮没有 key
            key = str(getattr(web, "api_key", "") or "").strip()
        # W10：DeepSeek 的搜索与聊天共用同一把 key。用户已经配了 DeepSeek 的 provider 时，
        # 不必再往「搜索 API Key」里抄一遍——这里只在**没有**搜索 key 时才回落，
        # 且只在真实提交路径上读（`read_secret=False` 的设置页那一侧不读钥匙串）。
        if not key and engine == "deepseek":
            key = _provider_key(config)
    if engine in HARNESS_WEB_SEARCH_KEYED and not key:
        return WebToolFacts(
            True, "未配置",
            (f"引擎「{engine}」需要 API Key，但钥匙串里没有读到"
             f"（{getattr(web, 'api_key_ref', 'websearch/api')}）。没有 Key 的搜索工具每次"
             f"调用都会失败，所以它不会被声明。网页读取（web.fetch）不受这一项影响。")
            if read_secret else
            (f"引擎「{engine}」需要 API Key，而配置文件里没有内联的 Key；**这一页不读钥匙串**，"
             f"所以 Key 到底存没存要看你自己的设置。没有 Key 的搜索工具每次调用都会失败，"
             f"Harness 不会拿到它。网页读取（web.fetch）不受这一项影响。"),
            source, None, "")
    max_results = int(getattr(web, "max_results", 5) or 5)
    declaration = {
        "webSearch": {
            "backend": engine,
            "endpoint": endpoint,
            "maxResults": max(1, min(10, max_results)),
        }
    }
    if engine in HARNESS_WEB_SEARCH_KEYED:
        declaration["webSearch"]["apiKeyEnv"] = WEB_SEARCH_KEY_ENV
    verified = "" if read_secret else "（Key 是否已存本页不核对：设置页不读钥匙串。）"
    return WebToolFacts(
        True, "启用",
        f"引擎「{engine}」+ 网页读取（web.fetch）：模型可以搜、可以读页面；"
        f"每次搜索都会把你的检索词发给这个引擎。{verified}",
        source, declaration, key)


def _host_search_engines() -> tuple[str, ...]:
    """宿主协助进程能服务的抓取式引擎（名单只有一份，在 `host_services`）。"""
    return tuple(host_services.HARNESS_WEB_SEARCH_HOST_ENGINES)


def _host_search_facts(engine: str, web, source: str) -> WebToolFacts:
    """抓取式引擎的声明：`via:"host"` + 宿主协助进程的命令。

    三条口径：

    * **不起第二套实现**：命令指向产品自己的 `pet/assistant/host_services.py`，它里面
      调的就是聊天窗那条 `pet/chat/web_search.py`。所以"这个窗口能搜、那个窗口不能"
      不再成立，且不新增外发对象类别（还是用户选的引擎、还是单次查询）。
    * **免 Key**：声明里既不带 Key 也不带"变量名"（变量名只对需要 Key 的后端有意义）。
    * **说不出来就别说**：命令拼不出来（这套打包方式没有入口）⇒ 不声明 + 一句原因，
      而不是给一个每次调用都失败的开关。
    """
    try:
        command = host_services.helper_argv()
    except host_services.HostServiceUnavailable as exc:
        return WebToolFacts(
            True, "不可用",
            f"引擎「{engine}」要靠宿主协助进程执行抓取，但这套部署里起不了它（{exc}）。"
            f"没有可执行的宿主桥就不声明搜索工具——一个每次调用都失败的工具比没有更糟。"
            f"网页读取（web.fetch）不受这一项影响。",
            source, None, "")
    max_results = max(1, min(10, int(getattr(web, "max_results", 5) or 5)))
    declaration = {
        "webSearch": {
            "backend": engine,
            "via": "host",
            "hostCommand": list(command),
            "maxResults": max_results,
            "timeoutMs": host_services.HOST_SEARCH_TIMEOUT_MS,
            # 被挡住时用产品里那条既有兜底链（`web_search._FREE_FALLBACK`）。写在声明里
            # 而不是写死在 Rust 侧：这是**用户可解释的策略**，结果里会写明实际用的引擎。
            "fallback": True,
        }
    }
    return WebToolFacts(
        True, "启用",
        f"引擎「{engine}」（抓取网页结果页，不需要 Key）+ 网页读取（web.fetch）：模型可以搜、"
        f"可以读页面。每次搜索都会把你的检索词发给「{engine}」；结果页由产品里同一份解析器读"
        f"（与聊天窗那条路径一致）。页面改版时会如实报「解析失败」，不会假装成「没有结果」。"
        f"这个引擎被人机验证挡住时会退到产品里的备用免 Key 引擎，并且结果里写明实际用的是哪个。",
        source, declaration, "")


def document_worker_declaration() -> dict | None:
    """文档后端（W14-D3）：产品自己的 PDF worker，**本地识别默认开**。

    为什么默认就声明：Harness 自带的 ``document-worker`` 只能读文字层，扫描件在它那里
    永远是 ``empty_page``；用户把一份扫描 PDF 交给助手，意思就是"读它"。所以产品在这里
    声明自己的能力（QtPdf 渲染 + 随包 RapidOCR），由 Rust 侧按"先宿主、后自己"的顺序取用。
    这份声明**不新增外发对象**：不联网、不要 Key、不碰云端识别（W10 的可选档另走
    ``pet/chat/`` 的视觉路由，本函数一个字节都不涉及它）。

    三条边界：

    * **说不出来就不说。** 命令拼不出来（这套打包没有入口）⇒ 返回 ``None``：不声明一个
      每次调用都失败的能力。Rust 侧此时退回它自己的文字层 worker，行为如实。
    * **能力是事实。** ``render``/``ocr`` 取自 ``document_worker.host_capabilities()``：
      模型文件缺失时 ``ocr`` 是 ``false``，Rust 侧就不会把扫描页说成"已识别"。
    * **只声明 pdf。** ``.docx`` 的段落/表格计数由 Rust 侧那套 OOXML 读者负责，这里不
      声明一个会丢掉结构的第二个读者（声明与事实不一致比不声明更坏）。
    """
    try:
        command = document_worker.helper_argv()
    except document_worker.DocumentWorkerUnavailable:
        return None
    # 这一侧在替引擎写 host tools 声明：**没有 Qt 的进程不去探 Qt**（headless 契约是连
    # PySide6 都不导入，一次试探性 import 在缺 Qt 的机器上就是一条会被吞掉的启动失败）。
    # 但"本进程没加载 Qt"也不等于 worker 不能渲染：声明问的是**部署**——`host_capabilities`
    # 只看部署事实（零导入），worker 子进程自己仍走真探那一档（`capabilities()`）。
    described = document_worker.host_capabilities()
    if not described.get("textLayer"):
        return None
    return {
        "command": list(command),
        "formats": ["pdf"],
        "textLayer": True,
        "render": bool(described.get("render")),
        "ocr": bool(described.get("ocr")),
        "maxPages": document_worker.MAX_PAGES_PER_BATCH,
        # 一批最多 20 页，而每页识别 2.9–3.4 s：期限要能装下一整批，否则"识别到一半被
        # 自己的期限砍掉"就成了常态。Rust 侧上限同值（`DOC_WORKER_MAX_TIMEOUT_MS`）。
        "timeoutMs": 120_000,
    }


def host_tools_declaration(config, *, workspace=None) -> dict:
    """`host_tools_env` 的声明体（空 dict = 不声明任何东西）。"""
    facts = web_tool_facts(config)
    declaration = dict(facts.declaration or {})
    fallback = fetch_fallback_declaration(config, facts=facts)
    if fallback:
        declaration["fetchFallback"] = fallback
    worker = document_worker_declaration()
    if worker:
        declaration["documentWorker"] = worker
    # W15-D4：技能目录与 MCP 服务器。两段都由**用户自己的记录**产生，默认都是 `None`
    # ——没有额外来源、没关掉的技能、一台 server 都没有时，声明与接线之前逐字节一致。
    skills = skills_declaration(config, workspace=workspace)
    if skills:
        declaration["skills"] = skills
    mcp = mcp_declaration(config)
    if mcp:
        declaration["mcp"] = mcp
    return declaration


def assistant_state_dir(config) -> Path:
    """产品自己那几份旁注的目录：与 Harness 的 store 根同一个 `harness/` 层。

    为什么放在 `harness/` 而不是 `config.dir` 根上：技能启停与服务器清单是**交给 Harness
    的那份声明的来源**，它们与 store 属于同一件事的一面（谁是权威、谁是旁注），放在同一层
    里，备份/迁移/排障时是一起走的。
    """
    return harness_root(config).parent


def skills_declaration(config, *, workspace=None) -> dict | None:
    """声明技能来源及共享启停文件；Rust 自行定位工作区技能目录。"""
    from .skill_catalog import SkillCatalog

    package_root = Path(__file__).resolve().parent.parent.parent
    state_dir = assistant_state_dir(config)
    roots = [("bundled", package_root / "assets" / "skills"), ("user", state_dir / "skills")]
    workspace = Path(workspace or _default_workspace(config))
    workspace_has_skills = (workspace / ".agents" / "skills").is_dir()
    return SkillCatalog(state_dir / "skills.json", roots).declaration(
        include_state_file=True, use_workspace_root=workspace_has_skills,
    )


def mcp_declaration(config) -> dict | None:
    """`mcp` 那一段：用户自己写的服务器清单（一台都没有时 `None`）。"""
    store_path = assistant_state_dir(config) / "mcp.json"
    try:
        document = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    servers = document.get("servers")
    if not isinstance(servers, list) or not servers:
        return None
    return {"servers": [item for item in servers if isinstance(item, dict)]}


def _provider_key(config) -> str:
    """当前 provider 的 key（只在本进程内存里；读不出来就是空串）。"""
    try:
        _args, env, _refusal = provider_cli_detail(config)
    except Exception:  # noqa: BLE001 - 读不出 provider = 这一轮没有 key
        return ""
    return str((env or {}).get(PROVIDER_KEY_ENV, "") or "").strip()


def fetch_fallback_declaration(config, *, facts=None) -> dict | None:
    """抓取备选后端的声明；**默认不声明**（开关关着 / 没 key 都返回 None）。

    开关是独立设置项 `assistant_web_fetch_fallback`（默认 False）。它关着时这条链路与
    接线之前逐字节一致：不声明、不往子进程环境里加任何东西、`web.fetch` 的行为一个字节
    都不变（读不到的页面照旧如实报错）。

    声明里只写变量名：key 的值走 `WEB_SEARCH_KEY_ENV`（与搜索同一把 DeepSeek key）。
    """
    if not bool(_get(config, FETCH_FALLBACK_SWITCH, False)):
        return None
    facts = facts if facts is not None else web_tool_facts(config)
    key = str(getattr(facts, "key", "") or "").strip() or _provider_key(config)
    if not key:
        return None
    return {
        "backend": "deepseek",
        "endpoint": HARNESS_FETCH_FALLBACK["deepseek"],
        "apiKeyEnv": WEB_SEARCH_KEY_ENV,
    }


def host_tools_env(config, *, workspace=None) -> dict[str, str]:
    """子进程环境形态的**主机能力声明**；空 dict 表示这一份里没有声明。

    空 dict 就是"产品这一代没有意见"：`PET_HARNESS_HOST_TOOLS` 在
    `PRODUCT_OWNED_CHILD_ENV` 里，`_child_env` 因此把继承来的同名变量一并清掉，而不是
    让它原样生效——这份 JSON 里能装 `hostCommand`（由宿主协助进程 spawn）与任意名字的
    `apiKeyEnv`（按名取继承来的 key 送到声明里的 endpoint），父进程的一份声明不许替产品
    说话。产品这一代**有**声明时它照旧被 `update(host_tools)` 放回，父进程那份被覆盖。

    搜索后端的 Key 只以值的形式进环境（变量名由声明里的 `apiKeyEnv` 指定），声明文本
    里永远只有名字。

    **声明没有点名 Key 变量时，一把 Key 都不进环境**（W11-WEBBRIDGE）：抓取式引擎免 Key，
    在它旁边顺手放一把 provider 的 Key 是凭据卫生问题——一份用不到秘钥的声明不该让子进程
    多看见一个。父进程里那份同名 Key 也一并清除（`WEB_SEARCH_KEY_ENV` 在
    `PRODUCT_OWNED_CHILD_ENV` 里，见 `_child_env`）。
    """
    facts = web_tool_facts(config)
    declaration = host_tools_declaration(config, workspace=workspace)
    if not declaration:
        return {}
    env = {HOST_TOOLS_ENV: json.dumps(declaration, sort_keys=True)}
    if not _declaration_names_key(declaration):
        return env
    key = str(getattr(facts, "key", "") or "").strip()
    if not key:
        # 只开了「抓取备选」、搜索后端不是 DeepSeek 时，key 仍然要进环境（同一条通道）。
        key = _provider_key(config)
    if key:
        env[WEB_SEARCH_KEY_ENV] = key
    return env


def _declaration_names_key(declaration: dict) -> bool:
    """这份声明有没有点名要用 `WEB_SEARCH_KEY_ENV` 那把 Key（唯一判据）。"""
    web = declaration.get("webSearch") or {}
    if isinstance(web, dict) and str(web.get("apiKeyEnv") or "") == WEB_SEARCH_KEY_ENV:
        return True
    fallback = declaration.get("fetchFallback") or {}
    return isinstance(fallback, dict) and str(
        fallback.get("apiKeyEnv") or "") == WEB_SEARCH_KEY_ENV


def env_fingerprint(env) -> str:
    """一份**会进子进程**的环境声明的指纹（换代判据用的比较键）。

    为什么是指纹而不是把 dict 存起来：两份这样的 env 里都可能有凭据明文
    （`WEB_SEARCH_KEY_ENV` 的搜索 Key、角色连接各自的 `PET_HARNESS_CONN_KEY_*`）。判据
    只需要回答"这一份和活着的那一份一样不一样"，换算成 sha256 就够——进程里不必为判据
    多留一份明文。

    指纹只做比较：**不写日志、不进异常消息、不落盘**。它由那份 env 的返回值直接算出
    （同一个来源，不是第二份算法的实现）。
    """
    payload = json.dumps(dict(env or {}), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def host_tools_fingerprint(env) -> str:
    """主机能力声明那一份的指纹（语义见 :func:`env_fingerprint`）。"""
    return env_fingerprint(env)


# ------------------------------------------------- 角色连接的密钥（F2 Task 3）
#: 一条**连接**的密钥在 Harness 子进程环境里的变量名前缀。逐字等于 Rust
#: `crates/pet-harness/src/provider_factory.rs::credential_env_name` 的输出形态：前缀 +
#: 8 字节 digest 的 16 位大写 hex。
ROLE_CREDENTIAL_ENV_PREFIX = "PET_HARNESS_CONN_KEY_"

#: digest 的域分隔前缀。**两侧必须逐字节相同**——它是"同源"这件事本身，不是注释。
_ROLE_CREDENTIAL_DIGEST_DOMAIN = b"pet-harness/connection-credential/"


def connection_credential_env_name(connection_id) -> str:
    """一条连接的密钥变量名（与 Rust 工厂**同一个纯函数**）。

    用 digest 而不是把 id 拼进名字，有两个理由：id 里的标点（`conn:work` 的冒号）
    会造出非法环境变量名；16 个 hex 字符让"两条连接撞名"变成一件需要故意为之的事。

    判据是**连接**，不是角色也不是模型：同一连接上的两个角色共用一把钥匙，而一条角色
    写的连接看不到父连接那把（Rust 工厂只按这个名字取值，没有别的回退；产品这一侧
    `_child_env` 把继承来的同名变量按前缀清掉后再由这一代精确放回——这里是名字来源）。
    """
    digest = hashlib.sha256(
        _ROLE_CREDENTIAL_DIGEST_DOMAIN + str(connection_id or "").encode("utf-8")).digest()
    return ROLE_CREDENTIAL_ENV_PREFIX + digest[:8].hex().upper()


def _secret_lookup(reference: str) -> str:
    """一个凭据条目 → 钥匙串里的值（读不出来就是空串，不猜）。"""
    from ..chat.models import SecretStore

    return str(SecretStore().get(str(reference or "")) or "")


def configured_role_connections(document) -> list[tuple[str, str]]:
    """需要注入连接密钥的 ``(roleId, connectionId)``（同一条连接只出现一次）。

    新契约下鱼群是**全自动**的：Harness 会从已提交连接目录里自动选择候选模型，产品
    不知道到时候会选中哪一条连接，所以鱼群开着时必须给**每一条合法候选连接**派生
    ``PET_HARNESS_CONN_KEY_<digest>``（有模型的连接才算候选；``authMode: none`` 与缺
    凭据的连接由 :func:`_role_credential_pairs` 分别处理）。

    旧 ``fishSchool.roles[]`` 若仍存在，只用于给缺密钥的日志保留可读的 ``roleId`` 名字
    （不依赖它决定注入哪些连接）；自动路径本身不读手工角色配置。返回顺序 = 文档里连接
    的顺序。鱼群关着时返回空列表（一个变量都不注入）。
    """
    from . import fish_catalog

    if not isinstance(document, dict) or not fish_catalog.school_enabled(document):
        return []
    legacy_names: dict[str, str] = {}
    for row in fish_catalog.role_rows(document):
        if row.state == fish_catalog.STATE_READY and row.connection_id:
            legacy_names.setdefault(row.connection_id, row.role_id)
    seen: list[tuple[str, str]] = []
    for connection in document.get("connections") or []:
        if not isinstance(connection, dict):
            continue
        connection_id = str(connection.get("connectionId") or "")
        if not connection_id:
            continue
        models = [
            model for model in connection.get("models") or []
            if isinstance(model, dict) and str(model.get("id") or "").strip()
        ]
        if not models:
            continue
        if any(pair[1] == connection_id for pair in seen):
            continue
        seen.append((legacy_names.get(connection_id, "auto"), connection_id))
    return seen


def connection_needs_credential(connection) -> bool:
    """这条连接**要不要**从钥匙串取密钥（`connections[].authMode`，唯一判据）。

    只有读成 ``none`` 才返回 False：那是用户写下的一句话，这条连接的请求本来就不带凭据
    （Rust `AuthMode::None` 连 `PET_HARNESS_CONN_KEY_*` 都不读，`provider_for` 不为它找
    钥匙）。没有这一格、写着 `bearer`、或者写着读不懂的拼写一律返回 True——**与
    :func:`auth_mode_of` 的不圆整口径故意不同**：主连接那条路有拒绝通道
    （`provider_cli_detail` 的 refusal 会变成用户看得见的一行），角色这条路没有；而读不懂
    的拼写会在 Rust 构造提供者之前以 `BadAuthMode` 被拒，那把 key 一个字节也发不出去。
    少读一次钥匙串换不来"这条连接其实是 bearer"的结论。
    """
    raw = connection.get("authMode") if isinstance(connection, dict) else None
    mode, refusal = auth_mode_of(raw)
    return bool(refusal) or mode != AUTH_MODE_NONE


def _role_credential_pairs(document, *, get_secret=None) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """一次算完 ``(env, missing)``：钥匙串里每条连接**只读一次**。

    分成两个公开函数只是为了让调用方能问其中一件（"要注入什么" / "谁不可用"）；读钥匙串
    是副作用，不该因为调用方问了两件事就读两遍。

    ``authMode: none`` 的连接**既不读也不注入**（`connection_needs_credential`）：它不需要
    钥匙，读出来也没人会发出去；也因此**不进 `missing`**——"这条连接不认证"与"这条连接拿
    不到钥匙"是两件事，把前者报成后者会把一条健康的角色说成坏的。
    """
    lookup = get_secret or _secret_lookup
    connections = {
        str(row.get("connectionId") or ""): row
        for row in document.get("connections") or []
        if isinstance(row, dict)
    } if isinstance(document, dict) else {}
    env: dict[str, str] = {}
    missing: list[tuple[str, str]] = []
    for role_id, connection_id in configured_role_connections(document):
        connection = connections.get(connection_id) or {}
        if not connection_needs_credential(connection):
            continue
        key = str(lookup(str(connection.get("credentialRef") or "")) or "").strip()
        if key:
            env[connection_credential_env_name(connection_id)] = key
        elif (role_id, connection_id) not in missing:
            missing.append((role_id, connection_id))
    return env, missing


def role_credential_env(document, *, get_secret=None) -> dict[str, str]:
    """鱼群开启时**每一条候选连接** → ``{变量名: key}``（空 dict = 关闭/谁都没 key）。

    只做三件事：从文档读候选连接（鱼群开着时所有带模型的连接；自动调度不依赖手工
    角色目录），从钥匙串读那条连接的 `credentialRef`，按 Rust 的同一算法算出变量名。**缺凭据条目或读不出值 = 这条连接没有 key**，于是不给变量：
    Rust 工厂那时会拒掉那个角色（`MissingCredential` 点名变量名）。产品交出去的那份 env
    里也不回退父 key——`_child_env` 先按前缀清掉继承来的 `PET_HARNESS_CONN_KEY_*`，再按
    这里的结果逐名放回，所以"一条角色写到另一个端点、却拿主模型的凭据发出去"（用户没给过
    的授权）在进程边界上同样不成立。

    ``authMode: none`` 的连接**不在返回值里**，也不是"缺 key"：它压根不需要钥匙，Rust
    侧同样不为它读那个变量（见 :func:`connection_needs_credential`）。

    返回值只用来做子进程环境：不落盘、不进 argv、不进日志。
    """
    return _role_credential_pairs(document, get_secret=get_secret)[0]


def roles_without_credentials(document, *, get_secret=None) -> list[tuple[str, str]]:
    """``[(roleId, connectionId)]``：这些角色的连接**没有 key**（只有身份，没有值）。

    一条连接只点一次名（同一连接上的第二个角色与它同因不可用，理由一个字都不差）——
    去重与 `role_credential_env` 用的是同一份 `configured_role_connections`，不会出现
    "环境里一条、清单里另一条"。

    ``authMode: none`` 的连接**不在这里**：它不需要钥匙，Rust 也不会因为这个变量缺席而
    拒绝它。名单的含义是"Rust spawn 时会拒"，不是"这里没注入"。

    给诊断与测试用：产品把变量注入子进程之后，缺 key 的那几个角色由 Rust 在 spawn 时
    拒绝（拒绝理由点名变量名）。这一层不打印任何值——它返回的只有身份。
    """
    return _role_credential_pairs(document, get_secret=get_secret)[1]


def connection_credential_states(document, *, get_secret=None) -> dict[str, str]:
    """每条连接**有没有可用的密钥**（``{connectionId: 状态词}``，不含任何值）。

    给诊断与测试用：这里只回答"这条连接有没有钥匙"，而且只回状态词——界面与测试
    永远拿不到 key 的值，也就不可能把它印出来。

    四种回答（`fish_catalog.CREDENTIAL_*`）：``present`` / ``missing_ref``（连接上没有
    `credentialRef`）/ ``missing_key``（有凭据条目但钥匙串里读不出值）/
    ``not_required``（``authMode: none``——这条连接不认证，它没有也不需要钥匙，因此
    **连钥匙串都不读**；与 `role_credential_env` 用的是同一个判据
    :func:`connection_needs_credential`）。

    读钥匙串失败**照常抛**：调用方要把它显示成"未知"，不能悄悄当成"有 key"——那是把
    一次读失败伪装成一句乐观的话。
    """
    from . import fish_catalog

    lookup = get_secret or _secret_lookup
    states: dict[str, str] = {}
    connections = document.get("connections") if isinstance(document, dict) else None
    for connection in connections or []:
        if not isinstance(connection, dict):
            continue
        connection_id = str(connection.get("connectionId") or "")
        if not connection_id:
            continue
        if not connection_needs_credential(connection):
            states[connection_id] = fish_catalog.CREDENTIAL_NOT_REQUIRED
            continue
        reference = str(connection.get("credentialRef") or "").strip()
        if not reference:
            states[connection_id] = fish_catalog.CREDENTIAL_MISSING_REF
            continue
        states[connection_id] = (fish_catalog.CREDENTIAL_PRESENT
                                 if str(lookup(reference) or "").strip()
                                 else fish_catalog.CREDENTIAL_MISSING_KEY)
    return states


def committed_connections_document(config) -> dict[str, Any]:
    """已提交的 `harness.connections` 文档（读不到 = 空 dict，不抛）。

    给**只读展示**用（角色目录这一段提示词）：一次只读、不写、不猜。给角色 child 注入
    密钥那一条路仍用 `_role_credential_pairs`（它要区分 `missing_ref` 与 `missing_key`），
    两者读的是同一份文档、同一个位置。
    """
    try:
        document = _connections_document(harness_root(config))
    except Exception:  # noqa: BLE001 - 读不到目录 = 没有角色目录可讲（不猜）
        log.warning("读不到已保存的连接目录，这一轮不注入角色目录")
        return {}
    return document if isinstance(document, dict) else {}


def role_credential_fingerprint(env) -> str:
    """角色密钥那一份环境的指纹（换代判据；语义见 :func:`env_fingerprint`）。"""
    return env_fingerprint(env)


def harness_root(config) -> Path:
    """Harness 的 **store 根**（`pet-harness --root` 认的就是它）。

    位置固定成 `<config.dir>/harness/store`：`harness/` 这一层放产品的旁注
    （会话索引 `sessions.json`、迁移束 `migration-bundle/`、supervisor 状态），
    而 store 根只放权威库——离线导入（`pet-harness import --root`）与在线服务必须
    指同一个目录，否则导进来的历史读不回来。
    """
    raw = str(_get(config, "assistant_harness_root", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = str(getattr(config, "dir", "") or "").strip()
    root = Path(base) / "harness" if base else Path.cwd() / "harness"
    return root / "store"


def session_token(product_session_id) -> str:
    """产品会话 id → 线上 `sessionId`（namespaced id）。

    已是 `session:<opaque>` 就原样用；否则取 sha256 前 24 位——同一个产品会话永远
    得到同一个线上会话，所以断线重连与重启之后 attach 得到的是同一个 store。
    """
    raw = str(product_session_id or "").strip()
    if is_namespaced_id(raw):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"session:{digest}"


def _get(config, key, default=None):
    getter = getattr(config, "get", None)
    if not callable(getter):
        return default
    try:
        return getter(key, default)
    except TypeError:  # 只有 get(key) 的替身
        return getter(key)


_PERSISTED_MISSING = object()


def _get_persisted_or_get(config, key, default=None):
    """优先从已提交快照（persisted_get）读取；仅当不存在该方法或读取抛异常时回退普通 get。

    缺键或返回默认值时使用安全默认 `default`，不得回读未保存内存。
    """
    getter = getattr(config, "persisted_get", None)
    if not callable(getter):
        return _get(config, key, default)
    try:
        value = getter(key, _PERSISTED_MISSING)
    except Exception:
        return _get(config, key, default)
    if value is _PERSISTED_MISSING or value == default:
        return default
    return value


def _declares_provider(args) -> bool:
    """这组显式 argv 里是否已经点名了 provider 或脚本 provider（空值不算）。

    判"这一轮有没有模型"的判据必须是**实际拿到手的 argv**，而不是"配置里那条路
    有没有产出参数"：调用方显式传 `--provider openai --model X` 与从设置里读出来
    是同一件事，前者被判成"没有模型"会让一条合法接线永久无法提交。
    """
    tokens = [str(item) for item in (args or ())]
    for index, token in enumerate(tokens):
        name, sep, inline = token.partition("=")
        if name not in ("--script", "--provider"):
            continue
        value = inline if sep else (tokens[index + 1] if index + 1 < len(tokens) else "")
        if value.strip():
            return True
    return False


# ---------------------------------------------------------------- 回合
@dataclass
class _Snapshot:
    """一次"要不要通知界面"的判据（避免每次超时都重画）。"""

    sequence: int = -1
    frames: int = -1
    approvals: int = -1
    terminal: str = ""
    note: str = ""


class HarnessTurn:
    """一轮 Harness 回合（提交之后由它把事件变成视图与动作）。

    线程模型：`start()` 起一条消费线程；`wait()` 在**调用线程**里消费（headless 用）。
    两者不可同时用（`next_event` 是单消费者队列），由 :meth:`_claim_consumer` 兜住。

    占用的粒度是**连接**（不是本对象）：共享连接上同时只许一个回合消费队列，见
    :meth:`_claim_connection`。终态、`close()`、消费结束都会把占用还回去。
    """

    def __init__(
        self,
        client: HarnessClient,
        identity: SessionIdentity,
        *,
        submission: Submission | None = None,
        turn_id: str = "",
        reasoning_expanded: bool = False,
        on_view: Callable[[Any], None] | None = None,
        on_terminal: Callable[[Any], None] | None = None,
        approval_decider: Callable[[ApprovalRequest], str | None] | None = None,
        terminal_timeout: float | None = None,
        clock: Callable[[], float] | None = None,
        poll_interval: float = POLL_INTERVAL,
        context=None,
        on_fault: Callable[[TurnFault], None] | None = None,
    ):
        #: 本轮的上下文快照（`harness_context.HarnessContext`）：报告/测试按它的
        #: `digest` 与 `sections` 对齐"到底映射了什么"，不靠自述。
        self.context = context
        self.client = client
        self.identity = identity
        self.submission = submission
        self.turn_id = str(turn_id or "")
        #: **线上**回合 id（harness 在 `start_turn` 里生成，随提交回执 `turnId` 回来）。
        #: 与上面的 `turn_id`（产品侧的轮次标签，用来做 nonce/账本）是两件事：
        #: 这个才是"等哪个回合的终态""停哪个回合"的作用域。
        self.harness_turn_id: str = ""
        #: 显式墙钟上限（秒）；`None` = 无产品侧墙钟，长任务由 Harness 自身策略与
        #: 用户停止收口，产品只在传输/心跳失联时抛故障。
        self.terminal_timeout = (
            None if terminal_timeout is None else float(terminal_timeout)
        )
        self._clock = time.monotonic if clock is None else clock
        self.poll_interval = max(0.01, float(poll_interval))
        self.view_projection = view_mod.HarnessProjection(
            client.projection(identity), reasoning_expanded=reasoning_expanded
        )
        #: 构造时的回合作用域基线（见 `_own_terminal`）：分支上已经有的那个终态属于
        #: **上一个**回合，除非本回合的第一条事件让代次前移。
        baseline = self.canonical()
        self._baseline_generation = int(getattr(baseline, "turn_generation", 0) or 0)
        self._on_view = on_view
        self._on_terminal = on_terminal
        self._on_fault = on_fault
        self._approval_decider = approval_decider
        self._consumer_lock = threading.Lock()
        self._consumer_done = False
        self._on_consumer_exit = None
        self._consumer: str = ""
        #: 是否已经占住连接的事件队列（`_claim_connection` 置位，释放时清位）。
        self._claimed = False
        self._schedule_binding = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._last = _Snapshot()
        self._last_view = None
        self._seen_approvals: dict[str, ApprovalRequest] = {}
        self._terminal_seen = False
        self.receipt: Mapping[str, Any] = {}
        self.error: BaseException | None = None
        #: 最近一次"跟丢了这一轮"的事实（`TurnFault`）；有值说明终态没到，
        #: 这一轮的结论**未知**——不是失败，也不是做成。
        self.fault: TurnFault | None = None

    # ------------------------------------------------------------ 投影
    def _snapshot_with_checkpoint(self):
        snapshot = self.view_projection.snapshot()
        projection = self.canonical()
        if projection is not None:
            with projection.read_lock():
                if projection.turn_id == snapshot.turn_id:
                    note = projection.diagnostic_note
                    full_note = getattr(projection, "diagnostic_full_note", "") or note
                else:
                    note = ""
                    full_note = ""
            if note.startswith("Stop checkpoint ("):
                if not snapshot.terminal_state:
                    return replace(snapshot, note=note, note_full=full_note)
                return replace(
                    snapshot,
                    note_full=full_note,
                    summary_detail="\n".join(filter(None, (snapshot.summary_detail, full_note))),
                )
            if full_note:
                return replace(snapshot, note_full=full_note)
        return snapshot

    def view(self):
        """当前视图（面板/气泡/job/headless 的唯一来源）。"""
        if (
            self._thread is not None
            and threading.current_thread() is not self._thread
            and self._claimed
            and self._last_view is not None
        ):
            return self._last_view
        return self._snapshot_with_checkpoint()

    def canonical(self):
        return self.client.projection(self.identity)

    @property
    def terminal(self) -> bool:
        """**本回合**是否已经落终态（分支上别的回合的终态不算）。"""
        return self._own_terminal(self.view())

    @property
    def cancelling(self) -> bool:
        return bool(self.view_projection.cancelling)

    def set_reasoning_expanded(self, expanded) -> None:
        self.view_projection.set_reasoning_expanded(expanded)

    # ------------------------------------------------------------ 动作
    def submit(self):
        """真正提交（幂等键在 `submission` 里：同一 nonce 重放不会产生第二个回合）。"""
        if self.submission is None:
            raise HarnessUnavailable("this turn has no submission to send")
        if self._schedule_binding is not None:
            # claim 也放进 try：占连接失败同样要退役绑定（`_release_connection` 是唯一
            # 无条件退役的地方），否则"恰好一次"只由调用方关回合来担保。
            try:
                self._claim_connection()
                result = self.client.submit(self.submission, schedule_owner=self)
            except BaseException:
                self._release_connection()
                raise
        else:
            result = self.client.submit(self.submission)
        self._note_receipt(result)
        return result

    def replay(self):
        """把**同一个提交**再发一次（传输层重试用）：幂等键就是那一份字节。

        重新装一遍上下文（`harness_context.build`）会得到新的时间块 ⇒ 新的载荷摘要 ⇒
        新的提交，这是设计如此：时间块是上下文的一部分，"同一句话过了一分钟"不是
        同一次提交。
        """
        if self.submission is None:
            raise HarnessUnavailable("this turn has no submission to replay")
        result = self.client.submit(self.submission)
        self._note_receipt(result)
        return result

    def _note_receipt(self, result) -> None:
        """记下回执并把**本回合的线上 turnId** 认下来（等终态与停止都用它）。

        回执里没有 turnId 是合法状态（载荷已受理、还没有回合接手，例如重发的
        `duplicateOf`）：这时作用域退回"回合代次"，绝不猜一个 id。
        """
        self.receipt = dict(getattr(result, "receipt", {}) or {})
        turn_id = str(self.receipt.get("turnId") or "")
        if turn_id:
            self.harness_turn_id = turn_id

    def withdraw_schedule(self) -> None:
        """这一轮不再接受 schedule 委托：已挂出来的卡撤回，迟到的定向帧不再进卡。

        撤的就是 `cancel()` 用的**同一个**入口（`_schedule_binding.withdraw` →
        `client.revoke_schedule_owner(self)`：连接上按 owner 撤掉本轮授权、清掉在飞
        请求并回调撤卡）。区别只有一条——**不停回合**，`cancel()` 是停，这里只是把
        "谁还有资格替这一轮落盘"交回去。幂等：撤过之后 `cancel()` 再撤一次是空操作。
        """
        if self._schedule_binding is not None:
            self._schedule_binding.withdraw()

    def cancel(self, *, reason: str = "user_stop"):
        """取消 = `turn.cancel` 回执；`quiescent` 是服务端真值，本层不改写它。

        带本回合的 `harness_turn_id`：这样"停已经结束的旧回合"打到新回合上时服务端
        会明确拒绝（`-32042 not_attached`），而不是把停止投给它。还没拿到 turnId 时
        （回执无 turnId / 只 attach 的恢复回合）退回分支级语义，与修前逐字相同。
        """
        client, identity, reason, turn_id = self.cancel_basis(reason=reason)
        try:
            return client.cancel(identity, reason=reason, turn_id=turn_id)
        except Exception:  # noqa: BLE001 - 回执失败不该吞掉"正在停下"的状态
            self.cancel_failed()
            raise

    def cancel_basis(self, *, reason: str = "user_stop"):
        """GUI 线程定格取消所需的纯数据；RPC 在 worker 上用它发 `turn.cancel`。"""
        self.withdraw_schedule()
        self.view_projection.cancelling = True
        return self.client, self.identity, reason, self.harness_turn_id

    def cancel_failed(self) -> None:
        """取消回执失败：撤回本地"正在停下"的标记（只在 GUI 线程调用）。"""
        self.view_projection.cancelling = False

    def cancel_resolution(self, *, wait_seconds: float = 5.0):
        """读本回合的取消裁决记录（A6 的公开面：`cancel_resolution` 事件）。

        记录**按设计**晚于终态发布（终态是逻辑封口，记录补物理静止的作证），所以刚拿到
        `cancelled` 时它可能还没落库：这里在 `wait_seconds` 内重试，等到就返回。

        返回 `{"turnId", "eventId", "sequence", "record"}`；读完且确实没有返回 `None`
        （这种回合按契约不该存在，调用方要如实说出来）；读失败/记录缺字段会抛错——
        "读不到"不是"没问题"。
        """
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            found = self.client.cancel_resolution(
                self.identity, turn_id=self.harness_turn_id
            )
            if found is not None or time.monotonic() >= deadline:
                return found
            time.sleep(0.05)

    def reconcile_operation(
        self,
        operation_id: str,
        resolved_state: str,
        *,
        note: str = "",
        evidence_ref: str = "",
        turn_id: str = "",
    ) -> dict:
        """人工核对一件结果未知的 operation（D4.5-A1 的唯一人工入口）。

        回合身份默认取本回合的 `harness_turn_id`；打开历史会话时（`attach_turn`）
        由调用方给 `turn_id`。核对**不重放**原 operation，也不把结果改写成成功。
        """
        key = str(turn_id or self.harness_turn_id or "").strip()
        return self.client.reconcile_operation(
            self.identity,
            turn_id=key,
            operation_id=operation_id,
            resolved_state=resolved_state,
            note=note,
            evidence_ref=evidence_ref,
        )

    def steer(self, text: str, *, message_id: str = "", nonce: str = ""):
        """忙时插话：带 `intentKind=steering` 与**目标 `turnId`** 的提交（不另起回合）。

        目标必须点名：`payload.turnId` 让引擎只把这句话交给那一个仍在跑的回合。T 已经
        结束（哪怕 GUI 的终态回调还排在队列里）时引擎回 `-32042 not_attached` 并留下一条
        `undelivered` 的转向回执——**不会**另起一个没人消费的新回合，也不会投给分支上
        后来的那一轮（复审 P1-03）。

        拿不到本回合的线上 id（回执没有 `turnId`）就不发：不点名的插话在引擎那边会被
        当成一次**普通新提交**，那正是这条缺陷的另一半。
        """
        #: 本次插话实际构造的 Submission（写前清空）：lane 在写后丢 ACK 时据此记下
        #: 线缆上真实的 `submissionId`，不重算第二份幂等键。
        self.steer_submission = None
        payload = {"text": str(text or "")}
        if not payload["text"].strip():
            raise ValueError("steering text must not be empty")
        target = str(self.harness_turn_id or "")
        # `_closed` 用 getattr：`tests/test_assistant_steer_plan.py` 把本方法绑到一个只有
        # `identity/client/harness_turn_id` 的替身上（真方法、真 client），attr 直接取会
        # 抛 AttributeError，把"这一轮还开着"读成崩溃。
        if not target or getattr(self, "_closed", False):
            raise HarnessUnavailable("this turn has no live harness turn to steer")
        submission_id = derive_submission_id(
            self.identity, payload, nonce or message_id or uuid.uuid4().hex
        )
        submission = Submission(self.identity, submission_id, payload)
        self.steer_submission = submission
        return self.client.steer(submission, turn_id=target)

    def prepare_approval(self, request_id: str):
        """GUI 线程找回这一条待批请求（revision/digest 取自请求自身，不猜）。"""
        request = self._seen_approvals.get(request_id)
        if request is None:
            request = next(
                (item for item in self.pending_approvals() if item.request_id == request_id),
                None,
            )
        if request is None:
            raise HarnessUnavailable(f"no pending approval {request_id!r}")
        return request

    def forget_approval(self, request_id: str) -> None:
        """审批回执已经在路上结算：这条本地待批登记可以摘掉。"""
        self._seen_approvals.pop(request_id, None)

    def approve(self, request_id: str, decision: str):
        """审批第二跳。缺省的 revision/digest 取自**那条请求自身**（不答错目标）。"""
        request = self.prepare_approval(request_id)
        result = self.client.respond_approval(request, decision)
        self.forget_approval(request_id)
        return result

    def pending_approvals(self) -> tuple[ApprovalRequest, ...]:
        return self.canonical().pending_approvals()

    def resume(self, *, cursor_sequence: int | None = None):
        """断线/重启之后接着看：以已应用高水位为游标 attach，只补不重放。"""
        return self.client.attach(
            self.identity,
            cursor_sequence=(
                self.canonical().applied_sequence
                if cursor_sequence is None
                else int(cursor_sequence)
            ),
            want_diagnostics=True,
        )

    # ------------------------------------------------------------ 消费
    def _claim_consumer(self, who: str) -> None:
        with self._consumer_lock:
            if self._consumer and self._consumer != who:
                raise RuntimeError(
                    f"this turn is already consumed by {self._consumer!r}; "
                    "one queue has one consumer"
                )
            self._consumer = who
        self._claim_connection()

    def _claim_connection(self) -> None:
        """在**连接**粒度上占住事件队列（一条队列只许一个消费者）。

        幂等；占不到就带着明确原因失败——绝不静默排队，也绝不两个泵同抢一个队列
        （那会把 A 的审批交给 B 的决策方）。
        """
        if self._claimed:
            return
        claim = getattr(self.client, "claim_consumer", None)
        if claim is None:  # 客户端替身（测试）没有这道闸
            self._claimed = True
            return
        if not claim(self):
            raise HarnessUnavailable(shared_connection_busy_text())
        self._claimed = True

    def _release_connection(self) -> None:
        """收口这一轮：先还连接上的队列占用（占住了才还），再退役 schedule 绑定。

        退役是**独立**的一步，不是"还占用"的附赠：绑定在 claim 之前就建好了，回合建好
        却在占连接这一步之前失败的路径（attach 被拒、stdio 上另一面板恰在两步之间占住
        了连接）同样要把那份子 QObject 交回去。幂等：两次调用只退役一次。
        """
        if self._claimed:
            release = getattr(self.client, "release_consumer", None)
            if release is not None:
                release(self)
            self._claimed = False
        self._retire_schedule_binding()

    def _retire_schedule_binding(self) -> None:
        """把这一轮的 schedule 绑定交回 GUI 退役（换出即失效，所以恰好一次）。"""
        binding, self._schedule_binding = self._schedule_binding, None
        if binding is not None:
            binding.bridge.retire(binding)

    def start(self) -> "HarnessTurn":
        """起消费线程（面板用）：视图变化与终态都从这里回调出去。"""
        self._claim_consumer("thread")
        if self._thread is not None:
            return self
        snapshot = self.view()
        if not self._own_terminal(snapshot):
            self._publish(snapshot=snapshot)
        self._thread = threading.Thread(
            target=self._run, name="assistant-harness-turn", daemon=True
        )
        self._thread.start()
        return self

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def wait(self, timeout: float | None = None):
        """在**本线程**里消费到终态（headless 用），返回最后一帧视图。"""
        self._claim_consumer("caller")
        return self._pump(timeout if timeout is not None else self.terminal_timeout)

    def _run(self) -> None:
        try:
            self._pump(self.terminal_timeout)
        except BaseException as error:  # noqa: BLE001 - 消费线程的失败必须可见
            self.error = error
            log.warning("harness 回合消费结束（异常）：%s", error)
            # The watchdog publishes a confirmed terminal in _pump; a timeout here
            # means settlement was not confirmed.
            if not isinstance(error, HarnessTimeout):
                self._publish(force=True)
                if self._terminal_seen:
                    return
            # H0-F06：异常只写 `self.error` 与日志，界面就永远不知道这一轮已经跟丢了
            # （`_publish(force=True)` 没有终态就不会触发 terminal 回调），断链之后
            # 面板一直显示"正在处理"。所以这里按回合送一条**独立的故障通知**：
            # 它说"结果未确认"，不冒充终态，也不给自动重发。
            self._report_fault(error)
        finally:
            with self._consumer_lock:
                self._consumer_done = True
                callback, self._on_consumer_exit = self._on_consumer_exit, None
            if callback is not None and not self._terminal_seen:
                self._safe(callback)
            self._hand_off_callbacks()

    def on_exit_without_terminal(self, callback) -> None:
        """关窗与消费者退出可任意先后。已投递的终态自己负责收口。"""
        with self._consumer_lock:
            if self._thread is not None and not self._consumer_done:
                self._on_consumer_exit = callback
                return
        if not self._terminal_seen:
            self._safe(callback)

    def _hand_off_callbacks(self) -> None:
        """消费线程收尾：把回调里那份引用交给 GUI 线程释放。

        消费线程手里的 `on_view` / `on_terminal` / `on_fault` 是跳板的投递口，也就是跳板
        QObject 的一份引用。最后一个引用在哪个线程放手，C++ 对象就在哪个线程析构；在消费
        线程析构它会在 Qt 的排队事件表里留下一个已删除的接收方。跳到 GUI 线程放手只改
        "谁最后放手"，不改投递语义，也不延长跳板的语义寿命。
        """
        for callback in (self._on_view, self._on_terminal, self._on_fault):
            if callback is not None:
                qt_delivery.hand_off(callback)

    def _report_fault(self, error: BaseException) -> None:
        """把"跟丢了这一轮"送出去（幂等：同一个故障只报一次）。"""
        if self.fault is not None:
            return
        self.fault = fault_for(error)
        if self._on_fault is not None:
            self._safe(self._on_fault, self.fault)

    def _pump(self, timeout: float | None):
        """消费到**本回合**的终态；**无论怎么结束**都把连接上的队列占用还回去。

        矩阵：终态返回、超时抛出、被 `close()` 打断——三条路都在 finally 里释放，
        所以一个回合的结束不会把共享连接永久占住（下一个回合才能接上来）。

        "终态"是**本回合**的终态（`_own_terminal`）：分支上上一个回合的终态不是这一轮
        的结论。修前这里只问"投影里有没有终态"，于是新提交会立刻拿回上一回合的视图
        （D1.5-3 §1 的 `elapsedSeconds=0.01`）。

        等待只受两件事约束：调用方显式给的 `timeout`（墙钟到期才取消），以及连接
        传递的传输/心跳/进程失联（`next_event` 立刻抛故障）。没有事件不等于没有进展：
        长思考与长工具运行都不触发取消。
        """
        watchdog = TurnWatchdog(self._clock, timeout)
        try:
            while True:
                self._publish()
                if self._own_terminal(self._last_view) or self._closed:
                    return self._last_view
                remaining, reason = watchdog.remaining()
                if remaining is not None and remaining <= 0:
                    terminal = self._cancel_on_timeout()
                    if self._own_terminal(terminal):
                        self._publish(snapshot=terminal)
                        return self._last_view
                    if self._closed:
                        return self._last_view
                    raise HarnessTimeout(
                        f"no terminal state for {self.identity.session_id}: {reason}"
                    )
                poll = self.poll_interval if remaining is None else min(
                    self.poll_interval, remaining)
                try:
                    item = self.client.next_event(timeout=poll)
                except HarnessTimeout:
                    continue
                except HarnessBackpressure as error:
                    # durable 不许丢：队列溢出是可见失败，先补洞再继续看。
                    self.error = error
                    self.client.repair_gaps(self.identity)
                    continue
                if self._closed:
                    # 收口发生在`next_event` 阻塞期间：这一条已经取出来了就别再消费
                    # （另一个回合可能已经接手这条队列，谁取到谁处理会串台）。
                    return self._last_view
                if isinstance(item, SequenceGapNotice):
                    # 洞由连接侧补齐（消费线程不是读线程，所以补洞是安全的）。
                    self.client.repair_gaps(self.identity)
                    continue
                if isinstance(item, ApprovalRequest):
                    if not self._owns(item.route_identity) or (
                        item.route_identity.turn_id
                        and self.harness_turn_id
                        and item.route_identity.turn_id != self.harness_turn_id
                    ):
                        # 共享连接上别的会话的审批：本回合**不看也不答**，它已经记在
                        # 自己那条会话的投影里（`pending_approvals` 仍能取到）。
                        continue
                    self._absorb_approval(item)
                    continue
        finally:
            self._release_connection()

    def _cancel_on_timeout(self) -> view_mod.Projection | None:
        """Ask the server to stop, then return only a settled and quiescent terminal."""
        projection = self.canonical()
        with projection.read_lock():
            turn_id = self.harness_turn_id
            if not turn_id:
                if self.submission is not None and projection.turn_generation <= self._baseline_generation:
                    return None
                turn_id = projection.turn_id
        if not turn_id:
            return None
        deadline = self._clock() + 5.0
        try:
            self.client.cancel(
                self.identity, turn_id=turn_id, reason="system_timeout", timeout=5.0,
            )
        except HarnessClientError:
            # The turn may have finished just before the cancel reached the server.
            log.info("harness 回合超时后未收到取消回执：%s", turn_id, exc_info=True)
        while not self._closed:
            # Read identity, settlement facts and the published view from one snapshot.
            with projection.read_lock():
                if projection.terminal_turn_id == turn_id:
                    payload = projection.terminal_payload or {}
                    quiescence = payload.get("quiescence") or {}
                    if quiescence.get("logicalResultSettled") and quiescence.get("executionQuiescent"):
                        return self.view_projection.snapshot()
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            try:
                self.client.next_event(timeout=min(self.poll_interval, remaining))
            except HarnessTimeout:
                continue
            except HarnessClientError:
                log.warning("harness 回合超时后无法确认取消结果", exc_info=True)
                break
        if not self._closed:
            log.warning("harness 回合超时后未确认执行已静止：%s", turn_id)
        return None

    def _own_terminal(self, view) -> bool:
        """这一帧终态是不是**本回合**的终态（分支上别的回合的不算）。

        三级判据，越靠前越确定：

        1. 未指定线上回合的历史 attach 读取分支现状，指定回合的重连按下条核对；
        2. 回执带回了本回合的 `turnId`（harness 在 `start_turn` 里生成）——终态必须
           属于它，`terminalTurnId` 是那个回合的写法；
        3. 回执没有 turnId（老二进制 / 载荷已受理但还没有回合接手）——只认"本回合的
           第一条事件让投影代次前移过"的那个终态。**不**用"比构造时更新"来猜：上一回合
           的终态完全可能在构造之后才被读线程折进投影，那样猜就会拿它冒充本回合。
        """
        if not (view is not None and getattr(view, "terminal_state", "")):
            return False
        if self.harness_turn_id:
            return (view.terminal_turn_id or view.turn_id) == self.harness_turn_id
        if self.submission is None:
            return True
        return view.turn_generation > self._baseline_generation

    def _owns(self, wire_identity) -> bool:
        """这条事件是不是**本回合**那个 (session, branch) 的（跨会话的事件不消费）。"""
        return (
            str(getattr(wire_identity, "session_id", "")) == self.identity.session_id
            and str(getattr(wire_identity, "branch_id", "")) == self.identity.branch_id
        )

    def _absorb_approval(self, request: ApprovalRequest) -> None:
        self._seen_approvals[request.request_id] = request
        decider = self._approval_decider
        if decider is None:
            return
        try:
            decision = decider(request)
        except Exception:  # noqa: BLE001 - 决策方抛错 = 没人答，按不答处理
            log.warning("审批决策回调失败（这条审批继续等用户）", exc_info=True)
            return
        if decision in ("allow", "deny"):
            try:
                self.client.respond_approval(request, decision)
            except HarnessClientError:
                log.warning("审批应答失败（由服务端判过期/迟到）", exc_info=True)
                raise
            else:
                self._seen_approvals.pop(request.request_id, None)

    def _publish(self, *, force: bool = False, snapshot: view_mod.Projection | None = None) -> bool:
        """视图变化才回调（同一份摘要不重复推，界面不必自己去重）。"""
        if self._closed and not force:
            return False
        if snapshot is None:
            snapshot = self.view()
        if self.submission is None and self.harness_turn_id and (
            snapshot.turn_id != self.harness_turn_id
            or (snapshot.terminal_state and not self._own_terminal(snapshot))
        ):
            if force:
                return False
            raise HarnessUnavailable("分支投影无法确认原回合，执行结果尚未确认")
        current = _Snapshot(
            sequence=snapshot.applied_sequence,
            frames=snapshot.accepted_frames,
            approvals=len(snapshot.pending_approvals),
            terminal=snapshot.terminal_state,
            note=snapshot.note,
        )
        changed = current != self._last
        own_terminal = self._own_terminal(snapshot)
        if own_terminal:
            if not self._terminal_seen and top_up_mod.token_gate_stopped(snapshot):
                block = top_up_mod.token_top_up_block(self.client)
                if self._closed and not force:
                    return False
                snapshot = replace(snapshot, token_top_up_block=block)
            self._release_connection()
        self._last = current
        self._last_view = snapshot
        if ((changed or force) and self._on_view is not None
                and (not snapshot.terminal_state or own_terminal)):
            self._safe(self._on_view, snapshot)
        if own_terminal and (force or not self._terminal_seen):
            # 终态回调也只报**本回合**的终态：构造时投影里可能还压着上一个回合的
            # 终态，那一条不是这一轮的结论，不许当"完成"通知出去。
            self._terminal_seen = True
            if self._on_terminal is not None:
                self._safe(self._on_terminal, snapshot)
        return changed

    @staticmethod
    def _safe(callback, *args) -> None:
        try:
            callback(*args)
        except Exception:  # noqa: BLE001 - 界面回调坏了不许打死消费线程
            log.warning("harness 视图回调失败（已忽略）", exc_info=True)

    def close(self) -> None:
        """收口这一轮：停消费并**立刻**把连接上的队列占用还回去。

        面板停止/换轮、提交失败、headless 收尾都会走到这里；`_pump` 的 finally 也会
        释放（幂等），所以不会因为"先 close 后 pump 退出"而把共享连接占住。
        """
        self._closed = True
        self._release_connection()


# ---------------------------------------------------------------- 助手
class _TimedClient:
    """给真实 `HarnessClient` 的只读头查询套上调用方的超时预算（替身不强制该参数）。"""

    def __init__(self, client, timeout):
        self._client = client
        self._timeout = float(timeout)

    def __getattr__(self, name):
        return getattr(self._client, name)

    def call(self, method, params=None, *, timeout=None):
        selected = self._timeout if timeout is None else timeout
        return self._client.call(method, params, timeout=selected)


def _timed_client(client, timeout):
    if not isinstance(client, HarnessClient):
        return client
    return _TimedClient(client, timeout)


class HarnessAssistant:
    """一条助手接线的 Harness 状态机（面板与 headless 共用同一份实现）。

    `root` 是 Harness 的 store 根，**不是**产品会话库：权威会话与事件在 Harness 的
    SQLite store 里，产品侧只读它的投影。

    连接拓扑按传输形态分两种（不是同一个进程里"一份连接"）：
    **pipe**（默认）每个助手自己一份 supervisor、各自一条连接；**stdio** 一个 store 根
    只有一个 `serve`，所以连接是进程内共享的，共享连接上只许一个回合消费事件队列。
    """

    def __init__(
        self,
        config=None,
        *,
        engine: str | None = None,
        root: str | Path | None = None,
        workspace: str | Path | None = None,
        script: str | Path | None = None,
        approval: str | None = None,
        allow_interpreters: bool = False,
        profile_id: str = PROFILE_DEFAULT,
        backend_id: str = BACKEND_DEFAULT,
        transport: str | None = None,
        args: Iterable[str] = (),
        env: Mapping[str, str] | None = None,
        client_factory: Callable[..., HarnessClient] | None = None,
        supervisor: HarnessSupervisor | None = None,
    ):
        self.config = config
        self.engine = str(engine or engine_mode(config))
        self.root = Path(root) if root is not None else harness_root(config)
        # 显式参数 > 同 store 已提交投影 > 旧写根 > cwd。身份（`--workspace-id`）随后由
        # `provider_cli_detail(…, workspace=self.workspace, root=self.root)` 从**同一个**
        # store、**同一个**根查登记表得出，两者因此不会各自说一套。
        self.workspace = startup_workspace(config, self.root, workspace)
        #: 脚本 provider（开发/测试形态）。产品配置里的一键 `assistant_harness_script`
        #: 就是给"没有真实模型也能验完整链路"用的；真实 provider 走 `args`。
        self.script = str(script) if script is not None else _default_script(config)
        self.approval = str(approval or approval_mode(config))
        #: 审批档是调用方显式给的吗？显式给的东西不许被配置覆盖（换连接时也一样）。
        self._approval_explicit = approval is not None
        self.profile_id = str(profile_id)
        self.backend_id = str(backend_id)
        default_transport = (ENGINE_STDIO
                             if self.engine == ENGINE_STDIO or not platform_facts.is_windows()
                             else ENGINE_PIPE)
        self.transport = str(transport or default_transport)
        explicit_args = tuple(args)
        self._provider_from_config = not explicit_args and not self.script
        #: 调用方显式给的 `env=`（原样保留，优先级最高）。`_child_env` 只对它**自己带进来的**
        #: 名字免清除——父进程没有这个名字，或值不是父进程那份；整份 `dict(os.environ)` 里
        #: 没有一句是调用方新说的，所以那样传不会旁路 D4。
        self._explicit_env = dict(env or {})
        # 这一段接线本身说不过去的理由（空串 = 可用）：模型能力声明自相矛盾，或连接文档里
        # 的认证方式读不懂。
        launch_refusal = ""
        # 优先级：显式 argv > 脚本 provider > 设置里的真实 provider。脚本与
        # `--provider` 在 `pet-harness serve` 上是互斥的：同时给会让脚本被忽略，
        # 于是"用脚本跑的测试"会真的去打网络（R2-Wiring 实测踩到过一次）。
        if explicit_args or self.script:
            provider_args, provider_env, limits = (), {}, {}
        else:
            # 工作区身份随这一段进 argv（`--workspace-id`）：值由**这条连接要用的**工作区根
            # 派生，不是配置默认值——显式给了 `workspace=` 的调用方也必须拿到自己那一个 id。
            provider_args, provider_env, launch_refusal, limits = _provider_launch_detail(
                config, workspace=self.workspace, root=self.root)
        if self.script and not explicit_args:
            provider_args = (*provider_args, *workspace_identity_args(config, self.workspace, self.root))
        self.args = explicit_args or (*extra_args(config), *provider_args)
        # 轮内检查点模式由真实启动参数启用；不注入默认请求数/墙钟上限。
        # 换代重算也走同一个参数装配点。
        self.args = with_budget_args(self.args, self.config, scripted=bool(self.script))
        #: 与 argv 同一次计算的界面额度事实。脚本或显式 argv 不经这里组装，事实留空。
        self.model_limits: dict[str, Any] = limits
        # 无人值守的 `allow` 档必须能回答唯一那条**可预先回答**的硬护栏问：
        # `HG-EXEC-INTERPRETER`（跑 python/node 这类解释器）。不加这一条，Yolo 只免掉
        # 工具自己声明的审批，硬护栏照样 Ask，而 headless 没有回答面 ⇒ 一律
        # `noninteractive_default_deny`，exec.run 永远 `not_started`（2026-11-13 D4
        # 打包实测：模型重写文件到回合失败）。harness 侧对这条 opt-in 的口径是窄的
        # ——只有 ask 清单全在档位点名的规则里时才生效，敏感路径/私网/不透明命令照旧
        # fail-closed（crates/pet-permission `exec_ask_answered`）。**这是旧写法**：
        # 同一条授权现在也有可见档位（下面那几行），两者在 Harness 侧是同一个判断。
        if allow_interpreters and "--allow-interpreters" not in self.args:
            self.args = (*self.args, "--allow-interpreters")
        # 记忆注入开关：产品既有设置 → 引擎启动参数。显式 argv 自己写了 `--memory` 就以它
        # 为准；否则按配置追加（与执行档同一取向：可见设置是权威，显式 argv 只覆盖它点名
        # 的那一项）。缺省即开，所以旧 argv 一个字都不变。
        self._memory_owned = config is not None and not _flag_stated(self.args, MEMORY_FLAG)
        self._memory_on = harness_context.history_memory_enabled(config)
        #: 扣掉记忆声明之前的 argv。换连接时用它重算，避免把 `--memory` 叠两遍。
        self._args_before_memory = self.args
        if self._memory_owned:
            self.args = (*self.args, *memory_args(config))
        # 执行档（W9-EXEC-TIER）：可见档位才是权威，子进程 argv 只由 `exec_tier_args`
        # 这一处翻译。`config` 缺失时**什么都不声明**——一个没有配置的对象没有用户说过
        # 的话可以转达，凭空补一个档位就是替用户下授权。
        #: 扣掉档位那一条之后的 argv。换连接时用它重算，避免把 `--exec-tier` 叠两遍。
        self._args_before_tier = self.args
        self._tier_explicit = EXEC_TIER_FLAG in self.args
        if config is not None:
            tier_args = exec_tier_args(config, explicit=self.args)
            if tier_args:
                self.args = (*self.args, *tier_args)
        # 子进程环境：显式传入的优先；provider 密钥只在这一份里（不进 argv）。
        #: 这一代**产品自己解析出的** provider 覆盖（有 key 时就是 `{PROVIDER_KEY_ENV: key}`）。
        #: `_child_env` 只凭这一格回答"这一代有没有 key"：`self.env` 里混着继承来的
        #: `os.environ`，从那里判不出哪把是产品给的、哪把是父进程带进来的。
        self._provider_env = dict(provider_env)
        self.env = None
        if env is not None or provider_env:
            merged = dict(os.environ)
            merged.update(provider_env)
            merged.update(dict(env or {}))
            self.env = merged
        #: 这一份接线**为什么不能提交**（空串 = 能提交）。没有脚本 provider 又没有
        #: 真实 provider 时产品在这里就拒绝：Harness 那边**没有**后备（A11 把那段占位
        #: 脚本删掉了），它会带着 `no model backend` 直接起不来，用户拿到的是子进程退出
        #: 而不是一句"去设置里选个模型"。**只挡提交**：断线恢复（`attach_turn`）不需要
        #: 模型，不该被这一条拦住。
        #:
        #: 判据是"这一轮**实际**拿不到 provider"，不是"provider_cli 这一路没给参数"：
        #: 调用方显式传进来的 `--provider`/`--script` 同样算数，否则一条合法的显式
        #: 接线会被当成"没有模型"而永久无法提交。
        self.model_refusal = ""
        if launch_refusal:
            # 这一段接线自己错了（能力声明自相矛盾 / 认证方式读不懂）：把**原因**交给用户看，
            # 而不是拿一串少了半截的参数去起服务、让 Harness 在第一次请求时才报一个看不懂的错。
            self.model_refusal = launch_refusal
        elif (
            self.engine != ENGINE_OFF
            and not self.script
            and not provider_args
            and not _declares_provider(explicit_args)
        ):
            self.model_refusal = (
                "没有可用的模型服务商：执行引擎需要服务商设置或"
                "显式的脚本 provider；不会用测试脚本顶替")
        self._client_factory = client_factory
        self._supervisor = supervisor
        #: 这份 supervisor 的归属：`shared`（进程内注册表里的 stdio 那一份）/
        #: `own`（管道形态自己的那一份）/ 空串（外部注入，不由我们收口）。
        self._supervisor_scope = ""
        self._lease = None
        self._schedule_turn = None
        self._client: HarnessClient | None = None
        self._attached: set[tuple[str, str]] = set()
        self._lock = threading.RLock()
        self._closed = False
        #: 现在这条连接是按哪一份**能力声明**起的（F01）。子进程的启动环境是进程级
        #: 事实，改配置不会自己生效——见 :meth:`apply_capability_policy`。
        self._policy = capability_policy(self.config)
        #: 现在这条连接的**模式位**（执行档 × 审批档）。它与三开关是同一类事实：
        #: `--exec-tier` 与 `--approval` 都进了子进程 argv，一个 `serve` 进程会跨回合
        #: 一直活着。W13-MODE 的 chip 改了这两件事之后，不换连接就等于"控件说改了、
        #: 执行层还按旧的跑"——那正是用户在宽档上会立刻发现的落差。
        self._mode = self._mode_now()
        #: 现在这条连接的**主机能力声明指纹**（`host_tools_env` 的那份环境，B10/B11 +
        #: X2 §16.8）。它同样是启动事实：联网搜索的开/关、引擎名、要不要 Key 都写在里面，
        #: Rust 侧只读一次。`None` = 还没有连接，因此没有"旧声明"可谈（下次 `_child_env`
        #: 自然带上现在这一份）。
        #: 存的是**指纹**不是那份 env：带 Key 的后端里 env 有搜索 Key 的明文，判据只需要
        #: "一样不一样"，不该为此在进程里多留一份明文（见 `host_tools_fingerprint`）。
        self._host_tools_fingerprint: str | None = None
        #: F2 Task 3：**已配置角色**各自的连接密钥那一份环境的指纹。与上面两个是同一类
        #: 启动事实（进子进程环境、`serve` 只读一次）：角色换到另一条连接、换了凭据条目、
        #: 或者那条连接终于有 key 了，都必须换代，否则子进程还拿着上一代的那几把。
        #: 存指纹不存那份 env：它里面就是凭据明文本身（见 `env_fingerprint`）。
        self._role_keys_fingerprint: str | None = None
        #: 这一代**主模型自己那把 key**（`_provider_env`，也就是 `PROVIDER_KEY_ENV` 那一格）
        #: 的指纹，同样是启动事实。**argv 看不见它**：`--api-key-env` 点名的是变量名，不是
        #: 值——用户在同一条连接上重存一次 key（认证方式、地址、模型都没动），argv 逐字节
        #: 相同，只有这份环境变了。不比它，跑着的 `serve` 就一直拿旧 key 发请求（"沿用旧
        #: 认证"），而用户在设置页明明已经改过。
        self._provider_env_fingerprint: str | None = None

    # ------------------------------------------------------------ 生命周期
    def available(self) -> bool:
        """这一侧到底能不能用（引擎开着 + 二进制在 + 有 provider）。不碰进程、不发请求。"""
        return self.unavailable_reason() == ""

    def _resync_launch_facts(self) -> None:
        """把 argv 里那两条**用户可能刚改过**的启动事实重算一遍。

        只重算"配置说了算"的那两条（审批档、执行档），而且只在调用方**没有**显式给过的时候
        才重算：显式 argv / 显式 `approval=` 比配置更具体，这是这个对象一直以来的取向。
        """
        if self.config is None:
            return
        if not self._approval_explicit:
            self.approval = approval_mode(self.config)
        if not self._tier_explicit:
            self.args = (*self._args_before_tier, *exec_tier_args(self.config))

    def _mode_now(self) -> tuple[str, str]:
        """这一刻配置说的模式位（执行档, 审批档）。"""
        if self.config is None:
            return ("", "")
        return (exec_tier(self.config), approval_mode(self.config))

    def apply_capability_policy(self) -> bool:
        """把"用户此刻关掉了什么"落实到执行层，返回是否换了连接。

        为什么必须在这里换：用户的三开关是 `serve` 进程的**启动**事实（Rust 侧在
        `PolicyConfig::for_workspace` 里只读一次），而一个 `serve` 进程会跨回合一直
        活着。不换连接，用户关掉工具之后执行层会按旧策略继续跑——那正是 F01 在
        "回合之间"的形态（设置页说关了，执行层照跑）。

        正在跑的回合占着连接时**不换**（换等于把那一轮打断）：下一次提交时再换，
        而那时才会真正派发新的调用。

        同一处还管**主机能力声明**（联网搜索后端 / 引擎名 / 搜索 Key，B10/B11 + X2 §16.8）：
        它进的是子进程环境，也是启动事实，所以开/关搜索、换引擎、换 Key 与三开关一样，
        改了就换代（比较用指纹，明文不进日志、不进快照）。

        **主模型自己那把 key 也是启动事实**（`providerKey`）：`--api-key-env` 只点名变量名，
        同一个凭据条目换了值的时候 argv 一位不变，只有子进程环境变了（`authMode` 反过来
        是 argv：`--auth-mode` 在不在、`--api-key-env` 在不在，都进 `provider` 那一组）。
        两种都换代，跑着的那条连接才不会被"沿用旧认证"。
        """
        declaration = capability_policy(self.config)
        mode = self._mode_now()
        # B10/B11 + X2 §16.8：主机能力声明（联网搜索后端 / 技能根 / 文档后端）与三开关、
        # 模式位是**同一类**启动事实——它进的是子进程环境，而 `serve` 只读一次。用户打开
        # 搜索、换引擎、换 Key 之后不换代，执行层就一直按旧声明跑（界面上却写着"开着"）。
        #
        # 这份比较值可能含搜索 Key 的明文（`host_tools_env` 把值放进 `WEB_SEARCH_KEY_ENV`），
        # 所以不拿它本身当快照、也不打印：换算成指纹再比（`host_tools_fingerprint`），
        # 需要说明换代原因时只报"哪一组变了"（见下面的 `reasons`）。
        #
        # `self._host_tools_fingerprint is None` = 还没有连接过：没有"旧声明"可谈，改动会在
        # 下次 `_child_env()` 自然生效，不该为此白换一次（每换一次都等于重起一次服务）。
        host_tools = host_tools_env(self.config, workspace=self.workspace)
        host_tools_fingerprint_now = host_tools_fingerprint(host_tools)
        host_tools_changed = (self._host_tools_fingerprint is not None
                              and host_tools_fingerprint_now != self._host_tools_fingerprint)
        # F2 Task 3：角色连接的密钥映射与上面几项是**同一类**启动事实（进子进程环境，
        # `serve` 只读一次）。角色换到另一条连接、换了凭据条目、或那条连接终于有 key 了
        # 而不换代，子进程就一直拿着上一代那几把——用户改完设置却没有任何效果。
        # 同样只比较指纹：那份 env 里是凭据明文本身。
        role_keys = self._role_credential_env()
        role_keys_fingerprint_now = role_credential_fingerprint(role_keys)
        role_keys_changed = (self._role_keys_fingerprint is not None
                             and role_keys_fingerprint_now != self._role_keys_fingerprint)
        provider_args = self._args_before_tier
        provider_env = {}
        refusal = self.model_refusal
        limits = self.model_limits
        # 记忆注入开关也是启动事实（`--memory off` 进 argv，`serve` 只读一次）。显式 argv
        # 由调用方自己声明，产品不代管；配置驱动 / 脚本启动则由这一层重算。
        memory_on = (harness_context.history_memory_enabled(self.config)
                     if self._memory_owned else self._memory_on)
        memory_changed = self._memory_owned and memory_on != self._memory_on
        if self._provider_from_config:
            fresh, provider_env, refusal, limits = _provider_launch_detail(
                self.config, workspace=self.workspace, root=self.root)
            provider_args = with_budget_args(
                (*extra_args(self.config), *fresh, *memory_args(self.config)), self.config)
        elif self._memory_owned:
            provider_args = (*self._args_before_memory, *memory_args(self.config))
        # 主模型那把 key 与上面几项同类（进子进程环境、`serve` 只读一次），而 argv 里只有
        # 变量名——同一个凭据条目换了值，只在这一份里有差别。比较用指纹，不打印明文。
        provider_env_fingerprint_now = env_fingerprint(provider_env)
        provider_env_changed = (self._provider_env_fingerprint is not None
                                and provider_env_fingerprint_now
                                != self._provider_env_fingerprint)
        if (declaration == self._policy and mode == self._mode
                and provider_args == self._args_before_tier
                and limits == self.model_limits and not host_tools_changed
                and not role_keys_changed and not provider_env_changed
                and not memory_changed):
            return False
        # 换代原因只报**组名**（值可能是凭据）：够排查"为什么这一轮换连了"，又不会漏明文。
        reasons = [name for name, changed in (
            ("capability", declaration != self._policy),
            ("mode", mode != self._mode),
            ("provider", provider_args != self._args_before_tier
             or limits != self.model_limits),
            ("providerKey", provider_env_changed),
            ("hostTools", host_tools_changed),
            ("roleKeys", role_keys_changed),
            ("memory", memory_changed),
        ) if changed]
        # 新连接要**按用户刚改的那一份**起：`--exec-tier` 与 `--approval` 是 argv 里的
        # 启动事实，`__init__` 只快照了一次，不重算就等于换了一条跑旧档位的连接。
        with self._lock:
            lease, client = self._lease, self._client
            if client is not None and getattr(client, "consumer_busy", False):
                return False
            self._args_before_tier = provider_args
            self.model_limits = limits
            self._resync_launch_facts()
            self.model_refusal = refusal
            if self._provider_from_config:
                self._provider_env = dict(provider_env)
                self.env = {**os.environ, **provider_env, **self._explicit_env}
            self._lease, self._client = None, None
            self._attached.clear()
        self._close_connection(lease, client)
        self._policy = declaration
        self._mode = mode
        self._memory_on = memory_on
        # 这一代连接按这份声明起：指纹与"活着的那一份"同步（忙时上面已提前返回，
        # 所以那一刻什么都没承诺，下次提交会重新判一次）。
        self._host_tools_fingerprint = host_tools_fingerprint_now
        self._role_keys_fingerprint = role_keys_fingerprint_now
        self._provider_env_fingerprint = provider_env_fingerprint_now
        if reasons:
            log.info("harness 启动事实变了，换一条连接：%s", ",".join(reasons))
        return True

    def unavailable_reason(self) -> str:
        """为什么不能用（空串 = 能用）。界面与 headless 都拿这一句话说明失败原因。"""
        if self.engine == ENGINE_OFF:
            return "执行引擎已关闭"
        try:
            locate_pet_harness()
        except HarnessBinaryMissing:
            return "找不到执行引擎"
        return ""

    def submit_refusal(self) -> str:
        """提交这一轮会失败的原因（空串 = 可以提交）。恢复/只读不需要它。"""
        return self.model_refusal

    def client(self) -> HarnessClient:
        """当前连接；失效了就**先收口旧的**再换一条新的。

        换连不是"把字段换个值"：旧 lease 的引用计数要落地（否则 supervisor 永远以为
        还有人占着，服务不停），stdio 的旧子进程要真的退出（否则它握着 store 的
        lease，新起的 serve 立刻被拒）。
        """
        with self._lock:
            if self._closed:
                raise HarnessUnavailable("Harness assistant is closed")
            if self._client is not None and self._client.failure is None:
                self._bind_memory_service()
                return self._client
            lease, client = self._lease, self._client
            self._lease, self._client = None, None
        self._close_connection(lease, client)
        with self._lock:
            if self._closed:
                raise HarnessUnavailable("Harness assistant is closed")
            # 另一个线程可能刚刚换好了连：有活的就直接用（不要白起一个服务）。
            if self._client is not None and self._client.failure is None:
                return self._client
            # 换了新连接：旧连接上的订阅全部作废，重新 attach 才算数。
            self._attached.clear()
            self._client = self._open_client()
            self._bind_memory_service()
            from ..chat.memory_migration import import_on_connect

            service = self._memory_service()
            config_dir = getattr(self.config, "dir", None)
            if service is not None and config_dir:
                import_on_connect(service, config_dir)
            return self._client

    def compact_session(
        self,
        session_id: str = "",
        *,
        branch_id: str = "",
        timeout: float | None = None,
    ):
        """`session.compact` 手动压缩：复用当前连接，不创建普通回合。

        `session_id` 可以是产品会话 id 或线上 namespaced id；`branch_id` 显式优先，
        否则按当前分支登记/在线权威解析。连接层返回结构化 `SessionCompactResult`，
        主回合运行/分支被占的 `-32002` 由连接层原样抛出，调用方按 busy 处理，绝不排队。
        """
        raw_session = str(session_id or "").strip()
        if not raw_session:
            raise ValueError("compact needs a session id")
        client = self.client()
        identity = self._history_identity(
            raw_session,
            client=client,
            branch_id=str(branch_id or "") or BRANCH_DEFAULT,
            timeout=timeout,
        )
        return client.compact_session(
            identity.session_id, identity.branch_id, timeout=timeout)

    compact = compact_session

    def ask_side_question(
        self,
        question: str,
        *,
        session_id: str = "",
        branch_id: str = "",
        side_question_id: str = "",
        resume: bool = False,
        timeout: float | None = None,
    ) -> SideQuestionResult:
        """`/btw` 独立只读副会话：复用当前连接，主线不创建旁路回合。

        只发 `session.sideConversation`，不会写主会话 transcript、不会触发 compact/goal/review；
        `session_id` 可以是产品会话 id 或已 namespaced 的线上 sessionId（统一经
        `session_token` 得到线上 id）。当前分支通过既有的 `_history_identity` /
        `message_recall.resolve_harness_branch` 解析成明确 `branchId` 再传给客户端，
        不会静默落到别的分支；显式 `branch_id` 优先。`side_question_id` 可由调用方预生
        成，使取消请求在响应到达前就能点名这一次旁路问答。失败由连接层抛错，调用方按
        失败呈现，绝不伪造回答。
        """
        text = str(question or "").strip()
        if not text:
            raise ValueError("side question must not be empty")
        raw_session = str(session_id or "").strip()
        if not raw_session:
            raise ValueError("side question needs a session id")
        client = self.client()
        identity = self._history_identity(
            raw_session,
            client=client,
            branch_id=str(branch_id or "") or BRANCH_DEFAULT,
            timeout=timeout,
        )
        kwargs = {
            "branch_id": identity.branch_id,
            "timeout": timeout,
        }
        if resume:
            kwargs["resume"] = True
        caller_id = str(side_question_id or "").strip()
        if caller_id:
            kwargs["side_question_id"] = caller_id
        return client.side_question(identity.session_id, text, **kwargs)

    def cancel_side_question(
        self,
        side_question_id: str,
        *,
        session_id: str = "",
        branch_id: str = "",
        timeout: float | None = None,
    ):
        """取消一个在途 `/btw` 旁路问答：复用当前连接，只停这一次旁路请求。

        只发 `session.sideQuestionCancel`；返回服务端真实业务状态
        （`cancel_requested` / `already_finished` / `not_found`），不影响主回合或其他
        旁路问答。`branch_id` 给出时作为归属校验一并发送，省略时由服务端按唯一 id 归属
        校验（仍要求 `session_id` 匹配）。
        """
        raw_id = str(side_question_id or "").strip()
        if not raw_id:
            raise ValueError("side question id must not be empty")
        raw_session = str(session_id or "").strip()
        if not raw_session:
            raise ValueError("cancelling a side question needs a session id")
        branch = str(branch_id or "").strip() or None
        return self.client().side_question_cancel(
            session_token(raw_session),
            raw_id,
            branch_id=branch,
            timeout=timeout,
        )

    # ------------------------------------------------------------ 记忆绑定
    def _memory_service(self):
        """只给当前可用的连接；断连不会恢复旧文件的写权限。"""
        client = self._client
        if (client is None or getattr(client, "failure", None) is not None
                or not getattr(client, "connection_usable", True)):
            return None
        from ..chat.memory_client import HarnessMemoryService

        return HarnessMemoryService(client)

    def _bind_memory_service(self) -> None:
        """登记活连接提供者和它接管的旧记忆配置根。"""
        from ..chat import memory_binding

        memory_binding.use_provider(self._memory_service, config_dir=getattr(self.config, "dir", None))

    def _close_connection(self, lease, client) -> None:
        """收口一次连接：先放租约（引用计数 + 该关的连接），没有租约才直接关连接。

        有租约时**不能**再直接 `client.close()`：共享租约（mode=`shared`）下那条连接
        还属于别的占用方，直接关等于把别人的连接打断。
        """
        try:
            if self._schedule_turn is not None:
                from .schedule_host_wiring import withdraw_turn

                withdraw_turn(self, client)
            if lease is not None:
                lease.close()
            elif client is not None:
                client.close()
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.warning("harness 连接关闭失败（已忽略）", exc_info=True)

    def _refuse_when_connection_is_busy(self, client: HarnessClient) -> None:
        """共享连接已被占用时，**在构造上下文/提交之前**就明确拒绝（便宜且最早的判断）。

        只在 stdio（唯一会共享连接的形态）上判：管道形态每个助手自己一份 supervisor
        与自己的连接（见 :meth:`_ensure_supervisor`），这条判据在那里永远不成立。
        权威登记在 :meth:`submit_turn` 里（构造出 `HarnessTurn` 后立刻
        `_claim_connection`，从提交那一刻起占住）；这里是同一份事实的早退版本，为的是
        不必白拼一遍上下文。
        """
        if self.transport != ENGINE_STDIO:
            return
        busy = getattr(client, "consumer_busy", False)
        if busy:
            raise HarnessUnavailable(shared_connection_busy_text())

    def _role_credential_env(self) -> dict[str, str]:
        """**已配置角色**各自那把 key（环境变量名按连接派生）。

        来源只有两处：**已提交**的连接目录（`harness.connections`，角色引用哪条连接由它说）
        与系统钥匙串（那条连接的 `credentialRef`）。因此"设置页说的"与"这一轮真正拿到
        的"不可能各说一套：重启之后也是这两处，不缓存、不落盘。

        读不到目录 = 这一代一把都不注入（那个角色随后由 Rust 拒绝，理由点名变量名），
        比"猜一个 key"和"借父 key"都诚实。缺 key 的那几个角色在这里**点名一次**（只有
        roleId 与 connectionId，没有任何值）：执行层拒绝时用户才看得懂为什么那个角色起不来。
        """
        try:
            document = _connections_document(self.root)
        except Exception as exc:  # noqa: BLE001 - 读不到目录 = 没有角色密钥（不猜）
            log.warning("读不到已保存的连接目录，这一代不注入角色密钥：%s",
                        type(exc).__name__)
            return {}
        if not isinstance(document, dict):
            return {}
        try:
            env, missing = _role_credential_pairs(document)
        except Exception as exc:  # noqa: BLE001 - 钥匙串读不出来 = 没有 key（不猜）
            log.warning("读不到角色连接的凭据，这一代不注入角色密钥：%s", type(exc).__name__)
            return {}
        if missing:
            log.warning("这些角色没有可用的密钥，因而不可用（不会借用别的连接的 key）：%s",
                        ", ".join(f"{role_id}@{connection_id}"
                                  for role_id, connection_id in missing))
        return env

    def _child_env(self) -> Mapping[str, str] | None:
        """这一条连接的子进程环境：显式/provider 那份 + 能力开关声明（F01）。

        产品**自己拥有**的那几个名字（`PRODUCT_OWNED_CHILD_ENV`）与角色连接密钥的整个
        `ROLE_CREDENTIAL_ENV_PREFIX` 前缀先全部拿掉、再由**这一代**放回去：那些通道在
        Rust 侧都是"在场即生效"，所以"这一代没有意见"必须落成**不在场**，否则父进程里的
        同名值会静默变成子进程的凭据或声明（D4）。其中 `PET_HARNESS_HOST_TOOLS` 杀伤力
        最大：一份继承来的 JSON 能声明 `hostCommand`（被 spawn）与任意 `apiKeyEnv`
        （按名取继承来的 key 送出去）。声明 / 主机能力 / 角色密钥的合并顺序与方向一位
        不变（先 pop 再 update：产品有值就是产品那一份）。

        调用方**显式**给的 `env=` 只对它**自己带进来的**名字有效（父进程没有这个名字，
        或者值不是父进程那份）：`env=dict(os.environ)` 里没有一句是调用方新说的，所以整份
        环境照传时这些名字照旧被清除。

        三个开关都开着、也没有别的声明、也没有清掉任何继承来的一份时**不多加一个字节**
        （返回原样，可能就是 `None` = 继承）；只有真的清掉了继承来的一份时才返回剪过的
        dict。
        """
        declaration = capability_policy_env(self.config)
        self._policy = capability_policy(self.config)
        self._mode = self._mode_now()
        # B10/B11：联网搜索后端与技能根走同一条启动声明通道。没配置时一个字节都不加。
        host_tools = host_tools_env(self.config, workspace=self.workspace)
        # 这条连接实际拿到的就是这一份：把它的**指纹**记成"现在活着的那一代声明"，
        # 换代判据据此比较（指纹里没有 Key 明文，见 `host_tools_fingerprint`）。
        self._host_tools_fingerprint = host_tools_fingerprint(host_tools)
        # 主模型那把 key 同理：它不进 argv（argv 只有变量名），这一代活着的是哪一把只在
        # 这份环境里，所以指纹是"换代没换代"的唯一凭据（同样不含明文）。
        self._provider_env_fingerprint = env_fingerprint(self._provider_env)
        # F2 Task 3：**已配置角色**各自的连接密钥（名字按连接派生，值只从钥匙串取）。
        # 缺 key 的连接不给变量——Rust 工厂据此拒绝那个角色；父进程里伪造的同名变量在
        # 下面按前缀清掉，所以那条拒绝不会被一份继承来的 key 顶掉。
        role_keys = self._role_credential_env()
        self._role_keys_fingerprint = role_credential_fingerprint(role_keys)
        merged = dict(self.env) if self.env is not None else dict(os.environ)
        cleared = False
        # 调用方显式 `env=` 里**真的表了态**的名字：父进程没有它，或父进程那份不是它给的值。
        caller_named = {name for name, value in self._explicit_env.items()
                        if os.environ.get(name) != value}
        for name in PRODUCT_OWNED_CHILD_ENV:
            if name in caller_named:
                continue
            inherited = merged.pop(name, None)
            replacement = self._provider_env.get(name)
            if replacement is not None:
                merged[name] = replacement          # 这一代有值：放回原位（继承 → provider）
            if inherited is not None and inherited != replacement:
                cleared = True                      # 继承来的那一份被清掉/换掉了
        # 角色连接的变量名逐条连接派生，静态表枚举不出来，所以按前缀清：这一代要放回的那
        # 几条在末尾的 `update(role_keys)` 里逐名精确重建，别的名字一个都不留。
        for name in [key for key in merged if key.startswith(ROLE_CREDENTIAL_ENV_PREFIX)]:
            if name in caller_named:
                continue
            merged.pop(name)
            cleared = True
        if not cleared and not declaration and not host_tools and not role_keys:
            return self.env
        merged.update(declaration)
        merged.update(host_tools)
        merged.update(role_keys)
        return merged

    def _open_client(self) -> HarnessClient:
        if self._client_factory is not None:
            env = self._child_env()
            return self._client_factory(
                str(self.root),
                binary=None,
                script=self.script,
                approval=self.approval,
                profile_id=self.profile_id,
                workspace=self.workspace,
                extra_args=self.args,
                env=env,
            )
        reason = self.unavailable_reason()
        if reason:
            raise HarnessUnavailable(reason)
        env = self._child_env()
        if self.transport == ENGINE_STDIO:
            # `pet-harness serve --stdio` 是本进程拉起的控制台子进程（经 supervisor，
            # 和管道同样的仲裁：一个 root 一个服务）。桌宠是 windowed 进程：没有
            # CREATE_NO_WINDOW 时 Windows 会给这个子进程分配一个控制台，并由 Windows
            # Terminal 承载成一个**可见窗口**（R2-Final 100 ms EnumWindows 取证：
            # `CASCADIA_HOSTING_WINDOW_CLASS` + `PseudoConsoleWindow`，证据
            # `evidence/45/r2-final/windows-A-guard-off-stdio.ndjson`）。
            # 修法只能是**spawn 之前**就把 flag 交给 Popen（进程级护栏），不是事后 SW_HIDE。
            # 产品主进程（`pet/app.py`）早就装了这道闸；这里补的是"任何跑这一条 lane 的
            # 进程都装上"——stdio 的 spawn 点在 supervisor 里，不在护栏的必经之路上。
            _ensure_child_process_guard()
        supervisor = self._ensure_supervisor()
        try:
            lease = supervisor.acquire(
                self.profile_id,
                root=str(self.root),
                script=self.script,
                approval=self.approval,
                workspace=self.workspace,
                transport=self.transport,
                client_kind="pet-assistant",
                env=env,
                extra_args=self.args,
                backend_id=self.backend_id,
            )
        except HarnessBinaryMissing as error:
            raise HarnessUnavailable("找不到执行引擎") from error
        except HarnessInstanceMismatch as error:
            # 连上的是**另一个实例**（另一个 root / workspace / connection）：带着
            # "这条连接属于谁"拒绝，而不是用它跑一轮（H0-W75-G5-LEGACY-14）。
            raise HarnessUnavailable(error.user_text()) from error
        from .schedule_host_wiring import connect

        connect(self.config, lease.client)
        self._lease = lease
        return lease.client

    def _ensure_supervisor(self) -> HarnessSupervisor:
        """这份助手用哪个 supervisor（**按传输形态两份不同的拓扑**）。

        * **stdio**：一个 store 根在进程内只许有一个 `serve`（第二个会被 store 的 lease
          拒掉），所以 supervisor 也必须是进程内共享的那一份（`shared_supervisor`）；
        * **pipe**（默认线路）：每个助手自己一份 supervisor、各自 attach 一条连接——
          修前的拓扑，一个面板一轮消费，多面板之间不共用事件队列。

        状态文件（启动锁 + 进程旁注）放 store 的**兄弟**目录：store 根只留权威库，
        离线导入与在线服务共用同一个根。
        """
        with self._lock:
            if self._supervisor is None:
                from .schedule_host_wiring import supervisor_options

                state_dir = self.root.parent / "supervisor"
                options = supervisor_options(self.config)
                if self.transport == ENGINE_STDIO:
                    self._supervisor = shared_supervisor(state_dir, **options)
                    self._supervisor_scope = SUPERVISOR_SHARED
                else:
                    self._supervisor = HarnessSupervisor(state_dir, **options)
                    self._supervisor_scope = SUPERVISOR_OWN
                    # 自有那份进登记表：owner 被丢弃时只有它能收（见 supervisor._OWNED）。
                    supervisor_mod.track_owned_supervisor(self._supervisor)
            return self._supervisor

    def detach_all(self) -> int:
        """放开所有订阅但**不关连接、不停服务**（关窗继续跑：只 detach）。

        返回放开的订阅数。回合继续在服务端执行，重开面板后以游标 attach 接着看。
        """
        client = self._client
        if client is None:
            return 0
        if self._schedule_turn is not None:
            from .schedule_host_wiring import withdraw_turn

            withdraw_turn(self, client)
        released = 0
        with self._lock:
            keys = list(self._attached)
            self._attached.clear()
        for session_id, branch_id in keys:
            subscription = getattr(client, "_subscriptions", {}).get((session_id, branch_id))
            if not subscription:
                continue
            try:
                client.detach(str(subscription), reason="client_switch")
                released += 1
            except Exception:  # noqa: BLE001 - 已经关了/服务端说 not_attached 都不算失败
                log.debug("detach 失败（订阅可能已经释放）", exc_info=True)
        return released

    def close(self) -> None:
        with self._lock:
            self._closed = True
            lease, self._lease = self._lease, None
            client, self._client = self._client, None
            supervisor, self._supervisor = self._supervisor, None
            scope, self._supervisor_scope = self._supervisor_scope, ""
        from ..chat import memory_binding

        memory_binding.release_provider(self._memory_service)
        self._close_connection(lease, client)
        if supervisor is None:
            return
        try:
            if scope == SUPERVISOR_SHARED:
                # stdio：注册表里那一份是共享的，最后一个人退出时关掉并摘除。
                release_shared_supervisor(supervisor)
            elif scope == SUPERVISOR_OWN:
                # 管道：这份 supervisor 只属于本助手（修前拓扑），直接收口。
                supervisor_mod.untrack_owned_supervisor(supervisor)
                supervisor.close()
        except Exception:  # noqa: BLE001 - 收口路径不许抛
            log.warning("harness supervisor 关闭失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------ 身份
    def identity(self, session_id, *, branch_id: str = BRANCH_DEFAULT) -> SessionIdentity:
        """Identify a local view without spawning an engine for offline callers.

        `_client` 在**离线构造**的实例上不存在（`__new__` + 只填 config/profile/backend 的
        调用方，见 `tests/test_assistant_message_recall.py`），所以取它要带默认值：这一格
        在问"有没有已连上的引擎"，没有就是没有，不是"这个对象坏了"。
        """
        return self._history_identity(session_id, branch_id=branch_id,
                                      client=getattr(self, "_client", None))

    def _history_identity(self, session_id, *, client=None,
                          branch_id: str = BRANCH_DEFAULT,
                          timeout: float | None = None) -> SessionIdentity:
        normalized = gui_identity.normalize_branch(branch_id) or BRANCH_DEFAULT
        identity = SessionIdentity(
            profile_id=self.profile_id,
            backend_id=self.backend_id,
            session_id=session_token(session_id),
            branch_id=normalized,
        )
        from . import message_recall

        default_head = normalized == BRANCH_DEFAULT
        if client is None:
            # 离线（这一轮没有已连上的引擎）：**登记表**是唯一权威——撤回之后这一进程的
            # 下一句话就写在新分支上，所以 `identity()` 必须跟着它；没撤回过就是默认分支。
            # 修前这里直接读 `self._client`（离线实例上不存在 → AttributeError），读到
            # 记录时又只会抛"权威不可用"，于是撤回后这一进程永远写回旧分支。
            remembered = message_recall.current_branch(self.config, session_id) if default_head else ""
            if remembered and is_namespaced_id(remembered):
                return replace(identity, branch_id=remembered)
            return identity
        if not default_head:
            return identity

        head = message_recall.resolve_harness_branch(
            _timed_client(client, timeout) if timeout is not None else client, identity)
        return identity if head == identity.branch_id else replace(identity, branch_id=head)

    def _adopt_accepted_head(self, identity: SessionIdentity) -> None:
        """采用已核实的服务端头。没有草稿副本的输入须等发送受理后再交接。"""
        branch = str(getattr(identity, "branch_id", "") or "")
        if not is_namespaced_id(branch):
            return
        from . import message_recall

        session = str(getattr(identity, "session_id", "") or "")
        if not session or message_recall.defer_unknown_head(self, identity):
            return
        try:
            local = message_recall.current_branch(self.config, session)
        except message_recall.BranchRegistryError:
            local = None
        if local == branch or (local == '' and branch == BRANCH_DEFAULT):
            return
        message_recall.remember_branch(self.config, session, branch)

    def _attach_once(self, client: HarnessClient, identity: SessionIdentity) -> None:
        """同一 (session, branch) 只订阅一次，长历史只装有界后缀。"""
        key = identity.key
        with self._lock:
            if key in self._attached:
                return
        client.attach_recent(identity, limit_events=1000)
        with self._lock:
            self._attached.add(key)

    def attached(self, session_id, *, branch_id: str = BRANCH_DEFAULT) -> bool:
        with self._lock:
            return self.identity(session_id, branch_id=branch_id).key in self._attached

    # ------------------------------------------------------------ 回合
    def submit_turn(
        self,
        text: str,
        *,
        session_id,
        turn_id: str = "",
        verification: Mapping[str, Any] | None = None,
        payload_extra: Mapping[str, Any] | None = None,
        nonce: str = "",
        reasoning_expanded: bool | None = None,
        on_view: Callable[[Any], None] | None = None,
        on_terminal: Callable[[Any], None] | None = None,
        approval_decider: Callable[[ApprovalRequest], str | None] | None = None,
        attach: bool = True,
        timeout: float | None = None,
        session=None,
        attachment=None,
        history=None,
        recovery_text: str = "",
        context=None,
        on_fault: Callable[[TurnFault], None] | None = None,
        history_ticket=None,
        bind_schedule: bool = True,
    ) -> HarnessTurn:
        """提交一个回合（不在这里等终态：调用方决定 `start()` 还是 `wait()`）。

        `session` / `attachment` / `history` / `recovery_text` 交给
        `harness_context.build` 按**现行发送准备链**摊平成本轮上下文（人设/时间/授权/
        工作区/分层记忆/工作记录/账本/摘要/历史/附件正文）；`context` 可以直接给一份
        已装好的 `HarnessContext`（面板与 headless 共用同一条装配，不各拼一份）。

        **stdio（共享连接）**：这一步就把连接的事件队列占住（`_claim_connection`），
        另一个回合来提交会拿到明确的"已经有一个回合在跑"，不会被接受也不会排队。
        调用方因此必须收口返回的回合（`start()`/`wait()` 到终态，或 `close()`）——
        放弃也要 `close()`，否则占用会留到助手关闭为止。
        """
        if self.model_refusal:
            raise HarnessUnavailable(self.model_refusal)

        def prepare():
            # 用户可能在上一个回合之后改过那三个开关：`serve` 进程只会在启动时读一次
            # 这份策略，所以派发之前先把"命令还没过期"这件事落实（F01）。
            self.apply_capability_policy()
            ready_client = self.client()
            self._refuse_when_connection_is_busy(ready_client)
            ready_identity = self._history_identity(session_id, client=ready_client)
            return ready_client, ready_identity

        client, identity = off_gui.run(prepare, name="assistant-submit-prepare")
        # 这里只装配，面板在切换输入区时一并采纳当前头。
        if history_ticket is not None:
            reviewed_client, reviewed_identity, base_context = history_ticket
            if client is not reviewed_client or identity != reviewed_identity:
                context = base_context
        if context is None:
            context = harness_context.build(
                self.config,
                session=session,
                user_text=text,
                attachment=attachment,
                history=history,
                recovery_text=recovery_text,
            )
        payload = harness_context.payload_for(
            context, verification=verification, extra=payload_extra)
        submission_id = derive_submission_id(
            identity, payload, nonce or turn_id or uuid.uuid4().hex
        )
        turn = HarnessTurn(
            client,
            identity,
            submission=Submission(identity, submission_id, payload),
            turn_id=turn_id,
            reasoning_expanded=(
                reasoning_preference(self.config)
                if reasoning_expanded is None
                else bool(reasoning_expanded)
            ),
            on_view=on_view,
            on_terminal=on_terminal,
            approval_decider=approval_decider,
            terminal_timeout=timeout,
            context=context,
            on_fault=on_fault,
        )
        # 宿主桥只服务**窗口里**的那一轮：`bind_turn` 要 `QApplication` 与一个活着的面板，
        # 而它所在的模块顶层 import 了 PySide6。没有活着的面板（headless `--agent`）就不要
        # import 它——headless 的契约是连 PySide6 都不导入（`tests/test_agent_headless.py`）。
        # 判据用 `live_panels` 的登记表（零 Qt），不是"猜自己是不是 GUI"：`bind_turn` 本来
        # 就只认这张表里对得上这个 assistant 的面板，没有面板时它无论如何返回 None。
        if bind_schedule:
            self.bind_schedule_binding(turn)
        if self.transport == ENGINE_STDIO:
            # 共享连接：从**提交这一刻**起就占住事件队列（不是等到消费才占），这样第二个
            # 面板在发出去之前就被明确拒掉，不会出现"提交成功、却没人消费"的孤儿回合。
            # 占用由终态 / `close()` / 消费结束释放（`HarnessTurn._release_connection`）。
            try:
                turn._claim_connection()
            except BaseException:
                turn.close()
                raise
        if attach:
            try:
                off_gui.run(lambda: self._attach_once(client, identity),
                            name="assistant-harness-attach")
            except BaseException:
                turn.close()
                raise
        return turn

    def bind_schedule_binding(self, turn) -> None:
        """在 GUI 线程把这一轮挂到宿主桥（`bind_turn` 需要活着的 QApplication/面板）。"""
        from . import live_panels

        if not live_panels.registered_count():
            return
        from .harness_schedule_host import bind_turn

        turn._schedule_binding = bind_turn(
            self, turn, write_allowed=exec_tier(self.config) != EXEC_TIER_READ_ONLY,
        )

    def attach_turn(
        self,
        session_id,
        *,
        turn_id: str = "",
        resume_identity: SessionIdentity | None = None,
        before_attach: Callable[[HarnessClient], None] | None = None,
        harness_turn_id: str = "",
        cursor_sequence: int | None = None,
        recent_events: int | None = None,
        reasoning_expanded: bool | None = None,
        on_view: Callable[[Any], None] | None = None,
        on_terminal: Callable[[Any], None] | None = None,
        approval_decider: Callable[[ApprovalRequest], str | None] | None = None,
        timeout: float | None = None,
        on_fault: Callable[[TurnFault], None] | None = None,
    ) -> HarnessTurn:
        """恢复：不提交，只以游标 attach 上去接着看（断线、重开、重启之后）。"""
        client = self.client()
        identity = resume_identity or self._history_identity(
            session_id, client=client, timeout=timeout)
        if before_attach is not None:
            before_attach(client)
        if recent_events is None:
            client.attach(identity, cursor_sequence=cursor_sequence, want_diagnostics=True)
        else:
            client.attach_recent(identity, limit_events=recent_events, timeout=timeout)
        with self._lock:
            self._attached.add(identity.key)
        turn = HarnessTurn(
            client,
            identity,
            submission=None,
            turn_id=turn_id,
            reasoning_expanded=(
                reasoning_preference(self.config)
                if reasoning_expanded is None
                else bool(reasoning_expanded)
            ),
            on_view=on_view,
            on_terminal=on_terminal,
            approval_decider=approval_decider,
            terminal_timeout=timeout,
            on_fault=on_fault,
        )
        turn.harness_turn_id = harness_turn_id
        return turn


def committed_workspace(config, root=None) -> str:
    """执行文档里**已经提交**的工作区根；没有就返回空串。

    只读打开这条连接要用的那个 store（`root` 不给就用配置默认库），取
    `harness.execution.workspace.canonicalPath`。这是"设置页保存过、下一次启动该在哪儿"的
    唯一可查来源：`_default_workspace` 认的 `chat_agent_write_root` 是旧链路的键，设置页
    从 W14 起不再写它，所以只看那个键的话，用户改的工作区**永远进不了启动链**。
    """
    store = Path(str(root)) if root is not None else harness_root(config)
    try:
        from .workspace_registry import read_execution_document

        document = read_execution_document(store) or {}
    except Exception:  # noqa: BLE001 - 读不到就当没提交过，交给下一级来源
        return ""
    workspace = document.get("workspace")
    if not isinstance(workspace, Mapping):
        return ""
    return str(workspace.get("canonicalPath") or "").strip()


def startup_workspace(config, root=None, workspace=None) -> str:
    """这条连接要用的工作区根。**优先级（主控裁决）**：

    1. 显式启动参数（`HarnessAssistant(workspace=…)` / `--workspace`）；
    2. **同一个 store** 里已经提交的 `workspace.canonicalPath`；
    3. 旧写根 `chat_agent_write_root`；
    4. `Path.cwd()`。

    第 2 级是这次补上的那一格：保存过的根必须真的影响下一次启动，否则"改工作区"只是文档里
    改了个字——进程仍在旧目录里干活，而文档说新目录。`root` 显式给了 store 时读那个 store，
    否则交给 :func:`_default_workspace`（它读配置默认库，避免同一个库读两遍）。
    """
    if workspace is not None:
        return str(workspace)
    if root is not None:
        # 显式 store：只查这一个库。查不到就落到旧键/cwd——**不**去配置默认库找，那会把
        # 另一个库的工作区搬进这条连接。
        return committed_workspace(config, root) or _legacy_workspace(config)
    return _default_workspace(config)


def _default_workspace(config) -> str:
    """这条连接要用的工作区根（没有显式参数、也没有传 store 时）。

    三级，**同一条来源链**：已提交的 `workspace.canonicalPath`（配置默认库）
    → 旧写根 `chat_agent_write_root` → `Path.cwd()`。

    为什么这里也要读文档：`harness_context` 与 `agent_pages` 把本函数当成"工作区根只有一条
    来源"（记忆作用域也从这里算）。如果只有 `HarnessAssistant` 消费已提交投影，而这一层仍
    读旧键，那么"保存了新工作区并重启"之后，进程在新区、记忆作用域还在旧区——正是这次要
    修掉的那种分叉。一次只读 SELECT（`read_execution_document` 也是 `mode=ro`），读不到就
    落到下一级。
    """
    return committed_workspace(config) or _legacy_workspace(config)


def _legacy_workspace(config) -> str:
    """旧链路的写根（`chat_agent_write_root`），没有就 cwd。来源链的最后两级。"""
    raw = str(_get(config, "chat_agent_write_root", "") or "").strip()
    if raw:
        return str(Path(raw).expanduser())
    return str(Path.cwd())


def _default_script(config):
    raw = str(_get(config, "assistant_harness_script", "") or "").strip()
    return raw or None


# ---------------------------------------------------------------- headless 辅助
@dataclass
class TurnOutcome:
    """headless 用的结论行（全部来自投影，不另算一套）。"""

    status: str
    code: str
    text: str
    digest: str
    view: Any


def outcome_from_view(snapshot) -> TurnOutcome:
    """job_view 的状态 + 产品主码 → headless 的 `(status, code)`。

    状态词与任务中心同一套（含中性的 `delivered_unverified` 终态），
    原因码是产品主码：headless 与面板因此不可能对同一回合给出两种结论。
    """
    job = snapshot.job_view()
    if job["status"] == jobs_mod.STATUS_DONE:
        status = "completed"
    elif job["status"] == jobs_mod.STATUS_CANCELLED:
        status = "stopped"
    elif job["status"] == jobs_mod.STATUS_DELIVERED_UNVERIFIED:
        status = "delivered_unverified"
    else:
        status = "failed"
    return TurnOutcome(
        status=status,
        code=snapshot.outcome_code,
        text=snapshot.answer_text,
        digest=snapshot.projection_digest,
        view=snapshot,
    )
