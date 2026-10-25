# Engineering guide

## Project shape

This is a PySide6 desktop-pet application. `python -m pet` enters through
`pet/__main__.py`; `PetApp` owns application-level services, `PetWindow` owns
interactive pet behavior, and `MovieLibrary` owns animation media. Keep Qt
objects on their owning thread and communicate across threads with queued
signals.

```mermaid
classDiagram
    class PetApp {
      +start()
      +switch_character()
    }
    class Config
    class PetWindow {
      +request_link_anim(name)
      +show_bubble()
    }
    class MovieLibrary {
      +movie(name)
      +movies()
    }
    class OverlayShell {
      +start()
      +spawn_pet()
      +exit_pet(sprite)
    }
    class PetSprite {
      +advance(dt)
      +set_pos(pos)
    }
    class SpriteCollisionWorld {
      +tick(sprites, dt)
      +add_static_member(id, l, t, w, h)
    }
    class ChatService

    PetApp *-- Config
    PetApp *-- PetWindow
    PetApp *-- OverlayShell
    OverlayShell *-- PetSprite
    OverlayShell *-- SpriteCollisionWorld
    PetWindow --> MovieLibrary
    PetSprite --> MovieLibrary
    PetApp ..> ChatService : optional UI
```

**Two render topologies, one process.** `PET_RENDER_TOPOLOGY=overlay` (dev env
flag, read only in `pet/overlay_shell.is_overlay_topology`) renders every pet as a
`PetSprite` inside an `OverlayWindow`; multi-pet is in-process
(`AppShell.spawn_in_process_window` / `OverlayShell.spawn_pet`, slot identity via
`pet/overlay_spawn_state.py`). Each **occupied display** has its own
`OverlayWindow`, owned by a `pet/screen_host.ScreenHost` that also owns that
screen's behaviour/collision/physics worlds (screen-local coordinates: equal local
coordinates on two displays are not the same point), while the shell, the
`TickDriver` timer and every shared service stay single. `OverlayShell.overlay`
and the three controllers are the *home* host's views; anything that means
"every pet/window" enumerates `shell.hosts()`. `host_for_sprite(sprite)` and
`move_sprite_to_screen(sprite, screen, global_pos=None)` are the per-pet screen
seams (normal drag crosses screens with them; `ScreenHost` bounds come from the
profile's `screen_name`/`rx`/`ry`). The whole cross-display capability is gated by
the global `allow_cross_screen` key (default off, snapshotted once per process like
`stream_capture_mode`): off = every pet stays on the screen the shell started on,
one window, drags cannot cross, no second host is created. `screen_name` is the
pet's *screen assignment*: it is stamped at first placement (every pet, so a child
never silently follows the main pet to another display) and rewritten only by a
deliberate cross-screen move (`_remember_sprite_screen`). `_save_child_geometry`
writes the assignment together with ratios/facing/scale **only while the pet is on
its assigned screen**; a temporary host (switch off, or the assigned screen
unplugged) writes no geometry key at all, so neither the assignment nor the ratios
it recorded on its own screen are eaten — turning the switch back on and restarting
returns each pet to its own screen at its own position. The topology verdict also reads the persistent
`stream_capture_mode` key (main `config.json`, snapshotted once per process by
`pet/overlay_settings_command.is_overlay_topology`): capture mode is a
restart-level switch to the legacy single-window path, where the pet is a real
title-bearing window OBS can enumerate (the window capability follows the main
config), only active slot0 has a capture window. Restoring slot0 is allowed;
extra pets are refused without modifying the stored child active identities.
`--slot N` selects an existing active identity, never creates a second instance
or activates an empty slot. `PetWindow` remains the capture/legacy surface; use
`SlotRoutedConfig` for its profile/global ownership rather than a second truth.

