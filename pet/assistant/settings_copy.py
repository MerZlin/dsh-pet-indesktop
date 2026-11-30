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

#: 设置页下拉的标签要跟档位**按键**成对，所以这里读 `ui_prefs` 的档位常量（它只依赖
#: 标准库，导入成本可以忽略）。这是本模块唯一的 import：其余都是纯字面量。
from . import ui_prefs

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
#: 2026-11-22（设计 §2「页名与组名不重复」）：页头写「模型」时这一组不再也叫「模型」——
#: 一页里同一个词既是页名又是组名，读者分不清"这一组是全部模型"还是"这个页签"。
MODEL_GROUP_MODELS = "模型列表"
#: 第三组装的是这一家的密钥与两次测试（B7 之前它叫「密钥与验证」，而"验证"既不是用户
#: 的词、也没说清里面那两行是干什么的）。
MODEL_GROUP_KEYS = "密钥与测试"

#: 2026-11-24：行标题从「当前使用」改成一句问句——用户要回答的就是"现在用哪一家"。
#: 说明只写"换一家会怎样"，并把改地址的入口指出来（细节那一组默认收起，不指就等于藏）。
MODEL_CONNECTION_TITLE = "现在用哪一家"
MODEL_CONNECTION_DESC = "换一家，下面的模型和密钥就跟着换。"
MODEL_CONNECTION_ACTION = "添加服务商"

#: 预设行的标题说**这一行干什么**，不与上一行撞词：上一行问"用哪一家连接"，
#: 这一行只是拿一家常见服务商去填地址与接口格式。两行都叫「服务商」时用户分不清
#: 哪个是"现在生效的"、哪个是"填地址的模板"（2026-11-24 渲染实图复看后改的口径）。
MODEL_PROVIDER_TITLE = "用预设填地址"
MODEL_PROVIDER_DESC = "挑一家常用服务商，地址和接口格式自动填好。"
MODEL_PROVIDER_ITEMS = ("DeepSeek", "OpenAI", "Anthropic", "Gemini", "自定义")

MODEL_BASE_URL_TITLE = "接口地址"
MODEL_BASE_URL_DESC = "照抄服务商给你的那串地址（通常以 /v1 结尾）。"

#: 「协议」不是用户的词（用户心里只有"这一家用哪种格式的接口"）。这一行只在自己填地址
#: 时才出现，所以说明只剩一句"一般不用管"——原来那句"选预设时会自动填好"解释的是机制。
MODEL_PROTOCOL_TITLE = "接口格式"
MODEL_PROTOCOL_DESC = "一般不用管；选「自定义」时才需要挑一个。"
MODEL_PROTOCOL_ITEMS = ("OpenAI 兼容", "Anthropic", "Gemini", "OpenAI Responses")

#: 「认证方式」（2026-11-27）：本机上的引擎靠"只在这台机器上监听"鉴权，给它发一个凭据头
#: 只有两种结局——端点不看（噪音），或者**别的**正监听的东西收下（凭据外泄）。所以"这条
#: 连接怎么证明自己"是用户的一句话，不是按主机名猜的行（`contracts/config.md` §6）：
#: 缺省 `bearer`（旧连接一字不变），显式「不认证」才换。
MODEL_AUTH_TITLE = "认证方式"
#: 说明只讲用户能做的那件事与它的边界：其余三种接口格式各有自己的凭据头，本版没有给它们
#: 这个开关——服务端保存时就拒（`unsupported`），所以这一句必须写在用户点之前。
MODEL_AUTH_DESC = ("本机引擎一般不验密钥。选「不认证」，这条连接的模型列表与每一轮请求都不发"
                   "凭据头；只有「OpenAI 兼容」认这一档。")
MODEL_AUTH_ITEMS = ("带密钥", "不认证")

MODEL_KEY_TITLE = "这一家的密钥"
MODEL_KEY_DESC = "不会显示出来；留空表示不改动已保存的那把。"

