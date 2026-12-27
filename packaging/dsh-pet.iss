; -*- mode: ini -*-
; Generic dsh-pet-standalone onedir installer (Inno Setup 6.3+)
;
; 变体身份（短名 / exe 名 / onedir / AppId / 显示名）只有一份：scripts\build_onedir.ps1
; 的 $variants 表。推荐让构建脚本自己算命令并编译，别手抄：
;   powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm -Installer
;   powershell -ExecutionPolicy Bypass -File scripts\build_onedir.ps1 -Variant webm -PrintInstallerCommand
; 手写时（下面的默认值就是 webm-chat 那一组）：
;   ISCC.exe packaging\dsh-pet.iss
;
; 其他变体（命令行覆盖定义）：
;   ISCC.exe /DMyAppShortName=dsh-pet-standalone-webm `
;       /DMyAppExeName=dsh-pet-standalone-webm.exe `
;       /DMyAppDir=..\dist-onedir\dsh-pet-standalone-webm `
;       /DMyAppId={{ED2590E4-A968-4E8D-B7C4-75DFE012D0E9} `
;       /DMyAppDisplay="dsh-pet-standalone (WebM)" packaging\dsh-pet.iss
;
; 编译器版本：ArchitecturesAllowed=x64compatible 需要 Inno Setup 6.3 以上（7.x 亦可），
; 6.0-6.2 会报 unknown architecture。验收：scripts\verify_installer.ps1。
;
; Output: dist-onedir\<shortname>-setup.exe

