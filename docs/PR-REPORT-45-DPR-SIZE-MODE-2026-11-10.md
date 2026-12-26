# PR 报告：跨屏尺寸策略（保持大小 / 跟随缩放）（2026-11-10）

> **基线**：`f999d77a9699796d15f8711d8c8c17674d2f1eb9`（当前工作树；本批不提交）
> **日期**：2026-11-10　**范围**：12 个文件（实现 7、测试 4 = 2 新增 + 2 更新、证据脚本 1）
> **关联**：`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`（混合 DPI 的坐标/命中/归属
> 合同不变）、`docs/SETTINGS-CHANGE-GATES.md`（新增全局键的迁移口径）、
> `evidence/45/r3-desktop-report.md` §6.15（同批的验收记录）

## 一、核心特性

用户 2026-11-10 拍板的小项：跨屏后桌宠的**大小**怎么算，由用户在设置页二选一。

| # | 能力 | 说明 |
|---|---|---|
| 1 | **保持大小**（新装默认） | 跨屏前后**实际显示的物理像素尺寸**不变：物理像素 = `CANVAS × scale × dpr`，跨到 DPR 更高的屏时 scale 按 `旧DPR/新DPR` 压小、跨到更低屏时放大；`body_box`/碰撞圆/命中图都从缩放后的实际结果重算 |
| 2 | **跟随缩放**（升级用户缺键的迁移值） | scale 不动，物理尺寸随目标屏 DPR 变——与 4.5.0 之前逐位相同 |
| 3 | 设置页二级行 | 主开关仍是「允许桌宠跨屏」；尺寸选择是它**下方缩进的二级行**（左缩进 14 px、`childSetting` 标记），父开关关掉时**整行隐藏**；不做第二个同款开关、不占右键菜单位 |
| 4 | 迁移 | 老配置（盘上已有 `config.json`、缺这个键）→ **跟随缩放**；全新安装 → **保持大小**；已有键一律不动；脏值落回默认 |
| 5 | 单一 owner | 持久化只有主配置 `cross_screen_size_mode` 一处；右键菜单没有任何动作引用它 |

**红线 / 不变量**

- 混合 DPR 的坐标换算、逐像素命中、屏归属与碰撞合同**一个字都没动**（
  `_window_frame` / `_host_rects_in_frame` / `_place_sprite_in_physical_screen` 原样）。
- 不引入第二套几何：size 只改 `sprite.scale` 这一个既有字段并走 `_invalidate_frames()`
  （D2/缩放唯一的作废入口），身体框/碰撞/命中因此自动同源。
- 关掉「允许跨屏」时行为与以前完全一致（尺寸行隐藏、跨屏本身不生效）。

## 二、修改文件说明

> 说明：本批工作树带 604 项在途改动，`git diff --numstat` 对 HEAD 的数字**不全是本批**；
> 下表「本批编辑」一栏是这次改动本身的规模，文件级 numstat 附在后面供核对。

### 实现

