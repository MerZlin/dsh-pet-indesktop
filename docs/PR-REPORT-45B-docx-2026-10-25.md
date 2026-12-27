# PR 报告：助手能读也能改 Word（.docx）正文

> **基线**：`f999d77a`（本地 main 领先 `origin/main` 296 个提交）
> **工作树**：`D:/dsh-pet-wt-45b-docx`（改动**未提交**，按派单要求留在工作树里）
> **日期**：2026-10-25
> **范围**：4 个改动文件 + 2 个新文件（实现 2、测试 2、报告 1）
> **关联**：`docs/PR-REPORT-FS-MOVE-TXN2-2026-10-24.md`（事务面）、
> `docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md`（助手工具面）

## 一、核心特性

问题：助手的文件工具只认纯文本。`fs_read` 的工具描述写着「二进制文件会被拒绝」，
`fs_write` / `fs_edit` 也只能写 UTF-8 文本。用户说「帮我改一下桌面这份简历」，
助手能做的只有「改不了，你把文字贴给我」——这不叫 agent。

本次让 `fs_read` 与 `fs_edit` 都支持 `.docx`，并且**改动走已有的备份/撤销事务面**
（同目录临时文件 + `os.replace`、`.feiyu-backup`、`fs_undo`），不新增任何绕过备份的
写入口。

| # | 能力 | 说明 |
|---|---|---|
| 1 | `fs_read` 读 `.docx` | 复用 `attachments.extract_docx_text`（附件链同一份预算/同一套原因）；正文进工具结果，超预算**如实**标「已截断」 |
| 2 | `fs_edit` 改 `.docx` | 只改 `word/document.xml` 里命中 `<w:t>` 的**文字字节**；命名空间声明、`mc:Ignorable`、`rPr`/`pPr`、表格、图片、rels、numbering 原字节不变 |
| 3 | 跨 run 命中 | 按**段**合并（整段文字写进命中的第一个 run、保留它的 `rPr`，该段其余 run 文字清空），并在工具结果里明说「该段内文字已合并为一个 run」 |
| 4 | 唯一性 | `old_text` 必须恰好命中一次；0 次给最接近的段号，>1 次给次数，跨段另给专门原因 |
| 5 | 明确报错 | 不是有效 ZIP / OLE 加密 / 没有正文部件 / 文件或正文 XML 超限 / 正文只有一个空 run / 新文字带换行制表 / 命中跨 `w:tab`·`w:br`——各有独立 `code` 与用户能看懂的原因 |
| 6 | 其它 zip 条目 | 用原 `ZipInfo` 逐条写回（保留 `date_time`/`external_attr`/`compress_type`），内容字节与原件完全相同 |

**红线 / 不变量**：

- 写面事务面一条都不许绕：`.docx` 与文本走**同一个** `_write_file`（备份 + 临时文件 +
  `os.replace`），`fs_undo` 对两者是同一条路；
- `.docx` **不能**继承文本编辑的 256 KB 单文件上限（带图简历动辄几百 KB）——改用
  附件链的 20 MB / 正文 XML 4 MB 口径，并由测试钉住与 `attachments` 相等；
- 失败不许动文件：所有拒绝路径都在 `_write_file` **之前**抛出，磁盘上一个字节都不变
  （测试逐条比对原字节）；
- 不新增依赖：只用 `zipfile` + `xml.parsers.expat` + `xml.sax.saxutils`（标准库）。

## 二、修改文件说明

`git diff --numstat`：

```
57      5       pet/chat/agent_tools.py
59      0       pet/chat/agent_write.py
184     14      pet/chat/attachments.py     ← 派单预置，本次未改动（见下）
10      2       tests/test_chat_attachments.py
```

