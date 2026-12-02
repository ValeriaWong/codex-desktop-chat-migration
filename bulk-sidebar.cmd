@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "BULK_ENTRY=%~dp0import-codex.cmd"
if exist "%BULK_ENTRY%" goto ready
if defined CODEX_HOME set "BULK_ENTRY=%CODEX_HOME%\skills\codex-desktop-chat-migration\import-codex.cmd"
if exist "%BULK_ENTRY%" goto ready
set "BULK_ENTRY=%USERPROFILE%\.codex\skills\codex-desktop-chat-migration\import-codex.cmd"
if exist "%BULK_ENTRY%" goto ready
echo Extract the complete migration tool ZIP before running this launcher.
if "%~1"=="" pause
exit /b 1
:ready
if not "%~1"=="" goto with_args
call "%BULK_ENTRY%" --bulk-sidebar
set "MIGRATION_EXIT=%errorlevel%"
pause
exit /b %MIGRATION_EXIT%
:with_args
"%BULK_ENTRY%" %* --bulk-sidebar