| 文件 | 本批编辑 | 改了什么 + 为什么 |
|---|---|---|
| `pet/config.py` | +72 / −0 | `CROSS_SCREEN_SIZE_MODE_KEEP/FOLLOW/MODES` 常量与 `_size_mode_or_default()` 清洗；`_initial_data()` 加 `cross_screen_size_mode: "keep"`（新装默认）；`_normalize…` 链里清洗该键；键表白名单加它；新增 `_migrate_cross_screen_size_mode(raw)`：**盘上已有配置且缺键 → 写 `follow`**（升级用户保持原观感），并把「盘上缺这一项」记成显式写意图 + 从 `_save_baseline` 摘掉，让下一次自然 save 一定落盘。**不动老用户**的依据：键在 ⇒ 一律不碰；全新安装（`raw` 为空）⇒ 保留 `keep`。 |
| `pet/overlay_shell.py` | +36 / −0 | `_cross_screen_size_mode()`（只读主配置）、`_apply_keep_size_scale(sprite, 旧DPR/新DPR, target_dpr)`（改 scale + `_invalidate_frames`，同一目标 DPR 幂等）、`_apply_cross_screen_size_mode(sprite, screen)`；在 `move_sprite_to_screen` 的**两个落位分支**（多窗交接 / 显式全局坐标）与 `_remap_sprite_ratio`（比例落位：**先取比例、再换算 size、最后落位**）里调用。顺序是契约：比例必须按换屏前的身体框取，才能既保住相对位置又保住大小。 |
| `pet/screen_host/geometry.py` | +27 / −0 | `_sync_sprite_screens()` 里对每只按"即将变化的 DPR"应用同一换算——拖拽过缝、抛掷过缝、**拔屏搬移**都走这条每拍对齐，所以不需要第二条几何链；换算幂等，与 `move_sprite_to_screen` 的显式调用不叠加。 |
| `pet/settings_domains/cross_screen_size_mode.py` | 新 115 行 | 设置页表面：`install(dialog, rows)`（建行 → 入列 → 与父开关联动）、`sync_visibility`（父开关关 = 整行 `hide()`，开 = `show()` 并按配置回显）、`write_size_mode`（唯一写点）。单独成模块是骨架预算的要求（见下）。 |
| `pet/settings_pet_controls.py` | +27 / −0 | 控件：复用 `ModernSelect`（本仓没有分段控件原语、`QPushButton:checked` 也没有 QSS 面，自造一个就是新皮肤）两项「保持大小 / 跟随缩放」；初值取主配置；非 overlay 拓扑置灰 + 说明（与相邻跨屏行同口径）。 |
| `pet/modern_settings_dialog.py` | +9 / −9 | 「窗口与系统」里 `cross_screen` 行之后插一行 `cross_screen_size_mode`（缩进二级行）；`_write_config` 委托 `write_size_mode`；`claim(...)` 里登记该行（否则会落进"未认领"隐藏集）。**行数预算**：`2690 == 2690`（预算不调），实现搬进 `settings_domains/`。 |
| `pet/settings_search.py` | +8 / −3 | 二级行（`childSetting`）**不进搜索候选**：它由父开关取值决定显隐，搜索既不能靠展开折叠组让它出现，也不该替用户打开父开关。搜「跨屏」落到父行。 |

### 测试

| 文件 | 规模 | 覆盖 |
|---|---|---|
| `tests/test_cross_screen_size_mode.py` | 新 222 行 / **12 条** | keep 在 100↔150、100↔200 **双向**保持物理像素；follow 双向不改 scale；拖拽（`global_pos`）分支、`_sync_sprite_screens` 分支（抛掷/拔屏形状）都换算；身体框/碰撞圆/命中图与 scale 同源；同一 DPR 反复同步**幂等** |
| `tests/test_settings_cross_screen_size_mode.py` | 新 198 行 / **11 条** | 新装 keep / 升级缺键 follow / 已有键不动 / 脏值落默认 / 迁移随自然 save 落盘；二级行缩进 + `childSetting`；父开关关 → 整行隐藏、开 → 出现；选 follow 保存 → 重开回显 → 关闭再打开仍记住；父开关隐藏时保存仍写回；搜索口径（父行可搜、子行不进候选）；右键菜单不复制状态 |
| `tests/test_settings_ia_first_cut.py` | +22 / −9 | 行序断言吸收新二级行（`cross_screen` → `size_mode` → `mixed_cross_screen`），Cursor 行位置随之 −1 |
| `tests/test_settings_compat_layering.py` | +2 / −0 | 同上（窗口组行表多一项） |

### 证据脚本

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `scripts/capture_settings_pages.py` | +14 / −1 | `--seed '<json>'`（任意配置覆盖，证据可复现）；`--expanded-toggles` 里加 `cross_screen_check`（二级行只在父开关打开时出现） |

## 三、性能分析

本改动**不在帧循环的热路径上**：换算只发生在「跨屏落定」与「逐拍屏对齐发现 DPR 变化」两处，
后者有 `abs(new-old) < 1e-9` 早退，稳态（没跨屏）零调用。

