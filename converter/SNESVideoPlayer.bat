@echo off
setlocal
cd /d "%~dp0" || exit /b 1

where uv.exe >nul 2>&1
if not errorlevel 1 goto run_uv

set "python_cmd=py -3"
%python_cmd% --version >nul 2>&1
if errorlevel 1 set "python_cmd=python"
%python_cmd% --version >nul 2>&1
if errorlevel 1 (
    echo Install Python 3 or uv and restart this launcher.
    goto failed
)

rem The user Scripts directory may not be on PATH. Run uv as a module.
%python_cmd% -m uv --version >nul 2>&1
if not errorlevel 1 goto run_module
echo Installing uv for this user...
%python_cmd% -m pip install --user uv
if errorlevel 1 goto failed

:run_module
%python_cmd% -m uv run videoplayer_converter.py %*
goto finished

:run_uv
uv.exe run videoplayer_converter.py %*

:finished
if not errorlevel 1 exit /b 0
:failed
if "%~1"=="" pause
exit /b 1
