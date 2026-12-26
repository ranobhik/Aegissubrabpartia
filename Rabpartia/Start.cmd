@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
if not exist "runtime\python.exe" goto source
"runtime\python.exe" -B main.py %*
if errorlevel 1 goto failed
popd
exit /b 0
:source
echo This is the source archive. Download Rabpartia-Windows-x64.zip from:
echo https://github.com/ranobhik/Aegissubrabpartia/releases
:failed
echo Please keep the entire Rabpartia folder together.
pause
popd
exit /b 1
