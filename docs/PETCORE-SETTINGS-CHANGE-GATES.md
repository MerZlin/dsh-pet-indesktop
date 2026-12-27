# PetCore 设置变更记录

5.0 分支的准入记录，截至 2026-12-27。新增或修改设置前，先读[统一准入与准出标准](SETTINGS-CHANGE-GATES.md)，
再查下面的配置键与历史验证范围。运行与构建入口见 [PetCore 指南](PETCORE-GUIDE.md)。

## 设置与交互

### 2026-12-14 — 新增「拖动时不中断当前动画」(`drag_keep_animation`) 与「桌宠靠近自动互聊」(`pet_social_enabled`)

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | 1) `drag_keep_animation`（按宠独立布尔键，默认 `False`，`DEFAULTS` + `settings_schema.py` + `InteractionPage`「拖拽与弹弓」分页）；2) `pet_social_enabled`（全局布尔键，默认 `True`，`DEFAULTS` + `GLOBAL_CONFIG_KEYS` + `PetManager.SHARED_KEYS` + `settings_schema.py` + `PetsPage`「互动与神秘仪式」卡片）。另在 `PetsPage` 同步提供「聚众神秘仪式」命令入口（与右键 `mysterious_ritual` 子菜单经 `coverage.py` 对齐）及「预制聊天词库」AI 批量生成扩充按钮（写入 `<data_root>/pet-social-scripts.json`，不新增配置键）。 |
| domain_id / group_id | `drag_keep_animation` → `interaction / drag`；`pet_social_enabled` → `pets / social`（均唯一归属、无重复开关） |
| 平台可用性与能力条件 | Windows / macOS / Linux 三端共用同一 schema、默认值与保存语义；无平台专属隐藏 |
| 保存与即时生效 | 遵循设置窗「保存/取消」草稿语义（修复了 `PetsPage.dirty()` 原先用实时配置自比导致未标脏的既有缺陷）；保存后 `drag_keep_animation` 下一次拖拽立即生效，`pet_social_enabled` 立即同步到全部子宠并由 `PetSocialCoordinator` 启停（关闭时立即中止进行中的互聊） |
| 迁移与恢复 | 缺省安全回退默认值（`False` / `True`），非布尔脏值回退默认；用户自定义互聊词库可点击「恢复内置词库」清空自定义覆盖，随包只读 175 组词库永不被改写 |
| 验证证据 | 新增 `test_petcore_drag_keep_animation.py`、`test_petcore_social_and_ritual.py`、`test_petcore_collision_main_parity.py`；覆盖 `test_petcore_settings_cli.py`、`test_petcore_settings_coverage.py`、`test_petcore_menu_cli.py`、`test_petcore_menu_layout.py`；Windows 原生字体 1100×760（浅/深）+ 720×500（窄窗）6/6 截图视觉验收 PASS 且 `visible_content_hbar_max == 0`。macOS/Linux 真机 GUI 未在本机实测。详见 `docs/PR-REPORT-PETCORE-DRAG-SOCIAL-RITUAL-COLLISION-2026-12-14.md`。 |

### 2026-12-09 — 「使用手册 → 给 AI 的提示词」新增小白自制 Mod 前置提示词生成器（不新增配置键）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | **不新增任何持久化设置键**（`DEFAULTS`、`GLOBAL_CONFIG_KEYS` 与 `settings_schema.py` 均零变动）；属于只读/草稿式提示词生成视图 |
| 归属 | 「使用手册 → 给 AI 的提示词」页内新增「让 AI 帮你做 Mod（小白前置提示词）」卡片（位于「设置助手提示词」上方，保留原 3 个子页 `faq`/`wiki`/`ai` 不变）；「扩展管理 → 功能扩展」卡片追加「自己做 Mod → 获取 AI 制作提示词」深链入口 |
| 为什么准入 | 面向零基础用户降低自制桌宠 Mod 门槛：按 6 类真实受支持的 Mod 类型（通用选型 / 轻量互动与定时 / 对话窗内嵌 `chat_view` / 独立弹窗小游戏 / AI·语音·屏幕联动 / 纯素材角色包）自动注入本机真实路径与 petcore 0.5.0 硬规范，并允许小白用大白话填写功能需求实时拼入提示词后一键复制或导出 `.md` |
| 保存与回滚 | 无持久化状态：切换 Mod 类型、输入草稿需求、复制剪贴板或导出 `<data_root>/mod-ai-prompt-<type>.md` 均保持 `ManualPage.dirty() == False`，取消设置窗无副作用 |
| 版式与可达性 | 随包静态模板 `petcore/ui/settings/mod_ai_prompts.py`（零 Qt/零网络，使用 `str.replace` 防花括号异常）；为 `#manualAiPrompt` / `#manualModAiPrompt` / `#manualModRequirement` 补充内边距与蓝框焦点样式；`ModsPage` 新增行使用 `expand=True`；明暗 `1100×760` 与窄窗 `720×500` 原生字体截图验收均 `hbar_max == 0`、无裁切 |
| 搜索 | 注册 `MOD_AI_PROMPT_KEYWORDS`（`做 Mod`、`自制 Mod`、`前置提示词`、`小白`、`番茄钟`、`chat_view`、`小游戏`、`角色包` 等），搜索或深链 `manual#做 Mod` 自动切换至「给 AI 的提示词」分页并滚动定位 |

### 2026-12-03 — DLC 安装位置选择、进度网速与 aboutme 一条龙（dlc_install_dir）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | 新增全局路径键 `dlc_install_dir`（`DEFAULTS=""`、`GLOBAL_CONFIG_KEYS`、`_normalize`、`_LABELS["dlc_install_dir"] = "DLC 默认安装目录"`）；留空按类型默认写入 `<data_root>/mods`、`dlc`、`dlc/llm-runtime` |
| 归属 | 「资源与 DLC」目录卡片新增「DLC 默认安装目录」行（更改目录 / 打开 / 恢复默认）；所有 DLC 与 `aboutme` 下载前弹出位置选择框 `DlcInstallLocationDialog`，并带「将此目录设为默认安装位置」勾选 |
| 为什么准入 | 用户需要自主决定 DLC/扩展/独立工具落盘磁盘路径，并在下载时记住偏好；`local_llm_models_dir` 继续独立归属本地模型目录 |
| 保存与回滚 | 设置页行通过常规提交链写入；弹窗内勾选「设为默认」通过 `SettingsDialog.commit_external_key` 立即落盘并推进基线（取消设置窗不会意外回滚已落盘 DLC 目标）；加载器仅扫描 `dlc-state.json` 登记的自定义目录，功能扩展在自定义目录内禁用 `.trusted` 自动放行 |
| 版式与可达性 | 进度条改用千分比 `_BAR_SCALE = 1000` 避开 `QProgressBar` >2 GiB 32 位溢出，`DownloadPanel` 设 `Expanding/Minimum` + `updateGeometry()` 修复 `720×520` 下按钮裁切；明暗双色 `location_dialog` 与三入口（DLC 页/扩展页/多宠页）全量截图 `hbar_max == 0` |
| 搜索 | 注册 `("DLC 默认安装目录", "安装位置", "安装目录", "路径")` 与 `("aboutme", "GPT 动作包", "角色包", "动作包", "一键下载")`，设置搜索可直达对应行 |

