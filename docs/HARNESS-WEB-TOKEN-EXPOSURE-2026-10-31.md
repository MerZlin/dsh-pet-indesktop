# dsh web 认证链接（token）的最小暴露口径（2026-10-31，4.5.0 收口）

基线：工作树 `D:/dsh-pet-wt-main`，HEAD `f999d77a` + 本版未提交改动；实现只动
`pet/harness_launcher.py` 与其测试 `tests/test_harness_launcher.py`。本机环境：Windows 11
中文版 / Python 3.13 / node v22.23.2 / `which dsh` = `%APPDATA%\npm\dsh.CMD`
（`dsh --version` → `0.1.5-rc.2`），另有用户自己起的 dsh web 常驻 38080。本文是
issue #381 / PR #351 收口时的**凭据口径**记录，取代此前只写在 PR 描述里的「分享日志前
先脱敏」这句口头约定。

相关：[`PR-REPORT-HARNESS-SERVICE-TARGET-2026-10-06.md`](PR-REPORT-HARNESS-SERVICE-TARGET-2026-10-06.md)
（`launch_harness` 的目标分支与 headless 语义）、
[`PR-REPORT-HARNESS-ALREADY-WINDOW-2026-10-24.md`](PR-REPORT-HARNESS-ALREADY-WINDOW-2026-10-24.md)
（同一入口的「已在运行」三态）。实现与先红后绿的完整证据在
`.scratch/45-release/fragments/inv-381.md`（401 根因）与
`.scratch/45-release/fragments/pr-351-token.md`（本文所述口径）。

## 1. 口径（五条，唯一的规则来源）

1. **唯一合法去向**：token 只用于拼出交给系统浏览器的认证 URL。除此之外不读、不写、
   不转述、不缓存到磁盘。
2. **诊断面零出现**：日志、异常文本、回报给 UI 的 `info`、提示文案里都不得出现 token
   原文。需要定位问题时用 `_redact()` 保留 `host:port` 与参数名、把值换成 `***`。
3. **落盘只有一处，抓完即擦**：子进程 stdout 落 `harness-web-stdout.log`（见 §2）是
   唯一有 token 字节的文件；扫到那一拍整行等长擦成 `x`（文件长度不变，不动子进程写偏移），
   收尾再擦一遍（`final_scrub`，含没有换行的半行）。
4. **暴露窗口可量化并压到 50 ms**：等 token 的轮询档位就是暴露窗口（抓到才擦），
   确认要等 token 后从 500 ms 切到 50 ms（`_POLL_TOKEN_SECONDS`）。
5. **权限收紧**：POSIX 显式 0600；Windows 落在用户配置目录内，ACL 实测只有本用户 /
   SYSTEM / Administrators（见 §2 的 `icacls` 输出），不放宽。
6. **擦除跟随子进程寿命，不跟随页面决策**（2026-11-01 追加，Astra 终审反例）：
   等待线程的三条退出路径（首条 token 到达即开页 return、401 宽限期满 return、裸页
   宽限期满 return）都只代表「页面决策做完了」，而 dsh 之后仍会往同一份 stdout 继续
   公告认证链接。擦除因此由一条独立的后台线程承担：**子进程活着就一直扫，子进程退出
   即收手并补擦半行；不设时间上限**（见 §3.1）。这条线程只擦、只记内存，
   **绝不开页面**（开页与「404 只补开一次」的唯一闸门仍留在等待线程）。

## 2. 事实表：token 今天到底落在哪里

