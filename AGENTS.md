# Engineering guide

Current status and evidence entry: `docs/CURRENT.md`. Read it before resuming release work; do not treat historical reports as current status.

## Project orchestration and model routing

These rules apply only when this project needs delegated or multi-agent work. Ordinary tasks do not require subagents. Explicit user instructions take precedence over every routing default.

- The main agent owns decomposition, judgment, integration, and machine acceptance. It may fix small defects directly or perform any task the user explicitly assigns to it.
- Default delegated execution: `kimi-code/k3.2-flash` at High effort for Harness/core engineering, complex fixes and UI. `低价ds/deepseek-v4.1-flash-1214` is for repetitive mechanical, fully spec-able work with machine-checkable acceptance (log extraction, metric aggregation and routine test batches). Small judgment-heavy work stays with the main agent or goes to K3.2 when an independent worker is useful.
- `低价gpt 6 3astra/gpt-6.3-astra-low` is an exception for small mechanical tasks or cost comparisons, not the default for lifecycle or architecture work.
- `gpt/gpt-6.2-sol` is for difficult, high-value execution or a lightweight second opinion. It is expensive: do not use it for bulk implementation or repeated review.
- `gpt/gpt-6.3-astra` is for architecture, deep tool/system review, and concentrated final review. Do not assign bulk Qt/UI construction to Astra High.
- Kimi models are used only when the user explicitly selects them. The user has selected K3.2 Flash as the default advanced implementation route over DS for Harness/core, high-value, complex or difficult work, and as the preferred route for UI/frontend work. Its observed speed, quality and quota cost make it suitable for these mainline tasks; do not route core engineering to DS merely to save Kimi quota. Keep repetitive mechanical batches on low-cost DS.
- Harness/backend independent review defaults to `gpt/gpt-6.3-astra`; concentrate it on completed batches instead of repeating it for every small iteration. Review real behavior, performance, recovery and product contracts. Do not adopt suggestions that merely add defensiveness or restrictions at the cost of usability; judge against the user's goals and the existing permission, credential and data boundaries. Give reviewers the question and evidence locations without the main agent's conclusions. Adjudicate conflicts by evidence, never by vote count.

### Dispatch and context discipline

- Delegate only work that is mechanical, clearly scoped, and independently verifiable. Keep batches small enough to review or reject independently.
- Each dispatch states: one-sentence goal; exact absolute-path scope; hard constraints and what must not change; current baseline and machine-checkable acceptance; required report format. Point to evidence on disk instead of pasting long logs.
- Default the subagent context limit to 500k. At that point, start a fresh session or compact; hand off exact recovery state, current diffs, evidence paths, and acceptance criteria.
- Capture long output to a file inside the repo's evidence area. Do not rely on truncated terminal output or an executor's self-report.
- For the recurring S3/S4 visual scenarios, resume the established K3.2 frontend reviewer for post-run acceptance instead of starting a fresh reviewer each time. It owns real browser launch, multi-phase motion, interaction, screenshots and visual findings. The main agent separately watches the live Harness run: source/binary identity, official model/channel, workspace, actual provider requests, compaction, tools, reviewers, recovery and terminal facts. Map each frontend finding to that runtime evidence and current source before assigning a cause to model behavior, context, tools, verification, provider, evaluation driver or host environment. Never use old logs to explain a new artifact or a ranking alone to choose a kernel change.
- Long design or implementation work must keep an on-disk baseline: the user's original quality goal, accepted source/screenshots and rejected evidence. Re-read it at every handoff and stage review, including for the main agent. Do not resume the same worker indefinitely while its task direction drifts. If repeated compaction or task switching weakens the baseline, stop and make a controlled clean handoff with the accepted source, final screenshots, original feedback and current defects instead of adding more instructions to an overloaded session.
- `dsh --profile headless "<task>"` is optional for large mechanical batches with a clear spec, not a default. After stopping a dispatch, check for orphaned node processes matching `*@deepseek-ai*dsh*headless*`; stopping the shell wrapper alone may leave them running.

### Acceptance gates

- Re-run machine checks and inspect the actual diff. Executor and reviewer self-reports do not count as acceptance; reviewers also produce false positives.
- Executor self-review is required but never replaces independent verification. Before committing, inspect untracked files belonging to the batch.
- Mechanical changes need focused real tests. Concurrency, lifecycle, recovery, and shared-state changes require independent static review plus real execution.
- Tests that merely sleep, mock away the lifecycle, or skip the real deliverable are defects in the verification itself. Derive rename/call-site test lists from symbol searches, not hand-picking.
- When a long pytest run ends without a summary, rerun verbosely and fix the first FAILED first. Check zombie pytest processes before bisecting.
- Keep status reports batched and meaningful. Completed tool calls are not stopping points while independent acceptance, rework, or recovery remains.

### Turn stopping conditions

Do not impose a low fixed request/turn/step cap or a 15–120 second fixed timeout as a normal turn's stop condition. Real agent sessions may require hundreds of model requests. Loop until the model finishes, the user cancels, or a real resource/safety boundary fires: context overflow and compaction, permission or tool timeout, output truncation, process termination, provider retry exhaustion, or an explicit user budget. Repeated tool calls are telemetry and model-visible warnings, not an automatic stop. Before changing a timeout or budget constant, audit the same class in Python and Rust, check the reference implementations under `D:/dsh-pet-4.5/research/upstream/`, and run real-model acceptance. Transport and idle backstops must be generous and explicit; they must not silently turn a healthy long turn into a failure.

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
flag) renders every pet as a `PetSprite` inside an `OverlayWindow`; multi-pet is in-process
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
deliberate cross-screen move (`_remember_sprite_screen`). User releases and
slingshots mark their flight explicitly: collision-induced `THROWN` may cross
physically but never changes the assignment. A hit does not revoke a user flight
already in progress. `_save_child_geometry`
writes the assignment together with ratios/facing/scale **only while the pet is on
its assigned screen**; a temporary host (switch off, or the assigned screen
unplugged) writes no geometry key at all, so neither the assignment nor the ratios
it recorded on its own screen are eaten — turning the switch back on and restarting
returns each pet to its own screen at its own position.

**Topology has one reader and three inputs (2026-12-09).** The only implementation is
`pet/overlay_settings_command.is_overlay_topology` (zero-Qt, so `pet --settings` can
import it without `pet.app`/`overlay_shell`); `pet/overlay_shell.is_overlay_topology`
only forwards. Verdict order: (1) `DSH_PET_PARENT_TOPOLOGY` — the *running* topology of
the parent that launched this settings subprocess, injected once by
`pet/services/settings_process._launch_settings_process` from
`runtime_topology_env_value()`; it records the parent's own snapshot rather than making
a second choice, and blank/absent means "the parent did not speak"; (2) explicit
`PET_RENDER_TOPOLOGY` (dev escape hatch); (3) the persistent `stream_capture_mode` key
in the main `config.json`, snapshotted once per process (T5). The parent statement comes
first because the settings subprocess edits the process running *now*: after the user
ticks capture mode but before a restart, the disk says legacy while the live main
process is still overlay, and following the disk would write the child-pet page's
non-per-slot keys into `config-slot-N.json` (the overlay main process reads those keys
only from the main config). Capture mode itself remains a restart-level switch to the legacy
single-window path, where the pet is a real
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
When collision separation would move an active probe pose (`probe_active`,
including partial-exposure transitions) outward past its projected-body exposure
target, the host's probe world clears the pose and clamps the current position
before applying the original accumulated separation. Position writes use the existing domain for
the sprite state: ordinary bounds for a resting sprite, and the throw corridor
for an already-`THROWN` sprite with a multi-rectangle domain. The solver, ordinary
pair debounce, and island geometry are unchanged. True-hit events still drive the
throw effect when the pose ended, including cancellation before position writeback.