### 2026-11-21 — API 页「本地模型指南」只读子页（不新增配置键）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | **不新增任何持久化设置键**（`DEFAULTS`、`GLOBAL_CONFIG_KEYS` 与 `settings_schema.py` 均零变动）；属于向导与可复制指南视图 |
| 归属 | 「API 与账户」拆分两个页内分页：`服务配置`（原有表单）与 `本地模型指南`（只读 `QPlainTextEdit#apiLocalGuidePrompt` +「复制指南给 AI」按钮） |
| 为什么准入 | 本地部署（GGUF / llama.cpp / Ollama / LM Studio / vLLM 与 GPT-SoVITS / OpenAI 兼容 TTS）需要先启动本机 HTTP 服务再回桌宠填写多项跨页设置；提供真实路径注入 + 一键复制给 AI 可降低手工错填概率，同时不污染设置键表 |
| 保存与回滚 | 本子页无表单状态：点击「复制指南给 AI」只写系统剪贴板并更新行内提示，`page.dirty()` 保持不变，取消设置窗无副作用 |
| 版式与可达性 | 随包静态文案 `petcore/ui/settings/local_model_guide.py`（不读 `docs/`）；切换分页动态调整 `SettingsTabContainer.stack` 宽度策略——`服务配置` 维持 `MinimumExpanding`（720×500 下保留横向滚动条，「保存服务」可达），`本地模型指南` 切 `Ignored`（720×500 零横向滚动、`hbar_max == 0`）；补充焦点蓝框样式、`accessibleName/Description` 与明暗双色截图 |
| 搜索 | 注册 `LOCAL_MODEL_GUIDE_KEYWORDS`（`本地模型`、`本地部署`、`GGUF`、`llama.cpp`、`Ollama`、`LM Studio`、`vLLM`、`GPT-SoVITS`、`api_v2`、`本地语音` 等）到控件与 `ApiSettingsPage.keywords()`，搜词自动切换并定位到 `local_guide` 分页 |
| 测试 | `tests/test_petcore_api_local_guide.py`、`tests/test_petcore_api.py`、`tests/test_petcore_api_presets.py`、`tests/test_petcore_manual_page.py`、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_coverage.py` |
| 未验证 | macOS 与 Linux 真机字体下该子页渲染未测（仅验证 Windows 原生 Qt 字体 1100×760 明/暗与 720×500 窄窗）；真实设置页改动未影响后端配置读写 |

### 2026-11-20 — GitHub 公益加速镜像与自定义前缀（`pack_mirror_policy` 扩展 + `pack_mirror_custom_url`）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | 扩展全局 `pack_mirror_policy`（默认 `"auto"`，新增 `gh-proxy`/`ghfast`/`ghproxy-net`/`ghproxy-cc`/`ghproxy-auto`/`custom`）；新增全局 `pack_mirror_custom_url`（str，默认 `""`，≤512，只接收无凭据/无 query/fragment 的 `https://` 根前缀，规范化补尾 `/`） |
| 归属 | 「常规 → 数据 → 下载镜像」与紧邻其下的「自定义镜像前缀」 |
| 为什么准入 | 不同地区与代理环境下官方 GitHub 与各公益反代的连通性/速率差异极大，且自建/新公益站无法靠应用自动推断；默认 `auto` 保持既有行为逐字节不变 |
| 明确不加键 | 轮询超时、单节点健康分、是否跳过清单等不暴露（清单/索引硬编码永不走第三方反代） |
| 作用域 | 两键均在 `GLOBAL_CONFIG_KEYS`，由 `ScopedConfig` 全局读写，对素材包、aboutme 角色包、Core 更新包、市场包体与树目录安装生效 |
| 保存与回滚 | 下拉切换与前缀输入均实时归一化写入并触发 `changed`（无效输入在配置里落空串并展示行内提示，不打断输入）；`dirty()` 纳入两键变化，`confirm_save()` 刷回规范格式并推进基线，`discard_changes()` 全量回滚 |
| migration / recovery | 旧配置无 `pack_mirror_custom_url` → `_normalize` 补 `""`；未知 `pack_mirror_policy` 回落 `"auto"`；公益镜像失败/被拒/摘要不符自动清 `.part` 并回退到原有官方 GitHub / jsDelivr 分片 |
| 版式与可达性 | 「下载镜像」改 `expand=True`（720 px 下拉框最小宽降至 416 px 安全区内）；「自定义镜像前缀」仅选中 `custom` 时可编辑，切换其它选项时置灰但保留已填文本；`#customMirrorPrefix` 接入 `style.py` 的 32 px 焦点与禁用态 token |
| 搜索 | `search_keys` 与 `GeneralPage.keywords()` 补入 `gh-proxy`/`ghfast`/`ghproxy`/`公益镜像`/`自定义镜像`/`镜像前缀`；`settings_schema.py` 枚举同步为 `ALL_MIRROR_POLICIES` |
| 测试 | `test_petcore_github_mirrors.py`、`test_petcore_config_scope.py`、`test_petcore_settings_cli.py`、`test_petcore_pack_download.py`、`test_petcore_settings_assets_links.py`、`test_petcore_sprite_pack.py`、`test_petcore_update.py`、`test_petcore_market_install.py`、`test_petcore_url_install.py` |
| 未验证 | 126 MiB 完整素材包经公益站全量端到端耗时、macOS/Linux 真机设置页（本机 Windows 已做 offscreen+原生字体截图与真机网络探针） |

### 2026-11-15 — GPT-SoVITS 本地语音（4 个新键）

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | `speech_local_ref_audio`（≤512，默认空）、`speech_local_prompt_text`（≤500，默认空）、`speech_local_prompt_lang`（默认 `zh`）、`speech_local_text_lang`（默认 `zh`） |
| 归属 | 设置 →「语音」→「自定义 / 本地部署 TTS（HTTP）」；协议选「GPT-SoVITS（api_v2 POST /tts）」时可编辑，其它协议置灰但保留值 |
| 为什么准入 | 参考音频（音色）与它的文本只有用户知道，无法由应用推断；默认空 = 现有 openai/simple 协议行为不变 |
| 明确不加键 | 采样步数、切分方法（固定 `cut5`）、`media_type`（固定 wav）、`streaming_mode`（固定 false）都是实现参数 |
| 作用域 | 4 个键都是全局键（与既有 `speech_local_*` 一致）；`GLOBAL_CONFIG_KEYS` 与 `settings_schema.py` 已登记 |
| 保存语义 | 走既有差异写回（`CONFIG_KEYS` → `_on_changed`）；保存/取消/快照回滚由 `VoicePage` 统一处理，切协议不丢值 |
| migration / recovery | 旧配置无键 → `_normalize` 补默认；语言码只做字符集/长度清洗，服务端按自身版本拒绝并给出可见错误；缺参考音频时 provider 报「未配置」并回退 |
| 语义 | `gpt_sovits` 发 `POST /tts`（text/text_lang/ref_audio_path/prompt_text/prompt_lang/text_split_method/speed_factor/media_type/streaming_mode），产物固定 wav；缓存键含参考音频/参考文本/两种语言；请求仍 `direct_only=True` |
| 版式与可达性 | 参考音频 = 路径框 +「选择文件…」；参考文本单行；语言是「参考 / 合成」两个下拉同一行；非该协议整行置灰 |
| 搜索 | 行标题/提示自动进索引；页面 `keywords()` 已含「本地」「语音」 |
| 测试 | `test_petcore_speech_local.py`（请求体/缺参考音频/wav 后缀/缓存键/归一化/全局键）、`test_petcore_settings_voice.py`（行启用/写键/取消回滚）、`test_petcore_settings_cli.py`（schema 集合） |
| 未验证 | 真实 GPT-SoVITS api_v2 联调（缺 GPT/BERT/HuBERT/参考音频）；真实音色与 CPU 实时率 |

### 2026-11-03 — AI 表情包回复（`ai_meme_reply_enabled`）+ 提示词上限可见

| 项 | 本刀口径 |
|---|---|
| setting_id / 键 | `ai_meme_reply_enabled`（bool，默认 False）；`MAX_AI_SYSTEM_PROMPT=20000` 是代码常量（不是键） |
| 归属 | 扩展管理 → AI 对话 →「对话动作」卡，「朗读回复」之后 |
| 为什么准入 | 是否让桌宠用表情包接梗只有用户知道；默认关 = 不改变存量行为；提示词上限是既有 20000 契约的可见化，不新增键 |
| 明确不加键 | 目录、清单上限（60）、贴纸边长（240/160）、GIF 起播策略都是实现参数，不暴露 |
| 作用域 | `ai_meme_reply_enabled` 是全局键（与既有 `ai_*` 一致），所有宠共用同一份设置与彩蛋目录 |
| migration / recovery | 新键：旧配置无它 → `_normalize` 补 False；无迁移、无删除路径；提示词超限由设置页当场截断，`Config` 仍兜底截断并 warning |
| 语义 | 开启后主对话/快速对话追加清单，模型写 `[表情: …]`；runtime 只在清单内匹配并改成 Markdown 图片；历史消息剥掉图片语法；OCR/翻译/截图问答不受影响 |
| 版式与可达性 | 新增 1 行勾选 + 说明（含当前目录与张数）；沿用 `make_checkbox`/`add_row`，窄窗可换行；提示词编辑框上方计数器不新增行 |
| 搜索 | 行文案自动进索引；`keywords()` 补「表情包/斗图/梗图/GIF」 |
| 测试 | `tests/test_petcore_meme_images.py`（目录/清单/白名单/路径穿越）、`test_petcore_ai_mod.py`（prompt/收尾/历史/设置行）、`test_petcore_chat_ui.py`（本地图/GIF/围栏/远程）、`test_petcore_quick_chat.py`、`test_petcore_api_chat_stream.py`（工具调用）、`test_petcore_ai_persona.py`（上限常量/计数） |
| 未验证 | 真机 150%/200% DPI 下的 GIF 观感与多屏；大目录（>1000 张）清单扫描耗时只做本地探针，未在低配机实测 |


