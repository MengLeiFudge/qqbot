@echo off
call "%~dp0start-all.bat" -Target yunqi %*
exit /b %ERRORLEVEL%
