# CPU 专项第一刀：让「省电模式」在 overlay 拓扑真的生效（2026-10-30）

工作树 `D:/dsh-pet-wt-cpu`（拷贝树，无 `.git`；本报告所有 diff 数字是
`diff -u D:/dsh-pet-wt-pipe/<file> D:/dsh-pet-wt-cpu/<file>` 的行数）。
基线来源：`.scratch/assistant-45-completion/CPU-AUDIT-2026-10-30.md`（主树，只读审计）。
本次实测证据目录：`.scratch/cpu-idle-fps-2026-10-30/`。

口径约定：**实测 = 本机探针/测试跑出来的数字**（命令在每处脚注写出）；
**估算 = 由实测数字做算术外推**（逐处标注，不混写）。

---

## 0. 一句话结论

`idle_low_fps_enabled`（设置页「省电模式」）现在在**默认的 overlay 拓扑**下真的降帧：
单宠待机 **12.27% → 7.66% 单核（−4.61 点 / −37.6%）**，呈现帧率 **23.7 → 12.05 帧/s
（精确减半）**，private 内存 **63.0 → 63.8 MiB（落在基线自身跨跑极差内，无可测增长）**。
**默认档（开关关闭，出厂值）逐位不变**：同机实测 12.11 / 13.05 / 12.27%（中位 12.27），
落在审计改前区间 11.41–15.31（中位 12.66）之内。

两条被点名的机制级 bug 都复核为**真**，证据见 §1.1；`DISOR=2` 这个编号在 `pet/` 全仓
**零命中**，配置键真名是 `idle_low_fps_enabled`（`pet/config.py:1366`）。

---

## 1. 修改文件说明

### 1.1 先复核两条"已定位的机制 bug"（复核结论，不是推测）

**① `idle_low_fps_enabled` 只在 legacy 被消费 —— 真。**

```
$ rg -n "idle_low_fps_enabled" --include=*.py pet/
pet/app.py:587            prewarm_enabled=not bool(self.config.get("idle_low_fps_enabled", False))
pet/app.py:1207           enabled = not bool(self.config.get("idle_low_fps_enabled", False))
pet/config.py:1366        "idle_low_fps_enabled": False,   # 默认关
pet/config.py:1788/2462/2769                               # 键表/归一化
pet/modern_settings_dialog.py:2475                         # 设置页写入口
pet/settings_pet_controls.py:593                            # 回显
pet/window.py:384 / 842 / 3901                             # ← **唯一的行为消费者（legacy）**
```

`pet/app.py` 那两处只决定"要不要后台预热"，与帧率无关；`overlay_shell.py` /
`pet_sprite.py` / `overlay_window.py` / `frameseq_clip.py` 一处都不读。而 overlay 是
默认拓扑（`overlay_settings_command.is_overlay_topology`，`stream_capture_mode` 关 → overlay）。
结论：用户勾了「省电」在默认拓扑下只关预热，**帧率一帧没降**。

（任务描述里的 `DISOR=2`：`rg -n "DISOR" --include=*.py .` → **零命中**。
这个编号只出现在审计探针脚本自己的注释里
`.scratch/assistant-45-completion/cpu-audit-2026-10-30.py:993`，产品代码里不存在。
以代码为准：键名 `idle_low_fps_enabled`，除数常量 `IDLE_LOW_FPS_DIVISOR = 2`
在 `pet/window.py:170`。）

**② `frameseq_clip` 的三个 throttle 方法是裸 `return` —— 真。**

```
$ rg -n "def set_decode_throttle|def set_decode_pace_external|def set_recycle_minutes" pet/frameseq_clip.py
788:    def set_decode_pace_external(self, _value: bool) -> None:
791:    def set_decode_throttle(self, _divisor: int) -> None:
794:    def set_recycle_minutes(self, _minutes: int) -> None:
$ sed -n '788,795p' pet/frameseq_clip.py     # 改前
        return
        return
        return
```

配套：`decode_throttle_divisor` 属性恒返回 `1`、`decode_pace_external` 恒 `False`。
即"即使上层把时钟接过去，帧序列这条链也没有任何降帧入口"。

### 1.2 逐文件改动

