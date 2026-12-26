# -*- coding: utf-8 -*-
"""助手设置四页的**全部中文文案**（唯一出处）。

来源：`D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md`
§1（四页信息架构，逐字文案在表格里）与 §4（记忆页文案）。表格里那几列标着
「说明（逐字）」——那是**产品规格**，不是草稿：这一节里改一个字、润一次色、精简
半句，都是缺陷，不是优化。所以本模块只有赋值，没有加工。

**2026-11-24 例外（用户口径，优先于上面的「逐字」）**：用户原话「这个设置使用体验烂
完了，特别是模型这一块，根本看不懂啊，连我都看不懂什么用怎么搞，还有各自莫名其妙
的说明也不知道这是给用户看的还是给你看的」。模型页因此按 Kimi Code 的供应商页重写
（`docs/KIMICODE-UI-REFERENCE-2026-11-21.md` §2.3 / §5.3 / §6.2）：术语只说用户的
**服务商 / 接口地址 / 密钥**，不说「连接 / 协议 / 端点 / 凭据 / 钥匙串 / 装配 /
验证模型推理」；说明只写"选什么、会怎样"，不解释机制。别页的逐字文案不动。

三条纪律：

1. **一个语义一个常量**。同一个字符串出现在两个位置（例如「模型」既是页名、又是
   组名、又是行标题）时留三个常量：将来只改其中一处的时候，改的人不会连带改掉
   另外两处。
2. 带占位符的句子**保持规格里的原样**（`{N}` / `{M}` / `{K}` / `{date}` / `{原因}`，
   以及记忆页那个裸 `N`）。填值在页面模块里做，措辞留在这一份里。
3. `ALL_COPY` 是给守卫遍历用的扁平表（元组常量展开进去）。新增文案必须同时登记；
   `tests/test_assistant_settings_rows.py` 用「模块里每个大写字符串常量都在
   `ALL_COPY` 里」这条反过来守，漏登记会红。

**不上屏的东西刻意不在本模块**：§1.3 从搜索来源下拉里移除的三个引擎
（`博查 Bocha（需 API Key）` / `Tavily（需 API Key）` / `DeepSeek 搜索（使用现有
服务商密钥）`）是规格点名要从常规面拿掉的字面量，收进来就等于把它们又摆回用户的
视线里；残留配置的回显走 `EXEC_SEARCH_SOURCE_CONFIGURED` 这条前缀 + 运行时自己的
引擎名（B2）。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 页名 / 导航
PAGE_MODELS = "模型"
PAGE_EXEC = "对话偏好"
PAGE_MEMORY = "记忆"
PAGE_ADVANCED = "高级"

#: 「工具管理」是「高级」的二级页（§1.6）：页头写这个，左列仍高亮「高级」。
ADVANCED_SUBPAGE_TOOLS = "高级 · 工具管理"
ADVANCED_BACK = "返回高级"

#: 鱼群页那枚显式「保存」（那一页仍是草稿语义）
SAVE = "保存"

#: 「模型」页页脚上**唯一**的显式动作：把这一格里的密钥写进系统凭据。
#:
#: 2026-11-25（用户口径「保存→即时生效是做不到吗」+ 上游 Kimi Code 2.6.0 证据：整个设置
#: 组件里 `settings.save` / 「保存」/「完成」/ `apply` 全为 0 命中，每次改动都是一次写入）：
#: 这一页的其余改动全部即时写盘，页面上因此**没有「保存」字样**；只有"把密钥交给系统"
#: 这一件事不可撤销、也不该在打字途中发生，才留一次用户按下去的动作。
MODEL_KEY_SAVE = "保存密钥"

# ---------------------------------------------------------------- 1.2 模型页
# 2026-11-24 用户口径（原话）：「这设置使用体验烂完了，特别是模型这一块，根本看不懂啊，
# 连我都看不懂什么用怎么搞」。改法照 Kimi Code 设置页（用户截图「模型供应商」那一页）：
# 分组叫**服务商**，不叫「连接」——"连接"是 Harness 的内部概念，用户心里只有"哪一家"。
MODEL_GROUP_CONNECTION = "服务商"
#: 主路径第二段：既切换已有模型，也能从服务商发现或手填；不再只报名词「模型列表」。
MODEL_GROUP_MODELS = "模型列表"
#: 第三组装的是这一家的密钥与两次测试（B7 之前它叫「密钥与验证」，而"验证"既不是用户
#: 的词、也没说清里面那两行是干什么的）。
MODEL_GROUP_KEYS = "API 密钥"

#: 2026-11-24：行标题从「当前使用」改成一句问句——用户要回答的就是"现在用哪一家"。
#: 说明只写"换一家会怎样"，并把改地址的入口指出来（细节那一组默认收起，不指就等于藏）。
MODEL_CONNECTION_TITLE = "现在用哪一家"
MODEL_CONNECTION_DESC = ""
MODEL_CONNECTION_ACTION = "添加服务商"

#: 预设行的标题说**这一行干什么**，不与上一行撞词：上一行问"用哪一家连接"，
#: 这一行只是拿一家常见服务商去填地址与接口格式。两行都叫「服务商」时用户分不清
#: 哪个是"现在生效的"、哪个是"填地址的模板"（2026-11-24 渲染实图复看后改的口径）。
MODEL_PROVIDER_TITLE = "服务商预设"
MODEL_PROVIDER_DESC = "预设会自动填好地址"
MODEL_PROVIDER_ITEMS = ("DeepSeek", "OpenAI", "Anthropic", "Gemini", "自定义")

MODEL_BASE_URL_TITLE = "接口地址"
MODEL_BASE_URL_DESC = "填写服务商提供的地址"

#: 自定义服务商的格式选项收在高级设置中。
MODEL_PROTOCOL_TITLE = "接口格式"
MODEL_PROTOCOL_DESC = "自定义服务商才需选择"
MODEL_PROTOCOL_ITEMS = ("OpenAI 兼容", "Anthropic", "Gemini", "OpenAI Responses")

#: 「认证方式」（2026-11-27）：本机上的引擎靠"只在这台机器上监听"鉴权，给它发一个凭据头
#: 只有两种结局——端点不看（噪音），或者**别的**正监听的东西收下（凭据外泄）。所以"这条
#: 连接怎么证明自己"是用户的一句话，不是按主机名猜的行（`contracts/config.md` §6）：
#: 缺省 `bearer`（旧连接一字不变），显式「不认证」才换。
MODEL_AUTH_TITLE = "认证方式"
#: 说明只讲用户能做的那件事与它的边界：其余三种接口格式各有自己的凭据头，本版没有给它们
#: 这个开关——服务端保存时就拒（`unsupported`），所以这一句必须写在用户点之前。
MODEL_AUTH_DESC = "本地模型可不带密钥"
MODEL_AUTH_ITEMS = ("带密钥", "不认证")

MODEL_KEY_TITLE = "访问密钥"
MODEL_KEY_DESC = "新密钥会替换旧密钥"
MODEL_KEY_PLACEHOLDER = "粘贴新密钥以替换"
MODEL_KEY_SAVED = "已保存"
MODEL_KEY_MISSING = "未配置"
MODEL_KEY_PENDING = "本次待保存"

#: 行标题与组标题分工：组说动作「模型列表」，行说内容「模型目录」。
MODEL_MODELS_TITLE = "模型目录"
MODEL_MODELS_DESC = ""
#: 模型行的次行（模型 ID 下面那一行）
MODEL_MODELS_FACTS = "上下文 … · 能力 …"
#: 次行的**真实模板**：`{n}` 已经是屏幕上的紧凑写法（`64k` / `1M`，见
#: `pet/token_scale.compact_tokens`），所以模板里**不再补 `k`**——补了就会出现 `1Mk`。
#: 能力项按 `facts` 逐项拼；某条事实是 `unknown` 时那一段**整段不出现**——这一页不猜能力
#: （规格 §3.1）。
MODEL_MODELS_CONTEXT = "上下文 {n}"
#: 次行各段之间的分隔符（规格 §3.1 的那个 `·`）
MODEL_MODELS_META_SEP = " · "
#: 三项契约能力的说法（支持 / 不支持）。键表在 `model_caps.CONTRACT_KEYS`，这里只给词。
MODEL_MODELS_CAP_IMAGE = ("能看图", "不能看图")
MODEL_MODELS_CAP_TOOL = ("能调工具", "不能调工具")
MODEL_MODELS_CAP_THINKING = ("能思考", "不能思考")
MODEL_MODELS_DEFAULT = "设为默认"
MODEL_MODELS_DELETE = "删除"
MODEL_MODELS_FETCH = "获取模型"
#: 请求中那三秒的按钮文案（§3.2：`获取中…` + 禁用）
MODEL_MODELS_FETCHING = "获取中…"
MODEL_MODELS_ADD = "添加模型"
#: 「添加模型」展开的那一行输入。占位说的是**去哪儿抄**（原来写的"写什么就发什么"讲的是
#: 我们怎么把它发出去，用户不需要知道）。
MODEL_MODELS_ADD_PLACEHOLDER = "模型 ID：照服务商文档原样填"
#: 在用徽标（§3.1：22px 药丸）
MODEL_MODELS_IN_USE = "在用"
#: 空态：一句灰字，不画插画、不放按钮阵（§3.1 / §6.2）
MODEL_MODELS_EMPTY = "这一家还没有模型。点「获取模型」读取，或直接「添加模型」。"
#: 在用行不给删除按钮，次行说清为什么（§3.1）
MODEL_MODELS_CANNOT_DELETE = "在用模型不能删除"

#: 行级删除的页内确认条（§3.1）。点名目标 + 不可自动恢复。
#: 2026-11-25：删掉"确认后还要点一次『保存』才生效"——确认就是写盘，没有第二个动作。
MODEL_DELETE_CONFIRM = (
    "删除模型「{model}」？它的能力设置和上限会一起删掉，不会自动恢复。"
)
MODEL_DELETE_CONFIRM_ACTION = "确认删除"
MODEL_DELETE_CANCEL_ACTION = "取消"
MODEL_DELETE_DONE = "已保存：删掉了「{model}」，不会自动恢复"
MODEL_DELETE_CANCELLED = "没有删除任何模型"
#: 页脚那条标记只说**密钥**：文档改动改完就写盘，没有"未保存"这回事。没有待写密钥时
#: 它一个字都不出现（见 `AiSettingsWindow._sync_unsaved`）。
MODEL_KEY_UNSAVED = "密钥还没保存：点「保存密钥」才会写进系统"
#: CAS 冲突之后那枚「以我的为准再存」（走 `rebase_after_conflict`，§3.3）
MODEL_SAVE_REBASE = "以我的为准再存"
#: 行内「设为默认」之后的回执：说清什么时候生效（与 `_model_switched_note` 同口径）
MODEL_DEFAULT_SET = "已保存：默认模型换成「{model}」，下一轮提问生效（这一轮不受影响）"

#: 一次写盘的回执怎么念（`AiSettingsWindow._commit_text` 一处合成）。
#: 2026-11-25 起「已保存」不是按钮的名字，而是**每一次改动**的落款。
MODEL_SAVED = "已保存"
MODEL_SAVED_NOTE = "已保存 · {note}"
MODEL_SAVED_REPLAYED = "（这次是重发的回执，没有写第二遍）"
#: 冲突时那句兜底（逐字段差异由 `SaveResult.difference_text` 先说）
MODEL_CONFLICT = "别人的修改已经生效；你的改动没被写进去"

#: 下拉上那一行字的三段素材：名字（有 `label` 用 `label`，否则认服务商）/ 没填地址 / 模型个数。
#: 「自定义」就是用户自己填地址的那一家——不叫「自定义连接」（"连接"是内部概念）。
MODEL_CONNECTION_CUSTOM = "自定义"
MODEL_CONNECTION_NO_HOST = "未填地址"
MODEL_CONNECTION_COUNT = "{n} 个模型"

#: 模型页自己的状态行句子（页面里不许出现第二个出处）
MODEL_PROBE_UNAVAILABLE = "现在测不了：没有可用的探测入口"
MODEL_PROBE_IGNORED = "已切换到其他服务商，本次探测结果将被忽略"
MODEL_KEY_FIRST_SWITCH = "先把这一家的密钥保存好再换：不然密钥会存到别家去"
MODEL_KEY_FIRST_ADD = "先把这一家的密钥保存好，再加一家"
#: 系统不让写密钥（`SecretStore.set` 回了 `False`）。说人话，不提"钥匙串"——那是实现。
MODEL_KEY_SAVE_FAILED = (
    "系统不让保存密钥，这次没有写进去；检查系统的密码保管是否可用，然后重试。")
MODEL_NEW_CONNECTION = "已保存：新加的这一家，填好密钥、获取模型就能用"
MODEL_NEW_MODEL = "已保存：「{model}」加进这一家了"
MODEL_FACTS_TITLE = "能力与窗口"
MODEL_FACTS_DESC = "手动声明或覆盖模型能力"
MODEL_WINDOW_TITLE = "上下文窗口（手动覆盖）"
MODEL_WINDOW_HINT = (
    "接口未报能力时在这里手动声明；窗口选预设或自定义，清除覆盖后恢复按接口或内置目录。"
)
#: 组合框最后那一项（自定义只在选中时把输入框摆出来）。
MODEL_WINDOW_CUSTOM = "自定义…"
#: 自动识别成功时那一行说的话（只读，用来解释"为什么这里没有输入框"）。
MODEL_WINDOW_AUTO = "窗口 {n} · 自动识别（{source}）"
#: 数值事实填坏了的那一句（`{label}` 是该字段的标签）
MODEL_FACTS_INVALID = "「{label}」要填一个正整数（比如 131072）；留空表示没说。"

#: 「顺便试一次提问」这句里含「计费」二字，是规格对收费行为的**如实告知**（§1.2 组 3）。
#: 它因此是「付费字眼」守卫的唯一豁免项——见 `BILLING_WORD_EXEMPT`。
#: 2026-11-24：行名从「验证模型推理」改成「顺便试一次提问」——"推理"是我们内部的词。
MODEL_VERIFY_TITLE = "真实请求验证"
MODEL_VERIFY_DESC = "可能计费"

MODEL_TEST_TITLE = "连接测试"
MODEL_TEST_DESC = ""
MODEL_TEST_ACTION = "测试连接"

# ---------------------------------------------------------------- 1.3 对话偏好页
EXEC_GROUP_WEB = "联网"
EXEC_GROUP_WINDOW = "窗口与任务"
EXEC_GROUP_PERSONA = "人设"

EXEC_WEB_TITLE = "联网搜索"
#: 2026-11-25：这句原写「默认开」，而出厂值在 `pet/config.py::_default_chat_data` 的
#: `web_search.enabled` 是 `False`——文案与默认值必有一句是假话。只改文案、不动默认：
#: 出厂值是产品契约（`tests/test_config_schema.py` 按字面量钉着），为迁就一句说明去改它，
#: 等于让一次措辞失误变成行为变更。
#: 2026-12-15（S2）：先说结果，再说依赖（「高级」里的 `chat_agent_tools` /「允许助手动手」；
#: `turn.capability_facts` 的 tools 开关关掉时，Harness 的子进程策略拒绝全部工具，搜索
#: 也拿不到）。真实默认值仍是关——这里只改说明，不改键与默认。
EXEC_WEB_DESC = "开启后，助手才能在对话里上网搜索；前提是「高级」里的「允许助手动手」也开着。默认关。"
#: 依赖关着（不可用）时先说条件，再给上面的效果说明（页面按条件拼在前面）。
EXEC_WEB_UNAVAILABLE = "「允许助手动手」现在关着：即使这一项开着，助手也不能上网搜索。"

EXEC_SEARCH_SOURCE_TITLE = "搜索来源"
#: B3 诚实化：`auto` 在运行时归一成 `baidu`（`ChatSettings.from_dict` 的
#: `_choice(..., WEB_SEARCH_ENGINES, "baidu")`），所以「跟着服务商走」是假话。
#: 2026-11-25：这一行回显的是**当前**引擎名（`engine` 存的就是当下在用的那一个），
#: 说「默认」等于许诺一个未必成立的状态，改成「现在」。选项里那句「自动（默认用百度）」
#: 不受影响——它说的是「自动」这一项会归一成什么，那是真的。
#: 2026-11-26：这一句是**常量**，而后面的下拉会显示用户真正在用的引擎。原话写的是
#: 「现在用百度」，用户换成 DuckDuckGo 之后同一行上「当前值」与「现在用百度」互相
#: 打脸。常量能说真话的范围只有"出厂是什么"，所以只说这一层。
#: 2026-12-15（S2）：结果在前（换来源只决定联网搜索走哪一家），默认事实在后；
#: 联网搜索关着时控件不可选，页面先显示 `EXEC_SEARCH_SOURCE_DISABLED` 的条件句。
EXEC_SEARCH_SOURCE_DESC = "决定联网搜索走哪一家引擎：一般不用改，出厂是百度。"
EXEC_SEARCH_SOURCE_DISABLED = "先打开上面的「联网搜索」，才能选搜索来源。"
EXEC_SEARCH_SOURCE_ITEMS = ("自动（默认用百度）", "百度", "DuckDuckGo", "Bing")
#: 配置里残留了被移除的三个引擎之一时，下拉用「前缀 + 运行时引擎名」合成一项回显
#: （§1.3 处置说明；如 `已配置：博查 Bocha`）。合成项**写回原值**，不覆写成默认。
EXEC_SEARCH_SOURCE_CONFIGURED = "已配置："

EXEC_CLOSE_TITLE = "关闭助手窗口后"
#: 2026-12-15（S2）：`EXEC_CLOSE_DESC` 是既有规格逐字文案（`test_assistant_settings_rows`
#: 按字面钉着），两种选择的后果已经写在前；旧执行方式下「继续跑完」不生效，由页面把
#: `EXEC_CLOSE_LEGACY_UNAVAILABLE` 拼在该说明**前面**（不可用先列条件）。
EXEC_CLOSE_DESC = (
    "停止当前任务：关窗就停，重新打开要再说一遍。"
    "继续跑完：关窗只收起窗口，这一轮跑完会通知你。"
)
EXEC_CLOSE_ITEMS = ("停止当前任务（默认）", "继续跑完当前任务")
EXEC_CLOSE_LEGACY_UNAVAILABLE = (
    "当前用的是旧执行方式：关窗只会停止当前任务，「继续跑完当前任务」不会生效。"
)
EXEC_AUTO_GOAL_TITLE = "让助手自己把目标做完"
#: 这一行同时决定**引擎的单轮预算口径**（`harness_session.with_budget_args` 按它选
#: `--turn-checkpoints` / `--resource-budget`）：一句话不能说成"只影响目标条"。
#: 2026-12-15（S2）：先写自动续作的结果（开/关各会怎样），再写单轮预算影响；预算相关的
#: 三个关键词（预算 / 检查点 / 资源预算）保留，`tests/test_assistant_turn_budget.py` 钉着。
EXEC_AUTO_GOAL_DESC = (
    "开启后，上一轮结束且目标判据还没满足时，助手会自动接着做；关掉后仍可手动点「继续」。"
    "它同时决定每轮的单轮预算口径：开启按轮内检查点接着跑（不注入单轮请求次数上限），"
    "关闭回到资源预算（含单轮请求上限）。"
)
#: 旧执行方式下这一行**锁住**（2026-12-05，审计榜第 7 条）：改前它照常可拨、拨完报
#: 「已保存」，但没有自动续作那条执行链——一个看得见、存得下、永远不会发生的承诺。
#: 文案只说事实与条件，不指向一个并不存在的开关（引擎选择在 2026-11-30 已从设置里撤掉）。
#: 2026-12-15（S2）：条件句保持在前；页面把本句拼在 `EXEC_AUTO_GOAL_DESC` **之前**
#: （旧引擎下的审计 P2-03：先前因先解释检查点预算、末尾才说不可用）。
EXEC_AUTO_GOAL_UNSUPPORTED = (
    "当前用的是旧执行方式：它不会自动接着做下一轮，也不采用这项单轮预算口径；"
    "这一项只对默认执行方式有效，所以先锁住。"
)

#: 同组只读事实一行（无控件）：开关只管当前这一轮，定时任务在另一条链上（§1.3 组 2）。
#: 2026-12-15（S2）：点名不受上一项（「关闭助手窗口后」）影响，并说明关闭窗口不等于退出
#: 应用；「开关、增删与暂停都在「定时任务」面板里」开头由 `test_assistant_settings_rows`
#: 与 `test_scheduler_panel` 钉着，措辞保持。
EXEC_SCHEDULER_DESC = (
    "开关、增删与暂停都在「定时任务」面板里；它们由桌宠调度，关不关这个窗口都照跑，"
    "也不受「关闭助手窗口后」这一项影响——关闭窗口不等于退出应用。"
)
#: 没有宿主回调时右端入口禁用，tooltip 先说条件（既有用例按「这个窗口」/「接不上」核对）。
EXEC_SCHEDULER_UNAVAILABLE = "这个窗口没有接上定时任务面板，暂时打不开。"

#: 2026-11-30（设置瘦身第一批）：「工具步骤显示几行」那一行连同
#: `EXEC_STEP_DENSITY_TITLE/_DESC/_ITEMS/_ITEM` 一起删除。折叠行数是产品固定值
#: （`ui_prefs.STEP_LINES` = 4 行），卡片直接取它，用户没有可挑的档位。
#: 2026-11-30 A5：「这一轮还在跑时按回车」那一行连同 `EXEC_BUSY_SEND_TITLE/_DESC/_ITEMS`
#: 一起删除。Enter 恒排队、`Ctrl+Enter` 恒插话是产品口径，不是让用户在设置里选的偏好
#: （用户原话「这个输入消息按回车就是排队，ctrl+回车才是插队，不需要你再来什么选项了」）。
#: 那两句话现在只有 `cards.COMPOSER_BUSY_HINT` / `COMPOSER_QUEUE_TIP` 一处出处。
#: 只读事实那一行右端的入口（P2 附项 A-①：普通用户不该被指去右键菜单找）。
EXEC_SCHEDULER_OPEN = "打开定时任务"

EXEC_PERSONA_TITLE = "助手人设"
#: 2026-12-15（S2）：结果在前（只改说话方式，不改能力），再写留空/填写的后果；
#: 「留空」「内置简版」两个关键词仍由 `test_assistant_settings` 钉着。
EXEC_PERSONA_DESC = (
    "只改它说话的方式，不改它能做什么：留空用内置简版大肥鱼助手，填写后按你写的来（过长会截断）。"
)

# ---------------------------------------------------------------- 1.4 记忆页
#: 「记住范围」那一行的说明（不占组）。原先逐字来自 §1.4 / §4.2。
#:
#: 2026-11-25：这一句里的作用域词**照抄** `memory_page.SCOPE_LABELS` 与
#: `memory_authoring.SCOPE_CHOICES`（「个人（跨项目） / 这个工作区 / 这个角色的私事 /
#: 这一次会话」）。它们同屏渲染（说明句就在「记住范围」下拉旁边），一边换词另一边没换
#: 就是两套叫法。想要「所有项目 / 当前工作区」那套更直白的词，得连同那两个模块与
#: 按词断言的用例一起搬——那是一批独立改动，不在本句里先走一步。
#: **两个既有用例按词断言的关键词一个字都没少**：「普通 AI 对话」与「角色的私事」都在，
#: 连写词「角色私事」依旧不出现（`tests/test_assistant_settings_rows.py` 把这一条钉着，
#: `tests/test_assistant_product_reset.py` 按「角色的私事」断言）。
MEMORY_SCOPE_NOTE = (
    "这里的记忆和普通 AI 对话是同一份：「个人（跨项目）」跨项目共用，「这个工作区」只在"
    "当前工作区，「这个角色的私事」只给那个角色，「这一次会话」只在这一次对话里。"
)

#: 2026-11-22（设计 §2「页名与组名不重复」）：页名是「记忆」，这一组于是写「已有记忆」。
MEMORY_GROUP_LIST = "已有记忆"
MEMORY_GROUP_ADD = "记一条"
MEMORY_GROUP_TRASH = "已删除 N 条"

MEMORY_SEARCH = "搜索记忆"
#: 行次行的样例格式（§4.1 图里的那一行；B5 按同样的字段顺序拼）。作用域那一段与上面
#: 那句说明同一套词；行上真正显示的字仍由 `memory_page.SCOPE_LABELS` 给出（那一页是
#: 另一批的活），两份要一起搬才自洽。
MEMORY_ROW_META = "个人（跨项目） · 你说过 · 3月4日 12:20"
#: 次行各段之间的分隔（§4.1 图里的那一支笔）。样例 `MEMORY_ROW_META` 用同一支笔。
MEMORY_ROW_META_SEP = " · "
#: 行尾动作的措辞。记忆的"删除"**不是永久删**：它把这一条移进回收站（行上写着
#: "保留到 …、期间可恢复"，动作随即变成「恢复」，10 秒内还能就地撤销）。所以按钮说
#: 「移入回收站」——模型页那个"删除"是真的永久删，两页共用一句话会让人以为这里也一样。
#: 措辞只有这一处：`memory_page.ACTION_LABELS` 从这里取。
MEMORY_ROW_DELETE = "移入回收站"
MEMORY_ROW_RESTORE = "恢复"
#: 没有动作的那一行右侧那两个字（原因写在悬停说明里：只读不等于不说为什么）
MEMORY_ROW_READONLY = "只读"
MEMORY_LOAD_MORE = "加载更多"

MEMORY_ADD_PLACEHOLDER = "让肥鱼记住一件事（最多 N 字）"
MEMORY_ADD_SUBMIT = "记住"
MEMORY_ADD_DETAIL = "类型与范围"
#: 2026-11-22（设计 §2）：这两个字段改用标准 `SettingsRow`（标题 + 一句说明 + 右侧控件），
#: 于是各自需要一句说明——写的是**这两个下拉各自改什么**，不是重复选项名。
MEMORY_KIND_TITLE = "类型"
MEMORY_KIND_DESC = "这条记忆归到哪一类：偏好、事实、经验或话题。"
MEMORY_SCOPE_TITLE = "记住范围"

#: 回收站行的状态词（§4.1，`MemoryRow.status_text` 原样）
MEMORY_TRASH_STATUS = "已删除（保留到 {date}，期间可恢复）"
#: 读不到时的顶行（`{原因}` 由页面填）
MEMORY_PROBLEM = "记忆这会儿读不到：{原因}"
MEMORY_RETRY = "重试"
#: 不回落旧 `memory.json` 的说明（§4.3，**只在**读不到时与上面那一行同屏）
MEMORY_FALLBACK_NOTE = (
    "（这里不读旧版 memory.json；对话框在服务不可用时会读它，所以两边可能不一致"
    "——不一致时以这一页为准。）"
)
MEMORY_EMPTY = "还没有记忆"
#: 空态第二句：去哪儿写第一条。旧文案写的是「在上方添加」，而「记一条」现在在**下面**
#: （§1.4 的三组顺序），照抄就是把用户往反方向指。
MEMORY_EMPTY_HINT = "直接对肥鱼说「记住……」，或者用下面「记一条」写进来。"
MEMORY_TURN_NOTES = "本轮记忆"
#: 「本轮记忆」折叠行上那一句摘要（审计正文进折叠区，行上只留这一句）。
MEMORY_TURN_INJECTED = "本轮注入了 {n} 条记忆"
MEMORY_TURN_ABSENT = "本轮暂无记忆使用记录"
MEMORY_TURN_UNREADABLE = "本轮记忆使用记录暂不可读取"

# ---------------------------------------------------------------- 1.5 高级页
ADVANCED_GROUP_ENGINE = "执行引擎"
ADVANCED_GROUP_TOOLS = "工具"
ADVANCED_GROUP_DIAG = "诊断与数据"

#: 2026-11-30（设置瘦身第一批）：「用内置引擎运行」那一行删掉了，`ADVANCED_ENGINE_TITLE` /
#: `ADVANCED_ENGINE_DESC` 随之删除。默认内置引擎，显式选过旧引擎的用户仍按
#: `assistant_harness_engine` 走（读取保留，只是不再有开关）。
ADVANCED_TOOLS_GATE_TITLE = "允许助手动手"
ADVANCED_TOOLS_GATE_DESC = "关掉只剩聊天：不读写文件、不跑命令、不建定时任务，也不能读网页。"

ADVANCED_WRITE_TRUST_TITLE = "写文件前问我"
ADVANCED_WRITE_TRUST_DESC = "只影响写文件。定时任务没有确认窗，所以「每次写都问」档会直接拒绝写。"

ADVANCED_MCP_TIMEOUT_TITLE = "外部工具超时"
ADVANCED_MCP_TIMEOUT_DESC = "外部工具（MCP）单次调用最多等这么久。"
#: 旧盘上已经越界的那一台，一键写回默认（读的时候只会说一句，不改用户数据）。
#: 它不是唯一的出路：在这一行键入区间内的值同样会写进去（`ToolTimingSettings._save_timeout`）。
ADVANCED_MCP_TIMEOUT_RESET = "回到默认"

ADVANCED_MANAGE_TITLE = "工具管理"
ADVANCED_MANAGE_DESC = "技能 {N} 个已启用、外部工具 {M} 台。进去逐条开关。"
ADVANCED_MANAGE_ACTION = "管理…"

ADVANCED_RECIPES_TITLE = "旧引擎配方"
ADVANCED_RECIPES_DESC = "只读：{K} 条内置配方，以及它们现在是否被禁用。"
ADVANCED_RECIPES_ACTION = "查看"

#: 诊断组（整组默认收起）的只读事实行：一行一句，不出现引擎内部名词与路径。
#:
#: **都是模板**：这些事实的取值随配置变（轮数上限可能是手改过的非默认值、审批档有三档、
#: 验证有四种读数、搜索来源有四种、两个能力各有开/关），所以句子骨架留在这里、取值由
#: 页面填（与 `ADVANCED_DIAG_EXTRA_DIRS` 的 `{N}` 同一条规矩）。选项词表也在这里——
#: 页面里一个中文字符都不许自己写。
ADVANCED_DIAG_ENGINE = "执行引擎：{label}"
ADVANCED_DIAG_ENGINE_LABELS = ("内置", "旧引擎")
ADVANCED_DIAG_APPROVAL = "审批：{label}"
#: 与 `settings.APPROVAL_CHOICES`（ask / allow / deny）同序同文，`tests/test_assistant_
#: settings_advanced.py` 有一条对账用例钉住这件事。
ADVANCED_DIAG_APPROVAL_LABELS = ("每次问我", "预先批准", "一律拒绝")
ADVANCED_DIAG_VERIFICATION = "验证：{label}"
ADVANCED_DIAG_VERIFICATION_LABELS = ("命令档", "产物档", "未设置")
ADVANCED_DIAG_ROUNDS = "工具轮数上限：{N}（内置上限 16；这一版不提供修改）"
ADVANCED_DIAG_EXTRA_DIRS = "额外可读目录：{N} 个（在下面「添加文件夹…」里加/删；只读，不改写入范围）"
ADVANCED_DIAG_SEARCH_SOURCE = "搜索来源：{label}"
ADVANCED_DIAG_CAPABILITIES = "允许写文件：{write} / 允许执行命令：{exec}"
ADVANCED_DIAG_TOGGLE_LABELS = ("开", "关")

#: 诊断组里唯一可改的一行：旧引擎写入目录（改完要重启才生效）
ADVANCED_WRITE_ROOT_TITLE = "旧引擎写入目录"
ADVANCED_WRITE_ROOT_RESTART = "改目录后要重启应用才生效。"

ADVANCED_MIGRATION_TITLE = "旧数据迁移"
ADVANCED_MIGRATION_DESC = "把旧版留在本机的助手设置搬过来；先预览，不点确认就一个字节都不写。"
ADVANCED_MIGRATION_ACTION = "打开"

# ---------------------------------------------------------------- 鱼群（全自动模式）
#: 页名。与 `settings_host.CATEGORY_TITLES[CATEGORY_FISH]`、页签文字是同一个词。
FISH_PAGE_TITLE = "鱼群"
FISH_GROUP_SCHOOL = "鱼群"
FISH_SCHOOL_TITLE = "启用鱼群"
#: 全自动模式：设置页只有一个开关；是否拆分、角色与模型都由 Harness 按任务决定，
#: 简单任务仍由主 Agent 完成。
FISH_SCHOOL_DESC = "开启后自动决定是否拆分"
FISH_SAVE_REBASE = MODEL_SAVE_REBASE
FISH_UNSAVED = "有未保存的改动"
#: 草稿的**唯一丢弃入口**（2026-11-23 草稿归属）：此前切分类会静默丢草稿且把「有未保存的
#: 改动」一起擦掉，用户失去唯一的怀疑线索。现在丢弃必须由用户自己按，且按完说清楚"没写盘"。
FISH_DISCARD = "撤销改动"
FISH_DISCARD_HINT = "丢掉这一页还没保存的改动，回到保存过的样子（一个字节都不写盘）"
FISH_DISCARDED = "已撤销改动：回到上次保存的样子，没有写盘"
FISH_CONFLICT = "别人的修改已经生效；你的改动没被写进去，还留着。"
FISH_SAVED = "已保存"

#: 职责模板 → 一个词（活动坞 / 任务树展示历史角色快照时用）。键与 `fish_catalog.BUILTIN_KINDS`
#: + `custom` 一致。
FISH_DUTY_LABELS = {
    "coordinator": "主脑",
    "executor": "力工",
    "planner": "策划",
    "reviewer": "审核",
    "custom": "自定义",
}

# ---------------------------------------------------------------- 守卫用
#: 「付费字眼」守卫（`按次` / `计费` / `需 API Key`）的唯一豁免：规格 §1.2 组 3 那句
#: 对收费行为的如实告知是逐字文案，不能为了过 lint 改写。守卫同时断言本元组恒等于
#: 这一项——豁免不会悄悄变长。
BILLING_WORD_EXEMPT = (MODEL_VERIFY_DESC,)

#: 全部上屏文案的扁平表（元组常量展开）。顺序 = 四页的出现顺序，便于人工对照规格。
ALL_COPY = (
    # 页名 / 导航
    PAGE_MODELS,
    PAGE_EXEC,
    PAGE_MEMORY,
    PAGE_ADVANCED,
    ADVANCED_SUBPAGE_TOOLS,
    ADVANCED_BACK,
    SAVE,
    MODEL_KEY_SAVE,
    # 模型页
    MODEL_GROUP_CONNECTION,
    MODEL_GROUP_MODELS,
    MODEL_GROUP_KEYS,
    MODEL_CONNECTION_TITLE,
    MODEL_CONNECTION_DESC,
    MODEL_CONNECTION_ACTION,
    MODEL_PROVIDER_TITLE,
    MODEL_PROVIDER_DESC,
    *MODEL_PROVIDER_ITEMS,
    MODEL_BASE_URL_TITLE,
    MODEL_BASE_URL_DESC,
    MODEL_PROTOCOL_TITLE,
    MODEL_PROTOCOL_DESC,
    *MODEL_PROTOCOL_ITEMS,
    MODEL_AUTH_TITLE,
    MODEL_AUTH_DESC,
    *MODEL_AUTH_ITEMS,
    MODEL_KEY_TITLE,
    MODEL_KEY_DESC,
    MODEL_KEY_PLACEHOLDER,
    MODEL_KEY_SAVED,
    MODEL_KEY_MISSING,
    MODEL_KEY_PENDING,
    MODEL_MODELS_TITLE,
    MODEL_MODELS_DESC,
    MODEL_MODELS_FACTS,
    MODEL_MODELS_CONTEXT,
    MODEL_MODELS_META_SEP,
    *MODEL_MODELS_CAP_IMAGE,
    *MODEL_MODELS_CAP_TOOL,
    *MODEL_MODELS_CAP_THINKING,
    MODEL_MODELS_DEFAULT,
    MODEL_MODELS_DELETE,
    MODEL_MODELS_FETCH,
    MODEL_MODELS_FETCHING,
    MODEL_MODELS_ADD,
    MODEL_MODELS_ADD_PLACEHOLDER,
    MODEL_MODELS_IN_USE,
    MODEL_MODELS_EMPTY,
    MODEL_MODELS_CANNOT_DELETE,
    MODEL_DELETE_CONFIRM,
    MODEL_DELETE_CONFIRM_ACTION,
    MODEL_DELETE_CANCEL_ACTION,
    MODEL_DELETE_DONE,
    MODEL_DELETE_CANCELLED,
    MODEL_KEY_UNSAVED,
    MODEL_SAVE_REBASE,
    MODEL_DEFAULT_SET,
    MODEL_SAVED,
    MODEL_SAVED_NOTE,
    MODEL_SAVED_REPLAYED,
    MODEL_CONFLICT,
    MODEL_CONNECTION_CUSTOM,
    MODEL_CONNECTION_NO_HOST,
    MODEL_CONNECTION_COUNT,
    MODEL_PROBE_UNAVAILABLE,
    MODEL_PROBE_IGNORED,
    MODEL_KEY_FIRST_SWITCH,
    MODEL_KEY_FIRST_ADD,
    MODEL_KEY_SAVE_FAILED,
    MODEL_NEW_CONNECTION,
    MODEL_NEW_MODEL,
    MODEL_FACTS_TITLE,
    MODEL_FACTS_DESC,
    MODEL_WINDOW_TITLE,
    MODEL_WINDOW_HINT,
    MODEL_WINDOW_CUSTOM,
    MODEL_WINDOW_AUTO,
    MODEL_FACTS_INVALID,
    MODEL_VERIFY_TITLE,
    MODEL_VERIFY_DESC,
    MODEL_TEST_TITLE,
    MODEL_TEST_DESC,
    MODEL_TEST_ACTION,
    # 对话偏好页
    EXEC_GROUP_WEB,
    EXEC_GROUP_WINDOW,
    EXEC_GROUP_PERSONA,
    EXEC_WEB_TITLE,
    EXEC_WEB_DESC,
    EXEC_WEB_UNAVAILABLE,
    EXEC_SEARCH_SOURCE_TITLE,
    EXEC_SEARCH_SOURCE_DESC,
    EXEC_SEARCH_SOURCE_DISABLED,
    *EXEC_SEARCH_SOURCE_ITEMS,
    EXEC_SEARCH_SOURCE_CONFIGURED,
    EXEC_CLOSE_TITLE,
    EXEC_CLOSE_DESC,
    EXEC_CLOSE_LEGACY_UNAVAILABLE,
    EXEC_AUTO_GOAL_TITLE,
    EXEC_AUTO_GOAL_DESC,
    EXEC_AUTO_GOAL_UNSUPPORTED,
    *EXEC_CLOSE_ITEMS,
    EXEC_SCHEDULER_DESC,
    EXEC_SCHEDULER_UNAVAILABLE,
    EXEC_SCHEDULER_OPEN,
    EXEC_PERSONA_TITLE,
    EXEC_PERSONA_DESC,
    # 记忆页
    MEMORY_SCOPE_NOTE,
    MEMORY_GROUP_LIST,
    MEMORY_GROUP_ADD,
    MEMORY_GROUP_TRASH,
    MEMORY_SEARCH,
    MEMORY_ROW_META,
    MEMORY_ROW_META_SEP,
    MEMORY_ROW_DELETE,
    MEMORY_ROW_RESTORE,
    MEMORY_ROW_READONLY,
    MEMORY_LOAD_MORE,
    MEMORY_ADD_PLACEHOLDER,
    MEMORY_ADD_SUBMIT,
    MEMORY_ADD_DETAIL,
    MEMORY_KIND_TITLE,
    MEMORY_KIND_DESC,
    MEMORY_SCOPE_TITLE,
    MEMORY_TRASH_STATUS,
    MEMORY_PROBLEM,
    MEMORY_RETRY,
    MEMORY_FALLBACK_NOTE,
    MEMORY_EMPTY,
    MEMORY_EMPTY_HINT,
    MEMORY_TURN_NOTES,
    MEMORY_TURN_INJECTED,
    MEMORY_TURN_ABSENT,
    MEMORY_TURN_UNREADABLE,
    # 高级页
    ADVANCED_GROUP_ENGINE,
    ADVANCED_GROUP_TOOLS,
    ADVANCED_GROUP_DIAG,
    ADVANCED_TOOLS_GATE_TITLE,
    ADVANCED_TOOLS_GATE_DESC,
    ADVANCED_WRITE_TRUST_TITLE,
    ADVANCED_WRITE_TRUST_DESC,
    ADVANCED_MCP_TIMEOUT_TITLE,
    ADVANCED_MCP_TIMEOUT_DESC,
    ADVANCED_MCP_TIMEOUT_RESET,
    ADVANCED_MANAGE_TITLE,
    ADVANCED_MANAGE_DESC,
    ADVANCED_MANAGE_ACTION,
    ADVANCED_RECIPES_TITLE,
    ADVANCED_RECIPES_DESC,
    ADVANCED_RECIPES_ACTION,
    ADVANCED_DIAG_ENGINE,
    *ADVANCED_DIAG_ENGINE_LABELS,
    ADVANCED_DIAG_APPROVAL,
    *ADVANCED_DIAG_APPROVAL_LABELS,
    ADVANCED_DIAG_VERIFICATION,
    *ADVANCED_DIAG_VERIFICATION_LABELS,
    ADVANCED_DIAG_ROUNDS,
    ADVANCED_DIAG_EXTRA_DIRS,
    ADVANCED_DIAG_SEARCH_SOURCE,
    ADVANCED_DIAG_CAPABILITIES,
    *ADVANCED_DIAG_TOGGLE_LABELS,
    ADVANCED_WRITE_ROOT_TITLE,
    ADVANCED_WRITE_ROOT_RESTART,
    ADVANCED_MIGRATION_TITLE,
    ADVANCED_MIGRATION_DESC,
    ADVANCED_MIGRATION_ACTION,
    # 鱼群页
    FISH_PAGE_TITLE,
    FISH_GROUP_SCHOOL,
    FISH_SCHOOL_TITLE,
    FISH_SCHOOL_DESC,
    FISH_SAVE_REBASE,
    FISH_UNSAVED,
    FISH_CONFLICT,
    FISH_SAVED,
    *FISH_DUTY_LABELS.values(),
    FISH_DISCARD,
    FISH_DISCARD_HINT,
    FISH_DISCARDED,
)
