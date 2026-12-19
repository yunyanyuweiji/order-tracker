@echo off
chcp 65001 >nul
title 生成安装包 Setup.exe
cd /d "%~dp0"

rem ---------------------------------------------------------------------------
rem 前提：
rem   1) 已经跑过 build.bat，dist\物流异常单查询\ 里有 exe 和 _internal
rem   2) 装了 Inno Setup 6（默认装在 Program Files (x86)\Inno Setup 6）
rem ---------------------------------------------------------------------------

if not exist "dist\物流异常单查询\物流异常单查询.exe" (
    echo [错误] 没找到 dist\物流异常单查询\物流异常单查询.exe
    echo        请先双击 build.bat 打包出文件夹。
    pause
    exit /b 1
)

set "ISCC="
if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if exist "D:\Inno Setup 6\ISCC.exe" set "ISCC=D:\Inno Setup 6\ISCC.exe"

if "%ISCC%"=="" (
    echo [错误] 没找到 Inno Setup 6 的 ISCC.exe
    echo        请先安装 Inno Setup 6： https://jrsoftware.org/isdl.php
    echo        安装后重新双击本脚本即可。
    pause
    exit /b 1
)

if not exist "dist\物流异常单查询\pod_extension\安装说明.txt" (
    if exist "pod_extension" (
        echo [提示] dist 里没有附带 POD 桥接插件，正在复制 ...
        xcopy /E /I /Y "pod_extension" "dist\物流异常单查询\pod_extension" >nul
    ) else (
        echo [警告] 找不到 pod_extension 目录，安装包里不会有 POD 桥接插件文件。
    )
)

echo 使用编译器：%ISCC%
echo 正在编译 installer.iss ...
"%ISCC%" "installer.iss"

if errorlevel 1 (
    echo.
    echo 编译失败，请看上面的报错。
    pause
    exit /b 1
)

echo.
echo 完成：dist\安装包\
dir /b "dist\安装包\*.exe"
echo.
echo 把这个 Setup.exe 发给同事，双击就能安装（含卸载程序）。
pause