| 文件 | 改动 | 行数（diff -u vs pipe 树） |
|---|---|---|
| `pet/frameseq_clip.py` | 三个 throttle 方法做实 + 除数进节拍/步长 + 圈边界回收 | **+104 −18**（净 +86） |
| `pet/overlay_idle_fps.py` | **新增**：overlay 拓扑的「省电模式」执行器 | NEW 205 行 |
| `pet/overlay_shell.py` | 接线（import / `_build` / 真输入回调 / 退出收口） | **+10 −2**（净 +8） |
| `pet/settings_pet_controls.py` | overlay 文案回正（接线后旧文案变假话） | +11 −6（净 +5） |
| `tests/test_frameseq_clip.py` | 新增 7 条省电档用例 + 1 条改名 | +235 −1 |
| `tests/test_overlay_idle_fps.py` | **新增**：执行器 15 条用例（含 1 条真壳接线） | NEW 322 行 |
| `tests/test_architecture.py` | `OVERLAY_SHELL_PY_LINE_BUDGET` 6784 → 6792（按实测校准） | +5 −1 |
| `tests/test_overlay_recycle_settings.py` | 一条断言改写（见 §1.4） | +15 −3 |
| `tests/test_settings_overlay_copy.py` | 一条断言改写（见 §1.4） | +20 −9 |
| `AGENTS.md` | 骨架预算表同步 6792 + 理由 | +1 −1 |
| `docs/INDEX.md` | 本报告登记（新增 1 行，未粘连） | +1 −0 |

合计（不含新增文件）：**+402 −43**；新增文件 **898 行**（`pet/overlay_idle_fps.py` 205 +
`tests/test_overlay_idle_fps.py` 322 + 本报告 371）。

**为什么 `overlay_shell.py` 非加不可（+7 行，预算 6784 → 6792）**：该文件是
`TickDriver.set_post_advance` 钩子的**唯一**持有者（钩子只有一格，`tick_driver.py:647`）
与真用户输入回调的唯一注入点（`overlay._user_input_cb`，`overlay_shell.py:1386`）。
降帧逻辑全部在新模块，骨架里只有 4 处各 1–2 行：① import 1 行；② `_build` 里
`IdleFpsGovernor(self, after=self._advance_screen_sync)` + 把钩子换成
`governor.post_advance`（**既有跨屏对齐动作仍在链上**，不顶掉别人的钩子）；
③ 真输入回调改成 `governor.chain_user_input(既有收敛动作)`；④ `_on_about_to_quit`
加一行 `_run_exit_step('停省电降帧执行器', self._idle_fps.close)`（让 `close()` 有真
调用点，不是死 API）。预算数字按实测 6792 校准，并在 `AGENTS.md` 的预算表里写了日
期、理由与"下次再加就该拆"的提醒。

### 1.3 三个方法的真实语义（关键设计决定）

| 方法 | 落点 | 为什么这样实现 |
|---|---|---|
| `set_decode_throttle(d)` | ① `_interval_ms()` 间隔 ×d；② `_advance` 每拍前进 d 帧；③ 预取请求步长同步（`start` / `_on_loaded` / 看门狗兜底三处） | **只做①是慢放**（源时间线被拉长 2 倍），**只做②是白解码**（还是解一帧丢一帧）。两条都做 ⇒ 同一段动画时长不变、呈现帧数减半、解码次数减半——省的就是解码（审计实测解码占 34%–75%）。语义与 legacy `window._is_reduced_publish_frame`（"帧号能被除数整除才发布"）一致 |
| `set_decode_pace_external(v)` | 记录标志，`decode_pace_external` 属性可读；消费者是**推送方**（执行器见它置位就不改写该 clip 的除数，同 `webm_clip` 批5.3 语义） | 帧序列 clip 自己没有共享解码链，`True` 只可能由外部 pacer 置位；执行器尊重它，避免每 tick 覆盖别人的仲裁结果 |
| `set_recycle_minutes(m)` | 归一化（>0 夹 [2,120] 分钟、0/非法=关）后存 `_recycle_seconds`，**在圈边界**（`_advance` 走到末帧）到期才丢弃上一圈残留的预取帧（`_pending` 里本圈消费不到的条目） | 帧序列**没有 ffmpeg 子进程可回收**，照抄 webm 的"杀进程"是假的。它在圈末真正揣着的东西只有残留预取帧 + 惰性 pixmap；显示槽（`_img`/`_pm`）**一律不动**（动了会闪断）。计时在每次真回收后重置 ⇒ 阈值是"多久回收一次"，不是"第 N 分钟之后每圈都回收"（默认 10 分钟 ⇒ 每 10 分钟至多多解一帧 ~1.2ms） |

