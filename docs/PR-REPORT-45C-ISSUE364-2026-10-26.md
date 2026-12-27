# issue #364：坏槽档案的报错改成「能照做的一句话」（ISSUE364）

- 基线 HEAD：`f999d77a`（本地领先 `origin/main` 296 个提交；工作树另有约 3000 行他人在途改动，本次不提交、不碰）
- 分支范围：`pet/overlay_shell.py`（抛出/上报那段）+ 新增 `tests/test_slot_corrupt_message.py`
- 相关 triage：`docs/ISSUE-TRIAGE-2026-10-25.md` §B-6

## 0. 事故与改法

用户看到的原文（报告者截图逐字一致）：

```
slot-0: SlotSnapshot(corrupt, slot=0, gen=None)
```

它由 `_build_slot_sprite` 的四处 `raise RuntimeError(f"slot-{slot}: {state}")` 产生，
`state` 是 `pet_profiles.SlotSnapshot` / `ProfileResult`，两者的 `__str__` 就是 dataclass
repr。这句话最终出现在两个用户面上：

1. **启动失败对话框**：`pet/app.py:4945` `controller.start()` 抛 → `_show_startup_error(..., str(exc))`
   原样贴进对话框（`pet/app.py:4948`）；
2. **点「生成 / 恢复」的气泡**：`_notify_spawn_failed` → `_spawn_failure_text` 把 `str(exc)` 拼进
   「生成桌宠失败（slot-0）：…」。

复现路径（本机实测 traceback，代次侧车损坏时）：

```
File "pet/overlay_shell.py", line 1177, in __init__     self._build()
File "pet/overlay_shell.py", line 1258, in _build       self._spawn_slot(0)
File "pet/overlay_shell.py", line 5199, in _spawn_slot  self._build_slot_sprite(slot)
File "pet/overlay_shell.py", line 5234, in _build_slot_sprite
    raise RuntimeError(f"slot-{slot}: {snapshot}")
RuntimeError: slot-0: SlotSnapshot(corrupt, slot=0, gen=None)
```

注意范围：`config-slot-0.json` 本身损坏时，迁移返回 `target-corrupt` → 该槽在**内存里**摘出活跃集合，
启动不炸（2026-10-10 ops D2 的既有口径，本次一字未改）。repr 泄漏的是**迁移放行、`read_slot_snapshot`
不放行**的那一批：代次侧车 `overlay-slot-generations.json` 损坏、锁超时，以及用户在运行中点「生成」时
档案坏了——这几种都会走到 `_build_slot_sprite` 的四处抛出点。

改法（只改呈现，不改恢复语义）：四处统一走同一个 "raise 工厂" `slot_unusable(state)`，产出

```
slot-0 的档案不可用：<config-slot-0.json 的绝对路径>；原因：<state.reason 或 state.status>。
原文件未被改写，修好或移走该文件后重启即可恢复。
```

- 槽位号、**出事文件的绝对路径**、原因、恢复方式四件都在；不再出现任何 dataclass repr；
- `getattr(state, "path", None)` 优先用结果自带路径——`begin_slot_generation` 失败的 `path` 是**代次侧车**
  （`overlay-slot-generations.json`），诊断就跟着那个文件走；`SlotSnapshot` 没有 `.path` 时回落到该槽档案，
  锁超时（`profile=None`）也照样有路径；
- 语义没动：仍然**抛异常**（不改成"跳过这一只"）、仍然不写盘、不备份、不自动修复、不碰活跃集合。

## 1. 修改文件说明

### 1.1 `pet/overlay_shell.py`

真实 diff 数字（`git diff --numstat -- pet/overlay_shell.py`）：

```
13	10	pet/overlay_shell.py
```

同一文件里还有**别人的在途改动**（自言自语朗读改线 `self_talk_voice`，4 增 3 删，本次工作期间由另一进程写入，
行号从 6781 变 6782 后与我这边独立）。**本片自己的账是 +9/−7（净 +2）**，逐 hunk：

