# 文件处理能力增强：把「拖进来的文件」这条路做全（2026-10-31）

用户原话：**「agent 的文件处理这一块一定要好要全」**。B3 批把表格 / 幻灯片 / PDF 接进来
之后，真正会遇到的边角还是一条都没兜住。本批盘清现状、补齐五类、并把每类的真实样本
与实测数字留在这里。

开工前的现状（`rg -ln "attachment|fs_structured|fs_discovery|decode_bytes|ooxml|pdf_document"
pet/ tests/` 的结果：产线 15 个文件、测试 26 个文件，其中与附件链直接相关的是
`pet/chat/{attachments,attachment_tray,fs_structured,fs_discovery,fs_directory_ops,
ooxml_edit,pdf_document,docx_edit,agent_tools}.py` + `pet/assistant/attachment_{ref,store}.py`），
用**未改动的基线代码**逐条跑出来的实际行为（日志 `RED-01-baseline-behaviour.log`，
来自 `D:/dsh-pet-wt-main` 那棵与开工前逐字节一致的树）：

| 类别 | 基线实际行为 | 严重度 |
|---|---|---|
| 拖进来一个**文件夹** | `validate_attachment_additions([], [folder]) == ([], [])`——既不加，也**一个字都不提示**；嵌套目录同理 | 用户以为程序坏了 |
| 拖进来 `.zip` | 拒收，文案「暂不支持 .zip 的文件格式」；`read_text_attachment` 抛「这不是文本文件：文件头是 ZIP 压缩包」 | 常见格式完全不可用 |
| 单独一份 300 KB 的 UTF-8 日志 | **整份拒收**（`文本总长超过 20 万字符，app.log 未添加`） | 用户一个字都发不出去 |
| 无 BOM 的 UTF-16 | `fs_binary`「含 NUL 字节…请先另存为 UTF-8」 | Windows 上很多工具导出的就是这种 |
| 路径拼写 NFD（macOS 解压） | `([], [])` 静默消失 | 同上，用户不知道发生了什么 |
| 不存在的路径 | `([], [])` 静默消失 | 同上 |
| 被 Excel 开着的表格 | `读不了：Permission denied`（`errno` 原文，且说成"没权限"） | 误导 |
| 只读文件 / 空格 / 中文 / 341 字符长路径 / junction 后面的文件 | 正常（本批把它们钉成用例，防止以后回归） | — |

---

## 修改文件说明

本树**不是 git 仓库**，增删行数由动手前把基线（`D:/dsh-pet-wt-main`，与本树对应文件
`cmp` 确认一致）拷进 `.scratch/file-handling/baseline/` 后用 `diff -u` 统计；两个**新增**
文件按 `wc -l` 计。

### 新增文件

**`pet/chat/attachment_sources.py`（新增 269 行）** —— 文件夹展开与路径拼写归一。
为什么单独一个模块：附件链只认路径，而"把一个目录变成 N 个文件"是**另一件事**，
塞进 `attachments.py` 会让那个已经 511 行的纯校验模块同时承担遍历与上限记账。
内容：`expand_folder()`（广度优先 + 同层按名排序、不跟链接、剪掉代码/缓存目录、
四条硬上限）、`normalize_input_path()`（NFC/NFD 回退 + 找不到就说话）、
`expand_sources()`（一次拖放里多个目录共用名额）。常量：`MAX_FOLDER_FILES=40`、
`MAX_FOLDER_DEPTH=4`、`MAX_FOLDER_DIRS=400`、`MAX_FOLDER_TOTAL_BYTES=200 MiB`。
`fs_discovery._entry_is_link_like` / `agent_tools._is_device_name` 是**复用**（同上一次实现），
但都在函数内 import——见性能分析 §2.4 的冷启动实测。