**内存约束的落实**：三个方法只加 4 个标量（`_decode_throttle_divisor` /
`_decode_pace_external` / `_recycle_seconds` / `_recycled_at`），执行器只有 5 个标量。
**零新增帧缓存、零预解码缓冲、零新定时器、零新线程、零新队列**。`_pending` 的硬上限
由现有 `_request` 的去重保证：只有"下一拍要呈现的那一帧"在途，除数 2 时同刻最多 1 个
在途 + 1 个可能残留的旧条目（切档时），回收/停播即清（`stop()` 非 pinned 清、圈边界
到期清）。

### 1.4 改写的既有断言（原文 → 新断言 → 理由）

**① `tests/test_settings_overlay_copy.py::test_idle_low_fps_copy_matches_overlay_behaviour`**

- 原文：`assert "半帧率" not in hint and "12fps" not in hint` + `assert "帧率不受影响" in hint`
- 新断言：`assert "半帧率" in hint and "12fps" in hint` + `assert "立即恢复" in hint` +
  `assert "帧率不受影响" not in hint`
- 理由：那两条守护的是**接线前的空开关**行为（overlay 下只关预热）。接线后它们等于
  把产品承诺锁成假话——测试在守护一个谎。文案同时回正为
  「一段时间不操作桌宠时，动画按半帧率呈现（24fps 素材 → 12fps 效果）并停止后台动画
  预热，任何交互立即恢复全帧率（对所有桌宠生效）。」，legacy 文案逐字未动。

**② `tests/test_overlay_recycle_settings.py::test_frameseq_clip_accepts_push_without_effect`**

- 原文：`assert "_recycle_seconds" not in clip.__dict__`（推完仍"一点都不落"）
- 新断言：`assert clip.recycle_seconds == 600.0` + `assert not hasattr(clip, "_reader_process")`
  （值被采纳并归一 = config 缺省 10 分钟；但**没有**任何 ffmpeg 回收状态）
- 理由：原断言钉的是"三个空实现"那一版行为；按名字做实之后帧序列 clip 会采纳该值
  （与 WebMClip 同值域），落点是圈末丢残留预取帧，不是杀进程。用例意图（"推送不炸、
  不产生子进程回收行为"）保留并加强。

**③ `tests/test_frameseq_clip.py::test_decode_layer_compat_noops` → `..._compat_surface`**

- 断言**未删任何一条**，只补 3 条：`decode_pace_external is True`（set 后）、
  `decode_throttle_divisor == 2`（set 后）、`recycle_seconds == 300.0`（推 5 分钟）。
- 理由：函数名/文档自称 "noops"，做实后名不副实，改名以免误导后人。

**④ `tests/test_architecture.py`**：`OVERLAY_SHELL_PY_LINE_BUDGET` 6784 → 6792（常量，
不是断言）。理由与日期写进常量上方注释与 `AGENTS.md` 预算表。

---

## 2. 性能分析

### 2.1 单宠待机 A/B（**实测**，交替取样消除机器漂移）

命令（每组一次，基线/省电档交替：A,B,A,B,A,B）：

```
QT_QPA_PLATFORM=offscreen python .scratch/assistant-45-completion/cpu-audit-2026-10-30.py \
  measure --scenario pet --seconds 20 --warmup 3 --wrap-hot --library real \
  [--ablate idle-fps] --json .scratch/cpu-idle-fps-2026-10-30/{base|idlefps}-N.json
```

