# 写文件授权三档做到端到端（4.5.0 收尾，2026-10-31）

**一句话**：`chat_agent_write_trust_mode` 成为真正的持久授权键（出厂默认 `always`，可改
`workspace` / `confirm`），**全部 11 个写工具**过同一层授权、助手面板有真确认卡、定时任务
在需要确认的那一步可读地 fail-closed、设置页只有一个三态入口且即时写盘。

上一批（`docs/PR-REPORT-WRITE-TRUST-2026-10-31.md` + `-WIRING-`）把内核与接线做完了但档位
**没有落盘载体**：`write_authorization()` 恒返回 `DEFAULT_WRITE_TRUST`，用户在界面上没有
任何选择；`fs_mkdir` / `fs_copy` / `fs_delete` / `fs_restore` / `fs_batch` /
`fs_office_edit` / `fs_pdf_create` 七个写工具**完全没过授权层**。本批把这两件事都关掉。

---

## 一、修改文件说明

### 1. 本批新增的文件（行数为 `wc -l` 实测）

| 文件 | 行数 | 作用 |
|---|---:|---|
| `pet/assistant/write_confirm.py` | 461 | 写文件确认卡 + 跨线程桥（工具线程阻塞等、GUI 线程建卡、超时/关窗/取消一律"不允许"） |
| `tests/test_write_trust_end_to_end.py` | 657 | 写授权端到端判据（110 条：默认档不变、三档真值、拒绝/无面/抛错、全部工具覆盖、落盘才生效、脏值/缺键、生产链路形状） |
| `tests/test_write_confirm_ui.py` | 419 | 确认卡与接线判据（16 条：默认方向、Esc/Enter、程序化点击不授权、跨线程、超时、取消、面板路由、设置页唯一入口） |
| `tools/write_trust_shot.py` | 221 | 真机截图探针（`QT_QPA_PLATFORM=windows`；三档尺寸 × 三档档位 + 真面板设置页 + 三张确认卡 + 执行确认卡对照） |
| `tools/write_trust_perf.py` | 292 | 性能实测探针（授权判定 / 确认卡 / 抽屉构造 / 常驻资源），输出 JSON 直接进 §二 |

### 2. 本批改动的既有文件

> **口径说明（先说清楚，避免读者把它当成"本批 diff"）**：这份工作树里同时存在**此前若干批
> 未提交**的改动，而且 `pet/chat/agent_patch.py` / `fs_directory_ops.py` / `ooxml_edit.py` /
> `pdf_document.py` 四个写面工厂**本身还没入库**（`git status` 里是 `??`）。因此
> `git diff --numstat` 给的是"工作树 vs HEAD"的**合并**数字（例：`pet/assistant/panel.py`
> 显示 `+6260/−578`，其中本批只有 §2.9 那一段）。**本批单独的增删行数无法从仓库里量出来**
> ——这一点如实记在 §四「未验证点」，不编数字。下面给的是**可逐条核对**的三样东西：当前
> 文件行数、本批新增/改写的**块**及其行跨度（`grep -n` 可复现）、以及每处改动的原因。