| # | 位置 | 谁写 / 谁读 | 何时产生 | 生命周期与权限 | 今天（2026-10-31 本机）的实测 |
|---|---|---|---|---|---|
| 1 | `%APPDATA%\dsh-pet-standalone\harness-web-stdout.log` | **dsh 子进程**自己写（桌宠把它的 stdout 重定向到该文件，父侧句柄 Popen 后即关）；只有 `_StdoutCapture` 读 | 仅当 `launch_harness(open_browser=True, target="web")` 且命令带 `--no-open`；每次 spawn 截断重建、无轮转 | 抓到即等长擦除；等待收尾再擦一遍（含半行）；POSIX 0600 | 路径实测 `C:\Users\me\AppData\Roaming\dsh-pet-standalone\harness-web-stdout.log`，ACL：`DESKTOP-M9KFL8H\me:(F)` + `SYSTEM:(F)` + `Administrators:(F)`，**无 `BUILTIN\Users`** |
| 2 | `_StdoutCapture._token_url`（内存） | 本进程 | 扫到完整行后 | 进程内对象，等待线程退出即释放 | 有 |
| 3 | `_RECENT_TOKEN_URLS[netloc]`（内存） | 本进程 | 抓到链接时 | 进程寿命，按 authority 一条，退出即消失；复用前必须 `_first_status` 复核 | 有 |
| 4 | 系统浏览器（地址栏 / 历史） | `webbrowser.open` → ShellExecute → 默认浏览器 | 打开认证页时 | **进程外，我们控制不到**（dsh 的设计就是用 URL 传 token；浏览器此后拿它换 30 天 cookie） | 打开的是裸地址（见 §4 的 e2e），本轮未产生认证页，故未落浏览器历史 |
| 5 | 日志 / 异常 / UI 文本 | 本模块 `logging`、`str(exc)` 回报 | 任何失败路径 | 已收成单点 `_open_url()` + `_redact()` | 旧代码**会泄漏**：`webbrowser.open` 抛的 OSError 把 URL 当 filename（`os.startfile` 的形态），GUI 又把 `str(exc)` 塞进「操作失败」，实测红见 §5 |
| 6 | dsh 自己的状态文件 | dsh | — | — | 子串扫描 `~/.dsh` + `%APPDATA%\dsh-pet-standalone` 的 1046 个文本文件（跳过凭据文件）：命中项全部是 `max_tokens` / `TrustToken` / 用量计数；**未发现 web launch token 落盘**（子串级证据，不能排除以别的键名存储） |

补充事实（决定 §1 第 3、4 条为何这样写）：**dsh 打印认证链接的时刻晚于端口就绪**。
三个样本里端口就绪在 7.77 / 7.79 / 9.37 s，`?token=` 出现在文件里在 14.50 / 14.98 /
16.71 s，即**滞后 6.73 / 7.19 / 7.34 s**。同期裸地址 `/` 回的不是 401 而是 **404**
（新起实例，三批探针一致；用户既有实例 38080 才是 401）。也就是说「页面已开、线程已退、
链接随后才落盘」是常态，因此等待线程在开过页面之后仍要盯一个宽限期；抓到迟到链接时按
**已开那张页面的状态码**分档：2xx 只擦不开，404 这类死页就把这条能进的链接补开一次
（只补一次——见 §3 最后一条）。

## 3. 实现（`pet/harness_launcher.py`）

- `_TOKEN_VALUE_RE` / `_redact(text)`：把 `token=<值>` 换成 `token=***`，保留地址与参数名。
- `_open_url(url)`：**唯一**的「交给浏览器」出口。`webbrowser.open` 的异常在这里收口，
  只记 `type(exc).__name__` + `errno` + 脱敏地址；返回值只表达「有没有抛」。
  四个调用点（复用分支的认证链接 / 复用分支的裸地址 / 等待线程的认证链接 / 等待线程的裸地址）
  全部改走它。
- `_StdoutCapture._scrub_lines(..., include_partial=)` + `final_scrub()`：半行 token
  也能擦（进程恰在两次扫描之间退出时，那半行是磁盘上唯一的凭据残片）；`_wait_and_open`
  的 `finally` 保证任何退出路径都补一遍。
- `_POLL_PORT_SECONDS = 0.5` / `_POLL_TOKEN_SECONDS = 0.05`：两档轮询，后者即暴露窗口。
- `_restrict_log_permissions(path)`：POSIX 0600（Windows 走父目录继承的 ACL，见 §2）。
- `_wait_and_open` 的「只擦不开」宽限期：开过页面后继续扫 `_TOKEN_GRACE_SECONDS`，
  抓到只记内存并擦掉；是否再开一次页只看已开那张裸地址的状态码——明确 >= 400（实测
  就绪时 `/` 回 404，死页）才把迟到的认证链接补开一次，且只补这一次；2xx 与状态未知
  维持只擦不开。
- 四处 `str(exc)` 回传改为 `_redact(str(exc))`；`_spawn` 打开日志后收紧权限。
- 常量取舍：`_READY_TIMEOUT_SECONDS` 保持 **90**、`_TOKEN_GRACE_SECONDS` 保持 **60**（依据见 §4）。

### 3.1 后台擦除线程（2026-11-01 追加）

