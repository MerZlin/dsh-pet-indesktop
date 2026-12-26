# 肥鱼助手 A7：模态与动画的最低尊重（2026-10-30）

> A 系列第七批，也是 A 系列最后一批。工作树 `D:/dsh-pet-wt-pipe`。
> 基线：`git -C D:/dsh-pet-wt-main status` 显示同一批未提交改动；本树**不是 git 仓库**
> （只有 `wt-main` 有 `.git`），所以改动行数由 `diff -u` 对动手前 `cp` 存下的基线副本
> （`.scratch/assistant-45-completion/a7-baseline/`）算出，不是 `git diff --numstat`。

一句话结论：**确认卡上那层与 A1 同源的 `QGraphicsDropShadowEffect` 删掉了（子控件重绘
10.1× 更快），每张弹过的确认卡连同它每秒还在跳的倒计时一起被真正释放（实测 6 次弹卡
残留 6 个窗 → 0），卡片/签/页脚回到 A1–A3 的令牌语言。**「减少动画」这一项**没有做**——
这不是遗漏，是全仓扫过之后按硬约束做的裁决：项目里没有这个偏好键，也不许发明一个。

---

## 修改文件说明

| 文件 | 增删 | 改了什么、为什么 |
|---|---:|---|
| `pet/chat/exec_confirm.py` | **+35 / −12** | ① 删掉卡片本体上的 `QGraphicsDropShadowEffect`，以及只为它存在的 `QColor` / `QGraphicsDropShadowEffect` 两个 import（A1 已因同一理由把同一个做法从抽屉整树删掉，确认卡是残留）。② QSS 三处收口到 A1–A3 令牌语言：卡片圆角 14→**12**（14 是对话框/窗口外框那一档，与本文件自己那行注释「卡片 12、对话框 14」矛盾）、风险签 8→**11** + `font-weight: 500` + 内边距 8→9（11 = 22px 签的半高，与助手面板免确认徽标同一把尺；8 是字段档，读起来像个小输入框）、拒绝键静息描边 `#DFE3EA`→**`#C9D0DC`**（BORDER 是卡片/字段外轮廓，白底按钮压在上面要深一档才看得出可点）。③ 1s 倒计时在 `finished` 上停表（此前只在自己数到 0 时停，所以「立刻拒绝」之后隐藏窗口还每秒改一次文案，直到 60s 预算走完）。④ 对话框在 `finished` 上 `deleteLater()` **自己释放自己**（理由见性能分析第 3 条）。⑤ broker `_on_dialog_closed` 只摘引用、不再自己删，注释写明释放归谁。 |
| `tests/test_agent_exec_confirm_ui.py` | **+106 / −0** | 新增 5 条 A7 用例：卡片无图形效果（含整树扫描）、卡片/签落在钉住的刻度上、拒绝键强描边、倒计时随结账停表、结账后的对话框被真正释放。**纯增，既有断言一个字符都没改。** |
| `tests/test_assistant_visual_tokens.py` | **+65 / −0** | 新增 2 条：①「减少动画」**责任守卫**——配置里出现减少动画键时，`panel._sync_spin_timer` 与 `cards.StepBar._sync_pulse` 必须同时认它（只加键不接线 = 给用户一个按了没反应的开关）；② `motion_ms` 的零下界契约 + 诚实边界（零消费点）。**纯增。** |
| `docs/PR-REPORT-ASSISTANT-UI-A7-2026-10-30.md` | 新增 | 本报告。 |
| `docs/INDEX.md` | **+1** | 按「新文档入场规则」登记一行。 |

未随 PR 交付的探针/证据（都在 `.scratch/assistant-45-completion/`，不进产物）：
`a7-baseline/`（动手前基线副本）、`a7-red-before-2026-10-30.txt`（先红输出）、
`a7-probe.py`、`a7-probe2.py`、`a7-paired-ab.py`（成对 A/B，含 JSON 结果）、
`a7-shots.py`、`a7-after-2026-10-30/`（9 张截图）。

