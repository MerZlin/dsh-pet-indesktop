# Responses 传输真实路径修复（gpt-6.2-sol，工具调用）

## 结论

1. **零代码直连探测通过**：`gpt-6.2-sol` 在 `POST /v1/responses` 上返回顶层 `function_call`，并接受 `function_call_output` 回填——回填的第二轮答复里出现了只存在于工具结果中的 nonce（`NM-8271`），说明结果被真正消费，不是被接受后忽略。凭据只经 `eval/tools/provider_env.py` 注入，未打印、未落盘。
2. 探测顺带暴露了 H 侧一个真实阻断：该代理在流里发 **`codex.response.metadata` / `response.metadata`** 这类只有 headers 的“信封”事件，旧适配器按“未知事件”整条拒绝。已改为“未知事件**带内容键**才拒绝”，并记录信封计数；真实面板回合三次请求的响应都带 `codex.response.metadata`，全部正常完成。
3. `authMode: none` 接通 `openai_responses`：`NONE_AUTH_PROTOCOLS`、`ResponsesConfig.auth_mode`/`without_key`、`provider_factory`、`main` 的 responses 分支、`config_service` 的保存校验一并改；`none` 不读 key、不写 `Authorization`。
4. driver 增加 `--protocol responses`，`store_seed / arm / channel / journey_checks / schema / verify / tap_endpoint` 按线格式读写；driver 只**解析** Responses，不构造第二套协议实现（请求体仍由 H 的 `responses.rs` 生成）。
5. 新 release 二进制 **`80e26670877a2563e6f061fb99738231021bd11b9c020cf348640b65fae5a2f4`**。
6. 真实面板 `schedule` 小样本在该字节上 **PASS**：3 次请求（`schedule_create` 工具调用 → `function_call_output` 回填 → 停止检查点），18/20 checks，2 skipped，token 30647+173。
7. 未提交；P（`D:/dsh-pet-wt-main`）未修改。

## 0. 指定的 triage 报告不存在

`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-final-76d0/RESPONSES-TRANSPORT-TRIAGE.md` 不在该目录；在 `scratch-recover/` 下按文件名（`*TRANSPORT*`、`*RESPONSES*`）和工作区 `docs/evidence/probe/tmp` 两级内搜索也没有找到。因此 triage 由本批现场做：读 `crates/pet-providers/src/responses.rs`（1904 行）与 `evidence/45/H0-W21-RESPONSES-2026-11-16.md`，结论即本文件 §2.1–§2.3。若那份报告随后补上，需要与本文件对账。

## 1. 零代码直连探测

材料：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/`
（直连探测脚本与原件在 `probes/`，见 §10.1 ⑦ 与 `EVIDENCE-INDEX.md`；另有 `probe-replay.py`、`probe-bisect.py`、`probe-headers.py`、`probe-gate.py` 及各次 `.raw` 原始字节）

调用方式（key 只进子进程环境）：

```
python eval/tools/provider_env.py --provider-key gpt --model-id gpt-6.2-sol \
  --env-name PET_EVAL_GPT_SOL_KEY -- \
  python .../probe-responses.py https://www.poke2api.com/v1 PET_EVAL_GPT_SOL_KEY
```

`provider_env` 只打印 `secretPresent: true` 与 host，未输出密钥。

### 1.1 第一轮（含一次真实通道失败，保留原始错误）

| 调用 | 结果 |
|---|---|
| `GET /v1/models` | 200，模型在列表里 |
| responses #1（tools + 要求读 note） | 200 SSE，`response.function_call_arguments.done` + 顶层 `function_call`：`name=read_note`，`call_id=call_090693f5…`，`arguments={"name":"alpha"}`；usage `input 95 / output 18` |
| responses #2（回填 `function_call_output`） | 200 SSE 但以 **`response.failed`** 结束：`E3004 / HTTP 502 / 上游连接或响应异常`（上游 5xx，通道问题，非协议拒绝）。重试后成功 |

### 1.2 第二轮（成功并证明回填被消费）

| 调用 | 结果 |
|---|---|
| responses #1 | 200，terminal `response.completed`，`function_call`：`name=read_note`，`call_id=sg_call_d2c6ddcb84aea_2`；usage `input 98 / output 54`（含 34 reasoning） |
| responses #2 | 200，terminal `response.completed`，答复文本含工具结果里的 nonce `NM-8271` → **`nonce consumed: True`**，且没有再次调用工具；usage `input 157 / output 29` |

结论：Responses 的工具调用与 `function_call_output` 回填在本账号上真实可用。

### 1.3 事件形状（决定 §2.1 的修改）

成功流的完整事件集合：

```
response.created
codex.response.metadata            ← 旧适配器会拒绝
response.output_item.added/done    (reasoning / message / function_call)
response.content_part.added/done
response.output_text.delta/done
response.function_call_arguments.delta/done
response.completed
```

第一轮探测的另一个节点还发过 `response.metadata`。

## 2. 探测发现的问题与代码修改

### 2.1 未知“信封”事件被整条拒绝（真实阻断）

`responses.rs::apply_event` 原规则是“未知 `type` 一律 `refuse`”，理由是“未知事件可能携带无法表达的答案内容”。但 `codex.response.metadata` / `response.metadata` 只带 `headers` 与 `sequence_number`，不含任何内容键；按旧规则，真实上游的每一条流都会失败。

修改（`crates/pet-providers/src/responses.rs`）：

- 未知事件若带 `item / delta / text / arguments / output / refusal / part` 任一键 → 仍然拒绝（内容和以前一样严格）；
- 否则视为信封，计入 `ResponseState::envelopes`，不中断；
- 信封计数在“流没有终止事件”的 transport 报错里带出（否则该字段就是只写不读的死字段）。

测试：`responses_wire.rs` 新增
`an_unknown_envelope_with_no_content_key_is_counted_not_refused`（用真实形状的 metadata 事件 + 正常文本流）
与 `an_unknown_event_that_carries_an_item_is_still_refused`；原有的“未知事件带 delta 被拒绝”用例保持不变且仍绿。

真实证据：`schedule-final` 的 3 次请求响应都含 `codex.response.metadata`，三次都拿到 `response.completed`。

### 2.2 `authMode: none` 接通 Responses

| 文件 | 修改 |
|---|---|
| `crates/pet-providers/src/auth.rs` | `NONE_AUTH_PROTOCOLS` 增加 `openai_responses`；模块文档与 `only_the_openai_shaped_wires_have_the_switch` 测试同步 |
| `crates/pet-providers/src/responses.rs` | `ResponsesConfig.auth_mode`（默认 `bearer`）+ `with_auth_mode`；`from_env` 按模式读/不读环境变量；新增 `without_key`；`build` 加配对规则（`bearer`+空 key、`none`+有 key 都拒绝）；请求改用 `Credential::authorize`，`none` 不写 `Authorization` |
| `crates/pet-harness/src/provider_factory.rs` | responses 分支按 `target.auth_mode` 分派 `from_env`/`without_key`，配置带 `with_auth_mode`；`UnsupportedAuthMode` 文案改为复数并点出两条线；工厂测试增加“`none` 的 responses 连接无 key 也能建” |
| `crates/pet-harness/src/main.rs` | responses 分支的 key 检查只在 `bearer` 下执行；`none` 时打印与 chat 分支相同的 `pet-harness: auth none: …` 一行；`--auth-mode` 帮助文本与 `refuse_auth_none_elsewhere` 文案更新为 `--provider openai` 或 `--provider responses` |
| `crates/pet-harness/src/config_service.rs` | 保存校验的拒绝文案改成“这两个适配器”；判定仍走 `AuthMode::honoured_by`，未新增名单 |
| `crates/pet-harness/tests/config_service.rs` | 新增 `openai_responses + none` 可保存的断言 |
| `crates/pet-harness/tests/cli_no_backend.rs` | 新增 `a_none_launch_on_the_responses_wire_starts_with_no_key_at_all`：真实二进制、`OPENAI_API_KEY` 不存在、进程必须继续服务并说出 `auth none` |

Chat Completions 路径的代码未动；`auth.rs` 只多了一个协议条目，`provider_factory` 的 chat 分支保持原样。

### 2.3 driver 支持 `--protocol responses`

驱动目录：`D:/dsh-pet-4.5/scratch-recover/kimi-real-panel-driver`（未提交）。

| 文件 | 修改 |
|---|---|
| `real_panel_c4/schema.py` | 唯一词表：`PROTOCOLS`、`WIRE_PROTOCOL`（`chat→openai_chat`、`responses→openai_responses`）、`REQUEST_PATH`；`protocol_of(body)`、`is_request_path(path, protocol)`、`body_texts(body)`（两种线的正文提取，chat 的读者改为调用它）、`request_kind(body, protocol)`（Responses 看 `input` 末项：`function_call_output`→answer、system 项含 checkpoint 句→checkpoint、单条 user 含 compaction 句→compaction） |
| `real_panel_c4/store_seed.py` | `connections_document(..., protocol=)` 写进连接与 `assistantModelRef`；校验接受两条线；未知协议直接拒绝 |
| `real_panel_c4/arm.py` | `--protocol`；种子文档、ChatSettings、plan 一致性校验；plan.json 与启动参数记录的协议不符时拒绝启动 |
| `real_panel_c4/run_ab.py` | `--protocol`（默认 chat）；plan/plan.json/arm 命令透传；`responses` 必须配 `--upstream`（本地脚本上游只讲 chat），否则启动前拒绝 |
| `real_panel_c4/channel.py` | 请求行按协议路径过滤；`request_kind(..., protocol)`；正文提取收敛到 `schema.body_texts` |
| `real_panel_c4/journey_checks.py` | 请求行按协议的路径规则过滤；token 汇总改用 `verify.prompt_tokens/completion_tokens`（Responses 是 `input_tokens/output_tokens`） |
| `real_panel_c4/verify.py` | `ArmRun.protocol()`、`ArmRun.request_rows()`（原 `chat_rows` 改名，一条线一个 run）；`parse_responses_response` + `parse_response(raw, ctype, protocol)`；`_non_model_messages`/`_assistant_messages`/`_has_tool_step`/`_transcript_calls` 按线格式读；`max_output_tokens` 与 `max_tokens` 同判；`tap-post-paths` 用协议路径；usage 两种拼写 |
| `eval/lanes/fx4/runners/tap_endpoint.py`（H，tap 复用） | `StreamUsage` 除顶层 `usage` 外也读 `response.usage`（Responses 把 usage 放在终止事件的 `response` 里） |
| `selftest/test_responses_protocol.py`（新增 8 条） | 请求分类、路径规则、正文提取、种子文档、SSE 解析（含“同一文本被说三遍只算一次”）、usage 拼写、模型/宿主消息切分、plan 与 arm 命令、脚本上游拒绝 |

driver 不构造 Responses 请求体：请求体由 H 的 `responses.rs` 生成，driver 只读 tap 记录的原始字节，因此不存在第二套协议实现。

## 3. 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers`（全 crate） | **411 passed / 0 failed** |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver，stdlib 版，含 8 条新用例） | **234 passed / 0 failed** |

