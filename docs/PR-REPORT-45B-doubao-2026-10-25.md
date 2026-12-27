# 豆包 TTS 按音色前缀选资源号（issue #374，2026-10-25）

> **基线**：`f999d77a`　**分支**：`wt-45b-doubao`（工作树 `D:/dsh-pet-wt-45b-doubao`，改动**未提交**）
> **日期**：2026-10-25
> **范围**：2 个文件（实现 1、测试 1）+ 本报告；无新增/删除文件
> **关联**：issue #374（`gh issue view 374`）

## 一、核心特性

豆包语音 2.0 的资源号原来写死成 `seed-tts-2.0`。声音复刻音色（`S_` / `ICL_` 开头）
必须配 `seed-icl-2.0`，配错时服务端**固定**回
`55000000 resource ID is mismatched with speaker related resource`——issue #374 的现场日志
就是这么来的：复刻音色在「音色」框里能填（该字段本来就 `allow_custom=True`），但填了
永远合不出声。

本改动按 **speaker 前缀**选资源号：

| 音色 | 前缀 | 资源号 |
|---|---|---|
| 公开 2.0 音色（`zh_female_*_uranus_bigtts` 等） | 其它一律 | `seed-tts-2.0`（= 原常量，逐字不变） |
| 声音复刻 2.0 音色 | `S_` / `ICL_`（大小写、首尾空白归一后判） | `seed-icl-2.0` |
| 空 / `None` / 纯空白 | — | `seed-tts-2.0`（与 `plan()` 的默认音色兜底一致） |

**红线 / 不变量**

- 只用公开音色的用户：请求体、header（含 `X-Api-Resource-Id: seed-tts-2.0`）、缓存键
  （`flavor()`）**一个字节都没变**；证据见 §五 的变异测试与「改造前的通行用例」。
- 资源号**不进缓存键**，也不改变发出去的音色本身（只改选资源号时的归一）。
- 日志与错误文案**不含 API Key**（有断言守着，见 §六）。
- 不新增任何持久设置（设置页零改动，理由见 §七）。

## 二、修改文件说明

`git diff --numstat`（真实输出）：

```
35	10	pet/tts/doubao.py
137	2	tests/test_tts_doubao.py
```

（本报告为新文件，未跟踪，不计入上面的 numstat。）

### 实现：`pet/tts/doubao.py`（+35 / −10）

| 位置 | 改了什么 | 为什么 |
|---|---|---|
| 模块 docstring（第 6–16 行） | `X-Api-Resource-Id` 一行改成两个资源号并列；`55000000` 的解释补上「复刻音色是 `S_`/`ICL_` 开头、必须配 `seed-icl-2.0`」 | 原文「2.0 的固定资源号；别的值一律 not granted」在改动后**是错的**，且正是 issue 里误导排查的那句话 |
| 常量区（+`CLONE_RESOURCE_ID` / `CLONE_SPEAKER_PREFIXES`） | 新增两个常量；`RESOURCE_ID` 值不动 | `RESOURCE_ID` 仍是公开音色的资源号，语义收窄但不改值——外部若有人读它（grep 无，见下）不会变 |
| 常量区（+`API_ERROR_CODE = "doubao_api_error"`） | 请求被服务端拒绝 / 传输失败 / 产物异常用新错误码 | 原来这些失败全都抛 `TtsUnavailable(AVAILABILITY_CODE)`，即 `doubao_key_missing`；`pet/voice/chime_service.py:329` 把 `exc.code` 塞进降级文案，于是「Key 配好了、只是音色和资源号不匹配」在用户气泡里变成 `语音合成失败（doubao_key_missing\|RuntimeError: edg…）`（issue 第二行 warning 原文）。**把资源号不匹配说成缺 Key，方向直接带偏**——这就是任务要求「措辞会误导就一并修正」的落点 |
| 新增 `_resource_for(speaker)` | `str(speaker or "").strip().upper()` 后 `startswith(("S_", "ICL_"))` | 归一空值/大小写/首尾空白；只用于选资源号，**不影响**发出去的音色 |
| 新增 `_build_request(api_key, text, speaker)` | 把 `_fetch` 里「组 body + 造 Request」整块原样搬出来，header 用 `_resource_for(speaker)` | 让「真正发给服务端的那个 Request」成为可被测试观察的产物（验收要求）。搬移是纯搬运：body/header 内容与顺序一字未改 |
| `_fetch` | 只剩 `request = _build_request(...)` + opener + 解析；`55000000` 分支的错误码→`API_ERROR_CODE` | 同上；错误码换成不再声称缺 Key 的那个 |
| `synth` 的 4 处 `raise` | `豆包合成失败` / `豆包返回空音频` / `豆包产物为空` / `豆包产物不可读` 的错误码→`API_ERROR_CODE`；**`if not key` 那处保持 `AVAILABILITY_CODE`** | 只有「真没配 Key」才报缺 Key，其余都是请求/产物失败；最后一条由新测试 `test_missing_key_still_reports_the_key_code` 守着，防止修正过头把缺 Key 的语义吃掉 |

