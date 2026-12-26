# -*- coding: utf-8 -*-
"""Qt-free headless 驱动：``python -m pet --agent "<task>" [--workspace DIR] [--json]``。

两条引擎（同一份命令行、同一份 JSON 行格式）：

* **进程内 provider**（历史路径；本 CLI 的默认**不是**它——不加 ``--harness`` 时
  ``run_agent`` 仍按 ``harness_session.engine_mode()`` 选路，只有显式写
  ``assistant_harness_engine=off`` 或 ``DSH_PET_ASSISTANT_ENGINE=off`` 才落到这条；
  默认 ``ENGINE_DEFAULT = ENGINE_PIPE`` 走下面的 Harness）：``Config`` → ``OpenAICompatibleProvider`` →
  ``build_registry``（助手命名空间、工作区写工具、受控执行、记忆/定时/ask_user 工具面）
  → 既有审计与 Turn Journal；
* **Harness**（``--harness`` 或配置 ``assistant_harness_engine``）：Rust Harness 是
  执行内核与会话权威，本进程只读它的投影。产出的事件、结论与退出码都来自
  ``pet.assistant.harness_projection`` 的同一份视图 —— 与面板 / 气泡 / 任务中心
  同源同码（``projectionDigest`` 一致）。这条路径**不**跑 provider，**不**写 Turn
  Journal，也**不**写第二份会话。

两种引擎都只有三个头等约束：

1. **不建 QApplication / 不建窗口**（连 PySide6 都不导入；执行器的 Qt 退出钩子在这里
   没有意义，装配前显式跳过）；
2. **没有确认面**：写授权需要确认的那一次由既有 ``WriteAuthorizer`` 按 ``no_surface``
   拒绝；Harness 路径上的审批同理 fail-closed（``ask`` 而无人应答 = 拒绝）；
3. **JSON Lines**：每一行都带 ``type`` 与 ``turn_id``。退出码：0 完成、1 失败、
   2 配置错。

工具注册表不是这里手写的：``OpenAICompatibleProvider.stream`` 内部仍然调
``agent_tools.build_registry(config)``，所以 GUI 与 headless 的工具名集合由同一份装配
代码决定（``headless_tool_names`` 只是给测试/验证器一个只读入口）。Harness 路径的
工具面由 Harness 的 kernel 决定（同样是受控工具，只是执行者在 Rust 侧）。
"""

from __future__ import annotations

import json
import logging
import re
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path


log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

UNKNOWN = "unknown"
REDACTED = "redacted"

_USAGE = (
    '用法: python -m pet --agent "<task>" [--workspace DIR] [--json]\n'
    "                      [--harness [--verify \"<命令>\"] [--harness-script FILE]]\n"
    "                      [--attach FILE ...]\n"
    "  退出码：0 完成 / 1 失败 / 2 配置错\n"
    "  --harness：改用 Rust Harness 作执行内核（结论与面板/任务中心同源同码）\n"
    "  --verify：给 Harness 的独立验证命令（真跑一次，失败即不算完成）\n"
    "  --harness-script：开发/测试用的脚本 provider（不接真实模型）\n"
    "  --harness-approval：ask/allow/deny；allow = 无人值守（含预先回答\"跑解释器\"这一问）\n"
    "  --attach：把这份文件按**这一回合**复制进工作区（可重复）；图片按模型声明的\n"
    "            能力决定发不发，docx/pdf 由模型用自己的工具按工作区路径读\n"
)


class ConfigError(RuntimeError):
    """启动前的配置问题（参数、工作区、provider、功能模块）。退出码 2。"""


@dataclass(frozen=True)
class AgentArgs:
    task: str
    workspace: str = ""
    json_mode: bool = False
    help: bool = False
    harness: bool = False
    verify: str = ""
    harness_script: str = ""
    harness_approval: str = ""
    allow_interpreters: bool = False
    #: `--attach` 给的原始文件（可以多份，顺序就是用户给的顺序）。它们**不是**"正文
    #: 摘录"：这一轮要不要把文件本体放进模型能打开的地方，是 `_stage_attachments`
    #: 那一件事（与面板同一个 `harness_attachments.stage`）。
    attachments: tuple = ()


@dataclass
class HeadlessResult:
    exit_code: int
    turn_id: str
    session_id: str
    status: str
    code: str = ""
    text: str = ""
    trace: dict = field(default_factory=dict)
    events: list = field(default_factory=list)


# ---------------------------------------------------------------- 参数与安全文本
def _parse_agent_args(argv) -> AgentArgs:
    task = ""
    workspace = ""
    json_mode = False
    help_mode = False
    harness = False
    verify = ""
    harness_script = ""
    harness_approval = ""
    allow_interpreters = False
    attachments: list = []
    index = 0
    while index < len(argv):
        token = str(argv[index])
        if token in ("-h", "--help"):
            help_mode = True
            index += 1
            continue
        if token == "--json":
            json_mode = True
            index += 1
            continue
        if token == "--harness":
            harness = True
            index += 1
            continue
        if token == "--attach":
            if index + 1 >= len(argv):
                raise ConfigError("--attach 缺少文件")
            attachments.append(str(argv[index + 1]))
            index += 2
            continue
        if token.startswith("--attach="):
            attachments.append(token.split("=", 1)[1])
            index += 1
            continue
        if token == "--verify":
            if index + 1 >= len(argv):
                raise ConfigError("--verify 缺少命令")
            verify = str(argv[index + 1])
            index += 2
            continue
        if token.startswith("--verify="):
            verify = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--harness-script":
            if index + 1 >= len(argv):
                raise ConfigError("--harness-script 缺少文件")
            harness_script = str(argv[index + 1])
            index += 2
            continue
        if token.startswith("--harness-script="):
            harness_script = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--harness-approval":
            if index + 1 >= len(argv):
                raise ConfigError("--harness-approval 缺少档位")
            harness_approval = str(argv[index + 1])
            if harness_approval not in ("ask", "allow", "deny"):
                raise ConfigError("--harness-approval 只接受 ask/allow/deny")
            index += 2
            continue
        if token == "--allow-interpreters":
            # 无人值守跑 python/node 这类解释器的**显式**开关（HARNESS-PRODUCTION-STANDARD
            # §"其他硬闸门不得被连带放行"：解释器执行只能由这一条显式开启）。不给它时
            # harness 会把 `exec.run python …` 判成 `noninteractive_default_deny`，
            # 工具 `not_started`，模型只能反复重写文件到回合失败。
            allow_interpreters = True
            index += 1
            continue
        if token == "--agent":
            if index + 1 >= len(argv):
                raise ConfigError("--agent 缺少任务正文")
            task = str(argv[index + 1])
            index += 2
            continue
        if token.startswith("--agent="):
            task = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--workspace":
            if index + 1 >= len(argv):
                raise ConfigError("--workspace 缺少目录")
            workspace = str(argv[index + 1])
            index += 2
            continue
        if token.startswith("--workspace="):
            workspace = token.split("=", 1)[1]
            index += 1
            continue
        raise ConfigError(f"未知参数：{token}")
    if help_mode and not task:
        return AgentArgs(task="", help=True, harness=harness, verify=verify,
                         harness_script=harness_script, harness_approval=harness_approval,
                         allow_interpreters=allow_interpreters,
                         attachments=tuple(attachments))
    if not task.strip():
        raise ConfigError("--agent 后必须给一个非空任务")
    return AgentArgs(task=task, workspace=workspace, json_mode=json_mode,
                     harness=harness, verify=verify,
                     harness_script=harness_script, harness_approval=harness_approval,
                     allow_interpreters=allow_interpreters,
                     attachments=tuple(attachments))


def _safe_error(exc) -> str:
    """异常 → 有界可读文本（上限 1200 字符）；凭据样串脱敏，主目录缩写。"""
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"(?i)(sk-[A-Za-z0-9_-]+|bearer\s+\S+|"
                  r"(?:api[_-]?key|token|password|secret)\s*[\"']?\s*[=:]\s*[\"']?[^\s,}\]]+)",
                  "[redacted]", text)
    try:
        home = str(Path.home())
        if home:
            text = text.replace(home, "~")
    except (OSError, RuntimeError):
        pass
    return text[:1200]


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _rounds(config) -> int:
    from .chat.agent_tools import DEFAULT_MAX_ROUNDS, MAX_ROUNDS_LIMIT

    try:
        value = int(config.get("chat_agent_tool_rounds", DEFAULT_MAX_ROUNDS))
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_MAX_ROUNDS
    return max(1, min(MAX_ROUNDS_LIMIT, value))