### 2026-11-01 — 数据目录 / 缓存目录可配置 + 素材包应用内下载

用户需求原文：「所有缓存、存放信息的路径要求可以可选存放位置，调整后自动将对应缓存移动到
调整后的位置」「在『常规』的两个素材包下载那里，点击 Github 下载先在设置页面显示下载进度
（默认路径为桌宠所在路径开个 tmp 文件夹），然后显示实时网速」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | **没有新增 `config.json` 键**。数据根/缓存根本身就是「配置文件放在哪」的答案，写进 `config.json` 会自相矛盾（搬走之后谁来读它）。改为独立的引导指针 `location.json`：常规安装 `%APPDATA%\dsh-pet-core\location.json`，绿色版 `<exe 目录>\location.json`，内容 `{"schema":1,"data_root":…,"cache_root":…}` |
| 归属 | 「常规 → 数据」卡片两行：「数据目录」「缓存目录」（路径只读框 + 更改位置… / 打开 / 清空缓存） |
| 为什么准入 | 装在哪块盘、要不要把几百 MiB 缓存从 C 盘挪走，只有用户知道；默认（不写指针）= 今天的 `%APPDATA%\dsh-pet-core`，未配置时行为逐字节不变 |
| 明确不加键 | 搬迁并发/块大小/校验方式属实现参数；`--root/--portable/--instance` 仍是 CLI 口，不进设置页 |
| 优先级 | `--root` > 指针 > 默认根；`--instance` 一律走默认根（多实例共享指针会互相抢数据） |
| 保存语义 | **命令不是偏好**：选目录 → 校验 → 复制（后台线程 + 进度/取消）→ 校验文件数与字节 → 写指针 → 提示重启。不进 `dirty()`/快照，取消设置窗不回滚（同签名面板）。指针只在**校验通过后**写，失败时旧目录不动 |
| migration / recovery | 指针缺失 = 默认根；指针损坏 → 记 warning、回落默认根、**不删不覆盖**坏文件；搬迁成功在新根写 `root-move.json`，下次启动后台删旧目录，删树前先保存并回写旧根里的指针文件（否则下次启动退化成空默认根）。日志 handler 进程内只配一次，所以改根必须重启，界面如实写「重启后生效」 |
| 缓存根范围 | 只接管 `cache/tts`、`market/downloads`、`updates/`、`packs/`；会话、记忆、feature-data、社区缓存、日志、市场索引/暂存仍在数据根 |
| 版式与可达性 | 两行都是 `expand=True`（纵向：标题/提示一行、路径框 + 按钮一行）；路径用只读 `QLineEdit`——长路径没有断点，`QLabel` 会把整页撑到 1010px 并触发横向滚动（实测过） |
| 素材包下载 | 两行素材包改为「GitHub 下载（应用内，进度条 + 实时网速 + 剩余时间 + 取消）/ 打开 GitHub / 夸克网盘」；默认落地 `<桌宠目录>/tmp`，不可写回落 `<数据目录>/tmp`；完成给「导入这个素材包」，不自动安装 |
| 测试 | `tests/test_petcore_roots.py`（29 例：指针优先级/坏指针/缓存默认/校验拒绝/复制校验/取消/任务写指针与 journal/清理保指针/设置页行）、`tests/test_petcore_settings_assets_links.py`（下载按钮不进浏览器、外链仍对、无草稿差异）、`tests/test_petcore_pack_index.py`、`tests/test_petcore_pack_download.py` |
| 未验证 | 跨盘搬迁的真实耗时与目标盘空间不足的失败路径未逐一实测（失败时旧目录不动、指针不写，有单测）；搬迁期间用户改的设置不会带去新根（文案已写「搬迁期间请不要改其它设置」） |

### 2026-10-29 — Q 弹弹性系数/次数/持续时间 + 左键穿透语义

用户需求原文：「新增可选弹性：弹性系数可调（弹的次数和持续时间），可关闭（不触发Q弹）」
「点击穿透只穿透左键……右键单点替换之前的左键单点，右键长按调出菜单，左键长按拖动」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | 新增每宠 `click_squash_bounces`（int 1–5，默认 1）、`click_squash_strength`（int 30–200，默认 100）；`click_squash_enabled`/`click_squash_ms` 已存在，本次把 `click_squash_ms` 在设置页暴露 |
| 归属 | 「互动与物理 → 点击与音效 → 点击 Q 弹」行下方三行（弹跳次数/弹性强度/持续时间），关闭 Q 弹开关时三行置灰 |
| 为什么准入 | 弹性观感是用户明确想调的偏好，应用无法自动推断；默认 1 次/100%/220ms 与旧观感逐位一致，未配置时行为不变 |
| 明确不加键 | 左键转发/长按阈值（`POINTER_DRAG_HOLD_MS`/`POINTER_MENU_HOLD_MS`）是交互实现参数，先不暴露；`click_through` 仍是既有全局键，**不新增**模式键 |
| 作用域 | 两个新键是**每宠**（不进 `GLOBAL_CONFIG_KEYS`）；`click_through` 仍是全局键，托盘一次作用所有宠 |
| migration / recovery | 旧配置缺键 → `_normalize` 补默认；坏数据按 `_number` 钳制（1–5 / 30–200）并取整；`SCHEMA_VERSION` 未变。取消/`discard_changes` 回滚三行 |
| 语义与实时性 | 设置页改动即时写入当前宠配置，下一次点击/碰撞即用新参数；关闭开关后 `EffectController.start_squash` 直接 return，点击/碰撞/撞岛/落地都不弹 |
| 左键穿透 | 开关文案改为「仅左键穿透：左键单击点下层，左键长按拖动；右键单击互动、右键长按菜单」。Windows 不再整窗 `WS_EX_TRANSPARENT`；转发点击是「松手时一次 down+up」，下层拖拽/框选不支持，提权窗口收不到合成输入（如实说明） |
| 版式与可达性 | 三行沿用 `SettingsCard.add_row`，窄窗不裁切；Q 弹开关 `toggled` 同步三行 enabled |
| 搜索 | `page_interaction.keywords()` 补「弹跳次数/弹性强度/持续时间」；Q 弹/穿透行文案自动进搜索 |
| 测试 | `tests/test_petcore_interaction.py`（几何/effect/设置读取）、`tests/test_petcore_pointer.py`（状态机）、`tests/test_petcore_platform_win.py`（转发/轮询）、`tests/test_petcore_settings.py`（三行/取消回滚）、`tests/test_petcore_config_scope.py`（默认值/钳制/每宠作用域） |
| 未验证 | 真实鼠标端到端（下层按钮/右键菜单/长按拖动）需本机实机验收；非 Windows 仍是旧整窗穿透，右键不可用 |

### 2026-10-28 — 全屏自动隐藏 + 角色重命名（第二批）

