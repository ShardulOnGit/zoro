; Zoro installer script (Inno Setup 6).
; Builds a per-user installer from the staged dist/ folder produced by
; installer/build_dist.ps1. Run with ISCC.exe installer\zoro.iss
;
; Signing-ready: set the [Code] section's sign tool or use Inno's built-in
; signtool hook (SignTool parameter on ISCC) once a certificate is chosen.

#define MyAppName "Zoro"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "Shardul Kolekar"
#define MyAppURL "https://github.com/ShardulKolekar/zoro"
#define MyAppExeName "zoro-launcher.exe"

[Setup]
; Per-user install (no admin required); AppId is stable across upgrades.
AppId={{8F2C4D61-7B3A-4E58-9C21-0A1B2C3D4E5F}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\Zoro
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\dist\installer
OutputBaseFilename=zoro-{#MyAppVersion}-win-x64-setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
UninstallDisplayIcon={app}\zoro.exe
UninstallDisplayName={#MyAppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "autostart"; Description: "Start {#MyAppName} when I log in"; GroupDescription: "Startup:"

[Files]
; Staged by installer/build_dist.ps1 into dist\staged\
Source: "..\dist\staged\zoro.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\staged\zoro-launcher.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\staged\brain\*"; DestDir: "{app}\brain"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\PRIVACY.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\THIRD_PARTY_NOTICES.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"

[Registry]
; The launcher itself manages the "Zoro" Run value (autostart toggle in its
; tray menu); the installer task simply pre-sets it so a fresh install can
; opt in during setup.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Zoro"; ValueData: """{app}\{#MyAppExeName}"""; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Start {#MyAppName} now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; Stop the supervised processes before removing files.
Filename: "taskkill"; Parameters: "/F /IM zoro-launcher.exe"; Flags: runhidden; RunOnceId: "ZoroKillLauncher"
Filename: "taskkill"; Parameters: "/F /IM zoro.exe"; Flags: runhidden; RunOnceId: "ZoroKillPet"
Filename: "taskkill"; Parameters: "/F /IM zoro-brain.exe"; Flags: runhidden; RunOnceId: "ZoroKillBrain"