### 测试：`tests/test_tts_doubao.py`（+137 / −2）

`−2` 是文件头 docstring 的两行（原文「两条硬约束」→ 补第 ③ 条资源号），其余为新增 8 组用例：

| 用例 | 覆盖 |
|---|---|
| `test_public_speakers_keep_the_public_resource`（6 参数） | 三个公开音色 + 空串 + 纯空白 + `None` → `seed-tts-2.0` |
| `test_clone_speakers_select_the_clone_resource`（5 参数） | `S_` / `ICL_` / 带首尾空白 / 小写 `s_` / 小写 `icl_` → `seed-icl-2.0` |
| `test_fetch_sends_the_selected_resource_header`（4 参数） | **只看真实交给 `opener.open()` 的 Request**：公开音色与空串发 `seed-tts-2.0`，`S_`/`ICL_` 发 `seed-icl-2.0` |
| `test_fetch_keeps_the_speaker_verbatim_in_the_body` | 归一只发生在选资源号，请求体里的音色原样 |
| `test_synth_with_clone_speaker_sends_the_clone_resource` | 从 `plan()` 到 `synth()` 到 header 的整条链 |
| `test_server_rejection_is_not_reported_as_a_missing_key` | `55000000` 帧 → 错误码不是 `doubao_key_missing`、文案带服务端原文、**不含 API Key** |
| `test_transport_failure_is_not_labelled_key_missing` | 传输异常 → 错误码不是缺 Key、文案不含 API Key |
| `test_missing_key_still_reports_the_key_code` | 真缺 Key 时仍是 `doubao_key_missing`（反向守卫） |

网络边界只替换 `urllib.request.build_opener`（一次网络往返无法确定性测试），**没有** mock
`_fetch` / `_build_request` / provider 本身。

### 未改动（明确没动）

- `pet/voice/chime_service.py`：`logger.warning("%s 当前不可用（%s）…")` 是四个 provider 共用的一行。
  它的问题是「用了一个泛化词」，而**真正把原因说错的**是 doubao 抛出去的错误码——错误码换掉
  后，同一行日志变成 `doubao 当前不可用（豆包返回 55000000：resource ID is mismatched …）`，
  括号里是服务端原文，不再有错误归因。为此去改共用文案会把 edge/mimo/sapi 一起牵动，收益为负。
- 设置页 / `TtsField` / config 键：零改动（理由见 §七）。
- `RESOURCE_ID` 的导出面：改造前 `grep -rn "RESOURCE_ID\|X-Api-Resource-Id" pet tests tools` 只有
  `pet/tts/doubao.py` 三处命中（docstring 第 8 行、常量第 44 行、header 第 149 行），
  **没有别处 `import` 这个符号**（改后唯一的跨文件引用是本次新增测试里的属性读取
  `doubao.RESOURCE_ID`），所以不需要保留旧行为兼容层。

## 三、实现要点

- **判据只看前缀，不看长度**：`startswith(("S_", "ICL_"))` 在 `.strip().upper()` 之后执行。
  大小写归一让用户手打 `s_xxx` 也能选对资源号；但**发出去的音色保持原样**（服务端若大小写敏感，
  那是另一件事，不在本次范围内——见 §八 未验项）。
