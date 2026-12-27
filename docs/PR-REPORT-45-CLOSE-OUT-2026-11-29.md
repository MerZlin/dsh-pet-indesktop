# 4.5 收口：终审缺陷修复与交付追溯（2026-11-29）

> 范围：4.5 最终版发布前的收口轮。缺陷来源为双路独立终审（Astra / Sol）、GitHub 新 issue 复核与主控核查；
> 本轮不做功能扩张，只修"会让用户丢数据、看错东西、或让发布件说不清出处"的问题。
> 本报告的三份证据按 `docs/PR-REPORT-TEMPLATE.md` 组织。**构建与 GUI 冒烟的实测数字在本文 §三.3 记录**；
> 尚未执行的项一律写"未执行"，不写"通过"。

## 修改文件说明

### 关于行数基线（先读这段）

本产品工作树是 `D:/dsh-pet-src` 的 git worktree，`HEAD=f999d77a`，但**整批改动（含新增模块）从未提交**：`git status` 长期是"数百改 + 数百未跟踪"。因此：

- 已跟踪且本轮被改的文件，可给**相对 HEAD 的累计** `git diff --numstat`，但它含此前多轮改动，**不能拆出本轮**；
- 未跟踪文件（`pet/assistant/harness_lane.py`、`queue_strip.py`、`harness_session.py` 等）**没有可比基线**，只能给当前行数；
- 带前置备份的（k6b1 测试）给**逐行 diff 计数**。

按 `AGENTS.md` 的追溯口径：**不伪称 commit、不伪称工作树干净**。发布件的出处由 `scripts/source_manifest.py` 的源清单回答（逐文件 sha256 + 树摘要），不由 git 回答。

### 本轮改动清单