#: 行标题。规格 §1.2 的表格里写的是「模型」，而 §7.3 对"组名与行名撞字"给的裁决是
#: **优先改产品**（「"模型"不该既是组名又是行名，这正是"使用逻辑很怪"的一种」）。
#: 2026-11-24：行名从「这个连接的模型」改成「这一家的模型」——"连接"是内部概念。
MODEL_MODELS_TITLE = "这一家的模型"
MODEL_MODELS_DESC = "标着「在用」的那个，就是顶栏模型按钮显示的那个；点「获取模型」能读一份最新的。"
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
MODEL_MODELS_EMPTY = "这一家还没有模型。点「获取模型」读一次，或者自己填一个。"
#: 在用行不给删除按钮，次行说清为什么（§3.1）
MODEL_MODELS_CANNOT_DELETE = "在用模型不能删除：先把默认模型换到别的模型。"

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
#: 从鱼群页那一枚「下一步」跳进来时的三句落点话（2026-11-23）。它们说的是"你到地方了"，
#: 不是"请你自己去找"：服务商已经选好、焦点已经落在要补的那一格。
#: 2026-11-24：`{connection}` 由页面填**这一家的显示名**（下拉上那一行字），
#: 不再填内部的 connectionId——用户不认识 `conn:…`。
MODEL_JUMP_KEY = "已打开「{connection}」：密钥填在这一格，填完点『保存密钥』"
MODEL_JUMP_WINDOW = "已打开「{model}」的上下文窗口：填一次，之后不再问"
MODEL_JUMP_MISSING = "「{connection}」这家已经不在了：先在上面加回来"

