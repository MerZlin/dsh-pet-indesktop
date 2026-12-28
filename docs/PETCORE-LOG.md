# petcore 变更日志

> **读取方式**：先看 [`PETCORE-LOG-INDEX.md`](PETCORE-LOG-INDEX.md)，只打开命中的
> `LNNN` 条目；不要把整份 log 一次读进上下文。
>
> **写入方式**：每次代码/测试/文档改动追加一条 `## LNNN`，编号单调递增，不覆盖
> 历史。`tests/test_petcore_docs.py` 校验每条 `LNNN` 在索引里有对应行。

---

## L001 · 2026-10-20 · M0–M6 最小 core 与 mod 宿主

**范围**：从 `main`（`147170f`）新建 `feat/petcore-vpet-architecture`，建立可独立
运行的 `petcore` 最小 core。

**改动**

- 新增 `petcore/`：`engine/`（枚举、几何、动画链、行为、位移、状态）、
  `contracts/`（content/host/events/feature/contributions/capabilities/worker）、
  `media/`（Clip 注册、库、fallback、音效、WebM/GIF/帧序列适配）、
  `content/`（旧素材只读、mod 内容、收集、打包）、`mods/`（manifest、发现、启停、
  安装、feature、CLI）、`platform/`（Windows 输入、屏幕、会话、自启）、`ui/`
  （窗口、渲染、气泡、托盘、菜单、设置）。
- 新增 `petcore/menu_templates/petcore-default-v1.json`、内置 demo feature、
  `petcore/cli.py`、`--check`、`pack-legacy`。
- 新增 `tests/test_petcore_*.py` 与结构守卫 `tests/test_petcore_architecture.py`。
- CI ruff 行改为 `ruff check pet/ tests/ petcore/`；`.gitignore` 增加 `.venv/`、
  `/data/`、`/mods/`。

**验证**

- `tests/test_petcore_*.py`：222 passed（M6 基线）。
- `python -m petcore --check`：shenshen 106 段全部 webm，`body_box`/`head_box`
  正确；`pack-legacy` 生成的 content 包可被 `--check --mods-dir` 识别。
- 实机窗口截图 692×389（0.72 缩放 × 1.5 DPR）。
- 首帧中位：WebM 190.3 ms；WebP 帧序列 13.7 ms。idle CPU：WebM 16.01%，
  帧序列 21.85%。

**遗留**：真实双屏未验（本机 1 块物理屏）；拖拽/点击/穿透只有无头测试；
macOS/Linux 菜单外观未验；热卸载/沙箱不支持。

详细证据：[`PR-REPORT-PETCORE-M0-M6-2026-10-20.md`](PR-REPORT-PETCORE-M0-M6-2026-10-20.md)。

---

## L002 · 2026-10-20 · P1-A 菜单/设置风格对齐

**范围**：把右键/托盘菜单与设置页的视觉/骨架对齐主分支。

**改动**

- `petcore/ui/menu_style.py`：浅/深两套 QSS，26px 行高、图标列、勾选/子菜单
  箭头、分隔符、跟随系统深浅。
- `petcore/ui/icons.py`：菜单与设置侧栏图标绘制。
- `petcore/ui/settings/style.py`：设置页侧栏 34px 行高、3px 选中强调条、页面标题
  22px、卡片/行度量、搜索状态行。
- `petcore/ui/menu_model.py` 改为布局驱动；保留 `register/unregister/
  apply_preferences` 兼容层。
- 设置 →「菜单」`MenuEditor`：树形拖拽、显隐、子菜单、分割线、别名、内置/本地
  图片图标、重置默认、预览；保存写 `config.menu_layout` 并重建菜单。
- 旧 `menu_hidden/menu_order` 迁移到新布局；mod 动作自动落入「扩展」子菜单。

**验证**

- `tests/test_petcore_*.py`：222 passed。
- 浅/深菜单与设置截图：`.scratch/petcore-evidence/{menu,settings-menu}-*.png`。
- `resolve()` 中位 0.481 ms（默认，n=5000）、0.506 ms（用户布局）；
  `MenuModel.build()` 0.315 ms（n=200）。

**遗留**：图片图标未做真实图片手工验证；菜单预览/图标选择未走完整 QInputDialog
路径；旧配置重复迁移逻辑幂等但未专测。

---

## L003 · 2026-10-20 · P1-C 窗口可移动、10–300% 大小、设置实时预览、菜单/设置一致性、文档体系

**范围**：设置/关于不再阻塞桌宠；大小滑条与手输百分比；设置实时预览 + 取消回滚；
大小默认移出右键菜单；Core 菜单项与设置入口一一对应；新增 spec/log/log-index/
README/AGENTS 文档。

**改动**

- `petcore/ui/settings/dialog.py`：`NonModal`、`show()` 复用、页面 key 跳转、
  16 ms 实时应用、打开时配置快照、取消回滚、`place_beside_pet()`。
- 新增 `petcore/ui/about.py`：非模态关于窗口；`petcore/ui/placement.py`：窗口放到
  桌宠旁边并夹在可用屏幕内。
- `petcore/ui/app.py`：`CoreHost` 持有设置/关于单例；新增 `apply_live_settings()`
  按差异应用角色/缩放/置顶/穿透。
- `petcore/ui/settings/pages_core.py`：新增「大小」卡片（10–300% 滑条 + 数字框 +
  四档预设 + 恢复默认）、「显示桌宠」、 「回到右下角」、「退出桌宠」；角色/外观
  控件变化写内存配置并发出 `changed`。
- `petcore/ui/settings/base.py`：`SettingsPage.changed`、`make_slider()`、
  `make_spin()`、`add_row(expand=)`。
- `petcore/ui/settings/style.py`：补 `QSpinBox` 与 `QSlider` 的浅/深样式。
- `petcore/engine/geometry.py`、`pet_state.py`、`config.py`：`SCALE_MIN=0.10`、
  `SCALE_MAX=3.00`、`clamp_scale()`、`Config.restore()`。
- `petcore/ui/pet_window.py`：`set_scale/set_character/set_always_on_top/
  set_click_through` 支持 `persist=False`；`set_visible()`；`_remember_geometry`
  可跳过落盘。
- `petcore/menu_templates/petcore-default-v1.json`：`size` 默认 `visible:false`；
  `petcore/ui/menu_actions.py` 增加「自定义大小…」；`petcore/ui/menu_layout.py`
  新增只迁移「未改过的旧默认布局」的 `migrate_default_size_visibility()`。
- 新增 `petcore/ui/settings/coverage.py` 与 `tests/test_petcore_settings_coverage.py`。
- 新增 `tests/test_petcore_live_settings.py`、`tests/test_petcore_about.py`；
  更新 `tests/test_petcore_settings.py`、`tests/test_petcore_menu_layout.py`。
- 新增 `docs/PETCORE-SPEC.md`、`docs/PETCORE-LOG.md`、
  `docs/PETCORE-LOG-INDEX.md`、`petcore/README.md`、`petcore/AGENTS.md`、
  `docs/PR-REPORT-PETCORE-P1C-2026-10-20.md`；更新 `docs/INDEX.md`、
  `docs/PETCORE-ARCHITECTURE.md`、`docs/PETCORE-ROADMAP.md`、根 `AGENTS.md`、
  根 `README.md`。

**验证**

- `tests/test_petcore_*.py`：**243 passed**；连同 `test_architecture.py`、
  `test_pr_report_discipline.py`、`test_ci_workflows.py`：**520 passed, 5 skipped**。
- `ruff check pet/ tests/ petcore/`：All checks passed。
- `.venv/Scripts/python -m petcore --check`：shenshen 106 段全部 webm，无诊断。
- 实机（KimiCU 真实鼠标）：设置打开时桌宠从 `left=480` 拖到 `380`；滑条设
  150% 后窗口变 `1440×810`（150% × 1.5 DPR）；取消回到 `692×389`；数字框
  237% 保存后 `config.json scale=2.37`；默认菜单无「大小」，菜单编辑器里
  `checked=off`；关于窗口打开时桌宠从 `left=0` 拖到 `99`。
- 性能：`set_scale(persist=False)` 中位 0.010 ms / P95 0.014 ms；
  `persist=True` 中位 1.415 ms / P95 2.676 ms；100 次实时缩放后 config mtime
  不变；`apply_live_settings` 空 diff/单差异中位 0.000/0.001 ms；640×360→
  1920×1080 单帧缩放中位 3.437 ms。
- 证据截图：`.scratch/petcore-evidence/p1c-{settings-size,pet-150,menu-no-size,about,desktop}.png`。

**遗留/边界**

- 本机 1 块物理屏，非模态窗口跨屏摆放未实机验证。
- macOS/Linux 焦点/窗口层级未实机验证。
- 旧用户自定义 `menu_layout`（改过顺序/显隐）不会被强行隐藏 size；只迁移
  「去掉 mod 动作后 Core 结构与旧默认完全一致」的布局。
- 237%/300% 会超出 1080p/1200p 屏幕；这是允许 300% 的直接结果。
- 设置/关于不置顶，桌宠拖动时可能盖住它们。
- 热卸载、mod 沙箱仍不支持。

---

## L004 · 2026-10-20 · P1-E 贴边按角色身体框

**范围**：修复「动画画布边框与屏幕边界碰撞」——贴边、落位、恢复、比例、跨屏迁移
全部改用 manifest `body_box × scale` 的稳定身体框，不再用整窗 640×360 画布。

**改动**

- `petcore/engine/geometry.py`：新增 `body_local_rect()`、`body_at()`、
  `clamp_body()`、`clamp_body_to_screens()`、`body_position_ratio()`；多屏用
  「身体逐点落在各屏并集」判定，屏间空洞才推到最近屏；保留旧
  `clamp_position()` / `band_bounds()` / `position_ratio()`。
- `petcore/engine/motion.py`：`clamp_to_screens(..., body_local=)` 透传；新增
  `clamp_to_screen()`。
- `petcore/platform/screens.py`：`restore_position/migrate_layout/adopt_position`
  支持 `body_local`；优先 `body_rx/body_ry`，旧 `rx/ry` 回退；默认右下角改为
  身体右缘留 `CORNER_MARGIN`、身体底贴屏底。
- `petcore/config.py`：新增顶层与 positions 的 `body_rx/body_ry`。
- `petcore/ui/pet_window.py`：缓存 `_body_local`（`_activate`/`set_scale` 更新）；
  `body_local_rect()` / `body_rect()`；`_clamp_position`、`_restore_geometry`、
  `_remember_geometry`、`handle_screens_changed`、`move_to_primary`、
  `return_corner` 全部改用身体框。
- 测试：新增 `tests/test_petcore_geometry.py`；扩展
  `tests/test_petcore_screens.py` 与 `tests/test_petcore_window_smoke.py`。

**验证**

- `tests/test_petcore_*.py`：**257 passed**（加入 body 测试后）。
- 实机（KimiCU 真实鼠标，shenshen，scale 0.72，150% DPI，逻辑屏 1280×752）：
  - 拖到左缘：窗口 x=-153 逻辑、身体左缘=0；截图 `p1d-left-edge.png`。
  - 拖到右缘：窗口 x=971 逻辑（物理 1457）、身体右缘=1280；截图
    `p1d-right-edge.png`。
  - 重启：`body_rx=1.0` 还原到同一位置（物理 left=1457），不跳位。
- 性能：`clamp_body` n=20000 中位 0.0006ms / P95 0.0009ms；
  `clamp_body_to_screens` 中位 0.002ms / P95 0.0035ms；`_body_local` 缓存后无
  每帧文件读取。

**遗留/边界**

- 本机单屏，多屏跨缝/空洞只有伪造几何单测；真实双屏未验。
- 无 `body_box` 的角色仍回退整窗（与改造前一致），需要补 manifest 才能贴边。
- 旧配置首次运行可能仍停在旧窗口位置（不会自动吸到身体边缘）；拖动一次后写入
  `body_rx/body_ry`。
- 边缘探头（P1-F）本次只写设计与路线图，代码未实现；见
  `PETCORE-ROADMAP.md` §8。

---

## L005 · 2026-10-20 · P1-F 边缘探头

**范围**：贴左/右缘后 45° 只露头/脸；点击拉直、5s 回探头；拖拽/关闭开关取消。

**改动**

- 新增 `petcore/engine/edge.py`：贴边判定、旋转投影、目标窗口 x、探头放宽域；
  `engine/` 仍零 Qt。
- 新增 `petcore/ui/edge_probe.py`：`OFF/ENTERING/PEEKING/STRAIGHTENING/
  STRAIGHTENED/RETURNING`，16ms timer + 可注入时钟。
- `petcore/ui/pet_window.py`：`set_probe_pose()`/`move_probe_to()`/`probe_bounds()`/
  `stop_for_probe()`；`paintEvent` 绕帧中心旋转；`is_transparent_at()` 反向旋转；
  拖拽/点击/自动移动/隐藏/换角色/换缩放/屏幕变化接线。
- `petcore/config.py` 新增 `edge_probe_enabled`；设置「外观与交互」复选框；
  右键「桌宠控制」勾选项；`coverage.py` 登记；默认菜单模板加节点。
- 测试：`tests/test_petcore_edge.py`、`tests/test_petcore_edge_probe.py`；
  settings/menu coverage 更新。

**验证**

- `tests/test_petcore_edge*.py`：9 passed。
- 实机（shenshen，0.72，150% DPI，单屏）：贴右缘自动 45° 探头，窗口部分出屏，
  只露头/上半身；点击后拉直，5s 后回到探头。截图
  `.scratch/petcore-evidence/p1f-right-probe.png`、`p1f-return.png`。
- 未验证：macOS/Linux 窗口出屏；非 shenshen 大身体框的旋转裁切；真实左缘
  仅由单测覆盖（本轮实机主要看右缘）。

---

## L006 · 2026-10-20 · P1-B 快捷键/自启/多实例/打包入口/首跑供给

**改动**

- `petcore/platform/hotkey_spec.py`（移植纯文本解析）、`hotkeys.py`
  （Windows `RegisterHotKey` + `WM_HOTKEY`，只绑定 `toggle_pet`）。
- `petcore/config.py` 新增 `hotkey_toggle_pet`；设置「显示/隐藏快捷键」实时重注册。
- `petcore/platform/autostart.py` 新增 `command_text()`（`sys.frozen` 区分）；
  CLI `petcore autostart on/off/status`。
- `petcore/paths.py` 支持 `instance` 数据根；CLI `--instance NAME`；`run()` 应用名带实例。
- 新增 `packaging/petcore_entry.py`、`scripts/build_petcore.ps1`（未实际构建）。
- 新增 `petcore/media/provision.py`：包装 `pet.frameseq_provision.provision_once`
  （首跑供给 + 世代退役/GC）；`run()` 启动后 daemon 线程跑一轮；CLI
  `petcore provision <character>`。
- 测试：`tests/test_petcore_platform.py`；CLI/设置测试补充。

**验证**

- `petcore autostart status` → `off`。
- `--instance test --check` → 数据根 `...\dsh-pet-core-test`，与默认隔离。
- 实机启动 petcore 后后台供给把 shenshen 的 idle/move 两段转成 frameseq；
  `--check` 显示 `{'webm': 104, 'frameseq': 2}`，无诊断。
- 未验证：真实全局按键（只测了 fake user32 的注册/失败路径）；PyInstaller
  实际构建；macOS/Linux 自启。

---

## L007 · 2026-10-20 · P1-D 角色资源包导入

**改动**

- 新增 `petcore/content/character_pack.py`：`validate_character_source()` +
  `build_character_pack()`；生成 `character.<id>` content mod，写
  `body_box/head_box/canvas/feet_y` 与可选 `move_strides/text_clips/phrases`。
- `petcore/content/pack.py` 的 `pack_legacy()` 改为复用同一构建器。
- CLI `petcore pack-character <source> --out <dir> [--id] [--name] [--version] [--copy]`。
- 测试：`tests/test_petcore_character_pack.py`、`tests/test_petcore_cli.py`。

**验证**

- 合成 source（空 `idle.webm` + manifest）→ `pack-character` 生成
  `character.clipet`，`body_box` 正确；`mods` 收集能识别该角色。
- 缺媒体、非法 body_box、非法 id、非空输出目录均返回失败。
- 未验证：真实大素材（shenshen 全量）导入；只用了合成包。

---

## L008 · 2026-10-20 · P2-A 交互、多宠、关于与打包

**改动**

- 关于：删除 `petcore/ui/about.py` / `AboutDialog` / 右键 `about`；`AboutPage` 增加桌宠数、复制诊断、项目主页；设置页仍是唯一关于入口。
- 交互：新增 `engine/physics.py`、`engine/squash.py`、`engine/spin.py`、`engine/collision.py`、`engine/feeding.py`；新增 `ui/effects.py`、`ui/motion.py`、`ui/slingshot.py`、`ui/feeding.py`；`PetWindow` 接入 Q 弹、拖动物理、弹弓、黄金回旋、探头击飞、拖文件投喂、碰撞与统一旋转/命中逆变换。
- 多宠：新增 `ui/pet_manager.py`；slot 0 主宠 + slot 1–15 子宠；`config-pet-N.json` 独立配置；生成/收回/恢复/碰撞；新增「多宠」设置页与「生小肥鱼/退出子肥鱼」菜单。
- 菜单/设置：默认模板按主分支顺序重排；新增「互动与物理」页；`coverage.py` 登记新 Core 动作；`animations_hub`、`playback_speed`、`animation_gap_seconds` 生效。
- 打包：`scripts/setup_packaging.ps1` 安装 PyInstaller 6.22.3 与 Inno Setup 6.7.3（`tools/InnoSetup`）；`scripts/build_petcore.ps1` 支持 `-Clean/-Installer/-Console` 与 `--check --out`；`packaging/petcore.iss` 使用本地中文语言文件。
- 测试：新增/更新 `tests/test_petcore_interaction.py`、`test_petcore_multipet.py`、`test_petcore_about_page.py`；更新菜单/设置/coverage/CLI 测试。

**验证**

- `pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q` → **579 passed, 5 skipped**。
- `ruff check pet/ tests/ petcore/` → All checks passed。
- `python -m petcore --check --out .scratch/petcore-evidence/p2-check.json` → 无诊断，active_pets=[0]。
- PyInstaller onedir 构建成功；`dist/dsh-pet-core/dsh-pet-core.exe --check --out dist/check.json` 通过；Inno Setup 编译成功，产物 `dist/dsh-pet-core-setup.exe`（约 153 MB）。
- offscreen 实机脚本生成主宠+2 子宠截图 `.scratch/petcore-evidence/p2-pet-{0,1,2}.png`；多宠槽位为 `[0,1,2]`。

**未验证**

- Q 弹：`tests/test_petcore_interaction.py` 覆盖几何/状态；实机截图 `.scratch/petcore-evidence/p2-click-squash-80ms.png`（点击后 80ms，progress≈0.64）。
- 安装包只验证构建，未做静默安装/卸载端到端。
- macOS/Linux 的窗口出屏、旋转命中与多宠碰撞未实机验证。
- 真实全局快捷键按键仍未自动按下验证。

---

## L009 · 2026-10-20 · P2-B1 内置离线 mod 与端口

**改动**

- `FeatureManager.load_builtin_features()` 扫描 `petcore/builtin/features`；内置 feature 受信任，不受 `allow_feature_mods` 限制；第三方 feature 仍受控。
- `contracts/host.py` 新增 `PetHandle/PetRegistryPort/InteractionPort/QuietPort` 与 `HostPorts.pets/interaction/quiet`；`contracts/feature.py` 的 `FeatureContext` 增加 `host`。
- 新增 `ui/ports.py`：QtScheduler、AudioAdapter、StorageAdapter、PetRegistry、InteractionAdapter、QuietMode；`CoreHost` 用 `build_ports` 注入。
- 新增内置 mod：`fun.self-talk`、`fun.click-talk`、`fun.divination`、`fun.festival`、`reminder.todo`、`voice.chime`、`media.music`、`tool.quick-launch`、`tool.quiet-mode`、`tool.links`、`tool.memory-trim`、`tool.network-info`；每个有菜单的 mod 都有设置页。
- 默认菜单模板加入 `tool.quick-launch:open_menu`、`tools_help`（links/network/memory）、`tool.quiet-mode:quiet_30`、`fun.divination:draw`。
- 测试：`tests/test_petcore_builtin_mods.py` 校验加载、菜单唯一、菜单 owner 有设置页。

**验证**

- 内置加载诊断为空；`CoreHost` 共 13 个 feature（含 demo）、16 个官方菜单贡献 + 1 个 demo 贡献；12 个内置 mod 设置页。
- 全量门禁同上：579 passed, 5 skipped；ruff 绿。

**未验证**

- `media.music` 只提供 Windows 系统媒体键，歌词/歌名/SMTC 未接入；`fun.festival` 只含公历固定日期，农历节日待数据包。
- `tool.memory-trim` 只在 Windows 代码路径可用；未实机回收验证。
- `tool.quick-launch` 未实机启动外部程序；`tool.links` 未在浏览器打开验证。

---

## L010 · 2026-10-20 · P3 设置聚合与可导入 mod 样板

**改动**

- 新增 `petcore/ui/settings/tabs.py`（`SettingsTabContainer`）与 `page_extensions.py`（`ExtensionsPage`）：侧边栏固定 7 页，「扩展管理」页内用标签承载原 `ModsPage` + 所有 mod `settings_page`。
- `SettingsPage` 增加 `prepare_embedded()`；`ModsPage` 增加「允许功能扩展」复选框与「重新加载扩展」按钮。
- `SettingsDialog` 不再把 contributed page 追加成侧边栏项；`ExtensionsPage` 统一委托 `dirty/draft/confirm_save/discard_changes/dispose`。
- 把 `fun.divination`、`fun.festival`、`reminder.todo`、`voice.chime`、`media.music` 从 `petcore/builtin/features/` 移到 `examples/petcore-mods/`；新增 README 与 `scripts/install_example_mods.ps1`。内置只留 7 个。
- 默认菜单删除这 5 个示例 mod 的显式节点；`tool.quick-launch:open_menu` 移入「工具与帮助」。
- 新增 `tests/test_petcore_example_mods.py`；更新内置 mod/设置页测试。

**验证**

- `pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q` → **586 passed, 5 skipped**。
- `ruff check pet/ tests/ petcore/` → All checks passed。
- `petcore mods validate examples/petcore-mods/<id>` 5/5 通过。
- 实机/无头检查：设置侧边栏 7 项；「扩展管理」标签 = 扩展管理 + 7 个内置设置页。
- 直接调用 `install()` 安装 `fun.divination` 到临时数据根成功，`load_mods(allow_feature_mods=True)` 识别为启用的 feature。

**未验证**

- 安装 5 个示例后的完整 UI 点击/卸载恢复未逐项实机操作。
- `petcore --root X mods ...` 的全局选项顺序不支持（需 `petcore mods --root X ...`），未在本轮修。

---

## L011 · 2026-10-20 · 移动朝向与位移曲线同步

**改动**

- `CharacterSpec` 新增 `move_curves`；`content/legacy.py` 的 `_move_data` 同时解析 `stride`/`curve`，`content/modcontent.py` 合并 manifest 声明路径的 curve。
- `engine/motion.py` 新增 `body_reach`、`choose_move_direction`、`quantize_move`、`move_position_at_frame`、`wander_target_y`。
- `PetWindow._begin_move`：按屏幕可达空间选方向，先设置 `state.facing` 再重建首帧；用 `quantize_move` 算整圈位移，plan 保存 curve/frames_per_loop。
- `PetWindow._on_frame`：按 clip 帧号调用 `move_position_at_frame` 写窗口位置；`_on_finished` 处理多圈重播与末拍提交；`_tick_move` 退化为守卫。
- 点击/拖拽/探头/缩放/换角色打断时统一 `_cancel_move_plan()`。

**验证**

- `tests/test_petcore_motion.py` 新增朝向/量化/curve 单测；`tests/test_petcore_move_sync.py` 用 shenshen 断言 facing 与 target 方向一致、curve 长度=帧数。
- 实机（offscreen，shenshen，0.72）：左移 plan `start_x=467 → target_x=294`，curve 241 帧；前 ~2s 静态段窗口不动，约 11s 到 target，facing 始终 left。
- 全量门禁同上：586 passed, 5 skipped；ruff 绿。

**未验证**

- 真实桌面逐帧录屏未做；曲线手感以 offscreen 位置采样与单测为准。
- 多屏/混合 DPI 下的移动空间未实机验证。

---

## L012 · 2026-10-20 · P3 收口补齐（CLI 序、扩展页兜底、重打包）

**改动**

- `petcore/cli.py`：新增 `_value_options` / `_subcommand_index` / `_resolve_root`。`main()` 先定位
  `mods` 子命令（跳过选项值，`--character mods` 不会被误判），再把前置 `--root` / `--portable` /
  `--instance` / `--mods-dir` 解析出的根目录下发给 `mods.cli`。根 `_parser()` 增加全局 `--root`，
  GUI 与 `--check` 路径同样走 `_resolve_root`。
- `petcore/ui/settings/page_extensions.py`：非 `SettingsPage` 的第三方控件不再被静默跳过，改为包进
  `_HostedWidgetPage` 并显示“不参与保存”的提示；`_pages` 类型保持 `SettingsPage`，保存/释放语义不变。
- `tests/test_petcore_cli.py::test_mods_subcommand_accepts_global_root`；
  `tests/test_petcore_settings.py::test_plain_widget_contribution_is_hosted_with_hint`；
  `tests/test_petcore_example_mods.py::test_all_example_mods_install_into_fresh_root`（5 个示例包全部
  装机到临时数据根后 `load_mods` 全部启用、无诊断）。
- 文档：`docs/PETCORE-MOD-FORMAT.md` 记录 `--root` 前置写法；`docs/PR-REPORT-PETCORE-P3-2026-10-20.md`
  同步门禁数字与新测试。

**行为变化**

- `petcore --root D:/pets mods list|doctor|install ...` 现在等价于 `petcore mods --root D:/pets ...`，
  不再落到 GUI 启动。`petcore --portable mods doctor` / `--instance foo mods doctor` 同样可用。
- 扩展作者如果只贡献了裸 `QWidget`，用户能在「扩展管理」看到它，也能看到“改动不会随设置保存”的原因。

**验证**

- `pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **591 passed, 5 skipped**。
- `ruff check pet/ tests/ petcore/` → All checks passed；`git diff --check` 干净。
- `python -m petcore --check` 退出码 0，`data_root` 跟随 `--root`。
- 手工：`python -m petcore --root .scratch/cli-order mods doctor` 打印 `root: .scratch\cli-order`；
  `--portable mods doctor` 退出码 0；`--instance testinst mods doctor` 落在对应数据根。
- 打包：`scripts/build_petcore.ps1 -Clean -Console` 成功（内置 `--check` 通过），
  `tools/InnoSetup/ISCC.exe` 重新出包，`dist/dsh-pet-core-setup.exe` 180,473,181 字节 / 19:49:48。
  打包后的 `dist/dsh-pet-core/dsh-pet-core.exe --root .scratch/pkg-root mods doctor` 输出正确根目录，
  说明 CLI 修复已进二进制。

**未验证**

- 嵌套滚动（`SettingsPage` 自带滚动区放进设置对话框的滚动区）没有和主分支逐项并排比对；截图看着可用。
- `media.music` 仍只有 Windows 系统媒体键，无歌词/SMTC；`voice.chime` 只验证了加载，未验证真实发声。
- 多屏/混合 DPI 的移动空间、真实桌面逐帧录屏仍未实机验证。

---

## L013 · 2026-10-20 · P4 交互缺陷修复与安装器收口

**改动**

- 朝向：`engine/pet_state.py` 默认 `facing="left"`；`ui/pet_window.py::_mirrored()`
  改成 `facing == "right"` 才镜像（素材原生朝左，同主分支）。修复「位移方向和面
  朝向相反」。
- 回旋：`ui/effects.py::_begin_spin()` 补 `_ensure_timer()` + `update()`。此前点击
  动画结束后角度冻结在 0°，看起来像没触发。
- 碰边：`ui/motion.py` 用四向接触沿触发 `_on_motion_bounce()`，新增
  `BOUNCE_TRIGGER_SPEED`；删掉整个抛掷只响一次的 `_throw_bounced`。
- 探头：`engine/edge.py` 加 `EDGE_ENGAGE_TOLERANCE_PX=28` 与 `edge_snap_x()`；
  `ui/edge_probe.py` 进入前先 `stop_for_probe()` 再吸附压边。
- 多宠：`ui/pet_manager.py` 分离结果走 `_clamp_position()`；碰撞取消双方移动计划；
  拖拽中不参与碰撞结算。新增 `engine/spawn.py` 做落座候选，`_place_spawned` 改用它。
- 设置：`settings/base.py` 行控件返回 + `sub` 缩进 + `page_label_texts/reveal_text`；
  `dialog.py` 搜索纳入行文案并跳转滚动；`tabs.py` 标签条进滚动区 + 翻页箭头；
  `page_interaction.py` 子选项联动显隐；`page_mods.py` 显示「随安装包」与授权详情。
- 授信：新增 `mods/trust.py`（`.trusted` 标记）；`mods/loader.py` 支持逐包授信；
  `ui/app.py` 只认 `mod.enabled`。
- 打包：`packaging/petcore.iss` 5 个扩展改成 `[Tasks]` 可勾选、装到
  `%APPDATA%\dsh-pet-core\mods\<id>` 并投放 `.trusted`，排除 `__pycache__`；默认
  窗口化构建；`cli.py::_ensure_streams()` 兜底 `sys.stdout is None`。
- 预热：`media/sound.py` 缓存 `QSoundEffect`；`pet_window._warm_interaction_assets()`
  预热全部点击 clip 与点击音效。

**验证**

- 全量门禁：`607 passed, 5 skipped`；`ruff check pet/ tests/ petcore/` 绿；
  `petcore --check` 退出码 0；`git diff --check` 干净。
- 探针（offscreen）：`left→不镜像 / right→镜像`；点击后 10.0s 起转；
  一次抛掷触发 2 次落地反馈；开拖动物理贴边松手后吸附并 PEEKING；
  两只重叠 100ms 分开且都在屏内，拖拽时另一只不动；贴右缘生成子宠落到空位。
- 打包：`-Clean` windowed 构建 + ISCC 成功；exe `Subsystem=2`（无终端窗口）；
  `dist/dsh-pet-core-setup.exe` 180,500,361 字节，含 5 个可勾选扩展。

**未验证**

- 安装向导勾选流程未真机跑安装（避免污染本机 `%APPDATA%`）。
- 真实桌面录屏、多屏/混合 DPI、首次点击的帧时间测量都没做。
- 点击动画本身是 241 帧 / 10.04s（VPet 素材原长），所以「点击→回旋」等待偏长。

---

## L014 · 2026-10-20 · P5 气泡/设置易用性与扩展反馈、碰撞圆链

**改动**

- 气泡锚点：`PetWindow.bubble_anchor_rect()` 优先 `head_box`（回退 `body_box`/整窗）；
  `SpeechBubble._place()` 改为「上居中 → 上偏左右 → 两侧 → 下方」候选，`gap=6`，
  且不与角色相交。此前用整窗 `frameGeometry()`，气泡飘在画布顶端上方 100+px。
- 台词候选：新增 `ui/settings/text_lines.py`（`parse_lines` 兼容旧 `a | b` 单行）；
  `fun.self-talk` / `fun.click-talk` 的 `QLineEdit` 换成 `QPlainTextEdit`（一行一条），
  250ms 防抖写入；`discard_changes` 同时恢复数字与文本控件。
- Enter：`SettingsDialog.keyPressEvent` —— `Return/Enter` 直接 `accept()`（保存退出），
  焦点在多行文本框时放行换行；`Esc` 仍是取消。
- 免打扰：`QuietPage` 重写为「默认时长下拉（`quiet_minutes_default`）+ 当前状态 +
  恢复提醒 + 立即静默四档按钮」并补说明文案；`QuietMode.remaining_seconds()`；
  菜单项加 `checked`（静默中打勾）。
- **依赖缺口**：`psutil` 在 `requirements.txt` 有声明但 `.venv` 没装，打包产物里也没有
  （内置 mod 以数据分发，PyInstaller 看不到它们函数内的 `import psutil`）——所以
  「网络信息」只会回一句「缺少 psutil」，「回收内存」直接 0/0 无反馈。已装 `psutil 7.2.2`
  并在 `scripts/build_petcore.ps1` 加 `--hidden-import psutil`、`--hidden-import
  PySide6.QtTextToSpeech`（示例 mod voice.chime 同理）。
- 扩展反馈：`PresentationPort.say/notify` 增加 `force`；`_PresentationAdapter` 只在
  `force=False` 时受免打扰抑制。免打扰/回收内存/网络信息的命令反馈全部 `force=True`；
  网络信息文案重排为「流量 / 网卡 / 本机信息不联网」，设置页加「现在查看一次」。
- 菜单对勾：QSS 菜单项由样式表引擎绘制，`PE_IndicatorMenuCheckMark` 不会回调样式，
  所以改为 `menu_style.check_image_path()` 运行时生成 14px 对勾 PNG，并注入
  `QMenu::indicator:checked { image: url(...) }`；勾选项不再设置 icon（QSS 菜单里
  图标与勾选共用左边槽位，有图标就看不见勾）。`_register_feature_menus` 支持
  contribution 的 `checked` 可调用对象。
- 碰撞：`engine/collision.py` 重写为**内切三圆链** + 主分支分离规则（0.5px slop、
  每次最多 60% 重叠、1..12px、连续 3 tick 强制完整分离且上限 4×12px、稳定哈希方向）；
  `PetManager` 维护 `_overlap_streak`，每 tick 最多两轮分离；反馈阈值提到 300px/s。

**验证**

- 全量门禁：`636 passed, 5 skipped`；`ruff check pet/ tests/ petcore/` 绿；
  `petcore --check` 退出码 0。
- 探针（offscreen）：气泡底边距头部锚点 6px；贴屏幕上沿时改到侧/下方且不压角色；
  免打扰页三段式布局与「静默中，剩余约 15 分钟」状态；菜单勾选行可见 ✓；
  两只 shenshen 重叠后 30 tick 内三圆链不再相交。

**未验证**

- 真实桌面观感（菜单勾选在 Windows 11 主题下的清晰度、气泡与毛发边缘的相对位置）
  需要实机确认。
- 圆链碰撞的「贴合距离」与旧椭圆不同（中间更早碰、四角更晚碰），手感待实机确认。

---

## L015 · 2026-10-20 · 多宠碰撞瞬移与被撞斜修复

**症状**：多宠碰撞时被撞的桌宠偶尔「闪现到屏幕另一端」，有时还会保持 45° 探头姿态。

**根因**

1. **瞬移**：`MotionController.set_velocity()` 把模式切到 `thrown` 时没有把内部坐标
   `_x/_y` 锚到窗口当前位置。`_x/_y` 只在拖拽/抛掷里维护，`normal` 期间是构造时的
   (0,0) 或上一次抛掷的旧值；下一个 tick `_tick_throw()` 从旧坐标出发并 `window.move()`，
   整只宠物就瞬移到那个旧位置（通常是出生点/屏幕另一角）。
2. **被撞斜**：`PetManager._collide_pair()` 对探头姿态（`probe_active`，身体按设计探出
   屏幕且整帧旋转 45°）的宠物照常做位置分离。分离把窗口推回屏内，而 `_probe_angle`
   仍停在 45°、`_probe_exposure` 仍是 0.55 —— 看起来就是「被撞斜成探头的样子」。

**改动**

- `petcore/ui/motion.py::set_velocity()`：切 `thrown` 前 `_x/_y = window.x()/y()`，
  并重置 `_last_tick`；注释写明不允许省这一步。
- `petcore/ui/pet_manager.py::_collide_pair()`：先按圆链判是否真的重叠；确认撞上后，
  对探头中的一方 `_edge_probe.cancel("collision", restore=True)`（回到探头前的屏内 x、
  姿态复位直立），然后用新姿态重算一次分离。只是「靠近」不触发退出。
- 测试：`tests/test_petcore_p5.py` 新增 3 条——`set_velocity` 重锚、真实窗口 6 个事件循环
  不跳变、探头被撞后 `probe_active=False`/角度归零/身体贴回屏内；另一条 30 tick 逐帧
  位移 <120px 的跳变护栏。

**验证**

- 探针（offscreen，shenshen 0.5）：窗口在 (400,400) 收到 `set_velocity(-300,0)` 后内部
  坐标即 400,400（修复前是 0,0，下一 tick 直接跳到左上）；探头中的桌宠在
  `(-146,300)/45°` 被撞后变成 `(-106,235)/0°`、exposure 1.0、body.x=0。
- 全量门禁：`640 passed, 5 skipped`；`ruff check pet/ tests/ petcore/` 绿。

**未验证**

- 真实桌面下的手感（碰撞把宠物推开的速度、探头退出时机）需要实机确认。

---

## L016 · 2026-10-20 · petcore/net 传输层单测

**改动**

- 新增 `tests/test_petcore_net.py`（243 行，新增文件）：覆盖 `urlopen` 的「代理失败→直连」兜底与进程级固化、直连固化后只试一次、`reset_transport()` 复位、`HTTPError` 不重试、双路失败抛最后一次异常、自定义 `opener=` 不固化结论；`classify_http_status` / `http_error`（含 `Retry-After`）/ `classify_exception` / `describe` 的分类矩阵。33 条测试，纯标准库、不联网；autouse fixture 前后 `reset_transport()`。
- 未改 `petcore/net/*.py` 语义。

**行为说明**

- 需求里的「假 opener 工厂 + 断言 `force_direct()` 变 True」与产品口径冲突：只有 `opener is None`（走默认 `_opener`）才固化。因此兜底相关用例改为 `monkeypatch.setattr(petcore.net.http, "_opener", factory)` 走默认路径；自定义 `opener=` 不固化单独成一条。

**验证**

- `.venv/Scripts/python -m pytest tests/test_petcore_net.py -q` → `33 passed`。
- `.venv/Scripts/ruff check tests/test_petcore_net.py` → 绿。

**未验证 / 风险**

- `tests/test_petcore_architecture.py::test_no_network_stack_in_core` 仍红：守卫禁止全包 import `urllib`/`http`，而新增的 `petcore/net/` 正是唯一允许的联网出口，守卫未给 `net/` 豁免。与本次测试无关，属既有分支问题。

---

## L017 · 2026-10-20 · 待机掷骰、可调概率与手动播放菜单

**症状**：桌宠几乎一直待机，随机动作（random/ 89 个）从不触发，偶尔才见到转向或漫游。

**根因（真实素材探针）**：`PetWindow._on_finished()` 每次都先 `player.advance()`；
IDEL 素材是 `B_LOOP + loop=True`，`AnimationPlayer.advance()` 原样返回同一个 idle spec，
`_play_spec()` 又播一遍待机 ⇒ 永远到不了 `director.choose()`。主分支是「待机播完一圈
→ `_roll_next()` 掷骰」，掷骰链只在点击/拖拽/手动播动画结束后才会被走到。

**改动**

- `ui/pet_window.py`：`_on_finished()` 对 IDEL B_LOOP 不再走 `advance()`，圈末
  `_roll_next()`；新增 `_is_idle_dwell/_finish_action/_roll_next/_behavior_weights/_gap_active`。
  `animation_gap_seconds` 从「QTimer 停住等 gap」改为「gap 期间继续播待机、到点掷骰」，
  删掉 `_gap_timer/_gap_action/_gap_token`。同一 clip 重播只 `clip.start()` re-arm，不
  `stop()`。`play_animation()` 按 GraphType 映射动作类型（idle/turn/move/click/act），
  并先取消 gap。
- `engine/behavior.py`：新增 `DEFAULT_WEIGHTS=(0.30,0.10,0.40,0.20)`、`normalize_weights()`；
  `BehaviorDirector` 支持 `weights`/`weights_provider`，每次 `choose()` 读权重。
- `config.py`：新增 `anim_weight_idle/turn/act/move`（30/10/40/20，0–100）。
- `ui/settings/page_interaction.py`：「动画」卡片新增「自主行为概率」四个百分比；
  改控件即写 config，下一次掷骰生效。
- `ui/menu_actions.py`：「播放动画」按待机/转向/移动/点击回应/随机动作/事件分组，
  叶子播一次，播完回掷骰链。
- 测试：新增 `tests/test_petcore_playback.py`（10 条）；`tests/test_petcore_behavior.py`
  追加权重/归一化 5 条；`tests/test_petcore_settings.py` 的页数与搜索索引跟随 8 页。

**验证**

- `tests/test_petcore_*.py`：`442 passed`；全量门禁 `733 passed, 5 skipped`；ruff 绿。
- 真实素材 60s offscreen 探针（`playback_speed=2.0`）：9 次状态切换
  `idle 3 / act 3 / move 1 / turn 2`，随机动作「原地小跳」等实际播放（修复前只会 idle）。
- 掷骰分布（shenshen，2000 次）：idle 622 / turn 211 / act 774 / move 393 ≈ 30/10/40/20。

**未验证**

- 真实桌面下 WebMClip 的圈末软停/re-arm 是否完全不换代（探针为 offscreen）；
  gap 时长的手感需实机确认。

---

## L018 · 2026-10-20 · 事件动画与 play_event

**改动**

- `engine/enums.py`：新增 `GraphType.EVENT = "Event"`。
- `contracts/content.py`：`AnimationSpec.event_group: str = ""`。
- `content/legacy.py`：`events/` 映射为 EVENT/SINGLE，`events/balance/x.webm` 取
  `event_group="balance"`（此前整棵 events 树落进 DEFAULT，被当随机动作播）。
- `engine/catalog.py`：`specs_for_event()/event_groups()/event_names()`。
- `ui/pet_window.py`：`play_event(group, variant)`：名字（可带目录前缀）或排序索引，
  留空随机；按 act 播放，播完回掷骰链。
- 端口：`PresentationPort.play_event`、`PetHandle.play_event`；`_PresentationAdapter`
  与 `PetHandleImpl` 转发。

**验证**

- 真实角色包：`Default 89 / Event 6 / Touch_Body 5 / Move 4 / Idel 1 / Raised_Static 1`
  （修复前 Event 不存在，6 个余额动画混在 Default）。
- `event_groups() == ("balance",)`，`play_event("balance", 名字/0)` 均命中；
  `act()` 不再返回余额动画。测试随 `test_petcore_playback.py` 与 catalog/contracts 用例。

**未验证**

- 余额档位到动画名的映射仍由后续 account/余额 mod 决定；本批只提供语义入口。

---

## L019 · 2026-10-20 · core 联网 allowlist、API 能力与设置页、keyring 打包

**改动**

- 结构守卫（`tests/test_petcore_architecture.py`）：`test_no_network_stack_in_core`
  改为 allowlist（`net/`、`api/`、`account/` 之外仍禁网络库）；新增
  `test_mods_do_not_import_core_network_or_api`（builtin + examples 不得 import
  `petcore.net/api/account`）。L016 里记录的既有红灯由此收口。
- `petcore/net/`：`http.py`（移植主分支 `pet/http_util.py`：代理先试、传输失败改直连并
  固化、`HTTPError` 不重试）、`errors.py`（auth/rate_limit/network/timeout/protocol 五类）。
- `petcore/contracts/api.py`：`ApiMetadata/ApiRequest(repr 不含 key)/ApiPort`；
  `contracts/host.py` 的 `HostPorts` 新增 `api`。
- `petcore/api/`：`spec.py`（endpoint/服务校验）、`store.py`（`api.json` 原子写、
  坏文件备份、订阅、版本号）、`credentials.py`（keyring 惰性导入 + 内存兜底 +
  `persisted()` 回读）、`probe.py`（文本探测，不读响应体）。
- 设置页 `ui/settings/page_api.py`（「API 与账户」）：服务列表/表单/密钥/测试连接
  （QThreadPool + 信号回主线程）；`settings/dialog.py` 侧边栏 7→8 页；菜单
  「工具与帮助 → API 与账户」+ `coverage.py` 登记。
- `ui/ports.py`：`CoreApiPort`（metadata/resolve/subscribe/open_settings），
  `build_ports()` 注入 `api` 与 `credentials`；`CoreHost` 持有共享的 `ApiStore`/
  `KeyringCredentials`。
- `ui/settings/dialog.py`：`_save_pages()` 改为返回布尔——任一页面 `confirm_save()`
  显式返回 `False`（API 表单校验失败）时弹提示并**不关闭**设置窗口，不再静默丢弃输入。
- 依赖与打包：`.venv` 安装 `keyring 25.7.0`（`requirements.txt` 已声明）；构建脚本补
  `--hidden-import keyring.backends.Windows`、`--collect-submodules keyring/win32ctypes`。
- 文档：SPEC §3/§4（规则 18–21）/§10、AGENTS 红线、ROADMAP §16、ANIMATION-BACKLOG、
  ARCHITECTURE 分层、README；`petcore/AGENTS.md` 侧边栏页数同步。

**验证**

- `tests/test_petcore_net.py` 34 条、`tests/test_petcore_api.py` 41 条全绿；全量
  `733 passed, 5 skipped`；ruff 绿；`petcore --check` 退出码 0。
- 真实 Windows 钥匙串回读：`available=True`、`set→get→persisted=True→delete→None`。
- `api.json` 探针：只含 base_url/model/timeout 等服务字段；`ApiRequest.resolve` 能取到
  9 位密钥但 `repr` 不含密钥。
- offscreen 播放探针见 L017（不是本条的 API 证据，单独列出）。

**未验证 / 风险**

- 打包已重出：`dist/dsh-pet-core-setup.exe` 185,100,188 字节，主 exe Subsystem=2；
  `--check` 退出码 0；冻结包 PYZ 内已核对 `keyring.backends.Windows` 与
  `win32ctypes.pywin32.win32cred`。
- 仍未验证：打包版在真实桌面里实际读写钥匙串；真实 HTTPS 端点与自签握手。
- 真实 HTTPS 端点（如 DeepSeek）与 `verify_ssl=False` 的自签握手未端到端验证；
  设置页嵌入设置对话框后的搜索/Enter/取消回滚只有页面级与对话框级测试。

---

## L020 · 2026-10-21 · 探头击飞旋转与飞行接管态

**症状**：探头状态下被撞飞没有整帧旋转；击飞到稳定前会切到别的动画；稳定前点击桌宠会出现两个位置的桌宠在闪。

**根因（对照主分支）**

1. `arm_throw_egg()` 只在 `MotionController.begin_throw()` 且 `probe_active` 时调用；探头一被拖拽
   `edge_probe.on_drag_started()` 先 `cancel("drag_away")`，松手时 `probe_active` 已 False。
   主分支的授权口是碰撞 `edge_probe.cancel("collision_throw")`（`pet/edge_probe.py:283-287`），
   petcore 的 `_collide_pair()` 只 cancel、没有 arm。
2. 主分支把拖拽/飞行当接管态：不掷骰、点击返回 False、`_effects_filter_switch` 只允许
   idle/turn。petcore 的 `_on_finished()` 不看 `motion.thrown`、`_on_click()` 不看飞行态、
   `_play_spec()` 没有素材闸门。

**改动**

- `ui/pet_manager.py`：碰撞确认圆链重叠后，先对探头窗口 `effects.arm_throw_egg()`，再
  `edge_probe.cancel("collision", restore=True)`；低速碰撞没进入抛掷时立即 `end_throw_egg()`。
- `ui/motion.py`：删掉 `_throw_egg_armed` 单一来源；`_tick_throw()` 只在
  `effects.throw_egg_active` 时更新角度；`stop()` 无条件回正；进入 `thrown` 时回调
  `window._on_thrown()`（碰撞抛掷也绑飞行/拖拽素材）。
- `ui/edge_probe.py` / `ui/pet_window.py`：`on_drag_started()` 返回「拖拽前确实在探头」，
  松手抛掷时据此授权击飞旋转（拖出去甩飞也能触发；不只碰撞）。
- `ui/pet_window.py`：
  - `_play_spec()` 加 `_effects_lock_active()` 闸门：探头/彩蛋激活时非 idle/turn 一律降级待机，
    且不翻朝向；
  - `_on_finished()` 在 `motion.thrown` 时只 re-arm 当前素材、不掷骰；
  - `_on_click()` 在 `motion.thrown` / 彩蛋激活时直接返回；
  - `_play_throw_animation()` 回退顺序 RAISED_DYNAMIC → RAISED_STATIC → idle；
  - 新增 `_on_thrown()`（停 gap/移动计划、绑飞行素材）。

**验证**

- 新增 5 条用例（`tests/test_petcore_playback.py`）：探头只播 idle/turn 且不翻朝向、
  彩蛋激活时 act 降级、thrown 圈末不掷骰且 re-arm、飞行中点击不改素材、碰撞后
  `throw_egg_active=True` 且角度 90°、`stop()` 后归零。
- 全量：`775 passed, 5 skipped`；ruff 绿；`petcore --check` 退出码 0。

**打包/图标**

- `-Clean -Installer` 重出：`dist/dsh-pet-core-setup.exe` 185,740,254 字节；
  `ExtractAssociatedIcon` 取 setup 与主 exe 图标均为鲸鱼娘；主 exe `--check` 退出码 0，
  `mod_dirs` 含 `<安装目录>/mods`。

**未验证**

- 真实桌面手感：碰撞撞飞的速度阈值、旋转跟随的观感；offscreen 只到状态与角度。

---

## L021 · 2026-10-21 · 安装器图标/扩展安装位置与扩展管理重排

**改动**

- `packaging/petcore.iss`：新增 `SetupIconFile=..\assets\icon.ico`、
  `UninstallDisplayIcon={app}\dsh-pet-core.exe`；5 个随附扩展的 `DestDir` 由
  `{userappdata}\dsh-pet-core\mods\<id>` 改为 `{app}\mods\<id>`（`.trusted` 同目录）。
- `scripts/build_petcore.ps1`：PyInstaller 加 `--icon assets/icon.ico`。
- `petcore/paths.py`：新增 `is_frozen/install_root/install_mods_dir/user_mods_dirs`；
  `mods_dirs()` 在冻结包中纳入 `{app}/mods`。
- `petcore/mods/loader.py`：feature 的「用户 mod 根」= 数据目录 + 安装目录；
  `.trusted` 逐包授权不变。
- `petcore/ui/app.py`：加载 feature 的 allowed roots 同步为 `paths.user_mods_dirs()`。
- `petcore/ui/settings/page_mods.py`：加「全部/基础/加装」过滤；列表与详情优先中文名；
  `.trusted` 包禁用卸载并提示「随安装程序卸载」。
- `petcore/ui/settings/page_extensions.py`：横向页内标签改为**左侧竖向导航**
  （`#extensionsNav`，基础/加装分组，独立滚动）+ 右侧 `QStackedWidget`；`tabs` 保留为
  兼容门面（`labels/currentKey/setCurrentKey`）。
- `petcore/mods/manifest.py` + `contracts/contributions.py` + `mods/feature.py`：
  `name_zh` 字段与 `SettingsPageSpec.owner/label/group`；13 个内置/示例 `mod.json` 补中文名。

**验证**

- 新增 `tests/test_petcore_installer.py`（4 条）：setup 含鲸鱼娘图标、模组路径不含
  `{userappdata}` 且都在 `{app}\mods`、frozen 模拟下 `install_mods_dir()` 生效、
  安装目录 `.trusted` feature 在全局开关关闭时仍加载。
- 新增 `tests/test_petcore_extensions_nav.py`（14 条）：分组/中文名/过滤/兼容门面/卸载禁用。
- 全量：`775 passed, 5 skipped`；ruff 绿；`petcore --check` 退出码 0。

**未验证**

- 真实安装到自定义目录（含 Program Files 权限）与卸载清理未跑；仅做路径/加载逻辑测试。

---

## L022 · 2026-10-21 · 彩蛋图片与点击音效包

**改动**

- `petcore/ui/easter_egg.py`：`EasterEggController` + 无边框置顶弹窗；目录默认
  `assets/big_blue_fat_fish`（24 张），点击/Esc 关闭，连续打开按 24px 错位。
- `petcore/ui/pet_window.py`：`show_easter_egg()`；初始化 `EasterEggController`，
  `shutdown()` 统一关闭。
- 菜单「工具与帮助 → 彩蛋图片」`easter_egg` + `coverage.py` 登记；设置 →「互动与物理」
  新增「彩蛋」卡片（开关/标题/目录/清空/预览）。
- `petcore/media/click_sound.py`：`click_sound_pack` 解析（builtin default/duck、
  自定义文件/文件夹）与随机选择；duck 的 `Ya1/Ya2.mp3` 用 imageio-ffmpeg 转为
  44.1kHz/16-bit 单声道 wav（0.238s / 0.108s）。
- `petcore/media/sound.py`：wav 继续 `QSoundEffect`；非 wav 增加 `QMediaPlayer +
  QAudioOutput` 缓存兜底。
- `petcore/ui/pet_window.py`：点击/碰边/碰撞音效统一走 `click_sound_pack` 随机候选；
  `_warm_interaction_assets()` 预热全部候选。
- 设置页「点击反馈」加「音效音源」下拉 + 路径 + 选择文件/文件夹 + 试听。

**验证**

- 新增 `tests/test_petcore_click_sound.py`（10 条）与 `tests/test_petcore_easter_egg.py`（6 条）。
- 真实资产探针：`duck` 候选 `Ya1.wav/Ya2.wav`；`EasterEggController` 在真实
  `assets/big_blue_fat_fish` 上找到 24 张图并成功弹窗。
- 全量：`775 passed, 5 skipped`；ruff 绿。

**未验证**

- 真实声卡试听 duck/自定义 mp3（测试与 conftest 静音）；弹窗在多屏/真实主题下的层级。

## L023 · 2026-10-21 · P8 多宠推动、气泡跟随、设置重组与打包回归

**改动**

- **多宠碰撞/移动**：`pet_manager.py` 轻碰不再 `_cancel_move_plan()`、不再写速度；
  只有 `impact_speed >= HIT_FEEDBACK_MIN_SPEED` 才 `motion.set_velocity()`（切 thrown）。
  分离后按实际位移 `shift_move_plan(dx,dy)` 继续漫游；探头宠物轻碰时按
  `static=True`（无限质量）处理，只推开对方，真撞击才 `arm_throw_egg()` +
  `cancel("collision")`。`pet_window.py` 新增 `shift_move_plan/abort_move_plan`。
- **子宠退出**：`quit_from_menu()`：主宠退应用，子宠只 `PetManager.close_slot()`；
  菜单文案子宠为「退出这只」。
- **气泡**：`bubble.py` 重写，新增 `reposition()` 与 `show_image()`；`PetWindow.moveEvent`
  同帧合并后跟随，`set_scale()` 后重排。彩蛋 `show_easter_egg()` 默认进气泡，
  `easter_egg_display=window` 才用独立弹窗。`config.py` 新增该键。
- **彩蛋菜单行**：`easter_egg_entry.py` 27px 头像 + 标题 + 「请点击」；`MenuItem.builder`
  支持 `QWidgetAction`。
- **菜单模板打包回归**：`menu_layout.py` 新增 `BUILTIN_DEFAULT_LAYOUT` /
  `load_default_with_source()` / `merge_user_layout()`；`app.py` 把合并结果落盘；
  `cli.py --check` 输出 `menu_template`；`build_petcore.ps1` 补
  `--add-data petcore/menu_templates`。根因是旧产物 `_internal/petcore/` 只有
  `builtin/`，旧 `menu_layout` 无模板可合并，右键缺「播放动画/彩蛋图片」。
- **安装向导路径**：`petcore.iss` 加 `DisableDirPage=no`、`UsePreviousAppDir=yes`、
  `DefaultDirName={code:GetDefaultDir}`，`[Code]` 读卸载键 `InstallLocation`
  预选旧路径。
- **设置 IA**：`SettingsPage.tab()/embed_page()` 页内分页基础设施；
  「互动与物理」拆 8 页（点击/点击台词/自言自语/拖拽/碰撞/动画/彩蛋/免打扰），
  「菜单」拆菜单编排/快捷启动，「关于与诊断」拆版本诊断/链接/网络/回收内存。
- **Core 内置特性**：`CORE_FEATURE_IDS` + `SettingsPageSpec.host_page`；7 个内置
  feature 归 core，设置页内嵌到对应 Core 页，不再进扩展导航。
- **扩展管理**：导航顺序 扩展管理 → 基础扩展 → 加装扩展，组头可折叠；
  setup 的 `.trusted` 与用户导入都归加装；Core 内置项标「已并入 Core」并禁用启停/卸载。
- **文档**：新增 `docs/PETCORE-MAIN-PARITY-BACKLOG.md`；更新 SPEC/ROADMAP/
  ARCHITECTURE/MOD-FORMAT/INDEX/README/petcore README/AGENTS。

**验证**

- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **823 passed, 5 skipped**。
- `ruff check pet/ tests/ petcore/` → 全绿。
- `.venv/Scripts/python -m petcore --check` → exit 0，`menu_template=json`，
  `menu_layout_diagnostics=[]`。
- 真实旧 `menu_layout` 合并探针：补回 `animations_hub`、`playback_speed`、
  `drag_physics`、`spawn_pet`、`golden_spin`、`tools_help`（含 `easter_egg`）。
- 模板缺失模拟：`menu_template=builtin`，菜单仍完整；warning 只输出一次。
- 性能探针（offscreen）：`collide()` 6.9µs/对、`bubble.reposition` no-op 1.4µs、
  `load_default+resolve` 282.8µs、QMenu(12 项) 271.4µs（见 P8 PR 报告）。
- Inno `ISCC.exe` 编译成功（72.890s）；`build_petcore.ps1 -Clean -Installer` 产物：
  setup **178,532,356 字节**，主 exe `Subsystem=2`，
  `_internal/petcore/menu_templates/petcore-default-v1.json` 存在，打包后 `--check`
  exit 0 且 `menu_template=json`。图标提取为鲸鱼娘（32×32 目视）。

**未验证**

- 真实桌面手感：多宠互推、探头被轻碰、气泡跟随拖拽/漫游、子宠单独退出。
- 安装向导每次显示路径页与重装预选旧路径（会真装机，未自动执行）。
- 真实声卡音效与多屏彩蛋层级。

**后续**

- P9 从账户/额度开始（`petcore/account/`），再进 worker/AI；差距清单见
  [`PETCORE-MAIN-PARITY-BACKLOG.md`](PETCORE-MAIN-PARITY-BACKLOG.md)。

## L024 · 2026-10-21 · P8.1 字号/彩蛋图片、菜单结构、弹弓与直播兼容

**改动**

- **字号/图片大小**：`ui_font_size`(10–18)、`bubble_text_scale`(50–300)、
  `easter_egg_image_scale`(50–300)、`self_talk_image_scale`(50–300)；
  `bubble.set_text_scale()/show_image(image_scale=)`；菜单/设置/彩蛋菜单行跟随字号。
- **自言自语配图**：`self_talk_image_chance`(默认 30)、`self_talk_image_dir`；
  `PresentationPort.show_image()`；设置页新增配图三行；出图失败回退文字。
  点击台词改 `say(force=True)`。
- **菜单结构**：`easter_egg` 第一项；`playback_speed` 默认隐藏；尾部固定
  `modern_settings → separator → quit`；新增幂等 `migrate_p8_menu()` 并在
  `CoreHost.reload_menu()` 写盘。
- **播放动画预览**：分类子菜单 `aboutToShow` 懒加载；新增
  `petcore/media/thumbnails.py`（帧序列/GIF/WebM 代表帧、LRU 128、磁盘缓存、2 线程）；
  随机动作按前缀分组；`menu_animation_icons` 可关。
- **弹弓右键**：`SlingshotController.suppress_until` + `PetWindow._suppress_context_menu`；
  瞄准/发射后 0.35s 内不构建右键菜单。
- **点击监听**：`InteractionAdapter.attach_window()/detach_window()`；`PetManager`
  在 spawn/restore 后补挂，子宠点击台词立即生效。
- **设置 X 保存**：`dialog._commit()`；`closeEvent` 保存关闭；取消/Esc 仍恢复快照。
- **直播捕获兼容**：`stream_capture_mode`；宠物窗口与气泡从 Tool 切普通顶层
  `Window`，`apply_stream_window()` 清 Win32 Tool/NoActivate 位；设置「外观与交互」
  新增开关；多宠每窗可捕获。
- **文档**：SPEC 规则 33–40 + §13、ROADMAP §19、AGENTS 新红线、
  parity backlog、PR 报告 P8.1。

**验证**

- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **875 passed, 5 skipped**。
- `ruff check pet/ tests/ petcore/` → 全绿；`petcore --check` exit 0，`menu_template=json`。
- 真实旧 config 副本迁移后：顶层第一项 `easter_egg`，播放速率隐藏，尾部
  `modern_settings/separator/quit`；动画分类展开前 0 项，展开后 1 项且图标非空。
- 缩略图实测：帧序列 18.2ms/张，WebM 668ms/张（后台 2 线程）。
- 打包：`-Clean -Installer` 见 PR 报告 §5.3。

**未验证**

- 真机目视：字号 10/18、气泡 300%、彩蛋图片 300% 与 DPI。
- OBS/直播姬真实捕获（需选 Windows 10 1903+）。
- 真实 WebM 角色首展开缩略图等待手感。
- 安装向导旧路径预选与卸载清理（会真装机）。

**后续**

- P9：账户/额度 → worker/AI；其余差距见 parity backlog。

## L025 · 2026-10-21 · P8.2 隐藏态气泡、配图合并、托盘菜单

**改动**

- **隐藏态不再冒泡**：`PetWindow.say()` / `show_image()` 先判 `isVisible()`；
  `set_visible(False)` 收起气泡。`_PresentationAdapter._window()` 优先选可见桌宠，
  避免自言自语/提醒打到隐藏窗口上。
- **配图设置合并**：「互动与物理 → 彩蛋与配图」同时收纳彩蛋图片（目录/大小/标题/
  显示方式）与自言自语配图（目录/大小/出图概率）；`fun.self-talk` 设置页只保留
  节奏与候选台词，避免两个入口互相覆盖。
- **托盘菜单**：新增 `CoreHost.build_tray_menu()`：显示/隐藏桌宠、显示全部/隐藏全部
  （多宠时）、桌宠设置、打开数据目录、重新加载扩展、逐宠「显示/隐藏、回到右下角、
  退出这只」、退出。`TrayIcon` 左键/双击切换显示；菜单替换延迟到下一事件循环，
  旧菜单延后释放，避免在菜单动作执行中销毁菜单。
- 文档：SPEC §13、AGENTS 隐藏态/托盘/配图规则、本 log、P8.1 PR 第二轮改进。

**验证**

- `pytest tests/test_petcore_*.py tests/test_architecture.py -q` → **598 passed**。
- 新增 `tests/test_petcore_tray.py`（3 条：隐藏后菜单显示「显示桌宠」并能唤回、
  可见时「隐藏桌宠」、逐宠子菜单与退出）与隐藏态气泡测试。
- `ruff check` 相关文件全绿；最终门禁 `879 passed, 5 skipped`。
- 重打包：`dist/dsh-pet-core-setup.exe` **185,805,307 字节**（ISCC 99.860s），
  主 exe `Subsystem=2`，打包后 `--check` exit 0、`menu_template=json`。

**未验证**

- 真实 Windows 托盘单击/右键与菜单替换的实机手感（offscreen 只验证对象与动作）。
- 隐藏态下各 mod 的自定义气泡是否都走 presentation 端口（第三方导入包需自查）。

**后续**

- 重打包安装包并做一次托盘/隐藏态实机验收。

## L026 · 2026-10-21 · P8.3 托盘菜单、自语/点击出图

**改动**

- **托盘右键菜单**：`TrayIcon` 收到 `Context` 不再 `refresh()`（原先会在 Qt 正要
  弹出时替换菜单，导致什么都不显示）；托盘菜单改为**原地重建动作**
  （`QMenu.aboutToShow` → `CoreHost.populate_tray_menu()`），不再替换 context menu；
  QSystemTrayIcon 父对象改为 None，避免桌宠窗口隐藏/销毁影响托盘。
- **自语/点击出图**：新增 `petcore/media/talk_images.py`（目录解析、可读图过滤、
  `pick_choice()` 先决定出图/出文字、概率/大小读取）。`fun.self-talk` 与
  `fun.click-talk` 共用；出图失败回退文字；`_speak()` 用 try/finally 保证任何异常
  后仍排下一次；日志记录 `kind/dir/images/shown`。
- **诊断**：`--check` 新增 `self_talk_images`（目录、文件数、可读图数、内置目录），
  可在安装后的 exe 上直接验证素材与 Qt 图片插件是否正常；feature 加载诊断写入
  `petcore.log`。
- **设置**：「彩蛋与配图」新增「当前目录」只读信息与「预览配图」按钮；`PetWindow`
  在 `show_image()` 返回 True 后再检查气泡可见性，不可见则回退文字。
- 文档：SPEC/AGENTS 规则、P8.1 PR「第三轮改进」。

**验证**

- `pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **887 passed, 5 skipped**；ruff 全绿。
- 新增/更新测试：自语 100% 出图、坏目录回退内置、异常后仍排下一次、点击台词出图、
  托盘 Context 不替换菜单、`--check` 图片字段。
- 源码探针（真实 config 副本）：chance=100 出 160×160 图片；坏目录回退内置仍出图；
  点击出图；托盘隐藏后 `aboutToShow` 首项变「显示桌宠」且能唤回。
- 打包后 `dist/dsh-pet-core/dsh-pet-core.exe --check`：`self_talk_images.readable=24`
  （内置目录 24 张全部可读），说明安装包素材路径与 Qt 图片插件正常；
  setup **185,797,398 字节**（ISCC 100.859s），主 exe `Subsystem=2`。

**未验证**

- 真实 Windows 托盘右键弹出与菜单动作（offscreen 只验证对象/信号）。
- 安装后 `--check` 的 `self_talk_images.readable` 是否仍为 24（本轮构建后实测）。

**后续**

- 若安装包 `readable=0`，说明是 Qt 图片插件/打包路径问题，按 `--check` 输出继续定位。

## L027 · 2026-10-21 · P8.4 鼠标穿透归位托盘、彩蛋/配图高清

**改动**

- **右键菜单摘掉「点击穿透」**：`menu_templates/petcore-default-v1.json` 与
  `menu_layout.BUILTIN_DEFAULT_LAYOUT` 删除 `click_through`；`menu_actions.core_items`
  与 `settings/coverage.py` 同步移除；新增 `migrate_p9_menu()`（任意层级摘除该项 +
  清理子菜单多余分割线，幂等），`CoreHost.reload_menu()` 串行跑 p8 → p9 迁移。
- **托盘菜单接管**：`populate_tray_menu()` 新增可勾选「鼠标穿透」（紧跟显示/隐藏），
  `CoreHost.all_click_through()` / `set_all_click_through()` 一次作用到所有桌宠；
  开启后主宠气泡提示「已开启鼠标穿透，可从托盘菜单关闭」；不在托盘动作里
  `refresh()`（菜单弹出期间 `clear()` 会删掉正在发信号的 QAction），勾选态由下一次
  `aboutToShow` 重建刷新。设置页「外观与交互 → 点击穿透」保留为第二入口。
  注意 `PetWindow.say()` 只接受 `(text, duration_ms)`，没有 `force`（提示别照抄
  feature 端口的 `say(force=True)`）。
- **图片装载新模块** `petcore/media/images.py`：`sanitize_dpr` / `screen_dpr` /
  `physical_side` / `scale_pixmap` / `load_pixmap` / `logical_size`。规则＝逻辑上限 ×
  屏幕 DPR = 物理解码尺寸，pixmap 写回 DPR；小图按 DPR 预放大以保持逻辑尺寸。
- **彩蛋弹窗**：`load_scaled_pixmap(path, max_side, dpr)` 改走新模块；
  `EasterEggPopup(..., dpr=)` 记录 `device_pixel_ratio`，图片 label 与窗口尺寸改用
  逻辑尺寸；`EasterEggController.show()` 传宠物所在屏的 DPR。
- **气泡配图**：`_scaled_pixmap(image, max_side, dpr)`、`show_image(..., dpr=)`；
  `image_label` 尺寸用 `logical_size()`；`PetWindow.show_image()` 传
  `screen_dpr(self)`。
- **菜单头像**：`easter_egg_entry._round_pixmap(pixmap, dpr)` 物理边长 27×DPR，
  `avatar_pixmap()` 按 DPR 预缩放后裁圆。
- **气泡同图层**：`SpeechBubble` 新增 `_window_flags()` / `_apply_window_flags()` /
  `set_host_on_top()`（默认置顶），并补 `WindowDoesNotAcceptFocus`；
  `PetWindow._apply_flags()` 调 `bubble.set_host_on_top(self.always_on_top)`；
  `EasterEggPopup(..., on_top=)` 跟随宿主置顶开关。修「图片气泡和桌宠不在一个图层」
  —— 桌宠默认置顶而气泡不是，图片气泡比文字气泡大、会压到桌宠身上就露馅。
  同主分支 `pet/speech_bubble.set_host_on_top`。
- 测试：新增 `tests/test_petcore_images.py`（7 条：DPR 兜底、物理上限、大图/小图、
  已有 pixmap、弹窗逻辑尺寸、气泡逻辑尺寸）；`test_petcore_tray.py` 增加托盘穿透
  一次作用全部桌宠；`test_petcore_menu_layout.py` 增加 p9 迁移幂等与模板不含该项。

**行为变化与理由**

- 主分支 README 一直写「鼠标穿透从托盘菜单关闭」：穿透开启后右键菜单本身点不到，
  唯一稳定的恢复入口只有托盘。放进右键菜单 = 用户开了就回不来。
- 「彩蛋图发虚」的根因不是源图不够大，而是旧路径把图缩到 520/320 **逻辑**像素、
  pixmap DPR=1，再交给 QLabel；1.5 倍缩放的屏幕上 QLabel 又要放大到 780/480 物理
  像素 = 两次重采样。新路径直接解码到物理像素，QLabel 1:1 贴图。
- 弹窗逻辑边长仍由 `clamp_popup_side()` 决定（520 × 用户百分比，280–1200），
  不改变用户已经调好的显示大小；本次只改清晰度。

**验证**

- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **897 passed, 5 skipped in 39.09s**；`ruff check pet/ tests/ petcore/` 全绿。
- 锐度实测（offscreen + `QT_SCALE_FACTOR=1.5`，`assets/big_blue_fat_fish/big_blue_fat_fish.jpg`，
  弹窗整体 grab 816×900）：旧路径（dpr=1）梯度能量 **10.99**，新路径（dpr=1.5）
  **16.37**，+49%。
- 真实机器屏幕探针：`TM140VDXP02 geom 1280×800 dpr 1.5 logicalDpi 96`——本机就是
  1.5 倍缩放，旧路径必然发虚。
- 源码探针（真实 config 副本 + `QT_SCALE_FACTOR=1.5`，模拟本机 1.5 倍缩放）：
  - 旧布局里带 `click_through` → 启动迁移后配置与注册表都不再含该项；
  - 托盘菜单可勾选「鼠标穿透」：触发后 `all_click_through=True`，桌宠气泡
    「已开启鼠标穿透，可从托盘菜单关闭」；重开菜单为勾选态；再触发关闭并提示；
  - 气泡配图：物理 `480×480`、DPR 1.5、label 逻辑 `336×336`（320 + 2×8）；
  - 彩蛋弹窗：窗口 `544×600`、图片 label 逻辑 `520×520`、pixmap 物理 `780×780`、
    DPR 1.5、`popup.device_pixel_ratio=1.5`；
  - 图层：桌宠 `always_on_top=True` 时气泡与彩蛋窗都带 `WindowStaysOnTopHint`，
    关掉置顶后两者同步失去（`test_bubble_keeps_the_pet_layer` /
    `test_popup_follows_the_host_topmost_flag`），源码探针输出
    `pet top True bubble top True` → `after off: pet False bubble False` →
    `after on : pet True bubble True`。

- 打包（增量，ISCC 56.234s）：`dist/dsh-pet-core-setup.exe` **185,809,452 字节**；
  主 exe `Subsystem=2`；`--check` exit 0、`menu_template=json`、
  `self_talk_images.readable=24`；包内模板已无 `click_through`；直接读 PYZ 确认
  `petcore.media.images`、`migrate_p9_menu`、`set_host_on_top`、
  `set_all_click_through` 与新提示文案都进包。
- 全量门禁：**900 passed, 5 skipped**；ruff 全绿。

**未验证**

- 真实桌面（非 offscreen）弹窗/气泡的肉眼观感，以及真实系统托盘勾选状态。
- 跨屏 DPR 不同时，已经显示中的气泡/弹窗不会立刻按新屏重解码（下次出图才生效）。

**后续**

- 需要时监听 `QWindow.screenChanged`，在跨屏后按新 DPR 重新装载当前图片。
## L028 · 2026-10-22 · P0 主分支对齐审查与迁移契约冻结

**改动**

- 新增 `docs/PETCORE-FUNCTION-MATRIX-2026-10-22.md`，逐项对照主分支 v4.3.4 的用户功能域，
  标记已对齐、部分、未做、有意差异和目标阶段。
- 新增 `docs/PETCORE-HANDOFF-PLAN-2026-10-22.md`，把 P0–P6 拆成可交接阶段，固定依赖、
  禁止事项、验收和本地提交标题。
- 新增本审查报告，记录当前 petcore/架构/报告/CI 门禁结果和真实环境限制。
- 更新 SPEC、ROADMAP、MAIN-PARITY-BACKLOG、ARCHITECTURE，冻结每宠配置作用域、WorkerHost、
  迁移/回滚、Core/mod 边界、默认扩展和发布切换门。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest <test_petcore 文件列表> -q`
  → `603 passed`。
- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest <petcore + guards> -q`
  → `900 passed, 5 skipped`。
- `.venv/Scripts/ruff check pet/ tests/ petcore/` → `All checks passed`。
- `.venv/Scripts/python -m petcore --check` → exit 0。

**未验证**

- 本阶段只改文档，没有改变运行时行为；真实双屏、安装器 E2E、非 Windows 窗口和完整大素材
  导入继续留给 P1–P6 的实机阶段。
---

## L029 · 2026-10-22 · P1 每宠配置作用域与基础迁移

**改动**

- `ScopedConfig` 路由全局键与当前宠物键；设置窗口绑定当前窗口并保存到正确配置文件。
- `CoreHost._apply_live_to()` 不再把主宠的角色、缩放、动画、物理和台词覆盖到所有子宠；
  `PetManager` 只同步真正全局键。
- 点击台词、自言自语按具体宠物读取配置；新增宠物生命周期钩子收口 timer。
- 旧 standalone 配置和 slot 档案迁移到新目录，先写 `migration-backup/`，不修改旧源。
- 新增配置作用域、设置窗口和迁移回归测试。

**验证**

- petcore：`608 passed`；petcore + 架构/报告/CI 守卫：`907 passed, 5 skipped`。
- ruff：通过；`python -m petcore --check`：exit 0。
- 作用域性能：get 0.14 µs/op（n=50,000），set 12.75 µs/op（n=5,000），snapshot 34.08 µs/op（n=500）。

**未完成**

- 会话、待办独立文件和 API/凭据引用需要对应业务消费者，留到 P3/P4；真实双屏和安装器
  E2E 留到 P5/P6。
---

## L030 · 2026-10-22 · P2 WorkerHost/离线扩展/角色导入

**改动**

- 新增 `petcore/platform/worker.py`，提供真实子进程 WorkerHost/WorkerSession、JSONL READY、
  配置推送、取消、错误回调、owner 替换、心跳超时和有界关闭。
- `CoreHost` 持有 WorkerHost，`HostPorts.worker` 注入；退出时统一收口 worker。
- 设置常规页增加角色目录导入；旧素材 Graph 映射补齐 Touch_Head/Say/Sleep/StartUP/Work/Raised。
- 安装器 5 个官方离线 feature 默认选中，README 与安装器测试同步。
  （**L034 起已回退为默认不勾选**：该默认值与「不勾选就真不装」的用户口径冲突。）

**验证**

- Worker/角色/安装器/架构：`21 passed in 1.54s`。
- petcore + 架构/报告/CI：`915 passed, 5 skipped in 27.15s`。
- ruff：通过。

**未完成**

- 业务 worker、旧 `pet` 媒体后端解耦、真实安装升级卸载和声卡/双屏人工验收留给后续阶段。
---

## L031 · 2026-10-22 · P3 Core 账户/余额基础

**改动**

- 新增 `petcore/account/AccountService` 与 `BalanceResult`：服务协议校验、钥匙串读取、
  DeepSeek 余额解析、多币种选择、30 秒内存缓存和稳定错误分类。
- `ApiPort` 增加 `fetch_balance()`，CoreApiPort 转发到账户服务；CoreHost 持有进程级服务。
- 新增账户/API/net/架构回归测试，响应体和密钥不进入日志。

**验证**

- `pytest test_petcore_account.py test_petcore_api.py test_petcore_net.py test_petcore_architecture.py -q`
  → `84 passed in 1.89s`。
- `ruff check petcore tests/test_petcore_account.py` → 通过。

**未完成**

- 余额菜单、自动刷新、档位动画、灵动岛展示和真实远程账户请求留给后续 P3 UI/worker 阶段。

---

## L032 · 2026-10-22 · P3 每宠会话存储接缝

**改动**

- 新增 `petcore/chat/SessionStore` 和 `ChatSession`，按 slot/角色隔离目录，限制消息数量和
  单条长度，原子写入，拒绝路径逃逸。
- 扩展 worker 协议的 request/delta/result/done 常量，并为 WorkerSession 增加 request 接缝。

**验证**

- `pytest tests/test_petcore_sessions.py` → `3 passed in 0.83s`。
- `ruff check pet/ tests/ petcore/` → 通过。

**未完成**

- 会话尚未接入 AI worker 或聊天 UI；业务接入继续属于 P3 后续。

---

## L033 · 2026-10-22 · 插件市场 v1（索引/下载/安装/回滚/UI/CLI）

**改动**

- 新增 `petcore/market/`：索引模型与状态、ETag + 磁盘缓存的多源读取、大小/SHA-256 校验、
  `.part` 续传编排、staging → 备份 → 原子安装、`market-lock.json`、回滚与 CLI。
- 新增 `petcore/net/market.py`：索引 GET（含 GitHub Contents API base64）与 Range 下载，
  复用 `net/http.urlopen` 的「系统代理优先、失败改直连」。
- `petcore/mods/install.py` 暴露 `open_pack()` 供市场复用解包；`petcore/cli.py` 接入
  `petcore market list/show/install/update/rollback/doctor`。
- 新增设置页 `page_market.py`，注册到「扩展管理」左导航（顺序：扩展管理 → 插件市场）；
  新增全局键 `market_index_url`（默认空 = 官方索引），feature 安装仍受 `allow_feature_mods`。
- 文档：新增 `PETCORE-MARKET.md` 与 `market-index.schema.json`，更新 INDEX / ROADMAP /
  MOD-FORMAT §6.2 / Phase 4 设计文档指针。

**文件（`git diff --numstat` + 新增行数）**

| 文件 | 变化 |
|---|---|
| `petcore/market/{__init__,errors,verify,download,source,model,install,cli}.py` | 新增 1730 行 |
| `petcore/net/market.py` | 新增 178 行 |
| `petcore/ui/settings/page_market.py` | 新增 536 行 |
| `petcore/ui/settings/page_extensions.py` | +5 |
| `petcore/cli.py` | +18 |
| `petcore/config.py` | +2 |
| `petcore/mods/install.py` | +7 |
| `docs/{PETCORE-MARKET.md,market-index.schema.json}` | 新增 283 行 |
| `docs/INDEX.md` / `PETCORE-MOD-FORMAT.md` / `PETCORE-ROADMAP.md` / Phase 4 文档 | +28 / −1 |
| `petcore/AGENTS.md` | +5 / −2（导航顺序与市场边界） |
| `tests/test_petcore_market_{model,source,net,install,cli,ui}.py` | 新增 1266 行 |
| `tests/test_petcore_extensions_nav.py` | +26 / −16（导航新增「插件市场」契约） |
| `docs/PETCORE-LOG.md` / `PETCORE-LOG-INDEX.md` | +50 / +1（L033） |

**验证**

- `pytest tests/test_petcore_market*.py -q` → `53 passed in 24.90s`。
- `pytest tests/test_petcore_*.py tests/test_architecture.py -q` → `689 passed in 56.23s`。
- `ruff check pet/ tests/ petcore/` → 通过；`python -m petcore --check` → `diagnostics: []`。
- 实测（`.scratch/market-bench.py`，本机 Win11 / Py3.12.10）：500 包索引解析中位
  **12.4 ms**、峰值 **1.9 MB**；索引冷读 18.8 ms、内存命中 <0.1 ms；1 MB artifact
  下载 31.8 ms、SHA-256 1.15 ms、安装 31.2 ms；50 包列表首次刷新 8.6 ms、重建 0.49 ms。
- 真实 `windows` 平台截图（`.scratch/market-page-real.png`）：状态标签、可更新/阻止、
  feature 与索引源设置均正常渲染；本地 HTTP 端到端覆盖安装/更新/回滚/离线缓存。
- 全量 pytest：`9092 passed / 18 skipped / 2 failed`（21m32s）；两条失败均为测试顺序/
  负载问题（见报告 §五.4），修复 palette 泄漏后相关两族 `178 passed / 1 skipped`。

**未完成**

- `MerZlin/dsh-pet-extensions` 索引仓库尚未创建，未对真实 GitHub raw 做端到端；
- 数字签名、CDN/OSS 镜像、npm 通道（只保留 URL 层接口）均按计划留到后续。

---

## L034 · 2026-10-22 · 官方扩展恢复「默认不勾选」

**改动**

- `packaging/petcore.iss`：5 个 `mod_*` 任务加 `Flags: unchecked`，注释改为
  「默认不勾选；勾选才写入安装目录，不勾选完全不落盘」。
- `tests/test_petcore_installer.py`：`test_official_feature_tasks_are_default_selected`
  → `test_official_feature_tasks_are_opt_in`，断言由「不得出现 `Flags: unchecked`」
  改为「每个任务都必须有」。
- `examples/petcore-mods/README.md`：措辞回到「可勾选项（默认不勾选）」；顺带修正
  安装位置（`%APPDATA%\dsh-pet-core\mods\<id>` → `{app}\mods\<id>`，与 iss 一致）。
- 口径同步：`PETCORE-FUNCTION-MATRIX`、`PETCORE-HANDOFF-PLAN`、`PETCORE-SPEC` §14、
  `PETCORE-ROADMAP` §20、`PETCORE-MAIN-PARITY-BACKLOG`、`petcore/AGENTS.md` 全部改成
  「可选安装（默认不勾）」。
- `docs/PR-REPORT-PETCORE-P2-WORKER-OFFLINE-2026-10-22.md` 追加修正章节。

**理由**

用户最初口径是「setup 里可勾选，不勾选就真不会安装到本地」；P2 把默认值改成了勾选，
功能上仍可选、但默认行为反了。恢复默认不勾选，勾选后才写 `{app}\mods\<id>` 与 `.trusted`。

**验证**

- `pytest tests/test_petcore_installer.py -q` → 7 passed。
- `pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q` → **985 passed**。
- `ruff check pet/ tests/ petcore/` → 全绿。
- `python -m petcore --check` → 退出 0。
- 重新出包（增量 `-Installer`，ISCC 完成后）：`dist/dsh-pet-core-setup.exe`
  **192,675,082 字节**；主 exe `Subsystem=2`；打包后 `--check` exit 0、
  `menu_template=json`、`diagnostics=[]`、`self_talk_images.readable=24`；
  冻结包内 `market --offline list` / `market doctor` 均可运行（doctor 对未创建的
  索引仓库返回 HTTP 404 诊断，属预期）。

**未验证**

- 安装向导里 5 个勾选框的**实际初始状态**尚未用截图确认（iss `Flags: unchecked`
  是 Inno 文档语义，测试只断言源码文本）。下次安装时人工看一眼。

---

## L035 · 2026-10-22 · 阶段编号统一：历史批次 H1–H8.4 vs 交付阶段 P0–P6

**改动**

- `docs/PETCORE-ROADMAP.md`：新增 §0「编号约定」与换算表；§3、§6–§19 的标题与 §2
  批次表由 `P1-A…P8.4` 改名为 `H1-A…H8.4`；§20 的 `P0–P6` 保持不变。
- `docs/PETCORE-SPEC.md`：§10–§14 标题改 `H6/H7/H8/H8.1/H8.4`，并在 §10 前加一行
  说明「历史批次 vs 当前交付阶段」。
- `docs/PETCORE-LOG-INDEX.md`：读取规则后补编号约定（历史行里的 P = H）。
- `docs/INDEX.md`：ROADMAP 条目改写，强调 §0 编号约定。
- 历史文档（`PETCORE-LOG.md` 既有条目、`docs/PR-REPORT-PETCORE-P1…P8…` 文件名）
  保持原样，不做回填重命名。

**理由**

GPT 的 P0–P6 计划与历史 P1-A…P8.4 重名不同义（新 P1=配置作用域，旧 P1=UI 风格），
两份文档已经并存。用 H 系列承接历史、P0–P6 只表示未来阶段，避免继续误读。

**验证**

- `pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py -q` → 237 passed。
- 全量 petcore 门禁 985 passed、ruff 全绿（同 L034 那一轮）。
- `grep "^## " docs/PETCORE-ROADMAP.md`：§3/§6–§19 均为 H 前缀，§20/§21 未受影响的
  P0–P6 与市场章节保持原样。

**未验证 / 风险**

- `docs/PR-REPORT-PETCORE-P1-SCOPE-2026-10-22.md` 等**新**报告仍叫 P1/P2/P3（指新轴），
  与历史 `P1C/P1F/P2/P3` 文件名并存；文件名不改，正文已在 ROADMAP §0 有换算口径。

## L036 · 2026-10-22 · P3 流式对话、聊天宿主、截图与热键

**改动**

- `petcore/api/chat.py`（新，194 行）：`stream_chat()` —— SSE 逐段解析、一次性 JSON
  回退、`cancel` 轮询、超时、`net/http` 代理兜底；错误统一成 `net/errors` 的稳定
  reason；日志不记正文与密钥。
- `petcore/contracts/api.py`：`ApiPort.stream_chat(...)`；`petcore/ui/ports.py::CoreApiPort`
  转发并注入 keyring 解析出的 `ApiRequest`。
- `petcore/contracts/chat.py`（新）+ `petcore/ui/chat/`（新，window 289 / controller 296 行）：
  `ChatPort` 实现、Markdown 流式合帧（50ms）、停止/清空/历史下拉、按 `(owner, slot)`
  隔离；跨线程只用 Qt 信号，worker 线程不碰控件。
- `petcore/contracts/screen.py`（新）+ `petcore/platform/screenshot.py`（新，75 行）：
  `ScreenPort.capture()` 用 `QScreen.grabWindow(0)` 抓整屏到内存 PNG；不写盘。
  `contracts/screen.py` 只留数据类（`contracts` 必须 stdlib-only）。
- `petcore/platform/hotkeys.py`：单条 → 多条命名注册（每条独立 Win32 id），保留
  `apply(text, cb)` 旧签名；`active_texts()`、`clear(name)`。
- `petcore/ui/ports.py`：`WorkerNoticePort` —— worker 出错/异常退出转成用户可见提示
  （补齐 P3 验收「Worker 取消/超时/崩溃有用户反馈」）。
- `petcore/ui/app.py`：`HOTKEY_CONFIGS`/`HOTKEY_COMMANDS` 四条映射；
  `set_hotkey(text, kind=...)`；`run_feature_command()` 统一分发与「扩展未安装」提示。
- `petcore/config.py`：新增 `hotkey_open_chat` / `hotkey_look_screen` /
  `hotkey_screen_capture` / `ai_service` / `ai_model` / `ai_system_prompt`（全局键）。
- `petcore/ui/menu_actions.py` + 模板 + `menu_layout` + `coverage.py`：右键新增
  「AI 对话 / 看看屏幕 / 截图提问」；`icons.py` 增加 chat 图标。
- `petcore/ui/settings/pages_core.py`：常规页新增「AI 快捷键」三条 + 截图隐私说明。
- `tests/`：新增 `test_petcore_api_chat.py`(6)、`test_petcore_chat_ui.py`(6)、
  `test_petcore_screenshot.py`(4)、`test_petcore_hotkeys.py`(5)；
  `test_petcore_architecture.py` 增加 3 条守卫（chat Qt-free、mod 不 import 传输、
  engine 不 import ui）；`test_petcore_worker.py` 增加 worker 失败反馈；
  `test_petcore_menu_layout.py` 顺序断言更新。

**行为**

- AI 对话窗口归 core：mod 通过 `ChatPort` 发事件；流式逐字显示、停止即时生效、
  历史按宠/角色落盘。`petcore/chat/` 仍零网络、零 Qt。
- 截图提问：整屏抓取 → 内存 PNG → 多模态 `image_url`，全程不落盘。
- 热键：四条并存，失败可见。

**验证**

- `pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py
  tests/test_ci_workflows.py -q` → **1019 passed**。
- `ruff check pet/ tests/ petcore/` → 全绿。
- 性能探针（`.scratch/p3_probe.py`，本机）：本地 SSE 100 段首段 **38.3ms**、总
  **45.8ms**；窗口 300 段/50 次合帧 **21.8ms（0.4ms/次）**；真实屏幕 1920×1200@1.5
  抓屏 **204.7ms**、PNG **367KB**。

**打包受阻（环境）**

- `-Installer` 的 PyInstaller 成功，但 `--check` 冒烟启动被系统拦截：
  `WinError 4551 = "An Application Control policy has blocked this file."`，
  `HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy\VerifiedAndReputablePolicyState = 1`
  → 本机 **Smart App Control** 强制开启，拦截未签名的新构建 exe。
- 对照：复制到仓库目录的 notepad 可启动；PyInstaller 构建的空 hello 程序同样被拦；
  旧 setup 同样被拦。与 petcore 代码无关。
- 结论：本轮**没有产出 P3 安装包**；`dist/dsh-pet-core-setup.exe` 仍是 14:59 的旧产物。
  解除需用户关闭 Smart App Control 或给产物签名。**（L038 已用本机开发证书签名解决。）**

**未验证**

- 真实 DeepSeek 端到端的首 token 延迟（本机无可用密钥，探针只测传输开销）。
- 抓屏在 GUI 线程同步执行（约 205ms），用户按热键会有一次可感知停顿。

---

## L037 · 2026-10-22 · ai.chat 参考扩展与安装口径

**改动**

- `examples/petcore-mods/ai.chat/`（新）：`mod.json`（host-only、capabilities
  network.request/screenshot.capture/speech.present/settings.read/write）+
  `host/factory.py`（399 行）：`open`/`look_screen`/`screen_capture` 三条命令、
  `chat.on_submit/on_stop`、系统提示词 + 历史组装、截图内联、错误回退、设置页
  （服务/模型/提示词/视觉开关）。
- `packaging/petcore.iss`：新增 `mod_aichat` 任务（`Flags: unchecked`）+ 文件与
  `.trusted` 投放，和其余 5 个官方扩展同口径。
- `examples/petcore-mods/README.md`：从 5 个改 6 个，补 ai.chat 安装命令。
- 测试：`test_petcore_ai_mod.py`(7)；`test_petcore_installer.py` 两个清单补 ai.chat。

**验证**

- 全量 petcore 门禁 1019 passed（含新增 7 条 + worker 反馈 1 条）；ruff 全绿。
- 打包后验证见 PR 报告「实机运行记录」。

**未验证**

- 真实模型下的多轮对话质量；视觉模型对 367KB 截图的接受度（不同服务上限不同）。

## L038 · 2026-10-22 · 构建产物签名与 P3 打包收尾

**改动**

- `scripts/make_dev_signing_cert.ps1`（新）：创建本机开发用代码签名证书
  （`CN=DSH Pet Core Dev`，RSA 3072 / SHA256，3 年），公钥导入
  `CurrentUser\Root` + `CurrentUser\TrustedPublisher`；`-Remove` 可撤销信任。
- `scripts/build_petcore.ps1`：新增 `-SignThumbprint` 与 `-TimestampServer`；
  exe 在 `--check` 冒烟前签名，setup 在 ISCC 之后签名；时间戳失败退回无时间戳，
  签名状态非 Valid 直接报错。
- `petcore/README.md`：补「签名后构建」两条命令。
- `petcore/AGENTS.md`：新增红线（未签名产物会被 Smart App Control 拦截；签名在
  `--check` 之前）。
- `docs/PETCORE-SPEC.md` §16：补打包签名口径。
- `docs/PR-REPORT-PETCORE-P3-AI-2026-10-22.md`：「打包验证（受阻）」改写为
  「打包与签名（已完成）」，附签名状态与安装路径验证。

**验证**

- 签名状态：`dsh-pet-core.exe` / `dsh-pet-core-setup.exe` 均 `Valid`，
  `CN=DSH Pet Core Dev`。
- 打包：ISCC 112.953s，setup **194,139,120 字节**；打包后 `--check` exit 0、
  `menu_template=json`、`diagnostics=[]`。
- 扩展安装路径：`--root <临时目录> mods install examples/petcore-mods/ai.chat`
  → `installed ai.chat 1.0.0`；`--check` 输出 `mods=['ai.chat']`、`diagnostics=[]`。
- 源码门禁：1019 passed（未改代码，签名只动构建脚本/文档）。

**未验证 / 边界**

- 开发证书只在本机可信；正式分发必须换成 CA 证书。
- 完整安装向导 E2E（安装/升级/卸载）未在本机跑，避免影响现有 `E:\dsh-pet-core` 安装。
- 真实 DeepSeek / 视觉模型端到端仍未跑（无可用密钥）。

## L039 · 2026-10-22 · P3 收口：对话窗 / 看看屏幕 / 截图提问

**范围**：把主分支已经验证过的对话窗与识屏交互搬进 Core，`ai.chat` 继续只负责
prompt/路由；新增 `ScreenAskPort`，并让扩展命令按发起桌宠派发。

**改动**

- `petcore/ui/chat/`（新增 `themes.py` 244、`markdown_view.py` 85、`styles.py` 162、
  `icons.py` 129、`widgets.py` 905；重写 `window.py` 926+/197−、`controller.py`
  138+/40−）：移植主分支现代双栏对话窗（侧栏会话、Markdown 气泡、附件、浮动输入框、
  置顶/最小化、无边框拖拽/缩放、紧凑抽屉），新增 `record()` 静默写历史与
  `take_attachments()`。
- `petcore/ui/screen/`（新增 6 个文件、1603 行）：框选覆盖层、DPR 裁剪、
  `ScreenAskWindow`（多轮、图片仅内存、DS 鲸鱼标题、10% 鲸蛙加载彩蛋）与
  `ScreenAskController`；保持 Qt 在 Core、网络在 mod。
- `petcore/contracts/screen.py`：`ScreenCapture.app_info`、`ScreenError`、
  `ScreenSelectionCancelled`、`ScreenPort.capture_region/foreground_app`、`ScreenAskPort`。
- `petcore/contracts/host.py` / `petcore/ui/ports.py` / `petcore/ui/app.py`：
  `HostPorts.screen_ask`、`QtScreenPort` 框选与前台应用；`CoreHost` 持有
  `ScreenAskController`；`run_feature_command(slot=)` 对声明 `slot` 的扩展命令按宠派发。
- `petcore/platform/foreground.py`（新 92 行）+ `petcore/platform/screenshot.py`：
  抓屏附带「进程名 | 窗口标题」，框选裁切复用同一编码路径。
- `examples/petcore-mods/ai.chat/host/factory.py`（371+/81−，版本 1.1.0）：看看屏幕
  改为气泡答复 + `ChatPort.record()` 静默入历史（默认不打开对话窗，
  `ai_look_screen_auto_open` 才唤出）；4 秒冷却/忙碌提示；截图提问改走框选 +
  `ScreenAskPort.on_ask(question, png, history, slot) -> str`；对话提交去重当前问题并
  支持附件图片。
- `petcore/config.py`：持久化 `ai_vision_enabled` / `ai_temperature` /
  `ai_look_screen_auto_open` / `chat_always_on_top` / `chat_follow_pet` /
  `chat_background` / `chat_accent`（此前 `ai_vision_enabled` 会被 normalize 丢掉）。
- `petcore/AGENTS.md`：新增对话窗移植、看看屏幕静默入历史、`ScreenAskPort` 边界、
  截图彩蛋独立、命令按宠派发五条红线。
- `docs/PETCORE-SPEC.md` §16/§19、`docs/PETCORE-ROADMAP.md` §20/§22、
  `docs/PETCORE-MAIN-PARITY-BACKLOG.md` §3.1 同步。
- 测试：`tests/test_petcore_chat_ui.py` 重写（15 条）、`tests/test_petcore_screen_ask.py`
  新增 23 条、`tests/test_petcore_ai_mod.py` 扩到 13 条、
  `tests/test_petcore_feature_command_slot.py` 新增 1 条。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_*.py
  tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **1058 passed in 41.05s**。
- `.venv/Scripts/ruff check pet/ tests/ petcore/` → 全绿。
- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m petcore --check` → exit 0，
  `diagnostics=[]`、`menu_template=json`。
- 性能探针（offscreen，n=20/50/200）：首次打开对话窗 23.7ms；`record()` 中位 1.72ms
  / p95 2.78ms；追加一条气泡 1.18ms；`ScreenAskWindow.start` 中位 13.99ms / p95 15.31ms；
  `begin_waiting` 0.02ms；`pick_loading_icon` <0.01ms；`foreground_app_info` 0.02ms。
- 视觉：offscreen `grab()` 渲染对话窗（双栏、右对齐用户气泡、Markdown、底部输入区）与
  截图问答窗（鲸鱼标题、图片 chip、用户气泡、加载鲸鱼 + 状态、输入行）。

**未验证 / 边界**

- 真实 DeepSeek / 视觉模型端到端未跑（无可用密钥）；真实桌面框选只做了 offscreen
  事件循环验证，未在本机真实桌面拖选。
- 未移植主分支的思考/联网过程面板、会话批量管理/重命名/删除、跟随桌宠定位、
  OCR/翻译/复制动作条、主动识屏与每日预算；已记入 parity backlog。
- `chat_follow_pet` 已持久化但窗口暂不跟随桌宠移动；`chat_background` 只支持
  `builtin:<theme>` 或绝对路径，不含主分支的裁切/透明度/填充键。

## L040 · 2026-10-22 · AI 边界收口：mod 拆分 / 线程调度 / 配置端口 / 外观跟随

**范围**：把 L039 留下的 6 个边界缺口全部落成代码或明确契约。
行为目标不变，重点是「运行时无 Qt、配置访问分层、聊天窗外观可配且实时生效」。

**改动**

- `petcore/mods/feature.py`（+39/−7）：`import_entrypoint()` 公开；包入口
  `host/__init__.py:create_host` 以 `submodule_search_locations` 加载并注册
  `sys.modules`，支持相对 import；异常时清理模块；普通 `.py` 入口行为不变。
- `petcore/contracts/host.py`（+13/−5）：新增只读 `ConfigPort` 与
  `HostPorts.config`；删除未实现的 `SettingsPort` / `HostPorts.settings`；
  `SchedulerPort` 明确「任意线程可调、回调在 GUI 线程」。
- `petcore/ui/ports.py`（+66/−29）：`_SchedulerBridge` 用 queued signal 统一在
  GUI 线程创建/销毁 `QTimer`；`QtScheduler` 的 `call_later/call_every/cancel`
  可从 worker 线程调用；新增 `QtConfigPort`；`build_ports` 接 `config`。
  定时器不挂 Qt parent（避免 bridge 析构时悬空 DeferredDelete 导致进程 abort）。
- `examples/petcore-mods/ai.chat/host/`：删除 689 行的 `factory.py`，拆成
  `__init__.py`（create_host）、`constants.py`、`prompts.py`（消息组装纯函数）、
  `runtime.py`（430 行，无 PySide6 / 无 `petcore.net` / 无 `petcore.api`）、
  `settings_page.py`（313 行，受信 UI）。`mod.json` 入口改为包入口，版本 1.1.0→1.2.0。
- `runtime.py`：配置只经 `ports.config`；worker 回 GUI 只经
  `ports.scheduler.call_later()`；看看屏幕/对话/截图问答逻辑不变。
- `settings_page.py`：新增「对话窗外观」分区——背景（默认/9 个内置主题/自定义图片）、
  强调色（hex 校验 + 颜色选择 + 恢复默认）、跟随桌宠、对话窗置顶；改动即时调用
  `host.chat.apply_appearance()`。
- `petcore/ui/pet_window.py`（+6/−1）：新增 `pet_moved` 信号，`moveEvent` 末尾 emit。
- `petcore/ui/chat/window.py`（+128/−1）：新增 `pet_window/follow_pet` 构造参数、
  `set_pet_window()` / `set_follow_pet()` / `position_near_pet()`；40ms 合并定位，
  右侧优先、放不下切左侧、再放下方，最后钳在可用区；`showEvent` 首次定位。
  顺带修复 `set_accent()` 只改 `_base_accent` 而 `_style()` 读 `accent_color`
  导致实时换色无效的问题。
- `petcore/ui/chat/controller.py`（+83）：`apply_appearance()` 把背景/强调色/置顶/
  跟随实时推到已打开窗口（不建窗、不唤窗）；创建窗口时接当前宠与 follow 配置。
- `petcore/ui/app.py`（+7）：`apply_live_settings()` 末尾刷新聊天窗外观。
- `petcore/ui/screen/controller.py`（+4）：明确截图问答历史「每次采集独立、只存内存、
  不落盘」。
- `tests/`：`test_petcore_ai_mod.py` 改包入口 + prompt/静态守卫/设置页外观；
  `test_petcore_scheduler.py` 新增 6 条；`test_petcore_chat_ui.py` 增 follow/外观；
  `test_petcore_feature.py` 增包入口；`test_petcore_live_settings.py` 增 chat 刷新；
  `test_petcore_screen_ask.py` 锁定不写盘。
- 文档：`PETCORE-SPEC.md` §19、`PETCORE-ROADMAP.md` §22、`PETCORE-ARCHITECTURE.md`
  契约清单、`PETCORE-MOD-FORMAT.md` 包入口与参考实现、`PETCORE-MAIN-PARITY-BACKLOG.md`
  AI 行、`examples/petcore-mods/README.md` 端口/包入口说明、`petcore/AGENTS.md` 五条红线。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_*.py
  tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **1083 passed in 52.62s**。
- `.venv/Scripts/ruff check pet/ tests/ petcore/ examples/petcore-mods/ai.chat`
  → 全绿。
- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m petcore --check` → exit 0。
- 端到端 mod 加载：`petcore --root .scratch/ai-boundary mods install
  examples/petcore-mods/ai.chat` → `installed ai.chat 1.2.0`；`--check` 列出
  `ai.chat 1.2.0 enabled=true`，`diagnostics=[]`。
- 性能探针（offscreen）：`call_later(0)` 端到端中位 **0.027ms** / p95 0.061ms
  （n=50）；`ConfigPort.get` <0.001ms（n=200）；首次打开对话窗 24.7ms；
  `apply_appearance()` 无变化时 0.003ms（n=50）；`position_near_pet()` <0.001ms
  （n=100）。
- 视觉：offscreen 渲染对话窗与截图问答窗仍正常；设置页外观控件为普通
  combo/line edit/checkbox。

**未验证 / 边界**

- 真实桌面拖选、真实双屏/混合 DPI 下的 follow 定位未实机跑（offscreen 仅验证几何
  与事件）。
- `chat_background` 仍只支持 `builtin:<theme>` 或绝对路径，不含主分支的取景裁切、
  透明度和 cover/contain 独立开关。
- `cancel()` 改为 queued：已到点的定时器可能在 stop 处理前再触发一次；GUI 调用方
  （自言自语、报时）不受影响。
- 截图问答历史明确不落盘；这不是待办，而是隐私与语义约束。

## L041 · 2026-10-22 · 截图蒙层灰屏修复 + 深度思考/联网搜索

**范围**：修「截图提问整屏发灰」的生产环境 bug，并把主分支的深度思考与联网搜索
按「传输在 core、编排在 mod」的口径接进 petcore。

**改动**

- `petcore/platform/screenshot.py`（+17/−4）：`grab_screen_image()` 接受 Qt6
  真实返回的 `QPixmap`，`toImage()` 后 `setDevicePixelRatio(1.0)`。根因：覆盖层
  `QPainter.drawImage(QRect, QPixmap)` 抛 TypeError，`paintEvent` 首行就中断，
  整层不画 → 默认灰底；裁切/编码走 `QPixmap.copy/save` 恰好可用，所以框出来的图正常。
- `petcore/ui/screen/overlay.py`（+9/−1）：构造函数 `_as_image()` 兜底非 QImage。
- `petcore/config.py`（+29）：`ai_thinking`/`ai_reasoning_effort`/`ai_web_search`/
  `ai_web_engine`/`ai_web_results`/`ai_web_fetch` 六个全局键 + 归一化。
- `petcore/contracts/api.py`（+17）：`WebSearchOptions`；`ApiPort` 增
  `on_reasoning/on_status/thinking/reasoning_effort/web_search` 与搜索 Key 读写。
- `petcore/contracts/chat.py`（+8）：`ChatPort.reasoning()/status()`。
- `petcore/api/chat.py`（+417/−10）：`thinking_payload()`；`_extract_delta()` 兼容
  `reasoning_content`/`reasoning`；`ChatResult.reasoning`；只出思维链且
  `finish_reason=length` 抛 `ChatTruncated`；`research()` / `inject_search_context()` /
  `_run_tool()` / `_post_json()`；`stream_chat(web_search=)` 先检索后回答。
- `petcore/net/websearch.py`（+407，新）：百度/DuckDuckGo（免 Key，互为兜底）、
  博查/Tavily（需 Key）、`fetch_page_text()`、`format_results()`、稳定错误分类；
  复用 `net.http.urlopen` 的代理兜底。
- `petcore/ui/ports.py`（+43/−1）：`CoreApiPort` 透传参数并从钥匙串取搜索 Key
  （owner `core.websearch`）；`web_search_key_status()` / `set_web_search_key()`。
- `petcore/ui/chat/controller.py`（+48/−1）：`reasoning_received`/`status_received`
  排队信号；窗口不存在时丢弃；done 时把 `reasoning`/`activity` 写入 assistant 记录。
- `petcore/ui/chat/window.py`（+38/−1）：`append_reasoning()`/`add_activity()`/
  `last_thinking()`；`load_messages()` 回显思考面板。
- `petcore/chat/session_store.py`（+12/−3）：`from_dict()` 保留可选
  `reasoning`/`activity`（旧会话无字段照常加载）。
- `examples/petcore-mods/ai.chat/host/runtime.py`（+42）：读 6 个配置键，把
  `thinking`/`reasoning_effort`/`on_reasoning`/`on_status`/`web_search` 传给端口。
- `examples/petcore-mods/ai.chat/host/settings_page.py`（+225）：「深度思考」
  （模式 + 强度，强度仅在开启时显示）与「联网搜索」（开关/引擎/Key/条数/读正文）；
  Key 走端口进钥匙串，取消时控件复位，搜索关键词补齐。
- `examples/petcore-mods/ai.chat/mod.json`：版本 1.2.0 → 1.3.0（新增思考/联网设置与运行时接线）。
- 测试：`test_petcore_screenshot.py`（+38/−2）、`test_petcore_screen_ask.py`
  （+14/−1）、`test_petcore_api_chat.py`（+212/−2）、`test_petcore_websearch.py`
  （+150，新）、`test_petcore_chat_ui.py`（+48）、`test_petcore_ai_mod.py`（+145）。
- 文档：`PETCORE-SPEC.md` §20、`PETCORE-MAIN-PARITY-BACKLOG.md` AI/截图两行、
  `petcore/AGENTS.md` 四条红线、`PR-REPORT-PETCORE-P7-THINKING-SEARCH-2026-10-22.md`。

**验证**

- 全量门禁：`pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **1114 passed in 71.69s**。
- `ruff check pet/ tests/ petcore/ examples/petcore-mods/ai.chat` → 全绿。
- `python -m petcore --check --out .scratch/p7-check.json` → exit 0，
  `version 0.1.0`、`diagnostics []`、`self_talk_images` 24/24 可读。
- 真实桌面抓屏（非 offscreen）：`screen TM140VDXP02 1280×800 dpr1.5` →
  `QImage dpr1.0 1920×1200`；覆盖层 `paint ok, sample #1d1f26`（桌面深色，非灰底）。
- 真实联网：百度免 Key 搜索 0.83s / 3 条；DuckDuckGo 40.80s 后由百度兜底。
- 性能：抓屏中位 49.1ms（n=5）、覆盖层绘制 4.22ms（n=20）、
  `_extract_delta` 1.0µs（n=20000）、`build_payload` 0.6µs（n=5000）。

**未验证 / 边界**

- 真实 DeepSeek 思考模型与博查/Tavily 检索未跑（无 Key，未消耗用户额度）。
- 真实桌面拖选只验证了抓帧与绘制，拖拽交互由 offscreen 事件测试覆盖。
- HDR 屏冻结帧仍走 Qt `grabWindow`，未移植 DXGI FP16（可能发灰）。
- 思考/联网设置是全局键（同 `ai_model`/`ai_temperature`），不是主分支的 per-provider。

## L042 · 2026-10-22 · 截图动作条（OCR 归 mod）+ 快速对话气泡

**范围**：把截图提问补成主分支的四个动作，并按「业务在 mod、core 只留端口与窗口」
的口径加入快速对话气泡。

**改动**

- `petcore/contracts/screen.py`（+54/−2）：`ACTION_*`、`RegionPick`、
  `ScreenPort.capture_region(ai_available=)`、`ScreenAskPort.open_action/on_action
  (priority, actions)`。
- `petcore/contracts/chat.py`（+25）：`QuickChatPort`。
- `petcore/contracts/host.py`（+9/−1）：`ResourcesPort`、`HostPorts.resources/
  quick_chat`。
- `petcore/ui/screen/overlay.py`（+69/−14）：四动作条、capabilities/reasons、
  `accepted(action, rect)`、Enter 默认动作（ocr→ask→copy）。
- `petcore/ui/screen/selection.py`（+60/−11）：返回 `RegionPick`、`copy` 写剪贴板、
  兼容旧单参数 accepted。
- `petcore/ui/screen/controller.py`（+148/−1）：`on_action` 注册表、
  `supports_action`、`open_action` 后台调度与 generation 校验。
- `petcore/ui/screen/ask_window.py`（+6/−2）：`start(chip=)`、`status_text()`。
- `petcore/ui/chat/quick.py`（+286，新）：快速对话气泡（标题/状态/Markdown/输入/
  去聊天窗/贴桌宠定位与 40ms 跟随）。
- `petcore/ui/chat/quick_controller.py`（+238，新）：按 `(owner, slot)` 隔离、
  排队信号、共用会话。
- `petcore/ui/chat/controller.py`（+14/−6）：`append_to_session()`。
- `petcore/ui/bubble.py`（+12/−1）：`clicked` 信号 + 内部 QLabel 透传鼠标。
- `petcore/ui/pet_window.py`（+7）：气泡点击 → `host.open_quick_chat(slot)`。
- `petcore/ui/app.py`（+13/−1）：`QuickChatController` 与 `open_quick_chat()`。
- `petcore/ui/ports.py`（+42/−2）：`ResourcesAdapter`、能力表、`quick_chat`。
- `examples/petcore-mods/tool.ocr/`（+291，新）：本地 OCR（rapidocr、显式
  onnxruntime session、模型来自 `resources/rapidocr_models`、失败回退 AI）。
- `examples/petcore-mods/ai.chat/host/prompts.py`（+44）：OCR/翻译消息与目标语言。
- `examples/petcore-mods/ai.chat/host/runtime.py`（+149/−2）：`RegionPick` 分派、
  `_on_action`、快速对话提交与流式。
- `examples/petcore-mods/ai.chat/host/constants.py`（+3）：`QUICK_HISTORY`。
- `examples/petcore-mods/ai.chat/mod.json`（+1/−1）：1.3.0 → 1.4.0。
- `packaging/petcore.iss`（+3）：`mod_ocr` 任务与 `tool.ocr` 文件。
- `scripts/build_petcore.ps1`（+18）：rapidocr/模型进包。
- 测试：`test_petcore_screen_ask.py`（+83/−15）、`test_petcore_screen_actions.py`
  （+128，新）、`test_petcore_quick_chat.py`（+188，新）、`test_petcore_ocr_mod.py`
  （+163，新）、`test_petcore_ai_mod.py`（+131/−3）、`test_petcore_example_mods.py`
  与 `test_petcore_installer.py`（+11/−2）。
- 文档：`PETCORE-SPEC.md` §21、`PETCORE-MAIN-PARITY-BACKLOG.md` AI/截图两行、
  `petcore/AGENTS.md` 五条红线、P8 PR 报告。

**验证**

- 全量门禁：`pytest tests/test_petcore_*.py tests/test_architecture.py -q`
  → **1153 passed in 89.74s**；`ruff` 全绿；`python -m petcore --check` exit 0。
- 真实本地 OCR：`HELLO 123` 冷启动 **1954ms**、暖 **791ms**、进程 RSS **145MB**。
- 动作调度：priority 回退、原文传递、异常降级、迟到结果丢弃均有测试。
- 打包与静默安装：setup **257,472,704 字节**、签名 Valid；安装目录 733MB；
  静默安装 exit 0，`--check` 显示 `ai.chat 1.4.0` / `tool.ocr 1.0.0` 均 enabled、
  `diagnostics []`；`{app}\mods\tool.ocr\.trusted` 存在，应用已重启。

**未验证 / 边界**

- rapidocr/onnxruntime/cv2 随 exe 打包（体积显著增大）；不装 `tool.ocr` 时功能
  不启用，但依赖仍在包里。
- OCR 引擎常驻进程内（约 145MB），与主分支「一次一个子进程」不同。
- 真实桌面动作条点击的肉眼验收、混合 DPI 下的快速气泡定位未实机确认。
- 主动识屏未做。

## L043 · 2026-10-22 · 截图动作条文字对比度

**范围**：用户反馈四动作条里「提取文字/翻译/复制图像」文字发白，与浅色条混在一起。

**根因**：覆盖层是 Tool 窗口，按钮未显式指定 `color`，深色系统主题下继承白色
`ButtonText`；浅色条 + 白字 = 看不清。禁用态用的 `rgba(29,33,41,90)` 也偏淡。

**改动**

- `petcore/ui/screen/overlay.py`（+13/−9）：条内所有 `QPushButton` 显式
  `color: #1d2129`；禁用态 `#8a8f99`（不透明灰）；问问肥鱼禁用态提亮为
  `rgba(255,255,255,210)`；条背景提高到 250 不透明度、边框加深到 70。
- `tests/test_petcore_screen_ask.py`（+46）：新增 QSS 断言与「深色 palette 下
  按钮文字仍是深色」的像素级回归（对照组把颜色换成白色后深色像素显著减少）。

**验证**

- `pytest tests/test_petcore_screen_ask.py -q` → **29 passed**；`ruff` 通过。
- 像素回归：深色 palette 下「翻译」按钮矩形内深色像素 > 10；改回白字后 < 5。
- 重建签名 setup（257,472,704 字节）并静默升级 `E:\dsh-pet-core`（exit 0）；
  安装后 `--check`：`ai.chat 1.4.0` / `tool.ocr 1.0.0` enabled、`diagnostics []`；
  像素回归覆盖真实渲染路径，真实桌面目视由用户确认。

**未验证 / 边界**

- 仅覆盖浅色操作条 + 深色系统主题这一组合；如果以后做深色操作条，需要重新配文字色。

## L044 · 2026-10-22 · AI 对话模块分布与 core 占用盘点

**范围**：回答「AI 对话代码分布 / 对 core 有没有占用」，并把这批事实写进架构文档。

**改动**

- `docs/PETCORE-ARCHITECTURE.md`（+113）：新增 §23——core/mod 代码表（行数）、
  core 里明确没有的业务、实测内存/导入成本（启动 +7.1MB/63.5ms、传输层首次
  对话 +6.4MB/77.9ms、快速气泡 +1.8MB、对话窗 +4.9MB、OCR 引擎 +145MB）、
  四项已知耦合与结论。
- `docs/PETCORE-SPEC.md`（+15）：新增 §22 摘要并指向 §23。
- 无代码改动（纯文档批次）。

**验证**

- 行数：`wc -l` / `git diff --numstat` 口径。
- 占用：`QT_QPA_PLATFORM=offscreen` 单次采样（psutil RSS + `perf_counter`），
  数值与 P8 报告的 OCR 145MB 一致。
- `grep` 确认 core 无 `ocr_messages`/提示词实现，唯一用户向文案是
  `api/chat.py` 的 `ChatTruncated`。

**未验证 / 边界**

- 内存是单次采样，不是多次中位数；真实桌面与混合 DPI 下数值会有差异。
- 若以后把 `ChatController` 改成首次使用时惰性创建，启动的 7.1MB/63.5ms 还能再降。

## L045 · 2026-10-22 · P4-a 通用取数端口 + 天气 + 文件解读

**范围**：`PETCORE-HANDOFF-PLAN` §P4 的第一段。Core 只加一条 `HttpPort` 与四个
`weather_*`/`file_reader_*` 配置键；两个业务域都以 `examples/petcore-mods/` 的
host-only feature 落地，默认不装。

**改动**（`git diff --numstat` 口径）

- `petcore/contracts/http.py`（新，110）：`HttpRequest/HttpResponse/HttpError`、
  `HttpPort`。`params` 由 core 编码；`prefer_direct` / `retry_statuses` / `max_bytes`。
- `petcore/net/http.py`（+135）：`build_request`、`fetch_url`——单请求显式路由、
  两次尝试共享 deadline、只在传输失败或 500/502/504 换路由、按块读取带体积上限，
  **不改写**进程级「固定直连」结论；`net/__init__.py` 导出两者。
- `petcore/ui/ports.py`（+70）：`CoreHttpPort`（`request/get_json`），
  `build_ports` 装配 `HostPorts.http`；`contracts/host.py` 增字段；
  `ui/app.py` 保存 `self.ports` 供设置页取用。
- `petcore/config.py`（+40）：`weather_enabled/weather_city/weather_city_list/
  weather_city_codes`、`file_reader_enabled/file_reader_progress_seconds/
  file_reader_record`，全部全局键 + 归一化。
- `petcore/contracts/capabilities.py`（+1）：新增 `files.read`（读取用户拖入的文本文件）。
- `petcore/ui/icons.py`（+3）：菜单/设置页的 `weather` 图标。
- `examples/petcore-mods/tool.weather/`（新，971）：`logic.py`（城市名/地区码/两源解析/
  WMO 与 Beaufort 码表/失败文案）、`client.py`（CN 直连 → open-meteo 代理，6s/请求、
  15s 总预算）、`runtime.py`（后台线程 + 气泡）、`settings_page.py`（启用/城市列表/
  当前城市/立即查看）、`host/__init__.py`、`mod.json`。
- `examples/petcore-mods/tool.file-reader/`（新，502）：`reader.py`（后缀白名单、
  20000 文件/2s 扫描预算、200000 字符有界读取）、`runtime.py`（`interaction.on_drop`
  → 后台 `api.stream_chat` → 气泡 + `ChatPort.record`）、`settings_page.py`。
- `tests/test_petcore_http_port.py`（新，312）、`tests/test_petcore_weather_mod.py`
  （新，338）、`tests/test_petcore_file_reader_mod.py`（新，314）。
- `tests/test_petcore_example_mods.py`（+2）、`tests/test_petcore_installer.py`（+5/-1）：
  新包进可加载清单与安装器任务断言。
- `packaging/petcore.iss`（+6）：`mod_weather` / `mod_filereader`，`Flags: unchecked`，
  `{app}\mods\<id>` + `.trusted`。
- 文档：`PETCORE-SPEC.md` §23、`PETCORE-ROADMAP.md` §23、`PETCORE-MOD-FORMAT.md` §11、
  `PETCORE-ARCHITECTURE.md` §14/§16/§17、`PETCORE-MAIN-PARITY-BACKLOG.md` §3.2/§2/§11、
  `examples/petcore-mods/README.md`、`petcore/AGENTS.md` 四条红线。

**行为变化与理由**

- 天气：国内源直连（本机实测代理慢 7~11 倍，主分支 `docs/NETWORK-PROXY-AND-VPN-2026-09-22.md`
  的结论）、海外源跟随系统代理；失败点名两源，不静默。城市名存储不剥后缀
  （剥离不幂等），只在查询期做变体匹配。
- 文件解读：只读文本类文件，绝不改/移/删；扫描与字符都有硬预算；结果默认进会话，
  可关；菜单提供「解读刚才拖入的文件」，对应主分支没有菜单入口的缺口。
- `files.read` 是新增能力声明；能力仍只是声明 + 用户授权，不是沙箱。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_*.py -q`
  → **881 passed**。本段新增测试 **50 条**（`test_petcore_http_port.py` 17、
  `test_petcore_weather_mod.py` 18、`test_petcore_file_reader_mod.py` 15）。
- `.venv/Scripts/ruff check petcore/... examples/petcore-mods/tool.* tests/test_petcore_*`
  → All checks passed。
- 真实取数（本机，`CoreHttpPort`）：鹿城 0.26s、北京 0.24s、open-meteo 上海 4.51s、
  不存在城市 1.86s 且两源原因都出现。
- `python -m pytest tests/test_petcore_example_mods.py tests/test_petcore_installer.py
  tests/test_petcore_architecture.py tests/test_petcore_settings_coverage.py -q` → 通过。

**未验证 / 边界**

- 天气「明天」与逐城市子菜单未做：主分支右键也只有「显示天气」，逐城市需要 mod 动态
  子菜单端口，留 P4-c 菜单模板批次一起评估。
- 冻结包已重建并静默安装到 `E:\dsh-pet-core`（setup 257,488,664 字节、签名有效）；
  `--check`（安装版 exe + 临时 `--root`）显示两个新 mod `enabled=True`、`diagnostics []`，
  安装后进程存活（PID 23652，RSS 98.9 MB）。真实桌面上的「点菜单查天气 / 拖文件解读」
  需要在用户使用时观察日志，自动化只覆盖到离屏与端口层。
- 文件解读依赖 Core 的 `file_feeding_enabled`（关闭时不会收到 drop 事件），已在
  MOD-FORMAT §8 写明。
- 两个 mod 的设置页只做了离屏测试，真实窗口在 900×620 / 125% DPI 下未实机对照。

## L046 · 2026-10-22 · P4-b 语音端口 + 报时 + 音乐歌词 + 动画循环

**范围**：`PETCORE-HANDOFF-PLAN` §P4 第二段。Core 新增 `SpeechPort`（合成/缓存/预检/
密钥在 core）与动画循环接缝；`voice.chime` 重写、`media.music` 从「媒体键」升级为
Now Playing + 歌词 + 唱跳。两个 mod 仍是可导入包（安装向导默认不勾）。

**改动**（`git diff --cached --numstat` 口径）

- `petcore/contracts/speech.py`（新，111）：`SpeechRequest/SpeechResult/
  SpeechProviderInfo/SpeechError/SpeechPort`，7 类失败 reason。
- `petcore/net/tts.py`（新，603）：edge-tts(WSS)、豆包 SSE、MiMo(OpenAI 兼容)、
  `PROVIDER_SPECS`/`DEFAULT_VOICES`；第三方网络栈只在这里 import。
- `petcore/speech/{__init__,cache,service}.py`（新，13/112/341）：后端链、无网预检、
  非空缓存、2 次重试 + 默认音色兜底、失败删产物、按 mtime 裁剪缓存。
- `petcore/platform/sapi.py`（新，212）：Windows SAPI5（ctypes COM + 线程级 CoInitialize）。
- `petcore/contracts/host.py`（+4/-1）：`PresentationPort.play_animation(loop=)` /
  `release_loop()`、`HostPorts.speech`。
- `petcore/ui/ports.py`（+132/-2）：`CoreSpeechPort`（后台合成 → 共享 `AudioAdapter` →
  回调，`stop/playing`），`build_ports` 装配。
- `petcore/ui/pet_window.py`（+19/-1）：`_loop_active`；`_play_spec()` 唯一清除点；
  `_on_finished()` 在探头/击飞/拖拽接管时解除循环；`release_loop()`。
- `petcore/ui/app.py`（+11/-2）：`_PresentationAdapter` 转发 loop/release；
  `CoreHost.speech = SpeechService(...)`（惰性 import）。
- `petcore/config.py`（+176）：`speech_*` 8 键、`voice_chime_*` 11 键、`music_*` 10 键，
  全部全局作用域 + 归一化（日程白名单、`HH:MM` 清洗、速率/音量夹取、播放器路径清理）。
- `examples/petcore-mods/voice.chime/`（1.1.0）：删除旧 `factory.py`（-134），新增
  `schedule.py`/`quotes.py`/`runtime.py`/`settings_page.py`/`host/__init__.py`；
  运行时无 PySide6。
- `examples/petcore-mods/media.music/`（1.1.0）：`now_playing.py`(450)/`lyrics.py`(519)/
  `players.py`(74)/`runtime.py`(496)/`settings_page.py`(376)/`host/__init__.py`，
  `factory.py` 变包入口 shim（+38/-140）。
- `tests/test_petcore_speech.py`（464 / 16）、`tests/test_petcore_chime_mod.py`
  （478 / 25）、`tests/test_petcore_music_mod.py`（683 / 29）、
  `tests/test_petcore_interaction.py`（+54 / 3 条循环接缝）。
- `petcore/cli.py`（+34）：`--check` 新增 `speech` 字段（backend/fallback/cache_dir/
  providers 可用性），冻结包是否真带 edge-tts/winrt/pycaw 的第一证据。
- `scripts/build_petcore.ps1`（+8/-1）：收集 `edge_tts`、`winrt.windows.media.*`、`pycaw`。
- 文档：SPEC §24、ROADMAP §24、MOD-FORMAT §12、ARCHITECTURE §14、ANIMATION-BACKLOG、
  parity backlog §2/§3.2/§4、examples README、`petcore/AGENTS.md` 三条红线。

**行为变化与理由**

- 合成与传输归 core：`voice.chime` 不再 `import QTextToSpeech`，四家后端共享缓存与
  失败兜底；密钥只进钥匙串（owner `speech.<provider>`）。
- 缓存命中要求非空文件：0 字节产物在边缘 TTS 上曾造成「永久静音」。
- 唱跳用循环接缝：`play_animation(loop=True)` + `release_loop()`，探头/击飞/拖拽
  接管时自动解除，不绕既有素材闸门。
- 歌词直连优先、最多切一次代理（同一 deadline，仅传输失败或 500/502/504，
  带 `Retry-After` 不切）；不重试、不落盘音频、不记录 URL/代理/密钥。

**验证**

- 全量门禁：`pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q` → **1282 passed**；
  `ruff check pet/ tests/ petcore/ examples/petcore-mods` 全绿；
  `python -m petcore --check` 退出码 0。
- 新增测试 74 条（speech 17 / chime 25 / music 29 / loop 3）。
- 真实合成（子代理实测）：edge 26,208 B / 3.39s，缓存命中 0.0s；SAPI 97,234 B wav；
  `speech_backend="sapi"` 118,834 B、缓存命中 0.25s。
- 真实合成（新配置 + `SpeechService` 复测）：providers `edge=True/sapi=True/
  doubao=False/mimo=False`（无 Key）；edge 20,304 B / 2.99s，二次命中 0.000s。
- 真实歌词：`CoreHttpPort` 抓到 33 行（酷狗源，0.66s，网易云只给翻唱被拒后回退）。
- SMTC：本机无播放器时 47ms 返回「系统里没有正在播放的媒体会话」；transport 命令给明确原因。
- 性能（单次采样）：`import petcore.net.tts` +5.3MB/46.6ms（首次合成才加载）；
  `petcore.speech.service` +1.9MB/9.1ms；`SpeechService()` +0.0MB/0.0ms；
  加载 `voice.chime` 包 +14.5MB/86.3ms（含设置页 Qt 控件，仅安装并启用时）。
- 冻结包：setup 258,499,016 B、签名有效；静默安装 exit 0；安装版 `--check`
  `diagnostics []`、`voice.chime`/`media.music` 均 1.1.0 enabled、
  `speech.providers` edge/sapi Available、doubao/mimo `auth`；安装后进程存活
  （PID 20528，RSS 108.6 MB）。冻结包内真实发声未点过（留用户验收）。

**未验证 / 边界**

- 真实播放器下的唱跳与逐行歌词同步未验证（本机没有正在播放的会话）。
- 豆包/MiMo 真实合成本机无 Key；两者报 `auth`，错误分类与字段已测。
- 豆包音调（pitch）未移植 ffmpeg `asetrate` 链，`pitch` 字段对豆包无效（其余后端生效）。
- 口型主分支也未实现，不在本轮。
- 循环解除后会等当前这圈播完才回行为链（最长一个 clip 时长），不是硬切。
- `voice.chime` 的预缓存线程是 daemon、`stop()` 不 join（阻塞的网络合成不能拖住退出）。

## L047 · 2026-10-23 · P4-b2 扩展分组 / 可卸载 / 气泡分页 / 音乐识别

**范围**：Core UI（settings base/style、menu model、bubble、app、page_mods、page_extensions、mods install/state/feature、contracts、config、installer）+ 9 个示例 mod 设置页 + 测试与文档。

**改了什么**

- `petcore/ui/settings/base.py`：新增 `group_heading()`（H2）与 `section(..., level=3)`（H3），H3 卡片左缩进 12px。
- `petcore/ui/settings/style.py`：新增 `QLabel#groupTitle` / `QLabel#subsectionTitle`。
- 7 个示例 mod 的设置页（ai.chat / fun.divination / fun.festival / reminder.todo / tool.file-reader / tool.weather / voice.chime）：一个 H2 + 原分组降为 H3。
- `media.music` 设置页：H2「音乐」+ H3「播放与唱歌 / 歌词显示 / 识别范围 / 切歌与播放控制 / 播放器」，新增过滤开关、额外识别名、四个传输按钮，检测结果显示 `app_id`。
- `petcore/ui/menu_model.py`：`_populate_extensions()` 按 owner 分组；新增 `set_owner_labels()` 与 `set_extension_skip_owners()`；`petcore/ui/app.py` 从 manifest 取 `name_zh` 并跳过 Core 内置特性。
- `petcore/mods/install.py`：新增 `read_install_files()`、`_remove_listed()`、`remove_at()`；按 `install.json` 清单删除，`__pycache__/*.pyc` 一并清，未登记文件保留并报数量；无清单的 `.trusted` 包整目录删除（仍做边界与 `mod.json` 校验）。
- `petcore/mods/state.py`：新增 `clear()`；`petcore/mods/feature.py`：新增 `stop_owner()`。
- `petcore/ui/app.py`：新增 `CoreHost.uninstall_mod()` 与 `_drop_modules_under()`；UI 卸载顺序为「停 runtime → 撤菜单 → 清模块 → 删文件 → 重扫」。
- `petcore/ui/settings/page_mods.py`：trusted 包不再禁用卸载，确认文案说明保留个人数据；删除请求交给 `ExtensionsPage.uninstall_mod()`。
- `petcore/ui/settings/page_extensions.py`：新增 `uninstall_mod()` / `_drop_page()`，删除前对未保存的设置页询问保存/放弃/取消。
- `petcore/ui/bubble.py`：列宽 `248→360`（`column_for_text`）、`paginate_text()`、页码点、滚轮翻页、副标题与正文同 `bubblePanel`；高度按屏幕夹取。
- `petcore/contracts/host.py`、`ui/app.py`、`ui/ports.py`、`ui/pet_window.py`：`say()` 透传 `subtitle`。
- `examples/petcore-mods/media.music`：`allowed_app_ids()` + `accepts_singing/pick_singing_session/transport` 的 `allowed_ids`；`music_filter_enabled` / `music_filter_extra_ids` 两键；歌词气泡副标题「我在唱《…》」，纯音乐「正在听《…》」。
- `petcore/config.py`：两键进 GLOBAL/DEFAULTS/归一化。
- `packaging/petcore.iss`：新增 `[UninstallDelete] {app}\mods`。
- 文档：SPEC §25、ROADMAP §25、MOD-FORMAT §13、parity §12、AGENTS 红线、INDEX/LOG。

**验证**：`ruff check pet/ tests/ petcore/ examples/petcore-mods` 全绿；petcore 全量门禁与实机记录见 `docs/PR-REPORT-PETCORE-P4B2-2026-10-23.md`。

**未验证 / 风险**：真实播放器下的识别范围过滤（本机无播放器）；安装版卸载（构建后复验）；Python 模块不热重载，卸载后仍需重启才彻底释放；`__pycache__` 保留在用户包目录时会被当作生成物删除。

## L048 · 2026-10-23 · P4-b2.1 菜单分组落地 / 设置宽行 / 气泡显式尺寸

**范围**：`petcore/ui/menu_model.py`、`menu_layout.py`、`petcore/ui/app.py`、`petcore/ui/settings/base.py`、`petcore/ui/bubble.py` + 测试与文档。

**改了什么**

- 菜单分组：`MenuModel._append_node()` 对 `extensions_hub` 不再平铺 children，只把 children 的 id 作为 `allowed` 传给 `_populate_extensions()`；`allowed` 为空时回退全部可见项，避免旧 layout 把扩展菜单变成空。
- 旧 layout 迁移：新增 `migrate_p10_menu()`，把模板放在 hub 之外的 Core action（links / 快捷启动 / 网络信息 / 回收内存 / 免打扰）从 `extensions_hub` 搬回模板位置；`reload_menu()` 在 p8/p9 之后调用并持久化，幂等。
- 内置包名：`_register_feature_menus()` 对不在 loader 结果里的内置接缝包补读 manifest 的 `name_zh`，扩展菜单不再显示 `core.feature-demo`。
- 设置宽行：`SettingsCard.add_row(expand=True)` 改为纵向布局（文字块整行、控件另起一行）；非 expand 行的文字块包成 `settingTextBlock`，最小宽 180px。
- 气泡：`label.setWordWrap(False)` + `QFontMetrics` 显式算宽高（最长行 + 4px，下限 96；行数 × lineSpacing + 2），`setFixedSize()`；副标题同宽并 `heightForWidth()`；图片说明改固定宽 + 按宽算高；`show_text()` 在 `show()` 后再 `adjustSize()+_place()` 一次，消除「慢一句」；分页末页孤行从前页借一行。

**验证**：`ruff` 全绿；聚焦 348 passed（含 docs）；全量 1302 passed；`python -m petcore --check` exit 0。离线复现探针从「4 字 26×13 / hfw 28」变为「96×17 / hfw 17」，5/10 字均单行，长文 8 页 0 条超宽行。安装包复验见 PR 报告「第二轮修正」。

**未验证 / 风险**：真实桌面右键菜单截图（需启动安装版人工确认）；迁移会改写用户 layout 中 Core 项的位置（只搬模板明确放在 hub 之外的项，幂等）；`allowed` 为空时回退全部可见项，用户「隐藏所有 mod 项」的极端情况会重新出现。

## L049 · 2026-10-23 · 设置窗口标题栏最小化/最大化

**范围**：`petcore/ui/settings/dialog.py`、`tests/test_petcore_settings.py` + 文档。

**改了什么**：`SettingsDialog.__init__` 在原生旗标上补 `WindowMinMaxButtonsHint`，标题栏出现最小化/最大化按钮；非模态、X 保存、取消/Esc 回滚、Enter 保存的语义不变；最大化/还原由系统处理，首次显示仍按宠物位置放置。

**验证**：`test_settings_dialog_has_minimize_and_maximize` 断言旗标含 MinMax/Close、非模态，并真实走 `showMinimized/showMaximized/showNormal` 状态；真实桌面抓图确认「— / □ / ×」三个原生按钮（`.scratch/settings-minmax.png`）；聚焦 settings 族与全量 1303 passed。

**环境限制**：新 setup 在本机被 Smart App Control 拦截（签名有效、CodeIntegrity 3077/3118），改用 `dist/dsh-pet-core` 覆盖安装目录部署并 `--check` 通过。

## L050 · 2026-10-23 · P4-c1 窗口级抓屏 + ai.chat 主动识屏

**范围**：`petcore/platform/{foreground,screenshot,image_hash}.py`、
`petcore/contracts/{screen,host}.py`、`petcore/ui/ports.py`、`petcore/config.py`、
`petcore/menu_templates/petcore-default-v1.json`、`petcore/ui/menu_layout.py`、
`examples/petcore-mods/ai.chat/host/{proactive,runtime,settings_page,__init__}.py`、
测试 4 个文件 + 新增 `tests/test_petcore_proactive.py` + 四份文档。

**改了什么**（`git diff --numstat`，含新增文件）：

- `petcore/platform/foreground.py` +98/−4：`foreground_window_info()` 补 `hwnd/rect`
  （DWM `EXTENDED_FRAME_BOUNDS`，失败回退 `GetWindowRect`）、`DWMWA_CLOAKED` 过滤、
  `idle_seconds()`。
- `petcore/platform/image_hash.py`（新增 60 行）：9×8 差分哈希 + Hamming；先缩放
  再转灰度（1200×800：9.87 ms → 1.58 ms），平滑重采样避免采样抖动造假差异。
- `petcore/platform/screenshot.py` +150/−1：Windows 上用 GDI `BitBlt` / `StretchBlt`
  按窗口**物理像素矩形**直接抓（`_grab_desktop_rect`），不再做逻辑/物理换算——
  150% 缩放下「Qt 逻辑几何 + DPR 裁剪」实测会 100% 失败。两段式：
  `sample_window()`（192 边缩略图 → 指纹，不编码 PNG）与 `capture_window()`
  （768 边 + PNG + `dh_hash`）；窗口大半在屏外判 `outside_screen`；`grabber=`
  只给测试注入。
- `petcore/contracts/screen.py` +31：`ScreenCapture.hwnd/dh_hash`、`WindowInfo`、
  `ScreenPort.foreground_window()/capture_foreground()`（docstring 写明双复核与内存语义）。
- `petcore/contracts/host.py` +11/−1：`SystemPort.idle_seconds()`、`ConfigPort.set()`
  （只给显式用户动作）。
- `petcore/ui/ports.py` +65/−1：`QtScreenPort` 两个窗口采样方法（前后各查前台
  `hwnd`）、新 `SystemAdapter` 并接进 `build_ports(system=...)`、`QtConfigPort.set()`
  写全局配置并落盘。
- `petcore/config.py` +64：12 个 `ai_proactive_*` 键（默认值/钳制/白名单 50 条 ×120 字）
  全部进 `GLOBAL_CONFIG_KEYS`。
- `petcore/menu_templates/petcore-default-v1.json` +1、`petcore/ui/menu_layout.py` +1：
  在 `look_screen` 之后加 `ai.chat:proactive` 节点。旧布局不需要单独的迁移函数：
  `_merge_template_actions()` 已按模板补注册项并写回（诊断
  `default-action-added:ai.chat:proactive`），幂等。
- `examples/petcore-mods/ai.chat/host/proactive.py`（新增 470 行）：白名单/停留/
  `ProactiveLimiter`（状态文件原子写、日上限/间隔/冷却/3 次失败熔断）/
  `ProactiveWatcher`（8 s 心跳、每 tick 现读配置、代次作废迟到回调、dry-run、
  请求 180 s 不回调则自愈清忙碌）。
- `ai.chat/host/runtime.py` +71/−17：命令 `proactive_toggle`、`proactive_cue/ask/answer`、
  `_start_vision(on_fail=)`、`_record_look()` 复用；`start/stop` 接管看门狗。
- `ai.chat/host/settings_page.py` +327/−1：「主动识屏」H3 分节（12 键 + 从当前前台
  窗口添加，按软件/按标题二选一）、`_sync_proactive()` 取消回滚、搜索关键词。
- `ai.chat/host/__init__.py` +22/−1：菜单贡献 `proactive`（`checked` 读配置）。
- 测试：`test_petcore_proactive.py`（新增 17 条）、`test_petcore_screenshot.py`
  （dHash/裁剪/裁剪越界 +6）、`test_petcore_ai_mod.py`（运行时/设置页 +6）、
  `test_petcore_config_scope.py`（+2）、`test_petcore_menu_layout.py`（+2，并更新
  模板顺序断言）。

**行为变化**：右键多一个「主动识屏」勾选项（默认关；`ai.chat` 未安装时不存在）；
设置 →「AI 对话」多一个「主动识屏」分节；开关走 `ConfigPort.set` 立即落盘。默认
不工作——白名单为空即不触发。答复只冒气泡，`ai_proactive_sync_chat` 为真时静默写
会话，绝不打开对话窗。

**验证**：

- `ruff check pet/ tests/ petcore/ examples/petcore-mods`：All checks passed。
- 全量门禁：`pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q` →
  **1345 passed, 1 skipped**。唯一 skip 是 `tool.ocr` 的真实引擎用例：本机 Smart App
  Control（`VerifiedAndReputablePolicyState=1`）在 16:49 起以 WinError 4551 拦截
  `shapely/_geos*.pyd`，测试按「确切的 4551」跳过并在报告里点名，不是放宽断言。
- `python -m petcore --check` → exit 0，`diagnostics: []`，`menu_template: json`。
- 性能（本机 150% 缩放，`QT_QPA_PLATFORM=offscreen`）：
  dHash 1920×1080 中位 3.2 ms / 800×600 0.74 ms（改序前 1200×800 要 9.87 ms）；
  `sample_window` 1200×800 中位 **33.8 ms**（只缩到 192 边算指纹，不编码 PNG）；
  确认变化后的 `capture_window`（768 边 + PNG）中位 66 ms；关闭态 tick 配置读
  0.0002 ms。稳态 = 每 8 s 一次采样 ≈ 34 ms（0.42% 占空）。
- **真机发现的缺陷**：最初实现是「Qt 抓整屏 + 按 DPR 裁剪」，本机 150% 缩放
  （逻辑 1280×800 / 物理 1920×1200）下窗口矩形被二次放大，裁剪只剩 24% 直接判
  `outside_screen`——功能 100% 不工作。改为 GDI `BitBlt`/`StretchBlt` 按物理矩形
  直接抓之后，真机取到 960×1128 / 239 KB 的窗口 PNG。
- 安装/真机 dry-run 见 PR 报告 `docs/PR-REPORT-PETCORE-P4C1-2026-10-23.md` §3。

**未验证 / 风险**：

- offscreen 平台 `grabWindow` 返回空图，窗口抓图只用注入的 `FakeScreen` 验证裁剪
  数学；真实桌面抓图在安装版上人工验证。
- 混合 DPI / 负坐标副屏：按「交集最大的屏 + 物理像素比例」换算，数学上成立，
  未在真机双屏复核。
- 抓图在 GUI 线程执行（Qt `grabWindow` 不保证跨线程安全），单次 ≈18 ms；
  若后续出现拖动卡顿，考虑移到 core 的专用线程或 printwindow 方案。
- 主分支的陪伴记忆（`proactive_memory`）、免费视觉 provider、HDR 抓屏未移植，
  记入 parity backlog §13。
- **环境 blocker（已解决）**：17:00 前后本机一度以 WinError 4551 拦截未签名的
  原生扩展（`shapely/_geos*.pyd`）和新构建的 exe。用户关闭火绒相关监测后复测，
  同一份新构建可直接运行，`shapely` 也恢复正常——拦截来自第三方安全软件的驱动层，
  不是 SAC 对开发证书的硬性拒绝（`VerifiedAndReputablePolicyState` 仍为 1）。
  19:40 已用 setup 静默升级安装到 `E:\dsh-pet-core` 并跑通 `--check` 与主动识屏
  dry-run。

## L051 · 2026-10-23 · 系统缩放（DPI）适配：模型图像封顶 / 图标与缩略图物理绘制

**范围**：`petcore/contracts/screen.py`、`petcore/platform/screenshot.py`、
`petcore/ui/ports.py`、`petcore/ui/icons.py`、`petcore/ui/menu_actions.py`、
`examples/petcore-mods/ai.chat/host/runtime.py`、测试 3 个文件、SPEC §27、
MOD-FORMAT §14、`petcore/AGENTS.md`、PR 报告。

**改了什么**：

- `contracts/screen.py` +22：新常量 `VISION_MAX_EDGE = 1024` 与
  `ScreenPort.shrink_for_vision(png, max_edge=1024)`；`screenshot.shrink_png()`
  按物理像素等比缩小并重新编码，空图/坏图/未超限原样返回。
- `platform/screenshot.py` +26 / `ui/ports.py` +8：`capture_desktop()` 抓虚拟桌面
  （所有显示器并集），`QtScreenPort.capture()` 改走它——与主分支 `all_screens=True`
  对齐，多屏/混合 DPI 不再只抓宠物所在屏；`QtScreenPort.shrink_for_vision()`。
- `ai.chat/runtime.py` +25/−4：新增 `_vision_bytes()`；「看看屏幕」「主动识屏」
  「截图提问」「提取文字/翻译的 AI 兜底」四处送模型的图统一先过它。本地 OCR 与
  「复制图像」仍拿原图。
- `ui/icons.py` +40/−12：`icon()` / `file_icon()` / `icon_from_spec()` 接受 `dpr`，
  按 `screen_dpr()` 用物理尺寸绘制并写回 DPR（1x/1.5x/2x → 36/54/72 像素）。
- `ui/menu_actions.py` +18/−5：动画缩略图按 `physical_side(64, screen_dpr(window))`
  解码，回调里写回 DPR；高分屏菜单不再把 64px 小图放大。
- 测试：`test_petcore_screenshot.py`（封顶/原样返回/DPR 无关 +3）、
  `test_petcore_menu.py`（图标物理尺寸 +2）、`test_petcore_ai_mod.py`
  （视觉载荷走端口封顶 +2）。

**行为变化**：高 DPI 屏上「看看屏幕 / 截图提问」送给模型的图不再随缩放翻倍
（150% 下 1920×1200 → 1024×640，287 KB → 165 KB）；菜单图标与动画缩略图更清晰；
其它布局/位置/钳制逻辑未变（本来就是逻辑像素）。

**验证**：

- `ruff check pet/ tests/ petcore/ examples/petcore-mods`：All checks passed。
- 全量门禁 **1356 passed, 0 skipped**（上一批唯一 skip 的 OCR 真实引擎用例本机已恢复：
  用户关掉火绒相关监测后，`shapely/_geos*.pyd` 不再被 WinError 4551 拦截）。
- 真机探针（`.scratch/probe_dpi.py`，本机 150%）：屏幕逻辑 1280×800 / dpr 1.5；
  整屏 1920×1200（288 KB）→ 模型输入 1024×640（166 KB）；前台窗口 1920×1128 →
  768×451（111 KB）；框选 400×200 逻辑 → 600×300 物理。
- 菜单图标尺寸：`dpr 1.0/1.5/2.0 → availableSizes 36/54/72`（真实 Qt 断言）。
- 打包/安装：19:39 构建（exe SHA-256 `0d3169b2…c1f`、setup `37366e58…f31`，签名
  Valid），静默升级到 `E:\dsh-pet-core`；安装版隔离 APPDATA `--check` exit 0，
  dry-run 日志两条（窗口采样在冻结包内可用）。

**未验证 / 风险**：

- 菜单对勾图仍是 14px QSS 资源（Qt 对 QSS `url()` 的 @2x 支持随版本而异，未实机
  核对），高 DPI 下可能略软；不影响功能。
- 混合 DPI 多屏只做了逻辑层测试，未在真机双屏复核。
- 图片封顶是物理像素口径（与主分支一致）；若视觉模型对小字识别不稳，再考虑改成
  逻辑像素口径（成本随 DPI 上升）。

## L052 · 2026-10-23 · P4-c2：Agent 联动 `ai.agent` 扩展（只读联动）

**范围**：`petcore/contracts/host.py`、`petcore/ui/ports.py`、`petcore/ui/app.py`、
`petcore/ui/icons.py`、`petcore/config.py`、`petcore/menu_templates/petcore-default-v1.json`、
`petcore/ui/menu_layout.py`、`packaging/petcore.iss`、新包
`examples/petcore-mods/ai.agent/`（`mod.json` + `host/{__init__,constants,protocol,tailer,links,runtime,settings_page}.py`）、
新测试 `tests/test_petcore_agent_mod.py`、`tests/test_petcore_installer.py`、
`tests/test_petcore_menu_layout.py`、`examples/petcore-mods/README.md`、
`docs/PETCORE-SPEC.md` §28、`docs/PETCORE-MOD-FORMAT.md` §15、
`docs/PETCORE-ARCHITECTURE.md` §25、`docs/PETCORE-ROADMAP.md` §27、
`docs/PETCORE-MAIN-PARITY-BACKLOG.md`、`docs/AGENT_LINK_PROTOCOL.md` §7、
`petcore/AGENTS.md`、PR 报告 `PR-REPORT-PETCORE-P4C2-2026-10-23.md`。

**改动说明**

1. Core 只加三条通用接缝，不认识任何 Agent：
   - `StoragePort.data_root()`（`StorageAdapter` 返回数据根）——mod 才能定位
     `<data>/agent-events/` 与 `<data>.parent/dsh-pet-bridge/`；之前只有
     `feature-data/<owner>`。
   - `PresentationPort.visible()`（`_PresentationAdapter` 读 `window.isVisible()`）——
     隐藏态不切联动动画。
   - `PetHandle.animations()`（`PetHandleImpl` 走 `catalog.names_for(GraphType.ACT)`）——
     联动动作池按角色真实动作名挑选。
   - `ui/icons.py` 新增 `agent` 图标（菜单/设置页共用）。
2. 13 个 `ai_agent_*` 全局键（`GLOBAL_CONFIG_KEYS` + `DEFAULTS` + `_normalize`）：
   总开关/两个来源/自定义列表/动画/过程气泡/完成通知/切换间隔/音效四键；
   自定义条目清洗 `_agent_links()`（key 校验、去重、≤8、保留 `dsh` 键）。
3. `ai.agent` v1.0.0（host-only）：
   - `protocol.py`：`state` 优先、`event` 查表（Claude hooks + DSH 事件 + 裸状态名）、
     `turn/end` 带 `aborted/blocked/max_tokens/unknown` 收敛 idle、BOM/半行/4KB 上限。
   - `tailer.py`：`ByteTailer`（首次见到已存在文件跳到末尾、监视后新增文件从头读、
     单次 64KB、半行 ≤8KB、截断/轮转重读一代）、`GlobTailer`（`dsh*.jsonl`，
     启动快照判历史，≤8 文件按 mtime）。
   - `links.py`：`LinkEngine`，折叠多写者、去抖+节流、800 ms 完成确认、
     5 s 完成冷却、错误回合报「这轮好像没能跑完」、动作池 `写代码/吃Token` 交替 +
     每 3 次插播摸鱼、过程气泡 10/8/60 s、隐藏态不切动画、三档音效带冷却。
   - `runtime.py`：`Runtime` 协议（start/stop/close），单条轮询线程 1.5 s，
     配置每轮现读（含来源签名重建），解析结果经 `scheduler.call_later(0, …)` 回 GUI；
     关闭期间继续推进偏移（重新开启不回放）；`commands={"agent_toggle"}`。
   - `settings_page.py`：H2 + 5×H3（总开关 / 事件来源 / 动画与气泡 / 音效 / 诊断），
     控件改动即时写全局配置，`discard_changes()` 从打开时快照回滚，诊断面板列出
     来源目录与最近一行事件，「发送测试事件」写 demo 事件走完整链路。
   - 菜单贡献 `ai.agent:enabled`（label「Agent 联动」，`checked` 读 `ai_agent_enabled`）。
4. 菜单模板在两个副本（JSON + `BUILTIN_DEFAULT_LAYOUT`）都插在 `ai.chat:proactive`
   之后，旧布局由既有 `_merge_template_actions()` 幂等补入。
5. 安装器：`mod_agent` 任务 `Flags: unchecked`，勾选才写 `{app}\modsi.agent` + `.trusted`。
6. 已知取舍：完成态不回「待机」动画（Core 没有 `request_link_idle` 等价 API），只
   `release_loop()`；一次性动作播完由行为链自然接管。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **1426 passed**（基线 1356，新增 70）。
- `.venv/Scripts/ruff check pet/ tests/ petcore/ examples/petcore-mods/` → All checks passed。
- `.venv/Scripts/python -m petcore --check` → exit 0，`menu_template=json`。
- 隔离 root 安装冒烟：`--root .scratch/agent-root --portable mods install examples/petcore-mods/ai.agent`
  → 装好后 `allow_feature_mods=false` 时如实报 `ai.agent: feature mods disabled`；
  打开 `allow_feature_mods` 后 `mods=[ai.agent 1.0.0 enabled]`、`diagnostics: []`。
- 源码树端到端（真实 `Config` + 真实 `QtScheduler` + 真实文件 + 真实 mod 包，offscreen，
  `.scratch/probe_agent_e2e.py`）：三条事件（`UserPromptSubmit` / `PreToolUse(bash)` / `idle`）
  → `animations=['写代码']`、`bubbles=[('正在跑命令', False), ('干完活啦', True)]`、
  `states={'demo': 'idle'}`。`thinking→working` 间隔 1 s 被 2 s 节流，只切一次动作（预期）。
- 开销（`.scratch/probe_agent.py`）：`parse_line` 2.86 µs/行、`LinkEngine.handle` 4.19 µs/事件、
  追加 10 行的 tail 读取 0.18 ms、loader 导入 95 ms（启动一次性）。
- 真机 GUI 冒烟（`--root .scratch/agent-root --portable --allow-feature-mods --verbose`，
  15 秒后 kill）：四条事件全部按 `state=thinking → working → working → idle` 落到日志，
  无异常、无 `animations() failed`。**这一轮抓到两个只在真机才暴露的问题**：
  ① `_log(level=…)` 参数不存在（单元测试用替身 ctx 没调这条路径）；
  ② `PetHandleImpl.animations()` 用了不存在的 `GraphType.ACT`——异常被端口吞掉后
     mod 拿到空动作池，联动永远不切动作。两处都已修，并补 `test_pet_handle_animations_*
     use_the_act_graph` 两条回归（用真实 `GraphCatalog`）。

**未验证 / 风险**

- 未在真实 DSH 会话下长时间跑（本机桥接目录是否存在取决于用户是否装过桥接插件）；
  诊断面板会如实显示「目录缺失」。
- 未真机验收音效三档（需要勾选音效并触发一次完成/报错）。
- 未做写方安装（DSH 插件 / Claude hooks / Cursor / OpenCode 直读）、审批卡片、成本统计，
  见 ROADMAP §27「未做（c2.1）」。
- 打包/签名未重跑（本批次只改源码树与 iss）。

## L053 · 2026-10-23 · P5-a1：灵动岛 v1（胶囊 + 3 段 + 展开卡片）

**范围**：新增 `petcore/island/{__init__,segments,layout}.py`、
`petcore/platform/{sysmon,netmon}.py`、`petcore/ui/island.py`；改
`petcore/config.py`、`petcore/ui/{app,pet_window,menu_actions}.py`、
`petcore/ui/settings/{pages_core,coverage}.py`、
`petcore/menu_templates/petcore-default-v1.json`、`petcore/ui/menu_layout.py`；
新增测试 `tests/test_petcore_island_{segments,layout,sampling,window}.py`；
文档 SPEC §29、ARCHITECTURE §26、ROADMAP §28、parity、function matrix、
`petcore/AGENTS.md`、本 log + 索引、PR 报告 `PR-REPORT-PETCORE-ISLAND-2026-10-23.md`。

**改动说明**

1. **零 Qt 契约**（`island/segments.py`）：直接从主分支 `pet/island_segments.py`
   移植宿主侧那半（状态词表、`SegmentSnapshot`、盒宽自测量 + 字体指纹缓存、
   字段盒右省略护栏、`split_value_unit`、四态 `render_compact`、两级告警 + 3pt 滞回、
   `highest_severity`），砍掉第三方注册面（`SegmentDeclaration`/`register_segment`/
   `seed_thresholds`/`drop_thresholds`）。主分支同名单测 40 条原样移植、全绿。
2. **零 Qt 布局**（`island/layout.py`）：移植 `_InfoSeg`/`_SegPlacement`/
   `place_info_segments`（19px 槽位、竖线、双盒单位）、`elide_to_width`、
   `plan_info_row`（名字省略→隐藏→尾部折 `+N`→保底）、`apply_shrink`（按 id 折、
   chip 告警取当刻最高级）、`chip_segment`、`anchored_x`（三分区锚点）。
   差异：`_NETWORK_BOX_SAMPLE` 改成读 `netmon.NETWORK_BOX_SAMPLE`（本批网络段无延迟）；
   `_InfoSeg` 新增 `detail` 字段（卡片行素材，例如 `error_reason`），布局不看它。
3. **采样**（`platform/sysmon.py`、`platform/netmon.py`）：`CpuMeter` 首拍只建基线；
   CPU/内存共用一条 1 Hz 线程（间隔硬上限 1 Hz）；网络用
   `psutil.net_io_counters()` 差分 + EMA(0.5)，首拍返回 None、计数器回绕按 0，
   `format_rate` 5 列定宽。**刻意不做 UDP 延迟探测**：那需要 socket，而架构红 line
   把网络库锁在 `petcore/net/`；`format_network_slot` 只输出 `↓ … ↑ …`。
4. **窗口**（`ui/island.py`）：44px 高固定胶囊（内缩 6、圆角 = 高/2、宽 = 行自然宽、
   下限 120），深/浅/玻璃三套配色 + 五档强调色，自绘胶囊与面板（QSS 不参与）；
   点击展开/收起卡片、拖动即收起并夹回屏幕、松手写 `island_x/island_y`、
   展开悬停暂停 15s 自动收起；卡片一行一段（段名 / 值 · 详情），错误段写原因标 `crit`，
   展开态按**卡片宽**重排（放不下折 `+N`，不画到窗外）；隐藏/停用时停掉采样线程。
5. **配置**（13 个 `island_*`）：总开关、三个显示开关、信息位（时间/自定义）、配色、
   不透明度（0.4–1.0）、强调色、单击行为、指标白名单（`network/cpu/mem/gpu/fps`，
   去重保序 ≤8）、坐标（有限值 ±100000，否则自动定位）。
6. **接线**：`CoreHost.ensure_island()/apply_island_settings()/toggle_dynamic_island()`；
   `apply_live_settings()` 顺带刷新（设置页实时预览）；`quit_app()` 停线程；
   `PetWindow.toggle_dynamic_island()` 转发；菜单项 `dynamic_island`（`pet_controls`
   内、`edge_probe` 之后，默认可见）；设置页「外观与交互 → 灵动岛」（7 行）；
   `coverage.py` 登记落点。
7. **真机渲染修正（抓图发现，已修）**：状态点原来按「窗口右边 − 内缩」反推，
   比内容右缘多退一个间距 → 压到末段上；改成按行计划预留的 trail 槽（`end + STATUS_GAP`）。
   同时补上展开态整改：面板背景（原来透明）、行按卡片宽重排、卡片文字颜色跟随配色、
   纯 glyph 段在卡片里显示中文名。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_*.py tests/test_architecture.py tests/test_pr_report_discipline.py tests/test_ci_workflows.py -q`
  → **1541 passed**（基线 1430，本轮 +111：segments 40、layout 17+2、sampling 33、
  window 21）。
- `.venv/Scripts/ruff check pet/ tests/ petcore/ examples/petcore-mods/` → All checks passed。
- `.venv/Scripts/python -m petcore --check` → exit 0。
- 真机渲染探针（`.scratch/probe_island_real.py`，真字体 + 150% DPI）：收起 434×44 逻辑
  （651×66 物理），内容 `深深 | 22:30 | ↓1.2M ↑340K | CPU 87%(warn) | 内存 61% •`；
  展开 349×205，行 `('primary','network','cpu','chip')`、level 4（末尾折 `+1`）。
- 整程序冒烟（`--root .scratch/island-app --portable --verbose`，9 秒）：
  `island apply: metrics=['network','cpu','mem'] style=dark`，0 错误 0 traceback。

**未验证 / 风险**

- 混合 DPI 双屏、真实多屏迁移未复核（只按 `screen.availableGeometry()` 做逻辑像素）。
- 卡片行未做 tooltip/无障碍描述（主分支有），长错误原因会被截断显示。
- 网络段没有延迟读数（架构红线），要延迟得先在 `petcore/net/` 加探测端口。
- 打包未重跑：新增的是纯 Python 模块，PyInstaller 静态分析能收到；`psutil` 早已在构建脚本。


## L054 · 2026-10-24 · 已复现问题收口：安装、菜单、采样与 Agent

**范围/理由**：执行既有能力质量计划；Python3.11清理失败不能吞、Qt子菜单不能失主、
GUI停用不能等阻塞读取也不能丢线程引用。新增世代隔离采样器，布局折叠同步采样需求；
Agent 同类阻塞/迟到回调已复现后修复，不改变默认开关，不启动 P4-c3。

**文件（相对本轮基线累计 numstat；含后续托盘刷新回归）**

| 文件 | 增/删 |
|---|---|
| `petcore/mods/install.py` | +27 / -14 |
| `petcore/platform/sampling.py` | +135 / -0 |
| `petcore/platform/sysmon.py` | +25 / -32 |
| `petcore/platform/netmon.py` | +28 / -33 |
| `petcore/ui/menu_model.py` | +11 / -4 |
| `petcore/ui/menu_actions.py` | +3 / -3 |
| `petcore/ui/app.py` | +8 / -2 |
| `petcore/ui/island.py` | +7 / -3 |
| `examples/petcore-mods/ai.agent/host/runtime.py` | +55 / -22 |
| `tests/test_petcore_install.py` | +92 / -0 |
| `tests/test_petcore_monitor_lifecycle.py` | +261 / -0 |
| `tests/test_petcore_island_sampling.py` | +2 / -0 |
| `tests/test_petcore_island_window.py` | +49 / -4 |
| `tests/test_petcore_menu.py` | +33 / -0 |
| `tests/test_petcore_tray.py` | +26 / -0 |
| `tests/test_petcore_agent_mod.py` | +101 / -0 |

**验证**：menu red11→green32；tray刷新 red1→green33；install red7→green35；
island red2→UI green88；monitor red12→related140；Agent red5+2→green79。
准确命令与输出文件见 [质量审查报告](PR-REPORT-PETCORE-QUALITY-REVIEW-2026-10-24.md)。
**限制**：取消不是强杀 OS 读取；永久阻塞只保留旧 daemon，不启动重叠线程；整仓门禁另记 L056。

## L055 · 2026-10-24 · 逐域后台生命周期与资源审查修复

**范围/理由**：HTTP/HTTPError 确保 close；Speech 错误回调回GUI；天气/文件停止后不再发布，
线程列表剪枝，文件请求传 cancel；音乐停用保留阻塞SMTC线程且旧歌词不得跨代。
AI 请求按 cancel 身份发布，旧完成不能删新取消句柄；vision 停用可取消；proactive旧结果不清新busy。
Windows MSG 用真实结构读取，修64位HWND高位误当消息ID。没有添加网络/常驻线程。

**文件（相对本轮基线累计 numstat）**

| 文件 | 增/删 |
|---|---|
| `examples/petcore-mods/ai.chat/host/proactive.py` | +4 / -2 |
| `examples/petcore-mods/ai.chat/host/runtime.py` | +67 / -38 |
| `examples/petcore-mods/media.music/host/runtime.py` | +41 / -20 |
| `examples/petcore-mods/tool.file-reader/host/runtime.py` | +36 / -7 |
| `examples/petcore-mods/tool.weather/host/runtime.py` | +25 / -9 |
| `petcore/net/errors.py` | +19 / -12 |
| `petcore/net/http.py` | +11 / -9 |
| `petcore/platform/session.py` | +6 / -3 |
| `petcore/ui/ports.py` | +7 / -6 |
| `tests/test_petcore_ai_mod.py` | +120 / -0 |
| `tests/test_petcore_file_reader_mod.py` | +84 / -0 |
| `tests/test_petcore_http_port.py` | +21 / -0 |
| `tests/test_petcore_music_mod.py` | +62 / -0 |
| `tests/test_petcore_net.py` | +11 / -0 |
| `tests/test_petcore_proactive.py` | +23 / -0 |
| `tests/test_petcore_speech.py` | +70 / -0 |
| `tests/test_petcore_weather_mod.py` | +42 / -0 |
| `tests/test_petcore_session.py` | +37 / -0 |

**验证**：HTTP red4→green151；Speech red3→green66；天气/文件 red5→green38，
随后后台相关176 passed；音乐 red2→green37；AI身份/vision各red2、proactive red1→相关98passed；
MSG red3→green3，关联59 passed/1 skipped。所有原始输出在 `.scratch/petcore-quality-review/`。
**限制**：真实网络服务/TTS/SMTC播放器未使用账号验收；没有触发真实系统退出。

## L056 · 2026-10-24 · 五域审查证据、主题测试隔离与阶段口径

**文件**：`tests/test_petcore_p5.py` +9/-5：像素断言原先只适用于亮色，暗色探针red1，
显式亮/暗两主题后菜单相关63passed；没有改产品QSS。文档更新 `petcore/AGENTS.md`、
`petcore/README.md`、`examples/petcore-mods/README.md`、`docs/PETCORE-SPEC.md`、
`PETCORE-ROADMAP.md`、`PETCORE-MAIN-PARITY-BACKLOG.md`、`PETCORE-ANIMATION-BACKLOG.md`、
`PETCORE-LOG.md`/`PETCORE-LOG-INDEX.md`/`INDEX.md`；两份历史PR报告仅追加范围纠正，保留原文。
新增 `PR-REPORT-PETCORE-QUALITY-REVIEW-2026-10-24.md`；逐文件原因及完整增删行数以该报告为准。

**口径**：P4-c2只读Agent、P5-a1已实现；待办调度/农历/48签/Agent写端/灵动岛二阶段未做。
设置X保存，取消/Esc恢复；不把选定petcore测试说成仓库全量；不启动下一阶段。

**验证/风险**：15s预热+60s×3采样前后实测；Windows125%单屏隔离源码运行与30轮资源检查；
Python3.12仅stdlib安装/覆盖/卸载/只读清理冒烟（无Qt/pytest）。CPU高负载三遍与最终测试数字
见报告；整仓存在旧路径兼容/菜单/编码失败与设置退出顺序相关原生崩溃，尚未全绿。
不得把本条作为合并/分发验收通过。准确未闭环项和继续断点在 `.scratch/petcore-quality-review/HANDOFF.md`。

## L057 · 2026-10-24 · P4-c3 A：整仓退出阻断与兼容性收口

**边界**：主代理串行，保留上一轮48个未提交文件。开始快照与当前原件校验在
`.scratch/petcore-p4c3/baseline/` / `preserved-baseline.json`；原48文件均保留，
其中仅5份阶段/索引文档追加本批内容。无提交、推送、发布或系统配置变更。

**根因与改动**：`pet/app.py`对子窗口直接`deleteLater()`，去除可在父对象销毁后调用
失效QObject的零延时singleShot；`pet/sprite_menu.py` / `pet/overlay_shell.py`子菜单显式绑定父菜单。
`pet/frameseq_provision.py`私有L8掩膜用字节读取兼容Pillow11；新增像素测试辅助器，保留5族原断言。
新增独立进程销毁/真实两测试顺序回归与菜单GC/释放回归。历史品牌门禁仅精确允许旧报告两行真实
分支引用，新增锁范围测试；没有修改该报告正文、全局Qt补丁、版本降级或新增skip。
逐文件原因及本批/对HEAD两种增删行数见[本批PR报告](PR-REPORT-PETCORE-P4C3-A-2026-10-24.md)第二节。

**环境**：项目内`.venv`为Python3.11.1，Qt6.11.1/Pillow11.2.1；从原requirements安装，
约束/freeze/pip-check保存在scratch，未改全局Python或提高最低版本。原环境OCR失败因缺
omegaconf与OpenCV发行名不匹配，独立环境依赖/OCR族68passed，pip check无冲突。

**验证**：旧失败族25failed→关联Pillow/文档260passed；原退出码0xC0000005，新增回归4failed→
设置/菜单92passed。完整无路径过滤pytest：**9716passed、20skipped、15warnings，1315.19s、exit0**；
原始full-a-1.txt/XML/JSON保留，没有用分段结果拼接全量。20skip逐项记录；其中bash/ffmpeg
仅PATH缺失的5项通过隔离工具补测5passed（27.38s），不改写原全量统计。
20个自有CPU负载进程下连续三遍各143passed（97.00/100.87/98.81s），负载99.6–99.9%，均exit0。
15s预热+60s×3菜单前后实测：构造三轮均值0.6277→0.6328ms，销毁0.07942→0.07904ms，
旧子菜单180/180失效→0/180，遗留菜单均0；不宣称性能更快。最终Ruff通过，
架构/文档/公共回归门禁387passed（15.58s），包含本轮新增报告，均exit0。

**实机与风险**：Windows原生隔离设置/菜单30轮及100轮均正常退出；petcore源码菜单/托盘、
设置保存取消、双宠、岛折叠/隐藏停止采样与30轮资源检查通过，退出后Python线程仅MainThread。
旧设置100轮RSS约145→182MiB，但活QWidget为0、Qtwrapper恒423；tracemalloc追加60轮RSS下降，
既有构造位置有约342KiB Python留存。没有把“无活窗口增长”说成“已排除内存泄漏”。
其他平台/真实TTS/安装包/分发仍未验收，详见报告限制。此前质量报告仍保留当时失败记录。

**后续**：A功能退出门已过；B通用接口、C待办、D节日生日、E48签及候选分发尚未实现。
不得用本条为新功能或候选包验收背书；交接在`.scratch/petcore-p4c3/HANDOFF.md`，后续从B开始，不跳到发布。


## L058 — 2026-10-24 — P4-c3 B通用提醒与共享语音端口

- 实现按slot绑定展示、真实气泡/托盘交付、DND有界跨扩展单摘要，以及有界单语音通道、真实结束回调、按token/owner/slot取消和可撤销让位规则。
- 不将业务日程放Core；保留旧on_done/手动force语义。LoadedMedia门控修复独立进程实际复现的立即播放取消阻塞。
- 修改文件/增删与证据见[本批报告](PR-REPORT-PETCORE-P4C3-B-2026-10-24.md)；保留baseline-b原62文件差异。
- 最终重点68passed；整仓9729passed/20skipped/14warnings、pytest exit0；高负载三遍32passed。Windows隔离双宠/隐藏通知/汇总/设置/30轮/退出及15+60秒前后各三遍性能通过。scratch回显编码错误单列说明，不改写测试原始结果。
- 限制：无真实TTS、物理通知点击、其他Python/平台/双屏/候选包证据。后续C→D→E串行推进，无发布。


## L059 — 2026-10-24 — P4-c3 C待办调度与独立持久化

- 实现slot隔离、一次性/每日/提前/到期、10分钟宽限与高水位去重、无损旧清单迁移、非模态CRUD和设置取消不回滚触发状态。
- Core0.2.0/API1，todo1.1.0；逐文件增删、TDD与后续性能/实机见[C报告](PR-REPORT-PETCORE-P4C3-C-2026-10-24.md)。
- 模型11passed、功能18passed、关联95passed/13.05s/exit0；Ruff通过。累计全仓、高负载与Windows综合仍待C–E冻结，不沿用B结果。
- 下一批D历法/生日，随后E48签；无子代理/提交/发布。


## L060 — 2026-10-24 — P4-c3 D节日、节气与生日

- 本地tracked纯规则/文案移植，46节日/节气规则、slot版本化调度、默认关闭、独立生日MM-DD与让位规则；不import旧pet业务、不加动画开关。
- fun.festival1.1.0；逐文件增删/来源/风险与证据见[D报告](PR-REPORT-PETCORE-P4C3-D-2026-10-24.md)。
- d-red1collectionerror→60passed；关联126passed/14.54s0、Ruff通过。综合性能/Windows/全仓待最终C–E冻结；进入E48签及chime最小适配。


## L061 — 2026-10-24 — P4-c3 E：48签、语音联动与C–E联合验收

- 实现稳定48签/档位权重/无放回轮次、全宠同日共享与旧daily迁移；每宠设置与目标展示不全局化。
- 新增真实播放结束后的2.8秒揭签/6秒等待上限、完整签卡、首次互动提示、最多两条可取消预热；只改chime共享语音/让位与晚回调所需部分。
- TDD同时关闭同步语音拒绝导致todo回调未绑定token、失效目标让抽签任务卡住、quiet期间继续第二条预热、720px新增页裁切，以及动态历法依赖遗漏。无全局Qt补丁。
- 关联179passed；追加布局6passed、跨进程与配置回归15passed；Windows隔离源码30/120循环和真实PCM结束时序正常退出。最终整仓9837passed / 20skipped / 15warnings / 1565.27s / exit0，petcore/公共门1662passed，CPU高负载3×86passed、15+60秒前后各三轮性能完成；精确数字见[E报告](PR-REPORT-PETCORE-P4C3-E-2026-10-24.md)。
- 逐文件/增删见E报告，C/D原始切片表分别回填其报告。原48文件和各批快照保留，无提交/发布/真实账号/系统设置修改。
- 交付止于E；分发包/远程清单/下载加固/公开发布不在本轮，缺口不得标成完成。

- E收尾追加：真实FeatureManager卸载/新建runtime复现阻塞预热重复线程，单owner进程级准入修复；红1failed→45passed，随后重新原生/压力/性能/全部最终门禁，未复用修复前结果。


## L062 — 2026-10-24 — 分发阶段详细交接与本批提交交付

- 用户要求为较弱继任模型准备下一阶段计划，允许继任使用多智能体，并将A–E及本次交接提交到对应远程分支。本模型仍串行，不启动分发实现。
- 新增[详细计划](superpowers/plans/2026-10-24-petcore-p4c3-distribution.md)：T00–T09、公共接口、三组不重叠worker写集、真实源码缺口、TDD种子、安装恢复/资源预算/构建与发布边界。更新市场/路线图/文档索引并建立本地scratch任务卡。
- 本批为文档及一处测试文件末尾空行清理（AST不变）；逐文件增删、复验结果与提交号追踪见[交接报告](PR-REPORT-PETCORE-P4C3-HANDOFF-2026-10-24.md)。同一提交包含既有质量及A–E产品改动，其性能与Windows证据仍以各批原报告为准，不能扩大纯文档豁免。
- 远程核对：origin对应MerZlin/dsh-pet-indesktop，分支feat/petcore-vpet-architecture；fetch后HEAD与FETCH_HEAD无分叉。提交前复跑整仓9837passed / 20skipped / 14warnings / 1215.63s / exit0，高负载三遍各86passed（CPU99.9/100/100%），文档/公共架构300passed与Ruff通过；最终文档另复验。真实输出见报告；不强推、不合并、不上传Release。

- 提交前仅清理新历法测试末尾两行空行（AST一致、52passed）；用户要求取消重复全仓，已停止自有测试/等待进程。沿用本轮已完整运行的全仓/三遍负载，取消运行不计为通过。

- 主交付提交 `b77d4436ff623594eb4419ae9cbb2e1143657bd9`：130文件，+9423/−801，含原有质量修复、A–E及本批交接；本行与索引/报告为同批提交号回填。精确推送目标仍为origin对应仓库的 `feat/petcore-vpet-architecture`，不创建Release或合并main。

## L063 — 2026-10-24 — 动画画质评估与串行执行任务书

**授权与边界**：用户仅要求记录可交给较弱模型执行的计划；本批不实施 DPR 修复、
不新增产品测试/性能探针，不改源码、配置或素材，不提交、推送或发布。

**改动**：新增[评估与任务书](PETCORE-ANIMATION-QUALITY-ASSESSMENT-2026-10-24.md)，
固定本地 `7ab09683` 与对方 `9ce91ec8`；保留前轮会话的 105/106 素材同源、150% DPR、
Q70 单帧误差与缩放微基准，明确不是本批重测，也未核验对方发行二进制。
T00–T06 写明文件/函数、前置条件、命令、预期结果、停止条件与交接模板；未来任务全部未开始。
同步总索引、动画 backlog、素材流水线互链及日志索引；不改变现行生产编码档位或既有规范。

**逐文件增删**：`docs/PETCORE-ANIMATION-QUALITY-ASSESSMENT-2026-10-24.md`（新增）+381/−0；
`docs/ASSET-PIPELINE.md` +4/−0；`docs/INDEX.md` +3/−2；`docs/PETCORE-ANIMATION-BACKLOG.md` +4/−0；
`docs/PETCORE-LOG.md` 与 `docs/PETCORE-LOG-INDEX.md` 为本条目自身追加（+17/−0、+2/−0）。

**验证**：同批文档/架构门 `pytest -q tests/test_petcore_docs.py tests/test_pr_report_discipline.py
tests/test_architecture.py tests/test_petcore_architecture.py tests/test_ci_workflows.py` = **363 passed**；
`ruff check .` All checks passed。纯文档不改变运行行为，未跑全量 pytest、性能与 GUI；
整仓复跑见 L064。风险与下一步：任务书尚未执行，继任必须重新核对环境与基线，
不能以历史数字宣称修复完成；完整原始调查输出仅在会话中，后续须生成自己的文件证据。

## L064 — 2026-10-24 — 分发计划本机环境校正 + 整仓复跑

**授权与边界**：用户指出分发 T00–T09 计划里的环境事实来自另一台电脑，要求按本机适当优化，并重跑一次整仓；同时明确动画任务书（L063）保留但不实施。本批只改文档中的环境事实，不改分发实现、协议、版本、构建脚本或任何产品/测试代码；L063 的「逐文件增删 / 验证」两处占位按同批实际证据补齐（见 L063），动画任务本身仍未启动。

**改动**：
- `docs/superpowers/plans/2026-10-24-petcore-p4c3-distribution.md`：Global Constraints 换成实测本机事实——工作区 `E:\Work\dsh-pet-0`、Shell `pwsh` 7（禁 5.1）、`git` 走 PATH、`.venv` = Python 3.12.10 / PySide6 6.12.0 / pytest 9.1.1 / psutil 7.2.2；补 PyInstaller 6.22.3、`tools\InnoSetup\ISCC.exe`、rapidocr 3.10.0 已就绪，删除"venv 无 PyInstaller / rapidocr 不可导入"旧前提；§0.3 命令块路径与解释器探针同步；T00 依赖探针、T08 冻结包前提、Tech Stack、§0.1 的 A 行、§12 矩阵统一改成"本机 3.12.10 主跑、最低支持 3.11 不抬、3.11 专有语义另补跑"。
- 未改 `scripts/build_petcore.ps1`、`packaging/`、`petcore/`、`examples/`、`tests/`。

**为什么不能只改路径**：`rapidocr` 可导入后，整仓 skip 清单里「rapidocr not installed」不再成立；PyInstaller 已在 `.venv` 意味着 T08 不必新建独立构建 venv。这两条会直接改变 T00 基线口径与 T08 的退出门，因此必须写进计划而不是留在会话里。

**逐文件增删**：`docs/superpowers/plans/2026-10-24-petcore-p4c3-distribution.md` +14/−11；`docs/PETCORE-LOG.md` / `docs/PETCORE-LOG-INDEX.md` 为本条目自身追加。

**验证**：纯文档批次。产品/测试零改动，故性能实测与 Windows 实机行为无变化，不重复采集。同机门禁：`ruff check .` 全绿；`python -m petcore --check` exit 0；文档/架构/PR 纪律/CI 门 **363 passed**；`tests/test_petcore*.py` + 架构/PR 门 **1664 passed**（Python 3.12.10 / PySide6 6.12.0）。

**整仓复跑（本批文档落盘后）**：`PYTHONUTF8=1 QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest -q --tb=short --junitxml=.scratch/petcore-p4c3-rerun/full-rerun-20261024-162458.xml`，实际 **9841 passed / 18 skipped / 20 warnings / 1247.57s / exit 0**，XML 9859 例、failure/error 均 0。相对 E 报告（9837/20/15warnings）：收集 +2 例，skip −2 —— 那两条是 `test_agent_link`/`test_final_cleanup` 之外的「缺 bash」条件项，本机 Git Bash 可用后已实际执行并通过；本机 `rapidocr` 可导入，因此不再出现「rapidocr not installed」跳过。18 条 skip 全部来自旧 `pet/` 与平台/素材条件（符号链接权限 3、缺 ffmpeg 3、GIF 素材未生成 1、需真实前台窗口 2、素材未供给 1、POSIX 2、macOS 2、Windows 无 `tzset` 1、Cocoa 1、headless 截图 1、opt-in 声卡 1），petcore 域无 skip。原始输出与 JUnit 见 `.scratch/petcore-p4c3-rerun/`（gitignored）。

**未验证/风险**：计划里的发布链路、候选 ZIP、SAC 拦截与 3.11 子集仍未执行；本机 SAC 仍会拦未签名新构建。下一步按 T00 基线开始，先复核环境探针再派 worker。

## L065 — 2026-10-24 — P4-c3-D1/T01 分发契约冻结

**授权与边界**：用户批准 D1（T00–T07）。本批只冻结跨模块契约，不改默认市场源、不改 Core/API/mod 版本、
不改任何业务行为；T02/T03/T05 由 worker 并行、T04/T06/T07 随后。

**改动**：新增 `petcore/contracts/archive.py`（`ArchiveLimits` / `BudgetExceeded` / `MARKET_ARCHIVE_LIMITS` = 64MiB / 256MiB / 10000）、
`petcore/contracts/market.py`（`PackageOrigin` + `writes_trusted_marker()`）、`petcore/net/market_transport.py`
（`fetch_artifact` 签名接通既有下载，下载后复核压缩体积）；扩展 `petcore/contracts/http.py`
（`TransferSpec` / `TransferReport` / `ResumePolicy`，HTTP 默认只允许 https）；`petcore/market/install.py`
增加 `origin` 参数并在来源无授信资格时剔除包内 `.trusted`（防标记走私）。文档：MOD-FORMAT §18、MARKET D1/T01 节、SPEC 边界表。

**逐文件增删**：`petcore/contracts/archive.py` +54、`contracts/market.py` +28、`contracts/http.py` +52、
`net/market_transport.py` +66、`market/install.py` +18、`tests/test_petcore_distribution_contracts.py` +211、
`docs/PETCORE-MOD-FORMAT.md` +47、`docs/PETCORE-MARKET.md` +14、`docs/PETCORE-SPEC.md` +13（均为 +/−0，除文档外无删除）。

**验证**：契约测试 **11 passed / 1.73s**；市场相关 7 个测试文件 **63 passed / 11.09s**；`ruff check petcore tests` 全绿。
loopback 下载 4096 字节落盘且 `.part` 清理；2048 字节对 1024 上限抛 `BudgetExceeded(kind=compressed)` 且不留文件；
`market`/`local-zip` 装完无 `.trusted` 且消息含「已移除」，`bundled` 保留。

**性能**：无稳态路径变化（预算对象只在市场调用时构造，`origin` 分支仅一次 `exists()`）；T00 已采
`before-perf.json`，T01 标「新增路径无旧对应」，after 对照留 T09。

**未验证/风险**：`fetch_artifact` 的体积复核在下载之后，挡不住大文件先落盘（T02 移进读流）；
`open_pack`/`install` 的 `limits` 尚未落地（T03），**解包预算此刻不生效**；`origin` 只做标记剔除，
授权与事务仍归 T04。不得据此声称分发已可用。

## L066 — 2026-10-24 — P4-c3-D1/T02+T03+T05（三 worker 并行）

**授权与边界**：主模型串行完成 T00/T01 后，按批准计划派 3 个不重叠写集 worker 并行；主模型复核 diff、
补契约口径并集成。worker 未提交、未推送、未跑整仓、未改文档。本批不改默认源、不改版本、不改 UI。

**改动**：
- T02（`94d80650`）：`net/market.py` +378/−48、`net/market_transport.py` +25/−14、新增安全回归 +670、
  `contracts/http.py` +7/−2。206 按 `Content-Range` 起点对齐才追加、416 需本地长度与总长一致、压缩预算移入读流、
  跳转受跳数/协议/主机三重约束、所有路径关闭响应、取消保留 `.part`。
- 契约修正（主模型）：发现「同主机」会拒绝 GitHub Release 的 `github.com → objects.githubusercontent.com`，
  增加 `TransferSpec.allowed_hosts`（默认空 = 只同主机），并把 `resumed_from` 收窄为「仅区间对齐时非零」；MOD-FORMAT §18.2 同步。
- T03（`359446b5`）：`mods/install.py` +55/−10、新增 +245。`open_pack/install(limits=)`、解包前预检条目与声明展开、
  写入按实际字节计数（防声明造假）、失败清 staging、`limits=None` 行为不变。
- T05（`34a247cb`）：新增 `scripts/build_petcore_extensions.py` +549、`scripts/verify_petcore_extensions.py` +373、
  测试 +398、`.gitignore` +2。白名单 + 固定元数据 + 排序，两次构建 sha 相同；校验器独立重算并拒绝篡改与 `.trusted`。

**验证**：T02+T03+T05 与关联族 `46 passed / 18.04s`、`62 passed / 8.91s`；`ruff check petcore tests scripts` 全绿；
真实构建 4 包（19169 / 41454 / 9655 / 17522 字节，`excluded unknown=0`），`verify` **4/4** 独立复跑通过。
worker 红证据：旧实现 18 failed、缺 `limits` 关键字 8 failed、缺模块 exit 2。

**性能**：无新增线程/定时器/轮询；新增成本仅在市场调用路径（每 206 一次头解析、每 64KiB 一次计数、每次解包一次
`infolist()`、每次 3xx 一次比较）。T00 before 基线已在 `.scratch/.../before-perf.json`；after 对照按计划留 T09，
本批不声称更快。

**未验证/风险（关键）**：① `market/download.py` 仍走 `download_to(policy=None)`，**逐跳加固尚未进生产路径**，T04 必须切到
`fetch_artifact`；② `install_package` 的 `open_pack` 仍未传 limits，**市场解包预算尚未生效**；③ 多 URL 回退未实现；
④ 无真实 HTTPS/代理/CDN 实机；⑤ `install()` 仍以 `(False, msg)` 代替抛异常，T04 若要分类需在 `open_pack` 层拦。

## L067 — 2026-10-24 — P4-c3-D1/T04 身份·授权·事务

**边界**：只把市场安装接到 T02/T03 的加固上并补齐交叉校验与事务一致性；不改版本、不改默认源、不改 UI。

**改动**：
- 接线：`market/download.py` 的 `_fetch_one` 在 fetcher 暴露 `fetch` 时走 `HttpFetcher.fetch → fetch_artifact`，
  构造 `TransferSpec`（size / GitHub CDN 允许列表 / 超时）；只实现 `download` 的替身保持旧路径。
  `download_artifact` 与 `install_package` 新增 `limits`（默认 `MARKET_ARCHIVE_LIMITS`）并下传到 `open_pack`。
- 交叉校验：`verify.verify_manifest` 增加「能力在已知表内」「能力 ⊆ 索引声明」「api_version 一致」
  「manifest.core_requires 满足当前 Core」四项，错误点名不一致字段。
- 事务：锁写失败由「已安装但写锁失败」改为 `_rollback_failed_commit()`——有备份换回旧版，无备份删除新装目录，
  消息如实写「已回滚」/「回滚失败」；`BudgetExceeded` 被捕获并转成 `InstallOutcome(False, …)`。
- 契约：新增 `TransferSpec.allow_loopback_http`（默认真），回环判断放进 `net/market_transport.py`
  ——`market/` 不能 import `urllib`（架构门），这也顺带修掉了首版实现踩红的那条。

**逐文件增删**：`market/download.py` +60/−3、`net/market.py` +8/−0、`net/market_transport.py` +13/−1、
`contracts/http.py` +3/−0、`market/install.py` +32/−8、`market/verify.py` +35/−2、
`tests/test_petcore_market_install.py` +180/−0、`tests/test_petcore_market_transport_security.py` +17/−1、
`docs/PETCORE-MOD-FORMAT.md` +4/−4。

**验证**：市场族 58 passed / 13.78s；指定四文件 57 passed / 23.70s；全量 petcore + 公共门 **1738 passed / 123.00s**；
`ruff check petcore tests` 全绿。行为实测：本地 http 索引 + 真实 `HttpFetcher.fetch` 的 CLI `list→install→update→rollback`
通过；`allow_loopback_http=False` 时同一回环 URL 在连接前被拒且服务端 0 命中。

**性能**：无新增线程/定时器；安装路径多一次 `getattr` 探测与 `TransferSpec` 构造，下载多一次临时 staging
创建/删除与 `os.replace`；校验为集合差 + 一次版本比较。无旧同工作量可对照，after 留 T09。

**未验证/风险**：真实 HTTPS/CDN/代理下载未跑；设置页与 CLI 尚未暴露 `limits`；`install()` 对本地目录仍返回 `(False, msg)`
不抛异常；目录来源不套预算；锁失败后的 UI 重载留 T06/T07。

## L068 — 2026-10-24 — P4-c3-D1/T06 根索引·file: 链路·市场页销毁

**边界**：只加待发布根索引与离线读取链路、修设置页销毁时的线程生命周期；不改版本、不建 tag、不上传资产、不改 UI 版式。

**改动**：
- 新增根 `extensions-index.json`（137 行）：由 T05 `build_index(local=False)` 从真实候选清单生成，
  四包 `blocked=true`（理由「待发布：候选产物尚未公开」），每个版本带真实 size/sha256 与计划中的 Release URL。
- `market/model.py`：`normalize_index_url` 接受 `file://`；`market/source.py`：显式 `file:` 源**不回落**公网源。
- `net/market.py`：`fetch_index_file()`（`url2pathname` 在 net/ 内，守住架构红线）+ `HttpFetcher.fetch_index` 分支。
- `net/market_transport.py`：`file:` artifact 直接拷贝并按大小校验压缩预算，T07 本地验收由此可行。
- `ui/settings/page_market.py`：模块级 `_ORPHAN_JOBS` 持有运行中的索引线程到 `finished`；`refresh()` 在 `_disposed` 后短路。

**逐文件增删**：`extensions-index.json` +137、`market/model.py` +1/−1、`market/source.py` +3/−0、
`net/market.py` +22/−0、`net/market_transport.py` +29/−1、`ui/settings/page_market.py` +8/−1、
`tests/test_petcore_extension_index.py` +123、`tests/test_petcore_market_ui.py` +41。

**验证**：索引族 **6 passed / 0.67s**；索引+源+UI **22 passed / 1.15s**；UI 7 passed / 0.94s；`ruff check .` 全绿。
行为实测：`file:` 索引 CLI list 4 包 state=blocked exit 0；`install reminder.todo --allow-feature` exit 1、
消息含「待发布」且磁盘无 `mods/reminder.todo`；索引读取中被 dispose 后线程自行结束、迟到结果不写回、孤儿集合清空。

**性能**：`file:` 索引从「误走公网回落、约 42s」变为本地解析（测试集 0.67s）；artifact 为一次拷贝，无 socket；
销毁路径多一次 set 增删；无新增线程/定时器。

**未验证/风险**：索引四包仍 blocked，公开索引要等 Release；`RELEASE_REPO/TAG` 是拟定常量待 T09 确认；
阻塞式索引读取仍不可取消（8s 上限）；dispose 只保证不销毁运行中线程，不等同取消。

## L069 — 2026-10-24 — P4-c3-D1/T07 真实候选装卸·升级回滚·资源循环（D1 收口）

**边界**：验收批次。产品代码零改动；用 T05 真实 ZIP + `file:` 索引跑端到端与 60 次资源循环；不发布、不建 tag。

**改动**：新增 `tests/test_petcore_extension_candidates.py`（201 行，5 条）：本地索引可装、未授权被拒且零落盘、
四包 ZIP 安装后无 `.trusted` 且真实 `FeatureManager.load` 返回空 diagnostics、合成 `1.1.1` 的
`update → rollback → install` 三步与用户数据 SHA 不变、`doctor` 与 lock 一致。
scratch 探针 `.scratch/petcore-p4c3-distribution/t07/resource_loop.py` 记录 30× 装卸 + 30× 市场页开关。

**验证**：用例 **5 passed / 3.20s**（含一次四包构建）。资源循环 **2.54s**：RSS 70,651,904 → 81,752,064
（install 段 +1.63 MB 且收敛；page 段 +9.68 MB 但每 5 轮增量由 14.5 MB 递减到 1.2 MB），线程恒 4，
存活 QWidget 恒 0，staging/`.part` 恒 0。
探针自身曾误判「每页泄漏 69 个 QWidget」——补 `sendPostedEvents(DeferredDelete)` 后归零，属探针缺陷而非产品问题。

**未验证/风险**：全程 `file:`，无真实 HTTPS/CDN/断流；升级是改版本号的合成包，不是真旧版兼容矩阵；
`doctor` 不带 `--index-url` 仍回落默认源（既有语义）；原生设置窗手工点击、双屏/混合 DPI、非 Windows 未验。

**D1 状态**：T00–T07 全部完成。下一步 D2 = T08（Windows 冻结包 + 签名/SAC 决策）与 T09（性能 before/after、整仓门禁、发布准备）。

## L070 — 2026-10-24 — D2/T08 冻结候选包与开发证书签名

**授权**：用户选择「开发证书签名」并批准做 T08。本批不装系统、不发布、不改安全策略、不删既有构建产物。

**改动**：
- `scripts/build_petcore.ps1`：新增 `-OutputRoot` / `-PythonPath`；`--distpath/--workpath/--specpath`、`--check` 输出、
  exe 路径、Inno 源与输出全部跟随；拒绝仓库根与已含 setup 的目录；`-Clean` 仍只传 `--clean`。
- `packaging/petcore.iss`：新增 `MySourceDist` / `MyOutputDir` 覆盖变量（默认值保持旧行为）。
  **修复真实缺陷**：此前只重定向 Inno 输出，源目录仍指向根 `dist/`（本机有 832 MB 旧构建），
  候选包会打进旧代码；修后日志 3,816 行确认打包的是隔离构建。
- 新增 `tests/test_petcore_candidate_packaging.py`（6 条文本契约）；`docs/ONEDIR_PACKAGING.md` 补参数小节；
  `petcore/AGENTS.md` 补打包红线；新增 `docs/PETCORE-D1-ACCEPTANCE-2026-10-24.md`（D1 对外验收说明）。

**逐文件增删**：`scripts/build_petcore.ps1` +29/−8、`packaging/petcore.iss` +10/−2、
`tests/test_petcore_candidate_packaging.py` +63、`docs/ONEDIR_PACKAGING.md` +19、`petcore/AGENTS.md` +3、
`docs/PETCORE-D1-ACCEPTANCE-2026-10-24.md` +149、`docs/INDEX.md` +1。

**验证**：构建 exit 0；exe 15,079,368 B sha256 `dc40aa268ceb3f4c…`、setup 261,718,360 B `bc26e800044a2f14…`，
两者 `Get-AuthenticodeSignature` 均 **Valid**（`CN=DSH Pet Core Dev`）；Inno 编译 96.296 s，onedir 582 MB。
冻结包 `--check` **exit 0 / 715 ms / diagnostics [] / menu_template json**；冻结 `market` CLI 用 `file:` 索引
安装四个候选包全部 exit 0，`mods/` 四目录齐全；GUI 启动进程存活（96 MB）后按流程终止。打包契约测试 6 passed。

**未验证/风险**：安装向导只构建未安装（装机会写用户目录/注册表/自启，属 T09）；SAC 结论只对本次签名构建有效；
根 `dist/` 的 832 MB 旧构建未删；setup 内 `examples/petcore-mods` 勾选/不勾选的落盘差异未实测。

## L071 — 2026-10-24 — D2/T09 性能对照·整仓门禁·安装器验收·发布准备

**边界**：只做验收与发布文档；产品代码零改动；不建 tag、不传资产、不切默认源、不装到真实系统目录。

**改动**：新增 `docs/PETCORE-EXTENSIONS-RELEASE.md`（发布手册：产物摘要/三个先决确认/五步流程/逐步回滚/明确不做）
与 `docs/PR-REPORT-PETCORE-DISTRIBUTION-T09-2026-10-24.md`；`docs/INDEX.md`、`docs/PETCORE-ROADMAP.md`、
`docs/PETCORE-D1-ACCEPTANCE-2026-10-24.md` 补 T09 状态。探针（`after_perf.py`、`installer_acceptance.ps1`、
`task_matrix.ps1`、`stress.py`）只在 `.scratch/petcore-p4c3-distribution/t09/`。

**性能（before/after 同探针，3 轮 15s+60s）**：下载 32.739→32.485 ms、续传 33.141→33.214、解包 12.993→12.689、
本地安装 38.512→37.328、市场页 13.369→13.865；p95 下载 38.774→34.230、解包 15.060→13.630；CPU 中位 R1/R2 33.3%→33.3%，
R3 40.95%→33.3%，循环数 170–180→178–180。结论：无稳态回退，部分 p95 改善。

**验证**：整仓未过滤 `pytest -q` **9941 passed / 18 skipped / 20 warnings / 1220.48s / exit 0**（JUnit 9959，failure/error 0）；
安装器隔离矩阵：`/TASKS=` 空 → 0 包、`mod_todo` → 1 包 + `.trusted`、`mod_todo,mod_festival` → 恰好 2 包、
不传 `/TASKS`（两次）→ 0 包；四种用例卸载 exit 0、目录删除、HKCU 无残留。
高负载：7 个受影响文件在 20 个自有负载进程、每轮开机 CPU 100% 下三遍 **92 passed**（105.10 / 146.78 / 110.94 s，exit 0）。

**排查留痕**：最早一次手工调用装出 9 个带 `.trusted` 的包；改用 `.ps1` 固定参数后 5 次均为上表结果。
根因是 Git Bash/MSYS 把 `/TASKS=...` 改写成 `C:/Program Files/Git/TASKS=...`，参数未到 Inno——调用方式问题，非安装器缺陷。

**未验证/风险**：真实 HTTPS/CDN/断流未跑；安装器只验静默模式（向导点击、自启、覆盖升级未验）；
性能探针为 loopback 合成负载；整仓未在 20 负载进程下跑三遍；开发证书不能用于公开分发。

## L072 — 2026-10-25 — petcore 市场生命周期、授权与候选索引修复

**边界**：按当前审查计划关闭市场线程退出、断点续传、远程功能包预算、`file://` 授权、回滚语义和候选/发布索引混用六类阻断；不上传 Release，不改变默认公开源。

**改动**：应用级 `MarketJobRegistry` 持有索引/安装/回滚 `QThread`，页面销毁只取消并断开信号，退出阶段做 2 秒有界等待；下载把 `.part` 与元数据稳定存入市场缓存并保留可恢复状态；`effective_archive_limits()` 只给远程 `feature` 包套 64 MiB/256 MiB/10000 条目上限；`file://` 仅在显式本地索引、授权根目录和同根路径同时满足时可用，网络索引与重定向不能借机访问本机文件；回滚返回结构化 `RollbackResult`，恢复失败不再伪报成功；构建器默认生成 blocked 的 `candidate` 索引，只有显式 `published` 才解除 blocked。同步补充架构红线与故障回归测试。

**逐文件增删**：`git diff --cached --numstat` 实测：实现 `petcore/contracts/archive.py` +41/−0、`contracts/http.py` +5/−0、`market/cli.py` +11/−2、`market/download.py` +90/−6、`market/install.py` +160/−38、`market/source.py` +30/−5、`net/market.py` +37/−6、`net/market_transport.py` +103/−27、`ui/app.py` +8/−0、`ui/market_jobs.py` +82/−0、`ui/settings/page_market.py` +82/−18、`scripts/build_petcore_extensions.py` +25/−6；测试 `tests/test_petcore_extension_build.py` +6/−0、`tests/test_petcore_market_hardening.py` +311/−0、`tests/test_petcore_market_install.py` +17/−4。

**验证**：市场传输/安装/UI/远程预算/索引/构建/本批 hardening 联合 **90 passed / 19.56s**；其中新增市场阻断族 **51 passed / 8.46s**；后续完整门禁仍待本批全部代码与文档稳定后重跑。

**限制**：本批没有真实 HTTPS/CDN、真实 Release、冻结包或外部代理验收；网络、PySide6 与文件源的确定性回归不等同公开分发已完成。`_ORPHAN_JOBS` 仅保留为旧探针兼容符号，实际任务已由应用级 registry 持有。

## L073 — 2026-10-25 — WorkerHost 与 petcore DPR 渲染边界收口

**边界**：在市场阻断关闭后，补齐本轮计划中仍有明确证据缺口的两个运行时边界：真实 worker 会话握手/心跳/取消/代次和帧渲染物理像素/DPR；不扩展主分支不存在的动画语义，不删除旧 `pet` 兼容实现。

**改动**：`WorkerSession` 增加 READY/退出事件、显式握手等待、心跳超时收口和有界退出；`WorkerHost` 为同一 owner 维护代次，替换旧 worker 后拒收迟到消息、错误和退出回调。`petcore.ui.renderer.frame_pixmap()` 按窗口所在屏的 DPR 将逻辑尺寸换算为物理像素、写回 pixmap DPR，并保留镜像行为；`PetWindow` 帧入口传入 `screen_dpr(self)`。新增子进程 worker 及 offscreen Qt DPR 回归测试。

**逐文件增删**：`petcore/platform/worker.py` +79/−23、`petcore/ui/pet_window.py` +1/−0、`petcore/ui/renderer.py` +19/−7、`tests/test_petcore_renderer.py` +43/−0、`tests/test_petcore_worker.py` +90/−109。

**验证**：worker + renderer 聚焦族 **5 passed / 4.20s**；与市场 hardening 联合运行 **56 passed / 11.83s**；`ruff` 通过。真实 worker 使用当前 Python 子进程和 JSON 管道，Qt 测试使用 `QT_QPA_PLATFORM=offscreen`；未将旧 `pet` 的历史 DPR 测试冒充本次 petcore 实机验证。

**限制**：本机没有双屏/混合 DPI 实机条件，尚未验证真实窗口跨屏、Windows GPU/解码性能和冻结包运行；这些保留在最终报告的验证缺口中。

## L074 — 2026-10-25 — 重构收尾状态与最终交付证据

**边界**：记录本轮两个可独立回滚提交的实际收口范围，不把市场/Worker/DPR 的自动化测试误报为完整主分支 parity、双屏实机、候选安装器或公开 Release 验收。

**改动**：补充 `PETCORE-EXTENSIONS-RELEASE.md` 的 candidate/published 显式状态转换；更新 `PETCORE-MAIN-PARITY-BACKLOG.md`、`PETCORE-ROADMAP.md`、`PETCORE-SPEC.md` 的当前状态快照；新增 `PR-REPORT-PETCORE-REFACTOR-FINAL-2026-10-25.md`，并登记 `docs/INDEX.md` 与 `.scratch/petcore-refactor-final/HANDOFF.md`。产品代码对应提交为 `9e973b53` 与 `e371f92c`。

**证据**：市场聚焦族 90 passed / 19.56s；Worker + renderer 5 passed / 4.20s；联合市场/Worker/renderer/架构族 56 passed / 11.83s；Ruff `All checks passed!`；架构/文档门禁 316 passed / 4.60s；CPU 高负载三遍每次 12 passed（4.98s/4.97s/4.95s）；整仓 9951 passed / 20 skipped / 14 warnings / 1289.12s / exit 0；隔离根 `python -m petcore --check` 返回 0。

**交付**：`9e973b53`、`e371f92c`、`5c2ba786` 已按独立提交推送至 `origin/feat/petcore-vpet-architecture`，推送输出为 `6326e31c..5c2ba786`，返回码 0；未上传 Release、未推送 tag、未合并 main。

**限制**：PyInstaller、双屏/混合 DPI、macOS/Linux、真实外部 TTS、真实 HTTPS/CDN 和公开 Release 未在本机完成；默认 C 盘旧数据迁移的 `os.replace` 探针返回 WinError 17，已记录为环境/迁移缺口；不沿用历史报告冒充本轮通过。

## L075 — 2026-10-25 — 运行时迁移诊断与 Worker 生命周期收口

**边界**：只改 petcore/Core 与 reminder.todo 的已存在运行时接缝；补齐迁移结果诊断、schema 识别、原子写入失败留痕和 Worker 子进程的有界退出/非法消息拒收。不新增业务 worker，不改变旧 `pet` 实现。

**改动**：`petcore/config.py` 增加 `MigrationRecord`、状态集合、备份优先迁移和失败阶段诊断；`petcore/chat/session_store.py` 增加 schema/version 校验与诊断；`examples/petcore-mods/reminder.todo/host/store.py` 保留旧待办源并区分迁移/备份/写入/校验失败；`petcore/platform/worker.py` 增加 shutdown 锁、退出码、读管道线程有界收口和未知消息拒收；新增 `tests/test_petcore_refactor_final.py` 的迁移与 Worker 回归。

**逐文件增删**：`examples/petcore-mods/reminder.todo/host/store.py` +57/−13、`petcore/chat/session_store.py` +26/−4、`petcore/config.py` +169/−22、`petcore/platform/worker.py` +66/−21、`tests/test_petcore_refactor_final.py` +156/−0（新文件）。

**验证**：Ruff 全目录通过；编译通过；新增回归 6 passed / 1.00s；本轮受影响 petcore 联合族 136 passed / 23.24s；整仓本次门禁 9957 passed、20 skipped、15 warnings、3048.17s、exit 0。高负载三遍联合族均 136 passed，pytest 分别 29.44s、24.65s、27.28s；驱动脚本总耗时分别 31.15s、38.63s、28.45s。

**限制**：默认用户数据根的旧迁移仍需独立处理 `WinError 17` 环境探针；隔离数据根 `python -m petcore --check` 可通过。没有把旧 `pet` 测试结果当作 petcore 迁移验收。

## L076 — 2026-10-25 — 角色导入、媒体边界与点击生命周期收口

**边界**：补齐已有角色目录/ZIP 导入、媒体点击按下/释放 token、彩蛋头像/提示配置和关闭时音频取消；不引入新媒体格式、不删除旧 `pet` 兼容层、不新增 VPet LPS/PNG。

**改动**：`petcore/content/importer.py` 使用临时目录、有界 ZIP 解压、路径/符号链接拒绝、单根目录规范化和 no-force 原子安装；`petcore/media/click_sound.py` 增加 `ClickSoundPair` token 状态；`petcore/ui/pet_window.py` 将点击/拖拽/探头/关闭接入 token 生命周期；`petcore/ui/easter_egg.py` 使用配置头像并回退首图；新增回归覆盖 ZIP 路径穿越、重复导入和点击 token 幂等。

**逐文件增删**：`petcore/content/importer.py` +71/−9、`petcore/media/click_sound.py` +46/−0、`petcore/ui/easter_egg.py` +25/−3、`petcore/ui/pet_window.py` +36/−7。

**验证**：角色、彩蛋、点击音效、设置和新增 refactor 测试均纳入联合 petcore 族；联合结果 136 passed / 23.24s；Ruff 与 compileall 通过。ZIP 导入在真实本机文件系统执行，重复 ID 不覆盖原角色，恶意 `../` 条目不落盘。

**限制**：没有真实双屏/混合 DPI、冻结候选包或外部媒体服务条件；本批不声称媒体跨屏实机通过。

## L077 — 2026-10-25 — 已有 parity 设置、余额入口与 GraphType 菜单收口

**边界**：只补已有 Core 账户、设置和动画入口，不新增 provider、不扩展 Agent 写端、不改变默认开关和设置作用域。

**改动**：`petcore/ui/settings/pages_core.py` 增加 ZIP 导入入口；`page_interaction.py` 增加 `easter_egg_hint`/`easter_egg_avatar` 的实时预览、保存、取消和搜索；`page_api.py` 增加异步余额查询按钮、稳定错误反馈和 disposed 后迟到结果抑制；`menu_actions.py` 使用同一 `GraphType` 枚举增加摸头、说话、睡觉、启动、工作、悬空/抛掷的可选懒加载分组。

**逐文件增删**：`petcore/ui/menu_actions.py` +11/−0、`petcore/ui/settings/page_api.py` +73/−1、`petcore/ui/settings/page_interaction.py` +64/−0、`petcore/ui/settings/pages_core.py` +28/−8。

**验证**：API/账户/设置/覆盖 petcore 族 95 passed / 52.08s；与运行时、媒体和角色回归合计 136 passed / 23.24s；架构、文档和设置覆盖门禁 318 passed / 4.46s；Ruff 通过。余额失败只显示分类原因，不将失败伪装成 0；真实外部服务未调用。

**限制**：GraphType 分组按角色资源懒加载，缺资源时保持隐藏并回退已有动作；未把“所有角色都具备全部动画资源”写成通过。候选包、双屏、多平台和公开发布仍未验收。

## L078 — 2026-10-25 — 重构收尾文档、petcore-only 最终门禁与交接

**边界**：按用户最新要求，最终验证不再重复旧 `pet` 实现整仓门禁，只运行 `petcore` 测试、Ruff 和 petcore 专项文档/架构/设置覆盖/交付纪律门禁；不切换默认入口、不构建候选包、不上传 Release。

**改动**：更新 `PR-REPORT-PETCORE-REFACTOR-FINAL-2026-10-25.md`、`PETCORE-MAIN-PARITY-BACKLOG.md`、`PETCORE-ROADMAP.md`、`PETCORE-SPEC.md`、`docs/INDEX.md`，补齐实现/自动化/Windows 源码/待验证状态；新增 `.scratch/petcore-refactor-final/HANDOFF.md` 精确记录提交、命令、缺口和 SSH over 443 推送断点。

**逐文件增删（相对代码提交 `42856889` 的当前工作区实测）**：`docs/INDEX.md` +1/−1、`docs/PETCORE-LOG-INDEX.md` +1/−0、`docs/PETCORE-LOG.md` +11/−0、`docs/PETCORE-MAIN-PARITY-BACKLOG.md` +18/−0、`docs/PETCORE-ROADMAP.md` +13/−0、`docs/PETCORE-SPEC.md` +11/−0、`docs/PR-REPORT-PETCORE-REFACTOR-FINAL-2026-10-25.md` +103/−108；最终提交前再次核对 `git diff --numstat`。

**验证**：`tests/test_petcore_*.py` 由 PowerShell 显式展开后 **1479 passed in 132.94s (0:02:12)**；`tests/test_petcore_architecture.py tests/test_petcore_docs.py tests/test_petcore_settings_coverage.py tests/test_pr_report_discipline.py` **302 passed in 4.03s**；`.venv\Scripts\python.exe -m ruff check petcore tests scripts` → `All checks passed!`；`git diff --check` 在清理报告 Markdown 尾随空格后通过。此前已完成的一次整仓 **9957 passed / 20 skipped / 15 warnings / 3048.17s / exit 0** 仅保留为历史证据，不再重复。

**限制与下一断点**：本机探针为单屏/DPR 1.0，PyInstaller 未安装；双屏混合 DPI、候选包、macOS/Linux、真实 TTS/CDN/余额服务和公开 Release 仍未验收。下一步只做最终文档提交、SSH over 443 `fetch` + `merge --ff-only`，若远端无新提交则推送 `origin/feat/petcore-vpet-architecture`。

## L079 — 2026-10-25 — 候选包构建交接与弱模型执行说明

**边界**：将 PyInstaller/Inno Setup、Windows 候选包构建、隔离数据目录验收和证据留存交给另一台电脑执行；本机不安装打包工具、不构建冻结包、不上传 Release。后续测试范围继续按用户要求限定为 `petcore` 与必要的 petcore 专项门禁，不重复旧 `pet` 实现整仓测试。

**改动**：新增 `docs/PETCORE-CANDIDATE-PACKAGING-TASK-2026-10-25.md`（详细任务说明）和 `docs/PETCORE-CANDIDATE-PACKAGING-HANDOFF-2026-10-25.md`（可推送交接文档），按环境探针、独立 venv、petcore-only 门禁、onedir、候选 `--check`、Inno 安装器、实机冒烟、SHA/文件清单、停止条件和最终回传格式编排；另在 `.scratch/petcore-packaging-candidate/HANDOFF.md` 保留本地交接副本；更新 `docs/INDEX.md` 登记两份文档。

**逐文件增删**：本次提交前以 `git diff --numstat` 为准；产品代码、构建脚本和依赖声明均未修改。构建二进制、个人配置和探针输出只允许留在被忽略的 `.scratch` 路径。

**验证**：本次仅做文档/交接改动；提交前执行 `git diff --check`、`tests/test_petcore_docs.py`、`tests/test_petcore_architecture.py`、`tests/test_petcore_settings_coverage.py`、`tests/test_pr_report_discipline.py` 及 Ruff。既有 petcore 终态证据为 1479 passed、专项门禁 302 passed、Ruff 通过；PyInstaller、候选包、安装器、双屏和跨平台验证由继任电脑按任务说明实际执行。

**下一断点**：继任模型完成或阻断候选包构建后，回填真实工具版本、退出码、SHA、安装/卸载结果和验证缺口；候选验收不等于公开 Release。

## L080 — 2026-10-25 — petcore 摸头互动

**边界**：新增 petcore 桌宠的鼠标摸头互动，不修改旧 `pet` 实现，不新增动画引擎、线程、定时器、网络请求或菜单入口。仅在窗口可见、可交互且动作空闲时，使用角色 `head_box`（缺失时回退 `body_box`）检测头部内连续往返移动。

**改动**：新增纯逻辑 `HeadPatTracker`，按 4 px 单段、14 px 累计、反向向量点积 `<= -0.25`、1.2 秒轨迹窗口和 0.65 秒冷却判定；新增默认点击、自定义名称、全部合格单次动画三种选择及连续不重复选择。`PetWindow` 接入鼠标跟踪、逻辑坐标还原、透明像素过滤、忙碌/拖拽/投掷/click-through/隐藏/关闭/换角清理；`InteractionPage` 增加启用开关、模式、多选动画列表、全选/恢复点击/清空操作，配置按宠物 slot 保存并遵守 Save/Cancel/Esc 契约。

**逐文件增删**：`petcore/engine/head_pat.py` +167/−0（新文件）；`petcore/config.py` +31/−0；`petcore/ui/pet_window.py` +103/−1；`petcore/ui/settings/page_interaction.py` +202/−0；`tests/test_petcore_head_pat.py` +137/−0（新文件）；`tests/test_petcore_interaction.py` +71/−1；`tests/test_petcore_settings.py` +43/−1。以上为本轮代码/测试变更的 `git diff --numstat` 加新文件实际行数；最终文档与报告增删以提交前 `git diff --numstat` 为准。

**验证**：摸头/交互聚焦族 **24 passed / 1.10s**；设置聚焦族 **34 passed / 6.37s**；petcore 全部 `test_petcore_*.py` **1490 passed / 130.18s / exit 0**；`ruff check petcore tests scripts` 输出 **All checks passed!**；`python -m petcore --check` 返回 **0**。100,000 次纯逻辑更新耗时 **0.042175s**（约 **2,371,062 events/s，0.422 µs/event**）；设置开关/模式循环 30 次耗时 **0.235223s**（约 **7.841 ms/cycle**）。

**性能与资源**：实现只在已有 `mouseMoveEvent` 中执行轻量计算；不新增后台线程、Qt 定时器、网络或磁盘写入。设置列表只在页面刷新/角色变化时重建，不为每次鼠标移动分配持久任务。未进行旧 `pet` 测试。

**实机与限制**：本机本轮只执行 offscreen Qt 和 Core 检查，未执行真实 Windows 桌面鼠标摸头、click-through、拖拽/投掷和双 slot 可视化验证；因此“Windows 实机通过”仍为未验证，不能用自动化结果替代。动画资源缺失时由现有 catalog 结果决定不触发并节流记录诊断。

**提交**：实现与测试提交为 `2a5f80e9`；候选构建、安装器、Release 和 CDN 交由另一台电脑继续。

## L081 — 2026-10-25 — P5 灵动岛、余额、UI、性能与 Core 更新收口

**范围与设计**：本批只修改 `petcore`、`tests/test_petcore_*.py` 和必要文档，不运行旧 `pet` 整仓测试。实现 Dynamic Island P5-a2（停靠/展开/消息/余额/第三方段/折叠停采样/避让）、按 slot 的 `BalancePresenter` 与左键/右键/灵动岛共用余额入口、菜单/设置图标与 QComboBox 字体度量安全边距、1 Hz 采样与聚合性能计数、HTTPS 更新 manifest/ETag/镜像/Range/断点/校验，以及仅 frozen Windows 启动独立安装器的 Core 自更新边界。传输失败保留可复用 `.part` 状态，协议/大小/摘要失败清除断点；源码运行和非 Windows 不原地替换。

**逐文件增删口径**：实现文件包括 `petcore/account/__init__.py`、新增 `account/presenter.py`、新增 `performance.py`、新增 `update/{__init__,model,service}.py`、`cli.py`、`config.py`、`island/segments.py`、`net/http.py`、`platform/{netmon,sysmon}.py`、`ui/{app,island,menu_actions,menu_model,menu_style,pet_window}.py`、`ui/settings/{coverage,dialog,page_about,page_api,style}.py`；测试包括新增 `test_petcore_{balance,island_p5,menu_icons,performance,update}.py` 及 CLI/岛/设置相关扩展；文档同步 `PETCORE-ROADMAP.md`、`PETCORE-SPEC.md`、`PETCORE-MAIN-PARITY-BACKLOG.md`、`ONLINE-UPDATE.md`、`ONEDIR_PACKAGING.md`、`STABLE_BUILDS.md`、`INDEX.md`、本报告和 `.scratch/petcore-p5-complete/HANDOFF.md`。完整 `git diff --numstat` 见 `docs/PR-REPORT-PETCORE-P5-COMPLETE-2026-10-25.md`。

**验证**：`ruff check petcore tests scripts` 输出 `All checks passed!`；P5 聚焦族 `111 passed`，CPU 压力进程下连续三遍分别 `8.22s/7.29s/6.73s`；全部 `tests/test_petcore_*.py` 为 `1511 passed in 124.28s (0:02:04)`、exit 0；`python -m petcore --check` exit 0，报告 `frozen=false/can_auto_install=false` 且 HTTPS trusted host 检查通过。性能探针按 15 秒预热、60 秒采集、active/hidden/off 各 3 次执行，原始 JSON 为 `.scratch/petcore-p5-complete/performance-2026-10-25.json`。

**状态与限制**：本机只做 Windows 进程级 `--check` 和 offscreen Qt；PySide6 6.11.1、Python 3.11.1、psutil 7.2.2 可用，项目 venv 无 PyInstaller 模块，未启动真实安装器。GPU/FPS 无原生探针时显示具体 unavailable 原因，不伪造 0。真实桌面菜单/高 DPI/双屏、冻结候选包、真实余额服务、macOS/Linux、CDN/Release 仍是环境缺口；本轮不上传、不覆盖安装、不切换默认入口。


## L082 — 2026-10-25 — P5 更新取消与可选探针收尾

**改动**：在 P5 初始实现基础上收口 `petcore/ui/settings/page_about.py` 的下载中状态和取消按钮、`petcore/ui/app.py` 的取消结果与 generation 拒收；`petcore/ui/island.py` 增加 `set_probe_snapshot()` / `clear_probe_snapshot()` 作为可选 GPU/FPS 平台探针接缝；`petcore/config.py` 与 `petcore/platform/sysmon.py` 修正不可用能力口径；新增取消和真实 probe snapshot 回归。当前工作区相对基线的相关增删为：`petcore/ui/island.py` +258/−10、`petcore/config.py` +5/−1、`petcore/ui/settings/page_about.py` +68/−0、`petcore/ui/app.py` +213/−2、`petcore/platform/sysmon.py` +4/−2、`tests/test_petcore_island_p5.py` +97/−0（新增）、`tests/test_petcore_about_page.py` +15/−0。

**行为**：更新下载现在先进入 `downloading` 状态，设置页可取消；取消会使本代回调失效，不会在取消后更新 UI、启动安装或写入完成状态。GPU/FPS 有真实平台快照时显示注入的值和单位，无探针时继续显示明确 unavailable 原因，不创建第二采样线程、不伪造 0。

**验证**：`ruff check petcore tests scripts` 输出 `All checks passed!`；P5 聚焦族 `121 passed in 13.08s`，CPU 压力下 3 次分别 `13.08s / 13.29s / 12.96s`；`tests/test_petcore_*.py` 全部 `1513 passed in 126.19s (0:02:06)`、exit 0；`python -m petcore --check` exit 0；`git diff --check` 无空白错误（仅报告 LF/CRLF 转换提示）。

**限制**：本机无真实桌面、冻结安装器或原生 GPU/FPS 探针；未使用真实余额服务、CDN/Release、真实 API key，也未修改旧 `pet`。


## L083 — 2026-10-26 — P5 提交前复验与远端交付

**范围**：提交已有 P5 工作，不扩大功能范围。实现提交 `ce8c67fb` 共 43 文件、+2351/−28；未修改旧 `pet/`，未纳入 `.scratch`、配置、凭据或构建产物。暂存检查清理报告两处 Markdown 行尾空白及岛测试末尾空行，不改运行行为；校正报告两项文件行数与测试命令排版。

**验证**：本次重新执行 `.venv\Scripts\python.exe -m ruff check petcore tests scripts`，`All checks passed!`；枚举全部 `tests/test_petcore_*.py` 后执行 pytest，`1513 passed in 122.25s (0:02:02)`、exit 0；架构/文档/设置覆盖/PR 报告门禁 `306 passed in 3.88s`；`git diff --cached --check` 通过。未运行旧实现测试。上一批高负载三遍及性能实测保留原始日期和数据，本次未重复测量；仅文档回填不改变这些路径。

**交付**：先经 SSH 443 fetch 核对远端无新增提交，再普通 push 到 `origin/feat/petcore-vpet-architecture`；`ls-remote` 实际返回 `ce8c67fb1e626686c8e5553bcb5957289f798b55`。本条与索引/报告为独立文档回填，不 force push、不合并 main、不上传 Release。可使用 `git revert ce8c67fb` 回滚实现，不删除新格式缓存或用户配置。

**回填文件与增删**：`docs/PETCORE-LOG-INDEX.md` +3/−2；`docs/PETCORE-LOG.md` +11/−0；`docs/PR-REPORT-PETCORE-P5-COMPLETE-2026-10-25.md` +8/−0。行为未变化，文档交付免新增性能/实机测量；Windows 可见 UI、GPU/FPS 真读数、冻结安装器和真实服务验证缺口继续保留，不以推送成功替代验收。


## L084 — 2026-10-26 — P5 硬伤修复（投递/死锁/入口/口径）

**背景**：复核 P5 实现时发现「报告说做完、实际没接线」。三条是功能实质失效，四条是口径错误；本条只修这些，不扩功能。

**逐项**：

1. `petcore/ui/app.py` 新增 `gui_dispatch(scheduler)`，余额投递改走 `QtScheduler`。原 `QTimer.singleShot(0, callback)` 是无接收者的两参重载，从工作线程调用时定时器挂在没有事件循环的线程上，回调永不触发——实测 `two-arg from worker thread -> []`。后果是首次点「显示余额」毫无反应、之后每次显示上一次的缓存、失败永不提示。
2. `petcore/account/presenter.py` 的 `cancel()` 改为锁内摘 future、锁外 `future.cancel()`。`Future.cancel()` 对 PENDING 任务会在调用线程同步执行 done_callback，进 `_done` 再抢同一把非重入锁 → 永久阻塞（实测 25 秒超时、线程仍存活）。这条路径正是 `quit_app` 退出时会走的。
3. 菜单：`show_balance` / `check_update` 早已注册但不在 `petcore/menu_templates/petcore-default-v1.json`，而自动追加只收含 `:` 的 id，故永远不会渲染。现在分别落在「桌宠控制 → 动态岛之后」与「工具与帮助 → API 与账户之后」，`BUILTIN_DEFAULT_LAYOUT` 同步。
4. 岛避让：障碍物从 `frameGeometry()` 改为桌宠 `body_rect()`（整窗四周是大片透明画布，按整窗判重叠会被远处走位反复推开）；自动挪动**不再 `_save_position()`**，并记住原位、连续 3 拍无遮挡后回原位；用户拖动后作废该记录。
5. 更新：新增 `reset_cancel()` 只在提交任务时清理；`check()` 在每个源之前看取消；`download()` 不再自己 `clear()`（排队期间的取消会被开场吞掉）；`_finalize_download()` 写 `<asset>.verify.json` 侧车，`install()` 每次重算 size+sha256（支持重启后安装，挡住下载后被替换的包）；`install_update()` 与关于页按钮都按 `can_auto_install()` 门禁；`_publish_update_result()` 不再重复 `island.add_message()`（`_notify` 已写），状态码经 `describe_state()` 翻中文。
6. `--check` 增加 `performance` 段：计数器原来只写不读，`PerformanceSnapshot.as_dict()` 是其读出口；`_tick()` 里两个分支都 `inc("coalesced_updates")` 导致该计数恒等于 `ui_updates`，改为只在「宽度没变」的拍计数。
7. `petcore/ui/settings/page_api.py` 新增「余额服务」下拉（`api_service_id` 此前只读不写，永远退化成「第一个带余额协议的服务」），并显示当前生效的服务或「自动」的落点。
8. 岛段语义对齐主分支：`set_probe_snapshot()` 收到 `unsupported` 时记原因并**不占位**（原来 pop 后会被渲染成 `--` + `ALERT_CRIT` 的错误段），卡片新增「该指标不可用：<原因>」行；`clear_probe_snapshot()` 同步清原因。

**验证**：`ruff check petcore tests scripts` → `All checks passed!`；`tests/test_petcore_*.py` → **1522 passed / 127.96s / exit 0**（较上批 1513 +9，全是本批新增回归）。新增回归：取消死锁（daemon executor，失败只报断言不挂进程）、工作线程投递真落到 GUI 线程、避让不落盘且回原位、`unsupported` 不占位、两个新动作必须在模板里、取消不被吞、换包被摘要拦下、无侧车拒装。

**未验证**：真实桌面下的岛避让手感与菜单渲染只有 offscreen 覆盖；本批未重建安装包。


## L085 — 2026-10-26 — 旧数据全量迁移（七域 + CLI + 诊断）

**范围**：新增 `petcore/migration/`（框架 + 配置/slot/活跃集合/会话/待办/API/凭据七域），`petcore/cli.py` 增加 `migrate` 子命令与 `--check` 的 `migration` 段。

**设计**：幂等只认 `<root>/migration.json` 的 `completed`，**不认**「目标文件不存在」——`Config.load()` 原来只在目标缺失时迁，第一次启动后永久失效。`MigrationContext` 统一负责备份（`migration-backup/<kind>-<旧根>-<原名>`）、原子写、失败记账、回滚映射（目标原本不存在时 backup 记空串，回滚即删除）。配置域**只补缺不覆盖**，并直接写合并后的原始字典——若走 `Config.save()`，`DEFAULTS` 会把每个键填满，后续域再也补不进去（自查发现并修正）。`slot0` 是主宠，键并入全局 `config.json`；`config-slot-N`/`config-pet-N`（N≥1）写 `config-pet-N.json`。会话域把 ISO 时间转 epoch float（新 schema 只认 float）、丢弃 `provider_id/system_prompt/pinned` 并计数；待办域把 `fired_*_slot` 换算成 `marks` 时间戳，写出前用扩展自己的 `validate()` 校验两遍，写后复读再校验；API 域把 `chat.providers` 转成 `ApiService`（`api.deepseek.com` 才推 `deepseek` 余额协议），密钥一律丢弃；凭据域只做钥匙串到钥匙串（`provider/<id>`→`core.api:<id>`、`websearch/api`→`core.websearch:<engine>`、`tts/mimo`→`speech.mimo:api_key`），值不进报告与日志，keyring 不可用整域记 `unsupported`。

**命令**：`petcore migrate [--dry-run] [--force] [--rollback] [--legacy-root P]`，输出 JSON 报告，有 `failed_*`/`unsupported` 时退出码 1；`--check` 只读标记与备份目录，**不跑迁移**。

**逐文件增删**：新增 `petcore/migration/__init__.py` 379、`config_data.py` 238、`sessions.py` 236、`todos.py` 386、`accounts.py` 513；修改 `petcore/cli.py` +52/−0；新增 `tests/test_petcore_migration.py` 206、`_sessions.py` 249、`_todos.py` 373、`_accounts.py` 311。

**验证**：迁移族 `41 passed in 1.26s`（四文件全绿）；整合测试 `10 passed`（含七域整链：配置+slot+活跃集合+会话+待办都搬、凭据域在无旧凭据时不写钥匙串、二次运行全 `already`）；`ruff` 通过；`--check` 实跑输出 `migration: {marker: false, completed: {}, backups: ["dsh-pet-standalone-config.json"]}`、`diagnostics: []`。

**未验证 / 风险**：本机没有真实 `todo_items.json` 样本（三个旧根都没有），待办迁移只有构造数据覆盖；`overlay-active-pets.json` 同样无真实样本。旧 `config.json` 的 99 个未映射键（`chat_*`、`weather_*`、`voice_chime_*`、`festival_reminder_*`、`dialogue_*`、`music_*` 等）**仍未进别名表**，本轮只完成会话/待办/API/凭据与 slot0，键级扩表留作后续（属"只补缺"的同一机制，补表即生效）。发布入口未切换。


## L086 — 2026-10-26 — GPU(PDH)/FPS(PresentMon) 真实探针与接线

**范围**：新增 `petcore/platform/gpu.py`（1098）、`gpu_monitor.py`（112）、`fps.py`（1962）、`fps_permission.py`（513）、`petcore/ui/probes.py`（217）；`petcore/ui/app.py` 接探针 hub；`pages_core.py` 放开 GPU/帧率两段并加「游戏帧率权限」行；`scripts/build_petcore.ps1` 打包 PresentMon 并过 `verify_presentmon.py`；`petcore/performance.py` 增 `gpu_samples`/`fps_samples`。

**口径**：GPU 走 ctypes PDH（`\GPU Engine(*)\Utilization Percentage`）+ DXGI 名字，聚合与主分支一致（引擎级跨进程求和 → 适配器 max → 跨适配器 max，报最忙引擎）；query 属于创建线程，跨线程 `read` 拒绝（owner 已退出时由新线程接管并重建基线，否则「停采→恢复」永久失效）；首拍/长停只建基线（`sampling`）。FPS 走随包 `PresentMon-2.6.0-x64.exe` 子进程，1 秒**事件时间**窗按 `(pid, swapchain)` 分窗取最忙活链，命令行禁 `--stop_existing_session/--restart_as_admin/--v1_metrics/--v2_metrics`，停止用官方 `--terminate_existing_session`，并用 Job `KILL_ON_JOB_CLOSE` 防孤儿。两段都只有 `ok` 带读数，其余 `None` + 具体原因，**不伪造 0**。岛只在「可见 + 段启用 + 未被折进 `+N`」时报需求，宿主据此 start/stop；空集同时清段快照。

**本机实测**：GPU 三个适配器（AMD Radeon 780M ×2 + Microsoft Basic Render Driver），冷启首拍 283.6 ms，稳态单拍 2.14/3.16/3.49 ms（min/median/max，10 拍），第 3 拍起 `ok`（5.26/5.58/5.86/7.00%）——真实读数。FPS：`platform_supported=True`、后端文件与 sha256 通过、`permission check=missing`，PresentMon 退出 `access denied`，样本 `state=error` + 明确原因；**不宣称 FPS 验收通过**（与主分支 Game-FPS 报告一致，需 Performance Log Users 且重新登录）。

**验证**：`ruff check petcore tests scripts` → `All checks passed!`；探针族（GPU 13 + FPS 29 + hub 4）全绿；petcore 全量最终门禁 **1613 passed / 117.81s / exit 0**（较 L084 的 1522 +91）。架构红线复核：`platform/*` 无 PySide6、无网络库、无 `import pet.*`。

**未验证**：冻结包内 PresentMon 的实际落点（构建脚本有二次校验，本轮未重建安装包）；授权后的真实帧率读数；真实桌面下的岛段交互。

## L087 — 2026-10-26 — petcore 全量代码审计（只读，不改产品代码）

**范围**：无代码改动。新增 `docs/PETCORE-CODE-AUDIT-2026-10-26.md`，并在 `docs/INDEX.md` 登记。审计覆盖 `petcore/` 全部 194 个模块（48,716 行）、`tests/test_petcore_*.py`（118 文件 / 31,007 行 / 1613 用例）、`scripts/build_petcore.ps1`、`packaging/petcore.iss`、`docs/PETCORE-MOD-FORMAT.md`、`docs/PETCORE-MARKET.md`，逐条对照 `petcore/AGENTS.md` 的 429 行红线。

**方法**：九个方向并行深读 → 每条 P0/P1 写最小实验复现（临时目录 / offscreen / localhost 服务端，不接受「看代码觉得会」）→ 另开两个独立红队 agent 专做证伪，逐条要求 `CONFIRMED / 降级 / FALSE POSITIVE / UNVERIFIABLE` 并附自己的实验输出 → 冲突处以实验为准。

**结论**：28 条发现（P0 ×1、P1 ×9、P2 ×12、P3 ×6）。最严重的是 AUD-01：本地导入的 ZIP 自带空文件 `.trusted` 即被授信，绕过 `allow_feature_mods` 在用户进程里执行任意 Python（实测带标记得到 `[('evil.feature', True)]`、对照组 `False`，且执行发生在 `install` 的同一会话内、无任何确认框）；市场通道会剥标记，所以这是「本地导入路径独有的缺口」。P1 全在接缝上：`rollback()` 不是回滚（覆盖用户改动、多域共享 target 留下半迁移态、`not_found` 不计失败仍删标记）、`Config` 从 `DEFAULTS` 重建而丢弃所有未登记键（第三方 mod 的 `host.config.set` 存不住）、旧配置 159 个出厂键里 41 个同名可无损搬却没搬、「代理失败→直连」兜底因复用被 `ProxyHandler` 改写的 `Request` 而空转、`reload_mods()` 不清 `sys.modules`（「已重新加载」实际跑旧代码）、SSE 断流被当成回答完成、展开灵动岛卡片导致 GPU/FPS 1Hz 启停振荡并把两段报成「未接入探针」、720 宽下 API 页「保存服务」不可达、打包 `-OutputRoot` 用进程 CWD 解析且尾部反斜杠绕过守卫、冒烟只验退出码而不读 `check.json`。

**红队纠错（写进报告 §四）**：推翻 1 条——「岛隐藏后探针跑到进程退出」是假阳性，hub 的 1Hz `_poll → set_probe_snapshot → _update_size → _sync_sampling` 会在 1.0s 内自愈（实测 `hide+0.6s wanted=[] hub_timer=False`）；降级 6 条（FPS 重试 P1→P2、设置整组回写 P1→P2 且「滚轮缩放」归因错误、菜单提前落盘 P1→P2 但额外发现 `is_dirty()` 恒 True、聊天壁纸 P1→P3 且症状是发虚不是放大、`SystemExit` P1→P2、interaction 订阅 P1→P2）；修正 4 处数字/机制（旧键是 41/159 不是 16/138；`_imports` 盲区不是 `continue` 分支放行而是相对 import 在第一层就被丢；rollback 不删用户新写的文件、只无声覆盖同一文件上的修改；待办备份格式冲突不会让扩展永久加载失败，只是待办功能不可用）。

**验证**：审计开始时 `ruff check petcore tests scripts` → `All checks passed!`；`pytest tests/test_petcore_*.py` → **1613 passed in 204.70s**（即全部缺陷都在绿灯下存活，这是本轮最值得记录的事实）。审计后复跑 `tests/test_petcore_docs.py` 与 `tests/test_pr_report_discipline.py`，文档门禁保持绿。

**未验证**：真实 PresentMon 帧率（本机无 Performance Log Users）、真实安装器全流程（SAC 拦截新构建）、真实钥匙串（实验全部注入内存假后端）、多屏混合 DPI、真实声卡、真实外网 API（全部 localhost）、真实 GUI 点击流程；覆盖空洞用静态引用分析代替行覆盖率（未装 coverage，19 个模块真空白）。

**后续动作**：按报告 §六 的 S0–S8 批次排期。S0（AUD-01，约 5 行）与 S1（AUD-07 + AUD-08，同一文件）可立即做且互不冲突。修 AUD-36（守卫解析相对 import）之前必须先处理 `contracts/content.py:7 → ..engine.enums`，否则守卫修好即红。

## L088 — 2026-10-26 — 安全与授权（审计修复）

**范围**：`petcore/mods/{install,trust,manifest}.py`、`petcore/market/install.py`、`petcore/update/service.py`、`petcore/net/{http,errors,websearch}.py`、`petcore/ui/ports.py`。

**改了什么**：
- **AUD-01 授信双闸**：`mods.install.install(keep_trust_marker=False)` 落盘前剥掉包内 `.trusted`（市场 `BUNDLED` 来源显式传 True）；`trust.is_trusted()` 只认 `paths.install_mods_dir()` 下的标记。伪造标记的 feature 包现在 `allow_feature_mods=False` 时 `enabled=False` + 诊断。
- **AUD-02 安装信任锚**：`UpdateService.install()` 除自洽侧车外，还必须与 `select_asset(manifest)` 的文件名/大小/摘要一致；清单缺失时回退到下载时写下的缓存清单，重启后仍可安装。换包+同步改侧车现在被拒。
- **AUD-03/04 取数安全**：`fetch_url` 增 `allowed_schemes`（默认 http/https，`file://` 直接拒）与 `allow_private`；`fetch_page_text`（URL 来自模型）显式 `allow_private=False`；新增 `SafeRedirectHandler`（限 3 跳、禁 https→http 降级、跨源剥 `Authorization`/`X-Api-Key`/`Cookie`）。
- **AUD-05 压缩包条目**：拒绝 NTFS 备用数据流（含 `:`）、Windows 保留设备名、大小写折叠后重名；`is_valid_id` 排除保留设备名。

**验证**：新增 `tests/test_petcore_mods_trust.py`(13)、`tests/test_petcore_http_safety.py`(13)、`tests/test_petcore_update_anchor.py`(6)；`test_petcore_update.py`/`test_petcore_example_mods.py`/`test_petcore_extensions_nav.py` 按新语义更新（原用例把「侧车自证」「用户目录标记即授信」当成期望）。`ruff` 通过。

**未做**：`HttpPort` 默认仍允许内网地址（本地 LLM/局域网设备是合法用法），只拦 `file://` 等非 http(s) 协议；内网拦截只加在模型驱动的 `fetch_page_text`。

## L089 — 2026-10-26 — 配置与迁移的数据完整性（审计修复）

**范围**：`petcore/config.py`、`petcore/migration/{__init__,config_data,todos}.py`、`petcore/cli.py`、`petcore/ui/pet_manager.py`。

**改了什么**：
- **AUD-07 `extra` 区块**：`config.json` 顶层仍只允许 `DEFAULTS` 键；扩展偏好落 `extra`（`get/set` 透明）。键名白名单、单值 ≤4KB、总量 ≤64KB、命中密钥样式直接拒绝。`ScopedConfig` 把未登记键路由到全局（共享运行时只有一份配置）。
- **AUD-08 旧键不再静默丢**：别名表补 41 条同名键（`weather_city`/`todo_reminder_lead_minutes`/`voice_chime_voice`/`hotkey_open_chat`/`music_*`/`festival_*`/`island_metrics` 等）；config/slots 域 detail 增 `dropped:<n>:…`。
- **AUD-11 `--check` 只读**：`Config.load(persist=False)` 不备份、不写 `config.json`、不迁 slot。
- **AUD-12 坏配置留档**：读到坏 JSON 先改名 `config.json.bad-<时间戳>`，并在 `--check` 报 `config_corrupt_backup`。
- **AUD-06 回滚可追溯**：覆盖/删除前写 `<target>.pre-rollback-<时间戳>`；同一 target 多条 restore 只按最早那条恢复；`not_found`/`failed_write` 计入失败；只有全部成功才删标记；目标是目录时拒绝。
- **AUD-09 `completed` 判据**：同批有失败状态时不封存。
- **AUD-10 待办历史格式**：`todo-slot-0-legacy-v1.json` 改写成扩展期望的 `[title, …]`（原文件仍在 migration-backup）。

**验证**：新增 `tests/test_petcore_config_extra.py`(19)、`tests/test_petcore_migration_safety.py`(6)；`test_petcore_migration_todos.py` 的历史断言按新格式更新。`--check` 前后快照比对：新增文件里没有 `config.json`/`migration-backup`。

**未做**：`unsupported` 仍计入 `FAILURE_STATUSES`（未装待办扩展时 `petcore migrate` 退出 1）——不在本轮审计清单内，留待产品决定。

## L090 — 2026-10-26 — 网络与对话正确性（审计修复）

**范围**：`petcore/net/{http,errors,tts}.py`、`petcore/api/chat.py`、`petcore/account/presenter.py`、`petcore/speech/service.py`、`examples/petcore-mods/ai.chat/host/runtime.py`。

**改了什么**：
- **AUD-13 代理兜底**：`urlopen` 每次尝试 `clone_request()` 重建请求（`ProxyHandler` 会就地改写 host/selector），兜底不再是空转。
- **AUD-18 Retry-After**：带 `Retry-After` 的 500/502/504 不换路由；`http_error` 支持 HTTP-date 形态。
- **AUD-17 分类**：新增 `tls`（证书校验失败，不再报「网络不可达」）；`http.client.HTTPException`（IncompleteRead/BadStatusLine）归 `protocol` 而不是 `None`。
- **AUD-16 截断信号**：`fetch_url` 返回 `Body(bytes)`，带 `truncated`/`declared_length`；TTS 的 `_require_audio(truncated=)` 拒绝半截音频。
- **AUD-15 SSE 完整性**：`ChatResult` 增 `incomplete`/`end_reason`；无 `[DONE]`/无 `finish_reason`/空体都要标记；HTTP 200 + `data: {"error":…}` 按状态码抛错；支持多行 `data:`；ai.chat 在半条回答后追加可见提示。
- **AUD-23 检索预算**：`_RESEARCH_BUDGET_SECONDS = 45`，轮次与工具调用前都检查。
- **AUD-24 取消打断读**：读超时压到 0.5s 并循环，取消/总预算在循环里生效；取消返回 `cancelled=True` 而不是「连接超时」。
- **AUD-19 单飞**：`_done()` 只摘自己那条 future。
- **AUD-20 兜底音色缓存键**：按**实际使用**的音色算路径，第二次命中也不会谎报音色。

**验证**：新增 `tests/test_petcore_api_chat_stream.py`(7，裸 socket 覆盖断流/空体/错误帧/多行 data/取消)；`test_petcore_balance.py` 增单飞用例；`test_petcore_speech.py` 增兜底音色与截断用例。

**未做**：真实外网 SSE 形状（DeepSeek/豆包/MiMo）仍未实测，全部 localhost。

## L091 — 2026-10-26 — 运行时卫生（审计修复）

**范围**：`petcore/ui/app.py`、`petcore/mods/feature.py`、`petcore/ui/ports.py`。

**改了什么**：
- **AUD-14 重载真的重载**：`reload_mods()` 换 adapter 前 `detach_all()`，并对用户 mod 根与内置特性目录逐个 `_drop_modules_under()`；`from .runtime import X` 现在读到新代码。
- **AUD-21 SystemExit 不再打断启动**：`FeatureManager.load()` 捕 `BaseException`（`KeyboardInterrupt` 重抛），转成诊断。
- **AUD-22 订阅可撤**：`stop_owner()` 增加 `interaction.cancel_owner()`；`QtScheduler` 按 owner 记句柄并实现 `cancel_owner()`；`InteractionAdapter.on_tick()` 返回注销函数（对齐契约），新增 `detach_all()`。

**验证**：新增 `tests/test_petcore_mods_reload.py`(7)：改子模块后先 v1、`_drop_modules_under` 后 v2；`sys.exit(3)` 只产出诊断；`cancel_owner` 清定时器；`on_tick` 返回可调用注销函数。

## L092 — 2026-10-26 — UI 可达性与采样口径（审计修复）

**范围**：`petcore/ui/{island,probes}.py`、`petcore/ui/settings/{base,dialog,page_interaction,menu_editor,coverage,pages_core}.py`、`petcore/AGENTS.md`。

**改了什么**：
- **AUD-25 岛不再自激**：`_sync_sampling()` 只在**胶囊态**把 folded 段排除，卡片态按启用段继续采样；`_card_width()` 改用胶囊态自然宽，消除 420→340 的棘轮。同步改写 AGENTS 的「看不清就不采」红线。
- **AUD-26 最小窗可达**：根滚动区横向策略改 `AsNeeded`（720×500 下右侧按钮可滚动到）。
- **AUD-27 差异写入**：互动页 `_on_changed` 只写「与上次写出值不同」的键，不再整组回写覆盖右键菜单的改动。
- **AUD-28 菜单编排**：`MenuEditor.confirm_save()` 不再自己 `config.save()`；`_initial_value` 与 `value()` 同结构（`is_dirty()` 不再恒真）。
- **AUD-29 搜索覆盖**：`page_search_texts()` 含 QLabel + 按钮 + 勾选 + 下拉项 + 列表项；过滤时实时构建 haystack；`reveal_text` 支持按钮。
- **AUD-30 覆盖表**：`ai_chat/look_screen/screen_capture` 指到 `appearance`，`api_settings` 指到真实存在的「服务」；测试改成「落点文案必须能在该页搜索文案里找到」。
- **AUD-31 探针重试**：hub 记住 `_wanted`，`_poll()` 每拍 `_reconcile()`（只在监控器没在跑时重试 start）。

**验证**：`test_petcore_island_window.py`（卡片态不停采、胶囊折叠仍停采）、`test_petcore_probe_hub.py`（拒绝后下一拍重试、卡片态不振荡）、`test_petcore_settings*.py`（720 宽可达、菜单不 dirty、整组回写不覆盖）通过。

**未做**：`page_api` 左右两列在窄窗下仍是横向滚动（未改上下排布）。

## L093 — 2026-10-26 — 结构守卫与构建门（审计修复）

**范围**：`tests/test_petcore_architecture.py`、`petcore/contracts/{enums,content}.py`、`petcore/engine/enums.py`、`petcore/cli.py`、`scripts/build_petcore.ps1`、`tests/test_petcore_{candidate_packaging,installer,pages_smoke}.py`。

**改了什么**：
- **AUD-36 守卫看得见相对 import**：`_imports()` 按 `node.level` 还原绝对名；`contracts` 白名单改成「标准库 + 自身」；新增 `engine` 只依赖 stdlib+contracts、`island/speech/chat` 零 Qt、平台探针零 Qt 三组守卫；合并两条重复的 mod 守卫，并明确「设置页是受信 UI」的例外。为让 contracts 不再依赖 engine，把 `AnimatType/GraphType/ModeType` 移到 `contracts/enums.py`（`engine/enums.py` re-export）。
- **AUD-37 OutputRoot 收束**：相对路径按仓库根解析、比较前 TrimEnd 分隔符；新增 `-DryRun` 打印最终绝对路径。
- **AUD-38 构建门**：`petcore --check --strict` 在 `menu_template != json`、`builtin_readable == 0`、`characters` 空或 diagnostics 非空时退出 1；构建脚本改用它并 `ConvertFrom-Json` 复核四项。
- **AUD-40 先验后打**：`verify_presentmon`（源文件）移到 PyInstaller 之前，产物侧校验保留。
- **AUD-41 有读出口**：`--check` 输出 `capabilities`；新增 `test_petcore_pages_smoke.py`（常规页/多宠页/采样循环）。

**验证**：`tests/test_petcore_architecture.py` 9 项全绿；`build_petcore.ps1 -DryRun` 实测相对路径落在仓库内、尾部反斜杠被拒；新增 3 条打包 dry-run 用例与「每条 mod `[Files]` 行必须带 `Tasks:`」用例。

## L094 — 2026-10-26 — 画质、动画与路径（审计修复）

**范围**：`petcore/ui/pet_window.py`、`petcore/ui/chat/{window,themes}.py`、`petcore/media/{images,thumbnails}.py`、`petcore/paths.py`、`petcore/cli.py`。

**改了什么**：
- **AUD-34 命中与绘制互逆**：`is_transparent_at` 改成「先反旋转、再反 Q 弹」，与 `paintEvent` 的 R∘S 对齐（原顺序在 Q 弹+旋转同时生效时偏移 5–20px）。
- **AUD-33 冷 meta 与断流**：移动计划记录 `duration`/`started_at`；`frames_per_loop<=1` 时按墙钟插值（不再首帧即到终点）；帧龄超过 `duration*2+1s` 由看门狗收口。
- **AUD-32 壁纸 DPR**：`scale_background_pixmap(dpr=)` 按 DPR 解到物理像素并写回，缓存键含 DPR，几何用 `deviceIndependentSize()`。
- **AUD-35 解码开销**：`load_pixmap` 用 `QImageReader.setScaledSize`（12MP 约 92ms → 9ms），预缩放后不再二次放大。
- **AUD-42 路径**：portable 数据根改用 `install_root()`；`--root ""` 按未指定处理；`--instance` 设置 `PETCORE_INSTANCE`，缩略图磁盘缓存按实例分目录。

**验证**：`test_petcore_images.py`(8)、`test_petcore_move_sync.py`（冷 meta 半程、看门狗收口）、`test_petcore_chat_ui.py`(25) 全绿。

**未做**：缩略图的 PNG 编码/落盘仍在 GUI 线程；缩略图磁盘缓存没有 LRU 上限（只做了实例隔离）。

## L095 — 2026-10-26 — 点击显示余额验收与构建冒烟等待修复

**范围**：`tests/test_petcore_click_balance.py`（新增）、`scripts/build_petcore.ps1`、
`tests/test_petcore_candidate_packaging.py`、产物 `rel-balance-2026-10-26/`。

**背景一（功能本身）**：用户问「点击显示余额做回来了吗」。该特性自 P5（`ce8c67fb`）起已在源码里
全链路实现：`config.click_show_balance`（按 slot）→ 设置「API 与账户 → 点击显示余额」→
`PetWindow._on_click()` → `_maybe_request_click_balance()` → `CoreHost.request_balance()`
→ `BalancePresenter` 单飞 → `_on_balance_result()` 同时写气泡与灵动岛；右键「桌宠控制 →
显示余额」也走同一入口。用户手上是 **10-23 19:39** 构建的旧 setup，早于 P5 提交（10-26 00:35），
所以界面里没有这一项——属分发滞后，不是功能缺失。本轮不改产品代码，只补点击回归测试并重建候选包。

**背景二（构建门真缺陷）**：首轮重建时 `--check --strict` 冒烟报
「找不到路径 …\check.json」，但 dist 已生成、`check.json` 稍后出现。实测根因：

```text
& $exe --check --strict --out <path>   → elapsed_ms=52, exists_now=False, $LASTEXITCODE=(空)
& $exe --check --out <path> | Out-Null → elapsed_ms=698, exists_now=True,  exit=0
```

`-Windowed` 产物是 **GUI 子系统**，PowerShell 用 `&` 调用时**不等待进程退出**，所以
`$LASTEXITCODE` 是上一条命令（python）的残留值、报告还没落盘就被读取。上一轮同样的脚本能过，
是因为当时 `check.json` 恰已存在——即这道门一直在「读旧报告或直接崩」，并没有真正校验。

**改了什么**：
- `scripts/build_petcore.ps1`：冒烟改为
  `Start-Process -FilePath $exe -ArgumentList @("--check --strict","--out","…") -Wait -PassThru`，
  按 `$smoke.ExitCode` 判红；新增「报告必须存在」「报告必须是本次新写（LastWriteTime 前进）」
  两条断言；构建成功后打印 `menu_template / characters / builtin_images / strict` 摘要。
  不引入任何 `Remove-Item`，保持「`-Clean` 只传 `--clean`、脚本不删目录」的既有约定。
- `tests/test_petcore_candidate_packaging.py`：新增
  `test_smoke_waits_for_the_windowed_exe`（断言 `Start-Process -FilePath $exe` + `-Wait -PassThru`
  存在，且旧的 `& $exe --check` 不再出现）。
- `tests/test_petcore_click_balance.py`（4 例）：点击按被点那只的 slot 发请求；关掉选项一次都不请求；
  余额端口抛错不打断点击动画与监听者；飞行中（`motion.thrown`）不消费点击故不发请求。

**验证**：
- `pytest tests/test_petcore_click_balance.py -q` → **4 passed**；
- `pytest tests/test_petcore_candidate_packaging.py -q` → **10 passed**（含新例）；
- `pytest -q $(ls tests/test_petcore*.py)` 全量 → **1713 passed in 131.57s（exit 0）**；
- `pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py -q` → **301 passed**；
- `ruff check tests/test_petcore_click_balance.py tests/test_petcore_candidate_packaging.py` → 通过；
- 真机计时探针见上表（同一台机器、同一个已签名 exe）；
- 重建产物：`rel-balance-2026-10-26/dsh-pet-core-setup.exe`（签名主体 `CN=DSH Pet Core Dev`），
  构建日志 `.scratch/build-l095-b.log`，`--check --strict` 摘要与 Inno 结果见当轮汇报。

**未做 / 风险**：本机 Smart App Control 仍是强制模式（`VerifiedAndReputablePolicyState=1`），
新 setup 能否直接双击运行取决于签名信任链；真机安装验收仍需用户执行。余额查询本身依赖
「API 与账户」里配置了支持余额协议的服务，未配置时点击只会提示「没有配置余额服务」。
冒烟等待的回归只做脚本结构断言（PowerShell 的 GUI 子系统等待语义不适合单测复现），
真实验证靠每次构建的真机日志。

## L096 — 2026-10-26 — 图标槽位、动画缩略图与灵动岛停靠/动效移植

**范围**：`petcore/ui/icons.py`、`petcore/ui/menu_style.py`、`petcore/ui/menu_actions.py`、
`petcore/ui/settings/{dialog,pages_core}.py`、`petcore/ui/island.py`、
`petcore/island/layout.py`、`petcore/config.py`、`tests/test_petcore_icons.py`（新增）、
`tests/test_petcore_island_dock.py`（新增）、`tests/test_petcore_menu.py`、
`tests/test_petcore_settings.py`。

**用户报的三件事**
1. 设置与右键菜单图标过大；2. 动画预览图标过小；3. 灵动岛拖不动，且主分支的
   动画效果与「吸附」都没做过来。

**改了什么**

*图标（1、2）*
- `icons._pixmap()`：把「36 单位设计稿」与「显示槽位」分开。以前 `icon(name, 18)` 是
  把 36 单位坐标硬画进 18px 画布（直接裁掉一半），所以没人敢改尺寸、只能让 QSS 用 24px
  盒子；现在按 `size/36` 缩放并反向补偿笔宽，最终笔画恒为 1.6 逻辑像素。
- `MENU_ICON_SIZE = 18`（主分支 `small_icon_size(menu)=18`、桌面版设置侧栏 18）：
  菜单 QSS 的 `QMenu::icon` 从 24px 收到 18px，`QMenu::item` 左内边距 38→30
  （4 图标 + 18 + 8 间隙），设置侧栏 `nav.setIconSize` 24→18。
- `icons.fitted_icon()`：整帧素材先裁 alpha 包围盒、再按短边适配进槽位（主分支
  `fitted_pet_pixmap_icon` 同款）。**这是「预览图标过小」的根因**：动画帧是 640×390
  的视频画布，角色只占中间 100×150，直接缩进 18px 槽位只剩 3×7 像素。实测同素材
  不透明像素 20 → 164。同时处理两个坑：无 alpha 通道的帧（RGB32）`createAlphaMask()`
  返回空图，不能当「全透明」丢掉；整帧全透明才返回空图标（保留占位）。
- `menu_actions._request_thumbnail()` 改用 `fitted_icon`，不再 `setDevicePixelRatio`
  后直接塞 `QIcon`（DPR 会让 Qt 按物理像素当逻辑像素，图标再小一半）。

*灵动岛（3）*
- **拖不动的真根因**：`mouseMoveEvent` 调 `self.startDragDistance()`，而 `QWidget`
  没有这个方法（实测 `AttributeError`），每次拖拽在第一帧抛异常 → 退化成单击。
  改 `QApplication.startDragDistance()`，并补 `buttons()` 守卫与起拖三清
  （停悬停动效、清 `_geo_from/_geo_to`、收卡片/退出停靠）。
- **停靠（吸附）**：`petcore/island/layout.py` 新增零 Qt 纯函数
  `dock_edge_for()`（四边等权、阈值 40px、取 `abs`）、`strip_rect_for()`
  （16px 厚、左右 64 长、竖直中心用 `rect.top() + h // 2` 防 1px 漂移）、
  `ease_out_cubic()`。窗口层：`_rest_size/_apply_fixed_size/_target_rect` 四种目标
  几何、`_docked/_hover_peek` 两个状态、细条绘制（含靠屏侧 2px 强调线）。
- **释放顺序**（主分支 issue #154 口径）：按**松手光标**选屏 → 夹回屏幕 → 判停靠
  （看夹后落点）→ 翻 `_dragging` → `_update_size()` → 存位置/停靠边 → 切模式动画。
- **悬停滑出**：可悬停区 = 滑出胶囊 + 细条两张矩形逐条 `contains`（左右停靠上下各有
  10px 死区，取包围盒会振荡）；离开 800ms 收回，收回前复检，光标仍在区内就延后一拍。
- **几何动画**：`_animate_to()` + 16ms 表（仅动画期间运行）+ 每帧
  `_set_free_geometry` + `set_geometry_changed_callback`；不可见时直接落位（否则
  `_geo_to` 永远停在半路）。拖拽期间 `_update_size()` 直接 return（几何冻结）。
- **显示即收口**：`showEvent` 先把 `_geo_from/_geo_to` 清空、停悬停弹簧、
  `_apply_fixed_size()` 后 `_set_free_geometry(_target_rect())`——隐藏可能打断
  停靠/滑出动画，不先收口会让岛以一个中途几何重新出现。
- **动效**：悬停 1.02 缩放弹簧（钳 0.97–1.03）、事件反馈（余额/消息）果冻弹簧
  （竖压横鼓、绕胶囊中心、钳 0.85–1.12），都写在 `_on_anim_tick`，停止时连速度归零。
- **看不清就不采**：`_strip_visible()` 时 `_sync_sampling()` 停掉全部采样器；
  细条态 `_clamp_to_screen()` 直接 return；避让在拖拽/停靠时不参与（否则与拖拽抢
  `move()`、把细条推离边缘）。
- **配置**：新增 `island_edge_dock`（默认 True）与 `island_dock_edge`
  （`none/top/bottom/left/right`，白名单校验）；设置「外观与交互 → 灵动岛」加
  「贴边停靠」一行；`island_x/island_y` 在停靠时存**胶囊滑出位**且跳过 12px 吸附。
- **宽度锚点**：`_update_size()` 接上已有的 `layout.anchored_x()`，但**首次定型跳过**
  ——`__init__` 里 `self.width()` 还是默认值，锚点会把 `_apply_position()` 刚恢复的
  位置挪走（测试实测 200 → 330）。

**验证**
- `QT_QPA_PLATFORM=offscreen ./.venv/Scripts/python.exe -m pytest tests/test_petcore_icons.py -q` → **6 passed**
  （字形不裁边且占槽位 ≥55%、整帧裁透明后角色撑满、宽高比不变、全透明返回空）；
- `pytest tests/test_petcore_island_dock.py -q` → **18 passed**（拖动真的移动窗口、
  40px 停靠、非边缘不停靠、开关关闭不停靠、拖出停靠恢复胶囊、悬停滑出/800ms 收回/
  光标在区内不收回、细条停采滑出恢复、动画插值到终点、隐藏即落位、拖拽冻结宽度）；
- `pytest tests/test_petcore_island_window.py tests/test_petcore_island_p5.py
  tests/test_petcore_settings.py tests/test_petcore_menu.py tests/test_petcore_menu_icons.py
  tests/test_petcore_pages_smoke.py -q` → 全绿（含把「占位图标 36px」「缩略图 64×51」
  两条旧断言改成 18px 槽位与「cacheKey 变化」）；
- `pytest -q $(ls tests/test_petcore*.py)` 全量 → **1737 passed in 125.59s（exit 0）**；
- `pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py -q` → **303 passed**；
- `ruff check petcore tests examples scripts` → 通过；
- 离屏渲染核对：菜单项图标 18px、文本左内边距 30px；整帧素材裁剪后缩略图撑满 18px。

**未做 / 风险**
- 状态点五态、声纳环、回复后的呼吸浮动、内容淡化（需要内容位图缓存）仍未移植；
  主分支的视觉装饰（三层投影 / sheen / 软陶笔）不逐像素对齐。
- 停靠边切换的观感只在离屏环境验证，真实多屏（跨屏拖动落点、混合 DPI）需人工验收。
- 设置侧栏图标 18px 与行高 42px 的观感需真机确认；若嫌小可只调
  `nav.setIconSize`（图标本身按槽位缩放，不会再被裁）。

## L097 — 2026-10-26 — 图标重量与菜单/侧栏几何对齐

**范围**：`petcore/ui/icons.py`、`petcore/ui/menu_style.py`、`petcore/ui/menu_actions.py`、
`petcore/ui/settings/dialog.py`、`tests/test_petcore_icons.py`（新增）、
`tests/test_petcore_menu.py`、`tests/test_petcore_settings.py`。

**背景（先量后改）**：用户第二次反馈「设置和右键菜单的图标还是过大、动画预览还是过小」，
并提示「这个重写任务刚开始的时候图标是正常的」。用同一块 18px 画布量不透明像素（alpha>40）：
`settings` 初版 `0922b13a` **68** / 上一版 **120** / 主分支 **121**；`chat` 初版 20（被裁）
/ 上一版 131；`network` 70 / 104 / 84。结论：L096 把笔宽钉成**恒 1.6 逻辑像素**
（`_STROKE_PX / scale` 反向补偿），18px 下墨量是初版的 1.8–6 倍——「过大」与槽位无关，
是笔画重量。初版「正常」的机制是：36 单位设计稿不缩放，笔画随画布缩到 ≈0.8px。

菜单几何也量了：上一版行高 **32px**、图标墨迹 12×12 起于 **x=9**、菜单高 106；
主分支 modern **24px** / 14×14 / x=17 / 高 86。

**改了什么**
- **笔画口径**：`_pixmap()` 改成 `pen = max(1.6 设计单位, 0.75px / scale)` ——
  小槽位下笔画自然变细，14px 以下有 0.75px 地板不糊。
- **侧栏**：新增 `SIDEBAR_ICON_SIZE = 16`；行高 42→**34**、图标按 16 绘制、视图槽位仍 18
  （主分支 `SIDEBAR_ROW_HEIGHT` / `SIDEBAR_ICON_SIZE`）。
- **菜单 QSS**：对齐主分支 modern —— `padding 6`(+1px 边框=7)、圆角 12、
  **`icon-size: 18px`**（删掉被 Qt 忽略的 `QMenu::icon { width/height }`）、
  `QMenu::icon { left: 9px }`、item `3px 29px 3px 13px` + 圆角 9、分隔线 `4px 4px`、
  右箭头 `7×11 margin-right 10`、`min-height = max(18, 字号+5)`。
- **动画缩略图**：`fitted_icon()` 填充率 0.96→**1.04**、y −0.2（主分支
  `fitted_pet_pixmap_icon`），配合 24px 行高，18px 缩略图占行比 56%→75%。

**验证**：新增 6 例图标回归（墨量上限、不裁边、14/16px 档仍有笔画、24 字形不出界、
QSS 用 `icon-size`）；`test_petcore_menu.py` 增「行高 24 / 菜单高 86 / 图标贴左缘」。
`pytest tests/test_petcore_{icons,menu,settings}.py -q` → **68 passed**；
离屏对照图 `.scratch/icons-compare.png`（now / 初版 / 主分支 三行）。

## L098 — 2026-10-26 — 外观页内分页、点击查看余额与峰谷提示

**范围**：`petcore/account/pricing.py`（新增）、`petcore/config.py`、`petcore/ui/app.py`、
`petcore/ui/settings/{pages_core,page_interaction,page_api,coverage}.py`、
`tests/test_petcore_pricing.py`（新增）、`tests/test_petcore_balance_subtitle.py`（新增）、
`tests/test_petcore_settings.py`。

**改了什么**
- **外观页内分页**：`AppearancePage` 用 `ExitStack` 包出四个 `SettingsPage.tab()`：
  `size` 大小与外观 / `island` 灵动岛 / `text` 文字与快捷键 / `screen` 屏幕与位置
  （不缩进 200 行控件代码；`section()` 自动落进当前分页；搜索仍跨页命中，
  `reveal_text` 会自动切页）。
- **点击查看余额换位置**：从「API 与账户」搬到「互动与物理 → 点击与音效 → 余额提示」
  （与主分支同页），API 页留一行说明；`coverage.show_balance` 落点同步改
  `("interaction", "点击查看余额")`。
- **峰谷提示**：新模块 `petcore/account/pricing.py` 按主分支逐字移植 —— 北京时间、
  周末/法定节假日空闲、工作日 09–12/14–18 高峰、40 天扫描下一档位、今天/明天/ISO 周
  三种措辞、`default/liangwen/custom` 文案模式、HTML 转义、颜色 `#e5484d`/`#30a46c`。
  节假日由调用方注入（core 不反向依赖 `fun.festival`）；时区用固定 +08:00，免 tzdata。
- **接线**：`_on_balance_result` 成功时把 `pricing.subtitle_for(config)` 作为副标题，
  `_notify(..., subtitle=)` → `say(..., subtitle=)`（老签名降级为无副标题）。
- **配置**：4 个全局键 `balance_tier_labels_mode/label_peak/label_idle/color_enabled`。

**验证**：pricing 13 例 + 副标题 5 例 + 设置页新增 4 例；`click_show_balance` 仍是
按宠保存（取消回滚用例保留）。合并 L097 后同批 **115 passed**。

## L099 — 2026-10-26 — 灵动岛五项视觉动效收尾

**范围**：`petcore/island/layout.py`、`petcore/ui/island.py`、
`petcore/ui/chat/controller.py`、`petcore/ui/screen/{ask_window,controller}.py`、
`petcore/ui/app.py`、`tests/test_petcore_island_visuals.py`（新增）。

**改了什么**
- **五态状态点**：`layout.dot_state()`（错误 > 待确认 > 工作 > 隐藏 > 完成 > 空闲）+
  `dot_style()`（实心/空心/感叹 × accent/muted/done/error）；完成是 4s 瞬态（单发表）；
  空心环 pen 1.5 内缩 0.75（RoundJoin）；感叹笔画 `8×0.17`、比例 .18/.46/.82、
  白 α235；珠感高光只给实心/感叹（空心环里是空的，高光会把环画回实心）。
- **声纳环**：`sonar_ring_params(t)`（半径 5→13 线性、α = 90·(1−t)³），独立 33ms 表，
  只在 `working` + 可见 + 非展开 + 非停靠 + `show_status` 时跑，画在内容之上。
- **回复后呼吸**：`notify_event("reply")` 设 5s 窗口，`paintEvent` 整窗
  `translate(0, round(1.5·sin(2.6t)))`；呼吸期间计入 `_animating()`，到点归零。
- **130ms 内容淡化 + 位图缓存**：`_paint_content` 拆成 `_render_content_pixmap()`
  （画进 `width×44` 的 QPixmap，DPR 自带）+ 内容层 blit；缓存键含段文案/状态/severity、
  名字、开关、配色、accent、dot(形状,色)、字体键、DPR、宽度；**结构键**单独记账
  （段 id 序列 + 折叠级 + 名字布局 + 宽度），只有结构变化才播淡化 —— 时间/百分比
  换字不闪。淡化用旧图按新图透明区遮罩（`createMaskFromColor`）+ `opacity = 1−t`。
- **外壳质感**：三层投影（(1,+1,α28)(2,+2.5,α16)(3,+4,α8)）、顶部 sheen
  （top+3、42%、α14/0/34）、软陶 bevel（内缩 1.5、上白 26/下黑 46，light 230/20，
  glass 90/(35,50,60,26)）、glass 四停点渐变（214/168/146/196 × opacity）+ 白 α130 keyline、
  段间竖线竖直 alpha 渐变、头标内环（白 α46 / 黑 α20）、单位盒 α×0.7。
- **真实来源**：chat 起流→`working`、`_apply_done`→`done`、`_apply_error`→`error`；
  截图提问 `waiting_changed`→`working/idle`；`set_all_visible`→`hidden` 派生；
  余额失败→`error`。
- **边界**：`waiting` 态**只提供 API 与渲染**——petcore 目前没有审批/追问来源，
  不臆造触发点（等 `ai.agent` 接审批后再上行）。

**子 agent 审查后的修复（同一提交内）**
- **状态按来源归并**：`set_agent_state(state, *, source=)` + `layout.resolve_agent_state()`
  （错误 > 待确认 > 工作）。原来单标量后写覆盖：截图收尾发 idle 会把仍在流式回答的
  working 关掉；反过来一次余额刷新会把 working 打回 idle。chat→`source="chat"`、
  截图→`source="screen"`。`error` 加 8s TTL（petcore 没有 DSH 收敛器，否则永久红感叹）。
- **余额不再动状态点**：`show_balance()` 只写余额面（卡片行 + 告警级 + 气泡）；
  一次「没配余额服务」的点击曾把红感叹永久钉住。
- **结构键去掉窗口宽度**：原来 `_structure_key()` 含 `width`，几何动画每帧都变 →
  每帧重起淡化（180ms ≈ 11 帧），且新旧宽度不同时 `setMask` 尺寸不匹配被 Qt 静默丢掉 →
  旧图新图各画一遍 = **重影**。改「行预算 + 段 id 序列」，`_fade_mask_for()` 尺寸不符
  返回 None，`_content_layer()` 只在同尺寸时起淡化。
- **位图内容平滑重采样**：`paintEvent` 开 `SmoothPixmapTransform`（悬停 1.02 缩放时
  不开就是最近邻，正文发毛）。
- **可见性四条路收口**：新增 `_sync_island_pet_visible()`，`PetWindow.set_visible()` 回调
  宿主；快捷键、托盘全部、托盘逐宠、右键隐藏都能触发 hidden 派生。
- **其余口径**：缓存键补 `box_text`/`elide_px`（GPU/FPS 换样本时盒宽才更新）、去掉多余的
  `opacity`；`_sync_sonar()` 补到展开/收起、停靠落定、细条收回、滑出四个切换点；
  展开态不再让 16ms 表为空跑的呼吸空转；投影下伸按剩余高度收敛（果冻+悬停+呼吸会推过
  44px 窗高）；声纳环裁剪到胶囊路径。
- **测试补强**：错误感叹改采竖杠（原采样点在红底上，`#f2777a` 亮度 181 让断言恒真）、
  新增多来源归并、余额不动点、`stop()` 停四张表、声纳在展开/停靠被抑制、
  缓存键含状态点、**宽度变化不淡化**、结构变化（指标换序）才淡化 —— 共 **30 例**。

**验证**：新增 23 例（纯函数 + 离屏像素 + 缓存/淡化状态机）；全量
`pytest -q $(ls tests/test_petcore*.py)` → **1784 项（1783 passed）**，唯一失败是
`test_petcore_websearch.py::test_fetch_page_text_is_truncated` 的环境问题（本机 fake-ip DNS
把 `e.test` 解析到 `198.18.0.0/15`），已修。性能实测：内容位图重建 mean 0.151ms、
缓存命中 0.0044ms（约 34×）。

## L100 — 2026-10-26 — 本轮文档、门禁、打包与提交

**范围**：`docs/PETCORE-SPEC.md`、`docs/PETCORE-MAIN-PARITY-BACKLOG.md`、
`petcore/AGENTS.md`、`docs/INDEX.md`、三份 PR 报告、`.gitignore`。

**改了什么**
- `.gitignore` 补 `rel-*/`：`scripts/build_petcore.ps1 -OutputRoot rel-<tag>` 的整包产物
  是安装器输出（数千文件），不允许被 `git add -A` 捡进提交（本轮第一次提交时踩到，
  已回滚暂存并加规则）。
- SPEC 新增「2026-10-26 视觉与设置收尾」小节：图标口径、菜单几何、设置分页、
  4 个峰谷键、灵动岛五项动效与缓存纪律。
- `petcore/AGENTS.md` 加红线：笔画随画布缩放（不许钉死逻辑像素）、菜单行高 24、
  内容缓存键与结构键分离、声纳只在 working、呼吸 5s 整数像素。
- PARITY-BACKLOG：五态/声纳/呼吸/淡化/投影-sheen 从「未做」改「已做」，余项列明。

**验证**
- `pytest -q $(ls tests/test_petcore*.py)` → **1795 passed in 132.02s**（新增 34 例：
  岛视觉 30 + 状态来源接线 4）；
- `ruff check petcore tests examples scripts` → 通过；`python -m petcore --check` → 退出码 0；
- 构建：`pwsh -File scripts/build_petcore.ps1 -Clean -Installer -SignThumbprint
  217337C099EC8624AC481BFC9F3E1664D0A442E1 -OutputRoot rel-visual-2026-10-26`
  → 安装器 **268,556,584 B**、sha256 `d9a43c575ddc22629e970cbdc331302736a16b4989b80dd240d8a79bc8011ca1`、
  `Get-AuthenticodeSignature` = Valid（CN=DSH Pet Core Dev）；打包内 `--check --strict`
  的 `check.json` 为 `strict.enabled=true, problems=[]`（冒烟用 `Start-Process -Wait` 取真实退出码）；
- 离屏证据：`.scratch/icons-compare.png`、`.scratch/menu-now.png`、`.scratch/sidebar.png`、
  `.scratch/page-{appearance,interaction}.png`、`.scratch/island-visuals.png`；
- 提交并推送 `feat/petcore-vpet-architecture`。

## L101 — 2026-10-26 — 菜单/侧栏图标 DPR 修复 + 灵动岛去头标与消息开关

**范围**：`petcore/ui/icons.py`、`petcore/ui/menu_style.py`、`petcore/ui/menu_model.py`、
`petcore/ui/menu_actions.py`、`petcore/ui/settings/{menu_editor,pages_core}.py`、
`petcore/ui/island.py`、`petcore/island/layout.py`、`petcore/config.py`、
`examples/petcore-mods/ai.chat/host/__init__.py`、`tests/test_petcore_{icons,menu,menu_icons,p5,settings,island_p5,island_window,island_visuals,probe_hub}.py`。

**改了什么**
- **图标「变大 + 缺右下角」的真根因：DPR 乘了两次**。`icons._pixmap()` 先按
  `logical × dpr` 建画布并 `setDevicePixelRatio`，随后又 `painter.scale(dpr*scale)`；
  Qt6 的 QPainter 在带 DPR 的 QPixmap 上坐标系已经是逻辑像素，于是 150% 屏上字形按
  1.5 倍绘制、贴死画布右下并被裁：实测 18px 槽位（27px 画布）play (14,8,**26,26**)、
  screen (5,8,**26,26**)、quit (10,5,**26,26**)，显示器底座整段画到画布外（截图里
  「看看屏幕/截图提问」只剩一个空框）。改为 `painter.scale(scale, scale)`，
  口径对齐主分支 `_new_icon_canvas`（`scale(size/16)`，不再乘 dpr）。100% 屏无变化
  （ratio==1），非整数 DPR 屏恢复正常留白。
- **补齐字形**：新增 `pet`/`tools`/`web`/`todo`/`download`/`sparkles`/`capture`/`eye`
  八枚 36 单位线条字形。`web`(5 处)、`todo`(4 处)、`download`(1 处)、`sparkles`(2 处)
  在 builtin 与示例 mod 里早就在用，之前全部落到兜底的「小圆点」。
- **勾选项恢复图标（勾选挪到行尾）**：`MenuModel._append_item` 去掉
  `if not item.checkable`——那一行把 `主动识屏/Agent 联动/免打扰` 声明的
  `screen/agent/pause` 静默丢掉了。勾选标记改由 `menu_style.MenuCheckLayer`
  画在行右缘 21px（13px 强调色圆 + 白勾，主分支 `ModernCheckLayer` 移植），QSS 的
  `QMenu::indicator` 只留 1px 且 `image: none`；`aboutToShow` 同步几何并补接
  `toggled`/`triggered`，勾选/取消即时生效。QSS 临时对勾图片（`_render_check` /
  `check_image_path` / `_CHECK_*`）整块退役。
- **托盘菜单也装勾选层**：QSS 对勾退役后勾选只由 `MenuCheckLayer` 提供，而它原先只装在
  `MenuModel.build()` 建的菜单上；托盘菜单（`CoreHost.build_tray_menu`，裸 QMenu + QSS）
  于是把「鼠标穿透」的勾选状态画没了——托盘正是开启穿透后唯一能关回来的入口。
  改为在重建钩子 `aboutToShow` **之后**装层，每次重建出的新 QAction 由层的
  `aboutToShow → _sync_menu_checks` 补接 `toggled`。
- **子菜单图标**：`_append_node` 的图标回退链改成「节点 icon → 已注册 MenuItem.icon →
  `SUBMENU_ICONS`」——`扩展` 之前明明注册了 `application` 却不显示；`桌宠控制`/`工具与帮助`
  是纯模板节点，由 `SUBMENU_ICONS` 兜底（老 layout 没有 icon 键也生效，不依赖模板迁移）。
- **图标语义去重**：`截图提问` 改 `capture`（屏幕 + 内框）、`主动识屏` 改 `eye`
  （`examples/petcore-mods/ai.chat` 的菜单贡献），原来三行连着三个一模一样的显示器。
- **灵动岛去掉头标**：胶囊左侧强调色圆点与内环整块删除，`IslandConfig.show_icon`、
  `island_show_icon` 键、设置页「显示头标」勾选、`layout._ICON_PX/_ICON_GAP_PX/
  ICON_RING_COLORS/icon_ring_color()` 一并退役；内容（名字/信息位）从
  `CONTENT_PAD = 19px` 直接起排，胶囊自然宽度相应收窄。老配置里的该键**读入即弃**
  （同 `spawn_inherit_dynamic_island` 的退役先例，不写清洗代码）。
- **灵动岛消息显示开关**：新增 `island_show_messages`（默认 `False`）。
  `add_message()` 关闭时直接 return（不记录、不弹事件果冻）；`_card_rows()` 关闭时
  不出「最近消息」行；`_IslandCard.set_show_messages()` 同时收起「清除消息」按钮。
  设置落点在「外观与交互 → 灵动岛 → 消息显示」。

**验证**
- 先红后绿：`tests/test_petcore_icons.py::test_icons_stay_inside_the_canvas_at_every_device_pixel_ratio`
  在 1.25 dpr 就红（play 右侧 21/22），修 `_pixmap` 后 1.0/1.25/1.5/2.0 全绿。
- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py -q` → **2122 passed in 154.49s**；
  全量 `pytest -q` → **10303 passed, 18 skipped in 1632.73s**。
- `ruff check petcore/ tests/` → All checks passed。
- 像素验收（真实平台插件，`.scratch/accept/*.png`）：菜单 1x/1.5x/2x 深浅两套，
  14 个顶层行全部有图标、字形四周留白、勾选标记只在勾选行行尾；
  侧栏 16px 图标 14 枚完整；灵动岛胶囊无头标、卡片 messages=0 无历史行且只有两个按钮、
  messages=1 出现两条历史 + 三个按钮。
- 性能（`.scratch/bench_icons.py`，同一进程 7 轮 × 50 次均值）：`icon()` ×14
  @dpr1.5 **0.4712 → 0.4455 ms**（−5%）；`model.build()` 8 行 0.4196 → **0.5754 ms**
  （勾选层 = 1 个子控件 + 几条信号，一次性）；`MenuCheckLayer.sync()` 0.0017 ms、
  `render()` 0.1456 ms（只在菜单开着时随重绘跑）；岛内容层重建 0.1417 ms（口径未变）。

**未验证/风险**
- offscreen（fusion）下带 QSS 的 QMenu **根本不画图标**（实测 `QMenu::item` padding 一加
  图标列就没墨），所以像素断言只能在 `icons.py` 的 pixmap 层做；菜单观感用真实平台
  插件截图验收（`QT_SCALE_FACTOR` 1/1.5/2）。
- 展开卡片三个按钮在深色卡片上仍是系统默认浅色底（既有观感问题，本轮未动）。
- 头标退役后老配置里的 `island_show_icon` 不再回写，但也不会被清理（Config 只保留
  `DEFAULTS` 键）。

## L102 — 2026-10-26 — 点击余额先冒气泡，点击台词排队到它收起

**范围**：`petcore/ui/pet_window.py`、`petcore/ui/bubble.py`、`petcore/ui/app.py`、
`petcore/builtin/features/fun.click-talk/host/factory.py`（只改设置文案）、
`petcore/ui/settings/page_interaction.py`、`tests/test_petcore_click_listeners.py`、
`tests/test_petcore_bubble.py`。

**改了什么**
- **根因**：`PetWindow._on_click()` 先 `_notify_click()`（同步回调 `fun.click-talk`，
  立刻冒一条 3.2s 台词）再 `_maybe_request_click_balance()`（异步，结果回来才冒余额）。
  余额气泡 6s 一到就把台词盖掉，观感就是「台词闪一下」。主分支是 `if click_show_balance
  … elif` 的二选一；本轮按用户要求改成**排队**（主分支没有这个顺序）。
- **气泡新增 `closed` 信号**：`SpeechBubble.hideEvent` 里「原本可见才发」——进 hideEvent 时
  Qt 已清 visible 标志，所以用 `showEvent` 记的 `_was_shown` 判定；自动到时、手动 hide、
  桌宠隐藏三条路都覆盖。
- **窗口层排队**：`_maybe_request_click_balance()` 改为返回 bool（配置开 + 宿主
  `request_balance` 可调用且提交成功才算「余额接管点击」）。接管时走
  `_begin_click_talk_wait()`（连点=重新计时、只留一条，`CLICK_TALK_FALLBACK_MS = 9000` 兜底），
  否则行为与以前一致立刻 `_notify_click()`。新增公开钩子
  `notify_click_balance_presented()`：气泡可见→等 `closed`；没有气泡（免打扰/隐藏）→ 立刻放行。
  缓存命中时余额气泡在 `request()` 里**同步**冒出（presented 早于排队建立），用
  `_click_balance_serial` 识别并直接进入「等它收起」。
- **宿主接线**：`CoreHost._on_balance_result()` 成功与失败两条分支都在 `_notify(...)`
  之后调 `window.notify_click_balance_presented()`（callable 探测，异常只记日志）。
- **文案**：余额提示行与点击台词页都写清「余额气泡先冒，台词排在它收起之后」。

**验证**
- 新增 6 例（先红后绿）：余额先冒/台词等收起、连点只排一条、缓存同步路径、9s 兜底、
  宿主无 `request_balance` 时立刻回落、`SpeechBubble.closed` 只在原本可见时发一次。
  修复前前四例必红（台词已经抢在余额前面）。
- 端到端实测（`.scratch/verify_click_balance_sequence.py`，真 `CoreHost` + `PetManager` +
  真实 click-talk runtime，`QTest.mouseClick` 点桌宠）：
  ```
  [ 0.17s] click requested=[(0, True)] talk_now=''
  [ 2.05s] bubble='余额 ¥3.00' visible=True
  [ 6.20s] bubble='余额看完啦，今天也要加油' visible=True
  [ 9.41s] bubble='' visible=False
  ```
  （第二行的时间戳是首轮 `processEvents` 解码动画阻塞后第一次采样；余额气泡实际在结果到达
  那一刻就冒出来了，6.2s 收起后立刻接台词，9.4s 台词到点收起。）
- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_click_listeners.py
  tests/test_petcore_click_balance.py tests/test_petcore_bubble.py
  tests/test_petcore_self_talk.py tests/test_petcore_settings.py
  tests/test_petcore_click_sound.py -q` → **90 passed**；`ruff check petcore/ tests/` → 通过；
  全量 `pytest -q` → **10308 passed, 1 failed, 18 skipped**（2081s）。唯一失败是
  `tests/test_chat_subsystem.py::test_append_message_atomic_across_store_instances`：
  `pet/chat/session_store.py:514` 用 `str(updated_at)` 比较判断「吸收外部新消息」，
  Windows 的 `datetime.now()` 只有 ~15.6ms 粒度，同一 tick 内创建+追加就判不出更新；
  该文件本轮未改，单跑 10 次 0 失败、高负载下偶发（约 1/5–1/20），属既有 flake。

**未验证/风险**
- 兜底 9s 期间如果余额气泡超过 9s 还没收起（多页长文本），台词会覆盖它——余额文案很短，
  实际不会触发；这是「不永久憋住」与「绝不覆盖」之间的取舍。
- `_notify_click()` 是通用点击接缝：排队后**所有**点击监听者都晚于余额气泡，不只点击台词。
  目前只有 `fun.click-talk` 用它。

## L103 — 2026-10-26 — 灵动岛 × 桌宠碰撞回归 + C 盘剩余段

**范围**：新增 `petcore/engine/island_field.py`、`petcore/platform/diskmon.py`、
`petcore/ui/island_collision.py`；改 `petcore/ui/island.py`、`petcore/ui/pet_window.py`、
`petcore/ui/motion.py`、`petcore/ui/app.py`、`petcore/island/segments.py`、
`petcore/config.py`、`petcore/performance.py`、`petcore/ui/settings/pages_core.py`、
`petcore/AGENTS.md`；测试新增 `tests/test_petcore_island_field.py`、
`tests/test_petcore_island_collision.py`、`tests/test_petcore_disk_segment.py`，
改 `tests/test_petcore_island_window.py`。

**改了什么**
- **岛 × 桌宠碰撞（主分支的「撞岛被弹 / 拖岛拍飞」）**。主分支有两套实现
  （`pet/island_collision.py` 单窗同步硬墙、`pet/island_bridge.py` overlay 静态成员）；
  petcore 只有一套拓扑（每只桌宠一个顶层窗口），于是取两者之长：**墙机制照 legacy
  （同步钳制）+ 岛速采样照桥（闸门更完整）**。纯数学进 `engine/island_field.py`
  （零 Qt：胶囊体育场 `min(高,44)`、矩形径向半径、中心在轴上强制向上、冲量
  `-(1+e)vn`、`tracked_velocity`、`sample_island_velocity`），Qt 接线进
  `ui/island_collision.py`（`host.island_field`，事件驱动、零定时器）。
- **三个挂接点**：① `PetWindow._clamp_position` 末尾接 `field.clamp()`（拖拽/漫游/
  碰撞分离/缩放/换屏共用的位置出口，身体框永远进不了岛区——这就是不抽搐的根因）；
  ② `MotionController._tick_throw` 接 `field.reflect_throw()`（抛掷绕开位置出口，
  必须在物理步里反射，`e=physics.RESTITUTION=0.68`，且**落岛当落地**：法线朝上 +
  竖直速度 <120 时当帧 `stop()`，否则 is_at_rest 只认屏幕底边、motion 会永远卡在
  thrown）；③ 岛的几何回调（`moveEvent`/`resizeEvent`/动画落定/显隐都 emit）把被压住的
  桌宠经 `window._clamp_position()` 推出，真撞沿用同一条 `clamp` 业务链。
- **闸门**：不可见 / 停靠细条 / 几何动画中 → 无墙；探头宠豁免；拖拽中的桌宠只推出；
  抛掷中只推出（速度由物理步反射）。**碰撞开启时关掉 1Hz 自动避让**（两套语义同时开会
  把胶囊弹到屏幕角落；`avoid_overlaps()` 保留，关掉碰撞即恢复）。
- **撞岛反馈统一一个闸**：`IslandField.notify_hit()`（0.25s/只）覆盖挤压 + 音效 +
  岛果冻，非抛掷撞岛与抛掷撞墙共用；岛新增 `bump()`（果冻冲量 + 定向 kick 弹簧，
  kick 钳 ±3px、并进 `_animating()` 的停止判定）。
- **C 盘剩余段（默认关）**：`platform/diskmon.py` 零 Qt、5 秒一拍（钳 [5,60]）、
  只做一次 `shutil.disk_usage`（GetDiskFreeSpaceEx，无磁盘 IO）、读不到报 error 不给 0；
  `island.DISK` 进 `BUILTIN_SEGMENT_IDS` + `config.ISLAND_METRIC_IDS`（双白名单），
  胶囊上是单盒 `C 盘 412G`（盒样本 `888G`，单位不随读数跳），卡片详情「总 2.0T · 已用 1.6T」；
  设置页「指标段」加「C 盘剩余」复选；**不进告警表**（现表语义是「越高越危险」）。
- **新增设置键 1 个**：`island_collision`（全局、bool、默认 `True`），设置 →「灵动岛 →
  与桌宠碰撞」；关闭后胶囊不阻挡桌宠、岛恢复旧的自动让位。`settings/coverage.py` 不变
  （只登记菜单项）。

**验证**
- 新增 112 例（33 纯几何/采样 + 39 协调器/挂接点 + 40 磁盘段），先红的判据：纯几何模块
  不存在时 `tests/test_petcore_island_field.py` 直接 collection error；松手闸一条做过
  **变异验证**（把 `released=released` 改成 `released=False`，该例立刻红）。
- 行为序列 `.scratch/verify_island_collision.py`（真 QApplication + 真 `DynamicIsland` +
  真 `PetWindow` + 真 16ms motion 定时器），`QT_QPA_PLATFORM=windows` 与 `offscreen`
  两轮 **A1–A6 全 PASS**：
  - A1 拖宠进岛：被挡住的帧 = 78，进入重叠的帧数 = **0**，`thrown=False`，音效/挤压 0；
  - A2 岛 255–387px/s 扫向静止宠：第 1 步切 thrown，速度沿法线向外，音效/挤压各 1，
    岛 `_squish_v=0.32`、kick=(0, −1.4)；
  - A3 900px/s 抛向胶囊：反射帧 6、出射 629px/s（≤0.7 入射）、重叠帧 **0**、
    4.1s 回 `normal`；
  - A4 从墙外小速度落下：第 5 帧收手、`mode=normal`、收手后不重叠；
  - A5 `island_collision=False` 与「没有碰撞层」的位置出口序列逐像素一致；
  - A6 隐藏 / 细条 / 几何动画中三态墙均不生效（返回输入原值）。
- 性能实测 `.scratch/bench_island_collision.py`：`push_out` 命中 1.53µs、未命中
  0.84µs；`clamp` 命中 6.2µs、关闭/隐藏路径 0.75µs；`on_geometry_changed` × 4 宠
  18.6µs；**新增 QTimer 0、新增线程 0**；`shutil.disk_usage` 33µs/次，25s 内磁盘采样
  4 次、进程 CPU 0.000s。
- 视觉：`.scratch/verify_island_disk_visual.py`（**必须 `QT_QPA_PLATFORM=windows`**：
  offscreen 后端在本机渲染不出字形，全是缺字方框）产出
  `.scratch/accept/island-disk-{capsule,card}-{dark,light}.png` 与 `-real.png`；
  真实读数 `C 盘 118G`，卡片行 `C 盘 | 412G | 总 2.0T · 已用 1.6T`。
- 测试门：`QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py
  tests/test_architecture.py tests/test_pr_report_discipline.py -q` → **2247 passed**
  （208.7s，含本轮 112 例）；
  `ruff check pet/ tests/ petcore/` → 通过；`python -m petcore --check` → 退出码 0；
  全量 `QT_QPA_PLATFORM=offscreen pytest -q` → **10424 passed, 18 skipped**（1829s，
  0 失败；上一轮那条 `test_chat_subsystem::test_append_message_atomic_across_store_instances`
  时钟粒度 flake 本轮未复现）。

**复核修复（子代理只读复核后补的 6 条）**
- **P1 预钳目标被当真撞**：`_begin_move` 会先把 60–240px 外的**目标点**喂进位置出口，旧实现
  拿它算接近速度（`dt` 在 0.12–0.5s 之间时躲过 2000px/s 守卫），站着不动的桌宠会凭空切
  thrown 并与移动计划并存。新增 `clamp(..., settle=False)` / `_clamp_position(..., settle=False)`：
  **只算几何、不结算**，`_begin_move` 与 `_finish_move` 的目标钳改用这个入口。
- **落岛后悬空**：`rested` 收手后 normal 态没有重力，岛一被拖走桌宠就浮在半空。新增
  `IslandField._resting`（记停稳时的 y），岛几何变化且该宠已不在胶囊上时补一次自由落体
  （`set_velocity(0, GRAVITY*0.1)`）；用户自己挪走的不补。
- **动画期间节流表被清**：几何动画每帧都会走到「无墙」分支，旧 `reset()` 把冷却/反馈表一起清
  → 0.25s 单闸等于被 60 次/秒关掉。拆成 `reset_velocity()`（只清速度/基线/接触）与
  `reset()`（岛关闭/退出时才全清）。
- **宠-宠分离覆盖岛冲量**：`PetManager._apply_body` 在 `clamp` 已写过冲量之后又用分离速度
  `set_velocity` 覆盖；加 `not window.motion.thrown` 守卫。
- **岛速的"停手但没松手"幽灵**：`dt<0.01` 的密集上报里补一条「非拖拽且 rect 没动 → 清零」，
  否则快速拖岛停住后，旁边走进来的桌宠会被停手前的速度拍飞。
- **两处 5 列格式**：`9.96 GiB → "10.0G"`、`9.99 TiB → "10.0T"` 会撑破 `888G` 的段盒；两条 `.0f`
  分支的门改 9.95，T 档起点改 0.975T（`999G → "1.0T"`、`972G → "972G"` 仍 4 列）。
  另：`DiskMonitor.snapshot()` 保留最后一份样本，折叠→展开/隐藏→显示不再闪 5 秒 `--`。
- 顺手：`_prune_stale_keys()` 清掉已关桌宠的 `id()` 键（新窗口可能复用 id）；
  设置页补 `island_collision` / `disk` 两条用例。新增 13 例（预钳不结算、站位目标不弹飞、
  动画不清节流、`reset` 全清、落岛补重力、自己走开不补、陈旧键清理、分离不覆盖冲量）。

**实测补充（量出来才敢写）**
- 漫游实际步速（`.scratch/measure_move_speed.py`，shenshen 全部 MOVE 素材）：
  scale 0.5/0.72/1.0 下 **4.5–24 px/s**，远低于真撞门 80px/s —— 所以走路撞岛只会被
  挡住，不会被弹飞（这一条决定了不需要给「自主移动计划」加第二道闸）。

**未验证/风险**
- 岛从下方**跨过身体中线**继续推时，法线会从下翻到上，桌宠会被「甩」到另一侧（主分支
  同样的几何退化，没有扫掠解算）。实机手感是「拖到岛中间会被弹到上/下边」，不是穿模。
- 真实鼠标手感的最终确认需要用户实机拖一次；自动化只覆盖到「几何 + 速度 + 反馈计数」。
- 磁盘段读数按「系统盘（`%SystemDrive%`，默认 C:）」，不支持用户自选盘符；非 Windows
  退化为 `/`。
- `island_metrics` 的盘符概念是 `disk`，「C 盘剩余」是文案口径；将来要支持多盘需要新键。

## L104 — 2026-10-26 — 设置「扩展管理」两轴弹性（宽 / 高随窗口与字号，当前范围作下限）

**范围**：改 `petcore/ui/settings/page_extensions.py`、`petcore/ui/settings/base.py`、
`petcore/ui/settings/dialog.py`、`petcore/ui/settings/style.py`；测试新增
`tests/test_petcore_extensions_geometry.py`（12 例）。

**改了什么**
- **宽度轴**：左侧页面导航原来是「`NAV_MIN_WIDTH=190` 写死在 `_NavList.sizeHint()` +
  `Policy.Fixed`」，`NAV_MAX_WIDTH=260` 是死代码，长 mod 名只能省略号。现在
  `nav_width(widest_label_px, font_px) = clamp(最宽标签 + 35, 190, round(260×字号系数))`：
  **下限恒 190（当前范围作下限）**，上限随 `ui_font_size` 放大（18 字号 → 360），
  实际宽度由 `QFontMetrics(nav.font())` 量出来；标签变化（装载/卸载扩展）与样式
  polish 都会重算。
- **高度轴**：`page_extensions.py` 原来是 `stack.setMinimumHeight(420)` + 无 stretch
  插入 + `base.py` 尾部 `addStretch(1)` → 浏览器高度恒 420，1600×1000 窗口下方空 464px。
  改为容器 `stretch=1` 且把尾部 spacer 的 stretch 置 0：浏览器吃满整页剩余高度，
  **下限仍是 420**（实测把下限也按字号放大到 582 会让默认窗口多出一层外层滚动条，
  收益为负，故下限固定）。
- **内容宽**：`SettingsPage` 新增类属性 `content_max_width = 860`（默认不变），
  `ExtensionsPage` 置 `None` → 本页宽轴跟视口（1600 窗口下 860 → 1400），其它页仍按
  860 阅读宽度居中。
- **字号同源**：`style.nav_row_heights(font)` 同时供 QSS（`#settingsNav` /
  `#extensionsNav` 的 `min-height` 与 `font-size`）与 `dialog._load_pages` 的
  `QSize(0, …)` 使用：字号 13 → 34/32（逐像素等于改前），18 → 39/37。此前
  `ui_font_size` 只放大标签，导航文字不动，行高写死 34 会在放大字号时切字。
- **重排钩子**：`SettingsPage.reflow()`（默认空）+ `SettingsDialog.refresh_style()`
  在样式真的变了之后调用它——字号热切换不必重建对话框。

**验证**
- 先红：该文件第一版 11 例在改前 **10 红 1 绿**（纯函数与几何断言全红，唯一绿的是
  "其它页仍 860"——因为那时还没解除封顶）；改后全绿。关键判据是
  `720×500` 下 `nav.width()==190`、`stack.minimumHeight()>=420`、Mods 页
  `horizontalScrollBar().maximum() <= 110`（不回退）。
- 实测几何（offscreen，日志见 PR 报告）：900×620 时浏览器 484 高（改前 420、下方空 84）；
  1600×1000 时内容宽 1400（改前 860）、浏览器 864 高（改前 420、下方空 464）；
  900×620 + 字号 18 时外层纵向滚动为 0。
- 回归：`tests/test_petcore_settings.py`、`test_petcore_extensions_nav.py`、
  `test_petcore_market_ui.py`、`test_petcore_settings_close.py`、
  `test_petcore_p4_fixes.py` 共 81 例全绿。

## L105 — 2026-10-26 — 音乐识别重写：三源合成 + 状态机修复 + 歌词候选打分

**范围**：`examples/petcore-mods/media.music/`（新增 `audio_sessions.py`、
`window_source.py`、`title_clean.py`、`recognizer.py`、`sampling.py`、`diagnostics.py`；
重写 `runtime.py`；改 `now_playing.py`、`lyrics.py`、`players.py`、`settings_page.py`、
`mod.json` 1.1.0→1.2.0）；`petcore/config.py`（新键 `music_title_format` + 迁移别名）；
`scripts/music_probe.py`；测试新增 6 个文件、改 `tests/test_petcore_music_mod.py`。

**改了什么**
- **三源识别**（判定表见 `docs/PETCORE-MOD-FORMAT.md` §13.3）：SMTC 主源 +
  WASAPI 音频会话（逐进程 Active/静音/峰值）裁判"在不在出声" + 已登记播放器的窗口
  标题兜底（foobar2000/AIMP/Winamp）。原先只有 SMTC 一条源：不注册 SMTC 的播放器永远
  识别不到，播放器静音时又照唱。
- **修掉 8 个可复现缺陷**：①单拍采样失败就 `_forget_track()` → 现在区分"读失败"与
  "没在放"，缺席只冻结时钟、不换歌（只有换歌才替换歌词）；②唱歌重试 4 次后永久放弃 →
  2^n 拍退避、永不放弃；③取词一次失败拉黑整首 → 60 秒冷却、每曲最多 3 次、首次失败
  说清原因；④切宠后循环残留 → 逐 slot lease/release（`presentation.for_slot`）；
  ⑤无采样令牌 → 每拍一个，迟到结果丢弃；⑥纯音乐先唱 1–8 秒 → 曲目开始先观察一拍；
  ⑦`say` 失败仍推进行号 → 不推进（同一行仍只冒一次）；⑧`_post` 抛错时 `_inflight`
  永久为 True → 复位。
- **歌词质量**：取词前用移植来的 `title_clean.clean_web_title` 清洗查询词（只用于搜索，
  不改显示）；候选按「歌名 1.0 / 歌手 1.0 / 专辑 0.4 / 时长 1.0」加权、缺失字段重归一、
  阈值 0.55，取分最高者而不是"第一个歌手名命中的"——这是"认错歌"的根因（翻唱同名曲
  的歌手字段里也常带原唱名）；新增 lrclib 源（海外曲目 + 显式 instrumental 标记）。
- **诊断**：设置页「识别诊断」卡（按钮 + 只读多行文本 + 复制）与 `scripts/music_probe.py`
  共用 `host/diagnostics.py`；文本只有 app_id / 可执行名 / 曲名 / 状态与数值，无 URL、
  路径、代理与歌词正文。
- **新设置键 1 个**：`music_title_format`（全局，默认 `""`），旧壳 `foobar_title_format`
  按别名迁移。音频会话与窗口标题源**不设开关**（可由应用推断的实现参数），不可用自动降级。

**验证**
- 测试：新增 6 个文件共 **102 例**（判定表 22 / 探针 22 / 标题真值 28 / 取词质量 14 /
  状态机 11 / 诊断 5），改 `test_petcore_music_mod.py` 后 38 例；
  与主分支 `pet/music_title.py` 做过**差分验证**（17 条真值 × 3 种 artist + 4000 组随机
  输入，diffs=0）。
- 实机（本机 Windows 11，2026-10-26，`.scratch/verify_music_runtime.py`，只读）：
  ```text
  A. 真实三源（网易云正在播）
  SMTC：1 个会话  cloudmusic.exe MUSIC(1) PLAYING
  音频会话：2 个（Active 1）  cloudmusic.exe active mute=no peak=1.00
  判定：在播 · 来源=系统媒体会话 · 曲目=《开不了口》—周杰伦 · 置信度=有音频证据
  运行时 4 拍：status=playing source=smtc track=周杰伦 - 开不了口 singing=True；事件 [('anim','悠闲哼歌',True)]
  B. 窗口标题兜底（SMTC 置空，窗口枚举与音频会话都是真的）
  播放器窗口标题：1 个  cloudmusic.exe 「开不了口 - 周杰伦」
  判定：在播 · 来源=播放器窗口标题 · 置信度=有音频证据
  运行时 4 拍：status=playing source=window track=开不了口 - 周杰伦 singing=True
  ```
  这轮验收抓到一个真实缺陷并已修：窗口源在无格式串时把整条标题同时当歌名与歌手，
  气泡显示成《开不了口 - 周杰伦》—开不了口 - 周杰伦。
- 开销（本机实测，每拍，200/100 次取中位与 p95）：SMTC 3.08ms、音频会话 median 1.73
  / p95 2.48 / max 3.27ms（缓存 endpoint manager；不缓存是 24ms）、窗口枚举 median 0.57
  / p95 1.34ms（仅 SMTC 无在播会话时）。生产走后台线程，GUI 线程每拍只做判定。
- **全量门禁**：`1 failed, 10558 passed, 18 skipped in 1537.91s`。唯一失败是主分支
  chat store 的既有时序 flake（`tests/test_chat_subsystem.py::test_append_message_atomic_across_store_instances`）：
  本批未触碰 `pet/chat`，在 `git worktree` 的干净 HEAD 上同样 6 次里 1 次失败，
  已登记进 PR 报告 §3.6，不在本批顺手改。
- **独立审查（只读子代理 + 变异测试）后修复的 9 条**：①`control_playback` 写成类属性
  被绑成方法，四个播放命令 100% 失败（改成实例属性 + 后台线程执行，补 2 例并做变异验证）；
  ②SMTC 会话暂停时窗口源白采不采信 → 「在播」证据优先（补 3 例）；③`exe_name` 没取
  basename（路径形状 app_id 让静音证据失配、泄漏安装路径）；④删掉没人用的
  `MusicRuntime.diagnose()`；⑤删掉 `lyrics._get_json` 的重复定义；⑥设置页一次性线程补
  `close_thread_loop()/audio_sessions.close()` 收尾；⑦"认不出曲目"按播放器说明一次；
  ⑧取词在飞时最多再等 3 拍再唱（纯音乐少唱 2 秒，普通曲目不受影响）；⑨端口纪律测试
  从 2 个模块扩到 10 个（变异验证会红）。

**未验证 / 风险**
- 蓝牙/独占输出（音频会话不可见 → 按 SMTC 判）、浏览器视频（开关关闭时整体否决）、
  多宠同时唱歌的真机观感，均只有单测/静态论证，未实机复现。
- 标题启发式「视频站点特征否决」**刻意没做**：B 站的 MV 标题同样带站点后缀，按标题否决
  会把正经音乐视频也挡掉，代价大于收益；仍由"浏览器会话开关默认关闭"兜住。
- Windows 以外的平台：`audio_sessions`/`window_source` 返回空，识别退化为 SMTC。

## L106 — 2026-10-27 — 语音全链路 + champion 彩蛋 + 关于页致谢/签名

**主题**：petcore 的语音真正可用（自语/点击/彩蛋出声、本地部署模型、语音页），关于页补上
完整的致谢体系（作者、贡献者、特别鸣谢、issue/PR 协作者、B 站粉丝、签名），并把「自言自语」
做成会连说 5 句 champion 台词的彩蛋。

**实现（新增文件）**
- `petcore/community/{__init__,model,store,service}.py`（+71/+352/+191/+338）：致谢数据模型、
  随包快照/运行期缓存、刷新策略（GitHub 贡献者 + issue/PR 作者；B 站免登录总数 + SESSDATA
  全量；失败/半截不覆盖）、B 站凭据与签名。
- `petcore/net/{github,bilibili}.py`（+138/+203）：唯一联网出口；限流/风控/截断分类；
  Cookie 只走请求头。
- `petcore/ui/settings/{page_voice,folds,signature_pad,credits_job,page_about_thanks}.py`
  （+722/+58/+322/+91/+579）：语音页、折叠区、手写签名、守护线程刷新、六区致谢面板。
- `scripts/fetch_community_credits.py`（+173）：生成 `petcore/community/data` 快照；partial 拒绝写入；
  Cookie 只从环境变量/文件读。
- `petcore/community/data/credits.json`（+745，17 贡献者/124 协作者/4 作者账号/4 特别鸣谢）、
  `petcore/community/data/fans.json`（+3955 / 86KB，3948 位粉丝，vmid 293026389，
  `fetched_at=2026-10-27T08:43:44+08:00`）。
- 测试：`test_petcore_speech_local.py`（+350）、`settings_voice`（+331）、`say_sequence`
  （+185）、`community_store`（+176）、`community_service`（+298）、`net_credits`（+198）、
  `about_thanks`（+349）、`credits_job`（+80）。

**实现（修改）**
- `petcore/net/tts.py`（+179/−0）：`local` provider、`local_synthesize`（OpenAI 兼容 /
  通用 JSON；`prefer_direct=True`、`http/https`、base64 响应）。
- `petcore/speech/service.py`（+91/−6）：local 可用性（endpoint 为空即未配置）、音色、后缀、
  flavor 含 endpoint/protocol/path/model/format；`optional_secrets` 允许本地 Key 留空。
- `petcore/config.py`（+108/−5）：7 个 `speech_local_*` + 4 个自语/点击语音与彩蛋键；归一化；
  **不再 import `urllib.parse`**（架构门抓到后改手写前缀校验）。
- `petcore/ui/settings/dialog.py`（+44/−5）、`page_about.py`（+80/−6）、`base.py`（+69/−16，
  `reveal_text` 展开折叠区）、`style.py`（+56/−2）、`icons.py`（+64/−6，`voice` 字形）。
- `petcore/contracts/host.py`（+9/−1）、`ui/app.py`（+103/−1）、`ui/pet_window.py`（+189/−16）、
  `ui/bubble.py`（+25/−0）：`say_sequence` 端口/适配器/定时器链与取消点、`full_text()`。
- `fun.self-talk`（+175/−7，mod 1.1.0）、`fun.click-talk`（+67/−3，mod 1.1.0）、
  `tool.links`（+1/−1，夸克分享地址）、`dsh-pet-core.spec` 与
  `scripts/build_petcore.ps1`（datas/--add-data 增加 `petcore/community/data`）。
- 文档：SPEC/ARCHITECTURE/MAIN-PARITY/SETTINGS-CHANGE-GATES/CONTEXT/README/AGENTS；
  测试：`test_petcore_settings.py`、`test_petcore_about_page.py`、`test_petcore_self_talk.py`。

**行为**
- 自语/点击台词默认朗读（各自开关）；彩蛋默认 8%，命中时 `say_sequence` 连冒 5 条
  （英文主文案 + 中文副标题），**每出现一条才朗读该条**（`on_show`），不在开头就把 5 个
  合成任务全塞进队列；任何新 `say/show_image/隐藏/关闭` 取消剩余；隐藏态不朗读。
- 语音页统一 `speech_*` 与本地模型；`SpeechRequest.rate/volume` 留空时用 `speech_rate`/
  `speech_volume`（页面滑条对自语/点击/报时都生效）；SAPI 独立 `speech_sapi_voice`；
  本地服务未配置/未安装时回退 edge→sapi；服务已配置但连接失败时状态行给稳定原因，不自动换云端。缓存键包含本地服务身份。
- 本地 TTS 用 `direct_only=True`（失败也不切系统代理）；endpoint 只收 http(s) 且拒绝
  `?`/`#`。
- 关于页始终有「版本与诊断 / 致谢」两个分页；六个折叠区；粉丝只渲染当前 60 条，
  搜索/翻页不联网；打开关于页 10 分钟冷却、`credits` 6h/`fans` 24h 才后台刷新；
  失败保留旧名单，半截名单不落盘；SESSDATA 只进钥匙串（保存时校验、只存值），
  界面/日志/诊断不回显。
- 签名固定 `<data_root>/community/signature.png` + `signature.json`，原子覆盖，不参与设置回滚。
- 夸克网盘入口改为 `https://pan.quark.cn/s/68fc681ae486`。

**独立审查（只读子代理）后修复**
- P1：隐藏态下自语/彩蛋仍出声 → `_speak`/`_play_champion` 按 `say` 结果与 `visible()` 闸门；
  补「隐藏不出声」两例。
- P1：语音页语速/音量滑条没人读 → `SpeechRequest.rate/volume` 默认 None，服务端用
  `speech_rate/volume` 填充；补一例断言合成器收到 1.4/0.6。
- P2：彩蛋开头排队 5 条语音 → 改为 `say_sequence(on_show=...)` 逐条朗读；测试同步改为
  按条触发。
- P2：保存后 `dirty()` 不消（音色被截断 64 字）→ `confirm_save` 同步音色控件；补一例。
- P2：`_on_job_done/_on_job_failed` 先碰控件后判 `_disposed` → 守卫提前；`_clear_layout`
  先 `setParent(None)`。
- P2：刷新线程与 Qt 退出无协调 → 新增 `cancel_all()`（守护线程 + 0.5s join），在
  `quit_app`/`aboutToQuit` 调用；`_report` 在无 QApplication 时不再 emit；`_thread` 在
  finally 清空。
- P3：SAPI 与 Edge 共用音色键 → 新增 `speech_sapi_voice`；`sessdata_value` 拒绝不含
  SESSDATA 的整段 Cookie；`fetch_url(direct_only=True)` 杜绝本地请求走代理；
  endpoint 拒绝 `?`/`#`；`reveal_text` 只展开选中命中并延后一拍滚动；刷新只在结束时
  reload 一次 memo；credits 6h TTL 真正生效（避免每次开关于页都打 5 次 GitHub）。

**验证**
- `.venv/Scripts/ruff check pet/ tests/ petcore/` → All checks passed。
- 聚焦（审查修复后）：语音/自语/时序/社区/致谢/架构共 131 passed；`credits_job` 2 passed。
- 架构门：`test_petcore_architecture.py` 通过（曾抓到 `config.py -> urllib.parse`，已修）。
- 全量 petcore：`2148 passed in 183.37s (0:03:03)`（审查修复后重跑）；粉丝快照批次
  （含 `Fans.total` 修复与 3 个新用例）后重跑为 `2154 passed in 281.43s (0:04:41)`；
  第二轮审查修复后终跑 **`2160 passed in 278.84s (0:04:38)`**。
- 全仓：`.venv/Scripts/python -m pytest -q` → `10652 passed, 19 skipped in 1375.53s (0:22:55)`。
- `python -m petcore --check`：输出完整 JSON，`strict.problems=[]`。
- 性能（Windows 11 26200 / Python 3.12.10 / PySide6 6.12.0，`.scratch/bench_thanks.py`）：
  关于页构造 median 12.09ms / p95 17.20ms；致谢面板 10.70/15.78ms；粉丝翻页
  3.80/6.41ms；搜索 0.65/1.11ms；内存增量 0.26MB。
- 同一基准换成**随包真实快照**（3948 粉丝 / 17 贡献者 / 124 协作者，`.scratch/bench_thanks_real.py`，
  每项 200/1000 次）：关于页构造 median 24.62ms / p95 42.43ms；致谢面板 12.91/21.27ms；
  66 页里随机翻页 5.99/8.93ms；3948 条搜索 0.78/1.20ms；面板内存增量 0.26MB。
  真实名字比合成名长，所以构造与翻页比合成数据略高，仍在目标线内。
- 真实数据渲染（windows 平台，`.scratch/shots/thanks_real_*.png`）：第 1/66 页 60 个名字
  4 列排布正常；搜「鱼」筛出 90 位、分 2 页；第 66 页正常；SESSDATA 行与签名区无重叠。
- 实机：`python -m petcore --root .scratch/gui-app-root` 启动日志正常；真实平台渲染
  `.scratch/about_thanks_full.png` / `voice.png` 目视通过（折叠头左对齐、卡片/按钮正常）。

**B 站粉丝快照（2026-10-27 补抓）**
- 用户装好 Kimi WebBridge 扩展后，用其登录态在 `space.bilibili.com/293026389/relation/fans`
  页面内同源 `fetch` 抓 `x/relation/fans`：79 页 × 50，**0 报错、0 重试**，共 3950 条记录；
  3 条「账号已注销」占位名按 `normalize_fan_name` 去重后为 **3948** 个唯一用户名，
  与接口返回的 `data.total=3950` 对得上（差 2 即这两条重复占位）。
- 落盘 `petcore/community/data/fans.json`（`{schema:1, vmid, fetched_at, total, names}`，与
  `scripts/fetch_community_credits.py --fans` 写出的形状一致），UTF-8 无 BOM，86KB。
- **真数据一到就暴露的缺陷（已修）**：「有没有新粉丝」原本拿 `len(去重后名字)` 和 B 站
  `total` 比，而快照天然差 2（3 条「账号已注销」→ 1 条），于是配了 SESSDATA 的用户每次
  打开关于页都会判定「名单变了」并重拉 79 页。改为把 B 站口径的 `total` 一起持久化：
  `Fans.total`（`parse_fans` 读、`save_cached_fans` 写、`fans.json` 记 3950），
  新增 `CommunityService.known_total()` 供 `refresh` 比较；`fans_changed` 从比长度改为
  比名字元组（长度相同但内容变了也算更新）。回归用例
  `test_refresh_skips_full_fans_when_duplicate_names_collapse`、
  `test_full_pull_records_bilibili_total_so_the_next_check_is_cheap`。
- 新增验收测试 `tests/test_petcore_community_bundle.py`（+4）：随包 `credits.json`/`fans.json`
  必须存在、可解析、`vmid` 正确、名字非空/无重复/不超 64 字/过得了 normalize、
  `total ≥ 名字数且 >0`、`fetched_at` 可解析、上游项目与三位画师在特别鸣谢里、
  文件 UTF-8 无 BOM 且 ≤2MB。以后谁把快照退回空占位，这条测试会红。

**第二轮审查（真数据到位后，只读子代理）后修复**
- P2：比较用的数来自 `x/relation/stat`（`follower`），持久化的却是 `x/relation/fans`
  的 `total`，两个接口一旦差 1，「拉完还是不等」会永久循环 → `_refresh_fans` 增加
  `stat_total` 参数，优先记录 stat 的数（名单接口的 total 只作兜底）。
- P2：名单接口缺 `total` 时 `total or 0` 会被 `parse_fans` 夹到名字数，等于把上面那个
  P1 原样恢复 → 同上，改用 stat 的数；`parse_fans` 的夹取只用于防御坏数据。
- P2：`fetch_fan_count` 在 `data` 缺 `follower` 时静默返回 `0`（假 0）→ 改为必填校验，
  缺失/非数字一律 `NetworkError(reason=protocol)`；补 3 例参数化测试。
- P2：`scripts/fetch_community_credits.py --fans` 不去重，按文档重跑会写出 3950 条，
  `tests/test_petcore_community_bundle.py` 立刻红且报错指向「normalize」→ 脚本改为
  与 `parse_fans` 同样的保序去重；测试报错文案拆开。
- P3：`fans_changed` 用元组比较（页序抖动也算变了）→ 改为集合比较；`fan_total()`
  这个返回名字数的旧方法删掉，只留 `known_total()`；`_refresh_fans` 不再可能报 `fan_total=0`。
- P3（测试加严）：`total-len(names)` 落在 0..20、`fetched_at` 不在未来一年外、每个名字
  `normalize_fan_name(name) == name`、`dsh-pet-core.spec` 与 `scripts/build_petcore.ps1`
  都带 `petcore/community/data`（打包漏了源码树测试不会红）；新增「老缓存无 total →
  一次全量自愈 → 之后不再全量」与「stat 口径优先于名单 total」两例。
- P3（文案）：关于页粉丝数补「· B 站显示 3950 位（含同名占位）」，状态行同步，
  避免同一页出现两个说不清的数字。

**未验证 / 风险**
- **粉丝快照是一个时间点**：`petcore/community/data/fans.json` 抓于 2026-10-27 08:43，
  之后新关注的粉丝要等关于页「刷新名单」（需 SESSDATA）或重跑
  `scripts/fetch_community_credits.py --fans` 才会出现；抓取本身需要登录态，
  因此在 CI 里不可复现（本次是通过用户浏览器登录态抓的）。
- 本地 TTS 只在注入传输上验证请求形状/缓存/回退，**真实本地服务发声未验证**。
- 全仓 `pytest -q` 已通过（10652 passed / 19 skipped）；跑完后仅追加了「无效本地地址保存时给出状态」
  这一条 UI 文案改动，已由聚焦用例覆盖。
- 非 Windows 平台、真实 B 站刷新在 CI 中不可复现（需要登录态）。

## L107 — 2026-10-27 — Smart App Control 拦截 setup/卸载器：安装时签 unins000.exe

**主题**：用户报「之前装的桌宠 setup 和 uninstall 都被微软的应用安全控制拦」。定性为本机
Smart App Control（`VerifiedAndReputablePolicyState=1`）拦下 CodeIntegrity 3077/3118，
被拦对象是安装时才生成、从未签名的 `unins000.exe`；Defender 0 检出。修复是给安装器加
「安装时签卸载器」，不关闭任何安全策略。

**实现**
- `packaging/petcore.iss`（+10）：`#ifdef SignUninstaller` → `SignTool=devsign` +
  `SignedUninstaller=yes`。
- `scripts/build_petcore.ps1`（+18/−2）：带 `-SignThumbprint` 时给 ISCC 传 `/Sdevsign=…`
  与 `/DSignUninstaller=1`；不带时与原流程一致。
- `scripts/sign_artifact.ps1`（+49，新）：单文件 Authenticode 签名（SHA256 + 时间戳，
  时间戳失败退回无时间戳），充 Inno 的 SignTool（本机无 Windows SDK 的 signtool.exe）。
- `scripts/install_dev_cert.ps1`（+74，新）：把公钥 `.cer` 装进 `CurrentUser\Root` +
  `TrustedPublisher`，`-Check` 只校验；拒绝含私钥的证书文件。
- `tests/test_petcore_sac_signing.py`（+76，新，4 例）：锁定 iss 的开关块、构建脚本的
  `/Sdevsign=`/`/DSignUninstaller=1`、签名与装证书工具存在且不发私钥、以及
  「先签名 exe 再做冒烟」的顺序。

**证据（本机实测）**
- 定向：`dsh-pet-core.exe`（`CN=DSH Pet Core Dev`）在 SAC 强制下跑 `--check` 退出 0，
  3077 增量 0——说明本机开发证书能过 SAC，问题只在未签的卸载器。
- 端到端（`.scratch/verify_sac_install.ps1`）：静默装到 `.scratch/sac-install` →
  `dsh-pet-core.exe`/`unins000.exe` 均 `Valid / CN=DSH Pet Core Dev` → 已安装 exe
  `--check` exit 0 → 静默卸载 exit 0、目录删除 → **3077 新拦截 0**。
- 产物：`dist-sac-2026-10-27/dsh-pet-core-setup.exe`（285MB，已签）、
  `dsh-pet-core-dev.cer`（公钥，换机器测试时装它）。
- 回归门：`tests/test_petcore_candidate_packaging.py` + `test_packaging_keyring_notices.py`
  26 passed；`tests/test_petcore_sac_signing.py` 4 passed；`ruff` 全绿。

**未做（有意）**
- 不关闭 Smart App Control（关了只能重置系统才能开回来），也不给 SAC 加「例外」——它不支持。
- 自签证书只覆盖本机测试；对外分发仍需 CA 证书（EV 有即时信誉），文档
  `docs/ONEDIR_PACKAGING.md`「Smart App Control 拦截 setup / 卸载器（2026-10-27）」写了边界。
- 未在第二台机器上复验「装证书后放行」，只在本机与脚本 `-Check` 上验证。

## L108 — 2026-10-27 — AI 三项改为扩展注册项 + 气泡层级跟随桌宠

**主题**：用户报「全新安装、什么都没勾，右键菜单却出现 AI 对话/看看屏幕/截图提问，
加装扩展里还列出 4 个没装过的扩展」。查证后是两件事：菜单三项是 core 写死的特例
（没扩展也在），扩展列表是用户数据目录里的旧副本（不是 setup 装的）。顺带修掉「气泡压住
右键菜单」。

**根因（有证据）**
- AI 三项在 `menu_actions.core_items()` 里是 `owner="core"`，默认布局
  （`menu_templates/petcore-default-v1.json` 与 `menu_layout.BUILTIN_DEFAULT_LAYOUT`）
  用裸 id `ai_chat/look_screen/screen_capture` 摆位；点下去才 `run_feature_command("ai.chat", …)`。
  所以没装 ai.chat 也在。扩展的常规通道是 `Contribution(kind="menu")` → 注册成
  `<owner>:<id>`，没装就不注册——三项没走这条路。
- 那 4 个扩展在 `%APPDATA%\dsh-pet-core\mods`（2026-10-21 09:07，voice.chime 1.0.0，
  随包已 1.1.1），当天日志有
  `duplicate mod id 'voice.chime': …AppData… overridden by E:\dsh-pet-core\mods\voice.chime`
  ——旧安装目录与用户目录两份并存，安装目录那份随 `E:\dsh-pet-core` 一起删了。安装包本身
  每条 mod 的 `Source` 都带 `Tasks: mod_*`、任务全部 `Flags: unchecked`。
- 气泡是**无父窗口的顶层** `Qt.Tool`：非置顶时它自己 `raise_()` 会排到所有普通窗口之上，
  于是压住其它应用与右键菜单。置顶标志本来就跟着 `always_on_top` 走，问题在「独立顶层窗口」。

**实现**
- `examples/petcore-mods/ai.chat/host/__init__.py`（+30）：新增 `open` / `look_screen` /
  `screen_capture` 三条菜单 contribution（label/icon/order 与旧 core 项一致）。
- `petcore/ui/menu_actions.py`（−22）：删掉三个 core `MenuItem`；`run_ai_command` 保留给热键。
- `petcore/ui/menu_layout.py`（+42/−6）：`BUILTIN_DEFAULT_LAYOUT` 改用 `ai.chat:*` id；
  新增 `migrate_p11_menu()`（节点 id 改写，幂等）与 `LEGACY_ID_MAP` 三条映射（老 hidden/order 仍生效）。
- `petcore/menu_templates/petcore-default-v1.json`（3 处 id）。
- `petcore/ui/app.py`（+30/−6）：`_register_feature_menus` 的 callback 带 `_menu_slot()`；
  新增 `active_topmost()` / `show_context_menu()`（扩展不许 import `petcore.ui`，走 host 鸭子类型）；
  `reload_menu` 接上 `migrate_p11_menu`。
- `petcore/ui/pet_window.py`（+8/−4）：`SpeechBubble(self)` —— 气泡成为桌宠窗口的从属窗口；
  右键菜单改走 `show_context_menu(..., topmost=self.always_on_top)`。
- `petcore/ui/menu.py`（+41）：`prepare_menu()` / `show_context_menu()` 统一层级规则。
- `petcore/ui/settings/page_mods.py`（+27）：详情新增「来源：安装目录 / 用户数据目录 / 源码树」
  （判据复用 `trust.is_trusted`，与「授权」同源）。
- `petcore/ui/settings/coverage.py`（−3）：三项不再是 core 菜单项，移出覆盖表。
- `examples/.../tool.quick-launch/host/factory.py`（+8/−1）：快捷启动菜单也走 host 的同层入口。

**测试**
- 新增 `tests/test_petcore_ai_menu_registration.py`（4 例）：没注册 → 菜单无三项；注册后按原位
  回来且不重复；`migrate_p11_menu` 保留 hidden 记忆；老 `hidden=["ai_chat"]` 仍生效。
- 新增 `tests/test_petcore_context_menu_layer.py`（3 例）：置顶时菜单带
  `WindowStaysOnTopHint`、非置顶不带、`build_menu` 返回 None 不炸。
- 新增 `tests/test_petcore_installer_mods_opt_in.py`（5 例）：`{app}\mods` 的 Source 必须带
  `Tasks: mod_*`；每个 `mod_*` 必须 `unchecked`；构建脚本不把 examples 打进包；卸载只删
  `{app}\mods`；每个示例 mod 有安装入口。
- 扩充：`test_petcore_bubble.py`（气泡的 parent 就是桌宠窗口）、`test_petcore_feature_command_slot.py`
  （菜单命令带打开菜单那只桌宠的 slot）、`test_petcore_extensions_nav.py`（来源三态）、
  `test_petcore_ai_mod.py` / `test_petcore_menu_layout.py` / `test_petcore_slingshot_menu.py` 同步新 id 与
  `MenuStub` 的层级接口。

**实机验证**（`.scratch/verify_l108_menu.py`，真实 CoreHost + Config + paths.mods_dirs）
- 干净 root：菜单 = 彩蛋图片/切换角色/播放动画/桌宠控制/工具与帮助/免打扰/扩展/桌宠设置/退出
  —— **没有 AI 三项**，`load_result.mods` 为空；截图 `.scratch/shots/l108_menu_clean.png`。
- 装上 `examples/petcore-mods/ai.chat`：菜单 = …播放动画/**AI 对话/看看屏幕/主动识屏/截图提问**/桌宠控制…
  位置与旧版一致、不重复；截图 `.scratch/shots/l108_menu_with_chat.png`。
- 用户机器上那 4 个旧副本已删除（`%APPDATA%\dsh-pet-core\mods` 现为空）。

**未验证 / 风险**
- 「气泡不再压住菜单」只做到 **层级根治（从属窗口）+ 菜单同层**：自动化里无法制造
  「两个置顶窗口互相覆盖」的真实合成，只能靠单测（parent/flag）与实机观察。实机请重点看两条：
  桌宠取消置顶后气泡是否跟着退；右键时菜单是否总在气泡之上。
- 老用户布局迁移只覆盖 `menu_layout` 的节点 id 与 legacy hidden/order；若有人手改过
  `menu_templates` 之外的私有布局文件（不存在此路径），不在覆盖范围。

**门禁与产物（L108 收尾）**
- `ruff check pet/ tests/ petcore/ examples/` → All checks passed。
- 全量 petcore：**2180 passed in 248.09s**（L107 时 2164，+16 例：AI 注册 4、菜单层级 3、
  安装器 opt-in 5、来源 1、slot 2、气泡从属 1）。
- 文档门：`tests/test_petcore_docs.py tests/test_pr_report_discipline.py` → 317 passed。
- `python -m petcore --check` → exit 0，`strict.problems=[]`。
- 重新出包：`dist-sac-2026-10-27b/dsh-pet-core-setup.exe`（已签名 + 时间戳，附 `dsh-pet-core-dev.cer`）。
  端到端 SAC 验收：installer exit 0 → `dsh-pet-core.exe` / `unins000.exe` 均
  `Valid / CN=DSH Pet Core Dev` → 已安装 exe `--check` exit 0 → 静默卸载 exit 0、目录删除 →
  **3077 新拦截 0**。

## L109 — 2026-10-27 — 新增《petcore 扩展制作指南》（动手向）

**主题**：用户要「各种 mod 的制作/开发方法、素材包放哪、功能型 mod 怎么做怎么接」。
现有 `PETCORE-MOD-FORMAT.md` 是字段级参考（632 行）、`examples/README.md` 是样板清单，
缺一份从零到能装进设置页的动手指南，尤其缺「东西放哪个目录」和「哪些声明其实没接线」。

**实现（纯文档）**
- 新增 `docs/PETCORE-MOD-DEVELOPMENT.md`（约 500 行）：
  1. 三类产物（feature / 角色包 / 内容块）与「内置 feature 不算扩展」的边界；
  2. **放哪**：仓库开发树 vs `<data_root>/mods` vs `<install>/mods` vs `--mods-dir`，
     以及 `repo/mods` 与 `--mods-dir` 里 feature **永远 disabled** 的判据；
  3. 最小可运行骨架（`mod.json` + `host/{__init__,factory,runtime,settings_page}.py`），
     每个文件给完整代码与职责；
  4. 接线点：`menu` / `settings_page` 的 `data` 键真实效力、命令面是 `runtime.commands`
     （不是 `Contribution(kind="command")`）、`slot` 语义、端口选型表；
  5. 线程铁律（只有 `scheduler` 跨线程安全；`http`/`synthesize` 阻塞；`on_ask` 在后台线程）；
  6. 配置与数据（第三方键落 `extra` 的限额、`storage.data_dir` 原子写）；
  7. 本地闭环（`mods validate/install/list/doctor/remove`、重载扩展、日志位置、两个已知坑）；
  8. 打包与分发（单层 wrapper、ZIP 安全扫描、`install.json`、`.trusted` 只在安装目录、
     无签名无校验）；
  9. 角色包：两种来源、`manifest.json` 字段、15 类动画目录映射、`body_box` 的几何意义、
     三条导入入口、`pack-character` 的真实行为与**不支持项**；
  10. 内容块 `sounds/themes/phrases/seasonal` 当前无消费方（别照抄）；
  11. 红线与门禁表、排错对照表（错误原文→原因→修法）、提交 checklist。
- 互链：`docs/INDEX.md` 登记新行并同步 `PETCORE-MOD-FORMAT` / `PETCORE-CHARACTER-PACKS` /
  `examples/petcore-mods/README.md` 的「何时必读」；上述三份 + `ASSET-PIPELINE.md` 正文首/尾
  各加一条指向新指南的说明。

**验证（不是"写了就算"）**
- `.scratch/verify_mod_guide.py` 直接**解析文档**里的 5 个代码块生成 `hello.timer`，然后：
  `mods validate → ok`；`mods install → installed hello.timer 1.0.0`；
  真实 `CoreHost` 加载 → `loaded features` 含 `hello.timer`；右键菜单 →
  `扩展 → 整点打招呼 → 打个招呼`；`runtime.commands == ['greet']`；设置导航出现「整点打招呼」。
  文档里写的骨架因此是**可执行的最小实现**，不是示意。
- 顺带纠正了三处容易抄错的 API：`ports.pets` 没有 `pet(slot)`（只有 `pets()/primary()/active()`）、
  `value_field()` 是只读展示（可编辑要用 `QLineEdit`）、菜单项默认进「扩展 → <manifest 名>」子菜单。

**未覆盖 / 风险**
- 这是文档变更，不改运行行为；`tests/test_petcore_docs.py` 与索引互链规则已跑过。
- 指南里标注了三处「代码与文档/注解不一致」：`settings_factory` 实收 host 而非 `FeatureContext`、
  10 个 contribution kind 只有 2 个被消费、`execution: worker` 是死路。**只记录，不在这批修**。

## L110 — 2026-10-27 — 新增 `tool.ai-browser`：只开国模 AI 站的轻量浏览器 + 接口文档探针

**主题**：用户要求「按 mod 开发文档做一个只开 DeepSeek/豆包/千问/Kimi 等站点的轻量浏览器扩展，
打包 ZIP 导入，用来验证接口文档是否真的可行」。

**实现（新扩展，未改 core）**
- 新增 `examples/petcore-mods/tool.ai-browser/` 1.0.0（9 个文件、约 1073 行）：
  `mod.json`、`host/{__init__,factory,sites,engine,external,runtime,browser_window,settings_page}.py`。
  - `sites.py`：8 站站点表（含实测重定向的 `qianwen.com`、`baidu.com`）+ 关键词/URL 解析 +
    后缀边界白名单（纯函数，零 Qt/零网络）。
  - `browser_window.py`：`QMainWindow` + `QWebEngineView` + 工具栏/站点按钮/拦截横幅；
    `acceptNavigationRequest` 只放行主框架白名单、`createWindow` 回落本页；命名 profile
    （持久 cookie/cache + Chrome UA）、单例窗口、几何写 `feature-data` 并按屏幕可用区钳制。
  - `engine.py`：`find_spec` 探测宿主是否有 QtWebEngine（安装包没有）。
  - `external.py`：纯标准库降级——Edge `--app` 窗口（复用登录态）→ 系统默认浏览器。
  - `runtime.py`：无 Qt；`commands={"open"}`、开关闸门、逐级降级气泡；`slot` 形参按契约声明。
  - `settings_page.py`：开关 / 默认站点 / 额外白名单 / 当前内核档位 / 打开按钮；
    `dirty/confirm_save/discard_changes/changed.emit()` 按契约。
- 测试：新增 `tests/test_petcore_ai_browser_mod.py`（14 例，无 Qt 无网络）覆盖站点解析、
  域名伪装、`extra` 归一化、清单/加载、menu+settings 配对、运行时代码红线、开关闸门与两条降级；
  `tests/test_petcore_example_mods.py` 的 `IDS` 加入新 id。
- 打包：`packaging/petcore.iss` 新增 opt-in 任务 `mod_aibrowser`（默认不勾选）+ 源目录/`.trusted`
  两行；`test_petcore_installer_mods_opt_in.py` 要求每个 example 包都有安装入口。
- 文档：`PETCORE-MOD-DEVELOPMENT.md` 新增 §4.1「宿主能力与窗口：实测边界」；
  `PETCORE-MOD-FORMAT.md` §7 补 6 行（capabilities 不是闸门 / 窗口事实可行 / 宿主模块差异 /
  CLI 接受 ZIP）；`examples/petcore-mods/README.md` 加包说明与安装命令。

**验证（真实环境，非 mock）**
- `mods validate → ok`；目录安装 → `enabled`；`dist-extensions/tool.ai-browser-1.0.0.zip`
  （9 files / 14756 bytes / sha256 701969107fd4）→ 装进全新 root 也是 `enabled`。
- 真 `CoreHost` + 真扩展 + 真 WebEngine：`features` 含 `tool.ai-browser`、`diagnostics == []`、
  命令返回 true、窗口创建、Kimi 首屏可读 2188 ms、`https://example.com` 导航被拦
  （横幅「已阻止跳转到 example.com…」）、地址栏 `example.org` 被拒。
- 真 `SettingsDialog`：「扩展管理 → 加装扩展 → AI 浏览器」渲染正常；取消勾选 → 内存 false →
  `_commit()` → 磁盘 false → 勾回 → 磁盘 true；「内核」行显示「内嵌 Chromium（源码运行环境）」。
- 降级实机：把 `PySide6.QtWebEngine*` 从 import 系统摘掉后命令不抛异常、不导入窗口模块，
  真的拉起 `msedge.exe --app=https://chat.deepseek.com`（pid 36172，测试后关闭）。
- 性能（三次样本）：命令 1360–1985 ms、DeepSeek 首屏 4891 ms、Kimi 2188–2328 ms；进程树 RSS
  72.6 → 409.9 MB（主 350.0 + QtWebEngineProcess 59.8），关窗后 390.5 MB **不释放**。
- 门禁：`ruff check …` 全过；`pytest tests/test_petcore_ai_browser_mod.py
  tests/test_petcore_example_mods.py tests/test_petcore_extension_build.py
  tests/test_petcore_extension_candidates.py -q` → 35 passed。
  相关套件 `pytest tests/test_petcore_*.py tests/test_architecture.py -q` → 2207 passed in 262.51s
  （首轮红 1 条：新 example 包缺 `packaging/petcore.iss` 安装入口，补 `mod_aibrowser` 后全绿）。

**暴露的文档问题（已写进 PR 报告 §六）**
1. 「自定义 Qt 窗口做不到」与官方样板 `fun.divination/host/panel.py` 矛盾——窗口事实上能做，
   缺的是端口级治理；
2. 文档没写「宿主打包决定扩展能力」：安装包无 QtWebEngine，同一份 mod 行为不同；
3. `settings_page` 是唯一 Qt 面的说法与 `panel.py` 不符；
4. `capabilities`（`process.spawn`/`network.request`）无运行期强制，易被误读为授权；
5. CLI `mods install` 直接接受 `.zip`（文档只写了目录与 GUI）。

**提交范围**
- 本条只提交 `docs/` 文档；扩展包、测试、`packaging/petcore.iss` 与 `examples/README` 的改动
  是本地验证产物，未随本次提交推送。

**未覆盖 / 风险**
- 没做真实登录（无账号），登录 SSO 跳转域未全量验证，靠设置页「额外白名单」补。
- Edge 应用窗口模式无法限制窗口内跳转；内嵌 Chromium 常驻 ≈330 MB 且关窗不释放。
- 仅 Windows 11 本机验证；非 Windows 的 `webbrowser` 分支未测。

## L111 — 2026-10-28 — 联网检索不再污染进程路由 + 断流保留半条回答

**主题**：用户报「明明判断了不需要联网，AI 对话也会失败」（红色错误卡：联网检索过程 /
请求失败：网络不可达 / 本次回复未保存 / 顶部「出错：网络不可达」）。

**根因（静态核实，三条叠加）**
1. `petcore/net/http.py` 的 `urlopen()` 把「代理失败 → 直连成功」固化成**进程级**
   `_force_direct`；`petcore/net/websearch.py` 的 `_open()` 正走这条路径。于是检索轮里
   baidu/duckduckgo 直连成功一次，进程就改成「只直连」，紧随其后的正式回答请求不再尝试代理，
   在必须走代理的网络里抛 `NetworkError(network)`。这违反 `petcore/AGENTS.md`
   「显式路由请求不得改写进程级『固定直连』结论」。
2. 读流中断时 `stream_chat` 直接抛错，已累积的正文随异常丢失；mod 的失败分支手里握着
   `partial` 却一律 `chat.error(...)`，界面把流式气泡覆盖成「请求失败」并标注「本次回复未保存」。
3. 附带：判定轮（planner）用满额 `timeout`（默认 60s），离线时要拖到 60s 才降级。

**实现**
- `petcore/net/http.py`（+4/−1）：`urlopen(..., pollute: bool = True)`；只有
  `opener is None and pollute and not use_proxy and not _force_direct` 才写 `_force_direct`。
- `petcore/net/websearch.py`（+2/−0）：搜索/读页传 `pollute=False`（一处覆盖全模块）。
- `petcore/api/chat.py`（+24/−2）：planner 改用 `net_timeout`（≤20s）；读流已有增量时不抛错，
  关掉响应后返回 `ChatResult(incomplete=True, end_reason="interrupted")` 并先发状态行；
  一个字都没收到仍抛 `NetworkError`。`ChatResult`/`stream_chat` docstring 补该取值。
- `examples/petcore-mods/ai.chat/host/runtime.py`（+14/−0）：`partial` 非空时
  `done(半条 + "（{detail}：这次回答没有正常结束，已保留前面的内容。）")`；空正文仍 `error`。

**验证**
- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_api_chat.py
  tests/test_petcore_api_chat_stream.py tests/test_petcore_websearch.py
  tests/test_petcore_ai_mod.py -q` → 84 passed（改前 4 failed，含 `assert True is False`
  的路由污染复现与 `assert not [('error','network','网络不可达')]`）。
- `ruff check petcore/ examples/petcore-mods/ai.chat tests/` → All checks passed。

**未覆盖 / 风险**
- 本机没有「必须走代理才能连 API」的网络，无法端到端复现原故障；证据到单元层（假 opener 的
  `use_proxy` 序列 `[True, False]` + `force_direct() is False`）。需用户在出问题的机器上复跑，
  并确认日志里不再出现「网络请求改走直连：系统代理不可用」紧跟检索轮。
- 断流保留半条后，会话里会多一条带括注的不完整回答——这是有意的（AUD-15 口径），不是新 bug。

## L112 — 2026-10-28 — 图片彩蛋支持 GIF 动图（气泡 + 弹窗，按 DPR 解码）

**主题**：用户要求「让显示图片彩蛋可以支持 GIF 格式」。

**根因**：`petcore/media/images.py::load_pixmap()` 用 `QImageReader.read()`，对 GIF 只取第 0 帧；
petcore 全仓没有 `QMovie`，所以 `.gif` 能显示但永远是静态首帧。

**实现**
- `petcore/media/images.py`（+44/−0）：新增 `is_animated()`（先看 `imageCount()`：1 = 静态、
  >1 = 动图、-1 才退 `supportsAnimation()`——Qt 对**单帧 GIF** 也报 supportsAnimation）与
  `logical_size_for()`（只读图片头尺寸，不解码像素）。
- `petcore/ui/animated_image.py`（新建 199 行）：`AnimatedImage(QWidget)`。`QMovie` 帧的
  `devicePixelRatio()` 恒为 1，所以不用 `QLabel.setMovie()`；改为 `setScaledSize(逻辑 × dpr)`、
  `paintEvent` 里 `setDevicePixelRatio(dpr)` + `drawPixmap(0, 0, pm)`，与静态图的
  「按物理像素解码」口径一致。`show/hide` 起停播，`set_path` 同路径复用，`close` 停播 +
  断 `frameChanged` + `deleteLater`。
- `petcore/ui/easter_egg.py`（+33/−6）：`EasterEggPopup` 按 `is_animated` 分叉；静态路径原样
  （`load_scaled_pixmap` + `setPixmap`），动图用 `AnimatedImage`，窗口尺寸公式形状不变；
  新增 `closeEvent` 停播（`WA_DeleteOnClose` 只删 widget）。
- `petcore/ui/bubble.py`（+69/−6）：`show_image()` 路径入参且为动图时，动图作为 `image_label`
  （白色圆角底板）的子控件贴在 8px 内边距里；`show_text()` 与 `hideEvent` 停播。

**验证**
- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_images.py
  tests/test_petcore_easter_egg.py tests/test_petcore_bubble.py tests/test_petcore_self_talk.py
  tests/test_click_talk_dialog.py tests/test_petcore_animated_image.py -q` → 79 passed（新增 18 例；
  既有 PNG 用例一条未改）。
- 实机探针（offscreen，480×288 五帧 GIF，`PYTHONPATH=. .venv/Scripts/python
  .scratch/probe_docs_perf.py`）：`is_animated` 中位 0.045 ms（n=50）、`AnimatedImage` 构造
  1.076 ms（n=20）、重绘 0.012 ms / p95 0.021 ms（n=200）；静态 `show_image` 1.262 ms 对
  动图 1.282 ms（n=20），差异在噪声内。
- 真实对象抓帧（`.scratch/probe_docs_live.py`）：弹窗 504×368、`is_running == True`、抓帧中心
  像素 `#28c83c`；`close()` 后停播；气泡 `show_image(gif)` 在播、`show_text()` 后停播。
- `ruff check petcore/ tests/` → All checks passed。

**未覆盖 / 风险**
- 没有在 150%/200% DPI 真机上目视确认清晰度（offscreen 的 DPR 恒为 1，只断言
  `movie.scaledSize() == 逻辑 × dpr` 与 DPR 写回）。
- 只测到 480×288 五帧 GIF；10 MB 级 / 几百帧的 GIF 未测（`imageCount()` 扫描成本未知）。
- 若某格式声称多帧却让 `QMovie` 打不开，当前没有「退回静态首帧」兜底（未构造出该场景）。

## L113 — 2026-10-28 — API 页出厂预填 DeepSeek（只填 Key）+ 开放平台跳转按钮

**主题**：用户要求「供应商和模型的初始值先设成 deepseek 官网的内容，减少小白填写步骤，
只需填 api；下面放 deepseek api 官网 + 跳转默认浏览器的按钮」。

**现状**：`ApiService` 无预设，`ApiStore` 无种子，`ApiSettingsPage._start_draft()` 起的是
`name=""/base_url=""` 的空草稿——名称、地址、模型全要手填。

**实现**
- `petcore/ui/external_links.py`（新建 12 行）：`REPO_URL` / `QUARK_URL` / `DEEPSEEK_API_URL`
  （`https://platform.deepseek.com/api_keys`）/ `CHARACTER_PACKS_URL`；`page_about.py` 改为复用
  （+1/−2，去掉重复字面量）。
- `petcore/ui/settings/page_api.py`（+54/−9）：出厂默认常量（`DeepSeek` /
  `https://api.deepseek.com` / `/v1/chat/completions` / `deepseek-v4-flash` /
  `deepseek-v4-flash-vision-exp` / 余额协议 `deepseek`，与主分支 `pet/chat/models.py:60`、
  `pet/vision.py:70` 同值）；`_start_draft()` 用它们构造草稿并改状态文案；新增「API 申请」行
  （`value_field(DEEPSEEK_API_URL)` + 「打开 DeepSeek 开放平台」按钮 → `QDesktopServices.openUrl`）；
  模型行 hint 写清「如账号不支持可改成 deepseek-chat」；`keywords()` 补别名。
- 不改 `spec.py` / `store.py`：预填只发生在设置页草稿，`_populate()` 走同一批值，所以
  `_baseline` 一致、`dirty()` 在未改动时仍为 False。

**验证**
- `pytest tests/test_petcore_api.py tests/test_petcore_settings.py -q` → 82 passed
  （新增 3 例：预填值与 `dirty() is False`；只填 Key 能保存且 `api.json` 不含 Key、钥匙串有值；
  开放平台按钮 URL）。720×500 下「保存服务」可达的既有用例仍绿。
- `ruff check petcore/ tests/` → All checks passed。

**未覆盖 / 风险**
- 本机无真实 Key，`deepseek-v4-flash` / `deepseek-v4-flash-vision-exp` 与余额接口均未实测。
- 外链按钮只验证到 `QDesktopServices.openUrl` 入参，未真开浏览器。

## L114 — 2026-10-28 — 常规页「数据」新增两个素材包外链模块

**主题**：用户要求「『角色资源包』下方添加两个模块（完整角色素材包 / 高清完整角色素材包），
每个模块两个横排按钮，一个跳 GitHub 素材包页，一个跳夸克网盘（用现在的地址）」。

**实现**
- `petcore/ui/settings/pages_core.py`（+36/−0）：`data_card` 在 `角色资源包` 之后追加两行；
  新增 `GeneralPage._pack_links_row(pairs)`（`QWidget` + `QHBoxLayout`，margins 0、spacing 8，
  每项 `make_button` + `QDesktopServices.openUrl`）；URL 取 `external_links`；`keywords()` 补
  `素材包/下载/高清/网盘/github`。没有新增配置键、没有 `setFixedWidth`、没有动 `coverage.py`。
- `tests/test_petcore_settings_assets_links.py`（新建 160 行）：两行都在「数据」卡片且排在
  角色资源包之后、每行恰 2 个按钮、pack 行 `sizeHint ≤ 280`、`page_search_texts` 命中、
  点击 URL 依次为 `CHARACTER_PACKS_URL/QUARK_URL`、`dirty()` 仍 False。

**验证**
- `pytest tests/test_petcore_settings_assets_links.py tests/test_petcore_pages_smoke.py
  tests/test_petcore_settings.py tests/test_petcore_settings_coverage.py
  tests/test_petcore_extensions_geometry.py -q` → 62 passed（新增 5 例改前全红）。
- 搜索唯一性实测：`外观 → ['外观与交互']`、`DIAGNOSTICS → ['关于与诊断']`、
  `生成子宠 → ['多宠']` 仍各 1 页；`素材包/高清/完整角色 → ['常规']`。
- `ruff check petcore/ tests/` → All checks passed。
- 四项合并后的全量门禁：`QT_QPA_PLATFORM=offscreen pytest -q` →
  10734 passed, 18 skipped, 19 warnings in 1592.84s（本机单进程）。

## L115 — 2026-10-28 — 气泡/桌宠/右键菜单的窗口层级修复

**主题**：用户报两个层级 bug：①「窗口置顶关着，打开别的应用时鱼还是会突然跳出来」；
②「右键菜单开着时桌宠冒泡，桌宠与气泡会刷新盖过菜单」。前提是**气泡与桌宠同图层要保留**
（owned window 不许回退成独立顶层窗口）。

**根因（真机 `GW_HWNDPREV` / `WS_EX_TOPMOST` 实测）**
1. 裸 `show()` 就会把整条 owner 链抬到普通层最上面——`SpeechBubble` 的 `show(); raise_()`
   三处（`_apply_window_flags` / `show_text` / `show_image`）在 `always_on_top` 为假时也照抬。
2. `petcore/ui/menu.py` 的 `prepare_menu` 只在 `topmost=True` 时才抬菜单；**置顶层才是破口**
   （默认配置下桌宠/气泡带 `WindowStaysOnTopHint`，气泡再抬一次就压住菜单）。
3. 桌宠自己的 `set_visible(True)` 无条件 `raise_()`。

**实现**
- `petcore/ui/bubble.py`（+160/−5，文件 numstat 229/11 含上一批 GIF 改动）：新增 Win32 z 序
  原语 `_user32/_window_above/_place_after/_is_above`（`SetWindowPos(insertAfter,
  NOACTIVATE|NOOWNERZORDER)`；实测 `QWidget.stackUnder()` 对顶层窗口是空操作），以及统一出口
  `_present()`：菜单会话 → 沉到菜单下方；宿主置顶/直播 → 照旧 `raise_()`；非置顶 → 记住宿主的
  上邻居，`show()` 之后把宿主塞回原位、气泡贴宿主下方。`_window_flags()`、`SpeechBubble(self)`
  的 parent、`WA_ShowWithoutActivating` 一行未改。
- `petcore/ui/menu.py`（+65/−7）：`menu_open()` / `active_menu()` / `menu_session()`
  （可重入计数，异常也恢复），`show_context_menu()` 用会话包住整段 `exec`；`prepare_menu`
  的 `topmost` 规则不变（没把菜单永久置顶）。docstring 纠正「菜单需要 hint 才置顶」的错误
  认知（实测 Windows 上 Qt 弹出菜单本来就带 `WS_EX_TOPMOST`）。
- `petcore/ui/pet_window.py`（+7/−4）：`set_visible(True)` 的 `raise_()` 加 `menu_open()` 闸；
  删掉「`raise_()` 不会越过别的应用或右键菜单」这句已经不成立的注释。
- 测试：新增 `tests/test_petcore_window_layers.py`（374 行 / 11 例），真机用例在 offscreen 下 skip。

**验证**
- `.scratch/probe_layers.py` 真机（Windows，单屏，非 offscreen）修复前：冒泡后
  `z(other)=57 z(pet)=55 z(bubble)=54`（桌宠/气泡压在别的窗口上）、置顶层
  `z(menu)=12 z(pet)=11 z(bubble)=10`（气泡压菜单）→ 4 项 FAIL；修复后
  `z(other)=55 z(pet)=56 z(bubble)=57`、`z(menu)=10 z(pet)=11 z(bubble)=12`、
  `foreground 0x1A0AD0 -> 0x1A0AD0`（没抢前台）→ 全 PASS。
- `pytest tests/test_petcore_bubble.py tests/test_petcore_menu*.py
  tests/test_petcore_window_layers.py tests/test_petcore_settings.py -q` → 142 passed, 1 skipped。
- `ruff check petcore/ tests/` → All checks passed。

**未覆盖 / 风险**
- 单屏 + 单 DPI 实测；跨屏、DWM/独占全屏、150% DPI 下的 z 序未测。
- 非 Windows 走「不 raise」分支，未在 macOS/Linux 真机验证。
- **托盘右键菜单**由 Shell 原生弹出（`QSystemTrayIcon.setContextMenu`），不经
  `show_context_menu`，不在会话保护内；气泡理论上仍可能盖住托盘菜单（已知边界，未改
  `ui/tray.py`）。

## L116 — 2026-10-28 — 全屏自动隐藏（搬主分支能力）

**主题**：用户要求「常规设置里补上主分支的全屏自动隐藏」。

**实现**
- 新建 `petcore/platform/fullscreen.py`（329 行，零 Qt）：搬 `pet/platform_win.py` 的
  `_fullscreen_geometry_hit` / `_fs_user_busy_state` / `_fg_fullscreen_probe` 口径，前台信息
  复用 `platform/foreground.py`。纯几何 `fullscreen_geometry_hit()`（2px 容差）、
  `monitor_rect_for()`（按相交面积选窗口自己那块屏，跨屏不误判）、`user_busy_state()`
  （QUNS 只认 3/4）、`probe_fullscreen() -> (hit, reason)`：永不抛异常，非 Windows 报
  「不支持」，排除本进程/桌宠自身/Progman/WorkerW/任务栏/CoreWindow/截图工具/`WS_EX_TOOLWINDOW`，
  原因摘要只含类名/进程名/样式位/矩形数字，**不含标题正文**。
- 新建 `petcore/ui/fullscreen_hide.py`（222 行）：`FullscreenHideController`，进程内唯一、
  1Hz `QTimer`；状态机 `_known/_auto_hidden/_overridden`：命中只隐藏当时**可见**的宠并记账，
  离开只恢复仍在隐藏的已记录宠；全屏期间用户手动显示/隐藏以用户为准；重复命中幂等；
  配置关/平台不支持时**不建定时器**（探测 0 次），关闭那一刻立即恢复。
- `petcore/config.py`（+8）：`auto_hide_fullscreen=True`（`DEFAULTS` + `_normalize` +
  `GLOBAL_CONFIG_KEYS`），`SCHEMA_VERSION` 未动。
- `petcore/ui/settings/pages_core.py`：「常规 → 桌宠」加「全屏时自动隐藏」行（提示
  「全屏游戏或视频期间自动隐藏桌宠。」），勾选实时生效，dirty/confirm/discard 语义与其它行
  一致；非 Windows 置灰并说明。
- `petcore/ui/app.py`（+46）：`start_fullscreen_hide()` / `apply_fullscreen_hide()` /
  `set_auto_hide_fullscreen()` / `stop_fullscreen_hide()`，`run()` 启动、`finish()/quit_app()`
  停表。
- 测试：新增 `tests/test_petcore_fullscreen_hide.py`（492 行 / 22 例）。

**验证**
- 真机探测（`.scratch/probe_fullscreen.py`，Windows，独立进程开真全屏窗）：
  `baseline hit=False`（Kimi Code 1920×1128、任务栏在内 → 不误判，`busy=5` 也不命中）→
  `fullscreen detected=True after=0.20s` → `pets before: [True, True]` →
  `after enable: visible=[False, False]`（两只真 QWidget 桌宠被隐藏）→ 再探 3 拍仍隐藏 →
  关掉全屏窗后 `after leave: visible=[True, True]`；本进程自己的整屏窗口按 pid 自排除；
  `timer_active_after_disable=False`。
- `pytest tests/test_petcore_fullscreen_hide.py tests/test_petcore_settings.py
  tests/test_petcore_pages_smoke.py tests/test_petcore_architecture.py -q` → 72 passed。
- 变异验证：把「离开只恢复自动隐藏的」改成「全恢复」→ 3 红；去掉 `supported` 闸门 → 1 红；
  去掉「用户刚显示的让位」首轮全绿（无覆盖）→ 补用例后再变异 1 红。

**未覆盖 / 风险**
- 独占全屏 D3D 游戏、钉住/永在最前的 UWP 与 cloaked 窗口、真双屏、macOS/Linux 真机未实测；
  `SHQueryUserNotificationState` 的「命中」路径只走单测（基线只出现 busy=5）。
- 灵动岛不隐藏：与主分支一致（主分支全屏只按 `quiet_also_on_fullscreen` 抑制通知），
  petcore 暂无该开关，属后续项。

## L117 — 2026-10-28 — 音乐 mod 三修：唱歌续播 / 歌词不被自语打断 / 单曲循环继续出词

**主题**：用户报 `media.music`（只在网易云上测过）三个问题：①唱歌动作被打断后不再唱、
只剩正常轮询；②歌词播放期间被自语气泡打断；③单曲循环第二遍不出歌词。

**根因**
1. `PetWindow._play_spec()` 是循环的唯一清除点，探头/击飞/拖拽/换动作都会清 `_loop_active`；
   旧 runtime 只要租约还在（`current <= self._leases`）就直接 return，于是「租约在、循环没了」
   永远不再请求动画。
2. 歌词与自言自语共用同一个 `SpeechBubble`，presentation 端口没有「谁在占用」的概念。
3. 曲目身份 `Playback.key` 不变，网易云不上报 position（恒 `None`），本地时钟只增不减 →
   `_lyric_index` 停在末句，第二遍不再出词。

**实现**
- `examples/petcore-mods/media.music/host/runtime.py`（+265/−18）：`_reap_lost_loops()` 每拍用
  `animation_state()` 复核（`loop=True`/`locked=True`/`None` 什么都不做；`loop=False` 只丢租约、
  **不发** `release_loop()`），补播走 2^n 退避（`_rearm_pending` 保证永不放弃，切歌清零）；
  `_sync_scene()` 在「在放歌 + 有歌词或唱起来过」时 `begin_scene("media.music")` 并每拍
  `refresh_scene`，停止/暂停/纯音乐/关歌词时 `end_scene`；`_is_rewind`（回退 ≥5s、新位置
  ≤15s、上一拍已过 0.75 曲长）/`_advance_round`（不上报进度按估算曲长回绕）/`_restart_after_pause`
  三路判「新一圈」，只重置行号与节流、**不重新取词**（60s 冷却与每曲 3 次不受影响）。
- `petcore/contracts/host.py`（+39）：`PresentationPort` 增量面 `say/say_sequence(owner=)`、
  `begin_scene/end_scene/refresh_scene/animation_state` + `AnimationState`；核心只认 owner 字符串。
- 新建 `petcore/ui/presentation_gate.py`（149 行）：进程级可重入闸门（RLock、同 owner 重入计数、
  **45s 无续期自动释放**），`allows(owner)` 判定。
- `petcore/ui/app.py`（+55/−3）：`_PresentationAdapter` 在 `say/say_sequence` 里查闸门（非持有者
  且非 `force` → 返回 False，不弹不报错），新增四个端口方法；`animation_state` 读
  `window._loop_active` / `state.current.name` / 探头·击飞·拖拽·抛掷等锁定位。
- 主代理收口：`fun.self-talk/host/factory.py`（+3/−1）把「气泡被拒仍朗读」改成
  `if shown:`；`petcore/ui/reminders.py`（+3/−1）定时提醒改 `force=True`（用户设的提醒要压过歌词，
  拿不到气泡才退系统通知）；`PresentationPort.show_image`（`contracts/host.py`）也加
  `force/owner` 并在适配器（`ui/app.py`）过同一道闸门——否则自言自语 30% 概率的**配图**照样会
  盖掉歌词；`fun.click-talk/host/factory.py`（+1）点击台词的配图传 `force=True`（用户动作）。
- 测试：`tests/test_petcore_music_mod.py` +367/−3（8 例）、新增
  `tests/test_petcore_presentation_gate.py`（358 行 / 13 例，含 mod×真实适配器×真实闸门的端到端）。

**验证**
- mod 侧红→绿：8 failed, 39 passed → 48 passed（`SCENE_OWNER` 不存在、循环不补、第二遍不出词）。
- `pytest tests/test_petcore_music_mod.py tests/test_petcore_music_lyric_quality.py
  tests/test_petcore_presentation_gate.py tests/test_petcore_self_talk.py
  tests/test_click_talk_dialog.py tests/test_petcore_architecture.py -q` → 104 passed；
  补上 `show_image` 闸门用例后同批（gate/click-talk/self-talk/music）→ 82 passed。
- `scripts/music_probe.py --seconds 2` 本机真跑通（SMTC 无会话、枚举 9 个会话、220ms）。
- `ruff check petcore/ examples/petcore-mods/media.music tests/` → All checks passed。

**未覆盖 / 风险**
- **本机没有真实播放器在放**：网易云/酷狗的真实 SMTC 行为、真实动画被打断、真有歌时的第二遍
  循环都未实机验证；不上报进度路径的每一圈有「尾奏长度」级的漂移（估算曲长 = 末句 + 6s），
  连续多圈会比声音略早，尾奏里手动暂停再播也会被当成新一圈。
- 歌词期间被拒的自语气泡现在**连朗读一起跳过**（主代理收口）；提醒仍显示但形态可能变成
  系统通知之外的路径（已改 force，实际以气泡为准）。
- 灵动岛上不显示歌词，不受影响。

## L118 — 2026-10-28 — 角色重命名（别名）

**主题**：用户要求「主分支可以修改动画角色的名称，本分支也加上」。

**实现**
- `petcore/config.py`（+75）：`ALIAS_MAX_CHARS=24`；`DEFAULTS["character_aliases"]={}`；
  `GLOBAL_CONFIG_KEYS` 加键（用户级偏好，所有宠共用一份，`config-pet-N.json` 不出现）；
  `_normalize` 里逐项清洗（非 dict → 空表、值 strip 后截断 24、空白/含控制字符的项丢弃）；
  `Config.character_alias()/set_character_alias()`（空名删键、不抛异常）+ `ScopedConfig` 转发。
- `petcore/ui/app.py`（+72）：`_display_spec()` 统一「别名 or 目录名」（`CharacterSpec` 是
  frozen，用 `dataclasses.replace`），`characters()/character_for()/available_characters()`
  全部经它，目录层 `_characters` 不被写回；新增 `character_alias/set_character_alias/
  character_default_name/character_display_name/refresh_character_names`。
- `petcore/ui/pet_window.py`（+47）：`rename_character()`（输入 → 写主配置并立即落盘 → 刷新
  设置页下拉 → 气泡「角色名：…」）。
- `petcore/ui/menu_actions.py`（+5）：「切换角色」子菜单末尾 `addSeparator()` +
  「重命名当前角色…」。**没新增菜单项 id**，`coverage.py` / 菜单模板 JSON /
  `migrate_pNN_menu` 全未动，因此不需要布局迁移。
- 新建 `petcore/ui/rename_dialog.py`（75 行）：两入口共用的 `prompt_alias()` 与提示/气泡文案。
- `petcore/ui/settings/pages_core.py`（+95）：角色行改成 `QComboBox + 重命名…`；
  `dirty()/confirm_save()/discard_changes()` 都覆盖别名（取消/Esc 恢复打开时的名字）；
  `keywords()` 补「重命名/改名/别名」。
- 测试：新增 `tests/test_petcore_character_alias.py`（438 行 / 25 例）。

**验证**
- 红证据（`.scratch/alias_red.py`，逐个 `delattr` 掉本次新增接口后跑同一份测试）：
  13 failed, 2 passed, 10 errors；实现后 25 passed。
- `pytest tests/test_petcore_character_alias.py tests/test_petcore_settings.py
  tests/test_petcore_settings_coverage.py tests/test_petcore_pages_smoke.py
  tests/test_petcore_architecture.py -q` → 79 passed。
- `ruff check petcore/ tests/` → All checks passed。
- 本批四项合并后的全量门禁：`QT_QPA_PLATFORM=offscreen pytest -q` →
  10819 passed, 19 skipped, 18 warnings in 1224.93s（本机单进程，最终代码）。

**未覆盖 / 风险**
- 没在真桌面鼠标点菜单/设置按钮（`QInputDialog.getText` 被 monkeypatch）；真窗口模态输入框
  观感与菜单开着时的气泡落位未目视确认。
- 灵动岛胶囊上的角色名只在建岛时取一次，重命名后要等重建/重启才换（与切角色同一条既有边界，
  本次未修）。

## L119 — 2026-10-28 — 清单收 `summary` / `summary_zh`；首次出未签名安装包

**主题**：用户要求「编一个 setup，不签名生成试试」。`-Installer` 构建在冒烟门
（`--check --strict`）被顶红，诊断是 `dsh.channel: unknown field: summary_zh`。

**根因**：`petcore/mods/manifest.py` 的 `KNOWN_FIELDS` 没有 `summary` / `summary_zh`，而市场
索引（`petcore/market/model.py:63`）用的就是 `summary_zh`；第三方扩展在 `mod.json` 里写简介
就会被记成 unknown field 警告。警告进 `diagnostics`，而构建脚本要求「零诊断」才放行。

**实现**
- `petcore/mods/manifest.py`（+3/−0）：`KNOWN_FIELDS` 补 `summary` 与 `summary_zh`（只用于
  展示，缺省不影响加载，不新增必填项、不改 `SCHEMA_VERSION`）。
- 验证：`load_manifest(<数据目录>/mods/dsh.channel)` → 无诊断；
  `python -m petcore --check --strict` → `diagnostics: []`、`strict.problems: []`、
  `characters: 1`、`menu_template: json`。

**未签名安装包（实测记录，产物不入库）**
- 命令：`pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -Clean -Installer
  -OutputRoot dist-unsigned-2026-10-28`（不传 `-SignThumbprint`）。
- 产物：`dist-unsigned-2026-10-28\dsh-pet-core-setup.exe`，275 MB，
  sha256 `ad2074ac287844845425fe4037df3292e1da73da750b0b0e83795cf1bcd68c01`，
  `Get-AuthenticodeSignature` → `NotSigned`。
- 本机 SAC `VerifiedAndReputablePolicyState=0`（未强制），未签名产物可以启动：
  setup 起来后弹出「选择安装语言」向导（实测窗口标题），打包后的
  `dsh-pet-core\dsh-pet-core.exe --check --strict` 退出码 **0**、`diagnostics: []`。
- 安装器是 `PrivilegesRequired=lowest`（按用户安装、不弹 UAC）；本次只验证「能启动」，
  没有点完向导，因此**没有真正安装到本机**（重复启动留下的 3 个 `dsh-pet-core-setup.tmp`
  子进程已 `Stop-Process` 清掉）。

**未覆盖 / 风险**
- 未签名产物在 `SAC=1`（强制模式）或 SmartScreen 的机器上仍会被拦（`AGENTS.md` 的构建纪律
  要求正式分发签名，本次是用户明确要求的未签名试跑）。
- 没有走完安装流程，所以「安装后首次启动、快捷方式、卸载器」未验证。

## L120 — 2026-10-28 — 联网失败不再谎报「网络不可达」；路由污染面清零

**主题**：用户报「刚打开桌宠时『看看屏幕』和『AI 对话』都报网络不可达，打开设置点一次
『测试连接』再关掉就正常了」。

**根因（两条，第一条确定，第二条排除）**
1. **mod 的「说谎式兜底」**：`ai.chat` 的四条失败路径都写着
   `reason = str(getattr(exc, "reason", "") or "network")`（看看屏幕那处更糟：`or exc` 直接把异常
   对象当 reason），于是 `KeyError("unknown api service")`、`ValueError`、`json`/`ssl` 这类
   **根本不是链路问题**的异常全被显示成「网络不可达」，而且失败路径**一条日志都没有**。
2. **不是路由污染**：真机探针（`.scratch/probe_ai_startup.py`、`.scratch/probe_startup_urlopen.py`）
   在真实数据目录、无 warm 的情况下首次调用即成功（`force_direct` 全程 False）；30 秒真实启动
   （11 个扩展全加载）期间 `urlopen` 调用数 **0**，启动窗口内没有任何请求会碰
   `petcore/net/http.py` 的 `_force_direct` 闩；`ssl.create_default_context()` 在 worker 线程正常
   （0–47 ms）；首启 `credentials.get("core.api","api1")` 有值；`metadata()` 只在服务 ID 不存在时抛
   `KeyError`（`.reason=None`）——那正是过去被兜底成「网络不可达」的真实路径。

**实现**
- `petcore/net/errors.py`（+9/−1）：新增稳定分类 `INTERNAL="internal"` +
  `REASON_TEXT` 文案「内部错误（不是网络问题，详情见日志）」。既有六类一字未改。
- `examples/petcore-mods/ai.chat/host/runtime.py`（约 +119/−41）：统一 `self._failure_reason(exc, service_id)`
  ——有 `.reason` 用它，没有就 `internal`，并**只记一条** `ai call failed: type=… reason=… service=… cause=…`
  （只打异常类型名，不打 Key/URL/响应体/异常文本）；`AiChatFailure(reason, detail)` 包住截图问答与
  动作回退；新增 `_require_service()`：发请求前发现没有服务就直接 `internal` + 「还没有可用的 API
  服务」，**一次请求都不发**。
- 主代理顺手清零同类污染面：`petcore/net/market.py`（两处）与 `petcore/update/service.py` 的
  `urlopen` 加 `pollute=False`（市场索引/下载、更新检查是第三方 CDN 的一次性取数，不该决定整个
  进程是否只走直连），并新增源码守卫
  `tests/test_petcore_http_safety.py::test_only_api_hosts_may_pin_the_process_route`：除
  `api/chat.py`/`api/probe.py`/`account/service.py` 三个 API 主机外，任何 `urlopen` 调用点必须传
  `pollute=False`，否则红。
- 测试：新增 `tests/test_petcore_ai_startup.py`（451 行 / 15 例）。

**验证**
- 红→绿：把 `runtime.py` 单独 stash 后 9 例失败（断言都是 `assert 'network' == 'internal'` /
  「日志为空」），恢复后 15 passed。
- `pytest tests/test_petcore_ai_mod.py tests/test_petcore_api_chat.py
  tests/test_petcore_api_chat_stream.py tests/test_petcore_ai_startup.py -q` → 87 passed。
- 相关族 `net/screen_ask/screen_capture_ask_dialog/example_mods/api` → 157 passed；
  `architecture/docs` → 13 passed；市场与更新的 6 个测试文件 → 83 passed。
- 真机探针：`chat_first ok=True 844ms end_reason=done`、`probe ok HTTP 200 219ms`、
  `chat_after_probe ok=True 1328ms`，三次 `urlopen` 的 `force_direct_after` 都是 False。

**未覆盖 / 风险**
- **用户机器上的复现没做到**（本机无系统代理，首启就成功）。现在的保证是：失败时日志会多一行
  `ai call failed: type=… reason=… service=… cause=…`，`cause=URLError/ConnectionRefusedError` 表示
  「代理/加速器还没就绪」，`cause=-` 且 `reason=internal` 表示服务或 Key 缺失。
- 若确认是「加速器比桌宠晚起来」，正确的修法是给启动窗口一次有界重试或延后首请求——本次**没有**
  给 chat 加通用重试（那会掩盖真实故障）。

## L121 — 2026-10-28 — 音乐暂停：立即停唱 + 暂停期间不取词不报错

**主题**：用户报「歌曲暂停后会出现『歌词获取失败』的报错，并且会持续播放唱歌动画一小段时间」。

**根因**
1. `_silence_limit()` 对除 `absent` 以外的状态一律返回 `music_sing_grace_seconds`（默认 5 秒），
   于是「明确暂停」也要等满 5 秒才 `_release()`；宽限本来是给**不确定的静音**（切歌抖动、
   播放器被关掉）用的。
2. 暂停分支走 `_adopt_track(..., playing=False)`；暂停期间识别结果若换了身份（SMTC 会话掉线 →
   窗口标题源兜底，`duration/album` 丢失、`key` 变化）就进 `_begin_track()`，把
   `_lines/_lyric_index/_fetch_key/_fetch_attempts/_lyric_reported` 全清掉，恢复播放后重新联网取词，
   失败时 `_apply_lyrics` 冒泡「歌词获取失败」，还白吃一次「每曲 ≤3 次」的配额。

**实现**（`examples/petcore-mods/media.music/host/runtime.py`，约 +67/−16）
- `_silence_limit()`：`paused → 0.0`（下一拍就 `_release()`）；`absent` 逻辑一字未改。
- 新增 `_track_aliases`：暂停期间见过的「同名降级身份」记为当前曲目的别名，恢复后仍认作同一首；
  `_adopt_track` 的暂停分支不再 `_begin_track`、不动歌词与取词状态；`_same_song()` 按歌名比较。
- `_apply_lyrics` 失败：不在播时静默并**退回配额**（不设 60s 冷却、不置 `_lyric_reported`）；
  在播时原规则不变。
- 主代理同步设置页文案：`music_sing_grace_seconds` 的 hint 改成「没声音（切歌抖动、播放器被关掉）
  超过这个时间才停止唱歌动画；暂停会立即停唱，歌与歌之间的空隙不会打断。」
- 测试：`tests/test_petcore_music_mod.py` +196/−4（1 例改写 + 5 例新增）。

**验证**
- 红→绿：改前 5 例失败（`released == 0`、暂停后仍冒「歌词获取失败」、「降级身份」被当成换歌），
  恢复后 8 passed。
- `pytest tests/test_petcore_music_mod.py tests/test_petcore_music_lyric_quality.py
  tests/test_petcore_music_runtime_state.py tests/test_petcore_music_sources.py -q` → 108 passed；
  相关族（含 `test_music_sing_grace.py`/诊断/标题/示例 mod/展示会话）→ 187 passed。
- 真机：`scripts/music_probe.py --seconds 4` 在本机（网易云**正处于暂停**）判定
  `暂停 · 系统媒体会话 · cloudmusic.exe ·《开不了口》—周杰伦`；另用真实
  `sampling.collect` + `recognizer.decide` 喂进运行时，13 项断言改前 6/13、改后 **13/13**。
- 性能（20 万次 × 5 轮取中位）：`pause_tick_ns` 525.9 → 205.2、`silence_limit_ns` 368.2 → 47.7；
  每拍本地开销仍是亚微秒级（真实采样 8–177 ms/拍），无新增系统调用/网络/磁盘/线程。

**未覆盖 / 风险**
- 没有真实「播放中」的采样（本机播放器是暂停状态），「播放 → 暂停」边沿用合成判定 + 真实曲目身份
  模拟；播放中身份降级（非暂停）仍按换歌处理，是刻意保留的边界。

**未覆盖 / 风险**
- 没有目视截图（offscreen 无 CJK 字体）；720×500 下 pack 行实际 224px、行宽 466px 不溢出，
  但把字号抬到 19pt 时约 591px，会走页面既有的横向滚动（不裁切，观感未确认）。
- 两个 GitHub 按钮当前指向仓库根（`CHARACTER_PACKS_URL = REPO_URL`）；换独立素材页只改一行。

## L122 — 2026-10-29 — 对话传输瞬时失败自动重试一次（零输出才算「没发生」）

**主题**：用户报 petcore 版 AI 对话偶发「请求失败：网络不可达」，下一轮又正常；「看看屏幕」
气泡里还会显示英文 `network`。

**证据**
- 文案唯一来源 `petcore/net/errors.py:36` + `NetworkError.__init__`（空消息才显示「网络不可达」）；
  `api/chat.py` 只在「打开连接失败」或「读流中断且一个正文/思维链字节都没收到」时抛它。
- 真机：`getproxies()` 为空、`http_proxy/https_proxy/all_proxy` 全空、`ProxyEnable=0`；
  对 `api.deepseek.com` 连续 3 次 curl 全部 0.2–0.4s 成功 ⇒ 是**瞬时**传输失败（TLS 重置 /
  连接被掐 / DNS 抖动），不是持续不可达。旧 `urlopen` 的「代理→直连」两次尝试在无代理时
  是同一个直连、紧挨着、无退避，等于没有重试。
- 放大因素：`net/http.py` 的 `_force_direct` 一旦置真永不复位（`reset_transport()` 只有测试调用）。
- 「屏幕 network」：`ai.chat` 的 `_REASON_TEXT` 只映射 `internal`，`_look_failed` 用
  `_REASON_TEXT.get(text, text)` 把 `network` 原样贴到气泡；`_on_ask` 还会拼成 `network：网络不可达`。

**实现**（`petcore/api/chat.py` +113/−28、`petcore/net/http.py` +18/−5、`petcore/ui/ports.py`
+14/−3、`contracts/api.py` 1/1、`ai.chat/host/runtime.py` +16/−2）
- `_Progress`（正文/思维链计数）+ `_stream_once()`：`stream_chat` 最多 2 次尝试，仅当失败分类是
  `network`/`tls`、未取消、且 `progress` 全为 0 时重发一次（`RETRY_DELAY_S=0.6`，状态行
  「网络抖动，正在重试…」）。`HTTPError`、`timeout`、`protocol` 从不重试；已吐出半条正文的
  断流仍返回 `interrupted`（不重发，避免重复）。
  > 与 L120「不给 chat 加通用重试」的关系：L120 拒绝的是「掩盖真实故障的通用重试」；
  这次只在**用户什么都没看到**的传输层抖动上重发一次并显式告知，任何服务器答复都不重试。
- `_open_response()`：`_post_json`（联网检索 planner）与正式请求共用的打开阶段重试（≤2 次），
  `HTTPError` 立刻转成稳定分类抛出。
- `net/http.py`：`_force_direct` 带 TTL（`DEFAULT_DIRECT_PIN_SECONDS=300`），过期后重新试代理；
  `force_direct()`/`reset_transport()` 同步。
- `CoreApiPort.stream_chat(timeout=None)` 改用 `api.json` 的 `metadata.timeout`（钳 5–300s），
  设置页那行不再恒 60s 骗人。
- `ai.chat` 的 `_REASON_TEXT` 补全六类中文；`AiChatFailure` 不再把同一句拼两遍。

**验证**
- 新增/改写 `tests/test_petcore_api_chat_stream.py`（+113/−27）：首连 RST、次连正常 → 返回完整
  回答且只吐一次正文；两次都失败 → `network` 且服务端只看到 2 次连接；半截分块 → `protocol`
  且**不重试**（`accepted == 1`）；已有 delta 的断流不重试。
- `tests/test_petcore_http_safety.py` +31：钉子 10s 内只走直连、过期后重新试代理。
- `tests/test_petcore_api_chat.py` +33：`api.json` 的 `timeout=59` 真的传到传输层，显式传参优先。
- `tests/test_petcore_ai_mod.py` +19：`AiChatFailure("network", "网络不可达") == "网络不可达"`。
- 性能（本机，样本见 PR 报告）：`_open_response` 无重试时固定开销 **0.47 µs/次**；同一请求
  里 `ssl.create_default_context()` 本身 14.5–26.3 ms。`decide()` 未受影响（见 L123）。

**未覆盖 / 风险**
- 没有抓到真机上「同一秒的失败前后」日志（用户那次失败不在当前日志窗口内）；重试是否必然救回
  取决于抖动时长（超过一次重试仍失败会照旧报错）。
- 重试会让同一轮最多多一次 POST（只在零输出时）；DeepSeek 是否对未返回的连接计费未核实。

## L123 — 2026-10-29 — 音乐暂停：同源窗口会话不再翻盘 + 暂停边沿立刻收气泡

**主题**：用户报「音乐暂停后，桌宠还会播放一段时间歌词」。

**根因**
- `recognizer.decide()` 在 SMTC 报暂停时仍问窗口标题源，只要该 exe 的 WASAPI 会话是 `active`
  就判「在播」并**直接返回**；而同一台播放器暂停后会话常仍挂 `active`（`audio_sessions` 自己
  写了这条事实）。窗口源的 `Track` 没有 `position`，运行时改用本地时钟累加
  （`runtime._position`），于是暂停期间每 ≥2 秒继续换一句歌词。
- 暂停只 `end_scene`，**没人收气泡**：最后一句按 2–6 秒继续挂着。

**实现**（`media.music/host/recognizer.py` +13/−1、`runtime.py` +16、`petcore/ui/app.py` +14、
`contracts/host.py` +7、`ui/pet_window.py` +6）
- 同源排除：窗口源判在播、且 `normalized_exe(window.exe) == normalized_exe(smtc.app_id)` 时
  **不接受**它翻盘（记 reason「同一台播放器…残留的 Active 会话不算在播」）；另一台播放器仍按
  原契约以窗口源为准（AGENTS 的「SMTC 暂停仍要问窗口源」本意保留）。
- 新增 `PresentationPort.hide(owner="")`：`owner` 非空时只在闸门仍归它时生效（绝不收别人的
  气泡）；`_PresentationAdapter.hide` → `PetWindow.hide_bubble()`。
- 运行时在「上一拍在播 → 这一拍 paused」的**边沿**调用 `hide(SCENE_OWNER)`。

**验证**
- `tests/test_petcore_music_sources.py` +29：同 exe 窗口 active → `paused` 且带理由；
  另一 exe 在出声 → 仍 `playing`（以窗口源为准）。
- `tests/test_petcore_music_mod.py` +6：暂停边沿 `hidden == ["media.music"]`。
- `tests/test_petcore_presentation_gate.py` +18：`hide(owner)` 只收自己持有的气泡。
- 性能（本机，5 轮取中位，每轮 2000 次）：`decide()` 暂停无窗口源 **4.27 µs**；暂停 + 同源窗口
  源 **9.05 µs**（多出的 4.8 µs 只出现在「paused 且采到窗口」的拍子上，1 Hz）。

**未覆盖 / 风险**
- 真机没有复现「暂停但会话仍 active」的那一刻（`scripts/music_probe.py` 抓到的 cloudmusic 当时
  是 `inactive`）；同源分支由判定表用例覆盖，未在真实播放器上验证。
- 没有动 `absent` 的宽限语义：切歌间隙仍保留上一句，故意不 hide。

## L124 — 2026-10-29 — 移植主分支「重置本宠设置 / 重置全局设置」到设置侧栏

**主题**：把 4.4.0 的两个重置按钮搬进 petcore，按 petcore 的存储布局重新定义作用域。

**设计**
- petcore 与主分支存储布局不同：主宠的全局设置与自己的偏好同在 `config.json`，子宠偏好在
  `config-pet-N.json`。所以两个按钮是**两组键**（`GLOBAL_CONFIG_KEYS`），不是两个文件。
- 永不重置：`active_pets`、`positions`；本宠重置另保 `character`/`rx`/`ry`/`screen_name`
  （主分支 `reset_slot_profile` 的保留口径）。未登记键（`extra`）不动。
- 不碰 `api.json` / 钥匙串 / 开机自启（petcore 后者是纯注册表状态，没有配置键）。

**实现**（新 `petcore/settings_reset.py` +110、`petcore/ui/settings/dialog.py` +100）
- `reset_keys(scope)` / `reset_values(scope)` / `apply_reset(config, scope)`：先 `snapshot()`，
  逐键写 `DEFAULTS`（深拷贝），`ScopedConfig.save()` 落盘；`OSError` → `restore()` 回滚 + `ResetError`。
- 侧栏底部两枚按钮（`resetPetButton` / `resetGlobalButton`，非主按钮 + accessibleName + tooltip）；
  确认框 `QMessageBox.Warning`，「重置」是 DestructiveRole、默认键与 Esc 都落「取消」。
- 重置落盘后 `_close_after_reset()`：停实时预览定时器、**跳过 `_commit()` 与快照回滚**、
  `done(Accepted)` —— petcore 的 X 关闭=保存、取消=回滚快照，任何一个都会把旧控件值写回去。
- 全局作用域额外 `pets.sync_shared_settings()` + `reload_menu()`；两者都 `apply_live_settings()`。

**验证**
- 新 `tests/test_petcore_settings_reset.py`（8 例）：两个作用域覆盖的键集合互斥、保留项、
  全局重置不动位置/身份/本宠偏好、本宠重置不动全局键与身份位置、落盘、主宠同一文件拆半、
  子宠只写自己的文件、写盘失败回滚内存。
- `tests/test_petcore_settings.py` +89/−2：两个按钮存在且不可达搜索索引、取消不写、确认后
  `_commit` 一次都没调、本宠重置保身份与全局字号；另有两条**几何**用例（720×500 最小窗口 ×
  13/18px 字号）：两枚按钮都在侧栏视口内且可见、导航仍有高度。
- 性能（本机，5 轮 × 每轮 3 次，取中位）：`apply_reset(config, global)` = **2.92 ms**
  （含原子写盘；作用域 129 键 / 本宠 81 键，只写取值为默认的键）。

**未覆盖 / 风险**
- 没有做真机点击录屏；`QMessageBox` 的三个按钮在 offscreen 下由注入 `_confirm_reset` 跳过，
  确认框本身只在 `--check`/手工路径里出现。
- 重置后不做「按新配置重建设置页控件」——窗口直接关闭；若以后要求留在设置页，需要补重建路径。

## L125 — 2026-10-29 — 点击台词/自言自语真的出声：播放音量取合成结果

**主题**：用户报「点击的自言自语和自言自语的语音现在还是没声音」。

**证据**
- 真机 `%APPDATA%/dsh-pet-core/config.json`：`click_talk_enabled/self_talk_enabled/voice_enabled`
  全 true、`speech_backend=edge`；日志每下点击都有 `click-talk kind=...`；`cache/tts` 里已有 43 个
  mp3/wav ⇒ 合成成功、**播放**失败且无日志。
- 断点：`CoreSpeechPort._play` 把 `job.request.volume`（`SpeechRequest.volume` 默认 `None`）交给
  `AudioAdapter.play_tracked`，后者 `float(volume)` → `TypeError` → 收敛成 `SpeechError` →
  `on_error`（feature 没传）→ 无声无日志。

**实现**（`contracts/speech.py` +7、`speech/service.py` +8/−1、`ui/speech_channel.py` +6/−2、
两个内置 feature 各 +14）
- `SpeechResult` 增 `volume: float = 1.0`（合成时实际采用的值，含 `speech_volume`）；
  三处 return 都带上它。`_play` 用 `result.volume`，不再回读请求里的 `None`。
- `fun.click-talk` / `fun.self-talk` 调 `speak()` 带 `on_error`，只记 `reason`（不记台词/URL）。

**验证**
- `tests/test_petcore_speech.py` +52：`TrackedAudio` 复刻真机 `float(volume)` 语义——请求留空时
  播放音量必须是 `1.0`（改前 TypeError → on_error）；`speech_volume=0.4` 时播放音量 0.4。
- 真机探针 `.scratch/tts_click_probe.py`（真实 `SpeechService` + `CoreSpeechPort` + `AudioAdapter`
  + 真 Qt 事件循环）：合成 3.5s 的 mp3 并**播完**（`finished: True`、`errors: []`），本机听到声音。
- 性能：音量解析 **0.26 µs/次**（每次播放一次）；无新增线程/网络/磁盘。

**未覆盖 / 风险**
- 只在真机上验证了「点击台词」这一句文本；`self_talk` 用同一条 `_play` 路径，未单独听。
- 免打扰期间 `speak()` 仍按既有语义拒绝（现在会留下一条 `reason=unavailable` 的 warning）。

## L126 — 2026-10-29 — 桌宠身份上限 16 → 99（含碰撞粗筛）

**主题**：用户要求「子桌宠生成上限调为无上限，或 99 只」。

**为什么不是「无上限」**：每个身份背后是一个真实 `PetWindow`（各自的动画播放器、配置、
碰撞结算）。身份空间没有上限就只剩内存与 CPU 兜底，失败形态是系统卡死而不是一条可读提示。
99 是「够大且仍守得住 16ms 碰撞拍」的实测上限（见下）。

**实现**
- `petcore/config.py` 新增 `MAX_PETS = 99` 作为**单一真值**；`_pets()`（`active_pets` 归一化）
  与旧 `config-pet-N.json` 迁移的 slot 校验从硬编码 `16` 改为读它。
- `petcore/ui/pet_manager.py`：删掉本地 `MAX_PETS = 16`，改从 config 导入（同一常量）；
  上限提示改 f-string；`range(1, MAX_PETS)` 覆盖 slot 1..98（0..98 共 99 只）。
- `petcore/ui/settings/page_pets.py`：「当前 N 只（最多 16 只）」改读常量。
- **碰撞粗筛**（不放宽上限就必然卡帧）：99 只 = 4851 对/拍，旧路径每对 2×`_body()`（1.5µs）
  + `collide()`（2.85µs）≈ 28.4ms，单拍就超过 16ms 预算。
  - `engine/collision.py` 新增 `rects_may_touch()`（轴对齐、1px 容差）并在 `collide()` 入口调用：
    内切三圆链只在矩形内/相切处相交 ⇒ 矩形分离必有 `None`，结果不变、省掉 9 对圆心距离。
  - `PetManager._tick_collision` / `_collide_pair`：按拍缓存身体框（`_rect_cache`，
    `_apply_body` 移动即时失效），只有可能接触的配对才构造 `CollisionBody`。

**验证**
- 新/改测试：`tests/test_petcore_multipet.py` +17/−3（上限改为注入 `MAX_PETS=4` 验边界，
  另加「`active_pets` 归一化接受 98、丢弃 99」）；`tests/test_petcore_p5.py` +27
  （`rects_may_touch` 的相交/相切/分离/退化矩形、`collide()` 远端返回 None、重叠仍报深度）。
- 性能（本机，2,000,000 次）：粗筛 **0.21 µs**/对；新热路径（两次缓存查表 + 粗筛）
  **0.25 µs**/对 ⇒ 99 只 × 4851 对 = **1.2 ms/拍**（旧路径 28.4 ms/拍，约 24×）。
  `collide()` 远距对从 2.85 µs 降到 0.96 µs。
- `pytest tests/test_petcore_multipet.py tests/test_petcore_p5.py tests/test_petcore_pet_push.py
  tests/test_petcore_click_listeners.py tests/test_petcore_config_extra.py -q` 全绿。

**未覆盖 / 风险**
- 没有真机开满 99 只：99 个真实窗口的内存/解码开销远大于碰撞（每只一个动画播放器），
  本刀只保证「上限放行 + 碰撞拍不炸」；满编时的实际帧率未测。
- 上限提示只在两个入口（生成失败的气泡、设置 →「多宠」的状态行）；托盘/菜单没有单独的
  「已达上限」提示（沿用既有静默返回 None）。
- `MAX_PETS` 改了名字的含义（含主宠），`active_pets` 里仍是从 0 开始的身份列表。

## L127 — 2026-10-29 — 语音首次 import 串行化 + 测试禁止真实联网合成

**主题**：跑全量 petcore 套件时反复出现 Windows 原生崩溃（access violation）。

**证据**：4 次全量跑崩 2 次，faulthandler dump 每次都停在
`tests/test_petcore_click_listeners.py` 的 `QTest.qWait`，同时有 3–4 条播报线程卡在
`edge_tts/communicate.py:47` 的模块级 `ssl.create_default_context()`，
其余线程在 `importlib._bootstrap.acquire` 等 import 锁。崩溃与本次改动无关
（不在 `_play` 路径上），但它让「全量绿」不可复现，必须收口。

**实现**
- `petcore/net/tts.py`：新增 `_EDGE_IMPORT_LOCK`，`edge_synthesize()` 的惰性
  `import edge_tts` 串行化（只有首次 import 会等锁）。生产里一个进程一个播报端口，
  但 mod 可以直接调 `SpeechPort.synthesize()`（预缓存），多线程并发首次 import 是真实姿势。
- `tests/conftest.py`：新增**会话级** autouse `_no_real_tts_synthesis`——把
  `petcore.net.tts.synthesize` 替换成「立刻抛 `NetworkError(network)`」，并把
  `service.RETRY_DELAY_S` 压到 0。必须是会话级：函数级 monkeypatch 在用例结束就还原，
  而播报线程常活到用例之后（实测崩溃残留线程正是这样拿着真实实现去联网）。
  需要真实合成的用例本来就注入 `synthesizer=`（`SpeechService` 的接缝），不受影响。

**验证**
- 全量套件（`pytest tests/test_petcore_*.py tests/test_architecture.py -q`）：加桩后连续两跑
  **2372 passed, 1 skipped**（每跑约 3 分 52 秒），不再出现 access violation；加桩前 4 跑崩 2 次。
- `pytest tests/test_petcore_speech.py tests/test_petcore_speech_local.py
  tests/test_petcore_click_listeners.py tests/test_petcore_self_talk.py -q` → 66 passed。
- 真机：`.scratch/tts_click_probe.py`（不走 pytest 夹具）仍然合成并播完 3.5s —— 桩只在测试进程里。

**未覆盖 / 风险**
- 原生崩溃的根因在 CPython/Windows 的 `ssl` 首次初始化，本刀只把测试里的「并发首次
  import」消除，并给生产加了串行；没有直接复现「单线程首次 import 崩」的路径。
- 测试里不再覆盖真实 edge-tts 合成（网络边界，符合「只 mock 不可确定的外部边界」）。

## L128 — 2026-10-29 — 联网检索失败一律退回纯 API 回答

**主题**：用户要求「联网失败也不要不回答，而是只走纯 API 回答」；先看主分支口径再对齐。

**主分支现状**（`pet/chat/providers.py`，`stream()` → `_research()` → `_stream_answer()`）：
planner 失败在第 0 轮发一条状态行「联网检索不可用（…），将直接回答」并返回空串，工具失败
把「搜索失败：…」当工具结果喂回模型；`stream()` 无论如何都会继续 `_stream_answer()`。
petcore 的 `research()` 逻辑与它一致——**但调用点没有保险**：`stream_chat()` 里那句
`notes = research(...)` 裸调用，检索阶段任何非预期异常（回调/解析/以后新增的分支）
都会直接冒泡成「本次回复未保存」。

**实现**（`petcore/api/chat.py`）
- `stream_chat()` 的检索调用包 `try/except Exception`：失败记一条
  `web search degraded to a plain answer: <异常类型>`（**只记类型**，异常文本可能带 URL/查询串），
  发状态行「联网检索不可用，将直接回答」，`notes=""`，照常发正式请求。
- `inject_search_context()` 也包一层：拼接失败发「联网资料无法并入提问，将直接回答」，
  用**原始会话**发正式请求。
- 取消语义不变：检索失败时若用户已点停止，返回 `cancelled=True` 而不是继续发请求。

**验证**
- `tests/test_petcore_api_chat.py` +128：planner 500 → 仍拿到「你好！」且正式请求的 messages
  与原文一模一样；planner 返回烂 JSON → 仍回答；`research` 抛 `RuntimeError` → 仍回答且状态行
  不含异常文本；`inject_search_context` 抛错 → 仍回答且用原始会话。
- `pytest tests/test_petcore_api_chat.py -q` → 20 passed；全量见本轮最终结果。

**未覆盖 / 风险**
- 只保证「检索失败不阻断回答」；如果**正式回答**自身两次都传输失败，仍会报「网络不可达」
  （那是聊天链路，不是检索，按 L122 的重试口径处理）。

## L129 — 2026-10-29 — 探针 churn 收口：隐藏即停采、停采不缩行、FPS 目标生命周期、残留会话清扫

**主题**：FPS/ETW 探针在「隐藏 / 折叠 / 换目标」三条路径上白烧；岛的 GPU/FPS 段还会随采样状态翻转折叠计划（1Hz 振荡）。

**根因**
1. `DynamicIsland.stop()` 不通知宿主：隐藏/停用只停了 net/sys/disk，GPU/FPS 由 `IslandProbeHub` 持有，要等下一次 1Hz 心跳才收到空集——隐藏后白采满一拍（FPS 是一整场 ETW 会话 + 子进程）。
2. 停采会缩行：`hub.sync(set())` 清掉两段快照 → 行变窄 → 折叠计划重排 → 段不在 `+N` 里 → 下一拍重新起采 → 快照回来 → 变宽 → 折叠……；「已启用但还没有第一份快照」走同一条跳变。
3. FPS 目标没有记忆：目标正常退出（退出码 0）后仍对同一个死 pid 重开会话；`set_target` 连名字变了都算换目标；没读数时每 5 秒解析一次前台，目标刚退出时最密集。

**实现**
- `ui/island.py`：`stop()` 末尾 `_sync_sampling()`；`set_visible(False)` 无条件收口；新增 `set_probe_sampling()`（定宽占位，盒样本/单位与真实读数同一套）；`_metric_segments` 在「探针已接上但还没有快照」时渲染同宽占位，`unsupported`/未接探针仍不占位；`set_probe_sync_callback` 接上宿主时重建行。
- `island/segments.py`：`PROBE_BOX_TEXT` / `PROBE_UNITS` 成为占位宽度的单一真值。
- `ui/probes.py`：停掉的段推 `set_probe_sampling` 而不是清快照（`clear_probe_snapshot` 只留给关停/停用）；`unsupported` 缓存 60s 且只推一次；`_retarget_fps` 改成「活着就不读前台 / 没读数 ≤5s 一次 / 目标退出后 30s」，同 pid 不重复 `set_target`，前台是桌宠自己时清成无目标；`shutdown(wait_seconds=1.0)`。
- `platform/fps.py`：`target_gone`/`gone_pid`（退出码 0 = 目标没了，同 pid 不再重开，只有 `set_target(新 pid)` 解除）；`set_target` 同 pid 幂等；`MIN_SESSION_SECONDS=3` + `TARGET_CHANGE_DEBOUNCE=2`；`shutdown(1.0)`；进程级一次残留 ETW 会话清扫（`logman query -ets` / `logman stop <name> -ets`，守护线程，只停属主已死的 `dsh-pet-fps-*`，解析是纯函数，查询失败不关闸，logman 不可用只记原因）。
- `petcore/AGENTS.md`：两条探针口径改成「停采推定宽占位」「已接探针但还没首读占同宽占位」，并新增 FPS 目标生命周期/残留清扫一条。

**验证**
- 全量 `pytest tests/test_petcore_*.py -q` → 2462 passed, 1 skipped（248.5s；本批最终全量 2478 passed）。
- 定向 5 个文件 → 160 passed；`fps_probe` 连跑 5×（42 passed/次）；`ruff check pet/ tests/ petcore/` → All checks passed；`python -m petcore --check --strict` → exit 0。
- 实测（`.scratch/fps-probe-churn-2026-10-29/measure.py`，offscreen，200 次中位）：`hub._poll()` 377µs；`set_probe_snapshot()` 177µs；`set_probe_sampling()` 176µs；`island.stop()` 空闲 9.6µs / 首次 0.60ms；停采前后 plan 完全一致（width 636）；`parse_logman_sessions()` 7.0µs；真机 `logman query -ets` 43/179ms（rc=0，0 个我们前缀的会话）。

**未覆盖 / 风险**
- 真机 ETW 仍因权限（access denied）采不到任何真实 FPS；`logman stop` 路径没有在真机上命中过残留会话。
- `MIN_SESSION_SECONDS=3` 比主分支 1.0s 保守：换游戏最多延迟约 3s 才换会话，属刻意的反 churn 取舍。
- 探针段只要宿主接了探针且段启用就总占一行定宽；整机 unsupported 依赖推一次 `unsupported` 快照退出占位。

## L130 — 2026-10-29 — 音乐取词单飞 + 身份稳定 + 失败负缓存 + 采样降频

**主题**：用户报「用 QQ 音乐同步歌词时线程泄漏、CPU 持续提升」。根因不是永久泄漏，而是
每次取词新开 `music-runtime` 线程 × 每曲 3 次 × 每次 6 跳 HTTP，且播放中曲目身份抖动
（艺人字段晚一拍）会 `_begin_track` 清歌词/重置配额；失败不缓存，SMTC 管理器每拍重建、
暂停时每拍整桌面 `EnumWindows`。

**实现**（`examples/petcore-mods/media.music/host/`）
- `runtime.py`：新增 `LyricFetchWorker`（唯一常驻 `lyric-fetch` 线程、单槽队列、每个
  job 一个 cancel event；`submit()` 覆盖待处理并取消在飞；`stop()` 有界 join 1s）与
  `_LyricJob`；`poll()` 不再在 GUI 线程内联采样（worker 死掉只记一次原因并尝试重启）；
  播放分支同名降级身份记别名（保留曲目/歌词/配额，只重锚进度）；失败按**歌名**记
  60s 负缓存（容量 64、按过期清理）；`_cache()` 的 mkdir 移到取词线程；传输命令改用
  `spawn_task` 接缝，`background` 保留给取词。
- `lyrics.py`：新增 `LyricsCancelled`，`cancelled=` 贯穿 `fetch_lyrics` → 三源 → `_get_json`，
  每跳 HTTP 前检查；取消结果不记失败/冷却/负缓存。
- `sampling.py`：`WINDOW_PAUSED_INTERVAL=2.0` + `WindowCache`（按目标缓存、时钟可注入）；
  暂停时窗口枚举 2s 一次，SMTC/WASAPI 仍 1s；`absent`/`playing` 行为不变。
- `now_playing.py`：`_ThreadCache`（每线程 manager + 会话列表，`SESSION_REFRESH_SECONDS=2.0`）；
  选中会话的曲目/进度仍每拍读；选中会话失效时下一拍重列。
- 测试：`tests/test_petcore_music_mod.py` +305、`test_petcore_music_sources.py` +299，
  覆盖 100 次快速切歌并发取词 ≤1、同名别名不重建、60s 负缓存、stop join、
  暂停窗口枚举降频、`music_enabled=false` 不唤醒 worker、取词取消 1 跳内收手。

**验证**
- 定向：96 passed（music_mod + music_sources，6.86s）；加相关 5 个文件 → 176 passed（7.64s）。
- `ruff check` 改动文件 → All checks passed；本批最终全量 2478 passed, 1 skipped。
- 计数口径：取词并发峰值 1、待处理 ≤1、每首 1 条 `lyric-fetch` 线程；暂停时窗口枚举
  3/5 拍（SMTC+WASAPI 5/5）；取消在 1 跳内结束。

**未覆盖 / 风险**
- 真机 SMTC/WASAPI 计时未测（无播放器会话）；只有假端口/计数验证。
- `stop()` 仍可能留一条在飞 HTTP 调用 ≤8s（有界 join + 结果按 generation 丢弃，记 warning）。
- 负缓存按歌名，60s 内同名不同曲共用一次封锁（刻意的降抖动取舍）。
- `runtime.background` 语义改为取词接缝、传输命令用 `spawn_task`；仓外 fake 需要跟着改。
- `media.music` 版本仍是 1.2.0（未发新扩展包）；`dist-extensions/media.music` 未重打包。

## L131 — 2026-10-29 — DSH 联动动画不再每 2 秒重启

**主题**：用户报「和 DSH 联动后，DSH 一思考桌宠 CPU 就很高」。DSH 忙碌期每 ~1.5s
一条 busy 事件，`ai.agent` 每 `ai_agent_min_interval_seconds`（默认 2s）请求一次
`play_animation`；联动动作是 10s 级单次片段，于是每 2s 打断一次：WebM 终止旧
ffmpeg + 新起一个，FrameSeq 被 `start()` 拉回第 0 帧，整轮思考都在重启解码。

**实现**（`examples/petcore-mods/ai.agent/host/`）
- `links.py`：新增 `AGENT_ANIMATION_MIN_SECONDS=8.0` 旋转地板；`LinkEngine` 记
  `_last_anim_name/_last_anim_at`；`_on_busy` 先过 `_should_request(now)`：
  当前动画名 == 上次请求名且 `locked=False` → 让 clip 播完，不重发；名字已换/被接管
  也要等地板过。旧 Core 无 `animation_state()` 时退回旧节流，不猜。
- `runtime.py`：`_Bridge/AgentLinkRuntime` 增加 `animation_state()`（端口缺失/异常
  返回 None）；`reset_idle()` 只在**本 runtime 确实请求过 loop**（`_requested_loop`）
  且 Core 仍报 loop 时才 `release_loop()`，一次性动作不再误清唱歌/报时的循环。
- 测试：`tests/test_petcore_agent_mod.py` +173，覆盖「仍在播 → 只 play 一次」、
  「名字换了 → 地板后才请求」、「locked 仍受地板约束」、旧桥无方法退回节流、
  done 不误清别人的 loop。

**验证**
- `pytest tests/test_petcore_agent_mod.py tests/test_petcore_agent_state_wiring.py -q`
  → 95 passed；`ruff` 通过；本批最终全量 2478 passed。
- 纯状态机模型（60s 忙碌、1.5s 事件、10s clip）：HEAD 20 次 `play_animation`
  （每 3s）→ 新 5 次（每 12s）。

**未覆盖 / 风险**
- 8s 地板先于 `locked` 判断：探头/击飞接管期间也最多 8s 一次请求（Core 会降级到
  idle），有界但非立即。
- `state.loop` 不能证明 loop 是本 mod 的；用 `_requested_loop` 补了所有权判断，
  但仍不是跨进程租约。
- `ai.agent` 版本号未 bump，设置页「最小间隔」文案仍指请求间隔（实际轮换有 8s 地板）。

## L132 — 2026-10-29 — 全屏连拍确认 + 任务管理器排除

**主题**：1Hz 全屏探测单拍命中就 hide/show 全部宠；Task Manager 置顶最大化、UWP
覆盖层、焦点闪动会让状态在 10s 内翻 4 次，每次都是一轮隐藏/恢复 + clip 停/起。

**实现**
- `ui/fullscreen_hide.py`：`confirm_polls`（默认 2）连拍确认；候选结果要连续 N 拍
  一致才翻转，中途抖动作废；配置关闭/显式恢复仍立即执行；`stop()`/关闭清候选。
- `platform/fullscreen.py`：`_SKIP_PROCESSES` 增加 `taskmgr.exe`。
- 测试：`tests/test_petcore_fullscreen_hide.py` 27 passed；新增 20 拍 hit/no-hit
  交替 → 只 hide 1 次、restore 1 次；原即时语义用例显式传 `confirm_polls=1`。

**验证**
- 真机脚本（`.scratch/fullscreen-flap/probe_flap.py`）：HEAD 20 拍交替 21 次
  `set_visible` → 新版 1 次。
- `ruff` 通过；本批最终全量 2478 passed。

**未覆盖 / 风险**
- 进入/离开真全屏晚一拍（1Hz 下 ~1-2s）；启动时已在全屏最多多露 1s。
- 独占全屏 D3D 游戏、钉住的 UWP/永在最前窗口未逐一实机验证。

## L133 — 2026-10-29 — 对话「网络不可达」修复：5xx 换路 + 钉直连可撤销 + 联网工具失败说明

**主题**：用户报「AI 对话仍偶发网络不可达，但 API 一直能连」。根因是
`net/http.py::urlopen` 在 `HTTPError` 分支直接抛：系统代理/VPN 返回 502 时不会换直连，
502 又被分类为 `network`；`_force_direct` 钉 300s 且钉住后不再试代理；流式请求重试
仍走同一代理优先路由。另 `research()` 只回 notes，无法让模型知道联网工具失败。

**实现**
- `petcore/net/http.py`：`urlopen(..., routes=None)` 单次调用路由计划（True=代理，
  False=只直连）；500/502/503/504（无 Retry-After）在确有另一条路时用
  `clone_request()` 换路重试；`DEFAULT_DIRECT_PIN_SECONDS` 300→45；钉住直连失败
  会再试一次代理，成功/两路都失败都清钉子；`pollute` 只作用于默认调用。
- `petcore/api/chat.py`：`STREAM_RETRY_ATTEMPTS=3`、`STREAM_ROUTE_PLANS=(默认, 只直连,
  只代理)`；仅在 `progress.emitted` 为假时重试，`HttpStatusError`/取消不重试；
  `research()` 返回 `ResearchOutcome(notes, searched, failed)`（planner 失败/工具失败/
  预算超时都算 failed）；`failed and not notes` 时给 system 消息补
  「联网检索暂时不可用，请直接回答并在开头说明未联网核实」+ 状态行。
- `petcore/AGENTS.md`：补 5xx 换路/钉直连 TTL/流式路由计划/ResearchOutcome 四条口径。
- 测试：`test_petcore_http_safety.py` +187、`test_petcore_api_chat_stream.py` +311、
  `test_petcore_api_chat.py` +211、`test_petcore_ai_mod.py` +163，覆盖代理 502→直连 200、
  200 后断流→强制直连、IncompleteRead 换路、Retry-After 不换、钉直连失败回代理、
  检索失败→纯 API + system 提示且不触发 `chat.error`。

**验证**
- 定向 4 个文件 → 115 passed；`ruff` 通过；本批最终全量 2478 passed。
- 本机无真实代理/VPN 502 与真实 SSE 断流，全部用假 opener/响应验证，未产生真实网络流量。

**未覆盖 / 风险**
- 超时现在也是可重试分类：无 token 的流最多可等 3×timeout（默认 180s）才报错。
- 配置了代理时，真 5xx 会多一次请求（planner 与正式回答各一次）才失败。
- `urlopen` 最终仍抛原始 `urllib.error.HTTPError`（市场 304/探测需要 `code`），
  `_open_response` 再统一转 `NetworkError`。

## L134 — 2026-10-29 — 仅左键穿透/右键交互 + 可调 Q 弹 + 帧路径/碰撞表/锁屏收口

**主题**：用户要「点击穿透只穿透左键，右键代替旧左键单击；右键长按菜单，左键长按
拖动；弹性系数/次数/时长可调、可关闭」；同批收口单宠常驻 16ms 碰撞表、隐藏宠输入
轮询、每帧中间 pixmap 与锁屏/睡眠不停播。

**实现**
- `engine/pointer.py`（新，零 Qt）：`PointerArbiter` + `POINTER_DRAG_HOLD_MS=250` /
  `POINTER_MENU_HOLD_MS=350`；左键快速单击→转发，长按→拖动；右键快速单击→点击反馈，
  长按→菜单；拖拽中右键→弹弓。
- `platform/win.py`：`forward_left_click()` 临时置 `WS_EX_TRANSPARENT` + `SendInput`
  左键 down+up，80ms 后恢复；`_user32()` 声明 64 位安全 argtypes；逐像素轮询不再因
  `click_through` 整窗穿透，按住/转发期间不抢写样式；`stop()/resume()` 随显隐停/开。
- `ui/pet_window.py`：穿透模式左右长按计时、右键菜单松手弹出、`contextMenuEvent`
  吞掉；`_finish_drag_release/_launch_slingshot` 抽出复用；`pause_animation/resume_animation`
  （锁屏/睡眠，保留当前帧）；`_play_spec` 锁屏期间不拉新动画；隐藏时停输入轮询。
- `engine/squash.py` + `ui/effects.py`：`squash_geometry(strength=1.0,bounces=1)`；
  `click_squash_bounces`（1–5，默认 1）/`click_squash_strength`（30–200，默认 100）/
  `click_squash_ms`（80–1000，默认 220）三键；关闭开关时所有 Q 弹入口直接 return。
- `ui/renderer.py` + `ui/pet_window.py`：`frame_pixmap` 只做 QImage→QPixmap；缩放/
  镜像改到 `paintEvent` 的目标矩形（按原比例适配、左上对齐、镜像绕目标中心）；不再
  每帧 `transformed()` 造中间 pixmap。
- `ui/pet_manager.py`：碰撞表只在 ≥2 只宠时启动（Coarse 16ms），单宠 0 次唤醒；
  `collision_enabled` 由 `_tick_collision` 每拍早退（按配置停表会让实时开关起不来）。
- `platform/session.py` + `ui/app.py`：`SessionWatcher` 处理 `WM_WTSSESSION_CHANGE`
  （lock/unlock）与 `WM_POWERBROADCAST`（suspend/resume），回调
  `CoreHost.pause_for_session/resume_after_session`；`WTSRegisterSessionNotification`
  声明 HWND argtypes。
- `pet/frameseq_clip.py` + `petcore/media/clip.py`：`FrameSeqClip` 增加可选
  `timer_type`（默认 Precise 不变）与 `rearm_same()`；petcore 帧表用 Coarse 并传
  `rearm_same`，同 clip 重播不再拉回第 0 帧。
- 设置页：互动与物理「点击与音效」新增弹跳次数/弹性强度/持续时间三行（跟随开关
  置灰），差量写入与取消回滚；`pages_core` 穿透 hint 改为仅左键语义；托盘气泡文案同步。
- 测试：新增 `test_petcore_pointer.py`（11）、`test_petcore_platform_win.py`（3）、
  `test_petcore_paint.py`（2）；扩展 interaction（+6）、renderer（改写）、settings
  （+1）、config_scope（+1）、multipet（+1）、session（+1）。

**验证**
- 本批相关 360 passed（window/settings/tray/menu/agent/fullscreen/multipet/playback/
  interaction/renderer/platform/session/config/pointer/frameseq）。
- 全量 `pytest tests/test_petcore_*.py tests/test_architecture.py -q` → 2478 passed,
  1 skipped（211.67s）；`ruff check pet/ tests/ petcore/ examples/petcore-mods/` 全绿；
  `git diff --check` 无空白错误；`python -m petcore --check` 通过。
- 微基准（QPixmap 绘制路径，不含 DWM 合成，80 帧均值）：461×259 0.73→0.47 ms/帧
  （−36%），1920×1080 5.99→2.93 ms/帧（−51%）。

**未覆盖 / 风险**
- 左键转发是「松手时一次 down+up」：下层拖拽/框选/滚动条拖动不支持，hover/光标形状
  不穿透，提权窗口（UIPI）收不到合成输入；非 Windows 仍是旧整窗穿透（右键不可用）。
- 右键菜单在松手时弹出（长按只做闸门），不是按住期间就弹；这是为避免菜单把 release
  当选中。
- 锁屏停播只覆盖宠物播放/碰撞/输入轮询；灵动岛探针、音乐采样仍按各自节拍运行。
- 真机鼠标端到端（下层按钮/右键菜单/长按拖动）需本机实机验收；本机微基准不能代表
  弱机独显/DWM 合成路径。

## L135 — 2026-10-29 — 帧表节拍回到 PreciseTimer（"2 倍速仍偏慢"）

**主题**：用户报「新版本动画播放看着有点慢，开到 2 倍速还是慢」。定位为 L134 把
帧表定时器改成 `CoarseTimer` 的回归。

**实现**
- `petcore/media/clip.py`：`create_frame_clip()` 改回 `FrameSeqClip(frames_dir)`
  （默认 `PreciseTimer`），删掉"Precise 会把系统计时器精度钉在 1ms"的注释——该理由
  经 A/B 实测站不住（`timeBeginPeriod(1)` 前后 QTimer 均值 41.8 / 42.1ms 相同；
  能观测到的是节拍均值，不是系统分辨率）。
- 新增 `tests/test_petcore_frame_pacing.py`（+2）：实现用的必须是 `PreciseTimer`、
  间隔 24fps 1x=42ms / 2x=21ms。

**验证**
- 真素材（`shenshen/frameseq/click/…`，241 帧 / 24fps，4 秒窗口，offscreen）：
  Precise 1x **23.84fps**、2x **47.62fps**；Coarse（改前）1x **21.33fps**、
  2x **32.00fps**。QTimer 基准：Windows 颗粒 15.625ms，Coarse 21ms→31.3ms、
  Coarse 42ms→47.2ms。
- `tests/test_petcore_frame_pacing.py`、`test_frameseq_clip.py`、`test_frame_path_waste.py`
  全绿；`ruff check` 干净。

**未覆盖 / 风险**
- Precise 的到达抖动仍在（mean 41.8ms，单拍 31/47ms 交替），与旧版主分支逐位一致；
  没有引入"按截止时间追帧"的调度器（会改变"未到货不跳帧"的既有语义）。
- 帧率是 offscreen 计时器统计，不含 DWM 合成与真实桌面负载；真机观感需用户确认。

## L136 — 2026-10-29 — SMTC 硬超时降级（音乐识别卡死自愈）+ peak 判据

**主题**：用户报「音乐播放识别不到了」。实机取证：Windows SMTC 服务的
`GlobalSystemMediaTransportControlsSessionManager.RequestAsync()` **永不返回**
（纯 Python 与 PowerShell 5.1 的 .NET WinRT 投影都超时 → 系统级），而我们的"超时"
是 `asyncio.wait_for(_run_sync(...))`——卡的却是同步 COM 调用，`wait_for` 不会触发。
后果链：采样线程卡在 `_collect()` → `_inflight` 永远 True → 此后每一拍 `poll()` 直接
return → 识别永久停摆；设置页「识别诊断」也一直转圈。

**实现**
- `now_playing.py`：`SmtcSample.degraded`；新增 `SmtcReader`（常驻
  `music-smtc-reader` 线程 + 单槽请求 + `SMTC_READ_TIMEOUT=0.5s` 硬超时（首读 ×4，
  `SMTC_FIRST_READ_TIMEOUT=2s`，避免把冷启动误报成卡死）+ `SMTC_DEGRADED_SECONDS=30s`
  降级窗 + 窗到期仍卡则退役旧线程重探一次（`SMTC_MAX_STUCK_THREADS=2` 次上限，
  之后 `SMTC_GIVEUP_REASON` 明说"已停止重试"）+ 读取线程空出来即自动解除 +
  `stop()` 有界、线程内 `close_thread_loop()`）。每条线程一对独立事件，退役线程
  不会和新线程抢请求。
- `sampling.py`：`Sample.smtc_degraded`；退化不短路 audio/window 两源。
- `recognizer.py`：`smtc_degraded` 不走 `STATUS_ERROR`（那是"本拍抖动、保留上一拍"），
  直接判窗口标题源；新增 `AUDIBLE_PEAK=0.005`——同播放器 paused 证据要看 peak：
  有声音（SMTC 状态落后）→ 认在播；peak≈0（残留 Active）→ 判暂停并标
  `Decision.soft_paused`。
- `runtime.py`：`start()` 建 `SmtcReader`、`_collect()` 在**采集时**解析接缝
  （`_smtc_callable()`：有 reader 走有界读取，否则用测试替身/同步接缝），`stop()` 先
  停采样线程再收 reader；`poll()` 的 `INFLIGHT_LIMIT_SECONDS=3` 看门狗命中时把
  "采样线程无响应"的退化样例**直接交给判定层**（只放开标志的话，worker 真卡死时
  状态机会永远停在最后一拍）；`_collect_safely()` 由 worker 与同步路径共用；
  退化日志开始/恢复各一条。
- `runtime.py` 的 `SOFT_PAUSE_CONFIRM_TICKS=2`：peak 判据的迟滞——PAUSED 的缺席
  宽限是 0，单拍静音（淡出/间奏）不许立刻 release + 藏气泡（否则 1Hz 释放—重播）。
- `settings_page.py` 的识别诊断改用**模块级共用**的一条 reader（每次点击新建会在
  卡死机器上每次漏一条卡在 COM 里的线程）；`scripts/music_probe.py` 也走
  `SmtcReader`；`diagnostics.py` 在退化时显示「SMTC：读取超时（已降级…）」。
- 测试：新增 `test_petcore_music_smtc_timeout.py`（8，含窗到期重探与重试上限）、
  `test_petcore_music_sampling_watchdog.py`（6，含 reader 接管链与 soft-pause 迟滞）；
  `test_petcore_music_sources.py` 新增降级 2 条 + 同播放器 peak 2 条（原「残留 Active」
  用例改为 peak=0.0）。

**验证**
- 本机 SMTC 卡死现状下 `scripts/music_probe.py --all --seconds 4`：第 1 拍
  2155.9ms（首读宽限 2s）返回并在诊断里写「读取超时（已降级：用播放器窗口标题 +
  音频会话识别）」，第 2 拍 6.2ms（降级窗内立即返回），**不再挂死**。
- 同一现场下 `MusicRuntime` 全链路（`.scratch/verify_music_runtime.py`）：第 1 拍
  2000ms 等满首读宽限并降级，第 2–7 拍 15–31ms 全部 `absent / degraded=True`；
  退出时 `stop()` 对卡死 reader 记一条 "still stuck"（有界等待 0.2s），不阻塞 GUI。
- 全量 `pytest tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_petcore_docs.py -q` → **2826 passed,
  1 skipped（199.95s，最终代码）**；`ruff check` 干净；
  `python -m petcore --check --strict` → `strict.problems=[]`。

**未覆盖 / 风险**
- SMTC 卡死是系统级的：代码只能绕过去并自愈，不能修 Windows 媒体服务本身。窗到期
  会重探（最多 2 条卡死线程），但"服务恢复后能否切回"只由单元测试证明，未在真机
  （重启播放器/电脑后）复验。
- 降级期只有窗口标题 + WASAPI 两源：浏览器内播放/标题无歌名的场景识别弱于 SMTC。
- `peak ≥ 0.005` 是经验门限；迟滞只给"同播放器 + 窗口源在播"这一条路径（2 拍），
  真静音 2 秒后仍会判暂停。
- 卡死的 reader daemon 线程无法回收（Python 不能杀线程）；重试上限内最多 2 条，
  进程退出即释放。

## L137 — 2026-10-30 — 用户反馈八组需求：动画治理 / 聊天语义 / 语音 / API / DSH / 记忆

**主题**：把 2026-10-30 的用户反馈拆成八组落地：动画随机开关与分类、聊天语义动作、
聊天字体/人设/表情随机、语音输入与语音对话、API 本地模型与 opencode 预设、
DSH 双向通道与同窗 DSH 页、长期记忆与联网口径。v4.4.0 发布线保持冻结，全部落在
`petcore/`。

**实现**
- 动画治理：新增 `petcore/engine/animation_policy.py`（12 类、`auto_off`/`blocked`、
  `anim_random_auto`）；`BehaviorDirector` 按策略过滤四类候选；`PetWindow` 的待机/
  点击/拖拽/摸头/手动/事件入口统一走闸门；菜单按 `manual_allowed` 过滤；设置页
  「互动与物理 → 动画」加总开关、概率、动画树与「全部允许/仅手动/禁用」。
- 聊天语义：新增 `ai.chat/host/animation_semantics.py`（关键词规则 + 中文名匹配 +
  防重复）；首个 delta 播思考动作、done 按完整回复播语义动作，受
  `ai_animation_enabled` / `ai_animation_thinking` / `ai_animation_min_seconds` 控制，
  隐藏/循环/接管态不抢；`ai.agent` 六态动作池（thinking/attention/success/error）
  保留 8s 地板与「还在播就不重发」。
- 聊天 UI：`chat/styles.py` 的字号改为基准字号比例派生 + 字体族占位，新增
  `chat_font_size`/`chat_font_family`（只作用对话窗，`apply_appearance` 实时推）；
  新增 6 个人设预设 JSON + `ai_persona` 解析（预设 / custom / 未知回退）；
  `easter_egg.selected_image()` 改用注入 RNG 的 `rng.choice`（修「随机只放第一张」）。
- 语音：新增 `platform/mic.py`（WinMM waveIn，零新依赖）、`net/asr.py`（OpenAI 兼容
  multipart）、`speech/asr.py`（HTTP / Windows System.Speech 兜底）、
  `ui/asr_channel.py`（单次录音线程 + 信号）；对话窗/快速气泡加话筒，
  `asr_auto_send` 控制是否直接提交；`ai_voice_reply` 用现有 TTS 朗读回复；
  `page_voice.py` 加「语音输入」段；TTS 本地段标题改为「自定义 / 本地部署 TTS」。
- API：`ApiService` 增 `models_path`/`extra_headers`/`allow_lan_http`/`preset`；
  `api/headers.py` 对 opencode 主机补自己的 UA + 稳定 `x-opencode-session`；
  `api/models.py` 拉 `/v1/models`；内置 DeepSeek 默认 + OpenCode 免费（可选）+
  Go/Ollama/LM Studio/llama.cpp/vLLM 预设；首次启动 `ApiStore` 空文件时播种
  DeepSeek + OpenCode 免费；页内可拉模型、填自定义头、允许私网 http。
- DSH：新增 `integrations/dsh-pet-channel`（HTTP+SSE+审批+`pet_control` 工具与
  `/pet say|play|notify` 兜底，命令写 `dsh-petcmd-*.jsonl`）；`petcore/net/dsh.py`
  客户端；`ui/chat/dsh_controller.py` + `dsh_view.py`，聊天窗内「AI / DSH」切换；
  历史只读镜像 + 「带入 AI 对话」按钮；`ai.agent` 消费 `pet/command`（动作名校验、
  1s 限流、隐藏态不播）；设置页「常规 → DSH 连接」安装/检查；`dsh_install.py`
  备份 `package.json` 后写 dependencies/bundles 并建目录联接。
- 记忆：新增 `ai.chat/host/memory.py`（global/character 两域 JSONL、中文 bigram
  检索、上限淘汰）；用户说「记住…」写入，提交时按问题取 top-K 注入 system；
  设置页「长期记忆」开关/注入条数/上限/打开目录/清空当前角色。

**验证**
- 聚焦：`test_petcore_animation_policy.py`（12）、`test_petcore_playback.py` 策略 4 条、
  `test_petcore_ai_animation.py`（10）、`test_petcore_ai_persona.py`（4）、
  `test_petcore_asr.py`（12）、`test_petcore_api_presets.py`（10）、
  `test_petcore_dsh.py`（8）、`test_petcore_ai_memory.py`（6）全绿；
  `test_petcore_agent_mod.py` 102、`test_petcore_chat_ui.py` 等既有套件全绿。
- 全量 petcore 子套件：`pytest -q tests/test_petcore_*.py` = **2560 passed / 1 skipped**
  （196.60 s）。全量 `pytest -q` 在 66% 处原生崩溃（exit 139，崩点旧版
  `test_quick_chat.py::test_switch_character...`）；该用例单独跑通过，
  `test_petcore_music_* + test_quick_chat` 组合 216 passed，按旧套件顺序性环境问题登记。
- `ruff check petcore/ examples/petcore-mods tests/`、`python -m petcore --check`、
  docs/architecture/CI 门禁通过。
- 真机：WinMM 录音 2 秒得到 63,662 字节 RIFF/WAV；系统识别对已知 TTS 语音
  （“你好今天天气怎么样”，UTF-8 hex `e4bda0…e6a0b7`）识别正确；opencode 免费端点
  带官方要求的头仍返回 `429 FreeUsageLimitError`（Retry-After 34556s）；
  Ollama/LM Studio/llama.cpp/vLLM 端口均未启动。
- 微基准：106 段素材行为掷骰 27.9µs/次；语义匹配 59.2µs/次；500 条记忆检索
  ≈4.8ms/次（每轮一次）。

**未验证 / 风险**
- DSH 真机双向未连测：本机 DSH 桌面端未运行；通道插件只做了 `node --check` +
  `verify_import.mjs`，Python 客户端对本地 fake HTTP/SSE 服务验证。
- opencode 免费档按用户选择保留为**可选**预设；DeepSeek 仍默认。上游若继续 429，
  UI 文案会说明「仅限 OpenCode 客户端/需 Go」。
- 本地 ASR HTTP 端点未起服务；只验证了 Windows System.Speech 兜底。
- 未构建安装包（SAC 强模式下新 exe 会被拦）；PyInstaller spec/build 脚本已加
  `integrations` 数据目录。

## L138 — 2026-10-31 — 安装包构建与实机启动（petcore 0.2.0）

**主题**：把 L137 的用户反馈批次打成可分发的 Windows 安装包，并补上 L137 登记为
「未验证」的打包与启动证据。只出产物，不改产品代码。

**产物**（输出目录被 `.gitignore` 的 `rel-*/` 忽略，不进版本库）

- `rel-user-feedback-2026-10-31/dsh-pet-core-setup.exe`：305,172,872 字节，
  SHA256 `0d84c6f0a2775221945e8622e4784b2997bb2a2653bb22ed24360d7720fe5c54`，
  ProductVersion `0.2.0`，未签名。
- 同目录 onedir `dsh-pet-core/`（633 MB，`dsh-pet-core.exe` 15,686,539 字节）、
  `check.json`、Inno 用 spec。
- 这是**最终产物**：早一版 `rel-user-feedback-2026-10-30b` 打于 L139/L140 之前
  （设置页彩蛋提示与聊天语义词表都还是旧版），已删除，避免装错。

**构建命令与环境**

```
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 \
  -Clean -Installer -OutputRoot rel-user-feedback-2026-10-31
```

PyInstaller 6.22.3 / PySide6 6.12.0 / CPython 3.12.10；Inno 压缩 120.7 s，整条构建
约 9 min（Qt + OCR 收集 + 852 MB lzma2）。本机
`VerifiedAndReputablePolicyState=0`（SAC 关闭），所以 `-SignThumbprint` 未传，
未签名产物可直接运行。

**随包内容核对**（列目录实测，不是推断）

- `_internal/integrations/{dsh-pet-bridge,dsh-pet-channel,hermes-pet-bridge}` 齐全，
  `dsh-pet-channel` 的 `index.js` / `cordis.patch.yml` / `locale` 都在。
- `_internal/petcore/menu_templates/petcore-default-v1.json`、
  `_internal/assets`（166 MB，角色 106 段动画）、
  `_internal/resources/{presentmon,rapidocr_models}`。

**打包冒烟**（`build_petcore.ps1` 内置 `--check --strict`，构建门已通过）

`check.json`：`version=0.2.0`、`menu_template=json`、`characters[0].animations=106`、
`diagnostics=[]`、`strict.problems=[]`、`self_talk_images.builtin_readable=24`。

**实机启动记录**（打包产物，不是源码树）

```
dsh-pet-core\dsh-pet-core.exe --instance smoke1031b
```

- 12 s 后进程存活（PID 10624，WorkingSet 96.2 MiB）。
- 枚举到 1 个可见窗口：标题 `dsh-pet-core-smoke1031b`，矩形 `1285,675 461x259`
  —— GUI 真正渲染出桌宠窗口，不是「进程活着但没有窗口」。
- `logs/petcore.log` 只有 `starting petcore 0.2.0`，无 error/traceback。
- 首次启动播种生效：`api.json` 同时生成 `deepseek`（默认）与 `opencode-free`，
  `preset`/`models_path`/`extra_headers`/`allow_lan_http` 四个新字段都在。
- 测完删除 `%APPDATA%\dsh-pet-core-smoke1031b`，未触碰用户真实数据目录。
- 同一套冒烟对 `rel-user-feedback-2026-10-30b`（更早一版）也做过一次，数字一致
  （PID 6764 / 100.9 MB / 同一矩形）。

**未验证 / 风险**

- DSH 真机双向仍未连测（本机 DSH 桌面端未启动），安装包只保证插件随包分发。
- 安装向导本身没跑完一遍：目录页预选、可选扩展勾选、卸载器（`unins000.exe`
  由安装时现场生成）都没有真机交互验证。
- 未签名：对外分发会触发 SmartScreen 提示；本机 SAC 关闭所以能直接运行。

## L139 — 2026-10-31 — 彩蛋「指定头像」提示文案跟随随机抽图

**主题**：L137 把 `EasterEggCatalog.selected_image()` 的兜底从「取首张」改成
`rng.choice`，但设置页同一行的提示仍写「无效或留空时回退到图片目录中的首张可读
图片」，与新行为相反。只改文案，不改行为。

**改动**
- `petcore/ui/settings/page_interaction.py`：`指定头像` 行 hint 改为
  「无效或留空时从图片目录里随机抽一张。」（+1 行 / −1 行）。

**验证**
- `QT_QPA_PLATFORM=offscreen pytest -q tests/test_petcore_easter_egg.py
  tests/test_petcore_settings.py tests/test_petcore_settings_coverage.py`
  → 66 passed（16.79 s）。
- 代码路径复核：头像有效 → 用头像；无效/留空 → `picker.choice(candidates)`。

**未验证 / 风险**：无（纯文案）。

## L140 — 2026-10-31 — 聊天语义动作：补齐随包素材词表 + 修生气误命中

**主题**：准备安装包验收时，拿随包角色（`shenshen`，89 个随机动作）真实素材名跑了一遍
`choose_animation`，发现 12 条规则里有 4 条在这套素材上永远落空、1 条会误播、
1 条漏词。

**修改前实测**（素材名取自 `assets/characters/shenshen/videos/random`）

- `开心` / `你好` / `谢谢` / `哇` → `None`：规则词表里没有这套素材的用词
  （雀跃庆祝、宅舞、摇摆舞、旋转展示、屈膝礼仪、被吓一跳）。
- `我很生气` → `悠闲哼歌`：`angry` 词表里有单个「哼」，把「哼歌」判成生气。
- `唱首歌吧` → `None`：词表只有「唱歌」，没有「唱首歌」。

**改动**（`examples/petcore-mods/ai.chat/host/animation_semantics.py`，+20 / −7）

- `happy` names 加 `雀跃/庆祝/宅舞/摇摆/旋转`。**不写「跳舞」**：那是 `music` 的
  专属名，两边都认会让「开心」误播唱歌类素材，
  `test_choose_animation_returns_none_without_material` 正是在守这条。
- `angry` 关键词与 names 都去掉「哼」，加 `气急败坏`。
- `greet` / `thanks` names 加 `礼仪` / `屈膝`；`surprise` 加 `吓` / `吓一跳` / `被吓`。
- `music` 关键词加 `唱首歌` / `唱一曲`。
- 解析顺序、打分与「绝不编造素材名」的契约不变：仍然只从
  `PetHandle.animations()` 给的真实名字里挑，落不到就返回 `None`。

**改后实测（同一套 89 个素材名）**

| 用户说 | 播 |
|---|---|
| 今天好开心啊，笑一个 | 可爱宅舞 |
| 困了想睡觉 | 打瞌睡被惊醒 |
| 我饿了想吃点东西 | 吃Token |
| 帮我看看这段代码 | 写代码 |
| 你好呀 / 谢谢你 | 女仆屈膝礼仪 |
| 哇居然是这样 | 被吓一跳 |
| 摸摸头 | 可爱宅舞 |
| 唱首歌吧 | 悠闲哼歌 |
| 有点难过 | 工作状态-垂头叹气冒汗 |
| 我很生气 | 玩游戏气急败坏 |

**验证**

- 新增 `tests/test_petcore_ai_animation.py::test_pack_vocabulary_actually_resolves`
  与 `::test_angry_does_not_use_humming_material`——样本用的是随包素材名，不是自造词。
- `pytest -q test_petcore_ai_animation.py test_petcore_ai_mod.py
  test_petcore_easter_egg.py test_petcore_settings.py` → 124 passed（17.92 s）。
- `ruff check examples/petcore-mods/ai.chat tests/test_petcore_ai_animation.py`：通过。

**未验证 / 风险**：规则仍是关键词表，不是语义模型；换角色或换素材包后，若词表里没有
对应用词仍会落空（返回 `None`，不猜一个不相关的动作）。

## L141 — 2026-10-31 — 反馈批次 2：聊天窗 / 语音 / 直播 / 设置搜索 / DSH / 人格 / 会话 / 自语

**主题**：用户十项反馈的整批实现。范围：60 个已跟踪文件（+3792 / −257）与 9 个新文件。
本轮不触碰 `pet/` 产品代码，`origin/main`（v4.4.0）保持冻结。

**改动（按用户可见能力分组）**

1. **聊天输入区**：`petcore/ui/chat/window.py` 把 `setStretchFactor` 从错误的
   `chat_main_layout` 移到 `ai_layout`，输入区/工具条固定自然高度；短会话时间线
   改为底部对齐（顶部 Expanding spacer）。`widgets.py` 在输入法 preedit 期间清空
   placeholder，commit/取消/FocusOut 恢复。实测 1100×800：composer 125px、
   toolbar 34px、scroll 575px（修复前 agent 实测 286/195/314）。
2. **音频设备**：`config.py` 新增 `music_audio_device(_name)`、`asr_device_name`；
   `media.music/audio_sessions.py` 支持端点枚举/默认端点短缓存/按 `(线程,设备)` 重建
   manager；runtime 每 5s 跟随默认、每 30s 确认手选设备，拔掉回退默认；
   设置页新增「音频输出设备」（异步枚举 + 刷新），语音页新增「麦克风」下拉。
3. **直播兼容 v2**：`config.py` 新增 `stream_capture_keycolor` / `stream_key_color`；
   `pet_window.py` 色键模式不透明、整窗填底色、标题带 slot、`_apply_native_style`
   每次改旗标后重放 exstyle、直播模式置顶用 `SetWindowPos` 不重建 HWND；
   `bubble.py` 色键模式同样铺底色；新增 `platform/capture_probe.py`（PrintWindow/
   BitBlt 非黑占比 + exstyle 报告）；设置页三选一 + 色键颜色 + 捕获自检。
4. **设置搜索**：`settings/base.py` 的 `page_search_texts` 增加 QTreeWidget 项、
   `searchKeys` 注册与 accessibleName；`reveal_text` 支持树项展开/选中、下拉/列表项
   滚动定位（不改值）、页内标签切换；`page_extensions.py` 搜索命中折叠组自动展开。
   `SettingsCard.add_row(search_keys=...)` + 公开 `register_search_terms`。
5. **DSH 审批**：`dsh_view.py` 审批卡状态机（提交后置灰、resolved 终态、404/断线
   恢复按钮、同 id 去重、上限 20）；`dsh_controller.py` 新增 `DshHub`（进程内单条
   SSE，多窗订阅）+ generation guard；`net/dsh.py` `close_active()` 停止读循环；
   `integrations/dsh-pet-channel/index.js` 同会话只留一个 pending、10 分钟审批超时。
6. **语音实时预览**：`platform/mic.py` `peek_wav()`；`ui/asr_channel.py` 新增
   `partial` 信号与增量识别循环（同刻最多一个在飞，sapi ≥1.5s）；聊天窗/快速对话
   显示预览且不覆盖用户已输入文本；语音设置页新增实时开关与刷新间隔。
7. **人格卡**：6 个包内预设扩写为多段（默认 3–6 句）；`persona_presets.py` 新增
   `PersonaStore`（用户目录、同 id 覆盖内置、保存/删除/恢复/校验），runtime 按
   mtime 缓存合并池；设置页新增新建/复制/重命名/保存/恢复内置/删除与名称栏。
8. **会话分节/归档**：`session_store.py` 新增 `archived_at`（schema 仍 1）、
   `list_sessions(include_archived=)`、`archive()`；新 `history_buckets.py`（今天/
   昨天/本周/本月/更早，零 Qt）；侧栏组头可折叠、三点菜单归档/删除（删除确认默认
   取消）、「已归档」开关；controller 在归档/删除/隐藏当前会话时切到下一个或新建。
9. **右键菜单**：模板新增 `ai_hub`「AI 助手」，收 `ai.chat:open/look_screen/proactive`；
   `migrate_p12_menu` 幂等迁移，且不会在没有任何 AI 项的精简布局里凭空注入 hub。
10. **自言自语**：默认候选台词 7 句；新增 `self_talk_daily_*` 三键与 `daily.py`
    （日期确定性种子 + 连说切段）；runtime 每天每 slot 第一句用每日句，状态落
    `feature-data/fun.self-talk/daily.json`；设置页新增每日池/连说/今天预览/
    恢复内置/试听连说。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_*.py -q`
  → **2609 passed, 1 skipped**（219.14 s）。
- `.venv/Scripts/ruff check pet/ tests/ petcore/ examples/petcore-mods/ai.chat
  examples/petcore-mods/media.music` → 通过。
- `.venv/Scripts/python -m petcore --check --strict` → `strict.problems=[]`。
- `node --check integrations/dsh-pet-channel/index.js` → 通过。
- 真机色键窗口探针（`capture_probe.probe_window`，Windows）：
  `exstyle=8`（仅 TOPMOST）、`toolwindow=false`、`noactivate=false`、
  `layered=false`、`printwindow=1.0`、`bitblt=1.0`。
- 同机透明直播窗口对照：`layered=true`、`printwindow=0.2454`、`bitblt=0.0`
  （证明 BitBlt 黑屏、PrintWindow 有画面，色键模式两条读回都有画面）。
- 真机音频端点：`list_endpoints()` 冷 **149.36ms** / 暖 **0.01ms**；默认端点
  **3.34ms/次**（仅跟随默认时每 5s 一次）；麦克风枚举到 1 个输入设备。
- 新增/更新测试：`test_petcore_chat_ui.py`（布局/IME/分节/归档/预览）、
  `test_petcore_settings_search.py`、`test_petcore_music_audio_device.py`、
  `test_petcore_asr.py`、`test_petcore_ai_persona.py`、`test_petcore_sessions.py`、
  `test_petcore_history_buckets.py`、`test_petcore_self_talk_daily.py`、
  `test_petcore_stream_mode.py`、`test_petcore_capture_probe.py`、
  `test_petcore_dsh.py`、`test_petcore_menu_layout.py`、`test_petcore_extensions_nav.py`。

**未验证 / 风险**

- DSH 桌面端本机未运行：审批/超时/单连接只经 fake HTTP/SSE 与静态审计；
  真机双向仍需用户环境复测。
- OBS/直播姬未安装：色键窗口只做了 GDI 读回与 exstyle 探针，未做真实 OBS 抓屏；
  OBS 端需选「Windows 10 (1903 及以上)」并加色度键滤镜。
- ASR 真实麦克风只验证设备枚举与替身 partial；未把真实语音内容写入日志或报告。
- 音频设备插拔只经 fake COM 测试与默认端点比较；未做真实耳机插拔。
- 安装包构建与安装向导交互在下一节/PR 报告记录。

**复审修正（同日）**：独立只读复审发现 2 高 / 7 中 / 5 低，逐条修正：
设置页 `confirm_save` 先关 keycolor 再关 mode；运行期色键切换显式重建 HWND 并在
`apply_stream_window(keycolor=True)` 清 `WS_EX_LAYERED`（气泡 show 后同步宿主样式，
真机复测 layered=false / bitblt=1.0 / exstyle=0x8）；手选音频设备回退标志保持到
30s 检查；ASR 间隔改为识别返回后再计时；识别诊断传手选设备；DSH 历史回放清
`_approvals`、hub 回放连接状态、审批按钮 RuntimeError 保护；p12 hub 插到最靠前
AI action 原位置；会话流式守卫 `stream_session_id` 防迟到 done 写进新会话；人格卡
整窗保存自动落卡；捕获自检移 QThreadPool。最终全量 **2614 passed, 1 skipped**。

## L142 — 2026-10-31 — 反馈批次 2 安装包（0.2.0）构建与实机冒烟

**主题**：批次 2 全部代码/文档后的最终安装包。构建输出隔离在
`rel-feedback2-2026-10-31`（`rel-*/` 已被 `.gitignore` 忽略，不进版本库）。

**命令**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 \
  -Clean -Installer -OutputRoot rel-feedback2-2026-10-31
```

**产物**

- `rel-feedback2-2026-10-31/dsh-pet-core-setup.exe`：305,200,979 字节；
  SHA256 `b2ae9d148423df8339f1853d6fc9189652185579bc3a0363afef943e472d1c67`；
  ProductVersion 0.2.0，未签名（本机 SAC 关闭，可直接运行）。
- 同目录 onedir `dsh-pet-core/dsh-pet-core.exe`：15,727,438 字节。
- 随包内置特性含新增 `petcore/builtin/features/fun.self-talk/host/daily.py`
  （打包后实际路径已确认）。

**构建门**

- `verify presentmon`：文件存在、大小 980,320、sha256
  `b2a706bc6ad475749e3b7e3409263aa1e6906d45bdcf993f6dbc0f660188f1af`、x86-64 通过。
- `smoke --check --strict`：`menu_template=json`、`characters=1`、
  `builtin_images=24`、`strict=True`，`strict.problems=[]`。
- Inno Setup `Successful compile (120.969 sec)`，输出 setup。

**打包产物实机冒烟**

- 临时数据根 `%TEMP%\petcore-pkgprobe-*` 写入 `stream_capture_mode=true`、
  `stream_capture_keycolor=true`，启动 onedir exe（`--instance pkgprobe1031`）。
- 枚举到 `dsh-pet core #0`；`capture_probe.probe_window`：
  `exstyle=8`（仅 TOPMOST）、`toolwindow=false`、`noactivate=false`、
  `layered=false`、`printwindow=1.0`、`bitblt=1.0`。
- 日志只有 `starting petcore 0.2.0`，无 traceback；测完删除临时数据根。

**未验证 / 风险**

- 安装向导 GUI 交互（目录页、扩展勾选、卸载器）未在用户机器上逐页点击；
  setup 只验证了编译产物与 onedir 冒烟。
- OBS/直播姬、DSH 桌面端、真实麦克风内容仍未真机验证（见 L141 / PR 报告）。

## L143 — 2026-10-31 — 市场分段下载（多连接 Range + 镜像竞速 + 进度条）

**主题**：PCL2 式的市场下载——多连接 Range、每段续传、镜像竞速、取消，
设置页给 QProgressBar + 速度/ETA/续传/连接数。无新依赖（`ThreadPoolExecutor` + 标准库）。

**改动文件**（`git diff --numstat` + 新增文件行数）

| 文件 | 增/删 | 说明 |
|---|---|---|
| `petcore/net/ranged.py`（新） | +463 | 纯引擎：`plan_segments` / `should_segment` / 侧车 `.segments.json` / 每段续传 / 按序装配 / 取消 / 进度；不 import urllib、不碰 Qt |
| `petcore/contracts/http.py` | +22 | `TransferSpec` 增加 `download_connections=1`、`mirror_policy="auto"`、`artifact_name=""`，校验连接数/策略/文件名（不许路径分隔符） |
| `petcore/net/market.py` | +344 | `download_segmented`（`bytes=0-0` 预检 → 206 严格校验 `Content-Range`、拒绝非 identity 的 `Content-Encoding`、`Accept-Encoding: identity`）、`probe_source`/`probe_sources`/`rank_sources`（TTFB 竞速）、`HttpFetcher.rank_sources` |
| `petcore/net/market_transport.py` | +134/-18 | 单 URL 传输拆成 `_transfer_one`：值得切段就分段，200/太小回退单流**一次**；多 URL spec 按 ordered/race 排序后逐个回退；`artifact_name` 决定落盘名；`_monotonic_progress` 保证 done 不回退 |
| `petcore/market/download.py` | +134/-13 | `download_artifact(connections=, mirror_policy=)`；竞速把最快镜像排第一（只认索引里的 URL）；分段分支直写稳定 `<id>-<version>.zip.part`，跳过整包复制到 staging；新增 `resumable_bytes()` |
| `petcore/market/install.py` | +11 | `install_package(connections=, mirror_policy=)`；`InstallOutcome.resumed_from/connections` |
| `petcore/market/cli.py` | +16 | `petcore market install/update` 读 `market_download_connections` / `market_download_sources` |
| `petcore/ui/settings/page_market.py` | +231/-8 | `QProgressBar` + 「已下载/总量 · 速度 · 剩余 · 续传 · N 连接」行；`_InstallJob.progress` 信号节流 10 Hz；新增「取消」按钮（`cancel_button`）与取消收尾 |
| `tests/test_petcore_market_ui.py` | +125 | 进度条显示/收起、取消按钮、进度文案 |
| `tests/test_petcore_net_ranged.py`（新） | +312 | 引擎：切段、续传偏移、换源整段重下、取消保状态、装配清理、短段报错 |
| `tests/test_petcore_net_ranged_http.py`（新） | +525 | loopback：206 校验、`Content-Encoding` 拒绝、200 回退一次且进度不倒退、429、取消可续传、竞速排序、小文件不预检 |
| `tests/test_petcore_market_download_segmented.py`（新） | +452 | 编排：稳定 `.part`、无 staging 复制、HTTP 分段/续传、ordered/race 回退、`rank_sources` 只认索引 URL |

**行为与口径**

- 默认 4 连接（`market_download_connections`，1 = 旧单流），`market_download_sources`
  `auto`（多源才竞速）/`ordered`/`race`。`should_segment` = ≥4 MiB 且连接数 > 1。
- 分段计划：段长上限 8 MiB，并按连接数保证「每连接至少一段」（5 MiB / 4 连接 = 4 段）。
  每段 `bytes=<start>-<stop-1>`，206 必须逐字段等于请求（start/end/total），否则 protocol 错误。
- 侧车 `<part>.segments.json` 记 size/sha256/segment_bytes/connections 与每段 `{bytes,url}`；
  `url` 只存**索引地址**（跳转后的签名 CDN 地址不落盘），换了来源的段整段重下。
- 200（服务端忽略 Range）→ 中止分段、回退单流**一次**，200 的正文绝不写进段文件；
  429/`Retry-After` 直接抛 `RateLimitError`（不换路重试）。单流成功后清掉段文件与侧车。
- 取消：每 256 KiB 检查一次，`finally` 收口所有 worker/文件后才装配；取消保留段文件，
  `.part` 不出现；成功装配后段文件与侧车全删（安装目录里只剩最终 zip）。
- 进度：`total` 恒为索引大小、`done` 单调（跨「分段→单流回退」也不回退）、末值
  `(total,total)`；工作线程只发信号，GUI 线程刷新控件。

**性能（实测，`.scratch/bench_ranged_download.py`）**

本机 loopback `ThreadingHTTPServer`，96 MiB，每连接限速 10 MiB/s，3 采样（下表为最终
代码的一次完整复跑，与前一版实现的两次结果相差 <2%）：

| 方案 | 墙钟（s，3 次） | 中位吞吐 |
|---|---|---|
| 单流 | 10.326 / 10.324 / 10.295 | 9.30 MiB/s |
| 4 连接 | 2.940 / 2.912 / 2.872 | 32.96 MiB/s（**3.54x**） |

- 200-only 服务端：2 次请求（预检 + 单流），字节完整，无 `.seg*` 残留，0.393 s / 8 MiB。
- 取消延迟（限速 4 MiB/s，4 连接）：0.056 / 0.066 / 0.066 s，中位 66 ms。
- 环境：Windows 11 26200、Python 3.12.10、16 逻辑核；本机 SAC 已关，未做公网测速。

**验证**

```bash
QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest \
  tests/test_petcore_net_ranged.py tests/test_petcore_net_ranged_http.py \
  tests/test_petcore_market_download_segmented.py tests/test_petcore_market_install.py \
  tests/test_petcore_market_net.py tests/test_petcore_market_hardening.py \
  tests/test_petcore_market_transport_security.py tests/test_petcore_http_safety.py -q
# 132 passed（含 200-midway 回退、单调进度、SHA 失败清理、安装接线）

QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest \
  tests/test_petcore_distribution_contracts.py tests/test_petcore_market_ui.py \
  tests/test_petcore_market_cli.py tests/test_petcore_market_source.py \
  tests/test_petcore_market_model.py tests/test_petcore_update.py \
  tests/test_petcore_architecture.py tests/test_petcore_docs.py \
  tests/test_petcore_settings_coverage.py tests/test_petcore_settings.py \
  tests/test_petcore_settings_search.py -q
# 130 passed

.venv/Scripts/ruff check <全部改动文件>   # All checks passed
# 注：全仓 ruff 另有 1 个不属于本改动的 F841（petcore/interop/memory.py:496）
```

**未验证 / 风险**

- 公网镜像（GitHub Release → objects.githubusercontent.com 的签名跳转）只做了逐跳
  校验逻辑与 loopback 覆盖，未在真实 GitHub 上下载过 96 MiB 大包；真实链路的
  连接数收益取决于镜像是否真的并行限速，本机数据来自限速 loopback。
- 同一包**并发安装**未加锁：两个进程/任务同时写同一个 `.part` 与段文件会互相踩。
  现有入口（设置页 `_busy`、CLI 串行）不会并发，但这是隐含前提。
- 磁盘占用：分段时峰值 ≈ 整包 + 一段（装配边追加边删段）；取消后段文件保留到下次
  续传或校验失败被清理。
- 代理路由：段请求一律 `pollute=False`，沿用系统代理（不回写进程级「固定直连」）；
  一次下载内不换路由（换路由只发生在镜像之间）。
- 改连接数不会作废旧进度：引擎沿用侧车里的 segment_bytes/connections 计划。
- `docs/PETCORE-MARKET.md` §5 仍写「逐 URL 下载到 …zip.part」，未补分段一节（本轮
  未改市场文档，避免与并行工作流冲突）——待补：分段/竞速/取消语义与两个配置键。

## L144 — 2026-10-31 — 音频输出设备（core 基础设置 + 热插拔 + 不回退）

**改动文件**：`petcore/media/audio_output.py`（新，约 250 行）、`petcore/media/sound.py`（+83/−9）、
`petcore/ui/ports.py`（+86/−2）、`petcore/ui/app.py`（+60）、`petcore/ui/pet_window.py`（+4/−1）、
`petcore/ui/settings/page_voice.py`（+117）、`petcore/ui/settings/page_interaction.py`（+4/−1）、
`petcore/config.py`（+88/−16，含本批其它键）、`tests/test_petcore_audio_output.py`（新，12 测试）。

**行为**：新增全局键 `audio_output_device` / `audio_output_device_name`；空 = 跟随系统默认，
手动设备存在 = 所有播放器用它，手动设备不存在 = 静音且**不回退默认设备**。
`AudioOutputRouter` 用 `QMediaDevices.audioOutputsChanged` 热插拔重解析；`SoundPlayer` 在路由
变化时停播、清空 `QSoundEffect`/`QMediaPlayer` 两套缓存并按已预热路径重建；`AudioAdapter`
在 `play_tracked()` 前 `QAudioOutput.setDevice()`；TTS/点击音效/报时/Agent 提示音共用同一路由。
设置页「语音」顶部新增「音频输出」卡片（跟随默认 + 设备列表 + 刷新 + 不可用状态）；
无 QtMultimedia/无 QApplication 时 `mode=unavailable`，行为与旧版逐位一致。

**实测**：`QMediaDevices.audioOutputs()` 冷 78ms / 暖 <0.001ms；`QSoundEffect` 真机
`audioDevice().id()` 与 `AudioOutputRouter.route().device_id` 完全一致；`AudioAdapter` 真机
`QMediaOutput.device()` 一致且 0.3s 静音 wav 播完；本机只有一只输出设备，多设备拔插由假设备测试覆盖。

**验证**：`tests/test_petcore_audio_output.py` 12 passed；`settings_voice/click_sound/speech/live_settings`
57 passed；`settings_search/settings` 51 passed；ruff clean。

**未验证 / 风险**：真实多设备/蓝牙重配对只做了 Qt 对象级验证；SAC 关闭下未跑打包产物音频。

## L145 — 2026-10-31 — 每日一句：随包 1200 句 + 每天抽 12 句 + 设置预览

**改动文件**：`petcore/builtin/features/fun.self-talk/daily_lines.json`（新，1200 条/1200 唯一）、
`host/daily_pool.py`（新，117 行）、`host/daily.py`（+44/−7）、`host/factory.py`（+302/−90）、
`mod.json` 1.2.0、`scripts/generate_daily_lines.py`（新，608 行）、`petcore/cli.py`（+44/−2）、
`scripts/build_petcore.ps1`（+6/−2）、4 个测试文件（+547/−18）。

**行为**：`self_talk_daily_texts` 默认改为 `[]`（= 内置池）；旧默认 12 句在 normalize 中识别为
「未自定义」并迁到 `[]`，真改过任一句则保留。每天按 `(day, slot)` 确定性抽 `self_talk_daily_count`
（1–24，默认 12）句；每次自语只显示当天下一句，气泡真的显示成功才推进 `daily.json` 的 `index`；
当天抽完回退普通自语。设置页改为圆角编号列表预览 + 句数 + 「明天再看」+ 可折叠自定义台词；
「试听连说」改走 `presentation.say_sequence`，预览 salt 与运行时同 slot。
`--check --strict` 新增 `self_talk_daily`（缺文件/少于 1000 条直接红），构建脚本同步断言。

**性能（实测）**：冷加载池 0.71ms、缓存 0.19ms、抽 12 句 0.31ms、读状态 0.09ms、
写状态 1.48ms、预览渲染 0.68ms（12）/0.81ms（24）、页面构造 4.9ms；每个自语 tick 额外约
0.6ms（20–60s 一次），每个每日句一次 1.5ms 原子写；无新线程/定时器/网络。

**验证**：`self_talk_daily/self_talk/settings_search/cli` 60 passed；settings/mod/architecture
邻域 156+167+13+46 passed；`--check --strict` 报 `count=1200, unique=1200`；ruff clean。
设置页离屏截图 `.scratch/daily/self_talk_page.png`。

**未验证 / 风险**：池是模板合成，个别句子略公式化，发布前值得人工过一遍；未在真机桌宠上连续跑满一天。

## L146 — 2026-10-31 — 会话 schema 2 + 通道路由 + 分层人格记忆

**改动文件**：`petcore/chat/session_store.py`（+183/−24）、`petcore/ui/chat/controller.py`（+301/−5）、
`petcore/ui/chat/window.py`（+76/−37）、`petcore/contracts/chat.py`（+30）、`petcore/contracts/host.py`（+60）、
`petcore/interop/{__init__,memory,messages,persona}.py`（新，约 700 行）、`petcore/ui/memory_service.py`（新，约 230 行）、
`examples/petcore-mods/ai.chat/host/runtime.py`（+43/−8）、`host/settings_page.py`（+88/−1）、
`tests/test_petcore_interop_memory.py`、`test_petcore_memory_service.py`、`test_petcore_sessions.py`（+56）、
`test_petcore_chat_ui.py`（+61/−3）。

**行为**：`ChatSession` 增加 `channel(ai|dsh|qq)/conversation_id/created_at`，消息增加
`id/ts/channel/sender/external_id/meta`；schema 1→2 幂等迁移，首次写回前留 `<file>.pre-v2`。
`SessionStore` 支持 `list_sessions(channel=)`、`find_by_conversation`、`ensure_conversation`、
`append(external_id=)` 去重。`ChatPort` 增加 `register_channel/open_channel/ingest/messages`；
侧栏改成「AI 对话 / DSH 对话 / QQ 消息」三个可折叠分组，组内仍按日期分节。
新增 `MemoryStore`：append-only `inbox.jsonl` + 单写者 `card.json` + `prompt-<scope>.md`；
重要度/情绪/清晰度/衰减/pin/容量压缩/分区预算渲染全部纯函数；旧
`feature-data/ai.chat/memory/*.jsonl` 一次性导入并保留原文件；`MemoryService` 启动 + 每 10 分钟维护，
`MemoryPort` 接到 `ai.chat`（无端口时回退旧 JSONL）。AI/DSH/QQ 消息统一进 inbox。

**验证**：`interop_memory/memory_service/sessions/chat_ui` 共 74 passed；`ai_memory/ai_mod` 56 passed；
`--check --strict` 通过；ruff clean。

**未验证 / 风险**：DSH/QQ 自动入库只在假端口/假事件下验证；旧记忆导入后的检索质量未做人工抽样评估。

## L147 — 2026-10-31 — DSH v2：单插件合并 + SSE 重放 + 审批闭环 + 历史过滤

**改动文件**：`integrations/dsh-pet-bridge/{index.js,channel.js,package.json,cordis.patch.yml,verify_import.mjs}`
（channel.js 由旧 `dsh-pet-channel` 并入；package 2.0.0）、`petcore/platform/dsh_install.py`（+~20）、
`petcore/net/dsh.py`（+~90）、`petcore/ui/chat/dsh_controller.py`（+49/−9）、`dsh_view.py`（+61/−1）、
`tests/test_petcore_dsh.py`（+~40）、`tests/test_bridge_manifest.js`、`test_bridge_instance_scope.js`、
`.github/workflows/pr-test.yml`（移除已删 channel 的 verify 行）、`packaging/petcore.iss`（见 L148）。

**行为**：一个 Cordis 进程同时写脱敏状态 JSONL 与 HTTP+SSE；保留 `/pet/ping/prompt/events/history/answer/cancel`，
新增 `/pet/sessions|/pet/new|/pet/approvals`；SSE 增加 `id:`/`since`/`Last-Event-ID` 512 帧重放、
`bootId`、`turnId/step/toolCallId`；历史默认过滤 `source.kind=plugin` 与内部审批 follow-up，
返回 reasoning/activity/ts；`/pet/prompt` 接受 `{context:{memory,persona}}` 作为内部 system 注入；
审批 grant 绑定 `(tool, argsHash)`，过期/未知返回 410 expired；cancel 清空排队 prompt + pending。
安装器只装 bridge，并从 profile 移除旧 `dsh-pet-channel`（旧目录保留）。宠物侧 `DshHub` 维护
`cursor/bootId` 重连重放，DSH 帧持久化到 `channel=dsh` 会话；DshView 显示本地历史并注入记忆上下文。

**验证**：`node --test tests/test_bridge_*.js` 44 passed；`verify_import.mjs` 通过；
`tests/test_petcore_dsh.py` 14 passed；`--check --strict` 通过。

**未验证 / 风险**：本机没有 DSH 桌面端，v2 的 `sessionQuery.observeSession`/审批/`/pet/new` 真机未验证；
真机失败先取 `%APPDATA%\dsh-pet-bridge\pet-channel.json` 与 DSH 日志。

## L148 — 2026-10-31 — QQ OneBot Beta + WebhookPort + 联网工具增强

**改动文件**：`petcore/net/webhook.py`（新，约 190 行）、`petcore/contracts/host.py`（WebhookPort/MemoryPort）、
`petcore/ui/ports.py`（CoreWebhookPort）、`examples/petcore-mods/im.qq/{mod.json,host/__init__,runtime,settings_page}.py`
（新，约 700 行）、`packaging/petcore.iss`（mod_qq 默认不勾选 + `.trusted`）、
`petcore/net/websearch.py`（search_many + article/main 正文抽取 + 标题/描述/发布时间）、
`petcore/api/chat.py`（多引擎/正文上限）、`petcore/contracts/api.py`（engines/page_chars）、
`examples/petcore-mods/ai.chat/host/{runtime,settings_page}.py`、`tests/test_petcore_webhook.py`、
`test_petcore_qq_mod.py`、`test_petcore_websearch.py`。

**行为**：`WebhookPort` 只绑 127.0.0.1、token 必填 + 常量时间比较、1MiB body 上限；
`im.qq` 用 OneBot v11 HTTP：入站 POST 事件 → 白名单/去重/CQ 解析 → `channel=qq` 会话 + 气泡，
出站 `send_private_msg/send_group_msg`；回复模式 `off/notify/ai`（AI 用现有服务 + 记忆 + 人设，
`dsh` 自动回复留到下一版）；token 只进钥匙串。联网检索支持多引擎扇出、URL 去重、
`ai_web_search_max_sources/page_chars` 设置，readability 式正文抽取（article/main、去 nav/aside/script）。
`im.qq` 默认关闭、安装器默认不勾选。

**验证**：`webhook` 3 passed；`qq_mod` 3 passed；`websearch` 14 passed；`ai_mod/ai_memory` 68 passed；
`--check --strict` 通过；ruff clean。

**未验证 / 风险**：本机没有 QQ 网关/账号，真机未联调；QQ 群消息只按白名单接收，空白名单 = 全忽略；
QQ `dsh` 自动回复尚未接线；Webhook token 由运行时生成，设置页可查看/复制/生成（生成后需重启桌宠生效）。

## L149 — 2026-10-31 — 反馈批次 3 安装包（0.3.0）构建与实机冒烟

**产物**：`rel-interop-2026-10-31c/dsh-pet-core-setup.exe`，305,360,147 B，
SHA-256 `0d6b52d1553c0918d0cd71228b438219facf411a3a3595ab63c4c215bf5dd724`；
同目录 `dsh-pet-core/dsh-pet-core.exe` 15,830,519 B。ProductVersion 0.3.0，未签名；
本机 SAC 已关闭，可直接运行。

**构建门**：`pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot rel-interop-2026-10-31c`
→ PyInstaller onedir + Inno `Successful compile (117.984 sec)`；`check.json` 的
`strict.problems=[]`、`self_talk_daily.count=1200/unique=1200`、`version=0.3.0`。
setup 内 `im.qq` 默认不勾选（`mod_qq`）、勾选才写 `{app}\mods\im.qq` + `.trusted`。

**冒烟**：用 `Start-Process -Wait` 跑打包 exe `--check --strict --out check-built.json`
→ `exit=0`，同样 `strict=[] / daily=1200/1200 / version=0.3.0`；
再用 `--root .scratch\run-interop-c` 启动打包 onedir，8 秒后进程存活、窗口标题
`dsh-pet-core`（真实 GUI 子系统，非源码树）。

**验证**：`QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py -q` → **2729 passed, 1 skipped**
（最终代码；含 4 个新测试域）；`ruff check pet/ tests/ petcore/ examples/petcore-mods/` 通过；
`node --test tests/test_bridge_*.js` 44 passed + `verify_import.mjs` 通过。

**未验证**：DSH 桌面端、QQ 网关真机；安装向导逐页交互；真实多音频设备/蓝牙重配对。

## L150 — 2026-10-31 — DSH v2 真机联调：升级迁移 / 历史过滤 / 审批指纹 / pet_control

**现场**：`D:\APP\DSH\DeepSeek Harness.exe`（外壳 44.7.0，`runtime.json` 的
`desktopVersion=0.2.0-rc.2`），profile `desktop`。联调前跑的是旧
`dsh-pet-channel` v0.1.0（`/pet/ping` 实证），`node_modules/@dsh-pet/bridge`
仍指向旧仓库构建目录。

**改了什么**（`git diff --numstat`）：

| 文件 | 增删 | 改动 |
|---|---|---|
| `petcore/platform/dsh_install.py` | +155 / −3 | 升级迁移三件事：①已有 junction/symlink 指向旧目录时重指向本地插件目录；②从 profile 的 `cordis.patch.yml` 摘掉声明旧包名的 `insert` 项（只删命中项，其余字节原样）；③删掉 `node_modules/dsh-pet-channel` 旧链接。任一失败都不动真实目录。 |
| `integrations/dsh-pet-bridge/channel.js` | 新文件行数 1078（本轮改约 60 行） | ①`/pet/history` 只回放 `source.kind=user` 的 UserMessage；②审批指纹忽略 `description/timeout` 等说明字段；③`/pet/new` 清掉旧会话的待审批；④`pet_control` 改用标准 JSON Schema 注册；⑤`ping.commands` 报告真实注册状态。 |
| `tests/test_petcore_dsh.py` | +109 / −10 | 新增：旧 patch 条目被摘除、旧 junction 被重指向、旧 channel 链接被清。 |
| `tests/test_bridge_approval_fingerprint.js` | 新增 51 行 | 审批指纹在「只改 description」时不变、命令变化时变；注入上下文不算真人发言。 |

**真机实测的问题与修复**：

1. **升级迁移缺口**：旧 profile 同时有 `bundles/dependencies` 里的
   `dsh-pet-channel`、`cordis.patch.yml` 里的显式 `insert` 条目、以及
   `node_modules/@dsh-pet/bridge` 指向旧构建的 junction。只改 `package.json`
   会让旧通道继续被 DSH 加载并抢 6791；旧 junction 还会让新代码永远不生效。
   安装器现在三处一起迁移，实测安装后 `bundles` 只剩 `@dsh-pet/bridge`，
   patch 里的 `pet-channel` 条目消失，junction 指向
   `~/.dsh/local-plugins/dsh-pet-bridge`，旧链接已删。
2. **历史污染**：DSH 每轮写多条 `UserMessage`，`source.kind` 为
   `runtime-context / skill-catalog / time-context / plugin`。旧逻辑只过滤
   `plugin`，桌宠把整段技能目录当用户发言。实测首会话：真人 4 条共 325 字符，
   注入 3 条共 **10,292 字符**（技能目录单条 9,314）。改为只放行
   `kind=user`（缺失也算真人，兼容旧版本）后，`/pet/history` 只剩真实对话。
3. **审批无限重问**：DSH 在同意后的续跑里把 `description` 从
   "Run user-supplied…" 改成 "Retry approved…"；旧指纹对整段参数 JSON 求
   SHA-1，通行证永远匹配不上。实测旧行为：点一次同意后立刻出现第二张卡
   （`pending=1`），命令仍未执行。现在指纹只取动作参数（排序键、忽略
   `description/justification/explanation/reason/timeout/timeout_ms`），
   实测允许后 0 张新卡，续跑轮真实执行 `Remove-Item`（路径不存在 → 预期报错）。
4. **pet_control 静默消失**：插件经 `~/.dsh/local-plugins` 链接加载，
   `import('@deepseek-ai/dsh-tools')` 解析不到（包在 profile/node_modules），
   退回裸定义后 `output.schema` 用了作者简写 `required: true`，
   `tools.register()` 判非法并抛错，工具从未注册；`ping.commands` 却恒为
   `true`。问模型「有没有 pet_control」得到「没有」。改用标准 JSON Schema + 
   `required: [...]` 后，模型实际调用 `pet_control`，命令写进
   `%APPDATA%/dsh-pet-bridge/dsh-petcmd-<pid>.jsonl`（`text="DSH 已连接"`）。
5. **换会话遗留审批**：`/pet/new` 归档旧会话但不收旧卡，旧卡会留 10 分钟。
   现在换会话时与 `cancel` 共用清卡逻辑，实测新会话后 `approvals=[]`，
   旧卡收到 `approval-resolved(cancelled=true)`。

**验证**：

- `QT_QPA_PLATFORM=offscreen pytest tests/test_petcore_*.py -q` →
  **2731 passed, 1 skipped in 192.44s**（新增 2 个安装器回归）。
- 文档/架构门：`test_petcore_docs + test_pr_report_discipline +
  test_petcore_architecture + test_architecture + test_ci_workflows` → **429 passed**。
- `node --test tests/test_bridge_*.js` → **48 passed**（原 44 + 新 4）；
  `node integrations/dsh-pet-bridge/verify_import.mjs` → 通过。
- `ruff check petcore/ tests/ integrations/` → 通过。
- 真机：`/pet/ping` → `version=2.0.0 / bootId=49385d98… / commands=true`；
  prompt→`user/turn-start/step/assistant/turn-end/idle`；记忆注入
  （`context.memory=主人喜欢蓝色`）回答「蓝色，绿色。」且注入正文不出现在
  history；`cancel` → `turn-end(reason=unknown)+idle`；`/pet/new` → 旧会话
  `archived`、新会话 `history=[]`。
- 真实 UI（独立 `ChatWindow` + `DshHub` + `DshClient`）：界面发送消息并渲染
  回答；审批卡显示「需要你确认：要跑一下 pwsh」，点「允许」后卡片消失、
  头部转「DSH 正在执行…」、续跑命令执行完成，界面全程可响应（无卡死）。

**产物**：`rel-dsh-real-2026-10-31/dsh-pet-core-setup.exe`，301,117,166 B，
SHA-256 `8a37990024d068af084d8f94caad5b86da8c1fa637fa8f69bf9abe6e07cb3b92`；
onedir `dsh-pet-core/dsh-pet-core.exe` 15,834,270 B。构建脚本冒烟
`--check --strict` → `strict.problems=[] / daily=1200/1200 / version=0.3.0`；
Inno `Successful compile (100.969 sec)`；包内
`_internal/integrations/dsh-pet-bridge/channel.js` 已含 `approvalFingerprint`。
打包 onedir 真机启动 10 秒后进程存活、窗口 `dsh-pet-core`、`Responding=True`。

**未验证 / 边界**：`askApproval=true` 只在 pwsh 上实测；文件写入类工具未实测。
联调时发现桌宠窗口在光标位于角色上时带 `WS_EX_TRANSPARENT`（逐像素穿透轮询
判定为透明），导致外部自动化点不到角色——疑似混合 DPI 下 `mapFromGlobal`
与 `is_transparent_at` 的坐标口径问题，本轮未复现/未修，留作后续排查。

## L151 — 2026-11-01 — 聊天/DSH 视图、审批投递与网易云识别（用户反馈批次 4）

**主题**：用户报了 7 条现场问题：DSH 文本右侧被裁、窗口右下角圆角失败、工具过程/思考要折叠、
DSH→AI 切换卡顿、关掉 DSH 仍停在 DSH、执行测试指令没有审批卡、网易云识别不到。
全部先取证再改；其中「审批卡没弹」在生产数据里被证明是**桥侧正常、桌宠侧丢了事件**
（DSH 会话记录：00:34:43 `pending:1`，00:44:43 超时作废）。

**行为变化**

1. **审批投递（`dsh_controller.py` / `dsh_view.py` / `controller.py`）**
   - `DshHub` 自己记 `approval-request`（`pending_approvals()`），与视图是否存在无关；
     `chat_dsh_mode` 打开 + 窗口存在时 `acquire_persistent()` 常驻订阅，视图
     `acquire/release` 只算引用计数（原来视图不可见就 `stop()`，AI 视图收不到审批）。
   - 审批到达：`presentation_port.for_slot(slot).say(force=True)` 冒泡 + 切到 DSH 视图 +
     显示窗口；历史回放后从 Hub 补画仍挂着的卡（桥不会在 `/pet/history` 重放审批帧）。
   - `DshController.stop()` 不再在 GUI 线程 `close_active()`：置事件 + daemon 线程关流。
     实测（fake client 的 `close_active` 睡 1.0s）：`set_view("ai")` **0.0ms**，旧实现等满 1s。
   - 桥接 `sameCommandFamily()`：同意后 DSH 会重发同一条命令并**追加**
     `; "exit=$LASTEXITCODE"`，只比 argsHash 会再弹一张卡（真机模型原话「这是第四次」）。
     现在「已批准命令 + 非危险装饰」直接放行，追加段含危险动词仍重新审批，grant 保留到
     `grantMinutes`。
2. **DSH 视图排版（`dsh_view.py`）**
   - 新增 `_WrapLabel`（`minimumSizeHint` 宽=0 + `QSizePolicy.Ignored`）：一条含 64 位哈希
     /长路径的 tool-call 曾把 `timeline.minimumSizeHint()` 抬到 **1186px**，而横向滚动条
     是关掉的 → 每行右侧永久裁掉 **450px**（560 宽窗口 612px）。实测现在
     `timeline == viewport == 706`、`horizontalScrollBar().maximum() == 0`。
   - assistant 行改走 `markdown_to_html`（与 AI 气泡同一套）；新增折叠思考行
     （`▸ 已思考 N 字`）与折叠工具卡（`▸ pwsh · 完成`，失败自动展开并染红）。
   - 视口 resize 触发 `_reflow()`：折行标签按新宽度重排（窗口 960→620 时行高实测增加）。
3. **窗口（`window.py` / `styles.py` / `icons.py`）**
   - 圆角：`#chat-view-stack` / `#chat-ai-view` / `#dsh-view` / `#dsh-header` /
     `#dsh-composer` 全部改透明，白底只由 `phone_shell` 画；`phone_shell` 另加圆角 mask
     兜底。实测根因是方白子控件盖住 4 个角（右下角 30 个不透明白像素），`paintEvent`
     半径 20 与 QSS 14 也不一致，统一为 14。
   - 最大化：新增按钮 + `changeEvent` → `_sync_maximized()`（外环 0 / 圆角 0 / 缩放边停用）；
     最大化期间 `position_near_pet()`、`_edge_at()`、标题栏拖动都直接 return
     （实测 `move()/setGeometry()` 会静默取消最大化并吃掉还原尺寸）；上限 1600×1200 → 3840×2160。
4. **侧栏（`window.py` / `controller.py` / `config.py`）**
   - 新增全局键 `chat_dsh_mode`（默认 False，三处登记）：关着时侧栏不出现「DSH 对话」组；
     打开时 DSH 会话仍在，关掉只隐藏不删除。
   - 渠道组头 11px/600、日期组头 10px/400（与会话标题分层）。
   - `view_changed` → `_on_view_changed`：切视图必须切会话通道。原来只换栈页，
     `state.session` 仍是 DSH，关掉 DSH 后 AI 输入框照样发给 DSH。
5. **音乐（`media.music`）**
   - `sampling._SourceWorker`：audio/windows 两源各一条常驻线程 + 单槽请求，8s 预算，
     超时后 **15s 降级窗**（卡住那次返回即解除）。原来音频会话的 5 处同步 COM 一卡，
     设置页「正在采样…」永久转圈、按钮永久 disabled。
   - `Sample` 新增 `audio_error/window_error`；`diagnostics.render` 增加超时行与「候选清单」，
     `app_id` 过 basename（不再把安装路径/用户名带进可复制文本）。
   - `SmtcReader.reset()`：每次点「检测」先清降级状态（原来两次卡死退役后永远「已停止重试」）。
   - `now_playing.normalized_app_id` 取 basename（修「只识别指定播放器」时路径形 app_id 被整条滤掉）。
   - `title_clean`：网易云标题 `歌名 - 歌手 - 网易云音乐` 按 `%title% - %artist%` 切；
     标题就是播放器名时判空闲（不再把「网易云音乐」当一首歌）。
6. **桥接（`channel.js`）**：`assistant/message` 帧带 `reasoning`（原来直接丢），供思考行。

**改动文件（`git diff --numstat`，仅本批）**

| 文件 | +/- |
|---|---|
| `petcore/ui/chat/controller.py` | +447/−7（本批约 +120；其余为前批未提交） |
| `petcore/ui/chat/dsh_controller.py` | +170/−25 |
| `petcore/ui/chat/dsh_view.py` | +293/−49 |
| `petcore/ui/chat/window.py` | +246/−46 |
| `petcore/ui/chat/styles.py` | +24/−7 |
| `petcore/ui/chat/icons.py` | +5/−0 |
| `petcore/config.py` | 本批 +3（其余为前批） |
| `integrations/dsh-pet-bridge/channel.js` | 本批约 +75/−45（新文件，1129 行） |
| `examples/petcore-mods/media.music/host/sampling.py` | +165/−5 |
| `.../settings_page.py` | +78/−20 |
| `.../diagnostics.py` | +66/−2 |
| `.../now_playing.py` | +23/−3 |
| `.../title_clean.py` | +23/−7 |
| `tests/test_petcore_chat_dsh_ui.py`（新） | 303 行 |
| `tests/test_petcore_chat_ui.py` | +156/−3 |
| `tests/test_petcore_dsh.py` | +211/−10 |
| `tests/test_petcore_music_bounded_diagnostics.py`（新） | 262 行 |
| `tests/test_bridge_reasoning_frames.js`（新） | 79 行 |
| `tests/test_bridge_approval_grant.js`（新） | 50 行 |

**验证**

- `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_petcore_*.py -q` →
  **2768 passed, 1 skipped in 234.99s**。
- `node --test tests/test_bridge_*.js` → **60 passed**（原 48 + reasoning 7 + grant 5）。
- `ruff check petcore/ tests/ integrations/ examples/` → 全绿。
- 实机（详见 `docs/PR-REPORT-CHAT-DSH-UX-2026-11-01.md`）：真实 DSH 44.7.0 + 真实
  `ChatWindow/ChatController`，停在 **AI 视图** 发「用 pwsh 执行 Remove-Item…」→
  7.6s 内气泡「需要你确认：要跑一下 pwsh」+ 自动切 DSH + 卡片出现；点「允许」→
  **4.0s** 续跑并真实执行（`[stderr] … 路径不存在 [exit code: 1]`），**没有第二张卡**。
- 网易云 3.1.42 本机实测：空闲时 `SMTC 非播放 / 音频 inactive` →「暂停」且曲目
  `《Love Song》—方大同`（标题切分生效）；媒体键播放后 `SMTC PLAYING / peak=0.65`
  →「在播 · 有音频证据」，采样 median 4.02–5.01ms、冷启动 181–192ms。

**未验证 / 风险**

- 自动切 DSH 视图会抢焦点（审批是 10 分钟过期的阻塞事件，判断为可接受）；
  若用户正在全屏游戏，气泡与窗口仍会出现。
- 审批 grant 在 `grantMinutes`（默认 5）内对「同一条命令 + 非危险装饰」不再询问；
  追加段里出现危险动词仍会重新审批（有单测钉住）。
- 桥接的 reasoning 帧要 DSH 重启后生效；本轮为验证重启过 DSH，随后关闭（开工前它未运行）。
- 最大化只做了 offscreen 几何断言，没有在真机上截图对比；圆角有像素级断言
  （壳内角 alpha=0、中心 alpha=255，素色与壁纸两种背景）。

**产物**：`rel-chat-ux-2026-11-01/dsh-pet-core-setup.exe`，301,134,920 B，SHA-256
`70ea1230efc90b727af031e918805d852cf1877d2058b8a9e2c2ccc522c58363`；onedir
`dsh-pet-core/dsh-pet-core.exe` 15,847,279 B。构建脚本冒烟 `--check --strict` →
`strict.problems=[] / daily=1200/1200 / version=0.3.0`；Inno `Successful compile (112.718 sec)`；
包内 `_internal/integrations/dsh-pet-bridge/channel.js` 含 `sameCommandFamily` 与
`reasoningOf`。打包 onedir 真机启动 10 秒：进程存活、窗口 `dsh-pet-core`、`Responding=True`。
安装包未签名（本机 SAC 已关时可直接运行；对外分发要换正式证书）。

## L152 — 2026-11-01 — 聊天/DSH 稳定性 + 启动/静息 CPU（用户反馈批次 5）

用户三条反馈：① 最大化按钮跑到标题左侧；② 审批卡弹出时桌宠卡死（Windows
`Application Hang 1002 / AppHangB1`，01:52:12）；③ 启动 CPU 冲到 9%、静息 2%。

**根因**

1. `ChatWindow.__init__` 创建了 `maximize_button` 却没 `addWidget` 进
   `title_layout`，裸子控件停在 (0,0)；用户截图红框即它。
2. 旧 `dsh.channel`（0.1.0，用户数据目录，未停用）在自己的 SSE 线程收到审批后
   直接 `chat.append(...)`：`ChatController.append` 首次调用会在**该后台线程**
   `_ensure → _create_window` 建整个 ChatWindow；同一路径还直接 `presentation.say`
   操作气泡、`notify` 调托盘。Qt 跨线程建窗/托盘气泡与 GUI 线程互锁 = AppHang。
   同时 DSH 审批路径在 GUI 线程整段重放最多 200 条历史 + 逐帧
   `store.save + _refresh_history`，放大卡死窗口。
3. 旧安装每次启动约 60s 后 `首跑供给完成 converted=2 ... deferred=24`：迁移
   2 个 `random/` 新素材（实测 34.1s + 29.4s = 63.5s / 67.2 CPU-s，平均 6.62%
   总 CPU、峰值 13.28%）；petcore 没有主分支的闲置降帧，静息 2% 是 48fps
   （`playback_speed=2.0`）待机解码 + 整窗缩放绘制。

**改动**

- `window.py`：最大化按钮插到 `minimize` 与 `close` 之间。
- `controller.py`：`append_received/open_received` 信号 + GUI 线程判定；DSH
  会话缓存 + 400ms 合并落盘 + 切会话/关闭前 flush；审批耗时打点。
- `app.py`：`_PresentationAdapter` 的 say/say_sequence/show_image/notify/
  play_event/play_animation/release_loop/hide 非 GUI 线程全部排队；`run()` 启动
  阶段耗时日志。
- `dsh_view.py`：历史 20 条/批重放，重放期间实时帧/审批帧延后按序落地。
- `provision.py`：Windows 上等系统连续空闲 60s（每 20s 查一次）才起手；日志
  写等待/开始（已空闲 N 秒）/elapsed。
- `pet/frameseq_clip.py` + `petcore/media/clip.py`：`set_frame_divisor`（跳帧 +
  间隔倍率）；`pet_window.py` 30s 无交互门控 + 交互立即恢复；`config.py` 新增
  `idle_low_fps_enabled`（本宠，默认 True，设置页「互动与物理 → 动画」）。
- 测试新增 `test_petcore_ports_thread.py`、`test_petcore_chat_dsh_persist.py`、
  `test_petcore_idle_fps.py`、`test_petcore_provision_idle.py`，扩
  `test_petcore_chat_dsh_ui.py` / `test_petcore_chat_ui.py` / `test_frameseq_clip.py`
  / `test_petcore_settings.py`；脚本 `scripts/bench_petcore_idle_cpu.py`。

**验证**

- 审批 A/B（真实 DSH 44.7.0 + 桥 v2.0.0 + 旧 `dsh.channel` 副本，`PET_FRAMESEQ=0`）：
  旧安装包审批后第 1 次采样即 `IsHungAppWindow`（HUNG=1）；新源码同流程 90 次采样
  全部响应（hung=0，进程存活），审批卡出现、answer `ok=True`。
- 静息 CPU（16 核，60s 窗口，`playback_speed=2.0`）：受控待机 1.736% → 0.873%
  （−49.7%）；默认权重 1.300% → 0.800%（−38.5%）。
- 启动：最小数据根各阶段 qapp 63–68ms / host 295–300ms / restore 361–403ms；
  带用户 legacy mod 824ms。两个待转 clip 63.5s / 67.2 CPU-s，与用户旧安装
  01:48:02→01:49:11 的 69s 窗口对齐；新逻辑在用户活跃时只等待不派生 ffmpeg。
- 聚焦测试 185 passed；全量 `tests/test_petcore_*.py` **2785 passed / 1 skipped in 232.08s**；
  ruff（含 scripts/）全绿；`node --test tests/test_bridge_*.js` 60 passed。

**未验证 / 风险**

- 闲置降帧默认开与主分支默认关相反（用户明确要求降静息）；设置页可关，阈值固定 30s。
- 供给等待只改起手时机；用户从不离开电脑时迁移会一直推迟（不影响播放）。
- 旧 `dsh.channel` 不自动停用（第三方数据 mod，已把端口做成线程安全；建议用户手动停用）。
- 旧包 WER 报告未等落盘（采样后进程被 kill）；以 `IsHungAppWindow` +
  `SendMessageTimeout` 为判据。
- 任务管理器功耗/电池未测；bench 数值受后台负载 ±0.1%。

**产物**：`rel-chat-fix-2026-11-01/dsh-pet-core-setup.exe`，301,146,242 B，SHA-256
`8b9535232528badeda98b920b0e95455909dbb0cb6ccc6eea4be95935b54c46a`（未签名）；
onedir exe 15,856,317 B；`check.json`：version 0.3.0 / menu_template=json /
strict.problems=[] / shenshen 106 动画（frameseq 23 + webm 83）/ daily 1200 / 配图 24/24；
Inno `Successful compile (117.859 sec)`；打包 onedir 真机 8 秒：窗口 `dsh-pet-core`、
`IsHungAppWindow=False`。

## L153 — 2026-11-01 — 对话窗深色模式 + `chat_view` 插件缝 + 网页 AI v2

用户两条诉求（外加一条文档要求）：① AI 对话窗要一个深色模式按钮；② 重写浏览器插件，
要 4.2.1 观众改版那种「网页版 AI 内嵌进对话窗 + 标题栏便携切换按钮」；③ 把 mod 制作
文档补到「能直接交给用户的 AI 照着写」。

**根因 / 设计**

1. 4.2.1 的网页嵌入走 **QtWebView + Edge WebView2**（`Qt6WebView.dll` 60 KB +
   `plugins/webview/qtwebview_webview2.dll` 130 KB，依赖面只有 Qt6Core/Qt6Gui）；
   QtWebEngine 是 203 MB 且导入 Qt6Qml/Qt6Quick——正好撞 `scripts/slim_bundle.py`
   的「删 Quick/QML + 保留二进制不得 import 已删文件」硬闸，构建必红。
2. 旧 `tool.ai-browser` 只能**另开顶层窗口**：`CONTRIBUTION_KINDS` 没有视图类型，
   `HostPorts.windows` 是声明了但 `build_ports()` 从未注入的死端口，`ChatPort` 也没有
   视图 API。要在对话窗里占一页，必须由 core 开缝。
3. 深色模式此前完全不存在：`styles.py` 只有一套浅色 QSS，`themes.py` 的 `dark`
   字段是死元数据。

**改动**

- 契约：`CONTRIBUTION_KINDS` 加 `chat_view`；`ChatViewSpec`；`FeatureDefinition.view_factories`；
  `ChatPort.show_view(owner, view_id, pet_slot=)`。
- 收集：`FeatureManager.chat_views()`（label/工厂缺失跳过并告警，order 排序，owner:id 去重）。
- 对话窗：第三类动态页（懒建、`QFrame#chat-view-host` 内缩 12px）、标题栏视图按钮
  （内联 2 个 + `»` 溢出菜单）、深色按钮（月亮/太阳）、图标按底色换墨、紧凑宽度图标化、
  抽屉打开时隐藏原生子窗口（airspace）、`deactivate/shutdown` 生命周期、工厂异常隔离。
- 深色：`styles.DARK_OVERRIDES` 追加在 `MODERN_QSS` 之后（浅色路径字节不变）+
  `themes.build_modern_custom_overlay_qss(dark=)` + 底漆/分组字色/DSH 等宽正文色。
- 控制器：`show_view` 复用**用户正在用的那扇**对话窗（不另开一扇）；`chat_dark_mode`
  落盘；`apply_appearance(dark=)`；切会话/新建对话强制回 AI 页。
- 配置：`chat_dark_mode`（全局，默认 False）；core 版本 0.3.0 → **0.4.0**（新增公开 API）。
- `tool.ai-browser` v2.0.0：QtWebView 面板（多站点 `QStackedWidget` 换页保登录态、
  弹窗 shim、缺口页 + 微软下载页、`activate/deactivate/shutdown`）、站点表 + 自定义站点
  （`名称 | URL`，非 http/https 丢弃）、可搜索设置页、菜单「AI 网页」→ `chat.show_view`；
  宿主没有 QtWebView 时**不贡献 chat_view**（不留死入口）。
- 打包：`build_petcore.ps1` 显式带 `PySide6.QtWebView` + `Qt6WebView.dll` +
  `qtwebview_webview2.dll`（PyInstaller 6.22 无对应 hook）；`slim_bundle.py`
  `REQUIRED_GLOBS` 复核；安装器 `UpdateReadyMemo` 在缺 WebView2 时提示一句（不阻塞安装）。
- 文档：`PETCORE-MOD-FORMAT.md` §5.2 契约 + §7 端口白名单；`PETCORE-MOD-DEVELOPMENT.md`
  §4.2 骨架 + §4.1 边界改写；新增 `PETCORE-MOD-AI-GUIDE.md`（自包含，给 AI 用）。

**验证**

- spike：`QWebView` 在 900×620 无边框 + `WA_TranslucentBackground` + 圆角 shell 里
  加载 DeepSeek 登录页成功（`.scratch/webview-spike-remote.png`）。
- 真机 E2E（真 ChatWindow + 真 mod + 真 WebView2）：`show_view` 切到网页页、侧栏保留、
  整窗深色、关窗后进程 16.5s 干净退出（`.scratch/web-e2e*.png`）。
- CPU 三态（25s/段，进程树含 msedgewebview2）：从未打开 **0.066%**（单核 1.05）→
  打开 DeepSeek **1.283%**（单核 20.53，7 个 webview 进程）→ 关窗后 **0.093%**（单核 1.48）。
- 全量 `tests/test_petcore_*.py`：**2811 passed / 1 skipped in 258.99s**；ruff 全绿。
- 文档可用性：两轮新子代理**只读 `PETCORE-MOD-AI-GUIDE.md`** 各写一个 mod
  （`.scratch/doc-test/my.sticky`、`.scratch/doc-test2/my.notes`）：`load_manifest` 零 problem、
  `chat_views()` 收集到、真对话窗里能看到按钮与页面（`.scratch/doc-mod-check*.png`）。
  第一轮暴露的 11 处语义空白已回写文档（ports 闭包、生命周期时序、设置页 API、
  即时写语义、capabilities 清单、cancel_owner、图标名、order、.trusted、视图配色）。

**未验证 / 风险**

- macOS 的 WKWebView 后端未验证（只在 Windows 启用；非 Windows 不贡献视图）。
- 网页页常驻时站点自身有 ~1.3% 总 CPU；关窗后 WebView2 进程仍空闲驻留，要退出程序才回收。
- 用户机器上 `%APPDATA%\dsh-pet-core\mods\tool.ai-browser` 是用户目录副本，setup 不覆盖，
  升级后需要手工替换成 v2（或删掉让安装器那份生效）。
- 安装器只做 WebView2 提醒，不做自动安装。

**产物**

- setup：`rel-chat-view-2026-11-01/dsh-pet-core-setup.exe`，301,224,113 B，SHA-256 `d7dd74c13fae71a5cb12f29f31d1fc734debeb2ced8af8370328fcdb2ef03582`（未签名）；onedir exe 15,868,552 B；`check.json` version 0.4.0 / strict.problems=[] / shenshen 106 动画 / daily 1200；包内 `_internal/PySide6/Qt6WebView.dll`（60,216 B）与 `plugins/webview/qtwebview_webview2.dll`（132,408 B）已确认；打包 `--check --strict` exit=0；真机 10s 冒烟窗口 `dsh-pet-core`、`IsHungAppWindow=False`；在 onedir 里放入 v2 扩展后 `--check` 报 `tool.ai-browser 2.0.0 enabled`、diagnostics 空。
## L154 — 2026-11-01 — 视图回切 / 数据与缓存目录可搬 / 致谢独立页 / 素材包仓库与应用内下载

用户四条诉求：① 打开「网页 AI」后再点一次要能回到 AI 对话；② 所有缓存与数据的位置
可选，调整后自动搬到新位置；③ 致谢单开一个设置页（与「关于与诊断」同级），补特别鸣谢、
把炎圣人但丁加进作者栏、更新 B 站粉丝名单；④ 新开一个 GitHub 仓库存素材包，把「常规」
两个素材包下载改成应用内下载（设置页显示进度与实时网速、默认落到桌宠目录下的 tmp），
保留原来的跳转按钮，并实测 PCL 式分段下载有没有加速。

**根因 / 设计**

1. `_make_view_button` 把 `clicked` 直接接 `set_view(view_id)`，而 `set_view` 在
   `previous == key` 时整段 no-op ⇒ 再点当前视图毫无反应，只能靠侧栏会话或「新对话」回 AI。
2. 数据根只有 `--root/--portable/--instance` 三个 CLI 参数，`CoreHost`/各 service/
   `StorageAdapter` 全部在构造时捕获 root，日志 handler 进程内只配一次 ⇒ 换根必须重启，
   而且**指针不能写在数据根里**（根一搬指针自己也跟着搬走，下次启动只剩空默认根）。
3. 致谢是「关于与诊断」页里的第二个子标签，侧边栏 9 页；`special_thanks` 只有 4 条。
4. 两个素材包行只有浏览器跳转（且两行指向同一对 URL），仓库里没有任何索引/下载链路。

**改动**

- 对话窗：新增 `_activate_view_button()`（当前视图再点 → `set_view("ai")`），内联按钮与
  溢出菜单共用；tooltip/可访问名补「再次点击回到 AI 对话」。不动 AI/DSH 按钮语义。
- 存储：新增 `petcore/storage/roots.py`（零 Qt）= 引导指针 `location.json`（常规
  `%APPDATA%\dsh-pet-core`，绿色版 exe 目录）、`resolve_roots` 优先级 `--root` > 指针 >
  默认根、`validate_target`（同目录/子目录/父目录/非空/不可写/盘符根六拒）、`plan_move` +
  `copy_tree`（1 MiB 分块、进度、可取消）+ `verify_copy`（文件数 + 字节）、`write_pointer`
  （原子）、`write_journal`/`cleanup_moved_source`（下次启动删旧根，删树前保存并回写旧根里的指针）。
- `paths.py`：`default_data_root`/`resolve_roots`/`pointer_path`/`set_cache_root(data_root=)`
  /`cache_dir(root, …)`；缓存根**绑定数据根**（按 A 根设置的缓存根不会被 B 根取走——
  第一版没绑，直接把 12 个市场测试打红：`--check`/`cli` 会把缓存根设成别的根）。
- 缓存根接管：`speech/cache.py`（TTS）、`market/download.py`（`market/downloads`）、
  `update/service.py`（`updates/`）；默认（未设缓存根）三者路径与拆分前逐字节一致。
- `cli`/`ui.app.run`：解析并下发两个根，启动后后台线程清理上次搬迁的旧目录；
  `--check` 报告新增 `cache_root`。
- 设置页：常规 →「数据」两行（路径只读 `QLineEdit` + 更改位置…/打开/清空缓存），搬迁走
  `roots_job.RootsMoveJob`（守护线程 + 进度/取消 + 就地进度面板），完成后提示重启（「立即重启」
  走 `QProcess.startDetached`）；两行 `expand=True`，路径用只读输入框（`QLabel` 长路径会把整页
  撑到 1010px 触发横向滚动，实测）。
- 致谢页：新增 `petcore/ui/settings/page_thanks.py`（`ThanksPage` 复用 `ThanksPanel`），
  从 `page_about.py` 摘掉致谢标签；`dialog.py` 三处登记（图标 `sparkles`、key `thanks`、
  排在最后）；`credits.json` + `model.py` 兜底常量补 7 条特别鸣谢（含深度求索 DeepSeek）
  与作者 `@炎圣人但丁`；新增 `scripts/refresh_community_snapshot.py`（读钥匙串 SESSDATA，
  无凭据退出码 2，partial 不写，凭据不进日志）。
- 素材包：`petcore/net/stream_download.py`（单流 + `.part` 续传 + sha 校验）、
  `petcore/net/packs.py`（索引 schema=1/id 正则/filename 白名单/https + 主机白名单/64 位
  sha256；`download_pack` 主路 4 连接分段，`RangesUnsupported` 同址回退单流一次）、
  `petcore/ui/download_progress.py`（SpeedMeter + `describe_progress` + `DownloadPanel`，
  市场页改为共用）、`petcore/ui/settings/pack_download.py`（索引 6 小时磁盘缓存 + 下载任务 +
  「导入这个素材包」）。
- 仓库与脚本：`MerZlin/Animations`（README + `packs-index.json` + Release `packs-v1`）、
  `scripts/make_animation_pack.py`、`scripts/publish_animation_pack.ps1`、
  `scripts/bench_pack_download.py`。

**验证**

- 全量 `tests/test_petcore_*.py` + `test_pr_report_discipline.py`：首跑 12 个市场测试红
  （缓存根全局泄漏，见下），修好后复跑 **3290 passed / 1 skipped / 0 failed in 246.78s**（含 `test_architecture.py`）。
- 分段加速实测：国内镜像（npmmirror 29.7 MB）1 连接 4.633s / 6.12 MiB·s⁻¹、4 连接
  4.706s / 6.17 MiB·s⁻¹（**1.01×**；单流基线 6.91 MiB/s 已跑满约 55 Mbps）。GitHub Release
  资产在本机无代理网络下 30 秒窗口只拿到 **2 KiB**（1 与 4 连接相同；首字节 20.71s、HTTP 206）
  ——是被拦截而不是被限速，加连接救不回来。结论与建议写进 PR 报告 §4.1。
- ruff `pet/ tests/ petcore/ integrations/ examples/ scripts/`：All checks passed。
- 构建：`build_petcore.ps1 -Clean -Installer -OutputRoot rel-storage-2026-11-01b` exit 0；
  setup 301,271,121 B / sha256 `041e8eb7…`；包内 `--check --strict` exit 0、`strict.problems=[]`、
  `characters=shenshen:106`、`menu_template=json`；真实启动 10 秒存活、标题 `dsh-pet-core`。
  最终包 `rel-storage-2026-11-01f/dsh-pet-core-setup.exe` 301,308,486 B / sha256 `634d373e…`，
  包内 `--check --strict` exit 0、`strict.problems=[]`、`shenshen:106`（`-b` 是过程产物）。
  首轮 `rel-storage-2026-11-01/` 早于角色 id 修正，只作对照，别装。
- `gh` 2.103.3 已装并授权（`MerZlin`，scopes `repo,gist,read:org`）。
- 真机截图：`.scratch/batch-chat-web.png`（进入网页视图）、`.scratch/batch-chat-back-to-ai.png`
  （再点一次回 AI）、`.scratch/batch-general.png`（数据/缓存两行）、`.scratch/batch-thanks.png`
  （独立致谢页 + 11 条特别鸣谢 + 作者栏 5 行）。
- **直链解析（第二轮追加）**：`github.com` 那一跳在本机 TCP 直接超时（`api.github.com` 0.48s、
  `release-assets.githubusercontent.com` 单连接 3.2 MiB/s）。新增 `net/packs.resolve_github_asset()`：
  走 api 域取 302 的签名直链再分段下载，失败回落原链接；`market.download_segmented(state_url=)`
  保证签名地址不进侧车。真机：126 MiB 包 **45.9s / 2.75 MiB·s⁻¹**；1 vs 4 连接 **1.23×**（解析路径）
  与 **2.07×**（直链直测）。
- **素材包镜像策略（第三轮追加）**：新增全局 `pack_mirror_policy`（`auto|mirror|github`，默认 auto），
  「常规 → 数据 → 下载镜像」下拉即时生效、取消回滚；`packs.download_pack(policy=)` 只决定先试哪套源，
  另一套永远做兜底；完成行显示实际来源主机。用例：mirror 先分片、github 不碰分片、未知值按 auto、
  归一化与全局作用域、设置行写入/回滚/搜索。
- **索引缓存污染事故（第三轮修复）**：现场报「素材包索引没有可用条目：shenshen: 分片 1 urls 为空」。
  根因是 jsDelivr 分支缓存返回旧索引 + 旧代码「先写缓存再解析、解析失败抛穿整条链路」。修法照
  主分支 `pet/updater.py` 口径：先解析后落缓存、坏内容只跳过该源、全失败删缓存、读到坏缓存即自愈。
  新增 5 个回归用例（旧索引回落 / 全坏不留缓存 / 坏缓存删除 / 旧缓存删除 / 有效缓存复用）。
- **免费下载方案对比（第三轮）**：同一份 126 MiB 包实测——GitHub 直链 2.75 MiB/s（好的时候）/ 0.35 MiB/s（抖的时候）；
  jsDelivr（fastly/gcore，吃 GitHub 仓库、单文件 ≤20 MB）0.25 MiB/s；GitHub Pages 0.11 MiB/s；
  ghproxy 类 6 家全部不可达或 6 KiB/s；raw 常被 RST。结论：免费通道里 GitHub 直链仍是最快的，
  jsDelivr 只能当兜底。
- **分包下载**：`PackPart` + `entry.parts` + `prefer_parts`（逐片下载、跳过已校验分片、拼装后核对整包、
  成功后删分片；进度按整包字节聚合）；`DEFAULT_PACK_HOSTS` 加 `api.github.com` 与三个 jsDelivr 域。
  索引改为 **Release 资产**（`packs-index.json`）经 api 直链读取——jsDelivr 分支缓存曾把旧索引
  （分片 urls 为空）返回给客户端，被 `parse_index` 拦下。索引多源 + 每源重试 2 次，失败时报每个主机的
  原因。
- 索引真机可达：`packs.fetch_index(raw.githubusercontent.com/MerZlin/Animations/main/packs-index.json)`
  → `schema 1 / packs ['shenshen'] / 132036744 B / c6d17c49…`。
- 打包 126 MiB 素材包：5675 个文件、sha256 `c6d17c49e57c…`；Release `packs-v1` 已发布
  （`gh release view` 显示 `shenshen-1.zip 132036744`）。
- 数据根搬迁 E2E（`.scratch/roots-e2e.py`，真任务 + 真线程 + 真 `--check`）：3 个文件复制、
  指针写入、重启解析 `source=pointer`、`--check exit 0` 且 `data_root/cache_root` 均指向新根、
  旧根清理 `True`。
- 素材包下载 + 导入 E2E（`.scratch/pack-e2e.py`，真 `PackJob` + 本地 http.server + 真 importer）：
  132,036,744 字节、504 次进度回调、末值 `(total,total)`、按设计回退单流；导入得到
  `character.shenshen`。**跑出两个真问题并已修**：① 导入默认用 ZIP 文件名当角色 id
  （`character.shenshen-1`），改为取索引里的 `character`；② `set_cache_root` 全局泄漏打红 12 个
  市场测试，改为缓存根绑定数据根。

**未验证 / 边界**

- 跨盘搬迁的真实耗时、目标盘空间不足的失败路径未逐一实测（失败时旧目录不动、指针不写，有单测）。
- 搬迁期间用户改的设置不会带去新根（界面文案已写「搬迁期间请不要改其它设置」）。
- 缓存根只接管三处大件，其余仍在数据根。
- 无 SESSDATA，粉丝名单快照未刷新（脚本已就绪，用户在设置里配好后运行一次即可）。

## L155 — 2026-11-01 — petcore 架构地图（离线 HTML）与 mod 接缝说明

**背景**：需要向新协作者解释重写版（core + mod）架构，并回答「能否做一个自带 UI / 功能 / 数据的小游戏 mod」。

**改动**

- 新增 `docs/PETCORE-ARCHITECTURE-MAP.html`（单文件、离线、零外链）：分层总图、启动路径、插件流水线、10 个 contribution kind 的真实消费点、27 个 `HostPorts` 的注入状态（22 有实现 / 5 恒为 `None`）、线程模型，以及小游戏 mod 的三条 UI 路线、游戏循环、数据落点、骨架代码与已知坑。
- `docs/INDEX.md`：petcore 组新增本页一行，并在 `PETCORE-ARCHITECTURE.md` 行补「先看架构图」。
- `docs/PETCORE-ARCHITECTURE.md`：文首加互链。
- 未改任何运行时代码、配置或 mod 包。

**验证**

- `html.parser` 结构检查：无未闭合/错配标签；全文 0 个 `http(s)` 外链；11 个 `section` / 4 个 `table` / 8 个 `pre`，75,204 字节。
- 页内 8 个代码块：5 个 Python 片段全部通过 `compile(..., "exec")`；`mod.json` 片段可被 `json.loads` 解析（`game.board / api 1 / >=0.2.0,<1.0.0`）。
- 内置浏览器（`127.0.0.1` 静态服务）实看：浅色/深色切换、端口表筛选（选「恒为 None 5」后只剩 5 行）、锚点跳转、窄视口表格横向滚动均正常。
- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest tests/test_petcore_docs.py -q` → `4 passed in 0.68s`。

**未验证 / 边界**

- 只在 Windows 的 Chromium 内嵌浏览器里看过；Firefox / Safari / 打印排版未实测。
- 文件计数（251 个 py / 76.9k 行）是 2026-11-01 工作区快照，会随代码变化。
- 图中「小游戏骨架」是参考实现，未作为新 example 包安装运行；可运行性依据是官方五文件骨架的既有实测（`PETCORE-MOD-DEVELOPMENT.md` §3 文末记录）。

## L156 — 2026-11-01 — 重写 mod 开发文档（开发者 / 用户 AI）

**背景**：旧的两份开发文档（`PETCORE-MOD-DEVELOPMENT.md`、`PETCORE-MOD-AI-GUIDE.md`）
包含会让外部开发者/用户 AI 直接踩坑的错误命令与过时结论；本轮按 0.5.0 工作区逐条核对后重写。

**改动**（`git diff --numstat`，行数含行尾换行差异）

- `docs/PETCORE-MOD-DEVELOPMENT.md`：+519 / −461，重写为 0.5.0 基线；新增「今天做不到的事」、
  扫描/授信闸门、三个真实接线点的精确语义、22/5 端口表、自建窗口与小游戏、重载生效边界。
- `docs/PETCORE-MOD-AI-GUIDE.md`：+378 / −249，重写为可整份交付 AI 的自包含说明；
  修正命令、数据目录、端口、`chat_view` 时序与生成提示词。
- `docs/PETCORE-MOD-FORMAT.md`：+20 / −16，字段表补 `summary`/`summary_zh`/`requires`；
  修正菜单 `section`（不生效）、`worker` 执行、端口清单漏 `reminders`、示例数量。
- `examples/petcore-mods/README.md`：+65 / −53，改为 12 个样板（补 `im.qq` 与 `ai.chat`/`tool.ai-browser`），
  端口与贡献类型口径与新文档对齐。
- `docs/INDEX.md`：+5 / −3，更新上述两篇的「一句话 / 何时必读」。

**修正的硬错误**（旧文档原文 → 现结论）

- `python -m petcore mods uninstall` → 不存在；是 `mods remove`（且只处理数据目录）。
- `python -m petcore --settings` → 不存在；设置从托盘/右键打开。
- 「源码运行默认仓库 `data/`」→ 源码与安装包都默认 `%APPDATA%\dsh-pet-core`，
  只有 `--portable`/`--root`/`--instance`/`location.json` 才改变。
- 端口清单漏 `reminders`；实际是 27 声明 / 22 注入 / 5 恒为 `None`。
- `execution: "worker"` 不是「协议留给 P1/P3」，而是当前启动时跳过并记
  `worker feature is not supported yet`。
- `chat_view` 改代码不是「重开对话窗」；窗口关闭只是隐藏，视图清单建窗时固定，**必须重启应用**。
- 菜单 `data` 的 `section` 不生效；真正生效的是 `label/command/order/icon/checked`。
- `settings_factory` 收到的是设置宿主代理，不是 `FeatureContext`；取消只恢复配置快照，
  控件要靠页面自己的 `discard_changes()` 刷新。
- `context.config` 当前恒为 `{}`、`context.events` 恒为 `None`，旧文档暗示它们是可用配置源。

**验证**

- 新文档代码块：DEVELOPMENT 10/10 Python 通过 `compile()`、1/1 JSON 可解析；
  AI-GUIDE 9/9 Python、1/1 JSON。
- 从 DEVELOPMENT §2 抽取五文件骨架到临时目录：`python -m petcore mods validate` 返回 `ok`；
  `import_entrypoint` → `create_host` 得到 `owner=my.hello`、`menu/hello` + `settings_page/page`；
  `runtime.commands == ['hello']`，`start()/stop()` 正常。
- 设置页样例在 `QT_QPA_PLATFORM=offscreen` 下实测：初始 `dirty=False`，改文字后 `True`，
  `discard_changes()` 后文字与配置回滚、`dirty=False`；`confirm_save()` 后 `dirty=False`。
- 相对链接检查 0 缺失；`QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest
  tests/test_petcore_docs.py tests/test_petcore_example_mods.py -q` → `7 passed`。
- 未把样例装进真实用户数据目录；12 个 example 包未逐个启动，仅做文档与静态校验。

**未验证 / 边界**

- 文档里的截图/界面描述仍以源码与测试为准；本轮没有实机逐页点设置窗口。
- 行数包含 CRLF/LF 归一化差异，不代表实际内容删改量。
- `chat_view` 的「必须重启」来自当前实现（`ChatWindow._view_specs` 建窗时固定、closeEvent 只 hide）；
  若后续改动重建窗口，需要同步本文。

## L157 — 2026-11-02 — 致谢新增 4 位作者 + ai.agent 原生 Agent 联动

**背景**：用户要求在特别鸣谢补 4 位作者，并把主分支 Agent 联动的其余 Agent
（Claude Code / Cursor / OpenCode，以及历史 PR 里的第四个 rollout Agent）移植到
petcore 的 `ai.agent` mod；完成后提交并本地构建 setup。

**改动**

- 致谢：`petcore/community/data/credits.json` 与 `DEFAULT_SPECIAL_THANKS` 同步新增
  `@夜宵夜吃`、`@小透明到处逛`、`@苏辞SuTzu`、`@貓事液體這件事`；测试计数 11→15。
- `examples/petcore-mods/ai.agent` 1.1.0：
  - `native.py`：Cursor transcript、第四个 rollout、OpenCode event 的纯解析器；
  - `native_sources.py`：递归 JSONL 增量源（首见文件跳到末尾、新文件从头读、有界）
    与 OpenCode SQLite 只读源（rowid backfill、子代理会话过滤）；
  - `claude_hooks.py`：显式安装/卸载 Claude hooks（备份、原子写、只清理
    `x-dsh-pet` 标记条目；解析失败不覆盖）；
  - `runtime.py`：新增 `ai_agent_cursor_enabled` / 第四个 Agent 的开关 /
    `ai_agent_opencode_enabled`（默认 false），接入原生源，不改现有统一事件行为；
  - `settings_page.py`：新增「内置 Agent」小节、hooks 状态与安装/移除按钮；
  - `mod.json` 1.1.0。
- `petcore/AGENTS.md`：只读红线增加「Claude hooks 仅限设置页显式点击安装/更新」
  的例外（弹窗、备份、只清理标记条目）。
- `docs/AGENT_LINK_PROTOCOL.md`、`docs/PETCORE-ROADMAP.md`、`examples/.../README.md`、
  `packaging/petcore.iss`：更新接入状态与安装器描述。
- 新增 `tests/test_petcore_ai_agent_native.py`；`test_petcore_agent_mod.py` 补设置页
  原生开关与「内置 Agent」小节断言。
- 行数（`git diff --numstat`，相对上一提交）：runtime +57/−1、settings_page +126/−2、
  credits +24、model +4、AGENTS +4/−1、协议/索引/路线图/README/安装器 +13/−7、
  agent/community/thanks 测试 +24/−2；新增 `native.py` 102 行、`native_sources.py` 204 行、
  `claude_hooks.py` 207 行、`test_petcore_ai_agent_native.py` 239 行。

**验证**

- `QT_QPA_PLATFORM=offscreen .venv/Scripts/python -m pytest`：
  `test_petcore_ai_agent_native.py` 9 passed；与 agent/community/thanks/docs 合并
  `131 passed in 2.52s`。
- `tests/test_desktop_pet_features.py::test_product_copy_has_no_external_brand_reference`
  → 1 passed（文档里的历史适配路径已登记为开发者文档豁免）。
- `ruff check` 改动的 Python 文件 → All checks passed。
- 全量 petcore：`tests/test_petcore_*.py` → `2962 passed, 1 skipped in 245.95s`。
- 本地 setup 构建（`rel-storage-2026-11-02a`）：Inno `Successful compile (145.031 sec)`；
  `dsh-pet-core-setup.exe` 301,326,032 B，sha256
  `f30d9f851c7b78c40895379068120f1a91d1215108063df4662bc3e9217bfc8b`，
  Authenticode `Valid`（CN=DSH Pet Core Dev）；打包后 `--check --strict` 报告
  `version 0.5.0`、`diagnostics []`、`menu_template json`、`characters 1`。
  安装器压缩清单已包含 `ai.agent/host/{native,native_sources,claude_hooks}.py`。

**未验证 / 边界**

- Claude hooks 的真实 `~/.claude/settings.json` 安装/卸载未在本机执行；只用临时
  settings 文件覆盖了安装、卸载、保留用户条目、坏 JSON 不覆盖、备份五条路径。
- 设置页的「安装/更新 hooks」按钮未在 GUI 里实际点击（会弹确认框），只验证了
  底层 `claude_hooks` 与页面构建。
- Cursor / 第四个 rollout / OpenCode 的解析器按主分支已合入格式实现；未在本机
  逐个启动真实 Agent 采样。OpenCode SQLite 路径按主分支口径
  `~/.local/share/opencode/opencode.db`，Windows 实际安装位置若不同需后续调整。
- 构建使用当前工作区（包含上一提交的存储/下载批次），setup 不是只含本次差异。

## L158 — 2026-11-02 — AI 对话气泡宽度 + 跨会话记忆召回

**背景**：截图里的用户气泡被压到 144px（正文 120px = 最小宽），一行只显示十来个字；
真实卡里已有「我星期三不上课，改为星期四上课了」，但 `ai_memory_inject=3` + 固定分区优先级
让普通用户事实（重要度 58，落在「桌宠」区）永远进不了前 3 条；DSH 路径不传 limit，所以
看起来「DSH 记得、AI 不记得」；AI/DSH 还默认互不可见。

**改动**

- `petcore/ui/chat/widgets.py`：新增 `MessageBubble.preferred_width()`（QFontMetrics 量最长行，
  短句紧凑、长句铺到上限），用户正文最小宽 120→0。
- `petcore/ui/chat/window.py`：消息/输入区边距 76→44（紧凑 12）、user 上限 66%→86%、
  `_update_bubble_widths` 改 `setFixedWidth(preferred_width)`。
- `petcore/interop/memory.py`：`render/recall` 改相关度优先（bigram + 30 天半衰 + 重要度 +
  pin/first + 召回次数），`limit` = top-K；新增 `_visible_scopes`（pet↔dsh 互见、qq 隔离）、
  问句降权、`kind=reply`/`superseded_by` 排除、`first` 在 K≥2 保底、预算按最低分裁。
- `petcore/ui/memory_service.py`：assistant 消息写 `kind=reply`；`render_prompt/recall` 读
  `ai_memory_share_channels`。
- `petcore/config.py` + `settings_page.py`：新增 `ai_memory_share_channels`（默认 True）；
  修正「800 字」「按创建时间淘汰」两条过期文案。
- 测试：`test_petcore_interop_memory.py` 新增真实卡形状/可见性/回复排除；
  `test_petcore_chat_ui.py` 新增气泡宽度与 chat_view slot 注入；`test_petcore_ai_memory.py`
  覆盖新开关。

**验证**

- `pytest -q tests/test_petcore_interop_memory.py tests/test_petcore_memory_service.py
  tests/test_petcore_ai_memory.py tests/test_petcore_chat_ui.py`：70 passed。
- 真实卡（只读副本）：`render("pet", query="我星期几上课啊", max_entries=3)` 修改前只有
  「我喜欢鲸鱼/千早爱音」，修改后第 1 条为「我星期三不上课，改为星期四上课了」。
- 真机截图：`docs/screenshots/ai-chat-memory-2026-11-02/bubble-1180.png`（user 气泡 1 行，
  修改前 3 行）、`bubble-640.png`。
- 全量 petcore：`2984 passed, 1 skipped in 355.33s`。
- `ruff check` 全部改动文件通过。

**未验证 / 边界**

- 未连接真实 API 跑一轮对话；用真实卡离线渲染验证。
- 问句降权是启发式（问号/疑问词），极端短句仍可能进 top-K。

## L159 — 2026-11-02 — 记忆管理页 + 只增不改修复 + DSH 外部记忆只读镜像

**背景**：core 记忆没有单条编辑/删除；助手回复也被当记忆写入；「改为星期四」不会覆盖旧的
「我星期三上课」；同义事实跨天重复追加。用户目录里的第三方 `dsh.memory` 扩展有
`facts.jsonl`（姓名/喜好），`dsh-memory-semantic` 的上游 meow-memory 用
`.dsh-meow/memory.db`；本次只读接入两者，不改第三方扩展。

**改动**

- `petcore/interop/memory.py`：`MemoryEntry` 增 `updated_at/superseded_by/origin`；RLock
  （写串行，读不阻塞）；新增 `entries/find_entry/update_entry/delete_entry/restore_entry/
  mark_replies/tidy/apply_external/mute_external`；`ingest` 重复合并 + 更正覆盖
  （最长公共子串 ≥4 且覆盖旧文本 60%）；删除/覆盖只写 `superseded_by` 并留归档、可恢复；
  `normalize_text` 改 `str.translate`。
- `petcore/ui/memory_service.py`：外部同步单线程 worker（启动 +3s / 每 10 分钟）、
  `ai_memory_import_dsh`、`entries/update_entry/delete_entry/restore_entry/tidy/
  sync_external/external_status`；apply 在工作线程，GUI 只写幂等 marker。
- `petcore/interop/external_memory.py`（新）：`dsh.memory` 的
  `<data_root>/memory/facts.jsonl` 与 meow-memory 的 `<workspace>/.dsh-meow/memory.db`
  只读读取；SQLite `mode=ro` + `query_only=ON`；`assistant_texts()` 扫描会话原文。
- `petcore/contracts/host.py`：`MemoryPort` 增量方法；`remember(..., pinned=False)`。
- `examples/petcore-mods/ai.chat/host/memory_view.py`（新）：记忆页（列表/搜索/范围/新增/
  编辑/置顶/删除/恢复/整理/同步/打开目录/注入预览/外部只读徽标）。
- `examples/petcore-mods/ai.chat/host/__init__.py`：注册 `chat_view`；
  `settings_page.py`：两个开关的唯一所有权行 + 「管理记忆…」。
- `petcore/ui/chat/window.py` / `controller.py`：`ChatWindow(pet_slot=)` +
  `set_pet_slot` 注入视图；`styles.py`：记忆页浅/深 QSS。
- 测试：`test_petcore_external_memory.py` 5、`test_petcore_memory_view.py` 4、
  `test_petcore_interop_memory.py` +5、`test_petcore_chat_ui.py` +1、
  `test_petcore_ai_mod.py` 更新贡献列表。

**验证**

- 聚焦：`tests/test_petcore_interop_memory.py`、`test_petcore_external_memory.py`、
  `test_petcore_memory_service.py`、`test_petcore_memory_view.py` → 29 passed。
- 真实 `dsh.memory` facts：`read_dsh_facts(%APPDATA%/dsh-pet-core)` → 2 条
  （「用户叫张**」「主人喜欢鲸鱼」），临时镜像 `render("pet")` 可见。
- 真实卡副本（29 条）`tidy()`：`merged 1 / superseded 1`；「我星期三上课」被
  「我星期三不上课，改为星期四上课了」覆盖；`render(..., max_entries=3)` 第 1 条为修正事实。
- 性能（本机，Windows 11 / Python 3.12）：500 条 render 12.6ms（旧 9.7ms，+31%）；
  29 条 render 2.4ms；500 条 ingest 35.8ms（旧 30.4ms）；meow 2000 行 read 11ms /
  apply 364ms（在 worker 内，GUI 只受 RLock 短暂影响）；明细见 PR 报告。
- 截图：`docs/screenshots/ai-chat-memory-2026-11-02/memory-page-1000.png`、`-620.png`。
- 全量 petcore：`2984 passed, 1 skipped in 355.33s`。
- `ruff check` 全部改动文件通过。

**未验证 / 边界**

- 本机没有 `.dsh-meow/memory.db`，meow-memory 只做合成库单测；真实 DSH 安装后需复核。
- 第三方 `dsh.memory` 扩展本身不修改，只读 `facts.jsonl`。
- 记忆页未在安装包内跑（源码树 + 临时数据根）；`tidy` 的更正启发式可能误合并，
  被覆盖条目可在「已更新」恢复。

## L160 — 2026-11-02 — AI 回复朗读按句滴灌 + 预合成（PR #424 语音部分）

**背景**：PR #424 把主分支「按句滴灌 + 预合成前锋」移植到 petcore `ai.chat`，但
`ReplyVoicePlayer` 的完成回调写成零参数；真实 `SpeechPort.on_finished` 契约是
`Callable[[SpeechResult], None]`，`SpeechChannel` 会传结果，`TypeError` 被回调包装
吞掉，导致每条多句回复只念第一句。PR 的测试 fake 也用零参数，54 条测试全绿但没覆盖
真实契约。

**改动**

- `examples/petcore-mods/ai.chat/host/reply_voice.py`（新）：`clean_for_speech` /
  `split_sentences`（中文句末 + 英文句点）、`ReplyVoicePlayer`（`finished(_result=None)`、
  RLock、总句数/总字数上限、`stop()` 取消音频）、`PrecacheWorker`（单线程单槽，最多
  一个在飞，新句子覆盖未开始任务）。
- `examples/petcore-mods/ai.chat/host/runtime.py`：`_speak_reply(text, slot)`；按 slot
  缓存 player 与 precache worker；`speak(..., owner=OWNER, slot=slot)`；取消优先
  `cancel_slot(slot)`；`stop()` 关闭全部 player/worker。
- `tests/test_petcore_ai_reply_voice.py`（新，23 条）：真实 `SpeechResult` 回调、双 slot
  互不取消、预合成单飞/覆盖、stop 取消、英文断句、失败停链。

**验证**

- `QT_QPA_PLATFORM=offscreen pytest -q tests/test_petcore_ai_reply_voice.py` → 23 passed。
- 语音/记忆相邻族（ai_mod / ai_memory / memory_service / external / interop / view /
  chat_ui / speech / reply_voice）→ 206 passed。
- 修复前同一测试 13 failed / 9 passed（回调、双 slot、预合成、stop、英文断句均红）。
- `ruff check` 改动文件 → All checks passed。

**未验证 / 边界**

- 本机未配置真实语音后端，朗读听感（句间停顿）未实机验收；Smart App Control 仍拦
  新构建。测试只证明顺序/回调/取消/预合成有界，不证明音质。
- 预合成 worker 每 slot 一条 daemon 线程，只在首次朗读时创建；99 宠全聊天的最坏线程
  数未实测。
- 英文断句是启发式：`e.g.`/小数等缩写仍可能在句点处多切一刀。

## L161 — 2026-11-02 — 身份接力 + feiyu 只读外部源 + 跨源同文去重

**背景**：PR #424 的「身份接力记忆」从 `ai.chat` runtime 直接读写
`~/.dsh/identity-memory/facts.jsonl`，违反本地「记忆单写者 / 外部记忆只读」两条红线；
且整文件 `write_text` 非原子、读失败当空文件、跨进程无锁、按 `lines[-cap:]` 删 active
事实。决定不搬它的写函数，改为 core 的两个只读源：身份接力（第三个源）与 feiyu
`log.jsonl`（第四个源，贡献者 `dsh-fy-mod-puls-max` 的日结/周结/章节就写在这里）。

**改动**

- `petcore/interop/external_memory.py`：新增 `read_identity_facts()`（`content` 脱敏、
  active/superseded/archived 过滤、同 subject 取最新、source 五档映射 75/70/60/50/45、
  坏行 `partial`）与 `read_feiyu_logs()`（重放 `add/amend/del/restore/supersede/purge`、
  只收 fact/event、importance 0–1→1–100、milestone +10、坏行 `partial`）；
  `read_external_sources(..., identity_dir, feiyu_root, feiyu_session)`。
- `petcore/interop/memory.py`：`_dedupe_by_text()` 在 `render` 前按规范化文本去重（保留
  分数最高者）；`_replace_with_retry()` 让 card/seen/offset/external 的 `os.replace`
  在 Windows 目标文件正被读取时短暂退避重试（同步 worker 与记忆页并发读的真实
  回归，测试曾稳定复现 `WinError 5`）。
- `petcore/ui/memory_service.py`：`_identity_dir()` / `_feiyu_source()` 解析配置与
  `~/.dsh/feiyu-memory-root.json`；同步 worker 传入四个源。
- `petcore/config.py`：新增 `ai_memory_identity_dir`、`ai_memory_feiyu_root`、
  `ai_memory_feiyu_session`（默认 `""`/`""`/`"__default__"`，全局作用域，归一化）。
- `settings_page.py`：外部源总开关文案改「同步外部记忆」，新增三个只读目录/会话行；
  `memory_view.py`：身份接力/feiyu 只读徽标、`partial` 状态「部分读取」。
- 测试：`test_petcore_external_memory.py` 16、`test_petcore_interop_memory.py` 24、
  `test_petcore_memory_service.py` 5、`test_petcore_memory_view.py` 6、
  `test_petcore_ai_memory.py` 7；新增 identity 空/截断/文件变化 partial、feiyu 未知 op
  不冻结删除、会话目录逃逸、来源配额、importance amend、first 去重保底。

**验证**

- 聚焦：external / interop / memory_service / memory_view / ai_memory → 58 passed。
- 真实只读对账（本机）：`read_dsh_facts(%APPDATA%/dsh-pet-core)` → 2 条，apply 到
  临时卡后 `render` 可见；运行前后 `facts.jsonl` sha256 不变（`dsh_facts_hash_unchanged
  True`）。`~/.dsh/identity-memory` 与 `~/.dsh/feiyu-memory` 本机都不存在，分别返回
  `not_found`，不建目录、不写文件。
- 性能（本机 Windows 11 / Python 3.12）：identity 1000 行 14.66ms；feiyu 1000 op
  13.09ms；500 条 render 有去重 15.11ms vs 无去重 13.60ms（+1.51ms，+11%）；
  `apply_external` 500 条卡 + 1000 条外部记录首次 84.63ms、第二次 82.34ms（旧实现
  逐条重建本地文本集 1998ms；现 300 本地/200 外部）；`split_sentences` 138 字
  0.033ms/次。
- 全量 petcore：`tests/test_petcore_*.py` → 3029 passed, 1 skipped in 355.67s。
- `ruff check` 改动文件 → All checks passed。

**未验证 / 边界**

- 本机没有真实身份接力库；89 条/81 active 的证据来自 PR 作者机器 `C:\Users\admin`，
  本机无法复现。适配器按「目录可能不存在」设计。
- feiyu 真机库同样不存在；只按 `log.jsonl` 格式与合成 1000 op 测试覆盖，真实
  DSH/feiyu 安装后需复核（尤其 `supersede/purge` 与多会话）。
- 记忆页未在安装包内跑；新三行设置的窄窗布局未做截图目视复核。
- 多角色同步仍按每个角色读一遍外部源（N 角色 × M 源）；本轮未加同轮缓存，已量到
  单源 14ms，等真实多角色库再决定是否加。
- 不做自动双向写回：身份接力/feiyu 仍由各自宿主单写，petcore 只读。

## L162 — 2026-11-02 — 联网失败纯 API 兜底 + 记忆页下拉配色 + 7 张角色人设卡

**背景**：用户三件事。① 记忆页「已删除」下拉在亮色下白字白底：`QComboBox#memory-scope`
只给组合框本体写了 `color`，弹出列表是独立 `QAbstractItemView`，在系统深色调色板下
`Text/WindowText` 仍是白色，`Base` 也是白色。② 联网对话偶发「网络不可达」：检索阶段
已有降级，但正式回答在传输层连续失败后仍会冒错误卡；另外 planner 的 `_post_json()`
默认 `pollute=True`，一次短 JSON 请求会改写进程级「固定直连」结论。③ 需要 7 张角色
人设卡：妈妈、爱莉希雅、艾米莉亚、蕾姆、水原千鹤、林翩翩、庄方怡（按《终末地》
「庄方宜」处理）。

**改动**

- `petcore/ui/chat/styles.py`：`MODERN_QSS` 新增 `QComboBox QAbstractItemView`
  （背景/文字/边框/选中/行高），`DARK_OVERRIDES` 追加深色覆盖；浅色既有规则未改。
- `petcore/api/chat.py`：`_open_response(..., pollute=True)` 透传 `urlopen`；
  `_post_json()` 传 `pollute=False`。新增 `_NETWORK_FALLBACK_PROMPT` /
  `_NETWORK_FALLBACK_STATUS` / `inject_network_fallback_notice()`；正式回答三路由
  重试抽成 `_stream_answer()`，`stream_chat()` 在「联网开启 + 传输层 `network` +
  未吐字 + 未取消 + 非 `HttpStatusError`」时，用检索前原始消息 + 网络说明重发一次
  纯 API 回答。正常路径与既有检索降级不变。
- `examples/petcore-mods/ai.chat/persona_presets/`：新增 `mom.json`、`elysia.json`、
  `emilia.json`、`rem.json`、`chizuru.json`、`lin_pianpian.json`、
  `zhuang_fangyi.json`；每张含身份/性格/说话方式/相处方式/回答长度（默认 6–10 句）/
  擅长/边界/示例语气，prompt 用固定本名 + `{name}` 桌面形象写法。
- 测试：`test_petcore_memory_view.py` +57（强制白字调色板下弹出列表对比度）；
  `test_petcore_api_chat.py` +91（planner `pollute=False`、正式回答网络失败纯 API
  兜底）；`test_petcore_ai_persona.py` +38（7 张卡完整性/丰富度/身份不被桌宠名覆盖）；
  `test_petcore_api_chat_stream.py`、`test_petcore_ai_mod.py` 各 ±1（测试接缝吸收
  `pollute`）。
- 文档：`docs/PR-REPORT-AI-CHAT-FALLBACK-PERSONAS-2026-11-02.md`；`docs/INDEX.md`
  「PR 报告存档」登记。

**验证**

- 根因复现（offscreen，强制 `Text/WindowText=#ffffff`）：修复前弹出列表
  `Text=#ffffff / Base=#ffffff`；修复后 `Text=#252a32 / Base=#ffffff`；深色表
  `Text=#e6e8ec / Base=#1b1f27`。
- 本机假服务端 + 真实 `stream_chat`：检索成功、正式回答连续 3 次
  `NetworkUnreachable` → 兜底请求返回「纯 API 回复」，状态行含「网络不可达，已改用
  纯 API 回答（未联网核实）」，兜底 system 不含「联网搜索结果」。
- 性能（本机 Windows 11 / Python 3.12）：`MODERN_QSS` 14,542 B（+653 字符）；
  `modern_stylesheet` 36.2/38.3 µs；`load_presets()` 6 张 0.569 ms、13 张 1.186 ms
  （缓存失效时各 200 次中位数）；正常路径额外请求 0 次，失败路径最多多 1 次。
- 聚焦：memory_view / api_chat / api_chat_stream / http_safety / ai_persona / ai_mod
  → 135 passed（18.05s）；`ruff check` 改动文件 → All checks passed。
- 全量（petcore）：`tests/test_petcore_*.py` → 3034 passed, 1 skipped in 255.67s。
- 全仓 `python -m pytest -q` 另试一次：约 7 分钟时 `-q` 无输出、进程停在两个
  127.0.0.1 连接上，为避免继续占用时间中止；未作为通过证据，改动均落在 petcore，
  以 petcore 全量作为宽门。

**未验证 / 边界**

- 兜底只认传输层 `network`；`timeout/tls/protocol` 与 HTTP 状态不触发（避免重复
  同一错误）。若真机证明超时同样必现，再评估纳入 `timeout`。
- 兜底会多消耗一次 API 请求（输入 token），仅失败路径。
- 未在真实桌宠窗口逐像素截图确认弹出列表（offscreen 中文字体缺失，显示为方块；
  palette 与像素对比已证明颜色，不作为肉眼验收的替代）。
- 「庄方怡」按「庄方宜」处理，「艾米莉亚」沿用用户写法；角色卡基于公开设定整理。

## L163 — 2026-11-03 — 重建 0.5.0 签名安装包 + `.scratch` 旧构建清理

**背景**：L162 的代码/人设卡改动需要重新出包；用户同时要求删掉 `.scratch` 里
之前的过程构建产物。

**构建**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 `
  -Clean -Installer -OutputRoot rel-storage-2026-11-03a `
  -SignThumbprint 217337C099EC8624AC481BFC9F3E1664D0A442E1
```

- 产物：`rel-storage-2026-11-03a/dsh-pet-core-setup.exe`
  - 大小 **301,370,192 B**（287.4 MiB）
  - SHA-256 `8edebd8366cdd06ce7bfb81febbc9a526dd78933724824cf382a42bb13dd3276`
  - Authenticode `Status=Valid`，签名者 `CN=DSH Pet Core Dev, O=DSH Pet, C=CN`
    （证书 SHA-1 指纹 `217337C099EC8624AC481BFC9F3E1664D0A442E1`）
- onedir：`rel-storage-2026-11-03a/dsh-pet-core` 644,428,065 B；整目录含
  `.work/check.json/spec/build.log` 合计 1,002,929,694 B。
- Inno Setup 编译 143.234 s；整轮构建约 4 分 19 秒。
- 构建内冒烟 `--check --strict` 退出 0；`check.json`：
  `version=0.5.0`、`menu_template=json`、`characters=1`、
  `self_talk_images.builtin_readable=24`、`self_talk_daily.unique=1200`、
  `strict.enabled=true`、`diagnostics=[]`。
- 构建日志确认安装器压缩了 7 张新人设卡：`chizuru/elysia/emilia/lin_pianpian/
  mom/rem/zhuang_fangyi.json`（`build.log` 第 7999–8011 行附近）。

**清理**

删除 `.scratch` 下旧的过程构建产物（共约 3.1 GB；`.scratch` 3.6 GB → 549 MB）：

- `petcore-setup-2026-11-02/`（972 MB，旧安装包 + onedir）
- `petcore-packaging-candidate/`（895 MB，2026-10-25 候选构建）
- `petcore-p4c3-distribution/t08/`（896 MB，T08 构建输出；保留 t02/t03/t05/t07/t09
  与 baseline/HANDOFF 等证据）
- `petcore-pack-test/`（53 MB 角色包测试产物）
- `issc/`（186 MB 旧 setup）、`exetest/`（12 MB）、`pyi/`（45 MB 测试包）、
  `sign-test.exe`（15 MB）

保留：`.scratch` 的 issue/handoff 文档、p4c3 的脚本与验收证据、构建/测试日志、
`animations-repo/` 克隆与其它非构建目录；`rel-storage-2026-11-02a/` 未动。

**未验证**

- 未在本机运行新安装包（会覆盖当前安装/数据目录），只做了构建脚本自带的
  `--check --strict` 冒烟；未做安装向导/卸载/升级路径实机验收。
- Smart App Control 的实际拦截行为未单独探针；本构建签名有效，冒烟进程可启动。
- 旧 `rel-storage-2026-11-02a/dsh-pet-core-setup.exe` 仍在，作为上一版回退包。

## L164 — 2026-11-03 — 每日播放池循环 + 点击台词初始句 + 人设卡扩容与重写

**背景**：用户反馈每天 12 句说完后只剩几条候选台词纯随机，当天 12 句不再出现；
点击台词/自言自语的初始台词在编辑框里看不到；人设卡 8000 字上限与 7 张角色卡
（464–589 字）也需要按提供的参考卡重写。

**改动**

- `fun.self-talk/daily_pool.py`：新增 `merge_pool/playback_slot/playback_order/playback_line`。播放池 = 当天 12 句 + `self_talk_texts`，按 `(day, slot,
  cycle)` 逐轮重洗；`index` 仍只有一个整数，`index < len(daily)` 是每日句阶段。
- `fun.self-talk/factory.py`：`_speak()` 在每日句后接 `_playback_line()`；
  champion 不推进游标，配图 caption 按说过推进；设置页编辑框用 `merge_lines`
  补内置初始句，更新「说完后循环」文案与预览头。
- `fun.click-talk/factory.py`：编辑框合并内置初始句，新增「恢复内置」按钮。
- `petcore/config.py`：`click_talk_texts` 1→12 条；`ai_system_prompt`
  4000→20000；`persona_presets.MAX_PROMPT` 8000→20000。
- `examples/petcore-mods/ai.chat/persona_presets/`：爱莉希雅 523→6236 字重写；
  新增波波 7007 字；chizuru/emilia/rem/lin_pianpian/mom/zhuang_fangyi 扩到
  2975–3072 字；去掉 QQ 群聊/工具调用/字数说明；初始 6 张桌宠卡不动。
- 测试：播放池纯函数/运行时/设置页合并/20000 上限/人格结构。

**验证**

- 聚焦：78 passed（self-talk daily + self-talk + ai persona + click listeners）；
  ruff 改动文件 All checks passed。
- 真实 Qt：自言自语编辑框 8 行（自定义 + 7 内置）、点击台词 13 行、恢复 12 条；
  elysia prompt 6233 字、bobo 7005 字、custom 12000 字未被截断。
- 真实进程：`python -m petcore --check --root <temp> --out <temp>` 退出 0，
  menu_template=json，diagnostics=[]。
- 性能：`playback_order` cycle0 8.088 µs / cycle10 61.1 µs；`playback_line`
  64.779 µs；`Config.set` 20000 字 57.267 µs；`PersonaStore.bundled` 14 张
  1.553 ms（runtime 按 mtime 缓存）；14 张 prompt 总量 4,661→32,564 字。
- 全量 pytest：petcore 子集 **3047 passed / 1 skipped in 257.31s**；仓库全量在 `test_bundle_slim.py` 因合成 bundle 缺 Qt6WebView/webview2 先红（与本次无关），随后在 legacy `test_proactive.py` 遇 Windows access violation 崩溃；详见 PR 报告。

**未验证 / 风险**

- 未重建安装包；安装器按 `examples/petcore-mods/ai.chat/*` 递归收录，留待下次出包。
- 播放池只保证相邻不重复，跨轮较远处会再次出现（循环播放的预期行为）。
- 人设卡未逐张跑真实模型对话，只验证 JSON/`{name}`/结构与长度。

## L165 — 2026-11-03 — 0.5.0 unsigned 安装包重建

**背景**：用户要求把 L164 的代码/人设卡改动打成 setup；随后明确要求不带签名。

**构建**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 `
  -Clean -Installer -OutputRoot rel-storage-2026-11-03b
```

- 产物：`rel-storage-2026-11-03b/dsh-pet-core-setup.exe`
  - 大小 **307,985,983 B**（293.72 MiB）
  - SHA-256 `45599A9BBBF364E67D644341BDA85C7031E52F690B5262A3790A6932A7EF2CDA`
  - Authenticode `Status=NotSigned`（setup 与 `dsh-pet-core.exe` 均未签名）
- 构建内 `--check --strict` 退出 0：`version=0.5.0`、`menu_template=json`、
  `characters=1`、`daily_lines=1200`、`builtin_images=24`、`strict=True`、
  `diagnostics=[]`。
- Inno 日志确认安装器压缩了 8 张角色卡（含 `bobo.json`）。
- 构建日志：`rel-storage-2026-11-03b/build.log`。

**未验证**

- 未实机安装（会覆盖当前安装/数据目录），未做安装向导/卸载/升级路径验收。
- 未签名包在本机可运行（`VerifiedAndReputablePolicyState=0`）；其他机器可能弹
  SmartScreen，正式分发应换 CA 证书签名。


## L166 — 2026-11-03 — 4.4.0 反馈三项（工具兜底/提示词上限/聊天图片）+ AI 表情包回复

**背景**：4.4.0 用户反馈三条——模型以为能调工具、长提示词被截断、Markdown 图片
语法被当代码输出。当前 petcore 的现状分别是：不声明 tools 但也不处理 `tool_calls`、
`ai_system_prompt` 在 20000 字静默砍尾、聊天窗把本地图按原尺寸铺开/远程图破图/
GIF 只有首帧。本轮同时新增可选「AI 表情包回复」，图片来自彩蛋目录（用户改过就用
改后的路径），参考 dsh-meme 的 `[表情: …]` 标记 + caption/tags 清单取图。

**改动**

- `petcore/api/chat.py`（+118/−6）：`strip_tool_call_text()` 剥离正文
  `<tool_call>`/函数调用形状 JSON；`_extract_tool_calls()` 读原生 `tool_calls`；
  `finish_reason="tool_calls"` 或无正文时 `end_reason="tool_calls"` +
  `incomplete=True`；普通 JSON 代码块不误删。
- `petcore/config.py`（+17/−1）：`MAX_AI_SYSTEM_PROMPT=20000`；
  `ai_system_prompt` 截断记长度 warning；新增全局 `ai_meme_reply_enabled`（默认关）。
- `petcore/ui/chat/inline_images.py`（新建 186 行）：本地/data 图片抽取与贴纸控件，
  GIF 走 `AnimatedImage`；围栏里只有一张本地图片时解包；远程图留给 Markdown 占位。
- `petcore/ui/chat/markdown_view.py`（+29/−1）：远程 `<img>` 换成 `[图片：alt]`，
  其余注入 `width="240"`。
- `petcore/ui/chat/widgets.py`（+77/−5）：`MessageBubble` 内联贴纸、GIF 只有最新
  一条起播；`set_state` 离开流式态强制重渲染。
- `petcore/ui/chat/quick.py`（+64/−2）：快速对话同一套贴纸（≤160）。
- `petcore/ui/chat/window.py`（+13）：`_animate_latest_images()`。
- `petcore/ui/chat/controller.py`：记忆只存文字，剥掉图片 Markdown。
- `petcore/mods/meme_images.py`（新建 237 行）：彩蛋目录解析、可选
  `meme-manifest.json`、60 张上限、白名单解析（绝不把模型标记当路径）、标记消费。
- `examples/petcore-mods/ai.chat/host/{runtime,prompts,persona_presets,constants,settings_page}.py`
  （+238/−18）：能力边界、`[表情:]` 清单/收尾、历史剥图片语法、设置行与提示词计数器。
- `examples/petcore-mods/ai.chat/mod.json`：1.5.0 → 1.6.0。
- `assets/big_blue_fat_fish/meme-manifest.json`（新建）：24 张 caption/tags/keywords。
- 测试：`tests/test_petcore_meme_images.py`（新建 149 行）、
  `test_petcore_api_chat_stream.py`（+86）、`test_petcore_ai_mod.py`（+236）、
  `test_petcore_ai_persona.py`（+23）、`test_petcore_chat_ui.py`（+78）、
  `test_petcore_quick_chat.py`（+21）。

**验证**

- 聚焦：`pytest tests/test_petcore_{api_chat,api_chat_stream,ai_mod,ai_persona,meme_images,chat_ui,quick_chat,images,animated_image,settings,config_scope,architecture}.py -q`
  → `283 passed in 53.49s`（最新一轮）。
- `ruff check petcore/ examples/petcore-mods/ tests/` → All checks passed。
- `python -m petcore --check --strict` → 退出 0，`strict.problems == []`，
  `builtin_readable=24`。
- 文档门：`tests/test_petcore_docs.py tests/test_pr_report_discipline.py` → 361 passed。
- **全量 pytest 在本机两次被 Windows 原生异常打断**（72% 的旧 `pet/` 测试
  `test_proactive.py`、30% 的 petcore 子集；无 summary），改动落点由上述 283 个
  focused 覆盖；合并前应在干净环境重跑全量。
- 真机 / 性能数字见
  [`PR-REPORT-AI-TOOLS-PROMPT-MEME-2026-11-03.md`](PR-REPORT-AI-TOOLS-PROMPT-MEME-2026-11-03.md)。

**未验证 / 风险**

- 4.4.0 旧线提示词截断的原始根因未复现；本轮只保证 petcore 的 20000 上限可见且不再静默。
- 远程 Markdown 图不自动下载（隐私/分层选择）；需要真实远程图渲染时要另开 `HttpPort` 方案。
- GIF 在 150%/200% DPI 的观感、超大目录（>1000 张）清单扫描耗时需真机/探针确认。
- 原生工具执行未实现；本轮只兜底「模型误输出工具调用」。

## L167 — 2026-11-03 — 两个内置点击音效包 + 自启首帧后装扩展 + 点击反馈抗阻塞

**背景**：用户三项反馈——(1) 把 `Deep!Seek!` / `to鲸wu` 两个音频文件夹做成内置点击音效包；
(2) 开机自启慢；(3) 个别用户点击桌宠 Q 弹/动画/气泡全不出现，换回内置音效后动画与气泡
恢复但没有 Q 弹。

**根因（实测/代码确认）**

- 音效包解析器硬编码 `pack_id == "duck"`；内置 id 白名单在 `petcore/config.py` 与
  `pet/config.py` 各写一份，设置页两条 UI 各自枚举。
- `attach` 段（7 个内置 feature + 用户 mod 导入 + 灵动岛构造）在 `app.exec()` 之前同步跑：
  本机 24 次真实启动 `attach` 中位 **688ms、最慢 3777ms**，而窗口在 381ms 已 `show()`
  → 桌面出现后有一段「点不动」。
- `mouseReleaseEvent` **先同步解析并播放音效**再 `_on_click`：folder 包每次点击 `iterdir`
  + ≤128 次 stat（网络盘/OneDrive 无上限），首个 mp3 播放要新建 `QMediaPlayer`
  （本机实测 **185ms**）；异常还会把整个松手处理打断（Q 弹/动画/气泡一起消失）。
- Q 弹用墙钟计时（`monotonic()` 起算），点击处理里排在其后的点击台词/气泡只要拖过
  `click_squash_ms`，首帧就已经是进度 1.0 → **Q 弹被直接跳过**，动画/气泡照常出现。
- `is_transparent_at()` 没有做 `paintEvent` 的镜像反变换：朝右的宠物有一片可见身体被判
  透明，`PerPixelInputController` 会把整窗设成 `WS_EX_TRANSPARENT`，点击落到下层窗口。
- 拖拽阈值 `DRAG_THRESHOLD=5`（manhattan）比系统 `SM_CXDRAG` 还紧，手抖点击被吃掉。

**改动**

- `assets/sounds/Deep!Seek!/`、`assets/sounds/to鲸wu/`（新增 32 个文件，6.61 MB）：
  11 + 5 组素材，mp3 原样保留 + QtMultimedia 离线转出的 44.1kHz/16-bit PCM wav
  （同名，wav 优先；转换脚本 `.scratch/click-packs-2026-11-03/convert.py`，不入库）。
- `petcore/media/click_sound.py`（+47/−14）：`BUILTIN_PACK_DIRS` 注册表；
  builtin 分支改成「`default` → `click.wav`，其余 id → `assets/sounds/<id>` 目录」；
  内置目录候选进程级缓存（7–12µs/次）；folder 分支补 `OSError` 兜底 + 按目录 mtime
  缓存（首扫 0.29ms → 17.5µs）。
- `pet/click_sound.py`（+56/−14）：同款泛化 + folder 缓存/兜底；`_duck_candidates`
  改成 wav 优先（与 petcore 同口径），`_reset_caches_for_tests` 一并清 folder 缓存。
- `petcore/config.py`（+1/−1，另有 L166 未提交的 17/1）、`pet/config.py`（+5/−1）：
  内置 id 白名单加 `Deep!Seek!` / `to鲸wu`；`pet/config.py` 新增 `_CLICK_SOUND_BUILTINS`。
- `petcore/ui/settings/page_interaction.py`（+19/−10）、`pet/settings_widgets.py`
  （+16/−6）：下拉/标签由同一份注册表生成（`内置 · <文件夹名>`），`_sound_path_text`
  泛化，搜索词补两个包名；未知 builtin id 不再误落 default。
- `petcore/ui/pet_window.py`（+51/−16）：松手不再内联播放音效（token 只做 cancel，
  `_on_click` 里 `singleShot(0)` 播）；`_play_spec` 失败不影响 `start_squash`；
  `is_transparent_at` 走「基准帧矩形 + 镜像」；拖拽阈值 `max(5, startApplicationDragDistance)`；
  预热限量 8 个候选且 `click_sound` 关闭时跳过；`_on_click` 的闸门写 debug 日志。
- `petcore/ui/effects.py`（+17/−3）：Q 弹起点改为「第一次绘制时锚定」，隐藏窗口
  1s 后自动收表（不让 16ms 表空转）。
- `petcore/ui/app.py`（+103/−33）：`attach_window` 拆成 `attach_window_shell` +
  `feature_load_steps()`（内置 feature → 用户 mod → 菜单/灵动岛三拍）；`run()` 在
  首帧后 120ms 起分批加载，`bootstrap`/`config` 两个新分段 + `features` 子段日志。
- `petcore/cli.py`（+6/−1）、`petcore/__init__.py`（+5）：`BOOT_T0` 与 `config_ms` 传入
  `run()`。
- `scripts/build_petcore.ps1`（+4）：`--add-data THIRD_PARTY_NOTICES.md` 与 `LICENSE`
  到包根——此前 petcore 构建不带许可声明，点击音效（duck MIT 正文、两个用户提供包）
  等于裸分发。
- `tests/test_petcore_click_sound.py`（+81）、`tests/test_petcore_interaction.py`（+80）、
  `tests/test_click_sound.py`（+4/−3）：新包解析、两套白名单一致、设置页枚举、
  folder 缓存/异常、Q 弹首帧锚定、松手不内联解析音效、素材失败仍 Q 弹、镜像命中、
  预热限量。
- `THIRD_PARTY_NOTICES.md`（+15）、`docs/PETCORE-SPEC.md`（+1/−1）：新增第 10 节
  登记两个目录的来源与「未附带第三方许可声明」；SPEC 音效包清单同步。

**验证**

- `ruff check petcore/ pet/ tests/...`：All checks passed。
- 相关单测（分组执行）全绿：`test_petcore_click_sound / test_click_sound /
  test_petcore_interaction / test_petcore_click_listeners / test_effects_integration /
  test_petcore_settings_coverage / test_petcore_architecture / test_petcore_config_scope /
  test_config_schema / test_pr_report_discipline / test_petcore_docs`。
- 全量 4 分片并行（597 文件，按 CI 口径忽略 4 个 webm 生命周期文件）：
  **11,570 passed / 10 failed**；10 个失败逐条复核——`test_bundle_slim` ×4 与
  `build_onedir.ps1` BOM ×1 在 HEAD 上本来就红（`slim_bundle.py:112` 要求
  `Qt6WebView.dll` 而测试假 bundle 不生成；BOM 已不在库里），其余 5 个单独重跑全过
  （4 进程并行下的时序抖动）。详见 PR 报告 §3.4。
- 真机 headless 启动（`--root .scratch/run-root`）：
  `启动耗时 bootstrap=392ms config=12ms qapp=51ms lock=54ms host=294ms
  character=303ms attach=304ms restore=314ms`，随后 `扩展加载耗时 features=35ms`；
  复制真实配置/扩展目录（`.scratch/real-root`）：`character=280ms attach=281ms
  restore=296ms` + `features=103ms`。改前同机 24 次真实启动：`attach` 累计中位
  1177ms（窗口 381ms）→ attach 段阻塞中位 688ms、最慢 3777ms。
- 音效解析开销（本机，页缓存热）：内置包缓存后 7–12µs/次；folder 首扫 0.29ms、
  缓存后 17.5µs/次（11 个文件）。
- 播放探针（offscreen，QtMultimedia）：4 个内置包各前 3 个候选 `prepare → True`、
  `play → True`；选中包后 `SoundPlayer._cache` 11 个 `QSoundEffect`、`_players` **0**
  （确认走 wav，不再建 `QMediaPlayer`）。

**构建（setup）**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 `
  -Clean -Installer -OutputRoot rel-storage-2026-11-03d `
  -SignThumbprint 217337C099EC8624AC481BFC9F3E1664D0A442E1
```

- 产物：`rel-storage-2026-11-03d/dsh-pet-core-setup.exe`
  - 大小 **310,460,024 B**（296.08 MiB；较 L165 的 307,985,983 B 多 2,474,041 B，
    即两个音效包的 mp3+wav）
  - SHA-256 `35D4A325018CFB42F65EF527880D77C889817B014F265018239CD945E6B21488`
  - 签名 `Valid`（`CN=DSH Pet Core Dev`，主 exe 同）
- 构建内 `--check --strict`：`menu_template=json characters=1 builtin_images=24
  daily_lines=1200 strict=True`、`diagnostics=[]`、退出 0。
- 包内确认：`_internal/assets/sounds/{Deep!Seek!(22),to鲸wu(10),duck,agent,click.wav}`；
  `_internal/THIRD_PARTY_NOTICES.md` 与 `_internal/LICENSE` 已随包（本轮补的
  `--add-data`，此前 petcore 构建没有分发声明，点击音效素材等于裸分发）。
- 打包产物真机启动（`--root .scratch/pkg-root-d`，12s）：
  `启动耗时 bootstrap=176ms config=9ms qapp=34ms lock=36ms host=262ms
  character=279ms attach=280ms restore=298ms` + `扩展加载耗时 features=922ms`；
  窗口在 279ms 出现，扩展加载在首帧后分三拍完成，无 Traceback/ERROR。

**未验证 / 风险**

- 未在真实桌面（有音频端点）点击试听；`QSoundEffect`/`QMediaPlayer` 的首次设备
  打开耗时只有代码口径（本机 offscreen 无端点）。setup 交付后由用户实测。
- 自启耗时的「解释器引导 + 杀软扫描 977MB 安装目录」段只补了埋点，未做目录精简。
- 用户机器上「有动画有气泡没有 Q 弹」若仍复现，优先看新 debug 日志
  （`click squash disabled by click_squash_enabled` / 飞行状态）与「点击时跳过点击动画」。
- 点击台词/气泡仍留在 `_on_click` 同步路径；Q 弹已不依赖它们，但极端卡顿下点击
  反馈整体仍会晚一拍。

## L168 — 2026-11-04 — 快速对话深色模式黑底修复 + 人设卡角色扮演化与 MyGO/祥子扩卡

**背景**：用户反馈 (1) 快速对话窗口纯黑看不见文字（截图：白 surface 里一块黑色输出区）；
(2) 后加的人设卡回复太短、更像桌宠陪聊，不是「AI 读卡直接角色扮演」；同时新增
5 张 MyGO 卡（千早爱音/长崎素世/高松灯/椎名立希/要乐奈）与 2 张丰川祥子卡
（客服小祥 / 正剧向）。

**根因**

- `QuickChatBubble` 的浅色外观只写在 QSS 里，没有自己的调色板：Windows 深色模式下
  `QScrollArea` viewport / `output_host` 按 `QPalette.Base/Window` 涂底（本机复现：
  `#000000` / `#141414` / `#1e1e1e`），正文颜色写死 `#1f2328` → 黑底黑字。
- 短卡长度段写的是「默认三到八句话」，且缺少角色扮演约束，模型默认走陪聊助理口吻。

**改动**

- `petcore/ui/chat/quick.py`（+96/−3）：新增 `quick_chat_palette()`（Window/WindowText/
  Base/Text/Button/PlaceholderText/Highlight 全量浅色），`QuickChatBubble.__init__`
  `setPalette`；`scroll.viewport()` / `output_host` / `image_host` 关掉自动填底 +
  QSS 透明，保留半透明白 surface。
- `tests/test_petcore_quick_chat.py`（+71）：深色调色板下 grab 像素——输出区亮度 >200、
  文字区存在 <120 的暗像素（属性断言之外的真实渲染检查）。
- `examples/petcore-mods/ai.chat/persona_presets/`：
  - 新增 7 张：`anon`（千早爱音）、`soyo`（长崎素世）、`tomori`（高松灯）、`taki`（椎名立希）、
    `rana`（要乐奈）、`sakiko`（丰川祥子）、`sakiko_cs`（客服小祥），4.1k–4.9k 字/张。
  - 升级 8 张：`chizuru`/`elysia`/`emilia`/`lin_pianpian`/`mom`/`rem`/`zhuang_fangyi`/`bobo`，
    补 `二、角色扮演约定`、长度段改「默认六到八句话」、加厚口癖与场景反应。
  - 统一 11 节骨架；`{name}` 各出现一次且无其它花括号（`str.format` 安全）。
- `tests/test_petcore_ai_persona.py`（+67）：`MODERN_PERSONA_IDS` 15 张 + 角色扮演段/
  六到八句/长度/描述上限/format 安全。
- `packaging/petcore.iss`（+3）：ai.chat **已安装**时升级安装同步包内文件
  （`Check: DirExists(...) and not IsTaskSelected('mod_aichat')`）；未安装仍不写盘。
- `docs/PETCORE-MOD-FORMAT.md`（+29）、`docs/PETCORE-SPEC.md`（+27/−1）：人格卡口径
  （11 节骨架、角色扮演约定、6–8 句、现代卡清单）。

**调研来源**：WebSearch 工具 403、浏览器与 Wikipedia 超时；改用本机可访问的
`moegirl.icu`（萌娘百科镜像）与 Bing 快照，取学校/生日/喜好/口癖/乐队关系/家变经过；
未使用整句原作台词。

**验证**

- `ruff`：All checks passed。
- 相关单测 224 项全绿：`test_petcore_quick_chat / test_petcore_ai_persona /
  test_petcore_ai_mod / test_petcore_chat_ui / test_petcore_chat_views /
  test_petcore_settings / test_petcore_settings_search / test_quick_chat`。
- 深色模式复现（offscreen，QApplication 换深色调色板）：改前 scroll=`#000000`、
  output_host=`#141414`、label 背景=`#1e1e1e`；改后三者均 `#fcfcfe`，文字区最暗像素
  lightness=36（可见）。
- 21 张人格卡逐张校验：JSON 可解析、id 唯一、description ≤160、`{name}` 唯一且
  `format()` 可执行；15 张现代卡 ≥3500 字、11 节齐全。
- 长度口径收紧：6 张升级卡与 anon/taki/rana/sakiko 里「闲聊两三句也行 / 一句就够 /
  只回一句」这类退路已逐条改写为「仍按六到八句走」；bobo 允许一两声「？」但整段仍要 6–8 句。

**构建（setup）**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 `
  -Clean -Installer -OutputRoot rel-storage-2026-11-04a `
  -SignThumbprint 217337C099EC8624AC481BFC9F3E1664D0A442E1
```

- 产物：`rel-storage-2026-11-04a/dsh-pet-core-setup.exe`
  - 大小 **310,520,704 B**（296.14 MiB）
  - SHA-256 `3274DDE571F270B549F47EFB80751635ACAAF68999CFDEE9EF4D89B967959B55`
  - 签名 `Valid`（`CN=DSH Pet Core Dev`，主 exe 同）
- 构建内 `--check --strict`：`menu_template=json characters=1 builtin_images=24
  daily_lines=1200 strict=True`、`diagnostics=[]`、退出 0。
- Inno 日志确认 22 个 `persona_presets` 文件全部压缩进包（7 张新卡 + 14 张旧卡 + loader）。
- 打包产物真机启动 12s（`--root .scratch/pkg-root-11-04`）：
  `启动耗时 bootstrap=176ms config=8ms qapp=36ms lock=39ms host=245ms
  character=263ms attach=264ms restore=285ms` + `扩展加载耗时 features=1061ms`，无异常。

**未验证 / 风险**

- 未在真实深色模式桌面上截图确认（offscreen 像素级复现已覆盖同一代码路径）。
- 新卡的实际对话质量取决于所选模型；未做多轮真实模型试聊。
- 调研为镜像资料 + 模型知识，未逐条对照官方设定集；若发现设定偏差按用户反馈再改。
- 客服小祥是社区梗向卡（客服话术 + 本人），不是官方剧情角色。

## L169 — 2026-11-05 — QQ 桥接修复 + 两份外部产物审查

**背景**：用户给来《桌宠5.0完整实录-脱敏版》（`.md`/`.docx` 同一份）与两个 zip：
`petcore-补丁包-20261104`、`petcore-加固版源码-20261104`。要求修 QQ 桥接，并评估
两份产物「择善而从」。

**根因**

- 实录 Bug 1 的真正断点不是 Windows 凭据管理器同 TargetName 覆盖，而是
  `QqSettingsPage._credentials()` 读 `host.credentials`；`CoreHost` 只暴露
  `api_credentials`（`petcore/ui/app.py:420`），设置窗代理转发后仍是 `None`。设置页
  永远走「钥匙串不可用」分支，点「生成/保存」什么都不写；运行时
  `HostPorts.credentials` 是同一个实例，token 实际能生成，只是设置页看不见、复制
  不了。实录的明文 `secret_store.py` 是误诊后的绕过，不采纳。
- 实录 Bug 2 的裸 `Authorization: <token>` 是真缺口（NapCat HTTP 客户端形态）；
  `?token=` 的「路径把 query 算进去」不成立：`WebhookServer` 用
  `urlsplit(self.path).path` 比较，query 已剥离。
- 实录 Bug 3 是全屏自动隐藏的既定语义（`set_visible(False)`，气泡随宿主收起）；
  不改行为，只补设置页提示与 debug。

**改动**

- `examples/petcore-mods/im.qq/host/settings_page.py`（+51/−14）：`_credentials()`
  改为 `api_credentials` 优先；新增 `_store_credential()` 写入后 `persisted()` 回读；
  `_save_token`/`_rotate_webhook_token` 失败时明确报「未持久化」，不再谎报成功；
  `_refresh_status` 补钥匙串可用性；补四种鉴权形式与全屏气泡提示。
- `examples/petcore-mods/im.qq/host/runtime.py`（+16）：生成 token 后 `persisted()`
  校验；未持久化时 warning（不打印 token 值），已存在 token 不重复生成。
- `petcore/net/webhook.py`（+9/−4）：接受裸 `Authorization` 与 `?access_token=`；
  POST/GET 路径容忍一个尾斜杠；仍常量时间比较、不记 token/查询串。
- `petcore/api/credentials.py`（+11）：只读 `backend_name()`。
- `petcore/cli.py`（+11）：`--check` 增 `credentials: {backend, available}`。
- `petcore/ui/app.py`（+8/−1）：气泡因窗口隐藏/设置窗打开被丢弃时记 debug。
- 采纳补丁包 4 修：`petcore/storage/roots.py`（+13/−2，schema 非数字转 `RootsError`、
  旧根必须是绝对路径且 ≥2 段）、`petcore/mods/install.py`（+25/−4，四处
  `os.replace` 统一退避）、`petcore/chat/history_buckets.py`（+10/−8，坏时间戳统一
  按 0，排序不炸）。
- 测试：新增 `tests/test_petcore_qq_settings.py`；`test_petcore_webhook/qq_mod/
  roots/history_buckets/install/api/cli` 各补回归。
- `tests/test_petcore_installer.py`（+10/−1）、`tests/test_petcore_installer_mods_opt_in.py`
  （+11/−0）：L168 的 ai.chat「已装升级同步」行带 `DirExists + not IsTaskSelected`，
  按既有安装例外放行，修掉两条「扩展未绑 Task」误报（该行不会让全新安装多装东西）。

**审查结论**

- 补丁包 4 个缺陷在当前 HEAD 全部复现并采纳；`guardrails/` 不采纳：基线按另一棵树
  生成（本树 `ui/chat/quick.py` 455 行 / `QuickChatBubble` 26 方法未登记；卫生基线 0
  vs 本树 325 处 `time.sleep`、74 处 `sys.modules[...]`；分层规则把
  `top -> petcore.contracts.*` 判成反向依赖）。
- 加固版源码整体不采纳：起点 `d098a5f`、本树多 5 个提交、579 vs 254 个 py、308 个
  文件不同、`ui/app.py` 1963→612 行重写、不含 `mods/`/`examples/`、QQ 链路零修复。
- 实录的明文文件凭据与 8792 代理不采纳。

**验证**

- 聚焦 8 文件：`126 passed in 21.29s`；修前新增 13 条回归红（`?token=` 端到端那条
  修前即绿，证明 query 路径本来就通）。
- `ruff check petcore tests examples/petcore-mods/im.qq`：All checks passed。
- 真实 loopback：裸 `Authorization` / `Bearer` / `?token=` / `?access_token=` /
  尾斜杠均 200，错误裸头 401，handler 4 次；真实 Windows 凭据后端双条目往返
  （临时 service）两条都读回并删除；`--check` 报
  `WinVaultKeyring / available=true`。
- 全量 `pytest -q` 在 73% 处原生崩溃（`EXIT:139`，两次同点），崩点为 legacy
  `tests/test_quick_chat.py::test_switch_character_moves_session_and_prompt_to_new_character`；
  该用例单独 9 passed、与本次新增测试组合 13 passed。按本仓库既有登记（**L137**）
  这是旧套件顺序性环境问题，与本次改动无关。
- petcore 门禁：`pytest -q tests/test_petcore_*.py tests/test_architecture.py
  tests/test_pr_report_discipline.py tests/test_ci_workflows.py` =
  **3559 passed, 1 skipped in 229.68s（EXIT 0）**；修前那两条
  `tests/test_petcore_installer*.py` 误报已按上面的既有安装例外修掉。
- 未验证：本机无 NapCat/QQ，真实 OneBot 网关整链未端到端；全屏游戏上气泡隐藏依赖
  既有 `fullscreen_hide` 语义。

**文档**：`docs/PETCORE-MOD-FORMAT.md` §8.2；
`docs/PR-REPORT-QQ-BRIDGE-AND-UPSTREAM-AUDIT-2026-11-05.md`（含修改文件/性能/实机三节）。

## L170 — 2026-11-05 — 0.5.0 签名安装包（含 L166–L169）

**背景**：用户要求「编译一个 setup」并推送。工作树含 L166–L169 的未提交改动；
本条目只记录构建产物与门禁，不改代码。

**构建**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 `
  -Clean -Installer -OutputRoot rel-storage-2026-11-05a `
  -SignThumbprint 217337C099EC8624AC481BFC9F3E1664D0A442E1
```

- 产物：`rel-storage-2026-11-05a/dsh-pet-core-setup.exe`
  - 大小 **315,747,992 B**（301.12 MiB）
  - SHA-256 `5d9abf14f25d00823a3cefca2ffec7a418efaee379a598747ff56eabe4b42077`
  - 签名 `Valid`（`CN=DSH Pet Core Dev, O=DSH Pet, C=CN`，NotAfter 2029-10-22）
- 构建内 `--check --strict`：`menu_template=json characters=1 builtin_images=24
  daily_lines=1200 strict=True`，退出 0。
- Inno 编译成功（117.188 s）；`IsTaskSelected` 有 Inno 6 的改名提示
  （`WizardIsTaskSelected`），不阻断构建。
- 未实机安装；setup 与 onedir 均留在 `rel-storage-2026-11-05a/`（`rel-*/` 已在
  `.gitignore`，不入库）。

**验证**

- petcore 门禁：`3559 passed, 1 skipped in 229.68s（EXIT 0）`。
- `ruff check petcore tests examples/petcore-mods/im.qq`：All checks passed。
- 仓库全量仍在 legacy `tests/test_quick_chat.py::test_switch_character...` 原生崩溃
  （`EXIT:139`，L137 已登记的旧套件顺序性问题）；该用例单独 9 passed。

## L171 — 2026-11-05 — v4.3–v4.4 功能对照与重写记录

**背景**：用户要求把 4.3 以来的功能对照、core/mod 归属、未做项与重写方式写成一份
可查文档，供后续对齐与交接使用。

**文档**

- 新增 `docs/PETCORE-V43-V44-PARITY-2026-11-05.md`：v4.3.0–v4.4.0 功能矩阵
  （已做/core、已做/mod、未做、形态不同）、7 个内置 feature + 12 个可安装 mod 清单、
  多屏/多宠、聊天、AI、设置/菜单、素材、语音、识屏、记忆、扩展、灵动岛、QQ 的
  重写记录，以及本轮 setup/提交证据。
- `docs/INDEX.md` 登记；`PETCORE-FUNCTION-MATRIX-2026-10-22.md` 标为历史快照，
  在「疑似重复」小节登记新旧关系（当前口径以 2026-11-05 快照为准）。
- 无运行时代码改动。

**结论摘要**

- 真缺口：HDR 截图、AI 通用时间感知、foobar2000 窗口标题源、设置 Ctrl+F、
  4.4 场景扮演、分层记忆 v2、聊天分页、非 Windows 平台层。
- 形态不同：统一 16 项功能页（改为 12 mod + 7 内置 feature + 安装器任务）、
  聊天窗关闭销毁（petcore 隐藏复用）、Android（独立 Java 应用）。

## L172 · 2026-11-07 · Linux/macOS 源码适配与候选构建入口

**范围与理由**：按批准方案实现 `platform/desktop`、`x11_input`、`input_region`、
`macos`、`window_policy`、用户级 autostart、`engine/viewport` / `ui/pet_surface`，
接入 PetWindow/气泡/灵动岛/菜单/恢复窗口/设置诊断；补 strict 资源门、专用 POSIX
构建/签名/原生二进制检查/候选 workflow，以及平台与原生自动化测试。
逐文件意图和增删数字见 [本批报告](PR-REPORT-PETCORE-POSIX-2026-11-07.md#二修改文件说明)，
历史 #39/#383/#137/#321/#335/#354/#418/#71/#432/#22 映射与操作命令见
[PETCORE-POSIX](PETCORE-POSIX.md)。用户原有架构图修改保留，未提交/推送/合并。

**验证**：新增平台/窗口/菜单/构建缺陷先红后绿，随后覆盖隐藏断连、Mac 轮询释放、
右键两种顺序、Qt 原生菜单关闭信号、四边/负坐标/DPR。Windows 原生 14 条通过，
`--check --strict` 返回 0。Qt 输入微基准每档 1000 次：256/512/1024 平均
0.512/1.079/3.095 ms；10,000 次缓存刷新无新提交。Windows DPR1.5 的设置原生抓图
发现并修复窄窗说明裁切。完整命令、全量/架构/文档门与高负载三遍结果以报告为准。

**状态与风险**：用户明确「先做，VMware 装好后告知」；Linux/macOS 产物与桌面、
Spaces、IME、自启登录、混合屏及长时性能待 VM。#383 未合并、#418 关闭未合并，
不继承它们的验证结论。已知独立 HTTP 503 测试在未改代码上失败，不伪造全绿。

## L173 · 2026-11-07 · POSIX 能力界面与验证收口

**范围与理由**：GPU/FPS 勾选、SAPI 音色/试听、录音设置及两种聊天的话筒按钮接入
共享平台能力；保留跨平台保存的选择、不可用麦克风编号与原始名称。Cocoa 策略只在
真实 Cocoa 安装，窗口引用改为弱引用，避免给其他 QPA 增加无效的事件过滤器。

**验证**：能力界面 3 项先红后绿，另复现并修复麦克风名被不可用显示后缀污染。
设置/语音/聊天/ASR 组 145 passed；Windows 原生语音页浅/深、720/1100 抓图。
Qt 时序两组分进程在 16 worker / CPU 100% 下各复跑三遍，每轮 34+114 passed，
六个进程退出 0。标签布局回归直接测试 AboutPage，完整 SettingsDialog 仍由设置族
和原生 UI 探针覆盖；早期压力下 Qt 原生收尾挂起保留记录，未证明已修复。
完整数字、失败基线、整仓 WebM 原生崩溃和 VM 限制均见
[POSIX 交付报告](PR-REPORT-PETCORE-POSIX-2026-11-07.md)。未提交/推送。
最终累计门禁 3613 passed / 3 skipped / 1 既有 HTTP failed（269.84 秒），ruff、
`--check --strict` 与差异空白检查通过；不宣称整仓全绿或原生包验收完成。

## L174 · 2026-11-08 · Ubuntu 原生验收首轮与恢复窗口退出修复

**环境与证据**：Ubuntu 24.04.5 x86_64、GNOME Wayland/XWayland、Python 3.12.3、
Qt 6.11.3，VMware 4 vCPU/4 GiB。通过专用 SSH 密钥传送当前脏工作树快照；
首次源码包 SHA256 为 `f09571f2f34e44f8a1fb8c451942aaed4276bcbe651c8992c0bca328cf33cae5`。
真实桌面和 Xvfb 的跨进程输入各 1 passed/1 Cocoa skipped；POSIX 组 53 passed，
源码 `--check --strict` 退出 0。真实右键菜单首次点击打开设置，窗口激活/获得焦点，
IBus libpinyin 经按键提交“中文”、Esc 取消；三档缩放 × 四边的 12 项原生视口均在
工作区内。完整性能、安装/登录自启、macOS 与候选构建仍在验收中。

**缺陷与修复**：首轮实际无托盘，RecoveryWindow 的 closeEvent 一律 ignore，导致
QApplication.quit 也被拒绝。独立进程回归先以 watchdog 退出码 73 失败；修复后只在
host 已进入退出状态时接受关闭，普通标题栏关闭仍最小化。Windows 回归 2 passed，
Ubuntu xcb 独立进程 1 passed。后两轮系统托盘已可用，未复现停顿，不能据此掩盖首轮。

**测试可移植性**：Linux 广泛回归首轮 3579 passed/18 skipped/20 failed（219.98s）。
修正 15 个既有测试文件的操作系统边界注入、路径分隔符、中文字体/时间字形假设，
以及依赖被忽略的本地生成 spec 的资源门；全部 20 个失败项随后通过。保留 Windows
专有能力的假 OS 测试与 POSIX 不支持矩阵，不把 Windows 能力移植到 Linux。Windows
相关 338 项通过（14.07s）。Linux 累计 petcore + 架构/文档守卫 3600 passed/18 skipped
（214.11s，退出 0）。逐文件增删见交付报告表；Windows 累计/压力门继续复核。

**自启进度**：用户 XDG 条目重复启停、中文/空格解释器和数据根、独立 instance 的
读写通过；已真实注销，重新登录检查尚未完成。VMware 截图可读但自动鼠标/按键无
响应，重连后仍然如此；SSH 正常，已请用户协助登录，不把这项工具障碍归为产品失败。

**范围**：产品代码仅补 RecoveryWindow 退出条件；新建子进程回归位于
test_petcore_desktop_shell.py。临时探针、原始日志、截图、样本位于
`.scratch/petcore-posix/vm-2026-11-08/`（不提交）。用户原有架构图修改保留，未提交/推送。

## L175 · 2026-11-08 · 导出源码构建身份与累计复核

**问题与实现**：VM 收到的是工作树快照，没有 `.git`；原候选脚本会在归档之后因
`git rev-parse HEAD` 失败而中止。构建器现在在构建前对代码、资源、依赖声明和构建
脚本生成 `source-files.json` 与内容 SHA256，归档前复核源码未变。有 Git 时另记
HEAD/dirty；导出目录明确记 null，不伪造提交号，也不读取父目录仓库。候选 workflow
一并上传清单。文件哈希分块读取，未向桌宠运行期增加工作。

**验证与成本**：两个导出/修改/缺失输入回归先失败，随后 Windows 打包与 workflow
组 71 passed，Ubuntu 打包组 8 passed，ruff 通过。Ubuntu VM 三次实际扫描 706 文件、
119450303 字节，耗时 0.539/0.171/0.176 秒；每次构建前后各扫描一次，无新常驻线程或
网络请求，新增成本是构建期读取文件和写一份证据清单。逐文件增删见 POSIX 交付报告。

**累计结果**：L174 的 Windows 累计回归 3614 passed/3 skipped/1 既有 HTTP failed
（295.17s，正常退出 1）；Linux 3600 passed/18 skipped。新窗口组 35 项、相关组
114 项分别满载复跑三遍：Linux 4 workers、CPU 平均 99.90%；Windows 16 workers、
CPU 100%；全部六组正常退出 0。导出身份两项回归在上述累计运行后新增，单列验证。
Ubuntu 22.04.5/glibc 2.35 容器已经实际启动，构建工具环境准备中；不是候选包验收。
VMware 自动输入无响应后，改用 SSH 调用 Linux 虚拟键盘完成真实重登；会话 158
中桌宠自动启动并可见，中文/空格路径保持，测试自启条目已移除。构建工具镜像已完成；
macOS 正在启动，原生验收待继续。未提交/推送/发布。

## L176 · 2026-11-08 · POSIX 随包角色资源禁止运行期改写

**发现**：帧序列首跑供给只检查 `os.access(W_OK)`；用户拥有的 `.app` 通常可写，
会在签名目录内生成帧序列。Linux onedir 的 `_internal` 同样不应成为运行期缓存。
`paths.is_read_only_bundle_path()` 识别整个 macOS `.app`（含 Frameworks/Resources
链接目标）和 Linux `_MEIPASS`。直接供给入口及后台线程入口均拒绝这些目录；已有
合法帧序列仍可读取，缺失时沿用 auto 的 WebM 回退。外部用户角色包继续按原路径供给，
Windows 和源码运行的供给行为保持原有契约；编码档位、世代判据及旧 `pet/` 未改。

**先红后绿**：可写目录的两平台写入/后台起线程回归共 4 failed，外部角色包对照
2 passed；修正后供给与 POSIX 打包组 16 passed（1.24s），ruff 通过。
这是 OS 边界模拟与真实临时目录的回归，不冒充已执行 macOS codesign 验证。
随后路径、角色包、渲染、架构与文档相关组 459 passed（9.42s）。逐文件增删归入
POSIX 报告；本批累计/native 门和随包默认素材实测继续。

**开销**：检查只在供给请求/启动时执行，不进入每帧或稳态定时器；命中只读包后不建
供给线程、不启动编码子进程、不写资源。正式 VM 性能和冻结包安装验证仍未完成。

## L177 · 2026-11-08 · 整仓回归与首轮 Linux 候选构建修正

**实测发现**：Windows 整仓正常退出 1，11722 passed/23 skipped/8 failed（1801.08s）。
没有重现上一轮原生崩溃，但不能据此宣称已修复。测试采集先于 L176；完整日志/XML
保留于 POSIX VM 证据目录。五项旧打包、既有 HTTP、历史文档品牌检查各有失败，
另有 ASR 取消测试在 worker 清空 recording 后、Qt 排队信号送达前提前断言。

**修正**：ASR 产品通道不变；测试同时等结束状态和结果信号，等待器使用 QEventLoop/
QTimer 与 10 秒预算。原失败在整仓日志，修正后 ASR/供给组 22 passed（19.82s），
Windows/Linux 各 22 项满载三遍均正常退出 0，CPU 均值分别为 100%/99.925%。
Ubuntu 22.04 候选首次实际执行时 Qt 配置报 OpenGL
功能测试失败：关闭 FEATURE_opengl 不会把 INPUT_opengl 设置为 no，Qt 仍执行强制
诊断。Fcitx 构建入口补显式 INPUT_opengl=no；构建镜像实际缺少 libx11-dev，workflow
补依赖，脚本在 Qt 编译前做 pkg-config 前检。保留失败目录，再用新输出原生复核。
这只改构建参数，不增加桌宠运行期开销；候选包未生成，不能列作构建通过。

**证据边界**：cgroup 性能采样器已完成原生短测（completed=true、退出 0），单/四宠
拖动持续、隐藏可见数为 0、输入无降级；该次与依赖下载并行，仅验证采样器，不算
3×60 秒或 30 分钟性能结论。逐文件增删归入 POSIX 报告，正式采样仍待运行。

## L178 · 2026-11-08 · 动图事件同步与 Qt 构建依赖补齐

**累计结果**：L176/L177 后 Windows petcore 与守卫 3622 passed/3 skipped/1 既有
HTTP failed（290.03s）；Linux 为 3607 passed/18 skipped/1 animated_image failed
（243.68s）。Linux 该轮与 Qt 编译并行，原始失败与 XML 保留。动图测试固定等
300ms 后检查当前帧>=1，循环动画此时可以已经回到首帧。现改为真实事件循环等待
frameChanged 的次帧事件，10 秒预算；不修改动画产品代码。两端 ASR/供给/动图相关
组各 31 passed（Windows 2.65s，Linux 3.16s），各满载三遍也均正常退出 0；Windows
CPU 100%，Linux 99.931%（同时有 Qt 编译），逐轮耗时/命令见交付报告。

**原生依赖探针**：Ubuntu 22.04 最小构建容器内 ldd 报缺 libGL.so.1/libpulse.so.0，
实际 import QtGui 抛 ImportError、退出 1。workflow 构建依赖补 libgl1/libpulse0，
容器补齐后 import QtGui/QtMultimedia 退出 0；PipeWire 可选加载警告保留，不能据此
宣称音频实播通过。Qt 头文件/工具还在原生编译，尚无候选包；没有降低 ABI/ELF 门。

**开销与边界**：本批只改测试同步和构建依赖，不向桌宠增加运行时代码、线程、写盘
或网络操作；最终随包依赖及体积以构建审计为准。逐文件增删见 POSIX 报告。正式
性能采样前另用独立进程散列实际代码/资源和 harness，避免身份扫描污染被测 RSS。

## L179 · 2026-11-08 · Fcitx 插件版本元数据与精确构建来源

Ubuntu 22.04 候选第二轮已完成 Qt 1593 项/Fcitx 22 项编译，但元数据校验失败。
Qt 6.11.3 的 QPluginMetaData::Header 只存 major/minor，QFactoryLoader 重建补丁号 0；
实际插件 version=396032（6.11.0）。原先要求其等于完整 6.11.3 的判断有误。
构建及冻结诊断共用 fcitx_problems：元数据检查 major/minor，完整版本由同版本
源码标签、提交、qmake QT_VERSION 与最终插件 SHA256 清单共同核对；缺清单或摘要
变化仍失败。可指定编译缓存，但必须复核远端、标签/HEAD、干净源码，再重新配置/编译。

回归先 8 failed（接口未实现），修正后打包/工作流 79 passed（1.03s），ruff 通过。
本批只在构建及 --check 中散列插件，不增加动画帧路径、常驻线程或网络；原生候选
复核和实测成本继续记录至 POSIX 报告。逐文件增删也归入该报告。

## L180 · 2026-11-08 · 最小 Linux 构建环境的桌面动态依赖

候选第三轮 Fcitx 构建来源校验、PyInstaller 均通过；原生审计遍历 317 个 ELF，
发现 GTK/Pango/Cairo、Wayland cursor/egl、Xrandr 和 speechd 未解析。workflow 补齐
libgtk-3-0/libspeechd2/libxrandr2/libwayland-cursor0/libwayland-egl1；没有放松审计。
Ubuntu 24.04 对同一冻结目录执行 --check --strict 退出 0，Fcitx build_matches/loaded
都为 true，但尚不能当作 Ubuntu 22.04 产物已通过或桌面输入已验收。第四轮在补齐
依赖的新容器重新构建，原失败审计保存。只改构建依赖与文档；包体/运行开销以实测
为准，逐文件增删及验证结果归入 POSIX 报告。

## L181 · 2026-11-08 · 冻结 Linux 隔离宿主 GIO 扩展

候选第四轮完成：345 个 ELF 的架构/glibc/动态依赖审计无问题，冻结 strict 无问题；
412377385 字节，SHA256 574979be8ae25332eaba10649643f6bcfc293b0610fbd2499ae9d3a8f4c857cb。
真实 GNOME 外部鼠标完成首击设置、IBus 中文提交、取消及正常菜单退出 0；Fcitx 也
实际显示候选框、提交中文并正常退出。首轮 Fcitx 驱动把 --check 与 -s 合并造成
选中仍为 keyboard-us；分开执行切换后通过。保留失败与纠正证据，不改产品来迁就
测试。源码模式先前焦点超时由等待映射/活动窗及清除 AT-SPI 缓存解决。

冻结 GUI 日志另发现宿主 GVfs 模块缺 g_task_set_static_name 符号：22.04 随包 GLib
误载 24.04 系统模块。prepare_environment 仅在冻结 Linux 下设置包内 GIO_MODULE_DIR
并去掉 GIO_EXTRA_MODULES，构建器创建空的独立模块目录。保留 GIO 本地实现，源码
运行沿用系统设置；不提供宿主 GVfs 远程卷扩展。回归先 1 failed，修正后平台/打包/
工作流 90 passed（1.55s），ruff 通过；新候选需再次实机复核。来源说明与逐文件
增删、实测开销归入 POSIX 报告。

## L182 · 2026-11-08 · 冻结 Linux 的文件选择器使用随包 Qt

L181 后 Linux petcore/架构/文档累计 3617 passed/18 skipped（229.11s），候选第五轮
345 ELF 与 strict 全过；中文/空格路径重复注册、移除、4→5 替换均保留包外数据摘要。
文件选择器进一步触发 GTK IBus 宿主模块缺 g_task_set_static_name。平台窗口策略
在冻结 Linux QApplication 创建前设置 AA_DontUseNativeDialogs，让 Qt 选择器沿用
随包 Qt 输入法；其他平台与源码运行不改。三个分支测试先红，平台/窗口/桌面壳/
打包组 65 passed（2.78s），ruff 通过；第六轮候选重建后仍需真实选择/取消复核。

锁屏后 loginctl unlock-session 的截图曾退化为 1×1 黑图；发送授权测试 VM 的真实
uinput Shift 后恢复 1280×800 可见桌面。该探针支持显示未唤醒的解释，不能把黑图
当作 petcore 渲染失败或完整桌面证据。正式性能前要求未锁定且截图可见。
开销仅启动时一次 Qt 属性设置，无新增线程/网络/磁盘；逐文件增删与实测归入报告。

## L183 · 2026-11-08 · Linux 安装候选与真实登录自启

第六轮候选 412375065 B，SHA256 0bf0116acd32d3c449ec11a031645bc893ebf0686edb9e5acfeb6f472a7aab3a，
审计与 strict 通过，本机拷贝摘要一致。Ubuntu24.04 GNOME 的外部驱动确认首次菜单
设置、Qt 文件选择打开/取消、IBus 中文提交和菜单正常退出 0；无先前 GTK/GIO ABI 错误，
仍保留 AT-SPI warning 与部分英文按钮限制。中文路径升级保留包外数据；冻结自启反复
启停后真实注销登录，19:15:20 会话建立，19:15:22 程序启动，截图确认可见。测试自启
已移除。运行后与归档逐文件比对 1290 文件/866619483 B，无新增、缺失、变化。

本批只补验收文档，未改运行代码；详细命令、产物身份、截图、逐文件增删见 POSIX 报告。
完整性能与最终门禁继续，Mac 按用户要求暂缓；不能据这些结果宣称全平台验收完成。

同批补充原生应用入口、GNOME 托盘首次设置、隐藏恢复和穿透恢复：实际 uinput
点击，X 服务端输入矩形 234→0→234，退出后 PID 消失，临时设备已释放。工具的
继承 stdout 与 psutil 单参数拆分问题单独记录。H 源码 Linux 3620 passed/18 skipped
（221.45s，退出 0），GNOME 原生输入 1 passed/1 skipped（1.41s）；文档守卫
369 passed（3.66s），ruff/diff 检查通过。

最终整仓正常退出 1：11741 passed/23 skipped/7 failed（1615.59s），均为前次记录的
旧打包/历史文案/Windows HTTP 环境项，未放宽断言。19:32:53 在其结束后开始 Linux
正式性能采样，源代码与 H 一致，原始数据与摘要另存；完成前不填最终性能结论。

## L184 · 2026-11-08 · Linux 候选与 24 组原生性能

单/四宠 × 待机/动画/拖动/隐藏，各 3×60–61 秒完成，无输入降级；拖动采样全部保持
捕获，隐藏输入区域更新为 0 且解码停止。应用 CPU 单宠 3.43%–20.82%、四宠
4.03%–50.61%（一核 100%）；全树 CPU 与 RSS/线程/区域成本详表、原始摘要见报告
第十节。没有改前同环境基线，不宣称整体提升；短样本不能证明长期无内存增长。

用户明确取消 30 分钟内存观察后，20:02:31 经托盘退出；应用 run() 返回 0，完整驱动
因未完成长样本退出 1，原始状态与取消记录保留，未改写成全程成功。测试进程和 unit
已清理。第六轮候选及 SHA、安装/托盘/自启证据已归档；Mac/多屏/KDE/Hyprland 等
未验边界明确列出。Windows 整仓 11741 passed/23 skipped/7 既有 failed，非全绿。
本批只更新文档与实测证据，产品代码未变；逐文件增删由报告清单统一记录。
收尾文档/报告守卫 369 passed（16.56s），ruff/diff 检查通过；无运行码变化，不重复整仓。

## L185 · 2026-11-08 · Linux 里程碑提交范围与 macOS 继续

用户已知整仓 7 项既有失败后要求推送 Linux，再继续 macOS。Linux 与窗口策略、能力、
自启、构建共用 POSIX 入口；提交保留其依赖的既有 Cocoa 分支，仍明确 macOS 尚未
原生验收，后续专项修改单独记录。67 个任务文件按报告清单提交，架构图两个原始修改、
`.scratch`、二进制产物和凭据排除。使用当前功能分支，远端预检与 HEAD 同步；不合并
或发布 Release。运行代码未改，沿用 L182–L184 的完整回归/压力/原生证据，文档另检。
暂存检查发现 menu_dispatch.py 多余的文件末尾空行，已去掉；无行为变化。

## L186 · 2026-11-08 · macOS 截图层 Spaces 策略与原生门

Linux 里程碑已推送 8e82fb0c。续查 #321/#335/#418 后发现截图 SelectionOverlay
未接入 Cocoa 策略、直接激活的遗漏；在 Windows 的真实 Qt 事件循环与 Cocoa 边界
替身中，激活前检查先红 1 failed，补 install(passive=False) 与同步 apply 后绿。
保留键盘能力，Show/句柄重建重放；不引入全进程激活拦截。原生测试增加真实句柄
重建和截图层激活时的 Spaces/键盘/Esc 检查；尚未在 Cocoa 运行。

相关 90 passed/3 skipped（4.02s），66 项时序族 16 CPU worker 满载三遍通过，
CPU 样本均 100%，pytest 4.23/3.93/4.03s。非 Cocoa 两入口成本 3×100000 次测为
523.544/528.216/532.952 ns/对；不作为 Mac 原生成本。整仓与最终文档门继续。
Mac 已恢复到登录页，但 SSH 10061、Tools 未运行、自动输入无效，已请求用户登录并
开启远程登录；未宣称原生完成。逐文件增删、性能限制与命令见
[macOS 专项报告](PR-REPORT-PETCORE-MACOS-2026-11-08.md)。30 分钟内存观察仍按用户要求取消。

用户启用 SSH 后确认 Mac 为 15.8.2 x86_64，用户目录部署 Python3.12.16/Qt6.12.0；
Cocoa 结构门 2 passed/1 skipped（6.80s）。录屏/输入权限未授予，用户会话自动锁定，
实际可见交互继续等待解锁；不能用缓存的 VMware 画面代替系统锁屏探针。
Windows 整仓 11743 passed/24 skipped/8 failed（1581.50s），除既有七项外新增一次
本地 HTTP ConnectionResetError；未变动的市场安全族单独复跑 26 passed（13.17s），
保留整仓失败、未声称已修复。Mac offscreen 累计继续，逐文件与原始记录见专项报告。

## L187 · 2026-11-08 · Mac 首轮累计回归与字体/时区修正

Mac x86_64 / Qt 6.12.0 offscreen 累计 3614 passed/19 skipped/9 failed（392.36s）。
六项旧测试假设所有平台都是 Tool 或直接 raise_；改验 macOS 普通窗口与实际被动
置前策略，仍执行原平台分派。另三项逐一复现：气泡 CJK fallback 高度不足、扩展
筛选行把窄内容撑宽、社区时间戳丢弃 offset。QLabel heightForWidth 兜底实际排版；
筛选控件用既有 expand 行；缓存时间按 UTC 比较，历史无 offset 时间保留本地语义。

新时区回归 Windows 先红 3 failed/2 passed；Mac 字体/窄窗 focused 先红
4 failed/1 passed，修正后六族 89 passed/1 skipped（16.34s）。原生 Cocoa 修正前
四档短文本已是 4 passed（19.61s），不能把 offscreen 字体缺陷描述为原生已复现。
完整复跑、Cocoa 布局截图与成本记录继续；逐文件增删见
[macOS 专项报告](PR-REPORT-PETCORE-MACOS-2026-11-08.md)。不改设置键、保存/取消或配色。

## L188 · 2026-11-08 · Cocoa 窄窗截图复核

L187 旧几何门已绿，但真实 Cocoa 控件截图显示 720×500 仍有 21px 横向溢出，
复选框右侧被裁。新增实际控件边界与零横向滚动回归，Cocoa 先红 1 failed（29.64s），
将「允许功能扩展」也改用既有 expand 行后绿 1 passed（29.58s）。不修改全局
SettingsCard、设置语义或其余页面；继续复核最终 720/1100 图片。L187 累计仍按其
冻结源码范围运行，L188 仅两行布局变化，补相关设置/关闭/几何门并分别记录。

D 最终快照（4789f1a3…）1989 文件复核 changed=[]；Mac 累计 3632 passed/19 skipped
（234.19s），4 worker 满载三遍各 117 passed/1 skipped，CPU 均值 99.329%。
Cocoa 最终 720/1100 图片已检查，横向溢出均为 0；Windows 85 项设置相关通过，
459 项文档/架构通过。用户已解锁，但录屏/自动输入权限仍待正常系统确认。

## L189 · 2026-11-08 · 无窗口 macOS 诊断读取录屏权限

真实 VM 的 --check --strict 虽退出 0，但截图能力 available=true；独立系统探针
同时为 false。原因是能力查询被 is_cocoa() 门挡住，未创建 QApplication 的 CLI
从未执行权限预检。新增不创建窗口、不请求授权的 CoreGraphics preflight 公共入口，
桌面截图与 CLI 读取同一权限来源；offscreen/minimal 虚拟后端仍不探测原生权限。
系统 API 读取失败保留 supported=true、available=false 并说明不能检查。

公共能力 seam 五项先红（1.09s），修复后平台/窗口/设置/截图相关 73 passed（3.80s）。
保留 D 快照完整门禁，E 批次另跑真实 CLI 与累计回归；未改 TCC 数据库或授权偏好。
逐文件、原生差异、成本与最终结果见 [macOS 报告](PR-REPORT-PETCORE-MACOS-2026-11-08.md)。

E 快照实际 strict 通过且正确报告录屏暂不可用；累计 3637 passed/19 skipped
（234.90s），1989 源码文件复核未变。外层 zsh 驱动变量名错误独立记录，不掩去。
无 QApplication 的能力查询冷调用 22.448ms，三组各 1000 次均值 8.783/8.064/8.104ms；
无新增轮询或线程，原生 TCC 调用成本见报告。Windows L187 整仓 11752 passed、
24 skipped、7 项既有失败；L189 最终累计门继续，未提交或推送 Mac 修改。

## L190 · 2026-11-08 · Cocoa 实际鼠标暴露 GIF 帧类型差异

用户完成权限确认，重启桌面验收工具后录屏/PostEvent 都为 true；SSH 进程仍为 false，
后续输入从 GUI LaunchAgent 执行。首轮合成窗口缺少动画初始化，原始失败保留；改为
完整启动的 GIF 角色后发现真实产品问题：GifClip.currentPixmap 返回 QPixmap，
PetWindow 透明命中调用 pixelColor 导致 AttributeError，Mac 输入轮询反复报错。

新增真实 GIF 解码/Qt 事件循环/桌宠公开命中回归，Windows 先红 1 failed（1.65s）；
媒体 PetClip.current_image 在 currentPixmap 兼容分支转换为 QImage，WebM/帧序列的
currentImage 分支不变。修复后 GIF/输入/帧节拍相关 34 passed（1.54s）。
不修改 pet/ 或用测试替身跳过实际 GIF 解码；新增文件 tests/test_petcore_gif_input.py。
clip.py +4/-1；其余逐文件清单与原生续测、成本见 [Mac 报告](PR-REPORT-PETCORE-MACOS-2026-11-08.md)。
正在运行的 E Windows 整仓于约 65% 主动停止，保留中止日志，不记作通过；原生问题
处理完后再统一跑最终累计门，避免反复测试中间版本。用户取消的 30 分钟观察不恢复。

## L191 · 2026-11-08 · Cocoa 托盘菜单会话

- 原生 full-ui-4 发现菜单栏图标右键触发 aboutToShow 后立即关闭；首版把动态 QMenu
  交给 NSMenu 跟踪，在 aboutToShow 清空重建动作使跟踪失效，左击还同时切换显隐。
- `petcore/ui/tray.py` 的 Cocoa 状态图标现在通过 activation 打开同一 QMenu popup；
  动态重建与桌宠右键走同一菜单会话，左键/右键均打开操作菜单，其他平台保持原语义。
- `tests/test_petcore_tray.py` 新增真实 QMenu/Qt 事件循环首次选择回归：先红 1 failed
  （1.02s），修复后托盘/平台窗口/菜单 71 passed（2.90s），ruff 通过。
- Mac 原生输入 29 步已通过；完整设置首次点击、系统拼音中文提交、聊天键盘也通过。
  托盘修复的原生复验、累计门禁与性能另补；30 分钟观察仍取消。
- 同批补齐 popup 的菜单会话登记：会话断言先红 1 failed（1.02s），随后
  81 passed / 1 skipped（3.22s）；G 原生 full-ui-6 已验证托盘设置、隐藏恢复与菜单退出 0，
  会话登记的最终快照继续复验。没有新增持久设置。

## L192 · 2026-11-08 · Mac 验收续测与平台提示

- H 原生验证灵动岛被动显示/隐藏/恢复不改变外部前台；普通 NSWindow、无键盘焦点、
  无系统阴影，在全屏 Space 保持可见；实际截图复制与 Esc 取消、退出正常。
- Windows 最终整仓 11760 passed / 24 skipped / 7 failed（1561.88s），逐项比较与基线
  相同；Mac 两条累计命令合计 3639 passed / 19 skipped，三次 4 核压力各 127 passed / 1 skipped。
- 补测发现托盘穿透提示还沿用 Windows 专属文案，先红 1 failed（2.91s），统一为
  “已开启鼠标穿透，可从托盘菜单关闭”后托盘 9 passed（5.67s）。只改提示字符串，
  不改变输入或设置行为；此处不重复整仓，后续相关门与原生结果见报告。
- 正式性能首轮留下 18 个有效 60 秒样本，四宠拖动未收到按下事件后中止；保留失败，
  不计为完整 24 组。托盘连续恢复补测及 Windows 原生退出超时仍在定位，未当作通过。
- 后续独立进程完成四宠拖动/隐藏各三组 ≥60 秒，退出 0，合计 18+6 个有效样本；
  两个进程的 RSS 起点分开记录。隐藏无输入刷新/状态提交、无解码子进程，CPU 仍约
  单核 3.55–4.57%；不宣称长期内存稳定。详表与未通过门禁见报告第十七、十八节。

## L193 · 2026-11-08 · Mac 人工恢复与登录自启证据

- 用户人工托盘开启/关闭穿透后确认恢复；无输入注入的观察器记录状态往返及真实
  spontaneous press/release，completed=true、退出 0。保留此前自动化异常，不声称已修复。
- 用户重新登录后，正式测试 LaunchAgent 自动启动 I 源码，PPID 1，含中文/空格的
  argv/cwd 与生成值一致；窗口及状态图标 on-screen，独立截图确认真实显示。
- 通过 CLI 关闭测试自启，再卸载测试项/截图工具，剩余 owned pids/jobs 为空；
  caffeinate 已结束。1990 个 I 清单文件 changed=[]；17 文件补充证据已归档。
- 本批只更新文档证据，不改变运行行为，不重复整仓/性能；逐文件增删、原始命令及
  仍未通过/未覆盖项见 [Mac 报告](PR-REPORT-PETCORE-MACOS-2026-11-08.md) 第二十节。
  arm64 包仍缺原生构建机，Windows 压力退出门未过，未提交/推送 Mac 修改。
- 最终文档/架构/报告/CI 守卫 459 passed（9.05s），ruff 与 diff --check 通过；
  补充归档已下载并核对 SHA256，用户原有架构图修改未动。

## L194 · 2026-11-08 · macOS 里程碑提交范围

用户在获知现有结果与限制后授权推送 Mac 修改。范围为 Mac 报告逐文件清单的
24 个文件；保留架构图未提交修改和本机证据，不发布 Release。仅整理交付文档，
运行代码与 I 验收快照一致，复用已有整仓及 Mac 三轮压力记录，并复核 ruff、托盘与
文档守卫。Windows 既有失败、原生退出压力超时及 arm64 包缺失不改写为通过。
逐文件增删与验证详情见 [Mac 报告](PR-REPORT-PETCORE-MACOS-2026-11-08.md) 第二十一节。
本次复核 468 passed（8.69s）、ruff 与 diff --check 通过；909 个代码/测试清单文件
与 I 摘要一致，未重复已记录的长测。

## L195 · 2026-11-09 · 面向开发者重写分支 README

用户明确要求直接重写 README，面向开发者，不保留小白用户教程。根文档改为分支
架构、11 月近期改动、Linux/macOS 接缝与实测范围、环境/扩展/测试/候选构建入口；
旧版用户文档保留在 Git 历史。同步 petcore/README 的过时阶段、平台与扩展信息。

`tests/test_requested_regressions.py` 移除四个只要求根 README 保留旧版教程段落的
文字断言及其专用读取 helper；设置、自启等产品行为回归保留。没有运行时代码或
依赖变化，按文档豁免不重跑整仓/压力/性能；文档门、静态链接与剩余测试完整性单独
检查。逐文件增删、命令和结果见 [README 报告](PR-REPORT-PETCORE-README-2026-11-09.md)。
Windows 已有失败、Qt 压力退出超时和 arm64 包未交付状态均继续公开，架构图未动。
验证：文档/报告 373 passed（3.90s），ruff 与 diff 检查通过；63 处本地链接有效。
余下 54 个测试函数与基线 AST 一致，55 项（含参数化）收集成功，未重新执行 Qt 行为。
## L196 · 2026-11-13 · 反馈批次 4：朝向 / 岛显隐按钮 / 气泡风格 / 岛全屏隐藏 / 拖动倾斜 / 静息成本

六条用户反馈都落在 petcore（唯一随包入口），`pet/` 旧壳不动。

1. **动画朝向（每宠）**：新增 `anim_facing_default`（left/right）+ `anim_facing_groups`
   （idle/turn/move/click/drag/act）。`_mirrored()` 改成「`facing` 与本组素材原生朝向
   不同才镜像」，`text_clips` 仍绝对不镜像；只改渲染，不改 `state.facing` 与移动/转向
   数学。设置页「大小与外观 → 动画朝向」一个主下拉 + 六个组下拉。
2. **岛卡片显隐桌宠**：`_IslandCard` 第 4 个按钮 + `toggle_pet_requested`，文案随
   `set_pet_visible()` 变化；宿主接 `_toggle_pet_visible`，并补上 `island.clicked` 的
   接线（`island_click_action="toggle_pet"` 以前只发信号、没人接）。新键
   `island_show_toggle_button`（全局，默认开）。
3. **气泡风格（每宠）**：`contracts/bubble_styles.py` 存 5 条原分支预设（数据、零 Qt），
   `ui/bubble_style.py` 负责 QSS/表面路径/三层柔和阴影/水泡轮廓；文本气泡自绘表面
   （`text_panel` QSS 透明，不双画）。尾巴尖沿边投影到角色中心并钳进圆角（长气泡靠边
   不再指向气泡中点）；`breath_bubble` 左窄右宽让文字靠左。新键
   `self_talk_bubble_style`（默认 classic_top，旧壳同名键已补进迁移别名）。
4. **灵动岛全屏隐藏**：新键 `island_hide_fullscreen`（全局，默认关）。探测器仍只有一个：
   `set_enabled(auto or island)` 决定起表、`set_hide_pets(auto)` 单独门控宠物隐藏；
   翻转发 `fullscreen_changed(bool)`，宿主只恢复「自己藏的那次」；全屏期间
   `apply_island_settings()` 不把岛拉回画面。
5. **拖动倾斜（每宠）**：`drag_lean_enabled` 默认开；`MotionController` 按最近 ~120ms
   水平拖速给 ±7° 目标角（方向跟随拖动），弹簧 k=120/c=10；松手 0.6s 回零并停表，
   甩飞清零。旋转收敛到 `PetWindow._rotation_angle()`（探头 + 特效 + 倾斜），
   paint/命中/input_revision 共用。
6. **静息成本**：`_idle_low_fps_allowed()` 不再把探头/击飞接管当满速条件（探头 PEEKING
   是静息态，0.5.0 贴边停放单核 40%+ 不下降的根因）；`ClipLibrary` 加 16 段 LRU
   （淘汰即 `close()`）；`PET_PETCORE_COST_STATS=1` 每 60s 打一行 `cost stats`；
   `scripts/bench_petcore_idle_cpu.py` 加 `--left-edge`。

文件（`git diff --numstat`，新增文件按行数）：`petcore/config.py` +62、`petcore/ui/pet_window.py`
+117/−10、`petcore/ui/island.py` +32/−2、`petcore/ui/app.py` +51/−3、`petcore/ui/motion.py`
+122/−1、`petcore/ui/bubble.py` +148/−73、`petcore/ui/fullscreen_hide.py` +30/−2、
`petcore/ui/settings/pages_core.py` +146、`petcore/ui/settings/page_interaction.py` +6、
`petcore/media/library.py` +27、`petcore/builtin/features/fun.self-talk/host/factory.py` +34、
`petcore/AGENTS.md` +9/−2、`scripts/bench_petcore_idle_cpu.py` +25/−2；新增
`petcore/contracts/bubble_styles.py` 86、`petcore/ui/bubble_style.py` 257；
测试新增 `test_petcore_anim_facing.py` 214、`test_petcore_bubble_styles.py` 203、
`test_petcore_clip_cache.py` 75、`test_petcore_drag_lean.py` 242、
`test_petcore_island_card_actions.py` 77、`test_petcore_island_fullscreen.py` 193，
更新 `test_petcore_bubble.py`、`test_petcore_fullscreen_hide.py`、`test_petcore_idle_fps.py`、
`test_petcore_island_p5.py`、`test_petcore_settings.py`；文档 `docs/PETCORE-SPEC.md` +37/−2、
`docs/SETTINGS-CHANGE-GATES.md` +14、`docs/INDEX.md` +2、本索引 +2 与本报告。

验证：聚焦 221 例通过（朝向 8、气泡 37、岛 38、全屏 6、倾斜 6、缓存 2、闲置 5、设置等）；
全量 `python -m pytest -q` = **11803 passed, 22 skipped, 8 failed**，其中 6 例为既有失败
（`test_bundle_slim.py` 4 例、`test_desktop_pet_features.py` 的 V43/V44 文档品牌提及、
`test_packaging_keyring_notices.py` 的 build_onedir.ps1 无 BOM），2 例由本批文档补齐后转绿
（LOG 与索引同步、PR 报告三章节）。ruff 全绿。

实机（本机 Windows，源码与构建各跑）：岛卡片真实鼠标点「隐藏桌宠」→ 文案变「显示桌宠」、
状态点空心、窗口 `IsWindowVisible=false`，再点恢复；气泡（中文/长文本靠边尾巴指向角色）
截图确认；边缘探头（左缘 `-292` = 0.55 露出的目标位）截图确认；拖动跟随与拖拽动画正常。
静息 A/B（同配置、固定预热 120s、psutil 采样 60s、左缘探头）：0.5.0 安装版单核 **12.2%**、
线程 17；本批构建 **6.4%**、线程 10（−47.5%）。

未验证/风险：真实全屏游戏/视频下的岛隐藏只由单测覆盖；macOS/Linux 未做同口径 A/B；
拖动倾斜方向是主观项（已按实机反馈改为跟随拖动方向）；`pet/` 旧壳不提供新设置；
首跑帧序列供给会在空闲 60s 后吃 CPU（bench 会把供给算进静息，正式数字须先预热 120s）。



## L197 · 2026-11-13 · 反馈批次 5：气泡回退 / 手机版对话窗 / 回收站 / 工作动画 / 键盘控制 / WebP / 设置公开接口

十条用户反馈全部落在 petcore（唯一随包入口），`pet/` 旧壳不动；同时把上一批未提交的
气泡风格/朝向/岛按钮代码一起纳入本批的验证口径。

1. **默认气泡回退重写版**：`classic_top` 改为 plain 自绘圆角矩形（白底、蓝灰描边、半径 12），
   无三角尾巴、无 10px 透明边；`_surface_band()` 对 plain 返回 0，`_paint_surface()` 用
   `QPainterPath.addRoundedRect()` 画表面，`_column()` 不再预留透明边。其余 4 种风格保留。
   靠边时窗口 = 可见卡片，不再因「窗口装不下」被推离角色。
2. **倾斜强度**：新键 `drag_lean_strength`（0–100，默认 30，本宠）；`_lean_limit()` 是唯一
   上限出处，100% = 24°，默认 30% ≈ 7.2°；0 关闭。设置页「拖拽与投掷 → 倾斜强度」。
3. **对话窗设置按钮**：标题栏齿轮 + `settings_requested`；`SettingsDialog.select_page()`
   支持 `页键#行文案` 并返回 bool；`open_settings()` 返回是否命中；`extension:chat#对话窗外观`
   选不中时降级 `api`。手机版 `⋮` 菜单也有「设置」。
4. **工作动画锁**：新键 `work_animations_only`（默认开，本宠）。`notify_agent_state()`
   把 `working` 扇出到每只 `PetWindow.set_work_state()`；锁内 `_roll_next()` 只选 WORK
   的 `B_LOOP`，无 work 素材保持 idle；显式点击/摸头可播，拖拽/探头/甩飞/锁屏不锁。
   `--check` 增加 `work_clips`。
5. **键盘控制**：右键「桌宠控制 → 控制移动」+ 新全局键 `hotkey_keyboard_move`
   （默认 `Ctrl+Alt+M`）。`platform/keyboard_state.py` 只读 WASD/方向键（GetAsyncKeyState，
   不装钩子、不记历史）；`ui/keyboard_drive.py` 16ms 表只在模式开启时运行；按下从
   `move_segments()` 的 loop_start 起播、按住回绕、松手播收尾；位置由
   `build_drive_plan()` + `move_position_at_frame()` 推进，拖拽/探头/甩飞/隐藏取消。
6. **回收站**：`ChatSession.trashed_at` + `SessionStore.trash/restore/purge/list_trashed`；
   删除会话先进回收站，`chat_trash_retention_days`（全局，默认 30，0 = 不清理）控制
   建窗时 `purge()`。`TrashDialog` 恢复/永久删除/清空；清空当前会话、菜单节点删除、
   天气城市删除、签名删除都补二次确认。
7. **手机版对话窗**：`PhoneChatWindow(ChatWindow)` 单栏 380×760，顶栏返回/新建/更多，
   会话列表全高抽屉，底部 AI/DSH/扩展 chips；桌面标题栏全部按钮进 `⋮` 菜单。
   `chat_layout`（全局，desktop|phone，默认 desktop）+ 标题栏手机图标即时重建。
   `chat/contrast.py` 提供 WCAG 对比度与 `ensure_contrast`；chips 的强调色自动调暗/调亮。
8. **WebP / 精灵表**：`contracts/content.SheetSpec` + `media/webp_clip.py`（QMovie，真实
   帧延时）+ `media/sheet_clip.py`（一次解码、8M 像素预算、4 帧缓存、QTimer）；
   `backends` 注册 `webp`；`MEDIA_SUFFIXES` 加 `.webp`；`legacy` 支持 `videos/manifest.json`
   的 `clips` 与同名 `.json` 边车；`canvas` 从 manifest 读取，`_valid_box` 不再写死 640×360；
   `character_pack` 同步支持。aboutme-pets 由 `content/sprite_pack.py` 导入、`net/aboutme_packs.py`
   按 curated 索引逐文件 sha256 下载（不随包，保留 NOTICE/CC BY-NC-SA）。
9. **致谢 / B 站**：`credits.json` + `DEFAULT_SPECIAL_THANKS` 加 MerZlin/Animations、VPet、
   aboutme-pets；`_build_special_rows` 按 kind 分组。B 站 `_get_json` 直连优先；成功总数
   写 `<data_root>/community/fans-count.json`；无 SESSDATA 只更新总数、不再报「未登录」；
   UI 显示「B 站实时总数 + 名单快照」，加「打开粉丝页」。
10. **设置公开接口 / 使用手册**：`settings_schema.py` 覆盖全部 278 键（scope/type/default/
    min/max/choices/label/kind/restart_required，状态键只读）；`settings_schema_ranges.py`
    由 `scripts/gen_settings_meta.py` 从 `_normalize` 生成；`settings_cli.py` 提供
    `list|describe|get|set|export|path`，`set` 走目录锁 + 重读 + 白名单 + 回读，越界默认
    报错、`--force` 才夹取；`Config.save()` 对 `os.replace` 加 5 次退避重试；`Config.reload()`
    + `CoreHost.start_config_watch()` 每 2s 检查外部配置，设置窗打开时延后；侧栏新增
    第 11 页「使用手册」（常见问题/使用说明/给 AI 的提示词三子页，提示词动态填路径，
    可复制、可导出 schema + guide）。

文件：`git diff --numstat` 见 PR 报告；新增 `petcore/engine/keyboard_drive.py`、
`petcore/ui/keyboard_drive.py`、`petcore/platform/keyboard_state.py`、`petcore/media/webp_clip.py`、
`petcore/media/sheet_clip.py`、`petcore/content/sprite_pack.py`、`petcore/net/aboutme_packs.py`、
`petcore/content/data/aboutme_packs.json`、`petcore/settings_schema.py`、
`petcore/settings_schema_ranges.py`、`petcore/settings_cli.py`、`petcore/storage/config_lock.py`、
`petcore/ui/chat/phone_window.py`、`petcore/ui/chat/trash_dialog.py`、`petcore/ui/chat/contrast.py`、
`petcore/ui/settings/page_manual.py`、`petcore/ui/settings/manual_content.py`、
`scripts/gen_settings_meta.py`、`scripts/gen_aboutme_packs.py`；测试新增 12 个文件
（keyboard_drive / work_animations / chat_phone / chat_trash / media_webp / sprite_pack /
settings_cli / settings_schema / config_reload / manual_page 等）。

验证：ruff 全绿；petcore 全量 `3322 passed, 4 skipped`（两条搜索测试因新手册页命中而
调整为「目标页可见」后转绿）；仓库全量 `python -m pytest -q` = **11871 passed, 22 skipped,
6 failed（1607.41 s）**，6 例均为既有失败（`test_bundle_slim` 4 例、产品文案 1 例、
`build_onedir.ps1` BOM 1 例），涉及文件均不在本批 diff 内。
性能实测：外部配置检查 no-op **0.072 ms/次**、真实变更 **1.09 ms/次**（500/200 次均值）；
手机版开窗 **18.9 ms** vs 桌面 **17.1 ms**；键盘驱动单拍 **0.006 ms**（1000 次均值，
仅模式开启时 16ms 表）；5120×5400 精灵表解码 **85.8 ms**、切帧 **0.11 ms**，预算 8M 像素
后帧 344×193、单张约 32MB。

审查修复（独立子代理）：回收站 `purge(0)` 改无操作；工作锁白名单加 `drive` 并校验
`_action_kind`；`ClipLibrary` 加 96MB 字节预算；aboutme 下载线程不随设置页销毁；
坏配置热重载不推进签名、下一拍重试；`hotkey_*` 标 `restart_required`；`settings list`
接受 `--json`；流式中禁止切布局；`character_id_for()` 统一清洗 id；键盘帧重入保护。

出包：`rel-storage-2026-11-13c/dsh-pet-core-setup.exe` 337,411,764 B / SHA256
`F4B00191…10A43D` / **NotSigned**；构建内 `--check --strict` 退出 0（`aboutme_packs=2`、
`strict.problems=[]`）；onedir `settings list --json --out` 冒烟退出 0。

未验证/风险：真实全屏游戏/视频下的岛隐藏仍只有单测；aboutme 下载只验证了索引与本地导入，
未在无网/限速网络下实测；手机版全功能只做 offscreen 测试与源码实机抽查，未做 30 分钟浸泡；
`SheetClip` 的 8M 像素/段 + 96MB 字节预算仍可能偏高，大表角色建议转帧序列。

## L198 — 反馈批次 6：手机版窄窗 / 模式返回 / 朗读 / 抛掷探头 / 键盘成本 / 朋友的酒 / 致谢 / URL 安装（2026-11-14）

**改动**

- 手机版最小 380×560；气泡宽度按真实视口计算、assistant 最小宽收到气泡内；视图 chips
  移到 `chat_main` 的 `view_stack` 下方常驻，DSH/记忆/网页 AI 都能一键回「对话」；
  删除侧栏「清空当前会话」入口。
- assistant 气泡新增逐条朗读按钮：`speech_requested` → `ChatController` →
  `host.ports.speech`（owner=`chat:<owner>:<slot>`，按窗口代数取消）；文本经
  `speech_text.clean_for_speech`；自动朗读仍走 `ai.chat` 的 `ai_voice_reply`。
- `EdgeProbeController` 新增抛掷/击飞/速度守卫；`_on_thrown()` 主动取消探头，
  45° 姿态不再与飞行叠加。
- 键盘控制自适应轮询（按住 16ms / 空闲 50ms）+ 坐标未变化跳过 `move()`；首次按方向键的
  移动 clip 预热保留为一次性成本。
- 新 `PresentationPort.squash()` + `PetWindow.squash()`；`media.music` 1.3.0 新增
  「朋友的酒模式」（playing 每秒逐宠 Q 弹，暂停不发）；新全局键
  `music_buddy_wine_mode`（默认 False）。
- 致谢作者区注明「张墨林制作桌宠软件框架，不制作动画；动画素材来自 B 站
  @浩瀚星空2005」；`@浩瀚星空2005` note 同步。
- `fans.json` 只更新总数 4788 + `total_fetched_at`（名单仍 3948，两个日期分开展示）；
  `refresh_community_snapshot.py --total-only`；无 SESSDATA 不假装更新名单。
- aboutme 角色包新增「素材来源」按钮与来源 URL；扩展管理新增「从链接安装」
  （`petcore/mods/url_install.py` + `mods.install.open_archive`），支持 feature/content
  zip 与 aboutme 单角色包；feature 安装用市场硬预算，角色包 staging 后原子替换。

**验证**

- ruff 全绿；整仓全量 `python -m pytest -q` = **11896 passed, 22 skipped, 7 failed
  （22:35）**：6 例既有失败 + 旧壳 `test_chat_subsystem.py` 的时序 flake（单独复跑通过）。
- 实机：380×760 手机窗长回复无右侧裁切；记忆页底部 chips 常驻且「对话」可回；
  回环 HTTP 真实 zip 完成下载/预览/安装；B 站总数实网 4788；键盘三态 CPU 与首次按键
  预热数字见 PR 报告。
- 审查子代理指出的 fans 语义、aboutme 下载回调崩溃、朗读多窗状态、URL 角色包半成品、
  feature 预算与版本断言均已修复，并有回归测试。

**未验证/风险**：逐条朗读未在本机配置语音后端听声；朋友的酒与抛掷探头为单测/状态机
验证；B 站完整名单仍缺 SESSDATA；未做 30 分钟浸泡、未安装本轮 setup；上一批 6 例既有
失败不在本批范围。
## L199 — 反馈批次 7：移动收尾 / 播放速度 / 朋友的酒 BPM / 致谢 / 手机版（2026-11-15）

**改动**

- 键盘移动：`move_strides.json` 支持 `segments`（`CharacterSpec.move_segments`，legacy/modcontent 双解析）；
  `左转奔跑` 设为 56/104/240，按住只在 56..104 循环，松手从 105 播「绊倒→趴地→起身」。
  每圈位移改为 `stride × (curve[loop_end] − curve[loop_start])`；圈末帧先渲染、下一帧越界时先计数再回绕
  （否则 104 被跳过、56 连画两次）；收尾段内再按同方向重新起跑；
  `_on_finished` 按住时 `start()+jump(loop_start)`；`_on_frame` 驱动时先推进再取图。
- 播放速度：`PetClip.supports_frame_divisor` + `set_frame_divisor` 不再回退到
  `set_decode_throttle`；`SheetClip._tick` 改为隔帧采样且 `duration()` 不变；`_stop_clip` 复位
  LRU clip 的 divisor；`_idle_low_fps_allowed` 排除键盘驱动/循环动作/漫游，`drive_keyboard`
  每次按键重置 `_last_activity`（松手后不会立刻半速）；`playback_speed`
  在 `_play_spec` 无条件下发，设置页经 `_apply_live_to → apply_playback_speed` 立即生效。
- 朋友的酒：新全局键 `music_buddy_wine_bpm`（默认 132，60–200），`media.music` 1.4.0 用
  **独立 BPM 定时器** `scheduler.call_every(60000/bpm)`（1Hz 判定拍不能限速 132/200 BPM）；
  设置页新增「弹跳节奏」spinbox。
- 致谢：`AuthorAccount.role`；张墨林两条账号写「桌宠独立端作者」，浩瀚星空2005 移到作者区
  「初始动画素材作者」；作者标题用正文字号，底部小字删除；`fetch_community_credits.py` 保留 role。
- 自语：`欧金金` → `欧鲸鲸……` 整条精确替换，覆盖 `self_talk_texts` 与 `self_talk_daily_texts`。
- 手机版：最小 440×560、最大 560×1000、初始 460×780；assistant 右侧 12px padding（左侧 0），
  正文最小宽按 `min(360, available−12)`；滚动条 `rangeChanged` 后重算；新建会话移到底部
  chips 最右，标题栏 `[⋯][✕]`，菜单补「新建会话」，图标按深浅色重绘。

**改动文件（`git diff --numstat` 工作区口径，含前序未提交改动）**

- `petcore/ui/pet_window.py` +503/−24；`petcore/ui/app.py` +208/−5；`petcore/config.py` +137/−3；
  `petcore/content/legacy.py` +205/−8；`petcore/community/model.py` +34/−4；
  `petcore/community/data/credits.json` +28/−8；`petcore/ui/settings/page_about_thanks.py` +71/−8；
  `petcore/ui/chat/window.py` +122/−12；`petcore/ui/chat/styles.py` +51/−12；
  `petcore/ui/chat/widgets.py` +68/−1；`petcore/media/clip.py` +21/−3；`petcore/content/modcontent.py` +7/−0；
  `petcore/contracts/content.py` +17/−0；`scripts/fetch_community_credits.py` +6/−1；
  `examples/petcore-mods/media.music/host/runtime.py` +105/−0、`settings_page.py` +46/−0、`mod.json` 1.4.0；
  `assets/characters/shenshen/videos/move_strides.json` +1/−1。
- 新增/未跟踪：`petcore/engine/keyboard_drive.py` 161、`petcore/media/sheet_clip.py` 167、
  `petcore/settings_schema.py` 530、`petcore/ui/chat/phone_window.py` 202；
  `tests/test_petcore_keyboard_drive.py` 314、`test_petcore_media_webp.py` 209、
  `test_petcore_buddy_wine.py` 133、`test_petcore_chat_phone.py` 269。
- 其它测试：`test_petcore_legacy.py` +38、`test_petcore_idle_fps.py` +112、`test_petcore_self_talk.py` +17、
  `test_petcore_about_thanks.py` +60、`test_petcore_community_bundle.py` +26、
  `test_petcore_community_store.py` +30、`test_petcore_thanks_page.py` +4/−1、`test_petcore_music_mod.py` +6/−1。
- 文档：`docs/PETCORE-SPEC.md` §34、`docs/PETCORE-MOD-FORMAT.md` segments、`docs/PETCORE-CHARACTER-PACKS.md` §4、`docs/PETCORE-ARCHITECTURE.md`
  移动分段/降帧、`docs/SETTINGS-CHANGE-GATES.md` BPM 键、`docs/INDEX.md`、
  `docs/PR-REPORT-PETCORE-FEEDBACK-BATCH4-2026-11-15.md`。

**验证**

- 聚焦：682 passed（键盘/内容/闲置降帧/WebP 精灵表/帧节拍/移动同步/朋友的酒/音乐扩展/音乐三源/
  设置 CLI/设置覆盖/致谢/随包致谢/社区存储/手机版/自语）；ruff 31 文件全绿。
- 实机探针：`shenshen` 真实 `FrameSeqClip` 241 帧，按下帧 56、松手帧 105；2x 上屏 47.5fps
  （interval 21ms）；唱歌 WebM 1x 24.0fps、2x 48.0fps、模拟 31s 闲置后 45.67fps 且不降帧；
  手机 440×760 正文 369px、29 行、最右 3 列无墨迹。
- 全量：**11917 passed, 22 skipped, 6 failed（31:17）**；6 例均为既有失败（4×bundle_slim
  缺 QtWebView DLL、产品文案外部品牌引用、build_onedir.ps1 UTF-8 BOM），不在本批范围。
- 出包：`rel-storage-2026-11-15b/dsh-pet-core-setup.exe` 351,230,926 B / SHA256
  `E3F3766F…816C` / **NotSigned**；随包 fans 4785/4788；构建内 `--check --strict` 退出 0（aboutme_packs=2、
  strict.problems=[]）；冻结 CLI 命中 `music_buddy_wine_bpm`（132/60–200）。

**未验证/风险**

- WebM 闲置动画不再降帧，静息 CPU 略高于旧实现；shenshen 稳态待机是帧序列，仍隔帧。
- 长 ASCII/代码块/表格的右侧裁切仍是 QLabel 边界；手机版只做 offscreen 布局/配色验证。
- B 站名单已通过用户浏览器 SESSDATA 刷新：96 页 / 19.5s，names 4785 / total 4788（2026-11-15）；差额 3 按 B 站口径显示，不再叫「同名占位」。
- 未做 30 分钟浸泡；未安装本轮 setup。

## L200 — 反馈批次 4–7 累计提交（L196–L199，自 ce96bb4a）（2026-11-15）

**提交范围**

- 分支 `feat/petcore-vpet-architecture`，父提交 `ce96bb4a`（2026-11-09，L195）。
- 工作区口径：**131 文件，+14330/−1143**（`git diff --numstat`；含 46 个新文件）。
  分区：`petcore/` 67（+7982/−336）、`tests/` 37（+3737/−21）、`docs/` 14（+2012/−774）、
  `examples/` 5（+207/−1）、`scripts/` 6（+373/−10）、`assets/` 1（+1/−1）、
  根 `THIRD_PARTY_NOTICES.md`（+18）。
- 新文件按领域：设置公开接口（`settings_schema.py` 530、`settings_schema_ranges.py` 185、
  `settings_cli.py` 286、`storage/config_lock.py` 74、`scripts/gen_settings_meta.py` 95、
  `ui/settings/page_manual.py` 153、`ui/settings/manual_content.py` 187）；
  WebP/精灵表与素材包（`media/sheet_clip.py` 167、`media/webp_clip.py` 103、
  `content/sprite_pack.py` 246、`scripts/gen_aboutme_packs.py` 207、
  `mods/url_install.py` 270、`net/aboutme_packs.py` 122、`content/data/aboutme_packs.json` 221）；
  键盘/移动（`engine/keyboard_drive.py` 164、`platform/keyboard_state.py` 55、`ui/keyboard_drive.py` 90）；
  气泡与对话（`contracts/bubble_styles.py` 87、`ui/bubble_style.py` 309、
  `ui/chat/phone_window.py` 202、`ui/chat/trash_dialog.py` 176、`ui/chat/speech_text.py` 45、
  `ui/chat/contrast.py` 95）；19 个新测试文件（共 3698 行）；
  文档 `docs/PETCORE-ARCHITECTURE-MAP.md` 与 4 份批次 PR 报告。

**行为变化（批次索引，细节与证据见对应 LNNN / PR 报告）**

- 批次 4（L196，`PR-REPORT-PETCORE-FEEDBACK-BATCH-2026-11-13.md`）：每宠 `anim_facing_default` /
  `anim_facing_groups` 修自定义角色动画反向；岛卡片显示/隐藏桌宠按钮；原分支五套气泡风格
  （尾巴沿边投影、plain 无尾巴）；岛全屏隐藏；拖动倾斜（默认 30%）；探头静息降帧门控 +
  ClipLibrary 16 段 LRU + 成本统计（旧版 30% CPU 反馈的重写版对应缺陷）。
- 批次 5（L197，`PR-REPORT-PETCORE-FEEDBACK-BATCH2-2026-11-13.md`）：手机版对话窗 + 30 天
  回收站；工作动画锁；WASD/方向键移动；WebP 与精灵表、aboutme 角色包下载；B 站实时总数；
  278 键设置 schema + `petcore settings` CLI + 2s 外部配置重载 + 使用手册三子页。
- 批次 6（L198，`PR-REPORT-PETCORE-FEEDBACK-BATCH3-2026-11-14.md`）：手机版 380 宽与常驻
  模式栏；逐条朗读；抛掷中不探头；键盘自适应轮询；朋友的酒 Q 弹（`PresentationPort.squash`）；
  致谢作者角色与 URL 安装入口。
- 批次 7（L199，`PR-REPORT-PETCORE-FEEDBACK-BATCH4-2026-11-15.md`）：移动 clip `segments`
  （按住排除绊倒帧、松手补完整摔倒收尾）；闲置降帧只给隔帧后端、2x 实时生效；
  `music_buddy_wine_bpm`（132）；致谢（浩瀚星空2005 = 初始动画素材作者）；手机版 440 宽与
  `[⋯][✕]` 标题栏 + 底部新建会话。
- 随包数据：`petcore/community/data/fans.json` 刷新为 names 4785 / total 4788（2026-11-15，
  96 页 / 19.5s）；`credits.json` 作者 role 调整。

**不入库项**

- `rel-*/` 安装包、`dist/`、`build/`、`.venv/`、`tmp/`、`data/`、`.scratch/` 按 `.gitignore`
  排除；本次提交不含 setup 产物。

**验证**

- ruff：`ruff check pet/ tests/ petcore/ scripts/` 全绿（2026-11-15 本机）。
- 聚焦：批次 7 682 passed；B 站名单刷新后社区相关 39 passed。
- 全量：`QT_QPA_PLATFORM=offscreen python -m pytest -q` = **11917 passed, 22 skipped,
  6 failed（25:20）**；6 例均为既有失败（4×`test_bundle_slim` 缺 QtWebView DLL、
  产品文案外部品牌引用、`build_onedir.ps1` UTF-8 BOM），与本批无关。
- 源码 `python -m petcore --check`：`resource_problems=[]`、`strict.problems=[]`、
  `aboutme_packs=2`。
- 构建：`rel-storage-2026-11-15b/dsh-pet-core-setup.exe`（351,230,926 B / SHA-256
  `E3F3766F…816C` / NotSigned）内 `--check --strict` 退出 0，`aboutme_packs=2`，
  `strict.problems=[]`。

**未验证/风险**

- 用户尚未安装本轮 setup；真实显示器手机版观感、真实音乐 Q 弹、长按键盘手感只有单测与
  offscreen 探针。
- WebM 闲置动画不再降帧，静息 CPU 可能略高于旧实现；长 ASCII/代码块/表格的右侧裁切仍是
  QLabel 富文本边界。
- B 站 names 4785 与 total 4788 差 3 是 B 站口径差异，不伪造第 4786–4788 个名字。

## L201 — 本地 GGUF 对话 / GPT-SoVITS 语音协议 / aboutme 目录 URL（2026-11-15）

**目标与结论**

- 用户提供 `gemma-4-E4B-it-UD-IQ3_XXS.gguf`（`gemma4` 架构、7.5B、IQ3_XXS、3.71 GB）
  与自训 SoVITS ONNX，要求实测本地对话、说明语音能否打包，并给 aboutme 角色包 URL
  加「打开 / 一键填入」。
- 本地对话可用：llama.cpp b12397 + `--reasoning off --jinja`，桌宠既有「llama.cpp
  server（本地）」预设直接对接；实测解码 7.4–8.5 tok/s、3,595 token 预填充
  17.8–21.8 s、冷首轮 8.6–22.4 s、同前缀第二轮 3.3–7.5 s、RSS 2.44–2.93 GB。
  不随包运行时（用户确认只做实测+文档）。
- 自训语音：262 MB ONNX 只是 SoVITS 解码器（实测 RTF 0.10），完整推理缺 GPT/BERT/
  HuBERT/G2P 与参考音频；本轮给 `local` TTS 加 `gpt_sovits` 协议（api_v2 POST /tts），
  不随包、不进程内推理。
- aboutme：上游只有角色目录、没有单包 zip；安装器新增 GitHub 目录 URL 支持，设置页
  新增角色包下拉 +「打开 / 填入输入框」。

**改动范围**

- 实现（9 文件）：`petcore/api/chat.py`（+97/−24，SSE 读取器改 `select`+`read1`，
  TLS 用 `pending()` 兜底）、`petcore/net/aboutme_repo.py`（新 +230）、
  `petcore/mods/url_install.py`（+286/−62，目录 URL 下载/安装/清理 + 常用动作筛选）、
  `petcore/net/tts.py`（+46/−6，`gpt_sovits` 协议）、
  `petcore/speech/service.py`（+32/−4，字段/缓存键/门控）、`petcore/config.py`
  （+33/−1，4 个新键与归一化）、`petcore/settings_schema.py`（+4）、
  `petcore/ui/settings/page_voice.py`（+105/−3）、`petcore/ui/settings/page_mods.py`
  （+106/−16）。
- 测试（4 文件，+445）：`test_petcore_api_chat_stream.py`（慢首字回归）、
  `test_petcore_speech_local.py`（协议/缓存/配置）、`test_petcore_settings_voice.py`
  （行启用与回滚）、`test_petcore_url_install.py`（目录 URL/安装/UI）。
- 文档：`docs/LOCAL-MODELS.md`（新）、`docs/PR-REPORT-LOCAL-MODEL-VOICE-URL-2026-11-15.md`
  （新）、`docs/PETCORE-CHARACTER-PACKS.md` §6a、`docs/INDEX.md`、本 log 与索引。

**行为变化**

- SSE 读取：本地/慢首字服务不再在 1 秒内报 `网络不可达`。根因是
  `http.client.HTTPResponse.fp` 一次读超时后永久抛
  `OSError: cannot read from timed out object`；旧实现每 0.5 s 轮询一次读超时，
  等于把读缓冲读死。新实现 `select` 等可读后 `read1` 增量读取并自建行缓冲，EOF 时
  交回没有换行的最后一截（普通 JSON 响应）。取消仍由 watcher 关闭响应兜底。
- 本地 TTS：协议下拉新增 GPT-SoVITS；`speech_local_ref_audio` /
  `speech_local_prompt_text` / `speech_local_prompt_lang` / `speech_local_text_lang`
  4 个全局键；`gpt_sovits` 固定 wav 后缀与 `media_type`；缓存键含参考音频与文本；
  缺参考音频时 provider 报「未配置」（`config`）。
- aboutme：「从链接安装」支持 `…/tree/<ref>/<path>`：只解析出 owner/repo/ref/path，
  自行拼 `raw.githubusercontent.com`（中文文件名按 URL 转义），取 manifest/actions
  与声明的 `sources.webp`，再走 `build_sprite_pack` 的 staging/回滚；默认只取
  `essential_actions()` 的常用动作（≤8 张，与 curated 同口径），「下载全部动作」
  勾选后整包。单文件 16 MB、总量 512 MB、≤400 个；`discard` 只删除登记的临时目录。

**验证**

- ruff：`ruff check petcore tests` 全绿。
- 聚焦：`test_petcore_api_chat_stream.py`（23）、speech/settings/url/pages/
  extensions 共 139 passed；`settings_cli/settings/pages_smoke` 106 passed。
- 先红后绿：慢首字回归在旧 `chat.py` 上失败（`NetworkError 连接超时`，21.4 s），
  新实现 3.15 s 全绿。
- 全量：`QT_QPA_PLATFORM=offscreen pytest -q` = **11940 passed, 22 skipped, 7 failed（27:29）**。
  7 例均非本批：4×`test_bundle_slim` 缺 QtWebView DLL、`test_desktop_pet_features` 外部品牌
  引用、`test_packaging_keyring_notices` 的 `build_onedir.ps1` UTF-8 BOM（三者 L200 已登记）；
  以及 `test_chat_subsystem::test_append_message_atomic_across_store_instances`（全量负载下
  偶发失败，单独跑 3/3 通过）。另：前一次全量在 `test_quick_chat` 触发原生 access violation，
  该文件单独跑 9/9 通过，重跑未复现。
- 真机：llama-server + `petcore.api.chat.stream_chat`（冷/热/第 2 轮/取消）与源码
  桌宠对话窗各跑通一次；tools 返回 `tool_calls`；GPT-SoVITS 协议用桩服务端验证；
  aboutme 真实直链：`pets/dsh` 8/8 张常用精灵表、8.0 MB、34.6 s，安装后
  `mods/character.dsh` 有 8 段 clip。

**未验证/风险**

- 真实 GPT-SoVITS api_v2 未联调（本机缺 GPT/BERT/HuBERT/参考音频）。
- 整包（「下载全部动作」）在本机加速代理下过慢（92 张约 130 MB）；默认只装 8 张，
  正常网络按单文件 3–12 s 估算。
- 本地 GGUF 的视觉（无 mmproj）、>8k 上下文与多轮记忆未验证；`--reasoning off`
  必须由用户启动参数保证，桌宠无法替服务端关闭思考。

## L202 — 2026-11-20 — GitHub 公益加速镜像与自定义前缀选项

**背景**：用户实测 `gh-proxy.com` 在本机直连可达且速度快于直连官方 GitHub，希望在不影响既有可用下载方式的前提下，将 `gh-proxy.com` 等常用公益镜像以及一个自定义镜像前缀作为可选项接入设置。

**改动**

- 单一真值 `petcore/net/github_mirrors.py`（纯标准库，零 Qt/零 I/O）：统一定义 9 项镜像策略（`auto|gh-proxy|ghfast|ghproxy-net|ghproxy-cc|ghproxy-auto|custom|mirror|github`）、`MIRROR_POLICY_OPTIONS`、自定义前缀规范化 `normalize_custom_prefix()`（仅接受无凭据/无查询串/无片段且总长 ≤512 的 `https://` URL）、`wrap_github_url()`（仅包装 `raw.githubusercontent.com` 与 `github.com` 的 `/releases/download/`、`/archive/`、`/raw/`，拒收 `api.github.com`、签名 CDN 与已包装地址）及 `expand_github_urls()`（永远保留原地址在末尾作自动回退）。
- 配置与 Schema：`petcore/config.py` 新增全局键 `pack_mirror_custom_url`（默认 `""`），`_normalize()` 改调 `normalize_policy` / `normalize_custom_prefix`；`petcore/settings_schema.py` 将过时的 `pack_mirror_policy` 枚举同步为 `ALL_MIRROR_POLICIES` 并补录 `pack_mirror_custom_url` 中文标签。
- 五条下载链按安全红线统一接入：
  1. 动画素材包（`petcore/net/packs.py`、`petcore/ui/settings/pack_download.py`）：`DEFAULT_PACK_HOSTS` 不放宽，代理地址直接跳过 `resolve_github_asset()` 并独立记录 `state_url`；摘要不符或失败回退原 GitHub 直链与 jsDelivr 分片。
  2. aboutme curated 角色包（`petcore/net/aboutme_packs.py`、`petcore/ui/settings/page_pets.py`）：逐文件展开候选地址，保留大小与 SHA-256 校验，失败自动回退直连。
  3. Core 更新安装包（`petcore/update/service.py`、`petcore/ui/app.py`、`petcore/cli.py`）：`check()` 检查清单绝不走公益代理；`download()` 先校验原地址属于 `TRUSTED_HOSTS`、确认资产有 64 位 SHA-256 后再按策略临时放行对应代理主机并校验重定向与摘要。
  4. 插件市场包体（`petcore/market/download.py`、`install.py`、`cli.py`、`petcore/ui/settings/page_market.py`）：`MarketSource` 索引拉取不动；仅 `download_artifact()` 在存在 SHA-256 时通过 `github_mirror` 扩展 `TransferSpec.allowed_hosts` 并保留 `market_download_sources` 竞速语义。
  5. 从链接安装角色目录（`petcore/mods/url_install.py`、`petcore/ui/settings/page_mods.py`）：仅 `fetch_tree()` 支持镜像展开并增加 JSON 字典 / `RIFF....WEBP` 魔数拦截与直连回退；`fetch_zip()` 不改写。
- 设置页 UI（`petcore/ui/settings/pages_core.py`、`petcore/ui/settings/style.py`）：`GeneralPage`「常规 → 数据 → 下载镜像」改为 `expand=True` 并由 `MIRROR_POLICY_OPTIONS` 驱动；新增「自定义镜像前缀」输入行（仅 `custom` 启用、即时校验提示、`dirty()`/`confirm_save()`/`discard_changes()` 完整同步与回滚）；`style.py` 为 `#customMirrorPrefix` 补充标准 32 px 焦点与禁用态样式。
- 测试与报告：新增 `tests/test_petcore_github_mirrors.py`，扩展 8 份现有回归测试；新增 `docs/PR-REPORT-GITHUB-MIRROR-OPTIONS-2026-11-20.md` 并在 `docs/INDEX.md`、`docs/PETCORE-SPEC.md`、`docs/SETTINGS-CHANGE-GATES.md` 登记。

**验证**

- 静态与格式：`.\.venv\Scripts\python.exe -m ruff check petcore tests` 全绿（`exit 0`）；`git diff --check` 无告警（`exit 0`）。
- 聚焦与专项门：17 份受影响测试文件 **`362 passed in 119.55s`**（`NO_PROXY=127.0.0.1,localhost`、`QT_QPA_PLATFORM=offscreen`）；`test_pr_report_discipline.py` + `test_petcore_docs.py` + `test_petcore_architecture.py` **`418 passed`**（`exit 0`）。
- 全量 `petcore` + 架构/纪律门（`tests/test_petcore_*.py` + `tests/test_architecture.py` + `tests/test_pr_report_discipline.py`）：**`3843 passed, 5 failed, 5 skipped`（`8431.47s`）**，本批及全部镜像/配置/UI/下载测试零失败；5 例均系宿主机既有环境问题——4× `test_petcore_agent_mod.py`（检查宿主机用户目录下外部 Agent 会话路径触发 `PermissionError: WinError 5`）与 1× `test_petcore_net.py::test_http_error_is_raised_without_direct_retry`（宿主机 Windows 注册表活跃系统代理使未改动的 `petcore/net/http.py` 对 HTTP 503 执行换路重试）。本批未改动遗留 `pet/`，未重跑因服务重启中断的遗留 `pet/` 套件（沿用 `L078`/`L170` 口径）。
- 实机与 UI 证据：真实网络探针确认无系统代理直连下 `gh-proxy.com` 927.8–989.9 ms 返回有效 JSON 与 `206 Partial Content`，`ghproxy.cc` 因 TLS 证书主机名不匹配被严格拦截；Windows 原生 Qt 字体渲染截图验证 `1100×760`（亮色默认/深色自定义错误提示）与 `720×600` 窄窗布局正常（详情与增删行数见 [`PR-REPORT-GITHUB-MIRROR-OPTIONS-2026-11-20.md`](PR-REPORT-GITHUB-MIRROR-OPTIONS-2026-11-20.md)）。

**未验证/风险**

- `ghproxy.cc` 在本机实测抛出严格 TLS 域名不匹配错误（`SSLCertVerificationError`），按设计安全拒收并在轮询/单选模式下回退；实际 126 MiB 整包经公益站完整吞吐未跑全量下载，仅测了小索引与 `Range: bytes=0-1023` 首字节/206 能力。
- 720 px 窄窗下 `GeneralPage` 既有「角色资源包」等行仍使卡片略宽于视口（横向滚动条最大值由 130 px 降至 50 px），新增两行自身宽度均在视口安全区内。

## L203 — 2026-11-21 — API 与账户页新增「本地模型指南」只读子页

**背景**：用户在接入本地 GGUF（llama.cpp）和本地语音（GPT-SoVITS 等）服务时，需要知道为什么桌宠不直接填文件路径、怎么起本地服务端、以及桌宠内各项填在哪里；把这套说明作为可复制分页放进「API 与账户」页，也方便直接粘贴给 AI 协助排障。

**改动**

- 新增 `petcore/ui/settings/local_model_guide.py`（156 行）：纯标准库文案与 `render_local_model_guide()`，动态填入当前程序目录、数据目录、`api.json` 与 `config.json` 路径；涵盖 `llama-server`（含 `--reasoning off` / `--jinja` 关键提示）、Ollama / LM Studio / vLLM 默认预设端口、「AI 对话」联动开关，以及 GPT-SoVITS `api_v2` / OpenAI 兼容 / 通用 JSON TTS 的前置检查（含单个 `.onnx`/`.pth` 缺 GPT/BERT/HuBERT 不能独立发声说明）与「语音」页逐项填法；不含任何外部品牌词。
- 修改 `petcore/ui/settings/page_api.py`（+108 / −11）：用既有 `SettingsTabContainer` 将「API 与账户」拆为 `服务配置`（原有表单提取 `_build_services_panel()`，保留全部配置与保存行为）与 `本地模型指南`（只读 `QPlainTextEdit#apiLocalGuidePrompt` + 复制 状态与「复制指南给 AI」按钮同排）；在 `currentKeyChanged` 按当前分页切换 `stack` 水平尺寸策略，保证 `services` 720 px 下继续通过横向滚动保证「保存服务」可达，而 `local_guide` 720 px 零横向溢出（`hbar_max == 0`）；接入搜索词与 `reveal_text()` 自动切页。
- 修改 `petcore/ui/settings/style.py`（+12 / −2，本批 +6 / −0）：为 `#apiLocalGuidePrompt` 增加内边距与聚焦蓝框。
- 新增 `tests/test_petcore_api_local_guide.py`（166 行）覆盖 5 项行为/布局回归；同步更新 `docs/SETTINGS-CHANGE-GATES.md`、`docs/INDEX.md`、本 log 与索引，并新增 `docs/PR-REPORT-API-LOCAL-MODEL-GUIDE-2026-11-21.md`。

**验证**

- 静态与格式：`.\.venv\Scripts\python.exe -m ruff check petcore tests` 全绿（`exit 0`）；`git diff --check` 退出 0。
- 聚焦与门禁（沙盒）：`tests/test_petcore_api_local_guide.py` + `test_petcore_api_presets.py` + `test_petcore_manual_page.py` + 文档/架构/PR 纪律门 **`456 passed in 14.38s`**（`exit 0`），最终文档回填后复跑文档/架构/纪律四文件全绿。
- 既有 API 与设置窗（非沙盒，因沙盒拒绝访问主目录 `.dsh` 状态触发 `WinError 5`）：`tests/test_petcore_api.py` + `test_petcore_settings.py` + `test_petcore_settings_coverage.py` **`102 passed in 28.56s`**（`exit 0`）。
- 跳过说明：本批仅为 `petcore/ui/settings/` 内孤立只读 UI 子页与文案扩展，零配置键、零迁移/生命周期/平台分发改动，故按 `AGENTS.md` 跳过约 12,000 例遗留 `pet/` 全量套件。
- 性能与视觉：`render_local_model_guide` 均值 **18.913 µs/call**（`N=10,000`，Windows / Python 3.12.10）；Windows 原生 Qt 字体渲染截取 `1100×760` 明/暗色与 `720×500` 窄窗，三组均 `hbar_max = 0`、无裁切或多余分隔线（详情见 [`PR-REPORT-API-LOCAL-MODEL-GUIDE-2026-11-21.md`](PR-REPORT-API-LOCAL-MODEL-GUIDE-2026-11-21.md)）。

**未验证/风险**

- macOS 与 Linux 真机渲染效果未验证（本机仅测 Windows 原生 Qt 字体 1100×760 明/暗与 720×500 窄窗截图）。

## L204 — 2026-11-23 — 重铸 petcore 架构与上手总手册及离线交互图

**背景**：经过 `L001–L203` 多轮演进，`petcore/` 已增长至 287 个 `.py` 文件 / 89,619 行，旧版 `PETCORE-ARCHITECTURE.md` 呈按阶段追加形态，旧版 `PETCORE-ARCHITECTURE-MAP.*` 停留在 11-06 简表；开发者需要一份自顶向下、以当前真实代码为准、能快速上手并管住 AI 修改边界的统一架构手册与离线交互视图。本批为纯本地文档重构（按用户要求仅保留在本地工作区，不提交 git，豁免 PR 报告）。

**改动**

- 重写 [`docs/PETCORE-ARCHITECTURE-MAP.md`](PETCORE-ARCHITECTURE-MAP.md)：按「仓库五大疆域（含仅存 5 处 `import pet.*`）→ 五层架构与 9 条 AST 机械红线 → 五条端到端黄金运行链路（启动三拍装配、渲染物理与双碰撞、290 键配置/11 页设置/25 项菜单守卫、Core+Mod 加载与 `HostPorts` 22/27、AI 对话/本地模型/记忆/5 后端语音与联动）→ 核心引擎与三端 11 项能力矩阵 → 20 个扩展全表与分工判据 → 数据目录与七域迁移 → CLI 与打包门禁 → 12 条 AI 审查红线 → 15 场景改代码定位地图 → 诚实边界与四大巨型文件热点」重铸为 10 章总手册。
- 重写 [`docs/PETCORE-ARCHITECTURE-MAP.html`](PETCORE-ARCHITECTURE-MAP.html)：零外部 CDN 的单文件离线交互总图，提供 6 个切换视图（五层透视点击、五条黄金链路步进追踪、`HostPorts`/贡献矩阵、20 扩展浏览器、数据真源树与三端能力矩阵、改代码定位表与可勾选 12 条 AI 审查单）。
- 同步权威链接：[`docs/PETCORE-ARCHITECTURE.md`](PETCORE-ARCHITECTURE.md) 文首标明作为分阶段演进设计档案（保留历史锚点）；更新 [`docs/INDEX.md`](INDEX.md)、[`README.md`](../README.md)、[`petcore/README.md`](../petcore/README.md)、[`petcore/AGENTS.md`](../petcore/AGENTS.md) 的架构入口指向，并追加本 log 与索引条目。

**验证**

- 文档与结构守卫：`tests/test_petcore_docs.py` + `tests/test_petcore_architecture.py` + `tests/test_pr_report_discipline.py` 在 `QT_QPA_PLATFORM=offscreen` 下全绿通过（与前序基线一致覆盖全部 DOC/AST/纪律断言）。
- 静态与离线完整性：校验手册与交互图中引用的 84 条仓库路径 0 缺失、HTML 0 外部 URL、`node --check` 校验内联脚本语法退出 0；新改写文档含零禁用外部品牌词（既有未改动文件 `docs/PETCORE-V43-V44-PARITY-2026-11-05.md` 的历史命中保持原样未动）。
- 跳过说明：纯文档/离线 HTML 更新，无运行时 Python 代码改动，跳过 `pet/` 遗留全量套件。

**未验证/风险**

- `PETCORE-ARCHITECTURE-MAP.html` 为本地静态验证（内联 JS 语法 + 零外链检查），未在本机启动无头浏览器逐页截图；后续架构层级、端口或设置键发生变更时需同步维护该总手册与交互图。

## L205 — 2026-12-01 — 隐藏插件市场 + 官方「资源与 DLC」按需下载中心 + 本地模型托管一条龙

**基线**：`9a4215b9`（`feat/petcore-vpet-architecture`）  
**关联**：[`PR-REPORT-OFFICIAL-DLC-AND-LOCAL-LLM-2026-12-01.md`](PR-REPORT-OFFICIAL-DLC-AND-LOCAL-LLM-2026-12-01.md)、[`decisions-official-dlc.md`](decisions-official-dlc.md)

**改动**

- 默认隐藏插件市场并收敛入口：`petcore/ui/settings/page_extensions.py`（+8/−4）增加 `SHOW_MARKET_NAV = False`，默认不在左侧导航展示「插件市场」（保留 `petcore/market/` 与 `show_market=True`）；同步收敛 `app.py`/`pet_window.py`/`manual_content.py`/`page_mods.py` 提示至「资源与 DLC」。
- 统一 DLC 模型、状态与网络/安装引擎：
  - 新增 `petcore/dlc/__init__.py`（63 行）、`petcore/dlc/model.py`（628 行，统一 `dlc-index.json` `schema=1` + 兼容适配旧 `packs-index.json` + 版本比较 + 5 类状态/徽标统计，零 Qt/零网络）、`petcore/dlc/state.py`（215 行，原子读写 `<data_root>/dlc-state.json`、`seen_ids`、磁盘一致性校验）、`petcore/dlc/installers.py`（611 行，覆盖 `character_pack`/`local_llm_runtime`/`local_llm_model`/`feature_mod`/`standalone_dlc`/`content_mod` 五类安装/原子更新/卸载、`bind_local_gguf`、Windows SAC 4551/3077 报错与路径隔离删除）。
  - 新增 `petcore/net/dlc.py`（586 行，分层域名白名单——归档放行 GitHub/jsDelivr/Gitee、模型另放行 ModelScope/HF/hf-mirror 含 `us.aws.cdn.hf.co`；ETag/304 与 6h 缓存；`file://` 离线校验；空间预检与单文件/分片/多文件断点 SHA-256 下载）、`petcore/content/importer.py`（+5/−3，新增 `force: bool = False`）。
- 本地模型一条龙托管：新增 `petcore/platform/llm_hardware.py`（128 行，零 Qt 探测内存/CPU/DXGI 显卡/目录余量，并在 `tests/test_petcore_architecture.py` 登记）、`petcore/net/local_llm.py`（66 行，空闲端口首选 9931 + 直连 `/health` 探测）、`petcore/dlc/llm_service.py`（534 行，托管 `llama-server` 子进程、`--jinja --reasoning off`、日志落盘、crash 检测、`api_upsert` 自动写入 `api.json` `local-llm-managed` 与 `shutdown()`）。
- 配置与设置 UI 接线：`petcore/config.py`（+23）与 `petcore/settings_schema.py`（+9/−2）新增 5 个全局键（`dlc_index_url`、`local_llm_models_dir`、`local_llm_runtime_path`、`local_llm_active_model_id`、`local_llm_autostart` 默认 `False`）；新增 `petcore/ui/settings/page_dlc.py`（1225 行）与 `download` 矢量图标（`icons.py` +7），`dialog.py`（+23/−2）注册第 12 页并修复 `select_page` 优先精确匹配 `entry.key`/`entry.title`、`set_dlc_badge()`；`pages_core.py`（+48/−40）将两行重复 `shenshen` 下载行收敛为单一「在线素材包与 DLC」行；`page_api.py`（+31）于「本地模型指南」补一键跳转；`style.py`（+7/−5）补全 DLC 页深色/聚焦样式；`app.py`（+123/−1）接入 `LocalLlmService`、首帧后 5s 静默 DLC 检查角标与双退出清理。
- 发布工具与测试仓库上传：新增 `scripts/build_dlc_index.py`（348 行）；上传测试包与 `dlc-index.json`（保留 `packs-index.json`）至测试仓库 `MerZlin/Animations`。
- 测试与文档：新增 6 份测试文件（1,157 行）并更新 5 份已有测试；新增 `docs/decisions-official-dlc.md` 与 `docs/PR-REPORT-OFFICIAL-DLC-AND-LOCAL-LLM-2026-12-01.md`，更新 `petcore/AGENTS.md`、`docs/INDEX.md`。

**验证**

- `ruff check pet/ petcore/ scripts/ tests/`：通过（exit 0）。
- 时序测试 3× 复跑（`test_petcore_local_llm_service.py` + `test_petcore_dlc_ui.py` + `test_petcore_dlc_download.py`）：3 轮各 11 passed（8.49s / 8.52s / 8.44s）。
- 受影响及架构/设置测试（16 文件，含 6 个新增套件，非沙盒因宿主 `~/.dsh` 访问限制）：**183 passed in 41.71s**；另 `test_petcore_docs.py` + `test_pr_report_discipline.py` + `test_petcore_architecture.py` + `test_architecture.py` = **440 passed in 10.27s**。遗留 `pet/` 全量未跑全（`task-495` 300s 仅达 11% 且未改动 `pet/` 任何文件，沿用 `L202` 口径）。
- 实机验证：从 `MerZlin/Animations` 拉取 `dlc-index.json`（6847.2 ms，6 项）、下载导入 `shenshen-test`（1.93 MB）、v1→v2 原子更新 `demo-dlc` 保留 `config.json`；下载官方 `llama-b12397` 运行时（25,127,043 B，无 SAC 拦截）并绑定真实 `E:\Work\gemma-4-E4B-it-UD-IQ3_XXS.gguf` 完成流式中文对话（TTFT 532.4 ms，全长 1036.1 ms，RSS 2314.03 MB，关闭 258.7 ms 无残留进程）；截取明暗 1100×700 与 720×520 原生字体截图（`hbar_max = 0`）。

**未验证/风险**

- macOS 与 Linux 真机未运行实机下载/推理验证；仅 `llama-cpp-win-cpu` + Windows x64 本地 `gemma-4-E4B` 完成真机跑通，3.5 GiB HuggingFace/ModelScope 整模型在线拉取未跑全量吞吐，仅核验了 `Content-Length` 与重定向域。

## L206 — 2026-12-03 — DLC 安装位置弹窗、>2 GiB/流式进度网速与 aboutme 一条龙安装切换

**问题与根因**

- 实机复现发现此前用户在「扩展管理」把下拉框改选为 `GPT 动作包` 后未点击「填入输入框」，实际安装的是默认值 `character.dsh1`；同时 `url_install._install_sprite_dir` 将临时 `.staging-url-*` 目录拼入提示语，且上游 `hunmer/aboutme-pets/pets/gpt/manifest.json` 声明 `id="gpt1-pet"` / `name="gpt1"`，安装后既无直观目录提示，也未刷新角色下拉与自动切换。
- 超过 2 GiB 大模型文件在 `QProgressBar.setRange(0, int)` 上触发 32 位有符号整数溢出；`aboutme` 逐文件拉取缺少分块字节级网速显示。

**改动**

- 全局安装目录键与自定义目录加载：`petcore/config.py`（累计 +28 vs `HEAD`）与 `petcore/settings_schema.py`（累计 +10/−2 vs `HEAD`）新增全局键 `dlc_install_dir`；`petcore/dlc/state.py`、`petcore/mods/install.py`（+3/−2）、`petcore/content/importer.py`（+6/−3）、`petcore/mods/loader.py`（+9/−3）与 `petcore/dlc/installers.py` 支持任意选定安装基目录、`.petcore-dlc.json` 标记防误删、以及按 `dlc-state.json` 跨重启发现自定义目录角色包（自定义目录内不认 `.trusted`，功能扩展严格受控）。
- 进度网速与流式 `aboutme` 规范化：`petcore/ui/download_progress.py`（+102/−21）统一千分比 `_BAR_SCALE = 1000` 避开 >2 GiB 溢出，新增 `update_multi_progress`（百分比 + 实时字节网速）、`set_installing` 与 `updateGeometry()` 自适应换行；`petcore/net/errors.py`（+4）与 `petcore/net/http.py`（+29/−2）增加 `RequestCancelled`、`on_chunk` 与 `cancel`；`petcore/net/aboutme_repo.py`（+9）、`petcore/content/sprite_pack.py`（+7/−3）、`petcore/net/aboutme_packs.py`（+52/−7）与 `petcore/mods/url_install.py`（+194/−28）对齐 9 套官方 `aboutme` 包为规范目录 id（如 `gpt` -> `character.gpt` / `GPT 动作包`）、流式报告字节进度、写入 `dlc-state.json` 并返回真实目标目录。
- 安装位置弹窗与三端一条龙闭环：新增 `petcore/ui/settings/dlc_install_dialog.py`（246 行），更新 `petcore/ui/settings/dialog.py`（`commit_external_key`）、`pages_core.py`、`style.py`、`petcore/ui/app.py`（+194/−10，新增 `activate_installed_character()` 与全页角色清单刷新）、`page_dlc.py`、`page_mods.py`（+408/−30）与 `page_pets.py`（+286/−53），下载前弹确认安装位置并支持记住默认路径，角色包默认勾选并支持一键安装后自动切换当前角色、打开目录与生成子宠。
- 测试与设置门禁记录：新增并扩展 `tests/test_petcore_dlc_installers.py`、`test_petcore_dlc_ui.py`、`test_petcore_url_install.py`（+89）、`test_petcore_sprite_pack.py`（+42），登记 `docs/SETTINGS-CHANGE-GATES.md`。

**验证**

- 终态全量与关联验证：`ruff check petcore tests` 通过（exit 0）；18 个关联/受影响套件（含 `test_petcore_character_alias.py`、`test_petcore_dlc_*`、`test_petcore_url_install.py`、`test_petcore_sprite_pack.py`、`test_petcore_settings*`、`test_petcore_market_ui.py`、`test_petcore_extensions_nav.py`、`test_petcore_architecture.py`、`test_petcore_docs.py`、`test_petcore_http_port.py`、`test_petcore_http_safety.py`、`test_petcore_local_llm_service.py`）在最后一次代码改动后复跑 **266 passed in 43.88s**（0 失败）。
- 修复前全量 `tests/test_petcore_*.py` 跑批结果：**3457 passed, 4 skipped**（共 307.79s），暴露的 1 处兼容回归（`test_petcore_character_alias.py::test_host_refreshes_the_open_settings_page`）已在终版修复并在 266 例复跑中转绿；另 4 例既有/环境失败与本次改动无关（`test_petcore_net.py::test_http_error_is_raised_without_direct_retry`，因未改动的 `ROUTE_RETRY_STATUSES` 包含 `503`；以及 `test_petcore_screenshot.py` 中 3 例 Windows GDI `BitBlt`/虚拟屏宽高断言在离屏无头会话失败）。
- 原生字体截图验收（移除 `offscreen`）：检查 `location_dialog_light/dark.png`、`dlc_aboutme_1100x760_light/dark.png` 与 `dlc_aboutme/mods/pets_720x520_light.png`，中文渲染清晰、主题切换正常、底部按钮与 `DownloadPanel` 取消按钮无裁切。
- 实机端到端（隔离临时目录）：从实时 GitHub 拉取 `hunmer/aboutme-pets/tree/main/pets/gpt`（`elapsed=26.22s`，`samples=192`，`bytes=11921003`，峰值 `2206599 B/s`），安装至独立自定义目录 `<tmp>/CustomDLC/character.gpt`，`collect_characters(root, paths.mods_dirs(root))` 发现 `gpt`（`GPT 动作包`，8 个动作）并由 `ClipLibrary` 成功构造 `PetClip`。

**未验证/风险**

- 本批未重新打包未签名发布 `exe`；全量 `tests/test_petcore_*.py` 仅在修复 `refresh_character_names()` 之前完整运行一次（3457 passed），修复后对含回归点在内的全部 18 个关联套件全绿复验。

## L207 — 2026-12-09 — 「使用手册 → 给 AI 的提示词」新增小白自制 Mod 分类前置提示词生成器

**背景**：用户希望在提示词页面提供面向零基础小白的 Mod 制作前置提示词，按不同 Mod 类型提供可直接复制给 AI 的开发规范，并支持小白直接描述自己的功能需求后一起发给 AI 生成可安装 Mod。

**改动**

- 随包静态提示词库：新增 `petcore/ui/settings/mod_ai_prompts.py`（438 行，零 Qt/零网络），覆盖 6 类严格对齐 petcore 0.5.0（`api_version="1"`、`schema=1`）真实能力的前置模板——`auto`（通用/先帮我选方案）、`interactive`（轻量互动/定时提醒/菜单小工具）、`chat_view`（对话窗内嵌面板/网页扩展）、`window_game`（独立弹窗工具/桌面小游戏）、`ai_voice_screen`（AI/语音/屏幕与文件联动）、`character`（纯素材角色包）；自动注入本机真实程序目录、数据目录、用户 `mods` 目录、日志路径及冻结/源码 CLI 命令前缀，使用 `str.replace` 安全拼入用户输入（防 `{...}` 花括号触发格式化报错）。
- 设置界面接线与样式：`petcore/ui/settings/page_manual.py`（+186/−21）在「给 AI 的提示词」子页新增「让 AI 帮你做 Mod（小白前置提示词）」卡片（Mod 类型下拉 + 实时类型简介 + 选填「你的想法」需求输入框 + 实时渲染预览框 +「复制 Mod 提示词」/「导出提示词 (.md)」/「前往扩展管理」三按钮，保留原有「设置助手提示词」卡片且 `dirty()` 恒为 `False`）；`petcore/ui/settings/page_mods.py`（+22）在「功能扩展」卡片新增「自己做 Mod → 获取 AI 制作提示词」快捷入口深链 `manual#做 Mod`；`petcore/ui/settings/manual_content.py`（+2/−1）补齐百科入口指引；`petcore/ui/settings/style.py`（+8/−2）统一提示词文本框内边距与焦点蓝框。
- 测试与设置门禁记录：`tests/test_petcore_manual_page.py`（+123）新增 6 类模板渲染/花括号防错/冻结与源码 CLI/类型切换/实时拼接/复制与导出/双向深链/720×500 无横向滚动测试；更新 `docs/SETTINGS-CHANGE-GATES.md`（不新增配置键）。

**验证**

- 静态与自动化测试：`ruff check petcore tests` 通过（exit 0）；`tests/test_petcore_manual_page.py`、`test_petcore_settings.py`、`test_petcore_settings_cli.py`、`test_petcore_settings_coverage.py`、`test_petcore_extensions_nav.py`、`test_petcore_architecture.py`、`test_petcore_docs.py` 共 **112 passed in 35.90s**；文档更新后复跑 `tests/test_petcore_docs.py` 与 `git diff --check` 全绿。
- 跳过说明：本批为孤立设置引导 UI 与随包静态提示词模块，零持久化键、零迁移/生命周期/平台分支改动，按 `AGENTS.md` 跳过全量遗留 `pet/` 与全仓长套件。
- Windows 原生字体截图验收：截取 `manual_mod_prompts_1100x760_light/dark.png`、`manual_mod_prompts_buttons_720x500_light.png` 与 `mods_mod_prompts_link_720x500_light.png`，中文字体与明暗对比度清晰，全部页面与 `720×500` 窄窗 `hbar_max = 0`、无裁切或重叠。

**未验证/风险**

- macOS 与 Linux 真机渲染效果未验证（本机仅测 Windows 原生 Qt 字体截图）。

## L208 — 2026-12-10 — 统一 AI 控制面 Phase 1：自定义素材分组、右键菜单开放编排与设置批改

**背景**：用户反馈无法自定义「播放动画 → 随机动作」子菜单分类（被告知只能改动画文件前缀或改源码），同时希望在 `petcore settings` 公开设置底座上进一步把素材分组、右键菜单等所有用户可调整/自定义内容向 AI 公开可控接口。

**改动**

- 纯引擎层（零 Qt、零 IO）：新增 `petcore/engine/animation_groups.py`（1006 行，按角色 ID 定义 `schema_version=1` 素材分组/别名/置顶收藏/分类排序隐藏、`auto|flat|prefix|custom` 与 `other|flat|auto_prefix|hide` 策略、`resolve_animation_menu()` 单一真值与 8 个原子编辑纯函数，强制先过 `AnimationPolicy.manual_allowed`）与 `petcore/engine/menu_catalog.py`（513 行，26 项核心菜单静态真值、33 枚内置图标真值、`validate_menu_layout()` 1 层深度/去重/`modern_settings` & `quit` 保护及 7 个原子树编辑函数）。
- 存储与快照层（零 Qt）：新增 `petcore/storage/animation_groups.py`（218 行，`<data_root>/animation-groups.json` 目录锁原子写、`.bak` 隔离与 `(mtime_ns, size)` 惰性缓存）与 `petcore/storage/menu_catalog.py`（195 行，`<data_root>/menu-catalog.json` 按摘要去重原子写出及核心/快照/布局三源合并）。
- 统一 CLI 控制面（零 Qt、零网络）：新增 `petcore/ctl/{__init__,common,surface,catalog_cli,anim_groups_cli,menu_cli}.py`（共 1668 行，落地 `petcore ai`、`petcore catalog`、`petcore anim-groups`、`petcore menu`，统一 `--out`/`--file`/`--payload`/`--dry-run`）；升级 `petcore/cli.py`（+31/−6）首位置参数路由防误匹配；增强 `petcore/settings_schema.py`（+40/−1，补充 `value_hint`/`managed_by`）与 `petcore/settings_cli.py`（+187/−13，新增 `--value-file`、`--dry-run` 与事务性 `batch` 批改）。
- 运行时热生效与 UI 入口：`petcore/ui/menu_actions.py`（+64/−127）改由 `resolve_animation_menu()` 与 `store_for(root)` 懒读渲染「播放动画」并保持点击回调传原始动画名；`petcore/ui/app.py`（+42）在 `reload_menu()` 写出 `menu-catalog.json` 快照并在 2s 外部配置重载后刷新菜单与托盘；`petcore/ui/settings/menu_editor.py`（+2/−25）图标列表统一复用 `BUILTIN_ICON_NAMES`；`petcore/ui/settings/pages_core.py`（+256）与 `style.py`（+25/−1）在「菜单 → 播放动画」卡片增加素材分组状态、非模态明/暗适配树预览窗、「复制给 AI 整理」与二次确认「恢复默认分组」；`manual_content.py`（+82/−19）与 `page_manual.py`（+16/−7）升级 AI 助手提示词并同步导出 `ai-surface.json`。
- 测试与文档：新增 `tests/test_petcore_animation_groups.py`（260 行）、`tests/test_petcore_menu_cli.py`（223 行）、`tests/test_petcore_ai_ctl_cli.py`（237 行），更新 `test_petcore_architecture.py`（+13，锁死 `ctl/` 与 `storage/` 零 Qt/零网络）与 `test_petcore_manual_page.py`（+8/−1）；新增 `docs/PETCORE-AI-INTERFACE.md` 与 `docs/PR-REPORT-PETCORE-AI-CONTROL-SURFACE-2026-12-10.md` 并登记 `docs/INDEX.md`。

**验证**

- `ruff check petcore tests` 0 错通过；聚焦套件 127 passed；全量 `tests/test_petcore_*.py` + `test_pr_report_discipline.py` 共 **3890 passed, 4 skipped**（4 例失败与 L206 既有 `test_petcore_net.py` 1 例及离屏 GDI `test_petcore_screenshot.py` 3 例完全一致，0 新增回归）；8 核并发压力复跑受影响套件 3 遍（每遍 99 passed，6.08–6.11s）。
- 性能实测（Win32 / Python 3.12.10）：114 动画 `resolve_animation_menu()` 自定义 8 组中位 **0.48 ms**（P95 0.77 ms），`AnimationGroupStore` mtime 命中 **0.045 ms**，`ai surface` 子进程 **206 ms** 且 `PySide6` 加载模块数为 **0**，稳态零新增线程/定时器/写盘。
- Windows 原生 Qt（非 `offscreen`）实机端到端：启动自动产出 34 项 `menu-catalog.json`；运行中 CLI 改 `shenshen` 分组与别名后右键即时生效；CLI 改右键菜单经真实 2s 定时器热重载生效（0.20s 命中）；7 张明/暗及 `720×500` 截图经视觉审查确认全绿（修复预览弹窗主题混杂与卡片底部多余分割线后复核全部 PASS，`hbar_max = 0`）。

**未验证/风险**

- Phase 2（人格卡/待办/长期记忆/表情包清单/API 非密钥规格/多宠视图）与 Phase 3（可视化拖拽动画分组编辑器 + 薄封装 stdio MCP Server）按计划留待下一批次；未在本批重新构建冻结安装包，亦未在 macOS/Linux 真机复测渲染。

## L209 — 2026-12-10 — 统一 AI 控制面 Phase 2：人格卡、待办、长期记忆、表情包、API 非密钥规格与多宠视图

**背景**：在 L208（Phase 1）落成 `ai / catalog / anim-groups / menu / settings` 控制面底座后，继续按批准计划推进 Phase 2，把剩余所有用户可调整、自定义、输入的数据域接入同一套零 Qt、零网络、带锁、可干跑（`--dry-run`）的统一 JSON CLI 控制面，补齐运行期热重载与安全红线。

**改动**

- 共享存储与热重载底层（零 Qt、零网络）：
  - 新增 `petcore/storage/personas.py`（325 行）统一包内只读预设发现与用户目录 `<data_root>/feature-data/ai.chat/personas/*.json` 带锁原子写，`examples/petcore-mods/ai.chat/host/persona_presets.py`（+48/−161）切换为委托复用；`examples/petcore-mods/ai.chat/host/runtime.py`（+49/−12）将人格卡与表情包缓存键升级为单文件 `(mtime_ns, size)` 签名并接入侧边覆盖。
  - 新增 `petcore/storage/todos.py`（288 行）共享 v2 待办模型与 `TodoStore.reload_if_changed()`，`examples/petcore-mods/reminder.todo/host/{model,store,runtime}.py`（+30/−162）复用该底层并在 `store(slot)` 自动热刷新。
  - 扩展 `petcore/mods/meme_images.py`（+215/−18）：新增随包只读目录保护（`is_bundled_dir`），随包目录写入强制改落 `<data_root>/meme-overrides.json` 侧边覆盖文件，自定义目录写 `<dir>/meme-manifest.json`，绝不修改图片文件或随包资产目录。
  - 增强 `petcore/api/store.py`（+109/−21）与 `petcore/ui/app.py`（Phase 2 +12）：`ApiStore` 写入接入 `config_write_lock`、盘面刷新与 Windows 退避 `os.replace`，新增 `reload_if_changed()` 并挂载到 `CoreHost` 既有 2s 外部配置监听（零新线程、零新定时器，热刷新后清空 `AccountService` 余额缓存，设置窗打开期间延后）。
- Phase 2 六域控制面 CLI 与优化：
  - 新增 `petcore/ctl/persona_cli.py`（498 行）、`petcore/ctl/todo_cli.py`（473 行）、`petcore/ctl/memory_cli.py`（559 行，直读 `<data_root>/interop/memory/<char>/card.json`、`_SECRET_RE` 拒收密钥、`search` 纯只读不改 `recall_count`）、`petcore/ctl/meme_cli.py`（416 行）、`petcore/ctl/api_service_cli.py`（406 行，硬拦截一切凭据字段与 `SECRET_HEADERS`，仅报 `has_key` 布尔值）、`petcore/ctl/pets_cli.py`（208 行）。
  - 更新 `petcore/ctl/common.py`（Windows 控制台/管道 stdout 自动 UTF-8 重配；`load_all_characters` 显式传 `frameseq_mode="off"` 避免传递导入 `pet`→`PySide6`，将 `pets list` 由加载 19 个 Qt 模块/493.5 ms 降至 **0 Qt 模块 / 214.6 ms**）。
  - 更新 `petcore/cli.py`（Phase 2 +24 路由 6 域）、`petcore/ctl/surface.py`（13 域全量自发现、修正 `memory_dir` 指向 `interop/memory`、新增 `meme_overrides` 路径与 `ai status` 5 域摘要）、`petcore/settings_schema.py`（`todo_items` 标 `managed_by="petcore todo"`，补充 `ai_persona`/`ai_service` 提示）及 `petcore/ui/settings/manual_content.py`（补齐 Phase 2 命令范式）。
- 测试与文档：新增 `tests/test_petcore_phase2_ctl_cli.py`（702 行），扩充 `tests/test_petcore_config_reload.py`（+42）与 `tests/test_petcore_manual_page.py`（Phase 2 +12）；更新 `docs/PETCORE-AI-INTERFACE.md`、`petcore/AGENTS.md`、`docs/INDEX.md`，并产出 `docs/PR-REPORT-PETCORE-AI-CONTROL-SURFACE-PHASE2-2026-12-10.md`。

**验证**

- `ruff check petcore tests examples/petcore-mods/ai.chat/host examples/petcore-mods/reminder.todo/host` 0 错通过；`git diff --check petcore tests examples` 通过；聚焦 17 个测试文件 **251 passed**；8 核满载并发 3× 压力复跑受影响 8 个测试文件 **3/3 PASS**（每遍 107 passed，4.90–5.07s）；全量 `tests/test_petcore_*.py` + `test_pr_report_discipline.py` 共 **3901 passed, 4 skipped**（4 失败与 L206 既有 `test_petcore_net.py` 1 例及离屏 GDI 3 例完全一致，0 回归）。
- 性能实测（Win32 / Python 3.12.10）：`ApiStore.reload_if_changed()` 稳态未变命中中位 **0.0046 ms**（P95 0.0059 ms），`TodoStore.reload_if_changed()` 中位 **0.0043 ms**（P95 0.0074 ms），120 图 `meme_images.catalog()` 含侧边合并中位 **1.835 ms**；全部 7 条子进程 CLI 实测加载 `PySide6` 模块数均为 **0**（194–373 ms）。
- Windows 原生 Qt（`QApplication.platformName() == "windows"`）实机验证：真实 `CoreHost` + 2s `QTimer` 下，`persona create --activate` 1.508s 热切换、`todo add/next` v2 落盘生效、`memory add` 拒收 `sk-` 并即时入 `CoreHost.memory`、`meme set-meta` 写 `meme-overrides.json` 且随包目录零写入、`api-service upsert` 拒收 `api_key` 并 0.005s 命中下一拍重载进 `CoreHost.api_store`。

**未验证/风险**

- 本机仅实测 Windows 源码环境，macOS/Linux 真机与冻结安装包未在本批重建验证；Phase 3（设置页可视化拖拽素材分组编辑器 + 薄封装 stdio MCP Server）按计划留待后续可选推进。

## L210 — 2026-12-10 — 统一 AI 控制面 Phase 3：可视化素材分组编辑器、stdio MCP Server、Watt Toolkit GitHub 加速推荐与未签名 Windows 打包

**背景**：按批准计划推进 Phase 3（Phase 3A 设置页可视化拖拽素材分组编辑器 + Phase 3B 薄封装 stdio MCP Server），同步回应用户要求在所有 GitHub 下载相关页面推荐开源加速工具 Watt Toolkit（`https://steampp.net/`），并在验证收口后构建隔离目录未签名 Windows 主程序与安装器。

**改动**

- Phase 3A — 可视化拖拽素材菜单分组编辑器与公共样式修复：
  - 新增 `petcore/ui/settings/anim_groups_editor.py`（1517 行）：实现非模态 `AnimationGroupsEditorDialog` 与 `_AnimGroupTree`（一层拖拽不变式守卫 + 未分组池垫底），提供「分类与分组 / 置顶收藏」双标签页、一键「从默认前缀生成分组」、前缀/关键词自动匹配规则、显示别名、右侧实时预览（严格尊重 `anim_blocked`）与 `<740 px` 纵向堆叠响应；直接读写 `AnimationGroupStore`（`<data_root>/animation-groups.json`），不新增 `config.json` 键且绝不改原动画文件名。
  - 更新 `petcore/ui/settings/pages_core.py`（`MenuPage` 新增主按钮「整理素材分组…」并把 2×2 按钮内嵌进同一设置行消除多余分割线）、`petcore/ui/settings/base.py`（`make_button(primary=True)` 同步打 `primary="true"` 属性）与 `petcore/ui/settings/style.py`（补齐编辑器明暗 QSS、`QPushButton[primary="true"]` 样式兜底与 `QLineEdit#settingHint` 浅色可读性修复）。
- Phase 3B — 薄封装 stdio MCP Server（`petcore mcp`）：
  - 新增 `petcore/ctl/mcp_server.py`（755 行）：纯标准库 JSON-RPC 2.0 over stdio（零 Qt、零网络、零常驻端口、零重复业务逻辑），自动从 `surface.domain_specs()` 派生 13 个域工具并暴露 4 个只读 JSON 资源，进程内直调复用既有 CLI 处理器（完整继承锁、干跑、密钥拒收、菜单保护与 `--read-only` / `--describe`）。
  - 更新 `petcore/cli.py`（接入 `mcp` 路由）、`petcore/ctl/surface.py`（`mcp` 晋升可用域，总计 14 域，`PLANNED_DOMAINS = ()`）与 `petcore/ui/settings/manual_content.py`（补充 MCP 直连章节）。
- GitHub 下载加速推荐（Watt Toolkit）：
  - `petcore/ui/external_links.py` 新增 `WATT_TOOLKIT_URL = "https://steampp.net/"`；分别接入 `pages_core.py`（「常规 → 数据」紧邻下载镜像）、`page_dlc.py`（顶部说明、内联加速行与清单失败提示）、`page_about.py`（「Core 更新」卡片）、`page_mods.py`（「从链接安装」卡片 `expand=True` 紧凑按钮）、`pack_download.py`（超时失败提示）及 `manual_content.py`（FAQ 专题），全部满足 720×500 零横向溢出。
- 测试、文档与未签名构建：新增 `tests/test_petcore_phase3_editor_mcp_watt.py`（568 行）；更新 `docs/PETCORE-AI-INTERFACE.md`、`petcore/AGENTS.md`、`docs/INDEX.md` 并产出 `docs/PR-REPORT-PETCORE-AI-CONTROL-SURFACE-PHASE3-2026-12-10.md`；隔离构建未签名 `dist-unsigned-2026-12-10/dsh-pet-core/dsh-pet-core.exe`（SHA-256 `BBADBE42...17DB`）与 `dist-unsigned-2026-12-10/dsh-pet-core-setup.exe`（SHA-256 `1E093EAC...E9CC`）。

**验证**

- `ruff check petcore tests examples/petcore-mods/ai.chat/host examples/petcore-mods/reminder.todo/host` 0 错；`git diff --check` 通过；Phase 3 + 720px 窄窗与设置页聚焦套件 **109 passed**；8 核满载 3× 并发压测 **3/3 PASS**（每遍 52 passed）；全量 `tests/test_petcore_*.py` + `test_pr_report_discipline.py` 共 **3910 passed, 4 skipped**（仅余 L206 既有 4 例环境失败，0 回归）。
- 性能实测（Win11 / Python 3.12.10）：`build_tool_definitions` 中位 **0.0988 ms**、`tools/list` **0.0969 ms**、`tools/call(settings get)` **3.6446 ms**、`petcore mcp --describe` 子进程 **204.54 ms** 且 `PySide6` 加载模块数为 **0**；106 动画编辑器冷构造 **24.86 ms**、前缀建组 + 预览 **3.81 ms**；稳态零新增线程/端口/写盘。
- Windows 原生 Qt（`platformName() == "windows"`）实机与冻结冒烟：真实 `CoreHost` + 2s `QTimer` 经子进程 `petcore mcp` 修改 `scale=1.35` 后 **1.779 s** 热重载生效；13 张明暗/720×500/680×540 截图经三轮独立视觉复检 **13/13 全部 PASS**；冻结未签名 `dsh-pet-core.exe` 干净目录 `--check --strict` 退出 0（0 诊断），且真实 OS stdio 管道直连 `dsh-pet-core.exe mcp` 原生通过（`rc=0`, `tools=13`, `stderr=''`, `NotSigned`）。

**未验证/风险**

- 本机 Smart App Control 关闭（`0`），未签名产物在开启 SAC 的外部机器会被系统拦截（预期边界）；未在 macOS/Linux 真机复测渲染与打包，未实际运行未签名安装器覆盖本机既有安装。

## L211 — 2026-12-14 — 拖动不中断动画、主分支手感多宠碰撞与减速推动、桌宠互聊（175 组预制+AI 批量扩充）及聚众神秘仪式

**背景**：回应用户四项多宠与交互体验需求：（1）鼠标拖动大肥鱼时支持不中断当前动画；（2）多宠碰撞对齐主分支手感，解决穿模与走路卡死，并让走路可推动挡路桌宠且双方同步减速；（3）主宠与子宠靠近时主动走近冒气泡聊天，配 150+ 组预制多轮词库 + 设置页 AI 批量扩充，并按语义播放吃东西、捂嘴笑等动画；（4）右键与设置页一键召集全员围圈举行神秘仪式（随机 / 全员干饭祭典 / 全员敲桌召唤）。

**改动**

- **拖动不中断动画（`drag_keep_animation`）**：
  - `petcore/config.py`、`petcore/settings_schema.py` 新增按宠布尔键 `drag_keep_animation`（默认 `False`）；`petcore/ui/settings/page_interaction.py`「拖拽与弹弓」分页新增开关行。
  - `petcore/ui/pet_window.py` 在普通左键拖动、穿透左键长按拖动及轻放松手时保留当前播放片段与 `_loop_active`；若 `drag_physics_enabled` 实际触发抛掷甩飞（`thrown`），按用户确认仍切抛掷空中动画。
- **主分支手感多宠碰撞与走路减速推动**：
  - `petcore/engine/collision.py`（+512 行，零 Qt）：移植主分支 `swept_circle_chain_collision`（帧间圆链 TOI 二次方程）、`PairImpulse`、`solve_multi_body`（4 轮最深重叠优先迭代分离 + 合并写回 + O(N) 预计算当前/扫掠包围盒与位移标记）与 `walk_push_speed_factor`（等重 `0.50×`，钳制 `[0.25, 0.65]`）。
  - `petcore/ui/motion.py` 新增 `sync_position()`、`apply_impulse()` 与 8ms 抛掷物理子步；`petcore/ui/pet_manager.py` 升级 16ms `PreciseTimer` + 空闲签名豁免、拖拽宠无限质量与差分速度采样（快甩拍飞/慢拖推开钳屏）、多体扫掠解算、亚像素残差累加器、浅擦防抖、探头宠高速被撞保留首轮冲量后恢复，以及 `resolve_walk_step`（最多 6 宠链式减速推动）；`petcore/ui/pet_window.py` 改为增量走位 `_step_walk_delta`、0.45s 连续受阻自主漫游收口，并兼容外部直插无 `last_x` 的墙钟计划。
- **多宠靠近互聊、语义选动画与聚众神秘仪式**：
  - 新增纯逻辑模块 `petcore/engine/social_anims.py`（223 行，匹配 `eat`[shenshen 21 个吃动画，排除 `是啊，吃什么`] / `giggle` / `greet` / `chat` / `slam`，尊重 `anim_blocked`）、`petcore/engine/pet_social.py`（270 行，邻近筛选、面对面落位、极角排序无交叉围圈）、`petcore/storage/social_scripts.py`（325 行，零 Qt/零网络，加载随包 `petcore/content/data/pet_social_scripts.json` 175 组多轮对话并管理 `<data_root>/pet-social-scripts.json` 原子写入/去重与 LLM 批量提示词解析）。
  - 新增 `petcore/ui/pet_social.py`（657 行，`PetSocialCoordinator`，0.5Hz `CoarseTimer`，`<2` 宠停表，管理互聊状态机与 ~15s 神秘仪式全流程）与 `petcore/ui/social_generator.py`（116 行，`SocialScriptGenerateJob(QThread)` 经 `ApiPort.stream_chat` 批量扩充词库）。
  - 全局键 `pet_social_enabled`（默认 `True`）接入 `config.py`、`settings_schema.py`、`PetManager.SHARED_KEYS`；右键「桌宠控制」新增 `mysterious_ritual` 子菜单（同步更新 `menu_actions.py`、`menu_catalog.py`、`petcore-default-v1.json`、`menu_layout.py`、`coverage.py`）；`page_pets.py` 新增「互动与神秘仪式」卡片（2×2 仪式按钮适配 720×500 窄窗，并修复 `PetsPage.dirty()` 既有缺陷）。
- **测试与文档**：新增 `tests/test_petcore_drag_keep_animation.py`（322 行）、`tests/test_petcore_collision_main_parity.py`（334 行）、`tests/test_petcore_social_and_ritual.py`（488 行）；更新 `tests/test_petcore_menu_layout.py`、`petcore/AGENTS.md`、`docs/SETTINGS-CHANGE-GATES.md`、`docs/INDEX.md`，交付报告见 `docs/PR-REPORT-PETCORE-DRAG-SOCIAL-RITUAL-COLLISION-2026-12-14.md`。

**验证**

- `ruff check petcore tests/test_petcore_*.py` 0 错；`git diff --check -- petcore tests` 通过。
- 8 个受影响时序测试族（106 例）在并发满载下 3× 复跑 **3/3 PASS**（5.82s / 5.85s / 5.83s）；全量 `tests/test_petcore_*.py` 共 **3529 passed, 4 skipped**，仅 1 例既有无关失败 `tests/test_petcore_net.py::test_http_error_is_raised_without_direct_retry`（`petcore/net/` 未动，本机代理 503 重试所致，0 回归）。
- 性能实测（Win11 / Python 3.12.10 / PySide6 6.12.0）：`solve_multi_body` 全员移动扫掠 `N=2: 0.007ms`、`N=4: 0.014ms`、`N=16: 0.063ms`、`N=99: 0.989ms (p95=1.034ms)`（经 O(N) 扫掠包围盒预计算从 30.55ms 提速 ~30×）；3 宠真窗 `_tick_collision` 空闲豁免 `0.0555ms` / 活跃 `0.1745ms`；走路推动 1 宠 `travel_a=40px, travel_b=40px`（对比正常 80px 精确 `0.50×`）；`social._poll_proximity` `0.9µs`。
- Windows 原生 Qt（`platformName=windows`，非 offscreen）3 宠实机冒烟通过；`InteractionPage[drag]` 与 `PetsPage` 明/暗/720×500 共 6 张原生字体截图 `visible_content_hbar_max == 0`，独立视觉复检 **6/6 PASS**。
- 冻结签名构建与安装包（`rel-2026-12-15/`，dev 证书 `217337C0…442E1`）：`dsh-pet-core.exe`（16,743,472 B / SHA-256 `296E9E56…48EC87` / `Valid`）与 `dsh-pet-core-setup.exe`（353,995,032 B / SHA-256 `475F6BDC…79DEB` / `Valid`，含签名卸载器）；干净 `APPDATA` 下 `--check --strict` 退出 0（`menu_template=json`、`characters=1`、`builtin_images=24`、`daily_lines=1200`、`diagnostics=0`），已核验 `_internal/petcore/content/data/pet_social_scripts.json`（175 组 / 55,077 B）随包打入。

**未验证/风险**

- 本机仅实测 Windows 源码环境与冻结 `--check --strict`，macOS/Linux 原生 GUI 渲染未在本机验证；「AI 批量生成扩充」在单测中使用 mock `ApiPort.stream_chat` 验证完整线程/落盘/取消闭环，未连接真实付费外部 LLM Key 实测网络生成；未实际运行 `dsh-pet-core-setup.exe` 覆盖本机既有安装（交由用户测试）。

## L212 — 2026-12-15 — 旅行青蛙玩法插件 `fun.travel`（10 位 AI 娘 Q 版串门 + 6 篇明日方舟旁观见证 + 三页手账 UI）

**背景**：应用户需求新增旅行青蛙玩法插件，并严格将插件留在项目路径 `examples/petcore-mods/fun.travel/` 下、不写入 C 盘；UI 参考 GitHub 热门旅行青蛙项目（如 `NibbinNone/travel-frog`、`iamyours/dango-travel`）重做为简洁清晰的三页手账风格；10 位串门角色按 B 站 UP 主 ZipZipPipe《大AI和小AI们》、这个刀子真甜（Q 版蓝色大肥鱼）及 `ai-chan-sheets` 社区经典设定制作，同时加入 6 篇《明日方舟》感人场景旁观见证事件。

**改动**

- **新建官方功能扩展 `examples/petcore-mods/fun.travel/`（零 Core 修改）**：
  - 清单与入口：`mod.json`（23 行，`id="fun.travel"`、`kind="feature"`）、`host/__init__.py`（3 行）、`host/factory.py`（47 行，注册右键「旅行手账」菜单与「旅行青蛙」设置页）。
  - 零 Qt/零网络核心：`host/catalog.py`（183 行）、`host/engine.py`（376 行，行囊加权选点、反重复离线来信、行程状态机、旁观者 LLM Prompt 守卫、亲密度与收集度）、`host/store.py`（299 行，原子写盘、损坏自动备份自愈、60 张非收藏上限与永久收藏、自定义封面安全拷贝）、`host/llm.py`（134 行，仅经 `HostPorts.api.stream_chat` 现写并静默回退离线库）、`host/runtime.py`（852 行，多宠出行与跨重启恢复、延迟 2.2s 暂离隐身与多路径恢复可见、半途动态、到点图文气泡/托盘回退、长期记忆写入、可选朗读与已拜访好友回访）。
  - 界面与设置：`host/panel.py`（1718 行，非模态三页「旅行手账」弹窗，含明暗双套纸感 QSS、细圆角滚动条、自绘矢量邮戳、440px 窄窗与大字号零横向溢出）、`host/settings_page.py`（307 行，完整 `dirty()`/`confirm_save()`/`discard_changes()`/`keywords()` 契约）。
  - 随包数据与插画：`resources/data/travel_catalog.json`（512 行，7 行囊道具、10 位 AI 娘/梗伙伴、6 篇明日方舟见证、48 篇离线手写来信、30 条好友回访台词）+ `resources/images/{friends,events}/*.webp`（16 张统一手绘 `768×432` WebP，共 1,193.1 KB）。
- **仓库接线与测试/文档**：更新 `packaging/petcore.iss`（+3 行，`mod_travel` 默认不勾选任务）、`scripts/install_example_mods.ps1`（+2/−1）、`examples/petcore-mods/README.md`（+3/−1）、`tests/test_petcore_example_mods.py`（+1）；新增 `tests/test_petcore_travel_mod.py`（582 行）与交付报告 `docs/PR-REPORT-PETCORE-TRAVEL-FROG-MOD-2026-12-15.md`，并在 `docs/INDEX.md`、`docs/PETCORE-LOG-INDEX.md` 登记。

**验证**

- `ruff check examples/petcore-mods/fun.travel tests/test_petcore_travel_mod.py tests/test_petcore_example_mods.py` 0 错。
- `pytest -q tests/test_petcore_architecture.py tests/test_petcore_installer_mods_opt_in.py tests/test_petcore_example_mods.py tests/test_petcore_travel_mod.py` **26 passed**；`test_petcore_travel_mod.py` 3× 并发压测 **3/3 PASS**；`scripts/build_petcore_extensions.py --packs fun.travel --strict` 产包 `1,277,333 B`（27 文件、`blocked=0 unknown=0`）。
- 全量 `tests/test_petcore_*.py` 跑完 **3536 passed, 4 skipped**（顺手捕获并修复大字号下明信片底栏 19px 溢出，修复后插件测试 8/8 通过；仅余既有无关的 `test_petcore_net.py::test_http_error_is_raised_without_direct_retry`，0 回归）。
- 性能与视觉实测（Win11 原生 `platformName=windows`）：词库冷加载 `0.640 ms`、16 张 WebP 解码 `71.52 ms`、选点 `12.94 µs`、结算落盘 `2.001 ms`、60s 稳态巡检 `150.86 µs`；16 张插画独立视觉审查 **16/16 PASS**，8 张明/暗/440px 原生界面截图修复残影与标题重复后 **8/8 PASS**（`visible_content_hbar_max == 0`）。

**未验证/风险**

- LLM 现写分支在单测中以 mock `ApiPort.stream_chat` 覆盖完整线程/超时/离线回退闭环，未连真实付费外部 LLM Key 实测网络生成；按用户要求未安装到 C 盘 `%APPDATA%`；macOS/Linux 原生 GUI 渲染未在本机实测。

## L213 — 2026-12-15 — 旅行青蛙插件 `fun.travel` v1.1.0：扩充 AI 圈大佬趣事、鲸鱼娘组合、多 AI 娘与全员联欢及方舟新见证

**背景**：在 `L212` 基础上响应用户要求，大幅丰富 `examples/petcore-mods/fun.travel/` 事件库与互动组合（仍严格留在项目路径、零修改 `petcore/` 核心、不写入 C 盘）：新增 AI 圈大佬幽默旁观趣事（梁文峰、奥特曼、达里奥及跨时空圆桌/算力夜市冷笑话）、鲸鱼娘几几组合、多 AI 娘聚会、含咕咕嘎嘎小企鹅与 Doro 的跨界联欢和全员大合影野餐，并增补 2 篇经典《明日方舟》感人旁观见证。

**改动**

- **数据与插画（16 → 30 目的地、48 → 90 离线明信片、16 → 30 张 768×432 WebP）**：
  - `resources/data/travel_catalog.json`：行囊扩充至 6 款零食（新增「聚会分享拼盘」「吃瓜龙井瓜子」，保持 3×2 对称网格）+ 3 款护身符；新增 14 个目的地——5 篇 `anecdote`（`joke_liang` 梁文峰省卡龙井、`joke_altman` 奥特曼草莓画饼、`joke_dario` 达里奥三万字宪章、`joke_three_ceos` 三人跨时空圆桌、`joke_gpu_queue` 算力夜市冷笑话）、7 场 `party`（`party_double_fatfish` 双肥鱼×Claude、`party_whales_cat_bun` 双肥鱼×猫娘×豆包、`party_domestic_tea` 千问×GLM×豆包×小肥鱼、`party_studio_quartet` 海风片场四重奏、`party_orange_derby` Doro×咕咕嘎嘎×猫娘×豆包滚橘子大赛、`party_snow_boardgame` 暖炉桌游夜、`party_allstar_picnic` 全员星光草坪大野餐，每场均配 3 条组团桌面回访气泡）、2 篇 `witness`（`ak_lingering_echoes` 尘影余音双大提琴、`ak_near_light` 长夜临光耀光）。
  - `resources/images/{anecdotes,parties,events}/*.webp`：新增 14 张 Nano Banana 手绘绘本风 768×432 WebP 插画（1,034.8 KB；全 30 张合计 2,227.9 KB / 2.18 MiB）。
- **纯逻辑、运行时与四分类手账 UI**：
  - `host/catalog.py`：放行 `VALID_KINDS = ("visit", "party", "anecdote", "witness")`，新增 `parties()`、`anecdotes()`、`by_kind()`、`return_visit_candidates()`。
  - `host/engine.py`：新增 `KIND_META` 展示文案、`party_platter`/`longjing_melon_seeds` 加权规则、4 类独立 LLM Prompt 守卫（方舟克制旁观 / AI 圈善意吃瓜幽默 / 多人聚会互动 / 单人串门）与记忆摘要、`collection_summary` 4 类与总计字段。
  - `host/runtime.py`：`trigger_friend_visit` 支持单人好友与多人聚会组合组团回访，拒绝纯旁观趣事与方舟见证。
  - `host/panel.py` & `host/settings_page.py`：出发筛选改为全宽「随缘出发（30 种奇遇）」+ 2×2 四类网格，明信片筛选改为 2×3 网格，图鉴扩充至 4 个分区（聚会分区支持「请来串门」），设置页文案改为动态统计并补充新搜索关键词；同步更新 `mod.json`（v1.1.0）、`packaging/petcore.iss`、`examples/petcore-mods/README.md` 与 `tests/test_petcore_travel_mod.py`。

**验证**

- `ruff check examples/petcore-mods/fun.travel tests/test_petcore_travel_mod.py tests/test_petcore_example_mods.py` 0 错。
- `pytest -q tests/test_petcore_architecture.py tests/test_petcore_installer_mods_opt_in.py tests/test_petcore_example_mods.py tests/test_petcore_travel_mod.py` **26 passed**（遍历 5 种出发筛选 × 6 种明信片筛选 × 3 种窗体尺寸全程 `hbar_max == 0`）；`test_petcore_travel_mod.py` 3× 并发压测 **3/3 PASS**。
- `scripts/build_petcore_extensions.py --packs fun.travel --strict` 产包 `fun.travel-1.1.0.zip`（41 文件、`2,355,486 B` = 2.25 MiB、`blocked=0 unknown=0`）。
- Win11 原生（`platformName=windows`）实测：词库冷加载 `1.927 ms`、30 张 WebP 解码 `153.63 ms`、选点 `23.38 µs`、结算落盘 `2.317 ms`、60s 巡检 `196.21 µs`；14 张新插画独立视觉审查 **14/14 PASS**，10 张原生明暗/窄窗 UI 截图独立视觉审查 **10/10 PASS**（并顺手收紧 440px 卡片徽章顶部对齐与 4 字圆形邮戳防单字折行）。

**未验证/风险**

- LLM 现写与真实公网 API Key、macOS/Linux 原生渲染与 C 盘安装仍同 `L212` 边界（未连真实付费外部 Key、未写入 C 盘 `%APPDATA%`）。

## L214 — 2026-12-15 — 旅行青蛙插件 `fun.travel`：按经典原图校准「咕咕嘎嘎小企鹅（终末地女管理员）」4 张插画与词库文案

**背景**：用户反馈此前画出的「咕咕嘎嘎小企鹅」为穿黑白黄外套的动物企鹅形象有误。经核查 KnowYourMeme `Gugu Gaga Penguin` 原图参考，经典二创造型实为**身穿炭黑+白肚皮企鹅连体布偶装的 Q 版终末地女管理员少女**（兜帽额头带小黄嘴与豆豆眼、兜帽内完整露出无面罩的黑短发齐刘海+银发卡软萌笑脸、脖子挂标志性银色金属搭扣颈环、黑色小企鹅鳍袖与橘黄蹼脚，无呆毛、无黄条纹外套、脸上无鸟嘴）。

**改动**

- **4 张含咕咕嘎嘎小企鹅插画对照原图全部重绘并压制为 `768×432` WebP**：
  - `examples/petcore-mods/fun.travel/resources/images/friends/gugugaga.webp`（67.1 KB）
  - `examples/petcore-mods/fun.travel/resources/images/parties/party_orange_derby.webp`（78.5 KB）
  - `examples/petcore-mods/fun.travel/resources/images/parties/party_snow_boardgame.webp`（94.8 KB）
  - `examples/petcore-mods/fun.travel/resources/images/parties/party_allstar_picnic.webp`（87.6 KB）
  - 全 30 张 WebP 总体积 `2,219.8 KB`（`2.17 MiB`）。
- **同步修正词库文案**：更新 `examples/petcore-mods/fun.travel/resources/data/travel_catalog.json` 中 `gugugaga`、`party_orange_derby`、`party_snow_boardgame`、`party_allstar_picnic` 四处条目的 `tagline` / `llm_hint` / `mid_glimpses` / `offline_letters` / `return_visit_lines`，清除「黑白黄条纹装」「头顶呆毛」「兜帽面罩」等错误描述，统一为炭黑企鹅连体布偶装 + 黑短发银发卡笑脸 + 兜帽额头小黄嘴 + 银色颈环扣设定。

**验证**

- 只读视觉审查代理将 4 张新图与标准原图逐张对照核验，**4/4 PASS**（人物脸部、短发银发卡、兜帽额头黄嘴豆豆眼、银色颈环扣、同框其余角色及无多余文字全部合格）。
- `ruff`、`pytest` 6 组门禁（451 passed）、`scripts/build_petcore_extensions.py --packs fun.travel --strict` 严格白名单构建与 Win11 原生截图基准全部复跑通过，C 盘未写入。

**未验证/风险**

- 仅修改 `examples/petcore-mods/fun.travel/` 静态插画与词库文案，未改动 `petcore/` 核心或运行逻辑。

## L215 — 2026-12-15 — 旅行青蛙插件 `fun.travel`：引入 ZipZipPipe 官方三视图与「这个刀子真甜」原版团子参考全面重绘 21 张插画并校准词库

**背景**：用户希望全部 AI 娘与梗伙伴形象严格贴近 ZipZipPipe 官方三视图和「这个刀子真甜」原版 1.7~2 头身团子体态（非普通细长二次元比例）。

**改动**

- **引入公开官方三视图与原版团子直接引导生图（临时参考均仅存会话 scratch，不入库）**：
  - 拉取 `lmy414/ai-chan-sheets`（CC BY-NC-SA 4.0）9 套 ZipZipPipe 官方三视图、`hunmer/aboutme-pets` 5 位 AI 娘原版团子头像（`gpt`/`gemini`/`glm`/`qwen`/`claude`）、本项目内置 `shenshen`（这个刀子真甜 1.7 头身大肥鱼原版帧）、KnowYourMeme 经典四脚白胖 `Dororong` 原图与已校准的咕咕嘎嘎企鹅布偶装原图；
  - 保留 8 张明日方舟见证图与 `friends/gugugaga.webp`（9 张不变），以合成参考卡/多角色参考条直接驱动重绘全部其余 **21 张 `768×432` WebP**（9 张单人串门 `friends/*.webp` + 7 张多人聚会 `parties/*.webp` + 5 张 AI 圈趣事 `anecdotes/*.webp`），全 30 张 WebP 总体积降至 `2,137.7 KB`（`2.09 MiB`）。
- **同步修正词库细节**：更新 `examples/petcore-mods/fun.travel/resources/data/travel_catalog.json`（13 处），将 GPT（淡紫瞳/纯白银淡紫裙无金色/OpenAI 六瓣绳结）、Gemini（玫红+琥珀金异色瞳/藏蓝星空偶像裙）、GLM（黑底白绒大狐耳+白尖黑大狐尾+额前蕾丝黑色睡眠眼罩+方形 Z 徽章双银铃）、豆包（紫青渐变侧马尾+SEED 工牌与腰链终端）、千问（深靛蓝白毛边小圆帽+左肩麻花辫+金骨折扇与口金包）、MiniMax（米白声波报童帽+暖驼格纹胶片开衩裙+粉色海螺耳坠）、Claude（太阳花星芒发饰+棕皮书）、小肥鱼（白蕾丝发箍+蓝色喷水鲸鱼围裙）与 Doro（四脚白胖 Dororong）全部校准至官方三视图标准。

**验证**

- 两轮只读视觉审查代理对照官方三视图与原版团子逐张核验：**9/9 单人团子 PASS** + **12/12 聚会/趣事团子 PASS**（连同既有 9 张达 **30/30 PASS**）。
- `ruff` 0 错、`pytest` 6 组门禁 **451 passed**、`scripts/build_petcore_extensions.py --packs fun.travel --strict` 严格构建（41 文件、`blocked=0 unknown=0`）、Win11 原生截图刷新 `visible_content_hbar_max == 0`，且确认 C 盘 `%APPDATA%\dsh-pet-core\mods\fun.travel` 未写入。

**未验证/风险**

- 仅更新 `examples/petcore-mods/fun.travel/` 静态插画与词库文案，零修改 `petcore/` 核心代码与运行逻辑；参考图全留会话 scratch 未污染仓库。

## L216 — 2026-12-15 — 旅行青蛙插件 `fun.travel` v2.0.0：手绘小屋大厅、家具玩具互动、三叶草/杂货/福引摇奖、桌边留粮与 10 位团子 AI 娘上门做客

**背景**：在调研《旅行青蛙（旅かえる）》与《旅行青蛙：中国之旅》核心闭环后，用户拍板按「A + 1 + ①」升级 `fun.travel` 至 v2.0.0：新增手绘小屋大厅（肥鱼自主逛/玩玩具/吃东西/睡觉/点她互动 + 7 透视点位家具装扮 + 墙面挂明信片）、窗台三叶草/金四叶草收割、杂货铺与 5 券 8 保底福引摇奖机、桌边留粮自动出行、10 位透明底 Q 版团子 AI 娘上门做客投喂回礼与 12 项趣味称号。

**改动**

- **28 张小屋手绘与透明抠图素材（`examples/petcore-mods/fun.travel/resources/images/room/`，总计 599.8 KB）**：
  - `room_day.webp` / `room_night.webp`（`960×600`，同一几何精准对齐的日间晨光与夜间暖灯手绘小屋）；
  - 16 件透明 RGBA WebP 家具与玩具（发条小汽车、马卡龙魔方、杂耍三彩球、五子棋盘、暖心便当、海盐冰淇淋、大闸蟹拼盘、黄金 Token 脆饼碗、鲸鱼笔记本书桌、文房宣纸砚台、云朵软垫窝、暖烘烘橘子被炉、向阳蓝铃花盆栽、蓝鲸玻璃风铃、复古黑胶留声机、星辰珍品展示柜；经外边界+内封闭绿幕/品红幕 BFS 抠图与去溢色，16/16 PASS）；
  - 10 位透明 RGBA WebP 坐垫团子 AI 娘访客（沿用 `L214`/`L215` 校对过的 ZipZipPipe / 这个刀子真甜 / 终末地企鹅 / 四脚 Doro 设定，10/10 PASS）；连同原有 30 张明信片插画共 58 张 WebP（2.67 MiB）。
- **零 Core 侵入后端与小屋纯逻辑**：
  - `mod.json` 升至 `2.0.0`，`resources/data/travel_catalog.json` 升至 `schema: 2`（保留 30 目的地/90 离线明信片/51 回访台词不变，扩充至 16 种行囊道具含 4 种定向车票与金四叶草、18 件 7 槽位家具、10 份访客喜好配置、12 项称号）；
  - 新增 `host/home_engine.py`（零 Qt/零网络：实图校准的 7 槽位与 20 株花槽点位、三叶草惰性生长与金四叶草变异、杂货铺与消耗品库存、5 券/8 抽保底福引摇奖机、桌边留粮、AI 娘访客特产投喂回礼、12 项称号评估及纯逻辑 `RoomPetAgent` 自主行为状态机）；
  - 扩展 `host/catalog.py`、`host/engine.py`（定向车票锁类、金四叶草/蛋包饭未解锁加成、称号微加成、归来三叶草/抽奖券奖励）、`host/store.py`（无缝兼容并一次性迁移 v1.1 `state.json` 至 v2.0，防止首趟重复计数）与 `host/runtime.py`（`ResourcesPort.bundle_path` 解析 `shenshen` 帧序列、桌边留粮巡检自动出发、小屋全部原子动作）。
- **小屋帧动画画布与五页手账 UI**：
  - 新增 `host/frameseq_player.py`（路径级懒索引 31 套 `shenshen` 帧序列 + 96 帧 LRU 缩放缓存 + 透明紧裁贴地 + 缺失优雅回退）与 `host/room_canvas.py`（15fps 仅在小屋页可见时运转、日夜切换、原木/鎏金墙面明信片相框、7 点位家具与餐桌留粮徽标、20 株点击/拖扫收割三叶草与飘字粒子、透明访客呼吸动画与 `💬`/`💕` 轻提示、深度排序动画小肥鱼与防遮挡明暗气泡）；
  - `host/panel.py` 升级为 5 页响应式手账（`小屋` / `出发` / `杂货` / `明信片` / `图鉴`），内置布置抽屉、访客招待卡、墙面挂画选择、桌边留粮卡、复古摇奖机、称号簿与特产柜；修复 Qt6 动态 `QScrollArea` 纵向挤压（`_apply_scroll_heights`）与 440px 标题省略；同步更新 `host/settings_page.py` 摘要与搜索关键词。

**验证**

- 只读视觉审查：28/28 小屋与访客素材 PASS + 3 轮原生 Windows 实机截图（浅/深/440px/5 页全态）**10/10 PASS**；
- `ruff check` 0 错、`pytest` 6 组门禁（`test_petcore_architecture.py` / `installer` / `example_mods` / `travel_mod` 14 项 / `docs` / `pr_report_discipline`）全绿、3× 并发压测 3/3 PASS；
- `scripts/build_petcore_extensions.py --packs fun.travel --strict` 严格白名单构建通过（72 文件、2.79 MiB、`blocked=0 unknown=0`）；
- 原生 Windows 实测（`platformName="windows"`、`C_DRIVE_MOD_EXISTS=False`）：`shenshen_clips_indexed=31`、`cold_catalog_ms=1.35 ms`、`room_paint_ms=3.67 ms`、`sync_clover_us=4.54 µs`、`agent_step_us=0.54 µs`、`spin_lottery_us=1.75 µs`、`visible_content_hbar_max=0`。

**未验证/风险**

- 零修改 `petcore/` 核心代码，未向本机 C 盘 `%APPDATA%\dsh-pet-core\mods` 安装；
- 未连接真实外部付费 LLM API Key、未运行 Inno Setup 覆盖安装、未在 macOS/Linux 真机实测原生渲染。

---

## L217 · 2026-12-15 · 旅行青蛙 `fun.travel` v2.1.0 食物透明素材接入 + `MerZlin/Animations` 改名迁移为 `MerZlin/dsh-pet-mod`

**改动**

- **22 张透明手绘食物素材接入 `fun.travel` v2.1.0**（`examples/petcore-mods/fun.travel/resources/images/foods/*.webp`，22 张共 `132.3 KB`，均紧裁透明边且四角 alpha=0、`<=200px`）：
  - `mod.json` 升至 `2.1.0`；`host/catalog.py` 为 `BagItem` 增加 `image_rel` 与 `bag_item_image_path`；
  - `travel_catalog.json` 升级 3 件已有 `table_food` 贴图（`food_icecream`/`food_crab`/`food_token_bowl`）并新增 19 件餐桌美食家具（总计 37 件家具，补齐 `中秋赏月吃月饼`/`偷吃零食被抓住` 等动画绑定），同时为行囊新增 10 款中国风/三餐消耗品便当（总计 18 零食 8 护身符，带真实食物缩略图）；
  - `host/room_canvas.py` 升级 `_paint_table_bento_badge` 在木桌左侧直接绘制所选便当实物贴图 +「已留粮」标签；`host/panel.py` 为出发/杂货卡片显示食物图标并收敛 440px 窄窗列宽（`hbar == 0`）；
  - `host/runtime.py`、`host/panel.py` 与 `host/frameseq_player.py` 增加零 `petcore` 导入兜底与轻量帧包步进自适应，供独立桌面 `.exe` 直接复用同一份核心源码。
- **仓库改名与主仓链接同步**：
  - 通过 `gh repo rename` 将 `MerZlin/Animations` 改名为 `MerZlin/dsh-pet-mod`（保留原有 `packs/`、`packs-index.json`、`dlc-index.json` 与 `packs-v1` Release），同步更新 `petcore/ui/external_links.py`、`petcore/community/data/credits.json`、`petcore/community/model.py`、`scripts/make_animation_pack.py`、`scripts/publish_animation_pack.ps1`、`packaging/animations-repo/README.md`、`THIRD_PARTY_NOTICES.md` 与 `tests/test_petcore_settings_assets_links.py`；
  - 在 `MerZlin/dsh-pet-mod` 落地两大独立项目目录：`feiyu-sanguosha-noname/`（肥鱼三国杀无名杀干净源码）与 `travel-feiyu/`（`fun.travel` v2.1.0 Mod + Windows 独立 PySide6 `.exe` + Web/Capacitor Android `.apk` 工程与 GitHub Actions 构建流）。

**验证**

- `ruff check` 与 `pytest`（`settings_assets_links` / `architecture` / `installer` / `example_mods` / `travel_mod` / `docs` / `pr_report_discipline`）全绿；
- 原生 Windows 截图（含月饼餐桌、蓝鲸碗汤圆留粮实物、杂货便当图标、440px 窄窗 `MAX_HBAR_440=0`）验收通过；
- 独立 `TravelFeiyu.exe` 真机 `--smoke-check` 与移动端 `npm test` + `npm run build` + GitHub Actions Android APK 构建结果详见 `MerZlin/dsh-pet-mod` Release `travel-feiyu-v2.1.0`。

---

## L218 · 2026-12-17 · Windows Qt 启动兜底 / `edge-tts` 风控节流熔断 / 自定义 DLC 热加载修复、轻量本地识别与按类一条龙 / `dsh-pet-mod` 正式发布与未签名分发构建

**关联**：[`PR-REPORT-PETCORE-QT-TTS-DLC-2026-12-17.md`](PR-REPORT-PETCORE-QT-TTS-DLC-2026-12-17.md)

**改动（`git diff --numstat` 口径）**

- **Windows Qt 平台插件启动兜底**（`petcore/platform/desktop.py` +133/−8、`petcore/cli.py` +21/−1、`tests/test_petcore_desktop_shell.py` +105）：
  - `prepare_environment()` 补齐 `win32` 分支：锁定私有 `PySide6/plugins` 为 `QT_PLUGIN_PATH`、清除冲突的外部 `QT_QPA_PLATFORM_PLUGIN_PATH` 与非 Windows `QT_QPA_PLATFORM`（保留 `windows:*`/`direct2d`/`minimal`/`offscreen`）；
  - `startup_problem()` 修复 Windows 默认 QPA 误用 `xcb` 的缺陷，新增 `qwindows.dll` 存在性与 `QPluginLoader.load()/unload()` 预检（优先复用 `QT_PLUGIN_PATH`），失败时给出带路径、原始错误与 4 条排查建议的中文诊断；
  - 新增 `show_startup_error()` 并在 `petcore/cli.py` 接入，防止 `--windowed` 冻结包 `stderr=devnull` 下静默退出。
- **`edge-tts` 风控节流、熔断与离线 SAPI 回退**（`petcore/net/tts.py` +22/−1、`petcore/speech/service.py` +193/−16、`petcore/builtin/features/fun.click-talk/host/factory.py` +3、`petcore/ui/settings/page_voice.py` +3/−2、`tests/test_petcore_speech.py` +192）：
  - `_map_error()` 将 `status in (403, 429)` 与 `NoAudioReceived` 精准归类为 `rate_limit`，新增 `is_loopback_endpoint()` 保持 `urllib.parse` 留在 `petcore/net/`；
  - `SpeechService` 新增锁内预约槽位的 `edge` 最小间隔节流（`EDGE_MIN_INTERVAL_S = 1.5s`，缓存零等待）、指数退避冷却熔断（`30/60/180/300s`，带冷却代数 `epoch` 防旧成功覆盖新冷却）、以及冷却/限流期间自动临时回退本机离线后端（仅限 `sapi` 或回环 `localhost` 的 `local`，绝不自动切付费云端或远端 HTTP；冷却期仍优先命中 `edge` 本地缓存，冷却结束自动恢复）；
  - `fun.click-talk` 连续点击前先 `cancel_owner(CLICK_TALK_OWNER)` 防队列堆积打爆微软接口。
- **自定义 DLC 目录热加载修复 + Setup/本地轻量识别 + 按类别一条龙启用**（`petcore/ui/app.py` +52/−5、`petcore/dlc/state.py` +161、`petcore/ui/settings/page_extensions.py` +51、`petcore/ui/settings/page_mods.py` +36、`petcore/ui/settings/dialog.py` +28、`petcore/ui/settings/dlc_install_dialog.py` +14/−1、`petcore/ui/settings/page_dlc.py` +367/−44、`tests/test_petcore_dlc_installers.py` +126、`tests/test_petcore_dlc_ui.py` +348）：
  - **修复核心缺陷**：`CoreHost.feature_load_steps().load_user_mods()` 补齐 `dlc_state.registered_feature_mod_paths(self.root)` 放行（与 `mods/loader.py` 同口径），解决安装到自定义 `dlc_install_dir`（如 `E:\dshpet\fun.travel`）的功能扩展被静默跳过、未注册菜单与设置页的问题；
  - `ExtensionsPage` 新增 `sync_contributions()` / `has_owner()` / `select_owner()`，`CoreHost.reload_mods()` 热重载后实时刷新「扩展管理」列表与左侧「加装扩展」子页导航，`SettingsDialog.navigate_to_mod()` 仅在缺失目标页且无未保存草稿时重建子页，不丢弃用户草稿；
  - `dlc/state.py` 新增 `_read_mod_identity()` / `discover_local_installed()` / `effective_installed_map()`，仅轻量校验 `mod.json` 头字段与路径逃逸（避免调用全量 `load_manifest` 对角色包数千帧执行全树递归扫描，实测从 `7,816.25 ms` 降至 `7.07 ms`，提速 `1106×`），自动识别 `{app}/mods`（Setup 随包 `.trusted`）、`<root>/mods` 与自定义 DLC 目录；
  - `DlcInstallLocationDialog` 与 `DlcPage` 补齐 6 类 DLC 按类别一条龙启用（`feature_mod` 校验安装通过后才落盘开启 `allow_feature_mods` 并热加载、直达「前往扩展设置」与入口提示；`local_llm_model` 设默认同步 `_initial_active_model` 并在有运行时按真实启动状态启动；`local_llm_runtime` 清旧手动覆盖并接管；`standalone_dlc` 声明 `launch_exe` 时自动启动）。
- **`MerZlin/dsh-pet-mod` 仓库与 Release 正式化更新**（提交 `23e25ad`）：
  - 打包校验全部 12 个官方功能扩展并发布至 Release `official-mods-v1`；
  - 重建干净的 `dlc-index.json`（16 项正式内容：13 个官方扩展 + 旅行肥鱼独立桌面版 + `llama-cpp-win-cpu` + `gemma-4-e4b-iq3`，`build_dlc_index validate` 0 诊断）与空 `packs-index.json`；
  - 从 `packs-v1` Release 删除 4 个问题/测试包（`shenshen-1.zip`、`shenshen-test-1.0.0.zip`、`demo-dlc-1.0.0.zip`、`fun.divination-1.0.0.zip`），保留 `packs-v1` 仅托管最新清单以兼容既有客户端，并清理仓库 `packs/` 旧分片与更新 `README.md`。
- **未签名 Windows 分发版重建**（`dist-unsigned-2026-12-17/`，gitignored）：
  - `dsh-pet-core.exe`（16,759,304 B，`NotSigned`，SHA-256 `EC08046B…4CC170`）、`dsh-pet-core-setup.exe`（357,035,292 B，`NotSigned`，SHA-256 `4F4E85E6…DBA04F5`，含 13 个可选官方扩展）、`dsh-pet-core-portable.zip`（419,969,767 B，10,402 文件，`testzip()==None`，SHA-256 `2BE52441…29180`）。

**验证与审查**

- GPT（`gpt-6.3-astra` 命令行只读审查）复核全部改动文件，定位并修复 1 条 CRITICAL、8 条 MAJOR 与 4 条 MINOR；
- `ruff check` 0 错误；全量 `tests/test_petcore_*.py` + `test_pr_report_discipline.py` 共 **3975 passed, 4 skipped**（仅 1 例既有本机代理环境测试 `test_petcore_net.py::test_http_error_is_raised_without_direct_retry`，0 回归）；优化后聚焦与架构/文档/设置守卫 **513 passed**（22.14 s），3× 并发压测 **53 passed × 3**（0 抖动）；
- 实机验证：洁净根冻结版 `dsh-pet-core.exe --check --strict` 退出 0（0 诊断、模块全 True）、PresentMon/RapidOCR 门禁通过、故意注入污染 `QT_QPA_PLATFORM_PLUGIN_PATH=C:\nonexistent-qt-plugins` 与 `QT_QPA_PLATFORM=xcb` 下冻结 GUI 331 ms 自愈正常启动存活 5.01 s 且 0 `_MEI*`、冻结 `mcp --describe` 通过（`tools=13`）；真实只读加载 `E:\dshpet\fun.travel` 与实网 HTTPS 拉取 `dlc-index.json`（16 项 0 诊断）全通过。

**未验证边界**

- 本机 SAC 关闭（`0`），未签名产物在开启 SAC 的外部机器会被系统拦截（预期边界）；未实际交互运行 `dsh-pet-core-setup.exe` 以免覆盖本机既有安装；未在真实触发微软 403/429 风控的网络现场抓取真实 SAPI 回退录音（已通过单元测试与离线探针覆盖完整链路）；未在 macOS/Linux 真机复测。

---

## L219 · 2026-12-17 · AI 对话输入区模型切换按钮（一级模型列表 + 二级 API 服务商）与未签名 Setup 重建

**关联**：[`PR-REPORT-PETCORE-CHAT-MODEL-SWITCH-2026-12-17.md`](PR-REPORT-PETCORE-CHAT-MODEL-SWITCH-2026-12-17.md)

**改动（`git diff --numstat` 口径）**

- **输入区模型切换按钮**（`petcore/ui/chat/widgets.py` +150/−1、`petcore/ui/chat/styles.py` +8/−0、`petcore/ui/chat/window.py` +27/−0）：
  - 在 `ChatComposer` 工具栏发送键左侧新增 `composer-model-button`（胶囊按钮，显示当前有效模型短名 + ▾，长名按宽度省略）；桌面版与手机版共用该输入区；
  - 两级菜单：一级列当前 API 服务的模型（跟随服务默认、本地候选、`/v1/models` 拉取结果、加载/失败提示、自定义模型、刷新模型列表、打开 API 设置），二级子菜单「切换 API 服务商」列 `ApiStore.services()` 已登记服务并勾选当前 `ai_service`；
  - `ChatComposer` 新增 `model_selected`/`service_selected`/`model_menu_opened`/`model_refresh_requested`/`model_settings_requested` 信号与 `set_model_state`、`build_model_menu`、`show_notice`；`ChatWindow` 转发信号并同步标题栏 `provider_label`；浅色与深色 QSS 均新增按钮样式。
- **模型/服务商数据与后台拉取**（新增 `petcore/ui/chat/model_switch.py` 201 行）：
  - `resolve_chat_service` 优先 `ai_service` 且存在，否则 `ApiStore.services()` 第一个；`list_chat_services` 列出全部服务商；`build_menu_state` 合并默认模型/覆盖值/缓存模型；
  - `ModelListWorker(QRunnable)` 经共享 `QThreadPool` 调用现有 `list_models(..., timeout=3.0)`，`ModelListSignals.finished` 回传 `(key, ok, models|reason)`；密钥只在主线程取出并作为参数传给 worker，不写日志/界面；失败原因映射中文文案；模型列表只存控制器内存、不落盘。
- **控制器接线与配置落盘**（`petcore/ui/chat/controller.py` +169/−1）：
  - 选择模型写 `ai_model`（空串=跟随服务默认）；选择服务商写 `ai_service` 并清空 `ai_model`；均经 `Config.set + save()` 原子落盘（值未变化不写盘），失败回滚内存值并在输入区提示；
  - 落盘后遍历全部已打开对话窗同步按钮与 `provider_label`；打开菜单/刷新时按 `(service_id, base_url, models_path)` 缓存与在飞去重，已缓存/已失败不重复请求（点刷新可强制重拉）；无服务时菜单只给打开设置入口；切服务后立即异步拉取新服务模型。
- **测试与约定**（新增 `tests/test_petcore_chat_model_switch.py` 369 行；`petcore/AGENTS.md` 新增输入区模型切换约定）：
  - 覆盖按钮位置/文本/tooltip/明暗样式、异步拉取与缓存去重/刷新、选模型落盘与多宠窗口同步、二级服务商切换、失败保留本地候选与不循环重试、自定义模型、无服务配置入口、保存失败回滚提示、手机版按钮可见与宽度上限。
- **未签名 Windows Setup 重建**（`dist-unsigned-2026-12-17b/`，gitignored）：
  - `dsh-pet-core.exe`（16,773,374 B，`NotSigned`，SHA-256 `C56F54A5…67149`）、`dsh-pet-core-setup.exe`（357,085,691 B，`NotSigned`，SHA-256 `30B201D4…91716`，Inno Setup 6.7.3）；构建脚本内置 `--check --strict` 与洁净根复核均 exit 0、`diagnostics=[]`、`strict.problems=[]`、`frozen=True`。

**验证**

- 先写回归测试确认失败（导入缺失/断言红），实现后 `tests/test_petcore_chat_model_switch.py` **8 passed**；
- `ruff check` 0 错误；聚焦聊天/架构/文档/设置守卫 **550 passed**；全量 `tests/test_petcore_*.py` + `test_pr_report_discipline.py` **3986 passed, 4 skipped**（326.11 s）；
- 真实本机 HTTP `/v1/models` 服务 + 真实 `ApiStore`/`list_models`/Qt 窗口联调：一级菜单出现 `local-alpha`/`local-beta`，选择后 `config.json` 落盘 `ai_model=local-beta`，按钮与 `provider_label` 同步，`model<send` 顺序成立；
- 真实源码进程 `python -m petcore --root <tmp>` 存活 6 s，`petcore.log` 启动链路正常、无 Qt 平台插件报错；冻结版洁净根 `--check --strict` exit 0；未签名安装包未实际交互安装。

**未验证/边界**

- 模型列表拉取完成时若菜单正打开，需重新打开菜单查看新列表；`/v1/models` 超时 3s、上限 200 项，与现有 `list_models` 口径一致；
- 未在真实外部付费 API 现场验证切模型后的回复内容；未在本机交互式安装 `dsh-pet-core-setup.exe`；未在 macOS/Linux 复测。

---

## L220 · 2026-12-17 · DLC 列表淡雅状态徽标与未签名 Setup 重建

**改动（`git diff --numstat` 口径）**

- `petcore/ui/settings/page_dlc.py` +112/−7：新增 `_DlcStatusDelegate`，在「资源与 DLC」列表行左侧绘制独立圆角状态徽标，右侧绘制资源名、类型、版本与体积；宽不足用 `elidedText` 省略；`_refresh_list()` 保留完整可访问 `item.text()` 并写入状态/徽标/说明角色；可更新行的版本变化 `v旧→v新` 移到右侧说明。
- `petcore/ui/settings/style.py` +20/−0：在 `LIGHT` / `DARK` token 中新增低饱和淡雅徽标配色（已安装浅绿、未安装浅红、可更新浅蓝，新上架浅琥珀，其余中性灰），分别保证明暗主题可读对比。
- `tests/test_petcore_dlc_ui.py` +83/−1：覆盖已安装/未安装/可更新行的角色数据、徽标与版本变化文本、占位行回退绘制，以及明暗主题三套徽标 token 区分。

**验证**

- `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_petcore_dlc_ui.py tests/test_petcore_settings.py`：**64 passed**；`ruff check` 通过。
- 使用真实字体渲染检查明暗主题列表：徽标为独立淡雅圆角块，选中高亮、文字省略正常。
- 未签名 Windows 分发重构（`dist-unsigned-2026-12-17c/`，gitignored）：PyInstaller 输出 `dsh-pet-core.exe`（16,776,596 B，`NotSigned`，SHA-256 `772C4A64…091B25`）；因本机个人 `%APPDATA%` 存在重复 `character.shenshen` 导致脚本内默认 smoke 的 `check.json` 报 1 条 strict 问题（未触碰用户数据），改用隔离根 `tmp/clean-check-c-root` 运行 `--check --strict`：**exit 0**，`diagnostics=[]`、`strict.problems=[]`、`menu_template=json`、`characters=1`（`check-clean.json`）；随后以 Inno Setup 6.7.3 编译得到 `dist-unsigned-2026-12-17c/dsh-pet-core-setup.exe`（357,111,311 B，`NotSigned`，SHA-256 `49E8A5F7…5DDB67`）。

**未验证/边界**

- 未在本机交互式安装 `dsh-pet-core-setup.exe`（避免覆盖既有安装）；未签名安装包在开启 Smart App Control 的外部机器会被拦截（预期边界）；未在 macOS/Linux 复测。

## L221 · 2026-12-18 · 肥鱼 Bongo Cat 1.6.0、DLC 跨盘部署与安装热加载

在 `bfdd098f` 的工作区保留 L220 徽标、文档及其它未提交内容。`petcore/dlc/installers.py` +36/−90 在目标盘安全解包并原子替换。`petcore/ui/app.py` +108/−26 将目录与角色校验放入后台，按代回到 GUI 线程，首次安装可直接注册新扩展，重载时仅遍历一次模块表。`petcore/ui/settings/page_dlc.py` +70/−4、`page_mods.py` +25/−0 在安装后异步刷新，保留阻塞入口。`tests/test_petcore_dlc_installers.py` +27/−0 和 `tests/test_petcore_dlc_ui.py` +66/−0 覆盖跨卷、坏包、Qt 响应与安装后切换。文档登记和跨仓文件见[交付报告](PR-REPORT-PETCORE-FEIYU-DLC-2026-12-18.md)。

Windows 11 上 `pytest -q tests/test_petcore_*.py`（PowerShell 枚举文件）3568 passed、4 skipped。官方 llama.cpp b12397 从 C 盘数据根装至 E 盘 3/3 成功。真实窗口安装肥鱼最大事件间隙由 1586–1610 ms 降至 196–284 ms。Mod 仓 `068ec28` 和 packs-v1 清单已发布并回下载入。`scripts/build_petcore.ps1 -Installer -OutputRoot dist-unsigned-2026-12-18-feiyu` 未签名，隔离根 strict 通过。全仓测试进程异常退出，旧分发及文案检查另有失败，未覆盖其他系统或用户安装。

## L222 · 2026-12-19 · 工作与抛掷分段循环试行版

`petcore/engine/action_loop.py` +45/−0 记录 5 组切点。`petcore/ui/pet_window.py` +70/−7 接状态与帧回调，`effects.py` +71/−4 和 `motion.py` +5/−1 将眩晕持续到停稳再缓动回正，`petcore/media/sheet_clip.py` +22/−4 对齐网格并兼容 360 帧大图。`tests/test_petcore_work_animations.py` +139/−0 与 `tests/test_petcore_media_webp.py` +20/−0 锁定播放、回正和切帧。文档与性能数字见[交付报告](PR-REPORT-PETCORE-ACTION-LOOP-2026-12-19.md)。

Windows 上 `python -m pytest -q` 相关七个文件 3×123 passed，`ruff check pet/ tests/ petcore/` 通过。原速工作 16.3 s 回绕两次、物理抛掷 6.2 s 停稳后落地。`scripts/build_petcore.ps1 -Clean -Installer` 隔离数据根 strict 通过。大图首次冷读 0.659 s，后续关注同步加载和全局图片预算。全仓结果与未验证边界见报告，未覆盖现有安装。

## L223 · 2026-12-19 · 设置状态、三级菜单和互动开关

`petcore/engine/action_loop.py` +26/−0 扩展动作切点，`petcore/ui/pet_window.py` +96/−11 按宠保留状态与点击进度，`settings/page_interaction.py` +49/−7 集中两个开关并修复取消后再改，`config.py` +2/−0 补充布尔配置。菜单、搜索与测试的逐文件统计见[本轮报告](PR-REPORT-PETCORE-PET-STATES-2026-12-19.md)。

Windows 上 `python -m pytest -q` 互动相关 96 passed，分批全仓 12212 passed、24 skipped、6 项旧失败。12 页搜索逐项复核，11 个状态实机回绕及收尾通过。`build_petcore.ps1 -Clean -Installer` 严格自检与开发签名通过。未覆盖现有安装，其他桌面系统待复验。

## L224 · 2026-12-20 · 旅行肥鱼三端升级和 Bongo Cat 发行

`fun.travel/host/panel.py` +279/−245 重做背包和货架，`room_canvas.py` +5/−1 修复镜像，`packaging/petcore.iss` +33/−4 与 `scripts/build_petcore.ps1` +17/−0 验证并提供 Bongo 可选任务。其余清单、美术和跨仓变更见[交付报告](PR-REPORT-TRAVEL-BONGO-2026-12-20.md)。

`python -m pytest -q` 旅行与打包专项 3×26 passed，分批全仓 12216 passed、24 skipped、6 项旧失败。Windows 和移动 Web 通过实机界面检查，安卓实机缺失。Mod 仓的两个发行版和 DLC 索引已验证，固定安卓签名与旧调试签名不保证兼容。

## L225 · 2026-12-20 · 按状态自言自语和轻量角色包实测

`fun.self-talk/host/factory.py` +122/−4、`state_lines.json` 新增 288 行，按状态隔离每日句和彩蛋，支持自定义和使用主池。`config.py` +19、`settings_schema.py` +2、`ui/pet_window.py` +11、`ui/external_links.py` +1，接入按宠配置、AI 工作和备用源。测试及 Mod 仓增量见[交付报告](PR-REPORT-PETCORE-STATE-POOLS-2026-12-20.md)。

`python -m pytest -q` 相关 59 passed，分组全仓 12221 passed、24 skipped、6 项历史失败。远端三包下载、即时切换和 11 状态气泡通过。一次离屏复测异常，显式销毁控件后 Windows 三进程均正常结束。开发签名和严格检查通过，尚未验证其他平台和网络环境。

## L226 · 2026-12-20 · Windows Setup 同步已有 Mod

`packaging/petcore.iss` +102/−69，`scripts/build_petcore.ps1` +12，`petcore/cli.py` +4，`mods/install.py` +31，新增 `mods/setup_sync.py` 112 行。首次安装依然勾选，14 项已有低版本在原位置升级，保留配置且不新增用户包授信。测试和文档增量见[交付报告](PR-REPORT-PETCORE-SETUP-MODS-2026-12-20.md)。

`python -m pytest -q` 专项 80 passed，分组全仓 12229 passed、24 skipped、6 项旧失败。六轮隔离安装和本机三处旧包升级均通过。严格检查与开发签名有效，未覆盖本机主程序。仍需验证长时间锁定文件时的重试体验。

## L227 · 2026-12-21 · 新对话记忆召回

- `petcore/interop/memory.py` +156/−124。完整和快速对话都先收件后检索。过滤本轮回声、降低历史问句权重，优先选可见自述，明确用户称呼，按排名分配字数，避免短姓名被压缩淘汰、助手首次回复被置顶。
- `tests/test_petcore_ai_memory.py` +60、`tests/test_petcore_interop_memory.py` +118。新会话按钮至请求、旧卡、改称、原文查找、通道、预算和容量回归。索引各 +1，本日志 +7，新增[报告](PR-REPORT-PETCORE-MEMORY-RECALL-2026-12-21.md)列出全部统计。
- `python -m pytest -q` 记忆、扩展、快速对话等八文件 157 passed，`python -m ruff check pet tests scripts petcore examples/petcore-mods/ai.chat` 通过。Windows 原生 Qt + 本地 Gemma 三次新会话均答对。
- 不改卡格式，不读归档。已被归档的内容无法重新召回，其他模型表现未经验证。L220–L226 为本机另批工作预留。

## L228 · 2026-12-21 · 设置中导入旧配置

- 新增 `petcore/settings_import.py` +138。识别现有偏好、旧名和报时百分比，忽略失效值、身份、状态、程序授权与凭据。预览不写，确认后按作用域在目录锁内合并、备份和保存。
- `petcore/ui/settings/` 下 `pages_core.py` +12、`dialog.py` +99/−16、`style.py` +13。常规页可搜索，异步选文件，确认默认取消，支持展开项目。导入和重置共享刷新和关闭逻辑。
- 新增 `tests/test_petcore_settings_import.py` +268。`python -m pytest -q tests/test_petcore_settings_import.py` 16 passed。Windows Qt 验证浅深色、取消不写入、确认落盘和备份。Ruff 通过，全仓 12182 passed、24 skipped、仅 7 项确认的基线失败，满载三轮各 121 passed。索引各 +1，本日志 +7，新增[报告](PR-REPORT-PETCORE-SETTINGS-IMPORT-2026-12-21.md) +61。
- 旧版主宠分档会随 `config.json` 一起预览，其他宠需单独选择。未做跨系统实机验证，重启级设置仍需重启。

## L229 · 2026-12-21 · Windows 混合动画打包

- 新增 `packaging/petcore-webp.txt` +38 和 `scripts/prepare_petcore_assets.py` +80，按 12 月 20 日包的片名准备帧序列。完整缓存复制，缺失或过期时在构建目录按原档位转换，保留全部 WebM 原片。
- `scripts/build_petcore.ps1` +11/−2 使用暂存素材，成品自检要求自动模式识别出 38 段 WebP 和 68 段 WebM。`petcore/paths.py` +1、`content/legacy.py` +9/−1、`media/provision.py` +3 让随包选片在覆盖安装和空闲后保持一致。`tests/test_petcore_candidate_packaging.py` +43、`test_petcore_legacy.py` +26、`test_petcore_provision_idle.py` +9。两索引各 +1，打包文档 +8，本日志 +7，新增[报告](PR-REPORT-PETCORE-MIXED-BUILD-2026-12-21.md) +61。
- `python -m pytest -q tests/test_petcore_candidate_packaging.py` 12 passed。Windows 11 暂存目录 9,196 个文件与旧包帧目录逐个同名同摘要，`python -m petcore --check --strict --frameseq auto` 通过。
- 复用原编码档和播放逻辑。未比较各播放后端的常驻内存，未覆盖用户当前安装。更换动画库时需同步清单和数量校验。

## L230 · 2026-12-22 · 致谢 3D 纪念品陈列柜

- `page_thanks.py` +27/−5 和 `style.py` +2/−1 接入分页。新增 `souvenirs/` 七个模块共 +1024，四件展品清单 +23、七份图像。复用随包社区资源，原名单仍默认打开，切换物品复用 GPU 缓冲。
- `tests/test_petcore_souvenirs.py` +188。实机 Windows 的 GL 3.3 画布连续旋转 120 帧间隔均值 16.686 ms，空闲约 3 秒无绘制。`scripts/build_petcore.ps1` 隔离候选包严格检查通过。
- 两索引各 +1，本日志 +6。联合复跑 656 通过，基线 6 项失败另记。逐文件增删、`pytest`、Ruff、原生截图与内存结果见[报告](PR-REPORT-PETCORE-SOUVENIRS-2026-12-22.md)。原始拼版分辨率有限，后续可替换高清图和遮罩，未验证原生 macOS/Linux。

## L231 · 2026-12-22 · 高清纪念品与按需独立检视

- 高清原画和重绘背景替换初版拼图，拍立得和小卡背面加花体签名及「张墨林赠」，徽章加入闪钻与镭射。自动旋转和镭射仅检视时生效。
- `petcore/cli.py` +4，新增 `session.py` +136 隔离图形进程。致谢显示合并同账号行，补充形象和声音来源。逐文件增删与命令见[报告第七节](PR-REPORT-PETCORE-SOUVENIRS-2026-12-22.md)。
- 10 次开关后无子进程，主进程未加载 GL 画布。相关 pytest 699 通过，Windows 纪念品 10 通过。全量 6 项基线失败。未做 macOS/Linux 实机验证，关闭后仍有少量 Qt 工作集。

## L232 跨平台扩展、桌宠复位与候选验收（2026-12-23）

- 托盘和设置都提供「桌宠复位」，子宠设置也只复位主宠。取消运动和探头，用身体中心对齐主屏可用区域，恢复可见并在配置锁内仅合并位置。实测双宠三入口均位于 `(673, 416)`，子宠位置保留。
- Linux 和 macOS 构建随附 14 项扩展，新增 Qt 版肥鱼和平台音乐、网页及全屏后端。保护只读包与用户更新。修正 Cocoa 检视黑屏、聊天退出、静音播放、短开机刷新和窄窗口布局。逐文件增删见[本批报告](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md)。
- `python -m pytest -q tests/test_petcore_posix_dlc.py tests/test_petcore_extensions_nav.py tests/test_petcore_posix_packaging.py tests/test_petcore_recenter.py` 49 通过。Ubuntu 原生穿透与复位组合连续三轮各 4 通过、2 跳过。两机业务组合各 242 通过。原生布局保留最宽文字保护，Ubuntu 23 项通过。完整命令、性能和构建证据见报告。
- macOS 客机为 Intel，Apple Silicon 构建需独立验收。没有代用户访问付费模型或真实 QQ 联系人。平台限制及处理路径见[使用说明](PETCORE-POSIX.md)。

## L233 托管运行器的字体、架构和服务启动（2026-12-23）

- Ubuntu 验证环境补 CJK 字体，Mac 诊断文字按当前宽度设置最小高度。更新测试显式模拟 Windows x64。本地回环服务测试免反向解析，退出时保证清理。逐文件数据见[第二轮记录](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md)。
- 原 CI 失败 8 项。本地新增两项回归先红后绿。`python .scratch/posix-release/parallel.py` 按收集顺序分五组完整执行 12345 项，12321 通过、24 跳过。`hosted-pressure.py` 三轮 CPU 100%，每轮 57 项通过。原生窗口 100 次改宽中位 10.90 ms。
- 需核对托管运行器的原生交互和最终候选包，签名与正式发布另计。

## L234 按中文字体度量菜单行高（2026-12-23）

- `petcore/ui/menu_style.py` +9/−3，保留 18 px 图标与上下 3 px 留白，最低高度同时包含中文字体回退。`tests/test_petcore_menu.py` +8/−3 检查三档字号。证据见[第三轮记录](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md)。
- Ubuntu 原先 24 px 小于当前字体需要的 25 px。真实 Noto Sans CJK 复测 19 px 文字、25 px 菜单行。Linux 48 通过。Windows 收集 12345 项全部执行，三轮 100% 负载各 41 项通过。
- 后续检查托管运行器和两端构建结果。

## L235 Apple Silicon 部署目标审计和解压验证（2026-12-23）

- `scripts/build_petcore_posix.py` 区分部署目标和链接器版本。限定 Mac arm64 的 OpenCV，保留 14.4 下限。候选流程新增解压、启动、二次验签。逐文件证据见[第四轮记录](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md)。
- 链接器版本误判先红后绿，打包与工作流组合 82 通过。`audit-parallel.py` 12346 项，12322 通过、24 跳过。压力三轮各 25 通过。
- 首次 arm64 构建已验签，但审计阻止了归档。后续以提取应用的自检及签名记录为准。

## L236 macOS 14.4 兼容的 Qt 与原生网页（2026-12-23）

- 固定 arm64 的 Qt 6.9.3，保留 Intel 源码的 6.12.0。新增 Qt Quick WebView 适配和解压后离线页面验收。文件与证据见[第五轮记录](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md)。
- Qt 6.9.3 组合 121 通过。Windows 全量 12323 通过、24 跳过，压力三轮各 47 通过。本地适配器实测加载成功。
- Apple Silicon 需要通过实际构建、严格检查与 WebKit 页面加载验证。

## L237 Apple Silicon 网页探针（2026-12-23）

- `scripts/smoke_petcore_webkit.py` +79/−12 等待原生窗口显示，核对回环请求和页面状态。`.github/workflows/petcore-posix-candidate.yml` +4/−0 保留超时诊断文件与应用。实测见[第六轮](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md)。
- 本机完整应用从 file 加载失败，到本机 HTTP 200 并显示就绪和正常退出。五组全量共 12323 通过、24 跳过，压力三轮各 47 通过。
- 后续核对 Apple Silicon 归档实测结果。

## L238 Linux 和 Apple Silicon 交付验收（2026-12-23）

- 仅补文档，README、平台说明、报告及本日志和索引的逐文件增删见[最终验收](PR-REPORT-PETCORE-POSIX-RELEASE-2026-12-23.md#delivery)。两包具有同一构建输入摘要。
- Linux 下载件在 Ubuntu 24.04 验证升级、复位、音乐、OCR、网页及退出。Apple Silicon 下载件在 15.8.3 验证 490 个原生文件、解压后严格检查、WebKit 和启动前后严格签名。三端 CI 测试均无失败。
- 未使用 Apple Developer ID 或公证服务，未发布公开 Release。账号和硬件验证边界见报告。

## L239 音乐识别与播放控制并发修复（2026-12-23）

- 读取线程用独立关闭事件区分代际，采样按序号释放占用。菜单与设置页共用一条控制线程，忙时拒绝且超时不重发，避免恢复时重复切歌。逐文件增删和实测见[报告](PR-REPORT-PETCORE-MUSIC-THREADS-2026-12-23.md)。
- `python -m pytest -q --tb=short` 仅传入 `tests/test_petcore_music_*.py`，237 通过。满载三轮各 101 通过，音乐范围 Ruff 通过。Windows 原生 Qt 和 SMTC 探针确认忙碌提示和线程退出。
- 推送前补跑全量 pytest，网络和 WebM 分组隔离复跑后共 12,332 通过、24 跳过，逐项对照收集清单无遗漏。无可用媒体会话，未实测真实切歌和系统卡死，未跑其他平台。

## L240 进程、订阅与异步任务的生命周期（2026-12-23）

- Worker 使用有界写队列，错误由 Qt 主线程投递。定时器在执行一次性回调前移出索引，取消和创建在同一队列处理。
- 本地模型、QQ、DSH、余额、语音输入在提交结果时核对所属任务。截图按宠物最多保留一个执行中任务和一个最新请求，TTS 超时只清理对应任务。
- 文件清单、阻塞管道和 GUI 实测、测试范围与限制见[报告](PR-REPORT-PETCORE-THREAD-LIFECYCLE-2026-12-23.md)。
- `python -m pytest -q --tb=short` 定向 278 通过，CPU 满载三轮各 20 通过。全仓分组加模型文件复跑共 12,354 通过、24 跳过，逐项核对无遗漏。Windows 实测停读管道的 10 次退出最大 82.697 ms。
- 未用真实账号、模型、录音或音频，未实测其他平台。保留已提交 HTTP 无法撤回、同步 OCR 需等待返回的限制，接入真实服务时需复核。

## L241 延迟任务与文件归属（2026-12-23）

- 目录搬迁在校验后决定取消或进入提交，旧线程退出后才能再次启动。素材下载占用目标、分片和临时文件，防止旧工作清理新结果。
- 截图卸载按注册对象撤销任务，AI 抓图和动画携带请求令牌。DSH 串行处理发送、取消、审批与新建会话，模型页在 GUI 线程读取现值。
- 逐文件变化、入口约束与测量见[报告](PR-REPORT-PETCORE-ASYNC-OWNERSHIP-2026-12-23.md)。
- `python -m pytest -q --tb=short` 定向 330 通过，关联 215 通过，新增 15 项满载三轮全过。全仓分组 12,371 通过、24 跳过，逐项对照无遗漏。Ruff 和差异检查通过。
- Windows 原生 Qt 与回环服务验证了按钮、文件归属和发送顺序。未做其他平台原生验收或使用真实账号和屏幕内容。路径互斥限进程内，已发出的请求无法撤回。

## L242 搬迁后保留旧目录并最后提交指针（2026-12-23）

- 搬迁成功后应用在重启前仍向原目录写入，旧数据与缓存目录都保留为备份。启动只撤销旧版待删记录，设置页说明延迟重启的影响。
- 先在目标目录写备份记录，再原子替换引导指针。文件明细、失败复现、实机记录与恢复边界见[报告](PR-REPORT-PETCORE-ROOT-BACKUP-2026-12-23.md)。
- `python -m pytest -q --tb=short` 定向 75 通过、关联 104 通过，满载三轮各 42 通过。全仓分组共 12,379 通过、24 跳过，逐项对照无遗漏。Ruff 与差异检查通过。
- Windows 三次独立 GUI 启动均保留新增文件和等长修改。未测跨盘、断电、macOS 或 Linux。当前保留备份，尚未冻结写入或自动合并重启前的变化。

## L243 第三轮线程与扩展生命周期审计（2026-12-23）

- Qt 定时器取消同步撤销许可；扩展启动失败撤销已登记资源。记忆服务按角色保留单一 Store，阻止关闭或换源后的迟到应用。
- 旅行按槽与任务令牌核对回调，天气、文件解读、Agent、报时、AI 对话、致谢及音乐任务跨重载有界；音乐源工作线程在卸载后结束，播放控制不重发。
- 逐文件增删、性能数据、隔离复现和验证边界见[报告](PR-REPORT-PETCORE-THREAD-REVIEW-2026-12-23.md)。未进行 Windows、macOS、Linux 原生播放器验收或发布推送。
- 最终组合 1187 通过、2 跳过；新增 22 项满载三轮均通过，Ruff 与差异检查通过。全仓分组未完成，不得视为全量通过。

## L244 线程补丁复核与六项补修（2026-12-23）

- 接续 L243。记忆同步排队时绑定来源，关停后拦截新写入。超过 64 字符的角色 ID 使用完整 ID 的摘要命名目录，原截断目录不迁移、不删除。
- 扩展启动失败或卸载时收回默认定时器、子进程与本地监听。音乐页按代际派发控制，设备枚举和外层等待线程各限一条。
- 补丁上六项复现先失败再通过，增加同一运行时重启场景。逐文件统计、实测与验证范围见[报告后续复核](PR-REPORT-PETCORE-THREAD-REVIEW-2026-12-23.md)。
- Windows 全仓按收集清单分八组运行 `python -m pytest -q`，12,410 通过、24 跳过、0 失败。15 个文件满载复跑三轮各 394 通过，29 项新增用例在 Windows 原生 Qt 下通过。真实设备枚举已验，未发送真实播放命令，未测 macOS/Linux 原生桌面。

## L245 本地 Webhook 重启与 Qt 定时器回归（2026-12-24）

- Linux 和 macOS 在关闭已处理 POST 的监听器后允许重绑原地址。Windows 保持禁用地址复用。三端都拒绝第二个活动监听，修复后各 12 轮重启无失败。
- 新增真实 TCP 回归。Qt 测试按元调用投递检查定时器数量从 2 到 1 再到 0，不改变调度器。逐文件统计和命令见[实测报告](PR-REPORT-PETCORE-WEBHOOK-RESTART-2026-12-24.md)。
- Windows 全仓 `python -m pytest -q` 分八组运行，12,411 通过、24 跳过。五个相关文件满载三轮各 41 通过，隔离数据目录的冻结程序 `--check --strict` 通过。
- 本地 OneBot 回环未向真实联系人发消息。Windows 拒绝错误请求时偶发连接中断，基线可复现。macOS 未重跑 Qt 组合。

## L247 5.0 集成检查（2026-12-27）

- 基线 `d238b477`，接入 `main@34d810b1`。保留聊天窗自行释放的保护和普通窗口直接排队销毁的修复。未引入 4.5 分支。
- Python 3.11 的 DSH 安装器按 Windows 重解析标签识别目录联接。保留链接目标与普通目录。Windows 独立运行静默模式测试，Ubuntu 补齐音频库，macOS 校验 PySide6 元包，节假日降级测试使用表前日期。话题读写共用时钟，音乐标题对照指向主分支新路径。
- 文件增删、验证命令与风险见[集成报告](PR-REPORT-PETCORE-471-2026-12-27.md)。Windows 3.11 的三条定向失败已复现，修复后相关组合 197 项通过。全仓 13,065 通过，25 跳过，压力三轮各 168 通过。原生访问冲突的根因仍待定位。

## L248 Windows 内存回收测试隔离（2026-12-27）

- 首轮正式门禁中 Windows 3.13 在内存回收用例的全局事件处理处访问冲突，其他三组通过。保留真实线程和菜单，定向销毁本例对象并隔离测试进程。
- 同版本原分片本机未复现。新组合高负载三轮各 253 项通过。逐文件统计、命令与限制见[集成报告第二轮](PR-REPORT-PETCORE-471-2026-12-27.md#九第二轮改进)。

## L249 快捷聊天测试定向清理（2026-12-27）

- Windows 3.13 访问冲突转移到另一个进程内的气泡清理。新回归先证实旧清理会执行无关回调，改为只关闭当前气泡的服务、写盘线程和窗口。
- 3.11 和 3.13 各 74 项通过。文件统计、命令和未验证范围见[集成报告第三轮](PR-REPORT-PETCORE-471-2026-12-27.md#十第三轮改进)。

## L250 5.0 独立打包与媒体边界（2026-12-27）

- #471 将媒体解码、帧序列供给、DSH v2、专属音效收进 PetCore。两套程序使用独立输出目录和用户配置，旧版打包及 Windows 分片脚本恢复为主分支版本。
- `scripts/build_petcore.ps1 -Clean` 与 `scripts/build_onedir.ps1 -Variant webm-chat -SkipZip` 均成功。两份 Windows EXE 在隔离桌面同时显示，检查 PYZ 未发现对侧 Python 包。真实关机、外部 DSH 安装及 POSIX 目录包不在本机验收范围。
- 全仓复跑在旧版播放器的 `sender()` 调用复现 Windows 访问冲突。两套播放器的延迟退役回归先失败，改用编号后两版 Python 分别通过 185 项专项。两份鸭叫 WAV 也已移出共用目录，旧版恢复到两个 MP3 候选。
- 先构建旧版再构建 5.0，素材准备跳过根图标预览图与整套缓存。独立文件树不含旧程序或帧序列缓存时自检 106 段 WebM，相关测试 24 通过。最终时序复跑每轮 313 项，三轮通过。Windows 全仓 13,081 项通过、24 项跳过，Ruff 通过。
- 逐文件统计、性能、回归命令和冲突预演见[独立构建报告](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。4.5 仍独立推进，保留经实机复现的旧版兼容修复。

## L251 WebM 窗口首帧测试（2026-12-27）

- #471 在 Ubuntu 上出现 WebM 播放对象已创建、窗口仍无首帧的失败。测试改为在 Qt 事件循环中等待首帧或错误，并确认 WebM 选取与有效的 QImage、QPixmap，退出时清理窗口。
- Windows 真解码 12 次均拿到首帧，PySide6 6.11.3 运行窗口、媒体入口和 GIF 相关测试 10 项通过。未在本机复现 Ubuntu 的超时，未改应用或打包代码。
- 逐文件增删、命令、时序数据和本机全仓结果见[独立构建报告第九节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。远端结果以本提交的 PR Test Gate 为准。

## L252 同步 4.5 与两套构建输入（2026-12-27）

- #463 已进入主分支。#471 以 `28d4dc2f` 为基线，三个冲突文件均保留 4.5 的实现。移除旧基线的兼容改动，`pet/`、`integrations/`、`scripts/build_onedir.ps1` 和 `scripts/ci_shards.py` 与主分支一致。
- 4.5 生成源码清单时忽略 `dist-petcore/`。5.0 在 Windows 和 POSIX 只收集约定的公共素材，跳过助手技能和本机私有文件。帧序列测试不再依赖旧版的辅助文件。两套桥接和 Python 测试分进程执行。
- 旧版清单中混入的 469 个生成文件已归零。真实 4.5 目录包的 PYZ 含 636 个旧版模块、0 个 PetCore 模块。命令和范围见[构建指南](PETCORE-GUIDE.md#候选构建)与[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L253 WebM 冷启动预热的线程归属（2026-12-27）

- 在不含旧程序、旧桥和预生成帧的目录中，全套运行至 91% 时挂起。原生栈显示 GUI 线程等待 Qt 的连接锁，预热线程在销毁 QObject 时等待 Python 锁。
- `WebMClip` 后台探测只持路径、缓存键和弱引用。探测结束后向应用事件队列投递，由 GUI 线程检查播放器是否仍在使用，再更新帧数与时长。已清理的对象不接收结果，缓存可供下一个播放器复用。
- 三个真实进程分别覆盖释放、关闭后保留和继续播放。冷缓存套件 `3762 passed, 4 skipped`，12 次真解码均在 GUI 线程写入元数据。数据与边界见[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L254 从 PetCore 读取 Windows 打包校验值（2026-12-27）

- 在去掉 `pet/` 的导出树中，旧校验命令在完成 38 组转帧后报 `ModuleNotFoundError`。现在由 `scripts.verify_petcore_presentmon` 读取 `petcore.platform.fps` 的文件名、目录与 SHA256，复用 `scripts.verify_presentmon.inspect` 的只读校验。
- 转帧之前验证源文件，签名之前验证目录包。缺件直接中止。无旧程序、无站点包的子进程对真实文件通过，对缺失和截断的副本失败。详见[打包说明](ONEDIR_PACKAGING.md)与[独立构建报告](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L255 只派发测试对象自己的 Qt 事件（2026-12-27）

- 4.5 的全仓守卫发现 4 个 PetCore 测试文件含 8 处全局事件派发。抽签、待办、纪念品窗口只处理相应对象的延迟销毁，定时器测试只处理调度桥的排队调用。
- 保留原守卫及断言，补查纪念品会话和按钮均已销毁。守卫 3 项、相关测试 98 项通过。命令见[独立构建报告](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L256 旧版独立收集与两套示例校验（2026-12-27）

- 用 4.5 的 2,753 个路径从 #471 暂存区导出旧版，收集时报 `No module named 'tests.petcore_pytest'`。旧版单独导出不再导入 5.0 的测试夹具。共仓时继续阻断测试里的真实语音请求。独立导出可收集 24,000 项，原有应用源码不变。
- 4.5 的配置键测试把 `ai.agent/mod.json` 当作旧版配置。保留所有 JSON、链接及推送检查，旧版配置校验只处理自己的示例，5.0 通过 `load_manifest` 检查所有 13 份示例清单及其入口。两组示例测试从 1 失败、52 通过到 53 通过。
- 对齐前后的逐文件对照及本机验证见[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L257 内置表情说明归 PetCore 所有（2026-12-27）

- 分别在共仓和去掉 5.0 的源码树中构建 4.5，再逐文件核对。共仓打包多出 `assets/big_blue_fat_fish/meme-manifest.json`。该文件的内容只供 5.0 使用，移至 `petcore/assets/big_blue_fat_fish/`，图片仍由双方共享。
- 默认图集从 5.0 目录读取清单，自定义目录继续读取自己的清单。用户的侧边覆盖仍然优先。补齐缺件检查和同名目录回归，两个测试先失败，再通过 129 项专项。24 张图的名称、说明、标签与关键词摘要一致。
- 资源对照、测量和重新构建结果见[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L258 安装向导使用独立脚本目录（2026-12-27）

- 4.5 的 `test_packaging_holds_exactly_one_generic_iss` 发现两个入口。将 5.0 的 `petcore.iss`、中文翻译和随附扩展信任标记移到 `packaging/petcore/`。同步调整构建命令、图标、默认输入输出、13 组可选扩展及升级源的相对路径。原有 `packaging/dsh-pet.iss` 和 4.5 的测试均保留原样。
- 新增路径回归先在旧入口报错，迁移后两个版本的安装相关测试共 146 项通过。外部构建根仍由 `-OutputRoot` 指定。编译检查与交付边界见[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L259 同步助手技能与测试清单（2026-12-27）

- `main@c72535df` 提供 `assets/skills/` 的 401 个文件。移除构建说明里创建空目录的临时步骤。5.0 继续只取公开素材列表。4.5 的助手、技能与许可文件保持主分支原样。
- 4.5 新增的产品流程守卫识别了 13 个致谢面板用例、下载面板和独立 WebM 探测。运行 `python -B -m tests.product_e2e_manifest --update`，逐条核对 15 个新增名称，未删除原有记录。两个清单的守卫共 25 项通过。
- 代码引用检查最初发现 54 处漂移。将 26 个测试文件复用的 5 种扩展入口字符串统一在 `tests/petcore_mod_entries.py` 声明，注明属于清单数据。还原这些常量后的语法树与原用例一致。运行时生成的探针和非法绝对路径样例保留本地说明。共用夹具登记移到文件尾，三处音效注释按 `git show 2786c15:pet/window.py` 核实历史行号。未修改引用扫描规则，专项 63 项及入口测试 449 项通过。
- 逐文件说明、对照构建与验证结果见[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)。

## L260 合仓后复核 PetCore 交付（2026-12-27）

- 主线基准 `c72535df`。在 L259 之后仅更新本日志、索引与[独立构建报告第十节](PR-REPORT-PETCORE-ISOLATION-2026-12-27.md)，三处分别增加 6、1、12 行。未改变动画编码或旧版业务代码。
- `python -m pytest -q --noconftest -p tests.petcore_pytest tests/test_petcore_*.py` 在合仓和独立树各 3,766 通过、4 跳过，原生 Windows 补过 1 项。双解释器三轮满载各 190 项通过。两套便携包在临时用户目录同时启动，5.0 未带入 4.5 模块和技能。
- 全仓首次分片的 48 个失败节点均已定向复测通过。详见报告中的运行边界与文件对照。完整合并提交以 GitHub 的 PR 自动结果为准。
