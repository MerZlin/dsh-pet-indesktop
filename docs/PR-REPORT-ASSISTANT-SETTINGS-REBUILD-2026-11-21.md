# 肥鱼助手设置页重构 B7b：保存按钮钉在首屏 + 视觉收口与交付证据（2026-11-21）

> **基线**：`f999d77a`（`revert(assistant): 撤掉卡底三行交付语`）+ 本工作树里未提交的 4.5 助手设置重构（B0–B7a）
> **分支**：`main`（工作树 `D:/dsh-pet-wt-main`，本批**未提交、未推送**）
> **日期**：2026-11-21
> **范围**：8 个文件（实现 4、测试 3、新增性能探针 1），合计 **+427 / −31** 行
> （其中 194 行是新增的 [`tools/settings_pinned_footer_perf.py`](../tools/settings_pinned_footer_perf.py)）；重渲 21 张场景图
> **关联**：规格 `D:/dsh-pet-4.5/evidence/45/SETTINGS-REBUILD-SPEC-2026-11-21.md` §5 `B7`、§3.3；
> 交互裁决 `D:/dsh-pet-4.5/evidence/45/PRODUCT-INTERACTION-RESET-2026-11-20.md`；
> 参照 [`KIMICODE-UI-REFERENCE-2026-11-21.md`](KIMICODE-UI-REFERENCE-2026-11-21.md) §6.2；
> 施工合同 [`UI-REDESIGN-PROPOSAL-2026-11-21.md`](UI-REDESIGN-PROPOSAL-2026-11-21.md)

---

## 一、这次修的是什么

**一个必须修的可用性缺陷，加上 B7 剩下的收口与证据。**

用户原话：「**现在还没法保存**」。这不是"保存写不进盘"，而是**根本看不见那枚按钮**：
「模型」页的页脚（未保存标记 + 状态行 + 冲突时的「以我的为准再存」+ 唯一那枚「保存」）
原来是页面里的最后一块，跟着正文一起滚。模型一多、窗口一矮，它就落在页内滚动区的
可视范围之外——实测 1440×900、7 个模型：页高 **1167**、滚动区视口 **735**、`保存` 的
窗口 y = **1115**（视口只到 755）。要保存，得先猜"按钮在下面"、再滚到底。

改法：页脚搬出滚动区，钉在设置正文底部，滚动时不动。滚动区里只剩三组组面。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 页脚钉底 | 页签 = 滚动区（三组）+ 一条 `theme.LINE` 发丝线 + 页脚条；滚动的是组面，页脚不跟着走 |
| 2 | 首屏可见 | 940 / 1440 两档、1 / 7 个模型，`保存` 的窗口 y 恒为 **683**（高 28），视口 755 ⇒ 首屏可见 |
| 3 | 滚到底不动 | 同一按钮滚到底前后 y **逐像素相同**（pre-fix：795 → 654，位移 −141；7 模型时 1115 → 654，位移 −461） |
| 4 | 只有一个滚动区 | 页签里恰好一个 `QScrollArea`，外层 `host._body` 的竖向 `maximum() == 0`，没有嵌套第二层 |
| 5 | 与页面其它分隔同档 | 页脚条与滚动内容之间一条 `theme.LINE` 发丝线（`QFrame#settings-pinned-rule`），不发明白块、不引第三种分隔 |

**红线 / 不变量**（本批一个字都没动）：

- 保存仍是**一次** `config.patch`（`expectedRevision + mutationId`），只有一枚「保存」（§3.3）；
- 运行时读侧、配置键、默认值、`mirror_provider` 的调用时机（只在 `committed` 之后）；
- **行数、字号、行高一个都没砍**：`SETTINGS_ROW_MIN_H = 48`、`SETTINGS_ROW_PAD_Y = 8`、
  字号四档（20/14/13/12）与 `CONTENT_WIDTH = 720` 全不变；页面确实还比视口高
  （滚动条最大值 **158**（1 模型）/ **478**（7 模型）），没有靠"塞得下"骗过判据；
- `panel.py` **零改动**（仍 8126 / 8196）。

---

## 二、修改文件说明

本工作树里 4.5 助手设置重构整批**未提交**（`pet/assistant/settings_rows.py`、
`ai_settings.py`、`agent_pages.py`、`settings_visual.qss` 与两个设置测试文件在 git 里是
untracked），所以 `git diff --numstat` 没有可用的基线。下表的增删行数是**复算**出来的：把本批每一处替换
**逆向**成改动前的文本写进临时文件，再对它跑 `git diff --no-index --numstat`
（每一对替换都先断言"这段新文本在现文件里恰好出现一次"，不匹配就报错）。这是一次性手法，
脚本没有留下——它写死了 B7b 之前的文本，留在仓库里只会腐烂。