# ---------------------------------------------------------------- 配置与工作区
def _prepare_config(config, workspace):
    if config is None:
        from .config import Config

        try:
            config = Config()
        except Exception as exc:  # noqa: BLE001 - 配置读不出来就是退出码 2
            raise ConfigError("读取配置失败") from exc

    from .module_manifest import module_present

    if not module_present("pet.chat") or not module_present("pet.assistant"):
        raise ConfigError("当前产物没有 chat/assistant 模块，headless 助手不可用")

    raw = str(workspace or "").strip()
    if not raw:
        try:
            raw = str(config.get("chat_agent_write_root", "") or "").strip()
        except Exception:  # noqa: BLE001 - 配置替身没有这个键时退回 cwd
            raw = ""
    if not raw:
        raw = str(Path.cwd())
    try:
        path = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("工作区路径无法解析") from exc
    if not path.is_dir():
        raise ConfigError(f"工作区不是目录：{path}")

    # 只改内存，不落盘：headless 不该因为跑一次任务就改写用户的配置。
    data = getattr(config, "data", None)
    if isinstance(data, dict):
        data["chat_agent_write_root"] = str(path)
    elif callable(getattr(config, "set", None)):
        config.set("chat_agent_write_root", str(path))
    return config, path


def _prepare_harness_config(config, workspace):
    """Harness 路径的启动前检查：**不**要求 Python provider 的 base_url/model。

    Harness 自己带 provider（脚本或 OpenAI 兼容），所以这里只解析工作区与模块是否
    在场；拿 provider 的配置去卡它会把"引擎换了"变成"连不上"。
    """
    if config is None:
        from .config import Config

        try:
            config = Config()
        except Exception as exc:  # noqa: BLE001 - 配置读不出来就是退出码 2
            raise ConfigError("读取配置失败") from exc

    from .module_manifest import module_present

    if not module_present("pet.assistant"):
        raise ConfigError("当前产物没有 assistant 模块，headless 助手不可用")

    raw = str(workspace or "").strip()
    if not raw:
        try:
            raw = str(config.get("chat_agent_write_root", "") or "").strip()
        except Exception:  # noqa: BLE001 - 配置替身没有这个键时退回 cwd
            raw = ""
    if not raw:
        raw = str(Path.cwd())
    try:
        path = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("工作区路径无法解析") from exc
    if not path.is_dir():
        raise ConfigError(f"工作区不是目录：{path}")
    return config, path


def _verification_spec(text, workspace):
    """`--verify` → Harness 的 `verifySpec`（解析在接线层，只有一处）。

    没有验证就没有"完成"：`completed` 的合同要求 `verificationId`（L2/V5）。
    """
    from .assistant import harness_session

    try:
        return harness_session.verification_spec(text, workspace)
    except ValueError as exc:
        raise ConfigError(f"--verify 无法解析：{exc}") from exc


def _provider_config(config):
    settings = config.chat_settings()
    provider = settings.active_config
    if not str(getattr(provider, "base_url", "") or "").strip():
        raise ConfigError("provider base_url 未配置")
    if not str(getattr(provider, "model", "") or "").strip():
        raise ConfigError("provider model 未配置")
    # 有凭据引用才去读系统钥匙串；空引用直接使用内存里的 api_key（测试/本地假端点
    # 因此不会因为 headless 而多一次钥匙串读取）。
    if str(getattr(provider, "api_key_ref", "") or "").strip():
        from .chat.models import CredentialStoreUnavailable

        try:
            provider.api_key = config.resolve_api_key(provider) or provider.api_key
        except CredentialStoreUnavailable as exc:
            raise ConfigError(str(exc)) from exc
        except Exception:  # noqa: BLE001 - 读不到凭据就按空 key 发请求，由 provider 报错
            log.warning("解析 provider 凭据失败（按空 key 继续）", exc_info=True)
    provider.fallback_key = getattr(config, "resolve_api_key", None)
    return provider


# ---------------------------------------------------------------- 运行时（Qt-free）
class _NoSurfaceBroker:
    """执行确认面：没有窗口可展示 → 每次都按 ``no_surface`` 拒绝。"""

    def ask(self, presentation, *, request_digest, window, on_shown):
        from .agent_exec.confirm import DECISION_NO_SURFACE, ConfirmDecision

        return ConfirmDecision(presentation.request_id, DECISION_NO_SURFACE)

    def close(self, request_id, reason):
        return None


def _headless_exec_broker(config):
    """执行授权：``always`` 放行（走既有 TrustConfirmBroker），其余一律 no_surface。"""
    from .chat.exec_trust import TrustConfirmBroker, trust_active

    return TrustConfirmBroker(
        _NoSurfaceBroker(),
        trust_provider=lambda: trust_active(config),
        config_dir=str(getattr(config, "dir", "") or ""),
    )


def _exec_coordinator(config, turn):
    """装配执行器；headless 没有 aboutToQuit 可挂，跳过那一次 Qt 导入。"""
    from .chat import exec_runtime as exec_runtime_mod

    # `exec_runtime._install_exit_hook` 只做一件事：把 QApplication.aboutToQuit 接到
    # 取消入口。headless 进程没有 QApplication，装不装都是空操作；先置位可保证这条
    # 路径**一次都不 import PySide6**（不依赖「PySide6 装没装」这个环境事实）。
    exec_runtime_mod._EXIT_HOOKED = True  # noqa: SLF001 - 本进程没有 Qt 退出信号
    runtime = exec_runtime_mod.exec_runtime_for(
        config, broker=_headless_exec_broker(config))
    if runtime is None:
        return None
    try:
        runtime.bind_turn(turn)
    except Exception:  # noqa: BLE001 - 发布失败只影响执行，工具仍然挂载并会拒绝
        log.warning("headless 执行回合发布失败（执行请求会被拒绝）", exc_info=True)
    return runtime.coordinator


def _memory_path(config):
    """与 ``pet.chat.memory.memory_path`` 同一个公式，但不 import 那个模块。"""
    from .assistant.namespace import ASSISTANT_NAMESPACE
    from .chat.session_store import SessionStore

    try:
        root = SessionStore(
            str(config.dir), getattr(config, "instance_id", "")).root
        return root / ASSISTANT_NAMESPACE / "memory.json"
    except Exception:  # noqa: BLE001 - 路径解析失败 = 本回合不挂记忆工具
        log.warning("headless 记忆路径解析失败（本回合不提供记忆工具）", exc_info=True)
        return None


def build_headless_runtime(config, *, workspace, turn, session,
                           audit_path=None, exec_coordinator=None,
                           exec_enabled=None):
    """按产品同一组 ``chat_agent_*`` 键装配 Qt-free 的 ``AgentRuntime``。

    ``exec_coordinator`` / ``exec_enabled`` 是测试与 benchmark 的注入点：前者给一个
    已装配的协调器（不跑真实自检），后者显式关掉执行器。生产路径两者都不传。
    """
    from .assistant.namespace import ASSISTANT_NAMESPACE
    from .chat.agent_tools import (
        AUDIT_FILE_NAME,
        AgentAuditLog,
        AgentRuntime,
        default_fs_roots,
        fs_roots_from_config,
    )
    from .chat.agent_progress import ProgressNarrator

    if not _truthy(config.get("chat_agent_tools", True)):
        return None

    roots = fs_roots_from_config(
        config.get("chat_agent_fs_roots", ""), defaults=default_fs_roots(use_qt=False))
    write_root = None
    if _truthy(config.get("chat_agent_write_enabled", True)):
        from .chat.agent_write import resolve_workspace_root
        from .config import default_agent_write_root

        write_root = resolve_workspace_root(
            str(workspace or config.get("chat_agent_write_root", "")),
            default=Path(default_agent_write_root()),
        )

    coordinator = exec_coordinator
    if coordinator is None and exec_enabled is not False:
        if _truthy(config.get("chat_agent_exec", False)):
            coordinator = _exec_coordinator(config, turn)

    from .chat import exec_trust

    def _tier():
        return exec_trust.write_trust_persisted(config)

    try:
        auto_approve = bool(exec_trust.trust_active(config))
    except Exception:  # noqa: BLE001 - 读不到授权 = 未免确认
        auto_approve = False

    path = Path(audit_path) if audit_path is not None else (
        Path(config.dir) / AUDIT_FILE_NAME)
    audit = AgentAuditLog(
        path,
        character=ASSISTANT_NAMESPACE,
        turn=str(turn or ""),
        session=str(session or ""),
    )
    return AgentRuntime(
        max_rounds=_rounds(config),
        fs_roots=roots,
        memory_path=_memory_path(config),
        character_id=ASSISTANT_NAMESPACE,
        audit=audit,
        write_root=write_root,
        screen_access=None,
        vision_ready=False,
        pending_images=[],
        screen_budget={},
        exec_coordinator=coordinator,
        exec_progress=None,  # 没有 GUI 卡片总线；执行结果仍以文本回给模型
        exec_auto_approve=auto_approve,
        turn_uid=str(turn or ""),
        session_id=str(session or ""),
        status_guard=(),
        progress=ProgressNarrator(),
        plan_path=None,
        plan_tools=(),
        rewind=None,
        plan_mode_gate=None,
        ask_user=None,
        # 没有确认面：写授权需要确认的那一次由 WriteAuthorizer 按 no_surface 拒。
        write_confirmer=None,
        write_trust_provider=_tier,
    )


