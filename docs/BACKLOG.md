# BACKLOG —— 社区欠账、范围取舍与后续候选

> **最新主控定向复验（2026-11-18，覆盖旧在途/待撤出状态）**：DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。Rust 取消主控复验 **8+9+3 passed**；workspace 配置 **13+6+2+5 passed**，首次保存误报重启的原 11 红已修。`cargo build` 通过后显式 `PET_HARNESS_BIN` 指向当前 debug，产品 config-wire/AI-window/headless-cancel/第五态组合 **55 passed / 45.46s**；workspace+memory 12 文件 **201 passed / 15.34s**。memory 生产真 id 已接线，范围/多窗仍待审，不能写记忆闭环。以上各组不相加冒充独立全量。#270 此前 207 passed / 64.18s 仅为历史局部；关窗旧顺序 1 failed（`窗口关掉了`）→当前 3 passed / ruff 0，宽集此前 62 passed / 28.62s。用户明确否决八项与主控采纳 Astra 范围建议的来源区别不变；均不排 5.0/插件候选。证据：`D:/dsh-pet-4.5/evidence/45/H0-2026-11-18-RANGE-CORRECTION-AND-REGRESSION.md`。

> 本文件建立于 2026-10-31（4.5.0 收口第三波，`docs-backlog` 工单）：**内容来自同波次的
> `.scratch/BACKLOG.md`（225 行 / 18 条），并逐条按当前树复核过代码位置**。
> 2026-10-31 第四波（`fix-matrix-prune`）**补入 20 条**：把定案矩阵里「产品决策 / 平台待修 /
> 部分修残留」逐条落成条目（#213 #231 #242 #313 #320 #328 #337 #345 #354 #365 #368 #370 #376
> #386 #390 #398 #412 #413 #416 #419），至此矩阵里判「本版不做 / 尚未落地」的每一条都有台账出处，
> 不再只存在于 `.scratch/` 的定案报告里。**2026-10-31 第五波（`docs-final`）补入 8 条**：UI 专项四轮
> 评审留下的 6 条 P2（辨识度终审 4/7 未达标那一批，`ops5.5` 要求逐条登记）+ 内置角色素材形态
> （`issue #395`，内置只带 core 闭包 11 段）+ macOS/Linux 本地构建脚本缺素材裁剪。
> 索引表按编号顺排（**编号即条目数，索引表行数与 `## ` 条目数必须相等**，由守卫断言；2026-11-18 时是 83 条：本波 81 条 + 同日并行 lane 补的 `PR #415`/`PR #397` 两条跟进项；`issue #344a` 那条已随本波落地被删，见文末「归档」）；
> 其中 50–81 是 **2026-11-14 社区台账补登记批**（32 条，来源与批内顺序见本节索引表下那句注）。
> 2026-11-01 社区台账按当前树订正：新增 `issue #420`（`DSH_HOST` 尚未实现，属新网络/安全配置面）；
> 本地 4.5.0 尚未发布，本文件的「落地」不代表已合并 main、已发布或已向用户送达。
> **2026-11-18 范围纠偏**：本文件不再把「这一版不做」一律解释成「下一版要解决」。条目按「4.5 吸收 / 明确不采纳 / 5.0 插件候选（非承诺）/ 缺复现 / 环境 blocked」处置；明确不采纳的不写开发排期，外部环境只阻塞验证，不自动形成 5.0 功能债。当前总表见 `D:/dsh-pet-4.5/docs/status/4.5-COMMUNITY-DISPOSITION-2026-11-18.md`。
> **2026-11-18 最新否决覆盖**：用户明确不采纳并完整撤出 #270 避字、#299 手机联动、#232 专属 companion/Codex 宠物形态与联动、#156 二维码、#396 外部命令截图、#363 AI 超分/素材增强、#415 独立网易云浮控、#397 洛雪专属歌词/进度；已实现/有测试不等于采纳，均不排 5.0、不自动转插件候选。普通角色包、内置截图、通用音乐与原有 Agent 联动保留；网易云呈现/控制复用既有灵动岛，不为新播放器再造专属链。#245 新增第五路 external 快照/hook、#326 波点专属来源/媒体键/启动菜单/路径设置、A11 自主跨屏目标生成，以及 A12 常显版本/来源索引审计区与仅为该面新增的 pack 版本元数据扩张，均为**主控采纳 Astra agent2620 范围审查建议；代码撤出及定向主控复验通过，最终全量/包/实机待验**，不是用户逐项点名否决，也不是 5.0/插件候选。保留四内置 Agent、原有 custom_agents、DSH v2 外部对话、X11/贴底；保留 lrclib 通用质量修复、SMTC、foobar 与原有播放器；恢复原不自主跨屏约定，保留拖拽/抛掷跨屏及混 DPI/空洞修复；A12 保留音效运行时修复、导入与试听，不删音效 provenance 或原有包格式。本次沿用原授权范围并补 #245/#326/A11/A12/#242 当前行与对应索引；旧日期复核表是历史，凡相反承诺均作废，不作为后续排期。
> 全文档入口见 [docs/INDEX.md](INDEX.md)。

## 维护规则（先读这一节，再动手）

### 谁在什么时候往里加

- 任何人（主线、执行子代理、审查方）在做完一批工作、并写下「下一版 / 以后再说 / 等拍板 / 有意不做」
  这四个词中的任何一个时，**当场**往本文件加一节，不许只留在对话或报告正文里（AGENTS §17）。
- 执行子代理只加**自己批次产生或自己报告里点名**的条目；改别人的条目要先在自己的报告里写
  「需要谁改什么」，不要顺手改判别人的口径。
- **没有远端编号的内部技术债不进本台账**：本文件的机器守卫（`tests/test_docs_backlog.py`）要求每条 `关联远端` 带合法 GitHub `issues|pull` 编号。凡属本仓内部技术债、确实没有对应 issue 的（例如 A1 机器证据的写类不可证、`checkpoint` 失败被静默吞掉），记在 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` 的「内部技术债」节，**不要硬塞进本台账**（2026-11-15 D5 终审指出：守卫应对准可执行性而不是形式编号；当前处置是"换地方登记"，不改守卫、不改这 81 条的既有格式）。
- 加条目时五段必须齐全（`现状` / `为什么不在 4.5` / `下一版目标` / `可复用资产` / `关联远端`），
  允许某一段只有一句话，但不许空着、不许写「见上」「同前」。`下一版目标` 是历史字段名，正文写**下一动作**：
  4.5 吸收项写当前复验/修复；明确不采纳写「无，不纳入主线」；插件候选只写接口与维护者前提，不写承诺；
  缺复现写需要的最小样本；环境 blocked 写外部条件与解除方法。不得为凑五字段把不采纳项编成下一版功能。
- **`现状` 必须指到可复核的位置**（`路径:行号`、符号名 + `grep` 判据、测试名、提交号或报告章节）。
  纯印象式的「还没有 / 待实现」不算——它会被下一版当成已完成而跳过。
- **优先写符号名，行号只作辅助**：本仓的骨架文件与 `pet/context_menus/`、`pet/assistant/` 长期有并行
  批次在改，行号几小时内就会漂。凡引用骨架文件的行号，都请同时写符号名，让下一个人 `grep` 得到。

### 谁读、为什么写这么细

- **本仓不盈利、全自费、开源**。这份台账不是对外排期承诺，它服务两个对象：**下一个版本的自己**
  （半年后完全忘了当时为什么不做）和**任何接手的人**（没有原作者可问）。
  所以每条都要写到「不需要原作者在场也能开工」：给路径、符号、测试名、实测数字，不给形容词。
- 反过来，凡是没有复核依据的判断**不要**写进来——一条错的「现状」比缺一条更贵，
  下一个人会照着它判断「这块已经不用做了」。

### 与远端 issue / PR 的关系

- **远端（GitHub issue / PR）是用户与贡献者的诉求入口；本文件是维护者自己的欠账账本。**
  两者不互为真源、也不互相删除：
  - 一条 issue 判定推迟 → 在这里留一条，`关联远端` 写编号 + URL，并指向定案报告章节；
  - 一条台账有对应远端编号 → 对外回复以本文件的事实为**底稿**，但对外文案**另写**
    （草稿放 `.scratch/45-release/REMOTE-ACTIONS.md` 那类文件），台账正文不直接发给用户；
  - **远端 issue 被关闭 ≠ 台账条目可以删**；台账条目落地 ≠ 远端可以自行关闭。两件事各自走各自的流程。
- 所有远端动作（评论 / 关闭 / 合并 / 打 tag）都必须**先经用户明确批准**，本文件只准备事实。

### 什么时候删

只有三种情形允许整节删除，删除时在文末 `## 归档` 追加一行（编号 + 落地提交或测试名 + 日期）：

1. 已落地**且**有回归测试钉住；
2. 主线明确裁决「永远不做」，且理由已写进 `docs/` 的正式文档（不是只写在本文件里）；
3. 已并入 `D:/dsh-pet-src/.scratch/BACKLOG.md` 的权威表并合流完成。

另外三条禁止：

- **禁止**为了「看起来干净」删条目，也禁止把条目改写成「已完成」而留在原地——落地即删，
  状态留在归档区与提交历史里，本文件只保存**未偿债务**。
- 条目里的「不做」理由**不许压缩**（尤其 `issue #361①` 的三条）：反复翻案过的条目要在条目里保留
  原判理由，删改会被当成回归。
- 落地了一半的条目**不要删一半**：把已落地的那半写进 `现状`（带测试名），剩下的半条继续留着。

### 与其它文件的关系

- **本文件是下一版台账的唯一权威真源（唯一例外见本节末）。** `.scratch/BACKLOG.md`（被
  `.gitignore:73` 整目录忽略）只做**临时登记**：当场记一条可以写在那边，但**合并在同一个
  changeset 内完成**——搬进本文件后，那边对应小节必须同时删掉，只留一句指针。
  今天起那边正文里**不允许**再出现独立的条目小节（只许指针 + 它自己的 `## 归档`），
  由 [`tests/test_docs_backlog.py`](../tests/test_docs_backlog.py) 的
  `test_scratch_backlog_stays_a_pointer` 钉住。为什么补这条守卫：2026-11-17–11-18 两份台账各自
  归档过 `issue #344a`、各自改过 `#245`/`#326`/`#344b` 的状态，`docs/` 那份因此一度在
  「`#344b` 还缺试听」「`#400` 还缺诚实显示」这类**已经落地的旧结论**上停了几天；分叉成本是
  「下一个人照旧结论跳过一块已做的工作」。合流记录与逐条 diff 见
  `D:/dsh-pet-4.5/evidence/45/H0-W68-backlog-single-source-2026-11-18.md`。
- **上面那条的例外（也是唯一的例外）**：AGENTS.md §17 指定的**权威清单**是
  `D:/dsh-pet-src/.scratch/BACKLOG.md`（**仓库外**，表格式，2026-10-30 之后没再更新）。
  两者关系是**单向**的：本文件是本仓 / 本 worktree 的入库真源，合流方向永远是
  「本文件 → 仓外那张表」，不许反向拿仓外那张表改本文件、也不许两边各写一份。
  仓外那张表要不要废止、或改成从本文件生成（那样就只剩一份），**待主线裁决**
  （2026-11-18 H0-W68 单真源 lane 只保证「本仓内只有一份」，零仓外写入）。
- 4.5.0 的**当前施工队列**不在这里：读 `.scratch/45-release/HANDOFF.md` 与 `WORKLOG.md`（`.scratch/`，不进仓库）。

### 字段与索引（机器读法）

- 每个条目是 `^## ` 标题 + 紧跟的五个 `^- (现状|为什么不在 4.5|下一版目标|可复用资产|关联远端)：` 行，
  **顺序固定**；五个字段缺失、顺序错、或出现第六个字段即视为格式违规。
- `关联远端` 必须带**合法 GitHub URL**（`https://github.com/<owner>/<repo>/(issues|pull)/<数字>`）。
- 索引表行数必须等于条目数（多了少了都说明有人只改了半边）。
- 以上三条由 [`tests/test_docs_backlog.py`](../tests/test_docs_backlog.py) 守着；改格式先改测试再改文件。
- 第四条（2026-11-18 H0-W68）：`.scratch/BACKLOG.md` 若存在，正文里不得再有 `^## ` 条目小节
  （只许指针 + 它自己的 `## 归档`）。判据是「标题不是 `归档`/`指针` 的 `## ` 小节一个都不许有」，
  见 `test_scratch_backlog_stays_a_pointer`——它挡的是「两份真源又开始各自记一条」。
- `## 维护规则` / `## 本波复核记录` / `## 归档` 是**非条目小节**，不参与五字段校验（校验器按标题白名单排除）。
- 人按下面这张索引表**自上而下**做（排在前面的更该先解锁：先是等拍板的，最后才是纯兜底）：

| # | 标识 | 一句话 | 性质 | 卡在谁身上 |
|---:|---|---|---|---|
| 1 | `PR #383` | XFixes 输入区域已按纯函数 + X11 接线吸收（W72） | 缺陷修复 | 真 X11 会话验证 |
| 2 | `PR #299` | 手机联动：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 3 | `PR #245` | 第五路 external 快照/hook 已撤；X11/贴底与原有通道保留 | 主控采纳 Astra 建议，定向主控复验通过 | 最终全量/包/实机待验，不排 5.0/插件候选 |
| 4 | `PR #232` | 专属 companion/Codex 宠物形态与联动：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 5 | `PR #326` | 波点专属来源/媒体键/菜单/路径设置已撤；lrclib等通用链保留 | C2，主控采纳 Astra 建议，定向主控复验通过 | 最终全量/包/实机待验 |
| 6 | `PR #397` | 洛雪专属歌词/进度适配：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 7 | `PR #415` | 独立网易云浮控：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 8 | `PR #270` | 避字不采纳；207 passed 仅历史局部，后继公共配置已定向复验 | C2，代码撤出及定向复验通过 | 最终全量/包/实机待验 |
| 9 | `PR #396` | 外部命令截图后端：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 10 | `PR #156` | 屏幕二维码：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 11 | `PR #363` | 动画 AI 超分/素材增强：用户明确不采纳，旧窄实现授权作废 | C2 完整撤出，不排 5.0/插件候选 | 代码撤出及定向主控复验通过，最终全量/包/实机待验 |
| 12 | `issue #392` | 看门狗改判真实层级（1 Hz 带内自查）——**2026-11-18 A10/W72 已落地**（`pet/overlay_topmost_watch.py`，挂既有 `TickDriver`，只在非 topmost 窗压顶时重申） | 已落地 | — |
| 13 | `issue #361①` | 物理像素速度换算，判定有意不做（理由已进 `docs` 契约 §5.1，删留待主线裁决） | 有意不做 | 架构决策（长期保留） |
| 14 | `issue #361②` | 自主跨屏目标生成已撤，恢复原约定；拖抛/混 DPI/空洞修复保留 | 主控采纳 Astra 建议，定向主控复验通过 | 最终全量/包/实机待验 |
| 15 | `issue #344b` | 音效修复/导入/试听保留；额外审计区和专属版本元数据已撤 | 主控采纳 Astra 建议，定向主控复验通过 | 素材授权及最终全量/包/实机另验 |
| 16 | `issue #400` | 只剩图标「选择图片…」浏览入口（防覆盖与「当前自定义图片」诚实显示均已随本版落地） | 新 UI | 设置页面 |
| 17 | `issue #403` | `_frame_signature` 目录 `os.stat` 清理（头像兜底已随本版落地） | 防御性清理 | 主线派 `window.py` |
| 18 | `pet/updater.py` 出网缝 | 更新器/素材下载的逐跳白名单出口并入 `network_policy`（4.5 判定不能并入） | 内部债/结构 | 先移缝库出 `pet/chat` |
| 19 | `pet/library.py` rescan 预热 | 已修（分类/随机池/预热名单都补回来了）；剩真机 p95 对照、单向契约守卫、三库并发未测 | 优化（已修，余未覆盖项） | 主线（真机素材复验） |
| 20 | `issue #213` | 多屏抛掷收窄成「只在落点屏内弹射」，默认关的开关 | 产品决策 | 用户取舍 + 新开关过门 |
| 21 | `issue #231` | 直播捕获模式下 OBS 抓到黑屏（能枚举、没画面） | 平台能力 | 真机 OBS 取证 |
| 22 | `issue #242` | Codex 第五路快照/hook 不再待接；既有 custom_agents 保留，Qoder另账 | 子诉求分账 | 无恢复已撤通道计划 |
| 23 | `issue #313` | Android 版 random 动作池 | 新能力 | 移动端素材分件口径 |
| 24 | `issue #320` | 本地 TTS 接口通用化（周期气泡朗读已落地） | 新能力/隐私 | 产品拍板 |
| 25 | `issue #328` | 繁体中文 zh-TW：先立 i18n 边界 | 结构改造 | 插件化之后 |
| 26 | `issue #337` | 余额查询的自定义端点与字段映射 | 新配置面 | 产品拍板 |
| 27 | `issue #345` | 游戏模式（灵动岛挡板 + 桌宠球） | 新玩法 | 插件化之后 |
| 28 | `issue #354` | macOS 双 2x 屏跨屏：副屏左半不可用（**未定案**） | 平台缺陷 | macOS 真机 |
| 29 | `issue #365` | 单击桌宠可配置为「打开 AI 对话」 | 新配置面 | 产品拍板 |
| 30 | `issue #368` | opencode 模型前缀归一（会话头已修） | 协议待确认 | 真实 Go Key |
| 31 | `issue #370` | 经典聊天窗头像显示桌宠实时画面 | 呈现改造 | 先抽头像渲染接口 |
| 32 | `issue #376` | macOS 的音乐能力本身（死按钮已消失） | 平台能力 | macOS 真机 |
| 33 | `issue #386` | 穿透改按按钮 / 右键（现在是窗口级二值） | 新交互面 | 先定真值表 |
| 34 | `issue #390` | WorkBuddy / CodeBuddy 官方适配（通用通道已能自接） | 新能力 | 产品拍板 |
| 35 | `issue #398` | 待办提醒增加「把桌宠带到前台」 | 新交互面 | 与免打扰口径对齐 |
| 36 | `issue #412` | Linux Wayland 逐像素穿透自锁（已立项，起点 PR #383） | 平台缺陷 | Linux 真机 + 主线拍板 |
| 37 | `issue #413` | 素材补全与「检查文件完整性」入口 | 新 UI | 完整性口径 |
| 38 | `issue #416` | 主动发起且可回应的会话回合 | 新能力 | 回合语义（steering 契约） |
| 39 | `issue #419` | 多显示器拖动：`allow_cross_screen` 默认关是否维持 | 产品决策 | 主线拍板 |
| 40 | `pet/assistant/pet_voice.py` 执行授权那句 | 桌宠代言看得见写授权、看不见执行授权（执行确认卡不是面板子窗） | 交互面补全 | 主线派 `pet/chat/` 批次 |
| 41 | `issue #395` | 内置角色是否该带全量随机动作（现在只带 core 闭包 11 段，随机动作走素材包） | 产品决策 | 主线拍板 + 素材包口径 |
| 42 | 助手措辞与内置配方取向 | 「配方」/「干活」/空态与 8 条 git+pytest+python 配方全是开发者口吻 | 产品决策 | 产品拍板（受众口径） |
| 43 | 助手三个自称未统一 | 同屏「肥鱼助手」/「助手」/「肥鱼」/「AI 对话」四种叫法 | 产品口径 | 先定一个称呼再改词表 |
| 44 | macOS/Linux 本地构建脚本 | `build_macos.sh` / `build_linux.sh` 无素材裁剪（CI 干净、本地脏） | 打包债 | 抽共用脚本 + mac/linux 真跑 |
| 45 | `agent_progress` 读类完成词 | 「读完」不是读类专属；今天不可达，改 `SOBER_TOOLS` 即红 | 内部债（触发式） | 改 `SOBER_TOOLS` 时一并处理 |
| 46 | 助手回合的实时动作行与「蓝领女仆」构图 | `turn_header.TurnHeader`、96px 品牌栏、按需会话库、顶部设置分类和模型工作区分栏已落地；模型次行与滚动页裁切已修 | 已实现并定向验收 | 真实 Windows QPA 多轮证据 `.scratch/45-release/ui-k31pro-20261220/` 与 `.scratch/45-release/ui-k31pro-bold-20261220/`；`tests/test_assistant_turn_rail.py`、本轮 470 项相关回归 |
| 47 | 历史页选中行的两颗按钮 | 选中/悬停时同一行同时画 `⋯` 与 `×`，删除与「更多」等权 | 观感 | 主线派 `pet/assistant/` 批次 |
| 48 | 设置首屏「高风险」组头 | 860×580 下组头被页脚压住，看不到那半句代价说明 | 布局缺陷 | 主线派 `pet/assistant/settings.py` |
| 49 | `issue #420` | 桌宠尚不读取 `DSH_HOST`，启动/探测/开页仍固定环回地址 | 新网络/安全配置面 | 主线定网络边界 + 专项验收 |
| 50 | `PR #439` | macOS 副窗物理原点补 DPR 换算（#354 的现成另一修法，与本树机制互斥） | 平台缺陷修法 | macOS 真机 + 主线裁决 |
| 51 | `PR #445` | 网易云歌词进度同步，造第二个位置源，与 B1/#417 抢面 | 音乐链/需重做 | 主线定位置源口径 |
| 52 | `PR #449` | macOS 版播放器音乐联动（25 文件），mac 取词链是新能力 | 平台新能力/需重做 | mac 真机 + 产品拍板 |
| 53 | `PR #448` | AstrBot 第五个 Agent 通道（`#391` 的唯一载体），与 B2 抢 `__init__.py` | 新能力/需重做 | 主线定通道主副 |
| 54 | `issue #315` | 切默认音频设备跟随：批报告称已修、C2 判不做 | 平台缺陷（两源冲突） | 主线裁决 + 真机切设备 |
| 55 | `issue #338` | 歌词冻结后已能推算，剩「相位漂移让冻结永不成立」盲区 | 音乐链判据 | 主线（无远端证据不扩面） |
| 56 | `issue #434` | mac 电源探针恒 AC；T1 档已不再按电源升速，剩答复口径 | 平台口径 | 主线裁决 |
| 57 | `issue #450` | 非中文音色被判「已下架」+ 第三方音色接入（`#446` 同根） | 语音配置面 | 产品拍板 |
| 58 | `issue #377` | 内存回收失败原因已分组，剩「清理范围」明确不做（C2 判据已过期） | 产品口径 | 主线答复口径 |
| 59 | `issue #391` | AstrBot 接入诉求本身（载体 `PR #448`） | 新能力 | 与 `PR #448` 同批裁决 |
| 60 | `issue #275` | macOS legacy 拓扑：拖不动 / 无气泡 / 菜单不弹 | 平台能力 | mac 真机 |
| 61 | `issue #286` | Win11+150% 与 26H2 双显卡「进程正常但不可见」根因（`#429` 同族） | 平台缺陷 | 该环境真机 + 日志 |
| 62 | `issue #389` | Hyprland/XWayland 默认拓扑吞点击、mask 语义不成立 | 平台能力 | Linux 真机 + 排在 `#412`/`#383` 之后 |
| 63 | `issue #399` | macOS 全屏应用盖住桌宠（Spaces 语义） | 平台能力 | mac 真机 |
| 64 | `issue #433` | legacy + 150% 气泡锚点错位 | 呈现缺陷 | 150% 真机复现 |
| 65 | `issue #437` | 合成窗右键菜单点外部不关闭 | 交互缺陷 | 真机交互复现 |
| 66 | `issue #404` | 开音乐监听后 CPU 100%（`#405` 同文） | 性能缺陷 | 真实环境复测 |
| 67 | `issue #438` | SMTC/WinRT 查询期间持 GIL | 性能缺陷 | WinRT 层改造 |
| 68 | `issue #421` | CEF 游戏启动器的 H5 URL 被当成歌名 | 取词噪声 | 产品口径（URL 启发式） |
| 69 | `issue #385` | 素材下载后重启仍不识别 | 缺陷待复现 | 真实包 + B4 口径复现 |
| 70 | `issue #423` | 外部 DSH 插件要求回复走桌宠语音 | 新联动 | 桥协议 + 脱敏口径 |
| 71 | `issue #442` | 聊天窗不可见时用气泡显示回复 | 新呈现能力 | 产品拍板 |
| 72 | `issue #425` | 拉取模型列表 | 新配置面 | 产品拍板 |
| 73 | `issue #428` | 设置页信息架构（「找不到自定义 API」） | 信息架构 | 产品拍板 + IA 判据未定（骨架余量 2026-11-29 已回到 50 行，不再是阻断理由） |
| 74 | `issue #431` | 自建 HTTP TTS 后端（端点 + 字段映射） | 新配置面 | 与 `#320` 同批 |
| 75 | `issue #441` | 依赖管理迁 uv（剩锁文件 + 三端构建那一半） | 工程提案 | 构建线 |
| 76 | `issue #443` | 设置页「导入角色包」入口 | 新 UI | 素材页 + 安装事务 |
| 77 | `issue #451` | 「只沿任务栏跑」的移动模式 | 新行为策略 | 产品拍板 |
| 78 | `issue #430` | 图片气泡要不要朗读（产品口径） | 产品口径 | 主线拍板 |
| 79 | `issue #373` | 「某些角度两条尾巴」needs-info | 待信息 | 报者补动作名/帧号 |
| 80 | `issue #378` | 「大肥鱼的大小变 bug」needs-info | 待信息 | 报者补截图与动作 |
| 81 | `issue #384` | 「最右边点不到」needs-info | 待信息 | 真机复现 |
| 82 | `PR #415` | 最小浮条/频谱/四形态/皮肤不采纳；旧补视觉承诺作废 | C2，代码撤出及定向复验通过 | 最终全量/包/实机待验；复用既有灵动岛 |
| 83 | `PR #397` | 洛雪专属歌词/进度不采纳，标题源不再补接 | C2，代码撤出及定向复验通过 | 最终全量/包/实机待验；通用音乐保留 |
| 84 | `规格 #14` | 多连接多模型：**删除连接的入口**（本版按裁定只加不减） | 4.5 按裁定保持不加；三条口径未定 | 若做，先定「在用连接不许删」等三条 |

> 50–81 号是 **2026-11-14 社区台账补登记批**（`evidence/45/D4.5-BACKLOG-BACKFILL-2026-11-14.md`）：
> 来源是 4.5 的社区 issue / PR 处置汇总（`evidence/45/4.5-COMMUNITY-DISPOSITION.md` §3/§4/§5 与
> `evidence/45/c2-triage/raw/triage.tsv`）。批内顺序自成一条线（先等主线裁决的冲突项，再平台真机，
> 再新能力/新 UI，最后 needs-info 兜底）；批内编号不重排既有 1–49。

---

## issue #420 `DSH_HOST` 环境变量与 dsh web 地址配置

- 现状：2026-11-01 社区台账复核新增；当前本地 4.5.0 未发布。对当前可搜索树检索 `DSH_HOST` 无命中；`pet/harness_launcher.py::_default_port` 只读取并校验 `DSH_PORT`，`_find_launch_command` 的 `tail` 明确传 `web --host 127.0.0.1 --port ...`（本轮 `:631`），`is_running` 使用 `socket.create_connection(("127.0.0.1", ...))`（`:110`），复用/启动后的开页 URL 也固定 `http://127.0.0.1`（`:1385` / `:1412`）。因此桌宠侧尚未实现 host 配置，不能因 dsh 自身支持 `--host` 或子进程继承环境就宣称本请求已满足。
- 为什么不在 4.5：这不是现有端口读取的缺陷修正，而是新增网络/安全配置面。监听地址、客户端探测地址和浏览器访问地址不是同一语义；允许非环回地址会改变原有仅本机服务的暴露边界，也会牵动认证链接、代理与日志脱敏契约。收口期不直接把一个环境变量透传成监听地址；先由主线明确需求是本机绑定还是连接其他主机，并评估授权与默认边界。
- 下一版目标：先形成明确的地址契约与风险裁决，保留现行默认环回行为；分别定义启动绑定、连接探测、浏览器入口的职责、非法值的可见失败和与 `DSH_PORT` 的组合语义。若决定支持，再以当前启动/复用/认证恢复链为验收范围，验证默认行为不变、合法配置按契约生效、错误配置不静默改地址，且日志/UI 不出现认证凭据；真实网络行为必须在获准的目标环境验收，不以字符串测试替代。
- 可复用资产：`pet/harness_launcher.py::_default_port` 的环境变量校验/警告、`_find_launch_command` 的启动收口、`is_running` 的端口探测，以及 `tests/test_harness_launcher.py` 的启动/复用/认证链接/脱敏用例；`AGENTS.md` 的 dsh web token 生命周期约束与 `docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md`。本轮仅作本地静态核查，没有开放监听、连接远端或修改产品代码。
- 关联远端：issue #420 https://github.com/MerZlin/dsh-pet-indesktop/issues/420 ；来源为本轮用户要求的社区台账订正（2026-11-01），状态为下一版待评估，阻塞为网络边界裁决与专项验收。事实草稿见 `.scratch/45-release/fragments/community-final-draft.md`；本轮未查询远端状态、未回复、未关闭，也未承诺排期。

