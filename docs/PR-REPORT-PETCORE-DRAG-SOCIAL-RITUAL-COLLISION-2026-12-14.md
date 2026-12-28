# PR 交付报告：拖动不中断动画、主分支手感多宠碰撞与减速推动、桌宠互聊及聚众神秘仪式（2026-12-14）

> **分支**：`feat/petcore-vpet-architecture`
> **关联日志**：`docs/PETCORE-LOG.md` `L211` / `docs/PETCORE-LOG-INDEX.md` `L211`
> **设置变更门禁**：`docs/SETTINGS-CHANGE-GATES.md`（2026-12-14 条目）

## 摘要

本批改动在 `petcore` 架构下完成四项多宠与交互能力升级，全部遵循零 Qt 引擎分层与设置/菜单单一真值纪律：

1. **拖动时不中断当前动画（`drag_keep_animation`）**：按宠独立布尔开关（默认 `False`），开启后普通左键拖动、穿透左键长按拖动及轻放松手保持当前动画片段与循环态；若开启拖动物理并实际触发甩飞（`thrown`），按确认口径仍切抛掷空中动画。
2. **主分支手感多宠碰撞与走路减速推动**：将主分支扫掠圆链 TOI 与 4 轮最深重叠优先多体解算移植至 `petcore/engine/collision.py`（纯标准库、零 Qt），加入 `O(N)` 扫掠包围盒预计算使 `N=99` 全员移动扫掠压至 **0.989 ms/拍**；支持拖拽宠无限质量快甩拍飞与慢拖推开钳屏；走路/键盘移动统一经 `resolve_walk_step` 增量推动挡路桌宠，双方同步按 `walk_push_speed_factor`（等重 **0.50×**，钳制 `[0.25, 0.65]`）减速，最多支持 6 宠链式推动与 0.45 s 连续受阻自然收口，根治穿模与卡死。
3. **桌宠靠近自动互聊（`pet_social_enabled`）与语义选动画**：全局开关（默认 `True`）；随包内置 **175 组** 预制多轮对话（`petcore/content/data/pet_social_scripts.json`，离线零成本即用），并可在「多只桌宠 → 互动与神秘仪式」通过已配置 API 一键批量生成扩充至 `<data_root>/pet-social-scripts.json`；互聊按素材语义自动匹配吃东西（`shenshen` 21 个吃动画，自动排除 `是啊，吃什么`）、捂嘴笑（`点击回应-挠痒咯咯笑`）、挥手、碎碎念等动画并严格尊重 `anim_blocked`。
4. **聚众举行神秘仪式（`mysterious_ritual`）**：右键「桌宠控制 → 神秘仪式」子菜单与设置「多只桌宠 → 互动与神秘仪式」提供「随机神秘仪式 / 全员干饭祭典（吃东西） / 全员敲桌召唤（锤桌面） / 结束仪式」；全员按极角无交叉围成圆圈面向圆心，集体轮换播放多样化吃东西动画或敲桌/拍地动画并冒出交错气泡，约 15 秒后自然散场，可随时中途结束或单宠拖拽脱离。

---

## 1. 修改文件说明

### 1.1 修改文件（`git diff --numstat`）

