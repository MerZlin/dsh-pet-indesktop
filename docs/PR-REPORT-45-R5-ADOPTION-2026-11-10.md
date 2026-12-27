# R5 社区资产本地采纳：ELF 地板门禁 / Linux 构建基线 / 版本敏感断言 / 设置窗凭据延迟读（2026-11-10）

> **基线**：本地 4.5 树 `D:/dsh-pet-wt-main`，`HEAD = f999d77a`（`origin/main = 34d810b1`，
> 本地领先 296 提交 + 637 项在途改动）。本报告描述的是**本地未发布**的一批改动：
> Linux 包基线钉回 Ubuntu 22.04 + ELF 符号版本地板门禁 + 节假日断言改成跨库版本稳定 +
> 设置窗不再等系统钥匙串。**未合入任何远端 PR、未评论、未 push**：三份资产来自 PR #440 与
> PR #427，本轮按当前树结构**本地重做**（分诊与逐条定案见 `D:/dsh-pet-4.5/evidence/45/r5-prs.md`，
> 机器可读 `r5-prs.json`，社区矩阵订正见 `.scratch/45-release/COMMUNITY-MATRIX.md` §八）。
> 实测用例数：focused 族 `179 passed / 3 skipped`；`tests/test_balance.py` 在 lunar-python
> **1.4.8 与 1.4.9 下各 22 passed**；ruff 全绿。**Linux/macOS 未验**——本机是 Windows，
> 见 §三「没验的部分与为什么」。

## 一、修改文件说明

### 1.1 ELF 符号版本地板门禁（资产来自 PR #440）

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---|---|
| `scripts/check_elf_symbol_floor.py` | **新增 177 行** | 扫描产物目录里所有 ELF（魔数口径），从 `readelf --dyn-syms --wide` 提 GLIBC / GLIBCXX 引用版本，任一超过地板即失败。地板 = Ubuntu 22.04（jammy）系统上限 `GLIBC 2.35` / `GLIBCXX 3.4.30`。**为什么需要它**：PyInstaller 在 Linux 上把构建机解析到的系统库整份拷进 `_internal/`，产物地板 = 构建机地板；`ubuntu-latest` 是会漂的别名，2026-11 已整体漂到 24.04（glibc 2.38），老发行版用户启动即 `GLIBC_2.38 not found`，且全程零告警。零 ELF 与缺 `readelf` 都判失败（路径给错时静默通过比没有门更糟）。纯 stdlib，不新增依赖。 |
| `scripts/build_linux.sh` | **+4** | 每个变体 `check_bundle_encoding.py` 之后、bridge 自检之前插入门禁调用。位置理由：门禁要扫完整产物，且必须在宣布「构建完成」之前。 |
| `.github/workflows/build-linux.yml` | **+50 / −20** | 三处基线钉死：① `container: ubuntu:22.04`（不是 `runs-on: ubuntu-22.04`——托管镜像标签会漂/会退役，退役即静默复发；jammy 容器全生命周期 glibc 恒 2.35）；② 容器工具链步骤前移到 Checkout **之前**（裸 jammy 无 git，`actions/checkout` 会退化成 tarball 且不留 `.git`；`tzdata` 必须装，否则 `time.tzset()` 在 CI 里差 8 小时；`qt6-base-dev` + `libgl1-mesa-dev` 必须显式写，jammy 的 `qt6-base-private-dev` 不连带）；③ 用 `astral-sh/setup-uv@v10.3.3` + `uv python install 3.11` + `uv venv` 取代 `actions/setup-python`（后者的 CPython 工件已换 24.04 基线重编，`libpython` 要求 GLIBC_2.38，在 22.04 容器里连启动都过不了；uv 管的 CPython 实测 `libpython` 底线 GLIBC_2.17）。 |
| `docs/ONEDIR_PACKAGING.md` | **+29 / −2** | 新增「### Linux 构建基线：ubuntu:22.04 容器 + uv Python」一节，写清「产物地板 = 构建机地板」这条因果、两条基线为什么必须钉死、门禁在哪一步、守卫测试名；顺带把 run summary 里的 `node --version` 说明改成「只在 Windows/macOS 宿主 runner 记录」。 |
| `README.md` | **+1** | Linux 安装步骤加「系统基线」一条：要求 glibc ≥ 2.35 / GLIBCXX ≥ 3.4.30（Ubuntu 22.04+），并说明此前的 Linux 包在 24.04 基线构建、22.04 上会报 `GLIBC_2.38 not found`。 |

