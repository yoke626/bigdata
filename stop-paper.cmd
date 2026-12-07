@echo off
call "%~dp0scripts\paper-service.cmd" stop
exit /b %errorlevel%
