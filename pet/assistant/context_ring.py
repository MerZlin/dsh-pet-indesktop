# -*- coding: utf-8 -*-
"""上下文占用小圆环（AUTO-MODEL Task D）：**最近一次真实装配**占了多少窗口。

规范：`evidence/45/CONTEXT-RING-OPS55-2026-11-23.md`。这里是它在产品侧的唯一实现：
一个归一化入口（:func:`from_usage_block`）、五态判定、文案、自绘控件与三层披露。

## 三层披露（2026-11 用户裁定，改的就是这里）

* **没有读数就不画环**：`no_data` 整枚 `hide()`——一枚空心的灰环既没有字也没有标签，
  读起来像"加载失败"，它不该在顶栏占一格（`ContextRingButton._apply_visibility`）；
* **悬停只说百分比**（:func:`hover_text`，恒定一行）：以前悬停就摆出整块明细，
  等于把"点开看明细"这件事反着做——现在悬停回答"占了多少"，其余进浮层；
* **点开才是明细**（`ContextRingButton.open_sheet`）：四段事实、口径、"剩余缺报"的脚注
  都在浮层里；口径版本号这类内部标识**不上屏**，只进诊断日志。

## 两笔账（第一性约束）

| | 本模块（圆环） | `conversation_usage`（用量行） |
|---|---|---|
| 回答 | 最近**一次**装配占了多少窗口 | 这个对话**累计**烧了多少 token |
| 分母 | 模型窗口 | 无 |
| 缺数据 | 五态如实说 | 整行收起 |

两者**永不相加、永不互相推算**；圆环文案里不出现「本对话」「缓存」「元」「省」，
用量行文案里不出现「窗口」「装配」。

## 数据从哪儿来

`conversation_usage.snapshot()` 已经把整条会话的投影折成 `[(turn_id, usage), …]`，
组成就藏在那些 `usage.requests[*].contextComposition` 行里（内核 `pet-types` events 契约）。
因此本模块**不新开连接、不发 `usage.query`、不新增定时器**：只读既有事实。

## 缺字段就是未知

* 缺字段 = `None`（没人报），`0` 是一次真实读数。绝不把未知写成 0。
* `used = 系统 + 工具 + 历史 + 动态尾`（**不含**预留输出）；有一段缺报 ⇒ 「至少」。
* `remaining` 只认服务端给的那个数；没给就写「未知」，**不用** `window - used - reserved`
  冒充（那会把"没人报"变成"我算出来的"）。

产品侧**不做任何 token 估算**：估算值也只能来自内核 `estimatorVersion` 的输出。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any, Mapping

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QMenu, QToolTip,
                               QVBoxLayout, QWidget, QWidgetAction)

from . import harness_usage as usage_mod
from . import theme
from .chrome import (
    MUTED_FALLBACKS,
    readable_colour,
    theme_tokens,
    token_colour,
    widget_config,
)

log = logging.getLogger(__name__)

#: 状态机名（规范 §4，机器读）。
STATE_MEASURED = "measured"
STATE_ESTIMATED = "estimated"
STATE_NO_DATA = "no_data"
STATE_WINDOW_PENDING = "window_pending"
STATE_OVERFLOW = "overflow"

#: 角色键：主脑是默认视图的锚，其它角色键就是它的显示名。
ROLE_MAIN = "main"
ROLE_MAIN_LABEL = "主脑"

#: 读不到当前分支时，会话键里那个分支位的占位（**不是通配**：见 `session_key`）。
BRANCH_UNKNOWN = "?"

#: 一个回合里往前找几条请求行（规范 §2.1：回退窗口 ≤ 8 行，找不到就是无数据）。
FALLBACK_ROWS = 8

#: 过载那枚小点的颜色：既有 `WARN`（需要注意，不是故障——`FAIL_*` 只给真失败）。
MARKER_COLOR = theme.WARN

#: 线条令牌（只有这三个；不新增颜色）。
TRACK_COLOR = theme.LINE
TRACK_STRONG_COLOR = theme.LINE_STRONG
ESTIMATED_ARC_COLOR = theme.INK_3
MEASURED_ARC_COLOR = theme.WATER

#: L1/L2 共用的那句抬头（P2 #8）：说的是"这次请求的上下文"，不是实现里的"装配"。
HEAD_LABEL = "本次请求的上下文"
#: 剩余缺报时明细面板末行的脚注：说清"这是上游没报"，不是我们自己懒得算。
REMAINING_FOOTNOTE = "剩余用量暂不可知；服务未提供这一项"
FACT_LABELS = {"历史": "历史对话", "动态尾": "当前消息", "预留输出": "为本轮生成预留"}

#: 口径行（明细面板「已用」那一行右端）：**总量**的测量性质。
BASIS_MEASURED = "总量实测"
BASIS_WINDOW_UNKNOWN = "窗口未知"
#: 拆分（四段事实）的测量性质：内核今天**没有**分项实测来源，所以有回执时它仍是估算。
SPLIT_ESTIMATED = "分项估算"
SPLIT_MEASURED = "分项实测"
#: 工具表那一格的口径（内核 `toolSchemaBasis`）：真随请求发出去 / 只是装配计费。
BASIS_ATTACHED = "attached"
BASIS_ASSEMBLY_CHARGE = "assembly_charge"
#: 工具段是"计费"时的说法（L1 跟在数字后面，L2 跟在分项脚注后面）。
TOOL_CHARGE_MARK = "计入"
#: 只陈述"这一格按整份计入"这一个事实。原句后面那半句「（不是真随请求发出的部分）」是
#: 定义式否定：用户既看不到另一半事实，也推不出该怎么用；删掉不损失信息（用户裁定）。
TOOL_CHARGE_NOTE = "工具说明按完整内容计入"
#: 悬停那一行的尾句：明细在点击之后（悬停只回答"占了多少"，不摆事实表）。
HOVER_HINT = "点开看明细"


# ---------------------------------------------------------------- 归一化（唯一入口）
def _int(value: Any) -> int | None:
    """契约里的 token 数都是非负整数；别的东西（bool/字符串/浮点）一律当没报。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    return None


_WINDOW_KEYS = ("windowTokens", "window", "window_tokens")
_SYSTEM_KEYS = ("systemPromptTokens", "system", "systemPrompt")
_TOOLS_KEYS = ("toolSchemaTokens", "tools", "tool")
#: 内核主键（并账对：主键 + 配偶段）与计划别名（自成一段）分开列：
#: 只有主键在场时，配偶段缺报才让这一格变成"下界"（见 `_segment`）。
_HISTORY_KERNEL = ("prefixTokens",)
_HISTORY_ALIAS = ("history", "historyTokens", "prefix")
_TAIL_KERNEL = ("dynamicTailTokens",)
_TAIL_ALIAS = ("tail", "dynamicTail")
_RESERVED_KEYS = ("reservedOutputTokens", "reserved", "reservedOutput")
_REMAINING_KEYS = ("remainingTokens", "remaining")
_OVERHEAD_KEYS = ("protocolOverheadTokens", "protocolOverhead")
_EXTRA_KEYS = ("extraTokens", "extra")
_VERSION_KEYS = ("estimatorVersion", "estimator_version")
_TOOL_BASIS_KEYS = ("toolSchemaBasis", "tool_basis")


def _first(block: Mapping[str, Any], keys) -> int | None:
    for key in keys:
        if key in block:
            return _int(block.get(key))
    return None


def _read(block: Mapping[str, Any], keys) -> tuple[bool, int | None]:
    """→ ``(这个键在不在, 值)``；键在但值不是有效非负整数时是 ``(True, None)``。"""
    for key in keys:
        if key in block:
            return True, _int(block.get(key))
    return False, None


