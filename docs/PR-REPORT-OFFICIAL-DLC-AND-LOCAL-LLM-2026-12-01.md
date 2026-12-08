# PR 交付报告：隐藏插件市场 + 官方「资源与 DLC」按需下载中心 + 本地模型托管一条龙

> **基线**：`9a4215b9`（`feat/petcore-vpet-architecture`）
> **日期**：2026-12-01
> **范围**：16 个修改实现文件 + 11 个新增实现/脚本文件 + 5 个修改测试 + 6 个新增测试 + 相关文档
> **关联**：[`decisions-official-dlc.md`](decisions-official-dlc.md)、[`PETCORE-MARKET.md`](PETCORE-MARKET.md)、[`LOCAL-MODELS.md`](LOCAL-MODELS.md)、[`PETCORE-LOG.md`](PETCORE-LOG.md)（`L205`）

---

## 一、核心特性

解决三个关联痛点：① 官方暂未运营第三方插件仓库，但设置页「扩展管理」长期暴露空「插件市场」误导用户；② 「常规 → 数据」里写死两行指向同一 `shenshen` 的 `PackRow`，作者往 `MerZlin/Animations` 上传新角色包或后续其他 DLC 时，客户端既看不到也无法单独下载/更新；③ 用户接入本地 GGUF 模型需要手动找并解压 `llama.cpp`、记忆 `--jinja --reasoning off`、开终端盯端口、再回设置填 `api.json`。

| # | 能力 | 说明 |
|---|---|---|
| 1 | 隐藏默认插件市场 | `ExtensionsPage.SHOW_MARKET_NAV = False` 默认移出左侧「插件市场」条目，保留底层 `petcore/market/` 与 `show_market=True` 开关以便后续重开；引导文案统一收敛到「资源与 DLC」。 |
| 2 | 「常规」单行入口 + API 页直达 | 将两行重复 `shenshen` 下载行收敛为单一「**在线素材包与 DLC**」（「前往「资源与 DLC」」「打开 GitHub」「夸克网盘」）；在「API 与账户 → 本地模型指南」顶部追加「前往「资源与 DLC」一键部署」。 |
| 3 | 统一「资源与 DLC」页（5 类 DLC） | 独立第 12 个侧栏页（key=`dlc`），解析 `dlc-index.json`（`schema=1` 且兼容旧 `packs-index.json`），支持 `character_pack`、`local_llm_runtime` / `local_llm_model`、`feature_mod`、`standalone_dlc`、`content_mod` 单包按需下载、SHA-256 校验、原子更新（保留 `preserve_paths`）与卸载。 |
| 4 | 启动静默更新感知 | 首帧后延迟 5s 启动守护线程检查清单（遵守 6h 缓存与 ETag/304），不弹窗不冒泡，仅在设置侧栏显示轻量数字角标 `资源与 DLC (N)`；点开页面同步后仅保留可更新计数。 |
| 5 | 托管本地模型一条龙 | 按需下载 `llama.cpp` 运行时 + GGUF 模型（不打进初始安装包），也支持直接绑定本机 `.gguf` 文件；`LocalLlmService` 自动探测可用硬件、选空闲端口（首选 9931）、带 `--jinja --reasoning off` 拉起子进程、`GET /health` 就绪后自动写 `api.json`（`local-llm-managed`）并支持一键切换为 `ai_service`；`local_llm_autostart` 默认 **`False`**。 |
| 6 | 安全与防误删红线 | 角色更新仅 DLC 通道显式传 `force=True`；`dlc-models` 不进 `CACHE_PARTS`（防止「清空缓存」误删数 GB 模型）；移除手工绑定的 `.gguf` 绝不删外部原文件；卸载校验路径必须落在受管目录下；Windows SAC（`4551/3077`）给出可读提示。 |

---

## 二、修改文件说明

> 下表仅列本任务实际创建与修改的运行/测试/脚本/决策文件（保留工作区既有的 `README.md`、`games/`、`docs/FEIYU-*` 等无关改动未动）。

