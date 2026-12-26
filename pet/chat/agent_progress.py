# -*- coding: utf-8 -*-
"""Personal Agent v4：干活过程的结构化状态 + 模型侧动态人设播报。

设计稿：`.scratch/personal-agent/SPEC-v4-progress-persona.md`

**固定的是角色，不是台词。**

- 角色锚定「网上社区共识版大肥鱼」（DeepSeek 二创蓝色鲸鱼娘：贱兮兮/俏皮/傲娇/
  爱吐槽但心软靠谱，爱吃白饭和 token、爱摸鱼、被叫胖会嘴硬，短脆有梗）——
  见 :data:`FEIDA_YU_STYLE`，它只是**说话方式的卡**，一句话台词都不写死。
- 每一条播报的**文案**仍由模型按真实工具事件现写：planner 那一轮模型本来就要回话，
  让它顺手在 ``content`` 里给一句 ≤60 字（``STATUS_MAX_CHARS``）的 ``public_status``，
  同一请求、同一回合，不新增任何 LLM 调用。不同事件、不同结果说的是不同的话，
  不是每步塞同一句模板。

**本地模板只是降级，不是主路径。** 模型没给、给畸形、越界（凭据形态/场景卡片段/
角色卡回声/绝对路径/括号心声超标）时，才用这里的中性真实状态兜底；兜底不带角色口吻，
也不编造。

三条硬规：

1. **流式渐进**：``start`` 事件在工具动手**之前**产出，「正在做」永远早于「做完了」。
2. **绝不伪造**：播报只陈述已发生的真实动作/状态/下一步工具意图。真实思维链一个字都
   不进播报（planner 请求本身关思考）；括号心声是**给人看的人格化吐槽**，不是思考
   过程，且小概率出现。失败由本地结构化事件落成失败行——模型写的句子永远不能把失败
   说成成功（失败/拒绝之后那一轮不采用模型句子）；高风险动作（执行/写文件/移动/删记忆）
   不采用模型句子，先说事实。
3. **旁路不阻塞**：渲染只是把事件翻成字符串，经既有 ``StreamEvent('status')`` →
   Qt 队列信号进界面；渲染/校验抛异常只丢这一行，绝不影响工具执行。

隐私口径：本地行里的路径只留最后一段名字、网页只留主机名（按
`urllib.parse.urlsplit(...).hostname` 取，含 userinfo 的 URL 整段留空）、记忆正文一个
字都不进播报；模型句子过
``validate_public_status``（长度、**凭据形态**、绝对路径、场景卡**任一片段**（4 字阈值）、
在场人物姓名**任一片段**（严格档）、角色卡回声、括号心声配额）。这些行会随回复写进
``ChatMessage.activity`` **落盘**，所以凭据检查与记忆闸（``memory.credential_kind``）
用的是同一个检测器，旁白器渲染前还会再兜一道；服务端错误正文进 status 之前也过同一道闸
(:func:`safe_error_text`)。完整私人 system prompt **不下传**：播报只认
:data:`FEIDA_YU_STYLE` 这张公开角色卡。
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse
from dataclasses import dataclass

from . import terminal_reason

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 固定角色卡

#: 播报角色锚点（固定角色、动态文案）。
#:
#: 出处（社区二创共识，不是官方吉祥物）：DeepSeek 二创蓝色鲸鱼娘——原型上善无形
#: 「溟月」，ZipZipPipe 女仆化，后续 Q 版二创；社区 repo
#: https://github.com/ERUIHNIYHBKBNF/dafeiyu-persona 与机核文章
#: https://www.gcores.com/articles/220351 是这套共识的公开记录。
#:
#: 只取**说话方式**这几个公共特征；不照搬对方的文件，不引入任何场景/性癖内容，
#: 也不覆盖用户自己的整体人设：这张卡只作用于「干活播报」这一条通路。
FEIDA_YU_STYLE = (
    "【干活播报的角色：大肥鱼（社区共识版蓝色鲸鱼娘）】\n"
    "- 贱兮兮、俏皮、傲娇、爱吐槽，但心软靠谱：嘴上嫌弃，手上有活。\n"
    "- 爱吃白饭和 token，爱摸鱼；被叫胖会嘴硬两句，正事不含糊。\n"
    "- 一句话、不超过 20 字，说人话，有梗，敢吐槽敢反问。\n"
    "- 很少量地用一对小括号补句心声（如「（才不是想干活呢）」）：那是给用户看的"
    "人格化反应，不是你真正的思考过程，不许写分析、不许每步都来一句。\n"
    "- 正式结果、失败、高风险动作（执行/写文件/移动/删记忆）先说事实：不耍梗、不硬凹可爱、"
    "不许拿可爱盖住失败。\n"
    "- 只说你真做过/正在做/下一步要做的事；没发生的结果不许说成完成。"
)

# ---------------------------------------------------------------- 阶段 / 种类

PHASE_START = 'start'
PHASE_OK = 'ok'
PHASE_FAIL = 'fail'
PHASE_DENIED = 'denied'
PHASE_CANCELLED = 'cancelled'

KIND_READ = 'read'
KIND_SEARCH = 'search'
KIND_EDIT = 'edit'
KIND_RUN = 'run'
KIND_OTHER = 'other'

#: 一轮对话里播报行的硬上限（长任务不刷屏）。超限后只放行失败/拒绝。
MAX_LINES_PER_TURN = 30
#: 同一句话在这个窗口内不重复播报（秒）。失败/拒绝不受此限。
DEDUPE_SECONDS = 4.0
#: 连续 N 次同类成功之后开始合并，避免「读完 a / 读完 b / 读完 c …」刷满面板。
REPEAT_MERGE_AFTER = 3

#: 模型那句 public_status 的长度上限（字）。超了就当没给：宁可中性，不要长篇。
STATUS_MAX_CHARS = 60
#: 与角色卡/提示词连续重合这么长的片段即判定为「回声」：角色卡不该被当台词念。
STATUS_PROMPT_WINDOW = 16
#: 括号心声配额：一条播报最多一对括号，括号内最多这么多字（防「心声」变成思考过程）。
STATUS_ASIDE_MAX_CHARS = 16
#: 场景卡/人物卡被切成实体片段后，**命中最短这么长的片段**就弃用模型句子。
#: 阈值取 4 是误杀与漏放的折中：3 字以内（「桌子」「海底」「晚上」）太容易撞上正常
#: 播报，误杀代价是这轮所有人格化播报都丢；4 字起才像设定里专有的说法（「海底咖啡馆」
#: 「窗边有张红桌子」）。整串仍然任何长度都算命中（旧口径不变）。
GUARD_FRAGMENT_MIN = 4
#: 场景卡的片段分隔符：标点/换行/**空白**/斜杠都算边界（卡片多是多段句式）。
#: 普通空格与全角空格都在内：`海底咖啡馆 窗边有红桌子` 这种空格分隔的卡片不拆开，
#: 播报里只泄露其中一段就照样放行。
_GUARD_SPLIT_RE = re.compile(
    r'[，,。.；;、：:！!？?（）()\[\]【】「」『』“”"\'·…\r\n\t \u3000/\\|]+')

#: 这些工具**不采用**模型句子：高风险 / 不可逆 / 要用户确认，先说事实不耍梗。
#: ``fs_move`` 在列：它**真的把源文件搬走**（不是复制），卖萌盖住"东西去哪了"是坏体验。
#: K4B 的复制/删除/恢复/批量同理（删除会把东西移走、恢复会改动用户当前内容、
#: 批量一次动多处），目录新建虽然轻，也属于"改盘"这一档，一并先说事实。
SOBER_TOOLS = frozenset({'exec_shell', 'fs_write', 'fs_edit', 'fs_undo', 'fs_move',
                         'memory_forget', 'fs_mkdir', 'fs_copy', 'fs_delete',
                         'fs_restore', 'fs_batch', 'fs_office_edit', 'fs_pdf_create'})

_TARGET_CHARS = 32
_QUERY_CHARS = 24


@dataclass(frozen=True)
class _ToolSpec:
    """单个工具在播报里的静态口径（种类 / 图标 / 动作名 / 完成说法）。"""

    kind: str
    glyph: str
    label: str
    done: str


#: 工具名 → 播报口径。未登记的工具走 ``_OTHER_SPEC``（图标不同、动作名不带猜测）。
TOOL_SPECS: dict[str, _ToolSpec] = {
    'fs_read': _ToolSpec(KIND_READ, '📁', '读取文件', '读完'),
    'fs_list': _ToolSpec(KIND_READ, '📁', '查看目录', '看完目录'),
    # K4 发现类：找文件/找内容是「检索」口径，批量读取仍算「读」。
    'fs_find': _ToolSpec(KIND_SEARCH, '🔍', '查找文件', '找完'),
    'fs_grep': _ToolSpec(KIND_SEARCH, '🔍', '检索内容', '检索完'),
    'fs_read_many': _ToolSpec(KIND_READ, '📁', '批量读取', '读完'),
    'web_search': _ToolSpec(KIND_SEARCH, '🔍', '搜索', '搜完'),
    'web_fetch': _ToolSpec(KIND_SEARCH, '📄', '阅读网页', '读完网页'),
    'memory_remember': _ToolSpec(KIND_EDIT, '🧠', '记住一件事', '记下了'),
    'memory_forget': _ToolSpec(KIND_EDIT, '🧠', '忘掉一条记忆', '忘掉了'),
    'fs_write': _ToolSpec(KIND_EDIT, '✍️', '写文件', '写完'),
    'fs_edit': _ToolSpec(KIND_EDIT, '✂️', '改文件', '改完'),
    'fs_undo': _ToolSpec(KIND_EDIT, '↩️', '撤销改动', '撤回完'),
    'fs_move': _ToolSpec(KIND_EDIT, '📦', '移动文件', '移动完'),
    # K4B 目录操作：真实工具调用，活动行显示真实计数（不编造"已完成 N 个"）。
    'fs_mkdir': _ToolSpec(KIND_EDIT, '📁', '新建目录', '建好了'),
    'fs_copy': _ToolSpec(KIND_EDIT, '📁', '复制', '复制完'),
    'fs_delete': _ToolSpec(KIND_EDIT, '🗑️', '移入删除区', '已移入删除区'),
    'fs_restore': _ToolSpec(KIND_EDIT, '↩️', '恢复', '恢复完'),
    'fs_batch': _ToolSpec(KIND_EDIT, '📦', '批量操作', '做完'),
    # K4C 文档读 / Office 定点编辑 / PDF 生成：真实工具调用，活动行显示真实计数。
    'fs_document': _ToolSpec(KIND_READ, '📄', '读取文档', '读完'),
    'fs_office_edit': _ToolSpec(KIND_EDIT, '📝', '改文档', '改完'),
    'fs_pdf_create': _ToolSpec(KIND_EDIT, '📄', '生成 PDF', '生成好了'),
    'screen_ocr': _ToolSpec(KIND_READ, '👀', '识别屏幕', '识别完'),
    'screen_look': _ToolSpec(KIND_READ, '👀', '看屏幕', '看完了'),
    'exec_shell': _ToolSpec(KIND_RUN, '🖥️', '跑一条命令', '跑完'),
    # P2-a（2026-10-31 第三轮复审）：`⏰` 是**唯一**「读类工具与可挂播报的写类工具共用
    # 图标」的地方。`schedule_list` 的完成词若只说「看完了」，那 `schedule_create/
    # cancel/pause/resume` 那一轮的人设播报（`_start_line` 渲染成 `⏰ {voice}`）只要恰好
    # 以它开头，就会被 `cards.step_tool_kind` 认成读，于是失败卡写下「只做了查看和读取，
    # 文件没有被改动」——半句真、半句假。读类完成词必须带**自己的主题词**（这里就是
    # 「定时任务」），守卫 `tests/test_chat_agent_progress.py::test_a_read_done_word_is_never_speakable_by_a_narratable_tool_on_the_same_glyph
    # never_speakable_by_a_narratable_tool_on_the_same_glyph`。
    'schedule_list': _ToolSpec(KIND_READ, '⏰', '查看定时任务', '看完定时任务'),
    'schedule_create': _ToolSpec(KIND_EDIT, '⏰', '建一条定时任务', '建好了'),
    'schedule_cancel': _ToolSpec(KIND_EDIT, '⏰', '取消定时任务', '取消好了'),
    'schedule_pause': _ToolSpec(KIND_EDIT, '⏰', '暂停定时任务', '暂停好了'),
    'schedule_resume': _ToolSpec(KIND_EDIT, '⏰', '恢复定时任务', '恢复好了'),
    # K3 任务账本：真实工具调用（成功/失败由注册表收口），活动行显示真实计数。
    'todo_write': _ToolSpec(KIND_EDIT, '📋', '更新任务账本', '账本更新完'),
    # P1 播报名册：`ask_user`（`pet/chat/agent_ask.py`）问用户一句并**有界地**等回答。
    # 它既不是读也不是写/跑，归"其他"；动作名说「提问」，不再笼统「正在调用工具」。
    # glyph 取通用工具那一个（`_OTHER_SPEC.glyph`）是**有意的**：助手面板的步骤 glyph
    # 是闭集（`pet/assistant/cards.py::_STEP_GLYPHS`），集合外的 glyph 会让这一步掉出
    # 步骤条、emoji 还会漏进正文——闭集扩了之后换 glyph 是一行。
    'ask_user': _ToolSpec(KIND_OTHER, '🛠', '提问', '问完了'),
}
_OTHER_SPEC = _ToolSpec(KIND_OTHER, '🛠', '调用工具', '做完了')

#: 映射到"已停下"这一档的执行状态码（K5）：必须与 `tool_execution.STOP_CODES`
#: 完全一致。这里不 import 执行层（渲染层不依赖执行层），改由守卫测试
#: `tests/test_tool_execution_deadline.py` 钉住两边的码集合。
STOP_PHASE_CODES = frozenset({'tool_cancelled', 'tool_timeout'})

#: 拒绝口径的原因码（这些不是"执行失败"，是"没被执行"）。
DENIED_CODES = frozenset({
    'fs_outside_whitelist',
    'denied_by_user',
    'denied_scheduler_disabled',
    'origin_forbidden',
    'no_surface',
    'screen_rate_limited',
    'screen_unsupported_argument',
    # P1（2026-10-31）：计划模式的只读闸**是闸门拦下**——不是工具出错，也不是用户拒绝
    # （码见 `pet/assistant/plan_mode.CODE_READONLY`）。同一个码必须同时被
    # `pet.chat.terminal_reason.TOOL_DENIED_CODES` 认下：播报层说"被拦下"、终态口径
    # 说"工具出错"就是 R0 §4 I-3 那类缺陷。两表同档由
    # `tests/test_assistant_terminal_codes.py` 钉住。
    'plan_mode_readonly',
})

#: ``ask_user`` 的十个原因码（`pet/chat/agent_ask.py` 的 ``CODE_*``）→ 人话。
#:
#: **为什么单独一份、又被两张表同时展开**：这十个码说的都是"这一问怎么收的"（没人接 /
#: 没等到回答 / 卡片没显示出来 / 选项太多 …），不是"工具内部出错"。渲染路径按失败档走
#: （``DENIED_CODES`` 不动，面板上仍是「提问没成功：<人话>」），但它们同样要在拒绝档
#: 答得出来——判档将来若变，文案不许掉回 ``ask_no_surface`` 这种英文码；两张表共用
#: 这一个 dict，是为了同一件事只有一句措辞。
#:
#: 键与 `agent_ask` 的 ``CODE_*`` 常量逐个对应，句子与界面侧兜底
#: （`pet/assistant/ask_card.CODE_TEXTS`）**逐字相同**：老会话落盘的 ``activity`` 行里
#: 还留着原因码，重开时由界面兜底换成句子，新会话走这张表——两处不同，就是同一件事
#: 在老会话与新会话里说两句不同的话。两条都由 `tests/test_chat_agent_progress.py` 钉住。
ASK_REASON_TEXT = {
    'ask_no_surface': '没有能回答的地方，这一问没有弹出来',
    'ask_timeout': '没等到回答（时间到了）',
    'ask_present_failed': '问题卡片没能显示出来',
    'ask_surface_closed': '问题被撤下了，没拿到回答',
    'ask_too_many_pending': '同时在等回答的问题太多',
    'ask_question_too_long': '问题太长了，超过了上限',
    'ask_empty_question': '没有给出要问的问题',
    'ask_too_many_options': '选项太多了，超过了上限',
    'ask_bad_options': '选项格式不对（要一组文字）',
    'ask_empty_answer': '你回了空内容，没拿到信息',
}

#: 原因码 → 人话（错在工具一侧）。未登记但形态安全的码原样附上，绝不回显原文。
#: D5/D6 两个**恢复事实**的人话（终止原因码也走这张表：`reason_text` 是唯一入口）。
#: 键从 `terminal_reason` 取常量，不在这里抄一遍字符串——同一件事只有一处定义。
RECOVERY_TEXT = {
    terminal_reason.REASON_CONTEXT_RECOVERED: '超出上下文上限，已压缩早期历史重试',
    terminal_reason.REASON_MODEL_FALLBACK: '主模型没响应，已切到备选模型',
}

REASON_TEXT = {
    'fs_not_found': '文件不在这里',
    'fs_no_path': '没给路径',
    'fs_is_directory': '那是个目录',
    'fs_not_directory': '那不是目录',
    'fs_too_large': '文件太大',
    'fs_bad_offset': '起始位置不是整数',
    'fs_bad_limit': '本页字数不是正整数',
    'fs_limit_too_large': '这一页要的字数超过上限',
    'fs_docx_unreadable': 'Word 正文读不出来',
    'fs_binary': '不是文本文件',
    'fs_decode': '编码不支持',
    'fs_locked': '文件被别的程序占用',
    'fs_permission': '没有读取这个文件的权限',
    # K4 发现类（`pet/chat/fs_discovery.py` 的原因码）
    'fs_bad_pattern': '匹配模式不对',
    'fs_bad_regex': '正则表达式不对',
    'fs_bad_max_depth': '层数不是整数',
    'fs_depth_too_large': '层数超过上限',
    'fs_bad_paths': '路径列表不对',
    'fs_duplicate_path': '路径重复了',
    'fs_budget_exhausted': '输出预算用完了',
    'fs_read_many_partial': '有文件没读成',
    'fs_read_many_failed': '这些文件都没读成',
    'fs_no_backup': '没有可撤销的备份',
    'fs_ambiguous_edit': '要替换的文本对不上',
    'fs_file_changed_on_disk': '读取之后文件被别人改过了',
    # K4B 目录操作（`pet/chat/fs_directory_ops.py` 的原因码）
    'fs_exists': '那里已经有东西了',
    'fs_is_root': '工作区根本身不能改',
    'fs_link_escape': '链接不跟随',
    'fs_target_exists': '目标位置已经有东西了',
    'fs_same_path': '源和目标是同一个位置',
    'fs_copy_not_file': '那不是普通文件或目录',
    'fs_copy_failed': '复制没成功',
    'fs_copy_mismatch': '复制出来的内容对不上',
    'fs_copy_source_changed': '复制期间源文件变了',
    'fs_copy_too_large': '太大了，超过复制上限',
    'fs_copy_too_many': '文件/目录太多，超过复制上限',
    'fs_copy_too_deep': '目录层数太深',
    'fs_target_replaced': '目标被别的写入换掉了',
    'fs_delete_failed': '没搬进删除区',
    'fs_delete_verify_failed': '搬进删除区之后核对不上',
    'fs_delete_not_file': '那不是普通文件或目录',
    'fs_delete_scan_failed': '删除前读不了目录',
    'fs_delete_too_many': '目录太大，没法先统计',
    'fs_delete_journal_invalid': '删除记录不完整',
    'fs_delete_backup_missing': '删除区里的备份不见了',
    'fs_delete_backup_changed': '删除区里的那份被改动过',
    'fs_delete_already_restored': '这次删除已经恢复过了',
    'fs_no_delete_journal': '没有删除记录',
    'fs_restore_failed': '恢复没成功',
    'fs_restore_verify_failed': '恢复之后核对不上',
    'fs_write_failed': '写盘没成功',
    'fs_bad_operations': '操作列表不对',
    'fs_batch_too_many': '一次最多 16 个操作',
    'fs_batch_duplicate_id': 'operation_id 重复了',
    'fs_batch_invalid_id': 'operation_id 不合法',
    'fs_batch_invalid_op': '有不认识的操作类型',
    'fs_batch_invalid_args': '有一项缺参数',
    'fs_batch_partial': '有操作没成功',
    'fs_batch_failed': '这些操作都没成功',
    'duplicate_operation': '这一项之前已经做过，没有重复执行',
    # K4C 文本/结构化（`pet/chat/fs_structured.py` 的原因码）
    'fs_encoding_unsupported_char': '这份文件的编码表示不了新字符',
    'fs_use_document': '这个文件要用 fs_document 读',
    'fs_bad_view': '这个文件没有结构化视图',
    'data_json_bad': 'JSON 解析失败',
    'data_csv_bad': 'CSV/TSV 解析失败',
    'data_xml_bad': 'XML 解析失败',
    'data_xml_doctype': 'XML 带 DOCTYPE，没有解析',
    'data_ini_bad': 'INI 解析失败',
    'data_too_large': '内容太大，没法解析',
    # K4C Office（`pet/chat/ooxml_edit.py` 的原因码）
    'office_unsupported_format': '这个格式不支持定点编辑',
    'office_use_office_edit': '表格/幻灯片要用 fs_office_edit',
    'office_missing_cell': '没给单元格',
    'office_missing_text': '没给要改的文字',
    'office_too_large': 'Office 文件太大',
    'xlsx_not_zip': '不是有效的 Excel 包',
    'xlsx_encrypted': 'Excel 文档是加密的',
    'xlsx_signed': 'Excel 文档带数字签名',
    'xlsx_protected': 'Excel 文档受保护',
    'xlsx_macro_inconsistent': '宏状态不一致，没敢改',
    'xlsx_bad_sheet': '没有这个工作表',
    'xlsx_bad_cell': '单元格写法不对',
    'xlsx_bad_range': '单元格范围不对',
    'xlsx_bad_value': '这个值写不进表格',
    'xlsx_shared_strings_bad': '共享字符串表损坏',
    'xlsx_no_sheet': '这里面没有工作表',
    'xlsx_no_sheet_part': '文件里缺工作表部件',
    'xlsx_no_workbook': '不是可读的表格',
    'xlsx_corrupt_xml': '表格内容损坏',
    'xlsx_edit_verify_failed': '改完核对不上，没有写入',
    'xlsx_too_large': 'Excel 文件太大',
    'xlsx_part_too_large': '包里有部件太大，改写要重打包整包',
    'xlsx_sheet_parse_too_large': '这张工作表太大，没法整份解析',
    'xlsx_package_too_large': '解压后总量太大',
    'xlsx_shared_formula_unsupported': '共享/数组公式改不了',
    'pptx_not_zip': '不是有效的 PowerPoint 包',
    'pptx_encrypted': '幻灯片是加密的',
    'pptx_signed': '幻灯片带数字签名',
    'pptx_protected': '幻灯片受保护',
    'pptx_bad_slide': '幻灯片页码不对',
    'pptx_no_slide': '这里面没有幻灯片',
    'pptx_no_slide_part': '文件里缺幻灯片部件',
    'pptx_no_presentation': '不是可读的演示文稿',
    'pptx_corrupt_xml': '幻灯片内容损坏',
    'pptx_no_match': '这一页没有这段文字',
    'pptx_ambiguous_edit': '这段文字在这一页里不唯一',
    'pptx_edit_verify_failed': '改完核对不上，没有写入',
    'pptx_too_large': 'PowerPoint 文件太大',
    'pptx_part_too_large': '包里有部件太大，改写要重打包整包',
    'pptx_package_too_large': '解压后总量太大',
    'pptx_complex_range': '这段文字跨了换行/制表符，改不了',
    'pptx_edit_control_char': '新文字里有换行/制表符，写不进一个文字片段',
    'fs_created_already_undone': '这次生成已经撤销过了',
    'fs_created_file_changed': '这份生成的文件后来被改过，不敢删',
    'fs_created_missing': '生成的文件已经不在原处',
    'fs_create_undo_failed': '删除生成的文件没成功',
    'ooxml_corrupt_xml': 'Office 包内容损坏',
    # B3 附件取材（`pet/chat/fs_structured.document_text` 的原因码）：这几种失败是
    # **不同的事**，所以各给一句话——加密要密码、扫描件要 OCR、损坏要换文件。
    'doc_encrypted': '文件加密了，需要密码',
    'doc_no_text': '没有可提取的文字（可能是扫描件）',
    'doc_empty': '文件里没有可读取的正文',
    'doc_corrupt': '文件损坏或格式不对',
    'doc_missing': '文件读不了',
    'doc_too_large': '文件太大',
    'doc_qt_unavailable': '本机缺少 PDF 阅读组件',
    'doc_unsupported': '这种格式取不了正文',
    'ooxml_encrypted': 'Office 包里有加密条目',
    'ooxml_edit_verify_failed': '改完核对不上，没有写入',
    'ooxml_edit_zip_write': '重新打包失败',
    # K4C PDF（`pet/chat/pdf_document.py` 的原因码）
    'pdf_not_found': 'PDF 不在这里',
    'pdf_unreadable': 'PDF 读不出来',
    'pdf_encrypted': 'PDF 是加密的',
    'pdf_qt_unavailable': '本机没有 PDF 读取组件',
    'pdf_bad_page_range': '页码不对',
    'pdf_page_range_too_large': '一次要读的页太多',
    'pdf_no_text': '这些页没有文字层',
    'pdf_too_large': 'PDF 太大',
    'pdf_create_encoding': '这些字符写不进 PDF',
    'pdf_invalid_text': '正文不是文本',
    'pdf_edit_unsupported': 'PDF 不支持原地编辑',
    'pdf_suffix_required': 'PDF 路径要用 .pdf 后缀',
    'fs_no_text': '没给正文',
    'memory_empty_text': '没给内容',
    'memory_lock_conflict': '记忆文件正被占用',
    'memory_service_unavailable': '记忆服务暂不可用，重连后再试',
    'web_empty_query': '搜索词是空的',
    'web_no_url': '没给网页地址',
    'web_no_results': '搜索引擎没有返回结果',
    'web_search_failed': '搜索服务没成功响应',
    'web_fetch_failed': '网页没打开',
    'unknown_tool': '没有这个工具',
    'tool_args_mismatch': '参数与工具契约对不上',
    'tool_args_type': '参数类型与工具契约对不上',
    'tool_exception': '工具内部出错了',
    # K5 执行状态（取消/超时/停下之后才做完）；与 `tool_execution` 的常量同名同义
    'tool_cancelled': '这一轮停了，没做',
    'tool_timeout': '超时了，停下了',
    'tool_cancelled_finishing': '停下之后才做完的',
    'tool_timeout_finishing': '超时之后才做完的',
    # 9A4c 产物核验（`pet/chat/agent_tools.py` 出口那道闸）
    'artifact_unverified': '说的和磁盘上不一致',
    'screen_capture_failed': '截屏失败',
    'screen_ocr_unavailable': '本机没有可用的文字识别',
    # K3 任务账本（`pet/assistant/plan.py` 的原因码）
    'plan_too_many': '清单最多 12 条',
    'plan_duplicate': '有两项内容重复',
    'plan_empty_text': '有一项没写内容',
    'plan_invalid_status': '状态只能是待办/进行中/完成',
    'plan_multiple_in_progress': '同时只能有一个进行中',
    'plan_invalid_argument': '清单格式不对',
    'plan_credential': '账本里不许写凭据',
    'plan_path': '账本里不许写绝对路径',
    'plan_write_failed': '账本没写进磁盘',
    # P1 ask_user 的十个码：一份来源、两张表共用（见 :data:`ASK_REASON_TEXT`）。
    **ASK_REASON_TEXT,
    # D5/D6 的恢复事实（码在 `terminal_reason`，人话只在这里有一份）：它们是**终止
    # 原因码**，会出现在步骤行/结论行的兜底路径上；不登记就只能吐出 `turn_*` 这种裸码。
    **RECOVERY_TEXT,
}

#: 拒绝原因码 → 人话。
DENIED_TEXT = {
    'fs_outside_whitelist': '不在允许访问的目录里',
    'denied_by_user': '你拒绝了',
    'denied_scheduler_disabled': '定时任务没开启',
    'origin_forbidden': '这个来源不能建定时任务',
    'no_surface': '没有可用的确认窗口',
    'screen_rate_limited': '这一轮看屏幕的次数用完了',
    'screen_unsupported_argument': '这个参数不被支持',
    # 计划模式只读期。文案与界面侧兜底 `plan_mode.READONLY_STEP_TEXT` **逐字相同**：
    # 老会话落盘的 activity 行里还留着这个码，重开时由界面兜底替换，新会话走这张表。
    'plan_mode_readonly': '计划模式里批准前不动手',
    # ask_user 的十个码在拒绝档也各有一句（渲染实际走失败档，理由见 `ASK_REASON_TEXT`）。
    **ASK_REASON_TEXT,
}

_SAFE_CODE_RE = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,47}$')
#: 模型句子里出现这些形态就判越界：绝对路径属于隐私正文，不该上播报。
_PRIVATE_PATTERNS = (re.compile(r'[A-Za-z]:[\\/]'), re.compile(r'/(?:Users|home|root)/'))
#: 系统提示/扮演卡的标记词：出现在播报里说明它在回显内部上下文。
_ECHO_MARKERS = ('【场景卡】', '【时间信息】', '【红线', '系统提示', 'system prompt',
                 '<|', '```')
_SEARCH_GLYPHS = ('🔍', '📄')
_TOOL_GLYPHS = ('📁', '🧠', '✍️', '✂️', '↩️', '📦', '👀', '🖥️', '🛠', '⏰', '📋',
                '🗑️', '❗', '🚫', '⏹', '📄', '📝', '📊')


def _credential_kind(text: str) -> str | None:
    """复用记忆闸的**同一个**凭据检测器（``memory.credential_kind``）。

    播报是旁路模块，所以惰性 import（别为了一个字符串检查把记忆栈拉进来）。检测器
    自己抛异常时按"命中"处理并记日志：宁可少说一句，也不把可能的密钥送进 activity
    ——那些行会被 ``ChatMessage.activity`` 持久化进会话文件。
    """
    try:
        from .memory import credential_kind

        return credential_kind(text)
    except Exception:  # noqa: BLE001 - 隐私闸坏了要 fail-closed，但必须留痕
        log.warning('播报的凭据检测不可用（这一行按越界处理）', exc_info=True)
        return 'unavailable'


def spec_for(tool: str) -> _ToolSpec:
    return TOOL_SPECS.get(str(tool or ''), _OTHER_SPEC)


#: 外部错误正文命中凭据形态时的替代语（不带原文，但要让用户知道"失败了、为什么不说"）。
CREDENTIAL_ERROR_SUMMARY = '请求失败（服务端返回了疑似凭据，已隐去）'


def safe_error_text(raw, *, summary: str = CREDENTIAL_ERROR_SUMMARY) -> str:
    """外部错误正文的安全摘要：命中**凭据形态** → 整段替换，一个字都不留原文。

    错误正文来自服务端（`error.message` / HTTP 错误体 / SSE 的 error 事件），它会把
    服务端看到的请求内容原样回显——包括回显出去的 API key。这些字符串会被 provider
    拼进 ``StreamEvent('status')``，而 status 行进气泡 activity **并随回答落盘**
    （`ChatMessage.activity`），且**不经过** :class:`ProgressNarrator`。所以闸必须放在
    这里、并被每一个"把外部错误正文写进 status/activity"的调用点复用。

    方向是保守的整段丢弃，不做局部涂抹：错误正文里的凭据前缀/后缀本身也是指纹，而
    "服务端返回了疑似凭据"这句话已经足够让用户判断下一步。失败**事实**照旧播报——
    宁可说法笼统，也不许把失败吞成什么都没发生。
    """
    text = ' '.join(str(raw or '').split())
    if not text:
        return ''
    kind = _credential_kind(text)
    if kind:
        # 只记模式名，值永远不进日志（与 `credential_kind` 的调用口径一致）。
        log.warning('外部错误正文含凭据形态（%s），已替换为安全摘要', kind)
        return summary
    return text


def line_bucket(line: str) -> str:
    """播报行归类：``search`` / ``tool`` / ``''``（旧会话里的老行照样能归类）。"""
    text = str(line or '')
    if text.startswith(_SEARCH_GLYPHS):
        return 'search'
    if text.startswith(_TOOL_GLYPHS):
        return 'tool'
    return ''


# ---------------------------------------------------------------- 编排 / 状态行
#: **不是工具播报**的那些 `StreamEvent('status')` 行的形状（`re.fullmatch`）。
#:
#: 为什么需要这张表（缺陷 F1，2026-10-31）：`providers::_tool_rounds` 在规划之前先发一条
#: 「正在判断是否需要使用工具…」，面板把它当步骤行收进步骤条（`cards.line_is_step` 为真），
#: 于是它跟着真实工具行一起进 `cards.file_fact`。它没有工具 glyph、`step_tool_kind` 认不出，
#: 旧口径把"认不出"一律当"可能有写操作"⇒ 整句返回空串。而**每个**真实回合的第一行都是它，
#: 所以失败卡上那句「只做了查看和读取，文件没有被改动」在真实路径上永远不出现——方向安全，
#: 功能死了。
#:
#: 它们是**编排事实**（在判断 / 在组织回答 / 预算或轮数用尽 / 无需工具），既不代表动过文件，
#: 也不代表没动，所以 `file_fact` 跳过它们、不参与"是不是全是只读"的判定。登记按形状写
#: （可变片段用 `.+`），不逐字抄 `providers` 里的每一条 f-string；守卫
#: `tests/test_chat_agent_progress.py::test_every_status_literal_is_registered_as_orchestration`
#: 用 AST 扫 `StreamEvent('status', <字面量>)`，新加一条编排文案没登记就红——漏登记的方向
#: 虽然仍是安全的（退化成"认不出"⇒不说），但那正是本条缺陷本身。
_ORCHESTRATION_PATTERNS = tuple(re.compile(pattern) for pattern in (
    # 规划开场（每个真实回合的第一条 status）
    r'正在判断是否需要(?:使用工具|联网)…',
    # 规划收口：拿到资料 / 截图描述，进入回答
    r'已获取(?:资料|截图描述)，正在组织回答…',
    r'工具有失败，正在按失败事实回答…',
    r'无需(?:工具|联网)，直接回答',
    # 规划降级：工具/联网不可用、后续轮失败改用已有资料
    r'.+不可用（.+），将直接回答',
    r'第 .+ 轮.+失败（.+），改用已有资料回答',
    # 预算与轮数上限
    r'工具阶段的时间预算用完了（.+ 秒），不再继续规划；已经拿到的资料照常用',
    r'已达工具调用轮数上限（.+ 轮），先按现有资料回答',
    # D5/D6 两个**恢复事实**（压缩早期历史重试 / 切到备选模型重试）：同样是编排事实，
    # 一次工具都没调过的那种回合也会出现（本条是 AST 守卫扫出来的，漏了会让那句真话
    # 在同一批回合里重新消失）。
    r'上下文超出模型上限，已把 .+ 条早期历史压缩成摘要，重试一次',
    r'主模型没响应（.+），已切到「.+」重试一次',
))


def is_orchestration_line(line: str) -> bool:
    """这一行 `StreamEvent('status')` 是不是**编排/状态**（不是工具播报）。

    只认 :data:`_ORCHESTRATION_PATTERNS` 里登记过的形状：认不出的一律返回 `False`
    ——调用方必须把它当"可能是工具"处理（宁可不说，别把"停下/截断"这类行豁免掉）。
    """
    text = str(line or '').strip()
    if not text:
        return False
    return any(pattern.fullmatch(text) for pattern in _ORCHESTRATION_PATTERNS)


# ---------------------------------------------------------------- 结果字面

def _clip(text, limit: int) -> str:
    value = str(text or '').strip()
    return value if len(value) <= limit else value[:limit] + '…'


def _credential_free(raw) -> str:
    """候选目标的凭据闸：命中（或探测器不可用）→ 空串，否则原样返回。

    **必须判在原始值上**（截断之前）：凭据形态表要的是"前缀 + 足够长的随机串"
    （`github_pat_` ≥20 位、`AIza` ≥35 位、`sk-` ≥16 位）。先截再判的话，24 字的
    搜索词只留下前缀加十几个字符，检测器就再也认不出来，于是「正在搜索 xxx」与成功
    行会带着凭据的**前半段**进 `ChatMessage.activity`——那些行是落盘的。
    """
    text = str(raw or '').strip()
    if not text:
        return ''
    kind = _credential_kind(text)
    if kind:
        # 只记模式名，值永远不进日志（与 `credential_kind` 的调用口径一致）。
        log.warning('工具目标含凭据形态（%s），已留空', kind)
        return ''
    return text


def _safe_target(raw, limit: int) -> str:
    """先凭据判定、再截断的最小化目标（命中凭据 → 整段留空，不做部分涂抹）。"""
    text = _credential_free(raw)
    return _clip(text, limit) if text else ''


def _basename(value) -> str:
    """路径只留最后一段（Windows / POSIX 分隔符都认），绝对路径不上播报。

    凭据判定落在**传进来的原始路径**上：既挡住"文件名本身就是凭据"，也挡住
    "/home/u/github_pat_xxx…/notes.txt" 这种把凭据摆在上一段里的形态。
    """
    text = _credential_free(value)
    if not text:
        return ''
    parts = [part for part in text.replace('\\', '/').split('/')
             if part and part not in ('.', '..')]
    return _clip(parts[-1] if parts else text, _TARGET_CHARS)


#: 可播报主机名的**保守**字符集：字母数字、`-`、`.`（域名 / IPv4）、`:`（IPv6 文本
#: 形态）、`[` `]`（IPv6 字面量的方括号形态）。反斜杠、空格、`@`、`/`、`%`、控制
#: 字符一个都不在里面——`urlsplit` **不把反斜杠当路径分隔符**，`https://example.com\
#: private-note` 的 hostname 里会带着 `\private-note`，那会原样上播报。
_HOST_TEXT_RE = re.compile(r'^[A-Za-z0-9.\-:\[\]]+$')
#: 显式 scheme 的形态（`javascript:` / `file:` / `mailto:`）：没有 `//` 的伪协议也要
#: 认出来，否则 `javascript:alert(1)` 会被当成「host:port」并播报出 `javascript`。
_SCHEME_RE = re.compile(r'^([A-Za-z][A-Za-z0-9+.\-]*):')
_HTTP_SCHEMES = ('http', 'https')
_IPV6_TEXT_CHARS = frozenset('0123456789abcdefABCDEF:.')


def _host_of(netloc) -> str:
    """authority（`host:port` / `[v6]:port`）→ **验证过**的主机名；不认识就留空。"""
    text = str(netloc or '')
    if not text or text != text.strip() or not _HOST_TEXT_RE.match(text):
        return ''
    if '[' in text or ']' in text:
        if not text.startswith('['):
            return ''
        end = text.find(']')
        if end < 0:
            return ''
        inner, rest = text[1:end], text[end + 1:]
        if not inner or any(char not in _IPV6_TEXT_CHARS for char in inner):
            return ''
        if rest and not (rest.startswith(':') and rest[1:].isdigit()):
            return ''
        return inner.lower()
    host, sep, port = text.partition(':')
    if sep and not port.isdigit():
        # `javascript:alert(1)` 这种「协议名被当成主机」的形态、以及非法端口
        return ''
    if not host or host.startswith('.') or host.endswith('.'):
        return ''
    return host.lower()


def _host_only(value) -> str:
    """网页只留**验证过的 HTTP(S) 主机名**：路径、查询串、端口与 URL 里的用户名密码都不上播报。

    原始 URL 先过凭据闸（`?token=…` / `/ghp_…` 这类）：保守方向是"这条播报不带目标"，
    而不是"只留主机名所以随便放"。

    主机名按 :func:`urllib.parse.urlsplit` 的 `.hostname` 取，**不用正则抠 `://` 之后
    那一段**：那段是 authority（`user:pass@host:port`），`https://alice:rosebud99@
    example.com/page` 会把 `alice:rosebud99@example.com` 整个播报出去。凭据形态表不认
    URL userinfo 这种写法，`start` 事件又在网络执行**之前**发出（网络接受与否都不影响
    泄露），这行还会随回答写进会话文件。所以含 userinfo 的候选**整段留空**——连主机名
    都不显示：那种 URL 里主机名本身也没有播报价值，而少说一句永远比说漏安全。

    **只解析不验证**是不够的（第四轮复审）：`urlsplit` 不把反斜杠当路径分隔符，于是
    `https://example.com\\private-note` 的 hostname 里带着 `\\private-note` 被播报出去；
    `javascript:` / `file:` / `ftp:` 也没有统一拒绝。所以这里核三件事，任何一条不成立
    就整段留空（宁可少显示一句）：① 有显式 scheme 时必须是 http/https；② 主机名必须
    匹配 :data:`_HOST_TEXT_RE` 的保守字符集，端口只能是数字；③ 解析不了（非法 IPv6
    字面量等）同样留空。
    """
    text = _credential_free(value)
    if not text:
        return ''
    # 绝对 Windows 路径（`C:\Users\...`）不是 URL：它的"第一段"是盘符，抠出来会变成
    # 一个假主机名（`C:` → `c`）。路径正文本来也不上播报。
    if _PRIVATE_PATTERNS[0].match(text):
        return ''
    if '://' in text:
        candidate = text
    elif text.startswith(('/', '\\')):
        return ''
    else:
        # 没有 `//` 的形态（`example.com/a?q=1`）按"网络位置"解析，但先认伪协议：
        # `javascript:alert(1)` / `file:/etc/passwd` / `data:text/html,…` 的冒号后面
        # **不是数字**，那就不是 host:port，一律留空。`example.com:8443` 的冒号后面
        # 是端口数字，照旧当网络位置。
        head = _SCHEME_RE.match(text)
        if head is not None and head.group(1).lower() not in _HTTP_SCHEMES:
            if not text[head.end():head.end() + 1].isdigit():
                return ''
        candidate = '//' + text
    try:
        parts = urllib.parse.urlsplit(candidate)
        userinfo = parts.username is not None or parts.password is not None
    except ValueError:  # 非法 IPv6 字面量等：解析不了就不播报
        return ''
    if userinfo:
        log.warning('网页目标含 URL 凭据（userinfo），已整段留空')
        return ''
    scheme = str(parts.scheme or '').lower()
    if scheme and scheme not in _HTTP_SCHEMES:
        return ''
    host = _host_of(parts.netloc)
    return _clip(host, _TARGET_CHARS) if host else ''


def target_of(tool: str, args) -> str:
    """从参数派生**可播报**的目标；正文类参数一律不取。

    每个分支都走 :func:`_safe_target` / :func:`_credential_free`：判据是"原始候选值
    先过凭据闸，再截断"，对所有分支统一成立（`web_search` 的搜索词只是最容易中招的
    那一条，`exec_shell` 的配方名、路径类工具的路径同样可能被粘上凭据）。
    """
    payload = args if isinstance(args, dict) else {}
    name = str(tool or '')
    if name in ('fs_read', 'fs_list', 'fs_find', 'fs_grep', 'fs_document'):
        return _basename(payload.get('path') or payload.get('target'))
    if name == 'fs_read_many':
        # 批量读取的目标是「几个文件」，逐个名字会把一行播报撑爆，也泄露了用户在看什么。
        listed = payload.get('paths')
        if isinstance(listed, (list, tuple)) and listed:
            return f'{len(listed)} 个文件'
        return ''
    if name in ('fs_write', 'fs_edit', 'fs_undo'):
        return _basename(payload.get('path'))
    if name in ('fs_office_edit', 'fs_pdf_create'):
        # 改文档/生成 PDF 都是"改盘"：只报文件名，单元格内容与正文一个字都不上播报。
        return _basename(payload.get('path'))
    if name in ('fs_mkdir', 'fs_delete', 'fs_restore'):
        return _basename(payload.get('path'))
    if name == 'fs_copy':
        # 复制是「源留着、目标多一份」：两头都要说清，但**绝不能**两头都取 target
        # （那会变成「副本 → 副本」，用户看不出源是哪个）。
        source = _basename(payload.get('source'))
        target = _basename(payload.get('target'))
        pair = f'{source} → {target}' if source and target else (source or target)
        return _clip(pair, _TARGET_CHARS * 2)
    if name == 'fs_batch':
        # 批量一次动多处：逐条名字会把一行撑爆，也泄露用户在整理什么；只报项数。
        listed = payload.get('operations')
        if isinstance(listed, (list, tuple)) and listed:
            return f'{len(listed)} 个操作'
        return ''
    if name == 'fs_move':
        # 移动把源文件**真的搬走**：源与目标都要说清（否则用户看不到东西去哪了），
        # 但只取最后一段名字——路径正文不上播报，也不插值任何文件内容。
        source = _basename(payload.get('source'))
        target = _basename(payload.get('target'))
        pair = f'{source} → {target}' if source and target else (source or target)
        return _clip(pair, _TARGET_CHARS * 2)
    if name == 'web_search':
        return _safe_target(payload.get('query'), _QUERY_CHARS)
    if name == 'web_fetch':
        return _host_only(payload.get('url'))
    if name == 'exec_shell':
        return _safe_target(payload.get('recipe_id'), _TARGET_CHARS)
    # 记忆正文（text）/ 屏幕提问（question）/ 定时任务标题（title）都不上播报。
    return ''


def reason_text(code: str, *, denied: bool = False) -> str:
    """原因码 → 人话；形态安全的未知码原样附上，其余一律「工具返回失败」。"""
    raw = str(code or '')
    table = DENIED_TEXT if denied else REASON_TEXT
    if raw in table:
        return table[raw]
    if _SAFE_CODE_RE.match(raw):
        return raw
    return '被拦下了' if denied else '工具返回失败'


def finishing_line(tool: str, code: str = '') -> str:
    """``*_finishing`` 那条"**这一步其实已经做完**"的界面事实（K5 返工第 7 条）。

    停止指令比动作完成先到的场合，用户看到的第一句是"做完这一步就停"，随后必须是
    这一句：动作真的做完了、结果是真实的。它不是"取消成功"，也不是"失败"。
    """
    spec = spec_for(tool)
    reason = '停下之后完成的' if str(code or '') != 'tool_timeout_finishing' else '超时之后完成的'
    return f'{spec.glyph} {tool} 这一步已经做完（{reason}，结果有效）'.strip()


def phase_of(ok: bool, code: str = '') -> str:
    """终态归类：拒绝码 ≠ 失败码（前者是"没被执行"，后者是"执行了但没成"），
    取消码又有自己的一档（"这一轮停了"，界面上不该显示成"没成功"）。

    K5 的 ``tool_cancelled`` / ``tool_timeout`` 都用 ``STOP_PHASE_CODES`` 判定：
    两者都是"用户或预算叫停"，不是工具本身出错。``*_finishing`` 那条码表示动作
    **已经做完**（``ok=True`` 时走成功分支，界面文案由 ``detail`` 说清"停下之后才做完"）。
    """
    if ok:
        return PHASE_OK
    if str(code or '') in STOP_PHASE_CODES:
        return PHASE_CANCELLED
    return PHASE_DENIED if str(code or '') in DENIED_CODES else PHASE_FAIL


# ---------------------------------------------------------------- 结构化事件

@dataclass(frozen=True)
class ToolProgress:
    """一次工具调用的一条播报事件（结构化；文案由 :class:`ProgressNarrator` 渲）。

    ``target`` 已最小化（文件名 / 主机名 / 截断后的查询词），**不含**绝对路径与
    正文；``detail`` 只放结果计数这类安全补充（「找到 3 条结果」）。``voice`` 是
    模型写在 planner 回合里的那句人设播报（已过校验，空 = 用中性降级）。
    """

    tool: str
    phase: str
    kind: str = KIND_OTHER
    glyph: str = ''
    label: str = ''
    done: str = ''
    target: str = ''
    detail: str = ''
    code: str = ''
    voice: str = ''


def start_progress(tool: str, args) -> ToolProgress:
    spec = spec_for(tool)
    return ToolProgress(str(tool or ''), PHASE_START, spec.kind, spec.glyph, spec.label,
                        spec.done, target_of(tool, args))


def result_progress(tool: str, args, *, ok: bool, code: str = '', detail: str = '') -> ToolProgress:
    spec = spec_for(tool)
    phase = phase_of(ok, code)
    glyph = {PHASE_OK: spec.glyph, PHASE_FAIL: '❗', PHASE_DENIED: '🚫',
             PHASE_CANCELLED: '⏹'}[phase]
    return ToolProgress(str(tool or ''), phase, spec.kind, glyph, spec.label, spec.done,
                        target_of(tool, args), str(detail or ''), str(code or ''))


def attach_voice(progress: ToolProgress, voice: str) -> ToolProgress:
    """把模型那句已校验的播报挂到这条事件上（只对 ``start`` 阶段有意义）。

    ``SOBER_TOOLS``（执行命令 / 写文件 / 移动 / 删记忆）一律**不挂**：高风险与不可逆
    动作要用户先看清事实，这时候卖萌是坏体验，也让确认框更难读——``fs_move`` 会真的
    把源文件搬走，源与目标路径比一句俏皮话重要得多。
    """
    text = str(voice or '')
    if not text or progress.phase != PHASE_START or progress.tool in SOBER_TOOLS:
        return progress
    return ToolProgress(progress.tool, progress.phase, progress.kind, progress.glyph,
                        progress.label, progress.done, progress.target, progress.detail,
                        progress.code, text)


# ---------------------------------------------------------------- 模型句子校验

def _collapse(text) -> str:
    return ' '.join(str(text or '').split())


def _shares_window(text: str, prompt: str, size: int) -> bool:
    """``text`` 与 ``prompt`` 是否有长度为 ``size`` 的连续重合（判提示词回声）。"""
    if not prompt or len(prompt) < size or len(text) < size:
        return False
    hay = prompt.casefold()
    needle = text.casefold()
    for start in range(0, len(needle) - size + 1):
        if needle[start:start + size] in hay:
            return True
    return False


def aside_count(text: str) -> int:
    """括号心声的配额（按左括号计，半角全角都算）：一对算一次，不配对也算一次。"""
    value = str(text or '')
    return value.count('（') + value.count('(')


def validate_public_status(raw, *, guard=(), guard_strict=(), style='') -> str:
    """校验模型给的 ``public_status``；不合格返回空串（调用方转中性降级）。

    拒绝的条件（都是"宁可不说，也不能说错/说漏"的方向）：

    * 空、超过 :data:`STATUS_MAX_CHARS`、或带代码块/ECHO 标记；
    * 含**凭据形态**（复用 :func:`pet.chat.memory.credential_kind` 那一个检测器）：
      播报行会随回复写进 ``ChatMessage.activity`` 并落盘，所以它和落库前闸必须同源。
      典型路径是模型一边调 ``memory_remember`` 一边把密钥写进播报——记忆闸拒写了，
      播报却先把正文存下来了；
    * 含 ``guard`` 的**任一片段**（场景卡）——扮演不许混进 agent。整张卡片常常是
      「海底咖啡馆，窗边有一张红桌子」这种多段文本，只比整串的话，播报里泄露一段就能
      过（见 :data:`GUARD_FRAGMENT_MIN`）。场景卡里的通用名词（「桌子」）误杀代价高，
      所以这一段走**长度阈值**；
    * 含 ``guard_strict`` 的**任一片段**（在场人物卡）——**不看长度阈值**。人物姓名通常
      只有 2-3 个字（「李明」），走 4 字阈值等于把真名直接放行；姓名误杀的代价只是这一
      轮退回中性状态行，可接受。哪个字段走哪一档由调用方显式指定（见
      :func:`pet.chat.widgets.ChatWindow._send`），这里不靠猜字段；
    * 含绝对路径形态（隐私正文不上播报）；
    * 与角色卡（``style``，默认 :data:`FEIDA_YU_STYLE`）有 ≥
      :data:`STATUS_PROMPT_WINDOW` 字的连续重合：角色卡是说话方式的约束，不是台词，
      被念出来说明模型在复读设定；
    * 括号心声超过配额（>1 对，或括号内 >:data:`STATUS_ASIDE_MAX_CHARS` 字）：
      心声是给人看的一句吐槽，不许膨胀成「思考过程」。
    """
    text = _collapse(raw).strip('「」“”"\'')
    if not text or len(text) > STATUS_MAX_CHARS:
        return ''
    if any(marker in text for marker in _ECHO_MARKERS):
        return ''
    if _credential_kind(text):
        return ''
    if any(pattern.search(text) for pattern in _PRIVATE_PATTERNS):
        return ''
    if aside_count(text) > 1:
        return ''
    inner = _longest_aside(text)
    if inner and len(inner) > STATUS_ASIDE_MAX_CHARS:
        return ''
    if _leaks_guard(text, guard):
        return ''
    if _leaks_guard(text, guard_strict, strict=True):
        return ''
    card = _collapse(style or FEIDA_YU_STYLE)
    if _shares_window(text, card, STATUS_PROMPT_WINDOW):
        return ''
    return text


def _guard_fragments(fragment) -> tuple[str, ...]:
    """把一个 guard（整张场景卡/人物卡）拆成可比对的**实体级片段**。

    第一位是整串（与旧口径逐字等价），其余是按标点/换行/**空白**/斜杠切开的各段去
    空白版本。场景卡天然就是「海底咖啡馆，窗边有一张红桌子」或「海底咖啡馆 窗边有
    红桌子」这种多段句式，只有拆开才能发现「播报只泄露了其中一段」。
    """
    raw = str(fragment or '')
    pieces: list[str] = []
    for part in [raw, *_GUARD_SPLIT_RE.split(raw)]:
        text = _collapse(part)
        if text and text not in pieces:
            pieces.append(text)
    return tuple(pieces)


def _leaks_guard(text: str, guard=(), *, strict: bool = False) -> bool:
    """``text`` 是否含 guard 的整串、或某个实体片段。

    ``strict=False``（场景卡）要求片段 ≥ :data:`GUARD_FRAGMENT_MIN` 字：场景卡里全是
    「桌子」这种 2-3 字通用名词，不设阈值会把正常播报全杀掉。``strict=True``（人物卡）
    任何非空片段都算命中：人物姓名本来就短，2-3 字的名字必须拦（`roleplay_cast` 走的
    就是这一档，见 :func:`validate_public_status`）。
    """
    low = text.casefold()
    for fragment in guard or ():
        whole = _collapse(fragment).casefold()
        for piece in _guard_fragments(fragment):
            piece_low = piece.casefold()
            if piece_low not in low:
                continue
            # 整串永远算命中（旧口径不动）；拆开的片段在宽松档要够长才算。
            if piece_low == whole or strict or len(piece) >= GUARD_FRAGMENT_MIN:
                return True
    return False


def _longest_aside(text: str) -> str:
    """取出括号里最长的一段内容（用于配额判断）；没有括号返回空串。"""
    best = ''
    for match in re.finditer(r'[（(]([^）)]*)[）)]', str(text or '')):
        piece = match.group(1).strip()
        if len(piece) > len(best):
            best = piece
    return best


# ---------------------------------------------------------------- 渲染 / 节流

_NEUTRAL_CANCEL = '⏹ 已停下，这一轮没做完'
_LINE_CAP_MARK = '…后面还有步骤，先不逐条报了'


class ProgressNarrator:
    """把 :class:`ToolProgress` 渲染成界面行，并做合并/节流。

    渲染本身**不加角色口吻**：有模型的 ``voice`` 就用模型现写的那句（已校验），
    没有就用中性真实状态。角色卡（:data:`FEIDA_YU_STYLE`）只进提示词约束说话方式，
    本地不保存任何台词样本——同一句模板绝不反复出现在每一步。
    """

    def __init__(self, *, clock=None) -> None:
        self._clock = clock or time.monotonic
        self._lines = 0
        self._capped = False
        self._started = 0
        self._streak_kind = ''
        self._streak = 0
        self._streak_spec: _ToolSpec | None = _OTHER_SPEC
        self._merged = 0
        self._last_text = ''
        self._last_ts = 0.0

    def narrate(self, progress: ToolProgress) -> tuple[str, ...]:
        """渲染一条事件；任何异常都只丢这一行，绝不上抛到工具路径。"""
        try:
            return tuple(self._narrate(progress))
        except Exception:  # noqa: BLE001 - 播报是旁路：坏了不许影响干活
            log.warning('工具播报渲染失败（已跳过这一行）', exc_info=True)
            return ()

    def cancelled(self) -> tuple[str, ...]:
        """用户中途停下：只有真报过活儿才说话（否则保持静默，不动界面）。"""
        if not self._started:
            return ()
        lines = self.flush()
        return tuple(lines) + tuple(self._accept(_NEUTRAL_CANCEL, critical=True))

    def stopping(self, *, tool: str = '', cancel_mode: str = '') -> tuple[str, ...]:
        """**按下停止的当下**如实说一句"接下来会发生什么"（K5）。

        同步动作不会被杀线程打断，所以这里不能像 `cancelled()` 那样一律说"已停下"：
        会合作取消的工具会说"下一步检查点停下"，不会中断的动作会说"做完就停"。
        没有工具在跑时保持静默（旧行为），因为那时根本没有"收尾"这回事。
        """
        name = str(tool or '').strip()
        if not name:
            return ()
        if str(cancel_mode or '') == 'cooperative':
            line = f'⏹ 正在停下：{name} 会在下一个检查点停下'
        else:
            line = f'⏹ 正在停下：{name} 不能中途打断，做完这一步就停'
        return tuple(self._accept(line, critical=True))

    def flush(self) -> tuple[str, ...]:
        """收口：把还在合并里的成功次数补成一句如实计数（轮末/换类/停下时调）。"""
        try:
            text = self._flush_merge()
            return tuple(self._accept(text, critical=True)) if text else ()
        except Exception:  # noqa: BLE001 - 播报是旁路
            log.warning('播报收口失败（已跳过）', exc_info=True)
            return ()

    # ---- 渲染 ----
    def _narrate(self, progress: ToolProgress) -> list[str]:
        phase = progress.phase
        if phase == PHASE_START:
            self._started += 1
            return self._accept(self._start_line(progress), critical=False)
        if phase in (PHASE_FAIL, PHASE_DENIED):
            # 失败/拒绝优先于一切节流：这一条不许被合并或上限吃掉；先把欠的计数补上。
            lines = list(self.flush())
            lines.extend(self._accept(self._result_line(progress), critical=True))
            return lines
        if phase == PHASE_CANCELLED:
            lines = list(self.flush())
            lines.extend(self._accept(_NEUTRAL_CANCEL, critical=True))
            return lines
        return self._accept_ok(progress)

    def _accept_ok(self, progress: ToolProgress) -> list[str]:
        """连续同类成功合并：前 3 条照发，之后静默计数；换类时补一句「又完成 N 次」。"""
        lines: list[str] = []
        if progress.kind == self._streak_kind:
            self._streak += 1
        else:
            flushed = self._flush_merge()
            if flushed:
                lines.extend(self._accept(flushed, critical=False))
            self._streak_kind, self._streak = progress.kind, 1
            self._streak_spec = spec_for(progress.tool)
        if self._streak <= REPEAT_MERGE_AFTER:
            lines.extend(self._accept(self._result_line(progress), critical=False))
        else:
            self._merged += 1
        return lines

    def _flush_merge(self) -> str:
        """把「被合并掉的那几次」补成一句如实计数，不让它们凭空消失。"""
        if not self._merged or self._streak_spec is None:
            return ''
        count = self._merged
        self._merged = 0
        return self._with_glyph(self._streak_spec.glyph,
                                f'又完成 {count} 次{self._streak_spec.label}')

    def _accept(self, text: str, *, critical: bool) -> list[str]:
        text = str(text or '').strip()
        if not text:
            return []
        if not critical:
            if _credential_kind(text):
                # 播报行会随回复落进 ``ChatMessage.activity``：凭据形态一律不上屏。
                # 只拦非关键行——失败/拒绝行由固定文案表渲染，永远不含正文。
                log.warning('播报行含凭据形态，已丢弃')
                return []
            if self._lines >= MAX_LINES_PER_TURN:
                if self._capped:
                    return []
                self._capped = True
                self._lines += 1
                return [self._with_glyph('…', _LINE_CAP_MARK)]
            now = self._clock()
            if text == self._last_text and (now - self._last_ts) < DEDUPE_SECONDS:
                return []
            self._last_text, self._last_ts = text, now
        self._lines += 1
        return [text]

    def _with_glyph(self, glyph: str, text: str) -> str:
        return f'{glyph} {text}'.strip()

    def _start_line(self, progress: ToolProgress) -> str:
        if progress.voice:
            return self._with_glyph(progress.glyph, progress.voice)
        target = progress.target
        body = f'正在{progress.label}' + (f'：{target}' if target else '')
        return self._with_glyph(progress.glyph, body)

    def _result_line(self, progress: ToolProgress) -> str:
        detail = str(progress.detail or '').strip()
        if progress.phase == PHASE_OK:
            body = detail or (f'{progress.done}'
                              + (f' {progress.target}' if progress.target else ''))
            return self._with_glyph(progress.glyph, body)
        denied = progress.phase == PHASE_DENIED
        reason = reason_text(progress.code, denied=denied)
        verb = '被拦下' if denied else '没成功'
        return self._with_glyph(progress.glyph, f'{progress.label}{verb}：{reason}')


# ---------------------------------------------------------------- 装配

def narrator_for_config(config: object = None) -> ProgressNarrator:
    """给 provider 用：运行环境里带着旁白器就复用它，否则新建一个中性旁白器。

    v4 主路径的人设来自模型的 ``public_status``，所以旁白器**不保存**角色口吻——
    它只负责渲染（有模型句子用句子，没有用中性真实状态）与合并/节流。
    """
    runtime = getattr(config, 'agent', None)
    narrator = getattr(runtime, 'progress', None)
    if isinstance(narrator, ProgressNarrator):
        return narrator
    return ProgressNarrator()
