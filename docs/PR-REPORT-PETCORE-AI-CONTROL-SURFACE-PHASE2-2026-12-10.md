# PR 交付报告：petcore 统一 AI 控制面 Phase 2（人格卡、待办、记忆、表情包、API 规格与多宠视图）

> **基线**：L208（Phase 1 统一 AI 控制面工作区）
> **分支**：`feat/petcore-vpet-architecture`　**日期**：`2026-12-10`
> **范围**：新增 9 个代码/测试文件，修改 15 个实现/测试文件，同步更新 5 份规范/日志/索引文档
> **关联**：[`docs/PETCORE-AI-INTERFACE.md`](PETCORE-AI-INTERFACE.md) · [`docs/PR-REPORT-PETCORE-AI-CONTROL-SURFACE-2026-12-10.md`](PR-REPORT-PETCORE-AI-CONTROL-SURFACE-2026-12-10.md) · [`docs/PETCORE-LOG.md`](PETCORE-LOG.md)（L209）

## 一、核心特性

在 Phase 1（`ai` / `settings` / `catalog` / `anim-groups` / `menu`）底座之上，本批次完成 **Phase 2 全域收口**，将桌宠剩余全部用户可调整、自定义、输入的内容统一接入零 Qt、零网络、带锁、可干跑（`--dry-run`）的 JSON CLI 控制面，使 `petcore ai surface` 完整覆盖 **13 个域**：

| # | 领域 | CLI 命令族 | 核心能力与安全/热重载机制 |
|---|---|---|---|
| 1 | AI 人格卡 | `petcore persona list/get/create/update/delete/reset/activate` | 下沉共享存储 `petcore/storage/personas.py`，只写 `<data_root>/feature-data/ai.chat/personas/*.json`，随包只读预设永不修改；同 `id` 覆盖、`reset` 一键还原；`ai.chat` 按单文件 `(mtime_ns, size)` 缓存即时生效。 |
| 2 | 按宠待办 | `petcore todo list/add/update/toggle/archive/delete/next` | 下沉共享 v2 模型与存储 `petcore/storage/todos.py`，按 `--slot 0..128` 隔离，只读与 `--dry-run` 不物化文件；`TodoStore.reload_if_changed()` 让 `reminder.todo` 热刷新；`settings_schema.py` 将 `todo_items` 标记 `managed_by="petcore todo"`。 |
| 3 | AI 长期记忆 | `petcore memory list/search/add/update/delete/restore/tidy/stats/export` | 直连 `<data_root>/interop/memory/<char>/card.json`（并修正 `ai paths` 指向真实路径），写入前以 `_SECRET_RE` 硬拒收疑似密钥/Token；`search` 纯只读不增 `recall_count`；本地条目软删除可恢复、外部镜像拒绝编辑且删除自动走静音。 |
| 4 | 彩蛋/表情包 | `petcore meme list/set-meta/batch-meta/remove-meta/validate` | 仅管理 `caption`/`tags`/`keywords` 元数据，永不删改图片文件；随包只读目录（默认 `assets/big_blue_fat_fish`）强制写用户侧边覆盖文件 `<data_root>/meme-overrides.json`，自定义目录写 `meme-manifest.json`；`ai.chat` 缓存键纳入两份文件签名即时生效。 |
| 5 | API 非密钥规格 | `petcore api-service presets/list/get/upsert/delete` | 直接复用 `ApiStore`/`ApiService.validate()`/`PRESETS`；硬拦截 `api_key`/`token`/`secret`/`password`/`authorization`/`cookie`/`sessdata` 字段及 `SECRET_HEADERS`，仅返回钥匙串只读布尔值 `has_key`；`ApiStore.reload_if_changed()` 纳入既有 2s 外部配置监听。 |
| 6 | 多宠只读视图 | `petcore pets list/info` | 聚合活跃与历史 slot 的角色、别名、缩放、位置锁、人格、待办计数、素材分组与记忆统计；同时优化 `common.load_all_characters` 改 `frameseq_mode="off"` 消除传递导入 `PySide6` 与新增 Windows UTF-8 stdout 自动重配。 |

---

## 二、修改文件说明

### 新增文件

