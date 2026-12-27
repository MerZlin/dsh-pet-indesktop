# 4.5.0 助手看屏：把 `screen_ocr` / `screen_look` 真正接进助手回合

> **基线**：本工作树 `D:/dsh-pet-wt-pipe` **没有 `.git`**，基线是开工前对 4 个将改/相邻
> 文件的逐字节快照（`turn.py` md5 `b1e53bd0f5edee3e95d70bcbff68d5a5`、
> `screen_access.py` `1757c6ab…`、`agent_screen.py` `0fc4051d…`），增删行数由
> `git diff --no-index --numstat` 对快照数出。
> **分支**：`dsh-pet-wt-pipe`（写管线）　**日期**：2026-10-31
> **范围**：5 个文件（实现 2、测试 1、文档 2）
> **关联**：`docs/PR-REPORT-4.5-P0-ASSISTANT-2026-10-31.md`（同一批助手回合装配）、
> `docs/PR-REPORT-MIRROR-WIRING-2026-10-31.md`（同一面板的"接了但没人调"教训）

## 一、核心特性

**问题**：`pet/chat/agent_tools.py::build_agent_runtime(..., screen_access=None)` 从
v1-alpha 起就支持注入抓屏适配器，`pet/chat/agent_screen.py::screen_tools` 也按
`runtime.screen_access` 决定挂不挂工具——但助手回合的装配
（`pet/assistant/turn.py::prepare_turn`）**一个参数都没传**，于是 `screen_ocr`/
`screen_look` 在助手工具面上**根本不存在**：用户说"看看我屏幕"，模型手里没有这个
工具，`agent_screen` 那整套（GUI marshal 抓屏、隐藏自家窗口、每回合抓屏上限、视觉
路由、审计只记区域）全部是死代码。

**用户看到的变化**：助手回合的工具面里真的出现 `screen_ocr`（本地 OCR，不联网）与
`screen_look`（vision 模块激活且视觉路由可用时才出现），回合里可以真的读屏一次。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 助手回合注入抓屏适配器 | 在 GUI 线程现造一个 `AssistantScreenAccess`（继承 `QtScreenAccess`），交给 `build_agent_runtime`；只有助手回合注入 |
| 2 | 装配不到时明确缺席 | 没有 QApplication / 不在 GUI 线程 / 工厂异常 ⇒ 不注入（一个屏幕工具都不挂）+ 一行原因日志 |
| 3 | 屏幕不可用 / OCR 引擎缺失 | 工具照挂，一次调用返回一句人话 + 已知原因码（`screen_capture_failed` / `screen_ocr_unavailable`），不静默成功 |
| 4 | 回合内生命期 | 一个回合一个实例、无父对象、无模块级表/单例；回合收口随运行环境释放；释放后的迟到调用可读拒绝 |

