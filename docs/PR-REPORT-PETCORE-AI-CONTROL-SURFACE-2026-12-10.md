# PR 交付报告：petcore 统一 AI 控制面 Phase 1（素材分组、菜单自定义与设置增强）

> **基线**：`60530016`（`feat(petcore): L207 使用手册新增小白自制 Mod 分类前置提示词生成器`）
> **分支**：`feat/petcore-vpet-architecture`　**日期**：`2026-12-10`
> **范围**：26 个文件（实现 20、测试 5、文档 5，另含 `petcore/AGENTS.md` 与索引同步）
> **关联**：[`docs/PETCORE-AI-INTERFACE.md`](PETCORE-AI-INTERFACE.md) · [`docs/PETCORE-LOG.md`](PETCORE-LOG.md)（L208）

## 一、核心特性

针对用户反馈「无法自定义随机动作子菜单分类，被迫改动画文件前缀或改源码」的痛点，并向「所有用户可调整、自定义、输入内容均向 AI 开放稳定接口」演进，本批次落地 **petcore 统一 AI 控制面 Phase 1**：

| # | 能力 | 说明 |
|---|---|---|
| 1 | 自发现控制面入口 (`petcore ai`) | `surface / paths / status / export` 一键暴露全部可用域、命令参数、路径、热重载口径与只读红线，并同步导出 `ai-surface.json`。 |
| 2 | 角色与动画目录查询 (`petcore catalog`) | `characters / animations / menu-preview` 只读列出已安装角色、动画策略状态（`auto_allowed`/`manual_allowed`）及与运行时同源的菜单路径。 |
| 3 | 按角色自定义素材分组 (`petcore anim-groups`) | 独立落盘 `<data_root>/animation-groups.json`（不改原始视频/WebP 文件名、同角色多宠共享），支持 `auto/flat/prefix/custom` 模式、显式条目+前缀/关键词吸收、置顶收藏分组、显示别名、分类排序/重命名/隐藏、导出导入与一键恢复默认。 |
| 4 | 右键菜单开放编排 (`petcore menu`) | 运行期 `CoreHost.reload_menu()` 仅在注册表变化时写出 `menu-catalog.json` 快照；CLI 支持列出核心+扩展菜单项与 33 枚内置图标、树结构校验（深度 ≤ 1、无重复、默认保护 `modern_settings`/`quit`）与 8 项原子编辑。 |
| 5 | 设置接口增强 (`petcore settings`) | 为复杂 list/dict 键补充 `value_hint` 与 `managed_by` 引导；`set` 新增 `--value-file`/`--dry-run`；新增单次持锁全量校验回滚的 `batch` 批改命令；2s 外部监听补齐菜单与托盘热刷新。 |
| 6 | 设置页轻量入口与使用手册升级 | 「菜单 → 播放动画」卡片增加素材分组状态、非模态明/暗适配预览树弹窗、「复制给 AI 整理」与二次确认「恢复默认分组」；「使用手册 → 给 AI 的提示词」升级为统一自定义助手提示词并同步导出 `ai-surface.json`。 |

**红线 / 不变量**：
- 不新增 `config.json` 持久化键（`DEFAULTS` 与既有 290+ 键行为不变）；
- `petcore/ctl/` 与 `petcore/storage/` 严格零 Qt、零网络库，不执行任何第三方扩展 Python 代码；
- `anim_blocked` 永远先于自定义分组过滤；`modern_settings` 与 `quit` 默认受保护；API Key/Cookie/Token 严守系统钥匙串红线；原始素材文件永不改动。

---

## 二、修改文件说明

### 实现（新增）