| hunk（改后行号） | 改了什么 | 为什么 | +/− |
|---|---|---|---:|
| `121-127` `from .config import (...)` | 加一个名字 `normalize_pet_profile_snapshot` | 为下面第 3 行腾预算（见 1.2 行数核算）：该符号原本在两个函数里各有一条惰性 import，提升到模块级后两处副本都成了冗余（`pet.config` 本来就是模块级 import，不新增依赖、不新增模块加载） | +1/−0 |
| `418-421` `_SpriteConfig.__init__` | 删掉那条局部 `from .config import normalize_pet_profile_snapshot` | 同上：模块级已有同名导入，留着就是重复 import（AGENTS §4「删掉因你的改动而变得无用的 import」） | +0/−1 |
| `5229-5235` `_build_slot_sprite` 头部 | 新增 3 行 `slot_unusable(state)`（def + 取路径 + 组文案），前面空 1 行 | 四处抛出点共用一句话，避免四份措辞漂移；行内的尾注释点明"槽号 + 档案 + 恢复方式，不含内部 repr" | +4/−0 |
| `5236-5240` | 四处 `raise RuntimeError(f"slot-{slot}: {state}")` → `raise slot_unusable(...)` | 这是本 issue 的本体：不再把 `SlotSnapshot(...)` / `ProfileResult(...)` 的 repr 交给用户 | +4/−4 |
| `5241-5242` | 删掉播种分支里那条局部 `from .config import …` 及其后的空行 | 同第 2 行 | +0/−2 |

### 1.2 行数预算核算（`tests/test_architecture.py::test_c_line_structural_line_budgets`）

| 文件 | 预算 | 本次工作开始（03:17） | 现在 | 余量 | 结论 |
|---|---:|---:|---:|---:|---|
| `pet/overlay_shell.py` | 6784 | 6781 | **6784** | **0** | 硬门禁通过（断言只在 `>` 时红），但**零余量** |

加 3 行后的钱是怎么找回来的：把两条函数内惰性 import 提升到模块级（`+1−2−1 = −2`），
净 +4（新增工厂）−2 = **+2**，再加上同一文件里在途的 `self_talk_voice` 改动 +1，落在 6784。
没有压行宽、没有合并语句、没有删注释。**警告**：该文件现在正好等于预算，任何第三方的净增都会撞线
（见 §5 的 (d) 建议——把这句话下沉到 `pet/pet_profiles.py` 可回收这 4 行）。

### 1.3 新增 `tests/test_slot_corrupt_message.py`（241 行，未跟踪）

6 条用例，逐条对着验收的 (a)(b)(c)(d)：

| 用例 | 覆盖的验收 |
|---|---|
| `test_corrupt_slot_reports_path_not_repr_on_startup` | (a)(b)(c)：报告者现场（代次侧车坏）→ 构造期启动报错文本；档案与侧车字节前后一致；目录里不出现 `.corrupt-*` / `.bak` |
| `test_corrupt_slot_profile_spawn_bubble_reports_path_not_repr` | (a)(b)(c)：运行中点「生成」的气泡文本；坏档案字节不变；失败不留半只 sprite |
| `test_corrupt_slot_still_aborts_instead_of_skipping` | (d)：非 ok（`lock-timeout`）**仍然抛**，不许把中止悄悄降级成跳过；原因要如实带出 |
| `test_every_failure_site_speaks_the_same_language` | (a)(b)：另外三处抛出点（播种写档案 / 推进代次 / 推进后重读）也必须是同一句人话，漏一处就还是 repr |
| `test_non_slot_only_migration_still_aborts_startup` | (d)：涉及全局面的迁移失败（`source-corrupt`）仍照旧中止启动 |
| `test_empty_reason_falls_back_to_status` | 边界：写结果的 `reason` 为空（`reset-pending`）时，原因回落 `status`，不留空白 |

## 2. 性能分析

