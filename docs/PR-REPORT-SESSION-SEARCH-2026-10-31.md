# 会话全文检索内核（D12）：跨历史会话搜「我以前问过什么」

缺口：`HARNESS-GAP-2026-10-31.md` §P2-6——助手只能按会话列表翻。用户记得的是一句
话，不是它落在哪一条会话里；今天他只能一条一条点开。

本批只做**内核 + 数据层**，不接界面。零 Qt、零线程、零轮询、零新依赖、**零新增
偏好键/设置项/QSS**，会话数据的**写入格式一个字都没改**（本模块一个字节都不写）。

## 修改文件说明

| 文件 | 增删 | 说明 |
|---|---:|---|
| `pet/assistant/session_search.py` | **+925 / −0**（新增文件） | 全文检索内核：会话枚举、索引缓存、召回、排序、片段、取消、上限 |
| `tests/test_assistant_session_search.py` | **+806 / −0**（新增文件） | **46 条**守门用例（十个面 + 四条静态钉子） |
| `docs/PR-REPORT-SESSION-SEARCH-2026-10-31.md` | 新增 | 本报告 |
| `docs/INDEX.md` | **+1 / −0** | 「PR 报告存档」段首增一行 |

**既有文件零改动**：`pet/assistant/panel.py`、`theme.py`、`task_log.py`、`settings.py`、
`chrome.py`、`assistant_styles.qss`、`turn_rewind.py`、`pet/chat/**`、`pet/scheduler/**`、
`pet/overlay_shell.py`、`pet/window.py`、`pet/app.py`、`pet/chat/widgets.py`、
`pet/modern_settings_dialog.py`、`tests/test_architecture.py` **全部一字未动**。四个骨架文件
行预算**零占用**（本批没有让任何一个骨架文件长一行）。本树无 `.git`，净增删由
`wc -l` 与 `find -newermt` 数出。

### 1. 为什么新增文件、为什么放在 `pet/assistant/`

会话的正文真源是 `SessionStore` 落盘的 `sessions[-<inst>]/<character_id>/<session_id>.json`
（`ChatSession.to_dict()` 的形状）。`turn_journal.py` 的 docstring 第一句就写明它**不复制
用户正文**（只记"哪些动作发生了"），所以检索必须读会话 JSON 本身，而不是 journal。

放在 `pet/assistant/` 是因为依赖方向是"助手可以 import 核心，核心不许 import 助手"：
检索是助手侧的能力，读的是核心的存储。`pet/assistant/session.py` 早就是那个"唯一知道
助手 = 哪个 character_id"的模块，本模块的 `for_config()` 直接复用它给出目录，不另写一份
sessions 根公式。

### 2. 索引策略：内存缓存 + 增量（候选对比与理由）

| 候选 | 冷启动 | 稳态 | 磁盘成本 | 致命问题 |
|---|---|---|---|---|
| 每次线性扫盘 | 无 | **86 ms / 1000 条**（每次） | 0 | 搜索框逐键触发时线性累积成卡顿 |
| 持久化倒排/词表索引 | 最快 | 最快 | **一份正文副本或摘要** | 要跟着 `SessionStore.save()` 的异步 writer 做"写后失效"，等于把 pending 层重做一遍；本批硬约束是**只读** |
| **内存缓存 + 增量（本模块）** | 86 ms（一次性） | **2.37 ms / 1000 条** | **0 字节** | 进程重启后重新解析一次 |

选第三个。键是会话文件的 `(mtime_ns, size, inode)` 签名（与 `session_store._file_signature`
同一套判据、同一层次的概率性说明）：签名没变就直接用上一次解析出来的索引形态，变了才
重读重解析。由此得到三条性质：

- **磁盘上零新增**：没有索引文件、没有 sidecar，因此**不存在**"索引与正文不一致"这一类
  缺陷，也不可能破坏任何别的批次正在改的写盘路径；
- 每次查询只多一次 `scandir`（`DirEntry.stat()` 用的是枚举那一刻的结果，Windows 上直接
  来自 `FindFirstFile`，不再触盘——与 `session_store._mtime_ns` 同一条理由）；
- 重启的代价是**一次性** 86 ms（1000 条）/ 692 ms（撞 300 会话上限），且它是可选的：
  `warm()` 让界面侧把这笔钱挪到 worker 线程里先付。

索引形态本身有界：只留 `content`，**不留** `system_prompt` / `reasoning` / `activity`
（用例 `test_system_prompt_and_reasoning_channels_are_not_indexed` 钉住）。

