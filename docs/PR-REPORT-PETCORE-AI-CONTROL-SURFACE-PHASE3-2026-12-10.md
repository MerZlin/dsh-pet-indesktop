# PR 交付报告：petcore 统一 AI 控制面 Phase 3（可视化素材分组编辑器、stdio MCP Server、Watt Toolkit GitHub 加速推荐与未签名打包）

> **基线**：L209（Phase 1 + Phase 2 统一 AI 控制面工作区）
> **分支**：`feat/petcore-vpet-architecture`　**日期**：`2026-12-10`
> **范围**：新增 3 个实现/测试文件，修改 11 个源码文件，同步更新 5 份规范/日志/索引文档，并构建隔离目录未签名 Windows 候选产物
> **关联**：[`docs/PETCORE-AI-INTERFACE.md`](PETCORE-AI-INTERFACE.md) · [`docs/PR-REPORT-PETCORE-AI-CONTROL-SURFACE-2026-12-10.md`](PR-REPORT-PETCORE-AI-CONTROL-SURFACE-2026-12-10.md) · [`docs/PR-REPORT-PETCORE-AI-CONTROL-SURFACE-PHASE2-2026-12-10.md`](PR-REPORT-PETCORE-AI-CONTROL-SURFACE-PHASE2-2026-12-10.md) · [`docs/PETCORE-LOG.md`](PETCORE-LOG.md)（L210）

## 一、核心特性

本批次完成统一 AI 控制面 **Phase 3 收口**，同时补齐 GitHub 下载链路的 **Watt Toolkit（原 Steam++）** 加速工具推荐并产出隔离目录未签名 Windows 冻结包与安装包：

1. **Phase 3A — 设置页可视化拖拽素材菜单分组编辑器（`AnimationGroupsEditorDialog`）**：
   - 在「设置 → 菜单 → 播放动画 → 素材菜单分组」新增主按钮「整理素材分组…」，以非模态弹窗打开双栏编辑器（宽度 `<740 px` 自动切换为上下纵向堆叠），复用 `petcore.engine.animation_groups` 与 `petcore.storage.animation_groups`，不新增 `config.json` 键、不触动 `MenuPage.dirty()`、绝不改名或修改原始视频/WebP 文件。
   - 支持按分类切换（默认选中「随机动作」）、四档分组模式（默认自动 / 自定义分组 / 按前缀自动 / 全部平铺）、未分组动作落位、隐藏/重命名分类、**拖拽归组与排序**（`_AnimGroupTree.normalize_tree()` 强约束一层嵌套且未分组池永远垫底）、**一键「从默认前缀生成分组」**、前缀/关键词自动匹配规则、显示别名、跨分类「置顶收藏」标签页以及右侧与真实右键菜单完全同源的实时预览（严格尊重 `anim_blocked` 策略）。
   - 同时修复视觉验收揪出的两处公共样式缺陷：`make_button(..., primary=True)` 增加 `primary="true"` 动态属性，避免设置自定义 `objectName` 覆盖 `#0a84ff` 主按钮样式；`style.py` 补充 `QLineEdit#settingHint` 显式文字色，修清浅色模式下只读路径文本不可见问题。
2. **Phase 3B — 薄封装 stdio MCP Server（`petcore mcp`）**：
   - 新增 `petcore/ctl/mcp_server.py`（纯标准库 JSON-RPC 2.0 over stdio，**零 Qt、零网络、零常驻端口、零后台线程、零第三方新依赖**），从 `surface.domain_specs()` 自动映射全部 13 个控制面域为 MCP 工具（`petcore_ai`、`petcore_settings`、`petcore_catalog`、`petcore_anim_groups`、`petcore_menu`、`petcore_persona`、`petcore_todo`、`petcore_memory`、`petcore_meme`、`petcore_api_service`、`petcore_pets`、`petcore_mods`、`petcore_autostart`），并暴露 4 个只读 MCP 资源（`petcore://ai/surface`、`petcore://ai/paths`、`petcore://ai/status`、`petcore://settings/schema`）。
   - 全部工具调用在进程内直接复用既有 CLI 处理器，零重复业务逻辑，100% 继承目录锁、密钥拒收、系统菜单保护与 `--dry-run` 边界；支持 `payload` 自动落临时 UTF-8 文件传递、`--read-only` 全局只读模式与 `--describe` 导出可粘贴至 Claude Desktop / Cursor / Antigravity 的客户端配置。
   - `petcore ai surface` 现已升级为 **14 域**（含 `mcp`），`planned_domains` 清空。