**既有断言改写：0 处。** 两个测试文件的删除行数都是 **0**，所以「改写不许删」这条约束
在本批是平凡满足的（没有一处需要靠改旧断言来让新实现变绿）。

**明确没做（照原样保留）**：执行卡的 100 ms 节流与思考文本 80 ms 合并不接「减少动画」
（它们是吞吐节流，不是装饰动画）；允许按钮保持 `NoFocus`、`Enter`/`Space` 仍被吞
（安全设计，不为「更易用」放开）；队列 / dispatch / delivery barrier / journal 一行未改；
模态级别仍是应用级 `setModal(True)`（`_real_activation()` 的防伪造判据
`QApplication.activeModalWidget() is self` 依赖它，降到 `WindowModal` 会让
「真实点击才算授权」这条闸失效）。

---

## 性能分析

环境：Windows，`QT_QPA_PLATFORM=windows`（真实平台渲染，非 offscreen），同一进程内
改前/改后成对测量——`python .scratch/assistant-45-completion/a7-paired-ab.py`，
结果落在 `a7-paired-ab-2026-10-30.json`。**成对**是必须的：如果只在改后那侧冲
`DeferredDelete` 队列，改前那侧会把「已安排删除」读成「还活着」，残留数被虚高。

### 1. 阴影消融（实测）

| 指标（各 40 / 12 个样本，取中位） | 改前 | 改后 | 比值 |
|---|---:|---:|---:|
| 卡片是否挂图形效果 | `true` | `false` | — |
| 命令块 `repaint()` 一次 | **3.738 ms**（p90 6.224） | **0.370 ms**（p90 1.437） | **10.1×** |
| 整窗 `grab()` 一次 | 3.932 ms | 1.272 ms | 3.1× |

另有一次独立取样（`a7-probe.py`，同机不同进程）读到 5.705 → 0.485 ms（11.76×）。
**以成对那组为准**，独立那一组只作第二样本。

**稳态开销**：改前，卡片只要在屏上，任何**子控件**重绘（倒计时每秒一次 `setText`、
两个按钮 hover、命令块滚动）都要把整棵卡片子树重渲染进效果源图再模糊。也就是
**每秒约 3.7 ms 的 UI 线程时间**，为的是一层"卡片浮起来"的装饰。改后这条路径归零。
「60s 窗口累计 ≈ 222 ms」是**估算**（实测单次 3.738 ms × 最多 60 次），不是实测总量。

**新增路径成本与触发频率**：`_stop_countdown` 每次结账跑一次（一次 `getattr` +
一次 `isActive`，O(1)，无分配）；`deleteLater()` 每次结账一次。两者都在结账路径上，
**净效果是少**：改前每张卡在 60s 预算内最多 60 次 timer 回调，改后 0 次。

### 2. 倒计时停表（实测）

同一探针的 timer 三态（活/停/已销毁）：

| 时点 | 改前 | 改后 |
|---|---|---|
| 显示中 | `active` | `active` |
| `accept()` 之后 | **`active`** | **`destroyed`** |
| 1.5 s 之后 | **`active`** | **`destroyed`** |

### 3. 模态收干净：对话框残留（实测）

产品里 `_default_broker()` 建 `QtConfirmBroker(surface_provider=...)`，**不带
`parent_provider`**（`pet/chat/exec_runtime.py:359`），所以每张卡都是一个**无父顶层窗**。
连开 6 次、每次都 `accept()` 并丢掉 Python 引用、显式冲 `DeferredDelete` 队列后：

| 指标 | 改前 | 改后 |
|---|---:|---:|
| 残留对话框 | **6** | **0** |
| 仍活着的 Python 引用 | **6** | **0** |
| 仍在 `isActive()` 的倒计时 timer | **6** | **0** |
| **对照组**：裸 `QDialog` 同样 6 次 | 0 | 0 |