## 本波复核记录（2026-10-31 第三波 `docs-backlog`）

搬到 `docs/` 时逐条按**符号名** `grep` 复核了当前树。实测结论分三类：

**① 随本版落地的（条目已收窄，不删）**

| 标识 | 原判断 | 当前树实测 | 处置 |
|---|---|---|---|
| `issue #400` 设置页那一半 | 「设置页一点保存就把手写路径冲成 `auto`」 | **已落地**：`pet/settings_domains/island_icon.py`（98 行，`build_select` `:92`、`value()` `:85`、`IslandIconSelect.load()` `:72`）由并行批次新增，`pet/modern_settings_dialog.py:472` 改调 `build_select(self, island_cfg.get("icon"))`、保存链 `:2401` 改成 `self.island_icon_select.value()`（不再是 `currentData()`）；回归 `tests/test_island_icon_settings_preserve.py` 4 条 | 条目重写：只剩「选择图片…」入口与「当前自定义值的诚实显示」 |
| `issue #403` 未采纳/不可解码段的兜底 | 「失败分支只摘在岗记录并续泵，占位符停在 loading」 | **已落地**：`pet/context_menus/shared.py` 的 `_AnimationIconApplier.on_ready`（`:262`）在 `_AnimationIconFailure`（`:274`）与空图（`:277`）两条分支都收口到 `_note_thumbnail_missing`（`:245`）→ `_apply_thumbnail_fallback`（`:133`）/ `_thumbnail_fallback_icon`（`:114`）；回归 `tests/test_animation_menu_thumbnail_fallback.py` 9 条。且「索引声明了但采纳闸门拒收的段」经取证判定**根本不产生菜单叶子**（`_prune_to_playable()` + 每处 `build_categories(...)` 入参都是 `lib.names()`）⇒ 那半条定案为「不适用」 | 条目重写：只剩 `_frame_signature` 的目录 `os.stat` 清理 |

**② 行号已漂、已改正的**

| 位置 | 原稿 | 本波实测 |
|---|---|---|
| Linux 穿透 import | `pet/overlay_window.py:55` | **`:56`**（`from .platform_passthrough import QtPixelInputController` 同处；控制器实例化在 `:405`） |
| 图标下拉回写 | `pet/modern_settings_dialog.py:2404` 按 `currentData()` | **`:2401`** 改成 `value()`；下拉装配在 `:472`（原 `:468-485` 的项表搬到 `pet/settings_domains/island_icon.py`） |
| 代表帧接线 | `pet/sprite_menu_facade.py:271` | **`:270-272`**（import `:270`、调用 `:272`） |
| 角色头像图标现成调用点 | `pet/context_menus/shared.py:1037` | **`:1060`**（`add_spawn_pet`），另有 `:122` 一处；该文件长期被并行修改，**按符号 `pet_avatar_menu_icon(` 检索，不要读行号** |
| 动作音效四判据接线 | `pet/action_sound_wiring.py:112-115` | **`:132-141`**（`install()` 里 `speech_busy`/`music_busy`/`click_busy`/`quiet` 四条 lambda），起播出口 `clip_started()` 在 `:149` |
| 动作音效取键三函数 | `pet/action_sound_wiring.py:33-52`（`_character`/`index_for`/`key_for`） | **`:51` / `:60` / `:66`**（文件本身长长了） |
| OCR 子进程协议两函数 | 只写符号 | 补路径：`pet/screen_capture/ocr.py:268 worker_command()`、`:446 blocks_from_payload()` |
| 骨架预算（`PR #270` 的阻断依据） | `pet/modern_settings_dialog.py` 实测 2690、余量 0 | 本波实测 **2678 / 2690（余量 12）**——并行批次刚把它减了 12 行，`+8` 现在放得下；该文件仍在被改，落 PR #270 之前必须**重新量一次**再判。**现行（2026-11-29 C 线第三刀后）：2621 / 2671，余量 50**，见本节下面的预算注 |

**③ 复核后仍然成立的**（逐条 `grep` 过，符号与行号都对得上）：`pet/overlay_shell.py:4777 _sync_drag_projection`、
`pet/sprite_physics.py:126 _advance_thrown` / `:167 _apply_flight_speed`、`pet/pet_sprite.py:542 standing_rect` + `:548`
实机反馈注释、`pet/sprite_behavior.py:1571 _plan_move` / `:1716 _bounds_of`、
`pet/settings_pet_controls.py:502-508`（legacy 置灰）+ `:509-513`（音量行在置灰块**之外**）、`pet/settings_interaction.py:58`、
`pet/screen_host/host.py:48 BehaviorController(`、`pet/overlay_shell.py:1046 PetSprite(`、`pet/window.py:1530 _switch` /
`:1607` / `:1633`、`pet/action_sound.py:70 INDEX_TTL_S`、`pet/config.py:775 island_icon_looks_like_path` / `:829` 归一化分支、
`pet/config.py:1497` foobar 默认关注释、`pet/music/lyric.py:598 _as_lyrics` / `:677 _fetch_from_lrclib`
（**订正 2026-10-31**：原文还写着 `:689` 绕过质量判据，`lrclib-quality` 批已修，`_fetch_from_lrclib` 现在也走
`_as_lyrics`，见 §`PR #326` 与 `fragments/lrclib-quality.md`）、
`pet/library.py:694 _prune_to_playable`、`pet/animation_thumbnail.py:53 representative_frame_index` / `:235 decode_representative_frame`、
`pet/window.py:1901 _frame_signature`（`:1930 os.stat(clip_path)` 仍在）、`pet/agent_link/__init__.py` 6340 行、
`pet/vision.py:470 ask_about_screen` 签名 + 三个调用点（`pet/window.py:3523`、`pet/overlay_shell.py:2985`、
`pet/screen_capture/vision_bridge.py:101`）、`tests/win_visibility_diag.py` 存在。

> **2026-11-14 判预算一律以测试常量为准**：本文件里凡是「预算 2690 / 余量 12」这类记载，都是各批当时的
> 快照。`pet/modern_settings_dialog.py` 的预算常量现在已随 DSH 外部对话入口 +4 行校准为
> **2694**（`tests/test_architecture.py:324`，同日实测 2694），因此「2678 / 2690」那组数字今天既不成立也不
> 代表有余量——量预算只读 `tests/test_architecture.py` 的 `*_PY_LINE_BUDGET` 并现场 `wc -l`。

> **2026-11-29 · 骨架预算现行读数（上面那几条里的「2694 / 余量 0」是历史快照，不要当今天的值）**：
> `pet/modern_settings_dialog.py` 在「C 线第三刀」（`AGENTS.md` 记 2026-11-27 的改动；落到本工作树是
> 2026-11-29 02:03）里，把「桌宠」与「菜单」两个域的装配整块搬进 `pet/settings_domains/deskpet.py`（101 行）
> / `menu.py`（84 行），骨架各留一行原地委派 ⇒
> `wc -l` 实测 **2621**，预算常量 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET` 同批按「实测 + 50 行余量」
> **下调 2694 → 2671**（`tests/test_architecture.py:324`）⇒ **余量 50**；守卫 `tests/test_settings_domain_split.py`。
> 本文件里凡是写「2694 / 2694（余量 0）」「2678 / 2690（余量 12）」的句子，都是**各自批次当时的读数**，
> 一律以常量 + 现场 `wc -l` 为准。**余量回来不等于可以往骨架加行**：新增设置行/控件仍先落
> `pet/settings_domains/` 或对应 owning 模块（同一口径见 `docs/SETTINGS-CHANGE-GATES.md` 顶部指针）。

### 2026-11-18 H0-W68：与 `.scratch/BACKLOG.md` 的合流（单真源）

按用户口径「4.5 不许把任何东西留给 5.0，也不许留两份真源」，把 worktree 侧
`.scratch/BACKLOG.md` 里**更新的结论**并进本文件，然后把那一份降成指针。逐条 diff
（原来两边各写什么 → 现在写什么）与实跑证据见
`D:/dsh-pet-4.5/evidence/45/H0-W68-backlog-single-source-2026-11-18.md`。

| 标识 | `.scratch/` 原写 | 本文件原写 | 现在（本文件为唯一真源） |
|---|---|---|---|
| `PR #245` | 聊天窗贴底计时器**已独立落地**（`ScrollPin` + `test_chat_scroll_lifecycle` 8 passed） | 仍写「先收独立的窄 PR：聊天窗贴底计时器」 | 现状记已落地（两窗 `ScrollPin` 的建/取消/请求行号），下一版目标划掉该半，只剩 Codex 通道与 X11/macOS |
| `PR #326` | lrclib 缺陷「已不在树上」，位置 `lyric.py:914/:1005/:1035`；只剩波点本体 | 已写 2026-10-31 修好，但没给复核位置 | 现状补 2026-11-18 复核位置与 `bodian` 0 命中 |
| `issue #361①` | `docs` 契约 §5.1 已补上 ⇒ 满足删除条件，删留待裁决 | 仍写「`docs/` 没有记载，需要补一句」 | 现状改成「§5.1 已存在且留了三条原判理由」，并写明「删还是留待主线裁决」 |
| `issue #400` | 设置页那一半已落地；骨架 2694 / 2694 | 现状已一致，但「为什么不在 4.5」还写 2678 / 2690、余量 12 | 两处都改成当时的实测 2694 / 2694、余量 0（**2026-11-29 现行：2621 / 2671、余量 50**） |
| `issue #403` | 头像兜底已落地（`:265`/`:271`/`:276`） | 已落地（`:262`/`:274`/`:277`），`_frame_signature` 记 `:1901`/`:1930` | 行号按今天重测（`:276`/`:279`；`_frame_signature` `:1913`、`os.stat` `:1942`），一律符号优先 |
| `PR #270` | 预算实测漂移（6775 等） | 记「落地后 6777 / 6782（余量 5）」 | 追加「2026-11-18 晚实测 6782 / 6782（余量 0）」 |
| `issue #344b` | 导入/试听 2026-11-18 **全部落地**，只剩素材；mp3/ogg 定案不做 | 仍写缺「素材 + 逐段试听」两件，并把 mp3/ogg 支持列进下一版目标 | 现状改成已落地（导入/试听/索引导出/契约 §九，骨架 +0 行），缺口只剩素材与授权；mp3/ogg 记作定案不做 |
| 后台目标的调度触发 | 2026-11-17 已落地 → 整节删除入归档 | 本文件从来没有这一节 | 归档区补一行（`goal_schedule` + `goal.submitWindow` + `test_scheduler_goal_submit` 2 例） |
| `issue #344a` | 2026-11-17 整节删除入归档 | 2026-10-31 已归档（同一结论） | 两边结论一致，不动 |
| d33「助手 UI 双评审剩下的四条」 | 2026-11-17 判定 ① 已落地、②③④ 未做 | 本文件没有这一节（无远端编号） | 2026-11-18 W66-B1..B4 把 ②③④ **全部**落地 ⇒ 归档区补一行，不新开条目 |
| 缺省验证档（`verify-artifacts`） | 记「二进制已到位、e2e 待主控实跑」 | 本文件没有这一节（无远端编号） | 判据转真 + 本轮**实跑 3 例全绿**（真二进制 + 真面板），归档区补一行；另记 W30-N07 已撤销「缺省补产物档」这条默认 ⇒ 该节前提本身不成立 |
| 助手空态欢迎块（C3 评审批 B P7） | 2026-11-14 登记「待 owner 拍板，需新开 issue」 | 本文件没有这一节 | 用户 2026-11-18 已拍板「上留白 = 一条内容轴」，`tests/test_assistant_empty_state_padding.py` 2 例本轮实跑全绿 ⇒ 归档区补一行 |
| 视频输入（`inputVideo`） | 2026-11-17 登记「字段已落盘、链路与开关都没有」 | 本文件没有这一节 | **无远端编号，按本节「没有远端编号的内部技术债不进本台账」转出**，改写进 `D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` §六（本轮已写） |

**留给人拍板的两件**：① `issue #361①` 删还是留——「已满足删除条件」与「不做理由不许压缩、
删改会被当成回归」两条规矩对同一条给出相反答案，本轮只补证据、不替人裁决；
② AGENTS §17 把 `D:/dsh-pet-src/.scratch/BACKLOG.md`（**仓库外**）叫「权威清单」，而本文件是
入库真源——两份都自称权威。本轮只保证「本仓内只有一份真源」；仓外那张表的合流方向仍是
「本文件 → 那张表」，要不要废止仓外那张表得由主线定。

### 2026-12-11 转出登记（e2e 取证口径）

同一条规矩的又一次适用：`tests/product_e2e_manifest.py` 现行取证口径看不进约 107 条真 e2e
（67 跨文件帮手 + 5 模块级绑定 + 23 条子进程脚本文本 + 12 条类内方法，例
`tests/test_assistant_context_ring_real_harness.py::Harness.__enter__` 里的
`HarnessClient.open_stdio`）。**无远端编号**，所以不在这里开条目——正文登记在
`D:/dsh-pet-4.5/evidence/45/RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` §六「内部技术债」，
归因材料 `D:/dsh-pet-4.5/scratch-recover/MANIFEST-UPDATE-FIX-20261211.md` §3.5/§5.2。

| 标识 | 原登记 | 现在 | 转出到 |
|---|---|---|---|
| 现行 e2e 取证口径的覆盖面（约 107 条真 e2e 看不进；本批不扩，理由是工具覆盖面而非产品行为） | 2026-12-11 `MANIFEST-UPDATE-FIX-20261211.md` §5.2 报告正文 | 本文件不开条目 | `RELEASE-KNOWN-LIMITATIONS-2026-11-14.md` §六（本轮已写），下一版扩法见该条「下一步动作」 |

---

## PR #383 Linux/XWayland 输入区域改由 XFixes 判定（feat(overlay): linux-xwayland-input-region）

- 现状：缺陷**仍在树上**。`pet/overlay_window.py:56` 仍 `from .platform_passthrough import QtPerPixelInputController`（控制器实例化 `:405`），非 Windows 一律走「轮询 `QCursor.pos()` 决定整窗穿透」；`pet/platform_passthrough.py` 的模块 docstring（`:7`）仍把 Linux 算在覆盖范围。PR 描述的 XWayland 自锁（穿透态 ⇒ 合成器不再投递指针 ⇒ 光标位置陈旧 ⇒ 输入区域永不开）在当前形态下结构性成立。PR 的 597 行只在 Linux/`xcb` 执行（`platform_uses_x11_input_region()` 里有 `sys.platform.startswith("linux")` 与 `platformName() == "xcb"` 两道门），Windows 发布包里是死代码。`pet/platform_x11_input.py` 与 `tests/test_platform_x11_input.py` 在当前树**都不存在**（本波 `ls` 实测）。**2026-12-13 勘误（P3 文档闭环，按当前代码复核；旧的 `ls` 结论据此作废，上面这句原文保留作历史）**：两个文件现在**都在树上**——`pet/platform_x11_input.py` 411 行（docstring 首行「XFixes 输入形状的实际落盘层（4.5 A1，PR #383）」），`tests/test_platform_x11_input.py` 203 行 / 10 个 test 函数（`test_non_linux_is_dead_code` 按 3 个平台参数化）。接线也在：`pet/platform_passthrough.py:66` 已 `from . import platform_x11_input`，`_apply_through`（`:151`）先试 `_apply_region`（`:287`）→ `platform_x11_input.apply_input_region`（`:318`），落盘失败才退回整窗开关。所以「非 Windows 一律走轮询 `QCursor.pos()` 决定整窗穿透」只剩 macOS 与 X11 回退态成立，X11/XWayland 的命中测试已经在 X 服务器侧做。引用行号也漂了：`overlay_window.py` 的 import 在 `:60`、`QtPerPixelInputController` 实例化在 `:460`。旧函数名 `platform_uses_x11_input_region()` 当前树零命中，现行门是 `platform_x11_input.available()` 里的 `sys.platform != "linux"`（`not-linux`）与无 `DISPLAY`（`no-display`）两条。**仍然成立的那半**：Windows 上它是死代码，真机证据只在 Linux——`platform_x11_input.py` 的 docstring 明写本机（Windows）调用序列只用注入假后端验过。
- 为什么不在 4.5：① 发布平台是 Windows，本地只能拿到「import 安全 + 纯函数单测」，拿不到任何行为证据；② 它是**输入区域来源的设计更换**（从轮询光标改成按帧像素轮廓服务端判定：离屏渲染 + alpha 阈值 16 + 矩形合并 + 两级缓存 + 共享 X 连接引用计数 + `BadWindow` 处理器），按仓库风险分级属「平台分派 + 生命周期 + 共享状态」，要双门（独立静态审 + 真跑），而真跑只能在 Linux；③ 作者自登 4 条未验证（macOS 未实机、原生 Wayland 缺陷未修、多屏未验、CI headless 结构上不能覆盖真实鼠标跨应用投递）；④ 与本版对 `issue #361` 用的是同一把尺子（HANDOFF §7：若属大改，必须记录「不修的技术理由」和下一版处置）。
- 下一版目标：作为**输入/穿透专项首批候选**落地，起点就是这份 PR，不需要重做。落地前须拿到两件：① 作者那台 GNOME/Wayland + xcb 会话上两窗口探针的复跑输出；② 「1:1 掩码」与「2px 自适应」的取舍口径（按 PR 报告 §6.5 的结论定）。另加一条产品面：原生 Wayland 会话下若走不到 XFixes，应在 `platform_uses_x11_input_region()` 的说明里给出用户可见提示，而不是静默回落。
- 可复用资产：`pet/platform_x11_input.py` 整块（597 行）与 `tests/test_platform_x11_input.py` 11 例（其 docstring 声明不建真实 X 连接，Windows 上大概率可跑，合并时须实跑确认——`ctypes.util.find_library` + `CDLL` 在控制器**构造**路径上，不在 import 期）。**2026-12-13 勘误**：当前是 10 个 test 函数 / 12 个用例（`test_non_linux_is_dead_code` 参数化 3 次），文件已在树上，不再是待合并的 PR 侧资产；`PetSprite.input_revision()` 的「帧/位置/缩放/旋转/Q 弹/DPR 打成可比较代次」思路适合任何「每帧重算平台资源」的场景；`Xlib BadWindow` 吞窗口销毁竞态的处理器是必踩坑的现成解。
- 关联远端：PR #383 https://github.com/MerZlin/dsh-pet-indesktop/pull/383 ；定案与作者回复草稿见 `.scratch/45-release/fragments/matrix-prs-B.md`「## PR #383」。**需主线拍板**（分片建议转下一版），本轮零远端动作。

## PR #299 手机桌宠联动电脑端 DSH（feat(android): dsh-link）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W72/W73 曾实现电脑端 pair/status/revoke、手机入口与状态源，见 `D:/dsh-pet-4.5/evidence/45/H0-W73-G6-video-and-a2-status-2026-11-18.md`；这是历史实现，不是采纳证据。
- 为什么不在 4.5：手机联动整体不采纳，不再以电脑侧窄实现或 Android 未验作为留存/补做理由。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：手机专属协议、入口与配置；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #299 https://github.com/MerZlin/dsh-pet-indesktop/pull/299 ；原始定案来源 `.scratch/45-release/fragments/matrix-prs-A.md`「## PR #299」保留；其中“需先定脱敏口径再评估”是旧承诺，已被本次明确不采纳取代。本轮零远端动作。

## PR #245 Codex 联动 + X11 + 聊天窗贴底回调（feat(agent-link) / fix(overlay) / fix(chat)）

- 现状：主控采纳 Astra agent2620 范围审查建议；新增第五路 external 快照/hook 代码已撤，定向主控复验通过，最终全量/包/实机待验；`H0-W74-full-suite-reds:34-41` 证明 W71 Codex→W74 external 为同链改名。旧不存在/窄吸收/下一版再接结论作废。
- 为什么不在 4.5：新增第五路属于范围扩张；不是删除所有外部 Agent 能力。保留四内置 Agent、原 custom_agents（历史 commit `37131438`，2026-08-31）、DSH v2 外部对话、X11 与聊天贴底。
- 下一版目标：无已撤范围的未来实现计划，不排 5.0/插件候选。按主控采纳范围审查建议的代码撤出与保留边界定向复验已通过；最终全量/包/实机待验；不是用户逐项点名，不以隐藏/默认关/改名替代撤出。
- 可复用资产：X11/贴底修复与既有通用联动机制保留；原 PR、W71/W74 及 ScrollPin 记录作为历史依据，新增快照/hook 不留作候选。
- 关联远端：PR #245 https://github.com/MerZlin/dsh-pet-indesktop/pull/245 ；定案与作者回复（含「请拆出聊天贴底窄 PR」的原话）见 `.scratch/45-release/fragments/matrix-prs-A.md`「## PR #245」。

## PR #232 可选 Codex 桌宠版本（feat: codex-companion）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W71/W74 曾实现 `pet/companion_form.py`、companion id 与 external 改名，旧“不存在”快照及“普通 companion 形态已吸收”授权均已过期；原始 PR 与生产接线须对应核对。
- 为什么不在 4.5：不是只拒绝第二产品壳；专属形态与联动逻辑一并否决，改中性名不等于撤出。普通角色包机制与原有通用 Agent 联动保留；#245 第五路 external 快照/hook 为主控采纳审查建议，代码已撤且定向主控复验通过，保留四内置/custom_agents/DSH v2/X11/贴底，不伪称用户逐项点名。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：专属 companion/Codex 宠物形态及联动；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #232 https://github.com/MerZlin/dsh-pet-indesktop/pull/232 ；定案与拆 PR 请求原文见 `.scratch/45-release/fragments/matrix-prs-A.md`「## PR #232」。

## PR #326 波点音乐歌词来源 + 切歌/暂停（feat(music): bodian）

- 现状：主控采纳 Astra agent2620 范围审查建议；波点专属来源、媒体键、启动菜单和路径设置代码已撤，定向主控复验通过，最终全量/包/实机待验。W71/W74 已实现/有测试不等于采纳，旧不存在/已吸收/下一版补接结论作废。
- 为什么不在 4.5：新增播放器专属适配不是当前通用音乐闭环；lrclib 通用质量修复不在撤出范围，SMTC、foobar 与原有播放器保留。
- 下一版目标：无已撤范围的未来实现计划，不排 5.0/插件候选。按主控采纳范围审查建议的代码撤出与保留边界定向复验已通过；最终全量/包/实机待验；不是用户逐项点名，不以隐藏/默认关/改名替代撤出。
- 可复用资产：保留 lrclib 统一质量闸/缓存修复和原有通用音乐链；波点原 PR 与 W71/W74 报告仅作历史和精确撤出依据。
- 关联远端：PR #326 https://github.com/MerZlin/dsh-pet-indesktop/pull/326 ；定案与作者回复（含「manifest 对账会让应用起不来」的原话）见 `.scratch/45-release/fragments/matrix-prs-A.md`「## PR #326」。

## PR #397 洛雪音乐歌词同步 + 设置开关（feat(music): lx-music-lyric-sync）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W68 曾实现 `pet/music/lxmusic.py`、本地开放服务优先源与 `lxmusic_enabled`，见 `D:/dsh-pet-4.5/evidence/45/H0-W68-lx-and-netease-2026-11-18.md`；旧“补充源待接/优先源已采纳”承诺均作废。
- 为什么不在 4.5：不为新播放器再造专属链；本地服务、补充源和窗口标题替代路径均不作为待补功能。通用音乐保留。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：洛雪专属歌词/进度源、开关及设置接线；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #397 https://github.com/MerZlin/dsh-pet-indesktop/pull/397 ；定案与作者回复见 `.scratch/45-release/fragments/matrix-prs-B.md`「## PR #397」。

## PR #415 网易云音乐悬浮控制器（feat(music): netease-floatbar）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W68 曾实现 `pet/music/floatbar.py` 226×38 最小浮条与公开 now_playing 动作，见 `D:/dsh-pet-4.5/evidence/45/H0-W68-lx-and-netease-2026-11-18.md`；“最小版已采纳”授权作废。
- 为什么不在 4.5：最小浮条也完整撤出，不是只拒绝频谱/四形态/皮肤。网易云呈现/控制复用既有灵动岛，不换名再造窗口或播放器专属链。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：独立网易云浮控及配置/建窗/生命周期接线；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #415 https://github.com/MerZlin/dsh-pet-indesktop/pull/415 ；定案与作者回复见 `.scratch/45-release/fragments/matrix-prs-B.md`「## PR #415」。

## PR #270 桌宠自行移动时避开压住汉字（feat: text-avoid）

- 现状：用户明确不采纳。#270 已撤生产接线与专属模块，主控局部复跑 207 passed / 64.18s、ruff 0，`pet/` 零 `text_avoid` 命中且专属模块消失；后继公共配置定向复验已通过，仍不是最终全量/最终包验收。历史误接入/性能记录见 `D:/dsh-pet-4.5/evidence/45/H0-W67-text-avoid-2026-11-18.md`；旧“当前仍有接线/待撤”状态由本行取代。
- 为什么不在 4.5：用户早已否决，低成本 caret 与 OCR 两档均不采纳；W67 默认开启是范围事故，不因已写代码/测试翻案。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。当前只复验新批公共配置不重新启用旧键、保住拖拽/抛掷/移动与设置行为；局部绿不等于最终全量/包验收。
- 可复用资产：仅保留 W67 历史故障分析和撤出教训，不把专属实现留在主线；普通移动与跨屏原能力不受本次否决误伤。
- 关联远端：PR #270 https://github.com/MerZlin/dsh-pet-indesktop/pull/270 ；远端只保留讨论或经用户批准后关闭，不自行评论。

## PR #396 可选外部截图后端（feat(vision): vision_capture_command）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W67 曾实现 `pet/vision_capture.py`、`vision_capture_command` 与设置行，见 `D:/dsh-pet-4.5/evidence/45/H0-W67-capture-and-qr-2026-11-18.md`；argv 有界/有测试不构成采纳依据。
- 为什么不在 4.5：外部命令截图整项不采纳；内置截图保留，不再登记 HDR/双屏适配的未来实现计划。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：外部命令截图后端、配置与入口；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #396 https://github.com/MerZlin/dsh-pet-indesktop/pull/396 ；定案与作者回复见 `.scratch/45-release/fragments/matrix-prs-B.md`「## PR #396」。

## PR #156 看看屏幕本地识别二维码（feat: look-screen-qr）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W67 曾实现 OCR worker `--qr`/cv2 屏幕二维码链与 `tests/test_screen_qr.py`，见 `D:/dsh-pet-4.5/evidence/45/H0-W67-capture-and-qr-2026-11-18.md`；21/21 是历史实现验证，不是采纳。
- 为什么不在 4.5：二维码整体不采纳，不只是不接原 PR 全部码制；既有 OCR 与内置截图不得误删。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：二维码专属入口/worker 分支/通知与接线；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #156 https://github.com/MerZlin/dsh-pet-indesktop/pull/156 ；定案与作者回复（含 `TypeError` 的具体调用点）见 `.scratch/45-release/fragments/matrix-prs-A.md`「## PR #156」。

## PR #363 可选离线 2× AI 动画增强工具（feat(tools): offline-ai-animation-upscale）

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W72 曾实现 `pet/asset_upscale.py`、`tools/upscale_assets.py` 与 `upscale-frame-v1` 接线，见 `D:/dsh-pet-4.5/evidence/45/H0-W72-A9-upscale-2026-11-18.md`；真 ONNX 图测试也不代表产品采纳。
- 为什么不在 4.5：AI 档与 Lanczos 增强档均不留作主线工具；真实权重/导出/下载/画质不再是待补验收，普通角色包与原素材机制保留。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：AI 超分/素材增强工具链及专属包格式/接线；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #363 https://github.com/MerZlin/dsh-pet-indesktop/pull/363 ；原始定案与作者回复来源 `.scratch/45-release/fragments/matrix-prs-B.md`「## PR #363」保留；旧“不是 4.5 发布阻塞”不构成误实现留存许可，当前撤出待主控验收。

## issue #392 看门狗改判真实层级（1 Hz 带内自查）