def _segment(block: Mapping[str, Any], kernel_keys, alias_keys,
             partner_keys) -> tuple[int | None, bool]:
    """两段并进同一格 → ``(值, 是不是"下界")``。

    产品显示的是四段，内核报的是六项，多出来的两段（每条消息的信封、装配器没量到的
    补收）并进相邻格。并账之后那个数还是不是完整的，取决于**配偶段有没有一起报**：

    * 内核主键在（`prefixTokens` / `dynamicTailTokens`）⇒ 配偶段（`protocolOverheadTokens`
      / `extraTokens`）必须也报出有效值，否则这一格只是"已读到的部分"（下界）——
      把缺报当 0 会把下界伪装成完整值（Astra P1-1）；
    * 只给了别名（`history` / `tail`）⇒ 那个别名按定义就是整段，没有"信封"这一维，
      计划形状（规范 §2.2）因此不会被错标成下界；
    * 配偶段在、主键不在 ⇒ 只有配偶那一段，同样是下界；
    * 谁都没有 ⇒ ``None``（这一格未知）。
    """
    kernel_present, kernel_value = _read(block, kernel_keys)
    partner_present, partner_value = _read(block, partner_keys)
    if kernel_present:
        values = [value for value in (kernel_value, partner_value) if value is not None]
        complete = kernel_value is not None and partner_present and partner_value is not None
        return (sum(values) if values else None), not complete
    alias_present, alias_value = _read(block, alias_keys)
    if alias_present:
        values = [value for value in (alias_value, partner_value) if value is not None]
        # 别名自己就是整段：它在且值有效即完整；它坏掉只剩配偶段时是下界。
        return (sum(values) if values else None), alias_value is None
    if partner_present:
        return partner_value, True
    return None, False


def _measured_input(block: Mapping[str, Any]) -> tuple[bool, int | None]:
    """→ ``(行内是否给了实测位, 实测输入 token)``；``null`` 是"没报"，不是 0。"""
    if "measured" not in block:
        return False, None
    measured = block.get("measured")
    if not isinstance(measured, Mapping):
        return True, None
    return True, _int(measured.get("inputTokens"))


@dataclass(frozen=True)
class ContextComposition:
    """一次请求的装配快照（产品侧唯一真值；字段全是"没人报 = None"）。

    * ``window`` 是**分母**（内核在溢出恢复收窄窗口之后给的就是收窄后的那个）；
    * ``system`` / ``tools`` / ``history`` / ``tail`` 是分子的四段；
    * ``reserved`` 是给答案留的房间，**不算**已用；
    * ``remaining`` 只有服务端给了才算（内核今天不给，于是「未知」+ 脚注）；
    * ``estimated`` 为真表示这份拆项还没有被供应商回执确认过（``estimator_version``
      进详情的口径行，空则不写版本）；
    * :attr:`role` 是这份装配**属于谁**：主脑是 :data:`ROLE_MAIN`（``"main"``；旧数据可能
      是空串，两者等价），鱼群角色是它的显示名（Astra P1-3：下游按组成对象做详情/审计时
      不必再从外层元组反推）；
    * :attr:`partial_parts` 是**内部**的下界标记：并账段（历史/动态尾）缺了配偶段时，
      那一格只是"已读到的部分"（不参与任何显示，只让 :meth:`used_partial` 说实话）；
    * :attr:`measured` 是供应商**回执**里的输入 token（`measured.inputTokens`）。有它时
      "已用"就取它——内核契约原话是"读到回执的一方必须用回执，把拆分当假设"
      （`contracts/events` 的 `contextComposition`）。真机联调实测：估算 11,291、回执
      140,072 对着 131,072 的窗口，取估算就会把一次真实超窗画成"还没满"。
    """

    window: int | None = None
    system: int | None = None
    tools: int | None = None
    history: int | None = None
    tail: int | None = None
    reserved: int | None = None
    remaining: int | None = None
    estimated: bool = False
    estimator_version: str = ""
    request_kind: str = ""
    role: str = ""
    partial_parts: frozenset[str] = frozenset()
    measured: int | None = None
    #: 工具表的口径：``attached``（真随请求发出）/ ``assembly_charge``（只是装配计费）/
    #: ``""``（内核没说，别猜）。产品只据它给"工具"那一格加一句口径，不改数字。
    tool_basis: str = ""

    def parts(self) -> tuple[int | None, ...]:
        return (self.system, self.tools, self.history, self.tail)

    def used(self) -> int | None:
        """已用：**有回执就用回执**，没有才用四段之和（都不含预留输出）。

        一段都没报且没有回执 ⇒ ``None``（没有数可画）。
        """
        if self.measured is not None:
            return self.measured
        known = [value for value in self.parts() if value is not None]
        return sum(known) if known else None

    def used_partial(self) -> bool:
        """这个数是**下界**吗（视觉上宁可偏少，不许偏多）。

        有回执时不是下界（那是精确读数；缺报只影响那一格事实行）。没有回执时两种来源
        都算下界：四段里有整段没报（``None``），或者某一段是并账段却缺了配偶段
        （``partial_parts`` 非空）——后者不能因为"主项还在"就当完整值。
        """
        if self.measured is not None:
            return False
        if self.used() is None:
            return False
        return any(value is None for value in self.parts()) or bool(self.partial_parts)


def from_usage_block(block, *, role: str = "", request_kind: str = "") -> ContextComposition | None:
    """内核 `contextComposition` 块 → :class:`ContextComposition`；没有组成就是 ``None``。

    **字段名映射只写在这一个函数里**（规范 §2.2）。接受内核真实字段名
    （`windowTokens` / `systemPromptTokens` / `toolSchemaTokens` / `prefixTokens` /
    `dynamicTailTokens` / `reservedOutputTokens` / `protocolOverheadTokens` /
    `extraTokens` / `measured` / `estimatorVersion`）与计划里的那组别名
    （`window` / `system` / `tools` / `history` / `tail` / `reserved` / `remaining`）。
    上游若改名，只改这里的键表，别处一行不动。

    两段"不属于系统/工具/稳定前缀正文"的已报数并进相邻格，**不丢**：
    每条消息的 4 token 信封（`protocolOverheadTokens`）并进「历史」（它是稳定头那一侧的
    信封），装配器没量到但确实发出去的图片/提示（`extraTokens`）并进「动态尾」
    （它随请求重发）。这样「已用」仍然等于内核声明的 `estimatedInputTokens`。
    并账的**完整性**由 `_segment()` 判：配偶段缺报时那一格只是下界（见 `partial_parts`）。
    """
    if not isinstance(block, Mapping):
        return None
    window = _first(block, _WINDOW_KEYS)
    system = _first(block, _SYSTEM_KEYS)
    tools = _first(block, _TOOLS_KEYS)
    history, history_partial = _segment(block, _HISTORY_KERNEL, _HISTORY_ALIAS, _OVERHEAD_KEYS)
    tail, tail_partial = _segment(block, _TAIL_KERNEL, _TAIL_ALIAS, _EXTRA_KEYS)
    reserved = _first(block, _RESERVED_KEYS)
    remaining = _first(block, _REMAINING_KEYS)
    if all(value is None for value in (window, system, tools, history, tail, reserved)):
        return None
    has_measured, measured_tokens = _measured_input(block)
    version = ""
    for key in _VERSION_KEYS:
        if isinstance(block.get(key), str) and block[key].strip():
            version = block[key].strip()
            break
    estimated_flag = block.get("estimated")
    if has_measured:
        estimated = measured_tokens is None
    elif isinstance(estimated_flag, bool):
        estimated = estimated_flag
    else:
        estimated = bool(version)
    kind = str(block.get("requestKind") or request_kind or "")
    tool_basis = ""
    for key in _TOOL_BASIS_KEYS:
        if isinstance(block.get(key), str) and block[key].strip():
            tool_basis = block[key].strip()
            break
    partial_parts = frozenset(
        name for name, flag in (("history", history_partial), ("tail", tail_partial)) if flag)
    return ContextComposition(
        window=window, system=system, tools=tools, history=history, tail=tail,
        reserved=reserved, remaining=remaining, estimated=estimated,
        estimator_version=version, request_kind=kind, role=str(role or ""),
        partial_parts=partial_parts, measured=measured_tokens, tool_basis=tool_basis)