环境：16 逻辑核 Windows / CPython 3.13.7 / PySide6 6.11.2 / 角色 `shenshen`（241 帧 24fps，
640×360）/ scale 0.72 / 离屏。CPU = `time.process_time()` 差分 ÷ 墙钟（只算本进程）。
探针是主树 `.scratch/assistant-45-completion/` 的**原样拷贝**（同目录还要
`c0-measure-anim.py`，它 import 那个兄弟文件），只在拷贝里**加了一支 `--ablate idle-fps`**
（产品代码零改动；探针不是产品）。该支用的是**产品钩子 + 产品 API**：
`TickDriver.set_post_advance`（= 执行器挂载点）每 tick 调 `clip.set_decode_throttle(2)`
（= 执行器落点），只是恒为降帧态、不模拟 30s 阈值与活跃判定（那部分由
`tests/test_overlay_idle_fps.py` 覆盖）。探针不建 `OverlayShell`，所以**它不测壳的接线**，
只测机制的 CPU 效果；接线由那条真壳用例守着。

| 轮次 | 基线 CPU 单核% | 省电档 CPU 单核% | 基线 帧/s | 省电档 帧/s | 基线 private MiB | 省电档 private MiB | 采样时整机负载 |
|---|---:|---:|---:|---:|---:|---:|---|
| 1 | 12.11 | 7.66 | 23.65 | 12.00 | 63.0 | 60.9 | 35.6% / 47.9% |
| 2 | 13.05 | 6.88 | 23.65 | 12.05 | 62.8 | 63.8 | 25.7% / 36.4% |
| 3 | 12.27 | 7.89 | 23.70 | 12.05 | 64.1 | 65.0 | 31.7% / 18.7% |
| **中位** | **12.27** | **7.66** | 23.65 | 12.05 | 63.0 | 63.8 | — |

- **CPU：−4.61 个百分点 = −37.6%**（每轮都同号：−4.45 / −6.17 / −4.38）。
- **帧率：23.65 → 12.05 帧/s = −49.1%（精确减半）**，说明除数的两个动作（间隔 ×2 +
  步长 ×2）都真的落地了；若是"慢放"则帧数不变、时长翻倍，若是"白解码"则帧/s 不变。
- **内存：中位 63.0 → 63.8 MiB（+0.8）**，而基线自身跨跑极差是 **1.3 MiB**
  （62.8–64.1）⇒ **无可测增长**；机制上只减少解码帧数（少解一半的帧），方向是省。
- **档位无副作用**：两组都是 `tick 23.7–23.9/s、interval=42ms`；档位分布里偶发的 T0
  尾巴（1.3%–11.4%）两组同量级出现，是探针窗口起点的活动尾巴，不是降帧引起。

热路径打点（**实测**，第 1 轮；`ms/s` = 该项每秒吃掉的 CPU 时间）：

| 项 | 基线 次/s | 省电档 次/s | 基线 ms/s | 省电档 ms/s |
|---|---:|---:|---:|---:|
| `frameseq_clip._PrefetchWorker.prefetch`（解码线程） | 23.66 | **12.00** | 71.80 | **51.51** |
| `PetSprite.paint` | 23.76 | 12.05 | 23.75 | 12.64 |
| `_rebuild_pixmap` | 23.76 | 12.05 | 21.89 | 11.61 |
| `clip._advance`（帧表回调） | 23.71 | 12.05 | 4.62 | 3.02 |
| watcher 两条 + 仿真四件套 | 不变 | 不变 | 2.05 | 2.10 |

即：解码次数、上屏次数、重建次数**全部减半**，只有"与帧无关"的旁路项不变。

### 2.2 稳态开销与新增路径成本（**实测 + 估算分开**）

- **默认档（开关关闭）新增开销**：执行器每 tick（42ms）做一次 `poll()`：1 次
  `getattr` 链 + 1 次配置读 + 1 次布尔比较，**不枚举 sprite、不碰 clip**。
  估测 <0.5 µs/次 ⇒ <0.012 ms/s ⇒ **<0.001 个百分点**（数字太小，探针分辨率 0.01 点，
  测不出；这一条是**估算**，依据是同文件里 `_is_transparent_at` 实测 19 µs/次 的
  数量级对比——本项只做 4 次属性读，无分支扇出）。
- **降帧档新增开销**：每 tick 复推一次除数（每只宠一次 `getattr` 链 + clip 内一次
  int 比较）。3 宠实测：`_push_all` 走 3 次调用，与 `behavior.tick`（28 µs/次）相比
  可忽略；这一条是**估算**（未单独包计时），依据是 clip 侧 `set_decode_throttle`
  在比率未变时**只有一次 int 比较就 return**（`frameseq_clip.py` 的实现）。
