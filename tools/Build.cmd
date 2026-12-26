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
where git >nul 2>&1 || goto :nogit
where 7z >nul 2>&1 || goto :no7z
if not exist .venv\Scripts\python.exe (
    python -m venv .venv || goto :nopython
)
call .venv\Scripts\activate.bat || goto :fail
python -m pip install meson ninja setuptools cmake || goto :fail
python portable_windows.py work || goto :fail
echo Done: Aegisub-Timeline-Windows-x64.zip
if /i not "%~1"=="--start" pause
exit /b 0
:nogit
echo Install Git for Windows from https://git-scm.com/download/win and restart Start.cmd.
goto :fail
:no7z
echo Install 7-Zip x64 from https://www.7-zip.org/ and restart Start.cmd.
goto :fail
:nopython
echo Install Python 3.12 x64 with Add Python to PATH enabled and restart Start.cmd.
goto :fail
:novs
echo Install Visual Studio 2022 Build Tools with Desktop development with C++.
:fail
echo Build failed. Check the messages above and WINDOWS-RU.md.
pause
exit /b 1
