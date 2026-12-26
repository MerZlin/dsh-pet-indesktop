# PR 报告：肥鱼助手 B3 —— 文件入口与首次可用路径（2026-10-29）

薄片：`DS-UNIFIED-ROADMAP-2026-10-29.md` §4 的 B3。起因是用户反复反馈"文件拖不进去"——拖放入口本身存在，但只认图片/文本/docx；表格、幻灯片、PDF 一概不收，且文本附件用 `utf-8 + errors="replace"` 读，一个 GB18030 的 CSV 会被读成一片替换字符。

## 1. 修改文件说明

### 产线代码

| 文件 | 本批规模 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/chat/attachments.py` | +146 / −8 | 新增 `XLSX_EXTENSIONS`/`PPTX_EXTENSIONS`/`PDF_EXTENSIONS`/`DOCUMENT_EXTENSIONS`/`IMAGE_EXTENSIONS`/`MAX_DOCUMENT_BYTES`/`MAX_TEXT_FILE_BYTES`；`attachment_is_document`/`attachment_suffix_is_supported`；`attachment_is_supported` 纳入四种新格式；**`dialog_filter()` 由接受面表派生**（消除第二份字面量清单）；`read_text_attachment`（改走 `fs_structured.decode_bytes`）+ `extract_document_text`；`attachment_text_chars` 与 `validate_attachment_additions` 改口径：文本走同一解码器、文档**只量大小不解析**。 |
| `pet/chat/attachment_tray.py` | +20 / −6 | 发送侧取材：文本分支改走 `read_text_attachment`；新增文档分支（预算用尽时留文件名 + 一句实话，绝不静默消失）；芯片图标把文档也算作 `file`。 |
| `pet/chat/fs_structured.py` | +260 | 新增**薄**附件取材入口 `DocumentText` + `document_text()`：表格（≤3 表 × 400 格）、幻灯片（≤30 页）、PDF（≤20 页），全部复用 `ooxml_edit` / `pdf_document` 既有解析；`doc_*` 原因码（加密/扫描件/空/损坏/太大/缺 QtPdf/不支持）；`_place` 做预算内切块。**五条既有边界一条未改**（可预测解码、写回原样、大文件有界、缺解析器如实说、`fs_document` 只挂 `agent_registry`）。 |
| `pet/chat/ooxml_edit.py` | +61 / +12 | 新增 `slides_text()`：**一次开包**逐页取正文（`read_slide` 每次都会重解析整包，50 页等于解 50 遍）；`read_sheet()` 新增 `max_part_bytes` 成本闸（默认 `None` = 历史行为不变）。 |
| `pet/chat/pdf_document.py` | +9 / −3 | `read_pdf()` 新增 `default_pages`（只影响"省略 `page_end` 时读几页"，仍受 `max_pages` 夹住）；工具面口径不变。 |
| `pet/chat/agent_progress.py` | +10 | 登记 7 个 `doc_*` + `xlsx_sheet_parse_too_large` 的中文文案（`test_agent_structured.py::test_reason_codes_are_all_translated` 的硬门）。 |
| `pet/assistant/turn.py` | +28 | 新增 `CapabilityFacts` + `capability_facts()`：直接复用 `_tools_enabled`/`_write_enabled`/`_exec_enabled`，不新造第二套判定。 |
| `pet/assistant/cards.py` | +88 | `EMPTY_INTENTS` 每条带"要求的能力位"；新增 `empty_intents()`/`empty_hint()`/`EMPTY_INTENT_FALLBACK`；`AssistantEmptyState.apply_capabilities()` 按能力**重建**建议行（幂等、不重建不变的部分）。 |
| `pet/assistant/panel.py` | +10 / −1 | 选择器改用 `attachments_mod.dialog_filter()`；`refresh_status()` 末尾调 `empty_state.apply_capabilities(config)`（设置保存/开窗都会跟上）。 |

### 主线追加（本批交付后由主线直接修的两处）

| 文件 | 改动 | 为什么 |
|---|---|---|
| `pet/chat/widgets.py` | `choose_attachments` 改用 `attachments.dialog_filter()`，删掉字面量清单（+2 净行，2650/2787） | B3 让聊天窗的拖放/粘贴已能收 xlsx/pptx/pdf，但**聊天窗自己的选择器仍列旧清单**——这是本批留下的唯一用户可见不一致。一行修法，且在骨架预算余量内。 |
| `tests/test_chat_attachments.py` | `test_filter_no_longer_advertises_pdf` → `test_filter_follows_the_accept_surface` | 原用例的前提（"PDF 只能占文件名、没有正文可发，不许宣称支持"）已被 B3 推翻：PDF 现在能真读出正文。继续断言"不宣称 PDF"就是断言与产品事实相反。新判据改成"与 `dialog_filter()` 逐字相同"，下次扩接受面会自动跟上。 |

### 测试

- 新增 `tests/test_assistant_attachment_documents.py`（447 行 / 26 例）
- 新增 `tests/test_assistant_empty_state_capability.py`（204 行 / 13 例）
- 修改 `tests/test_chat_attachments.py`：见上（唯一一处既有断言改动）

`pet/app.py`（mtime 10-26T03:17）、`pet/overlay_shell.py`（10-26T03:23）、`pet/modern_settings_dialog.py`（10-26T00:12）、`pet/chat/models.py`（10-24T11:02）**均早于本批开工，未碰**。

## 2. 性能分析

环境：Windows / Python 3.13.7 / PySide6，`QT_QPA_PLATFORM=offscreen`，5 次中位；夹具是真文件（zipfile 手搭的真实 OOXML、真跑出来的 PDF）。

**单份文档解析（= 按下发送那一刻的成本）**

| 样本 | 文件大小 | 解析耗时(ms) | 取到字符 | 截断 |
|---|---:|---:|---:|---|
| xlsx 1k 行 | 29 KB | 31.6 | 4315（400 格） | 是 |
| xlsx 10k 行 | 281 KB（XML 1.7 MB） | 158.1 | 4315 | 是 |
| pptx 10 页 | 5 KB | 18.5 | 320 | 否 |
| pptx 50 页 | 23 KB | 20.7 | 1000（前 30 页） | 是 |
| pdf 5 页 | 2 KB | 12.8 | 243 | 否 |
| pdf 50 页 | 16 KB | 16.9 | 1011（前 20 页） | 是 |
| 文本 1 KB | 3 KB | 0.4 | 1000 | 否 |
| 文本 200 KB | 586 KB | 2.7 | 200000 | 否 |

表格是唯一随文件线性变贵的格式。成本曲线（解压后 XML 字节 → 耗时）：163 KB/28.8 ms、855 KB/80.1 ms、1.7 MB/164.1 ms、3.5 MB/315.6 ms、7.2 MB/543.4 ms ≈ **0.08 ms/KB**。据此把附件单表解析闸定在 `DOC_ATTACH_SHEET_MAX_BYTES = 2 MiB`（最坏 ≈200 ms，一次性、只在发送时）；超过只报表名 + 一句原因，不整份解析。

**添加 10 个大文件（共 629 KB：4×xlsx 3000 行 + 3×pdf 30 页 + 3×txt 3 万字）**

| 步骤 | 实测 |
|---|---:|
| 纯校验 `validate_attachment_additions`（**添加阶段的真值**） | 7.53 ms |
| 其中文本字符统计（添加阶段唯一读文件的一步，既有行为） | 1.24 ms |
| 控件入口 `add_attachments`（含 10 枚 `AttachmentChip` 构造） | 83.97 ms |
| 发送时才发生的 `attachment_prompt` | 290.92 ms |

**比值 发送/校验 = 38.7×**。硬证明（不只靠计时）：用例把 `extract_document_text` 换成被调用即 `AssertionError` 的炸弹，添加阶段（纯校验 + 控件入口）`calls == []`。

**诚实边界**：添加阶段并非"零 I/O"——文本附件要数 20 万字符预算（既有规则），Word `.docx` 仍在添加时做一次有界提取（`MAX_DOCX_XML_BYTES = 4 MiB` 的既有行为）。**本批新增的四种格式在添加阶段是字面意义的零解析**，只 `stat()`。芯片那 76 ms 是 `AttachmentChip` 对每个文件跑一次 `QImageReader` 预览探测（txt/docx 今天已如此，非本批引入，属 R1-A 表现层）。

**新增开销盘点**：常驻内存 **无**（没有任何解析结果缓存）；线程/定时器 **无**；IO 只在既有位置（添加阶段 `stat`，发送阶段每份附件读一次，有 40 MB 字节闸 + 逐页/逐表字数页数闸）；网络 **零**（空态能力判定只读 `chat_agent_tools`/`chat_agent_write_enabled`/`chat_agent_exec` 三个键，用例把 `socket`/`urlopen` 全换成炸弹仍能构造空态）。

**耗时断言的可复现性修正（主线）**：该用例原本还断言 `validate_seconds < parse_seconds`，实测出现过 0.221 vs 0.179 的翻转（冷缓存/机器负载）。"添加阶段零解析"已由炸弹硬证明，毫秒级绝对比较只会让同一份代码在不同机器上得出不同结论。改成 3 倍宽预算（`max(parse_seconds, 0.02) * 3`），既保留"添加阶段不许变贵"的约束，又不赌绝对耗时。

## 3. 实机运行记录

**先红（实现之前，原文）**

```
ERROR collecting tests/test_assistant_attachment_documents.py
tests\test_assistant_attachment_documents.py:39: in <module>
    from pet.chat.attachments import (  # noqa: E402
E   ImportError: cannot import name 'dialog_filter' from 'pet.chat.attachments'
1 error in 4.02s
```

```
E       AttributeError: module 'pet.assistant.cards' has no attribute 'empty_intents'
12 failed, 1 passed in 7.87s
```

选择器同源那条在中途也红过（证明它抓得住第二份字面量）：

```
E       AssertionError: 选择器不许再有第二份字面量清单
E       assert '支持的文件 (*.txt...if);;所有文件 (*)' == '支持的文件 (*.csv...bp);;所有文件 (*)'
```

**验收（主线独立复跑，含 B3 + B4 + 全部 R1-B 套件）**

```
$ cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_assistant_delivery_notify.py tests/test_assistant_attachment_documents.py \
    tests/test_assistant_empty_state_capability.py tests/test_assistant_attachment_ref.py \
    tests/test_assistant_attachment_retry.py tests/test_assistant_attachments.py \
    tests/test_assistant_draft_store.py tests/test_assistant_session_draft.py \
    tests/test_assistant_panel.py tests/test_assistant_terminal_codes.py \
    tests/test_assistant_workspace_display.py tests/test_assistant_close_reopen.py \
    tests/test_assistant_steering_panel.py tests/test_assistant_turn_journal.py \
    tests/test_assistant_chat_broadcast.py tests/test_chat_attachments.py \
    tests/test_architecture.py tests/test_pr_report_discipline.py
929 passed in 98.32s (0:01:38)
```

**同域回归**：`test_agent_structured.py` + `test_agent_ooxml.py` + `test_agent_pdf.py` + 本批文档套件 175 passed；`test_chat_agent_progress.py` + `test_agent_tools.py` + `test_agent_docx.py` + `test_agent_write.py` + `test_agent_file_robustness.py` + `test_agent_binary_sniffing.py` + `test_agent_read_attribution.py` + `test_agent_tools_k5_integration.py` + `test_chat_without_agent_tools.py` 353 passed / 1 skipped。**静态门**：`ruff check pet/ tests/` → `All checks passed!`

**PDF 依赖情况（专问）**

- 用的是 `PySide6.QtPdf`（`QPdfDocument`，pdfium），**懒 import**（`_document_class()` 在函数体内 import），没装/没打包 QtPdf 不影响其它路径启动。
- 缺失时：`qtpdf_available()` 用 `except Exception` 探测 → `PdfError(code="pdf_qt_unavailable")` → 附件层映射成 `doc_qt_unavailable`，用户看到的是环境原因而不是"你的文件坏了"。实测（把 `qtpdf_available` 打成 False 后走真实 PDF）：
  `本机没有可用的 PDF 阅读组件（PySide6 的 QtPdf 缺失或版本不支持），没有读取；装好 PySide6 的 PDF 模块后可以再试`
- 打包闭包问题（已知，非本批引入）：onedir 必须同时带 `PySide6/QtPdf.pyd` 与 `qt6pdf.dll`。项目现状是**默认瘦身门因该依赖闭包被拒**，所以今天打出来的包是带 QtPdf 的。本批未改任何构建脚本；若将来瘦身甩掉 QtPdf，行为就是"PDF 附件明确说本机缺组件"，其它格式与全部对话路径不受影响。

## 4. 本批未做的事（如实登记）

1. **模型能力分级**（可连接/可流式/可工具/可视觉）：需要逐个真实 provider 上线验证，按"未验证不冒充可用"另开薄片。**没有**任何假象性实现（无半成品开关、无"看起来支持"的探测）。
2. **任何 UI 样式/构图改动**：空态只按能力增减建议行与改文案，配色/尺寸/图标/布局令牌一个没动（R1-A 范围）。
3. **Word `.docx` 改成"发送时才解析"**：既有测试钉住"添加阶段就给出损坏/加密/空正文的原因"，本批保持原样。所以"添加阶段零解析"严格成立的范围是**本批新增的四种格式**。
4. **文档附件的字符预算不在添加阶段计**：xlsx/pptx/pdf 的字符数在添加时未知（不解析就没有数），20 万字符预算在发送时由 `attachment_prompt` 的同一份 `MAX_TEXT_TOTAL_CHARS` 兜住（超了带截断说明）。刻意取舍，非漏项。
5. **扫描件 / 加密件只做到"明确拒绝"，没有 OCR**：扫描 PDF 说"没有可提取的文字（可能是扫描件）"，不解成空字符串当成功。
6. **PDF 生成仍不支持中文**（Helvetica/WinAnsi 限制，既有边界，本批未碰）。