Pet identities are fixed 0..128. Profiles live only in `config-slot-N.json`,
global settings in `config.json`, and active membership in versioned
`overlay-active-pets.json`. Closing a pet preserves its profile and services,
never promotes another pet or quits the app. Application exit preserves active
membership. Profile writes/reset share the directory lock and profile generation;
raw slot `Config.save` is intentionally refused. A corrupt `config-slot-0.json`
degrades that slot only: it stays empty (kept out of the in-memory active set),
its file is never touched, and the diagnosis names its path — every other
non-ok `migrate_slot0_profile` status still aborts startup, because those mean
the global config or the migration itself is untrustworthy. Active membership is
written only by explicit user generate/close, and those writes back up a corrupt
`overlay-active-pets.json` before replacing it (`on_broken="backup-overwrite"`)
and report a failure visibly; startup and exit never rewrite it. Reset and
autostart are global-scope settings reachable from every pet's settings page:
the sidebar exposes per-pet and global reset as two separate actions, and
`autostart_wanted` is editable everywhere with its "affects all pets" scope
stated in the row.

The multi-process multi-pet layer (cross-process collision IPC, slot file locks,
instance launcher, child-pet taskkill cleanup, runtime-marker live consumers) was
deleted in Phase 4.4b; `tests/test_architecture.py` guards that the retired modules
stay gone and are never imported again. Collision math is pure (`pet/collision.py`
+ `pet/sprite_collision.py`); the island's stadium clamp lives in
`sprite_collision.capsule_circles` via `pet/island/bridge.py`.

`pet/multi_window_shared.py` is always on, but its members are now conditional:
the agent_link manager and proactive watcher exist only while their feature
module is active (see below); the process-wide fullscreen watcher is fan-out to
every window or sprite (under the overlay topology it is not started — the
overlay shell owns its own `FullscreenCursorWatcher`). The DSH bridge directory
has exactly one reader: `DshMonitor` (one `DirGlobTailer` + one polling thread;
parsed records feed both the signal dispatch and the pure 8-state converger in
`pet/agent_link/dsh_state.py`, with the DSH port probe folded into the same thread),
started by `AgentLinkManager.apply_config` only while `agent_link.dsh` is
enabled.

**Feature-module activation layer (2026-10-21, `pet/features.py` +
`pet/feature_activation.py`).** Non-core capabilities (weather, divination,
todo, festival, voice, music, chat, file_interpret, vision, proactive,
agent_link, dynamic_island, quick_launch, system_tools, assistant) are gated by
a global `feature_activation` set in `config.json` (`{"version": 2, "enabled":
[...]}`; `null` = undecided → one-time migration: upgrades inherit everything,
fresh installs get pure core). A config still carrying structure version 1
(written before 4.5.0) is **migrated on read**, never trusted verbatim:
`_migrate_v1_to_v2` adds only the ids in `features.INTRODUCED_AFTER_V1` (today
`assistant`) and leaves every other choice — including modules the user turned
off — exactly as it was (unknown ids stay; the result is an in-memory draft
written by the next natural save, never a `save()` on the startup chain). All
three on-disk read points share that one function (`decide_and_freeze`,
`pending_enabled`, `freeze_for_settings_process`) so the main process and the
settings process cannot disagree about what an upgraded user has. **Adding a
module that upgraded users should inherit means registering it in
`INTRODUCED_AFTER_V1`** — skipping that leaves it invisible to every user whose
config is already decided; the guard is
`tests/test_feature_activation.py::test_introduced_after_v1_is_registered_*`.
The main process freezes a snapshot before any optional service is built
(`decide_and_freeze` in `pet/app.py`'s main
startup); the settings process freezes from the on-disk pending set
(`freeze_for_settings_process`). All three gate layers share one predicate,
`feature_activation.is_active(fid)` (unfrozen → always true; unknown id →
true; frozen → hard-dependency-resolved membership): menu projection in
`context_menus/registry.available_ids` (layout resolution drops empty
submenus and never writes the filtered tree back), settings pages (inactive
modules' tabs/groups/pages are not constructed and never written back;
claimed-but-unmounted to stay out of the 待分类 leftovers), and execution
seams (services are not constructed — gate before construction, not stop
after — timers/threads/hotkeys/precaches stay off). Gating tests:
`tests/test_feature_modules_gating.py`.

