# PR 交付报告：AI 对话输入区模型切换按钮（两级菜单）/ 未签名 Setup 重建

> **基线**：`6ac45c8e`（`feat/petcore-vpet-architecture`）
> **日期**：`2026-12-17`
> **范围**：新增 `petcore/ui/chat/model_switch.py` 与 `tests/test_petcore_chat_model_switch.py`，修改 `petcore/ui/chat/{widgets,window,controller,styles}.py`、`petcore/AGENTS.md`，同步 `L219` 日志/索引与本报告；在隔离目录重建未签名 Windows 安装包 `dist-unsigned-2026-12-17b/dsh-pet-core-setup.exe`。
> **关联**：[`docs/PETCORE-LOG.md`](PETCORE-LOG.md)（L219） · [`docs/PETCORE-LOG-INDEX.md`](PETCORE-LOG-INDEX.md) · [`docs/ONEDIR_PACKAGING.md`](ONEDIR_PACKAGING.md)

---

## 一、核心特性

在 AI 对话窗口底部输入区的发送键左侧新增模型切换按钮（桌面版与手机版共用同一 `ChatComposer`），点击后向上弹出两级菜单：

1. **一级菜单（当前 API 服务的模型列表）**：跟随服务默认、当前服务的模型列表（打开菜单时才异步从 `/v1/models` 拉取，含加载/失败行）、自定义模型、刷新模型列表、打开 API 设置。
2. **二级子菜单「切换 API 服务商 ▸」**：列出 `ApiStore.services()` 里用户已在「API 与账户」登记的全部服务商并勾选当前项；选择后写 `ai_service` 并清空 `ai_model`，切到该服务的模型列表。

选择模型写 `ai_model`（空串 = 跟随服务默认），选择服务商写 `ai_service` 并清空 `ai_model`，均原子落盘 `config.json` 并实时同步所有已打开的对话窗（按钮文本 + 标题栏 `provider_label`）。保留现有配置键与设置页字段，不新增配置键；`examples/petcore-mods/ai.chat` 每次请求读取 `ai_model`，下一次发送生效。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---:|---|
| `petcore/ui/chat/model_switch.py` | 新增 201 行 | 解析当前服务（`ai_service` 优先、否则 `ApiStore.services()` 第一个）、列出全部已登记服务商、构建菜单状态、读取钥匙串 Key（owner `core.api`）、用共享 `QThreadPool` 异步调用 `list_models(..., timeout=3.0)`；只回传 `(key, ok, models|reason)`，不记密钥、失败文案映射为中文。 |
| `petcore/ui/chat/widgets.py` | +150 / −1 | `ChatComposer` 新增发送键左侧的 `composer-model-button`，显示有效模型短名并省略超长名；新增 `set_model_state`、`build_model_menu`、`_open_model_menu`（向上弹出、屏幕内钳制）、`_prompt_custom_model`、`show_notice` 与 5 个信号（`model_selected` / `service_selected` / `model_menu_opened` / `model_refresh_requested` / `model_settings_requested`）。 |
| `petcore/ui/chat/window.py` | +27 / −0 | 暴露 `model_button` 与 `set_model_state`（同步输入区按钮和标题栏 `provider_label`），转发输入区模型信号；新增 `show_model_notice`。 |
| `petcore/ui/chat/controller.py` | +169 / −1 | 接线模型菜单信号；维护按 `(service_id, base_url, models_path)` 的内存模型缓存/错误/加载状态；选择模型或服务商时原子保存 `config.json`（失败回滚内存并提示）；保存后遍历全部已打开窗口同步状态；打开菜单/刷新时按需异步拉取并去重；`打开 API 与模型设置` 跳转设置页 `api`。 |
| `petcore/ui/chat/styles.py` | +8 / −0 | 浅色与 `DARK_OVERRIDES` 均新增 `QToolButton#composer-model-button` 胶囊样式与 hover 样式，避免深色模式白字/白底。 |
| `petcore/AGENTS.md` | +8 / −2 | 记录输入区两级模型菜单的约定：一级写 `ai_model`、二级写 `ai_service` 并清空 `ai_model`、模型列表仅内存缓存不落盘、桌面与手机共用 `ChatComposer`。 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---:|---|
| `tests/test_petcore_chat_model_switch.py` | 新增 369 行 | 按钮位于发送键之前且显示有效模型/完整 tooltip；一级菜单按需异步拉取（同服务不重复、刷新强制重拉）；选择模型落盘并同步多宠窗口；二级服务商切换写 `ai_service`/清空 `ai_model` 并拉取新服务模型；失败显示原因且保留本地候选、不循环重试；自定义模型与无服务配置入口；保存失败回滚并提示；明暗样式；手机版按钮可见与宽度上限。 |

