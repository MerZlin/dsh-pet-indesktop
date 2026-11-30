# PR 报告：API Key 归一 + 带错误码的可见失败（issue #375）

> **基线**：`f999d77a`（`revert(assistant): 撤掉卡底三行交付语`，本地 main 领先 origin/main 296）
> **分支**：工作树 `D:/dsh-pet-wt-45b-key`（未提交，按纪律不留 commit）　**日期**：2026-10-25
> **范围**：3 个实现文件 + 1 个新测试文件（实现 95 增 / 6 删，测试 +319）
> **关联**：issue #375（[BUG] v4.3.4 Windows：Key 末尾带换行时 Authorization 头非法）

## 一、核心特性

`Authorization: Bearer <key>` 里的 key 现在只有**一个归一点**：构造请求头时去掉首尾空白与
换行；真的含控制字符时给用户**带错误码的失败说明**，而不是让 urllib 在请求发出前抛
`ValueError`（异常逃进后台线程 → "测试连接"永远停在"测试中…"）。

现场复现（未修复时，直接构造头并交给 urllib，`http.client.putheader` 收到的值）：

```
headers = [b'Bearer sk-hygiene-0123456789\r\n']
ValueError: Invalid header value b'Bearer sk-hygiene-0123456789\r\n'
```

| # | 能力 | 说明 |
|---|---|---|
| 1 | 单一归一 | `providers.normalize_api_key` 去掉首尾空白/换行；配置手写、设置页粘贴、钥匙串迁移、环境变量四个来源都经 `apply_authorization` 这一处进头 |
| 2 | 带码报错 | 含 C0 控制字符 / DEL → `ApiKeyFormatError`（`ProviderError` 子类），`code = API_KEY_CONTROL_CHAR`，文本只带**第几个字符 + 码点**，不带 key |
| 3 | 测试连接不卡死 | `test_connection` 把本地校验失败变成 `(False, "…错误码…")`；两处设置页 worker 再加一层兜底，任何意外异常都落成可见失败结果 |
| 4 | 不泄漏 | 异常文本、UI 提示、日志里没有 key 明文；日志只有长度（`长度 27 → 25`） |

**红线 / 不变量**：
- 归一**只做一次**（`normalize_api_key`）；调用方不各自 `strip()`，不做第二套口径。
- 空 key（含只有空白）语义不变：省略 `Authorization` 头，交给服务端 401。
- 干净 key 逐字节原样进头（不改大小写、不去内部空格）。
- `test_connection` 对调用方**永不抛异常**（返回 `(ok, message)` 是其既有契约）。

## 二、修改文件说明

`git diff --numstat`（真实输出）：

```
9	1	pet/chat/ai_settings_page.py
78	4	pet/chat/providers.py
8	1	pet/chat/settings_dialog.py
```

新增未跟踪文件：`tests/test_chat_api_key_hygiene.py`（319 行）。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/providers.py` | +78 / −4 | 新增 `API_KEY_CODE_CONTROL_CHAR` / `ApiKeyFormatError` / `normalize_api_key` / `authorization_value` / `apply_authorization`（放在 `ProviderError` 之后、`build_browser_headers` 的使用面上游）；`test_connection` 的 `if config.api_key: headers['Authorization'] = f'Bearer {config.api_key}'` → `apply_authorization(headers, config.api_key)`，并加 `except ApiKeyFormatError: return False, str(exc)`；`OpenAICompatibleProvider._open` 同一行同款替换（此处不捕获——`ApiKeyFormatError` 是 `ProviderError`，对话 worker 的失败出口 `ChatService._Worker.run` 已把 `str(exc)` 发成失败气泡） |
| `pet/chat/ai_settings_page.py` | +9 / −1 | `_run_test_worker` 包 `try/except`：意外异常 → `(False, '测试连接失败：' + safe_error_text(exc))`。原实现异常直接打死后台线程，`test_done` 永不发射 → 按钮永久"测试中…"（就是 issue 描述的现象）。错误文本过 `agent_progress.safe_error_text`（既有凭据闸），key 不上屏 |
| `pet/chat/settings_dialog.py` | +8 / −1 | 经典 AI 设置对话框的 `_run_test_worker` 同款兜底（两个入口行为必须一致，否则经典窗口仍然卡死） |

`providers.py` 的两处 `import`/名字变化：`import json → import json, logging`（debug 日志用）；
新增模块级 `log = logging.getLogger(__name__)`；`_ILLEGAL_HEADER_RE` 用已有的 `_re` 编译。

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_chat_api_key_hygiene.py`（新） | +319 / −0 | 12 条：尾部 `\r\n` 归一后真发请求（本地回环 HTTP 服务记录服务端收到的头）；首尾空格同款；流式路径（对话主路径）同款；只有空白 → 省略头；干净 key 逐字节不变 + `None`/非字符串边界；`\x00`/`\x01` → 带码错误且不是 `ValueError`；`test_connection` 返回失败而不是抛；流式路径抛 `ProviderError` 且**没有发出请求**；日志里搜不到 key 明文；两处设置页 worker 的意外异常路径；设置页真实点击链路（把带 `\r\n` 的 key 填进输入框 → 点测试连接 → 显示"连接成功"且服务端收到归一值） |