Two data guards sit on top of those behaviour tests
(`tests/test_feature_gate_guards.py`, 4.5.0 B-line tail). First, the
three-way reconciliation that used to exist only for `music` now covers every
module: declaration on disk (`pet/<id>/module.toml`, read with `tomllib`
rather than through the loader) ↔ `FEATURES` (whose static layer must be
field-identical) ↔ the code assembly points (each `menu_action_id` registered
in `MENU_ACTIONS` **and** present as a default-layout action leaf; each
`config_key` used as a string literal in non-declaration code — dotted keys
count by root+leaf segment, since code reads them out of a dict; `entry` a real
two-segment module) — the reverse direction (every registered action is owned by
exactly one module or pinned core) keeps its single baseline in
`tests/test_feature_modules_gating.py` (`CORE_MENU_ACTION_IDS`) rather than a
second copy here. Second, every feature id must have at least one real landing:
an AST scan of `pet/` resolves `is_active` imports through their aliases (a
same-named local helper does not count) and requires a literal-id call site per
id — a dynamic argument is only accepted when it goes through
`feature_for_action`, and a literal naming an unknown id is a silent no-op and
therefore red. Settings-page landings alone are **not** enough: every module
needs a call site of its own in a callback/assembly point (a `*settings*.py`
hit does not satisfy it), because the menu projection is an indirect
action→module filter and cannot stop stale layout nodes, stale nodes in a
user-edited layout, or a direct/outside call. That is why `music`,
`system_tools` and `quick_launch` carry an explicit callback gate
(`_music_gated` in `context_menus/shared.py`, `_quick_launch_gated` in
`context_menus/quick_launch.py`) whose builders return nothing and whose
launchers refuse while the module is inactive. Adding a module to `FEATURES`
immediately adds an instance to both guards.

**Per-package module manifests (4.5.0 B-2, `pet/module_manifest.py`).** A feature
package may carry `<pkg>/module.toml` declaring id/name/category/batch/entry/deps/
config keys (schema + rationale in `pet/module_manifest.py`). `features.load_declared`
scans `pet/` and `features.merge_declared` composes the runtime table: `STATIC_FEATURES`
stays the fallback layer, the ordering authority and the registration point for
not-yet-migrated modules; a declared spec for an existing id **replaces it in place**
and must match the static entry field-for-field (mismatch raises at import, never a
warning); declared-only ids append at the end. `entry` is existence-checked, never
imported — the loader runs before any optional service exists and must stay Qt-free
(guarded in `tests/test_architecture.py`). That promise only holds for a
**direct sub-module** (`pet.<pkg>`, exactly two segments): `find_spec` imports an
unloaded parent package, so a nested `pet.weather.child` would execute
`pet/weather/__init__.py` (reproduced in a real PyInstaller build), and the schema
therefore rejects anything below two segments instead of walking the package chain.
Existence is asked of the right place: on
disk in a dev tree, and from the **frozen module table** (`sys.frozen` →
`find_spec`, which must carry an `origin` so the `--add-data` directory is not
mistaken for a module) in a PyInstaller build, where `.py` lives in the PYZ and a
disk check would fail every manifest at import. Load-time checks also reject
`entry`/scan paths that leave `pet/` (dotted-name shape per segment, `resolve()`
containment per candidate so a junction cannot smuggle a manifest in from outside),
hard-dependency cycles in the composed table (`alpha → beta → alpha` can never be
activated), and manifests over 64 KB; parse failures — including `RecursionError`
from deep nesting — are aggregated as `ModuleManifestError` with the file path.
`FEATURES` is still the single runtime
truth, so `all_features`/`get`/`feature_for_action`/`resolve_dependencies` keep their
signatures and semantics: this is not a new gate. Bundles need one `--add-data` line
per manifest (onedir packs `.py` into PYZ, so manifests are absent otherwise and the
static layer silently takes over) — **except `chat`, whose manifest follows the chat
variant only**: a no-chat bundle (`--exclude-module pet.chat`) that still ships
`pet/chat/module.toml` ends up with a PEP 420 namespace package instead of a module,
so `load_declared` refuses the declaration and the frozen app cannot start at all
(2026-10-24 build blocker; `module_manifest.module_present` is the one criterion for
"this module really exists", shared with `pet/__main__._chat_available` which must
not be fooled by that namespace spec). `tests/test_module_manifest.py` guards the
schema, the static reconciliation, the frozen entry check and all three build scripts.
Deliberately **not** a plugin
surface: no external/plugin search path, permissions wait for agent v2.