### 1.2 版本敏感断言：有安排表就断言真实行为，无表才断言降级（资产来自 PR #440 的一半，本轮重做）

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---|---|
| `pet/festival/calendar.py` | **+26 / −6** | ① `statutory_holiday_name()` 的 docstring 不再写死「覆盖 2001-12-29 ~ 2026-10-10 / 2027 及以后表外」——实测 lunar-python **1.4.8** 表到 2026-10-10，**1.4.9** 起含 2027 全年（`HolidayUtil.getHolidays(2027)` 有 34 条），覆盖范围随库版本变。② 新增 `holiday_table_covers(year)`：判「这一年表里有没有数据」。**为什么必须有这个探针**：`statutory_holiday_name()` 对**非节假日**同样返回 None，所以「某天返回 None」判不出「这一年没数据」与「有数据但那天不放假」——旧断言正是拿 2027-01-01 当「无数据」的证据，1.4.9 补上 2027 安排表后它把「元旦」读成了「无数据」，于是一条锁降级语义的用例变成锁错误行为。 |
| `tests/test_balance.py` | **+55 / −10** | ① `test_statutory_holiday_name_reports_free_days_only`：2027-01-01 改成两分支——**有表就断言 `== "元旦节"`（真实行为）**，无表才断言 `is None`（降级）。② 新增 `test_pricing_2027_follows_installed_holiday_table`：有表时元旦全天空闲、切换目标必须是假期之后的**非放假日**高峰（不钉死具体日期，补班安排会随国务院通知变）；无表时按 2027-01-01 是星期五的时段规则判。③ `test_pricing_degrades_without_holiday_calendar_data` 换到**真的表外**的年份（2030），并先断言前提 `not holiday_table_covers(2030)`——哪天库把该年补齐，这条会以「前提失效」红出来提示换年份，而不是悄悄变成「有数据却按没数据断言」。 |

红色先立后绿（同一个测试文件、同一台机器，只换库版本）：

```text
# 改动前，PYTHONPATH 指向 lunar-python 1.4.9
$ python -m pytest tests/test_balance.py -q
E   AssertionError: assert '元旦节' is None                 # test_statutory_holiday_name_reports_free_days_only
E   AssertionError: assert 'idle' == 'peak'                 # test_pricing_degrades_without_holiday_calendar_data
2 failed, 19 passed

# 改动后
$ python -m pytest tests/test_balance.py -q                                  → 22 passed   (lunar-python 1.4.8)
$ PYTHONPATH=<1.4.9> python -m pytest tests/test_balance.py -q               → 22 passed   (lunar-python 1.4.9)
```

### 1.3 设置窗凭据状态延迟读（资产来自 PR #427，按本树结构重做）

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---|---|
| `pet/voice/chime_settings.py` | **+70 / −4** | ① 模块级 `_DEFER_SECRET_HINTS` + `set_defer_secret_hints()`：构造期是否推迟「凭据状态」读取；② `build_deferred_page(config, parent)`：唯一让对话框用的造页入口（`try/finally` 包住开关，构造完立刻复原）；③ `__init__` 记 `_secret_hints_ready`，`_refresh_backend_controls()` 只在 ready 时读状态；④ `refresh_backend_rows(*, with_secrets=True)`：`False` = 只排布局；⑤ `refresh_secrets_after_show()` + 零延迟定时器回调：窗口出来后补读一次（只排一次，`showEvent` 会反复触发；补读失败只打日志）。**这就是 PR #427 里唯一没被别的改动覆盖的那块资产**——碰撞宽相位本树 R3 已独立实现（`pet/sprite_collision.py:539`，窄相调用 −85%），歌词提前量 main 已有（`music_lyric_lead` 4 处命中），两者都**没有**重复引入。 |
| `pet/modern_settings_dialog.py` | **净 +6**（2678 → 2684 行，预算 2690、余量 6） | 三处接线：① 造语音页改走 `build_deferred_page`（+2 行注释）；② `showEvent` 里 3 行补读钩子（`getattr` 兜底 + 非空判断）；③ `refresh_backend_rows(with_secrets=False)`（+1 行注释）。**延迟逻辑一行都不住在这里**——住 `pet/voice/chime_settings.py`（owning module），因为骨架文件的行预算只剩 6 行；`AGENTS.md` §「Structural line budgets」的表格已同步记下这次实测值。 |
| `pet/config.py` | **+5 / −1** | `_migrate_plaintext_keys_to_keyring()` 里 `SecretStore()` 从「循环外无条件构造」改成「确实发现明文 Key 时才构造」。**这是同一份资产的另一半，也是收益的大头**：`SecretStore()` 构造即 `import keyring`（本机实测首次 124.4 ms、单独 `import keyring` 352 ms），而它过去落在**每一次 `Config()`** 上（主宠启动、设置进程开窗各一次）。光推迟语音页那次读取等于白改——实测盘上有 config.json 时 `Config()` 已经把 keyring 导进来了。迁移语义一字未变：幂等、keyring 已有值不覆盖、`set` 失败保留内存明文、不主动 `save()`。 |
| `tests/test_settings_open_defers_keychain.py` | **新增 164 行 / 5 例** | 锁五件事：① 对话框构造完、还没 `show` 时一次钥匙串读取都没发生；② `show` 后事件循环一转，每个凭据字段都补读到；③ 直接构造设置页（不经对话框）仍是老行为，构造完立刻读；④ 推迟期间行提示不是空白（显示字段自己的说明）；⑤ 盘上没有明文 Key 时 `Config()` 不构造 `SecretStore`，有明文 Key 时照旧迁移并把明文摘掉。 |