新增/改写的聚焦用例：

- `responses_wire.rs`：`a_none_connection_sends_no_authorization_header_on_this_wire`、`the_bearer_default_still_sends_its_header_on_this_wire`、`a_none_connection_carries_the_tool_result_back_without_a_header`（两轮：`function_call` → 下一请求 `function_call_output` 的 `call_id` 与 header 缺席）、`a_none_config_with_a_key_and_a_bearer_config_without_one_are_both_refused`、两条未知事件用例。
- `cli_no_backend.rs`：Responses 的 `none` 启动不需要 key。
- `config_service.rs`：`openai_responses + none` 可保存。

## 4. 新 release 字节

```
cargo build --release --offline -p pet-harness
```

编译成功，**但最后一步 `copy target/release/pet-harness.exe` 失败**：

```
error: failed to remove file `...\target\release\pet-harness.exe`
Caused by: 拒绝访问。 (os error 5)
```

原因是用户正在运行的桌面助手进程持有该文件：

```
pet-harness.exe  PID 35744  serve --root ...\dsh-pet-standalone\harness\store
  --provider openai --model deepseek-v4-flash ... --max-wall-clock-ms 7200000
```

本批**没有**杀这个进程。已编译的新二进制取 `target/release/deps/pet_harness.exe`（16:23，晚于全部源码改动），钉到证据目录并在整批运行中使用：

```
D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness.exe
sha256 80e26670877a2563e6f061fb99738231021bd11b9c020cf348640b65fae5a2f4
```

旧 `target/release/pet-harness.exe` 仍是 `76d02bda…`。**桌面助手退出后需要重跑一次 release 构建**，让标准路径也变成 `80e26670…`（见 §7）。

该二进制确实包含本批改动，且这一点不是靠时间戳推断的——用钉住的字节直接启动：

```
OPENAI_API_KEY= (未设置) pet-harness.exe serve --stdio --root … --workspace … \
  --profile profile:check --provider responses --model m \
  --base-url http://127.0.0.1:9/v1 --context-window 32768 --auth-mode none
→ pet-harness: auth none: no API key is read and no Authorization header is sent to …
  （进程继续服务，没有因缺 key 退出）
```

旧字节在同样参数下在更早一步就拒绝：

```
pet-harness: --auth-mode none cannot be honoured by --provider responses: … (openai_chat)
```

## 5. 真实 schedule 小样本

命令（key 只进 tap 进程环境）：

```
python eval/tools/provider_env.py --profile gpt-sol --provider-key gpt \
  --model-id gpt-6.2-sol --env-name PET_EVAL_GPT_SOL_KEY -- \
  python -m real_panel_c4.run_ab --journey schedule --order single \
  --protocol responses --upstream https://www.poke2api.com/v1 \
  --upstream-key-env PET_EVAL_GPT_SOL_KEY --marker-source content \
  --model gpt-6.2-sol --context-window 1048576 --max-output-tokens 8192 \
  --harness-bin .../pet-harness.exe --expect-sha 80e26670877a2563 \
  --harness-tree D:/dsh-pet-4.5/worktrees/harness-4.5 \
  --product-root D:/dsh-pet-wt-main --max-live-requests 40 \
  --out .../schedule-final
```

产物：`kimi-live-gpt-responses/schedule-final/`（`report.json` 为 driver 判定；`report-reverified.json` 为改完解析器/改名后对同一原始字节的重判，结论一致）。

| 项 | 值 |
|---|---|
| verdict | **PASS** |
| checks | 18/20，2 skipped（`schedule-bubble-once`：产品在场规则把气泡推迟，句意改由 action 行检查；`attention-facts`：本 journey 无 attention 证据） |
| requests | 3（全部 `POST /v1/responses`，status 200） |
| tokens | prompt 30647 / completion 173（tap 从响应流的 `response.usage` 读出） |
| channel | 无失败 |

三次请求的事实（原始字节在 `runs/01-on/requests|responses/`）：

| # | body kind | 答复文本 | 工具调用 |
|---|---|---|---|
| 1 | answer | `我来设置一次性喝水提醒。` | `schedule_create(call_id=sg_call_edf154928ca82_1)`，参数含 `when: 90` |
| 2 | answer（含 `function_call_output`） | `已设置：90 秒后提醒你喝水，只提醒一次。` | 无（结果已被消费） |
| 3 | checkpoint | `{"status":"done","reason":"已成功设置…90 秒后通知你。"}` | 无 |

`schedule` 旅程的产品侧检查同时绿：唯一 store 行、action 是喝水提醒、due≈90s、到点触发一次、receipt `created`、卡片批准一次、`schedule.create` 成功——即“工具真的被调用并落地”，不是只看模型说了什么。

同一字节上还有一次更完整的运行 `schedule-4`（4 次请求：`schedule_create` → `schedule_list` 复核 → 答复 → checkpoint，PASS），它的 `report-reverified.json` 同样为 PASS，token 44892/180。

## 6. 通道不稳定：记录，不掩盖

同一份被 harness 发出的请求体（`schedule-*/runs/01-on/requests/0001…bin`）在不同时刻被上游以三种方式回答：

| 运行 | 上游表现 | driver 判定 |
|---|---|---|
| `schedule` | HTTP 400，`gpt-6.2-sol requires Responses for tool calls; this account only supports Chat Completions` | `channel / http-status`（不进模型分母） |
| `schedule-2` | HTTP 200，但流内 `error` 携带同一句话 | `channel / sse-error` |
| `schedule-3` | 同上 400 | `channel / http-status` |
| `schedule-4`、`schedule-final` | 200，正常 `function_call` | judged PASS |

同一请求体用 `probe-replay.py` 连打 6 次：6/6 成功且每次都出 `function_call(schedule_create)`；另一次连打 3 次：3/3 400；`probe-gate.py` 轮询到第 17 次才打开窗口（前 16 次 400）。窗口成段出现，与请求字段无关：`probe-bisect.py` 用同一 body 的 7 个变体（加 `tool_choice`、去 tools、1 个 tool、去 instructions、缩小 `max_output_tokens`、只留 1 条 input）测得 6 个 200、1 个 400；`probe-headers.py` 用 4 种头组合测同一 body，5/5 400。因此这不是 header 依赖，也不是某个字段触发的确定性拒绝，而是该代理账号在 Responses 路由上的间歇性拒绝。