| 文件 | 增/删行 | 改了什么 + 为什么 |
|---|---:|---|
| `petcore/config.py` | `+5 / -0` | `DEFAULTS` 新增 `drag_keep_animation: False` 与 `pet_social_enabled: True`，并将 `pet_social_enabled` 纳入 `GLOBAL_CONFIG_KEYS`；确保两项设置具备跨重启持久化默认值与正确作用域。 |
| `petcore/settings_schema.py` | `+3 / -1` | 注册 `drag_keep_animation`（`interaction / drag`）与 `pet_social_enabled`（`pets / social`）的公开 schema、搜索词与类型约束，保证 `petcore settings` CLI 与设置覆盖率门禁一致。 |
| `petcore/engine/collision.py` | `+512 / -0` | 零 Qt 移植主分支 `swept_circle_chain_collision`（TOI 二次方程）、`PairImpulse`、`solve_multi_body`（4 轮最深重叠优先迭代分离 + 合并写回 + `O(N)` 预计算当前/扫掠包围盒与位移标记）与 `walk_push_speed_factor`（`[0.25, 0.65]`，等重 `0.50×`）；保留原有 `collide()` 等向后兼容 API。 |
| `petcore/ui/motion.py` | `+63 / -12` | 新增 `sync_position()`（碰撞位置写回同步抛掷内部坐标，避免次帧回弹）、`apply_impulse()`（叠加外部冲量并软限速进入/维持 `thrown`）与 8 ms 抛掷物理子步，消除高速飞行单步穿模。 |
| `petcore/ui/pet_manager.py` | `+494 / -46` | 碰撞计时器升级为 16 ms `PreciseTimer` + 空闲运动签名豁免；新增 `_sample_drag_velocities`（拖拽宠无限质量 + 位置差分速度，封顶 `DRAG_VELOCITY_CAP`）、多体扫掠解算、亚像素残差累加器、浅擦防抖、探头宠高速被撞保留首轮冲量后恢复；新增 `resolve_walk_step`（最多 6 宠链式减速推动）；挂载 `self.social = PetSocialCoordinator(self)` 并把 `pet_social_enabled` 纳入 `SHARED_KEYS`。 |
| `petcore/ui/pet_window.py` | `+333 / -52` | 实现 `drag_keep_animation`（普通/穿透拖与轻放保留当前动画与 `_loop_active`，甩飞仍切抛掷）；改走位与键盘驱动为增量 `_step_walk_delta`（对接 `resolve_walk_step`）、0.45 s 连续受阻自主漫游收口、非瞬移 `_finish_move`，兼容无 `last_x` 外部墙钟计划；新增 `set_behavior_hold`、2D `walk_to`、`start_mysterious_ritual`/`stop_mysterious_ritual`/`ritual_active` 与拖拽/隐藏/工作锁互聊打断钩子。 |
| `petcore/engine/menu_catalog.py` | `+1 / -0` | 在无头静态真值 `CORE_MENU_ITEMS` 注册 `mysterious_ritual`（`order=75, has_submenu=True`），与运行时 `menu_actions.core_items()` 保持 1:1 对齐。 |
| `petcore/ui/menu_actions.py` | `+25 / -0` | 新增 `mysterious_ritual` 子菜单构建逻辑（随机神秘仪式 / 全员干饭祭典 / 全员敲桌召唤，仪式进行中动态追加「结束神秘仪式」）。 |
| `petcore/menu_templates/petcore-default-v1.json` | `+1 / -0` | 在「桌宠控制」分组 `clear_spawned_pets` 后插入 `mysterious_ritual` 节点。 |
| `petcore/ui/menu_layout.py` | `+1 / -0` | 同步更新 `BUILTIN_DEFAULT_LAYOUT` 保持与 `petcore-default-v1.json` 字节级一致。 |
| `petcore/ui/settings/coverage.py` | `+1 / -0` | 建立右键 `mysterious_ritual` 到设置页 `("pets", "聚众神秘仪式")` 的覆盖率映射，防止菜单孤儿项。 |
| `petcore/ui/settings/page_interaction.py` | `+9 / -0` | 在「拖拽与弹弓」分页新增「拖动时不中断当前动画」复选框行，接入 `save()`/`reset()`/`dirty()` 闭环。 |
| `petcore/ui/settings/page_pets.py` | `+166 / -2` | 新增「互动与神秘仪式」卡片（互聊总开关、2×2 仪式按钮适配 720×500 窄窗、AI 批量生成扩充/取消/恢复内置词库与词库统计，线程托管在模块级 `_ACTIVE_SOCIAL_JOBS` 防关窗崩溃）；同步修复既有 `PetsPage.dirty()` 用实时配置自比导致未标脏的 bug。 |
| `tests/test_petcore_menu_layout.py` | `+36 / -0` | 同步默认布局节点断言并覆盖 `mysterious_ritual` 节点。 |
| `petcore/AGENTS.md` | `+26 / -10` | 更新多宠碰撞红线（扫掠 TOI、拖拽无限质量、走路减速推动与 `O(N)` 扫掠盒粗筛）并补齐 `drag_keep_animation`、`PetSocialCoordinator` 与 `mysterious_ritual` 约束（注：工作区原有 `+1 / -2` 脏改已保留）。 |
| `docs/SETTINGS-CHANGE-GATES.md` | `+11 / -0` | 追加 2026-12-14 设置变更准入/准出记录。 |
| `docs/PETCORE-LOG.md` / `docs/PETCORE-LOG-INDEX.md` / `docs/INDEX.md` | `L211 + 索引` | 追加 `L211` 开发日志与索引行，并在 `docs/INDEX.md` 登记本交付报告（注：`docs/INDEX.md` 与 `docs/PETCORE-LOG.md` 的总 `numstat` 含分支既有未提交改动，本批仅增量追加）。 |