### 实现与脚本

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `petcore/dlc/__init__.py` | 新增 63 行 | 导出统一 DLC 模型、状态、安装器与本地模型托管接口。 |
| `petcore/dlc/model.py` | 新增 628 行 | 解析 `dlc-index.json`（`schema=1`）并兼容转换旧 `packs-index.json`（`packs[]`）；版本比较、平台/本体兼容判定、未读/可更新徽标计数；**零 Qt、零网络**。 |
| `petcore/dlc/state.py` | 新增 215 行 | `<data_root>/dlc-state.json` 原子读写、`seen_ids` 已读游标、`local_models` 外挂 GGUF 注册表与 `sync_with_disk()` 磁盘对齐。 |
| `petcore/dlc/installers.py` | 新增 611 行 | 5 类 DLC 统一安装、带 `preserve_paths` 的目录原子替换更新、受控卸载（含路径归属检查）、`bind_local_gguf` 外挂绑定、`launch_standalone_dlc` 与 SAC `4551/3077` 捕获；**零 Qt、零网络**。 |
| `petcore/dlc/llm_service.py` | 新增 534 行 | `LocalLlmService` 托管 `llama-server` 生命周期、命令参数拼装（`--jinja --reasoning off --alias`）、日志写入与崩溃诊断、`api_upsert` 生成 `local-llm-managed`、`stop()` / `shutdown()`；**零 Qt、零网络**。 |
| `petcore/net/dlc.py` | 新增 586 行 | 分层白名单（归档包限 GitHub/jsDelivr/Gitee；模型额外放行 ModelScope/HF/hf-mirror 及 `us.aws.cdn.hf.co` 等官方 CDN）、ETag/304 与 6h 缓存（`127.0.0.1` 回环走直连）、`file://` 离线校验、空间预检与字节上限断点续传下载。 |
| `petcore/net/local_llm.py` | 新增 66 行 | 回环空闲端口选择 `pick_free_port`（首选 9931）、直连不走代理的 `probe_health` 与 `list_loaded_models`。 |
| `petcore/platform/llm_hardware.py` | 新增 128 行 | **零 Qt** 探测物理/可用内存（Win32 `GlobalMemoryStatusEx` / Linux / macOS）、CPU 核数、DXGI 显卡名与目录剩余空间。 |
| `petcore/ui/settings/page_dlc.py` | 新增 1225 行 | 「资源与 DLC」设置页：筛选搜索、后台拉取与分段下载进度条、5 类安装/更新/启动/卸载、本地模型硬件摘要与一键启停托管 UI；使用信号槽投递状态且不污染 `dirty()`。 |
| `scripts/build_dlc_index.py` | 新增 348 行 | `add-character` / `add-runtime` / `add-model` / `add-mod` / `add-standalone` / `validate` 发布脚本，自动计算 SHA-256 与字节大小并支持同步导出旧 `packs-index.json`。 |
| `petcore/ui/app.py` | +123 / −1 | 接线 `LocalLlmService` 与 `_upsert_managed_llm_api`（转成 `ApiService` 写入 `ApiStore` 并按需切 `ai_service`）；新增 `navigate_settings`、首帧后 5s 延迟 `schedule_dlc_check`、可选自启 `schedule_local_llm_autostart`，在 `quit_app` 与 `aboutToQuit` 双路径调用 `local_llm.shutdown()`。 |
| `petcore/ui/settings/pages_core.py` | +48 / −40 | 移除两行写死 `shenshen` 的 `PackRow`，收敛为单行「在线素材包与 DLC」（直达 `dlc` + GitHub + 夸克网盘），同步清理「下载镜像」提示里的「插件市场」字样。 |
| `petcore/ui/settings/page_api.py` | +31 / −0 | 在「本地模型指南」分页加装「前往「资源与 DLC」一键部署」跳转按钮（保持原双分页标签名不变）。 |
| `petcore/ui/settings/dialog.py` | +23 / −2 | 侧栏注册第 12 页「资源与 DLC」（`download` 图标），实现 `set_dlc_badge()`；修复 `select_page()` 按 `entry.key` → `entry.title` → `entry.keywords` 分级匹配，避免关键词冲突误跳回「常规」。 |
| `petcore/config.py` | +23 / −0 | 新增全局键 `dlc_index_url`、`local_llm_models_dir`、`local_llm_runtime_path`、`local_llm_active_model_id`、`local_llm_autostart`（默认 `False`）及归一化逻辑。 |
| `petcore/ui/external_links.py` | +12 / −0 | 新增 `DLC_INDEX_URL` 与 `DLC_INDEX_FALLBACKS`（保留 `PACK_INDEX_URL*` 不变）。 |
| `petcore/settings_schema.py` | +9 / −2 | 补全 5 个新全局键的中文字段描述与作用域登记。 |
| `petcore/ui/settings/page_extensions.py` | +8 / −4 | 增加 `SHOW_MARKET_NAV = False` 与 `show_market` 参数，默认隐藏「插件市场」。 |
| `petcore/ui/icons.py` | +7 / −0 | 新增 36×36 单色矢量 `download` 图标。 |
| `petcore/ui/settings/style.py` | +7 / −5 | 为 `#dlcSearch`、`#dlcIndexUrl`、`#localLlmModelsDir`、`#localLlmRuntimePath` 与 `#dlcList` 补齐深色/浅色主题与选中态规则。 |
| `petcore/content/importer.py` | +5 / −3 | `install_character_source` 新增 keyword-only `force: bool = False`，仅 DLC 更新通道传 `True`。 |
| `petcore/ui/pet_window.py` | +1 / −1 | 缺少功能扩展提示改指向「资源与 DLC」。 |
| `petcore/ui/settings/manual_content.py` | +1 / −1 | 使用手册内的插件市场文字导引更新为「资源与 DLC」。 |
| `petcore/ui/settings/page_mods.py` | +1 / −1 | URL 安装提示文案更新为「资源与 DLC」。 |
| `petcore/README.md` | +3 / −2 | 同步说明 DLC 目录与市场隐藏策略。 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_petcore_dlc_model.py` | 新增 223 行 | schema v1 解析、旧 `packs-index.json` 适配、未知类型/高本体/异平台优雅降级、版本比对（含 `b12397`）、`count_badge`。 |
| `tests/test_petcore_dlc_download.py` | 新增 242 行 | 分层白名单、拒绝 http/凭据/越界、`allow_loopback_http` 门控、真实回环 ETag/304/6h 缓存/离线 stale、SHA-256 篡改拒绝、`file://` 与磁盘余量预检。 |
| `tests/test_petcore_dlc_installers.py` | 新增 246 行 | 五类 DLC 安装与 `character_pack` v1→v2、`feature_mod` 门禁及 `.trusted` 剥离、`standalone_dlc` `preserve_paths`、SAC `4551`、外挂 GGUF 解绑不删原文件与路径越界防删。 |
| `tests/test_petcore_local_llm_service.py` | 新增 178 行 | 命令拼装、`local_llm_autostart` 默认关、真实子进程 HTTP `/health` 503→200、`api_upsert` 触发与退出/崩溃处理。 |
| `tests/test_petcore_dlc_ui.py` | 新增 197 行 | `DlcPage` 刷新/筛选/安装/已读、宿主无改动 runtime 不误触发 `dirty()`、无 `scheduler` 信号投递、徽标计数、API 跳转与 720×520 `hbar_max == 0`。 |
| `tests/test_petcore_build_dlc_index.py` | 新增 71 行 | 发布脚本各子命令、SHA-256 自动计算、校验与 `--export-legacy-packs`。 |
| `tests/test_petcore_settings_assets_links.py` | +80 / −46 | 改写为断言「常规 → 数据」单行「在线素材包与 DLC」与直达跳转，同时保留对 `PackRow` 与 `PACK_INDEX_URL` 的兼容单元测试。 |
| `tests/test_petcore_extensions_nav.py` | +16 / −20 | 断言默认隐藏「插件市场」，`show_market=True` 时仍可恢复显示。 |
| `tests/test_petcore_market_ui.py` | +11 / −3 | 显式以 `show_market=True` 构建市场页回归测试。 |
| `tests/test_petcore_architecture.py` | +1 / −0 | 将 `petcore.platform.llm_hardware` 加入零 Qt 守卫列表。 |
| `tests/test_petcore_settings.py` | +1 / −0 | `CORE_TITLES` 纳入「资源与 DLC」。 |