**`pet/chat/attachment_archive.py`（新增 555 行）** —— 压缩包的「列目录 + 取正文」，
防炸弹是主要设计目标。常量全部写死：`MAX_ARCHIVE_MEMBERS=2000`、
`MAX_ARCHIVE_TOTAL_BYTES=128 MiB`（按成员**声明**大小先算，超了正文一个字节都不读）、
`MAX_ARCHIVE_MEMBER_BYTES=16 MiB`（读取时封顶，**不信头部声明**）、
`MAX_ARCHIVE_SCAN_BYTES=64 MiB`（`.tar.gz` 边解边看的预算，超了立刻中止）、
`MAX_ARCHIVE_DEPTH=1`（嵌套包只列不拆）、`MAX_LISTED_MEMBERS=60`（清单不撑爆上下文）。
公开 API：`list_members()` / `extract_member_text()` / `archive_text()`。
本模块 **import 期只碰 stdlib**（`ArchiveError` 自己定义，不复用 `fs_structured.StructuredError`），
否则 `attachments` 顶层 import 会把 `agent_tools` 那条重链拽进聊天链。

**`tests/test_attachment_file_handling.py`（新增 717 行 / 48 条用例）** —— 五类各给
「会痛的真实样本」，另有两条不变量：**添加阶段零解析**（把 `zipfile.ZipFile` /
`tarfile.open` 换成"被调用即 AssertionError"的炸弹，校验走完仍是零调用）与
**绝不静默丢弃**（被拒/被截断/被跳过都要有一句人话）。

### 改动文件

| 文件 | 行数 | 增删 | 改了什么 + 为什么 |
|---|---|---|---|
| `pet/chat/attachments.py` | 511 → 630 | **+148 / −29** | ① 接受面加压缩包（`attachment_is_archive` / `ARCHIVE_EXTENSIONS` / `dialog_filter` 派生自动跟随 / `MAX_ARCHIVE_BYTES=40 MiB`）；② `validate_attachment_additions` 改成先 `expand_sources`（文件夹展开 + 找不到就说话）再逐项校验，压缩包**只量大小**；③ 文本/Word 的预算规则改成「**自己**就超过整份预算 → 收下并说明会截断；本可以放得下、只是名额被别人占了 → 仍旧拒收」，并把那两种文案分开（`_oversize_notice` / `_budget_taken_notice`）；④ `decode_text_prefix`（原私有 `_decode_attachment_text`，改名是因为压缩包模块要用）修掉一个**实测出来的真缺陷**：截断在多字节字符中间时 GB18030 会"成功"解出乱码，改成先在 trim 0..3 里找能按 UTF-8 解的那一份；⑤ `read_text_attachment` 的读盘失败改走 `fs_structured.os_read_error`（占用/权限/不存在分开，不再是 `errno` 原文）；⑥ 新增 `extract_archive_text()` |
| `pet/chat/attachment_tray.py` | 465 → 511 | **+51 / −5** | ① `attachment_prompt` 加压缩包分支（预算为 0 时留文件名 + 一句实话）；② 截断那句从「（正文超出本次上下文预算，已截断）」变成带数字的 `_truncation_note`（多大、带了多少字符）；③ 文本与 Word 分支补上"预算已被前面的附件吃光"这条出口（原来只有文档/压缩包有，文本会写出「只带入了前 0 个字符」这种怪话）；④ `validation_problems()` **只把"这次过不了的附件"当问题**——它是发送闸，以前把告警整个返回，于是"收下 + 说明会截断"的大文件会在发送口被同一句话再拒一次、根本发不出去 |
| `pet/chat/fs_structured.py` | 1628 → 1709 | **+81 / −0** | ① `_utf16_without_bom()`：无 BOM UTF-16 的**保守**探针（字节奇偶数 NUL + 少数侧 ≤25% + 首字符低字节非 0 + 严格解码 + 控制字符 <2%），只在"含 NUL"那条分支里跑；② `os_read_error()` 公开入口（判定逻辑仍是 `_os_read_error` 那一份） |
| `tests/test_chat_attachments.py` | — | **+37 / −11** | 2 处断言改写（见下） |
| `tests/test_assistant_attachment_documents.py` | — | **+20 / −3** | 2 处断言改写（见下） |