### 未改动（故意）

`pet/vision.py:395`、`pet/chat/web_search.py:235,241`、`pet/island/balance.py:89`、
`pet/screen_capture/translate.py:88`、`pet/tts/mimo.py:192` 也各自拼 `Bearer {key}`，**本次未改**
（任务边界只到 chat 主路径的两个点）。它们有同一类风险，见第七节。

## 三、实现要点

- **归一点为什么在"构造头"这一层**：`grep -rn "api_key" pet/chat/ pet/config.py` 摸到的
  全部流入点是 `ProviderConfig.from_dict`（配置文件）、设置页 `self.key.text()`
  （`ai_settings_page.provisional_config` / `settings_dialog._provisional_config`）、
  `Config.resolve_api_key`（`SecretStore().get(ref) or provider.api_key`）、以及
  `widgets.py:2061` / `legacy_widgets.py:1322` 的 `config.api_key = self.config.resolve_api_key(config)`。
  这些点**互不覆盖**：设置页测试连接直接把 `self.key.text()` 交给 provider，根本不走
  `resolve_api_key`；`resolve_api_key` 又对钥匙串返回值原样透传。所以只有"最后一道拼头"
  是全集的公共交集——归一放在那里才是"一处归一"。
- **错误类型**：`ApiKeyFormatError(ProviderError)`。选 `ProviderError` 子类而不是新基类，
  是因为对话失败出口（`ChatService._Worker.run` 的 `except Exception as exc: failed.emit(str(exc))`）
  与 `test_connection` 的返回契约都已覆盖它；同时它**不是** `ValueError` 子类，满足验收里
  "不是裸 ValueError"。
- **判据是"能不能进头"而不是"urllib 会不会炸"**：CPython 的 `http.client` 只对 `\r`/`\n`
  抛 `ValueError`，其余 C0 控制字符（如 `\x00`/`\x01`）会被原样塞进头里，服务端回 400
  且错误正文可能回显它（`_safe_error_detail` 的凭据闸才有活干）。所以拒绝集合是
  `[\x00-\x1f\x7f]`，用一条编译好的正则一次扫完（顺带拿到位置，省掉逐字符循环）。
- **日志**：只在真的去掉了东西时打一条 `debug`，内容是 `长度 N → M`；没有 key、没有哈希
  （比"哈希前缀"更保守）。
- **未选方案**：在 `ProviderConfig.__post_init__`/`from_dict` 里 strip——那会变成"两处归一"，
  且设置页粘贴的值仍然绕过它（`provisional_config` 直接构造 dataclass 后不改 `api_key`）。

## 四、性能分析

**方法**：`timeit`，20 万–30 万次/样本，Python 3.13.7 / Windows / 本机；端到端用本地回环
`ThreadingHTTPServer`。复现命令见本节末。

| 指标 | 实测 | 归属 |
|---|---|---|
| 旧写法（`if key: headers['Authorization'] = f'Bearer {key}'`） | **138 ns**/次 | 既有热路径 |
| 新 `apply_authorization`（干净 key，51 字符） | **763 ns**/次 | 新增，**+625 ns（×5.5）** |
| 新 `apply_authorization`（key 带 `\r\n`） | **1018 ns**/次 | +880 ns（含一条 disabled `log.debug`） |
| 其中 `authorization_value` | 682 ns | 新增 |
| 其中正则扫描 `_ILLEGAL_HEADER_RE.search` | 441 ns | 新增 |
| 其中 `normalize_api_key`（str.strip + 长度比较） | 145 ns | 新增 |
| 未启用的 `log.debug(…)` | 172 ns | 仅在"去掉过空白"时触发 |
| `_ILLEGAL_HEADER_RE` 编译后大小 | 192 B | 一次性（import 时） |
| 端到端：`test_connection` 打回环（干净 key，6 轮 ×100 次交错采样） | **2.170 ms/次** | 既有 |
| 端到端：同上（key 带 `\r\n`） | **2.114 ms/次** | 差 −56 µs，**小于测量噪声** |
| 新头构造占一次请求的比例 | 0.88 µs / 2.17 ms = **0.041 %** | — |

