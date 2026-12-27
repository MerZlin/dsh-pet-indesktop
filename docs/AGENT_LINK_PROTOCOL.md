# 多 Agent 联动统一事件协议与扩展指南

> 文档用途：说明桌宠「Agent 联动」的底层事件协议，以及第三方如何接入任意 AI Agent（不改桌宠代码，或新增一个内置 Agent 各需要做什么）。
> 读者：想把自家 Agent / CLI 工具接入桌宠联动的开发者与集成方。

---

## 1. 架构总览：本地文件事件总线（不访问外网）

```
Agent 侧（写方）                          桌宠侧（读方）
┌──────────────────────────┐            ┌────────────────────────────────────┐
│ 插件 / hooks / 直读适配    │   追加写    │ ByteOffsetTailer 字节偏移增量 tail   │
│ DSH 桥接插件 (Node)       │  ────────▶ │ （1.5s 轮询线程，不回放历史）        │
│ Claude Code hooks 脚本    │  JSONL 文件 │   ↓ normalize_event_state 归一      │
│ Cursor/OpenCode 直读适配  │            │   ↓ 六态词汇                        │
└──────────────────────────┘            │ AgentLinkManager 状态机             │
                                        │   → 动画切换 / 气泡 / 音效           │
                                        └────────────────────────────────────┘

DSH 通道只有**一个读方**：`DshMonitor`（一个 `DirGlobTailer` + 一个轮询线程）。
每条桥接记录解析一次后分发给两个消费者：信号分派（气泡/动画/音效管线）与
`pet/agent_link/dsh_state.py` 的纯收敛器（8 态收敛 + 审批/问题锁存），DSH 在线探活
也并入同一线程（3s 一节拍）。在线判据是**三条之一成立**（2026-11 D2.3 起）：
候选端口 3080/38080/19387 与 `$DSH_PORT` 任一可达、桌面端进程在跑、
或桥目录近 `_BRIDGE_WRITE_FRESH_S`（180 s）内有写入。端口只是参考信号——`dsh
--profile headless` 不起任何 HTTP server，只认端口会让 CLI/headless 用户的每条记录
都被判离线丢弃；活写入是写者自己留下的证据。判离线后记录不进收敛器（早退），
`pipe` 的其余通道（语义层/原始记录）照常。
```

- **通信方式**：事件通道是纯本地文件追加写 + 增量读，全程不访问外网（联动唯一的网络形态是本机回环端口探活，它是在线判据之一而不再是唯一判据）。2026-10 减法后不再有交互回写（mux 订阅与 `/api/respond` 均已删除）：审批/提问只弹纯提示气泡，处理回 DSH 界面完成。
- **读方保证**：byte-offset tail 不回放历史事件；文件不存在时静默空转；半行缓冲不丢事件；单次读取有界（64KB）。
- **低功耗**：联动默认全关；桌宠隐藏时监视器全线 pause，显示时 resume。

## 2. 统一事件协议（写方契约）

### 2.1 事件文件位置

走统一通道的 Agent，事件文件固定为：

```
<config.dir>/agent-events/<agent>.jsonl
```

`<config.dir>` 按平台（`<变体>` 为 onedir 变体后缀，源码运行无后缀）：

| 平台 | 路径 |
|---|---|
| Windows | `%APPDATA%\dsh-pet-standalone[-变体]\agent-events\` |
| macOS | `~/Library/Application Support/dsh-pet-standalone[-变体]/agent-events/` |
| Linux | `~/.config/dsh-pet-standalone[-变体]/agent-events/` |

### 2.2 JSON 行格式

文件每行一个 JSON 对象（JSON Lines，UTF-8 追加写）：

```jsonc
// 形态一：事件名（推荐，桌宠按内置映射归一为状态）
{"ts": 1750000000.0, "agent": "myagent", "event": "PreToolUse", "tool": "bash"}

// 形态二：显式状态（直接给六态词汇，优先级最高）
{"ts": 1750000000.0, "agent": "myagent", "state": "working"}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `ts` | 建议 | 事件时间戳（秒，浮点）。桌宠当前不校验，但写方应带，便于排查 |
| `agent` | 建议 | Agent 标识（与文件名一致即可）；桌宠以监视器的 agent_key 为准 |
| `event` | 二选一 | 事件名，见 §2.4 内置映射；不认识的会被忽略 |
| `state` | 二选一 | 显式状态，必须是 §2.3 六态词汇之一；优先于 `event` |
| `tool` | 可选 | 工具名（小写），用于「过程汇报」气泡（如 `bash` → 「正在跑命令」） |

### 2.3 六态状态词汇（读方统一词汇）

