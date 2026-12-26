# PR 报告：肥鱼助手 A4 —— 长文、代码与思考（2026-10-29）

批次：`DS-UNIFIED-ROADMAP-2026-10-29.md` §5 的 A4。本批按 Opus 的要求**先测量再动手**，结果挖出一个此前没人定位过的真 bug：`ProportionalHeight` 收的是百分比，`CODE_LINE_HEIGHT = 1.5` 实际是 **1.5%**（几乎无行高）；而且 `QPlainTextEdit` 根本不认这个旋钮——于是代码块高度一直按"行数 × 常量"猜，16 行块底多出 131px 空白，**50 行的块在块内只能滚到第 19 行**。

## 1. CodeBlock 行高的实测结论（本批最重要的一节）

探针 `.scratch/assistant-45-completion/a4-codeblock-probe.py`、`a4-lineheight-probe.py`、`a4-ink-probe.py`。改动前原始输出（QPA=offscreen，PySide6 6.11.2，等宽 12.5px）：

```
rows=  3  doc_ideal=  3.00  view= 85  block= 85  line_px=14.000  fm_lineSpacing=14.00  ratio=1.0  fmt.lineHeight=1.5  type=1  末行底到viewport底= 40.00  vscroll_max=0
rows= 16  doc_ideal= 16.00  view=358  block=358  line_px=14.000  fm_lineSpacing=14.00  ratio=1.0  fmt.lineHeight=1.5  type=1  末行底到viewport底=131.00  vscroll_max=0
rows= 50  doc_ideal= 50.00  view=358  block=358  line_px=14.000  fm_lineSpacing=14.00  ratio=1.0  fmt.lineHeight=1.5  type=1  末行底到viewport底=  9.00  vscroll_max=26
rows=200  doc_ideal=200.00  view=358  block=358  line_px=14.000  fm_lineSpacing=14.00  ratio=1.0  fmt.lineHeight=1.5  type=1  末行底到viewport底=  9.00  vscroll_max=176
```

五组数字逐条读：

1. **`QTextDocument` 理想高度不是像素**（3 行报 3.00、200 行报 200.00）——在 `QPlainTextEdit` 里它是块数，因此不能用来定块高。
2. **`view.height()`** = 旧 `_fit` 的 `20 + round(14×1.5)×rows + 2`（16 行 = 358）。
3. **`CodeBlock.height()`** 与 view 相同。
4. **末行没被裁，但代价是别的**：16 行时块底多 **131px 空白**；50/200 行时 `vscroll_max` 只有 **26/176**（按"块数"算出来的范围），**第 19 行以后根本滚不到**。
5. **`setLineHeight(1.5, ProportionalHeight)` 实际生效值**：块格式读回 `lineHeight=1.5, type=1`；实测 `line_px=14.000`，与 `QFontMetrics.lineSpacing()=14.00` 之比 **ratio = 1.0 ⇒ 1.5 完全没有作用**。

单位判定（裸 `QTextDocument`，同字体同文本）：

```
arg=None   readback=0.0     doc_ideal= 232.00   # 100% = 16×14.5
arg=1.5    readback=1.5     doc_ideal=  11.25   # 1.5%  = 16×0.70
arg=150.0  readback=150.0   doc_ideal= 344.00   # 150% = 16×21.5
arg=100.0  readback=100.0   doc_ideal= 232.00   # 100% = 默认
```

**判定：`ProportionalHeight` 收百分比，`1.5` = 1.5%，`150` = 150%。旧令牌单位是错的。**

但**只改数值不会有任何视觉变化**——七种 `LineHeightTypes` 在 `QPlainTextEdit` 里逐像素相同（`deltas=[14.0]` 全部一致），换成 `QTextEdit` 后 `prop150` 才是 `deltas=[21.0]`。数像素复核（不看 API 自述）同样显示四种设置下 `ink_span=219`、`gaps=[14.0]` 完全一致。

**据此做了什么**：① 令牌改 `CODE_LINE_HEIGHT_PCT = 150`（单位正确，注释写明依据）；② 容器 `QPlainTextEdit` → `QTextEdit`（这是让 150% 真正生效、让 `documentSize()` 变成像素、让块内纵向滚动范围正确的**同一处开关**）；③ `_fit` 不再算而是**量**：`_content_height()` 取 `documentSize().height()`（≤16 行）或前 16 行底边（>16 行），再加横向滚动条高度、头行、内边距、1px×2 描边。

