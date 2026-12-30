@echo off
setlocal
if exist "%~dp0python\python.exe" (
    set "PYTHONHOME=%~dp0python"
    set "PYTHONPATH="
    set "PYTHONNOUSERSITE=1"
    "%~dp0python\python.exe" -B -s -X utf8 "%~dp0vagus_probe.py" %*
) else if exist "%ProgramFiles%\Python312\python.exe" (
    "%ProgramFiles%\Python312\python.exe" -B -E -S -X utf8 "%~dp0vagus_probe.py" %*
) else (
    py -3.12 -B -E -S -X utf8 "%~dp0vagus_probe.py" %*
)
exit /b %errorlevel%