| 文件 | 行数 | 改动意图 |
|---|---:|---|
| `petcore/engine/animation_groups.py` | +1006 | 纯引擎（零 Qt/零 IO）：`schema_version=1` 素材分组规范、校验归一化、默认前缀分组、`resolve_animation_menu()` 唯一真值与 8 个原子编辑纯函数。 |
| `petcore/engine/menu_catalog.py` | +513 | 纯引擎（零 Qt/零 IO）：26 项核心菜单元数据真值、33 枚内置图标名、`validate_menu_layout()` 校验器与 7 个原子菜单树编辑函数。 |
| `petcore/storage/animation_groups.py` | +218 | `<data_root>/animation-groups.json` 持久化存储：`config_write_lock` + 临时文件 Windows 退避 `os.replace`、坏文件一次性 `.bak` 隔离、`(mtime_ns, size)` 惰性缓存与进程级 `store_for(root)`。 |
| `petcore/storage/menu_catalog.py` | +195 | `<data_root>/menu-catalog.json` 运行期目录快照写入（按 SHA-256 摘要去重，未变不写盘）与核心/快照/布局三源合并读取。 |
| `petcore/ctl/__init__.py` | +9 | 控制面 CLI 包导出。 |
| `petcore/ctl/common.py` | +204 | 共享参数解析（`--root/--portable/--instance/--mods-dir/--out`）、统一 JSON Envelope 输出、`--file/--payload` 与中文名称列表解析、角色/策略解析。 |
| `petcore/ctl/surface.py` | +318 | `petcore ai surface/paths/status/export` 自发现清单、只读边界与 Phase 2 规划表声明。 |
| `petcore/ctl/catalog_cli.py` | +173 | `petcore catalog characters/animations/menu-preview` 只读查询实现。 |
| `petcore/ctl/anim_groups_cli.py` | +545 | `petcore anim-groups` 全量 15 个子命令（get/schema/validate/set/set-category/upsert-group/remove-group/set-alias/pin-group/unpin-group/set-category-meta/set-category-order/export/import/reset）。 |
| `petcore/ctl/menu_cli.py` | +419 | `petcore menu` 全量 12 个子命令（items/get/validate/set/set-visible/rename/set-icon/add-submenu/add-separator/remove-node/move/reset）。 |

### 实现（修改）

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `petcore/cli.py` | +31 / −6 | `_subcommand_index` 改为首位置参数识别 `_first_positional`（防 `settings list --query menu` 误匹配），并接入 `ai` / `catalog` / `anim-groups` / `menu` 路由。 |
| `petcore/settings_schema.py` | +40 / −1 | `SettingSpec` 新增可选 `value_hint`（20 个复杂 list/dict 键结构说明）与 `managed_by`（菜单键指向 `petcore menu`），`DEFAULTS` 集合零变动。 |
| `petcore/settings_cli.py` | +187 / −13 | `set` 支持 `--value-file` 与 `--dry-run`、只读错误回显 `managed_by` 指引；新增单次持锁全量校验回滚的 `batch` 批改子命令。 |
| `petcore/ui/menu_actions.py` | +64 / −127 | `_populate_animations()` 切换至 `resolve_animation_menu()` + `store_for(root)` 懒读消费，保留原懒展开边界、点击传原动画名及 `_group_names` 兼容导出。 |
| `petcore/ui/app.py` | +42 / −0 | `reload_menu()` 末尾调用 `_export_menu_catalog_snapshot()` 导出快照；`_check_external_config()` 重载后补齐 `reload_menu()` 与 `tray.refresh()`。 |
| `petcore/ui/settings/menu_editor.py` | +2 / −25 | `ICON_CHOICES` 统一复用 `petcore.engine.menu_catalog.BUILTIN_ICON_NAMES`。 |
| `petcore/ui/settings/pages_core.py` | +256 / −0 | `MenuPage`「播放动画」卡片增加素材分组状态行、非模态分组预览树弹窗、「复制给 AI 整理」与二次确认「恢复默认分组」，不改变 `dirty()` 契约。 |
| `petcore/ui/settings/style.py` | +25 / −1 | 补齐 `QDialog#animGroupsPreviewDialog` 与 `QTreeWidget#animGroupsPreviewTree`（含表头）明暗主题 QSS 令牌。 |
| `petcore/ui/settings/manual_content.py` | +82 / −19 | 升级 `AI_PROMPT_TEMPLATE`、新增 `ANIM_GROUPS_PROMPT_TEMPLATE` 并更新使用说明对应条目。 |
| `petcore/ui/settings/page_manual.py` | +16 / −7 | 更新助手提示词卡片文案、注入 `ai_surface_path`/`anim_groups_path` 并在 `_export_guide()` 同步写出 `ai-surface.json`。 |

