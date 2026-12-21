; ============================================================================
;  Inno Setup 脚本：把 PyInstaller 打出来的文件夹做成一个可双击安装的 Setup.exe
;
;  使用步骤（本机只需做一次）：
;    1. 安装 Inno Setup 6：https://jrsoftware.org/isdl.php
;       （简体中文向导不用装语言包：项目根目录已带 ChineseSimplified.isl）
;    2. 先跑 build.bat 生成 dist\物流异常单查询\（里面有 物流异常单查询.exe 和 _internal）
;    3. 双击 build_setup.bat（会自动找 ISCC.exe 编译本脚本）
;       或者手动：用 Inno Setup Compiler 打开本文件 → Build → Compile
;    4. 产物在 dist\安装包\物流异常单查询_Setup_v1.23.0.exe
;
;  要发版更新时只改两处：MyAppVersion（版本号）+ 重新编译。
;  v1.23.0：失败自动补查一轮 + USPS 尾部冷却修复 + POD 订单独立分表（原三表保留）。
;  v1.22.0：GitHub Releases 自动更新（手动确认安装） + UI 右下角版本号/更新徽标。
;  v1.21.1 起安装目录附带 pod_extension\（Haloo POD 桥接插件 v1.8.0+ 及安装说明）。
; ============================================================================

#define MyAppName "物流异常单查询"
#define MyAppVersion "1.23.0"
#define MyAppPublisher "Order Tracker"
#define MyAppExeName "物流异常单查询.exe"

[Setup]
; AppId 是这个软件在 Windows 里的唯一标识：以后升级安装包必须保持同一个 AppId，
; 否则会变成"装了两个不同的程序"，卸载也卸不干净。
AppId={{8F3C2A54-7B1E-4D6A-9C4E-2F5B7A1D9E30}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
; 允许用户改安装目录（不想装 C 盘可以指到 D 盘）
DisableDirPage=no
; 卸载信息显示在"应用和功能"里
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName} {#MyAppVersion}
; 输出：dist\安装包\物流异常单查询_Setup_v1.23.0.exe
OutputDir=dist\安装包
OutputBaseFilename={#MyAppName}_Setup_v{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; 64 位程序装到 Program Files 而不是 Program Files (x86)
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
; 安装包本身也带图标（有 app.ico 时才生效）
#if FileExists(AddBackslash(SourcePath) + "app.ico")
SetupIconFile=app.ico
#endif
; 卸载时不要删用户导出的 Excel / 日志（它们本来也不在安装目录里，这里只保险）
CloseApplications=yes
RestartApplications=no

; 语言：项目根目录带了 ChineseSimplified.isl 就出中文向导，否则退回英文。
; （Inno Setup 官方安装包默认不带简体中文语言文件，所以这里放在项目里自带。）
#define MyChineseIsl AddBackslash(SourcePath) + "ChineseSimplified.isl"
[Languages]
#if FileExists(MyChineseIsl)
Name: "chinesesimplified"; MessagesFile: "{#MyChineseIsl}"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
; 桌面快捷方式：默认勾选，用户可取消
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
; 整个 PyInstaller 文件夹（exe + _internal）打包进去。
; 注意：Playwright 的浏览器内核没有打包，程序会自动用系统 Chrome / Edge。
Source: "dist\物流异常单查询\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 图标如果存在就一并带上（运行时的 iconbitmap 需要）
#if FileExists(AddBackslash(SourcePath) + "app.ico")
Source: "app.ico"; DestDir: "{app}"; Flags: ignoreversion
#endif

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
Name: "{group}\POD 桥接插件安装说明"; Filename: "{app}\pod_extension\安装说明.txt"

[Run]
; 装完可以立刻打开程序（不强制）
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 只删安装目录里我们生成的东西；用户导出的 Excel 在别处，不受影响
Type: filesandordirs; Name: "{app}\_internal"