3. **GitHub 下载链路全覆盖推荐 Watt Toolkit（`https://steampp.net/`）**：
   - 单一外链常量 `external_links.WATT_TOOLKIT_URL` 统一接入「常规 → 数据（紧邻下载镜像）」、「资源与 DLC（顶部说明 + 独立加速行 + 清单失败提示）」、「关于与诊断 → Core 更新」、「扩展管理 → 从链接安装」、旧版 `PackRow` 超时提示以及「使用手册 → 常见问题」专题条目，并确保 720×500 窄窗全部零横向溢出。
4. **未签名 Windows 冻结包与单文件安装器**：
   - 隔离输出至 gitignored 目录 `dist-unsigned-2026-12-10/`（不动现有 `dist/`），通过纯净目录 `--check --strict` 门禁与冻结版 CLI / stdio MCP 实机冒烟。

---

## 二、修改文件说明

### 新增文件

| 文件 | 行数 | 改动意图 |
|---|---:|---|
| `petcore/ui/settings/anim_groups_editor.py` | +1517 | Phase 3A 可视化拖拽素材菜单分组编辑器（`_AnimGroupTree` 一层拖拽守卫、`_PickAnimationsDialog`、双标签页「分类与分组 / 置顶收藏」、实时预览与窄窗纵向堆叠）。 |
| `petcore/ctl/mcp_server.py` | +755 | Phase 3B 零 Qt / 零网络 / 零端口薄封装 stdio MCP Server（JSON-RPC 2.0、自动映射 `surface.domain_specs()` 13 工具 + 4 只读资源、进程内直调复用既有 CLI、`--read-only` / `--describe`）。 |
| `tests/test_petcore_phase3_editor_mcp_watt.py` | +568 | Phase 3A 编辑器 CRUD/拖拽不变式/禁用策略/响应式、Phase 3B MCP 协议/安全红线/只读模式/真实 OS 子进程管道端到端、以及 Watt Toolkit 6 处入口回归测试。 |

### 修改文件（基于 HEAD 的 `git diff --numstat`，标明本批 Phase 3 变更）