**没碰的**：`pet/app.py`、`pet/overlay_shell.py`、`pet/chat/widgets.py`、
`pet/modern_settings_dialog.py`（四个骨架行预算文件 `cmp` 逐字节相同）、
`pet/assistant/panel.py`、`pet/assistant/cards.py`、`pet/assistant/commands.py`、
`pet/chat/agent_tools.py`、`pet/chat/agent_write.py`、`pet/chat/ooxml_edit.py`、
`pet/chat/pdf_document.py`、`pet/pet_sprite.py`、`pet/frame_cache.py`、`pet/frameseq_clip.py`
（`cmp` 对比基线：除 `panel.py` / `cards.py` / `commands.py` / `agent_tools.py` / `agent_write.py`
之外全部逐字节相同；那 5 个文件的 mtime 是 **2026-10-30 05:34–05:46**，早于/交错于本批
动手时间且内容与本批无关——本树里还有别的批次在改它们，本批一个字节都没动）。
零新增偏好键、零设置项、零 UI 改动、**零新依赖**（全部 stdlib：`zipfile` / `tarfile` /
`gzip` / `zlib` / `unicodedata` / `struct`）。

### 既有断言改写（4 处，全部是「改写不许删」）

1. `tests/test_chat_attachments.py::test_duplicate_and_nonfile_ignored_without_warning`
   → `test_duplicate_paths_are_ignored_and_a_missing_file_is_reported`
   - 原文：`accepted, warnings = validate_attachment_additions([f], [f, missing]); assert accepted == []; assert warnings == []`
   - 新断言：`assert accepted == []`（重复不加第二遍）+ `assert len(warnings) == 1 and "找不到这个文件" in warnings[0]`
   - 理由：任务第 5 条要求「找不到的路径给明确行为」，静默消失正是要修的缺陷。
2. 同文件 `test_unsupported_formats_rejected_with_notice`
   - 原文参数：`[("legacy.doc", ".doc"), ("archive.zip", ".zip")]`，断言整句
     「暂不支持 .zip 的文件格式（支持：文本、Word (.docx)、表格 (.xlsx/.xlsm)、幻灯片 (.pptx/.pptm)、PDF 和图片）」
   - 新参数：`[("legacy.doc", ".doc"), ("archive.7z", ".7z")]`；`.doc` 那句按新清单补齐
     （多了「压缩包 (.zip/.tar/.tar.gz/.gz)」），`.7z` 单独断言「暂不支持 .7z 压缩包」+「解压」。
   - 理由：`.zip` 已进支持面；换成同样读不了、且**必须给理由**的 `.7z`，拒收这条没有放松。
3. 同文件 `test_exact_budget_plus_one_more_paragraph_is_rejected`
   → `test_exact_budget_plus_one_more_paragraph_is_accepted_with_a_truncation_notice`
   - 原文：`assert accepted == []` + `any("文本总长超过 20 万字符" in w)`
   - 新断言：`assert accepted == [doc.resolve()]` + 告警含「超过单次」「截断」+ 含文件名
   - 理由：任务第 3 条要求「分段读取 + 明确告知被截断而不是拒绝」。发送侧本来就会截断并标注，
     整份拒收只会让用户一个字都发不出去。
4. `tests/test_assistant_attachment_documents.py::test_still_unsupported_formats_are_refused_with_a_real_reason`
   - 原文参数：`["legacy.doc", "archive.zip", "setup.exe"]`
   - 新参数：`["legacy.doc", "archive.7z", "setup.exe"]`（断言「拒收 + 一句暂不支持」不变）
   - 理由：同 2。
5. `tests/test_assistant_attachment_documents.py::test_the_picker_filter_is_derived_from_the_accept_surface`
   - 原文 `universe` 只并 `IMAGE/TEXT/DOCX/DOCUMENT`；新断言加上 `at.ARCHIVE_EXTENSIONS`
     （并断言 `{.zip,.tar,.gz} <= offered`、`.tar.gz` 走复合后缀分支）
   - 理由：接受面变了，派生集合必须跟着变；断言本身（`offered == 派生结果`）一个字没改。

---

## 性能分析

环境：Windows 11 / Python 3.13.7 / 本机（16 核），`QT_QPA_PLATFORM=offscreen`。
口径：每个样本预热 1 次后测 **9 次取中位数** + p90；CPU 列是**批量 40 次**摊到每次的
`process_time`（单次 <1 ms 的调用在本机直接读到 0——`process_time` 量化到 15.6 ms，
见 `docs/PR-REPORT-CPU-DRAW-3-2026-10-31.md`）。脚本 `.scratch/file-handling/perf.py`，
原始输出 `.scratch/file-handling/perf-final.log`。

