# -*- coding: utf-8 -*-
<#
.SYNOPSIS
    Inno Setup 安装包验收：隔离环境里的全新安装 -> 覆盖升级 -> 卸载，逐文件核对。

.DESCRIPTION
    为什么要有这个脚本：packaging\dsh-pet.iss 的 [Files] 是"整个 onedir 递归拷贝"
    加 ignoreversion，安装/升级/卸载三个动作里最容易悄悄弄坏的是**用户数据**——
    配置目录、装在 <安装目录>\characters\ 里的角色包（4.5.0 起素材写根就在程序旁边，
    见 pet/pack_runtime.characters_root），以及用户在设置页下载过的分件。升级把它们
    清掉、卸载把它们带走，用户看到的就是"更新完素材没了"。肉眼看一遍不算验证，
    所以每一步都留文件清单 + sha256，最后逐条对照成一张表。

    程序文件的判据是**内容等价**：装完的程序目录必须与 payload 树（默认
    dist-onedir\<变体短名>，也就是刚被打包进 setup.exe 的那棵树）逐文件 sha256 一致，
    且不许有 payload 之外的残留（允许项只有两类：用户数据与卸载器）。**不数安装器日志**
    里 `Successfully installed the file` 的行数：那行只数"安装器决定写"的文件，磁盘上
    多出来的旧版文件它一个都看不见（4.4.0 -> 4.5.0 实测：日志 26775 行正好等于 4.5.0
    payload 文件数，安装目录却多出 156 个 4.4.0 残留），而"逐个重写"本身也不是 payload
    的保证。这两栏留在 report 里只作信息。

    隔离纪律：
    - 工作目录固定在 <repo>\.scratch\45-release\installer-accept\<stamp>\，安装目录
      必须落在它下面；脚本显式拒绝 D:\dsh-pet 与任何工作目录之外的 /DIR。
    - 子进程环境里 APPDATA / LOCALAPPDATA / TEMP / TMP / USERPROFILE / HOME 全指到
      工作目录：产品自己的配置目录（%APPDATA%\<变体短名>）落在沙箱里，产品
      `--uninstall-cleanup` 用 Path.home() 找的 ~/.claude 与 ~/.dsh 也落在沙箱里。
    - Inno 的 {autoprograms}/{autodesktop} 不由环境变量决定，所以一律带 /NOICONS：
      不往真实开始菜单/桌面写快捷方式。
    - 环境变量隔离不了的三件事，脚本自己兜：
        1. HKCU 的卸载登记（per-user 安装会写，卸载步骤会删）——**预检里发现任何
           一条就拒绝运行**（Assert-NoRealInstallation）：沙箱安装会把它覆盖成指向
           沙箱的 unins000.exe，沙箱卸载再把它整个删掉，用户机器上真装过同一个
           AppId 时这两步都无法撤销；
        2. HKCU Run 自启项（值名 = 变体短名）：本产品的四个值在**任何安装动作之前**
           先快照到工作目录里的 hkcu-run-before.json（值名 + 数据 + 类型），验收结束
           时在 finally 里逐项还原成快照里的样子（含异常/中途失败），报告里给出还原
           前后的对照；还原不回去就 fail-loud（非零退出 + 明确文案 + 快照文件路径），
           绝不静默留在改动过的状态上。安装器自己新写的那条同样被这份快照覆盖。
        3. 沙箱 home 里若真出现装着本产品桥接插件（dsh-pet-bridge）的 dsh profile，
           默认**拒绝执行**（要改它必须显式 -AllowAgentStateMutation）。

    不能替代的：安装向导的真人观感（语言、按钮、目录选择页）只能人眼看。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm -Installer
    powershell -ExecutionPolicy Bypass -File scripts\verify_installer.ps1 `
        -SetupExe dist-onedir\dsh-pet-standalone-webm-setup.exe -Variant webm
#>
param(
    [Parameter(Mandatory = $true)][string]$SetupExe,
    # 变体决定期望的 exe 名与产品配置目录名（= 变体短名，见 pet/config.py 的 APP_DIR_NAME）
    [string]$Variant = 'webm-chat',
    # 可选的"新版本"安装包：给了就做真正的旧 -> 新升级，不给就做同版本覆盖安装
    [string]$UpgradeSetupExe = '',
    [string]$WorkRoot = '',
    # payload 树（"应该装成什么样"的基准）：默认 = 本仓 dist-onedir\<变体短名>，也就是
    # scripts\build_onedir.ps1 刚打包进 setup.exe 的那棵树。逐文件 sha256 判据只在能证明
    # "手上的 setup.exe 就是这个树打出来的那个包"（或显式给了这个参数）时才用它比。
    [string]$PayloadTree = '',
    # 允许改真实 dsh profile（默认拒绝：那是用户环境，不是验收沙箱）
    [switch]$AllowAgentStateMutation,
    # 开发机素材（videos\events|random、frameseq\events|random）只告警不判红
    [switch]$AllowDevAssets
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
# 变体表：短名 + AppId。AppId 的**单一来源**是 scripts\build_onedir.ps1 的 $variants；
# 这里那份副本只为预检能独立跑（预检必须在任何安装/删除动作之前、且自己不许落任何
# 文件或起任何进程），由 tests\test_installer_variants.py 逐条比对算出来的值，改错了
# 那边会红。
$variants = @{
    'webm-chat' = @{ Name = 'dsh-pet-standalone-webm-chat'; AppId = '3424d6cc-af3c-4383-8797-ab520b923aa6' }
    'webm'      = @{ Name = 'dsh-pet-standalone-webm';      AppId = 'ED2590E4-A968-4E8D-B7C4-75DFE012D0E9' }
    'gif-chat'  = @{ Name = 'dsh-pet-standalone-gif-chat';  AppId = '7FE1EEDD-91DB-4F4B-834D-894DFE782256' }
    'gif'       = @{ Name = 'dsh-pet-standalone-gif';       AppId = '308454BF-3FD5-4A30-B0FF-1D23BF31DCF1' }
}
if (-not $variants.ContainsKey($Variant)) {
    throw "Unknown variant: $Variant (available: $($variants.Keys -join ', '))"
}
$appName = $variants[$Variant].Name
$exeName = "$appName.exe"
# 本地构建产物的两个落点（scripts\build_onedir.ps1 里的 `$appDir` 与 `$setupExe`）：验收要拿
# payload 树当"应该装成什么样"的基准，而"手上这个包就是这个树打出来的"必须先能证明，所以
# 两个路径都得记着（判据见 Test-SameFileBytes / Compare-TreeToPayload）。用字符串拼而不是
# Join-Path：预检之前的顶层语句只许是纯计算（tests\test_installer_variants.py 用 PowerShell
# 自己的 parser 判这件事，任何 cmdlet 都会现形），这两行是纯赋值。
$localPayloadTree = "$root\dist-onedir\$appName"
$localSetupExe = "$root\dist-onedir\$appName-setup.exe"

# ---------------------------------------------------------------- 预检：真实安装（fail-closed）
# 2026-10-31 复审 P2-11：per-user 安装会在 HKCU 写一份卸载登记
# HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{AppId}_is1（里面有
# UninstallString / DisplayName / InstallLocation）。沙箱安装会把它**覆盖**成指向
# 沙箱 unins000.exe 的版本，随后卸载步骤再把这条登记**删掉** —— 用户机器上真装过
# 同一个 AppId 时，这一轮验收等于"顺手把控制面板里的卸载入口换成假货，再删干净"。
# 这一步撤不回"未知的原值"，所以判据是**发现就拒绝运行**。
#
# HKCU Run 的自启值走另一条路（2026-10-31 主线裁决）：安装器会把它改写成指向沙箱，
# 产品 --uninstall-cleanup 再按值名清掉，但这两步的"原值"是**读得出来**的，所以不必
# 拒绝——安装前把四个值（值名 + 数据 + 类型）快照进工作目录，finally 里逐项还原，
# 还原不回去就 fail-loud（见 Save-RunSnapshot / Restore-ProductRunValues）。按字面拒绝
# 的话，真在用的机器（本机就有一条指向 D:\dsh-pet 的 webm-chat）永远跑不了验收，而
# 这一步是构建阶段必须跑的。
#
# 位置是契约的一部分：这段必须是脚本里第一个动起来的动作（`New-Item` 建工作目录就
# 已经在动文件了），语句顺序由 tests\test_installer_variants.py 用 PowerShell 自己
# 的 parser 判，不靠字符串位置猜。
$REAL_DEPLOYMENT = 'D:\dsh-pet'
$RUN_KEY_PATH = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'

function Assert-NoRealInstallation {
    $uninstallRoot = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall'
    $found = @()
    # ① 四个变体各自的卸载登记（per-user 安装的键名 = {AppId}_is1）
    foreach ($variantName in ($variants.Keys | Sort-Object)) {
        $keyPath = $uninstallRoot + '\{' + $variants[$variantName].AppId + '}_is1'
        if (Test-Path -LiteralPath $keyPath) {
            $found += "uninstall registration: $keyPath ($variantName)"
        }
    }
    # ①b 兜底：改过 AppId 的旧包也落在 *_is1 上，按显示名再扫一遍（宁滥勿漏）
    try {
        $uninstallKeys = @(Get-ChildItem -LiteralPath $uninstallRoot -ErrorAction Stop)
    } catch {
        throw ("cannot enumerate $uninstallRoot, so the absence of an existing installation" +
               " cannot be proven: $($_.Exception.Message)")
    }
    foreach ($subKey in $uninstallKeys) {
        if ($subKey.PSChildName -notmatch '^\{[0-9A-Fa-f-]{36}\}[-A-Za-z0-9]*_is1$') { continue }
        $display = ''
        try {
            $display = [string](Get-ItemProperty -Path $subKey.PSPath -Name 'DisplayName' -ErrorAction Stop).DisplayName
        } catch { continue }
        if ($display -like 'dsh-pet*') {
            $found += "uninstall registration: $($subKey.PSPath) (DisplayName=$display)"
        }
    }
    if ($found.Count -gt 0) {
        $lines = ($found | ForEach-Object { "  - $_" }) -join "`n"
        throw ("refusing to run: the sandbox install would overwrite the HKCU uninstall" +
               " registration and the uninstall step would delete it, so an acceptance run on" +
               " this machine would break the real installation it found. Handle it by hand" +
               " first (uninstall or back that entry up yourself) — this script never edits" +
               " your registry on your behalf.`n" + $lines +
               "`n你的机器上真的装过这个包，验收会破坏它，请先人工处理。")
    }
    # ③ 用户真实部署目录：只提示，永不触碰（Assert-InsideWork 对任何指向它的路径硬拒）
    if (Test-Path -LiteralPath $REAL_DEPLOYMENT) {
        Write-Host ("[warn] $REAL_DEPLOYMENT exists (real deployment): this run never touches it," +
                    " and any install target outside the sandbox is refused") -ForegroundColor Yellow
    } else {
        Write-Host ("[precheck] no uninstall registration for the four AppIds, no $REAL_DEPLOYMENT") -ForegroundColor DarkGray
    }
}

