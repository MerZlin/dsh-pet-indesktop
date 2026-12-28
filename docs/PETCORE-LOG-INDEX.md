# petcore 变更日志索引

> 读取规则：**先读本表，只打开命中的 `LNNN` 条目**。完整的改动细节、验证命令与
> 遗留项在 [`PETCORE-LOG.md`](PETCORE-LOG.md)；本表只保留「一句话 + 关键词」，
> 避免把整份 log 塞进上下文。
>
> 写入规则：每次追加 log 条目时同步加一行；`tests/test_petcore_docs.py` 校验
> `LNNN` 一一对应。
>
> 编号约定：历史行里的 `P1-A…P8.4` 是旧编号，等价于
> [`PETCORE-ROADMAP.md`](PETCORE-ROADMAP.md) §0 的 `H1-A…H8.4`；
> 2026-10-22 起新计划使用 `P0–P6`，两套不要混用。

| 编号 | 日期 | 批次/主题 | 一句话 | 关键词 |
|---|---|---|---|---|
| L001 | 2026-10-20 | M0–M6 | 从 `main` 新建分支，落地可独立运行的 petcore 最小 core、mod 加载器、设置宿主与多屏几何。 | core、contracts、mod、--check、pack-legacy、多屏 |
| L002 | 2026-10-20 | P1-A | 右键/托盘菜单与设置页视觉对齐主分支，菜单改为可自定义布局。 | 菜单 QSS、图标、侧栏、MenuEditor、menu_layout |
| L003 | 2026-10-20 | P1-C | 设置/关于非模态可拖宠、大小 10–300%、设置实时预览、菜单默认隐藏大小、菜单/设置覆盖矩阵、文档体系。 | 非模态、实时预览、300%、coverage、spec/log/README/AGENTS |
| L004 | 2026-10-20 | P1-E | 贴边/落位/恢复/比例/跨屏迁移改用 `body_box` 身体框，透明画布允许出屏；记录 P1-F 边缘探头设计。 | body_box、贴边、clamp_body、body_rx、corner、edge probe |
| L005 | 2026-10-20 | P1-F | 边缘探头状态机、45° 旋转、命中反向映射、设置/菜单开关。 | edge probe、45°、PEEKING、旋转、head_box |
| L006 | 2026-10-20 | P1-B | 全局快捷键、自启 CLI、多实例、打包入口脚本、WebM→WebP 首跑供给。 | hotkey、autostart、instance、PyInstaller、provision |
| L007 | 2026-10-20 | P1-D | `pack-character` 从外部素材目录生成 content 角色包。 | character pack、pack-character、manifest、body_box |
| L008 | 2026-10-20 | P2-A | 关于并入设置、单进程多宠、Q弹/拖拽/弹弓/回旋/投喂/碰撞、菜单重排、本地 PyInstaller+Inno 构建。 | about、multi-pet、Q弹、physics、collision、PyInstaller、Inno |
| L009 | 2026-10-20 | P2-B1/B2 | 内置离线 mod 加载器与 12 个官方 mod、HostPorts 扩展、菜单/设置覆盖。 | builtin mod、ports、self-talk、quick-launch、quiet、links、memory、network、music |
| L010 | 2026-10-20 | P3 收口 | 设置页聚合到「扩展管理」页内分页；5 个 mod 移为 examples 可导入样板；快捷启动移入工具与帮助。 | settings tabs、ExtensionsPage、examples、allow_feature_mods、quick launch |
| L011 | 2026-10-20 | P3 收口 | 移动朝向按方向设置、位移按 move_curves 帧驱动，修复反向/走滑。 | facing、move_curves、move_position_at_frame、quantize_move |
| L012 | 2026-10-20 | P3 收口 | 子命令前的全局 `--root/--portable/--instance` 生效；裸 QWidget 设置页可见但标注不保存；重打包 0.1.0。 | CLI、subcommand、--root、ExtensionsPage、PyInstaller、Inno |
| L013 | 2026-10-20 | P4 收口 | 朝向口径改为主分支（right 才镜像）、回旋起表、碰边逐次反馈、探头吸附、多宠防穿模与落座、设置搜索/分页、安装器选装扩展与无终端窗口。 | facing、golden spin、bounce、edge snap、collision、spawn、search、Inno、trust |
| L014 | 2026-10-20 | P5 易用性 | 气泡贴头部锚点、台词多行大框、Enter 保存、免打扰页文案/状态、命令反馈 force、菜单对勾、碰撞改三圆链。 | bubble、anchor、QPlainTextEdit、Enter、quiet、force、checkmark、circles |
| L015 | 2026-10-20 | 碰撞修复 | `set_velocity` 重锚内部坐标（修瞬移）；被撞的探头宠物先退出探头再分离（修被撞斜）。 | teleport、set_velocity、probe、collision、tilt |
| L016 | 2026-10-20 | P5 net 测试 | 为 `petcore/net` 补 33 条传输兜底与错误分类单测；架构守卫未豁免 `net/` 的 urllib 导入仍红。 | net、urlopen、force_direct、classify、retry_after、architecture |
| L017 | 2026-10-20 | P6 动画节拍 | 待机一圈改为掷骰（修一直 idle）、gap 期间继续播待机、四项概率可调、播放动画菜单分组。 | idle、roll、weights、animation gap、re-arm、menu |
| L018 | 2026-10-20 | P6 事件动画 | `events/<group>` 独立为 GraphType.EVENT，`play_event()` 按名字/索引触发，余额动画不再混入随机动作。 | EVENT、event_group、balance、play_event、legacy |
| L019 | 2026-10-20 | P6 core 联网/API | 网络守卫改 allowlist；`petcore/net` + `petcore/api` + keyring + 设置页「API 与账户」+ `HostPorts.api`；构建脚本收集 keyring。 | net、api、keyring、ApiPort、api.json、settings、allowlist |
| L020 | 2026-10-21 | P7 探头/击飞 | 碰撞先授权击飞旋转再退出探头；飞行不掷骰/点击忽略；探头与彩蛋只播 idle/转向。 | collision_throw、throw egg、thrown、probe filter、click |
| L021 | 2026-10-21 | P7 安装/扩展管理 | setup 带鲸鱼娘图标；随附扩展改到 `{app}\mods`；扩展页改竖向导航+基础/加装分组；mod 中文名 `name_zh`。 | SetupIconFile、install_mods_dir、ExtensionsNav、name_zh、filter |
| L022 | 2026-10-21 | P7 彩蛋/音效 | 彩蛋图片弹窗与点击音效包（默认/小黄鸭/自定义）；碰撞/碰边复用音源。 | easter egg、click_sound_pack、duck、wav、QMediaPlayer |
| L023 | 2026-10-21 | P8 多宠/气泡/设置/打包 | 轻碰推动与探头优先、子宠单独退出、气泡跟随/图片、彩蛋菜单行、互动 8 分页、Core 特性归位、扩展分组折叠、安装目录页与菜单模板兜底。 | collision push、probe、quit_this、bubble follow、image、menu builder、host_page、collapsible、DisableDirPage、menu_template |
| L024 | 2026-10-21 | P8.1 字号/菜单/弹弓/直播 | 界面/气泡字号、彩蛋图片大小、自语配图概率、彩蛋置顶与菜单尾部、播放动画缩略图、弹弓右键抑制、点击监听补挂、X 保存、直播捕获兼容。 | ui_font_size、bubble_text_scale、self_talk_image_chance、migrate_p8_menu、thumbnail、slingshot、attach_window、stream_capture_mode |
| L025 | 2026-10-21 | P8.2 隐藏气泡/配图/托盘 | 隐藏态不冒泡并收起气泡；彩蛋与自语配图合并到「彩蛋与配图」；托盘菜单支持显示/隐藏、设置、逐宠控制与退出。 | hidden bubble、bubble hide、easter+self-talk images、tray menu、toggle visibility |
| L026 | 2026-10-21 | P8.3 托盘/自语出图 | 托盘菜单不再在 Context 时替换（改原地重建）；自语/点击台词共用配图选择器，失败回退文字且异常后继续排队；`--check` 增加配图目录/可读数。 | tray context menu、aboutToShow、talk_images、pick_choice、self_talk_images、readable |
| L027 | 2026-10-21 | P8.4 穿透归位/高清 | 点击穿透移出右键菜单改由托盘统一开关（p9 迁移）；彩蛋/气泡/头像按屏幕 DPR 解码，修 1.5 倍屏发虚。 | migrate_p9_menu、tray click-through、media/images、DPR、load_pixmap、logical_size |
| L028 | 2026-10-22 | P0 主分支对齐审查 | 新增主分支功能矩阵、AI 交接计划和审查报告；冻结每宠作用域、WorkerHost、迁移回滚、默认扩展和发布门。 | parity matrix、handoff、audit、scope、worker、migration、rollback |
| L029 | 2026-10-22 | P1 配置作用域/基础迁移 | 设置窗口绑定当前宠物；全局/每宠键分流；点击台词/自语按宠物运行；standalone 与 slot 基础迁移并备份。 | ScopedConfig、pet scope、settings target、legacy migration、slot、feature lifecycle |
| L030 | 2026-10-22 | P2 WorkerHost/离线接缝 | 真实子进程 WorkerHost、角色目录导入、Graph 类别映射、5 个官方 feature 默认安装。 | WorkerHost、JSONL、cancel、heartbeat、character importer、Graph、installer tasks |
| L031 | 2026-10-22 | P3 Core 账户/余额基础 | Core 账户服务、余额缓存/错误分类、钥匙串读取和 `ApiPort.fetch_balance()`。 | AccountService、BalanceResult、cache、keyring、ApiPort、DeepSeek |
| L032 | 2026-10-22 | P3 每宠会话/worker 请求接缝 | 增加按 slot/角色隔离的会话存储、消息限制和 WorkerSession.request 协议接缝。 | SessionStore、ChatSession、slot、character、request、delta、done |
| L033 | 2026-10-22 | 插件市场 v1 | 静态索引 + 多源 artifact + SHA-256 + 安装/更新/回滚 + 市场设置页 + `petcore market` CLI；npm 只留 URL 接口。 | market、index、sha256、Range、resume、backup、rollback、market-lock、page_market、allow_feature_mods |
| L034 | 2026-10-22 | 安装器口径修正 | 5 个官方扩展恢复默认不勾选（iss `Flags: unchecked` + 测试反转），文档口径同步；顺手修正 README 的安装位置。 | opt-in、unchecked、iss、installer、examples README |
| L035 | 2026-10-22 | 编号统一 | 历史批次改名 H1–H8.4，P0–P6 只表示未来交付阶段；ROADMAP §0 加换算表，SPEC/LOG-INDEX/INDEX 同步。 | numbering、H series、P0–P6、ROADMAP §0、mapping |
| L036 | 2026-10-22 | P3 流式/窗口/截图/热键 | Core 流式 SSE、ChatPort 聊天窗口、内存截图端口与四条可并存热键；菜单/设置同步。 | stream_chat、ChatPort、ChatWindow、ScreenPort、hotkeys、ai 快捷键 |
| L037 | 2026-10-22 | P3 ai.chat 扩展 | host-only AI 对话扩展（prompt/路由/截图提问/设置页）+ 安装器可选任务。 | ai.chat、host-only、prompt、vision、installer、opt-in |
| L038 | 2026-10-22 | 构建签名/打包收尾 | 本机开发证书签名 exe/setup（SAC 4551 拦截），构建脚本支持 -SignThumbprint，P3 安装包产出并验证。 | code signing、Smart App Control、4551、SignThumbprint、ISCC、setup |
| L039 | 2026-10-22 | P3 对话/识屏/截图提问 | 主分支现代双栏对话窗移植、看看屏幕气泡+静默入历史、框选截图问答窗与 10% 鲸蛙彩蛋、`ScreenAskPort`、按宠命令派发。 | ChatWindow、modern UI、record、ScreenAskPort、capture_region、jingwa、slot dispatch |
| L040 | 2026-10-22 | AI 边界收口 | `ai.chat` 拆成包入口+prompts/runtime/settings；线程安全 Scheduler、只读 ConfigPort、移除 SettingsPort；聊天窗背景/强调色/跟随/置顶设置与实时预览；截图历史明确不落盘。 | package entrypoint、SchedulerBridge、ConfigPort、runtime no Qt、apply_appearance、follow pet、trusted settings UI |
| L041 | 2026-10-22 | 截图灰屏 + 思考/联网 | 冻结帧强制 QImage/DPR=1（QPixmap 导致 drawImage 崩溃=灰屏）；thinking/reasoning_effort、思维链面板与回显；联网 planner（web_search/fetch_url）、四引擎、搜索 Key 只进钥匙串。 | grab_screen_image、QPixmap、reasoning_content、research、websearch、thinking、ChatPort.status |
| L042 | 2026-10-22 | 截图四动作 + 快速对话 | 动作条补齐提取文字/翻译/问问肥鱼/复制图像；OCR 归 `tool.ocr`（本地 rapidocr 优先、AI 兜底）；`on_action` 按 priority 回退；点桌宠气泡开快速对话并与完整窗共用会话。 | RegionPick、on_action、priority、tool.ocr、rapidocr、QuickChatPort、bubble.clicked |
| L043 | 2026-10-22 | 动作条对比度 | 显式深色按钮文字/禁用灰，修深色主题下浅条白字看不清；像素级回归 + 重建安装。 | QSS、ButtonText、对比度、screen-selection-bar |
| L044 | 2026-10-22 | AI 模块分布盘点 | core/mod 代码表、core 里没有的业务、启动/传输/窗口/OCR 实测占用与四项已知耦合；纯文档批次。 | AI 模块、core 占用、7.1MB、145MB、ChatTruncated、ARCHITECTURE 23 |
| L045 | 2026-10-22 | P4-a 取数/天气/文件解读 | 新增 `HttpPort`（按请求路由、共享 deadline、4MB 上限）与 `tool.weather`、`tool.file-reader` 两个可导入 mod；安装器两条 unchecked 任务；`files.read` 能力。 | HttpPort、fetch_url、prefer_direct、retry_statuses、tool.weather、open-meteo、tool.file-reader、on_drop、files.read |
| L046 | 2026-10-22 | P4-b 语音/音乐/循环 | Core 新增 `SpeechPort`（edge/豆包/MiMo/SAPI + 缓存/预检/重试/钥匙串）与 `play_animation(loop)`/`release_loop()`；`voice.chime`、`media.music` 重写为 1.1.0（歌词两源、SMTC、唱跳）。 | SpeechPort、edge-tts、SAPI、cache、preflight、voice.chime、media.music、lyrics、SMTC、loop、release_loop |
| L047 | 2026-10-23 | P4-b2 分组/卸载/气泡/音乐识别 | 右键「扩展」按 mod 分组、mod 设置页 H2/H3；`.trusted` 包可卸载（清单删除、保留未知文件与个人数据、草稿保护）；气泡 248→360 列宽 + 分页/页码/滚轮 + 副标题；音乐只识别已配置播放器、设置页切歌、气泡「我在唱《…》」。 | H2/H3、owner 分组、remove_at、install.json、trusted、bubble paginate、column_for_text、subtitle、music_filter、allowed_app_ids |
| L048 | 2026-10-23 | P4-b2.1 菜单/设置/气泡修正 | 扩展 hub 不再平铺 children、按 allowed 分组；`migrate_p10_menu` 把 links/快捷启动/网络/内存/免打扰搬回模板位置；expand 设置行改纵向；气泡改 `wordWrap=False` + 显式固定宽高，短句不再折行/裁切。 | extensions_hub、allowed、migrate_p10、p10、settingTextBlock、wordWrap、setFixedSize、heightForWidth、孤行 |
| L049 | 2026-10-23 | 设置窗口标题栏按钮 | `SettingsDialog` 补 `WindowMinMaxButtonsHint`，标题栏出现最小化/最大化；非模态与保存/取消语义不变。 | WindowMinMaxButtonsHint、showMinimized、showMaximized、settingsDialog |
| L050 | 2026-10-23 | P4-c1 窗口抓屏 + 主动识屏 | 前台窗口 hwnd/rect、`capture_window()`、dHash；`ai.chat` 8 s 看门狗（白名单/停留/限额/去重）、12 个 `ai_proactive_*` 全局键、菜单勾选项 + 设置分节；只冒气泡不唤窗。 | foreground_window、capture_foreground、dh_hash、image_hash、ProactiveWatcher、ProactiveLimiter、ai_proactive_*、ConfigPort.set、idle_seconds、ai.chat:proactive、GDI BitBlt、sample_foreground、SAC 4551 |

