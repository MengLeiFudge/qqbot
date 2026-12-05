@echo off
call "%~dp0start-all.bat" -Target yelin %*
exit /b %ERRORLEVEL%