### 3. 召回模型（不假设空格分词）

查询词由 `pet.chat.memory_recall.extract_keywords` 切——**复用既有那份，不新造第二套分词
口径**（它本来就是"写入与查询同一套"的那个函数）：中文出 CJK bigram（「番茄钟」→ 番茄 /
茄钟），拉丁/数字出整词，点分版本号整串保留。匹配是大小写不敏感的子串：

- 中文没有空格也能搜；
- `session` 能命中 `sessions`（**不做词边界，召回优先**）；
- 代价是 `cat` 也会命中 `concatenate`——这是**有意选择**，由"命中次数"与"密度"两级削弱，
  写成用例而不是假装不存在；
- 切不出词（纯标点、单字符拉丁）时**退化成整句一个字面量**去搜（`test_punctuation_only_
  query_degrades_to_a_literal_substring`），不报错也不拒绝。

### 4. 排序：7 级字典序，每级一条判据，**不用 BM25/idf**

`(整句命中, 覆盖率, 命中次数, 密度, 角色档, 会话更新时刻, 消息时刻)`，末级并列按
`(命名空间, 会话 id, 消息序号)` 升序——全序、可复现（重复查询顺序不变）。

1. **整句命中**：原文含整条查询（忽略大小写）。用户贴原话时最想要的那条在这里。
2. **覆盖率** = 命中词数 / 查询词数。用**查询自身长度**归一，长短查询因此可比。这**正是
   不用 BM25/idf 的理由**：idf 要统计整库词频（df），而本模块的语料是**部分加载的有界
   缓存**——拿不完整语料的 df 排序，同一份磁盘会因为缓存热度给出两种顺序。覆盖率不依赖
   语料统计，缓存怎么淘汰都不影响排名。
3. **命中次数**：同一句里反复提到更相关。
4. **密度** = 次数 / (1 + log2(1 + 正文字数/100))：同样次数，短消息更聚焦。
5. **角色档**（**注入面，缺省关闭**）：同分时用户那一句先出。不写死在核心里，因为角色
   字符串的唯一来源是 `pet.assistant.cards`（界面模块，import PySide6），而助手包里写这个
   字面量的文件是**闭集**（`tests/test_assistant_guards.py`）。界面接线时传
   `role_priority={ROLE_USER: 3, ROLE_ASSISTANT: 2}` 即生效；不传则所有角色同分。
6. **会话更新时刻**、7. **消息时刻**：新的在前。

### 5. 只读与凭据

- **只读**：不 `open(..., "w")`、不 `unlink`、不 `rename`。**坏文件也不改名隔离**——那是
  `SessionStore.load()` 的职责，检索替它做一次写就是把只读契约破了。用例用整棵目录
  `(mtime_ns, size, sha256)` 快照前后逐字节比对，并断言没有多出 `.meta` / `.corrupt-*`。
- **凭据**：索引形态在入缓存**之前**过一遍 `pet.chat.credential_shapes.CREDENTIAL_PATTERNS`
  （唯一那张高置信形态表），命中即替换成 `MASK`（定长，不含原值任何片段）。因此密钥既不
  进索引也不进片段，**搜它本身也搜不到**（原文已经不在索引里）；`stats()` 里也没有正文。

### 6. 有界：写死的常量（全部有用例钉住，`test_the_documented_bounds_are_pinned`）

| 常量 | 值 | 撞上限时的行为 |
|---|---:|---|
| `MAX_QUERY_CHARS` | 200 | 截断 + `truncated_query=True` 自述 |
| `MAX_TERMS` | 12 | 只取前 12 个查询词 |
| `MAX_RESULTS` | 50 | 只留前 50 条 + `truncated_results=True`；`total_matches` 如实报总数 |
| `MAX_SNIPPET_CHARS` | 160 | 省略号从预算里扣，片段长度**恒** ≤ 160 |
| `MAX_SCAN_SESSIONS` | 300 | 停扫 + `truncated_scan=True` |
| `MAX_SCAN_MESSAGES` | 20000 | 停扫 + `truncated_scan=True` |
| `MAX_FILE_BYTES` | 4 MiB | 这份跳过（`skipped_sessions`）；读的瞬间被写大也按字节数兜底 |
| `MAX_MESSAGES_PER_SESSION` | 2000 | 之后的消息不看 |
| `INDEX_CHARS_PER_MESSAGE` | 4000 | 之后的正文不建索引（`stats()["messages_truncated"]` 记账） |
| `PREVIEW_MAX_CHARS` | 200 | `session_preview` 截断（命中项是有界载荷） |
| `CACHE_MAX_CHARS` | 2,000,000 | 淘汰最久没用的；单条就超预算则**不缓存**（结果不受影响） |
| `CACHE_MAX_SESSIONS` | 300 | 同上 |
| `CACHE_MAX_MESSAGES` | 20,000 | 同上 |
| `CANCEL_CHECK_EVERY` | 64 | 每 64 条消息查一次取消标记 |

