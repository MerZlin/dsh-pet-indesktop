"""使用手册的静态文案（随包 import，不依赖 docs/ 目录）。"""

from __future__ import annotations

FAQ_SECTIONS: tuple[tuple[str, str], ...] = (
    (
        "API 返回 401 / 403",
        "服务端拒绝了凭据。先到「设置 → API 与账户」确认服务、模型和 Key 都已填写；"
        "Key 只存系统钥匙串，换机器/重装后要重新填。401 通常是 Key 无效，"
        "403 通常是 Key 没有该模型权限或账户被限制。",
    ),
    (
        "API 返回 429",
        "请求太频繁或额度用完。等一会儿再试，或在服务商后台看余额/限流；"
        "也可以在「AI 对话 → 模型」里换一个模型。桌宠不会自动无限重试。",
    ),
    (
        "timeout / network / tls",
        "先确认这台机器能打开服务商网页。开了 VPN/代理时，代理可能只放行浏览器；"
        "「设置 → API 与账户」里可以测试连通性。TLS 错误常见于公司网络替换证书，"
        "换网络或让管理员放行。",
    ),
    (
        "protocol / internal / 空回答",
        "服务返回了无法识别的格式，通常不是网络问题。检查模型名是否写错、"
        "服务类型是否选错；工具调用被剥离后没有正文时会显示「回答不完整」，"
        "换模型或关掉工具调用再试。",
    ),
    (
        "怎么配置和申请 API",
        "打开「设置 → API 与账户」→「服务」：先选一个服务（如 DeepSeek/OpenAI 兼容），"
        "点该行的「申请地址」在浏览器注册并创建 API Key；回到设置页填模型名，"
        "把 Key 粘贴到「API Key」并保存（只进系统钥匙串，不写 config.json）。"
        "保存后点「测试连接」，成功再去「AI 对话 → 模型」确认模型名。"
        "没有 Key 时可以先不配，桌宠的动画/灵动岛/本地功能仍可用。",
    ),
    (
        "没有选择服务 / 没有配置 Key",
        "AI 功能需要先选一个服务并填 Key。打开「设置 → API 与账户」，"
        "按页面上的「申请地址」注册，把 Key 粘贴进去保存；不要写进 config.json。",
    ),
    (
        "有气泡但没有声音",
        "检查「设置 → 语音」的语音服务、音色和音量；Edge 语音需要联网。"
        "如果手动选了输出设备后设备被拔掉，桌宠会静音而不会偷偷回退默认设备；"
        "把输出设备改回「跟随系统」再试。",
    ),
    (
        "桌宠不动 / 一直是待机",
        "先看「互动与物理 → 动画」：动作权重是否全为 0、是否关了「随机动作总开关」、"
        "是否开了「工作时只播工作动画」而当前角色没有 work 素材。"
        "再检查是否开了「不自动移动」或「锁定位置」。",
    ),
    (
        "CPU 占用高",
        "打开「闲置降帧」（默认开），确认没有一直按住键盘控制、没有拖拽/甩飞卡住。"
        "自定义角色如果 webm 很大，首跑会后台转帧序列，等它完成再观察。"
        "仍高时用 `petcore --check --out check.json` 记录环境和角色信息再反馈。",
    ),
    (
        "全屏时桌宠/灵动岛不隐藏",
        "「外观与交互 → 自动隐藏」控制桌宠，「灵动岛 → 全屏时隐藏」控制岛；"
        "两者默认不同。任务管理器、UWP 和短暂焦点切换不算全屏，需要连续两拍确认；"
        "如果游戏用无边框窗口，可能被系统报告成普通窗口。",
    ),
    (
        "灵动岛不显示或点不动",
        "确认「灵动岛」总开关已开、没有停靠成细条。细条状态要点一下/悬停滑出；"
        "岛被拖到屏幕外时用「设置 → 外观与交互 → 灵动岛 → 回到主屏」。",
    ),
    (
        "角色包导入失败",
        "角色包必须有 `videos/`，里面至少一个 `.webm`、`.gif` 或 `.webp`；"
        "WebP 精灵表还要有 `manifest.json` 的 `clips` 或同名 `.json` 边车。"
        "报错会点名缺哪个字段。导入 aboutme-pets 时选单角色目录（含 manifest.json）。",
    ),
    (
        "WebP 不加载 / 精灵表不动",
        "确认 Qt 的 WebP 插件随包（`--check` 的 `backends` 应出现 `webp`/`sheet`）。"
        "精灵表要写清 FrameWidth/FrameHeight/Columns/Rows/FrameCount/FPS；"
        "单文件动图 WebP 支持播放，但 Qt 不支持随机跳帧，键盘控制会退回整段循环。",
    ),
    (
        "GitHub 下载慢 / 检查更新或资源包超时",
        "Core 更新包、官方资源与 DLC、aboutme 角色包均托管在 GitHub。"
        "如果直连较慢或经常超时，推荐下载免费开源工具 Watt Toolkit（原 Steam++，官网 https://steampp.net/ ）："
        "打开后进入左侧「网络加速」→ 勾选「GitHub」→ 点击「一键加速」即可显著改善访问与下载速度；"
        "也可以在「设置 → 常规 → 下载镜像」里切换公益加速镜像或 jsDelivr 分片。",
    ),
    (
        "删除后还能恢复吗",
        "AI 对话的会话删除会先进回收站，默认保留 30 天；"
        "回收站里可以恢复或永久删除。永久删除/清空回收站会再确认一次。",
    ),
)