| 文件（当前行数） | 本批改动的块（行号可 `grep -n` 复现） | 改了什么 + 为什么 |
|---|---|---|
| `pet/config.py`（3116） | ① `WRITE_TRUST_MODES` / `DEFAULT_WRITE_TRUST_MODE`=`always` / `STRICTEST_WRITE_TRUST_MODE`=`confirm`（929–960）；② `_clean_write_trust_mode` 944–966（23 行）；③ `_AUTHORIZATION_RULES` 967–972（6 行，**键 → (cleaner, 出厂默认)** 一张表）；④ `_clean_authorization` 973–978、`_default_authorization` 979–984、`_authorization_from` 985–991；⑤ `_AUTHORIZATION_KEYS = frozenset(_AUTHORIZATION_RULES)`（由表推出）；⑥ 出厂默认 `"chat_agent_write_trust_mode": "always"`；⑦ reload 白名单 +1 键、reload 授权键统一走 `_authorization_from`、`_normalize_pet_settings` +1 键、`set()` 归一列表 +1 键；⑧ `_record_persisted_authorization` / `_withdraw_persisted_authorization` 按 key 取 cleaner | **① 三档要有落盘载体**（用户可选）；② **缺键 ≠ 脏值**：缺键取出厂默认（升级用户盘上没有这一行 ≠ "用户要逐条确认"），脏值/读失败取最严——这两件事以前看不出来，因为执行的默认与最严恰好都是 `confirm`；③ **每个键各配 cleaner**：把执行的两档 cleaner 套到写档位上会把 `workspace` 读成 `confirm`（功能悄悄降级），反过来更糟。`_AUTHORIZATION_KEYS` 由规则表推出，键集合与 cleaner 表从此不可能漂。 |
| `pet/chat/exec_trust.py`（617） | ① `WRITE_TRUST_KEY`（140）；② `write_trust_persisted` 265–315（51 行）；③ 模块文档「写授权今天没有独立的落盘载体」整段重写；④ `DEFAULT_WRITE_TRUST`/`STRICTEST_WRITE_TRUST` 注释重写 | 档位**只读已落盘那一份**（`Config.persisted_get`，与 `trust_active` 同一条"先落盘、后生效"口径）。**三种"读不到"分清**：对象没有读口（不携带策略）→ 出厂默认；读崩 → 最严；读到脏值 → 最严。 |
| `pet/chat/agent_write.py`（2531） | ① `WRITE_KIND_AUTO`/`WRITE_KIND_BATCH` + `_KIND_SEVERITY` + `_BATCH_OP_KINDS`（2028–2056）；② `WRITE_TOOL_KINDS`（11 个工具，2060–2080）；③ `WRITE_TOOL_EXEMPT`（`fs_undo` + 一句理由，2082–2087）；④ `_WRITE_TARGET_ARG`（2088–2102）；⑤ `_flag_true` 11 行、`_kind_fs_write` 12、`_kind_fs_patch` 7、`_kind_fs_batch` 23（2103–2155）；⑥ `_KIND_OF`（2157–2163）；⑦ `_target_for` 20 行、`write_kind_and_target` 改写 22 行、`_admissibility_error` 23 行；⑧ `authorize_write_tools` 23 行 + `_guard_write_tool` 28 行（2347–2397）；⑨ `write_tools` 改成"造表 → 一次收口"，工具描述里删掉"写之前不用问"这句假话 | **⑨ → 一个收口**：五个写面工厂都把**自己整张表**交给 `authorize_write_tools`，谁在 `WRITE_TOOL_KINDS` 里谁就被包；未登记的写工具在装配时记一条警告（不是静默放行）。**危险类按工具分**：`fs_delete` = move（源位置就没了）、`fs_batch` = 这一批里**最危险**的那一步、`fs_patch` 的 `dry_run` = 不判定（一字节都不写）、`fs_pdf_create`/`fs_copy`/`fs_mkdir`/`fs_restore` = create。 |
| `pet/chat/agent_patch.py`（750） | 删掉 `_dispatch` 与 `_authorized` 调用，改 `authorize_write_tools(...)`；`_truthy` 保留（`fs_patch` 自己的干跑分支仍用它） | 干跑不过授权层的判据从"这里 if 一下"变成"`_kind_fs_patch` 返回 None"，与其它工具**同一个形状**（少一处手写分支 = 少一处漂移）。 |
| `pet/chat/fs_directory_ops.py`（1526） | `directory_tools(root, roots=(), *, trust=None, confirmer=None, record_dir="")` + 尾部 `authorize_write_tools(...)` | **这一族以前完全没过授权层**（`fs_delete` 能把东西移进删除区、`fs_batch` 一次做好几件）。现在五个工具一个不落。 |
| `pet/chat/ooxml_edit.py`（1891） | `office_tools(root=None, roots=(), *, trust=..., confirmer=..., record_dir="")` + `authorize_write_tools` | 改单元格/幻灯片文字 = **覆盖**用户已有文件。 |
| `pet/chat/pdf_document.py`（611） | `document_tools(root=None, *, trust=..., confirmer=..., record_dir="")` + `authorize_write_tools` | 生成 PDF = **新建**（目标已存在就拒），`workspace` 档下不问。 |
| `pet/chat/agent_tools.py`（2894） | ① `WRITE_TRUST_KEY` 注释重写；② `write_authorization(config, *, confirmer=None, tier_provider=None)` 2241–2288（48 行）；③ `AgentRuntime.write_trust_provider` + `write_confirmer` 两个字段；④ `_write_trust_provider(config)` 2755–2770（16 行）；⑤ `build_agent_runtime(..., write_confirmer=None)` 透传；⑥ `build_registry` 把 **confirmer + tier_provider** 一起交给 helper；⑦ `agent_registry` 把同一份 `write_auth` 交给**五族**（原来只有两族）；⑧ planner 提示词删掉"写之前不用问" | **⑥/⑦ 是本批最关键的两行接线**：档位来源与确认面都跟着**运行环境**走，而不是跟着 `build_registry(config)` 手里那个 `config`——见 §四「一次实测踩到的真缺陷」。 |
| `pet/scheduler/runtime.py`（508） | `_config_fingerprint` +1 项（写档位）、注释重写；`_build_registry` 注释写清 fail-closed 语义 | 定时任务**没有确认窗**：`confirm` 档（或 `workspace` 档的覆盖/移动）→ `no_surface` 拒、任务失败、理由可读、**零字节**。指纹里加那一项是"改了档位必须重建注册表"这条不变量的显式登记（档位本身是每次写现读，不依赖重建）。 |
| `pet/assistant/turn.py`（968） | `prepare_turn(..., write_confirmer=None)` + 文档段 + 透传给 `build_agent_runtime` | 回合装配点把界面的确认面一路带下去。默认 None ⇒ 聊天窗/角色扮演/调度器/测试行为不变（需要确认的那一次 fail-closed）。 |
| `pet/assistant/panel.py`（8095） | ① `from . import write_confirm as write_confirm_mod`；② `self._write_bridge` 槽位；③ 「写授权（写文件确认面）」一节：`write_confirmer()` / `_make_write_bridge()` / `_write_tier()` / `_close_write_surface()`；④ **五个**真派发点各建一个桥并传下去（手打发送 / 计划批准后执行 / 「继续」恢复 / 「重试」恢复 / 迟到补充的后续回合——只接前两个的话，`confirm` 档下会出现「重发会问、重试直接拒」的自相矛盾）；⑤ 收口三点：回合终态、关窗（`_release`）、`stop_message` | 面板是**唯一**注入真确认卡的地方。停止/关窗/回合结束都 `cancel()`：等待方立刻拿到"不允许"，屏幕上不会留一张对着死回合、还能点"允许"的卡。 |
| `pet/assistant/settings.py`（1599） | ① `WRITE_TRUST_ROW_KEY` / `WRITE_TRUST_CHOICES` / `WRITE_STATE_TEXT`；② `WriteTrustPicker` 143–207（65 行，三态分段）；③ `_place_state_label` 804–818（15 行）；④ 组标题 `GROUP_TITLES[2]` = 「授权（即时生效）」；⑤ 免确认组加第二行「写文件确认」；⑥ `write_tier_hint(config)` 读已落盘档位；⑦ `_apply_write_trust` / `_rollback_write_trust` / `_report_write_trust_failure` / `refresh_write_trust` / `_render_write_trust_state`；⑧ `PERMISSION_KEYS` +1；⑨ `_write_trust_reason` 三段各自独立的失败反馈 | **只有一个入口**：三态选择放在授权组（即时生效那一组），不新增第二入口、不加其它开关。**即时写盘**（授权键不能等页脚「保存」），回滚走 `restore_without_intent`（回滚不是一次提交）。文案逐条写清三档后果，并明说"逐条确认档下定时任务没有确认窗，因此会拒绝写文件"。 |
| `pet/assistant/assistant_styles.qss` | `QLabel#assistantWriteTrustState` + `QFrame#assistant-write-trust` + 4 条 `QPushButton#assistant-write-trust-seg`（沿用既有的分段令牌：`__RADIUS_FIELD__` / `__SURFACE__` / `__BORDER__` / `__PRIMARY_SOFT__`） | 零新色值；与工具轮数那组同一套分段外观（同一页里两种分段长相会让人以为是两种东西）。 |
| `tests/test_write_trust.py` | 改写 1 条断言（见 §1.3） | 原文钉"本批不许偷偷加配置键"，本批正是来加的。 |
| `tests/test_write_trust_wiring.py` | 改写 2 条、新增 1 条（见 §1.3） | 确认面从"根本没有"变成"由运行环境注入"；档位键从"只是个名字"变成真键。 |
| `tests/test_agent_write.py` | 改写 1 条（见 §1.3） | 工具描述里"写之前不用问"在 `confirm` 档下是假话。 |
| `tests/test_config_schema.py` | 白名单快照 +1 键 + 计数注释（186 → 187） | 该快照的语义就是"新增键不同步就红"。 |
| `tests/test_assistant_defaults.py` | 改写 1 条 + 改名（见 §1.3） | 授权键白名单从一个变两个；"only …" 的名字不再成立。 |
| `tests/test_assistant_settings.py` | 改写 4 条（见 §1.3） | 组标题改名 + 授权组多一行 + 抽屉承认的行数关系。 |

