@echo off
call "%~dp0start-all.bat" -Target fengling %*
exit /b %ERRORLEVEL%