```
pet/assistant/settings_rows.py                 +74 / −5      （360 → 429）
pet/assistant/ai_settings.py                   +26 / −5     （1310 → 1331）
pet/assistant/agent_pages.py                   +10 / −1      （950 → 959）
pet/assistant/settings_visual.qss               +8 / −0      （368 → 376）
tests/test_assistant_settings_visual_spec.py   +93 / −11     （691 → 773）
tests/test_assistant_model_list.py              +9 / −4      （479 → 484）
tests/test_assistant_panel.py                  +13 / −5     （6532 → 6540）
tools/settings_pinned_footer_perf.py          +194 / −0        （新增文件）
合计                                          +427 / −31
```

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/assistant/settings_rows.py` | +74 / −5 | ① 新增 `axis_side(width)`：内容轴两侧留白的**唯一**算术（页与页脚条共用；两处各写一遍就会在某个宽度上错开几像素）；`SettingsPage._apply_axis` 改调它。② 新建 `PinnedFooterBar`：页脚条本体——与滚动内容之间一条 `theme.LINE` 发丝线（`FOOTER_RULE_GAP = 16` 之后才是页脚内容），左右留白 = `axis_side(页宽)`，右边再让出"滚动条占掉的那几像素"（页在滚动区里、页脚条不在），因此两边与页面外缘**逐像素**对齐。③ `SettingsPage` 增 `on_resize` 回调槽（默认 `None`）：页宽变化时通知页脚条重算（滚动条出现/消失时页窄了 14px、页脚条自己收不到 `resizeEvent`）。④ `SettingsPage(footer=…)` **保留**：它现在是"页面里的行内附注"（「高级」页的写盘失败说明，`settings.AssistantSettingsDrawer` 仍在用），带动作的页脚才是 `PinnedFooterBar`——类文档里写清了这条分工，避免下次又把「保存」放回页里。 |
| `pet/assistant/ai_settings.py` | +26 / −5 | ① `_page()` 拆出 `_scroll_page()`（只造滚动区三件套、不装页签）：模型页要在滚动区**下面**再摆页脚，所以它自己拿走三件套。② 模型页签改成容器：`QScrollArea`（只剩三组）+ `PinnedFooterBar`，页脚不再进 `SettingsPage`。③ 新增 `self.model_scroll` / `self.model_footer` 两个可读句柄（测试与渲染脚本的自检读它们，不再靠"页签恰好是滚动区"这个巧合）。`_build_models_page` 的文档串补上这条缺陷的来由（原话 + 874/755 数字）。 |
| `pet/assistant/settings_visual.qss` | +8 / −0 | 新增 `QFrame#settings-pinned-rule { background: __LINE__; border: none; }`（两条宿主前缀各一份，沿用本文件既有惯例）。**不新增第二种分隔**：页面上仍然只有"发丝线"与"24px 留白"。 |
| `pet/assistant/agent_pages.py` | +10 / −1 | B7「`setStyleSheet` 逐处说明为什么留在 Python 侧」审计发现**第三处**没有理由（前两处是 `model_list._LIST_QSS` / `memory_list._LIST_QSS`）：`_separator()` 的 1px 行间线。补上理由——它要同时出现在**页内宿主**（挂 `settings_visual.qss`）和 `ai_settings_entry.assemble()` 给工具/自测的那条窗口路（挂 `theme.stylesheet`，`settings_visual.qss` 不在那条链上）；收进 qss 会让后者静悄悄丢线，且没有判据会红。零行为变化。 |
| `tools/settings_pinned_footer_perf.py` | +194 / −0（新文件） | **新增**性能探针，把本批的两张对照表变成可复跑的：`open_settings()` 墙钟（15 次/进程）、切模型页 1/7/20 模型的边际、四组页脚几何（940/1440 × 1/7 模型，含 `save_y` 与滚到底后的 `save_y_scrolled`）、30 轮开闭的 RSS。A/B 的做法写在文件头：同一份脚本在「页脚钉底部」与「页脚在页内」两种产品上各跑一次。 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_assistant_settings_visual_spec.py` | +93 / −11 | ① 新增 `test_the_save_button_stays_in_the_first_screen_and_never_moves_with_the_scroll`（**两档宽度参数化**：940 / 1440）：建 7 个模型的真用户路径 → 断言 ①按钮在视口内（`0 <= y` 且 `y + height <= 视口高`）②滚到底前后 y 相同（页脚整条一起验）③整条页脚（未保存标记/状态行/「以我的为准再存」/「保存」）都在滚动区之外 ④页内恰好一个竖向滚动区（外层 `maximum() == 0`，`QAbstractScrollArea` 里没有第二个推得动的竖条）⑤滚动条最大值 > 0（没砍行，页面确实还比视口高）⑥发丝线就在滚动区下沿。② `test_model_page_keeps_one_scroll_region_and_reaches_its_actions`：`tabs.currentWidget()` → `window.model_scroll`，把 `保存` 从"滚到位置可见"那一档移出（它现在根本不用滚），并把"恰好一个滚动区"的双向判据搬进来。③ `test_canvas_reaches_all_edges_below_the_model_groups`：同一处句柄改名（判据不变）。 |
| `tests/test_assistant_model_list.py` | +9 / −4 | `test_the_model_page_has_exactly_one_save_button`：扫描根从 `model_page` 上移到整个页签（页脚不再住在页里）。**断言不变**：整页签里文案含「保存」的按钮恰好一枚——范围反而更完整（以前漏掉滚动区外的一切）。 |
| `tests/test_assistant_panel.py` | +13 / −5 | `test_settings_save_feedback_is_in_the_page_header_and_the_footer_stays_put`（原名 `…_and_actions_scroll_with_content`——那一句写的正是被修掉的错误行为）：页头回执行为不变；页脚判据反过来——**不在**滚动区里、`model_footer.isAncestorOf(保存)`、且 y 在滚动区下沿之下。 |

### 未改动（看起来相关但故意没动）

| 文件 | 为什么不动 |
|---|---|
| `pet/assistant/panel.py` | 预算 8126 / 8196，本批零改动（本批的接线全在 `ai_settings.py`）。 |
| `pet/assistant/settings_host.py` | 外层正文滚动区与页头都没变；本批只用到 `host._body` 视口做判据。 |
| `pet/assistant/model_list.py` / `memory_list.py` | 列表行结构与 `_LIST_QSS` 不动（B7a 已把理由写在模块级常量上方）。 |
| `scripts/render_assistant_ui.py` | **verifier 与产品现状没有冲突**，一条判据都不用改：`verify_settings_models` 读的是"`settings-group` 三张白面 + 组间 24 + 短控件 ≤280/高 28 + 列表一行在用徽标 + 保存按钮自绘 28px"，页脚搬家不影响其中任何一条。它自己那句"页脚在页内滚动区的底部"的注释也随之过时了——按"优先信产品"口径只改注释，不动判据。 |

---

## 三、性能分析

**方法**：[`tools/settings_pinned_footer_perf.py`](../tools/settings_pinned_footer_perf.py)（随本批入库，可复跑）
环境：Windows 11 / Python 3.13.7 / PySide6（本仓锁定版）/ `QT_QPA_PLATFORM=offscreen` /
DPR 1.0 / 1440×900。同一份脚本在「页脚钉在底部（B7b 后）」与「页脚在页内（B7b 前，把
`ai_settings` 那一处替换逆向回去）」两种产品上各跑一遍，**每次一个进程**。

| 指标 | 页脚在页内（前） | 页脚钉底部（后） | 样本量 | 归属 |
|---|---|---|---|---|
| `open_settings()` 墙钟 | **6.1 / 6.7 / 7.1 ms**（3 个进程的中位数） | **11.1 / 11.3 / 11.6 / 10.9 / 12.1 ms**（5 个进程） | 每进程 15 次 | 打开设置页（一次性，不进稳态） |
| 切到「模型」页（含列表重画），1 / 7 / 20 模型 | 5.4 / 5.9 / 7.3 ms | 6.7 / 7.7 / 8.7 ms | 每档 9 次，两个进程 | 页切换 |
| 单行渲染边际 | — | **≈0.11 ms / 行**（6.7 → 8.7，+19 行 ⇒ +2.0 ms） | 同上 | 行数 × 渲染耗时 |
| 滚动条最大值（1 / 7 模型） | 141 / 461 | **158 / 478** | 4 组几何 | 页面确实还比视口高 |
| 内存（开/关设置页 30 轮后的 RSS） | 161.9 → 161.9 MB | **162.5 → 162.5 MB** | 30 轮 + `gc.collect()` | 无增长 |

**这个 +4.4 ~ +5.0 ms 是哪来的（A/B 归因，同一进程内两份世界）**：

| 世界 | `open_settings()` 中位数 |
|---|---|
| 页脚条可见（B7b 现状） | 16.2 ms |
| 页脚条 `hide()`（同结构、只把页脚藏起来） | 12.0 ms |

结论：差价主要是**页脚真的第一次被画出来**——改前它落在视口之外（几何实测 y = 795 /
1115，视口 755），Qt 从来没有绘制过它，所以"更快"其实是"少画一屏"。不是新结构的开销。
另外顺手排掉了一个**不是**原因的东西：早先版本用 `page.installEventFilter(self)` 跟住页宽，
A/B 之后确认它与回调版逐轮相同（11.1 vs 11.3 ms，噪声内），所以保留更简单的回调版，
并把"事件过滤器"从实现里删掉。

**逐条回答**：

1. **稳态开销**：**没变**。滚动时页脚是独立控件（不是滚动内容的一部分），滚动只重画
   滚动区视口；页脚条的 y 在滚动前后逐像素相同（683 → 683），没有额外重排。
2. **新增路径成本与触发频率**：`PinnedFooterBar._apply_axis()` 合成页宽与自身宽度做一次
   整数除法 + 一次 `setContentsMargins`；触发点只有两个——页脚条自己 resize、页面 resize
   （实测一次打开设置页共触发 **6** 次，其中 6 次全在**首次构建**；之后重复开/关都是 **0**
   次，没有共振/回流）。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**零**。没有新定时器、新线程、新文件 IO；新控件
   只有 1 个容器 `QWidget`、1 个 `QFrame`（1px 发丝线）与既有的页脚本体。
4. **内存与缓存**：30 轮开/关后 RSS **162.5 → 162.5 MB（+0.0）**；改前 161.9 → 161.9。
   没有新增缓存表、没有把页脚塞进任何全局登记表。

---

## 四、实机运行记录

**本机真实环境**（不是 CI、不是 mock）：Windows 11 / Python 3.13.7 / 真 Qt（渲染脚本
`QT_QPA_PLATFORM=offscreen` + 96 DPI + DPR 1，字体走本机 `msyh.ttc` 等真实字体）。
本批**未在打包产物上验**（见 §九）。

### 4.1 缺陷现场复现（改前）

```
$ QT_QPA_PLATFORM=offscreen python tools/settings_pinned_footer_perf.py     # 改前的产品
geometry {'width': 940,  'models': 1, 'viewport_h': 755, 'scroll_viewport_h': 735,
          'scroll_max': 141, 'page_h': 847,  'save_y': 795,  'save_h': 28,
          'save_y_scrolled': 654, 'footer_h': 847}
geometry {'width': 940,  'models': 7, 'viewport_h': 755, 'scroll_viewport_h': 735,
          'scroll_max': 461, 'page_h': 1167, 'save_y': 1115, 'save_h': 28,
          'save_y_scrolled': 654, 'footer_h': 1167}