### 1.3 既有断言改写逐条（原文 → 新断言 → 理由），**删除 0 条**

| # | 文件::用例 | 原文 | 新断言 | 理由 |
|---|---|---|---|---|
| 1 | `test_write_trust.py::test_no_existing_key_default_or_vocabulary_changed` | `_AUTHORIZATION_KEYS == {exec_trust_mode}`；`not hasattr(cfg, "chat_agent_write_trust_mode")`；键不在 `cfg.data` 里 | 两个键都在 `_AUTHORIZATION_KEYS` 且 `== set(_AUTHORIZATION_RULES)`；写档位默认 `always`；`WRITE_TRUST_MODES == {confirm, workspace, always}`；两个键的 cleaner 不串用（`workspace` 对写=workspace、对执行=confirm） | 原文钉的是"写档位没有落盘载体"这个**当时的现状**，理由是"新增授权键必须先过 SETTINGS-CHANGE-GATES，本批不许偷偷加"。本批就是来做这件事的。原有用例里"既有键与默认值不许动"的三条（写开关默认 True、执行档位默认 confirm、执行档位闭集）**一条都没改**，并补了 cleaner 不串用的两条新判据。 |
| 2 | `test_write_trust_wiring.py::test_both_assembly_points_read_one_and_the_same_authorization_helper` | `def spy(config)`；`assert auth["confirmer"] is None, "今天没有写确认面（下一批做卡片时接这里）"` | `def spy(config, **kwargs)`；按装配点分别断言：聊天侧"没注入时是 None"、调度侧"永远 None"，另加一条新用例证明**注入的确认面是同一个对象**被交下去 | 接线 helper 多了一个关键字参数（`confirmer=`），只收 config 的替身会把"接线在不在"顶成 TypeError（那会把缺陷伪装成红/绿两可）。确认面从"根本没有"变成"由运行环境注入"，新断言比原文更强（要求同一个对象、分装配点断言）。 |
| 3 | `test_write_trust_wiring.py::test_the_write_tier_key_is_still_only_a_name_for_the_next_batch` → **改名** `test_the_write_tier_key_is_now_a_real_persisted_authorization` | `assert at.WRITE_TRUST_KEY not in cfg.data`；`assert not hasattr(cfg, at.WRITE_TRUST_KEY)`；`set()` 之后 `trust() == DEFAULT` | 键真在 `cfg.data` 且默认 `always`；**`set()` 之后 `save()` 之前**运行态仍是已落盘那一档（草稿不是授权）；`save()` 之后立刻生效 | 同上；新断言比原文多钉了"先落盘、后生效"这条本批的核心口径。 |
| 4 | `test_agent_write.py::test_tool_descriptions_state_workspace_only_and_tell_user` | `assert "写之前不用问" in write_desc` | `assert "由授权档位决定" in write_desc`（另两条原文断言保留） | 那句话在 `confirm` / `workspace`（覆盖写）档下是**假话**：工具会先问一次。模型读到的说明书不许比真实行为更宽松。 |
| 5 | `test_assistant_defaults.py::test_the_only_authorization_key_is_the_trust_mode_and_it_defaults_closed` → **改名** `test_every_authorization_key_is_registered_and_its_default_is_deliberate` | `AUTHORIZATION_KEYS = {"chat_agent_exec_trust_mode"}`；只断言执行默认 confirm | 白名单两个键；执行默认 `confirm`、写默认 `always` 各自断言；`set(_AUTHORIZATION_RULES) == AUTHORIZATION_KEYS` | 第二个授权键是**刻意**加的；"only …" 的名字不再成立。写这边默认 `always` 也是产品裁决（改了就等于关掉默认用户的写功能），所以要单独钉住。 |
| 6 | `test_assistant_settings.py::test_p1_3_the_draft_set_matches_the_batch_save_set` | `set(FORM_KEYS) \| {TRUST_ROW_KEY} == set(PERMISSION_KEYS) \| {"assistant_persona"}` | 左边多一个 `WRITE_TRUST_ROW_KEY`（并加一条"它也不进 FORM_KEYS"） | 抽屉现在有**两个**即时写盘的授权键；判据本身没变：承认的每一行 = 草稿键 ∪ 即时写盘键 ∪ 人设。 |
| 7 | `test_assistant_settings.py::test_drawer_groups_its_rows_into_titled_cards` | 第三张卡是「免确认执行（即时生效）」 | 第三张卡是「授权（即时生效）」 | 那一组现在装两个授权档位（执行 + 写文件），组标题是内容的契约，不许说它只装执行那一行。 |
| 8 | `test_assistant_settings.py::A5_ZONE_TITLES` + `test_a5_the_first_screen_is_three_zones_plus_the_trust_group` | `_zone_keys(sections[2]) == ["chat_agent_exec_trust_mode"]` | `== ["chat_agent_exec_trust_mode", "chat_agent_write_trust_mode"]`（执行在前、写文件在后） | 写档位按"放授权组、不新增第二入口"的裁决进同一组；顺序与能力组的行序一致。 |
| 9 | `test_assistant_settings.py::test_a5_the_advanced_layer_is_not_a_preference_and_holds_no_extra_keys` | 同 #6 的等式 | 同 #6 的新等式 | 同上。 |