命令与环境：Windows 10 + CPython 3.13 + `timeit`，n = 200 000 次/项，本机同进程实测。

| 项 | 数字 |
|---|---|
| 稳态（每 tick）：新增成本 | **0**。`_build_slot_sprite` 只被 `_spawn_slot` 调用（启动复活、点「生成」、`_restore_spawned_pets` 三条路），不在 `TickDriver` 的回调表上；60 Hz 下每帧新增调用 **0 次** |
| 每次 spawn 的固定成本（成功路径） | `slot_unusable` 闭包创建 **0.210 µs/次**，闭包对象 **144 B**（一次性、随调用结束回收） |
| 失败路径（每次失败一次） | 整句构造 **8.95 µs/次**；其中 `pet_profiles.slot_profile_path()` 占 **2.39 µs**（本来就已在气泡分支里跑过一次），本次新增部分 ≈ **6.6 µs**；字符串 **122 字符**（≈244 B + str 头） |
| 系统调用 | **0 新增**：构造句子时对 `builtins.open` / `io.open` / `os.stat` 计数均为 **0 / 0 / 0**（探针见 §3 第 6 条）。`slot_profile_path` 是纯 `Path` 拼接，不落盘 |
| 线程 / 网络 / 磁盘读 | **0 新增**（本改动没有任何 I/O 调用，失败路径本来就立刻中止） |
| 顺带的**减少** | 删掉 2 条函数内 `from pet.config import normalize_pet_profile_snapshot`：单条实测 **0.573 µs/次**（空调用基线 0.033 µs），净省 ≈ **0.540 µs/次**；其中一条在 `_SpriteConfig.__init__`——该构造函数每次取 per-sprite 配置都会跑（tick/菜单/气泡各路），所以这是每次取配置省 0.5 µs 量级的稳态小收益 |
| 内存 | 无增长：唯一新增对象是失败时那个 Error（本来就要建）与每次 spawn 的 144 B 闭包；模块级只多绑定一个已有名字 |

触发频率：稳态 0 次；失败路径每次"用户点生成 / 启动复活失败"各 1 次，人类操作量级。

## 3. 实机运行记录

以下全部在本机真实环境（Windows，非 CI）跑过，Qt 一律 `QT_QPA_PLATFORM=offscreen` + `-p no:cacheprovider`。

**1) 先红**（改代码之前）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_slot_corrupt_message.py -p no:cacheprovider -q
...
E   AssertionError: 用户可见文本泄漏内部 repr（SlotSnapshot(）：'slot-0: SlotSnapshot(lock-timeout, slot=0, gen=None)'
3 failed, 1 passed in 2.44s
```
（红的正是本 issue：文本里逐字含 `SlotSnapshot(`、`slot=0, gen=None`。）

**2) 后绿**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_slot_corrupt_message.py -p no:cacheprovider -q
.....                                                                    [100%]
5 passed in 5.42s
```

**3) 多抛出点用例确实能红**（把另外三处临时改回 repr，跑完已恢复）：

```
1 failed, 4 passed in 2.19s
E  AssertionError: 必须给出出事的那个文件路径："slot-1: ProfileResult(write-failed, reason='档案写入失败')"
```

**4) 聚焦回归**（真实命令与输出摘要，全部绿）：