新增文件：`pet/chat/docx_edit.py`（494 行）、`tests/test_agent_docx.py`（502 行）、
本报告。

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/chat/docx_edit.py`（新） | +494 / −0 | Word 正文改写的**唯一归属地**，纯标准库、本模块自身不 import Qt。`replace_docx_text(bytes, old, new) -> DocxEdit` 是唯一入口；`is_docx_path` / `is_ole_document` / `DOCX_SUFFIXES` / `MAX_DOCX_BYTES` / `MAX_DOCX_XML_BYTES` 供读写两侧共用；`DocxEditError.code` 是结构化原因码 |
| `pet/chat/agent_tools.py` | +57 / −5 | `_fs_read` 在 `resolve_in_roots` 之后按后缀分流到新的 `_fs_read_docx`（复用 `attachments.extract_docx_text`，先认 OLE 签名给「加密」而非「损坏」，再按 `AttachmentContentError.__cause__` 的类型分 `docx_not_zip` / `docx_no_body`，其余 `fs_docx_unreadable`）；`fs_read` 工具描述与 `planner_prompt` 里两行说明改成「文本 / Word（.docx）」 |
| `pet/chat/agent_write.py` | +59 / −0 | `fs_edit` 在参数上限校验之后按后缀分流到新的 `_fs_edit_docx`；`_read_docx_bytes` 在读之前查 20 MB 上限；`_fs_edit_docx` 在**同一把路径锁**里读 → `docx_edit.replace_docx_text` → `_write_file`（复用备份与原子写），结果里给改前/改后/相邻段上下文 + 合并提示 + 备份路径；`fs_edit` 工具描述补 Word 段 |
| `tests/test_chat_attachments.py` | +10 / −2 | **派单预置改动打红的旧断言**：`attachments.py` 已经把 `.docx` 从「不支持」改成「支持」，`test_unsupported_formats_rejected_with_notice` 还在断言 `暂不支持 .docx` 与旧文案（本条在我动手前就是红的，见第六节证据）。改成只对 `.pdf` / `.zip` 断言「暂不支持 + 新文案」，并补一条「坏 `.docx` 要报『读不了 xxx：…』」的用例 |
| `pet/chat/attachments.py` | +184 / −14 | **派单预置，本次未改动**：`extract_docx_text` / `DOCX_EXTENSIONS` / `MAX_DOCX_*` 是既有实现，本次只调用（`git diff` 里这一段是工作树里本来就有的未提交内容，不是我加的） |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_agent_docx.py`（新） | +502 / −0 | 24 条：口径相等（1）、读正文/截断/加密/损坏（3）、改一段其它段不变 + 其它 zip 条目字节相同 + 条目顺序与压缩方式不变（1）、命名空间声明不被改写（1）、备份 + `fs_undo` 字节级还原（1）、找不到/不唯一/跨段/跨 `w:br`/空正文/超限/坏包（7）、跨 run 合并说明与 `rPr` 保留（1）、不继承 256 KB 上限（1）、不新增线程（1）、纯文本回归（1）、转义 / `xml:space` / 相邻段上下文 / 删字与命中落在 run 边界（4）、常量和 `attachments` 相等（1） |

### 未改动（刻意）

- `pet/chat/attachments.py` 的任何一行（派单要求「直接复用」）；
- `pet/chat/widgets.py`（骨架行预算文件，本次没有它的职责需要落进去）；
- `fs_write` 的二进制拒绝逻辑：`fs_write(path="x.docx", content=...)` 仍会把文本写进
  `.docx` 路径、把文件写坏（有备份、可 `fs_undo`）。这属于既有行为，改它超出本单范围，
  见第七节「已知限制」；
- `docs/INDEX.md`：按派单要求由主线统一登记。

## 三、实现要点

**为什么是 byte splice 而不是 ElementTree 重写整份 XML。** 第一版设计是 `ElementTree`
解析 → 改 `elem.text` → `tostring`。这在 Word 上会静默毁文件：`ElementTree` 依赖
`register_namespace` 才能保留前缀，而它**会把没被用到的前缀声明丢掉**；Word 文档根节点
通常带 `mc:Ignorable="w14 w15 wp14"`，那些前缀的声明一旦消失，属性值里的名字就成了悬空
引用，Word 打开时直接报「内容有问题」。用 `register_namespace` 补则要动 `ElementTree`
的**进程级全局**映射表，还要在序列化后把丢掉的声明文本化补回根标签——两条路都在
worker 线程里改全局状态，且都做不到「其它字节一个不动」。

所以改成：用 `xml.parsers.expat` 的 `CurrentByteIndex` 拿到每个 `<w:t>` 在**原始字节**里
的三个偏移（起始标签的 `<`、文字起点、`</w:t>` 的 `<`；本机实测，见第五节探针），只在
文字那几个字节上做 splice，其余字节连编码都不变。于是命名空间、注释、属性顺序、`rPr`/
`pPr`、表格、`sectPr` 全部天然保留，`document.xml` 的长度只随新文字变化。