**顺带修掉的两处既有缺陷（不是断言，都是实机截图逼出来的）**：

1. `trust_state_label` 原挂在**行标题行右端**，实机 940x680 下标题被压到 108px、
   「免确认执行（完全授权）」当场被截成「免确认执行（完全授」。改为挂在**说明下一行**
   （`_place_state_label`，15 行，两行共用）并允许换行。
2. 标题被截的**根因不在状态标签**：`SettingRow` 给标题开了 `wordWrap`，而 QLabel 在换行
   模式下 `sizeHint()` 宽度只有 ~108px（实测），需要 143px 的标题于是折成两行、第二行又被
   `setMinimumHeight(56)` 裁掉。修法只在**本页造出来的那一份实例**上：标题不换行 + 按
   `QFontMetrics(theme.sans_font(13))` 的单行自然宽要位（+8px 余量）。`SettingRow` 的出厂
   行为一个字没动（它是主设置窗共用的控件）。

---

## 二、性能分析

环境：Windows 11 / CPython 3.13.7 / PySide6（见 `meta.json`）/ `QT_QPA_PLATFORM=windows`；
探针 `tools/write_trust_perf.py --n 2000`，原始输出 `.scratch/write-trust-e2e/perf-2026-10-31.json`。

| 指标 | n | 中位 | p95 | 说明 |
|---|---:|---:|---:|---|
| 一次授权判定：`write_kind_and_target` + `check`（含一次 `stat` 分新建/覆盖） | 2000 | **63.1 µs** | 94.5 µs | 每次写**只付一次**；`stat` 是其中的大头 |
| `check` 本身（静态危险类：查表 + 档位现读） | 2000 | **0.8 µs** | 0.8 µs | 纯内存 |
| 档位现读 `exec_trust.write_trust_persisted(config)` | 2000 | **0.6 µs** | 0.7 µs | 一次 dict 取键 + 闭集判断（**本批新增的稳态成本就是这一行**） |
| 一次真实 `fs_write`（经注册表 + 授权层，含备份 + `fsync`） | 200 | **12.33 ms** | 15.04 ms | 与下一行同条件 |
| 同一次写的 handler 本体（不经注册表、不过授权层） | 200 | **11.96 ms** | 14.51 ms | |
| **授权层 + 注册表派发的增量（中位差）** | 200 | **365 µs** | — | ≈ 一次写的 **3.0%**，其中还含注册表派发、审计与参数校验 |
| 确认卡：构造 + `show` + `close` | 100 | **94.7 ms**（另一轮 46.4 ms） | 117.8 ms | 只在**真的需要问**时才付；两次运行差一倍是首次上屏/字体的机器抖动，如实列两轮 |
| 确认面：建桥（每回合一个 QObject + 两条 queued 连接） | 100 | **32.4 µs** | 87.5 µs | 每回合一次 |
| 跨线程一次问答的最小往返（工具线程 → GUI 建卡 → 立刻"不允许"） | 100 | **98.0 ms** | 121.2 ms | 机制成本；真人思考时间另算 |
| 助手设置抽屉：完整构造 + `refresh()` | 100 | **12.03 ms** | 21.98 ms | 此前批次实测首开 22.9 ms / 热开 2.55–3.44 ms（`PR-REPORT-ASSISTANT-UI-A5`），量级一致 |
| 其中**新增那一行**的成本（三态选择 + 一条 `SettingRow`） | 100 | **531 µs** | 1073 µs | ≈ 抽屉构造的 **4.4%** |
| 三态选择控件构造 | 100 | **157 µs** | 252 µs | 3 枚分段按钮 |