- 现状：本版只做了**事件点原生重申**（`showEvent`/焦点/Active/选宠四个事件点 + 可见性翻转留痕；`pet/overlay_window.py` 里 `reassert_topmost` 在 `:250`，事件点调用在 `:248`/`:311`/`:316`，另有一次 `QTimer.singleShot(0, self, self.reassert_topmost)` 在 `:369`，注释 `:367` 明写「不新增定时器（一次性投递）」），issue 建议的「看门狗改判真实层级」**故意没做**。因此「什么都没发生、窗口自己掉出 topmost 带且没有任何事件」这一小时段仍然接不住——本批把它从「重启才恢复」降级为「下次显示/获焦/选中即恢复」，并把下次复现变成可归因，但不是根因修复。现场取证工具 `tests/win_visibility_diag.py` 已交付（不在 pytest 收集里）。**2026-12-13 勘误（P3 文档闭环，按当前代码与测试复核）**：第二半已经落地，本条「看门狗**故意没做**」是 2026-11-18 之前的旧状态（本文件索引表 `#392` 行记的「已落地」与代码一致）。证据：`pet/overlay_topmost_watch.py`（`cover_above` `:135`、`TopmostWatch` `:154`、1 Hz 的 `Z_ORDER_SAMPLE_S = 1.0` `:47`），接线在 `pet/overlay_window.py::_wire_topmost_watchdog`（`:330`；实例 `:344`；`self._driver.add_tick_hook(self._topmost_watch.tick)` `:345`；`showEvent` 首次调用 `:423`），驱动器侧钩子 `pet/tick_driver.py::add_tick_hook` `:746`。判据正是本条要的「只在检测到本窗上方存在可见且非 topmost 的窗时才重申」：别的 topmost 窗压顶不算、隐藏态与用户关掉 `on_top` 都在枚举之前早退。守卫 `tests/test_overlay_topmost_watchdog.py` 13 例（含每秒至多一次探针、关开关后零重申、挂在既有驱动器上）。**这些证据消不掉的部分**：`tests/win_visibility_diag.py` 仍在、报者那台机器的一小时掉出样本仍缺，所以只能写「机制在树上且有守卫」，不能写「根因已证消失」；下面「为什么不在 4.5」的三条判据与成本是历史理由，不随本次勘误删除。行号也漂了：`reassert_topmost` 现在 `:272`。
- 为什么不在 4.5：需主线拍板，三条判据与成本都已量化。① 检测判据必须是「本窗上方存在**可见且非 topmost** 的窗」——这才是 Windows 的不变量；「上方有别的 topmost 窗」是合法的（第三方置顶工具是用户意愿），抢它会把本产品变成层级霸凌者；② 它**必然是轮询**：灵动岛那边是明确「零轮询」设计（`docs/PR-REPORT-ISLAND-TOPMOST-2026-09-29.md` §三.1），桌宠侧要在 `TickDriver` 上挂 1 Hz 钩子（约 0.6 µs/次的 `GetWindowLong` + z 序游走，代价不高但属新机制）；③ 触发时会 `SetWindowPos`（实测 p50 0.24 ms、尾部可到 4 ms，且在 GUI 线程上）。
- 下一版目标：若要开，形态已经定好——**只在 `on_top` 开时启用、1 Hz、且只在真的检测到非 topmost 窗压顶时才重申**（不做无条件周期 `SetWindowPos`）。开之前必须先有一小时的掉出样本，否则无法证明「加了它就不再掉」，只会得到一个看不出效果的轮询。
- 可复用资产：`tests/win_visibility_diag.py`（三种判定：可见+带内 / 真被隐藏 / PID 过滤，已在真平台手工验证过）；`reassert_topmost` 的四个事件点接线与守卫测试（用户关 `on_top` 后一次都不重申）；`.scratch/45-release/fragments/inv-392.md` §风险与未覆盖.2 的判据与成本；另有四条精确补充信息请求可直接发给报者。
- 关联远端：issue #392 https://github.com/MerZlin/dsh-pet-indesktop/issues/392 ；复现实验（8 组合成窗 z 序 + 20 s 现场采样全否，成因在本仓之外）与四条补充信息请求见 `.scratch/45-release/fragments/inv-392.md`。

## issue #361① 物理像素速度换算（判定有意不做，长期保留）

- 现状：这是 `#361` 抛掷跨屏修好之后**剩下的第一条**，本版判定**不做**，且理由只在 `.scratch/45-release/fragments/inv-361.md` 与代码注释里，`docs/` 没有记载（`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` §5/§7/§10 需要补一句，属别人文件）。**2026-11-18 H0-W68 复核：`docs/` 那半已经补上了，「下一版目标」的 (a) 分支因此已完成**——`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md:119` 起有「### 5.1 已定案不做（2026-10-31，#361 收口）」整节，逐条写着那三条原判理由（1.5x→1.0x 过缝掉 1/3 速度 / 只换算速度不换算重力摩擦等于白改 / 真要做必须把 k 穿进 `pet/sprite_physics.py`，那是重构不是补丁）并回指 `inv-361.md`。⇒ 按「什么时候删」第 2 条（裁决永远不做 + 理由已进 `docs/` 正式文档）本条**已满足删除条件**，但同一节又要求「条目里的不做理由不许压缩、删改会被当成回归」，两条规矩对同一条给出相反答案 ⇒ **删还是留待主线裁决**，本波只补证据、不删（`.scratch/` 那边同样按住没删）。代码侧现状（本波复核仍成立）：跨屏不变量是逻辑像素——`pet/overlay_shell.py:4777 _sync_drag_projection` 的注释原文「宠的逻辑尺寸跨屏不变，投影就该照逻辑尺寸画」；步态/动画倍率 `physics.flight_anim_speed`、重力 `physics.GRAVITY`、碰撞圆、漫游距离全是本地单位。
- 为什么不在 4.5：**（这三条理由必须长期保留，防止下一版翻案时重新走一遍）** ① 本地速度连续 = 观感速度连续；换成物理像素连续，会在 1.5x→1.0x 的过缝瞬间让观感**掉 1/3 速度**，恰好制造 issue 想避免的「飞到一半软掉」；② 只换算速度、不换算重力/摩擦 ⇒ 动量是物理的、加速度还是逻辑的，飞行弧线照样不连续，等于白改；③ 真要做「物理速度连续」，必须把每只的 k 比例穿进 `pet/sprite_physics.py`（`_advance_thrown` 在 `:126`、`_apply_flight_speed` 在 `:167`），而那个控制器**刻意不依赖宿主**（模块 docstring 第 3 段），那是重构而不是补丁。
- 下一版目标：二选一，且只能选一次——(a) 保持「有意不做」，并把这三条理由写进 `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`，让文档与代码同源；(b) 做一次 `sprite_physics` 的 k 注入重构（gravity + flight speed + 摩擦一起换算），并提供「过缝前后观感速度一致」的可测契约（逐拍位置差分），否则不算完成。
- 可复用资产：`inv-361.md` §风险与未覆盖.① 的三条判据；`pet/overlay_shell.py::_sync_drag_projection` 的现有注释即契约原文；本波为该 issue 钉的 5 条契约测试（含 1280 px 空洞布局）与两个变异体验证过的断言有效性。
- 关联远端：issue #361 https://github.com/MerZlin/dsh-pet-indesktop/issues/361 ；结案草稿里已如实写了「自主移动仍然不会跨屏」与本条的「速度口径不做」，见 `.scratch/45-release/fragments/inv-361.md`「## 给主线的一句话」（对外动作需用户批准后再发）。

## issue #361② 自主溜达跨屏（A11 新目标生成已撤出并通过定向主控复验）

- 现状：主控采纳范围审查建议；W72/A11 自主跨屏目标生成代码已撤，定向主控复验通过，最终全量/包/实机待验，恢复原不自主跨屏约定；`.scratch/45-release/fragments/inv-361.md:19-22,46-49` 已由主控 Read 确认。旧“已落地保留/应改掉不自主跨屏草稿/另开 issue”承诺作废。
- 为什么不在 4.5：自主目标生成是新行为；保留拖拽/抛掷跨屏及混 DPI/空洞修复，不回滚跨屏缺陷修复。#361① 物理速度换算不做的原判保持。
- 下一版目标：无已撤范围的未来实现计划，不排 5.0/插件候选。按主控采纳范围审查建议的代码撤出与保留边界定向复验已通过；最终全量/包/实机待验；不是用户逐项点名，不以隐藏/默认关/改名替代撤出。
- 可复用资产：保留 standing_rect、既有换屏接缝和混 DPI/空洞修复；新增自主漫游目标生成已撤且定向复验通过，原始取证与 W72 实现报告保留作追溯。
- 关联远端：issue #361 https://github.com/MerZlin/dsh-pet-indesktop/issues/361 ；旧“需新开 issue 承接自主跨屏”承诺作废，恢复原不自主跨屏约定；历史判据与来源保留 `.scratch/45-release/fragments/inv-361.md` §风险与未覆盖.②。本轮零远端写入。

## issue #344b 音效包导入与逐段试听

- 现状：音效运行时修复、热加载、目录/zip 导入与同通道逐段试听作为原有音效闭环保留；历史证据 `H0-W67-sound-pack-audition-2026-11-18.md`。主控采纳 Astra 范围审查建议，已撤出并通过定向主控复验常显版本/来源索引审计区及仅为其新增的 pack 版本元数据扩张。
- 为什么不在 4.5：音效闭环保留；审计 UI/专用版本元数据是额外扩张。不得扩大成删除音效 provenance 或原有包格式。官方 shenshen 音频与授权仍缺；mp3/ogg 仍不做。
- 下一版目标：无审计扩张的未来实现计划，不排 5.0/插件候选。审计区及专属元数据已撤，运行时/导入/试听定向主控复验通过；最终全量/包/实机待验；素材与授权按原契约补齐，真人听音另验。
- 可复用资产：保留 action_sound 运行时、热加载/诊断、导入与 audition 同通道实现及原有包格式/音效 provenance；旧常显索引导出与 pack 版本扩张承诺作废。
- 关联远端：issue #344 https://github.com/MerZlin/dsh-pet-indesktop/issues/344 ；落地与实跑证据见 `D:/dsh-pet-4.5/evidence/45/H0-W67-sound-pack-audition-2026-11-18.md`，契约见 `docs/ACTION-SOUND-PACK-CONTRACT.md`（§二/§四/§五 TTL/§八/§九），准入记录见 `docs/SETTINGS-CHANGE-GATES.md:86`。原始定案清单（四条）仍在 `.scratch/45-release/fragments/fix-344-sound.md`，但其中「素材包 manifest 新字段、设置页新 UI（含逐段试听）、mp3/ogg 支持」三条**已落地或已定案不做**，只剩素材与授权。**真人听音**（确实响了、音量合适、与语音/歌词不叠音）无法自动化，属人工验收项：本机无声卡人耳确认，`click_sound.play_sound` 只走到 winmm 真实设备这一步。

## issue #400 图标「选择图片…」入口与当前自定义值的诚实显示

- 现状：**两半都已随本版落地，只剩「选择图片…」浏览入口**（2026-10-31 第二轮复审 P1-3 返工：本条由「缺两件」收窄成「缺一件」）。① **防覆盖**：`pet/config.py::island_icon_looks_like_path` 是唯一的路径判据（`auto` 原样 / `img:` 前缀 / 像路径的裸值都按路径保留，限长 260），岛侧反向 import 同一对象（`pet/island/dynamic_island.py`，`tests/test_island_icon.py` 里有一条「两份判据必须是同一对象」的断言），回归 `tests/test_island_icon.py` 的三条裸路径用例。② **诚实显示（返工新落地，此前记作未做）**：`pet/settings_domains/island_icon.py::IslandIconSelect._custom_item()` 在项表末尾补一个合成项「自定义图片（当前设置）」（常量 `CUSTOM_ITEM_LABEL`），它的 data 就是配置原值并选中它；`value()` 直接返回 `currentData()`，设置页保存链 `pet/modern_settings_dialog.py` 只调 `island_icon_select.value()` ⇒ **显示的选中项与存下去的值是同一个东西**，`settings_default_marks` 按 `currentData()` 比默认值，「已修改」标记与「改回默认」按钮因此能正确亮灭；合成项文案比既有最长项长，控件宽度取 `max(160, suggestedWidth())` 以免自绘文本区裁字。③ 回归 `tests/test_island_icon_settings_preserve.py` **9 passed**（7 个用例函数：合成项显示并存回 / 切走再切回 / 选 emoji / 选 auto / 标记亮 / 标记灭 / 已列项不变性）。
  **2026-11-18 H0-W68 复核（位置按今天的树）**：`pet/settings_domains/island_icon.py` 的 `_custom_item()` `:80`、`value()` `:89`、`build_select()` `:94`，模块 docstring 的「刻意不做的」一节在 `:26` 仍只列「选择图片…」这一条；骨架 `pet/modern_settings_dialog.py` 2026-11-18 当时是 **2694 / 预算 2694（余量 0）**，**2026-11-29 现行 2621 / 2671（余量 50）** ⇒ 余量回来了，但浏览入口仍不许加在骨架里（理由见下一条，落点不变）。
  **仍然缺的一件**（只这一件）：没有「选择图片…」浏览入口，用户只能手写配置（`pet/settings_domains/island_icon.py` 的模块 docstring「刻意不做的」一节仍只列这一条）。
- 为什么不在 4.5：只说剩下的「选择图片…」浏览入口这一件——它属**新增持久化交互**（QFileDialog + 新按钮与回调），`docs/SETTINGS-CHANGE-GATES.md` 要求单独过门，而本波明令不做设置页新 UI；落点文件的预算也当场量过：`pet/modern_settings_dialog.py` **2026-11-18 现场量 2694 / 预算 2694（余量 0）**（本波早先写的「2678 / 预算 2690（余量 12）」是更早的快照），**2026-11-29 C 线第三刀后为 2621 / 2671（余量 50，常量在 `tests/test_architecture.py:324`）**——余量是回来了，但落点口径不变：**仍必须落在 `pet/settings_domains/island_icon.py`，骨架一行不许加**（「先拆后加」，不拿新攒的余量换一个浏览入口）。原判里「要显示得诚实，就需要一个合成项，属设置页结构改动」这一条**已被返工推翻**：合成项落在 `pet/settings_domains/island_icon.py` 新模块里，骨架文件一行没加，故不再作为理由。
- 下一版目标：① 设置页加「选择图片…」浏览入口（QFileDialog 选图 → 写回 `img:<路径>` 或规范化的裸路径，判据复用同一份 `island_icon_looks_like_path`；按钮落点是 `pet/settings_domains/island_icon.py::build_select()` 的邻位，**不要**在 `pet/modern_settings_dialog.py` 里加行）；② 补一条端到端回归：浏览选图 → 保存 → 重开窗 → 下拉显示合成项、配置值未变（合成项那一半的邻居就是 `tests/test_island_icon_settings_preserve.py` 的 9 条）。前置动作：先按 SETTINGS-CHANGE-GATES 量预算并在必要时拆责任块。
- 可复用资产：`pet/settings_domains/island_icon.py` 整块（`load()` / `_custom_item()` / `value()` 三段就是「未列项取值如实入表」的成型做法，合成项按下标复用、只换 data，重复回填安全）；`pet/config.py::island_icon_looks_like_path` 的「一份真源 + 反向 import」；岛侧的识别/裁圆/解析/回退链路与像素级回归；`tests/test_island_icon_settings_preserve.py` 9 条可直接当浏览入口的邻居（`_pick()` 走的是真实下拉弹窗）；`fix-400.md` 对「设置页会冲掉路径值」的原始取证（该病灶已修，留作背景）。
- 关联远端：issue #400 https://github.com/MerZlin/dsh-pet-indesktop/issues/400 ；岛侧与 config 侧的闭环证据见 `.scratch/45-release/fragments/fix-400.md`，设置页那一半（含合成项与标记）见同目录 `tail-config-icon.md`、`island-settings-preserve.md` 与 `pet/settings_domains/island_icon.py` 的模块 docstring；台账与矩阵的收窄见 `fragments/fix-docs-sync2.md`。

## issue #403 `_frame_signature` 对目录 `os.stat` 的清理

- 现状：**头像兜底那一半已随本版落地**（并行批次，未提交；原稿那条「占位符停在 loading、不退化成本体头像」**已经不再成立**）：`pet/context_menus/shared.py` 的 `_AnimationIconApplier.on_ready`（`:262`）在 `_AnimationIconFailure`（`:274`）与空图（`:279`，两处 `_note_thumbnail_missing(...)` 调用 2026-11-18 实测 `:276`/`:279`，按符号检索更稳）两条分支都收口到 `_note_thumbnail_missing`（`:245`）→ `_apply_thumbnail_fallback`（`:133`）/ `_thumbnail_fallback_icon`（`:114`，角色头像优先、取不到才退到 `play` 字形），回归 `tests/test_animation_menu_thumbnail_fallback.py` 9 条；菜单缩略图本身是从帧序列代表帧出图（`pet/animation_thumbnail.py:53 representative_frame_index()` / `:235 decode_representative_frame()`，经 `pet/sprite_menu_facade.py:270-272` 接线，后台线程解码 + 磁盘缓存，一帧约 3.8 ms）。且原稿的另一半「索引声明了、采纳闸门拒了的段若漏进菜单」经取证**判定不适用**：`_prune_to_playable()`（`pet/library.py:694`）把它挡在菜单外，全产品每处 `catalog.build_categories(...)` 的入参都是 `lib.names()`，它根本不会变成菜单叶子（`test_unadopted_clip_never_becomes_a_menu_leaf` 钉的是这条既有不变式）。
  **仍然缺的一件**：`pet/window.py::_frame_signature`（2026-11-18 实测 `:1913`，原稿 `:1901`）对 `clip_path()` 的结果无条件 `os.stat(clip_path)`（`:1942`，原稿 `:1930`；`except OSError` 兜到 `mtime=0/size=0`），而素材包角色的 `clip_path()` 现在返回**目录** ⇒ 内容指纹恒 0。只因该签名只用于「是否要重建当前帧」的快路径而无功能影响，属脏读不是缺陷。
- 为什么不在 4.5：这是**防御性清理**——没有可复现的功能缺陷（目录 stat 成功、指纹恒 0 不影响重建判据），而 `pet/window.py` 不在本波任何一批的允许清单里；把「目录返回什么签名」改对需要先决定「目录型 clip 的内容指纹该由什么代表」（目录 mtime 递归？代表帧 mtime？），属设计取舍而非打补丁。
- 下一版目标：在 `_frame_signature` 里区分「clip_path 是文件还是目录」：文件沿用 `mtime/st_size/首尾块指纹`；目录则改用「代表帧文件」或「目录 mtime + 帧数」作指纹（选哪个要在设计说明里写清代价），并补一条「素材包角色（目录型 clip）原地换帧后签名必须变化」的回归。
- 可复用资产：`pet/animation_thumbnail.py`（代表帧索引 + 后台解码 + 缓存）；`_AnimationIconWorker`（`:166`）/`_AnimationIconApplier`（`:207`）两段现成回调（成功与失败**同一条**收口，失败只多一步有原因的日志——这一条本身就是「失败不留真空」的结构，现在再加一层兜底图标）；`_prune_to_playable()` 的可播放集合版本号；`pet/context_menus/icons.py:524 pet_avatar_menu_icon`。
- 关联远端：issue #403 https://github.com/MerZlin/dsh-pet-indesktop/issues/403 （该 issue 主体与兜底诉求都已满足，**可准备关闭**，只剩本条清理）；现状与「真正兜底改了哪一行」见 `.scratch/45-release/fragments/fix-403.md` §风险与未覆盖.1，兜底落地见同目录 `tail-thumb-fallback.md`。

---

## `pet/updater.py` 出网缝并入 `network_policy`（updater + 素材分件下载的逐跳白名单出口）

- 现状：`pet/updater.py::trusted_urlopen`（`:66`，`urllib.request.build_opener(_TrustedRedirect()).open(req_or_url, timeout=timeout)`）是 `pet/` 顶层**唯一**一处「自造 opener 再拨号」，被出网守卫钉在基线上（`tests/test_network_policy_egress_seam.py::_TOP_LEVEL_DIAL_BASELINE = {"pet/updater.py": 1}`，只许变少）。两个调用方：更新器（`_fetch_json` `:71` → `latest_release`；`download_asset` `:257`，安装包上限 `_MAX_DOWNLOAD_BYTES = 1 GiB`）与素材分件下载（`pet/pack_download.py:327`，HTTP Range 断点续传、单分件上限 `_MAX_PART_BYTES = 4 GiB`）。4.5.0 收口第四波已逐条判定 **不能并入**（理由由 `_TOP_LEVEL_DIAL_EXEMPTIONS["pet/updater.py"]` 的五条 + 10 个锚点钉住，缺一条守卫即红），本条目是那次判定的下一版处置。
- 为什么不在 4.5：并入要同时满足五条既有保护，其中三条今天在 `network_policy` 里**没有对应语义**：① 逐跳重定向白名单——`_TrustedRedirect` 对每个 `Location` 重跑 https + `_TRUSTED_ASSET_HOSTS`（`github.com` 还要 `/<repo>/` 路径前缀），而 `network_policy` 只有「完全不跟」（`_NoRedirect`）与「urllib 原样跟、零校验」（`redirects=True`）两种；② 信任锚——updater 用 urllib 默认上下文 = 系统证书 store（本机实测 90 个 CA），`network_policy.ssl_context()` → `_make_ssl_context` → certifi（118 个，与系统 store 只交集 27 个），并入等于换掉企业 MITM 根那 61 个；③ 代理——`fetch(pin=True)` 遇系统代理直接抛 `web_proxy_unsupported`，而本仓实测更新清单**只有走代理才通**（`docs/NETWORK-PROXY-AND-VPN-2026-09-22.md:25`，jsdelivr 三个镜像直连全败）；④ 打包变体——`pet.chat` 在 no-chat 产物里被 `--exclude-module` 排除（`scripts/build_onedir.ps1:237`），而 `pet/updater.py` 在 `pet/app.py:47 from . import updater` 的模块级 import 链上，并入会让无 chat 变体在导入期就断；⑤ 流式/续传——`network_policy._read_body` 累积到内存、默认上限 2 MiB、无 Range 语义，装不下 1 GiB 安装包与 4 GiB 分件。要同时满足 ①⑤ 就必须先**把缝库移出 `pet/chat/`**（今天的 `network_policy` 属 chat 变体包，这正是 ④ 的根因），那是跨包的库位迁移 + 构建脚本改动，不是本版一个批次能收口的范围。
- 下一版目标：顺序固定四步。① 把出网缝提到与打包变体无关的位置（例如 `pet/net_seam.py`，只依赖标准库，`pet.chat.network_policy` 改为从它导入以保持现有调用点与守卫不变）；② 给 `build_opener` 补第三态语义 `redirect_guard=callable(newurl) -> bool`（跟随但逐跳回调判定），并在 `dial()` 上透出；③ `pet/updater.py::trusted_urlopen` 与 `pet/pack_download.py` 改调该缝，`_TrustedRedirect` 变成传给缝的 guard；④ 删掉 `_TOP_LEVEL_DIAL_BASELINE` 里那条豁免（基线变 `{}`）与 `_TOP_LEVEL_DIAL_EXEMPTIONS` 对应项，并把本节移至「归档」。验收必须是六条同时绿：重定向白名单逐跳生效（含 http 与 github 非本仓路径）、TLS 仍用系统 store（不能变 certifi）、配系统代理时更新清单与镜像都能取、Range 续传与半成品保留不变、1 GiB 流式下载 RSS 不随体积增长、no-chat 与 chat 两个变体都能在导入期通过。
- 可复用资产：`tests/test_network_policy_egress_seam.py::_TOP_LEVEL_DIAL_EXEMPTIONS`（五条语义 + 10 个锚点的机器可复核结构，锚点失效即红，可直接复用到别的豁免）；本波取证数字（系统 store 90 CA / certifi 118 CA / 交集 27 / 系统独有 61；`_MAX_DOWNLOAD_BYTES=1 GiB`、`_MAX_PART_BYTES=4 GiB`、`MAX_FETCH_BYTES=2 MiB`、`READ_CHUNK_BYTES=64 KiB`）；`.scratch/45-release/fragments/netpolicy-isolation.md`（缝的成型过程与两个注入点的取舍）与本波 `updater-seam.md` 的对比表；`pet/chat/network_policy.py::_PinnedConnectionMixin` 与 `_PinnedHTTPSConnection`（钉地址 + SNI/证书主机名保持原域名的现成实现）。
- 关联远端：issue #385 https://github.com/MerZlin/dsh-pet-indesktop/issues/385 （**不是它的修复**：那条走的是同一个下载出口 `pet/pack_download.py:33 from .updater import ... trusted_urlopen`，并缝时它是最先要一起验的远端场景；本条自身属内部债、**没有对应 issue，需要新开一条**，本轮未开——远端写操作一律不执行）。判定依据与对比表见 `.scratch/45-release/fragments/updater-seam.md`。

## `pet/library.py`：`rescan_frameseq` 之后新变可播的段回到分类表/随机池/预热名单（**已修**，4.5.0 收口返工）

- 现状：**已修（4.5.0 收口返工，2026-10-31）**——原判那句「**不是缺陷**：功能正常，只是没预热」**是错的**，返工单用机器断言把它证伪了：素材到齐并 `rescan_frameseq()` 之后，旧代码里 `names()` 已是 2 段，而随机动作池 `acts == []`、高优预热名单 `high == []` —— 新段**不在任何动作分类里**（菜单取不到、随机池掷不到），不只是"没预热"。改的三处（都在 `pet/library.py`）：① `MovieLibrary._declared_folder_files` 保留**完整声明**（索引 `index.categories()` / 目录扫描的原始分类表），并在 `SharedCharacterMedia` 的槽里同名发布/采用/回写，兄弟库也拿得到声明；② `_prune_to_playable` 改成**从声明重新求交集**（旧写法在上一轮结果上再裁一次，只能删、补不回来）；③ `_sync_shared_media` 末尾补 `shared.priority = self._build_priority_names()`（`priority` 原本只在建库时算一次 ⇒ rescan 后新段一次都不进预热名单）；另修 `_on_clips_missing` 的迟到请求：新增 `_warm_request_alive(generation, cancelled)` 在**创建 clip 之前**复核 shutdown / `_warm_paused` / 预热总开关 / 代次 / 作废判据（判据自己抛异常按"已作废"，fail-closed）。回归：`tests/test_library_rescan_playable_pool.py`（**new**，端到端：声明 3 段其中 2 段缺帧 ⇒ 建库时不可播、分类被裁；补齐帧后 rescan ⇒ `folder_files` 分类回来、`catalog.build_categories` 的 `clicks`/`acts` 含新段、`_priority_names()` 的 high/low 含新段、`shared.priority` 已刷新、`BehaviorController._categories()` 随机池真能掷到新段、再重扫幂等、兄弟库采用共享视图后同样拿到声明）与 `tests/test_library_warm_clip_affinity.py` 追加的 3 条 P2-03 用例。
- 为什么不在 4.5：**原判已被推翻，本条是返工入 4.5 的**。原判把它当"优化"（`_prune_to_playable` 要补新名字、`_sync_shared_media` 要重算 priority，要真实素材在真机上看"何时 rescan"才判断得清），且收口前刚动过 `_warm_clips` 的 GUI 线程亲和、不宜同文件再叠一层行为改动。返工单证明它是**缺陷**（新段不进任何分类 ⇒ 菜单与随机池都取不到），按缺陷口径当场修；代价仍是一次 `catalog.build_categories`，实测 106 段声明下 **15.4 µs**（5000 次均值），远低于一帧预算。
- 下一版目标：只剩三件**未覆盖项**（不是缺陷，是没测够）：① **真机端到端**——真实满配素材下 rescan 期间的 `paint` 间隔 p95 前后对照（返工单只钉住"新段已进池与名单"，CONTRACT 禁 `python -m pet`，这项必须在真机上单跑）；② `_declared_folder_files` 的**单向契约机器守卫**（今天只有 `_apply_pack_index` 与 `_load_all` 两个写点、一个共享视图回写点，将来有人在别处直接改 `folder_files` 而不改声明，重扫会把它改回去 —— 这是有意的单向契约，但没有守卫）；③ 多宠三库**同时** rescan 的并发时序（每库各自重算 priority，结果相同但没测并发）。另需全量复核一条行为变化：构造时 `prewarm_enabled=False` 的库不再替预热批次建 clip（生产上这条与 `_warm_paused` 重叠，只会被"构造时总开关就关着"的夹具观测到）。
- 可复用资产：`tests/test_library_rescan_playable_pool.py`（7 条端到端，含"重扫两次幂等"与"兄弟库重扫不许把分类裁光"两个最容易漏的方向）；`tests/test_library_warm_clip_affinity.py`（接缝契约 + 换代竞态 + 三条迟到请求用例，都靠真 QApplication 断言 clip 的线程亲和）；`.scratch/warmclips-affinity/probe1_reach.py`（证明"字面路径不可达 / 换绑路径可达"的探针）；`pet/library.py::_on_clips_missing`（"缺什么补什么"的现成入口）；返工报告 `.scratch/45-release/fragments/fix-library-rescan.md`（含旧代码真红输出 `acts=[]` / `high=[]`）。纪律一条：幂等性不是"调两次不炸"，而是"结果与调用历史无关"。
- 关联远端：issue #403 https://github.com/MerZlin/dsh-pet-indesktop/issues/403 （同一份素材包链路：素材包角色没有 webm 源时缩略图/预热都走帧序列；本条自身至今**没有对应 issue**，本轮未开——远端写操作一律不执行）。证据见 `.scratch/45-release/fragments/fix-library-rescan.md` 与 `.scratch/45-release/fragments/warmclips-affinity.md`「给主线」第 1 条。

## issue #213 多屏抛掷收窄成「只在落点屏内弹射」（新增默认关的开关）

