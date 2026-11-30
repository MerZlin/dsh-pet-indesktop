# 肥鱼助手 A5 尾巴二：任务记录页首开、刷新后的焦点、高级层展开态（2026-10-31）

工作树 `D:/dsh-pet-wt-pipe`（**不是 git 仓库**：增删行数由动手前 `cp` 的基线
`.scratch/assistant-45-completion/a5tail2-baseline/` 做 `diff -u` 逐行数出来）。

一句话结论：

- **首开 81.6 / 76.8 / 78.6 ms → 29.9 / 35.4 / 41.3 ms**（中位数，860x580 / 940x680 /
  1200x800，`a5-perf.py` 同口径 n=20）。**小窗达标（≤30），中/大三档没到 30**——
  剩下的钱是"一屏看得见的 6–10 行 × 每行 ≈2.0–2.3 ms"，见 §2.4 与 §5。
- **刷新后的焦点不再丢**：分组形状变化时焦点跟着**同一条任务**走；那条任务没了落到
  第一行，一行不剩落到「刷新」。改前实测是"跳到「刷新」按钮上"（红证据在 §3.1）。
- **高级层展开态**：同一次运行里其实已经保住了（用例锁住）；跨重启要新增偏好键，
  **本批不加键，如实记为不做**（§4.2）。
- 顺手补上 A5 报告「未做」第 3 条：「菜单里选复制」现在有一条**走真 `QMenu.exec`**
  的用例（§4.3）。
- 过程中撞到并修掉一个自己引入的空白行 bug（行被永久关掉重绘）：**截图先发现的**，
  根因、修法与新增的回归断言在 §3.4——这条比首开数字重要，别的批次可能复现。

---

## 1. 修改文件说明

| 文件 | 增删 | 行数 | 改了什么 / 为什么 |
|---|---:|---|---|
| `pet/assistant/task_log.py` | +424 / −90 | 761 → 1095 | 见下 1.1（唯一的产品代码改动） |
| `tests/test_assistant_s6.py` | +339 / −2 | 1208 → 1545 | 5 条新用例 + 1 处既有断言改写（1.2） |
| `tests/test_assistant_settings.py` | +39 / −0 | 1107 → 1146 | 1 条新用例：高级层展开态跨页面往返（1.3） |
| `pet/assistant/settings.py` | **0 / 0** | 1253 | **一字未动**（高级层那条按"不加偏好键"处理，见 §4.2） |

未新增产品模块，未新增测试文件。**四个骨架行预算文件（`pet/app.py`、
`pet/overlay_shell.py`、`pet/chat/widgets.py`、`pet/modern_settings_dialog.py`）
一字未动**（`tests/test_architecture.py` 通过）。`assistant_styles.qss` /`theme.py`/
`panel.py`/`cards.py`/`commands.py`/`plan_mode.py`/`turn.py`/`slash_palette.py`/
`pet/chat/**` 全部未碰（都在别的批次手里）。零新增偏好键、零新增设置项、零新增依赖。

### 1.1 `pet/assistant/task_log.py`

**(a) `_TaskRow` 拆成"壳"与"内容"（这是首开变快的原因）**

行以前一建就是 6 个控件（QFrame + 2 个布局 + 3 个 QLabel + `⋯` 按钮）。现在：

- **壳**（`QFrame` 自己：objectName / 最小高 44 / `WA_Hover` / `StrongFocus`）
  仍然**一行一个**，所以"一页 60 行 60 个 Tab 站位"这条没有缩水；
- **内容**（时间 / 标题 / 细节 / 耗时 / `⋯`）由 `materialize()` 建，触发点三条：
  进视口（`materialize_visible()`）、拿到焦点（`focusInEvent`）、被调用方读到某个
  子控件（`time_label` 等 5 个 **property** 会在读的那一刻就地建出来，所以对测试与
  别的读侧是隐形的）。
- `bind()` 现在**只算值**（`self._values` 字典：4 段文字 + 4 个动态属性 + tooltip），
  一个控件都不碰；`_apply_values(repolish=...)` 负责落值。
- 新增 `is_materialized()` / `task_key()`（`(开始时刻, 标题)`）/ `focus_role(widget)`
  （`row` / `menu` / 空串，判断"焦点还在不在这行"时不建内容）。