**逐条回答（AGENTS.md §证据纪律第 2 条）**

- **稳态开销**：默认档（`always`）下每一次写多 **0.6 µs**（档位现读）+ 一次查表
  （0.8 µs 量级）；一次真实写 12.33 ms 里占 **3.0%**（365 µs，含注册表派发）。
  确认卡在默认档**根本不构造**（`write_decision` 先返回 allow）。
- **新增路径的成本与触发频率**：确认卡只在 `confirm` 档（每一次写）或 `workspace` 档的
  覆盖/移动时构造，≈ 95 ms/次（含一次上屏）；建桥每回合 32 µs。
- **有没有新的系统调用 / 网络 / 磁盘**：授权判定只做一次 `stat`（`fs_write` 分新建/覆盖），
  **没有**新增网络；免确认记录文件 `write-trust.jsonl` **本批仍不写**（`record_dir=""`）——
  默认档每一次写都会触发一次 `fsync`，而那份文件至今**没有读侧消费者**，那是纯成本。
  如实记在 §四。
- **有没有新的线程 / 定时器**：**零**。`settings_drawer_qtimers=0`、`write_trust_picker_qtimers=0`、
  `write_confirm_dialog_qtimers=0`；面板构造前后线程数 **1 → 1**。确认卡是"一张卡一个
  `QDialog`，关掉即销毁"，没有任何跨请求状态、没有动画、没有常驻轮询。