| 文件 | 改了什么 | 为什么 | 行数 |
|---|---|---|---|
| `crates/pet-store/src/recovery.rs` | ①尾部截断在原有三条件之外新增 `unpublished_suffix`（整个坏后缀必须**全部未发布**）；②`tail_truncated` 审计写入移进删除事务，与 `DELETE` 同一次提交 | ①`sequence` 是**分支局部**编号（`crates/pet-store/src/branch.rs:19`），原判据拿"首个坏行的 sequence vs 全库最大已发布 sequence"当边界，多分支交错时会把**另一分支已发布的历史一起删掉**——数据丢失级；②原实现先提交删除、后在独立事务写审计，两步之间崩溃 ⇒ 行已删而审计不存在，事后无法解释历史为什么少了 | 该工作树**零 commit**，无 numstat 基线。改动是 1 处条件（+5 行含一条注释）+ 1 次语句搬移 |
| `crates/pet-store/tests/store_contract.rs` | 新增 3 条契约用例 | 钉住上面两条：交错后缀含已发布坏行→拒绝且行数不变；审计写失败→删除回滚；限内纯未发布后缀→正常截尾且审计在 | 同上，无基线 |
| `tests/test_assistant_k6b1_crash.py` | 新增 `_die(code)`：Windows 走 `os.kill(os.getpid(), code)`（CPython 在 Windows 上走 `TerminateProcess`，不发 `DLL_PROCESS_DETACH`），POSIX 保持 `os._exit`；4 处调用点替换 | 该族"唯一红项"是它自己 spawn 的崩溃子进程偶发 `0xC0000005`（父进程不共享 Qt，逐 node 隔离也消不掉）。退出路径改走内核终止后，不再执行任何用户态 teardown | **+18 / −7**（`diff` 计数；229 → 240 行）。**断言一字未改、无 skip/xfail** |
| `scripts/build_onedir.ps1` | 入口直接 `throw` 拒绝 `-SkipBuild` | `-SkipBuild` 复用旧 payload 时，脚本仍用**当前源码树**写 `dsh-pet.source-manifest.json`，于是"清单说这份源码、exe 是旧的"而 `verify` 仍绿——交付溯源被静默污染 | 累计 `492 / 58`（相对 HEAD，含此前多轮）；本轮是入口一处拒绝 + 注释 |
| `docs/ONEDIR_PACKAGING.md` | 记录拒绝口径 | 同上 | 累计 `328 / 20` |
| `pet/assistant/harness_lane.py` | ①会话身份判据收成一处；②受理后 `start()` 失败先走真取消再提示 | ①切会话后可能沿用上一轮 session id，新一句发进旧 Harness 会话；②`submit()` 已受理、消费起不来时仍提示"点重试"，用户重试等于同一句提交两次 | 未跟踪文件，**无基线**；新增逻辑都在既有钩子内 |
| `pet/assistant/queue_strip.py` | 关窗回收队列时把附件引用一并还给输入区并存草稿 | 原来只存正文，用户看到话回来了、附件没了 | 未跟踪，无基线 |
| `pet/assistant/panel.py` | 纯文本发送先过同一个"取材单飞"闸门 | 纯文本路径原来直接 `return`，绕过闸门，旧附件回调可再派发一次 | 累计 `6563 / 924`（相对 HEAD）；本轮只把闸门前置，**行数仍 8052 / 预算 8102** |
| `pet/assistant/harness_session.py` | 额度与模型身份改为同一次文档快照；目录有该模型 `facts` 就用它，仅无 facts 时回退聊天配置；移除独立重读路径 | 真双源：`--model B` 会配上聊天配置里 A 的 `context_window`，窗口偏小提前 `context_overflow`、偏大被端点拒绝 | 未跟踪，无基线；`:814` 收判据、`:1006` 取快照 |
| `pet/island/fps.py` / `pet/island/fps_monitor.py` / `pet/island/dynamic_island.py` | 会话按采集目标复用、起停严格配对（含 start 失败 / 进程已退出 / 终止超时用 `logman` 补停）；最后一个岛隐藏或收细条后延迟 2 秒停采，期内恢复沿用活会话；改掉 `fps.py` 里"显示回来不重开会话"这句与行为不符的注释 | GitHub #456：每次 hover/隐藏/显示都销毁并重建 ETW 会话、无防抖、退出路径不配对；本机现场留有一个 Running 会话而对应 `PresentMon` 进程已不存在（seq=19 印证重建 19 次） | 累计 `15 / 17`、`163 / 101`、`161 / 46`（相对 HEAD） |

新增/更新的测试文件：`tests/test_harness_packaging.py`、`tests/test_assistant_harness_attachments.py`、`tests/test_assistant_queue_recall.py`、`tests/test_assistant_close_confirm_prepare_barrier.py`、`tests/test_fps_monitor.py`、`tests/test_island_fps_slot.py`、`tests/test_island_fps_integration.py`、`tests/test_harness_model_limits.py`。

### 明确没做的（避免被读成隐含待办）

- **写侧三键未改**：`pet/chat/ai_settings_page.py:816-823` 仍会用旧控件值回写 `model` / `context_window` / `max_output_tokens` 到聊天配置。读侧已优先连接目录，**用户可见的"模型 B 配 A 的窗口"已消除**；无目录 `facts` 的回退路径（旧聊天）仍可能继承过期额度。不做"停写"的理由：旧聊天仍依赖这些控件保存模型与窗口，直接停写会让编辑失效。已登记 `BACKLOG §14`，属 5.0 设置页重构范围。
- **`-SkipBuild` 两处死分支**（`build_onedir.ps1:475`/`:491`）保留未删：入口已拒绝该开关，分支不可达；删除会动构建主流程，风险高于收益。

## 性能分析

逐项回答稳态开销、新增路径成本与触发频率、有无新增系统调用/网络/磁盘/线程、内存是否增长。

### 1. 恢复口径（`recovery.rs`）