- **为什么抽出 `_build_request` 而不是加参数**：验收要求「断言发给服务端的 header 真的用了选出来的
  资源号」。要么让测试去看 `_fetch` 的局部变量（要 mock 掉 URL 打开，观察成本高且容易只测到
  「我自己的变量」），要么把「构造请求」做成纯函数、让测试在 `opener.open()` 这一层拿真实的
  `Request`。选后者：`_build_request` 纯函数无 IO，`_fetch` 只剩一次 open。
- **错误码分层的边界**：`AVAILABILITY_CODE`（`doubao_key_missing`）的语义是 `TtsProvider.availability()`
  的原因码，服务层据此给「去填 Key」的降级提示。把请求失败也塞进这个码，等于让服务层对着一份
  配好的 Key 劝用户去填 Key。故新增 `API_ERROR_CODE`；`AVAILABILITY_CODE` 仍只由「`api_key` 为空」
  这一条路径产生。

## 四、性能分析

**方法（可复现）**

- 隔离差值：`PYTHONPATH=<worktree> python /tmp/bench_doubao_delta.py`（best-of-7，`n=50000`，
  只把 `_resource_for` 换成 `lambda s: RESOURCE_ID`，其余代码路径完全相同）；
- 单项：同脚本 `n=200000` best-of-7；
- 内存：`PYTHONPATH=<worktree> python /tmp/bench_doubao_mem.py`（tracemalloc，累计 2 万→20 万次）；
- 环境：Windows 10 x64 / CPython 3.13.7 / 单机（非空载，见下面的噪声说明）。

| 指标 | 实测 | 归属 |
|---|---|---|
| `_resource_for("S_jlD0Of1j2")` | **0.173 µs/次**（n=200000，best-of-7） | 新增 |
| 被它替代的表达式（直读模块常量） | 0.040 µs/次 | 既有 |
| **净增量（选资源号）** | **+0.133 µs/次** | 新增 |
| `_build_request()` 整条构造路径 | 13.0–13.7 µs/次（n=50000，best-of-7） | 既有（搬移） |
| 新增那一步占构造路径 | 0.173 / 13.4 ≈ **1.3%** | 新增 |
| tracemalloc 累计增长 | 2 万次 1333 B → 5 万 1528 B → 10 万 1699 B → 20 万 1822 B | — |
| 稳态内存斜率 | 10 万→20 万次仅 +123 B ≈ **0.0012 B/次**（无按次累积） | — |

**逐条回答**

1. **稳态开销变了多少**：每**一次合成请求**多一次 `_resource_for` 调用，实测 **+0.133 µs**。
   调用频率 = 每次 TTS 合成长 1 次（`_build_request` 只在 `_fetch` 里被调一次，且 `_fetch` 每次
   合成只调一次；报时/朗读都有缓存，命中缓存时根本不进来）。相对 13.4 µs 的请求构造是 1.3%。
2. **新增路径的绝对成本与触发频率**：0.133 µs × 1 次/合成。合成本身是一次 HTTP 往返
   （本机**测不了**：不许联网、也没有 API Key），即便按保守 100 ms 计，这一项是它的
   **1.3×10⁻⁶**。
3. **有没有新的系统调用 / 网络 / 磁盘 / 线程**：**0**。diff 里新增的行只有 `str()` / `.strip()` /
   `.upper()` / `.startswith()` 与一次函数调用；没有新 import（`urllib` / `json` / `uuid` 原本就在），
   `_fetch` 仍然只 `build_opener` 一次、`open` 一次、`read` 一次，文件读写、子进程、线程数与改动前
   完全相同（`synth` 的其余分支一行未动）。
4. **内存/缓存**：模块级只多 3 个字符串常量（`seed-icl-2.0` / `("S_","ICL_")` / `doubao_api_error`）。
   上表的按次斜率 0.0012 B/次 说明**没有按次保留**（若有 1 KB/次泄漏，20 万次应是 ~200 MB 量级）。
   缓存键未变（`flavor()` 未动），既有缓存不会失效。

> **噪声说明**：本机非空载。用「常量返回 vs 真实选号」做交叉对照时，同样的工作量在公开音色
> 路径上量到 +1.27 µs、复刻音色路径上 +0.43 µs（3 倍差），说明这两个数的离散度大于真实增量，
> 所以 §四 采用的是**单函数隔离测量**（0.173 vs 0.040 µs）而不是交叉差值。

## 五、实机运行记录