### 1.2 新增文件

| 文件 | 行数 | 用途 |
|---|---:|---|
| `petcore/content/data/pet_social_scripts.json` | 188 | 随包只读 175 组预制多轮桌宠互聊对话（含 `eat` / `giggle` / `greet` / `chat` 语义标签，已由现有打包脚本自动随 `petcore/content/data/` 打包）。 |
| `petcore/engine/social_anims.py` | 223 | 纯标准库零 Qt 动画语义选择器：匹配吃东西（`shenshen` 21 项，排除 `是啊，吃什么`）、捂嘴笑、挥手、碎碎念、敲桌/拍地，严格尊重 `anim_blocked` 与回退策略。 |
| `petcore/engine/pet_social.py` | 270 | 纯标准库零 Qt 社交几何引擎：同屏邻近候选筛选、面对面落位规划、极角排序无交叉围圈坐标规划。 |
| `petcore/storage/social_scripts.py` | 325 | 纯标准库零 Qt/零网络词库存储层：加载随包与 `<data_root>/pet-social-scripts.json` 自定义词库、原子写入、规范化去重、LLM 批量生成 Prompt 构造与容错 JSON 解析。 |
| `petcore/ui/pet_social.py` | 657 | `PetSocialCoordinator`：0.5 Hz `CoarseTimer`（`<2` 宠停表）驱动双宠靠近走位、面对面多轮气泡+语义动画互聊，以及全员围圈 ~15 s 神秘仪式状态机与单宠/全局打断清理。 |
| `petcore/ui/social_generator.py` | 116 | `SocialScriptGenerateJob(QThread)`：经 `ApiPort.stream_chat` 异步批量生成新对话、支持用户取消与原子落盘追加。 |
| `tests/test_petcore_drag_keep_animation.py` | 322 | `drag_keep_animation` 配置、普通/穿透拖动、轻放保留、甩飞切换与设置页交互 TDD 回归。 |
| `tests/test_petcore_collision_main_parity.py` | 334 | 扫掠防穿模、拖拽无限质量慢推/快甩、4 轮链式多体分离、`walk_push_speed_factor` 减速推动、链式推动、顶墙收口与 99 宠性能边界测试。 |
| `tests/test_petcore_social_and_ritual.py` | 488 | 175 组词库校验、语义动画选择、极角无交叉围圈、互聊/仪式完整状态机、拖拽打断、右键子菜单及 `PetsPage` AI 批量生成/取消/恢复测试。 |

---

## 2. 性能分析

### 2.1 测试环境与命令

- **本机环境**：`Windows-11-10.0.26200-SP0` | `Python 3.12.10` | `PySide6 6.12.0` | 原生 Qt 平台 `platformName=windows`（非 offscreen）
- **基准脚本**：`C:\Users\26102\.gemini\antigravity\brain\d1064ad4-de1f-4c19-8728-815371bae7b5\scratch\qa_bench_and_gui.py`
- **命令**：`.venv\Scripts\python.exe "<artifact_dir>\scratch\qa_bench_and_gui.py"`

### 2.2 实测数据

