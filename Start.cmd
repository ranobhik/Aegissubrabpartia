@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || goto nofolder
if not exist "tools\Start.cmd" goto missing
echo Starting Aegisub Timeline...
rem A child shell keeps syntax errors and early exits visible in this window.
"%ComSpec%" /d /c tools\Start.cmd %*
if errorlevel 1 goto failed
popd
exit /b 0
:failed
echo Start failed. Run Check.cmd in this folder to check prerequisites.
popd
goto error
:missing
echo Extract the entire GitHub ZIP, not just Start.cmd.
popd
goto error
:nofolder
echo Check that you opened Start.cmd from a writable, extracted folder.
:error
pause
exit /b 1