处理方式：不伪造上游、不把 400 改成重试（400 是客户端错误类，改分类会让"账号/路由问题"看起来像模型事实）；实际证据是先用 `probe-gate.py` 等到窗口，再启动面板运行；失败运行原样保留为 channel 证据。

## 7. 未验项

1. **全矩阵未跑**（按指令只跑一个小样本）。跨周期/goal/steer/attention 在 Responses 上的判定未验。
2. **`target/release/pet-harness.exe` 仍是旧字节**：用户桌面助手（PID 35744）占用文件，标准路径未更新；桌面助手退出后需重编一次以对齐 `80e26670…`。
3. **Responses 的 steer / 取消路径**未跑：`channel._abort_at_stop` 已按两种线取正文（`schema.body_texts`），但只有 selftest 覆盖，没有真实取消样本。
4. **chat 路径未跑真实回合**：只跑了 crate 单测/集成测试（411 绿）。chat 分支代码未改，`Compaction`/checkpoint 在 chat 上的行为没有回归样本。
5. **产品设置页保存 `responses + none`** 未点按钮验证：产品 UI 的写路径与 Rust 保存校验都已按新名单放开，但没有真实 GUI 保存样本。
6. **代理的真实等待时长**：窗口何时关闭不可预测；本次 PASS 发生在窗口内。
7. `xtask check`（契约漂移）未跑：本批未改契约文件。

## 8. 结构自检

- **唯一事实源**：协议路径→`schema.is_request_path`；正文字段→`schema.body_texts`（chat 的读者已改为调用它，不再各写一份）；token 拼写→`verify._usage_facts`（journey 与 verify 共用）；“这条线能不能 `none`”→`AuthMode::honoured_by`（validator/工厂/启动三处都只问它）。
- **命名**：`ArmRun.chat_rows` 在支持第二条线后名不副实，已改名 `request_rows()`，channel 的本地过滤同名改 `_request_rows`。
- **没有为过门禁做的压缩**：新增能力都在新函数/新模块位置（`parse_responses_response` 是新的解析器，不是把 chat 解析器改成万能函数）。
- **删掉/收敛的**：driver 里重复的正文提取（channel 与 verify 各一份 → 一份）；Responses 文本的重复计数（delta 与 item 文本分开收集，只在没有 delta 时采用 item 文本，与 H 的 `responses.rs` 同一规则）。
- **看到但没动的**：`fake_upstream.py` 仍只讲 chat（它是本地脚本上游，`--protocol responses` 在启动前被拒绝，不会跑出半真半假的结果）；driver 里若干历史 `chat` 命名（`tap-request-plan` 的 detail 文案等）保留，因为那里说的确实是“请求”的旧称呼，改动会牵动报告 diff，收益低。

## 9. 未提交

H 工作树不是可提交仓库（`main` 无提交），本批未执行任何 git 写操作；driver 目录同理。P 未改。

---

## 10. 第二轮（Astra 7 项返修，2026-12-09 下午）

§1–§9 描述第一轮；本节是返修后的状态，凡两者冲突以本节为准。

### 10.1 逐项

| # | Astra 指出 | 修改 | 正负测试 |
|---|---|---|---|
| ① 未知 SSE 信封 | 只要缺七个顶层键就计数丢弃；带 `error`、`content`、嵌套 `response.output` 的未知事件会静默丢失 | `responses.rs` 改为**按名 + 按形状**白名单：只有 `response.metadata`（`type/sequence_number/response_id/metadata`，后者为对象）与 `codex.response.metadata`（`type/sequence_number/headers`，后者为对象）被当作信封计数；其余未知事件一律 `refuse`，并在消息里点名 | 正：真实 headers 信封、真实 moderation 信封仍通过。负：未知事件带嵌套 `response.output`、未知 `codex.response.error`、已知 metadata 多带一个 `item`、已知 metadata 的 `metadata` 是字符串 —— 全部 `Protocol` 拒绝 |
| ② H 工具参数被覆盖 | 终态缺 `arguments` 被写成空串并覆盖已拼 delta；缺 `output_index` 的 delta 默认落到第 0 项 | 区分 `ItemSnapshot::Announced/Final`：announcement 的 `"arguments": ""` 不参与，final 快照缺字段**不清空**；delta/done 必须能按已宣告的 `output_index`、或唯一匹配的 `call_id` 关联，两个身份不一致或都无法确定时拒绝而不是猜 | 正：两个交错调用 + 终态不重述参数，各自完整且各派发一次；仅 delta（无 done）也保留；无 index 但有唯一 `call_id` 可关联。负：无 index 无 `call_id`、index 与 `call_id` 相互矛盾 —— 均拒绝 |
| ③ driver 重建失真 | 不读参数 delta；缺 `call_id` 时拿 item `id` 冒充；无 delta 时 `done` 与终态同一消息重复累加 | `parse_responses_response` 重写：调用只按 `call_id` 建键（缺失即 `problem`，不伪造）；参数按 announcement 的 `output_index`/唯一 `call_id`/announcement 的 `item_id` 归位，delta 与 done 都读，final 快照缺字段不清空；文本 delta 优先，无 delta 时同一 item 只取一次 | 正：仅 delta 的两个交错调用参数完整；仅快照的文本只出现一次；有 delta 时不被快照追加。负：无 `call_id` 的 function_call、无任何身份的 delta —— 都进 `problem` |
| ④ 异常终态被当通道正常 | `failed` 无 `error`、`incomplete`、有正文却无终态，都可能被判正常 | 解析器新增 `terminal`（state/reason）；`channel.row_failure` 对 responses 先看终态：`failed→response-failed`、`incomplete+max_output_tokens→response-truncated`、`+content_filter→response-filtered`、其他原因→`response-incomplete`、**无终态→no-terminal**；`KINDS` 同步扩充 | 五种终态各一条断言（四种异常 → channel 失败，`completed` → 不是失败）；另有“有正文无终态”用例 |
| ⑤ 协议证据未严格隔离 | `endswith("responses")` 接受 `/notresponses`；未知协议退回 chat；Responses 请求缺 `input` 仍算 answer；usage 跨协议取别名 | `is_request_path` 改**整段匹配**；`protocol_of` 对“两种形状都没有”的 body 返回 `""` 而不是 chat；`request_kind` 在**显式协议**下形状不符即 `ValueError`；`load_run` 校验 plan 协议、路径与每个请求体形状，不符即 `VerifyError`；usage 按协议只认本线拼写，两套拼写冲突即 `spellingProblem`，`tap-usage-recorded` 变红 | 负：`/v1/notresponses` 不是 responses 路径、chat body 落在 `/v1/responses` 被 `load_run` 拒绝、两种 usage 冲突为 `None`；正：本线拼写读取正确 |
| ⑥ compaction 判据过宽 | 只要最后一个 user 项**包含**标记就算 compaction | 两条线都改为：请求**只有一个** user 项，且正文**以**规则开头；chat 侧同样收紧并锁住基线（H 的 `summary_request` 本就是单条 user 消息） | 正：单条 user 且以规则开头 → compaction。负：多轮里引用该句、system+user 两条、Responses 两条 input、句中出现但不在开头 —— 全是 answer |
| ⑦ 探测不可按索引复核 | 索引指向的脚本/原件在另一个目录 | 探测脚本与原件全部移到 `E/probes/`；`run-2` 保存**两轮请求正文 + 两轮响应原始字节**；新增独立复核器 `probes/verify-nonce.py`（不联网、不读密钥），从四个文件重算五条断言并打印 sha256 | 复核输出 5/5 ok：nonce 不在第 1 轮请求/响应、只在 `function_call_output` 里进入第 2 轮、出现在第 2 轮答复、第 2 轮没有再调工具 |

### 10.2 返修中被真实上游抓到的第二个信封

第一版白名单只允许 `type/sequence_number/headers`。用它跑真实 schedule（`schedule-fix2`）时，回合在协议阶段失败，store 的 `turn_terminal` 写明：

```
Protocol: the stream carried an event this adapter does not know: response.metadata
```

原件显示该事件的真实形状是 `type / sequence_number / response_id / metadata`，其中 `metadata` 是该代理的 moderation 结果（分类标志与 `is_blocked`，不含正文）。于是白名单按**已验证形状**补上 `response_id`（字符串）与 `metadata`（对象），并增加形状负例（`metadata` 为字符串要拒绝）。`schedule-fix2` 作为这次收紧的失败原件保留，未删除。

### 10.3 新字节与真实正例

