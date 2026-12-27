# -*- coding: utf-8 -*-
"""终止原因 → **唯一一句**用户可见措辞（助手 4.5 收尾批 B2）。

`R0-TERMINAL-VOCABULARY-2026-10-29.md` §4 列了九组"同一个内部状态被显示成多种
文案"的不一致。本模块是收敛的那一侧：**一个 `REASON_*` 码只对应一个
`state_text`**，面板底部状态行、消息格结论行、tooltip 全从这一份表里取，
不再各写一套（`tests/test_assistant_terminal_codes.py` 用"措辞必须两两不同"钉住）。

三条纪律：

1. **常态留白**：正常回复结束的结论行是空串（既有视觉合同：成功的一轮不额外加
   一行结论，只记「动没动过文件」）。降级/未收口才说话。
2. **不重复用户已知的词**：底部状态行短（一屏只读一行），消息格结论行说人话，
   计数与依据进 tooltip（`detail`）。三处措辞**同源**，不是三份文案。
3. **不改四值语义**：`TerminalReport.outcome` 原样带出 `derive_terminal` 的结论，
   本模块只决定"怎么称呼"，不决定"算不算成功"。

产物那层"四值"与 Harness 那层"终态"是两个集合，别混（2026-12-12 澄清）：

* **产品四值**（`turn_journal.OUTCOMES`）：`completed` / `failed` / `stopped` /
  `abandoned`——账本只回答"结束了没有、以什么方式结束"。
* **Harness 五终态**（`harness_projection.TERMINAL_STATES`）：`completed` 独立核验通过、
  `failed` 没做成、`cancelled` 你让停的、`budget_exhausted` 预算用尽没跑完、
  `delivered_unverified` 已答复交付但没有判据核验过（第五态，2026-11-17 W30-N07）。
  投影映射到四值时第五态**刻意落空串**（`OUTCOME_BY_TERMINAL` 里没有它）：落 `failed`
  是把用户的答复判成没做成，落 `completed` 是伪称核验通过。

所以"四态封闭"只说产品四值那一层；把它当成 Harness 终态就错了。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Callable

from . import turn_journal as journal
from ..chat import terminal_reason as reason
from ..token_scale import compact_tokens

#: 「被用户停止」这一件事在**所有**界面上只有这两句话（R0 §4 I-1 收敛）。
#: 分工（C3 评审批 B P6 之后）：状态行只写 `STOPPED_STATE`，`STOPPED_CONCLUSION` 挂同一行
#: 的 tooltip、`STOPPED_STEP` 是气泡步骤条那一行——同一件事在**一个气泡里只排一遍**，
#: 所以气泡不再为它多写一条结论行（面板 `_on_stopped` 仍从这两个常量取状态行与 tooltip）。
STOPPED_STATE = "已停下"
STOPPED_CONCLUSION = "已按你的要求停下，这一轮没有做完。"
#: 步骤条上那一行（保留既有的「未完成」标记：它同时被重开判定与既有断言读）。
STOPPED_STEP = "已按用户要求停下（未完成）"

#: 「这一轮失败了、而且还能再试一次」——**失败**终态的状态行。
#:
#: 与 `STOPPED_STATE` 是一对：两档终态各一句 head，别处不许另写（`pet/assistant/state_row.py`
#: 的模块说明引用这句话说的是同一件事）。这句里自带「可重试」这个**动作承诺**，所以
#: 右端那枚重试按钮的措辞必须与它同源；停下不自带承诺，它的动作词见 `STOPPED_RETRY_ACTION_*`
#: 与邻位那条「失败与停下刻意用两句不同的词」的说明。
FAILED_STATE = "上一轮失败 · 可重试"

#: 失败那一档的**配色名**（`_TEXTS` 第二列里唯一表示"没做成"的取值）。
#:
#: 它有一个读口（:func:`is_failure_code`）：用户可见的「这一轮没做成」只许在这一档说。
#: 别按文本关键词猜档（`cards.failure_headline`）：那样「已按现有资料回答 · …」这一族
#: ——已经交付、只是碰到了某个上限——会被压成失败。配色与措辞都读同一份 `_TEXTS`。
FAILED_KIND = "failed"

# ---------------------------------------------------------------- 面板级异常事实（A6）
#
# 下面这几类事实**不是回合终止码**：它们不进 `OUTCOMES`，也不进
# `terminal_reason.TERMINATION_ORDER`（"这一轮怎么结束的"与"这台机器刚才哪一步没做成"
# 是两件事）。但它们同样是用户必须在主面上看得见的一句话，所以措辞照样只写在这里：
# 状态行、持久问题行（`AssistantPanel` 那一行）与压缩读数都从这些常量取。
#
# 为什么必须集中：这四类事实各自都在**好几个**出口被说出来（回合结束 / 下一轮派发 /
# 换会话 / 重开），每处各写一句就会变成"同一件事两种说法"——正是 A6 要挡住的反例。
#: 会话/回复写盘失败：**回复没落盘**。状态行与持久问题行共用这一句。
SAVE_FAILED_STATE = "保存失败 · 窗口已保留"
SAVE_FAILED_DETAIL = (
    "这一轮没有确认交付，也没有自动删除仍持有回复的窗口；"
    "回答可能不在会话文件里，重开时可能看不到它。")
#: 草稿写盘失败：文字还在输入区，但关窗之后不会留下。
DRAFT_FAILED_STATE = "草稿没能保存"
DRAFT_FAILED_DETAIL = "输入区的内容还在，但关窗/切走之后不会留下。"
DRAFT_SESSION_FAILED_CLAUSE = "草稿已经落盘，但首轮会话没能建立，重开后可能找不到它"
DRAFT_SESSION_FAILED_DETAIL = "草稿已经写入草稿文件，但会话身份没有建立；重开时可能看不到它。"
#: 补充没生效：**一条**句子，`{p}` = 条数。停止、失败、迟到三条路都说这一句，
#: `_TEXTS[REASON_AWAITING_USER]` 也用同一个模板（否则同一件事会有两种说法）。
SUPPLEMENTS_RETAINED_TEMPLATE = "{p} 条补充未生效（已保留，不会自动重发）"
SUPPLEMENTS_RETAINED_DETAIL = (
    "这几条补充没有进入本轮请求，原话已经原样保留在会话里；要发的话请自己再发一次。")
#: 恢复检查跑不起来（恢复记录读不出/目录读不了）：**不许**一声不响，也不许说"处理好了"。
RECOVERY_CHECK_FAILED_STATE = "恢复检查没能做完"
RECOVERY_CHECK_FAILED_DETAIL = (
    "读不到这一轮的恢复记录，所以现在既不能说它能继续，也不能说它做完了；"
    "重开面板或换回这条会话会再查一次。")
#: 压缩读数里那几句**异常**（正常收口那几句留在面板的读数渲染里，那是活读数不是异常）。
COMPACTION_FAILED_STATE = "压缩失败"
COMPACTION_PAUSED_STATE = "自动压缩已暂停"
COMPACTION_UNWRITTEN_STATE = "压缩未写入"
COMPACTION_DEFERRED_STATE = "自动压缩已暂缓"
#: 交付确认没写进恢复记录：回复已经落盘，但"这一轮交付了"这件事没记账。
#:
#: 三个出口说同一句话：成功路径的附加事实、失败/停止的状态行、迟到确认之后把它从状态行
#: 抹掉的那一拍。改口径只改这里——它一旦分裂成两种说法，用户就会看到"同一轮既确认了
#: 又没确认"。
UNCONFIRMED_DELIVERY_STATE = "恢复记录未确认"

# ---------------------------------------------------------------- 状态行的动作（D3.3）
#
# 状态行右端那枚「重试」的两句措辞（`pet/assistant/state_row.py` 消费）。为什么在词表里
# 而不在 UI 层：这两个字是用户点的东西，它跟「上一轮失败 · 可重试」说的是同一件事的
# 两个面——**状态**与**动作**，两处各写一套就会回到"同一件事两种说法"。
#
# 失败与停下刻意用两句不同的词：失败是"这一轮没做成"，停下是"这一轮是你让停的"，
# 后者说「重试这一轮」才说得清"再跑一遍刚停的那一轮"，前者说「重试」已经够。
RETRY_ACTION_TEXT = "重试"
RETRY_ACTION_DETAIL = "把上一句再发一次（带原来的附件），和你自己重发同一条路径。"
STOPPED_RETRY_ACTION_TEXT = "重试这一轮"
STOPPED_RETRY_ACTION_DETAIL = "这一轮是你停下的：重试会按上一句再发一次。"
#
# **中性档不给动作位**（W30-N07，2026-11-17）。修前「没人判过」这一档在状态行上写
# 「再跑一次」，而第五终态（`delivered_unverified`，`summary_kind` 就是
# `INCONCLUSIVE_KIND`）同一份投影里 `can_retry=False`、`recovery_kind=""`（不给恢复卡）
# ——于是同一屏上"给了一枚重试按钮"和"这一轮没有失败、没有恢复入口"互相打脸。
#
# 判据不是"这一档有没有东西可重跑"，而是"这一档是不是一次失败"：「没人判过」既不是
# 失败也不是完成，把「重试」摆在它旁边，就是把一次正常交付重新说成一次没做成的尝试
# （这正是这一族文案在 D4.5/W9-UX 里反复要消灭的那件事）。要再来一次的用户自己在
# 输入框发一句；第四终态（`failed · verification_inconclusive`）另有恢复卡，入口不在
# 这里也不丢。
#
# 第五终态将来若把自己的终态名当 `kind` 传进来，答案也必须是"不给"——所以它在这里
# 有一格显式的空档，不靠"表里没这个键"碰巧落空。实际生效的那份名单
# （`NO_ACTION_KINDS`）跟着 `INCONCLUSIVE_KIND` 定义，两档同源。
DELIVERED_UNVERIFIED_KIND = "delivered_unverified"


def retry_action_text(kind: str) -> str:
    """状态行「重试」的措辞（空串 = 这个态不给重试入口）。"""
    key = str(kind or "")
    if key in NO_ACTION_KINDS:
        return ""
    return {
        "failed": RETRY_ACTION_TEXT,
        "stopped": STOPPED_RETRY_ACTION_TEXT,
    }.get(key, "")


def retry_action_detail(kind: str) -> str:
    """那枚按钮的悬停原文（读屏读的是同一句，见 `state_row.StateAction.sync`）。"""
    key = str(kind or "")
    if key in NO_ACTION_KINDS:
        return ""
    return {
        "failed": RETRY_ACTION_DETAIL,
        "stopped": STOPPED_RETRY_ACTION_DETAIL,
    }.get(key, "")


# ---------------------------------------------------------------- 模型额度（F8 的明示）
#
# 「模型上限是事实、不许猜」这条口径的**用户侧一半**：产品替用户补了输出上限、或把用户
# 声明的偏好按可用额度裁小时，必须当面说出来。
#
# 修前这两句只活在 `harness_session._model_limits` 的 `notes` 里（事实算对了、
# `effectiveOutput` 也记了），而卡片、气泡、状态行、诊断面**一处都没渲染**——用户看不到
# 自己填的 100000 变成了 8192。这一族事实与上面那几类同类：不是回合终止码，但必须在主面
# 上看得见，所以措辞也只能有这一处出处。
#
# 两句的口径不同，不许合并：「补」说的是来源（你没填，我按窗口补了个保守值），
# 「裁」说的是变化（你填的数这一轮装不下）。状态行只有一行，两条都成立时写**裁**那一条
# ——那是用户亲手填的数字被改动，更该当面说；两条原文都在 `model_limit_detail` 里。
#: `{actual}` = 真的交给 Harness 的 `--max-output-tokens`。
#:
#: Task A 之后产品**不再补**输出上限（缺的那一半由 Harness 按窗口派生），所以"补为 N"这句
#: 话没有了：没有哪一次用户输入被改动，状态行不该为它占位。剩下的只有"裁"——那是用户真的
#: 设过的数字被改小，必须当面说。
MODEL_LIMIT_CLIPPED_STATE = "输出上限 {wanted}→{actual}"
#: 诊断面那一行的标签（与逐请求用量同一处悬停，写在这里是为了 `--max-output-tokens`
#: 这个 flag 名只出现在一个字符串里）。
MODEL_LIMIT_OUTPUT_LABEL = "输出额度（--max-output-tokens）"


def model_limit_state(limits) -> str:
    """`HarnessAssistant.model_limits` → 状态行上那一句**可见**的短话（空串 = 没补也没裁）。

    判据只读结构化事实（`preferenceClippedFrom` / `effectiveOutput`），
    不解析 `notes` 的措辞：同一份事实两处各解析一遍就会漂。**空串是常态**——用户声明齐
    了、或一个都没声明（上限交给 provider 自己报）时，状态行一位都不许占。
    """
    facts = limits if isinstance(limits, Mapping) else {}
    wanted = facts.get("preferenceClippedFrom")
    # 裁的是**用户填的那个偏好**，所以实际值取 `effectiveMaxTokens`（它变成了多少），不是
    # `effectiveOutput`（模型额度是多少）：Task A 之后输出上限可能由 Harness 派生，那时
    # `effectiveOutput` 是 None，而用户填的数字确实被改小了——这件事必须还说得出话。
    actual = facts.get("effectiveMaxTokens")
    if wanted is not None and actual is not None:
        # 复审 P1：两个数字都上屏，所以都走紧凑尺（`200k→100k`）。事实本身仍是整数。
        return MODEL_LIMIT_CLIPPED_STATE.format(
            wanted=compact_tokens(wanted), actual=compact_tokens(actual))
    return ""


def model_limit_detail(limits) -> str:
    """同一份事实 → 诊断面（气泡悬停，与逐请求用量明细同一处）那一段。

    `notes` **原文**照抄（"补了什么/由多少调成多少"的完整解释由产事实的那一层负责写），
    末尾再补一行数字：这一轮真的交给 Harness 的输出额度是多少——那一格是诊断要找的值，
    用户声明的、产品补的都一样。两样都没有才返回空串。
    """
    facts = limits if isinstance(limits, Mapping) else {}
    lines = [str(note).strip() for note in (facts.get("notes") or ()) if str(note).strip()]
    actual = facts.get("effectiveOutput")
    if actual is not None:
        # 复审 P1：这一行也上屏（气泡悬停），所以走紧凑尺；事实本身仍是整数。
        lines.append(f"{MODEL_LIMIT_OUTPUT_LABEL}{compact_tokens(actual)}")
    return "\n".join(lines)


def supplements_retained_state(count) -> str:
    """「N 条补充没生效」的**唯一**一句（0 条时为空串：没这件事就不说话）。"""
    value = int(count or 0)
    if value <= 0:
        return ""
    return SUPPLEMENTS_RETAINED_TEMPLATE.format(p=value)


def save_failure_text(reason: str = "") -> tuple[str, str]:
    """→ ``(状态行那句, tooltip)``：**回复没落盘**这件事的唯一两句措辞。

    为什么要单独一段：这句话有两个出口（收口那一刻的状态行、跟随会话的持久问题行），
    而"回复可能不在会话文件里"这个事实一旦被下一轮派发的「正在处理…」盖掉就整屏消失，
    所以问题行必须同时登记（面板 `_note_save_failure` 只做登记，不再自己组装措辞）。
    """
    detail = "\n".join(part for part in (
        SAVE_FAILED_DETAIL, str(reason or "").strip()) if part)
    return SAVE_FAILED_STATE, detail


# ---------------------------------------------------------------- 草稿保存失败（B1b / A6）
#
# 同一件事在**三个时刻**被说出来，句子骨架相同、括注不同：
#
#   当次写盘抛异常      草稿没能保存（意外错误）：<后果那句>
#   当次写盘被拒        草稿没能保存：<拒绝原因>       （没有原因就只说状态，不接冒号）
#   换了一条会话还要说  草稿没能保存（上一条会话）：<当次记下的那句>
#
# 三条的 detail 恒为 `DRAFT_FAILED_DETAIL`：`（意外错误）` 只改第一行、不切分 tooltip，
# 所以它进的是**括号**，不是 detail 的段落（这也解释了为什么这里返回的是"问题行那句 +
# 一段 detail"，而不是两段 tooltip）。
#
# 为什么是三个具名函数、而不是"一个函数 + 一个括注参数"：这三处是三个**时刻**，不是
# "意外/非意外"那两分——布尔表达不了「上一条会话」；而把括注名交给调用方，面板那三行
# 就得为它换行，改完反而比原来更长（本批的验收标准之一就是面板真的变短）。三个入口各
# 说一句、零参数猜测，句子骨架仍只有 `_draft_failed_line` 一处。
#
# 已知遗留（**本批不修**）：抛异常那句的"后果"（"输入区的内容还在，但关窗后不会留下"）
# 与 `DRAFT_FAILED_DETAIL` 说的是同一件事的两种详略；而那次真正的"原因"（面板
# `_draft_problem` 里的「存草稿时出现意外错误」）要等换会话之后才被说出来。统一它们会
# 改动用户可见措辞，得单独一批 + 断言。

#: 两条括注（闭集：只有下面两个具名函数用它们，没有调用方需要传）。
_DRAFT_UNEXPECTED = "意外错误"
_DRAFT_PREVIOUS_SESSION = "上一条会话"
#: 抛异常那一刻紧接状态词的那句：**只说后果、不说原因**（既有措辞，原样搬过来）。
_DRAFT_UNEXPECTED_CLAUSE = "输入区的内容还在，但关窗后不会留下"


def _draft_failed_line(qualifier: str, clause: str) -> tuple[str, str]:
    head = f"{DRAFT_FAILED_STATE}（{qualifier}）" if qualifier else DRAFT_FAILED_STATE
    return (f"{head}：{clause}" if clause else head), DRAFT_FAILED_DETAIL


def draft_failed_text(clause: str = "") -> tuple[str, str]:
    """本会话写盘**被拒**那一刻的 ``(问题行那句, detail)``：有原因就接冒号，没有只说状态。"""
    return _draft_failed_line("", clause)


def draft_failed_unexpected_text() -> tuple[str, str]:
    """写盘**抛异常**那一刻：失败不在声明里，所以那句说后果（`（意外错误）`）。"""
    return _draft_failed_line(_DRAFT_UNEXPECTED, _DRAFT_UNEXPECTED_CLAUSE)


def draft_session_failed_text() -> tuple[str, str]:
    """首轮草稿已写入，但会话身份没有建立：不能说成草稿没存下来。"""
    return _draft_failed_line("", DRAFT_SESSION_FAILED_CLAUSE), DRAFT_SESSION_FAILED_DETAIL


def draft_failed_leftover_text(remembered: str) -> tuple[str, str]:
    """**换了一条会话之后**再说一遍：括注点明这不是当前会话的事实（`（上一条会话）`）。"""
    return _draft_failed_line(_DRAFT_PREVIOUS_SESSION, remembered)


# ---------------------------------------------------------------- 终态那一刻的状态行（失败 / 停止 / 完成）
#
# 三条路共用**一套段规则**（`join_state_parts` / `join_detail_parts`）：
#
#   状态行 = 几段用 `" · "` 接起来；tooltip = 几段用换行接起来；
#   一段**有可见内容**才占位——只有空白等于没有。
#
# 为什么"空白不算"：状态行是**一行**，一个只有空格的段会留下悬空的分隔
# （`完成 ·   ` ），tooltip 里则会多出一整行空白；两者都不是信息。本模块处处把"空"当
# 作"不说"（`_format("")` 给空串、`supplements_retained_state(0)` 给空串、`headline_for`
# 认不出码时给空串），段规则跟这条一致才不会冒出第二种空。这个口径原来**只在完成那条
# 路上**（`str(part or "").strip()`），现在三条共用——失败/停止侧唯一的行为变化就是
# "只有空白的段不再占位"，那是**有意**的，`tests/test_assistant_terminal_codes.py::
# test_a_blank_segment_never_occupies_a_slot` 钉着它。
#
# 三条路的**差别**仍在各自的函数/调用点里，且并排放置：
#
# 1. tooltip 的第一段：失败放**原因原文**（排查依据，可能很长，所以只进 tooltip，状态行
#    只留一句短话，否则输入区会被顶得发花）；停止放 `STOPPED_CONCLUSION`（停下没有"原因"
#    可讲，讲的是"是你让停的、这一轮没做完"）；完成没有固定句——它的第一段是
#    `report.detail`（这一轮的事实详情），由面板 `_show_terminal` 传进来。
# 2. head：失败是 `FAILED_STATE`（那一句里自带「可重试」这个动作承诺）、停止是
#    `STOPPED_STATE`（两个字，动作词在状态行右端，单独的 `STOPPED_RETRY_ACTION_TEXT`）、
#    完成是 `report.state_text`（流水派生的那句，可能是「完成」，也可能是
#    「已回答 · N 个工具失败」这类）。措辞差异由上面"失败与停下刻意用两句不同的词"那段管。
# 3. 段数：失败/停止**固定**（各有具名函数，参数就是那几段）；完成**不定**（补充、
#    后续回合没启动、交付未确认…按事实追加），所以它直接用变参入口拼。
#
# 为什么放在本模块而不是面板：这几段拼装直接决定用户看到的终态，而这些字与**顺序**
# 都属于"终态怎么被称呼"；面板只负责把 `(状态行, tooltip)` 挂到控件上（与
# `save_failure_text` 同一个形状）。

def _has_visible_text(value) -> bool:
    """这一段有没有**看得见的内容**：只有空白等于没有（状态行是一行，空格会长出空档）。"""
    return bool(str(value or "").strip())


def join_state_parts(*parts) -> str:
    """状态行：几段用 `" · "` 接起来，没有可见内容的段不占位。"""
    return " · ".join(str(part) for part in parts if _has_visible_text(part))


def join_detail_parts(*parts) -> str:
    """tooltip：几段用换行接起来，没有可见内容的段不占位。"""
    return "\n".join(str(part) for part in parts if _has_visible_text(part))


def failed_state_line(reason_text: str = "", *, supplements: str = "",
                      unconfirmed: bool = False) -> tuple[str, str]:
    """失败那一刻的 ``(状态行, tooltip)``：``unconfirmed`` = 交付确认没写进恢复记录。

    补充没生效时 ``supplements`` 传 :func:`supplements_retained_state` 那句（空串 = 没有
    这条事实，少一段而不是多一句空话）。补一句补充的详情要不要进 tooltip，与那一句要不要
    进状态行是**同一个判断**（`_has_visible_text`），两处不许各判一次。
    """
    retained = _has_visible_text(supplements)
    return (join_state_parts(FAILED_STATE, supplements,
                             UNCONFIRMED_DELIVERY_STATE if unconfirmed else ""),
            join_detail_parts(str(reason_text or ""),
                              SUPPLEMENTS_RETAINED_DETAIL if retained else ""))


def stopped_state_line(*, supplements: str = "",
                       unconfirmed: bool = False) -> tuple[str, str]:
    """用户按停止那一刻的 ``(状态行, tooltip)``。参数口径与 :func:`failed_state_line` 相同。"""
    retained = _has_visible_text(supplements)
    return (join_state_parts(STOPPED_STATE, supplements,
                             UNCONFIRMED_DELIVERY_STATE if unconfirmed else ""),
            join_detail_parts(STOPPED_CONCLUSION,
                              SUPPLEMENTS_RETAINED_DETAIL if retained else ""))


# ---------------------------------------------------------------- 待补的判据（P2）
#
# `verification_inconclusive` 的终态自带 `pendingItems`，而那是 Harness 的**英文原话**
# （Harness 对本轮缺判据/未完成的英文事实说明；不要求用户在提交里声明命令）。问题行说的是一件"用户要动手才能补"的
# 事，所以屏上那句必须是中文、点明缺什么与怎么补；英文原文退到 `detail` 末尾只做排查。
#
# 措辞仍然只写在这里（与 `_TEXTS` 同一份出处）：`harness_lane._note_pending_items` 只
# 负责把这条事实挂上问题行，不许在那边另写一套词。
#: 缺什么（这一档的判据只有一条来源：终态自己点名的 `pendingItems`）。
PENDING_CRITERION_MISSING = (
    "这一轮没有能判定「做成 / 没做成」的检查结果，所以既不能说做成、"
    "也不能说没做成。")
#: 怎么补（同一个动作：声明一条独立跑、结果能判定的检查命令）。
#: 这一档**不给用户布置作业**（2026-11-21）：提交里的 `verification` 由产品拼，用户没有
#: "在提交里声明"这个入口；设置页也没有一个"一步一步教你写命令"的位置。所以这句话只说
#: 事实：这一轮没有被独立核验，答复照常交付。
PENDING_CRITERION_FIX = (
    "这一轮没有可用的验证方式，所以不会被标成完成；答复本身照常交付。")
#: 英文原文那一块的抬头（不写抬头会被当成"没翻译完"）。
PENDING_RAW_TITLE = "Harness 原话（排查用）："


def pending_items_detail(items) -> str:
    """终态点名的 `pendingItems` → 问题行的 `detail`（中文可操作句在前，原话在后）。

    一条句子的分工与状态行一致：状态行说结论（「无法判定是否做成 · 缺少独立判据」），
    这里说"你要补什么、怎么补"。英文原话一条不丢地排在后面——排查要能查到原话，
    但它不该是用户读到的第一行（tooltip 在触屏和触控板上基本不出现）。
    """
    raw = [str(item or "").strip() for item in (items or ())]
    raw = [item for item in raw if item]
    if not raw:
        return ""
    return "\n".join([PENDING_CRITERION_MISSING, PENDING_CRITERION_FIX,
                      PENDING_RAW_TITLE, *raw])


@dataclass(frozen=True)
class TerminalReport:
    """一轮结束的用户可见结论（码 + 产品四值 outcome + 三处措辞）。

    `outcome` 是**产品账本**那一层（`turn_journal.OUTCOMES`，四个值），不是 Harness 终态；
    Harness 终态有五个（模块说明里逐个写了含义），第五态 `delivered_unverified`
    不落四值，所以这一档的 `outcome` 是空串。
    """

    code: str = ""
    outcome: str = ""
    #: 底部状态行那一句（短）
    state_text: str = ""
    #: 状态行的配色档（""/failed/stopped）
    kind: str = ""
    #: 消息格结论行（空串 = 不加结论行）
    headline: str = ""
    #: tooltip / 技术详情（计数与依据）
    detail: str = ""


@dataclass(frozen=True)
class _Counts:
    completed: int = 0
    failed: int = 0
    denied_user: int = 0
    denied_gate: int = 0
    unknown: int = 0
    pending: int = 0
    rounds: int = -1


def _counts(folded, pending_supplements) -> _Counts:
    if folded is None:
        return _Counts(pending=max(0, int(pending_supplements or 0)))
    codes = [str(entry.get("code") or "") for entry in folded.tool_calls or ()]
    pending = (len(folded.steering_pending) if pending_supplements is None
               else max(0, int(pending_supplements or 0)))
    rounds = folded.request_round + 1 if folded.request_round >= 0 else -1
    return _Counts(
        completed=int(folded.completed_tools or 0),
        failed=int(folded.failed_tools or 0),
        denied_user=sum(1 for code in codes if code in reason.USER_DENIED_CODES),
        denied_gate=sum(1 for code in codes if code in reason.TOOL_DENIED_CODES),
        unknown=int(folded.unknown_tools or 0),
        pending=pending,
        rounds=rounds,
    )


#: **认不出这个码**时状态行那唯一一句（D4.5-A8 开口-1）。三条路都走它：本版本不认识的
#: 产品码、空码、以及"载荷里一个认得的原因码都没有"。修前这它兜底到 `REASON_NORMAL_END`
#: ——也就是把"不知道"渲染成"完成"（跨版本读到更新的码时这就是假成功）。
UNKNOWN_CODE_STATE = "状态未知 · 没有可识别的结论"
#: 同一件事的可操作补充（tooltip / 通知里那只手）。**原始码必须出现**——"不知道"要能查。
UNKNOWN_CODE_DETAIL_TEMPLATE = (
    "这条记录的原因码本版本不认识（可能来自更新的 Harness）：{codes}。"
    "升级助手，或按原始 reasonCodes 排查；在认出它之前，这一轮既不能算做成，也不该算失败。")
UNKNOWN_CODE_DETAIL_MISSING = (
    "这条记录没有原因码（契约 L1 要求至少一个），所以它为什么结束无法解释；"
    "升级助手，或按原始记录排查。")

#: 码 → (状态行, 配色, 结论行)。**一码一句**：任何两句相同都是回归。
#: `{c}` 生效步数、`{f}` 没做成步数、`{u}` 结果未知数、`{p}` 未发补充条数、
#: `{r}` 已跑 planner 轮数（-1 = 不知道，不写进句子）。
#:
#: 「没人判过」那一档的**交付口径**（W9-UX / Astra 裁决 6）：状态行说交付，徽标说
#: 没独立核验。两截都是事实，且与「完成」「没做成」两句都不同字面。
INCONCLUSIVE_STATE_TEMPLATE = "{delivery} · 结果待确认"
INCONCLUSIVE_DELIVERED_WORD = "已交付"
INCONCLUSIVE_ANSWERED_WORD = "已回复"
#: 同一档的**结论行**（气泡节点与外层消息格读它）。2026-11-21 的口径与
#: `PENDING_CRITERION_FIX` 同一条：这一档**不给用户布置作业**——提交里的 `verification`
#: 由产品拼，界面里没有"声明一条检查命令"这个入口。修前这一格写的是"要一个可判定的
#: 结论，请给这一轮声明一条检查命令"，那是一句指向不存在入口的假指令。现在只说事实：
#: 答复照常交付、没有独立核验、所以不会被判成完成（也**没有**说它失败）。
INCONCLUSIVE_HEADLINE = (
    "这一轮的结果还没有确认：既不能说做成，也不能说没做成；"
    "答复照常交付。")
#: 这一档的配色：**中性**（既不是失败的叉，也不是完成）。`StatusDot` 有专门的形状。
INCONCLUSIVE_KIND = "inconclusive"
#: 中性族**不给状态行动作位**（理由见上面动作小节的长注释）：第四终态
#: `failed·verification_inconclusive` 与第五终态 `delivered_unverified` 都在这里——
#: 它们都不是"没做成"，把「重试」摆在旁边就是把正常交付重说成一次失败的尝试。
#: 两份档名同源：配色那一档（`INCONCLUSIVE_KIND`）由投影给，第五终态自己的名字
#: （`DELIVERED_UNVERIFIED_KIND`）一旦被当 kind 传进来，答案也必须是"不给"。
#: 只有**第五态**不给重试动作位。第四态（`inconclusive`）虽然措辞不能讲成完成，
#: 但它是一次真失败（有判据却给不出结论），重试入口必须留着——把它一起收掉就是把
#: 失败静音（N07 主控裁定）。
NO_ACTION_KINDS = frozenset({DELIVERED_UNVERIFIED_KIND})
NO_ANSWER_STATE = "这一轮没能给出答复"
#: 第五终态（`delivered_without_criteria`）主状态那一句：**唯一出处**，状态行、气泡结论行、
#: 任务卡片与 `_TEXTS` 里那一行都读它（`terminal_report.delivered_unverified_state` 是读口）。
#: 放在 `_TEXTS` 之前的原因只有一个：同一句不许有第二个字面量。它为什么只证明交付、
#: 不证明做成，见下面「第五终态（W30-N07）」那一节。
DELIVERED_UNVERIFIED_STATE = "已答复。"


def budget_summary(limit: str, *, has_answer: bool) -> str:
    prefix = "已按现有资料回答" if has_answer else NO_ANSWER_STATE
    return f"{prefix} · {limit}"


_BUDGET_LIMITS = {
    journal.REASON_ROUNDS_EXHAUSTED: "轮数上限",
    journal.REASON_TIME_EXHAUSTED: "到时间了",
    reason.REASON_REPEAT_FINGERPRINT: "同一调用重复出现",
    reason.REASON_NO_PROGRESS: "连续几步没有新证据",
    reason.REASON_CONSECUTIVE_FAILURES: "同类失败连续出现",
    reason.REASON_SPEND_EXHAUSTED: "这一轮的预算到顶",
    reason.REASON_TOOL_RESOURCES: "工具资源占满",
}


def budget_limit_for(code: str) -> str:
    return _BUDGET_LIMITS.get(code, "")


_TEXTS = {
    journal.REASON_NORMAL_END: ("完成", "", ""),
    journal.REASON_OUTPUT_TRUNCATED: (
        "输出被截断", "",
        "回复在「最大输出 Token」处被切断，后面的内容没有生成。"),
    journal.REASON_ROUNDS_EXHAUSTED: (
        budget_summary(_BUDGET_LIMITS[journal.REASON_ROUNDS_EXHAUSTED], has_answer=True), "",
        "工具调用已经到轮数上限，这一轮按已有资料收尾，可能不完整。"),
    journal.REASON_TIME_EXHAUSTED: (
        budget_summary(_BUDGET_LIMITS[journal.REASON_TIME_EXHAUSTED], has_answer=True), "",
        "这一轮的时间用完了，按已有资料收尾，可能不完整。"),
    # Harness 的预算/形状上限（`budget_exhausted` 那一族）。修前它们被折叠进上面那几句
    # ——重复指纹被说成「轮数上限」、停滞被说成「还有未完成项」、连续失败被说成「N 个
    # 工具失败」、用量到顶被说成「这一轮没做成」、工具资源占满被说成「到时间了」。五条
    # 假原因中的任何一条都会把用户推向错误的下一步，所以**一个上限一句话**。
    #
    # Legacy 的结算表沿用原有措辞；Harness 从实际正文判定有没有答复，再合成同一族结论。
    reason.REASON_REPEAT_FINGERPRINT: (
        budget_summary(_BUDGET_LIMITS[reason.REASON_REPEAT_FINGERPRINT], has_answer=True), "",
        "同一个只读调用（工具、参数、结果都一样）重复出现，没有带来新信息；"
        "这一轮按已有资料收尾，已成立的部分照常交付。"
        "要接着做：换一个查法或换一组参数，别再读同一份东西。"),
    reason.REASON_NO_PROGRESS: (
        budget_summary(_BUDGET_LIMITS[reason.REASON_NO_PROGRESS], has_answer=True), "",
        "连续几步都没有带来新证据（没有新文件、新状态、新的检查结果），"
        "这一轮按已有资料收尾，已成立的部分照常交付。"
        "要接着做：把任务缩到一步能出结果，再发一次。"),
    reason.REASON_CONSECUTIVE_FAILURES: (
        budget_summary(_BUDGET_LIMITS[reason.REASON_CONSECUTIVE_FAILURES], has_answer=True), "",
        "同一类失败（工具、服务、权限或判据里的同一种）连续出现，再试也还是同一条路，"
        "所以这一轮按已有资料收尾，已成立的部分照常交付。"
        "要接着做：先把那一类失败本身解决掉。"),
    reason.REASON_SPEND_EXHAUSTED: (
        budget_summary(_BUDGET_LIMITS[reason.REASON_SPEND_EXHAUSTED], has_answer=True), "",
        "这一轮的预算到顶了（累计 token、费用，或你自己设定的额度）。"
        "如果有已成立的部分，仍会保留。"
        "要接着做：把那一维预算调大，或把任务拆小再跑一次。"),
    reason.REASON_PARENT_BUDGET_EXHAUSTED: (
        "父预算池已用尽", "",
        "父任务和子任务共享的请求额度已用尽，这次请求没有发出。"
        "要接着做，可以增加请求预算，或把任务拆小再试。"),
    reason.REASON_TOOL_RESOURCES: (
        budget_summary(_BUDGET_LIMITS[reason.REASON_TOOL_RESOURCES], has_answer=True), "",
        "同时在跑的工具调用到了资源上界，新的调用被排队或拒绝，"
        "这一轮因此按已有资料收尾，已成立的部分照常交付。"
        "要接着做：等排队的调用跑完再发，或把任务拆小。"),
    journal.REASON_PLANNER_DEGRADED: (
        "直接回答 · 中途没做完规划", "",
        "中途没能继续规划，这一轮直接用已有资料回答，可能不完整。"),
    # D5/D6 的恢复事实：这一轮**做成了**，但走的路和平时不一样。文案必须与
    # `REASON_NORMAL_END`（「完成」）分开说，且与那句两两不同
    # （`test_every_reason_code_has_exactly_one_visible_wording` 钉住）。
    # 码从 `terminal_reason` 取（`turn_journal` 只重导出既有那几档，恢复类不在其中）。
    reason.REASON_CONTEXT_RECOVERED: (
        "压缩后回答 · 超上限重试成功", "",
        "这次请求超出了模型的上下文上限，把早期历史压成摘要之后重试才答成。"),
    reason.REASON_MODEL_FALLBACK: (
        "换过模型 · 备选答的", "",
        "主模型这次没有响应（超时/限流/服务端故障），这一轮改用配置里的备选模型完成。"),
    reason.REASON_CONTEXT_OVERFLOW: (
        "装不进模型窗口 · 压缩后仍超限", "",
        "这一轮的上下文超出了模型声明的上下文窗口，有界压缩之后仍装不下，"
        "所以没有把请求发出去（已成立的部分照常交付）。"
        "可以调大模型的「上下文窗口」、缩短任务，或去掉附件再试一次。"),
    # 看门狗判停（`stream_idle_timeout`）：**那边没回话**，与"我们自己的时间用完了"
    # 是两件事，所以单独一档。用户要做的不是翻自己的工作，而是再发一次/查连接。
    reason.REASON_STREAM_IDLE: (
        "这一轮被中断 · 网络那头没响应", FAILED_KIND,
        "网络那头长时间没有响应，这一轮被中断了。可以再发一次；"
        "如果反复出现，看一眼网络，或者模型服务是不是连不上。"),
    journal.REASON_PARTIAL_ARTIFACTS: (
        "部分做成 · {c} 步生效，{f} 步没做成", "",
        "{c} 个动作已经生效（改动留在磁盘上），{f} 个动作没做成。"),
    journal.REASON_TOOL_FAILED: (
        "已回答 · {f} 个工具失败", "", ""),
    journal.REASON_TOOL_DENIED: (
        "已回答 · {d} 个动作被拦下", "", ""),
    journal.REASON_USER_DENIED: (
        "已回答 · 你拒绝了 {du} 个动作", "", ""),
    journal.REASON_AWAITING_USER: (
        # A6：这一格与面板持久问题行共用**同一个模板**——同一件事只许一种说法。
        SUPPLEMENTS_RETAINED_TEMPLATE, "", ""),
    journal.REASON_PENDING_PLAN: (
        "没做完 · 还有未完成项", "",
        "这一轮没有收口，还有未完成项需要你决定下一步。"),
    journal.REASON_USER_STOPPED: (
        STOPPED_STATE, "stopped", STOPPED_CONCLUSION),
    journal.REASON_FAILED: (
        "这一轮没做成", FAILED_KIND, ""),
    # D4.5-A8：「没人判过」不是「没做成」。这里的码落在 `failed` 终态，但措辞必须说清
    # 是**缺少判据**，否则用户看到的是自己并没说错的工作被判成失败。结论行点明缺什么，
    # 以及怎么补。
    #
    # 终态共五个（`harness_projection.TERMINAL_STATES`，2026-11-17 起）：
    # `completed` 独立核验通过；`failed` 没做成；`cancelled` 你让停的；
    # `budget_exhausted` 预算用尽没跑完；`delivered_unverified` 已答复交付、但没有
    # 判据核验过（第五态，只证明交付，不是"部分完成"）。
    reason.REASON_STATE_UNKNOWN: (
        UNKNOWN_CODE_STATE, "", ""),
    # W9-UX（Astra 裁决 6「交付状态与验证徽标分开」）：这一档是「**没人判过**」，不是
    # 「没做成」。修前状态行写「无法判定是否做成 · 缺少独立判据」并且配失败红——普通
    # 问答与写作**全部**被渲染成失败，用户看到的是自己的工作被判了错，而错的是界面：
    # 这一轮真的交付了东西，只是没有独立判据。现在主状态说交付，徽标说没独立核验，
    # 「没做成」留给 `REASON_FAILED` / `verification_failed` 那一档。
    reason.REASON_VERIFICATION_INCONCLUSIVE: (
        INCONCLUSIVE_STATE_TEMPLATE.format(delivery=INCONCLUSIVE_DELIVERED_WORD),
        INCONCLUSIVE_KIND,
        INCONCLUSIVE_HEADLINE),
    # 第五终态的唯一允许码（W30-N07 / 2026-12-10 拆码）：**提交里根本没有判据**，不是
    # "有判据、判据给不出结论"（上面那一格）。两档各有自己的码与自己的措辞，只有"不许被
    # 说成没做成"这一条口径同源（`UNJUDGED_CODES`）。
    #
    # 三个格各说一件事：措辞复用第五态那一句（同一屏读到的是同一句话）、档复用
    # `DELIVERED_UNVERIFIED_KIND`（中性、在 `NO_ACTION_KINDS` 里，所以不给「再跑一次」）、
    # 结论行留空（这一档不额外下任何结论）。
    reason.REASON_DELIVERED_WITHOUT_CRITERIA: (
        DELIVERED_UNVERIFIED_STATE, DELIVERED_UNVERIFIED_KIND, ""),
}


def _format(template: str, counts: _Counts) -> str:
    if not template:
        return ""
    return template.format(
        c=counts.completed, f=counts.failed, d=counts.denied_gate,
        du=counts.denied_user, u=counts.unknown, p=counts.pending,
        r=counts.rounds)


def state_text_for(code, **facts) -> str:
    """一个码的**唯一**状态行（没有计数也能取到：缺省按 0 算）。

    **缺省值是"状态未知"，不是"完成"**（D4.5-A8 开口-1）。以前这里兜底到
    `REASON_NORMAL_END`，于是任何本版本不认识的码都会渲染成成功：新增产品码时忘了写
    措辞、或面板读到更新的 Harness 写的码，用户看到的就是一个假完成。不知道就说不知道，
    原始码与补救方向见 :func:`unknown_code_detail`。
    """
    template = _TEXTS.get(str(code or ""), _TEXTS[reason.REASON_STATE_UNKNOWN])[0]
    return _format(template, _Counts(**facts))


def is_known_code(code) -> bool:
    """这个码本版本有没有措辞（空码算不认识）。"""
    return str(code or "") in _TEXTS


def kind_for(code) -> str:
    """这个码的状态行配色档（`""` / `inconclusive` / `failed` / `stopped`）。

    单独开一个读口而不是让调用方去翻 `_TEXTS`：状态行的颜色与措辞必须同源，
    两边各读一次就会漂（这正是 F05 那一批的老病根）。
    """
    entry = _TEXTS.get(str(code or ""))
    return str(entry[1]) if entry else ""


def is_failure_code(code) -> bool:
    """这个码配的是**失败**那一档吗（"这一轮没做成"只许在这一档说）。

    与 :func:`kind_for` 是同一个读口：配色档本来就回答"这一轮算不算没做成"，这里只把
    那一列翻成一个布尔，绝不另判一次。真失败（`turn_failed` / 网络那头没响应）→ ``True``；
    中性档（完成、截断、各种上限、没人判过…）→ ``False``。
    """
    return kind_for(code) == FAILED_KIND


def headline_for(code) -> str:
    """一个码的**唯一**结论行（`state_text_for` 的兄弟：同一份表的第三列）。

    为什么需要它：气泡的结论行与状态行是同一件事的两个面，而 `_TEXTS` 是唯一出处。
    调用方（`panel._show_terminal` / `harness_lane`）不许自己拼句子，否则"没人判过"
    这一档又会分裂成两种说法。认不出的码不编句子（空串 = 不加结论行）——那时说的是
    状态行那句「状态未知」，加一句人话就等于替未知下结论。
    """
    entry = _TEXTS.get(str(code or ""))
    return _format(entry[2], _Counts()) if entry else ""


def conclusion_for(code) -> str:
    """一个码在**历史气泡结论行**上的那句话（**唯一出处**：`harness_history_ui` 读它）。

    取表里**一行**那句（第一列），也就是状态行 / 后台通知 / 任务卡上的同一个字面。为什么
    不是第三列（`headline_for`）：那一列是"解释"——预算族三句一段，实时面板把它和
    `report.detail` 一起铺在消息格里；重开后的气泡只有一行，而且用户先前读到的就是通知与
    状态行上那句短话。两处措辞不同但不矛盾（第三列是第一列的展开，结论方向一致），
    而"重开之后说成另一件事"——修前那句「这一轮没做成」——才是这一批要消灭的假话。

    判档与措辞在这一份表里各有一个读口，调用方不许自己拼：
    算不算没做成 → :func:`is_failure_code`（= :func:`kind_for`）；说什么 → 本函数。
    """
    return state_text_for(code)


#: "**没人判过**"这一族的两个码。它们是**两个码**（各自的终态、各自的措辞、各自的
#: 原始码），这一个集合只回答"该不该按中性收口"——不是身份合并：
#: * `turn_verification_inconclusive`：**有**判据、判据自己给不出结论（四值是 `failed`）；
#: * `turn_delivered_without_criteria`：提交里**根本没有**判据（第五终态
#:   `delivered_unverified`）。
#: 两档共用的是"不许被说成没做成"这一条纪律，不是它们的原因码。
UNJUDGED_CODES = frozenset({
    reason.REASON_VERIFICATION_INCONCLUSIVE,
    reason.REASON_DELIVERED_WITHOUT_CRITERIA,
})


def is_inconclusive(code) -> bool:
    """这个码是不是"**没人判过**"那一族（该按中性收口、不许说成没做成）。

    读口只在这里：状态行、气泡节点前缀与问题行都必须同源。它回答的是**口径**，不是
    身份——身份就是码本身（`:data:`UNJUDGED_CODES` 里那两个码互不相同，见那一处的
    说明）。它也不是第五个终态：终态由投影的 `terminal_state` 说。
    """
    return str(code or "") in UNJUDGED_CODES


def inconclusive_state(*, delivered: bool) -> str:
    """「没人判过」那一档的主状态（取 `INCONCLUSIVE_*_WORD` 当前常量值）。

    `delivered` 的判据只有一条：**这一轮动过东西**（工具调用条数 > 0，来自事件事实）。
    没动过东西的那一轮说「已回复」——两句话都不冒充做成，也都不像失败。
    """
    word = INCONCLUSIVE_DELIVERED_WORD if delivered else INCONCLUSIVE_ANSWERED_WORD
    return INCONCLUSIVE_STATE_TEMPLATE.format(delivery=word)


# ---------------------------------------------------------------- 第五终态（W30-N07）
#
# 2026-11-17 起 Harness 有第五个终态 `delivered_unverified`：**答复已交付、没有任何
# 独立判据判定过**（`evidence/45/H0-W30-N07-DELIVERED-UNVERIFIED-RULING-2026-11-17.md`）。
# 它与上一条 `verification_inconclusive`（四值仍是 `failed`）不是同一件事，所以措辞
# 也必须分开：那一档说的是"这一轮没能被判定"，这一档说的是"**答复已经给你了**"。
#
# 一句话两条纪律：
# * **只证明交付**：不许出现「完成 / 做完了 / 通过」这类关于工作本身的断言；
# * **不造假验证阶段**：没有 `verification_started` 就没有"正在验证 / 验证结束"，
#   所以这里一个阶段词都不写。
# 那一句字面量在 `_TEXTS` 上面的常量区（`DELIVERED_UNVERIFIED_STATE`）：表里那一行要读它，
# 所以它必须定义在表之前——同一句话不许有两个出处。
#: 同一句话的详情（状态行 tooltip / 问题行 detail）：只陈述本轮交付事实，
#: 不把验收责任推给用户（`AGENTS.md`：缺少判据是产品事实，不是用户的作业）。
DELIVERED_UNVERIFIED_DETAIL = "这一轮直接给出了答复，没有另外执行检查。"
#: 原始原因码那一段的抬头（排查要能读到 Harness 原话，但它不该是第一行）。
DELIVERED_UNVERIFIED_RAW_TITLE = "Harness 原话（排查用）："


def delivered_unverified_state() -> str:
    """第五终态的主状态那一句（**唯一出处**：状态行、气泡结论行、任务卡片共用）。"""
    return DELIVERED_UNVERIFIED_STATE


def delivered_unverified_detail(harness_codes=()) -> str:
    """第五终态的详情：中文可操作句在前，Harness 原话（码 + detail）原样排在后面。

    原话一条不丢的理由与 `pending_items_detail` 同一条：这一段是排查入口，而 tooltip
    在触屏/触控板上基本不出现，所以它不许是用户读到的第一行。
    """
    parts = [DELIVERED_UNVERIFIED_DETAIL]
    raw = []
    for entry in harness_codes or ():
        row = dict(entry) if isinstance(entry, dict) else {}
        code = str(row.get("code") or "")
        detail = str(row.get("detail") or "").strip()
        if not code:
            continue
        raw.append(f"{code}：{detail}" if detail else code)
    if raw:
        parts.extend([DELIVERED_UNVERIFIED_RAW_TITLE, *raw])
    return "\n".join(parts)


BUDGET_EXHAUSTED_STATE = "预算用完了 · 预算池已用尽"


def parent_budget_detail(harness_codes) -> str:
    parts = [headline_for(reason.REASON_PARENT_BUDGET_EXHAUSTED)]
    raw = [entry["detail"] for entry in harness_codes
           if entry.get("detail") and entry.get("code") == "budget_parent_exhausted"]
    if raw:
        parts.extend([DELIVERED_UNVERIFIED_RAW_TITLE, *raw])
    return "\n".join(parts)


def unknown_code_detail(codes=()) -> str:
    """"认不出这个码"的可操作那句话（tooltip / 通知正文的补充）。

    `codes` 是**原始**原因码（能拿到就给，拿不到就是空）；原文必须出现，否则用户/维护者
    没有任何线索可查——那正是这一批要消灭的那种"沉默"。
    """
    seen: list[str] = []
    for entry in codes or ():
        code = (str((entry or {}).get("code") or "") if isinstance(entry, dict)
                else str(entry or ""))
        if code and code not in seen:
            seen.append(code)
    if not seen:
        return UNKNOWN_CODE_DETAIL_MISSING
    return UNKNOWN_CODE_DETAIL_TEMPLATE.format(codes="、".join(seen))


def _detail(code, counts: _Counts, folded) -> str:
    """tooltip 里那份依据：只说已经数出来的事实，不猜原因。"""
    parts = []
    if counts.completed or counts.failed or counts.unknown:
        parts.append(
            f"已生效 {counts.completed} 步 · 没做成 {counts.failed} 步"
            f" · 结果未知 {counts.unknown} 步")
    if counts.denied_user:
        parts.append(f"你拒绝了 {counts.denied_user} 个动作")
    if counts.denied_gate:
        parts.append(f"被拦下 {counts.denied_gate} 个动作")
    if counts.pending:
        parts.append(f"{counts.pending} 条补充没有进入本轮请求（原样保留，不会自动重发）")
    if folded is not None and folded.workspace_changed:
        parts.append("工作区或权限变过：旧路径不能再按现在的权限解释")
    if code == journal.REASON_ROUNDS_EXHAUSTED and counts.rounds > 0:
        parts.append(f"工具调用已经跑了 {counts.rounds} 轮")
    return "\n".join(parts)


def _recovery_code(folded) -> str:
    """本轮写下的**恢复类**事实（D5 压缩重试 / D6 换备选），没有就是空串。

    只认 `terminal_reason.RECOVERY_CODES` 这一档：`TurnFold.generation_code` 里还可能是
    旧记录留下的读侧码（`journal_*` 一类），那些一律当"没有"，与
    `derive_termination` 的过滤同一条纪律。
    """
    code = str(getattr(folded, "generation_code", "") or "")
    return code if code in reason.RECOVERY_CODES else ""


def _drop_late_cancel(folded):
    """取消晚于生成终态时，把 `stopped_by_user` 收回：这一轮**已经答完**了。

    `TurnFold.stopped_by_user` 的判据是 ``cancel_requested and terminal in ("", stopped)``，
    而 `terminal` 是**交付**终态（GUI 确认写盘之后才有）。于是"回答已经生成完、GUI 还没
    处理就按了停止"这一种会被说成「已停下」——用户手里的回答是完整的，这句话是假话，
    而且判据本身依赖"交付确认有没有先落盘"的时序（同一现场两种说法）。生成侧的事实
    （`generation_terminal == completed`）已经说了答完，就以它为准。
    """
    if (folded is not None and getattr(folded, "stopped_by_user", False)
            and str(getattr(folded, "generation_terminal", "") or "")
            == journal.OUTCOME_COMPLETED):
        return replace(folded, stopped_by_user=False)
    return folded


def report_for(folded, requested="completed", *, pending_supplements=None) -> TerminalReport:
    """→ :class:`TerminalReport`：读侧**唯一**的入口（一次 fold，一处派生）。"""
    folded = _drop_late_cancel(folded)
    code, outcome = journal.derive_termination(
        folded, requested, pending_supplements=pending_supplements)
    if code == journal.REASON_NORMAL_END:
        # D5/D6：`derive_termination` 的阶梯只认生成侧的那几档码，恢复类事实（"压缩后
        # 才答成 / 换了模型才答成"）在**这里**归类。只在"没有任何更具体事实"时才顶上来
        # ——失败/停止/截断/工具侧事实永远优先（优先级与 `TERMINATION_ORDER` 一致）。
        code = _recovery_code(folded) or code
    counts = _counts(folded, pending_supplements)
    state_template, kind, headline = _TEXTS.get(
        code, _TEXTS[journal.REASON_NORMAL_END])
    if outcome == journal.OUTCOME_FAILED and not kind and not is_inconclusive(code):
        # 四值判了失败时状态行必须是失败配色（降级成功仍是中性色）。
        # W9-UX：**「没人判过」除外**——它落在失败四态里只是契约封闭的结果，界面说
        # 的是"已交付/已回复 + 未独立核验"，配失败红就是把用户的工作判成出错。
        kind = FAILED_KIND
    return TerminalReport(
        code=code,
        outcome=outcome,
        state_text=_format(state_template, counts),
        kind=kind,
        headline=_format(headline, counts),
        detail=_detail(code, counts, folded),
    )


# ---------------------------------------------------------------- 终态裁决（D3/P2）
#: 没有回合流水（读不到 / 这一轮没装配）：**不许**说做成，只能说"回复已保存"。
NO_EVIDENCE_STATE = "没有回合流水 · 无法确认这一轮做成了"
#: 交付确认回来说的不是 completed（生成侧没写成 completed / 交付记录缺）：同样不算做成。
UNCONFIRMED_STATE = "交付未确认 · 这一轮不能算做成"
#: 回复已经生成、写盘屏障还没回来：**只能说这句**（"完成"要等磁盘确认之后）。
SAVING_STATE = "回复已生成 · 正在保存"

#: 能叫「做成」的终止码：干净收口、两种恢复（"换条路答成了"）、"这一轮做完了但用户的
#: 补充没随请求发出"，以及**工具事实**——工具失败是否算没做成由
#: `TurnSettle.tool_block`（`turn_journal.unresolved_tool_failures`，与 headless 同一份）
#: 决定：同 operation 明确复测通过就洗白，累计审计数照旧保留。
#: **默认不成功**是刻意的：将来新增一个码不会悄悄变成"完成了"；截断/降级/拒绝/未收口不在表里。
SUCCESS_CODES = frozenset({
    journal.REASON_NORMAL_END,
    journal.REASON_AWAITING_USER,
    journal.REASON_TOOL_FAILED,
    journal.REASON_PARTIAL_ARTIFACTS,
    reason.REASON_CONTEXT_RECOVERED,
    reason.REASON_MODEL_FALLBACK,
})


@dataclass(frozen=True)
class TurnVerdict:
    """一轮的**最终裁决**（通知载荷也用它：同一份结论不另算一次）。"""

    outcome: str = ""
    code: str = ""
    ok: bool = False
    #: 这一轮最终该显示的那句话（状态行与通知同一份措辞）
    state_text: str = ""
    #: 报告自己那句话（空串 = 报告没 claim"完成"）：只有它才会在裁决改口时被替换掉，
    #: 且替换时保留后面那些仍然成立的事实（"· N 条补充未生效"之类）。
    claimed_text: str = ""


@dataclass(frozen=True)
class TurnSettle:
    """一轮的**终态裁决**：任务终态与桌宠镜像都由同一份折叠事实派生（D3/P2）。

    为什么需要它：provider 报 `completed` 只说明"生成结束了"，不说明这一轮**做成**了
    ——工具失败没有同 operation 的后续成功、输出被截断、轮数/时间到、planner 降级、
    证据不完整，任何一条都还在，就不许报成功；回复没能确认落盘更不许。旧实现是在
    `_on_finished` 里无条件"任务完成 + 桌宠庆祝"，这两句话都没有依据。

    另一条纪律是**时机**：终态一旦落地就再也改不动（`JobRegistry` 的终态不可变，
    内核设计如此），所以裁决只能等 `_confirm_delivery` 的写盘屏障结算之后落地。
    :meth:`finish` 因此是这条链上**唯一**的落地处，`JobRegistry` 的改写在它之外不存在。
    """

    report: TerminalReport
    job: object = None
    summary: str = ""
    #: 有没有可读的折叠事实：`False`（读不到流水 / 这一轮没装配）时**不许**说做成。
    known: bool = True
    #: 未解决的工具失败判据码（`turn_journal.unresolved_tool_failures` 的第二项，
    #: ``""`` = 工具侧干净）。与 headless 退出码同一份，两处不可能各判一套。
    tool_block: str = ""
    #: 面板的两个接缝：结算任务终态（`_settle_turn_job`）与终态落地
    #: （桌宠镜像 + 状态行：只认它自己那一轮，详见面板的 `_publish_turn_result`）。
    settle_job: Callable[..., bool] | None = None
    publish: Callable[["TurnVerdict"], bool] | None = None

    def outcome(self, *, failed: bool = False, resolved: str = "",
                code: str = "") -> str:
        """最终四值：**写盘失败 > 证据缺失 > 未解决的工具失败 > 交付码 > 交付判定 > 生成判定**。

        `resolved`/`code` 是 `journal.confirm_delivery` 回来的那一对：`resolved` 可能比面板
        以为的 `completed` 更保守（生成侧没写成 completed / 交付记录缺），`code` 可能直接
        说"截断/降级/拒绝/未收口"——**两个都参与裁决**，否则交付侧的事实就白记了。
        """
        if failed or not self.known or self.tool_block:
            return journal.OUTCOME_FAILED
        if str(code or "") and str(code) not in SUCCESS_CODES:
            return journal.OUTCOME_FAILED
        value = str(resolved or "") or str(self.report.outcome or "")
        return value if value in journal.OUTCOMES else journal.OUTCOME_FAILED

    def ok(self, *, failed: bool = False, resolved: str = "", code: str = "") -> bool:
        """能不能叫"做成"：**干净收口 + 交付已确认**，其余一律算失败。"""
        return (self.outcome(failed=failed, resolved=resolved, code=code)
                == journal.OUTCOME_COMPLETED and self.report.code in SUCCESS_CODES)

    def state_text(self, *, failed: bool = False, resolved: str = "",
                   code: str = "") -> str:
        """这一轮最终该显示的那句话（状态行/通知同一份）：失败说得住的那一句。"""
        if failed:
            return SAVE_FAILED_STATE
        if not self.known:
            return NO_EVIDENCE_STATE
        if str(code or "") and str(code) not in SUCCESS_CODES:
            # 内部码（`journal_*`）没有用户措辞，不许借 `state_text_for` 的兜底说"完成"。
            return state_text_for(code) if code in _TEXTS else UNCONFIRMED_STATE
        if self.outcome(resolved=resolved, code=code) != journal.OUTCOME_COMPLETED:
            return UNCONFIRMED_STATE
        return self.report.state_text

    def error(self, *, failed: bool = False, resolved: str = "",
              code: str = "") -> str:
        """失败那一格的原因：交付失败说交付，没证据说没证据，其余用状态行那句结论。"""
        if self.tool_block:
            return self.report.state_text or self.tool_block
        return self.state_text(failed=failed, resolved=resolved, code=code)

    def final_code(self, ok: bool, code: str = "") -> str:
        """通知用的原因码：做成就是正常结束（不必再提已经洗白的旧失败），否则取最具体的
        那一条——交付侧写下来的码优先，它比生成侧的结论更晚、更接近用户手里的东西。"""
        if ok:
            return ""
        return str(code or "") if str(code or "") in _TEXTS else self.report.code

    def finish(self, *, failed: bool = False, resolved: str = "",
               code: str = "") -> "TurnVerdict":
        """结算：任务终态与桌宠镜像**同源、同刻**。返回这一轮的最终裁决。

        没有 job 句柄（注册表不可用/活动任务已满）时**不碰注册表**：`record=None` 在面板
        那边是"结算当前那一轮"，而自动 follow-up 可能已经登记了自己的 job——拿 None 去结算
        会把**下一轮**的任务提前收口。
        """
        strict = self.outcome(failed=failed, resolved=resolved, code=code)
        ok = (strict == journal.OUTCOME_COMPLETED
              and self.report.code in SUCCESS_CODES)
        shown_text = self.state_text(failed=failed, resolved=resolved, code=code)
        if self.settle_job is not None and self.job is not None:
            self.settle_job("done" if ok else "failed", summary=self.summary,
                            error="" if ok else self.error(
                                failed=failed, resolved=resolved, code=code),
                            record=self.job)
        # 用户可见的收口：工具侧没洗白时说的是"已回答 · N 个工具失败"，不是笼统的"没做成"。
        shown = strict
        if (not ok and self.known and not failed and self.tool_block
                and strict == journal.OUTCOME_FAILED):
            shown = self.report.outcome or strict
        verdict = TurnVerdict(outcome=shown, code=self.final_code(ok, code), ok=ok,
                              state_text=shown_text,
                              claimed_text=(self.report.state_text if self.report.code
                                            == journal.REASON_NORMAL_END else ""))
        if self.publish is not None:
            self.publish(verdict)
        return verdict


def settle_for(folded, job=None, summary: str = "", pending=None, *,
               settle_job=None, publish=None) -> TurnSettle:
    """→ 这一轮的终态裁决（读侧唯一入口：与状态行/结论行同一份 `report_for`）。

    ``pending`` 是"提出了但没随任何请求发出去的补充条数"，与状态行那一份**同一个值**
    （面板结算完队列才知道，所以由调用方给；不给则按流水自己的记录算）。
    """
    known = folded is not None
    _unresolved, tool_block = (journal.unresolved_tool_failures(folded) if known else ({}, ""))
    return TurnSettle(
        report=report_for(folded, journal.OUTCOME_COMPLETED, pending_supplements=pending),
        job=job, summary=str(summary or ""), known=known, tool_block=tool_block,
        settle_job=settle_job, publish=publish)


def rewrite_head(text, verdict) -> str:
    """把状态行的**主结论那一句**换成最终裁决那句；附加事实与专用文案原样保留。

    认两种开头：``SAVING_STATE``（交付还没回来）与 ``verdict.claimed_text``（报告自己
    那句，通常就是「完成」）。「保存失败 · 窗口已保留」是另一件事的专用文案，一个字
    都不动。返回空串 = 不用改（不是这两种开头，或者换完还是一样）。
    """
    text = str(text or "")
    if verdict is None or not verdict.state_text:
        return ""
    if text.startswith(SAVE_FAILED_STATE):
        return ""
    for head in (SAVING_STATE, getattr(verdict, "claimed_text", "")):
        if head and (text == head or text.startswith(f"{head} · ")):
            if head == verdict.state_text:
                return ""
            return verdict.state_text + text[len(head):]
    return ""


def finish_settle(settle, *, failed: bool = False, resolved: str = "",
                  code: str = ""):
    """结算一轮；``settle`` 为 ``None``（没有裁决：失败/停止/旧路径）时什么都不做。"""
    if settle is None:
        return None
    return settle.finish(failed=failed, resolved=resolved, code=code)


# ---------------------------------------------------------------- 终态正文标记（落盘 ↔ 重开）
#
# 失败/停止是**四个状态里唯一会被重新读出来**的两档：正常完成不留标记（`_on_finished`
# 只写正文），所以"正文里没有标记"= 做完了。标记因此是这两档终态在**会话正文里**的
# 拼写，而正文会跨进程活很久（重开、换会话、下一轮进模型上下文）。
#
# 为什么写侧（`terminal_body`）与读侧（`terminal_state_of` / `terminal_reason_in`）住在
# 同一个模块：任何一侧单独改一个字，重开后的失败轮就会被画成一条正常完成的回复——那是
# 用户最难发现的一类造假（他看到的是一条"答完了"的记录，实际那一轮什么都没做完）。
# 放在面板里时这两侧隔着几千行，改动很容易只落到一边。
#
# 为什么标记是字面量而不是导入 `cards.STATE_*`：这几句是**用户读到的中文**（进正文、
# 进历史），不是状态机的取值；`terminal_state_of` 把标记翻回状态时走 `kind_for`（下表
# 那一列），与状态行配色、气泡状态共读同一份表，不新造第二份状态词表。

#: 失败那一轮的正文标记。
TERMINAL_FAILED_MARK = "（本轮失败，未完成）"
#: 用户按停止那一轮的正文标记。
TERMINAL_STOPPED_MARK = "（本轮已按用户要求停下，未完成）"
#: 标记后面接原因用的分隔（写侧与读侧**只有**这一处拼写）。
_REASON_PREFIX = "原因："


def terminal_state_of(text: str) -> str:
    """从（落盘或屏上）正文认出终态：失败/停止 → 消息格状态，正常回复 → 空串。

    kind 从 :func:`kind_for` 取而不是写死 "failed"/"stopped"：那一列同时供状态行配色与
    气泡状态使用，两边共读一份表才不会漂。这里**不** import `cards`——`cards` 反向依赖
    本模块，那条 import 会成环。
    """
    value = str(text or "")
    if TERMINAL_FAILED_MARK in value:
        return kind_for(reason.REASON_FAILED)
    if TERMINAL_STOPPED_MARK in value:
        return kind_for(reason.REASON_USER_STOPPED)
    return ""


def terminal_body(partial: str, mark: str, reason_text: str = "") -> str:
    """终态正文：已经流出来的半截正文照留，后面接一句"这轮没做完"的标记。

    只吃**正文文本**（不吃气泡）：读控件是界面层的事，本模块不 import Qt，也就不该知道
    "半截正文放在哪个控件上"。有半截就接在它后面，一个字都不重写——用户已经看到的正文
    必须仍是原样。
    """
    partial = str(partial or "").strip()
    note = (f"{mark}{_REASON_PREFIX}{reason_text}" if str(reason_text or "").strip()
            else mark)
    return f"{partial}\n\n{note}" if partial else note


def terminal_reason_in(content: str, mark: str) -> str:
    """从落盘正文里把"（本轮失败，未完成）原因：xxx"的原因摘出来（没有就是空串）。

    从**后**往前找：正文是追加写的，最后一条标记才是这一轮真正的终态；前面那些标记属于
    更早的轮次（同一段会话里的上一条失败回答）。
    """
    for line in reversed(str(content or "").splitlines()):
        text = line.strip()
        if not text.startswith(mark):
            continue
        rest = text[len(mark):].strip()
        if rest.startswith(_REASON_PREFIX):
            return rest[len(_REASON_PREFIX):].strip()
        return ""
    return ""