**红线 / 不变量**：① 抓屏只在 GUI 线程发生（适配器只在 GUI 线程创建，抓帧经
`_GuiInvoker` 的 `BlockingQueuedConnection` 投回 GUI 线程）；② 不新增任何偏好键、
不扩大读屏权限（本模块不读配置，`screen_look` 仍由既有的
`agent_screen.vision_ready` 门控）；③ 普通 AI / 角色扮演 / 调度器 / 测试的既有装配点
**逐调用不变**（`build_agent_runtime` 的默认值仍是 `None`）；④ 既有断言一条未删、
一条未改写。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/screen.py` | 新文件 **+156 / −0** | 助手侧的**工厂与生命周期**，不复制抓屏逻辑：`gui_unavailable_reason(app)` 先判「进程里有没有 QGuiApplication / 现在是不是 GUI 线程」，判不过返回原因码；`build_screen_access(**seams)` 造 `AssistantScreenAccess`（继承 `QtScreenAccess`，四类注入面 `hider_factory`/`grabber`/`screen_getter`/`settler` 原样透传）；`close()` 清掉注入面（不再握窗口/屏幕引用）并让后续 `marshal`/`capture` 抛可读的 `ScreenCaptureError("这一回合已经结束，屏幕感知已释放")`；`release(access)` 是收口路径上的容错包装（无 `close` 的对象、抛异常都只记日志）。**刻意不挂父对象**：父对象会把这个 QObject 跳板挂进长命对象树，于是"每回合一个、越攒越多"。 |
| `pet/assistant/turn.py` | **+41 / −1** | ① `_screen_access_for_turn(is_assistant_session)`：非助手会话直接 `None`（一行早返回，实测 0.20 µs），助手会话走工厂、异常只警告不阻断回合；② `_release_screen_access(access)`：工具总开关关掉（`runtime is None`）时显式收口，不靠"反正会被回收"；③ 装配点：`build_agent_runtime(..., screen_access=screen_access)` + 那段 6 行说明（为什么这里是唯一注入点、生命期归运行环境）。**新增参数在既有调用位置之后，其余关键字一个没动。** |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_screen_wiring.py` | 新文件 **+412 / −0**（20 条） | ① 装配面（有/无适配器、默认运行环境、非助手会话、vision 未激活、无 QApplication / 非 GUI 应用对象 / worker 线程、无新增线程与 QTimer）；② 线程（worker 线程发起的 `screen_ocr`，grabber 落在 GUI 线程）；③ 顺序（隐藏→等帧→抓屏→还原；抓屏失败也还原）；④ 降级（OCR 引擎缺席、屏幕取不到、grabber 抛异常的三种可读失败）；⑤ 生命期（两回合互不共享适配器与抓屏额度、`close()` 后迟到调用可读拒绝、丢下运行环境后适配器与 QObject 跳板一起被回收、工具关闭时不残留）。全部用假 `grabber`/`hider`/`screen`/`settler`，**不抓真实屏幕**。 |

### 未改动（刻意，附证据）

| 文件 | 证据 |
|---|---|
| `pet/assistant/panel.py`、`pet/config.py`、`pet/chat/widgets.py`、`pet/chat/legacy_widgets.py` | 禁改清单；mtime 分别为 14:02、14:23、10-29 18:19、10-28 10:42，均早于本批开工（14:32） |
| `pet/chat/screen_access.py`、`pet/chat/agent_screen.py` | 核对后**不需要小修**（`QtScreenAccess` 的 `parent=None` 与四类注入面、`screen_tools` 的 `getattr(runtime,"screen_access",None)` 判据都正好够用）；md5 与开工前快照逐字节相同（`1757c6ab…` / `0fc4051d…`） |
| `pet/chat/agent_tools.py` | `build_agent_runtime` 早已有 `screen_access` 参数与 `vision_ready` 门控，本批只消费不修改 |

## 三、实现要点

1. **注入点唯一**：`prepare_turn` 的装配段。面板（禁改）不需要知道这件事存在；
   未来若要换成长命适配器，只需改 `_screen_access_for_turn` 一处。
2. **线程纪律**：抓屏器内部是 `_GuiInvoker`（`QObject`），跨线程投递靠**线程亲和性**
   ——在 worker 线程造出来就是一个"投不回 GUI 线程"的哑弹。所以工厂先判
   `QThread.currentThread() != app.thread()`，判不过就**不造**（不是"造了再失败"）。
   用例里那条"worker 线程里 `build_screen_access()` 返回 `None` 且不新增任何实例"
   就是钉这条。
3. **释放语义的取舍**：`close()` **不**删除 C++ 对象。删除发生在运行环境被丢下时
   （Python 引用计数，无父对象），而"现在就删"会和可能在飞的阻塞调用撞车——那是把
   一次可读失败换成一次崩溃。`close()` 做的是"不再碰屏幕 + 不再握窗口引用"，以及
   给迟到的工具调用一句人话。
4. **不新增门控**：`screen_ocr` 只要求抓屏通道存在（与聊天侧同一条判据），
   `screen_look` 仍由 `vision_ready`（vision 模块激活 + 视觉路由可用）判——本批没有
   新的偏好键，读屏权限一毫米没扩。

## 四、性能分析

**方法（可复现）**：`cd D:/dsh-pet-wt-pipe && QT_QPA_PLATFORM=offscreen python - <<'PY' … PY`
（stdin 脚本，未落盘；被测函数逐条见下）。环境：Windows 11 / Python 3.13.7 /
PySide6 6.11.2 / 本机主屏 2560×1440 @dpr 1.0。样本量见每行。