**"末行会不会被裁"据实回答**：真机（Windows QPA，Consolas + 中文回退）含中文的行是 16px、纯 ASCII 是 14px——任何"行数 × 常量"都不可能同时对上两者，所以块高**必须量**。改动后真机十种内容全部 `溢出=False`。

## 2. 修改文件说明

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/assistant/cards.py` | 1769 → **1913**（+144） | ① `_split_fences` 返回 `(kind, body, lang)`，`lang` 取自**同一次**解析里 `_FENCE` 已捕获的分组（语言标签不许在渲染时再扫一遍得到第二份答案）。② `CodeBlock` 整类重写：容器换 `QTextEdit`、新增块头（`QLabel#assistant-code-lang` + `QToolButton#assistant-code-copy`）、`_fit` 改成量排版器算出的内容高、横向滚动条高度提前记账、`resizeEvent` 在宽度变化时重记账、`copy_code()`/`_restore_copy_label()`、`language()`、`set_code(text, lang="")`、`document().setUndoRedoEnabled(False)`、`setDocumentMargin(0)`。③ `set_code` 保留"文本相同不 `setPlainText`"，**新增**"只有真重写文档才重套块格式"（原来每个 delta 都 `mergeBlockFormat` 等于把整份文档重排一遍）。④ `_segments`/`_render_body`/`_body_paired_with`/`_rebuild_body`/`natural_width` 跟着三元组解包。 |
| `pet/chat/activity_view.py` | 290 → 297（+7） | `ThinkingPanel.__init__` **只加一个带默认值的可选参数** `show_char_count: bool = True`；`_summary` 在关掉时提前返回 `f"{arrow} {label}"`。关掉字数后标题里**没有任何按长度分支的文案**：既不报原文长度，也不报凭据替换后的长度，也没有任何 "Ns" 耗时（代码里从来没有耗时字段，本轮也没有造）。默认路径逐字节不变。 |
| `pet/assistant/theme.py` | 338 → 354（+16） | `CODE_LINE_HEIGHT = 1.5` → `CODE_LINE_HEIGHT_PCT = 150`（单位改对，注释写依据）；新增 `CODE_HEADER_HEIGHT = 20`、`CODE_HEADER_PAD_Y = 4`。不新增偏好设置键。 |
| `pet/assistant/assistant_styles.qss` | +25 | `QPlainTextEdit#assistant-code-text` → `QTextEdit#...`；新增 `#assistant-code-lang`、`#assistant-code-copy`（+ hover/focus），色值全部取自既有令牌（`INK_MUTED`/`INK`/`BORDER`/`PRIMARY`/`RADIUS_FIELD`），字号 12 起，没引入新刻度。 |
| `tests/test_assistant_visual_tokens.py` | 768 → **1101**（+333） | 新增 A4 一节 9 条用例 + 5 个量高辅助函数。 |
| `tests/test_assistant_panel.py` | +3 | `_assert_body_segments_aligned` 的解包改成三元组，**断言内容一字未改**。 |

### 被改写的既有断言（只有一处，且只改解包）

`tests/test_assistant_panel.py::_assert_body_segments_aligned`：
- 原文 `for widget, (kind, body) in zip(widgets, segments):`
- 新 `for widget, (kind, body, _lang) in zip(widgets, segments):`
- 理由：`_segments()` 每段多了第三位（围栏语言，文本段恒为空串）。`widget.code() == body.rstrip("\n")`、段类型配对、隐藏占位判定一个字没动。

**没有删除任何用例，没有弱化任何断言。** 既有测试里没有任何一条钉过助手侧思考标题字数的断言——全仓唯一的 `（N 字）` 断言在聊天窗 `test_chat_neutral_thinking.py:432`，本轮保持原样并通过。

## 3. 性能分析

环境 Windows / Python 3.13.7 / PySide6 6.11.2 / `QT_QPA_PLATFORM=offscreen` / 等宽 12.5px。每档 60 次 delta（代码块）/ 40 次（整条气泡），中位与 p95；A/B 在同进程交替跑（旧实现是逐条搬过来的 `_LegacyCodeBlock`，不是回忆版），两侧各 3 轮。

