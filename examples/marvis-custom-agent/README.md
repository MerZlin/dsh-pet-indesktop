# Marvis 自定义 Agent 联动示例

把本机 **Marvis 助手**接进桌宠的「Agent 联动」：桌宠只读监听一个 JSONL 事件文件，
Marvis 侧在开工/干活/收工/出错时往里追加一行。**不改桌宠源码**，走 `config.json` 的
`agent_link.custom_agents` 自定义通道（协议见
[`docs/AGENT_LINK_PROTOCOL.md`](../../docs/AGENT_LINK_PROTOCOL.md) 的 §2 与 §4）。

> 基线：4.5.0。本文的键名对齐当时的 `pet/config.py`（`agent_link` 清洗器）与
> `pet/agent_link`（六态词汇），四条一致性由 `tests/test_examples_static_checks.py` 守着。

## 为什么走自定义通道

Marvis 是本地 AI 助手（核心在云端），本地组件没有公开的对话 API，也没有 hook 机制、
没有 transcript / SQLite 事件源，所以桌宠内置的四条通道（DSH 插件、Claude Code hooks、
Cursor transcript、OpenCode 直读）都用不上。但它能执行任意命令 —— 只要按统一协议把状态
追加写进一个文件，桌宠就能读到。

## 文件说明

| 文件 | 作用 |
|---|---|
| `agent_link.config.json` | 要合并进 `config.json` 的 `agent_link` 配置片段 |
| `push_marvis_event.py` | 事件推送脚本（零第三方依赖，追加写 JSONL，UTF-8） |

## 配置步骤

### 1. 找到桌宠的配置目录

打包版的目录名带变体后缀，源码运行的没有后缀：

| 运行形态 | 配置目录 |
|---|---|
| 打包版（WebM + Chat 变体） | `%APPDATA%\dsh-pet-standalone-webm-chat` |
| 打包版（其它变体） | `%APPDATA%\dsh-pet-standalone-<变体>` |
| 源码运行 | `%APPDATA%\dsh-pet-standalone` |

`%APPDATA%` 是 **cmd / PowerShell / 资源管理器** 的变量写法，不是 JSON 里的路径写法。
想看它展开成什么：

- cmd：`echo %APPDATA%` → 例如 `C:\Users\<你>\AppData\Roaming`
- PowerShell：`echo $env:APPDATA`
- 资源管理器：地址栏直接粘 `%APPDATA%` 回车

`config.json` 就放在这个目录下（每宠档案 `config-slot-N.json` 里不写全局联动键，
不要往那边合并）。

### 2. 合并配置片段

把 `agent_link.config.json` 里的 `agent_link` 块并进 `config.json`；已经有 `agent_link`
块的话，只并两个键：`marvis` 与 `custom_agents`。

**写 `path` 时只认 `~`，不认 `%VAR%`。** 桌宠对自定义 Agent 路径只做 `~` 展开
（`Path(events_path).expanduser()`），`%APPDATA%` 会被当成一个普通的目录名 —— 结果是
桌宠去 tail 一个不存在的相对路径，现象就是「开关打开了但一直没反应」。请写成：

```json
{
  "key": "marvis",
  "name": "Marvis",
  "path": "~/AppData/Roaming/dsh-pet-standalone-webm-chat/agent-events/marvis.jsonl"
}
```

`~` 就是你的用户目录（`C:\Users\<你>`），所以这一行展开后与
`%APPDATA%\dsh-pet-standalone-webm-chat\agent-events\marvis.jsonl` 是同一个文件。
换变体就改中间那段目录名；想放别处也可以，只要 Marvis 侧写的是同一个文件。

### 3. 打开开关

`marvis` 这个布尔键是**这条自定义通道的开关**，缺省 `false`。`custom_agents` 里声明
条目只是「让桌宠认识这个通道」，真正开监听要靠 `"marvis": true`，等价的操作是运行时
在右键菜单「Agent 联动 → 自定义联动 Agent → Marvis」里勾选。

### 4. 重启桌宠

`custom_agents` 的增删改都需要重启才生效（运行中改配置不会重新加载监视器）。

### 5. 让 Marvis 侧推事件

```powershell
python push_marvis_event.py --state thinking --tool web_search   # 开工
python push_marvis_event.py --event PreToolUse --tool bash       # 干活中
python push_marvis_event.py --state idle                         # 收工
python push_marvis_event.py --state error                        # 出错
```

脚本不带 `--path` 时按**真实环境变量** `APPDATA` 推默认路径
（`%APPDATA%\dsh-pet-standalone-webm-chat\agent-events\marvis.jsonl`）—— 在脚本侧
`%APPDATA%` 这个说法是成立的，因为它读的是环境变量，不是 JSON 字符串。换变体或换目录时
用 `--path` 指到第 2 步配置里的同一个文件即可。

也可以在 Marvis 的本地钩子 / 插件里直接按协议追加写同一个文件，格式见协议 §2.2。

## 验证

- 桌宠日志出现 `Agent 监视器 [marvis] 已启动 (<事件文件路径>)`；路径打出来的是展开后的
  绝对路径，可以直接拿去核对是不是你以为的那个文件
- 推送 `working` / `idle` 后桌宠出现「开始干活」「干完活啦」气泡（监视器 1.5 秒一轮，
  最多等两秒）
- 事件文件每行都是合法 JSON、UTF-8 编码

## 注意事项

- 事件文件只用追加写（append）；连续相同状态不要重复落盘（重复行会占住换帧节流位）
- 只写状态 / 事件名 / 工具名元数据；不要写对话正文、命令全文、文件内容
- 状态词表固定六个：`idle` `thinking` `working` `attention` `error` `sleeping`
- 不想直接给 `state` 时可以用事件名，桌宠按内置映射归一：`UserPromptSubmit`→thinking、
  `PreToolUse`/`PostToolUse`→working、`Stop`/`SubagentStop`→attention、
  `PostToolUseFailure`/`StopFailure`→error、`SessionStart`/`SessionEnd`→idle。
  **表外的 event 一律被忽略**（不会被误当成 working），这时请直接用 `--state`
- 事件文件超过约 1MB 时轮转（`marvis.jsonl` → `marvis.jsonl.1`，只留一代）
- 联动开关默认关；自定义通道只读监听，桌宠不会替你建目录、也不写任何外部配置