| L051 | 2026-10-23 | DPI 适配：模型图封顶/图标缩略图 | 新增 `VISION_MAX_EDGE` 与 `ScreenPort.shrink_for_vision()`（物理像素封顶 1024），AI 四处送图统一走它；菜单图标/动画缩略图按 `screen_dpr()` 物理绘制；SPEC §27 固化「逻辑 vs 物理」口径。 | DPI、devicePixelRatio、shrink_for_vision、VISION_MAX_EDGE、physical_side、availableSizes、缩略图、逻辑像素、物理像素 |
| L052 | 2026-10-23 | P4-c2 Agent 联动 | `ai.agent` 只读联动扩展：DSH 桥目录 + `agent-events/*.jsonl` + 自定义文件，六态 → 动作池/过程气泡/完成确认/音效；Core 加 `data_root()`/`visible()`/`animations()` 三条接缝与 13 个 `ai_agent_*` 键。 | ai.agent、Agent link、ByteTailer、GlobTailer、LinkEngine、六态、data_root、visible、animations、ai_agent_*、mod_agent |
| L053 | 2026-10-23 | P5-a1 灵动岛 v1 | 顶部胶囊 + CPU/内存/网络段 + 告警色 + 展开卡片 + 13 个 `island_*` 键；契约/布局零 Qt、采样 1 Hz、宽度只由模板驱动。 | 灵动岛、island、segments、layout、plan_info_row、+N chip、sysmon、netmon、island_metrics、dynamic_island、状态点 |

| L054 | 2026-10-24 | 已复现缺陷收口 | Python3.11清理、Qt菜单父子/刷新释放、非阻塞世代采样、折叠采样与Agent停止重启。 | onerror、QMenu、SamplingLoop、cancel、island、Agent |
| L055 | 2026-10-24 | 后台资源与逐域修复 | HTTP关闭、Speech线程归属、天气/文件/音乐/AI迟到结果和取消、proactive身份、MSG ABI。 | close、scheduler、generation、vision、SMTC、MSG |
| L056 | 2026-10-24 | 质量证据与阶段校正 | 五域审查、亮暗菜单回归、性能与源码实机、整仓失败归属；不宣布全绿/不进入分发。 | PR报告、性能、125%DPI、全量缺口、6签、8节日 |

| L057 | 2026-10-24 | P4-c3 A质量门禁 | 隔离环境、设置原生退出/菜单/Pillow根因修复；整仓9716passed正常退出、三遍高负载与本批实机证据；B–E尚未实施。 | Python3.11、DeferredDelete、QMenu、全量、性能、原生退出 |

| L058 | 2026-10-24 | P4-c3 B通用端口 | slot交付、DND汇总、单语音队列/实际播放完成及生命周期取消；整仓9729passed、源码Windows与高负载验证通过。 | speech、on_finished、notification、quiet、generation |

| L059 | 2026-10-24 | P4-c3 C | 待办调度、slot持久化与安全迁移，关联95passed，最终联合证据见L061 | todo、宽限、去重、迁移 |

| L060 | 2026-10-24 | P4-c3 D | 节日历法与生日调度、默认关闭和让位规则，关联126passed；联合验收见L061 | festival、生日、农历、去重 |


| L061 | 2026-10-24 | P4-c3 E | 48签/真实结束揭签/有界预热、chime让位；整仓9837passed正常退出、三遍高负载与实机/性能通过 | divination、48、on_finished、迁移、生命周期、性能 |

| L062 | 2026-10-24 | 分发详细交接与提交 | T00–T09、三worker写集与安全/验收边界；主交付 `b77d4436`，复验见交接报告 | handoff、分发、计划、多智能体、提交 |

| L063 | 2026-10-24 | 动画画质评估计划 | 同源素材/DPR/Q70证据、T00–T06串行步骤与停止门；仅文档落盘，产品未改 | 动画、DPR、Q70、小小桌宠、计划、未实施 |

| L064 | 2026-10-24 | 分发计划本机环境校正 | 路径/pwsh/venv(3.12.10)/PyInstaller/rapidocr 事实按本机重写，T00/T08 口径同步；文档批，整仓复跑 | 分发计划、环境、3.12、PyInstaller、rapidocr、全仓 |

| L065 | 2026-10-24 | P4-c3-D1/T01 契约冻结 | 预算/传输/来源三契约、fetch_artifact 签名、origin 剔除包内 .trusted；11+63 测试与 ruff 通过，解包预算待 T03 | 分发、ArchiveLimits、TransferSpec、PackageOrigin、trusted、契约 |

| L066 | 2026-10-24 | P4-c3-D1/T02+T03+T05 | 逐跳传输/解包预算/可复现构建器 三 worker 并行；46+62 测试、ruff、4 包构建与 verify 4/4；新增 allowed_hosts | 传输、Content-Range、416、预算、构建器、可复现、allowed_hosts |

| L067 | 2026-10-24 | P4-c3-D1/T04 | 市场安装接 fetch_artifact + limits、能力/api/core 四类交叉校验、锁失败回滚、回环 http 契约；1738 passed | 授权、verify_manifest、事务、回滚、allow_loopback_http |

| L068 | 2026-10-24 | P4-c3-D1/T06 | 根索引（blocked）+ file: 索引/artifact + 市场页销毁持有线程；22 passed，file: 从 42s 降到 0.67s | 根索引、file://、dispose、QThread、nofallback |

| L069 | 2026-10-24 | P4-c3-D1/T07（D1 收口） | 真实 ZIP + file: 索引的授权/安装/加载/升级/回滚/数据保真；5 passed，60 循环资源无残留 | 端到端、FeatureManager、回滚、SHA、资源循环 |

| L070 | 2026-10-24 | D2/T08 冻结包 | `-OutputRoot`/`-PythonPath` + iss 源目录覆盖（修「打旧包」）、开发证书签名、冻结包自检与四包安装；D1 验收说明 | 打包、签名、Inno、SAC、冻结包、验收说明 |

| L071 | 2026-10-24 | D2/T09 收口 | before/after 无回退、整仓 9941 passed、安装器四组合矩阵、发布手册；未发布 | 性能对照、整仓、安装器、发布准备 |
| L072 | 2026-10-25 | 市场生命周期与授权修复 | 应用级市场任务 registry、可恢复下载、feature 解包预算、file 授权、结构化回滚、candidate/published 索引状态；90 passed | QThread、resume、archive limits、file://、rollback、candidate |
| L073 | 2026-10-25 | WorkerHost 与 DPR 渲染收口 | worker 握手/心跳/取消/代次拒收，帧按屏 DPR 使用物理像素并保留镜像；5 passed | worker、generation、heartbeat、DPR、frame_pixmap |
| L074 | 2026-10-25 | 重构收尾状态与交付证据 | candidate/published 文档边界、市场/Worker/DPR 收口范围、最终门禁待补原始输出 | 交付、parity、handoff、验收边界 |

| L075 | 2026-10-25 | 运行时迁移与 Worker 收口 | 迁移状态/诊断、session/todo schema、Worker 有界退出和非法消息拒收；新增 156 行回归 | migration、schema、Worker、shutdown |
| L076 | 2026-10-25 | 角色导入与媒体生命周期 | ZIP 安全导入、点击按下/释放 token、彩蛋头像/提示、关闭音频取消 | character、ZIP、click sound、easter egg |
| L077 | 2026-10-25 | parity 设置与动画入口 | ZIP 设置入口、余额异步查询、彩蛋设置契约、GraphType 懒加载菜单 | settings、balance、GraphType、menu |
| L078 | 2026-10-25 | 重构收尾文档与 petcore-only 最终门禁 | 运行时/媒体/parity 状态、最终报告、交接断点；petcore 1479 passed，专项门禁 302 passed，Ruff 通过 | 交付、petcore-only、报告、handoff、缺口 |

| L079 | 2026-10-25 | 候选包构建交接与弱模型任务说明 | PyInstaller/Inno Setup、隔离验收、SHA 证据、停止条件与 petcore-only 门禁；不上传 Release | 候选包、安装器、交接、证据 |
| L080 | 2026-10-25 | petcore 摸头互动 | 头部命中、连续往返判定、可配置单次动画池、设置契约与回归证据；1490 passed；实现提交 `2a5f80e9` | head_pat、head_box、InteractionPage、动画池、生命周期 |
| L081 | 2026-10-25 | P5 收口 | 灵动岛、余额、菜单/设置几何、性能治理和 Core 更新服务已实现，petcore-only 门禁通过，冻结包与 GPU/FPS 实机留缺口。 实现提交 `ce8c67fb`。 | island、balance、UI、performance、update、petcore-only |