### 1.4 守卫、文档与台账

| 文件 | 增删 | 改了什么 / 为什么 |
|---|---|---|
| `tests/test_elf_symbol_floor.py` | **新增 187 行 / 12 例（Linux 上 12 例全跑，Windows 上 9 跑 3 跳过）** | 判据正确（版本元组比较、readelf 文本提取、空文本）、门会红（超地板文件、零 ELF、目录不存在、缺 readelf 不崩）、**接上了**（`build_linux.sh` 真的调用门禁，且排在「构建完成」之前）。真 ELF 的三例用 `shutil.which("readelf")` + `sys.platform` 跳过，本机如实跳过而非伪造通过。 |
| `tests/test_ci_workflows.py` | **+33 / −1** | ① `node --version` 断言按平台收窄（Linux 构建跑在容器里，无 node 且构建链不用它）；② 新增 `TestLinuxBuildBaseline`（2 例）：`container: ubuntu:22.04` 必须存在、`setup-python` 必须不出现且 `uv python install 3.11` 必须在。这两条防的正是「有人把容器行简化掉 / 换回 setup-python」这两个静默复发入口。 |
| `AGENTS.md` | 改 **1 行**（表格格末段追加日期说明） | `pet/modern_settings_dialog.py` 行预算那一格补记本次实测 `2684 / 2690 (margin 6)` 与「延迟逻辑住在 owning module」的口径。 |
| `docs/SETTINGS-CHANGE-GATES.md` | **+19 行**（1 条变更记录） | 按「准出：修改设置页何时可交付」的口径逐项交代：不增键、不改默认值、不改归属、无迁移、**布局零变化**、保存语义不变、用户可见变化、TDD、回滚。 |
| `docs/BACKLOG.md` | **+2 段** | §`issue #354` 的状态订正：从「未定案、本波没有任何定案报告覆盖它」改成「仍缺 macOS 真机裁决，但本树已有一处针对同一 issue 的修法（`screen_host/geometry.py` 逻辑基准 k=1，四处注释点名 #354，守 `test_screen_host_mixed_cross_screen.py:210`），且与 PR #439 的机制**互斥**」。§`issue #419`：远端已关闭（只读核对），按「远端关闭 ≠ 台账可删」保留条目，并记下关闭原因本地无记录。 |
| `.scratch/45-release/COMMUNITY-MATRIX.md` | 新增 §八 + 7 行内联标记 | 27 PR / 95 issue 的复核订正；7 条「main 已是超集」的本地/远端混淆逐条给了 `git cat-file` / `git show` 证据；6 条新 PR 的定案；本轮已落实资产的落点。该文件被 git 忽略，不进 changeset。 |

**刻意不采纳的部分（写在这里，避免下次重复讨论）**：