> 本机 = 开发机（Windows 10 x64，CPython 3.13.7）。**没有** API Key、**不许**联网，所以「真实
> 服务端返回 mp3」这一步本机做不到（见 §八）。

**① 根因现场是否真实存在**（代码层复现，非 mock 服务端）：改造前 `_fetch` 的 header 里资源号是
常量，直接查 HEAD 即可：

```
$ git show HEAD:pet/tts/doubao.py | grep -n "RESOURCE_ID\|X-Api-Resource-Id"
8:X-Api-Resource-Id: seed-tts-2.0      ← 2.0 的固定资源号；别的值一律 not granted
44:RESOURCE_ID = "seed-tts-2.0"
149:            "X-Api-Resource-Id": RESOURCE_ID,
```

即：`S_jlD0Of1j2` 这类复刻音色必然带着 `seed-tts-2.0` 发出去，与 issue 的 `55000000` 对得上。
issue 报告的现场日志（服务端原文）是唯一的外部证据，本机未能重放（无 Key / 不许联网）。

**② 改造前公开音色的行为被钉住**：在**未改产品代码**的时候就跑了新测试（见 §六 的 red 运行），
`test_fetch_sends_the_selected_resource_header[zh_female_peiqi_uranus_bigtts-seed-tts-2.0]` 与
`[…[]-seed-tts-2.0]`（空音色）**当场通过**——证明这两条路径的资源号改造前后逐字一致，而同一批
复刻音色用例是红的。这就是「公开音色逐字不变」的机器证据。

**③ 变异测试（断言有效性）**：改回旧实现，看新断言是否真的抓得住。

| 注入的缺陷 | 结果 | 抓住它的用例 |
|---|---|---|
| header 退回 `RESOURCE_ID`（不选号） | `3 failed, 24 passed in 2.26s` | `test_fetch_sends_the_selected_resource_header[S_jlD0Of1j2-…]`、`[…ICL_abcXYZ-…]`、`test_synth_with_clone_speaker_sends_the_clone_resource` |
| `55000000` 分支退回 `AVAILABILITY_CODE` | `1 failed, 26 passed in 2.80s` | `test_server_rejection_is_not_reported_as_a_missing_key` |

两次注入后都用 `cp /tmp/doubao.py.bak pet/tts/doubao.py` 原样还原，`md5sum` 与备份一致
（`87da8f4ceed2637ab83da5f0b13b26ca`），还原后重跑 `27 passed` + ruff 全绿。

**④ 用户可见行为**：**未在真机 UI 上确认**。需要一份能合成复刻音色的 API Key，并且要联网——
两者本机都不具备，属「不能自动验证」，理由即此（不是省掉了）。

## 六、测试与验证

| 门 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `python -m ruff check pet tests tools` | `All checks passed!`（exit 0） |
| 聚焦（先红） | `QT_QPA_PLATFORM=offscreen python -m pytest tests/test_tts_doubao.py -p no:cacheprovider -q`（**未改产品代码**） | `16 failed, 11 passed in 4.60s` |
| 聚焦（后绿） | 同上（改完代码） | `27 passed in 1.83s` |
| 相关族 1 | `… pytest tests/test_tts_doubao.py tests/test_tts_diagnostics.py tests/test_tts_secrets.py tests/test_voice_chime.py -p no:cacheprovider -q` | `192 passed in 4.14s` |
| 相关族 2 | `… pytest tests/test_voice_chime_service.py tests/test_voice_chime_settings_layout.py tests/test_voice_chime_mimo.py tests/test_tts_edge.py -p no:cacheprovider -q` | `175 passed in 13.20s` |
| 架构红线（子集） | `… pytest tests/test_architecture.py -k "tts or line_budget" -p no:cacheprovider -q` | `4 passed, 17 deselected in 1.72s` |
| 交付纪律 | `… pytest tests/test_pr_report_discipline.py -p no:cacheprovider -q` | `1 failed, 302 passed in 6.21s`：三节标题校验通过，唯一红的是「未在 `docs/INDEX.md` 登记」——按指令不在此工作树登记，见 §七/§八 |

**全量 `pytest` 按指令未跑**（只跑聚焦与相关族，均在 `QT_QPA_PLATFORM=offscreen` + `-p no:cacheprovider` 下）。