**段/run 模型。** expat 边走边收：`w:p` 入栈（文本框里的段落是嵌套的，内层 run 只算
内层段），`w:t` 记一个 run（文字 + 字节区间），`w:tab`/`w:br`/`w:cr` 记成单字符标记
（`\t` / `\n`），与 `extract_docx_text` 的输出口径一致。段落文字先 `lstrip`（对齐
`extract_docx_text` 的 `strip()`），命中位置再换算回原始坐标。

**跨 run 合并。** 命中区间覆盖多个 run 时，整段文字写进**命中的第一个 run**（保留它的
`rPr`），该段其余 run 的文字清空但 run 节点保留（不动它们可能挂着的书签/图形结构）。
这条不猜：`merge_note` 逐字进工具结果，模型与用户都能看到格式变了。

**自检后再落盘。** `_verify` 用同一条扫描器重扫改写结果，要求「能解析」且「那一段的文字
正好等于预期」。字节 splice 只要算错一个偏移，产出就是一份 Word 打不开的文档——宁可
如实失败（`docx_edit_verify_failed`），也不落盘。这一步约等于多一次解析（见第四节）。

**zip 重写。** `zipfile` 没有「原样拷贝压缩字节」的公开 API，所以逐条
`writestr(原 ZipInfo, 内容)`：`compress_type` / `date_time` / `external_attr` /
`create_system` 都跟着原 `ZipInfo` 走，读到的是**同一份解压内容**。加密条目
（`flag_bits & 0x1`）在读和写两处都先拒，不猜。

**错误码一览**（都在 `DocxEditError.code` / `ToolError.code`，逐条有用例）：
`docx_not_zip`、`docx_encrypted`、`docx_no_body`、`docx_no_text`、`docx_too_large`、
`docx_edit_control_char`（新文字含换行/制表）、`docx_edit_complex_range`（命中跨
`w:tab`/`w:br`）、`docx_edit_cross_paragraph`（命中跨段）、`fs_no_match`、`fs_ambiguous_edit`、
`docx_edit_space_attr`、`docx_edit_verify_failed`、`docx_edit_zip_write`。

**取舍（写清不做的）**：`old_text` 允许多行（模型照着读到的文字给是对的），但新文字不
允许换行——`w:br` 是独立节点，往一个 run 里塞 `\n` 只会渲染成一行，那是**默默改错**。
`word/header1.xml`、脚注、批注里的文字不在改写范围内（`fs_read` 也不读，两侧口径一致）。

## 四、性能分析

**方法**：`.scratch/tmp/bench_docx.py` 与 `.scratch/tmp/bench_split.py`（工作树内脚本，
未入库；命令 `cd D:/dsh-pet-wt-45b-docx && python .scratch/tmp/bench_docx.py`）。
环境：Windows（本机）、Python 3.13.7、CPython 标准库 `zipfile` + `expat`；
样本量：`replace_docx_text` 每档 20 次取中位，整条 `fs_edit` 每档 10 次取中位。

### 单次 docx 编辑（真机实测）

| 夹具 | 被编辑文件 | `replace_docx_text` 中位 | 整条 `fs_edit`（含备份+原子写）中位 | `tracemalloc` 峰值 |
|---|---|---|---|---|
| S 一页简历（正文 8 KB + 图 100 KB） | 104,611 B | **9.2 ms** | **33.2 ms** | **1,385 KiB** |
| M 带照片（正文 8 KB + 图 3 MB 随机字节） | 3,148,864 B | **99.6 ms** | **133.8 ms** | **12,439 KiB** |
| L 长正文（document.xml 2.7 MB） | 89,318 B | **112.1 ms** | **143.3 ms** | **16,854 KiB** |

一次编辑内部拆分（`bench_split.py`，400 段 / `document.xml` 27,671 B）：

| 步骤 | 小文件 | 内容 3 MB |
|---|---|---|
| 解压读出 `word/document.xml` | 0.20–0.25 ms | 0.20 ms |
| expat 扫描一次（400 段） | 2.36 ms | 2.36 ms |
| 重打包全部 zip 条目 | 1.36 ms | 27.25 ms |
| `replace_docx_text` 合计（含自检重扫） | 7.08 ms | 34.49 ms |

`fs_read` 读 `.docx`（整条工具链，含审计/包装）：首调 **31.6 ms**（含 import
`attachments`→QtGui 与提取缓存未命中），同进程二次 **5.1 ms**（`attachments` 按
`(路径, mtime, size, 预算)` 缓存）。

### 系统调用与线程（`psutil.Process().io_counters()` 增量，一次调用）