geometry {'width': 1440, 'models': 1, ... 'save_y': 795,  'save_y_scrolled': 654}
geometry {'width': 1440, 'models': 7, ... 'save_y': 1115, 'save_y_scrolled': 654}
```

读法：`保存` 的顶边在 **795**（1 个模型）/ **1115**（7 个模型），而正文视口只有 **755** 高
⇒ **首屏根本看不到**；滚到底它上移 141 / 461px，位置随内容变。940 与 1440 同一组数字
——宽度不改变这条缺陷，只改变它有多早出现。

### 4.2 用户可见行为的确认（改后）

```
$ QT_QPA_PLATFORM=offscreen python tools/settings_pinned_footer_perf.py
geometry {'width': 940,  'models': 1, 'viewport_h': 755, 'scroll_viewport_h': 640,
          'scroll_max': 158, 'page_h': 769,  'save_y': 683, 'save_h': 28,
          'save_y_scrolled': 683, 'footer_h': 95}
geometry {'width': 940,  'models': 7, 'viewport_h': 755, 'scroll_viewport_h': 614,
          'scroll_max': 478, 'page_h': 1063, 'save_y': 683, 'save_h': 28,
          'save_y_scrolled': 683, 'footer_h': 121}
geometry {'width': 1440, 'models': 1, ... 'save_y': 683, 'save_y_scrolled': 683}
geometry {'width': 1440, 'models': 7, ... 'save_y': 683, 'save_y_scrolled': 683}
```

两档宽度 × 两种模型数：`683 + 28 = 711 ≤ 755`（首屏可见），**滚动前后 y 都是 683**。

视觉确认：`D:/dsh-pet-4.5/evidence/45/ui-shots/settings-models.png`（重渲于本次会话，
mtime **晚于** `pet/` 最后一次改动）——三组白面正常排下去，第三组"密钥与验证"在滚动区
下沿被裁（说明它在滚），下面一条极淡的发丝线与"正在读取模型列表…"、右下角蓝底「保存」
一起构成固定条；`settings-models.png` 的 (180,740)-(920,870) 裁切里能逐像素看到那条线
（`theme.LINE = #E3E0D9`）。

### 4.3 边界与失败路径

- **本该失败的那一档**：改前的产品上跑新断言会红（上面 4.1 就是它的读数：`inside=NO`）。
  这条判据不是"看代码像不像"，是把两档宽度、两种模型数都量一遍。
- **冲突态按钮**：`以我的为准再存` 默认 `hide()`，与「保存」同住页脚条；测试断言两者都在
  `model_footer` 里（搬走的是**整条**页脚，不是只有那枚按钮）。
- **未保存标记把页脚条撑高**：`add_model()` 走的是真用户路径，会置 `_mark_dirty(True)`，
  页脚条里那行「未保存的改动」（`unsaved_mark`）因此显形，页脚高度 95 → 121（+26 =
  标记 18 + 间距 8）；按钮位置不变（683 → 683）——页脚条自己长高，吃的是它自己的
  高度，正文视口从 640 让到 614。实测见 §三 的 `footer_h` 与 `scroll_viewport_h` 两列。
- **不许嵌套第二层**：`host._body.verticalScrollBar().maximum() == 0` 与"页签里只有一个
  `QScrollArea`"同时断言；容器里第二层滚动是这条改动最容易犯的错，判据先钉住。
- **无法自动验证的能力**：真打包产物上的观感（onedir 四个变体）本批**没有跑**——见 §九。

---

## 五、测试与验证

| 门 | 命令 | 结果（原始末行） |
|---|---|---|
| 保存可见性新断言 | `pytest -q tests/test_assistant_settings_visual_spec.py -k save_button_stays` | `2 passed, 21 deselected in 3.14s` |
| 回归（9 个设置族文件） | `pytest -q tests/test_assistant_settings_visual_spec.py tests/test_assistant_settings.py tests/test_assistant_settings_rows.py tests/test_assistant_settings_advanced.py tests/test_assistant_model_list.py tests/test_assistant_memory_list.py tests/test_assistant_settings_subpage.py tests/test_assistant_product_reset.py tests/test_assistant_six_page_style.py` | `171 passed in 35.27s` |
| 架构红线 | `pytest -q tests/test_architecture.py` | `22 passed in 7.07s` |
| 交付证据纪律 | `pytest -q tests/test_pr_report_discipline.py` | `487 passed`（含本报告的四章节与索引登记校验；与台账守卫合并跑为 `492 passed in 6.04s`） |
| 探测线程 | `pytest -q tests/test_assistant_probe_thread_lifetime.py` | `4 passed in 1.85s` |
| 静态检查 | `ruff check` 本批改动的 4 个 py 文件 + 新增的 `tools/settings_pinned_footer_perf.py` | 无输出（`All checks passed!`） |
| 渲染 | `python scripts/render_assistant_ui.py` | `Generated 21 PNGs (1440×900, 96 DPI, DPR 1).`，退出码 0 |
| 空白错误 | `git diff --check` | 无输出（exit 0；只有 CRLF 归一化 warning）。另对 16 个改动/新增文件逐行扫行尾空白：**0 处** |
| 台账守卫 | `pytest -q tests/test_docs_backlog.py` | `5 passed in 1.52s`（BACKLOG #84 五字段 + 远端编号 + 索引行数） |

**本节落笔时未跑**：全量 `pytest tests/`（本批只动助手设置页的呈现与三个测试；跨域模型/
生命周期/打包线程都没碰）。风险评估：`settings_rows.py` 是四页共用的原语文件，已用 9 个
设置族文件 171 条覆盖；`ai_settings.py` 的改动只落在模型页签的组装处，保存路径一行未动。
**收尾阶段补跑了**：全量四分片 `python scripts/ci_shards.py`，**19085 passed / 37 skipped /
1 failed**，那一条失败（e2e 清单基线过期）已重算闭环——见 **§十一**。

---

## 六、21 张场景图逐张结论

`python scripts/render_assistant_ui.py`（退出码 0，21 张，21:9 之外无其它尺寸；每张都
**重渲后自己看过**，看的是 1440×900 的原图，重点几张另做了裁切放大）。