- `target/release` 仍被用户运行中的桌面助手占用（`拒绝访问 (os error 5)`，未杀进程）；新二进制从 `target/release/deps/pet_harness.exe` 钉到固定副本：
  **`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix2.exe`**
  **sha256 `a627216d3e9b733c9095ffa2ee576bcdc6c710ef2e79b8b83b4803d0e045ebe4`**
  （中间版本 `pet-harness-responses-fix.exe` = `22ff1e16…`，即 §10.2 那次失败的字节，保留作对照。）
- 真实 schedule（`schedule-fix3`，新字节、`--protocol responses`、`authMode: none`）：**PASS**，4 次 `POST /v1/responses` 全 200，19/20 checks（1 skipped：attention 不适用），token 76081+194，channel 无失败。四次请求依次是
  `schedule_create{when:90,…}` → `schedule_list{}` → 交付文本 → checkpoint；每次响应都带 `response.metadata` 且都拿到 `response.completed`。
- 第一轮的正例 `schedule-final`、`schedule-4` 用**返修后的 driver** 重判仍 PASS（18/20，tokens 30647+173 / 44892+180），证明收紧后的判定没有把真实成功样本判死。

### 10.4 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **420 passed / 0 failed**（`responses_wire` 47 条，含 ① ② 新增 9 条） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver，含新增 `test_responses_wire.py` 4 条与 2 条 schema 用例） | **240 passed / 0 failed** |

### 10.5 未验（第二轮新增）

1. ① 的白名单只覆盖这台代理已观察到的两种信封；另一节点若发第三种 metadata 形状，会被明确拒绝而不是吞掉（这是设计，不是遗漏），但需要一次真实运行才能把它加入白名单。
2. ④ 的 `response-failed / no-terminal / response-truncated` 分类目前只有合成用例，没有真实上游产生的异常终态样本。
3. ③ 的“回填配对”只到“输出以 `call_id` 回归”的层面：driver 不校验 `function_call_output.call_id` 是否属于本次历史（H 侧负责配对），这一条仍是间接证据。
4. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 均未跑（同 §7）。
5. `target/release/pet-harness.exe` 仍是旧字节，待桌面助手退出后重编对齐。

---

## 11. 第三轮（二次复审 6 项，2026-12-09 傍晚）

§10 之后的复审指出 6 项仍不够严格；本节是这一轮的状态。⑥（compaction）复审通过，未再改动。

### 11.1 逐项

| # | 复审意见 | 修改 | 负例 / 正例 |
|---|---|---|---|
| ① metadata 形状 | 只查“键在白名单内”，只含 `type`、或 `metadata` 内新增 `error` 仍被丢弃 | `responses.rs` 新增 `is_known_metadata_envelope`：按名匹配、**全部键闭集**、**必需字段**（`response.metadata` 需 `sequence_number`/`response_id`/`metadata`；`codex…` 需 `sequence_number`/`headers`）、**嵌套形状**（`metadata` 必须恰为 `openai_chatgpt_moderation_metadata`，其下只允许 `prompt/generation/tool_call/tool_response` 且各为对象；`headers` 的值必须都是字符串）。任一不满足即按未知事件拒绝 | 负：缺必需字段、嵌套多出 `error` 组、header 值为数字、未知根键 —— 全 `Protocol` 拒绝。正：真实 moderation 形状仍通过（`schedule-fix4` 四响应各带一条） |
| ② 调用公告缺索引 | 缺 `output_index` 默认 0；同位置的新 `call_id` 覆盖原调用 | `absorb_item` 收 `Option<u64>`：**公告**（`output_item.added`）缺索引直接拒绝；同索引已有别的 call → 拒绝“two calls are announced”；**终态数组**位置与流内索引无关，遇到占用则取下一个空位（`free_call_index`），不覆盖已公告的调用 | 负：公告无索引、两公告同索引。正：终态数组在 0 号位列出另一个新调用，两个调用都保留且各自参数完整 |
| ③ 驱动逐项重建 | 索引命中不核对 `item_id`；任一消息有 delta 就丢弃其他消息的快照文本 | 文本改为**按消息 item 重建**：delta 按 `item_id`（否则该 `output_index` 已宣告的消息）归属，每条消息“有 delta 用 delta、否则用快照”，`done` 与终态同一 item 复用同一条记录（匿名记录会被具名快照收养）；参数片段要求**它携带的每个身份都一致**（index、`call_id`、`item_id` 三者互相核对），任一不符即 problem | 负：`item_id` 指向另一调用、无身份的文本 delta。正：一条消息走 delta、另一条只有快照时两段文本按序都在 |
| ④ 终态覆盖 | 后一个终态可覆盖前一个；事件名与 `response.status` 不核对；缺 `response` 对象也算成功 | `set_terminal` 拒绝第二个终态（保留第一个）；每个终态事件必须带 `response` 对象，且 `status` 必须等于事件名（`completed`/`incomplete`/`failed`），不符即 problem（不采纳状态） | 负：`failed`（无 error）后接 `completed`、`completed` 带 `status:"failed"`、无 `response` 对象 —— 都进 problem，通道判为失败/不可解析 |
| ⑤ usage 证据 | 汇总函数把缺值当 0，冲突只记不判 | `usage_facts` 公开；`prompt_tokens`/`completion_tokens` 缺值或拼写冲突返回 **None**（不再是 0）；新增 `journey_checks.usage_problems` 与专用旅程检查 **`usage-evidence`**：任一请求行拼写错误/冲突/缺计数即红；coverage 的合计只加可读值，并列出 `usageInvalidRows` | 负：chat 拼写混进 responses 行、缺 `output_tokens`、两套拼写冲突 —— 都列为 invalid；正：真实三份 artifact 的合计不变（76081/194、30647/173、44892/180） |
| ⑥ compaction | —— | 复审通过，未改 | —— |
| ⑦ nonce 证明 | 只证明 nonce 在工具输出里，未证明**只**在那里；未核对 `call_id` 配对；未查终态新调用 | `probes/verify-nonce.py` 扩到 7 条：第 1 轮请求/响应不含 nonce；第 1 轮恰好一次调用；第 2 轮 `function_call_output.call_id` **等于**第 1 轮 `function_call.call_id`（集合相等）；把输出清空后第 2 轮请求不再含 nonce（证明只经回填进入）；答复含 nonce；第 2 轮终态与流内都没有新调用 | 负：把 nonce 也塞进第 2 轮 user 消息 → `nonce rides only in the tool output` 红；把回填 `call_id` 改成第 1 轮没有的值 → `call_id … is round 1's` 红。正：`run-2` 7/7 ok |

### 11.2 新字节与真实正例

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix3.exe`
  **sha256 `a3b25256be78a23f1d121baea5494febb54fbe2eea90f2ce856464f884ab2b92`**
  （`target/release` 仍被用户运行的桌面助手占用，仍未杀；中间版 `22ff1e16…`、`a627216d…` 保留作历史。）
- 真实 schedule（`schedule-fix4`，新字节）：**PASS**，4 次 `POST /v1/responses` 全 200，
  **20/21 checks**（1 skipped：attention），token **76115+185**，channel 无失败；四次请求为
  `schedule_create{when:90,…}` → `schedule_list{}` → 交付文本 → checkpoint，全部 `completed`，
  每次响应都带 `metadata` 信封。
- 既有正例用本版 driver 重判全部仍 PASS：`schedule-fix3` 20/21（76081+194）、
  `schedule-final` 19/20（30647+173）、`schedule-4` 19/20（44892+180），`usageInvalidRows` 均为空。

### 11.3 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **426 passed / 0 failed**（`responses_wire` 53 条，本轮新增 6 条） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest` / `pytest selftest`（driver） | **247 passed / 0 failed**（本轮新增 7 条） |

### 11.4 未验（第三轮）

1. ① 的嵌套白名单只覆盖 `openai_chatgpt_moderation_metadata` 的四个组；另一节点若发新组会被明确拒绝，需要一次真实运行才能纳入。
2. ② 的“终态数组取下一个空位”只在合成用例里验证；真实上游的终态数组目前不引入新调用。
3. ④ 的三种坏终态只有合成样本；真实上游未产生过 `failed/incomplete/无终态` 的 Responses 流。
4. ⑤ 的 `usage-evidence` 在真实三份 artifact 上为绿，但没有“真实上游少报 usage”的样本。
5. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。
6. `target/release/pet-harness.exe` 仍是 `76d02bda…`，待桌面助手退出后重编对齐。

---

## 12. 第四轮（三审 4 项，2026-12-09 傍晚）

三审判定 ④（终态）与 ⑤（usage）已通过；本轮只改 ①②③⑦。

### 12.1 逐项

