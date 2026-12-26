# 4.5.0 收口报告（2026-10-31）

> 基线：`f999d77a` + 当前未提交工作树。**本批没有做任何 git 写操作**，没有 push、tag、Release 或远端 PR 动作。
> 指纹：`.scratch/45-freeze/worktree-fingerprint-final.json`（433 个被修改/未跟踪文件，逐文件 sha256）；`git-status-final.txt` 同目录。
> 一句话：**本地可执行的 4.5.0 收口项已完成并通过当前指纹的全量、ruff、diff 检查与 Windows 双变体实包**；剩余的是真实 provider/部署版验收、安装器与其它平台，以及明确登记的外部/产品项。

## 一、修改文件说明：本轮真正修好的东西

### 1. 助手三处 P0

- **附件正文进自动记忆提炼**：`ProviderConfig.memory_extract_text` 由装配侧注入“用户看得见的原话”；附件正文、图片 base64、工具输出不再进提炼。参数名从 `memory_text` 改成 `memory_extract_text`，避免与 prompt 注入守卫混淆。
- **附件预处理占 GUI 线程**：助手与普通 AI 对话都改为“GUI 快照 → 短命 worker → 排队信号 → GUI 派发”；GUI 最长阻塞从 300–366 ms 降到约 21 ms，等待期间事件循环与桌宠心跳继续。
- **计划卡“开始执行”不执行**：批准后自动派发后续回合，用户消息为“按已批准计划开始执行。”；忙时排队到收口后兑现，幂等三层。

### 2. 已有内核接到真实入口

- **会话全文检索**：搜索框现在能搜正文，结果带标题/时间/角色/片段，点击真的打开会话并滚到命中；查询在 worker、可取消、迟到结果按令牌丢弃。
- **任务中心**：当前回合真实登记到 `JobRegistry`，任务记录页显示活动任务、进度与停止；无活动时整块隐藏，终态结算一次，孤儿 running 显示“已中断”。
- **助手看屏**：`screen_ocr/screen_look` 真正进入助手工具面；抓屏经 GUI marshal，非助手/无 QApplication/无屏幕时降级。
- **AI 对话附件异步 + 记忆隐私**：普通 AI 窗同一套异步取材；本轮连同记忆提炼隐私一起修。

### 3. 写授权三档端到端

- `chat_agent_write_trust_mode` 成为真实持久键：出厂 `always`（保持既有用户行为）、可选 `workspace` / `confirm`；缺键取出厂默认、脏值/读失败取最严。
- 11 个写工具过同一层；`fs_undo` 明确豁免；无确认面（定时任务/headless）fail-closed。
- 助手面板有真实写确认卡（默认/Esc 都是“不允许”，只有真实鼠标按下才算允许）；设置页只有一处三态入口。
- 本轮另修两条生命周期泄漏：`JobRegistry` 的 bound method 改弱回调；`WriteConfirmBridge.cancel()` 清掉 `parent_provider` / `tier_provider`。

### 4. 设置与 issue 收口

- 周期气泡朗读补齐默认、每宠作用域、reload 与一行设置；两个零读点的节日设置撤除可见承诺、保留配置兼容。
- issue #409（启动给永不接受焦点的合成窗请求激活）、#407（WSL bash 启动器）、#410（子进程编码）、#406 剩余 stat 桩。
- #367 气泡独立鼠标穿透（Windows `WS_EX_TRANSPARENT`，默认关，交互气泡自动撤位）；#370 经典窗角色别名；#369 P1 前台是本进程时元数据留空。
- 为守住骨架，`overlay_shell.py` 的注入拆到 `pet/bubble_click_through.py`，`modern_settings_dialog.py` 的保存写回拆到 `settings_pet_controls.write_bubble_click_through`；预算未抬。

### 5. 构建链

- 默认构建不再被自己的瘦身白名单拒绝：QtPdf 从“无条件删除”改为“包里有 Python 绑定才整套保留”；闭包检查未被删除或降级。
- 补全 PyInstaller `$lazySeamHidden`：覆盖 `pet/assistant/panel.py` 全部 15 个 `lazy_module` 目标（含 `jobs` / `jobs_ui`）与 `context_menus.modern`；新增 `tests/test_onedir_lazy_imports.py` 做静态对账。
- 构建 smoke 现在会按窗口标题否决 PyInstaller 错误框；`.ps1` 的 UTF-8 BOM 有守卫并在编辑后恢复。

## 二、最终验证（当前指纹）

### 性能分析

本轮没有用形容词替代数字：全量实测 **3100.60 s**；Chat 构建 **34m45s**、No-Chat **31m52s**；
slim 分别删除 **123 文件 / 75.85 MB** 与 **125 文件 / 80.29 MB**；smoke 主窗/设置窗分别
**8.4/3.3 s** 与 **5.8/2.7 s**；默认写档位 `always` 下授权判定与普通写工具增量见
`PR-REPORT-4.5-WRITE-TRUST-E2E-2026-10-31.md`（一次判定 63.1 µs，`fs_write` 增量 365 µs）；
检索热态中位 48.0 ms、GUI 最长未跑事件循环 9.96–19.49 ms；附件取材 GUI 最长阻塞约 21 ms
（改前 300–366 ms）。这些数字的样本、环境与命令在各批报告里，本文不复述完整表。

### 2.1 全量

```text
QT_QPA_PLATFORM=offscreen python -m pytest -q -rs -p no:cacheprovider tests
15223 passed, 18 skipped, 3137 warnings in 3100.60s (0:51:40)
EXIT=0
```

日志：`.scratch/full-suite-final5.log`；收集数 **15241**，收集数 − 18 skip = 15223 通过。
18 条 skip 都是环境/平台原因（符号链接权限、macOS/Cocoa、Windows 无 `tzset`、真实声卡等），原文在日志。
首轮曾 4 红、次轮 1 红/2 红，处理记录在 `full-suite-final*.log`；最终没有产品回归残留。