| # | 文件 | 该体现什么 | 实际对不对 |
|---|---|---|---|
| 1 | `chat-empty.png` | 空态：一句「要我做点什么?」+ 三条建议（尾部「试试」标签，不是箭头）+ 底部输入区 | ✅ 三条建议、「试试」、输入框与发送键都在位 |
| 2 | `chat-ordinary-tool-call.png` | 普通一轮：用户气泡（全页唯一带底色圆角块）+ 头像 + 一行动作摘要（✓ 读取 项目笔记.md）+ 展开的输出 + 正文 | ✅ 层级正确，输出在动作行下面 |
| 3 | `chat-waiting.png` | 等第一段：头像 + 一个点 + 「想一想…」 | ✅ |
| 4 | `chat-failed.png` | 失败：红 ✗ + 「这一轮没做成。」+ 该行右端「重试」+ 下面一个装原始原因的框 | ✅ 三件都在，且原因不塞进结论那一行 |
| 5 | `chat-cancelled.png` | 取消：「停下了，这条没做完」+ 右端「接着做」 | ✅ |
| 6 | `chat-multi-step.png` | 多步工具链：三条动作行（展开/收起各一）+ 「3 步 · 收起」+ 正文 | ✅ 与 10（子任务）明显不同：这里是三条平行动作，没有父子缩进 |
| 7 | `chat-background-running-log.png` | 后台在跑：运行中一行 + 展开的日志 + pid/子进程事实 + 「65 秒 停止」+「保留运行」 | ✅ |
| 8 | `chat-approval.png` | 审批：盾牌 + 「需要授权」+ 问句 + 授权范围一句（不是 diff）+ 默认展开的一行摘要 + 拒绝/允许写入 | ✅ 范围句是「本次会话 30 分钟内，同一目标不再询问」，摘要「仅操作摘要 · 项目笔记.md: 补充三条待办」在下面，没有「查看改动」按钮 |
| 9 | `chat-model-question.png` | 模型提问：问句 + 两个选项 + 「先不回答」 | ✅ |
| 10 | `chat-subtask-tree-expanded.png` | 子任务树：父行 + 缩进的子行（✓ 已完成的那支展开着）+ 另一个子行的「取消这一个」 | ✅ 缩进与父子关系一眼看得出 |
| 11 | `chat-undo-available-card.png` | 可撤回：写入动作行 + 右端红色「撤销」 | ✅ |
| 12 | `chat-undo-no_effect.png` | 撤回不了（没改动目标文件）：一句「没撤回：这次写入没有改动目标文件，不用撤回」 | ✅ 与 13 不是同一句话 |
| 13 | `chat-undo-uncertain.png` | 撤回不了（可能改了）：一句「没撤回：写入中断，文件可能已经改动；无法安全撤回」 | ✅ 措辞与 12 明确不同（"没有改动" vs "可能已经改动"） |
| 14 | `settings-models.png` | **本轮重点**：三组（连接 / 模型 / 密钥与验证）+ 列表一行「在用」徽标 + **页脚钉在底部**（发丝线 + 状态行 + 保存） | ✅ 保存可见、发丝线在、第三组被滚动区下沿裁（说明确实在滚） |
| 15 | `settings-exec.png` | 对话偏好：三组（联网 / 窗口与任务 / 人设）；搜索关着时「搜索来源」置灰；**没有保存按钮**（即时写） | ✅ |
| 16 | `settings-memory.png` | 记忆：页首一句说明 + 列表行（正文 + 作用域·来源·时间 + 删除）+ 新增组；**没有表格** | ✅ 无表头、无网格线 |
| 17 | `settings-drawer.png` | 高级：执行引擎五条 + 工具两条 + 「诊断与数据」整组收起；无页脚保存 | ✅ |
| 18 | `settings-search-enabled.png` | 打开联网搜索后：开关变蓝、「搜索来源」可编辑、页头出现「已保存」回执 | ✅ |
| 19 | `settings-empty.png` | 再关掉搜索：开关回灰、来源重新置灰、页头回执还在 | ✅ |
| 20 | `pair-row-height.png` | 高级页那一行的控件不被行高裁（开关 28 + 行高 ≥ 28） | ✅ 引擎/助手动两枚开关都完整落在行里 |
| 21 | `settings-drawer-bottom.png` | 高级滚到底：最后一组展开后「旧数据迁移」那一行完整可见 | ✅ 诊断七行 + 只读目录 + 迁移行都在视口内 |

**看图发现的两处视觉欠账——已修（2026-11-21），打包实机待验**（看图时登记，不是本批引入、
也不在本批三件事里；登记在 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md`
§六「内部技术债」，见 §八 第 2 条）：`settings-drawer.png` / `pair-row-height.png` 里
「单回合最长」下拉与「外部工具超时」数字框当时画的是**平台原生箭头/上下按钮**
（`settings_visual.qss` 那时只给窗口作用域的 `QComboBox::down-arrow` 归过零），后者的数值
「10.000 秒」还被那两枚上下按钮压住。**修前**裁切证据：`pair-row-height.png` 的
(215,370)-(875,500)。

现状（本报告落笔时复核过源码与当次渲染）：`settings_visual.qss` 的
`QWidget#assistant-settings-page-drawer` 作用域补齐了 `QComboBox::down-arrow` 与
`QSpinBox/QDoubleSpinBox::up-button, ::down-button` 的归零（`width/height: 0`）；数字框的
宽不再由手写最小宽决定，改由它自己的 `sizeHint` 拿（`pet/assistant/settings_sections.py`
里 `Preferred` 策略 + `setMaximumWidth` 封顶）；显示从「10.000 秒」变成「10 秒」——
`SettingsSpinBox.trim_whole_decimals`（`pet/assistant/settings_visual.py:144`）只去尾零，
**精度与写盘格式一个字都没动**（12.5 仍显示「12.5 秒」，写盘仍是毫秒）。当次渲染
（`evidence/45/ui-shots/` 的 21 张，mtime **11-21 11:43**，晚于这两处源码改动）里
`pair-row-height.png` 能看到下拉只剩自绘折角（「30 分钟 ▾」一个箭头，没有第二枚原生三角）、
数字框读作「10 秒」且上下按钮位没有留白。**仍未验的是打包产物上的同两处观感**（本轮只重渲
源码树，没在 onedir 上开设置页）。

---

## 七、B7 收尾核对

### 7.1 表格真的没了

```
$ grep -rn "QTableWidget\|QTableView" pet/assistant/
pet/assistant/agent_pages.py:201:    为什么不再是 `QTableWidget`：……
pet/assistant/memory_list.py:6:这一页原来用两张 `QTableWidget`（主表 + 回收站表）：……
pet/assistant/__pycache__/agent_pages.cpython-313.pyc
pet/assistant/__pycache__/memory_list.cpython-313.pyc
```

两处命中都是**说明"为什么不用表格"的文档串**，没有任何实例化；`.pyc` 是构建缓存。
记忆页与工具页（技能 / MCP）现在都是 `QScrollArea` + 每行一个 widget。

### 7.2 `setStyleSheet` 逐处理由（33 处）

| 文件 | 处数 | 为什么留在 Python 侧 |
|---|---|---|
| `settings_host.py` | 2 | 一处是 `setStyleSheet(stylesheet())`——**就是**这份页面样式表的施加点；另一处 `setStyleSheet("")` 清掉被嵌入窗口自带的 `theme.stylesheet`，让宿主这份生效。属于机制本身 |
| `ai_settings_entry.py` | 1 | `assemble()` 里给独立装配的窗口施加 `theme.stylesheet(config)`：那条链上根本没有 `settings_visual.qss` |
| `panel.py` | 1 | 面板施加应用级样式表（`load_stylesheet`）的唯一点 |
| `model_list.py` | 5 | B7a 已写模块级理由：颜色挂在**动态生成的行**上（按属性匹配，每行带自己的序号），收进 qss 要把同一份颜色写第二处 |
| `memory_list.py` | 5 | 同上（B7a 已写，理由自述"与 `model_list._LIST_QSS` 同一条"） |
| `agent_pages.py` | 1 | **本批补的第三处**：行间发丝线要同时存在于页内宿主与独立装配窗口两个表面，qss 只管得住前一个（见 §二 表） |
| `harness_lane.py` | 9 | 审批卡片的零件（盾牌、范围句、摘要框、允许/拒绝两枚按钮）是**按状态现算**的（`f-string` 里带 `theme.INK_MUTED` 与状态色），且这张卡还有 offscreen 自检直接读 `_APPROVAL_DIFF_STYLE`；这是"chat 卡片"的表面，不在设置页那份 qss 的作用域里 |
| `cards.py` | 8 | 同一类：消息卡按状态改单值颜色（失败红 `#C8372D` / 灰 `#8A9099`）、失败态要摘掉气泡底；这是 `assistant_styles.qss` 之外的**逐状态覆盖** |
| `background_view.py` | 1 | 后台服务状态点按符号查 `STATUS_COLORS`，一行一色 |

**审计口径**：设置页那份 qss（`settings_visual.qss`）的作用域内，只有三处颜色规则留在
Python 侧，三处**都**写了理由（前两处 B7a，第三处本批）。其余 30 处要么是"施加样式表"
这个动作本身，要么属于 chat 卡片/后台行那两张别的表面。

---

## 八、后续待办

1. **（规格「已裁定」#14，本批不做）多连接只能加不能删**：`ai_settings.py` 里没有"删除连接"的
   入口，「已保存连接」那一行只有下拉 + 「添加连接」。按用户裁定**保持现状**（只加不减），
   本批不实现删除，也不假装有。已登记 [`docs/BACKLOG.md`](BACKLOG.md) 第 **84** 条（`## 多连接多模型：删除连接的入口（规格「已裁定」#14：本批不做，只加不减）`，索引表同号 `规格 #14`），`tests/test_docs_backlog.py` 5 passed。
