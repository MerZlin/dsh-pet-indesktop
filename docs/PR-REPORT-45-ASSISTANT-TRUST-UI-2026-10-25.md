# 肥鱼助手工作台 UI + 受控执行授权档位（4.5.0 收尾，2026-10-25）

> 分支：`main`（本地，未 push）。基线 `dfab09c2`，交付 HEAD `ca46876e`（报告提交）+ 本文修订。
> 本文只写本轮做了什么、怎么验的、还差什么；历史批次见 `docs/INDEX.md` 里的其他报告。

## 一、核心特性

1. **肥鱼助手面板成产品态**：蓝白工作台、软件图标做品牌、四档圆角刻度（卡片 12 / 抽屉 16 /
   对话框 14 / 字段 8）与一族描边色；抽屉改成浮起白卡（四边 10px 间隙 + 中性扩散阴影），
   内部卡片去双重描边；顶栏只留「工作区 X」（模型名进 tooltip）。
2. **受控执行新增「授权档位」**：`chat_agent_exec_trust_mode`，`confirm`（默认，每次确认）/
   `always`（完全授权，不再弹框）。完全授权下仍扣确认预算、仍记指纹账本、仍受单槽与 latch、
   仍走审计链；免打扰期间照常执行（免打扰只管"要不要弹卡"）；每次自动批准先落一条
   fsync 的免确认记录，写不出去就回落确认卡。
3. **可见性三处**：面板细头红色「免确认执行」徽标（仅完全授权时出现，点击开设置）、
   设置抽屉那一行、状态对话框的「执行授权档位 + 最近 5 条免确认执行 + 记录路径」。
4. **设置抽屉不再丢草稿**：收起/切页/关窗都保留，侧轨显示「设置 · 未保存」；
   草稿按字段级合并，恢复与保存只动用户真正改过的字段。
5. **升级用户不再丢新入口**：`feature_activation` 从 v1 迁到 v2，只补 4.5.0 新增模块
   （`assistant`），用户主动关掉的老模块保持关闭。

## 二、修改文件说明

规模：`git diff --numstat dfab09c2..<HEAD>` 共 **+10831 / −1205**，19 个提交。

### 实现（产品代码）

| 文件 | 改动 |
|---|---|
| `pet/assistant/chrome.py`（新增） | 品牌/空态/输入区骨架，头像与窗口图标直接复用 `load_application_icon()` |
| `pet/assistant/theme.py`（新增） | 圆角与描边刻度、`TOKENS` |
| `pet/assistant/assistant_styles.qss` | 全量视觉：工作台、气泡、代码块、抽屉、徽标、任务记录 |
| `pet/assistant/cards.py` | 步骤时间线原地更新与脉冲、失败卡重排与重试、`CodeBlock` 整块渲染 + 分段配对闸 |
| `pet/assistant/panel.py` | 抽屉浮层几何、遮罩压暗与淡出、停止路径接执行取消、草稿暂存与侧轨提示 |
| `pet/assistant/settings.py` | 「了解更多」折叠、轮数分段选择、授权行（二次确认 + 即时写盘 + 回显读已提交值）、字段级草稿 |
| `pet/assistant/live_panels.py`（新增） | 进程级面板登记，外部改档后只刷新状态不吞草稿 |
| `pet/assistant/task_log.py` | 「已拒绝」琥珀、空态文案与居中、说明改人话 |
| `pet/assistant/turn.py` | `exec_trust_summary()`、`auto_exec_confirmed`（能力 ∧ 授权） |
| `pet/chat/exec_trust.py`（新增） | 档位纯函数、`TrustConfirmBroker`（fail-closed 自动批准 + 免确认记录）、`read_recent` |
| `pet/chat/exec_runtime.py` | broker 包装接线、执行工作区进程内固定、`cancel_turn_executions` |
| `pet/chat/exec_confirm.py` | 白卡皮肤、标题 + 风险标签、argv 代码块；**行为/默认焦点/nonce 一个字未动** |
| `pet/chat/exec_status_dialog.py` | 授权档位行 + 最近免确认执行 |
| `pet/agent_exec/coordinator.py` | **新增** `cancel_turn(turn_uid, origin)` 原子取消入口（不改既有状态机语义） |
| `pet/config.py` | 授权键四处登记、`_clean_exec_trust_mode`、已提交授权快照（`persisted_get` / `refresh_persisted_authorization`）、`set()` 显式提交与 `WriteIntent` 回滚 |
| `pet/settings_slot_config.py` | 路由层同名两方法、撤权不被 pending 挡住 |
| `pet/services/assistant_panels.py`（新增） | 可选包查表门控（no-chat 产物不许 import `pet.assistant`） |
| `pet/feature_activation.py` / `pet/features.py` | v1→v2 迁移、`INTRODUCED_AFTER_V1` 常量、三处读取共用同一迁移视图 |