旧实现的擦除寿命 = 等待线程的寿命，而等待线程的三条退出路径都在「页面决策完成」处
收工。dsh 会在同一份 stdout 里重复公告认证链接（§4.2 实测 3/10 次运行有公告），
后到的那些行落盘之后没有人扫——数据目录里永久留着与第一份同等信息量的凭据。这是
Astra 终审提出的四条边界反例：

| # | 边界 | 旧行为 |
|---|---|---|
| 1 | 首条 token 到达 → 开页 → `return` | 之后的公告无人扫 |
| 2 | 401 宽限期满 → `return` | 之后的公告无人扫 |
| 3 | 裸页已开、只擦不开的宽限期满（线上 60 s）→ `return` | 之后的公告无人扫 |
| 4 | 子进程退出（含半行） | 等待线程早已不在，最后一段字节留下 |

修法（`pet/harness_launcher.py`）：

- `_TokenScrubber`：`daemon` 线程，`_SCRUB_INTERVAL_SECONDS = 0.5` 一拍，循环条件 =
  `capture.log_path()` 仍绑定 **且** 子进程句柄仍活着（`proc.poll() is None`）；每拍
  `capture.scan()`，同 authority 的链接 `_remember_token_url()`（复用桥在 `return`
  之后也能拿到最新一条）；退出前（`finally`）先补扫一拍，再跑一遍 `final_scrub()`
  擦半行。
- **不设时间上限**：`_SCRUB_MAX_SECONDS` 已删除。dsh 按设计活过桌宠、可能连续跑几天，
  到点收工等于把之后每次重新认证的凭据都留在数据目录里。线程寿命由「子进程退出」或
  「日志换代/绑定解除」收手；`daemon=True`，桌宠退出不等它。「有界」落在资源上：一条
  线程、每拍只读增量、半行缓冲 64 KiB。
- `_spawn` 每次截断重建日志就 `_bump_stdout_log_generation()`（`_STDOUT_LOG_GENERATION`
  +1）。擦除线程记住自己那一代，发现换代立刻交还这份文件、并且**跳过** `final_scrub`
  ——否则连续两次点「启动」（第一次的 dsh 还没 bind）时，旧线程会把新实例写下的认证
  链接抢先擦掉，等待线程读不到链接、页面开不出来（没漏凭据，但入口没了）。
- 日志被**外部截断/轮转**（读位置越过新文件尾）时，`_StdoutCapture.scan` 从 0 重扫并
  丢弃半行缓冲，避免之后写进去的凭据永远读不到、擦不掉。
- `final_scrub` 的消费口径改为「只消费到最后一个换行」：收尾那一遍仍把没有换行的尾巴
  擦成 `x`，但不再把读位置推到 EOF。否则子进程随后把这一行补完时，后半截 URL 丢了
  `token=` 前缀——扫描器永远认不出来，token 值永久留在磁盘上（`?to` + `ken=abc`）。
- 兼容既有行为：`_RECENT_TOKEN_URLS` 复用桥、裸地址 2xx 只擦不开、>= 400 只补开一次、
  401 放弃后不开死页、两档轮询（0.5 s / 50 ms）全部不动。


## 4. 实测数字

环境同上；命令与样本量逐条给出。探针脚本全程 **stdout 落文件/DEVNULL、只取布尔值或脱敏文本**，
从不打印 token 原文；每个探针结束时把文件擦成 `x` 再删掉。探针脚本是本地临时脚本
（`/tmp/*.py`，不入库）：关键参数、轮询间隔与样本量都写在下表里，按同样口径可复跑。

### 4.1 冷启动 → 端口就绪（决定 `_READY_TIMEOUT_SECONDS`）

`python /tmp/dsh_cold_start.py N`（用产品自己的 `_find_launch_command()` 生成命令，
25 ms 轮询 `is_running(port)`，然后 `taskkill /F /T`）：

| 路径 | 样本量 | 全部样本（秒） | min / 中位 / max |
|---|---:|---|---|
| `which dsh`（全局安装，`cmd.exe /c dsh.CMD web …`） | 11 | 6.91, 6.91, 6.94, 7.42, 7.46, 7.46, 7.50, 7.99, 8.00, 8.04, **25.48** | 6.91 / 7.46 / 25.48 |
| `npx --yes @deepseek-ai/dsh`（`node_modules` 已缓存） | 2 | 13.82, 19.70 | 13.82 / 16.76 / 19.70 |

