# -*- coding: utf-8 -*-
"""「高级 › 诊断与数据」那一组的**只读事实**（设置页重构 B3）。

规格：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §1.5（诊断组）、
§2.3（工具轮数上限）、§2.4（额外可读目录）、§2.5 #21/#22/#23（三枚能力/权限事实）、
§5 B3。裁定 #2/#3/#13：这三件事从用户面移除之后，**能力不许静默消失**——所以它们在
这里各留一行只读事实，没有一个控件。

三条纪律：

1. **本模块不画界面、不写配置**：只有"读配置 → 一句人话"。每个函数都能在没有 Qt、
   没有窗口的进程里跑，所以判据可以脱离面板单测。
2. **一句话都不自己编**：句子骨架与选项词全部来自 `settings_copy`（`ADVANCED_DIAG_*`），
   这一层只负责填值。
3. **不出现引擎内部名词**：写「内置」/「旧引擎」，不写可执行文件名、不写路径、不写
   `Harness`（`tests/test_assistant_settings_simplified.py` 那条守卫会红）。

**这一组不是偏好面**：轮数上限产品**没有**写入面（规格 §2.3 点名「这一版不提供修改」），
额外可读目录由 `extra_read_dirs` 编辑同一个既有键。手改过的存量值继续按运行时口径生效，
但不被设置页任何一次写入改写（守卫见
`tests/test_assistant_settings_advanced.py::test_a_stored_rounds_value_is_never_rewritten_by_any_settings_write...`）。

**S6 引擎分域**：`scoped_facts` 给每条事实标上 `FACT_BOTH` / `FACT_BUILTIN` /
`FACT_LEGACY` 作用域；页面据此只显示当前引擎适用事实（`facts()` 保留为只要文字的兼容入口）。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re

from . import settings_copy

log = logging.getLogger(__name__)

#: 审批三档的**取值顺序**（与 `settings.APPROVAL_CHOICES`、`pet-harness --approval` 同序）。
#: 上屏文字在 `settings_copy.ADVANCED_DIAG_APPROVAL_LABELS`，这里只有取值（没有中文）。
APPROVAL_MODES = ("ask", "allow", "deny")

#: 诊断事实的作用域：按当前引擎只展示适用项（S6）。
FACT_BOTH = "both"
FACT_BUILTIN = "builtin"
FACT_LEGACY = "legacy"


@dataclass(frozen=True)
class DiagnosticFact:
    """一条只读事实 + 它的适用引擎作用域。"""

    text: str
    scope: str


#: 验证读数 → `settings_copy.ADVANCED_DIAG_VERIFICATION_LABELS` 的下标。
#: 判据只有一处（`harness_session.verification_default`），这里只把它的三种读数翻成词；
#: 「没写任何东西」与「显式关掉」在诊断行上同一档（都没有声明判据），因为这一行只有一句
#: 话的位置，而它们对"这一轮按什么收口"是同一件事。
_VERIFY_LABELS = {"command": 0, "artifacts": 1}


def _get(config, key, default=None):
    """读一个配置键；没有配置对象时给缺省（诊断行不因为"没有配置"整块消失）。"""
    if config is None:
        return default
    try:
        return config.get(key, default)
    except Exception:  # noqa: BLE001 - 读不出来按缺省说，不把整组带崩
        log.info("诊断行读不到 %s（按缺省显示）", key, exc_info=True)
        return default


def _toggle_label(on: bool) -> str:
    labels = settings_copy.ADVANCED_DIAG_TOGGLE_LABELS
    return labels[0] if on else labels[1]


# ---------------------------------------------------------------- 逐条事实
def uses_builtin_engine(config) -> bool:
    """当前是否内置引擎（判据只有一处：`harness_session.engine_mode`）。

    读不出来按出厂默认（内置）处理，与 `engine_mode` 的兜底同一条。
    """
    from . import harness_session as session_mod

    try:
        return session_mod.engine_mode(config) != session_mod.ENGINE_OFF
    except Exception:  # noqa: BLE001 - 读不出来按"出厂默认（内置）"说，与 engine_mode 同一条
        log.info("读执行引擎失败（按出厂默认显示）", exc_info=True)
        return True


def uses_legacy_engine(config) -> bool:
    return not uses_builtin_engine(config)


def engine_fact(config) -> str:
    """执行引擎：内置 / 旧引擎（判据只有一处：`harness_session.engine_mode`）。"""
    labels = settings_copy.ADVANCED_DIAG_ENGINE_LABELS
    built_in = uses_builtin_engine(config)
    return settings_copy.ADVANCED_DIAG_ENGINE.format(label=labels[0] if built_in else labels[1])


def approval_fact(config) -> str:
    """审批：每次问我 / 预先批准 / 一律拒绝（内置引擎的审批档，顶栏那个按钮写的就是它）。"""
    from . import harness_session as session_mod

    try:
        mode = str(session_mod.approval_mode(config) or "").strip().lower()
    except Exception:  # noqa: BLE001 - 脏值按最严的 ask 说，绝不暗示"更宽松"
        log.info("读审批档失败（按默认档显示）", exc_info=True)
        mode = session_mod.APPROVAL_DEFAULT
    labels = settings_copy.ADVANCED_DIAG_APPROVAL_LABELS
    index = APPROVAL_MODES.index(mode) if mode in APPROVAL_MODES else 0
    return settings_copy.ADVANCED_DIAG_APPROVAL.format(label=labels[index])


def verification_fact(config) -> str:
    """验证：命令档 / 产物档 / 没有声明判据。

    判据与提交给引擎的那一份同源（`harness_session.verification_default`）：这里不做第二
    套解析。判据写坏了（`VerifyConfigError`）也算"没有可用的判据"——那一轮不会被判成完成，
    与「没声明」对用户是同一个后果（原因由对话框与能力清单如实说出来，不占这一行）。
    """
    from . import harness_session as session_mod

    labels = settings_copy.ADVANCED_DIAG_VERIFICATION_LABELS
    index = 2
    try:
        spec = session_mod.verification_default(config, "")
    except Exception:  # noqa: BLE001 - 写坏了就是没有可用判据
        log.info("验证判据读不出来（按没有声明判据显示）", exc_info=True)
        spec = None
    if isinstance(spec, dict):
        mode = str(spec.get("mode") or "command").strip().lower()
        index = _VERIFY_LABELS.get(mode, 1)
    return settings_copy.ADVANCED_DIAG_VERIFICATION.format(label=labels[index])


def rounds_fact(config) -> str:
    """工具轮数上限：**运行时真正会用的**那个数（手改过就照实写出来）。

    出厂 10、硬上限 16 由 `agent_tools.DEFAULT_MAX_ROUNDS` / `MAX_ROUNDS_LIMIT` 决定；
    夹取判据只有一处（`agent_tools._clamp_rounds`），这里只复述它的结果——设置页没有
    任何一个控件能改它（§2.3），所以这一行是"能力没消失"的唯一证据。
    """
    from ..chat import agent_tools

    stored = _get(config, "chat_agent_tool_rounds", agent_tools.DEFAULT_MAX_ROUNDS)
    return settings_copy.ADVANCED_DIAG_ROUNDS.format(N=agent_tools._clamp_rounds(stored))


def extra_dirs_count(config) -> int:
    """配置里追加了几个可读目录（分号 / 换行分隔，与 `agent_tools.fs_roots_from_config`
    的分隔规则同一份）。

    数的是**配置里写了几个**，不是"其中几个目录还在"：这一行要回答的是"有没有配过"
    （§2.4），所以挂掉的路径也算一条——它存在与否由运行时那条 fail-closed 的判据管，
    这里不替它下结论。
    """
    raw = _get(config, "chat_agent_fs_roots", "")
    return len([chunk for chunk in re.split(r"[;\n]", str(raw or "")) if chunk.strip()])


def extra_dirs_fact(config) -> str:
    return settings_copy.ADVANCED_DIAG_EXTRA_DIRS.format(N=extra_dirs_count(config))


def search_source_fact(config) -> str:
    """搜索来源：与「对话偏好」那一行同一个名字表（`settings_sections.search_source_label`）。"""
    from .search_enable import web_search_config
    from .settings_sections import search_source_label

    try:
        engine = (web_search_config(config) if config is not None else {}).get("engine")
    except Exception:  # noqa: BLE001 - 读不出来按出厂引擎说
        log.info("读搜索来源失败（按出厂引擎显示）", exc_info=True)
        engine = None
    return settings_copy.ADVANCED_DIAG_SEARCH_SOURCE.format(label=search_source_label(engine))


def capabilities_fact(config) -> str:
    """允许写文件 / 允许执行命令：两个能力键的**配置原值**（都出厂开）。

    §2.5 #21/#22：两枚开关从用户面移除之后，运行时照旧读这两个键、顶栏权限档位是它们的
    写入者；这一行让"现在到底能不能写/能不能跑"仍然看得见，但**不提供**改的口子。
    """
    write = bool(_get(config, "chat_agent_write_enabled", True))
    execute = bool(_get(config, "chat_agent_exec", True))
    return settings_copy.ADVANCED_DIAG_CAPABILITIES.format(
        write=_toggle_label(write), exec=_toggle_label(execute))


def scoped_facts(config) -> tuple[DiagnosticFact, ...]:
    """诊断组那 7 行（顺序 = 规格 §1.5 的阅读顺序）+ 各自的引擎作用域。"""
    return (
        DiagnosticFact(engine_fact(config), FACT_BOTH),
        DiagnosticFact(approval_fact(config), FACT_BUILTIN),
        DiagnosticFact(verification_fact(config), FACT_BUILTIN),
        DiagnosticFact(rounds_fact(config), FACT_LEGACY),
        DiagnosticFact(extra_dirs_fact(config), FACT_LEGACY),
        DiagnosticFact(search_source_fact(config), FACT_BOTH),
        DiagnosticFact(capabilities_fact(config), FACT_BOTH),
    )


def facts(config) -> tuple[str, ...]:
    """诊断组那 7 行（兼容入口：只要文字、不关心引擎作用域）。"""
    return tuple(item.text for item in scoped_facts(config))


__all__ = [
    "APPROVAL_MODES",
    "DiagnosticFact",
    "FACT_BOTH",
    "FACT_BUILTIN",
    "FACT_LEGACY",
    "approval_fact",
    "capabilities_fact",
    "engine_fact",
    "extra_dirs_count",
    "extra_dirs_fact",
    "facts",
    "rounds_fact",
    "scoped_facts",
    "search_source_fact",
    "uses_builtin_engine",
    "uses_legacy_engine",
    "verification_fact",
]
