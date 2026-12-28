# petcore 统一 AI 控制面接口规范（Phase 1 + Phase 2 全域）

> **目标**：把桌宠中「用户可调整、自定义、输入」的全部能力以统一、自描述、带锁、可干跑（`--dry-run`）、零 Qt、零后台端口的 JSON CLI 契约公开，让外部 AI（及后续薄封装 MCP Server）能够安全操作设置、素材/动画分组、右键菜单、AI 人格卡、待办、长期记忆、表情包元数据与 API 非密钥服务规格，无需修改源码或重命名原始素材文件。

---

## 1. 设计原则与硬红线

1. **统一自发现入口**：AI 只需先执行 `petcore ai surface`，即可获得全部可用域、子命令、参数格式、数据路径、热重载口径与只读红线。
2. **零 Qt / 零网络 / 零后台端口**：`petcore/ctl/` 与 `petcore/storage/` 严格零 Qt、零网络库（由 `tests/test_petcore_architecture.py` AST 守卫）；不启动后台服务，不执行任何第三方扩展源码。
3. **跨平台与无控制台兼容**：
   - Windows 打包版（PyInstaller `--windowed`）没有控制台 `stdout`，所有命令均支持 `--out <file>` 写出完整 UTF-8 JSON 结果；
   - 所有复杂 JSON / 中文列表写入支持 `--file <path>`（或 `--value-file <path>`），彻底规避 Windows 命令行引号与编码转义问题；
   - 所有写入均支持 `--dry-run`（完整校验并返回预览结果，不写盘）。
4. **并发与原子写入**：
   - `config.json`、`config-pet-N.json`、`animation-groups.json`、`personas/*.json`、`todo-slot-N-v2.json`、`card.json`、`meme-overrides.json`/`meme-manifest.json`、`api.json` 写入全部经 `config_write_lock(root)` + 临时文件 + Windows 退避 `os.replace`；
   - 坏文件一次性隔离为 `.bak` 或保留原文件与内存值，优雅退回默认行为。
5. **只读红线（绝不开放给 CLI 写入）**：
   - **系统钥匙串凭据**：API Key、B 站 `SESSDATA`、QQ Token 等绝不经 CLI 读写或回显；`api-service` 与 `memory` 对疑似密钥字段/正文直接拒绝，仅返回布尔值 `has_key`；
   - **运行态窗口/几何状态**：`active_pets`、`positions`、`rx`/`ry`/`body_rx`/`body_ry`/`pos_x`/`pos_y`/`island_x`/`island_y` 保持只读；
   - **随包原始资产目录**：绝不重命名或覆盖角色视频/WebP 文件、随包 `persona_presets/*.json` 或随包 `assets/big_blue_fat_fish/`；用户自定义分别落盘在 `animation-groups.json`、`feature-data/ai.chat/personas/` 与 `meme-overrides.json`。

---

## 2. Phase 1 公开命令总览

### 2.1 自发现入口：`petcore ai`
- `petcore ai surface [--domain <name>] [--out <file>]` — 机器可读能力清单（`schema: 1`）。
- `petcore ai paths [--out <file>]` — 打印数据根与全部关键配置文件/目录路径。
- `petcore ai status [--out <file>]` — 活跃宠物 slot、角色数、菜单与素材分组自定义摘要。
- `petcore ai export [path] [--out <file>]` — 导出 `<data_root>/ai-surface.json`。

### 2.2 角色与动画目录：`petcore catalog`
- `petcore catalog characters [--out <file>]` — 列出全部已安装角色（内置 + mod）、别名、动画数、活跃 slot、是否已配自定义分组。
- `petcore catalog animations [--character <id> | --slot <N>] [--category <cat>] [--query <text>] [--out <file>]` — 列出角色完整动画清单，含 `name`、`display_label`、`graph`、`category`、`menu_category`、`auto_allowed`、`manual_allowed`、`effective_menu_paths`。
- `petcore catalog menu-preview [--character <id> | --slot <N>] [--out <file>]` — 返回与右键「播放动画」100% 同源的最终解析树。

### 2.3 素材/动画菜单分组与别名：`petcore anim-groups`
- **存储**：`<data_root>/animation-groups.json`（按 `character_id` 全局存储，同角色多宠共享；右键展开时按 `(mtime_ns, size)` 懒读，即时生效、稳态 0 轮询开销）。
- **核心 Schema（`schema_version: 1`）**：
  ```json
  {
    "schema_version": 1,
    "characters": {
      "shenshen": {
        "aliases": { "三球抛接": "杂耍抛球" },
        "category_order": ["random", "idle", "turn", "move"],
        "category_labels": { "random": "日常随机动作" },
        "hidden_categories": [],
        "pinned_groups": [
          { "id": "favorites", "label": "常用收藏", "items": ["三球抛接"] }
        ],
        "categories": {
          "random": {
            "mode": "custom",
            "ungrouped": "other",
            "ungrouped_label": "未分类",
            "groups": [
              {
                "id": "eat",
                "label": "干饭时刻",
                "items": ["中秋赏月吃月饼"],
                "match_prefixes": ["吃", "喝"],
                "match_keywords": ["月饼"]
              }
            ]
          }
        }
      }
    }
  }
  ```