def headless_tool_names(config, *, workspace=None, exec_coordinator=None,
                        exec_enabled=None) -> tuple:
    """只读入口：按 headless 的装配方式返回工具名（给 GUI/headless 对账用）。"""
    config, workspace = _prepare_config(config, workspace)
    runtime = build_headless_runtime(
        config, workspace=workspace, turn="headless-tool-probe",
        session="headless-tool-probe", exec_coordinator=exec_coordinator,
        exec_enabled=exec_enabled)
    provider_config = _provider_config(config)
    provider_config.agent = runtime
    from .chat.agent_tools import build_registry

    registry = build_registry(provider_config)
    return tuple(registry.names) if registry is not None else ()


# ---------------------------------------------------------------- 消息与运行
def _assistant_messages(config, task, workspace):
    from .assistant.prompt import build_assistant_messages, security_context
    from .chat.agent_tools import wrap_untrusted
    from .chat.exec_trust import trust_mode_persisted, write_trust_persisted

    try:
        security = security_context(
            trust_mode_persisted(config),
            write_trust_persisted(config),
            workspace=str(workspace),
            write_enabled=_truthy(config.get("chat_agent_write_enabled", True)),
            exec_enabled=_truthy(config.get("chat_agent_exec", False)),
        )
    except Exception:  # noqa: BLE001 - 授权文案是旁路，工具闸门不受影响
        security = ""
    if security:
        security += (
            "\n- 本次是 headless 运行：没有确认窗口；需要确认的写/执行会被拒绝"
            "（fail-closed）。不要假装已经完成被拒绝的动作。"
        )
    from .assistant.prompt import WORKSPACE_CONTEXT_HEAD, read_workspace_instructions

    instructions = read_workspace_instructions(workspace)
    workspace_text = WORKSPACE_CONTEXT_HEAD + "\n" + wrap_untrusted(
        f"当前工作区（唯一可写根）：{workspace}。相对路径相对这个根解析。"
        + ("\n\n" + instructions if instructions else ""))
    try:
        return build_assistant_messages(
            user_text=str(task or ""),
            history=(),
            persona_raw=str(config.get("assistant_persona", "") or ""),
            memory_payload=None,
            workspace_text=workspace_text,
            security_text=security or None,
            settings=config.chat_settings(),
            cover_trimmed=False,
        )
    except Exception as exc:  # noqa: BLE001 - 提示装配失败是配置/产品缺陷，按配置错
        raise ConfigError("助手提示装配失败") from exc


def _turn_status(folded, *, had_text: bool, failed: bool, cancelled: bool) -> tuple:
    from .assistant import turn_journal
    from .chat import terminal_reason

    generation = str(getattr(folded, "generation_terminal", "") or "")
    code = str(getattr(folded, "generation_code", "") or "")
    if cancelled:
        return "stopped", code
    if failed:
        return "failed", code or "provider_failed"
    if not generation:
        return "failed", turn_journal.CODE_GENERATION_MISSING
    if generation != "completed":
        return generation, code
    if not had_text:
        return "failed", "empty_answer"
    if code not in ("", terminal_reason.REASON_NORMAL_END):
        return "failed", code
    if (folded.degraded or folded.write_failures or folded.coverage_incomplete
            or folded.incomplete or folded.omitted_events
            or folded.workspace_changed or folded.read_state != turn_journal.READ_OK):
        return "failed", turn_journal.CODE_INCOMPLETE
    if folded.open_calls or folded.omitted_open_calls:
        return "failed", turn_journal.CODE_OPEN_CALL

    # 未解决的工具失败：与助手任务终态**同一份**判据（`turn_journal.unresolved_tool_failures`）。
    # 同 (工具, 操作摘要) 的后续明确成功才算洗白；累计 `failed_tools` 不因此变小。
    _unresolved, tool_code = turn_journal.unresolved_tool_failures(folded)
    if tool_code:
        return "failed", tool_code
    return "completed", code


def run_agent(task, *, workspace=None, config=None, provider=None, turn_id=None,
              session_id=None, emit=None, audit_path=None, exec_coordinator=None,
              exec_enabled=None, harness=None, verify="", harness_script="",
              harness_approval="", allow_interpreters=False,
              attachments=(), timeout=None) -> HeadlessResult:
    """跑一个 headless 回合；返回结果（不打印、不退出）。

    `harness=True`（或配置 `assistant_harness_engine` 非 off）时走 Rust Harness：
    本进程不跑 provider、不写 Turn Journal，结论与退出码全部来自投影。

    `attachments` 是 `--attach` 给的那几份原始文件。它们**只**在 Harness 这条路上有
    去处（工作区副本 + 账本 + `payload.attachments`）。进程内引擎的附件链是另外一条
    （托盘快照 + `send_prep`），本批没有把它接进来——所以这里**明确拒绝**，而不是
    悄悄忽略：用户以为附上了、模型其实没看到，正是这一批要消掉的静默丢失。
    """
    from .assistant import harness_session

    if harness is None:
        harness = harness_session.engine_mode(config) != harness_session.ENGINE_OFF
    if harness:
        return _run_agent_harness(
            task,
            workspace=workspace,
            config=config,
            turn_id=turn_id,
            session_id=session_id,
            emit=emit,
            verify=verify,
            script=harness_script,
            approval=harness_approval,
            allow_interpreters=allow_interpreters,
            attachments=attachments,
            timeout=timeout,
        )
    if tuple(attachments or ()):
        raise ConfigError(
            "--attach 只在 Harness 引擎上有去路（工作区副本 + 附件账本）："
            "请加 --harness；进程内引擎没有接这条附件链，本次没有发送任何东西")

    from .assistant import turn_journal
    from .assistant.namespace import ASSISTANT_NAMESPACE
    from .chat.providers import OpenAICompatibleProvider

    config, workspace = _prepare_config(config, workspace)
    provider_config = _provider_config(config)

    turn_id = str(turn_id or uuid.uuid4().hex)
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", turn_id):
        turn_id = uuid.uuid4().hex
    session_id = str(session_id or f"headless-{uuid.uuid4().hex[:16]}")
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", session_id):
        session_id = f"headless-{uuid.uuid4().hex[:16]}"

    runtime = build_headless_runtime(
        config, workspace=workspace, turn=turn_id, session=session_id,
        audit_path=audit_path, exec_coordinator=exec_coordinator,
        exec_enabled=exec_enabled)
    provider_config.agent = runtime

    journal = None
    try:
        journal = turn_journal.TurnJournal(
            config,
            session_id=session_id,
            turn_id=turn_id,
            character_id=ASSISTANT_NAMESPACE,
            workspace_id=str(workspace),
        )
        if journal.enabled:
            provider_config.turn_journal = journal
        else:
            journal = None
    except Exception:  # noqa: BLE001 - 流水是旁路；失败仍应能跑完并如实报告
        log.warning("headless 回合流水装配失败（本回合没有轨迹）", exc_info=True)
        journal = None

    messages = _assistant_messages(config, task, workspace)
    if runtime is not None:
        from .assistant.persona import resolve_persona

        persona = resolve_persona(str(config.get("assistant_persona", "") or ""))
        provider_config.planner_context = messages[0]["content"].removeprefix(persona).strip()
    emit = emit or (lambda event: None)
    emit({"type": "run_started", "turn_id": turn_id, "session_id": session_id,
          "workspace": str(workspace), "task_chars": len(str(task or ""))})
    emit({"type": "turn_started", "turn_id": turn_id})

    provider = provider or OpenAICompatibleProvider()
    cancel_event = threading.Event()
    text_parts: list[str] = []
    failed = False
    cancelled = False
    error_text = ""
    try:
        stream = provider.stream(messages, provider_config, cancel_event)
        for item in stream:
            if isinstance(item, str):
                if item:
                    text_parts.append(item)
                    emit({"type": "text", "turn_id": turn_id, "text": item})
                continue
            kind = str(getattr(item, "kind", "") or "event")
            text = str(getattr(item, "text", "") or "")
            if kind == "status":
                emit({"type": "status", "turn_id": turn_id, "text": text})
            elif kind == "reasoning":
                emit({"type": "reasoning", "turn_id": turn_id, "text": text})
            else:
                emit({"type": kind or "event", "turn_id": turn_id, "text": text})
    except KeyboardInterrupt:
        cancelled = True
        cancel_event.set()
    except Exception as exc:  # noqa: BLE001 - 失败是本回合的结论，不是进程崩溃
        failed = True
        error_text = _safe_error(exc)
        log.warning("headless 回合失败：%s", error_text)

    folded = None
    if journal is not None:
        try:
            folded = journal.fold()
        except Exception:  # noqa: BLE001 - 折叠失败按"没有流水证据"
            folded = None

    status, code = _turn_status(
        folded, had_text=bool(text_parts), failed=failed, cancelled=cancelled)
    if error_text:
        emit({"type": "error", "turn_id": turn_id, "code": code,
              "message": error_text})

    try:
        from .assistant.turn_trace import export_turn

        trace = export_turn(
            config, session_id, turn_id,
            audit_path=audit_path or (Path(config.dir) / "chat-agent-audit.jsonl"),
        )
    except Exception:  # noqa: BLE001 - 轨迹是旁路，不许改变回合结论
        log.warning("headless 轨迹导出失败（本回合不附轨迹）", exc_info=True)
        trace = {}
    if trace:
        for call in trace.get("calls") or ():
            emit({"type": "tool_call", "turn_id": turn_id, **call})
        emit({"type": "trace", "turn_id": turn_id, "trace": trace})

    exit_code = EXIT_OK if status == "completed" else EXIT_FAILED
    emit({"type": "turn_finished", "turn_id": turn_id, "status": status,
          "code": code, "exit_code": exit_code})
    return HeadlessResult(
        exit_code=exit_code,
        turn_id=turn_id,
        session_id=session_id,
        status=status,
        code=code,
        text="".join(text_parts),
        trace=trace,
        events=[],
    )


