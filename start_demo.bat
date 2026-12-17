@echo off
call "%~dp0start.bat" --demo %*
if errorlevel 1 exit /b 1