**添加阶段** = 用户松手那一刻走的那一个函数（`validate_attachment_additions`，含文件夹展开）；
**解析阶段** = 按下发送那一刻走的那一个函数（`read_text_attachment` / `extract_docx_text` /
`extract_document_text` / `extract_archive_text`）。

| 样本 | 添加阶段 中位/p90/CPU (ms) | 解析阶段 中位/p90/CPU (ms) | 解析÷添加 |
|---|---|---|---|
| 文本 10 KB | 0.84 / 1.32 / 0.78 | 0.33 / 0.46 / 0.78 | 0.4× |
| 文本 300 KB（超 20 万字符） | 2.03 / 2.84 / 1.17 | 0.85 / 1.07 / 0.78 | 0.4× |
| 文本 5 MB（超预算 8 倍） | 2.80 / 4.18 / 3.12 | 2.30 / 3.26 / 2.34 | 0.8× |
| UTF-16LE 无 BOM 540 KB | 1.33 / 2.27 / 1.17 | 0.57 / 0.68 / 0.78 | 0.4× |
| PNG 改名 .txt（1 MB） | 0.42 / 0.45 / 0.78 | 0.48 / 0.71 / 0.39 | 1.2× |
| Word 40 段 | 0.81 / 1.36 / 1.17 | 0.45 / 0.90 / 0.39 | 0.6× |
| 表格 1000 行（14 KB） | 0.39 / 0.43 / 0.78 | 15.14 / 17.98 / 15.62 | 39.0× |
| 表格 10000 行（134 KB） | 0.41 / 0.57 / 0.39 | 69.49 / 75.72 / 71.09 | 170.3× |
| ZIP 3 个成员 | 0.64 / 0.92 / 0.78 | 0.62 / 0.81 / 0.39 | 1.0× |
| ZIP 200 个成员 | 0.79 / 1.32 / 0.39 | 3.90 / 5.23 / 3.91 | 4.9× |
| ZIP 5000 个成员（超上限） | 0.56 / 1.06 / 0.39 | 42.99 / 45.34 / 45.70 | 77.4× |
| ZIP 炸弹（声明 130 MB） | 0.62 / 0.69 / 0.78 | 0.93 / 1.23 / 0.00 | 1.5× |
| ↳ 炸弹样本峰值额外内存 | 15 KB | | |
| TAR.GZ 3 个成员 | 0.58 / 0.62 / 0.39 | 1.15 / 2.31 / 1.17 | 2.0× |
| GZ 单文件（28 KB） | 0.43 / 0.58 / 0.39 | 0.80 / 1.09 / 0.78 | 1.9× |
| 文件夹 10 个文件 | 3.41 / 4.47 / 3.52 | — | — |
| 文件夹 50 个文件（撞上限） | 4.02 / 6.32 / 3.91 | — | — |
| 文件夹 6 层深（超深度上限） | 1.23 / 1.96 / 1.17 | — | — |
| 文件夹含 node_modules（200 个 .js） | 0.88 / 0.96 / 0.78 | — | — |
| NFD 拼写的路径（要回退找） | 1.13 / 1.53 / 0.78 | — | — |
| 不存在的路径 | 0.65 / 1.11 / 0.39 | — | — |
| 被占用的文件（读失败路径） | 0.70 / 0.83 / 0.78 | 0.17 / 0.19 / 0.00 | 0.2× |
| ↳ `decode_bytes` 普通 UTF-8 390 KB | 1.32 / 1.45 | | |

### 2.1 解析阶段最贵的两笔都不是本批引入的

- **表格 10000 行 69.5 ms**：`fs_structured._attach_xlsx` 的既有成本（B3 批实测口径
  「≈0.08 ms/KB」，本批只加了 0 行解析代码）。1000 行 15.1 ms 也在这个线性关系上。
- **ZIP 5000 成员 43.0 ms**：`zipfile` 自己的中央目录解析 **18.0 ms × 2 次**
  （`list_members` 一次、`_collect_bodies` 一次）+ 60 个成员的读取。实测拆解：
  `open+infolist(5000)` 18.0 ms、`open+60 次成员读取` 18.1 ms。这是**病态样本**
  （2000 成员以上才触发），常见的 3 成员包是 **0.62 ms**。