| L082 | 2026-10-25 | P5 更新取消与可选探针收尾 | 更新下载中/取消状态和 generation 拒收，GPU/FPS 可选 snapshot 接入；Ruff、聚焦 121、CPU 压力 3×121、petcore 1513 通过；实机/冻结包仍留缺口。 实现提交 `ce8c67fb`。 | update、cancel、GPU、FPS、island、petcore-only |
| L083 | 2026-10-26 | P5 远端交付 | 实现 `ce8c67fb` 已推送目标分支；提交前 Ruff、petcore 1513、文档/架构 306 通过，回填 SHA 与验收边界。 | Git、push、petcore-only、交付 |
| L084 | 2026-10-26 | P5 硬伤修复 | 余额投递改走 QtScheduler、cancel 锁外取消、两个菜单项落模板、避让用 body_rect 且不落盘、更新取消/侧车摘要/安装门禁、段 unsupported 不占位、性能计数出口；1522 passed。 | balance、deadlock、menu、island、update、performance |
| L085 | 2026-10-26 | 旧数据全量迁移 | `petcore/migration/` 七域（配置/slot/活跃集合/会话/待办/API/凭据）+ 标记幂等 + dry-run + 回滚 + `petcore migrate` + `--check` 诊断；迁移族 41 passed。 | migration、marker、rollback、sessions、todos、api、keyring |
| L086 | 2026-10-26 | GPU/FPS 真探针 | PDH 读数器与 DXGI 名字、PresentMon 单会话与 1 秒事件窗、一次性 UAC 授权、岛探针 hub 与按需启停、打包随附 PresentMon；本机 GPU 真读数，FPS 权限受限；1612 passed。 | GPU、PDH、FPS、PresentMon、probes、packaging |
| L087 | 2026-10-26 | petcore 全量代码审计（只读） | 九域并行深读 + 红队证伪，28 条发现（P0×1/P1×9/P2×12/P3×6）：本地导入 `.trusted` 绕过授权、rollback 非回滚、Config 丢未登记键、旧键 41/159 静默丢失、代理兜底空转、reload 跑旧代码、SSE 断流当成功、岛展开致探针 1Hz 振荡、API 页按钮不可达、打包收束失效；红队推翻 1 条、降级 6 条。 | audit、security、migration、config、http、reload、island、settings、packaging |
| L088 | 2026-10-26 | 安全与授权（审计修复） | 授信=位置+标记（导入剥 `.trusted`）、更新安装回查清单、`file://`/内网拦截与重定向剥头、压缩包 ADS/保留名/大小写重名。 | security、trust、update、redirect、zip |
| L089 | 2026-10-26 | 配置与迁移完整性（审计修复） | config `extra` 区块（未知键可存、密钥值拒绝）、补 41 条同名旧键并记 dropped、`--check` 只读、坏配置留档、回滚留 `.pre-rollback` 且失败保标记、completed 判据收紧、待办历史改 list[str]。 | config、extra、migration、rollback、dropped |
| L090 | 2026-10-26 | 网络与对话正确性（审计修复） | `urlopen` 每轮重建请求、Retry-After 不换路、新增 tls 分类、`Body.truncated` 拒半截音频、SSE `incomplete/end_reason` 与错误帧、检索 45s 预算、取消打断阻塞读、余额单飞、兜底音色缓存键。 | http、sse、tts、balance、cancel |
| L091 | 2026-10-26 | 运行时卫生（审计修复） | 重载前 detach + 清子模块、`SystemExit` 转诊断、`cancel_owner` 真实现、`on_tick` 返回注销函数。 | reload、mods、scheduler、uninstall |
| L092 | 2026-10-26 | UI 可达性与采样口径（审计修复） | 岛卡片态不停采且卡片宽不再棘轮、设置页横向滚动、互动页差异写入、菜单编排不自行落盘、搜索含按钮/下拉、覆盖表修正、探针每拍调和重试。 | island、probes、settings、search、coverage |
| L093 | 2026-10-26 | 结构守卫与构建门（审计修复） | 守卫解析相对 import + 三组新红线、枚举下沉 contracts、`-OutputRoot` 收束与 `-DryRun`、`--check --strict` 构建门、presentmon 前置校验、capabilities 读出口。 | architecture、contracts、build、strict |
| L094 | 2026-10-26 | 画质与动画（审计修复） | 命中与绘制互逆、冷 meta 墙钟推进 + 看门狗、壁纸按 DPR、`load_pixmap` 按需解码、portable 根/空 root/实例缓存目录。 | hit-test、move、dpr、images、paths |
| L095 | 2026-10-26 | 点击显示余额验收与构建冒烟等待修复 | 余额链路本就在 P5 实现（配置键→设置页→点击→单飞→气泡/岛），补 4 例点击回归；修构建冒烟对 -Windowed exe 不等待（& $exe 52ms 返回）导致读旧/缺报告的问题，改 Start-Process -Wait 并加新例。 | click_show_balance、balance、Start-Process、build gate、setup |
| L096 | 2026-10-26 | 图标槽位与灵动岛停靠/动效移植 | 菜单/侧栏图标收到 18px 槽位（设计稿缩放 + 笔宽补偿），动画缩略图裁 alpha 包围盒后适配槽位；修灵动岛拖不动（QWidget 无 startDragDistance）、移植 40px 贴边停靠/16px 细条/悬停滑出/180ms 几何动画/悬停缩放/事件果冻，细条停采。 | icons、thumbnail、island、dock、GeoAnimation |
| L097 | 2026-10-26 | 图标重量与菜单/侧栏几何对齐 | 笔画改回随画布缩放（18px ≈0.8px、地板 0.75px）；墨量 settings 120→64；菜单行高 32→24、`icon-size: 18px`、item `3px 29px 3px 13px`；侧栏行高 34、图标按 16 绘制；缩略图填充率 1.04；新增墨量/行高回归。 | icons、stroke、menu、sidebar、thumbnail、QSS |
| L098 | 2026-10-26 | 外观页内分页、点击查看余额与峰谷提示 | 外观页切四页（大小与外观/灵动岛/文字与快捷键/屏幕与位置）；点击查看余额搬到「点击与音效 → 余额提示」；新增 `petcore/account/pricing.py`（档位/下一档位/措辞/标签/颜色/HTML 转义）；4 个全局峰谷键；余额气泡副标题接线。 | appearance、tabs、click_show_balance、pricing、peak、tier、subtitle |
| L099 | 2026-10-26 | 灵动岛五项视觉动效收尾 | 五态状态点（含 4s 完成瞬态与感叹矢量）、工作态声纳环、回复后 5s 呼吸、130ms 内容淡化 + 内容位图缓存、三层投影/sheen/软陶 bevel/glass 渐变/竖线渐变/头标内环/单位 α；chat/截图/显隐/余额四处真实状态来源。 | island、dot、sonar、breathe、fade、cache、shadow、sheen、bevel |
| L100 | 2026-10-26 | 本轮文档、门禁、打包与提交 | SPEC/AGENTS/BACKLOG/INDEX 同步；三份 PR 报告；`.gitignore` 补 `rel-*/`；全量门禁、构建签名安装器与推送。 | docs、spec、agents、backlog、build、gitignore、release |
| L101 | 2026-10-26 | 菜单图标 DPR 修复与灵动岛去头标 | 图标 DPR 只乘一次（修 150% 下字形放大并裁掉右下角）、勾选标记挪行尾让勾选项恢复图标、子菜单图标回退链与 8 枚缺失字形、截图提问/主动识屏换 distinct 图标；灵动岛删头标与 island_show_icon、新增默认关闭的 island_show_messages。 | icons、dpr、menu、check-layer、tray-menu、submenu-icon、island、header-dot、messages |
| L102 | 2026-10-26 | 点击余额与点击台词的先后顺序 | `click_show_balance` 时余额气泡先冒，点击台词排队到 `SpeechBubble.closed` 之后再通知（连点合并、9s 兜底、缓存同步路径单独识别）；宿主在余额结果展示后调 `notify_click_balance_presented()`。 | click-balance、click-talk、bubble、closed、queue |
| L103 | 2026-10-26 | 灵动岛碰撞回归 + C 盘剩余段 | 岛墙挂 `_clamp_position` 同步钳制 + 抛掷反射 + 事件驱动拍飞（闸门/岛速采样照桥）；撞岛反馈单闸 0.25s；落岛当落地；新增默认开的 `island_collision` 与默认关的 `disk` 段（碰撞层 0 定时器 0 线程；磁盘段 5s 一拍、一条按需线程）。 | island、collision、stadium、throw-reflect、island-speed、bump、disk、diskmon |
| L104 | 2026-10-26 | 设置「扩展管理」两轴弹性 | 导航宽随字号/内容弹性（下限恒 190、上限 260×字号系数）、浏览器吃满窗口高度（下限 420）、本页内容不再封顶 860，其它页仍 860；导航字号与行高同源（13→34/32、18→39/37）；`reflow()` 钩子让字号热切换不必重建对话框。 | extensions、geometry、nav-width、fill-height、font-scale、reflow、qss |
| L105 | 2026-10-26 | 音乐识别重写：三源 + 状态机 + 歌词打分 | SMTC + WASAPI 音频会话 + 播放器窗口标题三源判定；修 8 个老缺陷（抖动清歌词、唱歌永久放弃、取词拉黑、切宠残留、无令牌、纯音乐先唱、say 失败推进、inflight 卡死）；歌词候选四维加权 + lrclib + 查询词清洗；设置页识别诊断 + `scripts/music_probe.py`；新键 `music_title_format`。 | music、smtc、wasapi、audio-session、window-title、recognizer、sampling、diagnostics、lyrics-score、lrclib、music_title_format |
| L106 | 2026-10-27 | 语音全链路 + champion 彩蛋 + 关于页致谢/签名 | 新增「语音」页与本地 HTTP TTS provider（OpenAI 兼容/通用 JSON、强制直连、缓存键含 endpoint/model）、自语/点击台词语音与 8% 多气泡彩蛋、关于页六区致谢（作者/贡献者/特别鸣谢/issue·PR/粉丝分页搜索/唯一签名）、夸克分享地址；B 站粉丝快照已抓（3948 位）。 | speech、local-tts、voice-page、self-talk、champion、credits、fans、signature、bilibili、github、cookie、keyring |
| L107 | 2026-10-27 | Smart App Control 拦截 setup/卸载器：安装时签 unins000.exe | 定性为 SAC（`VerifiedAndReputablePolicyState=1`）拦下安装时生成、从未签名的 `unins000.exe`（CodeIntegrity 3077/3118，Defender 0 检出）；Inno 加 `SignTool`+`SignedUninstaller`，构建脚本传 `/Sdevsign`/`/DSignUninstaller`，新增可复用的单文件签名脚本与测试机装证书脚本；实测装/跑/卸全通过、3077 增量 0；不关闭 SAC。 | packaging、inno、signtool、smart-app-control、uninstaller、authenticode、build_petcore |
| L108 | 2026-10-27 | AI 三项改为扩展注册项 + 气泡层级跟随桌宠 | AI 对话/看看屏幕/截图提问 从 core 写死项改成 ai.chat 的 menu contribution（模板与兜底布局改 `ai.chat:*`、新增 `migrate_p11_menu`、菜单命令带子宠 slot）；气泡改为桌宠窗口的从属窗口、右键菜单走 `ui.menu.show_context_menu` 同层；扩展详情新增「来源」；安装器扩展勾选加 5 条 opt-in 门禁；清掉用户目录 4 个旧扩展副本。 | menu、registration、ai.chat、menu_layout、migration、bubble、z-order、installer、opt-in、mods |
| L109 | 2026-10-27 | 新增《petcore 扩展制作指南》（动手向） | 新建 `docs/PETCORE-MOD-DEVELOPMENT.md`：三类产物边界、四处落位（仓库/数据目录/安装目录/--mods-dir 及 feature disabled 判据）、最小可运行骨架（代码由脚本从文档抽出实测：validate→install→加载→菜单→设置页）、菜单与设置页真实接线键、端口选型与线程铁律、本地闭环与排错表、ZIP/安装器分发、角色包三条导入路径与不支持项、内容块未接线提醒；INDEX 登记并互链四份文档。 | docs、mod、feature、character-pack、pack-character、ports、settings-page、install、threading |
| L110 | 2026-10-27 | 新增 tool.ai-browser（AI 站白名单浏览器）+ 接口文档探针 | 8 站白名单（地址栏/主框架/站点按钮同源）、内嵌 QWebEngineView 窗口 + 命名 profile、无内核时降级 Edge `--app`/系统浏览器、设置页显示内核档位；真机实测首屏 2.2–4.9s、进程树 +337MB 且关窗不释放；文档与实机的五处差异写进报告。 | mod、ai-browser、webengine、allowlist、edge-app、fallback、host-capability、docs-gap |
| L111 | 2026-10-28 | 联网检索不再污染进程路由 + 断流保留半条回答 | `urlopen(pollute=False)` 让搜索/读页只做单请求路由（不再把「直连成功」钉成进程结论）、planner 改用 ≤20s 网络预算、读流已有增量时返回 `incomplete/interrupted` 半条结果、mod 失败分支用 `done` 保住已生成正文。 | websearch、urlopen、pollute、force-direct、proxy、planner、interrupted、partial、network |
| L112 | 2026-10-28 | 图片彩蛋支持 GIF 动图（气泡 + 弹窗） | 新增 `AnimatedImage`（QMovie 帧按 `逻辑×dpr` 解码、绘制前写回 DPR）与 `is_animated/logical_size_for`；彩蛋气泡与 `window` 弹窗两条路径都支持动图，静态图路径不变；收起/隐藏即停播。 | gif、qmovie、animated-image、dpr、easter-egg、bubble、images |
| L113 | 2026-10-28 | API 页出厂预填 DeepSeek + 开放平台跳转 | 新建服务草稿预填名称/Base URL/Chat Path/模型/视觉模型/余额协议（与主分支同值），小白只填 Key；新增「API 申请」行（只读 URL + 打开默认浏览器按钮）；新增 `ui/external_links.py` 统一外链常量。 | api-settings、deepseek、defaults、external-links、qdesktopservices、keyring |
| L114 | 2026-10-28 | 常规页新增两个素材包外链模块 | 「数据」卡片在「角色资源包」后追加「完整角色素材包」「高清完整角色素材包」两行，各两枚横排按钮（GitHub 下载 / 夸克网盘）；纯外链、不新增配置键、不改 coverage。 | settings、general、character-packs、github、quark、external-links、search |
| L115 | 2026-10-28 | 气泡/桌宠/右键菜单层级修复 | 非置顶时 `show()` 也会抬高 owner 链 → 新增 `_present()`（Win32 `SetWindowPos` 复位上邻居）、菜单会话 `menu_session()` 抑制桌宠与气泡 raise；保持气泡为桌宠 owned window。 | z-order、raise、owned-window、menu-session、setwindowpos、hwndprev、always-on-top |
| L116 | 2026-10-28 | 全屏自动隐藏（搬主分支） | 新增 `platform/fullscreen.py`（零 Qt 探测：整屏几何 + 无标题栏/置顶、QUNS 3/4、非 Windows 报不支持、自排除）+ `ui/fullscreen_hide.py`（唯一 1Hz 状态机：只隐藏当时可见的、离开只恢复自动隐藏的、用户手操优先、关闭即停表）+ 全局键 `auto_hide_fullscreen`（默认 True）+ 常规页一行。 | fullscreen、auto-hide、quns、foreground、timer、settings、global-key |
| L117 | 2026-10-28 | 音乐三修 + 展示会话闸门 | 唱歌循环被核心清掉后按 2^n 退避补播（丢租约不发 release）、歌词/唱歌持有 `presentation` 会话让自语气泡（及朗读）不再打断、单曲循环按进度回退/曲长回绕/暂停边沿重开一圈且复用缓存歌词；新增 `ui/presentation_gate.py` 与 `PresentationPort` 增量面。 | music、singing-rearm、loop-lease、presentation-gate、scene、lyrics、single-track-loop、self-talk |
| L118 | 2026-10-28 | 角色重命名（别名） | 全局键 `character_aliases`（≤24 字符，空名回默认）+ `_display_spec()` 统一显示名；右键「切换角色」子菜单末尾与常规页「角色」行两个入口，共用 `ui/rename_dialog.py`；不改菜单模板/coverage。 | character-alias、rename、display-name、settings、menu、global-key |
| L119 | 2026-10-28 | 清单收 `summary`/`summary_zh` + 首次未签名安装包 | `KNOWN_FIELDS` 补 `summary`/`summary_zh`（市场索引用同一名字；第三方清单写了会被当成 unknown field 警告，把 `--check --strict` 构建门顶红，实测命中用户目录里的 `dsh.channel`）；用 `build_petcore.ps1 -Clean -Installer -OutputRoot dist-unsigned-2026-10-28` 出了 275 MB 未签名 setup（NotSigned，SAC=0 下可启动、打包体 `--check --strict` 退出码 0）。 | manifest、summary_zh、unknown-field、strict-check、build、installer、unsigned、sac |
| L120 | 2026-10-28 | 联网失败不再谎报「网络不可达」+ 路由污染面清零 | `ai.chat` 四类失败改走 `_failure_reason()`（无 `.reason` → 新分类 `internal`，只打一条 `type/reason/service/cause` 日志；发请求前先 `_require_service()`）；真机探针证明启动窗口内没有任何请求会碰 `_force_direct`；顺手把 market/update 的 `urlopen` 改成 `pollute=False` 并加源码守卫（只有 API 主机可钉路由）。 | ai.chat、error-classification、internal、network、force-direct、pollute、log、market、update |
| L121 | 2026-10-28 | 音乐暂停：立即停唱 + 暂停期间不取词不报错 | `_silence_limit()` 对 `paused` 返回 0（宽限只留给 absent）；暂停分支不再 `_begin_track`，同名降级身份记别名；取词失败只在播放中冒泡、暂停窗内退配额；设置页 hint 同步「暂停立即停唱」。 | music、pause、grace、lyrics、track-alias、quota、silence-limit |
| L122 | 2026-10-29 | 对话传输瞬时失败自动重试一次 | `_Progress` + `_stream_once()`：只在「正文/思维链都还没吐」且分类 `network`/`tls` 时重发一次并提示「网络抖动，正在重试…」；`_open_response()` 共用打开阶段重试；`_force_direct` 加 300s TTL；对话超时改取 `api.json`；`ai.chat` 的 reason 文案补全中文。 | network、retry、tls、force-direct、ttl、timeout、api.json、reason-text |
| L123 | 2026-10-29 | 音乐暂停：同源窗口会话不再翻盘 + 收气泡 | SMTC 暂停时窗口源只认**另一台**播放器；新增 `PresentationPort.hide(owner)`（只收自己的）与 `PetWindow.hide_bubble()`，播放→暂停的边沿立刻收掉最后一句。 | music、pause、window-source、same-exe、hide、presentation-gate、bubble |
| L124 | 2026-10-29 | 移植重置本宠/重置全局按钮 | 新 `petcore/settings_reset.py` 按键作用域重置（全局键 vs 本宠键；保 `active_pets`/`positions` 与本宠身份位置；失败回滚）；设置侧栏底部两枚按钮 + 确认框；重置后直接关闭，跳过 `_commit` 与快照回滚。 | reset、settings、scoped-config、global-keys、identity、sidebar、rollback |
| L125 | 2026-10-29 | 点击/自语的语音出声 | `SpeechResult.volume` 携带合成时的有效音量，`CoreSpeechPort._play` 不再把 `SpeechRequest.volume=None` 交给 `float()`；两个内置 feature 的 `speak()` 带 `on_error` 记 `reason`。 | speech、tts、volume、playback、click-talk、self-talk、silent-failure |
| L126 | 2026-10-29 | 桌宠身份上限 16 → 99 + 碰撞粗筛 | `config.MAX_PETS = 99` 作为单一真值（`_pets()`、旧 slot 迁移、`PetManager`、设置页共用）；`rects_may_touch()` 在 `collide()` 入口做轴对齐粗筛，`PetManager` 按拍缓存身体框——99 只的碰撞拍从 28.4ms 降到 1.2ms。 | max-pets、identity、collision、broad-phase、rect-cache、multi-pet、settings |
| L127 | 2026-10-29 | 语音首次 import 串行化 + 测试禁真合成 | `_EDGE_IMPORT_LOCK` 串行化 edge-tts 的惰性 import；`conftest` 加**会话级** autouse 桩把 `net.tts.synthesize` 变成立刻抛 `network`（并压掉重试间隔）——全量套件里多线程首次 import 触发的 Windows 原生崩溃不再出现。 | crash、access-violation、ssl、import-lock、conftest、speech、test-hygiene |
| L128 | 2026-10-29 | 联网检索失败一律退回纯 API 回答 | `stream_chat()` 的 `research()` 与 `inject_search_context()` 各包一层降级：失败只发状态行（「联网检索不可用，将直接回答」/「联网资料无法并入提问」）并照常用**原始会话**发正式请求；异常只记类型。 | web-search、degrade、plain-answer、research、resilience、chat |