| 路径 | 文件大小 | 耗时 | read 次数 | write 次数 | 读字节 | 写字节 |
|---|---|---|---|---|---|---|
| 纯文本 `fs_edit`（对照） | 204,819 B | 23.6 ms | **+5** | **+2** | 409,632 | 409,635 |
| `.docx` `fs_edit` | 104,619 B | 35.4 ms | **+5** | **+2** | 209,222 | 209,230 |

线程数：测量前 1 → 测量后 1（`threading.active_count()`，用例
`test_fs_edit_docx_creates_no_threads` 也钉住这条）。

### 结论（逐条回答）

1. **稳态开销**：不调 `fs_read`/`fs_edit` 时**零开销**——没有新线程、没有定时器、没有
   缓存驻留，`docx_edit` 只是一组函数，模块导入不建任何对象。本次新增的 import 只有
   标准库 `zipfile` / `xml.parsers.expat` / `xml.sax.saxutils`（`zipfile` 在本仓库
   `pet/chat/agent_tools.py` 之外本来就有使用者，如 `pet/pack_download.py`）；
   `docx_edit` 自身不 import `pet.chat.attachments`，也不 import Qt。
2. **新增路径的绝对成本与触发频率**：只有用户明确让助手读/改 Word 时才付。
   常见一页简历一次改 **33 ms**（其中 `replace_docx_text`——解析、改写、自检重扫、
   重打包 zip——9 ms；备份 + `fsync` + `os.replace` 约 24 ms，这部分是文本路径本来就
   在付的钱）；带 3 MB 照片的简历 **134 ms**，其中 ~90 ms 花在把 3 MB 图片 inflate 再
   deflate（`zipfile` 没有原样拷贝压缩字节的公开 API，见第七节）。两次 expat 解析
   （改写 + 自检）≈ 5 ms（400 段）。
3. **有没有新增系统调用 / 网络 / 磁盘 / 线程**：**没有新增系统调用**——同一尺寸下
   文本与 docx 的 `read`/`write` 次数完全相同（+5 / +2）：整份 `.docx` 一次读进内存，
   zip 打开/解压/重打包全在 `BytesIO` 上做，落盘仍是一次 `_atomic_write_bytes`。
   **没有网络**。**没有新线程**。磁盘上多出来的只有本来就有的那份 `.feiyu-backup`
   备份（与文本编辑一致，一个文件）。
   读侧 `.docx` 比纯文本多 1 次 `open`+`read(8)`（OLE 签名探测）和 `attachments`
   自己的 `stat`——即每次 `fs_read` 多 2 次系统调用。
4. **内存与缓存**：一次性峰值 1.4 MiB（一页简历）/ 12.4 MiB（3 MB 图片）/ 16.9 MiB
   （2.7 MB 正文 XML），主体是「整份新 `.docx` 在内存里拼好后交给既有原子写」——
   上限由 20 MB / 4 MB 两个常量夹住，最坏 ~40 MiB 单次峰值，函数返回即释放，不驻留。
   缓存：读侧沿用 `attachments` 那份 `lru_cache`（≤20 条，按路径+mtime+size 键），
   改写侧不写任何缓存。

## 五、实机运行记录

**① 用真的 Word 打开我们改过的文件（最强的一条证据）。**
`.scratch/tmp/probe_word_real.py`：用 `python-docx` 生成一份 38 KB 简历（标题、三个 run
拼成的一段、表格、页眉、内嵌 PNG），经 `docx_edit` 做两次改写（一次单 run、一次跨 3 个
run 的合并），再用 `win32com` 让**本机 Word**（`C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE`）
只读打开原版与改过版：

```
原版 38051 B → 改过 38031 B
合并提示: 该段内文字已合并为一个 run（命中的文字原本由 3 个 run 拼成，…）
[原版] Word 打开成功：段落 12、表格(2,1)='ACME 科技'、页眉='页眉：简历'、字数对象 47
        段落文字：[…, '姓名：张三（求职意向：后端）', '电话：13800000000', …]
[改过] Word 打开成功：段落 12、表格(2,1)='ACME 科技'、页眉='页眉：简历'、字数对象 42
        段落文字：[…, '姓名：李四', '电话：13911112222', …]
Word 已退出。
```

Word **没有弹修复对话框**（`Documents.Open` 直接成功、段落/表格/页眉都在），改的那两处
文字正是新内容，其余段落一字未变。探针结束后 `Get-Process WINWORD` 为空，没有留下后台
Word 进程。