Assert-NoRealInstallation

# ---------------------------------------------------------------- Run 值：快照与还原
# 预检之后、任何安装动作之前的只读取数。本产品的四个自启值（值名 = 变体短名）在这一轮
# 里会被安装器改写成指向沙箱、再被 --uninstall-cleanup 按值名清掉，而它们的原值是读得
# 出来的，所以策略是"快照 + 还原"而不是拒绝运行：拒绝会让真在用的机器永远跑不了验收。
# 快照文件是还原的唯一输入（也是崩在中途时人工复原的唯一依据），所以要落盘、要复核。
$productRunNames = @($variants.Keys | Sort-Object | ForEach-Object { $variants[$_].Name })

function Get-ProductRunSnapshot {
    # 四个值名逐个取 存在性 / 数据 / 类型（REG_SZ 与 REG_EXPAND_SZ 在还原时不是一回事）。
    # **读不到不等于没有**：键在却读不出来时抛错，不把"看不见"当成"不存在"。
    param([string[]]$Names, [string]$KeyPath = $RUN_KEY_PATH)
    $entries = @()
    $item = $null
    if (Test-Path -LiteralPath $KeyPath) {
        try {
            $item = Get-Item -LiteralPath $KeyPath -ErrorAction Stop
        } catch {
            throw ("cannot read the HKCU Run key, and an unreadable autostart list is not an" +
                   " empty one: $($_.Exception.Message)")
        }
    }
    foreach ($name in $Names) {
        if ($null -ne $item -and $item.GetValueNames() -contains $name) {
            $entries += [pscustomobject]@{
                Name = $name
                Exists = $true
                # DoNotExpandEnvironmentNames 是必须的：REG_EXPAND_SZ 里存的是
                # `%TEMP%\x.exe` 这种**未展开**字面量，默认的 GetValue 会先把环境变量
                # 展开成绝对路径，按那份数据还原等于悄悄改掉用户的自启命令（实踩）。
                Data = [string]$item.GetValue(
                    $name, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
                Kind = $item.GetValueKind($name).ToString()
            }
        } else {
            $entries += [pscustomobject]@{ Name = $name; Exists = $false; Data = ''; Kind = '' }
        }
    }
    return $entries
}

function Save-RunSnapshot {
    # 快照落盘（值名 + 数据 + 类型）。写不进去就没有还原依据，所以这里 fail-loud。
    param($Entries, [string]$Path)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    try {
        [System.IO.File]::WriteAllText($Path, (ConvertTo-Json -InputObject @($Entries) -Depth 4), $utf8NoBom)
    } catch {
        throw ("cannot write the HKCU Run snapshot to $Path, and running on without it means the" +
               " four autostart values could not be restored: $($_.Exception.Message)")
    }
}

function Read-RunSnapshot {
    # 还原的唯一输入：工作目录里那份快照文件（缺了 = 无法证明还原过 = 不许继续）。
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "the HKCU Run snapshot is missing ($Path): a restore cannot be proven without it"
    }
    try {
        $parsed = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        throw "cannot read the HKCU Run snapshot at ${Path}: $($_.Exception.Message)"
    }
    # ConvertFrom-Json 在 5.1 上把 JSON 数组吐成**一个**对象：这里逐项输出，否则调用方
    # 再套一层 @() 就变成"数组的数组"，foreach 会一次拿到全部四个条目（实踩：还原时把
    # 四个值名当成一个）。
    foreach ($entry in @($parsed)) { $entry }
}