| L129 | 2026-10-29 | 探针 churn 收口 + 岛折叠振荡 | 岛 stop/hide/set_visible 当场交空集；停采推定宽占位（不缩行）；FPS 记 target_gone、set_target 同 pid 幂等、MIN_SESSION_SECONDS=3/去抖 2s；进程级一次 logman 残留会话清扫；hub.shutdown(1s) 有界等待。 | probe、fps、etw、logman、island、fold-oscillation、churn、shutdown |
| L130 | 2026-10-29 | 音乐取词单飞 + 身份稳定 + 负缓存 | 唯一常驻 `lyric-fetch` 线程（单槽队列/取消在飞/stop 有界 join）；播放分支同名降级身份记别名；失败按歌名 60s 负缓存；暂停窗口枚举 2s、SMTC 管理器/会话列表按线程缓存；`music_enabled=false` 不唤醒采样。 | music、lyrics、thread、cancel、negative-cache、identity、smtc、sampling |
| L131 | 2026-10-29 | DSH 联动动画不再每 2 秒重启 | `animation_state()` 判断上次请求仍在播就不重发；`AGENT_ANIMATION_MIN_SECONDS=8` 地板；`_requested_loop` 才允许 release_loop，一次性动作不误清别人的循环。 | agent-link、dsh、animation、restart、ffmpeg、churn、loop-lease |
| L132 | 2026-10-29 | 全屏连拍确认 + 任务管理器排除 | `confirm_polls=2` 连拍确认才 hide/show；`taskmgr.exe` 不算全屏应用；20 拍交替从 21 次 set_visible 降到 1 次。 | fullscreen、flap、confirm-polls、taskmgr、hide、quns |
| L133 | 2026-10-29 | 对话 5xx 换路 + 钉直连可撤销 + 联网失败说明 | `urlopen` 对 500/502/503/504 换路、`DEFAULT_DIRECT_PIN_SECONDS=45` 且钉住失败回代理；流式 3 次路由计划（默认→只直连→只代理）；`ResearchOutcome.failed` 时 system 提示联网工具暂不可用、不触发 chat.error。 | chat、http、proxy、502、force-direct、retry、web-search、fallback |
| L134 | 2026-10-29 | 仅左键穿透/右键交互 + 可调 Q 弹 + 帧/碰撞/锁屏 | Windows 穿透只放左键（松手 SendInput 转发、左键长按拖动、右键单击反馈/长按菜单）；`click_squash_bounces/strength/ms` 三键；渲染去每帧中间 pixmap；碰撞表单宠停表；锁屏/睡眠停播。 | passthrough、mouse、click-through、right-click、q-squash、elasticity、render、collision-timer、session-lock |
| L135 | 2026-10-29 | 帧表节拍回到 PreciseTimer | `create_frame_clip` 去掉 Coarse（Windows 15.625ms 颗粒把它量化成 31ms → 2x 只有 32fps）；实测 Precise 1x 23.84fps / 2x 47.62fps。 | animation、pacing、frameseq、timer、coarse、precise、2x-speed |
| L136 | 2026-10-29 | SMTC 硬超时降级 + peak 判据 | `SmtcReader`（专用线程 + 0.5s 硬超时 + 30s 降级窗 + 自愈）；退化不走 ERROR、改判窗口源；`poll()` 在飞看门狗 + `_collect` 异常兜底；同播放器 paused 用 peak 区分"真在播/残留 Active"。 | music、smtc、timeout、degraded、watchdog、peak、recognition、self-heal |
| L137 | 2026-10-30 | 用户反馈八组需求 | 动画策略/聊天语义/字体人设/语音ASR/API预设/DSH通道/长期记忆；新增 animation_policy、dsh-pet-channel、memory 等 | animation-policy、semantic-animation、font、persona、asr、opencode、dsh、memory |
| L138 | 2026-10-31 | 安装包构建与实机启动（0.2.0） | 305 MB setup + 633 MB onedir；`--check --strict` 全绿；打包 exe 启动后可见窗口 461×259、日志无报错、首启播种 DeepSeek+opencode | packaging、installer、smoke、check-strict、first-run、seed、sha256 |
| L139 | 2026-10-31 | 彩蛋头像提示文案跟随随机抽图 | `指定头像` 行 hint 从「回退首张」改成「随机抽一张」，与新 `selected_image()` 的 `rng.choice` 一致；66 passed | easter-egg、settings、hint、stale-text、rng |
| L140 | 2026-10-31 | 聊天语义动作词表补齐 + 生气误命中 | `happy/greet/thanks/surprise` 补随包素材用词（雀跃/宅舞/礼仪/被吓一跳），`angry` 去掉歧义「哼」，`music` 加「唱首歌」；用 89 个真实素材名逐条实测，12 条规则全部可落 | semantic-animation、keyword、pack-vocabulary、angry、regression |
| L141 | 2026-10-31 | 反馈批次 2：聊天/语音/直播/搜索/DSH/人格/会话/自语 | 聊天输入区不再撑高 + 拼音隐藏 placeholder；音频输出/麦克风设备；色键直播窗 + 捕获自检；设置搜索树/下拉/mod；DSH 单连接审批状态机 + 通道超时；ASR partial；人格卡；会话分节/归档/三点菜单；AI 助手二级菜单；每日一句/连说 | chat、composer、ime、audio-device、live、keycolor、capture-probe、settings-search、dsh、asr-partial、persona-store、session-archive、menu-hub、self-talk-daily |
| L142 | 2026-10-31 | 反馈批次 2 安装包（0.2.0）构建与冒烟 | setup 305,200,979 B / SHA256 b2ae9d14…；`--check --strict` 全绿；onedir 实机启动 `dsh-pet core #0`，色键 `layered=false / bitblt=1.0`；daily.py 已随包 | packaging、installer、smoke、setup、sha256、keycolor、daily |
| L143 | 2026-10-31 | 市场分段下载（多连接 Range + 镜像竞速 + 进度条） | `net/ranged.py` 纯引擎（8 MiB 段/每段续传/装配/取消）+ `download_segmented` 206 严格校验与 200 回退单流一次 + TTFB 竞速 `rank_sources` + `market_download_connections/sources` 接线 + 设置页 QProgressBar/速度/ETA/续传/连接数/取消按钮；loopback 96 MiB 实测 9.29 → 33.26 MiB/s（3.58x），取消中位 67 ms | market、download、ranged、range、segmented、mirror-race、resume、progress-bar、cancel、sha256 |
| L144 | 2026-10-31 | 音频输出设备（core + 热插拔 + 不回退） | `AudioOutputRouter` + 全局 `audio_output_device(_name)`；点击音效/TTS/报时共用；手动设备拔掉静音、插回自动恢复；设置页「语音」顶部卡片 | audio-output、device、QMediaDevices、hot-plug、mute、headphone |
| L145 | 2026-10-31 | 每日一句 1200 句 + 每天 12 句 + 预览 | 内置池 `daily_lines.json`（1200/1200 唯一）+ 确定性 `(day,slot)` 抽取 + `daily.json` index 推进 + 圆角列表预览；`--check --strict` 少于 1000 条直接红 | self-talk、daily、pool、1200、preview、deterministic、strict |
| L146 | 2026-10-31 | 会话 schema 2 + 通道路由 + 分层记忆 | `channel/conversation_id/message meta` + v1→v2 备份迁移；侧栏 AI/DSH/QQ 三分组；`ChatPort.open_channel/ingest/register_channel`；`MemoryStore` inbox/衰减卡/预算渲染 + 旧 ai.chat 记忆导入 | session-schema、channel、dsh、qq、memory-card、inbox、migration、sidebar |
| L147 | 2026-10-31 | DSH v2 单插件合并 | bridge+channel 同进程；`/pet/sessions|new|approvals`、SSE id/since/bootId 重放、历史过滤 plugin、`context` 记忆注入、审批 argsHash + 410 expired、cancel 清队列；安装器移除旧 channel | dsh、bridge、channel、sse、replay、bootId、approval、expired、cancel |
| L148 | 2026-10-31 | QQ OneBot Beta + Webhook + 联网增强 | Core `WebhookPort`（回环/token/1MiB）；`im.qq` 入站白名单/去重/CQ、出站 send_*、AI 回复、钥匙串；联网 `search_many` + article/main 抽取 + 多引擎/正文上限设置 | qq、onebot、webhook、cq、whitelist、search-many、readability、citations |
| L149 | 2026-10-31 | 反馈批次 3 安装包（0.3.0）构建与冒烟 | setup 305,360,147 B / SHA256 0d6b52d1…；`check --strict` 全绿（daily 1200/1200）；打包 onedir `--check --strict` exit=0 + 真机窗口 `dsh-pet-core`；im.qq 默认不勾选 | packaging、installer、setup、0.3.0、sha256、smoke、im.qq |
| L150 | 2026-10-31 | DSH v2 真机联调 | 升级迁移三处（junction/ patch insert/ 旧链接）、history 只放行 source.kind=user（实测注入 10,292 字符）、审批指纹忽略 description（修无限重问）、pet_control 改标准 JSON Schema 并如实报 commands、/pet/new 清旧审批；DSH 44.7.0 真机 48 JS 测试 + 真实 UI 审批点允许不卡死 | dsh、real-machine、junction、patch-migration、history-filter、approval-fingerprint、pet_control、json-schema、freeze |
| L151 | 2026-11-01 | 聊天/DSH 视图 + 审批投递 + 网易云识别 | 审批升 Hub 级并常驻订阅（AI 视图也收得到）、SSE 不在 GUI 线程关、DSH 行宽按 viewport、工具/思考折叠、圆角透明子面、最大化真铺满、chat_dsh_mode 侧栏开关、music 有界诊断/降级窗/basename/网易云标题 | dsh、approval、persistent、sse-close、viewport-width、collapsible、rounded-corner、maximize、chat_dsh_mode、smtc、degraded、netease |
| L152 | 2026-11-01 | 聊天/DSH 稳定性 + 启动/静息 CPU（批次 5） | 最大化按钮归位（min→max→close）；ChatPort/PresentationPort worker 调用收口 GUI 线程（旧 dsh.channel 审批 AppHang 修复）；DSH 历史 20 条/批 + 400ms 合并落盘；首跑供给等系统空闲 60s；闲置降帧默认开（30s→12fps）；实测静息 1.30→0.80%、2 clip 供给 63.5s/6.62% | chat-port、thread-affinity、apphang、maximize、dsh-batch、debounce、provision-idle、idle-low-fps、divisor、cpu |
| L153 | 2026-11-01 | 对话窗深色模式 + `chat_view` 插件缝 + 网页 AI v2 | 新增 `chat_view` 贡献（QWidget + activate/deactivate/set_dark/shutdown，GUI 线程懒建、异常隔离、12px 内缩）；标题栏扩展视图按钮 + 溢出菜单 + 深色按钮（DARK_OVERRIDES 追加式，浅色路径不变）；`ChatPort.show_view` 复用正在用的对话窗；tool.ai-browser v2 = QtWebView + Edge WebView2 面板（站点栈/弹窗 shim/缺口页），宿主无 QtWebView 不贡献视图；打包显式带 Qt6WebView.dll + webview2 插件；新增给 AI 用的 PETCORE-MOD-AI-GUIDE | chat-view、plugin-seam、dark-mode、qwebview、webview2、chatport、mod-doc、ai-guide |
| L154 | 2026-11-01 | 视图回切 / 存储位置可搬 / 致谢独立页 / 素材包下载 | 再点当前视图回 AI；`location.json` 引导指针 + 数据/缓存根搬迁（复制→校验→写指针→重启→删旧根，缓存根绑定数据根）；致谢侧边栏第 10 页 + 7 条鸣谢 + 作者加人；`MerZlin/Animations` + 应用内分段下载（进度/网速/取消/导入） | chat-view、toggle、location.json、data-root、cache-root、migration、journal、thanks-page、credits、packs、segmented-download、speed-meter、animations-repo |
| L155 | 2026-11-01 | petcore 架构地图（离线 HTML） | 单页 `PETCORE-ARCHITECTURE-MAP.html`：分层/启动/插件流水线、contribution 真实消费点、27 端口注入状态（22/5）、线程模型、小游戏 mod 三条 UI 路线与骨架；INDEX 登记 + ARCHITECTURE 互链；无运行时代码改动 | architecture-map、html、ports、contributions、threading、mini-game、mod-ui、feature-data、docs |
| L156 | 2026-11-01 | mod 开发文档重写（开发者 / 用户 AI） | 重写 `PETCORE-MOD-DEVELOPMENT.md`（0.5.0 基线、三个真实接线点、22/5 端口、自建窗口/小游戏、重载边界）与 `PETCORE-MOD-AI-GUIDE.md`（可整份交付 AI）；修正 `mods uninstall`→`remove`、`--settings` 不存在、源码数据根、worker、chat_view 必须重启、菜单 section 不生效等硬错误；补 FORMAT 字段/端口/示例；examples README 改 12 个样板 | mod-doc、ai-guide、development、ports、contributions、chat-view、data-root、worker、examples |
| L157 | 2026-11-02 | 致谢新增 4 位作者 + ai.agent 原生 Agent 联动 | 特别鸣谢补 `@夜宵夜吃`/`@小透明到处逛`/`@苏辞SuTzu`/`@貓事液體這件事`；ai.agent 1.1.0 新增 Cursor transcript、第四个 rollout、OpenCode SQLite 只读源，Claude hooks 显式安装（弹窗/备份/标记清理），设置页「内置 Agent」小节；AGENTS 只读例外、协议/路线图/安装器文档同步；新增 8 条原生解析/源/hooks 测试 | agent-link、claude-hooks、cursor、opencode、rollout、thanks、settings、read-only、native-source |
| L158 | 2026-11-02 | AI 对话气泡宽度 + 跨会话记忆召回 | 气泡按 QFontMetrics 显式定宽（user 66%→86%、边距 76→44）；记忆渲染改相关度 top-K（不再被固定分区截断）、问句降权、`reply/superseded` 排除、pet↔dsh 互见 + QQ 隔离；真实卡 `max_entries=3` 能取到「星期四上课」。 | bubble、chat-ui、memory、ranking、relevance、scope、dsh、reply、prompt |
| L159 | 2026-11-02 | 记忆管理页 + 只增不改 + DSH 外部记忆只读镜像 | `MemoryEntry` 增 `superseded_by/origin`、RLock、编辑/删除/恢复/整理；重复合并 + 更正覆盖；助手回复标 `reply`；新增记忆页（chat_view）与 `ai_memory_import_dsh`；只读 dsh.memory facts + meow-memory DB（SQLite `mode=ro`）；worker 同步不阻塞 GUI。 | memory-manager、supersede、tidy、dsh.memory、meow-memory、external、chat-view、ai_memory_import_dsh |
| L160 | 2026-11-02 | AI 回复朗读按句滴灌 + 预合成（PR #424 语音） | `ReplyVoicePlayer` 完成回调改 `finished(_result=None)`（修 P0：真实 `SpeechResult` 回调只念第一句）；按 slot 缓存 player / `cancel_slot`；`PrecacheWorker` 单线程单槽、新句覆盖未开始任务；英文句点断句；`stop()` 取消音频；22 条行为测试。 | voice、tts、speech-port、callback、slot、precache、bounded-worker、reply-voice |
| L161 | 2026-11-02 | 身份接力 + feiyu 只读外部源 + 跨源同文去重 | 拒绝 PR #424 的 mod 直写 relay；core 新增 `read_identity_facts`（active/subject/来源五档/partial）与 `read_feiyu_logs`（add/amend/del/restore/supersede/purge、fact/event、milestone）；四源共用 `apply_external`；`render` 按规范化文本去重；Windows `os.replace` 退避重试；三个全局配置键。 | memory、identity-relay、feiyu、read-only、external-source、partial、dedupe、os.replace、retry |
| L162 | 2026-11-02 | 联网失败纯 API 兜底 + 记忆页下拉配色 + 7 张角色人设卡 | 弹出列表改由 `QComboBox QAbstractItemView` 显式定色（浅 `#252a32`/深 `#e6e8ec`）；planner `_post_json` 改 `pollute=False`；正式回答传输层 `network` 且未吐字时用原始消息 + 网络说明重发纯 API 并让模型说明未联网；新增妈妈/爱莉希雅/艾米莉亚/蕾姆/水原千鹤/林翩翩/庄方宜 7 张卡。 | memory-view、combobox-popup、contrast、planner、pollute、network-fallback、plain-api、persona-cards |
| L163 | 2026-11-03 | 重建 0.5.0 签名安装包 + `.scratch` 旧构建清理 | `-Clean -Installer -OutputRoot rel-storage-2026-11-03a` + dev 证书；setup 301,370,192 B / SHA256 8edebd83… / 签名 Valid；`--check --strict` 退出 0（daily 1200、builtin 24、menu json、diagnostics 空）；安装器含 7 张新人设卡；`.scratch` 删 3.1 GB 旧构建（3.6G→549M），保留证据/脚本/HANDOFF。 | build、installer、signing、sha256、smoke、scratch-cleanup、persona-presets |
| L164 | 2026-11-03 | 每日播放池循环 + 点击台词初始句 + 人设卡扩容与重写 | 当天 12 句与候选台词合并成播放池、按 (day,slot,cycle) 逐轮重洗；champion 不推进游标、配图 caption 按说过推进；自语/点击编辑框补内置初始句、点击初始句 1→12 条 + 恢复内置；人设卡 8000→20000、ai_system_prompt 4000→20000；爱莉希雅按参考卡重写、新增波波、其余 6 张扩到 3k 字级。 | self-talk、playback-pool、cycle、click-talk、initial-lines、persona-cap、persona-rewrite、bobo、elysia |
| L165 | 2026-11-03 | 0.5.0 unsigned 安装包重建 | `-Clean -Installer -OutputRoot rel-storage-2026-11-03b`（无 `-SignThumbprint`）；setup 307,985,983 B / SHA256 45599A9B… / NotSigned；构建内 `--check --strict` 退出 0（daily 1200、builtin images 24、diagnostics 空）；Inno 日志确认含 `bobo.json`；未实机安装。 | build、installer、unsigned、setup、sha256、smoke、bobo |
| L166 | 2026-11-03 | 4.4.0 反馈三项 + AI 表情包回复 | 工具调用兜底（`end_reason=tool_calls` + 能力边界）；`MAX_AI_SYSTEM_PROMPT=20000` 可见化/计数器；本地/data 图片内联贴纸 + GIF（最新一条起播）+ 远程占位 + 围栏解包；`ai_meme_reply_enabled` + 彩蛋目录/可选 manifest/caption/tags/白名单解析 + `[表情:]` 收尾；24 张默认清单。 | tool-calls、prompt-cap、markdown-image、gif、meme、manifest、easter-egg、ai_chat |
| L167 | 2026-11-03 | 内置点击音效包 + 自启首帧后装扩展 + 点击反馈抗阻塞 | 新增 `Deep!Seek!`/`to鲸wu` 两个内置包（目录名即包名、11+5 组 mp3+wav，解析器去 duck 硬编码，白名单/设置页/测试三处对齐）；`attach` 拆成 shell + 三拍 `feature_load_steps`，首帧后 120ms 起加载，补 `bootstrap/config/features` 分段；松手不再内联播音效、`_play_spec` 失败仍 Q 弹、Q 弹起点改为首帧绘制时锚定；修 `is_transparent_at` 镜像命中（朝右有一片点不到）与拖拽阈值跟系统走；内置/folder 候选缓存 + folder OSError 兜底。 | click-sound, builtin-pack, autostart, attach, squash, mirror-hit, drag-threshold, folder-cache |
| L168 | 2026-11-04 | 快速对话黑底修复 + 人设卡角色扮演化 + MyGO/祥子扩卡 | `QuickChatBubble` 自带浅色调色板（深色系统下 scroll viewport/output_host 不再涂黑，像素级回归测试）；15 张现代人格卡统一 11 节骨架（新增 `二、角色扮演约定`、默认六到八句话），升级 8 张 + 新增 MyGO 5 张与 `sakiko`/`sakiko_cs`；ai.chat 已安装时安装器同步刷新；测试锁死 15 张现代卡的骨架与 format 安全。 | quick-chat, dark-mode, palette, persona, roleplay, mygo, sakiko, installer-refresh |
| L169 | 2026-11-05 | QQ 桥接修复 + 外部产物审查 | QQ 设置页改读 `api_credentials`（修 token 生成/保存永远「钥匙串不可用」），写入后 `persisted()` 回读；webhook 接受裸 `Authorization`/`?access_token=`/尾斜杠；采纳补丁包 4 修（schema 异常类型、旧根路径守卫、`os.replace` 退避、历史坏时间戳）；拒绝明文 secret_store、8792 代理、护栏与加固版整体重构。 | qq-bridge、webhook-token、api-credentials、authorization、onebot、roots、os-replace、history-buckets、audit、guardrails |
| L170 | 2026-11-05 | 0.5.0 签名安装包（含 L166–L169） | `rel-storage-2026-11-05a` 签名 setup：315,747,992 B / SHA256 5d9abf14… / Valid；构建内 `--check --strict` 退出 0（daily 1200、builtin images 24）；petcore 门禁 3559 passed/1 skipped；全量仍在 legacy `test_quick_chat` 原生崩溃（L137 已登记）。 | build、installer、signing、setup、sha256、strict、l166-l169 |
| L171 | 2026-11-05 | v4.3–v4.4 功能对照与重写记录 | 新增 `docs/PETCORE-V43-V44-PARITY-2026-11-05.md`：v4.3.0–v4.4.0 功能矩阵、7 builtin + 12 mod 归属、未做/形态不同、10 项重写记录；INDEX 登记，旧 2026-10-22 matrix 标为历史快照；无代码改动。 | parity、v4.3、v4.4、core-mod、rewrite、gaps、doc |
| L172 | 2026-11-07 | Linux/macOS 源码与候选构建入口 | xcb/XFixes、逻辑视口、Cocoa 被动窗口/菜单、恢复入口、用户自启、资源/ABI 构建门；Windows 本机证据与 VM 待验边界见 POSIX 报告。 | linux、macos、xwayland、xfixes、viewport、spaces、autostart、candidate、fcitx、glibc |
| L173 | 2026-11-07 | POSIX 能力界面与验证收口 | GPU/FPS/SAPI/录音入口禁用并保留配置，失联麦克风原名回归；Cocoa 策略限定真实后端；148 项分组满载三遍，保留早期原生销毁挂起与整仓失败证据。 | posix、capability、settings、microphone、sapi、lifecycle、stress |
| L174 | 2026-11-08 | Ubuntu 原生验收首轮 | GNOME 跨应用输入、菜单首次点击、中文提交及 12 项边缘视口通过；恢复窗口退出先红后绿；Linux 累计 3600 passed/18 skipped，完整验收继续。 | ubuntu、gnome、xcb、recovery、quit、native、portable-tests |
| L175 | 2026-11-08 | 导出源码候选身份与复核 | 无 Git 导出目录记录实际文件 SHA256，归档前检测源码变化；Linux/Windows 35+114 项满载各三遍通过，Ubuntu 22.04 构建环境准备中。 | build、source-manifest、sha256、stress、ubuntu22 |
| L176 | 2026-11-08 | 随包角色资源只读 | 冻结 POSIX 包即使可写也不执行运行期帧序列供给；已有帧序列/WebM 继续播放，外部角色包不受影响；4 项先红后绿。 | bundle、readonly、codesign、frameseq、provision |
| L177 | 2026-11-08 | 整仓回归与首轮候选构建修正 | 整仓正常结束但 8 项失败；ASR 取消回归等待 Qt 排队结果，Fcitx 的 Qt 构建显式关闭 OpenGL 输入；原生构建继续。 | asr、queued-signal、cmake、fcitx、opengl、candidate |
| L178 | 2026-11-08 | 动图事件同步与 Qt 构建依赖 | Linux 累计暴露固定 300ms 的帧相位假设，改等次帧信号；最小容器补 libGL/libpulse 后实际导入 QtGui/Multimedia 通过。 | qmovie、event-loop、libgl、libpulse、native-build |
| L179 | 2026-11-08 | Fcitx 元数据与精确来源校验 | Qt 元数据不含补丁号；完整版本改由源码、qmake 与插件摘要复核，候选构建继续。 | fcitx、metadata、qt、provenance、sha256、build-cache |
| L180 | 2026-11-08 | 最小 Linux 桌面依赖补齐 | 317 ELF 审计发现 GTK/Wayland/Xrandr/speechd 缺库，补构建环境后重新构建；冻结 strict 已在 Ubuntu 24.04 通过。 | elf、gtk、wayland、speechd、xrandr、candidate |
| L181 | 2026-11-08 | 候选原生输入与 GIO 隔离 | 冻结 IBus/Fcitx 中文与菜单退出通过；发现新版宿主 GVfs 混载，冻结 Linux 使用独立 GIO 模块目录。 | candidate、ibus、fcitx、gio、glib、gvfs、abi |
| L182 | 2026-11-08 | 冻结 Linux 文件选择器 ABI | GTK IBus 宿主模块同样混载；冻结 Linux 改用随包 Qt 选择器，源码/其他平台不变。 | gtk、ibus、file-dialog、qt、native、abi |
| L183 | 2026-11-08 | Linux 安装候选与登录自启验收 | 第六轮包实际文件选择/中文/菜单退出通过，中文路径升级保留数据，真实重登自启及 1290 文件只读复核通过。 | candidate、install、autostart、ibus、file-dialog、readonly |
| L184 | 2026-11-08 | Linux 候选与 24 组性能交付 | 单/四宠四场景各三组完成；用户取消 30 分钟观察，保留中止记录；Windows 整仓 7 项既有失败明确列出。 | performance、cpu、rss、input-region、candidate、cancelled-memory |
| L185 | 2026-11-08 | Linux 里程碑推送范围 | 用户授权提交 Linux 及必需的 POSIX 共用代码，保留架构图与本机产物；macOS 原生验收继续，整仓既有失败不隐去。 | git、linux、shared-platform、macos-pending、handoff |
| L186 | 2026-11-08 | macOS 截图层 Spaces 策略 | 截图层先应用跨 Space 策略再激活，保留键盘能力并重放句柄策略；先红后绿，Mac 原生结构门通过。 | macos、cocoa、spaces、capture、focus、native |
| L187 | 2026-11-08 | Mac 字体与时区回归 | 首轮累计九项失败逐一定位；保留 Cocoa 被动策略断言，修气泡排版高度、窄窗筛选行和缓存 offset 比较。 | macos、font-metrics、timezone、extensions、regression |
| L188 | 2026-11-08 | Cocoa 窄窗视觉复核 | 原生截图发现仍有 21px 横向溢出；加零滚动及控件完整边界回归，再调整功能扩展行。 | cocoa、screenshot、compact、settings、geometry |
| L189 | 2026-11-08 | 无窗口 Mac 录屏权限诊断 | CLI 不创建 QApplication 也执行只读 CoreGraphics 预检，拒绝或探测失败均明确不可用；五项先红后绿。 | macos、tcc、diagnostics、headless、preflight |
| L190 | 2026-11-08 | 原生 GIF 透明命中 | 授权后的真实鼠标验证暴露 QPixmap/QImage 帧差异，实际 GIF 回归先红后绿；媒体层统一输入帧，原生续测中。 | macos、gif、qpixmap、qimage、alpha、native-input |
| L191 | 2026-11-08 | Cocoa 托盘菜单会话 | 原生菜单动态重建导致立即关闭，状态图标改用共用 QMenu popup；首次选择回归先红后绿。 | cocoa、tray、menu、activation、native |
| L192 | 2026-11-08 | Mac 验收续测与平台提示 | 灵动岛、全屏与截图通过，18+6 个有效短样本；补正穿透文案，保留托盘与退出未通过项。 | native、island、fullscreen、performance、stress、wording |
| L193 | 2026-11-08 | Mac 人工恢复与登录自启 | 真人穿透恢复及重新登录自启通过，截图与事件记录互证，清理测试项并复核源码只读。 | manual、tray、autostart、relogin、cleanup、evidence |
| L194 | 2026-11-08 | macOS 里程碑推送范围 | 用户授权推送 Mac 代码、回归与证据文档，保留架构图及未过门禁，不发布正式包。 | git、macos、scope、verification、limitations |
| L195 | 2026-11-09 | 开发者 README 重写 | 根 README 聚焦分支架构与近期改动，说明 Linux/macOS 实测边界，移除旧版用户教程文字守卫。 | readme、developer、linux、macos、documentation、scope |

