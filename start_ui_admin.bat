@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_ui.ps1" -Admin
if errorlevel 1 pause