function Restore-ProductRunValues {
    # 逐项还原到快照时的样子（存在性 + 数据 + 类型），返回"还原前后"的对照行。
    # 写完必须复核：注册表写入"报成功但值没回去"比报错更危险。还原不回去就抛，
    # 由调用方写进报告后 fail-loud。
    param($Snapshot, [string]$KeyPath = $RUN_KEY_PATH)
    $rows = @()
    $failures = @()
    foreach ($entry in @($Snapshot)) {
        $before = if ($entry.Exists) { "$($entry.Kind):$($entry.Data)" } else { '(absent)' }
        $current = @(Get-ProductRunSnapshot -Names @($entry.Name) -KeyPath $KeyPath)[0]
        $verdict = 'unchanged'
        try {
            if ($entry.Exists) {
                if (-not ($current.Exists -and $current.Data -eq $entry.Data -and $current.Kind -eq $entry.Kind)) {
                    $verdict = 'restored'
                    $kind = [Microsoft.Win32.RegistryValueKind]$entry.Kind
                    if (-not (Test-Path -LiteralPath $KeyPath)) { New-Item -Path $KeyPath -Force | Out-Null }
                    # 数据先就地写回（这一步是原子的）；类型不对才删了重建 ——
                    # Set-ItemProperty 只改数据不改类型（REG_SZ <-> REG_EXPAND_SZ 换不过来）
                    Set-ItemProperty -LiteralPath $KeyPath -Name $entry.Name -Value $entry.Data -ErrorAction Stop
                    $probe = Get-Item -LiteralPath $KeyPath -ErrorAction Stop
                    if ($probe.GetValueKind($entry.Name) -ne $kind) {
                        Remove-ItemProperty -LiteralPath $KeyPath -Name $entry.Name -ErrorAction Stop
                        New-ItemProperty -LiteralPath $KeyPath -Name $entry.Name -Value $entry.Data `
                            -PropertyType $kind -Force -ErrorAction Stop | Out-Null
                    }
                }
            } elseif ($current.Exists) {
                # 运行前没有这条值：安装器/清理步骤新写的那条要删掉
                $verdict = 'restored'
                Remove-ItemProperty -LiteralPath $KeyPath -Name $entry.Name -ErrorAction Stop
            }
        } catch {
            $failures += "$($entry.Name): $($_.Exception.Message)"
        }
        $check = @(Get-ProductRunSnapshot -Names @($entry.Name) -KeyPath $KeyPath)[0]
        $after = if ($check.Exists) { "$($check.Kind):$($check.Data)" } else { '(absent)' }
        $same = if ($entry.Exists) {
            $check.Exists -and $check.Data -eq $entry.Data -and $check.Kind -eq $entry.Kind
        } else {
            -not $check.Exists
        }
        if (-not $same) { $failures += "$($entry.Name): still $after after restore (wanted $before)" }
        $rows += [pscustomobject]@{ Path = $entry.Name; State = $verdict; Detail = "before=$before after=$after" }
    }
    if ($failures.Count -gt 0) {
        throw ("cannot restore the HKCU Run values this run snapshotted, and leaving them changed" +
               " would quietly break the real installation:`n  " + ($failures -join "`n  "))
    }
    return $rows
}

$runSnapshotBefore = @(Get-ProductRunSnapshot -Names $productRunNames)

# ---------------------------------------------------------------- 工作区与断言
# setup.exe 的存在性检查**在 try 里**（见下）：它在 finally 之前就抛会让"沙箱建好、
# 但没跑起来"这一条路径跳过还原。预检与快照已经做完，那条路径必须同样还原 Run 值。

if (-not $WorkRoot) {
    $WorkRoot = Join-Path $root '.scratch\45-release\installer-accept'
}
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
$work = Join-Path $WorkRoot $stamp
$appdataDir = Join-Path $work 'appdata'
$localappdataDir = Join-Path $work 'localappdata'
$tempDir = Join-Path $work 'temp'
$profileDir = Join-Path $work 'userprofile'
$installDir = Join-Path $work $appName
$reportPath = Join-Path $work 'report.md'

foreach ($dir in @($work, $appdataDir, $localappdataDir, $tempDir, $profileDir)) {
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
}

function Assert-InsideWork {
    param([string]$Path, [string]$What)
    $full = [System.IO.Path]::GetFullPath($Path)
    $workFull = [System.IO.Path]::GetFullPath($work)
    if (-not $full.StartsWith($workFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$What is outside the sandbox ($workFull): $full"
    }
    # 用户真实部署目录：任何情况下都不许碰。按**路径组件**判，不用 `-like 'D:\dsh-pet*'`
    # ——那样会连仓库自己的 D:\dsh-pet-wt-main 一起拒掉（实踩）。目录本身也是预检里
    # $REAL_DEPLOYMENT 那一条，两处共用一份常量。
    if ($full.TrimEnd('\') -ieq $REAL_DEPLOYMENT -or
        $full.StartsWith($REAL_DEPLOYMENT + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$What points at the real deployment: $full"
    }
}
Assert-InsideWork -Path $installDir -What 'install dir'
Assert-InsideWork -Path $reportPath -What 'report path'

# 预检读到的四个自启值立刻落盘（沙箱围栏已确认过 $work 的归属）：从这一刻起"运行前的
# Run 值"有文件依据 —— 它既是 finally 里还原的唯一输入，也是崩在中途时人工复原的凭据。
$runSnapshotPath = Join-Path $work 'hkcu-run-before.json'
Save-RunSnapshot -Entries $runSnapshotBefore -Path $runSnapshotPath

# ---------------------------------------------------------------- 文件清单工具
# 清单 = 相对路径 + 字节数 + 指纹。用户数据（配置/角色包）要**算 sha256**：同名同
# 大小不同内容只比大小等于没比。程序目录（2 万个文件、几 GB）只记大小 + 修改时间，
# 因为那里要判的是"这次安装有没有重新写过文件"，逐字节摘要只是把验收拖慢十几分钟。
# 摘要用 .NET 的 SHA256 直接读流：Get-FileHash 每个文件的 cmdlet 开销在 2 万文件上
# 会变成十几分钟的纯开销（本机实测）。
function Get-FileSha256 {
    param([string]$Path)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            return [System.BitConverter]::ToString($sha.ComputeHash($stream)) -replace '-', ''
        } finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}

function Get-TreeManifest {
    param([string]$Tree, [switch]$Hash)
    $items = @()
    if (-not (Test-Path $Tree)) { return $items }
    $baseFull = [System.IO.Path]::GetFullPath($Tree)
    foreach ($file in Get-ChildItem $Tree -Recurse -File -Force) {
        $full = $file.FullName
        $rel = $full.Substring($baseFull.Length).TrimStart('\')
        $stamp = if ($Hash) {
            Get-FileSha256 -Path $full
        } else {
            "$($file.Length):$($file.LastWriteTimeUtc.ToString('o'))"
        }
        $items += [pscustomobject]@{ Rel = $rel; Bytes = $file.Length; Stamp = $stamp; Hashed = [bool]$Hash }
    }
    return $items
}

function Compare-Manifest {
    param($Before, $After)
    $beforeMap = @{}
    foreach ($item in $Before) { $beforeMap[$item.Rel] = $item }
    $afterMap = @{}
    foreach ($item in $After) { $afterMap[$item.Rel] = $item }
    $rows = @()
    foreach ($rel in ($beforeMap.Keys | Sort-Object)) {
        if (-not $afterMap.ContainsKey($rel)) {
            $rows += [pscustomobject]@{ Path = $rel; State = 'MISSING'; Detail = 'gone' }
        } elseif ($afterMap[$rel].Stamp -ne $beforeMap[$rel].Stamp) {
            $rows += [pscustomobject]@{ Path = $rel; State = 'CHANGED'; Detail = 'content differs' }
        } else {
            $rows += [pscustomobject]@{ Path = $rel; State = 'kept'; Detail = 'identical' }
        }
    }
    foreach ($rel in ($afterMap.Keys | Sort-Object)) {
        if (-not $beforeMap.ContainsKey($rel)) {
            $rows += [pscustomobject]@{ Path = $rel; State = 'NEW'; Detail = 'did not exist before' }
        }
    }
    return $rows
}

# ---------------------------------------------------------------- payload 一致性判据
# 2026-10-31 实测（真实旧版升级验收在这一条上被过严断言拦下）：旧判据是"安装器日志里
# `Successfully installed the file` 的行数 == payload 文件数"，它两个方向都证明不了
# "磁盘上装出来的就是这一包"：
#   ① 行数只数安装器**决定写**的文件。磁盘上多出来的旧版文件它一个都看不见 —— 4.4.0 ->
#      4.5.0 这一轮实测日志 26775 行**正好等于** 4.5.0 payload 文件数，安装目录却比 payload
#      多出 156 个文件（cp311 扩展、python311.dll、numpy-2.4.6.dist-info 等 4.4.0 残留），
#      旧判据把它们当成"payload 的一部分"算进期望值，于是报了一条与事实不符的错；
#   ② 反过来，"安装器逐个重写了每个文件"本来就不是 payload 的保证：跳过策略/标志一变，
#      行数可以合法地小于 payload 文件数，那时旧判据就会假红。
# 唯一站得住的判据是**内容**：
#   前向：payload 的每个文件都在安装目录存在、字节数与 sha256 一致；
#   反向：安装目录里的每个文件都必须在 payload 里，或属于两类允许项——用户数据
#         （<安装目录>\characters\ 下的角色包）与卸载器自身（安装根目录的 unins*）。
# 允许项是**枚举**出来的白名单，不是"排除已知噪声"：凡没被枚举到的多出来文件都是残留，
# 一律判红（旧版留下的 DLL 会被新进程当成候选依赖加载，不是"只是占点空间"）。
$payloadDir = ''             # 由 try 里按 -PayloadTree / 本地构建产物解析
$script:payloadManifest = $null
$script:payloadSeconds = 0

function Get-PayloadManifest {
    # payload 树清单（相对路径 + 字节数 + sha256），只算一次：1-fresh 与 2-upgrade 比的是同一
    # 份"应该装成什么样"。摘要走 .NET 流式读（Get-FileHash 的 cmdlet 开销在 2 万文件上是本机
    # 实测的十几分钟），耗时记进报告（payload-hash-seconds）。
    if ($null -eq $script:payloadManifest) {
        $started = Get-Date
        $script:payloadManifest = @(Get-TreeManifest -Tree $payloadDir -Hash)
        $script:payloadSeconds = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
    }
    return $script:payloadManifest
}

function Test-SameFileBytes {
    # "手上这个 setup.exe 就是这个 payload 树打出来的那个包吗"：先比**路径**（本机默认用法就是
    # 直接把 dist-onedir 里那个包传进来，同一路径即同一个文件），再比 sha256（拷到别处、改了名
    # 也认得出来）。任一侧不存在 = 无法证明 = 不成立：宁可降级成"没比"，不许假绿。
    param([string]$Left, [string]$Right)
    if (-not $Left -or -not $Right) { return $false }
    if (-not (Test-Path -LiteralPath $Left) -or -not (Test-Path -LiteralPath $Right)) { return $false }
    if ([System.IO.Path]::GetFullPath($Left) -ieq [System.IO.Path]::GetFullPath($Right)) { return $true }
    return (Get-FileSha256 -Path $Left) -eq (Get-FileSha256 -Path $Right)
}

function Compare-TreeToPayload {
    # 见本节抬头。字节数不同的文件不必读内容就能判"不同"，只有字节数相同的才真去算摘要
    # （2 万个文件里绝大多数相同，这一条少读一半字节）。
    param([string]$Target, $Payload)
    $payloadMap = @{}
    foreach ($item in $Payload) { $payloadMap[$item.Rel] = $item }
    $targetMap = @{}
    if (Test-Path -LiteralPath $Target) {
        $targetFull = [System.IO.Path]::GetFullPath($Target)
        foreach ($file in Get-ChildItem -LiteralPath $Target -Recurse -File -Force) {
            $targetMap[$file.FullName.Substring($targetFull.Length).TrimStart('\')] = $file
        }
    }
    $missing = @()
    $mismatched = @()
    $examined = 0
    foreach ($rel in @($payloadMap.Keys | Sort-Object)) {
        $expected = $payloadMap[$rel]
        if (-not $targetMap.ContainsKey($rel)) {
            $missing += $rel
            continue
        }
        $actual = $targetMap[$rel]
        $examined++
        if ($actual.Length -ne $expected.Bytes) {
            $mismatched += "$rel (size $($actual.Length) != payload $($expected.Bytes))"
            continue
        }
        if ((Get-FileSha256 -Path $actual.FullName) -ne $expected.Stamp) {
            $mismatched += "$rel (content differs from the payload)"
        }
    }
    $extra = @()
    foreach ($rel in @($targetMap.Keys | Sort-Object)) {
        if ($payloadMap.ContainsKey($rel)) { continue }
        if ($rel -like 'characters\*') { continue }                    # 用户装的角色包
        if ($rel -notlike '*\*' -and $rel -like 'unins*') { continue } # 卸载器自身
        $extra += $rel
    }
    return [pscustomobject]@{
        PayloadCount = $payloadMap.Count
        Examined = $examined
        Missing = $missing
        Mismatched = $mismatched
        Extra = $extra
    }
}

function Format-PayloadVerdict {
    # report 里那一行：payload 有多少文件、比了多少、缺多少、内容不同多少、多出来多少。
    param($Comparison)
    return ("payload=$($Comparison.PayloadCount) payload-checked=$($Comparison.Examined)" +
            " payload-missing=$($Comparison.Missing.Count)" +
            " payload-mismatched=$($Comparison.Mismatched.Count)" +
            " payload-leftover=$($Comparison.Extra.Count)" +
            " payload-hash-seconds=$($script:payloadSeconds)")
}

function Assert-PayloadMatches {
    # 有差异就抛：明细进 report 表（每类前 20 条 + 总数），抛出正文只贴前 20 条。
    param($Comparison, [string]$What, [string]$TableName)
    $defects = @()
    $rows = @()
    foreach ($entry in @(
            @{ State = 'MISSING (in payload, absent on disk)'; Items = $Comparison.Missing },
            @{ State = 'CHANGED (content differs)'; Items = $Comparison.Mismatched },
            @{ State = 'LEFTOVER (not in payload)'; Items = $Comparison.Extra })) {
        $items = @($entry.Items)
        foreach ($item in @($items | Select-Object -First 20)) {
            $rows += [pscustomobject]@{ Path = $item; State = $entry.State; Detail = '' }
        }
        if ($items.Count -gt 20) {
            $rows += [pscustomobject]@{
                Path = "(+$($items.Count - 20) more of this class)"
                State = $entry.State
                Detail = "total=$($items.Count)" }
        }
        if ($items.Count -gt 0) {
            $defects += ("{0}: {1}" -f $entry.State, (($items | Select-Object -First 20) -join ', '))
        }
    }
    if ($rows.Count -gt 0) { $tables[$TableName] = $rows }
    if ($defects.Count -eq 0) { return }
    throw ("$What does not match the payload tree ${payloadDir}: $($Comparison.Missing.Count)" +
           " missing, $($Comparison.Mismatched.Count) with different content, $($Comparison.Extra.Count)" +
           " leftover file(s) that are in neither the payload nor the allowed user-data /" +
           " uninstaller set; the full list is in the report table `"$TableName`"`n  " +
           ($defects -join "`n  "))
}

function Assert-AllKept {
    # 判据是"原有文件一个都不许丢、不许被改"；**新增文件**分两种处理：
    # 产品自己的运行时会在用户数据目录里放锁/日志（`uninstall-cleanup.log` 是
    # .iss 卸载清理的留痕，写锁是 Config 的正常产物），这些是行为而不是损坏，
    # 所以 -AllowNew 时只把它们列进报告，不判红。
    param($Rows, [string]$What, [switch]$AllowNew)
    $fatal = @($Rows | Where-Object { $_.State -eq 'MISSING' -or $_.State -eq 'CHANGED' })
    if ($fatal.Count -gt 0) {
        throw ("$What was not preserved: " +
               (($fatal | ForEach-Object { "$($_.Path) [$($_.State)]" }) -join ', '))
    }
    if (-not $AllowNew) {
        $added = @($Rows | Where-Object { $_.State -eq 'NEW' })
        if ($added.Count -gt 0) {
            throw ("$What gained unexpected entries: " +
                   (($added | ForEach-Object { $_.Path }) -join ', '))
        }
    }
}

# ---------------------------------------------------------------- 真实用户态快照
# 产品 `--uninstall-cleanup` 的三个动作里，只有 Claude hooks 在这里还要自己快照：
# 自启项已由上面的四个值快照统一管（值名/数据/类型，见 Restore-ProductRunValues），
# dsh profiles 是用户的插件工程、改它无法"撤销"，所以默认直接拒绝。
$userState = @{
    ClaudeSettingsPath = ''
    ClaudeSettingsBytes = $null
}

function Save-UserState {
    $claude = Join-Path $env:USERPROFILE '.claude\settings.json'
    if (Test-Path $claude) {
        $userState.ClaudeSettingsPath = $claude
        $userState.ClaudeSettingsBytes = [System.IO.File]::ReadAllBytes($claude)
        Copy-Item $claude (Join-Path $work 'claude-settings.json.bak') -Force
    }
}

function Restore-UserState {
    # 卸载步骤会改 Claude hooks；用户机器上真实的 settings.json 必须原样放回去。
    # （HKCU Run 不在这里：它由 Restore-ProductRunValues 按快照逐项还原。）
    if ($userState.ClaudeSettingsPath) {
        $bytes = [System.IO.File]::ReadAllBytes($userState.ClaudeSettingsPath)
        if ([System.Convert]::ToBase64String($bytes) -ne [System.Convert]::ToBase64String($userState.ClaudeSettingsBytes)) {
            [System.IO.File]::WriteAllBytes($userState.ClaudeSettingsPath, $userState.ClaudeSettingsBytes)
            Write-Host "[restore] $($userState.ClaudeSettingsPath) restored from the pre-run snapshot" -ForegroundColor Yellow
        }
    }
}

function Assert-DshProfilesUntouched {
    # 产品的 --uninstall-cleanup 会去动 dsh profiles 里的桥接插件（那是用户的真实
    # 插件工程）。子进程的 ~ 被重定向到沙箱（USERPROFILE / HOME 见下面的环境隔离），
    # 所以正常情况这里看到的是空目录；一旦有人把沙箱改坏、或产品改成从注册表等全局
    # 位置找 profiles，这道闸就会炸，而不是悄悄改用户的 dsh 工程。
    $dshRoot = Join-Path $profileDir '.dsh'
    if (-not (Test-Path $dshRoot)) { return }
    $hits = @()
    foreach ($pkg in Get-ChildItem $dshRoot -Recurse -Filter 'package.json' -File -ErrorAction SilentlyContinue) {
        $text = [System.IO.File]::ReadAllText($pkg.FullName, [System.Text.Encoding]::UTF8)
        if ($text -match 'dsh-pet-bridge') { $hits += $pkg.FullName }
    }
    if ($hits.Count -eq 0) { return }
    $list = ($hits -join "`n  ")
    if ($AllowAgentStateMutation) {
        Write-Host "[warn] uninstall cleanup will edit dsh profiles:" -ForegroundColor Yellow
        Write-Host "  $list" -ForegroundColor Yellow
        return
    }
    throw ("refusing to run: the uninstall step would edit dsh profiles that carry the" +
           " dsh-pet bridge plugin. Point USERPROFILE at a throwaway home, or pass" +
           " -AllowAgentStateMutation if you accept that:`n  " + $list)
}

# ---------------------------------------------------------------- 步骤执行
# 为什么不用 Start-Process -Wait：`.iss` 的 [Run] 条目带 postinstall，而 Inno 在静默
# 安装时**忽略** postinstall 语义（条目照跑）——安装器会真的把桌宠启动起来；5.1 的
# -Wait 会一直挂着那个子进程（本机实测：安装 4 分钟结束，脚本却静止了 20 分钟）。
# 所以这里自己轮询退出码，并且每次安装完都收掉安装目录里被拉起来的进程。
function Wait-ProcessExit {
    param([System.Diagnostics.Process]$Process, [string]$What, [int]$TimeoutSec = 3600)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while (-not $Process.HasExited) {
        if ((Get-Date) -gt $deadline) {
            try { $Process.Kill() } catch { }
            throw "$What did not finish within ${TimeoutSec}s"
        }
        Start-Sleep -Milliseconds 500
    }
    $Process.WaitForExit()
    return $Process.ExitCode
}

function Stop-InstalledApp {
    # 安装器的 [Run] 条目会把刚装好的桌宠启动起来（静默安装也不例外）。验收里不许
    # 留一只活着的实例：它握着配置与素材目录，下一步的清单就会变。
    $killed = @()
    foreach ($proc in @(Get-Process -ErrorAction SilentlyContinue)) {
        try {
            $path = $proc.Path
        } catch { continue }
        if (-not $path) { continue }
        if ($path.StartsWith($installDir, [System.StringComparison]::OrdinalIgnoreCase)) {
            try {
                Stop-Process -Id $proc.Id -Force -ErrorAction Stop
                $killed += $proc.Id
            } catch { }
        }
    }
    if ($killed.Count -gt 0) {
        Write-Host ("[cleanup] stopped the app the installer launched: " + ($killed -join ', ')) -ForegroundColor DarkGray
        Start-Sleep -Milliseconds 800
    }
    return $killed.Count
}

function Invoke-SetupExe {
    param([string]$Exe, [string]$LogPath)
    Assert-InsideWork -Path $installDir -What 'install dir'
    $arguments = @(
        '/VERYSILENT',
        '/SUPPRESSMSGBOXES',
        '/NORESTART',
        '/SP-',
        '/NOICONS',
        "/DIR=`"$installDir`"",
        "/LOG=`"$LogPath`""
    )
    Write-Host "[setup] $Exe <- $installDir" -ForegroundColor Cyan
    $proc = Start-Process -FilePath $Exe -ArgumentList $arguments -PassThru
    $code = Wait-ProcessExit -Process $proc -What 'setup'
    Stop-InstalledApp | Out-Null
    if ($code -ne 0) {
        throw "setup failed: exit $code (log: $LogPath)"
    }
}

function Invoke-UninstallExe {
    param([string]$LogPath)
    $uninstaller = Join-Path $installDir 'unins000.exe'
    if (-not (Test-Path $uninstaller)) {
        $found = @(Get-ChildItem $installDir -Filter 'unins*.exe' -File -ErrorAction SilentlyContinue)
        if ($found.Count -eq 0) { throw "no uninstaller under $installDir" }
        $uninstaller = $found[0].FullName
    }
    $arguments = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "/LOG=`"$LogPath`"")
    Write-Host "[uninstall] $uninstaller" -ForegroundColor Cyan
    $proc = Start-Process -FilePath $uninstaller -ArgumentList $arguments -PassThru
    $code = Wait-ProcessExit -Process $proc -What 'uninstall'
    Stop-InstalledApp | Out-Null
    if ($proc.ExitCode -ne 0) {
        throw "uninstall failed: exit $($proc.ExitCode) (log: $LogPath)"
    }
}

# 产品自己的配置目录名 = 变体短名（pet/config.py 的 APP_DIR_NAME）。
$configDir = Join-Path $appdataDir $appName
$packDir = Join-Path $installDir ("characters\packcheck\1.0.0-base-640x360")

$results = [ordered]@{}
$tables = [ordered]@{}

$presentRunNames = @($runSnapshotBefore | Where-Object { $_.Exists } | ForEach-Object { $_.Name })
$results['0-precheck'] = 'passed (no uninstall registration for the four AppIds)'
$results['0-HKCU Run snapshot'] = if ($presentRunNames.Count -gt 0) {
    "kept $($presentRunNames.Count) existing value(s) before install: $($presentRunNames -join ', ')"
} else {
    'none of the four product values existed'
}

function Save-Report {
    $lines = @()
    $lines += '# installer acceptance: ' + $appName
    $lines += ''
    $lines += "- setup.exe: $SetupExe"
    $lines += "- upgrade setup.exe: $(if ($UpgradeSetupExe) { $UpgradeSetupExe } else { '(same version, reinstall)' })"
    $lines += "- work dir: $work"
    $lines += "- install dir: $installDir"
    $lines += "- config dir: $configDir"
    $lines += "- HKCU Run snapshot (pre-run): $runSnapshotPath"
    $lines += "- payload tree (the install must equal it byte for byte): $(if ($payloadDir) { $payloadDir } else { '(none — no byte comparison was done)' })"
    $lines += ''
    $lines += '## 步骤结果'
    foreach ($key in $results.Keys) { $lines += "- $key : $($results[$key])" }
    foreach ($name in $tables.Keys) {
        $lines += ''
        $lines += "## $name"
        $lines += ''
        $lines += '| path | state | detail |'
        $lines += '|---|---|---|'
        foreach ($row in $tables[$name]) {
            $lines += "| $($row.Path) | $($row.State) | $($row.Detail) |"
        }
    }
    Set-Content -Path $reportPath -Value ($lines -join "`r`n") -Encoding UTF8
}

$oldEnv = @{
    APPDATA = $env:APPDATA
    LOCALAPPDATA = $env:LOCALAPPDATA
    TEMP = $env:TEMP
    TMP = $env:TMP
    USERPROFILE = $env:USERPROFILE
    HOME = $env:HOME
}
Save-UserState
Assert-DshProfilesUntouched

try {
    # 第一件事：从这一步起所有失败（包括"安装包根本不在"）都必须走 finally 的还原。
    if (-not (Test-Path $SetupExe)) { throw "setup.exe not found: $SetupExe" }
    $SetupExe = (Resolve-Path $SetupExe).Path
    if ($UpgradeSetupExe) {
        if (-not (Test-Path $UpgradeSetupExe)) { throw "upgrade setup.exe not found: $UpgradeSetupExe" }
        $UpgradeSetupExe = (Resolve-Path $UpgradeSetupExe).Path
    }
    # payload 树（"应该装成什么样"的基准）：显式给了 -PayloadTree 就只认它，否则认本仓
    # dist-onedir\<变体短名>。它不存在时**不在这里抛**：老包/别处的包仍然可以做用户数据
    # 那几条验收，报告里会写明哪条判据因此没做（绝不静默当成通过）。
    if ($PayloadTree) {
        if (-not (Test-Path -LiteralPath $PayloadTree)) { throw "payload tree not found: $PayloadTree" }
        $payloadDir = (Resolve-Path -LiteralPath $PayloadTree).Path
    } elseif (Test-Path -LiteralPath $localPayloadTree) {
        $payloadDir = $localPayloadTree
    }

    $env:APPDATA = $appdataDir
    $env:LOCALAPPDATA = $localappdataDir
    $env:TEMP = $tempDir
    $env:TMP = $tempDir
    # USERPROFILE / HOME 一起改：产品的 --uninstall-cleanup 用 Path.home() 找
    # ~/.claude 与 ~/.dsh，把 ~ 指进沙箱之后它动不到用户的真实 Claude hooks 与
    # dsh profiles（上面那份快照是二道保险，不是唯一防线）。
    $env:USERPROFILE = $profileDir
    $env:HOME = $profileDir

    # ---------------- 1/3 全新安装 ----------------
    Invoke-SetupExe -Exe $SetupExe -LogPath (Join-Path $work 'setup-fresh.log')
    $exePath = Join-Path $installDir $exeName
    if (-not (Test-Path $exePath)) { throw "fresh install did not produce $exePath" }
    $results['1-fresh installer exit'] = '0'
    $programManifest = Get-TreeManifest -Tree $installDir
    $results['1-fresh installed files'] = $programManifest.Count
    # 全新安装的**内容判据**：这一步装的是 -SetupExe 那一个包。只有能证明它就是本仓
    # dist-onedir\<变体短名> 打出来的那个包时，才有资格拿这棵树当基准——拿 4.5.0 的 payload
    # 去验一个 4.4.0 的安装，是在用错的清单判红。证明不出来就降级成"只数文件 + dev 素材
    # 检查"，并在报告里如实写明这一步没做逐字节比对（不静默当成内容已验证）。
    if ($payloadDir -and ($PayloadTree -or (Test-SameFileBytes -Left $SetupExe -Right $localSetupExe))) {
        $freshComparison = Compare-TreeToPayload -Target $installDir -Payload (Get-PayloadManifest)
        $results['1-fresh program files'] = Format-PayloadVerdict -Comparison $freshComparison
        Assert-PayloadMatches -Comparison $freshComparison -What 'the fresh install tree' `
            -TableName 'fresh: program files vs payload (sha256)'
    } else {
        $results['1-fresh program files'] = ("not compared byte-for-byte: -SetupExe ($SetupExe) is not" +
            " the package built from $localPayloadTree, so this step's payload tree is unknown and" +
            " only the file count + dev-material checks below apply to it")
    }

    # 发行包不得夹带开发机素材：characters\ 是运行时写根，里面有东西就是开发机上
    # 下载过的角色包被一起打包了（内置素材在 _internal\assets\characters）。
    $userChars = Join-Path $installDir 'characters'
    if (Test-Path $userChars) {
        $stray = @(Get-ChildItem $userChars -Force)
        if ($stray.Count -gt 0) {
            throw ("the package ships locally installed character material: " +
                   (($stray | ForEach-Object { $_.Name }) -join ', '))
        }
        $results['1-fresh characters/ beside the exe'] = 'absent or empty (write probe only)'
    } else {
        $results['1-fresh characters/ beside the exe'] = 'absent'
    }
    # 帧序列素材分档：core 闭包随包，events/random 属素材包（CI 构建前会删掉；
    # 留着它打出来的包会大几百 MB，且与"精简内置"的发布形态不符）。
    $devMaterial = @()
    foreach ($pattern in @(
            '_internal\assets\characters\*\videos\events',
            '_internal\assets\characters\*\videos\random',
            '_internal\assets\characters\*\frameseq\events',
            '_internal\assets\characters\*\frameseq\random')) {
        $devMaterial += @(Get-ChildItem (Join-Path $installDir $pattern) -Directory -ErrorAction SilentlyContinue)
    }
    if ($devMaterial.Count -gt 0) {
        $names = ($devMaterial | ForEach-Object { $_.FullName.Substring($installDir.Length) }) -join ', '
        if ($AllowDevAssets) {
            Write-Host "[warn] dev material inside the bundle: $names" -ForegroundColor Yellow
            $results['1-fresh dev material'] = "present (-AllowDevAssets): $names"
        } else {
            throw "the bundle carries non-core character material (events/random): $names"
        }
    } else {
        $results['1-fresh dev material'] = 'none (core closure only)'
    }

    # ---------------- 造用户态：配置 + 已下载角色包 + 安装凭证 ----------------
    # 一律写**无 BOM 的 UTF-8**（产品自己就是这么写的）：PowerShell 5.1 的
    # `Set-Content -Encoding UTF8` 会带 BOM，产品的读取器会把带 BOM 的配置判成
    # 损坏并留一份 `.corrupt-*` 备份——那是合成数据的假象，不是被测行为。
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    function Write-JsonFile {
        param([string]$Path, [string]$Text)
        [System.IO.File]::WriteAllText($Path, $Text, $utf8NoBom)
    }
    New-Item -ItemType Directory -Path $configDir -Force | Out-Null
    Write-JsonFile -Path (Join-Path $configDir 'config.json') -Text '{"version": 2, "marker": "installer-acceptance"}'
    Write-JsonFile -Path (Join-Path $configDir 'config-slot-0.json') -Text '{"slot": 0}'
    New-Item -ItemType Directory -Path (Join-Path $configDir 'sessions') -Force | Out-Null
    Write-JsonFile -Path (Join-Path $configDir 'sessions\s1.json') -Text '{"session": 1}'

    New-Item -ItemType Directory -Path $packDir -Force | Out-Null
    Write-JsonFile -Path (Join-Path $packDir 'character.json') -Text '{"schema": 1, "id": "packcheck"}'
    [System.IO.File]::WriteAllBytes((Join-Path $packDir 'f_0001.webp'), [byte[]](1, 2, 3, 4, 5))
    Write-JsonFile -Path (Join-Path $packDir 'install-receipt.json') -Text '{"part": "core"}'

    $configBefore = Get-TreeManifest -Tree $configDir -Hash
    $packBefore = Get-TreeManifest -Tree (Join-Path $installDir 'characters') -Hash
    $results['2-seeded config files'] = $configBefore.Count
    $results['2-seeded pack files'] = $packBefore.Count

    # ---------------- 2/3 覆盖升级 ----------------
    $upgradeExe = if ($UpgradeSetupExe) { $UpgradeSetupExe } else { $SetupExe }
    $programBefore = Get-TreeManifest -Tree $installDir
    Invoke-SetupExe -Exe $upgradeExe -LogPath (Join-Path $work 'setup-upgrade.log')
    if (-not (Test-Path $exePath)) { throw "upgrade removed $exePath" }
    $results['2-upgrade installer exit'] = '0'

    $configAfterUpgrade = Get-TreeManifest -Tree $configDir -Hash
    $packAfterUpgrade = Get-TreeManifest -Tree (Join-Path $installDir 'characters') -Hash
    $tables['upgrade: config dir must be untouched'] = Compare-Manifest -Before $configBefore -After $configAfterUpgrade
    $tables['upgrade: installed character packs must be untouched'] = Compare-Manifest -Before $packBefore -After $packAfterUpgrade
    Assert-AllKept -Rows $tables['upgrade: config dir must be untouched'] -What 'config dir across upgrade' -AllowNew
    Assert-AllKept -Rows $tables['upgrade: installed character packs must be untouched'] -What 'character packs across upgrade'
    $results['2-upgrade user data'] = 'config + packs kept (sha256 identical)'

    # 程序文件是不是真的换成了这一版？**数日志行数的判据是错的**（2026-10-31 实测）：那行只
    # 数安装器决定写的文件（这一轮 26775 行正好等于 payload 文件数），看不见磁盘上多出来的
    # 156 个 4.4.0 残留，也保证不了"逐个重写了每个文件"。判据换成内容等价，见上面的
    # payload 一致性判据一节；installer-wrote / mtime-changed 只留作信息栏。
    $programAfter = Get-TreeManifest -Tree $installDir
    $programRows = Compare-Manifest -Before $programBefore -After $programAfter
    $rewritten = @($programRows | Where-Object { $_.State -eq 'CHANGED' })
    $upgradeLogPath = Join-Path $work 'setup-upgrade.log'
    $writtenByInstaller = 0
    if (Test-Path $upgradeLogPath) {
        $writtenByInstaller = @(Select-String -Path $upgradeLogPath -SimpleMatch 'Successfully installed the file').Count
    }
    $userFiles = @(Get-ChildItem (Join-Path $installDir 'characters') -Recurse -File -Force -ErrorAction SilentlyContinue).Count
    $uninstallerFiles = @(Get-ChildItem $installDir -Filter 'unins*' -File -Force -ErrorAction SilentlyContinue).Count
    $onDiskOwned = $programAfter.Count - $userFiles - $uninstallerFiles
    $infoLine = ("files=$($programAfter.Count) user-data=$userFiles" +
        " uninstaller=$uninstallerFiles on-disk-owned=$onDiskOwned" +
        " mtime-changed=$($rewritten.Count) installer-wrote=$writtenByInstaller")
    # 信息栏的口径必须写在行里：installer-wrote 只统计安装器写过的文件数，不再是从条件。
    $infoNote = (" (installer-wrote counts only the files the installer chose to write, so it is" +
        " kept as information only and is not a pass condition; what proves the upgrade is" +
        " payload-checked / payload-missing / payload-mismatched above)")
    if (-not $payloadDir) {
        $results['2-upgrade program files'] = $infoLine + ' payload-check=none (no payload tree)' + $infoNote
        throw ("cannot judge the upgrade by content: there is no payload tree at $localPayloadTree," +
               " so 'the installed tree equals what the package carries' cannot be evaluated." +
               " Build the installer with scripts\build_onedir.ps1 -Installer, or point" +
               " -PayloadTree at the tree the setup.exe was compiled from.")
    }
    if (-not ($PayloadTree -or (Test-SameFileBytes -Left $upgradeExe -Right $localSetupExe))) {
        $results['2-upgrade program files'] = $infoLine + ' payload-check=none (package is not the local build)' + $infoNote
        throw ("cannot judge the upgrade by content: $upgradeExe is not the package built from" +
               " $localPayloadTree (path and sha256 both differ), so its payload tree is unknown and" +
               " a byte comparison would be comparing two different versions. Pass the local build" +
               " output ($localSetupExe), or -PayloadTree of the tree that package came from.")
    }
    $upgradeComparison = Compare-TreeToPayload -Target $installDir -Payload (Get-PayloadManifest)
    $results['2-upgrade program files'] = $infoLine + ' ' +
        (Format-PayloadVerdict -Comparison $upgradeComparison) + $infoNote
    Assert-PayloadMatches -Comparison $upgradeComparison -What 'the upgraded install tree' `
        -TableName 'upgrade: program files vs payload (sha256)'

    # ---------------- 3/3 卸载 ----------------
    Save-UserState          # 升级步骤可能写了自启项：以卸载前的真实态为准
    Invoke-UninstallExe -LogPath (Join-Path $work 'uninstall.log')
    if (Test-Path $exePath) { throw "uninstall left the executable behind: $exePath" }
    $results['3-uninstall exit'] = '0'
    $results['3-uninstall program files removed'] = 'yes'

    $configAfterUninstall = Get-TreeManifest -Tree $configDir -Hash
    $packAfterUninstall = Get-TreeManifest -Tree (Join-Path $installDir 'characters') -Hash
    $tables['uninstall: config dir must be kept'] = Compare-Manifest -Before $configBefore -After $configAfterUninstall
    $tables['uninstall: installed character packs must be kept'] = Compare-Manifest -Before $packBefore -After $packAfterUninstall
    Assert-AllKept -Rows $tables['uninstall: config dir must be kept'] -What 'config dir across uninstall' -AllowNew
    Assert-AllKept -Rows $tables['uninstall: installed character packs must be kept'] -What 'character packs across uninstall'
    $results['3-uninstall user data'] = 'config + packs kept (sha256 identical)'
    # .iss 的 [Code] 在删除 exe 之前跑 `--uninstall-cleanup`，它把结果写进配置目录。
    # 这份日志在 = 卸载清理真的执行过（而不是被静默跳过）。
    $cleanupLog = Join-Path $configDir 'uninstall-cleanup.log'
    if (Test-Path $cleanupLog) {
        $text = [System.IO.File]::ReadAllText($cleanupLog, [System.Text.Encoding]::UTF8)
        $exitLine = ($text -split "`r?`n" | Where-Object { $_ -match 'exit=' } | Select-Object -First 1)
        $results['3-uninstall cleanup log'] = "present: $exitLine"
    } else {
        throw "uninstall did not run --uninstall-cleanup (no $cleanupLog)"
    }

    # 卸载后的日志与安装日志都是证据，留在工作目录里
    foreach ($logName in @('setup-fresh.log', 'setup-upgrade.log', 'uninstall.log')) {
        $logPath = Join-Path $work $logName
        if (Test-Path $logPath) {
            $results["log:$logName"] = "$((Get-Item $logPath).Length) bytes"
        } else {
            $results["log:$logName"] = 'MISSING (installer did not write it)'
        }
    }
} finally {
    # 任何一步抛错都要收掉安装目录里活着的进程，否则下一次跑会被"文件占用"绊住。
    try { Stop-InstalledApp | Out-Null } catch { }
    # 本产品的四个自启值逐项还原（存在性 + 数据 + 类型），报告里给出还原前后的对照。
    # 还原不回去**不许静默**：报告照写（留证据），然后非零退出并指名怎么人工复原。
    $runRestoreFailure = ''
    try {
        $tables['HKCU Run values: snapshot -> restore'] =
            @(Restore-ProductRunValues -Snapshot (Read-RunSnapshot -Path $runSnapshotPath))
    } catch {
        $runRestoreFailure = $_.Exception.Message
        $tables['HKCU Run values: snapshot -> restore'] = @([pscustomobject]@{
            Path = '(all four product values)'; State = 'FAILED'; Detail = $runRestoreFailure })
    }
    Restore-UserState
    $env:APPDATA = $oldEnv.APPDATA
    $env:LOCALAPPDATA = $oldEnv.LOCALAPPDATA
    $env:TEMP = $oldEnv.TEMP
    $env:TMP = $oldEnv.TMP
    $env:USERPROFILE = $oldEnv.USERPROFILE
    $env:HOME = $oldEnv.HOME
    Save-Report
    Write-Host "[report] $reportPath" -ForegroundColor Green
    Write-Host "[work] kept for inspection: $work" -ForegroundColor DarkGray
    if ($runRestoreFailure) {
        throw ("[FAIL] the HKCU Run values snapshotted in $runSnapshotPath could not be restored," +
               " so this machine is NOT back in its pre-run state. $runSnapshotPath holds each" +
               " value's name, data and type — put them back by hand before using this machine." +
               "`n$runRestoreFailure")
    }
}

Write-Host "[done] see $reportPath" -ForegroundColor Green
