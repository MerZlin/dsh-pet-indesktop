# PR 报告：opencode Go 套餐补 `x-opencode-session`（issue #368）

> **基线**：`f999d77a`（本地 main，比 `origin/main` 领先 296 个提交；工作树另有约 3000 行
> 他人在途改动，本改动**不提交**，与那些改动共存于同一工作树）
> **分支**：无（未建分支，改动留在 `D:/dsh-pet-wt-main` 工作树）
> **日期**：2026-10-26
> **范围**：2 个文件（实现 `pet/chat/providers.py`、新增测试 `tests/test_chat_opencode_session.py`）
> **关联**：issue [#368](https://github.com/Healer7777/dsh-pet/issues/368)、opencode 文档
> [Go › Where can I use it?](https://opencode.ai/docs/go/#where-can-i-use-it)、
> 同类先例 `docs/PR-REPORT-45B-key-2026-10-25.md`（issue #375 key 卫生）

## 一、核心特性

用户在「AI 与对话 → 模型与连接」里配置 opencode Go 套餐
（`https://opencode.ai/zen/go/v1` + Go 订阅 key）时，"测试连接"固定 400：

```
HTTP 400 {"type":"error","error":{"type":"MissingSessionID",
  "message":"Request is missing x-opencode-session and cannot be routed efficiently. ..."}}
```

400 发生在**鉴权之前**（同一把无效 key：Zen 端点带不带都是 401，Go 端点不带 400 / 带 401），
所以卡点纯粹是请求头。opencode 文档要求客户端用 `x-opencode-session` 送一个
"每个会话稳定的 ID"，用途是路由与 prompt 缓存亲和。

改法：命中 opencode 端点时补这个头，其它 provider 一个字节都不变。

| # | 能力 | 说明 |
|---|---|---|
| 1 | opencode 端点自动补 `x-opencode-session` | 值 = 进程内稳定的 `uuid4().hex`（32 位小写 hex） |
| 2 | 判定严格按主机名 | `opencode.ai` 或其子域；`openrouter.ai` / `my-opencode-ai.example` / `opencode.ai.evil.example` 一律不命中 |
| 3 | 两个发请求的出口都覆盖 | `test_connection()`（测试连接）与 `_open()`（对话 / 工具循环 / JSON 请求共用） |

**红线 / 不变量**：

- `apply_authorization` / `normalize_api_key` / `ApiKeyFormatError` **一个字都没动**
  （issue #375 刚落地，`git diff` 里那部分是别人的在途改动，不是本改动的）；
- 非 opencode 端点请求头集合逐字节不变（有断言固化）；
- 头值不含 C0 控制字符 / DEL；key 与 session 值都不进日志。

## 二、修改文件说明

本改动的净增量（`git diff --numstat` 对 HEAD 统计会把别人在途的 issue #375 改动一起算进来，
所以下表分开列：**本改动**= 我自己写的那几段）：

| 文件 | `git diff --numstat`（HEAD→工作树，含他人在途改动） | 本改动自身增删 |
|---|---|---|
| `pet/chat/providers.py` | `156 / 4` | **+76 / −1** |
| `tests/test_chat_opencode_session.py`（新增） | 未跟踪，`git diff` 不显示；`wc -l` = 320 | **+320 / −0** |
| `docs/PR-REPORT-45C-ISSUE368-2026-10-26.md`（新增） | 未跟踪 | 本文件 |

### 实现（`pet/chat/providers.py`，本改动 +76 / −1）

| 位置（改后行号） | 改动 | 为什么 |
|---|---|---|
| `:4` | 导入行加 `urllib.parse`、`uuid`（1 行替换） | 主机名判定要 `urlsplit`；session 要 `uuid4`。都是标准库，不新增依赖 |
| `:81` | `test_connection()` 里 `apply_authorization(...)` 之后加 1 行 `apply_opencode_session(headers, config.base_url)` | "测试连接"是 issue 的现场入口，它自己构造请求头，不走 `_open` |
| `:176-248` | 新增 opencode 段（73 行）：`OPENCODE_SESSION_HEADER`、`_OPENCODE_SESSION_LOCK`、`_OPENCODE_SESSION_ID`、`opencode_session_id()`、`is_opencode_endpoint()`、`apply_opencode_session()` | 判定与取值只有一份，两个出口共用；文档写清 session 口径与"丢头不抛错"的取舍 |
| `:439` | `_open()` 里同样加 1 行 | 对话主路径（流式 / `_complete_json` / 工具循环 / 视觉描述）全部经过这里——Go 端点缺这个头在鉴权前就 400 |

三处判断的说明：

1. **判定为什么用主机名精确匹配 + 子域后缀**：issue 里最贵的误伤方向就是"域名里含 open"。
   `urlsplit(...).hostname` 取到的是已经剥掉 userinfo / 端口 / 大小写的主机名，再要求
   `== 'opencode.ai'` 或 `.endswith('.opencode.ai')`。子串匹配（`'opencode' in base_url`）会同时
   命中 `openrouter.ai`、`my-opencode-ai.example`、`opencode.ai.evil.example`，全部写成反例。
   地址没写 scheme 时按 `//` 补一个（容忍用户粘贴漏 `https://`）；解析不出主机名一律 `False`，
   不抛异常（`http://[::1` 这种畸形输入会 `ValueError`，用户手填的 base_url 里真会出现）。
2. **session 值取"进程内稳定"**：文档原文是 "Send a **stable** session ID in
   `x-opencode-session` for each conversation so we can optimize routing and prompt caching"。
   - 逐请求随机虽然也能绕过 400，但每句话都是新会话，正好是 "stable" 的反面，缓存亲和一点拿不到
     → 排除；
   - "每会话一个"需要把会话身份传进本层，而 `_open` / `test_connection` 的入参只有
     `ProviderConfig`（会话 ID 在聊天层，不在这一层）。本改动按授权范围不扩这个面 → 取本层能拿到的
     最小稳定作用域：一次进程启动内所有 opencode 请求共用一个 ID，重启换新。
   - 实际效果与文档一致（一次对话内稳定）；`uuid4` 与 key / 用户身份无关，无 PII。
3. **头值含控制字符时丢头、不抛错**：值是我们自己生成的 hex，正常路径不可能带控制字符；真带上
   说明生成侧被改坏了。此时宁可退回"没有这个头"（服务端 400，错误可见，与 issue 现象一致），
   也不把能破坏请求行的字节塞进 socket——与 `ApiKeyFormatError` 同一个风险类别，但这类错误是
   本地生成的，不该变成用户可见的 key 报错。日志只记"丢了头"，不记值。

### 未改动（有意为之）

| 文件 | 为什么不动 |
|---|---|
| `pet/chat/ai_settings_page.py` | 任务允许"如需一行说明"。实际检查：该文件没有 provider 预设/厂商提示区（`base_url` 只是一个 `_line_edit`，没有随厂商变化的说明位），要加说明就得新建提示控件 + 文案，属于新增 UI 面而不是"一行"。而且这个头是自动补的，用户无需做任何操作，说明反而会误导成"需要手动填"。故不动 |
| `pet/chat/models.py` | issue 备选方案 B（`ProviderConfig.extra_headers` 通用自定义头）需要动 models + 两套设置页，是 A 的 3 倍工作量，且未获授权。本改动只做 A |
| `pet/chat/web_search.py`、`pet/island/balance.py`、`pet/screen_capture/translate.py`、`pet/vision.py` | 它们各自 `build_browser_headers()` 调**第三方**端点，不是 opencode，不需要这个头；授权范围也只到 `providers.py` |
| `docs/INDEX.md` | 按任务要求由主线统一登记（后果见 §五「已知未验证」） |

### 测试（`tests/test_chat_opencode_session.py`，新增 320 行 / 33 个用例）

| 覆盖点 | 用例 |
|---|---|
| (a) opencode 端点带头、格式合法 | `test_test_connection_sends_session_header_to_opencode`、`test_stream_sends_session_header_to_opencode`（值必须匹配 `\A[0-9a-f]{32}\Z` 且无控制字符） |
| (b) 非 opencode 端点不带（3+ 反例） | `test_other_endpoints_get_no_session_header`（deepseek / openrouter / 127.0.0.1 / `opencode.ai.evil.example` / `notopencode.ai` / `my-opencode-ai.example` / `api.openai.com` 共 7 个）、`test_loopback_server_receives_no_session_header`（真实 socket 侧确认：服务端看到的头是 `<missing>`，同时确认请求真的发出去了）、`test_apply_opencode_session_is_pure_for_other_endpoints` |
| (c) session 稳定性与说明一致 | `test_session_header_is_stable_across_requests`（两次请求同一个 ID，且等于 `opencode_session_id()`） |
| (d) `Authorization` 不回归 | `test_opencode_request_keeps_authorization`、`test_non_opencode_request_keeps_authorization`（头集合逐项相等）、`test_opencode_with_blank_key_sends_session_only` |
| 判定函数单测 | `test_is_opencode_endpoint_matches_opencode_hosts`（6 个正例）、`test_is_opencode_endpoint_rejects_other_hosts`（9 个反例）、`test_is_opencode_endpoint_survives_malformed_input`（`None` / `0` / `http://[::1` / `https://` / `opencode`） |
| 头值卫生 / 日志 | `test_control_char_session_value_is_dropped`（值含 `\r\n` 时丢头、headers 不变、注入串不进日志）、`test_session_value_never_logged`（`caplog` DEBUG 全量里既没有 session 也没有 key） |

两个刻意的测试护栏：

- `captured` fixture 把 `urllib.request.urlopen` 换成记录器：**正向用例的 base_url 是
  opencode.ai，真发出去等于测试套件向外网发包**，这是本 issue 最容易被漏掉的坑；
- 另有 autouse 的 `_no_network_leak` 兜底闸：任何用例打到非回环地址直接 `AssertionError`。

## 三、实现要点

- 判定、取值、写头各一个纯函数/小函数，**两个调用点各一行**；不在 `_open` 与
  `test_connection` 里各写一份判定（那份重复会在下次改判据时漏一处）。
- `opencode_session_id()` 用模块级 `threading.Lock`（不是每个请求新建锁）+ 懒生成：
  稳态下就是"读一个 str"。
- 头名小写常量 `OPENCODE_SESSION_HEADER`：urllib 会把键归一成 `X-opencode-session`，HTTP 头
  大小写不敏感，实测（§四）服务端接受。
- 未做（不在授权范围，建议另开 issue）：issue 里提到的 `opencode-go/<id>` → HTTP 侧裸 `<id>`
  的模型名前缀还原。**注意**：即使头补对了，用户若把 `model` 填成 `opencode-go/deepseek-v4.1-flash`
  服务端仍会当"不存在的模型"。建议落点：`pet/chat/providers.py` 的 payload 构造处
  （`_stream_answer:487` 与 `test_connection:78` 的 `'model': config.model`），前提是先把
  "前缀只在 opencode 主机上剥"写成同一个判定函数的第二用途。

## 四、性能分析

环境：Windows，本机同一进程内 `timeit`，样本量 **20 万次/项**（2026-10-26）。

| 被测路径 | 实测 |
|---|---|
| `is_opencode_endpoint('https://opencode.ai/zen/go/v1')` | **0.831 µs/次** |
| `is_opencode_endpoint('https://api.deepseek.com')` | **0.876 µs/次** |
| `opencode_session_id()`（已生成后，稳态） | **0.224 µs/次** |
| `apply_opencode_session(headers, opencode)` | **1.598 µs/次** |
| `apply_opencode_session(headers, deepseek)` | **0.927 µs/次** |
| 对照：`build_browser_headers()` | 0.388 µs/次 |
| 对照：`apply_authorization()` | 0.563 µs/次 |

- **稳态开销**：非 opencode provider 每次 HTTP 请求多 **0.93 µs**（只多一次 `urlsplit`）；
  opencode provider 多 **1.60 µs**（多 `urlsplit` + 一次加锁读 + 一次 dict 写入）。相对同一次
  请求里已有的 `build_browser_headers`(0.39 µs) + `apply_authorization`(0.56 µs) 是同一量级，
  相对一次 HTTPS 往返（本机实测那次 400 往返 2.2 s 含 DNS/TLS）是 **10⁻⁶ 量级**。
- **触发频率**：每发一个 HTTP 请求一次（`_open` 或 `test_connection`），不多不少；无后台循环、
  无定时器。
- **新增系统调用 / 线程 / 网络 / 磁盘读**：**零**。`urlsplit` 是纯字符串解析（无 DNS、无
  `getaddrinfo`）；`uuid4` 走的是 CPython 内部随机源，无 `os.urandom` 以外的东西，且**只在进程
  首次命中 opencode 端点时调用一次**；新增的线程只多了一个模块级 `threading.Lock`**对象**，
  不创建线程。
- **内存**：预热后跑 opencode + deepseek 各 10 万次，`tracemalloc` 常驻增量 **279 B**、峰值增量
  **455 B**（就是那个 32 字符 str 与若干临时对象）。之后不再增长（无缓存、无集合累积）。

## 五、实机运行记录

环境：本机 Windows，真实网络，真实 `opencode.ai`，用**故意无效**的 key（不花额度、不碰数据）。
全部走产品自身代码路径（`providers.test_connection` / `providers.OpenAICompatibleProvider.stream`），
不是手搓 curl。

### 5.1 在真实端点上复现 issue 的 400（改动前行为）

关掉判定（`providers.is_opencode_endpoint = lambda *_: False`，等价于改动前的代码）：

```
$ python - <<'EOF'  # 详见本报告 §5.2 的脚本，此处只把判定关掉
改动前 test_connection -> (False, '请求失败（HTTP 400）：Request is missing x-opencode-session
    and cannot be routed efficiently. Please see https://opencode.ai/docs/go/#where-can-i-use-it')
```

### 5.2 改动后：同一个 key 从 400 前进到 401

```
$ python - <<'EOF'
from pet.chat.providers import test_connection, is_opencode_endpoint, opencode_session_id
from pet.chat.models import ProviderConfig
cfg = ProviderConfig('t', base_url='https://opencode.ai/zen/go/v1', model='deepseek-v4.1-flash',
                     api_key='sk-invalid-368probe-0123456789')
print('is_opencode_endpoint:', is_opencode_endpoint(cfg.base_url))
print('session id:', opencode_session_id())
print('test_connection ->', test_connection(cfg, timeout=25.0))
EOF
is_opencode_endpoint: True
session id: 3cae112a680c414cb529f09c9ead3653
test_connection -> (False, '认证失败（HTTP 401）：Upstream request failed: Invalid credential')
```

即：**400 MissingSessionID（头缺失）→ 401 Invalid credential（进入鉴权）**，卡点消失。
（401 是预期的：探测用的是故意无效的 key。真实 Go 订阅 key 的 200 与流式出字无法在本机验证，
原因见 §6。）

流式主路径（`_open`）同样到位：

```
改动后 stream -> HTTP 401: Upstream request failed: Invalid credential
```

若 `_open` 漏了这个头，这条会是 `HTTP 400: Request is missing x-opencode-session...`。

### 5.3 门禁命令与输出

红→绿（先红：新测试要求 `OPENCODE_SESSION_HEADER` 等符号，实现前收集即失败）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_opencode_session.py -p no:cacheprovider -q
E ImportError: cannot import name 'OPENCODE_SESSION_HEADER' from 'pet.chat.providers'
ERROR tests/test_chat_opencode_session.py
!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
1 error in 2.33s
```

实现后：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_opencode_session.py -p no:cacheprovider -q
33 passed in 3.41s
```

相关面回归（含 issue #375 的 key 卫生族与所有构造 `Authorization` 的路径）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_api_key_hygiene.py tests/test_chat_opencode_session.py -p no:cacheprovider -q
45 passed in 7.68s

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_subsystem.py tests/test_vision.py -p no:cacheprovider -q
173 passed, 2 skipped in 21.76s

$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_service.py tests/test_agent_tools_loop.py \
    tests/test_chat_thinking_web_search.py tests/test_api_provider_list.py tests/test_agent_screen.py \
    -p no:cacheprovider -q
81 passed in 20.17s
```

结构性行数预算（本改动不碰四个骨架文件，仍核一遍）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py -p no:cacheprovider -q
21 passed in 4.19s
```

ruff：

```
$ python -m ruff check pet tests tools
All checks passed!
```

## 六、已知未验证 / 风险 / 后续

1. **真实 Go 订阅 key 的 200 与流式出字未在本机验证**——手上没有有效 Go 订阅 key，
   只能验到"从 400 前进到 401（请求已进入鉴权）"。issue 作者报告其实机补头后连续 4 次 200、
   流式正常出字；本改动与他的 A 方案在"带哪个头"上一致。
2. **`docs/INDEX.md` 未登记**（任务要求由主线登记）。后果是提前说清：
   `tests/test_pr_report_discipline.py::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE368-2026-10-26.md]`
   在登记前会**红**，本报告文件名日期 ≥ 2026-09-22，进入该纪律范围。登记一行即恢复。
3. **Zen 端点也会带这个头**（同一 `opencode.ai` 主机族）。issue 的实测表显示 Zen 带不带都是
   401，即服务端忽略它，故无行为风险；如果维护者要求"只给 Go 路径补"，改动点是把
   `is_opencode_endpoint` 收紧成"主机名匹配 **且** path 以 `/zen/go/`、`/inference/go/` 开头"，
   测试里 `OPENCODE_BASES` 同步加负例即可。
4. **模型名前缀 `opencode-go/<id>` 未还原**（超授权范围，见 §三末尾）。这是 issue 里另一个
   独立卡点：头补对了但 model 带前缀仍是"模型不存在"。建议单独处理。
5. **多会话场景的缓存亲和**：进程级 session 意味着同一进程内两个不同 opencode provider 配置
   共用一个 ID。DSH 的桌宠对话是单会话形态，影响面为零；若将来引入并行多会话，需要把会话
   ID 从聊天层传进 `_open`（那时 `ProviderConfig` 要加字段，属方案 B 范围）。
6. **自建中转 / 反代命中不到**：base_url 指向自己的网关（如 `http://127.0.0.1:xxxx`）时主机名不是
   `opencode.ai`，本改动不会补这个头——这条客户端行为由网关负责（测试里
   `test_other_endpoints_get_no_session_header` / `test_loopback_server_receives_no_session_header`
   把这条边界固定在"不补"上）。要覆盖这类场景只能走方案 B（通用自定义头）。
7. 未跑全量 `python -m pytest`（按任务要求由主线收口）；已跑的相关测试族见 §5.3。