25.48 s 是当日第一次（Defender 对新装模块的首次扫描嫌疑，未证实）。
**结论：不把 90 s 改成 240 s**——最大观测值只占 90 s 的 28%，没有样本逼近它；唯一可能
超过 90 s 的场景是 npx **首次**下载（本地未测：会消耗带宽并改动用户 npm 缓存），而它超时的
代价只是「这次不自动开页面」（再点一次菜单走复用分支），不是错误。PR #351 的 240 s 因此不采纳。

### 4.2 认证链接的时机与出现率（决定 `_TOKEN_GRACE_SECONDS` 与两档轮询）

`python /tmp/dsh_token_timing.py` / `/tmp/probe_announce_rate.py`（10 ms ~ 50 ms 轮询文件，
只判断 `?token=` 是否出现）：

- 滞后：3 个样本的就绪 → 链接落盘 = **6.73 / 7.19 / 7.34 s** ⇒ 60 s 宽限有 ~8 倍余量，**保持 60**。
- 出现率：**3/10**。首批 3/3（日志 375–377 字节，含 `token=`），其后连续 7 次全部
  293 字节**不含**任何 token 行（内容是该 dsh 的插件三行 `[dsh-expression] … / [auto-continue] …`）。
  dsh 侧的行为不稳定，产品侧只能做到「有就抓、抓到就擦」。

### 4.3 产品代码 + 真实 dsh 的端到端（改后）

`python /tmp/probe_e2e_after.py`（`webbrowser.open` 被替换成记录，不真开浏览器）：

```
port 1747
status,url: ('started', 'http://127.0.0.1:1747')
browser opened          : ['http://127.0.0.1:1747']
token bytes ever on disk: False
token bytes now         : 0
log size                : 325
threads alive           : ['MainThread', 'Thread-3 (_wait_and_open)']
stop                    : []
log removed             : True
```

读法：裸地址 `/` 回 404（不是 401）⇒ 立刻打开裸地址（旧行为），随后线程按新逻辑继续盯
60 s（`Thread-3` 仍在），这一轮 dsh 没打印 token，磁盘上 0 次 `token=`。
对照改前的同一条探针：`browser received: ['http://127.0.0.1:11369']`、`log size: 184`、
`token still on disk: False`（那一轮链路里也没有 token 行）。

### 4.4 开销

- 新增线程：**1 条**（`_TokenScrubber`，daemon；`_wait_and_open` 仍是原有那条）。
  等待线程开过页面后在场时间从「立刻退出」变成 ≤60 s 的只擦不开；擦除线程跟着
  子进程走，子进程活着就在场。
- 轮询成本：一次 `scan()` 常态约 0.1 ms（`inv-381` 实测 98–110 µs / 1000 次），
  50 ms 档 = 2 ms/s ≈ 一条后台线程的 0.2%；60 s 宽限期最坏 ~1200 次扫描 ≈ 0.12 s CPU。
- 磁盘：日志无轮转，下次 spawn 截断；本轮实测 325 / 293 / 184 字节三种样例。
- 内存：`_RECENT_TOKEN_URLS` 按 authority 一条；无新增缓存。

### 4.5 后台擦除线程的实测开销（2026-11-01）

探针：`.scratch/probe-scrubber-cost.py`（本地临时脚本，不入库）。环境同上；样本 =
真实子进程（`python -c "time.sleep(25)"`）+ 真实日志文件，预热 1 s 后量 10 s。

```
scan() at EOF           : 107.4 µs/call  (3000 calls, 主线程)
ticks in 10 s           : 20            (期望 ~20：0.5 s 档真的生效)
CPU per tick（线程内实测）: 233.6 µs wall / 拍（含计数包装与 perf_counter 开销）
CPU share（只算 scan）   : 0.047% of one core
子进程退出后仍存活的擦除线程: 0
```

读法：稳态新增成本 = 每 0.5 s 一次 `open/seek/read/close` + 一次 `poll()`，
0.047% 单核 ≈ 一条后台线程的零头。擦除线程没有时间上限，但**每秒成本是常数**：
按上表 2 拍/秒、233.6 µs/拍外推，连续 24 h ≈ 40 s CPU（≈0.047% 单核），
内存不随运行时长增长（只保留 64 KiB 半行缓冲与按 authority 一条的内存链接）。
新增系统调用 2 次/秒、新增网络 0、新增磁盘写入仅在命中 `token=` 时一次等长写。
子进程退出后线程收手这一条有真子进程用例（§5.1）。