def _request_rows(usage) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(usage, Mapping):
        return ()
    rows = usage.get("requests")
    if not isinstance(rows, (list, tuple)):
        return ()
    return tuple(row for row in rows if isinstance(row, Mapping))


def composition_in(usage, *, role: str = "") -> ContextComposition | None:
    """一个回合的 usage 块 → 它**最后一次**带组成的请求行的组成。"""
    rows = _request_rows(usage)[-FALLBACK_ROWS:]
    for row in reversed(rows):
        composition = from_usage_block(row.get("contextComposition"),
                                       role=role,
                                       request_kind=str(row.get("requestKind") or ""))
        if composition is not None:
            return composition
    return None


def latest_assembly(turns, *, role: str = "") -> ContextComposition | None:
    """`[(turn_id, usage), …]` → 最近一次真实装配（从最新回合往前找第一条带组成的行）。"""
    for _turn_id, usage in reversed(tuple(turns or ())):
        composition = composition_in(usage, role=role)
        if composition is not None:
            return composition
    return None


# ---------------------------------------------------------------- 五态判定
def ring_state(composition: ContextComposition | None) -> str:
    """→ 状态机名（规范 §4 的五态；``no_data`` 是"没有任何读数"，不是 0%）。"""
    if composition is None:
        return STATE_NO_DATA
    used = composition.used()
    if used is None:
        return STATE_NO_DATA
    if not composition.window:
        return STATE_WINDOW_PENDING
    if used > composition.window:
        return STATE_OVERFLOW
    return STATE_ESTIMATED if composition.estimated else STATE_MEASURED


def arc_fraction(composition: ContextComposition | None) -> float | None:
    """弧长比例；过载恒为 ``1.0``（环装不下，数字照实说 >100%）。"""
    state = ring_state(composition)
    if state in (STATE_NO_DATA, STATE_WINDOW_PENDING):
        return None
    used = composition.used()
    if state == STATE_OVERFLOW:
        return 1.0
    return used / composition.window


def arc_color(composition: ContextComposition | None) -> str:
    """弧色：实测 `WATER` / 估算 `INK_3`（靠线型区分，不只靠颜色）/ 其余不画弧。"""
    state = ring_state(composition)
    if state == STATE_ESTIMATED:
        return ESTIMATED_ARC_COLOR
    if state in (STATE_MEASURED, STATE_OVERFLOW):
        return MEASURED_ARC_COLOR
    return ""


def arc_dashed(composition: ContextComposition | None) -> bool:
    """弧**恒为实线**（视觉复核：9.6% 的短弧上虚线看不出虚线，只让人以为是断线）。

    估算那一档改由「虚线**轨道** + 灰色实弧」表达：线型差异落在整圈轨道上，短弧不再
    承担它承担不了的区分度。
    """
    return False


def track_color(composition: ContextComposition | None) -> str:
    """轨道：窗口未知时用更实一档的 `LINE_STRONG`（画不出比例也要留下"有个环"）。"""
    return TRACK_STRONG_COLOR if ring_state(composition) == STATE_WINDOW_PENDING else TRACK_COLOR


def track_dashed(composition: ContextComposition | None) -> bool:
    """轨道虚线：估算（"没到实测"）与窗口待补全（"画不出比例"）两档共用同一份节奏。"""
    return ring_state(composition) in (STATE_ESTIMATED, STATE_WINDOW_PENDING)


def overflow_marker(composition: ContextComposition | None) -> bool:
    """过载：12 点环径上那一枚 `WARN` 记号（不是红色，红色只给真失败）。"""
    return ring_state(composition) == STATE_OVERFLOW


def ring_center() -> tuple[float, float]:
    """圆心（控件盒内坐标）：贴右、垂直居中。"""
    return _ring_center()


def arc_radius() -> float:
    """弧/轨道的路径半径（外径减半个笔画）。"""
    return _arc_radius()


def marker_center(composition: ContextComposition | None) -> tuple[float, float] | None:
    """过载记号的位置：**骑在** 12 点的环径上（不是环外飘着的一粒尘）。"""
    if not overflow_marker(composition):
        return None
    center_x, center_y = _ring_center()
    return (center_x, center_y - _arc_radius())


# ---------------------------------------------------------------- 文案（§4.1 逐字）
def thousands_text(value: int) -> str:
    """千分位写法——**只给内部账、证据与断言**；屏上任何位置一律走 `compact_text`。"""
    return usage_mod.thousands(value)


def compact_text(value) -> str:
    """屏上 token 数字的**唯一一把尺**（`514k` / `1M`，见 `usage_mod.compact_tokens`）。"""
    return usage_mod.compact_tokens(value)


def percent_text(ratio: float | None) -> str:
    return usage_mod.percent_text(ratio)


def total_is_measured(composition: ContextComposition | None) -> bool:
    """「已用」那个数是不是供应商**回执**（`measured.inputTokens`）。"""
    return composition is not None and composition.measured is not None


def split_is_estimated(composition: ContextComposition | None) -> bool:
    """四段拆分是不是**估算**。

    内核今天是"总量有回执、分项只有估算"：`contextComposition` 没有分项实测字段。
    所以有回执时，拆分必须被说成估算（不能说成实测）。哪天内核给出分项回执（例如
    `measured.parts`/每段 measured），**只改这一个函数**——它返回 False 时界面把
    「分项估算」换成「分项实测」，不编口径版本。
    """
    return True


def role_label(role_key: str = ROLE_MAIN) -> str:
    """角色键 → 文案里的名字（``main`` 是「主脑」，其余键就是它的显示名）。"""
    if not role_key or role_key == ROLE_MAIN:
        return ROLE_MAIN_LABEL
    return str(role_key)


def _is_main(role_key: str) -> bool:
    return not role_key or role_key == ROLE_MAIN


def hover_text(composition: ContextComposition | None,
               role_key: str = ROLE_MAIN) -> str:
    """悬停那一行（L1）：**只说百分比**，明细留给点击。

    用户 2026-11 裁定：以前悬停就把整块事实表摆出来（六行），"点开看明细"反而成了多余的
    那一步；现在悬停只回答"占了多少"——估算带「约」、过载照实说超过窗口，后面缀一句
    "点开看明细"（悬停变短之后，明细去哪儿得有人告诉用户）。窗口未知时算不出比例，
    就只说已用（不摆 0%、不猜一个分母）。

    ``no_data`` 返回空串：那一档整枚环是收起的（见
    `ContextRingButton._apply_visibility`），悬停没有对象，也就不该有提示。
    """
    state = ring_state(composition)
    if state == STATE_NO_DATA:
        return ""
    if composition.window and composition.used() is not None:
        share = percent_text(composition.used() / composition.window)
        if state == STATE_ESTIMATED:
            share = f"约 {share}"
        if state == STATE_OVERFLOW:
            share = f"{share}（超过窗口）"
    else:
        # 「已用 12k（还算不出比例）」沿用既有说法，不为这一格另造一句。
        share = usage_mod.assembly_used_text(
            composition.used(), None, estimated=composition.estimated,
            partial=composition.used_partial())
    name = "" if _is_main(role_key) else f"{role_label(role_key)} · "
    return f"{HEAD_LABEL} · {name}{share} · {HOVER_HINT}"


def _visible_fact_line(line: str) -> str:
    for internal, visible in FACT_LABELS.items():
        line = line.replace(internal, visible)
    return line


