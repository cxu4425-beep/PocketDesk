; PocketDesk 隨身桌面 — Inno Setup 6 安裝程式 (每位使用者安裝，不需系統管理員)
; 由 packaging/build_exe.py 呼叫：ISCC /DAppVersion=2.4.1 /DSourceDir=..\dist\PocketDesk /DOutputDir=..\dist installer.iss
; 本檔需以 UTF-8 (含 BOM) 儲存，中文才不會亂碼

#ifndef AppVersion
  #define AppVersion "2.4.1"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\PocketDesk"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#define AppName "PocketDesk 隨身桌面"
#define AppExe "PocketDesk.exe"
#define RunKey "Software\Microsoft\Windows\CurrentVersion\Run"

[Setup]
AppId={{F8D87EB8-A1D7-43AE-A650-E2EB8EE49DB8}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=PocketDesk
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
DefaultDirName={localappdata}\Programs\PocketDesk
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename=PocketDesk-{#AppVersion}-setup
SetupIconFile=pocketdesk.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
#if FileExists(AddBackslash(CompilerPath) + "Languages\ChineseTraditional.isl")
Name: "zh"; MessagesFile: "compiler:Languages\ChineseTraditional.isl"
#endif

[CustomMessages]
DesktopIcon=建立桌面捷徑
AutoStart=開機時自動啟動 (在背景執行，顯示於系統匣)
OtherTasks=其他選項:
LaunchNow=立即啟動 {#AppName}
RemoveData=要一併刪除設定、配對資料與憑證嗎？%n%n選「否」會保留，重新安裝後手機不必重新配對。

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:OtherTasks}"; Flags: unchecked
Name: "autostart"; Description: "{cm:AutoStart}"; GroupDescription: "{cm:OtherTasks}"; Flags: unchecked

[InstallDelete]
; 升級時先清掉舊版的 PyInstaller 檔案，避免新舊 .pyd/.dll 與 *.dist-info 混在一起
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
; 格式與 pocketdesk/autostart.py 相同；程式內的「開機自動啟動」設定也寫同一個值
Root: HKCU; Subkey: "{#RunKey}"; ValueType: string; ValueName: "PocketDesk"; ValueData: """{app}\{#AppExe}"" --minimized"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchNow}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\bin"

[Code]
procedure KillApp();
var
  Code: Integer;
begin
  { 托盤程式不會回應關閉訊息，直接結束行程 }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM {#AppExe}', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Sleep(500);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  KillApp();
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    { 使用者確認解除安裝之後才結束程式 (按「否」不該中斷正在進行的遠端連線) }
    KillApp();
    { 程式自己設定的開機啟動也要清掉 }
    RegDeleteValue(HKEY_CURRENT_USER, '{#RunKey}', 'PocketDesk');
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    if (not UninstallSilent) and
       (MsgBox(CustomMessage('RemoveData'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
    begin
      DelTree(ExpandConstant('{userappdata}\PocketDesk'), True, True, True);
      DelTree(ExpandConstant('{localappdata}\PocketDesk'), True, True, True);
    end;
  end;
end;