- **内存有无增长**：确认面按回合新建、回合终态即 `cancel()` 并丢掉引用；桥里只有
  `dict[str, _Pending]`，`pending_count()` 在每次 `ask()` 的 `finally` 里归零（用例
  `test_the_bridge_...`/`test_cancel_...` 断言 `pending_count() == 0`）。

---

## 三、实机运行记录

### 3.1 真机截图（`QT_QPA_PLATFORM=windows`，16 张，逐张看过）

命令：`QT_QPA_PLATFORM=windows python tools/write_trust_shot.py`
输出目录：`.scratch/write-trust-e2e/shots-2026-10-31/`（`meta.json` 记环境、字体、每张实测尺寸）

| 张 | 文件 | 看什么 |
|---|---|---|
| 1–9 | `wt-settings-{always,workspace,confirm}-{860x580,940x680,1200x800}.png` | 抽屉本体三档档位 × 三种**宽度**（高度取内容高度 846px，理由见下）：三态选择落在哪一档、`已生效：…` 说的是哪一档、标题是否完整 |
| 10–12 | `wt-panel-settings-confirm-{860x580,940x680,1200x800}.png` | **真面板**（带 `assistant-page-scroll` 滚动区）滚到底：新增那一行在真实滚动容器里不会被压扁 |
| 13–15 | `wt-dialog-fs_write-create.png` / `-fs_edit-overwrite.png` / `-fs_move-move.png` | 确认卡三种危险类：标题、会发生什么、工具名 + 操作类型、档位说明、`[不允许]` 默认 |
| 16 | `wt-exec-dialog-reference.png` | 执行确认卡（对照：同一套色值/半径，新卡不是另一种东西） |

**据截图修掉的两处真缺陷**（细节见 §1.3 末尾）：① `已生效：…` 从标题行右端挪到说明下一行；
② 标题按单行自然宽要位（根因是 `wordWrap` 的 QLabel `sizeHint` 只有 108px，143px 的标题被
折成两行再被行最小高裁掉）。两处都靠截图（并回到 `QLabel.sizeHint()` 的实测读数）定位，
改完重新截 16 张全部复核。

**诚实边界（探针造成的假缺陷，两次都验过）**：抽屉单独截图（第 1–9 张）**没有滚动父件**，
把它硬压到 860x580 会让布局压到行最小高以下、文字互相压印——第一版就长这样，一度看起来
像产品缺陷。真面板（第 10–12 张，带 `assistant-page-scroll`）里不会：它是滚动的。所以
第 1–9 张的高度改成"内容高度 846px"，只让**宽度**取三档；"首屏放不放得下"一律以第 10–12 张
为准。

