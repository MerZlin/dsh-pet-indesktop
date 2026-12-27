# CONNECTION-SETTINGS-FIX

日期：2026-12-09
范围：两个已确认的 P 侧问题（关窗保留连接的生命周期、旧温度/搜索条数被无关保存抹掉）。
未提交（工作树保持 dirty，未执行 `git add` / `git commit`）。

> **归档（2026-12-11）**：本报告由仓库根 `CONNECTION-SETTINGS-FIX.md` 移入 `docs/`；
> 索引登记见 `docs/INDEX.md`「PR 报告存档」。**缺：性能分析（无实测数字）**；
> 实机运行记录只到 offscreen + 真磁盘，缺真实 GUI 目视。

---

## 1. 修改文件说明

> 工作树在本任务开始前已有大量未提交改动，因此 `git diff --numstat` 的数字包含此前改动，
> 不能当作本任务新增行数。下表只列本任务实际改动的区域与理由。

| 文件 | 改了什么 | 为什么 |
|---|---|---|
| `pet/assistant/harness_sessions.py` | `keep()` 覆盖同 key 前捕获旧 holder，替换后在锁外 `close()` 并记日志；`take()` 在锁内先验 `index_path(config)` 归属，不匹配时摘除并 `close()` 取出连接（不探活），匹配才按原路径占住/探活 | 修前 `take()` 先 `pop` 后验，跨目录同名会话的连接被弹出后既不返回也不关闭；`keep()` 同 key 覆盖时旧 holder 失去最后一个持有者。两条都会泄漏连接及它上面在跑的一轮 |
| `pet/chat/models.py` | `ProviderConfig` / `WebSearchSettings` 增加 `legacy_temperature` / `legacy_max_results` 透传字段；`from_dict` 仍把运行时读口收口为 `CHAT_TEMPERATURE` / `WEB_SEARCH_RESULT_LIMIT`，`to_dict` 把旧盘值原样写回；新增只读诊断 `legacy_numeric_settings(raw)`；更新文件头与字段注释 | 修前 `from_dict` 不读旧值、`to_dict` 写 dataclass 默认值，任何一次整段写回都会把盘上的 1.5 / 9 静默改成 0.7 / 5。现在读侧不变、盘侧不再被抹 |
| `pet/chat/ai_settings_page.py` | 新增一次性提示：`_legacy_notice_text()` 生成人话说明，`_claim_legacy_notice()` 用配置目录内旁车文件 `.legacy-numeric-notice` 保证只显示一次（写不了时退化为进程内一次）；页面顶部 `legacy_numeric_notice` QLabel 默认隐藏，有旧值且首次才显示 | 需求要求给可见提示且不反复打扰；不新增持久配置键、不恢复任何设置行 |
| `tests/test_assistant_harness_kept_session.py` | 新增 4 条：跨目录同名会话必须关闭取出连接且不探活；同目录正控制仍接回且不关闭；同 key 替换关闭旧 holder 并留日志；同一 holder 重复登记不误关 | 把两个生命周期缺陷钉成回归 |
| `tests/test_chat_thinking_web_search.py` | 新增 1 条：盘上 1.5 / 9 → 打开设置页真实 `save()` → 盘上仍是 1.5 / 9、读侧仍是 0.7 / 5、提示首次可见且第二次打开隐藏 | 覆盖“无关保存不抹旧盘值”与“提示一次” |

---

## 2. 修法细节

### 2.1 `harness_sessions.keep()`

- 在 `_KEPT_LOCK` 内先读同 key 的旧条目；只有旧 holder **不是同一个对象**时才记为待关闭。
- 仍用一条赋值完成替换，保持“新 holder 立即可被 `take()` 看到”。
- 锁外关闭旧 holder 并 `log.info`，避免 `close()` 等线程/子进程时把其他线程的接回一起卡住。
- 同一对象重复登记是幂等，不关闭。

### 2.2 `harness_sessions.take()`