对照组是关键：裸 `QDialog` 关掉后本来就能被回收（0 残留），所以「残留 6 个」不是 Qt
顶层窗口的通用语义，而是本模块特有的。根因是 `start_countdown` 把
`timeout -> lambda: self._tick(timer, clock)` 连到了**自己的子 timer** 上，形成
「对话框 → timer(子) → C++ 连接 → 对话框」的环；这条环由 C++ 侧持有，Python 的 gc
拆不掉，所以丢掉最后一个 Python 引用也没用。`deleteLater()` 让 Qt 连同子 timer 一起
销毁，环随之断开。

**内存**：对话框数量 6 → 0 是实测；**单张卡常驻堆占用没有测**（Qt 控件树的实际字节数
用 `sys.getsizeof` 量没有意义，本批没有做 allocator 级别的测量），所以这里只声称
"数量归零"，不声称省了多少 KB。

**有无新的系统调用 / 网络 / 磁盘 / 线程 / timer**：都没有。**新增 timer：0**（反而让
每张卡的 timer 从"活到 deadline"变成"活到结账"）。新增线程 0、新增 IO 0。

### 4. 「减少动画」为什么是空的（这一批最重要的诚实结论）

动手前按任务要求先找项目里已有的「减少动画」读取点：

```
rg -niE "reduce.?motion|prefers.?reduced|reduced_motion|减少动画|AA_Use[A-Z]|AA_Enable|AA_Disable" pet/
→ 0 命中（全仓 *.py / *.qss / *.toml / *.json 同样 0 命中）
```

配置里也没有这个键：`animation_gap_seconds`（桌宠动画间隔）、`anim_menu_stay_open`、
`festival_reminder_animation` 三个都**不是**「减少动画」，而且都不是助手在读。

按「没有这个偏好键就不许发明一个」的硬约束，本批**不新增键**，两枚视觉 timer 的默认
行为**保持原样**（转圈 90 ms、脉冲 600 ms）。要做这件事，缺的是这几步：

1. **键加在哪**：`pet/config.py` 的默认值字典（`"anim_menu_stay_open": False` 一带，
   `config.py:1341`）、normalize 段（`config.py:2401` 附近同一族）、以及持久化白名单
   （`1749` / `1777` / `2742` / `2758` 四处列表）。动手前必须先读
   `docs/SETTINGS-CHANGE-GATES.md`——新增一个持久设置要走那道闸。
2. **读在哪**：只有两个消费点，且**已经**有一个统一的挂点——`panel._visual_timers()`
   把「会话行转圈 + 步骤脉冲」收成一张表，`_visual_paused`（辅助页接管主区时）已经在用它
   停表。真正的接线点是 `panel._sync_spin_timer()`（`panel.py:2854`，那里已经有一个
   `if getattr(self, "_visual_paused", False)` 的短路）与 `cards.StepBar._sync_pulse()`
   （`cards.py:491`）。**不要**去动 `_advance_spin` / `_on_pulse` 本身。
3. **`motion_ms()` 不是挂点**：它是**时长**接缝，而助手面板里**一个
   `QPropertyAnimation` 都没有**（`rg -n "QPropertyAnimation" pet/assistant/ pet/chat/`
   只命中它自己的注释），`motion_ms` 的调用点也是 **0**。所以任务里「`motion_ms(0)`
   只算完成了时长接缝」这句话要再往前一步说：这条接缝目前**什么都没接着**。
   `MOTION_MS = 220` 眼下是个死令牌。本批没有删它（它是被指定的未来挂点），但任何
   「动效时长已经集中管理」的说法现在都不成立——A7 新增的
   `test_a7_motion_ms_is_the_single_zero_floor_duration_seam` 把这个边界写进了断言。

---

## 实机运行记录

全部在本机真实环境跑，不是 CI、不是 mock。