### 3.2 测试（原始输出）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_write_trust_end_to_end.py tests/test_write_confirm_ui.py tests/test_write_trust.py tests/test_write_trust_wiring.py tests/test_agent_write.py tests/test_agent_patch.py tests/test_agent_directory_ops.py tests/test_agent_ooxml.py tests/test_agent_pdf.py tests/test_agent_tools.py tests/test_agent_tools_loop.py tests/test_agent_file_corpus.py tests/test_agent_tools_plan_mode.py tests/test_scheduler_runtime.py
681 passed, 1 skipped in 46.15s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_settings.py tests/test_assistant_visual_tokens.py tests/test_assistant_panel.py tests/test_exec_trust_settings.py tests/test_config_schema.py tests/test_assistant_defaults.py tests/test_architecture.py tests/test_settings_copy_lint.py tests/test_tool_metadata.py tests/test_perf_guards.py
450 passed in 99.00s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_panel.py tests/test_assistant_turn.py tests/test_exec_trust_settings.py tests/test_assistant_visual_tokens.py tests/test_settings_copy_lint.py
280 passed in 64.19s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_assistant_panel.py tests/test_assistant_recovery_panel.py tests/test_assistant_steering_panel.py tests/test_assistant_turn.py
275 passed in 66.86s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_chat_subsystem.py tests/test_chat_without_agent_tools.py tests/test_chat_resilience.py tests/test_agent_tools_k5_integration.py tests/test_agent_structured.py tests/test_agent_root_alias_priority.py tests/test_agent_screen.py tests/test_tool_retry_policy.py tests/test_tool_execution_deadline.py tests/test_agent_ask_user.py
386 passed, 1 skipped in 35.87s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_pr_report_discipline.py
461 passed in 6.15s

# 收口复跑（本批最后一遍，含五个派发点接线之后）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_write_trust_end_to_end.py tests/test_write_confirm_ui.py tests/test_write_trust.py tests/test_write_trust_wiring.py tests/test_agent_write.py tests/test_agent_patch.py tests/test_agent_directory_ops.py tests/test_agent_ooxml.py tests/test_agent_pdf.py tests/test_scheduler_runtime.py tests/test_assistant_settings.py tests/test_config_schema.py tests/test_assistant_defaults.py tests/test_architecture.py tests/test_tool_metadata.py
719 passed in 62.95s

$ python -m ruff check .
All checks passed!

$ git diff --check
（clean；只有仓库既有的 LF→CRLF 提示，与本批无关）
```

**新用例不是空的（变异验证，逐字节还原之后重跑全绿）**：

```
变异 A：build_registry 不传 confirmer（改成 confirmer=None）
        + agent_write.WRITE_TOOL_KINDS 删掉 "fs_delete"
$ QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_write_confirm_ui.py tests/test_write_trust_end_to_end.py
35 failed, 91 passed
（还原两个文件后：126 passed）
```

被咬住的用例包括 `test_the_provider_config_shape_still_reads_the_real_tier`（档位读不到真实
配置）、`test_a_missing_surface_fails_closed[fs_delete]`（漏接的写工具不再 fail-closed）、
`test_every_write_tool_is_covered_by_the_same_layer`（表与工厂不一致）。

### 3.3 一次实测踩到的真缺陷（本批最重要的发现）

`pet/chat/providers.py::stream()` 调 `agent_tools.build_registry(config)` 时传进来的
**不是** `Config`，而是 `ProviderConfig`（provider 级形状，一个 `chat_agent_*` 键都没有）：

```
WARNING pet.chat.exec_trust: 读取已落盘写授权档位失败（按逐条确认处理）
  AttributeError: 'ProviderConfig' object has no attribute 'get'
→ fs_patch 被 no_surface 拒（tests/test_agent_patch.py 的 planner 闭环用例当场红）
```

如果按"读崩 = 最严"一条口径走到底，**生产里每一次写都会被拒**（功能全关）。修法是把档位
来源挂在运行环境上（`AgentRuntime.write_trust_provider`，闭包住**真实配置**），
`build_registry` 从 `runtime` 取，而不是从它手里那个 `config` 猜。口径补成三条（见 §一
`exec_trust.py`）：**对象没有读口 = 不携带策略 → 出厂默认；有读口但读崩 → 最严；读到脏值 → 最严**。

### 3.4 端到端手工核对（真实装配，非 mock）

```
$ QT_QPA_PLATFORM=offscreen python - <<'PY'   # 真 Config + 真 ProviderConfig + 真 build_registry
always 默认 → fs_write ok=True，confirmer 被问 0 次
confirmer 落盘为 confirm、无确认面 → ok=False code=no_surface，b.txt 不存在
confirm + 注入 confirmer（回答允许）→ ok=True，asked=[('fs_write','create')]
workspace 档：新建 d.txt → ok=True，asked=[]；覆盖 d.txt → ok=True，asked=[('fs_write','overwrite')]
PY
```

设置页即时写盘/回滚（真 `Config` + 真抽屉）：

```
after apply workspace: 磁盘 workspace / reloaded workspace / persisted workspace
save 失败注入 → 控件回退 always，状态行「未保存：配置没能写到磁盘（磁盘空间或权限）；
                现在仍是工作区内免确认：新建不问，覆盖已有文件和移动文件之前会先问你一次。」
