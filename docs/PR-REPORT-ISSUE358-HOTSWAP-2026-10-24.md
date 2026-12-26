# issue #358：角色热切换崩溃（shiboken6 / 0xc0000005）——根因与修复

> **基线**：`ebc58cff284498a72f9473c92b3a4bde400214ff`（merge: fix/45-fix4-write 进 main，4.5.0）
> **分支**：`fix/45-issue358-hotswap`（worktree `D:/dsh-pet-wt-358`）　**日期**：2026-10-24
> **范围**：3 个代码文件（实现 2 / 测试 1）+ 2 个文档
> **关联**：[issue #358](https://github.com/MerZlin/dsh-pet-indesktop/issues/358)、
> [同角色媒体共享](PR-REPORT-SHARED-MEDIA-LIBRARY-2026-09-29.md)、
> [帧序列 alpha/供给](PR-REPORT-FRAMESEQ-ALPHA-FLOOR-2026-10-16.md)

## 零、证据分级（先说清哪些是我证的、哪些只是推断）

| 等级 | 内容 |
|---|---|
| **已实测（本机可复现）** | 换角色后 sprite 仍持旧库 clip；旧库销毁后该 clip 的 C++ 侧已不存在，下一次 `bind_clip` 的 `stop()` 打在已销毁的 `QTimer` 上。修复前 6 轮热切换共 **25 次**、10 轮 × 6 s 长跑 **119 次** `RuntimeError: Internal C++ object (QTimer) already deleted`，同一命令修复后均为 **0 次**；新增 4 例回归修复前 4/4 红、修复后 4/4 绿（消融命令见 §六）。 |
| **代码确认（读码成立，未单跑）** | clip 是素材库的 C++ 子对象（`pet/library.py:1767/1777/1779` 三处 `parent=self`）→ 库对象销毁连带销毁子 clip；`pet_sprite.bind_clip` 换绑时先 `stop()` 旧 clip（`pet/pet_sprite.py:862`）；overlay 的两条换角色收口都在换库后才 `shutdown` 旧库（`pet/overlay_shell.py:6848` / `6970`）。 |
| **推断（未证）** | 报告者的 `shiboken6.abi3.dll / 0xc0000005` = 同一条悬空指针在**另一种调用点/PySide 状态**下的表现（本机走的是 PySide 拦截后的 `RuntimeError` 分支）。**两版 fault offset 完全相同这一事实支持"同一条老代码路径"，但我没有拿到报告者的原生栈，因此不能宣称崩溃指令逐字相同。** |
| **未验证** | 报告者的两套 106 段**外部**角色包（`characters/shenshen-full/`）、真可见窗口 + 真实 DPI、1–6 秒窗口在他机器上的确切触发点、onedir 打包产物、Windows 10（本机 Windows 11）。 |

## 一、核心特性

**问题**：右键菜单在两个 106 段素材的角色之间热切换，1–6 秒后进程直接消失（无 traceback，Event ID 1000 记 `shiboken6.abi3.dll / 0xc0000005`，v4.3.4 与 v4.4.0 fault offset 相同）。冷启动同一套素材正常。

**根因（已复现）**：换角色 = 换素材库。`OverlayShell.switch_character` 换完 `sprite.library` 后把旧库 `shutdown()` 并丢弃，旧库对象随即被回收；而 clip 是库的 **C++ 子对象**（`MovieLibrary.movie` 建对象时 `parent=self`），库一销毁，旧 clip 的 C++ 侧全没了。**但 sprite 的 `_clip` 还攥着它**——服务层的 `behavior.forget(sprite)` 只清了状态表，没有摘 clip。下一拍行为链重新绑定动画时，`bind_clip` 的第一件事是 `旧clip.stop()` → `QTimer.stop()`，打到已销毁的 C++ 对象上。PySide 能识别的那种情况抛 `RuntimeError`（本机复现到的形态，被 Qt 槽吞掉只留 traceback）；**推断**同一类悬空指针换到 PySide 不做有效性检查的调用点会表现为原生访问违例，与报告者的“无 traceback 直接消失”同族——但本机没有拿到报告者的原生栈，不宣称是同一调用点或同一指令。

| # | 能力 | 说明 |
|---|---|---|
| 1 | `PetSprite.release_clip()` | 新的生命周期 seam：断开 frameChanged/finished → `stop()` → 清 `_clip`/`_clip_name`。**不**清 `_pixmap`/`_hit_image`/三个回调（老帧照旧兜底上屏、拖拽点击照旧可用） |
| 2 | 两条换角色收口都先摘 clip 再收旧库 | 主宠 `switch_character`、子宠 `_switch_child_character` 在 `sprite.library = new_lib` 之前调 `_release_sprite_clip(sprite)` |
| 3 | `close()` 语义逐位不变 | 改为 `release_clip()` + 原有 8 行清理，`remove_sprite(release_clip=True)` 路径行为不变（`tests/test_pet_sprite*.py` 全绿） |

**红线 / 不变量**：

- 任何时刻，sprite 手上的 clip 必须属于它当前 `library`；换库返回时 `sprite._clip is None`。
- `release_clip()` 只摘 clip，**不得**清 `_dirty_cb`/`_kinetic_cb`/`_clip_finished_cb`——那是 `close()`（整只退役）的语义，混用会让活着的 sprite 静默失去重绘/动能/圈末回调。
- 换角色不新增等待、不新增线程、不 sleep；失败回退语义不变（建库失败仍保留旧角色、旧库不动）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `pet/pet_sprite.py` | +25 / −6 | 新增 `release_clip()`（clip 绑定的最小摘除面）；`close()` 改为复用它，行为逐位不变。docstring 写清"clip 是库的 C++ 子对象、悬空即 AV"这条因果，防后来者再把这步删掉 |
| `pet/overlay_shell.py` | +27 / −0 | 新增 `_release_sprite_clip(sprite)`（`getattr` 口径同 `_shutdown_library`，替身 sprite 无该方法时 no-op）；`switch_character`（主宠，`pet/overlay_shell.py:6827`）与 `_switch_child_character`（子宠，`pet/overlay_shell.py:6956`）在**换库之前**调用它 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_character_switch_clip_ownership.py` | +152 / −0（新文件） | 4 例：① 主宠换角色后 `_clip is None`；② 主宠旧库确定性销毁（`shiboken6.delete`）后重新绑定不得触碰死对象；③ 子宠换角色同一契约；④ **webm 后端**（无帧序列素材的角色包形态，即报告者的外部角色目录）同一契约 |

### 未改动（故意）

- `pet/app.py`（legacy 单窗拓扑 `PetInstance.switch_character`）：那条路径把整只旧窗口 `deleteLater`，窗口连同 `lib` 一起消失，没有"旧 clip 被继续使用"的消费者；但它**确实**不调 `lib.shutdown()`（既有行为，`pet/library.py:318-321` 有注释），旧库的收尾只在 GC 时发生。不属于本 issue 的崩溃面，按"精确改动"不动它——见 §七 残留风险。
- `pet/library.py` / `pet/frameseq_clip.py`：钉表（`_LIVE_CLIPS`/`_LIVE_WORKERS`）与退役协议本次未改。它们只负责"不制造 UAF"，**不负责**"消费者不许再用死对象"——后者是本 PR 修的那一层。
- `pet/webm_clip.py`、`pet/window.py`：无证据指向，未动。

## 三、实现要点

1. **为什么修在"摘 clip"这一层，而不是 `try/except` 包住 `stop()`**：`stop()` 打在死对象上是症状，所有权错位才是原因。sprite 换库之后**本来就不该**再持有旧库的 clip——库换了，clip 的宿主就没了。把它包进 `except RuntimeError: pass` 只会让"这只宠这一拍动画没换"从可见错误变成静默错误，而且下一个消费者（行为层的 `clip.finished` 探测、`_rebuild_pixmap` 的 `currentFrameNumber`）还会撞上同一个死对象。
2. **为什么不直接调 `sprite.close()`**：`close()` 会同时清掉 `_pixmap`/`_hit_image` 与三个回调（`_dirty_cb`/`_kinetic_cb`/`_clip_finished_cb`），那是"整只 sprite 退役"的语义。换角色时这只宠还活着，清掉回调会让它静默失去重绘与圈末续播。所以新开一个只摘 clip 的窄 seam，并让 `close()` 复用它（一份实现，两处语义）。
3. **为什么视觉不闪**：`release_clip()` 故意保留 `_pixmap`/`_hit_image`——`paint` 在 `_clip is None` 时走 `_rebuild_pixmap` 的早退分支，继续画最后一帧；下一次 `bind_clip` 时 `_frame_sig = None` 强制重建，新帧到货即覆盖。这与 `bind_clip` 既有的"换绑不清 `_pixmap`"约定同一条。
4. **时序**：摘 clip 放在"已经决定真的换库"之后（建库成功 + 持久化成功之后），失败分支（建库失败、写配置失败）完全不动旧库与旧 clip——失败回退到旧角色的既有语义不变。
5. **子宠路径**：`_switch_child_character` 的 `slot == 0` 与 `slot != 0` 两支共用同一处摘除，主宠/子宠口径一致。

## 四、性能分析

**方法（可复现）**：

```
# 新增路径的绝对成本（真 FrameSeqClip + 真 PetSprite，n=200，3 轮）
python .scratch/issue358/bench_release_clip.py
# 端到端换角色耗时（真 106 段素材 ×2、真 OverlayShell/PetSprite）
python .scratch/issue358/repro_hotswap_frameseq.py --rounds 6 --dwell 2.5
```

环境：Windows 11 x64 / Python 3.13.7 / PySide6 6.11.2 / `QT_QPA_PLATFORM=offscreen`；素材 = 仓库内置 `assets/characters/shenshen/videos`（106 段 webm）复制两份 + 各 106 段合成帧序列世代目录。

| 指标 | 实测 | 归属 |
|---|---|---|
| `PetSprite.release_clip()` | 中位 **11.0 µs** / p95 14.2 µs / max 60.1 µs（n=200，3 轮一致：11.0/11.1/11.0 µs） | **新增**（每次换角色 1 次） |
| 对照：同 clip 的 `clip.stop()` | 中位 3.6 µs / p95 4.6 µs | 既有（release_clip 里也含这一句） |
| `shell.switch_character` 端到端 | 修复前 188/232/208/207/203/205 ms；修复后 214/212/221/199/196 ms（n=6/组，含建库 + 首跑供给取消） | 既有路径，**在噪声内不变** |

**结论**：

1. **稳态开销**：零。`release_clip()` 只在换角色时调用一次，tick/paint/预热路径一行未改。
2. **新增路径成本**：**11.0 µs/次**，占一次端到端换角色（≈200 ms）的 **0.0055%**；其中 3.6 µs 是原本就有的 `stop()`，净增 ≈7.4 µs（两次 `Signal.disconnect` + 两个属性写入）。
3. **新增系统调用/网络/磁盘/线程**：**0**（只有 Python 属性写与既有的 Qt 信号断开；不创建 QObject、不建线程、不碰磁盘）。
4. **内存与缓存**：不变（摘除只把两个字段置 `None`，`_pixmap`/`_hit_image` 故意保留）。

## 五、实机运行记录

**能力边界先声明**：本机**没有**可用的两个 106 段"外部角色包"，也**没有**在用户桌面起可见窗口（用户正在跑另一份 4.4.0 实例，PID 7436，按纪律不杀、不抢）。因此下面全部是 **offscreen 下的真实 `QApplication` + 真实 106 段素材 + 真实 `OverlayShell`/`PetSprite`/`MovieLibrary`/`FrameSeqClip`**，不是 mock，也不是 CI。

1. **根因现场复现（修复前，原始输出）**——真 106 段素材热切换：3 轮 9 次、6 轮 25 次、10 轮 × 6 s 119 次，全部同一条栈：

```
File "pet\tick_driver.py", line 596, in on_tick
  ...
File "pet\sprite_behavior.py", line 1312, in _bind_with_gen
  ok = sprite.bind_clip(name)
File "pet\pet_sprite.py", line 862, in bind_clip
  stop()
File "pet\frameseq_clip.py", line 538, in stop
  self._timer.stop()
RuntimeError: libshiboken: Internal C++ object (PySide6.QtCore.QTimer) already deleted.
```

日志：`.scratch/issue358/run3.out`（3 轮）、`.scratch/issue358/run5_prefix.out`（6 轮，25 次）。

2. **同一场景修复后**：`.scratch/issue358/run4_postfix.out`（6 轮，`Traceback` 0 次）、`.scratch/issue358/run6_postfix_long.out`（10 轮 × 6 s 干等窗口，覆盖 2 s 低优先级预热与 5 s 首跑帧序列供给，`Traceback` 0 次）。**同参数的修复前长跑** `.scratch/issue358/run7_prefix_long.out`：`Traceback` **119** 次（对比 0）。**切换不再报错，宠物在每轮里照常换素材继续动**（日志里 tick 档位仍在 T0/T1/T2 之间切换，说明行为链正常推进）。

3. **边界与失败路径**：建库失败/写配置失败的早退分支未改动（`_release_sprite_clip` 在它们之后），因此"切角色失败保留旧角色"的行为逐位不变；`_teardown`/`clear_spawned_pets`/`remove_sprite(release_clip=True)` 路径由既有 `tests/test_overlay_*.py`、`tests/test_sprite_*.py` 覆盖，本轮全绿（§六）。

4. **无法自动验证的能力 + 为什么**：
   - **真可见窗口 / 真实 DPI**：本机另一实例在跑，起可见实例会抢托盘、抢 overlay 单实例闸门；offscreen 不产生真实合成路径，也就不会触发 DWM/DPI 相关的原生崩溃。→ 留给用户实机。
   - **报告者的 1–6 秒窗口**：本机 offscreen 下旧库被回收的时机落在换角色后 **0.2–0.4 s**（`weakref.finalize` 探针：`.scratch/issue358/probe4.out`，6/6 轮均为主线程析构），比他的 1–6 s 早，说明"旧库何时消失"取决于 GC 与数据量，与他的时间窗不矛盾但也无法在本机复刻他的精确时长。
   - **onedir 打包产物**：本机无该构建产物，且按纪律不构建/不部署。

## 六、测试与验证

| 门 | 命令（cwd = `D:/dsh-pet-wt-358`） | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | **All checks passed!** |
| 语法 | `python -m py_compile pet/pet_sprite.py pet/overlay_shell.py pet/library.py pet/app.py tests/test_character_switch_clip_ownership.py` | 通过 |
| 新回归（修复后） | `QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_character_switch_clip_ownership.py` | **4 passed**（连跑 5 遍均 4 passed，3.0–3.2 s） |
| **消融（临时回退两处实现改动）** | 同上 | **4 failed**；其中"旧库销毁后换绑"一例的失败原因正是 `RuntimeError: libshiboken: Internal C++ object (PySide6.QtCore.QTimer) already deleted`（`pet/frameseq_clip.py:538` ← `pet/pet_sprite.py:862`） |
| 端到端消融（真 106 段素材，6 轮） | `python .scratch/issue358/repro_hotswap_frameseq.py --rounds 6 --dwell 2.5` | 修复前 **25 次**悬空访问 → 修复后 **0 次** |
| 端到端消融（真 106 段素材，10 轮 × 6 s） | `python .scratch/issue358/repro_hotswap_frameseq.py --rounds 10 --dwell 6` | 修复前 **119 次**悬空访问 → 修复后 **0 次** |
| 相关族（sprites/overlay/library） | `pytest -q tests/test_pet_sprite.py tests/test_pet_sprite_hardening.py tests/test_pet_sprite_geometry_memo.py tests/test_overlay_shell.py tests/test_overlay_shell_event_filter.py tests/test_library_shared_media.py tests/test_character_switch_clip_ownership.py` | **131 passed** |
| 相关族（行为/帧序列/预热） | `pytest -q tests/test_sprite_behavior.py tests/test_frameseq_clip.py tests/test_frameseq_prefetch_watchdog.py tests/test_library_priority_warm.py tests/test_library_warm_priority.py tests/test_library_idle_frame_trim.py tests/test_library_sourceless.py tests/test_sprite_acts_tail.py tests/test_sprite_animation_gap.py` | **155 passed** |
| 相关族（overlay 其余 + 菜单/气泡/多宠） | `pytest -q tests/test_overlay_per_slot_settings.py tests/test_overlay_app_hosts.py tests/test_overlay_bubble_wiring.py tests/test_overlay_profile_reset.py tests/test_overlay_sprite_settings.py tests/test_sprite_menu_facade.py tests/test_sprite_menu_parity.py tests/test_sprite_bubble.py tests/test_single_process_spawn.py` | **175 passed** |
| 相关族（生命周期/迁移/帧路径） | `pytest -q tests/test_overlay_lifecycle_gaps.py tests/test_overlay_spawn.py tests/test_overlay_hardening.py tests/test_overlay_window.py tests/test_overlay_dead_switches.py tests/test_frame_path_waste.py tests/test_flight_frame_pacing.py tests/test_golden_spin_retarget.py tests/test_menu_tree_release.py tests/test_overlay_screen_migration.py` | **110 passed** |
| 架构红线 + 预热/缩略图 | `pytest -q tests/test_architecture.py tests/test_animation_prewarm_phase2.py tests/test_animation_menu_close_and_group.py tests/test_animation_thumbnail_cache.py tests/test_animation_icon_worker_lifecycle.py tests/test_move_sync.py` | **94 passed** |
| 全量 | **按指令未跑**（机器留给主线全量套件） | — |

新用例是**事件同步**的：不含 fixed sleep，不赌 GC 时机（"旧库销毁"用 `shiboken6.delete` 确定性复现，生产里那一步由 GC 做）。

## 七、已知限制与后续

1. **报告者的原生栈没有拿到**：本机复现到的是 PySide 拦截后的 `RuntimeError` 形态（同一条悬空指针），不是 `0xc0000005`。若用户实机仍崩，需要 Windows 事件日志的 `Faulting module` + 崩溃前 30 行桌宠日志 + `%LOCALAPPDATA%` 下的 dump（若开过 WER LocalDumps），才能确认是否同一处。**在拿到之前不要关 issue。**
2. **legacy 单窗拓扑（捕获模式）未修**：`PetInstance.switch_character`（`pet/app.py:735`）不调旧库 `shutdown()`，旧库的收尾只在 GC 时发生（`pet/library.py:318-321` 已注明是该路径的常态）。本次未发现该路径有"继续使用旧 clip"的消费者（整只旧窗口一起退役），但它与 overlay 路径的收尾口径不一致，建议单独立项。
3. **钉表（`_LIVE_CLIPS`/`_LIVE_WORKERS`）仍在"钉住已销毁包装对象"**：本 PR 只是让**消费者**不再碰死对象；钉表本身的设计（防在途交付命中死包装）没动。另有一条既有债：`tests/test_shared_prefetch_thread_shutdown_and_recreate` 约 1/50 原生崩溃（2026-09-27 记录在 `PR-REPORT-WINDOWS-PARITY-JANK-2026-09-27.md` §十二.3），与共享预取线程退役同族，本轮未碰。
4. **1–6 s 窗口未在真机复刻**：本机旧库回收发生在换角色后 0.2–0.4 s（数据量/GC 时机差异），只能证明"悬空窗口存在且被用到"，不能证明"在他机器上正好 1–6 s"。
5. **未做**：不改素材加载、不重写播放架构、不引入"等事件循环排空再销毁"的异步收尾（报告者建议的那个方案会引入新的时序面，且治不了"消费者不许用死对象"这条）。

## 八、风险与回滚

- **影响面**：overlay 换角色两条收口（主宠/子宠）+ `PetSprite` 新增一个 seam + `close()` 内部复用。渲染、tick、物理、预热、聊天面同步逻辑未改。
- **配置**：无新增键、无迁移、无落盘格式变化。
- **行为差异（有意）**：换角色后到下一次行为绑定之间（最多一个 tick，静默档 250 ms），桌宠画面停在旧角色的**最后一帧**而不是继续播旧角色的动画。这是修复的必然结果——旧库已经不属于这只宠了。画面不闪、不消失（`_pixmap` 兜底）。
- **回滚**：`git revert` 本提交即可，无残留状态（未写任何新文件、未改持久化格式）。