| 文件 | 增删（相对 HEAD） | Phase 3 改动意图 |
|---|---:|---|
| `petcore/cli.py` | +58 / −6（Phase 3 +3） | `_first_positional` 路由新增 `"mcp"` → `petcore.ctl.mcp_server.main`。 |
| `petcore/ctl/surface.py` | 490 行（Phase 3 +7） | 将 `mcp` 从 `PLANNED_DOMAINS` 晋升为 `domain_specs()` 第 14 个可用域，`PLANNED_DOMAINS = ()`。 |
| `petcore/ui/external_links.py` | +2 / −0 | 新增 `WATT_TOOLKIT_URL = "https://steampp.net/"` 唯一真值常量。 |
| `petcore/ui/settings/base.py` | +1 / −0 | `make_button(..., primary=True)` 增加 `button.setProperty("primary", True)`，防止调用方自定义 `objectName` 抹掉主按钮蓝色样式。 |
| `petcore/ui/settings/style.py` | +80 / −9（Phase 3 +47） | 为 `animGroupsEditorDialog` / 三棵树 / 标签页 / 分割条补充明暗主题 QSS；`QPushButton[primary="true"]` 兜底主按钮样式；补 `QLineEdit#settingHint` 浅色模式可见性修复。 |
| `petcore/ui/settings/pages_core.py` | +348 / −0（Phase 3 +92） | `MenuPage` 接入「整理素材分组…」主按钮与非模态编辑器弹窗（两排内嵌按钮行去多余分割线）；`GeneralPage` 在「下载镜像」下方新增「GitHub 加速工具」Watt Toolkit 推荐行与关键词。 |
| `petcore/ui/settings/page_dlc.py` | +26 / −3 | 顶部说明、独立内联「GitHub 加速」行与清单读取失败文案统一推荐 Watt Toolkit（1100px 首屏可见、720px 零横向溢出）。 |
| `petcore/ui/settings/page_about.py` | +18 / −1 | 「Core 更新」卡片新增「GitHub 加速」行与「下载 Watt Toolkit」按钮。 |
| `petcore/ui/settings/page_mods.py` | +25 / −0 | 「从链接安装」卡片新增 `expand=True` 的「GitHub 加速」行与紧凑 `Watt Toolkit` 按钮（满足 720×500 下 `hbar_max == 0`）。 |
| `petcore/ui/settings/pack_download.py` | +4 / −1 | `PackRow._on_failed()` 在 GitHub 超时/失败提示中补充推荐安装 Watt Toolkit。 |
| `petcore/ui/settings/manual_content.py` | +108 / −19（Phase 3 +12） | `FAQ_SECTIONS` 新增「GitHub 下载慢 / 检查更新或资源包超时」Watt Toolkit 指南；`AI_PROMPT_TEMPLATE` 新增第 6 节 `petcore mcp` 直连说明。 |
| `petcore/AGENTS.md` / `docs/PETCORE-AI-INTERFACE.md` / `docs/PETCORE-LOG*.md` / `docs/INDEX.md` | 同步更新 | 补充 Phase 3 架构红线、升级接口规范至 14 域、追加 `L210` 日志与索引并登记本报告。 |

---

## 三、性能分析

**方法（可复现）**：`.venv\Scripts\python.exe <artifact_dir>/scratch/bench_and_verify_phase3.py`（环境：Windows 11 `10.0.26200` / Python `3.12.10` / 16 逻辑核 / 真实 `shenshen` 角色 106 段动画）。

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| `build_tool_definitions()`（13 域映射，N=500） | 中位 **0.0988 ms**，P95 **0.1181 ms** | 新增路径（MCP `tools/list` 按需调用） |
| `PetcoreMcpServer.handle_message("tools/list")`（N=500） | 中位 **0.0969 ms**，P95 **0.1075 ms** | 新增路径（MCP 握手期调用 1 次） |
| `PetcoreMcpServer.handle_message("tools/call", settings get)`（N=200） | 中位 **3.6446 ms**，P95 **5.6481 ms** | 新增路径（进程内直调，免子进程 fork） |
| `PetcoreMcpServer.handle_message("tools/call", anim-groups get)`（N=100） | 中位 **20.7961 ms**，P95 **28.8756 ms** | 新增路径（含角色目录元数据加载，零 Qt） |
| 子进程 `petcore mcp --describe` 启动（N=5） | 中位 **204.54 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 子进程 `petcore mcp` 完整 stdio 会话（`initialize`+`tools/list`+`tools/call(ai status)`，N=5） | 中位 **232.06 ms** | 新增 MCP Server（长驻连接后单次调用仅 3–21 ms） |
| `AnimationGroupsEditorDialog` 真实 106 动画冷构造（N=10） | 中位 **24.86 ms**（首轮 12.52 ms） | 新增 UI（仅用户点击「整理素材分组…」时创建） |
| `seed_groups_from_prefix()` 106 动画一键前缀建组 + 实时预览刷新（N=10） | 中位 **3.81 ms** | 新增 UI（交互按钮触发） |