**All 16 built-in modules now declare (4.5.0 batch follow-up).** `DECLARED_FEATURES`
covers `STATIC_FEATURES` id-for-id, so the static table is a pure fallback and the
`tests/test_module_manifest.py` reconciliation asserts equality, not "at least these".
Six of them (`dynamic_island`, `quick_launch`, `stream_capture`, `cross_screen`,
`system_tools`, `vision`) have no package named after their id — their code lives in
`pet/island/`, `pet/context_menus/`, `pet/overlay_settings_command.py`,
`pet/overlay_shell.py`, `pet/memory_trim.py`+`pet/harness_launcher.py` and the single
file `pet/vision.py`. Those declaration directories hold **only** `module.toml`, and
`entry` points at the module that actually implements the feature. A declaration
directory must never gain an `__init__.py`: FileFinder resolves a package directory
before a same-named `.py`, so `pet/vision/__init__.py` would silently replace
`pet/vision.py` with an empty package (both directions guarded in
`tests/test_module_manifest.py`). When adding a module, put the manifest in the
package that owns it and make `id` equal that directory name.

## Change discipline

- Preserve user changes in a dirty worktree and keep generated build output out
  of commits.
- Fix behavior test-first at a public seam. For Qt regressions, use real
  event loops and process boundaries; mock only operating-system or network
  boundaries that cannot run deterministically.
- A fix is complete when the focused regression is red before the product
  change, green afterward, and verification matches the risk gate below.
- Run the full suite for shared models/config migrations, application lifecycle,
  threading, packaging/dependencies, platform branches, changes spanning
  multiple test domains, or the final accumulated branch before merge.
- Focused plus related tests are sufficient for a local presentation token or
  isolated widget behavior when interfaces, persisted data, lifecycle, and
  platform dispatch are unchanged. Record why the full suite was skipped.
- Keep QLocal test server names short. POSIX converts names to Unix socket paths,
  whose limit includes the system temporary-directory prefix.

## Structural line budgets (4.5.0 C line)

Four骨架 files carry a **one-way-down** line budget in
`tests/test_architecture.py::test_c_line_structural_line_budgets`:

| file | budget | where new responsibilities belong |
|---|---:|---|
| `pet/app.py` | 4988 | `pet/services/` |
| `pet/modern_settings_dialog.py` | 2690 | `pet/settings_domains/` or the owning settings module |
| `pet/overlay_shell.py` | 6784 | `pet/screen_host/` (hosts/geometry) or the owning presentation module |
| `pet/chat/widgets.py` | 2787 | `pet/chat/` responsibility modules (activity/attachments/screen access/…) |

The budget is a tripwire, not a target and not an architecture rule by itself:
put new work in the module that owns the responsibility. Do **not** satisfy it by
compressing line width, merging statements, or deleting comments. If a genuine
change must grow a骨架 file, split the responsibility first; if that is not
possible, raise the constant with a dated reason and update this table in the same
change. The machine guard is `test_c_line_structural_line_budgets`; it is expected
to stay green.

## Delivery evidence discipline (2026-09-22 起，硬要求)

每个 PR 必须交付**三份证据**，缺一即视为未完成，审查时按缺陷提出
（模板：`docs/PR-REPORT-TEMPLATE.md`；细则：`docs/DEV-HANDOVER.md` §8.2/§8.3）：

1. **修改文件说明**：逐文件写「改了什么 + 为什么」，含增删行数（`git diff
   --numstat`）与新增/删除文件。只写「修了 bug」不算说明。
2. **性能分析**：受影响路径的**实测**数字（命令 + 环境 + 样本量），并逐条回答
   稳态开销、新增路径成本与触发频率、有无新的系统调用/网络/磁盘/线程、内存有无
   增长。**形容词不算分析**——用「可忽略 / 更快 / 优化了」代替数字视为没写。