- **新增路径成本**：每次打开 store 多一次对坏后缀的 `all()` 遍历，代价是 k 次 `Option::is_none()` 判断，k ≤ `max_tail_rows` = **256**（`crates/pet-store/src/lib.rs:106`）。触发频率 = 每次打开数据库一次扫描，且**只在已检测到坏后缀时**才走这条分支（正常库 `first_bad` 为 `None`，根本不进该分支）。
- **净收益**：审计从第二事务改为同事务，截尾成功路径的 `commit`/fsync 次数 **2 → 1**。
- **系统调用/网络/线程/内存**：新增 0；无新分配（用的是已扫描行向量）。

### 2. 崩溃族夹具（`test_assistant_k6b1_crash.py`）

- **只影响测试期**，不进产品运行时。
- **实测**：同一子进程量测退出路径耗时，`os._exit` 稳定比 `os.kill(TerminateProcess)` 多 **4.4–5.5 ms**（三次独立量测，`k6b1-root-cause/probe-exit-duration*.log|.json`）；差额即 `ExitProcess` 独有的 DLL 去挂载。两支共付的约 20 ms 内核清地址空间地板不变。
- **稳定性**：交替 A/B（12 burner 全程有载）orig **3/120** vs 新支 **0/120**；standalone 侧 orig **1/90** vs 新支 **0/90**；累计新支 **210 次 0 AV**。合并单侧 Fisher **p = 0.1234，未显著**，且 C 段 orig 60 次 0 AV ⇒ AV 非平稳。**因此本报告不称"根因已定位"**，只称"消除了该退出路径上的用户态 teardown"。

### 3. 灵动岛 FPS 会话（`fps.py` / `fps_monitor.py`）

- **稳态开销**：不采集时**不新增线程**（与改前一致：`want(False)` 仍会停线程，只是会话对象按目标复用而非重建）。隐藏/收细条后新增一个 **2 秒**延迟停采定时器（QTimer，非线程），退订或退出时立即请求收口。
- **新建路径成本**：会话创建从"每次显示回来一次"降为"同目标一次"。现场证据 `seq=19`（重建 19 次）→ 回归用例 C 断言 **10 次可见性往返只开 1 场**。
- **系统调用**：同样的 start/stop 内核调用，次数随重建次数下降；新增 `logman` 补停只在"命令失败或超时"这条异常路径上触发（正常路径零新增进程）。
- **内存**：不再按往返次数累积内核会话对象；本机现场那个"Running 会话 + 进程不存在"的不配对形态是本次修复的直接对象。
- **未验证**：真实 ETW 会话是否随应用退出消失、以及上报里 55 GB 分页池的量级（本机实测该会话 buffer 64 KB、全机分页池 1.32 GB、仅 1 个残留会话，**无法归因到 55 GB**）。回归是**替身级**断言。

### 4. 模型额度来源（`harness_session.py`）

- **成本变化**：从"先读聊天配置定型额度、再读连接目录覆盖身份"（两次读取、两个来源）改为**一次文档快照**（`:1006`），**少一次配置读取**，无新增 IO。
- **线程/内存**：0 新增。

### 5. 打包入口（`build_onedir.ps1`）

- 纯构建期拒绝，**产品运行时零成本**。CI 未使用 `-SkipBuild`（已 grep `.github/workflows/`、`scripts/`），因此不改变既有流水线。

### 6. 产品侧四处（`harness_lane.py` / `queue_strip.py` / `panel.py`）

- 均无新增线程、无新增定时器、无新增磁盘写；`panel.py` 行数不变（8052 / 8102），改动是把既有闸门前置到纯文本分支。
- 附件回收多带的是**既有引用**，不复制字节。

## 实机运行记录

本机：Windows，Python 3.13.7 / PySide6 6.11.2，`QT_QPA_PLATFORM=offscreen`、`PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring`，`CARGO_BUILD_JOBS=2`。cargo 与 pytest **不并发**。

### 1. 定向回归（本轮改动直接覆盖的族）

```text
$ python -m pytest tests/test_assistant_k6b1_crash.py tests/test_assistant_harness_attachments.py \
    tests/test_assistant_queue_recall.py tests/test_assistant_close_confirm_prepare_barrier.py \
    tests/test_harness_packaging.py tests/test_ci_workflows.py -q
161 passed, 1 skipped in 39.65s        EXIT=0
```

