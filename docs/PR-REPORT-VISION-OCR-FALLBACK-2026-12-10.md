# 视觉/OCR 备援修复：图片没以原生视觉送出时，模型拿到的是本机识别出来的文字

日期：2026-12-10　工作树：`D:/dsh-pet-wt-main`（未提交）　分支：`release/45-final`

> **归档（2026-12-11）**：本报告由仓库根 `VISION-OCR-FALLBACK-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。模板三节齐（§改了什么 → 修改文件说明、
> §性能分析、§实机运行记录）。

## 结论

两条断链都接上了，并且"图片这件事"在该说清楚的每一档都说清楚了：

1. **OCR 降级有了生产者**：`image_degrade.produce_ocr_text` 修前有实现、零调用点。
   现在默认助手发送路径（`harness_lane.send_text`）在图片**没有**以原生视觉送出时，
   在准备附件的那条 worker 线程上跑一次本机 RapidOCR（一批图一个子进程），把识别
   出来的文字带 `【OCR 文本，不是原生视觉】` 标签放进本轮正文。图片引用照旧进
   `payload.attachments`，发不发仍由能力声明决定——**没有假装视觉生效**。
2. **坏图 / 超预算 / 提交失败在 headless 上可达**：`agent_headless` 修前只把
   `count/declared` 交给通知，三档永远走不到；`declared is None`（未声明）那一轮
   甚至一个字都不说。现在三条事实都由同一份 `harness_context.image_facts` 算出，
   提交结果与终态到达时**改口**，未声明那轮也有话。

云端 OCR（`pet/assistant/ocr_cloud.py`）**没有接线，本批也没有接**：只把两处
"它已经在跑"的注释改成实话。

## 修前的两个洞（各自能独立复现）

| 洞 | 位置 | 症状 |
|---|---|---|
| 降级无生产者 | `pet/assistant/image_degrade.py:203 produce_ocr_text` | `ocr_text` 一档永远产不出来；屏上只能说"图片没有发给模型"，读不出"转成文字了"还是"没有这条路" |
| 三档不可达 | `pet/agent_headless.py:1251`（修前行号 1209-1213） | 只传 `len(images)` 与 `bool(declared)`：坏图（`refused`）、超预算（`over_budget`）、提交失败（`submitted=False`）在这条路径上永远为假；`declared is None` 时连那句"计划"都不发 |
| 坏图被算成 0 | `harness_lane._report_image_transport`（修前） | `refused = count - usable` 且 `count = len(images)` = **幸存者数**，于是"3 张里 1 张拿不出引用"永远算出 0，等于静默丢图 |

## 修改文件说明（逐文件）

> 说明：本工作树在本批之前就已带着未提交改动（`harness_lane.py` / `harness_context.py` /
> `agent_headless.py` 等）。`git diff --numstat` 对这些文件会把两批改动混在一起，所以下面
> 只列**本批**新增/改动的位置与职责，不引用会误导的整文件行数。

### 新增 `pet/assistant/image_ocr.py`（258 行）

默认助手发送路径上的本地 OCR 桥：

- `degrade(candidates, *, engine=None)`：读工作区副本字节 → `QImage` 解码 → **一批一个**
  `ocr.OcrEngine(timeout=22s).recognize_many(...)` → 每张图交给
  `image_degrade.produce_ocr_text`（复用既有的事实/出处出口），返回
  `Degradation(state, note, provenance, text, recognized, failed, skipped)`。
- 有界：`MAX_IMAGES = 2`、单张 `MAX_IMAGE_BYTES = 8 MiB`、单张 `MAX_IMAGE_PIXELS = 16M`
  （压缩字节小、解压后上亿像素的图不拿宿主内存去赌）、整批 `OCR_TIMEOUT_S = 22.0`。
  超出的张数**明说没识别**（正文与通知各有一句），不静默少算。
- 失败诚实：读不出/解不开/引擎报错 → `unavailable` + 原因；识别跑过但一个字没读到 →
  `empty_text`（新增状态，见下）。两者都不落成 `ocr_text`。
- 模块顶层零 Qt：`QImage` 只在 `_decode` 里惰性 import；headless 不调用本模块。

### `pet/assistant/image_degrade.py`

- 闭集加 `DEGRADE_EMPTY_TEXT`（`empty_text`）：识别跑过但没读到字，与"本机没有 OCR
  能力"是两句不同的话；`degradation_sentence` 补这一支。
- 新增 `render_ocr_block(entries, *, engine_note="")`：模型侧那一段文字的**唯一**写法，
  逐字以 `LABEL_OCR_TEXT` 开头，点名"不是图片本身"。
- 注释改实话：删掉"没有任何生产者会产出 `ocr_text`"与 W10 那段"云端档在发送路径上跑
  识别"（不成立——`pet/` 里零调用点）；改为：面板路径有生产者、headless 没有、云端
  未接线。`produce_ocr_text` 失败文案从"云端识别失败"改为"图片识别失败"（两条生产者
  共用）。

### `pet/screen_capture/ocr.py`

- 新增 `render_text(lines)`：行列表 → 纯文本，**唯一**拼法；`recognize()` 改为调用它，
  批量调用方（`image_ocr`）也走同一份，不再各自按块拼串。

### `pet/assistant/harness_context.py`

- 新增 `image_facts(images, candidates=(), *, total=None) -> (总数, refused)`：面板与
  headless 的**唯一**算法；总数取候选与引用的较大者（用户附了 3 张、只有 2 张可发送时
  真相是 3 张里 1 张没送出）。
- `build(..., image_text="")`：把 OCR 块追加到本轮请求正文（在附件路径段之后），空串
  时正文**逐字节不变**（原生视觉那一档）。

### `pet/assistant/harness_lane.py`

- 模块级 `image_declaration(panel)`：声明三态的唯一读取口（`harness_session`）。
- `send_text`：提交前在准备 worker 上生成降级（`_prepare_image_degradation`，只有
  `declared is not True` 才跑），把 `image_text` 交给 `build`；同时记下这一轮
  `_image_total` / `_image_refused`（在**候选**上算，不在幸存者上算）。
- `_report_image_transport`：`count/refused` 走 `image_facts` + 发送时快照；降级事实
  用这一轮**真的发生过**的那份（`_image_degradation`），没有才按探针回答；`declared
  is True` 时强制"原生视觉、无降级句"。
- `_dispatch` 的提交前失败出口（未确认上一轮 / 判据写坏 / 记账失败 / 历史装配失败 /
  账本失效 / 计划变更）也改口说"提交失败"，不再让屏上留着"计划发送"。
- 重试（无附件）/ 继续 / 追加预算：先 `_forget_image_facts()`，上一轮的图片事实不许
  当成这一轮重说。

### `pet/agent_headless.py`

- 模块级 `_image_notice_facts(context, staged)`：headless 的完整事实（总数 / 坏图 /
  降级探针）；`_image_transport_text(...)`：同一句措辞的出口，接受 `submitted` /
  `over_budget`。
- 提交流程：提交前说"计划"；`turn.submit()` 成功 → 说"已随本次请求提交"；抛错 →
  说"提交失败"；终态 `turn_context_overflow` → 说"装不下"。四档文案不同才发，
  相同不重复。
- 未声明（`declared is None`）也发那句（修前一个字都不说）。
- headless **不跑 OCR**（Qt-free 契约不许 import PySide6），所以降级事实只可能是
  `not_wired` / `unavailable`——两句话都是真的，不拿面板行为替它许愿。

### `pet/assistant/ocr_cloud.py`

- 只改注释：写明它**没有生产调用点、设置里也没有开关**，不是 `ocr_text` 的来源。

### `AGENTS.md`

- 在"模型能力是一条声明，照片是一条独立通路"之后补一条 2026-12-10 的口径（四条不许
  回退），并指向守卫 `tests/test_assistant_image_ocr_fallback.py`。

## 五条判据（测试逐条钉住）

1. **原生视觉**：`declared is True` → OCR 引擎**一次都不被调用**，正文无 OCR 块，
   通知无"不是原生视觉"；
2. **OCR 降级**：`False` / `None` → 一批一次识别，文字进正文且带
   `LABEL_OCR_TEXT`；图片引用仍在载荷里；识别跑过但没读到字 → `empty_text`
   （正文不出现空的 OCR 块，也不说"模型拿到了文字"）；
3. **坏图**：候选拿不出摘要 → 通知说"其中一部分**没有**送出"，总数仍是候选数；
4. **超预算**：终态 `turn_context_overflow` 到达 → 通知改口"装不下"；
5. **失败**：`turn.submit()` 抛错 → 通知改口"根本没提交成功"；OCR 引擎失败 →
   只说"没有 OCR / 没有文字"，正文不出现 OCR 块。

## 验证

### 自动化

| 命令 | 结果 |
|---|---|
| `python -m pytest -q tests/test_assistant_image_ocr_fallback.py` | **10 passed in 14.97s** |
| `python -m pytest -q tests/test_agent_headless.py tests/test_agent_headless_video_notice.py tests/test_harness_p1_headless_status.py tests/test_agent_headless_cancel.py` | **61 passed in 47.46s**（复跑两次均绿） |
| `python -m pytest -q tests/test_assistant_harness_attachments.py` | **21 passed in 27.79s**（面板附件全链：复制/账本/重试/粘贴图） |
| `python -m pytest -q tests/test_assistant_harness_w5b.py tests/test_assistant_harness_capabilities.py tests/test_ocr_cloud_deepseek.py` | **48 passed in 11.64s**（降级措辞闭集 / 声明三态 / 载荷形状 / 云端实现单测） |
| `python -m pytest -q tests/test_document_worker.py tests/test_assistant_p0_attachment_async.py tests/test_architecture.py` | **53 passed, 2 skipped in 52.14s** |
| `python -m pytest -q tests/test_agent_headless_attachments.py tests/test_assistant_image_ocr_fallback.py` | **19 passed in 29.22s**（含真 `pet-harness` 的图片声明 e2e：声明 True 时字节上线路，声明 False 时一个字节都不出） |
| `python -m ruff check pet/assistant/image_ocr.py pet/assistant/image_degrade.py pet/assistant/harness_context.py pet/assistant/harness_lane.py pet/agent_headless.py pet/screen_capture/ocr.py pet/assistant/ocr_cloud.py tests/test_assistant_image_ocr_fallback.py` | **All checks passed** |
| `python -m pytest -q tests/test_screen_capture_ocr.py` | **66 passed in 90.68s**（真识别子进程全绿） |

环境噪声（如实记录）：第一次把 `test_screen_capture_ocr.py` 与另一组 pytest **并发**跑时，
三条真识别用例在 30 s 超时上红了；单独重跑该文件 **66 passed in 90.68s**，同一子集
（`-k real_worker`）也是 **6 passed in 189.54s**——是本机负载下的超时，不是
`render_text` 改动的回归。本机 OCR 明显慢于设计文档（下面实测每张约 10–12 s，文档写
2.9–3.4 s）。

另有一次在连续重负载之后跑 headless 四文件批次，`test_the_default_harness_engine_completes_when_the_artifacts_verify`
单条报到 `failed`（该用例不带附件、不经过本批任何新代码）；同一批次随后两次复跑
**61 passed**，单文件也绿。按仓库既有口径把这条记为负载下的间歇（真 `pet-harness`
回合的时限），不是本批的行为改变。

### 实机运行记录（OCR：真引擎、真模型目录、真 PNG）

脚本用 QPainter + `C:/Windows/Fonts/arial.ttf` 画两张带文字的图，交给
`image_ocr.degrade`（真实 `OcrEngine`，非替身）：

```
[cold-2-images] 13.25s state=ocr_text recognized=2
note: RapidOCR（本地） · 2 页
【OCR 文本，不是原生视觉】 下面这段文字是从这一轮附带的图片里识别出来的，不是图片本身；…
识别引擎：RapidOCR（本地） · 2 页。
- .dsh-attachments/t1/invoice-a.png：
  INVOICE 2026-1209
  TOTAL 7 USD