3. **实机运行记录或报告**：在本机真实环境（不是 CI、不是 mock）跑过什么的记录：
   命令、真实输出、以及用户可见行为的确认。无法自动验证的能力，必须给出
   「为什么不能自动」的排查证据（探针结果），不许用沉默代替结论。

落地形式：报告写入 `docs/PR-REPORT-<主题>-<YYYY-MM-DD>.md`，在 `docs/INDEX.md`
的「PR 报告存档」登记（新文档入场规则），PR 描述放摘要 + 链接。
`tests/test_pr_report_discipline.py` 对本日期之后的报告强制校验四个必备章节与索引
登记；历史报告豁免。**豁免**：纯文档/文案/依赖版本号这类不改变运行行为的改动，
可只保留第 1 条，但必须在 PR 描述里写明豁免理由。

## CI cost discipline (learned 2026-09-06, PR76 CI loop)

CI 反复红的代价极高（每轮 5-10 分钟 + 诊断烧调用额度）。硬性规矩：

- **推送前必过三道本地门**：ruff、全量 pytest、受影响时序测试族的高负载
  复跑（本地 CPU 打满跑 3 遍）。缝合/脚本化改动后必须重跑 ruff——
  重复定义/残留 import 这类一眼问题不许交给 CI 去发现。
- **写时序测试 = CI 优先纪律**：新测试涉及真实线程/Qt 事件循环时，一律
  事件同步（Event/Condition）+ 宽预算（CI 慢 runner 是本地数倍慢），
  禁止固定 sleep 猜测时序、禁止赌目录枚举顺序、禁止用 monotonic 绝对值
  做回拨算术（CI runner 是新开机的，uptime 可能只有几百秒）。
- **CI 红先读日志再动手**：连续两轮修同一族测试不绿，停止重试，把族
  隔离出主套件（对齐 webm 生命周期族先例），别在 PR 门禁里赌时序。
- 诊断类排查能本地复现就不派付费子代理；派子代理必须给齐已知排除项，
  避免重复劳动烧额度。

Run focused tests before `python -m pytest -q`. Set
`QT_QPA_PLATFORM=offscreen` in headless environments. A restricted macOS
sandbox may deny Unix socket creation; rerun QLocalServer tests with local IPC
permission rather than treating errno 1 as a product failure.

## Agent skills

### Issue tracker

Issues and specs use Local Markdown under `.scratch/<feature-slug>/`. See
`docs/agents/issue-tracker.md`.

### Triage labels

Use the five canonical local triage states. See
`docs/agents/triage-labels.md`.

### Domain docs

Use the single-context layout: root `CONTEXT.md` and system ADRs under
`docs/adr/`. See `docs/agents/domain.md`.

### Qt UI review

Use `.agents/skills/qt-ui-review/SKILL.md` when reviewing settings, menus,
overlays, QSS, accessibility, or cross-platform desktop presentation.

### Qt UI development

Use `.agents/skills/desktop-pet-ui-style/SKILL.md` when adding or materially
restyling settings, menus, dialogs, overlays, or desktop widgets.

### Work handoff

For unfinished multi-ticket work, read and refresh the feature's
`.scratch/<feature-slug>/HANDOFF.md` before ending or resuming work. Keep the
exact breakpoint there; see `docs/agents/handoff.md`.

## Context pointers

找文档先查 `docs/INDEX.md`（全文档入口索引：每条一句话 + 何时必读）；
新文档入场必须按其中的规则登记并互链。高频专项指针：

- Read `docs/ISSUE-111-WINDOWS-SESSION-END-FFMPEG-2026-09-12.md` when changing
  ffmpeg spawning (`webm_clip` reader/first-frame/meta/exe probes), warm
  scheduling, or anything that runs during Windows shutdown/logoff
  (`session_watcher`, `match_shutdown`, `AppShell._on_session_end`).
- Read `docs/ONEDIR_PACKAGING.md` when changing PyInstaller specs, bundled
  resources, or platform build scripts.