```

---

## 四、未验证点与仍未做到（照实登记）

1. **本批单独的精确增删行数无法从仓库里量出**：这份工作树同时含此前多批未提交改动，且四个
   写面工厂（`agent_patch` / `fs_directory_ops` / `ooxml_edit` / `pdf_document`）本身还是
   `??` 未入库文件（`git diff` 对它们输出为空）。本报告给的是：新增文件精确行数（`wc -l`）、
   改动文件的**块级行跨度**（`grep -n` 可复现）、以及"工作树 vs HEAD"的合并
   `git diff --numstat`（只作规模参考）。**没有编数字。**
2. **没跑全量 `pytest`、没跑 `python -m pet`**（按本批约束）。跑过的是与改动相邻的 14 + 10 +
   5 个测试文件（681 / 450 / 280 passed）。
3. **免确认记录 `write-trust.jsonl` 仍然不写**（`record_dir=""`）。理由：默认档就是 `always`，
   打开它等于给**每一次**写白加一次 `fsync`，而那份文件至今没有读侧消费者。它是旁证不是闸门，
   本批不改这个取舍（上一批报告 §5 已经裁决过一次，本批维持）。**如果要打开，正确做法是先有
   读侧（设置页"最近的免确认写"之类），再谈成本。**
4. **`pet/confirm_ui._GuardedButton`（执行确认卡用的那个）在程序化 `click()` 下会被骗过**：
   `QAbstractButton.click()` 会依次发出 `pressed`/`released`/`clicked`，那一层靠 `pressed`
   判"真实按下"，所以 `button.click()` 就能产生授权。实测：

   ```
   探针（QT_QPA_PLATFORM=offscreen）：d3.allow_button.click() → [(True, 'allowed')]
   ```

   写确认卡这一层已改成认 `mousePressEvent`（`click()` 不经过它），实测
   `click()` → `[]`、`QTest.mouseClick` → `[(True,'allowed')]`。**执行确认卡那一份不在本批
   允许改动的文件里**（`pet/confirm_ui.py`），所以只登记、不改；建议下一批同样收口。
5. **普通 AI 聊天窗没有写工具**：`pet/chat/widgets.py` 与 `legacy_widgets.py` 都显式
   `config.agent = None`（4.5.0 助手分离：现实工具搬到助手）。所以"聊天窗的写工具确认面"这
   件事在**今天的代码里不存在**（没有可确认的写），确认面只挂在助手面板与（无面的）定时任务
   两处。这也是 `turn.prepare_turn` 的 `write_confirmer` 默认 None 的原因。
6. **`workspace` 档的语义边界**：它只按"这次调用有多危险"判（新建/覆盖/移动），**不**按"目标
   在不在工作区里"判——工作区外的路径在 `always`/`workspace` 档下会被**授权层放行、然后被围栏
   拒**（`fs_outside_workspace`），结论仍是零字节，但"问没问"这一步没发生。这是既有结构
   （围栏在 handler 第一步），本批没动，如实记下。
7. **真机人工点击**没有做（截图用的是程序化 `QTest.mouseClick`）；"用户真的用鼠标点允许/不允许"
   的那一下只在代码与用例层面覆盖。真人路径的成本见 §二（95 ms 上屏）。
8. **多屏/高 DPI**：截图只在本机 1 屏 / dpr 1.0 上取（`meta.json` 记了 `screens`）。写确认卡是
   固定 420–680px 的自适应宽度，没有做 200% 缩放的实测。
9. `fs_restore` 的危险类定为 `create`（工作区里**新增**一份、删除区那份是应用自己的回收站）——
   这是产品判断，不是判据推导出来的，如要改成 `move` 只需改 `WRITE_TOOL_KINDS` 一行（用例会
   跟着红，`test_working`/`test_confirm` 两族覆盖到）。

## 收口补记（2026-10-31 全量之后）

首次全量暴露：面板终态 `_close_write_surface()` 只把 `_write_bridge` 置 None，但桥仍可能被
工具注册表/回合对象持有，桥里的 `tier_provider=self._write_tier` 是绑到面板的 bound method，
于是 `test_assistant_close_reopen` 的两条内存回落用例红。修法是在
`WriteConfirmBridge.cancel()` 收口后把 `_parent_provider` / `_tier_provider` 置 None
（`_closed=True` 之后本来就不再接受提问，判定不变）；两条用例转绿。`metadata` 参数同步改名为
`memory_extract_text`，避免被 `test_memory_dream_inject` 的「只有 prompt.py 能传
memory_text=」守卫误伤——那是记忆提炼输入，不是 prompt 注入。
