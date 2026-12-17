@echo off
rem TestBox launcher: double-click this file to open the workbench window.
rem
rem First run: builds the two COM components (nothing is registered), then creates a Python
rem environment .venv next to this file and downloads the Python packages the workbench needs
rem (pywin32, Pillow, numpy, opencv-python; the internet is needed once for that). Later runs
rem skip both. The window is started with pythonw.exe, so no console stays open.
rem
rem Python is looked for in this order:
rem   1. %TESTBOX_PYTHON%: an interpreter that already has Tkinter, pywin32, Pillow, numpy
rem      and opencv-python.
rem   2. .venv\Scripts\python.exe next to this file.
rem   3. The first interpreter on this machine that has Tkinter ("py -3", then each
rem      python.exe on the PATH); .venv is created from it.
rem
rem To check an installation without opening the window, set TESTBOX_WORKBENCH_MODE=selftest
rem before running this file: the self-test then runs in this console and the script exits
rem with its result. To start the window without taking the foreground (automated checks),
rem set TESTBOX_NO_ACTIVATE=1.
rem
rem To rebuild a component after changing its sources, run its own build.cmd.
setlocal enableextensions disabledelayedexpansion
title TestBox
pushd "%~dp0"
set "PROGRAM=%~dp0workbench\workbench.py"
set "VENV=%~dp0.venv"
set "FAILED=0"

call :component input-controller TestBox.InputController
call :component window-capture TestBox.WindowCapture
if not "%FAILED%"=="0" goto failed_pause

call :python
if not "%FAILED%"=="0" goto failed_pause

if /i "%TESTBOX_WORKBENCH_MODE%"=="selftest" goto selftest
start "" %RUN% "%PROGRAM%"
popd
exit /b 0

rem ---- %1 directory under components, %2 DLL name ----
:component
if exist "components\%1\bin\x64\%2.dll" if exist "components\%1\bin\x64\%2.manifest" exit /b 0
echo [build] building components\%1, this takes a little while
call "components\%1\build.cmd" dll
if errorlevel 1 goto component_failed
exit /b 0

:component_failed
echo [error] the build of %2 failed. See the messages above.
set "FAILED=1"
exit /b 1

rem ---- finds or prepares the interpreter, leaves it in %PYTHON% (console) and %RUN% (quoted, no console) ----
:python
if defined TESTBOX_PYTHON goto python_env
set "PYTHON=%VENV%\Scripts\python.exe"
set "PYTHONW=%VENV%\Scripts\pythonw.exe"
if not exist "%PYTHONW%" goto python_create
"%PYTHON%" -c "import tkinter, pythoncom, PIL, numpy, cv2; from winrt.windows.media.ocr import OcrEngine" >nul 2>&1
if not errorlevel 1 goto python_ready
echo [setup] the Python packages are missing from .venv, installing them
call :packages
if not "%FAILED%"=="0" exit /b 1
goto python_ready

:python_env
set "PYTHON=%TESTBOX_PYTHON%"
set "PYTHONW=%TESTBOX_PYTHON%"
for %%i in ("%TESTBOX_PYTHON%") do if exist "%%~dpipythonw.exe" set "PYTHONW=%%~dpipythonw.exe"
goto python_ready

:python_create
echo [setup] first run: looking for a Python that has Tkinter, then creating .venv
set "BASE="
py -3 -c "import tkinter" >nul 2>&1
if not errorlevel 1 set "BASE=py -3"
if defined BASE goto python_venv
for /f "delims=" %%i in ('where python.exe 2^>nul') do (
    if not defined BASE (
        "%%i" -c "import tkinter" >nul 2>&1
        if not errorlevel 1 set "BASE=%%i"
    )
)
:python_venv
if not defined BASE goto python_none
if "%BASE%"=="py -3" (
    py -3 -m venv "%VENV%"
) else (
    "%BASE%" -m venv "%VENV%"
)
if errorlevel 1 goto python_venv_failed
set "PYTHON=%VENV%\Scripts\python.exe"
set "PYTHONW=%VENV%\Scripts\pythonw.exe"
call :packages
if not "%FAILED%"=="0" exit /b 1
goto python_ready

:packages
echo [setup] downloading the Python packages into .venv, see workbench\requirements.txt
"%PYTHON%" -m pip install --disable-pip-version-check -r "%~dp0workbench\requirements.txt"
if errorlevel 1 goto packages_failed
exit /b 0

:packages_failed
echo [error] the Python packages could not be installed. Check the internet connection,
echo        then run this file again.
set "FAILED=1"
exit /b 1

:python_none
echo [error] no Python with Tkinter was found. Install Python 3 from python.org (keep
echo        "tcl/tk and IDLE" ticked), or set TESTBOX_PYTHON to an interpreter that
echo        already has Tkinter, pywin32, Pillow, numpy and opencv-python.
set "FAILED=1"
exit /b 1

:python_venv_failed
echo [error] creating .venv failed. See the messages above.
set "FAILED=1"
exit /b 1

:python_ready
set "RUN="%PYTHONW%""
exit /b 0

:selftest
echo Running the workbench self-test: the window stays invisible and no mouse input is sent.
"%PYTHON%" "%PROGRAM%" --selftest
set "EXIT=%errorlevel%"
popd
exit /b %EXIT%

:failed_pause
echo.
echo Fix the problem above, then run this file again.
if /i not "%TESTBOX_WORKBENCH_MODE%"=="selftest" pause
popd
exit /b 1