- .dsh-attachments/t1/note-b.png：
  SHIP TO: HARBOR 3
  REF 88-ALPHA
[warm-1-image] 10.12s state=ocr_text recognized=1
```

另外两条负向证据：

- 一张**图里没有可读文字**的 PNG（离屏字体渲染成方框）→ 识别跑完返回
  `empty_text`，**没有**产出 `ocr_text`；
- 把预算临时压到 15 s 跑的那一轮（同一套代码，只为验证超时路径）→
  `unavailable` + "本地 OCR 识别超时（等待 15 秒仍未返回）"，即超时只会降级成
  "没有文字"，不会把发送卡死。产品现值是 22 s（见上），本机 2 张 13.25 s 仍有 8.75 s
  余量。

## 性能分析（实测，不是形容词）

- **稳态**：不带图片的回合、以及声明为原生视觉的回合，**新增 0 次识别**、0 个子进程；
  只是在发送时多读一次能力声明（与既有 `_report_image_transport` 同一条读取路径）。
- **新增路径成本**：只有"带图片且声明不是 True"的回合会付一次 OCR。本机实测一批 2 张
  13.25 s、1 张 10.12 s（同一台机器上真识别子集跑 3 分 09 秒，属慢机；设计文档的
  2.9–3.4 s/张是作者机）。它跑在**准备附件 worker** 里，UI 线程只等既有
  `QEventLoop`，不会卡住重绘/心跳。
- **触发频率**：用户附了图片 + 聊天模型没有声明能看图。默认 DeepSeek 配置声明
  `imageInput: true`，所以**默认路径不触发**；只有"另配视觉端点"或"未声明"时才触发。
- **系统调用/网络/磁盘/线程/内存**：每个非原生图片回合新增 1 个短命子进程（进程退出即
  归还 RSS，与既有"用完即丢"一致）；读的只是已经落盘的 staged 副本；**不联网、不写盘**；
  父进程内存不增长（识别结果只有文本）。
- **预算**：单批 22 s ≤ 准备等待 30 s；超时/失败只降级，不拦发送。本机 2 张 13.25 s
  有 8.75 s 余量。

## 明确没做的事

- **云端 OCR 没有接线**：`ocr_cloud.recognize` 在 `pet/` 里仍然零调用点、设置页没有
  开关。本批只把"它已经在跑"的注释改成实话，没有加第二条外发路径。
- **headless 不跑 OCR**：它的文档契约是"连 PySide6 都不导入"，本批不改这条契约；
  headless 只按探针说 `not_wired` / `unavailable`（守卫
  `test_the_default_harness_engine_keeps_the_cli_qt_free` 仍绿）。
- **没有新增设置项**：降级默认开；没有需要用户先打开才能生效的开关。要关掉它，只能
  改产品代码——这是本批有意的范围（用户要求"默认助手接上备援"）。
- **没有改能力声明/传输判定**：图片发不发仍只由 `imageInput` 声明与 Rust 决定；产品
  不判格式、不读魔数。

## 剩余风险（供下一个人判断）

1. **慢机上发送会变慢**：一次非原生图片回合最多多等 22 s 才发出。若用户不接受，
   下一步是在能力声明之外加一条用户可见的开关，或做"识别结果按副本摘要缓存"。
2. **识别精度就是产品既有引擎的精度**：本批不后处理、不猜结构（表格/图表仍不会被
   解释成表格）。
3. **超过 2 张只识别前 2 张**：其余几张在正文与通知里都写明"这次没有识别"，属于
   有界 + 明说，而不是静默少算。
4. **准备被取消时 OCR 子进程会自然跑完**：用户关窗/切会话会立起 prepare interrupt，
   但识别本身没有取消缝，子进程最多再活 22 s 后按超时被杀（内存随进程归还，不会留在
   父进程）。要更激进地收口，得给 `OcrEngine` 加取消参数。
5. **`empty_text` 是闭集里新增的一档**：任何按三个降级状态穷举的外部代码需要补这一支
   （本仓库内已全部改到，`test_the_degradation_vocabulary_is_closed_and_never_claims_native`
   仍然通过）。

## 整洁度自检

- **单一事实源**：总数/坏图算法只在 `harness_context.image_facts`；模型侧 OCR 段落只在
  `image_degrade.render_ocr_block`；"不是原生视觉"那句话只在 `LABEL_OCR_TEXT`；能力声明
  只在 `harness_session.image_input_declared`（本批只加了一个读取口 `image_declaration`）。
- **收敛重复**：`ocr.recognize` 与批量消费侧原先各拼一次文本 → 统一到
  `ocr.render_text`；云端与本机共用 `produce_ocr_text` 一个事实出口。
- **修正旧注释**：`image_degrade` 模块说明（"没有生产者"）、W10 生产者段、`ocr_cloud`
  模块说明（"已在发送路径上跑"）——三处都与事实相反，已改。
- **没有做行数微操**：`panel.py` 一行未动（按 AGENTS §18：该拆职责就拆，不为数字挤行）。
- **看到了但没动**：`pet/sprite_edge_probe.py`、`tests/test_agent_headless.py`、
  `tests/test_harness_lane_send_text_callers.py` 在本工作树里本来就是脏的（不是本批产生），
  留着原样；`harness_lane.py` / `harness_context.py` / `agent_headless.py` 里本批之前的
  未提交改动也没有回滚。

## 未提交

按要求**没有** `git add` / `git commit`。本批新增文件：

- `pet/assistant/image_ocr.py`
- `tests/test_assistant_image_ocr_fallback.py`
- `docs/PR-REPORT-VISION-OCR-FALLBACK-2026-12-10.md`（本文件）

修改文件：`pet/assistant/image_degrade.py`、`pet/assistant/harness_context.py`、
`pet/assistant/harness_lane.py`、`pet/agent_headless.py`、`pet/screen_capture/ocr.py`、
`pet/assistant/ocr_cloud.py`、`AGENTS.md`。
