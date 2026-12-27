# -*- coding: utf-8 -*-
"""受控执行 v2：能力分级、升档与语义去重指纹（SPEC §1.3 / §1.4 / §2.3.5 / §2.6.5）。

纯逻辑层：零 Qt、零子进程、零网络，也不读配置文件。本模块只做纯函数判定，
供闸门第 5 步（分级）、确认框（升档文案）与第 6 步（候选指纹去重）调用。

三条不可违反的口径（逐条对 spec）：

1. **有效 tier = max(配方 min_tier, 隐式能力推导出的 tier)**（§1.3 第 1 条）。
   隐式能力（运行时读取的配置、可执行扩展点、子进程、网络、工作区外写入）只要
   不能逐项枚举并封住，该配方就必须是 L3——本版没有任何配方能证明「已逐项封住」，
   因此**存在隐式能力即 L3**，运行时不得把它降下来。
2. **L1 写入历史只升不降**（§1.3 第 2 条、§1.4 升档规则）。跨会话写入、无历史、
   历史不完整一律按**不可信**处理（= 当作「工作区内容本回合被改写过」），
   「本会话没写过它」不构成任何信任证据。任何分支都不减少 tier。
3. **指纹只吃语义**（§2.3.5 / §2.6.5）。执行器为本次请求生成的路径（替身目录及其
   子孙、每请求 cwd）在指纹里一律替换为稳定角色占位符；`request_id` 与
   `workspace_gen` 不进指纹（前者只承担一次性授权、后者是时序防护）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from hashlib import sha256
from types import MappingProxyType
from typing import Iterable, Mapping, Sequence

#: 确认框/设置页必须出现的升档文案（§1.3 末句、§4.3-3 ①）。
WORKSPACE_WRITTEN_TEXT = "工作区内容本回合被改写过"
#: 历史不可信时的文案：结论与上面相同，但把「凭什么」说清楚（§1.3 第 2 条）。
WRITE_HISTORY_UNTRUSTED_TEXT = (
    "工作区内容本回合被改写过（写入历史不可信：跨会话/无历史/不完整，按不可信处理）"
)

#: 替身根下的一级目录 → 稳定角色占位符（§2.6.4 的目录布局、§2.3.5 的占位符）。
SANDBOX_ROLE_BY_DIR: Mapping[str, str] = MappingProxyType(
    {
        "home": "home",
        "appdata": "appdata",
        "localappdata": "localappdata",
        "temp": "temp",
        "cwd": "cwd",
    }
)

#: 环境键 → 角色占位符的固定映射（§2.3.5「role 取自该键的固定映射」）。
SANDBOX_ROLE_BY_ENV_KEY: Mapping[str, str] = MappingProxyType(
    {
        "HOME": "home",
        "USERPROFILE": "home",
        "APPDATA": "appdata",
        "LOCALAPPDATA": "localappdata",
        "TEMP": "temp",
        "TMP": "temp",
        "XDG_CONFIG_HOME": "xdg_config",
        "XDG_CACHE_HOME": "xdg_cache",
        "XDG_DATA_HOME": "xdg_data",
        "GIT_CONFIG_GLOBAL": "git_config",
        "GIT_CONFIG_SYSTEM": "git_config",
    }
)


class CapabilityTier(IntEnum):
    """能力分级（§1.4）。数值只用于取严比较，不代表权限包含关系以外的语义。"""

    READ_ONLY = 0
    WORKSPACE_WRITE = 1
    ENUMERABLE_EXEC = 2
    USER_EXEC = 3

    @property
    def label(self) -> str:
        return f"L{int(self)}"


L0 = CapabilityTier.READ_ONLY
L1 = CapabilityTier.WORKSPACE_WRITE
L2 = CapabilityTier.ENUMERABLE_EXEC
L3 = CapabilityTier.USER_EXEC


class ImplicitCapability(StrEnum):
    """配方声明的隐式能力（§1.3 第 1 条、§2.1 各条的「配置来源/隐式代码入口」）。"""

    CONFIG_READS = "config_reads"
    EXEC_EXTENSION_POINTS = "exec_extension_points"
    SUBPROCESS = "subprocess"
    NETWORK = "network"
    OUTSIDE_WORKSPACE_WRITE = "outside_workspace_write"


@dataclass(frozen=True, slots=True)
class TierReason:
    """一条分级依据。`code` 稳定（进摘要与审计），`text` 面向用户。"""

    code: str
    text: str


@dataclass(frozen=True, slots=True)
class TierDecision:
    tier: CapabilityTier
    reasons: tuple[TierReason, ...]

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(reason.code for reason in self.reasons)

    @property
    def escalated(self) -> bool:
        """是否因写入历史被升档（§1.3 的升档规则，含「不可信」分支）。"""
        return any(code in _ESCALATION_CODES for code in self.codes)


_ESCALATION_CODES = frozenset({"workspace_written_this_turn", "write_history_untrusted"})


@dataclass(frozen=True, slots=True)
class WriteHistoryEntry:
    """一次 L1 成功写入的记录（§2.3.6 写工具第 4 步：递增代次 + 记入触及路径集合）。"""

    real_path: str
    workspace_gen: int
    session_id: str
    turn_uid: str


@dataclass(frozen=True, slots=True)
class WriteHistory:
    """本回合可见的 L1 写入历史。

    `complete=False` 表示收集本身不可信（其他写入口写过、别名路径无法登记、
    进程重启后历史丢失……），按 §1.3 第 2 条一律当**不可信**。
    """

    session_id: str
    turn_uid: str
    workspace_gen_at_turn_start: int
    workspace_gen_now: int
    entries: tuple[WriteHistoryEntry, ...] = ()
    complete: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))
        for name in ("workspace_gen_at_turn_start", "workspace_gen_now"):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(f"{name} 必须是 int（strict，不接受 bool/float）")
        if type(self.complete) is not bool:
            raise TypeError("complete 必须是 bool")


def canonical_json(payload: object) -> str:
    """确定性 JSON（键排序、无多余空白、拒绝 NaN）——所有摘要的唯一序列化口径。"""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(payload: object) -> str:
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def normalize_path(path: str | os.PathLike[str]) -> str:
    """`realpath` + `normcase`（§2.2.3 第 9 条 / §2.6.6 的规范化口径）。"""
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    """子路径判定：规范化后按路径分量比较（不做裸字符串 startswith）。"""
    child_norm = normalize_path(child)
    parent_norm = normalize_path(parent)
    if child_norm == parent_norm:
        return True
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:  # 不同盘符 / 混合绝对相对：无从比较
        return False


def paths_overlap(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    """两条路径是否相等或互为祖先（§1.4「该路径或其所在目录」的双向读法）。"""
    return is_within(left, right) or is_within(right, left)


def implicit_capability_tier(capabilities: Iterable[ImplicitCapability]) -> CapabilityTier:
    """隐式能力推导出的 tier（§1.3 第 1 条）：存在即 L3，不存在则 L0。"""
    return L3 if tuple(capabilities) else L0


def decide_effective_tier(
    *,
    min_tier: CapabilityTier,
    implicit_capabilities: Iterable[ImplicitCapability] = (),
    relpath_targets: Iterable[str] = (),
    write_history: WriteHistory | None = None,
) -> TierDecision:
    """§1.3 有效 tier 与 §1.4 升档规则的唯一实现（只升不降）。

    `relpath_targets` 传**已规范化**的工作区真实路径（参数解析后），空集合表示
    该请求没有 relpath 参数。`write_history` 为 `None` 表示拿不到历史 → 不可信。
    """
    tier = CapabilityTier(min_tier)
    reasons: list[TierReason] = [TierReason("recipe_min_tier", f"配方最低分级 {tier.label}")]

    capabilities = tuple(dict.fromkeys(implicit_capabilities))
    implicit_tier = implicit_capability_tier(capabilities)
    if implicit_tier > tier:
        tier = implicit_tier
        names = "、".join(sorted(str(capability) for capability in capabilities))
        reasons.append(
            TierReason(
                "implicit_capability",
                f"配方含无法逐项枚举并封住的隐式能力（{names}），按 L3 处理",
            )
        )

    escalation = _write_escalation(tuple(relpath_targets), write_history)
    if escalation is not None:
        tier = max(tier, L3)
        reasons.append(escalation)

    return TierDecision(tier=tier, reasons=tuple(reasons))


def _write_escalation(
    targets: tuple[str, ...],
    history: WriteHistory | None,
) -> TierReason | None:
    """升档判定（§1.4）。返回 `None` 表示不升档；任何「不知道」都返回升档。"""
    if history is None:
        return TierReason("write_history_untrusted", WRITE_HISTORY_UNTRUSTED_TEXT)
    if not history.complete:
        return TierReason("write_history_untrusted", WRITE_HISTORY_UNTRUSTED_TEXT)
    if any(entry.session_id != history.session_id for entry in history.entries):
        return TierReason("write_history_untrusted", WRITE_HISTORY_UNTRUSTED_TEXT)
    if history.workspace_gen_now != history.workspace_gen_at_turn_start:
        return TierReason("workspace_written_this_turn", WORKSPACE_WRITTEN_TEXT)

    turn_start = history.workspace_gen_at_turn_start
    for entry in history.entries:
        if entry.turn_uid != history.turn_uid:
            continue  # 更早回合的写入不是「本回合被改写过」，也不构成降级依据
        if entry.workspace_gen <= turn_start:
            continue
        if any(paths_overlap(entry.real_path, target) for target in targets):
            return TierReason("workspace_written_this_turn", WORKSPACE_WRITTEN_TEXT)
    return None


def sandbox_placeholder(role: str) -> str:
    return f"<sandbox:{role}>"


def sandbox_role_for_path(path: str | os.PathLike[str], sandbox_root: str | os.PathLike[str]) -> str | None:
    """执行器生成路径 → 稳定角色。不在替身根之下返回 `None`（原样保留）。"""
    if not sandbox_root:
        return None
    if not is_within(path, sandbox_root):
        return None
    relative = os.path.relpath(normalize_path(path), normalize_path(sandbox_root))
    if relative in (".", ""):
        return "root"
    first = relative.replace("\\", "/").split("/")[0]
    return SANDBOX_ROLE_BY_DIR.get(first.lower(), "path")


def substitute_sandbox_path(
    value: str,
    sandbox_root: str | os.PathLike[str],
    *,
    role_hint: str | None = None,
) -> str:
    """把「等于替身根或位于其下」的值替换为角色占位符（§2.3.5 通用规则）。

    不是「展开后校验」式的字符串手术：先做路径规范化与包含判定，只有确认落在
    替身根之下才替换，其余值**原样保留**（`PATH`、`SystemRoot`、`UV_NO_CONFIG`
    等有语义的差异因此必然改变指纹）。
    """
    role = sandbox_role_for_path(value, sandbox_root) if value else None
    if role is None:
        return value
    return sandbox_placeholder(role_hint or role)


def semantic_env_pairs(
    env_map: Mapping[str, str],
    sandbox_root: str | os.PathLike[str],
) -> tuple[tuple[str, str], ...]:
    """`env_semantic`（§2.3.5）：键大写化 + 替身值换占位符 + 稳定排序。"""
    seen: dict[str, str] = {}
    for key, value in env_map.items():
        upper = str(key).upper()
        if upper in seen:
            # §2.6.1：仅大小写不同的两个键属配方声明冲突，加载期硬错误。
            raise ValueError(f"环境键仅大小写不同，属冲突声明：{upper}")
        text = "" if value is None else str(value)
        role = SANDBOX_ROLE_BY_ENV_KEY.get(upper)
        seen[upper] = substitute_sandbox_path(text, sandbox_root, role_hint=role) if role else substitute_sandbox_path(text, sandbox_root)
    return tuple(sorted(seen.items()))


def env_fingerprint(env_map: Mapping[str, str]) -> str:
    """`env_fingerprint`（§2.6.5）：真实值，进 `request_digest`。"""
    pairs = {}
    for key, value in env_map.items():
        upper = str(key).upper()
        if upper in pairs:
            raise ValueError(f"环境键仅大小写不同，属冲突声明：{upper}")
        pairs[upper] = "" if value is None else str(value)
    return digest(tuple(sorted(pairs.items())))


def env_semantic_fingerprint(env_map: Mapping[str, str], sandbox_root: str | os.PathLike[str]) -> str:
    """`env_semantic_fingerprint`（§2.6.5）：角色占位值，进 `fingerprint`。"""
    return digest(semantic_env_pairs(env_map, sandbox_root))


def substitute_argv(operands: Sequence[str], sandbox_root: str | os.PathLike[str]) -> tuple[str, ...]:
    """argv 里的执行器生成路径同样换成占位符（§2.3.5 通用规则）。"""
    return tuple(substitute_sandbox_path(token, sandbox_root) for token in operands)


def dedupe_fingerprint(
    *,
    recipe_id: str,
    recipe_version: int,
    effective_tier: CapabilityTier,
    final_argv: Sequence[str],
    cwd_role: str,
    workspace_real_root: str,
    timeout_s: int,
    output_budget: tuple[int, int, int],
    env_map: Mapping[str, str],
    sandbox_root: str,
    content_digests: Sequence[Sequence[str]] = (),
    dir_identity: str | None = None,
) -> str:
    """语义去重指纹 `fingerprint`（§2.3.5）。

    只吃**语义**：替身目录与每请求 cwd 换成角色占位符、`cwd` 只放 `cwd_role`；
    `request_id` 与 `workspace_gen` 不参与（前者只服务一次性授权，后者是时序防护）。
    """
    payload = {
        "recipe_id": recipe_id,
        "recipe_version": int(recipe_version),
        "effective_tier": int(effective_tier),
        "final_argv": list(substitute_argv(final_argv, sandbox_root)),
        "cwd_role": cwd_role,
        "workspace_real_root": normalize_path(workspace_real_root),
        "content_digests": [list(pair) for pair in content_digests],
        "dir_identity": dir_identity,
        "timeout_s": int(timeout_s),
        "output_budget": {
            "stdout_limit_bytes": int(output_budget[0]),
            "stderr_limit_bytes": int(output_budget[1]),
            "model_body_limit_bytes": int(output_budget[2]),
        },
        "env_semantic_fingerprint": env_semantic_fingerprint(env_map, sandbox_root),
    }
    return digest(payload)