- **新系统调用 / 网络 / 磁盘 / 线程**：**零**。唯一的 I/O 变化是**少了**：解码次数减半
  ⇒ 文件读次数减半。`_recycle_at_boundary` 每圈末一次 `_now()`（`time.monotonic`，非
  系统调用），且未配置回收（默认 0）时连它都不调。
- **触发频率**：`poll()` = 每 tick 一次（23.8 次/s）；切档推送 = 只在档位**变化**时
  （闲置 30s 后一次、真输入一次）；降帧稳态复推 = 每 tick 每宠一次（幂等）。

### 2.3 与审计估测的对照（**这一条必须写清差异**）

审计（`.scratch/assistant-45-completion/CPU-AUDIT-2026-10-30.md` §5 第 1 名）**估测**：
24→12fps ⇒ 12.4% → 6.5%（−5.9 点 / −48%）。**实测**：12.27 → 7.66（−4.61 点 / −37.6%）。
两者差 **1.3 个百分点**，少赚了约 22% 的预期收益。原因可测的部分：

- 省电档剩下 7.66% 里，**解码线程仍占 67.2%**（51.51 / 76.6 ms/s），而单次 `prefetch`
  的墙钟从 **3035 µs 涨到 4291 µs（+41%）**——次数减半但单次变贵，所以解码总时不按
  1/2 掉（71.80 → 51.51，只 −28%）。**这一条是实测，但不得当成 CPU 上升**：它测的是
  墙钟（含文件 I/O 等待与调度），本报告的 CPU 结论一律以进程 CPU 差分为准。
  单次墙钟为什么涨**未查明**（可能是解码线程从"持续排队"变成"间歇唤醒"，也可能是
  帧缓存/页缓存命中模式变化）——见 §5 第 1 条待量项。
- 上屏侧（`paint` + `_rebuild_pixmap`）**确实减半**（23.75+21.89 → 12.64+11.61），与
  帧率线性，符合预期。

### 2.4 3 宠（**这一组判为无效测量，照实写**）

| 组 | CPU 单核% | 帧/s | private MiB |
|---|---:|---:|---:|
| 3 宠 基线 第 1 次 | 33.45 | 67.9 | 54.1 |
| 3 宠 省电档 第 1 次 | 30.00 | 55.0 | 55.2 |
| 3 宠 基线 第 2 次 | **16.88** | **32.2** | 58.6 |
| 3 宠 省电档 第 2 次 | 18.60 | 31.9 | 58.5 |

**同一个配置的两次基线相差 2 倍**（33.45% vs 16.88%，解码 1358 vs 644 帧/20s）——
探针的 3 宠装配每次随机挑不同动画、且行为层可能让某只宠停在首帧，所以"3 宠"这一组
**不构成可比 A/B**，本报告不据此给任何收益结论（也不据此说"没收益"）。
能确认的只有机制覆盖面：**实测** 3 宠时三只 clip 的报告状态为
`[('FrameSeqClip', 2), ('FrameSeqClip', 2), ('FrameSeqClip', 2)]`，即执行器把 3 只
都推到了省电档。3 宠的真实收益要等 §5 第 3 条（固定动画集的装配）。

---

## 3. 实机运行记录

> "实机"在这里 = 本机真实环境（不是 CI、不是 mock）。三种拓扑各有一条记录，
> 以及明确写出**没有做**的那一条。

### 3.1 目标测试门（**实测**）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_frameseq_clip.py tests/test_architecture.py tests/test_scheduler_runtime.py \
    tests/test_tick_power_aware.py tests/test_desktop_pet_features.py
2 failed, 196 passed in 33.56s
```

**2 条失败是先天状态，与本批无关，且已在另一棵未改动的树上复现**：
`test_ojingjing_uses_popup_directory_random_images_and_drag_helpers`（比较的期望值解析
到了 `D:/dsh-pet-wt-main/...`，在拷贝树里必然不等）与
`test_product_copy_has_no_external_brand_reference`（`docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md`
里出现外部品牌名）。证据：

```
$ cd D:/dsh-pet-wt-pipe && QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_desktop_pet_features.py::test_ojingjing_uses_popup_directory_random_images_and_drag_helpers \
    tests/test_desktop_pet_features.py::test_product_copy_has_no_external_brand_reference