| L196 | 2026-11-13 | 反馈批次 4：朝向 / 岛按钮 / 气泡风格 / 岛全屏 / 拖动倾斜 / 静息成本 | 六项反馈落地 petcore；贴边探头静息单核 12.2%→6.4%，线程 17→10；6 个新键 + 6 个新测试文件。 | facing、island-card、bubble-style、fullscreen、drag-lean、idle-cpu |
| L197 | 2026-11-13 | 反馈批次 5：气泡回退 / 手机版 / 回收站 / 工作动画 / 键盘控制 / WebP / 设置公开接口 | 默认气泡改 plain 无尾巴；手机版对话窗 + 30 天回收站；工作锁与 WASD 控制；WebP 精灵表与 aboutme curated 下载；B 站实时总数；278 键 schema + `petcore settings` CLI + live reload + 使用手册三子页。 | bubble-plain, phone-chat, trash, work-anim, keyboard-drive, webp-sheet, aboutme, bilibili, settings-schema, settings-cli, manual |
| L198 | 2026-11-14 | 反馈批次 6：手机版窄窗 / 模式返回 / 朗读 / 抛掷探头 / 键盘成本 / 朋友的酒 / 致谢 / URL 安装 | 手机版 380 宽 + 常驻 chips；逐条朗读与按窗口取消；抛掷中不探头；键盘自适应轮询与 no-op move；`PresentationPort.squash` + 音乐 1.3.0 朋友的酒；B 站 total 4788 + total_fetched_at；aboutme 来源按钮 + `url_install` 从链接安装（审查修复 6 项）。 | phone-chat, speech, edge-probe, keyboard, buddy-wine, bilibili, url-install, aboutme |
| L199 | 2026-11-15 | 反馈批次 7：移动收尾 / 播放速度 / 朋友的酒 BPM / 致谢 / 手机版 | `move_strides.json` 显式 segments（绊倒帧排除出按住循环、松手补摔倒过程）；闲置降帧只给隔帧后端、2x 实时生效；`music_buddy_wine_bpm` 132 默认；致谢 role 与手机版 440 宽/`[⋯][✕]`。 | keyboard-drive, segments, idle-fps, playback-speed, buddy-wine-bpm, credits-role, phone-chat, self-talk |
| L200 | 2026-11-15 | 反馈批次 4–7 累计提交（L196–L199） | 131 文件 +14330/−1143；设置 schema/CLI、WebP/精灵表、手机版对话窗、键盘移动、气泡风格、岛按钮/全屏、致谢与 B 站名单；记录提交范围、验证与未验证项。 | cumulative-commit, branch, evidence, scope |
| L201 | 2026-11-15 | 本地 GGUF 对话 / GPT-SoVITS 协议 / aboutme 目录 URL | 本地 Gemma-4-E4B 实测（7.4–8.5 tok/s、冷首轮 8.6–22.4 s）；修复慢首字把 SSE 读缓冲毒化（改 `select`+`read1`）；`local` TTS 加 `gpt_sovits` 协议与 4 个键；安装器支持 GitHub 角色目录 URL + 设置页打开/填入。 | local-llm, gemma4, llama.cpp, sse-reader, gpt-sovits, aboutme, tree-url |
| L202 | 2026-11-20 | GitHub 公益加速镜像与自定义前缀选项 | `github_mirrors.py` 单一真值（4 家公益站+轮询+自定义 HTTPS 前缀，全自动回退）、接入素材包/aboutme/更新包/市场/树目录五条下载链（守住清单与无摘要 ZIP 不走代理红线）、统一 schema 与设置页 `expand=True` 下拉/前缀输入行。 | github-mirrors, gh-proxy, ghfast, pack_mirror_policy, custom-prefix, fallback, settings |
| L203 | 2026-11-21 | API 页「本地模型指南」只读子页 | `ApiSettingsPage` 拆出 `服务配置` 与 `本地模型指南` 两分页，提供随包静态文案 + 真实本机路径渲染（含 llama.cpp `--reasoning off`、Ollama/LM Studio/vLLM、GPT-SoVITS 前置说明与各设置项位置）及一键「复制指南给 AI」与 720 px 宽度隔离。 | api-page, local-model-guide, llama.cpp, gguf, gpt-sovits, copy-to-ai, tabs |
| L204 | 2026-11-23 | 重铸 petcore 架构与上手总手册及离线交互图 | 重铸 `PETCORE-ARCHITECTURE-MAP.md/.html`（五大疆域/五层AST红线/五条黄金链路/22·27端口/20扩展/290键配置/12条AI审查单/15场景定位表），旧 `PETCORE-ARCHITECTURE.md` 标为阶段档案并对齐文档索引（仅本地工作区，未传 git）。 | architecture-map, onboarding, five-layers, golden-chains, ports, mods, checklist, html, docs |
| L205 | 2026-12-01 | 隐藏插件市场 / 官方「资源与 DLC」下载中心 / 本地模型托管一条龙 | 隐藏默认「插件市场」导航，新增侧栏第 12 页「资源与 DLC」（`dlc-index.json` `schema=1` 兼容旧 `packs-index.json`，支持角色/本地模型/扩展/独立工具/内容包 5 类按需安装、原子更新、卸载与 5s 延迟静默角标），「常规 → 数据」收敛单入口；`LocalLlmService` 全托管 `llama-server` + 外挂 `.gguf` 只记引用不删原文件、`local_llm_autostart` 默认关；上传 `MerZlin/Animations` 测试清合并完成真实 GitHub HTTPS + `Gemma-4-E4B` 端到端对话与原生截图验收。 | dlc, dlc-index, official-packs, market-hidden, local-llm, llama.cpp, gguf, hardware-probe, standalone-dlc, badge |
| L206 | 2026-12-03 | DLC 安装位置弹窗、>2 GiB/流式进度网速与 aboutme 一条龙 | 新增 `dlc_install_dir` 全局键与 `DlcInstallLocationDialog` 下载前选路弹窗（支持记住默认、查看余量、默认勾选安装后切换）；修复 >2 GiB 进度条千分比溢出与 `aboutme` 流式网速取消；规范官方 9 套 `aboutme` 角色 ID/中文名（含 `gpt` -> `character.gpt` / `GPT 动作包`）并写入 `dlc-state.json` 跨重启加载，打通 DLC/扩展/多宠三入口一键下载切换闭环与原生截图/实机 GitHub 验收。 | dlc-install-dir, location-dialog, speed-meter, aboutme, gpt, streaming-progress, one-stop, activate-character |
| L207 | 2026-12-09 | 使用手册新增小白自制 Mod 分类前置提示词生成器 | 新增随包静态库 `mod_ai_prompts.py`（通用选型/轻量互动/对话窗 `chat_view`/独立小游戏/AI·语音·屏幕联动/纯素材角色包 6 类前置提示词，自动注入真实路径与 petcore 0.5.0 规范），于「使用手册 → 给 AI 的提示词」提供类型选择、需求输入实时拼接、一键复制/导出 `.md` 与「扩展管理」双向深链，不新增配置键并完成明暗/720px 原生截图验收。 | mod-ai-prompts, beginner, manual, chat_view, character-pack, copy-to-ai, settings-ui |
| L208 | 2026-12-10 | 统一 AI 控制面 Phase 1：素材分组自定义、右键菜单开放编排与设置批改 | 新增零 Qt 统一 JSON CLI 控制面 `petcore ai/catalog/anim-groups/menu`（自发现清单、角色/动画目录与预览、按角色全局 `animation-groups.json` 自定义分组/别名/置顶/排序、基于 `menu-catalog.json` 快照的右键菜单校验与原子编排）及 `settings` 批量事务写/`--value-file`/`--dry-run`；右键展开懒读即时生效、外部配置 2s 联动刷菜单与托盘；设置「菜单」页新增轻量预览/一键重置/交给 AI 整理入口并升级使用手册提示词与 `ai-surface.json` 导出。 | ai-surface, catalog, anim-groups, animation-groups, menu-cli, menu-catalog, settings-batch, dry-run, live-reload |
| L209 | 2026-12-10 | 统一 AI 控制面 Phase 2：人格卡/待办/记忆/表情包/API规格/多宠全域开放 | 落地 `petcore persona/todo/memory/meme/api-service/pets` 六域零 Qt 控制面 CLI 及共享存储底层（`storage/personas.py`、`storage/todos.py`、随包彩蛋图侧边覆盖 `meme-overrides.json`、`ApiStore.reload_if_changed()` 纳入 2s 监听），`ai surface` 统一收编 13 域并修正 `memory_dir` 指向 `interop/memory`；CLI 自动重配 Windows UTF-8 stdout 且 `load_all_characters` 改 `frameseq_mode="off"` 消除传递导入 `PySide6`（全部子进程实测 0 Qt 模块）；3901 passed（0 回归）、3× 8 核压测与 Windows 原生 Qt 实机全绿。 | persona, todo, memory, meme-overrides, api-service, pets, ai-surface, zero-qt, live-reload |
| L210 | 2026-12-10 | 统一 AI 控制面 Phase 3：可视化素材分组编辑器 / stdio MCP / Watt Toolkit 推荐 / 未签名打包 | 新增设置页非模态可视化拖拽素材分组编辑器（`anim_groups_editor.py`，复用 `animation-groups.json`、支持一键前缀建组/规则/别名/置顶收藏/实时预览，并修 `primary="true"` 主按钮样式与 `QLineEdit#settingHint` 浅色可读性）；新增纯标准库零 Qt/零端口 stdio MCP Server `petcore mcp`（自动映射 13 域工具 + 4 只读资源，`ai surface` 达 14 域）；在常规/DLC/关于更新/扩展链接/素材包失败提示及手册 FAQ 全覆盖推荐 Watt Toolkit（`https://steampp.net/`）；完成 13/13 明暗窄窗视觉复检 PASS、3910 全量回归（0 回归）、3× 8 核压测与 `dist-unsigned-2026-12-10/` 未签名主程序+安装器构建及冻结版 stdio MCP 实机冒烟。 | anim-groups-editor, mcp, stdio-mcp, watt-toolkit, github-accel, primary-button, unsigned-build |
| L211 | 2026-12-14 | 拖动不中断动画 / 主分支手感碰撞与减速推动 / 桌宠互聊与聚众神秘仪式 | 新增按宠键 `drag_keep_animation`（轻拖保持当前动画，甩飞仍切抛掷）；`collision.py` 移植主分支扫掠 TOI + 4 轮多体求解（O(N) 扫掠盒预计算，N=99 全员移动 0.989ms）+ 拖拽无限质量快甩拍飞 + `resolve_walk_step` 减速推动（等重 0.50×）；新增 `PetSocialCoordinator`（全局键 `pet_social_enabled`、175 组预制多轮词库 + AI 批量扩充 + 语义选吃东西/捂嘴笑等动画）与右键/设置页聚众围圈神秘仪式（干饭祭典/敲桌召唤/随机）；3529 passed（0 回归）、3×106 并发压测与 6/6 Windows 原生截图验收 PASS。 | drag-keep-animation, collision-parity, swept-toi, walk-push, pet-social, social-scripts, mysterious-ritual |
| L212 | 2026-12-15 | 旅行青蛙玩法插件 `fun.travel`（10 位 AI 娘串门 + 6 篇明日方舟旁观见证） | 新增零 Core 侵入扩展 `examples/petcore-mods/fun.travel/`（严格放项目路径、不写 C 盘）：对齐 ZipZipPipe 与这个刀子真甜设定的 10 位 AI 娘/梗伙伴 Q 版串门（含咕咕嘎嘎小企鹅、Doro、别人家的小肥鱼）、6 篇明日方舟旁观见证、16 张 768×432 随包 WebP（1.16 MiB，16/16 PASS）、48 篇离线精编来信 + 可选 `HostPorts.api` 现写、轻量行囊/好友回访与浅/深/440px 8/8 PASS 三页旅行手账 UI；接入 `petcore.iss` 默认不勾选任务与 `--strict` 白名单 ZIP（1.22 MiB），全量 petcore 0 回归。 | fun-travel, travel-frog, ai-girls, zipzippipe, arknights, postcard, doro, gugugaga, other-fatfish |
| L213 | 2026-12-15 | 旅行青蛙插件 `fun.travel` v1.1.0 事件库大扩充（AI 圈趣事 + 鲸鱼娘/全员聚会 + 方舟新见证） | 扩充至 30 目的地 / 90 离线明信片 / 30 张 768×432 WebP（2.18 MiB）与 6 零食 3 护身符：新增 5 篇 AI 圈大佬善意趣事（梁文峰省卡龙井、奥特曼草莓画饼、达里奥三万字宪章、三人跨时空圆桌、算力夜市冷笑话）、7 场鲸鱼娘几几组合与多 AI 娘/咕咕嘎嘎/Doro/全员野餐聚会（支持组团回访）及 2 篇方舟见证（尘影余音、长夜临光）；升级四分类 2×2/2×3 响应式手账 UI，14/14 插画与 10/10 原生 UI 视觉审查 PASS，严格 ZIP 2.25 MiB，0 回归。 | fun-travel, anecdotes, liang-wenfeng, dario, altman, party, allstar-picnic, arknights, lingering-echoes, near-light |
| L214 | 2026-12-15 | 旅行青蛙插件 `fun.travel`：校准终末地女管理员咕咕嘎嘎小企鹅 4 张插画与词库文案 | 对照 KnowYourMeme `Gugu Gaga Penguin` 原图修正角色设定（炭黑白肚皮企鹅连体布偶装+兜帽额头小黄嘴豆豆眼+兜帽内无面罩黑短发银发卡软萌少女笑脸+银色金属扣颈环），重绘 `gugugaga`/`party_orange_derby`/`party_snow_boardgame`/`party_allstar_picnic` 4 张 WebP（对照原图 4/4 PASS，30 张共 2.17 MiB）并同步修正词库 4 处文案，全门禁复跑通过。 | fun-travel, gugugaga, endfield-penguin, artwork-fix, canonical-ref |
| L215 | 2026-12-15 | 旅行青蛙插件 `fun.travel`：引入 ZipZipPipe 官方三视图与「这个刀子真甜」团子参考重绘 21 张插画并校准词库 | 借助 `lmy414/ai-chan-sheets` 三视图、`hunmer/aboutme-pets` 团子头像、本地 `shenshen` 原版帧与四脚 `Dororong` 原图直接参考重绘全部 9 张单人团子 + 7 张聚会 + 5 张趣事插画（9/9 + 12/12 严格复检 PASS，30 张共 2.09 MiB），同步校准词库 13 处角色服饰/瞳色/耳尾细节并全门禁复跑通过。 | fun-travel, zipzippipe, ai-chan-sheets, tuanzi, doro, artwork-overhaul, canonical-ref |
| L216 | 2026-12-15 | 旅行青蛙插件 `fun.travel` v2.0.0：手绘小屋大厅、家具玩具互动、三叶草/杂货/福引摇奖、桌边留粮与 10 位团子 AI 娘上门做客 | 零 Core 侵入升级至 5 页手账（小屋/出发/杂货/明信片/图鉴）：手绘日夜小屋底图 + 16 件透明家具玩具 + 10 位透明底坐垫团子 AI 娘访客（28/28 视觉质检 PASS，全 58 张 WebP 共 2.67 MiB），通过 `ResourcesPort.bundle_path` 复用 31 套 `shenshen` 真实帧动画（15fps 仅在小屋页可见时运转，单帧绘制 3.67 ms）；补齐 20 株三叶草/金四叶草、杂货铺、5 券 8 保底福引摇奖、桌边留粮自动出行、特产柜投喂回礼与 12 项称号；修复 Qt6 动态 `QScrollArea` 纵向挤压与气泡遮挡，457 passed + 3× 压测 + 严格 ZIP（2.79 MiB）+ 10/10 原生 Windows 截图 PASS。 | fun-travel, home-room, furniture, clover, fukubiki, lottery, table-bento, visitors, titles, frameseq |
| L217 | 2026-12-15 | 旅行青蛙 `fun.travel` v2.1.0 接入 22 张透明食物素材 + `MerZlin/Animations` 改名迁移为 `MerZlin/dsh-pet-mod`（双项目 + 独立 EXE/APK） | 将 22 张 1024×1024 透明手绘食物素材裁边压缩为 132.3 KB 轻 WebP 接入 `fun.travel`（餐桌美食扩至 37 件、行囊零食扩至 18 款带缩略图、小屋桌边留粮直绘实物图并增加无 `petcore` 兜底导入以支持独立运行）；将 `MerZlin/Animations` 改名为 `MerZlin/dsh-pet-mod` 并同步主仓链接，并在新仓落地 `feiyu-sanguosha-noname/` 与 `travel-feiyu/`（Mod + Windows 独立 EXE + Web/Capacitor Android APK）。 | fun-travel, food-assets, standalone-exe, capacitor-apk, dsh-pet-mod, repo-rename |
| L218 | 2026-12-17 | Windows Qt 启动兜底 / `edge-tts` 风控节流熔断 / 自定义 DLC 热加载修复与按类一条龙 / `dsh-pet-mod` 正式发布与未签名构建 | 补齐 Windows Qt 环境变量消毒、`qwindows.dll` 预检与原生中文报错框；`edge-tts` 增加 403/429/`NoAudioReceived` 限流识别、槽位节流、指数冷却熔断、本机离线 SAPI/回环回退与点击去重；修复 `CoreHost.load_user_mods` 遗漏自定义 DLC 路径导致 `fun.travel` 未加载的根因，新增 `ExtensionsPage.sync_contributions()`、轻量 `_read_mod_identity()` 本地/Setup 扫描（7.8 s → 7.1 ms，1106× 提速）与 6 类 DLC 按类一条龙启用；更新 `MerZlin/dsh-pet-mod` 16 项正式清单并完成 `dist-unsigned-2026-12-17/` 安装器与便携 ZIP 构建及坏 Qt 环境变量自愈实机冒烟。 | qt-qpa-fallback, edge-tts-rate-limit, sapi-fallback, dlc-hot-reload, setup-discovery, one-stop-dlc, dsh-pet-mod, official-mods-v1, unsigned-build |
| L219 | 2026-12-17 | AI 对话输入区模型切换（一级模型列表 + 二级 API 服务商）与未签名构建 | 发送键左侧 `composer-model-button` 两级菜单：一级当前服务模型（异步 `/v1/models`、3s/200 项、内存缓存），二级 `ApiStore` 已登记服务商并清空 `ai_model`；写 `ai_model`/`ai_service` 原子落盘+全部对话窗同步；新增 8 例回归、全量 3986 passed 与 `dist-unsigned-2026-12-17b/` 未签名 Setup 重建。 | chat-model-switch, composer-model-button, api-service-submenu, ai-model, ai-service, unsigned-build |
| L220 | 2026-12-17 | DLC 列表淡雅状态徽标与未签名 Setup 重建 | 列表行新增独立圆角状态徽标（已安装浅绿、未安装浅红、可更新浅蓝、新上架浅琥珀/中性灰），黑/白主题 token 与 delegate 绘制，补充 3 类状态测试；重建 `dist-unsigned-2026-12-17c/dsh-pet-core-setup.exe`（357 MB NotSigned），隔离根 `--check --strict` exit 0。 | dlc-badges, delegate, pastel-colors, unsigned-setup, build |
| L221 | 2026-12-18 | 肥鱼 1.6.0 / DLC 跨盘安装与热加载 | llama.cpp 与独立 DLC 改为同盘暂存，安装后后台扫描、按需启用，Mod 双包发布并复验。 | bongo-feiyu, WinError 17, hot-reload |
| L222 | 2026-12-19 | 动画分段循环试行版 | 工作和悬空分段，碰撞后持续眩晕，停稳后 360 ms 回正，精灵表对齐整格。 | action-loop, working, throw, recovery, sheet |
| L223 | 2026-12-19 | 设置状态及互动开关 | 11 个状态、桌宠控制三级分组、点击及拖动保留当前动画、修复搜索定位。 | pet-state, click-keep, settings-search |
| L224 | 2026-12-20 | 旅行肥鱼 2.2.0 与 Bongo 1.9.4 | 三端小屋转向、杂货铺和行囊，安装器可选扩展及远程校验。 | travel, bongo, setup, DLC |
| L225 | 2026-12-20 | 状态气泡池与轻量角色包 | 11 种状态支持内置、自定义及主池，正式 Mod 仓三包已下载并即时切换。 | self-talk, state-pools, DLC, frameseq |
| L226 | 2026-12-20 | Setup 升级已装 Mod | 安装后同步 14 项扩展的已有低版本，核对摘要并保留个人配置及较高版本。 | installer, setup-sync, DLC, mod upgrade |
| L227 | 2026-12-21 | 新对话记忆召回 | 排除本轮问题，优先带入可见的最新称呼并明确说话人，按排名分配字数。 | memory, recall, user name, top-K |
| L228 | 2026-12-21 | 设置中导入旧配置 | 从常规页选择旧版 JSON，分全局和本宠预览有效差异，确认后备份并写入。 | settings import, config-slot, backup, Qt |
| L229 | 2026-12-21 | Windows 混合动画打包 | 按 12 月 20 日安装包的清单准备 38 段 WebP，成品自检另外 68 段走 WebM。 | packaging, frameseq, WebP, WebM |
| L230 | 2026-12-22 | 致谢纪念品 | 四件周边可旋转检视，票面随视角变色，支持软件绘制。 | souvenirs, foil, OpenGL, 致谢 |
| L231 | 2026-12-22 | 高清纪念品和独立检视 | 原画合成、旋转和镭射开关、签名赠言、平台合并与声音鸣谢。 | souvenir, memory, credits, QProcess |
| L232 | 2026-12-23 | 跨平台扩展和桌宠复位 | 分发 14 项扩展，提供平台后端与主宠复位，核验 VMware 安装及升级。 | POSIX, Linux, macOS, Bongo, 复位, DLC |
| L233 | 2026-12-23 | 托管运行器适配 | 补中文字体与诊断文本高度，明确测试目标架构并改进回环启动同步。 | POSIX, CI, CJK, arm64, HTTP |
| L234 | 2026-12-23 | 菜单中文字体高度 | 以菜单字体和实际中文字形决定最小行高，保留图标及留白。 | CJK, QMenu, Noto |
| L235 | 2026-12-23 | macOS 部署目标审计 | 区分系统与链接器版本，固定 arm64 依赖并验收解压后应用。 | macOS, arm64, Mach-O, OpenCV |
| L236 | 2026-12-23 | Apple Silicon 网页适配 | 针对 arm64 固定兼容绑定，解压后测试原生网页。 | Qt Quick, WebKit, macOS |
| L237 | 2026-12-23 | 网页验收探针 | 以本机回环服务和页面就绪事件验证安装包，附加错误诊断。 | webview, smoke, HTTP |
| L238 | 2026-12-23 | 下载包验收 | 记录两端安装包摘要、升级与桌面实测、临时签名和分发边界。 | release, macOS, Linux, 复位 |
| L239 | 2026-12-23 | 音乐读取与控制并发 | 退役线程不改新降级窗，菜单和设置页共用一个控制线程，迟到采样不释放新请求。 | media.music, SMTC, timeout, transport |
| L240 | 2026-12-23 | 生命周期和取消 | 写管道异步限流，校验旧进程、会话、录音和 GUI 投递的归属，按宠物合并截图，限制播放等待。 | Worker, LLM, QQ, DSH, ASR, TTS, QtScheduler, OCR, balance |
| L241 | 2026-12-23 | 延迟任务与共享文件归属 | 搬迁取消与提交互斥，下载按路径占用，注销截图任务，串行派发 DSH 命令，过滤迟到 UI 回调。 | roots, packs, OCR, ai.chat, DSH, LLM |
| L242 | 2026-12-23 | 搬迁后保留旧目录 | 取消自动删树，撤销旧版待删记录，备份位置记录成功后才提交指针。 | roots, location.json, backup, 重启 |
| L243 | 2026-12-23 | 第三轮线程与扩展生命周期审计 | 同步撤销定时器许可、保留单写者、限制跨卸载后台任务并丢弃过期结果。 | QtScheduler, feature, memory, music, AI, travel, worker |
| L244 | 2026-12-23 | 线程修复复核 | 记忆排队时绑定源、关闭后拒绝写入、隔离长角色 ID，收回失败扩展的资源，限制音乐控制和设备枚举。 | memory, webhook, worker, scheduler, music |
| L245 | 2026-12-24 | QQ 扩展重启 | 允许 Linux 和 macOS 重新绑定已关闭的回环监听，验证活动端口互斥，定时器测试显式投递 Qt 元调用。 | Webhook, TIME_WAIT, QQ, QtScheduler |
| L247 | 2026-12-27 | 5.0 集成检查 | 接入 main，兼容 Python 3.11 目录联接，修复跨平台测试环境和日期假设。 | #471, DSH, junction, PySide6, libpulse, pytest |
| L248 | 2026-12-27 | Windows 测试隔离 | 单独执行内存回收测试，验证回调桥在 GUI 线程销毁。 | #471, Python 3.13, Qt, memory_trim |
| L249 | 2026-12-27 | 快捷聊天测试清理 | 关闭本例会话写入器并定向销毁气泡，验证其他窗口的事件仍在排队。 | #471, QuickChatBubble, DeferredDelete |
| L250 | 2026-12-27 | PetCore 独立打包 | 独立解码、插件、音效与测试进程，在 Windows 实测双包共存。 | #471, dist-petcore, dist-onedir, DSH, codecs |
| L251 | 2026-12-27 | WebM 窗口首帧 | 等待真实首帧或解码错误，校验窗口图像并在失败时释放播放资源。 | #471, Ubuntu, WebM, QEventLoop |
| L252 | 2026-12-27 | 4.5 与 5.0 构建输入 | 保留 4.5 原实现，隔离源码清单、助手技能、帧序列测试和 CI 分片。 | #471, #463, dist-petcore, source_manifest |
| L253 | 2026-12-27 | WebM 元数据预热 | 后台探测不持有播放器，GUI 线程按存活与清理状态接收结果。 | #471, WebMClip, 冷缓存, Qt, weakref |
| L254 | 2026-12-27 | Windows 打包前后校验 | 从 PetCore 读取 PresentMon 版本和摘要，缺件在转帧或签名前中止。 | #471, PresentMon, PyInstaller |
| L255 | 2026-12-27 | Qt 测试事件范围 | 只向本例窗口、会话和定时器调度桥投递延迟销毁或排队调用。 | #471, DeferredDelete, MetaCall |
| L256 | 2026-12-27 | 独立测试与示例格式 | 缺少 PetCore 时旧版也可单独收集，配置和扩展清单各用自己的加载器。 | #471, conftest, mod.json, examples |
| L257 | 2026-12-27 | 内置表情说明归属 | 共享图片，5.0 单独分发 AI 表情说明，用户图集仍读取原清单。 | #471, meme-manifest.json, 4.5 |
| L258 | 2026-12-27 | 安装脚本分目录 | 5.0 安装向导、翻译和信任标记移至 `packaging/petcore/`，4.5 保留原通用入口。 | #471, Inno Setup, petcore.iss |
| L259 | 2026-12-27 | 同步 4.5 助手素材与仓库清单 | 分开技能资源，登记 15 个流程用例，区分扩展入口数据与代码引用。 | #471, skills, product_e2e, citations |
| L260 | 2026-12-27 | 合仓后复核 PetCore 交付 | 双环境全量、双版本压力和带技能便携包的 Windows 同桌面复验。 | #471, 合仓, 双包, 交付 |