## 5. 先红后绿（摘录；完整输出见 `.scratch/45-release/fragments/pr-351-token.md`
与 `.scratch/45-release/fragments/dsh-token-lifecycle.md`）
红（改产品代码之前）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -rs -p no:cacheprovider \
    tests/test_harness_launcher.py -k "token or redaction or browser_open_failure or wait_thread"
E       FileNotFoundError: [Errno 2] 系统找不到指定的文件。: 'http://127.0.0.1:38999/?token=abc-DEF_123.secret'
tests\test_harness_launcher.py:1479: FileNotFoundError
（同一条异常也从 _wait_and_open 线程里原样抛出）
E       AssertionError: 开过页面之后仍要盯一段时间，否则迟到的 token 没人擦
E       assert 1.0 >= 8.0
4 passed, 5 failed
```

绿：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -rs -p no:cacheprovider tests/test_harness_launcher.py
59 passed in 9.81s
```

### 5.1 全生命周期擦除：红 → 绿（2026-11-01，真实合成子进程）

红（先把产品改动整段摘掉，`git diff --numstat` 复核回到 683/22 基线再跑）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -rs -p no:cacheprovider \
    tests/test_harness_launcher.py -k "second_token_after_the_first_page or \
    after_the_401_give_up or after_the_page_scrub_window or \
    written_as_the_child_exits or half_written_token_completed"
FFFFF
E  AssertionError: 等待线程已收工：此刻必须有后台擦除在场，否则后到的 token 无人擦
E  AssertionError: 401 放弃之后落盘的凭据没有被擦掉：20 秒内没有发生
E  AssertionError: 宽限期满后落盘的凭据没有被擦掉：20 秒内没有发生
E  AssertionError: assert b'token=' not in b'dsh web: http://127.0.0.1:38999/?token=late-SECOND_456.secret'
E  AssertionError: 补完的整行必须被认成一条链接（assert None == '…?token=abc-DEF_123.secret'）
5 failed in 51.27s
```

（护栏用例 `hands_the_log_back` 的红证据另取一次：只摘掉换代判断那三行，
`E AssertionError: 日志换了一代，旧擦除线程却还在跑：20 秒内没有发生`。）

2026-11-01 第二轮（去掉时间上限 + 截断重扫）的红证据，先于产品改动：

```
$ ... tests/test_harness_launcher.py -k "rescans_when_the_log_is_truncated or past_the_old_fallback_horizon"
FF
E  AssertionError: 截断后的新文件必须从头扫（否则新凭据永远读不到）
E    assert 'http://127.0.../?token=first' == 'http://127.0...ND_456.secret'
E  AssertionError: 子进程还活着，擦除线程不许因旧兜底上限提前退出
E    assert False
2 failed in 3.79s
```

绿：

```
$ ... tests/test_harness_launcher.py
85 passed in 31.44s
$ ... tests/test_harness_lifecycle.py tests/test_harness_ownership.py \
    tests/test_harness_autostart_target.py tests/test_bridge_offline_install.py \
    tests/test_windows_node_env.py
（见 §5.2 本轮实跑）
$ python -m ruff check pet/harness_launcher.py tests/test_harness_launcher.py
All checks passed!
```

稳定性复核（本轮）：新增的截断重扫/旧上限两条各连跑 3 遍，均
`2 passed in 3.5~3.7s`；整批公告用例单独跑过一次。同步全部走文件标记 + 有界等待；
旧上限用例里的 1.5 s 是**故意越过被模拟的 0.2 s 上限**，不是猜调度时序。

用例与边界的对应：

| 用例 | 边界 | 判定 |
|---|---|---|
| `second_token_after_the_first_page_is_still_scrubbed` | 首条 token 后 return | 等待线程 join 完才放行第二条；磁盘不许再有 `token=`，且不许开第二张页 |
| `token_after_the_401_give_up_is_still_scrubbed` | 401 宽限期满 return | 同样 join 后放行；另钉复用桥 `_RECENT_TOKEN_URLS` 拿到最新一条 |
| `token_after_the_page_scrub_window_is_still_scrubbed` | 裸页 60 s 只擦不开期满 return | 同上，`_TOKEN_GRACE_SECONDS` 缩到 0.6 s 走同一条分支 |
| `token_written_as_the_child_exits_is_scrubbed_and_the_scrubber_stops` | 子进程退出（半行） | 真等子进程 `wait()`；擦除线程必须随之消失，磁盘无 `token=` |
| `half_written_token_completed_after_the_final_scrub_is_still_scrubbed` | 收尾后补完整行 | `final_scrub` 不再消费到 EOF，补完的行仍被认出并擦掉 |
| `scrubber_hands_the_log_back_when_a_new_spawn_truncates_it` | 第二次 spawn 截断日志 | 旧线程必须交还文件、不许抢先擦掉新实例的链接 |
| `scrubber_keeps_scrubbing_past_the_old_fallback_horizon` | 子进程活了很久，旧 1800 s 上限已过 | 把旧上限缩成 0.2 s 后仍必须擦掉之后写入的 token；子进程退出后线程收手 |
| `stdout_capture_rescans_when_the_log_is_truncated` | 日志被外部截断/轮转 | 读位置越过新文件尾时从 0 重扫，新 token 仍被认出并等长擦除 |
| `late_batch_of_tokens_after_the_wait_thread_returns_is_fully_scrubbed` | 等待线程 return 后一次落盘三条公告 | 整批按行擦净（不只最后一条），且只开首条 token 那一张页 |

### 5.2 本轮 harness 全族与 ruff（2026-11-01 第二轮）

```
$ ... tests/test_harness_launcher.py
85 passed in 31.44s
$ ... tests/test_harness_lifecycle.py tests/test_harness_ownership.py \
    tests/test_harness_autostart_target.py tests/test_bridge_offline_install.py \
    tests/test_windows_node_env.py