def tooltip_lines(composition: ContextComposition | None,
                  role_key: str = ROLE_MAIN) -> tuple[str, ...]:
    """**明细**那几行（浮层内容 / 读屏描述；屏上不直接摆这一整块）。

    悬停那一行是 :func:`hover_text`；这里不再兼任悬停（用户裁定：悬停只说百分比）。
    仍然≤6 行、不出现「?」与金额，选中的角色没有读数时**仍然点名那个角色**
    （不静默退回主脑）。
    """
    state = ring_state(composition)
    name = role_label(role_key)
    main = _is_main(role_key)
    if state == STATE_NO_DATA:
        head = (f"{HEAD_LABEL} · 还没有读数" if main
                else f"{HEAD_LABEL} · {name} · 还没有读数")
        subject = "这个会话" if main else "这个角色"
        # 归因要**只写推得出来的那一句**：`no_data` 有两种成因——真的还没跑过请求，
        # 或者跑过但这一拍读不到（投影没到手、连接刚断）。原文案一律说"还没有跑过真实
        # 请求"，而同屏角色行对同一个 `None` 写的是「读不到」，两句互相打脸（二轮复审）。
        # 所以这里说清"没有装配读数"，把"为什么没有"交给下一条已知事实去说。
        return (head, f"{subject}没有可用的装配读数", "下一次提问之后这里会显示占用")
    if state == STATE_WINDOW_PENDING:
        head = f"{HEAD_LABEL} · {name} · {basis_text(composition)}"
        used = usage_mod.assembly_used_text(composition.used(), None, estimated=composition.estimated,
                                            partial=composition.used_partial())
        return (head, used,
                "窗口大小没读到：补齐一次之后这里会显示比例")
    receipt = total_is_measured(composition)
    split_estimated = split_is_estimated(composition)
    suffix = " · 估算" if state == STATE_ESTIMATED else (" · 总量实测" if receipt else "")
    head = f"{HEAD_LABEL} · {name}{suffix}"
    used_line = usage_mod.assembly_used_text(
        composition.used(), composition.window,
        estimated=state == STATE_ESTIMATED, partial=composition.used_partial())
    facts = [(FACT_LABELS.get(label, label), value)
             for label, value in composition_facts(composition)]
    lines = [head, used_line]
    if state == STATE_OVERFLOW:
        lines.append("超过窗口：按实情显示，不做截断")
    first_facts = (f"{facts[0][0]} {facts[0][1]} · "
                   f"{facts[1][0]} {tool_fact_text(composition, facts[1][1])}")
    if receipt and split_estimated and state == STATE_OVERFLOW:
        # 过载那一档没有第 6 行可以放脚注：把"分项估算"标在事实块**开头**（明细里
        # 每行都要 ≤420px，脚注不硬塞；口径版本由诊断日志负责，不上屏）。
        first_facts = f"{SPLIT_ESTIMATED} · {first_facts}"
    lines.append(first_facts)
    lines.append(f"{facts[2][0]} {facts[2][1]} · {facts[3][0]} {facts[3][1]}")
    lines.append(f"{facts[4][0]} {facts[4][1]} · {facts[5][0]} {facts[5][1]}")
    if state == STATE_ESTIMATED:
        # 只说性质（估算 / 还没发出去的输入不算）；口径版本号是内部标识，不上屏
        # （用户 2026-11 裁定，只进诊断日志）。
        lines.append("估算 · 还没发出去的输入不算")
    elif state == STATE_MEASURED:
        # 总量是回执、拆分是估算：这一行说清**拆分**的性质。
        lines.append(SPLIT_ESTIMATED if split_estimated else SPLIT_MEASURED)
    return tuple(lines)


def exact_values_text(composition: ContextComposition | None) -> str:
    """**已废弃**：屏上不再出现完整整数（2026-11-23 用户二次纠正）。

    保留这个空实现只为不让外部调用方炸；真实整数请到原始证据里看（`usage.query` 的
    返回值 / 审计文件），界面一律用 `compact_text`。
    """
    return ""


def composition_facts(composition: ContextComposition) -> list[tuple[str, str]]:
    """组成六格（标签, 数值）——「未报」/「未知」都是词，不是 0。"""
    return usage_mod.composition_facts(
        system=composition.system, tools=composition.tools, history=composition.history,
        tail=composition.tail, reserved=composition.reserved,
        remaining=composition.remaining)


def accessible_name(composition: ContextComposition | None,
                    role_key: str = ROLE_MAIN) -> str:
    """读屏名称：随状态变化（规范 §7）。无数据与窗口未知那两档**不带百分号**。"""
    state = ring_state(composition)
    name = role_label(role_key)
    prefix = "上下文占用" if _is_main(role_key) else f"上下文占用 · {name}"
    if state == STATE_NO_DATA:
        return f"{prefix}：还没有读数"
    used = composition.used()
    number = ("至少 " if composition.used_partial() else "") + compact_text(used)
    if state == STATE_WINDOW_PENDING:
        return f"{prefix}：窗口未知，已用 {number}"
    share = percent_text(used / composition.window)
    if state == STATE_ESTIMATED:
        share = f"约 {share}"
    basis = "" if state == STATE_ESTIMATED else (
        " · 总量实测" if total_is_measured(composition) else "")
    return (f"{prefix} {share}"
            f"（已用 {number} / {compact_text(composition.window)}{basis}）")


def basis_text(composition: ContextComposition | None) -> str:
    """明细面板「已用」那一行右端的口径：实测 / 估算 / 窗口未知（说不清就不写）。

    这里**不写口径版本号**：`pet-context-bytes4-v1` 这类标识是产品内部的，
    用户读到它既不能判断这个数可信与否，也不能做任何动作（用户 2026-11 裁定，只进诊断日志）。
    """
    state = ring_state(composition)
    if state == STATE_WINDOW_PENDING:
        return f"估算·{BASIS_WINDOW_UNKNOWN}" if composition.estimated else BASIS_WINDOW_UNKNOWN
    if state != STATE_NO_DATA and composition.estimated:
        return "估算"
    if state == STATE_MEASURED:
        return BASIS_MEASURED if total_is_measured(composition) else ""
    if state == STATE_OVERFLOW:
        return BASIS_MEASURED if total_is_measured(composition) else ""
    return ""


def tool_is_charge(composition: ContextComposition | None) -> bool:
    """工具表这一格是**装配计费**（不是真随请求发出去）吗。"""
    return composition is not None and composition.tool_basis == BASIS_ASSEMBLY_CHARGE


def tool_fact_text(composition: ContextComposition, value: str) -> str:
    """工具那一格的显示值：计费口径时补一句「（计费）」，数字本身不动。"""
    return f"{value}（{TOOL_CHARGE_MARK}）" if tool_is_charge(composition) else value


def split_note_text(composition: ContextComposition | None) -> str:
    """明细面板里事实块上方的**一行**脚注：``分项估算``（工具按整份计入时再补半句）。

    只在"总量有回执、拆分是估算"时出现（其余情况整块本身就是估算/实测，不必再说一遍）。
    **口径版本号不在这里**：`pet-context-bytes4-v1` 是内部标识，写在屏上只会变成噪声
    （用户 2026-11 裁定）；它仍随组成对象带着，需要核对的人看诊断日志
    （`ContextRingButton._note_estimator_version`）。
    """
    if composition is None or not total_is_measured(composition):
        return ""
    if not split_is_estimated(composition):
        return SPLIT_MEASURED
    if tool_is_charge(composition):
        return f"{SPLIT_ESTIMATED} · {TOOL_CHARGE_NOTE}"
    return SPLIT_ESTIMATED


def title_text(composition: ContextComposition | None, role_key: str = ROLE_MAIN) -> str:
    """明细面板标题行：``最近一次装配``（角色不是主脑时点名角色）。"""
    return HEAD_LABEL if _is_main(role_key) else f"{HEAD_LABEL} · {role_label(role_key)}"


def sheet_head(composition: ContextComposition | None,
               role_key: str = ROLE_MAIN) -> tuple[str, str, str, str]:
    """明细面板的头两行 → ``(标题, 右端百分比, 已用行, 口径)``。

    百分比**只**在标题行说一次；「已用」那一行只报已用/窗口（视觉复核第 3 项：
    同一格重复两遍百分比是噪声）。
    """
    state = ring_state(composition)
    percent = ""
    used = ""
    if state != STATE_NO_DATA:
        used = usage_mod.assembly_used_text(
            composition.used(), composition.window, with_percent=False,
            estimated=composition.estimated, partial=composition.used_partial())
        if composition.window and composition.used() is not None:
            percent = percent_text(composition.used() / composition.window)
        if composition.estimated:
            percent = f"约 {percent}" if percent else ""
    return title_text(composition, role_key), percent, used, basis_text(composition)