**索引占用的硬上限数字**：实测索引占用 **5.22–5.26 字节/字符、631–636 字节/条**（三档一致，
见 §性能）。据此：

- 字符预算封顶 **2,000,000 字符 × 5.26 B ≈ 10.0 MiB**；
- 消息预算封顶 **20,000 条 × 636 B ≈ 12.1 MiB**（条数先撞时以这条为准，例如 1 字/条的病态语料）；
- ⇒ **缓存占用的硬上限 ≈ 12.1 MiB**（外加 ≤300 个会话对象的字典开销 < 50 KB）。
  字符预算在平均 120 字/条的正常语料下先撞（2M ÷ 120 ≈ 16,667 条），**约 10.0 MiB**。

## 性能分析

**环境**：Windows 11 / NTFS / Defender 实时防护开、Python **3.13.7**、本机（非 CI）。
**命令**：`python .scratch/session-search/bench.py`（脚本原文就在树里，可复现；不进 `tests/`，
这是一次性口径脚本）。**样本量**：每档取中位数，冷态 5 次、热态 9 次，连跑取区间。
**语料**：中文为主、30% 英文、平均 120 字/条，`updated_at`/`created_at` 真实分布。

### 一次查询的实测（毫秒，中位数 [区间]）

| 规模 | 枚举+排序 | 冷态一次（含建缓存） | `warm()` | **热态·稀有查询** | 热态·高频查询 | 逐键 6 次 |
|---|---:|---:|---:|---:|---:|---:|
| **1000 条**（40 会话×25，508 KB） | 0.42 [0.39–0.50] | 86.45 | 85.84 | **2.37** [2.14–3.72] | 2.88 [2.57–4.47] | 1.66 ms/键 |
| 4000 条（160×25，2037 KB） | 0.53 [0.52–0.69] | 377.70 | 365.29 | 9.59 [8.51–12.14] | 11.85 [10.23–14.78] | 6.38 ms/键 |
| 7500 条（300 会话撞扫描上限，5094 KB） | 2.27 [1.48–3.18] | 711.47 | 689.51 | 18.11 [15.53–21.05] | 21.53 [19.88–26.48] | 12.22 ms/键 |

「稀有查询」= `番茄钟怎么设置`（语料里约 5% 的消息含它，命中 50/1000）；「高频查询」=
`工作`（命中最多的那一档，带出 top-50 堆与片段生成的最坏情况）。

**索引占用（`tracemalloc`，只量"从空缓存建起来"这一段新分配的块）**：

| 规模 | 净分配 | 峰值增量 | 索引字符 | 消息 | 字节/字符 | 字节/条 |
|---|---:|---:|---:|---:|---:|---:|
| 1000 条 | 617 KB | 4728 KB | 120,106 | 1000 | 5.26 | 631 |
| 4000 条 | 2474 KB | 6599 KB | 484,244 | 4000 | 5.23 | 633 |
| 7500 条 | 4637 KB | 8802 KB | 909,932 | 7500 | 5.22 | 633 |

（峰值增量含 `json.loads`/`ChatSession` 的临时对象，是**解析那一刻**的峰值，不是稳态占用。）

### 逐条回答纪律要求

- **稳态开销**：0。本模块没有常驻线程、定时器、轮询、后台任务；不查询就完全不动
  （`threading.active_count()` 前后不变，用例钉住）。
- **新增路径成本与触发频率**：一次查询 = 1 次 `scandir`/命名空间 + N 次 `DirEntry.stat()`
  （枚举缓存，不额外触盘）+ 热态 0 次 `open`。逐键触发时 **1.66 ms/键**（1000 条）/
  12.22 ms/键（撞 300 会话上限档）——建议界面侧仍加 150–250 ms 去抖（见 §五）。
- **有无新的系统调用/网络/磁盘/线程**：热态**零** open/read/网络；冷态 N 次 open+read+JSON
  解析（那本来就是既有的 `SessionStore.list()` 同一份成本）。**零线程、零定时器、零网络**。