138 passed in 19.87s
$ python -m ruff check pet/harness_launcher.py tests/test_harness_launcher.py
All checks passed!
```


## 6. 未覆盖 / 只能真机

- **401 → 303（30 天 cookie）→ 200 这条链在本机没有复现**：本机 `dsh 0.1.5-rc.2` 的
  `/` 回 404、且 7/10 次运行根本不打印 token。该链路语义目前只有「假服务」上的证据
  （`tests/test_harness_launcher.py::_FakeDshWeb`）与 PR 作者在 `0.2.1-rc.2` 上的实测。
  这条审计口径要等装了带 web 界面的 dsh 版本才能钉死。
- 真浏览器是否真的吃到 303 的 `Set-Cookie` 并进入界面：需要真实浏览器 + 人工目视。
- 打包产物（PyInstaller onedir）里的数据目录落点：理论一致（都走 `APPDATA`），未在产物上验。
- macOS / Linux：POSIX 0600 分支未实跑。
- 浏览器历史里那条认证 URL 无法消除（dsh 的设计），本口径只保证**我们这侧**不扩散。
- **桌宠进程退出后擦除线程随之消失**（daemon，不阻碍退出）：如果 dsh 按设计活过桌宠
  并继续打印认证链接，这一段会留到下一次 spawn 截断。要同时满足「不阻碍退出」和
  「桌宠退出后仍持续擦除」需要一个外部守护进程，本模块不做。桌宠在世期间没有时间上限。
- **外部截断/轮转后的旧文件句柄**：子进程如果还握着被替换掉的旧文件句柄，旧 inode
  上的新字节不在可枚举的路径上，本模块无法擦；能枚举到的新文件会从 0 重扫。Windows
  上 `_spawn` 的截断重建走换代闸，不受这条影响。
- **没有真跑 `dsh web` 复验多公告**：本轮的反例全部用真实**合成**子进程验证（真文件、
  真线程、真 Popen 句柄），启动真 dsh 会占用真实端口、写入真实用户数据目录，按交付
  约束不做。dsh 侧「同一份 stdout 会重复公告」依据的是 §4.2 的既有实测（3/10 次有
  公告）与本次反例的合成复现，不是新测的真机样本。
- 同一进程里连续两次 spawn 的「日志换代」只有一个用例覆盖（用第二代的等价构造，
  没有真起两台 dsh）；两次 spawn 之间 <0.5 s 的竞态窗口仍存在，只是被换代判断关掉。


## 7. 何时必读

改 `pet/harness_launcher.py` 的 `_spawn` / `_StdoutCapture.scan` / `_open_url` /
`_TokenScrubber` / `_wait_and_open`、调整 `_READY_TIMEOUT_SECONDS` /
`_TOKEN_GRACE_SECONDS` / 两个轮询常量 / `_SCRUB_INTERVAL_SECONDS`、或要回答
「桌宠会不会把 dsh 的 token 写进日志/发到别处」时必读。**不要再给擦除线程加时间
上限**：寿命只能由子进程退出或日志换代结束。