### 2.2 本批自己踩过一次并修掉的性能缺陷（有前后数字）

第一版 `archive_text` 是"逐个成员调 `extract_member_text`"，而它每次都重新
`zipfile.ZipFile(path)`——等于每读一个成员就把整份中央目录重新解析一遍：

| 样本 | 第一版 | 一次打开/一次遍历 | 倍数 |
|---|---|---|---|
| ZIP 200 个成员 | 56.51 ms | **3.90 ms** | 14.5× |
| ZIP 5000 个成员 | 1181.74 ms | **42.99 ms** | 27.5× |

（第一版数字来自 `.scratch/file-handling/perf-run1.log`，同一台机、同一脚本。）
第二处：`_member_label` 里 `Path(name).suffix` + `mimetypes.guess_type` 每个成员跑一次，
`cProfile` 显示它占 `list_members` 的 **46%**（9 轮 0.409/0.897 s，含 36009 次
`pathlib` 调用）；改成 `_suffix_of()`（一次 `rfind`，语义与 `Path.suffix` 一致）+
按成员名 `lru_cache` 后 **35.08 → 20.75 ms**。

### 2.3 稳态开销：新探针在"没有 NUL"的路径上一分钱都不花

`_utf16_without_bom` 只在 `if b"\x00" in payload:` 分支内调用。这一点**不靠读代码担保**，
`tests/test_attachment_file_handling.py::TestEncoding::test_the_utf16_probe_costs_nothing_when_there_is_no_nul_byte`
把探针换成记账函数后断言 `calls == []`（普通 UTF-8 与带 BOM 两条路径）。
`decode_bytes` 同一个 390 KB ASCII 样本在同一台机上的三次重复测量：新树
0.528 / 0.599 / 0.803 ms，基线 0.525 / 0.532 / 0.524 ms——**差异在跨进程噪声内**
（第 3 次那个 0.803 是机器抖动的离群值），不是探针带来的，因为那条分支根本没进去。

### 2.4 新增的"一次系统调用"与一处**既有的** 382 ms 一次性成本

- 文件夹展开：每个目录一次 `scandir`（`MAX_FOLDER_DIRS=400` 封顶），每个条目一次
  `stat`（来自 `scandir` 的缓存，不额外 `lstat`）。50 个文件的文件夹 = **4.02 ms**。
- 压缩包添加阶段：**只有一次 `stat`**（量大小），零次打开——由炸弹用例钉住。
- 读盘次数：文本/Word/表格/PDF 与基线完全一样；压缩包是"整包一次打开"（而不是每成员
  一次）。零新增线程、零新增定时器、零网络。
- **382.4 ms**：冷进程里**第一次**展开文件夹的耗时（第二次 **2.01 ms**）。这**不是本批
  新增的成本类别**：同一个冷进程里第一次拖**一个 .txt** 就已经是 **357.9 ms**
  （基线实测）/ **366.5 ms**（本树），因为 `validate_attachment_additions` 的文本预算
  记账会懒加载 `fs_structured` → `agent_tools` 这条链。文件夹展开只是**可能**更早撞上它。
  助手面板里这条链由 `heavy_imports` 预热掉了（见 `docs/PR-REPORT-STARTUP-2-2026-10-30.md`）。
  逐字记录在 `.scratch/file-handling/` 的两次测量输出里。

### 2.5 内存

压缩炸弹样本（zip 里声明 130 MB 的成员）：`tracemalloc` 记录**峰值额外 15 KB**
（连正文都不读，只解析声明大小）；`MAX_ARCHIVE_MEMBER_BYTES` 单体封顶 16 MiB，
`archive_text` 里正文按 `max_chars` 预算累积，最坏 ≈ 预算 + 一个成员。

---

## 实机运行记录

环境：`QT_QPA_PLATFORM=windows`（真窗口、真字体、真文件），脚本
`.scratch/file-handling/realrun.py`，输出 `.scratch/file-handling/realrun.log`，
芯片截图 `.scratch/file-handling/tray-chips.png`（760×90，中文字形正常，无方块）。

跑的是**产品代码本身**：`AttachmentTextEdit` 接住一次真 `QDropEvent` →
`AttachmentTray.add_attachments` → `validate_attachment_additions`
→ `attachment_prompt()`。机器时钟读数为 2026-10-30 05:5x（报告文件名按任务书要求）。