MODEL_FACTS_TITLE = "能力与窗口"
#: 说明只写"什么时候要动这里"：原来那句（"这些由接口回报或内置目录给出"）讲的是我们的
#: 自动链怎么工作，用户不需要知道。
MODEL_FACTS_DESC = "一般不用管：模型自己说不上能装多少字时，才在这里补一次。"
#: 那一行数值（**只有自动链失败时**才出现）的标签与解释。
MODEL_WINDOW_TITLE = "上下文窗口（手动覆盖）"
MODEL_WINDOW_HINT = (
    "这个模型能装多少字没人报过：选一档预设，或选「自定义」填准确值；填一次就好，"
    "之后不再问。"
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
MODEL_VERIFY_TITLE = "顺便试一次提问"
MODEL_VERIFY_DESC = "会真的发一次很小的提问，可能计费；只影响这一次测试。"

#: 「能不能用」= 用户真正想问的那件事（"这个地址这把密钥到底通不通"），不叫「测试连接」。
MODEL_TEST_TITLE = "能不能用"
MODEL_TEST_DESC = "发一次很小的请求，看这一家的地址和密钥对不对。"
MODEL_TEST_ACTION = "测一下"

# ---------------------------------------------------------------- 1.3 对话偏好页
EXEC_GROUP_WEB = "联网"
EXEC_GROUP_WINDOW = "窗口与任务"
EXEC_GROUP_PERSONA = "人设"

EXEC_WEB_TITLE = "联网搜索"
#: 2026-11-25：这句原写「默认开」，而出厂值在 `pet/config.py::_default_chat_data` 的
#: `web_search.enabled` 是 `False`——文案与默认值必有一句是假话。只改文案、不动默认：
#: 出厂值是产品契约（`tests/test_config_schema.py` 按字面量钉着），为迁就一句说明去改它，
#: 等于让一次措辞失误变成行为变更。
EXEC_WEB_DESC = "开着它，助手才会去网上搜。默认关。"

EXEC_SEARCH_SOURCE_TITLE = "搜索来源"
#: B3 诚实化：`auto` 在运行时归一成 `baidu`（`ChatSettings.from_dict` 的
#: `_choice(..., WEB_SEARCH_ENGINES, "baidu")`），所以「跟着服务商走」是假话。
#: 2026-11-25：这一行回显的是**当前**引擎名（`engine` 存的就是当下在用的那一个），
#: 说「默认」等于许诺一个未必成立的状态，改成「现在」。选项里那句「自动（默认用百度）」
#: 不受影响——它说的是「自动」这一项会归一成什么，那是真的。
#: 2026-11-26：这一句是**常量**，而后面的下拉会显示用户真正在用的引擎。原话写的是
#: 「现在用百度」，用户换成 DuckDuckGo 之后同一行上「当前值」与「现在用百度」互相
#: 打脸。常量能说真话的范围只有"出厂是什么"，所以只说这一层。
EXEC_SEARCH_SOURCE_DESC = "一般不用改：出厂是百度。"
EXEC_SEARCH_SOURCE_ITEMS = ("自动（默认用百度）", "百度", "DuckDuckGo", "Bing")
#: 配置里残留了被移除的三个引擎之一时，下拉用「前缀 + 运行时引擎名」合成一项回显
#: （§1.3 处置说明；如 `已配置：博查 Bocha`）。合成项**写回原值**，不覆写成默认。
EXEC_SEARCH_SOURCE_CONFIGURED = "已配置："

EXEC_CLOSE_TITLE = "关闭助手窗口后"
EXEC_CLOSE_DESC = (
    "停止当前任务：关窗就停，重新打开要再说一遍。"
    "继续跑完：关窗只收起窗口，这一轮跑完会通知你。"
)
EXEC_CLOSE_ITEMS = ("停止当前任务（默认）", "继续跑完当前任务")

#: 同组只读事实一行（无控件）：开关只管当前这一轮，定时任务在另一条链上（§1.3 组 2）。
EXEC_SCHEDULER_DESC = (
    "开关、增删与暂停都在「定时任务」面板里；关不关这个窗口都照跑，也不受上一行影响。"
)

#: 工具步骤折叠时一次显示几行（`ui_prefs.STEP_DENSITY_*`）。档位 → 标签**按键成对**写
#: （字典），不靠两个平行元组的位置对齐：位置对齐只在长度上受保护（`zip(strict=True)`），
#: 谁重排了 `ui_prefs.STEP_DENSITY_MODES` 就会让「紧凑」戴到别的档位上——取值是对的，
#: 用户看到的字是错的。行数不在文案里写第二份：下拉项由 `EXEC_STEP_DENSITY_ITEM` 拿档位表
#: 拼出来，所以"紧凑 4 行"里那个数字只有 `ui_prefs.STEP_DENSITY_LINES` 一处字面量。
EXEC_STEP_DENSITY_TITLE = "工具步骤显示几行"
EXEC_STEP_DENSITY_DESC = (
    "折叠时一次显示几行工具步骤：越紧凑越省地方，宽松能一次看全。超出的只留最近的几步。"
)
EXEC_STEP_DENSITY_ITEMS = {
    ui_prefs.DENSITY_COMPACT: "紧凑",
    ui_prefs.DENSITY_STANDARD: "标准",
    ui_prefs.DENSITY_ROOMY: "宽松",
}
EXEC_STEP_DENSITY_ITEM = "{}（{} 行）"

#: 回合进行中按回车的那一档（`ui_prefs.BUSY_SEND_*`）。出厂是排队——它也是 `turn_queue`
#: 那份用户口径（「我倾向 kimicode+workbuddy 这种」），所以默认项照 `EXEC_CLOSE_ITEMS`
#: 的写法把「（默认）」写在标签上。说明里那句"另一档按 Ctrl+Enter"是快捷键的真实口径：
#: Enter 与 Ctrl+Enter 永远互为另一档（`queue_strip.install_flip_send_shortcut`）。
EXEC_BUSY_SEND_TITLE = "这一轮还在跑时按回车"
EXEC_BUSY_SEND_DESC = (
    "排队：这一轮结束后自动发出。立即插话：这一句马上进正在跑的这一轮，会改变它正在做的事。"
    "另一档永远按 Ctrl+Enter。"
)
EXEC_BUSY_SEND_ITEMS = {
    ui_prefs.BUSY_QUEUE: "排队（默认）",
    ui_prefs.BUSY_STEER: "立即插话",
}
#: 那一行右端的入口（P2 附项 A-①：普通用户不该被指去右键菜单找）。
EXEC_SCHEDULER_OPEN = "打开定时任务"

EXEC_PERSONA_TITLE = "助手人设"
EXEC_PERSONA_DESC = "留空 = 内置简版大肥鱼助手。只改它说话的方式，不改它能做什么。"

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
MEMORY_TURN_ABSENT = "本轮记忆使用暂无可核验记录"
MEMORY_TURN_UNREADABLE = "本轮记忆使用记录暂不可读取"

# ---------------------------------------------------------------- 1.5 高级页
ADVANCED_GROUP_ENGINE = "执行引擎"
ADVANCED_GROUP_TOOLS = "工具"
ADVANCED_GROUP_DIAG = "诊断与数据"

ADVANCED_ENGINE_TITLE = "用内置引擎运行"
ADVANCED_ENGINE_DESC = "开着用内置执行引擎；关掉回到旧引擎。改完要重启应用才生效。"

ADVANCED_TOOLS_GATE_TITLE = "允许助手动手"
ADVANCED_TOOLS_GATE_DESC = "关掉只剩聊天：不读写文件、不跑命令、不建定时任务，也不能读网页。"

ADVANCED_WRITE_TRUST_TITLE = "写文件前问我"
ADVANCED_WRITE_TRUST_DESC = "只影响写文件。定时任务没有确认窗，所以「每次写都问」档会直接拒绝写。"

ADVANCED_TURN_TIMEOUT_TITLE = "单回合最长"
ADVANCED_TURN_TIMEOUT_DESC = "一次提问最多等这么久；到点就按「没等到」结束这一轮。"
#: 规格写「下拉 10 / 30 / 60 分钟」，单位归标签（键值仍是分钟数，B3 接）
ADVANCED_TURN_TIMEOUT_ITEMS = ("10 分钟", "30 分钟", "60 分钟")

ADVANCED_MCP_TIMEOUT_TITLE = "外部工具超时"
ADVANCED_MCP_TIMEOUT_DESC = "外部工具（MCP）单次调用最多等这么久。"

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
ADVANCED_DIAG_VERIFICATION_LABELS = ("命令档", "产物档", "没有声明判据")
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

# ---------------------------------------------------------------- 鱼群（F1 Task 3）
#: 页名。与 `settings_host.CATEGORY_TITLES[CATEGORY_FISH]`、页签文字是同一个词。
FISH_PAGE_TITLE = "鱼群"
FISH_GROUP_SCHOOL = "鱼群"
FISH_GROUP_ROLES = "角色"
FISH_SCHOOL_TITLE = "启用鱼群"
#: 开关旁边那一句说的是这一版**真的**有的能力：批量派发与排队（F3）。旧文（"分派能力在
#: 下一阶段接入，现在只会保存这份配置"）已经过期——它把已经上线的能力说成不存在。
FISH_SCHOOL_DESC = (
    "关着照旧一个人干活。开启后主脑可以按下面的角色派活：一次能派好几个，"
    "并行名额满了就按派单顺序排队；不需要分步的简单任务它自己做完。"
)
#: 并行子任务上限（`harness.execution.taskChildren`，0–4；这一页只给 1–4，
#: 已经存过 0 的文档照实显示成一个只读的"不给子任务"，不替用户改回 1）。
FISH_CHILDREN_TITLE = "并行子任务上限"
FISH_CHILDREN_DESC = "一次最多同时跑几个子任务（1–4）。排不下的按派单顺序排队，不会丢。"
#: 文档里没有这一项时选它：保存时**不写**这个键（服务端据此用它自己的启动值）。
FISH_CHILDREN_DEFAULT = "跟随默认（没设）"
#: 文档里存着 0（"不要子任务"）时才有这一项——真实值原样显示。
FISH_CHILDREN_OFF = "不给子任务（0）"
FISH_MODEL_PLACEHOLDER = "未选模型"
FISH_ROLE_NAME_TITLE = "名字"
FISH_ROLE_NAME_DESC = "列表里显示的名字。"
FISH_ROLE_INSTRUCTIONS_TITLE = "角色说明"
FISH_ROLE_INSTRUCTIONS_DESC = "写给这个角色的一句话约定，会随角色一起保存。"
#: 披露区里那一行能力事实的标题（P2 #7：能力事实从**默认行**搬进既有披露区，
#: 事实本身一个字都没少、也没把"未知"改写成 0/不支持）。
FISH_ROLE_FACTS_TITLE = "能力与窗口"
FISH_ROLE_PRICE_TITLE = "价格"
FISH_ROLE_EVALUATION_TITLE = "实测"
FISH_ROLE_DETAIL = "说明、价格与实测"
FISH_ADD_TITLE = "自定义角色"
FISH_ADD_DESC = "自己加一个角色：起个名字，选一个职责模板。"
FISH_ADD_ACTION = "添加角色"
FISH_CUSTOM_NAME = "自定义角色 {n}"
FISH_SAVE_REBASE = MODEL_SAVE_REBASE
FISH_UNSAVED = "有未保存的改动"
#: 草稿的**唯一丢弃入口**（2026-11-23 草稿归属）：此前切分类会静默丢草稿且把「有未保存的
#: 改动」一起擦掉，用户失去唯一的怀疑线索。现在丢弃必须由用户自己按，且按完说清楚"没写盘"。
FISH_DISCARD = "撤销改动"
FISH_DISCARD_HINT = "丢掉这一页还没保存的改动，回到保存过的样子（一个字节都不写盘）"
FISH_DISCARDED = "已撤销改动：回到上次保存的样子，没有写盘"
FISH_CONFLICT = "别人的修改已经生效；你的改动没被写进去，还留着。"
FISH_SAVED = "已保存"
FISH_READ_FAILED = "读不到鱼群配置：{error}"
#: 行状态 → 一个词（行说明的第二格）。键与 `fish_catalog.STATE_*` 一致：**短**，因为
#: 它住在每行那一句里，长句留给披露区（设计 §4.2 的细则在那里）。
FISH_STATE_LABELS = {
    "ready": "可用",
    "disabled": "已停用",
    "unconfigured": "还没有选模型",
    "missing_model": "模型不在目录里",
    "unknown": "未知",
    # F2 Task 3 复审：目录 ready 但**没有可用的密钥**——与上面几档是同一格状态词的扩展，
    # 因为"能不能用"是目录与凭据两件事的乘积（`fish_catalog.merged_state`）。
    "missing_key": "缺密钥",
    "key_unknown": "密钥未知",
    # Harness 的 provider 工厂要求上下文窗口与最大输出**成对**声明；缺一项就派不出去。
    "missing_limits": "没声明上下文/输出",
}

#: 「缺密钥」那一句：明说去哪儿补，且只点名**连接的身份**（显示名），
#: 不是凭据条目、更不是值。
FISH_CREDENTIAL_HINT = "去「模型」页给「{connection}」补上密钥，这个角色才能用。"
#: 读不到凭据状态时那一句：既不说可用，也不给"去补密钥"这种行动指令（我们还不知道缺不缺）。
FISH_CREDENTIAL_UNKNOWN = "密钥状态没读出来，暂时无法确认这个角色能不能用。"
#: 「下一步」那枚动作的文案与悬停句（2026-11-23）：句子仍然点名去哪儿、做什么，但**手上
#: 多一个能按的东西**——产品知道是哪条连接、哪个模型、缺哪一项，就不该让用户自己走三屏。
FISH_FIX_KEY = "去补密钥"
FISH_FIX_LIMITS = "补上下文"
FISH_FIX_KEY_HINT = "打开「模型」页的「{connection}」，把密钥填在那一格"
FISH_FIX_LIMITS_HINT = "打开「模型」页里「{model}」的能力与窗口，补一次上下文窗口"
#: 模型没成对声明窗口/输出时那一句（`{model}` 是模型 id）：去哪儿补、补哪两项。
#: 2026-11-23（AUTO-MODEL Task B）：模型页不再有「最大输出」输入，所以这句话只说窗口；
#: **也不承诺"最大输出会自动决定"**——那条派生在 Task A，这一版还没接上。能自动识别的
#: 模型（接口回报 / 内置目录）本来就会连输出上限一起填好，这句话对它们也是真的。
FISH_LIMITS_HINT = ("去「模型」页给「{model}」补一次上下文窗口"
                    "（能自动识别的模型会连输出上限一起填好）。")

#: 职责模板 → 一个词（行说明的第一格）。键与 `fish_catalog.BUILTIN_KINDS` + `custom` 一致。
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
    MODEL_JUMP_KEY,
    MODEL_JUMP_WINDOW,
    MODEL_JUMP_MISSING,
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
    EXEC_SEARCH_SOURCE_TITLE,
    EXEC_SEARCH_SOURCE_DESC,
    *EXEC_SEARCH_SOURCE_ITEMS,
    EXEC_SEARCH_SOURCE_CONFIGURED,
    EXEC_CLOSE_TITLE,
    EXEC_CLOSE_DESC,
    *EXEC_CLOSE_ITEMS,
    EXEC_SCHEDULER_DESC,
    EXEC_SCHEDULER_OPEN,
    EXEC_STEP_DENSITY_TITLE,
    EXEC_STEP_DENSITY_DESC,
    *EXEC_STEP_DENSITY_ITEMS.values(),
    EXEC_STEP_DENSITY_ITEM,
    EXEC_BUSY_SEND_TITLE,
    EXEC_BUSY_SEND_DESC,
    *EXEC_BUSY_SEND_ITEMS.values(),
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
    ADVANCED_ENGINE_TITLE,
    ADVANCED_ENGINE_DESC,
    ADVANCED_TOOLS_GATE_TITLE,
    ADVANCED_TOOLS_GATE_DESC,
    ADVANCED_WRITE_TRUST_TITLE,
    ADVANCED_WRITE_TRUST_DESC,
    ADVANCED_TURN_TIMEOUT_TITLE,
    ADVANCED_TURN_TIMEOUT_DESC,
    *ADVANCED_TURN_TIMEOUT_ITEMS,
    ADVANCED_MCP_TIMEOUT_TITLE,
    ADVANCED_MCP_TIMEOUT_DESC,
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
    FISH_GROUP_ROLES,
    FISH_SCHOOL_TITLE,
    FISH_SCHOOL_DESC,
    FISH_CHILDREN_TITLE,
    FISH_CHILDREN_DESC,
    FISH_CHILDREN_DEFAULT,
    FISH_CHILDREN_OFF,
    FISH_MODEL_PLACEHOLDER,
    FISH_ROLE_NAME_TITLE,
    FISH_ROLE_NAME_DESC,
    FISH_ROLE_INSTRUCTIONS_TITLE,
    FISH_ROLE_INSTRUCTIONS_DESC,
    FISH_ROLE_FACTS_TITLE,
    FISH_ROLE_PRICE_TITLE,
    FISH_ROLE_EVALUATION_TITLE,
    FISH_ROLE_DETAIL,
    FISH_ADD_TITLE,
    FISH_ADD_DESC,
    FISH_ADD_ACTION,
    FISH_CUSTOM_NAME,
    FISH_SAVE_REBASE,
    FISH_UNSAVED,
    FISH_CONFLICT,
    FISH_SAVED,
    FISH_READ_FAILED,
    FISH_CREDENTIAL_HINT,
    FISH_CREDENTIAL_UNKNOWN,
    FISH_FIX_KEY,
    FISH_FIX_LIMITS,
    FISH_FIX_KEY_HINT,
    FISH_FIX_LIMITS_HINT,
    FISH_LIMITS_HINT,
    *FISH_DUTY_LABELS.values(),
    *FISH_STATE_LABELS.values(),
    FISH_DISCARD,
    FISH_DISCARD_HINT,
    FISH_DISCARDED,
)