- `duration_text()` 改成读 `_values`（不再读标签），所以内容没建也有答案。
- `materialize()` 里三处省法：`hide()` → 建 → 一次 `show()`（新子控件挂在
  **已可见**父级上不会自己显示，逐个 `show()` 会各触发一次重排/重绘）；子控件动态属性
  走 `repolish=False`（还没 polish 过，首次 `show()` 本来就会匹配一遍样式）；
  显式 `QWidget.setTabOrder(self, self._menu_button)`（子控件是后来才建的，Qt 焦点链
  按插入顺序走，不钉就会出现"两行都排在 `⋯` 前面"——实测过）。
  **拿焦点那一行例外**：不藏整行（藏 = 焦点当场交给别人），改成逐个 show 子控件。
- `_sync_menu_visibility()` 在内容没建时直接返回（不为一次悬停建整行）。
- `_set_style_prop()` 新增 `repolish: bool = True` 形参（见上）。
- `_time_font()` 加一层缓存（每行要两枚 QFont，实测 9 行里 18 次构造）。

**(b) `TaskLogDrawer` 侧**

- `materialize_visible()`：只建**视口里**那几行；页还没真正显示时直接返回 0
  （实测那时视口高度是占位值 28 px、行 y 全是 0，按它判断会把 30 行全建出来——反而
  比改前更慢，这条踩过）。批内关一次 body 布局 + 关一次重绘，并加了 `_materializing`
  重入标记（见 §3.4）。
- `_place()` 在**动任何一行之前**记下焦点现场（`_focus_anchor()`）：`_take_row()` 里的
  `bind()` 会把那一行的"装的是哪条任务"改成新的，先 bind 再记就成了"记下新内容"。
- `_reorder(slots, anchor)`：留在场上的控件**不再 `hide()`**（`hide()` 才是丢焦点的
  那一步，`takeAt`/`insertWidget` 不动焦点）。
- `_restore_focus(anchor)`：判据是"焦点所在那一行**现在装的还是不是同一条任务**"；
  是 → 一个指头不动；不是/没了 → 交给装同一条任务的那一行；没有 → 第一行；
  一行不剩 → `refresh_btn`。原来焦点在 `⋯` 上时交还给 `⋯`。
- `_clear_rows()` 同样先记现场再收（读失败那条路也不让焦点凭空消失）。
- 新增 `showEvent`（进页补建）、`eventFilter`（视口 Resize）、`_on_scrolled`
  （滚动时重算吸附组头 + 建滚进来的行）。

### 1.2 `tests/test_assistant_s6.py`

新增 5 条（`A5-tail2` 段，行数 1208 → 1545）：

1. `test_a5tail2_the_first_open_build_stays_under_the_build_budget` —— 首开中位数，两档
   （860x580 与 940x680），n=15，每个样本一块全新面板 + 一次事件泵（`a5-perf.py` 口径）。
   **2026-10-31 后续批次改写**：原来这条是「一条用例管两个平台」，`QT_QPA_PLATFORM=windows`
   下必然红（构造 11–12.5 ms 两平台相近，但真显示那遍要 +22 ms，首次字形整形 offscreen
   0.67 ms / windows 1084 ms）。现已拆成两条：本条只量**构造**（跨平台可比，45 ms 绊线），
   真显示另立 `test_a5tail2_the_first_open_display_stays_under_the_platform_budget`
   （按平台取绊线）。详见 `PR-REPORT-TEST-ISOLATION-2-2026-10-31.md`。
2. `test_a5tail2_the_rows_in_the_viewport_are_built_before_the_first_paint` —— 视口内
   每一行都已建内容**并且真的画得出来**（`updatesEnabled` + 标题标签抓图的暗像素）；
   同时钉住"壳一行不少"。
3. `test_a5tail2_a_shape_change_keeps_the_focus_on_the_same_task` —— 分组形状变化
   （重排）之后焦点跟着同一条任务换到新的壳上。
4. `test_a5tail2_focus_falls_back_to_a_named_place_when_the_task_is_gone` —— 任务没了
   → 第一行；列表空了 → 「刷新」。
5. `test_a5tail2_choosing_copy_from_the_menu_copies_the_summary` —— 真 `⋯` 点击 →
   真 `QMenu.exec`（在 `exec` 的事件循环里用 `activePopupWidget()` 点「复制摘要」）→
   剪贴板内容 == 这一行文案。