### 工作区既有已跟踪修改（一并提交，非本次功能改动）

按用户「所有改动推送到远程仓库对应分支」且确认保留未跟踪本地文件的范围，本次提交还包含工作区已有的 10 个已跟踪文件修改：`README.md`（+1/−1）、`docs/INDEX.md`（+48/−5）、`docs/PETCORE-ARCHITECTURE-MAP.html`（+1116/−716）、`docs/PETCORE-ARCHITECTURE-MAP.md`（+454/−173）、`docs/PETCORE-ARCHITECTURE.md`（+6/−5）、`docs/PETCORE-LOG-INDEX.md`（+1/−0）、`docs/PETCORE-LOG.md`（+21/−1）、`petcore/AGENTS.md` 既有条目、`petcore/README.md`（+3/−2）、`petcore/__main__.py`（+7/−0）。未跟踪的 `games/`、`artifacts/` 与飞鱼相关文档留在本地不提交。

## 三、实现要点

- **两级菜单**：`ChatComposer.build_model_menu()` 返回 `QMenu`；一级动作直接绑定 `model_selected`/`model_refresh_requested`/`model_settings_requested`，二级通过 `menu.addMenu("切换 API 服务商")` 绑定 `service_selected`。菜单在按钮上方弹出并在屏幕可用区内钳制坐标。
- **异步拉取**：`ModelListWorker(QRunnable)` 在 Qt 全局线程池中调用现有 `list_models`，通过 `ModelListSignals.finished` 信号回 GUI 线程更新缓存与所有窗口；同一服务在飞请求去重，失败结果缓存直到用户点「刷新模型列表」，不因反复打开菜单循环请求。
- **配置语义**：一级选模型写 `ai_model`（空串=跟随服务默认）；二级切服务写 `ai_service` 并把 `ai_model` 清空，避免旧服务商的模型名发给新服务商。保存失败通过 `Config` 回滚内存值并在输入区提示。
- **安全**：API Key 仅在主线程取出后作为 `list_models` 参数传入 worker，不写入日志/异常/界面；模型列表不落盘，仅当前进程内存缓存。
- **手机版**：`PhoneChatWindow` 复用同一 `ChatComposer`，按钮自动出现在发送键左侧；手机布局下宽度收紧到 110px 并省略长模型名。

## 四、性能分析

**方法与环境**：`QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe - <<'PY' ...`（Windows 11 `10.0.26200`，Python `3.12.10`，PySide6 `6.12.0`，16 逻辑核，离屏 Qt 事件循环，临时数据目录）。