### 先红（`a7-red-before-2026-10-30.txt`）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -p no:cacheprovider \
    tests/test_agent_exec_confirm_ui.py tests/test_assistant_visual_tokens.py -k "a7_" -v
FAILED tests/test_agent_exec_confirm_ui.py::test_a7_the_card_carries_no_graphics_effect
FAILED tests/test_agent_exec_confirm_ui.py::test_a7_the_card_and_chip_sit_on_the_pinned_scale
FAILED tests/test_agent_exec_confirm_ui.py::test_a7_the_deny_button_wears_the_strong_hairline
FAILED tests/test_agent_exec_confirm_ui.py::test_a7_the_countdown_stops_the_moment_the_dialog_finishes
FAILED tests/test_agent_exec_confirm_ui.py::test_a7_a_finished_dialog_is_released_and_leaves_no_timers
================= 5 failed, 2 passed, 56 deselected in 3.04s ==================
```

诚实说明：**5 红 2 绿**，不是 7 红。绿的那两条（减少动画责任守卫、`motion_ms` 零下界
契约）钉的是**决定**而不是新行为——「没有键」这个事实本来就成立，所以它们指不出退化的
方向。它们是守卫，不是本批的行为回归用例，这一点不打算含糊过去。

### 后绿（验收命令，逐字）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_agent_exec_confirm_ui.py tests/test_assistant_visual_tokens.py \
    tests/test_assistant_panel.py tests/test_architecture.py
258 passed in 58.25s
```

（同一条命令在本批里跑过三次：258 passed in 57.16s / 58.25s，另有一次在改动前是
`251 passed in 58.38s`。上面这一行是**交付文件上最后一次**的记录。）

基线（A7 动手前，同一条命令）：`251 passed in 58.38s`。251 + 7 条新用例 = 258，
**全绿，无 skip、无 xfail**。`test_architecture.py` 的四个骨架行预算（`app.py` 4965/4988、
`overlay_shell.py` 6784/6784、`chat/widgets.py` 2650/2787、
`modern_settings_dialog.py` 2687/2690）**本批一个字节都没动**——改的是
`pet/chat/exec_confirm.py`，不在预算表里。

`ruff check`（产品 + 两个测试文件 + 全部 A7 探针）：`All checks passed!`
（首轮 3 条 F401 都在探针脚本里，`--fix` 清掉后复检全过。）

### 探针实测输出（关键行）

成对 A/B（`a7-paired-ab.py`）：

```
control_bare_qdialog: {"bare_qdialog_before": 0, "bare_qdialog_after": 0}
before.shadow:  card_has_graphics_effect=true   child_repaint 3.738/6.224 ms  grab 3.932 ms
after.shadow:   card_has_graphics_effect=false  child_repaint 0.370/1.437 ms  grab 1.272 ms
before.lifetime: dialogs_after=6  refs_alive=6  timers_active=6
after.lifetime:  dialogs_after=0  refs_alive=0  timers_active=0
```

倒计时三态（`a7-probe2.py`）：`active → destroyed → destroyed`（改前：`active` 全程）。

QSS 前后（同一探针取的规则体）：

```
card  before: border-radius: 14px;      after: border-radius: 12px;
chip  before: border-radius: 8px;  padding: 1px 8px;
      after:  border-radius: 11px; padding: 1px 9px; font-weight: 500;
deny  before: border: 1px solid #DFE3EA;  after: border: 1px solid #C9D0DC;
```

### 截图（`QT_QPA_PLATFORM=windows`，真实平台）

`python .scratch/assistant-45-completion/a7-shots.py` → 9 张，`非底像素` 最低 2.08%、
最高 8.74%，**空白/无内容 0 张**。逐张看过（不是只看像素比）：

| 状态 | 860×580 | 940×680 | 1200×800 |
|---|---|---|---|
| 确认卡 | 卡片、签、命令块、倒计时、页脚齐全 | 同 | 同 |
| 等待态 | 「正在处理…」+ 打字指示 + 停止键 | 同 | 同 |
| 思考脉冲 | 思考面板正文 + 两行步骤（进行中那行带实心节点 + 取消） | 同 | 同 |