### 测试与文档

| 文件 | 增删 / 行数 | 覆盖 |
|---|---:|---|
| `tests/test_petcore_animation_groups.py` | +260（新增） | 分组引擎四模式/未归组四策略/别名/置顶/`anim_blocked` 拦截、存储 mtime 缓存与 `.bak` 隔离、Qt 菜单回调与 `MenuPage` 轻量入口。 |
| `tests/test_petcore_menu_cli.py` | +223（新增） | 核心菜单 26 项同步守卫、33 枚图标 AST 守卫、快照去重合并、`petcore menu` 全子命令、系统项保护、深度/重复校验与外部热重载。 |
| `tests/test_petcore_ai_ctl_cli.py` | +237（新增） | `petcore ai` / `catalog` / `anim-groups` 全流程、首位置路由防碰撞、`settings` `--value-file`/`--dry-run`/`batch` 回滚与多槽位写入。 |
| `tests/test_petcore_architecture.py` | +13 / −0 | 新增 `test_ctl_and_storage_are_qt_free_and_network_free()` AST 红线。 |
| `tests/test_petcore_manual_page.py` | +8 / −1 | 校验 `_export_guide()` 同步生成 `ai-surface.json` 及文档互链。 |
| `docs/PETCORE-AI-INTERFACE.md` | +102（新增） | 统一 AI 控制面接口规范与 Phase 2/3 路线图。 |
| `petcore/AGENTS.md` / `docs/PETCORE-LOG.md` / `docs/PETCORE-LOG-INDEX.md` / `docs/INDEX.md` | 同步更新 | 补充接口红线、追加 `L208` 日志与索引、登记新文档与本报告。 |

### 未改动
- `petcore/config.py`：故意未新增任何配置键，自定义素材分组独立落盘至 `animation-groups.json`，避免拖慢高频窗口几何保存与膨胀 `config.json`。
- `pet/`（旧版单壳）：按用户拍板仅面向 `petcore` 新架构主线，不回写旧壳。
- `petcore/api/credentials.py` 及系统钥匙串链路：严守密钥绝不进入 CLI 红线。

---

## 三、实现要点

1. **零重复真值**：右键菜单「播放动画」、`petcore catalog menu-preview`、`petcore anim-groups validate` 与设置页「预览当前分组」四处全部消费同一个纯函数 `petcore.engine.animation_groups.resolve_animation_menu()`。
2. **第三方扩展无头可见但零执行风险**：不在 CLI 中 import 或执行任何第三方 mod 代码，改为 `CoreHost.reload_menu()` 运行期导出 `<data_root>/menu-catalog.json`（按内容 SHA-256 去重），无头 CLI 合并核心真值 + 运行期快照 + 已保存布局。
3. **首位置参数路由**：原 `cli._subcommand_index` 扫描整条 `argv` 会被子命令参数值干扰；改用 `_first_positional` 只认跳过顶层值选项后的首个位置参数，保证 `petcore settings list --query menu` 与 `petcore menu rename ai_hub ai` 永不误路由。

---

## 四、性能分析