- **内存有无增长**：只有缓存，且硬上限 ≈ 12.1 MiB（见上表）。超限只影响下一次查询要不要重读，
  **不影响结果**（`test_cache_never_exceeds_its_char_budget` 在同一份语料上连查 4 次，每次都
  6 条命中且 `chars ≤ 上限`）。

### 第一版为什么慢（实测 → 修法 → 复测，全部真跑过）

| 版本 | 1000 条热态 | 原因（`cProfile`，20 次查询） | 修法 | 复测 |
|---|---:|---|---|---:|
| v1 | **9.86 ms** | `_caseless(term)` 在**每条消息**里对每个词重算一次：121,000 次 `lower()+upper()`，占掉一次查询近一半时间（0.083 + 0.020 + 0.019 s / 0.258 s） | 每个词在查询准备阶段算一次，随 `(term, pattern, caseless)` 一起传进消息循环 | 4.04 ms |
| v2 | 4.04 ms | 纯 CJK 词也走 `re.IGNORECASE` 的 `finditer`（每次都造 match 对象）；`pathlib` 的 `__hash__`/`_parse_path`/`name` 在热路径上 | 无大小写的词走 C 层 `str.find`/`str.count`（`_caseless` = `lower()==upper()`，西里尔/希腊/带重音拉丁自动退回正则，**不丢召回**）；缓存键与候选清单一律用 `str` | — |
| v3 | **2.37 ms** | — | — | 定型 |

## 实机运行记录

本机真环境（不是 CI、不是 mock），真磁盘、真文件、真 `SessionStore` 写盘通道。

1. **真实写盘通道写出来的会话能被检索到**（用例
   `test_searching_a_real_store_written_session_is_read_only`）：`SessionStore.save()` +
   `flush(10.0)` 落盘（同时写出 `<id>.json` 与 `<id>.meta`），检索命中该 `session_id`，前后
   整棵目录逐字节相同。
2. **只读**：`test_search_never_writes_anything_not_even_a_sidecar` 对整棵目录做
   `(mtime_ns, size, sha256)` 快照，连查 3 轮（正常 / 坏文件 / 空查询）后逐项相同，且没有
   多出 `.meta` / `.corrupt-*`；`test_search_does_not_quarantine_a_corrupt_file` 单独钉住
   "坏文件保持原字节、原名"。
3. **零 Qt**：`python -c "import pet.assistant.session_search"` 在**新解释器**里跑，
   输出 `QT=False THREADS=1`（用例 `test_the_kernel_imports_without_qt`，`subprocess` 真起
   子进程）。
4. **性能与会话规模的实测**：本报告 §性能 的三档全部来自 `python .scratch/session-search/
   bench.py` 的真实输出（`python=3.13.7`），不是估算。
5. **先红后绿**：红 = 收集期就炸
   `ImportError: cannot import name 'session_search' from 'pet.assistant'`
   （`1 error in 1.00s`，存档 `.scratch/session-search/red.txt`）→ 绿 = **46 passed**。
   验收命令逐字：`QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider
   tests/test_assistant_session_search.py tests/test_architecture.py` → **67 passed in 6.19s**。
6. **变异检验 10/10 咬住**（`.scratch/session-search/mutate.txt`，每个变异都是"拆掉一处
   机制"，跑完逐字节还原、`md5=23299646c225035a51375a06faf3fe6e` 前后一致）：
   结果条数上限 / 片段长度上限 / 凭据打码 / 缓存字符预算 / 坏会话跳过 / 整句命中 / 取消 /
   单会话消息数上限 / 只读（两处）。
   **第一轮 M9 没咬住**，原因是那个变异打在了一条**测试根本走不到**的分支上（它前面有
   `signature` 的同一判据先返回）——不是用例弱，是分支没被测。补了
   `test_a_file_that_grew_between_enumeration_and_read_is_skipped` 与
   `test_oversized_session_file_is_skipped` 两条用例后，两处只读变异都咬住了。
7. **既有断言：改写 0 处、删除 0 处**（本批没有碰任何既有测试文件）。
8. **为什么没有视觉截图**：本批**没有任何可视化交付物**——不 import PySide6、不改 QSS、
   不改任何界面文件（用例 `test_the_kernel_imports_without_qt` 就是这条的机器证据）。所以
   `QT_QPA_PLATFORM=windows` 的截图验证**不适用**，而不是"没验"。手上有真机数字与逐字节
   快照，那是本批交付物的等价物。
9. **未跑全量 pytest、未跑 `python -m pet`**（硬约束：全量会争内存把进程跑崩）。

## 五、下一批接 UI 需要改的三处（确切改动点）

