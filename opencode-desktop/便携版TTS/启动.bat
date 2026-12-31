@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 便携版TTS
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%~dp0runtime\python\python.exe" "%~dp0app\server.py" %*
if errorlevel 1 (
    echo.
    echo 服务异常退出，按任意键关闭窗口...
    pause >nul
)
endlocal