# ------------------------------------------------------------ 控制台停止面（C4）
#: Ctrl+C 与控制台 Ctrl+Break（Windows 的 SIGBREAK）是同一个停止面的两种叫法。
STOP_SIGNALS = tuple(
    signum
    for signum in (getattr(signal, "SIGINT", None), getattr(signal, "SIGBREAK", None))
    if signum is not None
)


class HeadlessStop:
    """把 Ctrl+C / Ctrl+Break 变成**一次** `turn.cancel`（面板按停止的同一条语义）。

    面板那条路径是 `panel.stop_message` → `HarnessLane.cancel()` → `HarnessTurn.cancel()`：
    只发 `turn.cancel`，界面只说"正在停止…"，终态由投影判定。headless 以前没有这一层，
    Ctrl+C 直接把进程打断（等于 kill），于是既没有取消、也没有诚实的终态——C4 记的就是
    这件事。这里复用的正是同一条链，只把触发源从按钮换成控制台信号：

    * 信号只**请求**一次取消（幂等：连按两次不会变成两次取消，更不会升级成杀进程）；
    * 真正发 `turn.cancel` 的是本对象自己的线程，不在信号处理器里做 I/O——处理器只置位
      并唤醒，避免在任意字节码边界上重入 RPC 的锁；
    * 信号可能早于回合（还在提交）：先记下来，`arm()` 拿到回合后立刻补发；
    * **不冒充取消**：不 `os._exit`、不 kill、不跳过等待。终态是什么就报什么，等不到就是
      `harness_timeout`。
    """

    def __init__(self, emit, turn_id: str):
        self._emit = emit
        self._turn_id = turn_id
        self._condition = threading.Condition()
        self._turn = None
        self._requested = 0
        self._sent = False
        self._closed = False
        self._handlers: list[tuple[int, object]] = []
        self._thread = threading.Thread(
            target=self._run, name="headless-stop", daemon=True
        )
        self._thread.start()

    # -- 安装/恢复 ------------------------------------------------------
    def install(self) -> None:
        """只在主线程装（信号面本来就只对主线程有意义）。装不上不是失败。"""
        for signum in STOP_SIGNALS:
            try:
                previous = signal.getsignal(signum)
                signal.signal(signum, self._handler)
            except (ValueError, OSError, RuntimeError):
                continue
            self._handlers.append((signum, previous))

    def close(self) -> None:
        for signum, previous in self._handlers:
            try:
                signal.signal(signum, previous)
            except (ValueError, OSError, RuntimeError):
                pass
        self._handlers.clear()
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    # -- 信号 ------------------------------------------------------------
    def _handler(self, signum, frame) -> None:  # noqa: ARG002 - 信号处理器签名
        self.request("stopsignal")

    def request(self, source: str = "user_stop") -> None:
        with self._condition:
            self._requested += 1
            first = self._requested == 1
            self._condition.notify_all()
        if first:
            self._emit({
                "type": "status",
                "turn_id": self._turn_id,
                "text": "正在停止…（Ctrl+C/Ctrl+Break 已转成 turn.cancel，等终态）",
            })

    def cancelled(self) -> bool:
        """用户是否**已经请求**停止（复制循环的取消判据）。

        它只说明"要停"，不代表取消已经发出：真正发 `turn.cancel` 的是本对象那条线程，
        且必须等回合对象到手。`harness_attachments._copy_verified` 每读一块问一次这个
        判据，于是长复制里按 Ctrl+C 不用等它读完整个文件。
        """
        with self._condition:
            return self._requested > 0

    def arm(self, turn) -> None:
        """回合对象一存在就交给停止面（信号若早到，这里会立刻补发）。"""
        with self._condition:
            self._turn = turn
            self._condition.notify_all()

    # -- 工作线程 --------------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._closed and not (
                    self._requested > 0 and self._turn is not None and not self._sent
                ):
                    self._condition.wait()
                if self._closed:
                    return
                turn = self._turn
                self._sent = True
            try:
                turn.cancel()
            except Exception as error:  # noqa: BLE001 - 回执失败也要如实说，仍等终态
                self._emit({
                    "type": "error",
                    "turn_id": self._turn_id,
                    "code": "cancel_unavailable",
                    "message": _safe_error(error),
                })


# ---------------------------------------------------------------- Harness 路径
def _ledger_for(config, session_id):
    """这一会话的附件账本（与面板同一份类）；建不出来返回 ``None``。"""
    from .assistant import attachment_store as store_mod

    try:
        return store_mod.AttachmentLedger(config, session_id)
    except Exception:  # noqa: BLE001 - 建不出账本就是没有账本（与 `_record_attachments` 同一条）
        log.warning("附件账本不可用（这一轮不据它保留副本）", exc_info=True)
        return None


def _ledger_turn_ids(config, session_id) -> tuple:
    """账本里还引用着的回合 id（读不出来就是空：清理会因此更保守）。"""
    ledger = _ledger_for(config, session_id)
    if ledger is None or not getattr(ledger, "enabled", False):
        return ()
    try:
        return tuple(str(getattr(turn, "turn_id", "") or "") for turn in ledger.turns())
    except Exception:  # noqa: BLE001 - 解析不出就当作没有可引用的回合
        log.warning("附件账本解析不出回合 id（这一轮不据它保留副本）", exc_info=True)
        return ()


def _pin_ledger_turns(config, session_id, workspace, emit=None) -> None:
    """把账本仍引用着的回合**声明**成活着，并释放已不再引用的那些（X6 的 headless 侧）。

    与面板那条路同一套语义：`stage()` 内部会顺手按条数清一次旧回合目录，账本里还
    引用着的回合是"重试还要用的那一份"，不 pin 就会被当旧副本收走（W2-UI2b §③-5
    登记的遗留）。pin 失败本身是**要看见的事实**，所以走 `status` 事件说出来。
    """
    from .assistant import harness_attachments as stage_mod

    ids = _ledger_turn_ids(config, session_id)
    # 账本**不再引用**的回合要松手（与面板那条路同一份实现：pin 只加不撤，副本就永远
    # 收不回来）。`owner` 是这本账的键：同一个工作区里另一个会话的 pin 是它自己的声明，
    # 这里一条都不碰（撤别人的 = 它的副本会在几轮之后被当旧副本收走）。读不出已 pin 的
    # 清单时这份实现只补不撤。
    _released, stale = stage_mod.release_stale_pins(workspace, ids, owner=session_id)
    for problem in stale:
        log.warning("附件副本的旧引用没能撤销：%s", problem)
    for name in ids:
        if not name:
            continue
        try:
            pinned_ok = stage_mod.pin(workspace, name, owner=session_id,
                                      reason="附件账本仍引用这一轮")
        except Exception:  # noqa: BLE001 - pin 失败本身是一件要看见的事实
            log.warning("附件副本的引用没能记下（%s）", name, exc_info=True)
            pinned_ok = False
        if not pinned_ok:
            _emit_status(
                emit,
                "附件副本的引用关系没能记下来（%s）：下一次清理有可能把它当成旧"
                "副本收回；重试之前请先确认工作区的 %s 里那份还在。"
                % (name, stage_mod.ATTACHMENTS_DIR_NAME))