**结论（逐条）**：
1. **稳态开销**：每次构造 `Authorization` 头 +625 ns（干净 key）/ +880 ns（带 `\r\n`）。
   一次对话回合构造 1 次（正式回答）+ 0~4 次（工具轮）= **1~5 次**，即 **+0.6~4.4 µs/回合**；
   相对一次 LLM 请求（回环 2.1 ms，真实端点 10²~10³ ms）是 0.04 % 量级。
2. **新增路径成本与频率**：非法 key 是**故障态**，每次请求 1 次本地正则扫描（441 ns），
   **零网络**（测试断言服务端一个请求都没收到）。`test_connection` 的正常路径没有新增
   任何请求；新增的 `try/except` 在成功路径上是零成本。
3. **有无新的系统调用 / 网络 / 磁盘 / 线程**：**都没有**。改动只加了字符串操作、一个编译
   好的正则、一个 `logging.debug` 调用和一个 `try/except`；没有新增 import 的 I/O 模块
   （`python -m ruff` + diff 可核对：新增 import 只有标准库 `logging`），没有新线程
   （测试连接线程本来就存在），没有新文件写入。
4. **内存与缓存**：模块级常量增加 1 个编译正则（192 B）+ 1 个异常类（一个类对象）；
   请求路径上没有新的常驻对象（`f'Bearer {key}'` 本来就要分配）。
5. **对照取舍**：先实现的是"逐字符 `ch in frozenset`"判据，本机实测 2091 ns/次（比正则贵
   4 倍），因此改成一次正则扫描——记录在此，避免后来者"优化回去"。

复现命令：

```bash
cd D:/dsh-pet-wt-45b-key && python - <<'EOF'
import timeit
import pet.chat.providers as P
KEY="sk-"+"a"*48; headers={}
n=300000
old=lambda k: headers.__setitem__('Authorization', f'Bearer {k}') if k else None
print("old", timeit.timeit(lambda: old(KEY), number=n)/n*1e9)
print("new", timeit.timeit(lambda: P.apply_authorization(headers, KEY), number=n)/n*1e9)
print("new+CRLF", timeit.timeit(lambda: P.apply_authorization(headers, KEY+"\r\n"), number=n)/n*1e9)
EOF
```

## 五、实机运行记录

本机真实环境（不是 CI、不是 mock；HTTP 用本地回环真服务，`QT_QPA_PLATFORM=offscreen`）：

1. **根因现场复现**（修复前）：`Authorization` 值里带 `\r\n` 时
   `http.client.putheader` 收到 `[b'Bearer sk-hygiene-0123456789\r\n']` 并抛
   `ValueError: Invalid header value …`——正是 issue 的机制。
2. **端到端（配置 → 解析 → 真发请求）**：临时目录里写 `chat.providers` 的 `api_key =
   'sk-probe-0123456789abcdef\r\n'`（27 字符），`Config.resolve_api_key` 返回**长度 27、末两字符
   `\r\n`**（证明归一不在这里），随后 `test_connection` 返回 `True 连接成功（HTTP 200）`，
   服务端收到的头是 `Bearer <25 chars>`（归一后的值）。旧写法下 `urllib.request.Request(...)`
   构造**不报错**，错误发生在 `urlopen` 内的 `putheader` —— 所以捕获位置必须覆盖 urlopen 之后，
   本次的做法是**根本不产生非法头**。
3. **"本该失败"的实机观察**：把归一调用临时改回旧写法（仅本地验证后已还原，`git diff` 数字
   与修复版一致），设置页输入框里粘贴带 `\r\n` 的 key 后点"测试连接"，界面显示
   `测试连接失败：请求失败（服务端返回了疑似凭据，已隐去）`、按钮回到"测试连接"且**可用**。
   即：即使将来出现别的异常，worker 兜底也会给出失败结论，不再卡在"测试中…"。
   （注：这段文字用的是既有凭据闸的固定摘要，措辞里带了"服务端"——对本地异常不够贴切，
   但它在本次修复后已不可达，故未为其新增第二套措辞。）
4. **用户可见行为的确认**：`tests/test_chat_api_key_hygiene.py::test_settings_page_test_button_succeeds_with_pasted_crlf_key`
   走的是真 Qt 控件 + 真后台线程 + 真回环请求：输入框填 `sk-…\r\n` → 点"测试连接" →
   标签显示"连接成功"、服务端收到归一值。**没有真人手动点过真实供应商端点**（见第七节）。