| 指标 | 实测（p50 / p95） | 归属 |
|---|---|---|
| `screen.build_screen_access()`（含造 1 个 QObject） | **12.9 µs** / 17.9 µs（n=2000；已热档 13.8 / 39.8，n=300） | 新增，每助手回合 1 次 |
| `screen.gui_unavailable_reason()` | **7.4 µs** / 9.7 µs（n=2000） | 新增 |
| `turn._screen_access_for_turn(True)` | **16.1 µs** / 55.4 µs（n=2000，热 import） | 新增，每助手回合 1 次 |
| `turn._screen_access_for_turn(False)` | **0.20 µs**（n=2000） | 非助手路径（早返回） |
| `build_agent_runtime` 注入 vs 不注入 | **52.1 vs 23.5 µs（+28.6 µs）**（n=200，p50） | 其中 `vision_ready()` 18.9 µs / p95 26.4（n=300）、`config.chat_settings()` 12.1 µs |
| `agent_registry`（带屏幕工具 vs 不带） | **92.8 vs 84.9 µs（+7.9 µs）**（n=200，p50） | 每请求建注册表时多 2 个 `ToolSpec` |
| `prepare_turn` 端到端（注入开/关，交错 n=40） | **11.70 vs 11.54 ms（+0.16 ms）** | 落在噪声内（p5–p95 各跨 5–7 ms）；可归因部分是上面那 ~33 µs |
| 冷启动第一次 `build_screen_access()` | **751.7 µs**（首调，含 PySide6 子模块 import） | 一次性，之后走热路径 |
| `threading.active_count()` / `app.findChildren(QTimer)` | **1 → 1 / 0 → 0**（200 次"造+释放"前后；同一断言在用例 `test_build_screen_access_adds_no_resident_threads_or_timers` 里） | 零新增常驻线程 / 定时器 |
| 200 次"造+释放"后存活的 `AssistantScreenAccess` | **0**（`gc.get_objects()` 计数回到基线） | 无堆积 |
| 两个屏幕工具进请求的 schema 体积 | `screen_ocr` **336** 字符 + `screen_look` **258** 字符 = **594** 字符 | 每请求（planner + 回答轮）都要带的上下文成本 |

**结论**（逐条回答）：

1. **稳态开销**：助手回合装配多 **~45 µs**（工厂 16.1 + 运行环境多出的 28.6），占
   一次 `prepare_turn`（实测 11.7 ms，含配置/记忆/会话读盘）的 **0.4%**；`prepare_turn`
   的端到端 A/B 差值 +0.16 ms 落在噪声内，**不主张"更快"也不主张"感知得到"**。
   非助手路径 **+0.20 µs**。
2. **新增路径的绝对成本与触发频率**：每助手回合一次适配器创建（16.1 µs）+ 每请求
   一次注册表多 2 个 ToolSpec（7.9 µs）；抓屏本体只在模型真的调用工具时发生
   （既有实现，本批未改其成本）。**另外这是一笔上下文成本**：两个屏幕工具的 schema
   合计 **594 字符**，每轮请求都会带上（`screen_look` 只在 vision 就绪时才出现）。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**零**。工厂只做 `QCoreApplication.instance()`
   与线程比较，不读配置、不读盘、不联网；抓屏那一刻才快照可见窗口（既有行为）。
4. **内存与缓存**：每个助手回合 1 个 `QObject`（无父对象），回合收口随运行环境释放
   （用例实测计数回到基线）；无模块级缓存、无单例。

## 五、实机运行记录

**本机真实环境**（`QT_QPA_PLATFORM=windows`，真 `QApplication`、真显示器、真
`WindowHider`、真屏幕抓取、真 OCR 引擎；未 mock 任何东西；未跑 `python -m pet`）：

```
platform = windows | 主屏 = (0, 0, 2560, 1440) dpr= 1.0
gui_unavailable_reason = ''
A. 真实抓屏: picture=2560x1440 full=2560x1440 region=None note=''
B. 抓屏那一刻自家窗口 isVisible = False | 抓完恢复 isVisible = True | frame=2560x1440
C. 助手 runtime 适配器 = AssistantScreenAccess | 工具面含屏幕工具 = ['screen_look', 'screen_ocr']
   screen_look ok=True text='已截图（1568×882）' pending=1 png=1558119B
   OCR 引擎可用 = True
   screen_ocr ok=True code='' 文本前 60 字 = '…'（见下说明）
```