九张里中文字形全部正常、**没有一个方块**，细线与圆角在三个档位都保持 1px。

两条诚实边界：

1. **确认卡是三档"取景框"里的合成图**。它是一张宽度被产品钉在 520–760 的对话框
   （`setMaximumWidth(760)`），强行 `resize(1200, 800)` 得到的是一张产品里不存在、
   中间一大片空白的卡。所以确认卡按**自然尺寸（实测 520×366）**拍，再居中贴到三档画布
   （画布色 = 面板画布 `#F5F6FA`）上。**合成是取景手段，不是产品渲染**；等待态与思考脉冲
   是面板本体按三档真实 `resize`，没有合成。
2. **脉冲是动画，静帧证明不了它在动**。截图证明的是「进行中那一行存在、节点是实心、
   取消键在」；「600 ms 脉冲 timer 真的在跑」由取景脚本里的
   `assert panel._bubbles[-1].steps.pulse_active()` 钉住（断言不过就不出图）。

### 顺手记录的两条观感/事实

- 取景脚本第一版截图里**倒计时那一行是空的**：我在脚本里先 `start_countdown` 却没
  先 `deadline.start()`，而 `_tick` 在 `_deadline_mono is None` 时直接 return。
  产品里 `ask()` 会在 `shown.wait()` 之后调 `window.start()`，而 `_present` 里的
  `start_countdown` 早于 `shown.set()`——也就是说**首帧那一行可能是空的，1 秒后自己
  补上**。这条顺序问题在 dispatch 边上，本批**没有动**，只记录在此。
- 探针/截图脚本会打印一条 `AttributeError: '_FakeService' object has no attribute
  'provider'` + 「助手摘要调度失败（已跳过）」。这是**既有**的良性旁路
  （`panel.py:4316` 起把压缩调度整段包在 `try/except` 里，「压缩是旁路，坏了不许影响
  对话」），测试替身没有 `provider` 而已，与 A7 无关，也不影响渲染。

### 别的批次可能踩到的冲突点

1. **`pet/chat/exec_confirm.py` 的对话框现在会在 `finished` 时被删掉。** 任何在用例里
   「先把对话框关掉、pump 一轮、再去摸它」的代码会撞 `RuntimeError: Internal C++ object
   already deleted`。现有用例侥幸没事，是因为它们关窗之后**没有**再 pump 就摸按钮
   （关窗请求是 queued 的，还没跑到）。要新增「关窗后行为」的用例，请在 `finished`
   **之前**抓数据。
2. **任务书里写的路径 `pet/assistant/exec_confirm.py` 不存在**，真文件是
   `pet/chat/exec_confirm.py`。它的色值是**字面量抄写**而不是 import 助手令牌——
   因为 `pet.chat` 不许反向依赖 `pet.assistant`（依赖方向见 AGENTS.md）。别为了
   "去重"改成 import，那会造出反向依赖；要改请改 `theme.TOKENS` 之外的另一条路。
3. **`theme.motion_ms()` / `MOTION_MS` 是死接缝**（0 调用点、0 个
   `QPropertyAnimation`）。谁要声称「动效时长已集中」或打算接减少动画，先读本报告
   第 4 节，别以为改 `motion_ms` 就能影响任何东西。
4. **减少动画的键一旦要加**，`test_a7_visual_timers_stay_ungated_until_a_reduce_motion_key_exists`
   会立刻变红，并直接点名两个必须接线的函数。这是故意留的绊索，不是误报——按提示接上
   两个 `_sync_*` 再放行。
5. 本树**没有 `.git`**，`git status` / `git diff --numstat` 在这里不可用；行数以
   `.scratch/assistant-45-completion/a7-baseline/` 的 `diff -u` 为准。下一批如果也要
   报增删行数，得先自己 `cp` 基线。