def _report_prune_problems(outcome, emit) -> bool:
    """清理结论里的 problems → **可见**的 ``status`` 事件 → 说了没有。

    为什么复用既有的 ``status`` 种类（而不是新造一个事件）：headless 的对外契约是
    "stdout 一行一条 JSON，``type`` 是既有那几种"，附件记账失败（`_record_attachments`）
    与取消说明（`HeadlessStop.request`）走的都是 ``status``。加一个新 ``type`` 会改
    对外契约；复用同一种事件只是多了一句话。面板那条路的等价物是
    `HarnessLane._report_prune_problems` → `_show_attachment_problem`。
    """
    problems = tuple(getattr(outcome, "problems", ()) or ())
    if not problems or not callable(emit):
        return False
    emit({"type": "status", "text":
          "旧附件副本没能全部收回（工作区会继续占着这些字节）：\n"
          + "\n".join(f"· {problem}" for problem in problems)})
    return True


def _prune_staged(config, session_id, workspace, *, turn_id: str = "", emit=None) -> None:
    """按**账本里还活着的回合**清一次旧副本，并把删不掉的如实说出来（X6 的 headless 侧）。"""
    from .assistant import harness_attachments as stage_mod

    live = _ledger_turn_ids(config, session_id)
    if turn_id:
        live = live + (str(turn_id),)
    try:
        outcome = stage_mod.prune(workspace, live_turns=live)
    except Exception as error:  # noqa: BLE001 - 清理失败不许弄坏这一轮，但必须说出来
        log.warning("附件副本清理失败（这一轮照常）", exc_info=True)
        if callable(emit):
            emit({"type": "status", "text":
                  f"旧附件副本没能清理（{type(error).__name__}）：工作区会继续占着磁盘空间。"})
        return
    _report_prune_problems(outcome, emit)


def _emit_status(emit, text: str) -> None:
    """一句人话 → ``status`` 事件（emit 没给就只说日志，绝不抛）。"""
    if not callable(emit):
        log.info("%s", text)
        return
    emit({"type": "status", "text": str(text)})


def _stage_attachments(workspace, turn_id, paths, *, cancel=None, deadline=None):
    """`--attach` 的文件 → 这一轮在工作区里的副本（`harness_attachments.stage`）。

    与面板**同一个函数、同一份纪律**：字节就是证据（复制时边读边算 sha256，落盘后
    再核对一次）、失败可见（整轮 `ok=False` + 人话原因 ⇒ 调用方**不发送**）、路径逃逸
    与同名冲突在这里挡住、回合目录数有界。

    `cancel` / `deadline` 透传到复制循环（H0-B08，X6 的消费侧）：headless 的长复制要能被
    Ctrl+C 打断、也要有总时限，否则"信号落在复制里"就只能等它读完再说。两者都为空时
    行为与修之前逐字节相同。

    失败抛 `ConfigError`（退出码 2）：这时一个字节的正文都还没发出去，"参数指着的文件
    读不到"就是一个启动前问题，不是回合结论。
    """
    from .assistant import harness_attachments as stage_mod

    result = stage_mod.stage(workspace, turn_id, tuple(paths or ()),
                             cancel=cancel, deadline=deadline)
    if result.ok:
        return result
    raise ConfigError(
        "附件没能放进工作区，这一句没有发送：\n"
        + "\n".join(f"· {problem}" for problem in result.problems))


def _record_attachments(config, session_id, turn_id, *, task, staged, paths, emit):
    """这一轮的附件落成账本（与面板**同一份** `AttachmentLedger`；失败只报不拦）。

    记账是旁路：它失败不会拦下这一轮（面板同一条），但必须**说出来**——否则"这一轮
    发过哪些附件、副本还是不是那一份"事后不可查，重试只能重发文字。
    """
    from .assistant import attachment_store as store_mod

    try:
        ledger = store_mod.AttachmentLedger(config, session_id)
    except Exception as error:  # noqa: BLE001 - 建不出账本就是没有账本
        emit({"type": "status", "text": "附件账本不可用（这一轮照常发送）："
                                       + _safe_error(error)})
        return
    try:
        result = ledger.record(turn_id=turn_id, text=str(task or ""),
                               display_text=str(task or ""), paths=list(paths),
                               staged=staged)
    except Exception as error:  # noqa: BLE001 - 记账炸了也不许吞掉这一轮
        emit({"type": "status", "text": "附件记账失败（这一轮照常发送）："
                                       + _safe_error(error)})
        return
    if not result.accepted:
        emit({"type": "status",
              "text": result.reason or "附件记录没能保存（这一轮照常发送）"})
    elif tuple(result.notes or ()):
        emit({"type": "status", "text": "；".join(str(note) for note in result.notes)})


def _attachment_event(staged, *, declared) -> dict:
    """这一轮附件的事实（机器可读）：哪几份、多大、什么摘要、哪几份算图片候选。"""
    from .assistant import harness_attachments as stage_mod

    images = {staged_file.name for staged_file in stage_mod.image_candidates(staged.files)}
    return {
        "files": [
            {"name": item.name, "relative": item.relative, "bytes": item.size,
             "sha256": item.digest, "imageCandidate": item.name in images}
            for item in staged.files
        ],
        "turnDir": staged.turn_dir,
        "workspaceRoot": staged.root,
        # 产品这一侧有没有"聊天模型能看图"的声明（`True`/`False`；`None` = 这轮不是
        # 产品在声明——脚本 provider 的能力声明在脚本里，由 Harness 自己解析）。
        "imageInputDeclared": declared,
    }


def _attachments_context(config, task, staged):
    """这一轮的提交上下文：**产品自己的**装配函数 + 工作区里的那几份副本。

    与面板走同一个 `harness_context.build`：正文里明文列出工作区相对路径
    （`staged.text_block()`），机器可读的那份相对路径进 `structured["attachmentFiles"]`，
    图片候选进 `payload.attachments`。这里**不判能力、不读图片字节**。
    """
    from .assistant import harness_attachments as stage_mod
    from .assistant import harness_context as context_mod

    return context_mod.build(
        config,
        session=None,
        user_text=str(task or ""),
        files_text=staged.text_block(),
        files=staged.relative_paths(),
        images=stage_mod.image_candidates(staged.files),
    )


def _image_input_declared(config, script):
    """产品这一侧有没有声明"聊天模型能看图" → ``True`` / ``False`` / ``None``。

    判据只有一处：`harness_session.image_input_declared`（源头是 `capability_args`
    那份 JSON 的**真值**，也就是设置里那条视觉路由）。修前这里自己又解析了一遍同一份
    JSON，口径虽然一样，但两份代码必然漂——所以现在这里只是一个**委托**，三种结果
    原样转出：

    * ``True``：产品声明了聊天模型看图 —— 图片会作为真 image part 发出；
    * ``False``：产品**声明了不支持**（视觉路由指向独立端点）—— Harness 不发，并在
      提示里明说；
    * ``None``：这一轮不是产品在声明（脚本 provider 的能力声明在脚本里，由 Harness
      自己解析；或者读不出设置/没有服务商）。这时宁可不说话，也不说一句不成立的话。
      "没配好"不是"不支持"，所以它不许被压成 ``False``。
    """
    if script:
        return None
    from .assistant import harness_session

    try:
        settings = config.chat_settings()
    except Exception:  # noqa: BLE001 - 读不出设置 = 不替它说话
        return None
    provider = getattr(settings, "active_config", None)
    if provider is None:
        return None
    return harness_session.image_input_declared(provider, config=config)


def _image_notice_facts(context, staged) -> dict | None:
    """这一轮图片通知的全部事实；没有图片 → ``None``。

    与面板共用 `harness_context.image_facts`（总数 = 候选与引用的较大者；`refused` =
    候选里**没能**变成可发送引用的张数，也就是坏图那一档）。降级事实走**探针**：
    headless 这条路径不跑本机 OCR（Qt-free 契约不许 import PySide6），所以它只会是
    `not_wired`（本机有 OCR，但这条路径不转写）或 `unavailable`（本机没有模型），
    两句话都是真的——不拿面板的行为替这里许愿。
    """
    from .assistant import harness_attachments as stage_mod
    from .assistant import harness_context as context_mod
    from .assistant import image_degrade

    candidates = stage_mod.image_candidates(getattr(staged, "files", ()) or ())
    images = list((getattr(context, "structured", {}) or {}).get("attachmentImages") or ())
    if not candidates and not images:
        return None
    count, refused = context_mod.image_facts(images, candidates)
    degraded, engine_note = image_degrade.fallback_fact()
    return {"count": count, "refused": refused,
            "degraded": degraded, "engine_note": engine_note}