def sheet_footnote(composition: ContextComposition | None) -> str:
    """剩余缺报时的脚注（逐字）；有剩余就不写。"""
    if composition is None or ring_state(composition) == STATE_NO_DATA:
        return ""
    return "" if composition.remaining is not None else REMAINING_FOOTNOTE


def sheet_text(composition: ContextComposition | None,
               role_key: str = ROLE_MAIN) -> str:
    """明细面板的**文字**（渲染器与用例读它；控件按同一份内容摆）。"""
    lines = list(tooltip_lines(composition, role_key))
    if ring_state(composition) == STATE_OVERFLOW and composition.estimated:
        lines[0] += " · 估算"
    footnote = sheet_footnote(composition)
    if footnote:
        lines.append(footnote)
    return "\n".join(lines)


def role_text(label: str, composition: ContextComposition | None, *, has_totals: bool,
              main: bool = False) -> str:
    """角色那一行：有组成 ⇒ ``已用 / 窗口``；只有累计 ⇒ 没有装配读数；读不到 ⇒ 读不到。"""
    if composition is not None:
        state = ring_state(composition)
        if state != STATE_NO_DATA:
            used = composition.used()
            number = ("至少 " if composition.used_partial() else "") + compact_text(used)
            prefix = '约' if composition.estimated else '已用'
            if composition.window:
                return f"{label} · {prefix} {number} / {compact_text(composition.window)}"
            return f"{label} · {prefix} {number} · 窗口未知"
    return f"{label} · {'没有装配读数' if has_totals else '读不到'}"


# ---------------------------------------------------------------- 画：一个自绘小圆环
#: 控件盒：与顶栏三枚药丸同高、同带（`theme.BADGE_HEIGHT`），但**不是第四枚药丸**。
RING_BOX = theme.BADGE_HEIGHT
#: 圆的外径（含 2px 笔画），只画弧、不填面。
RING_DIAMETER = 16
#: 笔画宽度（圆头端点）。
RING_STROKE = 2.0
#: 圆外缘到控件盒右缘的内缩：与模型药丸之间因此是「行内 10px 间距 + 4px 内缩」。
RING_RIGHT_INSET = 4
#: 虚线节奏（估算与"窗口待补全"共用同一份节奏，靠颜色/轨道区分语义）。
RING_DASH = (3.0, 2.0)
#: 过载记号的半径（直径 3px，视觉复核定的：环上要看得见，环外 1px 那粒看不见）。
MARKER_RADIUS = 1.5
#: 焦点描边（28×28 盒内 1px，与三枚药丸同一套 focus 语法）。
FOCUS_WIDTH = 1.0

#: 明细面板（规范 §5.1）：宽 268、内距 12、行高 20 / 标题行 22。
SHEET_WIDTH = 268
SHEET_PAD = 12
SHEET_ROW = 20
SHEET_TITLE_ROW = 22
SHEET_RULE = 1
#: 浮层与环底边的间距。
SHEET_GAP = 6
#: 浮层离面板内容轴的最小/最大留白（规范 §5.1 的水平夹取范围）。
SHEET_AXIS = 24
#: QMenu 自己的 4px 内距（QSS `padding: 4px`），内容块据此让出边框。
SHEET_MENU_PAD = 4
#: 右列（百分比 / 口径 / 事实数值）的定宽：共一条右缘，写成什么都对齐。
SHEET_VALUE_COLUMN = 72
#: 「鱼群」段标题（只有真的派过角色才出现）。
ROLES_CAPTION = "鱼群"


def _arc_radius() -> float:
    """弧的路径半径：外径减去半条笔画（描边向两侧各长半条）。"""
    return (RING_DIAMETER - RING_STROKE) / 2.0


def _ring_center() -> tuple[float, float]:
    """圆心（盒内坐标）：贴右、垂直居中。"""
    return (RING_BOX - RING_RIGHT_INSET - RING_DIAMETER / 2.0, RING_BOX / 2.0)


def _named(composition: ContextComposition | None,
          role: str) -> ContextComposition | None:
    """把角色写进组成（`role` 为空时才补，别处已有的值不覆盖）。

    外层标签是唯一真源；组成自己是下游（详情/审计/联调）读的那一份，所以两者必须一致
    （Astra P1-3）。`replace` 只改这一个字段，其余字段与 `partial_parts` 原样带走。
    """
    if composition is None or not role or composition.role:
        return composition
    return replace(composition, role=role)


def _roles_from_view(view) -> tuple[tuple[str, str, ContextComposition | None], ...]:
    """会话视图 → ``[(角色键, 显示名, 组成), …]``（主脑永远排第一）。"""
    rows: list[tuple[str, str, ContextComposition | None]] = [
        (ROLE_MAIN, ROLE_MAIN_LABEL,
         _named(getattr(view, "latest_assembly", None), ROLE_MAIN))]
    for entry in getattr(view, "role_assemblies", ()) or ():
        try:
            label, composition = entry
        except (TypeError, ValueError):
            continue
        label = str(label or "").strip()
        if not label:
            continue
        rows.append((label, label, _named(composition, label)))
    return tuple(rows)


def _panel_session(panel) -> str:
    getter = getattr(panel, "_current_session_id", None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "")
    except Exception:  # noqa: BLE001 - 身份读不出来只影响"是否算换会话"
        return ""


def _engine_session(panel) -> str:
    lane = getattr(panel, "_harness_lane", None)
    getter = getattr(lane, "harness_session_id", None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "")
    except Exception:  # noqa: BLE001 - 同上
        return ""


def current_branch(panel) -> str | None:
    """这条会话**现在**的分支；读不到返回 ``None``（未知）。

    真源与 `assistant.identity()` 同一条：`message_recall.current_branch(config, session)`
    （撤回成功后写进登记表的那个分支）。**自己不另立分支判据**，也不缓存。
    没有引擎会话时"没有分支可言"，返回空串（那是已知的空，不是读不到）。
    """
    engine = _engine_session(panel)
    if not engine:
        return ""
    try:
        from . import message_recall

        return str(message_recall.current_branch(getattr(panel, "config", None), engine) or "")
    except Exception:  # noqa: BLE001 - 读不到分支：保守回主脑（见 `sync`）
        log.info("圆环读不到当前分支", exc_info=True)
        return None


def session_key(panel) -> str:
    """这条会话的身份：面板会话 id + 引擎会话 id + **当前分支**。

    分支必须进键：同一 (session) 撤回后会写到**新分支**，那是另一份装配（Astra P1-2）。
    读不到分支时用 :data:`BRANCH_UNKNOWN` 占位，并让 `sync()` 把这一拍当作"不连续"。
    """
    branch = current_branch(panel)
    return "|".join((_panel_session(panel), _engine_session(panel),
                     BRANCH_UNKNOWN if branch is None else branch))