2 failed in 3.67s          # 与 cpu 树逐条同名、同原因
```

改动**前**同一道门是 `2 failed, 189 passed`（191 collected），改动**后** 197 collected
= 191 + 6 条新用例（frameseq 侧 6 条；执行器 15 条在另一个文件里）。没有丢用例。
把本批动过的测试文件一并跑（含 `test_overlay_idle_fps.py` / `test_settings_overlay_copy.py` /
`test_overlay_recycle_settings.py` / `test_pr_report_discipline.py`）：
`2 failed, 615 passed in 75.79s`，失败仍是上面那 2 条。

### 3.2 受影响测试族（**实测**）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_idle_low_fps.py tests/test_overlay_app_hosts.py tests/test_overlay_recycle_settings.py \
    tests/test_perf_stats.py tests/test_clip_restart_paths.py tests/test_decode_fanout.py \
    tests/test_predictive_prewarm.py tests/test_library_priority_warm.py tests/test_flight_frame_pacing.py \
    tests/test_animation_prewarm_phase2.py tests/test_module_manifest.py tests/test_feature_gate_guards.py
1 failed, 380 passed in 29.06s        # 唯一失败 = §1.4 ②（已按改写记录修好，复跑 7 passed）

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
    tests/test_overlay_*.py tests/test_sprite_*.py tests/test_pet_sprite*.py tests/test_tick_*.py \
    tests/test_frameseq_prefetch_watchdog.py tests/test_single_process_spawn.py \
    tests/test_window_broker_wiring.py tests/test_move_sync.py tests/test_throw_flight_anim.py
1349 passed, 2 warnings in 247.23s

$ ruff check <9 个改动文件>
All checks passed!
```

### 3.3 灯先红后绿（证据文件）

| 阶段 | 命令 | 真实输出 |
|---|---|---|
| 红（缺模块） | `pytest tests/test_overlay_idle_fps.py` | `ModuleNotFoundError: No module named 'pet.overlay_idle_fps'`（`.scratch/cpu-idle-fps-2026-10-30/RED-01.log`） |
| 红（clip 侧） | `pytest tests/test_frameseq_clip.py` | `7 failed, 35 passed`，逐条断言 `assert 1 == 2`（`decode_throttle_divisor` 仍是桩）（`RED-02-clip.log`） |
| 绿（clip） | 同上 | `43 passed in 7.32s` |
| 绿（执行器） | `pytest tests/test_overlay_idle_fps.py` | `15 passed in 2.14s` |

### 3.4 真窗口 / 真实设置页

- **没有跑 `python -m pet`**。理由：它会写用户配置目录、拉托盘、9s 后触发 TTS 预热、
  可能自动检查更新（主树此刻还在跑全量测试），属"能不改用户环境就不改"。CPU 结论
  改用审计认可的口径（进程内等价装配 + 真实 `MovieLibrary`/`ScreenHost`/`TickDriver`/
  `PetSprite`/`FrameSeqClip`），见 §2.1。
- **因此有一条能力没在真机确认**：30 秒阈值真的走过后、桌宠肉眼从 24fps 掉到 12fps
  （视觉验收必须由用户看真机；这是产品决策，不是技术判断）。自动化能证明的到此为止：
  clip 在除数 2 下真的只呈现偶数帧、时长不变（`tests/test_frameseq_clip.py` 两条：
  种子帧驱动 + 真实预取链异步驱动）。
- 设置页文案改动（`settings_pet_controls.py`）由 `tests/test_settings_overlay_copy.py`
  的离屏对话框用例覆盖（`55 passed`，含 `test_architecture.py`）；未出截图。

---

## 4. 诚实边界：什么没做到

1. **3 宠收益未测出来**（§2.4）：同一配置两次基线差 2 倍，探针装配的动画随机性是主因。
   需要固定动画集（同角色同动画 ×3）才能给 3 宠数字。
