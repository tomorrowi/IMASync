@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
start "IMA Sync" /D "%~dp0" ".venv\Scripts\pythonw.exe" -m normsync
