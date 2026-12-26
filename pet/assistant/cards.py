# -*- coding: utf-8 -*-
"""助手的消息格、渐进工具证据与建议行（印象工作台）。

工作单后台感不属于这套界面：水线、每轮状态签、卡头用时、三行交付语和
营销式意图卡都不承担工作阅读。这一版的构图是：

- 用户目标是整行任务简报；助手保持无边框正文，宽屏回合身份进入独立锚点栏；
- 工具步骤保留原有的数据、身份与折叠能力，作为回答之后的连续证据轨；
- 真实产物进入独立的交付收束，打开动作复用既有产物出口；
- 窄窗把回合头折回正文上方，工具、结果、停止与命令的键盘方向不变；
- 失败：淡红底块 + FAIL_TEXT 原因 + 重试/复制详情 + 可展开技术详情；
- 空态由 `empty_workbench` 负责：小型静态叠色印记、真实工作入口与命令键盘提示；
  模型未就绪时只保留通往模型设置的真实入口。

能复用的叶子照旧复用：Markdown 渲染（`pet/chat/markdown_view`）、思考折叠
（`activity_view.ThinkingPanel`，自带凭据闸）、执行卡（`exec_card`）；授权面只有
`pet/chat/exec_confirm` 一个，本模块不碰。
"""

from __future__ import annotations

import math
import re
import time
import weakref
from html import escape