用户需求原文：「在常规设置中补充一下主分支的『全屏自动隐藏』功能」「主分支可以修改动画
角色的名称，在本分支也加上」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | 新增全局布尔 `auto_hide_fullscreen`（默认 **True**，同主分支 `pet/config.py:1138`）；新增全局字典 `character_aliases`（`{角色id: 显示名}`，值 ≤24 字符，空名=恢复默认） |
| 归属 | `auto_hide_fullscreen` → 「常规 → 桌宠」卡片，「开机自动启动」之后；`character_aliases` → 「常规 → 桌宠 → 角色」行的「重命名…」按钮 + 右键「切换角色」子菜单末尾的「重命名当前角色…」 |
| 为什么准入 | 两个都是**只有用户知道**的偏好：是否愿意在某些应用全屏时让桌宠消失、以及角色叫什么。应用无法推断，默认值（开/目录名）在未配置时仍可用 |
| 明确不加键 | 全屏判定参数（容差、QUNS 白名单、排除进程表）是**可由应用稳定推断的实现参数**，不设开关；重命名没有「别名列表/长度」之外的配置，24 字符上限是代码常量 `ALIAS_MAX_CHARS` |
| 作用域 | 两者都是**全局**（`GLOBAL_CONFIG_KEYS`）：进程只有一个全屏 watcher、一个角色目录，子宠设置页写的必须是同一份；`config-pet-N.json` 里不出现 |
| migration / recovery | 旧配置无键 → `_normalize` 补默认（`True` / `{}`）；坏数据（非 dict、值非字符串、含换行/控制字符、超长）逐项丢弃，不影响其它键；`SCHEMA_VERSION` 未变 |
| 语义与实时性 | 全屏开关勾掉即停表并立即恢复被自动隐藏的宠；重命名在菜单入口**立即落盘**（显式用户动作），在设置页入口跟随该页 `dirty()/confirm_save()/discard_changes()` 快照语义（取消恢复打开时的名字） |
| 版式与可达性 | 新增「全屏时自动隐藏」一行（纵向可达，720×500 下与「保存」按钮不冲突）；「角色」行由单下拉变成 `QComboBox + 重命名…` 横排（沿用 `import_row` 写法，无固定宽度）；非 Windows 上全屏行置灰并写清原因 |
| 搜索 | `page_search_texts` 自动收录新行/按钮文案；`keywords()` 补「全屏/自动隐藏/游戏/视频/fullscreen」「重命名/改名/别名」；「外观」「DIAGNOSTICS」「生成子宠」的「恰好命中 1 页」断言复跑仍绿 |
| 测试 | `tests/test_petcore_fullscreen_hide.py`（22 例：几何/状态机/配置/设置行/真 CoreHost 接线）、`tests/test_petcore_character_alias.py`（25 例：配置/显示/菜单/设置页）、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_coverage.py` |
| 未验证 | 独占全屏 D3D 游戏、钉住的 UWP/永在最前的窗口、真双屏未逐一实测（几何用两块屏矩形做单测）；改名后灵动岛胶囊上的角色名仍是建岛时取的（与切角色同一条既有边界，未在本次修） |

### 2026-10-28 — API 页出厂预填 DeepSeek + 常规页两个素材包外链

用户需求原文：「API 部分，学习主分支，我们在供应商和模型之类的地方的初始值先初始设为
deepseek 官网的内容，减少小白自己填写的步骤，小白只需要填 api 就行，可以在下面放一个
deepseek api 官网，并加一个跳转默认浏览器的按钮……在『角色资源包』下方添加两个模块，
每个模块有两个直接跳转对应链接的按钮，两个模块分别是『完整角色素材包』和『高清完整角色
素材包』」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | **没有新增任何持久化键**。API 页的改动只发生在「新建服务草稿」的初值（名称 / Base URL / Chat Path / 模型 / 视觉模型 / 余额协议）；两个素材包行只是外链按钮 |
| 归属 | 「API 与账户」右侧表单（新增「API 申请」行）；「常规 → 数据」卡片（`角色资源包` 之后追加两行） |
| 为什么准入 | 两条都是**命令**（打开浏览器、预填一次初值），不是偏好；按本门禁准入规则第 3 条不该新增配置键，也不该引入保存/取消语义。出厂默认值让「未保存任何服务」的首次体验只需要填 Key |
| 明确不加键 | 素材包 URL 是代码常量（`petcore/ui/external_links.py`），用户不可改、不落盘；API 预填值同样不进 `config.json`/`api.json`，用户改了才随「保存服务」写 `api.json` |
| 凭据边界 | 新增的外链按钮只 `QDesktopServices.openUrl`，本进程不发任何网络请求；API Key 仍只进钥匙串（owner `core.api`），`api.json` 里不出现 Key（新增测试断言） |
| migration / recovery | 无迁移：老用户已保存的服务按原样回显（`_populate` 走存储值）；`dirty()` 仍以「控件值 vs `_baseline`」判定，预填不会让页面一打开就是脏的；点「取消」没有新键可回滚 |
| 版式与可达性 | 新增行没有 `setFixedWidth`，按钮按文本自适应；720×500 下「保存服务」仍可达（`tests/test_petcore_settings.py:903-925` 复跑通过），窄窗沿用页面既有的横向滚动分支 |
| 搜索 | 两个素材包行的标题 / 按钮 / 提示文案自动进 `page_search_texts`；`GeneralPage.keywords()` 补 `素材包/下载/高清/网盘/github`，`ApiSettingsPage.keywords()` 补 `开放平台/API 申请`；「外观」「DIAGNOSTICS」「生成子宠」的「恰好命中 1 页」断言复跑仍绿 |
| 测试 | `tests/test_petcore_api.py`（预填默认值、只填 Key 能保存且 api.json 无 Key、开放平台按钮）、`tests/test_petcore_settings_assets_links.py`（两行位置/按钮/URL/搜索/无草稿差异）、`tests/test_petcore_settings.py`、`tests/test_petcore_settings_coverage.py`、`tests/test_petcore_pages_smoke.py` |
| 未验证 | 本机无真实 API Key，`deepseek-v4-flash` / `deepseek-v4-flash-vision-exp` 对用户账号是否有效未实测（模型行 hint 已写「如不支持可改成 deepseek-chat」的退路）；两个模块的 GitHub 按钮当前指向仓库根，换成独立素材页只改 `external_links.CHARACTER_PACKS_URL` |

### 2026-10-27 — 新增「语音」域 + 本地模型 provider + 关于页「致谢」分页/签名

用户需求原文：「把自言自语、报时等的语音生成全部加上，另外提供本地部署音频生成模型的接口
支持……在关于页设置一个致谢分页……加一个贡献者区……特别鸣谢……致谢区……感谢区（B 站
粉丝）……最后再加一个签名区」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | 新增全局：`speech_local_endpoint`（str，默认 `""`，仅 http(s)、不带 `?`/`#`）、`speech_local_protocol`（`openai|simple`，默认 `openai`）、`speech_local_path`（str，默认 `""`）、`speech_local_model`（str，默认 `tts-1`）、`speech_local_voice`（str，默认 `""`）、`speech_local_format`（`mp3|wav`，默认 `mp3`）、`speech_local_timeout`（5–120 秒，默认 30）、`speech_sapi_voice`（str，默认 `""`，SAPI 独立音色，不再与 Edge 共用 `speech_voice`） |
| 新增每宠键 | `self_talk_voice_enabled`（默认 true）、`self_talk_champion_enabled`（默认 true）、`self_talk_champion_chance`（0–100，默认 8）、`click_talk_voice_enabled`（默认 true） |
| 归属 | 新侧边栏「语音」（排在「互动与物理」之后）：后端链/音色/语速/音量/缓存、本地模型、在线 Key、试听；自言自语/点击台词的语音与彩蛋开关留在各自的内嵌页 |
| 为什么准入 | 后端与音色是长期偏好、无法由应用推断；本地服务地址/协议/模型是**只有用户知道**的部署事实；彩蛋概率是用户明确想调的频率。默认值让未配置时仍按 edge→sapi 工作 |
| 明确不加键 | 贡献者/粉丝/签名都不写配置：粉丝名单是随包快照 + `<data_root>/community` 缓存，签名是固定 PNG + 同名 `signature.json`，不参与设置保存/取消回滚（点「保存签名」即生效，界面写明） |
| 凭据 | 豆包/MiMo 的 `api_key` 与本地服务的可选 `api_key` 只进系统钥匙串（owner `speech.<provider>`）；B 站 SESSDATA 只进钥匙串（owner `community.bilibili`），界面/日志/诊断快照都不回显 |
| migration / recovery | 新键全部有 `DEFAULTS` 与 `_normalize`；旧配置缺键 → 补默认（本地 provider 因 endpoint 为空自动标记「未配置」并回退）；清空 endpoint 即停用本地后端；签名/粉丝缓存删除不影响应用启动 |
| 本地路由 | 本地 TTS 一律 `prefer_direct=True` + `allowed_schemes=("http","https")`，避免系统代理把 `127.0.0.1` 带走；缓存键包含 endpoint/protocol/path/model/format，换服务不会播旧音频 |
| 测试 | `tests/test_petcore_speech_local.py`、`tests/test_petcore_settings_voice.py`、`tests/test_petcore_say_sequence.py`、`tests/test_petcore_self_talk.py`、`tests/test_petcore_community_store.py`、`tests/test_petcore_community_service.py`、`tests/test_petcore_net_credits.py`、`tests/test_petcore_about_thanks.py`；设置页标题/分页顺序同步更新 |
| 未验证 | 本地 TTS 只验证了请求形状/缓存/回退，未在本机启动真实本地服务发声。B 站粉丝快照已于 2026-10-27 用浏览器登录态抓取（3950 条记录 → 3948 个唯一用户名，`petcore/community/data/fans.json` 86KB）；它是时间点数据，之后的新粉丝要靠关于页「刷新名单」（需 SESSDATA）或重跑 `scripts/fetch_community_credits.py --fans` 更新 |

