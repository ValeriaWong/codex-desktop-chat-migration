@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
set "MIGRATION_ENTRY=%~dp0scripts\import_bundle.py"
if exist "%MIGRATION_ENTRY%" goto find_python
if defined CODEX_HOME set "MIGRATION_ENTRY=%CODEX_HOME%\skills\codex-desktop-chat-migration\scripts\import_bundle.py"
if exist "%MIGRATION_ENTRY%" goto find_python
set "MIGRATION_ENTRY=%USERPROFILE%\.codex\skills\codex-desktop-chat-migration\scripts\import_bundle.py"
if exist "%MIGRATION_ENTRY%" goto find_python
echo Extract the complete migration tool ZIP before running this launcher.
set "MIGRATION_EXIT=1"
goto done
:find_python
where.exe py.exe >nul 2>nul
if errorlevel 1 goto python
py -3 -B -E -s -X utf8 "%MIGRATION_ENTRY%" %*
goto result
:python
where.exe python.exe >nul 2>nul
if errorlevel 1 goto missing_python
python -B -E -s -X utf8 "%MIGRATION_ENTRY%" %*
goto result
:missing_python
echo Python 3.10 or later is required.
set "MIGRATION_EXIT=1"
goto done
:result
set "MIGRATION_EXIT=%errorlevel%"
:done
if "%~1"=="" pause
if /i "%~x1"==".zip" if "%~2"=="" pause
if /i "%~x1"==".001" if "%~2"=="" pause
if /i "%~x1"==".json" if "%~2"=="" pause
exit /b %MIGRATION_EXIT%