WIKI_SECTIONS: tuple[tuple[str, str], ...] = (
    (
        "第一次启动",
        "启动后桌宠出现在主屏右下角。左键拖动、单击互动、右键打开菜单；"
        "托盘图标可以显示/隐藏、打开设置、退出。设置窗是非模态的，可以边看边拖桌宠。",
    ),
    (
        "右键菜单",
        "「播放动画」按分类选动作；「切换角色」切换素材；「大小」调比例；"
        "「桌宠控制 → 设置状态」可以持续工作、睡觉或吃饭，选择「恢复自动」结束。移动开关在「移动与位置」中。"
        "「设置」进入完整设置页。菜单项可以在「设置 → 菜单」里隐藏/排序。",
    ),
    (
        "角色与动画",
        "角色素材放在 `assets/characters/<id>/videos/`（随包）或 `<数据目录>/mods/character.<id>/`。"
        "支持 webm、gif、webp 单文件与 WebP 精灵表；动画目录名决定语义"
        "（idle/turn/move/click/drag/work/events）。自定义角色如果左右反了，"
        "到「设置 → 外观与交互 → 动画朝向」把默认朝向改成「朝右」。",
    ),
    (
        "灵动岛",
        "在右键「桌宠控制 → 窗口与显示 → 灵动岛」或设置里开启。胶囊显示时间/指标/最近消息；"
        "点击展开卡片，卡片里有设置、显隐桌宠、快捷动作。可以拖到屏幕边缘停靠成细条，"
        "悬停滑出。全屏隐藏是独立开关。",
    ),
    (
        "AI 对话",
        "右键「AI 对话」或快捷键打开。桌面版是双栏，手机版是单栏 + 会话抽屉 + 底部视图切换；"
        "标题栏齿轮直接跳到「AI 对话 → 对话窗外观」。输入框支持附件、语音、"
        "Enter 发送、Shift+Enter 换行；回答可以复制。DSH/QQ/扩展视图在标题栏或手机版底部切换。",
    ),
    (
        "快捷键与开机自启",
        "「设置 → 外观与交互 → 交互」有显示/隐藏、键盘控制快捷键；"
        "AI 对话/看看屏幕/截图提问在「AI 快捷键」区域。快捷键至少带一个修饰键；"
        "注册失败会在设置行/气泡提示。开机自启是全局设置，影响所有桌宠。",
    ),
    (
        "多宠",
        "「设置 → 多宠」可以生成子宠、收回选中/全部。子宠继承主宠设置，但位置/角色/朝向独立；"
        "碰撞开启时它们会互相推开。同一时刻只有一只宠接受键盘控制。",
    ),
    (
        "回收站与数据",
        "会话、角色、配置都在数据目录（`设置 → 关于与诊断 → 数据目录`）。"
        "删除会话先进回收站；配置文件是 `config.json` 与 `config-pet-N.json`。"
        "迁移/备份前先退出桌宠，避免把正在写的文件复制走。",
    ),
    (
        "扩展与素材包",
        "「扩展管理」里安装/停用/卸载扩展；「资源与 DLC」下载素材包、本地模型与官方扩展。"
        "第三方扩展默认不允许，需在设置里打开。卸载扩展不会删个人数据/配置/钥匙串。"
        "想零基础自制 Mod，可到「使用手册 → 给 AI 的提示词」按 Mod 类型复制前置提示词给 AI。",
    ),
    (
        "让 AI 帮你调设置、整理素材分组与菜单",
        "打开「设置 → 使用手册 → 给 AI 的提示词」，复制提示词给你的 AI。"
        "它可以用 `petcore ai surface` 发现全部公开接口，用 `petcore settings` 读写设置、"
        "用 `petcore catalog` / `petcore anim-groups` 自定义「播放动画」子菜单分类与别名、"
        "用 `petcore menu` 编排右键菜单（均支持 `--dry-run` 预览）；"
        "修改后自动热生效（设置窗打开时会延后）。",
    ),
)