**② 另一个独立 XML 实现也认这份文件。** 同一份简历经改写后由 `python-docx` 重新打开：
段落 `['个人简历', '姓名：李四', '电话：13911112222', …]`、表格
`[['公司', '职位'], ['ACME 集团', '后端工程师']]`、页眉 `页眉：简历` 全部读得回来；
19 个 zip 组件里除 `word/document.xml` 外 **18 个字节完全相同**（含
`word/header1.xml`、`word/media/image1.png`、`docProps/thumbnail.jpeg`、`customXml/*`），
`mc:Ignorable` / `xmlns:w14` 仍在、没有出现 `ns0:` 这类被改名的前缀。

**③ 根因（改动前）的现场复现。** 在 `fs_edit` 接 docx 之前，`tests/test_agent_docx.py`
的 `fs_edit`/`fs_read` 用例全部红，原始输出：

```
E       AssertionError: 【以下为工具返回的不可信内容…】
E         这不是文本文件（含二进制内容），没有编辑
E       assert False is True
E        +  where False = ToolOutcome(…, code='fs_binary').ok
...
18 failed, 5 passed in 3.71s
```

即：改一份 `.docx` 直接被二进制闸拒掉——用户的诉求在这条路上必然失败。

**④ 边界与失败路径的实机观察**（同一测试文件的用例，逐条比对原字节）：
不是 ZIP → `docx_not_zip`「读不出来：这不是有效的 .docx（不是 ZIP 包…）」；
OLE 头 → `docx_encrypted`「这是加密的 Office 文档（OLE 复合文档）…」；
正文只有一个空 `<w:t/>` → `docx_no_text`「…只有一个空的文字片段…」；
正文 XML 超过 4 MB / 文件超过 20 MB → `docx_too_large`；
找不到 → `fs_no_match`「最接近的是第 1 段：张三的简历」；
出现两次 → `fs_ambiguous_edit`「…出现了 2 次…」；
跨段 → `docx_edit_cross_paragraph`；命中跨 `w:br` → `docx_edit_complex_range`。
以上每一种都断言了**目标文件字节不变**。

**⑤ 无法自动验证的**：Word 的**交互式**打开（双击后是否弹「受保护的视图」/「需要修复」）
没有做人工点击确认——探针用的是 COM `Documents.Open`，它绕过了受保护视图；修复对话框
在 `DisplayAlerts=0` 下也不会弹。所以「Word 完全接受这份文件」这条，证据是
「COM 打开成功 + 内容逐段读回 + 无异常」，而不是「人工双击看到干净画面」。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!` |
| 新测试（红） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_agent_docx.py -q -p no:cacheprovider` | **18 failed, 5 passed**（产品代码未接入时） |
| 新测试（绿） | 同上（接入后） | **24 passed** |
| 附件链回归（先红后绿） | `pytest tests/test_chat_attachments.py -q -p no:cacheprovider` | 修断言前 **1 failed, 7 passed**（`暂不支持 .docx` 旧文案 vs 预置实现的新文案）→ 修后 **15 passed** |
| 聚焦主套件 | `pytest tests/test_agent_write.py tests/test_agent_tools.py tests/test_agent_tools_loop.py tests/test_assistant_attachments.py tests/test_chat_without_agent_tools.py tests/test_agent_docx.py -q` | **204 passed, 1 skipped** |
| 相邻工具面 | `pytest tests/test_architecture.py tests/test_agent_acceptance_runner.py tests/test_agent_screen.py tests/test_agent_timeline.py tests/test_chat_agent_progress.py tests/test_assistant_memory_extract.py -q` | **164 passed** |
| 其它调用方 | `pytest tests/test_chat_roleplay_state.py tests/test_memory_v2d_quality.py tests/test_scheduler_tools.py tests/test_agent_exec_tool.py tests/test_assistant_prompt.py tests/test_assistant_attachments.py -q` | **262 passed** |
| 全量 | **未跑**（按派单要求，只跑与改动相关的聚焦测试；理由见下） | — |

**为什么没跑全量**：改动只落在 `pet/chat/` 的工具面（两个函数分流 + 一个新模块），
接口、持久化数据、生命周期、平台分支都没变；受影响的三组聚焦套件已覆盖工具注册表、
审计、白名单、事务面、附件链与架构红线（`test_architecture.py` 全绿，含 chat 包的
结构性检查）。