2. ~~**高级页两枚控件画的是平台原生箭头**（§六 末）~~ → **已修（2026-11-21），打包实机待验**：
   原先 `单回合最长` 的 `QComboBox` 与 `外部工具超时` 的 `QDoubleSpinBox` 画的是平台原生
   箭头/上下按钮，「外部工具超时」的数值还被那两枚按钮压住（读不全——这一条是真缺陷）。
   已在 `settings_visual.qss` 的 `QWidget#assistant-settings-page-drawer` 作用域把
   `::down-arrow` 与 `::up-button` / `::down-button` 归零，数字框宽度改由自己的 `sizeHint`
   拿（`Preferred` 策略 + 最大宽封顶，不再手写最小宽赌正好放得下），显示从「10.000 秒」
   改成「10 秒」（`SettingsSpinBox.trim_whole_decimals`，精度与写盘格式不变）。**当次渲染
   里已看过**（`pair-row-height.png`，11-21 11:43，晚于这两处源码改动）；还差的是打包产物
   上的观感。这条**没有远端 issue**，原登记在
   `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` §六「内部技术债」——
   那份台账本轮**未改**（不在本批改动范围内），它的状态需要单独更新成"已修、待打包实机验"。
3. **模型页的"未保存标记"没有独立判据**：`unsaved_mark` 现在与页脚一起搬了，但"什么时候
   该显示"这条规则没有专门用例（本批只断言它住在页脚条里）。属于 B7a 遗留，不是本批引入。
4. **打包产物上的观感未验**：本批只在源码树 + offscreen 渲染上验过；onedir 四变体、真实
   DPI/缩放下的发丝线粗细与页脚条位置都还没看（见 §九）。

---

## 九、已知限制与风险 / 回滚

- **回滚**：本批是纯呈现层改动（页脚位置 + 一条 qss 规则 + 一个 1px 线 + 测试）。`git
  revert` 之后没有残留状态：不新增配置键、不写盘、不做迁移、没有落盘数据格式变化。
  回滚后「保存」会重新落回页内滚动区的底部（用户抱怨的那个状态），其它一切照旧。
- **限制**：
  - 页脚条的右侧让位依赖"滚动条宽度"这一平台事实（`self.width() - page.width()`）；换
    平台/换 DPI 后它等于当时的滚动条实际占位，不需要新常量，但也**没有在 macOS/Linux
    上量过**。
  - 页脚条在滚动条"刚好出现/消失"的边界上做了跟随（`page.on_resize`），实测一次打开共
    6 次重算、之后 0 次；没有在"内容高度连续抖动的极端情形"下测过是否可见闪烁。
  - 首屏可见这条断言成立的前提是**设置正文本身不滚**（外层 `maximum() == 0`），判据里
    已经同时断言了这一条；若将来给设置页加页头折叠之类会让外壳滚动的东西，这条要一起复看。

---

## 十、收口阶段修掉的缺陷（2026-11-21 同日，重构后清扫）

> B0–B7b 合进来之后的同一天里又清了一遍：重构自己带出来的、原本就在但一直没判据的、
> 以及清扫时撞见的回归。§10.1–§10.14 每条四段：**现象 / 根因（`path:line`）/ 判据 / 改法**；
> §10.15 不是缺陷，是这一批**没闭环**的那件事。除 §10.2 记的是内核（另一棵工作树），
> 落点都在本仓库。

### 10.1 P0：探测线程把整个进程打死

- **现象**：设置页探测（探 `/models`）在跑的时候关窗、或测试里把设置窗 `deleteLater()`，
  进程以 **`0xC0000409`**（`__fastfail`）静默退出——没有 Python traceback、没有 stderr，
  pytest 连一行摘要都来不及打。排查时看起来像"测试莫名其妙消失"。
- **根因**：`pet/assistant/ai_settings.py:226` 的 `_ProbeThread` 把设置窗当 Qt 父对象；
  窗口析构而线程仍在跑时，Qt 6.11 的 `~QThread` 直接 `qFatal`。产品的 `closeEvent`
  「探测中不许关」只堵了用户点叉这一条路，**窗口析构 / 父对象析构 / 应用退出**三条路都绕过去了。
- **判据**：三条原本把 pytest 进程打死的用例（删窗 / 析构父对象 / 退出应用）现在退出码 **0**；
  守卫 `tests/test_assistant_probe_thread_lifetime.py`（4 passed）。
- **改法**：线程不再有 Qt 父对象，存活权交给模块级登记表 `_LIVE_PROBES`
  （`ai_settings.py:308`）+ `shutdown_live_probes()`（`:311`），接到 `aboutToQuit`
  （`:359`，`DirectConnection`）。

### 10.2 内核 P1：验证器的 reader 线程活过回合

- **现象**：一次 verification 返回之后，stdout/stderr 两条读者线程还活着（记录里如实写着
  **2**）；下一次运行在同一进程里又开两条管道。后代进程持有管道写端时，读者永远等不到 EOF。
- **根因**：内核 `crates/pet-loop/src/verify.rs` 的 reader 是 **detached 线程**，主流程只
  放弃等待、不负责收口。
- **落点不在产品树**：这条修复在**独立的内核工作树** `D:/dsh-pet-4.5/worktrees/harness-4.5`，
  不是产品树 `D:/dsh-pet-wt-main`（产品树里没有 `crates/`，也不构建 Rust）。本报告其它条目
  的落点都在产品树，只有这一条在另一棵树。
- **判据**：新增 `a_run_closes_its_readers_before_it_returns`（`verify.rs:1868`）**先红**
  （`left: 2, right: 0`）后绿。
- **本轮已复核（2026-11-21，都在那棵内核工作树上跑的）**：`cargo test -p pet-loop`
  **69 passed**；`cargo build -p pet-harness --release` 成功；`cargo fmt --check` 与
  `cargo clippy` **无告警**。
- **改法**：reader 改成"可问询的管道状态"（停止旗标 + `PIPE_WAIT_MS` 轮询），主流程返回前
  做有界 `close(250ms)`（`verify.rs:638`，常量 `READER_STOP_MS` 在 `:114`，调用点 `:817`），
  收不干净的条数如实记进 `readers_alive`（`:265`）。

### 10.3 桌宠 tick 崩溃回归

- **现象**：某个素材包的降级 clip（`NoFrameApiClip.currentFrameNumber = None`）一进 tick，
  `advance()` 抛 `TypeError`，那一次 tick 整条断掉——同屏其它精灵一起停一拍。
- **根因**：`pet/pet_sprite.py:1645` 的 `_current_frame_sig` 只接 `AttributeError`，接不住
  "**属性存在但值是 `None`**"这一档降级。
- **判据**：`tests/test_sprite_move_tail.py` 连跑三遍全绿。
- **改法**：新增模块函数 `_clip_frame_number()`（`pet_sprite.py:311`），用 `callable()`
  判据取值，替换三处同型写法（`:1650`、`:1668`、`:1875`）。

### 10.4 动作行高双真值

- **现象**：同一行里出现 28 与 24 两种行高——展开按钮 28、紧挨着的「停止」24，整行被最高的
  那个撑到 28，`cards.py` 里所有 `setFixedHeight(ACTION_ROW_HEIGHT)` 被静默压掉。
- **根因**：令牌 `pet/assistant/theme.py:179` `ACTION_ROW_HEIGHT = 24` 与
  `pet/assistant/assistant_styles.qss` 把 `#assistant-inline-disclosure` /
  `#assistant-runtime-row` 钉成 28 冲突；QSS 赢。
- **判据**：`tests/test_chat_page_form.py::test_action_row_height_has_one_truth`（`:60`）
  **先红**（28 vs 24）后绿。
- **改法**：删掉 QSS 那几处钉高——连同一条把下限擦成 0 的 `min-height: 0`；只删一半会把
  按钮塌到 **13px**。

### 10.5 控件显隐之后行高不收（9 处调用点已修）

- **现象**：行内 / 行级控件显隐之后父布局仍用旧 `sizeHint`，在组底留一块死白。实测两处：
  模型页「协议」行藏起来后组高 **287** 不回 **238**；「能力声明」收起后「模型」组仍占
  **402**，把下一组顶出视口。
- **根因**：`pet/assistant/settings_rows.py` 的行与组都是 Fixed 策略，`setVisible()` 不会
  让父布局丢掉缓存那一格。
- **判据**：8 条**精确相等**断言先红后绿（含
  `tests/test_assistant_settings_rows.py::test_collapsing_a_detail_again_gives_the_group_height_back`）。
