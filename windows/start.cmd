@echo off
rem Keep this wrapper ASCII so cmd.exe can read it in any code page.
chcp 65001 >nul 2>&1
where pwsh >nul 2>&1
if %errorlevel%==0 (
    pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
) else (
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
)