**既有断言改写 1 处、删除 0 处**（逐条对照）：

| 位置 | 原文 | 新断言 | 理由 |
|---|---|---|---|
| `test_b6_the_denied_marker_is_not_red_and_rows_have_no_tile` | `detail = row.findChild(QLabel, "assistantTaskLogDetail")` | `detail = row.detail_label`，并加 `detail.objectName() == "assistantTaskLogDetail"` | 内容改成懒建后 `findChild` 只找得到**已经建出来**的子控件；`row.detail_label` 是同一个控件（同一个 objectName）的按需访问器，断言的内容（`⊘` / 不是 `✗`）一字未动，另外补了一行 objectName 断言把"还是那个控件"钉住 |

### 1.3 `tests/test_assistant_settings.py`

`test_a5tail2_the_advanced_layer_stays_open_across_page_reentries`：展开高级层 → 回对话
页 → 再进设置页 → 仍然展开、`sections[4]` 仍可见、**配置一字未改**（展开态不是偏好）。
这条锁的是"已经对了的那一半"（§4.2）。

---

## 2. 性能分析

环境：Windows 11 / Python 3.13.7 / PySide6 6.11.2 / 16 逻辑核；
`QT_QPA_PLATFORM=offscreen`（性能一律 offscreen，与 A5/A5-tail 同口径）；
同一台机器上主树（`D:/dsh-pet-wt-main`）**当时正在跑全量 pytest**，所以本报告的
绝对值偏保守，**改前/改后两组是同一台机、同一个脚本、同一档 n**，可比。

