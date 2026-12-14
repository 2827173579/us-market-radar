@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if exist "D:\python3.13.4\pythonw.exe" (
    start "" "D:\python3.13.4\pythonw.exe" "%~dp0tools\zenoview_whitelist_manager.py"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0tools\zenoview_whitelist_manager.py"
    exit /b 0
)

python "%~dp0tools\zenoview_whitelist_manager.py"
