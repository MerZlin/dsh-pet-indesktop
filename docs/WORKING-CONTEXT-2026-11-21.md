# 工作上下文整理（2026-11-21）

> 这份文档是**给下一次接手的自己**（或上下文压缩后的我）看的工作记忆。目标：不再重复调查、不再跑偏注意力、不再派重复的活。
> 所有"已确认"都附证据；没证据的地方明确写"未确认"。

---

## 相关文档（互链）

- [`INDEX.md`](INDEX.md)「调研与设计稿」/「交接、阶段快照」小节：本批五份文档的分工与「何时必读」。
- [`PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md`](PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md) —— 设置页重构 B7b 的落地与交付证据（保存按钮钉首屏、21 张重渲、实测数字）。
- [`UI-REDESIGN-PROPOSAL-2026-11-21.md`](UI-REDESIGN-PROPOSAL-2026-11-21.md) —— 施工合同 v3（当前权威：数值、判据、证据路径）。
- [`BACKLOG.md`](BACKLOG.md) —— 推迟项台账：本批往后留的「多连接只加不减」是第 **84** 条；另一条（高级页两枚控件画平台原生箭头）没有远端编号，按台账自己的维护规则登记在 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` §六「内部技术债」。

## 1. 一句话现状

**桌宠的两个 bug 已定位并修好（等新构建验证）；肥鱼助手的界面需要一次真正的重构设计，方案正在由 k3 产出。**

---

## 2. 环境地图（这是最容易搞错的地方）

| 角色 | 路径 | 说明 |
|---|---|---|
| **产品主线源码** | `D:/dsh-pet-wt-main` | 版本 `4.5.0`（`pet/__init__.py`），分支 `main`，HEAD = `f999d77a`（2026-10-25）。**工作树有 974 个未提交文件、约 6 万行新增**（11 月的在途工作），改动前务必确认目标文件是否 dirty |
| **已安装的产品** | `D:/dsh-pet` | `dsh-pet-standalone-webm-chat.exe`，构建于 **2026-11-02 06:25**。安装版的配置目录 = `%APPDATA%/dsh-pet-standalone-webm-chat` |
| 素材/角色包 | `%APPDATA%/dsh-pet-standalone-webm-chat/characters/shenshen/2.0.0-base-640x360/` | **106 个 clip / 25,423 个 webp**，`character.json` 索引，`format=lossless-frame-v1`，`pipeline=white-v6`，encoder=`libwebp lossless (bgra straight, unblend-white-v6)`，canvas 640×360，fps 24 |
| 安装目录自带的角色素材 | `D:/dsh-pet/_internal/assets/characters/shenshen/frameseq/<clip>.g<hash>/` | **旧"世代目录"格式**，与 AppData 的新格式并存 |
| 构建产物 | `D:/dsh-pet-wt-main/dist-onedir/dsh-pet-standalone-webm-chat/` | 便携版，直接可跑；`characters_root()` 优先程序目录（`D:/dsh-pet/characters`，**空的**） |
| UI 渲染脚本 | `D:/dsh-pet-wt-main/scripts/render_assistant_ui.py` | 无参数直接跑，`QT_QPA_PLATFORM=offscreen`，产出 **21 张 1440×900 PNG** 到 `D:/dsh-pet-4.5/evidence/45/ui-shots/` |
| 可复用 venv | `D:/dsh-pet-src/.venv/Scripts/python.exe` | Python 3.13.7 + PySide6 6.11.2。`D:/dsh-pet-wt-main` **没有**自己的 venv |
| 其它仓库（易混淆） | `D:/dsh-pet-wt-sapi` = 4.4.0 素材架构分支；`D:/dsh-pet-src` = v4.3.0；`D:/dsh-pet-4.5` = 文档/证据/工作树（`docs/`、`evidence/`） | 产品代码只在 `wt-main` |

**桌面实际在跑的进程**：`D:/dsh-pet/dsh-pet-standalone-webm-chat.exe --slot 0`（PID 24352，2026-11-20 08:04 启动）。
⚠️ **2026-11-21 02:45 构建脚本把它停了**（`scripts/build_onedir.ps1:421` 会 `Stop-Process` 运行中的实例），所以现在桌宠不在跑。新构建完成后需要重新拉起。

---

## 3. 用户的诉求全集（按主题，避免再漏）

### 3.1 肥鱼助手 UI（当前最高优先级）
- 参考 **Kimi Code** 的交互逻辑与视觉设计——"kimicode 的交互下来很舒服"。
- 结合 **大肥鱼** 形象的各方面元素，形成自己的个性化设计语言。
- **不要自创一套完全不同的交互逻辑**："现在 agent 已经很成熟，如果自己搞出来一套完全不一样的交互逻辑很难被接受"。
- **要深度、要放开、不要保守**："交给 k3 自由发散，不要过于局限"、"不要太保守放开了想"。
- 卡片要美化，学 Kimi Code 的做法。
- 界面文案要短——"b 话太多，用户看着也蒙"。
- **最新构建的 UI 他仍然不满意**（这一条很重要：问题不是版本旧，是设计层次不够）。
- 跑方案的额度策略：**先用 k3.1pro 烧到额度用尽，再切 ops5.5 接手完善**。
- 授权/审批：要像 Kimi Code 那样"把权限请求单独渲染在输入栏上方"，且必须有明显的"需要权限"标识。

### 3.2 桌宠（已收口，等构建验证）
- **不播动画，就一个静止图层**（移动正常但都是同一张图）。
- 边缘探头时"有时候会到屏幕外面去"。
- 单进程多桌宠的碰撞效果不如早先的多进程版本。

### 3.3 工作方式要求
- 用户主要负责对接，**我不该乱动手**（额度），但授权我持续推进到完成。
- **不要为了快而快**，越细越好；用户有充足 token。
- 别反复提旧账（那份"8 条不满"是更早的事，很多已实现）。
- 别重复派单、别乱派子代理。

---

## 4. 已确认的技术结论（含证据，勿重复调查）

### 4.1 桌宠"静止图层"（结论：已装版本缺陷，非解码/素材问题）
| 观测 | 数据 |
|---|---|
| 已装 11-02 版的 overlay 窗口内容，连续 12 次 PrintWindow | **12/12 帧差异 = 0.000%**（像素级零变化） |
| 11-18 构建（`dist-onedir` 便携版，指向同一角色包） | **11/12 帧有变化**，0.2–0.8% |
| 素材本体（`待机呼吸休闲` 241 帧内部对比） | f0001 vs f0006/13/31/121/181/241 差异 **12–18%**，maxdiff 255 → 素材是真动画 |
| 播放器本体（FrameSeqClip 单独跑 1.6s） | `start()=True`，推进 **39 帧**（≈24fps），`throttle_divisor=1` |
| 采纳闸门（真实 106 clips 全量跑 `character_pack.admissible`） | **全部 ok=True** |
| 进程 IO（6 秒采样） | 读盘 2 次 / 54KB（跑 18 小时后帧已全缓存，属正常） |
| tick 日志 | 一直在 `T1(animating)↔T2(quiet)` 切换，说明帧事件在发 |

**排除**：素材缺失、编码档不符、采纳闸门拒绝、解码节流（`IDLE_LOW_FPS_DIVISOR=2` 只是 24→12fps）、共享解码 fanout（FrameSeqClip 无 `_feed_source`/`_publish_sink`，恒走 local）、overlay `_alive()`。

**机制缺口（已修，见 §5.2）**：帧上屏是两跳的，`_ensure_frame_async` 把帧投给异步 worker，投递时记 `_prep_requested_sig`；一旦任务丢失，这个标记**永久占着同一签名**，之后每帧都在去重分支早退 → `_pixmap` 停在旧图、`_frame_dirty` 不再置位 → 与所有观测吻合（tick 正常、零 WARNING、多只一起定格）。

### 4.2 探头出屏（结论：QScreen 被 Qt 销毁后仍取几何）
实机日志 `pet-startup-failure.log`，2026-11-21 00:58:50：

```
RuntimeError: ... libshiboken: Internal C++ object (PySide6.QtGui.QScreen) already deleted
  overlay_shell.py:4580 _on_fullscreen_changed
  → :3563 _show_all_hosts → overlay_window.py:1173 event → :372 showEvent
  → :545 _feed_dpr → :531 _feed_sprite_dpr → :520 _sprite_screen
  → screen_host/geometry.py:477 _screen_of_sprite → :454 _screen_at_global