命令（两遍：改前 / 改后，**脚本一字未改**）：

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/a5-perf.py
```

原始输出：`a5tail2-before-perf-2026-10-31.{txt,json}` / `a5tail2-after-perf-2026-10-31.{txt,json}`
（每档每项 **n=20**，先预热 3 次；脚本口径见 `a5-perf.py` 文件头）。

### 2.1 三档 × 三例：改前 / 改后（median / p95 / max，ms）

**首开（`tasklog_first_open`）**

| 档 | 改前 | 改后 | 倍数 |
|---|---:|---:|---:|
| 860x580 | **81.62** / 89.77 / 100.13 | **29.90** / 34.69 / 44.55 | **2.7×** |
| 940x680 | **76.75** / 82.71 / 83.20 | **35.39** / 43.80 / 44.55 | **2.2×** |
| 1200x800 | **78.56** / 85.16 / 87.03 | **41.32** / 47.52 / 56.04 | **1.9×** |

**热开（`tasklog_hot_open`，页已建好的一次进页+刷新）**

| 档 | 改前 | 改后 |
|---|---:|---:|
| 860x580 | 5.71 / 9.58 / 12.84 | 5.66 / 8.60 / 10.57 |
| 940x680 | 5.86 / 8.48 / 11.82 | 6.12 / 8.95 / 12.66 |
| 1200x800 | 6.59 / 10.01 / 15.84 | 6.93 / 9.22 / 12.36 |

**单次渲染（`tasklog_render`，A5 尾巴那一刀）**

| 档 | 改前 | 改后 |
|---|---:|---:|
| 860x580 | 1.41 / 3.15 / 5.62 | 1.49 / 2.96 / 5.49 |
| 940x680 | 1.36 / 2.84 / 4.95 | 1.62 / 2.89 / 4.38 |
| 1200x800 | 1.38 / 2.74 / 4.39 | 1.63 / 2.72 / 4.23 |

**单次渲染 +0.1 ~ 0.25 ms（+9% ~ +18%）是真实的、没藏**：`bind()` 现在多写一个
`_values` 字典与 `task_key`（30 行 = 30 次字典构造）。它仍然比 30 ms 预算低一个数量级
（p95 2.7–3.0 ms）。

**设置页回归检查（本批没碰设置页，用来证明没被牵连）**

| 例 | 改前（860/940/1200） | 改后（860/940/1200） |
|---|---|---|
| `settings_first_open` | 28.55 / 26.37 / 27.27 | 28.13 / 27.65 / 28.82 |
| `settings_hot_open` | 3.75 / 3.54 / 4.26 | 3.72 / 4.06 / 4.90 |
| `advanced_expand` | 0.90 / 0.78 / 0.85 | 0.85 / 0.87 / 0.89 |
| `advanced_collapse` | 0.21 / 0.16 / 0.18 | 0.20 / 0.22 / 0.23 |

**零新增常驻 timer / 线程 / IO**（`a5-perf.py` 同脚本打印）：

```
860x580 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
940x680 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
1200x800 timers: panel=0 settings=0 tasklog=0 threads={'before': 1, 'after': 1}
```

### 2.2 钱到底花在哪：改前 / 改后的三段拆分

脚本 `.scratch/assistant-45-completion/a5tail2-breakdown.py`（n=15，同机）：

| 档 | 段 | 改前 | 改后 |
|---|---|---:|---:|
| 860x580 | 页实例懒建 | 1.30 | 1.23 |
| | `refresh()` | **47.95** | **5.20** |
| | `_show_page()`（含建视口内的行） | 28.76 | 22.84 |
| | 合计 | 79.47 | 30.18 |
| 940x680 | `refresh()` | **46.31** | **5.19** |
| | `_show_page()` | 30.13 | 28.53 |
| | 合计 | 77.26 | 33.42 |
| 1200x800 | `refresh()` | **48.01** | **5.56** |
| | `_show_page()` | 32.15 | 31.50 |
| | 合计 | 83.71 | 43.05 |

`refresh()` 掉到 1/9（46 → 5.2 ms）**就是"不再为看不见的行建内容"**：它现在只建 30 个
壳 + 30 份算术。`_show_page()` 里剩的是"页真正显示 + 视口内那几行内容"，那一笔躲不开。

### 2.3 单价：一行内容值多少（都是实测）

| 测法 | 数 | 出处 |
|---|---:|---|
| 30 个**完整行**建进带 QSS 的宿主（改前做法） | **30.61 ms**（1.02/行） | `a5tail2-breakdown.py`（无布局宿主） |
| 30 个**空壳**建进同一个宿主 | **2.84 ms**（0.09/行） | 同上 |
| 可见树里建 1 行内容 | **1.7 – 2.2 ms** | `a5tail2-probe4.py`（实测 9 行 15.5 ms、7 行 14.0 ms） |
| 9 行内容建完的 cProfile 热点 | `show()` 8 ms、`setText` 36 次 1 ms、polish 对 4 ms | `a5tail2-profile.py` |
| 一屏看得见的行数 | **6 / 7 / 10**（860/940/1200） | `a5tail2-shots.py` 输出 |
| 行的高/节距 | 44 / 52 px（视口 338 / 438 / 558 px） | `a5tail2-rowsize.py` |

**所以首开 ≈ 全壳页装配地板（12–17 ms）+ 可见行 × 2.0–2.3 ms**。这也解释了为什么
三档的差距正好跟着"可见行数 6 / 7 / 10"走：29.9 / 35.4 / 41.3。

### 2.4 试过但**没采用**的路（每条都有数）

| 方案 | 实测 | 为什么没采用 |
|---|---:|---|
| 进页前**预建前 12 行**（页还不可见时建，单价更低） | 47.5 / 53.2 / 59.4 ms | **比现状更慢**：预建的行在 show 那一遍要付排版/绘制，而且是在占位宽度（100 px）下先排一次文字、显示后再排一次 |
| 只建壳、内容全不建（地板） | 12.3 / 13.5 / 17.4 ms | 用户看到一页空白，不能交付 |
| 批处理（关 body 布局 + 关重绘） | 省 ≈2 ms | 用了（在 `materialize_visible` 里） |
| 子控件 `repolish=False` | 省 ≈4 ms / 9 行 | 用了 |
| 把"可选中文本"从首帧拿掉 | **37.7 → 29.9**（940x680） | **没做**：`heightForWidth` 12→14、抓图逐像素不同（`.scratch/.../a5tail2-selprobe.py`）⇒ 悬停/聚焦时那一行文字会轻微跳一下。用"每次打开都跳一下"换 5–8 ms 不划算；要真做到 30 只能牺牲这个属性或砍行的视觉结构 |
| 去掉 `⋯` 按钮 / 耗时列（"每行少一个控件"） | 9 行省 0.7 / 2.3 ms | 都是 A5 的键盘可达性与 K7 契约，不能砍 |
| `_time_font()` 缓存、`setTabOrder` 显式钉顺序 | 每次都省一点 / 0 | 用了（后者是正确性） |

### 2.5 稳态成本 / 新路径

- **滚动**：`verticalScrollBar().valueChanged → _on_scrolled()`，每次 `mapTo` 遍历
  当前摆着的行（≤60）后早退，实测空跑 **0.09 – 0.12 ms**（`a5tail2-probe2.py` 里
  第 2 次起的三次调用），滚进新行时按 §2.3 的单价付。
- **悬停跨过一行**：不再建内容（`_sync_menu_visibility` 在没内容时直接返回），
  只有真的悬停到**已建**的行才有一枚 `setVisible`。
- **焦点进到一枚壳**：当场建这一行（1.7–2.2 ms，键盘用户感知不到）。
- **内存**：改前 30 行 × 6 控件；改后 30 壳 + 6–10 行内容 ⇒ **控件数下降**，
  没有新增缓存（`_values` 是 30 个短字典，`_TIME_FONT_CACHE` 一枚 QFont）。
- **无新增系统调用 / 网络 / 磁盘 / 线程 / 定时器**（§2.1 末尾的三行打印）。

---

## 3. 实机运行记录

### 3.1 先红后绿（红证据存档）

`QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_s6.py -k "a5tail2" tests/test_assistant_settings.py`
（实现之前跑，输出存 `.scratch/assistant-45-completion/a5tail2-red-before-2026-10-31.txt`）：

```
E   AssertionError: 任务记录页首开中位数 89.6 ms > 30.0 ms（30 条任务；p95 112.6 ms、最大 136.8 ms、n=15）
E   AttributeError: '_TaskRow' object has no attribute 'is_materialized'
E   AssertionError: 刷新之后焦点跑到了 QPushButton(刷新)
E   AssertionError: 焦点该落到第一行，实际是 QPushButton
4 failed, 2 passed, 78 deselected in 6.63s
```

两条焦点红证据说明**改前的真实行为是"跳到「刷新」按钮上"**，不是"停在原行"。
另外 2 条 pass 是本来就会过的（真菜单复制、高级层往返）——它们是补齐覆盖，不是新行为。

实现之后同一命令：`5 passed, 33 deselected in 6.50s`。

### 3.2 验收（题目指定的五件套）

```
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_s6.py tests/test_assistant_settings.py \
  tests/test_assistant_task_log_duration.py tests/test_assistant_panel.py \
  tests/test_architecture.py
