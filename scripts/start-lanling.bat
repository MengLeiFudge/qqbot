@echo off
call "%~dp0start-all.bat" -Target lanling %*
exit /b %ERRORLEVEL%