| 路径 | 触发频率 | 单次成本 | 备注 |
|---|---|---|---|
| `_cross_screen_size_mode()` | 每次显式跨屏落位、每拍每只一次（`_sync_sprite_screens`） | 一次 `config.get` + 两次字符串比较（实测 ~1 µs 量级，Python 层） | 与既有 `_sprite_screen` / `_feed_dpr` 同量级；8 宠 × 62 拍 ≈ 500 次/秒，占比可忽略 |
| `_apply_keep_size_scale()` | **只在 DPR 真的变化时**（跨屏那一刻；稳态 0 次） | 写 `scale` + `_invalidate_frames()`（一次按新尺寸重建帧） | 与用户手动改缩放的既有成本相同；幂等，不会每拍重建 |
| 新增系统调用/线程/网络/磁盘 | **0** | — | 纯内存计算；不新增线程、不加锁、不写盘（配置写回沿用既有 save） |
| 内存 | **0 增长** | — | 无新缓存 |

回归上无新增开销的证据：`tests/test_cross_screen_size_mode.py::test_size_mode_is_idempotent_across_ticks`
（同一 DPR 连跑 5 次同步，scale 不再变化）与既有 `test_screen_host_mixed_cross_screen.py`
（54 条几何合同）全绿。

## 四、实机运行记录

| 项 | 结果 |
|---|---|
| 相关族单测（本机 Windows 11 / offscreen Qt，隔离 `APPDATA`/`TEMP`） | 逐轮回跑日志在 `evidence/45/r3-desktop/raw/`：几何族 `dpr-mode-geo*.log` **54**、设置族 `dpr-mode-settings*.log` **19**、IA/搜索 + 两份新用例 `dpr-mode-family.log`/`dpr-mode-ia4.log` **72**、架构 + 骨架预算 `dpr-mode-arch*.log` **33**。**收口复跑**：`dpr-mode-final-a.log`（`test_settings_*` + `test_cross_screen*` + 架构 + 文档守卫）**1151 passed / 549.67 s**；`dpr-mode-final-b.log`（`test_screen_host_*` + 跨屏/几何/多屏 overlay）**222 passed / 81.64 s**；`dpr-mode-final-c.log`（其余 overlay 族 31 文件）**456 passed / 58.21 s**。三批合计 **1829 passed / 0 failed** |
| 真实双屏 / 混合缩放 | **未实测**：本机 `QGuiApplication.screens()` 只有 1 块屏（`H27T22S` 2560×1440、DPR 1.0）。语义用**真实 `OverlayShell` + 假屏（dpr 1.0/1.5/2.0）** 验收，OS 边界（原生窗口原点、窗 DPR）按 `test_screen_host_mixed_cross_screen.py` 的既有手法接管——产品代码走真路径，**真实可拖/可抛/肉眼可见仍未验证** |
| 设置页截图 | `docs/screenshots/dpr-size-mode-2026-11-10/{light,dark}-{1100,720}/`（`scripts/capture_settings_pages.py --seed '{"allow_cross_screen": true}' --expanded-toggles`）。**宿主标注**：Windows 11 + 真实 windows 平台插件（非 offscreen、非 macOS）；offscreen 捕获在本机缺 CJK 字形（整屏豆腐块），已弃用不冒充证据 |
| 400/900 宽度以外的响应式 | 1100 与 720 两档已出图：1100 下二级行完整可见；720 下侧栏不裁切、页面纵向滚动可达（截图只拍到首屏，行在下方，属既有滚动行为） |
| `ruff` | `python -m ruff check pet tests scripts` → `All checks passed!`（全仓三目录） |
| `git diff --check` | 干净（无空白/冲突标记问题；只有 Git 的 CRLF 提示，退出码 0） |
| 骨架行数预算 | `pet/modern_settings_dialog.py` **2690**（== 预算）、`pet/overlay_shell.py` **6775**（≤ 6782） |

**未过的项**：真实双屏/混合缩放下「保持大小」的肉眼一致性（`keep` 的物理像素守恒只在
假屏 + 真实壳路径上验过）。建议在与 `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`
同一台双屏机上补一次实测，并把结果追加到本文。
