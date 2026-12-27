# 肥鱼助手第四版整界面 + Word 附件读取（4.5.0 收尾，2026-10-25）

> 基线：`f999d77a`（本地 `main`）
> 分支：`main`（工作树交付，**未提交 / 未 push**）
> 范围：18 个既有文件修改（含 `docs/INDEX.md`）+ 本报告 1 个新增
> 关联：第三版视觉报告 [`PR-REPORT-45-ASSISTANT-TRUST-UI-2026-10-25.md`](PR-REPORT-45-ASSISTANT-TRUST-UI-2026-10-25.md)

## 一、核心特性

第四版把助手从“工作单后台”改成“一只会干活的桌宠”，同时补上用户实测缺失的 Word 读取：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 图标原生灰蓝视觉 | 从 `assets/icon-preview.png` 实际取色收敛；撤掉 `#4F7BFF` 高饱和亮蓝，确认框也统一到同一套令牌 |
| 2 | 消息去工作单化 | 删除水线、每轮状态签、角色名重复、每轮用时、失败卡右上的泛化 `⋯`；助手变成头像 + 普通正文 |
| 3 | 轻量空态 | 64px 桌宠图标 + 20px 标题 + 三行纵向建议；不再用三张营销卡 |
| 4 | 输入区为视觉主角 | 52–120px 自动增高（含自动换行）、明确的附件按钮、拖入状态行提示、失败不清空输入 |
| 5 | 侧栏与设置重排 | 固定「会话」标题、低强调新对话、会话行单行省略；设置抽屉去掉第二层浅色瓦片，页脚不透明，警告与按钮拉开 |
| 6 | Word `.docx` 真读取 | 标准库 OOXML 解析，支持 Transitional/Strict、`w:tab`/`w:br`/`w:cr`；损坏/加密/空正文明确拒绝 |
| 7 | 附件预算与缓存 | 文本与 Word 共用 20 万字符预算；同一文件（路径+mtime+size+预算）只解析一次，缓存最多 20 项 |
| 8 | 发送前一致性 | 助手发送前重新校验；校验后文件被删/改坏/变长时本地拦下并保留输入，不把“读取失败”当正文送给模型 |

**红线 / 不变量**：Agent 工具、权限、审计、会话落盘、授权档位、no-chat 构建与既有会话管理行为不变；没有新增配置键。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/assistant/theme.py` | +62 / −59 | 图标原生灰蓝令牌；`BODY_PX=14`、`RAIL_TITLE_PX=13`；失败浅底 `FAIL_SURFACE`；HOVER/PRESSED/HALO 从当前主色派生；操作行 28px、输入区上限 120px |
| `pet/assistant/assistant_styles.qss` | +102 / −113 | 删除水线/状态签/角色名/用时样式；空态改建议行；助手正文无卡；失败详情白底块；输入区可增高+附件/拖放态；设置页脚不透明 |
| `pet/assistant/cards.py` | +131 / −390 | 删除 `WaterLine`、`STATE_TAGS`、每轮用时控件；头像移出卡外；轻量操作行；`SuggestionRow` 替代三卡；失败详情与操作行显隐；恢复路径与实时路径一致 |
| `pet/assistant/chrome.py` | +4 / −4 | 侧栏标题字号改用 `RAIL_TITLE_PX`；注释从意图卡改为建议行 |
| `pet/assistant/panel.py` | +131 / −25 | 打开即聚焦输入区；附件按钮；多行自动增高（含 viewport resize）；直接拖输入框反馈；发送前严格校验；设置页脚背景与文案提示；移除无信息量副标题 |
| `pet/assistant/settings.py` | +15 / −15 | 设置分组去瓦片；行高 56；页脚间距 12；更新过期注释 |
| `pet/chat/attachments.py` | +184 / −14 | `.docx` 流式提取、Strict OOXML、tab/换行、异常归一化、精确预算边界、LRU 缓存、文件大小/XML 上限 |
| `pet/chat/attachment_tray.py` | +86 / −11 | 严格取材；发送前 `validation_problems()`；`drop_active` 信号；文件类型图标；人类可读大小 |
| `pet/chat/exec_confirm.py` | +19 / −19 | 确认框颜色统一到灰蓝令牌（行为、焦点、nonce、授权逻辑未动） |
| `pet/chat/widgets.py` | +6 / −5 | 聊天窗转发 strict 参数；文件选择器声明 `.docx` |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_assistant_panel.py` | +130 / −164 | 旧工作单断言改写为第四版合同；输入区多行/自动换行增高；建议行；侧栏标题；恢复态 |
| `tests/test_assistant_visual_tokens.py` | +91 / −96 | 新色板/失败浅底/旧亮蓝 RGBA 守卫；水线与状态签反向守卫；失败操作行隐藏；恢复态 |
| `tests/test_assistant_attachments.py` | +104 / −6 | Word 正文、坏 Word、发送前文件消失、校验/取材竞态、直接拖输入框反馈、附件按钮 |
| `tests/test_chat_attachments.py` | +219 / −3 | Word 预算跨批、精确边界、Strict OOXML、tab/换行、坏编码、10 文档缓存调用链、严格取材 |
| `tests/test_assistant_settings.py` | +4 / −4 | 组标题 13/600；行高 56；页脚间距 12 |
| `tests/test_agent_exec_confirm_ui.py` | +5 / −5 | 确认框新色值断言 |

