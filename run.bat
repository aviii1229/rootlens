@echo off
REM RootLens - Windows launcher. First run creates a virtual environment.
setlocal
cd /d "%~dp0"

if not exist .venv\Scripts\python.exe (
  set "PY="
  call :probe python
  if not defined PY call :probe "py -3.12"
  if not defined PY call :probe "py -3.13"
  if not defined PY call :probe "py -3.11"
  if not defined PY call :probe "py -3.10"
  if not defined PY (
    call :probe "py -3"
    if defined PY (
      echo Warning: Using default "py -3" ^(which may select Python 3.14^); Python 3.14 may lack prebuilt wheels for some dependencies.
    )
  )
  if not defined PY (
    echo Error: Python 3.10+ was not found on PATH ^(or only the Microsoft Store alias is present^).
    echo Install Python 3.10+ from https://www.python.org/downloads/ or ensure "py -3" works.
    goto :error
  )
  echo Creating virtual environment using %PY%...
  %PY% -m venv .venv
  if errorlevel 1 (
    echo Error: Failed to create .venv virtual environment.
    goto :error
  )
  .venv\Scripts\python.exe -m pip install --upgrade pip
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Error: Failed to install dependencies from requirements.txt.
    goto :error
  )
)

.venv\Scripts\python.exe -m rootlens
if errorlevel 1 goto :error
goto :eof

:probe
%~1 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=%~1"
goto :eof

:error
echo RootLens failed to start. See the error message above.
pause
exit /b 1
