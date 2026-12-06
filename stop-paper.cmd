@echo off
call "%~dp0paper-service.cmd" stop
exit /b %errorlevel%