### 文档

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md` | +6 / −1 | 标注第三版视觉已被第四版 SPEC 取代，避免旧色值被继续施工 |
| `.scratch/assistant-redesign/SPEC.md` | 未入库 | 第四版设计合同；作废水线/状态签/三行交付语/三卡空态 |
| `.scratch/assistant-surface-v2/capture_surface.py` | 未入库 | 适配建议行、附件/拖放截图、移除旧卡头用时夹具 |
| `docs/PR-REPORT-45-ASSISTANT-UI-V4-2026-10-25.md` | 新增 | 本报告 |
| `docs/INDEX.md` | +1 | 登记本报告 |

## 三、实现要点

- **删除优先**：先拆掉工作单语言，再统一视觉；没有用新装饰替换旧装饰。水线、状态签、角色名、每轮用时、三张意图卡整块退场，`tests/test_assistant_visual_tokens.py` 有反向守卫。
- **消息结构**：助手头像 28px 在正文左侧，正文无底色/无描边；失败才是淡红块，原因用 `FAIL_TEXT`，说明与详情保持中性；失败/停下隐藏泛化 `⋯`，无工具步骤时操作行不占位。
- **输入区**：`QFontMetrics.boundingRect` 按当前视口宽度量自动换行高度，监听输入视口 resize；拖放从面板级和输入框级两个入口都发 `drop_active`，状态行临时显示“松开以添加文件”，投放/离开后只在提示仍存在时还原。
- **Word 提取**：`zipfile` + `ElementTree.iterparse` 流式读取 `word/document.xml`；接受 Transitional/Strict 两种命名空间；`w:t`/`w:tab`/`w:br`/`w:cr` 按文档顺序收进段落。只在“再加下一段会超预算”时截断，刚好等于预算不误报截断；`limit=0` 返回 `("", True)`。
- **异常与资源边界**：ZIP/XML/编码/解压异常（含 `zlib.error`、`EOFError`）统一转成 `AttachmentContentError`；单 Word ≤20MB、正文 XML ≤4MiB；缓存键含 mtime/size，正常保存换键，同尺寸且保持时间戳的替换无法识别（明确已知限制）。
- **严格发送**：助手先 `validation_problems()`，再以 `attachment_prompt(strict=True)` / `image_payloads(strict=True)` 取材；任一失败在本地提示并保留输入，不提交模型请求。普通 AI 聊天窗保留非 strict 的旧兼容行为。

## 四、性能分析

环境：Windows 11 / Python 3.13.7 / PySide6，本机同一进程直接计时。

| 指标 | 实测 | 归属 |
|---|---:|---|
| `AssistantBubble` 构造+finish，p50 / p95（n=30） | **2.39 / 2.98 ms** | 每条消息一次 |
| `AssistantEmptyState` 构造，p50 / p95（n=30） | **2.05 / 2.70 ms** | 每次打开面板一次 |
| `AssistantPanel` 构造，p50 / p95（n=15） | **24.36 / 26.31 ms** | 打开面板一次 |
| 输入区高度计算，p50 / p95（n=500，300 段长文） | **0.67 / 0.76 ms** | 每次按键一次（只量前 4000 字符） |
| 真实桌面简历 `.docx` 首次提取 | **21.12 ms**（另一次样本 13.95 ms） | 添加/发送首次各一次，之后命中缓存 |
| 同一 `.docx` 缓存命中 | **0.56 ms** | 校验→发送第二次取材 |
| 200,000 字符合成 Word 提取 | **39.57 ms** | 单次上限附近 |
| 12 MiB 富节点正文 XML | **650 ms → 被 4 MiB 上限拒绝** | 不可接受的 GUI 阻塞输入 |

**结论**：
1. 稳态没有新增线程、网络、周期定时器；缓存只在用户实际添加 Word 时填充，最多 20 项。
2. 新增路径成本集中在打开面板（约 24 ms，一次性）与输入区每次按键（约 0.7 ms）。Word 首次 14–21 ms，命中缓存 0.56 ms；200k 字符合成文档约 40 ms。
3. 新增系统调用：Word 添加时一次 ZIP 读取 + 缓存后 stat；没有新增网络/磁盘轮询。
4. 内存：消息对象与空态构造量级未变；Word 缓存有界（20 项，每项 ≤200001 字符）。4 MiB XML 上限是同步解析的最坏输入闸，**不是**已实测的 200ms 保证；网络盘/慢盘读取不在这个上限的保护范围内。

## 五、实机运行记录

- **本机部署**：`D:/dsh-pet` 已替换为本次 webm-chat 构建；旧目录整体改名 `D:/dsh-pet-45-v4prev`，用户配置 `%APPDATA%/dsh-pet-standalone` 未动。
- **启动**：部署版 `dsh-pet-standalone-webm-chat.exe` 启动成功（PID 33976），WGC 截图中三只桌宠 + 灵动岛均正常渲染；主进程工作集约 207 MB（三只宠）。
- **打包内容**：`archive_viewer -r` 确认产物包含 `pet.assistant.*` 全量模块、`pet.chat.attachments`、`pet.chat.exec_confirm`；`_internal/pet/assistant/assistant_styles.qss` 存在且与源码 SHA-256 **完全一致**（`b9a34aa5170db22b70ca6c58156c72e882251af3a2ad6419a6e42d7d528bf808`）；`_internal/assets/icon.ico` 存在。
- **部署版设置页**：`--settings --settings-page 功能` 打开真实设置进程（PID 36288），无障碍树读到「肥鱼助手」卡片 `checked=on`；截图见本机操作记录。确认后已关闭该设置进程，主桌宠保留运行。
- **真实渲染截图**：`python .scratch/assistant-surface-v2/capture_surface.py .scratch/assistant-surface-v4-final`（真 Windows QPA，非 offscreen）出 **52 张全尺寸 + 10 张 50% 缩图**，覆盖空态/hover/focus/消息/执行中/失败/详情/长文/会话/搜索/在跑/改名/删除确认/设置/展开/未保存/执行确认/免确认徽标/任务记录/空任务记录/附件/拖放态。
- **Word 真实文件**：桌面真实简历 `.docx` 提取成功（不记录正文，仅记录规模：约 1,571 字符）；损坏/加密/空正文在临时样本上均被明确拒绝。
- **没做成的**：用真实鼠标从右键菜单点进部署版「肥鱼助手」面板这一步 **本轮仍未走通**。Computer Use 输入被另一会话长期占用（`computer_use_busy`），窗口消息方式的右键也未打开菜单；因此部署版面板的**打开动作**未验，面板本身的视觉证据来自同一源码 + 真实 Windows QPA 的 62 张截图，**不冒充冻结包内的点击证据**。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | **All checks passed** |
| 空白/换行 | `git diff --check` | 干净（仅既有 LF/CRLF 提示） |
| 相关族 | 20 个助手/聊天/授权测试文件 | **634 passed, 1 skipped** |
| 附件族（最终新增后） | `tests/test_chat_attachments.py` | **31 passed** |
| 全量 | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider` | **11764 passed, 17 skipped, 0 failed**（2498.75 s） |
| 双变体构建 | `build_onedir.ps1 -Variant webm-chat/-Variant webm -SkipZip` | 两个变体均成功；webm-chat 3118 frozen modules、no-chat 3057；主窗/设置窗 smoke 均出现；DLL 链、中文编码、PresentMon、RapidOCR、TTS 全过 |
| 部署包模块 | `archive_viewer -r -b` | `pet.assistant.*` 与附件/确认模块齐全 |
| 部署包样式 | SHA-256 对比源码 QSS | 一致 |