**方法（可复现）**：`python <artifact_dir>/scratch/bench_phase1.py`（环境：Windows 11 / `win32` / Python `3.12.10`，无后台压力负载）。

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| `resolve_animation_menu`（114 动画，默认 `auto`，N=500） | 中位 **0.2642 ms**，P95 **0.4033 ms** | 既有路径迁移至纯引擎（右键展开触发） |
| `resolve_animation_menu`（114 动画，自定义 8 分组+前缀规则+别名+置顶，N=500） | 中位 **0.4819 ms**，P95 **0.7736 ms** | 新增路径（右键展开触发） |
| `AnimationGroupStore.plan_for`（mtime 缓存命中，N=500） | 中位 **0.0452 ms**，P95 **0.0883 ms** | 新增路径（右键展开触发） |
| `AnimationGroupStore.load(force=True)`（冷读盘，N=500） | 中位 **0.1600 ms**，P95 **0.4012 ms** | 新增路径（仅文件变更首次触发） |
| 独立子进程 `petcore ai surface`（N=5） | 中位 **206.3 ms**（min 193.8 / max 296.9） | 新增 CLI（外部按需调用） |
| 独立子进程 `petcore menu get`（N=5） | 中位 **203.9 ms**（min 198.4 / max 214.4） | 新增 CLI（外部按需调用） |
| 独立子进程 `petcore catalog animations`（扫描真实 106 动画，N=5） | 中位 **499.2 ms**（min 482.0 / max 940.5） | 新增 CLI（外部按需调用） |
| `petcore ai surface` 进程加载 `PySide6` 模块数 | **0** | 零 Qt 边界验证 |

**结论**：
1. **稳态开销变化**：**0 ms / 拍**。桌宠静息或运行期间未新增任何轮询逻辑、`animation-groups.json` 仅在右键展开时做 1 次 `stat()`（0.045 ms），`menu-catalog.json` 仅在注册表摘要变更时写入一次，之后稳态写盘次数为 **0**。
2. **新增路径绝对成本与频率**：仅在用户右键打开「播放动画」（~0.48 ms/次）或外部 AI 显式调用 CLI（~200–500 ms/次）时执行。
3. **系统调用 / 网络 / 磁盘 / 线程**：零新增网络调用、零新增常驻线程、零新增定时器；仅在右键菜单首次打开或外部改盘后多 1 次 `stat()`/`read()`，写入走既有 `config_write_lock`。
4. **内存与缓存**：进程内仅缓存单份已解析的 `animation-groups.json` 字典与一份 64 字节菜单快照摘要字符串，内存增量在数十 KB 级且有界。

---

## 五、实机运行记录

**环境**：本机真实 Windows 桌面环境（显式取消 `QT_QPA_PLATFORM=offscreen`，实测 `QApplication.platformName() == "windows"`），使用隔离临时目录 `petcore-real-ai-ctl-*` 启动完整 `CoreHost` + `PetManager` + 真实随包角色 `shenshen`（不触碰用户个人数据目录）。

1. **启动与运行期快照验证**：
   - `CoreHost` 启动并加载内置特性后，自动写出 `<tmp>/menu-catalog.json`，包含 **34 项**（26 项核心菜单 + 8 项内置特性菜单）。
2. **外部 AI 真实子进程操作素材分组 + 即时生效**：
   - `python -m petcore catalog characters --root <tmp>` 发现 `shenshen`（106 个动画）；
   - `python -m petcore catalog animations --character shenshen --category random --root <tmp>` 返回 89 个随机动作（首 3 项：`["三球抛接", "下五子棋", "中秋赏月吃月饼"]`）；
   - 依次执行 `anim-groups upsert-group random real_fav --label 实机精选分组`、`set-alias 三球抛接 实机专属别名`、`pin-group quick_top --label 置顶最爱`；
   - 未重启应用、未等定时器，直接构建右键菜单 `host.build_menu(host.window)`，确认「播放动画」顶层出现 `["置顶最爱", "待机", "转向", "移动", "点击回应", "拖拽/悬起", "随机动作", "事件·余额"]`，展开「随机动作」出现 `["实机精选分组", "其他"]`，其内首项显示 `"实机专属别名"`。