```text
$ python -m pytest tests/test_fps_monitor.py tests/test_game_fps.py tests/test_game_fps_exit_teardown.py \
    tests/test_island_fps_slot.py tests/test_island_fps_integration.py tests/test_dynamic_island_revamp.py -q
229 passed in 27.77s                  EXIT=0
```

```text
$ python -m pytest tests/test_architecture.py -q
26 passed in 11.14s                   （含五个骨架文件的行预算守卫）
```

```text
$ python -m ruff check pet/ tests/ scripts/
All checks passed!
```

### 2. Rust 门（Harness 树）

```text
$ CARGO_BUILD_JOBS=2 cargo test -p pet-store --locked
... test result: ok. 12 passed ... （store_contract 段）
EXIT=0
三条新用例在位并通过：
  a_published_row_in_an_interleaved_bad_suffix_prevents_truncation ... ok
  a_failed_truncation_audit_rolls_back_deleted_rows ... ok
  a_fully_unpublished_bad_suffix_within_the_bound_is_truncated_and_audited ... ok
```

```text
$ cargo fmt --all -- --check          → 首次 rc=1（仅换行风格，2 个文件）→ cargo fmt --all → rc=0
$ cargo clippy --workspace --all-targets --locked -- -D warnings   → rc=0
$ cargo test --workspace --no-fail-fast --locked                   → rc=0，2729 passed / 0 failed，241 个 test target 全 ok
$ cargo run --locked -p xtask -- check                             → rc=0
$ cargo run --locked -p xtask -- generate --check                  → rc=0
```

### 3. 构建与产物（2026-11-30 实测）

| 项 | 实测 |
|---|---|
| Harness release | `CARGO_BUILD_JOBS=2 CARGO_TARGET_DIR=target/package RUSTFLAGS=-C target-feature=+crt-static cargo build --release --locked --bin pet-harness` → **exit 0，3m25s**；`target/package/release/pet-harness.exe` **28,531,712 B / mtime 11-30 09:15**，晚于最后一次 `crates/` 改动（11-29 23:39）；sha256 `46f31cd0…` |
| `gate --binary` | **exit 0**，`doctor.ok=true`、`harnessVersion=0.1.0`、`journalMode=wal`、`quickCheck=ok` |
| onedir `webm-chat`（最终版） | **exit 0，13m32s**；`[smoke]` DLL 链 OK、主窗 **17.0s** 出现、`--settings` **1.8s**；portable zip **373,634,079 B** |
| onedir `webm`（no-chat，最终版） | **exit 0，9m10s**；主窗 **8.2s**、`--settings` **1.9s**；`pet/chat` 与 `pet/assistant` 均不在产物内（**合法形态**，`EXCLUDED_IN_NO_CHAT`），module.toml **15** 份（17 − chat − assistant）；portable zip **365,671,151 B** |
| 产物内契约（chat 版） | `_internal/pet/assistant/harness_contracts/`（`__init__.py` / `_provenance.json` / `import-bundle.schema.json`）、`_internal/bin/pet-harness.manifest.json` 43,766 B、`_internal/bin/pet-harness.source-manifest.json` 900,326 B、`_internal/dsh-pet.source-manifest.json` 417,408 B、module.toml **17** 份 |
| `verify --app-dir` | chat 版 **exit 0**；no-chat 版 **exit 0** |
| `source_manifest verify` | `webm`（最后构建那份）：`ok=true, treeVerified=true, fileCount=2627, treeSha256=45ba1633…` ⇒ **0 多 / 0 少 / 0 改**。`webm-chat`（先构建）：只差 `packaging/build_variant.py` 一处——它是构建期按变体重写的 **17 字节**生成物（`build_onedir.ps1:633`），被后一次构建覆写，属**打包机制**而非源树漂移 |
| eval 三段 | `extract_schema --check` **rc=0**（6 files）；`eval.cli validate` **specCount 165 / staleCount 0 / ok true**；`refresh_plan --check` **upToDate true** |
| eval 测试 | **735 passed / 4 skipped / exit 0** |
| G5 · release 二进制 bundle 全链 | `a12-import-release.py --binary <package exe>` **SUMMARY PASS**（9 段）：dry-run `events=0 / blobsLanded=0`；apply `recordsImported=4 / eventsWritten=5 / blobsLanded=11`；幂等 `alreadyImported=True / eventsWritten=0`；`profile_mismatch`、`blob_missing`、`records_digest_mismatch`、`manifest_missing` 各自 **exit 3** 且 `events/import_records/import_bundles` 三表归零 |
| GUI 冒烟（最终版产物） | 隔离 APPDATA 启动：**新装形态 7 个分类**（`feature_activation` 为 null ⇒ 纯核心，页面不构建，正确）；显式启用 17 个模块后 **11 个分类**，「常规」「AI 与对话」「功能」三页逐一走通（API 列表 / Provider / API 地址 / 协议；生活·声音·智能·联动·系统分区与开关），**无空白页**；`保存并退出` 后进程正常退出；日志 `ModuleNotFoundError` / `Traceback` 计数 **0**。截图 `gui-smoke/shots/v2-01…v2-04`，mtime 11-30 15:32–15:33 |