| # | 复审意见 | 修改 | 负例 |
|---|---|---|---|
| ① moderation 组内载荷 | 已知组只要求“是对象”，组内新增 `error` 仍被忽略 | `responses.rs` 把校验下探到每一层：组内只容 `omnimod`；`omnimod` 只容 `protection_type`(字符串)/`outputs`(数组)；每个 output 只容 `results`(数组)/`is_blocked`(布尔)；每个 result 只容 `category_flags`(布尔值对象)/`is_blocked`(布尔)。未知键（`error` 等）即按未知事件拒绝 | 负：`prompt.error`、output 多 `error`、`is_blocked` 为字符串、`category_flags` 非布尔 —— 全部拒绝。正：两种实测变体（`is_blocked` 在 result 内、在 output 上）都接受 |
| ② 重复 call_id 先核身份 | 已存在的 `call_id` 先改工具名再返回，绕过索引检查；重复公告缺索引/换索引/改名都可能被接受 | 合并前先核身份：**公告**重复时 `output_index` 必须等于首次出现的位置，缺失或不同即拒绝；任何重复（含终态快照）携带不同工具名即拒绝；通过后才幂等合并参数 | 负：重复公告缺索引、重复公告换索引、同一 `call_id` 两个工具名 —— 全拒绝。正：`added → done → 终态数组`（位置不同）仍合并为一次调用 |
| ③ driver 身份冲突 | 已知索引 + 未知 `item_id` 被接受；文本 delta 同带冲突 `item_id` 与索引时选前者 | `disagree` 增加“`item_id` 未公告即拒绝”；文本 delta 的 `item_id` 与已具名消息冲突即 problem（只有匿名记录才按 id 认领）；参数与文本共用同一套“所有身份必须一致”的判定 | 负：已知索引 + 未知 `item_id` 的参数片段、文本 delta 的 `item_id` 与索引指向不同消息 —— 都进 problem |
| ④ 终态 | 三审通过 | 未改 | —— |
| ⑤ usage | 三审通过 | 未改 | —— |
| ⑦ nonce 配对 | 两端都缺 `call_id` 时集合都是 `{""}` 仍判配对；第二轮仅 `output_item.added` 的新调用不检 | 只取**非空** id，且要求两端各恰一个、集合相等；`_calls` 同时统计 `output_item.added`，第二轮任何新调用（含只公告的）都判失败 | 负：两端 `call_id` 全删 → 配对失败；第二轮插入一条只有 `added` 的调用 → “no further call” 失败。正：`run-2` 7/7 ok |

### 12.2 真实上游又一次纠正了形状（`schedule-fix5`）

按“output 只容 `results`”收紧后，真实回合在协议阶段失败，`turn_terminal` 写明
`the stream carried an event this adapter does not know: response.metadata`。原件显示该节点把
`is_blocked` 放在 **output 层**（`{"results":[…],"is_blocked":false}`），而更早的节点放在
**result 层**。两种都是同一事实。校验器改为同时接受这两种实测形状，并各留一条正例；
`schedule-fix5` 作为这次过紧的失败原件保留。

### 12.3 字节与真实正例

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix5.exe`
  **sha256 `5ae36ccce1028063c26d13f5a0ca432bb66be1a81c160211faacdfefdc274cde`**
  （`target/release` 仍被用户运行的桌面助手占用，未杀；更早的 `a627216d…`、`a3b25256…`、
  `dd086940…` 逐个保留作历史。）
- 真实 schedule（`schedule-fix6`，新字节）：**PASS**，4 次 `POST /v1/responses` 全 200，
  **19/21 checks**（2 skipped：气泡被在场规则推迟、attention 不适用），token **76033+179**，
  channel 无失败；请求依次 `schedule_create{when:90}` → `schedule_list{}` → 交付文本 → checkpoint，
  四次全部 `completed`，`usageInvalidRows` 为空。
- 既有正例用本版 driver 重判全部仍 PASS：`schedule-fix4`（20/21，76115+185）、
  `schedule-fix3`（20/21，76081+194）、`schedule-final`（19/20，30647+173）、
  `schedule-4`（19/20，44892+180）。

### 12.4 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **433 passed / 0 failed**（`responses_wire` 60 条） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver） | **249 passed / 0 failed**（本轮 +2） |

### 12.5 未验（第四轮）

1. ① 的嵌套白名单覆盖 `omnimod` 的两层实测形状；第三层（`category_flags` 之外的 result 字段）一旦出现会被拒绝，需真跑后才可纳入。
2. ② 的“终态数组换位合并”只有合成用例；真实上游的 `done` 与终态目前同索引、同名。
3. ③ 的冲突身份只有合成样本。
4. ④/⑤ 维持上一轮状态：`failed/incomplete/无终态` 只有合成样本。
5. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。
6. `target/release/pet-harness.exe` 仍是 `76d02bda…`，待桌面助手退出后重编对齐。

---

## 13. 第五轮（四审 2 项，2026-12-10 凌晨）

四审只剩两项，其余全部保持。

### 13.1 逐项

| # | 复审意见 | 修改 | 负例 |
|---|---|---|---|
| ① 已知身份 + 错误索引 | `item_id` 已知但 `output_index` 指向未公告（或另一）位置时仍被接收；H 同形：`output_index` 未公告但 `call_id` 已知仍按 id 挂上 | **H**（`responses.rs::call_for_fragment`）：只要片段带了 `output_index`，该位置就必须是本响应已公告的调用，且 `call_id` 必须与它相同；位置未公告时直接拒绝，不再回退到 `call_id`。**driver**（`verify.py`）：参数片段同样要求“已公告位置 + 身份一致”，未公告位置即 problem，不再落到 `call_id`/`item_id` 分支；文本 delta 的 `item_id` 已知而 `output_index` 未公告同样拒绝（匿名记录仍可按 id 认领，保持原正例） | H：`output_index:7`（未公告）+ 已知 `call_id` → `Protocol` 拒绝。driver：参数片段与文本 delta 的“已知 item + 未公告 index”→ problem。正例：无 index、唯一 `call_id` 仍可挂；文本 delta 先于 `added` 的匿名认领仍工作 |
| ② nonce call_id 类型 | 复核器用 `str()` 归一，数值 `17` 与字符串 `"17"` 被当成同一个 id | `verify-nonce.py` 新增 `_call_id`：只接受**非空字符串**，**按原值直接比较**；两端各需恰一个 id 且集合相等，数值 id 视为“没有 id” | 负：第 1 轮把 `call_id` 写成数字 `17`、第 2 轮写成字符串 `"17"` → `call_id … is round 1's` 红（修改前会全绿）。正：`run-2` 7/7 ok |

### 13.2 字节

- **`target/release` 的占用已经解除**：本轮 release 构建不再报 `拒绝访问`，标准路径已更新并与 `deps/pet_harness.exe` 为同一文件（硬链接，同一 mtime）。
- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix6.exe`
  **sha256 `3bc725441f4007dcc5618cc159a59398d3d41491ae39382be1685011b9f54003`**
  `target/release/pet-harness.exe` 同为该值（不再落后）。

### 13.3 真实正例

- `schedule-fix7`（新字节）：**PASS**，4 次 `POST /v1/responses` 全 200，**19/21 checks**
  （2 skipped：气泡被在场规则推迟、attention 不适用），token **76078+173**，`usageInvalidRows` 为空；
  请求依次 `schedule_create{when:90}` → `schedule_list{}` → 交付文本 → checkpoint，全部 `completed`。
- 既有正例用本版 driver 重判仍 PASS：`schedule-fix6`（19/21，76033+179）、`schedule-fix4`
  （20/21，76115+185）、`schedule-final`（19/20，30647+173）、`schedule-4`（19/20，44892+180）。

### 13.4 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **434 passed / 0 failed**（`responses_wire` 61 条，本轮 +1） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver） | **251 passed / 0 failed**（本轮 +2） |

### 13.5 未验（第五轮）

1. ① 的“片段带未公告 index 但 `call_id` 已知”在 H 与 driver 都只有合成负例；真实上游的片段总带已公告 index。
2. ② 的类型负例是对 `run-2` 原件的人工篡改；真实上游目前只发字符串 id。
3. 四审通过的项（moderation 深层校验、重复 call_id 合并、终态规则、usage 证据）维持上轮状态，本轮未再改动。
4. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。

---

## 14. 第六轮（终审 1 项，2026-12-10 凌晨）

终审只剩一项，含两个子面；全部保持其余测试。

### 14.1 逐项

| 子项 | 修改 | 负例 |
|---|---|---|
| ① 非法索引类型不得按“缺失”处理 | **H**：新增 `stated_output_index`——没有 `output_index` 是 `Ok(None)`，有但读不成非负整数（字符串 `"7"`、浮点、布尔）是 `Err`，事件按协议拒绝；用于 `output_item.added/done`、`function_call_arguments.delta/done` 三处解析点。**driver**：同样的 `_stated_index`，文本 delta、参数片段、item 事件三处命中即 problem，绝不回退为“没有位置”，也绝不按 item_id/call_id 解析 | H：item 事件与参数片段的 `"output_index":"7"` → `Protocol` 拒绝。driver：文本 delta 的 `"7"`（文本不得按 item 落位）、参数片段的 `"0"`（参数不得挂上）、item 事件的 `"0"` → 三处都是 problem |
| ② 匿名消息不得认领已绑定其他索引的 ID | driver 的消息记录新增 `index`：只有**流事件**（`added`/`done`）绑定位置，终态数组的位置只属于数组本身；announcement/done 若把同一 item 报到另一个位置即 problem；匿名记录只能认领**尚未绑定**的 id，已绑定的 id 被匿名位置的 delta 命名即 problem | 负：`m_a` 在 5 号位公告后，0 号位（匿名记录）的 delta 声称 `item_id: m_a` → problem（“bound to output item 5”）；`done` 事件把 `m_a` 报到 0 号位 → “announced at output item 5 …” |

顺带修好一处内部模型：`absorb(item, index, final, binds)` 把“是不是终态快照”和“这个位置是不是流里的位置”分开——此前 `done` 与终态数组共用 `final=True`，会让终态数组的位置参与绑定。

### 14.2 字节

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix7.exe`
  **sha256 `d68e434b58256ae284a96c303ada8901d684d681352480f00454c418d9724916`**