| 文件 | 行数 | 改动意图 |
|---|---:|---|
| `petcore/storage/personas.py` | +325 | 零 Qt/零网络共享人格卡存储：包内只读预设多根发现、`validate_preset`、`PersonaStore`（目录锁 + Windows 退避 `os.replace`）。 |
| `petcore/storage/todos.py` | +288 | 零 Qt/零网络共享待办 v2 模型与 `TodoStore`：保留 `json_store` 原子写与 legacy v1 备份语义，新增只读 `peek_state()` 与 `(mtime_ns, size)` 热刷新 `reload_if_changed()`。 |
| `petcore/ctl/persona_cli.py` | +498 | `petcore persona` 7 条子命令实现，保护随包预设与保留名 `custom`。 |
| `petcore/ctl/todo_cli.py` | +473 | `petcore todo` 7 条子命令实现（per-slot、严校验 `HH:MM`/`YYYY-MM-DD`、改定时清 `marks`）。 |
| `petcore/ctl/memory_cli.py` | +559 | `petcore memory` 9 条子命令实现（`_SECRET_RE` 拒收、纯只读搜索、外部镜像只读保护与静音、干跑预览）。 |
| `petcore/ctl/meme_cli.py` | +416 | `petcore meme` 5 条子命令实现（路径穿越拦截、存在性校验、内置/自定义目录自动分流写盘）。 |
| `petcore/ctl/api_service_cli.py` | +406 | `petcore api-service` 5 条子命令实现（凭据字段硬拒收、`PRESETS` 模板引导、`has_key` 布尔探针）。 |
| `petcore/ctl/pets_cli.py` | +208 | `petcore pets` `list`/`info` 多宠只读视图。 |
| `tests/test_petcore_phase2_ctl_cli.py` | +702 | Phase 2 全 6 域端到端测试、安全边界拦截测试、以及 `ai.chat` 人格卡与表情包侧边覆盖运行期热重载测试。 |

### 修改文件（基于 HEAD 的 `git diff --numstat`，含跨 Phase 1/2 累计说明）

| 文件 | 增删（相对 HEAD） | Phase 2 改动意图 |
|---|---:|---|
| `petcore/mods/meme_images.py` | +215 / −18 | 新增 `is_bundled_dir`/`overrides_path`/`metadata_target`/`normalize_meta_entry`/`save_metadata_map`/`scan_image_files`，`catalog()` 支持合并 `override_path`（完全向后兼容）。 |
| `petcore/api/store.py` | +109 / −21 | `upsert`/`remove` 接入 `config_write_lock`、锁内盘面刷新与 Windows 退避 `os.replace`；新增 `reload_if_changed()`（坏文件保留内存值）。 |
| `examples/petcore-mods/ai.chat/host/persona_presets.py` | +48 / −161 | 委托复用 `petcore.storage.personas`，保持全部导出符号与 `PRESET_DIR` 行为 100% 兼容。 |
| `examples/petcore-mods/ai.chat/host/runtime.py` | +49 / −12 | `_persona_presets()` 缓存键升级为单文件 `(name, mtime_ns, size)`；`_meme_catalog()` 接入 `meme-overrides.json` 路径与签名缓存。 |
| `examples/petcore-mods/reminder.todo/host/model.py` | +17 / −87 | 委托再导出 `petcore.storage.todos` 纯模型函数，消除重复真值。 |
| `examples/petcore-mods/reminder.todo/host/store.py` | +3 / −74 | 委托再导出 `petcore.storage.todos.TodoStore`。 |
| `examples/petcore-mods/reminder.todo/host/runtime.py` | +10 / −1 | `store(slot)` 传入 `lock_root` 并在复用已有 store 时调用 `reload_if_changed()` 感知 CLI 外部写入。 |
| `petcore/ui/app.py` | +54 / −0（Phase 2 +12） | `_check_external_config()` 复用既有 2s 定时器检测 `api_store.reload_if_changed()` 并清空 `account` 余额缓存（设置窗打开时延后）。 |
| `petcore/cli.py` | +55 / −6（Phase 2 +24） | `_first_positional` 路由新增 `persona`/`todo`/`memory`/`meme`/`api-service`/`pets`。 |
| `petcore/ctl/common.py` | 249 行（Phase 2 +9） | `emit()` 自动将 Windows 终端/管道 `sys.stdout` 重配为 UTF-8；`load_all_characters()` 固定 `frameseq_mode="off"` 消除传递导入 `PySide6`。 |
| `petcore/ctl/surface.py` | 483 行（Phase 2 +134） | 6 域由 `planned_domains` 升为 `available`（共 13 域）；修正 `paths.memory_dir` 为 `interop/memory`、补 `meme_overrides` 与 `ai status` 5 域摘要。 |
| `petcore/settings_schema.py` | +43 / −1（Phase 2 +3） | `todo_items` 增加 `managed_by="petcore todo"`，补充 `ai_persona`/`ai_service` 的 `value_hint`。 |
| `petcore/ui/settings/manual_content.py` | +96 / −19（Phase 2 +14） | `AI_PROMPT_TEMPLATE` 补充 6 个 Phase 2 命令族与安全说明。 |
| `tests/test_petcore_config_reload.py` | +42 / −0 | 新增 `test_host_reloads_api_store_and_defers_while_settings_open` 回归。 |
| `tests/test_petcore_manual_page.py` | +20 / −1（Phase 2 +12） | 断言导出的 `ai-surface.json` 含全部 Phase 1 + Phase 2 域。 |
| `petcore/AGENTS.md` / `docs/PETCORE-AI-INTERFACE.md` / `docs/PETCORE-LOG*.md` / `docs/INDEX.md` | 同步更新 | 补充 Phase 2 契约红线、追加 `L209` 日志与索引并登记本报告。 |