`ruff check pet/ tests/` 全绿；`git diff --check` exit 0；`tests/test_architecture.py` 五个骨架预算全绿。

### 2.2 Windows 双变体实包

| 项 | Chat | No-Chat |
|---|---|---|
| 构建 exit / 耗时 | **0** / 34m45s | **0** / 31m52s |
| onedir 体积 | 1937 MiB | 1931 MiB |
| portable zip | 1,748,418,031 B / `ead2af84d4c0…` | 1,743,700,081 B / `54800b0009f1…` |
| exe sha256 | `c1800be6d505…` | `cd800fb9838e…` |
| 冻结模块 | 3172 | 3066 |
| slim | 123 文件 / 75.85 MB | 125 文件 / 80.29 MB |
| smoke 主窗 / 设置窗 | 8.4 s / 3.3 s | 5.8 s / 2.7 s |

- Chat 包模块图含全部 15 个 `pet.assistant.*` 惰性目标 + `pet.context_menus.modern`；No-Chat 不含任何 `pet.assistant`，仍带 `context_menus.modern`。
- QtPdf 三件套：Chat 保留 `QtPdf.pyd` / `Qt6Pdf.dll` / `qpdf.dll`；No-Chat 三者全不带。
- 构建日志：`.scratch/build45-slimfix/final-build-chat.log` / `final-build-nochat.log`。
- **没有 setup.exe**：本机未安装 Inno Setup，ISCC 不存在；macOS/Linux 未构建。

### 实机运行记录

Windows 11 / Python 3.13.7：默认双变体实际构建、主窗/设置窗 smoke、写授权 16 张真机截图与
检索/任务中心 15 张截图的命令与原始输出见
`docs/PR-REPORT-4.5-BUILD-SLIM-2026-10-31.md` §八、`PR-REPORT-4.5-WRITE-TRUST-E2E-2026-10-31.md`
§三、`PR-REPORT-4.5-SEARCH-JOBS-UI-2026-10-31.md` §实机。`python -m pet` 未运行，真实 provider
与部署版旅程仍未验证（见第三节）。

### 2.3 UI 真机证据

- 写授权：`QT_QPA_PLATFORM=windows python tools/write_trust_shot.py` 现场重跑 16 张，三档 × 三宽度 + 真面板滚动 + 三张确认卡；逐张看过。遮罩/默认按钮/状态行正常。
- 检索/任务中心：`.scratch/assistant-45-search-jobs/capture.py` 重跑，命中/无结果/活动/空闲态截图；任务页顶部“仍在运行”重复文案已去掉。
- 气泡穿透：Windows 探针读到 `exstyle_enabled=0x80800a8`（WS_EX_TRANSPARENT 0x20 置位）、`WindowFromPoint` 落到下层窗口；交互气泡时透明位被撤、按钮可点。

## 三、仍未完成/未验证（不许说成全做完了）

1. **真实 provider / 部署版助手旅程**：没有当前代码指纹上的真实模型端到端（计划、全文检索、任务中心、看屏、写确认、附件）；`python -m pet` 全程未跑。打包 smoke 只证明主窗/设置窗能起。
2. **安装器与升级保留**：没有 setup.exe、安装态、升级保留、用户素材不夹带验证。
3. **平台**：macOS/Linux 未构建、未真 GUI；**Android 仍是独立的 0.2.1 测试线**，不是 4.5 桌面附件。
4. **真机边界**：混合 DPI 双屏、真实拖放 OLE、真实剪贴板图片、真实 IME、真声卡、OBS 捕获、真人鼠标点写确认，都没有本轮真机证据。
5. **写授权**：默认仍是 `always`（保持既有用户行为）；`write-trust.jsonl` 仍不落（默认档每次写会白加 `fsync`，无读侧消费者）；非 Windows 只看得到置灰说明。
6. **CPU**：默认单宠 ≤10% 单核仍未达成；预缩放/素材架构仍是独立专项，**没有恢复 blocked goal**。
7. **issue/PR 剩余**：`#373/#378` 需素材/复现信息；`#116/#244/#286` 信息不足；`#344` 单段试听未做；`#406` 无 Python 3.14 实机；PR #236/#363/#351/#346 等未在当前树适配，`#265/#298/#341/#355` 已被覆盖不重复合入，`#245/#232/#156` 不适合原样合并。所有远端动作均未做。
8. **测试噪声**：全量仍有 3137 warnings，其中 `HTTPResponse.fp` 的 unraisable 警告是既有测试资源清理问题，未在本批收口；不影响 exit 0。

## 四、下一步（按优先级）

1. **真实 provider + 部署版验收**：用当前构建做「计划→执行→全文检索→任务中心→看屏→写确认→附件」一条完整旅程，记录模型、端点、截图/日志；这是 4.5 发布前最后一块代码外证据。
2. **安装器**：准备 Inno Setup 环境，编译 setup.exe，验安装/升级/卸载与用户 `characters/` 素材保留。
3. **真机清单**：拖放、剪贴板图片、中文 IME、混合 DPI 双屏、真实声卡/播放器/Agent 桥；macOS/Linux 单独排期，不冒充已验证。
4. **issue/PR 分诊收尾**：先处理可本地复现的小项，需要素材或外部环境的单独登记；不拿“已覆盖”当“已关闭”。
5. **CPU 与素材架构**：单独立项，先做预缩放素材的像素/体积/内存 A/B；在用户明确 `/goal resume` 前不恢复 blocked goal。
6. **发布动作**：仍只准备本地材料；`update.json`、Release 正文、tag/push 都要用户明确点头。