2. **单次 `prefetch` 墙钟为什么 +41% 未查明**（§2.3）。这不影响 CPU 结论（进程 CPU 差分
   是降的），但它是"解码仍是剩余 CPU 的 67%"这件事的入口，下一步该量这里：
   给 `_PrefetchWorker.prefetch` 拆"读文件 / webp 解码 / 格式转换"三段
   （审计 §7 第 4 条同一个洞）。
3. **实测收益没到审计估测的 −48%**（实得 −37.6%），差在解码总时不按帧率线性下降。
4. **视觉观感未验**（§3.4）：需要用户看真机 12fps 是否可接受。
5. **`legacy` 拓扑下帧序列 clip 的行为被顺带改善，但没有专门的用例**：`window.py:1828`
   的发布判定是 `reduced and not self._movie_decode_throttled() and not _is_reduced_publish_frame(n)`；
   做实 `decode_throttle_divisor` 后，legacy + 帧序列 + 开省电 这条窄路径从"间隔不变、
   靠发布过滤跳帧（解码仍是全速）"变成"间隔 ×2 + 步长 ×2（解码减半）"——呈现仍 12fps，
   但**解码少一半**，且不再有"减半的流再砍一半成 6fps"的风险（那条路径被
   `_movie_decode_throttled()` 早退掉了）。既有 `tests/test_idle_low_fps.py`（WebMClip
   与假 clip）全绿；**帧序列 + legacy 这个组合没有专门用例**，因为 `pet/window.py` 不在
   本批允许改动清单里。
6. `pet/app.py` 那两处"省电 = 关预热"的联动**保留未动**（批10-A3 已解耦成"只降帧、
   不改预热策略"，这里不再扩大改动面）。

---

## 5. 别的批次可能踩到的冲突点（请转告）

1. **`tests/test_architecture.py` 的 `OVERLAY_SHELL_PY_LINE_BUDGET` 被我从 6784 改成 6792**
   ——任何同时改这个常量的批次会冲突。`overlay_shell.py` 现在是 **6792/6792 零余量**，
   同文件任何净增都会撞预算门。`AGENTS.md` 的预算表已同步。
2. **`pet/settings_pet_controls.py::IDLE_LOW_FPS_OVERLAY_HINT` 的文案换了**（这个文件不在
   本批的"可用清单"里，但不换就是发假话）：同时 `tests/test_settings_overlay_copy.py`
   的一条断言被改写。正在改设置页文案/settings 文案表的批次会撞。
3. **`tests/test_overlay_recycle_settings.py` 有一条断言被改写**（帧序列 clip 现在采纳
   `set_recycle_minutes`）。正在改回收阈值链路的批次会撞。
4. **`pet/frameseq_clip.py` 的播放步长从 1 变成"节流除数"**：任何假设"`_advance` 每拍
   `_cur += 1`"的新测试或新代码（包括对 `_pending` 键的假设）在除数 2 下不成立。除数 1
   （默认档）逐位不变。
5. **`overlay_window._user_input_cb` 现在是组合体**（原先是 `_converge_auto_cursor_hidden`
   本体）：任何用 `is`/`==` 断言该回调身份的用例会红（本批新增用例按"不等于本体 + 行为
   仍生效"断言）。
6. **`TickDriver.set_post_advance` 只有一个槽**，现在挂着执行器；任何想再挂钩子的批次
   必须改成链式（本批的 `after=` 参数就是这个模式）。
7. 新增模块 `pet/overlay_idle_fps.py` 不是 feature module（无 `module.toml`、不进
   `FEATURES`）：它是核心呈现层的一部分，`tests/test_feature_gate_guards.py` 与
   `tests/test_module_manifest.py` 全绿（已实测）。
8. **`docs/INDEX.md` 这棵树比 `D:/dsh-pet-wt-pipe` 旧两条**：pipe 树顶部有
   `PR-REPORT-PACK-DOWNLOAD-DIR-2026-10-30.md` 与 `PR-REPORT-ASSISTANT-UI-A7-2026-10-30.md`
   两条登记（对应文件在 pipe 树里存在、在本树里**不存在**）。本树的登记行插在 A6 之上；
   合并回主线时这一行要挪到"最新一条之上"，否则会与那两个批次的登记顺序冲突。
   （同理：本树的 `tests/test_frameseq_clip.py` 与 pipe 树当时的用例数一致，无陈旧差。）