### 2026-10-26 — 新增「音乐 → 播放器标题格式（高级）」+ 扩展管理页两轴弹性

用户需求原文：「音乐识别有问题……我们重写音乐识别功能。另外还有个小改进：让设置的
「扩展管理」页的两个轴都能随设置缩放适当调整，当前的显示范围就作为下限。」

| 项 | 内容 |
|---|---|
| setting_id / 键 | `music_title_format`（str，默认 `""`，≤120 字符） |
| 归属 | 扩展管理 → 音乐 → 「识别范围」卡内的最后一行（高级披露，`expand=True`） |
| search_aliases | 行内 `QLabel` 文案已含「播放器标题格式 / 窗口标题 / foobar」，搜索直接命中 |
| 为什么准入 | **只有用户知道**自己在播放器里配了什么窗口标题格式（titleformat 是播放器侧设置），应用无法推断；默认空 = 自动（不猜顺序）仍然可用 |
| 明确不加键 | 音频会话证据、窗口标题源本身**不设开关**：属「可由应用稳定推断的实现参数」，准入规则第 2 条不准入；不可用时自动降级为只看 SMTC，代价写进设置页说明 |
| 依赖 / 平台 | 仅 Windows 的窗口标题源用得到；非 Windows 上该行照常可见（无副作用，留空即无效） |
| migration / recovery | `_LEGACY_KEY_ALIASES` 把旧壳 `foobar_title_format` 搬到本键（同名优先）；旧配置无此键 → `_normalize` 补 `""` |
| 扩展管理几何 | 导航宽 / 浏览器高 / 页面内容宽改为弹性：**字号 13 时逐像素等于现值**（190 / 260 / 420 / 860），只往上长；窗口拉大时内容跟视口、浏览器吃满高度；实现见 `petcore/ui/settings/page_extensions.py` 的 `font_scale/nav_bounds/nav_width` 与 `style.nav_row_heights` |
| 版式与可达性 | `#settingsNav` / `#extensionsNav` 的字号与行高同源（`nav_row_heights`：13→34/32、18→39/37），避免 `ui_font_size` 只放大标签而导航被 min-height 切字；720×500 下导航仍 190、Mods 页横滚不超过改前（110px） |
| 测试 | `tests/test_petcore_extensions_geometry.py`（12 例：纯函数边界、填充高度、宽轴跟窗口、字号热切换、最小窗口不回退、其它页仍 860）、`tests/test_petcore_music_mod.py`（标题格式 round-trip / 诊断视图）、`tests/test_petcore_music_lyric_quality.py`（取词打分）；`tests/test_petcore_settings.py`、`tests/test_petcore_extensions_nav.py` 全绿 |
| 未验证 | 1280/1500 宽度下的观感需用户实机确认（自动化覆盖几何断言与截图，手感未自动判定） |

### 2026-10-26 — 新增「灵动岛 → 与桌宠碰撞」键 + 「指标段」加 C 盘剩余

用户需求原文：「灵动岛和桌宠的碰撞（原主分支的颠勺和相互碰撞）加回来；给灵动岛加一个可选的
C 盘剩余空间显示选项（性能占用要低）」。

| 项 | 内容 |
|---|---|
| setting_id / 键 | `island_collision`（bool，默认 `True`） |
| 归属 | domain「外观与交互」/ group「灵动岛」，紧跟在「贴边停靠」之后（同一 `SettingsCard`，不新开页/标签） |
| search_aliases | 文案已含「碰撞 / 桌宠 / 弹开 / 顶飞」，搜索按行内 `QLabel` 命中即可 |
| 为什么准入 | 是**偏好**（用户可能不想要桌面互动），低频、有可靠默认（主分支同款默认开）、无法自动推断 |
| 依赖 / 平台 | 无平台分支；关掉后胶囊不阻挡桌宠、岛恢复 1Hz 自动让位（旧行为） |
| preview_target / commit_policy | `_on_island_changed` → `changed` → `apply_island_settings` 实时生效；标题栏 X / 确定走 `_commit()` 落盘，「取消」/Esc 恢复快照（现有语义不变） |
| migration / recovery | 旧配置无此键 → `_normalize` 补 `True`（等同主分支行为）；无迁移、无删除路径 |
| 指标段新增成员 | `island_metrics` 加合法 id `disk`（`C 盘剩余`，默认**不勾**）：「指标段」复选组第 4 位（mem 之后、gpu 之前），`_island_metrics()` 的写入顺序同步；`config.ISLAND_METRIC_IDS` 与 `island.segments.BUILTIN_SEGMENT_IDS` 两处白名单同时加（只加一处会「能勾、保存后消失」且无测试红） |
| 默认值影响 | `DEFAULTS["island_metrics"]` 保持 `["cpu","mem"]`：升级用户不会凭空多出一个段 |
| 性能说明 | 磁盘段 5 秒一拍（钳 [5,60]），单次 `shutil.disk_usage`（GetDiskFreeSpaceEx，无磁盘 IO）实测 33µs；隐藏/细条/折叠/关段即停采（无定时器、无轮询） |
| 测试 | `tests/test_petcore_disk_segment.py`（36 例：格式化/采样/闸门/配置/卡片）、`tests/test_petcore_island_collision.py`（31 例：墙/反射/拍飞/闸门/无定时器）、`tests/test_petcore_settings.py` 现有设置页用例全绿；`ruff check pet/ tests/ petcore/` 通过 |
| 未验证 | 真鼠标手感的最终确认需用户实机拖一次（自动化覆盖几何/速度/反馈计数，见 PR 报告 A1–A6） |

## 批次记录

### 2026-10-29 — petcore：重置设置入口移植（命令类，无新增设置项）

本刀**不新增、不删除任何持久设置**：没有新键、没有默认值变更、没有迁移；改的是设置页的
命令入口与保存语义。证据见
[`PR-REPORT-PETCORE-NETWORK-MUSIC-RESET-TTS-2026-10-29.md`](PR-REPORT-PETCORE-NETWORK-MUSIC-RESET-TTS-2026-10-29.md)。