### 未改动（有意保留）

- `petcore/market/*` 与 `petcore/ui/settings/page_market.py`：保留完整底层能力与测试兼容性，仅默认从侧栏隐藏入口。
- `petcore/storage/roots.py`：`CACHE_PARTS` 故意未加 `dlc-models`，避免「清空缓存」删除用户数 GB 本地大模型。
- `.scratch/animations-repo/packs-index.json`：远端与本地均原样保留以兼容老客户端。

---

## 三、实现要点

1. **架构分层**：核心解析/状态/安装/托管服务全部下沉到零 Qt、零网络的 `petcore/dlc/`；网络层拆为 `petcore/net/dlc.py`（分层域名策略 + 断点下载）与 `petcore/net/local_llm.py`（回环直连端口/健康检查）；硬件探测放在零 Qt 的 `petcore/platform/llm_hardware.py`；UI 侧通过回调/Qt 信号通信，不在 GUI 线程阻塞 IO，也不用 `urllib.parse`（遵循架构红线）。
2. **设置导航跳转修复**：验证阶段发现 `SettingsDialog.select_page("dlc")` 因原有逻辑把 `(entry.key, entry.title, *entry.keywords)` 混在同一循环里，导致 `GeneralPage`（含搜索词 `"DLC"`）抢先截胡跳转到第 0 页；已改为全表优先匹配 `entry.key`，其次 `entry.title`，最后才回落 `entry.keywords`。
3. **测试仓库双清单共存**：通过 `scripts/build_dlc_index.py` 维护 `dlc-index.json`（含 `shenshen`、`shenshen-test`、`fun.divination`、`demo-dlc`、`llama-cpp-win-cpu`、`gemma-4-e4b-iq3` 共 6 项测试清单），原有 `packs-index.json` 完全保持兼容。