| 状态 | 含义 | 桌宠反应 |
|---|---|---|
| `thinking` | 思考中/刚接受指令 | 联动动作池轮换（写代码/吃Token…），可选「开始干活」气泡 |
| `working` | 执行中 | 同上 |
| `attention` | 需要用户注意（如回合结束待确认） | 重要气泡「需要你看一眼～」或并入完成确认 |
| `error` | 出错 | 重要气泡「好像遇到报错了…」+ error 音效 |
| `idle` | 空闲 | 恢复待机动画；busy→idle 触发「干完活啦」完成通知（默认开） |
| `sleeping` | 休眠 | 同 idle |

### 2.4 内置事件名 → 状态映射

写方若不想直接给 `state`，可使用以下事件名（与 Claude Code hooks 事件名兼容）：

| 事件名 | 状态 |
|---|---|
| `SessionStart` / `SessionEnd` | `idle` |
| `UserPromptSubmit` | `thinking` |
| `PreToolUse` / `PostToolUse` | `working` |
| `PostToolUseFailure` | `error` |
| `Stop` / `SubagentStop` | `attention` |
| `StopFailure` | `error` |
| `error` / `idle` / `thinking` | 同名状态 |

不在表内的事件名**一律忽略**（绝不默认当成 working，防止 transcript 类密集写入过度触发）。

### 2.5 写方注意事项（对接清单）

1. **追加写**（append），UTF-8 编码；PowerShell 写入方建议 `-Encoding UTF8`（读方已兼容首行 BOM）。
2. **去重**：连续相同状态不要重复落盘（状态切换瞬间可能抖出重复事件，重复行会占住桌宠端换帧节流位）。
3. **轮转**：事件文件超过约 1MB 时轮转（如 `dsh-{pid}.jsonl` → `dsh-{pid}.jsonl.1`，只留一代）；读方通过文件身份识别自动适配，无需特殊处理。
4. **绝不阻塞宿主**：写事件失败时静默放弃——联动是锦上添花，不能影响 Agent 本体（参考 `integrations/dsh-pet-bridge/index.js` 的做法）。
5. **隐私红线**：只写状态/事件元数据（状态、事件名、工具名），**不要**把代码内容、命令全文、文件内容、屏幕信息写进事件文件。

## 3. 内置四种接入模式（现状分析）

| Agent | 模式 | 事件来源 | 是否写外部配置 |
|---|---|---|---|
| DSH | 插件订阅 | 内置桥接插件 `integrations/dsh-pet-bridge/` 订阅 agent 生命周期事件，按实例写桥目录 `<base>/dsh-pet-bridge/dsh-{pid}.jsonl`（消费端 glob `dsh*.jsonl`，兼容旧版单文件 `dsh.jsonl`） | 安装/卸载 dsh 插件（弹窗同意） |
| Claude Code | hooks 注入 | 向 `~/.claude/settings.json` 注入官方 hooks，落地脚本把事件写 `agent-events/claude.jsonl` | 注入/卸载 hooks（弹窗同意） |
| Cursor | transcript 直读 | 直接 tail `~/.cursor/projects/**/agent-transcripts/*.jsonl`（官方转写文件，按 role/content 解析） | 否 |
| OpenCode | 官方 SSE + 兼容直读 | OpenCode v2 只读订阅官方 `GET /api/event`（从托管 `service.json` 只读发现本机回环地址与 Basic 凭据）；同时保留旧版 `event` 表 rowid 轮询与手工 `agent-events/opencode.jsonl` | 否（不装插件、不改配置） |

OpenCode 覆盖与完成确认口径（v2.6.7）：

- **托管范围**：默认 TUI 与后台托管 service 写有 `service.json`，走官方 `/api/event`；非托管 `opencode run`（未复用已运行托管服务时上游以 `autostart: false` 回退私有 `serve --stdio` 子进程、不写 `service.json`）、`--standalone`、`service.disabled=true`、不带 `--service` 的前台 `opencode serve` 不在 `/api/event` 自动发现范围内。若 v2 库有**近期活动证据**（`time_updated`/`time_busy` 在近 120s 内）且持续缺 `service.json`（默认宽限 15s），监视器在每段缺失期内输出一条明确 WARNING 并把 bridge 状态置为 `unsupported_non_managed`（纯历史旧行零告警、状态保持 `no_service_json`；`service.json` 出现即复位闩锁，再消失按新缺失段处理；负结果活动复查默认间隔 5s，避免轮询风暴），不假装已覆盖；这些模式仍可使用手工 `agent-events/opencode.jsonl`。
- **完成语义诚实**：四种 `session.execution.interrupted`（`user`/`shutdown`/`superseded`/`inactivity`）与非成功断流回 `idle` 时只撤销非 `success` 来源的待定完成确认，不在 800ms 后产生“已完成本轮任务”假完成。易失流断流重连收到 `server.connected` 后，先只读校准 `session_v2`（运行判据同上游 `time_busy > coalesce(time_idle, -1)`，`idle_outcome` 判定断线窗口内结果），再决定恢复忙态、补报服务端已证实的真实成功或按非成功/失败收口。`session.execution.failed` 走既有 `execution_failed` 失败提醒，并把终态会话从活跃折叠移除、下一回合清失败标记，不残留 `error` 污染其他会话。`session.text.started`（低频 durable 边界，非 delta）在订阅内以保证纯文本回合恢复可见。

