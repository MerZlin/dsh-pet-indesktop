# Isolated delivery probe (`verify-delivery`)

`pet-harness verify-delivery` runs `crates/pet-harness/resources/delivery_probe.py`
(embedded into the binary via `include_str!`) in a supervised Python process and
projects its `result.json` into `DeliveryProbeEvidence` (`src/delivery_probe.rs`).

## Browser discovery and GPU backend

- Explicit `--browser-executable` (or `DELIVERY_PROBE_CHROMIUM`) always wins and must
  exist on disk; a wrong explicit path fails closed with `chromium_missing`.
- Otherwise `find_chromium()` looks for a Playwright Chromium cache and then falls
  back to platform system Chrome / Chromium / Edge candidates (`Program Files`,
  `LOCALAPPDATA`, `PATH` on Windows). This fallback does not depend on `USERPROFILE`
  or `LOCALAPPDATA` pointing at a real browser cache, so Harness run directories with
  redirected profile variables can still find system Chrome.
- On Windows, when `USERPROFILE` is redirected by the host, Chrome 159 can reject a
  launch with `DevTools remote debugging requires a non-default data directory`.
  The probe passes browser-process `env` with `USERPROFILE` resolved through
  `SHGetFolderPathW(CSIDL_PROFILE)` (Playwright's own profile/temp isolation is
  unchanged); `environment.browserUserProfileRealigned` records when this applied.
- Default GPU mode is `hardware`: on Windows `launch_args()` uses ANGLE D3D11 with
  `--ignore-gpu-blocklist --enable-webgl` and **no SwiftShader flags**. Explicit
  `--gpu-mode swiftshader` on the Python script or `DELIVERY_PROBE_GPU_MODE=swiftshader`
  opts into software rasterization (for hosts without a usable GPU).
- If a hardware-mode browser launch throws, the script retries once with explicit
  SwiftShader args and records `environment.launchFallback` and
  `environment.gpuModeEffective="swiftshader"`. The WebGL renderer string and
  `environment.softwareRenderer` are recorded from the live page so software-raster
  timings are never silently presented as hardware GPU performance.

## Process supervision and budgets (no low total wall deadline)

- Default `DeliveryProbeOptions` (used by both `verify-delivery` and review) has
  `timeout_ms = 0`: **no fixed total wall deadline**. A healthy probe that keeps
  making progress may run past 150 s or 180 s without being killed.
- Default idle backstop is `idle_timeout_ms = 90_000` ms (`DEFAULT_PROBE_IDLE_TIMEOUT_MS`)
  of **zero progress**: the Rust supervisor samples a metadata-only
  `probe_activity_sample(case_dir)` (file count/bytes/mtimes in `case_dir` and
  `screenshots/`, including Python's `_probe_progress.jsonl` heartbeat written on
  every poll/stage) every 200 ms. Only after a full 90 s with zero progress does it
  stop the process tree via the Windows Job Object / Unix process group and return
  `reasonCode="probe_idle_timeout"`.
- A generous outer backstop `outer_timeout_ms = 1_800_000` ms (30 min) still bounds an
  infinitely looping runaway process (`reasonCode="probe_outer_timeout"`). Parent
  cancellation (`options.cancel` / review `request.cancel`) kills the tree promptly.
- Explicit `--timeout-ms N` (`options.timeout_ms > 0`) is an **opt-in caller-chosen
  absolute wall deadline** (`reasonCode="probe_timeout"`, mirroring `pet-tools`
  `ExecTimePolicy`); in explicit-deadline mode the idle window is disabled.
- Review `independent_delivery_for_review` no longer derives probe `timeout_ms` from
  `remaining_ms / 3` or clamps it to a 150 s maximum, and no longer relies on a 150 s
  Tokio outer timeout that abandons the blocking task. Its outer Tokio timeout is only
  a last-resort backstop (`outer_timeout_ms + 60 s`); if it ever fires it cancels the
  probe's child `CancelToken` (without cancelling the parent token). Pre-launch
  `insufficient_review_budget` (<120 s of parent review window left before starting a
  fresh browser probe) and parent review `wall_clock` cancellation remain.