- **支持的模式**：
  - `mode`：`auto`（与原默认逻辑完全一致）、`flat`（强制平铺）、`prefix`（可调阈值/最小成员数的前缀分组）、`custom`（自定义子分组 + 可选前缀/关键词吸收）。
  - `ungrouped`（`custom` 模式剩余项去向）：`other`（收入尾部子菜单）、`flat`（平铺）、`auto_prefix`（对剩余项跑前缀分组）、`hide`（仅在菜单隐藏，不影响自动行为）。
- **策略优先级**：`AnimationPolicy.manual_allowed`（`anim_blocked`）始终先于分组过滤，禁用动画绝不会被自定义分组或置顶分组绕过。
- **子命令**：`get` / `schema` / `validate` / `set` / `set-category` / `upsert-group` / `remove-group` / `set-alias` / `pin-group` / `unpin-group` / `set-category-meta` / `set-category-order` / `export` / `import` / `reset`。

### 2.4 右键菜单编排：`petcore menu`
- **存储**：`config.json::menu_layout`（写入经目录锁 + `validate_menu_layout()` 校验；运行中应用 2 秒内自动热重载并刷新托盘）。
- **运行期扩展发现**：`CoreHost.reload_menu()` 在已注册菜单集合变化时自动写出只读快照 `<data_root>/menu-catalog.json`（签名未变不写盘），`petcore menu items` 合并核心静态真值 + 快照扩展项 + 合法内置图标集 `BUILTIN_ICON_NAMES`。
- **安全保护**：默认拒绝删除或隐藏 `modern_settings` 与 `quit`（确需操作必须显式传 `--allow-hide-system`）；拒绝子菜单嵌套 > 1 层与重复 `action id`；删除非空子菜单默认将其子动作安全放回顶层（`--no-evacuate` 可关闭）。
- **子命令**：`items` / `get` / `validate` / `set` / `set-visible` / `rename` / `set-icon` / `add-submenu` / `add-separator` / `remove-node` / `move` / `reset`。

### 2.5 设置接口增强：`petcore settings`
- `settings_schema.py` 为复杂 list/dict 键补充 `value_hint`，为 `menu_layout`/`menu_hidden`/`menu_order` 补充 `managed_by: "petcore menu"`，为 `todo_items` 补充 `managed_by: "petcore todo"`。
- `settings set` 支持 `--value-file <path>` 与 `--dry-run`。
- 新增 `settings batch (--file <json> | --payload <json>) [--slot <N>] [--force] [--dry-run]`：全量预校验通过后单次持锁写入，任一键失败整批拒绝不落盘。

---

## 3. Phase 2 全域公开命令总览

以下 6 个用户自定义域已沿用同一套 `petcore/ctl/` 协议底座全部上线（与 `mods` / `autostart` 共同构成 13 域完整控制面，运行期加载 `PySide6` 模块数均为 **0**）：

### 3.1 AI 人格卡：`petcore persona`
- **存储**：只写 `<data_root>/feature-data/ai.chat/personas/<id>.json`（共享底层 `petcore/storage/personas.py`）；随包只读 `persona_presets/*.json` 永不修改，同 `id` 用户文件自动覆盖，`reset` 删用户文件即还原。
- **热重载**：`ai.chat` 按目录与单文件 `(name, mtime_ns, size)` 缓存，下一轮对话即时生效；`activate` 经 2s 配置监听热切换 `ai_persona`。
- **子命令**：`list` / `get` / `create`（拒绝保留名 `custom` 与重复 id）/ `update` / `delete`（拒绝删纯内置预设）/ `reset` / `activate`。

### 3.2 按宠待办事项：`petcore todo`
- **存储**：`<data_root>/feature-data/reminder.todo/todo-slot-<N>-v2.json`（共享底层 `petcore/storage/todos.py`，复用 v2 schema 校验与 legacy v1 备份）。只读命令与 `--dry-run` 绝不提前物化 v2 文件。
- **热重载**：`TodoStore.reload_if_changed()` 按 `(mtime_ns, size)` 增量刷新，`reminder.todo` 在 15s 提醒轮询与打开面板时自动感知外部写入。
- **子命令**：`list` / `add`（`none|once|daily`、`YYYY-MM-DD`、`HH:MM`）/ `update`（修改定时自动清 `marks`）/ `toggle` / `archive [--unarchive]` / `delete` / `next`。