- Read `docs/PR-REPORT-FRAMESEQ-ALPHA-FLOOR-2026-10-16.md` when changing the
  frame-sequence encode grade or unblend chain
  (`pet/frameseq_provision.py`: `ENCODER_DESC` / `UNBLEND_MARK` / `unblend_v3` /
  `floor_faint_alpha`), the build-time material gate
  (`scripts/check_frameseq_bundle.py`, whose grade constants must stay
  byte-identical to the runtime ones), or when deciding whether frame-sequence
  material must be re-generated. Current grade is `unblend-white-v6`
  (**lossless**, 2026-10-20 起；v5/v3 are history — see
  `docs/PR-REPORT-ASSET-ARCH-LOSSLESS-2026-10-19.md` for the lossless switch and
  its bit-exact verification); v4 (hole restore) is suspended and is **not** a
  grade. The runtime grade string, the build gate, and the material on disk must
  all agree — a mismatch means the material is re-generated, never the constant.
- Read `docs/ONEDIR_PACKAGING.md` §「随包分发的第三方二进制」and
  `docs/PR-REPORT-GAME-FPS-2026-10-11.md` when touching the game-FPS chain
  (`pet/island/game_fps.py`, `pet/island/fps_monitor.py`, `pet/island/fps.py`), the bundled
  PresentMon backend under `resources/presentmon/` (Windows-only, x64-only,
  digests gated by `scripts/verify_presentmon.py` at build time; never installed
  as an MSI/service), or the `fps` member of `island_metrics` and the two
  process-level `game_fps_*` keys. Real frame readings are **not** verified on
  this machine: capture runs with **plain user permissions only** — the pet never
  self-elevates and runs no resident elevated helper. The only elevation is the
  user-clicked, one-time settings button (`pet/fps_permission.py`) that adds the
  current account (token SID) to Performance Log Users via one UAC prompt; it
  takes effect after re-logon. Until then, where the user is not in that
  group the segment shows the raw `access denied` reason
  from the capture backend and keeps no value (never a fake `0`). No ETW session
  or real frame reading has ever been exercised here — do not cite any measured
  FPS as verified.
- Read `docs/STABLE_BUILDS.md` when changing release/build workflows.
- Read `docs/CONTEXT-MENU-RESEARCH-AND-REFACTOR-2026-08-25.md` when changing
  context-menu structure, styling, interaction, or platform behavior.
- Read `docs/SETTINGS-CHANGE-GATES.md` before adding, moving, removing, or
  changing a persistent setting or its settings-page interaction.
- Read `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` before touching
  mixed-DPI cross-screen behaviour: `_window_frame` / `_frame_basis` is the one
  conversion basis (`global = origin + local * k`, physical on Windows, logical
  with `k = 1` on macOS), `_host_rects_in_frame` the one per-window rectangle
  formula, and mixed-DPI cross-screen is an **experimental switch, default off**
  (`allow_cross_screen_mixed_dpr`) that is only live while the switch is on, every
  screen has its own window, and every window's basis is trustworthy — anything
  missing falls back to "pets stay on the startup screen" plus one log line. It is
  **not verified on a real mixed-scaling dual-screen machine here**; the per-tick
  handover pass must evaluate each sprite exactly once (evaluating a straddling
  sprite twice hands it back and forth across the seam).