- PR #440 的 `scripts/build_pyside6_fcitx_plugin.sh`（+51/−6，三处可维护性修复：overlay 宏断层 / 诊断被 `set -e` 吞 / `nm|grep` SIGPIPE 假阳性）。理由：Linux 专用、本机无法验证、与本批目标（基线钉死）无关；作者自己的报告里已写清，需要时照抄即可。
- PR #440 的 `tests/test_memory_recall.py` 那半（`load()` 走注入时钟）——本树 `pet/chat/memory.py` 早已是 `self._clock()`，无需再改（见 §三证据）。
- PR #427 的 `pet/music/lyric_lead.py` 常量下沉与 `pet/voice_chime.py` / `pet/voice_chime_clean.py` 改动。理由：① 歌词提前量在本树早已是 `music_lyric_lead_seconds`（main 已有 4 处）；② 本树已把 `pet/voice_chime.py` 目录化为 `pet/voice/chime.py`，PR 的补丁上下文全部失效；③ 常量下沉属启动导入微优化，收益未在本树复现，不在本批目标内。
- PR #427 的碰撞宽相位 / 扫掠早退：与本树 R3 已实现的机制重复（`pet/sprite_collision.py:539` 注释「**宽相位**（R3）」），不重复引入。

## 二、性能分析

环境：Windows 11，CPython 3.13.7，PySide6，本机真实进程（非 mock）。脚本与原始输出：
`D:/dsh-pet-4.5/evidence/45/r5-adoption/measure.py`、`measure-output.txt`。

| 指标 | 实测 | 方法 |
|---|---|---|
| `import keyring`（单开进程） | 中位 **343 ms**（样本 362 / 328 / 343，含解释器启动 ~35 ms） | 3 次独立进程 |
| `SecretStore()` 首次构造（改动前每次 `Config()` 都付） | **122.0 ms**（其后 0.0 ms，命中 `sys.modules`） | 同进程 7 次 |
| `Config()` 载入**现有** `config.json` | 中位 **3.3 ms**，最差 23.0 ms（7 次） | 改动后 |
| 设置窗「`Config()` + 建语音页」**推迟读取** | 31.7 / 32.0 / 41.1 ms（3 次独立进程），`keyring` **未导入** | A/B 各 3 个独立进程 |
| 同上，**老行为**（构造期就读） | 325.2 / 339.2 / 344.5 ms，`keyring` **已导入** | 同上 |

逐条回答规范要求的四问：

1. **稳态开销**：**零**。`holiday_table_covers()` 只在测试与诊断里调（`HolidayUtil.getHolidays(year)` 实测中位 7.9 µs，首次 0.01 ms）；ELF 门禁只在构建期跑，不进产物；延迟读取的钩子只在窗口 `showEvent` 触发一次。
2. **新增路径成本与触发频率**：设一次开窗省 **≈ 307 ms**（339.2 → 32.0 中位）；`Config()` 每个进程首次少付 **≈ 122 ms**（keyring 只在本进程真要迁移明文 Key 时才导入）。触发频率 = 每次开设置窗 / 每次进程首次 `Config()`，稳态 0。门禁：纯 Python 遍历 + 4 字节魔数读实测 **0.59 ms/文件**（800 个文件 470 ms，其中 400 个 ELF）；`readelf` 子进程成本本机量不到（Windows 无 binutils），作者在 jammy 上实测 **561 ELF / 5.26 s ≈ 9.4 ms/ELF**（**作者侧数据，本轮未复现**），按产物约 356 个 ELF 推算 ≈ 3.3 s/变体，频率 = 每次出包 2 次。
3. **有无新的系统调用/网络/磁盘/线程**：无网络、无线程、无新增定时器（用的是 Qt 既有零延迟 `singleShot`）。磁盘：门禁对每个文件做一次 4 字节读、对每个 ELF 起一个只读 `readelf` 子进程；设置窗改动**减少**了磁盘/钥匙串访问（少两次凭据状态读取）。改动不新增任何持久化文件。
4. **内存有无增长**：门禁流式子进程、不缓存读出的符号表；`holiday_table_covers` 不缓存（`getHolidays` 每次返回新列表，实测 7.9 µs，无需缓存）；设置窗改动只多一个布尔字段与一个布尔标记。无增长。

## 三、实机运行记录

本机 = **Windows 11 / CPython 3.13.7**，不是 CI、不是 mock。以下都是原样命令与输出。

**1) 版本敏感断言的先红后绿（真实进程，只换库版本，代码未变）**

```text
$ PYTHONPATH=D:/dsh-pet-4.5/evidence/45/r5-adoption/pylib1409 python -m pytest tests/test_balance.py -q
E   AssertionError: assert '元旦节' is None
E   AssertionError: assert 'idle' == 'peak'
2 failed, 19 passed in 3.68s
# 改完后：
$ python -m pytest tests/test_balance.py -q                                   → 22 passed in 2.45s
$ PYTHONPATH=<1.4.9> python -m pytest tests/test_balance.py -q                → 22 passed in 2.43s
$ python -m pytest tests/test_festival.py tests/test_divination.py -q          → 100 passed（两个库版本下都是 100）
```