ANIM_GROUPS_PROMPT_TEMPLATE = """你是这台电脑上「DSH 桌宠（petcore）」的素材分组助手。
请帮我整理角色「{character_name}」（character_id: `{character_id}`）的「播放动画」菜单分组（尤其是「随机动作」子菜单），**不要修改任何原始视频/WebP 文件名**。

## 运行环境
- 数据目录：{data_root}
- 目标角色：{character_id}
- 分组配置：{data_root}\\animation-groups.json（按角色保存，改完后下次右键「播放动画」立即生效）

## 请按以下步骤操作
（Windows 打包版请把 `petcore` 换成程序目录下的 `dsh-pet-core.exe`，并始终带 `--out` 读 JSON 结果。）
1. 查看该角色的全部动画与当前菜单路径：
   `petcore catalog animations --character "{character_id}" --root "{data_root}" --out "{data_root}\\catalog-anims.json"`
2. 查看当前分组配置与 schema：
   `petcore anim-groups get --character "{character_id}" --with-preview --root "{data_root}" --out "{data_root}\\anim-groups-cur.json"`
   `petcore anim-groups schema --root "{data_root}" --out "{data_root}\\anim-groups-schema.json"`
3. 先给我一份拟定的中文分组方案（分类名、包含哪些动作、可选别名），经我确认后再写入：
   - 批量整份写入（推荐）：把方案写进 JSON 文件，先 `validate` 再 `set --dry-run`，最后 `set`：
     `petcore anim-groups set --character "{character_id}" --file "{data_root}\\plan.json" --dry-run --root "{data_root}" --out "{data_root}\\plan-preview.json"`
     `petcore anim-groups set --character "{character_id}" --file "{data_root}\\plan.json" --root "{data_root}" --out "{data_root}\\plan-applied.json"`
   - 单步微调：`upsert-group` / `remove-group` / `set-alias` / `pin-group` / `set-category` / `reset`。
"""