- `target/release/pet-harness.exe` 与 `deps/pet_harness.exe` 均为同一字节（硬链接），标准路径不再落后。

### 14.3 真实正例

- `schedule-fix8`（新字节）：**PASS**，4 次 `POST /v1/responses` 全 200，**19/21 checks**
  （2 skipped：气泡被在场规则推迟、attention 不适用），token **44843+393**，`usageInvalidRows` 为空；
  请求依次 `schedule_create{when:90}` → `schedule_list{}` → 交付文本 → checkpoint，全部 `completed`、
  `problem` 为空。
- 既有正例用本版 driver 重判仍 PASS：`schedule-fix7`（19/21，76078+173）、`schedule-fix6`
  （19/21，76033+179）、`schedule-fix4`（20/21，76115+185）、`schedule-final`（19/20，30647+173）、
  `schedule-4`（19/20，44892+180）。

### 14.4 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **436 passed / 0 failed**（`responses_wire` 63 条，本轮 +2） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver） | **254 passed / 0 failed**（本轮 +3） |

### 14.5 未验（第六轮）

1. ① 的两端都只有合成负例；真实上游的 `output_index` 一直是整数。
2. ② 的“done 报到别的位置”“匿名认领已绑定 id”也只有合成样本。
3. 终审已通过的项（moderation 深层、重复 call_id、终态、usage、nonce 类型）维持原状，本轮未改。
4. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。

---

## 15. 第七轮（终审新增 2 项，2026-12-10 凌晨）

### 15.1 逐项

| 子项 | 修改 | 负例 / 对照 |
|---|---|---|
| ① driver 区分“字段缺失”与“显式 null” | `_stated_index(event)` 用哨兵判断键是否存在：**缺失**为 `(None, True)`，事件没表态，可由 `call_id`/`item_id` 定位；**存在但读不成非负整数**——字符串、浮点、布尔、**显式 `null`**——为 `(None, False)`，一律 problem。文本 delta、参数片段、item 事件三处共用 | 对照：片段**无** `output_index`、`call_id` 唯一 → 正常挂上；片段 `"output_index": null` → problem 且参数**不挂**；文本 delta 的 `null` → problem 且文本为空；item 事件的 `null` → problem |
| ② H 正文事件先校验索引再交付 | `ResponseState::refuse_unreadable_index`：`output_text.delta/done`、`refusal.delta/done`、`reasoning_*_text.delta/done` 在**写入 sink 之前**校验 `output_index`，字符串 `"7"` 等不可读值 → `Protocol` 拒绝并且该事件的文本一个字符都不交付 | 负：`output_text.delta` 带 `"output_index":"7"` + `"leaked sentence"` → `Protocol` 且 `sink.text` 为空；`output_text.done` 带 `"index":"0"` + 全文 → 同样拒绝且不交付 |

### 15.2 字节

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix8.exe`
  **sha256 `5bc27deac3f4b4ec775300558b7e168324fc7b0fea0c1daa280d8124e1982930`**
- `target/release/pet-harness.exe` 与 `deps/pet_harness.exe` 同为该字节（硬链接）。

### 15.3 真实运行（同一字节两次）

- `schedule-fix10`：**PASS**，4 次 `POST /v1/responses` 全 200，**19/21 checks**（2 skipped），
  token **44817+346**，`usageInvalidRows` 为空；`schedule_create{when:90}` → `schedule_list{}` →
  交付文本 → checkpoint，全部 `completed`、`problem` 为空。
- `schedule-fix9`（同字节，先跑的一次）：**协议侧同样干净**（4 次 200、调用与检查点完整、无 problem），
  但产品侧 `schedule-fired-once-on-time` 红：任务 `created_at 19:30:11Z / due 19:31:41Z`，
  `--schedule-wait` 内没有任何 `occurrence_end` 记录，气泡按在场规则推迟。这是产品调度器的时间样本，
  不是传输或协议缺陷，原件保留、未计入 PASS。
- 既有正例用本版 driver 重判仍 PASS：`schedule-fix8`（19/21，44843+393）、`schedule-fix7`
  （19/21，76078+173）、`schedule-fix6`（19/21，76033+179）、`schedule-fix4`（20/21，76115+185）、
  `schedule-final`（19/20，30647+173）、`schedule-4`（19/20，44892+180）。

### 15.4 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **438 passed / 0 failed**（`responses_wire` 65 条，本轮 +2） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver） | **257 passed / 0 failed**（本轮 +3） |

### 15.5 未验（第七轮）

1. ① 的 `null` 与“缺失”对照只有合成样本；真实上游不带 `output_index` 时也从不带 `null`。
2. ② 的“带文本的坏索引”只有合成 SSE；真实上游的索引一直是整数。
3. `schedule-fix9` 的调度未触发没有二读（`occurrence_end` 不存在），只记录为时间样本。
4. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。

---

## 16. 第八轮（终审 1 项：文本归属，2026-12-10 凌晨）

### 16.1 修改

H 的 `output_text.delta` / `output_text.done` 此前只校验 `output_index` 的**类型**。现在两步都做：

1. 类型：`refuse_unreadable_index`（缺失可放行，字符串/浮点/布尔/`null` 拒绝）；
2. **归属**：新 `refuse_mismatched_text_owner` 把事件的 `item_id` 与 `output_index` 对照本响应簿记的消息项——
   `message_index`（item → 公告位置）与 `message_at_index`（公告位置 → item）。两个方向都查：
   - 该 item 已公告在 A 位、文本却报 B 位 → `Protocol`；
   - 该位置属于另一个 item → `Protocol`。
   两个分支都在**写入 sink 之前**执行，因此被拒事件的文本一个字符都不交付。

顺带把 `absorb_item` 的“是否是流事件”单独成参（`binds`）：只有 `output_item.added/done` 的位置进入簿记，
终态数组的位置属于数组本身，不参与归属判定。

补充说明：`item_id` **缺失**的文本事件仍按原样交付（无法核对的不是矛盾）；只有“声明了 item 且位置与之矛盾”才拒绝。

### 16.2 回归

| 用例 | 断言 |
|---|---|
| `a_text_delta_whose_index_belongs_to_another_item_is_refused_before_any_text` | 消息公告在 0，delta 报 `output_index:1` + `item_id:msg_1` → `Protocol`，`sink.text` 为空 |
| `a_text_done_event_whose_index_belongs_to_another_item_is_refused_before_any_text` | 两个消息分别公告在 0/1，`done` 报 1 + `item_id:msg_1` → `Protocol`，`sink.text` 为空 |
| `a_text_delta_at_its_own_announced_position_still_delivers`（对照） | 公告在 0、delta 报 0 + 同一 id → 正常交付 `delivered` |
| driver 镜像 `test_a_text_delta_at_another_announced_position_is_refused_driver_side` | 同一形状在解析器侧同样 problem 且文本为空 |

### 16.3 字节

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix9.exe`
  **sha256 `5229feabde7ea5968280840057fff603041300a1c22555948b3b61eb88cbf361`**
- `target/release/pet-harness.exe` 与 `deps/pet_harness.exe` 同为该字节（硬链接）。

### 16.4 真实正例