### 3.3 AI 长期记忆：`petcore memory`
- **存储**：`<data_root>/interop/memory/<character>/card.json`（直接复用 `petcore/interop/memory.py::MemoryStore`）。
- **安全与热重载**：`add`/`update` 写入前以 `_SECRET_RE` 硬拒收疑似 API Key/Token/长十六进制串；`search` 纯只读不递增 `recall_count`；`delete` 对本地条目软删除（归档并标 `superseded_by="deleted"`，可 `restore`），对外部只读镜像条目自动走静音 `mute_external`；`MemoryStore` 每次检索直读盘面，即时生效。
- **子命令**：`list` / `search` / `add` / `update` / `delete` / `restore` / `tidy` / `stats` / `export`。

### 3.4 彩蛋/表情包元数据：`petcore meme`
- **存储**：自定义目录（`easter_egg_image_dir`）写 `<dir>/meme-manifest.json`；随包只读目录（默认 `assets/big_blue_fat_fish`）强制写用户侧边覆盖文件 `<data_root>/meme-overrides.json`，绝不向随包目录写盘，也绝不创建/改名/删改任何图片文件。
- **热重载**：`ai.chat` 表情包目录缓存键纳入 `meme-manifest.json` 与 `meme-overrides.json` 的 `(mtime_ns, size)`，下一轮对话即时生效。
- **子命令**：`list` / `set-meta` / `batch-meta` / `remove-meta` / `validate`。

### 3.5 API 非密钥服务规格：`petcore api-service`
- **存储**：`<data_root>/api.json`（直接复用 `petcore/api/{store,spec,presets}.py` 与 `config_write_lock`）。
- **安全与热重载**：入口显式拦截 `api_key`/`token`/`secret`/`password`/`authorization`/`cookie`/`sessdata` 等凭据字段，叠加 `ApiService.validate()`（HTTPS/回环白名单 + `SECRET_HEADERS` 拦截）；输出只报布尔值 `has_key`（只读探针钥匙串）；`ApiStore.reload_if_changed()` 已接入 `CoreHost` 既有 2s 定时器（零新线程、零新定时器），变更后自动重载并清空余额缓存（设置窗打开期间延后）。
- **子命令**：`presets` / `list` / `get` / `upsert` / `delete`。

### 3.6 多宠只读视图：`petcore pets`
- **能力**：只读聚合活跃与历史 slot 的角色、别名、缩放、位置锁、人格、待办计数、素材分组与记忆统计（窗口生命周期仍由 GUI 主进程维护）。
- **子命令**：`list [--include-inactive]` / `info [--slot <N>]`。

---

## 4. Phase 3 可视化编辑器与薄封装 stdio MCP Server（已上线）

### 4.1 Phase 3A：设置页可视化拖拽素材分组编辑器
- **入口**：`设置 → 菜单 → 播放动画 → 素材菜单分组 → 整理素材分组…`（实现于 `petcore/ui/settings/anim_groups_editor.py`）。
- **真值一致**：与 `petcore anim-groups` 共用 `petcore.engine.animation_groups` 与 `petcore.storage.animation_groups`（`<data_root>/animation-groups.json`），绝不修改原始动画文件，也不新增 `config.json` 键；支持拖拽归组/排序、一键从默认前缀生成自定义分组、前缀/关键词自动匹配规则、显示别名、跨分类置顶收藏与实时预览。

### 4.2 Phase 3B：薄封装 stdio MCP Server（`petcore mcp`）
- **实现**：`petcore/ctl/mcp_server.py`（纯标准库 JSON-RPC 2.0 over stdio，零 Qt、零网络、零常驻监听端口、零重复业务逻辑）。
- **工具与资源**：自动从 `surface.domain_specs()` 派生 13 个域工具（`petcore_ai` / `petcore_settings` / `petcore_catalog` / `petcore_anim_groups` / `petcore_menu` / `petcore_persona` / `petcore_todo` / `petcore_memory` / `petcore_meme` / `petcore_api_service` / `petcore_pets` / `petcore_mods` / `petcore_autostart`），暴露 4 个只读 JSON 资源（`petcore://ai/surface`、`petcore://ai/paths`、`petcore://ai/status`、`petcore://settings/schema`）。
- **命令**：
  - `petcore mcp [--root <dir>] [--read-only]`：进入 MCP stdio 服务循环（冻结版 `dsh-pet-core.exe mcp` 经 Windows 实机验证亦原生支持管道直连，无需本机安装 Python）；`--read-only` 锁定全只读模式并拒绝一切写操作。
  - `petcore mcp --describe [--root <dir>] [--read-only] [--out <file>]`：输出工具清单、资源列表与可直接粘贴进 Claude Desktop / Cursor / Antigravity 的 `mcpServers` 客户端配置片段。
- **状态**：`petcore ai surface` 现已覆盖全部 **14 个可用域**，`planned_domains` 为空。