| 路径 / 指标 | 样本量 `N` | 中位耗时 | P95 耗时 | 归属 |
|---|---:|---:|---:|---|
| `build_menu_state()`（2 个服务 + 200 个缓存模型） | 500 | **0.1202 ms** | **0.1258 ms** | 打开/刷新菜单时局部状态构建 |
| `ChatComposer.build_model_menu()`（200 个模型动作） | 200 | **1.9166 ms** | **3.1597 ms** | 打开菜单时构建 QMenu |
| `ChatController._sync_model_states()`（同步 2 个窗口） | 200 | **0.1534 ms** | **0.2186 ms** | 选择后多窗刷新 |
| `ChatComposer._refresh_model_button()`（字体测量+省略） | 500 | **0.0073 ms** | **0.0095 ms** | 按钮文本刷新 |
| 选择模型 + `config.json` 原子落盘（100 次连续写） | 100 | **2.2105 ms** | **3.7530 ms** | 显式用户选择动作 |
| 线程池 worker 回传 200 个模型（`list_models` 桩立即返回） | 1 | **15.17 ms** | — | 异步调度 + 跨线程信号开销 |

**逐条结论**：

1. **稳态开销**：无新增常驻线程、定时器或轮询；空闲对话窗不发起网络请求。打开菜单前的状态构建约 0.12 ms，按钮刷新约 0.007 ms。
2. **新增路径成本与触发频率**：模型列表只在用户首次打开菜单或点「刷新模型列表」时请求一次（同一服务有缓存/in-flight 去重；失败后不自动重试）；请求走共享 `QThreadPool`，单次 HTTP GET 超时 3s、最多 200 个模型；构建 200 项菜单实测中位 1.92 ms；选择模型有一次 `config.json` 原子写（中位 2.21 ms）。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：用户手动打开/刷新菜单时新增 1 次 `/v1/models` HTTP GET；选择模型/服务商时新增 1 次 `config.json` 原子替换（临时文件 + `os.replace`）；不新增常驻线程（复用全局 QThreadPool），不新增监听端口或定时器。
4. **内存增长**：每个已拉取服务仅缓存至多 200 个模型名字符串（`list_models` 硬上限）与一条错误文本，不写磁盘缓存；实测 200 项菜单与缓存对象为 KB 级，随服务数量线性增长、进程退出释放。

## 五、实机运行记录

### 5.1 真实本机 HTTP 服务 + Qt 输入区模型切换联调

- 环境：Windows 本机 `127.0.0.1` 临时 HTTP 服务（`/v1/models` 返回 `local-alpha`、`local-beta`），真实 `petcore.api.store.ApiStore`/`petcore.api.models.list_models`、真实 `ChatController` 与 Qt 窗口（`QT_QPA_PLATFORM=offscreen`）。
- 结果输出：
  - `button_before= local-alpha ▾ | tooltip= 切换模型 · LocalSvc · local-alpha（跟随服务默认）`
  - `menu_after_fetch= ['跟随服务默认（local-alpha）', 'local-alpha', 'local-beta', '自定义模型…', '', '刷新模型列表', '切换 API 服务商', '打开 API 与模型设置']`
  - 选择 `local-beta` 后：`persisted_ai_model= local-beta | button= local-beta ▾ | header= local-beta`、`footer_order model<send= True`
- 说明：真实走 `urllib` 请求本地 HTTP 服务、线程池回传与 GUI 线程信号，不使用 mock。

### 5.2 源码真实启动

- 命令：`.venv\Scripts\python.exe -m petcore --root E:\Work\dsh-pet-0\tmp\source-smoke-model-switch`（隔离临时根，运行 6 秒后终止）。
- 结果：`alive_after_6s=True`；`petcore.log` 记录启动 `bootstrap=609ms config=12ms qapp=117ms lock=124ms host=617ms character=661ms attach=664ms restore=704ms`、`features=71ms`，无 Qt 平台插件报错（stderr 仅有既有 FFmpeg 版本提示与既有 `unique connections` 提示）。

### 5.3 未签名 Windows 安装包与冻结版门禁