- `schedule-fix11`（新字节）：**PASS**，4 次 `POST /v1/responses` 全 200，**19/21 checks**
  （2 skipped：气泡被在场规则推迟、attention 不适用），token **76092+163**，`usageInvalidRows` 为空；
  `schedule_create{when:90}` → `schedule_list{}` → 交付文本 → checkpoint，全部 `completed`、`problem` 为空。
  这一跑同时证明归属校验在真实流上不会误伤：真实 delta 带 `item_id` + `output_index`，全部匹配。
- 既有正例用本版 driver 重判仍 PASS：`schedule-fix10`（19/21，44817+346）、`schedule-fix8`
  （19/21，44843+393）、`schedule-fix7`（19/21，76078+173）、`schedule-fix4`（20/21，76115+185）、
  `schedule-final`（19/20，30647+173）、`schedule-4`（19/20，44892+180）。

### 16.5 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **441 passed / 0 failed**（`responses_wire` 68 条，本轮 +3） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver） | **258 passed / 0 failed**（本轮 +1） |

### 16.6 未验（第八轮）

1. 归属冲突只有合成 SSE；真实上游没有发过“整数索引但位置错”的文本事件。
2. 未声明 `item_id` 的文本事件仍按旧行为交付（这是有意的宽松，不是漏检）；若将来上游开始省略 id，需要重新评估。
3. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。

---

## 17. 第九轮（终审 1 项：簿记不得覆盖，2026-12-10 凌晨）

### 17.1 修改

| 位置 | 修改 | 回归 |
|---|---|---|
| H `responses.rs` 消息项登记 | `message_index`（id→位置）与 `message_at_index`（位置→id）登记前先核对：**同一 id 换位置**、**同一位置换 id** 都 `Protocol` 拒绝；只有“同一对”重复（`added` 后 `done`，同 id 同位置）幂等通过。任何一方都不被覆盖 | 负：同索引两个不同 id → “announced for … now …”；同 id 两个索引 → “announced at output item 0 and again at 1”。正：同 id 同位置重复 → 正常交付 |
| H 文本交付 | `output_text.delta/done` 在类型与归属检查之前先看 `self.fault`：**流一旦被拒，后续文本零交付** | `text_after_a_conflicting_pairing_delivers_nothing`：先交付 `first`，配对冲突后的 `leaked` 不出现，`sink.text == "first"` |

### 17.2 真实运行暴露的驱动缺陷（同批修好）

`schedule-fix12` 的第一个请求收到 **HTTP 502**（上游瞬时失败），transport 重试后成功：4 次请求里第 1 次 502、其余 200。
旧 `usage-evidence` 要求每一行都有可读 usage，于是把这次“没有答案、因而没有 usage”的重试判成证据缺陷。

修改：`verify.usage_counts(row)` 只把**得到 200 且未标记 channelFailure/aborted** 的请求算作“应有 usage”的行；
`journey_checks.usage_problems` 与 `verify.tap-usage-recorded` 都按它过滤，coverage 的 `usageInvalidRows`
也只列应答行。回归：`test_a_retried_channel_failure_owes_no_usage_statement`（502+200 → 无 problem，200 但无 usage → 仍 invalid）。

用修好的判定重判同一份原件：`schedule-fix12` **PASS**（19/21，token 30648+448，`usageInvalidRows` 空），
即这次 502 是通道重试，不是证据缺口。

### 17.3 字节

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix10.exe`
  **sha256 `6cffecbe5f3e76dd01140f218ce01481bd762d4cfa31dfbf10a2045d2e4ab3a1`**
- `target/release/pet-harness.exe` 与 `deps/pet_harness.exe` 同为该字节（硬链接）。

### 17.4 真实正例

- `schedule-fix12`（新字节）：4 次 `POST /v1/responses`（第 1 次 502 后重试成功，其余 200），
  `schedule_create{when:90}` → `schedule_list{}` → 交付文本 → checkpoint，全部 `completed`、`problem` 为空；
  重判 **PASS**，19/21 checks，token 30648+448。
- 既有正例重判仍 PASS：`schedule-fix11`（19/21，76092+163）、`schedule-fix10`（19/21，44817+346）、
  `schedule-fix8`（19/21，44843+393）、`schedule-fix4`（20/21，76115+185）、`schedule-final`（19/20，30647+173）、
  `schedule-4`（19/20，44892+180）。

### 17.5 测试

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **445 passed / 0 failed**（`responses_wire` 72 条，本轮 +4） |
| `cargo test -p pet-harness --lib --test cli_no_backend --test config_service --test h0_w21_responses --test h0_w12_protocol --test connection_identity --test fish_school_provider` | **185 passed / 0 failed** |
| `python -m selftest.run_selftest`（driver） | **259 passed / 0 failed**（本轮 +1） |

### 17.6 未验（第九轮）

1. 簿记冲突只有合成 SSE；真实上游没有在同一流里发过“同 id 换位置”或“同位置换 id”的消息。
2. “冲突后零交付”只覆盖 `output_text.delta/done`；`refusal`/`reasoning` 的文本在冲突后仍会走各自分支（`finish` 仍返回错误，不会当成功答案）。
3. `schedule-fix12` 的 502 是一次瞬时上游失败，没有复现窗口，不能据此评估 502 频率。
4. 全矩阵、steer/取消、chat 真实回合、设置页保存 `responses + none`、`xtask check` 仍未跑。

---

## 18. 第十轮（真实矩阵暴露的白名单两种形状，2026-12-10 上午）

### 18.1 修改（只按真实事件形状扩展）

| 位置 | 修改 |
|---|---|
| `MODERATION_GROUPS` | 增加 `commentary`，且**只接受空对象**（矩阵里 27 次出现，全部是 `{}`；带载荷即未知形状） |
| 检测器 | `omnimod` 之外增加 `wellbeing`；两者共用外层校验（`protection_type` 字符串、`outputs` 数组、output 只容 `results`/`is_blocked`、`is_blocked` 必须布尔） |
| `wellbeing` 结果 | 只容 `labels`/`_modapi_scores`/`is_blocked`；`labels` **必需**且为字符串数组，`_modapi_scores` **必需**且为数值对象 |
| `omnimod` 结果 | 保持 `category_flags`（布尔值对象）、可选 `is_blocked` |

没有恢复“未知事件按缺键放行”的宽泛豁免：未知事件仍按名拒绝，白名单之外的组/检测器/结果字段都拒绝。

实现中先写错过一次层级（把“组内的键”当成组名），由临时探针发现并改正后删除探针；提交的代码是修正后的层级：`未登记组 → 拒绝`、`commentary → 必须空`、`组内键 = 检测器`。

### 18.2 形状证据

`kimi-live-gpt-fix10` 全目录（296 个含 metadata 的响应文件、170 个 metadata 事件）统计：

- 组：`prompt` 170、`generation` 170、`tool_call` 170、`tool_response` 170、`commentary` 27。
- 检测器（只在 `prompt` 下）：`omnimod`、`wellbeing`。
- output 键（两种检测器）：`results` + `is_blocked`。
- 结果键：`omnimod` → `category_flags`；`wellbeing` → `labels` + `_modapi_scores`。
- `labels` 全部为 `[]`；`_modapi_scores` 的值全部是浮点数。
- 对整个 `scratch-recover` 再扫一遍：`wellbeing` 结果共 2 条，`labels` 仍为 `[]`，分数仍为浮点。

### 18.3 回归

| 用例 | 断言 |
|---|---|
| `the_live_matrix_moderation_shapes_are_accepted` | 5 组 + 双检测器（wellbeing 带 `labels:[]`、浮点 `_modapi_scores`）→ 文本正常交付 |
| 既有两条 omnimod 变体 | 仍接受 |
| `a_commentary_group_that_grew_a_payload_is_refused` | `commentary` 内带检测器 → 拒绝 |
| `a_wellbeing_result_with_an_unknown_field_is_refused` | 结果内多出 `error` → 拒绝 |
| `a_wellbeing_result_whose_scores_or_labels_have_the_wrong_shape_is_refused` | 分数为字符串、`labels` 为字符串 → 各自拒绝 |
| `an_unverified_detector_is_refused` | 未登记检测器 → 拒绝 |

### 18.4 门禁

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **450 passed / 0 failed**（`responses_wire` 77 条，本轮 +5） |
| `cargo test -p pet-harness --test h0_w21_responses` | **3 passed / 0 failed** |
| `cargo clippy --workspace --all-targets` | 0 warning / 0 error |
| `cargo fmt --check` | 干净（只对改动的两个文件跑了 rustfmt） |
| `cargo run -p xtask -- check` | `PASS: no drift found` |
| `cargo test --workspace` | **`WORKSPACE_EXIT=0`**：3321 passed / 0 failed（257 个 test-result 块，日志 `kimi-live-gpt-responses/workspace-test-fix11.log`，约 20 分钟） |

### 18.5 真实 fs_write（`steer-fs-1`，新字节）

- 10 次 `POST /v1/responses`，全部 200；moderation 组里 **第 2、3 次响应带 `commentary`** —— 旧白名单会把这两条 `completed` 响应判成 `provider_error`，而写入发生在第 4、6 次，所以旧代码下这一轮必然在写盘前就死掉。
- 模型依次调用 `fs_read` → `fs_list` → `plan_update` → `fs_write(steer-out/01.md)` → `fs_list` →
  `fs_write(steer-out/02.md)`、`fs_write(steer-out/03.md)` → 读回三份 → 收尾；
  **工作区里真实存在** `steer-out/01.md`、`02.md`、`03.md`（各 12 字节，内容分别是 `01 青杉港`、
  `02 白鹭桥`、`03 石榴坡`，`workspace-after.json` 有 sha256）。
- 判定：13/15 checks。唯一的红是 `terminal-expected`：该轮以 `turn_verification_inconclusive` 结束
  （模型声称完成但没有提供 verification spec），是产品/模型行为，不是传输或协议问题；
  `steer-artifacts` 通过。

### 18.6 字节

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix11.exe`
  **sha256 `3a267a1499a9959dee41af519ec2739f59ff76cc959212c81da7fbd02f82df4f`**