逐条解读：

- **A（真的能抓）**：默认注入面（不传任何假宿主）走的是真实
  `screen_capture.pixels.grab_screen_image` + `settle_before_grab` + `WindowHider`，
  拿到的就是本机主屏尺寸 2560×1440（dpr 1.0 ⇒ 逻辑 = 设备像素），`note` 为空。
- **B（隐藏/还原顺序真的成立）**：脚本先 `show()` 一个 320×200 的品红探针窗口
  （`WindowStaysOnTopHint`），然后用**默认** `hider_factory`（即
  `WindowHider(visible_top_level_windows())`）+ 只包了一层的 `grabber` 记录"抓屏那一刻"
  探针窗口的可见性：**抓时 `isVisible() == False`，抓完 `isVisible() == True`** ——
  顺序（隐藏 → 等帧 → 抓 → 还原）在真机上成立，不是测试里才成立。
- **C（端到端，用户的句子 → 工具真的读屏）**：真 `Config` + 真 `prepare_turn`，助手
  运行环境里的适配器类型是 `AssistantScreenAccess`，工具面里 `screen_ocr` 与
  `screen_look` 都在；`screen_look` 真的产出一张 1568×882 的 PNG（1 558 119 字节，
  只驻留内存、未落盘，`pending_images` 长度 1）；`screen_ocr` 用本机 OCR 引擎真的
  读到了屏幕上的字（含探针窗口标题 `asst-screen-probe`）。**OCR 正文属于本机桌面
  内容，不在报告里转贴**。
- **失败路径的现场观察**（用例，不是实机）：OCR 引擎缺席 / 屏幕取不到 / grabber
  抛异常三种都返回可读中文 + 已知原因码；本机 OCR 引擎存在，所以第 1 种只在
  monkeypatch 下取证——这是"为什么不能实机验证"的答案：删掉本机 OCR 依赖才能真复现，
  代价是不该由本批承担。
- **没有 QApplication 的干净解释器**（真进程，不创建 QApplication）：

  ```
  QApplication.instance() = None
  INFO pet.assistant.screen: 助手屏幕感知：本回合不注入抓屏适配器（no_qapplication）
  runtime = AgentRuntime | screen_access = None
  工具面含 screen_* = []
  ```

  即"未装配 ⇒ 一个屏幕工具都不挂 + 一行可读原因"，不是抛异常、也不是假装挂上。