`pet/multi_window_shared.py` is always on, but its members are now conditional:
the agent_link manager and proactive watcher exist only while their feature
module is active (see below); the process-wide fullscreen watcher is fan-out to
every window or sprite (under the overlay topology it is not started — the
overlay shell owns its own `FullscreenCursorWatcher`). The DSH bridge directory
has exactly one reader: `DshMonitor` (one `DirGlobTailer` + one polling thread;
parsed records feed both the signal dispatch and the pure 8-state converger in
`pet/agent_link/dsh_state.py`, with the DSH port probe folded into the same thread),
started by `AgentLinkManager.apply_config` only while `agent_link.dsh` is
enabled. Its **online verdict is three-legged** (2026-11, D2.3): port reachable
**or** desktop process running **or** the bridge directory was written within
`_BRIDGE_WRITE_FRESH_S` (180 s — longer than `dsh_state.APPROVAL_LATCH_TIMEOUT_S`
so the freshness window never revokes a latch the product still holds, shorter
than any "stale file" age). Ports are a *reference signal*, never a single veto:
`dsh --profile headless` mounts no HTTP server at all, so a port-only verdict
dropped every record of every CLI/headless user (`_on_parsed_record` returns
early when offline). Going offline still clears `_owner_files` and the writer
fan-out within ≤N seconds, while `_maybe_probe_dead_writers`' pid probe (≈60 s
cadence) recovers busy/pending state much earlier — two speeds, do not merge
them. The same freshness/`bridge/diagnostic` evidence decides the "bridge is not
installed" diagnosis (`_note_bridge_files`), so stale `dsh.jsonl` /
`dsh-pet-control-*.jsonl` from older installs no longer suppress it, and
`DirGlobTailer` pins writers that already wrote in this generation so a quiet
one cannot be pushed out of the mtime-top-64 candidate set. Every silent
verdict surfaces once per generation as `DshMonitor.bridge_trouble`
(`absent` / `no_events` / `offline_dropped`) or `bridge_profile_unregistered`,
which `AgentLinkManager` renders through `_dialogue` + `_show_link_bubble`
(profiles that exist but were never registered are **reported, never
auto-installed**). Read-side failures (`_note_read_error`) log one WARNING per
generation **per failure kind** — never `log.debug`, which `_setup_logging`'s
INFO level discards — and that covers all three silent branches: tail reads,
directory scans (`DirGlobTailer.on_scan_error`; a scan failure only means "no
new files discovered this round", the established tailers keep being read), and
semantic-layer parse failures.

**A latch that times out is named, not just released (2026-11-27, ST-2).**
`DshStateConverger.tick()` used to only move the folded state back to `working`,
which left the sticky card on screen until the next idle or a whole-agent offline
— the timeout and the card it invalidated were never connected.
`_WriterScope` now records the interaction identity of every request it latched
(kind + session + the `interaction_identity` field table; one bounded
list per writer and per latch kind, so a writer legally holding several requests
still names each of them) and `tick()` emits `("latch_expired", kind, session,
identities)` facts next to the state edge. `DshMonitor.dsh_latch_expired` carries
them to `AgentLinkManager._on_dsh_latch_expired`, which resolves through the
existing `_resolve_matching_interaction` — so writer A's timeout closes exactly
A's sticky card while writer B's pending/owner/alert and every new request stay
untouched. `dismiss_all_interactions()` stays reserved for a whole-agent
offline; a writer retirement keeps using its per-owner path. The event→kind,
identity-field and session rules live **once**, in
`pet/agent_link/interaction_identity.py`, because a second copy inside the
converger would name a card the manager's ledger could never match. Guard:
`tests/test_dsh_latch_timeout_sticky.py`.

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
signatures and semantics: this is not a new gate. The packaging side is **derived, not
hand-listed** (2026-11-29, old-debt #6): `scripts/packaging_datas.py` walks `pet/` once
— the roster comes from `module_manifest.discover`, the payload is "everything under
`pet/<dir>` except `.py`", plus each manifest's `bundled_data` roots — and the three
build scripts read its `--add-data` output line by line (Windows `;`+backslash, POSIX
`:`+slash; same helper, different `--platform`). No module-id list lives in a build
script any more: the three hand-written copies were three sources that could drift, and
a missing line is silent (onedir packs `.py` into PYZ, so a manifest absent from the
bundle just makes the static layer take over). The variant gate is not a second decision
either: declarations whose package sits in
`dynamic_hidden_imports.EXCLUDED_IN_NO_CHAT` are withheld from no-chat variants — the
same criterion the scripts use for `--exclude-module`, so "the package is excluded" and
"its declaration must not ship" cannot disagree. A no-chat bundle (`--exclude-module
pet.chat`) that still ships `pet/chat/module.toml` ends up with a PEP 420 namespace
package instead of a module, so `load_declared` refuses the declaration and the frozen
app cannot start at all (2026-10-24 build blocker; `module_manifest.module_present` is
the one criterion for "this module really exists", shared with
`pet/__main__._chat_available` which must not be fooled by that namespace spec).
`bundled_data` is how a module claims a data root **outside** its package directory
(today: `assistant` → `assets/skills`, which `harness_session` reads): the shape is
validated at load (repo-relative, POSIX separators, no `..`, no absolute path) while
existence stays a build-time warning, because a clean clone legitimately lacks
`assets/*` and failing there would stop the app from starting. PyInstaller's generated
`.spec` stays a byproduct in the repo root (`*.spec` is gitignored) and no build reads it:
patching one never reaches a build (2026-11-24 model_catalog incident: guard green, product
still missing the file). Do **not** "fix" that with `--specpath` — PyInstaller 6.x resolves
relative `--add-data` sources against the **spec's directory**, not the cwd (measured:
`--specpath out/spec` + `--add-data "data:data"` →
`ERROR: Unable to find '…/out/spec/data'`), so relocating the spec would require
absolutizing every data source and a real build to verify.
`tests/test_module_manifest.py` guards the schema, the static reconciliation, the frozen
entry check, the derivation itself (missing manifest / drift / no-chat / three-platform
layout) and the three build scripts' wiring.
Deliberately **not** a plugin
surface: no external/plugin search path, permissions wait for agent v2.

**All 17 built-in modules now declare (4.5.0 batch follow-up).** `DECLARED_FEATURES`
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
`pet/vision.py` with an empty package. Both directions are pinned by machine in
`tests/test_module_manifest.py`: `DECLARATION_ONLY` (the six ids above) is reconciled
against the declaration directories actually on disk
(`test_the_declaration_only_roster_matches_the_disk`) — a new manifest-only directory
goes red until it is named there, and a listed one that grows an `__init__.py` goes
red too; every `entry` is held to a real module that resolves outside its own
declaration directory
(`test_every_declared_entry_resolves_to_the_module_that_implements_it`); and
`pet.vision` stays on `vision.py`
(`test_single_file_module_is_not_shadowed_by_its_declaration_dir`). When adding a
module, put the manifest in the package that owns it and make `id` equal that
directory name.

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
- Decision surfaces (`pet/assistant/decision_dock.py`) never solve a narrow window
  by squeezing cards: `DecisionDock` gives every card its natural `sizeHint` and
  scrolls **inside** the dock, capped by `decision_budget(page_height,
  composer_height)` (i.e. `page − composer − MIN_MESSAGE_AREA`), read live through
  `set_budget_provider`, never a hardcoded window tier. An empty dock still takes
  zero height, a single card that fits grows no scrollbar, and
  `mount`/`unmount` re-fit synchronously (`invalidate()` then `activate()`, own
  layout **and** parent layout) because readers measure geometry right after a
  mount. `setMaximumHeight` alone is not a fix — it clips cards.
- Harness question options are responsive (`pet/chat/question_card.py`
  `_relayout_options`): one right-end row while the row fits, otherwise the same
  buttons reflow into full-width stacked rows with `stacked=true` (same look as the
  old `ask` card). Never elide or shrink the font; the option text and the
  "default answer is the only primary" rule are unchanged. Since 2026-11-22 a
  stacked option also **wraps**: the button text is broken into lines with
  `QTextLayout` (`wrapped_lines`), the button grows to fit them (`setFixedHeight`
  from the font metrics plus `STACKED_PAD_*`, which the test reads back from the
  qss rule), and the original sentence is kept in the `optionText` property — so
  `option_labels()` still returns the option verbatim and the tooltip is a spare
  outlet, not the only one. Wrapping a button means rewriting its `text()` with
  `\n`; anything that needs the original reads `optionText`.
- The 「还有 N 项待处理」 switcher is **one 24 px line of light text**
  (`decision_dock.SwitcherRow`, own object name, self-drawn `Chevron`), not an
  `action_button`: switching only changes what is shown, so it must not inherit the
  28 px framed action look. The dock, its holders, the scroll area **and its
  viewport** are all transparent with `border: none`
  (`QScrollArea#assistant-decision-dock-scroll` in `assistant_styles.qss`) — only
  the cards themselves are solid, otherwise a second frame and a white band appear
  outside the card.
- `action_button(danger=True)` is for **permanent** destruction only. Today that is
  `session_delete_confirm` (session file + sidecars, no recycle bin); refuse/stop/
  cancel stay secondary.
- Autonomy (2026-11-21 "autonomous, fully open, never blocking"): the shared
  `COMMUNICATION_CONTEXT` authorises finishing the reversible reading, saying which
  one it took, continuing on the tool's declared default when nobody answers, keeping
  steps in `plan.update`, and remembering stated preferences with `memory.remember`.
  It uses native file tools when they suffice, prohibits interpreter retries
  after denial, and summarizes untrusted instructions and markers unless the
  user explicitly asks for a quote. It also guides uniquely anchored edits,
  targeted readback, and removal of superseded requirements from deliverables.
  Keep its ≤650-char budget and section order (`SAFETY_HEAD` before `COMMUNICATION_HEAD`).
- Once Harness binds a config root or a completed migration receipt exists,
  `memory.remember` must not fall back to `memory.json`. New connections reuse
  `memory_migration.run_import`; the store's batch keys make unchanged sources
  a replay, not a second write.
- A missing verification criterion is a fact, not the user's homework: never tell
  them to "declare a verification command in the submission" (the payload is built
  by the product) and never point at a settings entry that teaches it. The honest
  engine terminal code remains `delivered_unverified` (internal state text `已答复。`),
  and in the formal K32 turn block (`k32_ui`) the status label stays silent/hidden for
  unverified delivery (answer body only, never faked as `completed`); never show protocol
  phrases like 「未独立核验」 on the UI or push verification onto the user. `HARNESS_VERIFY_NONE`
  may say what was and was not checked, but must not claim independent verification.
- Harness plan mode has no `submit_plan` tool: the instruction comes from
  `plan_mode.harness_instruction(...)` (real `plan.update`, plan card forms at turn
  end) and is injected through `harness_context.build(plan_mode_text=...)`. The
  legacy `_INSTRUCTIONS` text keeps `submit_plan` verbatim; the execution-phase
  segment now says "verify it yourself first, escalate only when it changes
  authorisation or is irreversible". Gates are untouched.
- A declared `defaultAnswer` turns the question card's secondary action into
  「按默认继续」: it answers through the existing `answered` → `question.respond`
  path (a real user choice, never a pretend timeout). Without a default the button
  stays 「先不回答」 and its tooltip states the deadline honestly. The visible state
  row stays empty during a Harness question (that cell is narrow and wraps), the
  preset and deadline live on the card and in the row's tooltip.
- The decision dock shows **one live card at a time**: `expanded_key()` follows
  `SLOT_ORDER` (approval → harness-question → ask → write-confirm), the other live
  slots are folded behind a single `SWITCHER_OBJECT` row (`还有 N 项待处理 · 点这里
  切到「…」`), and concluded evidence cards neither count nor take the slot. Folding
  is display-only: `keys_with_content()` keeps its "present" meaning (a mounted
  card, folded or not), nothing is unmounted, answered, denied or closed, and
  `panel.has_write_confirm()` / the empty-state decision read presence, never
  visibility. Dropping the expanded card promotes the next live one; an empty dock
  is zero height again.

- The highest execution tier is **「完全开放」** and writes `chat_agent_write_trust_mode
  = always` in the *same* `save_local_values` call that writes the exec trust, so
  "reads and writes are not asked one by one" is one promise, not two. Lower tiers
  do not touch that key. Never claim "sensitive targets still ask" — credential and
  system-sensitive roots are hard boundaries that are refused outright.
- `pet/assistant/theme.py::motion_ms` / `system_animations_enabled()` are the single
  platform reduce-motion verdict. The original consumers are
  `panel._sync_spin_timer`, `cards.StepBar._sync_pulse`, and `motion.fade_in`.
  The 2026-12 impression-workbench reset uses `impression.ImpressionClock`: one
  GUI-thread clock per panel starts only for a real state change, paints a local
  QPainter light lift for 720 ms, then stops at a deterministic static frame.
  Idle surfaces have no ambient animation. Reduced motion keeps the same state
  immediately without starting the clock. Page, session library and activity-dock
  transitions reuse the 120 ms opacity-only seam; there are no height/geometry
  animations and no persistent QGraphicsEffect.
- Under `offscreen` all three `UIEffect` probes are `False`, so CI only ever
  exercises the `motion_ms() == 0` path. A test that needs motion pins it with
  `monkeypatch.setattr(theme, "system_animations_enabled", lambda: True)`; the
  zero path is asserted separately (`tests/test_assistant_motion.py` and
  `tests/test_assistant_impression.py`), and never treat offscreen's "no" as
  a product conclusion. The real verdict is read with
  `scripts/probe_reduce_motion.py` on a `windows` platform. **Do not claim
  "system reduce-motion is wired up"** on the strength of the offscreen run alone:
  the OS combo/menu/tooltip switches must be flipped both ways and the thought
  clock must be observed stopping and restarting in fresh Windows-QPA processes.

## Structural line budgets (4.5.0 C line)

The legacy/capture window has its own **one-way-down** guard,
`tests/test_architecture.py::test_window_py_line_budget`. Old-debt adjudication #8
moved clip switching, fallback/retry, restart, and decode fan-out registration
and teardown to `pet/window_playback.py`. `PetWindow` still owns Qt objects and
sequences behavior, including frame delivery, hide/close, and animation chaining.
Window size fell from **4643 to 4220** lines and the budget from **4671 to 4270**
(**50 lines** of headroom). Keep new playback lifecycle logic in its owning module.

The skeleton files below carry a **one-way-down** line budget in
`tests/test_architecture.py::test_c_line_structural_line_budgets`:

| file | budget | where new responsibilities belong |
|---|---:|---|
| `pet/agent_link/__init__.py` | 5799 | 2026-11-29（旧债裁定 #8）：摄入去重的事件身份与有界账本迁入 `pet/agent_link/event_delivery.py`。包入口重导出同一个 `EventIdentityLedger`，监视器仍负责代次清理及去重后的分派顺序。DSH 状态收敛与锁存规则继续归 `dsh_state.py`，交互身份规则继续归 `interaction_identity.py`。实测 **5847 → 5749**（余量 **50**），此预算只下调。 |
| `pet/app.py` | 2754 | `pet/services/` or `pet/tray.py`; F2: measured 2694, margin 60 |
| `pet/modern_settings_dialog.py` | 2671 | `pet/settings_domains/` or the owning settings module. 2026-10-31 issue #367 puts the save one-liner in `settings_pet_controls.write_bubble_click_through`; the same day issue #400 moved the island-icon row into `pet/settings_domains/island_icon.py` (`IslandIconSelect` keeps an unlisted config value instead of overwriting it with `auto`) ⇒ `wc -l` measured **2678 / 2690 (margin 12)**, budget unchanged. 2026-11-10 R5 采纳（PR #427 的「设置窗凭据状态延迟读」按本树结构重做）：对话框侧只加了 1 行 import 改动 + `build_deferred_page` 调用 + `showEvent` 里 3 行补读钩子，延迟逻辑本身住在 `pet/voice/chime_settings.py`（owning module）⇒ `wc -l` measured **2684 / 2690 (margin 6)**, budget unchanged。2026-11-27 C 线第三刀（终版稳定状态，兑现「余量 0 是刻意留的信号」）：`_rebuild_domain_navigation` 里「桌宠」域（显示与音乐 / 动作与碰撞 / 角色与素材三张页内标签，含 `music_*` / `collision_*` / `foobar_*` 的 claim 与 `settings_music` 的行构建器）与「菜单」域（菜单编排 / 快捷启动 / 外观，含 `context_menu_layout` / `quick_launch_apps` / `menu_*` / `egg_*` 的 claim）**原地**换成各一行委派，实现在 `pet/settings_domains/deskpet.py`（101 行）与 `pet/settings_domains/menu.py`（84 行）——两块只依赖骨架传进来的 `claim` / `claim_prefix` / `page_content` 闭包与宿主公开属性，不读 `old_pages`、不碰侧栏/页面栈/搜索索引/写盘，认领顺序逐字未动，故「待分类（开发期）」成员、页面栈顺序与写盘 CAS（`_write_config` 的 reload → set → save）全不变 ⇒ `wc -l` 实测 **2621**，预算按「实测 + 50 行余量」**下调 2694 → 2671（余量 50）**；守卫 `tests/test_settings_domain_split.py`。 |
| `pet/overlay_shell.py` | 6782 | `pet/screen_host/` (hosts/geometry) or the owning presentation module. 2026-10-30 raised 6784 → 6792 for the idle-FPS seam (1 import + 7 lines: governor creation, single post-advance hook slot, chained `_user_input_cb`, one exit step); the governor itself lives in `pet/overlay_idle_fps.py`. 2026-10-31 **lowered 6792 → 6782** (first time this file got thinner): `class _LinkAnimChain` moved to `pet/overlay_link_chain.py` (−39), +1 import, +9 for the `priority` keyword on `request_link_anim` (single pending slot: a queued salient state is not overwritten by a lower tier), +3 for clearing it on play/idle ⇒ net −26, `wc -l` measured **6766**; budget = 6766 + 16 lines of breathing room. 2026-10-31 issue #367 added 4 bubble-injection call sites + 1 import while the 16-line helper moved to `pet/bubble_click_through.py`: measured **6777 / 6782 (margin 5)**, budget unchanged |
| `pet/chat/widgets.py` | 2803 | Shared session behavior belongs in `pet/chat/session_controller.py`; shared Qt projection and lifecycle hooks belong in `pet/chat/window_base.py`. Other chat responsibilities stay in their owning modules (activity, attachments, screen access, etc.). 2026-11-14 D4.5-C2：「清空当前会话」补二次确认按规则**先拆**——那张框与文案进 `pet/chat/clear_confirm.py`（两台窗共用唯一一份），骨架只留 3 行钩子 + 4 行理由 ⇒ `wc -l` 实测 **2793**，预算 = 2793 + 10 行呼吸 = **2803** |
| `pet/assistant/panel.py` | 8102 | `pet/assistant/` responsibility modules (`search_ui`, `jobs_ui`, `plan_*`, `write_confirm`, …). 2026-10-31 4.5.0 收口首次钉入：`wc -l` 实测 **8113**（job 回调弱引用化 + memory 参数改名后），预算 = 8106 + 10 行呼吸 = 8116；此前因接线仍在进行而刻意无守卫。**这两个数不同源（2026-12-02 校注，两侧都保留）**：**8113 是当日 `wc -l` 实测**，**8106 是预算计基**——按「实测 + 10 行呼吸」这条规则推出来的基线，不是第二次实测。所以 8116 这一档对 8113 的**真实余量只有 3 行**，不是名字上那 10 行；下一轮按实测重新校准（8124 / 8133 那一轮）就把这 7 行差额吃掉了。引用时别拿 8106 当实测行数，也别用 8113 去反算余量。同日末轮 `_reveal_message` 委派到新模块 `pet/assistant/reveal.py`（`MessageReveal` 记下目标后跟滚动条的 `rangeChanged` 反复重算），面板 **−3** ⇒ `wc -l` 实测 **8110**（余量 6），预算不动。2026-11-01 UI 结构回接（ops5.5 评审：常驻侧栏回接、撤整页历史）把侧栏那块表面与几何搬进新模块 `pet/assistant/sidebar.py`，同时删掉 `_build_history_page` / 三个顶栏入口 / 更多菜单里的两条 action ⇒ `wc -l` 实测 **7988**（余量 128），预算仍不动。2026-11-10 R2-Wiring：Harness 引擎接线按规则先拆职责，整条约 300 行进新模块 `pet/assistant/harness_lane.py`（协作对象，面板只留四行钩子：发送/停止/插话/释放）；钩子之后 `wc -l` 实测 **8124**，预算按「实测 + 10 行呼吸」校准为 **8133**；同日第二轮又加了两行钩子（恢复卡别名 + 审批/继续接线），`wc -l` 实测 **8132**；第三轮（Harness 会话侧栏 / 关窗 detach / 迁移入口）同样先拆职责——索引与读回进 `harness_sessions.py`、迁移入口进 `harness_import.py`，面板只留钩子，实测 **8144**，预算校准为 **8154**（余量 10）。为什么不能只调一次 `ensureWidgetVisible`：一次会话的布局会结算两步，第一步算出来的位置看着正确、第二步（气泡按新宽度重算高度）之后命中格已掉到视口上沿之外，推迟一次同样踩在第一步上；守卫 `tests/test_assistant_reveal.py` 自己触发第二次结算，不依赖"这次刚好结算两步"的巧合。2026-11-10 R2-Final：旧数据迁移有了面板内入口（侧栏第三条 → 整页 `PAGE_MIGRATION`），正文/进度/结果/拒绝项全部拆进新模块 `pet/assistant/migrate_ui.py`，骨架只留页常量、建页、懒建分支、`open_migration` 与一行侧栏接线 ⇒ `wc -l` 实测 **8173**（+29），预算按「实测 + 10 行呼吸」校准为 **8183**。同一批里「面板自己起的 Harness 服务可以为导入先停」这条门禁也只占那一个`MigrationSurface(...)` 钩子的三行关键字参数，没有第二种服务判据。2026-11-11 D3.3（助手 UI 高价值改进 7 项）同样先拆职责：状态行那枚「重试」的控件、措辞接线与行内对齐全部进新模块 `pet/assistant/state_row.py`，面板只留一行钩子（import + `attach_state_action` + `_set_state` 里的 `sync`）与文件卡的宿主标志 2 行；`header_title()` 的规则改写（只写用户起的会话名，不再复述用户首句）与理由 3 行；迁移入口从侧栏搬进设置页高级一层（`settings.AssistantSettingsDrawer.migration_requested`），面板接线 +2 / 撤侧栏那条 −1。改动后 `wc -l` 实测 **8186**（+13），预算按同一条规则「实测 + 10 行呼吸」校准为 **8196**。这 13 行全是钩子与理由，没有一行新逻辑。2026-11-12 R3（附件进工作区 + 账本/清场 + 重试按账本解析 + 验证档三态）：复制/校验/去重/预算/收回全部进新模块 `pet/assistant/harness_attachments.py`，Harness 分支的记账/清场/重试改由协作对象 `harness_lane.py` 调面板既有钩子完成，面板只多一个关键字（把按下发送那一刻的 附件快照交给接线层）⇒ `wc -l` 实测 **8188**（+2），预算 8196 不动。2026-11-14 D4.5-A8（终态"没有人判过"要挂一条持久问题行）只加了 1 个问题键（3 行理由 + 1 行常量）⇒ `wc -l` 实测 **8192 / 8196（余量 4）**，预算不动。2026-11-14 D4.5-A11（附件生命周期 + provenance）把面板顶到 **8258 / 8196（超 62 行）**——结构闸门红了。修法不是调预算：① 会话/对话删掉后的清理编排进新模块 `pet/assistant/attachment_lifecycle.py`（吞异常、失败挂问题行、释放字节的人话），面板只留调用与结果；② 状态行下那条**提示行**（控件 + 两条规则：普通提示 5 秒 / 问题行常显、一行多条独立事实 + 键表）整体进新模块 `pet/assistant/problem_notice.py` 的 `ProblemNoticeMixin`，面板以 mixin 拿到**同一份方法名**（调用点一字未改）；键表随之下移，`harness_lane` 的两个延迟导入改从那里取。`wc -l` 实测 **8067**（余量 129），预算 8196 不动；守卫 `tests/test_assistant_problem_notice.py`（最小宿主直接测那两条规则 + 断言面板用的是这一份实现）与 `tests/test_assistant_attachment_lifecycle.py`。2026-11-16 W13-MODE（运行模式位）：输入区那枚 28px chip 与它的本地弹层全部住在新模块 `pet/assistant/mode_chip.py`（`ModeChipMixin`），面板只留 4 行钩子（import + 类基 + `_build_mode_chip` 一行 + `refresh_status` 一行）与 1 行设置页「去输入框改」的信号接线 ⇒ `wc -l` 实测 **8196 / 8196（余量 0）**，预算按同一条规则（实测 + 10 行呼吸）**本该**抬到 8206，但本轮**刻意不抬**：余量归零这件事本身是下一个人必须看到的信号。**下一次动这个文件必须先拆职责**（候选：`refresh_status` 里那串能力事实 → `pet/assistant/status_facts.py`），不要指望还有余量。2026-11-17 H0-W62（就是按上一条执行的）：能力事实与细头工作区那一格的「显示什么 / 何时藏 / 路径行多宽」整体进新模块 `pet/assistant/status_facts.py`（零 Qt 纯函数 + 两个 dataclass + 两个鸭子类型写入器 `apply_to` / `apply_exec_badge`；`turn` 在函数内 import，不破坏启动第二刀的懒加载边界），面板只留钩子（import `:102`、`refresh_status` `:2052`/`:2058`、`_sync_workspace_row` `:3468`），`_sync_exec_trust_badge` 方法随之删除、徽标判定改由 `StatusLine.exec_badge` 一次给出 ⇒ `wc -l` 实测 **8150 / 8196（余量 46，比 8194 少 44 行）**，预算不动；守卫 `tests/test_assistant_status_facts.py`（三开关八种组合 / 模型空着 / 长文案不被截断 / 路径宽度封顶 / 两个写入器）；2026-11-21 决策面窄窗复核：`panel.py` 只多了三处钩子（`DecisionDock` 建坞时装预算读数、`resizeEvent` 里 `refresh_height`、一个 3 行方法），`wc -l` 实测 **8183 / 8196（余量 13）**，预算不动——再往这个文件加决策面逻辑就该先拆模块。2026-11-18 H0-W63（设置搬回页内）：按用户口径「不许再额外弹窗，一切都在肥鱼助手这一页里」把六页从独立窗口搬进 `PAGE_SETTINGS`——页内宿主与左侧竖排分类进新模块 `pet/assistant/settings_host.py`（`SettingsHost`，分类 4 组 7 项、导航 152px、当前项三重标记），面板只留薄钩子（建宿主、`bind_footer`、`_apply_axis` 把内容轴推给宿主）⇒ `wc -l` 实测 **8169 / 8196（余量 27）**，预算不动；同时删掉 `settings.py` 里那颗指向 `ai_settings_entry.open_window` 的「打开」按钮，`open_window` 在生产调用点归零（全仓只剩 2 处文档字符串）。守卫：`tests/test_assistant_six_page_style.py` 与 `settings.py` 侧的「点设置后 `open_window` 零调用」用例。2026-11-18 W66（d33 UI 剩余四条，台账 §B）：运行中点关闭的二次确认按用户红线**不弹窗**——整条判定（问一句 / 停并关闭 / 问不到人就只隐藏）进新模块 `pet/assistant/close_confirm.py`（`CloseConfirmStrip` 继承 `inline_surface.InlineConfirmStrip`，挂在主区页栈**之外**所以换页也看得见），面板只留一行 `close_window(self, event, PREPARE_CLOSED)`；会话行 `×`/`···` 改**常显**（`chrome.rail_actions_shown` 是画与点共用的唯一判据，相对时间与完整标题搬进 `chrome.rail_row_tip` 的悬停提示）；状态行的宽度算术进 `state_row.hug_text`（文字只占自己的宽度、余量给弹性，重试因此紧跟文字：940/1200 两档 461/555 → **8px**），长失败原因仍**整行**换行；空态建议尾部那枚 `Chevron` 换成「试试」标签 ⇒ `wc -l` 实测 **8189 / 8196（余量 7）**，预算不动。2026-11-18 W69-F3（最后两处模态，用户口径「一切都在这一页里」）：会话删除的确认框整条职责进新模块 `pet/assistant/session_delete_confirm.py`（`InlineConfirmStrip` 页内确认条，挂在主区**页栈之外**、紧跟关窗确认条，换页也看得见），面板只留钩子（import 一行、attach 一行、`_confirm_delete_session` 委派一行、`_deletable_session` / `_delete_session_now` 两个 def——摆条那一次什么都不删，条上点「删除」才走真删）；`QMessageBox` 与那段只给它用的样式表一起删掉（死规则不留）⇒ `wc -l` 实测 **8192 / 8196（余量 4）**，预算不动；守卫 `tests/test_assistant_no_modal_surfaces.py` 的 `_FROZEN_MODALS` 随之**清空**，断言改成「全仓 `pet/assistant/` 零 `QMessageBox` / 阻塞 `QDialog.exec()`（`QFileDialog` 除外）」。2026-11-18 W70（关窗**先问后收口**，真缺陷）：`closeEvent` 原先一进门就把三件做过就回不去的事做完（收危险命令卡 / 把队列搬回输入区 / **把在途的附件取材作废**），之后才去看要不要问一句 ⇒ 用户在等附件时点关闭、屏上摆着页内确认条「不关」，那一句其实已经被判死（点「不关」窗口还在、话再也发不出去）。现在整条编排**整条搬进** `pet/assistant/close_confirm.py::close_window`（`asks` 只摆条、零副作用；`settle` 才做那三件事；`finish_busy_close` 落「确认过 → `_release()`+放行 / 问不到人 → 只隐藏+放行」；Harness「关窗继续跑」仍是更早的一条策略，`lane.on_close()` 返回 True 就照旧收口+放行、不问），面板 `closeEvent` 只剩一行委派 + 3 行理由 ⇒ `wc -l` 实测 **8191 / 8196（余量 5）**，预算不动（**动手前**实测 8195 / 8196、余量只剩 1：本批把关闭编排整条搬走，反而多出 4 行余量；上表上一轮记的 8192 是漂移前的旧值，同 2026-11-14 那条校正的口径）；`_release()` 另加一条护栏：在途附件取材的等待方正压在同一层事件循环里时**不销毁**（那一刻 `release_window_when_idle` 会当场 `deleteLater`，等待方回来还要碰这个面板），销毁交给既有的「隐藏后延迟释放」（`_settle_prepare_release`）。守卫 `tests/test_assistant_close_confirm_prepare_barrier.py`（`threading.Event` + 排队信号两道屏障，不猜时序：关窗没答不取消取材 / 「不关」与 `Esc` 之后解析放行且**恰好派发一次** / 真点「停并关闭」后零派发、正文与附件以草稿留在同一会话的盘上、迟到结果不投），两条旧关窗用例改成**真的点**「停并关闭」（`tests/test_assistant_p0_attachment_async.py::test_closing_the_window_while_preparing_drops_the_turn`、`tests/test_assistant_prepare_session_binding.py::test_closing_the_window_while_preparing_keeps_the_input_as_the_draft`），断言一条没弱化、没有 skip。 |

> **2026-11-14 校正（D4.5-C2 台账复核时发现）**：`pet/modern_settings_dialog.py` 的常量当时是 **2694**（B2/A10 的「DSH 外部对话」入口 +4 行后按「实测 + 呼吸」校准），`wc -l` 实测同为 **2694** ⇒ **余量 0**；那次校正前表里的 2690 是旧值。**2026-11-27 已按那条要求兑现**：「桌宠」与「菜单」两个域装配整块搬进 `pet/settings_domains/deskpet.py` / `menu.py`（骨架各留一行原地委派），`wc -l` 实测 **2621 / 2671（余量 50）**，预算随之下调——余量归零不再是一个被继承的状态，也不该再被重新制造出来。另两处行号漂移同批记下：`screen_host/geometry._frame_basis` 的 `_host_rects_in_frame` 实测在 `:221`（旧记载 `:216`，相关台账条目未改，只在此处记正确值）。

Harness history paging (2026-11-19): keep the bounded reads in
`pet/assistant/harness_sessions.py` and the in-page control and scroll anchor in
`pet/assistant/harness_history_ui.py`. `panel.py` adds only five lines of wiring
(8135 / 8196); switching conversations clears the page before any late result can render.

Task records use the existing `TaskLogDrawer` only. `harness_records.py` reads
without fetching blobs or writing records. `harness_sessions.canonical_event_page`
uses the engine's backwards lineage cursor, not branch-local attach positions.
`harness_record_fold.py` accumulates bounded facts per turn, including across
interleaved turns. The newest terminal and newest result per operation win;
operation detail overflow is labelled, and no raw page is kept for the next fetch.
`task_records_ui.py` selects from the full Harness index and serializes cancellable
reads. Earlier/later controls revisit loaded row windows without another fetch;
the window limits widgets, not the number of records that can be visited.
A page of events without displayable tasks can still have an earlier cursor.
The visible selection listens before reading and drops stale rows on authority
changes. Live subscriptions are borrowed; temporary no-display subscriptions are
released by receipt when the selection retires. `harness_connection.py` acquires
cold connections and probes kept connections off-thread; the lane publishes the
shared assistant on the GUI thread. Only engine-off reads the legacy strict-owner
daily audit; reopening or applying an engine change rechecks that mode.

**(a) 正文检索现在会合并 Harness 转录（2026-12-02）**：`harness_search.SearchSource` 由
`panel._session_searcher_for_use` 以 `extra_provider=` 注入，只在引擎不是 `ENGINE_OFF` 时挂上。
读侧与历史视图共用同一份折叠规则（事件类别 `user_intent` / `model_message`）、同一条 blob
路径 `blobs/sha256/<前两位>/<digest>`，并纳入既有的 LRU 与取消（复用 `session_search` 的
`MAX_SCAN_SESSIONS` / `_check_cancel`，不另造一份）。**跳转能力与它的限制要一起说**：一条命中
靠 `SearchHit.message_id` 走 `harness_sessions.open_transcript(..., message_id=...)` →
`harness_search.anchor_window()` 现算出一个**以那一轮为锚的有界页**
（`max(RECENT_HISTORY_EVENTS = 200, OLDER_HISTORY_EVENTS = 64)` 个事件）再 `fetch_range` 定位到
气泡；所以**不能拿常规 200 事件窗口当「全库有界」的信用**——单轮历史超过单页上限时
`anchor_window` 直接抛「这轮历史超过单页上限，无法定位这条消息」，消息已不在当前历史里则抛
「这条消息已不在当前会话历史中」。两句都是给用户看的实话，不是静默退回首屏。

**(b) 「每行都走 `Config.set + save`」有一个明确例外**：MCP 的**每服务**配置
（serverId / 标签 / 传输 / 启停 / 工具过滤 / `limits`）写在 `mcp.json`，不经过 `Config.set`——
那一行改的是另一份文件、另一条写盘路径。别按「所有设置行同一套写盘」去推断它的 CAS、
reload 与回执。

**MCP 超时的现行事实（2026-12-02）**：合法区间是 **0.1–120 秒（100–120 000 整数毫秒）**，
产品侧唯一来源是 `mcp_settings.TIMEOUT_RANGE_MS`，与引擎
`MCP_MIN_TIMEOUT_MS..=MCP_MAX_TIMEOUT_MS` 同源；设置页的输入区间、写盘前的校验、旧盘读回时
的提示三处都从它算出来，不许另抄一份字面量。盘上越界或浮点旧值（`100.75`、`120000.0`、
`null`、字符串）的行为是**只读显示 + 行内提示 + 显式「回到默认」**：`_refill_timeout` 把盘上
那一串照实摆出来（不夹到边界、不按小数位改写），`timeout_notice` 在那**一行**的说明位下面点名
哪一台、现在多少、为什么读不进去，`reset_button` 只在有话要说时才出现；**不会静默改写**——
要改由用户自己来。设置侧的「测试连接」与对话共用**唯一**二进制解析
`harness_client/locate.locate_pet_harness()`（`mcp_settings.engine_binary()` 只是它的取用口），
没有第二份判断。

Settings simplification A removes the settings-to-mode shortcut wiring (8134 / 8196). B keeps that budget: settings categories and disclosure live in the settings modules, not in `panel.py`. The settings scope selector writes both existing execution keys immediately; the input-area mode selector still provides the read-only mode. Settings C moves presentation into `settings_host.py`, `settings_visual.py`, and scoped `settings_visual.qss` (packaged only in the chat build); `tests/test_assistant_settings_visual_spec.py` and `scripts/render_assistant_ui.py` exercise the real panel. The in-panel workspace editor commits its existing transaction on editing completion without reloading the model draft. **2026-11-21 (settings rebuild B3): the legacy drawer draft is gone.** Every row on `高级` writes immediately through the existing `Config.set` + save path; the footer `保存`/`撤销改动`, the draft registry (`stash_draft`/`take_draft`/`_UNSETTLED_DRAFTS`/`FORM_KEYS`) and the「更多」collapsed layer are deleted, so `activate()`/`sync_pending()`/`stash_pending()`/`is_dirty()`/`use_inline_layout()` survive as documented compatibility seams for `panel.py`/`settings_host.py` (dirty is always False; B7 kept them instead of removing the call sites — each docstring names its one caller). **2026-11-24: the model document no longer has an explicit `保存` either.** Kimi Code 2.6.0 has no save control anywhere in its settings surface (grep for `settings.save` / `"保存"` / `完成` / `apply` over the whole settings component returns 0), and the user asked for the same semantics here. Every model-document edit (默认模型 / 加删模型 / 断开与切换连接 / 服务商预设 / 接口地址 / 接口格式 / 上下文窗口覆盖 / 发现到新模型) now writes immediately through the one existing CAS path — `ai_settings._persist_document` → `ai_settings_writer.ModelWriteController`, serialized so a second edit is queued behind the first receipt rather than written concurrently, each write comparing against the controller's persisted document baseline (what the disk last said), never against an older draft. The controller and its `settings_connection_lease` survive the settings window and panel so closing the UI cannot drop an already-committed queued edit; the lease releases the real Harness connection after the final receipt, and the controller updates `mirror_provider` after each committed receipt. Text inputs commit on `editingFinished`, never per keystroke. The conflict path is unchanged: `_conflict` / `rebase_button` / `rebase_after_conflict` (force=True, because the content matches the draft but the baseline moved). **The one explicit action left is `保存密钥`** — writing the OS credential store is not a reversible edit, so it stays a deliberate click, it is named for what it does, and it exists only while the key field holds text (no hidden save button, no disabled one). `_mark_dirty` / `_dirty` / `_pending_delete` and `settings_copy.MODEL_UNSAVED` / `MODEL_PENDING_SAVE` are gone; the「未保存」mark now describes the pending key only. The pinned footer bar (B7b) is still the holder: `settings_rows.PinnedFooterBar`, `ai_settings.AiSettingsWindow.model_scroll` / `model_footer`, and `tests/test_assistant_settings_visual_spec.py::test_the_footer_actions_stay_in_the_first_screen_and_never_move_with_the_scroll` holds both widths (940/1440) to `0 <= y` and `y + height <= viewport`, unchanged across a full scroll, with exactly one vertical scroll region on the page — it now measures the key button, which is the only action that lives there. A page's `SettingsPage(footer=…)` remains only for inline notes (the drawer's write-failure line); action footers do not go there. **2026-11-21 (B7, visual close-out):** the row/group/page rules moved out of Python into `settings_visual.qss` (`QFrame#settings-group`, `QLabel#settings-group-title` 14/600 and friends — each selector carries the host prefix because the generic `QLabel { font-size: 13px }` rule is more specific than a bare ID selector, which is what silently flattened four pages' group titles to row size); there is exactly one disclosure layer under 能力声明; 「密钥」lives in the third model group with the two checks; the settings page hides the session rail while it is shown (`SettingsHost._set_rail_hidden`) so the content column keeps its 720 axis at 940; `ToolTimingSettings` no longer has a card shell. `panel.py` is **8126 / 8196** (the only change is one keyword on an existing line: `rail=self.sidebar`). **2026-11-21 (B7d, visual close-out):** the content block is centred in the area to the right of the nav (`settings_rows.axis_block_margins`, one function: block = min(available, 720), offset = (available - page) // 2 clamped into that area, page = block - `SETTINGS_SCROLL_SLOT`). At 1440 the column sits at 476..1140 with 287 of whitespace on both sides (it was 213..877, i.e. 24 vs 550 before); 960 / 940 / 860 keep their width (page - 2 x `SETTINGS_PAGE_PAD`, 860 offset 0). The offset lives in an `assistant-settings-block` holder inside the body content layout, so `_body`'s own horizontal margins stay 0 (that is a standing contract, `tests/test_assistant_settings_subpage.py`), and the header -- which sits outside the scroll region -- gets the same offset from an `assistant-settings-header-lead` spacer; `ContentAxis`'s width is still the page viewport width. Axis inputs are derived from the host width, never measured mid-layout: reading a transient page width (212 during a 1440 -> 940 resize) latched the header at 212 for good, because the page width does not change between those tiers and therefore fires no second resize. **2026-11-22 (design `UI-CONVENIENCE-REFINEMENT-2026-11-22.md` §2): the centred unit is the nav *plus* the 720 content column, not the column alone.** `settings_rows.axis_pair_margins(host_width, nav_width)` returns `(nav_lead, block_right)` — the nav gets a leading spacer of `(host - nav - content) // 2` and the content column takes the same distance on its right, so the 298 px hole between the two at 1440 is gone and the gap in the middle is exactly `SETTINGS_PAGE_PAD`. The block's offset inside the right column is therefore **0**, the `assistant-settings-header-lead` spacer was deleted, and the header still lines up with the page edge because both start at the column's left edge. Still host-width derived (never measured). `ToolTimingSettings.timeout` keeps `decimals(3)` and now sets `SettingsSpinBox.trim_whole_decimals`, so an integer reads `10 秒` while `12.5` still reads `12.5 秒` (storage stays milliseconds). The offline renderer injects a canned probe (`scripts/render_assistant_ui.py::canned_probe`) and refuses to capture the models page until it leaves its pending state -- the old evidence shots were frozen on `正在读取模型列表…`.

The budget is a tripwire, not a target and not an architecture rule by itself:
put new work in the module that owns the responsibility.

**Doing the arithmetic to fit under the number is a violation, not compliance
(2026-11-26, user mandate — see global `AGENTS.md` §18).** All of these count as
"line-count micro-surgery" and are forbidden:

- compressing a multi-line block into fewer lines so a new import fits;
- merging statements, shortening line width, or deleting explanatory comments to
  pay for new code;
- leaving a skeleton file's margin at 0 and calling that a passing state.

The only correct reactions to a red guard, in order: (1) split the responsibility
into the owning module; (2) if the change genuinely cannot be split, raise the
constant with a dated reason **and** update this table in the same change — and say
plainly in the report why option (1) was impossible. "I shaved three lines
elsewhere" is never an answer.

2026-11-29（old-debt-adjudication #8）：后台交付通知的出口绑定、回合占位、发送和
点击回跳归入现有 `pet/assistant/notify.py::DeliveryNoticeMixin`。面板在写盘确认和
回复发布之后的原位置调用通知，继续负责交付屏障。Harness 则由 `HarnessLane.on_terminal`
在已确认的终态后调用同一出口，不建 journal；正文用终态投影的 `terminal_report` 摘要，
用线上 `turnId` 占位（每面板最近 64 轮），点击通过 `select_session` 的回执确认打开了线上
`sessionId`。Harness 的排队界面回调在 GUI 线程先检查面板是否仍存活：销毁后的回调不碰控件、不发
通知，也不改变 Harness 已记录的终态；面板仅隐藏或最小化仍按原规则通知。真回合、销毁竞态及
重接守卫见 `tests/test_assistant_harness_delivery_notify.py`。
旧引擎出口拆分时 `wc -l` 实测 **8136 → 8052**，预算 **8196 → 8102**，余量 **50**。

**面板快照（2026-12-16 纯结构拆分）**：`pet/assistant/panel.py` 实测 **8096 → 7713**，
预算 **8102**，余量 **389**。崩溃恢复卡与继续/重试/放弃/取回补充的完整职责归 `recovery_card.py`，
面板只留同名薄钩子。可见线上会话与本地承载来源归 `session_presence.py`，
派发生命周期归 `dispatch_ticket.py`，历史导航归 `session_navigation.py`，
GUI 阻塞调用归 `off_gui.py`；面板只保留命令、会话切换与回执接线。
编辑区草稿仍归 `composer_draft.py::ComposerDraftMixin`，`turn_queue.ComposerOwner`
定义键，`draft_store.DraftStore` 负责文件和归属索引。

**历史快照（2026-12-02 实测，与上面每一条带日期的历史数字并存，不取代它们）**：把 `wc -l`
与 `tests/test_architecture.py::test_c_line_structural_line_budgets` 的常量逐项对了一遍，
三个骨架文件现在是：

| file | `wc -l` 实测 | 预算 | 余量 |
|---|---:|---:|---:|
| `pet/assistant/panel.py` | 8066 | 8102 | 36 |
| `pet/overlay_shell.py` | 6776 | 6782 | 6 |
| `pet/modern_settings_dialog.py` | 2630 | 2671 | 41 |

上表各历史条目记的是**当日**的实测与当日校准出来的预算，两者都对，只是基准日不同——
引用任何一格数字前先看它后面那个日期。`pet/overlay_shell.py` 那 6 行余量是全表最窄的一档，
下一次动它同样先拆职责再说（本节的规矩不变）。

Every batch report must carry a **tidiness self-check**:
what was cleaned, which duplicated magic numbers were merged, which stale comments
were corrected, and what was seen but deliberately left (with the reason).

The machine guard is `test_c_line_structural_line_budgets`; it is expected to stay
green — but green by surgery is worse than red.

First send does not repeat the warmed header refresh or credential warm-up.
The legacy turn path assembles its executor. A Harness send before first-frame
warm-up synchronously registers the Python executor if absent. The session rail
resolves the current workspace only to order multiple workspace groups.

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

### 发布件的追溯：以源清单追溯，无 git 提交不伪称（2026-11-29 起，硬要求）

发布件（正式 Harness bundle 与桌宠 onedir/.app）必须随包携带**源清单**：
`scripts/source_manifest.py` 生成的 `pet-harness.source-manifest.json`（`_internal/bin/`）
与 `dsh-pet.source-manifest.json`（数据根）。清单只含三样东西——逐文件相对路径 + sha256、
树根 `Cargo.lock` 的 sha256、工具链版本——外加按同一口径算出的树摘要 `treeSha256`。

- **不声称 git 提交，不声称工作树干净**：这棵树的 harness 工作树没有可用提交、
  `pet/harness_client/` 从未 `git add`。清单里没有 `commit` / `clean` 字段，
  `traceability.gitCommit` / `gitClean` 是显式 `null`；`source_manifest.py verify`
  把「声称了提交或干净」判为失败。要回答「这个包出自哪份源码」，就拿源码树重算清单。
- 排除面是闭集：`target/`、`.git/`、缓存、运行历史（`.sqlite3`/`.lease`/`.log` 等）、
  二进制资产、凭据与用户配置；Cargo 输出目录按构建标记识别，自定义目录名（如 `target-memfix`）
  同样整棵排除，真实源码目录不因名字带 `target` 前缀被误排。凭据类文件名在**打开之前**就被排除，清单里连哈希都不出现。
- 校验口径：`build_harness_bundle.py verify` 核对源清单带着、自洽（`treeSha256` ＝
  由 `files` 重算）、且与 `pet-harness.manifest.json` 的 `source.sourceManifest` 同源；
  `scripts/source_manifest.py verify --manifest <清单> --root <源码树>` 逐条报多/少/改。
  守卫：`tests/test_source_manifest.py`、`tests/test_harness_packaging.py`。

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
- **跑长套件必须走 `python scripts/ci_shards.py`，不要单进程跑 `pytest tests/`**
  （2026-11-18 复述，成因见脚本自己的文档与
  `.scratch/ci243/WIN-AV-HUNT-2026-10-13.md`）：Windows 上长套件会偶发
  **access violation**（崩点漂移、堆腐蚀签名），按收集序切成 4 个独立进程能止损
  （少一点"一崩全红"），但不是根治。后果不是"多一点红"，而是**归因被骗**：2026-11-18
  夜用单进程跑 149 个 `tests/test_assistant_*.py`，唯一失败落在
  `test_assistant_k6b1_crash.py` 的崩溃族上，子进程返回 `3221225477` = `0xC0000005`，
  看起来像产品在崩——同一天同一族单独跑却是另一个用例、另一处崩点，正是"崩点漂移"的签名。
  判据：单文件或小族单跑稳定通过、长套件才有 AV ⇒ 先怀疑这条，再怀疑产品。
  2026-12-10 实测（这一口径为准）：本机正是 PySide6 6.11.2，
  `python scripts/ci_shards.py --shard 4` **两次尝试中崩一次**（`0xC0000374`，teardown 在
  `tests/conftest.py:423`），分片并没有让它消失；已定位并修掉一族非 GUI 线程析构 QWidget
  （`task_tree_view.py` 的四个工作线程改为纯数据 + 跳板投递）。**崩溃不必然是测试环境问题：
  先按线程/生命周期找根因。** 2026-12-11 同一族又收了两处：目标卡（`goal_conversation_card`）
  与 `offthread.OffThreadCall` 的 worker 原本握着**卡/对象自己的绑定方法**；现在统一走
  `offthread.ResultPort`（普通 QObject 跳板），worker 帧里只有纯数据与投递口，控件没了由
  `offthread.deliver` 记一句再丢（`tests/test_assistant_goal_card_thread_lifetime.py`）。
  **投递口的强引用归 GUI 侧**（2026-12-11 终审阻断项）：worker 拿到的是
  `qt_delivery.borrowed_channel` 的记号句柄，跳板的强引用在 `offthread._REACH` 登记表里、
  `destroyed` 时摘掉，所以"面板先死、worker 后收口"时 wrapper 的最后一次释放仍在 GUI 线程；
  `qt_delivery.channel` 现在拒绝控件属主（闭包会持有属主），守卫
  `tests/test_assistant_hop_lifetime.py`。
- **故意崩族由分片脚本换进程跑，粒度是"每条用例一个 pytest 进程"（2026-11-29）**：
  `scripts/ci_shards.py` 的 `ISOLATED_FAMILIES` 把族内用例在子进程里 `os._exit` 的族
  （现为 `test_assistant_k6b1_crash.py`）摘出所在分片，再按**收集到的 test node** 逐条
  起独立 pytest 进程；执行器父进程不 import Qt、不 import 产品代码（守卫在
  `TestWindowsShardRunner`）。这不是豁免：用例一条不少地跑、任一节点非零照样门红，
  分片边界不动（文件仍是四块，第一块少一个文件），账目按 node 核——收集失败、收集到
  0 条、清单里出现重复节点都当场炸。
  为什么粒度压到 node：整族一个进程时 shard1 两轮都红在该族（子进程 `3221225477` =
  `0xC0000005`），单跑 3/3 绿；改成"族一个进程"后同一天再跑仍有轮次出现同一个子进程
  AV，且崩点在三条用例之间漂移。
  **隔离买到的是归因与覆盖面，不是"AV 消失"**：AV 发生在族自己 spawn 的崩溃子进程里
  （本机 6.11.2 实测 34 次子进程里 3 次，约 1/11；逐 node 2/27、整族一个进程 1/7，
  两种口径都在），父进程共不共享 Qt 改不了它，CPU 打满时更容易（8 轮 1 次）。逐 node
  之后一条用例炸掉只死它自己的进程，另两条照常跑完并各自报红绿，不再"一崩全族没结果"；
  但**这族本身不是稳定绿**，能不能当发布门得按实测频次判（见
  `.scratch/harness-audit-fix-20261127-171434/crash-per-test/`）。

- 诊断类排查能本地复现就不派付费子代理；派子代理必须给齐已知排除项，
  避免重复劳动烧额度。
- 本机所有 Rust/Python/UI/浏览器测试与构建必须把 `TEMP`、`TMP`、pytest 临时目录、
  `CARGO_TARGET_DIR` 和浏览器缓存显式指向 `docs/CURRENT.md` 当前指定的仓库外 D 盘目录，
  不得依赖 C 盘默认 `%TEMP%` 或缓存路径。长任务启动前检查残留进程与目标盘余量；结束后清理
  可再生中间产物，固定 exe、源清单、真实失败与验收证据保留。同一机器上不得长期并存多套完整
  debug `target` 或旧 `dist-onedir` / 旧候选 `stage` 包：Rust 全量与 Clippy 结束后即可删除当次
  `CARGO_TARGET_DIR` 与该批次专属 TEMP 子目录；新候选接管后立即删除被取代的旧 `final-candidate-v*`
  构建树和 `.scratch` 下已合入 `*-work` 副本的 `target`。每次重门禁启动前检查 `df -h /d`，可用低于
  25 GiB 时先清理非活跃构建缓存再跑，不允许在工作区无限堆积。派发子代理时也必须在任务书中
  固定这些目录，不能假设子代理会继承主控的一次性 shell 环境。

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

### Examples describe a class, not an isolated widget (2026-11-20, user mandate)

When the user points at one screenshot, control, error, or setting, first abstract the goal and inspect the same class across the product. Write down `example → related surfaces → unified behavior → verification scope` before editing. Do not make the user restate the same principle for every widget. This applies equally to visual design, runtime states, error recovery, commands, and settings. Irreversible-operation protections remain, but must not become user-facing friction without a real need.

### Product interaction reset (2026-11-20, user mandate)

The top bar keeps workspace and execution permission adjacent; the composer contains attachment, model selection, input, and send/stop. Settings use user goals (`模型 / 对话偏好 / 记忆 / 高级`), not implementation modules. Model management must expose the existing multi-connection catalog and `/models` discovery. Configuration writes keep the existing CAS service as the single writer—never add a second direct SQLite writer. Cards follow the Kimi Code hierarchy (plain assistant prose, action-led tool rows, progressive output disclosure, decision-led approvals), not a colour-only reskin. The binding implementation and acceptance spec is `D:/dsh-pet-4.5/evidence/45/PRODUCT-INTERACTION-RESET-2026-11-20.md`; it supersedes the older five-category and composer-mode-chip decisions.

**Assistant bold visual reset (2026-12-20).** The assistant uses a fixed 64 px brand rail with a navy identity block; task records sit in the conversation header, settings alone stays at the rail bottom, and conversation search, history and results share one on-demand `SessionLibrary` (`pet/assistant/session_library.py`) and are not duplicated in the rail. Browsing or row actions keep the library open; click or Enter activation dismisses it and restores focus. Settings use a 48 px horizontal category bar, a centred content column capped at 720 px, and the same offset for second-level page headers. Model settings use `ModelWorkspace`: current-model summary, responsive discovery/key columns, then collapsed provider details. Content-owned model layouts from rows through the scroll page use `QLayout.SetMinimumSize` where needed so asynchronous model loading and wide→narrow density changes grow the whole chain instead of clipping the meta line. Keep real Windows QPA captures at 860/940/1440 and DPR 1/1.25/1.5; numeric `heightForWidth` assertions alone are not visual acceptance. The 2026-12 impression-workbench pass keeps this structure, replaces the empty-state hero with a small static colour imprint and real work entries, and restricts light motion to short state-change feedback; application icons remain only in the compact brand and turn identity. DeliveryLedger and SideQuestionPanel use the shared 120ms opacity transition only on their first reveal; refreshes and reduced-motion mode stay immediate.

**Running facts live above the composer (2026-11-21).** Todo ledger, subtasks and
background services are "what is happening now", not something the assistant said:
they mount into the `ActivityDock` (`pet/assistant/activity_dock.py`) directly above
the composer, in the `todo` / `subtasks` / `background` slots, and never into the
message flow (`conversation_layout`). The dock takes zero pixels while every slot is
hidden and collapses again when the last one goes; it is driven by its slot widgets'
own visibility events, so both `Show`/`Hide` and `ShowToParent`/`HideToParent` must
count (a hidden dock's child only ever sees the latter). Nothing else — approval
cards, recovery/reconcile cards, writing confirmations — moves with it. The empty
state shows a small static impression mark (`AssistantEmptyState.sigil`), real
work entries and command keyboard hints; compact application icons remain in the
brand and turn identity. The visual language
(2026-12-21 impression-workbench update) is: activity and approval surfaces use
`FIELD` with a hairline border and `theme.RADIUS_ACTIVITY` (14), the composer uses
`RADIUS_COMPOSER` (18), and an expanded detail/log sits on a second-level soft
surface (`ActivitySection`, `SINK`, `RADIUS_SECTION` = 8). Card headers are `title + true count` on top (todo:
`当前进度` + `完成 n/m`; subtasks: `子任务`, or `鱼群` when the children came from
fish-school roles, + `n 个 · m 个在跑 · k 个排队` — every slice counted from each row's own
status, never inferred by subtraction, so a batch that is still queued never reads as
`已结束`; background:
`后台服务` + running count), rows carry a painted `StatusGlyph` and the item text only —
no `✓ 完成 ·` text-status column, no `子任务(长长的名字)` / `运行(python …)` debug
sentences, and the command appears exactly once. Glyphs are QPainter shapes or existing
vectors, never characters: `▸▾✓✕●○⌄⌃` render as tofu in the offscreen evidence renderer.

**Visual foundation rules (2026-11-21 third round, "清账").** `assistant_styles.qss` must
tokenise completely: no `__NAME__` may survive `theme.apply_tokens` (Qt drops the whole
declaration) and the rendered sheet carries **zero** literal colours — guard
`tests/test_assistant_visual_cleanup.py`. The one primary is `theme.WATER`
(`#315F9F`); the second blue `#3B5BDB` is gone from every sheet and module, including the
settings page's scoped `settings_visual.qss` (its own near-white surface ladder is still
literal and is owed to the settings batch). Static status is **always painted**:
`pet/assistant/status_glyph.py::StatusGlyph` serves the activity cards, the message step
rows, the runtime row, and `cross_icon` serves affordances like the queue's remove
button — `✓✕●○■` are parsing vocabulary (`agent_progress` line prefixes), never display.
The exception that must stay an animation: `cards.StepBar`'s pulsing running node is a
real 600 ms component; do not fold it into the static glyph. Danger colour discipline:
undo and stop are `INK_MUTED`/`INK_3` at rest and only reach `FAIL_TEXT` on hover/focus or
a real failure; a running service's duration is always meta ink; a wider permission tier
in the top bar is `WARN` (you asked for fewer confirmations), not failure red. Cards must
not import `activity_dock` — the shared primitives live in `status_glyph.py`.

**Decision surfaces have one host (2026-11-21 fourth round).** Everything that says "answer
me now" — the Harness approval card, `question.request`, the legacy `ask_user` card, and
the write-file confirmation — stands in `pet/assistant/decision_dock.py::DecisionDock`,
the only slot above the composer (`SLOT_ORDER` = approval, harness-question, ask,
write-confirm; stable order, zero height when empty). Each slot owns its own visibility:
unmounting the approval must never hide another waiting card (the old shared
`_approval_panel_container.hide()` did exactly that). `_approval_panel_container` /
`_approval_panel_layout` still name the approval holder, so the existing reply path is
unchanged. They share one skeleton (`DecisionCard`: 12/500 kicker → 16/500 question wrap →
preview/hint → actions; `FIELD` + hairline + `RADIUS_ACTIVITY` + 16/12 padding, no shadow,
no animation), action buttons are 28px `[secondary][primary]` at the **right end** styled by
the `QPushButton[decisionAction="true"]` property (object names stay whatever the surface
needs, so ID rules must not re-add transparent/zero-padding rules — that is how the buttons
went invisible once). Moving a surface into the dock must not change the keyboard
direction: focus and Enter still land on the safe side (cancel / 不回答 / 不允许), and
concluded cards stay in place as evidence until the same moment they used to be dropped
— **2026-11-25 update**: they are no longer dropped at that moment. An answered approval
keeps its receipt (`ApprovalAck.note()`) on the same read-only hint line until the turn
ends, a new approval arrives, or the panel closes: dropping the card in the same tick as
the click meant the user granted a 30-minute scope and saw nothing on screen (the same
rule `ask_card.py` already stated for its own card). Category kickers are now uniformly
「需要 X」(需要授权 / 需要回答 / 需要确认); the negative action is 「不允许」everywhere and the
positive one states its real scope (「只允许这一次」/「允许并记住 30 分钟」), because the
approval grant covers one tool *and* its implementation version, not just the target.
Reconcile / recovery / queue / attachment surfaces are **not** cards: the batch only aligns
their focus ring, hover layer and disabled ink.

**Settings/list hygiene (2026-11-21 fifth round).** `settings_visual.qss` and
`assistant_styles.qss` carry **zero literal colours**: the settings page's near-white
ladder is now `theme.SURFACE_PAGE / SURFACE_HOVER / SURFACE_SELECTED / SURFACE_RULE`.
**2026-11-25 (user ruling: one warm white for the whole product)**: that ladder no longer
carries a second, colder page white — `SURFACE_PAGE = PAPER #FBFAF7`, and hover / selected /
rule moved onto the warm ramp (`#F5F4F0` / `#EDEBE4` / `#F0EEE8`). Before this, the chat and
task-log pages sat on warm paper while the settings viewport sat on cold `#F7F8FA`, so changing
page changed the white and left a hard-edged seam at the content column. There is **one group-surface rule** (`#settings-group`
**User theme overlay (2026-11-25).** `<user data dir>/theme.json` overrides colour tokens
without rebuilding: `theme.load_user_theme` merges it **last** into `stylesheet_values`, so a
user value beats the shipped one. Two hard rules live in code and are pinned by
`tests/test_assistant_user_theme.py`: (a) **values are whitelisted** to `#RGB`/`#RRGGBB`/
`#RRGGBBAA` and `rgb()/rgba()` because a token is interpolated straight into QSS text — a free
string is a rule-injection hole; (b) **mistakes are named in the log** instead of being silently
dropped (a mis-spelled token is a setting that never takes effect). Hot reload is
`theme.attach_hot_reload(panel)` — idempotent, called once from `panel._style`; it watches the
file **and its directory**, because editors write-then-rename and a file-only watch dies after
the first edit. Geometry and font sizes are deliberately **not** overridable from the JSON:
they are referenced by layout code and geometry assertions, and a JSON-editable value there
would be "looks configurable, breaks when you use it".

**2026-11-25 structural rulings.** Three surfaces changed shape; the rules travel with them.
(a) **「后台目标」had a real entry — and it was withdrawn on 2026-11-30.** `settings_host.CATEGORIES`
went to six items (模型 / 对话偏好 / 记忆 / 鱼群 / 后台目标 / 高级) on 2026-11-25, the page built
lazily by `_attach_goal_page`. The user then rejected that panel: what they asked for is goal
work triggered *during a task*, not a form filled in by hand inside settings. So the form
(`goal_page.GoalWidget`), `ai_settings_entry.build_goal_page` / `goal_widget` / `GOAL_TITLE`,
`settings_host._attach_goal_page`, the `CATEGORY_GOAL` nav item and its tab title, and the
`assemble()`/`open_window()` reload hooks are all gone; `CATEGORIES` is five items again.
**The logic layer stays**: `goal_page.GoalCard` / `GoalPage`, `goal_criteria`, `goal_attest`,
`goal_schedule` still own the goal contract. The conversation's activity dock shows ongoing
workspace goals via `goal_conversation` / `goal_conversation_card`; manual attestation uses
current session identity and the attempt facts on the engine's criterion row. For a model
goal without a runner attempt, the engine uses the audited basis turn and a current
workspace digest, not machine evidence. The card shows the engine's attestation reference
alongside the human-only verdict. Stopping a goal here means pausing it. The goal strip's
「继续」 uses `goal_continue` and the normal `session.submit` in the open conversation;
only the scheduler calls `goal.submitWindow`. The engine binds the continuation to the stored
goal revision, runs its declared checks, and publishes the turn's terminal after folding goal
progress. The turn consumer checks ownership and deduplication against the same locked
projection snapshot; a previous turn's terminal must not settle the continued turn.
Manual criteria are never machine evidence. Accepted goal-strip gestures also leave
user-action rows in the conversation's `StepBar`, not tool calls, messages, or task-log entries.
`goal_action_history` stores those receipts locally per Harness session and branch and restores
only that conversation's receipts. Local replay skips when no identity is available;
the engine reload supplies the authoritative scope. Automatic-continuation turns are recognised by
the engine's durable `automatic_goal_number` (acceptances + the `goal-start` mutation), so their
injected prompt is not re-rendered as a user message on a machine without local receipts; the local
sidecar remains the only source for manual 「继续」. A passive goal-strip re-read never disables
its controls and never swallows a click — the strip can be one read behind, and what a click acts on
is the engine's current fact, not the strings on that card; a re-read that lands inside a gesture's
call stack (submitting a turn pumps a nested event loop) is deferred instead of rebuilding the rows
under the pointer (2026-12-10). Only a gesture that was itself accepted disables the strip, so a
second click cannot look available while its action would be rejected; that gesture's receipt is the
only thing that releases it (a receipt from an earlier generation or an earlier gesture leaves the
current one alone), and a conversation delete releases the in-flight gesture rather than leaving the
strip disabled for good. A stopped goal never stays in the waiting tiers: discovery, promotion and
the re-read all drop it, so a paused/cancelled goal can neither buy a turn, revive itself, nor keep
`goal.read` spinning (2026-12-10). No goal creation form returns to settings. `include_goal` survives as the 技能/MCP fold switch only (name is
history): `include_goal=True` = the tool/self-test window with 技能 and MCP as their own pages,
`False` = the in-page host with them folded into 能力与工具. The `ai-settings-goal-*` rules in `assistant_styles.qss` are **already gone; nothing is owed**
— verified 2026-12-02 with `grep -rn "ai-settings-goal" pet/` returning **zero hits** (exit 1).
The earlier「待清理」note is closed, not pending; do not carry it forward as debt.

**目标卡的现状（2026-12-02 核对）**：卡片按**工作区**作用域列出，不专属某条对话——「目标属于
当前工作区，不专属某条对话。」是**归属句**（`goal_conversation_card._GoalRow`），与动作句分开写；
「点「继续」会在当前打开的对话里进行。」只在「继续」**真的可见**时才上屏（`goal.status in
RESUMABLE_STATUSES` 且未在运行、预算未耗尽才建那枚按钮；2026-12-11 起这两枚按钮摆在卡的**主布局**
里，不再收进默认折叠的判据区——收着时那句话就指着一个看不见的按钮），没有继续按钮就不留这句话。引擎原因在本地映射成
中文（`goal_conversation._REASON_COPY` 六条 + `DECISION_LABELS`），**未知原因只进 tooltip**：
能对上片段的给一句人话，对不上的退回「目标暂时无法推进，请查看详情。」并把引擎原文放进
`reason_detail` → `setToolTip`，不上屏。「上次核对留在记录里」与「本次需要重新核对」用
**durable 签认事件**区分（`goal_card_history.previous_attestations` →
`GoalCriterionRow.previous_attested`，只有该判据仍在 `uncovered` 且确有上一次签认时才成立），
不拿时间戳猜。**4.5 不提供定时目标创建入口**：`goal_page.GoalPage` 的 `enable_schedule` /
`disable_schedule` / `rearm_schedule` / `schedule_state` 是一层**内部能力**（判定层在
`goal_schedule`，创建仍走既有 `SchedulerService.create_task`），`pet/` 里**没有生产调用**、
界面上没有入口——`pet/scheduler/harness_action.py:39` 已写明这句。别把「存在一个 `class: goal`
的定时动作类」读成「用户能按到那一下」。手动点「继续」仍由 `goal_continue` 发起；
`goal_autocontinue` 在本轮收口后按当前 `goal.read` 的 `status == "active"` 和 decision
`continue` / `replan` 自动续作。仍须核对预算、已结算回合和修订号，等待中的用户输入或回合优先，不使用计时器。
**`uncovered=[]` 不能判停**（2026-12-14）。`GoalRecord::create` 初始就是空表，机器判据全过且独立评审
要求继续时，`fold_observation` 也可给出空表、有证据和 `active/continue`。按本次 `storedRevision` 核对基准
并提交 `expectedRevision`，不根据证据或 `nextAction` 重判。评审通过后的 `completed`、评审不可用或停滞
触发的 `paused`、`waiting_review` / `waiting_user`、阻塞及取消均不自动续作。
模型目标的原话只认引擎记录的 `basis`（`goal_card_history.recorded_goal_sources` 只读它，不猜），
但**2026-12-11 引擎改口之后 `objective` 本身就是那句原话**（`goal.create` 工具把事实源恒设成
`basis`，模型自己那句搬进 `objectiveLabel`）：卡片主标题只写一次原话，有独立标签（非空且与
`objective` 不同）才摆副标题「模型归纳：…」，同一句不再分列两遍；`goal_provenance` 的字面
核对只判**模型的独立标签**（`drift_from_quote`），同源文本不判、旧记录（没有 `objectiveLabel`、
`objective` 仍是模型改写）照旧两份分列并点名缺词。
产品自己的 `goal.create` RPC 没有 basis 字段，所以发出去之前先用同一规则拦（缺词即拒，拒因点名缺的词）。
**用户优先，但不是丢弃**（2026-12-08）：普通插话 / 排队 / 回答提问先把用户那一轮跑完，
被挤开的续作决定按 `goalId` 去重，先进先出。等待部三级、各自有界、各自一句上屏原因（2026-12-10）：
主队列 32 条带着这次决定自己的基准回合，满了进候补 32 条，候补也满则进「这次没排上」32 条并在状态行点名；
三级都**不驱逐**已经排着的那条——第 33 条有自己的候补原因，不会把第 1 条静默顶掉。
「这次没排上」不是丢弃：槽位释放、重开助手、下一轮结算任一发生，就按 store 当前事实 `goal.read` 一次再决定
（幂等靠 `goalId` 去重与引擎 `spent/consumed` 互校），真实暂停 / 取消 / 判据已满足都不买下一轮。
候补升上来同样先 `goal.read` 一次；主队列那份基准回合若已被用户那一轮改过
（`goal.update`，正是「恢复旧目标」那条路），提交被拒之后按目标自己的已结算回合再试一次。
真正会把最早那条静默挤掉的是「这一轮绑定了哪些目标」的读：它同样有候补一级，
排满时拒新的回合并留原因，不再驱逐最早那一条（原先第 33 条会把第 1 条删掉）。
用户那一轮收口后**逐个**按引擎当前事实重读，
`afterTurn` 仍是目标自己的回合，一次只放一个（`_pending` 是并发闸）。用户回合占用期间卡片说明等待原因。
`/stop`、用户暂停、取消与失败沿用各自的停止规则并保留可见原因。普通隐藏与最小化允许符合条件的目标自动续作，
无需恢复可见，也不生成新的用户消息。确认关闭只保留在途回合，重开后按引擎当前状态核对待续目标。续作额度只认引擎目标的
`budget.maxContinuations`，产品不另设轮数上限；旧配置中的本地上限按未知键处理，不迁移、不覆盖。
额度耗尽不是「还有没收尾的动作」：这一轮先按已停稳收口，被挤开的目标各自 `goal.read` 一次，
再按目标自己的记录续作或逐条可见停止，不许整批判死。关窗保留只保留当前轮。
**这张卡上的预算出口只有一个**（2026-12-13 勘误）：额度用完时它多出的那枚是「加预算并继续」
（原地加额度、同一批判据与证据）；「不加预算，新开一轮」属于单轮资源预算卡，不在这张卡上——
两张卡的出口对照见下面「预算耗尽后的续作是人的动作」那段。

(b) **Clicking a session-group header switches workspace** — the header carries the real
workspace path in `chrome.GROUP_PATH_ROLE` (the display label is disambiguated to `父目录/名` and
empty workspaces collapse to 「其他对话」, so the label is never a lookup key), the sidebar emits
`workspace_group_activated(path)`, and the panel routes it through the same single commit path as
the workspace pill (`workspace_menu.save_workspace`). A header with no path emits nothing.
(c) **The composer state line sizes itself** — `state_row.fit_state_text` caps the label's
`maximumWidth` at its own single-line advance and sets `Expanding`; `panel` gives it weight 8
against the trailing spacer's 1. Short text still hugs (small cap, so 重试 trails the text), long
text takes the row instead of collapsing to ~130px. Do not return to `addWidget(label, 0)` with a
`Preferred` policy — that produced the narrow column, and `Preferred` alone cannot fix it because
`QLabel` + `wordWrap` sizeHint is only a heuristic.

and `#assistant-settings-card` share it) and one type scale: page title 16/500, group
title 14/500, row title 13/500 — 600/700 never carry hierarchy. Hover is the surface wash
(`SURFACE_HOVER`), never the selection wash (`PRIMARY_SOFT`); selection and hover must not
share a colour. Two delete semantics are named differently: a model delete is permanent
(danger ink is fine), a memory delete moves the entry to the recycle bin, so its action says
「移入回收站」(`settings_copy.MEMORY_ROW_DELETE` is the single wording source), rests in
`INK_MUTED` and only turns `FAIL_TEXT` on hover. The task-log page paints `StatusGlyph`
instead of `✓/✗/⊘` and shares the settings row height (48). Settings column vs chat column
is **measured, not forced**: they are two centred columns (720 vs 760), so at narrow widths
the settings column may sit up to 24px left of the chat text and up to 32px right at 1440 —
`tests/test_assistant_settings_unify.py` pins that bound; the goal page is gone (2026-11-30),
so its `ai-settings-window`-prefixed rules match nothing until the QSS cleanup batch.

**验收停在人身上（2026-12-09）**：一次回合以 `goal.update(submit_review)` 收口时，机器判据全过且
没有 `manual` 判据 → 引擎直接记 `completed`；机器判据全过、只剩 `manual` → `waiting_review`
（decision `ask_user`，终态，自动续作不碰）；任一机器判据未过 → 仍 `active`，继续工作而不进验收。
产品把 `waiting_review` 接进三张既有状态表（`goal_conversation.RESUMABLE_STATUSES` 可见、
`goal_conversation_card.STATUS_TITLES` / `goal_page.STATUS_LABELS` 都是「待你验收」），判据区默认展开；
原因句只说「工作已提交验收：机器判据都满足了，只剩你要核对的人工判据」。**只有真实点击**才发一次
`goal.attestManual`，读列表/重画/迟到刷新都不代签；部分签认后引擎仍停在 `waiting_review`
（回执写「仍在等你验收其余判据」），全部 manual 判据签认后引擎才按判据表记 `completed`。
`waiting_review` 豁免 `completionProposals` 提案闸——那道闸的语义是 `waiting_user`（模型还没提完成），
不许拿落后的提案数拒绝引擎已经点名的签认入口。

**预算耗尽后的续作是人的动作（2026-12-09）**：预算终态不再按「还有没收尾的动作」整批停掉等着的目标；
这一轮按已停稳收口后，各目标按自己的 `goal.read` 决定续作还是可见停止。
**出口要按卡分开写（2026-12-13 勘误，按代码复核；旧文案把两个出口记在同一张卡上）**：
① **目标卡**（`pet/assistant/goal_conversation_card.py`）——耗尽的上限只由 `GoalCard.exhausted_limits()`
给出（`u64::MAX` 哨兵不算耗尽，`pet/assistant/goal_conversation.py:156`），它只给「加预算并继续」
（`BUDGET_ADD_BUTTON` `goal_conversation_card.py:19`，`_budget_action` `:218`，动作 `extend` →
`goal_conversation.resume(budget_add=…)` `:529`）：同一目标、同一批判据与证据，原地加额度；
这张卡**不给**「不加预算，新开一轮」。
② **单轮资源预算卡**（`BudgetTopUpCard`，`pet/assistant/harness_lane.py:448`；由
`_show_budget_top_up_card` `:2748` 挂在预算耗尽的那一轮之后）——两个出口并排：上面写着要追加多少的
「再给这一轮 N 次请求 / N 分钟，继续」（`budget_top_up.offer(...).action_text` `:211`，提交载荷带
`budgetTopUp`，受理入口 `harness_lane.grant_budget_top_up` `:2690`），以及「不加预算，新开一轮」
（`keep_text` `budget_top_up.py:212`，入口 `harness_lane.keep_without_budget` `:2629`，
从用户上一轮原话重开普通回合，不碰已耗尽的续作额度，避免再撞同一个 `goal.resume` 拒绝）。
续作受理后 `_last` 保留用户上一轮的原话/显示文本/附件锚点，只补 `goal_id`；追加预算与普通「继续」
都声明 `originalUserText`，没有上一轮时才退回续作轮自己的事实（此时没有原话可声明）。
不加预算那条是新开一轮，不是自动续作；自动续作仍不代用户追加资源。

**续作回合的 scheduleHost 回执（2026-12-09）**：`goalContinuation` / `budgetTopUp` 回合没有本轮
原话，但它们仍是这一轮的宿主。连接协商了 `scheduleHost.v1` 时，能绑就绑真实 `_Binding`，回执
由真实 operation 给出；只有「这条连接没协商这个能力」（还没有 HELLO）才返回 `None`，此时本来就
不会有定向帧。其余不能服务的形状（非 UI 回合、实例事实缺失、面板已释放/已提交释放、桥正在停）
一律 `_RefusalBinding`，请求得到 `{"status":"invalid","code":"host_not_bound"}` 的明确回执——
不许因为缺 `originalUserText` 或带 `budgetTopUp` 就提前弃权，把「能回答的请求」变成没有回执的定向帧。
这不新增定时目标创建入口：`scheduleHost` 只服务引擎回合里已有的调度工具请求，4.5 的设置页仍然没有
定时目标创建表单。

**Static visual close-out (2026-11-21 sixth round).** The empty state's welcome block is
**centred as a whole inside the content column** (the holder is a 320-ish block between two
stretches; the block's contents stay left-aligned — it is not centred text, and the
aviator/title/suggestions structure is unchanged). Suggestion rows no longer repeat 「试试」:
each ends in a 12px `Chevron(stem=True)` right after its description, and clicking one still
only fills the composer. The sidebar's 「新对话」 is a **light button** (neutral wash + ink
text, no常驻 thick frame) that keeps a visible 1px focus ring and stays keyboard reachable;
rail rows share the 13px UI scale, hover is `SURFACE_HOVER`, only the selected/active row
uses `PRIMARY_SOFT`. Top-bar pills (workspace/status/permission) share one grammar: hover =
surface wash, `[open="true"]` = `PRIMARY_SOFT`, focus = 1px primary ring — and
`tests/test_assistant_static_visual.py` pins that the whole cluster (window buttons
included) never overlaps at 1440/940/860. Two arrow shapes carry two meanings: the steps
summary collapses with a **fold** (`Chevron(stem=False)`), a single step opens its full
output with a **stemmed arrow**; never render the same arrow twice in one message. The
32px circle keys (send/attach/stop) share radius 16, row-tail actions stay 24, in-card
actions 28; hover never borrows the selection wash.

**Assistant impression-workbench reset (2026-12-21).** The assistant turn has one stable `turn_header.TurnHeader`: the existing 32px application avatar, `肥鱼`, and the real `StepBar.activity_text()` summary. The answer precedes progressive work evidence; streaming with no answer yet still shows the current action immediately. `StepBar.lines()`, tool identity, output paging, failure reveal and expansion intent are unchanged. Expanded command/path/diff/test evidence uses the engineering mono font and a quiet secondary surface. Body text is 16px, the assistant uses the full 760px content column, and the composer starts at 96px then grows with the real text layout up to `COMPOSER_MAX_HEIGHT`/35% of the window before scrolling internally. The model selector uses the 13px auxiliary scale. The empty state uses a small 180×84 static colour imprint, 28px title and two or more real work entries; complete keyboard guidance lives in command help/tooltips rather than being repeated on the page. `side_question_ui.py` projects controller-supplied `SideQuestionResult` read-only: right rail at wide widths, above the composer at narrow widths; it never enters the fish school or supplies its own answer. Fish rows state role + work + current action; summaries use running / waiting to start / waiting to merge and result-pending language. Model settings put the existing live `model_overview.CurrentModelSummary` first, then model discovery, key/test, and the collapsed provider group, with flat section separators rather than repeated form cards. Current evidence: `.scratch/45-release/ui-main-final/`; component guards: `tests/test_assistant_turn_rail.py`, `tests/test_assistant_impression.py`, `tests/test_assistant_side_question_ui.py` and `tests/test_assistant_overhaul_models.py`.

**Assistant work-axis rebuild (2026-12-21; supersedes the preceding 760px/gray-tool-card composition).** `theme.CONTENT_COLUMN_MAX` is 960. User messages are full-row goal briefs with a small `目标` label. Assistant turns keep plain 16px prose; at `TURN_ANCHOR_MIN_WIDTH` the existing `TurnHeader` moves into a 112px anchor gutter and its duplicate activity summary is hidden, while narrow turns restore the header above the response. `conversation_visual.py` owns this responsive composition and `DeliveryLedger`; `cards.py` only wires it. Expanded tools use a continuous hairline evidence rail, not a gray card. Their collapsed toggle keeps first action + true count, while the expanded toggle reads `工具证据 · N 步 · 收起`; full output, artifact and stop semantics are unchanged. `DeliveryLedger` appears only for real projected artifacts and opens them through `StepBar.open_artifact`. `ActivityDock` is a flat ledger with top/bottom rules and internal scrolling; it is not a message card. Empty state uses a responsive two-column work row at ≥700px of holder width and stacks below it; `SuggestionRow` itself switches to title-over-detail at <520px. `/btw` keeps its right/composer placement with a 17px answer. Model current state is a flat summary without the banner field. Evidence: `.scratch/45-release/ui-main-final/`; guards include `tests/test_assistant_turn_rail.py`, `tests/test_assistant_empty_state_padding.py`, `tests/test_assistant_activity_visual.py`, `tests/test_assistant_side_question_ui.py` and `tests/test_assistant_overhaul_models.py`.

### Visual claims need the current render (2026-11-19, 主控自认过一次失误)

Never report a visual fix from memory or from a PNG you did not just produce.

1. Before saying "this is fixed", `ls` the PNG and confirm its mtime is **later
   than the last change to `pet/`** — stale renders are how a fixed defect gets
   reported twice (18:02 images were quoted while the code had moved to 20:04).
2. Look at that render yourself (`ReadMediaFile`) and check it item by item
   against the written criterion.
3. Put the criterion into a test, not into a person's eyes. The chat page's
   form guards live in the spec `D:/dsh-pet-4.5/evidence/45/CHAT-PAGE-FORM-OPS55.md`
   §7 (§1.5.1 of the user-constraints ledger mirrors them): exactly one
   background+border-radius element on the page (the user message), 24px action
   rows, no `命令/状态/标准输出/用量/时限` labels inside expanded regions, a
   colour set of nine tokens or fewer, nesting depth ≤1.

The user's own words that produced this rule: 「我希望不需要我后面再查出问题了」.

### Work handoff

For unfinished multi-ticket work, read and refresh the feature's
`.scratch/<feature-slug>/HANDOFF.md` before ending or resuming work. Keep the
exact breakpoint there; see `docs/agents/handoff.md`.

## Context pointers

找文档先查 `docs/INDEX.md`（全文档入口索引：每条一句话 + 何时必读）；
新文档入场必须按其中的规则登记并互链。高频专项指针：

- **petcore 分支（core + mod 重构）**：在 `petcore/` 下改任何代码/测试/文档前，
  先读 [`petcore/AGENTS.md`](petcore/AGENTS.md) 与
  [`docs/PETCORE-LOG-INDEX.md`](docs/PETCORE-LOG-INDEX.md)。硬要求：每次改动
  追加 `docs/PETCORE-LOG.md` 的 `LNNN` 条目，并在 log-index 加一行；最终形态看
  [`docs/PETCORE-SPEC.md`](docs/PETCORE-SPEC.md)。P2 的交互/多宠/打包边界看
  [`docs/PETCORE-ROADMAP.md`](docs/PETCORE-ROADMAP.md) §11–§12；动画排期看
  [`docs/PETCORE-ANIMATION-BACKLOG.md`](docs/PETCORE-ANIMATION-BACKLOG.md)。
  P3 的设置聚合、可导入 mod 样板与移动同步见
  [`docs/PETCORE-MOD-FORMAT.md`](docs/PETCORE-MOD-FORMAT.md) §8 / `examples/petcore-mods/README.md`。
  旧数据迁移（七域、标记幂等、dry-run、回滚）与平台探针（GPU/PDH、FPS/PresentMon）
  的口径见 [`docs/PETCORE-ARCHITECTURE.md`](docs/PETCORE-ARCHITECTURE.md) §19.3–§19.4 与
  [`docs/PR-REPORT-PETCORE-P5-FIX-P6-2026-10-26.md`](docs/PR-REPORT-PETCORE-P5-FIX-P6-2026-10-26.md)；
  改迁移器、探针或岛段语义前必读。
  允许在独立 mod/纯逻辑/文档任务上用 AgentSwarm 并行；`PetWindow`/`app.py`/
  `config.py`/菜单模板/四大文档由主代理串行修改。

- Read `docs/ISSUE-111-WINDOWS-SESSION-END-FFMPEG-2026-09-12.md` when changing
  ffmpeg spawning (`webm_clip` reader/first-frame/meta/exe probes), warm
  scheduling, or anything that runs during Windows shutdown/logoff
  (`session_watcher`, `match_shutdown`, `AppShell._on_session_end`).
- Read `docs/ONEDIR_PACKAGING.md` when changing PyInstaller specs, bundled
  resources, or platform build scripts.
- 帧序列世代的**发布窗口**必须可恢复（2026-11-13，`pet/frameseq_provision.py::
  _restore_stranded_target`）：替换同路径旧世代时先把它改名到 `<世代名>.replacing/`、
  新 tmp 就位后再删；两次 rename 之间进程被杀（产品退出/崩溃/断电）是目标目录不存在的
  唯一窗口，而 `.replacing` 不在世代命名空间里（`scan_generations` 只认 `<stem>.g<戳>`），
  既不会被采纳也不会被清扫 ⇒ 不恢复就变成一个永不重用的缓存，clip 每轮被当"没有可用
  世代"重转。下一次 `convert_clip` 的目标空着且 `.replacing` 在场时先挪回原位，再交给
  采纳闸门判可不可用。守卫：`tests/test_frameseq_provision.py::
  test_a_kill_between_aside_and_publish_leaves_the_old_generation_recoverable`。
- 帧序列**清扫不许凭一个根参数就删光**（2026-11-14，`pet/frameseq_provision.py::
  _refuse_orphaned_sweep`）：`sweep_retired` 的 keep 集完全来自传入的 `videos_dir`，
  传错一棵树（另一个工作树的素材根 / 被搬走的目录）时 keep 集为空 ⇒ 每个满宽限的
  退役世代都成候选，**连当前世代一起删**（它带着回朝遗留的旧标记时正是候选；A3 已
  真复现）。动手前自检：keep 集为空 ∧ 树里仍有带合法身份 meta 的世代 ⇒ 一个目录都
  不删 + WARNING 点名两个根。判据是"当前世代集为空"这个异常形态，不是"一个都不许删"。
  守卫：`tests/test_frameseq_provision.py::
  test_sweep_refuses_when_keep_set_is_empty_but_tree_holds_valid_generations`。
- 帧序列**幂等跳过要回收同名 `.tmp`**（2026-11-14）：半成品只在"进入转换（建 tmp 前）"
  与"转换收尾（失败/取消）"两处被清；世代完好时 `convert_clip` 直接返回，上一轮被打断
  的 `<世代名>.tmp/` 就再没人清（它不在世代命名空间里、也不进清扫候选）。跳过关就在
  返回前清同名 tmp。守卫：`tests/test_frameseq_provision.py::
  test_convert_clip_idempotent_skip_reclaims_leftover_tmp`。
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
- 省电降帧（`idle_low_fps_enabled`）的**活跃锚点每个拓扑只有一处**：overlay 是
  `overlay._user_input_cb` → `IdleFpsGovernor.note_activity`（`pet/overlay_idle_fps.py`
  执行器；`_wire_host_overlay` 里经 `chain_user_input` 组合），legacy 是
  `PetWindow.mark_activity`。`OverlayShell.mark_activity()` 因此是**有意的空实现**：
  agent_link 的联动事件（`request_link_anim` 等）不是用户活跃，接成"算活跃"会让省电
  在联动/校验繁忙时永不发生（闲置计时被每次事件重置）。行为冻结判据：
  `tests/test_overlay_idle_fps.py::test_mark_activity_does_not_touch_the_idle_clock`。
- Read `docs/STABLE_BUILDS.md` when changing release/build workflows.
- Read `docs/CONTEXT-MENU-RESEARCH-AND-REFACTOR-2026-08-25.md` when changing
  context-menu structure, styling, interaction, or platform behavior.
- Read `docs/SETTINGS-CHANGE-GATES.md` before adding, moving, removing, or
  changing a persistent setting or its settings-page interaction.
- Read `docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md` before touching
  mixed-DPI cross-screen behaviour: `_window_frame` / `_frame_basis` is the one
  conversion basis (`global = origin + local * k`, physical on Windows, logical
  with `k = 1` on macOS), `_host_rects_in_frame` the one per-window rectangle
  formula (the probe world's bounds are its union too — never "logical union of
  `availableGeometry()` minus the window's logical origin", which puts the edge
  in the middle of the neighbour screen; see contract §3.1), and mixed-DPI
  cross-screen is **always on** since 4.5 close-out (2026-11-30, user run-tested it
  on their own mixed-scaling dual-screen): live only while the parent
  `allow_cross_screen` is on, every screen has its own window, and every window's
  basis is trustworthy — anything missing falls back to "pets stay on the startup
  screen" plus one log line. The experimental row is gone from the settings page and
  `allow_cross_screen_mixed_dpr` is a **compat key with zero read points** (kept, and
  registered in `legacy_config_keys`, only so an old `false` on disk is not lost —
  a default flip could not reach installed users whose file already says `false`).
  The per-tick
  handover pass must evaluate each sprite exactly once (evaluating a straddling
  sprite twice hands it back and forth across the seam). **The pet never picks a
  cross-screen target by itself** (2026-11-18 范围裁定，Astra2620）：自主跨屏漫游
  （`wander_reach_for` / `_wander_reach` / `WANDER_SEAM_TOLERANCE_PX` 那一套）是改变
  既有行为的扩张、没有采纳依据，已撤——`allow_cross_screen` 的含义回到"用户手动拖
  过去可以"，不派生"自己溜达过去"。跨屏只由用户的拖拽/抛掷触发，仍走每拍 handover —
  never by assigning coordinates; `PetSprite.standing_rect()` keeps its
  single-rect semantics。代码与契约的收口在 DS2623，本文只记这条约束。
- **合成窗的置顶带内自查（A10，issue #392 第二半，2026-11-18）**：
  `pet/overlay_topmost_watch.py`。事件驱动的重申（显示 / 本进程获焦 / 应用 Active /
  选宠）解决不了"没有事件的那一半"——合成窗带 `WS_EX_NOACTIVATE` 从不激活，被第三方
  置顶工具压到带下后系统不通知。看门狗 1 Hz 读真实 z 序（`EnumWindows` +
  `IsWindowVisible` + `WS_EX_TOPMOST`），**只在「本窗上方存在可见且非 topmost 的窗」
  时重申一次**；上方是**别的 topmost 窗 = 用户意愿，不许抢**。钩子挂在既有
  `TickDriver.add_tick_hook`（不新开线程/定时器），节流在钩子自己身上（99% 的拍子
  只付一次时钟读，实测 0.2 µs；1 Hz 那一拍枚举本机 446 窗 p50 515 µs）。隐藏态与
  用户关掉 `on_top` 时连枚举都不做。探针可注入（`TopmostWatch(probe=...)`），用例
  因此能造"非 topmost 压顶"/"别的 topmost 压顶"两种世界：
  `tests/test_overlay_topmost_watchdog.py`。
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
- **计划模式的闸门在默认引擎上也真的成立（H0-W76，2026-11-18）**：`/plan` 的只读期
  原来只存在于产品的工具注册表（`agent_tools.plan_mode_refusal`），而默认引擎的工具跑在
  Rust 进程里 ⇒ 真机上药丸说「规划中」、`fsWrite` 照写。现在产品在**只读两态**
  （`planning` / `awaiting_approval`）的提交载荷里声明 `planMode: true`
  （`harness_lane._payload_extra` → `harness_context.payload_for`），Harness 把它折进
  `PolicyConfig::plan_mode`，由**既有**那条判据执行（`PolicyConfig::host_switch` →
  `HostSwitch::Plan` → 层 A 拒绝 `HG-PLAN-READONLY`，写/删/执行三档，读照旧）。三条不许
  回退的口径：① 闸门是层 A 的，`--approval allow`（yolo）放不开它；② 同一个判据同时决定
  "要不要把工具供给模型"，所以不会出现"供了却拒"或"没供却报 ask"；③ 计划**正文只有一份
  落点**（`plan-mode/<sid>.json`）——旧引擎由 `submit_plan` 工具喂它，默认引擎由 harness 的
  `plan.update` 快照经 `harness_lane._adopt_harness_plan` 喂**同一个** `plan_mode.submit`，
  所以批准/改一改/放弃与闸门仍是一个状态机，harness 的 todo 不是"第二份计划"。
  规划中和等批准时，回合结束只采纳该回合产生的计划更新；计划卡提交渲染时的版本，
  状态机拒绝过期批准。`plan_approval.py` 通过当前 Harness lane 派发已批准版本，只有关闭
  Harness 时才走旧引擎；批准和启动都不代表任务已完成。
  守卫：`crates/pet-harness/tests/plan_mode_gate.rs`、`tests/test_assistant_harness_plan_mode.py`、
  `tests/test_assistant_harness_plan_mode_e2e.py`（真 `pet-harness` 进程）、
  `tests/test_assistant_harness_plan_card.py`；契约 `contracts/permission.md` P11b。
- **默认引擎上的 `/undo`（H0-W76）**：两处断点——① `turn_journal` 的 id 判据
  （`^[A-Za-z0-9_-]{1,64}$`）把本版 namespaced id（`session:…` / `turn:…`）全判死，现在
  校验用显式白名单 `^[A-Za-z0-9_.:-]{1,64}$`（长度不变），**落盘**再经
  `safe_dir_name` 把 `:` 映射成 `~`（冒号在 Windows 文件名里非法；`~` 不在白名单里，所以
  映射单射，旧 hex 目录名逐字节不变）；② 改前副本原来只由产品的 `rewind_scope` 拍，
  harness 的写一次都不走 ⇒ `pet/assistant/harness_rewind.HarnessRewind` 从 harness 已发出
  的工具行里认出 `effectClass ∈ {write, delete}` 且有规范化目标的那几次、趁副作用之前拍
  （`turn_rewind` 原内核，不新增存储），`harness_lane.on_view` 喂行、`on_terminal` 收口；
  面板 `_undo_target_turn` 在"没有产品消息"时兜底取 harness 那一轮（默认引擎的回合不写
  产品消息）。**边界**：`exec.run` 没有目标路径，它的写本批**不撤**（不猜子进程写了哪）。
  守卫：`tests/test_assistant_harness_rewind.py`、`tests/test_assistant_harness_rewind_undo.py`。
- 写文件授权 `chat_agent_write_trust_mode`（`always` 出厂默认 / `workspace` / `confirm`）：
  它与执行授权是两个键，**不能互相派生**；`pet/config.py::_AUTHORIZATION_RULES` 是
  "键 → cleaner + 缺省值"的唯一真源，`_AUTHORIZATION_KEYS` 由它推出——执行与写各用各的
  cleaner，**缺键取出厂默认、脏值/读失败取最严**（写默认 `always` 是"与引入授权前逐调用
  一致"，不是安全档位；把缺键也当脏值会把升级用户全拒）。运行态只读
  `Config.persisted_get`（`exec_trust.write_trust_persisted`，先落盘、后生效）。全部写面
  经 `agent_write.WRITE_TOOL_KINDS` + `authorize_write_tools` 单点收包（`fs_undo` 豁免）；
  新增写工具必须在表里登记，否则装配判据红。需要询问时由界面注入
  `write_confirmer`（助手面板 `write_confirm.WriteConfirmBridge`：工具线程只投递、GUI 在
  会话区摆一条**页内确认条**（`WriteConfirmStrip`，不再是窗口）、有界阻塞、默认/Esc/回车
  均为不允许、真实鼠标点击才算同意；拿不到宿主面板 = `no_surface`，不许退回弹窗）；
  无确认面（定时任务/headless）必须 `no_surface`
  fail-closed。`write-trust.jsonl` 今天仍不写（默认档每次写会白加一次 `fsync`，无读侧消费者）。
- 助手 steering（K6A，`pet/chat/steering.py`）：队列绑定 turn + session；`claim` 只是占用，
  不是已发出。提交仲裁只能发生在真实 `OpenAICompatibleProvider._open` 的 `on_submit`、
  `urlopen` 之前：取消先胜则零请求、零 sent 并保留补充；commit 线性化后不撤回，sent 与
  retained 必须互斥。事件只在提交后发布，面板终态从队列状态结算，不能靠事件是否送达猜。
  已提交补充按 `U0,S1,A0` 落盘；最终流式迟到补充按 `U0,A0,S1` 保留并至多开一个合并
  follow-up，停止/失败不自动后续。`ChatService._finished` 必须在发信号前固定该 rid 的
  记忆提炼快照，自动后续不得把旧回答配给新输入。普通 AI/角色无 steering 字段时行为不变。
- Headless/coding 终态与轨迹（2026-11-01，`pet/agent_headless.py`、`pet/chat/providers.py`、
  `pet/assistant/turn_trace.py`）：planner 的固定输入必须保留完整当前任务和显式装配的项目上下文，
  48,000 字预算只裁可变工具历史；最终 notes 在总字符（含分隔符）上限内优先保留最新操作/验证。
  SSE 只有收到 `finish_reason` 或 `[DONE]` 才算完整结束，HTTP 正常 EOF 但无应用层终止证据不能报
  completed。兼容例外是非 SSE 的完整 Chat Completions JSON：必须真正交付 message 正文/
  reasoning/usage/finish_reason，不是只免除断流异常；明确 `application/json` / `*+json` 走独立
  4 MiB 有界接收，不先受 SSE 1 MiB 缓冲限制，标错类型的 SSE 可回退既有探测。已交付正文不得重发。
  headless 退出码 0 表示任务完成而非仅仅生成结束：未解决工具失败/拒绝、预算或降级、journal
  不完整/未知调用都退出 1。`operation_id` 对写操作包含路径与正文/补丁的摘要（正文永不落盘），
  只有完全同一操作的后续明确成功可清旧失败；同文件不同改法、无关联 ID 或超限不能洗白。
  `pet/assistant/turn_journal.py::unresolved_tool_failures` 是 GUI 与 headless 共用的唯一清账判据，
  累计失败数保留作审计，超时/拒绝也只看未解决调用。明细省略但总账证明零失败/零未知可成功；
  省略区有失败或未知时保守失败。`pet.turn_trace/1` 的 `calls/counts` 仍是展示清单，
  精确总账读附加的 `totals`，明细省略看 `omitted_calls` 与 `details_complete=false`，不能拿前 24 条
  展示项计算全程失败率。守卫：`tests/test_harness_p1_*.py`。
- 审批应答按**五维全身份**校验（2026-11-14，D4.5-A2）：服务端 `approval.respond` 要求 `identity` 的
  `sessionId/branchId/turnId/operationId/requestId` 与 pending 条目自带的作用域**逐项相等**，缺任一维或任一维
  不同都回 `-32042 not_attached`，且**不消耗**那条 pending（答复了别人不能把真正的等待者作废）。因此产品侧任何
  应答都必须从 `ApprovalRequest`（`identity.turnId` + `operationId` + `requestId`）取全，不能只传 requestId。
  这是显式的契约变更（`contracts/ipc-v1.md` 方法表 + `ipc.schema.json` 的 `approvalRespondParams.identity` 必填 +
  `contracts-semantic-baseline.json` 摘要），不是静默收紧；守卫 `crates/pet-rpc/tests/protocol.rs::
  an_approval_answer_missing_any_identity_dimension_is_refused`。
- 取消裁决记录走事件流、由客户端读（2026-11-14，D4.5-A6 收尾裁决）：被取消的回合在 `turn_terminal` **之后**
  再发布一条 `cancel_resolution` durable 事件（19 字段 `cancelPayload`，按 `identity.turnId` 关联回合；
  `events.schema.json` 与 `turn-lifecycle.schema.json` 的载荷来自同一份 Rust 声明）。客户端读侧：
  `pet/harness_client/projection.py` 的 `SessionProjection::cancel_resolution(turn_id)`（吸收而不当成迟到事件）
  与 `pet/harness_client/client.py::cancel_resolution(identity, turn_id=...)`（`event.fetch` 有界翻页）。
  三条纪律：① 不另造 RPC 摘要、不塞 `SessionTerminalData`，客户端读到的就是 durable 那份对象；② 非取消回合
  不得凭空出现，`None` 只在**读成功且确实没有**时返回；③ 不可读（RPC 失败、缺字段、页数内没读到高水位）
  一律抛错——"读不到"不等于"没有问题"，`owner_destroy` 的 `executionQuiescent=false` 也不得被投影成静止。
  守卫：`tests/test_harness_client_cancel_resolution.py`、`crates/pet-harness/tests/serve_cancel_resolution.rs`。
- 结果未知的调用只能由**人**核对关闭（2026-11-14，D4.5-A1；机器证据例外见下条）：恢复只写 `unknown` +
  `manual_required`（`crates/pet-loop/src/recovery.rs` 不再自己写 `reconciled`），唯一人工入口是
  `operation.reconcile`（`pet/harness_client/client.py::reconcile_operation`，identity 必须给全
  `sessionId/branchId/turnId/operationId`；`reconcileOwner=user` 与 `attestation=user_attested` 是方法常量）。
  三条纪律：① 用户核对**只**表示"我已核对/我承担确认"，不得呈现为 `committed`/`verified`：
  `tool_result.outcome` 保持 `outcome_unknown`/`audit_only`，`HarnessProjection` 只多一栏
  `ToolRow.user_attested`，旧折叠把 `resolvedState=committed` 映射成 `succeeded` 已撤销；② 核对不重放原
  operation（`unknown → started` 仍被写入门禁止，核对也不产生任何模型请求）；③ `can_continue` 只在这一回合
  没有待核对项时为真（`reconcile_pending` 按 `identity.turnId` 过滤，旧卡不能解冻新 turn），A6 的冲突分支租约
  也只在该回合未知清零后由 `release_claim_after_manual_reconcile` 释放。产品面：终态先出
  `pet/assistant/reconcile_card.py` 的卡（点名 operation/工具/目标/回合，必须写说明，三选一默认"仍未知"），
  再谈「继续」；`continuation_text` 分写"用户自述"与"仍未知"，重启后 `open_session` 同样出卡。
  守卫：`tests/test_harness_reconcile_surface.py`、`tests/test_assistant_reconcile_card.py`、
  `tests/test_assistant_harness_reconcile_e2e.py`、`crates/pet-harness/tests/manual_reconcile.rs`。
- **只有只读证据能替人关闭，而且只有白名单上的一档**（2026-11-14，D4.5-A1 机器证据接线）：恢复在同一趟里先做
  一次只读核验（`crates/pet-loop/src/evidence.rs`），四种回答各记一条审计、互不合并 —— `matched` /
  `mismatched`（存在但不符）/ `inconclusive`（存在但读不到：IO、权限、不是普通文件、durable 行解不开）/ `missing`
  （没有可读的证据）。**"读不到"不许记成"不符合"**。只有 `matched` 且操作在白名单上（`fs.read`/`doc.read`/
  `fs.list`/`fs.search`/`fs.glob`，全 `EffectClass::Read`）才由 `reconcile_with_evidence` 关闭，写法恒为
  `reconcileOwner=current_process` + `evidenceRef` 必填 + **`attestation` 为空**，审计 kind
  `operation_reconciled_by_evidence`（与人工的 `operation_reconciled` 分开）；`idempotency_key_lookup` 只查本 store
  自己的 durable 结算记录，不接外部系统。两条判据的可证边界：`file_version_check` 只记录 pre-write 一版，所以只证
  "目标仍是那一版 ⇒ `not_executed`"；"字节变了"推不出"这次操作写的"，按 `UR-FILE` 第三行落 `manual_required`。
  写入门（`crates/pet-kernel/src/event.rs`）与 `events.schema.json` 同一条规则：机器方法必须带 `evidenceRef`、
  `resolvedState ≠ unknown`、`reconcileOwner ≠ user`。产品面两栏两措辞互斥：`ToolRow.machine_evidence`
  （+`machine_evidence_ref`）与 `ToolRow.user_attested`，`continuation_text` 分写"机器只读核验"与"用户自述"。
  守卫：`crates/pet-harness/tests/machine_evidence.rs`（四态 + 白名单 + 写入门 + 与人工并存）、
  `crates/pet-kernel/src/event.rs::tests::a_machine_reconcile_must_name_the_evidence_it_read`、
  `tests/test_harness_reconcile_surface.py` 的两条机器/用户反向守卫。
- IPC 客户端必须自己保活，且断链原因必须到达调用方（2026-11-13，`pet/harness_client/client.py`）：
  服务端的 `partialFrameTimeoutMs`（30 000 ms，契约 §9.1 / F8）数的是**入站**静默，
  一个回合里"只收事件、不发请求"的半分钟就是它眼里的半帧——实测 `session.submit` 之后
  30.04 s 收到 `{"id": null, "error": {"code": -32032, "data": {"framingCode":
  "framing_incomplete"}}}`，回合被砍在 32 s（D4 冻结包 P1）。`limits` 是服务端权威（H11），
  所以客户端自己每 `HEARTBEAT_INTERVAL_S` 发一次 `ping`，超时就把连接判死（与
  `research/upstream/dim` 的 `daemon.ping` 同一做法），**绝不靠调大服务端窗口解决**。
  同一条链上还有两个"静默"要守住：① `id: null` 的错误帧是连接级故障（服务端只有
  `report_frame_error` / `report_timeout` 两处，都是 `closes`），不许当"从不在飞的 id"
  丢掉——丢了调用方既看不到原因、也等不到那个不会来的 EOF；② `serve --stdio` 的连接读
  是 tokio 取消不了的阻塞 stdin 读，`Runtime::drop` 会等它，所以连接结束后必须
  `shutdown_timeout`（否则进程攥着 store lease 不退，下一个实例报 already running）。
  守卫：`tests/test_harness_client_liveness.py`、`crates/pet-harness/tests/serve_stdio_lifecycle.rs`。
- 助手任务终态与交付（2026-11-01，`pet/assistant/terminal_report.py`、`panel.py`）：provider
  `completed` 只说明生成结束，不等于任务成功。job、桌宠镜像、后台通知与当前轮状态行必须由同一份
  TurnFold + 交付 `resolved/code` 得出最终 verdict，并在回复写盘与 journal 交付屏障后落地；无
  journal 也要等 store flush，缺 fold 不能授权成功。工具未解决失败、截断、降级、拒写不得报完成；
  自动 follow-up 不得抢占旧轮句柄，旧轮屏障不得覆盖新轮镜像，迟到停止由实际 stopped/finished
  路径统一结算。补充消息被 writer 拒绝时不消费 pending、不派发 follow-up。
- 父任务请求池拒绝由 Harness 写 `failed · budget_parent_exhausted`。历史保留结构化 `reasonCodes`；实时、历史和通知经 `harness_projection.product_reason_codes` 读取 `terminal_report`。仅修复前录下的 `provider_error` 且 `detail` 等于已知父预算拒绝原文时，读侧兼容为专用码；不改终态或库中封套，不解释其他自由文本。
- **助手在同一回合推进目标**：启动参数 `--turn-checkpoints` 启用串行检查点，不注入请求次数上限。调用方显式请求上限仍有效；墙钟默认与产品看门狗出自同一值。资源耗尽和用户叫停不会触发自动开新回合。
- **"没有人判过"与"判过没通过"是两个码**（2026-11-14，D4.5-A8；Harness 侧
  `crates/pet-loop/src/lib.rs::finish_inconclusive`，产品侧
  `pet/chat/terminal_reason.py::REASON_VERIFICATION_INCONCLUSIVE`、`terminal_report._TEXTS`、
  `harness_projection.HARNESS_REASON_MAP`、`harness_lane._note_pending_items`）。Harness 终态
  `failed·verification_inconclusive` 说的是"**没有任何独立判据判定过这次工作**"（没声明判据 /
  判据命令不存在 / 环境不可复现 / 验证器自己超时·输出超限·无退出码），它带 `partial:true` 的
  草稿交付、`pendingItems`（点明缺哪条判据、怎么补）与 `partialResultsRef`；`verification_failed`
  说的是"判据判过、而且没通过"，两者**不许共用一句人话**（共用就是把用户的回答判成失败，而它
  从没被检查过）。三条纪律：① 这个码的产品四值仍是 `failed`——它是"没人判过"，不是
  "部分完成"；Harness 的终态**确实有五个**（`harness_projection.TERMINAL_STATES`，2026-11-17
  起）：`completed` 独立核验通过、`failed` 没做成、`cancelled` 你让停的、`budget_exhausted`
  预算用尽没跑完、`delivered_unverified` 已答复交付但没有判据核验过。第五态既不是这个码的
  终态、也不是"部分完成"；部分性由 `partialResultsRef`+`pendingItems`+原因码表达，所以
  **不要**为"部分完成"新造终态。产品账本那层仍是四值（`turn_journal.OUTCOMES`：
  completed / failed / stopped / abandoned），第五终态**刻意不落四值**
  （`harness_projection.OUTCOME_BY_TERMINAL` 里没有它，落空串）——不要给它补一个 outcome；
  ② 面板上"结论"与"要补什么"分两处说：状态行/结论行走 `terminal_report`，`pendingItems` 原文
  挂持久问题行（键 `problem_notice.PROBLEM_VERIFICATION`，下一轮派发时由 `harness_lane._dispatch` 撤掉，
  与 `INCONCLUSIVE_NOTICE` 同一句话），headless 走 `turn_finished.pending_items` 与
  `trace.pendingItems`；③ **未知/空原因码一律"状态未知"，不兜底成任何结论**（闭合轮，2026-11-14 第二次更新）：
  `terminal_report.state_text_for` 的缺省值不再是「完成」，而是「状态未知 · 没有可识别的结论」；
  `harness_projection` 不再用"终态兜底码"把认不出的码翻成「这一轮没做成」
  （`FALLBACK_REASON_BY_TERMINAL` 已删除，改由读侧码 `turn_state_unknown` 表达），原始码经
  `Projection.summary_detail` 进状态行 tooltip 供排查；`notify` 的完成判定只由四值 +
  "有没有更具体的码"决定（`code=""` 与正常结束码才说「做完了」）。所以新增产品原因码时
  **映射与措辞仍必须同批落地**，但漏一半的后果已经安全（落到状态未知，不是假成功、也不是假失败）。
  旧面板读新 Harness 的码仍会走它自己那版兜底 ⇒ **面板与 Harness 必须同版**（发布约束）。
  守卫：`tests/test_assistant_terminal_unknown_code.py`（未知码/空码/跨版本/通知四个方向）、
  `tests/test_assistant_harness_verification_inconclusive.py`（含真面板 + 真 `pet-harness` 两条）、
  `tests/test_assistant_terminal_codes.py` 的两两不同守卫与
  `tests/test_harness_projection.py::test_every_registered_harness_reason_code_has_a_product_mapping`；
  Rust 侧 `crates/pet-harness/tests/verification_inconclusive.rs`。
- **"没有判据"与"判据给不出结论"是两个产品码**（2026-12-10；`pet/chat/terminal_reason.py`
  的 `REASON_DELIVERED_WITHOUT_CRITERIA`、`terminal_report._TEXTS` 与 `UNJUDGED_CODES`、
  `harness_projection.HARNESS_REASON_MAP`）。第五终态 `delivered_unverified` 的唯一原始码
  `delivered_without_criteria`（提交里没有声明 VerifySpec）曾经与第四态的
  `verification_inconclusive`（有判据、验证器给不出结论）映射成**同一个**产品码
  `turn_verification_inconclusive`，而终态直接来自 `terminalState`——于是同一个产品码在
  同一条臂里既对应 `failed` 又对应 `delivered_unverified`，落盘的 `reasonCodes` 解释不了
  差异。现在各占一格：措辞两句不同（`已交付 · 未独立核验` / `已答复，未独立核验。`）、
  档不同（`inconclusive` / `delivered_unverified`，后者在 `NO_ACTION_KINDS` 里，不给
  「再跑一次」），**只是"不许被说成没做成"这一条口径同源**（`is_inconclusive` 认两码，
  它回答口径、不回答身份）。原始码始终留在 `harness_reason_codes` 与 `projection_digest`
  里，用户可见那一行不许出现它。守卫：
  `tests/test_harness_projection.py::test_each_unjudged_code_keeps_its_own_terminal_and_its_own_product_code`
  （含机器码表驱动的 `test_no_product_code_spans_two_terminal_states_without_one_harness_code_behind_it`：
  一个产品码跨两个终态时，必须有一条原始码自己就登记在这两个终态下，泛化桶 `turn_failed`
  是唯一的例外且例外集合钉死）、`tests/test_delivered_unverified_surface.py`。
- **模型能力是一条声明，照片是一条独立通路**（2026-11-14，D4.5-A9；
  `pet/assistant/harness_session.py::capability_args`、`harness_context.build(images=…)`、
  `harness_attachments.image_candidates`、`harness_lane.image_transport_notice`）。三条纪律：
  ① **声明只有一条来源**：产品不猜模型能力，只把用户**已经做过的那条选择**（
  `chat.agent_screen.vision_route`：聊天模型自己看图 / 另配视觉端点 / 没配）翻成
  `--capabilities`——`chat_inline → imageInput:true`、`none →` **什么都不声明**
  （"没配完"与"不支持"是两件事，后者是替用户下结论）。`vision_endpoint` 要分两个来源
  （2026-11-15 W8-P2）：**用户取消勾选、真另配了视觉模型/端点 ⇒ `false`**；只是产品
  替 ds 文本模型把名字换成 `…-vision-exp`（`resolve_vision_model`）、用户仍勾着「视觉
  模型同聊天模型」⇒ **`true`**——那个派生名字是给旧屏幕视觉功能挑模型用的，不是用户对
  聊天模型说过的任何一句话（A2：能力不由模型名推断），而 Harness 里只有聊天模型这一个
  模型。修前这一格声明成 `{"imageInput": false}`，与实测相反（同一端点同一模型 4×4 图
  答对、夹具 plate 答对，`evidence/45/H0-D-REAL-MM-RESEARCH` §2.4）。其余能力
  （`toolCalling`/`thinking`）产品侧没有用户可见声明，一律不写；Harness 对未声明项
  **保持既有行为**（工具照发、思考照要），只对**明确不支持**收窄——否则所有没声明过的
  部署会立刻失去工具。② **图片不是"摊成文本"**：staged 副本以
  `{kind,path,bytes,sha256}` 进 `payload.attachments`（与 `payloadDigest` 同一份摘要绑定），
  Harness 按声明决定发真 `image_url` 还是给模型一句点名路径的占位；产品**不判格式、
  不读图片字节**——候选只按后缀挑（`image_candidates`），mime 由 Rust 按**魔数**定，
  认不出就按名字拒发。所以 `unmapped` 只留给"拿不到工作区副本"的那一轮。
  ③ **发没发必须当面说**：`image_transport_notice(count, declared)` 是那两句话的唯一出处，
  未发那句必须给出可操作下一步（改视觉路由），否则用户会以为模型看过那张图。
  守卫：`tests/test_assistant_harness_capabilities.py`（声明三态/出厂默认那一格/载荷形状/
  `unmapped` 退路/通知措辞/超窗终态人话）。超窗终态是独立产品码 `turn_context_overflow`
  （`pet/chat/terminal_reason.py`），措辞与「完成」「这一轮没做成」「压缩后答成」三句都不同。
- **图片没以原生视觉送出时，先跑一次本机 OCR，再把"模型拿到了什么"当面说清**
  （2026-12-10，`pet/assistant/image_ocr.py`、`image_degrade.produce_ocr_text`、
  `harness_lane._prepare_image_degradation`、`agent_headless._image_notice_facts`）。
  四条不许回退的口径：① 只有声明是 ``True`` 才是原生视觉，那一档**一次都不跑** OCR
  （模型真的拿到了图，再塞一段"从图里认出来的字"会让它以为图没送到）；``False`` 与
  ``None`` 都是"图片不发"（Harness 对未声明的缺省同样不发），两档都降级。② OCR 跑在
  **准备附件那条 worker 线程**上（一批图一个识别子进程，最多 4 张 / 单张 8 MiB /
  20 秒），识别出来的文字带 `image_degrade.LABEL_OCR_TEXT` 进本轮正文，图片引用照旧进
  `payload.attachments`——发不发仍由声明决定，产品不假装视觉生效。③ 降级闭集加
  `empty_text`（识别跑过但没读到字，与"没有 OCR 能力"是两句话），失败一律落
  `unavailable` 并带原因，**不许**落成 `ocr_text`。④ 坏图/超预算/提交失败三档必须可达：
  坏图的判据在**候选**上算（`harness_context.image_facts`：总数取候选与引用的较大者），
  不许在幸存者里算出 0；提交失败与终态 `turn_context_overflow` 到达时要**改口**，
  headless 也走同一句（`_image_transport_text`），未声明那一轮不再一个字都不说。
  云端可选档 `pet/assistant/ocr_cloud.py` **没有生产接线**（`pet/` 零调用、无设置开关），
  注释按这个事实写。守卫：`tests/test_assistant_image_ocr_fallback.py`。
- **视频声明不是传输能力**：当前四种连接协议均无视频附件传输；模型设置只读回显原视频
  三态并解释原因，不改档、不补未知声明。`tests/test_assistant_video_transport_matrix.py`
  同时守设置禁用与发送边界。
- **附件账本记两份事实，删除要真的收回磁盘**（2026-11-14，D4.5-A11；
  `pet/assistant/attachment_ref.py`、`attachment_store.py`、`harness_attachments.discard`、
  `panel._discard_session_attachments`）。三条纪律：① 账本里每条引用同时有**源文件**那份
  （`digest`/`path`/`size`）与**staged 副本**那份（`staged_path`/`staged_digest`/
  `staged_size`/`staged_root`），外加 `mime` + `mime_source`（图片按**魔数**、其余按后缀、
  推不出即空=未知）与 `file_id`（`attachment:<24hex>`，与路径无关）。**旧记录七个新字段一律
  读成未知，不许拿磁盘现状补算**（`verifiable`/`retry_path` 语义一位都不能变）。
  ② "回合没了"只有**一个**原语：`discard_turns`（点名回合）与 `discard_session`（整会话：
  副本 + 账本文件 + 剪贴板快照），会话删除与清空对话都调它；**不跟 junction/symlink**
  （`os.path.islink` 对 `mklink /J` 返回 False，必须另看 `st_file_attributes` 的
  `FILE_ATTRIBUTE_REPARSE_POINT`）、只按账本里的 `staged_root` 找副本（不猜当前
  `chat_agent_write_root`）、幂等、删不掉挂**持续可见**的问题行并把 `DiscardResult` 留给
  读数的人。面板这一侧只剩「调用 + 记住结果」：编排与措辞在
  `pet/assistant/attachment_lifecycle.py`（不认 Qt、不认面板状态）。③ 面板与 headless 读**同一份**
  `attachment_store.provenance_report()`
  （headless 进 `trace.attachments`），别各拼一份。④ **工作区级的 pin 记着声明者**：附件根
  和 `.stage-state.json` 是**整个工作区**共用的，一个工作区里可以同时开着好几个会话，所以
  `harness_attachments.pin(owner=...)` 只收那本账的键（会话 id），`release_stale_pins(owner=...)`
  只撤**自己声明过**的那几条——别人的 pin 是别人的引用声明，撤了它那份副本几轮之后就会被当
  旧副本收走；没有 owner 的旧记录读成「认不出」，按「宁可多留」处理（本账 re-pin 同一条时补上）。
  守卫：`tests/test_assistant_harness_attachment_safety.py`、
  `tests/test_assistant_attachment_ledger_wiring.py`、
  `tests/test_assistant_attachment_provenance.py`、
  `tests/test_assistant_attachment_cleanup.py`；资源采样
  `evidence/45/a11-attachments/run_attachment_resources.py`（固定 200 ms 采附件树的
  文件数/字节数，并证明 `MAX_STAGED_TURNS` 挪了磁盘事实会跟着变、删除后回落到 0）。
- **两套聊天窗删会话都先过同一个确认框**（2026-11-14，issue #447）：会话删除是**真删**
  （`SessionStore.delete` 连 sidecar 一起删，没有回收站也没有撤销）。`SessionController.delete_sessions`
  确认前只做无副作用读取；可读目标共用 `chat/delete_confirm.DeleteConversationDialog`，确认后重读目标。
  取消 / Esc / 关闭确认框不删除、不换会话、不停止在途请求。若当前目标已被外部删除，不再弹框，
  立即作废回合并切到有效会话；若无法读取则提示失败、不隔离或重写文件、不冒称已删除。
  当前会话、角色和回合锚点由每窗的 `SessionController` 独占；列表排序和内容渲染是视图投影，
  两套皮肤不共享全局活动会话。切换/关窗先作废请求 ID 再停服务；迟到正文只能追加到仍存在的会话，
  不允许用旧快照重建。worker 完成只交付候选正文；现代窗排空、经典窗收到全文后，控制器按用户消息锚点追加并核实该批写盘票据与回复 ID，再发布一次记忆与广播。快捷气泡和文件解读共用同一写盘回执；快捷气泡接受追加后即更新公开会话，记忆、广播和最终呈现仍等回执。切角色撤销旧请求的内容交付，不撤销服务按旧请求 ID 发出的 `stopped`。助手把旧轮的记忆回调带进既有交付屏障，同步续发不替换旧轮的原话。识屏返回 writer 入队结果。外删后的 worker 终态只通知控制器收尾，不投递正文或触发记忆提炼；worker 已退出但 Qt
  终态尚未处理、或现代窗仍在排空回复时，识屏同步拒绝插入当前会话。应用退出先结算聊天窗已完成的回复（即使
  桌宠呈现窗已关闭），再由会话 writer 按 `.json`、`.meta` 的顺序排空并永久关闭。
  双拓扑共用 `AppShell` / `services/app_exit.py` 的一次性收口：Qt Quit 在 Qt 遍历关窗前
  执行，`aboutToQuit` 兜底；`SessionWatcher` 只把原生会话结束与 `commitDataRequest` 当
  作关机信号。服务自身的退出槽仍保留。守卫：`tests/test_app_exit_order.py`、
  `tests/test_chat_legacy_delete_confirm.py`、`tests/test_chat_windows_share_controller.py`。
  助手在途回合追加消息也核对会话身份和原用户消息锚点；writer 关闭时，仍有效的会话只在当前窗口保留
  未落盘的补充及错误正文，不重建已删除会话，不触发成功交付。守卫：`tests/test_assistant_steering_panel.py`。
- **「清空当前会话」也是不可逆动作，同样先过确认框，但措辞必须说清是「清空」**（2026-11-14，
  #447 的同类另一半）：`SessionStore.clear` 清消息后立刻保存，没有回收站也没有撤销，所以
  `SessionController.clear_session` 也要弹 `DeleteConversationDialog`（**同一个类**，靠它的可选
  文案参数换字）。与删除的语义差别是"对话还在、内容没了"，因此正文必须写「记录不可恢复」+
  「对话本身保留」，**不许照抄**「删除后，该对话将不可恢复」——两种不可逆动作说成同一句话，用户
  没法判断自己点的是哪一个。取消 / Esc / 关窗一律什么都不清。守卫：
  `tests/test_chat_legacy_clear_confirm.py`。
- **「清空」这句文案与这张框只能有一份**（2026-11-14，本条的收窄）：文案在
  `pet/chat/clear_confirm.py::confirm_clear_current_session`；确认框构造、`exec` 和释放都由
  `pet/chat/delete_confirm.py` 负责，两套皮肤经控制器和共享视图调用。
  两套皮肤各写一遍、改一处漏一处，就是"经典窗那半个入口漏了确认"的成因；现在谁要改措辞只能
  改那一处。守卫：`tests/test_chat_clear_confirm.py`（点现代窗真按钮 + 断言两窗文案逐字相同）。
- **记忆条目也是用户内容，单条删除与「保留左/右」同样先过确认**（2026-11-14，同一类缺陷的
  另两个面）：`ChatMemoryDialog._delete_entry`（列表行末「删除」）与 `_keep_side`（疑似冲突
  的「保留左/右」会删掉另一条）都直接调 `MemoryStore.remove`——**真删**，`undo_dream` 撤不
  回来（它只撤一次整理，整理之后有任何变化就拒绝）。文案各说各的：单条删除说「删掉这条、不可
  撤销」并把正文原样写进框；冲突行说「保留的那条留着、这条会被删掉」。`tests/conftest.py` 的
  autouse 夹具会把 `QMessageBox.question` 换成返回 No 的桩（CI 防卡），**不影响产品语义**：
  需要真模态框的用例像 `tests/test_chat_memory_delete_confirm.py` 那样在导入期抓住真的那个再
  换回来。守卫：`tests/test_chat_memory_delete_confirm.py`。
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
- **Character-pack install root (4.5.0 B line, 2026-10-26).** `pack_runtime.characters_root()`
  is the **write root** and now prefers the program's own directory
  (`<exe dir>/characters` frozen, `<cwd>/characters` in a dev tree) — the user-data
  directory is only the fallback, taken when a real write probe (mkdir + `open("xb")` +
  unlink, **never** `os.access`, and never `tempfile.mkstemp`, which loops on an
  ACL-denied directory) fails. The verdict is cached **per process** (`_ROOT_CACHE`):
  a drifting root would split one character across two directories, so the cache is a
  contract, not an optimisation. `pack_runtime.install_roots()` is the **read-side**
  set — `[write root] + catalog.external_character_dirs()` deduped by real path, and
  exactly `[write root]` when `PET_PACK_DIR` is set (an override must not pull the
  developer's real packs into a test). Everything that enumerated one root now walks
  that set: `installed_packs`, `pending_deletions`, `list_requested` and
  `cleanup_requested` (each root gets the same containment checks — there is **no**
  cross-root target derivation). `_inside_characters_root` accepts a pack under **any**
  install root, still requiring exactly `<root>/<id>/<version>`. Consequence: packs a
  user already has in the user-data directory keep being listed (badge `· 旧位置`) and
  stay deletable and disable-able — dropping them from the list would have made every
  existing user's library look empty while the pets kept animating. `README.md` states
  the user-visible rule; `tests/test_pack_location.py` is the guard.
- **Character-pack download contract (4.5 B4, 2026-11-14).** 四条不许回退的口径：
  ① **来源解析**：`updater.resolve_github_asset` 把 `github.com/.../releases/download/...`
  换成签名 CDN 直链（`api.github.com` → 302 → 可信 CDN 域），`download_asset` 的候选表里
  **永远保留原 URL**——解析失败/不在可信域/那条线路也不通就逐字节回落到它（同一个
  asset、同一份 size+SHA-256，`tests/test_pack_download_hardening.py` 证明两条路字节相同）；
  ② **坏清单条目逐条跳过**：`pack_download.parse_registry_report` 返回 `(合法条目,
  跳过原因)`，只有**全部**条目都坏才整体失败（顶层 schema/数组不可信仍然整体拒）；
  ③ **416 有界从零重启一次**：续传被服务端拒（`Range` 不满足）时丢弃半成品从 0 重下，
  只允许一次，第二次 416 报可读原因；`Content-Range: bytes */N` 与本地长度一致才当"已下完"；
  ④ **关窗生命周期**：`character_packs_page._DownloadJobs` 在对话框 `finished`（accept/
  reject/X/Esc 都走它，切页签不走）时**先取消再按共享 deadline 有界等待**，到点还活着的
  计进 `timed_out` 并写 warning，**不许**当成"已完成"；半成品保留供续传。
  保留项（不许被上面四条替代）：镜像回退、单流 Range 续传、安装事务
  （journal/rollback/roll-forward）、延迟删除、多根 `install_roots`。明确不做：分段下载、
  TTFB 竞速、第二套 sidecar、QThread 框架。
- Action-sound priority (`pet/action_sound.py`) is resolved by one `decide`
  implementation; queued playback re-checks enabled/quiet/speech/music/click before
  emitting and returns its throttle reservation when blocked. The speech-busy
  provider is injected as `OverlayShell.on_audio_channel` from `AppShell`; never
  read `shell.app.voice_chime_service` (that object is the QApplication). Legacy /
  stream-capture topology has no *sprite* start seam; its start point is
  `PetWindow._switch` (after `movie.start()` is accepted), wired by
  `pet/services/window_wiring.py` through the same `action_sound_wiring` module and
  the same `decide`, so the switch is live in both topologies.
- 动作音效的**导入**与**逐段试听**（2026-11-18 H0-W67，issue #344b；契约
  `docs/ACTION-SOUND-PACK-CONTRACT.md` §九）。三条不许拆的口径：① **导入只写用户自定义
  覆盖层** `<Config.dir>/sounds/actions/`（`pet/action_sound_pack.py`），不往角色包里写——
  那是 `pack_download` 的写入面，两套写入者同写一棵树迟早对不上账；包格式与运行时读的
  `manifest.json` 是**同一个**（仅消费 `schema`/`mappings`，schema 仍 1、零迁移；
  旧 `pack` 等未知字段惰性忽略）。常显版本/来源索引审计区与专属 pack 版本扩张已撤；
  保留导入结果、来源说明、逐段试听及音效 provenance/原有包规则，不承诺索引导出。
  ② **只收 `.wav`，且"不收"必须说出口**：导入逐条进 `ImportResult.rejected/.ignored`，
  运行时把素材目录里的 mp3/ogg 写进 `SoundIndex.problems`（`unsupported_audio_problem`）——
  修前是静默跳过，用户只看到"放进去了还是没声音"。③ **试听走唯一出口、不记账**：
  `pet/action_sound_audition.py` 的构造面里没有 config、没有 player（结构上够不着），
  发声只经 `click_sound.play_sound`、停止只经 `click_sound.stop_all()`；**不许**把试听接进
  `ActionSoundPlayer.on_clip_started` —— 那会让一声试听吃掉 `CLIP_COOLDOWN_S` 8 秒，
  表现为"试听完桌宠就不响了"。设置页那一块整住在
  `pet/settings_domains/sound_pack.py`（`modern_settings_dialog.py` 该批余量 0、一个字节没加；
  2026-11-27 C 线第三刀后现行 2621 / 2671、余量 50，见本文件预算表的 `pet/modern_settings_dialog.py` 行）；
  "哪一包算数"的判据只有 `character_packs_page.sound_target_dir()` 一处
  （「角色与素材」页与试听面板共用）。
- 动作音效的索引缓存**自己保鲜**（`pet/action_sound.py`）：`INDEX_TTL_S = 5.0` 到期后先比
  一次便宜的变更戳（`ActionSoundPlayer._stamp()` 只对 `SoundIndex.sources` 那几处路径
  `stat`，路径由 `watch_paths()` 产出：两个素材目录 + 两个清单文件 + 清单声明的每个映射
  目标及其最近的**存在**上级目录），真变了才整扫；`refresh()` 只是"要立刻生效"的
  主动出口。为什么：素材目录的变化没有任何通知链，旧实现按 `key_for()` 缓存后**永不复核**
  而 `refresh()` 在全仓零调用 ⇒ 用户按 `docs/ACTION-SOUND-PACK-CONTRACT.md` 把
  `sounds/actions/<动画名>.wav` 放进配置目录后，到重启前一声不响。同一处不许再把空索引
  交给 falsy 合并（`_index_for(...) or SoundIndex()` 会把 `problems` / `sources` 一起换掉，
  而 `status()` 是模块文档写明的诊断面）。
- 动作音效的两个拓扑口径（`pet/action_sound_wiring.py`）：`_main_config(shell)` 是"宿主的
  配置面是哪个对象"的唯一答案（`_config` 优先 ⇒ overlay 取值逐位不变；退化读 `cfg` ⇒
  legacy 的 `SlotRoutedConfig` 把全局键路由到同一份主配置），`quiet_active` 转发给
  `window_alerts.quiet_suppressed` 而不再自己写一份缺省/异常兜底。为什么：legacy 宿主
  （`PetWindow`）**没有 `_config`**，旧代码那个 `AttributeError` 被裸 `except` 吃成出厂默认
  `True`，于是用户关掉「全屏也算免打扰」后 legacy 仍按全屏静音（overlay 同场景正确）。
  legacy/stream-capture 的开关现在也是活的：起播点就是 `PetWindow._switch`
  （`movie.start()` 确认接受之后），接线在 `pet/services/window_wiring.py`
  （每窗创建/切角色共用那处），播放器挂在窗口的 `_action_sound` 上、判据仍是
  `_main_config` 与 `window_alerts.quiet_suppressed` 这一份——窗口上**没有**第二份
  配置视图。守卫 `tests/test_action_sound_legacy_window.py`。
- `pet/pet_sprite.py` 的两条起播/上屏判据。① `bind_clip` 只在 `clip.start()` **确认接受
  之后**才 `_notify_clip_started`（没有 `start` 的播放器按既有 F6 契约算接受，照旧报一次）；
  通知的消费方 `ActionSoundPlayer` 提交即预留，被拒的那次会白响一声并吃掉
  `CLIP_COOLDOWN_S` 8 秒，紧接着真起播的那次反而无声。② 帧签名除帧号外还含"这次上屏的是
  **哪一张源帧**"（`_source_frame_origin`：优先播放器自报的显示槽帧号
  `FrameSeqClip.displayedFrameNumber()` = `_img_frame`，后端不自报时退回源图
  `cacheKey()`，两者都没有如 GifClip 才没有这一维），`_rebuild_pixmap` 另有一道"显示槽
  还没追上播放位置"的闸门（槽帧号 ≠ `currentFrameNumber()` → 不上屏也不盖章）。为什么：
  圈末/换绑时 clip 的显示槽还停在上一圈末帧而 `currentFrameNumber()` 已回 0，只按帧号判
  就把末帧盖章成帧 0、真帧 0 被快路径吞掉（#373 环缝多停一拍、#378 切回动画的首帧是上次
  的结束姿势）。**只靠"上次源图相等"这一间接判据不够**（P1-02，Astra 2026-10-31）：A→B→A
  时那条记录来自 B，A 的残留末帧不是同一张图 → 绕过闸门被盖章成 A/0，A 的首帧永远是上次
  停下的姿势；判据必须问"槽里是哪一帧"，不能问"和上次那张一样吗"。`_src_key`
  （`_shown_frame_n` 陪它）现在只服务不自报显示槽的后端兜底闸门，仍在三处清：
  `_invalidate_frames`（缩放/DPR 变了必须重建）、`restart_clip`（契约是"作废后必重建"）、
  `close()`；`bind_clip` 刻意**不清**——它就是"画面上还是这张图"的唯一凭证。
  守卫 `tests/test_sprite_retained_first_frame.py`（含两条真走 A→B→A 的用例）、
  `tests/test_pet_sprite_bind_clip_started.py`。
- **音乐识别只有一个判定**（`pet/music/recognize.py`，4.5 D2.1）：`decide(Facts) ->
  Decision` 是纯函数 + 12 行判定表（三档音频证据 × 四档会话证据，逐行钉在
  `tests/test_music_recognize.py`）。唱歌门（`window_alerts.check_music_sing` →
  `detect.is_music_playing()`）读 `Decision.playing`；歌词控制器读同一次判定的
  `Decision.silent`（**有正面证据**的静音才许冻结——"读不到"不许停，否则一次 COM
  失败就把歌词冻死）。修复前两边各判一次：系统静音 / 音量为 0 / 输出设备失效时
  歌词照滚而桌宠不唱。判定表里的"音频证据"仍是**默认端点总峰值**（4.5 D4.5-B1 没有
  改它，也没有改 Table 的任何一格：那需要真实播放器的四态证据才能定，见下）。
  窗口标题源（`pet/music/foobar.py`）认 9 个已登记播放器，标题解析的唯一入口是
  `title.parse_window_title(title, exe, fmt)`
  （剥播放器尾巴 + 判"只剩程序名"），`app_id` 不再能区分来源——用
  `Playback.window_source` / `now_playing.is_window_source()`。
- **不为单一播放器造专属层**（2026-11-18 4.5 完善裁定，撤出 #397 / #415 / #326 的专属面）：
  歌词与播放控制只有两条通用通路——系统媒体会话（`pet/music/now_playing.py` 采样 +
  `skip_track` / `toggle_play_pause`，都是会话上的公开调用）与窗口标题补充源
  （`pet/music/foobar.py`），界面侧复用灵动岛与右键菜单既有那套。被整件撤出的三样：
  "洛雪本地开放服务优先源"（`lxmusic.py` + `lxmusic_enabled`）、"网易云 226×38 悬浮控制器"
  （`floatbar.py`）、"波点曲目源 + 媒体键控制 + 启动项 + 路径行"（`bodian.py` /
  `bodian_control.py` / `bodian_lyrics_enabled` / `music_open_bodian`）——**不默认关、不留隐藏入口**。
  剩下的接缝只有两个且都为空或通用：`foobar.TITLE_OPAQUE_PLAYER_EXES`（"登了注册表但
  不进标题源"的署名位，今天为空）与 `players.PLAYERS`（可启动播放器的唯一键表）。
  要再加一家播放器，先证明通用两条路真的拿不到数据（一次实机样本），再谈新的来源层——
  不许按供应商各造一套采样/界面，也不许模拟键盘媒体键。
  `is_window_source` / `is_supplementary_source` 保持既有 foobar 标记语义（补充源不占 SMTC
  跟踪位）。守卫 `tests/test_withdrawn_45_features.py`。
- **Agent 联动只有四路内置 + 一条自定义通道**（2026-11-18，同一批裁定）：内置是
  `dsh` / `claude` / `cursor` / `opencode`（`AgentLinkManager.AGENT_NAMES` 与
  `config._AGENT_LINK_BUILTIN_KEYS` 同一份），第五路 `external`（快照协议
  `session-snapshot-v1` + 自家 hook 安装链 `external_hook_install` +
  `integrations/dsh-pet-external-hook/`）已整条撤出：它带来的是一条 1.5 s 轮询的常驻
  线程与一套"往配置目录装插件"的安装面，不是既有 `custom_agents` 的复用。
  **不许**用"改名成通用能力"的方式保留它。用户自己写的 `custom_agents`
  （key=external 也算）是**另一条通道**（只读 JSONL、不写外部配置、无授权弹窗），
  四路内置的保留键恢复后那个名字重新空出来，旧条目照旧有效；旧
  `agent_link.external: true` 读回是 `None`，不会启动任何东西。
  守卫 `tests/test_withdrawn_45_features.py`。
- **逐进程音频会话只做窗口标题源的佐证**（4.5 D4.5-B1，`pet/music/audio_sessions.py`
  从作者线 `media.music` 移植）：`AudioUtilities.GetSpeakers().AudioSessionManager`
  缓存后 `GetSessionEnumerator` 枚举（**不许用 `GetAllSessions()`**，它每拍重新
  Activate ≈23ms），按 pid 合并（任一 active 即 active；`muted` 取"全都静音"；峰值取
  最大并夹到 0..1）。采样**跑在峰值探针那条线程上**（`detect._peak_loop` 一拍采两样），
  主线程与歌词链路只读缓存——"只有一条采样链"是结构约束：`audio_sessions` 的 COM
  manager 按线程缓存，换线程就要重建端点并变成两个 apartment。`foobar.read_track_with_source`
  在拿到证据（`audio_available` 为真）时只认"该 exe active 且没被静音"的窗口；
  该 exe **没有**会话行、或证据整体不可用（非 Windows / 缺 pycaw / 探针没跑 / 缓存过期）
  时**行为一位不变**——"看不见"不是"没在出声"，一次独占输出不该把歌词冻死。
  本机实测（真实端点 + 真实会话）两条口径都验证过：被静音的会话仍报 `active` 且
  `GetPeakValue()` **不变 0**（所以 `mute` 是独立一维，不能拿峰值代替）；停止播放后
  会话留在 `inactive`。诊断面 `pet/music/diagnostics.py`（渲染纯函数 + 有界采集）由
  设置页「识别诊断」按钮与 `scripts/music_probe.py` 共用同一份格式，去隐私（只留文件名）。
  守卫 `tests/test_music_audio_sessions.py`、`test_music_audio_evidence.py`、
  `test_music_window_audio_gate.py`、`test_music_diagnostics.py`。
- 歌词质量闸（`pet/music/lyric.py`）：QQ / lrclib / 网易云**都**过 `_as_lyrics()`，任何源
  不许自己拼 `Lyrics`（lrclib 曾经绕过它，于是纯音乐占位文案被当真歌词、`parse_lrc` 出 0 行
  的空壳 `Lyrics` 冒充命中）。罗马化转写（拼音 / 日文罗马音）由 `_looks_romanized` 判
  （无中日文 + 拉丁文本 + 声调强信号，或多数行带弱信号且样本 ≥3 行），排序上排在原文之后、
  只有它时才用；且只有转写时 `fetch_lyrics` 的收尾再多等一会儿（`_only_romanized`）——只改
  `_best_found` 的键是修不好的，拼音版先到就会提前结束整次取词。`_CACHE_VERSION` 因此升到
  **3**：修复前胜出过的拼音版已经落盘，不作废旧缓存就会一直读中它。已知取舍：不带声调的
  拼音与英文歌词在字符集上不可分，故不判（判据真值表在 `tests/test_lyric_quality.py`）。
  缓存回读同样要过质量判据（#460）：条目落盘 `source_title`/`source_artist`（**源自己回报**
  的曲名/歌手，不是请求值），`_read_cache` 把它当"又来了一条候选"交给 `_rank_candidates`
  再判一次，判不下来就按 miss 交回 `fetch_lyrics` 重取——否则一次错误命中（同歌手另一首）
  落盘后会被永久复用。**不升版本**：v2 是已发布版本写的、v3 已让它们全部 miss；缺出处的
  条目照常命中（不可复验 ≠ 不可信，否则等于再作废一次全部旧缓存）。lrclib 一问一答、没有
  候选可比，故不记出处。守卫 `tests/test_music_lyric_cache_validity.py`。
- **网页搜索/抓取**（`pet/chat/web_search.py`）的出网只有两处缝（`pet/chat/network_policy.py`）：
  `RESOLVER`（域名解析，`check_url` 在**拨号之前**用它判公网性）与 `_open(opener, request,
  timeout)`（**唯一拨号**，GET 的每一跳与 `dial()` 的搜索 POST 共用）。缝内就是三条路：
  `web_search` 的 GET（`fetch_with_retry`→`fetch`→`_open`）、搜索 API 的 POST（`dial`→
  `_open`）、`web_fetch`（同一条 `fetch`）。**别读成"全应用统一出口"**——不在缝内的是
  `pet/updater.py::trusted_urlopen`（更新器/素材包下载的出口，`pet/pack_download.py`、
  `pet/character_packs_page.py` 也走它；守卫基线里唯一显式豁免，逐条理由见
  `_TOP_LEVEL_DIAL_EXEMPTIONS`），以及
  `pet/music/lyric.py`、`pet/tts/doubao.py`、`pet/weather/__init__.py` 这类自己造 opener
  拨号、`pet/vision.py` / `pet/island/` / `pet/voice/` 直接 `urlopen` 的既有出口。
- **网络公共层**（`pet/http_util.py`，4.5 B5 起）：`urlopen`（通用请求：先按系统代理、
  传输失败改直连）与 `dial`（**模型主链路的唯一连接出口**，`providers.test_connection` 与
  `OpenAICompatibleProvider._open` 都只经过它）共用同一套机制，四条口径别拆开：
  ① **每次换路都重建 `Request`**（`clone_request`）——`ProxyHandler` 会就地改写
  `host`/`selector`，复用同一个对象"改直连"等于再拨一次代理（2026-11-14 实机：死代理下
  这条路一直是死的，服务端一条请求都没收到）；② **换路要过重放边界**
  （`may_switch_route`）：幂等方法可换路，非幂等方法只在"能证明一个字节都没发出去"
  （连接建立阶段失败）时才换路，请求体不可重放（文件对象）同样只认这条；③ **直连钉子有
  期限**（`DEFAULT_DIRECT_PIN_SECONDS=45`）：过期即恢复"代理优先"，钉着直连却直连也失败就
  清掉结论；④ **安全重定向只有一份**（`SafeRedirectHandler`：限跳数与
  `network_policy.MAX_REDIRECTS` 同口径、禁 https→http 降级、跨源剥
  `Authorization`/`Cookie`/`Proxy-Authorization`/`x-*`；`updater._TrustedRedirect` 只是给它
  接一个"https + 可信主机"的白名单判定）。`dial` **不叠加传输层 5xx 重试**（5xx 是服务端
  对这次请求的答复，换路=第二次计费），也不改进程级"固定直连"结论；`cancelled()` 为真时
  一次都不许再发。B 层观察面因此从 `urllib.request.urlopen` 改到 `http_util.dial`
  （`scripts/agent_acceptance_live.py::_RequestTap`），测试替身同理
  （`tests/test_http_util_route.py` / `test_provider_connection_exit.py`）。
  守卫 `tests/test_network_policy_egress_seam.py` 按它的 AST 口径只判"自己造 opener 再拨号"
  这一形态（链式 `build_opener(...).open(`，与"先赋值再 `变量.open(`"的拆写），扫
  `pet/chat/`（递归，除 `network_policy.py` 自身）与 `pet/*.py`（**只一层**）：`pet/` 子包、
  以及范围内直接 `urlopen` 的模块都不判红；`pet/*.py` 那层基线 `{"pet/updater.py": 1}`，
  只许变少。
  为什么：验收 A 层要能证明"零外网流量"，而替身只能替换**产品自己的**缝——换
  `urllib.request.urlopen` 换不掉进程级 opener（`install_opener` 一旦用了就会把所有模块一起
  改道，且没有还原点），只会让 `scripts/agent_acceptance_scenarios.py::TransportMock` 变成
  假绿（它现在替换的就是这两处，外加 socket 层兜底复核）。要新写网络工具先想清楚属于哪个
  缝，不要新造第三个。
- `_setup_logging` 之前的未捕获异常由 `pet/startup_failure_log.py` 写
  `<config dir>/pet-startup-failure.log`（`kind=excepthook|thread`、`logging=pending|ready`、
  `pid`/`thread`/`type`/`msg` + 至多 32 帧；凭据在写入前打码，argv 与环境变量根本不进记录）。
  装点在 `pet/__main__.py` 的 `if __name__ == "__main__"` 分支与
  `packaging/pet_entry.py` / `pet_entry_no_chat.py` 的**顶部**——**不要**挪进 `_main()`：
  `_main()` 会被测试和任何 in-process 调用方直接调用，装在那里等于把**宿主进程**的解释器级
  异常上报整个换掉（实测会把测试的 traceback 写进真实用户配置目录）；模块级同理（本模块被
  设置进程与大量测试 import）。以入口身份运行时那里就是最早的时机；正常启动零副作用
  （配置目录延迟解析，异常发生前不算路径、不建文件）。
- 设置页灵动岛「图标」下拉（`pet/settings_domains/island_icon.py::IslandIconSelect`）的语义是
  **未列项取值如实入表**：配置值不在项里（`img:<路径>` / 裸图片路径 / 任意未列项取值）就在项表
  末尾补一个合成项「自定义图片（当前设置）」、data 就是原值，并选中它 ⇒ 用户看到的选中项与
  `value()` 存下去的值是同一个东西（`settings_default_marks` 按 `currentData()` 比默认值，
  「已修改」标记与「改回默认」按钮因此能正确亮起）；从它切走按用户选的写，切回它仍回到原值，
  没有自定义图标的用户看到的项表一项不多（仍是既有 11 项，宽度也仍是 160；有合成项时宽度取
  `suggestedWidth()` = 166，否则自绘文本区会把合成项末字裁掉）。**不要再退回「投影成 `auto` +
  记住原值回写」那一版**：那要在 `setCurrentIndex` 入口登记「用户动过」（`ModernSelect` 在
  `index == 当前 index` 时不发 `currentIndexChanged`，用户点 `auto` 会被误判成「没动过」），
  而「显示的选中项 ≠ 存着的值」本身就是 P2-01 的缺陷。写回链只调 `value()`，不要在骨架里手写
  `currentData()`。守卫 `tests/test_island_icon_settings_preserve.py`。
- 下一版台账是 `docs/BACKLOG.md`（`.scratch/` 被 `.gitignore` 整目录忽略，`.scratch/BACKLOG.md`
  只是同波次原稿 ⇒ 只有 `docs/` 那一份进得了仓库），字段与索引格式由
  `tests/test_docs_backlog.py` 守（五个固定字段 + 合法 GitHub URL + 索引行数 == 条目数，
  条目数还有下限，防"一条都没有也算合规"）。本版 4.5.0 收口的台账目录是
  `.scratch/45-release/`（`HANDOFF.md` 工单、`CONTRACT.md` 子代理合同、`fragments/` 逐单
  报告、`raw/` issue/PR 原文）。推迟项只有写进 `docs/BACKLOG.md` 才算登记，只写在对话或
  `.scratch/` 里等于丢（§17）。
- **DSH 桥接插件的安装是离线本地复制，不许再引入 Node/pnpm/registry 依赖**
  （4.5.0 收口，`pet/agent_link/bridge_install.py`）。dsh 的加载契约只要求
  `<profile>/node_modules/@dsh-pet/bridge/package.json` 能被 Node 的 node_modules 查找
  顺序找到、且包名登记在 profile 的 `dsh.profile.bundles` 里——没有 lockfile 要求，也没有
  pnpm 要求（`@deepseek-ai/dsh-app-boot` 的 `resolveBundleDir`）。因此装桥=复制
  `integrations/dsh-pet-bridge`（零运行时依赖，随桌宠打包）+ 校验结构/摘要 + 原子替换；
  卸载=删清单登记再删副本。**顺序是契约**：装时先副本后清单、卸时先清单后副本，反了就会
  出现「bundles 指向解析不到的包」让 dsh 起不来（2026-09 事故同型）。清单写入必须原子
  （临时文件 + `os.replace`），没有实际改动就不写（幂等重装不产 `package.json.bak-*`）。
  启动自检按**内容摘要**判陈旧（`bridge_install_stale`），因为它刷的是副本而不是链接：
  升级后同路径换内容必须靠摘要发现，否则 dsh 一直加载旧副本。安装、刷新、卸载及首次
  profile 补建都按 profile 共用 `config_write_lock` 跨进程事务锁，覆盖 sweep/复制/清单/
  删除全段；锁内重读登记并重算陈旧，关闭后迟到自检不得重装。后台手动安装还把 token
  有效性交给 `install_intent`，必须在每个 profile 锁内、任何业务写盘前复核，不能只丢
  完成回调。锁不上绝不无锁降级；脏清单（顶层或 dependencies/dsh/profile/bundles 形状
  不可信）拒绝覆盖，卸载也不能误报成功。别把 pnpm/npm 调用加回来
  （旧链在 pnpm 缺失时还会 `npm install -g pnpm` 去联网），也别只改构建不改安装：产物
  的完整性判据（`scripts/fix_bridge_bundle.py` 写的 `bundle-digests.json`）与安装端
  `bridge_install.verify_bundle` 是同一套实现，两处各写一份口径就是下一处事故。守卫
  `tests/test_bridge_offline_install.py`（无 Node/无 pnpm/离线/空格中文路径/幂等/半安装
  自愈/损坏拒装/只读人话/重启提示/自检按内容刷新/跨进程事务/迟到安装与取消）与
  `tests/test_fix_bridge_bundle.py`（构建期摘要清单）同一族用例。区分清楚：**dsh web
  自己首次启动的组件拉取**（npx / dsh 自举）不在这条链
  上，也不假装能消除。
- **DSH v2 可选外部后端通道（`integrations/dsh-pet-bridge/channel.js` +
  `pet/agent_link/dsh_channel.py`，D4.5-B2/A10）——它是旧状态桥的净新增，不是替换。**
  旧桥（脱敏 `dsh-{pid}.jsonl`）仍是桌面动画/提醒的状态源；通道只是让桌宠当 DSH 的
  另一个客户端（`/pet/prompt|events|answer|cancel|history|approvals|sessions|new`）。
  六条不可让的边界：
  1. **默认不监听**。唯一启用入口是桌宠侧为这个 profile 写
     `<profile>/.dsh-pet-channel.json`（`enabled:true` + 端口）；没有它通道就不起，
     所以"没有消费者就没有端点"是结构性成立的。`cordis.patch.yml` **不许**写
     `config`——尤其不许 `sandboxMode: danger-full-access` / `askApproval: false`
     （作者 v2 的 patch 就是那样，等于随包把外部 DSH 默认成免审批 + 全盘沙箱；
     `verify_import.mjs` 与 `tests/test_bridge_channel_isolation.js` 都静态守这一格）。
  2. **每 profile 一套**：端口由桌宠侧分配并写进配置，通道只许绑它（抢不到/被占
     就 `port_in_use` fail closed，**不换端口**）；state/info/status 都落在该 profile
     目录下，`token` 每代次重新生成、只落 `*.info.json` 一处、退出即删，只进
     `x-pet-token` 请求头（**没有** `?token=` 回退，我们的客户端能设头）。
  3. **不碰本地权威**：外部审批只回 DSH，`dsh_channel.DshProjection` 只把外部正文
     投影进 `dsh-external` 命名空间（内存、有界），不写本地 assistant 会话库、不产生
     本地权限决定；断连记 `outcome_unknown` 并**锁住重发**（要显式确认）。
  4. **petcmd 已整条删除**，且消费侧再挡一道：`DirGlobTailer` 不认
     `dsh-petcmd-*.jsonl`（名字匹配 `dsh*.jsonl`，内容是明文命令正文、不是桥事件；
     不挡就会进状态路径并触发「未知桥接事件」误报，且陈旧清理永远认不出它）。
  5. **用户入口**（2026-11-14 第二轮）：右键菜单「Agent 联动 → 外部对话…」（**不可勾选**——
     勾选态会被读成"通道在监听"）+ 设置页「Agent 联动」框里的「外部对话」一行
     （`build_channel_row()`）+ 弹窗 `pet/agent_link/channel_dialog.py`（每 profile 一行状态 +
     启用/停用 + 只读投影）。**打开弹窗 ≠ 启用**，装桥接插件 ≠ 监听；投影只在弹窗打开期间
     订阅（关窗停线程），进 `dsh-external` 内存有界投影、不落盘。状态文案只说人话，
     内部码（`port_in_use`/`endpoint_unavailable`）不进界面。
  6. **exit 监听只许装一次**（真缺陷修复）：`channel.js` 曾按 `start()` 各装一个
     `process.once('exit')`，cordis HMR/重载在同一进程重复 apply 时累积成
     `MaxListenersExceededWarning: 11 exit listeners`。现在模块级钩子装一次 +
     `LIVE_CHANNELS`（`dataDir → handle`）去重：重复 apply 拿回同一句柄、不起第二个 server、
     不加监听；**端口变了才重启**，配置停用则收掉活实例，绑定失败不留在表里。
  守卫：`tests/test_bridge_channel_isolation.js`（18 格）、
  `tests/test_agent_link_dsh_channel.py`（22 格）、`tests/test_agent_link_dsh_channel_ui.py`（16 格）、
  `tests/test_bridge_petcmd_not_ingested.py`。
- dsh web token 的口径（`pet/harness_launcher.py`；文档
  `docs/HARNESS-WEB-TOKEN-EXPOSURE-2026-10-31.md`）：token 只在内存里用于拼交给浏览器的
  URL；唯一可能带 token 字节的文件是 dsh 子进程自己的 stdout 留痕，抓到即**等长擦除**、
  收尾连没有换行的半行也擦、POSIX 0600；日志/异常/UI 文本统一走 `_redact()`，"交给浏览器"
  的唯一出口是 `_open_url()`——异常不得把 URL 抛给上层（`os.startfile` 会把整条带 token 的
  地址塞进 `OSError.filename`，而 GUI 会把 `str(exc)` 直接放进错误框，用户截一张图就等于
  公开一次性 token）。开过页面后仍盯 `_TOKEN_GRACE_SECONDS`（实测认证链接滞后端口就绪
  6.7~7.3 s）：迟到的 token 一律记内存、擦磁盘；**再开一次页只许在一种情况下发生**——
  已经打开的那张裸地址明确回 >= 400（实测就绪时 `/` 回 404，那就是死页，用户手里没有
  有效入口），且这一次补开由 `reopened` 闸限成一辈子一次（同一条链接的重复公告不再开页）。
  2xx / 状态探不出来 / 401 三种一律只擦不开（401 走既有的 needs-auth 逻辑，不开裸地址）。
  **擦除跟着子进程走，不跟页面决策走**：`_TokenScrubber` 是 daemon 线程，子进程活着就
  每 0.5 s 扫一次（`_StdoutCapture.scan` 逐次增量重开文件，外部截断/轮转时从 0 重扫），
  子进程退出或日志换代才收手；**没有时间上限**（dsh 可连续跑几天，到点收工等于把之后
  的凭据留在盘上），只擦/只记内存、绝不开页。动这里请连
  `tests/test_harness_launcher.py` 的脱敏/半行/迟到/补开一次/全生命周期用例一起跑。

### Calendar history memory

`pet/memory_digest_core.py` owns the calendar and scale selection rules. Chat first
filters its existing warm window, then reserves the newest candidate per day/week/month
scale, coalesces identical summary bodies and fills remaining slots by recency. Its
renderer still owns the 300-character and three-entry limits and keeps the single-row
fallback. Harness C4 uses this selector over age-band candidates, a bounded sequence
backscan with independent day/week/month cache quotas. Harness owns eligibility and
original text. The final review checks selected excerpts against scoped references and
original bytes. An authenticated own-branch excerpt below the current retention floor
is labelled `past-retention` and is unavailable to original readback. On provider assembly, marked C4
excerpt rows that exactly equal an already assembled user message are omitted;
ordinary user messages and the current request are not removed. Historical model
transcripts and mechanical compaction omit the application’s per-request C4 copy;
the exact submitted content remains available for audit.

### Assistant calendar history memory

The Harness lane preserves the exact composer snapshot at send time, before asynchronous
attachment preparation. This does not recover CR/LF bytes normalized earlier by Qt;
the explicit submission protocol preserves CR/LF it receives. Only declared ordinary
UI input becomes `userTextRef`; `contentRef` is not proof of original words.
`harness_digest.py` consumes the engine's scoped published history and invalidation
watermarks, not the navigation index. The deterministic local-calendar projection stores
no transcript, rechecks the active references before serving original text, and puts each
excerpt on the wire once per context representation with day/week/month labels. No
model is used to produce the digest. A missing or unreadable authority never enables a
fallback to older or wider history. The last successful source review in `render` is
the in-flight point: a later invalidation cannot retract that request; a subsequent
send re-reads authority and cannot use the invalidated excerpt. Bounded render reads
content-addressed local blobs after authorization, verifies the hash and rechecks
references; original-by-key readback still uses the public blob RPC. The Harness lane
reuses the attachment preparation worker and its session/epoch cancellation barrier for
C4 even on sends with no attachments. A cold attachment retry resolves original text
from the visible journal and matches the attachment ledger only by the accepted
profile/backend/session/branch/turn identity, never by similar text. Missing attachment
proof is unknown; a text-only cold retry requires an explicit accepted empty row and
never consumes the current draft's tray. Compose input is consumed only after receipt;
preparation can fail without clearing the draft or creating a turn bubble/job. C4
review pins the connection and branch; submission discards the digest on mismatch.
Attachment staging pins its own copy before pruning; one session never withdraws
another session's workspace pins. The workspace lock is process-local: source
artifacts with unreadable identity are kept rather than treated as expendable.
Deletion and clear use the accepted Harness session key for the attachment ledger,
and also clean the old product session key when they differ.

Harness `history.invalidate` sets a shared visible-history boundary for transcript,
search, ordinary model history, compaction, and C4; journal/blob audit retention is
separate. Clear keeps the session ID and admits later turns; deletion refuses further
submissions to that ID. Forget and purge exclude fact memory and C4 excerpts, but do
not clear the ordinary transcript. C4 is in the labelled user background (`context.history`),
not the application rules (`context.system`). Subscribed clients get the v1
metadata-only history boundary on the existing reliable channel. Clear/delete and
recall retire the scoped prefix; forget/purge only invalidate derived fact memory.
Reconnect obtains authority from the store, and a notice cannot recall a request
already accepted by the provider. Harness resolves replacement branches from the
published fork records; the product’s recall JSON is a local UI hint, not the
source of the identity used for an ordinary Harness request.