**代码块 `set_code`（每次 delta 一次，ms）**

| 行数 | 旧（QPlainTextEdit） | 新（QTextEdit + 实测记账） | 比值 |
|---|---|---|---|
| 16 | 1.01 / 1.05 / 1.11（p95 2.0–2.7） | 1.82 / 2.02 / 2.13（p95 3.7–4.7） | 1.8–2.0× |
| 50 | 2.20 / 2.38 / 2.59（p95 3.4–4.2） | 2.81 / 3.03 / 3.35（p95 4.3–4.9） | 1.2–1.4× |
| 200 | 2.41 / 2.67 / 2.73（p95 3.6–5.2） | 8.43 / 8.43 / 8.51（p95 10.3–10.5） | 3.1–3.5× |

两处去重复度量（不是"感觉很快"）：① `setUndoRedoEnabled(False)`（只读块没有可撤销编辑；16 行 4.26 → 1.82ms）；② 文本没变时不再 `mergeBlockFormat`。

**语言标签 + 复制按钮的成本**：块构造 0.202 → 0.430 ms（中位，p95 0.353 → 1.511，40 次）——每块多 0.23ms，且只在**结构变化**（新建代码块）时付一次，不是每 delta。

**整条气泡（5741 字 + 6 个代码块，40 个 delta）**

| | 旧 | 新 |
|---|---|---|
| `set_content` 整段 | 72.2 / 76.0 ms | 72.7 / 75.5 ms |
| delta 中位 | 22.6 / 23.1 / 23.3 ms | 22.0 / 24.0 / 24.6 ms |
| delta p95 | 29.9 / 32.2 / 53.6 ms | 29.0 / 32.3 / 32.5 ms |

**消息级差在噪声内（≤ ±7%），A4 的性能门（不超过基线 1.2 倍）通过。** 单块 200 行的 +6ms 被正文重渲染摊薄。

**`ThinkingPanel` 去字数前后**：2000 字 0.83–0.85 vs 0.85 ms；20000 字 6.03–6.51 vs 6.03–6.35 ms（成本不变，80ms 合并定时器与凭据全文正则才是成本项）；标题长度 16–17 字符 → **8 字符**。

**新增常驻 timer / 线程 / IO**：全为 **0**。复制反馈是点击时的一次性 `QTimer.singleShot(1200ms)`，不是周期 timer；思考 80ms、执行卡 100ms 节流未改。`pet/chat/widgets.py` 行数未变（2650 / 预算 2787）。

## 4. 实机运行记录

**验收（主线独立复跑 5 文件）**：见本批主线结果。执行者侧 22 文件同一条验收命令 **1098 passed in 135.55s**（A3 收口 1087，+11）。邻接守卫（引用同批符号而补跑）`test_assistant_guards`/`test_assistant_wiring`/`test_chat_activity_view`/`test_chat_markdown` = **64 passed**；`ruff` → `All checks passed`。

**先红（8 条 A4 用例在产品改动之前）**

```
FAILED …::test_a4_a_list_reply_keeps_one_labelled_block_and_a_copy_button
FAILED …::test_a4_a_long_path_line_stays_inside_the_block
FAILED …::test_a4_a_reply_that_starts_with_a_fence_keeps_its_segments_aligned
FAILED …::test_a4_an_unclosed_fence_shows_code_and_keeps_its_language
FAILED …::test_a4_three_alternating_segments_keep_their_own_languages
FAILED …::test_a4_the_sixteen_row_boundary_matches_the_document_height
FAILED …::test_a4_a_fence_without_a_language_shows_no_fake_name
FAILED …::test_a4_the_thinking_title_reports_no_length_and_no_fabricated_duration
8 failed, 1 passed, 26 deselected in 4.06s
```

典型失败原文：`AttributeError: 'CodeBlock' object has no attribute 'language'`；`AssertionError: ('▾ 思考中…（2 字）', '▾ 思考中…（800 字）')` ← **长度侧信道当场被钉住**。第 9 条（共享面板默认仍报字数）从一开始就绿，实现后仍绿——它就是"聊天窗不变"的守卫。

**真机（`QT_QPA_PLATFORM=windows`）十种内容**