#ifndef MyAppShortName
#define MyAppShortName "dsh-pet-standalone-webm-chat"
#endif
#ifndef MyAppExeName
#define MyAppExeName "dsh-pet-standalone-webm-chat.exe"
#endif
#ifndef MyAppDir
#define MyAppDir "..\dist-onedir\dsh-pet-standalone-webm-chat"
#endif
#ifndef MyAppId
; NOTE: value must include the double-brace escaping required by AppId ({{GUID})
#define MyAppId "{{3424d6cc-af3c-4383-8797-ab520b923aa6}"
#endif
#ifndef MyAppDisplay
#define MyAppDisplay "dsh-pet-standalone (WebM Chat)"
#endif
#ifndef MyAppVersion
; 默认值只是兜底（版本号以 pet/__init__.py 的 __version__ 为准，本文件不追版本号）；
; 正式构建由 scripts\build_onedir.ps1 读 __version__ 后注入
; /DMyAppVersion=<版本>（-Variant <变体> -Installer）；CI 同样只传
; -Variant/-Installer，不自己拼 /D 参数表。
#define MyAppVersion "4.3.0"
#endif

[Setup]
AppId={#MyAppId}
AppName={#MyAppDisplay}
AppVersion={#MyAppVersion}
AppPublisher=merzlin
; 安装包图标（待机封面帧生成，scripts/make_icon.py）
SetupIconFile=..\assets\icon.ico
; Per-user install, no admin needed; user may pick any drive in the wizard
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\{#MyAppShortName}
DisableProgramGroupPage=yes
OutputDir=..\dist-onedir
OutputBaseFilename={#MyAppShortName}-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 在线更新会以静默方式覆盖现有 onedir；由 Inno 负责关闭占用文件的旧进程。
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=no
UninstallDisplayName={#MyAppDisplay}

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

; --------------------------------------------- 升级前清程序文件区（不是用户数据区）
; 为什么必须有这一段（2026-10-31 真实旧版升级验收实测）：Inno 的 [Files] 是**覆盖**语义，
; 它只写新 payload 里有的文件，旧版本多出来的文件一个都不删。v4.4.0 -> 4.5.0 实测安装
; 目录比新 payload 多出 156 个文件，全在 _internal\ 下，三类：
;   · 旧 Python 3.11 的扩展：PIL\_imaging*.cp311-win_amd64.pyd、
;     aiohttp\_http_{parser,writer}.cp311-*.pyd 等——本版随包的是 python313.dll（实测
;     payload 里的扩展全是 cp313），3.11 的二进制是死代码，但只要还留在 _internal\ 里
;     就仍是 import 的候选；
;   · 旧 FFmpeg 的 PySide6\avcodec-*.dll / avformat-*.dll / avutil-*.dll，以及
;     api-ms-win-*.dll 这类系统 API 转发 DLL；
;   · 61 个旧 *.dist-info 目录——同一个 _internal\ 下两份元数据，
;     importlib.metadata.version() 看到哪一份看枚举顺序。
; 所以升级时先删程序文件区，再让 [Files] 铺新文件。[InstallDelete] 由 Inno 在复制文件
; **之前**处理，落点正好。
;
; 只删 {app}\_internal：应用的代码与第三方依赖全在那里；顶层 exe 由 [Files] 直接覆盖，
; 不必也不该另删（删了就没有 CloseApplications 之后可回退的完整程序树）。
; **绝不删 {app}\characters**：它是角色包的**写根**（pack_runtime.characters_root 的契约
; 是"素材装到程序目录"），用户自己装的素材包就躺在里面——删掉等于清空用户的素材库。
; 同理这一节不许改成 {app} 整根删除。守卫见 tests\test_installer_variants.py（契约 7）。
[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#MyAppDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppShortName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppShortName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppShortName}}"; Flags: nowait postinstall

; 注：这里刻意没有 [UninstallDelete]。
; 旧版有一条 `Type: filesandordirs; Name: "{app}\_MEI*"`，是按名字通配删除——
; `_MEI数字` 是 PyInstaller 的解包目录命名，安装目录里出现的同名目录并不保证是
; 本产品的（任何以本目录为工作目录启动的 onefile 程序都会在这里解包）。没有归属
; 证据就不删：本产品自己的 onefile 运行目录由 pet/runtime_cleanup.py 按归属标记
; 清理（见下方 [Code] 的卸载清理调用）。

[Code]
{ 卸载清理必须在删除 exe 之前跑：exe 一旦被删，清理实现就没了。
  usUninstall 是卸载流程里最早的步骤，此处的 Exec 先于文件删除。
  清理只删本产品 own 的东西（自启项 / Claude hooks / DSH 桥接插件），
  失败必须留痕：退出码写进卸载日志，交互式卸载还会弹一次提示。
  注：本 .iss 是 UTF-8 无 BOM（Inno 按 ANSI 读取），因此**字符串字面量只用 ASCII**，
  中文说明留在注释里；面向用户的详细结果由 Python 侧写进 uninstall-cleanup.log。}
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  CleanupExe: String;
  WorkDir: String;
  ResultCode: Integer;
begin
  if CurUninstallStep <> usUninstall then
    exit;
  CleanupExe := ExpandConstant('{app}\{#MyAppExeName}');
  if not FileExists(CleanupExe) then
  begin
    Log('dsh-pet uninstall cleanup skipped: executable not found: ' + CleanupExe);
    exit;
  end;
  { 工作目录先取系统临时目录：onefile 形态会用 --runtime-tmpdir 在当前目录解包，
    指到安装目录会在卸载过程中再造一个解包目录；TEMP 不可用时退回安装目录本身
    （它一定存在，因为 exe 就在那里）。}
  WorkDir := ExpandConstant('{%TEMP}');
  if (WorkDir = '') or (not DirExists(WorkDir)) then
    WorkDir := ExpandConstant('{app}');
  if Exec(CleanupExe, '--uninstall-cleanup', WorkDir,
          SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    if ResultCode = 0 then
      Log('dsh-pet uninstall cleanup finished (exit 0)')
    else
    begin
      Log('dsh-pet uninstall cleanup failed for some steps (exit '
        + IntToStr(ResultCode) + ')');
      SuppressibleMsgBox('dsh-pet uninstall cleanup did not fully succeed (exit code '
        + IntToStr(ResultCode) + '). Autostart, Claude hooks or the DSH bridge plugin'
        + ' may still be present; see uninstall-cleanup.log in the configuration'
        + ' directory for details.', mbError, MB_OK, IDOK);
    end;
  end
  else
  begin
    Log('dsh-pet uninstall cleanup could not start: ' + SysErrorMessage(ResultCode));
    SuppressibleMsgBox('Could not run the dsh-pet uninstall cleanup program: '
      + SysErrorMessage(ResultCode), mbError, MB_OK, IDOK);
  end;
end;