---

## 四、性能分析

**方法（可复现）**：`.venv\Scripts\python.exe <scratch>/run_e2e_and_qa.py`
**环境**：Windows x64 / Python 3.12.10 / PySide6 / `MerZlin/Animations` 实时 HTTPS + `llama-b12397-bin-win-cpu-x64` + `E:\Work\gemma-4-E4B-it-UD-IQ3_XXS.gguf`（3,717,115,008 B，CPU 推理）。

| 指标 | 实测值 | 样本量 / 口径 | 归属 |
|---|---|---|---|
| 清单 JSON 解析（100 项） | 中位 **1.080 ms**（P95 **1.565 ms**） | `N=50` 次循环，`parse_dlc_index` | 新增冷/按需路径 |
| 状态对比与角标计数（100 项） | 中位 **0.199 ms**（P95 **0.310 ms**） | `N=50` 次循环，`count_badge` | 新增按需/启动检查 |
| `dlc-state.json` 读取与磁盘核对 | 中位 **0.182 ms**（P95 **0.331 ms**） | `N=50` 次循环，`sync_with_disk` | 新增按需路径 |
| 真实 GitHub 清单 HTTPS 拉取 | **6847.2 ms**（6 项） | 单次实机 live fetch | 按需/启动 5s 后 |
| 真实测试角色包下载+导入（1.93 MB） | **79,448.7 ms**（~24.3 KiB/s） | `shenshen-test-1.0.0.zip`（直连 GitHub CDN） | 按需下载 |
| 官方 `llama-b12397` 下载（25.1 MB） | **139,171.5 ms**（断点 4 段续传完成） | 25,127,043 B | 按需一次性 |
| `llama-server` 冷启动加载 Gemma-4-E4B | **4414.0 ms** | 到 `127.0.0.1:9931/health` HTTP 200 | 用户显式启动 |
| Gemma-4-E4B 流式首字延迟 / 总耗时 | TTFT **532.4 ms** · 总计 **1036.1 ms** | `"请只用一句简短中文向桌宠主人打个招呼。"` → `"嗨，你好！"` | 本地对话按需 |
| `llama-server.exe` 驻留工作集内存 | **2314.03 MB** | Win32 `GetProcessMemoryInfo` | 仅手动启用本地模型时 |
| `LocalLlmService.shutdown()` 清理耗时 | **258.7 ms**（0 残留进程） | `tasklist` 验证 PID 153732 退出 | 应用/服务停止 |

**逐条回答**：

1. **稳态开销**：未开启 `local_llm_autostart`（默认关闭）时，新增线程与常驻内存开销均为 **0**；启动仅在首帧后 5s 触发一次短命守护线程校验 `dlc-index.json`（命中 6h 缓存时只做约 1.28 ms 的本地解析与对比），完成后线程退出，主循环渲染/动画帧拍无任何新增开销（0 ms）。
2. **新增路径绝对成本与触发频率**：解析/状态校准全在 1.1 ms 级；网络下载仅在用户点击安装/更新或 6h 缓存失效时执行一次；`llama-server` 约 2.31 GB 内存仅在用户显式点击「启动本地模型」后占用。
3. **新增系统调用 / 网络 / 磁盘 / 线程**：网络检查使用单条短命 `petcore-dlc-check` 守护线程（可随退出 `Event` 取消）；仅在启用托管本地模型时派生 `llama-server.exe` 子进程并配 1 条短命 `/health` 监视线程及直连回环 HTTP 探测，`shutdown()` 内 258.7 ms 彻底收回。
4. **内存与缓存增长**：仅增加数 KB 级别的 `dlc-index.json` 缓存与 `dlc-state.json`；大模型文件目录与应用安装包解耦，按需落盘且不进入 `CACHE_PARTS`。