- Python `--total-budget-ms` is accepted for compatibility but is **not applied**
  (`environment.totalBudgetApplied=false`); Rust no longer passes it. No stage is
  skipped for total-budget reasons. Each stage is bounded by its own explicit
  operation/readiness timeouts (e.g. 60 s `goto`, 15–20 s screenshots, 15 s mobile and
  `file://` readiness budgets). Stage exceptions are contained to that stage
  (`error` -> check `unverified`) so a completed session still writes `result.json`.
- Aborted runs (cancel or any backstop timeout) **preserve partial screenshots and
  files** in `case_dir` on disk and list partial screenshots in
  `DeliveryProbeEvidence.screenshots` / `screenshotsDir`, but always report
  `mechanicalStatus="unverified"`, `browserEvidenceAvailable=false` and
  `qualityVerdict="unverified"` (`cli_exit_code` = 3 `EXIT_UNAVAILABLE`, never exit 1
  `EXIT_FAILED` and never exit 0). Only `_runner_stdout.log`/`_runner_stderr.log` are
  removed after reading their tails.
- Step heartbeats are synchronous on the probe's main flow only (**no background
  heartbeat thread**, so a wedged Python process never fakes liveness). In addition to
  the paint/viewport/file-offline polls, `note_progress` fires after each completed
  file hash in `build_manifest` (`manifest:hash:*`), after each copied file and walked
  directory in `copy_deliverable`, before and after every `load_page` `goto`, at each
  sub-step of `run_evidence_state` (`start`, `wait_done`, `snapshot_done`, `shot_done`,
  `diff_done`, `context_closed`), after `evidence_state` stage return, and immediately
  before and after `browser.close()` (plus main `context.close()`). Each single
  operation between heartbeats stays well below the 90 s idle window, including large
  manifest/copy walks and slow `evidence-query` pages. `build_checks` and `report.md`
  have no budget-skipped stage readers or text.

## Clock origins

`coldStart.loadEventMs`, `fcpMs`, `firstCanvasPaintMs`, `stableCanvasPaintMs`, and
`canvasPaint.elapsedMs` all use the **navigation start** clock (`performance.now()`
/ wall elapsed from immediately before `goto`). `canvasPaint.timeOrigin` is
`"navigation"`. The cold-start budget compares `firstCanvasPaintMs` (first verified
non-uniform canvas frame; `stableCanvasPaintMs` for two consecutive polls is also
recorded) against `timeoutMs` (`firstFrameTimeoutMs`, default 20 s from navigation).
`budgetExhausted` is always `false`: no global budget cut exists and a real cold-start
timeout is reported honestly as `cold_start=fail` (`major`).

## Checks, severities, and mechanical status

The Python `verdict` remains `fail` iff at least one `blocker` or `major` check has
`status == "fail"`, otherwise `unverified`; it never returns `pass`.
`quality_verdict` is always `unverified`.

Key checks:

- `pause_resume` (`risk`): runs before exploratory button clicks so debug-view
  toggles (`RT` views) or opened drawers do not contaminate the running baseline.
  Motion pairs use full-resolution JPEG quality 92 for internal comparison only
  (measured ~0.21-0.25 s per 4K frame vs ~2.5-2.8 s PNG encode; >8 channel-delta
  separation unchanged); click/pointer interaction before-after pairs use the same
  full-resolution JPEG to avoid 4K PNG encode stalls, while phase and default
  reviewer evidence screenshots remain lossless PNG. Uses a pause-labelled control when present (same DOM
  element re-triggered on the second step, label preferred from visible text/aria
  over static `title`), otherwise a documented `Space` / `空格` pause shortcut hint.
  Compares **full-resolution** screenshots (`pixel_motion`: fraction of pixels with
  max-channel delta `>8` and mean abs max-channel delta) across before, settled
  during-pause, and after-resume states. Freeze requires during/running motion ratio
  `<= 0.3` and motion resumption; confirmed pause state (label/`aria-pressed`/badge
  switch to resume) with continuing motion (`max ratio > 0.5`) is `fail`. Without a
  state indicator or freeze, it is `unverified` with measured ratios recorded.