- **改法**：行原语新增 `sync_height()`（`settings_rows.py:141`，"先清队、再逐层失效、
  再清队"的**两次结算**），`SettingsRow`（`:331`）与 `SettingsGroup`（`:426`）各一个入口，
  9 处调用点。
- **口径（别把 9 当成总数）**：这 **9 处是已修复的调用点数**，不等于设置子树里
  `setVisible()` 的总数——两件事不是同一个计数，所以它不能当"这类缺陷只有九处"的证据。
  本轮**没有证实**存在第 10 处同型遗漏，也没有声称不存在。同型的判据是**形状**不是数量：
  只有「行 / 组是纵向 `Fixed`、显隐之后父布局仍缓存旧的 `sizeHint`」这一种才构成同型
  （`settings_rows.py` 的行与组恰好是 Fixed；别处那些显隐控件不一定是这种策略，也就不会
  踩到同一个坑）。

### 10.6 设置页嵌套滚动

- **现象**：外层 `assistant-page-scroll` 多出 **69~373** 的滚动范围，首屏那枚「保存」被推出
  可视区——用户看到的是"设置页能滚，但滚不到保存"。
- **根因**：外层正文带 height-for-width，被撑到 **564** 而视口 **495**；两条滚动面同时活。
- **判据**：`tests/test_assistant_panel.py::test_settings_page_scrolls_instead_of_squeezing_its_rows`
  （`:876`）从"某一拍某一页"改成"**五块正文 × 940/1440 两档 × 每一拍 + 恰好一层滚动**"；
  两处人为破坏（改回按 hfw 定高 / 摘掉 `rangeChanged` 兜底）都能变红。
- **改法**：`pet/assistant/settings_host.py:260` 的 `_pin_body()` 把外层正文 `maximumHeight`
  钉成视口高，`rangeChanged`（`:281`）兜底收回去。
- **成立范围（不是普遍证明）**：上面这条"外层恒不可滚"只在**用例覆盖到的那几种布局、窗口
  尺寸（940 / 1440，以及 860 / 900 窄档）与事件路径**上成立。`_pin_body()` 自己有一支
  `height <= 0` 的早退——视口高为 0 时它**直接跳过并依赖后续的 `resize` / `showEvent` 再钉
  一次**，所以"钉住"这件事在那一刻还没有发生。因此它**不能**当作"任意窗口尺寸与任意 DPI
  下外层都不可滚"的普遍证明；没量过的尺寸、缩放档与混合 DPI 仍属未验（见 §九）。

### 10.7 记忆列表首帧只画一行

- **现象**：记忆列表第一帧只画出一行，`maximumHeight` 是 **58 / 39**（应 **97 / 0**），还多
  一条滚动条。
- **根因**：`pet/assistant/memory_list.py:389` 的 `_sync_height` 在行还没按最终宽度排完时
  就把 `maximumHeight` 焊死。
- **判据**：`tests/test_assistant_memory_list.py::test_the_memory_list_is_finished_on_the_first_frame`
  （`:309`）。
- **改法**：高度只由 `sizeHint` 决定，`_sync_height` 只调 `updateGeometry()`。

### 10.8 模型页的保存按钮要滚下去才看得见

- **现象**：七个模型时页高 **1063** / 滚动视口 **614**，那枚唯一的「保存」落在滚动区底部之外。
- **根因**：页脚（未保存标记 + 状态行 + 「以我的为准再存」+ 保存）是页内滚动内容的最后一块。
- **判据**：`tests/test_assistant_settings_visual_spec.py::test_the_save_button_stays_in_the_first_screen_and_never_moves_with_the_scroll`
  （`:266`，940 / 1440 两档）：`save_y` 滚动前后恒 **683**，首屏可见。
- **改法**：页脚移出滚动区，钉成 `PinnedFooterBar`（`pet/assistant/settings_rows.py:583`）。

### 10.9 四页页头与组面差 8px

- **现象**：四页的页头左沿与组面左沿差 **8px**，切页时页头横向跳一下。
- **根因**：页头按**外框**宽算轴，而页面被页内滚动条吃掉 8px。
- **判据**：`tests/test_assistant_settings_visual_spec.py:901`（四页偏差 **0**）与 `:932`
  （切页页头不跳），两条都过。
- **改法**：`axis_margins`（`settings_rows.py:455`）/ `ContentAxis`（`:461`）收成**唯一**一份
  轴算术，页头读当前可见页的视口宽；四页统一同一个滚动容器。

### 10.10 组标题被宿主 QSS 压成 13px

- **现象**：四页组标题与行标题同级（13px），Python 侧 `setFont(14)` 不生效。
- **根因**：`pet/assistant/settings_visual.qss` 里泛化的 `QLabel{13px}` 优先级高于 `setFont`。
- **判据**：四页实测 **14 / 600**。
- **改法**：`settings_visual.qss:330` 起加一条带 ID 提权的组标题规则
  （`QWidget#assistant-settings-host QLabel#settings-group-title, QDialog#ai-settings-window …`）。

### 10.11 测试环境依赖两处

- **现象**：`tests/test_agent_headless_attachments.py` 吃一个未声明的 `python-docx`；
  `test_voice_chime_service.py` 的 51 条因 venv 缺 `edge-tts` 全红。
- **根因**：前者用了 `requirements.txt` 里没有的包；后者 `requirements.txt:33` 已声明
  `edge-tts>=7.3.1,<8`，但这台机器的 venv 没装。
- **判据**：两份文件现在全绿；语音那 51 条**按声明版本装回**后直接绿，断言一条没改。
- **改法**：docx 那份改用仓库既有的 `tests/test_agent_docx.build_docx`（纯标准库造 OOXML，
  与两条 harness 附件 e2e 同一份），不做依赖降级；`edge-tts` 按 `requirements.txt` 声明版本装回。

### 10.12 e2e 清单基线重算

- **现象**：清单与当前树对不上，新增用例没有基线可比。
- **根因**：本批新增用例后没重算基线。
- **判据**：`python -B -m tests.product_e2e_manifest --update` → **124 文件 / 2199 用例 →
  129 / 2264**。
- **改法**：按上面那条命令重算（落盘 `tests/product_e2e_baseline.json`）。

### 10.13 品牌守卫精确化

- **现象**：`docs/INDEX.md` 的一行索引复述了一份**已被排除**的调研文档摘要，把被禁的品牌名
  一起搬进了索引；而整份 `docs/INDEX.md` 当时是整文件豁免的。
- **根因**：豁免粒度是"整个文件"，而不是"这一行链到的目标是否也被同一谓词豁免"。
- **判据**：`tests/test_desktop_pet_features.py:2817`（严格扫描）与 `:2833`
  （索引里含品牌名的行，其链接目标必须也被同一谓词豁免）两条都过。
- **改法**：把那一行改成**精确豁免**，并新增上面那条索引行守卫（整文件漏口收成逐行判据）。

### 10.14 总账纠偏与 138 条核销

- **现象**：`D:/dsh-pet-4.5/docs/status/4.5-RELEASE-STATUS-LEDGER-2026-11-21.md` 里 11 处
  描述已与代码不符（**6.14 / 6.7 / 6.8 / 6.11 / 3.5 / 9.2 / 6.2 / 6.12 / 4.4 / 1.1 摘要** 等）。
- **根因**：条目写在批次落地之前，后续批次删改机制 / 撤掉入口之后没人回填。
- **判据**：138 条逐条核销——**已落地 130 / 部分落地 6 / 与描述不符 2（已修正）/ 未落地 0 /
  无法判定 0**，落在总账新增的 §2.11。
- **改法**：核销修正只改描述、**条目号不变**，已落地与"不符（已修正）"分档计，不并入 130。

### 10.15 未闭环：包里的内核不是当前内核源码

- **这是什么**：产品树里 `build/harness-bundle/pet-harness.exe`（`builtAt`
  `2026-11-20T18:44:43Z`）与三份 `dist-onedir/*` 里的内核二进制**都早于内核源码**；gif / webm
  那三个包里的那份还早于 **11-19** 的内核改动（`dist-onedir/*/_internal/bin/pet-harness.exe`
  的时间戳是 **2026-11-18 22:56~23:13**）。