---

## 五、实机运行记录

### 1. 测试仓库发布与 GitHub 实机端到端拉取/更新

- **测试上传**：`git -C e:\Work\dsh-pet-0\.scratch\animations-repo push origin main`（commit `024a777`）及 `gh release upload packs-v1 ... --repo MerZlin/Animations --clobber`（上传 `shenshen-test-1.0.0.zip`、`fun.divination-1.0.0.zip`、`demo-dlc-1.0.0.zip` 与 `dlc-index.json`，保留 `packs-index.json` 原封不动），全部返回退出码 `0`。
- **实机拉取与原子更新**：运行 `run_e2e_and_qa.py` 在隔离目录 `e2e-root` 实时验证：
  - 主源 `https://github.com/MerZlin/Animations/releases/download/packs-v1/dlc-index.json` 返回 6 项，初始未读徽标 `(6, 0)`；
  - 兜底 `https://raw.githubusercontent.com/MerZlin/Animations/main/dlc-index.json` 同样返回 6 项；
  - 真实下载 `shenshen-test-1.0.0.zip`（1,931,897 B）安装至 `mods/character.shenshen-test/`；`.venv\Scripts\python.exe -m petcore --check --root <e2e-root>`（`QT_QPA_PLATFORM=offscreen`）识别出 `shenshen-test`（4 webm，`diagnostics: []`）；
  - 真实下载 `demo-dlc-1.0.0.zip` 安装至 `<e2e-root>/dlc/demo-dlc/`，模拟用户修改 `config.json`（`"user_saved": true`），再经回环 v2 索引完成原子升级，确认 `README.txt` 升级到 `v2.0.0` 且用户 `config.json` 原样保留，最后干净卸载且 `<e2e-root>/dlc-data/demo-dlc/` 保持完好。

### 2. 真实 `llama.cpp b12397` + `Gemma-4-E4B` 托管启动与流式对话

- 首轮 `llama-cpp-win-cpu` 直连 GitHub 在下载 12.8 MB 分片后触发单次 `NetworkTimeout`（证明断点分片落盘）；次轮保留 `.part.seg0..3` 重跑从断点续传至完整 `25,127,043 B`（SHA-256 匹配 `dcac7cf2...`），解压得 `llama-server.exe`。
- Windows Smart App Control（SAC）**未拦截** `llama-server.exe` 进程启动；绑定已有外挂模型 `E:\Work\gemma-4-E4B-it-UD-IQ3_XXS.gguf` 并调用 `LocalLlmService.start(..., auto_configure_api=True, select_as_chat=True)`：
  - 自动占用 `127.0.0.1:9931`，4.41 s 后 `/health` 返回 HTTP 200 `{"status":"ok"}`；
  - `api.json` 自动写入 `local-llm-managed` 且 `config.json` 写入 `ai_service="local-llm-managed"`；
  - 通过 Core 真流式入口 `petcore.api.chat.stream_chat` 发送 `"请只用一句简短中文向桌宠主人打个招呼。"`，实得回复 **`"嗨，你好！"`**（TTFT 532.4 ms，总耗时 1036.1 ms）；
  - 调用 `shutdown()` 在 258.7 ms 内回收子进程，`tasklist` 复核 0 残留；卸载解绑后复核 `E:\Work\gemma-4-E4B-it-UD-IQ3_XXS.gguf` 文件大小仍为 `3,717,115,008 B`。

### 3. 原生字体 UI 截图视觉核验（发现并当场修掉两类视觉缺陷）