| 项 | petcore 口径 |
|---|---|
| 准入判断 | 重置是**命令不是偏好**（本文准入规则第 1 条的反例：一次性动作、没有持久值），所以不进设置条目、不加配置键；沿用 2026-10-17 的既有结论——侧栏命令类控件**不进搜索索引**，落点在侧栏底部 |
| 作用域 | petcore 与主分支存储布局不同：主宠的全局键与本宠键同在 `config.json`，子宠本宠键在 `config-pet-N.json`。因此两个按钮是**两组键**（`GLOBAL_CONFIG_KEYS` ∩ `DEFAULTS` vs `DEFAULTS − GLOBAL_CONFIG_KEYS`），不是两个文件；主宠页两个按钮各管一半，谁都不覆盖谁 |
| 保留项 | `active_pets`、`positions` 任何作用域都不重置；「重置本宠」另保 `character`/`rx`/`ry`/`screen_name`（身份与位置是这只宠的存在本身，同主分支 `reset_slot_profile` 口径）；未登记键（`extra`）不动 |
| 不碰的东西 | `api.json`（服务规格）、系统钥匙串（API Key）、开机自启（petcore 是纯注册表状态，没有配置键）——确认框正文逐条写明 |
| 确认框 | `QMessageBox.Warning`，「重置」是 DestructiveRole、**默认键与 Esc 都落「取消」**；两个作用域两套文案，按钮标签自己写作用域（不靠 tooltip 猜） |
| 关闭语义 | 重置已落盘 → **直接 `done(Accepted)`**，跳过 `_commit()` 与 `reject()` 的快照回滚。petcore 的 X 关闭=保存、取消=回滚快照，任何一个都会把旧控件值写回去（=重置白做） |
| 失败路径 | 写盘失败 `reset()` 回滚内存并弹「无法写入配置：…」，窗口不关；全局作用域额外 `pets.sync_shared_settings()` + `reload_menu()`，二者失败只记 warning、不掩盖重置结果 |

准出对应：契约（无新键 / 无迁移 / 失败路径明确）✓；TDD（`tests/test_petcore_settings_reset.py`
8 例 + `tests/test_petcore_settings.py` 6 例，先红后绿）✓；布局（720×500 最小窗口 × 13/18px
两种字号下两枚按钮都落在侧栏视口内且可见、导航仍有高度——**几何断言有，真机截图未做**）；
跨平台（纯 Qt 文案与键级操作，无平台分支）✓；文档（本节 + L124 + PR 报告 + `INDEX.md` 登记）✓。

### 2026-10-31 — petcore 反馈批次 2：音频设备 / 直播色键 / ASR 实时 / 自语每日

本刀新增 10 个持久键，均为**有稳定默认值的偏好**（诊断/一次性命令不进设置）。
逐键准入与迁移见下表；设置落点、搜索别名与保存语义见各行。

| 键 | 默认 | 作用域 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|
| `music_audio_device` | `""` | 全局 | primary | 空=跟随系统默认；手选端点拔掉时 runtime 回退默认并记一条 warning，不写配置 | 音频输出 / 输出设备 / 耳机 |
| `music_audio_device_name` | `""` | 全局 | primary | 仅 UI 回显；端点 id 仍在 `music_audio_device`，名字不参与采样 | 输出设备 |
| `asr_device_name` | `""` | 本宠 | primary | 仅 UI 回显；`asr_device` 已有整数索引 | 麦克风 |
| `asr_stream_enabled` | `True` | 本宠 | primary | 关闭后不产生 partial，停止后仍做一次完整识别 | 实时 / 预览 / 字幕 |
| `asr_partial_interval_ms` | `800` | 本宠 | advanced | 400–3000；sapi 实际钳到 ≥1500ms，避免短进程排队 | 刷新间隔 |
| `stream_capture_keycolor` | `False` | 全局 | primary | 为真时 normalize 强制 `stream_capture_mode=True`；关模式必须先关本键（否则被强制翻回） | 色键 / 绿幕 / OBS / 直播 |
| `stream_key_color` | `#00FF00` | 全局 | primary | 只接受 `#RRGGBB`，非法值归一为默认；空/坏值不阻止启动 | 色键颜色 / 绿幕 |
| `self_talk_daily_enabled` | `True` | 本宠 | primary | 每日句失败回退普通候选；状态文件坏/缺失按未说处理 | 每日一句 / 今日台词 |
| `self_talk_daily_texts` | 12 句 | 本宠 | primary | 每行一条；空池回退 `self_talk_texts`，不阻断自语 | 每日台词池 |
| `self_talk_daily_sequence` | `False` | 本宠 | advanced | 为真时按 `\|`/换行/句号拆段走 `say_sequence`；显示失败不标记已说 | 连说 / 多气泡 |

**迁移 / 兼容**

- 全部为**新增键**：老配置没有它们 → 取默认；没有旧键/旧入口/旧别名需要去向。
- `stream_capture_mode` 仍是布尔键（老值原样可用）；`stream_capture_keycolor` 只叠加模式，
  关闭时先清 keycolor 再清 mode，避免 normalize 的强制关系把「关闭」翻回 true。
- 音频/ASR 设备名只用于回显，拔设备/换设备不会写脏配置。

**准出对应**

1. **契约**：上述键、默认、作用域、依赖与失败路径；直播/音频/ASR 均实时作用到宿主，
   取消/关闭按设置窗快照回滚（`AppearancePage.discard_changes` 已含三键）。
2. **TDD**：`test_petcore_music_audio_device.py`、`test_petcore_music_mod.py`、
   `test_petcore_capture_probe.py`、`test_petcore_stream_mode.py`、
   `test_petcore_settings_voice.py`、`test_petcore_settings.py`、
   `test_petcore_self_talk_daily.py` 覆盖默认、round-trip、取消回滚、坏值归一与设备回退。
3. **布局/可访问性**：新行都在既有 `SettingsCard.add_row` / `expand=True` 口径内，
   标签与可访问名可搜索；窄窗不新增横向固定宽度（设备下拉 220px，自检按钮可换行）。
4. **跨平台**：音频端点/直播读回仅 Windows；非 Windows 分别返回空端点/`supported=false`，
   设置行保留并说明原因（不创建伪控件）。
5. **文档/视觉**：本记录 + L141 + PR 报告 + `INDEX.md` 登记；直播三选一与色键颜色
   在真机 1100×800 / 720×500 由设置页几何测试覆盖，OBS 真机截图未做（见报告）。

### 2026-10-31 — petcore 反馈批次 3：音频输出 / 每日池 / 分段下载 / 互通与人格记忆

本刀新增/变更的持久键。`im_qq_*` 是 mod 的 `config.extra` 键（无 DEFAULTS 类型，值上限
4KB/总量 64KB）；其余进 core `DEFAULTS`，全局键同时进 `GLOBAL_CONFIG_KEYS`。

