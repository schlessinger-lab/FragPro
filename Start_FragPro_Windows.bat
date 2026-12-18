@echo off
rem Start FragPro on Windows: double-click this file.
rem
rem The first run uses conda to create a private Python environment in the
rem .runtime folder.  launch.py then installs the packages into it and opens
rem the app.
setlocal
cd /d "%~dp0"
set "FRAGPRO_CONDA="
if defined CONDA_EXE if exist "%CONDA_EXE%" set "FRAGPRO_CONDA=%CONDA_EXE%"
if not defined FRAGPRO_CONDA for %%P in ("%USERPROFILE%\miniconda3\Scripts\conda.exe" "%USERPROFILE%\anaconda3\Scripts\conda.exe" "%LOCALAPPDATA%\miniconda3\Scripts\conda.exe" "%LOCALAPPDATA%\anaconda3\Scripts\conda.exe" "%ProgramData%\miniconda3\Scripts\conda.exe" "%ProgramData%\anaconda3\Scripts\conda.exe") do if exist "%%~P" set "FRAGPRO_CONDA=%%~P"
if not defined FRAGPRO_CONDA for /f "delims=" %%P in ('where conda.exe 2^>nul') do set "FRAGPRO_CONDA=%%P"
if not defined FRAGPRO_CONDA (
    echo Please install Miniconda first using its graphical installer, then open this file again.
    start "" "START_HERE.html"
    pause
    exit /b 1
)
if not exist "%CD%\.runtime\python.exe" (
    echo First-time setup: downloading a private Python environment. Keep this window open.
    call "%FRAGPRO_CONDA%" create --yes --prefix "%CD%\.runtime" --override-channels --channel conda-forge python=3.12 pip
    if errorlevel 1 goto failed
)
call "%FRAGPRO_CONDA%" run --no-capture-output --prefix "%CD%\.runtime" python launch.py
if errorlevel 1 goto failed
exit /b 0
:failed
echo Setup could not finish. Share the message above with the person who sent you FragPro.
pause
exit /b 1