- **为什么此刻不可证**：内核工作树 `D:\dsh-pet-4.5\worktrees\harness-4.5` 的 `main` 分支
  "没有任何 commit"，`build/harness-bundle/pet-harness.manifest.json` 里 `source.commit`
  因此是 **`null`**——"包内就是当前源码"这句话现在**没有任何证据能支撑**。
- **结论（发布前必须做）**：重跑完整 `stage`，**不能用 `-SkipBuild`**。在重打之前，§10.2 那条
  内核修复只在源码树成立，**不许**说成"包里也修好了"。
- **本条落笔后已执行**：按上面那条要求跑了完整 stage（cargo 重新编译，不是命中缓存），
  包里的内核换成了当前源码编出来的那一份——见 **§11.2**。但 `source.commit` 仍然是 `null`
  （见 **§11.3**），所以"机器锚定到某一份源码"这件事**仍未闭环**。

---

## 十一、最终门禁与打包（2026-11-21 收尾）

> 本节记的是**收尾这一轮**跑出来的数，不是前面各节落笔时的快照。凡是没跑完的，就写"没跑完"。

### 11.1 全量四分片门禁

命令 `python scripts/ci_shards.py`，日志 `D:/dsh-pet-4.5/evidence/45/product-shards-gate-2026-11-21.log`
（32,006 字节，mtime 11-21 12:50）。走分片而不是单进程跑全量，理由写在 `AGENTS.md` 的
CI 成本纪律里：Windows 上单进程跑到约 2/3 处会偶发 access violation，且崩点漂移会把归因带偏。

| 片 | 覆盖 | 结果 | 用时 |
|---|---|---|---|
| 1/4 | `tests/test_action_sound.py` … `tests/test_assistant_settings_rows.py`（220 文件） | **4862 passed / 5 skipped / 0 failed** | 1069.43s |
| 2/4 | `tests/test_assistant_settings_search.py` … `tests/test_harness_client_rewind.py`（221 文件） | **4676 passed / 12 skipped / 0 failed** | 912.21s |
| 3/4 | `tests/test_harness_client_stdio.py` … `tests/test_pet_sprite_bind_clip_started.py`（221 文件） | **4342 passed / 9 skipped / 0 failed** | 752.93s |
| 4/4 | `tests/test_pet_sprite_geometry_memo.py` … `tests/test_write_trust_wiring.py`（220 文件） | 5205 passed / 11 skipped / **1 failed** | 1173.97s |
| 合计 | 882 文件 | **19085 passed / 37 skipped / 1 failed（已闭环）** | ≈ 3908s |

唯一失败是 `tests/test_product_e2e_manifest.py::test_the_manifest_matches_the_suite`——本批
新增/改动用例之后 e2e 清单的**基线过期**，是基线数字的问题，不是产品行为的问题。按仓库既有
入口重算，然后复跑那两份守卫：

```
$ python -B -m tests.product_e2e_manifest --update
→ tests/product_e2e_baseline.json：129 文件 / 2268 用例（mtime 11-21 12:51）

$ python -m pytest tests/test_product_e2e_manifest.py tests/test_pr_report_discipline.py -q
492 passed in 17.79s
```

口径提醒：§10.12 记的 `129 / 2264` 是**那次**重算的结果，收尾这一轮用例又多了几条，
重算后是 `129 / 2268`——两个数不冲突，是两次重算（落盘的那一份现在是后者）。

### 11.2 Harness 内核重打

```
$ python scripts/build_harness_bundle.py stage --staging build/harness-bundle
```

- cargo **真的重新编译了 58.43s**（没有用 `-SkipBuild`，也不是命中缓存）;
- 产物 `build/harness-bundle/pet-harness.exe`：**25,623,040 bytes**，`sha256`
  `802c8f2cdecf8eda877900c5f6f13b984bbc045761ae93962fd6a5a056f3b046`（前缀 **`802c8f2c…`**）;
- manifest：`source.root = D:\dsh-pet-4.5\worktrees\harness-4.5`、
  `cargoLockSha256 = b26fcea5…`、`source.commit = null`;
- **manifest 里的 `sha256` / `size` 与产物逐字节一致**——这是"manifest 说的就是这份二进制"
  的唯一机器证据，已核。

一个必须记下来的坑：**`builtAt` 每 stage 一次就刷新一次，所以它不是一个时间点，是一条每次
都会变的记录**。收尾先独立跑过一次 stage（`builtAt 2026-11-21T04:52:34Z`）；紧接的四变体
构建在**每个变体**开跑前又各 stage 一次（日志里四次 `[harness] staged: …`，cargo 都是
**0.8s**，命中已编译产物、不重编译），`builtAt` 因此被刷了四次，现在盘上落的是**最后一次**
——`gif` 变体 05:19:36Z 起跑那一次，写下的值是 **`2026-11-21T05:19:41Z`**。五次 stage 的
`sha256` 全是 `802c8f2c…`（同一份二进制）。所以 **`builtAt` 不能当源码锚点**（也不能拿任一
单次的值代表"这四包是什么时候打的"），`sha256` 才能。

### 11.3 `source.commit = null`：发布流程的缺口，不是代码缺陷

内核工作树 `D:/dsh-pet-4.5/worktrees/harness-4.5` 至今**没有任何 commit**，没有可引用的对象，
`manifest.source.commit` 只能是 `null`。后果说清楚：

- "包内这份二进制对应哪一份源码"目前只能靠 `builtAt` + `source.root` + `cargoLockSha256`
  三个字段**推断**（而 `builtAt` 还每次 stage 都变，见 §11.2），**不能机器锚定到某个 commit**;
- 这不是 §10.2 那条修复的问题：它在源码树的判据是先红后绿、`cargo test -p pet-loop` 69 passed;
- 这是**发布流程层面**的缺口。补法只有一条——内核工作树先落一次 commit，再重打，`commit`
  才会有值。本轮**不替它宣布已闭环**。

### 11.4 安装包没做（本机缺工具链）

- `-Installer` 那一步做不了：本机 `ISCC` 不在 PATH，`Program Files` 与 `Program Files (x86)`
  下也没有 Inno Setup 目录（`Find-ISCC` 的四个来源全落空）;
- 所以本轮只能出 **onedir + zip**，没有 setup.exe;
- 安装包由 CI 的 `.github/workflows/build-windows.yml` 出：它先用 choco 装 Inno Setup、定位
  `ISCC.exe`、写进 `$env:INNO_ISCC`，再走同一个构建脚本的 `-Installer`。本地没有等价工具链时
  不伪造这一步。

### 11.5 构建机环境变更（如实记）

- 项目 venv `D:/dsh-pet-src/.venv` 本轮补装两件：`edge-tts` **7.3.1**（`requirements.txt:33`
  本来就声明 `>=7.3.1,<8`，只是这台机器的 venv 没装）与 `pyinstaller` **6.22.3**（CI 那条
  `pip install -r requirements.txt pyinstaller pytest` **没有 pin 版本**）;
- 一处必须点明的差异：本轮四变体构建**实际用的解释器不是那个 venv**——构建日志写的是
  `Python environment: C:\Users\me\AppData\Local\Programs\Python\Python313`，`python -m
  PyInstaller` 起的是全局 Python 3.13.7，它带的 PyInstaller 是 **6.22.2**（venv 里那件
  6.22.3 没参与这次打包）。两个版本号并存这件事不藏；真要 pin，得先决定"打包用哪个解释器"，
  那是构建脚本的改动，**不在本轮**（本轮只许改文档）。

### 11.6 四变体 onedir 构建（已完成：四个 `EXIT=0`）

`powershell -File scripts/build_onedir.ps1 -Variant <v>` 逐个跑，日志
`D:/dsh-pet-4.5/evidence/45/pack-final-2026-11-21.log`（159,541 字节，mtime 13:24）。
四行 `VARIANT … EXIT=0` 全在，**没有一个变体失败**：