```

`pet/screen_host/geometry.py:453 _screen_at_global` 裸调 `screen.availableGeometry()`，屏被断开/驱动重置/全屏切换后残留的失效对象一取数就抛，整条 DPR 链中断 → 几何与夹取失效 → 探头姿态把角色放到屏幕外。**"有时候"正是因为它只在拓扑变化后出现一次。**

### 4.3 UI 现状（结论：功能项大多已实现，缺的是设计层次）
对真实代码的审计（`docs/UI-GAP-AUDIT-2026-11-21.md`，218 行）结论：
- 模型 tooltip 现在就是 `当前模型：{model}`（不再是一坨诊断）
- 输入区的工作区 chip 已 `hide()` 且未 `addWidget`
- 附件按钮**已有** `AlignVCenter`（`panel.py:1728`），并有守卫测试
- 工作区菜单**已可自选**（可编辑 + 选择目录 + CAS 提交 + 重启生效提示）
- 设置一级分类**恰好四类**：模型 / 对话偏好 / 记忆 / 高级
- "工具轮数上限""额外可读目录"**控件已不存在**（`RoundsPicker` 是零生产实例的死类）
- **唯一完全没做的功能子项**：模型页"打开时自动 `/models` 发现"（现在只有按钮触发）
- 视觉层仍是"白底 + 灰线 + 表单"，无角色辨识度 —— 这才是用户不满的来源

---

## 5. 已完成的改动（本次会话）

### 5.1 `pet/screen_host/geometry.py` — QScreen 失效防护
- `_screens()` 改为**只返回仍然活着的 QScreen**（`_screen_alive()` → `shiboken6.isValid`），读时过滤、**不改** `_screen_list`（那张表与 `_hosts` 一对一，剪项会让 `host.screen` 悬垂）；全失效时回退到 `Qt 当前活屏枚举`，再空返回空列表。
- 新增模块级 `_screen_alive(screen)`，失败关闭（取不到结论按不可用）。
- 数字：`git diff --numstat` = **+196 / −21**。
- 测试：`tests/test_screen_host_dead_screen_guard.py`（114 行，3 用例）**3 passed**；相邻族 `test_overlay_app_hosts.py` + `test_multi_screen_interaction.py` **39 passed**。

### 5.2 `pet/pet_sprite.py` — 帧准备看门狗
- 新增常量 `PREP_STALL_MS = 500.0`、`PREP_STALL_LIMIT = 3`。
- 新增字段 `_prep_requested_at` / `_prep_stall_count`；投递时记时刻、到货时清零。
- 新增 `_check_prep_watchdog()`：超时 → 清在途标记 + `logging.warning` + 重投；连续到上限 → `flush_prep()` 同步兜底。
- 在 `advance()` 入口每拍检查（tick 恒在跑，丢包时不必等下一帧）。
- 数字：`git diff --numstat` = **+847 / −69**（含在途改动的统计口径，本次新增约 60 行）。
- 测试：`tests/test_sprite_frame_prep_watchdog.py`（155 行，5 用例）**5 passed**；相邻族 111 passed。
- ruff：`All checks passed`。

### 5.3 文档产出
| 文件 | 行数 | 内容 |
|---|---|---|
| `docs/UI-BEAUTY-PLAN-2026-11-21.md` | 213 | k3 的 v2 视觉方案（"白瓷鲸屋"），**用户已否掉**，留作参考 |
| `docs/UI-GAP-AUDIT-2026-11-21.md` | 218 | 规格 × 代码 × 方案的第三方审计，纠正了方案里 12 处与代码不符的假设 |
| 本文件 | — | 工作上下文 |

---

## 6. 在跑的任务（2026-11-21 02:50 时点）

| 任务 | 模型 | 内容 | 产出 |
|---|---|---|---|
| `agent-2779` | `kimi-code/k3` | 外部成熟产品 UI 形态调研（Claude Code / Codex / Cursor / Copilot / Gemini CLI / Zed / Warp / Cline） | `docs/AGENT-UI-RESEARCH-2026-11-21.md` |
| `agent-2781` | `kimi-code/k3` | 挖 Kimi Code 自己的设计系统（`app.asar` + `desktop-dist/assets` 的 13 CSS / 473 JS） | `docs/KIMICODE-UI-REFERENCE-2026-11-21.md` |
| `agent-2783` | `kimi-code/k3` | **肥鱼助手深度重构设计方案**（放开想、要有一个大胆方向、角色元素做成图形语言、点名需突破的门禁） | `docs/UI-REDESIGN-PROPOSAL-2026-11-21.md` |
| `bash-d3w0tlof` | — | 用最新源码构建 `webm-chat` 版（含 §5.1/§5.2 修复） | `dist-onedir/dsh-pet-standalone-webm-chat/` |

**注意**：`kimi-code/k3` 就是用户口中的 "k3.1pro"。用户口令是"kimi 额度用尽后切 ops5.5 接手"。

---

## 7. 待办与下一步（顺序）

1. **审三份调研/设计文档** → 判断哪份能支撑决策；不够就让 k3 继续深化（或按用户口令切 ops5.5）。
2. **定稿方案 v3**：以 `UI-REDESIGN-PROPOSAL` 为主干，用 `UI-GAP-AUDIT` 的事实校正落点，用 `KIMICODE-UI-REFERENCE` 校准视觉规格。
3. **实施**：按 P0/P1/P2 落地；`panel.py` 行预算 8196 已满，新职责必须进协作模块。
4. **验收**：`scripts/render_assistant_ui.py` 重渲 21 张，逐张对照验收口径；自绘界面必须"看过新渲染再声称修好"（AGENTS 硬规则）。
5. **桌宠收尾**：新构建完成后，起一个实例验证（a）动画在播（b）没出现看门狗 WARNING（c）探头不出屏；然后把 `D:/dsh-pet` 的安装版替换为新版（**保留旧版备份以便回滚**）。

---

## 8. 我踩过的坑（别重犯）

1. **版本考古浪费太久**。用户明确说"我说的就是最新构建的 ui"。手里有源码就直接读源码、有渲染就直接看渲染，别去猜安装的是哪一版。
2. **反复提"8 条不满"**。那是更早的清单，大半已实现；用户要的是"设计层次"，不是功能补丁。
3. **误判 PYZ 字符串**：用 `grep` 在 PyInstaller exe 里搜中文字符串会全 0（PYZ 压缩），据此推"版本旧"是错的。对照实验（搜日志里确实出现的文案也是 0）才纠正过来。
4. **观察对象错位**：曾把 Poke API 网页里的角色插画当成桌宠采样，得出"20 帧同一姿态"的错误结论。**桌宠的可靠观测口是 overlay 窗口本身**（枚举进程窗口 → `PrintWindow` 到内存位图），不是全屏抓图（背景会动）。
5. **重复派单**：压缩前后各派了一个 k3 做同一件事。派单前先 `TaskList`。
6. **方案未定就开工**：曾派 coder 直接实施 P0，被用户叫停。设计没定稿前不碰 UI 代码。
7. **在 dirty worktree 上大改**：`pet/assistant/` 大半有未提交改动，改动要限定在干净文件或新增文件上。

---

## 9. 常用命令

```bash
# 跑测试（无 venv 的仓库用这个解释器）
cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen /d/dsh-pet-src/.venv/Scripts/python.exe -m pytest <files> -q