给新 Agent 选择接入模式的判断依据：

- **Agent 有插件/hook 机制** → 优先「hook 注入 + 统一协议写文件」（模式同 Claude Code），这是侵入最小、协议最稳的方式。
- **Agent 有现成的本地事件源**（transcript/日志/SQLite）→ 可以像 Cursor/OpenCode 那样写直读适配器（需要改桌宠代码，见 §5）。
- **Agent 什么都没有** → 只要它能执行任意命令（几乎都能），就可以让它周期性地往统一协议文件追加一行 JSON——配合 §4 的自定义通道，零代码接入。

## 4. 自定义 Agent 通道（不改桌宠代码）

桌宠支持在 `config.json` 的 `agent_link` 块里声明任意数量的自定义联动 Agent：桌宠对其事件文件做**只读监听**（统一协议），不写任何外部配置、无需授权弹窗。

```jsonc
// <config.dir>/config.json
{
  "agent_link": {
    "custom_agents": [
      {
        "key": "gemini",
        "name": "Gemini CLI",
        "path": "~/.gemini/pet-events.jsonl"
      }
    ]
  }
}
```

| 字段 | 约束 |
|---|---|
| `key` | `^[a-z0-9][a-z0-9_-]{0,31}$`，不得与内置键（`dsh`/`claude`/`cursor`/`opencode`）重复，全局唯一 |
| `name` | 联动气泡/菜单显示名；留空时用 key |
| `path` | 事件文件路径，支持 `~` 展开；文件不必预先存在（不存在时静默等待） |

配置后重启桌宠（或重新加载配置）即生效：右键菜单「Agent 联动」会出现该 Agent 的开关，行为与内置 Agent 一致（六态映射、开始/过程/完成气泡、音效全部可用）。最多 8 个自定义条目。

**接入示例**：让任意 Agent 在干活时执行（或由其 hook 执行）：

```bash
printf '{"ts": %s, "state": "working"}\n' "$(date +%s)" >> ~/.gemini/pet-events.jsonl   # 开工
printf '{"ts": %s, "event": "PreToolUse", "tool": "bash"}\n' "$(date +%s)" >> ~/.gemini/pet-events.jsonl  # 过程
printf '{"ts": %s, "state": "idle"}\n' "$(date +%s)" >> ~/.gemini/pet-events.jsonl      # 收工
```

## 5. 新增一个内置 Agent（改桌宠代码）

若要走一等公民路径（内置开关、专属直读适配器），当前需要改动以下位置：

| # | 位置 | 改什么 |
|---|---|---|
| 1 | `pet/config.py` `_default_agent_link_data()` | 新增默认开关键 |
| 2 | `pet/config.py` `_clean_agent_link_data()` | 键列表加入新键 |
| 3 | `pet/agent_link.py` `AgentLinkManager.__init__` | `monitors` 字典注册监视器实例 |
| 4 | `pet/agent_link.py` `AgentLinkManager.AGENT_NAMES` | 显示名 |
| 5 | `pet/context_menus/shared.py` `add_agent_link_menu()` | 菜单条目 |

监视器实现上，走统一协议的只需继承 `BaseAgentMonitor`（参考 `CustomAgentMonitor`）；已有本地事件源的覆写 `_poll()`（参考 `CursorMonitor`/`OpenCodeMonitor`），把解析结果经 `state_changed`/`activity` 信号发出即可。

> 后续演进方向（未实施）：把上述 5 处收敛为单一声明式注册表，内置与自定义 Agent 统一由注册表驱动。

## 6. 隐私与安全红线（不可违反）

1. **默认全关**：所有 Agent 联动开关默认关闭，用户显式勾选才启动。
2. **不访问外网**：联动链路只碰本地文件/本地数据库，以及本机回环（`127.0.0.1`）端口探活；任何一方不得向外网发起网络请求。
3. **只存元数据**：事件文件只有状态/事件名/工具名/错误码/身份标识，绝不写截图、代码内容、命令全文、消息正文（DSH 桥接自 2026-10 起连截断后的正文/命令/参数指纹/结果摘要也不再落盘）。有意的例外：错误摘要（`errorMessage`，截断 300 字）与问题正文（`question/requested` 的 `questions`，agent 生成的待选问题）——前者是排障所必需，后者是气泡提示的内容本体。
4. **写外部配置必须先弹窗**：任何向 Agent 配置（如 `~/.claude/settings.json`、dsh profiles）注入内容的操作，必须先经用户确认，且卸载时只清理带本桌宠标记的条目。
5. **自定义通道只读**：`custom_agents` 仅监听用户指定的文件，不创建目录、不写任何外部位置。
