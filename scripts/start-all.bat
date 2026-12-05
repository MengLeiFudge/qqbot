@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "QQBOT_RESTART_ARG=-ForceRestart"
for %%A in (%*) do if /i "%%~A"=="-ForceRestart" set "QQBOT_RESTART_ARG="
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%start-all.ps1" %QQBOT_RESTART_ARG% %*
exit /b %ERRORLEVEL%