**repin 是本轮必须做的一步（不是掩盖）**

`cargo test --workspace` 重建了 debug 二进制，导致 108 处 eval pin 失效（pinned `1ba6982e2ebe…` → actual `ec49829fd994…`）。按 `eval/tools/repin.py` 的口径，`binary-rebuild` 属于**必须显式 `--allow-binary` 的 recorded decision**，永不默认；本轮记录 **9 处移动**（`proof: binary-rebuild`，时间戳 `2026-11-30T09:30:14`）。变化来源就是我们自己跑的全量 Rust 门，可解释、有记录，不是"把未解释的变化变成绿"。

**仍未做 / 不能做（不得写成通过）**

- **肥鱼助手面板本身的点击走页**：隔离 APPDATA 是全新安装，`feature_activation` 为 `null` ⇒ 只给纯核心。显式启用 17 个模块重启后，日志给出 `chat 闸门: 构建能力=True 模块激活=True ⇒ enable_chat=True`——**证明 chat/assistant 真在包里且能加载**；但助手面板入口在桌宠右键菜单，而合成窗是**点击穿透**的（KimiCU 的坐标点击被判为命中 `Progman` 而拒绝），故未做真实进程内的助手面板走页。助手页视觉证据来自既有离屏渲染器 `scripts/render_assistant_ui.py`（输出到 `D:/dsh-pet-4.5/evidence/45/ui-shots/`），**离屏 ≠ 真实进程**。
- **旧数据迁移页**：全新安装没有旧数据，其入口可见性未在本次冒烟覆盖。
- 物理双屏 / mixed-DPI、真实本地模型、DSH 真实续跑与审批：见 §四。

### 3.1 恢复被 skip 掩盖的 41 条协议测试（2026-11-30，本轮最重要的测试发现）

**现象**：`ci-shards-final3.log`（上一轮"全绿"）里 `test_harness_client_stdio` 出现 **0 次**；本轮突然出现 33 次并集中报错 `no model backend: this launch names neither --provider nor --script`。

**根因（两层，都不是产品缺陷）**：
1. 这些文件顶部是 `pytestmark = skipif(harness_binary() is None)`。`locate_pet_harness()` 此前找不到可用二进制 ⇒ **整份文件被 skip**，而 `pytest -q` 不打印被 skip 的用例名，所以"绿"的日志里根本看不到它们。本轮构建 release 二进制后 locate 成功，测试第一次真跑。
2. 真跑即红的直接原因是 **A11 的刻意设计**：`crates/pet-harness/src/main.rs:1168-1180` 明确拒绝"既没有 `--provider` 也没有 `--script`"的启动——过去那个 stub 会冒充可用后端回答"the harness has no script configured"。**这是正确设计**。这些测试的启动 helper 少传了 backend。