- **import 面没有变重**：`import pet.assistant.turn` 之后
  `'pet.assistant.screen' in sys.modules == False`（新模块是惰性的，只在助手回合
  装配时才被 import），PySide6 的 15 个模块来自 turn.py 既有的 `pet.chat.*` 依赖
  （单独 import 同一批依赖也是 15）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet/ tests/` | `All checks passed!` |
| 空白检查 | `git diff --no-index --check <基线> <新文件>`（本树无 `.git`） | 三个改动/新增文件均**无** `trailing whitespace` / `space before tab` 告警 |
| 先红（缺接线） | 逐字节回退 `turn.py`（保留新模块）后 `pytest -q tests/test_assistant_screen_wiring.py` | **5 failed, 13 passed**（失败的正是 5 条"适配器必须存在/必须互不共享/必须能释放"） |
| 先红（缺模块） | 再移走 `pet/assistant/screen.py` 同命令 | **ImportError: cannot import name 'screen' from 'pet.assistant'**（收集期 1 error） |
| 后绿 | 还原实现后同命令 | **20 passed in 5.52s** |
| 相邻（agent 工具/元数据） | `pytest -q tests/test_agent_screen.py tests/test_agent_tools.py tests/test_tool_metadata.py tests/test_chat_without_agent_tools.py` | **187 passed, 1 skipped in 13.92s** |
| 相邻（守卫/架构） | `pytest -q tests/test_assistant_guards.py tests/test_architecture.py` | **66 passed in 20.90s** |
| 相邻（回合装配） | `pytest -q tests/test_assistant_context_spill.py tests/test_assistant_plan.py tests/test_assistant_plan_mode.py` | **164 passed in 15.90s** |
| 相邻（提示/记忆/预算） | `pytest -q tests/test_assistant_prompt.py tests/test_assistant_defaults.py tests/test_assistant_memory_extract.py tests/test_assistant_p0_memory_privacy.py tests/test_assistant_context_budget.py` | **69 passed in 10.13s** |
| 相邻（附件/崩溃/循环） | `pytest -q tests/test_assistant_attachment_retry.py tests/test_assistant_k6b1_crash.py tests/test_assistant_coding_loop.py` | **21 passed in 40.42s** |
| 相邻（面板） | `pytest -q tests/test_assistant_panel.py` | **174 passed in 64.18s** |
| 相邻（提问卡/高分屏/关窗重开） | `pytest -q tests/test_assistant_ask_ui.py tests/test_assistant_hidpi_small_screen.py tests/test_assistant_close_reopen.py` | **49 passed in 27.53s** |
| 相邻（工具产物/播报/空态能力） | `pytest -q tests/test_tool_artifact_verify.py tests/test_chat_agent_progress.py tests/test_assistant_empty_state_capability.py` | **89 passed in 18.58s** |
| 相邻（功能门控守卫/模块清单） | `pytest -q tests/test_feature_gate_guards.py tests/test_module_manifest.py` | **206 passed in 29.91s** |
| 交付证据纪律 | `pytest -q tests/test_pr_report_discipline.py` | **455 passed in 9.36s**（含本报告的三个必备章节与索引登记） |
| 全量 | — | **未跑（本任务明令禁止）** |

**既有断言**：改写 **0** 处、删除 **0** 处（本批只新增文件与新增用例）。

## 七、已知限制与后续

1. **面板没有"能看屏"的可见提示**：本批只接线，`panel.py` 在禁改清单里，所以用户
   看到的变化只有"模型手里多了这两个工具"。面板若要显示"正在看屏幕"，应改
   `_on_activity` 的步骤行（`agent_progress.TOOL_SPECS` 里 `screen_ocr`/`screen_look`
   目前没有条目，气泡活动行可能只显示"调用工具"）。
2. **释放靠引用计数，没有显式 `close()` 调用点**：`panel.py` 禁改，所以"回合结束 ⇒
   `close()`"这一步没有接；现在的释放路径是"面板丢下 `_active_runtime` ⇒ 运行环境被
   回收 ⇒ 适配器与 QObject 一起释放"（用例 `test_dropping_the_turn_releases_the_gui_object`
   钉住）。若将来面板加一处"收口时 `close()`"，语义只会更早、更明确。
3. **面板真机观感无截图**：零视觉改动，故未出图。

## 八、未验证点（照实登记）

- **未跑 `python -m pet`**（禁止）⇒ "真用户点开助手面板、问一句、模型真的调起
  `screen_ocr`"这条**完整面板链路**没有端到端证据；等价证据是"真 `prepare_turn` +
  真注册表 + 真屏幕"那一段（§五 C）。
- **混合 DPI / 多显示器**未验证：本机单屏 dpr 1.0。`capture` 的裁剪按 dpr 缩放那段
  是既有实现，本批未改，但也未在此环境取到证据。
- **屏幕在回合中途插拔**（抓屏那一刻 `primaryScreen()` 变成 `None`）未实机验证；
  用例里用 `screen_getter=lambda: None` 覆盖了这条分支的**返回值**。
- **`screen_look` 的独立视觉端点投递**未验证（需要真端点/真 Key，本批不建网络）。
- **多面板 / 多宠并发**只在用例里验证了"两个回合的适配器与额度互不共享"，没有真机
  同时开两个面板去抓屏。
- **OCR 精度**未评估（本机只验证"读到了桌面上的字"，不是质量评测）。

## 九、风险与回滚

- **影响面**：只有助手回合的工具面（多出 `screen_ocr`，vision 就绪时再多 `screen_look`）。
  普通 AI / 角色扮演 / 调度器 / 全部既有调用点的 `build_agent_runtime` 默认值未变。
- **开关 / 配置**：**零新增偏好键**；既有 `feature_activation` 关掉 `vision` 即
  `screen_look` 不出现，关掉 `chat_agent_tools` 即整条工具面（含屏幕）不出现。
- **回滚**：删除 `pet/assistant/screen.py` + 回退 `turn.py` 的 41 行即可，无落盘状态、
  无迁移、无残留（用例 `test_release…` / `test_dropping…` 证明没有需要清理的缓存）。