- 执行授权档位 `chat_agent_exec_trust_mode`（`confirm` 默认 / `always` 免确认）：完全
  授权只跳过那张确认卡片，预算/单槽/指纹账本/工作区围栏/身份重算/latch/审计链一律不变，
  免确认记录 `exec-trust.jsonl` 写失败必须回落弹卡（fail-closed）。**授权只认已经落盘的
  那一份**：`trust_active()` 走 `Config.persisted_get`（先落盘、后生效），写盘进行中/失败
  时运行态全程仍是 `confirm`；`reload` 对缺键与 `null` 一律收回 `confirm`。这份"已落盘"
  对授权键是**独立的已提交快照**（`_AUTHORIZATION_KEYS`），只由 `save()` 真正写出的
  `payload` 与 `reload()` 读到的 `raw` 更新——不复用编辑差异基线（`save()` 成功后基线被
  内存覆盖，会把别的进程已经改掉的旧授权复制回去）；主配置有未保存草稿时
  `SlotRoutedConfig.reload()` 跳过整份重读，但仍调
  `Config.refresh_persisted_authorization()` 单独刷新授权快照，撤权不被草稿挡住。
  **读不到就是没授权**：`reload()`/`refresh_persisted_authorization()` 撞锁或读到不可信
  内容时先 `Config._withdraw_persisted_authorization()`（已提交快照按 `confirm` 记，绝不
  留用上一次的 `always`）再返回 `False`；`AppShell._on_config_change_debounced` 因此**不推进**
  "已应用"签名、只补一次有界重试（同一个去抖定时器），`SlotRoutedConfig.reload()` 把这条
  结果交给 `publish_to_open_panels`（读取失败如实记警告，不当成发布成功）。reset 的授权快照
  在**主配置原子替换成功后立刻**更新，代次侧车失败也照样撤权（reset 仍如实报未完全完成）。
  `Config.set()` 会记下**显式提交键**（`_explicit_keys`）：合并时这些键即使等于编辑基线也要
  以本地提交值为准（成功落盘即清空），否则"用户点了开关、保存报成功、磁盘没变"；抽屉的授权
  行回显只读 `persisted_get`，不把入参当结果。**回滚不是提交**：保存失败后的回退走
  `Config.restore_without_intent()`（`SlotRoutedConfig` 同名方法连带还原路由层
  `_pending_main`/`_pending_slot`），按 `capture_write_intent()` 的快照只撤掉这次操作新加的
  写意图——用 `set()` 回滚会留下一条"要点名写授权键"的意图，下一次无关保存（哪怕只存人设）
  就把磁盘强覆盖回旧档位且没有确认框。执行器是
  **进程级**的，且**执行工作区在本次进程内固定**：装配过之后改工作区既不换实例、也不新建
  协调器（要换必须重启应用，设置页如实写"重启后生效"），latch 与恢复扫描都是进程级状态；
  助手「停止」只走协调器的**原子**入口 `cancel_turn(turn_uid, origin)`——同一把锁内先永久
  拒绝该回合的新提交、再登记该回合现有请求的取消意图，锁外才通知 broker/handle；它只作用于
  `(origin, turn_uid)`，**不**切换任何来源的当前回合（那一步会把别的窗口的回合一起作废）。
- Read `docs/PERSONA-PHRASES-PRESET-STORAGE-2026-09-08.md` before changing
  dialogue preset files (`pet/persona_presets/*.json`), phrase loading
  (`persona_phrases.py`), or expression-style semantics
  (`dialogue_mode`/`dialogue_phrases`).
- Read `docs/PR-MERGE-LESSONS-2026-09-12.md` before merging PRs: stacked-PR
  conflicts after squashing the parent, budget/red-line changes that only break
  when two PRs combine, and timing-test flake discipline (poll state with a wide
  budget instead of fixed sleeps).
- Read `docs/NETWORK-PROXY-AND-VPN-2026-09-22.md` when touching any networked
  feature (music lyrics, edge-tts voice, updater, balance, vision, chat) or when
  a report sounds like "X worked yesterday and now it doesn't": the Windows
  system proxy / VPN is a first-class suspect — it made lyric fetching 20-41s
  (all three sources timed out) on 2026-09-22, while jsdelivr update checks only
  work *through* the proxy. Lyric requests try direct first and fall back to the
  system proxy exactly once — only on a transport failure or HTTP 500/502/504,
  sharing `fetch_lyrics`' single deadline budget (`pet/music/lyric.py`:
  `_build_opener` / `_may_switch_to_proxy` / `_fallback_proxy` /
  `_attempt_timeout`; 404/429/503 and other definitive answers never switch
  routes, and neither does any response carrying `Retry-After`). The fallback
  only counts when the URL's own scheme (http/https) has a proxy that the system
  `proxy_bypass` list does not exempt — a `NO_PROXY`-only or other-scheme config
  is not a second route. Never log proxy addresses, credentials, or raw
  exception/URL text: route names, exception type, HTTP status and `Retry-After`
  only. Other features keep following the proxy.