```
$ python -m pytest tests/test_slot_corrupt_message.py tests/test_pet_profiles.py tests/test_slot0_lifecycle.py \
    tests/test_slot0_ownership.py tests/test_profile_snapshot_normalization.py \
    tests/test_settings_profile_integration.py tests/test_settings_slot_config_route.py \
    tests/test_settings_stale_form_exit.py -p no:cacheprovider -q
257 passed in 100.35s

$ python -m pytest tests/test_overlay_spawn.py tests/test_no_pet_startup_notice.py \
    tests/test_overlay_per_slot_settings.py tests/test_overlay_profile_reset.py -p no:cacheprovider -q
61 passed in 12.87s

$ python -m pytest tests/test_overlay_hosts_multiscreen.py tests/test_island_chat_identity.py \
    tests/test_process_service_identity.py tests/test_weather_menu.py -p no:cacheprovider -q
114 passed in 11.27s

$ python -m pytest tests/test_overlay_cross_screen_switch.py tests/test_overlay_lifecycle_gaps.py \
    tests/test_overlay_hidden_polling.py tests/test_overlay_independent_screens.py -p no:cacheprovider -q
38 passed in 10.39s

$ python -m pytest tests/test_sprite_menu_facade.py tests/test_overlay_settings_command.py \
    tests/test_overlay_window_capabilities.py tests/test_overlay_hardening.py -p no:cacheprovider -q
118 passed in 6.95s
```

（用例清单来自 `grep -rln "slot_snapshot|read_slot_snapshot|_build_slot_sprite|_SpriteConfig" tests/`，
不是手挑；`_SpriteConfig` 那条 import 改动额外带动了后两组。）

**5) 门禁**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py -p no:cacheprovider -q
21 passed in 4.31s          # 含 test_c_line_structural_line_budgets（6784 ≤ 6784）

$ python -m ruff check pet tests tools
All checks passed!
```

**6) 用户可见文本与"一个字节都没改"的实测**（`_make_persistent_shell` + 真 Config/真 sprite，sha256 前 16 位）：

现场 A（报告者现场：`overlay-slot-generations.json` 半写，`config-slot-0.json` 完好，slot0 在活跃集合里）：

```
[A 启动报错文本]
slot-0 的档案不可用：C:\...\dsh-pet-standalone\config-slot-0.json；原因：代次文件不可信：
C:\...\dsh-pet-standalone\overlay-slot-generations.json。原文件未被改写，修好或移走该文件后重启即可恢复。
[A 字节] profile 36b369add13eed78 -> 36b369add13eed78 | gen 9af106e8739f27ed -> 9af106e8739f27ed
[A 目录里的文件] ['.config-write.lock', 'config-slot-0.json', 'config.json',
                  'overlay-active-pets.json', 'overlay-slot-generations.json']
```

现场 B（`config-slot-0.json` 截断坏，用户点「生成」的气泡，经 `show_bubble` 截获）：

```
[B 气泡文本]
生成桌宠失败（slot-0）：slot-0 的档案不可用：C:\...\config-slot-0.json；原因：档案不可信（corrupt）。
原文件未被改写，修好或移走该文件后重启即可恢复。
档案：C:\...\config-slot-0.json
[B 字节] profile dde12b6db5feb758 -> dde12b6db5feb758
```

两处都没有 `SlotSnapshot(` / `gen=` / `corrupt,`；没有生成任何备份副本；活跃集合文件未被改写
（启动与失败路径都不落盘，这是既有语义）。

**7) 探针：句子构造不碰磁盘**：patch `builtins.open` / `io.open` / `os.stat` 计数后构造一次文案，
`open/io.open: 0 | os.stat: 0`。

**8) 换工作目录 + 边界值**（`cd` 到 `C:\Users\me\AppData\Local\Temp` 后跑同一路径）：

```
cwd = C:\Users\me\AppData\Local\Temp
MESSAGE: 生成桌宠失败（slot-0）：slot-0 的档案不可用：C:\Users\me\AppData\Local\Temp\tmpz8e193ci\...
is_absolute_in_text: True
```
报错里的路径是绝对路径、与 cwd 无关。边界（写结果 `reason` 为空，`pending_resets` 造出的 `reset-pending`）：

```
PENDING-RESET MESSAGE: slot-1 的档案不可用：C:\...\config-slot-1.json；原因：reset-pending。
原文件未被改写，修好或移走该文件后重启即可恢复。
```
即 `state.reason or state.status` 的回落生效，不会出现空的"原因："（已固化为第 6 条用例）。

**9) 已知的门禁红（由本任务指令造成，需主线落；是本批次共性，不是这一份特有）**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pr_report_discipline.py -p no:cacheprovider -q
6 failed, 327 passed in 3.91s
FAILED ...::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE338-2026-10-26.md]
FAILED ...::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE347-2026-10-26.md]
FAILED ...::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE352-2026-10-26.md]
FAILED ...::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE353-2026-10-26.md]
FAILED ...::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE364-2026-10-26.md]
FAILED ...::test_report_is_registered_in_index[PR-REPORT-45C-ISSUE368-2026-10-26.md]
```
原因：任务要求「不要动 `docs/INDEX.md`，主线统一登记」，而 `test_pr_report_discipline.py` 要求
生效日之后的报告必须在 `docs/INDEX.md` 登记。**登记那几行由主线一次性加即可转绿**（本报告那一行原文见 §5(e)）；
`PR-REPORT-45C-*` 这一批 6 份报告目前都在等同一件事。

**10) 收尾复核（写完报告后在同一工作树上重跑）**：