| 键 | 默认 | 作用域 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|
| `audio_output_device` | `""` | 全局 | primary | 空=跟随系统默认；手动设备不存在时静音且不回退（`AudioRoute.mode=missing`），配置不写脏；无 QtMultimedia=unavailable | 音频输出 / 输出设备 / 耳机 / 外放 |
| `audio_output_device_name` | `""` | 全局 | primary | 仅回显；设备 id 在上一键，名字不参与路由 | 输出设备 |
| `self_talk_daily_count` | `12` | 本宠 | primary | 1–24；当天抽完回退普通自语 | 每天几句 / 每日一句 |
| `self_talk_daily_texts` | `[]`（原 12 句） | 本宠 | primary | **默认语义变更**：空=随包 1200 句池；旧默认 12 句在 normalize 识别为「未自定义」→ `[]`；用户改过任一句则保留自定义 | 每日台词 / 自定义台词 |
| `market_download_connections` | `4` | 全局 | advanced | 1–8；1=旧单流；分段失败自动回退单流一次 | 下载连接数 / 分段下载 |
| `market_download_sources` | `"auto"` | 全局 | advanced | `auto|ordered|race`；多源时竞速，单源不额外探测 | 下载源 / 镜像 |
| `ai_web_search_engines` | `["baidu","duckduckgo"]` | 全局 | primary | 多引擎扇出 + URL 去重；空=只用 `ai_web_engine`；单引擎失败继续下一个 | 多引擎 / 搜索引擎 / 联网 |
| `ai_web_search_max_sources` | `4` | 全局 | advanced | 1–8；合并后交给模型的最多来源数 | 来源数 / 引用 |
| `ai_web_search_page_chars` | `12000` | 全局 | advanced | 2000–40000；读页正文上限，越大越慢 | 正文上限 / 网页正文 |
| `chat_dsh_mode` | `False` | 全局 | primary | 聊天窗的 DSH 模式：开=侧栏出现「DSH 对话」分组 + 共享 SSE 常驻（审批在 AI 视图也收得到）；关=分组隐藏、当前会话回落最近 AI 对话 | DSH 模式 / DSH 分组 / 侧栏 |
| `chat_dark_mode` | `False` | 全局 | primary | 只影响对话窗（侧栏/标题/消息/输入区/DSH 视图）；标题栏月亮按钮与设置页是同一个开关；无持久化失败路径（保存失败只记日志，界面保持当前态） | 深色 / 夜间 / 暗色 / 主题 / 对话窗外观 |
| `dsh_memory_inject` | `True` | 全局 | primary | 为真时 DSH prompt 带 `context.memory`（内部 system，不进历史） | DSH 记忆 / 互通 |
| `ai_memory_share_channels` | `True` | 全局 | primary | AI 的 `pet` 与 DSH 的 `dsh` 主人私聊通道互见；关=退回严格 scope（只 `shared` 跨通道）；QQ 始终隔离 | 共享记忆 / 跨通道 / 记忆可见性 |
| `ai_memory_import_dsh` | `True` | 全局 | primary | 只读全部外部记忆源：`<data_root>/memory/facts.jsonl`（dsh.memory）、`<workspace>/.dsh-meow/memory.db`（meow-memory）、身份接力 `facts.jsonl`、feiyu `sessions/<sid>/log.jsonl`；关=不新增镜像，已有保留；源缺失只显示「未找到」 | 外部记忆同步 / dsh.memory / meow-memory / 身份接力 / feiyu |
| `ai_memory_identity_dir` | `""` | 全局 | advanced | 空=`~/.dsh/identity-memory`；只读其中的 `facts.jsonl`，不写回；坏行只标「部分读取」，不删除已有镜像 | 身份接力 / identity memory / 只读 |
| `ai_memory_feiyu_root` | `""` | 全局 | advanced | 空=先读 `~/.dsh/feiyu-memory-root.json` 的 `root`，再退回 `~/.dsh/feiyu-memory`；只读 `log.jsonl`，不写回 | feiyu 记忆 / 叙事 / 日结 / 只读 |
| `ai_memory_feiyu_session` | `"__default__"` | 全局 | advanced | 读取哪个 feiyu 会话日志；空值归一化为 `__default__`，与 feiyu 的 sharedMemory 默认库一致 | feiyu 会话 / session |
| `dsh_persona_inject` | `True` | 全局 | advanced | 预留给人设注入；当前 DSH 只注入记忆，人设仍由 DSH preset 决定 | DSH 人设 |
| `dsh_history_limit` | `200` | 全局 | advanced | 20–500；DSH 历史回放条数上限 | DSH 历史 |
| `im_qq_enabled` | `False`（extra） | 全局 | primary | 默认关；缺 webhook/凭据端口时只通知不启动 | QQ / OneBot |
| `im_qq_api_base` | `""`（extra） | 全局 | primary | 空=只监听不发送；非法地址发送失败会冒泡 | OneBot API |
| `im_qq_webhook_port` | `8790`（extra） | 全局 | advanced | 1024–65535；端口占用启动失败可见 | webhook / 端口 |
| `im_qq_webhook_path` | `/onebot`（extra） | 全局 | advanced | 必须与网关 POST 路径一致 | webhook |
| `im_qq_reply_mode` | `"notify"`（extra） | 全局 | primary | `off|notify|ai`；`dsh` 自动回复留待下一版 | 自动回复 / 回复模式 |
| `im_qq_notify_bubble` | `True`（extra） | 全局 | primary | 收到消息冒气泡；群聊只显示前 120 字 | 气泡 / 通知 |
| `im_qq_allowed_groups` | `[]`（extra） | 全局 | primary | 空=忽略所有群消息；非空按群号白名单 | 群白名单 |
| `im_qq_allowed_users` | `[]`（extra） | 全局 | primary | 空=忽略所有私聊 | 私聊白名单 |

**凭据**：`im.qq/access_token`、`im.qq/webhook_token` 只进钥匙串；`config.json`/`api.json`
不出现。webhook token 首次启动自动生成，设置页只显示「自动生成」。

**迁移 / 兼容**

- `self_talk_daily_texts` 的默认值从 12 句改成 `[]`：旧配置里的**原样 12 句**被 normalize
  识别为 `[]`；用户真编辑过的列表保留。没有新增迁移标记文件，因为这是值级幂等判断。
- 会话 schema 1→2 的迁移不属于「设置键」，见 L146 与 `docs/INTEROP-ARCHITECTURE.md`。
- `audio_output_device` 与 `music_audio_device` 是两个键：前者控制桌宠发声，后者只控制
  音乐识别采样设备；设置页 hint 已写明。

**准出对应**

1. **契约**：上表键、默认、作用域、失败路径；音频路由实时扇出到所有宠物窗 + AudioAdapter；
   分段下载配置实时被下一次安装读取；DSH/QQ 设置页保存/取消按各自页面语义。
2. **TDD**：`test_petcore_audio_output.py`、`test_petcore_self_talk_daily.py`、
   `test_petcore_net_ranged*.py`、`test_petcore_market_download_segmented.py`、
   `test_petcore_interop_memory.py`、`test_petcore_memory_service.py`、`test_petcore_dsh.py`、
   `test_petcore_webhook.py`、`test_petcore_qq_mod.py`、`test_petcore_websearch.py` 覆盖默认、
   round-trip、取消回滚、坏值归一、缺失设备静音、200 回退单流、审批 410、去重与白名单。
3. **布局/可访问性**：音频输出行在「语音」顶部，设备下拉 + 刷新按钮 + 状态行；
   每日池预览是编号列表 + 句数 + 明天再看 + 折叠自定义；QQ 设置页各行均 `expand=True`，
   搜索别名覆盖 QQ/OneBot/群白名单/私聊白名单/令牌。
4. **跨平台**：音频端点/直播读回仅 Windows，非 Windows 返回空端点并保留设置行；
   QQ webhook 只绑 127.0.0.1；无 QtMultimedia 时音频路由 `unavailable` 保持旧行为。
5. **文档/视觉**：本节 + L144–L148 + `PR-REPORT-FEEDBACK-BATCH3-2026-10-31.md` +
   `INTEROP-ARCHITECTURE.md` + `INDEX.md` 登记；离屏截图见 `.scratch/daily/` 与
   `.scratch/capture_market_progress.py` 产物。

### 2026-11-01 — petcore 批次 5：闲置降帧（`idle_low_fps_enabled`）

| 键 | 默认 | 作用域 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|
| `idle_low_fps_enabled` | `True` | 本宠 | primary | 30 秒无交互后动画隔帧播放（帧序列 divisor=2，24→12fps；用户 2x 播放时 48→24fps）。点击/拖动/滚轮/右键菜单/手动播放/取消隐藏立即恢复全速；锁屏、拖拽、探头、击飞期间不降帧；关闭后只保留 1Hz 门控检查（常数开销），不调用 divisor。新增键，老配置取默认；无旧键/旧入口迁移。与主分支默认（关）相反：本批按用户「静息 CPU 还能降吗」的明确要求默认开，设置页可关。 | 闲置降帧 / 省电 / CPU / 卡顿 |

### 2026-11-01 — 素材包下载镜像策略（`pack_mirror_policy`）

用户需求原文：「能否在下载的时候使用镜像之类的？」

| 项 | 内容 |
|---|---|
| 键 | 全局 `pack_mirror_policy`：`auto`（默认）/ `mirror` / `github`，非法值归一为 `auto` |
| 归属 | 「常规 → 数据 → 下载镜像」（素材包两行之后） |
| 为什么准入 | 同一份包有两套源，快慢取决于用户所在网络（GitHub 直链快但会抖、jsDelivr 镜像慢但通）；哪个更好只有用户所在地知道，应用无法稳定推断 |
| 明确不加键 | 连接数（沿用市场页的 `market_download_connections`）、分段大小、超时都是实现参数 |
| 语义 | 只决定**先试哪套**：任何一套失败都会自动换另一套，所以三个取值都不会让下载彻底不可用 |
| 实时性 | 下拉即写配置 + `changed`；「取消」按快照回滚（同本页其它开关） |
| 搜索 | 行内文案 + `search_keys`（下载镜像/镜像/mirror/jsdelivr/加速/源）自动进索引 |
| 测试 | `tests/test_petcore_pack_download.py`（`policy=mirror` 先分片、`policy=github` 不碰分片、未知值按 auto）、`tests/test_petcore_settings_assets_links.py`（写入/回滚/搜索）、`tests/test_petcore_config_scope.py`（归一化与全局作用域） |