**逐条回答**：
1. **稳态开销**：**0**。可视化分组编辑器关闭后即销毁，不驻留后台；`petcore mcp` 仅在外部 MCP 客户端启动时作为按需 stdio 进程运行，不启动任何定时轮询；Watt Toolkit 入口仅为静态外链按钮与文案，零运行时计算。
2. **新增路径成本与触发频率**：编辑器打开 12–25 ms、单次前缀建组 + 预览刷新 2–4 ms；MCP 进程冷启 ~205 ms 后保持 stdio 长连接，后续单次 `tools/call` 仅 3.6–20.8 ms 且 `PySide6` 加载模块数严格为 **0**。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**0 新增网络调用、0 新增监听端口、0 新增后台线程、0 新增定时器**；MCP `payload` 仅在调用带 payload 工具时于系统临时目录建短命 UTF-8 文件并立即清理，编辑器仅在点击「保存并生效」时原子写 `animation-groups.json`。
4. **内存增长**：桌宠主进程稳态内存增量 **0**（仅在打开设置页增加 4 枚按钮对象，<20 KB）；MCP stdio 进程独立于桌宠主进程且不加载 Qt，常驻内存显著低于 GUI 进程。

---

## 四、实机运行记录

### 4.1 本机原生 Windows Qt 实机与视觉验收（`QApplication.platformName() == "windows"`）

1. **真实 `CoreHost` + `petcore mcp` 端到端热重载**：在隔离临时根目录启动真实 `CoreHost` + `PetManager` + 2s `QTimer`（`start_config_watch()`），通过真实子进程 `python -m petcore mcp --root <tmp>` 发送 JSON-RPC `initialize` → `tools/call(petcore_settings, set scale=1.35)` → `tools/call(petcore_anim_groups, upsert-group random mcp_fav)`：
   - 真实 2s 定时器在 **1.779 s** 内自动将运行中 `CoreHost.config.get("scale")` 热重载为 `1.35`；
   - `AnimationGroupStore.plan_for("shenshen")` 即刻读出自定义分组 `mcp_fav`（`"MCP 精选"`）。
2. **13 张原生 Windows 实机截图视觉审查（Light / Dark / 720×500 / 680×540）**：
   - 覆盖 `MenuPage`（1100×760 明暗 + 720×500）、`AnimationGroupsEditorDialog`（940×640 明暗 + 680×540 纵向堆叠）、`GeneralPage`（1100×760 明暗 + 720×500）、`DlcPage`（1100×760 明暗 + 720×500）、`AboutPage`（1100×760 浅色）。
   - 第一轮独立视觉验收发现 4 项 P1 与 3 项 P2（主按钮自定义 `objectName` 覆盖蓝色样式、预览列偏窄、680×540 纵向空间偏紧、`QLineEdit#settingHint` 浅色不可见、`MenuPage` 多余分割线、`DlcPage` 加速行跨首屏底边），修复后第二轮发现 680×540 树最小高度过高导致按钮重叠，调降至 64/72 px 并隐藏窄高次要提示后第三轮复检 **13/13 全部 PASS**。

### 4.2 未签名 Windows 冻结包构建与实机冒烟（`dist-unsigned-2026-12-10/`）

- **构建命令**：
  - `pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot dist-unsigned-2026-12-10`（未传 `-SignThumbprint`）
  - 说明：`build_petcore.ps1` 内置冒烟默认读本机 `%APPDATA%\dsh-pet-core`，因用户电脑个人目录已存在两个重复 `character.shenshen` 扩展包（`C:\Users\26102\AppData\Roaming\dsh-pet-core\mods\character.shenshen` 与 `E:\dshpet\character.shenshen`）导致 `--strict` 报 1 条重复 ID 诊断；不触碰用户个人目录，改以隔离空目录运行 `--check --strict` 复核并执行同参数 `tools\InnoSetup\ISCC.exe` 完成单文件安装器编译。
- **实机产物与签名核验**：