| 变体 | 起跑（UTC，日志行） | 收尾（zip mtime） | exit | onedir 目录 | `_internal/assets` | portable zip |
|---|---|---:|---:|---:|---:|---:|
| webm-chat | 04:52:45Z | 05:05 | 0 | 595 MB | 173 MB | 353.3 MB / 370,429,035 B |
| webm | 05:05:52Z | 05:14 | 0 | 587 MB | 173 MB | 347.5 MB / 364,332,942 B |
| gif-chat | 05:14:21Z | 05:19 | 0 | 1292 MB | 871 MB | 1034.2 MB / 1,084,397,276 B |
| gif | 05:19:36Z | 05:24 | 0 | 1284 MB | 871 MB | 1028.3 MB / 1,078,299,929 B |

口径：目录体积与 assets 是 `du -sm`（MiB）；zip 那一列同时给构建脚本自报的 MB 与
`ls -l` 的字节数。收尾时间取的是 zip 文件的 mtime（日志的 `EXIT=` 行不带时间戳，不去猜）。

**体积这件事先说清，它不是缺陷**：gif 两个变体 1292 / 1284 MB（assets 各 871 MB），
webm 两个变体 595 / 587 MB（assets 各 173 MB）。差别**只来自素材目录**——`scripts/build_onedir.ps1:290-291`
把 `assets/characters_gif` 打进 gif 变体、`assets/characters` 打进 webm 变体，GIF 素材本身
就大（871 MB vs 173 MB，约 5 倍）。这是**既有的变体设计**，不是本轮引入的膨胀；同一素材族的
chat / no-chat 两份体积只差 8 MB，也说明 chat 子系统不是那个量级的来源。

每个变体都跑过、都过的门（次数 = 日志里该行出现的次数）：

| 门 | 次数 | 日志证据（webm-chat 那次为例） |
|---|---:|---|
| Qt 运行时校验 | 4 | `[Qt] Runtime validation OK` |
| slim | 4 | webm-chat / gif-chat `removed 123 files, freed 75.85 MB`；webm / gif `removed 125 files, freed 80.29 MB` |
| 开发素材裁剪 | 4 | `[assets] removed 22962 file(s) of developer-only material` |
| 中文编码自检 | 4 | `[encoding-check] PASS` |
| harness 产物门禁 | 4 | `[harness] 产物校验通过：version=0.1.0 sha256=802c8f2c…` |
| PresentMon 三项一致 | 8（每包 2 次：源码树一次 + 产物一次） | `OK: 帧率采集后端完整（名称 / sha256 / x86-64 三项一致）` |
| rapidocr 引擎模块 + 3 模型 + 2 配置 | 4 | `引擎模块 pet.screen_capture.ocr / ocr_worker：OK`、三个 `.onnx` 逐项 OK、`config.yaml` / `default_models.yaml` OK |
| TTS 栈 | 4 | `[tts] bundle TTS stack OK (edge-tts 7.3.1; 28 modules required, …)`——chat 变体 **3308** frozen、no-chat 变体 **3114** frozen，28 个必需模块两边都齐 |
| DLL 链 | 4 | `OK: Shiboken` / `QtCore` / `QtGui` / `QtWidgets` → `ALL OK` |
| 主程序启动 | 4 | `[smoke] exe started OK`（窗口出现 11.4 / 3.4 / 2.9 / 2.9 s） |
| 设置窗启动 | 4 | `[smoke] --settings started OK`（2.1 / 1.9 / 1.8 / 1.9 s） |
| portable zip 打包 | 4 | `[2/3] Packing portable zip...` |

**四个包的 Harness 内核是同一份**：`dist-onedir/*/_internal/bin/pet-harness.exe` 四个文件的
`sha256` 前缀**全部是 `802c8f2cdecf8eda`**、大小都是 **25,623,040 bytes**，与 staging 的
`build/harness-bundle/pet-harness.exe` **逐字节相同**（本次逐个 `sha256sum` 核过）。所以
Astra 之前点出的"3/4 个包里的内核陈旧"这一条**已闭环**；`source.commit = null` 是另一件事，
见 §11.3。

本轮**没有产出 `*-setup.exe`**：`dist-onedir/` 里那四个 `setup.exe` 是 **11-18 00:58 ~ 01:29**
的旧产物，不是本轮结果（原因见 §11.4）。

### 11.7 打包实机冒烟（四包逐个跑）

脚本 `.scratch/real-smoke/run.py`（本轮的临时探针，未入库），对四个 onedir 目录**逐个**做四件事：
包内内核 `doctor`（隔离的临时 `--root` / `--workspace`，不与本机真实数据根共用）→ 启动桌宠 exe
（`--slot 0`）→ 12 s 后确认进程仍存活 → 用既有帧探针
`D:/dsh-pet-4.5/evidence/45/pet-probe-2026-11-21/frame_probe.py`（50 帧 / 80 ms）抓每个可见窗，
统计"有像素变化"的帧数与非黑像素比例 → 枚举可见窗查越屏。原始记录
`.scratch/real-smoke/report.json`（150,742 字节，mtime 13:27）。

| 变体 | 包内 `doctor` | 12 s 保活 | overlay 有变化帧 | overlay 非黑占比 | 越屏 |
|---|---|---|---:|---:|---|
| webm-chat | exit 0 | True | 49/50 | 1.79% ~ 2.26% | 全部 `False` |
| webm | exit 0 | True | 49/50 | 0.40% ~ 0.56% | 全部 `False` |
| gif-chat | exit 0 | True | 49/50 | 0.54% ~ 0.57% | 全部 `False` |
| gif | exit 0 | True | 49/50 | 0.54% ~ 0.58% | 全部 `False` |

- **内核能跑**：`<包>/_internal/bin/pet-harness.exe doctor --root <临时根> --workspace <临时工作区>`
  四包 **4/4 exit 0**、`stderr` 空 —— "包里的内核不只是文件在，还能起来干活"；
- **桌宠不是"起了就退"**：四包 **4/4** 在 12 秒后仍存活；
- **动画在动**：四包各有一个全屏 overlay 窗（2560×1392，`topmost`），**49/50 帧有像素变化**，
  非黑像素 0.40% ~ 2.26%（overlay 大部分是透明的，这个比例本来就低）；
- **另有一个静态小窗，那是正常的**：webm / gif-chat / gif 三包各有一个 **194×44** 的静态表面
  （非黑 **65.84%**），50 帧**0 变化**；webm-chat 的对应表面是 **617×44**（非黑 70.64%），
  50 帧里 5 帧变化。这类气泡/岛状表面本来就不该逐帧动，**不记作"动画失败"** —— 判动画看的是
  那个 overlay 窗。这条写出来是因为"某窗 0/50 变化"最容易被误读成缺陷；
- **不出屏**：四包的全部可见窗 `out_of_screen` 都是 `False`。
- **本项只证明"包能起、动画在动、不出屏"**。设置页在打包产物上的**观感**（发丝线粗细、页脚条
  位置、真实 DPI）仍然没看过，见 §八 第 4 条。

### 11.8 仍未做的事（不得据此说"可以发布"）

| # | 没做 | 现状 / 原因 |
|---|---|---|
| 1 | **安装包（`-Installer`）** | 本机缺 Inno Setup：`ISCC` 不在 PATH，`Program Files` 与 `Program Files (x86)` 下也没有安装目录 ⇒ 本轮只出 **onedir + portable zip**，没有本轮产出的 setup.exe。详见 §11.4；安装包由 CI 的 `build-windows.yml` 出，本地没有等价工具链时不伪造这一步。 |
| 2 | **干净 VM 上的安装 / 升级 / 回滚 / 卸载** | 四包**一次都没做**。本轮连 setup 都没有，这项无从谈起；即便有了 setup，也需要一台没有开发环境的机器真跑一遍。 |
| 3 | **`source.commit` 仍是 `null`** | 内核工作树零 commit。包内二进制与哪份源码对应，只能靠 `builtAt` + `source.root` + `cargoLockSha256` **推断**，不能机器锚定。详见 §11.3。 |
| 4 | 打包解释器不是项目 venv | 本轮用 PATH 上的全局 Python 3.13 + PyInstaller 6.22.2，不是 `D:/dsh-pet-src/.venv`（3.11）。这是仓库既有行为（CI 也另装一套再打），本轮没改。详见 §11.5。 |
| 5 | 设置页在打包产物上的观感 | 见 §11.7 末条与 §八 第 4 条。 |