使用 `capture_screenshots.py` 在 Windows 原生 Qt（Microsoft YaHei UI 渲染）下截取 7 张窗口截图并人工/工具逐张读取检查（产物位于对话产物 `screenshots/`）：
- 首轮核验发现暗色模式下 `#dlcSearch`/`#dlcList` 底色发白、长清单 URL 折行紧贴分隔线、版本串显示 `vb12397` 以及 `720×520` 窄窗下存在 `22px` 横向溢出；
- 修复 `style.py` 与 `page_dlc.py`（补全暗色选择器、两排按钮拆分、缩短清单来源仅展示域名+tooltip 显示完整 URL、`local_model_combo` 收缩最小宽度）后复截确认：`dlc_1100x700_light.png`、`dlc_1100x700_dark.png`、`dlc_720x520_light.png`、`dlc_720x520_dark.png`、`general_1100x700_light.png`、`extensions_1100x700_light.png`、`api_guide_1100x700_light.png` 全部字体清晰、对比度统一、`720×520` 明/暗色 `hbar_max = 0`、无组件裁切或重叠，侧栏角标显示 `资源与 DLC (3)`，扩展管理侧栏无「插件市场」。

### 4. 未能在本机自动验证的边界

- macOS 与 Linux 真机的原生运行、UI 渲染与对应平台 `llama.cpp` 运行时包下载未在本机验证；
- 3.46 GiB `gemma-4-E4B-it-UD-IQ3_XXS.gguf` 未经 HuggingFace/hf-mirror 执行全量 3.5 GB 真实在线拉取（已通过 `HEAD` 实测确认远端与本机文件同为 `3,717,115,008 B` 并放行重定向域 `us.aws.cdn.hf.co`，实际推理用本机同名文件绑定跑通）；
- 全仓遗留 `pet/` 旧测试集在 `task-495` 运行 300s 仅至 11% 且包含非本任务引起的既有遗留失败/长耗时，按 `L202`/`L170` 口径中止未跑完（本任务未触碰任何 `pet/` 源码）。

---

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv\Scripts\ruff.exe check pet/ petcore/ scripts/ tests/` | `All checks passed!`（exit 0） |
| 时序测试族满载 3 遍 | `QT_QPA_PLATFORM=offscreen .venv\Scripts\python.exe -m pytest tests/test_petcore_local_llm_service.py tests/test_petcore_dlc_ui.py tests/test_petcore_dlc_download.py -q` × 3 | 3 轮全绿：`11 passed`（8.49s / 8.52s / 8.44s） |
| 受影响 + 架构/设置回归（16 文件，含 6 新套件） | `QT_QPA_PLATFORM=offscreen NO_PROXY=127.0.0.1,localhost .venv\Scripts\python.exe -m pytest ... -q`（非沙盒因宿主 `~/.dsh` 权限限制） | **`183 passed in 41.71s`** |
| 文档与交付证据纪律门 | `QT_QPA_PLATFORM=offscreen .venv\Scripts\python.exe -m pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py tests/test_petcore_architecture.py tests/test_architecture.py -q` | **`440 passed in 10.27s`** |
| CLI 自检 | `QT_QPA_PLATFORM=offscreen .venv\Scripts\python.exe -m petcore --check --root <e2e-root>` | exit 0，`diagnostics: []`，识别 `shenshen-test` |

---

## 七、已知限制与后续

1. 测试仓库 `MerZlin/Animations` 当前条目中的 `shenshen-test`、`fun.divination`、`demo-dlc` 与 `gemma-4-e4b-iq3` 属于测试清单内容；正式发布前可用 `scripts/build_dlc_index.py` 一键替换对应生产包体及下载链接（支持 Qwen3.5 Flash GGUF 等任意后续模型）。
2. 如未来需在某台测试机临时体验原第三方市场页，可在代码里把 `ExtensionsPage.SHOW_MARKET_NAV` 临时改为 `True` 或实例化 `ExtensionsPage(host, show_market=True)`。

---

## 八、风险与回滚

- **影响面**：主要局限于 `petcore/dlc/`、`petcore/net/dlc.py`、`petcore/net/local_llm.py`、`petcore/platform/llm_hardware.py` 与设置界面「资源与 DLC / 常规 / 扩展管理 / API 指南」，旧版 `packs-index.json` 与 `PackRow` 类保留向后兼容。
- **配置键**：新增 5 个全局配置键（见 `petcore/settings_schema.py`），回退时忽略未知键即可，不影响已有宠与账号配置；用户下载的模型与独立 DLC 位于 `<cache_root>/dlc-models` 与 `<data_root>/dlc`，回滚代码不会破坏既有用户存档。