```
$ wc -l pet/overlay_shell.py pet/app.py
  6784 pet/overlay_shell.py
  4965 pet/app.py
$ git diff --numstat -- pet/overlay_shell.py
13	10	pet/overlay_shell.py
$ python -m ruff check pet tests tools
All checks passed!
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_slot_corrupt_message.py tests/test_architecture.py -p no:cacheprovider -q
27 passed in 4.58s
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_overlay_spawn.py tests/test_no_pet_startup_notice.py     tests/test_slot0_lifecycle.py tests/test_pet_profiles.py tests/test_slot0_ownership.py     tests/test_profile_snapshot_normalization.py -p no:cacheprovider -q
188 passed in 13.96s
```

## 4. 没有验证的部分

1. **真窗口 / 真屏 / 真对话框**：全部 offscreen + 假屏，没有渲染过 `_show_startup_error` 的真实对话框，
   也没有在真双屏上跑过。对话框那条结论来自代码路径（`str(exc)` 原样传入），不是截图证据。
2. **报告者的原始档案**：拿不到 issue 作者本机的 `config-slot-0.json` / `overlay-slot-generations.json`，
   复现用的是合成坏档案（截断 JSON、缺 `version` 的代次表）。他到底是哪一份坏，仍未确认。
3. **「修好后重启即可恢复」的端到端**：没有在真机上做"改好坏文件 → 重启 → 那只宠回来"的完整走查；
   这句话与 `pet/app.py` 既有降级文案同口径，但本轮没实测。
4. **同文件里他人的在途改动**（`self_talk_voice` 自言自语朗读改线）：不在本任务范围，但它与我的 hunk 同文件、
   同时存在；我的所有测试是在它已经存在的工作树上跑的，没有单独隔离验证过两者互相影响。
5. **构建产物（PyInstaller onedir）**：未构建、未跑打包产物。

## 5. 风险点与建议主线落的 diff（这些文件我按指令没动手）

**风险 1：`pet/overlay_shell.py` 现在是 6784 / 6784，零余量。** 同一文件里还有他人在途改动，
任何人再净增一行就会撞 `test_c_line_structural_line_budgets`。降低风险的做法见 (d)。

**风险 2：气泡里路径出现两次。** `_spawn_failure_text` 尾巴上那条 `档案：<路径>` 是为"异常本身没带路径"
准备的兜底；我这句已经带路径，于是现场 B 的气泡把同一路径写了两遍（功能正确、属观感冗余）。
修它要 +1 行，当前预算放不下，留作 follow-up：

```python
# pet/overlay_shell.py:5103 `_spawn_failure_text`（+1 行；需先腾预算）
         config_dir = self._spawn_config_dir()
-        if config_dir:
+        if config_dir and not getattr(exc, "names_profile", False):
             try:
                 text += f"\n档案：{pet_profiles.slot_profile_path(config_dir, slot)}"
```
（配套在 `slot_unusable` 里给 `error.names_profile = True`，再 +1 行。）