### 2026-11-13 — petcore 反馈批次 4：新增 6 个键（朝向 / 岛按钮 / 气泡风格 / 岛全屏 / 拖动倾斜）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `anim_facing_default` | `"left"` | 本宠 | 外观与交互 → 大小与外观 →「动画朝向 → 素材默认朝向」 | primary | 生成出来就朝右的自定义角色改成 `right`；只影响镜像，不改移动/转向数学。非法值归一为 `left`。新增键，老配置取默认。 | 动画朝向 / 左右反了 / 镜像 / facing |
| `anim_facing_groups` | `{}` | 本宠 | 同上「分组朝向」（待机/移动/转向/点击/拖拽/其他动作） | advanced（同一卡内六个下拉，全默认时无副作用） | 组覆盖优先于默认；「跟随默认」= 不写键；未知组/非法值归一化丢弃。 | 分组朝向 / 待机朝向 / 拖拽朝向 |
| `island_show_toggle_button` | `True` | 全局 | 外观与交互 → 灵动岛 →「显隐桌宠按钮」 | primary | 关掉后卡片只留刷新余额/设置/清除消息；点击走 `CoreHost._toggle_pet_visible`。写配置即 `changed`，取消按快照回滚。 | 灵动岛 / 显隐桌宠 / 隐藏按钮 |
| `self_talk_bubble_style` | `"classic_top"` | 本宠 | 互动与物理 → 点击台词/自言自语 →「气泡」卡 | primary | 五条预设白名单；下一句气泡生效（`PetWindow.say` 每次都同步）。旧壳同名键已补进迁移别名，升级保留用户选择。 | 气泡类型 / 气泡样式 / 水泡 / 玻璃 / 纸感 / 暖黄 |
| `island_hide_fullscreen` | `False` | 全局 | 外观与交互 → 灵动岛 →「全屏时隐藏」 | primary | 与 `auto_hide_fullscreen` 共用探测器：任一开着就起表；宠物隐藏由 `set_hide_pets(auto)` 单独门控。默认不勾 = 保持升级前行为；非 Windows 置灰。 | 灵动岛 / 全屏 / 自动隐藏 |
| `drag_lean_enabled` | `True` | 本宠 | 互动与物理 → 拖拽与投掷 →「拖动倾斜」 | primary | 关掉后 `MotionController` 不积分倾角；只影响渲染，不改拖拽/抛掷位置。 | 拖动倾斜 / 牵引 / 旋转 / lean |

准出对应：每个键都有默认值 + 归一化 + 持久化 round trip（`tests/test_petcore_anim_facing.py`、`tests/test_petcore_settings.py`、`tests/test_petcore_isle*`、`tests/test_petcore_fullscreen_hide.py`、`tests/test_petcore_drag_lean.py`、`tests/test_petcore_bubble_styles.py`）；取消/关闭按打开时快照回滚（`discard_changes`）；新增键都不改变既有键的默认值与迁移。全局/本宠归属由 `GLOBAL_CONFIG_KEYS` 与现有 `ScopedConfig` 路由决定，没有第二份真值。


### 2026-11-13 — petcore 反馈批次 5：新增 5 个键（气泡回退 / 倾斜强度 / 工作锁 / 手机版 / 键盘控制 / 回收站）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `drag_lean_strength` | `30` | 本宠 | 互动与物理 → 拖拽与投掷 →「倾斜强度」 | primary | 0–100；0 关闭，100% = 24°，默认 30% ≈ 7.2°。只影响渲染倾角，不改拖拽/抛掷位置。 | 拖动倾斜 / 倾斜强度 / 牵引 / lean |
| `work_animations_only` | `True` | 本宠 | 互动与物理 → 动画 →「工作时只播工作动画」 | primary | `notify_agent_state("working")` 时只选 `GraphType.WORK` 的 `B_LOOP`；当前角色没有 work 素材时保持 idle，不伪造；拖拽/探头/甩飞/锁屏不锁。 | 工作动画 / 工作时 / 只播工作 / work |
| `chat_layout` | `"desktop"` | 全局 | AI 对话 → 对话窗外观 →「窗口布局」 | primary | `desktop|phone`；手机版是单栏 + 会话抽屉 + 底部视图 chips。下次打开对话窗生效；标题栏手机图标可立即重建窗口。 | 对话窗布局 / 手机版 / phone / chat layout |
| `chat_trash_retention_days` | `30` | 全局 | AI 对话 → 对话窗外观 →「回收站保留天数」 | primary | 0–365；0 = 不自动清理。删除会话先进回收站；`_ensure`/建窗时 `purge()` 一次，不新增常驻定时器。 | 回收站 / 删除恢复 / 保留天数 / trash |
| `hotkey_keyboard_move` | `"Ctrl+Alt+M"` | 全局 | 外观与交互 → 交互 →「键盘控制快捷键」 | primary | 至少一个修饰键；注册失败必须设置行/气泡可见（本行已回填 `(ok, message)`）。控制模式本身是会话态，不落盘。 | 键盘控制 / WASD / 方向键 / 控制移动 / hotkey |

准出对应：`test_petcore_settings.py`（倾斜强度/工作锁/键盘快捷键行）、
`tests/test_petcore_chat_phone.py`（布局切换/手机骨架/对比度）、
`tests/test_petcore_chat_trash.py`（回收站/保留天数）、
`tests/test_petcore_work_animations.py`、`tests/test_petcore_keyboard_drive.py`、
`tests/test_petcore_settings_cli.py`（schema 集合与写入校验）。取消/关闭仍按打开时快照回滚；
`chat_layout`/`chat_trash_retention_days` 在 AI 对话扩展页内，扩展未安装时仍可通过
`petcore settings set` 写入。


### 2026-11-14 — petcore 反馈批次 6：新增 1 个键（朋友的酒模式）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `music_buddy_wine_mode` | `False` | 全局 | 音乐 → 播放与唱歌 →「朋友的酒模式」 | primary | 识别到音乐时每秒压缩回弹一次；暂停/停止即停；强度/次数沿用 `click_squash_*`。拖拽/抛掷/探头/击飞不叠加第二套形变。只影响渲染，不改动画与位置。 | 朋友的酒 / Q弹 / 压缩 / 回弹 / 音乐 / music |

准出对应：`tests/test_petcore_buddy_wine.py`（playing 每秒一次、关闭不发、暂停不发、
接管态 no-op）、`tests/test_petcore_settings_cli.py`（schema/CLI 可见）、
`tests/test_petcore_settings.py`（音乐设置页复选框）。扩展未安装时仍可用
`petcore settings set music_buddy_wine_mode true` 写入全局配置。


### 2026-11-15 — petcore 反馈批次 7：新增 1 个键（朋友的酒 BPM）

| 键 | 默认 | 作用域 | 归属行 | 披露 | 依赖 / 失败路径 | 搜索别名 |
|---|---|---|---|---|---|---|
| `music_buddy_wine_bpm` | `132` | 全局 | 音乐 → 播放与唱歌 →「弹跳节奏」 | primary | Q 弹节流间隔 = `60 / bpm` 秒，范围 60–200，越界/非法值钳制；只在「朋友的酒模式」开启且识别到在播时生效。只改节奏，不改动画/位置；暂停/停止不发。 | 朋友的酒 / BPM / 弹跳频率 / Q弹 / 压缩 / 回弹 / 音乐 / music |

准出对应：`tests/test_petcore_buddy_wine.py`（132 BPM 默认、60/200 边界、暂停不发、接管态 no-op）、
`tests/test_petcore_music_mod.py`（manifest 1.4.0）、`tests/test_petcore_settings_cli.py`（schema 集合/类型/范围）。
扩展未安装时仍可用 `petcore settings set music_buddy_wine_bpm 140` 写入全局配置。