`lunar-python 1.4.9` 装在**证据目录**（`evidence/45/r5-adoption/pylib1409`，`pip install --target`，纯 Python 包），
用 `PYTHONPATH` 前置遮蔽，**没有**改动产品树的依赖或环境。产品树 `requirements.txt` 仍是不设上限的
`lunar-python>=1.4.8`：本次的选择是「让断言跨版本稳定」，不是「用上限锁住漂移」——加 ceilings 会腐烂。

**2) 设置窗延迟读：A/B 与突变反证**

```text
$ python evidence/45/r5-adoption/measure.py
[chime/deferred] Config()+建语音页：[31.7, 32.0, 41.1] ms；keyring 已导入=[False, False, False]
[chime/plain]    Config()+建语音页：[325.2, 339.2, 344.5] ms；keyring 已导入=[True, True, True]

# 突变反证（同一进程内把延迟开关强制关掉 = 改动前行为）：
deferred  : reads during construction = 0
no-defer  : reads during construction = 2      # 每页两个凭据字段各读一次
```

```text
$ python -m pytest tests/test_settings_open_defers_keychain.py -q      → 5 passed in 9.51s
# 突变反证：把 config.py 的 SecretStore() 改回无条件构造
$ python -m pytest tests/test_settings_open_defers_keychain.py -q -k secret_store_without
FAILED ...::test_config_load_skips_secret_store_without_plaintext_keys            # 1 failed, 4 deselected
# 恢复后 diff 与备份逐字一致，再跑 27 passed（含 test_balance）
```

**3) ELF 门禁的 CLI 端到端（本机 Windows，无 binutils）**

```text
$ python scripts/check_elf_symbol_floor.py --app-dir /tmp/fake-appdir      # 含一个 \x7fELF 开头的假 ELF
FAIL 缺少 readelf（binutils）——无法扫描 ELF 符号版本
FAIL ELF 符号版本地板（GLIBC ≤ 2.35，GLIBCXX ≤ 3.4.30）——产物无法在该基线的系统上运行
exit=1

$ python scripts/check_elf_symbol_floor.py --app-dir /tmp/empty-appdir     # 一个 ELF 都没有
FAIL 缺少 readelf（binutils）——无法扫描 ELF 符号版本
FAIL 在 …/empty-appdir 下一个 ELF 都没扫到——路径是否给错？
FAIL ELF 符号版本地板（GLIBC ≤ 2.35，GLIBCXX ≤ 3.4.30）——产物无法在该基线的系统上运行
exit=1
```

```text
$ python -m pytest tests/test_elf_symbol_floor.py -q        → 9 passed, 3 skipped in 1.71s
$ python -m pytest tests/test_ci_workflows.py -q           → 69 passed in 2.45s
$ python -c "import yaml; d=yaml.safe_load(open('.github/workflows/build-linux.yml')); ..."
container: ubuntu:22.04 | runs-on: ubuntu-latest | steps[0]: Install container toolchain + system libraries (PySide6)
has uv step: True | has setup-python: False
```

**4) 没验的部分与为什么（不用沉默代替结论）**

- **Linux 真机 / CI 上的门禁双向验证没有做**：本机 Windows 无 `binutils`，`readelf` 不存在，产物也不存在。因此 `tests/test_elf_symbol_floor.py` 的 3 个真 ELF 用例在本机**如实跳过**（跳过条件 `sys.platform != "linux" or not readelf`），不是伪造通过。作者侧证据（fork run `42712906137`、Ubuntu 22.04.5 上 v4.4.0 旧包 `--help` 报 `GLIBC_2.38 not found`、门禁扫旧包 42 个超标文件 exit 1 / 扫新产物 356 ELF 最高 2.35、exit 0）**本轮未独立复现**，属作者侧数据，R6 必须在 Linux CI 复跑。
- **容器化 workflow 从未在本机跑过**（GitHub Actions 无法本地执行）：只做了 YAML 解析 + 结构断言（`container` / `uv` / 无 `setup-python`）+ 与本树既有 workflow 的差异审阅。真正的验证在 R6 的 Linux CI。
- **macOS / 跨屏未触及**：本批没有改任何跨屏代码；issue #354 的裁决仍缺 macOS 真机（见 `docs/BACKLOG.md` 该条订正）。
- **设置窗的 GUI 观感未截图**：本批不改布局，只改「什么时候读钥匙串」。真实开窗有独立进程与模态路径差异，R6 的安装验收里要包含一次「设置→语音」真实开窗。