- 构建命令：`pwsh -NoProfile -ExecutionPolicy Bypass -File scripts/build_petcore.ps1 -Clean -Installer -OutputRoot dist-unsigned-2026-12-17b`（不传 `-SignThumbprint`；脚本进程 `APPDATA` 指向洁净临时目录 `E:\Work\dsh-pet-0\tmp\build-clean-appdata`，不触碰用户个人数据）。
- 构建结果：exit 0；PyInstaller 6.22.3 + Inno Setup 6.7.3；内置冒烟 `--check --strict` 输出 `menu_template=json characters=1 builtin_images=24 daily_lines=1200 strict=True`，`diagnostics=[]`、`strict.problems=[]`、`resource_problems=[]`，模块 `keyring/edge_tts/imageio_ffmpeg/rapidocr/onnxruntime` 全 `True`。

| 产物 | 路径 | 大小（字节） | 签名状态 | SHA-256 |
|---|---|---:|---|---|
| 免安装主程序（onedir） | `dist-unsigned-2026-12-17b/dsh-pet-core/dsh-pet-core.exe` | 16,773,374 | `NotSigned` | `C56F54A55F5BB2A2D99F3A4129FF681A739C9D1178D75A3E96D80FDCD7267149` |
| 单文件安装程序（Inno Setup） | `dist-unsigned-2026-12-17b/dsh-pet-core-setup.exe` | 357,085,691 | `NotSigned` | `30B201D44B03015E030BD88F685296C74252868C8C9F2EA57ED02CA3FF391716` |

- 洁净根复核：`dist-unsigned-2026-12-17b/dsh-pet-core/dsh-pet-core.exe --check --strict --root <fresh_tmp> --out dist-unsigned-2026-12-17b/check-clean.json` → **exit 0**，`diagnostics=[]`、`strict.problems=[]`、`frozen=True`（`check-clean.json` 为新增核验文件，位于 gitignored 目录）。
- `dsh-pet-core-setup.exe` 版本信息 `FileDescription=dsh-pet core Setup`（Inno Setup 产物）；未实际交互运行安装器覆盖本机安装。

---

## 六、测试与验证

| 门禁 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv/Scripts/python.exe -m ruff check petcore/ui/chat/model_switch.py petcore/ui/chat/widgets.py petcore/ui/chat/window.py petcore/ui/chat/controller.py petcore/ui/chat/styles.py tests/test_petcore_chat_model_switch.py` | **PASS**（All checks passed!） |
| 聚焦聊天/架构/文档/设置守卫 | `QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe -m pytest tests/test_petcore_chat_model_switch.py tests/test_petcore_chat_ui.py tests/test_petcore_chat_phone.py tests/test_petcore_chat_views.py tests/test_petcore_architecture.py tests/test_petcore_docs.py tests/test_petcore_settings_coverage.py tests/test_petcore_settings_cli.py tests/test_pr_report_discipline.py -q` | **550 passed**（含新增 8 例与报告纪律参数化 2 例） |
| 全量 `petcore` + 交付纪律 | `QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe -m pytest tests/test_petcore_*.py tests/test_pr_report_discipline.py -q` | **3986 passed, 4 skipped**（326.11 s） |

---

## 七、已知限制与后续

- 模型列表在菜单打开后才异步拉取，拉取完成时若菜单正打开，需要重新打开菜单才能看到新列表（首次打开会显示「正在获取模型列表…」与本地候选）。
- `/v1/models` 超时 3 秒、最多 200 项沿用现有 `list_models` 口径；服务不支持该端点时使用「自定义模型…」手填模型名。
- 未在真实外部付费 API 现场验证模型切换后的回复内容；已通过真实本地 HTTP 服务、真实 `Config` 落盘与 Qt 窗口联动验证链路。
- 未交互式安装 `dsh-pet-core-setup.exe` 覆盖本机安装，避免改动用户既有安装目录。

## 八、风险与回滚

- 影响面：仅 AI 对话输入区新增按钮与 `ChatController` 模型切换控制；沿用 `ai_model`/`ai_service` 配置键，无迁移、无新增键。
- 回滚：`git revert` 本次提交即可；已写入的 `ai_model`/`ai_service` 是原有合法配置值，无需清理。
