@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist "tools\Start.cmd" (
    echo Extract the entire GitHub ZIP, not just Start.cmd.
    pause
    exit /b 1
)
call "tools\Start.cmd" %*
exit /b %errorlevel%