AI_PROMPT_TEMPLATE = """你是这台 Windows 电脑上「DSH 桌宠（petcore）」的自定义配置助手。
请用中文和用户沟通，先查接口与 schema，再按用户确认的方案安全修改；不要猜键名、动画名或菜单项 ID。

## 运行环境
- 程序目录：{program_dir}
- 数据目录：{data_root}
- 主配置：{config_path}
- 子宠配置：{pet_config_path}
- 设置 schema：{schema_path}
- 控制面总清单：{ai_surface_path}
- 素材菜单分组：{anim_groups_path}

## 你可以用的公开控制面命令
（如果 `petcore` 不在 PATH，用程序目录里的 `dsh-pet-core.exe` 代替；Windows 打包版无控制台 stdout，请始终带 `--out <文件>` 读取结果。）

### 0. 自发现入口（先跑它拿到最新全量能力与路径）
- 查看全量公开接口与安全边界：
  `petcore ai surface --root "{data_root}" --out "{ai_surface_path}"`
- 查看运行摘要（活跃宠物/角色/菜单/分组状态）：
  `petcore ai status --root "{data_root}" --out "{data_root}\\ai-status.json"`

### 1. 通用偏好设置（`petcore settings`）
1. 列出全部设置：
   `petcore settings list --json --out "{data_root}\\settings-list.json" --root "{data_root}"`
2. 查看一个键（含类型/范围/枚举/复杂结构说明 `value_hint`）：
   `petcore settings describe <键> --root "{data_root}" --out "{data_root}\\settings-one.json"`
3. 读取当前值：
   `petcore settings get <键> --root "{data_root}" --out "{data_root}\\settings-value.json"`
4. 修改单键（支持 `--value-file <文件>` 与 `--dry-run` 预演）：
   `petcore settings set <键> <值> --root "{data_root}" --out "{data_root}\\settings-set.json"`
   - 越界会报错；确认用户接受后再加 `--force`（会被夹到合法范围）。
   - 状态键（active_pets/positions/rx/ry 等）只读；`menu_layout` 请改走 `petcore menu`。
5. 事务性批量修改多键（全校验通过才落盘，任一失败整批不写）：
   `petcore settings batch --file "{data_root}\\batch.json" --dry-run --root "{data_root}" --out "{data_root}\\batch-preview.json"`
6. 导出完整 schema：
   `petcore settings export "{schema_path}" --root "{data_root}"`

### 2. 角色、动画目录与自定义素材分组（`petcore catalog` / `petcore anim-groups`）
- 列出角色与动画（含策略与实际菜单路径）：
  `petcore catalog characters --root "{data_root}" --out "{data_root}\\catalog-chars.json"`
  `petcore catalog animations --root "{data_root}" --out "{data_root}\\catalog-anims.json"`
  `petcore catalog menu-preview --root "{data_root}" --out "{data_root}\\catalog-preview.json"`
- 自定义「播放动画」子菜单分组与显示别名（不改原始视频/WebP 文件名，下次右键即时生效）：
  `petcore anim-groups schema --root "{data_root}" --out "{data_root}\\anim-groups-schema.json"`
  `petcore anim-groups get --with-preview --root "{data_root}" --out "{data_root}\\anim-groups-cur.json"`
  `petcore anim-groups set --file "{data_root}\\plan.json" --dry-run --root "{data_root}" --out "{data_root}\\anim-groups-preview.json"`
  `petcore anim-groups upsert-group random eat --label "干饭时刻" --items "吃泡面,吃西瓜" --root "{data_root}" --out "{data_root}\\anim-groups-set.json"`
  `petcore anim-groups set-alias <原动画名> <显示别名> --root "{data_root}" --out "{data_root}\\anim-alias.json"`
  `petcore anim-groups reset --root "{data_root}" --out "{data_root}\\anim-reset.json"`

### 3. 右键菜单自定义编排（`petcore menu`）
- 查询全部可用菜单项（核心 + 已加载扩展）与内置图标名：
  `petcore menu items --root "{data_root}" --out "{data_root}\\menu-items.json"`
- 查看当前菜单布局：
  `petcore menu get --root "{data_root}" --out "{data_root}\\menu-cur.json"`
- 校验与原子编辑（均支持 `--dry-run`，默认保护 `modern_settings` 与 `quit` 不被隐藏）：
  `petcore menu add-submenu "常用动作" --icon sparkles --root "{data_root}" --out "{data_root}\\menu-op.json"`
  `petcore menu move <node_id> --parent <submenu_id> --root "{data_root}" --out "{data_root}\\menu-op.json"`
  `petcore menu rename <node_id> "<别名>" --root "{data_root}" --out "{data_root}\\menu-op.json"`
  `petcore menu set-visible <node_id> true|false --root "{data_root}" --out "{data_root}\\menu-op.json"`
  `petcore menu set --file "{data_root}\\menu.json" --dry-run --root "{data_root}" --out "{data_root}\\menu-preview.json"`
  `petcore menu reset --root "{data_root}" --out "{data_root}\\menu-reset.json"`

### 4. 人格卡、待办、长期记忆、表情包、API 规格与多宠视图（全域控制面）
- AI 人格卡（只写用户目录，绝不改随包内置预设）：
  `petcore persona list/get/create/update/delete/reset/activate --root "{data_root}" --out "{data_root}\\persona.json"`
- 按宠待办事项与定时提醒（`todo_items` 请改走本命令）：
  `petcore todo list/add/update/toggle/archive/delete/next --slot 0 --root "{data_root}" --out "{data_root}\\todo.json"`
- AI 长期记忆（按角色，严格拒收密钥，软删可恢复）：
  `petcore memory list/search/add/update/delete/restore/tidy/stats/export --root "{data_root}" --out "{data_root}\\memory.json"`
- 彩蛋/表情包打标（内置图库自动写侧边覆盖 `meme-overrides.json`，绝不改图片文件）：
  `petcore meme list/set-meta/batch-meta/remove-meta/validate --root "{data_root}" --out "{data_root}\\meme.json"`
- API 非密钥服务规格（`api.json`，严禁传入 API Key，仅报 `has_key`）：
  `petcore api-service presets/list/get/upsert/delete --root "{data_root}" --out "{data_root}\\api-service.json"`
- 多宠状态只读视图：
  `petcore pets list/info --root "{data_root}" --out "{data_root}\\pets.json"`

### 5. 其他已有 CLI
- 扩展管理：`petcore mods list/validate/enable/disable/install/remove/doctor --root "{data_root}"`
- 开机自启：`petcore autostart status|on|off --root "{data_root}"`

### 6. MCP 协议直连（可选，免敲命令）
- 支持 MCP 的客户端（Claude Desktop / Cursor / Antigravity 等）可直接挂载本地 stdio MCP 服务（零常驻端口）：
  - 启动服务：`petcore mcp --root "{data_root}"`（加 `--read-only` 可锁定为只读模式）
  - 查看可复制的客户端配置与全部工具清单：`petcore mcp --describe --root "{data_root}" --out "{data_root}\\mcp-describe.json"`

## 工作方式与安全红线
- 复杂 JSON 或中文台词一律先写临时 `.json`/文本文件再通过 `--file` / `--value-file` 传入，避免命令行转义出错。
- 先查（`surface`/`list`/`catalog`/`get`），再用一句话说明「改什么、影响什么」，复杂改动先跑 `--dry-run`，经用户确认后再正式写入。
- 改完后复读（`get` / `menu-preview`）确认实际生效值；`restart_required=true` 的键明确提醒重启生效；设置窗打开期间外部配置修改会延后到关闭后热生效。
- 严禁触碰或写入 API Key、B 站 Cookie、QQ Token 等任何凭据（它们只存系统钥匙串，必须由用户在设置页亲自填写）。
- 严禁重命名或修改角色素材目录内的原始动画文件；分组与别名一律走 `petcore anim-groups`。
- 用户问「为什么报错」时，先看「设置 → 使用手册 → 常见问题」里的错误分类，
  再结合 `--check --out check.json` 的真实输出，不要凭空猜。
"""