def _image_transport_text(declared, facts, *, submitted=None, over_budget: bool = False) -> str:
    """headless 的图片状态那句话（**措辞唯一出处**仍是 `harness_context`）。

    `submitted` / `over_budget` 是这里补上的两档：修前 headless 只说提交前的"计划"，
    于是坏图、超预算、提交失败三档在这条路径上永远不可达（同一句话还漏了"未声明"
    那一轮：那时 `declared is None`，旧代码干脆一个字都不说）。
    """
    if not facts:
        return ""
    from .assistant.harness_context import image_transport_notice

    return image_transport_notice(
        int(facts.get("count") or 0), declared, submitted=submitted,
        refused=int(facts.get("refused") or 0), over_budget=over_budget,
        degraded=str(facts.get("degraded") or ""),
        engine_note=str(facts.get("engine_note") or ""))


def _view_status_text(view) -> str:
    """JSONL `status` 是机器轨迹记录，写完整诊断原文；`note_full` 缺失时回退 `note`。"""
    full = getattr(view, "note_full", "") or ""
    return str(full or getattr(view, "note", "") or "")


def _run_agent_harness(task, *, workspace=None, config=None, turn_id=None,
                       session_id=None, emit=None, verify="", script="",
                       approval="", allow_interpreters=False,
                       attachments=(), timeout=None) -> HeadlessResult:
    """Harness 版的一回合：提交 → 消费投影 → 用**同一份视图**给结论。

    这里**没有** provider、没有 Turn Journal、不写会话库：执行与会话权威都在 Harness
    的 store 里。本函数只做三件事——把任务的线缆表示提交上去、把投影的变化翻成
    JSON 行、把终态视图翻成 `(status, code, exit_code)`。

    `attachments`（`--attach`）走的是面板那条**同一份**链：物化进工作区 → 记进附件
    账本 → 写进提交载荷（正文里明文写工作区相对路径；图片另进 `payload.attachments`，
    发不发由 Harness 按模型声明决定）。
    """
    from .assistant import harness_session
    from .harness_client.errors import HarnessTimeout, HarnessTransportClosed

    config, workspace = _prepare_harness_config(config, workspace)
    engine = harness_session.engine_mode(config)
    if engine == harness_session.ENGINE_OFF:
        # `--harness` 明确要求走 Harness：这里没有配置就按 stdio（一进程一引擎）走，
        # **不**回落到进程内 provider。
        engine = harness_session.ENGINE_STDIO
    if script:
        script_path = Path(script).expanduser()
        if not script_path.is_file():
            raise ConfigError(f"--harness-script 不是文件：{script_path}")

    emit = emit or (lambda event: None)
    turn_id = str(turn_id or uuid.uuid4().hex)
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", turn_id):
        turn_id = uuid.uuid4().hex
    session_id = str(session_id or f"headless-{uuid.uuid4().hex[:16]}")
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", session_id):
        session_id = f"headless-{uuid.uuid4().hex[:16]}"

    # C4/X6：停止面**先装**，再复制附件——长复制里按 Ctrl+C 也要能落到这一轮上
    # （复制循环每读一块问一次 `stop.cancelled()`；信号若早于回合，`arm()` 会补发
    # `turn.cancel`）。截止时间与回合等待共用同一个 `timeout`：超了就不再继续复制。
    stop = HeadlessStop(emit, turn_id)
    stop.install()
    try:
        stage_deadline = (
            time.monotonic() + float(timeout) if timeout is not None else None)
        # X6 的 headless 侧：账本仍引用着的回合必须在复制**之前** pin 上——`stage()`
        # 内部那次按条数清理只认 pin 与副本身份，不看账本。纯文字轮没有附件要保护，
        # 所以与面板同一条：一个字节都不复制时既不 pin 也不写状态。
        if attachments:
            _pin_ledger_turns(config, session_id, workspace, emit)
        staged = _stage_attachments(
            workspace, turn_id, attachments,
            cancel=stop.cancelled, deadline=stage_deadline)
    except BaseException:
        # 复制没成（含 Ctrl+C 打断）：这一轮一个字节都没发出去，停止面必须还原。
        stop.close()
        raise
    # 复制过程中顺带做的那次清理，失败要**说出来**（H0-W5b③：headless 侧修前没有出口）。
    _report_prune_problems(getattr(staged, "prune", None), emit)

    assistant = harness_session.HarnessAssistant(
        config,
        engine=engine,
        workspace=workspace,
        script=script or None,
        approval=approval or None,
        # 解释器执行由**显式**声明开启，不由 `allow` 档或其他硬闸门连带放行：一条路是这里
        # 的 `--allow-interpreters`（操作者在这一条命令上说的），另一条是配置里的执行档
        # `assistant_harness_exec_tier`（用户设置页选过的；`HarnessAssistant` 会翻成
        # `--exec-tier`）。两者在 Harness 侧是同一个判断（旧写法 = `workspace` 档），
        # 矛盾时启动即拒绝。见 `HarnessAssistant` 里的注释与 `exec_tier_conflict`。
        allow_interpreters=bool(allow_interpreters),
    )
    if not assistant.available():
        raise ConfigError(
            "Harness 不可用：pet-harness 未构建/未安装（PET_HARNESS_BIN 或构建产物）"
        )

    emitted = {"text": "", "reasoning": "", "note": "", "tools": 0, "approvals": 0}

    def on_view(view) -> None:
        text = view.answer_text
        if text.startswith(emitted["text"]) and len(text) > len(emitted["text"]):
            delta = text[len(emitted["text"]):]
            emitted["text"] = text
            emit({"type": "text", "turn_id": turn_id, "text": delta})
        elif text != emitted["text"]:
            # durable 重建的正文与草稿不同：整段替换，不做假增量。
            emitted["text"] = text
            emit({"type": "text", "turn_id": turn_id, "text": text, "replace": True})
        reasoning = view.reasoning
        if reasoning != emitted["reasoning"]:
            delta = reasoning[len(emitted["reasoning"]):] if reasoning.startswith(
                emitted["reasoning"]) else reasoning
            emitted["reasoning"] = reasoning
            if delta:
                emit({"type": "reasoning", "turn_id": turn_id, "text": delta})
        note_text = _view_status_text(view)
        if note_text and note_text != emitted["note"]:
            emitted["note"] = note_text
            emit({"type": "status", "turn_id": turn_id, "text": note_text})
        for row in view.tools[emitted["tools"]:]:
            emit({"type": "tool_call", "turn_id": turn_id, "tool": row.tool_name,
                  "code": row.outcome or row.state, "target": row.target})
            emitted["tools"] += 1
        pending = view.pending_approvals
        if len(pending) > emitted["approvals"]:
            emitted["approvals"] = len(pending)
            for item in pending:
                emit({"type": "approval_request", "turn_id": turn_id,
                      "request_id": item.request_id, "summary": item.summary,
                      "options": list(item.options)})

    def decide_approval(request):
        # headless 没有确认面：ask 档下无人应答 = 不许做（fail-closed），并且说出来。
        emit({"type": "approval", "turn_id": turn_id, "decision": "deny",
              "request_id": request.request_id, "summary": request.summary})
        return "deny"

    emit({"type": "run_started", "turn_id": turn_id, "session_id": session_id,
          "workspace": str(workspace), "task_chars": len(str(task or "")),
          "engine": "harness"})
    emit({"type": "turn_started", "turn_id": turn_id})
    context = None
    image_facts = None
    declared = None
    image_note = ""
    if staged.files:
        # 附件先落账本，再装上下文：账本失败不拦这一轮（与面板同一条），但必须说出来。
        _record_attachments(config, session_id, turn_id, task=task, staged=staged,
                            paths=tuple(attachments or ()), emit=emit)
        # 账本记完（= 这一份还被引用着）之后：pin 一次并按 live_turns 清一次旧副本。
        # 与面板 `_record_attachments` 的时序逐条对齐（记完账 → pin → prune）。
        _pin_ledger_turns(config, session_id, workspace, emit)
        _prune_staged(config, session_id, workspace, turn_id=turn_id, emit=emit)
        context = _attachments_context(config, task, staged)
        declared = _image_input_declared(config, script)
        emit({"type": "attachments", "turn_id": turn_id,
              **_attachment_event(staged, declared=declared)})
        # 图片这一轮的全部事实（总数 / 坏图 / 降级）。**未声明**（`None`）也要说：
        # Harness 的缺省同样不发图，旧代码在那一档一个字都不说，等于静默丢图。
        image_facts = _image_notice_facts(context, staged)
        image_note = _image_transport_text(declared, image_facts)
        if image_note:
            emit({"type": "status", "turn_id": turn_id, "text": image_note})        # 视频（G6）：副本进了工作区但**发不到模型**（本版 Harness 没有视频面）。
        # 这条链会把每个附件的路径写进正文，所以这里必须说清"看得到路径、看不到画面"
        # ——否则用户会以为模型看过那段视频。
        from . import video_input

        videos = [item.name for item in staged.files
                  if video_input.attachment_is_video(item.name)]
        if videos:
            emit({"type": "status", "turn_id": turn_id,
                  "text": "；".join(video_input.staged_notice(name) for name in videos)})
    # C4：停止面已在复制之前装好（见上），这里只需要把它交到回合上。
    try:
        turn = assistant.submit_turn(
            str(task or ""),
            session_id=session_id,
            turn_id=turn_id,
            verification=_verification_spec(verify, workspace),
            nonce=turn_id,
            context=context,
            on_view=on_view,
            approval_decider=(
                None if (approval or harness_session.approval_mode(config)) == "allow"
                else decide_approval
            ),
            timeout=timeout,
        )
        receipt = turn.submit()
        stop.arm(turn)
    except Exception as exc:  # noqa: BLE001 - 提交失败是本回合的结论，不是进程崩溃
        stop.close()
        assistant.close()
        message = _safe_error(exc)
        # 图片在这一档确定没送出：改口说"提交失败"，别让屏上留着提交前那句"计划"。
        failure_note = _image_transport_text(declared, image_facts, submitted=False)
        if failure_note and failure_note != image_note:
            emit({"type": "status", "turn_id": turn_id, "text": failure_note})
        emit({"type": "error", "turn_id": turn_id, "code": "harness_unavailable",
              "message": message})
        emit({"type": "turn_finished", "turn_id": turn_id, "status": "failed",
              "code": "harness_unavailable", "exit_code": EXIT_FAILED})
        return HeadlessResult(
            exit_code=EXIT_FAILED, turn_id=turn_id, session_id=session_id,
            status="failed", code="harness_unavailable", text="",
            trace={"source": "harness", "error": message}, events=[],
        )
    accepted_note = _image_transport_text(declared, image_facts, submitted=True)
    if accepted_note and accepted_note != image_note:
        image_note = accepted_note
        emit({"type": "status", "turn_id": turn_id, "text": accepted_note})
    emit({"type": "status", "turn_id": turn_id,
          "text": f"harness 已受理（{receipt.receipt.get('receiptId') or 'accepted'}）"})

    view = None
    error_text = ""
    error_code = ""
    cancel_record = None
    cancel_error = ""
    try:
        view = turn.wait(timeout)
        if view is not None and str(getattr(view, "terminal_state", "") or "") == "cancelled":
            # A6 的公开取消记录：客户端读到的就是 durable 那份 19 字段对象。读不到要**说出来**，
            # 不能把"读不到"降级成"这一轮没有问题"（与面板/客户端的同一条纪律）。
            try:
                cancel_record = turn.cancel_resolution()
            except Exception as exc:  # noqa: BLE001 - 读不到记录不是回合结论，但必须是可见事实
                cancel_error = _safe_error(exc)
                emit({"type": "error", "turn_id": turn_id,
                      "code": "cancel_resolution_unreadable", "message": cancel_error})
            else:
                if cancel_record is not None:
                    emit({
                        "type": "cancel_resolution",
                        "turn_id": turn_id,
                        "event_id": cancel_record.get("eventId", ""),
                        "sequence": cancel_record.get("sequence", 0),
                        "record": cancel_record.get("record") or {},
                    })
                else:
                    # 被取消的回合按契约必须有这条记录。等到界还没有，就是"读不到"——
                    # 说出来，不降级成"这一轮没有问题"。
                    cancel_error = "the cancel resolution never appeared for a cancelled turn"
                    emit({"type": "error", "turn_id": turn_id,
                          "code": "cancel_resolution_missing", "message": cancel_error})
    except Exception as exc:  # noqa: BLE001 - 等不到终态也要如实收口
        error_text = _safe_error(exc)
        if isinstance(exc, HarnessTimeout):
            error_code = "harness_timeout"
        elif isinstance(exc, HarnessTransportClosed):
            error_code = "harness_transport_closed"
        else:
            error_code = "harness_error"
        emit({"type": "error", "turn_id": turn_id, "code": error_code,
              "message": error_text})
    finally:
        stop.close()
        assistant.close()

    if view is None:
        code = error_code or "harness_timeout"
        emit({"type": "turn_finished", "turn_id": turn_id, "status": "failed",
              "code": code, "exit_code": EXIT_FAILED})
        return HeadlessResult(
            exit_code=EXIT_FAILED, turn_id=turn_id, session_id=session_id,
            status="failed", code=code, text="", trace={
                "source": "harness", "error": error_text,
                "projectionDigest": "",
            }, events=[],
        )

    outcome = harness_session.outcome_from_view(view)
    job = view.job_view()
    trace = {
        "source": "harness",
        "projectionDigest": view.projection_digest,
        "terminalState": view.terminal_state,
        "reasonCodes": list(view.reason_codes),
        # D4.5-A8：终态自己点名的待办原样带出（"没人判过"时就是缺的那条判据）。
        # 退出码仍是 1（不是 completed），但脚本读得到"为什么不是完成"。
        "pendingItems": list(getattr(view, "pending_items", ()) or ()),
        "calls": [
            {"tool": row.tool_name, "target": row.target, "state": row.state,
             "outcome": row.outcome, "approval": row.approval, "summary": row.summary}
            for row in view.tools
        ],
        "quiescence": dict(view.quiescence),
        # D4.5-A11：附件 provenance（源 + staged 副本各自的 digest/mime/size/稳定引用）。
        # 没有附件的一轮是空列表——"没有"与"读不到"不混为一谈。
        "attachments": trace_attachments(config, session_id),
        "issues": list(view.issues),
        # C4：被取消的回合把 A6 的公开记录原样带上（键名与 wire 一致），读不到时留原因。
        "cancelResolution": (cancel_record or {}).get("record"),
        "cancelResolutionEventId": (cancel_record or {}).get("eventId", ""),
        "cancelResolutionError": cancel_error,
    }
    for call in trace["calls"]:
        emit({"type": "tool_call", "turn_id": turn_id, "tool": call["tool"],
              "code": call["outcome"] or call["state"], "target": call["target"]})
    emit({"type": "trace", "turn_id": turn_id, "trace": trace})
    # 终态点名"装不下"时，图片确定没送出：把提交后那句改口（F04 的同一个口径）。
    from .chat import terminal_reason as reason_mod

    if (image_facts and reason_mod.REASON_CONTEXT_OVERFLOW
            in tuple(str(code or "") for code in (view.reason_codes or ()))):
        overflow_note = _image_transport_text(
            declared, image_facts, submitted=True, over_budget=True)
        if overflow_note and overflow_note != image_note:
            emit({"type": "status", "turn_id": turn_id, "text": overflow_note})
    exit_code = EXIT_OK if outcome.status == "completed" else EXIT_FAILED
    emit({"type": "turn_finished", "turn_id": turn_id, "status": outcome.status,
          "code": outcome.code, "exit_code": exit_code,
          "job_status": job["status"], "job_note": job["note"],
          "pending_items": list(getattr(view, "pending_items", ()) or ()),
          "projection_digest": view.projection_digest})
    return HeadlessResult(
        exit_code=exit_code,
        turn_id=turn_id,
        session_id=session_id,
        status=outcome.status,
        code=outcome.code,
        text=view.answer_text,
        trace=trace,
        events=[],
    )


