@echo off
setlocal
set "OUT_EXE=%~1"
if "%OUT_EXE%"=="" set "OUT_EXE=..\Vagus.exe"
call "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
pushd "%~dp0"
rc /nologo /fo vagus.res vagus.rc
if errorlevel 1 (popd & exit /b 1)
cl /nologo /O2 /W3 /MT /utf-8 vagus_launcher.c vagus.res /Fe:"%OUT_EXE%" /link /SUBSYSTEM:WINDOWS /MANIFEST:NO shell32.lib advapi32.lib user32.lib ole32.lib
set "ERR=%ERRORLEVEL%"
del /q vagus.res vagus_launcher.obj 2>nul
popd
exit /b %ERR%