### 测试

新增 2 个文件、扩写 9 个：`tests/test_exec_trust.py`、`tests/test_exec_trust_settings.py`；
`test_assistant_panel.py`（+1748）、`test_agent_exec_runtime.py`、`test_agent_exec_coordinator.py`、
`test_config_concurrent_save.py`、`test_config_schema.py`、`test_assistant_settings.py`、
`test_feature_activation.py`、`test_feature_modules_gating.py`、`test_settings_features.py`、
`test_agent_exec_confirm_ui.py`、`test_agent_settings_hot_reload.py`、`test_island_metrics_config.py`。

### 文档

`AGENTS.md`（授权档位约束、模块表 v2）、`docs/SETTINGS-CHANGE-GATES.md`（两轮变更记录 + 复审后记）、
`docs/ONEDIR_PACKAGING.md`（可选包必须查表门控）、`docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md` §7.4 键表。

## 三、实现要点

- **授权只跳过卡片，不跳过任何护栏**：包装层只替换"怎么得到这个决定"，不替换"决定怎么被记账"。
  `pet/agent_exec/` 本轮零行为改动（只新增一个取消入口）。
- **"已落盘"是独立快照**：`_save_baseline` 的职责是三方合并的本地差异对照面，不能兼任授权凭据；
  授权键单独记一份，只从真正写出的 `payload`、成功 `reload()` 的 `raw`、或盘上无文件时的默认值更新。
  读不到就撤权（fail-closed），watcher 重读失败不推进签名并有界重试。
- **停止是一个原子动作**：`cancel_turn(turn_uid, origin)` 在同一把锁内先撤销该回合、再登记取消意图，
  锁外通知 broker/handle；不再切换整个来源的当前回合（那会误伤另一个窗口）。
- **执行工作区进程内固定**：换目录不重建协调器（单槽/预算/账本/latch 都是实例内状态，重建即绕开），
  设置页如实写"改目录要重启应用才生效"。
- **回滚不是提交**：失败回滚走"只改内存、不登记写意图"的入口，并还原操作前的内存原值与待写意图快照。

## 四、性能分析

本机 Windows / Python 3.13 / SSD，`timeit` 与直接计时（脚本在 `.scratch/`，未入库）：

| 路径 | 实测 | 触发频率 |
|---|---:|---|
| `persisted_get(授权键)` | 0.19 µs | 每次 `ask()` 1 次 |
| `trust_active(config)` | 0.49 µs | 每回合装配 + 徽标刷新 |
| `trust_mode_for(config)` | 0.30 µs | 状态文案 |
| `ask()`（逐条确认，委托内层） | 1.65 µs | 每次执行请求 |
| `ask()`（免确认，含记录 fsync） | 884 µs | 每次执行请求（预算 120 s，占比 0.0007%） |
| `read_recent(5)` | 295.5 µs | 打开状态对话框 1 次 |
| `AssistantPanel` 构造 | p50 18.4 ms（首次 85 ms） | 打开助手面板 1 次 |
| 首次打开设置抽屉（懒建） | 30.5 ms | 每面板 1 次 |
| `_migrate_v1_to_v2`（v2 短路） | 0.124 µs | 每进程启动 1 次 |

- **稳态开销**：本轮没有新增线程、网络请求或周期性磁盘 I/O。免确认记录只在真正自动批准时写一行
  （<1 ms），且 `exec-trust.jsonl` 超过 512 KiB 时轮转。
- **新增系统调用**：仅在免确认执行时多一次 `open/write/fsync/close`；逐条确认档位零新增。
- **内存**：授权快照是一个短字符串 + 一个 dict，量级为字节；面板无新增常驻结构。
- **本批没有做**：帧序列/解码链的任何改动（那条线仍挂在 blocked 的素材架构 goal 上，未动）。

## 五、实机运行记录

- **全量测试**（最终 HEAD）：`QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider`
  → `11647 passed, 17 skipped`（0 failed），耗时 2148 s。
- **离线 Agent 验收**：`python scripts/agent_acceptance.py --layer offline --slow`
  → 16/16 pass、错误成功 0、完成率 100%（记录 `.scratch/personal-agent/acceptance-runs/20261025-070216/`）。
  这是脚本化端点，**不是**真模型/真联网验收。
- **静态门**：`python -m ruff check pet tests tools` → All checks passed；`git diff --check` 干净。
- **构建 smoke**（`scripts/build_onedir.ps1`）：webm-chat 变体 3117 frozen modules、主窗 4.2 s 出现、
  `--settings` 3.6 s；no-chat 变体 3057 模块（`pet.assistant` 与 `pet.chat` 一起被排除）、
  主窗 2.9 s、`--settings` 1.6 s。DLL 链（Shiboken/QtCore/QtGui/QtWidgets）全部 OK。
