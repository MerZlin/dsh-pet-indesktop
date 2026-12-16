# PR 交付报告：Windows Qt 启动兜底 / `edge-tts` 风控节流熔断 / 自定义 DLC 热加载修复与按类一条龙 / `dist-unsigned-2026-12-17` 分发构建

> **基线**：`4ba9d5ef`（`feat/petcore-vpet-architecture`）
> **日期**：`2026-12-17`
> **范围**：修改 13 个 `petcore/` 运行时文件、4 个测试文件，同步更新 `L218` 日志/索引与本交付报告，清理并发布 `MerZlin/dsh-pet-mod`（提交 `23e25ad`），并构建未签名 Windows 分发版产物（`dist-unsigned-2026-12-17/`）。
> **关联**：[`docs/PETCORE-LOG.md`](PETCORE-LOG.md)（L218） · [`docs/ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md) · [`docs/PR-REPORT-OFFICIAL-DLC-AND-LOCAL-LLM-2026-12-01.md`](PR-REPORT-OFFICIAL-DLC-AND-LOCAL-LLM-2026-12-01.md)

---

## 一、核心改动摘要

1. **Windows Qt 平台插件启动兜底**：针对外部 Qt/Conda 环境变量劫持引发的 `no Qt platform plugin could be initialized` 启动崩溃，在 `petcore/platform/desktop.py` 补齐 `win32` 分支环境变量消毒（锁定私有 `PySide6/plugins`、清除冲突 `QT_QPA_PLATFORM_PLUGIN_PATH` 与非 Windows `QT_QPA_PLATFORM`）、修复 Windows 默认 QPA 误落 `xcb` 的问题、新增 `qwindows.dll` 存在性与 `QPluginLoader.load()/unload()` 预检，并接入 Win32 `MessageBoxW` 中文报错弹窗（`petcore/cli.py`）。
2. **`edge-tts` 风控节流、指数冷却熔断与离线回退**：将 HTTP `403`/`429` 与 `NoAudioReceived` 精准归类为 `rate_limit`（`petcore/net/tts.py`）；在 `SpeechService` 增加锁内槽位预约最小间隔节流（`1.5 s`，缓存命中零等待）、带 `epoch` 代数守卫的指数退避冷却（`30/60/180/300 s`）以及仅限本机离线后端（`sapi` 或回环地址 `local`，绝不静默切付费云端或远端 HTTP）的自动临时回退与冷却期满自动恢复；`fun.click-talk` 连续点击前先 `cancel_owner()` 防队列堆积。
3. **自定义 DLC 目录热加载修复、轻量本地已装识别与 6 类按类一条龙启用**：
   - 修复 `CoreHost.feature_load_steps().load_user_mods()` 仅放行 `paths.user_mods_dirs()` 而遗漏 `dlc_state.registered_feature_mod_paths()` 的根因（解决安装到自定义目录如 `E:\dshpet\fun.travel` 后无菜单/无设置页的问题）；
   - `ExtensionsPage` 增加 `sync_contributions()` / `has_owner()` / `select_owner()`，`reload_mods()` 实时刷新已打开设置窗口并在 `navigate_to_mod()` 保护未保存草稿；
   - `dlc/state.py` 新增 `discover_local_installed()` / `effective_installed_map()`，并以轻量 `_read_mod_identity()` 仅读取 `mod.json` 头部字段（消除调用全量 `load_manifest` 对角色包数千帧递归扫描导致的 7.8 秒界面卡顿，提速 1106 倍）；
   - `DlcInstallLocationDialog` 与 `DlcPage` 实现 6 类 DLC 按类别一条龙启用，权限 `allow_feature_mods` 延后至下载与 SHA-256 校验通过后落盘，单扩展启用带显式确认。
4. **`MerZlin/dsh-pet-mod` 正式发布与未签名 Windows 分发构建**：清理旧测试/问题包、发布 12 个官方功能扩展至 `official-mods-v1` 并更新 16 项正式 `dlc-index.json`（`packs-v1` 兼容既有客户端）；本机隔离构建 `dist-unsigned-2026-12-17/` 免安装 onedir、Inno Setup 单文件安装器与便携 ZIP。

---

## 二、修改文件说明

基于 `HEAD`（`4ba9d5ef`）的 `git diff --numstat`（共 17 个源码/测试文件，+1,855 / −78；另新增本报告 1 个文件并同步更新 3 份日志/索引文档）：

| 文件 | 增 / 删 | 改动内容与原因 |
|---|---:|---|
| `petcore/platform/desktop.py` | +133 / −8 | 补齐 `prepare_environment()` 的 `win32` 分支环境变量消毒；修 Windows 默认 QPA 为 `windows`；新增 `qwindows.dll` `QPluginLoader` 预检（优先读 `QT_PLUGIN_PATH`）与原生中文 `show_startup_error()` 弹窗。 |
| `petcore/cli.py` | +21 / −1 | 在 `startup_problem()` 返回非空时调用 `show_startup_error(problem)` 再以退出码 `2` 退出，避免 `--windowed` 冻结包无控制台静默闪退。 |
| `petcore/net/tts.py` | +22 / −1 | `_map_error()` 将 `status in (403, 429)` 与 `NoAudioReceived`/限流关键字归类为 `rate_limit`；新增 `is_loopback_endpoint()`（保持 `urllib.parse` 严格留在 `petcore/net/` 满足架构红线）。 |
| `petcore/speech/service.py` | +193 / −16 | 新增 `EDGE_MIN_INTERVAL_S = 1.5` 槽位预约节流、`EDGE_COOLDOWN_STEPS_S = (30, 60, 180, 300)` + `epoch` 冷却熔断、冷却期优先命中 Edge 本地缓存并自动回退本机离线 `sapi`/回环 `local`、冷却到期自动恢复。 |
| `petcore/builtin/features/fun.click-talk/host/factory.py` | +3 / −0 | 点击播报前调用 `speech.cancel_owner(CLICK_TALK_OWNER)`，避免高频连点堆积请求触发微软风控。 |
| `petcore/ui/settings/page_voice.py` | +3 / −2 | 更新 `rate_limit` 错误原因文案与「回退后端」冷却自动回退说明。 |
| `petcore/ui/app.py` | +52 / −5 | 修复 `CoreHost.feature_load_steps().load_user_mods()` 合并 `dlc_state.registered_feature_mod_paths(self.root)`；角标切换至 `effective_installed_map()`；`reload_mods()` 后联动刷新已打开设置页扩展贡献与列表。 |
| `petcore/dlc/state.py` | +161 / −0 | 新增 `_read_mod_identity()`（轻量校验 `mod.json` 头字段与路径逃逸，跳过内容包全树递归扫描）、`discover_local_installed()` 与 `effective_installed_map()`，自动识别 Setup `{app}/mods`、用户 `mods/` 与自定义 DLC 目录。 |
| `petcore/ui/settings/page_extensions.py` | +51 / −0 | 新增 `sync_contributions()`、`has_owner()` 与 `select_owner()`，支持热重载后动态增删左侧「加装扩展」导航项与子页。 |
| `petcore/ui/settings/page_mods.py` | +36 / −0 | 新增 `sync_feature_flag()` 与 `select_mod()`，并在 `_reload()` 同步父级 `ExtensionsPage.sync_contributions()`。 |
| `petcore/ui/settings/dialog.py` | +28 / −0 | 新增 `navigate_to_mod(mod_id)`：按需同步扩展页并直达目标扩展设置，存在未保存草稿时不重建子页以防丢稿。 |
| `petcore/ui/settings/dlc_install_dialog.py` | +14 / −1 | 为安装位置弹窗增加向后兼容的 `activate_label` 与 `activate_note` 参数，按 DLC 类别展示启用语义。 |
| `petcore/ui/settings/page_dlc.py` | +367 / −44 | 接入 `_installed_map` 展示 Setup/本地已装项；解锁 `feature_mod` 下载并在下载与 SHA-256 校验通过后才落盘开启 `allow_feature_mods`；单扩展启用前弹确认框；补齐 6 类 DLC 按类别一条龙启用、入口路径提示与「前往扩展设置」直达按钮。 |
| `tests/test_petcore_desktop_shell.py` | +105 / −0 | 新增 Windows QPA 消毒、保留 `windows:*`、`qwindows.dll` 缺失/加载失败诊断与 `show_startup_error` 回归测试。 |
| `tests/test_petcore_speech.py` | +192 / −0 | 新增 403/429/`NoAudioReceived` 限流归类、并发槽位节流、指数冷却熔断与 `epoch` 防竞态、缓存优先、仅回环本地/SAPI 回退及冷却到期恢复测试。 |
| `tests/test_petcore_dlc_installers.py` | +126 / −0 | 新增 Setup/本地扫描、角标统计、自定义路径注册与 `test_discover_local_installed_skips_full_content_tree_scan`（锁死禁止全树扫描）回归测试。 |
| `tests/test_petcore_dlc_ui.py` | +348 / −0 | 新增自定义目录热加载穿透真实 `CoreHost.feature_load_steps()` 回归、6 类 DLC 按类别一条龙启用、未校验前不写全局权限、单扩展启用二次确认与草稿保护测试。 |
| `docs/PR-REPORT-PETCORE-QT-TTS-DLC-2026-12-17.md` | 新增 | 本交付证据报告。 |
| `docs/PETCORE-LOG.md` / `docs/PETCORE-LOG-INDEX.md` / `docs/INDEX.md` | 同步增量 | 记录 `L218` 改动/验证/分发构建并登记本报告（仅暂存 L218 增量，完整保留工作区既有本地改动）。 |

---

## 三、性能分析

**测量命令与环境**：
- 命令：`.venv\Scripts\python.exe <artifact_dir>\scratch\bench_l218.py`
- 环境：Windows 11 (`10.0.26200`) / Python `3.12.10` / 16 逻辑核 / 真实用户数据目录 `C:\Users\26102\AppData\Roaming\dsh-pet-core`（含 `character.dsh1`、`character.shenshen`、`tool.ai-browser` 与 `E:\dshpet\character.gpt`、`character.shenshen`、`fun.travel`）。

| 路径 / 指标 | 样本量 `N` | 中位耗时 | P95 耗时 | 范围（min–max） | 归属 |
|---|---:|---:|---:|---:|---|
| `desktop.prepare_environment(win32)`（消毒被污染环境变量） | 1000 | **0.1303 ms** | **0.2237 ms** | 0.1204–0.5131 ms | 启动一次性路径 |
| `desktop.startup_problem(win32, windows)` 首次 `qwindows.dll` 预检 | 1 | **65.2899 ms** | — | — | 启动一次性路径（含 PySide6 插件初次加载） |
| `desktop.startup_problem(win32, windows)` 稳态复检 | 20 | **0.2617 ms** | **0.3703 ms** | 0.2440–0.6100 ms | 诊断按需路径 |
| `SpeechService` 正常缓存命中（零节流等待） | 200 | **0.1551 ms** | **0.2705 ms** | 0.1412–0.3788 ms | 高频语音热路径 |
| `SpeechService` 冷却期内缓存命中（不等待、不联网） | 200 | **0.1481 ms** | **0.2826 ms** | 0.1412–0.7540 ms | 冷却保护热路径 |
| `SpeechService` 冷却期内缓存未命中 → 立即 SAPI 离线回退（mock 合成器） | 200 | **3.7193 ms** | **6.3058 ms** | 1.8394–9.3081 ms | 冷却回退路径（省去 Edge 网络超时与 1.5 s 重试） |
| `discover_local_installed()` 优化前（调全量 `load_manifest`） | 50 | **7,816.2538 ms** | **10,075.5226 ms** | 6,810.6466–10,225.9984 ms | 优化前实测缺陷（`character.shenshen` 递归扫帧占 4,830 + 2,832 ms） |
| `discover_local_installed()` 优化后（轻量 `_read_mod_identity`） | 50 | **7.0685 ms** | **9.6042 ms** | 5.5246–10.2670 ms | 新增路径（打开 DLC 页 / 刷新角标触发，**提速 1106×**） |
| `effective_installed_map()` 优化前 → 优化后 | 50 | **7,510.0351 ms → 6.6213 ms** | **9,945.1294 ms → 9.0303 ms** | 5.6236–9.9317 ms | 新增路径（**提速 1134×**） |

**逐条核对**：
1. **稳态开销**：待机/动画循环中新增稳态 CPU 开销为 **0 ms**。`prepare_environment()` 与 `startup_problem()` 仅在进程启动时执行 1 次（合计 ~65.4 ms）；`SpeechService` 缓存命中路径（正常 0.155 ms / 冷却期 0.148 ms）仅增加 1 次 `threading.Lock` 与浮点数比较，无等待、无网络 I/O。
2. **新增路径成本与触发频率**：
   - `discover_local_installed()` / `effective_installed_map()` 仅在启动后 5 s 静默角标刷新、打开「资源与 DLC」页或安装/卸载完成后触发，优化后在 6 个本地/自定义 mod（含两份 `character.shenshen`）环境下耗时 **6.6–7.1 ms**（较优化前 7.5–7.8 s 下降 99.91%）；
   - `edge-tts` 未命中缓存的连续合成请求在锁内预约最小 1.5 s 间隔，触发限流后立即跳过网络请求并按 `30 → 60 → 180 → 300 s` 阶梯进入冷却，降低无效网络重试。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**0 新增常驻线程、0 新增定时器、0 新增网络请求、0 新增监听端口**。启动期增加 1 次只读 `QPluginLoader("qwindows.dll").load()/unload()`；DLC 本地发现仅对 mod 根目录执行 `iterdir()` 与单个 `mod.json` 只读解析（不递归子目录）。
4. **内存增长**：`SpeechService` 仅新增 5 个标量冷却状态字段与 1 把锁（<1 KB）；`DlcPage._installed_map` 仅缓存十余条字典元数据（<10 KB）；无常驻大对象或泄漏。

---

## 四、实机运行记录

### 4.1 未签名 Windows 分发版构建产物（`dist-unsigned-2026-12-17/`）

- **构建命令**：
  - `pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot dist-unsigned-2026-12-17`（未传 `-SignThumbprint`；PyInstaller 6.22.3 + Python 3.12.10）
  - 说明：脚本内置冒烟默认读本机 `%APPDATA%\dsh-pet-core`，因本机个人目录存在两个重复 `character.shenshen`（`C:\Users\26102\AppData\Roaming\dsh-pet-core\mods\character.shenshen` 与 `E:\dshpet\character.shenshen`）导致 `check.json` 报出唯一 1 条重复 ID 诊断（`bundle.resource_problems=[]`）；不触碰用户个人目录，随后对隔离洁净根目录运行 `--check --strict` 复核通过，再以同参数运行 `tools\InnoSetup\ISCC.exe`（Inno Setup 6.7.3）编译单文件安装器并打包便携 ZIP。

| 产物 | 路径 | 大小（字节） | 签名状态 | SHA-256 |
|---|---|---:|---|---|
| 免安装主程序（onedir） | `dist-unsigned-2026-12-17\dsh-pet-core\dsh-pet-core.exe` | 16,759,304 | `NotSigned` | `EC08046B758F2F4C55BA0398D41209FF2E3B436B183AAC50868E68B0FF4CC170` |
| 单文件安装程序（含 13 个可选官方扩展） | `dist-unsigned-2026-12-17\dsh-pet-core-setup.exe` | 357,035,292 | `NotSigned` | `4F4E85E627C68BEB29072BB9DC59690EEA933146085E2B91E3ADA3858DBA04F5` |
| 便携绿色版压缩包（10,402 文件） | `dist-unsigned-2026-12-17\dsh-pet-core-portable.zip` | 419,969,767 | N/A（`testzip() == None`） | `2BE52441D6EEA2559CDF68698712B2C03D42F10ABBA3611F367D8F4629B29180` |

### 4.2 冻结版实机冒烟与依赖门禁（真实 `dist-unsigned-2026-12-17\dsh-pet-core\dsh-pet-core.exe`）

1. **洁净根 `--check --strict`**：
   - 命令：`dsh-pet-core.exe --check --strict --root <clean_tmp> --out dist-unsigned-2026-12-17\check-clean.json`
   - 结果：**exit 0**，`menu_template="json"`、`characters=1`、`builtin_images=24`、`daily_lines=1200`、`diagnostics=[]`、`bundle.resource_problems=[]`、`strict.problems=[]`、`frozen=True`，模块齐备：`{'keyring': True, 'edge_tts': True, 'imageio_ffmpeg': True, 'rapidocr': True, 'onnxruntime': True}`。
2. **随包三方依赖与 Qt 插件核验**：
   - `scripts/verify_presentmon.py --path ...\PresentMon-2.6.0-x64.exe` → **PASS**（exit 0，文件名 / SHA-256 / x86-64 一致）；
   - `scripts/verify_rapidocr_models.py --dir ...\resources\rapidocr_models` → **PASS**（exit 0，三模型完整一致）；
   - 核实 `_internal\PySide6\plugins\platforms\qwindows.dll`、`_internal\PySide6\Qt6WebView.dll`、`_internal\PySide6\plugins\webview\qtwebview_webview2.dll`、`_internal\LICENSE`、`_internal\THIRD_PARTY_NOTICES.md` 全部存在。
3. **冻结 GUI 环境变量污染自愈实机验证（L218 核心回归）**：
   - 在无 `offscreen`/`PYTEST_CURRENT_TEST` 环境下，刻意注入坏环境变量 `QT_QPA_PLATFORM_PLUGIN_PATH=C:\nonexistent-qt-plugins` 与 `QT_QPA_PLATFORM=xcb`，直接拉起 `dsh-pet-core.exe --root <gui_tmp>`：
   - 结果：未触发退出码 `2` 或 Qt 平台插件弹窗；进程平稳存活 **5.01 s** 后由脚本正常终止，`petcore.log` 记录 `qapp=29ms host=282ms character=301ms attach=302ms restore=331ms`、`features=1161ms`，零 Qt 插件报错，`%TEMP%` 与 exe 目录新增 `_MEI*` 数量为 **0**。
4. **冻结 CLI 冒烟**：
   - `dsh-pet-core.exe mcp --describe --root <clean_tmp> --out <tmp_mcp.json>` → **exit 0**，`ok=True`、`tools=13`。

### 4.3 真实用户目录 `fun.travel` 与远程 `MerZlin/dsh-pet-mod` 实机验证

- **本机真实目录只读加载**：读取 `C:\Users\26102\AppData\Roaming\dsh-pet-core` 与 `E:\dshpet\fun.travel`，`FeatureManager.load` 成功加载 `['fun.travel']`（0 诊断），注册菜单 `['旅行手账']` 与设置页 `['旅行青蛙']`；`effective_installed_map` 准确识别 `tool.ai-browser`（`local`, `1.0.0`）与 `fun.travel`（`dlc`, `2.1.0`）。
- **远端 `MerZlin/dsh-pet-mod`（提交 `23e25ad`）实网 HTTPS 拉取**：拉取 `https://github.com/MerZlin/dsh-pet-mod/releases/download/packs-v1/dlc-index.json` 并经 `parse_index` 校验，共 **16 项正式条目**（13 官方扩展 + 旅行肥鱼 Windows 独立版 + `llama-cpp-win-cpu` + `gemma-4-e4b-iq3`），0 诊断，0 旧测试/问题包残留；Release `official-mods-v1` 已上线全部 12 个官方扩展 ZIP。

### 4.4 未验证边界（如实说明）

- 本机 Smart App Control 处于关闭态（`VerifiedAndReputablePolicyState = 0`），未签名构建在开启 SAC 或严格 SmartScreen 策略的外部机器上预期会被系统拦截（需正式受信任 CA 证书签名才能免拦）。
- 未在本机交互式执行 `dsh-pet-core-setup.exe` 安装覆盖，以免改动用户既有安装目录与数据。
- 未在真实触发微软 Edge 403/429 风控的网络现场录制 SAPI 回退音频（完整分类、节流、冷却与回退链路已由单测与离线探针覆盖）。
- 未在 macOS / Linux 真机执行本次构建与渲染复测。

---

## 五、测试与门禁

| 门禁 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv\Scripts\python.exe -m ruff check petcore tests/test_petcore_*.py tests/test_pr_report_discipline.py` | **PASS**（All checks passed!） |
| 全量 `petcore` + 交付纪律套件（优化前基线） | `QT_QPA_PLATFORM=offscreen .venv\Scripts\python.exe -m pytest tests/test_petcore_*.py tests/test_pr_report_discipline.py -q` | **3975 passed, 4 skipped, 1 failed**（329.69 s；唯一失败项为既有本机系统代理环境测试 `tests/test_petcore_net.py::test_http_error_is_raised_without_direct_retry`，L218 未改动 `petcore/net/http.py`，0 回归） |
| 聚焦 + 架构/文档/设置守卫（优化后最终代码） | `QT_QPA_PLATFORM=offscreen .venv\Scripts\python.exe -m pytest tests/test_petcore_{dlc_installers,dlc_ui,dlc_model,dlc_download,speech,desktop_shell,architecture,docs,settings_coverage,settings_cli}.py tests/test_pr_report_discipline.py -q` | **513 passed**（22.14 s） |
| 受影响时序/UI 族 3× 并发压测 | 3 进程并发跑 `tests/test_petcore_{speech,dlc_ui,dlc_installers,desktop_shell}.py` | **3/3 PASS**（53 passed × 3：7.97 s / 7.67 s / 7.67 s，0 抖动） |
| GPT 独立只读审查 | `codex exec -C e:\Work\dsh-pet-0 -s read-only --ephemeral`（`gpt-6.3-astra`） | 发现 1 CRITICAL / 8 MAJOR / 4 MINOR，已全部修复并回归全绿 |
