; Установщик «Автоотклик hh» (Inno Setup 6).
; Собирается автоматически в GitHub Actions; вручную: build.bat (если установлен Inno Setup).
; Файл должен быть в UTF-8 с BOM — иначе русский текст сломается.

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#define MyAppName "Автоотклик hh"
#define MyAppExe "HHAutoApply.exe"

[Setup]
AppId={{8F3C2A51-6B7E-4D2A-9C1E-5A7B3D9E4F21}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=vacatoond-art
VersionInfoVersion={#MyAppVersion}
DefaultDirName={localappdata}\Programs\HHAutoApply
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=HHAutoApply-Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#MyAppExe}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
AppMutex=HHAutoApplyMutex
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать значок на рабочем столе"; GroupDescription: "Дополнительно:"
Name: "autostart"; Description: "Запускать вместе с Windows (свёрнуто в трей)"; GroupDescription: "Дополнительно:"; Flags: unchecked

[InstallDelete]
; при обновлении убираем файлы старой версии, чтобы не смешивались
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\HHAutoApply\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"
Name: "{autoprograms}\Удалить {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "HHAutoApply"; ValueData: """{app}\{#MyAppExe}"" --tray"; Tasks: autostart; Flags: uninsdeletevalue
; значение автозапуска, включённое из самой программы, тоже убираем при удалении
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueName: "HHAutoApply"; Flags: uninsdeletevalue dontcreatekey

[Run]
Filename: "{app}\{#MyAppExe}"; Description: "Запустить {#MyAppName}"; Flags: nowait postinstall skipifsilent
; после автообновления из программы (тихая установка) запускаем её снова
Filename: "{app}\{#MyAppExe}"; Flags: nowait; Check: IsAutoUpdate

[Code]
function IsAutoUpdate(): Boolean;
begin
  Result := ExpandConstant('{param:autoupdate|0}') = '1';
end;

function BrowserFound(): Boolean;
begin
  Result :=
    FileExists(ExpandConstant('{commonpf32}\Microsoft\Edge\Application\msedge.exe')) or
    FileExists(ExpandConstant('{commonpf64}\Microsoft\Edge\Application\msedge.exe')) or
    FileExists(ExpandConstant('{commonpf32}\Google\Chrome\Application\chrome.exe')) or
    FileExists(ExpandConstant('{commonpf64}\Google\Chrome\Application\chrome.exe')) or
    FileExists(ExpandConstant('{localappdata}\Google\Chrome\Application\chrome.exe'));
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if (not WizardSilent()) and (not BrowserFound()) then
    Result := MsgBox('Не найден Microsoft Edge или Google Chrome.' + #13#10 +
      'Программе нужен один из них для работы с hh.' + #13#10#13#10 +
      'Установить всё равно? (браузер можно поставить позже)',
      mbConfirmation, MB_YESNO) = IDYES;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{userappdata}\HHAutoApply');
    if DirExists(DataDir) and (not UninstallSilent()) then
      if MsgBox('Удалить также настройки, историю откликов и сохранённый вход в hh?' + #13#10#13#10 +
          DataDir, mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;
