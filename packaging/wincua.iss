; Built by build.ps1, which passes AppVersion, SourceDir and OutputDir.
[Setup]
AppId={{B0B7E0E5-5C0B-4B2E-9A53-6C1D0C6F7E21}
AppName=wincua
AppVersion={#AppVersion}
AppPublisher=wincua
DefaultDirName={localappdata}\Programs\wincua
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
OutputDir={#OutputDir}
OutputBaseFilename=wincua-setup-x64
SetupIconFile={#SourceDir}\wincua.ico
UninstallDisplayIcon={app}\wincua.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no

[Tasks]
Name: startup; Description: "Start wincua when I sign in to Windows"

[InstallDelete]
Type: filesandordirs; Name: "{app}\python"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{userprograms}\wincua"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m wincua.tray"; WorkingDir: "{app}"; IconFilename: "{app}\wincua.ico"
Name: "{userstartup}\wincua"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m wincua.tray --wait-tailscale 120"; WorkingDir: "{app}"; IconFilename: "{app}\wincua.ico"; Tasks: startup

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: "-m wincua.tray"; WorkingDir: "{app}"; Description: "Start wincua now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\python\pythonw.exe"; Parameters: "-m wincua.tray --quit --forget-logins"; RunOnceId: "quit"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\python"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\python\pythonw.exe')) then
    Exec(ExpandConstant('{app}\python\pythonw.exe'), '-m wincua.tray --quit', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;