5. **探针情况说明**：第一版端到端探针把 `api_key_ref` 置空，但配置规范化会把 ref 补回
   `provider/openai-main`，于是 `resolve_api_key` 读到了本机**真实钥匙串**里的值（只读、未写入，
   该值未复制进本报告/任何文件）。改为随机 ref 后重跑，才得到上面第 2 条的数据。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!` |
| 新测试（先红） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_api_key_hygiene.py -p no:cacheprovider -q`（只加 helper、未接调用点） | **9 failed, 2 passed**（失败点是真行为失败：`ValueError: Invalid header value b'Bearer …\r\n'`、按钮卡住） |
| 新测试（接上调用点后仍红的那一部分） | 临时把 `test_connection` 的调用点还原成旧写法后 `-k "crlf or button_succeeds or spaces"` | **3 failed**（含 UI 端到端那条）——证明用例对修复敏感 |
| 新测试（绿） | 同上全量 | **12 passed in 6.45s** |
| 聚焦（providers/settings 相关） | `pytest tests/test_chat_subsystem.py` | **157 passed, 1 skipped** |
| 聚焦（provider 消费者） | `pytest tests/test_chat_service.py tests/test_chat_thinking_web_search.py tests/test_agent_tools_loop.py tests/test_chat_compaction.py` | **64 passed** |
| 架构与设置页 | `pytest tests/test_architecture.py tests/test_assistant_settings.py tests/test_chat_memory_extract.py` | **99 passed** |
| 设置页/主题族 | `pytest tests/test_chat_memory.py tests/test_chat_roleplay.py tests/test_chat_themes.py` | **148 passed** |
| 换目录复跑 | `cd /d && pytest D:/dsh-pet-wt-45b-key/tests/test_chat_api_key_hygiene.py --rootdir D:/dsh-pet-wt-45b-key -q` | **12 passed** |

**未跑全量**（`python -m pytest -q`）：按任务硬约束禁止；改动不涉及持久化结构、生命周期、
线程模型、打包依赖或平台分支（纯请求头构造 + 两处 worker 兜底），按 `AGENTS.md`
"Focused plus related tests are sufficient …" 的口径记录此豁免。

## 七、已知限制与后续

1. **只改到 chat 主路径的两个头构造点**。同类隐患仍在（同一 issue 的另一半）：
   `pet/vision.py:395`（看图：`vision_same_as_chat` 时复用聊天 key）、
   `pet/chat/web_search.py:235,241`（联网搜索）、`pet/island/balance.py:89`（余额）、
   `pet/screen_capture/translate.py:88`（截图翻译）、`pet/tts/mimo.py:192`（语音）。
   每个点都只差一行 `apply_authorization(headers, key)`；建议 follow-up 统一收口，
   但**本次按任务边界未动**（改这些文件会牵动 vision/音乐/语音的测试族）。
2. **原始 key 的存储仍原样保留**（配置文件里的 `api_key` 字段不被重写）：归一发生在使用端，
   所以下次保存配置时磁盘里的 `\r\n` 还在。要不要在保存侧也清洗，属于配置写入纪律的
   独立决定（`docs/SETTINGS-CHANGE-GATES.md`），未擅自扩大。
3. **没有真人对着真实供应商端点点过**：本机凭证不可用，端到端验证止于本地回环服务 +
   真 Qt 控件。要补的话步骤是：设置页粘一个尾部带换行的真 key → 点"测试连接" → 应显示
   "连接成功（HTTP 200）"。
4. **`docs/INDEX.md` 未登记本报告**：按任务约定由主线统一登记。注意
   `tests/test_pr_report_discipline.py` 会因此把本文件判红（它要求 2026-09-22 之后的报告
   都在 INDEX 登记）——这是**已知的、预期的**红，主线登记后自动消失。
5. 错误码目前只有一个（`API_KEY_CONTROL_CHAR`）。非 Latin-1 字符（中文 key）会在
   `http.client` 编码阶段抛 `UnicodeEncodeError`，本次**没有**覆盖——真实 key 不会出现，
   但若要做成"第二个错误码"，位置与机制与本条同构。

## 八、风险与回滚

- **影响面**：所有 chat 请求的头构造（对话、工具轮、视觉内联、压缩/记忆提炼的复用 provider
  调用），以及两处"测试连接"。行为变化只有三类：带空白/换行的 key 现在能用；含控制字符的
  key 现在报错（带码）而不再炸在 urllib；`test_connection` 不再向调用方抛异常。
- **正常 key 的行为零变化**：干净 key 逐字节进头（有空断言）；空 key 仍然省略头。
- **没有新增配置键**，不涉及配置迁移。
- **回滚**：`git revert` 三个实现文件即可，无落盘残留、无缓存、无一次性迁移；
  新测试文件可保留（它同时覆盖"错误码"契约，回滚后会红——属于预期）。