def trace_attachments(config, session_id) -> list:
    """→ 这一轮/这个会话的附件 provenance（源 + staged 副本各自的 digest/mime/size/引用）。

    **一个纯函数、两处读者**：面板的 `attachment_provenance()` 与这里的 `trace` 都调它，
    所以"用户看到的"与"脚本读到的"是同一份事实，不是各拼一份。没有记录的会话 → 空列表
    （= 确实没有，而不是读不到：读不到时 `attachment_store` 自己报状态）。
    """
    from .assistant import attachment_store as attachment_store_mod

    if not str(session_id or "").strip():
        return []
    try:
        return attachment_store_mod.provenance_report(config, session_id)
    except Exception:  # noqa: BLE001 - 附件是旁路：读不到就不编一份
        return []


# ---------------------------------------------------------------- 旧数据迁移入口
_MIGRATE_USAGE = (
    '用法: python -m pet --harness-migrate [--apply] [--source DIR] [--bundle DIR]'
    "\n"
    "  默认只 dry-run（不写束、不导入）；--apply 才建束→校验→导入（Harness 离线命令）"
    "\n"
    "  退出码：0 成功 / 1 失败 / 2 参数错；不能与 --agent 组合（迁移不跑 headless 回合）"
    "\n"
)


def run_harness_migration(argv, *, config=None, stdout=None, stderr=None) -> int:
    """旧数据一次性迁移（Qt-free CLI 入口）：dry-run → build → verify → import。

    输出是 JSON Lines（`type` 区分），与 headless 回合同一套"每行一个事实"的口径：
    `migration_started` → `migration_step`（每步一条）→ `migration_done`，
    `rejects` 非空时再补一条 `migration_rejects`（逐条可见，不是只给个数）。
    退出码：0 成功、1 失败、2 参数错。

    **迁移器的错误也以 `migration_done` 收尾**：`harness_migration.MigrationError`（源目录
    不是助手命名空间、输出目录落进源树……）由这里就地接住，落一条 `ok=false` 的
    `migration_done` + 退出码 1，`code` 照原样带上。不许它穿到 `main` 的
    `except Exception`——那条只写一行 `code:"migration"` 的 error 加 `turn_finished`，
    按"每轮以 `migration_done` 收尾"读事件的消费方会以为这一轮还在跑。
    """
    from .assistant import harness_import
    from .assistant.harness_migration import MigrationError

    argv = list(argv)
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    apply = False
    source = ""
    bundle = ""
    index = 0
    while index < len(argv):
        token = str(argv[index])
        if token in ("-h", "--help"):
            out.write(_MIGRATE_USAGE)
            return EXIT_OK
        if token == "--apply":
            apply = True
            index += 1
            continue
        if token in ("--source", "--bundle"):
            if index + 1 >= len(argv):
                err.write("error: " + token + " 缺少参数" + "\n")
                return EXIT_CONFIG
            value = str(argv[index + 1])
            if token == "--source":
                source = value
            else:
                bundle = value
            index += 2
            continue
        err.write("error: 未知参数 " + token + "\n")
        return EXIT_CONFIG

    def emit(payload: dict) -> None:
        out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        out.flush()

    if config is None:
        from .config import Config

        try:
            config = Config()
        except Exception as exc:  # noqa: BLE001 - 读配置失败就是退出码 2
            err.write("error: 读取配置失败（" + type(exc).__name__ + "）\n")
            return EXIT_CONFIG
    # 默认源/束只解析一次：`migration_started` 回显的那两个值就是失败事件里
    # `sourceRoot` / `bundleDir` 的那两个值，读事件的人不用自己重算一遍默认值。
    source_root = source or str(harness_import.default_source(config))
    bundle_dir = bundle or str(harness_import.default_bundle(config))
    emit({"type": "migration_started", "apply": apply,
          "source": source_root, "bundle": bundle_dir})
    # 失败事件要报"真的走到哪一步"：`run` 的 `steps` 是它的局部量，异常一抛就拿不到了，
    # 所以经 `progress` 回调同步一份（回调只 append，不参与任何判定，见 harness_import.run）。
    ran_steps: list = []
    try:
        report = harness_import.run(
            config,
            source=source or None,
            bundle=bundle or None,
            apply=apply,
            progress=ran_steps.append,
        )
    except MigrationError as exc:
        # 与 `MigrationReport.as_dict()` 同一套键：消费方读结论只有一条路径，失败不是
        # 另一种形状。`steps` 是真正跑过的步骤（`plan` 之前就抛 = 空），`code` 是
        # `MigrationError` 的闭集码（`source_not_namespace` 等），比中文 detail 更适合
        # 让调用方分支。
        emit({"type": "migration_done", "ok": False, "applied": False,
              "sourceRoot": source_root, "bundleDir": bundle_dir, "bundleId": "",
              "steps": list(ran_steps), "plan": {}, "verification": {}, "import": {},
              "rejects": [], "rejectCount": 0, "errors": [str(exc)],
              "elapsedMs": 0, "code": exc.code})
        err.write("error: " + str(exc) + "\n")
        return EXIT_FAILED
    for step in report.steps:
        emit({"type": "migration_step", "step": step})
    payload = report.as_dict()
    emit(dict(payload, type="migration_done"))
    if report.rejects:
        emit({"type": "migration_rejects", "count": len(report.rejects),
              "rejects": payload["rejects"]})
    if not report.ok:
        for message in report.errors:
            err.write("error: " + str(message) + "\n")
    return EXIT_OK if report.ok else EXIT_FAILED