| 路径 | 样本量 | 中位数（Median） | P95 | 备注 |
|---|---:|---:|---:|---|
| 纯数学 `solve_multi_body`（`N=2`，全员移动扫掠） | 80 | **0.007 ms** | **0.009 ms** | 16 ms 帧预算占比 0.04% |
| 纯数学 `solve_multi_body`（`N=4`，全员移动扫掠） | 80 | **0.014 ms** | **0.015 ms** | 16 ms 帧预算占比 0.09% |
| 纯数学 `solve_multi_body`（`N=16`，全员移动扫掠） | 80 | **0.063 ms** | **0.068 ms** | 16 ms 帧预算占比 0.39% |
| 纯数学 `solve_multi_body`（`N=99`，全员移动扫掠） | 80 | **0.989 ms** | **1.034 ms** | 优化前 `30.551 ms / p95 32.093 ms`；经 `O(N)` 扫掠盒预计算提速 **~30×**，远低于 16 ms 帧预算 |
| 3 宠真实 `shenshen` 窗口 `_tick_collision`（空闲豁免） | 200 | **0.0555 ms** | **0.0829 ms** | 运动签名命中后直接早退，零圆链求解 |
| 3 宠真实 `shenshen` 窗口 `_tick_collision`（活跃帧） | 100 | **0.1745 ms** | **0.5040 ms** | 含身体框缓存、扫掠求解与残差写回 |
| `resolve_walk_step`（无阻挡单步） | 100 | **405.6 µs** | **1595.3 µs** | 包含真实 Win32 窗口 `QWidget.move` |
| `resolve_walk_step`（推动 1 只等重宠） | 20 | **573.2 µs** | **961.7 µs** | 20 步实测 `travel_a=40 px, travel_b=40 px`（对比正常 80 px 精确 **0.50×**） |
| `social._poll_proximity`（0.5 Hz 稳态轮询） | 200 | **0.9 µs** | **1.6 µs** | `<2` 宠或关闭开关时直接停表（0 唤醒） |

### 2.3 架构与资源开销核对

- **稳态开销**：单宠时碰撞计时器与社交 `CoarseTimer` 均停止（0 CPU）；多宠静止时 `_tick_collision` 命中运动签名早退（0.0555 ms/拍），社交轮询为 0.5 Hz `CoarseTimer`（0.9 µs/次）。
- **新增路径成本与触发频率**：走路推送仅在宠物步进时触发（~0.57 ms 含 Win32 窗口移动）；互聊/仪式状态机仅在冷却到期或用户点击触发时激活，动画复用现有 `PetWindow.play_animation`。
- **新增系统调用 / 网络 / 磁盘 / 线程**：
  - 稳态无新增线程、无新增端口、无后台网络请求。
  - 仅在首次加载词库或点击「恢复内置词库」时读写 `<data_root>/pet-social-scripts.json`（原子替换）；仅在用户主动点击「AI 批量生成扩充…」时创建 1 个一次性 `SocialScriptGenerateJob(QThread)` 调用既有 `ApiPort.stream_chat`，结束后退出销毁。
- **内存增长**：随包 `pet_social_scripts.json` 约 31 KB（175 组短文本常驻内存 <0.2 MB）；每宠新增状态仅少量标量/残差元组（<1 KB/宠）。

---

## 3. 实机运行记录

### 3.1 静态检查与自动化测试

| 检查项 | 命令 | 实测结果 |
|---|---|---|
| Ruff 静态门禁 | `.venv\Scripts\python.exe -m ruff check petcore tests/test_petcore_*.py` | **PASS**（`All checks passed!`，0 错） |
| 空白/冲突检查 | `git diff --check -- petcore tests` | **PASS**（exit 0） |
| 8 族时序/并发 3× 压测（与全量并发跑） | `test_petcore_drag_keep_animation.py` / `collision_main_parity` / `social_and_ritual` / `pet_push` / `multipet` / `island_collision` / `playback` / `move_sync` × 3 遍 | **3/3 PASS**（`106 passed` × 3：`5.82 s / 5.85 s / 5.83 s`） |
| 全量 `tests/test_petcore_*.py` 回归 | `$env:QT_QPA_PLATFORM='offscreen'; $files = (Get-ChildItem tests\test_petcore_*.py).FullName; .venv\Scripts\python.exe -m pytest -q @files` | **3529 passed, 4 skipped, 1 failed**（301.33 s）。唯一失败为既有无关项 `tests/test_petcore_net.py::test_http_error_is_raised_without_direct_retry`（`petcore/net/` 未改动，独立复跑同样因本机 Windows 代理 503 换路由重试失败，**0 回归**）。 |

### 3.2 Windows 原生 Qt（非 offscreen）实机冒烟输出

在真实 `Windows 11 + PySide6 6.12.0 + platformName=windows` 环境下加载真实 `shenshen` 角色创建 3 只窗口实测：