- `hud_vs_raf` (`major`): HUD collection reads compact descendant `innerText` for
  number+unit containers (e.g. `<b>17</b><span>Frames / s</span>`) and deduplicates
  bare labels. `parse_hud_fps` accepts `17 FRAMES / S`, `17 FPS`, and unit-first
  forms. Mismatch thresholds are unchanged (`intervals >= 8`, ratio outside
  `[0.74, 1.35]`, abs delta `>= 8`). Pages with no numeric HUD FPS stay `unverified`
  and list observed HUD texts.
- `mobile_layout` (`risk`): fresh DPR=2 `390x844` context with bounded paint
  readiness instead of a blind 2 s wait. Counts visible, viewport-intersecting,
  non-`aria-hidden` protruding elements outside in-viewport clipping containers
  (offscreen translated drawers excluded), plus canvas buffer/CSS aspect ratio
  distortion (`aspectRelDiff > 0.05`).
- `viewport_restore` (`risk`): same-page `base -> 390x844 -> base` resize on the main
  page. Checks viewport and canvas CSS restoration, non-zero backing, narrow and
  restored aspect consistency, and absence of horizontal overflow. Buffer scale
  recovery relative to dynamic resolution is recorded, not forced to 1:1.
- `render_buffer_scale` (`risk`): evaluates default and phase measurement samples,
  width and height, `drawingBuffer` (fallback `attr` for 2D canvas), and HUD render
  buffer claims. Uniform dynamic resolution scaling with preserved aspect and no
  false buffer claim is `pass` (scale range recorded). Anisotropic aspect distortion
  or a HUD `RENDER BUFFER` size disagreeing with actual buffer by `>2` px in half or
  more of claimed samples (`claimMismatch` fail; a single isolated mismatch during
  1 Hz HUD label refresh / dynamic-scale transitions is counted in
  `transientClaimMismatchCount` and not treated as false reporting).
- `file_offline` (`risk`): opens `file://` of the isolated copy in a fresh context
  with `context.set_offline(True)` and records `strictOffline`, content readiness,
  critical local failures (scripts/styles/fonts), CORS/file errors, and any external
  HTTP(S) request attempts. Multi-file ES module pages that require HTTP fail this
  `risk` check with exact CORS/path evidence while their HTTP deployment verdict
  stays governed by blocker/major checks.
- `portable_deployment` (`risk`) still checks `/deploy/<slug>/` subpath resource loads.

### Rust projection and `verifySpec` safety

`mechanicalStatus` and `cli_exit_code` mapping are unchanged:

- `probe_verdict == "fail"` -> `mechanicalStatus="fail"`, exit `1`
  (`EXIT_FAILED`; `reasonCode="deliverable_unusable"` is exit `2`).
- `probe_verdict == "unverified"` on a fresh, tree-matching completed run ->
  `mechanicalStatus="no_blocker_fail"`, exit `4` (`EXIT_UNVERIFIED`). This label only
  means zero blocker/major **fail** checks: risk `fail` items may exist in
  `failedChecks` and major items may be `unverified` in `unverifiedCheckIds`.
  Rust prioritizes `checks` (stable sort) as: blocker/major `fail` -> risk `fail` ->
  blocker/major `unverified` (non-meta) -> **`cold_start` `pass`** (explicitly pinned
  ahead of other pass checks because 7 blocker/major `pass` checks precede it in
  Python's emission order, which otherwise pushes it to index 12 outside the first-12
  window under 4 risk fails + `hud_vs_raf` unverified) -> other blocker/major `pass` ->
  non-meta risk `unverified` -> other `pass` -> meta `unverified`. So risk fails, major
  unverified and `cold_start` all land inside downstream's first-12 window, and Rust
  also writes a short factual `reason` listing risk-fail and major-unverified counts
  and example IDs.
- Missing/stale/mismatched result, timeout, cancel, launch failure, or unavailable
  environment -> `mechanicalStatus="unverified"`, exit `3` (`EXIT_UNAVAILABLE`).
- `verify-delivery` **never exits `0`**, so `verifySpec {mode: "command"}` cannot
  treat a probe run as a quality pass.