1. **面板里持有唯一一个检索器 + 一个搜索入口**（`pet/assistant/panel.py`）。构造
   `SessionSearcher.for_config(config, role_priority={ROLE_USER: 3, ROLE_ASSISTANT: 2})`
   ——两个角色常量从 `cards.py` 那两行既有定义取，别在这里写字符串；实例**随面板活**
   （每次都新建 = 每次付 86 ms 冷态）。面板打开后把 `warm()` 丢进 worker 线程先付冷态成本。
   搜索入口建议复用现有 `slash_palette.py` 的行渲染，避免新造一套列表样式。
2. **结果行**：标题**必须**走既有的 `pet.chat.utils._short_title(hit)`——`SearchHit` 已经
   提供了 `custom_title` / `preview` / `created_at` / `messages` 四个兼容属性（取值与
   `SessionMeta` 同源，有用例 `test_hit_title_helpers_agree_with_the_existing_short_title`
   钉住），不许在面板里再写一套标题规则。点击跳转用 `(session_id, message_id)`：面板已有
   按 `message_id` 定位的逻辑（`panel.py` 里 `message.message_id == target` 那一处），
   复用它，不要新写滚动定位。
3. **取消与节流**：把 `threading.Event` 接在搜索框上（新输入 = 取消上一个查询），
   建议 150–250 ms 去抖 + `limit=20`。三个报告字段要用起来：
   `reason == "empty_query"` → 不发查询；`truncated_scan` → 结果末尾写一行"只扫了最近的
   N 个会话"（不许静默）；`truncated_results` → "还有 N 条未展开"（与记忆召回 B5 同一句话）。
   **取消不发布部分结果**（`SearchCancelled`），所以界面不要做成"边搜边插行"。

## 未做 / 照实登记

- **不接界面**（本批边界），因此也没有搜索框去抖、没有结果列表、没有跳转。
- 不索引 `system_prompt` / `reasoning` / `activity`（第二条凭据出口，有意）；因此搜系统提示词
  或思考过程的内容搜不到。
- **拉丁查询是子串匹配**：`cat` 命中 `concatenate`（召回优先的代价，由次数/密度削弱）；
  反过来 `session` 命中 `sessions` 是好事。
- 超长正文（> 4000 字/条）之后的部分、单会话第 2000 条之后的、单文件 4 MiB 之上的内容
  **不进索引**——三条都有用例，是写下来的取舍而不是暗坑。
- **未落盘的最后一轮不参与检索**：本模块只读磁盘，不读 `session_store` 的 pending 层
  （未落盘窗口是毫秒级）。要 read-your-writes 就得接 writer，那会破坏"只读"。
- **不持久化索引**：重启后第一次查询付冷态成本（86 ms / 1000 条），这是选型的代价。
- 签名是**概率性**判据（同一时钟刻度 + 同大小 + inode 复用三者同时成立才会撞车；正常
  `os.replace` 保存三个值一起变）。撞车时最坏结果是这一次查询用上一版内容。
- 角色档缺省关闭（见 §一.4 第 5 级），要界面侧注入才生效。
- 没有做"按会话聚合"的二级结果（本批返回消息级命中；界面可以自己按 `session_id` 归组）。

## 冲突点（别的批次可能踩到）

- **本工作树正在被另一个批次并发写入**：`pet/chat/agent_patch.py` / `tests/test_agent_patch.py`
  在我最后一次写盘之后（本机 11:00:35）又被改动。我只跑聚焦测试，所以不受影响；但两个批次
  都跑全量会互相红。
- `docs/INDEX.md` 的「PR 报告存档」段是多批次同时追加的位置：本批**只往段首加一行**，
  不重排、不改别人的行。判据是"两行 `grep` 都在"。
- `tests/test_assistant_guards.py::test_only_the_three_assistant_sources_carry_the_literal`
  是**闭集**守卫：助手包里写 `"assistant"` 字面量的文件只能是 namespace / cards / entry /
  panel。任何新模块想写角色名或命名空间都会红——本批因此把角色档做成注入面，命名空间一律
  走 `ASSISTANT_NAMESPACE`。
- `tests/test_assistant_guards.py::test_sessions_root_is_not_enumerated_globally` 禁止对
  sessions 根做目录枚举。本批因此把搜索域做成"调用方点名的目录"，**不提供"全部角色"选项**；
  接线时想加命名空间就在 `namespaces=` 里点名。
- 谁要动 `SearchHit` 的字段，注意 `_short_title` 的四个兼容属性是**接口**（有用例钉住）。