```text
Env: Windows-11-10.0.26200-SP0 | Python 3.12.10 | PySide6 6.12.0 | platformName=windows
  resolve_walk_step pushing-1-pet: median=573.2us p95=961.7us | travel_a=40px travel_b=40px (vs 80px normal)
  LIVE drag_keep_animation: during='吃Token' after='吃Token'
  LIVE social chat bubble: '有时候慢一点其实挺好的，风景才不会一闪而过。'
  LIVE eat ritual anims (3 pets): ['吃大闸蟹', '吃午餐', '吃Token']
  LIVE slam ritual anims (3 pets): ['用鲸鱼尾巴拍打地面', '原地敲击桌面互动', '原地敲击桌面互动']
```

### 3.3 Windows 原生字体设置页截图验收（明 / 暗 / 720×500 窄窗）

全部 6 张真实原生字体截图的可见内容滚动区横向溢出实测均为 **0**，并经独立视觉审核 **6/6 PASS**：

- `interaction`（「拖拽与弹弓」分页，含「拖动时不中断当前动画」）：
  - `light 1100×760`：`visible_content_hbar_max=0` — **PASS**
  - `dark 1100×760`：`visible_content_hbar_max=0` — **PASS**
  - `light 720×500`：`visible_content_hbar_max=0` — **PASS**（标题、两行折行说明与右侧复选框无裁切/无重叠）
- `pets`（滚动至「互动与神秘仪式」卡片，含互聊开关、2×2 仪式按钮、AI 批量扩充/恢复内置按钮与词库统计）：
  - `light 1100×760`：`visible_content_hbar_max=0` — **PASS**
  - `dark 1100×760`：`visible_content_hbar_max=0` — **PASS**
  - `light 720×500`：`visible_content_hbar_max=0` — **PASS**（2×2 仪式按钮行、词库操作行与「当前词库：内置 175 组 + 自定义 0 组」均完整可见、无挤压裁切）

### 3.4 冻结签名打包与安装包校验（`rel-2026-12-15`）

- 构建工具：`scripts/build_petcore.ps1 -Clean -Installer -OutputRoot rel-2026-12-15 -SignThumbprint 217337C099EC8624AC481BFC9F3E1664D0A442E1`（隔离输出根，`.gitignore` 已忽略 `rel-*/`）。
- 产物核验：
  - `rel-2026-12-15/dsh-pet-core/dsh-pet-core.exe`：`16,743,472` 字节 | SHA-256 `296E9E56AEE5DC16065FE51EFC5873A08C153AE4E76A6667203255237C48EC87` | 签名 `Valid`（`CN=DSH Pet Core Dev, O=DSH Pet, C=CN`）。
  - `rel-2026-12-15/dsh-pet-core-setup.exe`：`353,995,032` 字节 | SHA-256 `475F6BDC4EA248EE135210352E44876DF9872A00127893C095CFEFDA73879DEB` | 签名 `Valid`（含签名卸载器）。
  - 随包词库：`rel-2026-12-15/dsh-pet-core/_internal/petcore/content/data/pet_social_scripts.json` 存在且解析通过（**175 组**，`55,077` 字节）。
  - 冻结版严格冒烟（隔离干净 `APPDATA`，避开本机用户目录已有重复 `character.shenshen` mod）：`dsh-pet-core.exe --check --strict` 退出码 **0**，`menu_template=json`、`characters=1`、`builtin_images=24`、`daily_lines=1200`、`diagnostics=0`、`strict=True`。

---

## 4. 未验证边界与说明

- **跨平台真机 GUI**：本机为 Windows 11，未在 macOS / Linux 真机执行原生 GUI 截图验收；新增逻辑与设置 schema 不含平台专属分支，跨平台行为仅由单测与抽象契约覆盖。
- **外部付费 LLM 实时生成**：设置页「AI 批量生成扩充…」的线程生命周期、流式片段收集、容错 JSON 解析、去重原子落盘与用户取消均已通过 mock `ApiPort.stream_chat` 端到端单测覆盖，但未消耗真实外部 API Key 做公网实测。
- **既有网络测试环境项**：`tests/test_petcore_net.py::test_http_error_is_raised_without_direct_retry` 为本机系统代理环境下的既有失败，`petcore/net/` 未作任何修改。
- **安装器实机覆盖安装**：已完成 `rel-2026-12-15/dsh-pet-core-setup.exe` 签名构建与冻结程序干净目录 `--check --strict` 校验，但未在本机运行安装器覆盖用户既有安装（留待用户测试）。