# 重渲界面 21 张
cd /d/dsh-pet-wt-main && QT_QPA_PLATFORM=offscreen /d/dsh-pet-src/.venv/Scripts/python.exe scripts/render_assistant_ui.py

# ruff
cd /d/dsh-pet-wt-main && /d/dsh-pet-src/.venv/Scripts/python.exe -m ruff check <files>

# 构建便携版（会停掉正在运行的桌宠！）
cd /d/dsh-pet-wt-main && powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_onedir.ps1 -Variant webm-chat -SkipZip
```

---

## 10. 长期上下文固化（2026-11-21 续，取代前文所有“当前状态”表述）

> 本节是为了解决上下文压缩后反复复活旧账的问题。**前文第 1–9 节保留作历史与证据索引；凡本节与前文冲突，以本节为准。**
> 写作纪律：只写能从代码、文档、渲染图或实机观测里指认的事实；推测一律标“未证实”。

### 10.1 权威源优先级

| 事项 | 唯一权威 |
|---|---|
| 当前用户裁决与验收口径 | `D:/dsh-pet-4.5/docs/status/4.5-USER-CONSTRAINTS-AND-ACCEPTANCE.md` §1.5（U-17 起）与本文档本节 |
| 产品交互骨架（顶栏/输入区/审批/设置 IA） | `D:/dsh-pet-4.5/evidence/45/PRODUCT-INTERACTION-RESET-2026-11-20.md` |
| 对话页形式规格 | `D:/dsh-pet-4.5/evidence/45/CHAT-PAGE-FORM-OPS55.md` |
| 代码事实 | `D:/dsh-pet-wt-main/pet/assistant/` 当前工作树；任何方案描述与代码冲突时以代码为准，方案必须改 |
| 产品主线源码 | `D:/dsh-pet-wt-main`（dirty worktree，禁止 reset/clean/stash/覆盖） |
| 已安装实例 | `D:/dsh-pet`（2026-11-02 构建；用户当前看到的桌宠来自这里，除非另行替换） |
| 长期状态/证据 | `D:/dsh-pet-4.5/docs/status/4.5-CURRENT.md`、`4.5-NO-OMISSION-LEDGER-2026-11-18.md` |

### 10.2 已被裁决或已实现，不得再当新待办提出来

这一节的用途只有一个：**防止压缩后把旧账重新当成“用户刚提的问题”**。除非用户明确推翻，以下口径不再讨论“要不要做”。

| 项 | 当前事实 | 证据 |
|---|---|---|
| 顶栏所有权 | 顶栏拥有工作区、模型、权限三枚选择器；输入区只留附件、正文、发送/停止 | `PRODUCT-INTERACTION-RESET-2026-11-20.md`；`UI-GAP-AUDIT-2026-11-21.md` 表 1.1/1.2 |
| 输入区“工作区协作”chip | 生产代码里已 `hide()` 且未 `addWidget`，不在输入区布局；顶栏权限钮复用同一个 `ModeChipMenu` | `panel.py:1761`；审计表 2 §5.2 |
| 模型名 tooltip 一坨诊断 | 已改为只显示“当前模型：X”，无路径/权限/根信息 | `status_facts.py:68`；守卫 `test_assistant_product_reset.py:310` |
| 附件按钮不垂直居中 | 附件与发送都已给 `AlignVCenter`；守卫断言中心 y 差 ≤1px | `panel.py:1728`、`:1763`；守卫 `:332` |
| 工作区不能自选 | 已可编辑、可选目录、CAS 提交、冲突保留、重启提示 | `workspace_menu.py:36-135`；`panel.py:1663-1673` |
| 设置一级分类 | 恰好四类：模型 / 对话偏好 / 记忆 / 高级；“工具管理”只在高级页入口 | `settings_host.py:59-68` |
| 工具轮数上限 / 额外可读目录 | 设置页**没有**这两个控件；`RoundsPicker` 是零生产实例的死类 | `settings.py:757-909`；审计表 1.3 |
| DeepSeek 搜索收费文案 | UI 文案只有 `DeepSeek 搜索（使用现有服务商密钥）`，收费字样仅在代码注释 | `pet/chat/web_search.py:41-43` |
| 审批卡位置与形态 | 已在输入栏上方、与 composer 同宽、页内显示、有盾徽“需要授权”、Esc 拒绝 | `panel.py:1406-1413`；`harness_lane.py:415-482`、`:850-856` |
| 额外弹窗 | `pet/assistant/` 全域零 `QMessageBox`、零阻塞 `QDialog.exec()`（`QFileDialog` 除外），设置与任务都在页内 | 守卫 `test_assistant_no_modal_surfaces.py` |
| 头像 | **保留**。用户明确“简约≠极简”，头像是产品识别性的一部分 | U-26 |
| 模型页自动 `/models` 发现 | 唯一确认“完全没做”的功能子项：现在只有按钮触发，没有进页自动发现 | 审计表 2 §5.6 |

**审计结论的关键含义**：用户对 UI 的不满**不是功能缺失**，而是视觉系统、层级与气质不合格。不要再拿“这些功能其实已经做了”去反驳用户；那只会重复消耗他的耐心。

### 10.3 仍然有效、尚未满足的长期工作线

这些不是当前这一轮的施工范围，但**不许消失**。等 UI 与桌宠收口后按顺序排。

| ID | 内容 | 状态 |
|---|---|---|
| U-25 / U-26 | 两页 UI 统一、精简、运行时参考 WorkBuddy/Kimi Code；简约≠极简，保留头像；内核核验不推给用户 | **未满足，当前主线** |
| U-27 | 学 Kimi 的信息组织、dim 的机制、提示词分层、`/` 命令与插话；禁止用“保守稳妥”伤害体验 | 未满足，长期线 |
| U-29 | 错误恢复不能把用户困住；复杂详情可用现代非模态界面，运行/设置仍页内 | 未满足 |
| U-30 | 模型行为适配与韧性执行（ds 不说人话、gpt 过度防御、注意力漂移），用配对评测证明 | 未满足 |
| U-31 | 学 Kimi Swarm，但不得冒充已复刻，不得引入第二套事件真相 | 未满足 |
| 内置提示词 | 用户提过“让 ds/gpt 更好说人话、帮模型注意力”的分层内置提示词 | **尚未在本轮审计中确认落地程度**；下一轮必须查提示词来源/顺序/字节与 A/B，不能只写一句人设 |

### 10.4 当前真实断点（2026-11-21，写这份文档时）

#### A. 肥鱼助手 UI 设计

- 外部成熟 Agent 产品调研**已完成**：`docs/AGENT-UI-RESEARCH-2026-11-21.md`（10 家、8 维度、12 条建议）。
- Kimi Code 设计系统源码深挖**未完成**：`agent-2781` 因 Kimi 月度额度用尽失败，只读到 `app.asar`/`desktop-dist` 的入口与 `ApprovalCard` 附近，**没有产出参考文档**。
- 深度重构方案**未完成**：`agent-2783` 同样因额度用尽失败，素材与角色造型已看过，但**没有写出方案**。
- 因此：`docs/UI-REDESIGN-PROPOSAL-2026-11-21.md` 与 `docs/KIMICODE-UI-REFERENCE-2026-11-21.md` **尚不存在或不可用**。不要把它们当已有输入。
- 已存在的设计素材：`docs/UI-BEAUTY-PLAN-2026-11-21.md`（k3 的“白瓷鲸屋”v2，**用户已否掉**，只作素材）、`.scratch/assistant-redesign/SPEC.md`（10-25 第四版合同，早于最新裁决，只能作历史参考）、`.scratch/assistant-surface-v2/` 的 10-25 渲染图（旧版，不是当前 UI 证据）。
- **用户最新裁决不变**：最新构建的 UI 仍不满意；要一次真正深度的美化/重构，结合 Kimi Code 的交互与视觉 + 大肥鱼形象；放开想，不要保守；卡片也要美化。

#### B. 桌宠

- 用户实机症状：桌宠移动正常，但画面是**静止单帧**，不播动画。
- 已确认事实（不是结论）：已安装 11-02 版 overlay 窗口连续 12 次 `PrintWindow` 像素差异全 0.000%；11-18 便携版 11/12 帧有 0.2–0.8% 变化；素材本身是真动画；`FrameSeqClip` 单跑能推进 39 帧；106 个 clip 全过采纳闸门。
- 已修但**未在新构建上验证**：`pet/pet_sprite.py` 增加帧准备看门狗（`PREP_STALL_MS=500`、`PREP_STALL_LIMIT=3`），修“投递丢失后签名永久占位、画面定格”的机制缺口。它是**与症状吻合的潜在缺陷修复，不是已证实的唯一成因**。
- 探头出屏：根因已定位为 `QScreen` 被 Qt 销毁后仍取几何（实机 `RuntimeError: Internal C++ object (QScreen) already deleted`），`pet/screen_host/geometry.py` 已加活屏过滤（+196/−21），3 个守卫 + 相邻 39 个测试通过。**仍需新构建实机确认不再复现。**
- 当前构建：`scripts/build_onedir.ps1 -Variant webm-chat -SkipZip` 已于 **2026-11-21 02:57 完成，`build_exit=0`**；`dist-onedir/dsh-pet-standalone-webm-chat/dsh-pet-standalone-webm-chat.exe` 已生成，主窗与 `--settings` smoke 均通过。**尚未验证新实例的动画是否真在播、探头是否不再出屏。** 构建脚本会 `Stop-Process` 运行中的桌宠，所以构建期间用户桌面可能没有实例。

#### C. 多宠碰撞（历史，已关闭）

- 用户 2026-11-21 明确更正：多宠碰撞是**好几个版本前**的事，换成 overlay 后已经解决。
- 本文件此前把压缩前的旧话当成现行需求，属于错误复活；**不得再列为待办、不得再要求测量或换架构**。
- 若将来用户重新提出，必须先取得新证据（当前 overlay 实机复现），不得引用本条旧描述。

### 10.5 后续工作顺序（硬顺序，不再反复）

**阶段 1：UI 设计定稿（当前，ops5.5 接手）**
1. 由 `claude kiro/claude-opus-5-5` 完成两件事并写成文档：
   - `docs/KIMICODE-UI-REFERENCE-2026-11-21.md`：从 `C:/Users/me/AppData/Local/Programs/Kimi Code/resources/app.asar` 与 `.../desktop-dist/assets/` 提取 Kimi Code 的**交互逻辑**（信息架构、会话/工具/审批/设置/模型页、状态与空态、键盘路径）与**视觉系统**（排版、间距、圆角、颜色、动效、组件解剖），每条给源码/CSS/JS 证据路径。
   - `docs/UI-REDESIGN-PROPOSAL-2026-11-21.md` v3：以 `PRODUCT-INTERACTION-RESET` 的交互骨架与 `UI-GAP-AUDIT` 的代码事实为约束，给肥鱼助手做**深度视觉与交互重构**；必须把“大肥鱼”的造型、配色、材质、动线做成一套设计语言，而不是换色板；必须含 21 张渲染场景的逐页规格、组件解剖、状态矩阵、机器可验的验收判据、分阶段施工顺序。**不得改代码。**
2. 我审这两份文档：与用户原话逐条对齐、与代码事实对齐、与行业共识对齐；不通过就让 ops5.5 继续深化，直到可以施工。**设计未定稿前不碰 UI 代码。**

**阶段 2：UI 分批实施**
按“令牌/基础组件 → 对话页与工具行 → 审批面板 → 设置/模型/记忆/能力页 → 空态与错误态”的顺序，每批：
- 先写/改机器守卫（颜色集合、圆角数量、行高、无标签黑话、几何对齐、无模态等）；
- 再改代码；`panel.py` 预算 8196 已满，新职责必须进协作模块；
- 跑聚焦测试 + `ruff`；
- 跑 `scripts/render_assistant_ui.py` 重渲 21 张到 `D:/dsh-pet-4.5/evidence/45/ui-shots/`；
- **我逐张亲眼看**，确认 PNG mtime 晚于最后一次 `pet/` 改动；不看图不报“修好了”。

**阶段 3：桌宠收尾**
- 等构建 exit 0 → 起一个新实例（隔离配置或用户同意后替换）；
- 验证：连续 `PrintWindow` 帧差异非零、日志无看门狗 WARNING、边缘探头不出屏、用户桌面恢复有实例；
- 若动画仍静止：按帧准备/播放器/overlay 三跳继续定位，不用“旧版缺陷”结案。

**阶段 4：无。**

- 多宠碰撞：已由 overlay 解决（用户 2026-11-21 更正），不再列入计划。
- 素材/播放架构：属于更早版本的历史议题，不列入当前计划；暂停中的 goal 不自动恢复。
- 后续新增架构议题必须先由用户明确提出，并附当前真实症状与复现证据，不得从旧对话或旧共享摘要里捡。

### 10.6 每一批的完成判据

- **视觉**：当次渲染图 + 逐项对齐规格 + 用户认可；测试绿不等于视觉合格。
- **功能**：聚焦回归先红后绿；共享模型/生命周期/打包类改动跑全量分片 `scripts/ci_shards.py`，不单进程跑长套件（Windows 有已知原生 AV）。
- **性能**：受影响路径给实测数字（命令、环境、样本量），不接受“更快/可忽略”。
- **交付**：三份证据（逐文件说明 + 性能数字 + 实机记录）；不自行 commit/push/tag/Release/PR，对外动作逐次等用户点头。