- `target/release/pet-harness.exe` 与 `deps/pet_harness.exe` 同为该字节（硬链接）。

### 18.7 未验（第十轮）

1. `wellbeing` 这次真实运行没出现（只在更早的 fish 矩阵里出现），其形状由 wire 用例与 296 文件扫描固定。
2. `commentary` 带载荷从未出现；现在的规则是“必须为空”。
3. `wellbeing` 的 `labels` 只见过空数组，元素类型按“字符串”校验；若上游发结构化标签会被明确拒绝。
4. 未跑全矩阵；steer_cancel 的取消回合、attention 的 8 轮、goal/fish 未在本字节上复跑。

---

## 19. 第十一轮（wellbeing 收紧到已验证组与必需字段，2026-12-10 上午）

### 19.1 修改

| 位置 | 修改 |
|---|---|
| `moderation_group_is_known` | 现在带组名：`wellbeing` 只在 **`prompt`** 组被接受（它只在这一组被观察过）；`generation`/`tool_call`/`tool_response` 下的 `wellbeing` 一律拒绝。`omnimod` 的判定不变。 |
| `wellbeing_payload_is_known`（新） | `outputs` **必需**且为数组；每个 output **必需**有 `results` 数组（`is_blocked` 可选布尔）；每个 result 必须带 `labels`（字符串数组）与 `_modapi_scores`（数值对象），且只容 `is_blocked` 这一额外键 |
| 共用校验 | `omnimod` 仍用原有的“可缺省”语义（`outputs`/`results` 缺省即无内容可查）；`wellbeing` 不用它——一个什么都没说的 wellbeing 检测器不是已验证形状 |

### 19.2 回归（wire，全部要求 `Protocol`）

| 用例 | 断言 |
|---|---|
| `a_wellbeing_detector_outside_the_prompt_group_is_refused` | `wellbeing` 出现在 `generation`、`tool_call`、`tool_response` 三组 → 各自 `Protocol` |
| `a_wellbeing_detector_missing_outputs_or_results_is_refused` | 无 `outputs`、output 无 `results` → 各自 `Protocol` |
| `a_wellbeing_result_missing_labels_or_scores_is_refused` | result 缺 `labels`、缺 `_modapi_scores` → 各自 `Protocol` |
| 既有正例 | `prompt` 下 omnimod + wellbeing（`labels:[]`、浮点分数）+ 五组（含 `commentary:{}`）仍接受并交付文本 |

### 19.3 门禁

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers` | **453 passed / 0 failed**（`responses_wire` 80 条，本轮 +3） |
| `cargo test -p pet-harness --test h0_w21_responses` | **3 passed / 0 failed** |
| `cargo clippy --workspace --all-targets` | 0 warning / 0 error |
| `cargo fmt --check` | 干净 |
| `cargo run -p xtask -- check` | `PASS: no drift found` |
| `cargo test --workspace` | **`WORKSPACE_EXIT=0`**，3326 passed / 0 failed（日志 `workspace-test-fix12.log`） |

### 19.4 真实 fs_write（`steer-fs-2`，新字节）

- 7 次 `POST /v1/responses` 全 200；moderation 里 `commentary` 出现 1 次、被正常放行（旧代码会在此
  判 `provider_error`）；未出现 `wellbeing`（其形状由 §18.2 的 296 文件扫描与 wire 用例固定）。
- `steer-out/01.md`、`02.md`、`03.md` 再次真实落盘（`workspace-after.json` 有 sha256）。
- 判定 13/15：唯一红项仍是 `terminal-expected` = `turn_verification_inconclusive`（模型声称完成但未给
  verification spec），与前一次同因，属产品/模型行为；`steer-artifacts` 通过。

### 19.5 字节

- 固定副本：`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix12.exe`
  **sha256 `02f4c3f0c8f54b96b2057f23e8efebc2bff3279fa3b28a6b1a57272aabb9a5a1`**
- `target/release/pet-harness.exe` 与 `deps/pet_harness.exe` 同为该字节（硬链接）。

### 19.6 未验（第十一轮）

1. `wellbeing` 仍未在真实运行中出现；其“只在 prompt”“必需 outputs/results/两个分数键”由 wire 用例固定。
2. `wellbeing` 的 `labels` 仍只见空数组，元素按字符串校验。
3. `commentary` 带载荷、`wellbeing` 缺字段都只有合成样本。
4. 未跑全矩阵；steer_cancel 取消回合、attention、goal/fish 未在本字节复跑。

---

## 20. 第十二轮（wellbeing 负例的证据强度，2026-12-10 上午）

复审判定：wellbeing 的四个缺字段负例只断言了 `Err`，没有区分错误类别。本轮只改测试。

### 20.1 修改（无生产代码改动）

`crates/pet-providers/tests/responses_wire.rs` 中 `wellbeing` 的负例全部改为显式匹配并断言类别：

| 用例 | 覆盖的缺字段 | 现断言 |
|---|---|---|
| `a_wellbeing_detector_missing_outputs_or_results_is_refused` | 缺 `outputs`；output 缺 `results` | 两者都 `error.class == ProviderErrorClass::Protocol` |
| `a_wellbeing_result_missing_labels_or_scores_is_refused` | result 缺 `labels`；缺 `_modapi_scores` | 两者都 `Protocol` |
| `a_wellbeing_result_with_an_unknown_field_is_refused` | result 多出 `error` | `Protocol` |
| `a_wellbeing_result_whose_scores_or_labels_have_the_wrong_shape_is_refused` | 分数为字符串；`labels` 为字符串 | 各自 `Protocol` |
| `a_wellbeing_detector_outside_the_prompt_group_is_refused` | 三个非 prompt 组 | 各自 `Protocol` |

断言消息写明“是协议拒绝，不是别的错误类别”，因此将来若这些形状改为以 transport/malformed 等类别失败，测试会红。

### 20.2 运行结果（Responses 聚焦）

| 命令 | 结果 |
|---|---|
| `cargo test -p pet-providers --test responses_wire wellbeing` | **5 passed / 0 failed**（80 条中筛出 5 条 wellbeing 用例） |
| `cargo test -p pet-providers --test responses_wire` | **80 passed / 0 failed** |
| `cargo test -p pet-providers` | **453 passed / 0 failed** |
| `cargo test -p pet-harness --test h0_w21_responses` | **3 passed / 0 failed** |
| `cargo fmt --check` | 干净 |
| `cargo clippy -p pet-providers --all-targets` | 0 warning / 0 error |

### 20.3 字节

本轮**没有改生产代码**，因此没有重编：`target/release/pet-harness.exe`（2026-12-10 07:22:03 构建）
与固定副本仍是

**sha256 `02f4c3f0c8f54b96b2057f23e8efebc2bff3279fa3b28a6b1a57272aabb9a5a1`**
（`D:/dsh-pet-4.5/scratch-recover/kimi-live-gpt-responses/pet-harness-responses-fix12.exe`）。
上一轮的 `cargo test --workspace`（`WORKSPACE_EXIT=0`，3326 passed）判的就是这同一份生产代码，
测试改动不影响该结论；本轮未重跑 workspace 全量。

### 20.4 未验（第十二轮）

1. 四个缺字段负例仍是合成 SSE；真实上游从未发过缺字段的 wellbeing。
2. 断言的是类别，不排除将来某天“协议拒绝 + 不同文案”；本轮没有把文案写死。
3. 未重跑 workspace 全量、未跑全矩阵（生产字节未变，沿用上一轮结论）。
