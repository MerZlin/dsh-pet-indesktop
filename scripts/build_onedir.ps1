# -*- coding: utf-8 -*-
<#
.SYNOPSIS
    dsh-pet-standalone onedir build + portable zip packaging.

.DESCRIPTION
    Builds a PyInstaller --onedir variant (no runtime extraction, no _MEI cache),
    output at dist-onedir\<name>\ plus a <name>-portable.zip green package.

    Variants:
      webm-chat   - WebM assets + AI chat (default)
      webm        - WebM assets, no chat
      gif-chat    - GIF assets + AI chat (run with -Gif to generate GIFs first)
      gif         - GIF assets, no chat

    Encoding isolation (issue #26):
      The whole build runs with PYTHONUTF8=1 + PYTHONIOENCODING=utf-8 so neither
      PyInstaller nor the helper scripts can decode UTF-8 sources/resources with
      a legacy codepage (GBK/cp1252). After PyInstaller, an encoding self-check
      (scripts\check_bundle_encoding.py) scans the bundle's bytecode/resources/
      filenames for known Chinese literals and fails the build if any are garbled.

    Bundled Rust harness (2026-11-11, R6):
      The assistant/headless engine is the Rust `pet-harness` executable, and
      pet\harness_client\locate.py looks for it in packaged locations first, then in
      development worktrees, then on PATH. A development tree's target\release exists on
      every dev machine, so a bundle WITHOUT the binary still "works" locally and only
      fails on a clean machine - the exact gap this stage closes. scripts\
      build_harness_bundle.py owns the whole path (same implementation on all three
      platforms): build the release binary with +crt-static on Windows (no VC++
      redistributable needed - _internal\bin is not a DLL search directory), gate it
      (self-reported version must match the manifest, import table must hold system DLLs
      only, `doctor` must run with cargo/rustc stripped from PATH), write the
      version/hash manifest plus generated third-party notices and license texts, and
      place all four files into _internal\bin. The PyInstaller --add-data line carries
      the staging dir, and an independent post-build step places + verifies the same
      files again after slimming, so a bundle cannot ship without a verified engine.
      -SkipBuild is rejected: an existing payload cannot be stamped with a new source manifest.
      Guard: tests\test_harness_packaging.py.

    Bundle slimming (2026-09):
      After PyInstaller + the Qt runtime copy, scripts\slim_bundle.py removes
      statically-unreferenced modules/resources from the bundle (Qt Quick/QML/
      VirtualKeyboard stack, Mesa opengl32sw, non zh/en Qt translations,
      Pillow AVIF plugin, OpenCV's FFMPEG video backend). The script aborts if
      any kept binary still imports a removal candidate, and re-checks a
      required-file manifest right after the removal, so an incomplete runtime
      can never be shipped. -SkipSlim keeps the bundle untouched.
      QtPdf is NOT slimmed (2026-10-31): chat PDF attachments are read through
      PySide6.QtPdf (pet\chat\pdf_document.py), so Qt6Pdf*.dll / QtPdf.pyd /
      plugins\imageformats\qpdf.dll are runtime files. The old whitelist entry
      predated that feature and made the default build fail its own dependency
      closure check (QtPdf.pyd still imports qt6pdf.dll, exit=5).

    Local OCR models (2026-10, "quick screen text"):
      resources\rapidocr_models\ (3 ONNX files, 30.3 MiB / 31.7 MB - measured
      2026-10-13) ships with every variant, gated by
      scripts\verify_rapidocr_models.py both before PyInstaller and again inside
      the built app. Missing/renamed/re-cut models do not crash the app - they
      only make "screenshot -> text" quietly wrong, so the gate has to be here.
      The same script's --app-dir mode also proves both dynamic targets are in the
      bundle: `pet.screen_capture.ocr` (the action layer resolves it by name
      through importlib) and `pet.screen_capture.ocr_worker` (the recognition
      subprocess, whose module name only ever appears inside a command-line
      string). The static analysis can see neither, so only the explicit
      --hidden-import lines below put them in the module graph (2026-10-13
      review B1: without the first one the frozen app never resolves an engine
      and the menu entry stays grey forever; without the second every capture
      fails with "cannot start worker process"), numpy/cv2 are runtime
      dependencies of that feature and are therefore NOT excluded anymore
      (excluding them made OCR unusable in the frozen bundle - measured
      2026-10-13).

    Credential store + bundled notices (2026-10-17):
      Every variant collects keyring, including the no-chat ones: the voice-chime
      settings page and its paid TTS backends (MiMo / Doubao API keys) exist in all
      four variants, and a bundle without keyring can only keep a key in the memory
      of the process that wrote it (settings pages run in their own process), so the
      main pet process never sees it while the UI says "saved". The repo-root LICENSE
      and THIRD_PARTY_NOTICES.md are bundled too: the click sounds under
      assets\sounds\duck are MIT assets whose license text only lives in the notices
      file, so shipping the assets without it ships the material without the license.

    Bundled character material (core closure only, 2026-10-22):
      The release form ships the core closure only - idle/move/turn/click/drag,
      11 clips - because events/random belong to downloadable character packs.
      CI deletes those four source dirs before PyInstaller; this script prunes the
      built payload instead (_internal\assets\characters\<id>\{videos,frameseq}\
      {events,random}), leaving the developer's derived frameseq material
      alone (a cold re-conversion is ~28 min). The prune is idempotent and is
      immediately followed by a core-closure check: a bundle that lost a whole
      core action class aborts the build instead of shipping a character with
      fewer interactions. A missing assets\characters tree is judged by VARIANT,
      not by the payload shape: gif/gif-chat package assets\characters_gif and
      report n/a, while webm/webm-chat abort (that bundle has no built-in
      character at all); a characters tree holding no character directory aborts
      the same way. -KeepDevAssets keeps the full tree for local experiments; the resulting
      bundle fails scripts\verify_installer.ps1's strict gate by design. That
      switch skips the core-closure check too, so the script refuses it outright
      when the process environment carries a known CI flag (CI / GITHUB_ACTIONS /
      GITLAB_CI / TF_BUILD / BUILD_BUILDID ... - the same 14 markers
      scripts\build_linux.sh and build_macos.sh gate on). The gate sits before
      any cleanup: -SkipSlim and -SkipCheck cannot lift it.

    Installer (Inno Setup):
      There is exactly ONE script, packaging\dsh-pet.iss; a variant is selected by
      /D defines, not by a per-variant .iss file. The four identities (short name /
      exe name / onedir / AppId / display name) live only in $variants below, so the
      printed hint and an actual -Installer compile cannot disagree (2026-10-31: the
      old hint pointed at a per-variant .iss path that never existed).
      -Installer compiles dist-onedir\<name>-setup.exe when ISCC.exe is findable
      (-ISCC <path> / $env:INNO_ISCC / PATH / Program Files 6 or 7); otherwise the
      build still succeeds and only prints the exact command. ISCC must be >= 6.3
      (the .iss uses ArchitecturesAllowed=x64compatible, added in 6.3).
      -PrintInstallerCommand prints that command (one line) and exits: the machine
      guard in tests/test_installer_variants.py runs the script this way.

    Examples:
      powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1
      powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm -SkipZip
      powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -SkipSlim
      powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Installer
      powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -PrintInstallerCommand
#>
param(
    [string]$Variant = 'webm-chat',
    [switch]$SkipBuild,
    [switch]$SkipZip,
    [switch]$SkipCheck,
    [switch]$SkipSlim,
    # 保留 events/random 两类开发素材（默认删掉，发布形态只带 core 闭包；见 .DESCRIPTION）。
    # 这个开关同时跳过 core 闭包验，所以 CI 环境里会被脚本开头那道门直接拒绝（契约 9）。
    [switch]$KeepDevAssets,
    [switch]$Gif,
    [switch]$Installer,
    [string]$ISCC = '',
    [switch]$PrintInstallerCommand
)

$ErrorActionPreference = 'Stop'
if ($SkipBuild) {
    throw "-SkipBuild is incompatible with product source traceability. Rebuild the payload to generate its source manifest."
}
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$buildStamp = (Get-Date).ToUniversalTime().ToString('o')
Write-Host "[build] pet-runtime-2026-09-01.1 build_started=$buildStamp source=$root" -ForegroundColor DarkCyan

# 编码隔离（issue #26）：整个构建过程强制 UTF-8。
# - PYTHONIOENCODING 只解决控制台 print 中文；PYTHONUTF8=1 让 Python 的
#   locale.getpreferredencoding() 恒为 utf-8，杜绝 PyInstaller/辅助脚本按
#   GBK/cp1252 二次解码源码或资源（乱码包根因）。
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

# ---------- 变体表：构建与安装包身份的唯一一份 ----------
# 安装包身份（短名 / exe 名 / onedir / AppId / 显示名）只写在这里，提示语与真实
# 编译共用同一张表。2026-10-31 之前的提示指向一个按变体拼出来的 .iss 路径，
# 而仓库里从来只有一份通用 `packaging\dsh-pet.iss`（变体靠 /D 定义选），照着那句
# 提示编译必然找不到文件。AppId 必须逐变体不同：四个包共用会互相覆盖控制面板里
# 的卸载登记。这四组值与 docs/ONEDIR_PACKAGING.md、CI 的 build-windows.yml 一致。
$variants = @{
    'webm-chat' = @{ Name = 'dsh-pet-standalone-webm-chat'; Entry = 'packaging\pet_entry.py'; AppId = '3424d6cc-af3c-4383-8797-ab520b923aa6'; Display = 'dsh-pet-standalone (WebM Chat)' }
    'webm'      = @{ Name = 'dsh-pet-standalone-webm';      Entry = 'packaging\pet_entry_no_chat.py'; NoChat = $true; AppId = 'ED2590E4-A968-4E8D-B7C4-75DFE012D0E9'; Display = 'dsh-pet-standalone (WebM)' }
    'gif-chat'  = @{ Name = 'dsh-pet-standalone-gif-chat';  Entry = 'packaging\pet_entry.py'; Gif = $true; AppId = '7FE1EEDD-91DB-4F4B-834D-894DFE782256'; Display = 'dsh-pet-standalone (GIF Chat)' }
    'gif'       = @{ Name = 'dsh-pet-standalone-gif';       Entry = 'packaging\pet_entry_no_chat.py'; Gif = $true; NoChat = $true; AppId = '308454BF-3FD5-4A30-B0FF-1D23BF31DCF1'; Display = 'dsh-pet-standalone (GIF)' }
}

if (-not $variants.ContainsKey($Variant)) {
    throw "Unknown variant: $Variant (available: $($variants.Keys -join ', '))"
}

$issScript = Join-Path $root 'packaging\dsh-pet.iss'
if (-not (Test-Path $issScript)) { throw "Installer script missing: $issScript" }

# ---------- 发布环境不许跳过 core 闭包验（2026-11-25，与 build_linux.sh / build_macos.sh 同一条门禁） ----------
# 下面 1.55/3 那段裁剪与 core 闭包验整段挂在 `-KeepDevAssets` 的反面上：加上这个开关，
# events/random 原样保留、闭包验根本不跑（仅为本机实验而存在）。而发布环境继承的是进程
# 环境——CI 里只要有人把 -KeepDevAssets 递进来（改一行 workflow，或把本机命令行搬到
# runner 上复现），这道门就在流水线里静默跳过：带全量素材、且没人验过 core 闭包的包被
# 当成"验过"发出去。这条链上没有第二张网：zip 阶段只打包不验内容，安装包阶段只编译不
# 验素材，scripts\verify_installer.ps1 的严格口径在 build-windows.yml 里根本不跑。
#
# 所以门禁放在脚本最前面，判据一旦成立就在**任何**清理/裁剪/构建之前中止（一个文件都
# 不动）。-SkipSlim / -SkipCheck 可以少做瘦身、少做编码自检，但不许连带关掉素材门禁：
# 调用点因此在顶层，不在任何 if 里。
#
# CI 标志取各家自己文档化的变量名（与 scripts/build_linux.sh、build_macos.sh 的
# CI_MARKERS 同一份 14 个）：只看**在不在场**，不看取值——CI=false 也算在 CI 里，否则
# 流水线写一个 false 就绕过门禁；要本地实验就 unset 掉那个标志。读环境本身抛异常
# （判不了这是不是 CI）按在场处理：判不了就不许开开发态。
# 守卫：tests/test_installer_variants.py 契约 9（把下面这段逐字抽出来，在真 PowerShell
# 里跑环境矩阵，并用 parser 判调用点在顶层且早于裁剪/打 zip）。
# 输出消息保持纯 ASCII——PowerShell 5.1 按 ANSI 码页解析可执行字符串。
# >>> release-asset-mode-guard
$ciMarkers = @(
    'CI', 'GITHUB_ACTIONS', 'GITLAB_CI', 'TF_BUILD', 'BUILD_BUILDID',
    'CIRCLECI', 'TRAVIS', 'JENKINS_URL', 'TEAMCITY_VERSION',
    'APPVEYOR', 'BUILDKITE', 'BITBUCKET_BUILD_NUMBER', 'DRONE', 'CIRRUS_CI'
)

function Assert-ReleaseAssetMode {
    param(
        [switch]$DevAssets,
        # 只给回归测试注入一个会失败的探针（证明"判不了就拒绝"）；生产调用不传。
        [scriptblock]$Probe
    )
    if (-not $DevAssets) { return }
    $marker = ''
    try {
        # 标志清单读不到就等于判不了：不许把"没有清单"当成"不在 CI 里"。
        if (-not $ciMarkers -or $ciMarkers.Count -eq 0) { throw 'CI marker list unavailable' }
        foreach ($flagName in $ciMarkers) {
            $value = if ($Probe) { & $Probe $flagName } else { [System.Environment]::GetEnvironmentVariable($flagName) }
            # 空串与"设了值"同等看待：在不在场，不问取值
            if ($null -ne $value) { $marker = $flagName; break }
        }
    } catch {
        $marker = 'unknown'
    }
    if ($marker -eq 'unknown') {
        throw ('[assets] refusing to package: -KeepDevAssets skips the core-closure check and' +
               ' this environment could not be probed for CI flags - an unreadable probe' +
               ' counts as CI (run the local experiment where the probe works)')
    }
    if ($marker) {
        throw ('[assets] refusing to package: -KeepDevAssets (keep events/random and skip the' +
               ' core-closure check) is a local-experiment switch only, but this environment' +
               ' carries the CI flag ' + $marker + ' - a CI/release build must never skip the' +
               ' core-closure check (drop -KeepDevAssets, or unset that flag for local work)')
    }
    Write-Host ('[assets] -KeepDevAssets: keeping events/random and skipping the core-closure' +
                ' check - local experiment only, NOT a release shape') -ForegroundColor Yellow
}
# <<< release-asset-mode-guard

# 调用点：顶层无条件执行，早于任何清理/裁剪/构建（理由见上面那段注释）。
Assert-ReleaseAssetMode -DevAssets:$KeepDevAssets

# .iss 的 MyAppVersion 默认值是硬编码的，会与 pet\__init__.py 漂移（CI 同样从
# __version__ 注入），所以这里读同一个单一真相源，提示与编译都不写死版本。
function Get-PetVersion {
    $source = Join-Path $root 'pet\__init__.py'
    $match = Select-String -Path $source -Pattern "__version__ = '([^']+)'" | Select-Object -First 1
    if (-not $match) { throw "cannot read __version__ from $source" }
    return $match.Matches[0].Groups[1].Value
}

# 交给 ISCC 的完整参数表（提示语与 -Installer 共用，避免两处各写一遍再漂移）。
function Get-InstallerArgs {
    param([hashtable]$Spec)
    return @(
        "/DMyAppShortName=$($Spec.Name)",
        "/DMyAppExeName=$($Spec.Name).exe",
        "/DMyAppDir=..\dist-onedir\$($Spec.Name)",
        "/DMyAppId={{$($Spec.AppId)}",
        "/DMyAppDisplay=$($Spec.Display)",
        "/DMyAppVersion=$(Get-PetVersion)",
        'packaging\dsh-pet.iss'
    )
}

# 找 ISCC：显式 -ISCC > $env:INNO_ISCC > PATH > 常见安装位置（6.x / 7.x）。
# 找不到返回空串（调用方决定是"只打印命令"还是"报错退出"）。
function Find-ISCC {
    param([string]$Explicit)
    if ($Explicit) {
        if (-not (Test-Path $Explicit)) { throw "ISCC.exe not found: $Explicit" }
        return (Resolve-Path $Explicit).Path
    }
    if ($env:INNO_ISCC -and (Test-Path $env:INNO_ISCC)) { return $env:INNO_ISCC }
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $bases = @($env:ProgramFiles, ${env:ProgramFiles(x86)}) | Where-Object { $_ }
    foreach ($base in $bases) {
        foreach ($ver in 'Inno Setup 6', 'Inno Setup 7') {
            $candidate = Join-Path (Join-Path $base $ver) 'ISCC.exe'
            if (Test-Path $candidate) { return $candidate }
        }
    }
    return ''
}

# 机器可读的自检出口（tests/test_installer_variants.py 就靠它证明"提示指向真实
# 文件、且四个变体各自拿到自己的身份"）：只打印命令，不跑任何构建步骤。
if ($PrintInstallerCommand) {
    Write-Output ("installer-iscc=" + (Find-ISCC -Explicit $ISCC))
    Write-Output ("installer-args=" + ((Get-InstallerArgs -Spec $variants[$Variant]) -join ' '))
    exit 0
}

python scripts\verify_bundle_tts.py --environment
if ($LASTEXITCODE -ne 0) { throw '[tts] upgrade build dependencies with pip install -r requirements.txt' }

# 动态导入目标清单自检（三端单源：scripts\dynamic_hidden_imports.py）。fail-closed：
# 源码里新增了「运行期按字符串 import」的目标却忘了登记，构建在这里中止——否则冻结包
# 会在用户机器上第一次访问时 ModuleNotFoundError（源码测试全绿，启动 smoke 也看不到）。
# 守卫：tests/test_onedir_lazy_imports.py。
python scripts\dynamic_hidden_imports.py --check
if ($LASTEXITCODE -ne 0) { throw '[hidden] dynamic-import target list does not cover pet/ - build aborted' }

$name  = $variants[$Variant].Name
$entry = $variants[$Variant].Entry
$isGif = $variants[$Variant].Gif
$noChat = $variants[$Variant].NoChat

# ---------- Rust Harness（pet-harness，2026-11-11 R6） ----------
# 助手/headless 的引擎是 Rust 的 `pet-harness`，`pet\harness_client\locate.py` 会按
# 「打包形态 → 开发树 → PATH」找它。开发机上 `target\release` 永远在，于是**没随包的包**
# 在本机也"能用"，到干净机器才暴露成"引擎不可用"（R2 遗留的真实缺口）。
# 这里把这件事变成构建期的硬事实，四件事一次做完（单一实现：scripts\build_harness_bundle.py，
# 三端同一份）：
#   1. 构建 release 二进制（Windows 上用 `+crt-static`：产物只依赖 kernel32 一类系统
#      DLL，不需要用户机器装 VC++ 运行库——`_internal\bin\` 不在 DLL 搜索路径里，
#      动态 CRT 在这里就是"开发机能跑、用户机器报缺 DLL"）；
#   2. 过门禁：自述版本必须与清单一致、导入表里不许有非系统库/动态 CRT、在**剔掉
#      cargo/rustc 的 PATH** 下跑一次 `doctor`（证明不依赖系统 Rust 工具链）；
#   3. 写版本/哈希清单 + 第三方声明 + 许可全文（清单里的 sha256 是产物侧校验的锚点）；
#   4. 落进 `_internal\bin\`（下面 --add-data 的源目录就是它的暂存目录）。
$harnessStaging = Join-Path $root 'build\harness-bundle'
Write-Host "[harness] building/gating the Rust pet-harness for this bundle..." -ForegroundColor Cyan
python scripts\build_harness_bundle.py stage --staging $harnessStaging
if ($LASTEXITCODE -ne 0) { throw "[harness] pet-harness packaging stage failed: $LASTEXITCODE" }
$harnessBin = Join-Path $harnessStaging 'pet-harness.exe'
if (-not (Test-Path $harnessBin)) { throw "[harness] staging did not produce $harnessBin" }
Write-Host "[harness] staged: $harnessBin" -ForegroundColor Green


# Bridge is linked into dsh profiles via pnpm's link: protocol, which does NOT
# install the linked package's own dependencies, and the link target is usually
# the packaged copy (_internal) that ships without node_modules. Declaring any
# runtime dependency therefore bricks the user's entire dsh plugin tree on load
# (2026-09 incident: missing @deepseek-ai/dsh-llm, all profiles fail to start).
# Red line: the bridge must stay ZERO-dependency; enforce it at build time.
$bridgeManifest = Join-Path $root 'integrations\dsh-pet-bridge\package.json'
if (-not (Test-Path $bridgeManifest)) { throw "Bridge manifest missing: $bridgeManifest" }
# PowerShell 5.1 reads Get-Content using the system ANSI codepage by default;
# package.json is UTF-8 and its Chinese description would become invalid JSON.
$bridgeManifestJson = [System.IO.File]::ReadAllText($bridgeManifest, [System.Text.Encoding]::UTF8)
$bridgePackage = $bridgeManifestJson | ConvertFrom-Json
$bridgeDepNames = @()
foreach ($field in 'dependencies', 'peerDependencies', 'optionalDependencies') {
    $deps = $bridgePackage.$field
    if ($deps) { $bridgeDepNames += @($deps.PSObject.Properties | ForEach-Object { $_.Name }) }
}
if ($bridgeDepNames.Count -gt 0) {
    throw "[bridge] runtime dependencies are forbidden (zero-dependency red line): " +
          ($bridgeDepNames -join ', ') +
          " - hand-roll what you need inside index.js instead"
}
# Hermetic smoke: imports the plugin from a temp dir WITHOUT node_modules and
# checks the envelope shape. Needs only node (preinstalled on CI runners); the
# PR gate (node --test) covers environments without it.
$nodeExe = Get-Command node -ErrorAction SilentlyContinue
if ($nodeExe) {
    $smoke = Join-Path $root 'integrations\dsh-pet-bridge\verify_import.mjs'
    if (-not (Test-Path $smoke)) { throw "missing verify script: $smoke" }
    Write-Host "[bridge] verifying zero-dependency plugin import (hermetic smoke)..." -ForegroundColor Cyan
    & node $smoke
    if ($LASTEXITCODE -ne 0) { throw "[bridge] plugin import smoke test failed (exit $LASTEXITCODE)" }
    Write-Host "[bridge] import smoke OK" -ForegroundColor Green
} else {
    Write-Host "[bridge] node not found - smoke skipped (PR gate covers it)" -ForegroundColor Yellow
}

# GIF builds ship assets/characters_gif (webm dir must NOT be bundled, else runtime prefers webm)
$datas = if ($isGif) { 'assets/characters_gif;assets/characters_gif' } else { 'assets/characters;assets/characters' }
# no-chat 变体只排 chat 子系统本体（2026-10-17 起不再排 keyring）：
# 语音报时设置页与它的收费 TTS 后端（MiMo / 豆包都要 API Key）在四个变体里都在，
# 少了 keyring 的变体只能把 Key 留在**写它的那个进程**的内存里——而设置页跑在独立
# 进程（--settings），主程序读不到，界面却报「已保存」。四个变体三个平台都由
# tests/test_packaging_keyring_notices.py 钉住。
# no-chat 变体把**助手**一起排掉：助手硬依赖 chat 的工具内核（provider / 工具循环 /
# 确认卡 / 审计），只排 chat 会留下一个 import 链必断的 pet.assistant。
$excludes = if ($noChat) { @('--exclude-module', 'pet.chat', '--exclude-module', 'pet.assistant') } else { @() }
# PyOpenGL 与本应用无关（Qt 用自带 OpenGL），但其 freeglut_README.txt 是
# CP1252 编码，会触发 check_bundle_encoding 的 UTF-8 严格校验（该自检针对
# 中文资源，第三方 README 属误伤）；排除后包体也更小。
$excludes += @('--exclude-module', 'OpenGL')
# 本机 Python 环境里的 ML/数据科学全家桶（torch/transformers/datasets/
# langchain/pandas/spacy/playwright 等）会被 PyInstaller 模块图连带收集，
# 包体从 ~350M 膨胀到 5G+。全仓 grep 确认应用代码零引用，一律排除。
# 注意：这份排除清单是「打包机 Python 环境」的函数——换机/重装环境/新装库后
# 必须复查（新装的大库会再被连带收集）。
#
# **cv2 已于 2026-10-13 移出本清单**：快速识屏的本地 OCR 用的是 rapidocr，
# 而 rapidocr 的预处理/后处理**直接 import cv2**（图像缩放、旋转、形态学），
# 它现在是随包必带的运行时依赖，不再是"打包机污染"。留着这一条的实测后果：
# 冻结包的 OCR 全线不可用（.scratch/screen-capture/build_ocr-v3.log，v3 变体
# 专门为验证这条而打包，运行即失败）。numpy 同理，见下面那条。
foreach ($m in @('torch','transformers','datasets','langchain','langchain_core',
                 'langchain_openai','langsmith','langgraph','wandb','sentry_sdk',
                 'pandas','numba','llvmlite','pyarrow','polars','_polars_runtime_32',
                 'spacy','playwright','narwhals','sympy','fsspec')) {
    $excludes += @('--exclude-module', $m)
}
# Qt 绑定互斥（2026-09-22 实测：构建被直接中止——不修好这一条，edge-tts 根本
# 打不进包，因为 PyInstaller 在收集阶段就退出了）。
# 打包机上装了 PyQt5 时，上面那批库（连同 matplotlib 这类经笔记本/绘图栈被连带
# 收集的模块）里的 `qt_compat` 会**条件导入任意 Qt 绑定**，于是 hook-PyQt5 与
# 先运行的 hook-PySide6 冲突，PyInstaller 直接终止：
#   ERROR: Aborting build process due to attempt to collect multiple Qt bindings
#   packages: attempting to run hook for 'PyQt5', while hook for 'PySide6' has
#   already been run!
# 本应用只用 PySide6。按 PyInstaller 报错里给出的处置方式排除其余绑定，构建就
# 不再取决于打包机上恰好装了哪些 Qt 绑定（这正是「排除清单是打包机环境的函数」
# 那条例外的镜像情形：环境多装一个包就能让构建红）。
foreach ($m in @('PyQt5','PyQt6','PySide2')) {
    $excludes += @('--exclude-module', $m)
}
# 再把「把 Qt 绑定拖进来的那条上游链」一并排除（全仓 grep 确认应用零引用；同时
# 省下笔记本/绘图栈的几十 MB）。清单来自 2026-09-22 构建日志里实际出现的 hook。
foreach ($m in @('matplotlib','matplotlib_inline','seaborn','IPython','ipykernel',
                 'jupyter_client','jupyter_core','nbformat','zmq')) {
    $excludes += @('--exclude-module', $m)
}
# 构建机环境污染（2026-10-01 实测部署包 _internal：django 30MB + numpy 27MB）：
# 产品全仓（.py/.spec/.ps1/.json/.toml/.yaml）零 import，requirements.txt 也未声明；
# scripts\slim_bundle.py 的 FORBIDDEN_GLOBS 会对这批做构建期硬闸，这里先让
# PyInstaller 根本不收集。
#
# **numpy 已于 2026-10-13 移出本清单**：快速识屏的本地 OCR 直接 import numpy
# （pet\screen_capture\ocr.py 把 QImage 像素缓冲转成 BGR 数组），它已是随包依赖，
# 也已在 requirements.txt 里声明。留着这条的实测后果与 cv2 一样：冻结包里 OCR
# 直接 ImportError（v3 变体实测），而产品界面看不出来——只在用户点「截图提取文字」
# 时才报"依赖缺失"。slim_bundle.py 的 FORBIDDEN_GLOBS 同步移除了 numpy 条目，
# 否则每一次构建都会红在一个完全正常的产物上。
foreach ($m in @('django','hypothesis')) {
    $excludes += @('--exclude-module', $m)
}
# keyring 必须显式收集，且**四个变体都要**（API Key 的系统安全存储）：no-chat 变体把
# pet.chat 排掉了，静态分析因此摸不到 keyring（chat 的 SecretStore 是它原来的唯一入口），
# 而语音报时的收费后端（pet/tts/mimo、pet/tts/doubao）照旧收 API Key。少了它，凭据只能
# 留在写它的进程内存里，主程序永远读不到（见上面 $excludes 那段）。
$keyringCollect = @('--collect-all', 'keyring')
# **keyring 的 Windows 后端要 win32ctypes**（pywin32-ctypes 包，import 名 `win32ctypes`）。
#
# 注意归因（2026-10-19 核验，纠正先前的说法）：4.3.3 的包**并不缺它**。两项证据要分开看：
# ① 产物层：`CArchiveReader` 读 4.3.3 部署 exe 的内嵌 PYZ，里面有 27 个 `win32ctypes.*`
#    模块（PyInstaller 自带 hook-win32ctypes 收的；`_internal` 目录里看不到它只是"纯 Python
#    模块进 PYZ"的正常表现）。
# ② 模块层（**不是**冻结进程）：以产物 `_internal` 作 sys.path、`python -S` 隔离系统
#    site-packages，`import win32ctypes.pywin32.win32cred` 成功——这只说明包内那份源码能被
#    同版本解释器加载，不能当成"冻结运行时已验证"（keyring 本体会因 jaraco 只在 PYZ 里而
#    在这条路径下 ImportError）。
# 所以"缺这个模块"不是那次 401 的根因。
#
# 仍然显式收集，理由换成加固：那条收集是**隐式**的，依赖 PyInstaller hook 与 keyring
# 版本恰好的配合；hook 消失或依赖布局变化就静默丢，症状是钥匙串后端不可用（凭据只活在
# 写它的进程内存里：界面显示"已保存"、重启后读到空）。显式收集让这件事在构建期可见，
# 并进 `scripts/verify_bundle_tts.py` 的 **Windows** 兜底清单（缺了退出码 4；Linux/macOS
# 不装这个依赖，门禁不许要求它）。
$keyringCollect += @('--collect-all', 'win32ctypes')
# 随包分发的许可与声明：assets\sounds\duck 下的内置点击音是 MeteorNOX 的 MIT 素材，
# 许可正文写在仓根 THIRD_PARTY_NOTICES.md 第 1 节——只打 assets\sounds 等于只分发素材、
# 不分发许可。两份都落在 _internal（onedir 的数据根），安装包整目录拷贝即随分发。这两行
# 与 assets\icon.ico 那行刻意写成内联的 --add-data：它们属于产品核心资产、不在任何声明的
# 范围里，漏掉不报错（守卫：tests/test_packaging_keyring_notices.py）。
#
# 声明型数据（每份 module.toml、包目录里的样式表与契约资产、pet\ 下那三个数据目录、
# 以及声明里 bundled_data 认领的数据根）**不在这里手写**：那是
# scripts\packaging_datas.py 从 `pet\*\module.toml` 派生的活清单，三端共用同一份实现。
# 手写时代这里躺着 15 行 `--add-data ... module.toml`：同一事实的三份抄本（三端各一份），
# 新增模块漏抄一处不报错，只在那个平台的产物里静默回退静态清单。派生之后：
#   * 名册 = module_manifest.discover（装载期与打包期同一份实现，没有第二份目录名册）；
#   * no-chat 的闸门 = dynamic_hidden_imports.EXCLUDED_IN_NO_CHAT（与 --exclude-module
#     同一个判据的两个投影：被排除的包，它的声明与载荷一定不随那个变体走。否则
#     --add-data 建出来的 pet\chat\ 目录只有 module.toml、没有 __init__.py，那是
#     PEP 420 命名空间包，load_declared 会把声明判死，主进程与 --settings 都起不来）。
# 守卫：tests/test_module_manifest.py（缺声明 / 漂移 / no-chat / 三端布局）。
# GIF variants: generate GIF assets from webm first (auto when missing, -Gif forces regen)
if ($isGif -and -not $Gif -and -not (Test-Path 'assets\characters_gif')) {
    $Gif = $true
}
if ($Gif) {
    Write-Host "[1/3] Generating GIF assets..." -ForegroundColor Cyan
    python scripts\convert_to_gif.py --force --clean
    if ($LASTEXITCODE -ne 0) { throw "convert_to_gif failed: $LASTEXITCODE" }
}

# 构建前停掉正在运行的旧 exe，避免活进程占用产物
# （进程加载的 Qt 插件会锁住 PySide6\*.dll / translations，导致瘦身删除报
#  WinError 5 拒绝访问）。属构建期自愈，不触碰用户数据。
$running = Get-Process -Name $name -ErrorAction SilentlyContinue
if ($running) {
    Write-Host "[build] stopping running $name before build/post-processing..." -ForegroundColor Yellow
    $running | Stop-Process -Force
    Start-Sleep -Milliseconds 800
}

Write-Host "[0/3] Generating app icon..." -ForegroundColor Cyan
python scripts\make_icon.py
if ($LASTEXITCODE -ne 0) { throw "make_icon failed: $LASTEXITCODE" }

# 素材硬门（2026-10-08）：帧序列产物 assets\characters\<角色>\frameseq\ 是刻意
# 不入库的派生产物（.gitignore），只在构建机的素材源里存在。worktree / 新克隆
# 天然没有它，而上面 $datas 对非 GIF 变体**整树拷贝** assets\characters——素材
# 在就进包、缺了也不报错，于是缺帧序列的包会被静默打出来，用户长期看到未转换
# 素材（白边）。这里在 PyInstaller 起跑前验证每个 clip 都有当前世代的帧序列
# 产物，非零即中止（脚本自己的中文报错已打到 stderr，含怎么补）。
# GIF 变体跳过本门：它打包的是 assets\characters_gif（由 convert_to_gif.py
# 从 webm 直出 GIF），素材树里没有也没有 frameseq 这一层，本门不适用。
if (-not $isGif) {
    Write-Host "[frameseq] verifying frame-sequence material completeness..." -ForegroundColor Cyan
    python scripts\check_frameseq_bundle.py
    if ($LASTEXITCODE -ne 0) { throw "check_frameseq_bundle failed: $LASTEXITCODE" }
    Write-Host "[frameseq] frame-sequence material OK" -ForegroundColor Green
}

# 采集后端硬门（2026-10-11）：游戏帧率段的读数是子进程跑官方独立程序拿到的，
# 程序本体随 Windows 包分发（resources\presentmon\，见下面的 --add-data）。
# 缺件或换版时产品**不崩**——那一段按 unsupported 不占位、卡片写"缺少内置采集
# 程序"，于是少打了后端的包在界面上看起来完全正常，只是这个功能永远不出数。
# 这里在 PyInstaller 起跑前按 pet\island\game_fps.py 的单一真相源（文件名 + SHA256）
# 再叠一条产品自己没做的架构校验（必须 x86-64：上游 x64 与 ARM64 是两个文件，
# 混进 ARM 二进制的话在 ARM 机器上会得到一段永远采不到数的读数），非零即中止。
# 非 Windows 平台（build_linux.sh / build_macos.sh）不加载也不捆这个后端：
# pet\island\game_fps.py 在那两个平台上整段按 unsupported 呈现。
Write-Host "[presentmon] verifying bundled game-FPS capture backend..." -ForegroundColor Cyan
python scripts\verify_presentmon.py
if ($LASTEXITCODE -ne 0) { throw "verify_presentmon failed: $LASTEXITCODE" }
Write-Host "[presentmon] capture backend OK" -ForegroundColor Green

# 本地 OCR 模型硬门（2026-10-13）：快速识屏的「截图提取文字」走随包的三个
# ONNX 模型（resources\rapidocr_models\，30.3 MiB / 31.7 MB 实测，见下面的
# --add-data）。
# 缺件或换版时产品**不崩**——要么直接报"缺少本地 OCR 模型文件…请重新安装"，
# 要么更坏：识别静默变差（错字/漏行），用户只会觉得"这个识屏不准"。所以这里
# 在 PyInstaller 起跑前按"文件名 + sha256"挡住，打完之后再在产物里验一次
# （--add-data 只保证"源目录存在就拷"，源目录缺失时 PyInstaller 一个错都不报）。
Write-Host "[rapidocr] verifying bundled local OCR models..." -ForegroundColor Cyan
python scripts\verify_rapidocr_models.py
if ($LASTEXITCODE -ne 0) { throw "verify_rapidocr_models failed: $LASTEXITCODE" }
Write-Host "[rapidocr] local OCR models OK" -ForegroundColor Green

# rapidocr 自己的两份配置数据（config.yaml / default_models.yaml）也必须进包：
# 只带模型的包在冻结环境里连引擎都构造不出来（2026-10-13 实测 v1 变体，
# 见 .scratch/screen-capture/build_ocr-v1.log）。为什么不用 --collect-data
# rapidocr：那会把它 wheel 自带的同一批 30.3 MiB 模型再收一份（v2 变体实测），
# 而模型我们只从 resources\ 拿一份；所以只显式补这两份 yaml。
$rapidocrDir = (& python -c "import os, rapidocr; print(os.path.dirname(rapidocr.__file__))").Trim()
if (-not $rapidocrDir) { throw "[rapidocr] cannot resolve the rapidocr package directory" }
foreach ($cfgName in @('config.yaml', 'default_models.yaml')) {
    if (-not (Test-Path (Join-Path $rapidocrDir $cfgName))) {
        throw "[rapidocr] package data missing in $rapidocrDir : $cfgName"
    }
}
$rapidocrData = @(
    '--add-data', 'resources\rapidocr_models;resources\rapidocr_models',
    '--add-data', "$rapidocrDir\config.yaml;rapidocr",
    '--add-data', "$rapidocrDir\default_models.yaml;rapidocr"
)

# 两个模块必须显式 hidden-import（2026-10-13 交叉审查 B1；切片 5 加了第二个）：
#
# 1. 宿主侧引擎 `pet.screen_capture.ocr`——截图动作走的是**动态** seam
#    （`pet\screen_capture\actions.py` 用 importlib 按字符串 `OCR_MODULE = "ocr"`
#    解析它），全仓没有一处静态 import 指向它。PyInstaller 的静态分析从入口
#    `packaging\pet_entry.py` 出发摸不到这个模块，于是**原件全在、模块不在**：
#    模型和 rapidocr 配置都随包，冻结包里却解析不出引擎，右键「截图 → 提取文字」
#    永远置灰（实测见 .scratch\screen-capture\build_ocr_hidden.out 的 NO-HIDDEN
#    那一轮）。这里显式把它拉进模块图，它的依赖（rapidocr / cv2 / numpy /
#    onnxruntime）随之被静态收集。
#
# 2. 识别子进程 `pet.screen_capture.ocr_worker`（切片 5）——它的模块名只出现在
#    命令行字符串里（`<exe> --ocr-worker`，见 pet\screen_capture\ocr.py 的
#    worker_command），静态分析同样摸不到。缺它不会崩，只是每次识屏都报"起不了
#    工作进程"。入口里的 `from pet.__main__ import _run_ocr_worker` 现在**恰好**
#    能把它捎进图（静态分析会进 if 分支），但那条路由随时可能被挪走/改成惰性
#    import——本参数是不依赖这种巧合的那一份保证，产物侧的门会把它验回来。
$rapidocrHidden = @(
    '--hidden-import', 'pet.screen_capture.ocr',
    '--hidden-import', 'pet.screen_capture.ocr_worker'
)

# 另一类「静态分析看不见的 import」（2026-10-31 起）：**运行期按字符串解析**。
# 2026-10-30 的启动提速把两处 import 改成惰性解析，PyInstaller 因此收不到目标
# 模块，冻结包里第一次访问就直接 ModuleNotFoundError：
#   1. `pet/context_menus/__init__.py` 改成 PEP 562 `__getattr__` +
#      `import_module(".modern", __name__)`。`pet/context_menu.py` 顶层
#      `from .context_menus import build_modern_menu` 一执行就走到它 ⇒
#      **主窗启动即崩**（实机弹 "Unhandled exception in script: No module named
#      'pet.context_menus.modern'"）。
#   2. `pet/assistant/panel.py` 用 `heavy_imports.lazy_module("pet.assistant.X")`
#      挡住顶层 import；字符串在运行期才变成 import。其中 5 个模块除这条字符串
#      外没有任何静态 import ⇒ 面板第一次用到搜索 / 计划卡 / 计划视图 / 提问卡
#      时才崩（打开助手时不崩，所以肉眼更难发现）。
# **清单只有一份**：`scripts\dynamic_hidden_imports.py`（2026-11-01 起三端共用）。
# 以前这里是手写的 `$lazySeamHidden`，而 Linux/macOS 两个 shell 脚本一条都没带 ⇒
# 那两端的包一启动就 `ModuleNotFoundError: pet.context_menus.modern`（Astra 发布
# 阻塞）。现在三端都从单源取参数，chat 归属也由单源按变体名判（no-chat 变体不拿
# `pet.assistant.*` / `pet.chat.*`：`--exclude-module` 整包排除，再 hidden-import
# 与排除清单自相矛盾）。清单必须覆盖 `pet/assistant/panel.py` **全部**
# `lazy_module("…")` 字面量，而不是只列当前用到的几个。
# 机器守卫：`tests/test_onedir_lazy_imports.py`（三端参数 + 静态模拟冻结包）。
$dynamicHidden = @(& python scripts\dynamic_hidden_imports.py --variant $Variant)
# 空清单是致命的（等于把这次事故原样带回来）：fail-closed，绝不"没有就跳过"。
if ($LASTEXITCODE -ne 0 -or $dynamicHidden.Count -lt 2) {
    throw "[hidden] cannot resolve the shared dynamic-import target list for $Variant"
}

# 声明型数据的 --add-data（module.toml / 包目录里的样式表与契约资产 / pet\ 下的数据
# 目录 / 声明认领的 bundled_data）同样只有一份实现：scripts\packaging_datas.py。
# 名册来自 module_manifest.discover（没有第二份目录名册），no-chat 的闸门来自
# dynamic_hidden_imports.EXCLUDED_IN_NO_CHAT（与 --exclude-module 同源）。
# 守卫：tests/test_module_manifest.py。
$declarationData = @(& python scripts\packaging_datas.py --variant $Variant --platform windows)
# 空清单是致命的：等于产物里一份声明都没有（全部静默回退静态清单），fail-closed。
if ($LASTEXITCODE -ne 0 -or $declarationData.Count -lt 2) {
    throw "[datas] cannot derive the declaration data list for $Variant"
}

# DLL 冲突隔离（issue: Qt6Core "procedure not found" / 找不到指定的程序）：
# conda 的 Library\bin 与 MiKTeX 的 bin\x64 各自携带一套 Qt6/ICU DLL（版本与
# PySide6 6.11 不匹配）。PyInstaller 的 bindepend 会按 PATH 解析 Qt6Core.dll 的
# icuuc.dll 依赖并把 conda 的 ICU 75 打进包内，运行时 QtCore 加载即报
# "DLL load failed ... 找不到指定的程序"。这里在构建期间把这两类目录从 PATH
# 剔除，让 bindepend 只看到 PySide6 自带 DLL 与系统 System32 的兼容 ICU。
# 注意：若 PySide6 是 conda 包（DLL 在 Library\bin），此剔除会导致 DLL 缺失，
# 此时应改用 pip 版 PySide6 构建（DLL 在 site-packages\PySide6）。
$env:PATH = ($env:PATH -split ';' | Where-Object {
$_ -and $_ -notmatch '(?i)(conda|miniconda)[\\/].*[\\/]Library[\\/]bin$' -and
    $_ -notmatch '(?i)[\\/]envs[\\/].*[\\/]Library[\\/]bin$' -and
        $_ -notmatch '(?i)MiKTeX[\\/]miktex[\\/]bin'
}) -join ';'

# 注：运行中的旧 exe 已在进入本块之前统一停掉（见上面的 $running 段），
# 否则 PyInstaller 无法覆盖 exe，后续瘦身也会因 DLL 被活进程锁定而失败。
Write-Host "[1/3] PyInstaller --onedir building $name ..." -ForegroundColor Cyan
# 注入变体标识：配置目录/会话/开机自启按变体隔离（pet/config.py 读取）。
# 必须写 BOM-free UTF-8：PowerShell 5.1 的 Set-Content -Encoding UTF8 会带
# BOM，且内容若含中文再被旧编辑器按 GBK 另存就会污染产物（issue #26）。
$variantPy = Join-Path $root 'packaging\build_variant.py'
[System.IO.File]::WriteAllText(
    $variantPy,
    "VARIANT = '$Variant'`n",
    [System.Text.UTF8Encoding]::new($false)
)
# 运行期图标（窗口/标题栏）也要进包：上面的 --icon 只把图标写进 exe 的**文件图标**
# 资源，窗口图标由 pet/application_icon.py 从 <_MEIPASS>\assets\icon.ico 读。
# 漏掉这一行不会有任何报错（只有源文件不存在时 PyInstaller 才会挡下），因此由
# tests/test_application_icon.py 的打包契约测试守着。见 docs\ONEDIR_PACKAGING.md
# 「运行期应用图标」。
# 声明型数据（module.toml 等）的 --add-data 全部来自 @declarationData（见上）：
# onedir 把 pet/ 的 .py 打进 PYZ，磁盘上没有这些目录，漏掉的后果不是报错，
# 而是产物里扫不到声明、静默回退 pet/features.py 的静态清单（声明层等于没跑）。
# `.spec` 的归属：PyInstaller 生成的 `dsh-pet-standalone-<变体>.spec` 落在仓根，
# 那是**产物**（`*.spec` 在 .gitignore 里），三端都不读它——去 .spec 里补
# `--add-data` 不会进任何构建（2026-11-24 的 model_catalog 事故就是这么来的）。
# 别用 `--specpath` 把它挪进构建目录：PyInstaller 6.x 按 **spec 所在目录**解析
# 相对的 `--add-data` 源（不是 cwd），实测 `--specpath out/spec` + `--add-data
# "data:data"` 直接 `ERROR: Unable to find .../out/spec/data`。要挪就得把所有
# 数据源改成绝对路径，那是必须真跑一次构建才敢动的改动。守卫：tests/test_module_manifest.py。
python -m PyInstaller --noconfirm --clean --onedir --windowed --noupx `
    --name $name `
    --distpath dist-onedir `
    --workpath build-onedir `
    --icon assets\icon.ico `
    --collect-all imageio_ffmpeg `
    --collect-all certifi `
    --collect-all PySide6.QtMultimedia `
    --collect-all edge_tts `
    --collect-all aiofiles `
    --collect-all tzdata `
    --collect-all psutil `
    @keyringCollect `
    --add-data $datas `
    --add-data "assets\big_blue_fat_fish;assets\big_blue_fat_fish" `
    @declarationData `
    --add-data "assets\sounds;assets\sounds" `
    --add-data "assets\chat;assets\chat" `
    --add-data "assets\icon.ico;assets" `
    --add-data "LICENSE;." `
    --add-data "THIRD_PARTY_NOTICES.md;." `
    --add-data "integrations;integrations" `
    --add-data "resources\presentmon;resources\presentmon" `
    --add-data "$harnessStaging;bin" `
    @rapidocrData `
    @rapidocrHidden `
    @dynamicHidden `
    @excludes `
    $entry
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed: $LASTEXITCODE" }

$appDir = Join-Path $root "dist-onedir\$name"
if (-not (Test-Path $appDir)) { throw "Build output missing: $appDir" }

# ---------- Bridge 零依赖防线（2026-09 事故：缺 @deepseek-ai/dsh-llm 导致
# 用户整个 dsh 插件树加载失败） ----------
# 桥接插件必须零外部依赖（package.json 不声明 dependencies）。PyInstaller 的
# --add-data 若把本机残留的 node_modules junction 复制进产物，在这里剥掉；
# 随后在 dist 副本上跑 hermetic 冒烟（拷进无 node_modules 的临时目录再 import），
# 任何外部 bare import 都会直接判构建失败，而不是在用户机器上炸掉 dsh。
Write-Host "[bridge] enforcing zero-dependency bundle..." -ForegroundColor Cyan
python scripts\fix_bridge_bundle.py --app-dir $appDir
if ($LASTEXITCODE -ne 0) { throw "Bridge zero-dependency check failed: $LASTEXITCODE" }
Write-Host "[bridge] zero-dependency bundle OK" -ForegroundColor Green

# =====================================================================
# Qt runtime post-build (issue: shiboken6 "找不到指定的模块")
# =====================================================================
# conda 版 PySide6 的 Qt6 runtime DLL 位于 <env>\Library\bin（不在
# site-packages\PySide6），PyInstaller 只收集了 .pyd 绑定，导致运行时
# QtCore.pyd 加载失败。这里用 sys.prefix 定位 conda 环境（不猜目录层数），
# 独立成 post-build 阶段：把 Qt6*.dll 与已验证的非系统依赖复制进 bundle
# 的 PySide6 runtime 目录，并兜底补齐 platform plugin。
# 注意：本段 Write-Host 消息保持纯 ASCII——PowerShell 5.1 按系统 ANSI
# 码页解析 .ps1，可执行字符串里的中文在 GBK 环境下会破坏引号配对。
$pythonPrefix = (& python -c "import sys; print(sys.prefix)").Trim()
$condaBin = Join-Path $pythonPrefix "Library\bin"
$condaQtPlugins = Join-Path $pythonPrefix "Library\lib\qt6\plugins"
$bundlePySide = Join-Path $appDir "_internal\PySide6"
$bundleShiboken = Join-Path $appDir "_internal\shiboken6"

# 此前已用 pefile 解析出的 conda Qt6 非系统依赖（Q6 运行必需）
$qtNonSystemDeps = @(
    'MSVCP140.dll','MSVCP140_1.dll','MSVCP140_2.dll',
    'VCRUNTIME140.dll','VCRUNTIME140_1.dll',
    'double-conversion.dll','freetype.dll','libcrypto-3-x64.dll',
    'libpng16.dll','pcre2-16.dll','zlib.dll','zstd.dll',
    'icudt75.dll','icuin75.dll','icuuc75.dll'
)

Write-Host "[Qt] Python prefix: $pythonPrefix"

if (Test-Path (Join-Path $condaBin 'Qt6Core.dll')) {
    # ---------- conda 版 PySide6：补充 Qt runtime ----------
    Write-Host "[Qt] Runtime source: $condaBin"
    Write-Host "[Qt] Copying runtime..."
    if (-not (Test-Path $bundlePySide)) { throw "[Qt] bundle PySide6 dir missing: $bundlePySide" }
    Get-ChildItem $condaBin -Filter 'Qt6*.dll' -ErrorAction SilentlyContinue | ForEach-Object {
        Copy-Item $_.FullName $bundlePySide -Force
    }
    foreach ($dep in $qtNonSystemDeps) {
        $depSrc = Join-Path $condaBin $dep
        if (Test-Path $depSrc) { Copy-Item $depSrc $bundlePySide -Force }
    }
    # conda PySide6/Shiboken 共享 DLL 在 Library\bin，不在 site-packages\shiboken6
    # Shiboken.pyd 直接依赖 shiboken6.cp310-win_amd64.dll（conda 命名），
    # QtCore.pyd 直接依赖 pyside6.cp310-win_amd64.dll（conda 命名）——
    # 缺任何一个都会报 "DLL load failed while importing ..."。
    $shibokenDll = Join-Path $condaBin 'shiboken6.cp310-win_amd64.dll'
    if (Test-Path $shibokenDll) {
        Copy-Item $shibokenDll $bundleShiboken -Force
        Write-Host "[Qt] copied shiboken6.cp310-win_amd64.dll to shiboken6/"
    }
    $pyside6Dll = Join-Path $condaBin 'pyside6.cp310-win_amd64.dll'
    if (Test-Path $pyside6Dll) {
        Copy-Item $pyside6Dll $bundlePySide -Force
        Write-Host "[Qt] copied pyside6.cp310-win_amd64.dll to PySide6/"
    }
    Write-Host "[Qt] Copying plugins..."
    $dstPlatforms = Join-Path $bundlePySide 'plugins\platforms'
    if (-not (Test-Path (Join-Path $dstPlatforms 'qwindows.dll'))) {
        if (Test-Path (Join-Path $condaQtPlugins 'platforms')) {
            if (-not (Test-Path $dstPlatforms)) { New-Item -ItemType Directory -Path $dstPlatforms -Force | Out-Null }
            Copy-Item (Join-Path $condaQtPlugins 'platforms\*') $dstPlatforms -Force
            Write-Host "[Qt] copied platform plugins from $condaQtPlugins"
        } else {
            throw "[Qt] qwindows.dll missing and conda plugin dir not found: $condaQtPlugins"
        }
    }
    Write-Host "[Qt] Runtime validation OK" -ForegroundColor Green

    # ---------- Fix Python SSL DLL missing for conda builds ----------
    # Copy Python SSL dependencies (libcrypto/libssl) from conda Library/bin to bundle _internal root
    # Required because _ssl.pyd (Python's SSL module) depends on these DLLs, they aren't always collected automatically
    foreach ($dep in @('libcrypto-3-x64.dll', 'libssl-3-x64.dll')) {
        $depSrc = Join-Path $condaBin $dep
        $depDst = Join-Path $appDir "_internal\$dep"
        if (Test-Path $depSrc) {
            Copy-Item $depSrc $depDst -Force
            Write-Host "[SSL] copied $dep to bundle _internal/ (fixes import ssl DLL load error)"
        }
    }
} else {
    Write-Host "[Qt] pip PySide6 (Qt6 DLL bundled), runtime copy skipped" -ForegroundColor Yellow
}

# ---------- Qt runtime 硬性验证（无论 conda/pip 都执行） ----------
$qtRequired = @(
    'Qt6Core.dll','Qt6Gui.dll','Qt6Widgets.dll','plugins\platforms\qwindows.dll'
)
foreach ($rel in $qtRequired) {
    $full = Join-Path $bundlePySide $rel
    if (-not (Test-Path $full)) { throw "[Qt] required file missing in bundle: $rel" }
}
if (Test-Path (Join-Path $condaBin 'Qt6Core.dll')) {
    foreach ($dep in $qtNonSystemDeps) {
        if (-not (Test-Path (Join-Path $bundlePySide $dep))) {
            throw "[Qt] conda Qt dependency missing in bundle: $dep"
        }
    }
    # 验证 shiboken6.cp310-win_amd64.dll 与 pyside6.cp310-win_amd64.dll 已进 bundle
    if (-not (Test-Path (Join-Path $bundleShiboken 'shiboken6.cp310-win_amd64.dll'))) {
        throw "[Qt] shiboken6.cp310-win_amd64.dll missing in bundle shiboken6/"
    }
    if (-not (Test-Path (Join-Path $bundlePySide 'pyside6.cp310-win_amd64.dll'))) {
        throw "[Qt] pyside6.cp310-win_amd64.dll missing in bundle PySide6/"
    }
}
Write-Host "[Qt] Runtime validation OK" -ForegroundColor Green

# ---------- App-local VC runtime for the Qt platform plugin ----------
# qwindows.dll imports MSVCP140.dll / VCRUNTIME140*.dll. pip PySide6 keeps them
# under _internal\PySide6, but the loader resolves a plugin's own dependencies
# from the executable (or _internal) directory and the plugin directory, not
# from PySide6\. A clean Windows 10 machine without the VC++ 2015-2022
# redistributable therefore reports "no Qt platform plugin could be initialized"
# even though QtCore imported fine. Copy them next to the plugin as well.
$vcRuntimeDlls = @('MSVCP140.dll','MSVCP140_1.dll','MSVCP140_2.dll','VCRUNTIME140.dll','VCRUNTIME140_1.dll')
$vcTargets = @($appDir, (Join-Path $appDir '_internal'), (Join-Path $bundlePySide 'plugins\platforms'))
foreach ($vcName in $vcRuntimeDlls) {
    $vcSrc = Join-Path $bundlePySide $vcName
    if (-not (Test-Path $vcSrc)) { continue }
    foreach ($vcDst in $vcTargets) {
        if (-not (Test-Path $vcDst)) { New-Item -ItemType Directory -Path $vcDst -Force | Out-Null }
        Copy-Item $vcSrc (Join-Path $vcDst $vcName) -Force
    }
}

# DLL 冲突自检（issue: Qt6Core "procedure not found"）：若构建环境 PATH 里混入
# conda/MiKTeX 的 Qt6 或 ICU DLL，PyInstaller 会错误打包进 onedir 目录，运行时
# QtCore 加载报 "找不到指定的程序"。此处扫描产物，发现即中止并给出明确指引。
# 注：我们主动补进 _internal\PySide6 的 Qt6/ICU DLL（conda Qt 自身运行所需的
# icu*.dll）属预期，自检白名单排除该 runtime 目录；其他位置出现的意外
# ICU/Qt6 DLL 仍按原规则报告冲突。
# pip PySide6 6.11.2 and the bundled Poppler runtime both use ICU 78.3.
# PyInstaller resolves Poppler's ICU dependencies into _internal root, so
# location alone is not enough to classify these files as a conflict. Keep
# rejecting stale/foreign ICU versions, while allowing this known-compatible
# pair only after checking the file version.
$allowedIcu = @('icuuc.dll', 'icudt78.dll')
$badIcu = Get-ChildItem -Recurse -Path $appDir -Filter 'icu*.dll' -ErrorAction SilentlyContinue |
    Where-Object {
        if ($_.DirectoryName -like '*\_internal\PySide6') { return $false }
        $version = $_.VersionInfo.FileVersion
        -not ($allowedIcu -contains $_.Name -and $version -like '78, 3, 0, 0*')
    }
$badQt = Get-ChildItem -Recurse -Path $appDir -Filter 'Qt6*.dll' -ErrorAction SilentlyContinue |
    Where-Object {
        # pip PySide6 wheels are collected by PyInstaller into _internal root;
        # conda builds and manually copied runtimes use PySide6/.  Both are
        # valid locations, while nested foreign runtime directories remain
        # rejected.
        $_.DirectoryName -notlike '*\_internal' -and
            $_.DirectoryName -notlike '*\PySide6*' -and
            $_.DirectoryName -notlike '*\shiboken6*'
    }
if ($badIcu -or $badQt) {
    $names = @($badIcu.Name) + @($badQt.Name)
    throw "Bundle contains incompatible Qt/ICU DLLs ($($names -join ', ')). " +
        "This causes 'DLL load failed ... 找不到指定的程序'. Build with a PATH " +
        "that excludes conda Library\bin and MiKTeX miktex\bin."
}

# ---------- onedir 瘦身（scripts\slim_bundle.py，2026-09） ----------
# 移除静态零引用 + 代码零使用的模块与冗余资源：Qt Quick/QML/VirtualKeyboard
# 栈、Mesa 软件 OpenGL 后备（opengl32sw.dll）、非 zh/en 的 Qt 翻译、
# Pillow AVIF 插件。slim_bundle.py 先做依赖闭包校验（任一保留二进制仍 import
# 待删文件即中止），删除后再校验必需清单（Qt 核心/平台插件/ffmpeg 多媒体插件/
# Python 绑定），任何一步失败都 throw，绝不静默产出残缺包。
# QtPdf **不在**移除清单（2026-10-31）：聊天附件读 PDF 走 PySide6.QtPdf
# （pet\chat\pdf_document.py），Qt6Pdf.dll / QtPdf.pyd / qpdf.dll 都是运行时文件。
# 旧白名单条目早于这个功能，害得默认构建被自己的闭包校验挡下（QtPdf.pyd 仍
# import qt6pdf.dll → exit=5）；撤回条目而不是给这两个文件开白名单，闭包校验
# 照样会拒绝真正缺依赖的包。
# 位置约束：必须在上面 Qt runtime 复制之后——否则复制会把刚删掉的 DLL 带回来。
# 输出消息保持纯 ASCII——PowerShell 5.1 按 ANSI 码页解析可执行字符串。
if (-not $SkipSlim) {
    Write-Host "[1.5/3] Slimming bundle (unused Qt modules / redundant resources)..." -ForegroundColor Cyan
    python scripts\slim_bundle.py --app-dir $appDir
    if ($LASTEXITCODE -ne 0) { throw "Bundle slimming failed: $LASTEXITCODE" }
    Write-Host "[slim] bundle slimmed" -ForegroundColor Green

}

# ---------- Rust Harness 落点 + 产物侧校验（2026-11-11 R6） ----------
# --add-data 从已验的暂存目录拷贝；这里独立检查瘦身后的产物（与 presentmon/rapidocr
# 的"产物里再验一次"同一口径）：把同一份已校验的二进制 + 清单 + 许可放进
# `_internal\bin\`，然后立刻在产物里验哈希、自述版本、动态依赖，并在**剔掉 cargo/rustc
# 的 PATH** 下跑一次 `doctor`。任何一项不过都中止构建——绝不产出一个"本机能用、
# 用户机器上没有引擎"的包。
# 位置：必须在瘦身**之后**（与 presentmon/rapidocr 的产物侧校验同一处口径）——
# 瘦身是最后一批会删文件的动作，校验排在它前面就管不住瘦身把引擎删掉的那一天。
# 守卫：tests/test_harness_packaging.py（三端参数 + 这行调用 + 顺序 + locate 落点一致）。
Write-Host "[harness] placing pet-harness into the built bundle..." -ForegroundColor Cyan
python scripts\build_harness_bundle.py stage --staging $harnessStaging --no-build --app-dir $appDir
if ($LASTEXITCODE -ne 0) { throw "[harness] bundled pet-harness verification failed: $LASTEXITCODE" }
Write-Host "[harness] bundle carries a gated pet-harness (see _internal\bin\pet-harness.manifest.json)" -ForegroundColor Green

# ---------- 源清单（2026-11-29，B2 改判：以源清单追溯，不伪称 git） ----------
# 这棵产品树没有 git 提交（`pet/harness_client/` 从未 `git add`），所以"这个包出自哪份
# 源码"不能用 commit id 也不能用"工作树干净"回答。清单逐文件记相对路径 + sha256，再给一棵
# 树的摘要；它**不写** commit，也不写 clean。落点就是数据根（onedir 的 `_internal`），
# --verify 会把刚落盘的那一份重读一遍确认无损。
Write-Host "[source] writing the product source manifest..." -ForegroundColor Cyan
python scripts\source_manifest.py write --root $root --name dsh-pet --verify --out (Join-Path $appDir "_internal\dsh-pet.source-manifest.json")
if ($LASTEXITCODE -ne 0) { throw "[source] product source manifest failed: $LASTEXITCODE" }
Write-Host "[source] bundle carries _internal\dsh-pet.source-manifest.json" -ForegroundColor Green

# ---------- 内置素材只带 core 闭包（2026-10-22 定的发布形态，2026-10-31 落地到本脚本） ----------
# CI 在 PyInstaller **之前**删源码树里的四个目录（.github\workflows\build-windows.yml 的
# "Slim bundled assets to core closure"）。本机构建以前没有这一步，而 --add-data 对
# assets\characters 是**整树**拷贝，于是开发机那份完整素材树（events/random）原样进了
# payload：包体多几百 MB、与"精简内置"的发布形态不符，并且
# scripts\verify_installer.ps1 的严格口径（"发行包不得夹带开发机素材"）必然判红——
# 也就是说本机打出来的包只能带 -AllowDevAssets 验收，永远过不了发布口。
#
# 这里裁的是**产物**，不是像 CI 那样裁源码树，三条理由：
#   1. 产物才是发布物，裁剪直接作用于最终要分发的那一份；
#   2. 开发机的完整素材树不该被一次构建毁掉：frameseq 删掉后要重转 106 段（冷缓存约 28 min）；
#   3. 幂等、只看产物：重复跑不报错。
# 「产物里没有 assets\characters」这一条**按变体判，不按产物形状判**（2026-11-25 修）：
# gif/gif-chat 打的是 assets\characters_gif，缺这一层是正常形态（打印 n/a 放行）；而
# webm/webm-chat 的 --add-data 就是整棵 assets\characters，缺树 = 一个内置角色都没有的包，
# 必须拒绝——否则这条分支正好把最坏的那种产物读成"这个变体本来就没有"（与 Linux/macOS
# 2026-11-24 修的 fail-open 是同一个洞，判定函数 variant_ships_character_tree）。
# 同理，树在但里面一个角色目录都没有也拒绝：闭包循环会一次都不跑，然后打印"已只带
# core 闭包"（Linux/macOS 的 character_count -eq 0 同一条口径）。
# 删完立刻对产物验 core 闭包五类（idle/move/turn/click/drag，共 11 段）：少一类，内置
# 角色就少一整类交互，而界面上没有任何报错（只会表现为"点了没反应/动作变少"），所以
# 这种缺陷必须在构建期中止，不许静默出包。要全量素材做本地实验就加 -KeepDevAssets
# （它连闭包验一起跳过，所以 CI 环境里带这个开关会在脚本开头就被拒绝，见上面那段的门禁）。
$coreActionCats = @('idle', 'move', 'turn', 'click', 'drag')
$devActionCats = @('events', 'random')
if (-not $KeepDevAssets) {
    Write-Host "[1.55/3] Trimming bundled character material to the core closure..." -ForegroundColor Cyan
    $charRoot = Join-Path $appDir '_internal\assets\characters'
    $trimmed = @()
    $trimmedFiles = 0
    if (Test-Path -LiteralPath $charRoot) {
        foreach ($character in @(Get-ChildItem -LiteralPath $charRoot -Directory)) {
            foreach ($kind in @('videos', 'frameseq')) {
                foreach ($cat in $devActionCats) {
                    $target = Join-Path (Join-Path $character.FullName $kind) $cat
                    if (Test-Path -LiteralPath $target) {
                        $trimmedFiles += @(Get-ChildItem -LiteralPath $target -Recurse -File).Count
                        Remove-Item -LiteralPath $target -Recurse -Force
                        $trimmed += $cat + '/' + $kind + '@' + $character.Name
                    }
                }
            }
        }
    }
    if ($trimmed.Count -gt 0) {
        Write-Host ("[assets] removed " + $trimmedFiles + " file(s) of developer-only material: " +
                    ($trimmed -join ', ')) -ForegroundColor DarkGray
    } else {
        Write-Host "[assets] no developer-only material in the bundle (nothing to trim)" -ForegroundColor DarkGray
    }
    if (-not (Test-Path -LiteralPath $charRoot)) {
        if (-not $isGif) {
            # 判据属于**变体**，不属于产物形状：webm/webm-chat 的 --add-data 就是整棵
            # assets\characters，产物里没有这棵树 = 一个内置角色都没有的包。旧代码只按
            # "产物里有没有这棵树"判，于是这半边也被读成"这个变体本来就没有"，打印 n/a
            # 放行（fail-open，2026-11-25 修；Linux/macOS 2026-11-24 已改成按变体判，
            # 见各自的 variant_ships_character_tree）。
            throw ("[assets] variant " + $Variant + " ships assets/characters but the bundle has no " +
                   $charRoot + " tree - refusing to package a bundle with no bundled character" +
                   " material (the core-closure check cannot run; only gif/gif-chat, which package" +
                   " assets/characters_gif, may report n/a)")
        }
        # GIF 变体打的是 assets\characters_gif（见上面的 $datas），没有这一层
        Write-Host ("[assets] variant " + $Variant +
                    " packages assets/characters_gif - core-closure check n/a") -ForegroundColor DarkGray
    } else {
        $characterDirs = @(Get-ChildItem -LiteralPath $charRoot -Directory)
        if ($characterDirs.Count -eq 0) {
            # 树在、里面一个角色目录都没有：下面的闭包循环一次都不跑，然后打印"已只带
            # core 闭包"——最典型的空转通过。与 Linux/macOS 的 character_count -eq 0
            # 同一条口径（那两端 2026-11-24 已改）。
            throw ("[assets] variant " + $Variant + ": " + $charRoot +
                   " holds no character directory - refusing to package a bundle with no" +
                   " bundled character material")
        }
        $coreMissing = @()
        foreach ($character in $characterDirs) {
            foreach ($kind in @('videos', 'frameseq')) {
                foreach ($cat in $coreActionCats) {
                    $dir = Join-Path (Join-Path $character.FullName $kind) $cat
                    $files = 0
                    if (Test-Path -LiteralPath $dir) {
                        $files = @(Get-ChildItem -LiteralPath $dir -Recurse -File).Count
                    }
                    if ($files -eq 0) {
                        $coreMissing += ($character.Name + '\' + $kind + '\' + $cat)
                    }
                }
            }
        }
        if ($coreMissing.Count -gt 0) {
            throw ("[assets] the bundle lost core-closure material: " + ($coreMissing -join ', ') +
                   " - refusing to package a character pack that lost a whole action class" +
                   " (idle/move/turn/click/drag must all ship; only events/random are pruned)")
        }
        Write-Host "[assets] bundle carries the core closure only (idle/move/turn/click/drag)" -ForegroundColor Green
    }
}

# 中文编码自检（issue #26）：字节码字面量/文本资源/中文文件名任一项被
# 编码污染即中止，绝不把乱码包发出去。
if (-not $SkipCheck) {
    Write-Host "[1.6/3] Chinese-encoding self-check on bundle..." -ForegroundColor Cyan
    python scripts\check_bundle_encoding.py --dir $appDir
    if ($LASTEXITCODE -ne 0) {
        throw "Bundle encoding check failed - refusing to package garbled output (issue #26)"
    }
}

# 窗口出现等待：轮询 + 宽预算，禁止「固定 sleep 后只判一次」。
# 依据（2026-09-23 v4.2.1 同版本重构建实踩）：Windows runner 冷启动 ~10 s 才出窗，
# 旧写法 sleep 10 s 后只判一次，上一次侥幸 10.05 s 过、这一次 >10 s 直接假红。
# 本机更极端：从未跑过的 bundle 首启主窗实测 44.4 s（杀毒软件首扫 330 MB 目录），
# 热盘时同一步只要 1.9 s。窗口出现是异步事件，只能轮询等；超时才判死。
# 预算 90 s = 已观测最坏值的 2 倍，且每次都打印实测耗时，便于日后判假红。
function Wait-SmokeWindow {
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Process,
        [Parameter(Mandatory = $true)][string]$Label,
        [string]$EarlyExitHint = 'runtime dependency broken',
        [string]$NoWindowHint = "startup failed (likely 'Failed to execute script')",
        [int]$TimeoutSec = 90
    )
    $t0 = Get-Date
    $deadline = $t0.AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 250
        if ($Process.HasExited) {
            throw "[smoke] $Label exited early (code $($Process.ExitCode)) - $EarlyExitHint"
        }
        $Process.Refresh()
        if ($Process.MainWindowHandle -ne 0) {
            $title = [string]$Process.MainWindowTitle
            # --windowed 产物在 import/启动失败时弹的是 PyInstaller 自己的错误对话框
            # （Unhandled exception in script / Failed to execute script，类名 #32770），
            # 它同样是"有 MainWindowHandle 的可见窗口"。旧写法只看句柄，于是崩溃的产物
            # 一路过门（2026-10-31 实踩：缺 pet.context_menus.modern 的包被判 OK，
            # 直到独立探针按标题才发现）。这里按标题否决。
            if ($title -match '(?i)unhandled exception|fatal error|failed to execute script|traceback') {
                throw "[smoke] $Label shows a startup error dialog, not the app window: $title"
            }
            $elapsed = ((Get-Date) - $t0).TotalSeconds
            Write-Host ("[smoke] $Label window appeared after {0:N1}s" -f $elapsed) -ForegroundColor DarkGray
            return
        }
    }
    throw "[smoke] $Label running but no window appeared within ${TimeoutSec}s - $NoWindowHint"
}

# ---------- 采集后端随包校验（游戏帧率，2026-10-11） ----------
# 上面那条门只证明**源目录**里的后端是校验过的那一个；`--add-data` 只保证"源目录
# 存在就拷"——源目录缺失时 PyInstaller 一个错都不报，产物里就没有这个后端，而产品
# 界面看不出来（那一段按 unsupported 不占位）。所以在产物里按**同一份**判据再验一次
# （文件名 / sha256 / x86-64），缺件、拷坏、被后续步骤删掉都在这里中止。
# 文件名从 pet\island\game_fps.py 读，不在本脚本里写第二份字面量（换版本只需改产品常量）。
$backendName = (& python -c "from pet.island import game_fps; print(game_fps.BACKEND_EXE_NAME)").Trim()
if (-not $backendName) { throw "[presentmon] cannot resolve BACKEND_EXE_NAME from pet/island/game_fps.py" }
$backendInBundle = Join-Path $appDir ("_internal\resources\presentmon\" + $backendName)
Write-Host "[presentmon] verifying bundled backend in the built app..." -ForegroundColor Cyan
python scripts\verify_presentmon.py --path $backendInBundle
if ($LASTEXITCODE -ne 0) { throw "[presentmon] bundled capture backend missing or corrupt" }
Write-Host "[presentmon] bundle carries the capture backend + its license" -ForegroundColor Green

# ---------- 本地 OCR 随包校验（快速识屏，2026-10-13） ----------
# 同 presentmon 的理由：上面那条门只证明**源目录**里的东西是校验过的那一份；
# 产物里缺件、拷坏、被瘦身误删都在这里兜住。判据来自 pet\screen_capture\ocr.py
# 的单一真相源（脚本自己读，本文件不抄第二份文件名/摘要）。
#
# 这里判三件，缺一「截图提取文字」都是不可用（--app-dir 一次判完，不再分两次调用）：
#   1. 引擎模块 `pet.screen_capture.ocr` 在不在产物的模块图里——它是动态 seam 的目标，
#      静态分析摸不到，**只有**上面那条 --hidden-import 能让它进包（2026-10-13 B1）；
#   2. 三个 ONNX 模型在不在、是不是校验过的那一份（文件名 + sha256）；
#   3. rapidocr 的两份配置数据（config.yaml / default_models.yaml）在不在——它们不是
#      "模型"，但缺了 OCR 一样全线不可用（引擎构造阶段就要读 config.yaml）。
Write-Host "[rapidocr] verifying the built app carries the engine module + models..." -ForegroundColor Cyan
python scripts\verify_rapidocr_models.py --app-dir $appDir
if ($LASTEXITCODE -ne 0) { throw "[rapidocr] bundle cannot run local OCR (module missing or models corrupt)" }
Write-Host "[rapidocr] bundle carries the engine module + models + rapidocr config" -ForegroundColor Green

# ---------- exe smoke test（启动成功才继续打包） ----------
python scripts\verify_bundle_tts.py --app-dir $appDir
if ($LASTEXITCODE -ne 0) { throw '[tts] bundled dependency version or modules are invalid' }
# 注意：PyInstaller --windowed 在 import 失败时会弹错误对话框且进程存活，
# 只看"进程 8 秒没退出"是假阳性。这里先做确定性加载链验证（从 bundle 布局
# 真实加载 Shiboken/QtCore/QtGui/QtWidgets），再启动 exe 检查主窗口出现。
$exePath = Join-Path $appDir "$name.exe"
if (-not (Test-Path $exePath)) { throw "Build exe missing: $exePath" }

$verifyScript = Join-Path $root 'scripts\verify_bundle_qt.py'
if (-not (Test-Path $verifyScript)) { throw "missing verify script: $verifyScript" }
Write-Host "[smoke] verifying bundle DLL chain (Shiboken/QtCore/QtGui/QtWidgets)..." -ForegroundColor Cyan
python $verifyScript --internal (Join-Path $appDir '_internal')
if ($LASTEXITCODE -ne 0) { throw "[smoke] bundle DLL chain verification failed" }
Write-Host "[smoke] bundle DLL chain OK" -ForegroundColor Green

Write-Host "[smoke] Launching $exePath ..." -ForegroundColor Cyan
$proc = Start-Process -FilePath $exePath -PassThru
try {
    Wait-SmokeWindow -Process $proc -Label 'exe'
} finally {
    if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
}
Write-Host "[smoke] exe started OK" -ForegroundColor Green

# ---------- --settings 分流冒烟（设置页进程隔离） ----------
# exe 必须能按参数分流到独立设置进程：起的是一个设置窗口（不是又一只桌宠），
# 并且持有 settings.lock。用隔离的 APPDATA，避免冒烟配置写进用户目录。
Write-Host "[smoke] Launching $exePath --settings ..." -ForegroundColor Cyan
$smokeBase = Join-Path $env:TEMP ("dsh-settings-smoke-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $smokeBase -Force | Out-Null
$oldAppData = $env:APPDATA
$env:APPDATA = $smokeBase
$settingsProc = $null
try {
    $settingsProc = Start-Process -FilePath $exePath -ArgumentList '--settings' -PassThru
    Wait-SmokeWindow -Process $settingsProc -Label '--settings' `
        -EarlyExitHint 'arg routing broken' `
        -NoWindowHint 'no settings window appeared'
    # 配置目录名随打包变体走（= $name，如 dsh-pet-standalone-webm-chat），
    # 写死基础名会让 webm-chat 等变体误报"没拿到锁"（实机踩过）
    $settingsLock = Join-Path (Join-Path $smokeBase $name) 'settings.lock'
    if (-not (Test-Path $settingsLock)) {
        throw "[smoke] --settings did not acquire settings.lock"
    }
} finally {
    if ($settingsProc -and -not $settingsProc.HasExited) {
        Stop-Process -Id $settingsProc.Id -Force -ErrorAction SilentlyContinue
    }
    $env:APPDATA = $oldAppData
    Remove-Item $smokeBase -Recurse -Force -ErrorAction SilentlyContinue
}
Write-Host "[smoke] --settings started OK" -ForegroundColor Green

# ---------- 发行包不得夹带开发机素材 ----------
# `<appDir>\characters\` 是**运行时写根**（4.5.0 起角色包默认装在程序目录旁边，
# 见 pet/pack_runtime.characters_root）。开发机只要启动过一次产物、在设置页下载
# 过素材包，这个目录里就会多出几个 GB 的注册表素材；它们不是内置素材（内置的在
# `_internal\assets\characters`，走 --add-data），zip 与安装包都会照单全收。
# 这里只拦"有内容"：上面那条 --settings 冒烟会让产品做一次可写探测，探测会建目录，
# 空目录是正常产物，不算夹带。
$userChars = Join-Path $appDir 'characters'
if (Test-Path $userChars) {
    $strayMaterial = @(Get-ChildItem $userChars -Force)
    if ($strayMaterial.Count -gt 0) {
        throw ("[bundle] $userChars carries " + $strayMaterial.Count +
               " entrie(s) of locally installed character material (" +
               (($strayMaterial | Select-Object -First 5 | ForEach-Object { $_.Name }) -join ', ') +
               "). It is downloaded material, not bundled material: delete the directory" +
               " (or install it again from the app) and rebuild.")
    }
}
Write-Host "[bundle] no locally installed character material inside the bundle" -ForegroundColor Green

if (-not $SkipZip) {
    Write-Host "[2/3] Packing portable zip..." -ForegroundColor Cyan
    $zip = Join-Path $root "dist-onedir\$name-portable.zip"
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
    Compress-Archive -Path "$appDir\*" -DestinationPath $zip -CompressionLevel Optimal
    Write-Host "      $zip ($([math]::Round((Get-Item $zip).Length/1MB,1)) MB)" -ForegroundColor Green
}

Write-Host "[3/3] Done. onedir dir: $appDir" -ForegroundColor Green

# ---------- 安装包（Inno Setup，身份与变体一一对应） ----------
# 只有一份 packaging\dsh-pet.iss；变体靠 /D 定义选，参数表由 Get-InstallerArgs
# 生成（与上面的 $variants 同一份身份）。ISCC 缺失不是构建失败：提示里给出可直接
# 粘贴的完整命令；-Installer 时才真的要求编译器存在。
$installerArgs = Get-InstallerArgs -Spec $variants[$Variant]
$setupExe = Join-Path $root "dist-onedir\$name-setup.exe"
$isccPath = Find-ISCC -Explicit $ISCC
if ($Installer) {
    if (-not $isccPath) {
        throw ("[installer] ISCC.exe not found (looked at -ISCC, `$env:INNO_ISCC, PATH," +
               " Program Files\Inno Setup 6|7). Install Inno Setup 6.3+ (the .iss uses" +
               " ArchitecturesAllowed=x64compatible, which needs 6.3; 7.x is fine) and" +
               " rerun, or drop -Installer and compile by hand:`n  ISCC " +
               ($installerArgs -join ' '))
    }
    # x64compatible 是 Inno Setup 6.3 才有的标识；更老的编译器会自己报 unknown
    # architecture，这里把版本记进日志并在失败时给出人话提示。
    $isccVersion = ''
    try { $isccVersion = (Get-Item $isccPath).VersionInfo.ProductVersion } catch { }
    Write-Host "[installer] compiling $setupExe with $isccPath ($isccVersion)" -ForegroundColor Cyan
    Remove-Item $setupExe -Force -ErrorAction SilentlyContinue
    & $isccPath @installerArgs
    if ($LASTEXITCODE -ne 0) {
        throw ("[installer] ISCC failed (exit $LASTEXITCODE). If it complained about" +
               " 'x64compatible', the compiler is older than Inno Setup 6.3.")
    }
    if (-not (Test-Path $setupExe)) {
        throw "[installer] ISCC reported success but $setupExe is missing"
    }
    Write-Host "      $setupExe ($([math]::Round((Get-Item $setupExe).Length/1MB,1)) MB)" -ForegroundColor Green
    Write-Host "      Verify it with: powershell -ExecutionPolicy Bypass -File scripts\verify_installer.ps1 -SetupExe `"$setupExe`" -Variant $Variant" -ForegroundColor DarkGray
} else {
    $isccLabel = if ($isccPath) { $isccPath } else { 'ISCC.exe' }
    Write-Host "      Installer (-Installer to build it): $isccLabel $($installerArgs -join ' ')"
}