3. **外部 AI 真实子进程改右键菜单 + 2s 真实定时器热重载**：
   - 依次执行 `menu add-submenu "AI 快捷分组" --id user.ai_quick --icon sparkles --after animations_hub`、`menu move character --parent user.ai_quick`、`menu rename character "换套衣服"`；
   - 不手动调用重载函数，等待真实 `QTimer(2000ms)` 触发（实测 **0.20s** 在下一拍命中），右键菜单顶层立即出现 `"AI 快捷分组"`，子项显示 `"换套衣服"`。
4. **边界与失败路径实机确认**：
   - `petcore menu set-visible quit false` → 退出码 `1`，报错：`受保护系统项「quit」默认不允许隐藏（需 --allow-hide-system）`；
   - `petcore settings set menu_layout {}` → 退出码 `1`，报错：`这是结构/状态键，只读；请改用 \`petcore menu\` 操作`。
5. **Windows 原生字体与明/暗/窄窗视觉验收**：
   - 截取 `real_menu_page_1100x760_light/dark.png`、`real_anim_groups_preview_light/dark.png`、`real_manual_ai_1100x760_light/dark.png`、`real_menu_page_720x500_light.png` 共 7 张原生截图，全部页面 `hbar_max = 0`。
   - 首轮视觉审查发现两处新增 UI 问题（预览弹窗在浅色模式下透出系统深色底、隐藏态 `anim_groups_feedback` 造成卡片底部多余分割线），已通过 `style.py` 补齐 `#animGroupsPreviewDialog`/`#animGroupsPreviewTree` 规则并将反馈标签合入状态行容器修复，重抓复核全部 **PASS**。
6. **无法自动验证的边界说明**：
   - 本机仅具备 Windows 环境，macOS Cocoa 与 Linux X11/Wayland 真机渲染与文件锁未在本批实测；冻结版 `--windowed` `.exe` 未在本批重建打包（CLI `--out` 文件输出链路已在源码进程与单测全量覆盖）。

---

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv\Scripts\ruff.exe check petcore tests` | **PASS**（All checks passed!） |
| 聚焦套件 | `pytest tests/test_petcore_{animation_groups,menu_cli,ai_ctl_cli,menu,menu_layout,menu_editor,settings_cli,config_reload,manual_page,architecture,settings_coverage}.py -q` | **127 passed** |
| 受影响族 8 核并发满载 3 遍 | 8 后台 CPU worker + 3× `pytest`（7 个受影响文件） | **3/3 PASS**（每遍 99 passed：6.11s / 6.08s / 6.10s） |
| 全量 petcore + 报告纪律 | `pytest tests/test_petcore_*.py tests/test_pr_report_discipline.py -q` | **3890 passed, 4 skipped**（4 失败为 L206 既有 `test_petcore_net.py` 1 例 + 离屏 GDI 3 例，0 回归） |
| 文档与报告守卫 | `pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py tests/test_petcore_architecture.py -q` | 终态复跑通过（见下节日志） |

---

## 七、已知限制与后续

- **Phase 2（统一协议下的其余用户自定义域）**：`persona`（AI 人格卡）、`todo`（v2 待办）、`memory`（长期记忆）、`meme`（表情包清单）、`api-service`（非密钥 API 规格）、`pets`（多宠视图）将在同一套 `petcore/ctl/` 底座上按批推进。
- **Phase 3（可选增强）**：设置页可视化拖拽素材分组编辑器 + 基于 `petcore/ctl/surface.py` 零逻辑薄封装的 stdio MCP Server。

---

## 八、风险与回滚

- **影响面**：无 `config.json` schema 变更；无自定义 `animation-groups.json` 时右键「播放动画」行为与旧版逐位一致。
- **回滚步骤**：`git revert` 本次提交即可完全恢复；用户数据目录中若已生成 `animation-groups.json` 或 `menu-catalog.json`，旧版程序会直接忽略它们，不会影响启动或配置读取；若通过 `petcore menu` 改过 `menu_layout`，旧版「设置 → 菜单 → 重置默认」可一键恢复。