一次拖入 5 项（一个含 `node_modules` 的文件夹 / 一个含图片与嵌套 zip 的压缩包 /
1.2 MB UTF-8 日志 / 无 BOM 的 UTF-16 文件 / 一个不存在的路径），真实输出：

```
dragEnter 被接受: True | drop 被接受: True
托盘里出现 6 枚芯片：
   - 数据.csv | CSV · 29 B
   - 说明 文档.txt | TXT · 37 B
   - 结论.md | MD · 24 B
   - 资料包.zip | ZIP · 587 B
   - 导出.txt | TXT · 54 B
   - 服务器.log | LOG · 1.2 MB
提示（notice）:
   ! 文件夹「项目资料」里先加了 3 个文件，跳过了 1 个代码/缓存目录（.git、node_modules 这类）；
     找不到这个文件：没有这个文件.txt；
     服务器.log 很大（至少 200,002 字符），超过单次 200,000 字符的上限：发送时只带前 20 万字符，其余会截断
```

发送时模型真正看到的压缩包那一段（逐字）：

```
压缩包 资料包.zip（ZIP）：共 4 个成员。
（文档/里层.zip 本身是压缩包：嵌套层数上限 1，没有再往里拆）
成员清单：
1. 文档/会议记录.txt · 52 B · 文本
2. 文档/名单.csv · 31 B · 文本
3. 文档/截图.png · 40 B · 图片（不取正文）
4. 文档/里层.zip · 20 B · 压缩包（嵌套不拆）
（2 个成员不取正文：压缩包（嵌套不拆）、图片（不取正文）。要在那里读，请先解压出来再单独发）
【文档/会议记录.txt】
压缩包里的会议记录：结论是全都要。

【文档/名单.csv】
姓名,部门
盛一峰,研发
```

大文件那一段（逐字，注意截断那句带数字）：

```
附件：服务器.log（application/octet-stream）
```
2026-10-31 服务器日志行
...
（已截断：这份文件 1.2 MB，只带入了前 199,643 个字符；其余没有进上下文）
```

脚本里的 9 条自检（用真实输出比对，不是 mock）：

```
  OK   文件夹里的 3 个文件都进来了
  OK   node_modules 没被展开
  OK   压缩包成员清单在正文里
  OK   压缩包正文取到了
  OK   图片成员列出但没读正文
  OK   嵌套压缩包没被拆开
  OK   大文件被截断并说了大小
  OK   UTF-16 无 BOM 读出来了
  OK   不存在的文件有提示
```

再拖一份**小文件**（此时预算已被日志占满）——真实提示：

```
被接受的路径: []
   ! 文本总长超过 20 万字符，后来的一份.txt 未添加（前面那几份已经把预算占满了，去掉一份再试）
