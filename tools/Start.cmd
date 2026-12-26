@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist "aegisub.exe" goto launch
if exist "aegisub-portable\aegisub.exe" goto portable
if not exist "Build.cmd" goto missing
echo First launch: preparing Aegisub. Internet and Windows build tools required.
call "%~dp0Build.cmd" --start
if errorlevel 1 exit /b 1
:portable
cd /d "%~dp0aegisub-portable" || goto missing
:launch
if not exist "aegisub.exe" goto missing
if not exist "config.json" goto missing
start "" "%CD%\aegisub.exe" %*
exit /b %errorlevel%
:missing
echo Incomplete package. Extract all files to a new writable folder.
pause
exit /b 1
