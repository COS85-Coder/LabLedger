@echo off
chcp 65001 >nul
title LabLedger v0.2
cd /d "%~dp0"

echo ==================================================
echo   LabLedger v0.2 实验室仪器与标物台账预警系统
echo ==================================================
echo.

set "PY_CMD="
where python >nul 2>nul && set "PY_CMD=python"
if "%PY_CMD%"=="" (
    where py >nul 2>nul && set "PY_CMD=py -3"
)
if "%PY_CMD%"=="" (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH
    echo https://www.python.org/downloads/windows/
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在创建独立虚拟环境 .venv ...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败，请检查 Python 安装
        pause
        exit /b 1
    )
)

echo [2/3] 正在检查并安装依赖（首次启动约需 15-40 秒）...
".venv\Scripts\python.exe" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --quiet
if errorlevel 1 (
    echo 清华镜像安装失败，尝试官方源...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络连接
        pause
        exit /b 1
    )
)

echo [3/3] 正在启动服务 http://127.0.0.1:8089 ...
echo Default Admin:  admin   / admin123
echo Default Member: lab01   / lab123
echo Verify Shadow Log: .venv\Scripts\python.exe tools\verify_shadow_log.py
echo.
start "" cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8089/?v=2"
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8089
pause