## 四、测试与门禁

```text
python -m ruff check <9 个改动文件>                                    → All checks passed!
python -m pytest tests/test_balance.py tests/test_settings_open_defers_keychain.py \
                  tests/test_elf_symbol_floor.py tests/test_ci_workflows.py \
                  tests/test_festival.py -q                            → 179 passed, 3 skipped in 10.92s
```

按「改到哪跑到哪」补的受影响族（全部本机实跑）：

| 族 | 结果 |
|---|---|
| 守卫：`test_architecture` / `test_config_schema` / `test_docs_backlog` / `test_feature_gate_guards` / `test_module_manifest` / `test_pr_report_discipline` | **785 passed** |
| 语音/报时 + 配置迁移：`test_voice_chime*`(4) / `test_config_concurrent_save` / `test_config_reload_null` / `test_config_write_lock` / `test_modern_settings_rows_topwindow` | **379 passed** |
| 设置页结构：`test_settings_ia_first_cut` / `copy_lint` / `default_marks` / `domain_split` / `search_aliases` / `page_guide` / `and_resources` / `memory` / `compat_layering` / `features` | **165 passed** |
| 余额/岛/懒加载：`test_balance` / `test_balance_bubble_word_wrapping` / `test_dynamic_island_balance_tier_time` / `test_app_lazy_imports` / `test_island_content_cache` / `test_island_segment_render` | **69 passed** |

**全量 `python -m pytest -q` 本轮没跑完**：实测速率约 **13% / 20 分钟**（本机、非隔离副本），
外推全量约 150 分钟，超出本轮窗口，已在 13% 处停止（部分日志：
`D:/dsh-pet-4.5/evidence/45/r5-adoption/full-suite-partial.log`）。R0 基线在同一棵树上
记录过 `13 failed / 16323 passed`（3348 s，隔离副本），其中 2 条正是本批修掉的
lunar-python 断言红项。**R6 合并前必须补一次完整全量**——本批改了配置载入路径
（`pet/config.py` 的迁移惰性化），按 `AGENTS.md`「Change discipline」这类改动属
「shared models/config migrations」，定向族全绿不等于可以免掉全量。

## 五、回滚

三条资产互不依赖，可单独回滚：

| 资产 | 回滚方式 | 回滚后表现 |
|---|---|---|
| ELF 门禁 + Linux 基线 | `git revert` 本批 4 个文件（`scripts/check_elf_symbol_floor.py`、`scripts/build_linux.sh` 的那 4 行、`build-linux.yml`、`tests/test_elf_symbol_floor.py`） | 回到「基线与门禁都口头承诺」的状态；**发布包地板会重新跟着 `ubuntu-latest` 漂**——要回滚就必须同时把 README/ONEDIR 里那条系统基线撤掉，否则文档与实际不符 |
| 版本敏感断言 | 只回滚 `tests/test_balance.py` + `pet/festival/calendar.py` 的 `holiday_table_covers` | lunar-python 升到 1.4.9 时那两条断言会再红一次（**这是回滚的直接代价，不是新缺陷**）；产品运行时行为不变（`holiday_table_covers` 无产品读者） |
| 设置窗延迟读 | `git revert` `pet/voice/chime_settings.py` / `pet/modern_settings_dialog.py` / `pet/config.py` 三处 / 删新测试 | 无迁移、无落盘格式变化；用户只会回到「开窗多等约 300 ms」 |

三者都**没有**配置键增删、没有落盘格式变化、没有数据迁移，所以升级/回滚不需要额外步骤。

## 六、互链

- Linux 构建基线的口径与「产物地板 = 构建机地板」：`docs/ONEDIR_PACKAGING.md` §「Linux 构建基线：ubuntu:22.04 容器 + uv Python」。
- 设置变更的准入/准出与本次记录：`docs/SETTINGS-CHANGE-GATES.md` §「2026-11-10 — 设置窗开窗不再等系统钥匙串」。
- 骨架文件行预算与「新职责该住在哪个模块」：`AGENTS.md` §「Structural line budgets」。
- 这三份资产的分诊来源与不采纳理由：`D:/dsh-pet-4.5/evidence/45/r5-prs.md`（PR #440 / #427 条目）、`.scratch/45-release/COMMUNITY-MATRIX.md` §八。
- 问题本身：issue #432（Linux 包 GLIBC_2.38）、issue #354（macOS 双 2x 屏，仍待真机）。
