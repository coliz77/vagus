@echo off
setlocal
set "report=%~dp0vagus-probe-%RANDOM%-%RANDOM%.json"
call "%~dp0vagus-probe.cmd" --output "%report%"
if errorlevel 1 (
    echo Could not save report. See docs\PROBE.md for requirements.
    pause
    exit /b 1
)
echo Saved "%report%"
echo Check intel.status in the JSON for coverage. See docs\PROBE.md.
pause