- 现状：抛掷/拖拽的域是「各屏并集外接」——`pet/sprite_physics.py::_effective_bounds()`（实测 `:72`，内部 `:95 return QRectF(corridor_bounds(clamp_rects, body))`）与 `pet/window_placement.py::corridor_bounds()` 是唯一算式（左右墙 = 各屏并集外接、上下 = 与身体 x 带相交的屏带），legacy 侧另有 `pet/window_placement.py::throw_bounds()`。**没有**「只在终点目标屏内弹射」的判据或开关（`grep -rn "throw_scope\|per_screen_throw" pet/` 零命中）。
- 为什么不在 4.5：`#319` 刚把「并列双屏抛掷被永久锁死」改成并集外接（docstring 原文点名 issue #319），再收窄成"单屏内弹射"是**相反方向的观感改动**，得先跟用户确认取舍；而且它要新增一个持久化开关（走 `docs/SETTINGS-CHANGE-GATES.md` 的门），不是缺陷修复。
- 下一版目标：做成**默认关**的开关——开启时抛掷域收成"身体中心所在那块屏"的单矩形，关闭时与今天逐位一致；配一条"开/关两种域下过缝行为各自正确"的契约用例（`tests/test_cross_screen_corridor.py` 与 `tests/test_screen_host_mixed_cross_screen.py::test_reported_layout_throw_crosses_the_1280px_void` 是现成邻居），设置页文案要写清"关掉会失去跨屏抛掷"。
- 可复用资产：`corridor_bounds()` 的并集外接算式 + 两次改向的历史注释（#319 那一版是"按最近屏"，这一条要的是"按落点屏"）；`window_placement.throw_bounds()` 是 legacy 侧第二个落点；`tests/test_cross_screen_corridor.py` 十例覆盖走廊/空洞/单屏三种布局。
- 关联远端：issue #213 https://github.com/MerZlin/dsh-pet-indesktop/issues/213 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G1.md`「## #213」。

## issue #231 「直播捕获兼容」模式下 OBS 抓到黑屏

- 现状：开捕获兼容后窗口标志已从 `Tool` 换成普通顶层窗口（`pet/window_screen.py:205 set_stream_capture_mode()`；标题 `pet/window.py:142 STREAM_CAPTURE_TITLE`），但内容面仍是**逐像素透明的分层窗口**——`pet/window.py:571` 的 `WA_TranslucentBackground` 与 `:573` 的 `WA_NoSystemBackground` 没变，Windows 上 `BitBlt` 读不到这类窗口的内容，于是 OBS 看到黑屏。也就是说"能被枚举"这一半成立、"抓到有画面"这一半不成立。
- 为什么不在 4.5：真正的修法要把内容渲染到**不透明可读**的表面（另一层画面 / 关掉 per-pixel alpha 的捕获专用窗），会与逐像素穿透、圆角阴影、透明背景三条既有契约冲突，属呈现架构改动；本机也没有 OBS 可作为验收环境（只看得到窗口枚举结果，看不到采集画面）。
- 下一版目标：先在真机 OBS/直播姬上把"枚举成功但黑屏"的形态固定成可复现用例（窗口标志 + 透明属性的读回），再决定用哪一种捕获专用表面；验收判据是"OBS 窗口源里能看到桌宠、且不因此丢掉逐像素穿透"。
- 可复用资产：`set_stream_capture_mode()` 已是唯一开关点（拓扑判定 `pet/overlay_settings_command.py::capture_switch_is_restart_level()`）；issue #116 那一半"断源不再重建窗旗标"的修法可以照抄；`docs/STABLE_BUILDS.md` 里的真机验收口径。
- 关联远端：issue #231 https://github.com/MerZlin/dsh-pet-indesktop/issues/231 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G1.md`「## #231」。

## issue #242 Codex / Qoder 的官方适配

- 现状：四内置 Agent 与原有 custom_agents 保留，custom_agents 来自历史 commit `37131438`（2026-08-31），不是 W71 新增第五路。W71 Codex→W74 external 快照/hook 同链已由主控采纳审查建议，代码已撤且定向主控复验通过；旧“Codex 窄实现已采纳”作废。
- 为什么不在 4.5：4.5 是插件化之前最后一个整备版本，不扩一等公民通道；新增一家 = 一个解析器 + 一组事件映射 + 一份协议文档章节 + 回归，且各家事件格式会漂，属"要长期跟进"的能力而不是修复。
- 下一版目标：无恢复 Codex 第五路快照/hook 的实现计划，不排 5.0/插件候选；Qoder 等其余官方适配仍按原生态子诉求另评，不因通用接口可用冒称已交付，也不自动授权新增内置解析器。
- 可复用资产：`CustomAgentMonitor` 的"只读 + 不建目录 + 不写外部位置"口径与它的清洗规则（`pet/config.py::_clean_custom_agents`，上限 `_CUSTOM_AGENT_MAX = 8`）；`docs/AGENT_LINK_PROTOCOL.md` §4 已写成可给用户照抄的格式说明；`examples/marvis-custom-agent/`（PR #236 落地）是"第三方接入"的现成样板。
- 关联远端：issue #242 https://github.com/MerZlin/dsh-pet-indesktop/issues/242 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G1.md`「## #242」。

## issue #313 Android 版 random 动作池

- 现状：Android 引擎没有 random 这一层——`android/app/src/main/java/io/github/dshpet/mobile/PetEngine.kt` 的 `enum class PetMode { IDLE, TURN, MOVE, CLICK, DRAG, THROWN }`，`grep -rn "RANDOM" android/` 无命中。桌面侧倒是有素材市场与随机动作分类（`pet/context_menus/shared.py` 的「随机动作」桶），但那是 Windows 桌面形态。
- 为什么不在 4.5：这是 Android 端的新能力，不是桌面缺陷；而且报告者自己把成本算清了（单角色 241 帧 ≈ 2.8MB、89 段 ≈ 三四百 MB），素材体积是硬约束，要先定"按需下载/分件"策略才能开。
- 下一版目标：Android 侧照桌面 `packs-index.json` 的 core/extra 分件思路接素材，先在移动端做"随机动作 = 从已下载的 extra 分件里抽"，并给一个可关的开关；验收在真机上做（模拟器不算）。
- 可复用资产：桌面侧的素材分件与索引（`packs-index.json`、`pet/pack_download.py` 的 Range 续传、`pet/catalog.py` 的分类构建）；`docs/PACK-PUBLISHING.md` 的分件规则；Android 侧 `PetMode` 是加一层池子的天然落点。
- 关联远端：issue #313 https://github.com/MerZlin/dsh-pet-indesktop/issues/313 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G1.md`「## #313」。

## issue #320 本地 TTS 接口通用化（周期气泡朗读那一半已落地）

- 现状：**需求 1 已落地**——周期气泡朗读走 `pet/voice/self_talk.py:79 PERIODIC_SETTING_KEY = "self_talk_periodic_speak"`（与点击朗读的 `self_talk_speak_enabled` 分开、默认关），出口在 `:591`。**需求 2 未做**：本地 TTS 接口通用化（让用户接 GPT-SoVITS 一类自建 TTS）——`grep -rn "sovits\|local_tts\|tts_local" pet/ docs/` 零命中，语音通道仍只有 edge-tts + 豆包两条内置 provider。
- 为什么不在 4.5：通用化等于新增一个"本地 HTTP/命令行 TTS 端点"配置面 + 文本切分/并发/超时/失败回落一整套契约，且它与执行/写授权是两套东西（不能复用 `chat_agent_exec_trust_mode`）；报告者给的 GPT-SoVITS 实测只能证明"能出声"，不能证明"接了之后我的回落链还安全"。
- 下一版目标：做成**显式一层**：设置页给端点（URL 或命令行）+ 音色参数 + 试听，失败必须回落到内置 provider 并写明原因（口径照 `pet/screen_capture/` 的"四类失败逐调用点回落"写法）；同时把"本地服务会把文本发出去"这件事在 UI 里写清（隐私面与 PR #396 同一类问题）。
- 可复用资产：`pet/voice/self_talk.py` 的"每宠开关 + 忙让路"语义；`pet/action_sound_wiring.py` 的四条忙判据（speech/music/click/quiet）是任何新音频通道都必须接的；`docs/NETWORK-PROXY-AND-VPN-2026-09-22.md` 的代理/回落纪律。
- 关联远端：issue #320 https://github.com/MerZlin/dsh-pet-indesktop/issues/320 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G2.md`「## #320」。

## issue #328 繁体中文（zh-TW）支持：i18n 基建立项

- 现状：本树没有 i18n 基建——`pet/i18n.py` 不存在，`grep -rln "gettext" pet/ --include=*.py` 零命中，没有 `.po`/locale 目录；而中文同时当**显示文本与标识符**（配置键、事件名、菜单 action id、素材目录名、模块 `name`/`search_aliases`），所以"只翻界面"这种低风险形态在今天的结构里并不存在。
- 为什么不在 4.5：i18n 是横切改造（所有面向用户的字符串 + 所有以中文当 id 的地方要分开），属插件化之后的结构议题；报告者问的是"方向"，不是要我们立刻改。
- 下一版目标：先定**边界**——标识符保持英文/ASCII、显示文本走一层 `tr()`；落地顺序建议 ① `pet/i18n.py` 只做"翻译表 + 缺项回退中文"，② 菜单/设置页/气泡三类文本先接，③ 最后才碰 module.toml 的 `name`/`search_aliases`（那里有对账守卫 `tests/test_module_manifest.py`）。验收：切到 zh-TW 后，所有既有回归仍绿且缺项回退可见。
- 可复用资产：`tests/test_module_manifest.py` 的静态/声明对账（改 name/aliases 必须两边一起改）；`docs/INDEX.md` 的新文档入场规则；报告者自己列的术语对照（issue 正文）可直接当第一批词表。
- 关联远端：issue #328 https://github.com/MerZlin/dsh-pet-indesktop/issues/328 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G2.md`「## #328」。

## issue #337 余额查询的自定义端点与字段映射

- 现状：余额链路写死在 DeepSeek 的形态上——`pet/island/balance.py:27 BALANCE_PATH = '/user/balance'`、`:85 endpoint = str(base_url or '').strip().rstrip('/') + BALANCE_PATH`（路径写死）、`:108` 起只认 `data["balance_infos"]` 与 `total_balance`/`granted_balance`/`topped_up_balance` 三个字段名（响应结构写死）。换任何非 DeepSeek 后端都读不到。
- 为什么不在 4.5：要开一张"端点 + 字段路径"的配置面（等于让用户写 `data.credits.left` 这种路径表达式），是新的持久化交互 + 新的失败模式（路径写错时灵动岛显示什么），属新功能而非修复。
- 下一版目标：做一个**两档**设计——① 预设（DeepSeek / OpenAI 风格），② 自定义：端点 + 3 条 JSON 路径（可用额度 / 已用 / 总额）+ 一个除数字段；失败一律显示"不可用 + 原因"，绝不显示 0（现有 `balance.py` 已经坚持"读不到就不编数字"，这条要保住）。
- 可复用资产：`balance.py` 里的多币种挑选（`balance_infos` 优先有余额、同分优先 CNY、全 0 退回首条）与失败降级文案；`pet/island/` 里余额段的状态机；`docs/NETWORK-PROXY-AND-VPN-2026-09-22.md` 对自定义端点的代理纪律。
- 关联远端：issue #337 https://github.com/MerZlin/dsh-pet-indesktop/issues/337 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G2.md`「## #337」。

## issue #345 游戏模式（灵动岛当挡板、桌宠当球）

- 现状：完全没开始——`pet/game` 不存在，`grep -rn "打砖块\|brick\|game_mode" pet/ --include=*.py` 零命中。而它要动的东西全是被守卫钉住的接缝：`FEATURES` + `<pkg>/module.toml`（`tests/test_module_manifest.py` 的静态/声明对账）、`tests/test_feature_gate_guards.py` 的"每个 feature id 必须有真实落地调用点"、以及岛与桌宠两套碰撞/物理世界。
- 为什么不在 4.5：新玩法，属插件化之前明确不掺的范畴；且它需要岛侧变成可被球撞击的实体（今天岛是一个独立窗口 + 自己的碰撞域），是跨模块行为改造。
- 下一版目标：先作为 `pet/game/module.toml` 声明一个默认关闭的模块（`entry` 指向真实实现文件），再实现最小可玩：球 = 现有 `SpriteCollisionWorld` 里的一个实体、挡板 = 岛的包围盒；护栏是"关掉模块时零构造、零定时器"（`feature_activation.is_active` 的三层门）。
- 可复用资产：`pet/sprite_collision.py` 与 `pet/collision.py` 的纯数学碰撞（已有能力）；`pet/island/collision.py` 的岛域判据；`pet/overlay_idle_fps.py` 的降载思路（游戏期间要提帧、退出要回落）。
- 关联远端：issue #345 https://github.com/MerZlin/dsh-pet-indesktop/issues/345 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G2.md`「## #345」。

## issue #354 macOS 双 2x 缩放屏跨屏：副屏左半边不可用

- 现状：**未定案，本波没有任何定案报告覆盖它**（原矩阵这一格是空的，本轮才如实标注）。报告现场是 macOS 27.0.1 + M2 Ultra + 两块 2x 的 2560×1440 并排屏，跨屏开关开并重启后走"每屏一窗"拓扑；`CGWindowListCopyWindowInfo` 实测两张合成窗（RV100 `x=0 w=2540 h=1390` / BenQ `x=2560 w=2540 h=1265`），症状是副屏左半约 49% 宽像隐形墙、`config-slot-N.json` 的 `screen_name` 会被改写回 RV100、日志有「slot-2 几何自存跳过：临时承载在 RV100」。相关接缝：`pet/screen_host/geometry.py:216 _host_rects_in_frame()`（唯一逐窗矩形公式）、`pet/overlay_shell.py:6572 _remember_sprite_screen()`（屏归属唯一改写点）、`pet/pet_sprite.py::standing_rect()`（逐只域）。本机是 Windows，**成因未确认**。
- 为什么不在 4.5：本机没有 macOS，`GetWindowRect`（物理）与 Cocoa 的逻辑坐标（`k = 1`）两条链在 mac 上的行为一条都没验过；按项目口径不凭设计宣布可用。它属"平台分派 + 几何基准"高风险面，必须有真机。
- 下一版目标：macOS 双屏专项第一件。取证顺序：① 用 `CGWindowListCopyWindowInfo` + 本仓 `_host_rects_in_frame` 的同一份输入各算一遍矩形，比对差在哪一项（可用区 vs 全屏区、菜单栏/Dock 扣减、`w=2540` 的 20px 差值）；② 复现 `screen_name` 被改写那一刻的日志与 `rx` 采样；③ 修完要一条"副屏左半可停留"的契约用例（能跑在 mac CI 上，或至少在真机手测清单里钉住）。
- 可复用资产：`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`（唯一换算基准 `global = origin + local * k`、`_host_rects_in_frame` 是唯一矩形公式、混合 DPI 开关默认关的回落口径）；`tests/test_screen_host_mixed_cross_screen.py` 的 5 条契约（含 1280px 空洞）在 mac 上同样适用；报告者给的两张窗实测数据是最有价值的起点。
- 关联远端：issue #354 https://github.com/MerZlin/dsh-pet-indesktop/issues/354 ；本轮零远端动作，回复口径见 `COMMUNITY-MATRIX.md` §平台（明确"未定案、请勿关闭"）。

  2026-11-10（R5 复核）状态订正——**仍是「未定案」，但不再是「本波没有任何定案报告覆盖它」**——本树已有一处针对同一 issue 的修法，且有守卫。`pet/screen_host/geometry.py:156 _window_physical_origin()` 改为拿不到原生几何时返回 `None`；`:187 _frame_basis()` 据此给出 `basis="logical"` + `k = 1`，`:162-164` / `:195` / `:252` / `:353` 四处注释逐条点名 #354（「macOS 退回逻辑原点却仍乘 DPR，双 2x 屏上原点被放大一倍」），守卫是 `tests/test_screen_host_mixed_cross_screen.py:210`（断言点是「超过就是瞬移——#354 的实机表现」）。**仍未定案的真实原因换成「缺真机裁决」**：同一 issue 的 PR #439 走的是相反方向（拿不到原生几何时按「逻辑原点 × DPR」换算），两套机制互斥，本机无 macOS 无法判定哪套对；R3/R4 交付报告里 `macOS` 命中 0 次，本版没有任何 macOS 实机证据。取证第一步因此改成：**先按本 issue 的原始复现步骤（双 2x 屏、副屏左半拖放）在 macOS 上跑本版**，通过则关远端并把 #439 记为「已由另一修法覆盖」，不通过再把 PR 的 80 行用例移植进上面那个测试族并改 `screen_host/geometry.py`。复核依据：`evidence/45/r5-prs.md` §3.4「#439」、`evidence/45/r5-prs.json`（`number=439`）。

## issue #365 单击桌宠可配置为「打开 AI 对话」

- 现状：点击反馈组里没有"动作"这一层——`pet/settings_interaction.py:48 build_click_rows()` 的「点击反馈」组只有音效/音量/试听/余额/自言自语（+朗读/预缓存）/台词绑定/抽奖，`grep -rn "click_action" pet/` 零命中；主宠单击因此只能播点击动画与既有反馈。
- 为什么不在 4.5：新增一个"点击动作"持久化交互（下拉：无 / 打开 AI 对话 / 打开菜单 / 自定义命令…），要过 `docs/SETTINGS-CHANGE-GATES.md` 的门；且"点一下就开聊天窗"与现有「点桌宠=轻互动」的观感取向冲突，得先定默认值与误触保护。
- 下一版目标：一行 `SettingRow("click_action", …)` + 一个默认 `none` 的动作枚举；实现只复用既有入口（`assistant` 面板的 `open_panel`、`context_menus` 的 `show_menu`），不要新造第三条通道；验收要含"动作=无时行为与今天逐位一致"。
- 可复用资产：`build_click_rows()` 的组结构（多处用例按顺序/组名断言，改造时别打乱顺序）；`pet/settings_pet_controls.py` 的行装配与 `settings_default_marks` 的登记方式；`_on_click`（`pet/window.py:3413`）是唯一判据点。
- 关联远端：issue #365 https://github.com/MerZlin/dsh-pet-indesktop/issues/365 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G3.md`「## #365」。

## issue #368 opencode 模型前缀归一（`opencode-go/<id>` → `<id>`）

- 现状：会话头那一半已修（`pet/chat/providers.py:452 OPENCODE_SESSION_HEADER`，`is_opencode_endpoint()` 主机名精确相等判据，14 条用例绿）。**模型前缀这一半没做**：`payload['model']` 三处（`:84` 测试连接 / `:1718` 流式 / `:1945` 工具规划）都是 `config.model` 原样发，`grep -rn "opencode-go" pet/` 零命中，所以设置里写 `opencode-go/deepseek-v4.1-flash` 会把这个带前缀的字符串直接发给端点。
- 为什么不在 4.5：改哪一边取决于服务端契约，而本机**没有真实 Go Key**，验不了"裸 model id 是否 200 / 带前缀是否 400"；按"没有证据不动协议"的口径留给下一版。
- 下一版目标：拿到真 Key 后二选一——(a) 服务端收裸 id：在 opencode 端点分支里加一条归一（去掉 `<prefix>/`，只对 `is_opencode_endpoint()` 命中的请求生效，非 opencode 端点零影响）；(b) 服务端收前缀：写进设置页说明。两种都要补 1 条用例（`opencode-go/x` → `x`，且 `openrouter.ai` 不受影响）。
- 可复用资产：`is_opencode_endpoint()` / `apply_opencode_session()` 的"只对命中端点动手 + 值不合规丢头不抛错"写法；`tests/test_chat_opencode_session.py` **33 例**（本代理实跑，含"其它端点不加头""环回地址不加头""值不进日志"）可直接扩成三处 payload 的归一断言。
- 关联远端：issue #368 https://github.com/MerZlin/dsh-pet-indesktop/issues/368 ；定案、当前树取证与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G3.md`「## #368」。

## issue #370 经典聊天窗头像显示桌宠实时画面

- 现状：经典窗头像恒为**文字首字母**——`pet/chat/legacy_widgets.py:499` 与 `:834` 都是 `_initial(self.character_name)`，`grep -n "setPixmap" pet/chat/legacy_widgets.py` 零命中。实时画面只做在现代窗：`pet/chat/widgets.py:1375 _update_header_avatar()` 走 `icon_pixmap(34)`，取不到才回退 `_initial(self.character_name)`（`:1391`）。
- 为什么不在 4.5：这是呈现改造不是缺陷——要把头像控件从"`QLabel` 文本"换成"pixmap + 圆角/尺寸/DPR 缩放"，还要接"桌宠帧就绪/隐藏"两个事件做刷新；本波明令不做设置页与聊天窗的新呈现面。
- 下一版目标：抽一个"头像渲染"小接口（输入角色名 + 可选 pixmap，输出控件状态），经典窗与现代窗共用，避免第二次各写一份；刷新触发复用 `icon_pixmap` 的帧就绪信号，不做轮询。验收：桌宠可见时两张窗头像都显示画面、桌宠隐藏时都退回别名首字。
- 可复用资产：`pet/chat/widgets.py::_update_header_avatar()`（现代窗那份现成实现，含空 pixmap 回退）；`pet/window.py:2441 icon_pixmap`；`tests/test_chat_legacy_alias.py` **11 例**（本代理实跑，含"改名刷新两张窗头像"、`test_modern_hidden_pet_fallback_uses_the_alias_initial`）。
- 关联远端：issue #370 https://github.com/MerZlin/dsh-pet-indesktop/issues/370 ；现状与"哪半落地了"见 `.scratch/45-release/fragments/matrix-issues-G3.md`「## #370」与 `pr-372.md`。

## issue #376 macOS 的音乐能力本身（死按钮那一半已修）

- 现状：**死按钮那一半已修**——`pet/music/settings.py:150 music_supported()` 是平台唯一判据，菜单投影与回调闸同源，`tests/test_issue_376_music_platform_gate.py::test_music_actions_are_absent_on_macos` 钉住"非 Windows 不出音乐子菜单"。**能力本身仍未实现**：传输控制 / 播放器定位 / 浏览器媒体会话三块都建在 Windows 的系统媒体控制与注册表/进程枚举之上（`pet/music/players.py::_search_filesystem` 非 Windows 直接返回 `None`）。
- 为什么不在 4.5：macOS 要另一套媒体会话来源（`MPNowPlayingInfoCenter` / AppleScript / `MediaRemote`），属新平台能力而不是修 bug；本机没有 macOS，一条也没法验。
- 下一版目标：按"最小可用"接一条 macOS 播放状态来源（优先 AppleScript 问 Music/Spotify 的在播与位置，拿不到就降级为"不显示歌词"而不是显示错行），再接歌词与唱歌门；验收必须有真 Mac。
- 可复用资产：`music_supported()` 这个唯一平台判据（新平台只需让它返回 True）；`pet/music/lyric_controller.py` 的冻结/估算/手动对齐三态（与平台无关，可直接复用）；`tests/test_issue_376_music_platform_gate.py` **6 例**（本代理实跑，含 `test_music_actions_are_absent_on_macos`）。
- 关联远端：issue #376 https://github.com/MerZlin/dsh-pet-indesktop/issues/376 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G3.md`「## #376」。

## issue #386 穿透判定改按按钮 / 右键（现在是窗口级二值）

- 现状：穿透是**窗口级二值**，不是按按钮——`pet/window.py:4143 set_mouse_through()` → `:4156 _apply_effective_mouse_through()`：Windows 走原生 `WS_EX_TRANSPARENT`，其它平台走 `WindowTransparentForInput`，两种都是"整窗收不到或整窗收到"。已有的是逐像素判定（`pet/platform_passthrough.py`）与气泡独立穿透（`#367` 落地），但"按某个按钮/某一块区域短路"没有。
- 为什么不在 4.5：这是新交互面（用户想右键穿透、左键不穿透一类），要新增持久化配置并重新定义"穿透态下菜单怎么弹"；且它会与逐像素控制器、气泡穿透、灵动岛三层既有判定叠加，风险面大。
- 下一版目标：先定语义再改代码——把"哪些输入事件穿透、哪些不穿透"写成一张真值表（左/右/中键 × 是否在身体像素上 × 是否有气泡），然后让平台层照表下发（Windows 用 `WM_NCHITTEST` 返回 `HTTRANSPARENT` 才能做到"部分穿透"，`WS_EX_TRANSPARENT` 做不到）。
- 可复用资产：`pet/platform_passthrough.py::passthrough_decision` 的纯函数判据与 `QtPerPixelInputController` 的轮询/自锁教训（Linux 上的自锁见 issue #412）；`pet/bubble_click_through.py` 的"交互期间强制撤位"写法；`tests/test_platform_passthrough.py` 的 macOS/非 macOS 双腿用例。
- 关联远端：issue #386 https://github.com/MerZlin/dsh-pet-indesktop/issues/386 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G4.md`「## #386」。

## issue #390 WorkBuddy / CodeBuddy 的官方适配

- 现状：通用只读通道今天就有（`pet/agent_link/__init__.py:3130 class CustomAgentMonitor`，配置 `agent_link.custom_agents`，清洗 `pet/config.py::_clean_custom_agents`，上限 `_CUSTOM_AGENT_MAX = 8`，协议 `docs/AGENT_LINK_PROTOCOL.md` §4）。但这两个产品**没有适配器**：`grep -rn "workbuddy\|codebuddy" pet/` 零命中（唯一命中是某份历史报告里的 `.workbuddy/` 目录名，与本功能无关）——**通用协议不等于用户请求已实现**。
- 为什么不在 4.5：官方适配 = 一个解析器 + 事件映射 + 文档章节 + 回归，属新能力；而用户今天已经能自己接（给一个 JSONL 就能联动），本版把口径说清即可。
- 下一版目标：先按需求量决定是否内置；若内置，照 `examples/marvis-custom-agent/` 的形态写一份"第三方接入样板"（示例目录 + 13 条静态守卫），比在核心包里加解析器更省，且不会让 `CustomAgentMonitor` 变成第二个协议真源。
- 可复用资产：`examples/marvis-custom-agent/`（PR #236 落地，含相对链接修正、`%APPDATA%` 三种展开方式、`--help` 崩溃修复）；`_clean_custom_agents()` 的清洗与上限；`docs/AGENT_LINK_PROTOCOL.md` §4 的字段说明。
- 关联远端：issue #390 https://github.com/MerZlin/dsh-pet-indesktop/issues/390 ；回复口径（必须先说清"没有官方适配"）见 `.scratch/45-release/REMOTE-ACTIONS.md` §4.3。

## issue #398 待办提醒增加"移动桌宠到前台"这类投递方式

- 现状：提醒到达时的投递路径只有三条，**没有"移动桌宠"**——`pet/todo/reminder.py:449 _notify_fire()`：气泡 `win.show_bubble`（有交付确认，返回 False 视为未送达）→ 不达则 `app.system_notify`（受 `system_notifications_enabled` 门控）→ 最后 `_speak_fire` 走语音通道；免打扰期间三者一并压住并进暂存队列（`:457` 起）。
- 为什么不在 4.5：新增第四种投递方式 = 新配置项 + 新观感（桌宠突然跑到屏幕中间），且必须与免打扰、全屏、跨屏开关、锁屏四条既有闸门对齐；属新功能面。
- 下一版目标：加一个默认关的"提醒时把桌宠带到前台"选项，实现只复用既有 `overlay_shell.move_sprite_to_screen()` / `bring_to_front()`（`#409` 已落地"只抬 z 序不激活"），并且**必须**埋在免打扰判定之后（免打扰期间不许动窗口）；验收要含"免打扰时不移动 + 送达失败仍回落到系统通知"。
- 可复用资产：`_notify_fire()` 的三级投递与交付确认制；`pet/window_alerts.py` 的 `quiet_blocked` / `defer_quiet` 闸门；`pet/overlay_window.py::bring_to_front()`（`#409`）。
- 关联远端：issue #398 https://github.com/MerZlin/dsh-pet-indesktop/issues/398 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G4.md`「## #398」。

## issue #412 Linux Wayland 逐像素穿透自锁（已立项）

- 现状：缺陷**仍在树上**。`pet/overlay_window.py:56` 仍 `from .platform_passthrough import QtPerPixelInputController`（实例化 `:405`），非 Windows 一律走"轮询 `QCursor.pos()` 决定整窗穿透"；`pet/platform_x11_input.py` 与 `tests/test_platform_x11_input.py` 在当前树**都不存在**（PR #383 未合入）。根因结构性成立：穿透态 ⇒ 合成器不再投递指针 ⇒ 光标位置陈旧 ⇒ 输入区域永不开（自锁）。**2026-12-13 勘误（同 P3，按当前代码复核）**：「都不存在（PR #383 未合入）」已被当前树推翻——`pet/platform_x11_input.py`（411 行）与 `tests/test_platform_x11_input.py`（203 行 / 10 个 test 函数）都在树上，XFixes 落盘层已由 `platform_passthrough.py:66` 导入、`:287` 的 `_apply_region` 调 `:318` 的 `apply_input_region` 接上，`overlay_window.py` 现为 `:60` import / `:460` 实例化。X11/XWayland 下输入区域不再由产品侧 10ms 轮询光标决定（命中测试在 X 服务器侧），失败才回退整窗开关；原生 Wayland（无 `DISPLAY`）仍返回 `no-display` 走回退。「真机证据缺失」那半不变：Windows 上该模块是死代码，GNOME/Wayland + xcb 会话的两窗口探针仍未复跑。
- 为什么不在 4.5：① 发布平台是 Windows，本地只能拿"import 安全 + 纯函数单测"，拿不到任何行为证据；② 它是**输入区域来源的设计更换**（离屏渲染 + alpha 阈值 + 矩形合并 + 两级缓存 + 共享 X 连接引用计数 + `BadWindow` 处理），按仓库风险分级要双门（独立静态审 + 真跑），而真跑只能在 Linux；③ 作者自登 4 条未验证（macOS 未实机、原生 Wayland 缺陷未修、多屏未验、CI 无法覆盖真实指针投递）。
- 下一版目标：作为**输入/穿透专项首批候选**落地，起点就是 PR #383（597 行，`libavoid`/XFixes 都不用重写）。落地前须拿到两件：① 作者那台 GNOME/Wayland + xcb 会话上两窗口探针的复跑输出；② "1:1 掩码"与"2px 自适应"的取舍口径（按 PR 报告 §6.5）。另加一条产品面：原生 Wayland 下若走不到 XFixes，要在 `platform_uses_x11_input_region()` 的说明里给用户可见提示，不要静默回落。
- 可复用资产：`pet/platform_x11_input.py` 整块与 `tests/test_platform_x11_input.py` 11 例（docstring 声明不建真实 X 连接，Windows 上大概率可跑，合并时须实跑确认）。**2026-12-13 勘误**：当前是 10 个 test 函数 / 12 个用例，文件已在树上；`PetSprite.input_revision()` 的"帧/位置/缩放/旋转/DPR 打成代次"思路；`Xlib BadWindow` 吞窗口销毁竞态的处理器。
- 关联远端：issue #412 https://github.com/MerZlin/dsh-pet-indesktop/issues/412 ；技术理由与临时绕法（`PET_RENDER_TOPOLOGY=legacy`）见 `.scratch/45-release/REMOTE-ACTIONS.md` §4.3 与 `fragments/matrix-issues-G5.md`「## #412」。

