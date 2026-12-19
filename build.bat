@echo off
chcp 65001 >nul
title 打包为 exe
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

echo [1/4] 检查 pyinstaller ...
"%PY%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo     未安装，正在安装 pyinstaller ...
    "%PY%" -m pip install pyinstaller || goto :err
)

echo [2/4] 清理旧产物 ...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

rem 图标可选：根目录有 app.ico 才加 --icon，没有就跳过（不会因为缺图标打包失败）
set "ICON_ARG="
if exist "app.ico" (
    set "ICON_ARG=--icon=app.ico"
    echo [3/4] 使用图标 app.ico
) else (
    echo [3/4] 没有 app.ico，跳过图标（想换图标就把 app.ico 放到本目录再打包）
)

echo [4/4] 打包（第一次会比较慢，3~10 分钟）...
"%PY%" -m PyInstaller ^
  --noconfirm ^
  --clean ^
  --windowed ^
  --name "物流异常单查询" ^
  %ICON_ARG% ^
  --collect-all playwright ^
  --collect-all customtkinter ^
  --collect-all tkinterdnd2 ^
  --hidden-import PIL._tkinter_finder ^
  main.py || goto :err

rem 把图标也拷到 exe 旁边，运行时的 iconbitmap 才能找到（打包内也带了一份）
if exist "app.ico" copy /y "app.ico" "dist\物流异常单查询\app.ico" >nul

rem 把 Haloo POD 桥接插件（v1.8.0+）一并放进 dist，安装包会带进安装目录
if exist "pod_extension" (
  xcopy /E /I /Y "pod_extension" "dist\物流异常单查询\pod_extension" >nul
  echo [5/4] 已附带 POD 桥接插件：dist\物流异常单查询\pod_extension
) else (
  echo [警告] 没有 pod_extension 目录，安装包不会附带 POD 桥接插件（本地桥功能仍在 exe 内）。
)

echo.
echo 完成：dist\物流异常单查询\物流异常单查询.exe
echo 想做成安装包（Setup.exe）：装好 Inno Setup 后双击 build_setup.bat。
echo.
pause
exit /b 0

:err
echo.
echo 打包失败，请看上面的报错。
pause
exit /b 1