---

## 三、性能分析

**方法（可复现）**：`.venv\Scripts\python.exe <artifact_dir>/scratch/bench_phase2.py`（环境：Windows 11 `10.0.26200` / Python `3.12.10` / 16 逻辑核）。

| 指标 | 实测 | 归属（热路径 / 新增 / 既有） |
|---|---|---|
| `ApiStore.reload_if_changed()`（无外部变更稳态命中，N=500） | 中位 **0.0046 ms**，P95 **0.0059 ms** | 新增路径（复用既有 2s 定时器） |
| `TodoStore.reload_if_changed()`（无外部变更稳态命中，N=500） | 中位 **0.0043 ms**，P95 **0.0074 ms** | 新增路径（复用既有 15s 提醒轮询与开面板） |
| `PersonaStore.load_all()`（22 张内置+用户卡，N=100） | 中位 **3.0841 ms**，P95 **5.9737 ms** | 既有路径下沉共享（`ai.chat` 按文件签名缓存） |
| `meme_images.catalog()`（120 张图 + manifest + sidecar 合并，N=200） | 中位 **1.8350 ms**，P95 **3.6364 ms** | 既有路径扩展（`ai.chat` 按文件签名缓存） |
| 独立子进程 `petcore ai surface`（N=5） | 中位 **260.1 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 独立子进程 `petcore persona list`（N=5） | 中位 **222.3 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 独立子进程 `petcore todo list`（N=5） | 中位 **194.9 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 独立子进程 `petcore memory stats`（N=5） | 中位 **196.0 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 独立子进程 `petcore meme list`（N=5） | 中位 **193.8 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 独立子进程 `petcore api-service list`（N=5，含只读 keyring 探针） | 中位 **372.9 ms**（`PySide6` 加载模块：**0**） | 新增 CLI（外部按需） |
| 独立子进程 `petcore pets list`（N=5，优化前后对照） | 优化前 **493.5 ms / 19 Qt 模块** → 优化后 **214.6 ms / 0 Qt 模块** | 新增 CLI（`frameseq_mode="off"` 消除传递 Qt 导入） |

**逐条回答**：
1. **稳态开销**：主应用每 2s 多 1 次 `api.json` `stat()`（**0.0046 ms**，约 0.0002% 单核占比）；`reminder.todo` 每 15s 每活跃宠多 1 次 `todo-slot-N-v2.json` `stat()`（**0.0043 ms**）；人格卡与表情包仅在发起 AI 对话时做文件 `stat()` 命中缓存。
2. **新增路径成本与触发频率**：全部 CLI 命令仅在外部 AI/脚本显式触发时以短命子进程执行（194–373 ms），运行期严格 0 个 `PySide6` 模块加载，执行完即释放全部内存。
3. **新的系统调用 / 网络 / 磁盘 / 线程**：**0 新增网络调用、0 新增常驻线程、0 新增定时器**；未发生外部修改时稳态写盘次数为 **0**。
4. **内存增长**：`ApiStore` 与 `TodoStore` 仅增加一个 2 元整数签名元组 `(st_mtime_ns, st_size)`，内存增量为常量级（<1 KB）。

---

## 四、实机运行记录