from PySide6.QtCore import (
    QEvent,
    QPoint,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QFont,
    QFontMetrics,
    QGuiApplication,
    QTextBlockFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..chat import agent_progress
from ..chat.activity_view import STREAM_TEXT_INTERVAL_MS, ThinkingPanel
from ..chat.markdown_view import markdown_to_html
from . import artifacts as artifacts_mod
from . import conversation_visual
from . import harness_projection as projection_mod
from . import namespace as namespace_mod
from . import terminal_report
from . import motion as motion_mod
from . import theme
from .background_view import InlineDetails, InlineLog
from .chrome import Chevron, PetAvatar, tinted_icon
from . import state_row as state_row_mod
from . import status_glyph as glyph_mod
from . import ui_prefs
from .source_text import SourceTextEdit
from .status_glyph import StatusGlyph
from .turn_header import TurnHeader

#: B2：「被用户停止」这件事在**面板与消息格**上各只有一句话，定义在
#: `pet.assistant.terminal_report`（一份词表，两处渲染；R0 §4 I-1 的收敛点）。
#: `STOPPED_CONCLUSION` 在气泡里已经**不再渲染**（P6 去重），但仍从这里重导出：
#: 它是同一份词表的入口（`tests/test_assistant_panel.py` 钉着这层同一性），删掉
#: 就等于把"一句话只有一个出处"这条规则在 cards 侧断掉。
STOPPED_CONCLUSION = terminal_report.STOPPED_CONCLUSION
STOPPED_STEP = terminal_report.STOPPED_STEP

#: 折叠时展示的步骤行窗口。**产品固定值**（`ui_prefs.STEP_LINES`，2026-11-30 起不再由
#: 用户调）：几行的工具进度是过程噪音，越早的步骤越没用——只留最近那几行。
#: 名字是 `DEFAULT_` 而不是 `MAX_`：它不是任何上界，只是 `StepBar` 没收到 `step_lines`
#: 时用的那一档（构造函数那个形参留着，卡片以外的调用方仍可显式给宽）。
DEFAULT_STEP_LINES = ui_prefs.STEP_LINES
#: 一张卡按页读回来的完整输出上限（B19）：读多少存多少，但不许把整份结果无界搬进
#: 界面（那等于给 UI 造了第二份事实库）。
OUTPUT_TAIL_MAX = 64 * 1024

#: 消息**角色**常量（聊天协议的 role，与存储命名空间 `ASSISTANT_NAMESPACE` 是两回事）。
#: 真源在 `namespace.py`（本包唯一的 Qt-free 常量模块）：卡片与装配/迁移一起读同一对
#: 常量，助手包里不再出现第二份字符串（R2-Final 收口）。
ROLE_USER = namespace_mod.ROLE_USER
ROLE_ASSISTANT = namespace_mod.ROLE_ASSISTANT

#: 消息格的状态（决定卡片底色/描边与状态小字，**不**决定正文文案）。
STATE_STREAMING = "streaming"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_STOPPED = "stopped"

#: 宽度上限（A3：从**内容列**推导，见 `theme.USER_MAX_WIDTH` / `theme.ASSISTANT_MAX_WIDTH`）。
#: 消息区可用宽度还会再夹一层。
USER_MAX_WIDTH = theme.USER_MAX_WIDTH
ASSISTANT_MAX_WIDTH = theme.ASSISTANT_MAX_WIDTH
#: 气泡的最小宽度（算首选宽度用）。
BUBBLE_MIN_WIDTH = 140

#: 消息卡内容与卡片边缘之间的内距：**一个值**。用户软气泡的左右两边用它，助手那一侧的
#: 行尾元素（状态图形 / 动作）与步骤条的折角也收在同一条线上——卡片右缘因此只有一条轴
#: （助手卡的左缘是头像那一栏，没有第二条边要补内距）。改前这些数各写各的（0 / 7 / 8 /
#: 24），同一列状态在屏上散成六个右缘（实测 1170 / 1186 / 1193 / 1195 / 1196 / 1208）。
MESSAGE_PAD_X = 14

#: 用户消息那一格**软气泡**的内边距（2026-11-01 结构回接）：左右 14（= `MESSAGE_PAD_X`）
#: / 上下 10。旧版 A3 是"左引文"（左侧 3px 竖线 + 只有右侧两个角圆），本版按评审回到
#: 右对齐软气泡，竖线整条撤掉——四个内边距因此对称，不再有"边框占 3px 要补回去"的账。
QUOTE_PAD_LEFT = MESSAGE_PAD_X
QUOTE_PAD_RIGHT = MESSAGE_PAD_X
QUOTE_PAD_Y = 10
#: 气泡内默认节奏，以及「步骤摘要紧贴结果」时的短缝（像素）。
BUBBLE_LAYOUT_SPACING = 7
BUBBLE_TIGHT_SPACING = 2
STEP_SUMMARY_PAD_X = 10

#: 执行快照里「已提交、还没开始跑」的那一档（= `agent_exec.coordinator.PENDING_CONFIRM`）。
#: 面板是**展示层**，不 import 执行层（那层由装配层注入），所以这里只镜像那一个字符串；
#: `tests/test_assistant_panel.py` 用真常量对拍，执行层一改这边就红。
AWAITING_AUTHORIZATION = "pending_confirm"

#: 消息里的助手头像尺寸。
AVATAR_MESSAGE = theme.AVATAR_MESSAGE
#: 一轮消息顶部的轻量操作行（步骤摘要 + ⋯），不是旧版工作单卡头。
CARD_HEAD_HEIGHT = theme.CARD_HEAD_HEIGHT
#: 操作行 `⋯` 按钮的边长
CARD_MENU_SIZE = theme.TAG_HEIGHT
#: 卡头用时刷新的节拍（运行中每秒一次）：运行中的用时是"到现在为止"的真实值，
#: 不刷新就只是"上一次重绘时"的值（H0-F10）。
ELAPSED_TICK_MS = 1000

#: 正文短到这个字数以内就**逐条**增量重排（不攒拍子）。为什么分档：重排的成本与正文
#: 长度成正比（1024 字量级一次不到 2ms，20000 字一次近 20ms），短正文逐条上屏既不
#: 浪费什么，又能让代码块/段落立刻成形；长过它才值得攒一拍再重排（`append_text`）。
#: 档位按**长度**判而不是按"上次重排贵不贵"判：长度是确定性的，时序噪声不许改变
#: 一个控件的上屏行为。
STREAM_EAGER_CHARS = 1024


def _format_elapsed(seconds) -> str:
    """秒数 → 人话（短于 1 秒是空串：那不是一条事实，只是测量精度）。"""
    if seconds is None:
        return ""
    seconds = int(round(float(seconds)))
    if seconds < 1:
        return ""
    if seconds < 60:
        return f"{seconds} 秒"
    return f"{seconds // 60} 分 {seconds % 60} 秒"
#: 正文之后那行小动作（复制 / 失败时重试）的行高
ACTION_ROW_HEIGHT = theme.ACTION_ROW_HEIGHT

#: 运行态行里"图形 → 标题"的间距。单列出来是因为它同时决定下面正文的缩进
#: （见 :data:`RUNTIME_GLYPH_COLUMN`）：两处各写一个 8，改一处就会错位。
RUNTIME_ROW_SPACING = 8
#: 运行态标题前面那枚状态图形**占掉的一列**（图形 + 间距）。失败块的正文要让开同一列
#: 才与标题文字同列——改前实测正文 x=484、标题 x=506，差的正是这 22px，读起来像两段
#: 无关的话。
RUNTIME_GLYPH_COLUMN = StatusGlyph.SIZE + RUNTIME_ROW_SPACING
#: 凭据被拒（401/403）时失败页那枚唯一动作的文案：这一档要改的是密钥，不是再试一次。
FIX_KEY_TEXT = "去填密钥"
FIX_KEY_TIP = "这一轮是密钥被拒，再试一次不会变好：去设置里换一把可用的密钥。"

#: 代码块最多显示多少行（超出后块内纵向滚动，气泡不跟着长）
CODE_MAX_ROWS = 16
#: 判定"横向滚动条会不会出现"时留的余量（像素）。`QTextEdit` 在内容还差几像素时就会
#: 摆出滚动条（A4 实测：332 宽的视图里 324 宽的行已经出现 6px 横向范围），余量取得比
#: 一枚滚动条略宽（14px）才能覆盖"先出纵向滚动条、再挤掉 14px 宽"的那条链。
_SCROLLBAR_CUSHION = 16

#: 围栏代码块的开头/结尾（``` 或 ~~~，可带语言标记）
_FENCE = re.compile(r"^\s{0,3}(?:```|~~~)([\w+.#-]*)\s*$")

#: 空态：桌宠图标 → 标题 → 一行说明（**没有建议卡片阵**，Kimi Code 参考 §3.5）。
#: 文案口径（第二轮复审 P2）：这是**桌面上的 personal agent**，主场景是陪聊、看屏幕、
#: 查资料、定时提醒、简单文件整理——所以两处文案都不许出现"这一轮要敲哪条命令"那种
#: coding agent 的说法（说明行原来写着「跑命令」），也不许把开关名当承诺摆出来。
EMPTY_TITLE = "要我做点什么？"
EMPTY_HINT = "整理文件、读资料、操作电脑、定提醒，说一句就好。"
#: 每条示例的第四位是它**要求的能力位**（`turn.capability_facts` 的字段名）。
CAP_TOOLS = "tools"
CAP_WRITE = "write"
CAP_EXEC = "exec"
#: 空态的一组**真实工作入口**（第四位是它**要求的能力位**，`turn.capability_facts`
#: 的字段名）。前两条是 Agent 工作；能力不足时用后两条不依赖工具的精简内容工作补位，
#: 首屏最多摆 `EMPTY_INTENT_LIMIT` 条，保持克制。
EMPTY_AGENT_INTENTS = (
    ("检查项目并修复失败测试", "先跑测试，再定位并修掉失败", "file",
     frozenset({CAP_TOOLS, CAP_WRITE, CAP_EXEC})),
    ("让几个子任务并行评审", "分头审查，再汇总结论", "spawn", frozenset({CAP_TOOLS})),
)
EMPTY_FALLBACK_INTENTS = (
    ("整理这段文字", "提炼重点，改成清晰版本", "file", frozenset()),
    ("解释一段代码", "说明逻辑、风险与修改建议", "web", frozenset()),
)
#: 组件样例全集：`SuggestionRow` 的行为用例注入它验证"点建议只填不发"等。
EMPTY_INTENTS = EMPTY_AGENT_INTENTS + EMPTY_FALLBACK_INTENTS
EMPTY_INTENT_LIMIT = 2
#: **一行模型都没有**时唯一的那一条：它的点击落点是**设置页**（不是填输入框）。
#: 为什么只剩它：2026-11-24 用户点名「空态不要建议卡片阵」（Kimi Code 参考 §3.5 是
#: logo + 标题 + 一行说明 + 输入框）——三张意图卡与"聊两句"兜底随之下线。而模型没
#: 连上时，它们本来也一条都做不成：点下去只会得到一句失败。「先连上一个模型」是此刻
#: 唯一真能用的一步，所以它留下（它守的是"能力"，不是"建议"）。
#: 2026-11-25：缺**密钥**与缺模型名同一档（都发不出去），所以这一行的判据升到第二级
#: `chat_ready`——用户点它去设置页，填模型与填密钥是同一页上的两格。
#: 说明保持一句短话（和别的建议行同宽），长到折行就与"紧凑行"的定位打架。
EMPTY_INTENT_CONNECT_MODEL = ("先连上一个模型", "填一次就能用", "settings", frozenset())

#: 输入区的提示语（三档）：空闲那一句是"你要它做什么"，执行中那一句要说清**这句话去哪**
#: （P1-3，第二轮专项复审：执行中发送键留着，它是"插一句话进这一轮"的入口，可输入框
#: 还写着「交给肥鱼做点什么？」——用户以为这是新的一轮）。文案只在这里写一份，面板只读。
COMPOSER_IDLE_HINT = "交给肥鱼做点什么？"
COMPOSER_EMPTY_HINT = "输入任务，或 / 调用命令"
#: 忙时的动作是**排队**（回合结束后自动发出；A5 之后没有第二档）。措辞必须说清"这句话
#: 去哪"——只说"补充一句"会让用户以为它会立刻改变正在跑的这一轮。
#: 2026-11-25：只留排队这一件事。Ctrl+Enter 那句本来就在发送键的 tooltip 里（`panel.py` 忙时那条），一个格子里塞两个机制会让"我现在按下去会发生什么"变成猜的。
COMPOSER_BUSY_HINT = "排队：这一轮结束后自动发出"
#: P1-3 缺口 2：等回答那一档。这一轮还在跑（所以不是空闲），但此刻敲下的字是**那一问的
#: 答案**（`panel._answer_ask` 交给工具），不是排队等下一轮——两件事同时成立，说哪一件
#: 决定用户去向：说"排队"他就去点卡，甚至以为这一轮卡住了。
COMPOSER_ASKING_HINT = "直接回答：打字就是答案，也可以点卡上的选项"


def composer_hint(busy: bool, *, asking: bool = False) -> str:
    """输入区此刻该显示的提示语（等回答 / 执行中 / 空闲）。

    等回答排在最前：它压过忙时那句（见 `COMPOSER_ASKING_HINT`），但只是**同一个分档**
    多一档，不是第二套输入状态机——档之间没有转移规则，谁在场谁说话。

    忙时只有一句（2026-11-30 A5）：Enter 恒排队。「插话」那句话随档位翻的反向版本
    已随那一档一起删除——两种忙时行为现在各有自己的按键，一句话说一件事。
    """
    if asking:
        return COMPOSER_ASKING_HINT
    if not busy:
        return COMPOSER_IDLE_HINT
    return COMPOSER_BUSY_HINT


#: 发送键的悬停说明。放在这里而不是面板里，理由与上面那两句相同：它读的是同一个判据，
#: 写第二处就会和占位符互相打脸。忙时把**两条路**（Enter 与 Ctrl+Enter）都说出来：
#: `Ctrl+Enter` 恒插话（`queue_strip` 接线），Enter 恒排队，两个键说两件事。
COMPOSER_SEND_TIP = "发送（Enter）"
COMPOSER_QUEUE_TIP = "排队：这一轮结束后自动发出（Enter）· 插话（Ctrl+Enter）"


def composer_send_tooltip(busy: bool) -> str:
    """发送键这一刻的悬停说明（与占位符同一刻由 :func:`sync_composer_hint` 写一次）。"""
    return COMPOSER_QUEUE_TIP if busy else COMPOSER_SEND_TIP


def show_command_precheck(panel, parsed, reason: str) -> None:
    if parsed.name != "undo":
        panel._set_state(reason)
        return
    from .problem_notice import PROBLEM_REWIND

    panel._clear_problem(PROBLEM_REWIND)
    panel._set_state("")
    bubble = panel._add_bubble(ROLE_ASSISTANT, reason)
    bubble.avatar.setVisible(False)
    bubble.body.setObjectName("assistant-rewind-notice")
    bubble.body.setToolTip(reason)
    bubble.body.setFixedHeight(24)
    bubble.surface.setFixedWidth(bubble._available_width or bubble._max_width)


def sync_composer_hint(panel, busy: bool) -> None:
    """按这一刻的态把输入区的两句话一起写一次（占位符 + 发送键悬停）。

    两句话**必须成对**写：它们说的是同一件事（忙时 Enter 排队、Ctrl+Enter 插话），只写
    一句就会出现"占位符说排队、发送键还承诺 Enter 插话"。修前悬停只在 `_set_busy()` 里
    写，于是别的路径改了忙态就只更新一句——用户悬停一下就读到相反的操作说明。

    调用点都是"态真的变了"的时刻：输入区自身变化（`panel._sync_send_enabled`）、状态行
    被改写（`panel._set_state`）、问题卡被摘下（`panel._drop_ask_card`）、队列条重画
    （`queue_strip._sync_queue_strip`，提示里那句带排队条数）。等回答这件事只体现在
    `panel.ask_pending()` 上，而它变化时那几个调用点恰好都会经过，所以不新开一条信号、
    也不建一套输入状态机。

    "没连上模型"那句归 `chrome.apply_model_gate`：它把整格改写成"发不出去"的样子，这里
    不许拿常态那几句盖回去（判据是它留下的 `modelMissing` 属性，属性在就一个字都不动）。
    悬停说明不属于那句改写（它说的是"这一键发出去会怎么走"，模型没连上也一样），所以它
    写在早退之前。
    """
    button = getattr(panel, "send_button", None)
    if button is not None:
        button.setToolTip(composer_send_tooltip(busy))
    editor = getattr(panel, "input", None)
    if editor is None or editor.property("modelMissing"):
        return
    hint = composer_hint(busy, asking=bool(panel.ask_pending()))
    empty = getattr(panel, 'empty_state', None)
    if hint == COMPOSER_IDLE_HINT and empty is not None and empty.isVisible():
        hint = COMPOSER_EMPTY_HINT
    editor.setPlaceholderText(hint)


def open_model_settings(widget) -> None:
    """沿父链找到面板：打开设置页，并落到左列分类的「模型与连接」那一类。

    **两个入口共用这一份**：空态的「先连上一个模型」与失败页的「去填密钥」说的是
    "去同一个地方"——两处各写一遍父链遍历，就会出现"一个能跳、一个点了没反应"。
    W63：这里以前会另开一扇「AI 与助手」窗口（`ai_settings_entry.open_window`）。
    用户红线是不许再额外弹窗，所以现在只是**换分类**——同一个页面内的一步。
    """
    node = widget.parentWidget() if widget is not None else None
    while node is not None:
        opener = getattr(node, "open_settings", None)
        if callable(opener):
            opener()
            host = getattr(node, "settings_host", None)
            select = getattr(host, "open_category", None)
            if callable(select):
                select()
            return
        node = node.parentWidget()


#: 提示行会被承诺的能力 → 那句话的写法（顺序即展示顺序）。
#: `CAP_EXEC` 那句是「操作电脑」而不是「跑命令」：能力本身没变，但用户读到的是
#: "她能在我的电脑上动手"，不是"一个能敲命令的代理"（第二轮复审 P2）。
_HINT_PARTS = (
    (frozenset({CAP_TOOLS, CAP_WRITE}), "整理文件"),
    (frozenset({CAP_TOOLS}), "读资料"),
    (frozenset({CAP_TOOLS, CAP_EXEC}), "操作电脑"),
    (frozenset({CAP_TOOLS}), "定提醒"),
)


def _provider_configured(provider) -> bool:
    """这一个服务商的 `model` 与 `base_url` 都在吗（"能选模型"那条判据的**唯一**实现）。

    两级判据共用它：`model_configured` 直接回答"能不能选模型"，`chat_ready` 在它之上
    再问一句"手里有没有一把钥匙"。同一段字段检查写两遍，就会出现"设置页说能选、
    空态说没连上"这种自相矛盾。
    """
    model = str(getattr(provider, "model", "") or "").strip()
    endpoint = str(getattr(provider, "base_url", "") or "").strip()
    return bool(model and endpoint)


def model_configured(config) -> bool:
    """**能选模型**：`model` 与 `base_url` 都非空（第一级判据）。

    判据复用 `chat.models.ChatSettings.fallback_candidates` 里写明的那一条（同一份
    文档的原话："用户在这个 App 里已经填好了一家能用的服务"，且**不读凭据**）。
    空态是开窗第一屏，所以这里有两条硬边界：**不读钥匙串**（`SecretStore` 按
    provider 逐个读，慢且不该在首屏发生）、**不联网**（不探测 provider）。

    读不到配置面时**不**下这条断言（返回 True）：宁可少说一句"你没配"，
    也不冤枉已经配好的用户——真没配上，发送路径会如实报错。

    2026-11-25 起这一条**只是第一级**："能选模型"不等于"能发消息"（缺密钥时第一句
    必定失败），要看后者请用 :func:`chat_ready`。
    """
    try:
        provider = config.chat_settings().active_config
    except Exception:  # noqa: BLE001 - 配置面不可用时不指认用户"没配"
        return True
    return _provider_configured(provider)


#: 「这条凭据被服务端**拒过**」的现场证据：``{配置对象: 被拒的那条凭据身份}``。
#:
#: 为什么只有这一种证据：首屏要判断"钥匙串里到底有没有值"就只能读系统钥匙串，而
#: `import keyring` 实测 521 ms、后端探测再 327 ms（`heavy_imports` 就是为这笔开销存在
#: 的），这条判据却挂在**面板构造**与**输入框每次按键**上——读不起。能确定的只有
#: 发生过的事：一轮被 401/403 拒了，这条凭据此刻就不好用。
#:
#: 键跟着配置对象走（`weakref`），不是进程级开关：换一份配置（重启、另开一个面板）
#: 就重新乐观，绝不让一次故障永久诬告一个用户。用户存了新密钥 ⇒ 凭据条目换了一个
#: （`ai_settings._persist_key` 每次都用新的 uuid 条目）⇒ 身份对不上，证据自动作废。
_AUTH_REFUSED: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _credential_identity(provider) -> tuple:
    """一条凭据的身份：服务商 id + 凭据条目 + 内存里那份明文（都不含密钥内容）。"""
    return (
        str(getattr(provider, "provider_id", "") or ""),
        str(getattr(provider, "api_key_ref", "") or ""),
        str(getattr(provider, "api_key", "") or ""),
    )


def _note_auth_refused(config) -> None:
    """记下"这一轮被凭据拒了"（由 :meth:`AssistantBubble.fail` 调，唯一的写入点）。"""
    if config is None:
        return
    try:
        provider = config.chat_settings().active_config
        _AUTH_REFUSED[config] = _credential_identity(provider)
    except Exception:  # noqa: BLE001 - 配置替身不可哈希/不可弱引用/读不到：没有可记的证据，
        #                     这一格不该因为"记不下来"把失败路径炸掉
        return


def _auth_refused(config) -> tuple | None:
    """这份配置上**被拒过**的那条凭据身份（没被拒过就是 ``None``）。"""
    if config is None:
        return None
    try:
        return _AUTH_REFUSED.get(config)
    except TypeError:  # noqa: BLE001 - 配置替身不可哈希/不可弱引用：按"没有证据"处理
        return None


def chat_ready(config) -> bool:
    """**能发消息**（第二级判据）：能选模型，且这条凭据没有被当场拒过。

    两级判据是两件事，不能合成一句：`model_configured` 只回答"能不能选模型"（零 I/O），
    而缺密钥时第一句**必定**失败——首屏说"已就绪"就是一句会换来一次失败的话。
    这里因此多问一句"这条凭据此刻还能用吗"，答案只来自两种**有据可查**的事实：

    * 内存里就有明文密钥（钥匙串不可用时 `Config._redacted_data` 那一路只留内存）⇒ 有；
    * 这一份配置上有一轮被 401/403 拒过、且凭据条目没换过（见 :data:`_AUTH_REFUSED`）⇒ 没有。

    其余情况一律按"有"处理（读不到 ≠ 没有）：旧流程写在默认条目名下的钥匙、刚在别处
    补好还没走设置页的钥匙，都不该被这里诬告。真正坏掉的钥匙由失败页兜住
    （:func:`is_credential_failure` → 那一枚「去填密钥」）。
    """
    try:
        provider = config.chat_settings().active_config
    except Exception:  # noqa: BLE001 - 配置面不可用时不指认用户"没配"
        return True
    if not _provider_configured(provider):
        return False
    if str(getattr(provider, "api_key", "") or "").strip():
        return True
    return _auth_refused(config) != _credential_identity(provider)


def empty_intents(config) -> tuple:
    """空态里少量真实入口（第四位是所需能力位）。

    模型未就绪时只给设置入口；就绪后提供文字、代码等立即可做的工作，文件与提醒
    仍由展示层按实际能力过滤。入口只填输入框，不替用户发送。判据与说明行共用
    `chat_ready`，只读配置，不联网、不探测 provider、不读凭据。
    """
    if not chat_ready(config):
        return (EMPTY_INTENT_CONNECT_MODEL,)
    from . import turn as turn_mod

    facts = turn_mod.capability_facts(config)
    rows = [row for row in EMPTY_AGENT_INTENTS if facts.allows(row[3])]
    if len(rows) < EMPTY_INTENT_LIMIT:
        rows.extend(row for row in EMPTY_FALLBACK_INTENTS if facts.allows(row[3]))
    return tuple(rows[:EMPTY_INTENT_LIMIT])


def empty_hint(config) -> str:
    """一行说明按能力裁剪：关掉的能力不再出现在"说一句就好"的承诺里。

    **发不出去**时返回空串（调用方把这一行藏起来）：此刻任何"说一句就好"都是空头
    承诺，而"先连上一个模型"那句话属于可点的建议行——一屏里不把同一件事说两遍。
    判据与建议行同一条（`chat_ready`）：两处各判一套，就会出现"说明行说能说、建议行
    说去配模型"的同一屏矛盾。
    """
    from . import turn as turn_mod

    if not chat_ready(config):
        return ""
    facts = turn_mod.capability_facts(config)
    parts = [text for requires, text in _HINT_PARTS if facts.allows(requires)]
    if not parts:
        return "说一句就能开始；要用工具和文件得先在设置里打开对应开关。"
    return "、".join(parts) + "，说一句就好。"


# ---------------------------------------------------------------- 步骤
STEP_OK = "ok"
STEP_RUNNING = "running"
STEP_NOTE = "note"
STEP_FAILED = "failed"
STEP_STOPPED = "stopped"

#: 工具调用的(状态, 结果) → 步骤语义（H0-F09）。词表来自事件契约，不是界面发明：
#: 状态是 `payloadOperationTransition.toState`，结果是 `payloadToolResult.outcome`。
#: 为什么需要它：投影行过去是 `动作 · 状态 · 目标` 的拼接串，`step_kind` 一个都认不出，
#: 于是"做完了""失败了""结果未知"三种**完全相反**的事实都画成一枚灰环（`note`）。
_TOOL_RUNNING_TOKENS = frozenset({"intent", "authorized", "started", "running"})
_TOOL_OK_TOKENS = frozenset({"committed", "succeeded"})
_TOOL_FAILED_TOKENS = frozenset({"failed", "not_started"})
#: 被取消：**不是出错**（Kimi Code 参考 §3.3 的 `.tl-status.cancelled` 用 faint 色，
#: 不是因为同一个原因就借 danger）。投影里 `cancelled_quiescent` 的原文就是「已停下」，
#: 用户自己按下停止换来的结果不该在屏上读成"这一步失败了"。
_TOOL_CANCELLED_TOKENS = frozenset({"cancelled", "cancelled_quiescent"})
#: 结果未知 / 已核对：**既不是成功也不是失败**。节点停在"没有结论"这一档，
#: 行文里会写明"结果未知"——把未知画成 ✓ 是伪称做成，画成 × 是伪称没做成。
_TOOL_UNKNOWN_TOKENS = frozenset({"unknown", "outcome_unknown", "reconciled"})
TOOL_STATE_TOKENS = (_TOOL_RUNNING_TOKENS | _TOOL_OK_TOKENS | _TOOL_FAILED_TOKENS
                     | _TOOL_CANCELLED_TOKENS | _TOOL_UNKNOWN_TOKENS)


def tool_step_kind(state: str = "", outcome: str = "") -> str:
    """一次工具调用的 (状态, 结果) → 步骤语义。**结果优先**：有结果就不再看状态。

    认不出的词落 `STEP_NOTE`（普通记录）：不认识就别替它下结论。
    「被取消」落 `STEP_STOPPED`——它与"这一轮被停下"是同一件事（发生过、没有结论），
    在行尾只是一枚灰短横，不是红叉。
    """
    for token in (str(outcome or ""), str(state or "")):
        if not token:
            continue
        if token in _TOOL_RUNNING_TOKENS:
            return STEP_RUNNING
        if token in _TOOL_OK_TOKENS:
            return STEP_OK
        if token in _TOOL_FAILED_TOKENS:
            return STEP_FAILED
        if token in _TOOL_CANCELLED_TOKENS:
            return STEP_STOPPED
        if token in _TOOL_UNKNOWN_TOKENS:
            return STEP_NOTE
    return STEP_NOTE


def _line_state_token(text: str) -> str:
    """`动作 · 状态 · 目标` 行里那一段状态词（认不出就是空串）。"""
    parts = [part.strip() for part in str(text or "").split("·")]
    if len(parts) < 2:
        return ""
    token = parts[1].lower()
    return token if token in TOOL_STATE_TOKENS else ""


def _token_identity(text: str) -> tuple[str, str]:
    """机读行的身份（工具, 目标）——**只用来配对"同一次调用的进行/结果"**。

    这不是完整身份：同工具同目标的两次调用会拼成同一个键（那是老字符串路径的欠账，
    真正的身份是 `(turnId, operationId)`，走 `upsert_tool()`）。它只保证一件事：
    **不同目标的结果绝不会互相改写**（把 b.txt 的成功写进 a.txt 那一行就是伪称成功）。
    """
    parts = [part.strip() for part in str(text or "").split("·")]
    if len(parts) < 2:
        return ("", "")
    tool = parts[0].lower()
    target = parts[-1] if len(parts) >= 3 else ""
    return (tool, target)

#: 播报行前缀里出现过的工具 glyph（`agent_progress` 的 spec 表）。屏幕上不再显示它们
#: ——行首那枚语义图标已经说了"这是什么"，文本前缀留着会和图标重复画一次。
_STEP_GLYPHS = frozenset({
    "📁", "🔍", "📄", "🧠", "✍", "✍️", "✂", "✂️", "↩", "↩️", "📦",
    "👀", "🖥", "🖥️", "⏰", "🛠", "🗑", "🗑️", "📝", "📋",
    "❗", "🚫", "✓", "✔", "✗", "✕", "×",
    "⚠", "·", "…", "→",
})

#: 下面两张表**只决定"这个 glyph 配哪个图标"**，**不再**是"文件动没动"的判据——同一个
#: `📁` 既可能是 `fs_list`（读）也可能是 `fs_copy`/`fs_mkdir`（写），同一个 `📄` 既是
#: `web_fetch`（读）又是 `fs_pdf_create`（写）。按图标判读写曾经让真的复制/删除文件的
#: 那一轮写下「只做了查看和读取，文件没有被改动」（第二轮 UI 复审 P0-1，信任级）。
#: 读写判据现在只有一处：:func:`file_fact` 按 `agent_progress.TOOL_SPECS` 的工具种类判。
#: （名字保留是给 `tests/test_assistant_visual_tokens.py` 的"加 glyph 必给图标"守卫用的，
#: 它钉的是图标表不许漂移，与判据无关。）
_READ_ONLY_GLYPHS = frozenset({"📁", "🔍", "📄", "👀"})
_WRITE_GLYPHS = frozenset({
    "✍", "✍️", "✂", "✂️", "📦", "🖥", "🖥️", "🧠", "↩", "↩️",
    "⏰", "🗑", "🗑️", "📝", "📋",
})

#: 步骤行首 glyph → **同语义矢量图标名**（`pet/context_menus/icons.py` 的既有语义名）。
#: 这张表由上面两个分组派生：键必须恰好等于 `_READ_ONLY_GLYPHS | _WRITE_GLYPHS`
#: （`tests/test_assistant_visual_tokens.py` 钉住），加一个 glyph 就得同时给它图标。
#: 图标只做分类，**不上屏文字**：emoji 不许出现在任何 QLabel 里（同一条守卫）。
STEP_ICON_NAMES = {
    # 文件 / 检索 / 屏幕：看目录 / 搜 / 读文件 / 看屏幕
    "📁": "file",
    "🔍": "search",
    "📄": "file",
    "👀": "screen",
    # 写 / 改 / 撤销 / 搬 / 记一条 / 跑命令
    "✍": "edit",
    "✍️": "edit",
    "✂": "edit",
    "✂️": "edit",
    "↩": "back",
    "↩️": "back",
    "📦": "download",
    "🧠": "pin",
    "🖥": "tools",
    "🖥️": "tools",
    # 定时任务 / 删除·恢复 / 改文档 / 任务账本（复审 P1-4：这五个以前落进通用工具箱
    # 图标，读起来像"被禁止"；删除/改文档/账本还把 emoji 原样显示在步骤文字里）
    # 删除取 `clear`（垃圾桶的下半截正是 🗑 的语义，也是会话列表「删除」用的那一枚）：
    # `remove` 画的是一个 ×，紧挨着步骤节点那个表示"完成"的 ✓ 会被读成"失败"。
    "⏰": "todo",
    "🗑": "clear",
    "🗑️": "clear",
    "📝": "edit",
    "📋": "todo",
}

#: 行首图标的颜色：**一律 muted**。成功/失败只由行尾那一枚小图形说（Kimi Code 参考
#: §3.3：`.tl-name` / `.tl-mono` 同色，状态色只在 `.tl-status`）——图标跟着状态变红变绿
#: 就是同一条事实画两遍，而且让整行读起来像告警。
STEP_ICON_COLOR = theme.INK_MUTED

#: 步骤种类 → 自绘状态图形的形态（与 `StatusGlyph` 的画笔语义同一套：
#: 完成=勾 / 进行中=圆环+点 / 失败=叉 / 停下=短横 / 其余=细圆环）。
STEP_GLYPH_STATES = {
    STEP_OK: glyph_mod.STATE_DONE,
    STEP_RUNNING: glyph_mod.STATE_RUNNING,
    STEP_FAILED: glyph_mod.STATE_FAILED,
    STEP_STOPPED: glyph_mod.STATE_STOPPED,
    STEP_NOTE: glyph_mod.STATE_PENDING,
}

#: 步骤行高下界（§1.3/§3：行高 ≥28）
#: 静态脉冲姿势的唯一出处是 `status_glyph.STATIC_PULSE`（画它的人在那一层）。
STATIC_PULSE = glyph_mod.STATIC_PULSE

STEP_ROW_MIN_HEIGHT = 28

#: 行尾那一格的最小宽度 = 状态图形 + 卡片内距 `MESSAGE_PAD_X`（"右轴"到动作之间那一小段）。
STEP_TAIL_WIDTH = StatusGlyph.SIZE + MESSAGE_PAD_X

#: 行尾状态图形与它左边内容（耗时 / 动作）之间的间隙（状态图形在这一格的右端，
#: 见 `_rebuild`——它不占行首那一列）
STEP_GLYPH_GAP = 8

#: 行首图标槽的边长：上游 Kimi Code 2.6.0 的 `--tl-gutter` = 20px，是个**固定方格**
#: （图标在格里居中，见 `STEP_ICON_SIZE`）。改前把图标本身当格子用（13px），于是"认得出
#: 工具"的行与"认不出"的行分别从 13 / 0 起排，同一块里出现两条文字轴。
STEP_ICON_SLOT = 20
#: 图标槽与文字之间的间隙（上游 `--tl-gap` = 8px）。
STEP_LEAD_GAP = 8
#: 文字起点 = 图标槽 + 间隙 = 28px（上游 `--tl-indent: calc(20 + 8)`：由两项算出来，
#: 不是手写一个 28）。展开区（这一步的完整输出）缩进同一条线——它属于这一行的正文，
#: 不另起一条竖轴。
STEP_TEXT_INDENT = STEP_ICON_SLOT + STEP_LEAD_GAP

#: 行首语义图标的**画出边长**（16 单位图标画在 13px 上）：它画在 `STEP_ICON_SLOT` 那个
#: 20px 方格的正中，所以图标中心永远落在格子的中线上。
STEP_ICON_SIZE = 13


def step_icon_name(line: str) -> str:
    """一行播报对应的语义图标名；认不出的前缀返回**空串**（不画图标）。

    改前认不出的一律落到 `"tools"`：多行工具行于是并排三枚一模一样的方块图标，既不说
    是什么、又挡住旁边的状态图形（ops5.5 复核 ⑥）。状态由 `StatusGlyph` 表达，图标只在
    "真的知道这一行是什么"时才出现。
    """
    glyph, _body = split_step_glyph(line)
    return STEP_ICON_NAMES.get(glyph, "")


#: 工具名 → 图标种类。工具行（`upsert_tool` 那条路）没有 emoji 前缀，按工具名分类；
#: 认不出的返回空串（同上：不画兜底方块）。
_TOOL_ICON_NAMES = (
    (("fs.read", "doc.read", "read_file", "fs.list", "fs.glob"), "file"),
    (("fs.search", "fs.grep", "search"), "search"),
    (("fs.write", "fs.edit", "fs.patch", "fs.delete", "fs.move", "doc.replace",
      "write_file", "edit_file"), "edit"),
    (("exec.run", "exec.start", "exec.stop", "run_command"), "tools"),
)


def tool_icon_name(tool_name: str, line: str = "") -> str:
    """工具行行首那枚图标的种类名；认不出返回空串。

    先认行里的 glyph（播报行的分类），再按工具名分类，两者都没有就不画——三个不同的
    工具必须是三枚不同的图标，不能共用同一枚"兜底方块"。
    """
    by_glyph = step_icon_name(line)
    if by_glyph:
        return by_glyph
    name = str(tool_name or "").strip().lower()
    for names, icon in _TOOL_ICON_NAMES:
        if name in names:
            return icon
    if name.startswith("exec."):
        return "tools"
    return ""


def split_step_glyph(line: str) -> tuple[str, str]:
    """把一行播报拆成 (前缀 glyph, 展示正文)。认不出的前缀原样留在正文里。"""
    text = str(line or "").strip()
    if not text:
        return "", ""
    for size in (2, 1):
        head = text[:size]
        if head in _STEP_GLYPHS:
            return head, text[size:].strip()
    token, _, rest = text.partition(" ")
    if token in _STEP_GLYPHS:
        return token, rest.strip()
    return "", text


def step_kind(line: str) -> str:
    """一行步骤的**语义**（只决定节点与颜色，**不改文字**）。

    可靠来源：播报行的前缀 glyph（`❗`/`🚫` = 失败/被拦下）、正文的「正在…」
    （`agent_progress` 的 PHASE_START 模板）、面板自己写的「失败：/已停下」。
    判断不出来的一律当普通记录（`note`）——不猜"未执行"，也不猜"已完成"。
    """
    glyph, body = split_step_glyph(line)
    text = body or str(line or "").strip()
    if text.startswith(("失败", "被拒", "没成功")) or glyph in {"❗", "🚫", "⚠", "×", "✗"}:
        return STEP_FAILED
    if "未完成" in text and ("停下" in text or "按用户要求" in text):
        return STEP_STOPPED
    if text.startswith("正在"):
        return STEP_RUNNING
    if glyph in _STEP_GLYPHS and glyph not in {"…", "·"}:
        return STEP_OK
    if text.startswith("✓"):
        return STEP_OK
    token = _line_state_token(text)
    if token:
        return tool_step_kind(outcome=token)
    return STEP_NOTE


def step_display_text(line: str) -> str:
    """屏幕上那一行的正文（去掉会与节点重复的前缀 glyph）。"""
    glyph, body = split_step_glyph(line)
    text = body if glyph else str(line or "").strip()
    return text.lstrip("✓ ").strip() if text else text


#: 终态时残留的那一步怎么读（P2，第二轮专项复审）。节点已经变灰（记录态），文字却
#: 还是「正在建提醒…」——屏上同时说了两件相反的事。
_UNFINISHED_PREFIX = "没做完："


def unfinished_step_text(text: str) -> str:
    """把「正在建提醒…」改成终态可用的实话：「没做完：建提醒」。

    只动**显示层**：`lines()` 与 `step["text"]` 保留播报原文（落盘、复制详情、
    "结果配对"都读原文）。冒号后面那半句仍是用户有用的事实（建的是哪一条提醒），
    改用逗号接上，读起来才不像两句话。
    """
    body = str(text or "").strip()
    while body.startswith("正在"):
        body = body[len("正在"):].lstrip()
    body = body.rstrip("…. ").strip()
    head, sep, tail = body.partition("：")
    if sep and tail.strip():
        return f"{_UNFINISHED_PREFIX}{head}，{tail.strip()}"
    return f"{_UNFINISHED_PREFIX}{body}" if body else _UNFINISHED_PREFIX.rstrip("：")


def line_is_step(line: str) -> bool:
    """这一行 `activity` 是不是**步骤播报**（重开旧会话时用它把两类行分回去）。

    判据只有两条，都是原文里的既成事实：行首带播报 glyph，或者 `step_kind` 认得出
    它是失败/停下/进行中（面板的 `fail()` / `stopped()` 写的那两句没有 glyph）。
    认不出来的行交给思考面板——不猜、不丢。
    """
    glyph, _body = split_step_glyph(line)
    if glyph:
        return True
    return step_kind(line) != STEP_NOTE


def _cell_get(cell, name, default=None):
    """投影行既可能是 dict（`as_dict()`），也可能是 `ToolRow` 本身：同一套读法。"""
    if isinstance(cell, dict):
        return cell.get(name, default)
    return getattr(cell, name, default)


def _media_cells(cell) -> list[dict]:
    """投影的图片事实 → 卡片上的机器字段（`MediaFact` 与它的 `as_dict()` 都收）。

    卡片**不解析**那句中文：缩放尺寸、副本/原图字节、`visionBasis` 都按字段带出去，
    谁要渲染都读同一份事实（N03 出口）。
    """
    items = _cell_get(cell, "media", ()) or ()
    out: list[dict] = []
    for item in items:
        if isinstance(item, dict):
            out.append(dict(item))
            continue
        as_dict = getattr(item, "as_dict", None)
        out.append(dict(as_dict() if callable(as_dict) else {}))
    return out


def tool_card(cell) -> dict | None:
    """投影的一行 → 界面的一张**结构化工具卡**（H0-F09）。

    认不出身份（没有 `operation_id`）就返回 None：没有身份的卡没法原地更新，
    宁可不动也不许按"看起来像同一句"去合并。

    行文分两段：`:text:` 是"中文动作 + 目标"（稳定，状态变化不改它），`:detail:`
    里的结果事实按需接在后面（失败写错误类、结果未知写"结果未知"）——把状态词塞进
    正文就是让每一行都在念机读串。图片被缩放/重编码后再发的那句人话来自投影的
    `step_detail`（副本、没送进模型、尺寸没量过各一句），机器字段另由 `:media:` 带出。
    """
    as_dict = getattr(cell, "as_dict", None)
    projection = dict(as_dict() if callable(as_dict) else cell or {})
    operation_id = str(_cell_get(projection, "operation_id", "") or "")
    turn_id = str(_cell_get(projection, "turn_id", "") or "")
    if not operation_id or not turn_id:
        return None
    state = str(_cell_get(projection, "state", "") or "")
    outcome = str(_cell_get(projection, "outcome", "") or "")
    base = str(_cell_get(projection, "text", "") or _cell_get(projection, "step_line", "") or "").strip()
    if not base:
        base = str(_cell_get(projection, "label", "") or "").strip() or "调用工具"
    clause = str(_cell_get(projection, "step_detail", "") or "").strip()
    return {
        "operation_id": operation_id,
        "turn_id": turn_id,
        "text": f"{base} · {clause}" if clause else base,
        "line": base,
        "detail": str(_cell_get(projection, "detail", "") or ""),
        "kind": tool_step_kind(state, outcome),
        "state": state,
        "outcome": outcome,
        "tool_name": str(_cell_get(projection, "tool_name", "") or ""),
        "summary": str(_cell_get(projection, "summary", "") or ""),
        "error_class": str(_cell_get(projection, "error_class", "") or ""),
        "exit_code": _cell_get(projection, "exit_code", None),
        # 还在跑（W9-UX §3.3）：行内秒表只对**这一档**起表，出结果就钉住。
        "running": tool_step_kind(state, outcome) == STEP_RUNNING,
        # 受作用域保护的完整结果引用（B19）：展开时按它分页读，不复制正文进新事实库。
        "output_ref": dict(_cell_get(projection, "output_ref", {}) or {}),
        # 图片事实（N03）：机器字段 + 一句摘要，卡片不再只剩一句拼好的 detail 文本。
        "media": _media_cells(projection),
        "media_text": str(_cell_get(projection, "media_text", "") or ""),
        # 产物（W58）：投影算好的那一栏，这里只拿过来。空 tuple = 这次没有产物，
        # 那一行就不给"打开"入口（没有死按钮）。
        "artifacts": artifacts_mod.facts_from_cell(projection),
        "projection": projection,
    }


class _StepToggle(QPushButton):
    """整行响应，箭头紧跟可见文字，目标中间省略。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("assistant-steps-toggle")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(ACTION_ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setFlat(True)
        self.arrow = Chevron(12, self, color=theme.INLINE_MUTED, angle=90, stem=False)
        self.arrow.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._action = self._suffix = ""

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, ACTION_ROW_HEIGHT)

    def sizeHint(self) -> QSize:  # noqa: N802
        width = self.fontMetrics().horizontalAdvance(self._action + self._suffix)
        return QSize(width + ACTION_ROW_HEIGHT, ACTION_ROW_HEIGHT)

    def describe(self, action, count, collapsed):
        self._action = action if collapsed else "工具证据"
        self._suffix = (" · " if self._action else "") + count + ("" if collapsed else " · 收起")
        self.setAccessibleName("展开工具步骤" if collapsed else "收起工具步骤")
        self.setAccessibleDescription(action + self._suffix)
        self.setToolTip(f"<qt>{escape(action + self._suffix)}</qt>")
        self.arrow.set_angle(90 if collapsed else 270)
        self._fit()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        fm = self.fontMetrics()
        gap = 6
        edge = self.width() - self.arrow.width() - MESSAGE_PAD_X
        room = edge - gap
        suffix = self._suffix
        if fm.horizontalAdvance(self._action + suffix) > room:
            suffix = suffix.replace(' · ', ' ')
            if fm.horizontalAdvance(self._action[:2] + '…' + suffix) > room:
                suffix = suffix.replace(' ', '')
        budget = max(0, room - fm.horizontalAdvance(suffix))
        clipped = fm.horizontalAdvance(self._action) > budget
        mode = Qt.TextElideMode.ElideRight if budget < fm.horizontalAdvance('读取文件…') else Qt.TextElideMode.ElideMiddle
        action = fm.elidedText(self._action, mode, budget)
        text = action + suffix
        self.setText(text.replace('&', '&&'))
        x = edge if clipped else fm.horizontalAdvance(text) + gap
        self.arrow.move(x, (self.height() - self.arrow.height()) // 2)


class StepBar(QWidget):
    """步骤轨迹：一步一行（行尾一枚状态图形），整轮结束后可以折叠成一行摘要。

    行内是**图标 + 名称 + 参数**（名称与参数同色），状态只在行尾——见 `_rebuild` 与
    Kimi Code 参考 §3.3。

    四条纪律（复审 P0-1 之后重写；H0-F10 追加第 4 条）：

    1. **一步只占一行**。播报层对同一个动作会先发"正在查看目录：x"（PHASE_START）
       再发"看完目录 x"（PHASE_OK），这里按 glyph 把它们**合并成一行**、状态原地推进
       （进行中 → ✓完成 / ×失败），不再并排两行；
    2. **同一时刻最多一行进行中**：新的"正在…"到达时，上一条还挂着的进行中降级为普通
       记录（它的结果没来，不假装完成）；
    3. **数据与显示分离**：`lines()` 保留播报原文（含 glyph，落盘与「复制详情」都读它），
       折叠与合并只发生在显示层。
    4. **摘要常显、详情默认折叠、toggle 双向可用**（F10）。运行中把每一行都摊在屏上
       又把 toggle 藏起来，等于给了"默认展开"却不给收起入口；现在默认只露
       首个可辨动作、目标和步数，运行时附「进行中」，点一下在摘要下展开。

    工具行有**身份**：`upsert_tool()` 按 `(turnId, operationId)` 原地推进同一张卡
    （F09）。字符串去重做不到这件事——同一次调用的"开始"和"结果"是两句话，两次真调用
    却可能拼出同一句话。

    **折叠态是记住的**（`expansion_preference`）：用户点一下的那一档会落进配置，下一轮
    重建的卡片直接按那一档起步。工具步骤和思考正文是不同类型的内容，因此各自维护折叠规则。
    """

    #: 用户亲手展开/收起（**只**在用户点击时发一次；`collapse()` / `reveal()` 这类程序
    #: 自己的收放不发）。
    expansion_preference = Signal(bool)

    def __init__(self, parent=None, *, clock=None, step_lines=None, expanded=False,
                 action_receipt=False) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-steps")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._action_receipt = action_receipt
        expanded = expanded or action_receipt
        #: 折叠时留几行（`ui_prefs.STEP_LINES` 的产品固定值；调用方仍可显式给 `step_lines`）。
        #: 它是**展示窗口**，不是事实：调用次数由 `_cards` 这份事实算（见 `tool_call_count`）。
        self._step_lines = max(1, int(step_lines or DEFAULT_STEP_LINES))
        #: 一行一个条目：`text` 是**原文**（落盘/复制详情读它），`key` 是工具调用身份
        #: `(turnId, operationId)`（有身份的行由 `upsert_tool` 原地推进），`kind` 是
        #: 结构化行自己带来的语义（空 = 由 `step_kind(text)` 推断）。
        #: 这是**展示窗口**（最多 `self._step_lines` 行）；调用次数由 `_cards` 这份事实算。
        self._entries: list[dict] = []
        #: 全部工具卡（事实，按 `(turnId, operationId)`）：摘要里的步数读它，不读行数。
        self._cards: dict[tuple[str, str], dict] = {}
        #: 每张卡的完整输出分页读口（B19）：只在展开时调用，不为它另存正文。
        self._readers: dict[tuple[str, str], object] = {}
        #: 已经按页读回来的完整输出（**读过的那些**，不是全量副本）与下一页游标。
        self._output_cache: dict[tuple[str, str], str] = {}
        self._output_offsets: dict[tuple[str, str], int] = {}
        self._output_errors: dict[tuple[str, str], str] = {}
        self.rewind_button = None
        self.rewind_turn = ""
        self._open_outputs: set[tuple[str, str]] = set()
        #: 点「打开产物」失败的那一句（W58）：挂到那一行的悬停描述上，静默等于没做。
        self._artifact_errors: dict[tuple[str, str], str] = {}
        #: 每一行的**真实耗时**（W9-UX §3.3）：`key → [起点, 钉住的秒数|None]`。
        #: 起点 = 第一次看到这一行"在跑"的那一刻（同一个可注入时钟）；结果回来就钉住。
        #: 为什么按行算而不只按整轮算：用户要判断的是"这一步还要等多久"，整轮一个数字
        #: 回答不了；而且并行的几步各自等的时间不一样。
        self._row_clock = clock or time.monotonic
        self._row_timers: dict[tuple[str, str], list] = {}
        self._steps: list[dict] = []
        self._rows: list[QWidget] = []
        #: F10：**详情默认折叠**（摘要常显）。用户点开之后 `_user_expanded` 压过系统。
        #: `expanded=True` 是"用户上一轮亲手摊开过"（`ui_prefs.steps_expanded`）：那一档
        #: 在下一轮重建的卡片上直接按展开起步，所以它同时占住用户意图位，系统随后的
        #: `collapse()` 不许把用户选的这一档折回去（与思考面板 `settle_thinking` 同一条）。
        self._collapsed = not expanded
        self._finalized = False
        #: A3 的**用户意图位**：系统可以替用户收起（终态第一次），但一旦用户自己动过手，
        #: 系统就不许再反着改回去。两者互斥（最后一次操作胜）。
        self._user_expanded = bool(expanded)
        self._user_collapsed = False
        #: 有一步正卡在"等用户授权"上：这一块不许被系统收起（用户自己收仍然有效）。
        self._hold_open = False
        self._rows_host = QWidget(self)
        self._rows_host.setObjectName("assistant-steps-rows")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(STEP_SUMMARY_PAD_X, 4, STEP_SUMMARY_PAD_X, 4)
        self._layout.setSpacing(2)
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        # 行与行紧贴：竖线的连续性靠"每行一块"，留出行距就等于在线上开缺口
        self._rows_layout.setSpacing(0)
        self.toggle = _StepToggle(self)
        self.toggle.clicked.connect(self._on_toggle)
        self.toggle_arrow = self.toggle.arrow
        self.toggle.hide()
        self._layout.addWidget(self.toggle)
        self._layout.addWidget(self._rows_host)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._elapsed_labels = {}
        # 进行中节点的脉冲：只在真的有"进行中"时走（600ms 一跳，代价可忽略）
        self._pulse = 0.0
        self._pulse_dir = 1.0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(600)
        self._pulse_timer.timeout.connect(self._on_pulse)
        self.hide()

    # ---- 数据 ------------------------------------------------------------
    def lines(self) -> list[str]:
        """全部行的**原文**（落盘、断言、"复制详情"都用它，不含自绘装饰）。"""
        return [entry["text"] for entry in self._entries]

    def text(self) -> str:
        return "\n".join(self.lines())

    def steps(self) -> list[dict]:
        """合并后的**逻辑步骤**（一步一条，供测试与自审读）。"""
        return [dict(step) for step in self._steps]

    def tool_cards(self) -> list[dict]:
        """这一轮的工具卡（按到达顺序，一张卡 = 一次真实调用）。"""
        return [dict(card) for card in self._cards.values()]

    def tool_call_count(self) -> int:
        """真实调用数（F09）：有身份的工具卡按 `(turnId, operationId)` 数。

        播报行（没有身份的老路径）按合并后的步数数。**不是**显示行数——一次调用的
        "开始"与"结果"是两行，两次调用也可能只有一行。
        """
        if self._action_receipt:
            return 0
        legacy = len([step for step in self._steps if not step.get("structured")])
        return len(self._cards) + legacy

    def tool_detail_text(self) -> str:
        """全部工具卡的展开明细（错误/退出码/输出摘要都在这里，F09）。"""
        return "\n".join(card["detail"] for card in self._cards.values()
                         if card.get("detail"))

    def reveal_tool_output(self, key, *, page_bytes: int = 8192, pages: int = 2) -> str:
        """「详情」按钮：读**下一段**完整输出并挂到那张卡上（B19）。

        每次点一下往后读一段（游标记在 `_output_offsets` 里），读到结果就并进那张卡的
        `detail`（悬停与无障碍描述都读它），然后重画。三条纪律：

        * 只读、只补，**不复制**一份正文进别的事实库（分页实现只有
          `harness_projection.read_output_pages` 一处）；
        * 读完（读不到更多）就把按钮收掉，不留一个点了没反应的入口；
        * 读失败把原因写进那张卡，不静默当"没有内容"。
        """
        card = self._cards.get(key)
        if not card:
            return ""
        reader = self._readers.get(key)
        if not reader:
            return ""
        offset = int(self._output_offsets.get(key, 0))
        try:
            chunk, next_offset = projection_mod.read_output_pages(
                type("_Row", (), {"output_ref": dict(card.get("output_ref") or {})})(),
                reader, offset=offset, page_bytes=page_bytes, pages=pages)
        except Exception as error:  # noqa: BLE001 - 读不出来要说，不许假装没有更多
            self._output_errors[key] = f"完整输出读不出来：{error}"
            self._rebuild()
            return ""
        if not chunk:
            ref = dict(card.get("output_ref") or {})
            self._output_offsets[key] = int(ref.get("total_bytes") or offset)
            self._rebuild()
            return ""
        self._output_offsets[key] = next_offset
        self._output_cache[key] = (self._output_cache.get(key, "") + chunk)[:OUTPUT_TAIL_MAX]
        self._output_errors.pop(key, None)
        self._rebuild()
        return chunk

    def tool_output_text(self, key) -> str:
        """这张卡已经读回来的完整输出（没读过 = 空串）。"""
        return str(self._output_cache.get(key) or "")

    def add_line(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        self._entries.append({"text": text, "key": None, "kind": ""})
        del self._entries[:-self._step_lines]
        self._after_change()

    def upsert_tool(self, cell, *, read_output=None) -> None:
        """按 `(turnId, operationId)` 原地推进一张工具卡（F09）。

        `cell` 是投影的一行（`harness_projection.ToolRow` 或它的 `as_dict()`，也就是
        面板视图 `tools` 里的那一份）。有身份的行永远**更新**，不追加：同一次调用的
        开始与结果是同一张卡；不同调用即使工具名/目标逐字相同也是两张卡。

        `read_output` 是完整结果的分页读口（B19）——它来自 `blob.read`，只对已被事件
        引用的摘要成立。这里只记住它，**不**在收到行的时候就把正文拉一份存下来。
        """
        card = tool_card(cell)
        if card is None:
            return
        key = (card["turn_id"], card["operation_id"])
        previous = self._cards.get(key)
        previous_projection = previous.get("projection") if previous else None
        projection_changed = previous_projection != card["projection"]
        previous_reader = self._readers.get(key)
        reader_availability_changed = bool(previous_reader) != bool(read_output)
        self._readers[key] = read_output
        if previous == card and not reader_availability_changed:
            return
        known = previous is not None
        self._cards[key] = card
        if previous is None or previous.get("running") != card["running"]:
            self._sync_row_timer(key, card)
        if not projection_changed and not reader_availability_changed:
            return
        for entry in self._entries:
            if entry["key"] == key:
                entry["text"] = card["text"]
                entry["kind"] = card["kind"]
                break
        else:
            if known:
                # 卡还在事实里，只是已经掉出展示窗口：**不许**因为一次结果回来就
                # 把它重新插到末尾（那会让旧调用冒充最新一步）。
                self._after_change()
                return
            self._entries.append({"text": card["text"], "key": key,
                                  "kind": card["kind"]})
            del self._entries[:-self._step_lines]
        self._after_change()

    # ---- 每行自己的耗时（W9-UX §3.3） -----------------------------------
    def _sync_row_timer(self, key, card) -> None:
        """按这一行的事实维护它的秒表：**开始跑就起表，出结果就钉住**。

        三条边界（都是"不许假装"的具体形状）：

        * 只在 `running` 为真时起表；一条早就结束的行（重开/历史）没有起点，
          也就**没有**秒数——拿"现在"当起点会显示一个看起来很精确的假数字；
        * 结果回来时把秒数钉住（`[起点, 秒数]`），之後再刷新也不会涨；
        * 同一行重复到达（原地推进）不重置起点，否则每一次状态更新都会把秒表清零。
        """
        running = bool(card.get("running"))
        timer = self._row_timers.get(key)
        if timer is None:
            if not running:
                return
            self._row_timers[key] = [float(self._row_clock()), None]
            return
        if timer[1] is not None or running:
            return
        timer[1] = max(0.0, float(self._row_clock()) - float(timer[0]))

    def row_elapsed_text(self, key) -> str:
        """这一行的耗时（运行中是到现在为止，终态是事实；<1 秒不显示）。"""
        timer = self._row_timers.get(key)
        if timer is None:
            return ""
        if timer[1] is not None:
            return _format_elapsed(timer[1])
        return _format_elapsed(max(0.0, float(self._row_clock()) - float(timer[0])))

    def text_for(self, key) -> str:
        """某张卡**显示的**那一行正文（含它自己的耗时）。没有这张卡 = 空串。"""
        if key not in self._cards:
            return ""
        return self._display_text_for_key(key)

    def tick_elapsed(self) -> None:
        """刷新所有**还在跑**的行的秒数（由气泡那只既有的 1 秒定时器驱动）。

        只重画有运行中行的那些文本节点（不重建整块）：用户可能正展开着某一行读明细，
        重建会把展开状态与滚动位置一起掀翻。
        """
        if self._finalized:
            return
        for key, label in self._elapsed_labels.items():
            elapsed = self.row_elapsed_text(key)
            if elapsed != label.text():
                label.setText(elapsed)
                label.setVisible(bool(elapsed))

    def _display_text_for_key(self, key) -> str:
        """`_display_text` 的行版：正文 + （运行中或已钉住的）耗时。"""
        step = None
        for candidate in self._steps:
            if candidate.get("key") == key:
                step = candidate
                break
        if step is None:
            return ""
        base = self._display_text(step)
        elapsed = self.row_elapsed_text(key)
        if not elapsed:
            return base
        card = self._cards.get(key) or {}
        if card.get("running"):
            return f"{base} · {elapsed}"
        # 终态那一行只在"跑过一段时间"时才带秒数（<1 秒的行加一个 `0 秒` 是噪音）
        return f"{base} · {elapsed}" if elapsed else base

    def _after_change(self) -> None:
        self._fold()
        self._rebuild()
        self._sync_pulse()
        self._sync_toggle()
        self.show()

    def _fold(self) -> None:
        """把条目折成"一步一行"：进行中的播报行被它的结果原地替换。

        有身份的条目（工具卡）**不参与**播报层的合并与降级：它的语义由真实状态决定，
        让一句"正在…"把它降成记录等于用播报覆盖事实。
        """
        steps: list[dict] = []
        for entry in self._entries:
            text = entry["text"]
            key = entry.get("key")
            if self._action_receipt:
                steps.append({"kind": STEP_NOTE, "glyph": "", "text": text})
                continue
            if key is not None:
                card = self._cards.get(key) or {}
                steps.append({
                    "kind": card.get("kind") or entry.get("kind") or STEP_NOTE,
                    "glyph": "",
                    "text": text,
                    "structured": True,
                    "key": key,
                })
                continue
            kind = step_kind(text)
            glyph, body = split_step_glyph(text)
            token = _line_state_token(text)
            if token:
                # 机读行（`动作 · 状态 · 目标`）：语义由状态词给，配对只能按（工具, 目标）。
                # 不参与播报层那套 glyph/动作名配对——那会把一条结果写进**别的目标**那一行。
                ident = _token_identity(text)
                if kind in (STEP_OK, STEP_FAILED, STEP_STOPPED):
                    for candidate in reversed(steps):
                        if (candidate.get("token") == ident
                                and candidate["kind"] == STEP_RUNNING):
                            candidate["kind"] = kind
                            break
                    else:
                        steps.append({"kind": kind, "glyph": "", "text": text,
                                      "token": ident})
                else:
                    steps.append({"kind": kind, "glyph": "", "text": text,
                                  "token": ident})
                continue
            if kind in (STEP_OK, STEP_FAILED, STEP_STOPPED):
                target = _running_match(steps, glyph, body)
                if target is not None:
                    target["kind"] = kind
                    if body:
                        target["text"] = body
                    continue
                steps.append({"kind": kind, "glyph": glyph, "text": body or text})
                continue
            if kind == STEP_RUNNING:
                # 上一条"正在…"还挂着：它的结果没来，降级成普通记录，不假装完成
                for step in steps:
                    if step["kind"] == STEP_RUNNING and not step.get("structured"):
                        step["kind"] = STEP_NOTE
                steps.append({"kind": kind, "glyph": glyph, "text": body or text})
                continue
            steps.append({"kind": kind, "glyph": glyph, "text": body or text})
        self._steps = steps


    def _display_kind(self, step: dict) -> str:
        """终态后不再把残留的"正在…"显示成进行中。"""
        if self._finalized and step["kind"] == STEP_RUNNING:
            return STEP_NOTE
        return step["kind"]

    def _display_text(self, step: dict) -> str:
        """这一行**显示**的正文：终态残留的「正在…」换成「没做完：…」。

        节点已经由 `_display_kind` 降成一枚灰环，文字却还是进行时，屏上就等于同时说了
        两件相反的事（P2，第二轮专项复审）。
        """
        if self._finalized and step["kind"] == STEP_RUNNING:
            return unfinished_step_text(step["text"])
        return step["text"]

    def _step_detail(self, step: dict) -> str:
        """这一行挂着的结果明细（悬停/可访问名读它）：只有工具卡有。"""
        key = step.get("key")
        if key is None:
            return ""
        card = self._cards.get(key) or {}
        return str(card.get("detail") or "")

    # ---- 脉冲 ------------------------------------------------------------
    def _sync_pulse(self) -> None:
        # 判据用**显示**出来的那一档：终态之后残留的"正在…"已经降级成记录，
        # 不该继续走 600ms 脉冲（A3 之后失败/等授权的一轮不再折叠，靠这条停表）。
        # 第二道闸是**系统动画开关**（`theme.motion_ms()`）：系统要求减少动画时表不转，
        # 节点钉在 `STATIC_PULSE` 这一档——环仍亮、点仍实心，读得出"在跑"，只是不动。
        active = (not self._collapsed) and any(
            self._display_kind(step) == STEP_RUNNING for step in self._steps)
        if active and theme.motion_ms(theme.MOTION_ENTER_MS) <= 0:
            if self._pulse_timer.isActive():
                self._pulse_timer.stop()
            self._park_pulse()
            return
        if active and not self._pulse_timer.isActive():
            self._pulse_timer.start()
        elif not active and self._pulse_timer.isActive():
            self._pulse_timer.stop()
            self._pulse = 0.0
            self._push_pulse()

    def _park_pulse(self) -> None:
        """把脉冲钉在静态姿势并按下去一次（不改相位时不必重画）。"""
        if self._pulse == STATIC_PULSE:
            return
        self._pulse, self._pulse_dir = STATIC_PULSE, 1.0
        self._push_pulse()

    def _push_pulse(self) -> None:
        """把当前相位推给所有"在跑"的行状态图形（停表那一支也复用它）。

        画这个相位的是 `StatusGlyph`（`_rebuild` 换掉旧的文本节点之后，行上的状态就是它）。
        """
        for row in self._rows:
            if row.property("kind") != STEP_RUNNING:
                continue
            for node in row.findChildren(StatusGlyph):
                node.set_pulse(self._pulse)

    def _on_pulse(self) -> None:
        self._pulse += 0.25 * self._pulse_dir
        if self._pulse >= 1.0:
            self._pulse, self._pulse_dir = 1.0, -1.0
        elif self._pulse <= 0.0:
            self._pulse, self._pulse_dir = 0.0, 1.0
        self._push_pulse()

    def pulse_active(self) -> bool:
        """进行中节点的脉冲定时器在跑吗（自审/测试读）。"""
        return self._pulse_timer.isActive()

    # ---- 折叠 ------------------------------------------------------------
    def collapsed(self) -> bool:
        return self._collapsed

    def summary_text(self) -> str:
        """摘要的计数与状态段。可见按钮和读屏描述另在开头加上首个动作。"""
        count = self.tool_call_count()
        running = any(self._display_kind(step) == STEP_RUNNING for step in self._steps)
        suffix = " · 进行中" if running and not self._finalized else ""
        return f"{count} 步{suffix} ›"

    def activity_text(self) -> str:
        """回合头使用的工作摘要；事实仍来自这一份步骤与调用计数。"""
        if not self._entries:
            return ""
        action = self._first_action()
        summary = self.summary_text().removesuffix(" ›")
        return f"{action} · {summary}" if action else summary

    def holds_open(self) -> bool:
        """这一步块此刻是不是被"等用户授权"拽着（系统不许收）。"""
        return bool(self._hold_open)

    def hold_open(self, hold: bool) -> None:
        """有一格执行在等用户授权：**系统**不许把它折进「N 步 ›」。

        只拦系统（`collapse()`）；用户自己点收起仍然有效——"默认可见"不是"不许收起"。
        正常路径上它由面板按执行快照的 `pending_confirm` 推动（见
        `AssistantPanel._on_exec_card_state`），不是死开关。

        F10 之后详情默认折叠，所以"等授权"这一步要由系统**摊开**：用户要批准的是哪一条
        命令，只藏在「1 步 ›」后面等于让他盲批。
        """
        self._hold_open = bool(hold)
        if self._hold_open:
            self.reveal()

    def keeps_open(self) -> bool:
        """系统**不许**替用户收起这一块吗（用户刚展开过 / 有一步在等授权）。"""
        if self._user_collapsed:
            return False
        return bool(self._user_expanded or self._hold_open)

    def user_collapsed(self) -> bool:
        """用户亲手收起过这一块（系统的 `reveal()` 不许再摊开它）。"""
        return bool(self._user_collapsed)

    def finalize(self) -> None:
        """整轮结束但**不折**：留下来的是现场（哪几步、哪步没做成）。

        失败的一轮与"等授权"的步骤走这条：`_finalized` 仍然要置上，否则残留的
        「正在…」会继续显示成进行中（那是假话）。
        """
        if not self._entries:
            return
        self._finalized = True
        self._rebuild()
        self._sync_pulse()
        self._sync_toggle()
        self.show()

    def collapse(self, *, final: bool = True) -> None:
        """整轮结束：收成一行摘要（节点与正文仍然在，点一下就展开）。

        A3：**系统不强收**。用户亲手展开过（`_user_expanded`）或还有一步在等授权
        （`_hold_open`）时，这里只把状态定下来（`finalize()`），不折；用户的意图位
        永远压过系统的自动收起。
        """
        if not self._entries:
            return
        # **定状态与折叠是两件事**（H0-F10）：详情默认就是折叠的，所以"已经折着"不能
        # 当成"不用收口"——否则残留的「正在…」永远不会降级，终态之后点开还能看到
        # 一条假装还在跑的步骤。
        if final:
            self.finalize()
        if self._collapsed:
            return
        if self.keeps_open():
            return
        self._collapsed = True
        self._apply_fold_state()
        self._sync_toggle()
        self._sync_pulse()
        self.show()

    def expand(self) -> None:
        """摊开详情。**摘要按钮不消失**（F10）：展开之后它变成「收起 ‹」。"""
        if not self._entries:
            return
        if self._collapsed:
            self._collapsed = False
            self._apply_fold_state()
        self._sync_toggle()
        self._sync_pulse()

    def reveal(self) -> None:
        """系统把现场摊开（失败那一轮要的"它走到哪一步没做成"）。

        用户亲手收起过就不动他（意图位压过系统），这是 `keeps_open()` 的同一套判据
        在"展开方向"上的那一半。
        """
        if self._user_collapsed or not self._entries:
            return
        self.expand()

    def _apply_fold_state(self) -> None:
        """把"折叠/展开"这一件事落到控件上（唯一落点，别处只改 `_collapsed`）。"""
        visible = not self._collapsed
        if self.property("expanded") is not visible:
            self.setProperty("expanded", visible)
            self.style().unpolish(self)
            self.style().polish(self)
        self._rows_host.setVisible(visible)
        for row in self._rows:
            row.setVisible(visible)

    def _sync_toggle(self) -> None:
        """摘要**常显**，且两个方向都点得动（F10）。

        过去：折叠时显示「N 步 ›」，展开时把 toggle 藏起来 ⇒ 一旦摊开就没有收起入口
        （运行中默认就是摊开的）。现在两个方向都用同一个按钮，文案与可访问名跟着方向走。
        """
        if not self._entries or self._action_receipt:
            self.toggle.hide()
            return
        self.toggle.describe(self._first_action(), self.summary_text().removesuffix(" ›"), self._collapsed)
        self.toggle.show()

    def _first_action(self) -> str:
        # 结构化卡按首次到达排序，不能因最近四行窗口滚动而改写起点。
        for card in self._cards.values():
            action = card['line']
            if action == '调用工具':
                name = card['tool_name']
                action = projection_mod.TOOL_LABELS.get(name, name)
                target = card['projection'].get('target')
                if action and isinstance(target, str) and target.strip():
                    action += ' ' + target
            if action:
                return ' '.join(action.split())
        for step in self._steps:
            if step.get('structured'):
                continue
            if step.get('token'):
                name, target = step['token']
                return f'{projection_mod.TOOL_LABELS.get(name, name)} {target}'.strip()
            text = step_display_text(self._display_text(step))
            if text and text not in {'调用工具', '进行中', '已完成'}:
                return ' '.join(text.split())
        return ''

    def _on_toggle(self, *_args) -> None:
        """用户亲手点的那一下：先记意图，再照做（意图位永远赢）。"""
        if self._collapsed:
            self._user_expanded = True
            self._user_collapsed = False
            self.expand()
        else:
            self._user_collapsed = True
            self._user_expanded = False
            self.collapse(final=self._finalized)
        # 只在这一条路上发偏好：程序自己的 `collapse()` / `reveal()`（终态收口、失败要
        # 摊开现场、等授权不许收）不经过这里，所以"系统替用户收的"不会被记成用户的选择。
        # 报的是点完之后**真的**处于哪一档：`collapse()` 在用户刚摊开过时会拒绝收
        # （`keeps_open`），那一刻屏上仍是展开，记成"收起"就是一句假话。
        self.expansion_preference.emit(not self._collapsed)

    # ---- 呈现 ------------------------------------------------------------
    def _rebuild(self) -> None:
        if self.rewind_button is not None:
            self.rewind_button.hide()
            self.rewind_button.setParent(self)
        write_key = next((step.get("key") for step in reversed(self._steps)
                          if (card := self._cards.get(step.get("key")))
                          and card["turn_id"] == self.rewind_turn
                          and card["tool_name"] in {"fs.write", "fs.patch", "fs.edit", "fs.delete", "fs.move"}), None)
        for row in self._rows:
            row.setParent(None)
            row.deleteLater()
        self._rows = []
        self._elapsed_labels.clear()
        for step in self._steps:
            kind = self._display_kind(step)
            row = QWidget(self._rows_host)
            row.setObjectName("assistant-step-row")
            row.setProperty("kind", kind)
            row.setProperty("evidenceRail", True)
            row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            header = QWidget(row)
            # 折叠时父布局尚未分配几何。给单行初值，展开后仍由换行内容决定高度。
            header.setMinimumHeight(ACTION_ROW_HEIGHT)
            header.resize(header.width(), ACTION_ROW_HEIGHT)
            outer = QVBoxLayout(row)
            outer.setContentsMargins(theme.EVIDENCE_RAIL_INSET, 0, 0, 0)
            outer.setSpacing(0)
            outer.addWidget(header)
            row_layout = QHBoxLayout(header)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(0)
            # 行首是**定宽的图标槽**（20px 方格 + 8px 间隙 = 文字从 28 起，上游 §3.3 的
            # `--tl-gutter` / `--tl-gap` / `--tl-indent`）。没有图标的行也留同样宽的槽：
            # 槽宽是这一行的语法，不是"有图标才有"的装饰——否则认不出工具的行走另一条轴。
            # 一行 = **图标 + 名称 + 参数**，状态只在行尾那一枚小图形（Kimi Code 参考
            # §3.3）。行首原来还占着一列状态图形：同一条事实一头一尾各说一遍，右边那枚
            # 才是"这一步怎么样了"的落点（`.tl-status` 在 `.tl-tail`，不在 `.tl-lead`）。
            # 有身份的行读"行版"正文（正文 + 它自己的耗时，W9-UX §3.3）；
            # 播报行照旧读 `_display_text`（它们没有秒表）。
            row_key = step.get("key")
            row_text = (self._display_text_for_key(row_key)
                        if row_key is not None else self._display_text(step))
            icon_name = ""
            if row_key is not None:
                card = self._cards[row_key]
                verb, _, parameter = " ".join(card["line"].split()).partition(" ")
                if not re.fullmatch(r"[一-鿿]+", verb):
                    verb, parameter = "调用", card["line"]
                # 动作与参数**分层**：「读取 · 项目笔记.md」。改前是 `读取(项目笔记.md)`
                # ——括号 + 紧贴的调用式读起来像调试输出（ops5.5 复核 ⑥）。
                target = parameter or card["tool_name"] or "工具"
                row_text = f"{verb} · {target}" if verb != target else verb
                # 工具种类图标：认得出才画（认不出就只剩行尾那枚状态图形，不画兜底方块）。
                icon_name = tool_icon_name(card["tool_name"], card["line"])
                # v3：动作行只有「图标 + 动作名 + 参数」，不再加一个「工具」名词标签
                # ——两段文字抢同一层，正是用户说"看着像工单"的来源。
                row_text = row_text.removeprefix("工具 ")
            if icon_name:
                icon_label = QLabel(header)
                icon_label.setObjectName("assistant-step-tool-icon")
                # 图标画在 20px 方格**正中**（`AlignCenter`），所以有无图标都不挪文字。
                icon_label.setFixedSize(STEP_ICON_SLOT, STEP_ICON_SLOT)
                icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                icon = tinted_icon(icon_label, icon_name, STEP_ICON_COLOR, STEP_ICON_SIZE)
                icon_label.setPixmap(icon.pixmap(STEP_ICON_SIZE, STEP_ICON_SIZE))
                row_layout.addWidget(icon_label, 0)
            else:
                row_layout.addSpacing(STEP_ICON_SLOT)
            row_layout.addSpacing(STEP_LEAD_GAP)
            text = QLabel(header)
            text.setMinimumWidth(0)
            text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            text.setText(row_text or self._display_text(step))
            text.setObjectName("assistant-step-text")
            text.setStyleSheet("padding: 0;")
            # 名称与参数**同色**（QSS 里 `assistant-step-text` 那一条 = muted）：不再按
            # `kind` 分色。旧做法让成功那行变墨色、失败那行变红——一屏工具行于是有四种
            # 文字色，读起来像告警面板；状态由行尾那一枚图形说。
            text.setWordWrap(True)
            text.setTextFormat(Qt.TextFormat.PlainText)
            if row_key is not None and self._cards[row_key]["tool_name"].startswith(
                    ("exec.", "fs.", "test")):
                text.setFont(theme.mono_font())
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            detail = self._step_detail(step)
            key = step.get("key")
            extra = self._output_cache.get(key) if key is not None else ""
            if extra:
                detail = (detail + "\n完整输出（已读回的一部分）：\n" + extra).strip()
            if detail:
                # 展开这一块就能看到"做了什么/对谁做/结果"；指针停在这一行上给出
                # 输入摘要、输出、错误与退出码（F09：这些事实过去整条丢掉）。
                text.setToolTip(detail)
                text.setAccessibleDescription(detail)
            row_layout.addWidget(text, 1)
            if self._action_receipt:
                self._rows_layout.addWidget(row)
                self._rows.append(row)
                continue
            # 行尾那一格：耗时、动作（读完整输出 / 打开产物 / 撤销）与状态图形都装进同一个
            # 容器，状态图形排在**最后**——它右侧贴住卡片右轴，动作只往左长。改前动作排在
            # 状态图形右边，"有输出"的行图形左移 24px、"有产物"的行再左移一段，同一列状态
            # 散成好几个右缘（用户实测六个），读起来像随手撒的。
            tail = QWidget(header)
            tail.setObjectName("assistant-step-tail")
            tail.setFixedHeight(ACTION_ROW_HEIGHT)
            tail.setMinimumWidth(STEP_TAIL_WIDTH)
            tail_layout = QHBoxLayout(tail)
            tail_layout.setContentsMargins(0, 0, MESSAGE_PAD_X, 0)
            tail_layout.setSpacing(STEP_GLYPH_GAP)
            tail_layout.addStretch(1)
            if key in self._row_timers:
                elapsed = self.row_elapsed_text(key)
                elapsed_label = QLabel(elapsed, tail)
                elapsed_label.setObjectName("assistant-inline-meta")
                elapsed_label.setVisible(bool(elapsed))
                self._elapsed_labels[key] = elapsed_label
                tail_layout.addWidget(elapsed_label)
            # 行尾那一枚 14px 状态图形：失败是红叉、**被取消/停下是灰短横**（faint，
            # 不是 danger——"被取消"不是"出错"）、在跑是脉冲环、其余是细圆环。
            node = StatusGlyph(STEP_GLYPH_STATES.get(kind, glyph_mod.STATE_PENDING), tail)
            row_layout.addWidget(tail, 0)
            card = self._cards.get(key, {})
            cached = self._output_cache.get(key, "")
            failure = self._output_errors.get(key) or card.get("error_class", "")
            raw = "\n".join(filter(None, (cached or card.get("summary"), failure)))
            reader = self._readers.get(key) is not None and bool(card.get("output_ref"))
            if raw or reader:
                # B19：完整输出按 `blob.read` 分页读，点一下往后读一页。
                # 没有引用/没有读口的行**没有**这个入口（不许凭摘要去猜别的内容）。
                more = QToolButton(row)
                more.setObjectName("assistant-step-output")
                opened = key in self._open_outputs
                more.setText("")
                # 带杆箭头：与步骤条尾部那枚**折角**（总折叠）形状不同——同一条
                # 消息里两个一模一样的箭头会读成"同一个控件出现两次"。
                more_arrow = Chevron(10, more, color=theme.INLINE_MUTED,
                                     angle=270 if opened else 90, stem=True)
                more_layout = QHBoxLayout(more)
                more_layout.setContentsMargins(0, 0, 0, 0)
                more_layout.addWidget(more_arrow, 0, Qt.AlignmentFlag.AlignCenter)
                more.setFixedHeight(ACTION_ROW_HEIGHT)
                more.setCursor(Qt.CursorShape.PointingHandCursor)
                more.setAutoRaise(True)
                more.setMinimumWidth(ACTION_ROW_HEIGHT)
                more.setCheckable(True)
                more.setChecked(opened)
                more.setAccessibleName("收起这一步的输出" if opened else "展开这一步的输出")
                output = InlineDetails(row)
                log = InlineLog(output)
                output.body.addWidget(log)
                # 展开区缩进到**文字列**（28 = 图标槽 + 间隙），右缘收到卡片右轴：
                # 改前它是自己的一套 24，于是"这一步的输出"另起一条竖轴。
                output.body.setContentsMargins(
                    STEP_TEXT_INDENT, 6, MESSAGE_PAD_X, 8)
                # Kimi Code 的渐进披露：先看三行结果，完整原文继续分页读取，
                # 不让一次工具输出把整段对话撑成日志墙。
                lines = raw.splitlines()
                log.set_lines(lines)
                log.setFixedHeight(min(len(lines), 3) * 18 + 2)
                log.setTabChangesFocus(True)
                log.setAccessibleName('步骤输出')
                if len(lines) > 3:
                    output.label('assistant-inline-meta').setText(f'还有 {len(lines) - 3} 行，滚动查看')
                if reader:
                    # 详情负责展开/收起；继续负责后段分页，不能把第二次点击变成停止阅读。
                    next_page = QToolButton(output)
                    next_page.setObjectName("assistant-step-output-more")
                    next_page.setText("继续")
                    next_page.setAutoRaise(True)
                    next_page.setAccessibleName("继续读取这一步的后续输出")
                    offset = int(self._output_offsets.get(key, 0))
                    total = int((card.get("output_ref") or {}).get("total_bytes") or 0)
                    next_page.setVisible(not total or offset < total)
                    next_page.clicked.connect(
                        lambda _checked=False, card_key=key: self.reveal_tool_output(card_key))
                    output.body.addWidget(next_page)
                outer.addWidget(output)
                output.setVisible(key in self._open_outputs and bool(raw))
                more.clicked.connect(
                    lambda _checked=False, card_key=key, box=output, fetch=reader, more_button=more:
                    self._toggle_tool_output(card_key, box, fetch, more_button))
                tail_layout.addWidget(more)
                error = self._output_errors.get(key)
                if error:
                    text.setToolTip(f"{detail}\n{error}".strip())
            facts = self._artifact_facts(key)
            if facts:
                # W58：这一行**真的产出了文件** ⇒ 给一个能点开的入口。
                # 没有产物时这整块不出现（不留死按钮）。
                tail_layout.addWidget(self._artifact_button(row, key, facts))
                problem = self._artifact_errors.get(key)
                if problem:
                    text.setToolTip(f"{detail}\n{problem}".strip())
            if key is not None and key == write_key and self.rewind_button is not None:
                tail_layout.addWidget(self.rewind_button)
                self.rewind_button.show()
            # 状态图形**最后**进这一格：它是这一行的终点，也是卡片右轴上那一个列。
            tail_layout.addWidget(node)
            self._rows_layout.addWidget(row)
            self._rows.append(row)
        self._apply_fold_state()
        self.update()

    def _toggle_tool_output(self, key, box, fetch, button):
        if key in self._open_outputs:
            self._open_outputs.remove(key)
            box.hide()
        else:
            self._open_outputs.add(key)
            if fetch:
                self.reveal_tool_output(key)
            else:
                box.show()
        opened = key in self._open_outputs
        button.setAccessibleName("收起这一步的输出" if opened else "展开这一步的输出")
        button.findChild(Chevron).set_angle(270 if opened else 90)

    def _artifact_facts(self, key):
        """这一行的产物清单（空 tuple = 没有产物，就不给入口）。"""
        if key is None:
            return ()
        return tuple((self._cards.get(key) or {}).get("artifacts") or ())

    def _artifact_button(self, host, key, facts):
        """「打开」：一份产物直接点开；多份给一个各自的菜单（每一条都能打开）。"""
        button = QToolButton(host)
        button.setObjectName("assistant-step-artifact")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoRaise(True)
        if len(facts) == 1:
            fact = facts[0]
            button.setText("打开")
            button.setToolTip(f"打开这份产物：{fact.path}")
            button.setAccessibleName(f"打开产物 {fact.name}")
            button.clicked.connect(
                lambda _checked=False, card_key=key, path=fact.path:
                self.open_artifact(card_key, path))
            return button
        menu = QMenu(button)
        for fact in facts:
            action = menu.addAction(fact.line())
            action.setToolTip(fact.path)
            action.triggered.connect(
                lambda _checked=False, card_key=key, path=fact.path:
                self.open_artifact(card_key, path))
        button.setMenu(menu)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setText(f"产物 {len(facts)}")
        button.setToolTip("这一行产出的文件，点开挑一个打开")
        button.setAccessibleName(f"打开产物（{len(facts)} 份）")
        return button

    def open_artifact(self, key, path) -> str:
        """点「打开」：真的去打开那一份产物；打不开就把原因挂回这一行。

        OS 出口只有一个（`artifacts.open_artifact`）：Windows 是"打开所在目录并选中该
        文件"，其它平台是打开所在目录。**打开失败要说**——静默就等于没做。
        """
        reason = str(artifacts_mod.open_artifact(path) or "")
        if reason:
            self._artifact_errors[key] = reason
            self._rebuild()
        elif key in self._artifact_errors:
            self._artifact_errors.pop(key, None)
            self._rebuild()
        return reason


class CodeBlock(QFrame):
    """围栏代码块：**整块**底色 + 边框 + 圆角，超宽行在块内横向滚动。

    复审 P0-3：之前逐行渲染成参差的灰条（每一行各有一段底色）。这里把整段代码交给一个
    只读文本框：底色/描边/圆角由 QSS 画在**块**上，超宽行只让块内横向滚动条出现，
    气泡宽度不动。

    A4 的三处实测结论（探针在 `.scratch/assistant-45-completion/a4-*.py`，报告见
    同目录 PR 报告）：

    1. `ProportionalHeight` 的单位是**百分比**：1.5 = 1.5%（近乎没有行高）。所以行高
       令牌改成了 `CODE_LINE_HEIGHT_PCT = 150`；
    2. `QPlainTextEdit` 的 `QPlainTextDocumentLayout` **完全不认**块格式行高（五种
       `LineHeightTypes` 的墨迹逐像素相同），`documentSize()` 还按"块数"报高度
       （50 行报 50），它的纵向滚动范围也因此算成"块数−可见行数"——17 行以上根本滚
       不到最后一行。`QTextEdit` 的富布局两者都对，所以容器换成了 `QTextEdit`；
    3. 块高不再按"行数 × 常量"猜，而是**量**排版器算出来的内容高度（`_content_height`）。
       含中文的行由回退字体排版，行高会比 ASCII 行高（真机 14 → 16），只有量出来才
       不会裁掉最后一行。

    语言标签来自 `_split_fences` **同一次**解析给出的围栏标记（`set_code(..., lang=)`），
    `code()` 保留旧的显示口径；复制按钮和选区读文本框保存的围栏原文。
    """

    #: 复制成功后按钮文案回落的时长（一次性 `singleShot`，不是常驻 timer）
    COPY_FEEDBACK_MS = 1200

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-code-block")
        self.setFrameShape(QFrame.Shape.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            theme.CODE_PAD_X, theme.CODE_HEADER_PAD_Y, theme.CODE_PAD_X, theme.CODE_PAD_Y)
        layout.setSpacing(0)

        # 块头：左边语言标签、右边复制。没有语言标记时标签隐藏（不编造语言名）。
        self.header = QWidget(self)
        self.header.setFixedHeight(theme.CODE_HEADER_HEIGHT)
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)
        self.language_label = QLabel("", self.header)
        self.language_label.setObjectName("assistant-code-lang")
        self.language_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.copy_button = QToolButton(self.header)
        self.copy_button.setObjectName("assistant-code-copy")
        self.copy_button.setText("复制")
        self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_button.setAutoRaise(True)
        self.copy_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.copy_button.setAccessibleName("复制这段代码")
        self.copy_button.clicked.connect(self.copy_code)
        self.language_label.hide()
        header_layout.addWidget(self.language_label, 0)
        header_layout.addStretch(1)
        header_layout.addWidget(self.copy_button, 0)
        layout.addWidget(self.header)

        self.view = SourceTextEdit(self)
        self.view.setObjectName("assistant-code-text")
        self.view.setReadOnly(True)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        # 内边距由**块的布局**给（对称），文档自己的 4px 边距会让上下不等
        self.view.document().setDocumentMargin(0)
        # 只读代码块没有可撤销的编辑：留着撤销栈只会让每次 `setPlainText` 多记一笔
        # （实测 16 行每次 delta 4.26ms → 1.82ms）
        self.view.document().setUndoRedoEnabled(False)
        self._font = QFont(theme.mono_family())
        self._font.setPixelSize(theme.CODE_PX)
        self.view.setFont(self._font)
        layout.addWidget(self.view)
        self._code = ""
        self._language = ""
        self._last_fit_width = -1

    # ---- 内容 ------------------------------------------------------------
    def code(self) -> str:
        return self._code

    def language(self) -> str:
        """围栏上标的语言（`_split_fences` 同一次解析的产物）；没有就是空串。"""
        return self._language

    def set_code(self, text: str, lang: str = "") -> None:
        source = str(text or "")
        previous = self._code
        self._code = "\n".join(source.splitlines()).rstrip()
        self._language = str(lang or "").strip()[:24]
        cursor = self.view.textCursor()
        anchor, position = cursor.anchor(), cursor.position()
        scroll = self.view.horizontalScrollBar()
        left = scroll.value()
        if self.view.set_source(source, display=self._code):
            # 只有真的重写过文档才需要重套块格式（`setPlainText` 会把它清掉）；
            # 文本没变时再 merge 一遍等于每个 delta 把整份文档重排一次，白烧。
            self._apply_line_height()
            if self._code.startswith(previous):
                if anchor != position:
                    cursor.setPosition(anchor)
                    cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
                    self.view.setTextCursor(cursor)
                scroll.setValue(left)
        self._sync_language()
        self._fit()

    def _sync_language(self) -> None:
        if self._language:
            self.language_label.setText(self._language)
            self.language_label.show()
        else:
            self.language_label.clear()
            self.language_label.hide()

    def _apply_line_height(self) -> None:
        """行高 150%（QTextEdit 的块格式，单位是百分比，见类 docstring 实测 1）。"""
        document = self.view.document()
        fmt = QTextBlockFormat()
        fmt.setLineHeight(
            theme.CODE_LINE_HEIGHT_PCT,
            QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        cursor = QTextCursor(document)
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.mergeBlockFormat(fmt)

    # ---- 高度 ------------------------------------------------------------
    def _content_height(self) -> float:
        """量排版器算出来的内容高度（不是"行数 × 常量"）。

        `CODE_MAX_ROWS` 行以内整份文档都在块里；超出时只取前 `CODE_MAX_ROWS` 行的
        底边，剩下的交给块内纵向滚动。
        """
        document = self.view.document()
        layout = document.documentLayout()
        rows = document.blockCount()
        shown = max(1, min(CODE_MAX_ROWS, rows))
        if shown < rows:
            return float(layout.blockBoundingRect(document.findBlockByNumber(shown - 1)).bottom())
        return float(layout.documentSize().height())

    def _hscroll_height(self) -> int:
        """横向滚动条会吃掉的高度（长行出现时才有）。

        `QTextEdit` 在"最宽行还差几像素就顶到 viewport"时就已经把滚动条摆出来（实测：
        宽 332 的视图里 324 宽的行就有 6px 的横向范围），而滚动条一出现又会让纵向
        viewport 变矮、进而冒出纵向滚动条——所以这里必须**提前**把它的高度记进块高。
        判据用排版器自己算的文档宽度，余量取一枚滚动条还多一点（`_SCROLLBAR_CUSHION`）：
        宁可多留 14px，也不让最后一行被压掉。
        """
        bar = self.view.horizontalScrollBar()
        height = int(bar.sizeHint().height())
        available = self.view.width()
        if available <= 0:
            return height  # 还没排版：先按"会有长行"记（块宽定下来后 resizeEvent 会重算）
        content_width = float(self.view.document().documentLayout().documentSize().width())
        if content_width > available - _SCROLLBAR_CUSHION:
            return height
        return 0

    def _fit(self) -> None:
        """块高 = 描边 + 头行 + 内容（实测）+ 内边距；块内滚动交给视图自己。"""
        view_height = int(math.ceil(self._content_height())) + self._hscroll_height()
        self.view.setFixedHeight(view_height)
        self.setFixedHeight(
            view_height + theme.CODE_HEADER_HEIGHT + theme.CODE_HEADER_PAD_Y
            + theme.CODE_PAD_Y + 2)
        self._last_fit_width = self.width()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        # 宽度变了，横向滚动条的有无也会变：重新记一遍账（高度没变就不动，不会打转）
        if int(event.size().width()) != self._last_fit_width:
            self._fit()

    # ---- 复制 ------------------------------------------------------------
    def copy_code(self) -> str:
        """提交围栏原文，不从显示文档读回；成功只在原按钮上改一句话。"""
        text = self.view.source
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
        self.copy_button.setText("已复制")
        QTimer.singleShot(self.COPY_FEEDBACK_MS, self._restore_copy_label)
        return text

    def _restore_copy_label(self) -> None:
        try:
            self.copy_button.setText("复制")
        except RuntimeError:  # 控件已随气泡销毁
            return

    def widest_line_px(self) -> int:
        metrics = QFontMetrics(self._font)
        widest = 0
        for line in self._code.splitlines() or [""]:
            widest = max(widest, metrics.horizontalAdvance(line))
        return int(widest) + theme.CODE_PAD_X * 2 + 8


def _running_match(steps: list[dict], glyph: str, body: str) -> dict | None:
    """找到这一条结果行"接管"的进行中步骤（同 glyph 优先，其次按动作名）。

    播报层成功行沿用工具 glyph（可以按 glyph 精确配对），失败/被拦下行换了 `❗`/`🚫`
    （配对只能靠文案）：结果文本以那条"正在…"去掉"正在"后的动作名开头，就认作同一步。

    有身份的工具卡（`structured`）**不参与**：它的"哪一步"由 `(turnId, operationId)`
    决定，让一句文案去认领它就是按看起来像不像来合并两次真调用。
    """
    for step in reversed(steps):
        if step.get("structured"):
            continue
        if step["kind"] == STEP_RUNNING and step["glyph"] == glyph:
            return step
    text = str(body or "").strip()
    if not text:
        return None
    for step in reversed(steps):
        if step.get("structured") or step["kind"] != STEP_RUNNING:
            continue
        core = step["text"].lstrip("正在").strip()
        label = core.split("：", 1)[0].strip()
        if label and text.startswith(label):
            return step
    return None


def _split_fences(text: str) -> list[tuple[str, str, str]]:
    """把正文切成「文本段 / 围栏代码段」，保持原始顺序。

    每段是 `(kind, body, lang)`：`lang` 是围栏上标的语言（没有就是空串）。语言标记在
    **这一次解析**里就取出来，渲染时不再扫第二遍——否则同一次渲染会有两份答案。
    文本段的 `lang` 恒为空串；代码段的 `body` 保留围栏之间的原文，包括行结束符。

    流式围栏有了正文就先显示，不等待闭合；已闭合的空围栏也保留复制入口。
    """
    segments: list[tuple[str, list[str], str]] = []
    buffer: list[str] = []
    code: list[str] = []
    lang = ""
    in_code = False
    for line in str(text or "").splitlines(keepends=True):
        match = _FENCE.fullmatch(line)
        if match:
            if in_code:
                segments.append(("code", code, lang))
                code = []
                lang = ""
                in_code = False
            else:
                if buffer:
                    segments.append(("text", buffer, ""))
                    buffer = []
                in_code = True
                lang = (match.group(1) or "").strip()
            continue
        (code if in_code else buffer).append(line)
    if in_code and code:
        segments.append(("code", code, lang))
    elif buffer:
        segments.append(("text", buffer, ""))
    out: list[tuple[str, str, str]] = []
    for kind, lines, segment_lang in segments:
        body = "".join(lines)
        if kind == "text":
            body = "\n".join(body.splitlines())
            if not body.strip():
                continue
        out.append((kind, body, segment_lang))
    return out


class AssistantBubble(QWidget):
    """A full-row user goal or an assistant response with progressive evidence.

    Wide assistant turns place the existing identity header in a separate anchor gutter;
    narrow turns restore it above the prose. Tool facts stay inline, and DeliveryLedger
    appears only for artifacts already supplied by tool projection.
    """

    #: 用户点了「重试」：面板据此把上一条用户消息重发一遍（不新增网络层）
    retry_requested = Signal()
    #: 用户点了「撤回这一轮」：带**这一格属于哪一轮**（turn id）。
    #: 为什么带参数而不像 `retry_requested` 那样空着：撤回作用在**指定的那一次**
    #: 回合上，而卡可以是历史里的任何一格——空参数的信号只能撤"最新那一轮"，
    #: 点旧卡却撤了新轮就是把 A 的结果套到 B 上。
    rewind_requested = Signal(str)
    #: 用户亲手展开/收起**工具步骤**（与上一条严格成对）。为什么两处都记：两个折叠区是
    #: 同一类东西（"这条轨迹现在摊开还是收着"），只记一个不记另一个，用户看到的就是
    #: "思考记得住、步骤记不住"——这会被当 bug 报（而且它确实是）。读侧在这里（下一张卡
    #: 按记住的那一档起步），写侧与思考同住 `harness_lane._remember_*_preference`。
    steps_preference = Signal(bool)

    def __init__(self, role: str, text: str = "", parent=None, *, pet_window=None,
                 config=None, on_open_log=None, clock=None, started_at=None) -> None:
        super().__init__(parent)
        self.role = str(role)
        self._state = STATE_DONE
        self._raw = ""
        self._conclusion = ""
        self._detail = ""
        self._file_fact = ""
        #: 卡头 `⋯` 菜单里的「打开记录」：由面板注入（没有入口时这一项不显示）
        self._on_open_log = on_open_log
        #: 面板自己的配置（失败时把"这条凭据被拒了"记到它名下，见 `_note_auth_refused`）
        self._config = config
        #: 用时的事实来源：起止都用同一个时钟（可注入，测试才好确定地推进）
        self._clock = clock or time.monotonic
        #: 这一格**开始观察**的时刻（构造时）；`:started_at:` 给的是**这一轮**真正的
        #: 起点（拿得到才给）。两者分开，是因为"重开一张卡"时它的重建时刻不是任务起点
        #: ——拿重建时刻冒充起点，用户就会看到「0 秒」这种看似精确的假话（H0-F10）。
        self._observed_at = float(self._clock()) if role == ROLE_ASSISTANT else 0.0
        self._started_at = (float(started_at) if started_at is not None
                            else self._observed_at)
        #: "turn" = 起点就是这一轮的开始（面板在派发那一刻建卡）；"observation" = 只知道
        #: 从什么时候开始看（重开的卡）。空串 = 这一格不该有用时（用户那侧）。
        self._elapsed_basis = "turn" if role == ROLE_ASSISTANT else ""
        self._elapsed_s: float | None = None
        #: 思考面板的"用户意图"位：用户在这条消息上展开过它，`settle_thinking()` 就不许
        #: 再把它折回去。每条消息单独记录，构造时均默认收起。
        self._thinking_user_opened = False
        self._thinking_guard = False
        self.setObjectName("assistant-row")
        self.setProperty("role", self.role)

        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(theme.MESSAGE_AVATAR_GAP)

        self.surface = QFrame(self)
        self.surface.setObjectName("assistant-bubble")
        self.surface.setProperty("role", self.role)
        self.surface.setProperty("state", self._state)
        self._max_width = (
            USER_MAX_WIDTH if self.role == ROLE_USER else ASSISTANT_MAX_WIDTH)
        self._available_width = 0
        self._natural = 0
        self.surface.setMaximumWidth(self._max_width)

        # A full-row goal brief anchors each turn; the assistant keeps a plain reading axis.
        self.avatar = None
        self.turn_anchor = None
        if self.role == ROLE_USER:
            self.surface.setAccessibleName("你的目标")
            self._row.addWidget(self.surface, 1, Qt.AlignmentFlag.AlignTop)
        else:
            self.avatar = PetAvatar(
                AVATAR_MESSAGE, self, pet_window=pet_window, config=config)
            self.turn_anchor = conversation_visual.make_turn_anchor(self)
            self._row.addWidget(self.turn_anchor, 0, Qt.AlignmentFlag.AlignTop)
            self._row.addWidget(self.surface, 1, Qt.AlignmentFlag.AlignTop)

        self._layout = QVBoxLayout(self.surface)
        #: 用户那一格的撤回入口（R3；运行中「停止并编辑」/ 结束「编辑后重发」）。
        #: **只有用户格有**，逻辑全在 `recall_action`，这里只是把手（见下面 USER 分支）。
        self.recall_action = None
        self.user_brief_label = None
        self.user_brief_layout = None
        if self.role == ROLE_USER:
            self._layout.setContentsMargins(
                QUOTE_PAD_LEFT, QUOTE_PAD_Y, QUOTE_PAD_RIGHT, QUOTE_PAD_Y)
            self.user_brief_label = QLabel("目标", self.surface)
            self.user_brief_label.setObjectName("assistant-user-brief")
            self.user_brief_layout = QHBoxLayout()
            self.user_brief_layout.setContentsMargins(0, 0, 0, 0)
            self.user_brief_layout.setSpacing(12)
            self.user_brief_layout.addWidget(
                self.user_brief_label, 0, Qt.AlignmentFlag.AlignTop)
            from . import recall_action as recall_action_mod

            self.recall_action = recall_action_mod.attach(self)
        else:
            self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(BUBBLE_LAYOUT_SPACING)

        self.role_label = None
        self.turn_header = None
        self.state_tag = None
        self.elapsed_label = None
        #: 运行中刷新用时的定时器（只有助手这一侧有；用户那侧永远是 None）
        self._elapsed_timer = None
        self.head = None
        self.menu_button = None
        self.thinking = None
        self.steps = None
        self.delivery = None
        self.conclusion_label = None
        self.detail_label = None
        self.copy_button = None
        #: 回答之后的动作行（复制 / 失败时重试）；显隐由 `_sync_action_row` 算
        self.action_row = None
        self.rewind_button = None
        #: 卡上「撤回这一轮」指向的回合 id（空串 = 没有入口）。
        self._rewind_turn = ""
        if self.role == ROLE_ASSISTANT:
            self.turn_header = TurnHeader(self.avatar, self.surface)
            self.role_label = self.turn_header.role_label
            self._layout.addWidget(self.turn_header)
            self.runtime_row = QWidget(self.surface)
            self.runtime_row.setObjectName("assistant-runtime-row")
            self.runtime_row.setFixedHeight(ACTION_ROW_HEIGHT)
            runtime = QHBoxLayout(self.runtime_row)
            runtime.setContentsMargins(0, 0, 0, 0)
            runtime.setSpacing(RUNTIME_ROW_SPACING)
            self.runtime_symbol = StatusGlyph(glyph_mod.STATE_PENDING, self.runtime_row)
            self.runtime_text = QLabel(self.runtime_row)
            self.runtime_text.setObjectName("assistant-inline-title")
            self.elapsed_label = QLabel(self.runtime_row)
            self.elapsed_label.setObjectName("assistant-inline-meta")
            self.runtime_stop = QPushButton("停止", self.runtime_row)
            self.runtime_stop.setObjectName("assistant-inline-action")
            self.runtime_stop.setFixedHeight(ACTION_ROW_HEIGHT)
            self.runtime_stop.clicked.connect(self._request_stop)
            self._retry_short = QPushButton("重试", self.runtime_row)
            self._retry_short.setObjectName("assistant-inline-action")
            self._retry_short.setFixedHeight(ACTION_ROW_HEIGHT)
            # 这一枚按钮的文字与落点**都**按这一轮的失败种类变（凭据被拒时是「去填密钥」），
            # 所以只接一个分派口，不在这里绑定"重试"那一个动作。
            self._retry_short.clicked.connect(self._on_short_action)
            self._retry_short.hide()
            runtime.addWidget(self.runtime_symbol)
            # 标题**不吃余量**：余量归行尾那一条弹性，重试因此紧跟文字（`state_row.
            # fit_state_text` 把上限钉在这段文字自己的单行宽度上）。旧写法
            # `addWidget(self.runtime_text, 1)` 让标题吃掉整行余量，失败卡上"标题 → 重试"
            # 实测隔了 589px，读起来像两个不相干的东西。
            runtime.addWidget(self.runtime_text)
            runtime.addWidget(self.elapsed_label)
            runtime.addWidget(self._retry_short)
            runtime.addWidget(self.runtime_stop)
            runtime.addStretch(1)
            self._stopping = False
            #: 这一轮的失败是不是**凭据/权限**那一档（`is_credential_failure`）：是的话
            #: 唯一那枚动作改叫「去填密钥」——同一把钥匙再试一百次还是同一个 401。
            self._fix_key_needed = False
            self.runtime_row.hide()
            self._layout.addWidget(self.runtime_row)

            # 失败/停下：先给一句人话结论，再给降级的技术细节与复制入口。
            self.conclusion_label = QLabel("", self.surface)
            self.conclusion_label.setObjectName("assistant-conclusion")
            self.conclusion_label.setWordWrap(True)
            self.conclusion_label.setTextFormat(Qt.TextFormat.PlainText)
            self.conclusion_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.conclusion_label.hide()

            # "没有改动任何文件…"独立成第二行正文色（不埋在灰色技术细节里）
            self.file_fact_label = QLabel("", self.surface)
            self.file_fact_label.setObjectName("assistant-file-fact")
            self.file_fact_label.setWordWrap(True)
            self.file_fact_label.setTextFormat(Qt.TextFormat.PlainText)
            self.file_fact_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.file_fact_label.hide()
            # 两行结论**放在一个盒子里**（缩进给盒子，不挪文字）：它们要与运行态标题的
            # **文字**同列。`QLabel.setIndent` 只挪文字、控件左沿不变，量出来仍然差
            # 22px，所以缩进落在容器上（与 `task_tree_view` 的展开明细同一条做法）。
            self._conclusion_box = QVBoxLayout()
            self._conclusion_box.setContentsMargins(0, 0, 0, 0)
            self._conclusion_box.setSpacing(self._layout.spacing())
            self._conclusion_box.addWidget(self.conclusion_label)
            self._conclusion_box.addWidget(self.file_fact_label)
            self._layout.addLayout(self._conclusion_box)

            # 技术细节默认折叠：点「技术详情 ›」才展开
            self.detail_toggle = QPushButton("技术详情 ›", self.surface)
            self.detail_toggle.setObjectName("assistant-detail-toggle")
            self.detail_toggle.setFlat(True)
            self.detail_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
            self.detail_toggle.setAutoDefault(False)
            self.detail_toggle.setAccessibleName("展开技术详情")
            self.detail_toggle.clicked.connect(self._on_detail_toggle)
            self.detail_toggle.hide()
            detail_row = QHBoxLayout()
            detail_row.setContentsMargins(0, 0, 0, 0)
            detail_row.addWidget(self.detail_toggle, 0)
            detail_row.addStretch(1)
            self._layout.addLayout(detail_row)

            self.detail_label = QLabel("", self.surface)
            self.detail_label.setObjectName("assistant-detail")
            self.detail_label.setProperty("tier", "detail")
            self.detail_label.setWordWrap(True)
            self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
            self.detail_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.detail_label.hide()
            # 失败块的正文（原始错误）同样让开图形那一列，见 `_conclusion_box`。
            self._detail_box = QVBoxLayout()
            self._detail_box.setContentsMargins(0, 0, 0, 0)
            self._detail_box.addWidget(self.detail_label)
            self._layout.addLayout(self._detail_box)

            # 助手这格不用表情前缀：标题保持中性的「思考中… / 思考过程」。
            # A4：也不报字数——「（N 字）」既能反推思考原文有多长，替换后的长度又是一条
            # 侧信道，所以整条长度信息在这个宿主里一起去掉（聊天窗默认仍照旧报）。
            # `live_preview_lines=2`：流式期间只露最后两行（上游 thinking.ts:151-156）。
            # 工作面板把整段思考实时铺开，会把正文挤成一条越来越长的灰墙。
            self.thinking = ThinkingPanel(
                self.surface, self._layout, self, icons=False, show_char_count=False,
                live_preview_lines=2)
            # 共享 ThinkingPanel 自带一条**内联**样式表（聊天窗的灰调），内联样式优先级
            # 高于祖先 QSS，从 `assistant_styles.qss` 改不动它，所以在落点上覆盖一次。
            self.thinking.toggle.setStyleSheet(
                "QToolButton#thinking-toggle { border: none; background: transparent;"
                " padding: 1px 0; font-size: %dpx; text-align: left; color: %s; }"
                "QToolButton#thinking-toggle:hover { color: %s; }"
                % (theme.AUX_PX, theme.INK_MUTED, theme.PRIMARY))
            self.thinking.body.setStyleSheet(
                "QLabel#thinking-body { font-size: 12px; padding: 2px 8px 2px 12px;"
                " margin: 2px 0 6px; border-left: 2px solid %s; color: %s; }"
                % (theme.LINE_STRONG, theme.INK_MUTED))
            # A3：记下**用户亲手**展开/收起思考面板这件事。`ThinkingPanel` 里没有任何
            # "这是谁改的"信息（`finish()` 也会 setChecked），所以程序自己的那几次改写
            # 走 `_thinking_guard`，只有守卫关着时到达的 toggled 才算用户意图。
            self._thinking_guard = True
            self.thinking.toggle.setChecked(False)
            self.thinking.body.hide()
            self._thinking_guard = False
            self.thinking.toggle.toggled.connect(self._on_thinking_toggled)

            # 工作步骤作为回答后的渐进披露；无正文时仍立即显示当前动作。
            # `expanded` = 上一轮亲手摊开过没有（界面偏好）；**留几行不是偏好**：
            # `DEFAULT_STEP_LINES`（= `ui_prefs.STEP_LINES`，固定 4 行）是唯一判据，
            # 卡片不再读配置（2026-11-30 设置瘦身：档位与设置行一起删掉）。
            self.steps = StepBar(
                self.surface, clock=self._clock,
                expanded=ui_prefs.steps_expanded(self._config))
            self.steps.expansion_preference.connect(self.steps_preference.emit)
            self._elapsed_timer = QTimer(self)
            self._elapsed_timer.setInterval(ELAPSED_TICK_MS)
            self._elapsed_timer.timeout.connect(self.tick_elapsed)

        # 正文按「文本段 / 代码块」交替排：代码块是独立控件（整块底色、块内横向滚动），
        # 不再让 QLabel 逐行画参差的灰条（复审 P0-3）。`self.body` 仍是第一个文本段，
        # 字号/度量都读它（旧读法保持可用）。
        self._body_box = QVBoxLayout()
        self._body_box.setContentsMargins(0, 0, 0, 0)
        self._body_box.setSpacing(8)
        self.body = self._make_text_label()
        self._body_box.addWidget(self.body)
        # 构造时还没有正文：先不上屏。没有正文的失败卡（模型都没连上）留一条 18px 空行，
        # 在「技术详情」和「复制/重试」之间变成一段没有意义的空白（第二轮 UI 复审 P1-5）。
        # 正文一到，`_render_body` 按段内容自己把它显出来。
        self.body.hide()
        if self.user_brief_layout is not None:
            self.user_brief_layout.addLayout(self._body_box, 1)
            self._layout.addLayout(self.user_brief_layout)
        else:
            self._layout.addLayout(self._body_box)
        if self.steps is not None:
            self._layout.addWidget(self.steps)
            self.delivery = conversation_visual.DeliveryLedger(self.surface)
            self._layout.addWidget(self.delivery)
        self._body_widgets: list[QWidget] = [self.body]
        self._segment_kinds: list[str] = ["text"]

        # 正文后的收尾行保留固定高度；复制按钮仅在悬停/聚焦时显现，失败轮重试由顶部状态行承载。
        # `retry_button` 保留为既有公共读法，但指向同一个控件，不再创建第二枚按钮。
        self.action_row = QWidget(self.surface)
        self.action_row.setObjectName("assistant-turn-actions")
        self.action_row.setFixedHeight(ACTION_ROW_HEIGHT)
        action_buttons = QHBoxLayout(self.action_row)
        action_buttons.setContentsMargins(0, 0, 0, 0)
        action_buttons.setSpacing(4)
        self.copy_button = QPushButton("复制", self.action_row)
        self.copy_button.setObjectName("assistant-turn-action")
        self.copy_button.setIcon(tinted_icon(self.copy_button, "copy", theme.INK_MUTED, 13))
        self.copy_button.setIconSize(QSize(13, 13))
        self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_button.setAutoDefault(False)
        self.copy_button.setFlat(True)
        self.copy_button.setFixedHeight(ACTION_ROW_HEIGHT)
        self.copy_button.setAccessibleName("复制这一轮的内容")
        self.copy_button.clicked.connect(self.copy_conclusion)
        self.retry_button = getattr(self, "_retry_short", None)
        if self.retry_button is not None:
            self.retry_button.setProperty("tone", "primary")
            self.retry_button.setAccessibleName("重试这一轮")
        self._copy_opacity = QGraphicsOpacityEffect(self.copy_button)
        self._copy_opacity.setOpacity(0.0)
        self.copy_button.setGraphicsEffect(self._copy_opacity)
        self.copy_button.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        action_buttons.addWidget(self.copy_button, 0)
        action_buttons.addStretch(1)
        if self.recall_action is not None:
            # 撤回与复制**同一行**：hover 一次只出一行，不叠第二个动作行。
            self.recall_action.attach_to(action_buttons)
        # 动作行按"最新一轮 / hover / 焦点"算显隐，所以这里先收起来等第一次同步
        self._hovered = False
        self.action_row.show()
        if self.user_brief_layout is not None:
            self.user_brief_layout.addWidget(self.action_row, 0, Qt.AlignmentFlag.AlignTop)
        else:
            self._layout.addWidget(self.action_row)

        if self.steps is not None:
            self.rewind_button = QPushButton("撤销", self.steps)
            self.rewind_button.setObjectName("assistant-rewind")
            self.rewind_button.setAutoDefault(False)
            self.rewind_button.setAccessibleName("撤回这一轮改过的文件")
            self.rewind_button.clicked.connect(self._emit_rewind)
            self.rewind_button.hide()
            self.steps.rewind_button = self.rewind_button

        self.exec_host = QFrame(self.surface)
        self.exec_host.setObjectName("assistant-exec-host")
        self._exec_layout = QVBoxLayout(self.exec_host)
        self._exec_layout.setContentsMargins(0, 0, 0, 0)
        self._exec_layout.setSpacing(6)
        self.exec_host.hide()
        self._layout.addWidget(self.exec_host)

        # 正文增量的合并窗口（见 `append_text`）：一拍最多重排一次，首段仍走领先沿立刻
        # 可见。定时器挂在气泡上——气泡销毁它随之销毁，不会有谁在别处替一个已经不存在的
        # 正文计时。
        self._stream_pending = False
        self._stream_timer = QTimer(self)
        self._stream_timer.setSingleShot(True)
        self._stream_timer.setInterval(STREAM_TEXT_INTERVAL_MS)
        self._stream_timer.timeout.connect(self._on_stream_tick)

        self.set_content(text)

    # ---- 正文 ------------------------------------------------------------
    def text(self) -> str:
        return self._raw

    def _make_text_label(self) -> QLabel:
        label = QLabel(self.surface)
        label.setObjectName("assistant-bubble-body")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return label

    def set_content(self, text: str) -> None:
        """整段替换正文（恢复 / durable 重建 / 终态）：权威正文一到位就重排。

        它**自己**就是重排点，所以 `append_text` 攒下的那点增量在这里被丢掉了：那一段是
        这份正文的前缀，重排完照样在屏幕上（`_paint_stream(coalesce=False)` 同时停表）。
        """
        self._raw = str(text or "")
        self._paint_stream(coalesce=False)

    def append_text(self, text: str) -> None:
        """流式增量：正文长过 `STREAM_EAGER_CHARS` 之后一拍只重排一次。

        为什么必须合并：一次重排要把**整篇**重新解析一遍（Markdown 解析 + 建
        `QTextDocument` + 回 HTML），而增量是逐 token 来的——长答案逐帧重排就是 O(n²)：
        实测 20000 字的回答按 1000 条增量喂进来，重排 1000 次、占住 GUI 线程 12 秒。
        两个流式投影（`harness_lane.on_view` 与 `panel._on_delta`）都走这一个入口，所以
        新老引擎没有第二条没被合并的路径。

        短正文不合并（`STREAM_EAGER_CHARS` 以内逐条上屏）：那个量级重排一次不到 2ms，
        攒一拍的唯一效果是把首字与代码块的上屏往后推。长过之后，首条与每一拍之后的
        第一条仍在**领先沿**立刻上屏，中间到达的合并进下一次到点。

        收口在 `_flush_stream_text`（终态 / 取消 / 出错）与 `set_content`（整段替换），
        最后一段不会留在缓冲里。
        """
        self._raw += str(text or "")
        self._stream_pending = True
        if self._stream_timer.isActive():
            return  # 这一拍还没到点：攒着，到点由 `_on_stream_tick` 一次重排
        self._paint_stream(coalesce=len(self._raw) > STREAM_EAGER_CHARS)

    def _paint_stream(self, *, coalesce: bool) -> None:
        """把攒下的增量重排上屏；`coalesce` 从这一拍开窗，否则停表（收口）。"""
        self._stream_pending = False
        self._render_body()
        if self.role == ROLE_ASSISTANT and not self.runtime_row.isHidden():
            self._sync_elapsed()
        self._refresh_width_floor()
        if coalesce:
            self._stream_timer.start()
        else:
            self._stream_timer.stop()

    def _flush_stream_text(self) -> None:
        """把最后一段增量补上屏并停表（终态 / 取消 / 出错这三条路径的收口）。"""
        if self._stream_pending:
            self._paint_stream(coalesce=False)
        else:
            self._stream_timer.stop()

    def _on_stream_tick(self) -> None:
        """一拍到点：重排这期间攒下的增量，并从这一拍继续开窗。

        为什么要接着开窗：不开的话，窗口会在每次重排之后就关掉，下一条增量于是立刻
        重排——合并退化成"每两条增量合并一次"，长答案照样是 O(n²)。
        """
        if self._stream_pending:
            self._paint_stream(coalesce=True)

    def _segments(self) -> list[tuple[str, str, str]]:
        if self.role == ROLE_USER:
            return [("text", self._raw, "")]
        segments = _split_fences(self._raw)
        return segments or [("text", "", "")]

    def code_blocks(self) -> list["CodeBlock"]:
        """正文里的代码块（自审/测试读）。"""
        return [widget for widget in self._body_widgets if isinstance(widget, CodeBlock)]

    def _pause_for_selection(self) -> None:
        panel = self.window()
        if hasattr(panel, '_stick_to_bottom'):
            panel._stick_to_bottom = False

    def _render_body(self) -> None:
        segments = self._segments()
        kinds = [kind for kind, _body, _lang in segments]
        if kinds != self._segment_kinds or not self._body_paired_with(segments):
            self._rebuild_body(segments)
        for widget, (kind, body, lang) in zip(self._body_widgets, segments):
            if isinstance(widget, CodeBlock):
                widget.set_code(body, lang)
                continue
            text = self._render(body)
            selected = widget.selectedText()
            if selected:
                self._pause_for_selection()
            if text != widget.text():
                start = widget.selectionStart()
                widget.setText(text)
                if selected:
                    widget.setSelection(start, len(selected.encode('utf-16-le')) // 2)
                    if widget.selectedText() != selected:
                        widget.setSelection(0, 0)
            widget.setVisible(bool(body.strip()))

    def _body_paired_with(self, segments: list[tuple[str, str, str]]) -> bool:
        """`_body_widgets` 是否仍与 `segments` 逐格对应（长度 + 每格段类型）。

        按位置更新内容的前提就是这个对应关系：一旦错位一格，代码会被写进文本 label、
        真正可见的 `CodeBlock` 停在旧内容。对不上就整段重建，不按位置硬写。
        """
        if len(self._body_widgets) != len(segments):
            return False
        return all(
            isinstance(widget, CodeBlock) == (kind == "code")
            for widget, (kind, _body, _lang) in zip(self._body_widgets, segments))

    def _rebuild_body(self, segments: list[tuple[str, str, str]]) -> None:
        # 流式追加新段时保留前缀，尤其是代码块自己的横向滚动和选区。
        keep = 0
        for widget, (kind, _, _) in zip(self._body_widgets, segments):
            if isinstance(widget, CodeBlock) != (kind == 'code'):
                break
            keep += 1
        for widget in self._body_widgets[keep:]:
            self._body_box.removeWidget(widget)
            if widget is not self.body:
                widget.setParent(None)
                widget.deleteLater()
        del self._body_widgets[keep:]
        text_used = self.body in self._body_widgets
        if not text_used:
            self._body_box.removeWidget(self.body)
        for kind, _, _ in segments[keep:]:
            if kind == 'code':
                widget = CodeBlock(self.surface)
                widget.view.selectionChanged.connect(self._code_selection_changed)
            elif not text_used:
                widget = self.body
                text_used = True
            else:
                widget = self._make_text_label()
            self._body_box.addWidget(widget)
            self._body_widgets.append(widget)
        # `self.body` 在没配上文本段时只是**隐藏占位**（字号/度量还读它）：它没有对应的
        # segment，所以只能留在配对表外面，否则整条正文会错位一格（纯代码开头的流式回答
        # 就是从这里开始的）。配上第一段文本时才由上面的循环把它放进配对表。
        if not text_used:
            self.body.setText("")
            self._body_box.insertWidget(0, self.body)
            self.body.hide()
        self._segment_kinds = [kind for kind, _body, _lang in segments]

    def _code_selection_changed(self):
        if self.sender().textCursor().hasSelection():
            self._pause_for_selection()

    # ---- 轻量操作行：⋯ 菜单 ---------------------------------------------
    def elapsed_seconds(self) -> float | None:
        """这一轮用了多少秒；不知道就是 None（**不拿别的时刻顶上**）。

        三种来源按可信度排：终态钉住的事实 → 运行中"到现在"的实时值 → 都没有。
        "重开的卡"属于第三种：它只知道从什么时候开始看，不知道这一轮什么时候开始。
        """
        if self.role != ROLE_ASSISTANT:
            return None
        if self._elapsed_s is not None:
            return self._elapsed_s
        if self._elapsed_basis != "turn":
            return None
        if self._state in (STATE_DONE, STATE_FAILED, STATE_STOPPED):
            return None
        return max(0.0, float(self._clock()) - self._started_at)

    def elapsed_basis(self) -> str:
        """用时的依据：`turn`（这一轮） / `observation`（只从重开那一刻看）。"""
        return str(self._elapsed_basis or "")

    def elapsed_text(self) -> str:
        """这一轮跑了多久（终态是事实；运行中是**到现在为止**的真实值，F10）。

        短于 1 秒不显示——"0 秒"不是一条事实，只是一次测量精度。
        """
        seconds = self.elapsed_seconds()
        return _format_elapsed(seconds)

    def _settle_elapsed(self) -> None:
        """落到终态：把"这一轮跑了多久"钉成一个事实（之后不再变）。"""
        if self._elapsed_s is not None or self.role != ROLE_ASSISTANT:
            return
        if self._elapsed_basis != "turn":
            # 起点不是这一轮的开始：**不许**把观察窗口钉成"这一轮用了多久"。
            return
        self._elapsed_s = max(0.0, float(self._clock()) - self._started_at)

    def _sync_elapsed(self) -> None:
        if self.elapsed_label is None:
            return
        waiting = self._state == STATE_STREAMING and not self._raw.strip()
        stopping = self._stopping and self._state == STATE_STREAMING
        stopped = self._state == STATE_STOPPED
        failed = self._state == STATE_FAILED
        seconds = self.elapsed_seconds() or 0
        self.runtime_row.setVisible(waiting or stopping or stopped or failed)
        if self._stopping and self._state != STATE_STREAMING:
            self._stopping = False
        if not (waiting or stopping or stopped or failed):
            self.elapsed_label.clear()
            self.elapsed_label.hide()
            return
        if failed:
            self.runtime_symbol.set_state(glyph_mod.STATE_FAILED)
        elif stopped:
            # 「没做完」不是「出错了」：停下用次级灰，红色只留给真正的失败。
            self.runtime_symbol.set_state(glyph_mod.STATE_STOPPED)
        else:
            self.runtime_symbol.set_state(glyph_mod.STATE_RUNNING)
        self._set_runtime_text(self._conclusion if failed else
                               "停下了，这条没做完" if stopped else
                               "正在停止…" if stopping else "想一想…")
        self._retry_short.setVisible(failed or stopped)
        if failed and self._fix_key_needed:
            action, tip = FIX_KEY_TEXT, FIX_KEY_TIP
        else:
            action, tip = ("重试" if failed else "接着做"), ""
        self._retry_short.setText(action)
        self._retry_short.setToolTip(tip)
        self._retry_short.setAccessibleName(action)
        elapsed = self.elapsed_text() if waiting and not stopping and seconds > 8 else ""
        self.elapsed_label.setText(elapsed)
        self.elapsed_label.setVisible(bool(elapsed))
        self.runtime_stop.setVisible(waiting and not stopping and seconds > 30)

    def _set_runtime_text(self, text: str) -> None:
        """运行态标题**只在这一处**换字：换完立刻重算"贴身还是铺满整行"。

        为什么不能只 `setText`：`state_row.fit_state_text` 的宽度上限取自这段文字自己的
        单行宽度，换了字不重算，上限就还是上一句的——标题要么被截半句，要么又把重试
        顶到行尾去（这正是那条 589px 的来源）。同一份实现在状态行与这里共用。
        """
        self.runtime_text.setText(text)
        state_row_mod.fit_state_text(self.runtime_text)

    def _on_short_action(self) -> None:
        """失败页那枚唯一的动作：凭据被拒时去填密钥，其余情况照旧重试/接着做。"""
        if self._fix_key_needed:
            open_model_settings(self)
            return
        self.retry_requested.emit()

    def _request_stop(self) -> None:
        stop = getattr(self.window(), "stop_message", None)
        if callable(stop):
            stop()

    def mark_stopping(self) -> None:
        self._stopping = True
        self._sync_elapsed()

    def mark_rebuilt(self) -> None:
        """这一格是**重开**出来的（不是本轮现场）：用时只说观察窗口，不冒充总时长。

        由重开/重放路径调用（`restore_steps` 已经代它调了一次）；给重连路径留的显式
        入口——那一条今天还在 `harness_lane._render_transcript` 里，属于跨 lane 接线。
        """
        self._elapsed_basis = "observation" if self.role == ROLE_ASSISTANT else ""
        self._elapsed_s = None
        self._sync_elapsed()

    def build_card_menu(self, parent=None):
        """卡头 `⋯` 的菜单：复制结论 / 重试 / 打开记录。

        三项都有**真后端**：复制结论走剪贴板、重试走 `retry_requested`（面板把上一条
        用户消息重发一次）、打开记录走面板注入的 `on_open_log`。没有入口的项不显示
        （`on_open_log` 为空时整项不出现），不做"看起来能点但其实没有落点"的假菜单。
        """
        menu = QMenu(parent or self)
        menu.setObjectName("assistant-card-menu-popup")
        copy_action = menu.addAction(
            tinted_icon(menu, "copy", theme.INK, 14), "复制结论")
        copy_action.setEnabled(bool(self.copy_target().strip()))
        copy_action.triggered.connect(lambda _checked=False: self.copy_conclusion())
        retry_action = menu.addAction(
            tinted_icon(menu, "retry", theme.INK, 14), "重试")
        retry_action.setEnabled(self._state == STATE_FAILED)
        retry_action.triggered.connect(lambda _checked=False: self.retry_requested.emit())
        if callable(self._on_open_log):
            open_action = menu.addAction(
                tinted_icon(menu, "todo", theme.INK, 14), "打开记录")
            open_action.triggered.connect(
                lambda _checked=False: self._on_open_log())
        return menu

    def _show_card_menu(self) -> None:
        menu = self.build_card_menu(self.window())
        button = self.menu_button
        if button is None:
            return
        menu.exec(button.mapToGlobal(QPoint(0, button.height())))
        menu.deleteLater()

    def copy_target(self) -> str:
        """「复制结论」要复制的那份文本（A3 拆成两条动作的落点）。

        - 回复还在流 / 正常完成：**回答原文**（`_raw`）。用户要的是"我刚才看到的这段话"。
        - 失败 / 停下：没有原文可复制，给结论 + 未改动说明 + 技术详情
          （`details_text()`）——这两态另有显式的「复制详情」按钮，两条动作不合并。
        - 成功但一句话都没有（纯工具轮）：退回到 `details_text()`，宁可给"没改动文件"
          这句真话，也不让按钮变成"看起来能点但复制不到东西"。
        """
        if self._state in (STATE_DONE, STATE_STREAMING) and self._raw.strip():
            return self._raw
        return self.details_text()

    def copy_conclusion(self) -> bool:
        """把 `copy_target()` 写进剪贴板；没有内容就不动剪贴板。"""
        text = self.copy_target().strip()
        if not text:
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(text)
        return True

    # ---- 结论 / 详情 -----------------------------------------------------
    def conclusion(self) -> str:
        return self._conclusion

    def detail_text(self) -> str:
        return self._detail

    def file_fact(self) -> str:
        """「这一轮动没动过文件」那半句（没有可靠依据时是空串）。"""
        return self._file_fact

    def details_text(self) -> str:
        """「复制详情」复制的那份文本：结论 + 未改动说明 + 技术细节（原文）。"""
        parts = [part for part in (self._conclusion, self._file_fact, self._detail)
                 if part.strip()]
        return "\n\n".join(parts)

    def details_expanded(self) -> bool:
        return self.detail_label is not None and not self.detail_label.isHidden()

    def _on_detail_toggle(self) -> None:
        if self.detail_label is None:
            return
        expanded = self.details_expanded()
        self.detail_label.setVisible(not expanded)
        self.detail_toggle.setText("收起技术详情 ‹" if not expanded else "技术详情 ›")
        self.detail_toggle.setAccessibleName(
            "收起技术详情" if not expanded else "展开技术详情")
        self._refresh_width_floor()

    def set_conclusion(self, conclusion: str, detail: str = "", file_fact: str = "") -> None:
        if self.conclusion_label is None:
            return
        self._conclusion = str(conclusion or "").strip()
        self._detail = str(detail or "").strip()
        self._file_fact = str(file_fact or "").strip()
        if self._state == STATE_FAILED and self._detail:
            self._set_runtime_text(self._conclusion)
            self.runtime_text.setToolTip(self._conclusion)
            self.runtime_text.setStyleSheet(
                f"color: {theme.FAIL_TEXT}; font-size: 13px;")
        self.conclusion_label.setText(self._conclusion)
        self.conclusion_label.setVisible(bool(self._conclusion))
        self.file_fact_label.setText(self._file_fact)
        self.file_fact_label.setVisible(bool(self._file_fact))
        self.detail_label.setText(self._detail)
        self.detail_label.hide()
        self.detail_toggle.setText("技术详情 ›")
        self.detail_toggle.setAccessibleName("展开技术详情")
        self.detail_toggle.setVisible(bool(self._detail))
        # 动作行（复制/重试）的显隐**只有一处判据**：`_sync_action_row`（最新一轮 /
        # hover / 焦点 + "有没有可复制的内容"）。这里再写一遍就成了第二套规则。
        self._sync_action_row()
        self._refresh_width_floor()

    def copy_details(self) -> str:
        """把这一轮的结论 + 详情复制到剪贴板（只复制，不重试网络）。"""
        text = self.details_text()
        if text:
            clipboard = QGuiApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(text)
        return text

    # ---- 撤回入口 --------------------------------------------------------
    def set_rewind_available(self, turn_id: str, count: int) -> None:
        """给/收「撤回这一轮」入口：只有**真改过文件**的那一轮才摆出来。

        ``count`` 是这一轮可恢复的改动条数（0 = 收起来）。为什么不让卡自己判"改没改
        文件"：卡看不见快照，编一个"看起来改过"的判据就会在没改的一轮上摆一个注定
        没用的按钮（用户点下去得到"这一轮没有改动过文件"）。
        """
        if self.rewind_button is None:
            return
        turn = str(turn_id or "").strip()
        visible = bool(turn) and int(count) > 0
        self._rewind_turn = turn if visible else ""
        if visible:
            self.rewind_button.setText(
                "撤销")
            self.rewind_button.setToolTip(
                "把这一轮改过的文件恢复到改之前；改过之后又被改过的文件不会被覆盖")
        else:
            self.rewind_button.setToolTip("")
        self.steps.rewind_turn = self._rewind_turn
        self.steps._rebuild()
        if visible:
            self.steps.expand()
        self._refresh_width_floor()

    def rewind_visible(self) -> bool:
        """卡上现在有没有「撤回这一轮」入口（行为用例读它，不读 `isVisible`）。"""
        return self.rewind_button is not None and bool(self._rewind_turn)

    def rewind_target(self) -> str:
        """入口指向的回合 id（空串 = 没有入口）。"""
        return str(self._rewind_turn)

    def _emit_rewind(self) -> None:
        """点了就**只发信号**：确认与恢复都在面板/命令层，卡不认识快照。"""
        if self._rewind_turn:
            self.rewind_requested.emit(self._rewind_turn)

    # ---- 宽度 ------------------------------------------------------------
    def natural_width(self) -> int:
        """按当前字体量一遍「不换行时最宽那一行」的像素宽度（含内边距）。"""
        metrics = QFontMetrics(self.body.font())
        lines = [line for line in self._raw.splitlines() if line.strip()]
        if self.conclusion_label is not None:
            lines += [line for line in self._conclusion.splitlines() if line.strip()]
        if self.detail_label is not None:
            lines += [line for line in self._detail.splitlines() if line.strip()]
        step_extra = 0
        if self.steps is not None and self.steps.lines():
            # 步骤行前面是图标槽 + 间隙（= `STEP_TEXT_INDENT`），行尾还有状态图形那一格
            # （含卡片内距 `MESSAGE_PAD_X`）：量宽度时这些都要算进去，否则换行会让状态
            # 图形压到文字上。
            lines += [step_display_text(line) for line in self.steps.lines()
                      if line.strip()]
            step_extra = STEP_TEXT_INDENT + STEP_TAIL_WIDTH + 6
        lines = lines or [""]
        widest = max(metrics.horizontalAdvance(line) for line in lines)
        # 代码块按等宽字体量：块自己横向滚动，但气泡至少要让常用一行放得下
        for kind, body, _lang in self._segments():
            if kind != "code":
                continue
            mono = QFontMetrics(theme.mono_font())
            widest = max(widest, min(
                self._max_width,
                max((mono.horizontalAdvance(line) for line in body.splitlines()),
                    default=0) + theme.CODE_PAD_X * 2 + 8))
        # 引文左右的内边距（左 14 里含 3px 竖线），量首选宽度时要一起算进去
        padding = (QUOTE_PAD_LEFT + QUOTE_PAD_RIGHT) if self.role == ROLE_USER else 0
        return max(BUBBLE_MIN_WIDTH, int(widest) + padding + step_extra)

    def _refresh_width_floor(self) -> None:
        available = getattr(self, "_available_width", 0)
        self.apply_available_width(available or self.natural_width())

    def apply_available_width(self, available: int) -> None:
        """按消息区的可用宽度夹一遍：上限取 `min(角色上限, 可用宽度)`。

        **内容宽度在这里重算**：`QLabel` 的字体来自 QSS，构造那一刻还没 polish，
        `QFontMetrics` 拿到的是应用默认字号——用那份量出来的宽度偏小，一句短消息会
        被折成两行。宽屏先给回合锚点让出固定栏，窄屏把同一栏还给正文。
        """
        self._available_width = max(int(available), 0)
        conversation_visual.sync_turn_composition(self, self._available_width)
        self._natural = self.natural_width()
        cap = self._max_width
        if self._available_width:
            cap = min(cap, max(BUBBLE_MIN_WIDTH, self._available_width))
        content_cap = max(BUBBLE_MIN_WIDTH, cap - conversation_visual.turn_anchor_allowance(self))
        self.surface.setMaximumWidth(content_cap)
        self.surface.setMinimumWidth(content_cap if self.avatar is not None else cap)
        self.setMaximumWidth(cap)
        # 面板每追加一格消息、每次改宽度都会对**每一格**走一遍这里（`_sync_bubble_widths`），
        # 所以"我还是不是最新一轮"就在这条既有入口上重算：新一格进来时，上一格的复制行
        # 要自己收起来，不需要面板加钩子。
        self._sync_action_row()

    def _render(self, text: str) -> str:
        if not text:
            return ""
        if self.role == ROLE_USER:
            # 用户输入按纯文本显示：不让用户贴的 HTML/Markdown 被解释成结构
            plain = escape(text).replace("\n", "<br>")
            return f"<div>{plain}</div>"
        return _workbench_html(text)

    # ---- 步骤行 ----------------------------------------------------------
    def enter(self) -> None:
        """入场：只有**用户刚发出**的那一条会淡入（120ms opacity，见 `motion.py`）。

        助手气泡不淡入：它创建时是空壳，淡入一个空盒子没有信息量，还把首 token 的可见
        时间往后推；流式增量按 `STREAM_TEXT_INTERVAL_MS` 一拍重排一次正文（`append_text`），
        挂在正文上的动画会被每一拍反复重启。
        """
        if self.role != ROLE_USER:
            return
        motion_mod.fade_in(self.surface)

    def add_step(self, line: str) -> None:
        if self.steps is None:
            return
        self.steps.add_line(line)
        # 新步骤到达 = 卡头可能第一次有东西可显示（`⋯` 就是"有步骤才有"的那个动作）
        self._sync_head_visibility()
        # 有进度到达就把用时刷新一次（运行中的用时是"到现在为止"，不该等下一秒的节拍）
        self._sync_elapsed()
        self._refresh_width_floor()

    def upsert_tool(self, cell, *, read_output=None) -> None:
        """按调用身份更新一张工具卡（H0-F09 的界面入口）。

        `cell` 是投影给的那一行（`harness_projection.ToolRow.as_dict()`）：带着
        `operation_id`/`turn_id`/中文动作名/目标/结果事实。**同一个身份只占一行**，
        结果回来时原地推进；这就是"工具行不再按拼接字符串去重"的落点。

        `read_output` 是完整结果的分页读口（H0-B19，来自 `blob.read`）：转给
        `StepBar`，那一行有 `outputRef` 时才会出现「详情」入口。生产接线是
        `harness_lane.on_view` 的 `bubble.upsert_tool(row, read_output=...)`。
        """
        if self.steps is None:
            return
        self.steps.upsert_tool(cell, read_output=read_output)
        conversation_visual.sync_delivery(self)
        self._sync_head_visibility()
        self._sync_elapsed()
        self._refresh_width_floor()

    def step_text_for(self, key) -> str:
        """某张工具卡**显示的**那一行正文（含它自己的耗时，W9-UX §3.3）。

        没有这张卡时是空串——空串不是"这一行没内容"，而是"没有这一次调用"，
        两者在断言里必须分得开。
        """
        return self.steps.text_for(key) if self.steps is not None else ""

    def tick_elapsed(self) -> None:
        """每秒刷一次：卡头的整轮用时 + 每个还在跑的工具行的用时（同一只定时器）。"""
        self._sync_elapsed()
        if self.steps is not None:
            self.steps.tick_elapsed()

    def steps_text(self) -> str:
        return self.steps.text() if self.steps is not None else ""

    def restore_steps(self, lines) -> None:
        """重开旧会话时把落盘的步骤行装回卡里（并收成终态的样子）。

        落盘口径见 `pet/assistant/activity_lines.records`：终态那次保存把步骤行一起写进
        `message.activity`。所以这里能**如实**还原步骤行（含 glyph 原文）与
        折叠摘要「N 步 ›」；拿不到行时什么都不做（不编）。
        """
        if self.steps is None:
            return
        for line in lines or ():
            self.add_step(line)
        if not self.steps.lines():
            return
        # 重开的那一张卡**不知道**这一轮什么时候开始（它只知道从重建那一刻开始看）：
        # 用时退回"观察窗口"，绝不让重建时刻冒充任务起点（H0-F10）。
        self.mark_rebuilt()
        final = self._state in (STATE_DONE, STATE_FAILED, STATE_STOPPED)
        if self._state == STATE_FAILED:
            # A3：失败的一轮**不折**（与实时失败轮同一口径：现场要留在屏上）。
            # F10 之后详情默认折叠，所以这里要像 `_conclude_failed` 一样把它摊开。
            self.steps.finalize()
            if self.steps.steps():
                self.steps.reveal()
        else:
            self.steps.collapse(final=final)
        if self._state == STATE_FAILED and len(self.steps.steps()) == 1:
            only = self.steps.steps()[0]
            if only.get("kind") == STEP_FAILED:
                # 与实时失败轮同一口径：本轮一步都没跑，失败标记本身不展开也不显示摘要。
                self.steps.hide()
                self.steps.toggle.hide()
        if not self._file_fact:
            self._file_fact = file_fact(self.steps.lines())
        self._sync_head_visibility()
        self._refresh_width_floor()

    # ---- 执行卡片 --------------------------------------------------------
    def add_exec_card(self, widget) -> None:
        """`ExecCardPresenter` 的回调落点（它有归属过滤与 100ms 节流）。"""
        self._exec_layout.addWidget(widget)
        self.exec_host.show()

    # ---- 终态 ------------------------------------------------------------
    def set_state(self, state: str) -> None:
        self._state = str(state)
        if self._state in (STATE_DONE, STATE_FAILED, STATE_STOPPED):
            self._settle_elapsed()
        if self._elapsed_timer is not None:
            # 运行中才需要每秒刷新；终态之后用时是钉住的事实，定时器没有工作可做。
            if self._state == STATE_STREAMING and self._elapsed_basis == "turn":
                self._elapsed_timer.start()
            else:
                self._elapsed_timer.stop()
        for target in (self, self.surface):
            target.setProperty("state", self._state)
            style = target.style()
            if style is not None:
                style.unpolish(target)
                style.polish(target)
        # 四态（进行中 / 完成 / 失败 / 停下）正文的左右几何**逐位相同**：这几种状态在
        # QSS 里都是透明底，屏上没有任何容器能解释额外的内边距——旧实现给失败/停下加
        # 了 (14, 10, 14, 10)，于是正常回复正文 x=130、失败/停下 x=144（ops5.5 评审 P0）。
        # 唯一会动的上边距来自"首行与头像中心对齐"（`_sync_first_line_inset`，四态一致）。
        self._sync_elapsed()
        self._sync_head_visibility()
        self._sync_action_row()

    def _sync_head_visibility(self) -> None:
        if self.avatar is None:
            return
        self._layout.setContentsMargins(0, 0, 0, 0)
        activity = self.steps.activity_text()
        self.turn_header.set_activity(activity if not self.body.text() else "")
        self.turn_header.setToolTip(activity)
        # 步骤摘要与结果之间只留一条呼吸缝：短回复不再被两层 24px 行拉开。
        spacing = BUBBLE_TIGHT_SPACING if not self.steps.isHidden() else BUBBLE_LAYOUT_SPACING
        if self._layout.spacing() != spacing:
            self._layout.setSpacing(spacing)
        if self._conclusion_box.spacing() != spacing:
            self._conclusion_box.setSpacing(spacing)
        # 正文的左边距是这条上边距的**横向同名项**：运行态行在屏上时，它的标题被那枚
        # 状态图形挤到 22px 处，正文让开同一列才与标题文字同列；那一行不在屏上
        # （成功态 / 空闲）缩进回到 0——不让正文挂在一段根本不存在的缩进下面。
        gutter = 0 if self.runtime_row.isHidden() else RUNTIME_GLYPH_COLUMN
        for box in (self._conclusion_box, self._detail_box):
            if box.contentsMargins().left() != gutter:
                box.setContentsMargins(gutter, 0, 0, 0)
        self._sync_failure_echo()

    def _sync_failure_echo(self) -> None:
        """失败短原因只由运行态行展示；旧结论行不再按步骤显隐另画一次。

        结论这份**数据**照旧留着（`conclusion()` / 复制 / 落盘都要它），原始错误留在默认折叠的
        `detail_label` 中。停下的那一轮不适用：它不是失败终态。
        """
        if self.conclusion_label is None:
            return
        self.conclusion_label.setVisible(
            bool(self._conclusion) and self._state != STATE_FAILED)
        if self.file_fact_label is not None:
            self.file_fact_label.setVisible(
                bool(self.file_fact_label.text().strip()) and self._state != STATE_FAILED)

    # ---- 动作行的显隐 ----------------------------------------------------
    def set_hovered(self, hovered: bool) -> None:
        """记下"鼠标停在这一格上"（`enterEvent` / `leaveEvent` 的落点，测试也读它）。"""
        hovered = bool(hovered)
        if hovered == self._hovered:
            return
        self._hovered = hovered
        if self.copy_button is not None:
            self._sync_copy_affordance()
        self._sync_head_visibility()
        self._sync_action_row()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().enterEvent(event)
        self.set_hovered(True)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().leaveEvent(event)
        self.set_hovered(False)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        """卡内子控件的焦点进出也要重算动作行。

        只在 `enterEvent` 显露等于把键盘用户挡在外面（`task_log` 那一行同一条纪律）：
        焦点落到这一格的正文上，复制/重试就得出现，Tab 下一步够得着它。
        """
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._sync_action_row()
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        # 字体来自 QSS，构造那一刻还没 polish：行高、首行基线、动作行的显隐都要在
        # 上屏之后按**真实度量**再算一遍。
        for widget in self.findChildren(QWidget):
            # 只挂可能拿到焦点的几类控件：给每个子控件都挂过滤器会让代码块的
            # QTextEdit 把它的每个事件都过一遍这里，白花。
            if isinstance(widget, (QLabel, QPushButton, QToolButton, QTextEdit)):
                widget.installEventFilter(self)
        self._sync_head_visibility()
        self._sync_action_row()

    def _focus_inside(self) -> bool:
        """焦点是不是在这格消息里（正文、代码块、按钮都算）。"""
        focused = QApplication.focusWidget()
        return focused is not None and (focused is self or self.isAncestorOf(focused))

    def _is_latest_turn(self) -> bool:
        """这一格是不是消息区里的**最后一格**（= 最新一轮）。

        判据读的是父布局的成员顺序，不新增面板钩子：面板追加消息后会对每一格调
        `apply_available_width`，`_sync_action_row` 就在那条既有入口上重算。
        还不在任何布局里（构造中、测试里单独一格）时按"最新一轮"处理。
        """
        parent = self.parentWidget()
        layout = parent.layout() if parent is not None else None
        if layout is None:
            return True
        mine = layout.indexOf(self)
        if mine < 0:
            return True
        for index in range(mine + 1, layout.count()):
            item = layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if isinstance(widget, AssistantBubble):
                return False
        return True

    def _sync_copy_affordance(self) -> None:
        if self.copy_button is None:
            return
        has_copy_text = bool(self.copy_target().strip())
        self.copy_button.setVisible(has_copy_text)
        interactive = ((self._hovered or self._focus_inside())
                       and self._state != STATE_STREAMING
                       and bool(self.copy_target().strip()))
        self._copy_opacity.setOpacity(1.0 if interactive else 0.0)
        self.copy_button.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, not interactive)
        self.copy_button.setFocusPolicy(
            Qt.FocusPolicy.StrongFocus if interactive else Qt.FocusPolicy.NoFocus)

    def _sync_action_row(self) -> None:
        """复制只在 hover / 键盘焦点进入时出现；失败重试不在这行重复出现。

        流式期间整行不出现：那一轮原文还是半截，不能让用户把半截回答带走。
        """
        if self.recall_action is not None:
            # 用户格：撤回动作与「复制」同一套显隐判据（hover / 焦点进入才出现）
            self.recall_action.sync()
        if self.action_row is None:
            return
        self.action_row.setVisible(True)
        if self.copy_button is not None:
            self._sync_copy_affordance()
        if self.role == ROLE_ASSISTANT and self._state == STATE_FAILED:
            # 运行态行与「重试」只长在助手那一格（构造时只给 ROLE_ASSISTANT 建）：用户格
            # 也会被推进终态（插话气泡一度就是这一轮的收口对象），这里不许去取它没有的控件。
            self._retry_short.setVisible(True)
            self.runtime_row.setVisible(True)

    def state(self) -> str:
        return self._state

    def alignment(self) -> str:
        """这一行的对齐侧：用户 ``"right"``、助手 ``"left"``。

        给行为测试与视觉自审读；它回答的是"这一格贴在内容轴的哪一侧"，不是"谁说的"
        （那件事由 `role`、头像与软气泡回答）。空字符串的角色（理论上没有）按助手那侧。
        """
        return "right" if self.role == ROLE_USER else "left"

    def width_cap(self) -> int:
        """这一格的角色宽度上限（引文 = 内容列 760；助手正文 = 760 − 28 − 12 = 720）。

        实际宽度还会被"消息区可用宽度"再夹一次（`apply_available_width`）。
        """
        return self._max_width

    # ---- 思考面板的意图位 ------------------------------------------------
    def _on_thinking_toggled(self, checked: bool) -> None:
        """记下**用户亲手**对思考面板的那一下（程序自己改的不算）。"""
        if self._thinking_guard:
            return
        self._thinking_user_opened = bool(checked)

    def settle_thinking(self) -> None:
        """正文开始流式 / 本轮结束：思考收成一行摘要；**用户展开过就保持展开**。

        为什么必须在落点上补这一手：`ThinkingPanel.finish()` 会把标题按钮
        `setChecked(False)`，也就是"把用户刚点开的那块折回去"。共享面板本批不动
        （A4 才给它加可选参数），所以由消息格记住用户意图，再把展开状态还回去。
        """
        thinking = self.thinking
        if thinking is None:
            return
        if not thinking.has_content:
            return
        self._thinking_guard = True
        try:
            thinking.finish()
        finally:
            self._thinking_guard = False
        if not self._thinking_user_opened:
            return
        # 用户的意图压过系统的自动收起：标题已经是"思考过程"，内容照旧摊开。
        self._thinking_guard = True
        try:
            thinking.toggle.setChecked(True)
            thinking.body.setVisible(True)
        finally:
            self._thinking_guard = False

    def finish(self, text: str = "") -> None:
        if text:
            self.set_content(text)      # 权威正文替代缓冲，前缀不会丢字
        else:
            self._flush_stream_text()   # 没有权威正文：最后一段只能从缓冲里补上屏
        self.settle_thinking()
        if self.steps is not None:
            self.steps.collapse()
        self.set_state(STATE_DONE)
        if not self._file_fact and self.steps is not None:
            # 成功的一轮也记下"动没动过文件"（`file_fact()`、`details_text()` 读它）：
            # `file_fact` 只看真实播报过的步骤，拿不到依据时它自己返回空串（不编）。
            self._file_fact = file_fact(self.steps.lines())

    def fail(self, reason: str) -> None:
        """失败/被拒：运行态行给短原因与一枚动作，原始错误默认展开且一字不改。

        已有步骤保持可见；短原因由 `failure_headline` 分类，未判定走 :meth:`inconclusive`，
        措辞已经在表里的中性档走 :meth:`conclude`。
        所有可见控件都由 `_conclude_failed` 统一收口，这里不再重写第二遍。

        凭据/权限那一档（401/403）是**唯一**会改动作名的一档：再试一次仍是同一个拒绝，
        所以那枚按钮改成「去填密钥」，并把这件事记成现场证据（`_note_auth_refused`），
        空态与输入区从此不再说"已就绪"。
        """
        line = str(reason or "未提供原因").strip()
        head = failure_headline(line)
        self._fix_key_needed = is_credential_failure(line)
        if self._fix_key_needed:
            _note_auth_refused(self._config)
        self._conclude_failed(f"失败：{head}", head, line)

    def inconclusive(self, headline: str, detail: str = "", *, state: str = "") -> None:
        """「没人判过」那一档：终态仍是 `failed`，但画面**不许**说"这一轮没做成"。

        为什么不能复用 :meth:`fail`：`failure_headline` 会把长句压成"这一轮没做成"，
        于是同一格气泡里节点说失败、状态行说"无法判定"，两个相邻的元素给出相反的判断
        （C3 评审 P3）。产品四值仍封闭（这一档的 outcome 仍是 `failed`，没有新 outcome），
        只改措辞与归属；Harness 的第五终态 `delivered_unverified` 是**另一档**
        （`delivered_without_criteria`），它的结论行留空、不走这里。

        ``state`` 是终态那句短结论（状态行同款），节点用它；``headline`` 是结论行那句
        人话。**结论行只写一次**：过去 `fail` 写一次、面板再写一次，前一句被覆盖。

        与 :meth:`conclude` 只差节点那一行的前缀（「未判定：」）——收口仍是同一处实现。
        """
        line = str(headline or "").strip()
        short = str(state or "").strip() or line
        self.conclude(line, detail, step_line=f"未判定：{short}")

    def conclude(self, headline: str, detail: str = "", *, step_line: str = "") -> None:
        """把**已经定好的一句话**摆上结论行（`terminal_report` 的措辞；本方法零判据）。

        为什么不复用 :meth:`fail`：`fail` 把原因交给 `failure_headline` 按关键词归类，
        没有关键词的短原因一律压成「这一轮没做成」。「已按现有资料回答 · 同一调用重复
        出现」这一族（轮数/时间/形状/花费/并发上限）因此被说成了失败——用户在通知里读到
        一句话，重开会话在气泡上读到另一句假话。档由 `terminal_report.is_failure_code`
        一处判（真失败仍走 :meth:`fail`），这里只负责把调用方给的那一句摆上去，所以
        结论行与配色档不可能各说一套。

        视觉与 :meth:`fail` 完全一致（`_conclude_failed` 同一处收口）：节点符号、重试
        入口、步骤条、文件事实都由那一个出口决定，本方法只换掉**措辞的来源**。
        ``step_line`` 是节点/读屏那一行（缺省与结论行同一句）。
        """
        line = str(headline or "").strip()
        # 这一档不是凭据被拒（已有的措辞 ≠ 密钥坏了）：动作回到「重试」，也不留证据。
        self._fix_key_needed = False
        self._conclude_failed(str(step_line or "").strip() or line, line, detail)

    def _conclude_failed(self, step_line: str, conclusion: str, detail: str) -> None:
        """:meth:`fail` / :meth:`inconclusive` 共用的收口（节点文字由调用方给）。"""
        self._flush_stream_text()
        self.settle_thinking()
        self.set_state(STATE_FAILED)
        self.runtime_row.setProperty("state", "failed")
        self.runtime_row.setStyleSheet("background: transparent; border: none;")
        self.surface.setStyleSheet("QFrame#assistant-bubble[state=failed] { background: transparent; border: none; }")
        # 只保留真实执行步骤；终态短原因由运行态行说一次，不再追加一条重复步骤。
        prior = self.steps.lines() if self.steps is not None else []
        self.runtime_row.setAccessibleDescription(step_line)
        # 符号由运行态行绘制；结论数据保持原文，复制/落盘不携带装饰性前缀。
        self.set_conclusion(conclusion, detail, file_fact(prior))
        if self.steps is not None:
            # 定状态但**不折**：残留的"正在…"降级成记录（不假装还在跑），行留在屏上。
            self.steps.finalize()
            # 复审 P1-4：成功态步骤本来就在正文之上；失败态之前把摘要留在按钮下面，
            # 顺序反过来且没信息量。这里把它移到结论行之上；
            # 本轮**一步都没有**时整块不显示（"1 步 · 有失败"里的那一步就是这句失败
            # 标记本身，对用户没有任何信息量）。
            if prior:
                self._move_steps_above_conclusion()
                # A3「失败的一轮要把现场留在屏上」：详情默认折叠（F10）与"失败要看现场"
                # 不冲突——失败这一步由系统**摊开**，用户自己收起过就不动他。
                self.steps.reveal()
            else:
                # 本轮一步都没跑：失败标记本身不算值得展开的步骤，摘要也不要露出来。
                self.steps.hide()
                self.steps.toggle.hide()
        self._sync_head_visibility()
        self._refresh_width_floor()
        self.runtime_row.raise_()
        self.runtime_row.show()
        self.runtime_row.setVisible(True)
        self._retry_short.show()
        self._retry_short.setVisible(True)
        self.runtime_symbol.set_state(glyph_mod.STATE_FAILED)
        self._set_runtime_text(conclusion)
        self.detail_label.hide()
        self.detail_toggle.setVisible(bool(detail))

    def _move_steps_above_conclusion(self) -> None:
        """把步骤条排到"角色行"之后、"结论行"之前（只在失败态调用）。"""
        if self.steps is None:
            return
        if self._layout.indexOf(self.steps) < 0:
            return
        self._layout.removeWidget(self.steps)
        self._layout.insertWidget(1, self.steps)

    def mark_awaiting_authorization(self, awaiting: bool) -> None:
        """这一格里有一格执行正在**等用户授权**：那一步默认可见，系统不许收。

        由面板按执行快照的 `pending_confirm` 推动（`_on_exec_card_state`）。它只拦
        系统的自动收起；用户自己点收起仍然有效。
        """
        if self.steps is None:
            return
        self.steps.hold_open(awaiting)

    def stopped(self) -> None:
        self._flush_stream_text()
        self.settle_thinking()
        self.set_state(STATE_STOPPED)
        # 同一件事只排一遍：运行态行显示“停下了，这条没做完”，结论行不再复述；
        # 正文末的持久化标记仍由面板写入，停止终态不会因精简展示而丢失。
        if self.steps is not None:
            self.steps.collapse()
        self._sync_head_visibility()
        self._refresh_width_floor()


#: 「文件动没动」的判据是**工具种类**，不是图标（图标表见文件上方的
#: `_READ_ONLY_GLYPHS` / `_WRITE_GLYPHS`，那两张现在只服务图标选择）。
#:
#: 为什么不能按 glyph 判：`📁` 同时是 `fs_list`（读）和 `fs_copy`/`fs_mkdir`（写），
#: `📄` 同时是 `web_fetch`（读）和 `fs_pdf_create`（写）——按图标判会让**真的复制/生成
#: 了文件**的那一轮写下「只做了查看和读取，文件没有被改动」（第二轮 UI 复审 P0-1）。
_READ_ONLY_TOOL_KINDS = frozenset({agent_progress.KIND_READ, agent_progress.KIND_SEARCH})


def _build_verb_index() -> dict[str, tuple[tuple[str, str], ...]]:
    """(glyph, 动作名) → 工具种类。表从 `agent_progress.TOOL_SPECS` 派生，加工具自动进表。

    一行播报的身份就是"前缀 glyph + 工具自己的动作名"：`:class:`ProgressNarrator` 的
    `_start_line` 写 `正在{动作名}`、`_result_line` 写 `{完成说法}`（失败/被拦下写
    `{动作名}没成功：…`），全部以 `TOOL_SPECS` 里的字段开头。所以反查不需要猜：对上了
    就是那个工具，对不上（模型那句人设播报、结果计数、截断提示）就是"认不出"。
    """
    index: dict[str, list[tuple[str, str]]] = {}
    for spec in agent_progress.TOOL_SPECS.values():
        for verb in (spec.label, spec.done):
            if verb:
                index.setdefault(spec.glyph, []).append((verb, spec.kind))
        # 失败/被拦下那一行**换掉了 glyph**（`❗`/`🚫`，见 `result_progress`），
        # 但动作名仍是这个工具的 label：一起登记，才认得出"读取失败"也是只读。
        for glyph in ("❗", "🚫"):
            if spec.label:
                index.setdefault(glyph, []).append((spec.label, spec.kind))
    # 长动词优先：`复制完 3 个` 要先撞 `复制完`，不能先被 `复制` 截走
    return {glyph: tuple(sorted(verbs, key=lambda item: -len(item[0])))
            for glyph, verbs in index.items()}


_VERBS_BY_GLYPH = _build_verb_index()
#: 卡片自己写的结论行不是工具播报：`失败：…`（`fail()` 写的那一行）从来不是工具行——
#: 重开旧会话时它和步骤行一起被送进 `file_fact`，不跳过就会把真话一起丢掉。
_MARKER_PREFIXES = ("失败：",)


def step_tool_kind(line: str) -> str:
    """一行步骤是**哪个种类**的工具留下的（`read`/`search`/`edit`/`run`/`other`）。

    认不出就返回空串——调用方一律当"不确定"，不许拿它当"只读"。
    """
    glyph, body = split_step_glyph(line)
    verbs = _VERBS_BY_GLYPH.get(glyph)
    if not verbs:
        return ""
    text = body.lstrip()
    if text.startswith("正在"):
        text = text[2:].lstrip()
    for verb, kind in verbs:
        if not text.startswith(verb):
            continue
        rest = text[len(verb):]
        if (not rest or rest[0] in " ：:"
                or rest.startswith(("没成功", "被拦下"))):
            return kind
    return ""


def file_fact(step_lines) -> str:
    """失败时关于"文件动没动"的那半句——**只看这一步之前真的发生过什么**。

    三类行分开对待：

    - **编排/状态行**（`agent_progress.is_orchestration_line`：正在判断 / 在组织回答 /
      预算用尽 / 无需工具）不是工具，既不代表动过文件，也不代表没动——**跳过**它们；
    - **认得出种类的工具行**参与判定：只有每一步都能确认是读时才敢说"文件没有被改动"；
    - **认不出的工具行**（停下/截断/面板自己写的记录）一律返回空串：它们背后可能正是
      一次被中断的写操作（上轮 P0-1 的安全档，不许放松）。

    "还没有调用任何工具"只在**完全没有步骤**时出现——不用它替"认不出"或"只有编排行"
    顶包（那会变成新的欠报）。
    """
    lines = [str(line or "").strip() for line in step_lines or ()]
    # 卡片自己写的结论行不是工具步骤（重开旧会话时它和步骤行一起被送进来）。
    lines = [line for line in lines if line and not line.startswith(_MARKER_PREFIXES)]
    if not lines:
        return "还没有调用任何工具，文件没有被改动。"
    # F1：编排行跳过，不参与"是不是全是只读"的判定。每个真实回合的第一条活动行
    # （`正在判断是否需要使用工具…`）就是这一类，它曾经把整句真话顶掉。
    tool_lines = [line for line in lines
                  if not agent_progress.is_orchestration_line(line)]
    if not tool_lines:
        # 只有编排行 = 这一轮**没有**任何真实工具调用的证据，但"没调用工具"这句话
        # 也不该由我们替它顶包——不确定就不说。
        return ""
    for line in tool_lines:
        if step_tool_kind(line) not in _READ_ONLY_TOOL_KINDS:
            return ""
    return "只做了查看和读取，文件没有被改动。"


#: 「凭据/权限被拒」那一档的特征串。**唯一出处**：结论那句人话（`failure_headline`）
#: 与失败页那一枚动作（重试 → 「去填密钥」）都读它，否则同一屏会出现"标题说凭据被拒、
#: 按钮还在劝你再试一次"。
_CREDENTIAL_MARKERS = ("401", "403", "unauthorized", "invalid_api_key")


def is_credential_failure(reason: str) -> bool:
    """这一轮是被**凭据/权限**拒的吗（401/403 那一档）。

    这一档的出路不是"再试一次"：同一把钥匙再发一百次也是同一个 401，要改的是那一格
    设置。所以失败页那一枚唯一的动作在它面前换成「去填密钥」。
    """
    lowered = str(reason or "").lower()
    return any(token in lowered for token in _CREDENTIAL_MARKERS)


def failure_headline(reason: str) -> str:
    """把技术原因翻成**一句人话结论**（技术细节另行折叠，不做改写）。

    只做**有把握**的归类：命中已知的服务端/凭据/网络关键词才说清是哪一类，
    其它一律"这一轮没做成。"。"文件有没有被动过"不在这句里——它由 :func:`file_fact`
    单独判断、单独成行。

    **适用范围（本函数的边界，别放宽）**：只服务**没有措辞表项**的原因——传输层原文
    （`:meth:`AssistantBubble.fail` 那一路）、落盘正文里的原因行；以及真失败那一档
    （`terminal_report.is_failure_code` 已经判过它是失败）的措辞。它**不判档**：档由
    `terminal_report.kind_for` 一处决定，判完是中性档的原因码走
    `terminal_report.conclusion_for` + :meth:`AssistantBubble.conclude`，一个字都不许
    经过这里——否则「已按现有资料回答 · 同一调用重复出现」会被这里的兜底句压成
    「这一轮没做成」（这一族文案正是被这条关键词链误伤的）。
    """
    text = str(reason or "")
    lowered = text.lower()
    if (
        "not declared" in lowered
        or "--context-window" in lowered
        or "contextwindow" in lowered
    ):
        # L8：模型的上下文窗口/输出上限没有任何来源声明（CLI / 产品模型配置 / GET /models
        # 都没有），harness **拒绝猜**并给出可操作的声明方法。这是一条配置缺失，不是网络
        # 故障——但它的英文原文里既没有"网络"也没有 connect，靠后面的关键词链永远归不进来，
        # 只会落到兜底「这一轮没做成」，用户看不出下一步。所以按特征串**单列一条**（不是
        # 往关键词链末尾再加一个模糊词）；只用 Harness 侧原文里稳定出现的三个特征。
        head = "模型的上下文窗口和输出上限没声明，这一轮没做成。"
    elif "429" in text or "额度" in text or "rate limit" in lowered or "quota" in lowered:
        head = "模型服务说额度不够，这一轮没做成。"
    elif is_credential_failure(text):
        head = "模型服务拒了这次请求（凭据或权限问题），这一轮没做成。"
    elif "timeout" in lowered or "timed out" in lowered or "超时" in text:
        head = "连不上模型服务（超时），这一轮没做成。"
    elif "connect" in lowered or "网络" in text or "dns" in lowered:
        head = "网络不通，这一轮没做成。"
    elif "被拦下" in text or "denied" in lowered:
        head = "这一步被拦下了，这一轮没做完。"
    else:
        head = "这一轮没做成。"
    return head


def failure_conclusion(reason: str, step_lines=()) -> str:
    """结论 + 未改动说明的合体（保留旧接口：结论行不再吞掉那半句）。"""
    head = failure_headline(reason)
    fact = file_fact(step_lines)
    return f"{head}{fact}" if fact else head


#: `markdown_to_html` 给「场景动作段」加的内联样式（斜体 + 半透明灰）。助手是干活
#: 的面板，没有扮演场景：把这段样式去掉，避免 `(安装包/)` 这类括号内容显示成异色斜体。
_ACTION_STYLE = "font-style:italic; color:rgba(128,128,128,0.88);"
#: 渲染器注入动作段时的包裹标签。`markdown_view._restore_actions` 是这一串样式的**唯一**
#: 注入点，形态固定为 `<span style="…">`；只清这一个标签里的那一条声明，其余字节原样保留。
#: 整份 HTML 做 `str.replace` 会连用户正文里的同一串一起删（正文里的括号被行内代码或围栏块
#: 保护时，那一串会原样进 HTML，删掉等于删用户内容）。
_ACTION_SPAN = re.compile(r'<span style="' + re.escape(_ACTION_STYLE) + r'">')

#: 共享渲染器给的正文行高（聊天窗口径，**不改**：那是另一个宿主的排版决定）。
_SHARED_LINE_HEIGHT = "line-height:165%"
#: 本宿主换成的行高比例（ops5.5 评审 P0 的落点：165% 让正文行距达到字号的 2.12 倍）。
#:
#: 实测事实（windows QPA，Microsoft YaHei UI 14px，`QFontMetrics.lineSpacing()` = 18；
#: 样本是**一段必然折行的正文**，量同一块里相邻两行的 y 差）：
#: - body 上的比例**逐行生效**，行距 = 字体行距 × 比例：165% → **29.69px**、
#:   128% → **23.03px**、一条都不写 → **18.0px**。两条渲染路径同一个真值：
#:   `QTextDocument.documentLayout().documentSize()` 给 29.69 / 23.03（折 3 行时 89.06 /
#:   69.09），`QLabel.heightForWidth()` 给 90 / 70（≈ 3 行 × 行距，只是向上取整）。
#: - offscreen 平台的字体度量不同（同一字号 `lineSpacing()` = 16），真值等比缩放成
#:   165% → **26.39**、128% → **20.47**；所以判据一律按 `lineSpacing × 比例` 比，不写死像素。
#: - **块级（`<p>`）也认这个比例，而 body 那一份只落到第一个块上**（P0-2，第二轮专项
#:   复审）：两段折行正文实测 body 128% → 第一段 23.03px、第二段 **18.0px**（等于一条
#:   都不写——同一段文字连发两遍，屏上是两种行距）。逐段注入 128% 之后两段都是 23.03px。
#:   所以比例必须**逐段**写（`_PARA_TAG`）；`li` **不**注入——列表不是正文，第二轮复审
#:   实测注入后列表行距被撑松，列表也就与正文分不出来了。
#: 曾把"body 不起作用"当成事实：那是用 `\n` 连起来的 N 行量的——那些行在 Qt 里**各成一块**，
#: body 的比例只管块内的行距，块与块的间距与它无关（雅黑 14px 下恒为 24，offscreen 下 20），
#: 于是两种比例都量到同一个值。守卫
#: `tests/test_assistant_ui_ops55.py::test_every_paragraph_gets_the_host_line_pitch`
#: 现在量**每一段**折行正文，并把 165% 那一份当反证（必须落在带外），23 与 29 因此能分辨。
#: 屏上行距的真值 23.03px = 字号 1.645 倍（设计 §5.4 要 1.65–1.7）。
_HOST_LINE_HEIGHT = "line-height:128%"
#: 富文本 body 的开始标签。行高只改**这一个标签里**的那一份：整份 HTML 做 `str.replace`
#: 会连用户正文里的同名子串一起改（P2-8），那等于改用户内容。
_BODY_TAG = re.compile(r'<body style="[^"]*">')
#: 每一段正文的开始标签（只匹配渲染器写出来的标签本体，正文里同样的字面量是转义过的）。
_PARA_TAG = re.compile(r'<p style="')


def _workbench_html(text: str) -> str:
    def drop_action_style(match: re.Match) -> str:
        return match.group(0).replace(_ACTION_STYLE, "")

    def retune(match: re.Match) -> str:
        return match.group(0).replace(_SHARED_LINE_HEIGHT, _HOST_LINE_HEIGHT)

    def retune_para(match: re.Match) -> str:
        return f"{match.group(0)}{_HOST_LINE_HEIGHT};"

    html = _ACTION_SPAN.sub(drop_action_style, markdown_to_html(text, link_color=theme.PRIMARY))
    html = _BODY_TAG.sub(retune, html, count=1)
    # 段落级那一份只在 body 之内补（head 的样式表里没有这种标签，分开算更难误伤）
    head, sep, body = html.partition("<body")
    return head + sep + _PARA_TAG.sub(retune_para, body)


#: 建议行的横向内距、矢量图标边长与图文间隙。
SUGGESTION_PAD_X = 10
SUGGESTION_ICON_SIZE = 18
SUGGESTION_ICON_GAP = 9


class SuggestionRow(QPushButton):
    """空态的一条紧凑建议：图标 + 标题 + 一句说明 + 一枚轻量箭头。

    它不是卡片：无描边、无底色，只在 hover/focus 时出现一层浅底。
    点下去仍然**只填输入框、不替用户发送**。

    尾部是**一枚 12px 的带杆箭头**（`Chevron`，QPainter 画的）：每条都写一遍「试试」
    是同一个词重复四遍，读起来像模板；箭头只说"进这一条"，而"这是建议、点了会填进
    输入框"由这一行的 hover 层与可访问名说清（`setAccessibleName/Description`）。
    箭头用**带杆**那一种，与步骤条的"可以展开的折角"分开（形状即语义）。
    """

    def __init__(self, title: str, detail: str, icon: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("assistant-suggestion-row")
        self._hovered = False
        self.setProperty("hovered", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFlat(True)
        self.setAccessibleName(str(title))
        self.setAccessibleDescription(str(detail))
        self._title = str(title)
        self._detail = str(detail)

        layout = QGridLayout(self)
        layout.setContentsMargins(SUGGESTION_PAD_X, 4, SUGGESTION_PAD_X, 4)
        layout.setHorizontalSpacing(SUGGESTION_ICON_GAP)
        layout.setVerticalSpacing(2)
        self.icon_block = QLabel(self)
        self.icon_block.setObjectName("assistant-suggestion-icon")
        self.icon_block.setFixedSize(SUGGESTION_ICON_SIZE, SUGGESTION_ICON_SIZE)
        self.icon_block.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_block.setPixmap(
            tinted_icon(self.icon_block, icon, theme.PRIMARY, 16).pixmap(QSize(16, 16)))
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("assistant-suggestion-title")
        self.title_label.setFont(theme.sans_font(14, QFont.Weight.Medium))
        # 标题与说明都**允许换行**（ops5.5 评审 P1-8）：中文长句在窄窗/小屏上必须自己
        # 折行并把行撑高，而不是被裁成半句（桌面 UI 口径：折行文案按字体度量定高，
        # 不写死文本高度）。行高见下面的 `heightForWidth`。
        self.title_label.setWordWrap(True)
        title_advance = QFontMetrics(self.title_label.font()).horizontalAdvance(self._title)
        self.title_label.setMinimumWidth(title_advance + 2 if title_advance <= 180 else 0)
        self.title_label.setToolTip(self._title)
        self.detail_label = QLabel(self._detail, self)
        self.detail_label.setObjectName("assistant-suggestion-detail")
        self.detail_label.setFont(theme.sans_font(theme.AUX_PX))
        self.detail_label.setWordWrap(True)
        detail_advance = QFontMetrics(self.detail_label.font()).horizontalAdvance(self._detail)
        self.detail_label.setMinimumWidth(detail_advance + 2 if detail_advance <= 260 else 0)
        self.detail_label.setToolTip(self._detail)
        # 尾部：一枚 12px 带杆箭头（"进这一条"），不是每条重复一遍的「试试」。
        self.chevron = Chevron(12, self, color=theme.INK_MUTED, angle=0, stem=True)
        self.chevron.setObjectName("assistant-suggestion-chevron")
        self._compact = None
        self.set_compact(False)
        for child in (self.icon_block, self.title_label, self.detail_label, self.chevron):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_compact(self, compact: bool) -> None:
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        layout = self.layout()
        for child in (self.icon_block, self.title_label, self.detail_label, self.chevron):
            layout.removeWidget(child)
        for column in range(5):
            layout.setColumnStretch(column, 0)
        if compact:
            layout.addWidget(self.icon_block, 0, 0, Qt.AlignmentFlag.AlignTop)
            layout.addWidget(self.title_label, 0, 1)
            layout.addWidget(self.chevron, 0, 2, Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(self.detail_label, 1, 1)
            layout.setColumnStretch(1, 1)
            layout.setColumnStretch(3, 1)
        else:
            layout.addWidget(self.icon_block, 0, 0, Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(self.title_label, 0, 1)
            layout.addWidget(self.detail_label, 0, 2)
            layout.addWidget(self.chevron, 0, 3, Qt.AlignmentFlag.AlignVCenter)
            layout.setColumnStretch(4, 1)

    def title(self) -> str:
        return self._title

    def detail(self) -> str:
        return self._detail

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().enterEvent(event)
        self._set_hovered(True)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().leaveEvent(event)
        self._set_hovered(False)

    def _set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if hovered == self._hovered:
            return
        self._hovered = hovered
        self.setProperty("hovered", hovered)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    def is_hovered(self) -> bool:
        return self._hovered

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        return layout.totalSizeHint().expandedTo(QSize(320, SUGGESTION_ROW_HEIGHT))

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt API
        """一行至少 32px；多行高度按实际字体与列宽计算。"""
        layout = self.layout()
        if layout is None:
            return SUGGESTION_ROW_HEIGHT
        needed = int(layout.totalHeightForWidth(max(1, int(width))))
        return max(SUGGESTION_ROW_HEIGHT, needed)


SUGGESTION_ROW_HEIGHT = 32

from .empty_workbench import (
    EMPTY_CONTENT_PADDING as EMPTY_CONTENT_PADDING,
    EMPTY_SIGIL_HEIGHT as EMPTY_SIGIL_HEIGHT,
    EMPTY_SIGIL_WIDTH as EMPTY_SIGIL_WIDTH,
    SUGGESTION_COLUMN_WIDTH as SUGGESTION_COLUMN_WIDTH,
    AssistantEmptyState as AssistantEmptyState,
)