class ContextRingButton(QWidget):
    """顶栏模型药丸紧左的那枚 28×28 小圆环（QPainter 自绘，零动效）。

    L0 只有环（没有文字、没有数字），**没有读数时整枚收起**（不摆空圈）；悬停给一行
    百分比（L1，`hover_text`）；点开是一张 `QMenu`（L2，一次性浮层，不进布局）。读屏拿
    `accessibleName`（随状态变化）与 `accessibleDescription`（= `detail_text()` 全文）。
    对外读数据的口子都是**语义**而不是像素（与 `status_glyph.color()` 同一先例），
    用例因此不必截图判色。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistantContextRing")
        self.setFixedSize(RING_BOX, RING_BOX)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._composition: ContextComposition | None = None
        self._role_key = ROLE_MAIN
        self._view = None
        self._roles: tuple[tuple[str, str, ContextComposition | None], ...] = (
            (ROLE_MAIN, ROLE_MAIN_LABEL, None),)
        self._totals_labels: frozenset[str] = frozenset()
        self._session_key = ""
        self._hover = False
        self._sheet = None
        self._role_menu_actions: list = []
        self._logged_estimator_version = ""
        self._refresh_readings()

    # ---- 读（用例与读屏读这些，不读像素） --------------------------------
    def state(self) -> str:
        return ring_state(self._composition)

    def fraction(self) -> float | None:
        return arc_fraction(self._composition)

    def used(self) -> int | None:
        return None if self._composition is None else self._composition.used()

    def window(self) -> int | None:
        return None if self._composition is None else self._composition.window

    def used_partial(self) -> bool:
        return bool(self._composition is not None and self._composition.used_partial())

    def _tokens(self) -> dict[str, str]:
        return theme_tokens(widget_config(self))

    def arc_color(self) -> str:
        """当前弧色（按生效令牌；悬停/聚焦时加深一档：`PRIMARY` → `PRIMARY_DEEP`）。"""
        state = ring_state(self._composition)
        if state not in (STATE_MEASURED, STATE_OVERFLOW, STATE_ESTIMATED):
            return ""
        tokens = self._tokens()
        background = token_colour("SURFACE", tokens)
        if state == STATE_ESTIMATED:
            return readable_colour(
                "INK_3", background, tokens=tokens, minimum=3.0,
                fallbacks=MUTED_FALLBACKS).name().upper()
        preferred = "PRIMARY_DEEP" if (self._hover or self.hasFocus()) else "PRIMARY"
        return readable_colour(
            preferred, background, tokens=tokens, minimum=3.0,
            fallbacks=("PRIMARY", "PRIMARY_DEEP", "INK")).name().upper()

    def arc_dashed(self) -> bool:
        return arc_dashed(self._composition)

    def overflow_marker(self) -> bool:
        return overflow_marker(self._composition)

    def marker_center(self) -> tuple[float, float] | None:
        """过载记号在控件盒内的位置（非过载态是 ``None``）。"""
        return marker_center(self._composition)

    def track_color(self) -> str:
        name = "LINE_STRONG" if ring_state(self._composition) == STATE_WINDOW_PENDING else "LINE"
        return token_colour(name, self._tokens()).name().upper()

    def marker_color(self) -> str:
        """过载记号色：按生效令牌挑一个在顶栏底上 ≥3 的可读警告色。"""
        tokens = self._tokens()
        background = token_colour("SURFACE", tokens)
        return readable_colour(
            "WARN", background, tokens=tokens, minimum=3.0,
            fallbacks=("WARN_TEXT", "INK")).name().upper()

    def focus_ring_color(self) -> str:
        """键盘焦点描边：透明顶栏上用当前主色或可读令牌，对比度 ≥3。"""
        tokens = self._tokens()
        background = token_colour("SURFACE", tokens)
        return readable_colour(
            "PRIMARY", background, tokens=tokens, minimum=3.0,
            fallbacks=("PRIMARY_DEEP", "INK", "INK_2", "INK_3")).name().upper()

    def track_dashed(self) -> bool:
        return track_dashed(self._composition)

    def role_key(self) -> str:
        return self._role_key

    def roles(self) -> tuple[tuple[str, str, ContextComposition | None], ...]:
        return self._roles

    def role_actions(self) -> tuple:
        """明细面板里那几行角色 action（顺序与 `roles()` 一致；浮层没建过就是空的）。"""
        return tuple(self._role_menu_actions)

    def role_rows(self) -> tuple[tuple[str, str], ...]:
        """角色行 ``(键, 文本)``：菜单与用例读**同一份**（不依赖浮层是否建过）。"""
        roles = self._roles or ((ROLE_MAIN, ROLE_MAIN_LABEL, None),)
        return tuple(
            (key, role_text(label, composition, has_totals=label in self._totals_labels))
            for key, label, composition in roles)

    def composition(self) -> ContextComposition | None:
        return self._composition

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(RING_BOX, RING_BOX)

    # ---- 写 ------------------------------------------------------------
    def set_composition(self, composition: ContextComposition | None,
                        role_key: str | None = None) -> None:
        """直接摆一份组成（归一化之后的真值；`sync` 与用例都走这里）。"""
        if role_key is not None:
            self._role_key = role_key or ROLE_MAIN
        self._composition = composition
        self._refresh_readings()

    def set_view(self, view, *, key: str = "", certain: bool = True) -> None:
        """吃掉一次会话视图：换会话（或换分支）回到主脑，然后重算当前角色的读数。

        ``certain=False`` 表示"这次连分支都读不到"：那就**不能**把角色选择当成跨会话延续
        （保守回主脑），也不把空值当通配。
        """
        if key != self._session_key or not certain:
            sheet = self.opened_sheet()
            if sheet is not None:
                sheet.hide()
            self._session_key = key
            self._role_key = ROLE_MAIN
        self._view = view
        self._roles = _roles_from_view(view)
        self._totals_labels = frozenset(
            str(label) for label, _totals in (getattr(view, "roles", ()) or ()))
        self._composition = self._composition_for(self._role_key)
        self._refresh_readings()

    def select_role(self, role_key: str) -> None:
        """切到某个角色（只在内存里；不写配置、不落盘）。"""
        self._role_key = role_key or ROLE_MAIN
        self._composition = self._composition_for(self._role_key)
        self._refresh_readings()

    def _composition_for(self, role_key: str) -> ContextComposition | None:
        for key, _label, composition in self._roles:
            if key == role_key:
                return composition
        return None

    def _refresh_readings(self) -> None:
        composition = self._composition
        detail = self.detail_text()
        hover = hover_text(composition, self._role_key)
        if ring_state(composition) == STATE_OVERFLOW and composition.estimated:
            hover = f"估算 · {hover}"
        if not hover and self._has_any_reading():
            # 环留着（别的角色有读数），但选中的这一格自己没数：悬停至少要说清是谁、
            # 为什么空——不然就又回到"一枚什么都没说的圈"。
            hover = detail.split("\n")[0]
        self.setToolTip(hover)
        self.setAccessibleName(accessible_name(composition, self._role_key))
        self.setAccessibleDescription(detail)
        self._note_estimator_version()
        self._apply_visibility()
        self.update()

    def detail_text(self) -> str:
        """明细那几块事实的纯文字（读屏描述与用例读这一份，不读像素）。

        悬停只有一行百分比（`hover_text`）；要事实表就点开浮层——这里给读屏与用例
        一个与浮层同源、又不必截图的口子。
        """
        # 2026-11-26：改吃 `sheet_text`（= `tooltip_lines` + 脚注）。改前只取
        # `tooltip_lines`，于是 window_pending 时浮层 6 格事实带脚注、读屏只有 3 行。
        return sheet_text(self._composition, self._role_key)

    def _has_any_reading(self) -> bool:
        """这枚环现在有没有**任何**可说的读数（任意角色，不只是选中的那个）。

        选中的角色没读数、但别的角色有时必须留着环：角色浮层是切回别的角色的唯一入口
        （`select_role` 只从浮层的角色行进来），藏起来就是一条死路。
        """
        if ring_state(self._composition) != STATE_NO_DATA:
            return True
        return any(ring_state(composition) != STATE_NO_DATA
                   for _key, _label, composition in self._roles)

    def _apply_visibility(self) -> None:
        """没有读数就整枚收起：一枚空心的灰环既无字也无标签，读起来像加载失败。

        没有数据时它在顶栏占的 28px 也换不来任何信息（用户 2026-11 裁定）——宁可不显示，
        也不留一个"看起来坏了"的圈。读数一到（同一次 `sync`/`set_composition`）就回来。
        """
        self.setVisible(self._has_any_reading())

    def _note_estimator_version(self) -> None:
        """口径版本只进诊断日志：它是内部标识，**不上屏**（用户 2026-11 裁定）。

        同一份口径只记一次：环每拍都会刷，按拍记会把自己刷成噪声（也是这个字段唯一
        的读者——不然 `ContextComposition.estimator_version` 就成了没人读的死数据）。
        """
        composition = self._composition
        version = "" if composition is None else str(composition.estimator_version or "")
        if version and version != self._logged_estimator_version:
            self._logged_estimator_version = version
            log.info("上下文估算口径 %s（内部标识，只记日志、不上屏）", version)

    # ---- 画 ------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = QPointF(*_ring_center())
        radius = _arc_radius()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        track = QPen(QColor(self.track_color()))
        track.setWidthF(RING_STROKE)
        track.setCapStyle(Qt.PenCapStyle.RoundCap)
        if self.track_dashed():
            track.setDashPattern(list(RING_DASH))
        painter.setPen(track)
        painter.drawEllipse(center, radius, radius)
        fraction = self.fraction()
        if fraction is not None and self.arc_color():
            # 弧**恒为实线**：估算那一档的线型差异放在轨道上（短弧画虚线看不出虚线）。
            arc = QPen(QColor(self.arc_color()))
            arc.setWidthF(RING_STROKE)
            arc.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc)
            # 从 12 点顺时针：Qt 的角度是逆时针为正，所以跨度取负。
            painter.drawArc(QRectF(center.x() - radius, center.y() - radius,
                                   radius * 2.0, radius * 2.0),
                            int(90 * 16), int(-fraction * 360 * 16))
        marker = self.marker_center()
        if marker is not None:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(self.marker_color()))
            painter.drawEllipse(QPointF(*marker), MARKER_RADIUS, MARKER_RADIUS)
        if self.hasFocus():
            ring = QPen(QColor(self.focus_ring_color()))
            ring.setWidthF(FOCUS_WIDTH)
            painter.setPen(ring)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(
                QRectF(0.5, 0.5, RING_BOX - 1.0, RING_BOX - 1.0),
                theme.BADGE_RADIUS, theme.BADGE_RADIUS)

    # ---- 悬停 / 聚焦（同一份 tooltip，输入方式不打折） ---------------------
    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hover = True
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hover = False
        self.update()

    def focusInEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().focusInEvent(event)
        if self.toolTip():
            QToolTip.showText(self.mapToGlobal(QPoint(0, self.height())), self.toolTip(), self)
        self.update()

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().focusOutEvent(event)
        QToolTip.hideText()
        self.update()

    # ---- 交互 ----------------------------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self.open_sheet()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.open_sheet()
            event.accept()
            return
        super().keyPressEvent(event)

    def opened_sheet(self):
        sheet = self._sheet
        return sheet if sheet is not None and sheet.isVisible() else None

    # ---- L2：一次性明细浮层（QMenu，不是新造的浮层） -----------------------
    def _label(self, name: str, text: str, *, height: int = SHEET_ROW):
        label = QLabel(text, self)
        label.setObjectName(name)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        label.setFixedHeight(height)
        # 数字列等宽（与 theme 里「数字列用等宽数字」同一口径）
        font = theme.sans_font(theme.AUX_PX)
        font.setStyleHint(font.styleHint())
        label.setFont(font)
        return label

    def _title_cell(self, text: str):
        """标题行左格：**一行、按可用宽度省略**（长角色名/任务 id 不裁字、不换行）。

        可用宽度 = 内容宽 − 右列 − 间距；完整名进 tooltip（与顶栏标题同一套"省略但
        完整名在提示里"的语法，Astra P2-2 的长角色名那条）。
        """
        width = (SHEET_WIDTH - 2 * SHEET_MENU_PAD - 2 * SHEET_PAD
                 - SHEET_VALUE_COLUMN - 6)
        label = self._label("assistant-context-title", text, height=SHEET_TITLE_ROW)
        label.setFixedWidth(width)
        metrics = QFontMetrics(label.font())
        if metrics.horizontalAdvance(text) > width:
            label.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, width))
            label.setToolTip(text)
        return label

    def _right_cell(self, name: str, text: str, *, height: int = SHEET_ROW):
        """右列那一格：**定宽 + 右对齐**，所以标题行、已用行与事实数值列共用同一条右缘。

        视觉复核第 4 项：右边距是同一份，不各说各的。定宽也让"数值列"真的成为一列
        （写 `107,655` 还是 `未报`，右缘都不动）。
        """
        label = self._label(name, text, height=height)
        label.setFixedWidth(max(SHEET_VALUE_COLUMN, label.fontMetrics().horizontalAdvance(text)))
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        label.setProperty("rightColumn", True)
        return label

    def _row(self, left: QWidget, right: QWidget | None = None, *, height: int = SHEET_ROW):
        row = QWidget(self)
        row.setObjectName("assistant-context-row")
        row.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.setFixedHeight(height)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(left, 0)
        layout.addStretch(1)
        if right is not None:
            layout.addWidget(right, 0)
        return row

    def _note_row(self, text: str):
        """一句**会换行**的说明（同一句原文，长句在 244px 内容宽里折成两行，不缩写）。"""
        width = SHEET_WIDTH - 2 * SHEET_MENU_PAD - 2 * SHEET_PAD
        label = self._label("assistant-context-fact", text)
        label.setWordWrap(True)
        label.setFixedWidth(width)
        height = label.heightForWidth(width) or label.sizeHint().height()
        label.setFixedHeight(height)
        return self._row(label, height=height)

    def _rule(self) -> QFrame:
        rule = QFrame(self)
        rule.setObjectName("assistant-context-rule")
        rule.setFrameShape(QFrame.Shape.NoFrame)
        rule.setFixedHeight(SHEET_RULE)
        rule.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        return rule

    def _composition_block(self) -> QWidget:
        # **无父**：这块内容的唯一所有者是 `QWidgetAction`（它插进菜单时会接管）。
        # 给它同时挂一个 QObject 父（比如环自己）会形成双主，菜单与环先后析构时
        # 就是一次 double free（实测：整段脚本在下一张面板创建时段错误）。
        block = QWidget()
        block.setObjectName("assistant-context-block")
        block.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        block.setFixedWidth(SHEET_WIDTH - 2 * SHEET_MENU_PAD)
        layout = QVBoxLayout(block)
        layout.setContentsMargins(SHEET_PAD, SHEET_PAD, SHEET_PAD, SHEET_PAD)
        layout.setSpacing(2)
        composition = self._composition
        state = ring_state(composition)
        title, percent, used, basis = sheet_head(composition, self._role_key)
        layout.addWidget(self._row(
            self._title_cell(title),
            self._right_cell("assistant-context-title", percent, height=SHEET_TITLE_ROW),
            height=SHEET_TITLE_ROW))
        if state == STATE_NO_DATA:
            for note in tooltip_lines(composition, self._role_key)[1:]:
                layout.addWidget(self._note_row(note))
            return block
        if state == STATE_WINDOW_PENDING:
            # 下一行单独解释比例为何未知，数值列只保留读数。
            used = used.partition('（')[0]
        layout.addWidget(self._row(
            self._label("assistant-context-value", used),
            self._right_cell("assistant-context-fact", basis)))
        if state == STATE_OVERFLOW:
            layout.addWidget(self._note_row("超过窗口：按实情显示，不做截断"))
        elif state == STATE_WINDOW_PENDING:
            layout.addWidget(self._note_row("窗口大小没读到：补齐一次之后这里会显示比例"))
        split_note = split_note_text(composition)
        if split_note:
            layout.addWidget(self._note_row(split_note))
        layout.addWidget(self._rule())
        for label, value in composition_facts(composition):
            visible_label = FACT_LABELS.get(label, label)
            layout.addWidget(self._row(self._label("assistant-context-fact", visible_label),
                                       self._right_cell("assistant-context-value", value)))
        footnote = sheet_footnote(composition)
        if footnote:
            layout.addWidget(self._rule())
            layout.addWidget(self._row(self._label("assistant-context-fact", footnote)))
        return block

    def _roles_caption(self) -> QWidget:
        block = QWidget()      # 同上：唯一所有者是 `QWidgetAction`
        block.setObjectName("assistant-context-block")
        block.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        block.setFixedWidth(SHEET_WIDTH - 2 * SHEET_MENU_PAD)
        layout = QVBoxLayout(block)
        layout.setContentsMargins(SHEET_PAD, 4, SHEET_PAD, 2)
        layout.setSpacing(0)
        layout.addWidget(self._label("assistant-context-title", ROLES_CAPTION))
        return block

    def _build_sheet(self) -> QMenu:
        previous = self._sheet
        if previous is not None:
            # 一张面板只留一张明细（重复打开不攒浮层：它们都是环的子对象）
            previous.hide()
            previous.deleteLater()
            self._sheet = None
        menu = QMenu(self)
        menu.setObjectName("assistant-context-sheet")
        menu.setAccessibleName("上下文占用明细")
        action = QWidgetAction(menu)
        action.setDefaultWidget(self._composition_block())
        menu.addAction(action)
        self._role_menu_actions = []
        roles = self._roles or ((ROLE_MAIN, ROLE_MAIN_LABEL, None),)
        if len(roles) > 1:
            menu.addSeparator()
            caption = QWidgetAction(menu)
            caption.setDefaultWidget(self._roles_caption())
            menu.addAction(caption)
        for key, text in self.role_rows():
            row = menu.addAction(text)
            row.setCheckable(True)
            row.setChecked(key == self._role_key)
            row.triggered.connect(lambda _checked=False, picked=key: self.select_role(picked))
            self._role_menu_actions.append(row)
        return menu

    def sheet_position(self, sheet) -> QPoint:
        """浮层的目标左上角（全局坐标）：右缘对齐模型药丸、离环底 6px、水平夹进内容轴。"""
        # `self.window()` 是本控件的读数口（窗口大小），顶层窗口要显式走基类。
        panel = QWidget.window(self)
        anchor = self.mapToGlobal(QPoint(0, self.height() + SHEET_GAP))
        width = sheet.width() or SHEET_WIDTH
        height = sheet.sizeHint().height()
        top = anchor.y()
        status = getattr(panel, "status_label", None)
        if status is not None:
            right = status.mapToGlobal(QPoint(status.width(), 0)).x()
        else:
            right = self.mapToGlobal(QPoint(self.width(), 0)).x()
        if panel is not None and panel.width() > 0:
            origin = panel.mapToGlobal(QPoint(0, 0))
            low = origin.x() + SHEET_AXIS
            high = origin.x() + panel.width() - SHEET_AXIS - width
            left = max(low, min(right - width, high)) if high >= low else low
            window_bottom = origin.y() + panel.height()
            if top + height > window_bottom:
                top = max(origin.y(), self.mapToGlobal(QPoint(0, 0)).y() - height - SHEET_GAP)
        else:
            left = right - width
        return QPoint(left, top)

    def open_sheet(self) -> QMenu:
        """打开明细浮层（返回那张 `QMenu`；一次性，关闭即结束）。"""
        sheet = self._build_sheet()
        sheet.setFixedWidth(SHEET_WIDTH)
        sheet.aboutToHide.connect(self._return_focus)
        self._sheet = sheet
        sheet.popup(self.sheet_position(sheet))
        # 键盘从"当前选中那个角色"开始：上下键在角色之间走，Enter 就选它。
        for action, (key, _label, _composition) in zip(self._role_menu_actions, self._roles):
            if key == self._role_key:
                sheet.setActiveAction(action)
                break
        sheet.setFocus(Qt.FocusReason.PopupFocusReason)
        return sheet

    def _return_focus(self) -> None:
        """Esc / 选中之后把焦点还给环（一次性浮层，不留悬空焦点）。"""
        from shiboken6 import isValid

        if isValid(self) and self.isVisible():
            self.setFocus(Qt.FocusReason.PopupFocusReason)
        QTimer.singleShot(0, self, self._focus_after_sheet_close)

    def _focus_after_sheet_close(self) -> None:
        from shiboken6 import isValid

        if isValid(self) and self.isVisible() and self.isEnabled():
            self.setFocus(Qt.FocusReason.PopupFocusReason)


# ---------------------------------------------------------------- 接线（两个既有接缝）
def mount(panel, parent):
    """挂在输入区操作行、模型药丸紧左（由 `model_switcher.build` 调；面板零增长）。

    拿不到布局就返回 ``None``（绝不把面板建崩）；已挂过就返回那一枚（幂等）。
    """
    try:
        existing = getattr(panel, "context_ring", None)
        if isinstance(existing, ContextRingButton):
            return existing
        row = getattr(panel, 'composer_actions', None)
        if row is None and parent is not None:
            row = parent.layout()
        if row is None or not hasattr(row, "addWidget"):
            log.info("输入区没有布局，圆环不挂（面板照常）")
            return None
        ring = ContextRingButton(parent)
        row.addWidget(ring, 0, Qt.AlignmentFlag.AlignVCenter)
        panel.context_ring = ring
        # Tab 顺序：附件 → 环 → 模型药丸。面板建模型药丸**早于**调 build()，所以创建
        # 顺序给不出这条链，这里显式钉一次（规范化 §7 要求的落点）。
        before = getattr(panel, "attach_button", None)
        after = getattr(panel, "status_label", None)
        if before is not None and after is not None:
            QWidget.setTabOrder(before, ring)
            QWidget.setTabOrder(ring, after)
        sync(panel, None)
        return ring
    except Exception:  # noqa: BLE001 - 读数与挂载都是旁路，不许把面板带下水
        log.warning("圆环挂载失败（输入区照常）", exc_info=True)
        return None


def sync(panel, view) -> None:
    """把一次会话视图交给圆环（由 `conversation_usage.refresh` 在同一拍里调）。"""
    ring = getattr(panel, "context_ring", None)
    if not isinstance(ring, ContextRingButton):
        return
    try:
        key = session_key(panel)
        ring.set_view(view, key=key, certain=not key.endswith("|" + BRANCH_UNKNOWN))
    except Exception:  # noqa: BLE001 - 环的刷新失败不影响用量行与面板
        log.warning("圆环读数刷新失败（保留上一帧）", exc_info=True)


__all__ = [
    "BASIS_ASSEMBLY_CHARGE",
    "BASIS_ATTACHED",
    "BASIS_MEASURED",
    "BASIS_WINDOW_UNKNOWN",
    "SPLIT_ESTIMATED",
    "SPLIT_MEASURED",
    "BRANCH_UNKNOWN",
    "ContextComposition",
    "ContextRingButton",
    "FALLBACK_ROWS",
    "MARKER_COLOR",
    "MARKER_RADIUS",
    "REMAINING_FOOTNOTE",
    "RING_BOX",
    "RING_DASH",
    "RING_DIAMETER",
    "RING_RIGHT_INSET",
    "RING_STROKE",
    "ROLE_MAIN",
    "ROLE_MAIN_LABEL",
    "SHEET_AXIS",
    "SHEET_GAP",
    "SHEET_WIDTH",
    "STATE_ESTIMATED",
    "STATE_MEASURED",
    "STATE_NO_DATA",
    "STATE_OVERFLOW",
    "STATE_WINDOW_PENDING",
    "accessible_name",
    "arc_color",
    "arc_dashed",
    "arc_fraction",
    "arc_radius",
    "basis_text",
    "composition_facts",
    "exact_values_text",
    "composition_in",
    "from_usage_block",
    "hover_text",
    "latest_assembly",
    "marker_center",
    "mount",
    "overflow_marker",
    "percent_text",
    "ring_center",
    "ring_state",
    "role_label",
    "role_text",
    "session_key",
    "sheet_footnote",
    "sheet_head",
    "sheet_text",
    "split_is_estimated",
    "tool_fact_text",
    "tool_is_charge",
    "split_note_text",
    "sync",
    "total_is_measured",
    "thousands_text",
    "title_text",
    "tooltip_lines",
    "track_color",
    "track_dashed",
]