| 产物 | 路径 | 大小 | Authenticode 签名状态 | SHA-256 |
|---|---|---:|---|---|
| 免安装主程序（onedir） | `dist-unsigned-2026-12-10\dsh-pet-core\dsh-pet-core.exe` | 16,662,491 字节 | `NotSigned`（未签名） | `BBADBE421E27395491EAE57EA6C6E3DC733582A494C2029B732D298ACE5617DB` |
| 单文件安装程序（Inno Setup） | `dist-unsigned-2026-12-10\dsh-pet-core-setup.exe` | 353,891,083 字节 | `NotSigned`（未签名） | `1E093EACD1584A65CBF351DA1FCDCFAC5C210EDD8184E89FEA96B240F78FE9CC` |

- **冻结版实机冒烟输出**（均针对真实冻结 `dsh-pet-core.exe`，非源码环境）：
  - `dsh-pet-core.exe --check --strict --root <clean_tmp> --out check-clean.json` → **exit 0**，`menu_template=json`、`characters=1`、`builtin_images=24`、`daily_lines=1200`、`diagnostics=0`、`keyring=True`、`edge_tts=True`、`rapidocr=True`、`PresentMon-2.6.0-x64.exe` 三门全过。
  - `dsh-pet-core.exe ai surface --root <tmp> --out surf.json` → **`rc=0`, `ok=True`, `domains=14`**。
  - `dsh-pet-core.exe mcp --describe --root <tmp> --out mcp.json` → **`rc=0`, `ok=True`, `tools=13`**。
  - `dsh-pet-core.exe anim-groups schema` / `menu items` → **`rc=0`, `ok=True`**（38 个菜单项）。
  - **真实 OS stdio 管道直连冻结 `--windowed` 可执行文件** `dsh-pet-core.exe mcp --root <tmp>`（发送 `initialize` + `tools/list`）：**`rc=0`, `responses=2`, `stderr=''`, `server={'name': 'petcore-mcp', 'version': '0.5.0'}`, `tools=13`**——即使用户电脑未安装 Python，也可直接把冻结版 `dsh-pet-core.exe mcp` 挂进 MCP 客户端。
- **未验证/边界说明**：
  - 本机 Smart App Control 处于关闭态（`VerifiedAndReputablePolicyState = 0`）；未签名 exe 分发到开启 SAC（`1`）或严格 SmartScreen 策略的外部电脑时会被系统拦截（属未签名构建的已知预期边界）。
  - 未在 macOS / Linux 真机复测可视化编辑器渲染与打包，未实际在外部安装并点击运行 `dsh-pet-core-setup.exe`（避免覆盖本机既有安装）。

---

## 五、测试与门禁

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv\Scripts\python.exe -m ruff check petcore tests examples/petcore-mods/ai.chat/host examples/petcore-mods/reminder.todo/host` | **PASS**（All checks passed!） |
| 空白/换行检查 | `git diff --check petcore tests examples` | **PASS**（exit 0） |
| Phase 3 与 UI/窄窗回归 | `pytest tests/test_petcore_{phase3_editor_mcp_watt,animation_groups,dlc_ui,extensions_geometry,settings_assets_links,settings}.py -q` | **109 passed**（全部 720×500 页面 `horizontalScrollBar().maximum() == 0`） |
| 8 核并发压力 3× 复跑 | 8 后台 CPU worker + 3× `pytest`（7 个受影响 Phase 3 / 重载 / 窄窗测试文件） | **3/3 PASS**（每遍 52 passed：20.25s / 13.40s / 13.54s） |
| 全量 petcore + 报告纪律 | `pytest tests/test_petcore_*.py tests/test_pr_report_discipline.py -q` | **3910 passed, 4 skipped**（修复 4 例 720px 窄窗溢出后仅余 L206 既有的 4 例环境失败：`test_petcore_net.py` 1 例 + 离屏 GDI 3 例，0 回归） |
| 终态文档与架构门 | `pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py tests/test_petcore_architecture.py tests/test_petcore_phase3_editor_mcp_watt.py -q` | 终态复跑通过（见执行记录） |