## issue #413 便携包的素材补全与「检查文件完整性」入口

- 现状：11 段是**基础包（core 分件）**，不是丢文件——`docs/PACK-PUBLISHING.md` §0 的分件规则（`core` + `extra1..extraN` 按 ~256MB 切块，用户按需下载），`packs-index.json` 里 `shenshen base 2.0.0` 就是 `core + extra1..extra6` 七个分件。**没有**任何"我的素材缺不缺 / 能不能校验"的入口：`grep -rn "check_integrity\|完整性" pet/character_packs_page.py` 零命中，只有 `pet/pack_download.py:725` 里合并阶段的内部完整性判定。
- 为什么不在 4.5：这是设置页/素材页的新入口（新增 UI + 新交互），本波明令不做；且"完整性"要先定口径（对哪些文件算哈希、缺分件算不算"不完整"、下完自动校验还是手动点）。
- 下一版目标：① 素材页加一个"检查文件完整性"按钮，逐包比对 `packs-index.json` 声明的分件与本地实文件（`install_part` 已带摘要校验，复用同一套），结果按"完整 / 缺分件（可直接下载）/ 摘要不符（需重下）"三态显示；② 顺带把"core 只有 11 段是正常的"这句话写进空态文案，避免下一次同样的提问。
- 可复用资产：`packs-index.json` + `pet/pack_download.py` 的 `install_part`/Range 续传/摘要校验；`pet/character_packs_page.py::pending_deletions` 那种"独立枚举、不依赖另一份真值"的显示口径；`docs/PACK-PUBLISHING.md` §0。
- 关联远端：issue #413 https://github.com/MerZlin/dsh-pet-indesktop/issues/413 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G5.md`「## #413」。

## issue #416 主动找我聊天，并且我能回应

- 现状：现有"主动"能力都是**单向气泡**，没有可回应的会话线程——主动识屏的出口是 `pet/proactive/__init__.py:252 _forward_bubble()` → `window.show_bubble(text, duration_ms=…)`，文本即完；答复全文会同步进会话（`_forward_reply_sync`），但那是**记账**，不是"这是一条等你回复的回合"。
- 为什么不在 4.5：它要求"主动发起 + 可回应"成为一个真的会话回合（进会话列表、有未读、能接 steer），等于给助手加一条**主动回合**语义；与 4.5 的回合/steering 契约（`pet/chat/steering.py`、`ChatService._finished` 的记忆提炼快照）正面相关，收口期不掺。
- 下一版目标：把"主动回合"做成显式的会话事件（`origin=proactive`），复用既有 turn/steering 契约而不是另开一条；先只做"主动发一句 + 用户回一句进同一会话"，不做长期人格化主动对话。
- 可复用资产：`pet/chat/steering.py`（队列绑定 turn + session，提交仲裁只在 `_open.on_submit`）、`pet/chat/lifecycle.py` 的回合生命周期、`pet/proactive/__init__.py` 的识屏触发与免打扰闸（`quiet_blocked` / `defer_quiet`）。
- 关联远端：issue #416 https://github.com/MerZlin/dsh-pet-indesktop/issues/416 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G5.md`「## #416」。

## issue #419 多显示器拖动（`allow_cross_screen` 默认关是**有意**的）

- 现状：跨屏能力由全局键门控、**默认关**——`pet/config.py:1454 "allow_cross_screen": False`（读入兜底 `:2521` 同样 `False`），`AGENTS.md` 写明"off = 每只宠只留在启动那块屏、拖不过去、不建第二个宿主"；设置页 `pet/settings_pet_controls.py:369` 的行与其"重启生效"说明是唯一入口。所以"只能在主显示器拖动"在开关关闭时是**设计要求**，不是 bug。
- 为什么不在 4.5：这一条不是待修缺陷，是**要不要改默认值**的产品决定；把默认改开会让单屏用户与旧行为不再逐位相同，也把"混合 DPI 试验开关"的暴露面变大。
- 下一版目标：二选一，(a) 维持默认关，但把"想跨屏请打开这个开关并重启"做成首次遇到拖动到边缘时的**一次性提示**（比藏在一页设置里更可发现）；(b) 若主线决定默认开，必须同时给"开着的坏处"一份书面结论（混合 DPI 回退、每屏一窗的构建成本），并在 `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` 登记。
- 可复用资产：`pet/settings_pet_controls.py` 的三个跨屏行与它们的"重启后生效"文案；`tests/test_overlay_cross_screen_switch.py` / `tests/test_settings_cross_screen.py` 的开关契约；`AGENTS.md` §「Two render topologies」里 off 状态的完整定义。
- 关联远端：issue #419 https://github.com/MerZlin/dsh-pet-indesktop/issues/419 ；定案与回复草稿见 `.scratch/45-release/fragments/matrix-issues-G5.md`「## #419」。
  2026-11-10（R5 复核）状态订正——该 issue **已不在开放列表**（`gh issue list --state open` 只读复核，远端已关闭）。本地没有关闭原因记录，因此**不据此改写上方定案，也不删本节**——上面那条「`allow_cross_screen` 默认值要不要改」是产品决策，issue 关闭与否不改变它还待拍板；台账按「远端关闭 ≠ 台账可删」的口径保留。若日后要做 (a)/(b) 任一选项，先补一条「#419 关闭时给用户的口径是什么」，避免与既有回复自相矛盾。复核依据：`evidence/45/r5-prs.json` 的 `open_issues` 与 `evidence/45/r5-prs/raw/issues-open.json`。
  2026-11-14（C2 复核，补一句）：**远端已关闭 / 不在 102 条 open 清单**——本次 C2 实拉的 102 条 open issue 里
     没有 `#419`（`evidence/45/c2-triage/raw/issues-open.md` 无命中，`grep -cE "^\| ?419 " issues-open.md` = 0），
     与上一条 2026-11-10 的 R5 结论一致。按本文件「远端 issue 被关闭 ≠ 台账条目可以删」的口径，**本节保留、字段不动**；
     本节待办的仍然是「`allow_cross_screen` 默认值要不要改」这件产品决策。

## `pet/assistant/pet_voice.py` 执行授权那句（桌宠只代言写授权）

- 现状：`pet/assistant/pet_voice.py::_confirm_card_types` 只登记 `WriteConfirmDialog`；`ApprovalWatch` 靠**面板**的 `QEvent.ChildAdded` / `ChildPolished` 看见确认卡。执行确认卡是 `pet/chat/exec_confirm.py::QtConfirmBroker._present` 用 `parent = self._parent_provider() if ... else None` 建出来的，而生产装配 `pet/chat/exec_runtime.py::_default_broker` 只给 `surface_provider`（`QtConfirmBroker(surface_provider=lambda: _surface_available(config))`）、不给 `parent_provider` ⇒ `parent is None`、卡是**独立顶层窗**，面板收不到任何 ChildAdded。口径钉子：`tests/test_assistant_pet_voice.py::test_the_exec_approval_card_has_no_seam_into_the_pet`（上面任一条被改掉它就红）。
- 为什么不在 4.5：结构上做不到而不只是没排期——`QtConfirmBroker` 唯一的"卡已展示"通知面是 `ask(..., on_shown=)` 这个**每请求传入**的回调（由 `pet/agent_exec/coordinator.py` 提供、在**协调器线程**上执行），既没有信号也没有监听表，第三方无从挂接；要接上必须动 `pet/chat/exec_runtime.py`（传 `parent_provider` 或新事件缝）与/或 `pet/chat/exec_confirm.py`（加"已展示"信号），两处都在 4.5.0 收口工单的范围外，而执行确认面是**安全面**（只许收紧或等价）：给这张卡加父窗会改它的模态与归属，必须单独过审。4.5 因此选择"如实不覆盖 + 登记台账"，并把 `pet_voice.py` 的 docstring 从「写授权 / 执行授权」收窄成只声明写授权。
- 下一版目标：二选一。(a) `_default_broker` 接受 `parent_provider`，把执行卡建在**发起这一轮的那只宠的面板**上（成了面板子窗 ⇒ 既有 ChildAdded 缝自动看见它，`_confirm_card_types()` 加入 `ExecConfirmDialog`），同时复核模态、默认焦点、父窗销毁与 60 s 期限；验收要求真卡跑一次、真点击仍必须产生 `allow`。(b) 给 `QtConfirmBroker` 加一个"已展示"信号（`on_shown` 在协调器线程，任何 GUI 动作必须排队转回），由 `AppShell` 转成 queued 信号喂给桌宠代言。两条都要把上面那条钉子用例从"不许冒"改成"冒一句"。
- 可复用资产：`pet/assistant/pet_voice.py` 的 `ApprovalWatch` / `_confirm_card_types()` / `voice_for` / `say_approval`，判据仍只有 `pet/assistant/notify.py::should_notify`；`tests/test_assistant_pet_voice.py` §3 的四条写授权用例可原样挪成执行授权的对照；`pet/chat/exec_confirm.py::_present` 是 (a) 的唯一改动点，`QtConfirmBroker.__init__(parent_provider=)` 形参已经存在。
- 关联远端：issue #365 https://github.com/MerZlin/dsh-pet-indesktop/issues/365 （**不是它的修复**：那条讲"单击桌宠打开 AI 对话"，本条讲"桌宠作为助手的反馈面"，同属桌宠 ↔ 助手交互面；本条自身**没有对应 issue，需要新开一条**，本轮未开——远端写操作一律不执行）。判定依据见 `.scratch/45-release/fragments/fix-pet-voice.md`。

## issue #395 内置角色是否该自带全量随机动作（`events`/`random` 现在随素材包分发）

- 现状：发布形态是「内置只带 core 闭包 11 段，随机动作/余额动作走素材包」，算式的唯一出处是 `pet/catalog.py::build_categories` 的 `acts` 段（实测 `:778-794`：`known = {DIR_IDLE, DIR_TURN, DIR_MOVE, DIR_CLICK, DIR_DRAG}`，只有 `folder == DIR_RANDOM or folder not in known` 才进随机池，`events/balance` 因此也进池）。本版把这条形态**落到了本机构建**：`scripts/build_onedir.ps1` 的 `[1.55/3]` 裁剪段 + `$devActionCats = @('events', 'random')`（实测 `:783`，删除循环 `:792`，`-KeepDevAssets` 才保留、`-SkipBuild` 也执行、裁完对产物验 core 五类）。所以本机现在打出来的包里 `shenshen` 的 `acts` 为空——与 CI 自 2026-10-22 起的包一致，**不是本版新引入**的行为。保留清单实测（`videos` / `frameseq` 各 11 段）：`idle` 1（待机呼吸休闲）、`move` 3（左转奔跑 / 漂浮踏步 / 螃蟹走路）、`turn` 1（东张西望）、`click` 5（点击回应 ×5）、`drag` 1（被鼠标拖拽悬空反馈）。能力没丢：`packs-index.json` 的 `shenshen` 2.0.0 = `core` + 6 个 `extra`，合计 1,344,079,752 B，用户在设置页下载后随机动作齐全。issue #395 报的正是「chat 版播放动作中无随机动作选项」，但**报者正文为空**（`.scratch/45-release/raw/issues/395.md` 只有标题、0 comments），按 needs-info 处理，不替他猜。
- 为什么不在 4.5：这是**发布形态**的取舍而不是缺陷。改「内置带全量」要同时改三端 CI 的裁剪步骤、`scripts/verify_installer.ps1` 的严格口径门、`scripts/build_onedir.ps1` 的裁剪段，以及素材包分件口径（内置全量之后 extra 分件就在重复分发同一批字节）——一处拍错，四处机器判据跟着动，属发布决策，不是收口期能替用户定的。
- 下一版目标：二选一，并把结论写进 `docs/ONEDIR_PACKAGING.md`。① 维持现状（内置 core + 素材包）：把「随机动作要下载 shenshen 素材包」写进右键「随机动作」桶的空态文案与设置页素材行（用户点得到的那一处说清），并据此定 issue #395 的回帖口径；② 若判「内置应带全量」：三端 CI 与本地三端构建脚本一起取消裁剪，`verify_installer.ps1` 的 dev-material 门改成「允许 `events`/`random` 但必须出现 core 五类」，重算体积（实测带全量时 chat payload 1,969,942,932 B / setup.exe 1,650,835,577 B；裁后 580,494,441 B / 304,151,130 B）。
- 可复用资产：`scripts/build_onedir.ps1` 的 `$devActionCats` + 裁剪段（幂等、`-SkipBuild` 也执行、裁完验 core 五类缺一 `throw`）；`tests/test_installer_variants.py` 契约 8 的 `_PRUNE_PROBE` / `_prune_block` / `_run_prune`（把那段代码抽出来在假 bundle 上真跑）；`tests/test_ci_workflows.py::test_slim_step_matches_the_build_script_category_list`（CI 类目 vs 构建脚本类目逐项对账，改一处不改另一处即红）；`pet/catalog.py::build_categories` 的 `acts` 算式；`packs-index.json` 的 core/extra 分件与 `pet/pack_download.py::install_part` 的摘要校验。
- 关联远端：issue #395 https://github.com/MerZlin/dsh-pet-indesktop/issues/395 （报者正文为空，属 needs-info；本条是维护者侧的形态取舍，**需主线拍板**）。构建侧取证见 `.scratch/45-release/fragments/fix-payload-slim.md`（裁剪前后逐类体积表）与 `fix-upgrade-stale-files.md`。本轮零远端动作。

## 助手面板的措辞与内置配方的内容取向（属产品决策）

- 现状：四处仍是开发者口吻，逐处可复核。① `pet/assistant/settings.py:1074`：「开着它才能读写工作区、跑命令。默认开启。」（把「干活」解释成读写文件 + 跑命令）；② 高级层「配方与执行状态」的说明已从 `len(RECIPES)` 派生条数（当前 9 条，不再手抄 8）；③ 任务记录空态 `pet/assistant/task_log.py:95 EMPTY_HINT = "让助手整理文件或跑命令后，这里会留下记录。"`；④ `pet/agent_exec/recipes.py` 当前 9 条内置配方为 `py_version` / `node_version` / `uv_version` / `git_status` / `git_diff_stat` / `git_log_oneline` / `py_run_file` / `py_pytest` / `py_module`（`pet/agent_exec/__init__.py` 已同步为 3 条 L2 + 6 条 L3）——**全是版本探测 + git/python 工程命令**，非开发者用户看不到自己的场景。第四轮 UI 终审把这一整组列为 P2（措辞/内容取向，不是实现缺陷）。
- 为什么不在 4.5：这不是措辞 bug 而是**产品取向**。改「配方」这个名字要连带动设置页文案、`pet/chat/exec_status_dialog.py` 的只读表、`pet/chat/agent_exec_tool.py:252`（**模型读到的那段工具描述**）与对外回帖口径；改配方内容则要新增/替换 recipe 的 `recipe_id` + 副作用说明 + `min_tier`，`tests/test_agent_exec_settings.py` 与提示词快照会一起红。收口期只做「不许说错」的修（第三轮已把 `L2`/`L3` 换成人话），不做取向改版。
- 下一版目标：先定**受众口径**（桌宠用户 vs 开发者），再一次性改三件：① 名字（「配方」→ 用户能懂的词，做成一处映射，界面与工具描述共用）；② 开关说明与空态改成「用户视角的后果」而不是能力清单；③ 视口径补 2–3 条非开发配方（整理下载目录 / 按清单改名 / 批量归档），每条必须同时给 `min_tier`、副作用说明与档位断言。验收：设置页与只读表不再出现内部档位标识（既有断言已钉），新增配方各自有档位用例。
- 可复用资产：`pet/agent_exec/confirm.py::tier_word()`（三档人话的唯一映射，确认卡与只读表共用，改词只改一处）；`pet/agent_exec/recipes.py` 的 `Recipe` 数据类 + `RECIPES_BY_ID` / `recipe_for` / `to_payload`（加配方只动数据，不碰执行器）；`pet/assistant/task_log.py::EMPTY_HINT` 单点常量；`tests/test_agent_exec_settings.py` 的「一个 `L2`/`L3` 都不许出现 + 逐条按 `tier_word` 对齐」断言。
- 关联远端：issue #246 https://github.com/MerZlin/dsh-pet-indesktop/issues/246 （「关于后续软件研究开发的大方向策略思考」——同属产品取向的讨论面；**不是它的修复**，本条自身**没有对应 issue，需要新开一条**，本轮未开）。判定依据：第四轮 UI 终审记录与 `pet/agent_exec/recipes.py` 的实跑输出。

## 助手 / 肥鱼 / AI 对话：同一个东西的多个自称（口径统一）

- 现状：同一个面板同屏多种叫法，逐处可复核：细头品牌字是「肥鱼助手」（`pet/assistant/panel.py` 的 `self.wordmark`，实测文本「肥鱼助手」，断言在 `tests/test_assistant_panel.py`）；检索结果的角色标签是「助手」（`pet/assistant/search_ui.py:78 ROLE_LABELS = {ROLE_USER: "你", ROLE_ASSISTANT: "助手"}`）；写确认卡说「要让肥鱼新建 …」（`pet/assistant/write_confirm.py:137`，`title = f"要让肥鱼{verb} {name} 吗？"`，同一句的兜底在 `:132`）；任务记录空态说「让助手整理文件…」（`pet/assistant/task_log.py:95`）；桌宠代言气泡说「弄好了 · 点我看」（`pet/assistant/pet_voice.py`）；入口本身在 issue 与菜单里又叫「AI 对话」/「肥鱼助手」。对话元信息还会出现「助手 · 刚刚」（`pet/assistant/chrome.py:226 format_relative_time` 的「刚刚」+ 角色标签）。
- 为什么不在 4.5：改名是**跨面一致性**改动，不是改一处字符串——凡是「称呼用户看到的那个东西」的地方都要一起改，而每一处都有断言钉着当前字面量（例如 `test_assistant_panel.py` 断言 `wordmark.text() == "肥鱼助手"`、`tests/test_agent_write*.py` 断言卡片标题里的动词）。收口期只在 `pet_voice` 那一处改过措辞（「整理好了」→「弄好了」），没有做整体口径；第四轮终审把它列为 P2，理由是"遮住头像认不出是谁家的"。
- 下一版目标：先定**一个**称呼，做成单点常量（放 `pet/assistant/chrome.py` 或主题模块），四处引用它；验收要机器可查——面板可见文案里不再出现第二种自称，且既有断言改成引用同一个常量（不许在测试里各写一份字面量）。同时写清**哪一处不跟着改**：`search_ui` 的「你 / 助手」是检索结果的**说话人标签**，与品牌自称是两件事，要么一起统一、要么在文档里说明为什么保留。
- 可复用资产：`pet/assistant/chrome.py`（品牌字、相对时间、行内按钮几何都在这一个模块，是"面板文案单点"的天然落点）；`pet/assistant/write_confirm.py::_title()` 的「人话标题」写法（工具名不上屏，只写动词 + 目标）；`pet/assistant/search_ui.py::ROLE_LABELS` 单点表；`tests/test_assistant_panel.py` 与 `tests/test_agent_write.py` 两族现成断言（改词的判据直接复用）。
- 关联远端：issue #365 https://github.com/MerZlin/dsh-pet-indesktop/issues/365 （报者用的名字就是「打开 AI 对话」，与本条"同一个入口多种叫法"同源；**不是它的修复**，本条自身**没有对应 issue，需要新开一条**，本轮未开）。判定依据：第四轮 UI 终审的辨识度结论（4/7，未达标）里点名的正是这类问题。

## macOS / Linux 本地构建脚本缺素材裁剪（`build_macos.sh` / `build_linux.sh`）

- 现状：Windows 本地构建已与 CI 同口径，mac/linux 没有。逐处实测：`scripts/build_onedir.ps1:783` 有 `$devActionCats = @('events', 'random')`、`:792` 是删除循环（`-KeepDevAssets` 才保留、`-SkipBuild` 也执行、裁完验 core 五类）；而 `grep -n "events\|random" scripts/build_macos.sh scripts/build_linux.sh` **零命中**。CI 三端是在源码树上删的（`.github/workflows/build-windows.yml:144-145`，`build-macos.yml:122-123`、`build-linux.yml:125-126` 同一段）⇒ **CI 产物干净、本地 mac/linux 产物带 dev 素材**。机器判据只覆盖到 Windows：`tests/test_ci_workflows.py::test_slim_step_matches_the_build_script_category_list` 对的是三端 CI 与 `build_onedir.ps1` 的类目表，两个 shell 脚本不在判据里。
- 为什么不在 4.5：本版交付物是 Windows 安装包，手上没有 mac/linux 机器——按本仓口径，没跑过的构建脚本改动不能宣称可用（同一把尺子用在 PR #383 / #412 上）。而且正确形态不是"复制粘贴到两个脚本"，是抽成一个三端共用的最小脚本（类目表、幂等、core 闭包校验都只有一份），否则三处类目表还会各自漂。
- 下一版目标：① 抽 `scripts/prune_bundled_assets.py`（入参：产物 characters 根 + 变体；行为与 `build_onedir.ps1` 那段逐项等价，含幂等与 core 闭包五类校验），`build_onedir.ps1` 改调它，`build_macos.sh` / `build_linux.sh` 在打包之后同样调用；② 把 `test_ci_workflows.py` 那条对账从「CI vs ps1」扩成「CI vs 共用脚本 vs 三端调用点」；③ 验收必须在 mac/linux 上真跑一次（`-SkipBuild` 复用既有 onedir 也算），给出裁剪前后 `find dist-onedir/<变体> -type f | wc -l` 与安装包体积两组数字。
- 可复用资产：`scripts/build_onedir.ps1` 的裁剪段（实测删掉 22,962 个文件 / 1,389,448,491 B，两个 setup.exe 从 1,650,835,577 / 1,646,896,681 降到 304,151,130 / 300,214,277）；`tests/test_installer_variants.py` 契约 8 的 `_run_prune`（把一段 shell 代码抽出来在假 bundle 上真跑，是"给构建脚本写行为测试"的可复用样板）；`docs/ONEDIR_PACKAGING.md` §「内置素材只带 core 闭包」；`tests/test_packaging_keyring_notices.py::test_windows_build_script_keeps_its_utf8_bom` 提醒：动 `.ps1` 要走字节级编辑（BOM 丢了 PS 5.1 会按 ANSI 读）。
- 关联远端：issue #21 https://github.com/MerZlin/dsh-pet-indesktop/issues/21 （macOS/Linux 打包漏 `--add-data integrations`，同属"非 Windows 本地/CI 打包口径缺失"；该 issue 已关闭，**本条不是它的回归**）。取证与建议见 `.scratch/45-release/fragments/fix-payload-slim.md` §风险与未覆盖 3。

## `pet/chat/agent_progress.py` 读类完成词「读完」不是读类专属

- 现状：`TOOL_SPECS` 里 `fs_read`（`:139`）、`fs_read_many`（`:144`）、`fs_document`（`:160`）的完成词都是「读完」，与各自标签（「读取文件」/「批量读取」/「读取文档」）**没有共享 ≥2 字的主题词**。今天**不可达**：表级守卫只在"同一图标下存在一档可挂播报的非读类工具"时才判，而 `📁` 下的非读类工具 `fs_mkdir` / `fs_copy` 与 `📄` 下的 `fs_pdf_create` 全在 `SOBER_TOOLS`（`:119`，13 个工具，进这个集合就不挂人设播报）⇒ 撞面不存在。守卫是 `tests/test_chat_agent_progress.py::test_a_read_done_word_is_never_speakable_by_a_narratable_tool_on_the_same_glyph`，判据函数 `_topic_shared(done, label)`。**所以有人把其中任何一个移出 `SOBER_TOOLS`，这条立刻红**——而且红得对：那条播报会被 `cards.step_tool_kind` 认成读，失败卡就会写下「只做了查看和读取，文件没有被改动」（半句真、半句假）。
- 为什么不在 4.5：它是**表数据**的一致性问题，不是可达缺陷——今天没有任何组合能触发；改它要动三个工具的完成词（用户看得见的进度行文案），而第四轮只要求"登记 + 给触发条件"，没有要求在收口期改可见文案。
- 下一版目标：二选一，并把理由写进表旁的注释。① 给这三条完成词各加自己的主题词（例如「读完文件」/「读完这批」/「读完文档」，与 `fs_list`「看完目录」、`web_fetch`「读完网页」同一口径）；② 把 `_topic_shared` 的判据从"完成词"改成"完成词或标签"（那样「读完」+「读取文件」共享「读」以外的主题词是否够，要在注释里算清）。**触发条件是改 `SOBER_TOOLS`**：任何工具被移出该集合时，同一图标下的读类完成词必须先满足专属判据。验收：表级守卫在改后仍绿，并做一次变异验证（临时把 `fs_copy` 移出 `SOBER_TOOLS`，那条必须红）。
- 可复用资产：`tests/test_chat_agent_progress.py` 的 `_topic_shared` + 那条表级守卫（它自己会断言"扫到了撞面"，防止变成空转）；`pet/chat/agent_progress.py::SOBER_TOOLS` 的注释（逐个写了为什么在列：`fs_move` 真的搬走源文件、删除会移走东西…）；`tests/test_assistant_ui2_cards_fact.py::test_a_narrated_schedule_tool_never_reads_as_read_only`（端到端邻居：播报 × 4 档定时任务写类工具 × 3 种触发形状）。
- 关联远端：issue #416 https://github.com/MerZlin/dsh-pet-indesktop/issues/416 （主动回合那条：助手"说了什么"与"干了什么"必须是同一件事，与本条同属回合内文案的可信度；**不是它的修复**，本条自身**没有对应 issue，需要新开一条**，本轮未开）。判定依据：第四轮 UI 终审把它列为 P2 遗留，并给了触发条件（改 `SOBER_TOOLS` 时一并处理）。

## 助手面板细头显示「此刻在做什么」的实时动作

