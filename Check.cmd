@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title Aegisub Timeline - проверка запуска
pushd "%~dp0" || goto nofolder
set "failed=0"
set "PATH=%ProgramFiles%\7-Zip;%PATH%"
echo Проверка Aegisub Timeline. Ничего не устанавливается.
echo.
if exist "tools\Start.cmd" cd tools
if exist "aegisub-portable\aegisub.exe" cd aegisub-portable
if exist "aegisub.exe" goto portable
if not exist "Build.cmd" goto wrongfolder
if not exist "portable_windows.py" goto wrongfolder
if not exist "windows-timeline.diff" if not exist "timeline.diff" goto wrongfolder
echo [OK] Найдены исходники. Готовый редактор пока не найден.
set "probe=.write-test-%RANDOM%-%RANDOM%"
mkdir "%probe%" >nul 2>&1
if errorlevel 1 (
    echo [!] Нельзя записать файлы. Распакуйте архив в доступную для записи папку.
    set "failed=1"
) else (
    rmdir "%probe%"
    echo [OK] Запись в папку разрешена.
)
set "vswhere=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%vswhere%" goto novs
"%vswhere%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | findstr /r "." >nul
if errorlevel 1 goto novs
echo [OK] Visual Studio C++ x64
goto python
:novs
echo [!] Не найдены Visual Studio Build Tools с компонентом MSVC x64.
echo     Нужен набор «Разработка классических приложений на C++» и Windows SDK.
set "failed=1"
:python
python -c "import sys,venv,ensurepip; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if errorlevel 1 (
    echo [!] Не работает команда python. Нужен Python 3.12 с Add Python to PATH.
    set "failed=1"
) else (
    echo [OK] Python и venv
)
where git.exe >nul 2>&1
if errorlevel 1 (
    echo [!] Не найден Git для Windows.
    set "failed=1"
) else (
    echo [OK] Git
)
where 7z.exe >nul 2>&1
if errorlevel 1 (
    echo [!] Не найден 7-Zip x64.
    set "failed=1"
) else (
    echo [OK] 7-Zip
)
if exist "work\" if not exist "work\.git\timeline-version" (
    echo [!] Подготовка work не завершилась. Используйте новую папку для распаковки.
    set "failed=1"
)
if "%failed%"=="0" echo Базовые проверки пройдены. Для уточнения ошибки запустите Start.cmd из консоли.
goto done
:portable
if not exist "config.json" goto wrongfolder
echo [OK] Найдены aegisub.exe и config.json. Сборка не нужна.
echo Попробуйте открыть aegisub.exe напрямую и проверьте сообщения Windows.
goto done
:wrongfolder
echo [!] Не найдены файлы проекта. Положите Check.cmd рядом с распакованным Start.cmd.
set "failed=1"
:done
popd
echo.
pause
exit /b %failed%
:nofolder
echo [!] Не удалось открыть папку. Сначала распакуйте весь ZIP.
pause
exit /b 1
