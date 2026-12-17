[Setup]
AppId=io.github.liuxiazzz.peek.desktop
AppName=Peek
AppVersion=2.2.0
AppPublisher=liuxiaZzz
AppPublisherURL=https://github.com/liuxiaZzz/peek
DefaultDirName={localappdata}\Peek Desktop
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
UninstallDisplayIcon={app}\Peek.exe
SetupIconFile=..\..\peek.ico
OutputBaseFilename=Peek-Windows-x64
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#AppSource}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Peek"; Filename: "{app}\Peek.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\Peek"; Filename: "{app}\Peek.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\Peek.exe"; Description: "{cm:LaunchProgram,Peek}"; Flags: nowait postinstall skipifsilent