- 现状：细头只有一行——「小头像 + 品牌字 + 当前会话标题 + 三个入口」，`pet/assistant/panel.py` 的顶栏文档串（实测 `:1653`）写的就是 `小头像 肥鱼助手  当前会话标题  [新对话] [历史] [更多] − ×`；**没有**"这一刻在做什么"的位置。动作进度只出现在会话流里的卡片与进度行（`pet/chat/agent_progress.py::TOOL_SPECS` + `pet/assistant/cards.py::file_fact`）。细头的可见性/几何判据在 `pet/assistant/chrome.py::fit_header_title`（空会话只收品牌竖线、标题位保持可见，`panel.header_title()` 是它的读法），第三轮已把它钉成"两档两态三入口 drift 0"。
- 为什么不在 4.5：这是**新的呈现面**（要在细头加一行随回合状态变的内容，接 `agent_progress` 的实时步 + 三种终态），而第四轮给它的定位是 P2「辨识度往上走的两件事」之一。收口期动细头会把刚钉好的 drift 0 几何守卫与 26 张视觉基线一起带动，风险与收益不成比例。
- 下一版目标：在头像右侧加**一行**（不是新区域）：`在看『下载』…／在写 归档.md／等你点头`，数据只取既有 `agent_progress` 的当前步（不新造第二个真源），空闲时整行收起。验收必须机器可查：① 940/860/**1200** 三档 × 空会话/有标题/有动作 三态的三入口 x 坐标 drift 仍为 0（今天 `tests/test_assistant_panel.py::test_the_three_entries_do_not_move_when_the_title_appears` 只参数化 940/860，1200 档只有探针证据、没有机器守卫——本条落地时一并补上）；② 这一行的文字长短变化不许把内容列或输入区顶动。
- 可复用资产：`pet/assistant/chrome.py::fit_header_title` / `format_relative_time`（细头的唯一判据与时间口径）；`pet/chat/agent_progress.py::TOOL_SPECS` 的「动作名 + 完成词」（一行文案的素材已齐，不需要新词表）；`tools/assistant_ui_shot.py`（26 张视觉基线：940×680 / 860×580 各 13 态，缺失 0，耗时 54.1 s）；`pet/assistant/panel.py::header_title()`。
- 关联远端：issue #370 https://github.com/MerZlin/dsh-pet-indesktop/issues/370 （同为"聊天窗头部显示桌宠/回合的实时状态"；**不是它的修复**，本条自身**没有对应 issue，需要新开一条**，本轮未开）。判定依据：第四轮终审辨识度 4/7 的结论里点名这是"往上走的两件事"之一。

## 历史页选中行的行内按钮：`⋯` 与 `×` 同时出现

- 现状：行内按钮是**一次画两颗**——`pet/assistant/chrome.py::rail_row_actions()`（`:169`）固定返回 `[(ACTION_MENU, …), (ACTION_RUNNING if busy else ACTION_DELETE, …)]`，几何常量 `RAIL_ACTION_SIZE = 20`、`RAIL_ACTION_GAP = 2`、`RAIL_ACTION_INSET = 4`（`:60-64`）；画与点共用这一份返回值（`RailItemDelegate.paint` `:706` 与 `panel.py` 的命中判定 `:4454` / `:4505` 都调它）。于是选中或悬停一行时，右侧约 46 px 内同时出现「⋯」和「×」，删除与「更多」在观感上等权。第四轮终审把这条列为 P2（观感，不是功能缺陷）。
- 为什么不在 4.5：改它是**行内操作语义**的调整（要么把删除收进 `⋯` 菜单，要么只在悬停显示删除、选中态只留 `⋯`），会动「画在哪 = 点在哪」这条单一来源契约、`busy` 行没有删除键的既有规则，以及三个 `RAIL_ACTION_*` 几何常量；收口期只登记，没有改可见交互。
- 下一版目标：二选一并写进设计说明：① 选中行只留 `⋯`，删除进 `⋯` 菜单（改动最小，删除多一步）；② 两颗都留但分态：删除只在**悬停**出现、选中态只留 `⋯`。两种都要保住三条不变式——`busy` 行无删除键、画与点同一份几何、`tests/test_assistant_panel.py` 既有行内按钮命中用例语义不变。验收：新增一条"该出现几颗"的可见性/几何守卫（选中态与悬停态各判一次），并复跑 `tools/assistant_ui_shot.py` 基线。
- 可复用资产：`chrome.rail_row_actions()`（几何单一来源，改"显示几颗"只改这一处 + 委托绘制循环 `:706`）；`chrome.rail_hover_row()`（悬停真值，画与判命中共用，注释里写着"否则会出现画了按钮却点不动"）；`RAIL_ACTION_*` 三个常量；`tests/test_assistant_panel.py` 的行内按钮命中用例族。
- 关联远端：issue #221 https://github.com/MerZlin/dsh-pet-indesktop/issues/221 （早期同类反馈：菜单/列表控件的遮挡与自动收起；该 issue 已关闭，**本条不是它的回归**，同属"行内操作控件的可见性"这一面）。本条自身**没有对应 issue，需要新开一条**，本轮未开。

## 设置首屏「高风险」组头在 860×580 被页脚压住

- 现状：首屏四组是单一真值 `pet/assistant/settings.py:93 GROUP_TITLES = ("位置", "能力", "高风险", "表达")`；第三组带红盾组头（`_card(..., danger=True)`，组头多一枚 `shield`，几何常量 `:596` 起），组头那一句既说代价也说生效时机（`:95`）。`860×580` 是设计下限（`tests/test_assistant_panel.py` 多处把 `(860, 580)` 当最小档）。第四轮终审在 860×580 的截图里量到「高风险」组头被页脚压住——滚到该组头时它贴着/钻到页脚下方，"这一组是危险的"那半句代价说明看不见。上一轮同一位置量过「免确认执行」行底余量 −110 → −95（`.scratch/45-release/fragments/ui-settings.md` §实测数字），说明这一档本来就贴着线，组头再带一行说明就压过去了。
- 为什么不在 4.5：它只在小窗（860×580）出现，而修法有三种（压缩组头说明 / 把「高风险」整组挪到首屏更靠上 / 给页脚留固定安全区），每一种都会动首屏的阅读顺序或 `_card` 的间距体系；第三轮刚为"另起一组会 +52 px、把领读行推到 940×680 折叠线以下 −47 px"放弃过一次拆组——收口期不宜再动这块排版预算。
- 下一版目标：先定**一种**修法并在设计说明里记下"为什么不是另外两种"，验收要机器可查：在 860×580（加 940×680 对照）下滚到「高风险」组头时，判据是"组头底边 ≤ 页脚顶边 − 8 px"（照 `test_the_three_entries_do_not_move_when_the_title_appears` 的写法加一条几何断言）。顺带补一份"四组组头在 860×580 全部可见的最小滚动位置"清单，防止下一次有人加行时又压住。
- 可复用资产：`pet/assistant/settings.py` 的 `GROUP_TITLES` + `_card(..., danger=True)` + 组头间距常量（一处改、全组跟着改）；`fragments/ui-settings.md` 的逐档实测（含 −110/−95 与"另起一组 +52 px"的否决依据）；`tools/assistant_ui_shot.py` 的 860×580 基线图（`ai-settings-860x580.png`，26 张里的一张）；`tests/test_assistant_panel.py` 的 `(860, 580)` 参数化写法。
- 关联远端：issue #220 https://github.com/MerZlin/dsh-pet-indesktop/issues/220 （设置页可用性那条：改坏配置的用户无从自助恢复；该 issue 已关闭，**本条不是它的回归**，同属"设置页在最小窗口下还能不能用"这一面）。本条自身**没有对应 issue，需要新开一条**，本轮未开。

## PR #439 macOS 副窗物理原点补 DPR 换算（`issue #354` 的现成另一修法，与本树机制互斥）

- 现状：`#354` 这一格在树上**已经有一套修法**，与本 PR 方向相反——`pet/screen_host/geometry.py:156 _window_physical_origin()` 在拿不到原生几何时返回 `None`，`:187 _frame_basis()` 据此给出 `basis="logical"` + `k = 1`，`:162-164` / `:195` / `:252` / `:353` 四处注释逐条点名 #354（「macOS 退回逻辑原点却仍乘 DPR，双 2x 屏上原点被放大一倍」），守卫是 `tests/test_screen_host_mixed_cross_screen.py:210`（断言点写着「超过就是瞬移——#354 的实机表现」）。PR #439 走的是相反方向：**拿不到原生几何时按「逻辑原点 × DPR」换算**（`+101/−3` / 2 文件 / `MERGEABLE` / 2026-11-09，见 `evidence/45/c2-triage/raw/pulls-open.md` 第 33 行）。两套机制对同一条输入给相反结论，只能二选一。
- 为什么不在 4.5：本机没有 macOS，判定不了哪一套对（C2 §5 判「可合并（mac 真机为前提）」）；按本仓口径「没有实机不许宣称可用」，收口期不盲合一条会覆盖现有守卫的换算改动。
- 下一版目标：作为 `#354` 的**一次裁决**处理，两步固定顺序：① 在真 Mac（双 2x 屏、副屏左半拖放）按 `#354` 的原始复现步骤跑本版；② 通过 ⇒ 关远端 `#354` 并把本 PR 记为「已由另一修法覆盖」；不通过 ⇒ 把 PR 的用例移植进 `tests/test_screen_host_mixed_cross_screen.py` 并改 `screen_host/geometry.py`，同时删掉相反方向的那四处注释（否则下一个人会照着注释改回去）。
- 可复用资产：PR 的 2 文件小改与 `+101/−3` 用例（`pulls-open.md` 第 33 行可复核规模）；`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` 的单一换算基准 `global = origin + local * k`；`tests/test_screen_host_mixed_cross_screen.py:210` 那条「超过就是瞬移」断言（改法必须先让它继续有意义）；`evidence/45/r5-prs.md` §3.4「#439」。
- 关联远端：PR #439 https://github.com/MerZlin/dsh-pet-indesktop/pull/439 ；来源 C2 §5（`pulls-open.md` 第 33 行），状态「可合并但以 mac 真机为前提」，阻塞为 `#354` 的机制裁决；本轮零远端动作。

## PR #445 网易云歌词进度同步与时间相关 CI（第二个位置源）

- 现状：能力不在树上——本树的网易云方向只有「取词 + 时间轴推算」两块：取词侧 `pet/music/lyric.py` 的 `fetch_lyrics` / `_as_lyrics`（质量闸，QQ/lrclib/网易云都过它，见 `AGENTS.md`「歌词质量闸」），时间轴侧 `pet/music/lyric_controller.py:106 FROZEN_POSITION_SECONDS`、`:121 REPORTED_ADVANCE_FLOOR_SECONDS`、`:325 _estimated_position()`（冻结后本地时钟推算，4.5 的 #417 批与「抖动冻结」批落地，先红 15 → 绿 16 的记录在 `docs/PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md`）。PR #445 另造一条「网易云原生时钟」（`+1327/−56` / 16 文件 / `MERGEABLE` / 2026-11-12，`pulls-open.md` 第 35 行），即同一首歌词会有**两个位置真源**。
- 为什么不在 4.5：C2 §5 判「需重做」，与 B1/#417 **直接抢面**——同一 issue 面刚用「上报位置净移动 + 按 `playback_rate` 缩放推算」收口，再并一条原生时钟会让「这一刻唱到哪一句」有两个真源（本仓对第二真值敏感，见 `AGENTS.md` 对 `music_floatbar.json` 一类第二份状态的态度）；PR 还自带「时间相关 CI 修复」，会动门禁测试本身。
- 下一版目标：先定**位置源口径**（谁是真值、另一个怎么降级），再二选一：① 作为 `_estimated_position()` 的可选证据源，只在「系统媒体控制没有在播会话」时接管——即落进台账 `PR #397` 已有雏形的「补充源」抽象（`is_supplementary_source()`）；② 明确不接，只在 `pet/music/` 的诊断面写明网易云时间轴为什么不可信。两种都要补「两个源同时存在时歌词不跳句」的契约用例。
- 可复用资产：`pet/music/lyric_controller.py` 的冻结判据 + 本地推算三处（`:106` / `:121` / `:325`）；`tests/test_lyric_jitter_freeze.py`（15 条，含假 SMTC 会话端到端）；`pet/music/diagnostics.py` 的去隐私渲染（报者与维护者共用同一份格式）；`docs/PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md` 里已备但未启用的相位漂移修法。
- 关联远端：PR #445 https://github.com/MerZlin/dsh-pet-indesktop/pull/445 ；来源 C2 §5（`pulls-open.md` 第 35 行），状态「需重做」，阻塞为位置源口径；本轮零远端动作。

## PR #449 macOS 版播放器音乐联动（切歌暂停 / 自动唱歌 / 打开播放器）

- 现状：能力不在树上。本树音乐的平台唯一判据是 `pet/music/settings.py:150 music_supported()`（非 Windows 不出音乐子菜单，守卫 `tests/test_issue_376_music_platform_gate.py`），macOS 取词链**本身仍未实现**（台账 `issue #376` 的现状原文：传输控制 / 播放器定位 / 浏览器媒体会话三块都建在 Windows 的系统媒体控制与注册表/进程枚举之上，`pet/music/players.py::_search_filesystem` 非 Windows 直接返回 `None`）。PR #449（`+2772/−41` / 25 文件 / `MERGEABLE` / 2026-11-13，`pulls-open.md` 第 37 行）引入的正是这条缺失链加播放器控制。
- 为什么不在 4.5：与 `issue #376` 同一诉求但体量是 25 文件；B1 改过 `now_playing.py` / `settings.py` / `detect.py`，与 4.5 的「音乐识别只有一个判定」收口正面重叠；且本机无 mac，一条也验不了（C2 §5 判「需重做」）。
- 下一版目标：与 `issue #376` **同一批**（本条是它最大的现成载体）。先按 `#376` 的「最小可用」砍到「一条取词源 + 歌词 + 唱歌门」，再评剩下三块（切歌暂停 / 自动唱歌 / 打开播放器）；合并前提是 `music_supported()` 与 `tests/test_issue_376_music_platform_gate.py` 六例仍绿，且 `decide(Facts) -> Decision` 的判定表一格不改（音乐判定只有一个）。
- 可复用资产：`music_supported()` 单点平台判据（新平台只需让它返回 True）；`pet/music/lyric_controller.py` 的冻结/估算/手动对齐三态（与平台无关）；`pet/music/diagnostics.py` + `scripts/music_probe.py` 的诊断面；`pulls-open.md` 第 37 行的规模事实。
- 关联远端：PR #449 https://github.com/MerZlin/dsh-pet-indesktop/pull/449 ；来源 C2 §5（`pulls-open.md` 第 37 行），状态「需重做」，阻塞为 `#376` 的最小可用口径与 mac 真机；本轮零远端动作。

## PR #448 AstrBot 第五个 Agent 通道（`issue #391` 的唯一载体）

- 现状：能力不在树上——本批实测 `grep -rni "astrbot" pet/ integrations/` **零命中**。现有通用只读通道是 `pet/agent_link/__init__.py:3211 class CustomAgentMonitor`（只读用户指定的 JSONL、不建目录、不写外部位置；台账 `issue #242`/`#390` 两条按 `:3130` 记，**行号已漂，按符号检索**）。PR #448 是 `+1686/−20` / 21 文件 / `MERGEABLE` / 2026-11-13（`pulls-open.md` 第 36 行），C2 §5 判「需重做」，理由是**与 B2 抢 `pet/agent_link/__init__.py`**。
- 为什么不在 4.5：一等公民 Agent 通道 = 一个解析器 + 一组事件映射 + 一份协议文档章节 + 回归，4.5 明令不扩通道（与 `#242`/`#390` 同一条口径）；且 B2 刚改过 `__init__.py`（tailer 排除 `dsh-petcmd-*.jsonl` 三处、D4.5-B2 的 v2 通道），同一文件两个方向的生命周期改动不并批。
- 下一版目标：与 `issue #391` 同批裁决。前置是主线在 `#242`/`#390` 那条线上定「哪些家值得内置」；若要内置 AstrBot，合并前提写死三条：① 过 `FEATURES` ↔ `pet/agent_link/module.toml` ↔ 代码装配点的三向对账（`tests/test_feature_gate_guards.py`）；② 写清与 `CustomAgentMonitor` 的分工（谁解析、谁只读、冲突时谁赢）；③ `__init__.py` 的生命周期入口（`_poll` / `begin_stop` / `_destroyed_guard` / `_on_agent_state` / `_show_link_bubble`）逐处重新论证。
- 可复用资产：`CustomAgentMonitor` 的「只读 + 不建目录 + 不写外部位置」口径与 `pet/config.py::_clean_custom_agents`（上限 `_CUSTOM_AGENT_MAX = 8`）；`docs/AGENT_LINK_PROTOCOL.md` §4（可给用户照抄的格式说明）；`examples/marvis-custom-agent/` 的第三方接入样板（13 条静态守卫）。
- 关联远端：PR #448 https://github.com/MerZlin/dsh-pet-indesktop/pull/448 与 issue #391 https://github.com/MerZlin/dsh-pet-indesktop/issues/391 （后者是本条的诉求入口）；来源 C2 §5（`pulls-open.md` 第 36 行）与 §6.2(b)，状态「需重做」，阻塞为通道主副裁决；本轮零远端动作。

## issue #315 切默认音频设备后音效仍走旧设备（与 45C-ISSUE315 批报告冲突，待裁决）

- 现状：**两源冲突，本条目按"冲突本身"登记，不改判任何一边。** 一边是 C2 / `triage.tsv:17` 的「4.5 修不了/不做」，判据是「winmm 句柄池不跟随默认设备变化，全仓没有 `IMMNotificationClient` 也没有设备轮询」；另一边是树上**已有替代实现**：`pet/sound_winmm.py:542 _follow_default_device()`，被 `:605`（`warm()`）与 `:669` 调用，限频常量在 `:138 _DEVICE_CHECK_INTERVAL_S = 2.0`（本批只读实测：三处命中，与 `docs/PR-REPORT-45C-ISSUE315-2026-10-26.md` 的 11 条用例一致）；`pet/voice/chime_service.py:1469` 的 docstring 还专门写了「为什么是『起播前对账』而不是 `IMMNotificationClient` 订阅」。两句话都对：**没有订阅，但有起播前对账 + 限频轮询**。缺的只是真机切设备复测。
- 为什么不在 4.5：C2 那一批零测试零真机（其报告 §0 边界自述），判据停在"没有订阅"这一层，于是把已有替代实现读成了"没做"；而 4.5 收口期也不允许把"未复测"写成"已修"——两边都不能作为结论。
- 下一版目标：① 真机复测一次：播放中切默认输出设备 ⇒ 下一次起播音效走新设备；`_DEVICE_CHECK_INTERVAL_S` 内的连续两次起播行为与设计一致。② 通过 ⇒ 改判「已修待关」，答复 `#315`，并按本文件「什么时候删」第 1 条（带回归测试名）删节入归档；不通过 ⇒ 才考虑订阅实现，同时改掉 `chime_service.py:1469` 那段取舍说明。③ 无论哪边，先把这一处冲突写进 `docs/`（不能只留在这份台账里）。
- 可复用资产：`docs/PR-REPORT-45C-ISSUE315-2026-10-26.md` 的 11 条用例与实测表；`pet/sound_winmm.py:87` / `:542` / `:556-563` / `:588` / `:605` / `:669` 的现成落点；`pet/voice/chime_service.py:1469` 的取舍理由原文。
- 关联远端：issue #315 https://github.com/MerZlin/dsh-pet-indesktop/issues/315 ；来源 C2 附录 A1 与 `triage.tsv:17`，状态「两源冲突、待主线裁决」，阻塞为真机切设备复测；本轮零远端动作。

## issue #338 歌词时间轴新鲜度：冻结已能推算，剩「相位漂移让冻结永不成立」盲区

- 现状：**C2 那句「时间轴被判冻结后不推算」在树上已不成立**（本批只读实测）。冻结判据是 `pet/music/lyric_controller.py:106 FROZEN_POSITION_SECONDS = 3.0` + `:121 REPORTED_ADVANCE_FLOOR_SECONDS = 0.05`，判出冻结后由 `:325 _estimated_position()` 的本地时钟接着走，`:270-283` 的 docstring 明写「改由本地时钟从冻结位置接着推算，并撤销『有真值』的结论——手动对齐因此重新可用」，`#417` 批又把三处推算按 `playback_rate` 缩放。真正剩下的盲区被 `docs/INDEX.md` 的 `PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md` 条目钉住：**重盖时间戳的「年龄」抖动 ≥50 ms（1 Hz 轮询相位漂移即够）时，外推把死值变成锯齿 ⇒ 冻结永不成立**，该批按「无远端证据不扩面」不修，修法与用例已备。
- 为什么不在 4.5：就是那句「无远端证据不扩面」——判据要不要继续收紧，取决于真实播放器上是否真出现"时间戳一直新鲜、位置是死的"；本机 SMTC 会话数 0（即 `get_now_playing()` 为 None），拿不到样本。
- 下一版目标：① 先取一份真机样本（`scripts/music_probe.py` 与 `pet/music/diagnostics.py` 的输出），确认锯齿是否可达；② 可达就按已备修法落（判据从"单一 1 Hz 观测窗口"改成"跨窗口净移动"或加相位无关拟合），并补一条「轮询相位漂移 ±60 ms 下冻结仍判得出」的用例；③ 不可达就在 `lyric_controller.py` 的判据注释里写明"已评估、不修"的原因（避免下一版重走一遍）。
- 可复用资产：`tests/test_lyric_jitter_freeze.py`（15 条，含假 SMTC 会话端到端）与 `docs/PR-REPORT-LYRIC-PLAYBACK-RATE-2026-11-01.md`（先红 15 → 绿 16 的探针形状可直接照抄）；`pet/music/diagnostics.py` 的有界采集；`pet/music/lyric_controller.py:325 _estimated_position()`。
- 关联远端：issue #338 https://github.com/MerZlin/dsh-pet-indesktop/issues/338 ；来源 C2 §3.C 与 `triage.tsv:23`，状态「判据在树上已变，需按新形态重判」，阻塞为真机样本；本轮零远端动作。

## issue #434 macOS POSIX 电源探针恒 AC：T1 档已不再按电源升速（口径待答复）

- 现状：C2 / `triage.tsv:93` 的判据是「POSIX 电源探针恒返回 AC ⇒ 电池下 T1 降载（42ms）永不生效」；**树上该前提已经改掉**（本批只读实测）：`pet/tick_driver.py:40` 明写「**T1 不再按电源升速（C3C）**：空转动画档在 AC 与电池下都按 42ms + CoarseTimer 跑」，`:375 _full_speed()` 的 docstring 再说一遍「C3C 起 T1 不再看电源……AC 与电池一致。T0 恒满速；`TickGovernor.on_ac_power` 仍存在，但不再参与这里」。所以「电池下也满速」今天**是设计**，不再是探针缺陷；`on_ac_power` 成了保留 API。
- 为什么不在 4.5：这不是可修缺陷而是**档位策略口径**——T1 的 42 ms 是动画帧由 clip 自身定时器经 `frameChanged` 直驱之后留下的仿真拍（`:42-45` 注释给了实测 30 秒 1874 拍 vs 723 帧），按电源分化已无收益；要不要为"电池下更省电"新开一档属产品决策。
- 下一版目标：二选一，并把结论写进 `docs/` 的 tick 文档 + 答复口径（外发需用户批准）：① 维持 C3C，写明「T0 恒满速，是唯一与电源无关的判定」；② 若要电池省电，新开一档（例如电池下把 T0 的仿真拍降频），届时 `TickGovernor.on_ac_power` 才重新参与档位决策，并补一条「AC / 电池两态档位对照」用例。
- 可复用资产：`pet/tick_driver.py` 的 `TickGovernor` + `TickMetrics` 归因仪表（`PET_TICK_METRICS=0` 可关）；C3C 的实测数字就在 `:42-45` 注释里；`pet/overlay_idle_fps.py` 的降载思路（若要新档，形状已有先例）。
- 关联远端：issue #434 https://github.com/MerZlin/dsh-pet-indesktop/issues/434 ；来源 C2 §3.A 与 `triage.tsv:93`，状态「前提已被 C3C 改掉，待答复口径裁决」，阻塞为产品口径；本轮零远端动作。

## issue #450 / #446 非中文音色被判「已下架」与第三方音色接入

- 现状：两条同根问题合并登记（C2 §6.2 的缺口清单漏记了 `#446`，本条目一并接走）。① 内置音色表只有 zh/en：`pet/voice/chime.py:46 DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"`，`:102` 的注释自述「有 10 款中文音色已被下架（晓涵/晓辰/晓梦/晓墨/晓秋/晓睿/晓双/晓萱/晓颜/晓悠）」，`:107` 起是中文条目、`:121-124` 才是 `en-US-*` 四条 ⇒ 日语等非中文音色不在表内；C2 / `triage.tsv:102` 判「问题 2（doubao 凭证字段）已在树上；问题 1 仍在——在线表未取到时非中文音色被判『已下架』并静默换晓晓」。② `#446` 要的是接第三方音色（breezeblue Voice ID），C2 / `triage.tsv:100` 判「与 #450 同根」。
- 为什么不在 4.5：「判下架」的判据依赖在线音色表，而表取不到时的降级口径（静默换默认 vs 如实报"未取到"）是产品口径；第三方音色则是新配置面（Voice ID → provider 映射 + 凭据落点），两者都不是收口期能替用户定的。
- 下一版目标：① 把「未取到在线表」与「音色确实下架」拆成两种状态——前者不许改用户已选的音色，后者要在 UI 写清并可一键换；给音色解析一条 `unknown ≠ gone` 的判据 + 用例（在线表缺失 / 400 / 网络超时三种）。② 第三方音色按 `pet/tts` 注册表加一个 provider（Voice ID 走 `tts_secrets`，不进 `config.json`），补「缺凭据」「凭据无效」两条失败文案。
- 可复用资产：`pet/tts` 的 `TtsProvider.fields` 注册表（`pet/voice/chime_settings.py:12` 按它生成设置行，新后端零框架改动）；`pet/tts_secrets` 的密钥落点（`chime_settings.py:20` 说明「不落 config.json」）；`pet/voice/chime.py:102` 的下架清单注释本身就是现成真值表来源。
- 关联远端：issue #450 https://github.com/MerZlin/dsh-pet-indesktop/issues/450 与 issue #446 https://github.com/MerZlin/dsh-pet-indesktop/issues/446 ；来源 C2 §3.B / §4.1 与 `triage.tsv:102`、`:100`，状态「同在树上、需产品拍板」，阻塞为降级口径与配置面设计；本轮零远端动作。

## issue #377 回收内存的失败原因分类与「清理范围」口径（C2 判据已在树上过期）

- 现状：**C2 的判据在树上已过期**（本批只读实测）。`pet/memory_trim.py` 的模块 docstring 第 6 条原文：「失败的进程**安静计数**……但**不再笼统说成"无权限"**：打开被拒 / 进程已退出 / 查询工作集失败 / 清理调用失败各计一份，每条都带着那一步的 Windows 错误码（issue #377）」；实现是 `:191 classify_failure(stage, error_code)` + 逐阶段错误码，另有 `:128`「第五项只是兜底——绝不冒充无权限」的判据。另一半「清理范围设置」是**明确不做**：`pet/settings_memory.py:20` 写「因此这里**不提供**任何『高级清理范围』的勾选项：没实现的能力不给勾选框」，页面只保留内存下限阈值（`_threshold_mb`）。
- 为什么不在 4.5：失败原因分类已经落地（本批只核对了代码与 docstring，**没有复跑用例**）；剩下的是产品口径——"清理范围"当初被判成"没实现的能力不给勾选框"，要不要翻这个口径不是收口期能定的。
- 下一版目标：① 复跑 `pet/memory_trim.py` / `pet/settings_memory.py` 的相关用例（按符号 `classify_failure`、`_threshold_mb` 检索），给出 `#377` 的答复口径（外发需用户批准）；② 若决定给"清理范围"，先定真值表（按进程名 / 按内存下限 / 是否前台）与「关掉某项时行为与今天逐位一致」，再在 `pet/settings_memory.py` 里加行——**不要**往 `pet/modern_settings_dialog.py` 加（该文件 2026-11-29 现行 `wc -l` 实测 **2621**、预算常量 **2671**、**余量 50**：`tests/test_architecture.py::MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET`，2026-11-29 按「实测 + 50 行余量」下调；此前记的 2694 / 2694 是那之前的值）。
- 可复用资产：`pet/memory_trim.py::classify_failure` 与 `TrimReport.text` / `detail_text`（报告是气泡文案的唯一来源）；`pet/settings_memory.py::build_memory_rows` / `_threshold_mb` 的行装配与清洗；`pet/memory_trim.py:229 _is_critical_name` 的关键进程名单（新增范围选项时不许绕过）。
- 关联远端：issue #377 https://github.com/MerZlin/dsh-pet-indesktop/issues/377 ；来源 C2 §3.B 与 `triage.tsv:47`，状态「判据在树上已过期，需重判并答复」，阻塞为产品口径；本轮零远端动作。

## issue #391 AstrBot 接入诉求（载体 PR #448）

- 现状：能力不在树上（本批实测 `grep -rni "astrbot" pet/ integrations/` 零命中）；通用只读通道今天就有——`pet/agent_link/__init__.py:3211 class CustomAgentMonitor`（只读 JSONL、不建目录、不写外部位置），配置读 `agent_link.custom_agents`、清洗在 `pet/config.py::_clean_custom_agents`（上限 `_CUSTOM_AGENT_MAX = 8`），协议 `docs/AGENT_LINK_PROTOCOL.md` §4。唯一载体是 PR #448（`+1686/−20` / 21 文件 / `MERGEABLE` / 2026-11-13），C2 §5 判「需重做」（与 B2 抢 `pet/agent_link/__init__.py`）。
- 为什么不在 4.5：一等公民 Agent 通道 4.5 不扩（与 `#242` / `#390` 同一条裁决线）；且报者诉求是"能不能接"——今天用 `agent_link.custom_agents` 手填一份 JSONL 已经能自接，不需要为本条开一个发布阻塞项。
- 下一版目标：与 `PR #448` 同批。先按 `#242`/`#390` 那条「哪些家值得内置」定下来（内置解析器 vs `custom_agents` 通用通道已经够用的分界）；若 AstrBot 进内置，合并前提是过 `FEATURES` ↔ `pet/agent_link/module.toml` ↔ 代码装配点三向对账（`tests/test_feature_gate_guards.py`），并写清与 `CustomAgentMonitor` 的分工。
- 可复用资产：`CustomAgentMonitor` 的只读口径 + `_clean_custom_agents` 清洗；`docs/AGENT_LINK_PROTOCOL.md` §4（可直接给用户照抄）；`examples/marvis-custom-agent/`（PR #236 落地的第三方接入样板，13 条静态守卫）。
- 关联远端：issue #391 https://github.com/MerZlin/dsh-pet-indesktop/issues/391 （载体 PR #448 https://github.com/MerZlin/dsh-pet-indesktop/pull/448 ）；来源 C2 §4.1 与 §6.2(b)（`triage.tsv:60`），状态「需重做、待通道主副裁决」，阻塞为内置范围决策；本轮零远端动作。

## issue #275 macOS legacy 拓扑：拖不动 / 点击无气泡 / 右键菜单不弹

- 现状：C2 / `triage.tsv:9` 的判据原文：「`Tool` 标志与 `DRAG_THRESHOLD×scale` 都在，改标志会影响捕获软件枚举；需 macOS 真机定方向」。本批只读实测两处锚点：`pet/overlay_window.py:110` 的 `Qt.WindowType.Tool`（窗旗标构造处，同处注释写着重启/直播两条路径都要考虑它），`pet/overlay_shell.py:821` 的 `threshold = catalog.DRAG_THRESHOLD * getattr(grab, "scale", 1.0)`（阈值常量在 `pet/catalog.py:50 DRAG_THRESHOLD = 5`）——即拖动判据是"逻辑单位 × 本宠 scale"，mac 上 `scale ≠ 1` 时阈值随 DPR 漂。
- 为什么不在 4.5：`Tool` 标志同时承担「不抢焦点」与「可被直播软件枚举」两个职责（`issue #231` 的 OBS 黑屏就是同一枚标志的代价），改它必须在真 Mac 上同时验输入、气泡、菜单、捕获四件事；本机没有 macOS（C2 §3.A 同口径）。
- 下一版目标：作为 macOS legacy 拓扑专项第一件：① 真机复现三症状（拖不动 / 点击无气泡 / 右键菜单不弹）并记录窗口标志与 `scale` 实际值；② 判定是否把 `Tool` 换成普通顶层窗（换了就要重跑 `#231` 那套捕获枚举口径）；③ 逐处确认 `DRAG_THRESHOLD×scale` 在 `scale=2` 下是否该与 `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` 的单一换算基准同源，按符号 `DRAG_THRESHOLD` 检索全部乘法点后再改（本批未逐处确认 legacy 侧的全部调用点）。
- 可复用资产：`pet/catalog.py:50` 的阈值常量与 `pet/overlay_shell.py:821` 的乘法点；`pet/platform_mac.py` 的 mac 专用窗标志实现（`_mac_no_window_shadow_flag` 是同一处的写法先例）；`docs/PR-REPORT-MACOS-IME-FOCUS-2026-10-21.md` 的 mac 分支纪律（darwin 下不调 `raise_()`）。
- 关联远端：issue #275 https://github.com/MerZlin/dsh-pet-indesktop/issues/275 ；来源 C2 §3.A 与 `triage.tsv:9`，状态「需 mac 真机定方向」，阻塞为真机；本轮零远端动作。

## issue #286 / #429 Win11+150% 与 26H2 双显卡「进程正常但画面不可见」

- 现状：C2 / `triage.tsv:10` 与 `:88` 的判据：`#286`「『零活跃宠物不再静默』已修，**可见性根因未定位**，需 26H2 / 150% / 双显卡机器复测」；`#429`（26H2 build 26300 + 150% + Intel/RTX 双显卡：进程正常、素材加载完成、画面完全不可见）判为**同族**。本批只读确认现成取证工具仍在：`tests/win_visibility_diag.py`（不在 pytest 收集里，台账 `issue #392` 条目登记过它的三种判定：可见+带内 / 真被隐藏 / PID 过滤）。
- 为什么不在 4.5：需要**那台机器**——26H2 + 150% + 双显卡是本机不具备的组合；「进程正常但一个像素都不上屏」在静态代码里没有唯一成因，两台设备报告同形但不是同一环境（C2 附录 C.6 已把这两条列为未覆盖）。
- 下一版目标：① 请报者跑 `python tests/win_visibility_diag.py`，把三种判定的原始输出 + 启动日志 + `PET_TICK_METRICS` 归因一起贴回，先把「窗口不在 z 序带内 / 被隐藏 / 在带内但合成器不画」分清；② 若判到"在带内但不画"，下一步才是 DWM / 逐像素透明分层窗那条路（与 `#231` 同族）；③ 修完要一条**可在这台机器上重跑**的判据，不许只在报者机器上"看好了"。
- 可复用资产：`tests/win_visibility_diag.py`（真平台手工验证过的三判定）；`pet/overlay_window.py` 的 `reassert_topmost` 四个事件点（`#392` 批落地）；`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` 的 `_frame_basis`（150% 下物理/逻辑换算的唯一基准）。
- 关联远端：issue #286 https://github.com/MerZlin/dsh-pet-indesktop/issues/286 与 issue #429 https://github.com/MerZlin/dsh-pet-indesktop/issues/429 ；来源 C2 §3.A 与 `triage.tsv:10`、`:88`，状态「根因未定位、待该环境取证」，阻塞为真机与日志；本轮零远端动作。

## issue #389 Hyprland/XWayland 默认拓扑吞点击、mask 与工作区语义不成立

- 现状：C2 / `triage.tsv:58` 判：「Hyprland/XWayland 上默认拓扑吞点击、mask 与工作区语义不成立，需 Linux 真机 + 平台层改造」。本批只读实测：`grep -rni "hyprland" pet/ --include=*.py` **零命中** ⇒ 没有任何针对该合成器的适配；输入区域判定仍是 `pet/overlay_window.py:56` 的 `QtPerPixelInputController` 轮询光标那一套（与 `issue #412` / `PR #383` 同一条链）。**2026-12-13 勘误（同 P3）**：`grep -rni "hyprland" pet/` 零命中这半不变；后半已失真——`platform_passthrough._apply_through`（`:151`）先走 `_apply_region`（`:287`）到 `platform_x11_input.apply_input_region`（`:318`），失败才退回整窗开关，X11 的命中测试在 X 服务器侧做；`overlay_window.py` 的 import 现在 `:60`。
- 为什么不在 4.5：Linux 平台面整体排队等 `PR #383`（XFixes 服务端按像素轮廓判输入区域）先落地——先改 Wayland 特有的 mask / 工作区语义，会与"换掉输入区域来源"这件事正面重复，且本机没有 Linux（C2 §3.A）。
- 下一版目标：排在 `#412` / `PR #383` 之后：① `PR #383` 落地后用同一套两窗口探针在 Hyprland 上复跑，先看"吞点击"是否已随输入区域来源一起消失；② 若仍剩 mask / 工作区语义（合成器对 layer-shell 与普通顶层窗的差异），单独立项，落点应是新的平台判定函数（`pet/platform_*.py`）而不是在骨架 `pet/overlay_shell.py`（本批 `wc -l` 实测 6775，账面预算 6782）里加分支。
- 可复用资产：`PR #383` 的 `pet/platform_x11_input.py`（597 行，本树不存在，作为起点）；**2026-12-13 勘误（同 P3）**：该文件现在树上（411 行），`tests/test_platform_x11_input.py` 也在（203 行 / 10 个 test 函数）；「597 行 / 本树不存在」是 PR 期口径，引用时以当前文件为准。`pet/platform_passthrough.py::passthrough_decision` 的纯函数判据；`tests/test_platform_x11_input.py` 11 例（PR 侧资产，声明不建真实 X 连接）。同句的「11 例 / PR 侧资产」也已过期（2026-12-13 同批勘误）：当前该文件 10 个 test 函数、12 个用例（`test_non_linux_is_dead_code` 按 win32/darwin/freebsd 参数化 3 次），文件在树上，不再是 PR 侧资产。
- 关联远端：issue #389 https://github.com/MerZlin/dsh-pet-indesktop/issues/389 ；来源 C2 §3.A 与 `triage.tsv:58`，状态「需 Linux 真机 + 平台层改造，排在 #383 之后」，阻塞为 `PR #383` 与真机；本轮零远端动作。

## issue #399 macOS 全屏应用盖住桌宠（Spaces 语义）

- 现状：C2 / `triage.tsv:65` 判：「macOS 全屏应用会盖住桌宠（Spaces 语义，legacy 同口径）；『强制切到宠物窗口』那半已有 darwin 短路（见 `#380`）」。本批只读确认该短路：`pet/island/dynamic_island.py:966-975`，darwin 分支直接 `return True`、不调 `self.raise_()`，注释原文「macOS 上 `QWidget.raise_()` 会激活 accessory 应用，把用户正在输入的主窗口切走……这个分支必须在真实 macOS 上保持无副作用」。即今天**故意不抢**，「全屏 app 压在上面」是这条纪律的代价。
- 为什么不在 4.5：这是平台语义取舍——要盖过全屏 app 得用 `NSWindowCollectionBehaviorFullScreenAuxiliary` / `canJoinAllSpaces` 一类原生行为，等于允许桌宠脱离用户当前 Space 的纪律；本机没有 macOS，验不了。
- 下一版目标：先定真值表（哪些"全屏"要让）：① 全屏的是用户正在用的 app ⇒ 不盖；② 用户刚与桌宠交互过且它在当前 Space ⇒ 允许盖。落点是 `pet/platform_mac.py` 的原生标志函数（与 `_mac_no_window_shadow_flag` 同处），**不改** `dynamic_island.py` 那条 darwin 短路；验收必须真机，并带一条"不把用户正在输入的窗口切走"的对照。
- 可复用资产：`pet/platform_mac.py`（原生标志集中处）；`pet/island/dynamic_island.py:969-973` 的 darwin 短路注释（"为什么不能 raise_"的现成理由）；`tests/test_platform_passthrough.py` 的 macOS / 非 macOS 双腿写法。
- 关联远端：issue #399 https://github.com/MerZlin/dsh-pet-indesktop/issues/399 ；来源 C2 §3.A 与 `triage.tsv:65`，状态「平台语义取舍、需 mac 真机」，阻塞为真机与产品口径；本轮零远端动作。

## issue #433 legacy + 150% 气泡锚点错位

- 现状：C2 / `triage.tsv:92` 判：「legacy + 150% 下气泡锚点错位，需真机复现；现行放置是一套完整子系统（身体框/避让/呼吸态）」。本批只读实测唯一算式与全部调用点：`pet/window_placement.py:537 def bubble_anchor_rect(host)`，legacy 侧六个调用点在 `pet/window.py` 的 `:1039` / `:1304` / `:3853` / `:3863` / `:4012` / `:4538` —— 即气泡位置全部由这一个函数给。
- 为什么不在 4.5：需要真机（legacy 拓扑 + 150% DPI）复现，而锚点子系统同时含身体框、避让、呼吸态三块，静态看不出唯一成因；本机只有 100% DPI 单屏（`docs/PR-REPORT-45-DPR-SIZE-MODE-2026-11-10.md` 也记着这一处未测）。
- 下一版目标：① 真机按报者的两个形态（屏幕中部也上下跳 / 靠边两种气泡都偏）各截一张图，同时打印 `bubble_anchor_rect` 的入参与返回值；② 若确认是逻辑/物理单位未同源，按 `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` 的单一换算基准（`global = origin + local * k`）在 `window_placement.bubble_anchor_rect` **一处**改，不许在六个调用点各补一次；③ 补一条 150% 下"气泡与身体框间距"的几何断言。
- 可复用资产：`pet/window_placement.py:537 bubble_anchor_rect`（唯一算式）+ 上面六个调用点清单；`docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md`；`tests/` 里 window_placement 的既有几何用例（按符号 `bubble_anchor_rect` 检索）。
- 关联远端：issue #433 https://github.com/MerZlin/dsh-pet-indesktop/issues/433 ；来源 C2 §3.C 与 `triage.tsv:92`，状态「需 150% 真机复现」，阻塞为真机；本轮零远端动作。

## issue #437 合成窗右键菜单点外部不关闭

- 现状：C2 / `triage.tsv:94` 判：「合成窗右键菜单只调 `menu.exec()`，没有任何外部点击收口代码；需真机交互复现再定（可能是 no-activate 窗的 grab 语义）」。本批只读实测：`grep -n "menu.exec(" pet/context_menus/*.py` 只有注释命中（`shared.py:350` / `:396` / `:405`），真正的收口约定是 `pet/context_menus/shared.py:405` 那个「`menu.exec()` 返回后必须调用一次」的释放函数；`pet/window.py:4470` 的注释还记着「`QMenu.exec()` 的嵌套事件循环内直接退出可能残留原生菜单循环」这条旧教训。
- 为什么不在 4.5：需要真机交互复现（点菜单外是否关闭），且成因可能落在 no-activate 窗拿不到 grab 的平台行为上；本机没有"合成窗 + 不激活"的复现条件（C2 §3.A 同口径）。
- 下一版目标：① 真机复现三形态（点菜单外 / 切到别的应用 / 点桌宠自己）；② 若确实是 no-activate 窗拿不到 grab，落点是一个**显式收口**（`QApplication.focusChanged` 或 native event filter），并复用 `shared.py:405` 那条唯一释放路径，不许新造第二条；③ 用例：无头下用 `QTest` 造"外部点击"，断言菜单树被释放且 `closeOnTrigger` 语义不变。
- 可复用资产：`pet/context_menus/shared.py:405` 的"释放整棵右键菜单树"（唯一收口）+ `take_deferred_menu_callbacks` 的延迟回调机制；`pet/window.py:4470` 的嵌套事件循环注释；`pet/context_menus/fun_entry.py:219` 的"等 `QMenu.exec()` 返回后再执行"写法（同类先例）。
- 关联远端：issue #437 https://github.com/MerZlin/dsh-pet-indesktop/issues/437 ；来源 C2 §3.A 与 `triage.tsv:94`，状态「需真机交互复现」，阻塞为真机；本轮零远端动作。

## issue #404 / #405 开音乐监听后 CPU 100%（两条同题同文）

- 现状：C2 / `triage.tsv:70`、`:71` 判：「多台设备报告、**本机无法复现**；4.5 B1 又在同一 tick 加了逐进程 WASAPI 枚举 ⇒ 先复测再定性」，`#405` 是同作者同日同文第二份，一并处理。B1 的实测数字在 `AGENTS.md`「逐进程音频会话只做窗口标题源的佐证」里：整机 **0.0103%**，并明确"不构成必修回归"；实现是 `pet/music/audio_sessions.py` 与 `pet/music/detect.py::_peak_loop`（一拍采两样，主线程只读缓存，`audio_sessions` 的 COM manager 按线程缓存）。
- 为什么不在 4.5：① 报者的 100% 场景**没有被任何一次复测覆盖**（C2 附录 C.6 明写）；② 4.5 期内刚在同一个 tick 上加会话枚举，必须先测清"是不是被 B1 放大"，才能谈修不修——否则修的是没被证明存在的东西。
- 下一版目标：① 取一份真实 CPU 100% 现场（`PET_TICK_METRICS` 归因日志 + `scripts/music_probe.py` / `pet/music/diagnostics.py` 输出 + 进程与音频端点清单），先判瓶颈在 `_peak_loop`、WASAPI 枚举还是播放器侧；② 若确认在采集链，把会话枚举降频或改成按需（只在窗口标题源命中时才枚举），并在诊断面加一栏"本拍枚举耗时"；③ 结论先落答复口径，再关这两条。
- 可复用资产：`pet/music/audio_sessions.py`（缓存 + 按 pid 合并 + 用 `GetSessionEnumerator` 而非 `GetAllSessions()` 的取舍，后者每拍重新 Activate ≈23 ms）；`pet/music/detect.py::_peak_loop` 的"只有一条采样链"纪律；`pet/music/diagnostics.py` 的有界采集与去隐私渲染；B1 的 0.0103% 实测数字。
- 关联远端：issue #404 https://github.com/MerZlin/dsh-pet-indesktop/issues/404 与 issue #405 https://github.com/MerZlin/dsh-pet-indesktop/issues/405 ；来源 C2 §3.A 与 `triage.tsv:70`、`:71`，状态「需真实环境复测再定性」，阻塞为现场数据；本轮零远端动作。

## issue #438 SMTC/WinRT 查询期间持 GIL

- 现状：C2 / `triage.tsv:95`（SMTC 那条）判：「SMTC/WinRT 查询期间持 GIL 导致 GUI 间歇停顿；现有缓解是进程级 `gil_switch`（1 ms）与读超时 / stuck-reader 保护，**WinRT 层未改**」。本批只读实测缓解链：`pet/gil_switch.py:73 apply_gil_switch_interval()`，在 `pet/app.py:4867-4868` 启动期装配（`PET_GIL_SWITCH_MS=0` 可关）；SMTC/WinRT 读取仍在 `pet/music/players.py` 的同一条采样链上。
- 为什么不在 4.5：改 WinRT 层只有两条路——把查询搬进独立进程（新进程 + IPC + 生命周期），或换成不持 GIL 的调用方式（需要真机验 COM 线程亲和）；两者都是子系统级改动，收口期不做。
- 下一版目标：① 先用 `PET_GIL_SWITCH_MS` 的 A/B（0 / 1 / 5）在报者场景量化停顿，确认瓶颈确实在 WinRT 查询；② 若确认，把 SMTC 读取搬到**只读快照**（独立进程或后台线程 + 主线程只读缓存），并守住 4.5 B1 的"只有一条采样链"纪律——**不许**在主进程里再加第二条采样线程；③ 验收要有数字（p99 帧间隔 / 停顿次数），不接受"感觉顺了"。
- 可复用资产：`pet/gil_switch.py` 的进程级开关（现成 A/B 手段）；`pet/music/audio_sessions.py` 的"COM manager 按线程缓存"教训；`pet/music/diagnostics.py` 的诊断面（同一份格式给设置页与 `scripts/music_probe.py`）。
- 关联远端：issue #438 https://github.com/MerZlin/dsh-pet-indesktop/issues/438 ；来源 C2 §3.C 与 `triage.tsv:95`，状态「现有缓解不等于修复，WinRT 层未改」，阻塞为改造方案与真机验证；本轮零远端动作。

## issue #421 CEF 游戏启动器的 H5 URL 被当成歌名

- 现状：C2 / `triage.tsv:83` 判：「URL 被当歌名：`_BROWSER_APP_IDS` 只否独立浏览器，对 CEF 游戏启动器无 URL 启发式；属取词噪声不是正确性/数据问题」。本批只读实测落点：`pet/music/now_playing.py:97 _BROWSER_APP_IDS`（frozenset）与 `:336-341` 的判定函数（`identity in _BROWSER_APP_IDS or ... in _firefox_app_ids()`）——只按 app_id 放行/否决，完全不看标题形状。
- 为什么不在 4.5：改法是**启发式口径**（标题像不像 URL / 像不像 H5 路由），会同时改变"什么算在播"与唱歌门，属产品口径；而它只影响观感（唱一串 URL），不影响正确性。
- 下一版目标：在 `now_playing.py` 的判定函数里加一条"标题形状"否决（`http(s)://`、`*.html#/`、纯 host 形态），真值表至少三条用例：CEF 启动器 H5 URL / 正常歌名里带 `http` 字样 / 浏览器标题带站点名；否决时按"没有在播会话"交回原链路，**不许**静默改成别的歌名。
- 可复用资产：`pet/music/now_playing.py:97` 的 app_id 表与 `:336` 的判定函数（唯一否决点）；`pet/music/audio_sessions.py` 的逐进程证据（可作"是不是真在出声"的第二判据）；`pet/music/diagnostics.py` 的诊断输出（报者可直接贴）。
- 关联远端：issue #421 https://github.com/MerZlin/dsh-pet-indesktop/issues/421 ；来源 C2 §3.B 与 `triage.tsv:83`，状态「属取词噪声、待产品口径」，阻塞为口径裁决；本轮零远端动作。

## issue #385 素材下载后重启仍不识别（B4 收口后复现）

- 现状：C2 / `triage.tsv:54` 判：「素材下载后在重启后仍不被识别，落在 B4 新改的 `install_roots` / 事务链上；**需在 B4 收口后用真实包复现**，不能现在判死」。本批只读实测该两条链已在树上：`pet/pack_runtime.py:370 characters_root()` / `:403 install_roots()`（写入根 + `catalog.external_character_dirs()` 去重，`_ROOT_CACHE` 按进程缓存），下载事务在 `pet/pack_download.py`（journal / rollback / 416 有界重启 / 坏清单逐条跳过，口径见 `AGENTS.md`「Character-pack download contract」）。
- 为什么不在 4.5：它正好落在 4.5 B4 刚改的两条链上（安装根集合 + 安装事务），本机没有报者的包与目录布局，"下载成功但重启后不在列表"这个形态复现不出来；此时判死会误伤刚改完的实现。
- 下一版目标：① 用真实包复现一条完整路径：下载 → 退出 → 重启 → 素材页与右键是否列出（同时看 `· 旧位置` 徽标是否出现，那是根集合的可见痕迹）；② 若复现，先判"包落在哪个根"（打印 `install_roots()`），再判"为什么没被枚举"（`installed_packs` 的过滤条件）；③ 修完补一条"跨根包重启后仍列出"的用例，`tests/test_pack_location.py` 是现成邻居。
- 可复用资产：`pet/pack_runtime.install_roots()` / `characters_root()` 的写探针与缓存；`tests/test_pack_location.py`（多根枚举与 `· 旧位置` 徽标）；`pet/character_packs_page.py::pending_deletions` 的独立枚举口径（不依赖第二份真值）；`docs/PACK-PUBLISHING.md` 的分件规则。
- 关联远端：issue #385 https://github.com/MerZlin/dsh-pet-indesktop/issues/385 ；来源 C2 §3.C 与 `triage.tsv:54`，状态「待 B4 收口后真实包复现」，阻塞为真实包与环境；本轮零远端动作。

## issue #423 外部 DSH 插件的回复走桌宠语音

- 现状：C2 / `triage.tsv:85` 判：「要求外部 DSH 插件的闲聊 / 回复走桌宠语音，属新增联动（本树桥事件里**没有 speech 事件**）」。本批只读实测：`grep -c "speech" integrations/dsh-pet-bridge/index.js` = **0**；桥侧处理的是 `assistant/message` / `tool/call` / `tool/result` / `llm/retry` / `question/requested`（见 `:450` 起的事件白名单注释与 `:569` / `:679` / `:838` 各处）。桌宠侧发声只有 `pet/voice/self_talk.py` 的自言自语与 `pet/action_sound_wiring.py` 的四条忙判据。
- 为什么不在 4.5：新增一条"外部插件要求桌宠念一句"的桥事件 = 桥协议变更（`docs/AGENT_LINK_PROTOCOL.md`）+ 脱敏口径（正文要不要落盘，见 `PR #299` 那条争议）+ 音频通道互斥（会不会与歌词 / 语音报时叠音），三件事都要产品拍板。
- 下一版目标：按"最小可念"设计：新增桥事件 `speech/requested`（只带短句 + 可选 turn 关联，正文不落盘），桌宠侧走 `pet/voice/` 的同一出口，且必须过 `action_sound_wiring` 的四条忙判据；先只做"外部插件点名要念才念"，不做自动朗读助手回复。
- 可复用资产：`pet/action_sound_wiring.py::install()` 的四条忙 lambda（speech / music / click / quiet）与起播出口 `clip_started()`——任何新音频通道都必须接这一面；`integrations/dsh-pet-bridge/index.js:450` 起的事件白名单（新增事件照它的形状写）；`pet/voice/self_talk.py` 的"每宠开关 + 忙让路"。
- 关联远端：issue #423 https://github.com/MerZlin/dsh-pet-indesktop/issues/423 ；来源 C2 §4.1 与 `triage.tsv:85`，状态「新联动、桥事件缺失」，阻塞为协议与脱敏口径；本轮零远端动作。

## issue #442 聊天窗不可见时用气泡显示回复

- 现状：C2 / `triage.tsv:97` 判：「聊天窗不可见时用气泡显示回复，是新呈现能力」。本批只读实测：回复的呈现出口只有两套聊天窗（`pet/chat/widgets.py` 现代窗 / `pet/chat/legacy_widgets.py` 经典窗），气泡出口是 `pet/window.py::show_bubble` 与 `pet/overlay_shell.py` 的注入点（交互期撤位由 `pet/bubble_click_through.py` 管），两者之间**没有**"回复文本走气泡"的路径；桌宠代言今天是单点的 `pet/assistant/pet_voice.py`（只覆盖审批 / 写确认那类卡）。
- 为什么不在 4.5：新呈现面（谁决定显示、显示多少字、点气泡是否开窗、与助手面板终态 / 问题行如何一致），且措辞必须与 `terminal_report` 同源，否则同一轮会说出两种结论；收口期不掺。
- 下一版目标：一行设置（默认关）+ 一条出口：回合结束且聊天窗不可见时，把 `terminal_report` 的**同一份**结论句交给气泡（截断与"点我看"沿用 `pet/assistant/pet_voice.py` 的现成口径），点击开窗复用既有入口；验收必须含两条：窗可见时不出气泡、失败 / 未知终态不冒充完成。
- 可复用资产：`pet/assistant/pet_voice.py`（桌宠代言气泡的措辞与点击开窗链）；`pet/chat/terminal_reason.py` + `pet/assistant/terminal_report.py`（结论句唯一来源，未知码一律"状态未知"）；`pet/action_sound_wiring.py` 的 speech 忙判据。
- 关联远端：issue #442 https://github.com/MerZlin/dsh-pet-indesktop/issues/442 ；来源 C2 §4.1 与 `triage.tsv:97`，状态「新呈现能力、待产品拍板」，阻塞为口径与终态措辞同源；本轮零远端动作。

## issue #425 拉取模型列表

- 现状：C2 / `triage.tsv:86` 判：「要一个『拉取模型列表』的能力（现只有手填），属新增」。本批只读实测：模型侧的自检出口只有 `pet/chat/providers.py:220 def test_connection(config, timeout=10.0)`；全仓**没有** `/models` 端点调用（`grep -rn "v1/models" pet/ --include=*.py` 零命中）⇒ 模型名今天只能手填。
- 为什么不在 4.5：新增一次出网（`GET /v1/models`）+ 设置页一个新控件（下拉 / 刷新按钮），要过 `docs/SETTINGS-CHANGE-GATES.md`，并且要回答"拉不到时手填还灵不灵"——很多自建端点的 `/models` 会 404 或返回非 chat 模型。
- 下一版目标：① 模型行旁加"拉取"按钮，出网只走 `pet/http_util.dial`（模型主链路的唯一连接出口，不许新造 opener），代理 / 直连口径沿用 B5 的四条纪律；② 失败一律保留手填值并写明原因，**不覆盖**用户已填内容；③ 用例五种：200 正常列表 / 404 / 401 / 超时 / 列表含非 chat 模型。
- 可复用资产：`pet/chat/providers.py::test_connection` 的出网与错误话术；`pet/http_util.dial` 的换路与重放边界（`AGENTS.md`「网络公共层」）；`pet/settings_domains/` 的行装配先例（新控件别往 `pet/modern_settings_dialog.py` 加：该文件 2026-11-29 现行 `wc -l` 实测 2621 行、预算常量 2671、余量 50——余量存在，新行仍先落 `pet/settings_domains/`）。
- 关联远端：issue #425 https://github.com/MerZlin/dsh-pet-indesktop/issues/425 ；来源 C2 §4.1 与 `triage.tsv:86`，状态「新配置面、待产品拍板」，阻塞为设置面与出网口径；本轮零远端动作。

## issue #428 设置页信息架构（「找不到自定义 API」）

- 现状：C2 / `triage.tsv:87` 判：「『设置太复杂 / 找不到自定义 API』是信息架构诉求，**不是缺陷**」。本批只读实测两条硬事实：骨架 `pet/modern_settings_dialog.py` **2026-11-29 实测 2621 行**（`wc -l`），预算常量 `MODERN_SETTINGS_DIALOG_PY_LINE_BUDGET` 为 **2671**（同批按「实测 + 50 行余量」从 2694 下调，见 `tests/test_architecture.py:324`）⇒ **余量 50**（本条 2026-11-18 登记时是 2694 / 2694、余量 0；同日之后「桌宠」「菜单」两域搬进 `pet/settings_domains/deskpet.py` / `menu.py` 才腾出来）；设置分组真值散在两处——助手侧 `pet/assistant/settings.py:93 GROUP_TITLES`、其余领域行在 `pet/settings_domains/`。
- 为什么不在 4.5：信息架构改版要动侧栏结构、搜索候选与 26 张视觉基线（`tools/assistant_ui_shot.py`），而**余量 50 行不足以承载一次 IA 改版、也不该拿它当理由**——收口期不做设置页改版（同 `issue #400` / `PR #427` 的"先拆后加"口径），且 IA 判据（几次点击 / 能否被搜索命中）至今没人定。
- 下一版目标：先定一条机器可查的判据（例如"首屏到『自定义 API 地址』不超过 N 次点击 / 可被搜索命中"），再改 IA：① 把"接入点 / 模型 / 密钥"收成一组首屏可见；② 该组每个字段都进搜索候选（现在二级行不进候选的口径见 `docs/INDEX.md` 的跨屏尺寸策略条目）；③ 改完复跑视觉基线与设置搜索族用例；④ 任何新增行先落 `pet/settings_domains/`，不进骨架文件。
- 可复用资产：`pet/modern_settings_dialog.py` 的 `build_deferred_page` 与搜索候选机制；`pet/settings_domains/island_icon.py`、`pet/voice/chime_settings.py` 两个"整块责任搬出骨架"的现成先例；`tools/assistant_ui_shot.py` 的 26 张基线。
- 关联远端：issue #428 https://github.com/MerZlin/dsh-pet-indesktop/issues/428 ；来源 C2 §4.1 与 `triage.tsv:87`，状态「信息架构诉求、待产品拍板」，阻塞为 IA 判据未定（设置页预算 2026-11-29 为 2621 / 2671、余量 50，已不再是「无余量」，但收口期仍不做改版）；本轮零远端动作。

## issue #431 自建 HTTP TTS 后端（端点 + 字段映射）

- 现状：C2 / `triage.tsv:90` 判：「自建 HTTP TTS 通用化：现只有 CosyVoice 口径 `/health` + `/tts`」。本批只读实测：语音后端已经是注册表形态——`pet/tts/` 的 `TtsProvider.fields` 声明参数，`pet/voice/chime_settings.py:12` 按它生成设置行，`pet/voice/chime.py:63` 注释原文「后端清单/标签来自注册表（`pet/tts`）：新增 provider 后这里自动跟着变」；密钥走 `pet/tts_secrets`（`chime_settings.py:20` 明确「**不落 config.json**」）。即"加一个后端"今天的形状是加一个 provider 文件，缺的是"任意 URL + 任意 JSON 字段映射"这一层。
- 为什么不在 4.5：与台账 `issue #320`（本地 TTS 接口通用化）**邻近但不等价**——`#320` 要"接 GPT-SoVITS 一类自建服务"，本条要"端点 + 请求模板 + 响应字段路径都可配"；两者一起做才不重复造第二套通用化，单做任一条都会把另一条变成第二次改造。
- 下一版目标：与 `#320` 同批，一次做一层：设置页给「端点 URL + 请求模板（JSON）+ 响应里音频字段路径 + 音色参数」，失败必须回落内置 provider 并写明原因（口径照 `pet/screen_capture/` 那套"四类失败逐调用点回落"）；同时把"文本会发给该地址"写进 UI（隐私面与 `PR #396` 同族问题）。
- 可复用资产：`pet/tts` 的 provider 注册表与 `TtsProvider.fields`（新后端零框架改动，设置行自动生成）；`pet/tts_secrets` 的密钥落点；`pet/http_util.dial` 的出网与换路口径；`pet/action_sound_wiring.py` 的四条忙判据（新音频通道必接）。
- 关联远端：issue #431 https://github.com/MerZlin/dsh-pet-indesktop/issues/431 （与台账 `issue #320` 同批）；来源 C2 §4.1 与 `triage.tsv:90`，状态「新配置面、待与 #320 合并拍板」，阻塞为通用化口径与隐私告知；本轮零远端动作。

## issue #441 依赖管理迁 uv（剩「锁文件 + 三端构建」那一半）

- 现状：C2 / `triage.tsv:96` 判：「依赖管理迁 uv 是工程提案（`#440` 已让 Linux 构建线用 uv）」。本批只读实测：`.github/workflows/build-linux.yml:83-85` 已是 `uv python install 3.11` / `uv venv .venv-ci` / `uv pip install -r requirements.txt pyinstaller pytest`；仓库根仍是 `requirements.txt`（本批 `ls requirements*.txt` 只有这一个，**没有** `pyproject.toml` / `uv.lock`）⇒ 采纳的是"用 uv 装 CPython 与依赖"，不是"用 uv 管依赖"。
- 为什么不在 4.5：迁 uv 会同时改三端构建脚本、CI 缓存键与 `scripts/verify_installer.ps1` 的口径，属打包链改动；4.5 收口期只采纳了前一半（`docs/PR-REPORT-45-R5-ADOPTION-2026-11-10.md` 记着"按本地树重做、未合并任何 PR"）。
- 下一版目标：① 先立 `pyproject.toml` + `uv.lock`，`requirements.txt` 保留为导出的兼容面；② 三端构建脚本与 CI 缓存键同批改调 `uv sync --frozen`，并补一条"锁文件与 `requirements.txt` 逐行等价"的机器判据；③ 验收要在三端真跑一次构建（Windows 本机可做；mac / linux 见台账「macOS/Linux 本地构建脚本」那条）。
- 可复用资产：`build-linux.yml:83-85` 的现成 uv 用法（含"精确 pin setup-uv 版本"的注释理由）；`docs/PR-REPORT-45-R5-ADOPTION-2026-11-10.md` 的取舍记录；`tests/test_ci_workflows.py` 的构建口径对账写法（CI 与脚本类目逐项对账）。
- 关联远端：issue #441 https://github.com/MerZlin/dsh-pet-indesktop/issues/441 ；来源 C2 §4.1 与 `triage.tsv:96`，状态「工程提案、剩半未做」，阻塞为三端构建验收；本轮零远端动作。

## issue #443 设置页「导入角色包」入口

- 现状：C2 / `triage.tsv:98` 判：「『导入角色包』入口是新 UI（现只能手放目录）」。本批只读实测：`grep -c "导入" pet/character_packs_page.py` = **0**；素材页只有下载 / 安装 / 删除三条链（`pd.install_part(...)` 在 `:602` / `:1033` / `:1170`，删除走 `.delete-requested` 延迟删除），装到哪个根由 `pet/pack_runtime.py:370 characters_root()` 与 `:403 install_roots()` 决定。
- 为什么不在 4.5：新 UI + 新持久化交互（选 zip → 校验清单 / 版本 → 装到哪个 root → 同版本重复怎么办），要过 `docs/SETTINGS-CHANGE-GATES.md`；且必须复用 B4 的安装事务，不许新写第二条解压路径。
- 下一版目标：① 素材页加「导入角色包」按钮，落点复用 `pet/pack_download.py::install_part` 的摘要校验与安装事务（journal / rollback / roll-forward），**不许**新写解压逻辑；② 交互要回答三件事：装到哪个 root（`characters_root()` 还是用户自选的外部目录）、同 id 同 version 已存在怎么办、清单不合法时给哪一句人话；③ 用例五种：合法 zip / 缺 `character.json` / 摘要不符 / 同版本重复导入 / 非 zip。
- 可复用资产：`pet/pack_download.py::install_part` + 安装事务（口径见 `AGENTS.md`「Character-pack download contract」四条）；`pet/pack_runtime.install_roots()` 的多根枚举；`pet/character_packs_page.py::pending_deletions` 的"独立枚举、不依赖另一份真值"显示口径。
- 关联远端：issue #443 https://github.com/MerZlin/dsh-pet-indesktop/issues/443 ；来源 C2 §4.1 与 `triage.tsv:98`，状态「新 UI、待素材页立项」，阻塞为安装口径（根 / 版本冲突）；本轮零远端动作。

## issue #451 「只沿任务栏跑」的移动模式

- 现状：C2 / `triage.tsv:103` 判：「『只沿任务栏跑』是新行为策略建议」。本批只读实测：漫游 / 移动的目标生成在 `pet/sprite_behavior.py`（台账「本波复核记录」实测 `:1571 _plan_move` / `:1716 _bounds_of`），逐只域来自 `PetSprite.standing_rect()`（`pet/pet_sprite.py:542`）；而"桌面可用区要扣掉任务栏"这条口径在本仓已有出处——`pet/overlay_shell.py:8` 的注释明确「要排除每屏任务栏，否则按窗口矩形自判全屏」，逐窗矩形公式在 `pet/screen_host/geometry.py::_host_rects_in_frame()`（本批实测 `:221`；旧记载的 `:216` 已漂，按符号检索）。
- 为什么不在 4.5：新行为策略（沿任务栏边缘跑）要新增一条目标生成模式 + 一个默认关闭的开关，还要定义多屏、自动隐藏任务栏、mac Dock 的等价物；属新玩法不是缺陷。
- 下一版目标：做成默认关的移动模式：① 在 `_plan_move` 里加一条"沿可用区底边（任务栏所在边）走"的目标生成，边由 `QScreen.geometry()` 与 `availableGeometry()` 的差集推出——**复用**上面那份既有扣减口径，不许再造第二份；② 自动隐藏任务栏时按隐藏后的可用区算，并带一条"任务栏不在底部"的用例；③ 与 `allow_cross_screen` 的交互写清（单屏模式 vs 跨屏时跟随落点屏）。
- 可复用资产：`pet/sprite_behavior.py::_plan_move` / `_bounds_of`；`pet/pet_sprite.py:542 standing_rect()`；`pet/overlay_shell.py:8` 的"排除任务栏"说明与 `pet/screen_host/geometry.py::_host_rects_in_frame()`（本批实测 `:221`）；`pet/window_placement.corridor_bounds()` 的走廊算式。
- 关联远端：issue #451 https://github.com/MerZlin/dsh-pet-indesktop/issues/451 ；来源 C2 §4.1 与 `triage.tsv:103`，状态「新行为策略、待产品拍板」，阻塞为开关与多屏口径；本轮零远端动作。

## issue #430 图片气泡要不要朗读（产品口径）

- 现状：C2 / `triage.tsv:89` 判：「图片气泡按设计不带文本 ⇒ 不朗读；改它是产品口径（图片气泡要不要念同一句），且『听到的=看到的』是现行设计」。本批只读实测：气泡的图片与文本是**两条入参**——`pet/speech_bubble.py` 的图片路径在 `:1418` 起（`image_path`），`:1429` 判 GIF 走 `QMovie`、`:1438` 走 `QPixmap`，`:1465 _is_gif_path`；朗读侧由 `pet/voice/` 与 `pet/action_sound_wiring.py` 的 speech 判据决定，图片分支不产出文本。
- 为什么不在 4.5：这是"图片气泡该不该出声"的产品口径，改了会动「听到的 = 看到的」这条既有承诺（图片气泡的本意是"只给你看一张图"）。
- 下一版目标：二选一并写进设计说明：① 维持现状，但把"配图气泡不朗读"写进设置页那一行的说明（现在用户看不出为什么静音，这才是 `triage.tsv:89` 报告的真实体感）；② 允许念同一句，则必须先让**文本可见**（否则"听到的 ≠ 看到的"），并给一条"图文同句"的用例。
- 可复用资产：`pet/speech_bubble.py` 的图片/文本双入参与 GIF 预算（`:148` 注释写明了帧预算的来历 `issue #353`）；`pet/action_sound_wiring.py` 的 speech 忙判据；`tests/` 里 speech_bubble 图片族用例（按符号 `_is_gif_path` 检索）。
- 关联远端：issue #430 https://github.com/MerZlin/dsh-pet-indesktop/issues/430 ；来源 C2 §3.B 与 `triage.tsv:89`，状态「产品口径、待主线拍板」，阻塞为口径；本轮零远端动作。

## issue #373 「某些角度两条尾巴」（needs-info）

- 现状：C2 / `triage.tsv:43` 判：「『某些角度两条尾巴』需具体动作名与帧号才能区分素材帧与切换残留；现行的帧签名 / 显示槽闸门已修掉另一类首帧问题」。本批只读实测同族机制仍在 `pet/pet_sprite.py`：`_source_frame_origin`（"这次上屏的是哪一张源帧"）与 `_rebuild_pixmap` 里的"显示槽还没追上播放位置就不上屏"闸门，守卫 `tests/test_sprite_retained_first_frame.py`（含两条真走 A→B→A 的用例）。
- 为什么不在 4.5：信息不足——没有动作名与帧号，"素材本身有两条尾巴"与"切换残留上一帧"两种成因分不开；本机也没有报者的素材版本。
- 下一版目标：① 先补信息：在 issue 里请报者给动作名 + 帧号 + 角色包版本，用 `pet/animation_thumbnail.py::decode_representative_frame` 把那一帧直接导出来比对；② 按两种成因分流：素材问题 → 归素材包（重生帧序列走既定 grade）；切换残留 → 在 `pet/pet_sprite.py` 的显示槽闸门上补判据并加用例（现有闸门只覆盖"槽没追上播放位置"，不覆盖"槽里是上一段的残留帧"）。
- 可复用资产：`pet/pet_sprite.py::_source_frame_origin` / `_rebuild_pixmap` 的闸门；`tests/test_sprite_retained_first_frame.py`（A→B→A 两条真实路径）；`pet/animation_thumbnail.py::representative_frame_index` / `:235 decode_representative_frame`（取任一帧出图，报者与维护者共用）。
- 关联远端：issue #373 https://github.com/MerZlin/dsh-pet-indesktop/issues/373 ；来源 C2 §3.B 与 `triage.tsv:43`，状态「needs-info、需报者补动作名与帧号」，阻塞为信息；本轮零远端动作。

## issue #378 「大肥鱼的大小变 bug」（needs-info）

- 现状：C2 / `triage.tsv:49` 判：「一句话描述，需具体动作与截图；另一类『切回动画首帧是上次结束姿势』已由显示槽闸门修掉」。本批只读实测："大小"今天由三条已定案口径共同决定——`sprite.scale`（`_invalidate_frames()` 随缩放/DPR 重建）、混合 DPR 的物理/逻辑换算（`pet/screen_host/geometry.py::_frame_basis`）、跨屏尺寸策略 `cross_screen_size_mode` 的 keep / follow 二选一（`docs/INDEX.md` 的 `PR-REPORT-45-DPR-SIZE-MODE-2026-11-10.md` 条目；迁移三态：全新安装 keep、盘上缺键 follow、已有键不动）。
- 为什么不在 4.5：信息不足——"大小变"没有动作、没有截图、没有版本，落在三条口径里的哪一条无法判定。
- 下一版目标：① 先补信息（动作名 + 前后两张截图 + 是否跨过屏 / 改过缩放 / 是升级用户）；② 按三条口径逐一排除：`scale` 漂移、DPR 换算、`cross_screen_size_mode` 迁移三态；③ 若落在迁移三态上，必须补一条"升级用户 keep / follow 观感不变"的用例（现在的口径只在假屏上验过，真实双屏未验）。
- 可复用资产：`docs/PR-REPORT-45-DPR-SIZE-MODE-2026-11-10.md`（完整口径 + 明确写出的未测项）；`pet/pet_sprite.py` 的 `scale` 与 `_invalidate_frames()` 调用顺序契约（先按换屏前身体框取比例 → 再换算 size → 最后落位，反过来既有 `rx` 断言就红）；`tests/` 里跨屏尺寸族用例（按符号 `cross_screen_size_mode` 检索）。
- 关联远端：issue #378 https://github.com/MerZlin/dsh-pet-indesktop/issues/378 ；来源 C2 §3.D 与 `triage.tsv:49`，状态「needs-info、需截图与动作」，阻塞为信息；本轮零远端动作。

## issue #384 「最右边点不到」（needs-info）

- 现状：C2 / `triage.tsv:53` 判：「『最右边点不到』需真机复现（身体框 / 边缘钳制 / hit-test 三者都可能），静态看不出唯一成因」。本批只读实测三个候选落点都在树上：`pet/pet_sprite.py:542 standing_rect()`（多矩形域里离身体最近的那块）、`pet/window_placement.py::corridor_bounds()` 的边缘钳制（legacy 侧另有 `throw_bounds()`）、`pet/platform_passthrough.py` 的逐像素判定 + `pet/overlay_window.py:56` 的输入区域控制器。
- 为什么不在 4.5：需要真机（把桌宠拖到最右边再点）复现；静态无法区分是"身体框窄于可见帧"、"命中判定用了旧几何"还是"被钳制到屏外"。
- 下一版目标：① 真机复现时同时打印三样（`standing_rect()`、`corridor_bounds()`、命中判定实际用的矩形），一眼归因；② 修法原则只有一个：三者**同源**——身体框是唯一锚点（角色包清单的 `body_box` 就是为此存在，`pet/catalog.py::character_body_box`）；③ 补一条"屏最右缘点击命中"的用例（可用假屏几何，不必真机）。
- 可复用资产：`pet/pet_sprite.py:542 standing_rect()`、`pet/window_placement.py::corridor_bounds()` / `throw_bounds()`、`pet/catalog.py::character_body_box`（清单 `body_box` 的读法，alpha≥128 量取）；`tests/test_cross_screen_corridor.py` 的三种布局（走廊 / 空洞 / 单屏）。
- 关联远端：issue #384 https://github.com/MerZlin/dsh-pet-indesktop/issues/384 ；来源 C2 §3.D 与 `triage.tsv:53`，状态「needs-info、需真机复现」，阻塞为复现；本轮零远端动作。

---

## PR #415 网易云悬浮控制器：旧最小版与视觉补全承诺作废

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W68 曾实现 `pet/music/floatbar.py` 226×38 最小浮条与公开 now_playing 动作，见 `D:/dsh-pet-4.5/evidence/45/H0-W68-lx-and-netease-2026-11-18.md`；“最小版已采纳”授权作废。 本尾项原“视觉段待补/标题样本补接”也作废。
- 为什么不在 4.5：最小浮条也完整撤出，不是只拒绝频谱/四形态/皮肤。网易云呈现/控制复用既有灵动岛，不换名再造窗口或播放器专属链。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：独立网易云浮控及配置/建窗/生命周期接线；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #415 https://github.com/MerZlin/dsh-pet-indesktop/pull/415 ；历史来源保留：4.5 无遗漏台账 A5 与派单口径「最小可用且诚实的一版」；旧状态「最小版已落地、视觉段有意不做」仅为实现记录，采纳/补全承诺均作废，现为代码撤出及定向主控复验通过，最终全量/包/实机待验。本轮零远端动作。

---

## PR #397 洛雪音乐：整项不采纳，旧标题源补接承诺作废

- 现状：用户明确不采纳；DS2619 第一/第二包、DS2623 A11、DS2624 音效审计撤出均已交；代码撤出及定向主控复验通过，最终全量/包/实机待验。撤出/混 DPI/音效导入试听/manifest/feature/架构/BACKLOG 组合 **351 passed / 44.36s**，`ruff pet tests` 全绿；保留一条 SyntaxWarning。Agent/DSH v2/音乐/开关/移动等保留集 20 文件 **959 passed / 311.34s、exit 0**，有 **369 deprecation warnings** 与 loopback 测试服务一处线程 traceback，不是零警告。W68 曾实现 `pet/music/lxmusic.py`、本地开放服务优先源与 `lxmusic_enabled`，见 `D:/dsh-pet-4.5/evidence/45/H0-W68-lx-and-netease-2026-11-18.md`；旧“补充源待接/优先源已采纳”承诺均作废。 本尾项原“视觉段待补/标题样本补接”也作废。
- 为什么不在 4.5：不为新播放器再造专属链；本地服务、补充源和窗口标题替代路径均不作为待补功能。通用音乐保留。 已实现/有测试不等于采纳。
- 下一版目标：无，明确不做、不纳入主线，不排 5.0/插件候选。该专属链已完整撤出并通过定向主控复验；最终全量/包/实机待验。原撤出范围：洛雪专属歌词/进度源、开关及设置接线；旧窄实现/下一版承诺作废，不是未来实现计划。
- 可复用资产：上述报告/原始 PR 仅作历史来源和精确撤出依据，不构成留存授权；通用既有能力按最新边界保留，不用默认关/隐藏/改名冒充撤出。
- 关联远端：PR #397 https://github.com/MerZlin/dsh-pet-indesktop/pull/397 ；历史来源保留：H0-W68-A4 派单第 ② 条的“若不在就加进窗口标题源”，当时改走开放服务；该补接/替代承诺已被整项不采纳取代，现为代码撤出及定向主控复验通过，最终全量/包/实机待验。本轮零远端动作。

---

## 多连接多模型：删除连接的入口（规格「已裁定」#14：本批不做，只加不减）

- 现状：`pet/assistant/ai_settings.py` 全文**没有删除连接的入口**——「已保存连接」那一行只有下拉（`self.connection_combo`）与「添加连接」（`self.add_connection_button` → `_on_add_connection`）。模型层面有行级删除（`pet/assistant/model_list.py` 的 `delete_button`、`default_button`、`delete_confirmed` 信号 + `ai_settings._on_delete_confirmed`；**在用**模型不给按钮），连接层面一个都没有。2026-11-21 本轮用户裁定「多连接只能加不能删」（规格 `SETTINGS-REBUILD-SPEC-2026-11-21.md` §5 B7 实施报告末节第一条），本版据此**保持不变**，不是漏做。
- 为什么不在 4.5：删除连接是不可逆动作，它一次带走该连接下的全部模型引用与密钥凭据。4.5 收口阶段的裁定是「先把多连接/多模型做对，删除等有明确需求与确认流程再说」；随手加一枚删除按钮会同时引入两个未定口径——「删掉正在用的连接怎么办」与「钥匙串里那份密钥要不要一并抹掉」。
- 下一版目标：要删就先定三件事——①在用连接不许删（判据与模型同一条：先把默认模型换到别的连接，次行写清原因）；②删连接走**页内**确认条（不弹窗，沿用 `pet/assistant/inline_surface.py` 的 `InlineConfirmStrip` 形态），正文必须写清「这条连接下的 N 个模型与密钥会一起消失、不可恢复」；③密钥是否真删（`ai_settings_client` 的写侧）单独裁。三条定了再落 UI。
- 可复用资产：模型行级删除的既有实现就是同一形状的样板（`model_list.ModelList` 的 `delete_button` / `default_button` / `delete_confirmed`）；页内确认条在 `pet/assistant/inline_surface.py`；连接目录的读写仍走 `HarnessConfigLink` 的 `config.patch`（**不新增第二个写者**——配置写入只有 CAS 一个写者）。
- 关联远端：https://github.com/MerZlin/dsh-pet-indesktop/issues/428 （「设置功能模块里感觉太复杂／找不到设置自定义 API 接口的地方」，多连接入口就是这条诉求的产物，本台账 #73）与 https://github.com/MerZlin/dsh-pet-indesktop/issues/425 （多模型 API 要「获取模型」，本台账 #72）。**本条自身由规格「已裁定」#14 定案（`SETTINGS-REBUILD-SPEC-2026-11-21.md` §「已裁定（主控 2026-11-21）」第 14 项）、没有独立 issue**；裁定、实测与「现无删除入口」的代码证据见 `docs/PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md` §八。

## 归档

| 日期 | 标识 | 落地提交 / 测试 | 备注 |
|---|---|---|---|
| 2026-10-31 | （建立本文件） | — | 从 `.scratch/BACKLOG.md` 搬入 18 条并逐条复核代码位置；归档区此前为空 |
| 2026-10-31 | `issue #344a` legacy / 直播捕获拓扑的动作音效接线 | `pet/services/window_wiring.py::wire_window` 装 `ActionSoundPlayer` + `win.on_clip_started`，`pet/window.py::_switch` 起播成功后通知；设置页不再按拓扑置灰；回归 `tests/test_action_sound_legacy_window.py` / `tests/test_action_sound_quiet_legacy.py`（该批新增，未跟踪） | 审查返工批 `fix-matrix-prune` 复核：条目要求的三步全部落地（本条原先的现状声称 legacy 下音量行没有被置灰——那条已过期），整节删除；实现与测试归 #344 那批，删除动作记在本单 |
| 2026-11-18 | 后台目标的调度触发：第四种动作类已注册，触发链路还差两段 | ① 内部判定层 `pet/assistant/goal_schedule.py`（`enable()` → `SchedulerService.create_task`、`disable()`、`rearm()`）**保留但无生产调用**：目标卡上那颗开关 `pet/assistant/goal_page.py` 的 `_schedule_row`（对象名 `assistantGoalScheduleToggle`）**在 4.5 收口期已撤销**，现行树里没有该控件；② 生产投递口 `pet/scheduler/goal_submit.py`（`goal.submitWindow`）保留；回归 `tests/test_scheduler_goal_submit.py` **2 例**（2026-11-18 本波实跑全绿） | 来源 `.scratch/BACKLOG.md`（worktree 稿）；W32 批（`H0-W32-FOUR-PLAN-RECONCILIATION-2026-11-17`）落地，原稿写的「没有创建面 + 没有生产投递口」两段都已闭合 ⇒ 合流时整节删除。**2026-12-05 勘误（45 完整性审计 R2）**：本条旧文案把 `_schedule_row` / `assistantGoalScheduleToggle` 写成"已落地"，与现行 `AGENTS.md:797`（4.5 不提供定时目标创建入口）及 `pet/assistant/goal_page.py:32`（界面不提供定时入口）冲突，`pet/` 里也已 `grep` 不到该控件调用 ⇒ 开关那半**改判「已撤销」，不重新引入入口**；用户能按到的定时创建改由定时任务面板的「新建」承担（`pet/scheduler/panel.py`，2026-12-05 起），与目标卡开关不是一回事。默认内置引擎侧当时没有等价的 `schedule_create` 模型工具，卡在 Rust 工具面与「引擎→宿主」无回调通道（见 `evidence/45/AUDIT-COMPLETENESS-2026-12-05.md` 缺口 3）。**2026-12-11 订正**：通道已落地——`scheduleHost.v1` 由 `pet/assistant/schedule_host_wiring.py` 声明、`pet/scheduler/host_operations.py` 受理宿主侧调度请求，`pet/scheduler/panel.py` 的空态文案也改成「在对话里让肥鱼安排」；引擎侧工具名不是旧链的 `schedule_create`，4.5 的设置页仍不新增定时入口（与 `AGENTS.md` 同款口径）。 |
| 2026-11-18 | 助手 UI 双评审（d33）剩下的四条 | ① 消息列限宽 `pet/assistant/theme.py:162 CONTENT_COLUMN_MAX = 760`（列宽只在 `panel.py:3401 _axis_margins` 一处算，空态建议列用 `cards.py:2987 SUGGESTION_COLUMN_WIDTH`，像素账断言在 `tests/test_assistant_panel.py`）；② 关窗二次确认 `pet/assistant/close_confirm.py:43 CloseConfirmStrip` / `:84 end_busy_close`（面板只留一行 `panel.py:7420`；`tests/test_assistant_close_reopen.py`、`test_assistant_delivery_notify.py`、`test_assistant_jobs_ui.py` 各有一条）；③ 会话行 `×`/`···` 常显 `pet/assistant/chrome.py:183 rail_actions_shown`（画与点共用同一判据）+ `:197 rail_row_tip`；④ 空态尾部换成「试试」标签 `pet/assistant/cards.py:2875` 起的建议行（`test_assistant_panel.py:1044`、`test_assistant_ui_ops55.py:717`）；另状态行宽度算术落 `pet/assistant/state_row.py:117 hug_text`（`tests/test_assistant_ui_batchb.py:449`） | 来源 `.scratch/BACKLOG.md`；① 由「A1 单列外壳」批落地，②③④ 由 2026-11-18 W66-B1..B4 落地（AGENTS「行预算」表同日条目）。原稿「四条里只剩 ②③④」那一版已过期 ⇒ 整节删除，不新开条目 |
| 2026-11-18 | 缺省验证档（产物档）需要带 `verify-artifacts` 的 pet-harness 二进制 | 二进制已带该子命令：`D:/dsh-pet-4.5/worktrees/harness-4.5/target/release/pet-harness.exe`（2026-11-18 00:40 / 24 700 928 B，`--help` 自报 `verify-artifacts --manifest`），`tests/test_harness_client_support.harness_binary()` 找得到、`tests/test_assistant_harness_artifacts_e2e._supports_artifacts()` = **True**；`tests/test_assistant_harness_artifacts_e2e.py` **3 例实跑全绿**（2026-11-18 本波，真二进制 + 真面板：声明产物档 → `completed` +「产物已核对（未做功能检查）」/ 产物点得开 / 什么都没写时不判完成） | 来源 `.scratch/BACKLOG.md`。另记 W30-N07 裁决（2026-11-17）**已撤销「缺省就补产物档」这条默认**——缺省/空白一律不声明 VerifySpec，只有显式 `assistant_harness_verify = artifacts`（`pet/config.py:1670`、`harness_session.verification_spec`）才走这一档 ⇒ 该节前提本身不再成立 ⇒ 整节删除 |
| 2026-11-18 | 助手空态欢迎块的垂直居中 vs「第一屏上半截全白」（C3 评审批 B P7） | 用户 2026-11-18 拍板「上留白 = 一条内容轴（`theme.CONTENT_AXIS`）、余量全给下面」：`tests/test_assistant_empty_state_padding.py` **2 例**（940×680 与 860×580 两档，细头下沿→第一行内容 ≤ 80 px，且两档都不裁内容）本轮实跑全绿；报告 `D:/dsh-pet-4.5/evidence/45/H0-W66-empty-state-padding-2026-11-18.md`、探针 `evidence/45/h0-w66-empty-state/probe_empty_state_padding.py` | 来源 `.scratch/BACKLOG.md`（原稿写「批 B 实现过一版 163→60 px 但撞既有断言，需 owner 拍板，且无远端编号所以没进本文件」）。拍板并落地后整节删除，**不再需要新开 issue** |

**本表只记「整节删除」。** 只落地了一半的条目**不进这里**——已落地那半写在该条的 `现状` 里（带测试名），
剩下的半条继续留着，直到满足删除条件。当前示例 issue #400/#403 与音效素材授权见各条。#245 新第五路 external、#326 波点专属链、A11 自主目标生成、A12 常显审计区及专属 pack 版本元数据为主控采纳范围建议，已撤出并通过定向主控复验，不是 5.0/插件候选；保留边界见各条。原八项用户否决与 #270 局部复验不变，代码撤出及定向主控复验通过，最终全量/包/实机待验。