- Treat `assets/characters/<id>/videos/` plus its manifest as one character
  package; preserve relative paths and case because packaged platforms differ.
  The manifest may declare `body_box` (`[x1, y1, x2, y2]` in source pixels,
  mirror-symmetrized): the stable body rect used as the placement/edge-clamp
  anchor (`pet/catalog.py character_body_box`); measure it at alpha≥128 to
  match the mask/visual edge, and omit it to fall back to full-canvas behavior.
- Character-pack deletion is **always deferred** and never depends on runtime
  liveness (2026-10-24 review rounds, Astra included: the old per-pack runtime marker
  `pack-in-use.json` plus `MovieLibrary`'s load/release wiring were removed — one path
  set shared by two libraries, an unlocked shared JSON, fs paths compared as strings,
  and a lock path that followed `PET_PACK_DIR` all let it answer "nobody is using
  this" while frames were being read; a *second* round then removed the remaining
  liveness gate, because the main process may start with `acquired=True, held=False`
  and the settings process would read a missing lock file as "no one is running" and
  `rmtree` live material). Current contract:
  `character_packs_page.delete_pack` **only** writes
  `characters_root/<id>/.delete-requested/<version>.json` and reports "已安排删除：
  下次启动后生效" (a marker write failure must be reported as a failure, never as
  "arranged"; repeated arranging is idempotent, `requested_at` is not rewritten).
  The **only** `rmtree` path is `pet/app.py::_cleanup_requested_pack_deletions`, called
  from `main()` right after `_setup_logging` and before `AppShell` — i.e. before the
  first character-pack read in the process (`MovieLibrary.__init__` →
  `catalog.character_pack_pending_dirs` / `resolve_character_video_dir` /
  `load_character_manifest`) — and it never runs anywhere else (the settings process
  does not even import `pet.app`). Instance-lock state is diagnostic only
  (`pack_runtime.in_use_reason`), never a deletion credential.
  Invariants that must not be weakened: the marker lives **outside** the pack
  directory (a half-failed `rmtree` has already eaten part of the pack, so an in-pack
  marker could be the very thing that got deleted); cleanup resolves root, marker and
  target with `resolve(strict=True)` and requires every one of them to stay inside the
  resolved root with the target being exactly the real `<root>/<id>/<version>` — a
  junction/symlink escape or an unresolvable path is refused *and the marker kept*
  (never treated as an orphan); a truly absent target (nothing at that path at all) is
  the only orphan case; the active pointer is tri-state (`active_state`: missing =
  not active, valid `use` = decide, unreadable/corrupt/non-dict/`use` with separators
  = **unknown**) and unknown blocks both arranging and cleanup; cleanup parses
  `list_requested`-style targets from the marker path only. `installed_packs` does not
  own the pending list — `character_packs_page.pending_deletions` enumerates markers
  independently, so a half-deleted residue (no `character.json`) still shows
  "已安排删除（残包）" and keeps a "取消删除" button. While marked, the pack refuses
  "使用这套" and `pack_download.install_part`. A leftover **in-pack**
  `.delete-requested.json` (unreleased old form) is never auto-handled: `delete_refusal`
  refuses and asks for manual removal. Lock-dir and cleanup seams are pinned in
  `tests/conftest.py::_isolate_main_process_lock`; keep
  `tests/test_pack_in_use_guard.py` green when touching deletion, markers or that lock.
- Action-sound priority (`pet/action_sound.py`) is resolved by one `decide`
  implementation; queued playback re-checks enabled/quiet/speech/music/click before
  emitting and returns its throttle reservation when blocked. The speech-busy
  provider is injected as `OverlayShell.on_audio_channel` from `AppShell`; never
  read `shell.app.voice_chime_service` (that object is the QApplication). Legacy /
  stream-capture topology has no sprite start seam and the switch is disabled
  there; keep the UI honest instead of leaving a live no-op switch.