**处置（只改测试的"怎么起"，不改"验什么"）**：给 9 个文件各自的启动入口补最小 `--script` 后端；`test_harness_model_limits.py` 那条把"端点/协议/凭据不同"也当串模型的过严用例，拆成「真串模型（忽略旧额度）」与「同模型换连接（仍采用）」两条——因为**窗口是模型事实，与连哪条线无关**。

**结果**：11 个文件 **132 passed**（stdio 15 / history 14 / connection 9 / arbitration 13 / goal 3 / liveness 2 / memory 12 / wiring 25 / sessions 10 / history_window 2 / model_limits 27）。

**为什么必须写进报告**：此前所有"全量绿"的结论都不包含这批测试。它们覆盖的是 harness client 的真实 stdio 握手、历史窗口分页、连接仲裁与重连、durable 投影一致性——**Harness 内核质量最核心的那一层协议**，在本机从未被执行过。现在它们真跑了。



### 4. 本报告不声称的部分

- **产品全量门**：已在最终树上跑通（第 5 轮）——四片 **5239 / 5105 / 4732 / 5696**（合计 **20775 passed**）、skipped 5/11/9/5（合计 30）、**0 failed**，隔离族（k6b1）3 条逐条独立进程通过，脚本自报「全部 4 个分片与 1 个隔离族通过」，exit 0。此前第 1 轮 exit 1（三个失败：pid 复用断言 / e2e 基线未登记 / citation 数据串，均已修），第 4 轮 exit 1（35 failed：见 §3.1 的 skip 掩盖与额度核对过严，均已修）。
- **物理双屏 / mixed-DPI**：本机单屏，**无任何证据**。只能写"开关默认关、单屏路径与纯函数已测"。
- **真实本地模型**：**已验**（2026-11-30 17:57）。用本机 Ollama 的 `qwen2.5:0.5b`（398 MB）经产品自己的启动路径跑通一轮：`HarnessSupervisor.acquire(--provider openai_chat --base-url http://127.0.0.1:11434/v1 --auth-mode none --context-window 32768)` → 事件链 `context_projection` 记录 `endpoint=http://127.0.0.1:11434/v1`、`model=qwen2.5:0.5b`、`provider=openai-compatible:…`；`model_message` 为真实回复（783 B）；`verification_evidence` 通过；`turn_terminal = completed / completed_verified`；整轮 **1.7 s**（09:57:40.500 → 09:57:42.194）。**仍是模型能力问题**：0.5 B 的模型对中文提示答非所问（回了英文 Git 建议），这只说明链路通、不说明模型好用。
- **DSH 真实 session 续跑、真实审批 latch**：未验；`369 passed` 无日志承载，不得引用。已验的只有 CLI 形状、一次 headless `local ok`、桥事件真写真消费、monitor 在线→离线→重启在线。
- **#456 的真实 ETW 释放**：**两半都已验证**（2026-11-30 18:05，部署版实机）。
  ① **启动期清理**：`WARNING 帧率采集：清理 1 个残留 ETW 会话（异常退出留下的）：dsh-pet-fps-27592-19-…` —— 正是旧版本异常退出留下的那个残留。
  ② **停采时配对关闭**：对运行中的实例发 `CloseMainWindow`（进程按既定行为不退出），`logman query -ets` 里 `dsh-pet-fps-30360-…` **当场消失**（AFTER 为空），而旧版本正是这一步会留下残留。
  ③ **量化**：该实例 2 小时内开过 **44 次**会话（7 个目标：Kimi 17、msedge 10、MuMuNxDevice 9、QQ 5…），**全部关掉、零残留**。
  **已知限制（不写成缺陷）**：会话名只记"上一次命名的目标"，因此 A→B→A 的前台切换会重建会话。用户切窗口本来就换了目标，重建是合理的；真正的病（只开会、不配对关）已消除。
