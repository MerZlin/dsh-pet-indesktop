# -*- coding: utf-8 -*-
"""安装链：变体 <-> .iss 的真实对应关系，与安装包验收脚本的隔离纪律。

**2026-10-31 实踩**：`scripts/build_onedir.ps1` 收尾提示写着
"compile packaging\\dsh-pet-$Variant.iss"，而仓库里从来没有按变体拆分的 .iss——
只有一份通用 `packaging/dsh-pet.iss`，变体靠 `/D` 定义选。照着那句提示编译必然
找不到文件；更糟的是提示与产物脱节：就算有人手动找到通用 .iss，也可能忘了传
`MyAppDir`/`MyAppId`，编出一个指向别的变体、AppId 撞车的安装包。

本文件锁八条契约：

1. `packaging/` 下只有一份 `.iss`（变体不是靠复制文件来表达的）；
2. 构建脚本**算出来的**命令就是能编译的那一条：脚本路径真实存在、四个变体各自
   拿到自己的短名/exe/onedir/显示名，版本号来自 `pet/__init__.py` 单一来源；
3. 四个 AppId 互不相同，且 `.iss` 默认值 = webm-chat 的值、CI 传的值 = webm 的值
   （共用 AppId 会互相覆盖控制面板里的卸载登记）；
4. 验收脚本（`scripts/verify_installer.ps1`）的隔离纪律在文件里可查：拒绝真实
   部署目录、不写真实开始菜单/桌面、快照并还原 HKCU 自启项，卸载前拒绝改用户
   真实 dsh profile；
5. 验收脚本**先预检真实安装再动手**（2026-10-31 复审 P2-11，同日主线裁决分工）：
   HKCU 卸载登记 `{AppId}_is1` 存在就**拒绝运行**（沙箱安装会覆盖它、卸载会删掉它，
   那两步撤不回未知的原值）；本产品的四个 HKCU Run 自启值则**快照 + 还原**（原值读得
   出来）——安装前把值名/数据/类型落成沙箱文件，`finally` 里逐项还原，还原不回去就
   非零退出。预检必须在任何安装/删除动作之前，快照必须在任何安装动作之前（都用
   PowerShell 自己的 parser 判语句顺序与函数体）。
6. 安装结果的判据是**内容等价**（2026-10-31）：装完的程序目录必须与 payload 树
   （默认 `dist-onedir/<变体短名>`，即刚打包进 setup.exe 的那棵树）逐文件 sha256
   一致，且不许有 payload 之外的残留（允许项只有用户角色包与卸载器）。旧的
   "安装器日志行数 == payload 文件数"判据两个方向都不成立（那行只数安装器写过的
   文件，看不见旧版残留；而"逐个重写"也不是 payload 的保证），已删除，只留作信息栏。
7. 升级前必须**清掉程序文件区**（2026-10-31，同一轮升级实测）：Inno 的 `[Files]` 是
   覆盖语义，旧版多出来的文件一个都不删——4.4.0 → 4.5.0 实测安装目录比新 payload 多
   156 个文件（cp311 扩展 `.pyd`、旧 ffmpeg DLL、61 个旧 `*.dist-info`），正是上一条
   内容判据抓出来的。`.iss` 的 `[InstallDelete]` 必须在铺文件之前删掉 `{app}\\_internal`；
   而 `{app}\\characters` 是角色包的**写根**（用户自己装的素材在里面），任何删除段都不
   许碰它——删掉等于清空用户素材库。两条都由下面的用例守。
8. 内置素材**只带 core 闭包**（2026-10-22 定的发布形态，2026-10-31 落地到构建脚本）：
   `events`/`random` 属素材包、不随包，CI 在 PyInstaller 之前删源码树里的四类目录。
   本机构建必须对**产物**做等价裁剪，且 `-SkipBuild` 复用既有树时也要裁——否则本机
   打出来的包比 CI 多带约 1.29 GiB、22,962 个文件，严格口径的验收永远红。那段代码的
   行为（幂等、core 五类不许缺、无素材树的变体跳过）与位置（在 `-SkipBuild` 之外、
   打 zip/编译安装包之前）都由后面的用例真跑一遍。

命令级断言用 `-PrintInstallerCommand` 走**脚本自己的**计算路径，而不是拿正则去
刮注释文字：改了实现而忘了改文案时，这条会红。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = REPO / "scripts" / "build_onedir.ps1"
VERIFY_SCRIPT = REPO / "scripts" / "verify_installer.ps1"
PACKAGING = REPO / "packaging"
ISS = PACKAGING / "dsh-pet.iss"
DOC = REPO / "docs" / "ONEDIR_PACKAGING.md"
CI_WORKFLOW = REPO / ".github" / "workflows" / "build-windows.yml"

VARIANTS = {
    "webm-chat": "dsh-pet-standalone-webm-chat",
    "webm": "dsh-pet-standalone-webm",
    "gif-chat": "dsh-pet-standalone-gif-chat",
    "gif": "dsh-pet-standalone-gif",
}

POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
windows_only = pytest.mark.skipif(
    sys.platform != "win32" or POWERSHELL is None,
    reason="需要 Windows PowerShell 才能执行构建脚本的自检出口",
)


def _pet_version() -> str:
    text = (REPO / "pet" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r"^__version__ = '([^']+)'", text, re.MULTILINE)
    assert match is not None, "pet/__init__.py 里找不到 __version__"
    return match.group(1)


def _installer_command(variant: str) -> dict[str, str]:
    """跑脚本的 -PrintInstallerCommand 出口，取出 ISCC 路径与参数行。"""
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(BUILD_SCRIPT), "-Variant", variant, "-PrintInstallerCommand"],
        cwd=str(REPO), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.startswith("installer-"):
            fields[key] = value
    assert "installer-args" in fields, result.stdout
    return fields


def _parse_ps1(path: Path) -> str:
    """用 PowerShell 自己的解析器判语法（这里没有 ISCC，语法错必须在这一步炸）。"""
    script = (
        "$errs=$null; $toks=$null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{path}',"
        "[ref]$toks,[ref]$errs) | Out-Null; "
        "if ($errs) { $errs | ForEach-Object { \"$($_.Extent.StartLineNumber): $($_.Message)\" } } "
        "else { 'PARSE-OK' }"
    )
    result = subprocess.run([POWERSHELL, "-NoProfile", "-Command", script],
                            capture_output=True, text=True, timeout=120)
    return result.stdout.strip()


# --------------------------------------------------------------------- 契约 1
def test_packaging_holds_exactly_one_generic_iss():
    scripts = sorted(p.name for p in PACKAGING.glob("*.iss"))
    assert scripts == ["dsh-pet.iss"], (
        "变体不是靠复制 .iss 表达的：只该有一份通用脚本，变体用 /D 定义选；"
        f"实际: {scripts}"
    )


def test_build_script_never_points_at_a_per_variant_iss():
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    # 只查代码/字符串里的引用形状；注释里描述历史缺陷不算引用（下面那两条断言
    # 才是真正会跑的命令级判据）。
    assert not re.search(r"dsh-pet-\$\{?Variant\}?\.iss", text), (
        "脚本不许再拼按变体的 .iss 路径"
    )
    assert "packaging\\dsh-pet.iss" in text, "构建脚本必须指向真实存在的通用 .iss"
    assert ISS.is_file()


# --------------------------------------------------------------------- 契约 2
@windows_only
@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_printed_command_matches_the_real_iss_and_the_variant(variant):
    fields = _installer_command(variant)
    name = VARIANTS[variant]
    args = fields["installer-args"]

    assert "packaging\\dsh-pet.iss" in args, args
    assert "/DMyAppShortName=" + name in args, args
    assert "/DMyAppExeName=" + name + ".exe" in args, args
    assert "/DMyAppDir=..\\dist-onedir\\" + name in args, args
    # 版本号来自 pet/__init__.py（单一真相源），提示里不许写死
    assert "/DMyAppVersion=" + _pet_version() in args, args
    assert "/DMyAppId={{" in args, args
    assert "/DMyAppDisplay=dsh-pet-standalone (" in args, args


@windows_only
def test_every_variant_gets_its_own_app_id():
    ids = {}
    for variant in VARIANTS:
        args = _installer_command(variant)["installer-args"]
        match = re.search(r"/DMyAppId=\{\{([0-9A-Fa-f-]{36})\}", args)
        assert match is not None, args
        ids[variant] = match.group(1).lower()
    assert len(set(ids.values())) == len(VARIANTS), f"AppId 撞车: {ids}"


@windows_only
def test_unknown_variant_is_refused_before_any_build_work():
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(BUILD_SCRIPT), "-Variant", "nope", "-PrintInstallerCommand"],
        cwd=str(REPO), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "Unknown variant" in combined, combined
    assert "PyInstaller" not in combined, "参数校验必须早于任何构建动作"


# --------------------------------------------------------------------- 契约 3
# AppId 在 Inno 里写成 `{{GUID}`（`{{` 是转义的字面 `{`）。文档、CI、.iss 三处
# 只要 GUID 集合对得上就算一致，不规定各自用哪种写法包围它。
_GUID = re.compile(r"\{\{([0-9A-Fa-f-]{36})")


def _guids(text: str) -> set[str]:
    return {value.lower() for value in _GUID.findall(text)}


def test_iss_default_app_id_is_the_webm_chat_variant():
    text = ISS.read_text(encoding="utf-8")
    default = re.search(r'#define MyAppId "\{\{([0-9A-Fa-f-]{36})\}"', text)
    assert default is not None, ".iss 的 MyAppId 默认值不见了"
    documented = _guids(DOC.read_text(encoding="utf-8"))
    assert default.group(1).lower() in documented, (
        "文档里必须写清 webm-chat 用的是 .iss 默认 AppId（人工编译要能照抄）"
    )
    # 四个变体的 AppId 全都要在文档里
    assert len(documented) >= 4, f"文档只写了 {len(documented)} 个 AppId: {documented}"
    # 且互不相同（共用 AppId 会互相覆盖控制面板里的卸载登记）
    assert len(documented) == 4, f"文档里的 AppId 不止四个（可能是历史残留）: {documented}"


def test_ci_defers_the_installer_identity_to_the_build_script():
    """CI 不许手抄第三份安装包身份（2026-10-31 起只传 ``-Installer``）。

    以前 CI 自带一份 `$chat` / `$webm` 的 `/D` 参数表，是「同一份身份写两遍」的
    第二个漂移入口；现在身份只由 `$variants` 算，CI 连版本号都不自己读。
    """
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "-Installer" in text, "CI 的安装包必须由 build_onedir.ps1 -Installer 编译"
    assert "/DMyApp" not in text, "CI 出现了手抄的 /D 定义：身份只该有 $variants 一份"
    # 定位编译器是 CI 的事（choco 装在哪它最清楚），**调用**它编译不是
    assert "& ISCC" not in text and "@chat" not in text and "@webm" not in text, (
        "CI 不许自己拼参数调 ISCC：参数表由构建脚本生成"
    )


@windows_only
@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_computed_app_id_is_the_documented_one(variant):
    """脚本算出来的 AppId 就是文档里记的那个（CI 走的正是这条计算路径）。"""
    args = _installer_command(variant)["installer-args"]
    match = re.search(r"/DMyAppId=\{\{([0-9A-Fa-f-]{36})\}", args)
    assert match is not None, args
    documented = _guids(DOC.read_text(encoding="utf-8"))
    assert match.group(1).lower() in documented, (
        f"{variant} 的 AppId 不在文档里（人工编译会照抄错）: {match.group(1)}"
    )


# --------------------------------------------------------------------- 契约 4
@windows_only
def test_both_install_scripts_parse():
    for path in (BUILD_SCRIPT, VERIFY_SCRIPT):
        output = _parse_ps1(path)
        assert output == "PARSE-OK", f"{path.name} 语法错误: {output}"


def _pwsh_step_bodies(text: str) -> dict[str, str]:
    """取出 workflow 里每个 ``shell: pwsh`` 步骤的 ``run:`` 体（缩进感知，不依赖 PyYAML）。

    install 链的定位/语言文件/编译三步只有 CI 会执行，本机没有 runner 也能先判语法：
    嵌在 YAML 里的 PowerShell 写错一个引号，本地 pytest 就该红，而不是等一次 40 分钟
    的 tag 构建（而且构建失败前那几步都是绿的）。
    """
    steps: dict[str, str] = {}
    name = ""
    is_pwsh = False
    collecting = False
    run_indent = 0
    body: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- name:"):
            if collecting and name:
                steps[name] = "\n".join(body)
            name = stripped[len("- name:"):].strip()
            is_pwsh = False
            collecting = False
            continue
        if collecting:
            if stripped and (len(line) - len(line.lstrip())) <= run_indent:
                steps[name] = "\n".join(body)
                collecting = False
                continue
            body.append(line)
            continue
        if stripped.startswith("shell:") and "pwsh" in stripped:
            is_pwsh = True
        elif stripped.startswith("run:") and is_pwsh:
            run_indent = len(line) - len(line.lstrip())
            collecting = True
            body = []
    if collecting and name:
        steps[name] = "\n".join(body)
    return steps


@windows_only
def test_ci_installer_pwsh_steps_parse(tmp_path):
    """CI 的安装器步骤必须是合法 PowerShell（本机能静态判的就别留给 CI）。"""
    bodies = _pwsh_step_bodies(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert bodies, "build-windows.yml 里找不到 shell: pwsh 步骤"
    assert "Resolve ISCC path" in bodies, f"安装器步骤改名了？实得 {sorted(bodies)}"
    for index, (name, body) in enumerate(sorted(bodies.items())):
        assert body.strip(), f"{name}: run: 体是空的"
        script = tmp_path / f"pwsh-step-{index}.ps1"
        script.write_text(body + "\n", encoding="utf-8")
        output = _parse_ps1(script)
        assert output == "PARSE-OK", f"{name}: {output}"


def test_verify_script_enforces_the_isolation_rules():
    assert VERIFY_SCRIPT.is_file(), "安装包验收脚本不存在"
    text = VERIFY_SCRIPT.read_text(encoding="utf-8")
    # 隔离：沙箱内安装 + 不碰真实部署目录
    assert "Assert-InsideWork" in text
    assert "D:\\dsh-pet" in text, "必须显式拒绝指向真实部署目录"
    # 子进程环境全指到工作目录
    for var in ("APPDATA", "LOCALAPPDATA", "TEMP", "USERPROFILE"):
        assert f"$env:{var} = " in text, f"验收脚本没有隔离 {var}"
    # 不往真实开始菜单/桌面写快捷方式（Inno 的 {autoprograms} 不受环境变量影响）
    assert "/NOICONS" in text
    assert "/VERYSILENT" in text
    # 三个场景 + 用户数据逐文件核对
    assert "characters" in text
    assert "Get-TreeManifest" in text and "Compare-Manifest" in text
    assert "Assert-AllKept" in text
    # 卸载会触发产品 --uninstall-cleanup：真实自启项/Claude hooks 必须还原
    assert "Restore-UserState" in text and "Save-UserState" in text
    assert "AllowAgentStateMutation" in text, "改真实 dsh profile 必须显式开关"


def test_build_script_refuses_dev_material_inside_the_bundle():
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "'characters'" in text or '"characters"' in text
    assert "locally installed character material" in text, (
        "构建必须拦住 <appDir>\\characters 里开发机下载的素材（zip 与安装包会照单全收）"
    )


# ------------------------------------- 契约 8：内置素材只带 core 闭包（2026-10-31）
# 发布形态 2026-10-22 定：只带 core 闭包五类（idle/move/turn/click/drag，共 11 段），
# events/random 由素材包按需安装。CI 在 PyInstaller **之前**删源码树里的四个目录
# （.github/workflows/build-windows.yml 的 "Slim bundled assets to core closure"）；
# 本机构建过去没有这一步，于是开发机的完整素材树被 --add-data 整树拷进 payload：
# 实测多带 22,962 个文件 / 1,389,448,491 B（`videos` 与 `frameseq` 各一对 events/random
# 目录），包体与"精简内置"不符，且 scripts/verify_installer.ps1 的严格口径必然判红——
# 本机打的包只能带 -AllowDevAssets 验收，永远过不了发布口。
#
# 裁剪落在**产物**上（而不是像 CI 那样删源码树）是为了两件本机才有的事：-SkipBuild
# 复用既有 payload 时也要裁（只删源码树对那条路径完全无效），以及别把开发机的派生
# 素材（frameseq 冷转约 28 min）毁掉。所以这里的判据全是行为级：
#   1. 抽出脚本里那段裁剪代码，在假 bundle 上真跑——dev 目录（含 events\balance）没了、
#      core 五类一个不少、跑第二遍照样过（幂等）、没有 characters 树的变体直接跳过；
#   2. 把某一 core 类删掉再跑，必须**非零退出**并指名那一类（少一类动作，界面上没有
#      任何报错，只能在这里拦）；
#   3. 那段代码不在 `if (-not $SkipBuild)` 里面（AST 判祖先条件），且排在打 zip 与编译
#      安装包之前——否则"默认产出干净包"这句话对 -SkipBuild 不成立，脏包照样发得出去。
DEV_ASSET_CATS = "events", "random"
CORE_ASSET_CATS = "idle", "move", "turn", "click", "drag"

_PRUNE_PROBE = r'''
param([string]$Path)
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
if ($errors) {
    foreach ($e in $errors) { "parse-error`t$($e.Extent.StartLineNumber)`t$($e.Message)" }
    exit 0
}
$blocks = @($ast.FindAll({
    param($n)
    $n -is [System.Management.Automation.Language.IfStatementAst] -and
        $n.Clauses[0].Item1.Extent.Text -match 'KeepDevAssets'
}, $true))
"block-count`t$($blocks.Count)"
foreach ($b in $blocks) {
    "block`t$($b.Extent.StartLineNumber)`t$($b.Extent.EndLineNumber)`t$($b.Extent.Text.Length)"
    $p = $b.Parent
    while ($p -and $p -isnot [System.Management.Automation.Language.ScriptBlockAst]) {
        if ($p -is [System.Management.Automation.Language.IfStatementAst]) {
            "ancestor-if`t$($p.Clauses[0].Item1.Extent.Text)"
        }
        $p = $p.Parent
    }
}
'''


def _prune_block(tmp_path: Path) -> dict:
    """用 PowerShell 的 parser 取出「裁剪 dev 素材」那段 If 语句（含祖先条件）。"""
    probe = tmp_path / "prune-probe.ps1"
    probe.write_text(_PRUNE_PROBE, encoding="utf-8-sig")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(probe), "-Path", str(BUILD_SCRIPT)],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "parse-error" not in result.stdout, result.stdout
    rows = _rows(result.stdout, "block")
    assert len(rows) == 1, f"脚本里应有且只有一段裁剪代码（含 KeepDevAssets），实得 {rows}"
    return {
        "start": int(rows[0][0]),
        "end": int(rows[0][1]),
        "ancestors": [row[0] for row in _rows(result.stdout, "ancestor-if")],
    }


def _fake_bundle(root: Path) -> Path:
    """造一棵最小 payload 树：core 五类 + dev 两类（videos/frameseq 各一份）。"""
    chars = root / "_internal" / "assets" / "characters" / "shenshen"
    for kind in ("videos", "frameseq"):
        for cat in CORE_ASSET_CATS:
            clip = chars / kind / cat
            clip.mkdir(parents=True)
            (clip / "clip.txt").write_text("x", encoding="utf-8")
        for cat in DEV_ASSET_CATS:
            dev = chars / kind / cat
            dev.mkdir(parents=True)
            (dev / "dev.txt").write_text("x", encoding="utf-8")
    # 真实布局：videos\events 下面还有 balance 一层，整目录删才算与 CI 同口径
    balance = chars / "videos" / "events" / "balance"
    balance.mkdir()
    (balance / "x.webm").write_bytes(b"x")
    return root


def _run_prune(tmp_path: Path, app_dir: Path, name: str = "run-prune.ps1", *,
               variant: str = "webm-chat", is_gif: bool = False):
    """把脚本里那段裁剪代码在给定 bundle 上真跑一遍。

    ``variant`` / ``is_gif`` 必须真注入：脚本里那段代码现在按**变体**判「缺
    ``assets/characters`` 算不算正常形态」（``$datas`` 也按 ``$isGif`` 选），不注入就
    测不到那条分支——"gif 可以 n/a" 与 "webm 必须拒绝" 是同一个判据的两侧。
    """
    gif_value = "$true" if is_gif else "$false"
    body = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$appDir = {_ps_string(str(app_dir))}\n"
        f"$Variant = {_ps_string(variant)}\n"
        f"$isGif = {gif_value}\n"
        "$tokens = $null; $errors = $null\n"
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile("
        f"{_ps_string(str(BUILD_SCRIPT))}, [ref]$tokens, [ref]$errors)\n"
        "if ($errors) { throw 'build script has parse errors' }\n"
        "# 类目表在 if 之外（脚本里是无条件执行的），这里按脚本自己的定义顺序带进来\n"
        "$assignments = @($ast.FindAll({\n"
        "    param($n)\n"
        "    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and\n"
        "        $n.Extent.Text -match '^\\$(core|dev)ActionCats'\n"
        "}, $true))\n"
        "if ($assignments.Count -ne 2) { throw 'category tables not found' }\n"
        "foreach ($a in $assignments) { Invoke-Expression $a.Extent.Text }\n"
        "$block = @($ast.FindAll({\n"
        "    param($n)\n"
        "    $n -is [System.Management.Automation.Language.IfStatementAst] -and\n"
        "        $n.Clauses[0].Item1.Extent.Text -match 'KeepDevAssets'\n"
        "}, $true))[0]\n"
        "if (-not $block) { throw 'prune block not found' }\n"
        "Invoke-Expression $block.Extent.Text\n"
        "Write-Output 'PRUNE-OK'\n"
    )
    return _run_ps(tmp_path, body, name)


@windows_only
def test_payload_prune_drops_dev_material_and_keeps_the_core_closure(tmp_path):
    app = _fake_bundle(tmp_path / "dsh-pet-standalone-webm-chat")
    first = _run_prune(tmp_path, app)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "PRUNE-OK" in first.stdout
    chars = app / "_internal" / "assets" / "characters" / "shenshen"
    for kind in ("videos", "frameseq"):
        for cat in DEV_ASSET_CATS:
            assert not (chars / kind / cat).exists(), f"{kind}\\{cat} 必须整目录删掉"
        for cat in CORE_ASSET_CATS:
            assert (chars / kind / cat / "clip.txt").is_file(), f"{kind}\\{cat} 是 core 闭包，不许删"
    assert "core closure" in first.stdout
    # 幂等：再跑一遍（目录已不存在）不许报错，也不许把 core 当成缺失
    second = _run_prune(tmp_path, app, name="run-prune-again.ps1")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "PRUNE-OK" in second.stdout
    assert (chars / "videos" / "idle" / "clip.txt").is_file()


@windows_only
def test_payload_prune_refuses_a_bundle_that_lost_a_core_action_class(tmp_path):
    app = _fake_bundle(tmp_path / "dsh-pet-standalone-webm")
    # 少一整类点击动作：界面上不会报任何错，只表现为"点了没反应"，必须构建期拦下
    shutil.rmtree(app / "_internal" / "assets" / "characters" / "shenshen" / "frameseq" / "click")
    result = _run_prune(tmp_path, app, name="run-prune-missing-core.ps1", variant="webm")
    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "core-closure material" in combined
    assert "frameseq\\click" in combined, combined


@windows_only
def test_payload_prune_skips_variants_without_a_characters_tree(tmp_path):
    # GIF 变体打的是 assets\characters_gif（见 $datas），没有这一层：只许跳过，不许报错
    app = tmp_path / "dsh-pet-standalone-gif-chat"
    (app / "_internal" / "assets").mkdir(parents=True)
    result = _run_prune(tmp_path, app, name="run-prune-no-chars.ps1",
                        variant="gif-chat", is_gif=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PRUNE-OK" in result.stdout
    assert "core-closure check n/a" in result.stdout
    # n/a 这条必须说清是哪个变体、为什么可以跳过（否则日志里读不出判据）
    assert "gif-chat" in result.stdout, result.stdout


@windows_only
@pytest.mark.parametrize("variant", ["webm", "webm-chat"])
def test_a_webm_bundle_without_the_characters_tree_is_refused(variant, tmp_path):
    """webm/webm-chat 缺 ``assets/characters`` = 一个内置角色都没有的包：必须拒绝。

    2026-11-25 修 fail-open：旧代码只按「产物里有没有这棵树」判，于是 webm 变体缺树时
    同样打印 n/a 放行——与 Linux/macOS 2026-11-24 修掉的是同一个洞（那两端现在按变体
    判：``variant_ships_character_tree``）。判据属于**变体**，不属于产物形状。
    """
    app = tmp_path / f"dsh-pet-standalone-{variant}"
    (app / "_internal" / "assets").mkdir(parents=True)

    result = _run_prune(tmp_path, app, name=f"run-prune-{variant}-no-chars.ps1",
                        variant=variant, is_gif=False)

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"{variant} 缺素材树却放行了：{combined}"
    assert "PRUNE-OK" not in combined, combined
    assert variant in combined, f"拒绝理由没点名变体：{combined}"
    assert "no bundled character material" in combined, combined
    assert "core-closure check n/a" not in combined, (
        f"非 GIF 变体不许走 n/a 那条分支：{combined}")


@windows_only
@pytest.mark.parametrize("variant", ["webm", "webm-chat"])
def test_a_characters_tree_without_a_single_character_is_refused(variant, tmp_path):
    """树在、但里面一个角色目录都没有：同样是"一个内置角色都没有的包"，必须拒绝。

    与 Linux/macOS 的 ``character_count -eq 0`` 同一条口径（2026-11-24 那端已改）。
    只按"目录在不在"判会把这棵树读成"有素材"，闭包循环一次都不跑、然后打印"已只带
    core 闭包"——最典型的空转通过。
    """
    app = tmp_path / f"dsh-pet-standalone-{variant}"
    (app / "_internal" / "assets" / "characters").mkdir(parents=True)

    result = _run_prune(tmp_path, app, name=f"run-prune-{variant}-empty-chars.ps1",
                        variant=variant, is_gif=False)

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"{variant} 空素材树却放行了：{combined}"
    assert "PRUNE-OK" not in combined, combined
    assert "no bundled character material" in combined, combined


@windows_only
def test_payload_prune_sits_outside_skip_build_and_before_packaging(tmp_path):
    block = _prune_block(tmp_path)
    assert not any("SkipBuild" in cond for cond in block["ancestors"]), (
        "裁剪必须在 if (-not $SkipBuild) 之外：-SkipBuild 复用既有 payload 正是最容易"
        "打出脏包的路径，只有无条件执行才覆盖它"
    )
    lines = BUILD_SCRIPT.read_text(encoding="utf-8-sig").splitlines()
    zip_line = next(i for i, line in enumerate(lines, start=1) if "Packing portable zip" in line)
    installer_line = next(
        i for i, line in enumerate(lines, start=1) if "[installer] compiling" in line
    )
    assert block["start"] < zip_line < installer_line, (
        "裁剪必须排在打 zip 与编译安装包之前，否则脏 payload 照样进包"
    )


# ------------------- 契约 9：CI/发布环境不许靠 -KeepDevAssets 跳过 core 闭包验
# 2026-11-25 审查认定 Critical：`-KeepDevAssets`（约 124 行）让契约 8 那段裁剪连同
# core 闭包验**整段跳过**，而脚本对"这是不是 CI"没有任何判据——发布环境继承的是进程
# 环境，CI 里只要有人把 -KeepDevAssets 递进来（改一行 workflow、或把本机命令行搬到
# runner 上复现），门就在流水线里静默跳过：带全量素材、且没人验过 core 闭包的包被当成
# "验过"发出去。这条链上没有第二道网——zip 阶段只打包不验内容，安装包阶段只编译不验
# 素材，`scripts/verify_installer.ps1` 的严格口径在 build-windows.yml 里根本不跑。
#
# 与 scripts/build_linux.sh / build_macos.sh 的同名门禁是**同一条纪律、同一份标志
# 清单**（14 个；只看在不在场，CI=false 也算在 CI 里；探针判不了按在场处理），只是换成
# PowerShell 的语法与本仓的测试套路：靠 `# >>> release-asset-mode-guard` 这对标记把
# 门禁逐字抽出来，在真 PowerShell 里跑一遍环境矩阵。
CI_GUARD_BEGIN = "# >>> release-asset-mode-guard"
CI_GUARD_END = "# <<< release-asset-mode-guard"
CI_GUARD_CALL = "Assert-ReleaseAssetMode"

#: 已知 CI 环境标志 → 该平台自己文档化的取值（取值只用于造环境与报错点名；
#: 判据是「在不在场」，脚本里的清单是同一份）。
CI_MARKERS = {
    "CI": "true",
    "GITHUB_ACTIONS": "true",
    "GITLAB_CI": "true",
    "TF_BUILD": "True",
    "BUILD_BUILDID": "4711",
    "CIRCLECI": "true",
    "TRAVIS": "true",
    "JENKINS_URL": "http://jenkins.example/job/dsh-pet/",
    "TEAMCITY_VERSION": "2024.03",
    "APPVEYOR": "True",
    "BUILDKITE": "true",
    "BITBUCKET_BUILD_NUMBER": "42",
    "DRONE": "true",
    "CIRRUS_CI": "true",
}
#: 门禁用例必须自己造环境：GitHub Actions 的 runner 自带 CI=true/GITHUB_ACTIONS=true，
#: 直接继承 os.environ 会让「本地实验照旧放行」这条在 CI 上必红（反过来也测不出门禁）。
_CI_ENV_KEYS = {name.upper() for name in CI_MARKERS}


def _build_env(**overrides) -> dict[str, str]:
    """先摘掉 CI 标志，再注入本用例想要的那几个（只有门禁看得见的那部分环境）。"""
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in _CI_ENV_KEYS}
    env.update(overrides)
    return env


def _ci_guard_region() -> str:
    """逐字取出脚本里被标记包起来的门禁（抽取靠标记，不靠行号）。"""
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert CI_GUARD_BEGIN in text and CI_GUARD_END in text, (
        f"{BUILD_SCRIPT.name} 丢了 `{CI_GUARD_BEGIN}` / `{CI_GUARD_END}` 标记："
        "本文件靠这对标记逐字抽出 CI 门禁，改动时请保留")
    region = text.split(CI_GUARD_BEGIN, 1)[1].split(CI_GUARD_END, 1)[0]
    assert f"function {CI_GUARD_CALL}" in region, f"守卫区里没有 {CI_GUARD_CALL}()"
    assert "$ciMarkers" in region, "守卫区里没有 CI 标志清单"
    return region


def _run_ci_gate(tmp_path: Path, *, dev_assets: bool, env: dict[str, str] | None = None,
                 broken_probe: bool = False, tag: str = "gate",
                 without_markers: bool = False) -> subprocess.CompletedProcess:
    """把脚本里那段门禁在给定环境里真跑一遍（调用形态与脚本里的那一行一致）。"""
    switch = "true" if dev_assets else "false"
    region = _ci_guard_region().strip()
    if without_markers:
        # 只带函数、不带标志清单：模拟"清单被删/改名"，判不了就不许开。
        region = f"function {CI_GUARD_CALL}" + region.split(f"function {CI_GUARD_CALL}", 1)[1]
    program = [
        "$ErrorActionPreference = 'Stop'",
        region,
    ]
    if broken_probe:
        # 「探针跑不起来」：与 POSIX 侧遮蔽 printenv 同一条语义——判不了 CI 就不许开。
        program.append("$Probe = { param($Name) throw 'simulated probe failure' }")
        program.append(f"{CI_GUARD_CALL} -DevAssets:${switch} -Probe $Probe")
    else:
        program.append(f"{CI_GUARD_CALL} -DevAssets:${switch}")
    program.append("Write-Output 'GATE-ACCEPTED'")
    return _run_ps(tmp_path, "\n".join(program) + "\n", f"ci-gate-{tag}.ps1", env=env)


@windows_only
@pytest.mark.parametrize("marker", sorted(CI_MARKERS))
def test_a_ci_flag_refuses_keep_dev_assets(marker, tmp_path):
    """CI/发布环境里 -KeepDevAssets 必须 fail-closed：拒绝出包，且点名是哪个标志。

    发布环境继承的是进程环境：只要 -KeepDevAssets 被递进来而没人拦，裁剪与 core 闭包验
    就一起被跳过，带全量素材的包被当成"验过"发出去。
    """
    result = _run_ci_gate(tmp_path, dev_assets=True, tag=f"ci-{marker}",
                          env=_build_env(**{marker: CI_MARKERS[marker]}))

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"{marker} 在场时放行了 -KeepDevAssets：{combined}"
    assert marker in combined, f"拒绝理由没点名 {marker}：{combined}"
    assert "refusing to package" in combined, combined
    assert "GATE-ACCEPTED" not in combined, f"开发态还是被接受了：{combined}"


@windows_only
@pytest.mark.parametrize("value", ["false", "0", "no", "False"])
def test_a_ci_flag_value_never_lifts_the_gate(value, tmp_path):
    """只看标志在不在场：把 CI 写成 false 不许绕过门禁（那等于给流水线留后门）。"""
    result = _run_ci_gate(tmp_path, dev_assets=True, tag=f"ci-value-{value}",
                          env=_build_env(CI=value))

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"CI={value} 时放行了 -KeepDevAssets：{combined}"
    assert "carries the CI flag CI" in combined, (
        f"拒绝理由没把 CI 点成在场标志（取值 {value!r} 不算数）：{combined}")


@windows_only
def test_keep_dev_assets_stays_available_for_a_local_experiment(tmp_path):
    """本地实验照旧：环境里没有任何 CI 标志时，-KeepDevAssets 仍然保留全量素材。"""
    result = _run_ci_gate(tmp_path, dev_assets=True, tag="local", env=_build_env())

    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "GATE-ACCEPTED" in combined, combined
    assert "NOT a release shape" in combined, (
        f"放行时要点明这不是发布形态（否则日志里看不出这次跳过了闭包验）：{combined}")


@windows_only
@pytest.mark.parametrize("marker", ["CI", "GITHUB_ACTIONS", "TF_BUILD"])
def test_a_ci_flag_does_not_touch_the_release_path(marker, tmp_path):
    """发布工作流默认行为不变：没有 -KeepDevAssets 时，CI 标志在场也照旧走发布态。"""
    result = _run_ci_gate(tmp_path, dev_assets=False, tag=f"release-{marker}",
                          env=_build_env(**{marker: CI_MARKERS[marker]}))

    combined = result.stdout + result.stderr
    assert result.returncode == 0, f"普通 CI 构建被门禁挡住了：{combined}"
    assert "GATE-ACCEPTED" in combined, combined
    assert "NOT a release shape" not in combined, combined


@windows_only
def test_an_unreadable_ci_probe_refuses_keep_dev(tmp_path):
    """判不了 CI 也不许猜：探针跑不起来时按拒绝处理（fail closed）。"""
    result = _run_ci_gate(tmp_path, dev_assets=True, tag="unknown", env=_build_env(),
                          broken_probe=True)

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"判不了 CI 却放行了 -KeepDevAssets：{combined}"
    assert "refusing to package" in combined and "could not be probed" in combined, combined
    assert "GATE-ACCEPTED" not in combined, combined


@windows_only
def test_a_missing_ci_marker_list_fails_closed(tmp_path):
    """标志清单读不到（被删/改名）也按"判不了 CI"处理：不许把没有清单当成不在 CI 里。"""
    result = _run_ci_gate(tmp_path, dev_assets=True, tag="no-markers", env=_build_env(),
                          without_markers=True)

    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"没有标志清单却放行了 -KeepDevAssets：{combined}"
    assert "could not be probed" in combined, combined
    assert "GATE-ACCEPTED" not in combined, combined


@windows_only
def test_the_real_script_refuses_keep_dev_assets_in_ci():
    """真入口（不抽取、直接跑脚本）：CI 环境里 -KeepDevAssets 当场非零退出。

    走 ``-PrintInstallerCommand`` 这个"只打印、不构建"的出口：门禁若回退，这条最坏也
    只是打印命令后退出 0（用例立刻红），不会在这台机器上启动一次真实构建。
    """
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(BUILD_SCRIPT),
         "-PrintInstallerCommand", "-KeepDevAssets"],
        cwd=str(REPO), capture_output=True, text=True, timeout=180,
        env=_build_env(GITHUB_ACTIONS="true"),
    )
    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"CI 里带 -KeepDevAssets 还是跑完了：{combined}"
    assert "GITHUB_ACTIONS" in combined and "refusing to package" in combined, combined
    assert "installer-args=" not in combined, f"拒绝必须早于那个出口：{combined}"


@windows_only
def test_the_real_script_still_prints_the_installer_command_in_ci():
    """发布工作流默认行为不变：CI 里不带 -KeepDevAssets 时照旧打印安装命令。"""
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(BUILD_SCRIPT),
         "-Variant", "webm", "-PrintInstallerCommand"],
        cwd=str(REPO), capture_output=True, text=True, timeout=180,
        env=_build_env(GITHUB_ACTIONS="true"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "installer-args=" in result.stdout, result.stdout


def test_the_ci_marker_list_matches_the_posix_build_scripts():
    """Windows 门禁认的标志与 build_linux.sh / build_macos.sh 的 CI_MARKERS 同一份。"""
    region = _ci_guard_region()
    for marker in CI_MARKERS:
        assert f"'{marker}'" in region, f"Windows 门禁的标志清单里没有 {marker}"

    posix_source = (REPO / "scripts" / "build_linux.sh").read_text(encoding="utf-8")
    assert "CI_MARKERS=(" in posix_source, "build_linux.sh 的 CI_MARKERS 改名了？"
    block = posix_source.split("CI_MARKERS=(", 1)[1].split(")", 1)[0]
    names = {line for line in re.split(r"[\s#]+", block) if re.fullmatch(r"[A-Z][A-Z0-9_]+", line)}
    assert names == set(CI_MARKERS), (
        f"两端的 CI 标志清单漂移了：POSIX 多 {sorted(names - set(CI_MARKERS))}、"
        f"Windows 多 {sorted(set(CI_MARKERS) - names)}")


@windows_only
def test_the_ci_gate_runs_before_any_prune_build_or_packaging(tmp_path):
    """门禁必须是脚本顶层无条件的一步，且早于任何清理/裁剪/构建/打包。

    「无条件」是这条契约的一半：-SkipSlim / -SkipCheck / -SkipBuild 是本机常用开关，
    它们可以少做瘦身、少做编码自检，但**不许**连带关掉素材门禁。判据用 PowerShell 自己
    的 parser 取语句位置：门禁一旦被挪进某个 if，它就不再是顶层语句。
    """
    ast = _ps_ast(BUILD_SCRIPT, tmp_path)
    calls = [cmd for cmd in ast["cmds"] if cmd["name"] == CI_GUARD_CALL]
    assert calls, f"构建脚本没有调用 {CI_GUARD_CALL}"
    assert len(calls) == 1, (
        f"{CI_GUARD_CALL} 只许有一个调用点（多了就分不清哪条是发布路径），"
        f"实得行号 {[cmd['line'] for cmd in calls]}")
    call_line = calls[0]["line"]
    top_level = [stmt for stmt in ast["stmts"] if CI_GUARD_CALL in stmt["commands"]]
    assert len(top_level) == 1, (
        "门禁必须在顶层无条件执行，不许挂在任何 if / try 里："
        f"顶层语句里找到 {[stmt['line'] for stmt in top_level]}")

    lines = BUILD_SCRIPT.read_text(encoding="utf-8-sig").splitlines()
    first_cleanup = min(cmd["line"] for cmd in ast["cmds"]
                        if cmd["name"] in {"Remove-Item", "New-Item"})
    pyinstaller_line = next(i for i, line in enumerate(lines, start=1)
                            if "python -m PyInstaller" in line)
    prune = _prune_block(tmp_path)
    zip_line = next(i for i, line in enumerate(lines, start=1) if "Packing portable zip" in line)

    assert call_line < first_cleanup, (
        f"门禁（第 {call_line} 行）必须早于第一个清理动作（第 {first_cleanup} 行）："
        "CI 里带 -KeepDevAssets 时一个文件都不该动")
    assert call_line < pyinstaller_line < prune["start"] < zip_line, (
        f"门禁顺序不对：门禁第 {call_line} 行、PyInstaller 第 {pyinstaller_line} 行、"
        f"裁剪第 {prune['start']} 行、打 zip 第 {zip_line} 行")


@pytest.mark.parametrize(
    "workflow", sorted((REPO / ".github" / "workflows").glob("*.yml")), ids=lambda p: p.name
)
def test_no_workflow_hands_keep_dev_assets_to_the_build(workflow):
    """发布流程本身不许把 -KeepDevAssets 递给构建：门禁只做兜底。"""
    for line in workflow.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert "-KeepDevAssets" not in stripped, (
            f"{workflow.name} 把 -KeepDevAssets 递给了构建：{stripped}——发布产物不许靠"
            "跳过 core 闭包验通过")


def test_build_script_keeps_its_utf8_bom():
    """`scripts/build_onedir.ps1` 必须仍然以 UTF-8 BOM（字节 ``efbbbf``）开头。

    为什么非要 BOM：这个脚本里写着中文路径、中文提示与正则，而 **Windows PowerShell
    5.1 在没有 BOM 时按系统 ANSI 代码页（简中 = GBK/936）解码脚本文件**——UTF-8 的中文
    会被按 GBK 再解一遍，变成乱码。它的失败方式还很玄：不报"编码错误"，而是某条字符串
    比较恒不成立、某个路径拼歪，构建在半路以别的理由失败。所以 BOM 在这里是**运行必需**
    （让 5.1 认出 UTF-8），不是风格偏好。

    为什么必须是**字节级**断言：现有读这个脚本的用例一律用 ``encoding="utf-8-sig"``
    ——那个编码对 BOM 是宽容的（有就读掉、没有也照读），BOM 被格式化工具或"另存为
    UTF-8"悄悄吃掉时它一声不响地绿。条目 9.3 写的「`.ps1` 的 UTF-8 BOM 有守卫并在
    编辑后恢复」过去只有"人工恢复"那一半，这条补上机器判据。
    """
    raw = BUILD_SCRIPT.read_bytes()
    assert raw[:3] == b"\xef\xbb\xbf", (
        f"{BUILD_SCRIPT.name} 丢了 UTF-8 BOM（实际首 4 字节 {raw[:4]!r}）："
        "PowerShell 5.1 会按 ANSI 代码页读它，脚本里的中文全部乱码"
    )
    assert not raw.startswith(b"\xef\xbb\xbf" * 2), (
        "BOM 被写了两遍（编辑器叠加）：PowerShell 会把第二个当成正文的第一个字符")
    raw.decode("utf-8-sig")   # 正文本身仍是合法 UTF-8（不是被改成 UTF-16）


def test_build_script_and_docs_declare_the_core_closure_only_release_form():
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "$devActionCats = @('events', 'random')" in text
    assert "$coreActionCats = @('idle', 'move', 'turn', 'click', 'drag')" in text
    assert "_internal\\assets\\characters" in text
    assert "KeepDevAssets" in text, "要能显式保留全量素材（本地实验用）"
    doc = DOC.read_text(encoding="utf-8")
    assert "-KeepDevAssets" in doc, "docs/ONEDIR_PACKAGING.md 必须写明这个开关与发布形态"
    assert "events" in doc and "random" in doc


# ------------------------------------------------------- 契约 5：真实安装预检（P2-11）
# 2026-10-31 复审 P2-11：per-user 安装会在 HKCU 写一份卸载登记
# `HKCU\...\CurrentVersion\Uninstall\{AppId}_is1`。沙箱安装会把它覆盖成指向沙箱
# unins000.exe 的版本，沙箱卸载再把它删掉 —— 用户机器上真装过同一个 AppId 时，
# 这一轮验收等于把控制面板里的卸载入口换成假货再删干净。所以验收脚本必须在**任何
# 安装/删除动作之前**发现"这台机器真的装着本产品"并拒绝运行。
#
# 同日的另一件东西分工不同：`HKCU\...\Run` 里本产品的四个自启值**不拒绝**。安装器会
# 把它们改写成指向沙箱、`--uninstall-cleanup` 再按值名删掉，但这两步的"原值"是读得
# 出来的 ⇒ 安装前快照（值名 + 数据 + 类型）到沙箱文件，`finally` 里逐项还原，还原不
# 回去就非零退出。拒绝的话本机（有一条指向 `D:\dsh-pet` 的 webm-chat）永远跑不了验收。
#
# 判据用 PowerShell 自己的 parser（`Parser::ParseFile` 得到的 AST）取语句顺序与函数
# 体，不靠字符串位置猜：把预检挪到 `New-Item` 建工作目录之后、把 `throw` 换成
# `Write-Warning`、或者在预检里顺手清理注册表，这里都会红。快照/还原的行为用**沙箱
# 注册表键**真跑（`HKCU:\Software\_dsh-pet-verify-installer-tests\...`，测试自建自删），
# 真实 HKCU 只读。
PRECHECK_FN = "Assert-NoRealInstallation"
SNAPSHOT_FN = "Get-ProductRunSnapshot"
SAVE_SNAPSHOT_FN = "Save-RunSnapshot"
READ_SNAPSHOT_FN = "Read-RunSnapshot"
RESTORE_FN = "Restore-ProductRunValues"
RUN_SNAPSHOT_PATH_KEY = "hkcu-run-before"
RUN_KEY_PS = "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run"
RUN_RESTORE_FAILURE_THROW = 'throw ("[FAIL] the HKCU Run values'
SANDBOX_KEY_ROOT = "HKCU:\\Software\\_dsh-pet-verify-installer-tests"
# 预检调用的行号上限。它只许更靠前（往后挪 = 有人把别的动作插到了它前面）。
PRECHECK_MAX_LINE = 160
# 安装/删除类命令：这些一旦出现在预检之前，预检就失去意义。
DESTRUCTIVE_COMMANDS = frozenset({
    "Start-Process", "Stop-Process",
    "New-Item", "Remove-Item", "Remove-ItemProperty", "Set-ItemProperty",
    "Copy-Item", "Move-Item", "Rename-Item", "Clear-Item", "Set-Content",
    "Invoke-SetupExe", "Invoke-UninstallExe", "reg", "reg.exe",
})

_PS_AST_PROBE = r'''
param([string]$Path)
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
if ($errors) {
    foreach ($e in $errors) { "parse-error`t$($e.Extent.StartLineNumber)`t$($e.Message)" }
    exit 0
}
$index = 0
foreach ($statement in $ast.EndBlock.Statements) {
    $names = @($statement.FindAll(
        { param($node) $node -is [System.Management.Automation.Language.CommandAst] }, $true) |
        ForEach-Object { $_.GetCommandName() }) -join ','
    $kind = 'statement'
    if ($statement -is [System.Management.Automation.Language.FunctionDefinitionAst]) { $kind = 'function' }
    "stmt`t$index`t$($statement.Extent.StartLineNumber)`t$kind`t$names"
    $index++
}
foreach ($fn in $ast.FindAll(
        { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)) {
    "fn`t$($fn.Name)`t$($fn.Extent.StartLineNumber)`t$($fn.Extent.EndLineNumber)"
}
foreach ($cmd in $ast.FindAll(
        { param($node) $node -is [System.Management.Automation.Language.CommandAst] }, $true)) {
    $name = $cmd.GetCommandName()
    if (-not $name) { $name = '' }
    "cmd`t$($cmd.Extent.StartLineNumber)`t$name"
}
'''


def _ps_ast(path: Path, tmp_path: Path) -> dict[str, list[dict]]:
    """把脚本的语句/函数/命令按出现顺序取出来（PowerShell 自己解析，不靠正则）。"""
    probe = tmp_path / "ps-ast-probe.ps1"
    probe.write_text(_PS_AST_PROBE, encoding="utf-8")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(probe), "-Path", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    parsed: dict[str, list[dict]] = {"stmts": [], "fns": [], "cmds": []}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if parts[0] == "parse-error":
            pytest.fail(f"{path.name} 语法错误: {line}")
        if parts[0] == "stmt":
            parsed["stmts"].append({
                "index": int(parts[1]), "line": int(parts[2]), "kind": parts[3],
                "commands": [name for name in parts[4].split(",") if name],
            })
        elif parts[0] == "fn":
            parsed["fns"].append({"name": parts[1], "start": int(parts[2]), "end": int(parts[3])})
        elif parts[0] == "cmd":
            parsed["cmds"].append({"line": int(parts[1]), "name": parts[2]})
    assert parsed["stmts"], f"{path.name} 一条顶层语句都没解析出来"
    return parsed


def _ps_function_sources(tmp_path: Path, names: tuple[str, ...]) -> dict[str, str]:
    """按 PowerShell 解析器给出的行范围切片取函数源码（不靠正则配平花括号）。"""
    ast = _ps_ast(VERIFY_SCRIPT, tmp_path)
    lines = VERIFY_SCRIPT.read_text(encoding="utf-8-sig").splitlines()
    sources: dict[str, str] = {}
    for name in names:
        found = [fn for fn in ast["fns"] if fn["name"] == name]
        assert found, f"scripts/verify_installer.ps1 里找不到函数 {name}"
        fn = found[0]
        sources[name] = "\n".join(lines[fn["start"] - 1: fn["end"]])
    return sources


def _ps_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _run_ps(tmp_path: Path, body: str, name: str,
            env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """跑一段真 PowerShell（里面是被抽出来的产品函数）。

    必须写 **UTF-8 BOM**：PS 5.1 把无 BOM 的 .ps1 按 ANSI 读，脚本里的中文拒绝语会变
    乱码，断言就变成在测编码而不是测行为。

    ``env`` 默认继承本进程；门禁用例走 ``_build_env``，否则 runner 自带的 CI=true 会
    混进来（那会把"本地实验照旧放行"这条测成必红，反过来也测不出门禁）。
    """
    script = tmp_path / name
    script.write_text(body, encoding="utf-8-sig")
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True, text=True, timeout=180, env=env,
    )


def _rows(output: str, tag: str) -> list[list[str]]:
    return [
        line.split("\t")[1:]
        for line in output.splitlines()
        if line.startswith(tag + "\t")
    ]


def _declared_app_ids() -> set[str]:
    return {
        match.lower()
        for match in re.findall(r"AppId = '([0-9A-Fa-f-]{36})'",
                                VERIFY_SCRIPT.read_text(encoding="utf-8"))
    }


@pytest.fixture()
def sandbox_run_key():
    """测试自己的沙箱注册表键（自建自删）：快照/还原在这里真跑，真实 HKCU 一律不碰。"""
    if sys.platform != "win32" or POWERSHELL is None:
        pytest.skip("需要 Windows PowerShell 才能建沙箱注册表键")
    key = SANDBOX_KEY_ROOT + "\\probe-" + uuid.uuid4().hex[:10]
    created = subprocess.run(
        [POWERSHELL, "-NoProfile", "-Command",
         f"New-Item -Path {_ps_string(key)} -Force | Out-Null"],
        capture_output=True, text=True, timeout=120,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    try:
        yield key
    finally:
        assert key.startswith(SANDBOX_KEY_ROOT + "\\"), key
        subprocess.run(
            [POWERSHELL, "-NoProfile", "-Command",
             f"Remove-Item -LiteralPath {_ps_string(key)} -Recurse -Force -ErrorAction SilentlyContinue;"
             f" Remove-Item -LiteralPath {_ps_string(SANDBOX_KEY_ROOT)} -Force -ErrorAction SilentlyContinue"],
            capture_output=True, text=True, timeout=120,
        )


@windows_only
def test_precheck_runs_before_any_install_or_delete(tmp_path):
    """预检是脚本第一个"动起来"的动作，且在任何安装/删除之前（P2-11）。"""
    ast = _ps_ast(VERIFY_SCRIPT, tmp_path)
    calls = [stmt for stmt in ast["stmts"] if PRECHECK_FN in stmt["commands"]]
    assert calls, f"验收脚本没有调用预检 {PRECHECK_FN}：真实安装会被沙箱验收破坏"
    call = calls[0]

    # (a) 预检之前只许"读身份"：顶层语句里除了函数定义，只能有 Split-Path 这类
    #     纯计算命令。任何建目录/写文件/起进程都会在这里现形。
    allowed_before = {"Split-Path"}
    for stmt in ast["stmts"]:
        if stmt["index"] >= call["index"]:
            break
        if stmt["kind"] == "function":
            continue
        offenders = [name for name in stmt["commands"] if name not in allowed_before]
        assert not offenders, (
            f"第 {stmt['index']} 条顶层语句（第 {stmt['line']} 行）在预检之前就执行了 "
            f"{offenders}：预检必须先跑"
        )

    # (b) 任何安装/删除命令都必须在它之后
    destructive = [cmd for cmd in ast["cmds"] if cmd["name"] in DESTRUCTIVE_COMMANDS]
    assert destructive, "脚本里找不到安装/删除类命令，这条判据失去意义"
    first_action = min(cmd["line"] for cmd in destructive)
    assert call["line"] < first_action, (
        f"预检在第 {call['line']} 行，而第 {first_action} 行就已经有安装/删除动作了"
    )

    # (c) 行号位置（往后挪就会红）
    assert call["line"] <= PRECHECK_MAX_LINE, (
        f"预检跑到第 {call['line']} 行（上限 {PRECHECK_MAX_LINE}）："
        "它离「先看这台机器有没有真装过」越来越远"
    )

    # (d) 函数定义先于调用
    definition = next(fn for fn in ast["fns"] if fn["name"] == PRECHECK_FN)
    assert definition["start"] < call["line"], "预检被调用时函数还没定义（PowerShell 是顺序执行）"


@windows_only
def test_precheck_never_cleans_up_after_itself(tmp_path):
    """预检自己不许动任何东西：发现真实安装是**拒绝运行**，不是"顺手清理掉"。"""
    ast = _ps_ast(VERIFY_SCRIPT, tmp_path)
    definition = next(fn for fn in ast["fns"] if fn["name"] == PRECHECK_FN)
    inner = [
        cmd for cmd in ast["cmds"]
        if definition["start"] <= cmd["line"] <= definition["end"]
        and cmd["name"] in DESTRUCTIVE_COMMANDS
    ]
    assert not inner, f"{PRECHECK_FN} 里出现了会动东西的命令: {inner}"


@windows_only
def test_precheck_refuses_only_on_uninstall_registration(tmp_path):
    """判据面：卸载登记仍 hard-refuse；自启值只快照、不再参与拒绝（2026-10-31 裁决）。

    为什么分开：卸载登记被沙箱安装覆盖成指向沙箱 `unins000.exe` 的版本、再被沙箱卸载
    整个删掉，那两步撤不回未知的原值；而 Run 里的自启值原值是**读得出来**的，所以走
    "快照 + 还原"。把 Run 值也算进拒绝面会让真在用的机器（本机就有指向 `D:\\dsh-pet`
    的那一条）永远跑不了验收，而这一步是构建阶段必须跑的。
    """
    body = _ps_function_sources(tmp_path, (PRECHECK_FN,))[PRECHECK_FN]
    assert "Uninstall" in body and "_is1" in body, (
        "预检必须查 per-user 卸载登记 {AppId}_is1（沙箱安装会覆盖它、卸载会删掉它）"
    )
    assert "autostart" not in body.lower(), (
        "HKCU Run 的自启值不再参与拒绝：它走快照 + 还原（拒绝会让真在用的机器跑不了验收）"
    )
    assert SNAPSHOT_FN not in body, (
        "预检自己不许顺手读 Run：那是快照那一步的职责，两件事分开才好各自守"
    )
    text = VERIFY_SCRIPT.read_text(encoding="utf-8")
    assert RUN_KEY_PS in text, "快照必须读 HKCU Run 的真身"
    assert "Test-Path -LiteralPath $REAL_DEPLOYMENT" in text, (
        "用户真实部署目录存在时必须提示，并共用在 Assert-InsideWork 里那条常量"
    )
    assert "$REAL_DEPLOYMENT = 'D:\\dsh-pet'" in text, "真实部署目录只该有一份常量"
    # 给用户的原话：拒绝运行必须说明"会破坏它、请先人工处理"
    assert "你的机器上真的装过这个包，验收会破坏它，请先人工处理。" in text, (
        "拒绝运行时必须直说会破坏什么、要人工处理"
    )


@windows_only
def test_run_snapshot_is_taken_and_written_before_any_install(tmp_path):
    """自启值放行的前提是**快照先落地**：读 → 写沙箱文件，都在第一个安装动作之前。"""
    ast = _ps_ast(VERIFY_SCRIPT, tmp_path)
    calls = {
        name: [cmd["line"] for cmd in ast["cmds"] if cmd["name"] == name]
        for name in (PRECHECK_FN, SNAPSHOT_FN, SAVE_SNAPSHOT_FN)
    }
    assert calls[SNAPSHOT_FN], f"验收脚本没有调用 {SNAPSHOT_FN}：Run 值放行却没有快照"
    assert calls[SAVE_SNAPSHOT_FN], f"验收脚本没有调用 {SAVE_SNAPSHOT_FN}：快照没落盘"
    installs = [
        cmd["line"] for cmd in ast["cmds"]
        if cmd["name"] in {"Start-Process", "Invoke-SetupExe", "Invoke-UninstallExe"}
    ]
    assert installs, "脚本里找不到安装/卸载动作，这条判据失去意义"
    first_install = min(installs)
    assert min(calls[PRECHECK_FN]) < min(calls[SNAPSHOT_FN]), "预检必须排在快照之前"
    assert min(calls[SNAPSHOT_FN]) < first_install, (
        f"第 {min(calls[SNAPSHOT_FN])} 行才读数，而第 {first_install} 行已经在调用安装器"
    )
    assert min(calls[SAVE_SNAPSHOT_FN]) < first_install, (
        f"第 {min(calls[SAVE_SNAPSHOT_FN])} 行才落盘快照，而第 {first_install} 行已经在调安装器"
    )
    # 定义必须先于调用（PowerShell 顺序执行），否则真跑起来是 "not recognized"
    for name in (SNAPSHOT_FN, SAVE_SNAPSHOT_FN, READ_SNAPSHOT_FN, RESTORE_FN):
        definition = next((fn for fn in ast["fns"] if fn["name"] == name), None)
        assert definition is not None, f"验收脚本里没有函数 {name}"
        if name in (SNAPSHOT_FN, SAVE_SNAPSHOT_FN):
            assert definition["start"] < min(calls[name]), f"{name} 被调用时还没定义"
    # 快照文件必须在沙箱工作目录里（不是随手写在当前目录或用户家里）
    text = VERIFY_SCRIPT.read_text(encoding="utf-8")
    assert re.search(r"Join-Path \$work '" + RUN_SNAPSHOT_PATH_KEY, text), (
        f"快照文件必须落在 $work 下面（名字含 {RUN_SNAPSHOT_PATH_KEY}）"
    )


def test_run_restore_failure_is_fail_loud_after_the_report():
    """还原失败不许静默：报告先落盘（留证据），然后非零退出并指名怎么人工复原。"""
    lines = VERIFY_SCRIPT.read_text(encoding="utf-8").splitlines()
    report_calls = [index for index, line in enumerate(lines, 1) if line.strip() == "Save-Report"]
    assert report_calls, "finally 里必须仍然写报告：还原失败也要留下证据"
    loud = [
        index for index, line in enumerate(lines, 1)
        if RUN_RESTORE_FAILURE_THROW in line
    ]
    assert loud, f"找不到还原失败的 fail-loud 出口（{RUN_RESTORE_FAILURE_THROW}）"
    assert min(loud) > max(report_calls), (
        "fail-loud 必须排在 Save-Report 之后：报告先落盘，再非零退出"
    )


@windows_only
def test_verify_script_app_ids_match_the_build_script():
    """预检里的四个 AppId 必须与构建脚本算出来的**逐条相等**（副本由机器守）。"""
    declared = {
        match.lower()
        for match in re.findall(r"AppId = '([0-9A-Fa-f-]{36})'",
                                VERIFY_SCRIPT.read_text(encoding="utf-8"))
    }
    computed = set()
    for variant in VARIANTS:
        args = _installer_command(variant)["installer-args"]
        match = re.search(r"/DMyAppId=\{\{([0-9A-Fa-f-]{36})\}", args)
        assert match is not None, args
        computed.add(match.group(1).lower())
    assert len(declared) == len(VARIANTS), f"预检声明了 {len(declared)} 个 AppId: {declared}"
    assert declared == computed, (
        "验收脚本的 AppId 与 build_onedir.ps1 的 $variants 漂移了："
        f"declared={sorted(declared)} computed={sorted(computed)}"
    )


# ------------------------------------------------- 契约 5b：卸载登记仍拒绝（正对照）
def _foreign_uninstall_app_id() -> str | None:
    """本机**已经存在**的第三方 Inno 登记 `{GUID}_is1` 里的 GUID（只读，不新建）。"""
    script = (
        "$root = 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall';"
        "if (Test-Path -LiteralPath $root) {"
        " Get-ChildItem -LiteralPath $root -ErrorAction Stop |"
        " Where-Object { $_.PSChildName -match '^\\{[0-9A-Fa-f-]{36}\\}_is1$' } |"
        " ForEach-Object { $_.PSChildName }"
        "}"
    )
    result = subprocess.run([POWERSHELL, "-NoProfile", "-Command", script],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    ours = _declared_app_ids()
    for child in result.stdout.split():
        guid = child[1:child.index("}")]
        if guid.lower() not in ours:
            return guid
    return None


@windows_only
def test_precheck_still_refuses_an_existing_uninstall_registration(tmp_path):
    """正对照：把本机已存在的第三方 `_is1` 登记当假 AppId 喂进预检，必须拒绝并指名。

    只读借用：这条登记是别的产品（本机实测 `EDIFIER TempoHub`）装的，测试不新建、不改
    任何注册表条目，只借用它的键名走一遍 `Assert-NoRealInstallation` 的 AppId 分支——
    本产品的四个 AppId 在这台机器上根本不存在，没有真登记可用。
    """
    app_id = _foreign_uninstall_app_id()
    if app_id is None:
        pytest.skip("本机没有可借用的第三方 _is1 登记（需要一台装过别的 Inno 包的机器）")
    sources = _ps_function_sources(tmp_path, (PRECHECK_FN,))
    body = (
        "$ErrorActionPreference = 'Stop'\n"
        "$REAL_DEPLOYMENT = " + _ps_string(str(tmp_path / "no-real-deployment")) + "\n"
        "$variants = @{ 'fake-a' = @{ Name = 'dsh-pet-standalone-fake-a'; AppId = "
        + _ps_string(app_id) + " } }\n"
        + sources[PRECHECK_FN] + "\n"
        + "try { Assert-NoRealInstallation; 'NOT-REFUSED' }\n"
        + "catch { \"REFUSED`t$($_.Exception.Message)\" }\n"
        + "'DONE'\n"
    )
    result = _run_ps(tmp_path, body, "precheck-refuse-probe.ps1")
    combined = result.stdout + result.stderr
    assert "DONE" in combined, combined
    assert "NOT-REFUSED" not in combined, f"预检放过了已存在的卸载登记: {combined}"
    assert "REFUSED" in combined, combined
    assert app_id in combined, f"拒绝必须指名它查到的那个键（{app_id}）: {combined}"


# ------------------------------------------------- 契约 5c：Run 值快照 -> 还原（沙箱）
def test_run_snapshot_covers_all_four_product_values_with_data_and_kind(
        tmp_path, sandbox_run_key):
    """四个值名一个不漏，且记下**数据与类型**（旧实现只管当前变体那一条、只记数据）。"""
    names = [VARIANTS[variant] for variant in sorted(VARIANTS)]
    sources = _ps_function_sources(tmp_path, (SNAPSHOT_FN,))
    body = (
        "$ErrorActionPreference = 'Stop'\n"
        "$RUN_KEY_PATH = " + _ps_string(sandbox_run_key) + "\n"
        + sources[SNAPSHOT_FN] + "\n"
        + "$names = @(" + ", ".join(_ps_string(name) for name in names) + ")\n"
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[0] -Value 'plain-data'\n"
        + "New-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[1]"
        + " -Value '%TEMP%\\x.exe' -PropertyType ExpandString -Force | Out-Null\n"
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name 'unrelated-value' -Value 'keep-me'\n"
        + "foreach ($entry in @(Get-ProductRunSnapshot -Names $names)) {\n"
        + "    \"entry`t$($entry.Name)`t$($entry.Exists)`t$($entry.Kind)`t$($entry.Data)\"\n"
        + "}\n"
        + "'DONE'\n"
    )
    result = _run_ps(tmp_path, body, "snapshot-probe.ps1")
    assert "DONE" in (result.stdout + result.stderr), result.stdout + result.stderr
    rows = _rows(result.stdout, "entry")
    assert [row[0] for row in rows] == names, f"快照漏了变体: {rows}"
    assert rows[0][1:] == ["True", "String", "plain-data"], rows[0]
    assert rows[1][1:] == ["True", "ExpandString", "%TEMP%\\x.exe"], rows[1]
    assert rows[2][1:] == ["False", "", ""], rows[2]
    assert rows[3][1:] == ["False", "", ""], rows[3]
    assert all("unrelated-value" not in row[0] for row in rows), "快照只该管本产品的四个值名"


def test_run_restore_puts_back_data_kind_and_presence(tmp_path, sandbox_run_key):
    """快照 -> 改动 -> 还原 -> 一致（真注册表，沙箱键里跑）。"""
    names = [VARIANTS[variant] for variant in sorted(VARIANTS)]
    sources = _ps_function_sources(
        tmp_path, (SNAPSHOT_FN, SAVE_SNAPSHOT_FN, READ_SNAPSHOT_FN, RESTORE_FN))
    snap_file = tmp_path / "run-before.json"
    body = (
        "$ErrorActionPreference = 'Stop'\n"
        "$RUN_KEY_PATH = " + _ps_string(sandbox_run_key) + "\n"
        + "$names = @(" + ", ".join(_ps_string(name) for name in names) + ")\n"
        + "".join(sources[name] + "\n" for name in
                  (SNAPSHOT_FN, SAVE_SNAPSHOT_FN, READ_SNAPSHOT_FN, RESTORE_FN))
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[0] -Value 'plain-data'\n"
        + "New-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[1]"
        + " -Value '%TEMP%\\x.exe' -PropertyType ExpandString -Force | Out-Null\n"
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name 'unrelated-value' -Value 'keep-me'\n"
        + "$snapFile = " + _ps_string(str(snap_file)) + "\n"
        + "Save-RunSnapshot -Entries @(Get-ProductRunSnapshot -Names $names) -Path $snapFile\n"
        # 模拟安装器 + --uninstall-cleanup 会干的事：改数据、连类型一起换掉、新写一条、
        # 顺手改一个与本产品无关的值（还原不许碰它）
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[0] -Value 'sandbox-data'\n"
        + "Remove-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[1]\n"
        + "New-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[1]"
        + " -Value 7 -PropertyType DWord -Force | Out-Null\n"
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name $names[2] -Value 'sneaked-in'\n"
        + "Set-ItemProperty -LiteralPath $RUN_KEY_PATH -Name 'unrelated-value'"
        + " -Value 'touched-by-installer'\n"
        + "foreach ($row in @(Restore-ProductRunValues -Snapshot @(Read-RunSnapshot -Path $snapFile))) {\n"
        + "    \"row`t$($row.Path)`t$($row.State)`t$($row.Detail)\"\n"
        + "}\n"
        + "foreach ($entry in @(Get-ProductRunSnapshot -Names $names)) {\n"
        + "    \"after`t$($entry.Name)`t$($entry.Exists)`t$($entry.Kind)`t$($entry.Data)\"\n"
        + "}\n"
        + "\"unrelated`t\" + [string](Get-ItemProperty -LiteralPath $RUN_KEY_PATH"
        + " -Name 'unrelated-value').'unrelated-value'\n"
        + "'DONE'\n"
    )
    result = _run_ps(tmp_path, body, "restore-roundtrip-probe.ps1")
    combined = result.stdout + result.stderr
    assert "DONE" in combined, combined
    assert result.returncode == 0, combined

    rows = _rows(result.stdout, "row")
    assert [row[0] for row in rows] == names, f"还原没有逐项处理四个值: {rows}"
    assert [row[1] for row in rows] == ["restored", "restored", "restored", "unchanged"], rows

    after = _rows(result.stdout, "after")
    assert [row[0] for row in after] == names, after
    assert after[0][1:] == ["True", "String", "plain-data"], after[0]
    assert after[1][1:] == ["True", "ExpandString", "%TEMP%\\x.exe"], (
        f"类型没还原（REG_EXPAND_SZ 变回 REG_SZ 也会让自启项行为变）: {after[1]}")
    assert after[2][1:] == ["False", "", ""], f"安装器新写的值没被删掉: {after[2]}"
    assert after[3][1:] == ["False", "", ""], after[3]
    unrelated = _rows(result.stdout, "unrelated")
    assert unrelated and unrelated[0][0] == "touched-by-installer", (
        "还原只许动本产品的四个值名，与本产品无关的值一个字节都不许碰")
    assert snap_file.is_file(), "快照必须落成文件（它同时是人工复原的唯一依据）"


def test_run_restore_that_cannot_write_back_fails_loudly(tmp_path, sandbox_run_key):
    """还原不回去必须抛（非零退出），不许静默留在改动过的状态上。"""
    sources = _ps_function_sources(tmp_path, (SNAPSHOT_FN, RESTORE_FN))
    body = (
        "$ErrorActionPreference = 'Stop'\n"
        "$RUN_KEY_PATH = " + _ps_string(sandbox_run_key) + "\n"
        + "".join(sources[name] + "\n" for name in (SNAPSHOT_FN, RESTORE_FN))
        + "$snap = @([pscustomobject]@{ Name = 'dsh-pet-standalone-webm-chat';\n"
        + "    Exists = $true; Data = 'x'; Kind = 'NoSuchRegistryKind' })\n"
        + "try {\n"
        + "    Restore-ProductRunValues -Snapshot $snap | Out-Null\n"
        + "    'NO-THROW'\n"
        + "} catch {\n"
        + "    \"THREW`t$($_.Exception.Message)\"\n"
        + "}\n"
        + "'DONE'\n"
    )
    result = _run_ps(tmp_path, body, "restore-failloud-probe.ps1")
    combined = result.stdout + result.stderr
    assert "DONE" in combined, combined
    assert "NO-THROW" not in combined, f"写不回去也算还原成功: {combined}"
    assert "THREW" in combined, combined
    assert "cannot restore" in combined, f"失败文案必须直说还原不了: {combined}"
    assert "dsh-pet-standalone-webm-chat" in combined, (
        f"必须指名是哪个值没还原回去: {combined}")


# --------------------------------------------------------------------- 契约 6
# 程序文件的判据是**内容等价**（2026-10-31 真实旧版升级验收被过严断言拦下后改的）：
# 旧判据"安装器日志里 Successfully installed the file 的行数 == payload 文件数"两个方向都
# 不成立 —— 那行只数安装器**决定写**的文件，磁盘上多出来的旧版文件它一个都看不见（4.4.0 ->
# 4.5.0 实测日志 26775 行正好等于 4.5.0 payload 文件数，安装目录却多出 156 个 4.4.0 残留），
# 而"安装器逐个重写了每个文件"本身也不是 payload 的保证。改成"安装目录必须与 payload 树
# 逐文件 sha256 一致，且不许有 payload 之外的残留（允许项只有用户角色包与卸载器）"——
# 这是收紧，不是放宽。
PAYLOAD_FNS = ("Get-FileSha256", "Get-TreeManifest", "Compare-TreeToPayload")


def test_both_install_steps_are_judged_by_content_not_by_log_line_count():
    """两步都走内容等价判据；旧判据（日志行数 == payload）必须消失。"""
    text = VERIFY_SCRIPT.read_text(encoding="utf-8")
    assert "function Compare-TreeToPayload" in text, "验收脚本缺少逐文件内容比对"
    assert text.count("Compare-TreeToPayload -Target $installDir") == 2, (
        "1-fresh 与 2-upgrade 都必须把安装目录与 payload 逐字节比")
    assert "-ne $expectedOwned" not in text, "旧的『日志行数 == payload 文件数』判据必须删掉"
    assert "the upgrade log claims" not in text, "旧判据的报错文案还在"
    # 信息栏保留，且口径必须写进报告（否则下一个人会以为 installer-wrote 还是从条件）
    assert "installer-wrote=$writtenByInstaller" in text
    assert "mtime-changed=$($rewritten.Count)" in text
    assert "counts only the files the installer chose to write" in text, (
        "报告里必须写明 installer-wrote 只统计安装器写过的文件、不是从条件")
    assert "not a pass condition" in text
    # 两步都要先证明"手上这个包就是本地 payload 打出来的"：拿别的版本的树硬比等于用错的清单判红
    assert "Test-SameFileBytes -Left $SetupExe -Right $localSetupExe" in text, (
        "1-fresh 必须先证明 -SetupExe 就是这个 payload 树打出来的那一个包")
    assert "Test-SameFileBytes -Left $upgradeExe -Right $localSetupExe" in text, (
        "2-upgrade 必须先证明 -UpgradeSetupExe 就是这个 payload 树打出来的那一个包")
    assert "[string]$PayloadTree" in text, "payload 树必须能显式指定（别处的包也要能验收）"


@windows_only
def test_payload_comparison_flags_sha_drift_and_old_leftovers(tmp_path):
    """同字节数的不同内容、缺文件、旧版残留都要判红，两类允许项（角色包/卸载器）不误判。"""
    sources = _ps_function_sources(tmp_path, PAYLOAD_FNS)
    payload = tmp_path / "payload"
    target = tmp_path / "target"

    def put(root: Path, rel: str, data: bytes) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    put(payload, "same.txt", b"\x01\x02\x03")
    put(payload, "Dir/A.txt", b"\x04\x05\x06")
    put(payload, "_internal/keep.dll", b"\x07\x08\x09")
    put(target, "same.txt", b"\x01\x02\x03")
    # Windows 的文件系统不分大小写：payload 的 Dir/A.txt 与安装目录的 dir/a.txt 是同一个文件，
    # 不许判成"缺一个 + 多一个"
    put(target, "dir/a.txt", b"\x04\x05\x06")
    put(target, "_internal/keep.dll", b"\x07\x08\x09")
    put(target, "characters/mine/1.0.0/f.webp", b"\x0b")   # 用户装的角色包：允许
    put(target, "unins000.exe", b"\x0c")                   # 卸载器自身：允许
    put(target, "unins000.dat", b"\x0d")

    body = (
        "$ErrorActionPreference = 'Stop'\n"
        + "".join(sources[name] + "\n" for name in PAYLOAD_FNS)
        + "$manifest = @(Get-TreeManifest -Tree " + _ps_string(str(payload)) + " -Hash)\n"
        + "function Show($tag, $cmp) {\n"
        + "    \"$tag`tchecked=$($cmp.Examined)`tmissing=$($cmp.Missing.Count)"
        + "`tmismatched=$($cmp.Mismatched.Count)`textra=$($cmp.Extra.Count)\"\n"
        + "}\n"
        + "Show 'clean' (Compare-TreeToPayload -Target " + _ps_string(str(target))
        + " -Payload $manifest)\n"
        + "[System.IO.File]::WriteAllBytes(" + _ps_string(str(target / "same.txt"))
        + ", [byte[]](1,2,99))\n"
        + "Remove-Item -LiteralPath " + _ps_string(str(target / "_internal" / "keep.dll")) + " -Force\n"
        + "[System.IO.File]::WriteAllBytes("
        + _ps_string(str(target / "_internal" / "stale.cp311-win_amd64.pyd")) + ", [byte[]](20,21))\n"
        + "[System.IO.File]::WriteAllBytes(" + _ps_string(str(target / "python311.dll"))
        + ", [byte[]](22,23))\n"
        + "Show 'defects' (Compare-TreeToPayload -Target " + _ps_string(str(target))
        + " -Payload $manifest)\n"
        + "'DONE'\n"
    )
    result = _run_ps(tmp_path, body, "payload-compare-probe.ps1")
    combined = result.stdout + result.stderr
    assert "DONE" in combined, combined
    clean = _rows(result.stdout, "clean")
    assert clean and clean[0] == ["checked=3", "missing=0", "mismatched=0", "extra=0"], clean
    defects = _rows(result.stdout, "defects")
    assert defects and defects[0] == [
        "checked=2", "missing=1", "mismatched=1", "extra=2",
    ], f"内容不同的同名文件/缺文件/旧版残留必须分门别类报出来: {defects}"


# ------------------------------------ 契约 7：升级前清程序文件区，但绝不碰用户素材
# 见模块 docstring 第 7 条。判的是**段落内容**，不是注释措辞：注释只负责解释，门在
# `[InstallDelete]` 必须有一条 `filesandordirs` 指向 `{app}\_internal`，且任何删除段
# （`[InstallDelete]` / `[UninstallDelete]`）都不许出现指向 `{app}\characters` 或整个
# `{app}` 根的条目。`characters` 是角色包的写根（`pack_runtime.characters_root` 的契约
# 是"素材装到程序目录"），删掉等于把用户自己装的素材库清空。
DELETED_SECTIONS = ("InstallDelete", "UninstallDelete")
PROGRAM_AREA = "{app}\\_internal"


def _iss_sections(text: str) -> dict[str, list[str]]:
    """按段落切分 `.iss`（`;` 注释行与空行丢掉，段落名不带方括号）。

    `[Code]` 里的 Pascal 常量（`ExpandConstant('{app}\\...')`）不会被当成删除条目：
    判据只看 `[InstallDelete]` / `[UninstallDelete]` 两个段里的 `Name:` 参数。
    """
    sections: dict[str, list[str]] = {}
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        if current:
            sections[current].append(line)
    return sections


def _iss_entry_fields(line: str) -> dict[str, str]:
    """`Type: filesandordirs; Name: "{app}\\_internal"` -> {'type': ..., 'name': ...}。

    只在 `;` 后面紧跟 `参数名:` 处切分，避免切坏带分号的取值。
    """
    fields: dict[str, str] = {}
    for chunk in re.split(r";(?=\s*[A-Za-z]+:)", line):
        key, sep, value = chunk.partition(":")
        if sep:
            fields[key.strip().lower()] = value.strip()
    return fields


def _normalize_iss_path(value: str) -> str:
    path = value.strip().strip('"').replace("/", "\\").lower()
    return re.sub(r"\\{2,}", r"\\", path)


def _deletes_the_character_root(value: str) -> bool:
    """这条删除条目会不会把用户的 `characters\\` 一起带走。

    判两种形态：`characters` 作为路径**整段**出现（含 `characters\\*` / `characters*`），
    以及整根删除 `{app}`（那等于连 `characters` 一起删）。刻意不判 `char*` 这类通配
    前缀：`.iss` 里没有这种写法，判它反而会把正当的 `{app}\\characters.txt` 误报。
    """
    path = _normalize_iss_path(value)
    if path in ("{app}", "{app}\\", "{app}\\*", "{app}\\*.*"):
        return True
    return re.search(r"(^|\\)characters($|\\|\*)", path) is not None


def test_install_delete_clears_the_program_file_area():
    """升级时要先删 `_internal`：Inno 的覆盖语义不删旧版多出来的文件。"""
    sections = _iss_sections(ISS.read_text(encoding="utf-8"))
    entries = sections.get("InstallDelete", [])
    assert entries, (
        "`packaging/dsh-pet.iss` 没有 [InstallDelete]：Inno 的 [Files] 只覆盖、不删旧文件，"
        "4.4.0 → 4.5.0 实测会残留 cp311 .pyd / 旧 ffmpeg DLL / 旧 dist-info"
    )
    fields = [_iss_entry_fields(line) for line in entries]
    targets = [_normalize_iss_path(item.get("name", "")) for item in fields]
    assert PROGRAM_AREA in targets, (
        f"[InstallDelete] 必须删 {PROGRAM_AREA}（程序文件区全在这里）; 实得 {targets}"
    )
    kinds = {item.get("type", "").strip().lower() for item, target in zip(fields, targets)
             if target == PROGRAM_AREA}
    assert "filesandordirs" in kinds, (
        f"{PROGRAM_AREA} 必须用 filesandordirs（只删 files 会留下旧目录骨架）; 实得 {kinds}"
    )


def test_no_delete_entry_ever_touches_the_user_character_pack_root():
    """任何删除段都不许碰 `{app}\\characters`：那里是用户自己装的素材包。"""
    sections = _iss_sections(ISS.read_text(encoding="utf-8"))
    assert "InstallDelete" in sections, "没有 [InstallDelete] 时这条判据是空转的"
    offenders = [
        (name, line)
        for name in DELETED_SECTIONS
        for line in sections.get(name, [])
        if _deletes_the_character_root(_iss_entry_fields(line).get("name", ""))
    ]
    assert not offenders, (
        "删除段里出现了会带走用户素材的条目（characters 是角色包的写根，不是程序文件区）: "
        f"{offenders}"
    )


@pytest.mark.parametrize("line, expected", [
    ('Type: filesandordirs; Name: "{app}\\characters"', True),
    ('Type: filesandordirs; Name: "{app}\\characters\\"', True),
    ('Type: files; Name: "{app}\\characters\\*"', True),
    ('Type: filesandordirs; Name: "{app}\\characters*"', True),
    ('Type: filesandordirs; Name: "{app}"', True),
    ('Type: filesandordirs; Name: "{app}\\*"', True),
    ('Type: filesandordirs; Name: "{app}\\_internal"', False),
    ('Type: filesandordirs; Name: "{app}\\characters.txt"', False),
    ('Type: filesandordirs; Name: "{app}\\characters2"', False),
])
def test_character_root_detector_is_alive(line, expected):
    """正/负对照：检测器真的会命中（否则上一条"没有 offenders"是自欺）。"""
    assert _deletes_the_character_root(_iss_entry_fields(line)["name"]) is expected, line