```
       列表+3行python rows= 3 块高= 99 view= 63  doc=  63.0 vmax=  0 溢出=False 复制相等=True
           长路径300字符 rows= 1 块高= 69 view= 33  doc=  21.0 vmax=  0 hbar=True 溢出=False 复制相等=True
                 纯代码开头 rows= 4 块高=120 view= 84  doc=  84.0 vmax=  0 溢出=False 复制相等=True
                 未闭合围栏 rows= 2 块高= 78 view= 42  doc=  42.0 vmax=  0 溢出=False 复制相等=True
                  三段交替 rows= 2 块高= 78 view= 42  doc=  42.0 vmax=  0 溢出=False 复制相等=True
            16 行 ASCII rows=16 块高=372 view=336  doc= 336.0 vmax=  0 溢出=False 复制相等=True
          16 行含中文注释 rows=16 块高=432 view=396  doc= 384.0 vmax=  0 溢出=False 复制相等=True
          17 行含中文（滚到底） rows=17 块高=424 view=388 viewport=376 doc=408.0 vmax=32 溢出=False 复制相等=True | 滚到底 末带=(353,364)
             50 行（滚到底） rows=50 块高=424 view=388 viewport=376 doc=1200.0 vmax=824 hbar=True 溢出=False 复制相等=True | 滚到底 末带=(353,364)
                 无语言标记 rows= 2 块高= 78 view= 42  doc=  42.0 vmax=  0 溢出=False 复制相等=True
```

要点：**无一处内容溢出 viewport**；`vmax = doc − viewport` 精确成立（17 行 32 = 408−376；50 行 824 = 1200−376），**滚到底能看到最后一行**（改动前 50 行只能滚到第 19 行）；复制字节等于 `code()`。`16 行含中文注释` 比文档高 12px 是横向滚动条预留（见 §5）。

复制相等在两轮里各出现过 1 次首点未生效、**再点一次即成功**（Windows 剪贴板被其它进程占住的瞬时失败，探针记录 `重试0/1`），与产品逻辑无关。

**三档截图**：`.scratch/assistant-45-completion/a4-after-2026-10-29/`（36/36 张 + `meta.json`，真实 Windows QPA，62.8s）。主线看过 `ai-long-940x680`：代码块头行左「python」右「复制」，行距 1.5，块底无空白带，气泡宽度与内容列一致。

**一次与本批无关的红（据实记录）**：`test_fix_completed_queued_then_stop_still_keeps_the_supplement` 在一轮整套里红过一次，随后单跑 5 次里红 1 次。这是 A1、A3 报告都记录过的真实线程时序 flake，该用例整条路径不渲染任何围栏代码、不碰 A4 任何符号，`panel.py` 本批 +0 行。最终验收那轮它是绿的。

## 5. 本批未做的事（如实登记）

1. **200 行长代码块的 3.1–3.5× 单块成本没消掉。** 根治要改成"增量 append 而非每 delta `setPlainText`"（会动 `_segments` 写法和流式合同），不属 A4 薄片；消息级已在噪声内。要跟进建议单独立项并先补一支 200 行流式压测。
2. **横向滚动条高度是"提前预留"而不是"实时跟随"**：判据是 `文档宽 > view 宽 − 16px`（16px 来自实测：332 宽的视图里 324 宽的行就会出滚动条）。代价是接近上限的内容会多出 12–14px 底空白（真机 `16 行含中文注释` 就是这例：396 vs 384）。宁可多留也不裁行，这条取舍写进了常量注释。
3. **`CodeBlock.widest_line_px()` 现在是死方法**（改前也没人调用）。既有代码、与 A4 合同无关，按"只改必须改的"留原地；要删建议单独一刀。
4. **未验证**：125%/150% 缩放与放大字体（本机 DPR=1.0/96dpi，只测三档窗口尺寸）；暗色（助手没有暗色分支，本批不承诺）；IME 候选态（代码块不接收输入）；混合 DPI 双屏。
5. **复制反馈 1200ms 回落**只断言"点击后立刻是「已复制」"，回落时刻没有用例（等 1.2s 的测试不值得，属 A7 视觉件范畴）。
6. 执行者**没有改 `docs/PR-REPORT-*.md`、`docs/INDEX.md`、`HANDOFF.md`**，按要求留给主线（A3 那次有人把两行 INDEX 粘成一行，本轮明确禁止）。