# ---------------------------------------------------------------- 输出与 CLI
class _EventWriter:
    def __init__(self, out, err, *, json_mode, turn_id):
        self.out = out
        self.err = err
        self.json_mode = bool(json_mode)
        self.turn_id = str(turn_id)
        self.events: list[dict] = []

    def emit(self, event):
        if not isinstance(event, dict):
            return
        payload = dict(event)
        payload.setdefault("type", "event")
        payload.setdefault("turn_id", self.turn_id)
        self.events.append(payload)
        if self.json_mode:
            self.out.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.out.flush()
            return
        kind = payload.get("type")
        if kind == "text":
            self.out.write(str(payload.get("text") or ""))
            self.out.flush()
        elif kind == "status":
            self.err.write(str(payload.get("text") or "") + "\n")
            self.err.flush()
        elif kind == "error":
            self.err.write("error: " + str(payload.get("message") or "") + "\n")
            self.err.flush()
        elif kind == "tool_call":
            tool = payload.get("tool") or "unknown"
            self.err.write(f"[tool] {tool} {payload.get('code') or ''}\n")
            self.err.flush()


def _config_error(writer, exc, *, code="config", exit_code=EXIT_CONFIG):
    writer.emit({"type": "error", "code": code, "message": _safe_error(exc)})
    writer.emit({"type": "turn_finished", "status": "config_error",
                 "code": code, "exit_code": exit_code})


def main(argv=None, *, config=None, provider=None, stdout=None, stderr=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    turn_id = uuid.uuid4().hex
    writer = _EventWriter(
        stdout or sys.stdout,
        stderr or sys.stderr,
        json_mode="--json" in argv,
        turn_id=turn_id,
    )
    if any(token in ("--harness-migrate",) for token in argv):
        rest = [token for token in argv if token != "--harness-migrate"]
        # 两种模式的参数面没有交集：同时给出就是用法错，明确拒绝（退出码 2，与
        # run_harness_migration 的参数错同一语义）。这里**不**透传给迁移解析器 ——
        # 它只会报"未知参数 --agent"，读起来像拼错，而真实原因是两个模式不能组合；
        # 也绝不"挑一个跑"：迁移入口不跑 headless 回合，悄悄忽略一半参数等于谎报。
        conflicts = [token for token in rest
                     if token == "--agent" or str(token).startswith("--agent=")]
        if conflicts:
            writer.err.write("error: --harness-migrate 不能与 " + conflicts[0]
                             + " 组合（迁移入口不跑 headless 回合）\n")
            writer.err.flush()
            return EXIT_CONFIG
        try:
            return run_harness_migration(rest, config=config,
                                         stdout=stdout, stderr=stderr)
        except Exception as exc:  # noqa: BLE001 - 进程级失败也只落一行 JSON
            _config_error(writer, exc, code="migration", exit_code=EXIT_FAILED)
            return EXIT_FAILED
    try:
        args = _parse_agent_args(argv)
    except ConfigError as exc:
        _config_error(writer, exc)
        return EXIT_CONFIG
    if args.help:
        writer.out.write(_USAGE)
        return EXIT_OK
    try:
        result = run_agent(
            args.task,
            workspace=args.workspace,
            config=config,
            provider=provider,
            turn_id=turn_id,
            emit=writer.emit,
            harness=True if args.harness else None,
            verify=args.verify,
            harness_script=args.harness_script,
            harness_approval=args.harness_approval,
            allow_interpreters=args.allow_interpreters,
            attachments=args.attachments,
        )
        return result.exit_code
    except ConfigError as exc:
        _config_error(writer, exc)
        return EXIT_CONFIG
    except Exception as exc:  # noqa: BLE001 - 进程级失败也只落一行 JSON
        _config_error(writer, exc, code="internal", exit_code=EXIT_FAILED)
        return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
