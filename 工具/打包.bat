@echo off
chcp 65001 >nul
setlocal

echo ============================================================
echo   DP Coach Studio - 一键安装依赖并打包独立 .exe
echo ============================================================
echo.

cd /d "%~dp0.."

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
)

echo [1/3] 安装/更新桌面端与打包依赖 (customtkinter, pillow, pyinstaller)...
set NO_PROXY=*
set no_proxy=*
"C:\Users\mmk\AppData\Local\Programs\Python\Python312\python.exe" -m pip install --upgrade pip
"C:\Users\mmk\AppData\Local\Programs\Python\Python312\python.exe" -m pip install --upgrade pillow pyinstaller
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络或 pip 源配置。
    pause
    exit /b 1
)

echo.
taskkill /F /IM DPCoachStudio.exe >nul 2>&1
timeout /t 2 /nobreak >nul
echo [2/3] 开始使用 PyInstaller 打包 DPCoachStudio.exe ...
"C:\Users\mmk\AppData\Local\Programs\Python\Python312\python.exe" 工具\build_exe.py --onedir
if errorlevel 1 (
    echo [错误] 打包失败，请查看上方报错信息。
    pause
    exit /b 1
)

echo.
echo [3/3] 打包完成！
echo 可执行文件位于: dist\DPCoachStudio\DPCoachStudio.exe
echo 注意：请保留整个 dist\DPCoachStudio\ 文件夹一起移动或使用。
echo 运行后，记忆库 (flex_memory_bank.jsonl)、私密外貌词 (private_appearance.json)
echo 与生成图片 (outputs\) 均直接保存在 DPCoachStudio.exe 同级目录，互不覆盖。
echo.
pause