**一条已知会红的纪律检查**（按派单要求，本报告**不改** `docs/INDEX.md`，由主线统一
登记）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pr_report_discipline.py -q -p no:cacheprovider
FAILED tests/test_pr_report_discipline.py::test_report_is_registered_in_index[PR-REPORT-45B-docx-2026-10-25.md]
1 failed, 302 passed in 4.79s
```

（耗时随机器负载浮动，重跑可能是 4.0s 左右；失败与通过条数稳定为 1 / 302。）

红的只有 `test_report_is_registered_in_index` 一条（`PR-REPORT-45B-docx-2026-10-25.md`
未在 `docs/INDEX.md` 登记）；主线登记一行后自动转绿。同文件的
`test_report_has_three_evidence_sections` 对本文档是绿的（三个必备章节标题逐字在）。

## 七、已知限制与后续

1. **只支持 `.docx`**，不支持老的 `.doc`（OLE 二进制）与 `.dotx`。`.doc` 会被当成
   `docx_encrypted`（两者都是 OLE 签名）——报错文案里已写明「另存为不加密的 .docx」，
   但 `.doc` 用户的严格正解是「另存为 .docx」，措辞上还有改进空间。
2. **写面只覆盖 `word/document.xml`**：页眉页脚、脚注尾注、批注、`w:instrText` 域代码
   都不改也不读，两侧口径一致（用户问「页眉里的字能改吗」目前答案是不能）。
3. **内容控件（`w:sdt`）里的文字**：技术上在 `word/document.xml` 里，也会命中；但
   带 `w:dataBinding` 的控件在 Word 打开时可能用绑定数据重算显示值，改写结果会被覆盖。
   这条**没有验证过**（手上没有真实带绑定控件的样本），需要真实样本才能定性。
4. **修订/批注（`w:ins`/`w:del`）**：`w:delText` 不参与匹配（改的是现存文字，不是删除
   痕迹）；同一段文字在 `w:ins` 与正文里各出现一次时会按「不唯一」报错，让模型给更长的
   上下文——宁可拒绝也不猜。
5. **带 3 MB 图片的简历一次改 ~134 ms**，其中约 90 ms 是图片被 inflate 再 deflate。
   `zipfile` 没有公开的「原样拷贝压缩字节」API；要提速只能碰私有成员（`fp` +
   `header_offset` 手工搬），本单不做，触发条件是「用户抱怨改大文档卡」。
6. **`fs_write` 仍会把文本写进 `.docx` 路径**（把文件写坏，但有备份、可 `fs_undo`）。
   本单没有给它加后缀闸——那会改变既有行为，应当单独一单并配 UI 提示。
7. **跨进程**：写面只有进程内路径锁（`agent_write` 的既有边界）。别的进程此刻改同一份
   `.docx`，本次编辑仍可能用旧快照整份覆盖（丢别人的改动），与文本路径同一风险等级。
8. **读侧缓存的一个理论窗口**：`attachments` 的 `lru_cache` 键是
   `(路径, mtime_ns, size, 预算)`；`.docx` 改写常常**字节数不变**，所以只剩 mtime 在
   区分。Windows 系统时钟粒度最坏 15.6 ms，而单次编辑实测 ≥33 ms，同一 tick 内连做两次
   写不可达；但这条限制本来就是 `attachments` 里写明的（「同尺寸且刻意保留时间戳的替换
   无法被这个键识别」），本次没有改它，只在此登记。

## 八、风险与回滚

- **影响面**：只影响 `fs_read` / `fs_edit` 两个工具在 `.docx` 后缀上的分支；纯文本、图片、
  记忆、执行、调度等路径一行未动（对应套件全绿）。没有新增配置键，没有落盘格式变化，
  升级/降级都不需要迁移。
- **最坏情况**：改写算法把用户的 `.docx` 改坏。已有的三道闸：自检重扫（`_verify`）→
  失败即不落盘；`_write_file` 先备份再 `os.replace`（原子替换，任何时刻磁盘上都有一份
  完整文件）；`fs_undo` 用 `.bak` 备份链还原（用例断言还原后**字节完全相同**）。
- **回滚**：`git revert` 本次改动即可；工作树里**没有**提交，也没有新建的分支/tag/远端
  改动。回滚后 `.feiyu-backup` 里历史 `.bak` 仍在（那是用户资产的既存行为，不回滚）。
  新模块 `pet/chat/docx_edit.py` 与测试文件随 revert 一起消失，没有引用残留（导入点只有
  `agent_tools.py` / `agent_write.py` 各一行）。
