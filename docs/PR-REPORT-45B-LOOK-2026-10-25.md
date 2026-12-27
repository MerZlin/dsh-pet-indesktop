# PR 报告：识屏问答「无聊天窗」兜底写盘下沉服务层 + 失败日志可定位（issues #379 / #366 / #356）

> **工作树**：`D:/dsh-pet-wt-45b-look`（基线 HEAD `f999d77a`，未提交改动）
> **SLUG**：`45B-LOOK`　**日期**：2026-10-25
> **范围**：3 个文件（1 改 / 2 新增），无配置键、无迁移、无落盘格式变化
> **关联**：issue [#379](https://github.com/MerZlin/dsh-pet-indesktop/issues/379)
> （最详细的一份）/ [#366](https://github.com/MerZlin/dsh-pet-indesktop/issues/366) /
> [#356](https://github.com/MerZlin/dsh-pet-indesktop/issues/356)；
> 对照 PR [#369](https://github.com/MerZlin/dsh-pet-indesktop/pull/369)（未采用，理由见 §五）

## 〇、先说结论（与任务前提不一致的一处）

**任务假设的崩溃点在 HEAD `f999d77a` 上已经不存在了。** `sync_look_to_chat` 里那句
`self._identity_config()` 在本工作树**不是**现状：

```
$ git log --oneline -8 -L 1225,1250:pet/app.py
1e921b3b merge: main 4.5.0 总装进 feat/agent-v1-screen

53f9b5fc fix(chat): 会话列表改轻量元信息索引，首开对话窗不再全量反序列化两遍
...
21151a31 fix(agent): v1-beta 三路盲审缺陷修复（审计泄露/信任升级/静默丢失/预算饥饿）
...
-            character_id = str(self._identity_config().get(
-                "character", catalog.DEFAULT_CHARACTER))
+            character_id = str(self.config.get("character", catalog.DEFAULT_CHARACTER))
```

`21151a31`（v1-beta 三路盲审缺陷修复）**是 HEAD 的祖先**，但**不在 `origin/main` 上**
（本地 main 领先 296 个提交）：

```
$ git merge-base --is-ancestor 21151a31 HEAD && echo "21151a31 IS ancestor of HEAD"
21151a31 IS ancestor of HEAD
$ git merge-base --is-ancestor 21151a31 origin/main && echo "yes on origin/main" || echo "NOT on origin/main"
NOT on origin/main
$ git log --oneline -1 34d810b1
34d810b1 chore(update): update.json 指向 v4.4.0     # PR #369 报告里的基线
```

实测（改动前的 HEAD 代码，真 `PetInstance` + slot0 路由视图 + 真 `SessionStore`）：
兜底写盘**正常落盘**，无 `AttributeError`：

```
view type: SlotRoutedConfig dir: ...\probe-379b-...\dsh-pet-standalone iid: slot-0
write: ok
character: look-cat
chat_window: None
look-cat -> [ChatSession(..., messages=[ChatMessage(role='user', content='[看看屏幕]'),
                                        ChatMessage(role='assistant', content='猫')])]
shenshen -> []
```

所以本 PR 的定位是：**不再重做一遍已完成的 P0**，只做三件仍然缺失的事：
① 那处 `except` 的日志补可定位字段（任务明确要求，且确实缺失）；
② 把兜底写盘职责从 4987 行的 `pet/app.py` 下沉到 `pet/services/`（`app.py` 只剩 1 行预算余量，
   任何净增都会撞绊线）；
③ 用**更严格的场景**（每宠路由视图 + 非默认角色 + 子宠会话目录）把这条路径钉住——
   既有守卫 `tests/test_agent_context_bridge.py::test_screen_look_sync_persists_when_chat_window_never_opened`
   用的是**裸全局 `Config`**，测不出「角色与会话目录读错视图」这一族。

## 一、修改文件说明（逐文件：改了什么 + 为什么）

`git diff --numstat`（已跟踪文件）：

```
6	29	pet/app.py
```

新增文件（未跟踪，故不在 `--numstat` 里，按 `wc -l` 计）：

```
67   pet/services/look_session_sync.py
143  tests/test_look_session_sync_service.py
```

净变化：`pet/app.py` 4987 → **4964** 行（−23），预算 4988 保持不变（`APP_PY_LINE_BUDGET`，
`tests/test_architecture.py:329`），改完余量 24 行。

### 1) `pet/app.py`：+6 / −29（`PetInstance.sync_look_to_chat`，1213-1229）

**改了什么**：方法体里「无聊天窗 → 写会话存储」这 29 行（含 `from .chat.models` /
`SessionStore` 的延迟 import、`store.latest` / `create` / `append_messages` 与那句
`except Exception: logging.exception(...)`）整体搬到 `pet/services/look_session_sync.py`，
本方法只留三件事：`enable_chat` / 空答复早退、`chat_window` 分支（窗口级判断）、
一行委托。docstring 补一句「兜底写盘是服务层职责」。

**为什么**：
- `pet/app.py` 是 4.5.0 C 线结构行预算骨架，改动前实测 **4987 / 预算 4988**——只剩 1 行。
  给日志加定位字段必然净增，按 `AGENTS.md`「新职责先拆进对应职责模块」必须先拆。
- 这段职责的实质是「会话存储怎么写」，不是「窗口怎么开」；它已经与窗口对象解耦
  （分支已提前 return），搬迁是纯职责归位。`services/window_wiring.py`（S5 从
  `app.py` 拆出）是同一条先例。
- 窗口级语义零变化：`chat_window is not None and hasattr(..., "append_look_sync")`
  这条既有分支**一行未动**。

### 2) `pet/services/look_session_sync.py`：新增 67 行

`append_look_turn(config, user_text, reply)`：会话存储写入 + 可定位的失败日志。

搬过来的行为**逐位保持**：同样的延迟 import（`..chat.models` / `..chat.session_store`，
不新增模块级依赖、不制造 `services → chat` 的反向 import）、同样的
`store.latest(character)` → `store.create(...)` → `store.append_messages(...)` →
`synced is None` 时本地兜底 `session.save(...)`。

**唯一的行为变化是那句日志**：

```python
# 改前（app.py）
except Exception:
    logging.exception("同步识屏问答到会话记录失败")

# 改后（services/look_session_sync.py）
except Exception:
    log.exception(
        "同步识屏问答到会话记录失败（instance=%r character=%r dir=%r）",
        instance_id, character_id, getattr(config, "dir", None),
    )
```

为什么三个字段是这三个：`instance_id` 就是**槽位身份**（`slot-0` / `slot-N`，也正是
会话目录名 `sessions` / `sessions-slot-N` 的来由），`character` 是**角色**（会话归属），
`dir` 是**配置根**（排查「写到别的目录」）。`instance_id` / `character` 都在
`try` 外先初始化成 `"<未取到>"` 之类的兜底值——异常发生在**取角色那一步本身**时，
日志仍要能指出是哪只宠、哪个目录。

`logging.exception` 保留（traceback 是这条 issue 唯一能定位到 `_identity_config`
的东西，不能降级成 `logging.error`）。`_SlotLogFilter` 的 `[slot-N]` 前缀照旧生效
（它读线程本地，与本模块无关）。

### 3) `tests/test_look_session_sync_service.py`：新增 143 行 / 5 条用例

| 用例 | 钉住什么 |
|---|---|
| `test_fallback_writes_session_when_chat_window_never_opened` | issue #379 的验收面：`chat_window is None` 时 `[看看屏幕]` + 答复**真的**进 `SessionStore`（`flush` 后从盘上读回，断言 user/assistant 两条内容逐字相等） |
| `test_fallback_character_is_never_the_global_default` | 角色取每宠视图而非全局面残留（档案选 `look-cat` ≠ 出厂默认；断言 `store.list(DEFAULT_CHARACTER)` 为空） |
| `test_fallback_keeps_the_per_pet_session_directory` | 子宠（slot-1）落 `sessions-slot-1`，主宠的 `sessions` 目录里不许出现它的问答 |
| `test_open_chat_window_branch_still_routes_to_append_look_sync` | **既有分支不回归**：窗口存在时只调 `append_look_sync`，不再落第二份会话文件 |
| `test_failure_log_names_slot_character_and_directory` | 失败日志可定位：一条 ERROR、`exc_info` 非空（栈还在）、消息含 `instance='slot-2'` / `character='look-owl'` / `dir=<临时目录>` |

全部用真组件：真 `PetInstance`、真 `pet_profiles.write_profile_settings`、
真 `route_settings_config`（slot0=`SlotRoutedConfig(..., 0)`，与 `app.py:1454` 生产构造点同构）、
真 `SessionStore`（异步写盘 + `flush` 后从盘读回）。只有第 5 条把 `SessionStore.latest`
替换成抛异常的桩——那是**故意制造失败路径**，不是替身化被测对象。

## 二、性能分析

**环境**：Windows 10.0.19045 x64 / Python 3.13.7 / PySide6 6.11.2 /
`QT_QPA_PLATFORM=offscreen`，本机真实进程 + 真磁盘（临时目录隔离，不碰真实配置）。

### 实测数字

| # | 指标 | 实测 | 归属 |
|---|---|---|---|
| P1 | 兜底写盘**端到端**（`sync_look_to_chat` → 会话落盘提交），n=20 | min 0.623 / **median 1.193** / max 12.369 ms | 既有（本次把「必崩」变成正常路径的那段，成本主体是会话 JSON 序列化 + 异步写盘） |
| P2 | 委托 vs 原来内联，**store 打桩排除磁盘**，5 轮 × 30000 次 | 基线 median **15.318 µs** → 现 median **16.146 µs**，**+0.828 µs/次（+5.41%）**；同批基线自身跑间噪声带 **1.222 µs** | 新增（多一层 Python 帧 + 一次模块属性查找） |
| P3 | 失败路径单次（含 `format(record)` 与 traceback 格式化），n=2000 | 基线裸日志 **52.2 µs** → 现带定位日志 **55.8 µs**（+3.6 µs / +6.9%） | 新增（3 个 `%r` 参数） |
| P3b | 日志行字节数 | **39 → 151 字节（+112）** | 新增（每条失败日志多写 112 字节到既有 `RotatingFileHandler`） |
| P4 | 「聊天窗已打开」分支，n=200000 | **0.350 µs/次**，与改动前逐行相同 | 既有，零新增 |

### 逐条回答

- **稳态开销**：+0.828 µs/次，占端到端 1193 µs 的 **0.07%**，且落在同批测量噪声带
  （1.222 µs）之内——按数字说：**≤ 打桩路径的 5.4%，实机不可分辨**。
- **触发频率**：一次识屏触发一次（人尺度，分钟~小时级）。按最大频率估：一天 1000 次识屏
  = 0.83 ms/天 的新增，即 **< 1 毫秒/天**。
- **有无新增系统调用 / 网络 / 线程 / 磁盘读**：**没有**。成功路径的 store 调用序列与
  改动前逐条相同（`latest` → 可能 `create` → `append_messages` → 可能 `save`），
  没有新增 `open` / `stat` / socket / `QThread`；`SessionStore` 的异步写盘线程是**既有**
  的（`_writer_for(root)` 全局注册表，改动不碰）。失败路径唯一新增的是**同一个**
  `RotatingFileHandler` 上多写 112 字节（P3b），不新增第二次 `write()`。
- **内存有无增长**：无。新增的常驻对象只有模块级 `log = logging.getLogger(__name__)`
  （进程内单例，`logging` 注册表本来就有），函数内新增的局部是 `instance_id`（一个
  `str`，本来就要传给 `SessionStore`）与一个字符串常量 `"<未取到>"`。

**探针来源**：上述数字由 `python - <<'PY'`（stdin，未落盘文件）实测，P2 的对照组是
把改动前的内联代码原样写成本地函数、两者共用同一个打桩 `SessionStore`，因此差值是
纯粹的「多一层委托」成本，不含磁盘噪声。

## 三、实机运行记录

### 3.1 基线现状核实（改动前，证明 P0 已完成）

```
$ QT_QPA_PLATFORM=offscreen python - <<'PY'   # 真 PetInstance + slot0 路由视图 + 真 SessionStore
write: ok
character: look-cat
chat_window: None
look-cat -> [ChatSession(session_id='a9e2b304...', messages=[ChatMessage(role='user', content='[看看屏幕]'),
                                        ChatMessage(role='assistant', content='猫')])]
shenshen -> []
after flush: [...\sessions\look-cat\a9e2b304....json.tmp-7012-34f4]
```

结论：聊天窗从未打开时兜底**已经**能落盘，无 `AttributeError`。

### 3.2 先红后绿（两次定向变异，同一命令同一文件）

**红 A —— 注入 issue #379 的缺陷形态**（把 `services/look_session_sync.py` 里取角色那行
临时改回 `config._identity_config().get(...)`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_look_session_sync_service.py -p no:cacheprovider -q
E       AssertionError: 会话没写进去 = 兜底分支又崩了（#379 / #366 / #356）
AttributeError: 'Config' object has no attribute '_identity_config'
AttributeError: 'Config' object has no attribute '_identity_config'
AttributeError: 'Config' object has no attribute '_identity_config'
AttributeError: 'Config' object has no attribute '_identity_config'
4 failed, 1 passed in 2.35s
```

`AttributeError` 的**形状与 issue 逐字一致**（只是承载类名从 `PetInstance` 换成测试里的
`Config` 视图）；4 条覆盖兜底路径的用例全红，第 5 条（聊天窗已打开）保持绿——说明它
钉的是兜底分支，不是别的东西。

**红 B —— 退回旧的裸日志**（`except` 里恢复成 `log.exception("同步识屏问答到会话记录失败")`）：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_look_session_sync_service.py -p no:cacheprovider -q
>       assert "instance='slot-2'" in message, message
E       assert "instance='slot-2'" in '同步识屏问答到会话记录失败'
1 failed, 4 passed in 2.39s
```

**绿 —— 两处变异均已还原**：

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_look_session_sync_service.py -p no:cacheprovider -q
.....                                                                    [100%]
5 passed in 2.06s
```

> **诚实说明**：第 1 条（兜底真的落盘）在**我的改动之前就是绿的**——因为 P0 已被
> `21151a31` 修掉（§〇）。所以它的「红」由**定向变异**给出，不是由真实基线给出；
> 我没有把「本来就绿的用例」说成「先红后绿」。真实基线为红的只有第 5 条（日志定位）。

### 3.3 聚焦 / 相关测试

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py \
    tests/test_look_session_sync_service.py tests/test_agent_context_bridge.py \
    tests/test_chat_session_list_light.py tests/test_overlay_chat_proactive.py \
    tests/test_sprite_menu_parity.py tests/test_single_process_shared.py \
    tests/test_final_interaction_regressions.py tests/test_interaction_identity_ambiguity.py \
    tests/test_chat_subsystem.py -p no:cacheprovider -q
356 passed, 1 skipped, 2591 warnings in 48.87s
```

（上述 9 个 look/sync/chat 相关文件由
`grep -rln "sync_look_to_chat\|on_look_synced\|append_look_sync" tests/` 得出，非手挑。）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_chat_window_lifecycle.py \
    tests/test_proactive.py tests/test_assistant_wiring.py tests/test_single_process_spawn.py \
    -p no:cacheprovider -q
139 passed, 3 warnings in 24.39s
```

（这批是会构造 `PetInstance` / 读 `pet.app` 模块面的文件：验证新增的模块级
`from .services import look_session_sync` 没有引入副作用或循环 import。）

`tests/test_architecture.py` 含 `test_c_line_structural_line_budgets`，
`pet/app.py` 4964 ≤ 4988 **通过**。

### 3.4 合并复跑（两批合起来，最终状态）

```
$ python -m ruff check pet tests tools
All checks passed!
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_architecture.py \
    tests/test_look_session_sync_service.py tests/test_agent_context_bridge.py \
    tests/test_chat_session_list_light.py tests/test_overlay_chat_proactive.py \
    tests/test_sprite_menu_parity.py tests/test_single_process_shared.py \
    tests/test_final_interaction_regressions.py tests/test_interaction_identity_ambiguity.py \
    tests/test_chat_subsystem.py tests/test_chat_window_lifecycle.py tests/test_proactive.py \
    tests/test_assistant_wiring.py tests/test_single_process_spawn.py \
    -p no:cacheprovider -q
495 passed, 1 skipped, 2594 warnings in 67.45s (0:01:07)
```

### 3.5 交付证据纪律自检（1 红，原因见 §六-3）

```
$ QT_QPA_PLATFORM=offscreen python -m pytest tests/test_pr_report_discipline.py -p no:cacheprovider -q
FAILED tests/test_pr_report_discipline.py::test_report_is_registered_in_index[PR-REPORT-45B-LOOK-2026-10-25.md]
1 failed, 302 passed in 4.37s
```

三个必备章节（标题级）通过；唯一的红是 `docs/INDEX.md` 未登记本报告——按任务约束
「不要改 `docs/INDEX.md`（主线统一登记）」，这一条留给主线。

### 3.6 静态检查

`python -m ruff check pet tests tools` → `All checks passed!`（改动前后各跑一次，
两次都干净；第二次已包含新增的 `pet/services/look_session_sync.py` 与测试文件）。
`git diff --check` → 无输出（无空白错误）。

### 3.7 未跑全量（并说明为什么）

按任务约束**没有**跑裸 `python -m pytest`。按 `AGENTS.md`「Change discipline」，
本改动属「局部行为」：不碰配置模型、迁移、应用生命周期、线程模型、打包依赖、
平台分支；接口只多了一个服务层函数，持久化格式与目录语义一字未动。因此
聚焦 + 相关族 + 全量 ruff 足够，全量 pytest 由主线收口。

## 四、实现要点

### 4.1 角色为什么取 `config`（而不是给 `PetInstance` 补 `_identity_config` 转发）

三个候选（issue #379 都列了）中选最小且自洽的那一个：

- **`self.config` / `config`（采用）**：`PetInstance.config` 就是「该宠此刻在用的那份每宠
  路由视图」——主宠 `SlotRoutedConfig(identity, config, 0)`（`pet/app.py:1454`）、
  子宠 `route_settings_config(Config(...))`（`pet/app.py:4039`）。`character` 是
  `PER_PET_KEYS` 里的每宠键，与 `SessionStore(dir, instance_id)` 的目录身份**同一份视图**。
- **转发到 shell 的 `_identity_config()`（不采用）**：它只存在于 `AppShell`
  （现 `pet/app.py:3321`），语义是「进程级服务的当前呈现身份」；overlay 拓扑下它取
  主 sprite 的视图，拿来给子宠写会话就会把主宠的角色写进子宠的 `sessions-slot-N`——
  身份与目录不同源。而且它正是这条 issue 的崩溃源。
- **构造时注入 `identity_provider`（不采用）**：接线面积最大，收益是「为将来共享会话
  规范留口」，而当前规范是「会话按实例/角色隔离」。不为一个没有的需求改构造函数。

### 4.2 为什么不加宽 `except`、也不降级成 `error`

`except Exception` 本身不动：识屏答复已经冒泡给用户了，写盘失败逆流回识屏链路
等于让一次磁盘故障变成一个用户可见的识屏失败——行为面不该变。改的是**日志的可定位性**
（字段 + thread-local `[slot-N]` 前缀），traceback 保留。

## 五、与 PR #369 的差异 & 为什么没用它

`gh pr diff 369` 读完，它做两件事：

| | PR #369 | 本 PR |
|---|---|---|
| **P0 崩溃** | 把兜底分支 `self._identity_config()` 改成 `self.config.get(...)`，+7/−4，**结论与我完全一致** | **已在 HEAD 存在**（`21151a31` 落地，同样取 `self.config`）。我的改动里这行**一字未改**（搬进了服务层） |
| **P1 前台元数据** | 改 `pet/vision.py::foreground_app_info()`：前台 pid == 本进程时返回空串 | **未做**（不在本任务范围；issues #379/#356 只报 P0。见 §七 跟进项） |
| **except 可定位** | **没做**——它的 `except` 与改动前完全一样，仍是裸 `logging.exception("同步识屏问答到会话记录失败")` | 做了（`instance/character/dir` 三字段） |
| **测试** | 新增 `tests/test_look_sync_session_fallback.py`（2 条，slot0 路由视图 + 每宠角色） | 新增 `tests/test_look_session_sync_service.py`（5 条：路由视图 + 每宠角色 + **子宠会话目录** + **已开窗分支不回归** + **失败日志可定位**） |
| **结构预算** | 未涉及（`app.py` 净 −? 但它落地的基线是 `origin/main`，那里的 `app.py` 行数与本工作树不同） | 明确处理：`app.py` −23 行，预算不变 |
| **落盘/配置影响** | 无 | 无 |

**为什么不用它的做法（P0 部分）**：不是「它错」，而是「在本工作树上它是空操作」——
它 diff 的 `-` 侧上下文（含 `_identity_config` 与那段旧注释）在 HEAD 已经不存在，
`git apply` 会失败；强行套用只会制造一次无意义的重新引入。它的 P0 结论我读了代码核实：
`PetInstance` 上确实没有 `_identity_config`（只有 `AppShell` 有，现 `pet/app.py:3321`），
`PetInstance.config` 确实是每宠路由视图，`SessionStore(self.config.dir, instance_id)`
的目录与角色同源——**结论正确，我采用同一取源**。

**为什么不用它的做法（P1 部分）**：`foreground_app_info()` 的自身 pid 过滤是另一件事
（元数据误导，不是「答案没进会话」），改的是 `pet/vision.py` 这一条被三个识屏调用点共用
的函数。它属于 #366 的次级问题，与本任务的验收（会话存储）无因果关系；混进来会让
「先红后绿」的证据面对不上号。建议主线单独评估（§七）。

## 六、未验证 / 已放弃的部分

1. **完整 GUI 端到端没有真机跑**：真实右键「看看屏幕」→ 视觉 Provider 真调用 → 气泡 →
   打开聊天窗在历史里回看，需要已配置的视觉 API（计费）+ 人机交互触发。
   已给的排查证据：被测的两个接缝（`PetInstance.sync_look_to_chat` 的三个分支、
   `services.look_session_sync.append_look_turn` 的成功/失败路径）都用**真组件**打过；
   「触发 → `on_look_synced` → `sync_look_to_chat`」的接线由既有用例守护
   （`tests/test_overlay_chat_proactive.py:517`、`tests/test_sprite_menu_parity.py:929`、
   `tests/test_single_process_shared.py:83`）——这批在 §3.3 里全绿。
2. **未在 overlay 拓扑的真实窗口里跑**（需要真 QApplication + 屏幕）：本改动不碰拓扑判断，
   但 overlay 侧 `on_look_synced` 走的是同一个 `_instance.sync_look_to_chat`
   （`pet/overlay_shell.py:2185`），窗口已打开分支由 §3.3 的 overlay 用例覆盖。
3. **`tests/test_pr_report_discipline.py` 会红 1 条**：本报告日期 2026-10-25 ≥ 生效日
   2026-09-22，该文件的 `test_report_is_registered_in_index` 要求报告登记在
   `docs/INDEX.md`。按任务约束我**没有**改 `docs/INDEX.md`（主线统一登记），
   所以这一条参数化用例在主线登记前是红。三个必备章节已按标题级写全
   （`## 一、修改文件说明` / `## 二、性能分析` / `## 三、实机运行记录`），
   其余三条断言不受影响。
4. **issue #379 的附带观察未处理**：`记忆提炼输出无法解析为操作（2 字符）`
   ——issue 自己也标注「不一定是 bug」，与本任务无关，未动。
5. **issue #366 的 P1（前台元数据是桌宠自己）未处理**，见 §五、§七。

## 七、风险与跟进

**风险**

1. **异常位置迁移后，按旧路径 grep 日志/代码的人会短暂落空**：`sync_look_to_chat`
   的写盘代码已不在 `pet/app.py`。缓解：日志文案前缀 `同步识屏问答到会话记录失败`
   **逐字保留**（运维 grep 照旧命中），本报告与模块 docstring 都写明了新位置。
2. **`pet/app.py` 新增一条模块级 import**（`from .services import look_session_sync`）。
   `pet.services.__init__` 本来就已被 `app.py:59` import，新模块只 import `pet.catalog`
   与延迟 import 的 chat 模块，因此不改变 import 图。已用 §3.3 第二批（构造
   `PetInstance` / 读 `pet.app` 的 139 条用例）验证无副作用。
3. **服务层现在自己 `logging.exception`**：如果将来有人在这个模块里用
   `log.error` 代替 `exception`，traceback 会丢。已由第 5 条用例的
   `record.exc_info is not None` 钉住。
4. **回滚**：`git revert` 单提交即可，无落盘格式变化、无配置键、无迁移
   （已写入的会话文件本来就是普通会话，旧版本照样能读）。

**跟进（建议主线另开）**

- PR #369 的 P1（`foreground_app_info()` 前台=桌宠自身时返回空串）在 HEAD 仍**未**存在
  （`pet/vision.py` 无 pid 判定），issue #366 的次级症状照旧。它需要单独决定
  「pid 判定够不够（桌宠全部窗口同进程）」并补 `tests/test_proactive.py` 用例。
- 既有守卫 `tests/test_agent_context_bridge.py::test_screen_look_sync_persists_when_chat_window_never_opened`
  用的是裸全局 `Config`（`instance_id=""`），测不出路由视图/子宠目录。本 PR 的新文件补上了，
  但那条旧用例仍建议在后续批次改成路由视图，避免两套口径。