**审查链**：
- UI 独立盲审（ops5.5）第一轮列 P0/P1；修正后第二轮 **通过**，残余仅为非阻断的会话标题截断、任务记录空态居中、代码等宽字的 ClearType 边缘色。
- 代码审查（astra）第一、二轮找出真实问题（Word 预算跨批漏计、异常逃逸、缓存容量 8<10、严格取材未拒绝超预算、恢复态操作行不一致）；逐条修复后最终轮 **通过**。

## 七、已知限制与后续

1. **部署版面板点击未验**：computer-use 输入繁忙；需用户右键「肥鱼助手」亲手点一次。打包模块/QSS/设置开关已有独立证据。
2. **同步文档解析**：4 MiB XML 上限把最坏成本压在一次性路径，但没有工作线程；网络盘慢读仍可能造成一次可感知停顿。真实简历 14–21 ms，200k 字符合成 40 ms。
3. **缓存身份**：路径+mtime+size，不读内容哈希；同尺寸且刻意保留时间戳的替换无法识别。
4. **AI 聊天窗**：保留非 strict 的旧附件取材行为（失败写进正文）；严格拦截只接在助手侧。
5. 真 provider、真模型读 Word、混合 DPI 双屏、macOS/Linux 未验。
6. 本轮未提交、未 push、未开 PR、未打 tag/Release。

## 八、风险与回滚

- 部署回滚：删除/改名当前 `D:/dsh-pet`，把 `D:/dsh-pet-45-v4prev` 改回 `D:/dsh-pet`；用户配置目录未动。
- 代码回滚：基线 `f999d77a`，工作树未提交；恢复基线文件即可，无配置迁移、无落盘格式变更。
- 失败隔离：Word 解析失败在添加时拒绝、发送前再次校验；任何异常都回成用户看得见的原因，不静默改写成成功。