red 的 16 条全部是这次新增的用例（`_resource_for` 尚不存在 → `AttributeError`；header 仍是常量；
`55000000` 仍报 `doubao_key_missing`），既有 7 条老用例在所有运行里始终通过。red 时那 11 条
`passed` 里有 4 条是本次新增的「不变式」用例（两条公开音色 header、请求体音色原样、真缺 Key 仍报
缺 Key）——它们**本来就该**在改造前通过，这正是「公开音色逐字不变」的证据。

## 七、已知限制与后续

- **没有加设置页的「资源号」高级字段**（issue 里注明是可选项）。理由三条：
  1. `docs/SETTINGS-CHANGE-GATES.md` 的准入条款明确排除「可由应用稳定推断的实现参数」，
     资源号正是这种参数：它由音色唯一决定，服务端自己就这么判；
  2. 加一个可手填的资源号等于给「公开音色」增加一个能把它搞坏的自由度——填错同样是
     `55000000`，而用户拿不到「该填什么」的信息，比现在的自动选更差；
  3. 新持久设置要付整套门禁成本（config 键登记 / 清洗 / 迁移 / 设置页布局 / 脏草稿语义 /
     `SETTINGS-CHANGE-GATES` 的准出证据），为一个可推导的值不划算。
  若将来真的出现前缀判不出来的资源族（例如新增第三种资源），再按 issue 的选项加
  `advanced` 字段，语义定为「留空 = 按前缀自动选，显式值优先」，那时再走设置门禁。
- **`docs/INDEX.md` 未改**（按指令由主线统一登记）。请主线在 §「PR 报告存档」加一行：
  `- [豆包 TTS 按音色前缀选资源号（issue #374，2026-10-25）](PR-REPORT-45B-doubao-2026-10-25.md)：…`
  —— 否则 `tests/test_pr_report_discipline.py::test_report_is_registered_in_index[PR-REPORT-45B-doubao-2026-10-25.md]` 保持红色。

## 八、风险与回滚

**风险点**

1. **前缀规则是启发式的**：若哪天出现以 `S_` / `ICL_` 开头的公开音色，会被误判成复刻音色并收到
   `55000000`；反之若服务端给复刻音色换了前缀（不再 `S_`/`ICL_`），就退回公开资源号、同样
   `55000000`。缓解：错误码已与「缺 Key」分开，warning 里带服务端原文，日志能直接看出是资源号问题；
   规则集中在一个 3 行函数里，改一行即可。
2. **大小写只归一在选号一侧**：用户手打 `s_xxx` 会拿到 `seed-icl-2.0`，但请求体仍发 `s_xxx`。
   若服务端对音色大小写敏感，用户仍会失败——只是失败原因不再被误标成缺 Key。**这条没验证**
   （无 Key）。
3. **`doubao_api_error` 是新的错误码字符串**：它只进日志与气泡文案，仓库内无第二处消费者
   （`grep -rn "doubao_key_missing" pet tests tools` 仅剩 `doubao.py:47` 的定义与一份历史报告）。
   若仓库外有人按字符串解析日志，会看到新值。
4. **行为面**：只影响「`speaker` 以 `S_`/`ICL_` 开头」的请求（原来必然失败，现在应该成功）。
   公开音色路径 header/body/缓存键逐字未变。

**回滚**：`git checkout -- pet/tts/doubao.py tests/test_tts_doubao.py`（本工作树未提交）。
无配置迁移、无新增落盘键、无缓存格式变化（`flavor()` 未动），回滚后既有缓存照旧命中；
唯一残留是错误码字符串在日志里的历史记录，无状态影响。

**未验证清单（明确没做过）**

1. 真实服务端：`S_` / `ICL_` 音色配合 `seed-icl-2.0` 是否真的返回 mp3（本机无 API Key、不许联网）。
2. 真实 UI：设置页填复刻音色 → 报时/朗读出声的端到端观感（同上，且需要真机音频）。
3. 服务端对音色大小写的敏感性（见风险 2）。
4. 全量 `pytest`（按指令未跑）；Windows 便携包/onedir 构建未跑。
5. `docs/INDEX.md` 登记尚未完成（指令要求由主线做），因此交付纪律测试有一条保持红。