- 在 `_KEPT_LOCK` 内先取条目并验证 `entry[1] == index_path(config)`，验证后才摘除。
- 归属不匹配：摘除 + 锁外 `_close_quietly()` + `log.info`，返回空 `Kept()`（不探活、不给用户提示）。
- 归属匹配：按原逻辑摘除；若连接已 `_closed` 直接丢弃；否则做一次有界 `ping` 探活。
- 锁的粒度仍是“只保护登记表”，不把磁盘 I/O 或探活放进锁里。

### 2.3 旧数值设置

- 运行时读口没有恢复：`ProviderConfig.from_dict()` 仍给 `CHAT_TEMPERATURE=0.7`，
  `WebSearchSettings.from_dict()` 仍给 `WEB_SEARCH_RESULT_LIMIT=5`。
- 盘侧透传：旧值只进入 `legacy_*` 字段，`to_dict()` 在字段存在时覆盖写回原来的
  `temperature` / `max_results`；字段本身 `pop` 掉，不新增落盘键。
- 非法/非有限值（NaN、inf、字符串、布尔）不参与透传，仍写产品值，避免把坏值写回 JSON。
- `legacy_numeric_settings(raw)` 是纯读诊断，返回
  `(kind, label, disk_value, product_value)`，不构造运行时对象、不影响任何行为。
- 一次性提示只在 `_AiSettingsPage`：配置目录存在时用 `.legacy-numeric-notice` 旁车标记；
  目录不可写时用进程内集合兜底。没有新增配置键，也没有恢复 Temperature / 每次搜索结果数设置行。

---

## 3. 修前红 / 修后绿

### 3.1 修前（先写测试，确认能红）

命令：

```bash
QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider \
  tests/test_assistant_harness_kept_session.py::test_take_from_another_config_directory_closes_the_connection_it_claims \
  tests/test_assistant_harness_kept_session.py::test_keep_replacing_the_same_session_closes_the_previous_holder \
  tests/test_assistant_harness_kept_session.py::test_keep_with_the_same_holder_is_not_closed \
  tests/test_assistant_harness_kept_session.py::test_take_in_the_same_directory_keeps_the_connection_open \
  "tests/test_chat_thinking_web_search.py::test_legacy_numeric_values_survive_a_settings_save_and_the_notice_shows_once"
```

结果：`3 failed, 2 passed in 7.69s`

- 跨目录同名会话：旧 `take()` 把连接弹出后丢弃，`kept.closed == 0` → 断言“没有关闭”失败。
- 同 key 替换：旧 `keep()` 直接覆盖，旧 holder `closed == 0` → 断言失败。
- 旧值保存：页面没有 `legacy_numeric_notice`，`AttributeError`。
- 两条正控制（同目录接回、同一 holder 重复登记）当时即通过，证明失败不是测试环境整体坏掉。

### 3.2 修后（同五条）

结果：`5 passed in 14.32s`

### 3.3 相关套件

| 命令（均在 `D:/dsh-pet-wt-main`、`QT_QPA_PLATFORM=offscreen` 下） | 结果 |
|---|---|
| `pytest tests/test_assistant_harness_sessions.py tests/test_assistant_harness_kept_session.py` | **26 passed / 20.79s** |
| `pytest tests/test_assistant_harness_lifecycle_close.py tests/test_assistant_harness_process_ownership.py` | **4 + 2 passed**（见下方环境说明） |
| `pytest tests/test_chat_thinking_web_search.py tests/test_config_schema.py tests/test_config_instance.py tests/test_config_key_migration.py tests/test_config_reload_null.py tests/test_config_concurrent_save.py` | **166 passed / 88.87s** |
| `pytest tests/test_ai_settings_panel.py tests/test_ai_settings_client.py tests/test_ai_settings_readonly_row_layout.py tests/test_ai_settings_endpoint_autodetect.py tests/test_settings_default_marks.py tests/test_feature_config_key_liveness.py` | **132 passed / 243.74s** |
| `pytest tests/test_provider_model_capabilities.py tests/test_harness_provider_protocol.py tests/test_harness_model_limits.py tests/test_api_provider_list.py tests/test_w10_deepseek_wiring.py tests/test_assistant_search_wiring.py` | **130 passed / 66.55s** |
| `pytest tests/test_assistant_settings*.py`（9 个文件） | **186 passed / 102.10s** |
| `pytest tests/test_chat_subsystem.py -k "provider or settings or to_dict or from_dict"` | **11 passed / 7.92s** |
| `pytest tests/test_config_write_lock.py tests/test_config_sound.py tests/test_settings_domain_split.py tests/test_assistant_chat_prefs.py tests/test_modern_settings_rows_topwindow.py tests/test_assistant_settings_draft_lifecycle.py tests/test_chat_api_key_hygiene.py tests/test_assistant_first_connect.py` | **82 passed / 46.89s** |
| `ruff check` 五个改动文件 | **All checks passed!** |
| `git diff --check` 五个改动文件 | **exit 0** |