- **真实部署启动**：把 webm-chat 构建替换到 `D:/dsh-pet`（旧 4.4.0 包改名备份、用户配置目录
  `%APPDATA%/dsh-pet-standalone` 先整份备份），启动后三只桌宠正常渲染、无崩溃。
- **真实右键菜单截图**发现升级回归：老用户 `feature_activation` 是 v1 的 16 项列表，
  `assistant` 不在其中 → 菜单里没有「肥鱼助手」。已修（v1→v2 迁移）并加守卫用例。
- **修复后的重新构建与重新部署**：替换 `D:/dsh-pet`（上一版改名 `dsh-pet-45-prev`），启动后
  三只桌宠正常渲染；再用 `--settings --settings-page 功能` 打开部署版自己的设置进程，读到的
  无障碍树里出现 **「肥鱼助手」卡片且「启用肥鱼助手」= checked（on）**
  —— 这份配置文件的 `feature_activation` 正是迁移前那份 v1 列表，说明迁移在真实用户的
  真实配置上、在真实冻结产物里生效（不是只在源码树的单测里对）。
- **真实渲染截图**：`python .scratch/assistant-surface-v2/capture_surface.py`（**真 Windows QPA，
  非 offscreen**）出 44 张：空态/悬停/焦点/消息/执行中/失败/长文/多会话/设置/未保存/确认框/
  任务记录/空任务记录/免确认徽标 ×2 档分辨率。
- **没做成的**：用真实鼠标点开右键菜单 → 进「肥鱼助手」面板这一步，本轮没走通——本机的
  computer-use 输入被另一个会话长期占用（`computer_use_busy`），合成输入在这套覆盖窗上
  只被识别成左键点击（弹出说话气泡）。因此「菜单里有这一项」是**间接证据**：同一份激活
  快照既决定菜单投影也决定功能页（后者已在部署版上看到 on），另有一条用真实 v1 配置跑
  菜单投影的单测钉住。真正点进去看面板，留给用户一下手点。
- **未做**：真 provider 与真联网（本轮没配 key）、真实鼠标点击走完一次执行确认、
  双屏/混合 DPI、macOS/Linux、官方音效素材试听。

## 六、测试与验证

- 每个阻断项都有先红证据（用例名带 `test_p0_*` / `test_p1_*` / `test_p2_*`），失败日志在对应提交说明里。
- 审查链：UI 由外部盲审三轮（第三轮「通过」），代码由 astra 主审六轮（第 2–5 轮各揪出真实阻断，
  第 6 轮「通过」），中间每条修复都补了机器判据。
- 全量在最终 HEAD 上跑过两次（修复前后），均为 0 failed。

## 七、已知限制与后续

1. **完全授权降低了对同进程伪造的抵抗力**：授权点从"每次执行"前移成"一次持久的设置变更"。
   这是用户要求的功能本体；设置侧的二次确认是防误触，不是防伪造。
2. **配置读取失败时退回逐条确认**（fail-closed）：个别实例可能要等下一次成功刷新才恢复，
   用户会看到确认框重新出现。这是有意的保守方向。
3. **执行工作区改目录需重启**；写入工具按新目录在下一次提问生效。设置页已写明这处差异。
4. **单实例读取失败不做跨实例重试**：安全地停在逐条确认，不会越权。
5. `pet/app.py` 已到结构行数预算附近（4987/4988），后续任何加行都要先拆职责。
6. **#360/#361 混合 DPI 抛掷跨屏仍未实现**：现有行为是混合 DPI 下桌宠只留在主屏并给一次性提示。
   改成真跨屏需要混合缩放的双屏实机来验证坐标换算，否则风险是把"被限制在主屏"换成
   "跨屏后不可见/点不到"（#307/#310 那一类）。本轮**没有动**，仍挂在 4.5.x 待办。
7. 未验证项：真 provider、真联网、双屏/混合 DPI、macOS/Linux、官方动作音效素材，
   以及「真实鼠标从右键菜单点进助手面板」这一步（见 §五末条）。

## 八、风险与回滚

- 授权档位默认 `confirm`，与 4.4.0 行为逐位一致；旧配置无此键 → 取默认值，行为不变。
- `reset_to_defaults()` 会把档位归回 `confirm`（安全网）。
- 回滚本轮：`git revert` 对应提交即可；产品侧无数据迁移（`feature_activation` v1→v2 只加模块不删，
  且只在内存草稿里生效，随下一次自然保存落盘）。
- 本地部署回滚：`D:/dsh-pet` 已整体改名为 `D:/dsh-pet-4.4.0-backup`，
  用户配置备份在 `%APPDATA%/dsh-pet-standalone.bak-4.4.0`。