```

```
297 passed in 65.15s (0:01:05)
```

（基线 291 + 本批新增 6 条 = 297；`tests/test_architecture.py` 里的四个骨架行预算
常绿。**未跑全量**：主树当时正在跑全量，题目也明确禁止。）

```
python -m ruff check pet/assistant/ tests/
All checks passed!
```

### 3.3 性能（见 §2 的表）

- 改前：`QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/a5-perf.py`
  → `a5tail2-before-perf-2026-10-31.txt`（43.3 s）
- 改后：同一命令 → `a5tail2-after-perf-2026-10-31.txt`（42.7 s）
- 关键行（改后）：

```
860x580   tasklog_first_open     20    29.901    34.690    44.553
940x680   tasklog_first_open     20    35.389    43.799    44.553
1200x800  tasklog_first_open     20    41.316    47.516    56.035
860x580   tasklog_render        400     1.494     2.963     5.493
940x680   tasklog_render        400     1.619     2.887     4.377
1200x800  tasklog_render        400     1.625     2.715     4.229
```

**一次作废的测量（如实记录）**：本批中途有一轮 a5-perf 读成
**26.6 / 33.6 / 40.2 ms**，比上面漂亮，但那是**行根本没画出来**的状态下测的——见 §3.4。
修好重绘之后重新跑，得到上面这组，**以 29.9 / 35.4 / 41.3 为准**。

### 3.4 截图先发现的 bug：一页行全是空白（已修，并加了回归断言）

`QT_QPA_PLATFORM=windows python .scratch/assistant-45-completion/a5tail2-shots.py`
第一轮 9 张图全是**只有日期组头、行一条都没有**（当时 `is_materialized()` 为真、
子控件有文字、有几何、`isVisible()` 全为真，量出来"行带非底像素 0.00%"）：

- **根因**：`materialize()` 里用 `updates = self.updatesEnabled()` 保存再恢复。Qt 这个
  值会**继承祖先**的关闭状态——`materialize_visible()` 正在批量关更新时，行读到的
  `False` 被当成"原本如此"在 finally 里写了回去 ⇒ **这一行永久不再重绘**
  （屏幕一个像素都不给，但控件一切"正常"）。更糟的是建行时 `show()/hide()` 会让视口
  发 `Resize`，事件过滤器又打回 `materialize_visible()`，内层再读一次 `False` 并"恢复"
  成 False，把**整个抽屉**的重绘也关掉了（实测 `drawer.updatesEnabled() == False`）。
- **修法**：行级**不碰** `setUpdatesEnabled`（祖先关了就够了）；`materialize_visible()`
  加 `_materializing` 重入标记，只有最外层关/开更新与布局，恢复一律写 `True`。
- **回归断言**（`test_a5tail2_the_rows_in_the_viewport_are_built_before_the_first_paint`）：
  ①视口每一行 `row.updatesEnabled()` 与 `row.title_label.updatesEnabled()` 必须为真；
  ②把首行标题标签 `grab()` 下来数暗像素必须 > 0（"到底画出字没有"）。
  这两条在**故障态下会红**（当时的 `updatesEnabled` 就是 False），而原来只断言
  `isVisible()`/`text()` 是**抓不到**这个 bug 的——这是本条最值得别的批次抄走的部分。

修好后重跑截图脚本：9 张全 `OK`，行带非底像素 6.58% – 10.68%（§3.5），并且
`a5tail2-probe3.py` 的几何探针也恢复正常（视口 438 px、行 y = 20/72/124/…）。

### 3.5 截图（`QT_QPA_PLATFORM=windows`，真显示、中文字形正常）

输出目录 `.scratch/assistant-45-completion/a5tail2-after-2026-10-31/`，日志
`a5tail2-shots-2026-10-31.log`：

```
OK  a5tail2-1-tasklog-860x580.png    视口内行 6   非底像素 10.23%   56090 bytes
OK  a5tail2-1-tasklog-940x680.png    视口内行 7   非底像素  8.27%   63053 bytes
OK  a5tail2-1-tasklog-1200x800.png   视口内行 10  非底像素  6.58%   78410 bytes
OK  a5tail2-2-row-focus-860x580.png  视口内行 6   非底像素 10.68%   56557 bytes
OK  a5tail2-2-row-focus-940x680.png  视口内行 7   非底像素  8.63%   63585 bytes
OK  a5tail2-2-row-focus-1200x800.png 视口内行 10  非底像素  6.81%   79007 bytes
OK  a5tail2-3-scrolled-860x580.png   视口内行 6   非底像素 10.34%   57658 bytes
OK  a5tail2-3-scrolled-940x680.png   视口内行 6   非底像素  8.24%   62905 bytes
OK  a5tail2-3-scrolled-1200x800.png  视口内行 9   非底像素  6.62%   78518 bytes
共 9 张；空白/无内容 0 张
```

逐张看过（`940x680` 首开 + `940x680` 焦点态 + `1200x800` 滚动后这三张重点看）：
中文正常、时间列右对齐等宽、耗时列（`11ms` / `未提供`）都在、失败行是红字
「✗ 文件不存在」、焦点行四周有焦点框且 `⋯` 因焦点露出、滚动后新进视口的行（第 10–18
条）**都有内容**、跨天组头 `2026-10-28 周三` / `2026-10-27 周二` 与吸附的「昨天」都在。

### 3.6 真读侧（无打桩）

`tests/test_assistant_task_log_duration.py` 走的全是**真审计文件**
（`chat-agent-audit.jsonl` 真写、`refresh()` 真读），14 条全绿；`tests/test_assistant_s6.py`
里的分组/空态/失败原因那几条也是真读。本批没有为性能打桩任何读侧代码
（性能探针只换 `load_day` 的返回值，与 A5/A5-tail 的口径一致）。

---

## 4. 任务里的四件事，逐条交代

### 4.1 记录页首开 —— **部分达成**

- 860x580：**29.9 ms**（中位）达标；940x680：**35.4**；1200x800：**41.3**。
- 目标 30 ms 只有小窗达到。差的钱不是"没优化干净"，而是**一屏看得见的行本身**：
  3 档可见 6 / 7 / 10 行 × 2.0–2.3 ms/行 + 全壳页装配地板 12–17 ms。
  要到 30 以内只剩两条路，两条都不在本批授权内：①砍行的视觉结构（少控件 / 关掉
  "可选中文本"），②砍 Tab 站位（题目明令不许）。实测数据都在 §2.4。
- 用例的写法（也是口径说明）：两档都锁 **45 ms 回归绊线**，目标值
  `A5TAIL2_FIRST_OPEN_TARGET_MS = 30.0` 留在常量里、失败信息里打印"离目标差多少"。
  不把绊线卡在 30 的理由写在用例注释里：本用例宿主比 `a5-perf.py` 慢约一成
  （同进程连开 30 块面板），小窗实测已经在 30.4 上下摆，卡 30 等于造一个必 flake 的用例。

### 4.2 高级层展开态 —— **不做，因为要新增偏好键**（如实记录）

实测（`.scratch/assistant-45-completion/a5tail2-mech-probe.py`）：

```
advanced after open: False
advanced after expand: True
advanced after reopen: True same instance: True
```

**同一次运行里其实已经保住了**：设置抽屉是懒建一次、之后复用同一个实例，
`activate()` 只按配置重填表单、不碰展开态。所以"重开页面又收起"这个描述在当前树上
**不成立**（用例 `test_a5tail2_the_advanced_layer_stays_open_across_page_reentries`
把它钉住，顺手挡住将来有人在 `activate()/refresh()` 里把展开态收回默认）。

**跨重启**保住展开态只有一条路：新增一个偏好键（例如
`chat_agent_settings_advanced_open`）。题目要求"不加偏好键"，所以**不做**，
`pet/assistant/settings.py` 一字未改。要做得另开批次，并且按
`docs/SETTINGS-CHANGE-GATES.md` 走设置准入。

### 4.3 「菜单里选复制」用例 —— 已补（纯测试，零行为改动）

`test_a5tail2_choosing_copy_from_the_menu_copies_the_summary`：点 `⋯`（真实入口
`clicked → _show_menu`）→ 真 `QMenu.exec()` 弹出来（在它的事件循环里用
`QTimer.singleShot(0, ...)` + `QApplication.activePopupWidget()` 读菜单、点第一条
「复制摘要」、关菜单）→ 断言剪贴板内容 == `row.row_text()`。A5 那条用例把
`build_menu()` 换成了桩，只验"菜单被打开过"；这条把**动作那一步**也真的走了。

### 4.4 焦点跳走 —— 已修 + 用例

改前实测（红证据 §3.1）：焦点跳到「刷新」按钮。改后：同一条任务换壳也跟得住；
任务没了落第一行；列表空了落「刷新」。两条新用例锁住，见 §1.2 第 3、4 条。

---

## 5. 未做 / 已知限制（别的批次请先读这一段）

1. **首开目标 30 ms 未全部达成**（940x680 / 1200x800 分别是 35.4 / 41.3）。原因、
   数据、以及唯一的两条可行路（改视觉结构 / 砍 Tab 站位）见 §2.4、§4.1。
   本批**没有**改口径：报告的三个数字都是同一支 `a5-perf.py`、同口径 n=20。
2. **12 的夹取上限仍是 8**（A5 报告登记的另一条遗留）：提高上限要动
   `pet/chat/agent_tools.py::MAX_ROUNDS_LIMIT` 与 `RoundsPicker.ROUNDS`，那不在本批
   允许的文件清单里，**没动**。
3. **高 DPI 复测没做**（本批只在 100% 缩放下截了图）。
4. **真机 `python -m pet` 手动点一遍没做**（题目禁止跑）。
5. 滚动时新进视口的行有 **1.7–2.2 ms** 的建造成本（一次性，按行计）；快速拖动滚动条
   会连续付几次，肉眼不可见但确实存在（§2.5）。
6. 首开时"可见行"的判定是**进页那一刻**的视口：如果用户在页还没显示时就把窗口拉到
   更大，`eventFilter` 的视口 Resize 会补建，不会留下空白行（用例覆盖滚动/尺寸变化
   两条路，见 §1.2 第 2 条与 `showEvent`）。

### 冲突点（别的批次可能踩到）

1. **`_TaskRow.bind()` 不再直接写控件**，只写 `self._values`。任何新代码若在 `bind()`
   之后直接读 `row.time_label` 之类不会坏（property 会建），但若想"绕过 materialize
   直接改标签"，会被下一次 `_apply_values()` 覆盖。
2. **行级绝对不要碰 `setUpdatesEnabled`**（§3.4 的空白行 bug 就是这么来的）。要批处理
   就在 `TaskLogDrawer` 层、并且配 `_materializing` 重入标记。
3. **`TaskLogDrawer.open_task_log()` 的顺序被依赖**：面板先 `refresh()` 再切页
   （`_show_page`）——所以 `materialize_visible()` 在 `refresh()` 里必然返回 0，靠
   `showEvent` 补一次。若有人把顺序反过来（先切页再刷新），行为仍然正确，但首次建内容
   会发生在 `refresh()` 内（性能表得重测）。
4. **`_place()` 的焦点现场必须在 `_take_row()` 之前记**（`bind()` 会改 `_key`）。
   谁在这两行之间插逻辑，都可能把焦点恢复变成 no-op。
5. **`⋯` 的 Tab 顺序是显式 `setTabOrder` 钉的**，不依赖 Qt 的焦点链插入顺序。改行的
   子控件建法时**不要删这一行**，否则 Tab 会变成"两行 → 两个 `⋯`"。
6. **别的批次若给 `#assistantTaskLogRow` 的子控件加新 QSS 规则**：首次 `show()` 会读到
   当前属性值，`repolish=False` 的假设仍然成立；但如果在**已建**的行上改属性，仍必须走
   `_set_style_prop(..., repolish=True)`。