**环境**：本机真实 Windows 11 桌面环境（取消 `QT_QPA_PLATFORM=offscreen`，实测 `QApplication.platformName() == "windows"`），运行 `.venv\Scripts\python.exe <artifact_dir>/scratch/real_machine_verify_phase2.py`，在隔离临时根目录 `petcore_p2_real_*` 启动真实 `CoreHost` + `PetManager` + 全部内置特性 + 真实 2s `QTimer`（`start_config_watch()`），通过真实外部子进程 `python -m petcore ... --out` 逐项验证：

1. **全域自发现**：`petcore ai surface` 返回全部 **13 个可用域**（`ai`, `settings`, `catalog`, `anim-groups`, `menu`, `persona`, `todo`, `memory`, `meme`, `api-service`, `pets`, `mods`, `autostart`）。
2. **人格卡新建 + 激活热重载**：外部子进程执行 `persona create --id real_verify_card --activate`，真实 2s 定时器在 **1.508 s** 内自动将运行中 `CoreHost.config.get("ai_persona")` 切换为 `"real_verify_card"`。
3. **待办 v2 与提醒预览**：外部子进程执行 `todo add "实机验证喝水" --kind daily --time 15:30` 与 `todo next`，成功生成 `todo-slot-0-v2.json` 并返回下一次提前提醒 `2026-12-10T15:25`（到期 `15:30`）。
4. **长期记忆密钥拦截与即时可见**：`memory add "我的秘钥是 sk-1234567890abcdef"` 返回退出码 `1` 并报错拒收；正常写入 `"实机测试：主人喜欢蓝莓拿铁"` 后，运行中 `CoreHost.memory.entries()` 无需重启即直接读出该条目。
5. **随包表情包只读保护 + 侧边覆盖**：对默认随包目录 `assets/big_blue_fat_fish` 中的 `big_blue_fat_fish.jpg` 执行 `meme set-meta --caption "实机侧边标签" --tags realtest`，确认写出 `<tmp>/meme-overrides.json`、`assets/big_blue_fat_fish` 未新增 `meme-manifest.json`，且 `meme_images.catalog()` 立即返回 `"实机侧边标签"`。
6. **API 规格凭据拦截与 2s 热重载**：向 `api-service upsert` 传入含 `api_key` 的 JSON 返回退出码 `1` 拒收；执行 `api-service upsert real-ollama --preset ollama --model qwen2.5:7b` 后，真实 Qt 事件循环 2s 定时器在下一拍（**0.005 s** 命中）自动将 `real-ollama`（`model="qwen2.5:7b"`, `has_key=false`）重载进 `CoreHost.api_store`。
7. **多宠视图与运行状态汇总**：`pets info --slot 0` 与 `ai status` 准确汇总 `todo_active=1`、`memory_active=1`、`api_count=3`、`persona_user_count=1`。
8. **无法自动验证的边界说明**：本机无 macOS/Linux 真机环境，亦未在本批重建 PyInstaller `--windowed` 冻结 `.exe`（CLI `--out` 文件输出与 Windows UTF-8 stdout 重配已在真实子进程验证）。

---

## 五、测试与门禁

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `.venv\Scripts\python.exe -m ruff check petcore tests examples/petcore-mods/ai.chat/host examples/petcore-mods/reminder.todo/host` | **PASS**（All checks passed!） |
| 空白/换行检查 | `git diff --check petcore tests examples` | **PASS**（exit 0） |
| Phase 2 聚焦与相关域 | `pytest tests/test_petcore_{phase2_ctl_cli,ai_ctl_cli,animation_groups,menu_cli,ai_persona,ai_mod,todo,todo_runtime,meme_images,interop_memory,memory_service,api,api_presets,settings_cli,config_reload,manual_page,architecture}.py -q` | **251 passed** |
| 8 核并发压力 3× 复跑 | 8 后台 CPU worker + 3× `pytest`（8 个受影响重载/CLI/mod 测试文件） | **3/3 PASS**（每遍 107 passed：4.90s / 5.07s / 4.90s） |
| 全量 petcore + 报告纪律 | `pytest tests/test_petcore_*.py tests/test_pr_report_discipline.py -q` | **3901 passed, 4 skipped**（仅 4 例与 L206 相同的既有失败：`test_petcore_net.py` 1 例 + 离屏 GDI 3 例，0 回归） |
| 终态文档与架构门 | `pytest tests/test_petcore_docs.py tests/test_pr_report_discipline.py tests/test_petcore_architecture.py -q` | 终态复跑通过（见执行记录） |
