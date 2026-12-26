# -*- coding: utf-8 -*-
"""斜杠命令内核（C1）：命令声明表 + 输入解析 + 候选过滤 + 执行派发。

**这层解决什么**：主流编码代理都有 `/` 命令，而肥鱼助手的输入框只有"发一句话"一种
语义。要加命令，最省事的写法是在面板里 `if text.startswith("/new")` 一路 if 下去——
那条路有三个必然结局：命令散落在界面代码里（加一条要改面板）、解析规则只有一份在
`keyPressEvent` 里（换个入口就漂移）、文案与危险级别无处可查。所以本模块把命令做成
**可读的声明表 + 一个纯函数解析器**，界面只负责"弹候选 / 涂高亮 / 调 invoke"。

**四条硬纪律**（每条都有 `tests/test_assistant_slash_commands.py` 的用例钉住）：

1. **只有输入开头的斜杠才算命令。** 正文里出现斜杠的合法文本极多：`D:/proj/a/b`、
   `http://x/y`、`/a+/g` 正则、多行粘贴的第二行 `/new`。判据是"去掉前导空白后第一个
   字符是不是斜杠"，而不是"文本里有没有斜杠"。判错这一条不是体验问题，是**吃掉用户
   输入**。
2. **认不出与认错分开处理。** 未知命令 `kind=unknown`：不执行、不切参数、原文逐字
   保留、给一句能照着改的提示（能指出最像的那条）。绝不猜一个相近命令去跑。
3. **危险动作带确认话术。** `/clear` 这类"会丢内容"的命令在**内核层**就必须带确认
   问句（:attr:`CommandSpec.confirm`），`invoke` 默认只回确认态、回调一次都不跑。
   快捷入口（`/clear` + 回车）因此绕不过确认。
4. **本层零 Qt、零面板。** 渲染数据要能脱离 Qt 单测（纯 dataclass），执行回调由调用方
   用 :meth:`CommandRegistry.bind` 注入。`import pet.assistant.commands` 之后
   `PySide6` 与 `pet.assistant.panel` 都不该出现在 `sys.modules` 里（有子进程用例）。

**为什么回调不在声明表里**：声明表要在没有面板的进程里可读（单测、将来的设置页
预览、文档生成），而回调必然攥着面板实例。把回调塞进 `CommandSpec` 会让这张表
变成"必须先有窗口才能 import"的东西——那正是本层要避免的耦合。所以声明与接线
分离：`:data:`BUILTIN_SPECS` 只描述命令，`bind` 才把它接到界面上；
:meth:`CommandRegistry.unbound` 如实说出"哪些还没接上"。

**界面接线在下一层**（C2，2026-10-31）：输入框的按键事件、候选面板控件、键盘上下选
落在 `pet/assistant/panel.py`（`_handle_command_text` / `_sync_slash_palette` /
`eventFilter`）与 `pet/assistant/slash_palette.py`（候选面板本身）。本模块仍然是**零 Qt、
零面板**的：面板只调 :meth:`CommandRegistry.parse` / :meth:`CommandRegistry.suggest` /
:meth:`CommandRegistry.invoke`，再用 :func:`render_help` 取帮助正文——它不认识任何控件。

**必填参数与面板分工**：`ARG_REQUIRED` 命令缺参时 `invoke` 返回
:data:`STATUS_NEEDS_ARGUMENT`（未执行，:attr:`CommandOutcome.text` 保留原文）；声明
``usage_on_missing=True`` 的命令（`/btw`、`/remember`）仍由 handler 给出本地用法提示。
候选面板 Enter 对必填参数的候选应只补全（:attr:`CommandSpec.completion_text`）不发送、
以及收到 `STATUS_NEEDS_ARGUMENT` 时保留输入区原文，这两处接线在 `panel.py`；本内核只
提供结局与接口。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

#: 斜杠：ASCII 与中文全角（后者是中文输入法下打出来的同一符号）。
SLASH = "/"
FULLWIDTH_SLASH = "\uff0f"
SLASHES = (SLASH, FULLWIDTH_SLASH)

#: 引号字符：只作词的首尾定界，**不是**转义体系（见 :func:`split_arguments`）。
QUOTE_CHARS = ('"', "'")

#: 输入被解析成的四态。
KIND_PLAIN = "plain"       #: 不是命令：原样文本（直接发送）
KIND_COMMAND = "command"   #: 认得的命令
KIND_UNKNOWN = "unknown"   #: 斜杠开头但不认得（不执行、不发送、保留原文）
KIND_BARE = "bare"         #: 只有斜杠（+空白）：弹候选，不执行

KINDS = (KIND_PLAIN, KIND_COMMAND, KIND_UNKNOWN, KIND_BARE)

#: 一次 `invoke` 的结局（界面按它决定说哪句话，不需要再猜）。
STATUS_SKIPPED = "skipped"              #: 不是命令，调用方按普通文本处理
STATUS_INCOMPLETE = "incomplete"        #: 只打了斜杠：弹候选
STATUS_UNKNOWN = "unknown"              #: 没有这条命令
STATUS_UNBOUND = "unbound"              #: 有这条命令，但还没接上执行入口
STATUS_UNAVAILABLE = "unavailable"      #: 接上了，但**现在**用不了（`available(state)` 说的）
STATUS_NEEDS_ARGUMENT = "needs_argument"  #: 必填参数没给：未执行，原文保留
STATUS_NEEDS_CONFIRM = "needs_confirm"  #: 危险动作，等用户确认
STATUS_EXECUTED = "executed"            #: 真的执行了
STATUS_FAILED = "failed"                #: 回调抛异常（已收成一句话）

STATUSES = (
    STATUS_SKIPPED, STATUS_INCOMPLETE, STATUS_UNKNOWN,
    STATUS_UNBOUND, STATUS_UNAVAILABLE, STATUS_NEEDS_ARGUMENT,
    STATUS_NEEDS_CONFIRM, STATUS_EXECUTED, STATUS_FAILED,
)

#: 危险级别。三档都要有中文标签（界面直接显示，不许是死字段）。
DANGER_SAFE = "safe"                #: 只读：不改现有内容
DANGER_WRITE = "write"              #: 会改动：能撤回，但真的动了
DANGER_DESTRUCTIVE = "destructive"  #: 会丢内容：必须二次确认
DANGERS = (DANGER_SAFE, DANGER_WRITE, DANGER_DESTRUCTIVE)
DANGER_LABELS = {
    DANGER_SAFE: "只读",
    DANGER_WRITE: "会改动",
    DANGER_DESTRUCTIVE: "会丢内容",
}

#: 危险命令确认卡的**逐命令文案**：(标题, 补充一句风险说明, 没照做时的回执)。
#:
#: 与 `CommandSpec.confirm` 的分工：那句"确定清空吗"属于**命令语义**，跟着声明行走；
#: 这三句属于"这张卡怎么自我介绍"与"用户点了取消之后该听到哪句话"，按命令名一张表。
#: 两处都在本模块——零 Qt、零面板，面板只按命令名取，不自己拼句子：同一个危险动作在
#: 确认卡、回执、状态行三处说法不同，正是这一层要挡住的漂移。
CONFIRM_PRESENTATION = {
    "clear": (
        "清空当前对话",
        "只清空现在这一段；历史里的其它会话不受影响。",
        "没有清空，这段对话还是原样",
    ),
    "undo": (
        "撤回这一轮",
        "只撤回这一轮改过的文件；恢复之前会先核对它们还是不是这一轮写出来的。",
        "没有撤回，文件还是原样",
    ),
}


def confirm_presentation(command: str) -> tuple:
    """→ 这张确认卡的 ``(标题, 补充说明, 取消回执)``；没登记的命令取一句通用文案。"""
    return CONFIRM_PRESENTATION.get(
        str(command or ""),
        ("确认执行", "", "没有执行，内容还是原样"),
    )

#: 参数档：`/new` 一个参数都不吃、`/model` 可带可不带、将来有非带不可的命令。
ARG_NONE = "none"
ARG_OPTIONAL = "optional"
ARG_REQUIRED = "required"
ARG_MODES = (ARG_NONE, ARG_OPTIONAL, ARG_REQUIRED)

#: 命令分组：**稳定值**，候选与 `/help` 共用这一份来源（K3.1 后续只消费，不另造分组）。
GROUP_LOCAL_CONTROL = "本地控制"
GROUP_CONVERSATION = "会话"
GROUP_TASK = "任务"
GROUP_AUXILIARY = "辅助"
GROUPS = (GROUP_LOCAL_CONTROL, GROUP_CONVERSATION, GROUP_TASK, GROUP_AUXILIARY)

#: 命令名字形：ASCII 小写词（大小写折叠在解析层做，声明里只留一种写法）。
_NAME_RE = re.compile(r"[a-z][a-z0-9_-]*")

#: 候选面板默认最多几条。**内核不截断**（默认 None）：静默截断会造出"命令明明存在
#: 却搜不到"这种更难查的故障，显示几条是界面自己的决定，由它传 limit。
DEFAULT_CANDIDATE_LIMIT: int | None = None

#: 匹配档位（数值只用于排序，档与档之间不许并列混淆）。
_SCORE_EXACT_NAME = 100
_SCORE_EXACT_WORD = 90     #: 中文标题 / 别名全等
_SCORE_PREFIX_NAME = 80
_SCORE_PREFIX_WORD = 70
_SCORE_IN_NAME = 60
_SCORE_IN_WORD = 50
_SCORE_SUBSEQ_NAME = 30
_SCORE_SUBSEQ_WORD = 20


# --------------------------------------------------------------------------- 声明


#: `/new` 忙时那句话——**只有这一份**。
#:
#: 用户会在三个地方读到它：细头「新对话」按钮的 tooltip（`panel._sync_header_actions`）、
#: `/new` 执行后的状态行（回调返回值），以及候选面板里被灰掉的那一行的第二行
#: （`Candidate.disabled`）。两处各写一句的后果是漂移——同一件事两个说法。
#: 所以 `panel.BUSY_NEW_SESSION_REASON` **指向这一个**（不是反过来：内核不许认识面板）。
BUSY_NEW_SESSION_REASON_COPY = "这一轮还在运行：先按「停止」或等它结束，才能新建对话"

#: 其余「忙时不能做」的声明式理由（候选灰显与回调拒绝共用这一句）。
BUSY_RESUME_REASON_COPY = "这一轮还在运行：先按「停止」或等它结束，才能恢复会话"
BUSY_COMPACT_REASON_COPY = "这一轮还在运行：先按「停止」或等它结束，才能压缩会话"

#: 没有对应运行时的命令统一用这一句（候选/帮助灰显与回调回执同源）。
RUNTIME_DISABLED_REASON = "运行时未启用"


@dataclass(frozen=True)
class CommandState:
    """一次「现在能不能用」判定需要的**全部**事实（调用方填，内核只读）。

    刻意做成纯 dataclass 而不是面板对象：判定函数因此不 import Qt、不认识面板，
    可以脱离界面单测（本模块的用例跑得比建窗快两个量级）。

    **字段为什么只有 `busy`**：这里只收"从面板实时状态就能常数时间算出来、且今天
    真有一条命令在判"的东西。取证（`.scratch/wave3/P9-COMMANDS-AND-AVAILABILITY.md`
    §3.2-1）列了六个候选字段，其余五个逐个被驳回，理由都不是"以后可能用得上"：

    * `session_empty` —— 与 `/clear` 的 `_precheck_clear` 判的是同一件事。搬到这里就是
      **两处真源**，而预检那一份必须在确认卡之前跑（忙时/空对话不弹卡），所以那一条
      留在预检里，这里不复制；
    * `has_user_turn` / `has_last_reply` —— `/retry` 的两句话是**执行结论**（「还没有可以
      重发的上一句」），不是"这条命令现在不能用"。灰掉它等于让用户以为命令不存在；
    * `undoable` / `plan_state` —— 都要**读盘**（`turn_rewind` / `plan_mode.state_of`，
      后者实测中位 0.33 ms）。`suggest` 是每个字符都会跑的第二热点，一个字节都付不起。

    **边界（不许混）**：本结构喂给 `CommandSpec.available`，判的是"灰不灰"；能不能办成
    （空对话？没有可撤的快照？）由 `panel._confirm_prechecks` 在用户真动手时判。
    """

    busy: bool = False


def _available_always(_state: CommandState) -> str:
    """默认钩子：什么时候都能用（返回空串 = 能用；非空 = 不能用的那句人话）。"""
    return ""


#: 默认可用性钩子（除 `/new` 外全部声明都指向这**同一个**函数 ⇒ `frozen` 的
#: `__eq__`/`__hash__` 按同一性比较，既有取值不受影响）。
_AVAILABLE_ALWAYS = _available_always


def _available_when_idle(state: CommandState) -> str:
    """`/new` 的钩子：这一轮还在跑就不能开新对话（与细头按钮同一句话）。"""
    return BUSY_NEW_SESSION_REASON_COPY if state.busy else ""


def _available_resume_when_idle(state: CommandState) -> str:
    return BUSY_RESUME_REASON_COPY if state.busy else ""


def _available_compact_when_idle(state: CommandState) -> str:
    return BUSY_COMPACT_REASON_COPY if state.busy else ""


def _available_runtime_disabled(_state: CommandState) -> str:
    """仓库没有对应运行时：始终按统一原因禁用，不伪造执行。"""
    return RUNTIME_DISABLED_REASON


@dataclass(frozen=True)
class CommandSpec:
    """一条命令的**声明**（不可变，不含任何回调）。

    ``title`` 既是面板上显示的中文名，也是可输入的别名（用户打 `/新对话` 直接命中）；
    ``aliases`` 是额外写法。所有词（name / title / aliases）都参与前缀与模糊匹配，
    且全注册表内不许重名——重名会让"谁先注册谁生效"变成隐性规则。

    ``available`` 是**声明式可用性**（2026-10-31 SLASH-3）：一个纯函数，入参是
    :class:`CommandState`，返回空串表示"现在能用"，非空表示"现在用不了，这是原因"。
    它判的是"灰不灰"，不取代 `confirm` 与面板的 `_confirm_prechecks`（"办不办得成"）。
    钩子必须纯：不读盘、不发网络、无副作用——它会在每个字符的候选过滤里被调用。

    ``group`` 是稳定分组（:data:`GROUPS` 之一），候选与 `/help` 同源消费。
    ``usage_on_missing`` 仅对 `ARG_REQUIRED` 有意义：为 True 时缺参仍调用 handler 取
    本地用法提示（`/btw`、`/remember`），结局仍是 `STATUS_NEEDS_ARGUMENT`；默认 False
    时内核直接拒绝，不调用回调。
    """

    name: str
    title: str
    summary: str
    aliases: tuple[str, ...] = ()
    argument_mode: str = ARG_NONE
    argument_hint: str = ""
    danger: str = DANGER_SAFE
    confirm: str = ""
    available: Callable[[CommandState], str] = _AVAILABLE_ALWAYS
    group: str = GROUP_AUXILIARY
    usage_on_missing: bool = False

    @property
    def label(self) -> str:
        """界面上显示的写法（带斜杠）。"""
        return SLASH + self.name

    @property
    def completion_text(self) -> str:
        """补全到输入框的写法（吃参数的命令留一个空格等用户填）。"""
        return self.label + (" " if self.takes_argument else "")

    @property
    def takes_argument(self) -> bool:
        """这条命令吃不吃参数（可选参数也算吃）。"""
        return self.argument_mode in (ARG_OPTIONAL, ARG_REQUIRED)

    @property
    def argument_required(self) -> bool:
        """参数是不是非给不可。"""
        return self.argument_mode == ARG_REQUIRED

    @property
    def words(self) -> tuple[str, ...]:
        """可输入的写法（规范名在最前，顺序即候选里"命中哪个词"的优先级）。"""
        return (self.name, self.title, *self.aliases)

    @property
    def dangerous(self) -> bool:
        """要不要二次确认（只有"会丢内容"那档要）。"""
        return self.danger == DANGER_DESTRUCTIVE


#: 初版命令集。文案口径与面板既有措辞对齐（「新对话」「历史」「任务记录」「添加文件」
#: 「停止」「重试」都是界面上已经在用的说法），改这里的字等于改用户看到的字。
BUILTIN_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec(
        name="new",
        title="新对话",
        summary="开一段新对话，现在这段留在历史里",
        aliases=("新会话", "新"),
        danger=DANGER_WRITE,
        available=_available_when_idle,
        group=GROUP_CONVERSATION,
    ),
    CommandSpec(
        name="clear",
        title="清空对话",
        summary="清空当前这段对话，之后找不回来",
        aliases=("清空",),
        danger=DANGER_DESTRUCTIVE,
        confirm="清空之后这段对话就找不回来了。确定清空吗",
        group=GROUP_CONVERSATION,
    ),
    CommandSpec(
        name="history",
        title="历史对话",
        summary="翻以前的对话，接着聊",
        aliases=("历史",),
        group=GROUP_CONVERSATION,
    ),
    CommandSpec(
        name="settings",
        title="助手设置",
        summary="改人设、权限和工具设置",
        aliases=("设置",),
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="task",
        title="任务记录",
        summary="看这一轮做了哪些动作",
        aliases=("任务", "记录"),
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="attach",
        title="添加文件",
        summary="给这句话挂上文件或图片",
        aliases=("附件", "文件"),
        argument_mode=ARG_OPTIONAL,
        argument_hint="文件路径（可以多个）",
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="stop",
        title="停止",
        summary="停掉这一轮，已经写下的留着",
        aliases=("停下",),
        danger=DANGER_WRITE,
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="retry",
        title="重试",
        summary="把上一条再发一次",
        aliases=("再试",),
        danger=DANGER_WRITE,
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="model",
        title="模型",
        summary="换模型，或看看现在用的哪个",
        aliases=("换模型",),
        argument_mode=ARG_OPTIONAL,
        argument_hint="模型名",
        danger=DANGER_WRITE,
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="undo",
        title="撤回这一轮",
        summary="把这一轮改过的文件恢复到改之前",
        aliases=("撤回", "回退", "撤销"),
        danger=DANGER_DESTRUCTIVE,
        confirm="把这一轮改过的文件恢复成改之前的样子。确定撤回吗",
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="plan",
        title="计划模式",
        summary="先交方案，你点头了再动手",
        aliases=("计划", "规划"),
        danger=DANGER_WRITE,
        group=GROUP_TASK,
    ),
    # 2026-10-31（SLASH-3）：两条新命令。位置在 `plan` 之后、`help` 之前——`/help` 是
    # 所有清单的最后一行，新命令不许把它挤到中间（既有的那条规矩）。
    # 只做这两条的理由、以及被拒的六条（`/resume` `/tasks` `/goal` `/compact` `/export`
    # `/archive`）逐条的替代与证据：`.scratch/wave3/P9-COMMANDS-AND-AVAILABILITY.md` §1.2。
    CommandSpec(
        name="remember",
        title="记住这条",
        summary="把一句话记进长期记忆（本地，不发模型）",
        # 别名**只有**「记一下」：「记住」这个词留给正文前缀「记住：…」。两个入口抢同一个
        # 词只会教坏用户（打「/记住 x」会以为走的是记忆指令，实际是个不存在的命令）。
        aliases=("记一下",),
        argument_mode=ARG_REQUIRED,
        argument_hint="要记住的内容",
        danger=DANGER_WRITE,
        group=GROUP_AUXILIARY,
        usage_on_missing=True,
    ),
    CommandSpec(
        name="workspace",
        title="工作目录",
        summary="看看这一轮的文件会写到哪、能读哪些目录",
        aliases=("工作区", "目录"),
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="effort",
        title="思考深度",
        summary="查看或切换当前模型的思考档位",
        aliases=("variant", "思考档位"),
        argument_mode=ARG_OPTIONAL,
        argument_hint="list 或档位名",
        danger=DANGER_WRITE,
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="mode",
        title="运行模式",
        summary="查看或切换当前权限模式",
        aliases=("权限模式",),
        argument_mode=ARG_OPTIONAL,
        argument_hint="plan、build、edit 或 yolo",
        danger=DANGER_WRITE,
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="resume",
        title="恢复会话",
        summary="回到当前工作区最近或指定的会话",
        aliases=("continue", "继续对话"),
        argument_mode=ARG_OPTIONAL,
        argument_hint="会话编号（省略为当前工作区最近一条）",
        available=_available_resume_when_idle,
        group=GROUP_CONVERSATION,
    ),
    CommandSpec(
        name="fork",
        title="分叉会话",
        summary="按分支召回最近一条用户消息（无检查点）",
        aliases=("分叉",),
        argument_mode=ARG_OPTIONAL,
        argument_hint="latest 或 checkpoint id",
        danger=DANGER_WRITE,
        group=GROUP_CONVERSATION,
    ),
    CommandSpec(
        name="rewind",
        title="回滚检查点",
        summary="查看最近一轮文件撤回记录（无检查点）",
        aliases=("回滚",),
        argument_mode=ARG_OPTIONAL,
        argument_hint="latest 或 checkpoint id",
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="compact",
        title="压缩上下文",
        summary="手动压缩当前会话（只在执行引擎下）",
        aliases=("压缩",),
        available=_available_compact_when_idle,
        danger=DANGER_WRITE,
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="goal",
        title="后台目标",
        summary="查看或管理当前工作区的后台目标",
        aliases=("目标", "target"),
        argument_mode=ARG_OPTIONAL,
        argument_hint="pause、resume、clear、replace 或目标内容",
        danger=DANGER_WRITE,
        group=GROUP_TASK,
    ),
    CommandSpec(
        name="locale",
        title="界面语言",
        summary="查看当前界面语言（仅支持中文）",
        aliases=("language", "语言"),
        argument_mode=ARG_OPTIONAL,
        argument_hint="zh-cn、en-us 或 auto",
        group=GROUP_LOCAL_CONTROL,
    ),
    CommandSpec(
        name="expert",
        title="专家工作流",
        summary="专家工作流（运行时未启用）",
        aliases=("专家",),
        argument_mode=ARG_OPTIONAL,
        argument_hint="任务或子命令",
        available=_available_runtime_disabled,
        group=GROUP_AUXILIARY,
    ),
    CommandSpec(
        name="workflow",
        title="动态工作流",
        summary="动态工作流（运行时未启用）",
        aliases=("工作流",),
        argument_mode=ARG_OPTIONAL,
        argument_hint="工作流要完成的事",
        available=_available_runtime_disabled,
        group=GROUP_AUXILIARY,
    ),
    CommandSpec(
        name="btw",
        title="旁路问答",
        summary="顺手问一句，不动主任务",
        argument_mode=ARG_REQUIRED,
        argument_hint="问题",
        group=GROUP_AUXILIARY,
        usage_on_missing=True,
    ),
    CommandSpec(
        name="help",
        title="帮助",
        summary="看看有哪些命令",
        aliases=("命令", "怎么用"),
        argument_mode=ARG_OPTIONAL,
        argument_hint="命令名",
        group=GROUP_AUXILIARY,
    ),
)


def _validate_spec(spec: CommandSpec) -> None:
    """声明自洽检查：写错在构造期就炸（不等到用户打了那条命令才发现）。"""
    if _NAME_RE.fullmatch(spec.name) is None:
        raise ValueError(f"命令名必须是 ASCII 小写词（拿到 {spec.name!r}）")
    if not spec.title.strip() or not spec.summary.strip():
        raise ValueError(f"/{spec.name} 缺中文标题或一句话说明")
    if spec.argument_mode not in ARG_MODES:
        raise ValueError(f"/{spec.name} 的参数档 {spec.argument_mode!r} 未登记")
    if spec.group not in GROUPS:
        raise ValueError(f"/{spec.name} 的分组 {spec.group!r} 未登记")
    if spec.usage_on_missing and spec.argument_mode != ARG_REQUIRED:
        raise ValueError(f"/{spec.name} 不是必填参数命令，却声明了 usage_on_missing")
    if spec.danger not in DANGERS:
        raise ValueError(f"/{spec.name} 的危险级别 {spec.danger!r} 未登记")
    if spec.argument_mode == ARG_NONE and spec.argument_hint:
        raise ValueError(f"/{spec.name} 不吃参数却写了参数提示")
    if spec.argument_mode != ARG_NONE and not spec.argument_hint.strip():
        raise ValueError(f"/{spec.name} 吃参数却没有参数提示")
    if spec.danger == DANGER_DESTRUCTIVE and not spec.confirm.strip():
        raise ValueError(f"/{spec.name} 会丢内容，却没有确认问句")
    if spec.danger != DANGER_DESTRUCTIVE and spec.confirm:
        raise ValueError(f"/{spec.name} 不是破坏性命令，却写了确认问句")
    if not callable(spec.available):
        raise ValueError(f"/{spec.name} 的可用性钩子不是函数（拿到 {spec.available!r}）")
    # 钩子用**空闲态**试调一次：返回值由调用方原样上屏（状态行 / 候选行第二行），
    # 而 QLabel 不渲染标记——一条 `**现在用不了**` 会把星号原样显示给用户。
    # 顺带钉住"钩子必须是纯函数"：它不读盘、不改状态，所以构造期调一次是安全的。
    trial = spec.available(CommandState())
    if not isinstance(trial, str):
        raise ValueError(f"/{spec.name} 的可用性钩子返回了 {type(trial).__name__}，不是一句话")
    if "**" in trial or "`" in trial:
        raise ValueError(f"/{spec.name} 的可用性钩子带了 markdown 记号：{trial!r}")
    for word in spec.words:
        if not str(word or "").strip():
            raise ValueError(f"/{spec.name} 有空别名")
        if any(char.isspace() for char in word):
            raise ValueError(f"/{spec.name} 的别名 {word!r} 含空白（打不出来）")


# --------------------------------------------------------------------------- 参数切分


def split_arguments(text) -> tuple[str, ...]:
    """把参数串切成词表：空白分隔，引号收空格，**反斜杠不做转义**。

    不做转义是刻意的：Windows 路径里 `C:\\new\\a.txt` 的 `\\n` 一旦被当转义就变成
    换行，那是比"切错一个词"糟得多的静默改写（用户会看到文件不存在，而输入框里
    的字符串已经不是他打的那一份）。所以引号只是**词首尾的定界符**：词中间的引号
    是普通字符（`it's` 不受影响）。

    三条 fail-soft 口径：未闭合的引号把余下全部当一个词（不丢字符）；空引号保留成
    空词（不偷偷吞掉，判空由调用方说人话）；引号结束后紧跟的非空白仍在同一个词里
    （`"a b"c` → `a bc`）。
    """
    source = str(text or "")
    arguments: list[str] = []
    current: list[str] = []
    quote = ""
    started = False
    for char in source:
        if quote:
            if char == quote:
                quote = ""
            else:
                current.append(char)
            continue
        if char.isspace():
            if started:
                arguments.append("".join(current))
                current = []
                started = False
            continue
        if char in QUOTE_CHARS and not current:
            quote = char
            started = True
            continue
        current.append(char)
        started = True
    if quote or started:
        arguments.append("".join(current))
    return tuple(arguments)


# --------------------------------------------------------------------------- 数据


@dataclass(frozen=True)
class ParsedInput:
    """输入框文本的解析结果（四态 + 原样文本）。

    ``text`` **永远是逐字原文**：界面靠它回填输入框、判"有没有被命令吃掉"，所以任何
    状态下都不许裁剪或改写它。命令段单独的字段是 ``typed``（用户打的那个词，保留
    大小写）与 ``name``（折叠后的规范名）。
    """

    kind: str
    text: str
    typed: str = ""
    name: str = ""
    argument: str = ""
    arguments: tuple[str, ...] = ()
    spec: CommandSpec | None = None

    @property
    def is_command(self) -> bool:
        """这条输入走的是**命令通道**，不许当正文发给模型。

        未知命令与"只打了斜杠"都算：前者该提示不该发送，后者该弹候选不该发送。
        只有 :data:`KIND_PLAIN` 返回 ``False``——那是唯一"照原样发出去"的一态
        （fail-closed：宁可多拦一次，也不能把 `/` 当消息发出去）。
        """
        return self.kind in (KIND_COMMAND, KIND_UNKNOWN, KIND_BARE)

    @property
    def is_known(self) -> bool:
        return self.kind == KIND_COMMAND and self.spec is not None

    @property
    def label(self) -> str:
        """回显用户打了什么（`/nw`），用于提示与候选过滤。"""
        return SLASH + self.typed if self.typed else ""


@dataclass(frozen=True)
class Candidate:
    """候选面板的一行（纯数据，界面只负责画）。

    ``spans`` 是 ``label`` 上要高亮的字符区间（半开区间，**字符**下标不是像素）；
    ``alias`` / ``alias_spans`` 是"命中的是中文别名而不是命令名"时的那一份：界面可以
    在第二行画「别名 清空对话」并同样涂一下。命令名与别名都是 BMP 以内的字符，所以
    字符下标与 Qt 的 UTF-16 下标一致。

    ``disabled`` 是**现在用不了的那句原因**（空串 = 能用），由
    :func:`suggest` 在给了 `state` 时按 `CommandSpec.available` 填。它只是**附加信息**：
    ``score`` / 顺序 / ``spans`` 一个字都不变（灰显不是重新排序）。
    """

    spec: CommandSpec
    score: int = 0
    alias: str = ""
    spans: tuple[tuple[int, int], ...] = ()
    alias_spans: tuple[tuple[int, int], ...] = ()
    disabled: str = ""

    @property
    def unavailable(self) -> bool:
        """这一行现在灰不灰（面板据此设 `unavailable` 属性，QSS 只管颜色）。"""
        return bool(self.disabled)

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def label(self) -> str:
        return self.spec.label

    @property
    def title(self) -> str:
        return self.spec.title

    @property
    def summary(self) -> str:
        return self.spec.summary

    @property
    def danger(self) -> str:
        return self.spec.danger

    @property
    def group(self) -> str:
        return self.spec.group

    @property
    def argument_required(self) -> bool:
        return self.spec.argument_required


@dataclass(frozen=True)
class CommandCall:
    """递给回调的那一份入参（回调只认它，不认界面控件）。"""

    spec: CommandSpec
    text: str
    argument: str = ""
    arguments: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommandOutcome:
    """一次 `invoke` 的结局：状态码 + 一句给用户看的话 + 回调返回值。

    ``text`` 是这次调用的逐字原文（与 :attr:`ParsedInput.text` 同源）：未执行的结局
    （未知 / 缺必填参数 / 用不了）靠它把用户原文留住，面板勿丢。
    """

    status: str
    name: str = ""
    argument: str = ""
    message: str = ""
    value: object = None
    text: str = ""


# --------------------------------------------------------------------------- 过滤


def _normalise_query(query) -> str:
    """查询串归一：去掉空白与前导斜杠（界面可能把整段输入直接递进来），再折叠大小写。"""
    text = str(query or "").strip()
    while text[:1] in SLASHES:
        text = text[1:].lstrip()
    return text.casefold()


def _subsequence_spans(needle: str, haystack: str) -> tuple[tuple[int, int], ...]:
    """子序列命中时的连续区间（不连续就分成多段，界面照区间涂）。

    返回空元组表示不是子序列。
    """
    if not needle:
        return ()
    spans: list[list[int]] = []
    cursor = 0
    for char in needle:
        index = haystack.find(char, cursor)
        if index < 0:
            return ()
        if spans and spans[-1][1] == index:
            spans[-1][1] = index + 1
        else:
            spans.append([index, index + 1])
        cursor = index + 1
    return tuple((start, end) for start, end in spans)


def _shift(spans: tuple[tuple[int, int], ...], offset: int) -> tuple[tuple[int, int], ...]:
    """把"命令名里的区间"平移到 label 坐标（label 前面多一个斜杠）。"""
    return tuple((start + offset, end + offset) for start, end in spans)


def _match_word(query: str, word: str) -> tuple[int, tuple[tuple[int, int], ...]] | None:
    """一个词与查询的匹配档位 + 区间（在**该词自身**的坐标里）。"""
    if query == word:
        return _SCORE_EXACT_WORD, ((0, len(query)),)
    if word.startswith(query):
        return _SCORE_PREFIX_WORD, ((0, len(query)),)
    if query in word:
        start = word.find(query)
        return _SCORE_IN_WORD, ((start, start + len(query)),)
    spans = _subsequence_spans(query, word)
    if spans:
        return _SCORE_SUBSEQ_WORD, spans
    return None


def _match_spec(spec: CommandSpec, query: str) -> Candidate | None:
    """一条命令与查询的最佳匹配（名字档一律高于别名档，同档取靠前的词）。"""
    if not query:
        return Candidate(spec=spec, score=0)
    name = spec.name.casefold()
    if query == name:
        return Candidate(spec=spec, score=_SCORE_EXACT_NAME, spans=_shift(((0, len(query)),), 1))
    if name.startswith(query):
        return Candidate(spec=spec, score=_SCORE_PREFIX_NAME, spans=_shift(((0, len(query)),), 1))
    if query in name:
        start = name.find(query)
        return Candidate(spec=spec, score=_SCORE_IN_NAME, spans=_shift(((start, start + len(query)),), 1))
    name_spans = _subsequence_spans(query, name)
    if name_spans:
        return Candidate(spec=spec, score=_SCORE_SUBSEQ_NAME, spans=_shift(name_spans, 1))

    best: Candidate | None = None
    for word in spec.words[1:]:
        folded = word.casefold()
        matched = _match_word(query, folded)
        if matched is None:
            continue
        score, spans = matched
        if score == _SCORE_EXACT_WORD:
            # 全等要用用户看到的原字（别把大小写折叠后的串当别名显示）。
            spans = ((0, len(word)),)
        candidate = Candidate(spec=spec, score=score, alias=word, alias_spans=spans)
        if best is None or candidate.score > best.score:
            best = candidate
    return best


# --------------------------------------------------------------------------- 注册表


def _availability(spec: CommandSpec, state: CommandState | None) -> str:
    """「现在用不了」的那句话（空串 = 能用）。

    钩子是纯函数，但它仍然可能写错（比如拿了一个会抛的属性）。抛了**按能用处理**
    并记一条日志：这条路径在每个字符的候选过滤里都会跑，让一个写坏的钩子把输入打断
    比"多显示一条可用命令"糟得多——真的执行了，回调自己会说办不成。
    """
    try:
        return str(spec.available(CommandState() if state is None else state) or "")
    except Exception:  # noqa: BLE001 - 可用性判定失败按"能用"处理（fail-open）
        log.warning("命令可用性判定失败：%s", spec.name, exc_info=True)
        return ""


def _default_btw_handler(call):
    """`/btw` 的内置 Qt-free 入口：委托给 `pet.assistant.command_center`。

    惰性导入，命令内核因此不拉进任何连接或界面模块；服务未接上执行引擎时返回结构化
    失败结果（不伪造回答），空参数由服务返回本地用法提示且零模型调用。
    """
    from .command_center import default_handler

    return default_handler(call)


class CommandRegistry:
    """命令集 + 回调接线（一个实例就是一个可用的命令面）。

    默认装 :data:`BUILTIN_SPECS`；传自己的 ``specs`` 就是另一个命令面（测试与将来的
    插件化都走这条路，界面不许硬编码命令名）。
    """

    def __init__(self, specs: tuple[CommandSpec, ...] | None = None) -> None:
        self._specs: tuple[CommandSpec, ...] = tuple(BUILTIN_SPECS if specs is None else specs)
        self._index: dict[str, CommandSpec] = {}
        self._handlers: dict[str, Callable[[CommandCall], object]] = {}
        self._builtin_defaults_installed = False
        for spec in self._specs:
            _validate_spec(spec)
            for word in spec.words:
                key = word.casefold()
                owner = self._index.get(key)
                if owner is not None:
                    raise ValueError(
                        f"命令面里 {word!r} 重复：/{owner.name} 与 /{spec.name} 都声明了它")
                self._index[key] = spec

    # -- 读 ---------------------------------------------------------------

    def commands(self) -> tuple[CommandSpec, ...]:
        """全部命令（声明顺序 = 候选面板的默认顺序）。"""
        return self._specs

    def get(self, word) -> CommandSpec | None:
        """按名字或别名取一条命令（大小写不敏感；不认带斜杠的写法）。"""
        return self._index.get(str(word or "").casefold())

    def unbound(self) -> tuple[str, ...]:
        """还没接上执行入口的命令名（界面可以据此说"还不能用"）。"""
        return tuple(spec.name for spec in self._specs if spec.name not in self._handlers)

    def handler(self, name) -> Callable[[CommandCall], object] | None:
        """取某条命令的回调（没接线时是 None）。"""
        spec = self.get(name)
        if spec is None:
            return None
        return self._handlers.get(spec.name)

    # -- 写 ---------------------------------------------------------------

    def bind(self, name, callback: Callable[[CommandCall], object]) -> "CommandRegistry":
        """把一条命令接到回调上（返回 self，方便一次接一串）。

        回调只拿到 :class:`CommandCall`，拿不到任何控件——本层因此不需要认识面板。
        """
        spec = self.get(name)
        if spec is None:
            raise KeyError(f"没有这条命令：{name!r}")
        if not callable(callback):
            raise TypeError(f"/{spec.name} 的回调必须可调用")
        self._handlers[spec.name] = callback
        self._install_builtin_defaults()
        return self

    def _install_builtin_defaults(self) -> None:
        """第一次接线时补上 Qt-free 的内置默认回调（目前只有 `/btw`）。

        从未接过线的注册表仍把每条命令都如实报成 unbound（既有语义不变）；宿主开始接线
        后，`/btw` 由 `pet.assistant.command_center` 提供的默认入口接上，宿主仍可用
        ``bind("btw", ...)`` 覆盖。
        """
        if self._builtin_defaults_installed:
            return
        self._builtin_defaults_installed = True
        for spec in self._specs:
            if spec.name == "btw" and spec.name not in self._handlers:
                self._handlers[spec.name] = _default_btw_handler

    # -- 解析 / 过滤 -------------------------------------------------------

    def parse(self, text) -> ParsedInput:
        """输入框文本 → 四态（见 :func:`parse_input`）。"""
        return parse_input(text, self)

    def suggest(self, query, limit: int | None = DEFAULT_CANDIDATE_LIMIT,
                state: CommandState | None = None) -> tuple[Candidate, ...]:
        """候选列表（见 :func:`suggest`）。"""
        return suggest(query, self, limit=limit, state=state)

    # -- 执行 -------------------------------------------------------------

    def invoke(self, parsed: ParsedInput, *, confirm_destructive: bool = False,
               state: CommandState | None = None) -> CommandOutcome:
        """执行一条已解析的输入；一切"不执行"的情形都如实返回状态码。

        **先查接线、再判可用、再判必填参数、再问确认**：一条还没接上的破坏性命令不该先
        弹一句"确定要清空吗"再告诉用户"其实还不能用"；而"现在用不了"又必须排在确认之前
        ——先问再拒是把确认框当装饰（同 `panel._confirm_prechecks` 的既有裁决）。缺必填
        参数是"未执行"结局（:data:`STATUS_NEEDS_ARGUMENT`），它排在确认之前、也不调用
        执行回调；声明 ``usage_on_missing`` 的命令例外，由 handler 给出本地用法提示。
        `state` 缺省时空闲态，既有调用方（含全部内核用例）行为一个字节不变。
        回调抛异常收成 :data:`STATUS_FAILED`（带一句可见的话），绝不让异常穿过界面
        代码把输入打断。
        """
        if parsed.kind == KIND_PLAIN:
            return CommandOutcome(status=STATUS_SKIPPED, text=parsed.text)
        if parsed.kind == KIND_BARE:
            return CommandOutcome(status=STATUS_INCOMPLETE, text=parsed.text)
        if parsed.spec is None or parsed.kind == KIND_UNKNOWN:
            return CommandOutcome(
                status=STATUS_UNKNOWN, name=parsed.typed, message=self._unknown_message(parsed),
                text=parsed.text)

        spec = parsed.spec
        handler = self._handlers.get(spec.name)
        if handler is None:
            return CommandOutcome(
                status=STATUS_UNBOUND, name=spec.name, argument=parsed.argument,
                message=f"{spec.label} 还不能用（还没接上执行入口）", text=parsed.text)
        reason = _availability(spec, state)
        if reason:
            return CommandOutcome(
                status=STATUS_UNAVAILABLE, name=spec.name, argument=parsed.argument,
                message=reason, text=parsed.text)
        if spec.argument_required and not parsed.arguments:
            if not spec.usage_on_missing:
                return CommandOutcome(
                    status=STATUS_NEEDS_ARGUMENT, name=spec.name, argument=parsed.argument,
                    message=f"{spec.label} 需要参数：{spec.argument_hint}", text=parsed.text)
            call = CommandCall(spec=spec, text=parsed.text,
                               argument=parsed.argument, arguments=parsed.arguments)
            try:
                value = handler(call)
            except Exception as exc:  # noqa: BLE001 - 用法提示失败同样不许甩进界面
                log.exception("斜杠命令用法提示失败：%s", spec.name)
                return CommandOutcome(
                    status=STATUS_FAILED, name=spec.name, argument=parsed.argument,
                    message=f"{spec.label} 没做成：{exc}", text=parsed.text)
            message = (value.strip() if isinstance(value, str) and value.strip()
                       else f"{spec.label} 需要参数：{spec.argument_hint}")
            return CommandOutcome(
                status=STATUS_NEEDS_ARGUMENT, name=spec.name, argument=parsed.argument,
                message=message, value=value, text=parsed.text)
        if spec.dangerous and not confirm_destructive:
            return CommandOutcome(
                status=STATUS_NEEDS_CONFIRM, name=spec.name, argument=parsed.argument,
                message=spec.confirm or f"{spec.label} 会丢掉现有内容，确定要执行吗",
                text=parsed.text)

        call = CommandCall(spec=spec, text=parsed.text,
                           argument=parsed.argument, arguments=parsed.arguments)
        try:
            value = handler(call)
        except Exception as exc:  # noqa: BLE001 - 命令失败不许把异常甩进界面事件循环
            log.exception("斜杠命令执行失败：%s", spec.name)
            return CommandOutcome(
                status=STATUS_FAILED, name=spec.name, argument=parsed.argument,
                message=f"{spec.label} 没做成：{exc}", text=parsed.text)
        return CommandOutcome(
            status=STATUS_EXECUTED, name=spec.name, argument=parsed.argument,
            value=value, text=parsed.text)

    def _unknown_message(self, parsed: ParsedInput) -> str:
        """未知命令的那句话：回显用户打的词 + 最像的一条（有就点名，没有就不硬推）。"""
        message = f"没有这个命令：{parsed.label}"
        closest = self.suggest(parsed.typed, limit=1)
        if closest:
            message += f"；是想用 {closest[0].label} 吗"
        return message


DEFAULT_REGISTRY = CommandRegistry()


def render_help(
    registry: CommandRegistry | None = None, *, name: str = "",
    state: CommandState | None = None,
) -> str:
    """命令表 → 一段**纯文本**帮助正文（界面直接上屏，不再自己拼一遍文案）。

    ``name`` 给定时只讲那一条（`/help clear`，中文别名也认）；认不出就返回一句
    "没有这个命令"并点名最像的一条——与 :meth:`CommandRegistry.invoke` 的未知命令
    同一口径（不猜一条相近的去讲，那会让用户以为它存在）。

    文案全部由声明表算出来：加一条命令，帮助自动多一行，界面一个字都不用改。
    给了 ``state``（或默认空闲态）时，声明式不可用的命令在同一行写明原因，与候选
    面板的灰显理由同源。
    """
    target = DEFAULT_REGISTRY if registry is None else registry
    specs = target.commands()
    current_state = CommandState() if state is None else state

    word = str(name or "").strip().lstrip("".join(SLASHES)).strip()
    if not word:
        lines = ["这些命令都在输入框里用（打 / 就会出候选）："]
        for group in GROUPS:
            members = [spec for spec in specs if spec.group == group]
            if not members:
                continue
            lines.append("")
            lines.append(f"【{group}】")
            for spec in members:
                suffix = f"（{DANGER_LABELS[spec.danger]}）" if spec.dangerous else ""
                reason = _availability(spec, current_state)
                unavailable = f"（当前不可用：{reason}）" if reason else ""
                lines.append(
                    f"{spec.label} {spec.title} — {spec.summary}{suffix}{unavailable}")
        lines.append("")
        lines.append("想看某一条的细节：/help 命令名")
        return "\n".join(lines)

    spec = target.get(word)
    if spec is None:
        closest = target.suggest(word, limit=1)
        message = f"没有这个命令：{SLASH + word}"
        if closest:
            message += f"；是想问 {closest[0].label} 吗"
        return message
    lines = [f"{spec.label} {spec.title} — {spec.summary}", f"分组：{spec.group}"]
    aliases = tuple(word_ for word_ in spec.words[1:] if word_ != spec.title)
    if aliases:
        lines.append("也能这么打：" + "、".join(SLASH + item for item in aliases))
    if spec.dangerous:
        lines.append(f"危险级别：{DANGER_LABELS[spec.danger]}（执行前会先问你一次）")
    elif spec.danger != DANGER_SAFE:
        lines.append(f"危险级别：{DANGER_LABELS[spec.danger]}")
    lines.append(
        f"参数：{spec.argument_hint}" if spec.takes_argument else "参数：不吃参数")
    reason = _availability(spec, current_state)
    if reason:
        lines.append(f"当前不可用：{reason}")
    return "\n".join(lines)


def parse_input(text, registry: CommandRegistry | None = None) -> ParsedInput:
    """输入框文本 → 四态 + 原样文本。

    判据只有一条：**去掉前导空白后，第一个字符是不是斜杠**。是，后面那一段才进入
    "命令名 + 参数"的解析；不是，整条就是正文（`D:/a/b`、`http://x/y`、`/a+/g` 正则、
    多行粘贴的第二行全部走这条路，一个字符都不会被吞）。

    命令名后面的空白（ASCII 与全角）都算分隔符；`/` 后面直接跟空白等价于"先不写名字"
    （`/ new` 与 `/new` 同义），只有"斜杠 + 全是空白"才是 :data:`KIND_BARE`。
    """
    original = "" if text is None else str(text)
    target = DEFAULT_REGISTRY if registry is None else registry

    stripped = original.lstrip()
    if not stripped or stripped[0] not in SLASHES:
        return ParsedInput(kind=KIND_PLAIN, text=original)

    rest = stripped[1:].strip()
    if not rest:
        return ParsedInput(kind=KIND_BARE, text=original)

    parts = rest.split(None, 1)
    typed = parts[0]
    argument = parts[1].strip() if len(parts) > 1 else ""

    spec = target.get(typed)
    if spec is None:
        # 未识别：不切参数（连"它有几个参数"都不该假装知道），原文逐字留着。
        return ParsedInput(kind=KIND_UNKNOWN, text=original, typed=typed)
    return ParsedInput(
        kind=KIND_COMMAND,
        text=original,
        typed=typed,
        name=spec.name,
        argument=argument,
        arguments=split_arguments(argument),
        spec=spec,
    )


def _disabled_copy(candidate: Candidate, reason: str) -> Candidate:
    """给候选造一份 ``disabled`` 副本；逐字符热路径上避免 ``replace`` 的构造开销。"""
    clone = object.__new__(Candidate)
    clone.__dict__.update(candidate.__dict__)
    object.__setattr__(clone, "disabled", reason)
    return clone


def suggest(
    query,
    registry: CommandRegistry | None = None,
    limit: int | None = DEFAULT_CANDIDATE_LIMIT,
    state: CommandState | None = None,
) -> tuple[Candidate, ...]:
    """按查询串过滤候选（前缀 / 子串 / 子序列 / 中文别名），同档按声明顺序。

    ``query`` 为空 → 全部命令（面板刚打开的那一屏）；匹配不上 → 空元组（不做"最相近
    的一个"兜底，那会引导用户执行错命令）。``limit`` 为 ``None`` 表示不截断。

    ``state`` 给定才填 ``Candidate.disabled``（"现在用不了"的原因）。**只对最终被选中
    的那几条算**（≤ limit 次纯函数调用）——`suggest` 是每个字符都会跑的第二热点，
    对全表算等于给每次按键加一份与结果无关的开销，而 `limit` 之外的候选根本没上屏。
    """
    target = DEFAULT_REGISTRY if registry is None else registry
    text = _normalise_query(query)
    ranked: list[tuple[int, int, Candidate]] = []
    for index, spec in enumerate(target.commands()):
        candidate = _match_spec(spec, text)
        if candidate is None:
            continue
        ranked.append((-candidate.score, index, candidate))
    ranked.sort(key=lambda item: (item[0], item[1]))
    picks = [item[2] for item in ranked]
    if limit is not None:
        picks = picks[: max(0, int(limit))]
    if state is not None:
        # **只给真的用不了的那几条造新对象**：默认钩子恒为空串，跳过零分配；只有带
        # 真判据的声明才调用钩子并复制候选。反过来（对每条都 `dataclasses.replace`）
        # 在本机实测 +9.5 µs（4 条候选）/ +34 µs（14 条候选，单次 replace 2.4 µs）——
        # 一个与结果无关的分配就把整条预算吃光了（见报告 §四）。这里用浅拷贝副本。
        marked: list[Candidate] = []
        for candidate in picks:
            if candidate.spec.available is _AVAILABLE_ALWAYS:
                # 默认钩子恒为空串：不调用、不构造副本（热路径上这是绝大多数候选）。
                marked.append(candidate)
                continue
            reason = _availability(candidate.spec, state)
            marked.append(_disabled_copy(candidate, reason) if reason else candidate)
        picks = marked
    return tuple(picks)
