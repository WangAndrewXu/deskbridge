@echo off
setlocal
pushd "%~dp0" || goto :failed

set "pythonw=.venv\Scripts\pythonw.exe"
if not exist "%pythonw%" set "pythonw=%USERPROFILE%\.venv\Scripts\pythonw.exe"
if not exist "%pythonw%" (
    echo DeskBridge needs a Python virtual environment. See README.md for setup.
    popd
    pause
    exit /b 1
)

start "" "%pythonw%" -m deskbridge
set "launch_status=%errorlevel%"
popd
if "%launch_status%"=="0" exit /b 0

:failed
echo Unable to start DeskBridge.
pause
exit /b 1