```

### 3.1 实机跑出来的两个真缺陷（都已修，都有用例）

1. **UTF-8 日志被解成乱码且不报错**。1.2 MB 的 UTF-8 日志按 800 000 字节上限截断时，
   正好切在「服」的第三个字节上：UTF-8 严格解码失败 → 回退到 GB18030 → GB18030 几乎
   什么都收 → 整份内容变成「2026-10-31 鏈嶅姟鍣ㄦ棩蹇」并且**返回成功**。
   修法：`decode_text_prefix` 在 `more_bytes=True` 时先在 trim 0..3 里找**能按 UTF-8 解**
   的那一份，四个都不行才回到候选顺序（那才是真的 GB18030 文件）。
   用例：`test_a_utf8_file_cut_mid_character_is_not_decoded_as_gb18030` +
   反向用例 `test_a_real_gb18030_prefix_still_decodes_as_gb18030`。
   这个缺陷在基线里就存在，只是"大文件被整份拒收"挡住了它——本批放开大文件才暴露。
2. **1.1 MB 日志跟着几个小文件一起拖时被拒收**（第一版规则「预算已被任何附件用过就
   拒收」）。改成「这份文件自己就超过整份预算 → 收下 + 说明截断；本可以放得下、只是
   名额被别人占了 → 仍旧拒收，并明说该去掉一份」，后者的文案也补了下一步动作
   （`_budget_taken_notice`）。
3. **`validation_problems()` 会把"已告知的截断"当成发送阻断**（自审时发现，补两条用例）：
   大文件在添加阶段被收下并说明会截断，而发送前那道闸把同一句告警当"问题"返回，
   于是**永远发不出去**。判据改成"重新校验后有没有附件被拒"，
   `test_an_accepted_oversized_file_is_not_blocked_at_send_time` 钉住。
4. **两条会把话说错的第一版文案**（自审时发现，各补一条用例）：(a) "只有不支持文件的
   文件夹"被说成「**是空的**」——`seen` 只数通过支持面的文件，空文件夹与非空文件夹
   因此走同一条分支；加 `files_seen` 分开计数，现在是「看了 3 个文件，都不是支持的
   格式或者都超过了上限」。(b) 名额已满时拖文件夹会说「里面没有可发送的文件」——
   那时根本没展开；现在直接说「没有展开：这次的名额已经用完了，先去掉几个附件再试」。

### 3.2 实机没能验证的部分（给排查证据，不用沉默代替结论）

- **Explorer 里的真实拖放手势**无法在进程内合成：把合成出来的 `QDragEnterEvent` /
  `QDropEvent` 投给控件时，Qt 的 `QWidget::event()` 在没有平台拖放会话时会丢弃它
  （实测：`QApplication.sendEvent(edit, ...)` → `accepted=False`、`files_dropped` 不发射；
  把同样的事件直接交给 `edit.dragEnterEvent()` / `edit.dropEvent()` → `accepted=True`、
  芯片照常出现）。所以实机脚本投给的是 `edit.viewport()`——与本仓
  `tests/test_assistant_attachments.py` 拖到输入框那条既有用例**同一个投递口**，
  且断言的是用户可见结果（芯片、提示、正文），不是"事件被接受"。
- 网络盘 / UNC 路径、OneDrive 按需下载占位符、macOS/Linux 未验。
- 截图只覆盖托盘芯片区（760×90 的手工宿主窗口，没有布局管理器，前两枚芯片被裁在左侧
  窗口外）；面板/聊天窗整窗观感未截图（本批零 UI 改动）。

---

## 本批没做的文件类型 / 场景（不含糊）

1. **`.7z` / `.rar` / `.bz2` / `.xz` / `.zst` / `.cab` / `.iso` 读不了**：stdlib 没有解压器，
   而本批禁止引入新依赖。行为是**明确拒绝 + 给出下一步**（"先用解压软件解出来"），
   有用例钉住文案。
2. **嵌套压缩包只列不拆**（`MAX_ARCHIVE_DEPTH=1`）。拆里层要么递归炸弹防护，要么把
   里层落地成临时文件——后者违反"只读不落地"。清单里会写「里层.zip 本身是压缩包」，不静默。
3. **压缩包里的表格 / 幻灯片 / PDF / Word 成员只列不读**（清单里标「表格/幻灯片/PDF
   （不在这里读）」）。原因：`ooxml_edit` / `pdf_document` 的入口都吃**路径**，读成员正文
   要么先把成员落到磁盘（违反"只读不落地"、且 `attachment_archive` 的纪律是"任何成员名
   都不会写到磁盘"），要么把两个解析器改成吃 bytes（不在本批允许改的范围内）。
4. **压缩包里的图片成员不取**：vision 通道要的是路径 + data-URI，同样要落地。
5. **"按名字单独抽一个成员"没有接到模型手上**：`extract_member_text(path, name)` 是公开
   API 且有用例（`test_a_member_can_be_extracted_one_at_a_time`），但**没有 agent 工具入口**
   ——`pet/chat/agent_tools.py` 不在本批允许改的文件里，而加工具必须在那儿注册。
   用户当前的可行路径是：把清单里看到的成员解压出来再单独拖进来（正文里就是这么说的）。
   要做成"你问某个成员，它就只抽那个"，下一批需要在 `agent_tools` 注册一个
   `fs_archive_member` 类工具（读根围栏、超时预算、审计沿用既有那一套）。
6. **无 BOM 的 UTF-16 只认"头部有奇偶 NUL 规律"的那一类**。纯 CJK、一个 NUL 都没有的
   UTF-16（比如整份都是"中文"两个字）仍按二进制报「请先另存为 UTF-8」；首字符码位是
   256 整数倍的（如 `Ā`=U+0100、`一`=U+4E00）也**故意不猜**（`tests/file_corpus.py` 的
   `utf16/no_bom.txt` 就是这种反例）。两条例外都写在 `_utf16_without_bom` 的 docstring 里。
7. **Big5 / Shift-JIS 冒充 GB18030 读成乱码没解决**：实测 `'繁體中文測試'.encode('big5')`
   → `decode_bytes` 返回 `'羉砰いゅ代刚'`（编码记为 gb18030，不报错）。GB18030 对字节序列
   几乎是全集，要靠统计式探测（chardet 之类）才能分辨，而那既是新依赖、又可能把合法的
   GB 文本误判。本批明确不支持，不假装支持。
8. **`fs_read` 工具路径没吃到新的 UTF-16 探针**：`fs_structured.read_text_page` 走的是
   `_candidate_ladder`（另一套候选表），本批只改了 `decode_bytes` 的调用方（附件链与
   `fs_document`）。工具侧的流式分页要不要也认无 BOM UTF-16，是下一批的事。
9. **文件夹展开不读 `.gitignore`**，只按一张写死的 `NOISE_DIRS` 名单剪枝
   （`.git`/`node_modules`/`__pycache__`/`.venv`/`dist`/`build`/`target`…），
   并且**不跟随符号链接/junction**（Windows 上能让目录树绕圈、也能把白名单外的东西挂进来）。
   被剪掉的目录会计数并说出来（"跳过了 N 个代码/缓存目录"）。
10. **没有 UI 改动**：没有"文件夹里有什么、要不要全加"的确认框，没有成员选择器，
    没有拖入时的悬停预览。任务书禁止改 UI，本批只做了行为与文案。
11. **Word 超大文件仍是整体解析**（`extract_docx_text` 有 4 MiB 正文 XML 上限，
    超了报"正文过大"），没有做分段落流式。
12. **5000 成员的包仍要 43 ms**（两次中央目录解析）：还可以把 listing 与取正文合成一次
    打开，收益上限约 18 ms，本批没做（代价是把 `list_members` 的公开 API 与内部句柄耦合）。

## 别的批次可能踩到的冲突点

1. `validate_attachment_additions` 对**不存在的路径**现在会给一条告警。任何断言
   `warnings == []`（拖了不存在/非法路径）的用例会红。
2. **单独一份**超预算的文本/Word 现在**被接受**（附一条"只带前 20 万字符"的告警），
   不再整份拒收；只有"本可以放下、名额被别人占了"才拒收。断言"拒收"的用例要按这个区分。
3. `.zip` / `.tar` / `.tar.gz` / `.gz` 进了接受面：`dialog_filter()` 的字面量变了
   （多了「压缩包 (.zip/.tar/.tar.gz/.gz)」），任何抄了过滤串或"暂不支持"整句的断言会红。
4. `decode_bytes` 新增"无 BOM UTF-16"分支：含 NUL 的**文本样**字节序列现在可能不再报
   `fs_binary`。断言 `fs_binary` 的样本要么换成真二进制，要么符合那两颗例外
   （首字符低字节为 0 / 头部无奇偶规律）。
5. `read_text_attachment` 的读盘失败文案从 `errno` 原文换成 `fs_structured` 的说法：
   「读不了：这个文件正被别的程序占用（读不出来）…」/「没有读取这个文件的权限…」。
   断言 `Permission denied` 的用例会红。
6. `attachments._decode_attachment_text` **改名**为 `attachments.decode_text_prefix`
   （压缩包模块要用），私有名不再存在。
7. `pet/chat/attachment_sources.py` 在**第一次展开文件夹**时懒加载
   `fs_discovery` + `agent_tools`（382 ms）。任何"添加阶段零 import"或"聊天链不许拉起
   agent_tools"的守卫用例，如果覆盖到文件夹路径就会红——那是既有 `.txt` 路径本来就会
   拉起的同一条链。
8. 新增 `docs/PR-REPORT-FILE-HANDLING-2026-10-31.md` 与 `docs/INDEX.md` 一行登记；
   `tests/test_pr_report_discipline.py` 会校验三章节标题与索引登记。