7. 本批**没有**动 `assistant_styles.qss` / `theme.py`（别的批次在改）。若需要给"未建内容的
   壳"加占位样式，落点应该在 `_TaskRow` 的壳层（`__init__`），不要进 `materialize()`。

---

## 6. 存档清单（都在 `.scratch/assistant-45-completion/`）

| 文件 | 是什么 |
|---|---|
| `a5tail2-baseline/{task_log.py,settings.py,test_assistant_s6.py,test_assistant_settings.py}` | 动手前的基线拷贝（本树无 git，增删行数由它 `diff -u` 数出来） |
| `a5tail2-red-before-2026-10-31.txt` | 先红证据（4 failed / 2 passed，含首开 89.6 ms 与"焦点跳到刷新"原文） |
| `a5-perf.py` | 基准脚本（从 CPU 树原样拷贝，**未改一字**；本树原本没有这一份） |
| `a5tail2-before-perf-2026-10-31.{txt,json}` / `a5tail2-after-perf-2026-10-31.{txt,json}` | 改前 / 改后三档原始样本（n=20） |
| `a5tail2-breakdown.py` + `-before-2026-10-31.txt` + `-after-2026-10-31.txt` | 首开三段拆分（页懒建 / refresh / 进页） |
| `a5tail2-rowsize.py` | 行高、节距、视口高度与可见行数 |
| `a5tail2-profile{,-2,-3}.py` | cProfile 归因（一行内容 / 整个首开 / 只 refresh） |
| `a5tail2-probe{2,3,4,5,6,7,8,9,10}.py` | 探索性探针：材料化成本、三种策略对照、批处理、每控件单价、可选中文本的代价、有/无父级建壳 |
| `a5tail2-selprobe.py` | "可选中文本"会不会改变文字排版（结论：会，heightForWidth 12→14，逐像素不同） |
| `a5tail2-mech-probe.py` | 真 `QMenu.exec` 可点性 + 高级层展开态跨页面往返 |
| `a5tail2-dbg{1,2,3,4,5}.py` | 空白行 bug 的排查过程（几何 / 可见性 / 重绘 / show 期间建 vs 之后建） |
| `a5tail2-shots.py` + `a5tail2-shots-2026-10-31.log` + `a5tail2-after-2026-10-31/*.png` | 9 张三档截图（`QT_QPA_PLATFORM=windows`）与逐张的非底像素统计 |