### 3.4 一次环境性失败及处理

首次跑 `test_assistant_harness_process_ownership.py` 时
`test_replacing_the_lanes_double_does_not_leave_the_panels_service_running` 失败：
它连到了一个残留的 `pet-harness.exe`（pid 38312，store 指向
`%TEMP%/tmp4jtsbodk/...`），报 `HarnessInstanceMismatch`。该进程是本机测试遗留的
孤儿服务，不是本任务的代码路径。结束该进程后重跑：

```text
2 passed in 8.26s
```

随后检查本机已无残留 `pet-harness.exe`。

---

## 4. 性能分析

**缺：本批没有性能实测数字。** 改动是连接 holder 的关闭时机与两个 legacy 数值的透传，报告只有
测试通过数（§3.3），没有单次 `keep()` / `take()` / 保存路径的 ms/µs 测量。不拿「可忽略」顶替数字。

## 5. 实机运行记录

- 本机 Windows 真磁盘：跨目录同名会话、`harness_sessions` 与设置页 `save()` 都在真实配置目录下跑过（§3.1/§3.2）。
- 真实进程：首次跑 ownership 用例时连到残留 `pet-harness.exe`（pid 38312），按 PID 结束后复跑 `2 passed`（§3.4）。
- **缺**：真实 GUI 目视（提示 QLabel 的换行/窄宽度/放大字体）、真实第二进程跨配置目录、只读目录回退
  （§4 第 1–3 条）。

## 6. 未验项 / 已知边界

1. **未做真实 GUI 目视验收**：提示 QLabel 的换行、窄宽度和放大字体下的布局只用 offscreen
   Qt 行为断言验证，没有在真实桌面截图检查。
2. **未做真实跨进程多配置目录操作**：跨目录同名会话用两个 `Config` 实例在同一进程内验证；
   覆盖了归属判断与关闭路径，但没有再起第二个进程做端到端操作。
3. **旁车标记的只读目录回退**只走了代码审视，没有构造只读 `config.dir` 实测；写失败时会退化为
   进程内一次提示。
4. **经典 `ChatSettingsDialog` 不显示一次性提示**：它同样通过模型层保留旧盘值，但提示只挂在
   主 `_AiSettingsPage`。若产品要求两个入口都提示，需要把提示 helper 再抽一层复用。
5. **未跑全量 pytest**：本任务按要求只跑 harness_sessions / settings / config / providers /
   web_search 相关族，未花约 1 小时跑 16000+ 用例。
6. **历史文档未改**：`docs/SETTINGS-CHANGE-GATES.md` 的 2026-11-30 变更记录写着“下一次整段写回
   会被产品值覆盖”。那是历史批次记录，本任务按“历史记录不改写”的惯例保留；当前代码行为已由
   `test_legacy_numeric_values_survive_a_settings_save_and_the_notice_shows_once` 钉住。
7. **未提交**：按要求未执行 `git add` / `git commit`。
