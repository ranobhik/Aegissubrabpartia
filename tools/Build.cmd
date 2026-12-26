@echo off
setlocal
cd /d "%~dp0"
set "PATH=%ProgramFiles%\7-Zip;%PATH%"
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%VSWHERE%" goto :novs
for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSDIR=%%i"
if not defined VSDIR goto :novs
call "%VSDIR%\Common7\Tools\VsDevCmd.bat" -arch=x64 -host_arch=x64 || goto :fail
cd /d "%~dp0"
where git || goto :fail
where 7z || goto :fail
if not exist .venv\Scripts\python.exe (
    python -m venv .venv || goto :fail
)
call .venv\Scripts\activate.bat || goto :fail
python -m pip install meson ninja setuptools cmake || goto :fail
python portable_windows.py work || goto :fail
echo Done: Aegisub-Timeline-Windows-x64.zip
if /i not "%~1"=="--start" pause
exit /b 0
:novs
echo Install Visual Studio 2022 Build Tools with Desktop development with C++.
:fail
echo Build failed. Check the messages above and WINDOWS-RU.md.
pause
exit /b 1