**风险 3：`reason` 里带着英文状态词**（`档案不可信（corrupt）`）。这是 `pet_profiles.read_slot_snapshot`
的原文，保留它是为了可诊断性（用户/客服能一眼对上日志）；要全中文就得在 `pet_profiles` 里做状态→措辞映射。

**(a) `pet/app.py:1443`（该文件现 4965 行 / 预算 4988，23 行余量，可落）** —— 同族 repr 泄漏：全局面迁移失败时
`raise RuntimeError(str(migration))` 把 `Slot0Migration(source-corrupt, reason='…')` 直接交给启动对话框。

```python
# pet/app.py:1441 附近
         if not migration.ok:
             if not migration.slot_only_problem:
-                raise RuntimeError(str(migration))
+                raise RuntimeError(
+                    f"启动中止：全局配置迁移不可信（{migration.status}）：{migration.reason}；"
+                    f"文件：{migration.source_path or migration.profile_path}。"
+                    "迁移未完成，原文件未被改写；修好该文件（或用同名 .bak 备份恢复）后重启即可。")
             self._mark_slot0_profile_unusable(migration)
```

**(b) `pet/overlay_shell.py:1247`（同一处的 overlay 侧，零净增行，可落）**：

```python
             if not migration.ok:
                 if not migration.slot_only_problem:
-                    raise RuntimeError(str(migration))
+                    raise RuntimeError(f"启动中止：全局配置迁移不可信（{migration.status}）：{migration.reason}；文件：{migration.source_path or migration.profile_path}。原文件未被改写，修好它后重启即可。")
```

**(c) 覆盖"启动即中止"的另一条口径**：`_build_slot_sprite` 的失败仍会**中止启动**（本片刻意不动语义）。
若产品上决定「一只坏槽不该拖死整个启动」，那是 app.py 侧的降级决策（`_mark_slot0_profile_unusable` 已有先例），
需要单独一片，不要在呈现层顺手改。

**(d) 建议：把这句文案下沉到 `pet/pet_profiles.py`**（`SlotSnapshot.diagnosis()` / 一个
`slot_unusable_text(slot, state, config_dir)`），让 app 侧与 overlay 侧共用同一份措辞。收益：
本文件的 4 行全部回收（余量从 0 回到 4）、app.py 的 (a) 那段也复用同一句、`SlotSnapshot.__str__`
可以保留给日志（repr 进日志没问题，进 UI 才有问题）。

**(e) `docs/INDEX.md` 登记行（本任务禁止我改，主线加一行即可转绿）**：

```markdown
- [坏槽档案的报错改成能照做的一句话（issue #364，2026-10-26）](PR-REPORT-45C-ISSUE364-2026-10-26.md)：**文案与可诊断性修复**（`pet/overlay_shell.py` +9/−7、新增 `tests/test_slot_corrupt_message.py` 241 行 6 条用例）。`_build_slot_sprite` 四处 `raise RuntimeError(f"slot-{slot}: {state}")` 把 `SlotSnapshot(...)`/`ProfileResult(...)` 的 dataclass repr 直接贴进启动失败对话框与"生成失败"气泡；现统一走 `slot_unusable(state)`，一句话给出槽号、出事文件绝对路径（代次侧车失败就指向侧车）、原因与恢复方式。恢复语义一字未改：仍抛、仍不写盘、不备份、不自动修复、不碰活跃集合。实测句子构造 8.95 µs（n=200k）、闭包 0.210 µs/144 B、`open`/`stat` 计数 0，稳态每 tick 0 次调用；顺带删掉两条函数内 import（−0.54 µs/次）。**未验**：真窗口对话框、报告者原始档案、修好后重启的端到端、打包产物。**注意**：`overlay_shell.py` 现为 6784/6784，零余量。 | 改坏槽档案的报错文案、或回答「启动报错 SlotSnapshot(corrupt…) 是什么」时读。
```
